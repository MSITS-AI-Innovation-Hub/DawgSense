#!/usr/bin/env python3
"""Map the output of Bedrockfunction.py (Cedric's Bedrock Lambda) to the UI contract.

Bedrockfunction.py writes results/<case>/claims.json and results/<case>/flags.json in its
own shape. The UI (src/types/index.ts) and eval/score.py expect Claim[] and
ComparisonFlag[]. This module is the single place where that translation happens, so the
same code can serve the evaluation runner and a future bridge API.

Rules (all deliberate, see trustory/claim-comparison-contract.md):
  - Attribution comes from the stored transcript turn, never from the model. The excerpt
    is the full turn text, the model's exact_quote becomes a highlight phrase.
  - Labels: potentially_contradictory / possible_contradiction -> potential_contradiction.
    needs_review stays needs_review. "divergent" has no direct UI equivalent; it maps to
    the value of divergent_as (default "consistent") and the original label is kept in
    rawLabel.
  - Confidence: low 0.4, medium 0.7, high 0.9. Order disagreement already forces low.
  - Category: the claim_type of side a. "other" becomes "action". If the two sides have
    different claim types the flag keeps side a's type and records both in rawTypes.
  - No em dashes or en dashes in any text that reaches the UI.
"""

import re

LABEL_MAP = {
    "potentially_contradictory": "potential_contradiction",
    "possible_contradiction": "potential_contradiction",
    "needs_review": "needs_review",
    "consistent": "consistent",
    "unrelated": "unrelated",
}
CONFIDENCE_MAP = {"low": 0.4, "medium": 0.7, "high": 0.9}
CATEGORIES = {"person", "location", "time", "action", "object", "sequence"}
_DASHES = {0x2014: ", ", 0x2013: "-"}
_SEG_NUM = re.compile(r"seg-(\d+)\s*$", re.I)
SPAN_OVERLAP_THRESHOLD = 0.5  # same rule as eval/score.py; do not drift during Step 5


def clean(text):
    return (text or "").translate(_DASHES).strip()


def category_of(claim_type):
    return claim_type if claim_type in CATEGORIES else "action"


def secs(ms):
    return round((ms or 0) / 1000.0, 2)


def sentence_number(segment_id):
    m = _SEG_NUM.search(segment_id or "")
    return (int(m.group(1)) + 1) if m else 1


def written_location_label(segment_id, page=None):
    n = sentence_number(segment_id)
    if page is not None:
        return f"Written statement, page {page}, sentence {n}"
    return f"Written statement, sentence {n}"


def location_label_for(turn, cite, segment_id):
    """Prefer an explicit segment locationLabel; else sentence (and optional page)."""
    explicit = (turn.get("locationLabel") or "").strip()
    if explicit:
        return explicit
    start = turn.get("start_ms", cite.get("start_ms")) or 0
    end = turn.get("end_ms", cite.get("end_ms")) or 0
    if start == 0 and end == 0:
        page = turn.get("page")
        return written_location_label(segment_id, page=page)
    return None


def map_claim(c, turns):
    turn = turns.get(c["turn_id"], {})
    parts = [c.get("subject"), c.get("action"), c.get("object"), c.get("location"), c.get("time")]
    return {
        "id": c["claim_id"],
        "statementId": c["statement_id"],
        "segmentId": c["turn_id"],
        "category": category_of(c.get("claim_type")),
        "text": clean(c["exact_quote"]),
        "normalized": clean(" ".join(p for p in parts if p)),
        "startSec": secs(turn.get("start_ms", c.get("start_ms"))),
    }


def _side(cite, claims_by_id, turns):
    claim = claims_by_id.get(cite["claim_id"], {})
    turn = turns.get(claim.get("turn_id")) or {}
    segment_id = claim.get("turn_id") or cite["claim_id"]
    side = {
        "statementId": cite["statement_id"],
        "segmentId": segment_id,
        "startSec": secs(turn.get("start_ms", cite.get("start_ms"))),
        "endSec": secs(turn.get("end_ms", cite.get("end_ms"))),
        "speaker": turn.get("display_speaker") or cite.get("speaker") or "",
        "excerpt": clean(turn.get("text") or cite.get("exact_quote")),
        "highlightPhrases": [clean(cite["exact_quote"])],
    }
    loc = location_label_for(turn, cite, segment_id)
    if loc:
        side["locationLabel"] = loc
    return side


