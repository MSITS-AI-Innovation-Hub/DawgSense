#!/usr/bin/env python3
"""Render the synthetic evaluation cases to audio and video (no real people).

For each VIDEO statement in eval/dataset it:
  1. synthesizes every segment with text to speech (investigator voice, subject voice),
  2. joins the segments with short silences and records the EXACT start and end times,
  3. applies the statement's audio condition (clean, accented, noisy, low_bitrate),
  4. writes <id>.wav and an <id>.mp4 (still image plus audio) that the UI can upload.
For each WRITTEN statement it writes <id>.txt (one paragraph per segment).
It also writes timings.json (measured reference times) and manifest.json (files, SHA-256).

Engines (--engine):
  edge   Microsoft Edge online voices (pip install edge-tts, needs internet). Best quality.
  sapi   Windows built in voices (pip install pyttsx3). Works offline.
  flite  ffmpeg flite filter (robotic voice, needs an ffmpeg build with libflite). Smoke tests only.
  polly  Amazon Polly neural (boto3). Synthesis uses region us-east-1; keep Transcribe and
         other AWS work in us-east-2. Synthetic script text only.

Voice rules:
  Interviewee voices must be English (en-*). Fail loudly otherwise.
  clean / noisy / low_bitrate use US English voices. noisy and low_bitrate are derived
  from the clean audio (same voices), not a different voice.
  accented requires a non-US English voice (en-GB, en-AU, en-IN, en-ZA, en-IE, ...).
  If none is available, accented is skipped and reported as unavailable.
  Interviewer and interviewee voices must differ; both must be English.
  Polly (and pools when available) rotate interviewee voices across statements.

Requires ffmpeg on PATH. Python 3.9+.

Honest limits: "accented" here means a different regional TTS voice, not real accent
diversity. "noisy" is synthetic noise at about 10 dB SNR. Results on this audio say
little about real interrogation recordings.

Examples:
  python eval/media/render_media.py --out eval/media/out --engine edge
  python eval/media/render_media.py --out eval/media/out --engine sapi --cases eval-01
  python eval/media/render_media.py --out eval/media/out --engine sapi --all-conditions
"""
import argparse
import array
import asyncio
import hashlib
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
DATASET = os.path.join(os.path.dirname(HERE), "dataset")
RATE = 16000
LEAD_SEC, GAP_SEC, TAIL_SEC = 0.5, 0.4, 0.5
CONDITIONS = ["clean", "accented", "noisy", "low_bitrate"]

EDGE_INVESTIGATOR = {"id": "en-US-GuyNeural", "name": "en-US-GuyNeural", "lang": "en-US", "gender": "Male"}
EDGE_SUBJECT_US = [
    {"id": "en-US-JennyNeural", "name": "en-US-JennyNeural", "lang": "en-US", "gender": "Female"},
    {"id": "en-US-DavisNeural", "name": "en-US-DavisNeural", "lang": "en-US", "gender": "Male"},
    {"id": "en-US-AriaNeural", "name": "en-US-AriaNeural", "lang": "en-US", "gender": "Female"},
    {"id": "en-US-TonyNeural", "name": "en-US-TonyNeural", "lang": "en-US", "gender": "Male"},
]
EDGE_ACCENTED = [
    {"id": "en-IN-NeerjaNeural", "name": "en-IN-NeerjaNeural", "lang": "en-IN", "gender": "Female"},
    {"id": "en-IE-ConnorNeural", "name": "en-IE-ConnorNeural", "lang": "en-IE", "gender": "Male"},
    {"id": "en-GB-RyanNeural", "name": "en-GB-RyanNeural", "lang": "en-GB", "gender": "Male"},
    {"id": "en-AU-WilliamNeural", "name": "en-AU-WilliamNeural", "lang": "en-AU", "gender": "Male"},
]
FLITE_INVESTIGATOR = {"id": "rms", "name": "flite rms", "lang": "en-US", "gender": "Male"}
FLITE_SUBJECT_US = [
    {"id": "slt", "name": "flite slt", "lang": "en-US", "gender": "Female"},
    {"id": "kal", "name": "flite kal", "lang": "en-US", "gender": "Male"},
]
# Scottish English flite voice used only when a non-US English accent is requested.
FLITE_ACCENTED = [
    {"id": "awb", "name": "flite awb", "lang": "en-GB", "gender": "Male"},
]

