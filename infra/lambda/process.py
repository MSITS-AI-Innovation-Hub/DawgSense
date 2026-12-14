"""Steps of the per statement state machine. One Lambda, dispatched on event["action"].

  transcribing          record the Transcribe job id, statement status "transcribing"
  transcript            Transcribe JSON -> TranscriptSegment[] (speaker turns), status "ready"
  document              TXT or DOCX (python-docx) or single page PDF (Textract sync) -> segments
  document_pdf_begin    single page PDF sync, or start Textract async for multi page PDFs
  document_pdf_status   poll StartDocumentTextDetection job status
  document_pdf_finish   async Textract result -> segments with page and sentence labels
  failed                record the error, status "failed"

Segments are written to the work bucket at segments/<caseId>/<statementId>.json.
Reviewer corrections never overwrite them; they live in DynamoDB and are applied on read.

Written location labels:
  DOCX / TXT / single page PDF: "Written statement, sentence N"
  Multi page PDF: "Written statement, page P, sentence N" (sentence restarts per page)
"""
import io
import os
import re

import boto3

import common as c

WORK_BUCKET = os.environ["WORK_BUCKET"]
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def segments_from_transcribe(stmt_id, data):
    """Same rules as the UI adapter: words grouped into turns by speaker, punctuation attaches
    to the previous word, spk_N becomes Speaker N+1, confidence is the mean word confidence."""
    items = data["results"]["items"]
    speaker_at = {}
    for seg in data["results"].get("speaker_labels", {}).get("segments", []):
        for it in seg.get("items", []):
            speaker_at[it["start_time"]] = seg["speaker_label"]
    turns, cur = [], None
    for it in items:
        alt = it["alternatives"][0]
        if it["type"] == "punctuation":
            if cur:
                cur["words"][-1] += alt["content"]
            continue
        spk = it.get("speaker_label") or speaker_at.get(it.get("start_time")) or "spk_0"
        start, end = float(it["start_time"]), float(it["end_time"])
        if not cur or cur["spk"] != spk:
            cur = {"spk": spk, "start": start, "end": end, "words": [], "conf": []}
            turns.append(cur)
        cur["words"].append(alt["content"])
        cur["conf"].append(float(alt.get("confidence") or 0))
        cur["end"] = end
    out = []
    for i, t in enumerate(turns):
        n = int(re.sub(r"\D", "", t["spk"]) or 0) + 1
        out.append({"id": f"{stmt_id}-seg-{i}", "statementId": stmt_id, "startSec": round(t["start"], 2),
                    "endSec": round(t["end"], 2), "speaker": f"Speaker {n}", "text": " ".join(t["words"]),
                    "confidence": round(sum(t["conf"]) / max(1, len(t["conf"])), 3)})
    return out


def split_passages(text):
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return []
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    if len(blocks) <= 1:
        blocks = [s.strip() for s in _SENTENCE_SPLIT.split(text) if s.strip()]
    return [" ".join(b.split()) for b in blocks]


def segments_from_text(stmt_id, text, author):
    """Build written segments with 'Written statement, sentence N' labels."""
    out = []
    for i, passage in enumerate(split_passages(text)):
        out.append({
            "id": f"{stmt_id}-seg-{i}",
            "statementId": stmt_id,
            "startSec": 0.0,
            "endSec": 0.0,
            "speaker": author,
            "text": passage,
            "confidence": 1.0,
            "locationLabel": f"Written statement, sentence {i + 1}",
        })
    return out


def segments_from_pages(stmt_id, pages, author):
    """pages: iterable of (page_number_1based, text). Sentence numbers restart per page."""
    out = []
    for page, text in pages:
        for i, passage in enumerate(split_passages(text)):
            out.append({
                "id": f"{stmt_id}-seg-{len(out)}",
                "statementId": stmt_id,
                "startSec": 0.0,
                "endSec": 0.0,
                "speaker": author,
                "text": passage,
                "confidence": 1.0,
                "page": page,
                "locationLabel": f"Written statement, page {page}, sentence {i + 1}",
            })
    return out


def extract_docx_text(raw_bytes):
    """Extract plain text from a .docx (Office Open XML) without native deps.

    Prefer python-docx when present (local/moto). On Lambda ARM, fall back to
    zipfile + XML so Windows-built wheels are never required.
    """
    try:
        from docx import Document  # type: ignore
        doc = Document(io.BytesIO(raw_bytes))
        paras = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
        if paras:
            return "\n\n".join(paras)
    except Exception:
        pass
    import xml.etree.ElementTree as ET
    import zipfile
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paras = []
    for p in root.findall(".//w:p", ns):
        texts = [t.text for t in p.findall(".//w:t", ns) if t.text]
        line = "".join(texts).strip()
        if line:
            paras.append(line)
    return "\n\n".join(paras)


