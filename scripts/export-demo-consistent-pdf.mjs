/**
 * Export demo-mode Harbor report PDF. Expects an already-built .next-demo bundle
 * (NEXT_PUBLIC_DEMO_MODE=1, TRUSTORY_DIST_DIR=.next-demo) or builds one.
 */
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { chromium } from "@playwright/test";

const outPath =
  process.argv[2] ||
  path.join(process.cwd(), "demo-output", "consistent-demo.pdf");
const port = process.env.REPORT_PORT || "3011";
const base = `http://127.0.0.1:${port}`;
const caseId = "c0000000005";
const distDir = ".next-demo";
const skipBuild = process.env.SKIP_DEMO_BUILD === "1";

fs.mkdirSync(path.dirname(outPath), { recursive: true });

function wait(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function run(cmd, args, env) {
  return new Promise((resolve, reject) => {
    const child = spawn(cmd, args, {
      env,
      cwd: process.cwd(),
      shell: true,
      stdio: "inherit",
    });
    child.on("exit", (code) => {
      if (code === 0) resolve();
      else reject(new Error(`${cmd} ${args.join(" ")} exited ${code}`));
    });
  });
}

async function waitForServer(url, tries = 90) {
  for (let i = 0; i < tries; i += 1) {
    try {
      const res = await fetch(url);
      if (res.status > 0) return;
    } catch {
      // retry
    }
    await wait(1000);
  }
  throw new Error(`Server did not become ready at ${url}`);
}

const env = {
  ...process.env,
  NEXT_PUBLIC_DEMO_MODE: "1",
  TRUSTORY_DATA_MODE: "mock",
  TRUSTORY_DIST_DIR: distDir,
  PORT: String(port),
};

if (!skipBuild || !fs.existsSync(path.join(process.cwd(), distDir, "BUILD_ID"))) {
  console.log(`Building demo bundle into ${distDir}...`);
  await run("npx", ["next", "build"], env);
} else {
  console.log(`Reusing existing ${distDir}`);
}

const server = spawn("npx", ["next", "start", "-p", String(port)], {
  env,
  cwd: process.cwd(),
  shell: true,
  stdio: ["ignore", "pipe", "pipe"],
});

let serverLog = "";
server.stdout.on("data", (d) => {
  serverLog += d.toString();
});
server.stderr.on("data", (d) => {
  serverLog += d.toString();
});

try {
  await waitForServer(`${base}/login`);
  const browser = await chromium.launch({ headless: true });
  const page = await browser.newPage();
  page.setDefaultTimeout(45000);

  await page.goto(`${base}/login`, { waitUntil: "domcontentloaded" });
  await page.waitForSelector('[data-testid="demo-login-form"]', { timeout: 20000 });
  await page.locator('[data-testid="demo-login-form"] button[type="submit"]').click();
  await page.waitForURL(/\/cases/, { timeout: 20000 });

  await page.goto(`${base}/cases/${caseId}/report`, { waitUntil: "networkidle" });
  await page.getByRole("button", { name: /Generate report/i }).click();
  await page.waitForSelector("#trustory-report-document", { timeout: 45000 });
  await page.getByRole("heading", { name: /Points where statements agree/i }).waitFor({
    timeout: 15000,
  });
  await wait(1000);
  await page.pdf({
    path: outPath,
    format: "Letter",
    printBackground: true,
    margin: { top: "0.4in", bottom: "0.4in", left: "0.45in", right: "0.45in" },
  });
  await browser.close();
  console.log(`Wrote ${outPath}`);
} catch (err) {
  console.error(err);
  console.error(serverLog.slice(-3000));
  process.exitCode = 1;
} finally {
  server.kill("SIGTERM");
  await wait(800);
  try {
    server.kill("SIGKILL");
  } catch {
    // ignore
  }
}
