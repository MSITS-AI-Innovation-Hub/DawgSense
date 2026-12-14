"""Unit tests for statement-level compare, verification, and timeline (mocked Bedrock)."""
import importlib
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
INFRA = os.path.dirname(HERE)
REPO = os.environ.get("TRUSTORY_REPO", os.path.dirname(INFRA))
sys.path[:0] = [os.path.join(INFRA, "lambda"), os.path.join(REPO, "eval"), REPO]

HAIKU = "us.anthropic.claude-haiku-4-5-20251001-v1:0"


def _load_bf(monkeypatch, keep_consistent=False):
    monkeypatch.setenv("EXTRACT_MODEL_ID", HAIKU)
    monkeypatch.setenv("COMPARE_MODEL_ID", HAIKU)
    monkeypatch.setenv("DATA_BUCKET", "t-work")
    monkeypatch.setenv("AUDIT_TABLE", "t-audit")
    monkeypatch.setenv("EMBEDDINGS", "lexical")
    monkeypatch.setenv("BEDROCK_REGION", "us-east-1")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("VERIFY_MAX_TOKENS", "300")
    monkeypatch.setenv("STMT_COMPARE_MAX_TOKENS", "1500")
    monkeypatch.setenv("TIMELINE_NEAR_MINUTES", "30")
    monkeypatch.setenv("MAX_BEDROCK_CALLS_PER_CASE", "60")
    monkeypatch.setenv("MAX_BEDROCK_CALLS_PER_RUN", "300")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    if keep_consistent:
        monkeypatch.setenv("TRUSTORY_KEEP_CONSISTENT", "1")
    else:
        monkeypatch.delenv("TRUSTORY_KEEP_CONSISTENT", raising=False)
        monkeypatch.setenv("TRUSTORY_KEEP_CONSISTENT", "0")
    import Bedrockfunction as mod
    importlib.reload(mod)
    mod.reset_usage(reset_run=True)
    mod.configure_cache(None, None)
    return mod


@pytest.fixture()
def bf(monkeypatch):
    return _load_bf(monkeypatch, keep_consistent=False)


@pytest.fixture()
def bf_keep(monkeypatch):
    return _load_bf(monkeypatch, keep_consistent=True)


def _claim(cid, sid, quote, subject=None, time=None, location=None, action=None,
           speaker=None, claim_type="action", obj=None):
    c = {
        "claim_id": cid,
        "statement_id": sid,
        "exact_quote": quote,
        "subject": subject or "Unknown",
        "action": action or "states",
        "time": time,
        "location": location,
        "object": obj,
        "claim_type": claim_type,
        "speaker": speaker or subject or "Unknown",
        "speaker_name": speaker or subject or "Unknown",
        "start_ms": 0,
        "end_ms": 1000,
    }
    return c


class RoutingMock:
    """Routes by tool name with optional scripted responses."""

    def __init__(self, by_tool=None):
        self.calls = []
        self.by_tool = by_tool or {}

    def converse(self, **kw):
        self.calls.append(kw)
        tool = kw["toolConfig"]["toolChoice"]["tool"]["name"]
        if tool in self.by_tool:
            data = self.by_tool[tool]
            if callable(data):
                data = data(kw)
        elif tool == "record_statement_conflicts":
            data = {"conflicts": []}
        elif tool == "record_verification":
            data = {"verdict": "drop", "explanation": "No conflict."}
        else:
            data = {"label": "consistent", "confidence": "low", "explanation": "ok"}
        return {
            "stopReason": "tool_use",
            "output": {"message": {"content": [{"toolUse": {"input": data}}]}},
            "usage": {"inputTokens": 12, "outputTokens": 8},
        }

    def invoke_model(self, **kw):
        raise AssertionError("invoke_model must not be called under lexical embeddings")