def _finish(st, segs, detail):
    c.put_json(WORK_BUCKET, f"segments/{st['caseId']}/{st['id']}.json", segs)
    conf = round(sum(s["confidence"] for s in segs) / max(1, len(segs)), 3)
    dur = max((s["endSec"] for s in segs), default=0)
    fields = {"processingStatus": "ready", "transcriptionConfidence": conf, "pipelineStage": None, "error": None}
    if dur and not st.get("durationSec"):
        fields["durationSec"] = dur
    c.update_statement(st["id"], **fields)
    remaining = [s for s in c.list_statements(st["caseId"]) if s["processingStatus"] not in ("ready", "failed", "quarantined")]
    if not remaining:
        c.set_stages(st["caseId"], {"audio_extraction": {"status": "done", "progress": 100},
                                    "transcription": {"status": "done", "progress": 100},
                                    "diarization": {"status": "done", "progress": 100}},
                     case_status="draft")
    c.append_audit(st["caseId"], "processing_completed", st["id"], detail)
    # If Analyze was already clicked and every statement is ready, start once.
    c.maybe_start_analysis(st["caseId"])


def _textract_lines_by_page(blocks):
    """Group Textract LINE blocks by page number (default page 1)."""
    by_page = {}
    for b in blocks or []:
        if b.get("BlockType") != "LINE" or not b.get("Text"):
            continue
        page = int(b.get("Page") or 1)
        by_page.setdefault(page, []).append(b["Text"])
    return sorted((p, "\n".join(lines)) for p, lines in by_page.items())


def _collect_textract_blocks(tx, job_id):
    blocks, token = [], None
    while True:
        kw = {"JobId": job_id, "MaxResults": 1000}
        if token:
            kw["NextToken"] = token
        r = tx.get_document_text_detection(**kw)
        blocks.extend(r.get("Blocks") or [])
        token = r.get("NextToken")
        if not token:
            break
    return blocks