def map_flag(f, case_id, claims_by_id, turns, divergent_as="consistent"):
    raw = f["label"]
    label = LABEL_MAP.get(raw, divergent_as if raw == "divergent" else None)
    if label is None:
        raise ValueError(f"unknown label {raw!r} on flag {f.get('flag_id')}")
    ca = claims_by_id.get(f["claim_a"]["claim_id"], {})
    cb = claims_by_id.get(f["claim_b"]["claim_id"], {})
    topic = clean(" ".join(p for p in (ca.get("subject"), ca.get("action")) if p))[:80] or "Compared passages"
    out = {
        "id": f["flag_id"],
        "caseId": case_id,
        "label": label,
        "confidence": CONFIDENCE_MAP.get(f.get("confidence"), 0.4),
        "topic": topic,
        "category": category_of(ca.get("claim_type")),
        "explanation": clean(f.get("explanation")),
        "a": _side(f["claim_a"], claims_by_id, turns),
        "b": _side(f["claim_b"], claims_by_id, turns),
        "reviewStatus": "open",
        "claimIds": [f["claim_a"]["claim_id"], f["claim_b"]["claim_id"]],
        "rawLabel": raw,
    }
    if ca.get("claim_type") != cb.get("claim_type"):
        out["rawTypes"] = [ca.get("claim_type"), cb.get("claim_type")]
    if f.get("order_disagreement"):
        out["orderDisagreement"] = True
    # Keep sides ordered by statement id so scoring and display are stable.
    if out["a"]["statementId"] > out["b"]["statementId"]:
        out["a"], out["b"] = out["b"], out["a"]
        out["claimIds"] = out["claimIds"][::-1]
    return out


def _side_span(side):
    """Return (kind, start, end) for overlap. kind is 'time' or 'sentence'."""
    if not isinstance(side, dict):
        return None
    start, end = side.get("startSec"), side.get("endSec")
    written = bool(side.get("locationLabel")) or (
        isinstance(start, (int, float)) and isinstance(end, (int, float)) and start == 0 and end == 0
    )
    if written:
        m = _SEG_NUM.search(side.get("segmentId") or "")
        if not m:
            return None
        idx = float(m.group(1))
        return ("sentence", idx, idx + 1.0)
    if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
        return None
    if end < start:
        start, end = end, start
    return ("time", float(start), float(end))


def span_overlap_ratio(a, b):
    """Intersection over the shorter span (matches eval/score.py)."""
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


def _ordered_pair_key(flag):
    a, b = flag.get("a") or {}, flag.get("b") or {}
    sa, sb = a.get("statementId"), b.get("statementId")
    if not sa or not sb or sa == sb:
        return None
    if sa <= sb:
        return (sa, sb), a, b
    return (sb, sa), b, a


def _pair_spans_overlap(left, right, threshold=SPAN_OVERLAP_THRESHOLD):
    """Same ordered statement pair with both sides overlapping at threshold."""
    key_l = _ordered_pair_key(left)
    key_r = _ordered_pair_key(right)
    if not key_l or not key_r or key_l[0] != key_r[0]:
        return False
    _, la, lb = key_l
    _, ra, rb = key_r
    oa = span_overlap_ratio(_side_span(la), _side_span(ra))
    ob = span_overlap_ratio(_side_span(lb), _side_span(rb))
    return oa >= threshold and ob >= threshold


def flags_mergeable(left, right, threshold=SPAN_OVERLAP_THRESHOLD):
    """Same ordered statement pair, label, and category; both sides overlap at threshold.

    Category is included so distinct axes on shared spans (for example a time pair and
    an action pair) are not collapsed. Pipeline duplicates share label and category.
    """
    if (left or {}).get("label") != (right or {}).get("label"):
        return False
    if (left or {}).get("category") != (right or {}).get("category"):
        return False
    return _pair_spans_overlap(left, right, threshold)


def flags_cross_label_mergeable(left, right, threshold=SPAN_OVERLAP_THRESHOLD):
    """possible contradiction and needs_review on the same pair with overlapping spans."""
    labels = {(left or {}).get("label"), (right or {}).get("label")}
    if labels != {"potential_contradiction", "needs_review"}:
        return False
    return _pair_spans_overlap(left, right, threshold)


def _unique_excerpts(values):
    out, seen = [], set()
    for v in values:
        t = (v or "").strip()
        if not t or t in seen:
            continue
        seen.add(t)
        out.append(t)
    return out


