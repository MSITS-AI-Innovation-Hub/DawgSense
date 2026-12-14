#!/usr/bin/env python3
"""Documented cleanup helper for TruStory synthetic eval data.

Does NOT delete anything unless you pass --execute. Default mode is dry-run only.

Scope (eval / PoC only):
  - Optional named S3 prefixes under trustory work/ingest
    buckets that hold eval media or prediction exports.
  - Local folders such as eval/media/out*, eval/sim, eval/results*, fixtures/eval-results.

Production retention is owned by S3 lifecycle and Object Lock (see infra/README.md):
  - ingest bucket: expire after retentionDays (default 30)
  - work bucket prefixes: expire after retentionDays
  - evidence bucket: Object Lock governance for retentionDays, then lifecycle expiry

Never use this script to bypass Object Lock or to erase sealed evidence early.
Never point --execute at live case evidence without an explicit case id list.

Examples:
  python scripts/cleanup_eval_data.py
  python scripts/cleanup_eval_data.py --local-only
  python scripts/cleanup_eval_data.py --execute --local-only
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL_CANDIDATES = [
    ROOT / "eval" / "media" / "out",
    ROOT / "eval" / "media" / "out-draft-05-10",
    ROOT / "eval" / "sim",
    ROOT / "eval" / "results",
    ROOT / "eval" / "results-sim",
    ROOT / "fixtures" / "eval-results",
]


def list_local():
    found = []
    for p in LOCAL_CANDIDATES:
        if p.exists():
            size = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            found.append((p, size))
    return found


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--local-only", action="store_true", help="only consider local eval folders")
    ap.add_argument("--execute", action="store_true", help="actually delete listed local folders (off by default)")
    ap.add_argument(
        "--allow-s3",
        action="store_true",
        help="reserved: print S3 guidance only; this script never deletes S3 objects",
    )
    args = ap.parse_args()

    print("TruStory eval cleanup (advisory / synthetic data only).")
    print("Default is dry-run. Pass --execute to delete local folders listed below.")
    print()
    local = list_local()
    if not local:
        print("No local eval output folders found.")
    else:
        print("Local candidates:")
        for path, size in local:
            print(f"  {path}  ({size} bytes)")
    print()
    print("S3 retention (no deletes from this script):")
    print("  ingest: lifecycle expire after retentionDays (default 30)")
    print("  work: lifecycle expire transcripts/segments/parsed/results after retentionDays")
    print("  evidence: Object Lock governance for retentionDays, then lifecycle expire")
    if args.allow_s3:
        print("  To empty a sandbox eval bucket later, use AWS console or aws s3 rm with an")
        print("  explicit bucket name after confirming it is not sealed evidence.")
    if args.execute:
        if not args.local_only and not local:
            print("Nothing to delete.")
            return 0
        if not args.local_only:
            print("Refusing S3 deletes. Re-run with --local-only --execute for local folders only.")
            return 2
        for path, _ in local:
            print(f"Removing {path}")
            shutil.rmtree(path)
        print("Done.")
    else:
        print("Dry-run complete. No files deleted.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
