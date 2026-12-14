"""Ingest: runs when a file lands in the ingest bucket (or when GuardDuty finishes scanning it).

1. Malware result: THREATS_FOUND quarantines the statement. It is never copied or analyzed.
2. SHA-256 of the uploaded bytes, compared with the hash the browser computed.
3. Copy into the evidence bucket (versioned, Object Lock default retention), record version id
   and retain-until date.
4. Optional KMS signature of the digest (asymmetric key), verified immediately.
5. Start the per statement state machine (transcription or document parsing).
Every step is written to the case audit chain.
"""
import base64
import hashlib
import json
import os

import boto3

import common as c

EVIDENCE_BUCKET = os.environ["EVIDENCE_BUCKET"]
STATE_MACHINE = os.environ["STATEMENT_STATE_MACHINE"]
SIGNING_KEY = os.environ.get("SIGNING_KEY_ID", "")
SCAN_ENABLED = os.environ.get("MALWARE_SCAN", "true") == "true"
CHUNK = 8 * 1024 * 1024


def _parse_event(event):
    d = event.get("detail", {})
    if "s3ObjectDetails" in d:  # GuardDuty Malware Protection Object Scan Result
        o = d["s3ObjectDetails"]
        status = d.get("scanResultDetails", {}).get("scanResultStatus", "FAILED")
        return o["bucketName"], o["objectKey"], o.get("versionId"), status
    return d["bucket"]["name"], d["object"]["key"], d["object"].get("version-id"), None


def _sha256(bucket, key):
    h = hashlib.sha256()
    body = c.s3().get_object(Bucket=bucket, Key=key)["Body"]
    for chunk in iter(lambda: body.read(CHUNK), b""):
        h.update(chunk)
    return h.hexdigest()


def _sign(digest_hex):
    if not SIGNING_KEY:
        return None, False
    kms = boto3.client("kms")
    sig = kms.sign(KeyId=SIGNING_KEY, Message=bytes.fromhex(digest_hex), MessageType="DIGEST",
                   SigningAlgorithm="ECDSA_SHA_256")["Signature"]
    ok = kms.verify(KeyId=SIGNING_KEY, Message=bytes.fromhex(digest_hex), MessageType="DIGEST",
                    Signature=sig, SigningAlgorithm="ECDSA_SHA_256")["SignatureValid"]
    return base64.b64encode(sig).decode(), bool(ok)


def handler(event, _context):
    bucket, key, _version, scan = _parse_event(event)
    parts = key.split("/")
    if len(parts) != 4 or parts[0] != "cases":
        print("Ignoring object outside cases/:", key)
        return
    st = c.get_statement(parts[2])
    if not st or st["caseId"] != parts[1] or st.get("sha256"):
        print("No pending statement for", key)
        return
    case_id = st["caseId"]

    if scan is not None and scan != "NO_THREATS_FOUND":
        infected = scan == "THREATS_FOUND"
        c.update_statement(st["id"], processingStatus="quarantined" if infected else "failed",
                           scanResult="infected" if infected else "error",
                           error="File isolated. It cannot be analyzed." if infected
                           else f"Malware scan could not complete ({scan}). The file was not analyzed.")
        c.set_stages(case_id, {"malware_scan": {"status": "failed", "progress": 100, "detail": f"Scan result {scan}"}})
        c.append_audit(case_id, "upload", st["id"], f"Malware scan result {scan}. File not analyzed.")
        return

    c.set_stages(case_id, {"upload": {"status": "done", "progress": 100},
                           "malware_scan": {"status": "done", "progress": 100,
                                            "detail": "GuardDuty: no threats found" if scan
                                            else "Not enabled in this deployment. No scan was run."},
                           "hash_and_lock": {"status": "running", "progress": 30}})
    digest = _sha256(bucket, key)
    client_hash = st.get("clientSha256")
    if client_hash and client_hash != digest:
        c.update_statement(st["id"], processingStatus="failed", scanResult="clean" if scan else "pending",
                           error="Uploaded bytes do not match the hash computed in the browser. Upload again.")
        c.set_stages(case_id, {"hash_and_lock": {"status": "failed", "progress": 100, "detail": "Hash mismatch"}})
        c.append_audit(case_id, "upload", st["id"], f"Hash mismatch. Browser {client_hash}, server {digest}.")
        return

    meta = {"sha256": digest, "statement-id": st["id"]}
    size = c.s3().head_object(Bucket=bucket, Key=key)["ContentLength"]
    if size <= 5 * 1024 ** 3:
        c.s3().copy_object(CopySource={"Bucket": bucket, "Key": key}, Bucket=EVIDENCE_BUCKET, Key=key,
                           Metadata=meta, MetadataDirective="REPLACE", ChecksumAlgorithm="SHA256")
    else:  # multipart copy for very large files
        c.s3().copy({"Bucket": bucket, "Key": key}, EVIDENCE_BUCKET, key,
                    ExtraArgs={"Metadata": meta, "MetadataDirective": "REPLACE", "ChecksumAlgorithm": "SHA256"})
    head = c.s3().head_object(Bucket=EVIDENCE_BUCKET, Key=key)
    retain = head.get("ObjectLockRetainUntilDate")
    signature, verified = _sign(digest)
    ts = c.now()
    c.update_statement(st["id"], sha256=digest, hashedAt=ts, versionId=head.get("VersionId"), evidenceKey=key,
                       objectLockRetainUntil=retain.isoformat().replace("+00:00", "Z") if retain else None,
                       scanResult="clean" if scan else "pending", kmsSignaturePresent=bool(signature),
                       signatureVerified=verified, kmsSignature=signature, processingStatus="queued")
    c.set_stages(case_id, {"hash_and_lock": {"status": "done", "progress": 100,
                                             "detail": f"SHA-256 {digest[:12]}... version {str(head.get('VersionId'))[:12]}"}})
    c.append_audit(case_id, "upload", st["id"],
                   f"Evidence sealed. sha256 {digest}, version {head.get('VersionId')}, "
                   f"retain until {retain.isoformat() if retain else 'none'}, "
                   f"KMS signature {'verified' if verified else 'not used'}.")
    file_name = st.get("fileName") or ""
    ext = ("." + file_name.rsplit(".", 1)[-1].lower()) if "." in file_name else ""
    # Transcribe MediaFormat: mp3, wav, mp4 (mp4 also covers mov and m4a per product mapping).
    media_format = {".mp3": "mp3", ".mp4": "mp4", ".mov": "mp4", ".m4a": "mp4", ".wav": "wav"}.get(ext, "mp4")
    boto3.client("stepfunctions").start_execution(
        stateMachineArn=STATE_MACHINE, name=f"{st['id']}-{digest[:8]}",
        input=json.dumps({"statementId": st["id"], "caseId": case_id, "kind": st["kind"],
                          "bucket": bucket, "key": key, "fileName": file_name, "ext": ext,
                          "mediaFormat": media_format}))
