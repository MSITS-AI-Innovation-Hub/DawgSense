#!/usr/bin/env node
/**
 * Copy the committed Transcribe-only evaluation fixture to the path
 * mock:live reads for GET /metrics (eval/results-sim/metrics.json).
 *
 * Plain mock mode (in-app DEMO DATA) is unchanged: it still uses
 * src/mocks/data.ts placeholder metrics, never this file.
 */
import { copyFileSync, mkdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const src = path.join(root, "fixtures", "eval-results", "transcribe-2026-12-02.json");
const destDir = path.join(root, "eval", "results-sim");
const dest = path.join(destDir, "metrics.json");

const payload = JSON.parse(readFileSync(src, "utf8"));
if (payload.source !== "model") {
  console.error("Fixture source must be model");
  process.exit(1);
}
if (payload.evaluated?.comparison !== false || payload.evaluated?.attribution !== false) {
  console.error("Fixture must mark comparison and attribution as not evaluated");
  process.exit(1);
}

mkdirSync(destDir, { recursive: true });
copyFileSync(src, dest);
console.log(`Copied ${path.relative(root, src)} -> ${path.relative(root, dest)}`);
console.log("Restart npm run mock:live (or refresh) to serve these metrics on GET /metrics.");
console.log("Plain mock / DEMO DATA still uses placeholder values from src/mocks/data.ts.");
