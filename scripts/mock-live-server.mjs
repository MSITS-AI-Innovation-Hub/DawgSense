#!/usr/bin/env node
/**
 * Local mock TruStory backend (proposed contract) on port 4010.
 * Usage: npm run mock:live
 * Flags via query/body or env:
 *   TRUSTORY_MOCK_INFECTED=1  next upload quarantined
 *   TRUSTORY_MOCK_RANDOM_FAIL=1  analyze fails randomly (~30%)
 *   MOCK_LIVE_DATASET=harbor|eval  (default harbor)
 *   MOCK_LIVE_FORMAT=ui|raw  (default ui; raw returns Transcribe/Bedrock shapes)
 *   MOCK_LIVE_SCENARIO=ok|slow|error500|bad_flag|quarantine|down  (default ok)
 */
import http from "node:http";
import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "..");
const PORT = Number(process.env.PORT || 4010);
const API_KEY = process.env.TRUSTORY_MOCK_API_KEY || "test";
const DATASET = String(process.env.MOCK_LIVE_DATASET || "harbor").toLowerCase();
const FORMAT = String(process.env.MOCK_LIVE_FORMAT || "ui").toLowerCase();
const SCENARIO = String(process.env.MOCK_LIVE_SCENARIO || "ok").toLowerCase();
const EVAL_DIR = path.join(root, "fixtures", "eval-live");
const PROXY_TIMEOUT_MS = (() => {
  const parsed = Number.parseInt(
    String(process.env.TRUSTORY_REQUEST_TIMEOUT_MS || "15000"),
    10
  );
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 15000;
})();
const SLOW_DELAY_MS = PROXY_TIMEOUT_MS + 1000;

const transcribe = JSON.parse(
  readFileSync(path.join(root, "fixtures/transcribe-harbor-street.json"), "utf8")
);
const bedrock = JSON.parse(
  readFileSync(path.join(root, "fixtures/bedrock-claims-flags.json"), "utf8")
);
const evidenceSeed = JSON.parse(
  readFileSync(path.join(root, "fixtures/evidence-record.json"), "utf8")
);

function readJson(filePath) {
  return JSON.parse(readFileSync(filePath, "utf8"));
}

function loadEvalBundle() {
  if (DATASET !== "eval") return null;
  if (!existsSync(path.join(EVAL_DIR, "cases.json"))) {
    throw new Error(
      "MOCK_LIVE_DATASET=eval requires fixtures/eval-live (run npm run fixtures:eval)."
    );
  }
  const cases = readJson(path.join(EVAL_DIR, "cases.json"));
  const statements = readJson(path.join(EVAL_DIR, "statements.json"));
  const byCase = {
    claims: new Map(),
    flags: new Map(),
  };
  for (const c of cases) {
    const suffix = FORMAT === "raw" ? "bedrock" : "ui";
    byCase.claims.set(
      c.id,
      readJson(path.join(EVAL_DIR, `claims.${c.id}.${suffix}.json`))
    );
    byCase.flags.set(
      c.id,
      readJson(path.join(EVAL_DIR, `flags.${c.id}.${suffix}.json`))
    );
  }
  const transcripts = new Map();
  const evidence = new Map();
  for (const st of statements) {
    const uiPath = path.join(EVAL_DIR, "transcripts", `${st.id}.ui.json`);
    const trPath = path.join(
      EVAL_DIR,
      "transcripts",
      `${st.id}.transcribe.json`
    );
    if (FORMAT === "raw" && st.kind === "video" && existsSync(trPath)) {
      transcripts.set(st.id, readJson(trPath));
    } else if (existsSync(uiPath)) {
      transcripts.set(st.id, readJson(uiPath));
    }
    const evPath = path.join(EVAL_DIR, `evidence.${st.id}.json`);
    if (existsSync(evPath)) evidence.set(st.id, readJson(evPath));
  }
  return { cases, statements, byCase, transcripts, evidence };
}

const evalBundle = loadEvalBundle();

const state = {
  cases: [],
  statements: [],
  segments: [],
  claims: [],
  flags: [],
  audit: [],
  pipeline: new Map(),
  evidence: new Map(),
  status: new Map(),
  uploads: new Map(),
  infectNext: process.env.TRUSTORY_MOCK_INFECTED === "1",
  randomFail: process.env.TRUSTORY_MOCK_RANDOM_FAIL === "1",
  user: { id: "live-user", name: "Investigator", role: "investigator" },
};

