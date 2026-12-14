"""Unit tests for extract/compare prompts and forced pairing (mocked Bedrock)."""
import importlib
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
INFRA = os.path.dirname(HERE)
REPO = os.environ.get("TRUSTORY_REPO", os.path.dirname(INFRA))
sys.path[:0] = [os.path.join(INFRA, "lambda"), os.path.join(REPO, "eval"), REPO]

HAIKU = "us.anthropic.claude-haiku-4-5-20251001-v1:0"


@pytest.fixture()
def bf(monkeypatch):
    monkeypatch.setenv("EXTRACT_MODEL_ID", HAIKU)
    monkeypatch.setenv("COMPARE_MODEL_ID", HAIKU)
    monkeypatch.setenv("DATA_BUCKET", "t-work")
    monkeypatch.setenv("AUDIT_TABLE", "t-audit")
    monkeypatch.setenv("EMBEDDINGS", "lexical")
    monkeypatch.setenv("BEDROCK_REGION", "us-east-1")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("FORCE_PAIR_CAP", "3")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    import Bedrockfunction as mod
    importlib.reload(mod)
    mod.reset_usage(reset_run=True)
    mod.configure_cache(None, None)
    return mod


def _claim(cid, sid, quote, subject=None, time=None, location=None, object_=None, speaker=None):
    c = {
        "claim_id": cid,
        "statement_id": sid,
        "exact_quote": quote,
        "subject": subject or "Unknown",
        "time": time,
        "location": location,
        "object": object_,
        "speaker": speaker or subject or "Unknown",
        "speaker_name": speaker or subject or "Unknown",
    }
    c["vec"] = None  # filled by caller with bf.lexical_embed
    return c


def test_extract_and_compare_prompt_versions(bf):
    assert bf.PV["extract"] == "extract-v3"
    assert "woman in a red coat" in bf.EXTRACT_SYS
    assert "yellow vest" not in bf.EXTRACT_SYS
    assert bf.PV["compare"] == "compare-v2"
    assert "resolved to a proper name" in bf.EXTRACT_SYS
    assert "about 10:15 PM" in bf.EXTRACT_SYS or "10:15" in bf.EXTRACT_SYS
    assert "same subject or the same event" in bf.COMPARE_SYS
    assert "different people doing compatible things are unrelated" in bf.COMPARE_SYS
    assert "advisory" in bf.COMPARE_SYS.lower()


def test_parse_time_and_overlap(bf):
    assert 22 * 60 + 15 in bf.parse_time_minutes("22:15")
    assert 22 * 60 in bf.parse_time_minutes("about 10:00 PM")
    assert bf.times_overlap(bf.parse_time_minutes("22:00"), bf.parse_time_minutes("22:15"))
    assert bf.times_overlap(bf.parse_time_minutes("21:45-23:00"), bf.parse_time_minutes("22:15"))
    assert not bf.times_overlap(bf.parse_time_minutes("09:00"), bf.parse_time_minutes("14:00"))


def test_force_pair_same_subject_and_time(bf):
    claims = [
        _claim("a1", "S1", "I was home by 10:00 PM", subject="Eli Navarro", time="22:00",
               location="home", speaker="Eli Navarro"),
        _claim("b1", "S2", "I saw Eli near the pharmacy at about 10:15 PM",
               subject="Eli Navarro", time="22:15", location="pharmacy", speaker="Priya Shah"),
        _claim("b2", "S2", "The bakery was busy", subject="Priya Shah", time=None,
               location="bakery", speaker="Priya Shah"),
        _claim("c1", "S3", "I sat on my porch", subject="Gus Delaney", time="21:45-23:00",
               location="porch", speaker="Gus Delaney"),
    ]
    for c in claims:
        # Use distinct vectors so lexical top-K alone would not pair a1 with b1.
        c["vec"] = bf.lexical_embed(c["exact_quote"] + " " + c["claim_id"])
    bf.MIN_SIM = 0.99  # effectively disable lexical pairs
    bf.TOP_K = 3
    pairs = bf.candidate_pairs(claims)
    keys = {tuple(sorted((a["claim_id"], b["claim_id"]))) for a, b, _ in pairs}
    assert ("a1", "b1") in keys  # same subject + overlapping time
    # Different people with only weak lexical overlap should not be required; time overlap
    # between Eli 22:00 and Gus 21:45-23:00 may force a pair, which compare must treat as unrelated.
    assert bf.force_match_reason(claims[0], claims[1]) in ("subject", "time", "place_or_object")