# Polly neural synthesis region (us-east-2 has no neural voices).
POLLY_REGION = "us-east-1"
POLLY_ACCENT_ORDER = ("en-GB", "en-IN", "en-AU", "en-ZA", "en-IE", "en-NZ", "en-SG", "en-CA")

KNOWN_GENDER = {
    "david": "Male",
    "zira": "Female",
    "hazel": "Female",
    "george": "Male",
    "catherine": "Female",
    "heera": "Female",
    "hortense": "Female",
    "mark": "Male",
    "susan": "Female",
}


def need_ffmpeg():
    exe = shutil.which("ffmpeg")
    if not exe:
        sys.exit("ffmpeg was not found on PATH. Install it (https://ffmpeg.org) and try again.")
    return exe


def run(cmd, cwd=None):
    p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError("command failed: " + " ".join(cmd) + "\n" + p.stderr.decode("utf-8", "replace")[-800:])


def to_wav(ffmpeg, src, dst, cwd):
    run([ffmpeg, "-y", "-loglevel", "error", "-i", src, "-ar", str(RATE), "-ac", "1", "-sample_fmt", "s16", dst], cwd)


def is_english_lang(lang: str | None) -> bool:
    return bool(lang) and lang.lower().startswith("en")


def require_english(voice: dict, role: str) -> None:
    lang = voice.get("lang") or ""
    if not is_english_lang(lang):
        raise RuntimeError(
            f"{role} voice is not English (en-*). "
            f"name={voice.get('name')!r} id={voice.get('id')!r} lang={lang!r}. "
            "Refusing to render non-English interviewee or interviewer audio."
        )


def parse_lang_from_sapi(voice_id: str, name: str) -> str | None:
    """Derive BCP-47-ish language from a Windows SAPI voice id or display name."""
    blob = f"{voice_id} {name}"
    m = re.search(r"(?i)(?:TTS_MS_|\\|[\s_-])([a-z]{2})-([a-z]{2})(?:_|[\s-]|$)", blob)
    if m:
        return f"{m.group(1).lower()}-{m.group(2).upper()}"
    # Fallbacks from common display strings.
    lowered = name.lower()
    if "united states" in lowered or "english (united states)" in lowered:
        return "en-US"
    if "united kingdom" in lowered or "english (united kingdom)" in lowered or "great britain" in lowered:
        return "en-GB"
    if "australia" in lowered:
        return "en-AU"
    if "india" in lowered:
        return "en-IN"
    if "ireland" in lowered:
        return "en-IE"
    if "canada" in lowered and "english" in lowered:
        return "en-CA"
    if re.search(r"(?i)\bfrench\b", name) or re.search(r"(?i)TTS_MS_FR-", voice_id):
        return "fr-FR"
    if re.search(r"(?i)\bgerman\b", name) or re.search(r"(?i)TTS_MS_DE-", voice_id):
        return "de-DE"
    if re.search(r"(?i)\bspanish\b", name) or re.search(r"(?i)TTS_MS_ES-", voice_id):
        return "es-ES"
    return None


def guess_gender(name: str) -> str:
    lowered = name.lower()
    for key, gender in KNOWN_GENDER.items():
        if key in lowered:
            return gender
    if "female" in lowered or "woman" in lowered:
        return "Female"
    if "male" in lowered or "man" in lowered:
        return "Male"
    return "Unknown"


def list_sapi_voices():
    """Return installed SAPI voices as dicts with id, name, lang, gender. Prints a table."""
    import pyttsx3

    engine = pyttsx3.init()
    rows = []
    for v in engine.getProperty("voices"):
        lang = parse_lang_from_sapi(v.id, v.name or "")
        gender = getattr(v, "gender", None) or guess_gender(v.name or "")
        rows.append({"id": v.id, "name": v.name, "lang": lang, "gender": gender})
    print("Installed Windows SAPI voices:")
    print(f"{'name':<55} {'lang':<8} {'gender':<8}")
    print("-" * 75)
    for r in rows:
        print(f"{(r['name'] or ''):<55} {(r['lang'] or '?'):<8} {(r['gender'] or '?'):<8}")
    return rows


