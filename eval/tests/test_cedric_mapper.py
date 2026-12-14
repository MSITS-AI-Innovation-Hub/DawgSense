"""Perfect outputs in Cedric's shape, mapped by cedric_mapper, must score 100 percent."""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import cedric_mapper  # noqa: E402
import run_cedric_local  # noqa: E402
import score  # noqa: E402

EM, EN = chr(0x2014), chr(0x2013)
BACK = {"potential_contradiction": "potentially_contradictory", "consistent": "consistent", "unrelated": "unrelated"}


def perfect_raw(case):
    turns = {t["turn_id"]: t for t in run_cedric_local.build_turns(case)}
    raw_claims = []
    for gc in case["claims"]:
        t = turns[gc["segmentId"]]
        raw_claims.append({"claim_id": gc["claimId"], "turn_id": gc["segmentId"], "statement_id": gc["statementId"],
                           "speaker": t["speaker"], "start_ms": t["start_ms"], "end_ms": t["end_ms"],
                           "subject": "s", "action": "a", "claim_type": gc["category"], "exact_quote": gc["text"]})
    by_id = {c["claim_id"]: c for c in raw_claims}
    cite = lambda c: {k: c.get(k) for k in ("claim_id", "statement_id", "speaker", "start_ms", "end_ms", "exact_quote")}
    raw_flags = [{"flag_id": p["pairId"], "label": BACK[p["label"]], "confidence": "high", "explanation": p["note"],
                  "claim_a": cite(by_id[p["claimB"]]), "claim_b": cite(by_id[p["claimA"]])}  # reversed on purpose
                 for p in case["pairs"]]
    return turns, raw_claims, raw_flags


