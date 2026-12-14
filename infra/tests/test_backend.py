"""End to end backend test on simulated AWS (moto). No real AWS calls, no Bedrock calls.

Flow: create case, presign upload, put bytes, ingest (hash, Object Lock copy), statement
processing (Transcribe JSON and TXT), analysis through Cedric's Bedrockfunction.py with a
fake Bedrock client, then read everything back through the API exactly as the UI would.
"""
import datetime
import hashlib
import importlib
import json
import os
import subprocess
import sys

import boto3
import pytest
from moto import mock_aws

HERE = os.path.dirname(os.path.abspath(__file__))
INFRA = os.path.dirname(HERE)
REPO = os.environ.get("TRUSTORY_REPO", os.path.dirname(INFRA))
sys.path[:0] = [os.path.join(INFRA, "lambda"), os.path.join(REPO, "eval"), REPO]

REGION = "us-east-2"
ENV = {"DATA_TABLE": "t-data", "AUDIT_TABLE": "t-audit", "INGEST_BUCKET": "t-ingest", "EVIDENCE_BUCKET": "t-evidence",
       "WORK_BUCKET": "t-work", "DATA_BUCKET": "t-work", "STATEMENT_STATE_MACHINE": "arn:aws:states:us-east-2:123456789012:stateMachine:x",
       "ANALYSIS_FUNCTION": "analysis", "MALWARE_SCAN": "false", "EXTRACT_MODEL_ID": "fake-extract",
       "COMPARE_MODEL_ID": "fake-compare", "EMBEDDINGS": "lexical", "BEDROCK_REGION": "us-east-1",
       "EXTRACT_MAX_TOKENS": "1500", "COMPARE_MAX_TOKENS": "800", "MAX_BEDROCK_CALLS_PER_CASE": "60",
       "AWS_DEFAULT_REGION": REGION, "AWS_REGION": REGION, "AWS_ACCESS_KEY_ID": "testing",
       "AWS_SECRET_ACCESS_KEY": "testing"}


