#!/usr/bin/env python3
"""TruStory evaluation scorer (standard library only, Python 3.9+).

Compares pipeline output with the labeled synthetic gold set and writes:
  metrics.json  strictly the UI EvaluationMetrics shape (fractions from 0 to 1)
  report.json   extra detail: counts, warnings, misses, false flags, unmatched flags
  report.md     short human readable summary

Usage:
  python eval/score.py --validate
  python eval/score.py --pred <dir with eval-NN.pred.json> --out <output dir>

Prediction file format (UI shapes, one file per case, named <caseId>.pred.json):
  {
    "caseId": "eval-01",
    "source": "model" | "simulated",
    "transcripts": { "<statementId>": [TranscriptSegment, ...] },
    "claims": [Claim, ...],
    "flags":  [ComparisonFlag, ...]
  }

Advisory tool evaluation only. This script never scores people.

Flag-to-gold alignment (identical for all cases):
  Match by ordered statement pair plus time-span overlap (transcripts) or
  sentence-index overlap (written statements) against gold claim spans.
  Overlap uses intersection over the shorter span; threshold is
  SPAN_OVERLAP_THRESHOLD (0.5). Predicted category is not required to match.
  Exact quote wording is not required. Gold labels and spans are never edited.
"""
import argparse
import itertools
import json
import math
import os
import re
import sys
from collections import Counter

LABELS = ["consistent", "potential_contradiction", "unrelated"]
# UI / pipeline also emit needs_review; gold pairs stay on LABELS only.
PRED_LABELS = LABELS + ["needs_review"]
CATEGORIES = ["person", "location", "time", "action", "object", "sequence"]
CONDITIONS = ["clean", "noisy", "accented", "low_bitrate"]
SEVERITY = {"clean": 0, "accented": 1, "noisy": 2, "low_bitrate": 3}
LABEL_PRIORITY = {
    "potential_contradiction": 3,
    "needs_review": 2,
    "consistent": 1,
    "unrelated": 0,
}
POS = "potential_contradiction"
POS_INCLUSIVE = {"potential_contradiction", "needs_review"}
MAP_THRESHOLD = 0.5  # token F1 needed to map an excerpt to a gold segment
TIME_SLACK_SEC = 2.0  # tolerance when checking predicted timestamps
SPAN_OVERLAP_THRESHOLD = 0.5  # time or sentence overlap to align a flag side to a gold span
DPS_TRANSCRIPTION_TARGET = 0.90
_SEG_NUM = re.compile(r"seg-(\d+)\s*$", re.I)


# ---------------------------------------------------------------- text utils
_ONES = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
}
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
    "eighty": 80, "ninety": 90,
}
_NUM_WORDS = set(_ONES) | set(_TENS)
_AMPM = {"am", "pm"}


def _consume_number_words(tokens, start):
    """Consume spoken number words into integer values (twenty five -> 25)."""
    values = []
    j = start
    while j < len(tokens) and tokens[j] in _NUM_WORDS:
        w = tokens[j]
        if w in _TENS and j + 1 < len(tokens) and tokens[j + 1] in _ONES and _ONES[tokens[j + 1]] < 10:
            values.append(_TENS[w] + _ONES[tokens[j + 1]])
            j += 2
            continue
        if w in _ONES:
            values.append(_ONES[w])
        else:
            values.append(_TENS[w])
        j += 1
    return j, values


def canonicalize_numbers_and_times(tokens):
    """Apply identically to reference and hypothesis after basic tokenization.

    - Spoken number words become digits (zero to twenty, plus tens such as thirty).
    - 'nine thirty pm' becomes '9:30 pm'.
    - '10:00 pm' becomes '10 pm' (H:00 equals H when followed by am/pm).
    """
    out = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", tok)
        if m:
            hour, minute = int(m.group(1)), m.group(2)
            nxt = tokens[i + 1] if i + 1 < len(tokens) else None
            if minute == "00" and nxt in _AMPM:
                out.append(str(hour))
            else:
                out.append(f"{hour}:{minute}")
            i += 1
            continue
        if tok in _NUM_WORDS:
            j, values = _consume_number_words(tokens, i)
            nxt = tokens[j] if j < len(tokens) else None
            if nxt in _AMPM and values:
                if len(values) == 1:
                    out.append(str(values[0]))
                elif len(values) >= 2 and values[0] <= 24 and values[1] < 60:
                    out.append(f"{values[0]}:{values[1]:02d}")
                    for extra in values[2:]:
                        out.append(str(extra))
                else:
                    for v in values:
                        out.append(str(v))
                i = j
                continue
            for v in values:
                out.append(str(v))
            i = j
            continue
        out.append(tok)
        i += 1
    return out


