import * as fs from "node:fs";
import * as path from "node:path";
import {
  CfnOutput,
  Duration,
  RemovalPolicy,
  Stack,
  StackProps,
  Tags,
  Token,
  aws_apigatewayv2 as apigw,
  aws_apigatewayv2_authorizers as authorizers,
  aws_apigatewayv2_integrations as integrations,
  aws_dynamodb as ddb,
  aws_events as events,
  aws_events_targets as targets,
  aws_guardduty as guardduty,
  aws_iam as iam,
  aws_kms as kms,
  aws_lambda as lambda,
  aws_logs as logs,
  aws_s3 as s3,
  aws_secretsmanager as secrets,
  aws_sqs as sqs,
  aws_stepfunctions as sfn,
  aws_stepfunctions_tasks as tasks,
} from "aws-cdk-lib";
import { Construct } from "constructs";
import { TruStoryCognitoAuth } from "./cognito-auth";

export interface TruStoryConfig {
  prefix: string;
  retentionDays: number;
  malwareScan: boolean;
  kmsSignature: boolean;
  extractModel: string;
  compareModel: string;
  embeddings: string;
  maxSpeakers: number;
  appOrigins: string[];
  permissionsBoundaryArn: string;
  guardrailId: string;
  lambdaAssetDir: string;
  /**
   * Sandbox mode for accounts whose organization policy denies S3 bucket notifications,
   * customer managed KMS and the CDK auto delete helper (restricted accounts). Uses AWS managed
   * encryption, no GuardDuty plan, API triggered ingest, and an API key checked by hash.
   */
  sandbox: boolean;
  apiKeySha256: string;
  /**
   * apiKey (default): Lambda authorizer + shared API key.
   * cognito: Cognito user pool JWT authorizer (auth test / future live auth).
   */
  authMode: "apiKey" | "cognito";
}

/**
 * TruStory backend: ingest with malware scan, hash and Object Lock custody, transcription,
 * claim extraction and comparison (Cedric's Bedrock code), audit hash chain, HTTP API.
 * Advisory decision support only. Synthetic or public data only.
 */
