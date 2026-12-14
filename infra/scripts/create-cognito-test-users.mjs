#!/usr/bin/env node
/**
 * Create three Cognito test users on the TruStory user pool (one per group).
 * Prompts for each password locally (or TRUSTORY_PASSWORD_<GROUP> env).
 * Never prints or writes passwords. Uses AWS CLI (no extra SDK dependency).
 *
 * Usage (from infra/):
 *   $env:TRUSTORY_USER_POOL_ID="<user-pool-id>"
 *   node scripts/create-cognito-test-users.mjs
 */
import { spawnSync } from "node:child_process";
import { createInterface } from "node:readline/promises";
import { stdin as input, stderr } from "node:process";

const REGION = process.env.AWS_REGION || process.env.AWS_DEFAULT_REGION || "us-east-2";
const POOL_ID = process.env.TRUSTORY_USER_POOL_ID;
if (!POOL_ID) {
  stderr.write("Set TRUSTORY_USER_POOL_ID to the Cognito user pool id (stack output) and retry.\n");
  process.exit(1);
}
const AWS = process.env.AWS_CLI || `${process.env.ProgramFiles}\\Amazon\\AWSCLIV2\\aws.exe`;

const USERS = [
  { email: "investigator@example.com", group: "investigator" },
  { email: "reviewer@example.com", group: "reviewer" },
  { email: "admin@example.com", group: "admin" },
];

function aws(args) {
  const r = spawnSync(AWS, args, {
    encoding: "utf8",
    env: { ...process.env, AWS_REGION: REGION, AWS_DEFAULT_REGION: REGION },
  });
  if (r.status !== 0) {
    const err = (r.stderr || r.stdout || "").trim();
    const e = new Error(err || `aws exit ${r.status}`);
    e.stderr = err;
    throw e;
  }
  return (r.stdout || "").trim();
}

function requireStrong(password) {
  if (password.length < 12) throw new Error("Password must be at least 12 characters.");
  if (
    !/[a-z]/.test(password) ||
    !/[A-Z]/.test(password) ||
    !/[0-9]/.test(password) ||
    !/[^A-Za-z0-9]/.test(password)
  ) {
    throw new Error("Password must include upper, lower, digit, and symbol.");
  }
}

async function promptPassword(rl, label) {
  const envKey = `TRUSTORY_PASSWORD_${label.toUpperCase()}`;
  if (process.env[envKey]) {
    const p = process.env[envKey];
    delete process.env[envKey];
    requireStrong(p);
    return p;
  }
  stderr.write("(Password input is visible in this terminal. It is not logged or saved.)\n");
  const password = await rl.question(`Password for ${label}: `);
  requireStrong(password);
  return password;
}

function userExists(email) {
  try {
    aws([
      "cognito-idp",
      "admin-get-user",
      "--user-pool-id",
      POOL_ID,
      "--username",
      email,
    ]);
    return true;
  } catch (err) {
    if (String(err.stderr || err.message || err).includes("UserNotFoundException")) return false;
    throw err;
  }
}

function ensureUser(email, group, password) {
  if (userExists(email)) {
    stderr.write(`User exists: ${email} (resetting password and group)\n`);
  } else {
    aws([
      "cognito-idp",
      "admin-create-user",
      "--user-pool-id",
      POOL_ID,
      "--username",
      email,
      "--message-action",
      "SUPPRESS",
      "--user-attributes",
      `Name=email,Value=${email}`,
      "Name=email_verified,Value=true",
    ]);
    stderr.write(`Created user: ${email}\n`);
  }
  aws([
    "cognito-idp",
    "admin-set-user-password",
    "--user-pool-id",
    POOL_ID,
    "--username",
    email,
    "--password",
    password,
    "--permanent",
  ]);
  aws([
    "cognito-idp",
    "admin-add-user-to-group",
    "--user-pool-id",
    POOL_ID,
    "--username",
    email,
    "--group-name",
    group,
  ]);
  stderr.write(`Assigned group ${group}: ${email}\n`);
}

async function main() {
  const rl = createInterface({ input, output: stderr });
  try {
    for (const u of USERS) {
      const password = await promptPassword(rl, u.group);
      ensureUser(u.email, u.group, password);
    }
    stderr.write("Done. Three test users are ready (MFA optional, not enforced).\n");
  } finally {
    rl.close();
  }
}

main().catch((err) => {
  stderr.write(`Failed: ${err?.message || err}\n`);
  process.exit(1);
});
