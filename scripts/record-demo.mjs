/**
 * TruStory UI demo recorder: starts the app, records a walkthrough video,
 * and captures polished screenshots into /demo-output.
 *
 * Usage: npm run demo
 */
import { spawn, execSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  readdirSync,
  renameSync,
  rmSync,
  writeFileSync,
  copyFileSync,
} from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import http from "node:http";

const __dirname = dirname(fileURLToPath(import.meta.url));
const ROOT = join(__dirname, "..");
const OUT = join(ROOT, "demo-output");
const SHOTS = join(OUT, "screenshots");
const VIDEO_DIR = join(OUT, "video");
const PORT = 3100;
const BASE = `http://localhost:${PORT}`;
const STEP_TIMEOUT = 10_000;

const VIEWPORT = { width: 1440, height: 900 };
const MOBILE = { width: 390, height: 844 };

/** @type {{ nn: string, name: string, caption: string, file: string }[]} */
const shotIndex = [];
/** @type {string[]} */
const failedSteps = [];

function ensureDirs() {
  mkdirSync(SHOTS, { recursive: true });
  mkdirSync(VIDEO_DIR, { recursive: true });
  for (const f of readdirSync(SHOTS)) {
    if (f.endsWith(".png")) rmSync(join(SHOTS, f));
  }
  for (const f of readdirSync(VIDEO_DIR)) {
    rmSync(join(VIDEO_DIR, f), { recursive: true, force: true });
  }
}

function waitForUrl(url, timeoutMs = 120_000) {
  const start = Date.now();
  return new Promise((resolve, reject) => {
    const tryOnce = () => {
      const req = http.get(url, (res) => {
        res.resume();
        if (res.statusCode && res.statusCode < 500) {
          resolve();
          return;
        }
        if (Date.now() - start > timeoutMs) {
          reject(new Error(`Timed out waiting for ${url}`));
          return;
        }
        setTimeout(tryOnce, 500);
      });
      req.on("error", () => {
        if (Date.now() - start > timeoutMs) {
          reject(new Error(`Timed out waiting for ${url}`));
          return;
        }
        setTimeout(tryOnce, 500);
      });
    };
    tryOnce();
  });
}

function startServer() {
  const child = spawn("npm", ["run", "start", "--", "-p", String(PORT)], {
    cwd: ROOT,
    shell: true,
    stdio: ["ignore", "pipe", "pipe"],
    env: { ...process.env, PORT: String(PORT) },
  });
  child.stdout.on("data", (d) => process.stdout.write(`[server] ${d}`));
  child.stderr.on("data", (d) => process.stderr.write(`[server] ${d}`));
  return child;
}

function stopServer(child) {
  if (!child || child.killed) return;
  try {
    if (process.platform === "win32") {
      spawn("taskkill", ["/pid", String(child.pid), "/T", "/F"], {
        shell: true,
        stdio: "ignore",
      });
    } else {
      child.kill("SIGTERM");
    }
  } catch {
    /* ignore */
  }
}

function hasFfmpeg() {
  try {
    execSync("ffmpeg -version", { stdio: "ignore" });
    return true;
  } catch {
    return false;
  }
}

function convertToMp4(webmPath, mp4Path) {
  execSync(
    `ffmpeg -y -i "${webmPath}" -c:v libx264 -preset veryfast -pix_fmt yuv420p -an "${mp4Path}"`,
    { stdio: "inherit" }
  );
}