def test_prompt_versions_include_stmt_and_verify(bf):
    assert bf.KEEP_CONSISTENT is False
    assert bf.PV["extract"] == "extract-v3"
    assert bf.PV["compare_stmt"] == "compare-stmt-v1"
    assert bf.PV["verify"] == "verify-v2"
    assert "Be generous" in bf.STMT_COMPARE_SYS or "generous" in bf.STMT_COMPARE_SYS.lower()
    assert "possible_contradiction" in bf.VERIFY_SYS
    assert "needs_review" in bf.VERIFY_SYS
    assert "Return consistent when" not in bf.VERIFY_SYS
    assert "are consistent, or lack a real conflict" in bf.VERIFY_SYS
    assert "compatible viewpoints" in bf.VERIFY_SYS
    assert "X was alone" in bf.VERIFY_SYS
    assert "unstated fact" in bf.VERIFY_SYS
    assert "consistent" not in bf.VERIFY_VERDICTS
    assert bf.VERIFY_MAX_TOKENS == 300


def test_prompt_versions_keep_consistent_on(bf_keep):
    assert bf_keep.KEEP_CONSISTENT is True
    assert bf_keep.PV["verify"] == "verify-v3"
    assert "Return consistent when" in bf_keep.VERIFY_SYS
    assert "consistent" in bf_keep.VERIFY_VERDICTS


def test_compare_statements_returns_claim_pairs(bf):
    a = _claim("a1", "S1", "I was home by 10:00 PM", subject="Eli Navarro",
               time="22:00", location="home")
    b = _claim("b1", "S2", "Eli was walking near the pharmacy at 10:15 PM",
               subject="Eli Navarro", time="22:15", location="pharmacy", speaker="Priya Shah")

    def stmt_resp(_kw):
        return {"conflicts": [{
            "claim_a_id": "a1", "claim_b_id": "b1",
            "reason": "Same person, different places near the same time.",
        }]}

    mock = RoutingMock({"record_statement_conflicts": stmt_resp})
    bf.br = mock
    rows, ok = bf.compare_statements([a], [b])
    assert ok is True
    assert len(rows) == 1
    assert rows[0]["a"]["claim_id"] == "a1"
    assert rows[0]["b"]["claim_id"] == "b1"
    assert rows[0]["source"] == "statement"
    assert mock.calls[0]["inferenceConfig"]["maxTokens"] == 1500
    assert mock.calls[0]["inferenceConfig"]["temperature"] == 0


def test_verify_candidate_verdicts(bf):
    a = _claim("a1", "S1", "home by ten", subject="Eli Navarro", time="22:00", location="home")
    b = _claim("b1", "S2", "at pharmacy", subject="Eli Navarro", time="22:15", location="pharmacy")

    mock = RoutingMock({"record_verification": {
        "verdict": "possible_contradiction",
        "explanation": "Same person cannot be home and at the pharmacy.",
    }})
    bf.br = mock
    res = bf.verify_candidate(a, b)
    assert res["label"] == "possible_contradiction"
    assert mock.calls[0]["inferenceConfig"]["maxTokens"] == 300

    mock2 = RoutingMock({"record_verification": {
        "verdict": "needs_review", "explanation": "Near times, different places.",
    }})
    bf.br = mock2
    res2 = bf.verify_candidate(a, b)
    assert res2["label"] == "needs_review"

    mock3 = RoutingMock({"record_verification": {
        "verdict": "drop", "explanation": "Different people.",
    }})
    bf.br = mock3
    assert bf.verify_candidate(a, b) is None


def test_verify_candidate_drops_consistent_when_flag_off(bf):
    a = _claim(
        "a1", "S1", "Just a gray duffel bag with my work clothes.",
        subject="Eli Navarro", claim_type="object", obj="gray duffel bag",
    )
    b = _claim(
        "b1", "S2", "Eli was carrying a black bag.",
        subject="Eli Navarro", claim_type="object", obj="black bag",
        speaker="Priya Shah",
    )
    mock = RoutingMock({"record_verification": {
        "verdict": "consistent",
        "explanation": "Both describe Eli carrying a bag.",
    }})
    bf.br = mock
    assert bf.verify_candidate(a, b) is None