export class TruStoryStack extends Stack {
  constructor(scope: Construct, id: string, cfg: TruStoryConfig, props?: StackProps) {
    super(scope, id, props);
    const p = cfg.prefix;
    const acct = Stack.of(this).account;
    const region = Stack.of(this).region;

    Tags.of(this).add("Project", "TruStory");
    Tags.of(this).add("Data", "synthetic");
    Tags.of(this).add("ManagedBy", "cdk");

    // Respect the account's permissions boundary on every role this stack creates.
    if (cfg.permissionsBoundaryArn) {
      iam.PermissionsBoundary.of(this).apply(
        iam.ManagedPolicy.fromManagedPolicyArn(this, "Boundary", cfg.permissionsBoundaryArn)
      );
    }

    // ------------------------------------------------------------------ keys
    const sb = cfg.sandbox;
    if (sb && !/^[0-9a-f]{64}$/.test(cfg.apiKeySha256)) {
      throw new Error("sandbox=true needs -c apiKeySha256=<sha256 hex of your API key>");
    }
    const malwareScan = cfg.malwareScan && !sb;
    const dataKey = sb ? undefined : new kms.Key(this, "DataKey", {
      alias: `alias/${p}-data`,
      enableKeyRotation: true,
      description: "TruStory evidence bucket and tables",
      removalPolicy: RemovalPolicy.DESTROY,
      pendingWindow: Duration.days(7),
    });
    const signingKey = cfg.kmsSignature && !sb
      ? new kms.Key(this, "SigningKey", {
          alias: `alias/${p}-evidence-signing`,
          keySpec: kms.KeySpec.ECC_NIST_P256,
          keyUsage: kms.KeyUsage.SIGN_VERIFY,
          description: "Signs the SHA-256 digest of each evidence file",
          removalPolicy: RemovalPolicy.DESTROY,
          pendingWindow: Duration.days(7),
        })
      : undefined;

    // ------------------------------------------------------------------ buckets
    const logsBucket = new s3.Bucket(this, "AccessLogs", {
      bucketName: `${p}-access-logs-${acct}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_PREFERRED,
      lifecycleRules: [{ expiration: Duration.days(90) }],
      removalPolicy: RemovalPolicy.DESTROY,
      autoDeleteObjects: !sb,
    });

    const ingest = new s3.Bucket(this, "Ingest", {
      bucketName: `${p}-ingest-${acct}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      eventBridgeEnabled: !sb,
      serverAccessLogsBucket: logsBucket,
      serverAccessLogsPrefix: "ingest/",
      lifecycleRules: [{
        expiration: Duration.days(cfg.retentionDays),
        abortIncompleteMultipartUploadAfter: Duration.days(1),
      }],
      cors: [
        {
          allowedMethods: [s3.HttpMethods.PUT],
          allowedOrigins: cfg.appOrigins,
          allowedHeaders: ["*"],
          maxAge: 3000,
        },
      ],
      removalPolicy: RemovalPolicy.DESTROY,
      autoDeleteObjects: !sb,
    });
    // Nobody can read an object that GuardDuty tagged as malicious.
    ingest.addToResourcePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        principals: [new iam.AnyPrincipal()],
        actions: ["s3:GetObject", "s3:GetObjectVersion"],
        resources: [ingest.arnForObjects("*")],
        conditions: { StringEquals: { "s3:ExistingObjectTag/GuardDutyMalwareScanStatus": "THREATS_FOUND" } },
      })
    );
    // Textract async multi page PDF: service reads ingest and writes results under work/textract/.
    ingest.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: "AllowTextractRead",
        principals: [new iam.ServicePrincipal("textract.amazonaws.com")],
        actions: ["s3:GetObject", "s3:GetObjectVersion"],
        resources: [ingest.arnForObjects("cases/*")],
        conditions: { StringEquals: { "aws:SourceAccount": acct } },
      })
    );

    // Evidence custody: versioned, Object Lock (governance) for the PoC retention period,
    // then deleted automatically. No permanent retention (DPS scope).
    const evidence = new s3.Bucket(this, "Evidence", {
      bucketName: `${p}-evidence-${acct}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: sb ? s3.BucketEncryption.S3_MANAGED : s3.BucketEncryption.KMS,
      encryptionKey: dataKey,
      bucketKeyEnabled: sb ? undefined : true,
      enforceSSL: true,
      versioned: true,
      objectLockEnabled: true,
      objectLockDefaultRetention: s3.ObjectLockRetention.governance(Duration.days(cfg.retentionDays)),
      serverAccessLogsBucket: logsBucket,
      serverAccessLogsPrefix: "evidence/",
      lifecycleRules: [
        {
          expiration: Duration.days(cfg.retentionDays + 1),
          noncurrentVersionExpiration: Duration.days(cfg.retentionDays + 1),
          expiredObjectDeleteMarker: false,
        },
      ],
      // Sandbox: DESTROY so a failed deploy does not leave an empty bucket behind (CloudFormation
      // cannot delete it while it holds objects, so evidence is never removed this way).
      removalPolicy: sb ? RemovalPolicy.DESTROY : RemovalPolicy.RETAIN,
    });

    const work = new s3.Bucket(this, "Work", {
      bucketName: `${p}-work-${acct}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      serverAccessLogsBucket: logsBucket,
      serverAccessLogsPrefix: "work/",
      lifecycleRules: [
        { prefix: "transcripts/", expiration: Duration.days(cfg.retentionDays) },
        { prefix: "segments/", expiration: Duration.days(cfg.retentionDays) },
        { prefix: "parsed/", expiration: Duration.days(cfg.retentionDays) },
        { prefix: "results/", expiration: Duration.days(cfg.retentionDays) },
        { prefix: "textract/", expiration: Duration.days(cfg.retentionDays) },
      ],
      removalPolicy: RemovalPolicy.DESTROY,
      autoDeleteObjects: !sb,
    });
    work.addToResourcePolicy(
      new iam.PolicyStatement({
        sid: "AllowTextractWrite",
        principals: [new iam.ServicePrincipal("textract.amazonaws.com")],
        actions: ["s3:PutObject"],
        resources: [work.arnForObjects("textract/*")],
        conditions: { StringEquals: { "aws:SourceAccount": acct } },
      })
    );

    // ------------------------------------------------------------------ tables
    const data = new ddb.Table(this, "Data", {
      tableName: `${p}-data`,
      partitionKey: { name: "pk", type: ddb.AttributeType.STRING },
      sortKey: { name: "sk", type: ddb.AttributeType.STRING },
      billingMode: ddb.BillingMode.PAY_PER_REQUEST,
      encryption: sb ? ddb.TableEncryption.DEFAULT : ddb.TableEncryption.CUSTOMER_MANAGED,
      encryptionKey: dataKey,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      removalPolicy: RemovalPolicy.DESTROY,
    });
    data.addGlobalSecondaryIndex({
      indexName: "gsi1",
      partitionKey: { name: "gsi1pk", type: ddb.AttributeType.STRING },
      sortKey: { name: "gsi1sk", type: ddb.AttributeType.STRING },
    });
    const audit = new ddb.Table(this, "Audit", {
      tableName: `${p}-audit`,
      partitionKey: { name: "case_id", type: ddb.AttributeType.STRING },
      sortKey: { name: "event_id", type: ddb.AttributeType.STRING },
      billingMode: ddb.BillingMode.PAY_PER_REQUEST,
      encryption: sb ? ddb.TableEncryption.DEFAULT : ddb.TableEncryption.CUSTOMER_MANAGED,
      encryptionKey: dataKey,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const apiKey = sb ? undefined : new secrets.Secret(this, "ApiKey", {
      secretName: `${p}/api-key`,
      description: "TruStory API key used by the UI server side proxy",
      generateSecretString: { passwordLength: 40, excludePunctuation: true },
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const dlq = new sqs.Queue(this, "FailedQueue", {
      queueName: `${p}-failed`,
      enforceSSL: true,
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      retentionPeriod: Duration.days(14),
    });

    // ------------------------------------------------------------------ lambdas
    // Sandbox: the organization policy denies kms:Decrypt, which Lambda needs for environment
    // variables. All settings (names only, plus the API key hash) go into config.json inside the
    // code package instead, written before the asset is hashed.
    if (sb) {
      if (Token.isUnresolved(acct) || Token.isUnresolved(region)) {
        throw new Error("sandbox=true needs a concrete account and region (CDK_DEFAULT_ACCOUNT, CDK_DEFAULT_REGION)");
      }
      const conf: Record<string, string> = {
        DATA_TABLE: `${p}-data`,
        AUDIT_TABLE: `${p}-audit`,
        WORK_BUCKET: `${p}-work-${acct}`,
        DATA_BUCKET: `${p}-work-${acct}`,
        INGEST_BUCKET: `${p}-ingest-${acct}`,
        EVIDENCE_BUCKET: `${p}-evidence-${acct}`,
        ANALYSIS_FUNCTION: `${p}-analysis`,
        INGEST_FUNCTION: `${p}-ingest`,
        STATEMENT_STATE_MACHINE: `arn:aws:states:${region}:${acct}:stateMachine:${p}-statement-pipeline`,
        MALWARE_SCAN: "false",
        SIGNING_KEY_ID: "",
        API_KEY_SHA256: cfg.apiKeySha256,
        EXTRACT_MODEL_ID: cfg.extractModel,
        COMPARE_MODEL_ID: cfg.compareModel,
        EMBED_MODEL_ID: "amazon.titan-embed-text-v2:0",
        EMBEDDINGS: cfg.embeddings,
        BEDROCK_REGION: "us-east-1",
        EXTRACT_MAX_TOKENS: "1500",
        COMPARE_MAX_TOKENS: "800",
        MAX_BEDROCK_CALLS_PER_CASE: "60",
        TOP_K: "3",
        MIN_SIM: "0.45",
        LEXICAL_MIN_SIM: "0.12",
        DIVERGENT_AS: "consistent",
        // Off by default: matches evaluated verify-v2 drop behavior.
        TRUSTORY_KEEP_CONSISTENT: "0",
        ...(cfg.guardrailId ? { GUARDRAIL_ID: cfg.guardrailId } : {}),
      };
      fs.writeFileSync(path.join(cfg.lambdaAssetDir, "config.json"), JSON.stringify(conf, null, 2));
    }
    const code = lambda.Code.fromAsset(cfg.lambdaAssetDir);
    const baseEnv = {
      DATA_TABLE: data.tableName,
      AUDIT_TABLE: audit.tableName,
      WORK_BUCKET: work.bucketName,
      INGEST_BUCKET: ingest.bucketName,
      EVIDENCE_BUCKET: evidence.bucketName,
    };
    const fn = (id: string, handler: string, opts: Partial<lambda.FunctionProps> = {}) =>
      new lambda.Function(this, `${id}Fn`, {
        functionName: `${p}-${id.toLowerCase()}`,
        runtime: lambda.Runtime.PYTHON_3_12,
        architecture: lambda.Architecture.ARM_64,
        code,
        handler,
        memorySize: 512,
        timeout: Duration.seconds(30),
        logGroup: new logs.LogGroup(this, `${id}Logs`, {
          logGroupName: `/aws/lambda/${p}-${id.toLowerCase()}`,
          retention: logs.RetentionDays.ONE_MONTH,
          removalPolicy: RemovalPolicy.DESTROY,
        }),
        ...opts,
        environment: sb ? undefined : { ...baseEnv, ...(opts.environment ?? {}) },
      });

    const analysisFn = fn("Analysis", "analysis.handler", {
      memorySize: 1024,
      timeout: Duration.minutes(15),
      retryAttempts: 0,
      environment: {
        DATA_BUCKET: work.bucketName,
        EXTRACT_MODEL_ID: cfg.extractModel,
        COMPARE_MODEL_ID: cfg.compareModel,
        EMBED_MODEL_ID: "amazon.titan-embed-text-v2:0",
        EMBEDDINGS: cfg.embeddings,
        BEDROCK_REGION: "us-east-1",
        EXTRACT_MAX_TOKENS: "1500",
        COMPARE_MAX_TOKENS: "800",
        MAX_BEDROCK_CALLS_PER_CASE: "60",
        TOP_K: "3",
        MIN_SIM: "0.45",
        LEXICAL_MIN_SIM: "0.12",
        DIVERGENT_AS: "consistent",
        TRUSTORY_KEEP_CONSISTENT: "0",
        ...(cfg.guardrailId ? { GUARDRAIL_ID: cfg.guardrailId } : {}),
      },
    });
    work.grantReadWrite(analysisFn);
    data.grantReadWriteData(analysisFn);
    audit.grantReadWriteData(analysisFn);
    analysisFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["bedrock:InvokeModel"],
        resources: [
          "arn:aws:bedrock:*::foundation-model/*",
          `arn:aws:bedrock:*:${acct}:inference-profile/*`,
        ],
      })
    );
    if (cfg.guardrailId) {
      analysisFn.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["bedrock:ApplyGuardrail"],
          resources: [`arn:aws:bedrock:${region}:${acct}:guardrail/${cfg.guardrailId}`],
        })
      );
    }

    const apiFn = fn("Api", "api.handler", {
      timeout: Duration.seconds(29),
      environment: {
        ANALYSIS_FUNCTION: analysisFn.functionName,
        AUTH_MODE: cfg.authMode,
      },
    });
    data.grantReadWriteData(apiFn);
    audit.grantReadWriteData(apiFn);
    work.grantRead(apiFn);
    ingest.grantPut(apiFn, "cases/*");
    // Presigned GET videoUrl for the transcript player (5 minute expiry, private buckets).
    ingest.grantRead(apiFn, "cases/*");
    evidence.grantRead(apiFn, "cases/*");
    analysisFn.grantInvoke(apiFn);

    const authFn = fn("Authorizer", "authorizer.handler", { memorySize: 256, timeout: Duration.seconds(5) });
    if (apiKey) {
      apiKey.grantRead(authFn);
      authFn.addEnvironment("API_KEY_SECRET", apiKey.secretArn);
    }

    const processFn = fn("Process", "process.handler", {
      memorySize: 1024,
      timeout: Duration.minutes(5),
      environment: {
        // Same as Api: statement-ready path may start analysis when analysisRequested.
        ANALYSIS_FUNCTION: analysisFn.functionName,
      },
    });
    work.grantReadWrite(processFn);
    ingest.grantRead(processFn);
    data.grantReadWriteData(processFn);
    audit.grantReadWriteData(processFn);
    analysisFn.grantInvoke(processFn);
    processFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "textract:DetectDocumentText",
          "textract:StartDocumentTextDetection",
          "textract:GetDocumentTextDetection",
        ],
        resources: ["*"],
      })
    );

    // ------------------------------------------------------------------ statement state machine
    const failNotify = new tasks.LambdaInvoke(this, "Record failure", {
      lambdaFunction: processFn,
      payload: sfn.TaskInput.fromObject({
        action: "failed",
        "statementId.$": "$.statementId",
        "error.$": "$.error",
      }),
      resultPath: sfn.JsonPath.DISCARD,
    })
      .next(
        new tasks.SqsSendMessage(this, "Send to failed queue", {
          queue: dlq,
          messageBody: sfn.TaskInput.fromObject({
            "statementId.$": "$.statementId",
            "caseId.$": "$.caseId",
            "error.$": "$.error",
          }),
          resultPath: sfn.JsonPath.DISCARD,
        })
      )
      .next(new sfn.Fail(this, "Statement failed"));

    const startJob = new tasks.CallAwsService(this, "Start transcription", {
      service: "transcribe",
      action: "startTranscriptionJob",
      iamResources: ["*"],
      parameters: {
        "TranscriptionJobName.$": "$$.Execution.Name",
        LanguageCode: "en-US",
        "MediaFormat.$": "$.mediaFormat",
        Media: { "MediaFileUri.$": "States.Format('s3://{}/{}', $.bucket, $.key)" },
        OutputBucketName: work.bucketName,
        "OutputKey.$": "States.Format('transcripts/{}/{}.json', $.caseId, $.statementId)",
        Settings: { ShowSpeakerLabels: true, MaxSpeakerLabels: cfg.maxSpeakers },
      },
      resultPath: sfn.JsonPath.DISCARD,
    });
    const markTranscribing = new tasks.LambdaInvoke(this, "Mark transcribing", {
      lambdaFunction: processFn,
      payload: sfn.TaskInput.fromObject({
        action: "transcribing",
        "statementId.$": "$.statementId",
        "jobName.$": "$$.Execution.Name",
      }),
      resultPath: sfn.JsonPath.DISCARD,
    });
    const wait = new sfn.Wait(this, "Wait for transcription", { time: sfn.WaitTime.duration(Duration.seconds(15)) });
    const getJob = new tasks.CallAwsService(this, "Check transcription", {
      service: "transcribe",
      action: "getTranscriptionJob",
      iamResources: ["*"],
      parameters: { "TranscriptionJobName.$": "$$.Execution.Name" },
      resultSelector: { "status.$": "$.TranscriptionJob.TranscriptionJobStatus" },
      resultPath: "$.job",
    });
    const buildTranscript = new tasks.LambdaInvoke(this, "Build transcript", {
      lambdaFunction: processFn,
      payload: sfn.TaskInput.fromObject({ action: "transcript", "statementId.$": "$.statementId" }),
      resultPath: sfn.JsonPath.DISCARD,
    });
    const buildDocument = new tasks.LambdaInvoke(this, "Read document", {
      lambdaFunction: processFn,
      payload: sfn.TaskInput.fromObject({
        action: "document",
        "statementId.$": "$.statementId",
        "bucket.$": "$.bucket",
        "key.$": "$.key",
      }),
      resultPath: sfn.JsonPath.DISCARD,
    });
    // PDF: keep DetectDocumentText for single page; StartDocumentTextDetection + poll for multi page.
    const beginPdf = new tasks.LambdaInvoke(this, "Begin PDF", {
      lambdaFunction: processFn,
      payload: sfn.TaskInput.fromObject({
        action: "document_pdf_begin",
        "statementId.$": "$.statementId",
        "bucket.$": "$.bucket",
        "key.$": "$.key",
      }),
      payloadResponseOnly: true,
      resultPath: "$.pdf",
    });
    const waitPdf = new sfn.Wait(this, "Wait for Textract", { time: sfn.WaitTime.duration(Duration.seconds(5)) });
    const statusPdf = new tasks.LambdaInvoke(this, "Check Textract", {
      lambdaFunction: processFn,
      payload: sfn.TaskInput.fromObject({
        action: "document_pdf_status",
        "statementId.$": "$.statementId",
        "jobId.$": "$.pdf.jobId",
      }),
      payloadResponseOnly: true,
      resultPath: "$.pdf",
    });
    const finishPdf = new tasks.LambdaInvoke(this, "Finish PDF", {
      lambdaFunction: processFn,
      payload: sfn.TaskInput.fromObject({
        action: "document_pdf_finish",
        "statementId.$": "$.statementId",
        "jobId.$": "$.pdf.jobId",
      }),
      resultPath: sfn.JsonPath.DISCARD,
    });
    const done = new sfn.Succeed(this, "Statement ready");
    const jobFailed = new sfn.Pass(this, "Transcription job failed", {
      parameters: {
        "statementId.$": "$.statementId",
        "caseId.$": "$.caseId",
        error: { Error: "TranscribeFailed", Cause: "Amazon Transcribe reported FAILED" },
      },
    }).next(failNotify);
    const textractFailed = new sfn.Pass(this, "Textract job failed", {
      parameters: {
        "statementId.$": "$.statementId",
        "caseId.$": "$.caseId",
        error: { Error: "TextractFailed", Cause: "Amazon Textract reported FAILED" },
      },
    }).next(failNotify);

    for (const t of [startJob, markTranscribing, getJob, buildTranscript, buildDocument, beginPdf, statusPdf, finishPdf]) {
      t.addCatch(failNotify, { resultPath: "$.error" });
    }
    const asyncPdfPoll = waitPdf
      .next(statusPdf)
      .next(
        new sfn.Choice(this, "Textract finished?")
          .when(sfn.Condition.stringEquals("$.pdf.status", "SUCCEEDED"), finishPdf.next(done))
          .when(sfn.Condition.stringEquals("$.pdf.status", "FAILED"), textractFailed)
          .otherwise(waitPdf)
      );
    const pdfFlow = beginPdf.next(
      new sfn.Choice(this, "PDF sync or async?")
        .when(sfn.Condition.stringEquals("$.pdf.mode", "sync"), done)
        .otherwise(asyncPdfPoll)
    );
    const transcribeFlow = startJob
      .next(markTranscribing)
      .next(wait)
      .next(getJob)
      .next(
        new sfn.Choice(this, "Transcription finished?")
          .when(sfn.Condition.stringEquals("$.job.status", "COMPLETED"), buildTranscript.next(done))
          .when(sfn.Condition.stringEquals("$.job.status", "FAILED"), jobFailed)
          .otherwise(wait)
      );
    const documentFlow = new sfn.Choice(this, "PDF or other document?")
      .when(sfn.Condition.stringEquals("$.ext", ".pdf"), pdfFlow)
      .otherwise(buildDocument.next(done));
    const definition = new sfn.Choice(this, "Video, audio, or document?")
      .when(
        sfn.Condition.or(
          sfn.Condition.stringEquals("$.kind", "video"),
          sfn.Condition.stringEquals("$.kind", "audio")
        ),
        transcribeFlow
      )
      .otherwise(documentFlow);

    const statementSm = new sfn.StateMachine(this, "StatementPipeline", {
      stateMachineName: `${p}-statement-pipeline`,
      definitionBody: sfn.DefinitionBody.fromChainable(definition),
      timeout: Duration.hours(2),
      // Sandbox: the organization policy blocks Step Functions log delivery. Failures are still
      // recorded by the "Record failure" step (statement status, audit chain, SQS queue).
      logs: sb ? undefined : {
        destination: new logs.LogGroup(this, "StatementPipelineLogs", {
          logGroupName: `/aws/vendedlogs/states/${p}-statement-pipeline`,
          retention: logs.RetentionDays.ONE_MONTH,
          removalPolicy: RemovalPolicy.DESTROY,
        }),
        level: sfn.LogLevel.ERROR,
      },
    });
    // Transcribe reads the media and writes its output with the caller's permissions.
    ingest.grantRead(statementSm);
    work.grantPut(statementSm, "transcripts/*");

    const ingestFn = fn("Ingest", "ingest.handler", {
      memorySize: 1024,
      timeout: Duration.minutes(15),
      retryAttempts: 1,
      environment: {
        STATEMENT_STATE_MACHINE: statementSm.stateMachineArn,
        MALWARE_SCAN: String(malwareScan),
        SIGNING_KEY_ID: signingKey ? signingKey.keyArn : "",
      },
    });
    ingest.grantRead(ingestFn);
    evidence.grantReadWrite(ingestFn);
    data.grantReadWriteData(ingestFn);
    audit.grantReadWriteData(ingestFn);
    statementSm.grantStartExecution(ingestFn);
    if (signingKey) {
      ingestFn.addToRolePolicy(
        new iam.PolicyStatement({ actions: ["kms:Sign", "kms:Verify"], resources: [signingKey.keyArn] })
      );
    }

    // ------------------------------------------------------------------ ingest trigger
    if (sb) {
      // No S3 notifications allowed: the API starts ingest when it sees the uploaded object.
      ingestFn.grantInvoke(apiFn);
    } else if (malwareScan) {
      const gdRole = new iam.Role(this, "MalwareScanRole", {
        roleName: `${p}-malware-scan`,
        assumedBy: new iam.ServicePrincipal("malware-protection-plan.guardduty.amazonaws.com"),
      });
      gdRole.addToPolicy(
        new iam.PolicyStatement({
          actions: [
            "events:PutRule",
            "events:DeleteRule",
            "events:PutTargets",
            "events:RemoveTargets",
          ],
          resources: [`arn:aws:events:${region}:${acct}:rule/DO-NOT-DELETE-AmazonGuardDutyMalwareProtectionS3*`],
          conditions: { StringLike: { "events:ManagedBy": "malware-protection-plan.guardduty.amazonaws.com" } },
        })
      );
      gdRole.addToPolicy(
        new iam.PolicyStatement({
          actions: ["events:DescribeRule", "events:ListTargetsByRule"],
          resources: [`arn:aws:events:${region}:${acct}:rule/DO-NOT-DELETE-AmazonGuardDutyMalwareProtectionS3*`],
        })
      );
      gdRole.addToPolicy(
        new iam.PolicyStatement({
          actions: ["s3:PutBucketNotification", "s3:GetBucketNotification", "s3:ListBucket"],
          resources: [ingest.bucketArn],
        })
      );
      gdRole.addToPolicy(
        new iam.PolicyStatement({
          actions: [
            "s3:GetObject",
            "s3:GetObjectVersion",
            "s3:GetObjectTagging",
            "s3:GetObjectVersionTagging",
            "s3:PutObjectTagging",
            "s3:PutObjectVersionTagging",
          ],
          resources: [ingest.arnForObjects("*")],
        })
      );
      gdRole.addToPolicy(
        new iam.PolicyStatement({
          actions: ["s3:PutObject"],
          resources: [ingest.arnForObjects("malware-protection-resource-validation-object")],
        })
      );
      const plan = new guardduty.CfnMalwareProtectionPlan(this, "MalwareProtection", {
        role: gdRole.roleArn,
        protectedResource: { s3Bucket: { bucketName: ingest.bucketName, objectPrefixes: ["cases/"] } },
        actions: { tagging: { status: "ENABLED" } },
      });
      plan.node.addDependency(gdRole);
      new events.Rule(this, "ScanResultRule", {
        ruleName: `${p}-scan-result`,
        eventPattern: {
          source: ["aws.guardduty"],
          detailType: ["GuardDuty Malware Protection Object Scan Result"],
          detail: { s3ObjectDetails: { bucketName: [ingest.bucketName] } },
        },
        targets: [new targets.LambdaFunction(ingestFn, { retryAttempts: 2 })],
      });
    } else {
      new events.Rule(this, "UploadRule", {
        ruleName: `${p}-upload`,
        eventPattern: {
          source: ["aws.s3"],
          detailType: ["Object Created"],
          detail: { bucket: { name: [ingest.bucketName] }, object: { key: [{ prefix: "cases/" }] } },
        },
        targets: [new targets.LambdaFunction(ingestFn, { retryAttempts: 2 })],
      });
    }

    // ------------------------------------------------------------------ HTTP API
    const cognitoAuth =
      cfg.authMode === "cognito"
        ? new TruStoryCognitoAuth(this, "CognitoAuth", {
            prefix: p,
            callbackUrls: [
              ...cfg.appOrigins.map((o) => `${o.replace(/\/$/, "")}/api/auth/callback`),
              "http://localhost:3000/api/auth/callback",
              "http://localhost:3001/api/auth/callback",
            ].filter((v, i, a) => a.indexOf(v) === i),
            logoutUrls: [
              ...cfg.appOrigins.map((o) => `${o.replace(/\/$/, "")}/`),
              ...cfg.appOrigins.map((o) => `${o.replace(/\/$/, "")}/login`),
              "http://localhost:3000/",
              "http://localhost:3000/login",
              "http://localhost:3001/",
              "http://localhost:3001/login",
            ].filter((v, i, a) => a.indexOf(v) === i),
          })
        : undefined;
    // Cognito ACCESS tokens use client_id (often no aud), so API Gateway's built-in
    // JWT authorizer cannot validate them. Use a Lambda authorizer that checks the
    // access token via cognito-idp GetUser + payload claims (iss, client_id, token_use).
    let authorizer: apigw.IHttpRouteAuthorizer;
    if (cognitoAuth) {
      const cognitoAuthFn = fn("CognitoAuthorizer", "cognito_jwt_authorizer.handler", {
        memorySize: 256,
        timeout: Duration.seconds(10),
        environment: {
          COGNITO_ISSUER: cognitoAuth.issuerUrl,
          COGNITO_CLIENT_ID: cognitoAuth.userPoolClient.userPoolClientId,
          COGNITO_DOMAIN: cognitoAuth.domain.baseUrl(),
          COGNITO_USER_POOL_ID: cognitoAuth.userPool.userPoolId,
        },
      });
      cognitoAuthFn.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["cognito-idp:AdminGetUser"],
          resources: [cognitoAuth.userPool.userPoolArn],
        })
      );
      // Cache off so expired / revoked tokens are not re-allowed from a prior allow.
      authorizer = new authorizers.HttpLambdaAuthorizer(
        "CognitoAccessTokenAuthorizer",
        cognitoAuthFn,
        {
          responseTypes: [authorizers.HttpLambdaResponseType.SIMPLE],
          identitySource: ["$request.header.Authorization"],
          resultsCacheTtl: Duration.seconds(0),
        }
      );
    } else {
      authorizer = new authorizers.HttpLambdaAuthorizer("ApiKeyAuthorizer", authFn, {
        responseTypes: [authorizers.HttpLambdaResponseType.SIMPLE],
        identitySource: ["$request.header.Authorization"],
        resultsCacheTtl: Duration.minutes(5),
      });
    }
    const accessLogs = new logs.LogGroup(this, "ApiAccessLogs", {
      logGroupName: `/aws/apigateway/${p}-api`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const httpApi = new apigw.HttpApi(this, "Api", {
      apiName: `${p}-api`,
      description: "TruStory API. Advisory decision support only.",
      defaultAuthorizer: authorizer,
      createDefaultStage: true,
    });
    httpApi.addRoutes({
      path: "/{proxy+}",
      methods: [apigw.HttpMethod.GET, apigw.HttpMethod.POST, apigw.HttpMethod.PATCH],
      integration: new integrations.HttpLambdaIntegration("ApiIntegration", apiFn),
    });
    const stage = httpApi.defaultStage!.node.defaultChild as apigw.CfnStage;
    stage.defaultRouteSettings = { throttlingBurstLimit: 50, throttlingRateLimit: 20 };
    stage.accessLogSettings = {
      destinationArn: accessLogs.logGroupArn,
      format: JSON.stringify({
        requestId: "$context.requestId",
        ip: "$context.identity.sourceIp",
        time: "$context.requestTime",
        method: "$context.httpMethod",
        path: "$context.path",
        status: "$context.status",
        latencyMs: "$context.responseLatency",
        authError: "$context.authorizer.error",
      }),
    };

    // ------------------------------------------------------------------ outputs
    new CfnOutput(this, "OutApiUrl", { value: httpApi.apiEndpoint, description: "TRUSTORY_API_BASE_URL" });
    new CfnOutput(this, "OutApiKeySecret", {
      value: apiKey ? apiKey.secretName : "sandbox mode: only the key hash is stored in AWS; the key is in your .env.local",
    });
    new CfnOutput(this, "OutMode", {
      value: sb ? "sandbox (AWS managed encryption, no malware scan, API triggered ingest)" : "standard",
    });
    new CfnOutput(this, "OutAuthMode", {
      value: cfg.authMode,
      description: "apiKey or cognito",
    });
    new CfnOutput(this, "OutIngestBucket", { value: ingest.bucketName });
    new CfnOutput(this, "OutEvidenceBucket", { value: evidence.bucketName });
    new CfnOutput(this, "OutWorkBucket", { value: work.bucketName });
    new CfnOutput(this, "OutFailedQueue", { value: dlq.queueUrl });
    new CfnOutput(this, "OutStatementPipeline", { value: statementSm.stateMachineArn });
  }
}
