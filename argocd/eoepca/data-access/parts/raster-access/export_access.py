"""Resolve STAC storage and authentication metadata for caller-scoped reads."""

import datetime
import hashlib
import hmac
import os
import re
from contextvars import ContextVar
from urllib.parse import quote, unquote, urlsplit

import rasterio
import requests
from fastapi import HTTPException
from rasterio.env import setenv
from rio_tiler.io import COGReader


TOKEN_ATTRIBUTE = "_eoepca_bearer_token"
TIMEOUT = 20
CALLER = ContextVar("export_caller", default="")


def url_origin(url):
    try:
        address = urlsplit(str(url))
        if (address.scheme not in {"http", "https", "s3"} or not address.hostname
                or address.username is not None or address.password is not None
                or "%" in address.netloc):
            raise ValueError
        port = address.port
        if port is not None and port == 0:
            raise ValueError
        if address.scheme == "s3" and (address.netloc != address.hostname or port
                                       or address.query or address.fragment):
            raise ValueError
        host = address.hostname.rstrip(".").encode("idna").decode().lower()
        return address.scheme, host, port or {"https": 443, "http": 80}.get(address.scheme)
    except (ValueError, AttributeError):
        raise HTTPException(400, "Use a direct HTTP or S3 URL without URL credentials") from None


def catalogue_text(href, catalogue_url, method=None, headers=None, parameters=None):
    """Fetch catalogue text with the caller's token, or return None for other URLs."""
    root, target = urlsplit(catalogue_url), urlsplit(href)
    path = unquote(target.path)
    if (url_origin(href) != url_origin(catalogue_url)
            or any(part in {".", ".."} for part in path.split("/"))
            or "\\" in path
            or not (path == root.path or path.startswith(root.path + "/"))):
        return None
    if path == root.path:
        href = target._replace(path=root.path + "/").geturl()
    # Keep caller headers out of the shared PySTAC session and its debug logs.
    outgoing = {key: value for key, value in (headers or {}).items() if key.lower() != "authorization"}
    if token := CALLER.get():
        outgoing["Authorization"] = "Bearer " + token
    method = (method or "GET").upper()
    arguments = {"json": parameters} if method == "POST" else {"params": parameters}
    try:
        with requests.request(method, href, headers=outgoing,
                              timeout=TIMEOUT, allow_redirects=False, **arguments) as response:
            if response.status_code != 200:
                code = response.status_code if response.status_code in {401, 403, 404} else 502
                raise HTTPException(code, "The catalogue denied or failed the request")
            return response.text
    except requests.RequestException:
        raise HTTPException(502, "The catalogue is unavailable") from None


def access_policy():
    """Trust the exact workspace origins and issuer supplied at Pod admission."""
    origins = os.environ.get("EOEPCA_WORKSPACE_ORIGINS", "").split()
    issuer = os.environ.get("EOEPCA_WORKSPACE_ISSUER", "").rstrip("/")
    try:
        for origin in origins:
            address = urlsplit(origin)
            if (url_origin(origin)[0] != "https" or address.path
                    or address.query or address.fragment):
                raise ValueError
        if issuer:
            address = urlsplit(issuer)
            if url_origin(issuer)[0] != "https" or address.query or address.fragment:
                raise ValueError
    except (ValueError, HTTPException):
        raise HTTPException(503, "The raster access policy is unavailable") from None
    discovery = [issuer + "/.well-known/openid-configuration"] if issuer else []
    return {"s3Origins": origins, "identityProviders": discovery}


def references(metadata, field, schemes):
    refs = metadata.get(field, [])
    if (not isinstance(refs, list) or any(not isinstance(ref, str) or ref not in schemes for ref in refs)
            or len(set(refs)) != len(refs)):
        raise HTTPException(400, "STAC contains invalid or unresolved references")
    return refs


def identity_sources(scheme, schemes, policy, visited=()):
    identities = []
    for ref in references(scheme, "auth:refs", schemes):
        if ref in visited:
            raise HTTPException(400, "STAC authentication references contain a cycle")
        identity = schemes[ref]
        if not isinstance(identity, dict):
            raise HTTPException(400, "STAC contains an invalid authentication scheme")
        if identity.get("type") == "openIdConnect":
            discovery = identity.get("openIdConnectUrl")
            request = identity.get("tokenRequest", {})
            if discovery not in policy["identityProviders"]:
                continue
            if (not isinstance(request, dict) or set(request) - {"client_id", "scope"}
                    or not isinstance(request.get("client_id"), str) or not request["client_id"]
                    or not isinstance(request.get("scope", ""), str)
                    or any(ord(char) < 32 for value in request.values() for char in value)):
                raise HTTPException(400, "STAC contains invalid token request settings")
            identities.append({"openIdConnectUrl": discovery, "tokenRequest": request})
        else:
            identities.extend(identity_sources(identity, schemes, policy, (*visited, ref)))
    return identities