def test_verify_candidate_keeps_same_subject_same_category_consistent(bf_keep):
    a = _claim(
        "a1", "S1", "Just a gray duffel bag with my work clothes.",
        subject="Eli Navarro", claim_type="object", obj="gray duffel bag",
    )
    b = _claim(
        "b1", "S2", "Eli was carrying a black bag.",
        subject="Eli Navarro", claim_type="object", obj="black bag",
        speaker="Priya Shah",
    )
    mock = RoutingMock({"record_verification": {
        "verdict": "consistent",
        "explanation": "Both describe Eli carrying a bag; colors can both be true if mistaken.",
    }})
    bf_keep.br = mock
    res = bf_keep.verify_candidate(a, b)
    assert res is not None
    assert res["label"] == "consistent"
    assert res["confidence"] == "medium"
    assert res["sameSubject"] is True
    assert res["prompt_version"] == "verify-v3"


def test_verify_candidate_drops_consistent_without_same_subject(bf_keep):
    a = _claim("a1", "S1", "I stayed home.", subject="Eli Navarro", claim_type="action")
    b = _claim(
        "b1", "S2", "I closed the bakery.", subject="Priya Shah",
        claim_type="action", speaker="Priya Shah",
    )
    mock = RoutingMock({"record_verification": {
        "verdict": "consistent", "explanation": "Compatible activities.",
    }})
    bf_keep.br = mock
    assert bf_keep.verify_candidate(a, b) is None


def test_verify_candidate_drops_consistent_with_different_category(bf_keep):
    a = _claim(
        "a1", "S1", "home by 10:00 PM", subject="Eli Navarro",
        time="22:00", claim_type="time",
    )
    b = _claim(
        "b1", "S2", "near the pharmacy side door", subject="Eli Navarro",
        location="pharmacy", claim_type="location", speaker="Priya Shah",
    )
    mock = RoutingMock({"record_verification": {
        "verdict": "consistent", "explanation": "Same person, different claim types.",
    }})
    bf_keep.br = mock
    assert bf_keep.verify_candidate(a, b) is None


def test_cap_consistent_flags_keeps_highest_confidence(bf_keep):
    def flag(label, confidence, sim=0.0):
        return {"label": label, "confidence": confidence, "similarity": sim}

    flags = (
        [flag("potential_contradiction", "medium")]
        + [flag("consistent", "low", i) for i in range(15)]
        + [flag("consistent", "high", i) for i in range(10)]
        + [flag("needs_review", "low")]
    )
    out = bf_keep._cap_consistent_flags(flags, limit=20)
    consistent = [f for f in out if f["label"] == "consistent"]
    assert len(consistent) == 20
    assert sum(1 for f in consistent if f["confidence"] == "high") == 10
    assert sum(1 for f in consistent if f["confidence"] == "low") == 10
    assert sum(1 for f in out if f["label"] == "potential_contradiction") == 1
    assert sum(1 for f in out if f["label"] == "needs_review") == 1


def test_generic_speaker_label_helpers(bf):
    assert bf.is_generic_speaker_label("Witness A")
    assert bf.is_generic_speaker_label("Witness A (Speaker 2)")
    assert bf.is_generic_speaker_label("Speaker 1")
    assert bf.is_generic_speaker_label("Subject")
    assert bf.is_generic_speaker_label("Other")
    assert bf.is_generic_speaker_label("E01-S1.clean.mp4")
    assert bf.is_generic_speaker_label("E01_S1_clean")
    assert not bf.is_generic_speaker_label("Eli Navarro")
    assert not bf.is_generic_speaker_label("Priya Shah")


def test_verify_drop_promotes_when_generic_speaker(bf):
    a = _claim(
        "a1", "S1", "Just a gray duffel bag with my work clothes.",
        subject="Witness A", speaker="Witness A (Speaker 2)",
    )
    b = _claim(
        "b1", "S2", "Yes, Eli was carrying a black bag.",
        subject="Eli Navarro", speaker="Priya Shah",
    )
    mock = RoutingMock({"record_verification": {
        "verdict": "drop",
        "explanation": "Bags carried by different people (Witness A vs Eli Navarro).",
    }})
    bf.br = mock
    res = bf.verify_candidate(a, b)
    assert res is not None
    assert res["label"] == "needs_review"
    assert res["confidence"] == "low"


def test_resolve_claim_subject_maps_pronouns(bf):
    c = _claim("a1", "S1", "I was home", subject="I", speaker="Eli Navarro (Speaker 2)")
    bf.resolve_claim_subject(c)
    assert c["subject"] == "Eli Navarro"


