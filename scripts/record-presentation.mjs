/**
 * TruStory narrated presentation recorder (1920x1080).
 * Produces video, narration audio, chapters, SRT, and polished screenshots.
 *
 * Usage: npm run presentation
 */
import { spawn, execSync, execFileSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  readdirSync,
  renameSync,
  rmSync,
  writeFileSync,
  readFileSync,
  copyFileSync,
  statSync,
} from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import http from "node:http";

const __dirname = dirname(fileURLToPath(import.meta.url));
const ROOT = join(__dirname, "..");
const OUT = join(ROOT, "demo-output", "presentation");
const SHOTS = join(OUT, "screenshots");
const FULLPAGE = join(SHOTS, "fullpage");
const FRAMES = join(OUT, "frames");
const VIDEO_DIR = join(OUT, "video");
const AUDIO_DIR = join(OUT, "audio");
const NARRATION_PATH = join(OUT, "narration.json");
const PORT = 3101;
const BASE = `http://localhost:${PORT}`;
const STEP_TIMEOUT = 12_000;
const AUDIO_PAD_SEC = 0.6;

const VIEWPORT = { width: 1920, height: 1080 };
const MOBILE = { width: 390, height: 844 };

/** @type {{ nn: string, name: string, caption: string, file: string }[]} */
const shotIndex = [];
/** @type {string[]} */
const failedSteps = [];
/** @type {{ id: string, title: string, startSec: number, endSec: number, audioSec: number }[]} */
const chapterLog = [];

let recordingStartedAt = 0;
/** @type {Map<string, { path: string, duration: number, engine: string }>} */
const audioById = new Map();

function ensureDirs() {
  for (const d of [OUT, SHOTS, FULLPAGE, FRAMES, VIDEO_DIR, AUDIO_DIR]) {
    mkdirSync(d, { recursive: true });
  }
  for (const f of readdirSync(SHOTS)) {
    if (f.endsWith(".png") || f === "index.html") {
      try {
        rmSync(join(SHOTS, f), { force: true });
      } catch {
        /* ignore */
      }
    }
  }
  if (existsSync(FULLPAGE)) {
    for (const f of readdirSync(FULLPAGE)) {
      if (f.endsWith(".png")) rmSync(join(FULLPAGE, f), { force: true });
    }
  }
  if (existsSync(FRAMES)) {
    for (const f of readdirSync(FRAMES)) rmSync(join(FRAMES, f), { force: true });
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
    execSync("ffprobe -version", { stdio: "ignore" });
    return true;
  } catch {
    return false;
  }
}

function ffmpegInstallHelp() {
  return [
    "ffmpeg / ffprobe not found on PATH.",
    "Install options (Windows):",
    "  scoop install ffmpeg",
    "  winget install Gyan.FFmpeg",
    "  choco install ffmpeg",
    "Then reopen the terminal and run: npm run presentation",
  ].join("\n");
}

function probeDuration(filePath) {
  const out = execFileSync(
    "ffprobe",
    [
      "-v",
      "error",
      "-show_entries",
      "format=duration",
      "-of",
      "default=noprint_wrappers=1:nokey=1",
      filePath,
    ],
    { encoding: "utf8" }
  ).trim();
  const n = Number.parseFloat(out);
  if (!Number.isFinite(n) || n <= 0) {
    throw new Error(`Could not probe duration for ${filePath}: ${out}`);
  }
  return n;
}