@pytest.fixture()
def aws(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=REGION)
        ddb.create_table(TableName="t-data", BillingMode="PAY_PER_REQUEST",
                         AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("pk", "sk", "gsi1pk", "gsi1sk")],
                         KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
                         GlobalSecondaryIndexes=[{"IndexName": "gsi1", "Projection": {"ProjectionType": "ALL"},
                                                  "KeySchema": [{"AttributeName": "gsi1pk", "KeyType": "HASH"},
                                                                {"AttributeName": "gsi1sk", "KeyType": "RANGE"}]}])
        ddb.create_table(TableName="t-audit", BillingMode="PAY_PER_REQUEST",
                         AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("case_id", "event_id")],
                         KeySchema=[{"AttributeName": "case_id", "KeyType": "HASH"}, {"AttributeName": "event_id", "KeyType": "RANGE"}])
        s3 = boto3.client("s3", region_name=REGION)
        cfg = {"LocationConstraint": REGION}
        s3.create_bucket(Bucket="t-ingest", CreateBucketConfiguration=cfg)
        s3.create_bucket(Bucket="t-work", CreateBucketConfiguration=cfg)
        s3.create_bucket(Bucket="t-evidence", CreateBucketConfiguration=cfg, ObjectLockEnabledForBucket=True)
        s3.put_object_lock_configuration(Bucket="t-evidence", ObjectLockConfiguration={
            "ObjectLockEnabled": "Enabled", "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 7}}})
        import common
        import api
        common._ddb = common._s3 = None
        api._presign = None
        # moto applies the PutObject Object Lock header rule to CopyObject; real S3 does not.
        common.s3().meta.events.register("before-sign.s3.CopyObject",
                                         lambda request, **kw: request.headers.__setitem__("x-amz-sdk-checksum-algorithm", "SHA256"))
        started = []

        class FakeSfn:
            def start_execution(self, **kw):
                started.append(kw)
                return {"executionArn": "x"}

        class FakeLambda:
            def invoke(self, **kw):
                started.append(kw)
                return {}
        real_client = boto3.client

        def client(name, *a, **k):
            if name == "stepfunctions":
                return FakeSfn()
            if name == "lambda":
                return FakeLambda()
            return real_client(name, *a, **k)
        monkeypatch.setattr(boto3, "client", client)
        yield {"s3": s3, "started": started}


def call(method, path, body=None):
    import api
    ev = {"requestContext": {"http": {"method": method}, "stage": "$default"}, "rawPath": "/" + path,
          "body": json.dumps(body) if body is not None else None}
    r = api.handler(ev, None)
    return r["statusCode"], json.loads(r["body"])


def transcribe_json(turns):
    items, segs, t = [], [], 0.0
    for spk, text in turns:
        seg_items = []
        for w in text.split():
            punct = w[-1] if w[-1] in ".?," else None
            word = w.rstrip(".?,")
            items.append({"type": "pronunciation", "start_time": f"{t:.2f}", "end_time": f"{t + 0.4:.2f}",
                          "speaker_label": spk, "alternatives": [{"content": word, "confidence": "0.95"}]})
            seg_items.append({"start_time": f"{t:.2f}", "speaker_label": spk})
            t += 0.45
            if punct:
                items.append({"type": "punctuation", "alternatives": [{"content": punct, "confidence": "0.0"}]})
        segs.append({"speaker_label": spk, "items": seg_items})
        t += 0.5
    return {"results": {"items": items, "speaker_labels": {"segments": segs}}}


def upload(aws, case_id, name, kind, speaker, data):
    st, body = call("POST", f"cases/{case_id}/uploads",
                    {"fileName": name, "fileSizeBytes": len(data), "kind": kind, "speakerLabel": speaker,
                     "title": name, "role": "witness", "sha256": hashlib.sha256(data).hexdigest()})
    assert st == 200, body
    stmt = body["statement"]
    url = body["uploadUrl"]
    assert url.startswith("https://t-ingest.s3.us-east-2.amazonaws.com/") and stmt["processingStatus"] == "scanning"
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url and "X-Amz-SignedHeaders=host" in url
    assert "AWSAccessKeyId=" not in url and "content-type" not in url.lower()
    aws["s3"].put_object(Bucket="t-ingest", Key=stmt["objectKey"], Body=data)
    import ingest
    importlib.reload(ingest)
    ingest.handler({"detail": {"bucket": {"name": "t-ingest"}, "object": {"key": stmt["objectKey"]}}}, None)
    return stmt


def test_full_flow(aws):
    import common
    import process
    importlib.reload(process)

    st, case = call("POST", "cases", {"caseNumber": "eval-01", "title": "Synthetic burglary"})
    assert st == 201 and case["status"] == "draft"
    assert call("GET", "cases")[1][0]["id"] == case["id"]

    s1 = upload(aws, case["id"], "E01-S1.wav", "video", "Eli Navarro", b"RIFF fake audio one")
    s2 = upload(aws, case["id"], "E01-S3.txt", "written", "Gus Delaney",
                b"On Tuesday evening I sat on my porch on Mill Road.\n\nAt 10:15 PM I saw Eli walk past carrying a black backpack.")
    ev = call("GET", f"statements/{s1['id']}/evidence")[1]
    assert ev["sha256"] == hashlib.sha256(b"RIFF fake audio one").hexdigest()
    assert ev["versionId"] and ev["objectLockRetainUntil"] and ev["scanResult"] == "pending"
    assert len(aws["started"]) == 2

    listed = call("GET", f"cases/{case['id']}/statements")[1]
    by_id = {s["id"]: s for s in listed}
    vurl = by_id[s1["id"]].get("videoUrl")
    assert vurl and "X-Amz-Algorithm=AWS4-HMAC-SHA256" in vurl
    assert "X-Amz-Expires=300" in vurl
    assert "t-evidence.s3." in vurl and "versionId=" in vurl
    assert "videoUrl" not in by_id[s2["id"]]
    assert "evidenceKey" not in by_id[s1["id"]] and "clientSha256" not in by_id[s1["id"]]

    aws["s3"].put_object(Bucket="t-work", Key=f"transcripts/{case['id']}/{s1['id']}.json", Body=json.dumps(transcribe_json([
        ("spk_0", "Tell me where you were on Tuesday night?"),
        ("spk_1", "I left the diner at 9:30 PM and walked home carrying a gray duffel bag."),
        ("spk_0", "Did you stop anywhere?"),
        ("spk_1", "No. I was home by 10:00 PM.")])))
    process.handler({"action": "transcribing", "statementId": s1["id"], "jobName": "job-1"}, None)
    assert call("GET", f"statements/{s1['id']}/status")[1]["processingStatus"] == "transcribing"
    process.handler({"action": "transcript", "statementId": s1["id"]}, None)
    process.handler({"action": "document", "statementId": s2["id"], "bucket": "t-ingest", "key": s2["objectKey"]}, None)
    segs = call("GET", f"statements/{s1['id']}/transcript")[1]
    assert [s["speaker"] for s in segs] == ["Speaker 1", "Speaker 2", "Speaker 1", "Speaker 2"]
    assert segs[1]["text"].endswith("bag.") and segs[1]["startSec"] > 0
    doc = call("GET", f"statements/{s2['id']}/transcript")[1]
    assert len(doc) == 2 and doc[0]["speaker"] == "Gus Delaney"

    # reviewer correction is kept separately and reaches the analysis input
    st, seg = call("PATCH", f"segments/{segs[3]['id']}", {"text": "No. I was home by 10:30 PM."})
    assert st == 200 and seg["edited"] and seg["originalText"] == "No. I was home by 10:00 PM."
    assert call("GET", f"statements/{s1['id']}/transcript")[1][3]["text"].endswith("10:30 PM.")

    st, job = call("POST", f"cases/{case['id']}/analyze", {})
    assert st == 200 and job["jobId"].startswith("job-")
    assert call("GET", f"cases/{case['id']}")[1]["status"] == "processing"

    import run_cedric_local
    import analysis
    import Bedrockfunction as bf
    importlib.reload(bf)
    analysis.EMBEDDINGS = "lexical"
    bf.br = run_cedric_local._FakeBedrock()
    bf.MIN_SIM = -1.0
    out = analysis.handler({"case_id": case["id"], "job_id": job["jobId"]}, None)
    assert out["ok"], out
    parsed = json.loads(aws["s3"].get_object(Bucket="t-work", Key=f"parsed/{case['id']}/{s1['id']}.json")["Body"].read())
    speakers = {t["turn_id"].rsplit("-", 1)[1]: t["speaker"] for t in parsed["turns"]}
    assert speakers["0"] == "INTERVIEWER" and speakers["1"] == "Eli Navarro (Speaker 2)"
    assert parsed["turns"][3]["text"].endswith("10:30 PM.")

    flags = call("GET", f"cases/{case['id']}/flags")[1]
    claims = call("GET", f"cases/{case['id']}/claims")[1]
    assert flags and claims
    for f in flags:
        assert f["id"].startswith(case["id"] + "-F")
        assert f["label"] in ("consistent", "potential_contradiction", "needs_review", "unrelated")
        for side in (f["a"], f["b"]):
            assert side["statementId"] and side["segmentId"] and side["excerpt"] and side["speaker"]
            assert isinstance(side["startSec"], (int, float)) and isinstance(side["endSec"], (int, float))
        assert f["a"]["statementId"] < f["b"]["statementId"]
    c_after = call("GET", f"cases/{case['id']}")[1]
    assert c_after["status"] == "ready"
    three = sum(c_after["summary"][k] for k in ("consistent", "potentialContradiction", "unrelated"))
    needs_label = sum(1 for f in flags if f["label"] == "needs_review")
    assert three + needs_label == len(flags)
    assert c_after["summary"]["needsReview"] >= needs_label
    stages = {s["key"]: s["status"] for s in call("GET", f"cases/{case['id']}/pipeline")[1]}
    assert all(v == "done" for v in stages.values()), stages

    st, rev = call("PATCH", f"flags/{flags[0]['id']}", {"reviewStatus": "confirmed", "reviewerNote": "Checked"})
    assert st == 200 and rev["reviewStatus"] == "confirmed"
    assert call("GET", f"cases/{case['id']}/flags")[1][0]["reviewStatus"] == "confirmed"
    assert call("POST", f"cases/{case['id']}/report", {})[1]["flagCount"] == len(flags)

    audit = call("GET", f"cases/{case['id']}/audit")[1]
    assert [e["seq"] for e in audit] == list(range(1, len(audit) + 1))
    assert call("POST", f"cases/{case['id']}/ledger/verify", {})[1]["ok"] is True

    attr = call("GET", f"cases/{case['id']}/attribution")[1]
    assert attr["flags"] == len(flags)
    assert attr["complete"] == len(flags)
    assert attr["attributionCoverage"] == 1.0

    # tamper with one stored event: verification must fail at exactly that event
    tbl = common.audit_table()
    tbl.update_item(Key={"case_id": case["id"], "event_id": "00000003"}, UpdateExpression="SET detail = :d",
                    ExpressionAttributeValues={":d": "altered"})
    v = call("POST", f"cases/{case['id']}/ledger/verify", {})[1]
    assert v["ok"] is False and v["firstBadSeq"] == 3


def test_audit_event_completeness(aws):
    """Full case flow leaves every expected audit milestone in order with no seq gaps."""
    import common
    import process
    importlib.reload(process)

    st, case = call("POST", "cases", {"caseNumber": "audit-01", "title": "Synthetic audit completeness"})
    assert st == 201
    s1 = upload(aws, case["id"], "A01-S1.wav", "video", "Alex Rivera", b"RIFF fake audio audit")
    s2 = upload(aws, case["id"], "A01-S2.txt", "written", "Blake Quinn",
                b"I saw Alex near the corner store after ten.\n\nAlex carried a dark backpack.")

    aws["s3"].put_object(Bucket="t-work", Key=f"transcripts/{case['id']}/{s1['id']}.json", Body=json.dumps(transcribe_json([
        ("spk_0", "Where were you after ten?"),
        ("spk_1", "I walked straight home and stayed in."),
    ])))
    process.handler({"action": "transcribing", "statementId": s1["id"], "jobName": "job-a"}, None)
    process.handler({"action": "transcript", "statementId": s1["id"]}, None)
    process.handler({"action": "document", "statementId": s2["id"], "bucket": "t-ingest", "key": s2["objectKey"]}, None)
    segs = call("GET", f"statements/{s1['id']}/transcript")[1]
    assert call("PATCH", f"segments/{segs[1]['id']}", {"text": "I walked home by 10:30 PM."})[0] == 200
    assert call("PATCH", f"segments/{segs[1]['id']}", {"speaker": "Alex Rivera"})[0] == 200

    st, job = call("POST", f"cases/{case['id']}/analyze", {})
    assert st == 200
    import run_cedric_local
    import analysis
    import Bedrockfunction as bf
    importlib.reload(bf)
    analysis.EMBEDDINGS = "lexical"
    bf.br = run_cedric_local._FakeBedrock()
    bf.MIN_SIM = -1.0
    out = analysis.handler({"case_id": case["id"], "job_id": job["jobId"]}, None)
    assert out["ok"], out
    flags = call("GET", f"cases/{case['id']}/flags")[1]
    assert flags
    assert call("PATCH", f"flags/{flags[0]['id']}", {"reviewStatus": "confirmed", "reviewerNote": "Checked"})[0] == 200
    assert call("PATCH", f"flags/{flags[0]['id']}", {"reviewStatus": "dismissed"})[0] == 200
    assert call("PATCH", f"flags/{flags[0]['id']}", {"reviewerNote": "Note only"})[0] == 200
    assert call("POST", f"cases/{case['id']}/report", {})[0] == 200
    assert call("POST", f"cases/{case['id']}/audit",
                {"action": "report_exported", "target": case["id"], "detail": "Exported advisory report (md)."})[0] == 200

    audit = call("GET", f"cases/{case['id']}/audit")[1]
    assert [e["seq"] for e in audit] == list(range(1, len(audit) + 1))
    assert call("POST", f"cases/{case['id']}/ledger/verify", {})[1]["ok"] is True

    actions = [e["action"] for e in audit]
    details = " | ".join((e.get("detail") or "") for e in audit)

    def first(action, detail_substr=None):
        for i, e in enumerate(audit):
            if e["action"] != action:
                continue
            if detail_substr is None or detail_substr in (e.get("detail") or ""):
                return i
        return None

    # Expected milestones in order (scan/hash/sign are recorded as upload seal details).
    idxs = [
        first("upload", "Created case"),
        first("upload", "Upload initiated"),
        first("upload", "Evidence sealed"),
        first("processing_started", "Transcription job"),
        first("processing_completed", "Transcript ready"),
        first("processing_completed", "Document text ready"),
        first("transcript_edit"),
        first("speaker_relabel"),
        first("processing_started", "Analysis job"),
        first("processing_completed", "Results sealed"),
        first("flag_confirmed"),
        first("flag_dismissed"),
        first("flag_note"),
        first("report_generated"),
        first("report_exported"),
    ]
    assert all(i is not None for i in idxs), {"actions": actions, "details": details, "idxs": idxs}
    assert idxs == sorted(idxs), {"idxs": idxs, "actions": actions}
    assert "KMS signature" in details or "Evidence sealed" in details
    assert "sha256" in details.lower()


def test_errors_and_validation(aws):
    assert call("GET", "health")[1]["ok"] is True
    assert call("GET", "cases/doesnotexist")[0] == 404
    assert call("DELETE", "cases")[0] == 405
    assert call("GET", "nope")[0] == 404
    assert call("POST", "cases", {"title": "x"})[0] == 400
    case = call("POST", "cases", {"caseNumber": "A1", "title": "T"})[1]
    assert call("POST", f"cases/{case['id']}/uploads", {"fileName": "../../etc/passwd", "fileSizeBytes": 3, "kind": "video"})[0] == 400
    assert call("POST", f"cases/{case['id']}/uploads", {"fileName": "a.exe", "fileSizeBytes": 3, "kind": "video"})[0] == 400
    assert call("POST", f"cases/{case['id']}/analyze", {})[0] == 409
    m = call("GET", "metrics")[1]
    assert "transcriptionAccuracy" in m and "evaluated" in m
    assert call("PATCH", "me", {"role": "reviewer"})[1]["role"] == "reviewer"
    assert call("PATCH", "me", {"role": "root"})[0] == 400


def test_analyze_autostart_after_ready(aws):
    """Analyze before ready stores analysisRequested; last ready statement starts once."""
    import common
    import process
    importlib.reload(process)

    st, case = call("POST", "cases", {"caseNumber": "auto-01", "title": "Autostart"})
    assert st == 201
    s1 = upload(aws, case["id"], "A-S1.wav", "video", "Alex Rivera", b"RIFF fake audio auto")
    s2 = upload(aws, case["id"], "A-S2.txt", "written", "Blake Quinn",
                b"I saw Alex near the corner after ten.\n\nAlex carried a dark backpack.")

    # Click Analyze while statements are still processing.
    assert call("POST", f"cases/{case['id']}/analyze", {})[0] == 409
    stored = common.get_case(case["id"])
    assert stored.get("analysisRequested") is True
    assert not stored.get("analysisRunning")
    assert not any(x.get("FunctionName") == "analysis" for x in aws["started"])

    aws["s3"].put_object(Bucket="t-work", Key=f"transcripts/{case['id']}/{s1['id']}.json",
                         Body=json.dumps(transcribe_json([
                             ("spk_0", "Where were you after ten?"),
                             ("spk_1", "I walked straight home."),
                         ])))
    process.handler({"action": "transcribing", "statementId": s1["id"], "jobName": "job-auto"}, None)
    process.handler({"action": "transcript", "statementId": s1["id"]}, None)
    # Only one statement ready: still must not start.
    assert not any(x.get("FunctionName") == "analysis" for x in aws["started"])

    process.handler({"action": "document", "statementId": s2["id"],
                     "bucket": "t-ingest", "key": s2["objectKey"]}, None)
    invokes = [x for x in aws["started"] if x.get("FunctionName") == "analysis"]
    assert len(invokes) == 1
    payload = json.loads(invokes[0]["Payload"])
    assert payload["case_id"] == case["id"] and payload["job_id"].startswith("job-")
    after = common.get_case(case["id"])
    assert after["analysisStatus"] == "starting" and after["analysisRunning"] is True
    assert after["analysisJobId"] == payload["job_id"]

    # Browser (or a second ready event) must not start a second job.
    st2, body2 = call("POST", f"cases/{case['id']}/analyze", {})
    assert st2 == 200 and body2["jobId"] == payload["job_id"]
    assert len([x for x in aws["started"] if x.get("FunctionName") == "analysis"]) == 1

    # Concurrent claim: second try_claim must lose.
    assert common.try_claim_analysis_start(case["id"]) is None


def test_pipeline_poll_marks_requested_and_can_start(aws):
    """Processing-page pipeline polls mark analysisRequested and start when ready."""
    import common
    import process
    importlib.reload(process)

    st, case = call("POST", "cases", {"caseNumber": "pipe-01", "title": "Pipeline poll"})
    assert st == 201
    s1 = upload(aws, case["id"], "P-S1.wav", "video", "Casey Morgan", b"RIFF fake audio pipe")
    s2 = upload(aws, case["id"], "P-S2.txt", "written", "Drew Patel",
                b"Casey left before midnight.\n\nI stayed on the porch.")

    # Simulate Processing page poll before statements are ready.
    assert call("GET", f"cases/{case['id']}/pipeline")[0] == 200
    assert common.get_case(case["id"]).get("analysisRequested") is True
    assert not any(x.get("FunctionName") == "analysis" for x in aws["started"])

    aws["s3"].put_object(Bucket="t-work", Key=f"transcripts/{case['id']}/{s1['id']}.json",
                         Body=json.dumps(transcribe_json([
                             ("spk_0", "What time did you leave?"),
                             ("spk_1", "I left before midnight."),
                         ])))
    process.handler({"action": "transcribing", "statementId": s1["id"], "jobName": "job-pipe"}, None)
    process.handler({"action": "transcript", "statementId": s1["id"]}, None)
    process.handler({"action": "document", "statementId": s2["id"],
                     "bucket": "t-ingest", "key": s2["objectKey"]}, None)
    # Statement-ready path should have started analysis from analysisRequested.
    assert len([x for x in aws["started"] if x.get("FunctionName") == "analysis"]) == 1

    # Later pipeline poll must be idempotent.
    before = len([x for x in aws["started"] if x.get("FunctionName") == "analysis"])
    assert call("GET", f"cases/{case['id']}/pipeline")[0] == 200
    assert len([x for x in aws["started"] if x.get("FunctionName") == "analysis"]) == before


def test_hash_mismatch_and_quarantine(aws):
    import ingest
    case = call("POST", "cases", {"caseNumber": "A2", "title": "T"})[1]
    st, b = call("POST", f"cases/{case['id']}/uploads", {"fileName": "x.txt", "fileSizeBytes": 3, "kind": "written",
                                                         "sha256": "0" * 64})
    aws["s3"].put_object(Bucket="t-ingest", Key=b["statement"]["objectKey"], Body=b"abc")
    ingest.handler({"detail": {"bucket": {"name": "t-ingest"}, "object": {"key": b["statement"]["objectKey"]}}}, None)
    s = call("GET", f"statements/{b['statement']['id']}/status")[1]
    assert s["processingStatus"] == "failed" and "hash" in s["error"]
    st, b2 = call("POST", f"cases/{case['id']}/uploads", {"fileName": "y.txt", "fileSizeBytes": 3, "kind": "written"})
    ingest.handler({"detail": {"s3ObjectDetails": {"bucketName": "t-ingest", "objectKey": b2["statement"]["objectKey"]},
                               "scanResultDetails": {"scanResultStatus": "THREATS_FOUND"}}}, None)
    s2 = call("GET", f"statements/{b2['statement']['id']}/status")[1]
    assert s2["processingStatus"] == "quarantined" and s2["scanResult"] == "infected"
    assert not aws["started"]


def test_bedrock_denied_is_reported(aws):
    import analysis
    import Bedrockfunction as bf
    from botocore.exceptions import ClientError

    class Denied:
        def converse(self, **kw):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "boundary"}}, "Converse")
        invoke_model = converse
    import common
    importlib.reload(bf)
    analysis.EMBEDDINGS = "lexical"
    case = call("POST", "cases", {"caseNumber": "A3", "title": "T"})[1]
    for n in (1, 2):
        sid = f"{case['id']}-S00{n}"
        common.put_statement({"id": sid, "caseId": case["id"], "kind": "written", "title": "t", "speakerLabel": f"P{n}",
                              "role": "other", "fileName": "a.txt", "fileSizeBytes": 1, "uploadedAt": "x",
                              "uploadedBy": "x", "processingStatus": "ready"})
        common.put_json("t-work", f"segments/{case['id']}/{sid}.json", [{"id": f"{sid}-seg-0", "statementId": sid,
                        "startSec": 0, "endSec": 0, "speaker": f"P{n}", "text": "I left the shop at nine that night.",
                        "confidence": 1.0}])
    bf.br = Denied()
    out = analysis.handler({"case_id": case["id"]}, None)
    assert out["ok"] is False and "not approved" in out["error"]
    c2 = call("GET", f"cases/{case['id']}")[1]
    assert c2["status"] == "failed"
    stages = call("GET", f"cases/{case['id']}/pipeline")[1]
    assert any(s["status"] == "failed" and "not approved" in (s.get("detail") or "") for s in stages)


