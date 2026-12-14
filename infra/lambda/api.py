"""TruStory HTTP API (API Gateway HTTP API, payload v2). Implements docs/api-contract.md.

Auth happens in the authorizer Lambda (authorizer.py) before this code runs.
Every response is JSON. Errors are {"error": {"code", "message"}} and never echo internals.
"""
import json
import os
import re
import traceback

import boto3

import auth_rbac
import common as c

INGEST_BUCKET = os.environ.get("INGEST_BUCKET", "")
EVIDENCE_BUCKET = os.environ.get("EVIDENCE_BUCKET", "")
WORK_BUCKET = os.environ.get("WORK_BUCKET", "")
ANALYSIS_FUNCTION = os.environ.get("ANALYSIS_FUNCTION", "")
INGEST_FUNCTION = os.environ.get("INGEST_FUNCTION", "")  # set in sandbox mode (no S3 notifications)
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(2 * 1024 ** 3)))
UPLOAD_URL_SECONDS = 900
MEDIA_URL_SECONDS = 300  # short lived GET for transcript review player
KINDS = {"video", "audio", "written", "notes"}
MEDIA_KINDS = {"video", "audio"}
ROLES = {"suspect", "witness", "officer", "other"}
USER_ROLES = {"investigator", "reviewer", "admin"}
VIDEO_EXT = (".mp4", ".mov")
AUDIO_EXT = (".mp3", ".m4a", ".wav")
MEDIA_EXT = VIDEO_EXT + AUDIO_EXT
DOC_EXT = (".txt", ".pdf", ".docx")
MEDIA_CONTENT_TYPE = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
}
# Amazon Transcribe MediaFormat. Task maps m4a to mp4 (also accepted as m4a by Transcribe).
MEDIA_FORMAT = {
    ".mp3": "mp3",
    ".mp4": "mp4",
    ".mov": "mp4",
    ".m4a": "mp4",
    ".wav": "wav",
}
FILE_NAME = re.compile(r"^[A-Za-z0-9 ._()-]{1,120}$")


_presign = None


