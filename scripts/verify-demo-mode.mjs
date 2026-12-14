/**
 * Click-through + 390px screenshots for NEXT_PUBLIC_DEMO_MODE showcase.
 * Usage: node scripts/verify-demo-mode.mjs
 */
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { chromium } from "playwright";
import { stderr } from "node:process";

const ORIGIN = process.env.TRUSTORY_DEMO_ORIGIN || "http://localhost:3005";
const OUT = join(process.cwd(), "demo-output", "mobile-screenshots");
mkdirSync(OUT, { recursive: true });

const browser = await chromium.launch({ headless: true });
const results = [];
function log(msg) {
  results.push(msg);
  stderr.write(`${msg}\n`);
}

async function shot(page, name) {
  const path = join(OUT, name);
  await page.screenshot({ path, fullPage: true });
  const scrollW = await page.evaluate(() => document.documentElement.scrollWidth);
  const clientW = await page.evaluate(() => document.documentElement.clientWidth);
  log(`shot ${name} scrollWidth=${scrollW} clientWidth=${clientW}`);
  if (scrollW > clientW + 1) {
    log(`FAIL horizontal_scroll ${name}`);
    return false;
  }
  return true;
}

let failed = false;
const context = await browser.newContext({
  viewport: { width: 390, height: 844 },
  deviceScaleFactor: 2,
  reducedMotion: "reduce",
});
const page = await context.newPage();

try {
  await page.goto(`${ORIGIN}/login`, { waitUntil: "networkidle", timeout: 60000 });
  await page.waitForSelector('[data-testid="demo-mode-banner"]', { timeout: 15000 });
  if (!(await shot(page, "01-login-390.png"))) failed = true;

  await page.click('[data-testid="sign-in-button"]');
  await page.waitForURL(/\/cases/, { timeout: 30000 });
  await page.waitForSelector('[data-testid="cases-dashboard"]', { timeout: 30000 });
  if (!(await shot(page, "02-cases-390.png"))) failed = true;

  // Capture processing before reduced-motion finishes: open in a no-reduce context briefly
  const procContext = await browser.newContext({
    viewport: { width: 390, height: 844 },
    deviceScaleFactor: 2,
    reducedMotion: "no-preference",
  });
  const procPage = await procContext.newPage();
  await procPage.goto(`${ORIGIN}/login`, { waitUntil: "domcontentloaded" });
  await procPage.click('[data-testid="sign-in-button"]');
  await procPage.waitForURL(/\/cases/, { timeout: 30000 });
  await procPage.locator('[data-testid="load-demo-case"]').first().click();
  await procPage.waitForURL(/\/cases\/c0000000005\/processing/, { timeout: 30000 });
  await procPage.waitForTimeout(2000);
  if (!(await shot(procPage, "03-processing-390.png"))) failed = true;
  await procContext.close();

  // Main session: load demo with reduced motion so pipeline completes instantly
  const loadBtn = page.locator('[data-testid="load-demo-case"]').first();
  await loadBtn.waitFor({ state: "visible", timeout: 15000 });
  await loadBtn.click();
  await page.waitForURL(/\/cases\/c0000000005(\/processing)?/, { timeout: 30000 });
  // Prefer overview once ready
  await page.waitForTimeout(1500);
  if (!page.url().includes("/cases/c0000000005") || page.url().includes("processing")) {
    await page.goto(`${ORIGIN}/cases/c0000000005`, {
      waitUntil: "networkidle",
      timeout: 60000,
    });
  }
  await page.waitForTimeout(1000);
  if (!(await shot(page, "04-overview-390.png"))) failed = true;

  await page.goto(`${ORIGIN}/cases/c0000000005/comparison`, {
    waitUntil: "networkidle",
    timeout: 60000,
  });
  await page.waitForTimeout(1500);
  if (!(await shot(page, "05-comparison-390.png"))) failed = true;

  await page.goto(`${ORIGIN}/cases/c0000000005/integrity`, {
    waitUntil: "networkidle",
    timeout: 60000,
  });
  await page.waitForTimeout(1000);
  log("integrity_ok=1");

  // Sign out
  await page.locator('[aria-label="User menu"]').click();
  await page.getByRole("menuitem", { name: "Sign out" }).click();
  await page.waitForURL(/\/login/, { timeout: 30000 });
  log("sign_out_ok=1");

  // Also capture tablet width briefly
  await page.setViewportSize({ width: 768, height: 1024 });
  await page.goto(`${ORIGIN}/login`, { waitUntil: "networkidle" });
  await shot(page, "06-login-768.png");

  writeFileSync(join(OUT, "verify-log.txt"), results.join("\n") + "\n");
  if (failed) {
    stderr.write("VERIFY FAILED (horizontal scroll)\n");
    process.exitCode = 1;
  } else {
    stderr.write("VERIFY OK\n");
  }
} catch (err) {
  stderr.write(`VERIFY ERROR: ${err?.message || err}\n`);
  process.exitCode = 1;
} finally {
  await browser.close();
}