def test_hash_matches_ui_ledger():
    """Python canonical JSON plus SHA-256 must equal src/lib/ledger.ts (same algorithm in Node)."""
    import common
    ev = {"action": "flag_note", "actor": "Investigator", "detail": 'Note with "quotes", café and 9:30 PM',
          "prevHash": "0" * 64, "seq": 7, "target": "c0123456789-F1", "timestamp": "2026-12-02T08:00:00.000Z"}
    js = r"""
    const c=require('crypto');
    function canon(v){if(v===null||typeof v!=='object')return JSON.stringify(v);
      if(Array.isArray(v))return '['+v.map(canon).join(',')+']';
      return '{'+Object.keys(v).sort().map(k=>JSON.stringify(k)+':'+canon(v[k])).join(',')+'}';}
    const ev=JSON.parse(process.argv[1]);
    process.stdout.write(c.createHash('sha256').update(canon(ev),'utf8').digest('hex'));
    """
    out = subprocess.run(["node", "-e", js, json.dumps(ev)], capture_output=True, text=True, check=True).stdout
    assert out == common.event_hash(ev)


def test_authorizer(monkeypatch):
    import authorizer
    authorizer._cache.update(key="k3y", at=datetime.datetime.now().timestamp())
    assert authorizer.handler({"headers": {"Authorization": "Bearer k3y"}}, None)["isAuthorized"]
    assert authorizer.handler({"headers": {"x-api-key": "k3y"}}, None)["isAuthorized"]
    assert not authorizer.handler({"headers": {"x-api-key": "wrong"}}, None)["isAuthorized"]
    assert not authorizer.handler({"headers": {}}, None)["isAuthorized"]


