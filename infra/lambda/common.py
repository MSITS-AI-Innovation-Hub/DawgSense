"""Shared helpers for the TruStory backend Lambdas.

Data model (DynamoDB table DATA_TABLE, keys pk and sk):
  CASE#<caseId>  META             the case (gsi1pk "CASE", gsi1sk createdAt for listing)
  CASE#<caseId>  STMT#<stmtId>     a statement
  CASE#<caseId>  EDIT#<segmentId>  a reviewer correction of one transcript segment
  CASE#<caseId>  REVIEW#<flagId>   reviewer status and note for one flag
  USER           ME                the current role (API key auth has a single user)

Audit table AUDIT_TABLE (keys case_id, event_id): one tamper evident hash chain per case,
event_id is the zero padded sequence number. The hash uses the same canonical JSON as
src/lib/ledger.ts, so the UI and the API compute identical hashes.

Ids: case "c" + 10 hex. Statement "<caseId>-S001". Segment "<stmtId>-seg-<n>".
Flag "<caseId>-F<hex>". The case can always be derived from any id.
"""
import datetime
import hashlib
import json
import os
import re
import secrets

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

GENESIS = "0" * 64
ADVISORY = ("Advisory only. AI output requires human investigator review. "
            "Not a credibility or legal determination.")
_DASHES = {0x2014: ", ", 0x2013: "-"}

STAGES = [
    ("upload", "Upload received"), ("malware_scan", "Malware scan"),
    ("hash_and_lock", "Hash and Object Lock"), ("audio_extraction", "Audio extraction"),
    ("transcription", "Transcription"), ("diarization", "Speaker diarization"),
    ("claim_extraction", "Claim extraction"), ("semantic_retrieval", "Semantic retrieval"),
    ("comparison", "Statement comparison"), ("report", "Advisory report"),
    ("integrity_seal", "Integrity seal"),
]

# Sandbox deployments ship their settings in config.json next to this file (no Lambda
# environment variables, because they need kms:Decrypt). Real environment variables win.
_CONF = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
if os.path.exists(_CONF):
    with open(_CONF, encoding="utf-8") as _f:
        for _k, _v in json.load(_f).items():
            os.environ.setdefault(_k, str(_v))

_ddb = None
_s3 = None


def ddb():
    global _ddb
    if _ddb is None:
        _ddb = boto3.resource("dynamodb")
    return _ddb


def s3():
    global _s3
    if _s3 is None:
        _s3 = boto3.client("s3")
    return _s3


def data_table():
    return ddb().Table(os.environ["DATA_TABLE"])


def audit_table():
    return ddb().Table(os.environ["AUDIT_TABLE"])


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def clean(text):
    return (text or "").translate(_DASHES)


def new_case_id():
    return "c" + secrets.token_hex(5)


def case_of(any_id):
    m = re.match(r"^(c[0-9a-f]{10})(?:-|$)", any_id or "")
    return m.group(1) if m else None


def stmt_of_segment(segment_id):
    return segment_id.rsplit("-seg-", 1)[0] if "-seg-" in (segment_id or "") else None


SAFE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def safe_id(value):
    return bool(SAFE.match(value or ""))


# ------------------------------------------------------------------ json and decimals
def plain(value):
    """DynamoDB returns Decimal. Convert to int or float for JSON."""
    from decimal import Decimal
    if isinstance(value, list):
        return [plain(v) for v in value]
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


def to_ddb(value):
    from decimal import Decimal
    return json.loads(json.dumps(value), parse_float=Decimal)


# ------------------------------------------------------------------ cases and statements
def get_case(case_id):
    item = data_table().get_item(Key={"pk": f"CASE#{case_id}", "sk": "META"}).get("Item")
    return plain(item["case"]) if item else None


def put_case(case):
    data_table().put_item(Item={"pk": f"CASE#{case['id']}", "sk": "META", "gsi1pk": "CASE",
                                "gsi1sk": case["createdAt"], "case": to_ddb(case)})


def update_case(case_id, **fields):
    case = get_case(case_id)
    if not case:
        return None
    case.update(fields)
    case["updatedAt"] = now()
    put_case(case)
    return case


def statements_ready_for_analysis(stmts):
    """True when at least two statements are ready and none are still processing."""
    if not stmts:
        return False
    waiting = [s for s in stmts
               if s.get("processingStatus") not in ("ready", "quarantined", "failed")]
    if waiting:
        return False
    return sum(1 for s in stmts if s.get("processingStatus") == "ready") >= 2


def set_analysis_requested(case_id):
    """Mark Analyze as requested without rewriting the whole case document.

    A targeted SET avoids racing with try_claim_analysis_start (which also patches
    nested case attributes) and wiping analysisStatus / analysisJobId.
    """
    data_table().update_item(
        Key={"pk": f"CASE#{case_id}", "sk": "META"},
        UpdateExpression="SET #c.analysisRequested = :t, #c.updatedAt = :ts",
        ExpressionAttributeNames={"#c": "case"},
        ExpressionAttributeValues={":t": True, ":ts": now()},
    )


