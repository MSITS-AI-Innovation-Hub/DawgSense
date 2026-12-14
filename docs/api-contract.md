# TruStory API contract

This document describes the HTTP API the UI expects. The CDK backend (`infra/lambda/api.py`) implements it. Adapters under `src/lib/adapters` isolate shape differences between raw AWS payloads and the UI types.

Auth: API key mode (default) sends the key as `Authorization: Bearer <key>` and `X-Api-Key`. Cognito mode sends `Authorization: Bearer <Cognito access token>`. The Next.js server proxy adds these headers. Credentials are never sent to the browser and never use `NEXT_PUBLIC_`.

UI session policy: `TRUSTORY_FALLBACK` (`auto` | `ask` | `off`) controls whether live failures switch the whole app to DEMO DATA for the rest of the session. Demo and live data are never mixed.

Base URL: `TRUSTORY_API_BASE_URL` (proxied through same-origin `/api/trustory/*`).

Errors: `{ "error": { "code": string, "message": string } }`.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | Liveness for `TRUSTORY_DATA_MODE=auto` |
| GET | `/cases` | List cases |
| POST | `/cases` | Create case `{ caseNumber, title, description? }` |
| GET | `/cases/{id}` | Case detail |
| POST | `/cases/{id}/uploads` | Presign ingest upload; returns `{ uploadUrl, evidenceId?, statement }` |
| GET | `/cases/{id}/statements` | Statements for a case |
| GET | `/statements/{id}/status` | Scan state, pipeline stage, job ids, error |
| GET | `/statements/{id}/transcript` | `TranscriptSegment[]` **or** raw AWS Transcribe JSON |
| PATCH | `/segments/{id}` | Reviewer correction (original never overwritten) |
| GET | `/cases/{id}/claims` | `Claim[]` **or** Bedrock claims wrapper |
| GET | `/cases/{id}/flags` | `ComparisonFlag[]` **or** Bedrock flags wrapper |
| GET | `/cases/{id}/attribution` | `{ caseId, flags, complete, attributionCoverage }` source attribution coverage |
| PATCH | `/flags/{id}` | Review status / note |
| POST | `/cases/{id}/analyze` | Start analysis (idempotent) once at least two statements are ready; `{ retry? }` optional |
| GET | `/cases/{id}/pipeline` | `PipelineStage[]` with optional `jobIds` / `detail` |
| GET | `/cases/{id}/audit` | Audit / ledger events |
| GET | `/statements/{id}/evidence` | Evidence custody (DynamoDB shape or UI shape) |
| POST | `/cases/{id}/report` | Generate advisory report metadata |
| GET | `/metrics` | Evaluation metrics |
| GET | `/me` | Current user and role |
| PATCH | `/me` | Update settings (admin in Cognito mode) |
| GET | `/audit` | Audit events across cases |
| POST | `/ledger/verify` | Verify all audit chains |
| PATCH | `/cases/{id}` | Update a case |
| POST | `/cases/{id}/audit` | Add an audit event |
| POST | `/cases/{id}/ledger/verify` | Verify the audit chain of one case |

## Upload flow

1. `POST /cases/{id}/uploads` with file metadata and statement fields.
2. Client `PUT`s bytes directly to the returned presigned S3 URL (ingest bucket).
3. Backend runs GuardDuty scan, then hash + Object Lock into originals; evidence row keyed by `object_key` + `version_id`.
4. Poll `GET /statements/{id}/status` for `scanning` -> `queued` or `quarantined`.

## Processing statuses

`queued` | `scanning` | `quarantined` | `extracting_audio` | `transcribing` | `diarizing` | `ready` | `failed`

## Pipeline stages

`upload` -> `malware_scan` -> `hash_and_lock` -> `audio_extraction` -> `transcription` -> `diarization` -> `claim_extraction` -> `semantic_retrieval` -> `comparison` -> `report` -> `integrity_seal`

Failed items may surface via DLQ messaging: UI copy uses "Processing failed and was sent for review" plus Retry (`POST .../analyze` with retry).

## Evidence record (DynamoDB)

Keyed by `object_key` + `version_id`. Fields the UI maps:

- `sha256`
- `object_lock_retain_until`
- `scan_result`
- `kms_signature` (presence) and `signature_verified` (backend only; UI never verifies)

## Transcript / claims adapters

- Transcribe JSON: `results.speaker_labels.segments`, `results.items` (punctuation attaches to previous word); PII tokens like `[PII]` kept as is; `spk_N` -> `Speaker N+1`.
- Bedrock claims/flags: see fixtures under `/fixtures`. Flags **must** include statement ID, timestamp, and excerpt on both sides or the adapter rejects them.

Zod mirrors: `src/lib/contract/schemas.ts`.
