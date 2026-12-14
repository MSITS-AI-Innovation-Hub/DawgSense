# TruStory evaluation set and scoring script

Purpose: replace the placeholder numbers on the Evaluation page with real, reproducible numbers, and give the pipeline a fixed target to test against. Everything here is synthetic. No real people, places or events. Advisory tool evaluation only.

Requirements: Python 3.9 or newer, standard library only.

## What is in the folder

| Path | What it is |
| --- | --- |
| `dataset/eval-01.json` to `eval-04.json` | Gold labeled cases: 9 statements, 55 claims, 32 labeled claim pairs |
| `score.py` | Scores pipeline output against the gold set |
| `simulate_predictions.py` | Makes SIMULATED predictions to test the scorer. Never present these as results |
| `tests/test_score.py` | Unit tests with hand computed expected values |
| `media/render_media.py` | Renders the gold scripts to synthetic audio and video (text to speech) with measured reference times |
| `demo/` | Synthetic three-statement versions of cases 2, 3 and 4 for showcase runs |
| `export_predictions.py` | Exports predictions from a running backend or the mock server |
| `run_cedric_local.py` | Runs the Bedrock claim and comparison stage on the gold transcripts (needs boto3 and AWS access; `--dry-run` available) |
| `run_transcribe.py` | Runs Amazon Transcribe on the rendered synthetic audio and scores it (needs AWS access; set a bucket you own with `--bucket` or `TRUSTORY_EVAL_BUCKET`) |
| `cedric_mapper.py` | Maps `Bedrockfunction.py` output to the UI flag and claim shapes. Also packaged into the Analysis Lambda |

## Run it

```
python eval/score.py --validate
python -m unittest discover -s eval/tests
python eval/simulate_predictions.py --out eval/sim
python eval/score.py --pred eval/sim --out eval/results-sim
```

Windows PowerShell: use `python` or `py`. Outputs: `metrics.json` (exactly the UI `EvaluationMetrics` shape, fractions from 0 to 1), `report.json` (counts, misses, false flags, unmatched flags, warnings), `report.md`.

## Make synthetic audio and video (needs ffmpeg on PATH)

```
pip install edge-tts
python eval/media/render_media.py --out eval/media/out --engine edge
```

Engines: `edge` (Edge online voices, best quality, needs internet), `sapi` (Windows voices, offline, `pip install pyttsx3`), `flite` (ffmpeg built in robotic voice, smoke tests only). Output in `eval/media/out/`: one `.mp4` and `.wav` per video statement, one `.txt` per written statement, `manifest.json` (SHA-256 of every file) and `timings.json` (exact measured segment times). Upload the `.mp4` and `.txt` files in the UI or to the ingest bucket. Add `--all-conditions` to render every video statement in all four conditions.

Then score with the measured times so diarization is judged against real reference times instead of estimates:

```
python eval/score.py --pred <predictions> --timings eval/media/out/timings.json --out eval/results
```

Honest limits of the audio: "accented" means a different regional text to speech voice, not real accent diversity. "noisy" is synthetic noise at about 10 dB signal to noise. "low_bitrate" is a 12 kbps, 8 kHz AAC round trip. The renderer was smoke tested only with the flite engine. The edge and sapi engines are untested on real runs, so check the first output by listening to it. Numbers on this audio say little about real interrogation recordings. The `--all-conditions` mode writes separate files per condition, so `--timings` applies to the default mode only.

## Gold data format

Each case file has `statements` (with `speakerLabel` = the person who gave the statement, `audioCondition`, and reference `segments` with times), `claims` (ground truth claims, each text copied exactly from its segment) and `pairs` (`claimA`, `claimB`, `label`, `note`). Labels: `consistent`, `potential_contradiction`, `unrelated`. A pair is always across two statements, in the same category, with the lower statement ID as side A. Reference segment times for video are estimates from the script. When real audio exists, a human must replace them with annotated times.

The gold set is deliberately not exhaustive. Some hard cases are included on purpose: hedged times within tolerance, a different level of detail that is NOT a conflict, nearby times about different events, reported speech, and numbers of items.

## Prediction format (what the pipeline must export)

One file per case named `<caseId>.pred.json`, in the same shapes the UI uses:

```
{ "caseId": "eval-01", "source": "model",
  "transcripts": { "E01-S1": [TranscriptSegment, ...] },
  "claims": [Claim, ...], "flags": [ComparisonFlag, ...] }
```

Use `"source": "model"` for real output. Predicted segment IDs do not need to match the gold IDs. The scorer maps each predicted excerpt to the gold segment with the best word overlap (F1 of at least 0.5). Statement IDs must match the gold statement IDs, so the synthetic test files should be uploaded with those statement IDs, or an ID mapping must be added when exporting.

## Export from a live backend or mock:live

```
$env:TRUSTORY_API_BASE_URL="http://localhost:4010"; $env:TRUSTORY_API_KEY="test"
python eval/export_predictions.py --out eval/pred-live
```

Cases match by case number (the live case number must equal the gold caseId, for example eval-01). Statements match by file name without extension (the file `E01-S1.mp4` matches statement E01-S1). The exporter expects the UI shapes. A test with a fake backend covers the full chain from export to score. Full steps for a run against a deployed backend are in `docs/testing.md`.

## Metric definitions

- Transcription accuracy = 1 minus WER, pooled over all video statements. Text is lowercased, punctuation removed, "p.m." becomes "pm", times such as 9:30 stay one token. Reference text writes numbers as digits, the way Transcribe does. DPS target: at least 90%.
- Diarization error rate: frame based (0.05 s), 0.25 s collar around reference boundaries, best speaker label mapping. Counts missed speech, false alarm speech and speaker confusion.
- Positive class is `potential_contradiction`. Precision = TP / (TP + false flags). Recall = TP / (TP + missed). F1 as usual.
- False flags = predicted contradiction flags that are not a gold contradiction. This includes flags on gold pairs labeled consistent or unrelated AND contradiction flags that match no gold pair. The second kind is listed in `report.json` as `unmatchedFlags` so a human can adjudicate it and, if the flag is right, add the pair to the gold set.
- Missed inconsistencies = gold contradictions with no contradiction flag (no flag at all, or a different label).
- If several flags land on the same gold pair, the strongest label wins (contradiction over consistent over unrelated).
- Confusion matrix: rows predicted, columns actual, order consistent, potential_contradiction, unrelated. Gold pairs with no flag at all are not in the matrix. They are counted in `goldPairsWithoutAnyFlag`.
- Attribution coverage = share of all predicted flags where both sides have statement ID, speaker, a non empty excerpt, and a locator (media timestamp via startSec/endSec, and/or a sentence locator via segmentId `seg-N` or `locationLabel`). This is the DPS metric (target 100%). `report.json` also gives a stricter `grounded` count: the excerpt must map to a real gold segment and the timestamps must fall within 2 seconds of it.
- By audio condition: a pair takes the worse of its two statements (clean, then accented, noisy, low_bitrate). Written statements have no condition and are ignored when the other statement has one.
- Claim recall (extra): share of gold claims that a predicted claim matches (same segment, same category, text word overlap F1 of at least 0.5). Not a UI field.

## Honest limits

- 4 cases, 32 labeled pairs. Small. Treat every number as a rough indicator and report counts, not just percentages.
- Gold labels were written by one author. A second person should review the labels.
- Synthetic scripted speech is easier than real interrogation audio. Results will not transfer to real DPS material.
- Nothing here scores a person. The labels describe whether two text excerpts can both be true.
