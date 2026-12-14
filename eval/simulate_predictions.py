#!/usr/bin/env python3
"""Creates SIMULATED predictions from the gold set so the scoring script and the
Evaluation page can be tested without AWS. Every file is tagged source "simulated".

These numbers are NOT results. Never present simulated output as model performance.

Usage: python eval/simulate_predictions.py --out <dir> [--seed 7]
"""
import argparse
import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import score  # noqa: E402

WORD_ERROR = {"clean": 0.03, "accented": 0.08, "noisy": 0.12, "low_bitrate": 0.15, None: 0.02}
FILLER = ["the", "uh", "and", "a", "then"]


def corrupt(text, rate, rng):
    out = []
    for w in text.split():
        r = rng.random()
        if r < rate / 3:
            continue                      # deletion
        if r < 2 * rate / 3:
            out.append(rng.choice(FILLER))  # substitution
            continue
        out.append(w)
        if r > 1 - rate / 6:
            out.append(rng.choice(FILLER))  # insertion
    return " ".join(out) or text


def simulate_case(gold, rng):
    cid = gold["caseId"]
    transcripts, seg_ids = {}, {}
    for st in gold["statements"]:
        rate = WORD_ERROR[st.get("audioCondition")] if st["kind"] == "video" else 0.0
        segs = []
        for i, sg in enumerate(st["segments"]):
            jitter = rng.uniform(-0.15, 0.15) if st["kind"] == "video" else 0.0
            spk = sg["speaker"]
            if st["kind"] == "video":
                spk = "Speaker 2" if spk == "Speaker 1" else "Speaker 1"  # labels swapped on purpose
            seg = {"id": f"sim-{st['statementId']}-{i}", "statementId": st["statementId"],
                   "startSec": round(max(0.0, sg["startSec"] + jitter), 2),
                   "endSec": round(max(0.0, sg["endSec"] + jitter), 2), "speaker": spk,
                   "text": corrupt(sg["text"], rate, rng), "confidence": round(rng.uniform(0.8, 0.99), 2)}
            segs.append(seg)
            seg_ids[sg["segmentId"]] = seg
        transcripts[st["statementId"]] = segs
    claims = []
    for n, c in enumerate(gold["claims"]):
        if rng.random() < 0.10:
            continue
        seg = seg_ids[c["segmentId"]]
        claims.append({"id": f"sim-clm-{n}", "statementId": c["statementId"], "segmentId": seg["id"],
                       "category": c["category"], "text": c["text"], "normalized": c["normalized"],
                       "startSec": seg["startSec"]})
    cl = {c["claimId"]: c for c in gold["claims"]}

    def side(claim, drop_excerpt=False):
        seg = seg_ids[claim["segmentId"]]
        return {"statementId": claim["statementId"], "segmentId": seg["id"], "startSec": seg["startSec"],
                "endSec": seg["endSec"], "speaker": seg["speaker"],
                "excerpt": "" if drop_excerpt else seg["text"]}

    flags, used = [], set()
    for n, p in enumerate(gold["pairs"]):
        a, b = cl[p["claimA"]], cl[p["claimB"]]
        used.add((a["segmentId"], b["segmentId"], a["category"]))
        if rng.random() < 0.10:
            continue                        # no flag produced
        label = p["label"]
        if rng.random() < 0.15:
            label = rng.choice([x for x in score.LABELS if x != label])
        flags.append({"id": f"sim-flg-{cid}-{n}", "caseId": cid, "label": label,
                      "confidence": round(rng.uniform(0.6, 0.95), 2), "topic": "Simulated",
                      "category": a["category"], "explanation": "Simulated output for testing the scoring script.",
                      "a": side(a, rng.random() < 0.05), "b": side(b), "reviewStatus": "open",
                      "claimIds": [f"sim-clm-{n}", f"sim-clm-{n}"]})
    extra = 0
    for a in gold["claims"]:
        for b in gold["claims"]:
            if extra >= 2:
                break
            if (a["statementId"] < b["statementId"] and a["category"] == b["category"]
                    and (a["segmentId"], b["segmentId"], a["category"]) not in used and rng.random() < 0.05):
                used.add((a["segmentId"], b["segmentId"], a["category"]))
                flags.append({"id": f"sim-flg-{cid}-x{extra}", "caseId": cid, "label": "potential_contradiction",
                              "confidence": 0.7, "topic": "Simulated", "category": a["category"],
                              "explanation": "Simulated extra flag.", "a": side(a), "b": side(b), "reviewStatus": "open"})
                extra += 1
    return {"caseId": cid, "source": "simulated", "transcripts": transcripts, "claims": claims, "flags": flags}


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser()
    ap.add_argument("--gold", default=os.path.join(here, "dataset"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args(argv)
    rng = random.Random(args.seed)
    os.makedirs(args.out, exist_ok=True)
    for gold in score.load_gold(args.gold):
        with open(os.path.join(args.out, f"{gold['caseId']}.pred.json"), "w", encoding="utf-8", newline="\n") as f:
            json.dump(simulate_case(gold, rng), f, indent=2)
            f.write("\n")
    print(f"Wrote SIMULATED predictions to {args.out}. These are not results.")


if __name__ == "__main__":
    main()