def try_claim_analysis_start(case_id):
    """Atomically claim the right to start analysis for a case.

    Sets analysisStatus from missing/not_started to starting. Returns a new job_id on
    success, or None when another caller already claimed (or analysis already started).
    """
    job_id = "job-" + secrets.token_hex(4)
    ts = now()
    try:
        data_table().update_item(
            Key={"pk": f"CASE#{case_id}", "sk": "META"},
            UpdateExpression=(
                "SET #c.analysisStatus = :starting, #c.analysisRunning = :true, "
                "#c.analysisJobId = :job, #c.updatedAt = :ts, #c.#st = :processing"
            ),
            ConditionExpression=(
                "attribute_not_exists(#c.analysisStatus) OR #c.analysisStatus = :not_started"
            ),
            ExpressionAttributeNames={"#c": "case", "#st": "status"},
            ExpressionAttributeValues={
                ":starting": "starting",
                ":not_started": "not_started",
                ":true": True,
                ":job": job_id,
                ":ts": ts,
                ":processing": "processing",
            },
        )
        return job_id
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return None
        raise


def invoke_analysis(case_id, job_id, actor="TruStory backend"):
    """After a successful claim: set pipeline stages, invoke analysis Lambda, audit."""
    analysis_fn = os.environ.get("ANALYSIS_FUNCTION") or ""
    if not analysis_fn:
        raise RuntimeError("ANALYSIS_FUNCTION is not configured")
    set_stages(case_id, {
        "claim_extraction": {"status": "running", "progress": 5, "detail": None},
        "semantic_retrieval": {"status": "pending", "progress": 0},
        "comparison": {"status": "pending", "progress": 0},
        "report": {"status": "pending", "progress": 0},
        "integrity_seal": {"status": "pending", "progress": 0},
    })
    boto3.client("lambda").invoke(
        FunctionName=analysis_fn,
        InvocationType="Event",
        Payload=json.dumps({"case_id": case_id, "job_id": job_id}).encode(),
    )
    append_audit(case_id, "processing_started", case_id, f"Analysis job {job_id} started",
                 actor=actor)
    return job_id


def maybe_start_analysis(case_id, actor="TruStory backend", retry=False):
    """Start analysis once if requested, statements are ready, and not yet started.

    Returns {"started": True, "jobId": ...} when this caller claimed and invoked,
    {"started": False, "jobId": ...} when already started (idempotent),
    or None when not ready / not requested.
    """
    case = get_case(case_id)
    if not case:
        return None
    if not case.get("analysisRequested") and not retry:
        return None
    stmts = list_statements(case_id)
    if not statements_ready_for_analysis(stmts):
        return None
    if retry:
        # Allow a deliberate retry after failure or completion by resetting the gate.
        status = case.get("analysisStatus")
        if status and status not in ("not_started",):
            update_case(case_id, analysisStatus="not_started", analysisRunning=False)
    job_id = try_claim_analysis_start(case_id)
    if not job_id:
        fresh = get_case(case_id) or case
        existing = fresh.get("analysisJobId")
        return {"started": False, "jobId": existing or "running"}
    invoke_analysis(case_id, job_id, actor=actor)
    return {"started": True, "jobId": job_id}


def list_cases():
    out, kw = [], {"IndexName": "gsi1", "KeyConditionExpression": Key("gsi1pk").eq("CASE"),
                   "ScanIndexForward": False}
    while True:
        r = data_table().query(**kw)
        out += [plain(i["case"]) for i in r["Items"]]
        if "LastEvaluatedKey" not in r:
            return out
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def get_statement(stmt_id):
    case_id = case_of(stmt_id)
    if not case_id:
        return None
    item = data_table().get_item(Key={"pk": f"CASE#{case_id}", "sk": f"STMT#{stmt_id}"}).get("Item")
    return plain(item["statement"]) if item else None


def put_statement(st):
    data_table().put_item(Item={"pk": f"CASE#{st['caseId']}", "sk": f"STMT#{st['id']}",
                                "statement": to_ddb(st)})


def update_statement(stmt_id, **fields):
    st = get_statement(stmt_id)
    if not st:
        return None
    st.update({k: v for k, v in fields.items() if v is not None})
    for k, v in fields.items():
        if v is None:
            st.pop(k, None)
    put_statement(st)
    return st


def list_items(case_id, prefix):
    out, kw = [], {"KeyConditionExpression": Key("pk").eq(f"CASE#{case_id}") & Key("sk").begins_with(prefix)}
    while True:
        r = data_table().query(**kw)
        out += [plain(i) for i in r["Items"]]
        if "LastEvaluatedKey" not in r:
            return out
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def list_statements(case_id):
    return sorted((i["statement"] for i in list_items(case_id, "STMT#")), key=lambda s: s["id"])


