#!/usr/bin/env node
/**
 * Fail if likely secrets or NEXT_PUBLIC_ secret patterns appear under src/ or config.
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "..");

const SCAN_ROOTS = ["src", "scripts", "next.config.mjs", "next.config.js", "next.config.ts"];

const SKIP_DIR_NAMES = new Set([
  "node_modules",
  ".next",
  "demo-output",
  ".git",
  "coverage",
]);

const PATTERNS = [
  { re: /\bAKIA[0-9A-Z]{16}\b/g, label: "AWS access key id (AKIA...)" },
  { re: /aws[_-]?secret[_-]?access[_-]?key/gi, label: "aws_secret pattern" },
  { re: /["']aws_secret["']/gi, label: '"aws_secret" literal' },
  {
    re: /NEXT_PUBLIC_(?:[A-Z0-9_]*_)?(?:KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL)[A-Z0-9_]*/g,
    label: "NEXT_PUBLIC_ secret-like variable",
  },
  {
    re: /(?:api[_-]?key|secret[_-]?key|access[_-]?token)\s*[:=]\s*["'][A-Za-z0-9/+=_-]{20,}["']/gi,
    label: "hardcoded API key or token assignment",
  },
];

const TEXT_EXT = new Set([
  ".ts",
  ".tsx",
  ".js",
  ".jsx",
  ".mjs",
  ".cjs",
  ".md",
  ".mdc",
  ".json",
  ".css",
  ".env",
  ".example",
]);

/** Allowlist: documentation and example placeholders that are not real secrets. */
const ALLOW_SUBSTRINGS = [
  "TRUSTORY_API_KEY=",
  "TRUSTORY_API_KEY=test",
  "API_KEY=test",
  "check:secrets",
  "AKIA...",
  "aws_secret",
  "NEXT_PUBLIC_ plus KEY/SECRET/TOKEN",
  "Never use NEXT_PUBLIC_ for secrets",
  "never prefix secrets with NEXT_PUBLIC_",
];

function shouldScan(filePath) {
  const base = path.basename(filePath);
  if (base === ".env.local" || base.endsWith(".local")) return false;
  if (base === "package-lock.json") return false;
  const ext = path.extname(filePath);
  if (TEXT_EXT.has(ext)) return true;
  if (base.startsWith(".env")) return true;
  if (base.startsWith("next.config")) return true;
  return false;
}

function walk(dir, out) {
  if (!fs.existsSync(dir)) return;
  const st = fs.statSync(dir);
  if (st.isFile()) {
    out.push(dir);
    return;
  }
  for (const name of fs.readdirSync(dir)) {
    if (SKIP_DIR_NAMES.has(name)) continue;
    const full = path.join(dir, name);
    const child = fs.statSync(full);
    if (child.isDirectory()) walk(full, out);
    else if (shouldScan(full)) out.push(full);
  }
}

const files = [];
for (const rel of SCAN_ROOTS) {
  walk(path.join(root, rel), files);
}

const hits = [];
for (const file of files) {
  const text = fs.readFileSync(file, "utf8");
  const rel = path.relative(root, file).replace(/\\/g, "/");
  for (const { re, label } of PATTERNS) {
    re.lastIndex = 0;
    let match;
    while ((match = re.exec(text)) !== null) {
      const lineStart = text.lastIndexOf("\n", match.index) + 1;
      const lineEnd = text.indexOf("\n", match.index);
      const line = text.slice(lineStart, lineEnd === -1 ? undefined : lineEnd);
      if (ALLOW_SUBSTRINGS.some((s) => line.includes(s) || text.includes(s) && rel.includes("check-secrets"))) {
        // Still check: allow only if the match itself is in an allowlisted educational context
        if (
          ALLOW_SUBSTRINGS.some((s) => line.includes(s)) ||
          rel === "scripts/check-secrets.mjs" ||
          rel.endsWith(".md") ||
          rel.endsWith(".mdc") ||
          rel === ".env.example"
        ) {
          continue;
        }
      }
      const lineNo = text.slice(0, match.index).split("\n").length;
      hits.push({ rel, lineNo, label, sample: match[0].slice(0, 48) });
    }
  }
}

if (hits.length > 0) {
  console.error("check:secrets failed. Possible secrets or unsafe NEXT_PUBLIC_ patterns:\n");
  for (const h of hits) {
    console.error(`  ${h.rel}:${h.lineNo}  [${h.label}]  ${h.sample}`);
  }
  process.exit(1);
}

console.log("check:secrets passed.");