def pick_by_name_contains(voices, *needles):
    """Pick a voice whose name or id contains any needle (case insensitive). Never by list index."""
    for needle in needles:
        n = needle.lower()
        for v in voices:
            blob = f"{v.get('name', '')} {v.get('id', '')}".lower()
            if n in blob:
                return v
    return None


def list_polly_neural_english_voices():
    """List Polly neural English voices from us-east-1 (neural is empty in us-east-2)."""
    import boto3

    client = boto3.client("polly", region_name=POLLY_REGION)
    rows = []
    token = None
    while True:
        kw = {"Engine": "neural"}
        if token:
            kw["NextToken"] = token
        resp = client.describe_voices(**kw)
        for v in resp.get("Voices") or []:
            lang = v.get("LanguageCode") or ""
            if not is_english_lang(lang):
                continue
            rows.append(
                {
                    "id": v["Id"],
                    "name": v.get("Name") or v["Id"],
                    "lang": lang,
                    "gender": v.get("Gender") or "Unknown",
                }
            )
        token = resp.get("NextToken")
        if not token:
            break
    print(f"Polly neural English voices ({POLLY_REGION}):")
    print(f"{'id':<16} {'lang':<8} {'gender':<8}")
    print("-" * 36)
    for r in sorted(rows, key=lambda x: (x["lang"], x["id"])):
        print(f"{r['id']:<16} {r['lang']:<8} {r['gender']:<8}")
    return rows


def _plan_from_pools(interviewer, us_pool, accented_pool):
    require_english(interviewer, "Interviewer")
    if not us_pool:
        sys.exit("No US English (en-US) voices available for the interviewee.")
    for v in us_pool:
        require_english(v, "Interviewee (clean)")
    for v in accented_pool:
        require_english(v, "Interviewee (accented)")
        if (v.get("lang") or "").upper() == "EN-US":
            raise RuntimeError("Internal error: refused to label a US English voice as accented.")
    return {
        "interviewer": interviewer,
        "interviewee_us_pool": us_pool,
        "interviewee_accented_pool": accented_pool,
        "interviewee_us": us_pool[0],
        "interviewee_accented": accented_pool[0] if accented_pool else None,
        "accented_available": bool(accented_pool),
    }