# ------------------------------------------------------------------ pipeline
def pipeline_template():
    return [{"key": k, "label": label, "status": "pending", "progress": 0} for k, label in STAGES]


def set_stages(case_id, updates, case_status=None):
    """updates: {stageKey: {"status": ..., "progress": ..., "detail": ..., "jobIds": ...}}"""
    case = get_case(case_id)
    if not case:
        return None
    stages = case.get("pipeline") or pipeline_template()
    for st in stages:
        if st["key"] in updates:
            st.update({k: v for k, v in updates[st["key"]].items() if v is not None})
    fields = {"pipeline": stages}
    if case_status:
        fields["status"] = case_status
    return update_case(case_id, **fields)


# ------------------------------------------------------------------ audit hash chain
def canonical_json(value):
    """Same output as canonicalJson in src/lib/ledger.ts (sorted keys, no spaces)."""
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{canonical_json(value[k])}"
                              for k in sorted(value)) + "}"
    if isinstance(value, list):
        return "[" + ",".join(canonical_json(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def event_hash(ev):
    payload = canonical_json({k: ev[k] for k in ("action", "actor", "detail", "prevHash", "seq",
                                                 "target", "timestamp")})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def append_audit(case_id, action, target, detail, actor="TruStory backend"):
    """Append one event to the case chain. Conditional put makes concurrent writers safe."""
    chain = case_id or "GLOBAL"
    for _ in range(8):
        last = audit_table().query(KeyConditionExpression=Key("case_id").eq(chain),
                                   ScanIndexForward=False, Limit=1)["Items"]
        seq = int(last[0]["seq"]) + 1 if last else 1
        ev = {"id": f"{chain}-E{seq:06d}", "timestamp": now(), "actor": actor, "action": action,
              "target": target, "detail": clean(detail)[:2000], "seq": seq,
              "prevHash": last[0]["hash"] if last else GENESIS}
        if case_id:
            ev["caseId"] = case_id
        ev["hash"] = event_hash(ev)
        try:
            audit_table().put_item(Item={"case_id": chain, "event_id": f"{seq:08d}", **ev},
                                   ConditionExpression="attribute_not_exists(event_id)")
            return ev
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
    raise RuntimeError("audit chain busy, retry")


def list_audit(case_id=None):
    if case_id:
        out, kw = [], {"KeyConditionExpression": Key("case_id").eq(case_id)}
        while True:
            r = audit_table().query(**kw)
            out += r["Items"]
            if "LastEvaluatedKey" not in r:
                break
            kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    else:
        out, kw = [], {}
        while True:
            r = audit_table().scan(**kw)
            out += r["Items"]
            if "LastEvaluatedKey" not in r or len(out) > 5000:
                break
            kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    events = [{k: v for k, v in plain(i).items() if k not in ("case_id", "event_id")} for i in out]
    if case_id:
        return sorted(events, key=lambda e: e["seq"])
    return sorted(events, key=lambda e: (e["timestamp"], e["id"]))


def verify_chain(events):
    """Returns (ok, first_bad_seq). Events of one chain, sorted by seq."""
    prev = GENESIS
    for i, ev in enumerate(events, 1):
        if ev["seq"] != i or ev["prevHash"] != prev or event_hash(ev) != ev["hash"]:
            return False, ev["seq"]
        prev = ev["hash"]
    return True, None


_SEG_NUM = re.compile(r"seg-(\d+)\s*$", re.I)


def _is_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def side_attributed(side):
    """Statement ID, speaker, and timestamp or sentence locator on one flag side."""
    if not isinstance(side, dict):
        return False
    if not (side.get("statementId") or "").strip():
        return False
    if not (side.get("speaker") or "").strip():
        return False
    has_time = _is_number(side.get("startSec")) and _is_number(side.get("endSec"))
    has_sentence = bool(_SEG_NUM.search(side.get("segmentId") or "")) or bool(
        (side.get("locationLabel") or "").strip()
    )
    return has_time or has_sentence


def attribution_coverage(flags):
    """Fraction of flags with source attribution on both sides (DPS target 1.0)."""
    flags = flags or []
    if not flags:
        return {"flags": 0, "complete": 0, "attributionCoverage": 0.0}
    complete = 0
    for f in flags:
        if side_attributed(f.get("a") or {}) and side_attributed(f.get("b") or {}):
            complete += 1
    return {
        "flags": len(flags),
        "complete": complete,
        "attributionCoverage": round(complete / len(flags), 4),
    }


# ------------------------------------------------------------------ S3 json
def get_json(bucket, key, default=None):
    try:
        return json.loads(s3().get_object(Bucket=bucket, Key=key)["Body"].read())
    except ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
            return default
        raise


def put_json(bucket, key, value):
    s3().put_object(Bucket=bucket, Key=key, Body=json.dumps(value, ensure_ascii=False).encode("utf-8"),
                    ContentType="application/json")
