# Synthetic data index

This repository does not include real data. Any included datasets are placeholder samples or illustrative only.

This folder holds no data files. It points to where the synthetic data lives in the repository.

| Location | Contents | Used by |
| --- | --- | --- |
| `eval/dataset/` | Gold evaluation set: 4 cases (`eval-01.json` to `eval-04.json`), 9 statements, 55 claims, 32 labeled claim pairs | `eval/score.py`, `scripts/build-eval-fixtures.mjs`, evaluation tests |
| `eval/demo/` | Three-statement versions of cases 2, 3 and 4 for showcase runs | Showcase and manual testing |
| `eval/media/` | `render_media.py`, which renders the gold scripts to synthetic audio and video with text-to-speech. Output goes to `eval/media/out/`, which is git ignored | Transcription evaluation |
| `fixtures/` | Sample Transcribe, Bedrock and evidence payloads; `fixtures/eval-live/` mock backend data built from `eval/dataset/`; `fixtures/eval-results/` saved evaluation results | Adapter tests, `npm run mock:live`, `GET /metrics` default |
| `infra/tests/fixtures/` | One synthetic statement (E01-S3) as TXT, DOCX and a 3 page PDF | Backend document tests |
| `src/demo/fixtures/` | The synthetic demo case shown in demo mode | Web app demo mode |
| `src/mocks/` | Synthetic data for the local mock provider | Web app mock mode |
| `public/demo/gus-delaney.txt` | Synthetic written statement for the demo case | Web app demo mode |

The two demo video clips of the demo case are not included in this release.

## Why the data was not moved here

Each location is read by code through a fixed path:

- The evaluation scripts and tests load `eval/dataset/` relative to the `eval/` folder.
- `scripts/build-eval-fixtures.mjs` and `scripts/mock-live-server.mjs` read and write `fixtures/eval-live/`.
- The CDK app copies the file named by the `metricsFile` setting (`fixtures/eval-results/...`) into the Lambda package.
- The backend tests read `infra/tests/fixtures/`.
- The web app imports `src/demo/fixtures/` and `src/mocks/` at build time, and Next.js serves `public/` as static files.

Moving the files would break these paths. See [docs/data-notes.md](../../docs/data-notes.md) for how the synthetic data was made and its limits.
