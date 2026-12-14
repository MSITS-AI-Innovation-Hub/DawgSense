#!/usr/bin/env node
/**
 * Build fixtures/eval-live from eval/dataset gold cases.
 * Perfect synthetic outputs for testing the live path. Not model results.
 */
import { createHash } from "node:crypto";
import {
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  writeFileSync,
} from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "..");
const goldDir = path.join(root, "eval", "dataset");
const outDir = path.join(root, "fixtures", "eval-live");

const CONFIDENCE = 0.97;
const FLAG_CONFIDENCE = 0.9;
const FIXED_AT = "2026-11-30T12:00:00.000Z";
const RETAIN_UNTIL = "2027-11-30T00:00:00.000Z";
const KMS_SIG = "AQICAHjxampleKmsSignaturePayloadNotReal000";

function sha256Hex(text) {
  return createHash("sha256").update(String(text), "utf8").digest("hex");
}

function fmtTime(sec) {
  return Number(sec).toFixed(2);
}

function loadGoldCases() {
  return readdirSync(goldDir)
    .filter((name) => /^eval-\d+\.json$/.test(name))
    .sort()
    .map((name) =>
      JSON.parse(readFileSync(path.join(goldDir, name), "utf8"))
    );
}

/** Split segment text into Transcribe pronunciation + punctuation items. */
function tokenizeForTranscribe(text) {
  const parts = [];
  for (const raw of text.trim().split(/\s+/).filter(Boolean)) {
    let word = raw;
    const trailing = [];
    while (word.length > 0 && /[.,!?;:]$/.test(word)) {
      trailing.unshift(word[word.length - 1]);
      word = word.slice(0, -1);
    }
    if (word) parts.push({ type: "pronunciation", content: word });
    for (const p of trailing) {
      parts.push({ type: "punctuation", content: p });
    }
  }
  return parts;
}

function speakerToSpk(speaker) {
  if (speaker === "Speaker 1") return "spk_0";
  if (speaker === "Speaker 2") return "spk_1";
  // Fallback: map any other label to spk_0
  return "spk_0";
}

function buildTranscribeJson(statement) {
  const items = [];
  const speakerSegments = [];
  const transcriptParts = [];

  for (const seg of statement.segments) {
    const tokens = tokenizeForTranscribe(seg.text);
    const pronunciations = tokens.filter((t) => t.type === "pronunciation");
    const n = Math.max(1, pronunciations.length);
    const span = Math.max(0.01, seg.endSec - seg.startSec);
    const wordDur = span / n;
    const segItems = [];
    let wordIndex = 0;

    for (const tok of tokens) {
      if (tok.type === "punctuation") {
        items.push({
          type: "punctuation",
          alternatives: [{ confidence: "0.00", content: tok.content }],
        });
        continue;
      }
      const start = seg.startSec + wordIndex * wordDur;
      const end = seg.startSec + (wordIndex + 1) * wordDur;
      const startStr = fmtTime(start);
      const endStr = fmtTime(end);
      items.push({
        type: "pronunciation",
        start_time: startStr,
        end_time: endStr,
        alternatives: [
          { confidence: CONFIDENCE.toFixed(2), content: tok.content },
        ],
      });
      segItems.push({ start_time: startStr, end_time: endStr });
      wordIndex += 1;
    }

    speakerSegments.push({
      speaker_label: speakerToSpk(seg.speaker),
      start_time: fmtTime(seg.startSec),
      end_time: fmtTime(seg.endSec),
      items: segItems.length > 0 ? segItems : [
        {
          start_time: fmtTime(seg.startSec),
          end_time: fmtTime(seg.endSec),
        },
      ],
    });
    transcriptParts.push(seg.text);
  }

  const speakers = new Set(speakerSegments.map((s) => s.speaker_label)).size;

  return {
    jobName: `${statement.statementId}-transcribe`,
    accountId: "000000000000",
    status: "COMPLETED",
    results: {
      transcripts: [{ transcript: transcriptParts.join(" ") }],
      speaker_labels: {
        speakers,
        segments: speakerSegments,
      },
      items,
    },
  };
}

