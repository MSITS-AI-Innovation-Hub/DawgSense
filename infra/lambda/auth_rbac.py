"""Role-based access from Cognito JWT claims (cognito:groups).

When AUTH_MODE is not cognito, API key mode keeps the shared mock user and all
authenticated callers may use every endpoint (unchanged PoC behavior).

Capability matrix matches Settings PermissionsMatrix.
"""
from __future__ import annotations

import json
import os
import re

USER_ROLES = ("investigator", "reviewer", "admin")

# Settings capability matrix -> allowed roles
CAPABILITIES = {
    "create_upload": frozenset({"investigator", "admin"}),
    "edit_transcript": frozenset({"investigator", "admin"}),
    "review_flags": frozenset({"investigator", "reviewer", "admin"}),
    "reviewer_notes": frozenset({"reviewer", "admin"}),
    "reports": frozenset({"investigator", "reviewer", "admin"}),
    "audit": frozenset({"investigator", "reviewer", "admin"}),
    "metrics": frozenset({"admin"}),
    "settings": frozenset({"admin"}),
    "read": frozenset({"investigator", "reviewer", "admin"}),
    "analyze": frozenset({"investigator", "admin"}),
}

# method + path regex (same SEG style as api.ROUTES) -> required capability
# Health stays open to any authenticated caller (read).
_SEG = r"[A-Za-z0-9_-]+"
ROUTE_CAPS = [
    ("GET", re.compile(r"^health$"), "read"),
    ("GET", re.compile(r"^metrics$"), "metrics"),
    ("GET", re.compile(r"^me$"), "read"),
    ("PATCH", re.compile(r"^me$"), "settings"),
    ("GET", re.compile(r"^audit$"), "audit"),
    ("POST", re.compile(r"^ledger/verify$"), "audit"),
    ("GET", re.compile(r"^cases$"), "read"),
    ("POST", re.compile(r"^cases$"), "create_upload"),
    ("GET", re.compile(rf"^cases/{_SEG}$"), "read"),
    ("PATCH", re.compile(rf"^cases/{_SEG}$"), "create_upload"),
    ("POST", re.compile(rf"^cases/{_SEG}/uploads$"), "create_upload"),
    ("GET", re.compile(rf"^cases/{_SEG}/statements$"), "read"),
    ("GET", re.compile(rf"^cases/{_SEG}/claims$"), "read"),
    ("GET", re.compile(rf"^cases/{_SEG}/flags$"), "read"),
    ("GET", re.compile(rf"^cases/{_SEG}/attribution$"), "read"),
    ("POST", re.compile(rf"^cases/{_SEG}/analyze$"), "analyze"),
    ("GET", re.compile(rf"^cases/{_SEG}/pipeline$"), "read"),
    ("GET", re.compile(rf"^cases/{_SEG}/audit$"), "audit"),
    ("POST", re.compile(rf"^cases/{_SEG}/audit$"), "audit"),
    ("POST", re.compile(rf"^cases/{_SEG}/report$"), "reports"),
    ("POST", re.compile(rf"^cases/{_SEG}/ledger/verify$"), "audit"),
    ("GET", re.compile(rf"^statements/{_SEG}/status$"), "read"),
    ("GET", re.compile(rf"^statements/{_SEG}/transcript$"), "read"),
    ("GET", re.compile(rf"^statements/{_SEG}/evidence$"), "read"),
    ("PATCH", re.compile(rf"^segments/{_SEG}$"), "edit_transcript"),
    ("PATCH", re.compile(rf"^flags/{_SEG}$"), "review_flags"),
]


def auth_mode() -> str:
    return (os.environ.get("AUTH_MODE") or "apiKey").strip().lower()


def cognito_mode() -> bool:
    return auth_mode() == "cognito"


def _claims(event: dict) -> dict:
    """Merge JWT authorizer claims and Lambda authorizer context into one map."""
    auth = (event.get("requestContext") or {}).get("authorizer") or {}
    jwt = auth.get("jwt") or {}
    claims = dict(jwt.get("claims") or auth.get("claims") or {})
    # HTTP API Lambda authorizer (simple) puts custom context under .lambda
    lam = auth.get("lambda") if isinstance(auth.get("lambda"), dict) else {}
    if lam:
        if lam.get("sub"):
            claims["sub"] = lam["sub"]
        if lam.get("email"):
            claims["email"] = lam["email"]
        if lam.get("username"):
            claims["username"] = lam["username"]
        if lam.get("groups"):
            claims["cognito:groups"] = lam["groups"]
        if lam.get("client_id"):
            claims["client_id"] = lam["client_id"]
    # Some payloads flatten context onto authorizer itself.
    for key in ("sub", "email", "username", "groups", "client_id"):
        if key in auth and key not in claims and key != "jwt":
            claims[key if key != "groups" else "cognito:groups"] = auth[key]
    return claims