def test_timeline_flags_same_person_different_places(bf):
    claims = [
        _claim("a1", "S1", "I was home by 10:00 PM", subject="Eli Navarro",
               time="22:00", location="home", action="was home"),
        _claim("b1", "S2", "walking near the pharmacy at 10:15 PM", subject="Eli Navarro",
               time="22:15", location="pharmacy", action="walking", speaker="Priya Shah"),
        _claim("c1", "S3", "I sat on my porch", subject="Gus Delaney",
               time="22:00", location="porch", action="sat", speaker="Gus Delaney"),
    ]
    rows = bf.timeline_conflicts(claims, near_minutes=30)
    keys = {tuple(sorted((r["a"]["claim_id"], r["b"]["claim_id"]))) for r in rows}
    assert ("a1", "b1") in keys
    assert all(r["res"]["label"] == "needs_review" for r in rows)
    # Different people at same time should not flag.
    assert ("a1", "c1") not in keys


def test_build_flags_statement_then_verify_then_timeline(bf):
    claims = [
        _claim("a1", "S1", "I was home by 10:00 PM", subject="Eli Navarro",
               time="22:00", location="home", action="was home"),
        _claim("b1", "S2", "Eli walking near pharmacy at 10:15", subject="Eli Navarro",
               time="22:15", location="pharmacy", action="walking", speaker="Priya"),
    ]
    for c in claims:
        c["vec"] = bf.lexical_embed(c["exact_quote"] + c["claim_id"])

    def by_tool(kw):
        tool = kw["toolConfig"]["toolChoice"]["tool"]["name"]
        if tool == "record_statement_conflicts":
            return {"conflicts": [{
                "claim_a_id": "a1", "claim_b_id": "b1",
                "reason": "Home vs pharmacy near 10 PM.",
            }]}
        if tool == "record_verification":
            return {"verdict": "possible_contradiction",
                    "explanation": "Same person, incompatible places."}
        return {}

    mock = RoutingMock()
    mock.by_tool = {
        "record_statement_conflicts": lambda kw: by_tool(kw),
        "record_verification": lambda kw: by_tool(kw),
    }
    bf.br = mock
    bf.MIN_SIM = 0.99  # discourage lexical-only pairs
    flags, stage = bf.build_comparison_flags("case-x", claims)
    assert stage["statement_candidates"] >= 1
    assert any(f["label"] == "possible_contradiction" for f in flags)
    # Timeline also emits needs_review for the same pair; mapper dedupes later by label.
    assert stage["timeline"] >= 1
    tools = [c["toolConfig"]["toolChoice"]["tool"]["name"] for c in mock.calls]
    assert "record_statement_conflicts" in tools
    assert "record_verification" in tools
    assert "record_comparison" not in tools  # primary path no longer uses claim-pair compare


def test_empty_statement_conflicts_does_not_trigger_lexical(bf):
    """Valid empty conflicts is success: do not add lexical pairs on top."""
    claims = [
        _claim("a1", "S1", "shared exact pharmacy bag words", subject="Eli Navarro",
               time=None, location="pharmacy"),
        _claim("b1", "S2", "shared exact pharmacy bag words", subject="Eli Navarro",
               time=None, location="pharmacy", speaker="Priya"),
    ]
    shared = bf.lexical_embed("shared exact pharmacy bag words")
    for c in claims:
        c["vec"] = shared

    mock = RoutingMock({
        "record_statement_conflicts": {"conflicts": []},  # valid, empty
        "record_verification": {
            "verdict": "needs_review",
            "explanation": "Should not be reached for lexical-only pairs.",
        },
    })
    bf.br = mock
    bf.MIN_SIM = 0.0
    flags, stage = bf.build_comparison_flags("case-y", claims)
    assert stage["statement_candidates"] == 0
    assert stage["lexical_candidates"] == 0
    # Only timeline might still fire; no lexical verify candidates.
    assert all(f.get("candidate_source") != "lexical" for f in flags)