def test_force_pair_cap(bf):
    a = _claim("a1", "S1", "Eli was at the pharmacy at 10:00 PM",
               subject="Eli Navarro", time="22:00", location="pharmacy", object_="bag")
    others = []
    for i in range(6):
        others.append(_claim(
            f"b{i}", "S2", f"Eli near pharmacy bag around ten claim {i}",
            subject="Eli Navarro", time="22:10", location="pharmacy", object_="bag",
            speaker="Priya Shah",
        ))
    claims = [a] + others
    for c in claims:
        c["vec"] = bf.lexical_embed("unrelated unique " + c["claim_id"])
    bf.MIN_SIM = 0.99
    pairs = [p for p in bf.candidate_pairs(claims) if "a1" in (p[0]["claim_id"], p[1]["claim_id"])]
    # a1 itself contributes up to FORCE_PAIR_CAP; partners may also force-back a1.
    assert len(pairs) >= bf.FORCE_PAIR_CAP
    assert len(pairs) <= len(others)


def test_extract_resolves_pronoun_subject(bf):
    class Mock:
        def converse(self, **kw):
            text = kw["messages"][0]["content"][0]["text"]
            assert 'speaker="Eli Navarro"' in text
            data = {"claims": [{
                "subject": "I", "action": "was home", "object": None,
                "location": "home", "time": "22:00", "claim_type": "time",
                "hedged": False, "exact_quote": "I was home by 10:00 PM",
            }]}
            return {"stopReason": "tool_use",
                    "output": {"message": {"content": [{"toolUse": {"input": data}}]}},
                    "usage": {"inputTokens": 10, "outputTokens": 10}}

    bf.br = Mock()
    turn = {"turn_id": "t1", "statement_id": "S1", "speaker": "Eli Navarro",
            "display_speaker": "Eli Navarro",
            "text": "I was home by 10:00 PM and watched television.",
            "start_ms": 0, "end_ms": 1000, "confidence": 1.0}
    claims, dropped = bf.extract_claims(turn)
    assert dropped == 0 and claims
    assert claims[0]["subject"] == "Eli Navarro"
    assert claims[0]["time"] == "22:00"


def test_compare_includes_subject_attrs(bf):
    seen = []

    class Mock:
        def converse(self, **kw):
            seen.append(kw["messages"][0]["content"][0]["text"])
            data = {"label": "unrelated", "confidence": "high",
                    "explanation": "Different people. Advisory only for human review."}
            return {"stopReason": "tool_use",
                    "output": {"message": {"content": [{"toolUse": {"input": data}}]}},
                    "usage": {"inputTokens": 5, "outputTokens": 5}}

    bf.br = Mock()
    a = _claim("a1", "S1", "I did not stop anywhere", subject="Eli Navarro", time="22:00")
    b = _claim("b1", "S3", "I sat on my porch", subject="Gus Delaney", time="21:45-23:00",
               location="porch")
    res = bf.compare(a, b)
    assert res["label"] == "unrelated"
    assert any('subject="Eli Navarro"' in t and 'subject="Gus Delaney"' in t for t in seen)


def test_place_object_force_match(bf):
    a = _claim("a1", "S1", "gray duffel bag", subject="Eli Navarro", object_="gray duffel bag")
    b = _claim("b1", "S2", "black bag", subject="Eli Navarro", object_="black bag")
    # bag token overlaps
    assert bf.share_place_or_object(a, b)
    a2 = _claim("a2", "S1", "at the pharmacy", subject="Eli Navarro", location="pharmacy")
    b2 = _claim("b2", "S3", "toward the pharmacy", subject="Eli Navarro", location="pharmacy")
    assert bf.force_match_reason(a2, b2) in ("subject", "place_or_object")


def test_candidate_pairs_respects_max_pairs_budget(bf):
    claims = []
    for i in range(8):
        claims.append(_claim(
            f"a{i}", "S1", f"Eli at pharmacy around ten {i}",
            subject="Eli Navarro", time="22:00", location="pharmacy", object_="bag",
        ))
        claims.append(_claim(
            f"b{i}", "S2", f"Eli near pharmacy bag ten {i}",
            subject="Eli Navarro", time="22:10", location="pharmacy", object_="bag",
            speaker="Priya Shah",
        ))
    for c in claims:
        c["vec"] = bf.lexical_embed(c["exact_quote"] + c["claim_id"])
    pairs = bf.candidate_pairs(claims, max_pairs=5)
    assert len(pairs) == 5
    # Subject-forced pairs should win over weaker ones when truncated.
    assert all(bf.same_subject(a, b) for a, b, _ in pairs)