function escapeHtml(s) {
  return String(s)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function formatTs(sec) {
  const s = Math.max(0, sec);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  const whole = Math.floor(r);
  const ms = Math.round((r - whole) * 1000);
  const pad = (n, w = 2) => String(n).padStart(w, "0");
  return `${pad(h)}:${pad(m)}:${pad(whole)},${pad(ms, 3)}`;
}

function formatChapterTs(sec) {
  const s = Math.max(0, Math.floor(sec));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(h)}:${pad(m)}:${pad(r)}`;
}

async function pause(ms) {
  await new Promise((r) => setTimeout(r, ms));
}

function nowOffsetSec() {
  return (Date.now() - recordingStartedAt) / 1000;
}

// ── TTS ─────────────────────────────────────────────────────────────

function generateWithEdgeTts(text, outPath) {
  const py = `
import asyncio, edge_tts, sys
async def main():
    communicate = edge_tts.Communicate(sys.argv[1], "en-US-AriaNeural")
    await communicate.save(sys.argv[2])
asyncio.run(main())
`;
  const pyPath = join(AUDIO_DIR, "_edge_tts_once.py");
  writeFileSync(pyPath, py, "utf8");
  execFileSync("python", [pyPath, text, outPath], {
    stdio: ["ignore", "pipe", "pipe"],
    timeout: 120_000,
  });
}

function generateWithSapi(text, outPath) {
  const wavPath = outPath.replace(/\.mp3$/i, ".wav");
  const ps = `
Add-Type -AssemblyName System.Speech
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$synth.Rate = 0
$synth.Volume = 100
$synth.SetOutputToWaveFile(${JSON.stringify(wavPath)})
$synth.Speak(${JSON.stringify(text)})
$synth.Dispose()
`;
  const psPath = join(AUDIO_DIR, "_sapi_once.ps1");
  writeFileSync(psPath, ps, "utf8");
  execFileSync(
    "powershell",
    ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", psPath],
    { stdio: ["ignore", "pipe", "pipe"], timeout: 120_000 }
  );
  execFileSync(
    "ffmpeg",
    ["-y", "-i", wavPath, "-codec:a", "libmp3lame", "-q:a", "4", outPath],
    { stdio: "ignore" }
  );
}

function generateAllNarration(entries) {
  let engineUsed = null;
  const force = process.env.TRUSTORY_FORCE_TTS === "1";
  for (let i = 0; i < entries.length; i++) {
    const entry = entries[i];
    const outPath = join(AUDIO_DIR, `${String(i).padStart(2, "0")}-${entry.id}.mp3`);
    let engine = "edge-tts";
    if (existsSync(outPath) && !force) {
      engine = "cached";
      if (!engineUsed) engineUsed = "cached (set TRUSTORY_FORCE_TTS=1 to regenerate)";
    } else {
      try {
        generateWithEdgeTts(entry.text, outPath);
        if (!engineUsed || engineUsed.startsWith("cached")) {
          engineUsed = "edge-tts (en-US-AriaNeural)";
        }
      } catch (e) {
        const msg = e instanceof Error ? e.message : String(e);
        console.warn(`  edge-tts failed for ${entry.id}: ${msg.split("\n")[0]}`);
        console.warn("  Falling back to Windows SAPI (System.Speech.Synthesis)…");
        generateWithSapi(entry.text, outPath);
        engine = "sapi";
        engineUsed = "Windows SAPI (System.Speech.Synthesis)";
      }
    }
    const duration = probeDuration(outPath);
    audioById.set(entry.id, { path: outPath, duration, engine });
    console.log(
      `  audio ${entry.id}: ${duration.toFixed(2)}s (${engine})`
    );
  }
  console.log(`TTS engine used: ${engineUsed}`);
  return engineUsed;
}

function sectionTargetSec(entry) {
  const audio = audioById.get(entry.id);
  const audioNeed = (audio?.duration ?? 0) + AUDIO_PAD_SEC;
  const minSec = Number(entry.minSec) || 0;
  return Math.max(minSec, audioNeed);
}

async function holdUntilSectionEnd(startOffsetSec, entry) {
  const target = sectionTargetSec(entry);
  for (;;) {
    const elapsed = nowOffsetSec() - startOffsetSec;
    if (elapsed >= target) break;
    await pause(Math.min(200, (target - elapsed) * 1000));
  }
}

// ── Demo chrome (cursor, caption, chapter, cards) ───────────────────

function installDemoChromeInPage() {
  if (window.__trustoryPresentationInjected && document.getElementById("demo-card-overlay")) {
    return;
  }

  if (!document.getElementById("demo-presentation-style")) {
    const style = document.createElement("style");
    style.id = "demo-presentation-style";
    style.textContent = `
    #demo-cursor {
      position: fixed; z-index: 2147483646; width: 20px; height: 20px;
      margin-left: -10px; margin-top: -10px; border-radius: 9999px;
      background: rgba(20, 184, 166, 0.9); border: 2px solid #fff;
      box-shadow: 0 2px 10px rgba(15, 23, 42, 0.4);
      pointer-events: none; transition: transform 40ms linear;
    }
    #demo-ripple {
      position: fixed; z-index: 2147483645; width: 14px; height: 14px;
      margin-left: -7px; margin-top: -7px; border-radius: 9999px;
      border: 2px solid rgba(20, 184, 166, 0.95);
      pointer-events: none; opacity: 0; transform: scale(0.4);
    }
    #demo-ripple.burst { animation: demo-ripple 480ms ease-out forwards; }
    @keyframes demo-ripple {
      0% { opacity: 0.95; transform: scale(0.4); }
      100% { opacity: 0; transform: scale(3.4); }
    }
    #demo-caption {
      position: fixed; left: 50%; transform: translateX(-50%);
      bottom: 64px; z-index: 2147483644;
      max-width: min(820px, calc(100vw - 48px));
      padding: 10px 18px; border-radius: 9999px;
      background: rgba(15, 23, 42, 0.9); color: #fff;
      font: 500 14px/1.35 Inter, system-ui, sans-serif;
      letter-spacing: 0.01em; text-align: center;
      pointer-events: none; box-shadow: 0 4px 22px rgba(15, 23, 42, 0.28);
      opacity: 0; transition: opacity 220ms ease;
    }
    #demo-caption.visible { opacity: 1; }
    #demo-chapter {
      position: fixed; left: 28px; bottom: 64px; z-index: 2147483644;
      padding: 8px 14px; border-radius: 10px;
      background: rgba(15, 23, 42, 0.88); color: #e2e8f0;
      font: 600 13px/1.3 Inter, system-ui, sans-serif;
      pointer-events: none; box-shadow: 0 4px 18px rgba(15, 23, 42, 0.25);
      opacity: 0; transition: opacity 220ms ease;
      border: 1px solid rgba(20, 184, 166, 0.45);
    }
    #demo-chapter.visible { opacity: 1; }
    #demo-chapter .num { color: #5eead4; margin-right: 8px; }
    #demo-card-overlay {
      position: fixed; inset: 0; z-index: 2147483647;
      display: none; align-items: center; justify-content: center;
      background:
        radial-gradient(ellipse at 20% 20%, rgba(20,184,166,0.18), transparent 50%),
        radial-gradient(ellipse at 80% 80%, rgba(30,58,138,0.35), transparent 55%),
        linear-gradient(145deg, #0f172a 0%, #1e293b 55%, #0f172a 100%);
      color: #f8fafc; opacity: 0; transition: opacity 500ms ease;
      font-family: Inter, system-ui, sans-serif;
      padding: 48px; box-sizing: border-box;
    }
    #demo-card-overlay .card-inner {
      max-width: 960px; width: 100%; text-align: left;
    }
    #demo-card-overlay .brand {
      font-size: 3.4rem; font-weight: 700; letter-spacing: -0.03em;
      color: #5eead4; margin: 0 0 12px;
    }
    #demo-card-overlay .headline {
      font-size: 1.65rem; font-weight: 560; line-height: 1.35;
      margin: 0 0 18px; color: #f1f5f9;
    }
    #demo-card-overlay .sub {
      font-size: 1.05rem; color: #94a3b8; margin: 0 0 10px; line-height: 1.5;
    }
    #demo-card-overlay .meta {
      margin-top: 28px; font-size: 0.95rem; color: #cbd5e1; line-height: 1.6;
    }
    #demo-card-overlay .lines { list-style: none; padding: 0; margin: 18px 0 0; }
    #demo-card-overlay .lines li {
      position: relative; padding: 12px 0 12px 22px;
      font-size: 1.25rem; line-height: 1.45; color: #e2e8f0;
      border-bottom: 1px solid rgba(148,163,184,0.18);
    }
    #demo-card-overlay .lines li::before {
      content: ""; position: absolute; left: 0; top: 1.15em;
      width: 8px; height: 8px; border-radius: 9999px; background: #14b8a6;
    }
    #demo-card-overlay .section-label {
      font-size: 0.8rem; letter-spacing: 0.12em; text-transform: uppercase;
      color: #5eead4; font-weight: 600; margin: 0 0 14px;
    }
    #demo-card-overlay .cols {
      display: grid; grid-template-columns: 1fr 1fr; gap: 32px; margin-top: 8px;
    }
    #demo-card-overlay .cols h3 {
      margin: 0 0 10px; font-size: 1.1rem; color: #5eead4;
    }
    #demo-card-overlay .cols p {
      margin: 0; font-size: 1.05rem; line-height: 1.55; color: #e2e8f0;
    }
    #demo-card-overlay .footnote {
      margin-top: 28px; font-size: 0.95rem; color: #94a3b8; line-height: 1.5;
    }`;
    document.documentElement.appendChild(style);
  }

  const ensureEl = (id, html) => {
    let el = document.getElementById(id);
    if (!el) {
      el = document.createElement("div");
      el.id = id;
      if (html) el.innerHTML = html;
      document.documentElement.appendChild(el);
    } else if (!el.isConnected) {
      document.documentElement.appendChild(el);
    }
    return el;
  };

  const cursor = ensureEl("demo-cursor");
  const ripple = ensureEl("demo-ripple");
  ensureEl("demo-caption");
  ensureEl("demo-chapter");
  ensureEl("demo-card-overlay", '<div class="card-inner"></div>');

  if (!window.__trustoryPresentationListeners) {
    window.__trustoryPresentationListeners = true;
    window.addEventListener(
      "mousemove",
      (e) => {
        cursor.style.left = e.clientX + "px";
        cursor.style.top = e.clientY + "px";
      },
      true
    );
    window.addEventListener(
      "mousedown",
      (e) => {
        ripple.style.left = e.clientX + "px";
        ripple.style.top = e.clientY + "px";
        ripple.classList.remove("burst");
        void ripple.offsetWidth;
        ripple.classList.add("burst");
      },
      true
    );
  }

  window.__demoCaption = (text) => {
    const el = document.getElementById("demo-caption");
    if (!el) return;
    el.textContent = text || "";
    el.classList.toggle("visible", Boolean(text));
  };

  window.__demoChapter = (label) => {
    const el = document.getElementById("demo-chapter");
    if (!el) return;
    if (!label) {
      el.classList.remove("visible");
      el.textContent = "";
      return;
    }
    const parts = String(label).split(" · ");
    if (parts.length >= 2) {
      el.innerHTML =
        '<span class="num">' +
        parts[0] +
        "</span>" +
        parts.slice(1).join(" · ");
    } else {
      el.textContent = label;
    }
    el.classList.add("visible");
  };

  window.__demoSetChromeVisible = (visible) => {
    for (const id of [
      "demo-cursor",
      "demo-ripple",
      "demo-caption",
      "demo-chapter",
    ]) {
      const el = document.getElementById(id);
      if (el) el.style.visibility = visible ? "" : "hidden";
    }
  };

  window.__demoShowCard = (html) => {
    let el = document.getElementById("demo-card-overlay");
    if (!el) {
      el = document.createElement("div");
      el.id = "demo-card-overlay";
      el.innerHTML = '<div class="card-inner"></div>';
      document.documentElement.appendChild(el);
    }
    const inner = el.querySelector(".card-inner");
    if (inner) inner.innerHTML = html;
    el.style.display = "flex";
    el.style.opacity = "1";
  };

  window.__demoHideCard = () =>
    new Promise((resolve) => {
      const el = document.getElementById("demo-card-overlay");
      if (!el) {
        resolve();
        return;
      }
      el.style.opacity = "0";
      setTimeout(() => {
        el.style.display = "none";
        resolve();
      }, 520);
    });

  window.__trustoryPresentationInjected = true;
}

async function ensureDemoChrome(page) {
  await page.evaluate(installDemoChromeInPage);
}

async function caption(page, text) {
  await ensureDemoChrome(page);
  await page.evaluate((t) => {
    if (typeof window.__demoCaption === "function") window.__demoCaption(t);
  }, text);
}

async function setChapter(page, label) {
  await ensureDemoChrome(page);
  await page.evaluate((t) => {
    if (typeof window.__demoChapter === "function") window.__demoChapter(t);
  }, label);
}

async function setChromeVisible(page, visible) {
  await ensureDemoChrome(page);
  await page.evaluate((v) => {
    if (typeof window.__demoSetChromeVisible === "function") {
      window.__demoSetChromeVisible(v);
    }
  }, visible);
}

async function showCard(page, html) {
  await ensureDemoChrome(page);
  await page.evaluate((h) => {
    if (typeof window.__demoShowCard === "function") window.__demoShowCard(h);
  }, html);
  await page.locator("#demo-card-overlay").waitFor({ state: "visible", timeout: 5_000 });
}

async function hideCard(page) {
  await page.evaluate(async () => {
    if (typeof window.__demoHideCard === "function") await window.__demoHideCard();
  });
}

async function moveTo(page, locator) {
  const box = await locator.boundingBox();
  if (!box) return;
  const x = box.x + box.width / 2;
  const y = box.y + Math.min(box.height / 2, 28);
  await page.mouse.move(x, y, { steps: 22 });
  await pause(100);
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
  await locator.pressSequentially(text, { delay: 22 });
}

async function smoothScroll(page, dy) {
  await page.evaluate(async (delta) => {
    const el =
      document.querySelector("main") ||
      document.scrollingElement ||
      document.documentElement;
    const steps = 28;
    const start = el.scrollTop;
    for (let i = 1; i <= steps; i++) {
      el.scrollTop = start + (delta * i) / steps;
      await new Promise((r) => requestAnimationFrame(r));
    }
  }, dy);
}

async function settle(page, ms = 500) {
  await page.waitForLoadState("networkidle").catch(() => {});
  await pause(ms);
}

async function shot(page, nn, name, captionText, opts = {}) {
  const file = `${nn}-${name}.png`;
  const path = join(opts.dir || SHOTS, file);
  await setChromeVisible(page, false);
  await settle(page);
  await page.screenshot({
    path,
    fullPage: Boolean(opts.fullPage),
  });
  await setChromeVisible(page, true);
  if (!opts.fullPage) {
    shotIndex.push({ nn, name, caption: captionText || name, file });
  }
  console.log(`  ✓ screenshot ${opts.fullPage ? "fullpage/" : ""}${file}`);
  return path;
}

async function failShot(page, nn, err) {
  const file = `FAILED-${nn}.png`;
  try {
    await setChromeVisible(page, false);
    await page.screenshot({ path: join(SHOTS, file), fullPage: false });
    await setChromeVisible(page, true);
  } catch {
    /* ignore */
  }
  failedSteps.push(`${nn}: ${err}`);
  console.warn(`  ⚠ Step ${nn} failed: ${err}`);
}

async function step(page, nn, fn) {
  try {
    await fn();
  } catch (e) {
    const msg = e instanceof Error ? e.message : String(e);
    await failShot(page, nn, msg.split("\n")[0]);
  }
}

function beginSection(entry) {
  const startSec = nowOffsetSec();
  chapterLog.push({
    id: entry.id,
    title: entry.title,
    startSec,
    endSec: startSec,
    audioSec: audioById.get(entry.id)?.duration ?? 0,
  });
  console.log(`▶ ${entry.id} @ ${startSec.toFixed(2)}s`);
  return startSec;
}

function endSection(entry, startSec) {
  const endSec = nowOffsetSec();
  const row = chapterLog.find((c) => c.id === entry.id && c.startSec === startSec);
  if (row) row.endSec = endSec;
  console.log(`■ ${entry.id} ended @ ${endSec.toFixed(2)}s (${(endSec - startSec).toFixed(2)}s)`);
}

function cardTitleHtml() {
  return `
    <p class="brand">TruStory</p>
    <p class="headline">AI-assisted interrogation statement comparison for the Mississippi Department of Public Safety</p>
    <p class="sub">Proof of concept · Synthetic test data</p>
    <p class="meta">Nezha Amine · Cedric Roberson · Carson Kratky</p>
  `;
}

function cardProblemHtml() {
  return `
    <p class="section-label">The problem</p>
    <ul class="lines">
      <li>Investigators review hours of recordings by hand.</li>
      <li>Inconsistencies across statements are easy to miss.</li>
      <li>TruStory surfaces candidates for human review, never conclusions.</li>
    </ul>
  `;
}

function cardClosingHtml() {
  return `
    <p class="brand">TruStory</p>
    <div class="cols">
      <div>
        <h3>What is built</h3>
        <p>The full interface, advisory only. Every flag is traceable to source and timestamp. A tamper-evident audit trail protects the record.</p>
      </div>
      <div>
        <h3>What is next</h3>
        <p>Connect the speech, speaker separation and comparison models. Validate on labeled synthetic data.</p>
      </div>
    </div>
    <p class="footnote">This demo runs on mock data until the model integration is done.</p>
  `;
}

function chapterLabel(entry) {
  if (!entry.chapter) return null;
  return `${entry.chapter} of ${entry.chapterTotal} · ${entry.title}`;
}

function writeContactSheet() {
  const cards = shotIndex
    .map(
      (s) => `
    <figure data-file="${escapeHtml(s.file)}">
      <button type="button" class="thumb" data-full="${escapeHtml(s.file)}" aria-label="Enlarge ${escapeHtml(s.nn)}">
        <img src="${escapeHtml(s.file)}" alt="${escapeHtml(s.nn)} ${escapeHtml(s.name)}" loading="lazy" />
      </button>
      <figcaption><strong>${escapeHtml(s.nn)}</strong> · ${escapeHtml(s.caption || s.name)}</figcaption>
    </figure>`
    )
    .join("\n");

  const html = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>TruStory presentation screenshots</title>
  <style>
    :root { color-scheme: light; --navy: #0f172a; --teal: #14b8a6; --bg: #f1f5f9; }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: Inter, system-ui, sans-serif; background: var(--bg); color: var(--navy); }
    header { padding: 28px 32px 12px; }
    h1 { margin: 0 0 6px; font-size: 1.45rem; }
    p { margin: 0; color: #475569; font-size: 0.92rem; }
    .grid { display: grid; gap: 20px; padding: 16px 32px 48px;
      grid-template-columns: repeat(auto-fill, minmax(340px, 1fr)); }
    figure { margin: 0; background: #fff; border-radius: 12px; overflow: hidden;
      box-shadow: 0 1px 3px rgba(15,23,42,.08); }
    .thumb { display: block; width: 100%; padding: 0; border: 0; background: #e2e8f0; cursor: zoom-in; }
    img { display: block; width: 100%; height: auto; }
    figcaption { padding: 10px 12px 14px; font-size: 0.84rem; line-height: 1.4; }
    #lightbox {
      display: none; position: fixed; inset: 0; z-index: 50;
      background: rgba(15,23,42,.88); align-items: center; justify-content: center;
      padding: 24px; cursor: zoom-out;
    }
    #lightbox.open { display: flex; }
    #lightbox img {
      max-width: min(96vw, 1400px); max-height: 92vh; width: auto; height: auto;
      border-radius: 8px; box-shadow: 0 12px 40px rgba(0,0,0,.45);
    }
  </style>
</head>
<body>
  <header>
    <h1>TruStory presentation contact sheet</h1>
    <p>${shotIndex.length} screenshots · Advisory only · Synthetic test data · Click any image to enlarge</p>
  </header>
  <div class="grid">${cards}</div>
  <div id="lightbox" role="dialog" aria-modal="true" aria-label="Enlarged screenshot">
    <img alt="" />
  </div>
  <script>
    const lb = document.getElementById('lightbox');
    const img = lb.querySelector('img');
    document.querySelectorAll('.thumb').forEach((btn) => {
      btn.addEventListener('click', () => {
        img.src = btn.getAttribute('data-full');
        img.alt = btn.getAttribute('aria-label') || '';
        lb.classList.add('open');
      });
    });
    lb.addEventListener('click', () => lb.classList.remove('open'));
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') lb.classList.remove('open');
    });
  </script>
</body>
</html>`;
  writeFileSync(join(SHOTS, "index.html"), html, "utf8");
}