class CedricMapperTests(unittest.TestCase):
    def test_perfect_cedric_outputs_score_100(self):
        gold = score.load_gold(os.path.join(os.path.dirname(HERE), "dataset"))
        with tempfile.TemporaryDirectory() as d:
            for case in gold:
                turns, rc, rf = perfect_raw(case)
                claims, flags = cedric_mapper.map_case(case["caseId"], rc, rf, turns)
                for fl in flags:
                    self.assertLess(fl["a"]["statementId"], fl["b"]["statementId"])
                    for side in (fl["a"], fl["b"]):
                        self.assertTrue(side["excerpt"] and side["speaker"] and side["highlightPhrases"])
                with open(os.path.join(d, f"{case['caseId']}.pred.json"), "w", encoding="utf-8") as f:
                    json.dump({"caseId": case["caseId"], "source": "model", "claims": claims, "flags": flags}, f)
            out = os.path.join(d, "res")
            self.assertEqual(score.main(["--pred", d, "--out", out]), 0)
            m = json.load(open(os.path.join(out, "metrics.json"), encoding="utf-8"))
        self.assertEqual(m["precision"], 1.0)
        self.assertEqual(m["recall"], 1.0)
        self.assertEqual(m["attributionCoverage"], 1.0)
        self.assertEqual(m["falseFlags"], 0)
        self.assertEqual(m["missedInconsistencies"], 0)

    def test_label_confidence_category_and_dashes(self):
        turns = {"t1": {"text": "I left at 9:30 " + EM + " maybe.", "start_ms": 1500, "end_ms": 4000, "display_speaker": "Eli"},
                 "t2": {"text": "He was there at 10:15.", "start_ms": 0, "end_ms": 2000, "display_speaker": "Priya"}}
        rc = [{"claim_id": "c1", "turn_id": "t1", "statement_id": "S2", "claim_type": "other", "subject": "I",
               "action": "left", "exact_quote": "I left at 9:30"},
              {"claim_id": "c2", "turn_id": "t2", "statement_id": "S1", "claim_type": "time", "subject": "He",
               "action": "was there", "exact_quote": "He was there at 10:15"}]
        cite = lambda c: {"claim_id": c["claim_id"], "statement_id": c["statement_id"], "exact_quote": c["exact_quote"]}
        rf = [{"flag_id": "f1", "label": "divergent", "confidence": "medium", "explanation": "A " + EN + " B",
               "claim_a": cite(rc[0]), "claim_b": cite(rc[1]), "order_disagreement": True}]
        claims, flags = cedric_mapper.map_case("case", rc, rf, turns, divergent_as="consistent")
        f = flags[0]
        self.assertEqual(f["label"], "consistent")
        self.assertEqual(f["rawLabel"], "divergent")
        self.assertEqual(f["confidence"], 0.7)
        self.assertEqual(f["category"], "action")
        self.assertEqual(f["rawTypes"], ["other", "time"])
        self.assertTrue(f["orderDisagreement"])
        self.assertEqual(f["a"]["statementId"], "S1")
        self.assertEqual(f["claimIds"], ["c2", "c1"])
        self.assertEqual(f["b"]["startSec"], 1.5)
        self.assertEqual(f["b"]["speaker"], "Eli")
        self.assertNotIn(EM, f["b"]["excerpt"])
        self.assertNotIn(EN, f["explanation"])
        self.assertEqual(claims[0]["category"], "action")
        self.assertEqual(claims[0]["startSec"], 1.5)
        with self.assertRaises(ValueError):
            cedric_mapper.map_flag({**rf[0], "label": "weird"}, "case", {c["claim_id"]: c for c in rc}, turns)

    def test_maps_needs_review_and_possible_contradiction(self):
        turns = {"t1": {"text": "I was home by 10 PM.", "start_ms": 0, "end_ms": 2000, "display_speaker": "Eli"},
                 "t2": {"text": "He was at the pharmacy.", "start_ms": 0, "end_ms": 2000, "display_speaker": "Priya"}}
        rc = [{"claim_id": "c1", "turn_id": "t1", "statement_id": "S1", "claim_type": "time", "subject": "Eli",
               "action": "home", "exact_quote": "I was home by 10 PM."},
              {"claim_id": "c2", "turn_id": "t2", "statement_id": "S2", "claim_type": "location", "subject": "Eli",
               "action": "pharmacy", "exact_quote": "He was at the pharmacy."}]
        cite = lambda c: {"claim_id": c["claim_id"], "statement_id": c["statement_id"], "exact_quote": c["exact_quote"]}
        rf = [
            {"flag_id": "f1", "label": "needs_review", "confidence": "low",
             "explanation": "Near times, different places.", "claim_a": cite(rc[0]), "claim_b": cite(rc[1])},
            {"flag_id": "f2", "label": "possible_contradiction", "confidence": "medium",
             "explanation": "Cannot be both places.", "claim_a": cite(rc[0]), "claim_b": cite(rc[1])},
        ]
        _, flags = cedric_mapper.map_case("case", rc, rf, turns)
        # Overlapping spans across labels: keep only the possible contradiction.
        self.assertEqual(len(flags), 1)
        f = flags[0]
        self.assertEqual(f["label"], "potential_contradiction")
        self.assertTrue(f["a"]["excerpt"] and f["b"]["excerpt"])
        self.assertTrue(f["a"]["speaker"] and f["b"]["speaker"])
        self.assertTrue(f["supportingQuotes"]["a"] and f["supportingQuotes"]["b"])

    def test_cross_label_merge_keeps_contradiction_and_supporting_quotes(self):
        base_a = {
            "statementId": "E01-S1",
            "segmentId": "E01-S1-seg-3",
            "startSec": 14.01,
            "endSec": 20.93,
            "speaker": "Eli",
            "excerpt": "I was home by 10:00 PM.",
            "highlightPhrases": ["home by 10:00 PM"],
        }
        base_b = {
            "statementId": "E01-S2",
            "segmentId": "E01-S2-seg-1",
            "startSec": 3.59,
            "endSec": 12.44,
            "speaker": "Priya",
            "excerpt": "I saw Eli near the pharmacy side door.",
            "highlightPhrases": ["pharmacy side door"],
        }
        contradiction = {
            "id": "f-con",
            "label": "potential_contradiction",
            "confidence": 0.7,
            "topic": "home",
            "category": "action",
            "explanation": "Cannot be both places.",
            "a": dict(base_a),
            "b": dict(base_b),
            "reviewStatus": "open",
        }
        review = {
            "id": "f-nr",
            "label": "needs_review",
            "confidence": 0.4,
            "topic": "home",
            "category": "time",
            "explanation": "Near times, unclear vantage.",
            "a": {
                **base_a,
                "excerpt": "No, I did not stop anywhere. I was home by 10:00 PM.",
                "startSec": 14.5,
                "endSec": 20.5,
            },
            "b": {
                **base_b,
                "excerpt": "closing the bakery next to the pharmacy at about 10:15 PM",
                "startSec": 4.0,
                "endSec": 12.0,
            },
            "reviewStatus": "open",
        }
        out = cedric_mapper.merge_cross_label_flags([review, contradiction])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["label"], "potential_contradiction")
        self.assertEqual(out[0]["id"], "f-con")
        self.assertIn(base_a["excerpt"], out[0]["supportingQuotes"]["a"])
        self.assertIn(review["a"]["excerpt"], out[0]["supportingQuotes"]["a"])
        self.assertIn(review["b"]["excerpt"], out[0]["supportingQuotes"]["b"])

    def test_merge_duplicate_flags_keeps_supporting_quotes(self):
        """Same statement pair + overlapping spans + same label collapses to one flag."""
        base_a = {
            "statementId": "E01-S1",
            "segmentId": "E01-S1-seg-3",
            "startSec": 14.01,
            "endSec": 20.93,
            "speaker": "Eli",
            "excerpt": "I was home by 10:00 PM and I watched television until midnight.",
            "highlightPhrases": ["home by 10:00 PM"],
        }
        base_b = {
            "statementId": "E01-S2",
            "segmentId": "E01-S2-seg-1",
            "startSec": 3.59,
            "endSec": 12.44,
            "speaker": "Priya",
            "excerpt": "I saw Eli Navarro near the pharmacy side door.",
            "highlightPhrases": ["pharmacy side door"],
        }
        f1 = {
            "id": "f1",
            "caseId": "eval-01",
            "label": "potential_contradiction",
            "confidence": 0.4,
            "topic": "home",
            "category": "action",
            "explanation": "first",
            "a": dict(base_a),
            "b": dict(base_b),
            "reviewStatus": "open",
        }
        f2 = {
            "id": "f2",
            "caseId": "eval-01",
            "label": "potential_contradiction",
            "confidence": 0.9,
            "topic": "home",
            "category": "action",
            "explanation": "second",
            "a": {
                **base_a,
                "excerpt": "No, I did not stop anywhere. I was home by 10:00 PM and I watched television until midnight.",
                "startSec": 14.5,
                "endSec": 20.5,
            },
            "b": {
                **base_b,
                "excerpt": "closing the bakery next to the pharmacy at about 10:15 PM when I saw Eli Navarro",
                "startSec": 4.0,
                "endSec": 12.0,
            },
            "reviewStatus": "open",
        }
        # Different label must not merge.
        f3 = {
            **f1,
            "id": "f3",
            "label": "unrelated",
            "confidence": 0.7,
        }
        out = cedric_mapper.merge_duplicate_flags([f1, f2, f3])
        self.assertEqual(len(out), 2)
        pos = next(f for f in out if f["label"] == "potential_contradiction")
        self.assertEqual(pos["id"], "f2")
        self.assertEqual(pos["confidence"], 0.9)
        self.assertEqual(len(pos["supportingQuotes"]["a"]), 2)
        self.assertEqual(len(pos["supportingQuotes"]["b"]), 2)
        self.assertIn(base_a["excerpt"], pos["supportingQuotes"]["a"])
        self.assertIn(f2["a"]["excerpt"], pos["supportingQuotes"]["a"])

    def test_written_statement_location_label(self):
        turns = {
            "c1-S003-seg-0": {
                "text": "On Tuesday evening I sat on my porch on Mill Road.",
                "start_ms": 0,
                "end_ms": 0,
                "display_speaker": "Gus Delaney",
            },
            "c1-S001-seg-3": {
                "text": "I was home by 10:00 PM.",
                "start_ms": 14010,
                "end_ms": 20930,
                "display_speaker": "Eli Navarro",
            },
        }
        rc = [
            {"claim_id": "w1", "turn_id": "c1-S003-seg-0", "statement_id": "c1-S003", "claim_type": "location",
             "subject": "I", "action": "sat", "exact_quote": "I sat on my porch on Mill Road"},
            {"claim_id": "v1", "turn_id": "c1-S001-seg-3", "statement_id": "c1-S001", "claim_type": "time",
             "subject": "I", "action": "was home", "exact_quote": "I was home by 10:00 PM"},
        ]
        cite = lambda c: {"claim_id": c["claim_id"], "statement_id": c["statement_id"], "exact_quote": c["exact_quote"]}
        rf = [{"flag_id": "f1", "label": "consistent", "confidence": "low", "explanation": "Different speakers.",
               "claim_a": cite(rc[0]), "claim_b": cite(rc[1])}]
        _, flags = cedric_mapper.map_case("c1", rc, rf, turns)
        written = flags[0]["b"] if flags[0]["b"]["statementId"] == "c1-S003" else flags[0]["a"]
        video = flags[0]["a"] if flags[0]["a"]["statementId"] == "c1-S001" else flags[0]["b"]
        self.assertEqual(written["locationLabel"], "Written statement, sentence 1")
        self.assertEqual(written["startSec"], 0.0)
        self.assertEqual(written["endSec"], 0.0)
        self.assertNotIn("locationLabel", video)
        self.assertEqual(video["startSec"], 14.01)