function applyQuarantineScenario() {
  if (SCENARIO !== "quarantine") return;
  if (evalBundle) {
    const firstCase = evalBundle.cases[0];
    if (!firstCase) return;
    const firstStmt = evalBundle.statements.find(
      (s) => s.caseId === firstCase.id
    );
    if (!firstStmt) return;
    firstStmt.processingStatus = "quarantined";
    firstStmt.scanResult = "infected";
    return;
  }
  const caseId = "case-quarantine";
  const statementId = "STM-001";
  state.cases.push({
    id: caseId,
    caseNumber: "MBI-QUAR",
    title: "Quarantine scenario case",
    status: "draft",
    createdAt: now(),
    updatedAt: now(),
    statementIds: [statementId],
    summary: {
      consistent: 0,
      potentialContradiction: 0,
      unrelated: 0,
      needsReview: 0,
    },
  });
  state.statements.push({
    id: statementId,
    caseId,
    kind: "video",
    title: "Infected upload",
    speakerLabel: "Speaker",
    role: "other",
    fileName: "infected.mp4",
    fileSizeBytes: 1024,
    uploadedAt: now(),
    uploadedBy: state.user.name,
    processingStatus: "quarantined",
    scanResult: "infected",
    evidenceSource: "backend",
  });
}

function corruptFlagsPayload(payload) {
  if (SCENARIO !== "bad_flag") return payload;
  const asList = Array.isArray(payload);
  let list = asList
    ? payload.map((f) => structuredClone(f))
    : Array.isArray(payload?.flags)
      ? payload.flags.map((f) => structuredClone(f))
      : [];
  if (list.length === 0) {
    list = [
      structuredClone({
        ...bedrock.flags[0],
        id: "flg-bad",
        caseId: state.cases[0]?.id || "case-x",
        reviewStatus: "open",
      }),
    ];
  }
  if (list[0]?.b) {
    delete list[0].b.excerpt;
    delete list[0].b.text;
  }
  return asList ? list : { ...(payload || {}), flags: list };
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function now() {
  return new Date().toISOString();
}

function allAuditEvents() {
  if (evalBundle) return [];
  return state.audit;
}

function ledgerVerifyPayload(caseId) {
  const events = caseId
    ? allAuditEvents().filter((e) => e.caseId === caseId)
    : allAuditEvents();
  return {
    caseId: caseId || undefined,
    eventCount: events.length,
    headHash: events[events.length - 1]?.hash ?? "0".repeat(64),
    verifiedAt: now(),
    ok: true,
  };
}

applyQuarantineScenario();

function uid(prefix) {
  return `${prefix}-${Math.random().toString(36).slice(2, 9)}`;
}

function json(res, status, body) {
  const payload = JSON.stringify(body);
  res.writeHead(status, {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Api-Key",
    "Access-Control-Allow-Methods": "GET,POST,PATCH,PUT,OPTIONS",
  });
  res.end(payload);
}

function err(res, status, code, message) {
  json(res, status, { error: { code, message } });
}

function checkKey(req, res) {
  const auth = req.headers.authorization || "";
  const headerKey = req.headers["x-api-key"];
  const bearer = auth.startsWith("Bearer ") ? auth.slice(7) : "";
  const key = headerKey || bearer;
  if (key !== API_KEY) {
    err(res, 401, "unauthorized", "Invalid API key.");
    return false;
  }
  return true;
}

function readBody(req) {
  return new Promise((resolve) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf8");
      if (!raw) return resolve(null);
      try {
        resolve(JSON.parse(raw));
      } catch {
        resolve(raw);
      }
    });
  });
}

function pipelineTemplate() {
  return [
    { key: "upload", label: "Upload received", status: "done", progress: 100 },
    { key: "malware_scan", label: "Malware scan", status: "pending", progress: 0 },
    { key: "hash_and_lock", label: "Hash and Object Lock", status: "pending", progress: 0 },
    { key: "audio_extraction", label: "Audio extraction", status: "pending", progress: 0 },
    { key: "transcription", label: "Transcription", status: "pending", progress: 0, jobIds: {} },
    { key: "diarization", label: "Speaker diarization", status: "pending", progress: 0 },
    { key: "claim_extraction", label: "Claim extraction", status: "pending", progress: 0 },
    { key: "semantic_retrieval", label: "Semantic retrieval", status: "pending", progress: 0 },
    { key: "comparison", label: "Statement comparison", status: "pending", progress: 0 },
    { key: "report", label: "Advisory report", status: "pending", progress: 0 },
    { key: "integrity_seal", label: "Integrity seal", status: "pending", progress: 0 },
  ];
}

