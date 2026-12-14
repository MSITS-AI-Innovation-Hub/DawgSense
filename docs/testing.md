# Testing and evaluation

Commands are shown for bash. Where a command sets an environment variable, the PowerShell form is shown too.

## Automated tests

| Suite | Location | Command | Needs |
| --- | --- | --- | --- |
| Frontend unit tests (vitest) | `src/**/*.test.ts` (24 files) | `npm test` | `npm install`, then `npm run build` |
| Evaluation tests (unittest) | `eval/tests/` | `npm run eval:test` or `python -m unittest discover -s eval/tests` | Python 3.9 or newer |
| Gold set check | `eval/dataset/` | `npm run eval:validate` or `python eval/score.py --validate` | Python 3.9 or newer |
| Backend tests (pytest, moto) | `infra/tests/` | `cd infra` then `npm test` or `python -m pytest -q tests` | `pip install "moto[s3,dynamodb,secretsmanager]" pytest boto3`, and Node for one test |

Run `npm run build` before `npm test`. One frontend test scans the client bundle in `.next/static` for leaked API keys and fails if no build exists.

The frontend tests cover the Transcribe, Bedrock and evidence adapters, flag validation, upload helpers, the server proxy, live and demo pipeline logic, preflight and other library code.

The backend tests run the backend on simulated AWS: upload, hash and Object Lock copy, transcript and document processing, reviewer correction, analysis through `Bedrockfunction.py` with a fake model, flags, review, report, audit chain verification and tamper detection, role checks, and Bedrock cost and pairing logic.

Other checks:

```bash
npm run lint
npm run check:secrets   # fail on hardcoded secrets or unsafe NEXT_PUBLIC_ variables
npm run check:dashes    # fail on em or en dashes in copy
npm run preflight       # health, read and schema checks against the configured backend
```

## Evaluation set

The evaluation set is synthetic. It has 4 cases, 9 statements, 55 claims and 32 labeled claim pairs (14 possible contradiction, 9 consistent, 9 unrelated). See [eval/README.md](../eval/README.md) for the format and the metric definitions.

### Score the scorer without AWS

The mock server blocks its terminal, so start it in its own terminal.

Terminal 1, bash:

```bash
MOCK_LIVE_DATASET=eval npm run mock:live
```

Terminal 1, PowerShell:

```powershell
$env:MOCK_LIVE_DATASET="eval"; npm run mock:live
```

Terminal 2 (same in both shells):

```bash
python eval/export_predictions.py --base http://localhost:4010 --key test --out eval/pred-mock
python eval/score.py --pred eval/pred-mock --out eval/results-mock
```

The mock server returns perfect synthetic outputs, so this run is expected to score 100%. It tests the export and scoring chain. It is not a model result.

`npm run eval:sim` makes simulated predictions to test the scorer. Never present those as results.

### Run the set through a deployed backend

1. Render the synthetic media (needs ffmpeg): `pip install edge-tts`, then `python eval/media/render_media.py --out eval/media/out --engine edge`. Listen to one file first.
2. Create cases with case numbers `eval-01` to `eval-04`.
3. Upload each file from `eval/media/out` with its original file name (for example `E01-S1.mp4`). The file name is how results are matched to the gold set.
4. Wait until every statement is ready, then run the analysis.
5. Export: set `TRUSTORY_API_BASE_URL` and `TRUSTORY_API_KEY`, then `python eval/export_predictions.py --out eval/pred-live`.
6. Score: `python eval/score.py --pred eval/pred-live --timings eval/media/out/timings.json --out eval/results`.
7. Read `eval/results/report.md`. Check `unmatchedFlags` by hand. A correct flag that is missing from the gold set should be added to the gold set before reporting precision.

`python eval/run_cedric_local.py` runs only the Bedrock claim and comparison stage on the gold transcripts. It needs boto3 and an AWS session with Bedrock access. Use `--dry-run` to check the setup without calling Bedrock.

