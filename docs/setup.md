# Setup

Commands are shown for bash. Commands that are the same in PowerShell are not repeated. Where a command sets an environment variable, the PowerShell form is shown too. [infra/README.md](../infra/README.md) uses PowerShell.

## Requirements

- Node.js and npm for the web app and the CDK app. Next.js 14.2 needs Node.js 18.17 or newer.
- Python 3.9 or newer for the evaluation scripts (standard library only for scoring).
- Python 3.12 is the Lambda runtime. For backend tests: `pip install "moto[s3,dynamodb,secretsmanager]" pytest boto3`.
- For a backend deploy: an AWS account, AWS CLI credentials, and access to Claude Haiku 4.5 on Amazon Bedrock in `us-east-1`.
- Optional, for synthetic media: ffmpeg on PATH and `pip install edge-tts`.

## 1. Web app in demo mode

```bash
npm install
npm run dev
```

Open http://localhost:3000. No environment variables are needed. The app shows DEMO DATA and uses synthetic fixtures only.

To build a copy that can never call AWS, set `NEXT_PUBLIC_DEMO_MODE=1` at build time.

Bash:

```bash
NEXT_PUBLIC_DEMO_MODE=1 npm run build && npm start
```

PowerShell:

```powershell
$env:NEXT_PUBLIC_DEMO_MODE="1"; npm run build; npm start
```

## Tests

Run `npm run build` before `npm test`. One frontend test checks the client bundle in `.next/static` for leaked keys, so it fails until a build exists.

```bash
npm install
npm run build
npm test
```

All test suites and their requirements are listed in [testing.md](testing.md).

## 2. Web app against the local mock backend (no AWS)

Terminal 1 (the mock server keeps running in this terminal):

```bash
npm run mock:live
```

Create `.env.local` from `.env.example` and set these three values: `TRUSTORY_DATA_MODE`, `TRUSTORY_API_BASE_URL` and `TRUSTORY_API_KEY`.

```
TRUSTORY_DATA_MODE=live
TRUSTORY_API_BASE_URL=http://localhost:4010
TRUSTORY_API_KEY=test
```

Terminal 2:

```bash
npm run dev
```

The mock server can simulate failures with `MOCK_LIVE_SCENARIO` (`ok`, `slow`, `error500`, `bad_flag`, `quarantine`, `down`). `MOCK_LIVE_DATASET=eval` serves the synthetic evaluation cases instead of the demo case. `MOCK_LIVE_FORMAT=raw` returns raw Transcribe and Bedrock shapes so the adapters are exercised. Set these in Terminal 1 before starting the mock, for example:

Bash:

```bash
MOCK_LIVE_SCENARIO=slow npm run mock:live
```

PowerShell:

```powershell
$env:MOCK_LIVE_SCENARIO="slow"; npm run mock:live
```

## 3. Deploy the AWS backend

Follow [infra/README.md](../infra/README.md). The stack deploys to `us-east-2` by default (the `region` setting in `infra/cdk.json`). Pass `-c region=<REGION>` to deploy elsewhere. Bootstrap must target the same region as the deploy. In short:

```bash
cd infra
npm install
npm test
npx cdk bootstrap aws://<ACCOUNT_ID>/us-east-2
npx cdk deploy
```

Options:

- `-c authMode=cognito` deploys a Cognito user pool and uses Cognito access tokens instead of the shared API key. The deploy machine needs Python and pip, because the build installs PyJWT into the Lambda package.
- `-c malwareScan=false` if GuardDuty Malware Protection is not allowed in the account.
- `-c permissionsBoundaryArn=arn:aws:iam::<ACCOUNT_ID>:policy/<BOUNDARY_NAME>` if the account requires a permissions boundary on IAM roles.
- `-c sandbox=true` for restricted accounts. See infra/README.md.

## 4. Connect the web app to the backend

Read the stack outputs:

```bash
aws cloudformation describe-stacks --stack-name TruStory-<prefix> --query "Stacks[0].Outputs"
```

API key mode (default). Get the key from Secrets Manager (standard mode only; in sandbox mode you created the key yourself):

```bash
aws secretsmanager get-secret-value --secret-id <prefix>/api-key --query SecretString --output text
```

Put these in `.env.local`:

```
TRUSTORY_DATA_MODE=live
TRUSTORY_API_BASE_URL=<OutApiUrl>
TRUSTORY_API_KEY=<key>
TRUSTORY_FALLBACK=ask
```

Cognito mode. Set these instead of `TRUSTORY_API_KEY`:

```
TRUSTORY_AUTH_MODE=cognito
TRUSTORY_COGNITO_DOMAIN=<CognitoAuthOutCognitoDomain...>
TRUSTORY_COGNITO_CLIENT_ID=<CognitoAuthOutCognitoClientId...>
TRUSTORY_COGNITO_AUDIENCE=<CognitoAuthOutCognitoAudience...>
TRUSTORY_APP_ORIGIN=http://localhost:3000
```

The values come from the stack outputs whose keys start with `CognitoAuthOutCognitoDomain`, `CognitoAuthOutCognitoClientId` and `CognitoAuthOutCognitoAudience`. CloudFormation adds a hash suffix to each key, so match on the prefix. The user pool id is in the output whose key starts with `CognitoAuthOutCognitoUserPoolId`.

Create users in the Cognito console or with the AWS CLI and add each user to one group: `investigator`, `reviewer` or `admin`. The default callback URLs allow `http://localhost:3000` and the origins in `appOrigins`.

To create one test user per group (`investigator@example.com`, `reviewer@example.com`, `admin@example.com`), run the helper script. It uses the AWS CLI and your current AWS credentials. It prompts for each password unless `TRUSTORY_PASSWORD_INVESTIGATOR`, `TRUSTORY_PASSWORD_REVIEWER` and `TRUSTORY_PASSWORD_ADMIN` are set. It never prints or saves passwords. The region defaults to `us-east-2`; set `AWS_REGION` if the stack is elsewhere. `AWS_CLI` is the path to the AWS CLI. It defaults to the Windows install location, so set `AWS_CLI=aws` on macOS or Linux.

Bash:

```bash
AWS_CLI=aws TRUSTORY_USER_POOL_ID=<user-pool-id> node infra/scripts/create-cognito-test-users.mjs
```

PowerShell:

```powershell
$env:TRUSTORY_USER_POOL_ID="<user-pool-id>"; node infra/scripts/create-cognito-test-users.mjs
```

Then run:

```bash
npm run preflight
npm run dev
```

The top bar must show LIVE: AWS.

## 5. Remove the backend

```bash
cd infra
npx cdk destroy
```

The evidence bucket is retained in standard mode because of Object Lock. Its objects expire after `retentionDays`. Delete the bucket by hand after that.
