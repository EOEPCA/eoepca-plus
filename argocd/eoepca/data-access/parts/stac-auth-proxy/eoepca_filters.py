from typing import Literal, Optional
import dataclasses
import json
import logging
import os
import re

logger = logging.getLogger(__name__)

_SAFE_PREFIX_RE = re.compile(r"^[A-Za-z0-9_\-]+$")
_WORKSPACE_PREFIX = os.environ.get("WORKSPACE_PREFIX", "ws-").strip()
if not re.fullmatch(r"[a-z0-9-]+", _WORKSPACE_PREFIX):
    raise ValueError("WORKSPACE_PREFIX must contain lowercase letters, digits or hyphens")
_WORKSPACE_ID_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")
_EXPORT_ROLE_RE = re.compile(r"s3_([a-z0-9][a-z0-9-]{1,38}[a-z0-9])")
_COLLECTION_ROLES = json.loads(os.environ.get("STAC_COLLECTION_ROLES", "{}"))
if (not isinstance(_COLLECTION_ROLES, dict)
        or any(not isinstance(collection, str) or not collection
               or not isinstance(rule, dict) or set(rule) != {"client", "role"}
               or any(not isinstance(rule[key], str) or not rule[key] for key in rule)
               for collection, rule in _COLLECTION_ROLES.items())):
    raise ValueError("STAC_COLLECTION_ROLES must map collection IDs to a client and role")

_ITEM_WRITER_ROLE_PREFIX = "stac_item_writer:"
_STAC_EDITOR_ROLE = os.environ.get("STAC_EDITOR_ROLE", "stac_editor").strip()
_STAC_EDITOR_CLIENT_IDS = frozenset(
    cid.strip()
    for cid in os.environ.get("STAC_EDITOR_CLIENT_IDS", "eoapi").split(",")
    if cid.strip()
)


def _validate_editor_config(
    role: str,
    editor_client_ids: frozenset,
    audiences: frozenset,
) -> None:
    """Surface the editor bypass config at startup and warn about misconfigurations.

    The bypass grants catalog-wide writes, so operators should see in startup
    logs (a) whether it's enabled, and (b) which clients can issue editor
    tokens. Also warns when an editor client is absent from the proxy's
    accepted audiences, which means tokens from that client are rejected
    before reaching this filter — a sign of inconsistent config.
    """
    if not role or not editor_client_ids:
        logger.info("stac_editor write bypass disabled")
        return

    logger.info(
        "stac_editor write bypass enabled: role=%r, clients={%s}",
        role,
        ", ".join(sorted(editor_client_ids)),
    )

    if not audiences:
        return

    dead = editor_client_ids - audiences
    if dead:
        logger.warning(
            "STAC_EDITOR_CLIENT_IDS contains client(s) {%s} not in ALLOWED_JWT_AUDIENCES; "
            "tokens from those clients are rejected by the proxy before reaching this filter",
            ", ".join(sorted(dead)),
        )


_validate_editor_config(
    role=_STAC_EDITOR_ROLE,
    editor_client_ids=_STAC_EDITOR_CLIENT_IDS,
    audiences=frozenset(
        a.strip()
        for a in os.environ.get("ALLOWED_JWT_AUDIENCES", "").split(",")
        if a.strip()
    ),
)


def _token_has_stac_editor(token: dict) -> bool:
    """Keycloak client roles live under resource_access.<clientId>.roles.

    The bypass requires both:
    1. The token was issued for a configured editor client (`azp` in
       STAC_EDITOR_CLIENT_IDS). Anchoring on `azp` prevents a user who holds
       the role from triggering the bypass via a token issued for some other
       client whose scope mappers transitively include editor-client roles.
    2. `stac_editor` appears under resource_access for *any* configured editor
       client — not only under `azp`. Service-account tokens (e.g.
       registration-harvester) commonly carry the role on the target API
       client (`eoapi`) while `azp` names the calling confidential client.
    """
    if not _STAC_EDITOR_ROLE:
        return False
    azp = token.get("azp")
    if not isinstance(azp, str) or azp not in _STAC_EDITOR_CLIENT_IDS:
        return False
    ra = token.get("resource_access")
    if not isinstance(ra, dict):
        return False
    for client_id in _STAC_EDITOR_CLIENT_IDS:
        entry = ra.get(client_id)
        if not isinstance(entry, dict):
            continue
        roles = entry.get("roles")
        if isinstance(roles, list) and _STAC_EDITOR_ROLE in roles:
            return True
    return False