function buildUiSegments(statement) {
  return statement.segments.map((seg) => ({
    id: seg.segmentId,
    statementId: statement.statementId,
    startSec: seg.startSec,
    endSec: seg.endSec,
    speaker: seg.speaker,
    text: seg.text,
    confidence: CONFIDENCE,
  }));
}

function segmentIndex(gold) {
  const map = new Map();
  for (const st of gold.statements) {
    for (const sg of st.segments) {
      map.set(sg.segmentId, { statementId: st.statementId, segment: sg });
    }
  }
  return map;
}

function claimIndex(gold) {
  return new Map(gold.claims.map((c) => [c.claimId, c]));
}

function buildClaimsUi(gold, segById) {
  return gold.claims.map((c) => {
    const hit = segById.get(c.segmentId);
    const startSec = hit?.segment.startSec ?? 0;
    return {
      id: c.claimId,
      statementId: c.statementId,
      segmentId: c.segmentId,
      category: c.category,
      text: c.text,
      normalized: c.normalized,
      startSec,
    };
  });
}

function toBedrockClaim(claim) {
  return {
    id: claim.id,
    statement_id: claim.statementId,
    segment_id: claim.segmentId,
    category: claim.category,
    text: claim.text,
    normalized: claim.normalized,
    start_sec: claim.startSec,
  };
}

function buildFlagSide(statementId, segment) {
  return {
    statementId,
    segmentId: segment.segmentId,
    startSec: segment.startSec,
    endSec: segment.endSec,
    speaker: segment.speaker,
    excerpt: segment.text,
  };
}

function toBedrockSide(side) {
  return {
    statement_id: side.statementId,
    segment_id: side.segmentId,
    start_sec: side.startSec,
    end_sec: side.endSec,
    speaker: side.speaker,
    excerpt: side.excerpt,
  };
}

function buildFlagsUi(gold, claimsById, segById) {
  return gold.pairs.map((pair) => {
    const claimA = claimsById.get(pair.claimA);
    const claimB = claimsById.get(pair.claimB);
    if (!claimA || !claimB) {
      throw new Error(`Missing claims for pair ${pair.pairId}`);
    }
    const sideA = segById.get(claimA.segmentId);
    const sideB = segById.get(claimB.segmentId);
    if (!sideA || !sideB) {
      throw new Error(`Missing segments for pair ${pair.pairId}`);
    }
    return {
      id: pair.pairId,
      caseId: gold.caseId,
      label: pair.label,
      confidence: FLAG_CONFIDENCE,
      topic: pair.note,
      category: claimA.category,
      explanation: pair.note,
      a: buildFlagSide(sideA.statementId, sideA.segment),
      b: buildFlagSide(sideB.statementId, sideB.segment),
      reviewStatus: "open",
      claimIds: [pair.claimA, pair.claimB],
    };
  });
}

function toBedrockFlag(flag) {
  return {
    id: flag.id,
    case_id: flag.caseId,
    label: flag.label,
    confidence: flag.confidence,
    topic: flag.topic,
    category: flag.category,
    explanation: flag.explanation,
    a: toBedrockSide(flag.a),
    b: toBedrockSide(flag.b),
    claim_ids: flag.claimIds,
  };
}

function buildCase(gold) {
  const summary = {
    consistent: 0,
    potentialContradiction: 0,
    unrelated: 0,
    needsReview: 0,
  };
  for (const pair of gold.pairs) {
    if (pair.label === "consistent") summary.consistent += 1;
    else if (pair.label === "potential_contradiction") {
      summary.potentialContradiction += 1;
      summary.needsReview += 1;
    } else if (pair.label === "unrelated") summary.unrelated += 1;
  }
  return {
    id: gold.caseId,
    caseNumber: gold.caseId,
    title: gold.title,
    description: "Synthetic evaluation case. Not DPS material.",
    status: "ready",
    createdAt: FIXED_AT,
    updatedAt: FIXED_AT,
    statementIds: gold.statements.map((s) => s.statementId),
    summary,
  };
}