def norm_tokens(text):
    t = (text or "").lower().replace("’", "'")
    t = re.sub(r"(?<=[a-z])\.(?=[a-z])", "", t)          # p.m. becomes pm
    t = re.sub(r"(?<!\d):|:(?!\d)", " ", t)               # keep colons inside times
    t = re.sub(r"[^a-z0-9':]+", " ", t)
    tokens = [w.strip("'") for w in t.split() if w.strip("'")]
    return canonicalize_numbers_and_times(tokens)


def edit_distance(ref, hyp):
    prev = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        cur = [i]
        for j, h in enumerate(hyp, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (0 if r == h else 1)))
        prev = cur
    return prev[-1]


def wer_counts(ref_text, hyp_text):
    ref, hyp = norm_tokens(ref_text), norm_tokens(hyp_text)
    return edit_distance(ref, hyp), len(ref)


def token_f1(a_tokens, b_tokens):
    ca, cb = Counter(a_tokens), Counter(b_tokens)
    inter = sum((ca & cb).values())
    if not inter:
        return 0.0
    p, r = inter / sum(ca.values()), inter / sum(cb.values())
    return 2 * p * r / (p + r)


def containment(sub_tokens, full_tokens):
    cs, cf = Counter(sub_tokens), Counter(full_tokens)
    return sum((cs & cf).values()) / max(1, sum(cs.values()))


# ------------------------------------------------------------------ diarization
def diarization_error_rate(ref_segs, hyp_segs, step=0.05, collar=0.25):
    """Frame based DER with optimal speaker label mapping and a scoring collar."""
    if not ref_segs:
        return None
    end = max(s["endSec"] for s in list(ref_segs) + list(hyp_segs))
    n = int(math.ceil(end / step)) + 1

    def frames(segs):
        arr = [None] * n
        for s in segs:
            for i in range(int(s["startSec"] / step), min(n, int(math.ceil(s["endSec"] / step)))):
                arr[i] = s["speaker"]
        return arr

    ref, hyp = frames(ref_segs), frames(hyp_segs)
    bounds = [b for s in ref_segs for b in (s["startSec"], s["endSec"])]
    scored = [not any(abs((i + 0.5) * step - b) <= collar for b in bounds) for i in range(n)]
    ref_labels = sorted({s["speaker"] for s in ref_segs})
    hyp_labels = sorted({s["speaker"] for s in hyp_segs})
    overlap = Counter()
    for i in range(n):
        if scored[i] and ref[i] is not None and hyp[i] is not None:
            overlap[(hyp[i], ref[i])] += 1
    best, best_map = -1, {}
    pool = ref_labels + [None] * len(hyp_labels)
    for assign in set(itertools.permutations(pool, len(hyp_labels))):
        score = sum(overlap[(h, r)] for h, r in zip(hyp_labels, assign) if r is not None)
        if score > best:
            best, best_map = score, dict(zip(hyp_labels, assign))
    miss = fa = conf = total = 0
    for i in range(n):
        if not scored[i]:
            continue
        if ref[i] is not None:
            total += 1
            if hyp[i] is None:
                miss += 1
            elif best_map.get(hyp[i]) != ref[i]:
                conf += 1
        elif hyp[i] is not None:
            fa += 1
    return (miss + fa + conf) / total if total else None


# ------------------------------------------------------------------- gold set
def load_gold(gold_dir):
    cases = []
    for name in sorted(os.listdir(gold_dir)):
        if re.fullmatch(r"eval-\d+\.json", name):
            with open(os.path.join(gold_dir, name), encoding="utf-8") as f:
                cases.append(json.load(f))
    return cases


def pair_key(case, pair, claims_by_id):
    a, b = claims_by_id[pair["claimA"]], claims_by_id[pair["claimB"]]
    return (a["segmentId"], b["segmentId"], a["category"])