function appendAudit(caseId, action, target, detail) {
  const prev = state.audit.filter((e) => e.caseId === caseId);
  const seq = prev.length + 1;
  const event = {
    id: uid("aud"),
    caseId,
    timestamp: now(),
    actor: state.user.name,
    action,
    target,
    detail,
    seq,
    prevHash: prev[prev.length - 1]?.hash || "0".repeat(64),
    hash: `${seq.toString(16).padStart(8, "0")}${"a".repeat(56)}`,
  };
  state.audit.push(event);
  return event;
}

function seedResults(caseId) {
  if (state.flags.some((f) => f.caseId === caseId)) return;
  const stmts = state.statements.filter((s) => s.caseId === caseId);
  stmts.forEach((st, idx) => {
    const templateId = `STM-00${Math.min(idx + 1, 3)}`;
    // Attach adapted-style segments from fixture for first statement.
    if (idx === 0) {
      state.segments.push({
        id: `${st.id}-seg-0`,
        statementId: st.id,
        startSec: 0,
        endSec: 4.2,
        speaker: "Speaker 1",
        text: "I was at Harbor Street around nine.",
        confidence: 0.97,
      });
      state.segments.push({
        id: `${st.id}-seg-1`,
        statementId: st.id,
        startSec: 4.5,
        endSec: 8.8,
        speaker: "Speaker 2",
        text: "I saw [PII] near the corner store.",
        confidence: 0.96,
      });
    } else {
      state.segments.push({
        id: `${st.id}-seg-0`,
        statementId: st.id,
        startSec: 12,
        endSec: 18,
        speaker: "Speaker 1",
        text: "He said he stayed on River Avenue until ten.",
        confidence: 0.9,
      });
    }
    void templateId;
  });

  if (stmts.length >= 2) {
    const a = stmts[0];
    const b = stmts[1];
    state.claims.push(
      {
        id: uid("clm"),
        statementId: a.id,
        segmentId: `${a.id}-seg-0`,
        category: "location",
        text: "I was at Harbor Street around nine.",
        normalized: "harbor street ~21:00",
        startSec: 0,
      },
      {
        id: uid("clm"),
        statementId: b.id,
        segmentId: `${b.id}-seg-0`,
        category: "location",
        text: "He said he stayed on River Avenue until ten.",
        normalized: "river avenue ~22:00",
        startSec: 12,
      }
    );
    state.flags.push({
      ...bedrock.flags[0],
      id: uid("flg"),
      caseId,
      a: {
        ...bedrock.flags[0].a,
        statementId: a.id,
        segmentId: `${a.id}-seg-0`,
      },
      b: {
        ...bedrock.flags[0].b,
        statementId: b.id,
        segmentId: `${b.id}-seg-0`,
      },
      reviewStatus: "open",
    });
  }
}