def test_authorizer_hash_mode(monkeypatch):
    import authorizer
    monkeypatch.setenv("API_KEY_SHA256", hashlib.sha256(b"s3cret").hexdigest())
    assert authorizer.handler({"headers": {"Authorization": "Bearer s3cret"}}, None)["isAuthorized"]
    assert not authorizer.handler({"headers": {"Authorization": "Bearer other"}}, None)["isAuthorized"]


def test_sandbox_ingest_starts_once_from_status_poll(aws, monkeypatch):
    import api
    monkeypatch.setattr(api, "INGEST_FUNCTION", "ingest-fn")
    case = call("POST", "cases", {"caseNumber": "SB1", "title": "T"})[1]
    st, b = call("POST", f"cases/{case['id']}/uploads", {"fileName": "a.txt", "fileSizeBytes": 3, "kind": "written"})
    sid = b["statement"]["id"]
    call("GET", f"statements/{sid}/status")
    assert not aws["started"], "must not start before the object exists"
    aws["s3"].put_object(Bucket="t-ingest", Key=b["statement"]["objectKey"], Body=b"abc")
    call("GET", f"statements/{sid}/status")
    call("GET", f"cases/{case['id']}/statements")
    call("GET", f"cases/{case['id']}/pipeline")
    invokes = [x for x in aws["started"] if x.get("FunctionName") == "ingest-fn"]
    assert len(invokes) == 1
    payload = json.loads(invokes[0]["Payload"])
    assert payload["detail"]["object"]["key"] == b["statement"]["objectKey"]
    assert "ingestStarted" not in call("GET", f"cases/{case['id']}/statements")[1][0]