def _ensure_supporting_quotes(flag):
    copy = dict(flag)
    copy["a"] = dict(flag.get("a") or {})
    copy["b"] = dict(flag.get("b") or {})
    sq = flag.get("supportingQuotes") or {}
    copy["supportingQuotes"] = {
        "a": _unique_excerpts([copy["a"].get("excerpt"), *((sq.get("a") or []))]),
        "b": _unique_excerpts([copy["b"].get("excerpt"), *((sq.get("b") or []))]),
    }
    return copy


def _absorb_flag_excerpts(host, fl):
    key_f = _ordered_pair_key(fl)
    fa = fb = {}
    if key_f:
        _, fa, fb = key_f
    extra_a = [fa.get("excerpt")]
    extra_b = [fb.get("excerpt")]
    sq = fl.get("supportingQuotes") or {}
    extra_a.extend(sq.get("a") or [])
    extra_b.extend(sq.get("b") or [])
    host["supportingQuotes"]["a"] = _unique_excerpts(host["supportingQuotes"]["a"] + extra_a)
    host["supportingQuotes"]["b"] = _unique_excerpts(host["supportingQuotes"]["b"] + extra_b)
    for side_key in ("a", "b"):
        phrases = list((host[side_key].get("highlightPhrases") or []))
        for p in ((fl.get(side_key) or {}).get("highlightPhrases") or []):
            if p and p not in phrases:
                phrases.append(p)
        if phrases:
            host[side_key]["highlightPhrases"] = phrases
    if fl.get("orderDisagreement"):
        host["orderDisagreement"] = True


def merge_duplicate_flags(flags, threshold=SPAN_OVERLAP_THRESHOLD):
    """Merge flags with the same ordered statement pair, overlapping spans, and label.

    Keeps the highest-confidence flag as the primary row and stores every distinct
    side excerpt under supportingQuotes.a / supportingQuotes.b.
    """
    merged = []
    for fl in flags or []:
        host = next((m for m in merged if flags_mergeable(m, fl, threshold)), None)
        if host is None:
            merged.append(_ensure_supporting_quotes(fl))
            continue
        key_f = _ordered_pair_key(fl)
        fa = fb = {}
        if key_f:
            _, fa, fb = key_f
        if (fl.get("confidence") or 0) > (host.get("confidence") or 0):
            # Promote higher-confidence sides/meta while preserving prior excerpts.
            host["confidence"] = fl.get("confidence")
            host["id"] = fl.get("id", host.get("id"))
            host["topic"] = fl.get("topic", host.get("topic"))
            host["category"] = fl.get("category", host.get("category"))
            host["explanation"] = fl.get("explanation", host.get("explanation"))
            if fl.get("claimIds"):
                host["claimIds"] = list(fl["claimIds"])
            host["a"] = dict(fa or fl.get("a") or {})
            host["b"] = dict(fb or fl.get("b") or {})
        _absorb_flag_excerpts(host, fl)
    return merged


def merge_cross_label_flags(flags, threshold=SPAN_OVERLAP_THRESHOLD):
    """Keep potential_contradiction when a needs_review covers the same overlapping pair.

    The absorbed needs_review excerpts are retained under supportingQuotes.
    """
    merged = []
    for fl in flags or []:
        host = next((m for m in merged if flags_cross_label_mergeable(m, fl, threshold)), None)
        if host is None:
            merged.append(_ensure_supporting_quotes(fl))
            continue
        # Prefer the contradiction row as the survivor.
        if fl.get("label") == "potential_contradiction" and host.get("label") != "potential_contradiction":
            survivor = _ensure_supporting_quotes(fl)
            _absorb_flag_excerpts(survivor, host)
            # Replace host in place so later merges still see the contradiction.
            idx = merged.index(host)
            merged[idx] = survivor
            host = survivor
        else:
            _absorb_flag_excerpts(host, fl)
    return merged


def map_case(case_id, raw_claims, raw_flags, turns, divergent_as="consistent"):
    """turns: dict turn_id -> turn (text, start_ms, end_ms, speaker, display_speaker)."""
    by_id = {c["claim_id"]: c for c in raw_claims}
    claims = [map_claim(c, turns) for c in raw_claims]
    flags = [map_flag(f, case_id, by_id, turns, divergent_as) for f in raw_flags]
    flags = merge_duplicate_flags(flags)
    flags = merge_cross_label_flags(flags)
    return claims, flags
