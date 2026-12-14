# Data notes

This repository does not include real data. Any included datasets are placeholder samples or illustrative only.

The project uses synthetic data only, consistent with the agency's data restrictions for this PoC. All cases, people, places, events, statements and audio in this repository were written or generated for testing. They do not describe real people or real investigations.

## What is included

| Location | Contents |
| --- | --- |
| `eval/dataset/eval-01.json` to `eval-04.json` | Synthetic gold evaluation set: 4 cases, 9 statements, 55 claims, 32 labeled claim pairs (14 possible contradiction, 9 consistent, 9 unrelated) |
| `eval/demo/` | Synthetic three-statement versions of evaluation cases 2, 3 and 4 used for showcase runs |
| `eval/media/render_media.py` | Script that renders the gold scripts to synthetic audio and video with text-to-speech. The rendered files are not committed |
| `fixtures/` | Synthetic sample payloads (Transcribe, Bedrock, evidence record), mock backend fixtures (`fixtures/eval-live/`) and saved evaluation results (`fixtures/eval-results/`) |
| `src/demo/fixtures/` | Synthetic demo case shown in demo mode. Audit actor names are generic |
| `src/mocks/` | Synthetic mock data for the local provider |
| `public/demo/gus-delaney.txt` | Synthetic written statement for the demo case |
| `infra/tests/fixtures/` | One synthetic evaluation statement in TXT, DOCX and PDF form for backend tests |

The two demo video clips are not included in this release. See [data/synthetic/README.md](../data/synthetic/README.md) for why the synthetic data was not moved into one folder.

## Synthetic audio

- Engines: `edge` (online voices), `sapi` (Windows voices, offline) and `flite` (ffmpeg built-in voice, smoke tests only).
- Conditions: clean; accented (a different regional text-to-speech voice, not real accent diversity); noisy (synthetic noise at about 10 dB signal to noise); low bitrate (12 kbps, 8 kHz AAC round trip).
- Scripted synthetic speech is easier than real interrogation audio. Results on it will not transfer to real recordings.

## Labels

Pair labels are `consistent`, `potential_contradiction` and `unrelated`. They describe whether two text excerpts can both be true. They do not score a person. The labels were written by one person and should be reviewed by a second person.

## Handling rules for deployments

- Upload synthetic data only.
- Ingest bucket objects, and work bucket transcripts, segments, parsed text, results and Textract output, expire after `retentionDays` (default 30). Evidence copies are locked for `retentionDays` and then expire by lifecycle.
- Never commit rendered media, prediction exports or local result folders. `eval/media/out/`, `eval/sim/`, `eval/pred-live/` and `eval/results*/` are git ignored.
- `scripts/cleanup_eval_data.py` removes local evaluation output and named synthetic S3 prefixes. It runs as a dry run unless `--execute` is passed. It never removes evidence under Object Lock.
