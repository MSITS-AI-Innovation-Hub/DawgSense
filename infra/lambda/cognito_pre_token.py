"""Cognito Pre Token Generation (V2_0) trigger.

API Gateway HTTP API JWT authorizers require an `aud` claim. Cognito access tokens
carry `client_id` (and custom scopes) but may omit `aud`. This trigger adds
`aud` = resource server identifier so access tokens validate at API Gateway.
"""


def handler(event, _context):
    audience = (event.get("callerContext") or {}).get("clientId")
    # Prefer the resource server id from env; fall back is set by CDK.
    import os

    api_audience = os.environ.get("API_AUDIENCE", "").strip()
    if not api_audience:
        return event

    version = str(event.get("version") or "1")
    if version.startswith("2"):
        details = event.setdefault("response", {}).setdefault(
            "claimsAndScopeOverrideDetails", {}
        )
        access = details.setdefault("accessTokenGeneration", {})
        claims = access.setdefault("claimsToAddOrOverride", {})
        claims["aud"] = api_audience
        # Keep client_id as Cognito already sets it; do not strip scopes.
    else:
        # V1 response shape (legacy)
        event.setdefault("response", {}).setdefault("claimsOverrideDetails", {}).setdefault(
            "claimsToAddOrOverride", {}
        )["aud"] = api_audience
    return event
