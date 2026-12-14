# TruStory backend infrastructure (AWS CDK)

This folder is the infrastructure as code for the TruStory PoC: an AWS CDK app in TypeScript that defines every backend resource. One command deploys the complete TruStory backend into an AWS account and region. Nothing is set up by hand in the console.

Advisory decision support only. Synthetic data only. No permanent retention.

## What gets deployed

| Part | What it does |
| --- | --- |
| Ingest bucket | Browser uploads go here through a presigned URL (15 minutes). Objects expire after `retentionDays` (default 30). |
| GuardDuty Malware Protection | Scans every upload. Infected files are tagged, cannot be read, and are never analyzed (statement shows quarantined). |
| Ingest Lambda | SHA-256 of the bytes, compared with the hash the browser computed, then a copy into the evidence bucket. Optional KMS signature of the digest, verified immediately. |
| Evidence bucket | Versioned, KMS encrypted, Object Lock (governance) for the PoC retention period, then deleted by lifecycle. Access logged. |
| Statement pipeline (Step Functions) | Video or audio: Amazon Transcribe with speaker labels, then transcript turns. Written: TXT, DOCX, or PDF (Textract). Failures go to an SQS queue and show in the UI. |
| Analysis Lambda | Runs `Bedrockfunction.py` on the transcripts with reviewer corrections applied, then maps the output to the UI contract with `eval/cedric_mapper.py`. Attribution comes from the transcript, never from the model. |
| Audit table | One SHA-256 hash chain per case, same algorithm as the UI ledger. `POST /cases/{id}/ledger/verify` recomputes it and names the first altered event. |
| HTTP API | Every endpoint in `docs/api-contract.md`, behind a Lambda authorizer, throttled, access logged. |
| Cognito user pool | Only with `-c authMode=cognito`. Groups `investigator`, `reviewer`, `admin`. |

All IAM roles get an account permissions boundary when `permissionsBoundaryArn` is set. Some restricted accounts require this. It keeps the stack inside the account's rules (for example, Bedrock calls only work for approved models).

## Settings (cdk.json context, override with `-c name=value`)

| Name | Default | Meaning |
| --- | --- | --- |
| prefix | trustory | Name prefix for every resource. Two prefixes give two independent copies. The stack is named `TruStory-<prefix>`. |
| region | us-east-2 | Stack region. Bedrock calls always go to us-east-1. |
| retentionDays | 30 | Object Lock period and lifecycle expiry for evidence; also ingest and work bucket expiry. |
| malwareScan | true | GuardDuty Malware Protection for S3. If false, scans are reported as not run (never as clean). |
| kmsSignature | true | Sign each evidence digest with an asymmetric KMS key. |
| extractModel / compareModel | Claude Haiku 4.5 inference profile for both | Bedrock models for claims and comparison. |
| embeddings | lexical | Local lexical similarity for pairing claims. No embedding model calls. |
| maxSpeakers | 3 | Transcribe speaker label limit. |
| appOrigins | http://localhost:3000 | Origins allowed to PUT uploads to the ingest bucket, and Cognito callback origins. |
| permissionsBoundaryArn | empty | Set to the account permissions boundary when the account requires one. |
| guardrailId | empty | Optional Bedrock Guardrail ID. |
| metricsFile | fixtures/eval-results/haiku-frozen-heldout-2026-12-03.json | Evaluation metrics served by `GET /metrics` until newer ones are uploaded to `metrics/latest.json` in the work bucket. |
| authMode | apiKey | `apiKey` (shared key) or `cognito` (Cognito user pool and roles). Not set in cdk.json; pass `-c authMode=cognito` to enable Cognito. |
| sandbox | false | Sandbox mode for restricted accounts. See below. |

## Deploy (Windows PowerShell)

Credentials come from your AWS CLI profile. Never put them in the repo.

The stack deploys to `us-east-2` by default (`region` in `cdk.json`). To use another region, pass `-c region=<REGION>` to `cdk deploy`. Bootstrap must target the same region as the deploy. The commands below use `us-east-2`.

```powershell
cd infra
$env:AWS_PROFILE="<your-profile>"
$env:AWS_REGION="us-east-2"; $env:CDK_DEFAULT_REGION="us-east-2"; $env:CDK_DEFAULT_ACCOUNT="<ACCOUNT_ID>"
npm install
python -m pytest -q tests
$b="arn:aws:iam::<ACCOUNT_ID>:policy/<BOUNDARY_NAME>"
npx cdk bootstrap aws://<ACCOUNT_ID>/us-east-2 --custom-permissions-boundary <BOUNDARY_NAME>
npx cdk deploy -c region=us-east-2 -c permissionsBoundaryArn=$b
```