const INIT_SCRIPT = `
(() => {
  if (window.__trustoryDemoInjected) return;
  window.__trustoryDemoInjected = true;

  const style = document.createElement('style');
  style.textContent = \`
    #demo-cursor {
      position: fixed; z-index: 2147483646; width: 18px; height: 18px;
      margin-left: -9px; margin-top: -9px; border-radius: 9999px;
      background: rgba(20, 184, 166, 0.85); border: 2px solid #fff;
      box-shadow: 0 2px 8px rgba(15, 23, 42, 0.35);
      pointer-events: none; transition: transform 40ms linear;
    }
    #demo-ripple {
      position: fixed; z-index: 2147483645; width: 12px; height: 12px;
      margin-left: -6px; margin-top: -6px; border-radius: 9999px;
      border: 2px solid rgba(20, 184, 166, 0.9);
      pointer-events: none; opacity: 0; transform: scale(0.4);
    }
    #demo-ripple.burst {
      animation: demo-ripple 450ms ease-out forwards;
    }
    @keyframes demo-ripple {
      0% { opacity: 0.9; transform: scale(0.4); }
      100% { opacity: 0; transform: scale(3.2); }
    }
    #demo-caption {
      position: fixed; left: 50%; transform: translateX(-50%);
      bottom: 52px; z-index: 2147483644;
      max-width: min(720px, calc(100vw - 32px));
      padding: 8px 16px; border-radius: 9999px;
      background: rgba(15, 23, 42, 0.88); color: #fff;
      font: 500 13px/1.35 Inter, system-ui, sans-serif;
      letter-spacing: 0.01em; text-align: center;
      pointer-events: none; box-shadow: 0 4px 20px rgba(15, 23, 42, 0.25);
      opacity: 0; transition: opacity 200ms ease;
    }
    #demo-caption.visible { opacity: 1; }
  \`;
  document.documentElement.appendChild(style);

  const cursor = document.createElement('div');
  cursor.id = 'demo-cursor';
  const ripple = document.createElement('div');
  ripple.id = 'demo-ripple';
  const caption = document.createElement('div');
  caption.id = 'demo-caption';

  const mount = () => {
    if (!document.body) return;
    if (!document.getElementById('demo-cursor')) document.body.appendChild(cursor);
    if (!document.getElementById('demo-ripple')) document.body.appendChild(ripple);
    if (!document.getElementById('demo-caption')) document.body.appendChild(caption);
  };
  mount();
  new MutationObserver(mount).observe(document.documentElement, { childList: true, subtree: true });

  window.addEventListener('mousemove', (e) => {
    cursor.style.left = e.clientX + 'px';
    cursor.style.top = e.clientY + 'px';
  }, true);

  window.addEventListener('mousedown', (e) => {
    ripple.style.left = e.clientX + 'px';
    ripple.style.top = e.clientY + 'px';
    ripple.classList.remove('burst');
    void ripple.offsetWidth;
    ripple.classList.add('burst');
  }, true);

  window.__demoCaption = (text) => {
    const el = document.getElementById('demo-caption');
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('visible', Boolean(text));
  };
})();
`;

async function caption(page, text) {
  await page.evaluate((t) => {
    if (typeof window.__demoCaption === "function") window.__demoCaption(t);
  }, text);
}

async function pause(ms) {
  await new Promise((r) => setTimeout(r, ms));
}

async function moveTo(page, locator) {
  const box = await locator.boundingBox();
  if (!box) return;
  const x = box.x + box.width / 2;
  const y = box.y + Math.min(box.height / 2, 24);
  await page.mouse.move(x, y, { steps: 28 });
  await pause(180);
}

async function humanClick(page, locator) {
  await locator.first().waitFor({ state: "visible", timeout: STEP_TIMEOUT });
  await locator.first().scrollIntoViewIfNeeded().catch(() => {});
  await moveTo(page, locator.first());
  await locator.first().click({ timeout: STEP_TIMEOUT });
}

async function humanType(page, locator, text) {
  await locator.scrollIntoViewIfNeeded().catch(() => {});
  await moveTo(page, locator);
  await locator.click({ timeout: STEP_TIMEOUT });
  await locator.fill("");
  await locator.pressSequentially(text, { delay: 40 });
}

async function smoothScroll(page, dy) {
  await page.evaluate(async (delta) => {
    const el =
      document.querySelector("main") ||
      document.scrollingElement ||
      document.documentElement;
    const steps = 24;
    const start = el.scrollTop;
    for (let i = 1; i <= steps; i++) {
      el.scrollTop = start + (delta * i) / steps;
      await new Promise((r) => requestAnimationFrame(r));
    }
  }, dy);
}

async function shot(page, nn, name, captionText) {
  const file = `${nn}-${name}.png`;
  const path = join(SHOTS, file);
  if (captionText) await caption(page, captionText);
  await pause(400);
  await page.screenshot({ path, fullPage: false });
  shotIndex.push({ nn, name, caption: captionText || "", file });
  console.log(`  ✓ screenshot ${file}`);
  return path;
}

async function failShot(page, nn, err) {
  const file = `FAILED-${nn}.png`;
  try {
    await page.screenshot({ path: join(SHOTS, file), fullPage: false });
  } catch {
    /* ignore */
  }
  failedSteps.push(`${nn}: ${err}`);
  console.warn(`  ⚠ Step ${nn} failed: ${err}`);
}