def validate_gold(cases):
    errors, stats = [], Counter()
    for case in cases:
        cid = case["caseId"]
        seg_text, stm_ids = {}, set()
        for st in case["statements"]:
            stm_ids.add(st["statementId"])
            if st.get("audioCondition") not in CONDITIONS + [None]:
                errors.append(f"{cid}: bad audioCondition on {st['statementId']}")
            for sg in st["segments"]:
                if sg["segmentId"] in seg_text:
                    errors.append(f"{cid}: duplicate segment id {sg['segmentId']}")
                seg_text[sg["segmentId"]] = (st["statementId"], sg["text"])
        claims = {}
        for c in case["claims"]:
            if c["claimId"] in claims:
                errors.append(f"{cid}: duplicate claim id {c['claimId']}")
            claims[c["claimId"]] = c
            if c["category"] not in CATEGORIES:
                errors.append(f"{cid}: bad category on {c['claimId']}")
            sid, text = seg_text.get(c["segmentId"], (None, ""))
            if sid != c["statementId"] or c["text"].lower() not in text.lower():
                errors.append(f"{cid}: claim {c['claimId']} text is not inside its segment")
        keys = {}
        for p in case["pairs"]:
            if p["label"] not in LABELS:
                errors.append(f"{cid}: bad label on {p['pairId']}")
            a, b = claims.get(p["claimA"]), claims.get(p["claimB"])
            if not a or not b:
                errors.append(f"{cid}: pair {p['pairId']} references a missing claim")
                continue
            if a["statementId"] >= b["statementId"]:
                errors.append(f"{cid}: pair {p['pairId']} must be cross statement and ordered A before B")
            if a["category"] != b["category"]:
                errors.append(f"{cid}: pair {p['pairId']} mixes categories")
            k = pair_key(case, p, claims)
            if k in keys:
                errors.append(f"{cid}: pairs {keys[k]} and {p['pairId']} share the key {k}")
            keys[k] = p["pairId"]
            stats[p["label"]] += 1
        stats["cases"] += 1
        stats["statements"] += len(case["statements"])
        stats["claims"] += len(case["claims"])
    for case in cases:
        raw = json.dumps(case, ensure_ascii=False)
        if chr(0x2014) in raw or chr(0x2013) in raw:
            errors.append(f"{case['caseId']}: contains an em or en dash")
    return errors, stats


# ----------------------------------------------------------------- case scoring
def worst_condition(conds):
    conds = [c for c in conds if c]
    return max(conds, key=lambda c: SEVERITY[c]) if conds else "clean"


def map_excerpt(excerpt, gold_segments):
    ex = norm_tokens(excerpt)
    best_f, best_seg = 0.0, None
    for g in gold_segments:
        f = token_f1(ex, norm_tokens(g["text"]))
        if f > best_f:
            best_f, best_seg = f, g
    return (best_seg, best_f) if best_f >= MAP_THRESHOLD else (None, best_f)


def is_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def side_complete(side):
    """True when a flag side has statement ID, speaker, excerpt, and a locator.

    Locator means a media timestamp range (startSec/endSec) and/or a sentence
    locator (segmentId with seg-N, or an explicit locationLabel). DPS target:
    both sides complete on every predicted flag (attributionCoverage = 100%).
    """
    if not isinstance(side, dict):
        return False
    if not (bool(side.get("statementId")) and bool((side.get("excerpt") or "").strip())
            and bool((side.get("speaker") or "").strip())):
        return False
    has_time = is_number(side.get("startSec")) and is_number(side.get("endSec"))
    has_sentence = bool(_SEG_NUM.search(side.get("segmentId") or "")) or bool(
        (side.get("locationLabel") or "").strip()
    )
    # Keep requiring segmentId when present in UI shapes; sentence locator uses it.
    if not side.get("segmentId") and not (side.get("locationLabel") or "").strip():
        return False
    return has_time or has_sentence


def sentence_index(segment_id):
    m = _SEG_NUM.search(segment_id or "")
    return int(m.group(1)) if m else None


def _is_written_statement(statement):
    if not statement:
        return False
    if statement.get("kind") in ("written", "notes"):
        return True
    segs = statement.get("segments") or []
    return bool(segs) and all(
        (sg.get("startSec") or 0) == 0 and (sg.get("endSec") or 0) == 0 for sg in segs
    )