function buildStatement(gold, st) {
  const ext = st.kind === "video" ? "mp4" : "txt";
  const fileName = `${st.statementId}.${ext}`;
  const durationSec =
    st.kind === "video"
      ? Math.max(...st.segments.map((s) => s.endSec), 0)
      : undefined;
  const sha256 = sha256Hex(st.statementId);
  const versionId = `ver-${st.statementId.replace(/[^a-zA-Z0-9]/g, "")}`;
  const objectKey = `ingest/${gold.caseId}/${st.statementId}/${fileName}`;
  return {
    id: st.statementId,
    caseId: gold.caseId,
    kind: st.kind,
    title: st.title,
    speakerLabel: st.speakerLabel,
    role: "other",
    fileName,
    fileSizeBytes: Math.max(1024, st.segments.reduce((n, s) => n + s.text.length, 0) * 64),
    durationSec,
    uploadedAt: FIXED_AT,
    uploadedBy: "Eval Fixture Builder",
    processingStatus: "ready",
    transcriptionConfidence: CONFIDENCE,
    sha256,
    hashedAt: FIXED_AT,
    objectKey,
    versionId,
    objectLockRetainUntil: RETAIN_UNTIL,
    scanResult: "clean",
    kmsSignaturePresent: true,
    signatureVerified: true,
    evidenceSource: "backend",
  };
}

function buildEvidence(statementRow) {
  return {
    object_key: statementRow.objectKey,
    version_id: statementRow.versionId,
    statement_id: statementRow.id,
    sha256: statementRow.sha256,
    object_lock_retain_until: statementRow.objectLockRetainUntil,
    scan_result: "clean",
    kms_signature: KMS_SIG,
    signature_verified: true,
    hashed_at: statementRow.hashedAt,
  };
}

function writeJson(filePath, data) {
  mkdirSync(path.dirname(filePath), { recursive: true });
  writeFileSync(filePath, `${JSON.stringify(data, null, 2)}\n`, "utf8");
}

/**
 * Local mirror of adaptTranscribeResult text assembly for build-time checks.
 * Must stay aligned with src/lib/adapters/transcribe.ts.
 */
function adaptTranscribeCheck(raw, statementId) {
  const speakerSegs = raw.results?.speaker_labels?.segments ?? [];
  const items = raw.results?.items ?? [];
  const words = [];
  for (const item of items) {
    const alt = item.alternatives?.[0];
    const content = alt?.content ?? "";
    if (!content) continue;
    if (item.type === "punctuation") {
      if (words.length > 0) words[words.length - 1].content += content;
      continue;
    }
    words.push({
      startSec: Number.parseFloat(item.start_time ?? "0"),
      endSec: Number.parseFloat(item.end_time ?? "0"),
      content,
      confidence: Number.parseFloat(alt?.confidence ?? "1"),
    });
  }
  return speakerSegs.map((seg, index) => {
    const startSec = Number.parseFloat(seg.start_time ?? "0");
    const endSec = Number.parseFloat(seg.end_time ?? "0");
    const inRange = words.filter(
      (w) => w.startSec >= startSec - 0.01 && w.endSec <= endSec + 0.01
    );
    const chosen =
      inRange.length > 0
        ? inRange
        : words.filter((w) => w.startSec < endSec && w.endSec > startSec);
    const text = chosen
      .map((w) => w.content)
      .join(" ")
      .replace(/\s+([.,!?;:])/g, "$1")
      .trim();
    const conf =
      chosen.length === 0
        ? 0
        : chosen.reduce((sum, w) => sum + w.confidence, 0) / chosen.length;
    const spk = seg.speaker_label;
    const m = /^spk_(\d+)$/i.exec(spk || "");
    const speaker = m
      ? `Speaker ${Number.parseInt(m[1], 10) + 1}`
      : spk || "Speaker 1";
    return {
      id: `${statementId}-seg-${index}`,
      statementId,
      startSec,
      endSec,
      speaker,
      text,
      confidence: conf,
    };
  });
}

