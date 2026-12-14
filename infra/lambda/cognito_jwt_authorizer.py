"""HTTP API Lambda authorizer for Cognito ACCESS tokens (JWKS / PyJWT).

API Gateway's built-in JWT authorizer requires `aud`. Cognito access tokens carry
`client_id` instead. This authorizer verifies the ACCESS token signature via the
user pool JWKS and checks iss, client_id, token_use=access, and exp.

Email is often absent on access tokens (username may be a UUID). Resolve email via:
1) email claim, 2) username when it looks like an email, 3) OAuth userinfo,
4) AdminGetUser on the pool.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

import boto3
import jwt
from jwt import PyJWKClient

ISSUER = os.environ["COGNITO_ISSUER"]
CLIENT_ID = os.environ["COGNITO_CLIENT_ID"]
COGNITO_DOMAIN = (os.environ.get("COGNITO_DOMAIN") or "").rstrip("/")
USER_POOL_ID = (os.environ.get("COGNITO_USER_POOL_ID") or "").strip()
if not USER_POOL_ID and "amazonaws.com/" in ISSUER:
    USER_POOL_ID = ISSUER.rsplit("/", 1)[-1]
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"

_jwk_client = None
_idp = None


def jwk_client():
    global _jwk_client
    if _jwk_client is None:
        _jwk_client = PyJWKClient(JWKS_URL, cache_keys=True, lifespan=3600)
    return _jwk_client


def idp():
    global _idp
    if _idp is None:
        _idp = boto3.client("cognito-idp")
    return _idp


def deny(reason: str):
    return {"isAuthorized": False, "context": {"reason": reason[:256]}}


def _looks_like_email(value: str) -> bool:
    return "@" in value and "." in value.split("@")[-1]


def _email_from_userinfo(access_token: str) -> str:
    if not COGNITO_DOMAIN or not access_token:
        return ""
    try:
        req = urllib.request.Request(
            f"{COGNITO_DOMAIN}/oauth2/userInfo",
            headers={"Authorization": f"Bearer {access_token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return str(body.get("email") or "").strip()
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, TypeError):
        return ""


def _email_from_admin_get_user(username: str) -> str:
    if not USER_POOL_ID or not username:
        return ""
    try:
        resp = idp().admin_get_user(UserPoolId=USER_POOL_ID, Username=username)
        for attr in resp.get("UserAttributes") or []:
            if attr.get("Name") == "email" and attr.get("Value"):
                return str(attr["Value"]).strip()
    except Exception:  # noqa: BLE001
        return ""
    return ""


def resolve_email(claims: dict, access_token: str) -> str:
    email = str(claims.get("email") or "").strip()
    if email:
        return email
    username = str(claims.get("username") or claims.get("cognito:username") or "").strip()
    if username and _looks_like_email(username):
        return username
    email = _email_from_userinfo(access_token)
    if email:
        return email
    return _email_from_admin_get_user(username)


def allow(claims: dict, access_token: str):
    groups = claims.get("cognito:groups") or []
    if isinstance(groups, list):
        groups_s = ",".join(str(g) for g in groups)
    else:
        groups_s = str(groups)
    email = resolve_email(claims, access_token)
    username = str(claims.get("username") or claims.get("cognito:username") or "")
    return {
        "isAuthorized": True,
        "context": {
            "sub": str(claims.get("sub") or ""),
            "username": username,
            "email": email,
            "groups": groups_s,
            "token_use": str(claims.get("token_use") or ""),
            "client_id": str(claims.get("client_id") or ""),
        },
    }


def handler(event, _context):
    headers = {str(k).lower(): v for k, v in (event.get("headers") or {}).items()}
    auth = headers.get("authorization") or ""
    if not auth.lower().startswith("bearer "):
        return deny("missing_bearer")
    token = auth[7:].strip()
    if not token or token.count(".") != 2:
        return deny("bad_token_format")
    try:
        key = jwk_client().get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            issuer=ISSUER,
            options={"require": ["exp", "iss", "sub"], "verify_aud": False},
        )
    except Exception as exc:  # noqa: BLE001
        return deny(f"jwt_invalid:{type(exc).__name__}")

    if claims.get("token_use") != "access":
        return deny("not_access_token")
    if claims.get("client_id") != CLIENT_ID:
        return deny("client_id_mismatch")
    if int(claims.get("exp") or 0) < int(time.time()) - 5:
        return deny("expired")
    return allow(claims, token)
