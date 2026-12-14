import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import score  # noqa: E402


def mini_gold():
    def stm(sid, texts):
        return {"statementId": sid, "kind": "written", "title": sid, "speakerLabel": sid, "audioCondition": None,
                "segments": [{"segmentId": f"{sid}-seg-{i}", "startSec": 0, "endSec": 0, "speaker": "Author", "text": t}
                             for i, t in enumerate(texts)]}
    s1 = stm("T-S1", ["alpha one left at nine", "bravo two red bag here", "charlie three walked home slowly", "delta four saw a cat"])
    s2 = stm("T-S2", ["echo five left at ten", "foxtrot six blue bag there", "golf seven stayed home all night", "hotel eight drove a truck"])
    claims, pairs = [], []
    for i, cat in enumerate(["time", "object", "action", "person"]):
        for sid in ("T-S1", "T-S2"):
            claims.append({"claimId": f"{sid}-c{i}", "statementId": sid, "segmentId": f"{sid}-seg-{i}", "category": cat,
                           "text": s1["segments"][i]["text"] if sid == "T-S1" else s2["segments"][i]["text"],
                           "normalized": "x"})
    labels = ["potential_contradiction", "potential_contradiction", "consistent", "unrelated"]
    for i, lab in enumerate(labels):
        pairs.append({"pairId": f"P{i}", "claimA": f"T-S1-c{i}", "claimB": f"T-S2-c{i}", "label": lab, "note": "n"})
    return {"caseId": "t-01", "title": "t", "statements": [s1, s2], "claims": claims, "pairs": pairs}


def flag(gold, i, label, category, complete=True, j=None):
    """Build a flag whose sides overlap gold segments i and j (default j=i)."""
    s1, s2 = gold["statements"]
    jb = i if j is None else j
    a, b = s1["segments"][i], s2["segments"][jb]
    def side(sg, sid):
        return {
            "statementId": sid,
            "segmentId": sg["segmentId"],
            "startSec": sg["startSec"],
            "endSec": sg["endSec"],
            "speaker": "Author",
            "excerpt": sg["text"] if complete else "",
        }
    return {"id": f"f{i}{jb}{label}{category}", "label": label, "category": category,
            "a": side(a, "T-S1"), "b": side(b, "T-S2")}


class TextTests(unittest.TestCase):
    def test_wer_insertion(self):
        self.assertEqual(score.wer_counts("the cat sat", "the cat sat down"), (1, 3))

    def test_wer_normalization(self):
        self.assertEqual(score.norm_tokens("Left at 9:30 p.m., then home."), ["left", "at", "9:30", "pm", "then", "home"])
        self.assertEqual(score.wer_counts("I left at 9:30 PM", "i left at 9:30 p.m."), (0, 5))

    def test_spoken_time_nine_thirty(self):
        self.assertEqual(score.norm_tokens("9:30 PM"), score.norm_tokens("nine thirty p.m."))
        self.assertEqual(score.wer_counts("9:30 PM", "nine thirty p.m."), (0, 2))

    def test_clock_hour_only_vs_h00(self):
        self.assertEqual(score.norm_tokens("10:00 PM"), score.norm_tokens("10 p.m."))
        self.assertEqual(score.wer_counts("10:00 PM", "10 p.m."), (0, 2))

    def test_twelve_vs_12(self):
        self.assertEqual(score.norm_tokens("twelve"), score.norm_tokens("12"))
        self.assertEqual(score.wer_counts("twelve bikes", "12 bikes"), (0, 2))

    def test_two_vs_2(self):
        self.assertEqual(score.norm_tokens("two"), score.norm_tokens("2"))
        self.assertEqual(score.wer_counts("only two people", "only 2 people"), (0, 3))


class DerTests(unittest.TestCase):
    def test_miss_only(self):
        ref = [{"speaker": "A", "startSec": 0, "endSec": 2}, {"speaker": "B", "startSec": 2, "endSec": 4}]
        hyp = [{"speaker": "X", "startSec": 0, "endSec": 2}, {"speaker": "Y", "startSec": 2, "endSec": 3.5}]
        self.assertAlmostEqual(score.diarization_error_rate(ref, hyp, collar=0), 0.125, places=2)

    def test_label_swap_is_free(self):
        ref = [{"speaker": "A", "startSec": 0, "endSec": 2}, {"speaker": "B", "startSec": 2, "endSec": 4}]
        hyp = [{"speaker": "B", "startSec": 0, "endSec": 2}, {"speaker": "A", "startSec": 2, "endSec": 4}]
        self.assertAlmostEqual(score.diarization_error_rate(ref, hyp, collar=0), 0.0, places=3)


