"""Unit tests for Bedrock cost controls (mocked client, no real AWS / Bedrock calls)."""
import importlib
import json
import os
import sys

import pytest
from botocore.exceptions import ClientError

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
    monkeypatch.setenv("EXTRACT_MAX_TOKENS", "1500")
    monkeypatch.setenv("COMPARE_MAX_TOKENS", "800")
    monkeypatch.setenv("MAX_BEDROCK_CALLS_PER_CASE", "60")
    monkeypatch.setenv("MAX_BEDROCK_CALLS_PER_RUN", "300")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    import Bedrockfunction as mod
    importlib.reload(mod)
    mod.reset_usage(reset_run=True)
    mod.configure_cache(None, None)
    return mod


class MockBedrock:
    def __init__(self, responses=None, fail_codes=None):
        self.calls = []
        self.invoke_calls = []
        self._responses = list(responses or [])
        self._fail_codes = list(fail_codes or [])

    def converse(self, **kw):
        self.calls.append(kw)
        if self._fail_codes:
            code = self._fail_codes.pop(0)
            raise ClientError({"Error": {"Code": code, "Message": code}}, "Converse")
        if self._responses:
            return self._responses.pop(0)
        tool = kw["toolConfig"]["toolChoice"]["tool"]["name"]
        if tool == "record_claims":
            text = kw["messages"][0]["content"][0]["text"]
            if ">" in text and "<" in text:
                body = text.split(">", 1)[1].rsplit("<", 1)[0]
            else:
                body = text
            first = body.split(".")[0].strip() or body[:40]
            data = {"claims": [{"subject": "speaker", "action": "states", "claim_type": "action",
                                "hedged": False, "exact_quote": first}]}
        else:
            data = {"label": "consistent", "confidence": "low", "explanation": "Same event."}
        return {"stopReason": "tool_use",
                "output": {"message": {"content": [{"toolUse": {"input": data}}]}},
                "usage": {"inputTokens": 20, "outputTokens": 10}}

    def invoke_model(self, **kw):
        self.invoke_calls.append(kw)
        raise AssertionError("invoke_model must not be called when embeddings are lexical")


def test_lexical_skips_invoke_model(bf):
    mock = MockBedrock()
    bf.br = mock
    turn = {"turn_id": "t1", "statement_id": "s1", "speaker": "Alex", "text": "I left the shop at nine that night.",
            "start_ms": 0, "end_ms": 1000, "confidence": 1.0}
    claims, dropped = bf.extract_claims(turn)
    assert claims and dropped == 0
    vec = bf.embed(claims[0]["exact_quote"])
    assert len(vec) == 512
    assert abs(sum(v * v for v in vec) - 1.0) < 1e-6
    assert mock.invoke_calls == []
    assert mock.calls  # converse for extract only


def test_max_tokens_and_temperature(bf):
    mock = MockBedrock()
    bf.br = mock
    bf.call_tool(HAIKU, bf.EXTRACT_SYS, '<excerpt id="x">I was home by ten.</excerpt>',
                 "record_claims", bf.CLAIM_SCHEMA, bf.EXTRACT_MAX_TOKENS)
    assert mock.calls[0]["inferenceConfig"] == {"maxTokens": 1500, "temperature": 0}
    bf.call_tool(HAIKU, bf.COMPARE_SYS, "<excerpt id=\"a\">a</excerpt>\n<excerpt id=\"b\">b</excerpt>",
                 "record_comparison", bf.COMPARE_SCHEMA, bf.COMPARE_MAX_TOKENS)
    assert mock.calls[1]["inferenceConfig"] == {"maxTokens": 800, "temperature": 0}


def test_cache_avoids_bedrock_calls(bf, tmp_path):
    store = {}

    def get_fn(key):
        return store.get(key)

    def put_fn(key, value):
        store[key] = value

    bf.configure_cache(get_fn, put_fn)
    mock = MockBedrock()
    bf.br = mock
    args = (HAIKU, bf.EXTRACT_SYS, '<excerpt id="x">I left at nine.</excerpt>',
            "record_claims", bf.CLAIM_SCHEMA, 1500)
    r1 = bf.call_tool(*args)
    r2 = bf.call_tool(*args)
    assert r1 == r2
    assert len(mock.calls) == 1
    assert bf.usage["calls"] == 1
    assert bf.usage["cache_hits"] == 1
    assert bf.usage["input_tokens"] == 20
    assert bf.usage["output_tokens"] == 10


def test_budget_guard_per_case(bf, monkeypatch):
    monkeypatch.setenv("MAX_BEDROCK_CALLS_PER_CASE", "2")
    import Bedrockfunction as mod
    importlib.reload(mod)
    mod.reset_usage(reset_run=True)
    mod.configure_cache(None, None)
    mock = MockBedrock()
    mod.br = mock
    mod.call_tool(HAIKU, "sys", "a", "record_claims", mod.CLAIM_SCHEMA, 10)
    mod.call_tool(HAIKU, "sys", "b", "record_claims", mod.CLAIM_SCHEMA, 10)
    with pytest.raises(RuntimeError, match="max 2 calls per case"):
        mod.call_tool(HAIKU, "sys", "c", "record_claims", mod.CLAIM_SCHEMA, 10)
    assert len(mock.calls) == 2


