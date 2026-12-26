import { existsSync, readFileSync, unlinkSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { isAlive, readLock } from "../lib/lock.mjs";

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const stopFlag = join(root, "state", "stop.flag");
const lockFiles = [join(root, "supervisor.lock"), join(root, "healer.lock")];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

writeFileSync(stopFlag, JSON.stringify({ at: Date.now(), by: process.pid }), "utf8");
console.log("WarHealer: запрос остановки отправлен, жду до 12 с…");

for (let i = 0; i < 24; i++) {
  await sleep(500);
  const holders = lockFiles.map((file) => readLock(file)).filter((item) => item?.pid && isAlive(item.pid));
  if (!holders.length) break;
}

let remaining = [];
for (const file of lockFiles) {
  const holder = readLock(file);
  if (holder?.pid && isAlive(holder.pid)) {
    remaining.push(holder.pid);
    try { process.kill(holder.pid); } catch {}
  }
}
if (remaining.length) {
  console.log(`WarHealer: не завершились мягко, отправлен SIGTERM pid=${remaining.join(",")}`);
  await sleep(1500);
  for (const file of lockFiles) {
    const holder = readLock(file);
    if (holder?.pid && isAlive(holder.pid)) {
      try { process.kill(holder.pid, "SIGKILL"); } catch {}
    }
    try { if (existsSync(file) && !isAlive(readLock(file)?.pid)) unlinkSync(file); } catch {}
  }
}
try { if (existsSync(stopFlag)) unlinkSync(stopFlag); } catch {}
console.log(`WarHealer: остановлен${remaining.length ? ` (pid ${remaining.join(",")})` : ""}.`);
