"""Voice language guards for synthetic media manifests."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MEDIA = os.path.join(os.path.dirname(HERE), "media")
sys.path.insert(0, MEDIA)
import render_media  # noqa: E402


class VoiceLangTests(unittest.TestCase):
    def test_parse_sapi_lang_us_and_fr(self):
        us = render_media.parse_lang_from_sapi(
            r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech\Voices\Tokens\TTS_MS_EN-US_ZIRA_11.0",
            "Microsoft Zira Desktop - English (United States)",
        )
        fr = render_media.parse_lang_from_sapi(
            r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech\Voices\Tokens\TTS_MS_FR-FR_HORTENSE_11.0",
            "Microsoft Hortense Desktop - French",
        )
        self.assertEqual(us, "en-US")
        self.assertEqual(fr, "fr-FR")
        self.assertTrue(render_media.is_english_lang(us))
        self.assertFalse(render_media.is_english_lang(fr))

    def test_require_english_rejects_french(self):
        with self.assertRaises(RuntimeError):
            render_media.require_english(
                {"id": "fr", "name": "Hortense", "lang": "fr-FR"},
                "Interviewee",
            )

    def test_assert_manifest_rejects_non_english(self):
        bad = {
            "statements": [
                {
                    "statementId": "E01-S1",
                    "condition": "clean",
                    "kind": "video",
                    "voices": {
                        "Speaker 1": {"id": "a", "name": "David", "lang": "en-US"},
                        "Speaker 2": {"id": "b", "name": "Hortense", "lang": "fr-FR"},
                    },
                }
            ]
        }
        with self.assertRaises(AssertionError):
            render_media.assert_manifest_voices_english(bad)

    def test_manifest_out_voices_are_english_when_present(self):
        path = os.path.join(MEDIA, "out", "manifest.json")
        if not os.path.exists(path):
            self.skipTest("eval/media/out/manifest.json not rendered yet")
        with open(path, encoding="utf-8") as f:
            manifest = json.load(f)
        render_media.assert_manifest_voices_english(manifest)
        for row in manifest.get("statements") or []:
            if row.get("kind") != "video":
                continue
            for spk, meta in (row.get("voices") or {}).items():
                self.assertTrue(
                    str(meta.get("lang", "")).lower().startswith("en"),
                    f"{row.get('statementId')} {row.get('condition')} {spk} lang={meta.get('lang')}",
                )


if __name__ == "__main__":
    unittest.main()