function assertDeepEqual(actual, expected, label) {
  const a = JSON.stringify(actual);
  const e = JSON.stringify(expected);
  if (a !== e) {
    throw new Error(
      `${label} mismatch.\nExpected: ${e.slice(0, 400)}\nActual: ${a.slice(0, 400)}`
    );
  }
}

function main() {
  if (!existsSync(goldDir)) {
    throw new Error(`Gold dataset missing at ${goldDir}`);
  }
  mkdirSync(outDir, { recursive: true });
  mkdirSync(path.join(outDir, "transcripts"), { recursive: true });

  const goldCases = loadGoldCases();
  if (goldCases.length === 0) {
    throw new Error("No eval-*.json gold cases found.");
  }

  const cases = [];
  const statements = [];

  for (const gold of goldCases) {
    const segById = segmentIndex(gold);
    const claimsById = claimIndex(gold);
    cases.push(buildCase(gold));

    for (const st of gold.statements) {
      const row = buildStatement(gold, st);
      statements.push(row);
      writeJson(
        path.join(outDir, `evidence.${st.statementId}.json`),
        buildEvidence(row)
      );

      if (st.kind === "video") {
        const transcribe = buildTranscribeJson(st);
        writeJson(
          path.join(
            outDir,
            "transcripts",
            `${st.statementId}.transcribe.json`
          ),
          transcribe
        );
        const adapted = adaptTranscribeCheck(transcribe, st.statementId);
        const expectedShape = buildUiSegments(st);
        for (let i = 0; i < expectedShape.length; i += 1) {
          const a = adapted[i];
          const e = expectedShape[i];
          if (
            !a ||
            a.id !== e.id ||
            a.statementId !== e.statementId ||
            a.startSec !== e.startSec ||
            a.endSec !== e.endSec ||
            a.speaker !== e.speaker ||
            a.text !== e.text
          ) {
            throw new Error(
              `Transcribe text/timing mismatch for ${st.statementId} segment ${i}: ` +
                `${JSON.stringify(a)} vs ${JSON.stringify(e)}`
            );
          }
        }
        // Persist the adapted confidence floats so vitest exact equality holds.
        writeJson(
          path.join(outDir, "transcripts", `${st.statementId}.ui.json`),
          adapted
        );
      } else {
        writeJson(
          path.join(outDir, "transcripts", `${st.statementId}.ui.json`),
          buildUiSegments(st)
        );
      }
    }

    const claimsUi = buildClaimsUi(gold, segById);
    writeJson(path.join(outDir, `claims.${gold.caseId}.ui.json`), claimsUi);
    writeJson(path.join(outDir, `claims.${gold.caseId}.bedrock.json`), {
      claims: claimsUi.map(toBedrockClaim),
    });

    const flagsUi = buildFlagsUi(gold, claimsById, segById);
    writeJson(path.join(outDir, `flags.${gold.caseId}.ui.json`), flagsUi);
    writeJson(path.join(outDir, `flags.${gold.caseId}.bedrock.json`), {
      flags: flagsUi.map(toBedrockFlag),
    });
  }

  writeJson(path.join(outDir, "cases.json"), cases);
  writeJson(path.join(outDir, "statements.json"), statements);
  writeFileSync(
    path.join(outDir, "README.md"),
    "Perfect synthetic outputs for testing the live path. Not model results.\n",
    "utf8"
  );

  console.log(
    `Wrote ${cases.length} cases, ${statements.length} statements to ${path.relative(root, outDir)}`
  );
}

main();