def side_span(side, statement):
    """Return (kind, start, end) for overlap checks. kind is 'time' or 'sentence'."""
    if not side or not statement:
        return None
    if _is_written_statement(statement):
        idx = sentence_index(side.get("segmentId"))
        if idx is None:
            seg, _ = map_excerpt(side.get("excerpt", ""), statement.get("segments") or [])
            idx = sentence_index(seg["segmentId"]) if seg else None
        if idx is None:
            return None
        return ("sentence", float(idx), float(idx) + 1.0)
    start = side.get("startSec")
    end = side.get("endSec")
    if not is_number(start) or not is_number(end):
        return None
    if end < start:
        start, end = end, start
    # Degenerate media clocks still fall back to the mapped sentence/segment times.
    if end == start == 0:
        seg, _ = map_excerpt(side.get("excerpt", ""), statement.get("segments") or [])
        if not seg:
            return None
        return ("time", float(seg["startSec"]), float(seg["endSec"]))
    return ("time", float(start), float(end))


def gold_claim_span(claim, statement, segments_by_id):
    seg = segments_by_id.get(claim["segmentId"])
    if not seg or not statement:
        return None
    if _is_written_statement(statement):
        idx = sentence_index(seg["segmentId"])
        if idx is None:
            return None
        return ("sentence", float(idx), float(idx) + 1.0)
    start, end = float(seg["startSec"]), float(seg["endSec"])
    if end < start:
        start, end = end, start
    return ("time", start, end)


def span_overlap_ratio(a, b):
    """Intersection over the shorter span. 1.0 for identical point/sentence units."""
    if not a or not b or a[0] != b[0]:
        return 0.0
    _, a0, a1 = a
    _, b0, b1 = b
    if a1 < a0:
        a0, a1 = a1, a0
    if b1 < b0:
        b0, b1 = b1, b0
    if a1 == a0 and b1 == b0:
        return 1.0 if a0 == b0 else 0.0
    if a1 == a0:
        return 1.0 if b0 <= a0 <= b1 else 0.0
    if b1 == b0:
        return 1.0 if a0 <= b0 <= a1 else 0.0
    inter = max(0.0, min(a1, b1) - max(a0, b0))
    shorter = min(a1 - a0, b1 - b0)
    return inter / shorter if shorter > 0 else 0.0


def align_flag_to_gold_pairs(flag, gold, claims_by_id, statements_by_id, segments_by_id,
                             threshold=SPAN_OVERLAP_THRESHOLD):
    """Align a predicted flag to gold pairs by statement pair + span overlap (no gold edits).

    Returns a list of (gold_pair, overlap_a, overlap_b) sorted best-first.
    """
    a, b = flag.get("a"), flag.get("b")
    if not isinstance(a, dict) or not isinstance(b, dict):
        return []
    sa, sb = a.get("statementId"), b.get("statementId")
    if not sa or not sb or sa == sb:
        return []
    # Stable order matches gold pairs (claimA.statementId < claimB.statementId).
    if sa > sb:
        a, b = b, a
        sa, sb = sb, sa
    st_a, st_b = statements_by_id.get(sa), statements_by_id.get(sb)
    span_a, span_b = side_span(a, st_a), side_span(b, st_b)
    if not span_a or not span_b:
        return []
    matches = []
    for pair in gold["pairs"]:
        ca, cb = claims_by_id[pair["claimA"]], claims_by_id[pair["claimB"]]
        if ca["statementId"] != sa or cb["statementId"] != sb:
            continue
        gspan_a = gold_claim_span(ca, st_a, segments_by_id)
        gspan_b = gold_claim_span(cb, st_b, segments_by_id)
        oa = span_overlap_ratio(span_a, gspan_a)
        ob = span_overlap_ratio(span_b, gspan_b)
        if oa >= threshold and ob >= threshold:
            matches.append((pair, oa, ob))
    matches.sort(
        key=lambda row: (
            1 if row[0].get("label") == flag.get("label") else 0,
            1 if claims_by_id[row[0]["claimA"]].get("category") == flag.get("category") else 0,
            min(row[1], row[2]),
            row[1] * row[2],
        ),
        reverse=True,
    )
    return matches