def item_fields(item):
    if isinstance(item, dict):
        return {**item, **item.get("properties", {})}, item.get("assets", {})
    return {**item.extra_fields, **item.properties}, item.assets


def asset_source(item, name, url):
    try:
        return _asset_source(item, name, url)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(400, "STAC contains invalid asset access metadata") from None


def _asset_source(item, name, url):
    """Select an S3 location and its referenced credential provider."""
    url_origin(url)
    fields, assets = item_fields(item)
    asset = assets.get(name)
    metadata = asset if isinstance(asset, dict) else ({"href": asset.href, **asset.extra_fields} if asset else {})
    address = urlsplit(str(url))
    selected = metadata
    if address.scheme == "s3" and metadata.get("href") != str(url):
        selected = next((value for value in metadata.get("alternate", {}).values()
                         if isinstance(value, dict) and value.get("href") == str(url)), metadata)
    if address.scheme != "s3":
        alternates = metadata.get("alternate", {})
        if not isinstance(alternates, dict):
            raise HTTPException(400, "STAC contains invalid asset alternatives")
        candidates = [value for value in alternates.values()
                      if isinstance(value, dict) and urlsplit(value.get("href", "")).scheme == "s3"]
        if candidates:
            selected = candidates[0]
            if metadata.get("auth:refs") and not selected.get("auth:refs"):
                raise HTTPException(400, "The protected S3 alternative needs authentication metadata")
            address = urlsplit(selected["href"])
        else:
            if metadata.get("auth:refs") or metadata.get("storage:refs"):
                raise HTTPException(400, "The asset needs a supported S3 location")
            policy = access_policy()
            if url_origin(url) in {url_origin(value) for value in policy["s3Origins"]}:
                raise HTTPException(400, "The asset needs its STAC storage metadata")
            return None
    url_origin(address.geturl())
    storage_schemes = fields.get("storage:schemes", {})
    auth_schemes = fields.get("auth:schemes", {})
    if not isinstance(storage_schemes, dict) or not isinstance(auth_schemes, dict):
        raise HTTPException(400, "STAC contains invalid storage or authentication schemes")
    storage_refs = references(selected, "storage:refs", storage_schemes)
    if not storage_refs:
        if selected.get("auth:refs"):
            raise HTTPException(400, "The protected asset needs storage metadata")
        return None
    if len(storage_refs) != 1:
        raise HTTPException(400, "The asset needs one storage reference")
    storage = storage_schemes[storage_refs[0]]
    if not isinstance(storage, dict):
        raise HTTPException(400, "STAC contains an invalid storage scheme")
    endpoint = storage.get("platform", "")
    target = urlsplit(endpoint)
    policy = access_policy()
    if (url_origin(endpoint) not in {url_origin(value) for value in policy["s3Origins"]}
            or target.path not in {"", "/"} or target.query or target.fragment):
        raise HTTPException(400, "The S3 endpoint is not trusted")
    bucket = storage.get("bucket")
    region = storage.get("region", "")
    if (not isinstance(bucket, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*[a-z0-9]", bucket)
            or address.netloc != bucket or not isinstance(region, str)
            or (region and not re.fullmatch(r"[a-z0-9-]+", region))):
        raise HTTPException(400, "The S3 location differs from its storage scheme")
    key = address.path.removeprefix("/")
    if not key or any(part in {"", ".", ".."} for part in key.split("/")):
        raise HTTPException(400, "The asset key is invalid")
    profile = {"endpoint": endpoint.rstrip("/"), "bucket": bucket, "region": region}
    auth_refs = references(selected, "auth:refs", auth_schemes)
    if not auth_refs:
        profile["public"] = True
    else:
        providers = [auth_schemes[ref] for ref in auth_refs
                     if isinstance(auth_schemes[ref], dict) and auth_schemes[ref].get("type") == "s3"]
        if len(providers) != 1:
            raise HTTPException(400, "The asset needs one supported S3 credential provider")
        scheme = providers[0]
        provider = scheme.get("credentialProvider", {})
        if (not isinstance(provider, dict) or provider.get("type") != "jwtSessionToken"
                or provider.get("subjectTokenType", "urn:ietf:params:oauth:token-type:access_token")
                != "urn:ietf:params:oauth:token-type:access_token"):
            raise HTTPException(400, "The S3 credential provider is unsupported")
        signing_id, signing_value = provider.get("signingKeyId"), provider.get("signingValue")
        if (not isinstance(signing_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", signing_id)
                or not isinstance(signing_value, str) or not signing_value or not region
                or any(ord(char) < 32 for char in signing_value)):
            raise HTTPException(400, "The S3 credential provider needs signing values and a region")
        identities = identity_sources(scheme, auth_schemes, policy)
        if not identities:
            raise HTTPException(400, "The S3 credential provider needs a trusted identity")
        profile.update(accessKeyId=signing_id, secretAccessKey=signing_value, identities=identities)
    return address.geturl(), profile, key


def bearer_token(request):
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    token = value.strip() if scheme.lower() == "bearer" else ""
    if token.startswith("oidc/"):
        parts = token.split("/", 2)
        return parts[2] if len(parts) == 3 else ""
    return token


def signed_head_headers(profile, path, token):
    endpoint = urlsplit(profile["endpoint"])
    now = datetime.datetime.now(datetime.timezone.utc)
    day, timestamp = now.strftime("%Y%m%d"), now.strftime("%Y%m%dT%H%M%SZ")
    payload = hashlib.sha256(b"").hexdigest()
    headers = {"host": endpoint.netloc, "x-amz-content-sha256": payload,
               "x-amz-date": timestamp, "x-amz-security-token": token}
    names = ";".join(sorted(headers))
    canonical = "\n".join([
        "HEAD", path, "", "".join(f"{name}:{headers[name]}\n" for name in sorted(headers)),
        names, payload,
    ])
    scope = f"{day}/{profile['region']}/s3/aws4_request"
    message = "\n".join(["AWS4-HMAC-SHA256", timestamp, scope,
                          hashlib.sha256(canonical.encode()).hexdigest()])
    signing_id = profile["accessKeyId"]
    signing_key = ("AWS4" + profile["secretAccessKey"]).encode()
    for part in (day, profile["region"], "s3", "aws4_request"):
        signing_key = hmac.new(signing_key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(signing_key, message.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={signing_id}/{scope}, "
        f"SignedHeaders={names}, Signature={signature}"
    )
    return headers


def authorize(profile, key, token):
    """Check this object before GDAL can reuse bytes from another open reader."""
    public = profile.get("public") is True
    if not public and not token:
        detail = "An access token is required"
        if identities := profile.get("identities"):
            detail = {"message": detail, "identities": identities}
        raise HTTPException(401, detail, headers={"WWW-Authenticate": "Bearer"})
    path = quote("/" + profile["bucket"] + "/" + key, safe="/-_.~")
    options = {} if public else {"headers": signed_head_headers(profile, path, token)}
    try:
        with requests.head(profile["endpoint"].rstrip("/") + path,
                           timeout=TIMEOUT, allow_redirects=False, **options) as response:
            if not 200 <= response.status_code < 300:
                code = response.status_code if response.status_code in {401, 403, 404} else 502
                export = "public export" if public else "export"
                raise HTTPException(code, f"The {export} denied the asset request")
    except requests.RequestException:
        raise HTTPException(502, "The export is unavailable") from None


def export_options(profile, token):
    public = profile.get("public") is True
    return {
        "AWS_S3_ENDPOINT": urlsplit(profile["endpoint"]).netloc,
        "AWS_HTTPS": "YES", "AWS_VIRTUAL_HOSTING": "FALSE", "AWS_REGION": profile["region"],
        "AWS_ACCESS_KEY_ID": "" if public else profile["accessKeyId"],
        "AWS_SECRET_ACCESS_KEY": "" if public else profile["secretAccessKey"],
        "AWS_SESSION_TOKEN": "" if public else token,
        "AWS_NO_SIGN_REQUEST": "YES" if public else "NO",
        "VSI_CACHE": "FALSE", "CPL_VSIL_CURL_NON_CACHED": f"/vsis3/{profile['bucket']}/",
    }


class WorkspaceEnv(rasterio.Env):
    """Apply public signing identifiers as thread-local GDAL options."""

    def __init__(self, **options):
        options = {"GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR", "GDAL_PAM_ENABLED": "NO", **options}
        self.keys = {key: options.pop(key) for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
                     if key in options}
        super().__init__(**options)

    def __enter__(self):
        result = super().__enter__()
        setenv(**self.keys)
        return result


class DirectRaster:
    def __attrs_post_init__(self):
        if self.dataset is None:
            url_origin(self.input)
            # Container formats can open other URLs without the per-asset guard.
            for driver in ("GTiff", "JP2OpenJPEG", "PNG", "JPEG", "WEBP"):
                try:
                    self.dataset = self._ctx_stack.enter_context(rasterio.open(self.input, driver=driver))
                    break
                except rasterio.errors.RasterioIOError:
                    continue
            else:
                raise HTTPException(400, "The raster must use a supported direct image format")
        super().__attrs_post_init__()


class DirectCOGReader(DirectRaster, COGReader):
    pass


def asset_options(item, asset, info, token):
    name = info.get("name", asset if isinstance(asset, str) else asset.get("name"))
    selected = asset_source(item, name, info["url"])
    if selected is None:
        return info
    href, profile, key = selected
    authorize(profile, key, token)
    return {**info, "url": href, "env": {**info.get("env", {}), **export_options(profile, token)}}


class CallerMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        from starlette.requests import Request

        marker = CALLER.set(bearer_token(Request(scope)))

        async def private_response(message):
            if message["type"] == "http.response.start":
                headers = [(key, value) for key, value in message.get("headers", [])
                           if key.lower() != b"cache-control"]
                headers.append((b"cache-control", b"private, no-store"))
                headers.append((b"vary", b"Authorization"))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, private_response)
        finally:
            CALLER.reset(marker)