function startPipeline(caseId, { fail = false } = {}) {
  const stages = pipelineTemplate();
  state.pipeline.set(caseId, stages);
  const c = state.cases.find((x) => x.id === caseId);
  if (c) {
    c.status = "processing";
    c.updatedAt = now();
  }
  let tick = 0;
  const shouldFail = fail || (state.randomFail && Math.random() < 0.3);
  const timer = setInterval(() => {
    tick += 1;
    const current = state.pipeline.get(caseId);
    if (!current) {
      clearInterval(timer);
      return;
    }
    const idx = Math.min(current.length - 1, tick);
    const next = current.map((stage, i) => {
      if (i < idx) {
        return {
          ...stage,
          status: "done",
          progress: 100,
          jobIds:
            stage.key === "transcription"
              ? { transcribe: uid("tr") }
              : stage.jobIds,
          detail:
            stage.key === "malware_scan"
              ? "Scan clean"
              : stage.key === "hash_and_lock"
                ? "SHA-256 sealed"
                : stage.detail,
        };
      }
      if (i === idx) {
        return {
          ...stage,
          status: "running",
          progress: Math.min(100, tick * 15),
          jobIds:
            stage.key === "transcription"
              ? { transcribe: uid("tr") }
              : stage.jobIds,
        };
      }
      return stage;
    });

    if (shouldFail && idx >= 5) {
      const failed = next.map((stage, i) => {
        if (i < 5) return { ...stage, status: "done", progress: 100 };
        if (i === 5) {
          return {
            ...stage,
            status: "failed",
            progress: 40,
            detail: "Processing failed and was sent for review",
          };
        }
        return { ...stage, status: "pending", progress: 0 };
      });
      state.pipeline.set(caseId, failed);
      if (c) c.status = "failed";
      for (const st of state.statements.filter((s) => s.caseId === caseId)) {
        if (st.processingStatus !== "quarantined") st.processingStatus = "failed";
      }
      appendAudit(
        caseId,
        "processing_completed",
        caseId,
        "Processing failed and was sent for review"
      );
      clearInterval(timer);
      return;
    }

    if (tick >= current.length) {
      const done = next.map((s) => ({ ...s, status: "done", progress: 100 }));
      state.pipeline.set(caseId, done);
      if (c) {
        c.status = "ready";
        c.updatedAt = now();
        c.summary = {
          consistent: 0,
          potentialContradiction: state.flags.filter((f) => f.caseId === caseId)
            .length,
          unrelated: 0,
          needsReview: state.flags.filter(
            (f) => f.caseId === caseId && f.reviewStatus === "open"
          ).length,
        };
      }
      for (const st of state.statements.filter((s) => s.caseId === caseId)) {
        if (st.processingStatus !== "quarantined") {
          st.processingStatus = "ready";
          st.transcriptionConfidence = 0.94;
        }
      }
      seedResults(caseId);
      appendAudit(caseId, "processing_completed", caseId, "Pipeline finished");
      clearInterval(timer);
      return;
    }

    state.pipeline.set(caseId, next);
  }, 1200);
}