def presign_client():
    """SigV4 on the regional endpoint. In us-east-1 the default client can produce SigV2 URLs,
    which sign Content-Type; browsers always send one, so uploads failed with SignatureDoesNotMatch.
    SigV4 query signing covers only the host header."""
    global _presign
    if _presign is None:
        from botocore.config import Config
        region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-east-1"
        _presign = boto3.client("s3", region_name=region, endpoint_url=f"https://s3.{region}.amazonaws.com",
                                config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
    return _presign


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def resp(status, body):
    return {"statusCode": status, "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
            "body": json.dumps(body, ensure_ascii=False)}


def body_of(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        import base64
        raw = base64.b64decode(raw).decode("utf-8")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise ApiError(400, "bad_request", "Body must be JSON.")
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "Body must be a JSON object.")
    return data


def need_case(case_id):
    case = c.get_case(case_id) if c.safe_id(case_id) else None
    if not case:
        raise ApiError(404, "not_found", "Case not found.")
    return case


def need_statement(stmt_id):
    st = c.get_statement(stmt_id) if c.safe_id(stmt_id) else None
    if not st:
        raise ApiError(404, "not_found", "Statement not found.")
    return st


def public_case(case):
    out = {k: v for k, v in case.items()
           if k not in ("pipeline", "analysisRunning", "analysisJobId", "analysisStatus")}
    return out


def current_user(event=None):
    """Resolve the caller. Cognito mode uses JWT claims; API key mode uses the shared USER row."""
    if event is not None:
        return auth_rbac.current_user_from_event(event)
    item = c.data_table().get_item(Key={"pk": "USER", "sk": "ME"}).get("Item")
    role = item["role"] if item else "investigator"
    return {"id": "api-user", "name": "Investigator", "role": role}


def audit_actor(event):
    return auth_rbac.actor_from_event(event)


# ------------------------------------------------------------------ handlers
def h_health(_e, _m):
    return 200, {"ok": True, "service": "trustory-api", "version": os.environ.get("APP_VERSION", "0.1.0")}


def h_metrics(_e, _m):
    m = c.get_json(WORK_BUCKET, "metrics/latest.json")
    if m is None:
        with open(os.path.join(os.path.dirname(__file__), "metrics_default.json"), encoding="utf-8") as f:
            m = json.load(f)
    m = dict(m)
    # Live overlay: attributionCoverage from current case flags (DPS target 100%).
    coverages = []
    complete = flags_n = 0
    for case in c.list_cases():
        flags = _results(case["id"], "flags")
        if not flags:
            continue
        cov = c.attribution_coverage(flags)
        coverages.append(cov["attributionCoverage"])
        complete += cov["complete"]
        flags_n += cov["flags"]
    if flags_n:
        m["attributionCoverage"] = round(complete / flags_n, 4)
        evaluated = dict(m.get("evaluated") or {})
        evaluated["attribution"] = True
        m["evaluated"] = evaluated
    elif coverages:
        m["attributionCoverage"] = round(sum(coverages) / len(coverages), 4)
    return 200, m


def h_me_get(e, _m):
    return 200, current_user(e)


def h_me_patch(e, _m):
    if auth_rbac.cognito_mode():
        raise ApiError(403, "forbidden", "Role is assigned by Cognito groups and cannot be switched here.")
    role = body_of(e).get("role")
    if role not in USER_ROLES:
        raise ApiError(400, "bad_request", "Unknown role.")
    c.data_table().put_item(Item={"pk": "USER", "sk": "ME", "role": role})
    return 200, current_user(e)


def h_cases_list(_e, _m):
    return 200, [public_case(x) for x in c.list_cases()]


def h_cases_create(e, _m):
    b = body_of(e)
    number = str(b.get("caseNumber") or "").strip()
    title = str(b.get("title") or "").strip()
    if not number or not title or len(number) > 60 or len(title) > 200:
        raise ApiError(400, "bad_request", "caseNumber and title are required (max 60 and 200 characters).")
    ts = c.now()
    case = {"id": c.new_case_id(), "caseNumber": c.clean(number), "title": c.clean(title),
            "status": "draft", "createdAt": ts, "updatedAt": ts, "statementIds": [],
            "summary": {"consistent": 0, "potentialContradiction": 0, "unrelated": 0, "needsReview": 0},
            "pipeline": c.pipeline_template()}
    if b.get("description"):
        case["description"] = c.clean(str(b["description"]))[:2000]
    c.put_case(case)
    c.append_audit(case["id"], "upload", case["id"], f"Created case {case['caseNumber']}", actor=audit_actor(e))
    return 201, public_case(case)


def h_case_get(_e, m):
    return 200, public_case(need_case(m[0]))


def h_case_patch(e, m):
    """Set case fields investigators may change. Currently: archived (bool).

    Archiving hides the case from dashboard defaults. Evidence objects, statement
    records, and the Evidence Integrity Ledger stay intact and still verify.
    """
    case = need_case(m[0])
    b = body_of(e)
    if "archived" not in b:
        raise ApiError(400, "bad_request", "Provide archived: true or false.")
    if not isinstance(b.get("archived"), bool):
        raise ApiError(400, "bad_request", "archived must be a boolean.")
    archived = bool(b["archived"])
    was = bool(case.get("archived"))
    if was == archived:
        return 200, public_case(case)
    updated = c.update_case(case["id"], archived=archived)
    action = "case_archived" if archived else "case_unarchived"
    detail = (f"Archived case {case['caseNumber']}" if archived
              else f"Unarchived case {case['caseNumber']}")
    c.append_audit(case["id"], action, case["id"], detail, actor=audit_actor(e))
    return 200, public_case(updated)


def h_uploads(e, m):
    case = need_case(m[0])
    b = body_of(e)
    name = str(b.get("fileName") or "")
    kind = b.get("kind") or "video"
    size = b.get("fileSizeBytes") or 0
    if not FILE_NAME.match(name):
        raise ApiError(400, "bad_request", "File name has unsupported characters.")
    if kind not in KINDS:
        raise ApiError(400, "bad_request", "Unknown statement kind.")
    ext = os.path.splitext(name.lower())[1]
    if kind in MEDIA_KINDS:
        # video kind accepts video + audio extensions (legacy WAV uploads used kind=video).
        # audio kind is for audio-only interviews (mp3, m4a, wav).
        allowed = AUDIO_EXT if kind == "audio" else MEDIA_EXT
        if ext not in allowed:
            raise ApiError(400, "unsupported_file",
                           f"Supported media: {', '.join(MEDIA_EXT)}; written {', '.join(DOC_EXT)}.")
    elif ext not in DOC_EXT:
        raise ApiError(400, "unsupported_file",
                       f"Supported media: {', '.join(MEDIA_EXT)}; written {', '.join(DOC_EXT)}.")
    if not isinstance(size, (int, float)) or size <= 0 or size > MAX_UPLOAD_BYTES:
        raise ApiError(400, "bad_request", "fileSizeBytes is missing or too large.")
    role = b.get("role") if b.get("role") in ROLES else "other"
    stmt_id = f"{case['id']}-S{len(case['statementIds']) + 1:03d}"
    key = f"cases/{case['id']}/{stmt_id}/{name}"
    st = {"id": stmt_id, "caseId": case["id"], "kind": kind,
          "title": c.clean(str(b.get("title") or name))[:200],
          "speakerLabel": c.clean(str(b.get("speakerLabel") or "Speaker"))[:120],
          "role": role, "fileName": name, "fileSizeBytes": int(size), "uploadedAt": c.now(),
          "uploadedBy": current_user(e)["name"], "processingStatus": "scanning", "scanResult": "pending",
          "objectKey": key, "evidenceSource": "backend"}
    if isinstance(b.get("durationSec"), (int, float)):
        st["durationSec"] = b["durationSec"]
    if isinstance(b.get("sha256"), str) and re.match(r"^[0-9a-f]{64}$", b["sha256"]):
        st["clientSha256"] = b["sha256"]
    c.put_statement(st)
    c.update_case(case["id"], statementIds=case["statementIds"] + [stmt_id])
    url = presign_client().generate_presigned_url("put_object", Params={"Bucket": INGEST_BUCKET, "Key": key},
                                                  ExpiresIn=UPLOAD_URL_SECONDS)
    c.append_audit(case["id"], "upload", stmt_id, f"Upload initiated for {name}", actor=audit_actor(e))
    return 200, {"uploadUrl": url, "evidenceId": stmt_id, "statement": public_statement(st)}


def media_url(st):
    """Short lived presigned GET for video/audio statements. Prefer the sealed evidence
    object (with version id) when present; otherwise the ingest upload. Written/notes
    statements have no playback URL. Buckets stay private; only this signed URL works."""
    if st.get("kind") not in MEDIA_KINDS:
        return None
    key = st.get("evidenceKey") or st.get("objectKey")
    if not key:
        return None
    params = {"Bucket": "", "Key": key}
    if st.get("versionId") and EVIDENCE_BUCKET:
        params["Bucket"] = EVIDENCE_BUCKET
        params["VersionId"] = st["versionId"]
    elif INGEST_BUCKET:
        params["Bucket"] = INGEST_BUCKET
    else:
        return None
    ext = os.path.splitext((st.get("fileName") or key).lower())[1]
    ctype = MEDIA_CONTENT_TYPE.get(ext)
    if ctype:
        params["ResponseContentType"] = ctype
    try:
        return presign_client().generate_presigned_url(
            "get_object", Params=params, ExpiresIn=MEDIA_URL_SECONDS)
    except Exception:
        print("media_url presign failed for", st.get("id"), traceback.format_exc())
        return None


def public_statement(st):
    out = {k: v for k, v in st.items()
           if k not in ("clientSha256", "pipelineStage", "jobIds", "error", "kmsSignature", "evidenceKey",
                        "ingestStarted")}
    url = media_url(st)
    if url:
        out["videoUrl"] = url
    return out


def kick_ingest(st):
    """Sandbox mode: start ingest once the browser upload is in the bucket. A conditional
    write makes sure it starts exactly once even if several polls arrive together."""
    if not INGEST_FUNCTION or st.get("processingStatus") != "scanning" or st.get("ingestStarted"):
        return st
    try:
        c.s3().head_object(Bucket=INGEST_BUCKET, Key=st["objectKey"])
    except c.ClientError:
        return st
    try:
        c.data_table().update_item(
            Key={"pk": f"CASE#{st['caseId']}", "sk": f"STMT#{st['id']}"},
            UpdateExpression="SET #s.ingestStarted = :t",
            ConditionExpression="attribute_not_exists(#s.ingestStarted)",
            ExpressionAttributeNames={"#s": "statement"}, ExpressionAttributeValues={":t": True})
    except c.ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return st
        raise
    boto3.client("lambda").invoke(FunctionName=INGEST_FUNCTION, InvocationType="Event", Payload=json.dumps(
        {"detail": {"bucket": {"name": INGEST_BUCKET}, "object": {"key": st["objectKey"]}}}).encode())
    st["ingestStarted"] = True
    return st


def h_statements(_e, m):
    need_case(m[0])
    return 200, [public_statement(kick_ingest(s)) for s in c.list_statements(m[0])]


def h_status(_e, m):
    st = kick_ingest(need_statement(m[0]))
    out = {"statementId": st["id"], "processingStatus": st["processingStatus"]}
    for k in ("scanResult", "pipelineStage", "jobIds", "error"):
        if st.get(k):
            out[k] = st[k]
    return 200, out


def h_evidence(_e, m):
    st = need_statement(m[0])
    if not st.get("sha256") or not st.get("versionId"):
        raise ApiError(404, "not_found", "No evidence record yet.")
    out = {"statementId": st["id"], "objectKey": st.get("evidenceKey", st["objectKey"]), "versionId": st["versionId"],
           "sha256": st["sha256"], "scanResult": st.get("scanResult", "pending"),
           "kmsSignaturePresent": bool(st.get("kmsSignaturePresent")),
           "signatureVerified": bool(st.get("signatureVerified"))}
    for k in ("objectLockRetainUntil", "hashedAt"):
        if st.get(k):
            out[k] = st[k]
    return 200, out


def h_transcript(_e, m):
    st = need_statement(m[0])
    segs = c.get_json(WORK_BUCKET, f"segments/{st['caseId']}/{st['id']}.json", [])
    edits = {i["sk"][5:]: i for i in c.list_items(st["caseId"], f"EDIT#{st['id']}-seg-")}
    for sg in segs:
        ed = edits.get(sg["id"])
        if ed:
            if ed.get("text") is not None:
                sg["originalText"], sg["text"], sg["edited"] = sg["text"], ed["text"], True
            if ed.get("speaker"):
                sg["speaker"] = ed["speaker"]
    return 200, segs


def h_segment_patch(e, m):
    seg_id = m[0]
    stmt_id = c.stmt_of_segment(seg_id)
    st = need_statement(stmt_id) if stmt_id else None
    if not st:
        raise ApiError(404, "not_found", "Segment not found.")
    segs = c.get_json(WORK_BUCKET, f"segments/{st['caseId']}/{st['id']}.json", [])
    seg = next((s for s in segs if s["id"] == seg_id), None)
    if not seg:
        raise ApiError(404, "not_found", "Segment not found.")
    b = body_of(e)
    key = {"pk": f"CASE#{st['caseId']}", "sk": f"EDIT#{seg_id}"}
    old = c.data_table().get_item(Key=key).get("Item") or {}
    item = dict(key)
    if b.get("edited") is False:
        c.data_table().delete_item(Key=key)
        c.append_audit(st["caseId"], "transcript_edit", seg_id, "Reverted transcript correction", actor=audit_actor(e))
        return 200, seg
    text = old.get("text")
    if b.get("text") is not None:
        text = c.clean(str(b["text"]))[:5000]
    speaker = old.get("speaker")
    if b.get("speaker"):
        speaker = c.clean(str(b["speaker"]))[:120]
    if text is not None:
        item["text"] = text
    if speaker:
        item["speaker"] = speaker
    c.data_table().put_item(Item=item)
    action = "speaker_relabel" if b.get("speaker") and b.get("text") is None else "transcript_edit"
    c.append_audit(st["caseId"], action, seg_id, "Reviewer correction saved. Original kept.", actor=audit_actor(e))
    out = dict(seg)
    if text is not None:
        out.update(originalText=seg["text"], text=text, edited=True)
    if speaker:
        out["speaker"] = speaker
    return 200, out


def _results(case_id, name):
    return c.get_json(WORK_BUCKET, f"results/{case_id}/ui-{name}.json", [])


def h_claims(_e, m):
    need_case(m[0])
    return 200, _results(m[0], "claims")


def h_flags(_e, m):
    need_case(m[0])
    flags = _results(m[0], "flags")
    reviews = {i["sk"][7:]: i for i in c.list_items(m[0], "REVIEW#")}
    for f in flags:
        r = reviews.get(f["id"])
        if r:
            for k in ("reviewStatus", "reviewerNote", "reviewedBy", "reviewedAt"):
                if r.get(k):
                    f[k] = r[k]
    return 200, flags


def h_attribution(_e, m):
    """Live per-case source attribution coverage (statement ID, speaker, timestamp or sentence)."""
    case = need_case(m[0])
    flags = _results(case["id"], "flags")
    out = c.attribution_coverage(flags)
    out["caseId"] = case["id"]
    return 200, out


def h_flag_patch(e, m):
    case_id = c.case_of(m[0])
    if not case_id:
        raise ApiError(404, "not_found", "Flag not found.")
    flags = _results(case_id, "flags")
    flag = next((f for f in flags if f["id"] == m[0]), None)
    if not flag:
        raise ApiError(404, "not_found", "Flag not found.")
    b = body_of(e)
    status = b.get("reviewStatus")
    if status is not None and status not in ("open", "confirmed", "dismissed"):
        raise ApiError(400, "bad_request", "Unknown review status.")
    key = {"pk": f"CASE#{case_id}", "sk": f"REVIEW#{m[0]}"}
    item = c.plain(c.data_table().get_item(Key=key).get("Item") or dict(key))
    if status:
        item["reviewStatus"] = status
    if b.get("reviewerNote") is not None:
        item["reviewerNote"] = c.clean(str(b["reviewerNote"]))[:2000]
    item["reviewedBy"], item["reviewedAt"] = current_user(e)["name"], c.now()
    c.data_table().put_item(Item=item)
    action = {"confirmed": "flag_confirmed", "dismissed": "flag_dismissed"}.get(status, "flag_note")
    c.append_audit(case_id, action, m[0], f"Flag review: {status or 'note added'}", actor=audit_actor(e))
    flag.update({k: item[k] for k in ("reviewStatus", "reviewerNote", "reviewedBy", "reviewedAt") if k in item})
    return 200, flag


def h_analyze(e, m):
    case = need_case(m[0])
    b = body_of(e)
    retry = bool(b.get("retry"))
    # Persist the request even when statements are still processing so the
    # statement-ready Lambda can start analysis once every file is ready.
    # Targeted SET so we do not race with try_claim_analysis_start.
    c.set_analysis_requested(case["id"])
    stmts = c.list_statements(case["id"])
    if not stmts:
        raise ApiError(409, "not_ready", "Upload at least two statements first.")
    waiting = [s["id"] for s in stmts if s["processingStatus"] not in ("ready", "quarantined", "failed")]
    if waiting:
        raise ApiError(409, "not_ready", "Some statements are still processing: " + ", ".join(waiting))
    if len([s for s in stmts if s["processingStatus"] == "ready"]) < 2:
        raise ApiError(409, "not_ready", "At least two statements must be ready to compare.")
    if case.get("analysisRunning") and not retry:
        return 200, {"jobId": case.get("analysisJobId", "running")}
    result = c.maybe_start_analysis(case["id"], actor=audit_actor(e), retry=retry)
    if not result:
        # Race: statements flipped out of ready between checks, or request not yet visible.
        raise ApiError(409, "not_ready", "Statements are not ready to compare yet.")
    return 200, {"jobId": result["jobId"]}


def h_pipeline(_e, m):
    case = need_case(m[0])
    for st in c.list_statements(case["id"]):
        kick_ingest(st)
    # Live Analyze navigates here without POSTing /analyze first. Treat pipeline
    # polling as the request so statement-ready (and this poll) can start once.
    if not case.get("analysisRequested"):
        c.set_analysis_requested(case["id"])
    started = c.maybe_start_analysis(case["id"])
    case = c.get_case(case["id"]) or case
    if started and started.get("started"):
        # Fresh pipeline stages after claim.
        case = c.get_case(case["id"]) or case
    return 200, case.get("pipeline") or c.pipeline_template()


def h_audit_case_get(_e, m):
    need_case(m[0])
    return 200, c.list_audit(m[0])


ALLOWED_CLIENT_ACTIONS = {"flag_note", "report_exported", "data_source_switched", "login"}


def h_audit_case_post(e, m):
    need_case(m[0])
    b = body_of(e)
    action = b.get("action") if b.get("action") in ALLOWED_CLIENT_ACTIONS else "flag_note"
    ev = c.append_audit(m[0], action, c.clean(str(b.get("target") or m[0]))[:120],
                        str(b.get("detail") or "Audit event"), actor=audit_actor(e))
    return 200, ev


def h_audit_all(_e, _m):
    return 200, c.list_audit(None)


def _verify(case_id):
    events = c.list_audit(case_id)
    ok, bad = c.verify_chain(events)
    out = {"eventCount": len(events), "headHash": events[-1]["hash"] if events else c.GENESIS,
           "verifiedAt": c.now(), "ok": ok}
    if case_id:
        out["caseId"] = case_id
    if bad:
        out["firstBadSeq"] = bad
    return out


def h_verify_case(_e, m):
    need_case(m[0])
    return 200, _verify(m[0])


def h_verify_all(_e, _m):
    cases = c.list_cases()
    results = [_verify(x["id"]) for x in cases]
    return 200, {"eventCount": sum(r["eventCount"] for r in results),
                 "headHash": results[0]["headHash"] if results else c.GENESIS,
                 "verifiedAt": c.now(), "ok": all(r["ok"] for r in results)}


def h_report(e, m):
    case = need_case(m[0])
    flags = _results(case["id"], "flags")
    c.append_audit(case["id"], "report_generated", case["id"], f"Generated advisory report for {case['caseNumber']}",
                   actor=audit_actor(e))
    return 200, {"caseId": case["id"], "generatedAt": c.now(), "title": f"Advisory report: Case {case['caseNumber']}",
                 "flagCount": len(flags), "advisoryNotice": c.ADVISORY}


SEG = r"([A-Za-z0-9_-]+)"
ROUTES = [
    ("GET", r"health", h_health), ("GET", r"metrics", h_metrics),
    ("GET", r"me", h_me_get), ("PATCH", r"me", h_me_patch),
    ("GET", r"audit", h_audit_all), ("POST", r"ledger/verify", h_verify_all),
    ("GET", r"cases", h_cases_list), ("POST", r"cases", h_cases_create),
    ("GET", rf"cases/{SEG}", h_case_get), ("PATCH", rf"cases/{SEG}", h_case_patch),
    ("POST", rf"cases/{SEG}/uploads", h_uploads),
    ("GET", rf"cases/{SEG}/statements", h_statements),
    ("GET", rf"cases/{SEG}/claims", h_claims),
    ("GET", rf"cases/{SEG}/flags", h_flags),
    ("GET", rf"cases/{SEG}/attribution", h_attribution),
    ("POST", rf"cases/{SEG}/analyze", h_analyze),
    ("GET", rf"cases/{SEG}/pipeline", h_pipeline),
    ("GET", rf"cases/{SEG}/audit", h_audit_case_get), ("POST", rf"cases/{SEG}/audit", h_audit_case_post),
    ("POST", rf"cases/{SEG}/report", h_report),
    ("POST", rf"cases/{SEG}/ledger/verify", h_verify_case),
    ("GET", rf"statements/{SEG}/status", h_status),
    ("GET", rf"statements/{SEG}/transcript", h_transcript),
    ("GET", rf"statements/{SEG}/evidence", h_evidence),
    ("PATCH", rf"segments/{SEG}", h_segment_patch),
    ("PATCH", rf"flags/{SEG}", h_flag_patch),
]
COMPILED = [(m, re.compile(f"^{p}$"), h) for m, p, h in ROUTES]


def handler(event, _context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = (event.get("rawPath") or "/").strip("/")
    stage = event.get("requestContext", {}).get("stage")
    if stage and stage != "$default" and path.startswith(stage + "/"):
        path = path[len(stage) + 1:]
    try:
        auth_rbac.enforce_route(event, method, path)
        allowed = False
        for m, rx, h in COMPILED:
            match = rx.match(path)
            if match:
                allowed = True
                if m == method:
                    status, body = h(event, match.groups())
                    return resp(status, body)
        if allowed:
            raise ApiError(405, "method_not_allowed", "Method not allowed.")
        raise ApiError(404, "not_found", "No such endpoint.")
    except auth_rbac.Forbidden as e:
        return resp(403, {"error": {"code": "forbidden", "message": e.message}})
    except ApiError as e:
        return resp(e.status, {"error": {"code": e.code, "message": e.message}})
    except Exception:
        print("Unhandled error:", traceback.format_exc())
        return resp(500, {"error": {"code": "internal_error", "message": "The request failed. See the server log."}})