def select_voice_plan(engine_name: str) -> dict:
    """Choose interviewer plus US / accented interviewee pools. All English."""
    if engine_name == "polly":
        voices = list_polly_neural_english_voices()
        us = [v for v in voices if (v.get("lang") or "").upper() == "EN-US"]
        non_us = [v for v in voices if (v.get("lang") or "").upper() != "EN-US"]
        if len(us) < 2:
            sys.exit("Polly needs at least two distinct en-US neural voices (interviewer + interviewee).")
        # Prefer named US voices by id, never by raw list position of all Voices.
        interviewer = next((v for v in us if v["id"] == "Matthew"), None) or next(
            (v for v in us if v["id"] == "Stephen"), None
        ) or sorted(us, key=lambda v: v["id"].lower())[0]
        us_pool = [v for v in sorted(us, key=lambda v: v["id"].lower()) if v["id"] != interviewer["id"]]
        # Prefer en-GB / en-IN / en-AU / en-ZA / en-IE, then other non-US English.
        def accent_key(v):
            lang = v.get("lang") or ""
            try:
                rank = POLLY_ACCENT_ORDER.index(lang)
            except ValueError:
                rank = len(POLLY_ACCENT_ORDER)
            return (rank, v["id"].lower())

        # One voice per preferred language first so statements get different accents.
        by_lang = {}
        for v in sorted(non_us, key=accent_key):
            by_lang.setdefault(v["lang"], []).append(v)
        accented_pool = []
        for lang in POLLY_ACCENT_ORDER:
            if lang in by_lang:
                accented_pool.append(by_lang[lang][0])
        for lang, vs in sorted(by_lang.items()):
            for v in vs:
                if all(c["id"] != v["id"] for c in accented_pool):
                    accented_pool.append(v)
        return _plan_from_pools(interviewer, us_pool, accented_pool)

    if engine_name == "edge":
        interviewer = EDGE_INVESTIGATOR
        us_pool = [v for v in EDGE_SUBJECT_US if v["id"] != interviewer["id"]]
        return _plan_from_pools(interviewer, us_pool, list(EDGE_ACCENTED))

    if engine_name == "flite":
        return _plan_from_pools(FLITE_INVESTIGATOR, list(FLITE_SUBJECT_US), list(FLITE_ACCENTED))

    # sapi: select by name/language tags, never by position in the installed list.
    installed = list_sapi_voices()
    english = [v for v in installed if is_english_lang(v.get("lang"))]
    us = [v for v in english if (v.get("lang") or "").upper() == "EN-US"]
    non_us = [v for v in english if (v.get("lang") or "").upper() != "EN-US"]

    interviewer = pick_by_name_contains(us, "David") or pick_by_name_contains(us, "Zira")
    if interviewer is None and us:
        interviewer = sorted(us, key=lambda v: (v.get("name") or "").lower())[0]
    if interviewer is None:
        sys.exit("No US English (en-US) SAPI voice found for the interviewer (need Zira or David).")

    us_pool = []
    for candidate_name in ("Zira", "David"):
        cand = pick_by_name_contains(us, candidate_name)
        if cand and cand["id"] != interviewer["id"] and all(c["id"] != cand["id"] for c in us_pool):
            us_pool.append(cand)
    for v in sorted(us, key=lambda x: (x.get("name") or "").lower()):
        if v["id"] != interviewer["id"] and all(c["id"] != v["id"] for c in us_pool):
            us_pool.append(v)
    if not us_pool:
        sys.exit("Need two distinct US English SAPI voices for interviewer and interviewee.")

    accented_pool = []
    if non_us:
        preferred = pick_by_name_contains(non_us, "Hazel", "George", "Catherine", "Heera")
        if preferred:
            accented_pool.append(preferred)
        for v in sorted(non_us, key=lambda x: (x.get("lang") or "", x.get("name") or "").lower()):
            if all(c["id"] != v["id"] for c in accented_pool):
                accented_pool.append(v)

    return _plan_from_pools(interviewer, us_pool, accented_pool)


def voices_for_condition(plan: dict, condition: str, statement_index: int = 0) -> dict:
    """Map Speaker 1 / Speaker 2 to voice metadata for a condition (rotate interviewee by statement)."""
    interviewer = plan["interviewer"]
    if condition == "accented":
        pool = plan.get("interviewee_accented_pool") or []
        if not plan["accented_available"] or not pool:
            raise RuntimeError("accented condition requested but no non-US English voice is available.")
        subject = pool[statement_index % len(pool)]
    else:
        pool = plan.get("interviewee_us_pool") or [plan["interviewee_us"]]
        subject = pool[statement_index % len(pool)]
    require_english(interviewer, "Interviewer")
    require_english(subject, "Interviewee")
    if interviewer["id"] == subject["id"]:
        raise RuntimeError("Interviewer and interviewee voices must differ.")
    return {"Speaker 1": interviewer, "Speaker 2": subject}


def voice_manifest_entry(voice_for: dict) -> dict:
    return {
        spk: {"id": v["id"], "name": v.get("name"), "lang": v.get("lang"), "gender": v.get("gender")}
        for spk, v in voice_for.items()
    }


def assert_manifest_voices_english(manifest: dict) -> None:
    """Raise if any video statement voice is missing or not en-*."""
    for row in manifest.get("statements") or []:
        if row.get("kind") != "video":
            continue
        voices = row.get("voices") or {}
        if not voices:
            raise AssertionError(f"{row.get('statementId')} {row.get('condition')}: missing voices in manifest")
        for spk, meta in voices.items():
            if isinstance(meta, str):
                raise AssertionError(
                    f"{row.get('statementId')} {row.get('condition')} {spk}: voice must be an object with lang, got string"
                )
            lang = (meta or {}).get("lang")
            if not is_english_lang(lang):
                raise AssertionError(
                    f"{row.get('statementId')} {row.get('condition')} {spk}: "
                    f"voice lang must be en-*, got {lang!r} (name={meta.get('name')!r})"
                )