class PairTests(unittest.TestCase):
    def test_counts(self):
        g = mini_gold()
        flags = [flag(g, 0, "potential_contradiction", "time"),   # TP
                 flag(g, 1, "consistent", "object"),              # miss (gold contradiction)
                 flag(g, 2, "potential_contradiction", "action"),  # false flag on a consistent pair
                 flag(g, 0, "potential_contradiction", "time", j=1)]  # unlabeled: no gold pair for seg0/seg1
        r = score.score_case(g, {"flags": flags}, [])
        self.assertEqual((r["tp"], r["fn"], r["fp_gold"], r["fp_unlabeled"], r["unpredicted"]), (1, 1, 1, 1, 1))
        m, rep = score.aggregate([r], [g], "test", [])
        self.assertAlmostEqual(m["precision"], 1 / 3, places=3)
        self.assertAlmostEqual(m["recall"], 0.5, places=3)
        self.assertAlmostEqual(m["f1"], 0.4, places=3)
        self.assertEqual((m["falseFlags"], m["missedInconsistencies"]), (2, 1))
        # rows predicted, columns actual
        self.assertEqual(m["confusionMatrix"][1][1], 1)
        self.assertEqual(m["confusionMatrix"][0][1], 1)
        self.assertEqual(m["confusionMatrix"][1][0], 1)

    def test_attribution_coverage(self):
        g = mini_gold()
        flags = [flag(g, 0, "potential_contradiction", "time"), flag(g, 1, "potential_contradiction", "object", complete=False)]
        r = score.score_case(g, {"flags": flags}, [])
        m, _ = score.aggregate([r], [g], "test", [])
        self.assertAlmostEqual(m["attributionCoverage"], 0.5, places=3)

    def test_duplicate_flags_use_strongest_label(self):
        g = mini_gold()
        flags = [flag(g, 0, "unrelated", "time"), flag(g, 0, "potential_contradiction", "time")]
        r = score.score_case(g, {"flags": flags}, [])
        self.assertEqual(r["tp"], 1)

    def test_aligns_without_matching_predicted_category(self):
        """Home/pharmacy style: same spans as a gold time pair, but predicted category is action."""
        g = mini_gold()
        flags = [flag(g, 0, "potential_contradiction", "action")]
        r = score.score_case(g, {"flags": flags}, [])
        self.assertEqual(r["tp"], 1)
        self.assertEqual(r["fp_unlabeled"], 0)
        missed_ids = [m["pairId"] for m in r["missed"]]
        self.assertNotIn("P0", missed_ids)
        self.assertIn("P1", missed_ids)  # second gold POS still uncovered

    def test_shared_spans_prefer_matching_category(self):
        """When two gold pairs share spans, category match picks the pair (P04 vs P12 style)."""
        g = mini_gold()
        g["claims"].append({
            "claimId": "T-S1-c0b", "statementId": "T-S1", "segmentId": "T-S1-seg-0",
            "category": "action", "text": g["statements"][0]["segments"][0]["text"], "normalized": "x",
        })
        g["claims"].append({
            "claimId": "T-S2-c0b", "statementId": "T-S2", "segmentId": "T-S2-seg-0",
            "category": "action", "text": g["statements"][1]["segments"][0]["text"], "normalized": "x",
        })
        g["pairs"].append({
            "pairId": "P0b", "claimA": "T-S1-c0b", "claimB": "T-S2-c0b",
            "label": "potential_contradiction", "note": "shared span twin",
        })
        flags = [flag(g, 0, "potential_contradiction", "action")]
        r = score.score_case(g, {"flags": flags}, [])
        self.assertEqual(r["tp"], 1)
        missed_ids = [m["pairId"] for m in r["missed"]]
        self.assertNotIn("P0b", missed_ids)  # action category wins
        self.assertIn("P0", missed_ids)  # time twin left uncovered by this flag

    def test_span_overlap_ratio_and_sentence_units(self):
        self.assertAlmostEqual(score.span_overlap_ratio(("time", 10, 20), ("time", 12, 18)), 1.0)
        self.assertAlmostEqual(score.span_overlap_ratio(("time", 0, 10), ("time", 8, 18)), 0.2)
        self.assertEqual(score.span_overlap_ratio(("sentence", 2, 3), ("sentence", 2, 3)), 1.0)
        self.assertEqual(score.span_overlap_ratio(("sentence", 2, 3), ("sentence", 4, 5)), 0.0)
        self.assertGreaterEqual(
            score.span_overlap_ratio(("time", 14.01, 20.93), ("time", 14.01, 20.93)),
            score.SPAN_OVERLAP_THRESHOLD,
        )

    def test_claim_recall_uses_span_overlap(self):
        g = mini_gold()
        # One predicted claim overlapping gold claim on T-S1-seg-0; wording can differ.
        pred_claims = [{
            "id": "p1", "statementId": "T-S1", "segmentId": "T-S1-seg-0",
            "category": "action", "text": "completely different wording",
            "normalized": "x", "startSec": 0,
        }]
        r = score.score_case(g, {"claims": pred_claims, "flags": []}, [])
        self.assertEqual(r["claims_found"], 1)  # one gold claim on that segment
        self.assertGreater(r["claim_recall"], 0.0)
        self.assertLess(r["claim_recall"], 1.0)

    def test_inclusive_recall_counts_needs_review(self):
        g = mini_gold()
        # Gold P0 is potential_contradiction; predict needs_review on that span.
        flags = [flag(g, 0, "needs_review", "time")]
        r = score.score_case(g, {"flags": flags}, [])
        self.assertEqual(r["tp"], 0)  # contradiction-only miss
        self.assertEqual(r["fn"], 2)  # two gold POS pairs; one covered as needs_review still FN primary
        # Wait: gold has 2 POS pairs (P0, P1). needs_review on P0 -> primary FN for both? 
        # P0 predicted needs_review -> FN for primary; P1 unpredicted -> FN. So fn=2.
        self.assertEqual(r["tp_inclusive"], 1)
        self.assertEqual(r["fn_inclusive"], 1)
        m, rep = score.aggregate([r], [g], "test", [])
        self.assertAlmostEqual(rep["recallContradictionOnly"]["recall"], 0.0, places=3)
        self.assertAlmostEqual(rep["recallIncludingNeedsReview"]["recall"], 0.5, places=3)


class GoldSetTests(unittest.TestCase):
    def test_real_gold_set_is_valid(self):
        cases = score.load_gold(os.path.join(os.path.dirname(HERE), "dataset"))
        errors, stats = score.validate_gold(cases)
        self.assertEqual(errors, [])
        self.assertGreaterEqual(stats["potential_contradiction"], 10)
        self.assertGreaterEqual(stats["consistent"], 5)
        self.assertGreaterEqual(stats["unrelated"], 5)


if __name__ == "__main__":
    unittest.main()