def test_budget_guard_per_run(bf, monkeypatch):
    monkeypatch.setenv("MAX_BEDROCK_CALLS_PER_CASE", "100")
    monkeypatch.setenv("MAX_BEDROCK_CALLS_PER_RUN", "3")
    import Bedrockfunction as mod
    importlib.reload(mod)
    mod.reset_usage(reset_run=True)
    mod.configure_cache(None, None)
    mock = MockBedrock()
    mod.br = mock
    for i in range(3):
        mod.call_tool(HAIKU, "sys", f"t{i}", "record_claims", mod.CLAIM_SCHEMA, 10)
    with pytest.raises(RuntimeError, match="max 3 calls per eval run"):
        mod.call_tool(HAIKU, "sys", "overflow", "record_claims", mod.CLAIM_SCHEMA, 10)


def test_throttle_retries_once(bf, monkeypatch):
    monkeypatch.setattr(bf.time, "sleep", lambda _s: None)
    ok = {"stopReason": "tool_use",
          "output": {"message": {"content": [{"toolUse": {"input": {
              "claims": [{"subject": "s", "action": "a", "claim_type": "action",
                          "hedged": False, "exact_quote": "ok"}]}}}]}},
          "usage": {"inputTokens": 5, "outputTokens": 3}}

    class ThrottleThenOk:
        def __init__(self):
            self.n = 0
            self.calls = []

        def converse(self, **kw):
            self.calls.append(kw)
            self.n += 1
            if self.n == 1:
                raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow"}}, "Converse")
            return ok

    client = ThrottleThenOk()
    bf.br = client
    out = bf.call_tool(HAIKU, bf.EXTRACT_SYS, '<excerpt id="x">ok text here.</excerpt>',
                       "record_claims", bf.CLAIM_SCHEMA, 1500)
    assert out and len(client.calls) == 2
    assert bf.usage["calls"] == 1
    assert bf.usage["retries"] == 1


def test_non_throttle_errors_do_not_retry(bf):
    class AlwaysDenied:
        def __init__(self):
            self.calls = 0

        def converse(self, **kw):
            self.calls += 1
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Converse")

    client = AlwaysDenied()
    bf.br = client
    with pytest.raises(ClientError):
        bf.call_tool(HAIKU, "sys", "x", "record_claims", bf.CLAIM_SCHEMA, 10)
    assert client.calls == 1
    assert bf.usage["calls"] == 1  # reserved even on failure


def test_token_cost_logging(bf):
    mock = MockBedrock()
    bf.br = mock
    bf.call_tool(HAIKU, "sys", "one", "record_claims", bf.CLAIM_SCHEMA, 10)
    bf.call_tool(HAIKU, "sys", "two", "record_comparison", bf.COMPARE_SCHEMA, 10)
    assert bf.usage["input_tokens"] == 40
    assert bf.usage["output_tokens"] == 20
    # 40 * 1.10 / 1e6 + 20 * 5.50 / 1e6
    assert abs(bf.estimated_cost_usd() - (40 * 1.10 + 20 * 5.50) / 1e6) < 1e-12
    assert "est_cost_usd=" in bf.format_usage()


def test_candidate_pairs_top_k(bf):
    assert bf.TOP_K == 3
    claims = []
    for i, sid in enumerate(["s1", "s1", "s2", "s2", "s2", "s2"]):
        claims.append({
            "claim_id": f"c{i}", "statement_id": sid, "exact_quote": f"quote {i}",
            "vec": bf.lexical_embed(f"unique token{i} shop night bag"),
        })
    # Force high similarity by sharing vectors across statements.
    shared = bf.lexical_embed("shared exact same words here")
    for c in claims:
        c["vec"] = shared
    bf.MIN_SIM = 0.0
    pairs = bf.candidate_pairs(claims)
    # Each of 2 claims in s1 can pair with top 3 from s2 (4 available), unique undirected.
    assert pairs
    for a, b, sim in pairs:
        assert a["statement_id"] != b["statement_id"]


def test_extract_and_compare_use_haiku_caps(bf):
    mock = MockBedrock()
    bf.br = mock
    turn = {"turn_id": "t1", "statement_id": "s1", "speaker": "Alex",
            "text": "I left the shop at nine that night after closing.",
            "start_ms": 0, "end_ms": 2000, "confidence": 1.0}
    claims, _ = bf.extract_claims(turn)
    assert mock.calls[0]["modelId"] == HAIKU
    assert mock.calls[0]["inferenceConfig"]["maxTokens"] == 1500
    a, b = claims[0], dict(claims[0], claim_id="other", statement_id="s2", exact_quote=claims[0]["exact_quote"])
    bf.compare_once(a, b)
    assert mock.calls[-1]["modelId"] == HAIKU
    assert mock.calls[-1]["inferenceConfig"]["maxTokens"] == 800


def test_file_cache_roundtrip_eval_helper(tmp_path, monkeypatch):
    import run_cedric_local as runner
    monkeypatch.setattr(runner, "CACHE_DIR", str(tmp_path))
    payload = {"result": {"label": "consistent"}, "usage": {"inputTokens": 1, "outputTokens": 1}}
    runner.file_cache_put("abc", payload)
    assert runner.file_cache_get("abc") == payload
    assert runner.file_cache_get("missing") is None