# ------------------------------------------------------------------- engines
class Engine:
    def __init__(self, name, ffmpeg, tmp):
        self.name, self.ffmpeg, self.tmp = name, ffmpeg, tmp
        self._sapi = None
        self._polly = None

    def _ensure_sapi(self):
        if self._sapi is None:
            import pyttsx3
            self._sapi = pyttsx3.init()
        return self._sapi

    def _ensure_polly(self):
        if self._polly is None:
            import boto3
            self._polly = boto3.client("polly", region_name=POLLY_REGION)
        return self._polly

    def synth(self, text, voice_id, out_wav):
        """Write a 16 kHz mono 16 bit wav for text. Returns nothing."""
        base = os.path.join(self.tmp, "seg_raw")
        if self.name == "edge":
            import edge_tts
            mp3 = base + ".mp3"
            asyncio.run(edge_tts.Communicate(text, voice_id).save(mp3))
            to_wav(self.ffmpeg, mp3, out_wav, self.tmp)
        elif self.name == "flite":
            with open(os.path.join(self.tmp, "seg.txt"), "w", encoding="utf-8") as f:
                f.write(text)
            run([self.ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                 f"flite=textfile=seg.txt:voice={voice_id}", "-ar", str(RATE), "-ac", "1", "-sample_fmt", "s16", out_wav],
                self.tmp)
        elif self.name == "polly":
            # Neural PCM 16 kHz from us-east-1; wrap raw PCM into a WAV container.
            client = self._ensure_polly()
            resp = client.synthesize_speech(
                Text=text,
                OutputFormat="pcm",
                SampleRate=str(RATE),
                VoiceId=voice_id,
                Engine="neural",
            )
            pcm = resp["AudioStream"].read()
            samples = array.array("h")
            samples.frombytes(pcm)
            write_wav(out_wav, samples)
        else:
            raw = base + ".wav"
            sapi = self._ensure_sapi()
            sapi.setProperty("voice", voice_id)
            sapi.save_to_file(text, raw)
            sapi.runAndWait()
            to_wav(self.ffmpeg, raw, out_wav, self.tmp)


# ------------------------------------------------------------------ audio utils
def read_wav(path):
    with wave.open(path, "rb") as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2 and w.getframerate() == RATE, path
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
        return a


def write_wav(path, samples):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(samples.tobytes())


def silence(sec):
    return array.array("h", [0]) * int(sec * RATE)


def add_noise(samples, snr_db, seed):
    rms = math.sqrt(sum(s * s for s in samples) / max(1, len(samples))) or 1.0
    target = rms / (10 ** (snr_db / 20))
    rng = random.Random(seed)
    noise, prev = [], 0.0
    for _ in range(len(samples)):
        prev = 0.7 * prev + rng.gauss(0, 1)   # slightly low passed noise
        noise.append(prev)
    n_rms = math.sqrt(sum(x * x for x in noise) / len(noise)) or 1.0
    gain = target / n_rms
    out = array.array("h")
    for s, n in zip(samples, noise):
        out.append(max(-32768, min(32767, int(s + n * gain))))
    return out


def low_bitrate(ffmpeg, src, dst, tmp):
    coded = os.path.join(tmp, "lowbr.m4a")
    run([ffmpeg, "-y", "-loglevel", "error", "-i", src, "-ar", "8000", "-ac", "1", "-c:a", "aac", "-b:a", "12k", coded], tmp)
    to_wav(ffmpeg, coded, dst, tmp)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_mp4(ffmpeg, wav_path, mp4_path, duration_sec, abr, tmp):
    run([ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"color=c=0x1f2937:s=1280x720:r=5:d={duration_sec:.2f}",
         "-i", wav_path, "-c:v", "libx264", "-tune", "stillimage", "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-b:a", abr, "-shortest", mp4_path], tmp)


# ------------------------------------------------------------------ rendering
def synth_timeline(engine, st, voice_for, tmp):
    timeline = silence(LEAD_SEC)
    timings = []
    for i, sg in enumerate(st["segments"]):
        seg_wav = os.path.join(tmp, f"s{i}.wav")
        voice = voice_for.get(sg["speaker"]) or voice_for["Speaker 2"]
        require_english(voice, f"Segment speaker {sg['speaker']}")
        engine.synth(sg["text"], voice["id"], seg_wav)
        samples = read_wav(seg_wav)
        start = len(timeline) / RATE
        timeline.extend(samples)
        timings.append({"segmentId": sg["segmentId"], "speaker": sg["speaker"],
                        "startSec": round(start, 3), "endSec": round(len(timeline) / RATE, 3)})
        timeline.extend(silence(GAP_SEC))
    timeline.extend(silence(TAIL_SEC))
    return timeline, timings


