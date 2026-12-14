"""Unit tests for Cognito group RBAC (no AWS)."""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
INFRA = os.path.dirname(HERE)
sys.path[:0] = [os.path.join(INFRA, "lambda")]

import auth_rbac  # noqa: E402


def _event(groups, email="inv@example.com", sub="sub-123", body=None):
    claims = {
        "sub": sub,
        "email": email,
        "cognito:groups": groups,
    }
    ev = {
        "requestContext": {"authorizer": {"jwt": {"claims": claims}}},
        "body": body,
    }
    return ev


@pytest.fixture(autouse=True)
def cognito_env(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "cognito")


def test_role_priority_admin_over_investigator():
    assert auth_rbac.role_from_groups(["investigator", "admin"]) == "admin"


def test_actor_includes_email_and_sub():
    actor = auth_rbac.actor_from_event(_event(["investigator"]))
    assert actor == "inv@example.com (sub-123)"


def test_actor_uses_username_when_email_missing():
    ev = {
        "requestContext": {
            "authorizer": {
                "lambda": {
                    "sub": "sub-999",
                    "username": "reviewer@example.com",
                    "email": "",
                    "groups": "reviewer",
                }
            }
        }
    }
    assert auth_rbac.actor_from_event(ev) == (
        "reviewer@example.com (sub-999)"
    )


def test_reviewer_forbidden_from_create_case():
    with pytest.raises(auth_rbac.Forbidden):
        auth_rbac.require_capability(_event(["reviewer"]), "create_upload")


def test_investigator_may_create_case():
    assert auth_rbac.require_capability(_event(["investigator"]), "create_upload") == "investigator"


def test_reviewer_may_review_flags_but_not_metrics():
    assert auth_rbac.require_capability(_event(["reviewer"]), "review_flags") == "reviewer"
    with pytest.raises(auth_rbac.Forbidden):
        auth_rbac.require_capability(_event(["reviewer"]), "metrics")


def test_admin_may_view_metrics():
    assert auth_rbac.require_capability(_event(["admin"]), "metrics") == "admin"


def test_enforce_route_blocks_reviewer_analyze():
    with pytest.raises(auth_rbac.Forbidden):
        auth_rbac.enforce_route(_event(["reviewer"]), "POST", "cases/abc/analyze")


def test_enforce_route_allows_investigator_analyze():
    auth_rbac.enforce_route(_event(["investigator"]), "POST", "cases/abc/analyze")


def test_investigator_cannot_add_reviewer_note():
    body = '{"reviewerNote":"needs follow-up","reviewStatus":"confirmed"}'
    with pytest.raises(auth_rbac.Forbidden):
        auth_rbac.enforce_route(
            _event(["investigator"], body=body), "PATCH", "flags/f1"
        )


def test_investigator_flag_status_without_note_ok(monkeypatch):
    # Patch path uses event body; without reviewerNote, review_flags is enough.
    ev = _event(["investigator"], body='{"reviewStatus":"confirmed"}')
    auth_rbac.enforce_route(ev, "PATCH", "flags/f1")


def test_api_key_mode_skips_enforcement(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "apiKey")
    auth_rbac.enforce_route(_event(["reviewer"]), "POST", "cases")