def test_lexical_fallback_when_statement_compare_invalid(bf):
    claims = [
        _claim("a1", "S1", "shared exact pharmacy bag words", subject="Eli Navarro",
               time=None, location="pharmacy"),
        _claim("b1", "S2", "shared exact pharmacy bag words", subject="Eli Navarro",
               time=None, location="pharmacy", speaker="Priya"),
    ]
    shared = bf.lexical_embed("shared exact pharmacy bag words")
    for c in claims:
        c["vec"] = shared

    mock = RoutingMock({
        # Missing conflicts key => invalid JSON for our parser.
        "record_statement_conflicts": {"not_conflicts": []},
        "record_verification": {
            "verdict": "needs_review",
            "explanation": "Same subject and place wording.",
        },
    })
    bf.br = mock
    bf.MIN_SIM = 0.0
    flags, stage = bf.build_comparison_flags("case-fail", claims)
    assert stage["lexical_candidates"] >= 1
    assert stage["verified"] >= 1
    assert any(f.get("candidate_source") == "lexical" for f in flags)


def test_lexical_fallback_when_statement_compare_returns_none(bf):
    claims = [
        _claim("a1", "S1", "shared exact pharmacy bag words", subject="Eli Navarro",
               location="pharmacy"),
        _claim("b1", "S2", "shared exact pharmacy bag words", subject="Eli Navarro",
               location="pharmacy", speaker="Priya"),
    ]
    shared = bf.lexical_embed("shared exact pharmacy bag words")
    for c in claims:
        c["vec"] = shared

    class NoneStmt(RoutingMock):
        def converse(self, **kw):
            self.calls.append(kw)
            tool = kw["toolConfig"]["toolChoice"]["tool"]["name"]
            if tool == "record_statement_conflicts":
                # Guardrail / no tool use => call_tool returns None
                return {"stopReason": "guardrail_intervened", "output": {"message": {"content": []}},
                        "usage": {"inputTokens": 5, "outputTokens": 1}}
            data = {"verdict": "drop", "explanation": "No conflict."}
            return {"stopReason": "tool_use",
                    "output": {"message": {"content": [{"toolUse": {"input": data}}]}},
                    "usage": {"inputTokens": 5, "outputTokens": 5}}

    bf.br = NoneStmt()
    bf.MIN_SIM = 0.0
    _flags, stage = bf.build_comparison_flags("case-none", claims)
    assert stage["lexical_candidates"] >= 1


def test_parse_statement_conflicts_validation(bf):
    assert bf.parse_statement_conflicts({"conflicts": []}) == ([], True)
    assert bf.parse_statement_conflicts(None)[1] is False
    assert bf.parse_statement_conflicts({"conflicts": "bad"})[1] is False
    assert bf.parse_statement_conflicts({"conflicts": [{"claim_a_id": "a", "claim_b_id": "b"}]})[1] is True
    assert bf.parse_statement_conflicts({"conflicts": [{"claim_a_id": "a"}]})[1] is False


def test_chunking_splits_large_claim_sets(bf):
    # Force tiny budget so two claims on each side still chunk.
    bf.STMT_COMPARE_TOKEN_BUDGET = 40
    claims_a = [
        _claim("a1", "S1", "alpha " * 40, subject="Eli Navarro", time="22:00"),
        _claim("a2", "S1", "bravo " * 40, subject="Eli Navarro", time="22:30"),
    ]
    claims_b = [
        _claim("b1", "S2", "charlie " * 40, subject="Eli Navarro", time="22:10", speaker="Priya"),
        _claim("b2", "S2", "delta " * 40, subject="Eli Navarro", time="22:40", speaker="Priya"),
    ]
    calls = {"n": 0}

    def stmt_resp(_kw):
        calls["n"] += 1
        return {"conflicts": []}

    bf.br = RoutingMock({"record_statement_conflicts": stmt_resp})
    rows, ok = bf.compare_statements(claims_a, claims_b)
    assert ok is True
    assert rows == []
    assert calls["n"] >= 2


def test_estimate_calls_helper_remaining(bf):
    assert bf.remaining_calls() == 60
    bf.usage["calls"] = 10
    bf.usage["run_calls"] = 10
    assert bf.remaining_calls() == 50