def score_case(gold, pred, warnings):
    cid = gold["caseId"]
    stm = {s["statementId"]: s for s in gold["statements"]}
    claims = {c["claimId"]: c for c in gold["claims"]}
    segments_by_id = {sg["segmentId"]: sg for s in gold["statements"] for sg in s["segments"]}
    gold_pairs = {p["pairId"]: p for p in gold["pairs"]}
    cond_of = {sid: s.get("audioCondition") for sid, s in stm.items()}

    out = {"caseId": cid, "wer_edits": 0, "wer_ref": 0, "der": [], "flags": 0, "complete": 0,
           "grounded": 0, "tp": 0, "fn": 0, "fp_gold": 0, "fp_unlabeled": 0,
           "tp_inclusive": 0, "fn_inclusive": 0, "fp_gold_inclusive": 0, "fp_unlabeled_inclusive": 0,
           "confusion": [[0] * 3 for _ in range(3)], "unpredicted": 0,
           "by_cond": {c: Counter() for c in CONDITIONS}, "claims_gold": 0, "claims_found": 0,
           "claim_recall": 0.0,
           "missed": [], "false_flags": [], "unmatched_flags": [], "ungrounded": []}

    # --- transcription and diarization (video statements only)
    transcripts = pred.get("transcripts", {})
    for sid, st in stm.items():
        if st["kind"] != "video":
            continue
        segs = transcripts.get(sid)
        if not segs:
            warnings.append(f"{cid}: no predicted transcript for {sid}, skipped for WER and DER")
            continue
        hyp = sorted(segs, key=lambda s: s.get("startSec", 0))
        edits, n = wer_counts(" ".join(s["text"] for s in st["segments"]), " ".join(s["text"] for s in hyp))
        out["wer_edits"] += edits
        out["wer_ref"] += n
        d = diarization_error_rate(st["segments"], hyp)
        if d is not None:
            out["der"].append((d, sum(s["endSec"] - s["startSec"] for s in st["segments"])))

    # --- claim recall: gold claim matched when an extracted claim overlaps its span (>= 0.5)
    pred_claims = pred.get("claims", [])
    matched_gold = set()
    for gc in gold["claims"]:
        gst = stm.get(gc.get("statementId"))
        gspan = gold_claim_span(gc, gst, segments_by_id)
        if not gspan:
            continue
        for pc in pred_claims:
            if pc.get("statementId") != gc.get("statementId"):
                continue
            # Predicted claims carry segmentId from the source turn; use that span.
            pst = stm.get(pc.get("statementId"))
            pseg = segments_by_id.get(pc.get("segmentId"))
            if not pst or not pseg:
                continue
            if _is_written_statement(pst):
                idx = sentence_index(pseg.get("segmentId"))
                if idx is None:
                    continue
                pspan = ("sentence", float(idx), float(idx) + 1.0)
            else:
                pspan = ("time", float(pseg["startSec"]), float(pseg["endSec"]))
            if span_overlap_ratio(pspan, gspan) >= SPAN_OVERLAP_THRESHOLD:
                matched_gold.add(gc["claimId"])
                break
    out["claims_gold"] = len(gold["claims"])
    out["claims_found"] = len(matched_gold)
    out["claim_recall"] = round(len(matched_gold) / max(1, len(gold["claims"])), 4)

    # --- flags: align by statement pair + time/sentence span overlap (not predicted category)
    predicted = {}  # pairId -> best label
    for fl in pred.get("flags", []):
        out["flags"] += 1
        a, b = fl.get("a"), fl.get("b")
        complete = side_complete(a) and side_complete(b)
        out["complete"] += 1 if complete else 0
        matches = align_flag_to_gold_pairs(fl, gold, claims, stm, segments_by_id)
        grounded = complete and bool(matches)
        # Grounding without a gold pair: side spans must resolve inside each statement.
        if complete and not matches:
            sa = stm.get((a or {}).get("statementId"))
            sb = stm.get((b or {}).get("statementId"))
            grounded = side_span(a, sa) is not None and side_span(b, sb) is not None
        out["grounded"] += 1 if grounded else 0
        if not grounded:
            out["ungrounded"].append(fl.get("id", "?"))
        label = fl.get("label")
        cond = worst_condition([
            cond_of.get((a or {}).get("statementId")),
            cond_of.get((b or {}).get("statementId")),
        ])
        if not matches:
            if label in POS_INCLUSIVE:
                if label == POS:
                    out["fp_unlabeled"] += 1
                    out["by_cond"][cond]["fp"] += 1
                out["fp_unlabeled_inclusive"] += 1
                reason = "could not align to a gold pair by statement pair and span overlap"
                if (a or {}).get("statementId") == (b or {}).get("statementId"):
                    reason = "wrong statement pair (same statement)"
                out["unmatched_flags"].append({
                    "id": fl.get("id"),
                    "reason": reason,
                    "label": label,
                    "category": fl.get("category"),
                    "a": {
                        "statementId": (a or {}).get("statementId"),
                        "startSec": (a or {}).get("startSec"),
                        "endSec": (a or {}).get("endSec"),
                        "excerpt": (a or {}).get("excerpt"),
                    },
                    "b": {
                        "statementId": (b or {}).get("statementId"),
                        "startSec": (b or {}).get("startSec"),
                        "endSec": (b or {}).get("endSec"),
                        "excerpt": (b or {}).get("excerpt"),
                    },
                })
            continue
        # One flag maps to one gold pair: best by label match, then category match,
        # then overlap. Shared-span gold pairs (e.g. E01-P04 time and E01-P12 action)
        # stay distinct; category preference breaks the tie.
        best_pair, oa, ob = matches[0]
        pair_id = best_pair["pairId"]
        if label in LABEL_PRIORITY and (
            pair_id not in predicted
            or LABEL_PRIORITY[label] > LABEL_PRIORITY[predicted[pair_id]["label"]]
        ):
            predicted[pair_id] = {"label": label, "flag": fl, "overlap": (oa, ob)}

    for pair_id, gp in gold_pairs.items():
        ca = claims[gp["claimA"]]
        cb = claims[gp["claimB"]]
        cond = worst_condition([cond_of.get(ca["statementId"]), cond_of.get(cb["statementId"])])
        pred_row = predicted.get(pair_id)
        pl, gl = (pred_row["label"] if pred_row else None), gp["label"]
        if pl is None:
            out["unpredicted"] += 1
        elif pl in LABELS:
            out["confusion"][LABELS.index(pl)][LABELS.index(gl)] += 1
        # Primary: possible_contradiction only.
        if gl == POS:
            if pl == POS:
                out["tp"] += 1
                out["by_cond"][cond]["tp"] += 1
            else:
                out["fn"] += 1
                out["by_cond"][cond]["fn"] += 1
                out["missed"].append({"pairId": gp["pairId"], "gold": gl, "predicted": pl, "note": gp["note"]})
        elif pl == POS:
            out["fp_gold"] += 1
            out["by_cond"][cond]["fp"] += 1
            fl = pred_row["flag"]
            a, b = fl.get("a") or {}, fl.get("b") or {}
            out["false_flags"].append({
                "pairId": gp["pairId"],
                "gold": gl,
                "note": gp["note"],
                "flagId": fl.get("id"),
                "category": fl.get("category"),
                "a": {
                    "statementId": a.get("statementId"),
                    "startSec": a.get("startSec"),
                    "endSec": a.get("endSec"),
                    "excerpt": a.get("excerpt"),
                },
                "b": {
                    "statementId": b.get("statementId"),
                    "startSec": b.get("startSec"),
                    "endSec": b.get("endSec"),
                    "excerpt": b.get("excerpt"),
                },
            })
        # Inclusive: possible_contradiction + needs_review count as positive predictions.
        if gl == POS:
            if pl in POS_INCLUSIVE:
                out["tp_inclusive"] += 1
            else:
                out["fn_inclusive"] += 1
        elif pl in POS_INCLUSIVE:
            out["fp_gold_inclusive"] += 1
    return out


