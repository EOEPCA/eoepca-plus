"""EOEPCA additions to titiler-stacapi (EOEPCA/data-access#228).

Mounted into the stock ghcr.io/developmentseed/titiler-stacapi image (written
against 2.3.0) and started with `uvicorn eoepca_raster:app`.

Item endpoints (`/collections/{collection_id}/items/{item_id}/...`):

1. Forward the caller's `Authorization: Bearer <token>` header when fetching the
   STAC Item, so stac-auth-proxy applies the caller's access rules.
2. Read assets stored in EOEPCA Workspace buckets (`s3://ws-.../...`) through
   one of the caller's workspace Data S3 endpoints
   (`https://<workspace>.<EOEPCA_WS_DATA_DOMAIN>`). The request is SigV4-signed
   with AccessKeyId = SecretAccessKey = <workspace> and the caller's token as
   session token, so the endpoint checks the caller's workspace roles itself.
   The raster pod holds no workspace keys.

   There is one endpoint per workspace, and it serves every bucket that
   workspace can read: its own buckets (`ws-alice`, `ws-alice-2`, ...) and
   buckets other workspaces granted to it (`bucketAccessGrants`). So the
   endpoint is picked from the caller's workspaces, i.e. the `ws-*` clients in
   the token's `resource_access` with ws_access|ws_admin|ws_api:
     a. workspaces whose name is the bucket name or its prefix (`ws-alice` for
        `ws-alice-2`), longest first: the caller is a member of the owner;
     b. then the caller's other workspaces: one of them may hold a grant.
   With more than one candidate, each is probed with a signed HEAD of the
   object and the first that answers 2xx is used (cached briefly). The choice
   only routes the request; the endpoint still authorizes every read.

GDAL caching is turned off for workspace paths. Otherwise bytes read for one
user could be served from GDAL's process-wide cache to another user whose own
STAC item points at the same href.

Collection/mosaic endpoints are unchanged (anonymous, public data only).
"""

import base64
import datetime
import hashlib
import hmac
import json
import logging
import os
import re
import threading
from typing import Annotated
from urllib.parse import quote, urlparse

import attr
import pystac
import rasterio
import requests
from cachetools import TTLCache
from fastapi import HTTPException, Path
from rasterio.env import setenv
from pystac_client.exceptions import APIError
from rio_tiler.types import AssetInfo, AssetType
from starlette.requests import Request

from titiler.stacapi import main as stacapi_main
from titiler.stacapi.dependencies import ItemIdParams, get_stac_item
from titiler.stacapi.reader import STACAPIReader

logger = logging.getLogger(__name__)

WS_DATA_DOMAIN = os.environ.get("EOEPCA_WS_DATA_DOMAIN", "")
# Workspace names and their bucket names share this shape (`ws-alice`, `ws-alice-2`).
WS_BUCKET_RE = re.compile(os.environ.get("EOEPCA_WS_BUCKET_REGEX", r"^ws-[a-z0-9-]+$"))
WS_ROLES = {"ws_access", "ws_admin", "ws_api"}
WS_REGION = "us-east-1"
PROBE_TIMEOUT = float(os.environ.get("EOEPCA_WS_PROBE_TIMEOUT", "5"))

# (candidate workspaces, bucket) -> workspace whose endpoint served the bucket.
_endpoint_cache: TTLCache = TTLCache(maxsize=4096, ttl=300)
_endpoint_lock = threading.Lock()

# Attribute set on the pystac.Item; never serialized into responses.
_TOKEN_ATTR = "_eoepca_bearer_token"


def _bearer_token(request: Request) -> str | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return None


def item_with_auth(
    request: Request,
    collection_id: Annotated[str, Path(description="STAC Collection Identifier")],
    item_id: Annotated[str, Path(description="STAC Item Identifier")],
) -> pystac.Item:
    """Replacement for titiler.stacapi.dependencies.ItemIdParams that forwards auth."""
    token = _bearer_token(request)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    # get_stac_item caches on (url, collection, item, headers): one entry per token.
    try:
        item = get_stac_item(
            request.app.state.stac_url, collection_id, item_id, headers=headers
        )
    except APIError as e:
        # Pass stac-auth-proxy's auth errors (e.g. expired token) on as such, not as 500.
        if getattr(e, "status_code", None) in (401, 403):
            raise HTTPException(
                e.status_code,
                "STAC API refused the request",
                headers={"WWW-Authenticate": "Bearer"},
            ) from e
        raise
    setattr(item, _TOKEN_ATTR, token)
    return item


def token_workspaces(token: str) -> set[str]:
    """Workspaces the token has data roles for (`resource_access.ws-*`).

    Not verified here: it only selects endpoints, which verify the token.
    """
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        access = claims.get("resource_access") or {}
        return {
            client
            for client, entry in access.items()
            if WS_BUCKET_RE.match(client) and WS_ROLES & set(entry.get("roles") or [])
        }
    except Exception:
        return set()


