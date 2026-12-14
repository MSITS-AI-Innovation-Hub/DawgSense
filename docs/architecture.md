# Architecture

TruStory has a Next.js web app and an AWS backend. The backend is one CDK stack named `TruStory-<prefix>` (`infra/lib/trustory-stack.ts`). The web app is not part of the stack. It runs locally or on a separate host.

## Diagram

![TruStory PoC architecture: browser, Next.js web app with server-side proxy, API Gateway with Lambda authorizer, S3 ingest, evidence and work buckets, Step Functions statement pipeline, Analysis Lambda calling Claude Haiku 4.5 on Amazon Bedrock, DynamoDB tables and SQS dead letter queue](images/architecture.png)

*Detailed PoC architecture, drawn from `infra/lib/`, `infra/lambda/`, `src/app/api/` and `Bedrockfunction.py`. Dashed boxes are optional or standard mode only. Editable source: [images/architecture.svg](images/architecture.svg).*

### Simplified view (from the final presentation)

![Simplified TruStory architecture from the final presentation](images/architecture-overview.png)

The simplified view groups services for the slide. Where it differs from the code, the detailed diagram above and the table below are correct: the default sign-in is a shared API key (Cognito is optional), Bedrock is called by the Analysis Lambda after the Step Functions pipeline has finished, GuardDuty scans the ingest bucket (not the evidence bucket), and GuardDuty and the customer managed KMS keys exist only in standard mode.

### Mermaid source

```mermaid
flowchart LR
  user[Investigator or reviewer browser]

  subgraph web[Next.js web app, not deployed by CDK]
    ui[Pages and components]
    proxy[Server proxy /api/trustory/*]
    authroutes[Auth routes /api/auth/*]
  end

  subgraph aws[AWS CDK stack TruStory-prefix]
    cognito[Cognito user pool and Hosted UI<br/>authMode=cognito only]
    apigw[HTTP API Gateway<br/>route /proxy+ GET POST PATCH]
    authz[Lambda authorizer<br/>API key or Cognito access token]
    api[Api Lambda]
    ingestS3[(Ingest bucket)]
    gd[GuardDuty Malware Protection<br/>standard mode]
    eb[EventBridge rule]
    ingest[Ingest Lambda<br/>SHA-256, copy, optional KMS sign]
    evidence[(Evidence bucket<br/>versioned, Object Lock)]
    kms[KMS signing key<br/>standard mode]
    sfn[Step Functions<br/>statement pipeline]
    transcribe[Amazon Transcribe<br/>speaker labels]
    textract[Amazon Textract<br/>PDF]
    process[Process Lambda]
    work[(Work bucket)]
    analysis[Analysis Lambda<br/>Bedrockfunction.py]
    bedrock[Amazon Bedrock<br/>Claude Haiku 4.5, us-east-1]
    ddbData[(DynamoDB data table)]
    ddbAudit[(DynamoDB audit table<br/>hash chain)]
    sqs[SQS failed queue]
  end

  user --> ui
  ui --> proxy
  ui --> authroutes
  authroutes --> cognito
  proxy --> apigw
  apigw --> authz
  apigw --> api
  api -- presigned PUT URL --> user
  user -- file upload --> ingestS3
  ingestS3 --> gd
  gd -- scan result --> eb
  eb --> ingest
  api -. sandbox mode .-> ingest
  ingest --> evidence
  ingest --> kms
  ingest --> ddbData
  ingest --> ddbAudit
  ingest --> sfn
  sfn --> transcribe
  sfn --> process
  process --> textract
  transcribe --> work
  process --> work
  process --> ddbData
  sfn -- failure --> sqs
  api --> analysis
  process -. analysis requested .-> analysis
  analysis --> bedrock
  analysis --> work
  analysis --> ddbData
  analysis --> ddbAudit
  api --> ddbData
  api --> ddbAudit
  api --> work
```

When `malwareScan=false` in standard mode, an EventBridge rule on S3 "Object Created" events under `cases/` starts the Ingest Lambda instead of the GuardDuty scan result. In sandbox mode (`sandbox=true`) there is no GuardDuty plan, no EventBridge rule and no customer managed KMS key. The Api Lambda starts the Ingest Lambda when it sees the uploaded object.

## Web app (`src/`)