/**
 * Run a numbered step; on selector/timeout failure, capture FAILED shot and continue.
 * @param {import('@playwright/test').Page} page
 * @param {string} nn
 * @param {() => Promise<void>} fn
 */
async function step(page, nn, fn) {
  try {
    await fn();
  } catch (e) {
    const msg = e instanceof Error ? e.message : String(e);
    await failShot(page, nn, msg.split("\n")[0]);
  }
}

function writeContactSheet() {
  const cards = shotIndex
    .map(
      (s) => `
    <figure>
      <a href="screenshots/${s.file}" target="_blank" rel="noreferrer">
        <img src="screenshots/${s.file}" alt="${s.nn} ${s.name}" loading="lazy" />
      </a>
      <figcaption><strong>${s.nn}</strong> · ${escapeHtml(s.caption || s.name)}</figcaption>
    </figure>`
    )
    .join("\n");

  const html = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>TruStory demo screenshots</title>
  <style>
    :root { color-scheme: light; }
    body { margin: 0; font-family: Inter, system-ui, sans-serif; background: #f1f5f9; color: #0f172a; }
    header { padding: 24px 28px 8px; }
    h1 { margin: 0 0 6px; font-size: 1.35rem; }
    p { margin: 0; color: #475569; font-size: 0.9rem; }
    .grid { display: grid; gap: 20px; padding: 20px 28px 40px;
      grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); }
    figure { margin: 0; background: #fff; border-radius: 12px; overflow: hidden;
      box-shadow: 0 1px 3px rgba(15,23,42,.08); }
    img { display: block; width: 100%; height: auto; background: #e2e8f0; }
    figcaption { padding: 10px 12px 14px; font-size: 0.82rem; line-height: 1.4; }
  </style>
</head>
<body>
  <header>
    <h1>TruStory demo contact sheet</h1>
    <p>${shotIndex.length} screenshots · Advisory only · Synthetic test data</p>
  </header>
  <div class="grid">${cards}</div>
</body>
</html>`;
  writeFileSync(join(OUT, "index.html"), html, "utf8");
}

function escapeHtml(s) {
  return s
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function assertNoBannedWords(pageContent) {
  const banned = ["lie", "deceptive", "guilty", "credibility score"];
  const lower = pageContent.toLowerCase();
  for (const w of banned) {
    if (lower.includes(w)) {
      console.warn(`  ⚠ Banned phrase found in page text: "${w}"`);
    }
  }
}

async function main() {
  console.log("TruStory demo recorder");
  ensureDirs();

  if (!existsSync(join(ROOT, ".next"))) {
    console.log("Building app (.next missing)…");
    execSync("npm run build", { cwd: ROOT, stdio: "inherit" });
  } else if (process.env.TRUSTORY_DEMO_REBUILD === "1") {
    console.log("Building app (TRUSTORY_DEMO_REBUILD=1)…");
    execSync("npm run build", { cwd: ROOT, stdio: "inherit" });
  } else {
    console.log("Using existing .next build (set TRUSTORY_DEMO_REBUILD=1 to rebuild).");
  }

  const server = startServer();
  let browser;
  try {
    console.log(`Waiting for ${BASE}/cases …`);
    await waitForUrl(`${BASE}/cases`);
    console.log("Server ready.");

    browser = await chromium.launch({
      headless: true,
      args: ["--autoplay-policy=no-user-gesture-required"],
    });
    const context = await browser.newContext({
      viewport: VIEWPORT,
      deviceScaleFactor: 2,
      colorScheme: "light",
      recordVideo: { dir: VIDEO_DIR, size: VIEWPORT },
      reducedMotion: "reduce",
    });
    await context.addInitScript(INIT_SCRIPT);
    const page = await context.newPage();
    page.setDefaultTimeout(STEP_TIMEOUT);

    // Captured after analysis starts (avoids opening the seeded Harbor Street case)
    let demoCaseId = null;

    // ── 01 Cases dashboard ──────────────────────────────────────────
    await step(page, "01", async () => {
      await page.goto(`${BASE}/cases`, { waitUntil: "networkidle" });
      await page.getByTestId("cases-dashboard").waitFor({ state: "visible" });
      await caption(page, "Case dashboard: all cases and review status");
      await pause(1600);
      await shot(
        page,
        "01",
        "cases-dashboard",
        "Case dashboard: all cases and review status"
      );
    });

    // ── 02 New case details ─────────────────────────────────────────
    await step(page, "02", async () => {
      const newBtn = page.getByRole("link", { name: /new case/i }).first();
      await humanClick(page, newBtn);
      await page.getByRole("heading", { name: "New case" }).waitFor();
      await humanType(page, page.locator("#case-number"), "2026-DEMO-01");
      await humanType(
        page,
        page.locator("#case-title"),
        "Synthetic Demo: Harbor Street"
      );
      await caption(page, "Enter case number and title");
      await pause(1400);
      await shot(page, "02", "new-case-details", "Enter case number and title");
    });

    // ── 03 Upload empty → load demo ─────────────────────────────────
    await step(page, "03", async () => {
      await humanClick(
        page,
        page.getByRole("button", { name: /continue to upload/i })
      );
      await page.getByTestId("file-dropzone").waitFor({ state: "visible" });
      await caption(
        page,
        "Drag and drop interrogation videos and written statements"
      );
      await pause(1500);
      await shot(
        page,
        "03",
        "upload-empty",
        "Drag and drop interrogation videos and written statements"
      );
      await humanClick(page, page.getByTestId("load-demo-case"));
      await page.getByText(/uploaded statements/i).waitFor({ state: "visible" });
      await pause(1500);
    });

    // ── 04 Uploaded cards + hover Analyze ───────────────────────────
    await step(page, "04", async () => {
      await caption(
        page,
        "Speaker, role and type for each statement. Checklist ready."
      );
      await smoothScroll(page, 120);
      await pause(800);
      const analyze = page.getByTestId("analyze-statements");
      await analyze.scrollIntoViewIfNeeded();
      await moveTo(page, analyze);
      await pause(1200);
      await shot(
        page,
        "04",
        "uploaded-ready",
        "Speaker, role and type for each statement. Checklist ready."
      );
    });

    // ── 05 Analyze ──────────────────────────────────────────────────
    await step(page, "05", async () => {
      await caption(page, "One click starts the analysis pipeline");
      await humanClick(page, page.getByTestId("analyze-statements"));
      await pause(1000);
      await shot(
        page,
        "05",
        "analyze-click",
        "One click starts the analysis pipeline"
      );
      await page.waitForURL(/\/processing/, { timeout: 30_000 });
      const m = page.url().match(/\/cases\/([^/]+)\/processing/);
      if (m) demoCaseId = m[1];
      console.log(`  Demo case id: ${demoCaseId}`);
    });

    // ── 06 Processing mid + complete ────────────────────────────────
    await step(page, "06", async () => {
      await caption(
        page,
        "Transcription, speaker separation, claim extraction and comparison"
      );
      await pause(4000);
      await shot(
        page,
        "06",
        "processing-mid",
        "Transcription, speaker separation, claim extraction and comparison"
      );
      await page
        .getByTestId("review-results")
        .or(page.getByRole("link", { name: /review results/i }))
        .waitFor({ state: "visible", timeout: 90_000 });
      await page
        .getByText(/pipeline finished successfully/i)
        .waitFor({ state: "visible", timeout: 10_000 })
        .catch(() => {});
      await pause(1500);
      await shot(
        page,
        "06b",
        "processing-complete",
        "Transcription, speaker separation, claim extraction and comparison"
      );
    });

    // ── 07 Comparison overview ──────────────────────────────────────
    await step(page, "07", async () => {
      const review = page
        .getByTestId("review-results")
        .or(page.getByRole("link", { name: /review results/i }));
      await humanClick(page, review);
      await page.waitForURL(/\/comparison/, { timeout: 20_000 });
      await page.getByTestId("summary-strip").waitFor({ state: "visible" });
      await caption(page, "Comparison summary and flagged items for review");
      await pause(1600);
      await shot(
        page,
        "07",
        "comparison-overview",
        "Comparison summary and flagged items for review"
      );
    });

    // ── 08 Departure-time flag detail ───────────────────────────────
    await step(page, "08", async () => {
      const departure = page
        .locator('[data-flag-topic*="Departure"]')
        .or(page.getByRole("button", { name: /Departure \/ sighting time/i }))
        .first();
      await humanClick(page, departure);
      await page.getByTestId("flag-detail").waitFor({ state: "visible" });
      await page.getByTestId("why-flagged-panel").waitFor({ state: "visible" });
      await caption(
        page,
        "Side-by-side evidence with highlighted differences"
      );
      await pause(1600);
      await shot(
        page,
        "08",
        "flag-detail",
        "Side-by-side evidence with highlighted differences"
      );
    });

    // ── 09 Play excerpt ─────────────────────────────────────────────
    await step(page, "09", async () => {
      const play = page.getByTestId("play-excerpt").first();
      await humanClick(page, play);
      await caption(
        page,
        "Every flag links to the exact excerpt, speaker and timestamp"
      );
      await pause(3000);
      await shot(
        page,
        "09",
        "play-excerpt",
        "Every flag links to the exact excerpt, speaker and timestamp"
      );
    });

    // ── 10 Timeline + Claims matrix ─────────────────────────────────
    await step(page, "10", async () => {
      await humanClick(page, page.getByRole("tab", { name: /^Timeline$/i }));
      await caption(page, "Timeline view of claims and flags across statements");
      await pause(1500);
      await shot(
        page,
        "10a",
        "timeline",
        "Timeline view of claims and flags across statements"
      );
      await humanClick(
        page,
        page.getByRole("tab", { name: /Claims matrix/i })
      );
      await caption(page, "Claims matrix across speakers and categories");
      await pause(1500);
      await shot(
        page,
        "10b",
        "claims-matrix",
        "Claims matrix across speakers and categories"
      );
      await humanClick(page, page.getByRole("tab", { name: /^Flags$/i }));
      await pause(800);
    });

    // ── 11 Confirm + Add note ───────────────────────────────────────
    await step(page, "11", async () => {
      // Confirm on departure flag (still selected or re-select)
      const departure = page
        .locator('[data-flag-topic*="Departure"]')
        .first();
      if (await departure.count()) await humanClick(page, departure);
      await pause(600);
      await humanClick(
        page,
        page.getByRole("button", { name: /confirm flag/i })
      );
      await page.getByText(/flag confirmed/i).waitFor({ timeout: 8_000 }).catch(() => {});
      await pause(1000);

      const other = page
        .locator('[data-flag-topic*="Location"]')
        .or(page.locator('[data-flag-topic*="Carried bag"]'))
        .first();
      await humanClick(page, other);
      await pause(600);
      const note = page.getByLabel(/reviewer note/i);
      await humanType(
        page,
        note,
        "Needs follow-up with witness on exact location."
      );
      await humanClick(page, page.getByRole("button", { name: /^Add note$/i }));
      await page.getByText(/note saved/i).waitFor({ timeout: 8_000 }).catch(() => {});
      await caption(page, "Confirm flags and add investigator notes");
      await pause(1500);
      await shot(
        page,
        "11",
        "flag-review",
        "Confirm flags and add investigator notes"
      );
    });

    // ── 12 Transcripts ──────────────────────────────────────────────
    await step(page, "12", async () => {
      await humanClick(
        page,
        page.getByRole("link", { name: /^Transcripts$/i })
      );
      await page.waitForURL(/\/transcripts/, { timeout: 20_000 });
      await caption(page, "Video player with diarized transcript");
      await pause(1600);

      const segmentText = page
        .locator('[data-testid^="segment-row-"]')
        .first()
        .locator('[role="button"]')
        .first();
      await humanClick(page, segmentText);
      await pause(1000);

      const row = page.locator('[data-testid^="segment-row-"]').nth(1);
      await row.scrollIntoViewIfNeeded();
      await row.hover();
      await pause(400);
      const editBtn = row.getByRole("button", { name: /edit segment/i });
      // Icon button may stay opacity-0 until hover; force is fine for reliability
      await moveTo(page, editBtn);
      await editBtn.click({ force: true, timeout: STEP_TIMEOUT });
      const textarea = row.locator("textarea");
      await textarea.waitFor({ state: "visible", timeout: STEP_TIMEOUT });
      await textarea.click();
      const original = await textarea.inputValue();
      // Realistic ASR correction on the segment text (not placeholder copy)
      const corrected = original.includes("Do you understand?")
        ? original.replace(
            "Do you understand?",
            "Do you understand your rights?"
          )
        : original.replace(/\.$/, "") + " (confirmed on review).";
      await textarea.fill("");
      await textarea.pressSequentially(corrected, {
        delay: 28,
        timeout: 45_000,
      });
      await humanClick(page, row.getByRole("button", { name: /^Save$/i }));
      await page.getByTestId("edited-badge").first().waitFor({
        state: "visible",
        timeout: 15_000,
      });
      await pause(1200);
      await shot(
        page,
        "12",
        "transcripts-edited",
        "Video player with diarized transcript"
      );
    });

    // ── 13 Report ───────────────────────────────────────────────────
    await step(page, "13", async () => {
      await humanClick(page, page.getByRole("link", { name: /^Report$/i }));
      await page.waitForURL(/\/report/, { timeout: 20_000 });
      await caption(page, "Advisory comparison report");
      await pause(1000);
      await smoothScroll(page, 200);
      await pause(800);
      await humanClick(
        page,
        page.getByRole("button", { name: /generate report/i })
      );
      await page
        .getByText(/advisory comparison report|harbor street|generated/i)
        .first()
        .waitFor({ state: "visible", timeout: 30_000 })
        .catch(() => {});
      await pause(2000);
      await smoothScroll(page, 280);
      await pause(800);
      await shot(page, "13", "report", "Advisory comparison report");
    });

    // ── 14 Audit ────────────────────────────────────────────────────
    await step(page, "14", async () => {
      await humanClick(page, page.getByRole("link", { name: /^Audit$/i }));
      await page.waitForURL(/\/audit/, { timeout: 20_000 });
      await caption(page, "Every action is logged for chain of custody");
      await pause(1800);
      await shot(
        page,
        "14",
        "audit",
        "Every action is logged for chain of custody"
      );
    });

    // ── 14b to 14c Evidence Integrity Ledger ────────────────────────
    await step(page, "14b", async () => {
      if (!demoCaseId) throw new Error("demoCaseId missing for integrity step");
      await humanClick(
        page,
        page
          .getByRole("navigation", { name: /Case sections/i })
          .getByRole("link", { name: /^Integrity$/i })
      );
      await page.waitForURL(new RegExp(`/cases/${demoCaseId}/integrity`), {
        timeout: 20_000,
      });
      await page.getByTestId("integrity-view").waitFor({
        state: "visible",
        timeout: 20_000,
      });
      await caption(
        page,
        "Evidence Integrity Ledger: a tamper-evident hash chain"
      );
      await pause(800);

      const verifyBtn = page.getByTestId("verify-chain");
      await humanClick(page, verifyBtn);
      // Capture mid-animation while blocks light up.
      await pause(700);
      await page
        .getByText(/events verified, no gaps/i)
        .waitFor({ state: "visible", timeout: 45_000 });
      await pause(600);
      await shot(
        page,
        "14b",
        "integrity-verified",
        "Verify chain: ledger intact"
      );

      await humanClick(page, page.getByTestId("simulate-tamper"));
      await pause(1200);
      await humanClick(page, page.getByTestId("verify-chain"));
      await page.getByTestId("tamper-diff").waitFor({
        state: "visible",
        timeout: 45_000,
      });
      await caption(page, "Tampering detected: chain broken at altered entry");
      await pause(800);
      await shot(
        page,
        "14c",
        "integrity-tampered",
        "Tampering detected: chain broken"
      );

      await humanClick(page, page.getByTestId("restore-ledger"));
      await pause(1200);
    });

    // ── 15 Evaluation ───────────────────────────────────────────────
    await step(page, "15", async () => {
      await humanClick(
        page,
        page.getByRole("link", { name: /^Evaluation$/i })
      );
      await page.waitForURL(/\/evaluation/, { timeout: 20_000 });
      await caption(
        page,
        "Component-level evaluation. Mock values until the model team publishes results"
      );
      await pause(1800);
      await shot(
        page,
        "15",
        "evaluation",
        "Component-level evaluation. Mock values until the model team publishes results"
      );
    });

    // ── 16 Settings ─────────────────────────────────────────────────
    await step(page, "16", async () => {
      await humanClick(page, page.getByRole("link", { name: /^Settings$/i }));
      await page.waitForURL(/\/settings/, { timeout: 20_000 });
      await page.getByText(/role-based access|permissions/i).first().waitFor();
      await caption(page, "Role switcher and permissions matrix");
      await pause(1600);
      await shot(
        page,
        "16",
        "settings",
        "Role switcher and permissions matrix"
      );
    });

    // ── 17 Dark mode shots ──────────────────────────────────────────
    await step(page, "17", async () => {
      await humanClick(page, page.getByTestId("theme-dark"));
      await pause(1000);

      if (!demoCaseId) throw new Error("demoCaseId missing for dark screenshots");

      // In-app navigation via case card (same session store)
      await humanClick(page, page.getByRole("link", { name: /^Cases$/i }));
      await page.waitForURL(/\/cases$/, { timeout: 20_000 });
      await humanClick(page, page.getByTestId(`case-card-${demoCaseId}`));
      await pause(1000);
      await humanClick(
        page,
        page.getByRole("link", { name: /^Comparison$/i })
      );
      await page.waitForURL(/\/comparison/, { timeout: 20_000 });
      await caption(page, "Dark mode: comparison review");
      await pause(1500);
      await shot(page, "17a", "dark-comparison", "Dark mode: comparison review");

      await humanClick(
        page,
        page.getByRole("link", { name: /^Transcripts$/i })
      );
      await page.waitForURL(/\/transcripts/, { timeout: 20_000 });
      await caption(page, "Dark mode: transcripts");
      await pause(1500);
      await shot(page, "17b", "dark-transcripts", "Dark mode: transcripts");

      // Restore light before mobile shots
      await humanClick(page, page.getByRole("link", { name: /^Settings$/i }));
      await page.waitForURL(/\/settings/, { timeout: 20_000 });
      await humanClick(page, page.getByTestId("theme-light"));
      await pause(600);
    });

    // ── 18 Mobile ───────────────────────────────────────────────────
    await step(page, "18", async () => {
      if (!demoCaseId) throw new Error("demoCaseId missing for mobile screenshots");

      await page.setViewportSize(MOBILE);
      await pause(500);

      await humanClick(page, page.getByRole("link", { name: /^Cases$/i }));
      await page.waitForURL(/\/cases$/, { timeout: 20_000 });
      await caption(page, "Mobile: case dashboard");
      await pause(1400);
      await shot(page, "18a", "mobile-cases", "Mobile: case dashboard");

      await humanClick(page, page.getByTestId(`case-card-${demoCaseId}`));
      await pause(800);
      await humanClick(
        page,
        page.getByRole("link", { name: /^Comparison$/i })
      );
      await page.waitForURL(/\/comparison/, { timeout: 20_000 });
      await caption(page, "Mobile: comparison review");
      await pause(1400);
      await shot(page, "18b", "mobile-comparison", "Mobile: comparison review");

      await page.setViewportSize(VIEWPORT);
      await pause(600);
      await caption(page, "");
    });

    // Final banned-word scan on last page
    try {
      const bodyText = await page.locator("body").innerText();
      assertNoBannedWords(bodyText);
    } catch {
      /* ignore */
    }

    await pause(800);
    await page.close();
    await context.close();
    await browser.close();
    browser = null;

    // Rename video
    const webmFinal = join(VIDEO_DIR, "trustory-demo.webm");
    const mp4Final = join(VIDEO_DIR, "trustory-demo.mp4");
    const videos = readdirSync(VIDEO_DIR).filter((f) => f.endsWith(".webm"));
    if (videos.length === 0) {
      console.warn("No webm video produced.");
    } else {
      const src = join(VIDEO_DIR, videos[0]);
      if (src !== webmFinal) {
        if (existsSync(webmFinal)) rmSync(webmFinal);
        renameSync(src, webmFinal);
      }
      console.log(`Video: ${webmFinal}`);
      if (hasFfmpeg()) {
        try {
          convertToMp4(webmFinal, mp4Final);
          console.log(`MP4:   ${mp4Final}`);
        } catch (e) {
          console.warn("ffmpeg conversion failed:", e.message || e);
        }
      } else {
        console.log(
          "Note: ffmpeg not found on PATH; skipped MP4 conversion. WebM is available."
        );
      }
    }

    writeContactSheet();

    console.log("\n── Demo summary ──");
    console.log(`Screenshots: ${shotIndex.length} → ${SHOTS}`);
    console.log(`Contact sheet: ${join(OUT, "index.html")}`);
    if (failedSteps.length) {
      console.log(`Failed steps (${failedSteps.length}):`);
      for (const f of failedSteps) console.log(`  - ${f}`);
      process.exitCode = 1;
    } else {
      console.log("Failed steps: none");
    }
  } finally {
    if (browser) {
      try {
        await browser.close();
      } catch {
        /* ignore */
      }
    }
    stopServer(server);
    await pause(800);
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
