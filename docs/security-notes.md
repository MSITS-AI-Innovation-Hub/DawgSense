# Security notes

These notes describe the security controls in the PoC and the gaps that would need work before any real use. The PoC handles synthetic data only.

## Authentication modes

The backend has two auth modes, chosen at deploy time with the CDK context value `authMode`.

### API key mode (default)

- This is the default. `infra/cdk.json` does not set `authMode`, and the CDK app falls back to `apiKey`.
- One shared API key. In standard mode it is generated and stored in AWS Secrets Manager (`<prefix>/api-key`). In sandbox mode only the SHA-256 of the key is stored in AWS, and the key stays in the operator's `.env.local`.
- The Lambda authorizer compares the key. Authorizer results are cached for 5 minutes.
- There are no per-user identities or roles in this mode. Every caller with the key can use every endpoint. Audit events are attributed to one shared user.

### Cognito mode (`-c authMode=cognito`)

- Deploys a Cognito user pool with the groups `investigator`, `reviewer` and `admin`.
- No self sign-up. Email sign-in. Passwords need at least 12 characters with lowercase, uppercase, digits and symbols. Optional TOTP MFA. SMS MFA is off.
- Public app client with the authorization code flow and PKCE. Access and ID tokens last 30 minutes. Refresh tokens last 1 day.
- The web app keeps tokens in httpOnly cookies and ends the session after 30 minutes of inactivity by default.
- A Lambda authorizer verifies each access token: RS256 signature against the user pool JWKS, issuer, `token_use=access`, `client_id` and expiry. Authorizer caching is off, so expired or revoked tokens are not reused from cache.
- The Api Lambda checks the role of the caller for each route (`infra/lambda/auth_rbac.py`). If a user is in several groups, the highest role wins (admin, then investigator, then reviewer).

PoC limitation: a signed-in Cognito user who is in no group is treated as `investigator`. That user can create cases, upload statements and start analysis. Before any wider use, users with no group should be denied. Add every user to exactly one group.

PoC limitation: `infra/lib/cognito-auth.ts` also creates a pre-token generation Lambda and an HTTP JWT authorizer object. The stack does not use that JWT authorizer. It uses the Lambda authorizer described above. `infra/lambda/cognito_pre_token.py` is not referenced by the stack.

## Secrets handling

- The browser never receives backend credentials. All calls go through the Next.js server proxy, which forwards only allowlisted paths and adds the credentials server side.
- Do not put secrets in `NEXT_PUBLIC_` variables. `npm run check:secrets` fails on hardcoded secrets and unsafe `NEXT_PUBLIC_` patterns.
- `.env.example` contains placeholders only. Keep real values in `.env.local`, which is git ignored.
- AWS credentials come from the AWS CLI profile of the operator. They are never stored in the repo.

## Data protection

- All buckets block public access and require TLS. The SQS queue requires TLS.
- Standard mode: the evidence bucket and the DynamoDB tables use a customer managed KMS key. The other buckets use S3 managed encryption. Sandbox mode uses AWS managed encryption everywhere.
- Evidence copies are versioned and protected with S3 Object Lock in governance mode for `retentionDays`. Governance mode can be bypassed by principals with the matching permission. Compliance mode is not used.
- Each upload is hashed with SHA-256 and compared with the hash computed in the browser. In standard mode the digest can be signed with an asymmetric KMS key and verified.
- Upload URLs are presigned and short lived. Media playback URLs are presigned for 5 minutes.
- Objects expire after `retentionDays` (default 30). There is no permanent retention.
- The audit log is a per-case SHA-256 hash chain in DynamoDB. `POST /cases/{id}/ledger/verify` recomputes it and reports the first altered event.

## Network and abuse controls

- API Gateway throttling: burst 50, rate 20 requests per second.
- API access logs and S3 server access logs are enabled.
- Upload CORS is limited to the origins in `appOrigins` (default `http://localhost:3000`).
- Standard mode scans uploads with GuardDuty Malware Protection for S3. Infected files are quarantined and never analyzed. Sandbox mode has no scan and says so in the UI.

## Model output controls

- Flags carry an advisory text. If a model explanation contains words such as "lie", "liar", "guilty" or "truthful", the explanation is withheld and replaced with a note to read the excerpts (`Bedrockfunction.py`).
- Attribution (statement, speaker, excerpt, timestamp) comes from the transcript, not from the model. The UI adapter rejects flags without attribution.
- An optional Bedrock Guardrail can be set with `-c guardrailId=<id>`. It is empty by default.
- The Analysis Lambda IAM policy allows `bedrock:InvokeModel` on all foundation models and on the account's inference profiles. It is not limited to Haiku 4.5.

## Other gaps

- `npm audit --omit=dev` reports known advisories in the dependencies, including `next` 14.2.x. Upgrade the dependencies before any hosted use.
- IAM roles get a permissions boundary only when `permissionsBoundaryArn` is set.
- GuardDuty threat detection and incident response beyond upload scanning are not implemented.