def handler(event, _context):
    action = event["action"]
    st = c.get_statement(event["statementId"])
    if not st:
        raise RuntimeError("statement not found")
    if action == "transcribing":
        job = event.get("jobName", "")
        c.update_statement(st["id"], processingStatus="transcribing", pipelineStage="transcription",
                           jobIds={"transcribe": job})
        c.set_stages(st["caseId"], {"audio_extraction": {"status": "done", "progress": 100,
                                                         "detail": "Amazon Transcribe reads the media directly"},
                                    "transcription": {"status": "running", "progress": 40, "jobIds": {"transcribe": job}}},
                     case_status="processing")
        c.append_audit(st["caseId"], "processing_started", st["id"], f"Transcription job {job} started")
        return {"ok": True}
    if action == "transcript":
        c.update_statement(st["id"], processingStatus="diarizing", pipelineStage="diarization")
        data = c.get_json(WORK_BUCKET, f"transcripts/{st['caseId']}/{st['id']}.json")
        if not data:
            raise RuntimeError("Transcribe output missing")
        segs = segments_from_transcribe(st["id"], data)
        if not segs:
            raise RuntimeError("Transcribe returned no speech")
        speakers = len({s["speaker"] for s in segs})
        _finish(st, segs, f"Transcript ready: {len(segs)} turns, {speakers} speakers")
        return {"segments": len(segs)}
    if action == "document":
        # TXT, DOCX, and single page PDF (kept for callers that skip the PDF state machine branch).
        name = st["fileName"].lower()
        bucket, key = event["bucket"], event["key"]
        if name.endswith(".txt"):
            raw = c.s3().get_object(Bucket=bucket, Key=key)["Body"].read()
            text = raw.decode("utf-8", errors="replace")
            segs = segments_from_text(st["id"], c.clean(text), st["speakerLabel"])
        elif name.endswith(".docx"):
            raw = c.s3().get_object(Bucket=bucket, Key=key)["Body"].read()
            text = extract_docx_text(raw)
            segs = segments_from_text(st["id"], c.clean(text), st["speakerLabel"])
        elif name.endswith(".pdf"):
            tx = boto3.client("textract")
            try:
                r = tx.detect_document_text(Document={"S3Object": {"Bucket": bucket, "Name": key}})
            except tx.exceptions.UnsupportedDocumentException:
                raise RuntimeError(
                    "Multi page PDF requires the async Textract path (document_pdf_begin).")
            pages = _textract_lines_by_page(r.get("Blocks"))
            if len(pages) <= 1:
                text = pages[0][1] if pages else ""
                segs = segments_from_text(st["id"], c.clean(text), st["speakerLabel"])
            else:
                segs = segments_from_pages(st["id"], [(p, c.clean(t)) for p, t in pages], st["speakerLabel"])
        else:
            raise RuntimeError("Unsupported document type")
        if not segs:
            raise RuntimeError("The document has no readable text")
        _finish(st, segs, f"Document text ready: {len(segs)} passages")
        return {"segments": len(segs), "mode": "sync"}
    if action == "document_pdf_begin":
        bucket, key = event["bucket"], event["key"]
        tx = boto3.client("textract")
        c.update_statement(st["id"], processingStatus="transcribing", pipelineStage="transcription")
        c.set_stages(st["caseId"], {"transcription": {"status": "running", "progress": 30,
                                                      "detail": "Reading written PDF"}},
                     case_status="processing")
        try:
            r = tx.detect_document_text(Document={"S3Object": {"Bucket": bucket, "Name": key}})
        except tx.exceptions.UnsupportedDocumentException:
            out_prefix = f"textract/{st['caseId']}/{st['id']}/"
            resp = tx.start_document_text_detection(
                DocumentLocation={"S3Object": {"Bucket": bucket, "Name": key}},
                OutputConfig={"S3Bucket": WORK_BUCKET, "S3Prefix": out_prefix},
            )
            job_id = resp["JobId"]
            jobs = dict(st.get("jobIds") or {})
            jobs["textract"] = job_id
            c.update_statement(st["id"], jobIds=jobs, pipelineStage="transcription")
            c.append_audit(st["caseId"], "processing_started", st["id"],
                           f"Textract async job {job_id} started for multi page PDF")
            return {"mode": "async", "jobId": job_id, "status": "IN_PROGRESS"}
        pages = _textract_lines_by_page(r.get("Blocks"))
        text = pages[0][1] if pages else ""
        segs = segments_from_text(st["id"], c.clean(text), st["speakerLabel"])
        if not segs:
            raise RuntimeError("The document has no readable text")
        _finish(st, segs, f"Document text ready: {len(segs)} passages (single page PDF)")
        return {"mode": "sync", "segments": len(segs), "status": "SUCCEEDED", "jobId": ""}
    if action == "document_pdf_status":
        job_id = event.get("jobId") or (st.get("jobIds") or {}).get("textract")
        if not job_id:
            raise RuntimeError("Missing Textract job id")
        tx = boto3.client("textract")
        r = tx.get_document_text_detection(JobId=job_id, MaxResults=1)
        status = r.get("JobStatus") or "IN_PROGRESS"
        return {"mode": "async", "jobId": job_id, "status": status}
    if action == "document_pdf_finish":
        job_id = event.get("jobId") or (st.get("jobIds") or {}).get("textract")
        if not job_id:
            raise RuntimeError("Missing Textract job id")
        tx = boto3.client("textract")
        status = tx.get_document_text_detection(JobId=job_id, MaxResults=1).get("JobStatus")
        if status != "SUCCEEDED":
            raise RuntimeError(f"Textract job not ready: {status}")
        blocks = _collect_textract_blocks(tx, job_id)
        pages = _textract_lines_by_page(blocks)
        if not pages:
            raise RuntimeError("The document has no readable text")
        if len(pages) <= 1:
            segs = segments_from_text(st["id"], c.clean(pages[0][1]), st["speakerLabel"])
        else:
            segs = segments_from_pages(st["id"], [(p, c.clean(t)) for p, t in pages], st["speakerLabel"])
        if not segs:
            raise RuntimeError("The document has no readable text")
        detail = (f"Document text ready: {len(segs)} passages across {len(pages)} PDF pages"
                  if len(pages) > 1 else f"Document text ready: {len(segs)} passages")
        _finish(st, segs, detail)
        return {"mode": "async", "segments": len(segs), "pages": len(pages), "status": "SUCCEEDED"}
    if action == "failed":
        err = event.get("error") or {}
        msg = "Processing failed and was sent for review."
        cause = str(err.get("Cause") or err.get("Error") or "")[:300]
        if any(s in cause for s in ("Only single page PDF", "Unsupported", "no readable text", "DOCX", "Textract")):
            msg = cause
        c.update_statement(st["id"], processingStatus="failed", error=msg)
        c.set_stages(st["caseId"], {"transcription": {"status": "failed", "progress": 100, "detail": msg}})
        c.append_audit(st["caseId"], "processing_completed", st["id"], f"Processing failed: {cause or 'unknown'}")
        return {"ok": True}
    raise RuntimeError(f"unknown action {action}")
