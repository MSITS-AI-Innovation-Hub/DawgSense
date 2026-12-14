#!/usr/bin/env python3
"""Run Cedric's Bedrock stage (Bedrockfunction.py) on the synthetic evaluation set, locally.

What runs where:
  - Claim extraction and comparison call Amazon Bedrock with YOUR current AWS session
    (AWS_PROFILE or portal env vars). Nothing else in AWS is touched: no S3, no DynamoDB,
    no Lambda. The module's S3 and DynamoDB clients are replaced by stubs.
  - Embeddings are skipped: local lexical similarity only (no Titan / invoke_model).
  - Responses are cached under eval/cache/ keyed by sha256(model + prompt + input).
    A rerun on the same inputs makes zero Bedrock calls.
  - Budget: max 60 Bedrock calls per case, 300 per eval run. One retry on throttling only.
  - Input is the gold transcript of each synthetic statement (turn_id = gold segmentId),
    so this measures the claim and comparison stage only. Transcription and diarization
    are NOT evaluated by this run.
  - Uses Cedric's own functions (extract_claims, embed, build_comparison_flags, cite).
    Pipeline: extract -> statement-level compare -> verify -> free timeline check;
    lexical top-K pairing is a fallback only. Extraction is parallel; compare stages
    stay sequential for budget safety.

Output (eval/runs/<stamp>-<label>/):
  raw/<case>.claims.json, raw/<case>.flags.json   Cedric's shape, as his Lambda would write
  pred/<case>.pred.json                            UI shape via cedric_mapper, for score.py
  results/metrics.json, report.json, report.md     from eval/score.py
  run.json                                          models, settings, counts, timing, usage

Usage (PowerShell, after pasting the portal credentials into the same window):
  pip install boto3
  python eval/run_cedric_local.py --dry-run            # plumbing test, no AWS calls
  python eval/run_cedric_local.py --cases eval-01      # one case first (ask before full eval)
  python eval/run_cedric_local.py                      # all four cases (ask first)
  python eval/run_cedric_local.py --with-speaker --label speaker   # variant, see below

--with-speaker is a VARIANT, not Cedric's code: each excerpt sent to the compare model also
carries the name of the person speaking, so "I" can be resolved. Run both and compare.

All numbers describe synthetic data. They are not evidence about performance on DPS material.
"""
import argparse
import concurrent.futures as cf
import datetime
import hashlib
import importlib.util
import json
import math
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
CACHE_DIR = os.path.join(HERE, "cache")
sys.path.insert(0, HERE)
import cedric_mapper  # noqa: E402
import score  # noqa: E402

DEFAULT_EXTRACT = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
DEFAULT_COMPARE = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
DEFAULT_REGION = "us-east-1"
DEFAULT_MAX_CASE = 60
DEFAULT_MAX_RUN = 300
STOP = set("a an the and or but of to in on at by for with from was were is are be been it this that i "
           "he she they we you my his her their our me him them as so then there here just".split())


class _Stub:
    """Stands in for S3 and DynamoDB so nothing outside Bedrock is touched."""

    def __getattr__(self, name):
        def fail(*a, **k):
            raise RuntimeError(f"S3/DynamoDB call '{name}' blocked in the local runner")
        return fail


class _FakeBedrock:
    """For --dry-run: deterministic fake answers, no network."""

    def __init__(self):
        self.calls = 0
        self.invoke_calls = 0

    def converse(self, **kw):
        self.calls += 1
        tool = kw["toolConfig"]["toolChoice"]["tool"]["name"]
        text = kw["messages"][0]["content"][0]["text"]
        if tool == "record_claims":
            body = text.split(">", 1)[1].rsplit("<", 1)[0]
            first = body.split(".")[0].strip() or body
            data = {"claims": [{"subject": "speaker", "action": "states", "claim_type": "action",
                                "hedged": False, "exact_quote": first}]}
        elif tool == "record_statement_conflicts":
            # Pair across statements (first claim in A with first claim in B). Taking the
            # first two claim ids overall can pick two claims from the same statement.
            block_a = re.search(r'<statement id="A"[^>]*>([\s\S]*?)</statement>', text)
            block_b = re.search(r'<statement id="B"[^>]*>([\s\S]*?)</statement>', text)
            ids_a = re.findall(r'<claim id="([^"]+)"', block_a.group(1) if block_a else "")
            ids_b = re.findall(r'<claim id="([^"]+)"', block_b.group(1) if block_b else "")
            conflicts = []
            if ids_a and ids_b:
                conflicts.append({
                    "claim_a_id": ids_a[0], "claim_b_id": ids_b[0],
                    "reason": "Dry run placeholder conflict.",
                })
            data = {"conflicts": conflicts}
        elif tool == "record_verification":
            data = {"verdict": "needs_review", "explanation": "Dry run placeholder verification."}
        else:
            data = {"label": "consistent", "confidence": "low", "explanation": "Dry run placeholder."}
        return {"stopReason": "tool_use",
                "output": {"message": {"content": [{"toolUse": {"input": data}}]}},
                "usage": {"inputTokens": 12, "outputTokens": 8}}

    def invoke_model(self, modelId, body):
        self.invoke_calls += 1
        text = json.loads(body)["inputText"]
        h = hashlib.sha256(text.encode()).digest()
        vec = [b / 255.0 for b in h] * 16
        norm = sum(v * v for v in vec) ** 0.5
        payload = json.dumps({"embedding": [v / norm for v in vec]}).encode()

        class _Body:
            def read(self_inner):
                return payload
        return {"body": _Body()}