def test_docx_document_path(aws):
    """DOCX uses python-docx (no Textract) and sentence location labels."""
    import process
    import synth_docs

    fixtures = synth_docs.write_fixtures()
    case = call("POST", "cases", {"caseNumber": "DOCX-01", "title": "Synthetic DOCX"})[1]
    data = fixtures["docx"].read_bytes()
    s = upload(aws, case["id"], "E01-S3.docx", "written", "Gus Delaney", data)
    process.handler({"action": "document", "statementId": s["id"], "bucket": "t-ingest", "key": s["objectKey"]}, None)
    segs = call("GET", f"statements/{s['id']}/transcript")[1]
    assert len(segs) == 3
    assert segs[0]["locationLabel"] == "Written statement, sentence 1"
    assert segs[1]["locationLabel"] == "Written statement, sentence 2"
    assert "Eli Navarro" in segs[1]["text"]
    ev = call("GET", f"statements/{s['id']}/evidence")[1]
    assert ev["sha256"] and ev["scanResult"] in ("clean", "pending")
    audit = call("GET", f"cases/{case['id']}/audit")[1]
    assert any("Evidence sealed" in (e.get("detail") or "") for e in audit)
    assert any("Document text ready" in (e.get("detail") or "") for e in audit)


def test_multipage_pdf_async_path(aws, monkeypatch):
    """3 page PDF falls back to Textract async and gets page + sentence labels."""
    import process
    import synth_docs

    fixtures = synth_docs.write_fixtures()
    passages = fixtures["passages"]
    case = call("POST", "cases", {"caseNumber": "PDF-01", "title": "Synthetic multi page PDF"})[1]
    data = fixtures["pdf"].read_bytes()
    s = upload(aws, case["id"], "E01-S3.3page.pdf", "written", "Gus Delaney", data)

    unsupported = type("UnsupportedDocumentException", (Exception,), {})
    fake = type("FakeTextract", (), {})()
    fake.exceptions = type("exc", (), {"UnsupportedDocumentException": unsupported})()
    fake.detect_document_text = lambda **kw: (_ for _ in ()).throw(unsupported("multi page"))
    fake.start_document_text_detection = lambda **kw: {"JobId": "textract-job-1"}
    def get_doc(**kw):
        if kw.get("MaxResults") == 1 and "NextToken" not in kw:
            return {"JobStatus": "SUCCEEDED", "Blocks": []}
        return {
            "JobStatus": "SUCCEEDED",
            "Blocks": [
                {"BlockType": "LINE", "Text": passages[0], "Page": 1},
                {"BlockType": "LINE", "Text": passages[1], "Page": 2},
                {"BlockType": "LINE", "Text": passages[2], "Page": 3},
            ],
        }
    fake.get_document_text_detection = get_doc

    real_client = boto3.client

    def client(name, *a, **k):
        if name == "textract":
            return fake
        return real_client(name, *a, **k)

    monkeypatch.setattr(boto3, "client", client)
    # Keep s3 client working for process finish paths that call common.s3().
    import common
    common._s3 = aws["s3"]

    begin = process.handler(
        {"action": "document_pdf_begin", "statementId": s["id"], "bucket": "t-ingest", "key": s["objectKey"]}, None
    )
    assert begin["mode"] == "async" and begin["jobId"] == "textract-job-1"
    status = process.handler(
        {"action": "document_pdf_status", "statementId": s["id"], "jobId": "textract-job-1"}, None
    )
    assert status["status"] == "SUCCEEDED"
    finish = process.handler(
        {"action": "document_pdf_finish", "statementId": s["id"], "jobId": "textract-job-1"}, None
    )
    assert finish["pages"] == 3 and finish["segments"] == 3
    segs = call("GET", f"statements/{s['id']}/transcript")[1]
    assert [sg["locationLabel"] for sg in segs] == [
        "Written statement, page 1, sentence 1",
        "Written statement, page 2, sentence 1",
        "Written statement, page 3, sentence 1",
    ]
    assert segs[1]["page"] == 2
    audit = call("GET", f"cases/{case['id']}/audit")[1]
    assert any("Textract async job" in (e.get("detail") or "") for e in audit)
    assert any("3 PDF pages" in (e.get("detail") or "") for e in audit)


