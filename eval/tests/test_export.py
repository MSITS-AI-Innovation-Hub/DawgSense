"""End to end test: fake backend (proposed contract) -> export_predictions -> score."""
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import export_predictions  # noqa: E402
import score  # noqa: E402

GOLD = score.load_gold(os.path.join(os.path.dirname(HERE), "dataset"))


def build_routes(key_expected):
    cases, routes = [], {}
    for n, g in enumerate(GOLD):
        lc = f"live-case-{n}"
        cases.append({"id": lc, "caseNumber": g["caseId"], "title": g["title"]})
        stm_list, live_of = [], {}
        for m, st in enumerate(g["statements"]):
            ls = f"live-stm-{n}-{m}"
            live_of[st["statementId"]] = ls
            ext = "mp4" if st["kind"] == "video" else "txt"
            stm_list.append({"id": ls, "fileName": f"{st['statementId']}.{ext}"})
            routes[f"/statements/{ls}/transcript"] = [
                {"id": f"t{i}", "statementId": ls, "startSec": sg["startSec"], "endSec": sg["endSec"],
                 "speaker": sg["speaker"], "text": sg["text"], "confidence": 0.95}
                for i, sg in enumerate(st["segments"])]
        routes[f"/cases/{lc}/statements"] = stm_list
        seg = {sg["segmentId"]: (st["statementId"], sg) for st in g["statements"] for sg in st["segments"]}
        cl = {c["claimId"]: c for c in g["claims"]}
        routes[f"/cases/{lc}/claims"] = {"claims": [
            {"id": c["claimId"], "statementId": live_of[c["statementId"]], "segmentId": c["segmentId"],
             "category": c["category"], "text": c["text"], "normalized": c["normalized"], "startSec": 0}
            for c in g["claims"]]}
        flags = []
        for p in g["pairs"]:
            def side(claim):
                sid, sg = seg[claim["segmentId"]]
                return {"statementId": live_of[sid], "segmentId": sg["segmentId"], "startSec": sg["startSec"],
                        "endSec": sg["endSec"], "speaker": sg["speaker"], "excerpt": sg["text"]}
            a, b = cl[p["claimA"]], cl[p["claimB"]]
            flags.append({"id": p["pairId"], "caseId": lc, "label": p["label"], "confidence": 0.9, "topic": "t",
                          "category": a["category"], "explanation": "e", "a": side(a), "b": side(b), "reviewStatus": "open"})
        routes[f"/cases/{lc}/flags"] = flags
    routes["/cases"] = cases

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Authorization") != f"Bearer {key_expected}":
                self.send_response(401)
                self.end_headers()
                return
            body = routes.get(self.path)
            if body is None:
                self.send_response(404)
                self.end_headers()
                return
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass
    return H


class ExportTests(unittest.TestCase):
    def test_export_then_score_is_perfect(self):
        srv = HTTPServer(("127.0.0.1", 0), build_routes("k"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                code = export_predictions.main(["--base", f"http://127.0.0.1:{srv.server_port}", "--key", "k", "--out", tmp])
                self.assertEqual(code, 0)
                out = os.path.join(tmp, "res")
                self.assertEqual(score.main(["--pred", tmp, "--out", out]), 0)
                m = json.load(open(os.path.join(out, "metrics.json")))
                self.assertEqual((m["precision"], m["recall"], m["f1"]), (1.0, 1.0, 1.0))
                self.assertEqual(m["attributionCoverage"], 1.0)
                self.assertEqual(m["transcriptionAccuracy"], 1.0)
                self.assertEqual((m["falseFlags"], m["missedInconsistencies"]), (0, 0))
                rep = json.load(open(os.path.join(out, "report.json")))
                self.assertEqual(rep["source"], "model")
        finally:
            srv.shutdown()

    def test_wrong_key_fails(self):
        srv = HTTPServer(("127.0.0.1", 0), build_routes("k"))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(SystemExit):
                    export_predictions.main(["--base", f"http://127.0.0.1:{srv.server_port}", "--key", "bad", "--out", tmp])
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
