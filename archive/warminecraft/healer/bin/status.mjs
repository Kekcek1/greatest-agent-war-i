import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { isAlive, readLock } from "../lib/lock.mjs";

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const readJson = (path) => {
  try { return JSON.parse(readFileSync(path, "utf8")); } catch { return null; }
};

const healerLock = readLock(join(root, "healer.lock"));
const supervisorLock = readLock(join(root, "supervisor.lock"));
const heartbeat = readJson(join(root, "state", "heartbeat.json"));
const supervisor = readJson(join(root, "state", "supervisor.json"));
const workerAlive = Boolean(healerLock?.pid && isAlive(healerLock.pid));
const supervisorAlive = Boolean(supervisorLock?.pid && isAlive(supervisorLock.pid));

console.log(`WarHealer worker: ${workerAlive ? `жив pid=${healerLock.pid}` : "не запущен"}`);
console.log(`WarHealer supervisor: ${supervisorAlive ? `жив pid=${supervisorLock.pid}` : "не запущен"}`);
if (heartbeat) {
  const age = Math.round((Date.now() - (heartbeat.updatedAt || 0)) / 1000);
  console.log(`heartbeat: ${age} с назад, tick=${heartbeat.tickCount}, telegramOk=${heartbeat.telegramOk}, чат=${heartbeat.telegramPage || "?"}`);
  console.log(`lastTelegramAt=${heartbeat.lastTelegramAt ? new Date(heartbeat.lastTelegramAt).toISOString() : "—"}, maxMessageId=${heartbeat.maxMessageId}, initialized=${heartbeat.initialized}`);
  console.log(`pending=${heartbeat.pending}, lastWakeAt=${heartbeat.lastWakeAt ? new Date(heartbeat.lastWakeAt).toISOString() : "—"}, minecraftStatusExists=${heartbeat.minecraftStatusExists}`);
  if (heartbeat.lastError) console.log(`lastError: ${heartbeat.lastError}`);
}
if (supervisor) {
  console.log(`supervisor: restarts=${supervisor.restarts}, workerPid=${supervisor.workerPid}, updated=${new Date(supervisor.updatedAt || 0).toISOString()}`);
}
if (!existsSync(join(root, "config.json"))) console.log("config.json отсутствует");
process.exit(workerAlive && supervisorAlive ? 0 : 1);