def _parse_groups(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            data = json.loads(text)
            if isinstance(data, list):
                return [str(x) for x in data]
        except ValueError:
            pass
    return [p.strip() for p in text.split(",") if p.strip()]


def role_from_groups(groups: list[str]) -> str | None:
    """Pick the highest-privilege matching group (admin > investigator > reviewer)."""
    lowered = {g.lower() for g in groups}
    for role in ("admin", "investigator", "reviewer"):
        if role in lowered:
            return role
    return None


def _display_email(claims: dict) -> str:
    """Prefer email claim; fall back to username when it is an email address."""
    email = (claims.get("email") or "").strip()
    if email:
        return email
    username = (claims.get("username") or "").strip()
    if username and "@" in username:
        return username
    return ""


def actor_from_event(event: dict) -> str:
    """Audit actor: email (or username-as-email) primary, sub secondary."""
    if not cognito_mode():
        return "Investigator"
    claims = _claims(event)
    email = _display_email(claims)
    sub = (claims.get("sub") or "").strip()
    if email and sub:
        return f"{email} ({sub})"
    if email:
        return email
    if sub:
        return f"sub:{sub}"
    return "unknown-user"


def current_user_from_event(event: dict) -> dict:
    """User object for GET /me and audit attribution."""
    if not cognito_mode():
        import common as c
        item = c.data_table().get_item(Key={"pk": "USER", "sk": "ME"}).get("Item")
        role = item["role"] if item and item.get("role") in USER_ROLES else "investigator"
        return {"id": "api-user", "name": "Investigator", "role": role}

    claims = _claims(event)
    groups = _parse_groups(claims.get("cognito:groups"))
    role = role_from_groups(groups) or "investigator"
    email = _display_email(claims)
    sub = (claims.get("sub") or "").strip() or "unknown"
    name = email or (claims.get("username") or "User")
    return {
        "id": sub,
        "name": name,
        "role": role,
        "email": email or None,
        "groups": groups,
        "authSource": "cognito",
        "roleReadOnly": True,
    }


class Forbidden(Exception):
    """Raised when a Cognito role lacks a capability. Mapped to HTTP 403 by api.handler."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def require_capability(event: dict, capability: str) -> str:
    """Return the caller's role or raise Forbidden."""
    if not cognito_mode():
        return current_user_from_event(event)["role"]

    user = current_user_from_event(event)
    role = user["role"]
    allowed = CAPABILITIES.get(capability, frozenset())
    if role not in allowed:
        raise Forbidden(
            f"Role {role} is not allowed to {capability.replace('_', ' ')}.",
        )
    return role


def capability_for_route(method: str, path: str) -> str | None:
    for m, rx, cap in ROUTE_CAPS:
        if m == method and rx.match(path):
            return cap
    return None


def enforce_route(event: dict, method: str, path: str) -> None:
    """Raise ApiError 403 when cognito mode and the role lacks the route capability."""
    if not cognito_mode():
        return
    cap = capability_for_route(method, path)
    if cap is None:
        return
    # Reviewer notes: investigators may confirm/dismiss but not set reviewerNote.
    if cap == "review_flags" and method == "PATCH" and path.startswith("flags/"):
        body = event.get("body") or ""
        if event.get("isBase64Encoded"):
            import base64
            body = base64.b64decode(body).decode("utf-8")
        note = None
        if body:
            try:
                data = json.loads(body)
                if isinstance(data, dict):
                    note = data.get("reviewerNote")
            except ValueError:
                pass
        if note is not None:
            require_capability(event, "reviewer_notes")
            # Still need review_flags for status changes; note-only is ok with reviewer_notes.
            user = current_user_from_event(event)
            if user["role"] in CAPABILITIES["reviewer_notes"]:
                return
    require_capability(event, cap)
