#!/usr/bin/env node
import * as fs from "node:fs";
import * as path from "node:path";
import { spawnSync } from "node:child_process";
import { App, CliCredentialsStackSynthesizer } from "aws-cdk-lib";
import { TruStoryStack } from "../lib/trustory-stack";

const app = new App();
const ctx = (k: string, d = ""): string => String(app.node.tryGetContext(k) ?? d);
const infraDir = path.resolve(__dirname, "..");
const repo = path.resolve(infraDir, "..");

// Stage the Lambda code: our handlers, the tested mapper, and Cedric's Bedrock code unchanged.
const build = path.join(infraDir, "build", "lambda");
fs.rmSync(build, { recursive: true, force: true });
fs.mkdirSync(build, { recursive: true });
for (const f of fs.readdirSync(path.join(infraDir, "lambda"))) {
  if (f.endsWith(".py") || f.endsWith(".json")) fs.copyFileSync(path.join(infraDir, "lambda", f), path.join(build, f));
}
// Cognito ACCESS token authorizer needs PyJWT + cryptography (ARM Lambda wheels).
if (ctx("authMode", "apiKey") === "cognito") {
  const pip = spawnSync(
    "python",
    [
      "-m",
      "pip",
      "install",
      "--quiet",
      "--upgrade",
      "--target",
      build,
      "--platform",
      "manylinux2014_aarch64",
      "--only-binary=:all:",
      "--python-version",
      "3.12",
      "--implementation",
      "cp",
      "PyJWT[crypto]==2.10.1",
    ],
    { encoding: "utf8" }
  );
  // Retry without platform pins if the host pip rejects them.
  if (pip.status !== 0) {
    const pip2 = spawnSync(
      "python",
      ["-m", "pip", "install", "--quiet", "--upgrade", "--target", build, "PyJWT[crypto]==2.10.1"],
      { encoding: "utf8" }
    );
    if (pip2.status !== 0) {
      throw new Error(
        `pip install PyJWT failed: ${pip2.stderr || pip.stderr || pip2.stdout || pip.stdout}`
      );
    }
  }
}
const required: Array<[string, string]> = [
  [path.join(repo, "Bedrockfunction.py"), "Bedrockfunction.py"],
  [path.join(repo, "eval", "cedric_mapper.py"), "cedric_mapper.py"],
];
for (const [src, name] of required) {
  if (!fs.existsSync(src)) throw new Error(`Missing ${src}. Pull the repo first.`);
  fs.copyFileSync(src, path.join(build, name));
}
// DOCX parsing uses stdlib zipfile+XML in process.py (no native wheels on Lambda ARM).
const metrics = path.join(repo, ctx("metricsFile"));
if (ctx("metricsFile") && fs.existsSync(metrics)) {
  fs.copyFileSync(metrics, path.join(build, "metrics_default.json"));
}

const prefix = ctx("prefix", "trustory");
if (!/^[a-z0-9-]{3,30}$/.test(prefix)) throw new Error("prefix must be 3 to 30 lowercase letters, digits or hyphens");

new TruStoryStack(
  app,
  `TruStory-${prefix}`,
  {
    prefix,
    retentionDays: Number(ctx("retentionDays", "30")),
    malwareScan: ctx("malwareScan", "true") === "true",
    kmsSignature: ctx("kmsSignature", "true") === "true",
    extractModel: ctx("extractModel"),
    compareModel: ctx("compareModel"),
    embeddings: ctx("embeddings", "lexical"),
    maxSpeakers: Number(ctx("maxSpeakers", "3")),
    appOrigins: ctx("appOrigins", "http://localhost:3000").split(",").map((s) => s.trim()).filter(Boolean),
    permissionsBoundaryArn: ctx("permissionsBoundaryArn"),
    guardrailId: ctx("guardrailId"),
    lambdaAssetDir: build,
    sandbox: ctx("sandbox", "false") === "true",
    apiKeySha256: ctx("apiKeySha256").toLowerCase(),
    authMode: ctx("authMode", "apiKey") === "cognito" ? "cognito" : "apiKey",
  },
  {
    // Region is explicit (context "region", default us-east-2) so it never follows a CLI default.
    env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: ctx("region", "us-east-2") },
    // synthesizer=cli deploys with the caller's own credentials (no CDK deploy role, no SSM
    // bootstrap version lookup). Needed in restricted accounts where an SCP denies the CDK roles.
    ...(ctx("synthesizer") === "cli" ? { synthesizer: new CliCredentialsStackSynthesizer() } : {}),
    description: "TruStory interrogation statement analysis backend (advisory PoC, synthetic data only)",
  }
);
