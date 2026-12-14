#!/usr/bin/env node
/** API-level checks for MOCK_LIVE_SCENARIO against a managed mock process. */
import { spawn } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const KEY = "test";

async function api(base, p) {
  const res = await fetch(`${base}${p}`, {
    headers: {
      Authorization: `Bearer ${KEY}`,
      "X-Api-Key": KEY,
      Accept: "application/json",
    },
  });
  const text = await res.text();
  let json = null;
  try {
    json = text ? JSON.parse(text) : null;
  } catch {
    json = null;
  }
  return { status: res.status, ok: res.ok, json, text };
}

function start(scenario) {
  return new Promise((resolve, reject) => {
    const child = spawn("node", ["scripts/mock-live-server.mjs"], {
      cwd: root,
      env: {
        ...process.env,
        MOCK_LIVE_DATASET: "eval",
        MOCK_LIVE_SCENARIO: scenario,
        MOCK_LIVE_FORMAT: "ui",
        TRUSTORY_REQUEST_TIMEOUT_MS: "2000",
        PORT: "4011",
      },
      stdio: ["ignore", "pipe", "pipe"],
    });
    let buf = "";
    const onData = (c) => {
      buf += c.toString();
      if (buf.includes("mock live server on")) resolve({ child, base: "http://127.0.0.1:4011" });
    };
    child.stdout.on("data", onData);
    child.stderr.on("data", onData);
    setTimeout(() => reject(new Error(`timeout starting ${scenario}: ${buf}`)), 15000);
  });
}

async function stop(child) {
  if (!child) return;
  child.kill("SIGTERM");
  await new Promise((r) => setTimeout(r, 400));
  try {
    child.kill("SIGKILL");
  } catch {
    // ignore
  }
}

const rows = [];
function rec(step, status, reason) {
  rows.push({ step, status, reason });
  console.log(`${status}\t${step}\t${reason}`);
}

async function main() {
  // ok baseline
  let { child, base } = await start("ok");
  try {
    const health = await api(base, "/health");
    const cases = await api(base, "/cases");
    const flags = await api(base, "/cases/eval-01/flags");
    const audit = await api(base, "/audit");
    const ledger = await api(base, "/ledger/verify");
    if (
      health.ok &&
      cases.json?.length === 4 &&
      Array.isArray(flags.json) &&
      flags.json.length === 13 &&
      flags.json.every((f) => f.a?.excerpt && f.b?.excerpt) &&
      audit.ok &&
      ledger.ok
    ) {
      rec("api.ok", "PASS", "ok scenario: 4 cases, 13 attributed flags, audit and ledger/verify ok");
    } else {
      rec(
        "api.ok",
        "FAIL",
        `health=${health.ok} cases=${cases.json?.length} flags=${flags.json?.length} audit=${audit.status} ledger=${ledger.status}`
      );
    }
  } finally {
    await stop(child);
  }

  ({ child, base } = await start("error500"));
  try {
    const health = await api(base, "/health");
    const cases = await api(base, "/cases");
    if (health.ok && cases.status === 500 && cases.json?.error?.code === "upstream_error") {
      rec("api.error500", "PASS", "health ok; other routes return normalized 500 upstream_error");
    } else {
      rec("api.error500", "FAIL", `health=${health.ok} cases=${cases.status} body=${cases.text}`);
    }
  } finally {
    await stop(child);
  }

  ({ child, base } = await start("bad_flag"));
  try {
    const flags = await api(base, "/cases/eval-01/flags");
    const missing = !flags.json?.[0]?.b?.excerpt;
    if (flags.ok && missing) {
      rec("api.bad_flag", "PASS", "flags endpoint returns a flag with side b excerpt removed");
    } else {
      rec("api.bad_flag", "FAIL", `ok=${flags.ok} missingExcerpt=${missing}`);
    }
  } finally {
    await stop(child);
  }

  ({ child, base } = await start("quarantine"));
  try {
    const stmts = await api(base, "/cases/eval-01/statements");
    const first = stmts.json?.[0];
    if (
      first?.processingStatus === "quarantined" &&
      first?.scanResult === "infected"
    ) {
      rec("api.quarantine", "PASS", "first statement is quarantined/infected");
    } else {
      rec("api.quarantine", "FAIL", JSON.stringify(first));
    }
  } finally {
    await stop(child);
  }

  ({ child, base } = await start("down"));
  try {
    const health = await api(base, "/health");
    let closed = false;
    try {
      await fetch(`${base}/cases`, {
        headers: { Authorization: `Bearer ${KEY}`, "X-Api-Key": KEY },
        signal: AbortSignal.timeout(2000),
      });
    } catch {
      closed = true;
    }
    if (health.ok && closed) {
      rec("api.down", "PASS", "health works; other routes close the connection");
    } else {
      rec("api.down", "FAIL", `health=${health.ok} closed=${closed}`);
    }
  } finally {
    await stop(child);
  }

  ({ child, base } = await start("slow"));
  try {
    const t0 = Date.now();
    const health = await api(base, "/health");
    const healthMs = Date.now() - t0;
    const t1 = Date.now();
    await api(base, "/cases");
    const casesMs = Date.now() - t1;
    if (health.ok && healthMs < 1500 && casesMs >= 2500) {
      rec(
        "api.slow",
        "PASS",
        `health fast (${healthMs}ms); cases delayed (${casesMs}ms) beyond proxy timeout+1s`
      );
    } else {
      rec("api.slow", "FAIL", `healthMs=${healthMs} casesMs=${casesMs}`);
    }
  } finally {
    await stop(child);
  }

  console.log(JSON.stringify(rows, null, 2));
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