def prf(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return p, r, f


def aggregate(results, gold_cases, sources, warnings):
    edits = sum(r["wer_edits"] for r in results)
    ref = sum(r["wer_ref"] for r in results)
    if ref == 0:
        warnings.append("Transcription not evaluated (no predicted transcripts). transcriptionAccuracy is reported as 0.")
    wer = edits / ref if ref else 1.0
    der_w = sum(w for r in results for _, w in r["der"])
    der = sum(d * w for r in results for d, w in r["der"]) / der_w if der_w else 1.0
    if not der_w:
        warnings.append("Diarization not evaluated. diarizationErrorRate is reported as 1.")
    tp = sum(r["tp"] for r in results)
    fn = sum(r["fn"] for r in results)
    fp = sum(r["fp_gold"] + r["fp_unlabeled"] for r in results)
    p, rc, f = prf(tp, fp, fn)
    tp_i = sum(r["tp_inclusive"] for r in results)
    fn_i = sum(r["fn_inclusive"] for r in results)
    fp_i = sum(r["fp_gold_inclusive"] + r["fp_unlabeled_inclusive"] for r in results)
    p_i, rc_i, f_i = prf(tp_i, fp_i, fn_i)
    flags = sum(r["flags"] for r in results)
    if flags == 0:
        warnings.append("No flags were produced. attributionCoverage is reported as 0.")
    conf = [[sum(r["confusion"][i][j] for r in results) for j in range(3)] for i in range(3)]
    by_cond = []
    for c in CONDITIONS:
        t = sum(r["by_cond"][c]["tp"] for r in results)
        fpc = sum(r["by_cond"][c]["fp"] for r in results)
        fnc = sum(r["by_cond"][c]["fn"] for r in results)
        if t + fpc + fnc == 0:
            continue
        pc, rcc, fc = prf(t, fpc, fnc)
        by_cond.append({"condition": c, "precision": round(pc, 4), "recall": round(rcc, 4), "f1": round(fc, 4)})
    metrics = {
        "transcriptionAccuracy": round(max(0.0, 1 - wer), 4),
        "diarizationErrorRate": round(der, 4),
        "precision": round(p, 4), "recall": round(rc, 4), "f1": round(f, 4),
        "falseFlags": fp, "missedInconsistencies": fn,
        "attributionCoverage": round(sum(r["complete"] for r in results) / flags, 4) if flags else 0.0,
        "confusionMatrix": conf, "byAudioCondition": by_cond,
    }
    gold_counts = Counter(p["label"] for c in gold_cases for p in c["pairs"])
    claim_gold = sum(r["claims_gold"] for r in results)
    claim_found = sum(r["claims_found"] for r in results)
    report = {
        "source": sources, "dataset": "synthetic evaluation set v1 (not DPS data)",
        "gold": {"cases": len(gold_cases), "pairs": dict(gold_counts),
                 "claims": sum(len(c["claims"]) for c in gold_cases)},
        "counts": {"truePositives": tp, "falseFlags": fp, "falseFlagsOnGoldPairs": sum(r["fp_gold"] for r in results),
                   "falseFlagsUnlabeled": sum(r["fp_unlabeled"] for r in results), "missedInconsistencies": fn,
                   "goldPairsWithoutAnyFlag": sum(r["unpredicted"] for r in results), "flags": flags,
                   "truePositivesInclusive": tp_i, "falseFlagsInclusive": fp_i,
                   "missedInconsistenciesInclusive": fn_i},
        "transcription": {"wer": round(wer, 4), "referenceWords": ref, "meetsDpsTarget": (1 - wer) >= DPS_TRANSCRIPTION_TARGET},
        "attribution": {"complete": sum(r["complete"] for r in results), "grounded": sum(r["grounded"] for r in results),
                        "flags": flags, "ungroundedFlagIds": [i for r in results for i in r["ungrounded"]]},
        "claimRecall": round(claim_found / max(1, claim_gold), 4),
        "claimRecallByCase": [
            {"caseId": r["caseId"], "claimRecall": r["claim_recall"],
             "claimsFound": r["claims_found"], "claimsGold": r["claims_gold"]}
            for r in results
        ],
        "recallContradictionOnly": {
            "precision": round(p, 4), "recall": round(rc, 4), "f1": round(f, 4),
            "truePositives": tp, "falseFlags": fp, "missed": fn,
        },
        "recallIncludingNeedsReview": {
            "precision": round(p_i, 4), "recall": round(rc_i, 4), "f1": round(f_i, 4),
            "truePositives": tp_i, "falseFlags": fp_i, "missed": fn_i,
        },
        "confusionMatrixAxes": "rows are predicted, columns are actual, order: " + ", ".join(LABELS),
        "missed": [dict(m, caseId=r["caseId"]) for r in results for m in r["missed"]],
        "falseFlagsOnGold": [dict(m, caseId=r["caseId"]) for r in results for m in r["false_flags"]],
        "unmatchedFlags": [dict(m, caseId=r["caseId"]) for r in results for m in r["unmatched_flags"]],
        "notes": [
            "Unmatched contradiction flags count as false flags until a human adjudicates them. The gold set is not exhaustive.",
            "Primary precision/recall/F1 use possible contradiction only. Inclusive metrics also count needs_review as a positive prediction.",
            "Claim recall uses statement-matched span overlap at threshold 0.5 (same rule as flag alignment).",
            "All numbers describe synthetic data. They are not evidence about performance on real DPS material.",
        ],
        "warnings": warnings,
    }
    return metrics, report


def render_md(metrics, report):
    pct = lambda x: f"{x * 100:.1f}%"
    lines = [
        "# TruStory evaluation report",
        "",
        f"Source of predictions: {report['source']}",
        f"Dataset: {report['dataset']}",
        "",
        "| Metric | Value | DPS target |",
        "| --- | --- | --- |",
        f"| Transcription accuracy (1 minus WER) | {pct(metrics['transcriptionAccuracy'])} | at least 90% |",
        f"| Diarization error rate | {pct(metrics['diarizationErrorRate'])} | none set |",
        f"| Precision (possible contradiction) | {pct(metrics['precision'])} | known inconsistencies found |",
        f"| Recall (possible contradiction only) | {pct(metrics['recall'])} | |",
        f"| F1 (possible contradiction only) | {pct(metrics['f1'])} | |",
        f"| Recall (incl. needs review) | {pct(report['recallIncludingNeedsReview']['recall'])} | |",
        f"| F1 (incl. needs review) | {pct(report['recallIncludingNeedsReview']['f1'])} | |",
        f"| False flags | {metrics['falseFlags']} | |",
        f"| Missed inconsistencies | {metrics['missedInconsistencies']} | |",
        f"| Attribution coverage | {pct(metrics['attributionCoverage'])} | 100% |",
        f"| Claim recall (span overlap) | {pct(report['claimRecall'])} | |",
        "",
        "Confusion matrix (rows predicted, columns actual: consistent, possible contradiction, unrelated):",
        "",
    ]
    for lab, row in zip(LABELS, metrics["confusionMatrix"]):
        lines.append(f"- {lab}: {row}")
    if report["warnings"]:
        lines += ["", "Warnings:"] + [f"- {w}" for w in report["warnings"]]
    lines += ["", "These results are advisory test measurements on synthetic data."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gold", default=os.path.join(here, "dataset"))
    ap.add_argument("--pred")
    ap.add_argument("--out", default=os.path.join(here, "results"))
    ap.add_argument("--cases", nargs="*", help="optional case ids to score (default: all gold cases)")
    ap.add_argument("--validate", action="store_true", help="validate the gold set and exit")
    ap.add_argument("--timings", help="timings.json from eval/media/render_media.py; replaces estimated reference times")
    args = ap.parse_args(argv)
    gold = load_gold(args.gold)
    if args.cases:
        wanted = set(args.cases)
        gold = [g for g in gold if g["caseId"] in wanted]
        if not gold:
            print("No matching case ids for scoring.")
            return 2
    if args.timings:
        with open(args.timings, encoding="utf-8") as f:
            measured = json.load(f)
        used = 0
        for case in gold:
            for st in case["statements"]:
                rows = {r["segmentId"]: r for r in measured.get(st["statementId"], [])}
                if rows:
                    used += 1
                for sg in st["segments"]:
                    if sg["segmentId"] in rows:
                        sg["startSec"], sg["endSec"] = rows[sg["segmentId"]]["startSec"], rows[sg["segmentId"]]["endSec"]
        print(f"Using measured reference times for {used} statements.")
    errors, stats = validate_gold(gold)
    if errors:
        print("Gold set problems:")
        for e in errors:
            print("  -", e)
        return 1
    print(f"Gold set OK: {stats['cases']} cases, {stats['statements']} statements, {stats['claims']} claims, "
          f"pairs: {stats['potential_contradiction']} contradiction, {stats['consistent']} consistent, {stats['unrelated']} unrelated")
    if args.validate:
        return 0
    if not args.pred:
        print("Pass --pred <dir> to score predictions.")
        return 2
    warnings, results, sources = [], [], set()
    for case in gold:
        path = os.path.join(args.pred, f"{case['caseId']}.pred.json")
        if not os.path.exists(path):
            warnings.append(f"{case['caseId']}: no prediction file, all gold pairs counted as unpredicted")
            pred = {}
        else:
            with open(path, encoding="utf-8") as f:
                pred = json.load(f)
            sources.add(pred.get("source", "unknown"))
        results.append(score_case(case, pred, warnings))
    metrics, report = aggregate(results, gold, "+".join(sorted(sources)) or "none", warnings)
    os.makedirs(args.out, exist_ok=True)
    for name, payload in (("metrics.json", metrics), ("report.json", report)):
        with open(os.path.join(args.out, name), "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, indent=2)
            f.write("\n")
    with open(os.path.join(args.out, "report.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(render_md(metrics, report))
    print(render_md(metrics, report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