def finalize_audio(ffmpeg, timeline, condition, out_dir, stem, seed, tmp, clean_wav_path=None):
    """Write wav (and return path). noisy/low_bitrate derive from clean wav when provided."""
    final = os.path.abspath(os.path.join(out_dir, f"{stem}.wav"))
    if condition == "noisy":
        if clean_wav_path:
            samples = read_wav(clean_wav_path)
        else:
            samples = timeline
        write_wav(final, add_noise(samples, 10.0, seed))
    elif condition == "low_bitrate":
        src = clean_wav_path
        if not src:
            speech = os.path.join(tmp, "speech.wav")
            write_wav(speech, timeline)
            src = speech
        low_bitrate(ffmpeg, src, final, tmp)
    else:
        write_wav(final, timeline)
    return final


def render_statement(engine, st, condition, out_dir, stem, seed, tmp, voice_for):
    """Synthesize with voice_for and write wav/mp4. For noisy/low_bitrate without a clean parent, effects apply to this synth."""
    ffmpeg = engine.ffmpeg
    timeline, timings = synth_timeline(engine, st, voice_for, tmp)
    final = finalize_audio(ffmpeg, timeline, condition, out_dir, stem, seed, tmp, clean_wav_path=None)
    mp4 = os.path.abspath(os.path.join(out_dir, f"{stem}.mp4"))
    abr = "24k" if condition == "low_bitrate" else "128k"
    write_mp4(ffmpeg, final, mp4, len(timeline) / RATE, abr, tmp)
    return timings, voice_for, [final, mp4], final