def test_case_archive_and_unarchive(aws):
    """PATCH /cases/{id} toggles archived without touching evidence or ledger genesis."""
    case = call("POST", "cases", {"caseNumber": "ARCH-01", "title": "Archive smoke"})[1]
    assert case.get("archived") in (None, False)
    st, archived = call("PATCH", f"cases/{case['id']}", {"archived": True})
    assert st == 200 and archived["archived"] is True
    listed = call("GET", "cases")[1]
    hit = next(x for x in listed if x["id"] == case["id"])
    assert hit["archived"] is True
    audit = call("GET", f"cases/{case['id']}/audit")[1]
    assert any(e.get("action") == "case_archived" for e in audit)
    assert any("Archived case ARCH-01" in (e.get("detail") or "") for e in audit)
    # Idempotent re-archive does not append another event
    before = len(call("GET", f"cases/{case['id']}/audit")[1])
    call("PATCH", f"cases/{case['id']}", {"archived": True})
    assert len(call("GET", f"cases/{case['id']}/audit")[1]) == before
    st, restored = call("PATCH", f"cases/{case['id']}", {"archived": False})
    assert st == 200 and restored.get("archived") is False
    audit2 = call("GET", f"cases/{case['id']}/audit")[1]
    assert any(e.get("action") == "case_unarchived" for e in audit2)
    verify = call("POST", f"cases/{case['id']}/ledger/verify", {})[1]
    assert verify["ok"] is True and verify["eventCount"] >= 3
    assert call("PATCH", f"cases/{case['id']}", {})[0] == 400
    assert call("PATCH", f"cases/{case['id']}", {"archived": "yes"})[0] == 400


