"""User sign-in check for the Peaker Drive client.

The client signs in with MSAL and sends an access token for
api://<client id>/access_as_user as "Authorization: Bearer <token>".
require_user checks that token and returns its claims.

Settings (.env in the repo's top folder):
    AUTH_ENABLED            true (default) / false. false lets every request through,
                            for demos or when Entra is acting up.
    PEAKER_DRIVE_CLIENT_ID  the client app's id (API_CLIENT_ID or CLIENT_ID also work)
    SHAREPOINT_TENANT_ID    the tenant id (TENANT_ID or AZURE_TENANT_ID also work)

Why a request was turned away goes to the "peaker.auth" log. The token itself is
never logged, only its audience, issuer, version and scopes.
"""
import logging
import os

import jwt
from fastapi import Header, HTTPException, Request

import system.paths  # noqa: F401  loads .env before the settings below are read

log = logging.getLogger("peaker.auth")
if not log.handlers:
    # uvicorn only sets up its own loggers, so without this the reasons wouldn't show
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(levelname)s:     [auth] %(message)s"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False

SCOPE = "access_as_user"


def _env(*names: str) -> str:
    for n in names:
        v = os.environ.get(n, "").strip()
        if v:
            return v
    return ""


AUTH_ENABLED = _env("AUTH_ENABLED").lower() not in ("0", "false", "no", "off")
CLIENT = _env("PEAKER_DRIVE_CLIENT_ID", "API_CLIENT_ID", "CLIENT_ID")
TENANT = _env("SHAREPOINT_TENANT_ID", "TENANT_ID", "AZURE_TENANT_ID")

# v2 tokens (accessTokenAcceptedVersion = 2) have aud = the client id and the v2 issuer.
# v1 tokens (the default, null or 1) have aud = api://<client id> and the sts.windows.net issuer.
AUDIENCES = [CLIENT, f"api://{CLIENT}"]
ISSUERS = {f"https://login.microsoftonline.com/{TENANT}/v2.0", f"https://sts.windows.net/{TENANT}/"}

_jwks = None

if AUTH_ENABLED:
    if not CLIENT or not TENANT:
        raise RuntimeError("Auth is on (AUTH_ENABLED) but PEAKER_DRIVE_CLIENT_ID or SHAREPOINT_TENANT_ID "
                           "isn't set in .env. Set them, or set AUTH_ENABLED=false.")
    # the work network inspects TLS, so use Windows' certificate store for fetching the keys
    try:
        import truststore
        truststore.inject_into_ssl()
    except ImportError:
        pass
    # Microsoft's signing keys. v1 and v2 tokens are signed with the same keys.
    # They're fetched once and cached; a new key id makes it fetch again.
    _jwks = jwt.PyJWKClient(f"https://login.microsoftonline.com/{TENANT}/discovery/v2.0/keys",
                            cache_keys=True, lifespan=6 * 60 * 60, timeout=10)
    log.info("on: audience %s, tenant %s (v1 and v2 tokens)", AUDIENCES, TENANT)
else:
    log.warning("OFF (AUTH_ENABLED=false): every request is let through without a sign-in")


def _reject(request: Request, status: int, reason: str, detail: str):
    log.warning("%s %s -> %d: %s", request.method, request.url.path, status, reason)
    headers = {"WWW-Authenticate": f'Bearer error="invalid_token", error_description="{detail}"'} \
        if status == 401 else None
    raise HTTPException(status, detail, headers=headers)


def _describe(token: str) -> str:
    """aud / iss / ver / scp of a token, read without checking it, for the log."""
    try:
        c = jwt.decode(token, options={"verify_signature": False})
        return f"aud={c.get('aud')!r} iss={c.get('iss')!r} ver={c.get('ver')!r} scp={c.get('scp')!r}"
    except Exception:
        return "(not a readable JWT)"


def require_user(request: Request, authorization: str | None = Header(None)) -> dict | None:
    """The signed-in user's token claims. 401 without a valid token, 403 without the scope.
    None when auth is off."""
    if not AUTH_ENABLED or request.method == "OPTIONS":
        return None

    if not authorization:
        _reject(request, 401, "no Authorization header (a call made without the api axios instance, "
                              "or pdf.js loading a url without httpHeaders?)", "Sign-in required")
    scheme, _, token = authorization.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        _reject(request, 401, f"Authorization header isn't 'Bearer <token>' (scheme {scheme!r})",
                "Bearer token required")

    try:
        key = _jwks.get_signing_key_from_jwt(token).key
    except jwt.PyJWKClientConnectionError as e:
        log.error("couldn't fetch Microsoft's signing keys: %s", e)
        raise HTTPException(503, "Couldn't reach Microsoft to check the sign-in")
    except jwt.PyJWKClientError as e:
        # a token for another tenant, or not from Entra at all (e.g. a Graph token)
        _reject(request, 401, f"no signing key for this token ({e}); {_describe(token)}", "Unknown signing key")
    except jwt.InvalidTokenError as e:
        _reject(request, 401, f"not a JWT ({type(e).__name__})", "Malformed token")

    try:
        # the issuer is checked below, since it can be either the v1 or the v2 one
        claims = jwt.decode(token, key, algorithms=["RS256"], audience=AUDIENCES, leeway=60,
                            options={"verify_iss": False, "require": ["exp", "aud", "iss"]})
    except jwt.ExpiredSignatureError:
        _reject(request, 401, "token expired (the client should get a new one silently)", "Token expired")
    except jwt.InvalidAudienceError:
        _reject(request, 401, f"wrong audience, expected one of {AUDIENCES}; {_describe(token)}. "
                              "A Graph token (aud 00000003-...) means the call asked for the wrong scope",
                "Wrong audience")
    except jwt.InvalidTokenError as e:
        _reject(request, 401, f"{type(e).__name__}: {e}; {_describe(token)}", "Invalid token")

    if claims.get("iss") not in ISSUERS:
        _reject(request, 401, f"wrong issuer {claims.get('iss')!r}, expected one of {sorted(ISSUERS)}",
                "Wrong issuer")

    scopes = claims.get("scp", "").split()
    if SCOPE not in scopes:
        _reject(request, 403, f"token has no {SCOPE} scope (scp={claims.get('scp')!r}, "
                              f"roles={claims.get('roles')!r})", f"Missing scope {SCOPE}")

    request.state.user = claims
    return claims
