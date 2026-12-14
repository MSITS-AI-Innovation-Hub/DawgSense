"""Case analysis: runs Cedric's Bedrockfunction.py and turns its output into the UI contract.

What this wrapper adds around his lambda_handler:
  - Input: builds parsed/<case>/<statement>.json "turns" from the stored transcript segments
    WITH reviewer corrections applied, so a corrected word or speaker reaches the model.
  - Speaker roles: a turn is INTERVIEWER when a reviewer relabeled it so, or (no relabel) when
    that diarized speaker asks most of the questions. Every flag shows the diarized speaker too,
    for example "Eli Navarro (Speaker 2)", so the guess can be checked.
  - Audit: his audit() is redirected into the case hash chain.
  - Embeddings: default EMBEDDINGS=lexical uses a local vector and never calls Titan (cost rule).
    bedrock uses Titan. auto tries Titan once and falls back to lexical when unavailable.
  - Cost controls: sha256 response cache under cache/bedrock/ in the work bucket, per-case
    Bedrock call budget, token and estimated cost logging (Haiku 4.5 rates).
  - Output: results/<case>/ui-claims.json and ui-flags.json via cedric_mapper (attribution from
    the transcript, never from the model), case summary counts, and an integrity seal.
  - Errors: a Bedrock AccessDenied becomes a plain message in the pipeline view.
"""
import hashlib
import json
import math
import os
import re
from collections import Counter

from botocore.exceptions import ClientError

import common as c

WORK_BUCKET = os.environ["WORK_BUCKET"]
EMBEDDINGS = os.environ.get("EMBEDDINGS", "lexical")
DIVERGENT_AS = os.environ.get("DIVERGENT_AS", "consistent")
LEXICAL_MIN_SIM = float(os.environ.get("LEXICAL_MIN_SIM", "0.12"))
STOP = set("a an the and or but of to in on at by for with from was were is are be been it this that i "
           "he she they we you my his her their our me him them as so then there here just".split())
EVENT_MAP = {"ANALYSIS_STARTED": "processing_started", "ANALYSIS_COMPLETE": "processing_completed"}
CACHE_PREFIX = "cache/bedrock/"


def lexical_embed(text, dims=512):
    vec = [0.0] * dims
    for tok in re.findall(r"[a-z0-9:]+", text.lower()):
        if tok in STOP:
            continue
        tok = tok[:6] if len(tok) > 6 else tok
        vec[int(hashlib.md5(tok.encode()).hexdigest(), 16) % dims] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def build_turns(case_id, statements):
    turns, by_id = [], {}
    for st in statements:
        segs = c.get_json(WORK_BUCKET, f"segments/{case_id}/{st['id']}.json", [])
        edits = {i["sk"][5:]: i for i in c.list_items(case_id, f"EDIT#{st['id']}-seg-")}
        for sg in segs:
            ed = edits.get(sg["id"], {})
            sg["text"] = ed.get("text", sg["text"])
            sg["relabel"] = ed.get("speaker")
        interviewer = None
        if st["kind"] in ("video", "audio"):
            q = Counter()
            n = Counter()
            for sg in segs:
                n[sg["speaker"]] += 1
                q[sg["speaker"]] += sg["text"].count("?")
            if len(n) > 1:
                interviewer = max(n, key=lambda s: (q[s] / n[s], q[s]))
        st_turns = []
        for sg in segs:
            label = sg.get("relabel")
            if label:
                is_int = label.strip().lower() in ("interviewer", "investigator", "officer", "detective")
                display = label
            else:
                is_int = sg["speaker"] == interviewer
                display = "Interviewer" if is_int else (
                    f"{st['speakerLabel']} ({sg['speaker']})" if st["kind"] in ("video", "audio")
                    else st["speakerLabel"])
            t = {"turn_id": sg["id"], "statement_id": st["id"], "speaker": "INTERVIEWER" if is_int else display,
                 "display_speaker": display, "start_ms": int(round(sg["startSec"] * 1000)),
                 "end_ms": int(round(sg["endSec"] * 1000)), "confidence": sg.get("confidence"), "text": sg["text"]}
            if sg.get("locationLabel"):
                t["locationLabel"] = sg["locationLabel"]
            if sg.get("page") is not None:
                t["page"] = sg["page"]
            st_turns.append(t)
            by_id[t["turn_id"]] = t
        c.put_json(WORK_BUCKET, f"parsed/{case_id}/{st['id']}.json", {"turns": st_turns})
        turns += st_turns
    return turns, by_id


