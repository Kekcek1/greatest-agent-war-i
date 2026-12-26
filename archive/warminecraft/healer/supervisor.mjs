import { spawn } from "node:child_process";
import { appendFileSync, existsSync, mkdirSync, statSync, unlinkSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { acquireLock, releaseLock } from "./lib/lock.mjs";
import { writeJsonAtomic } from "./lib/minecraft-watch.mjs";

const root = dirname(fileURLToPath(import.meta.url));
const stateDir = join(root, "state");
mkdirSync(stateDir, { recursive: true });
const stopFlag = join(stateDir, "stop.flag");
const lockFile = join(root, "supervisor.lock");
const logFile = join(root, "supervisor.log");
const heartbeatFile = join(stateDir, "supervisor.json");

function log(message) {
  try {
    if (existsSync(logFile) && statSync(logFile).size > 524288) {
      try { unlinkSync(logFile); } catch {}
    }
    appendFileSync(logFile, `${new Date().toISOString()} ${message}\n`, "utf8");
  } catch {}
}

if (existsSync(stopFlag)) {
  try { unlinkSync(stopFlag); } catch {}
}
const lock = acquireLock(lockFile, { kind: "supervisor" });
if (!lock.ok) {
  console.error(`WarHealer supervisor уже запущен (pid=${lock.pid ?? "?"})`);
  process.exit(0);
}

let child = null;
let stopping = false;
let backoff = 1000;
let restarts = 0;
const startedAt = Date.now();
let lastWorkerStartedAt = 0;

function writeSupervisorHeartbeat() {
  try {
    writeJsonAtomic(heartbeatFile, {
      name: "WarHealerSupervisor",
      pid: process.pid,
      startedAt,
      updatedAt: Date.now(),
      workerPid: child?.pid ?? null,
      restarts,
      backoffMs: backoff,
    });
  } catch {}
}

function finish() {
  if (stopping) return;
  stopping = true;
  try { if (child && child.pid) child.kill(); } catch {}
  releaseLock(lockFile);
  log("supervisor stopped");
  process.exit(0);
}

function startWorker() {
  if (stopping) return;
  if (existsSync(stopFlag)) return finish();
  lastWorkerStartedAt = Date.now();
  log(`starting worker pid? ${process.execPath} healer.mjs`);
  child = spawn(process.execPath, [join(root, "healer.mjs")], {
    cwd: root,
    windowsHide: true,
    stdio: "ignore",
  });
  child.on("error", (error) => log(`worker spawn error: ${error?.message || error}`));
  child.on("exit", (code, signal) => {
    const ranMs = Date.now() - lastWorkerStartedAt;
    log(`worker exit code=${code ?? "null"} signal=${signal ?? "null"} ranMs=${ranMs}`);
    child = null;
    if (stopping) return;
    if (existsSync(stopFlag)) return finish();
    restarts += 1;
    backoff = ranMs > 60000 ? 1000 : Math.min(Math.max(backoff * 2, 1000), 15000);
    setTimeout(() => {
      if (stopping) return;
      if (existsSync(stopFlag)) return finish();
      log(`restarting worker after ${backoff}ms (restarts=${restarts})`);
      startWorker();
    }, backoff);
  });
  writeSupervisorHeartbeat();
}

startWorker();
const monitor = setInterval(() => {
  if (existsSync(stopFlag)) return finish();
  writeSupervisorHeartbeat();
}, 2000);
if (monitor.unref) monitor.unref();
process.on("SIGINT", finish);
process.on("SIGTERM", finish);
process.on("exit", () => { try { releaseLock(lockFile); } catch {} });
log(`supervisor started pid=${process.pid}`);