- Next.js 14 App Router. Pages: cases, new case, case overview, processing, transcripts, comparison, report, audit, integrity, evaluation, settings, login.
- `@/lib/api` selects a data provider for the session: mock (local synthetic fixtures) or live (backend). The top bar shows DEMO DATA or LIVE: AWS. The two are never mixed.
- Server proxy `src/app/api/trustory/[...path]/route.ts` forwards only allowlisted paths. In API key mode it adds the API key. In Cognito mode it adds the Cognito access token from an httpOnly cookie.
- Auth routes `src/app/api/auth/{login,callback,logout,session}` use the Cognito Hosted UI with the authorization code flow and PKCE. They are used only when `TRUSTORY_AUTH_MODE=cognito`.
- Zod schemas in `src/lib/contract/schemas.ts` and adapters in `src/lib/adapters/` accept raw Transcribe and Bedrock shapes and reject flags without source attribution.

## Backend (`infra/`)

| Component | Role |
| --- | --- |
| HTTP API Gateway | One route `/{proxy+}` (GET, POST, PATCH) to the Api Lambda. Throttling burst 50, rate 20. Access logs to CloudWatch. |
| Lambda authorizer | API key mode (default): `authorizer.py` checks the shared key. Cognito mode: `cognito_jwt_authorizer.py` verifies the access token signature (RS256, JWKS), issuer, `token_use=access`, `client_id` and expiry. |
| Api Lambda (`api.py`) | All endpoints in [api-contract.md](api-contract.md). Returns presigned upload URLs. Applies role checks in Cognito mode (`auth_rbac.py`). |
| Ingest bucket | Receives uploads through presigned PUT. Objects expire after `retentionDays`. |
| GuardDuty Malware Protection | Scans uploads under `cases/` in standard mode. Infected files are quarantined and never analyzed. |
| Ingest Lambda (`ingest.py`) | Computes SHA-256, compares it with the browser hash, copies the object to the evidence bucket, optionally signs the digest with KMS, writes records and audit events, starts the statement pipeline. |
| Evidence bucket | Versioned, Object Lock in governance mode for `retentionDays`, then lifecycle expiry. |
| Statement pipeline (Step Functions) | Video or audio: Amazon Transcribe with speaker labels (`MaxSpeakerLabels` = `maxSpeakers`, default 3), polled every 15 seconds. PDF: Textract (sync for one page, async for more). TXT and DOCX: read by the Process Lambda. Failures are recorded and sent to the SQS failed queue. |
| Process Lambda (`process.py`) | Builds transcript segments, stores them in the work bucket, marks the statement ready, and starts analysis when it was requested. |
| Analysis Lambda (`analysis.py`) | Applies reviewer corrections, marks the interviewer speaker, runs `Bedrockfunction.py` (claim extraction, statement comparison, verification, timeline check), maps the output to UI flags with transcript attribution, writes results and provenance, and seals a SHA-256 of the results into the audit chain. |
| Amazon Bedrock | Claude Haiku 4.5 inference profile for both extraction and comparison. Calls go to `us-east-1`. Limit of 60 Bedrock calls per case. Optional Bedrock Guardrail with `guardrailId`. |
| DynamoDB | `<prefix>-data` for cases, statements, flags and settings. `<prefix>-audit` for the per-case SHA-256 hash chain. |
| Cognito (only with `authMode=cognito`) | User pool with groups `investigator`, `reviewer`, `admin`. No self sign-up. Optional TOTP MFA. |

Default similarity mode for pairing claims is `lexical` (no embedding model calls). All Lambda functions run Python 3.12 on ARM64.

## Request flow

1. The user opens the web app. In Cognito mode the user signs in through the Cognito Hosted UI.
2. The browser calls the Next.js proxy. The proxy calls API Gateway with the credentials.
3. `POST /cases/{id}/uploads` returns a presigned URL. The browser uploads the file directly to the ingest bucket.
4. The scan result (or the upload event, or the API in sandbox mode) starts the Ingest Lambda. It hashes, copies and records the file and starts the statement pipeline.
5. The pipeline transcribes or reads the statement. The transcript is stored in the work bucket.
6. A reviewer can correct text and speaker labels with `PATCH /segments/{id}`. The original is kept.
7. `POST /cases/{id}/analyze` starts the Analysis Lambda. Results go to the work bucket and the case record.
8. The UI shows claims, flags with excerpts, the report and the audit chain. A human reviewer confirms or dismisses each flag with `PATCH /flags/{id}`.

## Pipeline stages shown in the UI

`upload`, `malware_scan`, `hash_and_lock`, `audio_extraction`, `transcription`, `diarization`, `claim_extraction`, `semantic_retrieval`, `comparison`, `report`, `integrity_seal`.