def test_audio_only_formats_presign_ingest_and_media_format(aws):
    """MP3, M4A, and WAV upload as audio interviews with correct Transcribe MediaFormat."""
    case = call("POST", "cases", {"caseNumber": "AUD-01", "title": "Synthetic audio formats"})[1]
    samples = [
        ("E01-S2.clean.mp3", "mp3", "audio/mpeg", b"ID3fake-mp3-bytes"),
        ("E01-S2.clean.m4a", "mp4", "audio/mp4", b"ftypM4A fake-m4a"),
        ("E01-S2.clean.wav", "wav", "audio/wav", b"RIFF fake wav pcm"),
    ]
    for name, expected_fmt, ctype, data in samples:
        before = len(aws["started"])
        s = upload(aws, case["id"], name, "audio", "Priya Shah", data)
        assert s["kind"] == "audio"
        listed = call("GET", f"cases/{case['id']}/statements")[1]
        hit = next(x for x in listed if x["id"] == s["id"])
        url = hit.get("videoUrl") or ""
        assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url
        assert "response-content-type=" in url.lower()
        assert ctype.replace("/", "%2F") in url or ctype in url
        ev = call("GET", f"statements/{s['id']}/evidence")[1]
        assert ev["sha256"] == hashlib.sha256(data).hexdigest()
        assert ev["versionId"] and ev["scanResult"] in ("clean", "pending")
        assert len(aws["started"]) == before + 1
        payload = json.loads(aws["started"][-1]["input"])
        assert payload["kind"] == "audio"
        assert payload["ext"] == name[name.rfind("."):].lower()
        assert payload["mediaFormat"] == expected_fmt
    st, body = call("POST", f"cases/{case['id']}/uploads",
                    {"fileName": "notes.txt", "fileSizeBytes": 3, "kind": "audio", "speakerLabel": "X"})
    assert st == 400 and body["error"]["code"] == "unsupported_file"


