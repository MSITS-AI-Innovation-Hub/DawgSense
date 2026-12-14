#!/usr/bin/env python3
"""Run Amazon Transcribe on synthetic eval audio (transcription and diarization only).

Uploads .wav files from eval/media/out, starts one Transcribe job per file, polls,
adapts JSON to TranscriptSegment[] (same rules as src/lib/adapters/transcribe.ts),
writes pred files, scores with eval/score.py, and records run.json.

Does not call Bedrock. Does not touch Cedric's buckets, Lambdas, or state machines.
Created AWS resources use the trustory- prefix only.

Usage (PowerShell):
  $env:AWS_PROFILE="<your-profile>"
  $env:AWS_REGION="us-east-2"
  $env:TRUSTORY_EVAL_BUCKET="trustory-eval-<ACCOUNT_ID>"
  python eval/run_transcribe.py
  python eval/run_transcribe.py --cleanup
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import subprocess
import sys
import time

import boto3
from botocore.exceptions import ClientError

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
DEFAULT_MEDIA = os.path.join(HERE, "media", "out")
DEFAULT_GOLD = os.path.join(HERE, "dataset")
DEFAULT_BUCKET = os.environ.get("TRUSTORY_EVAL_BUCKET", "")
DEFAULT_REGION = "us-east-2"
POLL_SEC = 10


def to_sec(value) -> float:
    if value is None or value == "":
        return 0.0
    try:
        n = float(value)
    except (TypeError, ValueError):
        return 0.0
    return n if math.isfinite(n) else 0.0


def speaker_label(raw: str | None) -> str:
    if not raw:
        return "Speaker 1"
    match = re.match(r"^spk_(\d+)$", raw, re.I)
    if match:
        return f"Speaker {int(match.group(1)) + 1}"
    return raw


def build_words(items):
    """Attach punctuation to the previous word (UI adapter logic)."""
    words = []
    for item in items:
        alts = item.get("alternatives") or []
        alt = alts[0] if alts else {}
        content = alt.get("content") or ""
        if not content:
            continue
        is_punct = item.get("type") == "punctuation"
        try:
            confidence = float(alt.get("confidence") if alt.get("confidence") is not None else 1)
        except (TypeError, ValueError):
            confidence = 1.0
        if not math.isfinite(confidence):
            confidence = 1.0
        if is_punct:
            if words:
                words[-1]["content"] += content
            continue
        words.append(
            {
                "startSec": to_sec(item.get("start_time")),
                "endSec": to_sec(item.get("end_time")),
                "content": content,
                "confidence": confidence,
            }
        )
    return words


def adapt_transcribe_result(raw: dict, statement_id: str) -> list[dict]:
    """Port of adaptTranscribeResult in src/lib/adapters/transcribe.ts."""
    data = raw.get("results") or {}
    speaker_segs = (data.get("speaker_labels") or {}).get("segments") or []
    items = data.get("items") or []
    words = build_words(items)

    if not speaker_segs:
        if not words:
            return []
        text = " ".join(w["content"] for w in words)
        conf = sum(w["confidence"] for w in words) / max(1, len(words))
        return [
            {
                "id": f"{statement_id}-seg-0",
                "statementId": statement_id,
                "startSec": words[0]["startSec"],
                "endSec": words[-1]["endSec"],
                "speaker": "Speaker 1",
                "text": text,
                "confidence": conf,
            }
        ]

    segments = []
    for index, seg in enumerate(speaker_segs):
        start_sec = to_sec(seg.get("start_time"))
        end_sec = to_sec(seg.get("end_time"))
        in_range = [
            w
            for w in words
            if w["startSec"] >= start_sec - 0.01 and w["endSec"] <= end_sec + 0.01
        ]
        chosen = in_range or [
            w for w in words if w["startSec"] < end_sec and w["endSec"] > start_sec
        ]
        text = " ".join(w["content"] for w in chosen)
        text = re.sub(r"\s+([.,!?;:])", r"\1", text).strip()
        confidence = (
            0.0
            if not chosen
            else sum(w["confidence"] for w in chosen) / len(chosen)
        )
        segments.append(
            {
                "id": f"{statement_id}-seg-{index}",
                "statementId": statement_id,
                "startSec": start_sec,
                "endSec": end_sec,
                "speaker": speaker_label(seg.get("speaker_label")),
                "text": text,
                "confidence": confidence,
            }
        )
    return segments


def load_json(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path: str, payload) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")


def subject_voice_label(row: dict) -> str:
    voices = row.get("voices") or {}
    meta = voices.get("Speaker 2") or {}
    if isinstance(meta, dict):
        name = meta.get("name") or meta.get("id") or "?"
        lang = meta.get("lang") or "?"
        return f"{name} ({lang})"
    if isinstance(meta, str):
        return meta
    return "?"


def video_entries(manifest: dict) -> list[dict]:
    out = []
    for row in manifest.get("statements") or []:
        if row.get("kind") != "video":
            continue
        wav_name = None
        for name in (row.get("files") or {}):
            if name.endswith(".wav"):
                wav_name = name
                break
        if not wav_name:
            continue
        stem = wav_name[:-4]
        out.append(
            {
                "caseId": row["caseId"],
                "statementId": row["statementId"],
                "condition": row.get("condition") or "clean",
                "stem": stem,
                "wav_name": wav_name,
                "voice": subject_voice_label(row),
            }
        )
    return out


def short_stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%H%M%S")


def run_stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M")


def cleanup_bucket(s3, bucket: str) -> None:
    """Delete only audio/ and transcripts/ objects, then the trustory bucket."""
    if not bucket.startswith("trustory-"):
        sys.exit(f"Refusing cleanup on non trustory bucket: {bucket}")
    print(f"Cleanup: listing objects in s3://{bucket}/audio/ and s3://{bucket}/transcripts/")
    to_delete = []
    for prefix in ("audio/", "transcripts/"):
        token = None
        while True:
            kw = {"Bucket": bucket, "Prefix": prefix}
            if token:
                kw["ContinuationToken"] = token
            resp = s3.list_objects_v2(**kw)
            for obj in resp.get("Contents") or []:
                to_delete.append({"Key": obj["Key"]})
            if not resp.get("IsTruncated"):
                break
            token = resp.get("NextContinuationToken")
    for i in range(0, len(to_delete), 1000):
        batch = to_delete[i : i + 1000]
        if batch:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": batch, "Quiet": True})
            print(f"Deleted {len(batch)} objects")
    s3.delete_bucket(Bucket=bucket)
    print(f"Deleted bucket {bucket}")


def wait_jobs(transcribe, jobs: dict[str, dict], poll_sec: int = POLL_SEC) -> None:
    pending = set(jobs)
    while pending:
        done_now = []
        for stem in sorted(pending):
            name = jobs[stem]["job_name"]
            resp = transcribe.get_transcription_job(TranscriptionJobName=name)
            job = resp["TranscriptionJob"]
            status = job["TranscriptionJobStatus"]
            jobs[stem]["status"] = status
            if status in ("COMPLETED", "FAILED"):
                done_now.append(stem)
                if status == "FAILED":
                    jobs[stem]["failure"] = job.get("FailureReason") or "unknown"
                    print(f"  FAILED {stem}: {jobs[stem]['failure']}")
                else:
                    print(f"  COMPLETED {stem}")
        for stem in done_now:
            pending.discard(stem)
        if pending:
            print(f"Progress: {len(jobs) - len(pending)}/{len(jobs)} finished, waiting {poll_sec}s...")
            time.sleep(poll_sec)


def gold_condition_map(gold_dir: str) -> dict[str, tuple[str, str]]:
    """statementId -> (caseId, audioCondition)."""
    out = {}
    for name in sorted(os.listdir(gold_dir)):
        if not re.fullmatch(r"eval-\d+\.json", name):
            continue
        case = load_json(os.path.join(gold_dir, name))
        for st in case["statements"]:
            if st.get("kind") != "video":
                continue
            out[st["statementId"]] = (case["caseId"], st.get("audioCondition") or "clean")
    return out


def remap_timings_for_score(timings: dict, gold_conds: dict[str, tuple[str, str]]) -> dict:
    """Map statementId -> measured rows from the gold audio condition stem."""
    remapped = {}
    for sid, (_cid, cond) in gold_conds.items():
        stem = f"{sid}.{cond}"
        if stem in timings:
            remapped[sid] = timings[stem]
        elif f"{sid}.clean" in timings:
            remapped[sid] = timings[f"{sid}.clean"]
        elif sid in timings:
            remapped[sid] = timings[sid]
    return remapped


def pick_stem_for_gold(sid: str, cond: str, segments_by_stem: dict) -> tuple[str, list, str | None]:
    """Return (stem, segments, fallback_note). Falls back to clean if gold condition was skipped."""
    stem = f"{sid}.{cond}"
    if stem in segments_by_stem:
        return stem, segments_by_stem[stem], None
    if sid in segments_by_stem:
        return sid, segments_by_stem[sid], None
    clean = f"{sid}.clean"
    if clean in segments_by_stem:
        note = f"{sid}: gold condition {cond} missing; scored with clean"
        return clean, segments_by_stem[clean], note
    return stem, [], f"{sid}: no transcript for {cond} or clean"


def compute_wer_table(gold_dir: str, entries: list[dict], segments_by_stem: dict, score_mod) -> list[dict]:
    gold_text = {}
    for name in sorted(os.listdir(gold_dir)):
        if not re.fullmatch(r"eval-\d+\.json", name):
            continue
        case = load_json(os.path.join(gold_dir, name))
        for st in case["statements"]:
            if st.get("kind") != "video":
                continue
            gold_text[st["statementId"]] = " ".join(sg["text"] for sg in st["segments"])
    rows = []
    for e in entries:
        hyp_segs = segments_by_stem.get(e["stem"]) or []
        hyp = " ".join(s["text"] for s in hyp_segs)
        ref = gold_text.get(e["statementId"], "")
        edits, n = score_mod.wer_counts(ref, hyp)
        wer = (edits / n) if n else 1.0
        rows.append(
            {
                "statementId": e["statementId"],
                "stem": e["stem"],
                "condition": e["condition"],
                "voice": e.get("voice"),
                "caseId": e["caseId"],
                "wer": round(wer, 4),
                "edits": edits,
                "refWords": n,
            }
        )
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--media", default=DEFAULT_MEDIA, help="render_media output dir")
    ap.add_argument("--gold", default=DEFAULT_GOLD)
    ap.add_argument("--bucket", default=DEFAULT_BUCKET)
    ap.add_argument("--region", default=os.environ.get("AWS_REGION") or DEFAULT_REGION)
    ap.add_argument("--runs-root", default=os.path.join(HERE, "runs"))
    ap.add_argument("--cleanup", action="store_true", help="delete audio/ and transcripts/ then the bucket")
    ap.add_argument("--poll-sec", type=int, default=POLL_SEC)
    args = ap.parse_args(argv)

    if not args.bucket:
        sys.exit("Set TRUSTORY_EVAL_BUCKET or pass --bucket (for example trustory-eval-<ACCOUNT_ID>).")
    if not args.bucket.startswith("trustory-"):
        sys.exit("Bucket name must start with trustory-")

    os.environ.setdefault("AWS_REGION", args.region)
    os.environ.setdefault("AWS_DEFAULT_REGION", args.region)

    session = boto3.session.Session(region_name=args.region)
    s3 = session.client("s3")
    transcribe = session.client("transcribe")

    if args.cleanup:
        cleanup_bucket(s3, args.bucket)
        return 0

    manifest_path = os.path.join(args.media, "manifest.json")
    timings_path = os.path.join(args.media, "timings.json")
    if not os.path.exists(manifest_path) or not os.path.exists(timings_path):
        sys.exit(f"Missing manifest.json or timings.json in {args.media}. Run render_media.py first.")

    manifest = load_json(manifest_path)
    timings = load_json(timings_path)
    entries = video_entries(manifest)
    if not entries:
        sys.exit("No video statements found in manifest.")

    stamp = run_stamp()
    run_dir = os.path.join(args.runs_root, f"{stamp}-transcribe")
    raw_dir = os.path.join(run_dir, "raw")
    pred_dir = os.path.join(run_dir, "pred")
    results_dir = os.path.join(run_dir, "results")
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(pred_dir, exist_ok=True)

    t0 = time.time()
    job_stamp = short_stamp()
    jobs: dict[str, dict] = {}

    print(f"Uploading {len(entries)} wav files to s3://{args.bucket}/audio/")
    for e in entries:
        local = os.path.join(args.media, e["wav_name"])
        key = f"audio/{e['stem']}.wav"
        s3.upload_file(local, args.bucket, key)
        job_name = f"trustory-{e['stem'].replace('.', '-')}-{job_stamp}"
        media_uri = f"s3://{args.bucket}/{key}"
        print(f"  start job {job_name}")
        try:
            transcribe.start_transcription_job(
                TranscriptionJobName=job_name,
                LanguageCode="en-US",
                Media={"MediaFileUri": media_uri},
                MediaFormat="wav",
                OutputBucketName=args.bucket,
                OutputKey=f"transcripts/{e['stem']}.json",
                Settings={"ShowSpeakerLabels": True, "MaxSpeakerLabels": 2},
            )
        except ClientError as err:
            sys.exit(f"Failed to start job {job_name}: {err.response.get('Error', {}).get('Code')} {err.response.get('Error', {}).get('Message')}")
        jobs[e["stem"]] = {
            "job_name": job_name,
            "statementId": e["statementId"],
            "condition": e["condition"],
            "caseId": e["caseId"],
            "media_uri": media_uri,
            "output_key": f"transcripts/{e['stem']}.json",
            "status": "IN_PROGRESS",
        }

    print("Polling Transcribe jobs...")
    wait_jobs(transcribe, jobs, poll_sec=args.poll_sec)

    segments_by_stem: dict[str, list] = {}
    for e in entries:
        info = jobs[e["stem"]]
        if info["status"] != "COMPLETED":
            segments_by_stem[e["stem"]] = []
            continue
        local_raw = os.path.join(raw_dir, f"{e['stem']}.json")
        s3.download_file(args.bucket, info["output_key"], local_raw)
        raw = load_json(local_raw)
        # Segment statementId uses the gold statement id (not the condition stem).
        segments_by_stem[e["stem"]] = adapt_transcribe_result(raw, e["statementId"])

    gold_conds = gold_condition_map(args.gold)
    # Build pred files: gold audio condition transcript under statementId.
    by_case: dict[str, dict] = {}
    fallback_notes: list[str] = []
    for sid, (cid, cond) in gold_conds.items():
        stem, segs, note = pick_stem_for_gold(sid, cond, segments_by_stem)
        if note:
            fallback_notes.append(note)
            print(f"Warning: {note}")
        status = jobs.get(stem, {}).get("status")
        if status and status != "COMPLETED":
            print(f"Warning: gold condition job for {sid} ({stem}) status={status}")
        by_case.setdefault(cid, {})[sid] = segs

    for cid, transcripts in by_case.items():
        write_json(
            os.path.join(pred_dir, f"{cid}.pred.json"),
            {
                "caseId": cid,
                "source": "model",
                "transcripts": transcripts,
                "claims": [],
                "flags": [],
            },
        )

    score_timings = remap_timings_for_score(timings, gold_conds)
    score_timings_path = os.path.join(run_dir, "timings.score.json")
    write_json(score_timings_path, score_timings)

    print("Running score.py...")
    score_cmd = [
        sys.executable,
        os.path.join(HERE, "score.py"),
        "--pred",
        pred_dir,
        "--timings",
        score_timings_path,
        "--out",
        results_dir,
    ]
    score_proc = subprocess.run(score_cmd, cwd=REPO, capture_output=True, text=True)
    score_stdout = score_proc.stdout or ""
    score_stderr = score_proc.stderr or ""
    print(score_stdout, end="" if score_stdout.endswith("\n") or not score_stdout else "\n")
    if score_stderr:
        print(score_stderr, file=sys.stderr)
    if score_proc.returncode != 0:
        print(f"score.py exited with {score_proc.returncode}", file=sys.stderr)

    sys.path.insert(0, HERE)
    import score as score_mod  # noqa: E402

    wer_rows = compute_wer_table(args.gold, entries, segments_by_stem, score_mod)
    duration_sec = round(time.time() - t0, 1)
    conditions = sorted({e["condition"] for e in entries})

    run_payload = {
        "region": args.region,
        "bucket": args.bucket,
        "runDir": os.path.relpath(run_dir, REPO).replace("\\", "/"),
        "jobNames": [jobs[e["stem"]]["job_name"] for e in entries],
        "jobs": [
            {
                "stem": e["stem"],
                "statementId": e["statementId"],
                "condition": e["condition"],
                "jobName": jobs[e["stem"]]["job_name"],
                "status": jobs[e["stem"]]["status"],
                "failure": jobs[e["stem"]].get("failure"),
            }
            for e in entries
        ],
        "audioEngine": manifest.get("engine"),
        "conditions": conditions,
        "durationSec": duration_sec,
        "perStatementWer": wer_rows,
        "scoreExitCode": score_proc.returncode,
        "fallbackNotes": fallback_notes,
        "note": "transcription and diarization only; synthetic TTS audio; comparison not evaluated",
    }
    write_json(os.path.join(run_dir, "run.json"), run_payload)
    write_json(os.path.join(run_dir, "score.console.json"), {"stdout": score_stdout, "stderr": score_stderr})

    print(f"Done. Outputs in {run_dir} ({duration_sec}s)")
    return 0 if score_proc.returncode == 0 else score_proc.returncode


if __name__ == "__main__":
    sys.exit(main())
