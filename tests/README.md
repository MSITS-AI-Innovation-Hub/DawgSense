# Test index

This folder holds no tests. The tests stay next to the code they test, because the test runners and imports expect them there. This file lists where they are and how to run them.

| Suite | Location | Runner | Command (from the repo root unless noted) |
| --- | --- | --- | --- |
| Frontend unit tests | `src/**/*.test.ts` | vitest (`vitest.config.ts`) | `npm run build`, then `npm test` (watch mode: `npm run test:watch`) |
| Backend tests | `infra/tests/test_*.py` | pytest with moto | `cd infra` then `npm test`, or `python -m pytest -q tests` |
| Evaluation tests | `eval/tests/test_*.py` | unittest | `npm run eval:test`, or `python -m unittest discover -s eval/tests` |
| Gold set check | `eval/dataset/` | `eval/score.py` | `npm run eval:validate` |

Setup:

- Frontend: `npm install`, then `npm run build` before `npm test`. One test scans the client bundle in `.next/static` and fails if no build exists.
- Backend: `pip install "moto[s3,dynamodb,secretsmanager]" pytest boto3`. One test also needs Node.
- Evaluation: Python 3.9 or newer, standard library only.

Other checks: `npm run lint`, `npm run check:secrets`, `npm run check:dashes`, `npm run preflight`.

Details and evaluation results: [docs/testing.md](../docs/testing.md).