def test_metrics_overlays_live_attribution(aws):
    case = call("POST", "cases", {"caseNumber": "M1", "title": "T"})[1]
    flags = [{
        "id": f"{case['id']}-F1", "caseId": case["id"], "label": "consistent", "confidence": 0.7,
        "topic": "t", "category": "time", "explanation": "x", "reviewStatus": "open",
        "a": {"statementId": f"{case['id']}-S001", "segmentId": f"{case['id']}-S001-seg-0",
              "startSec": 0, "endSec": 1, "speaker": "A", "excerpt": "left at nine"},
        "b": {"statementId": f"{case['id']}-S002", "segmentId": f"{case['id']}-S002-seg-0",
              "startSec": 0, "endSec": 1, "speaker": "B", "excerpt": "left at ten"},
    }]
    import common
    common.put_json("t-work", f"results/{case['id']}/ui-flags.json", flags)
    # Seed a stale metrics blob that claims 0 attribution.
    common.put_json("t-work", "metrics/latest.json", {
        "transcriptionAccuracy": 0.9, "diarizationErrorRate": 0.1, "precision": 0, "recall": 0, "f1": 0,
        "falseFlags": 0, "missedInconsistencies": 0, "attributionCoverage": 0,
        "evaluated": {"transcription": True, "diarization": True, "comparison": False, "attribution": False},
    })
    m = call("GET", "metrics")[1]
    assert m["attributionCoverage"] == 1.0
    assert m["evaluated"]["attribution"] is True
    attr = call("GET", f"cases/{case['id']}/attribution")[1]
    assert attr["attributionCoverage"] == 1.0