def _clear_parsed(case_id, keep):
    r = c.s3().list_objects_v2(Bucket=WORK_BUCKET, Prefix=f"parsed/{case_id}/")
    for o in r.get("Contents", []):
        if os.path.basename(o["Key"])[:-5] not in keep:
            c.s3().delete_object(Bucket=WORK_BUCKET, Key=o["Key"])


def _is_access_denied(exc):
    return isinstance(exc, ClientError) and exc.response["Error"]["Code"] in ("AccessDeniedException", "AccessDenied")


def _s3_cache_get(key):
    try:
        obj = c.s3().get_object(Bucket=WORK_BUCKET, Key=f"{CACHE_PREFIX}{key}.json")
        return json.loads(obj["Body"].read())
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("404", "NoSuchKey", "NotFound"):
            return None
        raise


def _s3_cache_put(key, value):
    c.put_json(WORK_BUCKET, f"{CACHE_PREFIX}{key}.json", value)


def handler(event, _context):
    case_id = event["case_id"]
    stmts = [s for s in c.list_statements(case_id) if s["processingStatus"] == "ready"]
    try:
        return _run(case_id, event.get("job_id", ""), stmts)
    except Exception as exc:  # report every failure in the pipeline view, never silently
        if _is_access_denied(exc):
            msg = ("Bedrock model access is not approved for this account yet. "
                   "No comparison results were produced.")
        elif isinstance(exc, RuntimeError) and "Bedrock budget exceeded" in str(exc):
            msg = str(exc)
        else:
            msg = "Analysis failed and was sent for review."
        print("Analysis error:", repr(exc))
        case = c.get_case(case_id) or {}
        running = [s["key"] for s in case.get("pipeline", []) if s["status"] == "running"] or ["claim_extraction"]
        c.set_stages(case_id, {k: {"status": "failed", "progress": 100, "detail": msg} for k in running},
                     case_status="failed")
        c.update_case(case_id, analysisRunning=False, analysisStatus="failed")
        c.append_audit(case_id, "processing_completed", case_id, f"{msg} ({type(exc).__name__})")
        return {"ok": False, "error": msg}