def candidate_workspaces(bucket: str, workspaces: set[str]) -> list[str]:
    """Order the caller's workspaces for `bucket`: likely owners first, then the rest."""
    owners = sorted(
        (ws for ws in workspaces if bucket == ws or bucket.startswith(ws + "-")),
        key=len,
        reverse=True,
    )
    return owners + sorted(workspaces - set(owners))


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def probe(workspace: str, bucket: str, key: str, token: str) -> bool:
    """Signed HEAD of s3://bucket/key at `workspace`'s endpoint, as GDAL would send it."""
    host = f"{workspace}.{WS_DATA_DOMAIN}"
    path = quote(f"/{bucket}/{key}", safe="/-_.~")
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(b"").hexdigest()
    headers = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "x-amz-security-token": token,
    }
    signed = ";".join(headers)
    canonical = "\n".join(
        ["HEAD", path, "", *(f"{k}:{v}" for k, v in headers.items()), "", signed, payload_hash]
    )
    scope = f"{day}/{WS_REGION}/s3/aws4_request"
    to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()]
    )
    k = _sign(f"AWS4{workspace}".encode(), day)
    for part in (WS_REGION, "s3", "aws4_request"):
        k = _sign(k, part)
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={workspace}/{scope}, "
        f"SignedHeaders={signed}, Signature={signature}"
    )
    del headers["host"]  # requests sets it from the URL
    try:
        r = requests.head(
            f"https://{host}{path}", headers=headers, timeout=PROBE_TIMEOUT, allow_redirects=False
        )
        return 200 <= r.status_code < 300
    except requests.RequestException as e:
        logger.warning("workspace probe %s failed: %s", host, e)
        return False


def select_workspace(bucket: str, key: str, token: str) -> str | None:
    """The caller's workspace whose endpoint should serve s3://bucket/key."""
    candidates = candidate_workspaces(bucket, token_workspaces(token))
    if len(candidates) <= 1:
        return candidates[0] if candidates else None

    cache_key = (tuple(candidates), bucket)
    with _endpoint_lock:
        cached = _endpoint_cache.get(cache_key)
    if cached:
        return cached

    for workspace in candidates:
        if probe(workspace, bucket, key, token):
            with _endpoint_lock:
                _endpoint_cache[cache_key] = workspace
            return workspace
    # Nothing answered: use the best guess and let the read fail with its own error.
    return candidates[0]


def workspace_env(workspace: str, bucket: str, token: str) -> dict:
    """GDAL options for reading `bucket` through `workspace`'s Data S3 endpoint."""
    return {
        "AWS_S3_ENDPOINT": f"{workspace}.{WS_DATA_DOMAIN}",
        "AWS_HTTPS": "YES",
        "AWS_VIRTUAL_HOSTING": "FALSE",
        "AWS_REGION": WS_REGION,
        "AWS_ACCESS_KEY_ID": workspace,
        "AWS_SECRET_ACCESS_KEY": workspace,
        "AWS_SESSION_TOKEN": token,
        "AWS_NO_SIGN_REQUEST": "NO",
        # Never serve one user's cached bytes or file metadata to another user.
        "CPL_VSIL_CURL_NON_CACHED": f"/vsis3/{bucket}/",
        "VSI_CACHE": "FALSE",
    }


_AWS_KEY_OPTIONS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")


class WorkspaceEnv(rasterio.Env):
    """rasterio.Env that also accepts AWS key options.

    rasterio.Env refuses AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY (it wants a boto3
    session, and the image has no boto3). Set them with setenv() after entering
    instead: they are scoped to this context (thread-local in worker threads) and
    cleared or restored on exit like any other option.
    """

    def __init__(self, **options):
        self._aws_keys = {k: options.pop(k) for k in _AWS_KEY_OPTIONS if k in options}
        super().__init__(**options)

    def __enter__(self):
        env = super().__enter__()
        if self._aws_keys:
            setenv(**self._aws_keys)
        return env


@attr.s
class EOEPCAReader(STACAPIReader):
    """STACAPIReader that reads EOEPCA Workspace assets with the caller's token."""

    # rio-tiler wraps each asset read in `self.ctx(**asset_info["env"])`
    ctx: type[rasterio.Env] = attr.ib(default=WorkspaceEnv)

    def _get_asset_info(self, asset: AssetType) -> AssetInfo:
        info = super()._get_asset_info(asset)

        url = urlparse(str(info["url"]))
        if url.scheme != "s3" or not WS_BUCKET_RE.match(url.netloc):
            return info

        if not WS_DATA_DOMAIN:
            raise HTTPException(500, "EOEPCA_WS_DATA_DOMAIN is not configured")

        token = getattr(self.input, _TOKEN_ATTR, None)
        if not token:
            raise HTTPException(
                401,
                "Authentication required to read workspace data",
                headers={"WWW-Authenticate": "Bearer"},
            )

        bucket, key = url.netloc, url.path.lstrip("/")
        workspace = select_workspace(bucket, key, token)
        if not workspace:
            raise HTTPException(403, "The token grants no workspace data access")

        info["env"] = {**info.get("env", {}), **workspace_env(workspace, bucket, token)}
        return info


app = stacapi_main.app
app.dependency_overrides[ItemIdParams] = item_with_auth
# The item routes look up `self.reader` on each request.
stacapi_main.stac.reader = EOEPCAReader
