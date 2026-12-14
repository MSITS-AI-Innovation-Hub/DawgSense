/**
 * Demo readiness preflight for presentations.
 * Reads .env.local / process env and checks live health + GET /cases schema.
 *
 * Invoked as `node scripts/preflight.mjs` (npm run preflight). No shebang:
 * Vitest transforms this module on import, and a #! line causes SyntaxError.
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "..");

function loadEnvFile(filePath, env) {
  if (!fs.existsSync(filePath)) return;
  const text = fs.readFileSync(filePath, "utf8");
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const eq = trimmed.indexOf("=");
    if (eq < 0) continue;
    const key = trimmed.slice(0, eq).trim();
    let value = trimmed.slice(eq + 1).trim();
    if (
      (value.startsWith('"') && value.endsWith('"')) ||
      (value.startsWith("'") && value.endsWith("'"))
    ) {
      value = value.slice(1, -1);
    }
    if (env[key] == null) env[key] = value;
  }
}

function looksLikeCaseList(json) {
  if (!Array.isArray(json)) return false;
  return json.every(
    (row) =>
      row &&
      typeof row === "object" &&
      typeof row.id === "string" &&
      typeof row.caseNumber === "string" &&
      typeof row.title === "string" &&
      typeof row.status === "string"
  );
}

/**
 * Run preflight checks. Returns { checks, exitCode, lines }.
 * @param {{ env?: NodeJS.ProcessEnv, fetchImpl?: typeof fetch, loadDotEnv?: boolean }} [options]
 */
export async function runPreflight(options = {}) {
  const env = { ...(options.env ?? process.env) };
  if (options.loadDotEnv !== false) {
    loadEnvFile(path.join(root, ".env.local"), env);
    loadEnvFile(path.join(root, ".env"), env);
  }
  const fetchImpl = options.fetchImpl ?? globalThis.fetch;

  const mode = env.TRUSTORY_DATA_MODE || "auto";
  const fallback = env.TRUSTORY_FALLBACK || "auto";
  const base = (env.TRUSTORY_API_BASE_URL || "").replace(/\/$/, "");
  const key = env.TRUSTORY_API_KEY || "";
  const timeoutMs = Number(env.TRUSTORY_REQUEST_TIMEOUT_MS || 15000);

  const checks = [];
  const lines = [];

  function pass(id, label, detail, latencyMs) {
    checks.push({ id, label, status: "pass", detail, latencyMs });
  }

  function fail(id, label, detail, latencyMs) {
    checks.push({ id, label, status: "fail", detail, latencyMs });
  }

  function skip(id, label, detail) {
    checks.push({ id, label, status: "skip", detail });
  }

  async function fetchJson(url, init) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    const started = Date.now();
    try {
      const res = await fetchImpl(url, { ...init, signal: controller.signal });
      const text = await res.text();
      let json = null;
      try {
        json = text ? JSON.parse(text) : null;
      } catch {
        json = null;
      }
      return { res, json, latencyMs: Date.now() - started };
    } finally {
      clearTimeout(timer);
    }
  }

  lines.push("TruStory demo readiness preflight");
  lines.push(`  TRUSTORY_DATA_MODE=${mode}`);
  lines.push(`  TRUSTORY_FALLBACK=${fallback}`);
  lines.push(`  backend=${base || "(none)"}`);
  lines.push("");

  const liveConfigured = Boolean(base && key) && mode !== "mock";

  if (!liveConfigured) {
    pass(
      "source",
      "Demo backup",
      mode === "mock"
        ? "DATA_MODE=mock (demo always)"
        : "Live not configured; app will use DEMO DATA"
    );
    skip(
      "health",
      "Live health",
      "Skipped (no TRUSTORY_API_BASE_URL / TRUSTORY_API_KEY)"
    );
    skip("read", "Live read", "Skipped");
    skip("schema", "Schema validation", "Skipped");
  } else {
    pass(
      "source",
      "Configuration",
      `Live candidate at ${new URL(base).host}; fallback=${fallback}`
    );

    const headers = {
      Accept: "application/json",
      Authorization: `Bearer ${key}`,
      "X-Api-Key": key,
    };

    try {
      const health = await fetchJson(`${base}/health`, { headers });
      if (health.res.ok) {
        pass("health", "Live health", "OK", health.latencyMs);
      } else {
        fail(
          "health",
          "Live health",
          `HTTP ${health.res.status}`,
          health.latencyMs
        );
      }
    } catch (err) {
      fail(
        "health",
        "Live health",
        err instanceof Error ? err.message : "Request failed"
      );
    }

    try {
      const read = await fetchJson(`${base}/cases`, { headers });
      if (!read.res.ok) {
        fail(
          "read",
          "Live read (GET /cases)",
          `HTTP ${read.res.status}`,
          read.latencyMs
        );
        fail("schema", "Schema validation", "Skipped (read failed)");
      } else if (!looksLikeCaseList(read.json)) {
        pass("read", "Live read (GET /cases)", "HTTP 200", read.latencyMs);
        fail(
          "schema",
          "Schema validation",
          "Response was not a Case[] shaped list"
        );
      } else {
        pass(
          "read",
          "Live read (GET /cases)",
          `${read.json.length} cases`,
          read.latencyMs
        );
        pass("schema", "Schema validation", "Case list shape OK");
      }
    } catch (err) {
      fail(
        "read",
        "Live read (GET /cases)",
        err instanceof Error ? err.message : "Request failed"
      );
      fail("schema", "Schema validation", "Skipped (read failed)");
    }
  }

  lines.push("Checks:");
  for (const c of checks) {
    const mark =
      c.status === "pass" ? "PASS" : c.status === "skip" ? "SKIP" : "FAIL";
    const latency = c.latencyMs != null ? ` [${c.latencyMs} ms]` : "";
    lines.push(`  [${mark}] ${c.label}: ${c.detail}${latency}`);
  }

  const blocking = checks.filter((c) => c.id !== "source" && c.status === "fail");
  lines.push("");
  lines.push(
    "Demo backup: READY (UI can run on DEMO DATA even if live fails)."
  );

  let exitCode = 0;
  if (blocking.length === 0 && liveConfigured) {
    lines.push("Live path: READY");
    exitCode = 0;
  } else if (!liveConfigured) {
    lines.push("Live path: not configured (OK for demo-only presentations).");
    exitCode = 0;
  } else {
    lines.push(
      "Live path: NOT READY (fix TRUSTORY_FALLBACK or start mock:live)."
    );
    exitCode = 1;
  }

  return { checks, exitCode, lines, liveConfigured };
}

async function main() {
  const result = await runPreflight();
  for (const line of result.lines) console.log(line);
  process.exit(result.exitCode);
}

const isDirectRun =
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isDirectRun) {
  void main();
}