def _run(case_id, job_id, stmts):
    import Bedrockfunction as bf  # imported here so env vars are set before module init

    turns, turn_map = build_turns(case_id, stmts)
    _clear_parsed(case_id, {s["id"] for s in stmts})

    def audit(cid, ev, detail=None):
        c.append_audit(cid, EVENT_MAP.get(ev, "processing_completed"), cid,
                       f"{ev}: {json.dumps(detail or {}, ensure_ascii=False)}")
    bf.audit = audit
    bf.configure_cache(_s3_cache_get, _s3_cache_put)

    mode = {"used": EMBEDDINGS}
    if EMBEDDINGS in ("lexical", "skip"):
        # Cost rule: never attempt Titan / invoke_model.
        bf.embed, bf.MIN_SIM = lexical_embed, LEXICAL_MIN_SIM
        mode["used"] = "lexical"
    elif EMBEDDINGS == "bedrock":
        mode["used"] = "bedrock"
    elif EMBEDDINGS == "auto":
        bedrock_embed = bf.embed
        try:
            bedrock_embed("availability check")
            mode["used"] = "bedrock"
        except ClientError as exc:
            if not _is_access_denied(exc) and exc.response["Error"]["Code"] not in ("ValidationException", "ResourceNotFoundException"):
                raise
            bf.embed, bf.MIN_SIM = lexical_embed, LEXICAL_MIN_SIM
            mode["used"] = "lexical"
            c.append_audit(case_id, "processing_started", case_id,
                           "Embedding model not available. Candidate pairing uses local lexical similarity.")
    else:
        bf.embed, bf.MIN_SIM = lexical_embed, LEXICAL_MIN_SIM
        mode["used"] = "lexical"

    progress = {"embedded": False, "compared": False}
    orig_embed, orig_build = bf.embed, bf.build_comparison_flags

    def embed(text):
        if not progress["embedded"]:
            progress["embedded"] = True
            c.set_stages(case_id, {"claim_extraction": {"status": "done", "progress": 100},
                                   "semantic_retrieval": {"status": "running", "progress": 50,
                                                          "detail": f"Embeddings: {mode['used']}"}})
        return orig_embed(text)

    def build_comparison_flags(cid, claims):
        if not progress["compared"]:
            progress["compared"] = True
            c.set_stages(case_id, {"semantic_retrieval": {"status": "done", "progress": 100},
                                   "comparison": {"status": "running", "progress": 50,
                                                  "detail": "Statement-level compare and verification"}})
        return orig_build(cid, claims)
    bf.embed, bf.build_comparison_flags = embed, build_comparison_flags

    c.set_stages(case_id, {"claim_extraction": {"status": "running", "progress": 30,
                                                "detail": f"Model {bf.EXTRACT_MODEL}"}})
    stats = bf.lambda_handler({"case_id": case_id}, None)

    raw_claims = c.get_json(WORK_BUCKET, f"results/{case_id}/claims.json", [])
    raw_flags = c.get_json(WORK_BUCKET, f"results/{case_id}/flags.json", [])
    import cedric_mapper
    claims, flags = cedric_mapper.map_case(case_id, raw_claims, raw_flags, turn_map, DIVERGENT_AS)
    for f in flags:
        f["id"] = f"{case_id}-F{f['id']}"
    c.put_json(WORK_BUCKET, f"results/{case_id}/ui-claims.json", claims)
    c.put_json(WORK_BUCKET, f"results/{case_id}/ui-flags.json", flags)
    usage = (stats or {}).get("usage") or {
        "calls": bf.usage["calls"], "cache_hits": bf.usage["cache_hits"],
        "input_tokens": bf.usage["input_tokens"], "output_tokens": bf.usage["output_tokens"],
        "retries": bf.usage["retries"], "est_cost_usd": round(bf.estimated_cost_usd(), 6),
    }
    provenance = {"jobId": job_id, "extractModel": bf.EXTRACT_MODEL, "compareModel": bf.COMPARE_MODEL,
                  "embeddings": mode["used"], "promptVersions": bf.PV, "divergentAs": DIVERGENT_AS,
                  "topK": bf.TOP_K, "minSim": bf.MIN_SIM, "bedrockRegion": bf.REGION,
                  "extractMaxTokens": bf.EXTRACT_MAX_TOKENS, "compareMaxTokens": bf.COMPARE_MAX_TOKENS,
                  "usage": usage, "stats": stats, "finishedAt": c.now()}
    c.put_json(WORK_BUCKET, f"results/{case_id}/provenance.json", provenance)

    labels = Counter(f["label"] for f in flags)
    review = sum(1 for f in flags if f["label"] in ("potential_contradiction", "needs_review")
                 or f.get("orderDisagreement"))
    seal = hashlib.sha256(c.canonical_json({"claims": claims, "flags": flags}).encode("utf-8")).hexdigest()
    c.set_stages(case_id, {"semantic_retrieval": {"status": "done", "progress": 100},
                           "comparison": {"status": "done", "progress": 100,
                                          "detail": (f"{len(flags)} flags, {labels['potential_contradiction']} possible "
                                                     f"contradictions, {labels['needs_review']} needs review, "
                                                     f"{labels['consistent']} consistent")},
                           "report": {"status": "done", "progress": 100, "detail": "Advisory report available"},
                           "integrity_seal": {"status": "done", "progress": 100, "detail": f"Results SHA-256 {seal[:16]}..."}},
                 case_status="ready")
    c.update_case(case_id, analysisRunning=False, analysisStatus="completed",
                  summary={"consistent": labels["consistent"],
                           "potentialContradiction": labels["potential_contradiction"],
                           "unrelated": labels["unrelated"], "needsReview": review})
    c.append_audit(case_id, "processing_completed", case_id,
                   f"Results sealed. sha256 {seal}. {len(claims)} claims, {len(flags)} flags. "
                   f"Models {bf.EXTRACT_MODEL} and {bf.COMPARE_MODEL}, embeddings {mode['used']}. "
                   f"{bf.format_usage()}.")
    return {"ok": True, "claims": len(claims), "flags": len(flags), "usage": usage}