def _writable_item_collections(token: dict) -> set[str]:
    client = token.get("azp")
    if not isinstance(client, str) or client not in _STAC_EDITOR_CLIENT_IDS:
        return set()
    resources = token.get("resource_access")
    entry = resources.get(client) if isinstance(resources, dict) else None
    roles = entry.get("roles") if isinstance(entry, dict) else None
    if not isinstance(roles, list):
        return set()
    return {
        role[len(_ITEM_WRITER_ROLE_PREFIX):]
        for role in roles
        if isinstance(role, str) and role.startswith(_ITEM_WRITER_ROLE_PREFIX)
        and len(role) > len(_ITEM_WRITER_ROLE_PREFIX)
    }


def get_cql2_filters(
    *,
    collection_prop: Literal["id", "collection"],
    is_write: bool,
    token: Optional[dict],
) -> dict:
    """
    Build a CQL2-JSON filter expression based on a user's token claims.

    Returns a CQL2-JSON dict (not CQL2-text) so that user-supplied values are
    always in the value position of a structured expression, avoiding any
    possibility of CQL2 injection.

    :param collection_prop: The property name to filter on (e.g., "id" for collections, "collection" for items).
    :param is_write: Whether to generate filters for write access (True) or read access (False).
    :param token: The user's authentication token containing claims. None for unauthenticated users.

    :return: A CQL2-JSON filter dict that restricts access based on the user's claims.
    """
    policies: list[dict] = []

    # Public Collections: Any collection without a prefix (ie no '.' in the ID) is considered "public"
    if not is_write:
        policies.append(
            {
                "op": "not",
                "args": [
                    {"op": "like", "args": [{"property": collection_prop}, "%.%"]}
                ],
            }
        )

    # Client-credentials and other tokens that carry stac_editor are not tied to
    # preferred_username / groups; allow writes catalog-wide (role is IAM-controlled).
    if is_write and token and _token_has_stac_editor(token):
        # Audit-log the token identifiers so a responder can trace which token
        # granted unrestricted writes (e.g., to revoke a leaked secret).
        logger.info(
            "Honoring stac_editor write bypass: azp=%s sub=%s jti=%s",
            token.get("azp"),
            token.get("sub"),
            token.get("jti"),
        )
        return {"op": "=", "args": [1, 1]}

    # Private Collections: Authenticated users can access collections based on their username and group memberships
    if token:
        allowed_prefixes = set()

        # Users can read/write any collection prefixed with their username
        if isinstance(user_id := token.get("preferred_username"), str) and user_id:
            allowed_prefixes.add(user_id)
        else:
            logger.warning("No 'preferred_username' claim found in token")

        if group_names := token.get("groups"):
            # Groups are expected in one of the following formats:
            # - /dss/{group_id}          — grants read and write access
            # - /dss/{group_id}-ro       — grants read-only access (ignored during write checks)
            if not isinstance(group_names, list):
                logger.warning(
                    "Expected 'groups' claim to be a list, got %s", type(group_names)
                )
            else:
                for name in group_names:
                    # We expect group names in the format of '/dss/{group_prefix}(-ro)?'
                    if not isinstance(name, str) or not name.startswith("/dss/"):
                        logger.debug("Ignoring group '%s': missing /dss/ prefix", name)
                        continue

                    # Strip the '/dss/' prefix, then validate the remainder
                    group_id = name[len("/dss/") :]

                    if "-dss-" not in group_id:
                        logger.debug("Ignoring group '%s': missing -dss- infix", name)
                        continue

                    if group_id.endswith("-mgr"):
                        logger.debug("Ignoring group '%s': manager group", name)
                        continue

                    if group_id.endswith("-ro"):
                        if not is_write:
                            allowed_prefixes.add(group_id[: -len("-ro")])
                        # else: skip — read-only groups grant no write access
                    else:
                        allowed_prefixes.add(group_id)
        else:
            logger.warning("No 'groups' claim found in token")

        for prefix in sorted(allowed_prefixes):
            if not _SAFE_PREFIX_RE.match(prefix):
                logger.warning(
                    "Skipping unsafe prefix '%s' derived from token claims", prefix
                )
                continue
            policies.append(
                {"op": "like", "args": [{"property": collection_prop}, f"{prefix}.%"]}
            )

    # Combine policies with OR, as any policy being true should allow access
    # If no policies, return a filter that denies all access
    general = {"op": "or", "args": policies} if len(policies) > 1 else (
        policies[0] if policies else {"op": "=", "args": [1, 0]}
    )
    # Reserve workspace IDs so username and group prefixes cannot bypass export roles.
    general = {"op": "and", "args": [general,
        {"op": "not", "args": [{"op": "like", "args": [
            {"property": collection_prop}, f"{_WORKSPACE_PREFIX}%.%",
        ]}]}, *[
        {"op": "not", "args": [{"op": "=", "args": [
            {"property": collection_prop}, collection,
        ]}]} for collection in sorted(_COLLECTION_ROLES)
    ]]}
    readable_exports = set()
    if token and not is_write:
        audiences = token.get("aud", [])
        if isinstance(audiences, str):
            audiences = [audiences]
        resources = token.get("resource_access", {})
        for collection, rule in sorted(_COLLECTION_ROLES.items()):
            entry = resources.get(rule["client"], {}) if isinstance(resources, dict) else {}
            roles = entry.get("roles", []) if isinstance(entry, dict) else []
            if (isinstance(audiences, list) and rule["client"] in audiences
                    and isinstance(roles, list) and rule["role"] in roles):
                readable_exports.add(collection)
        if isinstance(audiences, list) and isinstance(resources, dict):
            for client, entry in resources.items():
                if (not isinstance(client, str) or not client.startswith(_WORKSPACE_PREFIX)
                        or not _WORKSPACE_ID_RE.fullmatch(client) or client not in audiences
                        or not isinstance(entry, dict) or not isinstance(entry.get("roles"), list)):
                    continue
                for role in entry["roles"]:
                    match = _EXPORT_ROLE_RE.fullmatch(role) if isinstance(role, str) else None
                    if match:
                        collection = f"{client}.{match[1]}"
                        if collection not in _COLLECTION_ROLES:
                            readable_exports.add(collection)
    role_policies = [
        {"op": "=", "args": [{"property": collection_prop}, collection]}
        for collection in sorted(readable_exports)
    ]
    # Item write roles grant access to one collection ID each.
    if is_write and collection_prop == "collection" and token:
        role_policies.extend(
            {"op": "=", "args": [{"property": collection_prop}, collection]}
            for collection in sorted(_writable_item_collections(token))
        )
    return {"op": "or", "args": [general, *role_policies]} if role_policies else general