function writeChaptersJson() {
  writeFileSync(join(OUT, "chapters.json"), JSON.stringify(chapterLog, null, 2), "utf8");
}

function writeChaptersTxt() {
  const lines = chapterLog.map(
    (c) => `${formatChapterTs(c.startSec)} ${c.title}`
  );
  writeFileSync(join(OUT, "chapters.txt"), lines.join("\n") + "\n", "utf8");
}

function writeSrt(entries) {
  const blocks = [];
  let idx = 1;
  for (const entry of entries) {
    const row = chapterLog.find((c) => c.id === entry.id);
    if (!row) continue;
    const audio = audioById.get(entry.id);
    const end = Math.min(
      row.endSec,
      row.startSec + (audio?.duration ?? entry.minSec ?? 2)
    );
    blocks.push(
      `${idx}\n${formatTs(row.startSec)} --> ${formatTs(end)}\n${entry.text}\n`
    );
    idx += 1;
  }
  writeFileSync(join(OUT, "TruStory_Demo.srt"), blocks.join("\n"), "utf8");
}

function muxVideoWithAudio(webmPath, mp4Path, entries) {
  const inputs = ["-y", "-i", webmPath];
  const filters = [];
  const mixInputs = [];
  entries.forEach((entry, i) => {
    const audio = audioById.get(entry.id);
    const row = chapterLog.find((c) => c.id === entry.id);
    if (!audio || !row) return;
    inputs.push("-i", audio.path);
    const delayMs = Math.max(0, Math.round(row.startSec * 1000));
    const label = `a${i}`;
    filters.push(`[${i + 1}:a]adelay=${delayMs}|${delayMs},apad[a${i}]`);
    mixInputs.push(`[a${i}]`);
  });
  if (mixInputs.length === 0) {
    execFileSync(
      "ffmpeg",
      [
        "-y",
        "-i",
        webmPath,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-an",
        "-movflags",
        "+faststart",
        mp4Path,
      ],
      { stdio: "inherit" }
    );
    return;
  }
  const filterComplex =
    filters.join(";") +
    ";" +
    mixInputs.join("") +
    `amix=inputs=${mixInputs.length}:dropout_transition=0:normalize=0[aout]`;
  execFileSync(
    "ffmpeg",
    [
      ...inputs,
      "-filter_complex",
      filterComplex,
      "-map",
      "0:v",
      "-map",
      "[aout]",
      "-c:v",
      "libx264",
      "-preset",
      "veryfast",
      "-pix_fmt",
      "yuv420p",
      "-c:a",
      "aac",
      "-b:a",
      "192k",
      "-shortest",
      "-movflags",
      "+faststart",
      mp4Path,
    ],
    { stdio: "inherit" }
  );
}

