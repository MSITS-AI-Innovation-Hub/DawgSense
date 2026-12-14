#!/usr/bin/env python3
"""Export pipeline output from a TruStory backend (or `npm run mock:live`) into the
prediction files that eval/score.py reads.

It follows docs/api-contract.md and expects the UI shapes (TranscriptSegment[], Claim[],
ComparisonFlag[], optionally wrapped as {"claims": [...]} or {"flags": [...]}).
If the real backend returns raw Transcribe or Bedrock JSON instead, export through the
UI adapters or ask the backend for the UI shapes.

How cases and statements are matched to the gold set:
  case:       live case "caseNumber" equals the gold caseId (for example eval-01)
  statement:  live statement "fileName" without extension equals the gold statementId
              (for example E01-S1.mp4 or E01-S3.txt)
So upload the files from eval/media/out with their original names, and create each case
with the case number eval-01 and so on.

Usage:
  python eval/export_predictions.py --out eval/pred-live
  (base URL and key come from --base and --key, or the env vars TRUSTORY_API_BASE_URL and
   TRUSTORY_API_KEY. Never put the key in a file you commit.)
Then:
  python eval/score.py --pred eval/pred-live --timings eval/media/out/timings.json --out eval/results
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import score  # noqa: E402


def api_get(base, key, path, timeout=30):
    req = urllib.request.Request(base.rstrip("/") + path, headers={
        "Authorization": f"Bearer {key}", "X-Api-Key": key, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise SystemExit(f"GET {path} failed with HTTP {e.code}")
    except urllib.error.URLError as e:
        raise SystemExit(f"GET {path} failed: {e.reason}")


def unwrap(data, name):
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get(name), list):
        return data[name]
    raise SystemExit(f"Unexpected response shape (wanted a list or an object with '{name}').")


def stem(file_name):
    return os.path.splitext(os.path.basename(file_name or ""))[0]


def export_case(base, key, gold, live_cases, warnings):
    live = next((c for c in live_cases if str(c.get("caseNumber", "")).lower() == gold["caseId"].lower()), None)
    if not live:
        warnings.append(f"{gold['caseId']}: no live case with caseNumber {gold['caseId']}")
        return None
    stms = unwrap(api_get(base, key, f"/cases/{live['id']}/statements"), "statements")
    gold_ids = {s["statementId"] for s in gold["statements"]}
    live_to_gold = {s["id"]: stem(s.get("fileName")) for s in stms if stem(s.get("fileName")) in gold_ids}
    for gid in gold_ids - set(live_to_gold.values()):
        warnings.append(f"{gold['caseId']}: no live statement with file name {gid}.*")
    transcripts = {}
    for lid, gid in live_to_gold.items():
        segs = unwrap(api_get(base, key, f"/statements/{lid}/transcript"), "segments")
        for sg in segs:
            sg["statementId"] = gid
        transcripts[gid] = segs
    claims = unwrap(api_get(base, key, f"/cases/{live['id']}/claims"), "claims")
    for c in claims:
        c["statementId"] = live_to_gold.get(c.get("statementId"), c.get("statementId"))
    flags = unwrap(api_get(base, key, f"/cases/{live['id']}/flags"), "flags")
    for fl in flags:
        for side in ("a", "b"):
            if isinstance(fl.get(side), dict):
                fl[side]["statementId"] = live_to_gold.get(fl[side].get("statementId"), fl[side].get("statementId"))
    return {"caseId": gold["caseId"], "source": "model", "transcripts": transcripts, "claims": claims, "flags": flags}


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default=os.environ.get("TRUSTORY_API_BASE_URL"))
    ap.add_argument("--key", default=os.environ.get("TRUSTORY_API_KEY"))
    ap.add_argument("--gold", default=os.path.join(here, "dataset"))
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    if not args.base or not args.key:
        sys.exit("Set --base and --key, or the env vars TRUSTORY_API_BASE_URL and TRUSTORY_API_KEY.")
    live_cases = unwrap(api_get(args.base, args.key, "/cases"), "cases")
    os.makedirs(args.out, exist_ok=True)
    warnings, written = [], 0
    for gold in score.load_gold(args.gold):
        pred = export_case(args.base, args.key, gold, live_cases, warnings)
        if pred:
            with open(os.path.join(args.out, f"{gold['caseId']}.pred.json"), "w", encoding="utf-8", newline="\n") as f:
                json.dump(pred, f, indent=2)
                f.write("\n")
            written += 1
    for w in warnings:
        print("WARNING:", w)
    print(f"Exported {written} case(s) to {args.out} (source: model).")
    return 0 if written else 1


if __name__ == "__main__":
    sys.exit(main())