function scheduleScan(statement) {
  state.status.set(statement.id, {
    statementId: statement.id,
    processingStatus: "scanning",
    scanResult: "pending",
  });
  setTimeout(() => {
    if (statement._infected) {
      statement.processingStatus = "quarantined";
      statement.scanResult = "infected";
      state.status.set(statement.id, {
        statementId: statement.id,
        processingStatus: "quarantined",
        scanResult: "infected",
        error: "File isolated. It cannot be analyzed.",
      });
      return;
    }
    statement.processingStatus = "queued";
    statement.scanResult = "clean";
    statement.sha256 = evidenceSeed.sha256.replace(/e3b0/, uid("h").slice(0, 4));
    statement.hashedAt = now();
    statement.versionId = uid("ver");
    statement.objectKey = `ingest/${statement.caseId}/${statement.fileName}`;
    statement.objectLockRetainUntil = evidenceSeed.object_lock_retain_until;
    statement.kmsSignaturePresent = true;
    statement.signatureVerified = true;
    statement.evidenceSource = "backend";
    state.evidence.set(statement.id, {
      object_key: statement.objectKey,
      version_id: statement.versionId,
      statement_id: statement.id,
      sha256: statement.sha256,
      object_lock_retain_until: statement.objectLockRetainUntil,
      scan_result: "clean",
      kms_signature: "AQICAHjxampleKmsSignaturePayloadNotReal000",
      signature_verified: true,
      hashed_at: statement.hashedAt,
    });
    state.status.set(statement.id, {
      statementId: statement.id,
      processingStatus: "queued",
      scanResult: "clean",
    });
  }, 800);
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url || "/", `http://localhost:${PORT}`);
  const method = req.method || "GET";

  if (method === "OPTIONS") {
    res.writeHead(204, {
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Api-Key",
      "Access-Control-Allow-Methods": "GET,POST,PATCH,PUT,OPTIONS",
    });
    res.end();
    return;
  }

  // Fake S3 PUT target
  if (method === "PUT" && url.pathname.startsWith("/fake-s3/")) {
    await readBody(req);
    const uploadId = url.pathname.slice("/fake-s3/".length);
    state.uploads.set(uploadId, { receivedAt: now() });
    res.writeHead(200, { "Access-Control-Allow-Origin": "*" });
    res.end();
    return;
  }

  const pathName = url.pathname.replace(/^\/+/, "");

  if (pathName === "health" && method === "GET") {
    // Health can be called with key; still require key for consistency.
    if (!checkKey(req, res)) return;
    return json(res, 200, {
      ok: true,
      service: "trustory-mock-live",
      version: "0.1.0",
      scenario: SCENARIO,
    });
  }

  // Failure scenarios apply to every route except /health.
  if (SCENARIO === "down") {
    req.socket.destroy();
    return;
  }
  if (SCENARIO === "error500") {
    return err(
      res,
      500,
      "upstream_error",
      "Upstream request failed."
    );
  }
  if (SCENARIO === "slow") {
    await sleep(SLOW_DELAY_MS);
  }

  if (!checkKey(req, res)) return;

  if (pathName === "audit" && method === "GET") {
    return json(res, 200, allAuditEvents());
  }

  if (pathName === "ledger/verify" && method === "POST") {
    await readBody(req);
    return json(res, 200, ledgerVerifyPayload());
  }

  const ledgerCaseVerify = /^cases\/([^/]+)\/ledger\/verify$/.exec(pathName);
  if (ledgerCaseVerify && method === "POST") {
    await readBody(req);
    return json(res, 200, ledgerVerifyPayload(ledgerCaseVerify[1]));
  }

  // ---- eval dataset (fixtures/eval-live) ---------------------------------
  if (evalBundle) {
    if (pathName === "metrics" && method === "GET") {
      const metricsPath = path.join(root, "eval/results-sim/metrics.json");
      const reportPath = path.join(root, "eval/results-sim/report.json");
      try {
        const metrics = JSON.parse(readFileSync(metricsPath, "utf8"));
        let dataset =
          typeof metrics.dataset === "string" && metrics.dataset
            ? metrics.dataset
            : "synthetic evaluation set";
        try {
          const report = JSON.parse(readFileSync(reportPath, "utf8"));
          if (!metrics.dataset && typeof report.dataset === "string" && report.dataset) {
            dataset = report.dataset;
          }
        } catch {
          // report.json optional when metrics.json exists
        }
        return json(res, 200, {
          ...metrics,
          source: metrics.source ?? "simulated",
          dataset,
        });
      } catch {
        return json(res, 200, {
          transcriptionAccuracy: 1,
          diarizationErrorRate: 0,
          precision: 1,
          recall: 1,
          f1: 1,
          falseFlags: 0,
          missedInconsistencies: 0,
          attributionCoverage: 1,
          source: "placeholder",
          dataset: "eval-live perfect fixtures",
        });
      }
    }

    if (pathName === "me" && method === "GET") {
      return json(res, 200, state.user);
    }
    if (pathName === "me" && method === "PATCH") {
      const body = await readBody(req);
      if (body?.role) state.user.role = body.role;
      return json(res, 200, state.user);
    }

    if (pathName === "cases" && method === "GET") {
      return json(res, 200, evalBundle.cases);
    }

    const evalCaseMatch = /^cases\/([^/]+)$/.exec(pathName);
    if (evalCaseMatch && method === "GET") {
      const c = evalBundle.cases.find((x) => x.id === evalCaseMatch[1]);
      if (!c) return err(res, 404, "not_found", "Case not found");
      return json(res, 200, c);
    }

    const evalStmtsMatch = /^cases\/([^/]+)\/statements$/.exec(pathName);
    if (evalStmtsMatch && method === "GET") {
      return json(
        res,
        200,
        evalBundle.statements.filter((s) => s.caseId === evalStmtsMatch[1])
      );
    }

    const evalClaimsMatch = /^cases\/([^/]+)\/claims$/.exec(pathName);
    if (evalClaimsMatch && method === "GET") {
      const payload = evalBundle.byCase.claims.get(evalClaimsMatch[1]);
      if (!payload) return err(res, 404, "not_found", "Claims not found");
      return json(res, 200, payload);
    }

    const evalFlagsMatch = /^cases\/([^/]+)\/flags$/.exec(pathName);
    if (evalFlagsMatch && method === "GET") {
      const payload = evalBundle.byCase.flags.get(evalFlagsMatch[1]);
      if (!payload) return err(res, 404, "not_found", "Flags not found");
      return json(res, 200, corruptFlagsPayload(payload));
    }

    const evalPipelineMatch = /^cases\/([^/]+)\/pipeline$/.exec(pathName);
    if (evalPipelineMatch && method === "GET") {
      const stages = pipelineTemplate().map((s) => ({
        ...s,
        status: "done",
        progress: 100,
      }));
      return json(res, 200, stages);
    }

    const evalAuditMatch = /^cases\/([^/]+)\/audit$/.exec(pathName);
    if (evalAuditMatch && method === "GET") {
      return json(res, 200, []);
    }
    if (evalAuditMatch && method === "POST") {
      const body = await readBody(req);
      return json(res, 200, {
        id: uid("aud"),
        caseId: evalAuditMatch[1],
        timestamp: now(),
        actor: state.user.name,
        action: body?.action || "flag_note",
        target: evalAuditMatch[1],
        detail: body?.detail || "Audit event",
        seq: 1,
        prevHash: "0".repeat(64),
        hash: "a".repeat(64),
      });
    }

    const evalReportMatch = /^cases\/([^/]+)\/report$/.exec(pathName);
    if (evalReportMatch && method === "POST") {
      const c = evalBundle.cases.find((x) => x.id === evalReportMatch[1]);
      if (!c) return err(res, 404, "not_found", "Case not found");
      const flags = evalBundle.byCase.flags.get(c.id);
      const flagCount = Array.isArray(flags)
        ? flags.length
        : Array.isArray(flags?.flags)
          ? flags.flags.length
          : 0;
      return json(res, 200, {
        caseId: c.id,
        generatedAt: now(),
        title: `Advisory report: Case ${c.caseNumber}`,
        flagCount,
        advisoryNotice:
          "Advisory only. AI output requires human investigator review. Not a credibility or legal determination.",
      });
    }

    const evalTranscriptMatch = /^statements\/([^/]+)\/transcript$/.exec(
      pathName
    );
    if (evalTranscriptMatch && method === "GET") {
      const payload = evalBundle.transcripts.get(evalTranscriptMatch[1]);
      if (!payload) return err(res, 404, "not_found", "Transcript not found");
      return json(res, 200, payload);
    }

    const evalEvidenceMatch = /^statements\/([^/]+)\/evidence$/.exec(pathName);
    if (evalEvidenceMatch && method === "GET") {
      const payload = evalBundle.evidence.get(evalEvidenceMatch[1]);
      if (!payload) return err(res, 404, "not_found", "Evidence not found");
      return json(res, 200, payload);
    }

    const evalStatusMatch = /^statements\/([^/]+)\/status$/.exec(pathName);
    if (evalStatusMatch && method === "GET") {
      const st = evalBundle.statements.find(
        (s) => s.id === evalStatusMatch[1]
      );
      if (!st) return err(res, 404, "not_found", "Statement not found");
      return json(res, 200, {
        statementId: st.id,
        processingStatus: st.processingStatus,
        scanResult: st.scanResult,
      });
    }

    return err(res, 404, "not_found", `No handler for ${method} /${pathName}`);
  }

  if (pathName === "metrics" && method === "GET") {
    const metricsPath = path.join(root, "eval/results-sim/metrics.json");
    const reportPath = path.join(root, "eval/results-sim/report.json");
    try {
      const metrics = JSON.parse(readFileSync(metricsPath, "utf8"));
      let dataset =
        typeof metrics.dataset === "string" && metrics.dataset
          ? metrics.dataset
          : "synthetic evaluation set";
      try {
        const report = JSON.parse(readFileSync(reportPath, "utf8"));
        if (!metrics.dataset && typeof report.dataset === "string" && report.dataset) {
          dataset = report.dataset;
        }
      } catch {
        // report.json optional when metrics.json exists
      }
      return json(res, 200, {
        ...metrics,
        source: metrics.source ?? "simulated",
        dataset,
      });
    } catch {
      return json(res, 200, {
        transcriptionAccuracy: 0.91,
        diarizationErrorRate: 0.08,
        precision: 0.84,
        recall: 0.79,
        f1: 0.81,
        falseFlags: 2,
        missedInconsistencies: 1,
        attributionCoverage: 1,
        source: "placeholder",
      });
    }
  }

  if (pathName === "me" && method === "GET") {
    return json(res, 200, state.user);
  }

  if (pathName === "me" && method === "PATCH") {
    const body = await readBody(req);
    if (body?.role) state.user.role = body.role;
    return json(res, 200, state.user);
  }

  if (pathName === "cases" && method === "GET") {
    return json(res, 200, state.cases);
  }

  if (pathName === "cases" && method === "POST") {
    const body = await readBody(req);
    const created = {
      id: uid("case"),
      caseNumber: body?.caseNumber || "MBI-0000",
      title: body?.title || "Untitled",
      description: body?.description,
      status: "draft",
      createdAt: now(),
      updatedAt: now(),
      statementIds: [],
      summary: {
        consistent: 0,
        potentialContradiction: 0,
        unrelated: 0,
        needsReview: 0,
      },
    };
    state.cases.unshift(created);
    appendAudit(created.id, "upload", created.id, `Created case ${created.caseNumber}`);
    return json(res, 201, created);
  }

  const caseMatch = /^cases\/([^/]+)$/.exec(pathName);
  if (caseMatch && method === "GET") {
    const c = state.cases.find((x) => x.id === caseMatch[1]);
    if (!c) return err(res, 404, "not_found", "Case not found");
    return json(res, 200, c);
  }

  const uploadsMatch = /^cases\/([^/]+)\/uploads$/.exec(pathName);
  if (uploadsMatch && method === "POST") {
    const caseId = uploadsMatch[1];
    const c = state.cases.find((x) => x.id === caseId);
    if (!c) return err(res, 404, "not_found", "Case not found");
    const body = await readBody(req);
    const infected = state.infectNext || url.searchParams.get("infected") === "1";
    if (state.infectNext) state.infectNext = false;
    const statement = {
      id: `STM-${String(c.statementIds.length + 1).padStart(3, "0")}`,
      caseId,
      kind: body?.kind || "video",
      title: body?.title || body?.fileName || "Upload",
      speakerLabel: body?.speakerLabel || "Speaker",
      role: body?.role || "other",
      fileName: body?.fileName || "upload.bin",
      fileSizeBytes: body?.fileSizeBytes || 0,
      durationSec: body?.durationSec,
      uploadedAt: now(),
      uploadedBy: state.user.name,
      processingStatus: "scanning",
      scanResult: "pending",
      evidenceSource: "backend",
      _infected: infected,
    };
    state.statements.push(statement);
    c.statementIds.push(statement.id);
    c.updatedAt = now();
    const evidenceId = uid("ev");
    const uploadUrl = `http://localhost:${PORT}/fake-s3/${evidenceId}`;
    appendAudit(caseId, "upload", statement.id, `Upload initiated for ${statement.fileName}`);
    scheduleScan(statement);
    return json(res, 200, { uploadUrl, evidenceId, statement });
  }

  const stmtsMatch = /^cases\/([^/]+)\/statements$/.exec(pathName);
  if (stmtsMatch && method === "GET") {
    return json(
      res,
      200,
      state.statements
        .filter((s) => s.caseId === stmtsMatch[1])
        .map((s) => {
          const { _infected, ...rest } = s;
          void _infected;
          return rest;
        })
    );
  }

  const analyzeMatch = /^cases\/([^/]+)\/analyze$/.exec(pathName);
  if (analyzeMatch && method === "POST") {
    const caseId = analyzeMatch[1];
    const body = await readBody(req);
    const jobId = uid("job");
    appendAudit(caseId, "processing_started", caseId, `Analysis job ${jobId} started`);
    startPipeline(caseId, { fail: Boolean(body?.fail) });
    return json(res, 200, { jobId });
  }

  const pipelineMatch = /^cases\/([^/]+)\/pipeline$/.exec(pathName);
  if (pipelineMatch && method === "GET") {
    return json(res, 200, state.pipeline.get(pipelineMatch[1]) || pipelineTemplate());
  }

  const claimsMatch = /^cases\/([^/]+)\/claims$/.exec(pathName);
  if (claimsMatch && method === "GET") {
    const ids = new Set(
      state.statements.filter((s) => s.caseId === claimsMatch[1]).map((s) => s.id)
    );
    return json(
      res,
      200,
      state.claims.filter((c) => ids.has(c.statementId))
    );
  }

  const flagsMatch = /^cases\/([^/]+)\/flags$/.exec(pathName);
  if (flagsMatch && method === "GET") {
    return json(
      res,
      200,
      corruptFlagsPayload(
        state.flags.filter((f) => f.caseId === flagsMatch[1])
      )
    );
  }

  const auditMatch = /^cases\/([^/]+)\/audit$/.exec(pathName);
  if (auditMatch && method === "GET") {
    return json(
      res,
      200,
      state.audit.filter((e) => e.caseId === auditMatch[1])
    );
  }
  if (auditMatch && method === "POST") {
    const body = await readBody(req);
    const event = appendAudit(
      auditMatch[1],
      body?.action || "flag_note",
      auditMatch[1],
      body?.detail || "Audit event"
    );
    return json(res, 200, event);
  }

  const reportMatch = /^cases\/([^/]+)\/report$/.exec(pathName);
  if (reportMatch && method === "POST") {
    const c = state.cases.find((x) => x.id === reportMatch[1]);
    if (!c) return err(res, 404, "not_found", "Case not found");
    appendAudit(c.id, "report_generated", c.id, `Generated advisory report for ${c.caseNumber}`);
    return json(res, 200, {
      caseId: c.id,
      generatedAt: now(),
      title: `Advisory report: Case ${c.caseNumber}`,
      flagCount: state.flags.filter((f) => f.caseId === c.id).length,
      advisoryNotice:
        "Advisory only. AI output requires human investigator review. Not a credibility or legal determination.",
    });
  }

  const statusMatch = /^statements\/([^/]+)\/status$/.exec(pathName);
  if (statusMatch && method === "GET") {
    const st = state.status.get(statusMatch[1]);
    if (!st) return err(res, 404, "not_found", "Statement not found");
    return json(res, 200, st);
  }

  const transcriptMatch = /^statements\/([^/]+)\/transcript$/.exec(pathName);
  if (transcriptMatch && method === "GET") {
    const segs = state.segments.filter((s) => s.statementId === transcriptMatch[1]);
    if (segs.length > 0) return json(res, 200, segs);
    return json(res, 200, transcribe);
  }

  const evidenceMatch = /^statements\/([^/]+)\/evidence$/.exec(pathName);
  if (evidenceMatch && method === "GET") {
    const ev = state.evidence.get(evidenceMatch[1]);
    if (!ev) return err(res, 404, "not_found", "Evidence not found");
    return json(res, 200, ev);
  }

  const segmentMatch = /^segments\/([^/]+)$/.exec(pathName);
  if (segmentMatch && method === "PATCH") {
    const body = await readBody(req);
    const seg = state.segments.find((s) => s.id === segmentMatch[1]);
    if (!seg) return err(res, 404, "not_found", "Segment not found");
    if (body?.text != null) {
      if (!seg.edited) seg.originalText = seg.text;
      seg.text = body.text;
      seg.edited = body.edited !== false;
    }
    if (body?.speaker != null) seg.speaker = body.speaker;
    if (body?.edited === false) {
      seg.text = seg.originalText ?? seg.text;
      seg.edited = false;
      delete seg.originalText;
    }
    return json(res, 200, seg);
  }

  const flagPatch = /^flags\/([^/]+)$/.exec(pathName);
  if (flagPatch && method === "PATCH") {
    const body = await readBody(req);
    const flag = state.flags.find((f) => f.id === flagPatch[1]);
    if (!flag) return err(res, 404, "not_found", "Flag not found");
    if (body?.reviewStatus) flag.reviewStatus = body.reviewStatus;
    if (body?.reviewerNote != null) flag.reviewerNote = body.reviewerNote;
    return json(res, 200, flag);
  }

  // Demo control: enable infected next upload
  if (pathName === "demo/infect-next" && method === "POST") {
    state.infectNext = true;
    return json(res, 200, { ok: true });
  }

  return err(res, 404, "not_found", `No handler for ${method} /${pathName}`);
});

server.listen(PORT, () => {
  console.log(`TruStory mock live server on http://localhost:${PORT}`);
  console.log(`API key: ${API_KEY}`);
  console.log(`DATASET=${DATASET} FORMAT=${FORMAT} SCENARIO=${SCENARIO}`);
  if (SCENARIO === "slow") {
    console.log(`Slow delay: ${SLOW_DELAY_MS} ms (timeout ${PROXY_TIMEOUT_MS} + 1000)`);
  }
  console.log("Set TRUSTORY_API_BASE_URL and TRUSTORY_API_KEY, TRUSTORY_DATA_MODE=live");
});