function extractChapterFrames(mp4Path) {
  mkdirSync(FRAMES, { recursive: true });
  for (const row of chapterLog) {
    const out = join(FRAMES, `${row.id}.jpg`);
    const ss = Math.max(0, row.startSec + 0.35);
    try {
      execFileSync(
        "ffmpeg",
        [
          "-y",
          "-ss",
          String(ss),
          "-i",
          mp4Path,
          "-frames:v",
          "1",
          "-q:v",
          "2",
          out,
        ],
        { stdio: "ignore" }
      );
      console.log(`  frame ${row.id} @ ${ss.toFixed(2)}s`);
    } catch (e) {
      console.warn(`  frame extract failed for ${row.id}:`, e.message || e);
    }
  }
}

function zipScreenshots() {
  const zipPath = join(OUT, "TruStory_Screenshots.zip");
  if (existsSync(zipPath)) rmSync(zipPath, { force: true });
  // PowerShell Compress-Archive from inside screenshots so zip root has pngs, fullpage, index.html
  const ps = `
$src = ${JSON.stringify(SHOTS)}
$dest = ${JSON.stringify(zipPath)}
if (Test-Path $dest) { Remove-Item $dest -Force }
Compress-Archive -Path (Join-Path $src '*') -DestinationPath $dest -Force
`;
  const psPath = join(OUT, "_zip_screenshots.ps1");
  writeFileSync(psPath, ps, "utf8");
  execFileSync(
    "powershell",
    ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", psPath],
    { stdio: "inherit" }
  );
  rmSync(psPath, { force: true });
  return zipPath;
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

// ── Main walkthrough ────────────────────────────────────────────────

async function main() {
  console.log("TruStory presentation recorder (1920x1080)");
  ensureDirs();

  if (!hasFfmpeg()) {
    console.error(ffmpegInstallHelp());
    process.exit(1);
  }

  if (!existsSync(NARRATION_PATH)) {
    console.error(`Missing narration file: ${NARRATION_PATH}`);
    process.exit(1);
  }
  /** @type {any[]} */
  const narration = JSON.parse(
    readFileSync(NARRATION_PATH, "utf8").replace(/^\uFEFF/, "")
  );
  console.log(`Narration entries: ${narration.length}`);
  console.log("Generating narration audio…");
  generateAllNarration(narration);

  const byId = Object.fromEntries(narration.map((e) => [e.id, e]));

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
    });
    await context.addInitScript(installDemoChromeInPage);
    const page = await context.newPage();
    page.setDefaultTimeout(STEP_TIMEOUT);
    // Playwright video starts when the page is created; chapter offsets must match.
    recordingStartedAt = Date.now();

    let demoCaseId = null;

    // Warm the app (one SPA session so the in-memory mock store persists)
    await page.goto(`${BASE}/cases`, { waitUntil: "domcontentloaded" });
    await page.getByTestId("cases-dashboard").waitFor({ state: "visible" });
    await ensureDemoChrome(page);

    // ── Title card ──────────────────────────────────────────────────
    {
      const entry = byId.title;
      const start = beginSection(entry);
      await showCard(page, cardTitleHtml());
      await pause(500);
      await holdUntilSectionEnd(start, entry);
      await hideCard(page);
      endSection(entry, start);
    }

    // ── Problem card ────────────────────────────────────────────────
    {
      const entry = byId.problem;
      const start = beginSection(entry);
      await showCard(page, cardProblemHtml());
      await pause(500);
      await holdUntilSectionEnd(start, entry);
      await hideCard(page);
      endSection(entry, start);
    }

    // ── Ch 1: Dashboard ─────────────────────────────────────────────
    await step(page, "01", async () => {
      const entry = byId.ch01;
      const start = beginSection(entry);
      await setChapter(page, chapterLabel(entry));
      await caption(page, "Case dashboard: open cases and review status");
      // Client-side nav only after warm-up (full reload would reset mock store later)
      await humanClick(page, page.getByRole("link", { name: /^Cases$/i }));
      await page.getByTestId("cases-dashboard").waitFor({ state: "visible" });
      await pause(1800);
      await shot(page, "01", "cases-dashboard", "Cases dashboard (full viewport)");
      await holdUntilSectionEnd(start, entry);
      endSection(entry, start);
    });

    // ── Ch 2: New case ──────────────────────────────────────────────
    await step(page, "02", async () => {
      const entry = byId.ch02;
      const start = beginSection(entry);
      await setChapter(page, chapterLabel(entry));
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
      await pause(1600);
      await shot(page, "02", "new-case-details", "New case details form");

      await humanClick(
        page,
        page.getByRole("button", { name: /continue to upload/i })
      );
      await page.getByTestId("file-dropzone").waitFor({ state: "visible" });
      await caption(page, "Drag and drop videos and written statements");
      await pause(1600);
      await shot(page, "03", "upload-empty", "Upload zone empty");

      await humanClick(page, page.getByTestId("load-demo-case"));
      await page.getByText(/uploaded statements/i).waitFor({ state: "visible" });
      await pause(1600);
      await caption(page, "Speaker, role, hash chips, and ready checklist");
      await smoothScroll(page, 140);
      await pause(900);
      const analyze = page.getByTestId("analyze-statements");
      await analyze.scrollIntoViewIfNeeded();
      await moveTo(page, analyze);
      await pause(1200);
      await shot(
        page,
        "04",
        "uploaded-ready",
        "Uploaded files with speaker, role, hash chips, and checklist"
      );
      await holdUntilSectionEnd(start, entry);
      endSection(entry, start);
    });

    // ── Ch 3: Pipeline ──────────────────────────────────────────────
    await step(page, "05", async () => {
      const entry = byId.ch03;
      const start = beginSection(entry);
      await setChapter(page, chapterLabel(entry));
      await caption(page, "Analysis pipeline running");
      await humanClick(page, page.getByTestId("analyze-statements"));
      await page.waitForURL(/\/processing/, { timeout: 30_000 });
      const m = page.url().match(/\/cases\/([^/]+)\/processing/);
      if (m) demoCaseId = m[1];
      console.log(`  Demo case id: ${demoCaseId}`);
      await pause(3500);
      await shot(page, "05", "processing-mid", "Processing mid-run");
      await page
        .getByTestId("review-results")
        .or(page.getByRole("link", { name: /review results/i }))
        .waitFor({ state: "visible", timeout: 90_000 });
      await page
        .getByText(/integrity seal|pipeline finished/i)
        .first()
        .waitFor({ state: "visible", timeout: 15_000 })
        .catch(() => {});
      await pause(1800);
      await shot(
        page,
        "06",
        "processing-complete",
        "Processing complete with Integrity seal stage"
      );
      await holdUntilSectionEnd(start, entry);
      endSection(entry, start);
    });

    // Helper: open the demo case overview via Cases list (processing page hides tabs)
    async function openDemoCaseOverview() {
      if (!demoCaseId) throw new Error("demoCaseId missing");
      await humanClick(page, page.getByRole("link", { name: /^Cases$/i }));
      await page.waitForURL(/\/cases$/, { timeout: 20_000 });
      await page.getByTestId(`case-card-${demoCaseId}`).waitFor({
        state: "visible",
        timeout: 20_000,
      });
      await humanClick(page, page.getByTestId(`case-card-${demoCaseId}`));
      await page.waitForURL(new RegExp(`/cases/${demoCaseId}/?$`), {
        timeout: 20_000,
      });
      await page.getByTestId("case-overview-hero").waitFor({
        state: "visible",
        timeout: 20_000,
      });
    }

    async function caseNav(label) {
      const link = page
        .getByRole("navigation", { name: /Case sections/i })
        .getByRole("link", { name: new RegExp(`^${label}$`, "i") });
      await humanClick(page, link);
    }

    // Case overview (screenshot 07) before comparison
    await step(page, "07", async () => {
      await openDemoCaseOverview();
      await page
        .getByTestId("relationship-map")
        .waitFor({ state: "visible", timeout: 10_000 })
        .catch(() => {});
      await caption(page, "Case overview with statement relationship map");
      await pause(1600);
      await shot(
        page,
        "07",
        "case-overview",
        "Case overview with statement relationship map"
      );
    });

    // ── Ch 4: Comparison ────────────────────────────────────────────
    {
      const entry = byId.ch04;
      const start = beginSection(entry);
      await setChapter(page, chapterLabel(entry));
      await step(page, "08", async () => {
        if (!page.url().includes("/comparison")) {
          await caseNav("Comparison");
          await page.waitForURL(/\/comparison/, { timeout: 20_000 });
        }
        await page.getByTestId("summary-strip").waitFor({ state: "visible" });
        await caption(page, "Comparison summary and flagged items");
        await pause(1200);
        await shot(
          page,
          "08",
          "comparison-overview",
          "Comparison overview (summary strip and flag list)"
        );

        const departure = page
          .locator('[data-flag-topic*="Departure"]')
          .or(page.getByRole("button", { name: /Departure \/ sighting time/i }))
          .first();
        await humanClick(page, departure);
        await page.getByTestId("flag-detail").waitFor({ state: "visible" });
        await page.getByTestId("why-flagged-panel").waitFor({ state: "visible" });
        await caption(page, "Highlighted differences: 21:30 vs 22:15");
        await pause(1400);
        await shot(
          page,
          "09",
          "flag-detail",
          "Flag detail with highlighted differences and Why this was flagged"
        );

        const play = page.getByTestId("play-excerpt").first();
        await humanClick(page, play);
        await caption(page, "Play excerpt linked to speaker and timestamp");
        await pause(1800);
        await shot(page, "10", "play-excerpt", "Play excerpt open");

        const sync = page.getByTestId("sync-play");
        await humanClick(page, sync);
        await page.getByTestId("sync-play-bar").waitFor({ state: "visible" });
        await caption(page, "Sync play with mini diff header");
        await pause(1600);
        await shot(page, "11", "sync-play", "Sync play with mini diff header");

        await humanClick(page, page.getByRole("tab", { name: /^Timeline$/i }));
        await caption(page, "Timeline view");
        await pause(1100);
        await shot(page, "12", "timeline", "Timeline view");

        await humanClick(
          page,
          page.getByRole("tab", { name: /Claims matrix/i })
        );
        await caption(page, "Claims matrix across speakers");
        await pause(1100);
        await shot(page, "13", "claims-matrix", "Claims matrix view");

        await humanClick(page, page.getByRole("tab", { name: /^Flags$/i }));
        await pause(500);
      });
      await holdUntilSectionEnd(start, entry);
      endSection(entry, start);
    }

    // ── Ch 5: Reviewer actions ──────────────────────────────────────
    {
      const entry = byId.ch05;
      const start = beginSection(entry);
      await setChapter(page, chapterLabel(entry));
      await step(page, "14", async () => {
        if (!page.url().includes("/comparison")) {
          await caseNav("Comparison");
          await page.waitForURL(/\/comparison/, { timeout: 20_000 });
        }
        const departure = page.locator('[data-flag-topic*="Departure"]').first();
        if (await departure.count()) await humanClick(page, departure);
        await pause(700);
        await humanClick(
          page,
          page.getByRole("button", { name: /confirm flag/i })
        );
        await page
          .getByText(/flag confirmed/i)
          .waitFor({ timeout: 8_000 })
          .catch(() => {});
        await pause(1100);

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
        await page
          .getByText(/note saved/i)
          .waitFor({ timeout: 8_000 })
          .catch(() => {});
        await caption(page, "Confirm flags and add investigator notes");
        await pause(1100);
        await shot(
          page,
          "14",
          "flag-review",
          "Flag review (confirmed flag with note and toast)"
        );
      });
      await holdUntilSectionEnd(start, entry);
      endSection(entry, start);
    }

    // ── Ch 6: Transcripts ───────────────────────────────────────────
    {
      const entry = byId.ch06;
      const start = beginSection(entry);
      await setChapter(page, chapterLabel(entry));
      await step(page, "15", async () => {
        await caseNav("Transcripts");
        await page.waitForURL(/\/transcripts/, { timeout: 20_000 });
        await caption(page, "Video, waveform, and diarized transcript");
        await pause(1200);
        await shot(
          page,
          "15",
          "transcripts",
          "Transcripts with video, waveform and diarized transcript"
        );

        const segmentText = page
          .locator('[data-testid^="segment-row-"]')
          .first()
          .locator('[role="button"]')
          .first();
        await humanClick(page, segmentText);
        await pause(800);

        const row = page.locator('[data-testid^="segment-row-"]').nth(1);
        await row.scrollIntoViewIfNeeded();
        await row.hover();
        await pause(400);
        const editBtn = row.getByRole("button", { name: /edit segment/i });
        await moveTo(page, editBtn);
        await editBtn.click({ force: true, timeout: STEP_TIMEOUT });
        const textarea = row.locator("textarea");
        await textarea.waitFor({ state: "visible", timeout: STEP_TIMEOUT });
        await textarea.click();
        const original = await textarea.inputValue();
        const corrected = original.includes("Do you understand?")
          ? original.replace(
              "Do you understand?",
              "Do you understand your rights?"
            )
          : original.replace(/\.$/, "") + " (confirmed on review).";
        await textarea.fill("");
        await textarea.pressSequentially(corrected, {
          delay: 26,
          timeout: 45_000,
        });
        await humanClick(page, row.getByRole("button", { name: /^Save$/i }));
        await page.getByTestId("edited-badge").first().waitFor({
          state: "visible",
          timeout: 15_000,
        });
        await caption(page, "Edited badge after transcript correction");
        await pause(1000);
        await shot(
          page,
          "16",
          "transcripts-edited",
          "Transcripts with an edited segment and Edited badge"
        );
      });
      await holdUntilSectionEnd(start, entry);
      endSection(entry, start);
    }

    // ── Ch 7: Report ────────────────────────────────────────────────
    {
      const entry = byId.ch07;
      const start = beginSection(entry);
      await setChapter(page, chapterLabel(entry));
      await step(page, "17", async () => {
        await caseNav("Report");
        await page.waitForURL(/\/report/, { timeout: 20_000 });
        await caption(page, "Advisory comparison report");
        await pause(1200);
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
        await shot(page, "17", "report-top", "Report (top of the document)");
        await shot(page, "17", "report-full", "Report full page", {
          fullPage: true,
          dir: FULLPAGE,
        });

        await smoothScroll(page, 900);
        await pause(1000);
        await smoothScroll(page, 700);
        await pause(1200);
        await shot(page, "18", "report-footer", "Report footer with hashes");
      });
      await holdUntilSectionEnd(start, entry);
      endSection(entry, start);
    }

    // ── Ch 8: Audit + Integrity ─────────────────────────────────────
    {
      const entry = byId.ch08;
      const start = beginSection(entry);
      await setChapter(page, chapterLabel(entry));
      await step(page, "19", async () => {
        await caseNav("Audit");
        await page.waitForURL(/\/audit/, { timeout: 20_000 });
        await caption(page, "Every action is logged for chain of custody");
        await pause(1100);
        await shot(page, "19", "audit-log", "Audit log");

        if (!demoCaseId) throw new Error("demoCaseId missing for integrity step");
        await caseNav("Integrity");
        await page.waitForURL(new RegExp(`/cases/${demoCaseId}/integrity`), {
          timeout: 20_000,
        });
        await page.getByTestId("integrity-view").waitFor({
          state: "visible",
          timeout: 20_000,
        });
        await caption(
          page,
          "Evidence Integrity Ledger: tamper-evident hash chain"
        );
        await pause(900);
        await shot(
          page,
          "20",
          "integrity-intact",
          "Integrity page, chain intact (before verify)"
        );

        const verifyBtn = page.getByTestId("verify-chain");
        await humanClick(page, verifyBtn);
        await pause(550);
        await shot(
          page,
          "21",
          "integrity-verify-mid",
          "Integrity verify animation midway"
        );
        await page
          .getByText(/events verified, no gaps/i)
          .waitFor({ state: "visible", timeout: 45_000 });
        await pause(700);
        await shot(page, "22", "integrity-verified", "Integrity verified (green)");

        await humanClick(page, page.getByTestId("simulate-tamper"));
        await pause(900);
        await humanClick(page, page.getByTestId("verify-chain"));
        await page.getByTestId("tamper-diff").waitFor({
          state: "visible",
          timeout: 45_000,
        });
        await caption(page, "Tampering detected: chain broken at altered entry");
        await pause(1000);
        await shot(
          page,
          "23",
          "integrity-tampered",
          "Integrity tampered (red failure with diff panel)"
        );

        await humanClick(page, page.getByTestId("restore-ledger"));
        await pause(900);
      });
      await holdUntilSectionEnd(start, entry);
      endSection(entry, start);
    }

    // ── Ch 9: Evaluation + Settings ─────────────────────────────────
    {
      const entry = byId.ch09;
      const start = beginSection(entry);
      await setChapter(page, chapterLabel(entry));
      await step(page, "24", async () => {
        await humanClick(
          page,
          page.getByRole("link", { name: /^Evaluation$/i })
        );
        await page.waitForURL(/\/evaluation/, { timeout: 20_000 });
        await caption(page, "Component-level evaluation (mock values)");
        await pause(1800);
        await shot(page, "24", "evaluation", "Evaluation dashboard");
        await shot(page, "24", "evaluation-full", "Evaluation full page", {
          fullPage: true,
          dir: FULLPAGE,
        });

        await humanClick(page, page.getByRole("link", { name: /^Settings$/i }));
        await page.waitForURL(/\/settings/, { timeout: 20_000 });
        await page.getByText(/role-based access|permissions/i).first().waitFor();
        await caption(page, "Roles and permissions matrix");
        await pause(1700);
        await shot(
          page,
          "25",
          "settings",
          "Settings with the permissions matrix"
        );
      });
      await holdUntilSectionEnd(start, entry);
      endSection(entry, start);
    }

    // ── Closing card (end of narrated video; extra shots recorded after) ─
    {
      const entry = byId.closing;
      const start = beginSection(entry);
      await setChapter(page, null);
      await caption(page, "");
      await showCard(page, cardClosingHtml());
      await holdUntilSectionEnd(start, entry);
      await hideCard(page);
      endSection(entry, start);
    }

    try {
      const bodyText = await page.locator("body").innerText();
      assertNoBannedWords(bodyText);
    } catch {
      /* ignore */
    }

    await pause(600);
    await page.close();
    await context.close();

    // Extra polished shots outside the narrated timeline (keeps video ~3 to 4 min)
    const shotContext = await browser.newContext({
      viewport: VIEWPORT,
      deviceScaleFactor: 2,
      colorScheme: "light",
    });
    await shotContext.addInitScript(installDemoChromeInPage);
    const shotPage = await shotContext.newPage();
    shotPage.setDefaultTimeout(STEP_TIMEOUT);

    await step(shotPage, "26", async () => {
      await shotPage.goto(`${BASE}/cases`, { waitUntil: "networkidle" });
      await ensureDemoChrome(shotPage);
      await shotPage.keyboard.press("Control+K");
      await shotPage.getByTestId("command-palette").waitFor({
        state: "visible",
        timeout: 8_000,
      });
      await pause(800);
      await shot(
        shotPage,
        "26",
        "command-palette",
        "Command palette open (Ctrl+K)"
      );
      await shotPage.keyboard.press("Escape");
    });

    await step(shotPage, "27", async () => {
      // Seeded Harbor Street case is available on a fresh client store
      await shotPage.goto(`${BASE}/cases`, { waitUntil: "networkidle" });
      await ensureDemoChrome(shotPage);

      await humanClick(
        shotPage,
        shotPage.getByRole("button", { name: /switch to dark mode/i })
      );
      await pause(700);

      // Prefer a ready case card (Harbor Street) over draft/processing
      const readyCard = shotPage
        .locator('[data-testid^="case-card-"]')
        .filter({ hasText: /Harbor Street|Ready/i })
        .first();
      const seededCard = (await readyCard.count())
        ? readyCard
        : shotPage.locator('[data-testid^="case-card-"]').first();
      await seededCard.waitFor({ state: "visible", timeout: 20_000 });
      await humanClick(shotPage, seededCard);
      await pause(700);
      await humanClick(
        shotPage,
        shotPage
          .getByRole("navigation", { name: /Case sections/i })
          .getByRole("link", { name: /^Comparison$/i })
      );
      await shotPage.waitForURL(/\/comparison/, { timeout: 20_000 });
      await pause(900);
      await shot(shotPage, "27", "dark-comparison", "Dark mode comparison");

      await humanClick(
        shotPage,
        shotPage
          .getByRole("navigation", { name: /Case sections/i })
          .getByRole("link", { name: /^Transcripts$/i })
      );
      await shotPage.waitForURL(/\/transcripts/, { timeout: 20_000 });
      await pause(900);
      await shot(shotPage, "28", "dark-transcripts", "Dark mode transcripts");

      await humanClick(
        shotPage,
        shotPage
          .getByRole("navigation", { name: /Case sections/i })
          .getByRole("link", { name: /^Integrity$/i })
      );
      await shotPage.waitForURL(/\/integrity/, { timeout: 20_000 });
      await shotPage.getByTestId("integrity-view").waitFor({ state: "visible" });
      await pause(900);
      await shot(shotPage, "29", "dark-integrity", "Dark mode integrity");

      await humanClick(
        shotPage,
        shotPage.getByRole("button", { name: /switch to light mode/i })
      );
      await pause(400);
    });

    await step(shotPage, "30", async () => {
      await shotPage.setViewportSize(MOBILE);
      await pause(400);
      await shotPage.goto(`${BASE}/cases`, { waitUntil: "networkidle" });
      await ensureDemoChrome(shotPage);
      await pause(900);
      await shot(
        shotPage,
        "30",
        "mobile-cases",
        "Mobile (390x844) cases dashboard"
      );

      const seededCard = shotPage.locator('[data-testid^="case-card-"]').first();
      await humanClick(shotPage, seededCard);
      await pause(600);
      await humanClick(
        shotPage,
        shotPage
          .getByRole("navigation", { name: /Case sections/i })
          .getByRole("link", { name: /^Comparison$/i })
      );
      await shotPage.waitForURL(/\/comparison/, { timeout: 20_000 });
      await pause(900);
      await shot(
        shotPage,
        "31",
        "mobile-comparison",
        "Mobile (390x844) comparison"
      );
      await shotPage.setViewportSize(VIEWPORT);
    });

    await shotPage.close();
    await shotContext.close();
    await browser.close();
    browser = null;

    // Finalize video + audio
    writeChaptersJson();
    writeChaptersTxt();
    writeSrt(narration);
    writeContactSheet();

    const webmFinal = join(VIDEO_DIR, "trustory-presentation.webm");
    const mp4Final = join(OUT, "TruStory_Demo.mp4");
    const videos = readdirSync(VIDEO_DIR).filter((f) => f.endsWith(".webm"));
    if (videos.length === 0) {
      throw new Error("No webm video produced by Playwright.");
    }
    const src = join(VIDEO_DIR, videos[0]);
    if (src !== webmFinal) {
      if (existsSync(webmFinal)) rmSync(webmFinal);
      renameSync(src, webmFinal);
    }
    console.log(`WebM: ${webmFinal}`);
    console.log("Muxing narration audio into MP4…");
    muxVideoWithAudio(webmFinal, mp4Final, narration);
    console.log(`MP4:  ${mp4Final}`);

    console.log("Extracting chapter frames…");
    extractChapterFrames(mp4Final);

    console.log("Zipping screenshots…");
    const zipPath = zipScreenshots();

    const mp4Stat = statSync(mp4Final);
    const duration = probeDuration(mp4Final);
    const failedPngs = readdirSync(SHOTS).filter((f) =>
      f.startsWith("FAILED-")
    );

    console.log("\n── Presentation summary ──");
    console.log(`Video: ${mp4Final}`);
    console.log(`Duration: ${duration.toFixed(1)}s (${(duration / 60).toFixed(2)} min)`);
    console.log(`Size: ${(mp4Stat.size / (1024 * 1024)).toFixed(2)} MB`);
    console.log(`Screenshots: ${shotIndex.length} → ${SHOTS}`);
    console.log(`Contact sheet: ${join(SHOTS, "index.html")}`);
    console.log(`Zip: ${zipPath}`);
    console.log(`SRT: ${join(OUT, "TruStory_Demo.srt")}`);
    console.log(`Chapters: ${join(OUT, "chapters.json")} , ${join(OUT, "chapters.txt")}`);
    console.log(`Frames: ${FRAMES}`);
    if (failedSteps.length || failedPngs.length) {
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