Leave out the boundary options if the account does not require a permissions boundary.

If GuardDuty Malware Protection is not allowed in the account, deploy with `-c malwareScan=false`.

To use Cognito sign-in instead of the shared API key, add `-c authMode=cognito`. The build then installs PyJWT into the Lambda package, so Python and pip must be available on the deploy machine.

## Sandbox deploy (sandbox=true)

Some restricted accounts deny S3 bucket notifications, customer managed KMS, the SSM lookup used by the CDK deploy roles, and the CDK auto delete helper. Such accounts may also deny service roles in some regions; in that case deploy in an allowed region with `-c region=<REGION>`. Sandbox mode avoids these features:

| Standard | Sandbox |
| --- | --- |
| S3 notification or GuardDuty event starts ingest | The API starts ingest once it sees the uploaded object (exactly once, conditional write) |
| GuardDuty Malware Protection scan | Not run. Reported as "not enabled, no scan was run", never as clean |
| Customer managed KMS keys and KMS signature of each digest | AWS managed encryption (SSE-S3, DynamoDB default). SHA-256, versioning and Object Lock stay |
| API key in Secrets Manager | Only the SHA-256 of the key is stored in AWS. The key lives in your .env.local |
| CDK deploy roles | Your own credentials (-c synthesizer=cli) |

```powershell
cd infra
$env:AWS_PROFILE="<your-profile>"
$env:AWS_REGION="<REGION>"; $env:CDK_DEFAULT_REGION="<REGION>"; $env:CDK_DEFAULT_ACCOUNT="<ACCOUNT_ID>"
# New random API key (never commit it). Only its hash goes to AWS.
$key = [guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N")
$hash = ([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($key)))).Replace("-","").ToLower()
npx cdk deploy --require-approval never -c synthesizer=cli -c sandbox=true -c apiKeySha256=$hash `
  -c region=<REGION> -c permissionsBoundaryArn=arn:aws:iam::<ACCOUNT_ID>:policy/<BOUNDARY_NAME>
```
Then put `$key` into `.env.local` as TRUSTORY_API_KEY. If you lose it, generate a new one and deploy again.

In sandbox mode `cdk destroy` keeps the buckets (no auto delete helper). Their objects expire by lifecycle; empty them and delete them by hand when you are done.

## Connect the UI (local)

```powershell
$out = aws cloudformation describe-stacks --stack-name TruStory-trustory --query "Stacks[0].Outputs" | ConvertFrom-Json
$url = ($out | Where-Object OutputKey -eq OutApiUrl).OutputValue
$key = aws secretsmanager get-secret-value --secret-id trustory/api-key --query SecretString --output text  # standard mode only
```
Put into `.env.local` (git ignored): `TRUSTORY_DATA_MODE=live`, `TRUSTORY_API_BASE_URL=<url>`, `TRUSTORY_API_KEY=<key>`, `TRUSTORY_FALLBACK=ask`. Then `npm run preflight` and `npm run dev`.

For Cognito mode, see `docs/setup.md`. It lists the frontend settings and the stack outputs they come from.

## Remove everything

```powershell
npx cdk destroy
```
The evidence bucket is kept on purpose (Object Lock). Its objects expire after `retentionDays` and the bucket can then be deleted. For synthetic eval folders only, see `../scripts/cleanup_eval_data.py` in the repo root (dry-run by default; never deletes S3 evidence).

## Tests

`python -m pytest -q tests` runs the whole backend on simulated AWS (moto): upload, hash and Object Lock copy, transcript, document, reviewer correction, analysis through `Bedrockfunction.py` with a fake model, flags through the API, review, report, audit chain verification and tamper detection, the Bedrock access denied message, the hash parity with the UI ledger, the API key check, and Cognito role checks. Needs `pip install "moto[s3,dynamodb,secretsmanager]" pytest boto3` and Node for one test.

## Known limits (PoC)

- Default auth is one shared API key. Every caller with the key can use every endpoint. Cognito with per user roles and optional MFA is available with `-c authMode=cognito`.
- In Cognito mode, a signed-in user with no group is treated as an investigator. Add every user to a group.
- Analysis runs in one Lambda (15 minute limit). Large cases need Step Functions Map over pairs.
- Multi page PDF uses Textract async (`StartDocumentTextDetection` + Step Functions poll). Single page PDF still uses sync `DetectDocumentText`. DOCX text is extracted with stdlib zipfile and XML (no Textract; python-docx optional locally).
- Interviewer detection is a heuristic (the diarized speaker who asks most questions). Every flag shows the diarized speaker label so it can be checked, and a reviewer relabel overrides it.
- GuardDuty detection and containment beyond upload scanning are future work.
- The stack does not deploy or host the web app.