def is_write_request(req: dict) -> bool:
    """
    Determine if the incoming request is a write operation based on its method and path.

    Read operations:
    - GET, HEAD, OPTIONS — always reads
    - POST to /search — this is a read (STAC uses POST for complex search queries)

    Write operations:
    - POST (to non-search endpoints, e.g. creating items/collections)
    - PUT, PATCH, DELETE
    """
    method = req["method"].upper()
    path = req["path"]

    if method in ("GET", "HEAD", "OPTIONS"):
        return False
    if method == "POST" and path.rstrip("/").endswith("/search"):
        return False
    return True  # POST (non-search), PUT, PATCH, DELETE


@dataclasses.dataclass
class CollectionsFilter:

    async def __call__(self, context: dict) -> dict:
        token = context.get("payload")
        if not token:
            logger.debug("No token found in context, unauthenticated access")
        policy = get_cql2_filters(
            collection_prop="id",
            is_write=is_write_request(context["req"]),
            token=token,
        )
        queryables = re.fullmatch(r"/collections/([^/]+)/queryables/?", context["req"].get("path", ""))
        if queryables:
            from cql2 import Expr
            from fastapi import HTTPException

            # A schema has no collection ID for the response filter to check.
            if not Expr(policy).matches({"id": queryables[1]}):
                raise HTTPException(404, "Collection not found")
            return {"op": "=", "args": [1, 1]}
        return policy


@dataclasses.dataclass
class ItemsFilter:

    async def __call__(self, context: dict) -> dict:
        token = context.get("payload")
        if not token:
            logger.debug("No token found in context, unauthenticated access")
        return get_cql2_filters(
            collection_prop="collection",
            is_write=is_write_request(context["req"]),
            token=token,
        )
