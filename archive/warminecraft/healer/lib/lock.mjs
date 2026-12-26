import { closeSync, existsSync, mkdirSync, openSync, readFileSync, unlinkSync, writeSync } from "node:fs";
import { dirname } from "node:path";

export function isAlive(pid) {
  const value = Number(pid);
  if (!Number.isInteger(value) || value <= 0) return false;
  try {
    process.kill(value, 0);
    return true;
  } catch {
    return false;
  }
}

export function readLock(lockFile) {
  if (!existsSync(lockFile)) return null;
  try {
    const raw = readFileSync(lockFile, "utf8").trim();
    if (!raw) return null;
    if (raw.startsWith("{")) {
      const data = JSON.parse(raw);
      return data && typeof data === "object" ? data : null;
    }
    const pid = Number(raw);
    return Number.isInteger(pid) && pid > 0 ? { pid } : null;
  } catch {
    return null;
  }
}

export function acquireLock(lockFile, meta = {}) {
  try { mkdirSync(dirname(lockFile), { recursive: true }); } catch {}
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const fd = openSync(lockFile, "wx");
      try {
        writeSync(fd, JSON.stringify({ pid: process.pid, startedAt: Date.now(), ...meta }));
      } finally {
        closeSync(fd);
      }
      return { ok: true };
    } catch (error) {
      if (error?.code !== "EEXIST") return { ok: false, error: error?.message || String(error) };
      const current = readLock(lockFile);
      if (current?.pid && isAlive(current.pid)) return { ok: false, pid: current.pid, holder: current };
      try { unlinkSync(lockFile); } catch {}
    }
  }
  return { ok: false, error: "lock busy" };
}

export function releaseLock(lockFile) {
  try {
    const current = readLock(lockFile);
    if (!current || Number(current.pid) === process.pid) unlinkSync(lockFile);
  } catch {}
}