def lexical_embed(text, dims=512):
    vec = [0.0] * dims
    for tok in re.findall(r"[a-z0-9:]+", text.lower()):
        if tok in STOP:
            continue
        tok = tok[:6] if len(tok) > 6 else tok
        vec[int(hashlib.md5(tok.encode()).hexdigest(), 16) % dims] += 1.0
    n = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / n for v in vec]


def file_cache_get(key):
    path = os.path.join(CACHE_DIR, f"{key}.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def file_cache_put(key, value):
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"{key}.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(value, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def load_cedric(region, extract_model, compare_model, embed_model, max_case, max_run):
    os.environ["BEDROCK_REGION"] = region
    os.environ.setdefault("AWS_REGION", region)
    os.environ.setdefault("AWS_DEFAULT_REGION", region)
    os.environ["EXTRACT_MODEL_ID"] = extract_model
    os.environ["COMPARE_MODEL_ID"] = compare_model
    os.environ["EMBED_MODEL_ID"] = embed_model
    os.environ["EMBEDDINGS"] = "lexical"
    os.environ["EXTRACT_MAX_TOKENS"] = "1500"
    os.environ["COMPARE_MAX_TOKENS"] = "800"
    os.environ["MAX_BEDROCK_CALLS_PER_CASE"] = str(max_case)
    os.environ["MAX_BEDROCK_CALLS_PER_RUN"] = str(max_run)
    os.environ.setdefault("DATA_BUCKET", "local-runner-not-used")
    os.environ.setdefault("AUDIT_TABLE", "local-runner-not-used")
    path = os.path.join(REPO, "Bedrockfunction.py")
    if not os.path.exists(path):
        sys.exit(f"Bedrockfunction.py not found at {path}. Pull Cedric's commit first.")
    # Fresh load so env changes apply even if a previous import exists.
    sys.modules.pop("bedrockfunction", None)
    spec = importlib.util.spec_from_file_location("bedrockfunction", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.s3 = _Stub()
    mod.ddb = _Stub()
    # Cost rule: lexical only, never Titan.
    mod.embed = lexical_embed
    mod.MIN_SIM = float(os.environ.get("LEXICAL_MIN_SIM", "0.12"))
    mod.configure_cache(file_cache_get, file_cache_put)
    mod.reset_usage(reset_run=True)
    return mod


def add_speaker_variant(mod):
    """Variant: pass the speaker name with each excerpt to the compare model."""
    mod.COMPARE_SYS = (mod.COMPARE_SYS + " Each excerpt has a speaker attribute naming the person who said "
                       "it. First person words such as I, me and my refer to that speaker.")

    def compare_once(a, b):
        attrs_a = mod._excerpt_attrs(a) + f' speaker="{a.get("speaker_name", "")}"'
        attrs_b = mod._excerpt_attrs(b) + f' speaker="{b.get("speaker_name", "")}"'
        text = (f'<excerpt {attrs_a}>{a["exact_quote"]}</excerpt>\n'
                f'<excerpt {attrs_b}>{b["exact_quote"]}</excerpt>')
        return mod.call_tool(mod.COMPARE_MODEL, mod.COMPARE_SYS, text, "record_comparison",
                             mod.COMPARE_SCHEMA, mod.COMPARE_MAX_TOKENS)
    mod.compare_once = compare_once


def build_turns(case):
    """Gold segments become Cedric's 'turns'. In video statements Speaker 1 is the interviewer."""
    turns = []
    for st in case["statements"]:
        for sg in st["segments"]:
            interviewer = st["kind"] == "video" and sg["speaker"] == "Speaker 1"
            turns.append({
                "turn_id": sg["segmentId"],
                "statement_id": st["statementId"],
                "speaker": "INTERVIEWER" if interviewer else st["speakerLabel"],
                "display_speaker": "Interviewer" if interviewer else st["speakerLabel"],
                "start_ms": int(round(sg["startSec"] * 1000)),
                "end_ms": int(round(sg["endSec"] * 1000)),
                "confidence": 1.0,
                "text": sg["text"],
            })
    return turns


def run_case(mod, case, workers, log):
    mod.reset_usage(reset_run=False)
    turns = build_turns(case)
    todo = [t for t in turns
            if (t.get("speaker") or "").upper() not in mod.SKIP_SPEAKERS and len(t["text"].split()) >= 4]
    claims, dropped, guardrail_or_empty = [], 0, 0
    with cf.ThreadPoolExecutor(workers) as ex:
        for t, (v, d) in zip(todo, ex.map(mod.extract_claims, todo)):
            claims += v
            dropped += d
            if not v and not d:
                guardrail_or_empty += 1
    for c in claims:
        c["speaker_name"] = next(t["display_speaker"] for t in turns if t["turn_id"] == c["turn_id"])
    with cf.ThreadPoolExecutor(workers) as ex:
        for c, vec in zip(claims, ex.map(lambda c: mod.embed(c["exact_quote"]), claims)):
            c["vec"] = vec
    log(f"  {case['caseId']}: {len(todo)} turns, {len(claims)} claims ({dropped} quotes dropped)")
    # Statement-level compare + verify are sequential inside build_comparison_flags so the
    # shared Bedrock budget and cache stay correct under the cost rules.
    flags, stage = mod.build_comparison_flags(case["caseId"], claims)
    # Stable ids for local runs (Lambda uses random uuids).
    for fl in flags:
        a_id = fl["claim_a"]["claim_id"]
        b_id = fl["claim_b"]["claim_id"]
        fl["flag_id"] = hashlib.sha256(f"{a_id}|{b_id}|{fl.get('label')}".encode()).hexdigest()[:10]
        fl["created_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for c in claims:
        c.pop("vec", None)
        c.pop("speaker_name", None)
    usage = {
        "calls": mod.usage["calls"], "cache_hits": mod.usage["cache_hits"],
        "input_tokens": mod.usage["input_tokens"], "output_tokens": mod.usage["output_tokens"],
        "retries": mod.usage["retries"], "run_calls": mod.usage["run_calls"],
        "est_cost_usd": round(mod.estimated_cost_usd(), 6),
        "by_stage": dict(mod.usage.get("by_stage") or {}),
        "pipeline": stage,
    }
    log(f"  {case['caseId']} usage: {mod.format_usage()}")
    counts = {"turns": len(todo), "claims": len(claims), "quotesDropped": dropped,
              "turnsWithoutClaims": guardrail_or_empty,
              "statementCandidates": stage.get("statement_candidates", 0),
              "lexicalCandidates": stage.get("lexical_candidates", 0),
              "verified": stage.get("verified", 0), "dropped": stage.get("dropped", 0),
              "timelineFlags": stage.get("timeline", 0),
              "flags": len(flags),
              "rawLabels": {lab: sum(1 for f in flags if f["label"] == lab) for lab in sorted({f["label"] for f in flags})},
              "usage": usage}
    return turns, claims, flags, counts


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--region", default=DEFAULT_REGION)
    ap.add_argument("--extract-model", default=DEFAULT_EXTRACT)
    ap.add_argument("--compare-model", default=DEFAULT_COMPARE)
    ap.add_argument("--embed-model", default="amazon.titan-embed-text-v2:0",
                    help="Ignored: embeddings are lexical-only under cost rules.")
    ap.add_argument("--cases", nargs="*", help="case ids, for example eval-01 (default: all)")
    ap.add_argument("--divergent-as", default="consistent", choices=["consistent", "potential_contradiction", "unrelated"])
    ap.add_argument("--with-speaker", action="store_true", help="variant: send speaker names to the compare model")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--label", default="baseline")
    ap.add_argument("--dry-run", action="store_true", help="fake Bedrock, no network, tests the plumbing")
    ap.add_argument("--out", help="output folder (default eval/runs/<stamp>-<label>)")
    ap.add_argument("--max-calls-per-case", type=int, default=DEFAULT_MAX_CASE)
    ap.add_argument("--max-calls-per-run", type=int, default=DEFAULT_MAX_RUN)
    ap.add_argument("--no-cache", action="store_true", help="disable eval/cache (still writes nothing useful for cost)")
    args = ap.parse_args(argv)

    if not args.dry_run and not os.environ.get("AWS_ACCESS_KEY_ID") and not os.environ.get("AWS_PROFILE"):
        sys.exit("No AWS credentials in this window. Set AWS_PROFILE or AWS credentials first.")
    mod = load_cedric(args.region, args.extract_model, args.compare_model, args.embed_model,
                      args.max_calls_per_case, args.max_calls_per_run)
    if args.no_cache:
        mod.configure_cache(None, None)
    if args.dry_run:
        mod.br = _FakeBedrock()
    if args.with_speaker:
        add_speaker_variant(mod)

    gold = score.load_gold(os.path.join(HERE, "dataset"))
    if args.cases:
        gold = [g for g in gold if g["caseId"] in args.cases]
        if not gold:
            sys.exit("No matching case ids.")
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    label = ("dryrun-" if args.dry_run else "") + args.label
    out = args.out or os.path.join(HERE, "runs", f"{stamp}-{label}")
    print(f"Running {len(gold)} case(s). Extract: {args.extract_model}  Compare: {args.compare_model}  "
          f"Embeddings: lexical (Titan skipped)  Region: {args.region}  "
          f"Variant: {'with speaker' if args.with_speaker else 'none (Cedric code as is)'}")
    print(f"Budget: {args.max_calls_per_case} calls/case, {args.max_calls_per_run} calls/run. "
          f"Cache: {'off' if args.no_cache else CACHE_DIR}")
    t0 = time.time()
    run = {"label": label, "startedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
           "source": "simulated" if args.dry_run else "model",
           "scope": "claim extraction and comparison only; gold transcripts used as input; "
                    "transcription and diarization not evaluated",
           "models": {"extract": args.extract_model, "compare": args.compare_model, "embed": "lexical"},
           "promptVersions": mod.PV, "variant": "with_speaker" if args.with_speaker else None,
           "settings": {"topK": mod.TOP_K, "minSim": mod.MIN_SIM, "divergentAs": args.divergent_as,
                        "region": args.region, "guardrail": bool(mod.GUARDRAIL_ID),
                        "extractMaxTokens": mod.EXTRACT_MAX_TOKENS,
                        "compareMaxTokens": mod.COMPARE_MAX_TOKENS,
                        "maxCallsPerCase": args.max_calls_per_case,
                        "maxCallsPerRun": args.max_calls_per_run,
                        "embeddings": "lexical"},
           "dataset": "synthetic evaluation set v1 (not DPS data)", "cases": {}}
    for case in gold:
        turns, raw_claims, raw_flags, counts = run_case(mod, case, args.workers, print)
        write_json(os.path.join(out, "raw", f"{case['caseId']}.claims.json"), raw_claims)
        write_json(os.path.join(out, "raw", f"{case['caseId']}.flags.json"), raw_flags)
        tmap = {t["turn_id"]: t for t in turns}
        claims, flags = cedric_mapper.map_case(case["caseId"], raw_claims, raw_flags, tmap, args.divergent_as)
        write_json(os.path.join(out, "pred", f"{case['caseId']}.pred.json"),
                   {"caseId": case["caseId"], "source": run["source"], "claims": claims, "flags": flags})
        run["cases"][case["caseId"]] = counts
    run["seconds"] = round(time.time() - t0, 1)
    run["usageTotal"] = {
        "run_calls": mod.usage["run_calls"],
        "input_tokens": sum(c["usage"]["input_tokens"] for c in run["cases"].values()),
        "output_tokens": sum(c["usage"]["output_tokens"] for c in run["cases"].values()),
        "cache_hits": sum(c["usage"]["cache_hits"] for c in run["cases"].values()),
        "est_cost_usd": round(sum(c["usage"]["est_cost_usd"] for c in run["cases"].values()), 6),
    }
    write_json(os.path.join(out, "run.json"), run)
    print(f"Done in {run['seconds']} s. Total: run_calls={run['usageTotal']['run_calls']} "
          f"input_tokens={run['usageTotal']['input_tokens']} "
          f"output_tokens={run['usageTotal']['output_tokens']} "
          f"cache_hits={run['usageTotal']['cache_hits']} "
          f"est_cost_usd={run['usageTotal']['est_cost_usd']:.6f}")
    print("Scoring...")
    score_argv = ["--pred", os.path.join(out, "pred"), "--out", os.path.join(out, "results")]
    if args.cases:
        # Only score the cases that were actually run (avoids counting held-out FN).
        score_argv += ["--cases", *args.cases]
    rc = score.main(score_argv)
    print(f"\nRun folder: {out}")
    print("Scope: comparison stage only. transcriptionAccuracy and diarizationErrorRate in metrics.json are NOT measured here.")
    return rc


if __name__ == "__main__":
    sys.exit(main())
