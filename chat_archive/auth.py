"""Bearer tokens of Zitadel for the read-only API (the same checks as the other apps, ferraglia docs/api-access.md):
introspection with the API application's client (Basic), cached 60 s by the SHA-256 of the token. Required: active,
iss = issuer, aud contains the project id of "api", a role api.read or api.write. The archive belongs to one person:
the token's user (or the user it acts for) must be the owner, "owner_subject" of the API application's file (written by
ferraglia's auth config: Raoul's Zitadel user id), otherwise 403 NOT_OWNER."""
import base64
import hashlib
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ROLES = {"api.read", "api.write"}
CACHE_SECONDS = 60
CACHE_MAX = 256
_cache = {}
_lock = threading.Lock()


class AuthError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


def api_client(cfg):
    try:
        with open(cfg["API_CLIENT_FILE"], encoding="utf-8") as f:
            c = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(c, dict) and c.get("client_id") and c.get("client_secret") and str(c.get("project_id", "")).isdigit():
        return c
    return None


def introspect(cfg, token):
    key = hashlib.sha256(token.encode()).hexdigest()
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    client = api_client(cfg)
    if not client or not cfg["OIDC_ISSUER"]:
        return None
    basic = base64.b64encode(f"{client['client_id']}:{client['client_secret']}".encode()).decode()
    req = urllib.request.Request(f"{cfg['OIDC_ISSUER']}/oauth/v2/introspect", method="POST",
                                 data=urllib.parse.urlencode({"token": token}).encode(),
                                 headers={"Authorization": "Basic " + basic,
                                          "Content-Type": "application/x-www-form-urlencoded",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 - issuer from the stack
            data = json.load(r)
    except (urllib.error.URLError, OSError, ValueError):
        return None
    result = data if isinstance(data, dict) else {}
    with _lock:
        if len(_cache) >= CACHE_MAX:
            for k in [k for k, v in _cache.items() if v[0] <= now] or list(_cache)[:CACHE_MAX // 2]:
                _cache.pop(k, None)
        _cache[key] = (now + CACHE_SECONDS, result)
    return result


def principal(cfg, authorization):
    """(subject, user name, acts_for) of a good token; AuthError otherwise."""
    auth = authorization or ""
    if not auth.lower().startswith("bearer ") or len(auth) > 4096:
        raise AuthError(401, "unauthorized")
    data = introspect(cfg, auth[7:].strip())
    client = api_client(cfg)
    if not data or not client or data.get("active") is not True \
            or str(data.get("iss", "")).rstrip("/") != cfg["OIDC_ISSUER"]:
        raise AuthError(401, "unauthorized")
    aud = data.get("aud") or []
    if isinstance(aud, str):
        aud = [aud]
    pid = str(client["project_id"])
    if pid not in aud:
        raise AuthError(401, "unauthorized")
    roles = data.get(f"urn:zitadel:iam:org:project:{pid}:roles") or data.get("urn:zitadel:iam:org:project:roles") or {}
    if not ROLES.intersection(roles):
        raise AuthError(403, "API_NO_ROLE")
    acts_for = ""
    meta = data.get("urn:zitadel:iam:user:metadata") or {}
    if isinstance(meta, dict) and meta.get("acts_for"):
        try:
            acts_for = base64.b64decode(meta["acts_for"]).decode()
        except ValueError:
            acts_for = "?"
    return str(data.get("sub", "?")), str(data.get("username", "")), acts_for


def require_owner(cfg, who):
    """The archive is one person's: the identity of the token (acts_for when set, else the subject) must be the owner."""
    owner = str((api_client(cfg) or {}).get("owner_subject") or "").strip()
    identity = who[2] or who[0]
    if not owner or identity != owner:
        raise AuthError(403, "NOT_OWNER")


def clear_cache():
    with _lock:
        _cache.clear()