### Evaluate consistent pair labeling (`TRUSTORY_KEEP_CONSISTENT`)

Consistent pair labeling is implemented behind the `TRUSTORY_KEEP_CONSISTENT` flag (off by default). It has not been evaluated against the live model because sandbox access ended. When access is available again, use these steps:

1. Use only a sandbox stack (for example one deployed with `-c prefix=trustory-sandbox`). The CDK stack sets `TRUSTORY_KEEP_CONSISTENT` to `"0"` in two Lambda environments in `infra/lib/trustory-stack.ts`. There is no `-c` option for it. To turn it on, change both values to `"1"` before deploying the sandbox stack, or set the variable on the deployed Lambda functions. A redeploy from unchanged code sets it back to `"0"`. Keep it `"0"` on any stack that must match the frozen held-out metrics.
2. Run the Bedrock comparison stage on held-out cases eval-02, eval-03, and eval-04 with the flag on, for example:
   `TRUSTORY_KEEP_CONSISTENT=1 python eval/run_cedric_local.py --cases eval-02 eval-03 eval-04 --label keep-consistent`
   Or re-analyze the same cases through the deployed API after the env change.
3. Score contradictions as usual (`eval/score.py` or the export path above). Compare to the frozen held-out results for possible contradiction: precision 1.00, recall 0.667 and F1 0.80 strict; recall 0.778 and F1 0.875 when counting needs review as hits. Explain any change.
4. Separately score the 6 gold consistent pairs in the held-out cases eval-02 to eval-04: how many were labeled consistent, how many were missed, and whether any gold contradiction was wrongly labeled consistent. Case eval-01 has 3 more gold consistent pairs, but it was used for tuning, so report it separately if you run it.
5. Cap and filters to remember when reading results: only same-subject and same-category consistent pairs are kept, at most 20 per case, highest confidence first.
6. Record Bedrock token cost for the run and keep it under the agreed budget.

Leave `TRUSTORY_KEEP_CONSISTENT` off for any run that should reproduce the published contradiction metrics.

## Saved results

| File | What it measures |
| --- | --- |
| `fixtures/eval-results/transcribe-2026-12-02.json` | Transcribe on synthetic text-to-speech audio, all four conditions. Word accuracy 0.9851, diarization error rate 0.0542. Claims and comparison not evaluated. |
| `fixtures/eval-results/haiku-frozen-heldout-2026-12-03.json` | Claim extraction and comparison on held-out cases eval-02 to eval-04 (9 gold possible contradiction pairs), on gold transcripts. Served by `GET /metrics` by default. |
| `fixtures/eval-results/haiku-step3-heldout-*.json` | Run details, counts and token usage for the held-out run. |
| `fixtures/eval-results/haiku-step2*-eval01-*.json` | Tuning runs on eval-01. |

Held-out comparison results, two definitions:

| Definition | Precision | Recall | F1 |
| --- | --- | --- | --- |
| Possible contradiction only | 1.00 | 0.667 (6 of 9) | 0.80 |
| Counting "needs review" flags as hits | 1.00 | 0.778 (7 of 9) | 0.875 |

Recall by audio condition (possible contradiction only): clean 1.0, noisy 0.75, low bitrate 0.333. The accented condition was not tested in this run. Attribution coverage was 100%. There were no false flags.

The held-out run used the extract prompt `extract-v2`. The current code (`Bedrockfunction.py`) uses `extract-v3`.

Bedrock token cost for the held-out run was estimated at $0.035 for 3 cases. This is a list-price estimate of Bedrock tokens only, computed from Haiku 4.5 list prices set in `Bedrockfunction.py`. It does not include any other AWS service.

## Limits of the evaluation

- 4 cases and 32 labeled pairs. Small. Report counts, not only percentages.
- The gold labels were written by one person.
- Synthetic scripted speech is easier than real interrogation audio. Results will not transfer to real recordings.
- The comparison run used gold transcripts. It did not test Transcribe and Bedrock together.
