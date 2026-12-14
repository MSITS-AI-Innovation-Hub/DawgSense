const fs = require("fs");
const { spawn } = require("child_process");
const path = require("path");
const envPath = path.join(__dirname, ".env.authtest");
for (const line of fs.readFileSync(envPath, "utf8").split(/\r?\n/)) {
  if (!line || line.trim().startsWith("#")) continue;
  const i = line.indexOf("=");
  if (i < 0) continue;
  process.env[line.slice(0, i).trim()] = line.slice(i + 1).trim();
}
process.env.TRUSTORY_DIST_DIR = ".next-authtest";
process.env.PORT = "3001";
console.log("AUTH_MODE=" + process.env.TRUSTORY_AUTH_MODE + " ORIGIN=" + process.env.TRUSTORY_APP_ORIGIN);
const child = spawn("npx", ["next", "start", "-p", "3001"], {
  stdio: "inherit",
  env: process.env,
  shell: true,
  cwd: __dirname,
});
child.on("exit", (code) => process.exit(code || 0));
