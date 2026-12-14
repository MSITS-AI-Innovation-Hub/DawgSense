#!/usr/bin/env node
/**
 * Fail if em dashes (U+2014) or en dashes (U+2013), or common entity/escape forms,
 * appear in project copy that users or reviewers can read.
 */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "..");

const SCAN_ROOTS = [
  "src",
  "scripts",
  "docs",
  "README.md",
];

const SKIP_DIR_NAMES = new Set([
  "node_modules",
  ".next",
  "demo-output",
  ".git",
]);

/** Em dash, en dash, and common HTML/escape forms. */
const PATTERNS = [
  { re: /\u2014/g, label: "em dash (—)" },
  { re: /\u2013/g, label: "en dash (–)" },
  { re: /&mdash;/gi, label: "&mdash;" },
  { re: /&ndash;/gi, label: "&ndash;" },
  { re: /&#8212;/g, label: "&#8212;" },
  { re: /&#8211;/g, label: "&#8211;" },
  { re: /\\u2014/g, label: "\\u2014" },
  { re: /\\u2013/g, label: "\\u2013" },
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
  ".html",
  ".txt",
  ".yml",
  ".yaml",
]);

function shouldScanFile(filePath) {
  const ext = path.extname(filePath).toLowerCase();
  if (!TEXT_EXT.has(ext)) return false;
  return true;
}

function walk(absPath, out) {
  const stat = fs.statSync(absPath);
  if (stat.isDirectory()) {
    const base = path.basename(absPath);
    if (SKIP_DIR_NAMES.has(base)) return;
    for (const entry of fs.readdirSync(absPath)) {
      walk(path.join(absPath, entry), out);
    }
    return;
  }
  if (stat.isFile() && shouldScanFile(absPath)) {
    out.push(absPath);
  }
}

function collectFiles() {
  const files = [];
  for (const rel of SCAN_ROOTS) {
    const abs = path.join(root, rel);
    if (!fs.existsSync(abs)) continue;
    walk(abs, files);
  }
  return files;
}

function scanFile(filePath) {
  const rel = path.relative(root, filePath).replace(/\\/g, "/");
  // Skip the checker itself so pattern documentation does not self-fail.
  if (rel === "scripts/check-dashes.mjs") return [];

  const text = fs.readFileSync(filePath, "utf8");
  const lines = text.split(/\r?\n/);
  const hits = [];

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    for (const { re, label } of PATTERNS) {
      re.lastIndex = 0;
      if (re.test(line)) {
        hits.push({ rel, line: i + 1, label, text: line.trim() });
      }
    }
  }
  return hits;
}

const allHits = collectFiles().flatMap(scanFile);

if (allHits.length === 0) {
  console.log("check:dashes: no em/en dashes found.");
  process.exit(0);
}

console.error(`check:dashes: found ${allHits.length} hit(s):\n`);
for (const h of allHits) {
  console.error(`${h.rel}:${h.line}: [${h.label}] ${h.text}`);
}
process.exit(1);
