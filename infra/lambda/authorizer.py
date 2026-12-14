"""HTTP API Lambda authorizer (simple responses). Accepts "Authorization: Bearer <key>" or
"X-Api-Key: <key>" and compares it in constant time with the key in Secrets Manager.

This is the PoC auth that matches the UI proxy (the key never reaches the browser).
The production path is Cognito with per user roles, see infra/README.md.
"""
import hashlib
import hmac
import os
import time

import boto3

import common  # noqa: F401  loads config.json settings in sandbox deployments

_cache = {"key": None, "at": 0.0}
TTL = 300


def _expected_hash():
    """Hash mode (sandbox): only the SHA-256 of the key is stored in AWS."""
    return os.environ.get("API_KEY_SHA256", "").strip().lower()


def _key():
    if _cache["key"] is None or time.time() - _cache["at"] > TTL:
        sm = boto3.client("secretsmanager")
        _cache["key"] = sm.get_secret_value(SecretId=os.environ["API_KEY_SECRET"])["SecretString"].strip()
        _cache["at"] = time.time()
    return _cache["key"]


def handler(event, _context):
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    supplied = headers.get("x-api-key") or ""
    auth = headers.get("authorization") or ""
    if not supplied and auth.lower().startswith("bearer "):
        supplied = auth[7:].strip()
    if not supplied:
        return {"isAuthorized": False}
    expected = _expected_hash()
    if expected:
        ok = hmac.compare_digest(hashlib.sha256(supplied.encode()).hexdigest(), expected)
    else:
        ok = hmac.compare_digest(supplied.encode(), _key().encode())
    return {"isAuthorized": ok}