def render_derived(ffmpeg, condition, out_dir, stem, timings, voice_for, clean_wav_path, seed, tmp):
    """Build noisy or low_bitrate from an existing clean wav (same voices as clean)."""
    final = finalize_audio(ffmpeg, None, condition, out_dir, stem, seed, tmp, clean_wav_path=clean_wav_path)
    mp4 = os.path.abspath(os.path.join(out_dir, f"{stem}.mp4"))
    abr = "24k" if condition == "low_bitrate" else "128k"
    dur = len(read_wav(clean_wav_path)) / RATE
    write_mp4(ffmpeg, final, mp4, dur, abr, tmp)
    return timings, voice_for, [final, mp4]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--engine", choices=["edge", "sapi", "flite", "polly"], default="edge")
    ap.add_argument("--gold", default=DATASET)
    ap.add_argument("--cases", nargs="*", help="case ids, for example eval-01 (default all)")
    ap.add_argument("--all-conditions", action="store_true",
                    help="render every video statement in all four conditions (files named <id>.<condition>)")
    args = ap.parse_args(argv)
    ffmpeg = need_ffmpeg()
    os.makedirs(args.out, exist_ok=True)
    cases = []
    for name in sorted(os.listdir(args.gold)):
        if name.startswith("eval-") and name.endswith(".json"):
            with open(os.path.join(args.gold, name), encoding="utf-8") as f:
                c = json.load(f)
            if not args.cases or c["caseId"] in args.cases:
                cases.append(c)
    if not cases:
        sys.exit("No matching cases.")

    plan = select_voice_plan(args.engine)
    if not plan["accented_available"]:
        print(
            "accented condition UNAVAILABLE: no non-US English (en-GB/en-AU/en-IN/...) voice is available. "
            "Skipping accented renders. US English voices will not be labeled as accented."
        )
    else:
        langs = sorted({v.get("lang") for v in plan.get("interviewee_accented_pool") or []})
        print(f"accented interviewee pool languages: {', '.join(langs)}")
    print(
        f"clean interviewee pool size: {len(plan.get('interviewee_us_pool') or [])} "
        f"(first {plan['interviewee_us'].get('name')} / {plan['interviewee_us'].get('lang')})"
    )
    print(f"interviewer voice: {plan['interviewer'].get('name')} ({plan['interviewer'].get('lang')})")
    if args.engine == "polly":
        print(f"Polly synthesis region: {POLLY_REGION}")

    manifest = {
        "synthetic": True,
        "engine": args.engine,
        "pollyRegion": POLLY_REGION if args.engine == "polly" else None,
        "note": "Synthetic speech. Not real people.",
        "accentedAvailable": plan["accented_available"],
        "voicePlan": {
            "interviewer": plan["interviewer"],
            "interviewee_us": plan["interviewee_us"],
            "interviewee_accented": plan["interviewee_accented"],
            "interviewee_us_pool": plan.get("interviewee_us_pool"),
            "interviewee_accented_pool": plan.get("interviewee_accented_pool"),
        },
        "statements": [],
    }
    all_timings = {}
    video_index = 0
    with tempfile.TemporaryDirectory() as tmp:
        engine = Engine(args.engine, ffmpeg, tmp)
        for case in cases:
            for n, st in enumerate(case["statements"]):
                sid = st["statementId"]
                seed = n + 1
                if st["kind"] == "written":
                    path = os.path.join(args.out, f"{sid}.txt")
                    with open(path, "w", encoding="utf-8", newline="\n") as f:
                        f.write("\n\n".join(sg["text"] for sg in st["segments"]) + "\n")
                    manifest["statements"].append({
                        "caseId": case["caseId"], "statementId": sid, "kind": "written",
                        "speakerLabel": st["speakerLabel"],
                        "files": {os.path.basename(path): sha256(path)},
                    })
                    print("wrote", path)
                    continue

                stmt_idx = video_index
                video_index += 1

                def record(stem, cond, timings, voice_for, files):
                    all_timings[stem] = timings
                    manifest["statements"].append({
                        "caseId": case["caseId"], "statementId": sid, "kind": "video", "condition": cond,
                        "speakerLabel": st["speakerLabel"],
                        "voices": voice_manifest_entry(voice_for),
                        "durationSec": timings[-1]["endSec"],
                        "files": {os.path.basename(p): sha256(p) for p in files},
                    })
                    print("rendered", stem, cond, f"{timings[-1]['endSec']:.1f}s",
                          f"subj={voice_for['Speaker 2'].get('id')} ({voice_for['Speaker 2'].get('lang')})")

                if args.all_conditions:
                    clean_voice_for = voices_for_condition(plan, "clean", stmt_idx)
                    stem = f"{sid}.clean"
                    timings, voice_for, files, clean_wav = render_statement(
                        engine, st, "clean", args.out, stem, seed, tmp, clean_voice_for
                    )
                    record(stem, "clean", timings, voice_for, files)

                    if plan["accented_available"]:
                        acc_voice_for = voices_for_condition(plan, "accented", stmt_idx)
                        stem = f"{sid}.accented"
                        timings_a, voice_a, files_a, _ = render_statement(
                            engine, st, "accented", args.out, stem, seed, tmp, acc_voice_for
                        )
                        record(stem, "accented", timings_a, voice_a, files_a)
                    else:
                        print(f"skip {sid}.accented (accented unavailable)")

                    for cond in ("noisy", "low_bitrate"):
                        stem = f"{sid}.{cond}"
                        timings_d, voice_d, files_d = render_derived(
                            ffmpeg, cond, args.out, stem, timings, clean_voice_for, clean_wav, seed, tmp
                        )
                        record(stem, cond, timings_d, voice_d, files_d)
                else:
                    requested = st.get("audioCondition") or "clean"
                    if requested == "accented" and not plan["accented_available"]:
                        print(f"skip {sid}: gold audioCondition is accented but no non-US English voice is available")
                        continue
                    voice_for = voices_for_condition(plan, requested, stmt_idx)
                    timings, voice_for, files, _ = render_statement(
                        engine, st, requested, args.out, sid, seed, tmp, voice_for
                    )
                    record(sid, requested, timings, voice_for, files)

    assert_manifest_voices_english(manifest)
    with open(os.path.join(args.out, "timings.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(all_timings, f, indent=2)
        f.write("\n")
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
    print(f"Done. Files in {args.out}. Upload the .mp4 and .txt files in the UI or to the ingest bucket.")


if __name__ == "__main__":
    main()
