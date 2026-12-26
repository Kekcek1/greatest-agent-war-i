import { existsSync, readFileSync, writeFileSync, mkdirSync, renameSync } from "node:fs";
import { dirname } from "node:path";

export function readJsonFile(path, fallback) {
  try {
    if (!existsSync(path)) return fallback;
    return JSON.parse(readFileSync(path, "utf8"));
  } catch {
    return fallback;
  }
}

export function writeJsonAtomic(path, value) {
  mkdirSync(dirname(path), { recursive: true });
  const tmp = `${path}.tmp`;
  writeFileSync(tmp, JSON.stringify(value, null, 2), "utf8");
  renameSync(tmp, path);
}

/**
 * Проверяет состояние Minecraft-рантайма (файл статуса, который позже будет писать
 * оркестратор агентов). Возвращает список аномалий с устойчивыми ключами.
 * Ожидаемая схема:
 * { updatedAt: ms|ISO, server: { ok: bool }, agents: [{ name, team, alive, status, lastHeartbeat: ms|ISO }] }
 */
export function evaluateMinecraftStatus(status, { now = Date.now(), staleMs = 180000, agentStaleMs = 90000 } = {}) {
  const anomalies = [];
  if (!status || typeof status !== "object") {
    return [{ key: "status-invalid", text: "Файл статуса агентов некорректен или пуст." }];
  }
  const toMs = (value) => {
    if (typeof value === "number" && Number.isFinite(value)) return value;
    if (typeof value === "string" && value) { const t = Date.parse(value); return Number.isFinite(t) ? t : null; }
    return null;
  };
  const updated = toMs(status.updatedAt);
  if (updated === null) {
    anomalies.push({ key: "status-no-updatedAt", text: "В статусе агентов нет корректного updatedAt." });
  } else if (now - updated > staleMs) {
    anomalies.push({ key: "status-stale", text: `Статус агентов устарел: обновлён ${Math.round((now - updated) / 1000)} с назад (порог ${Math.round(staleMs / 1000)} с).` });
  }
  if (status.server && status.server.ok === false) {
    anomalies.push({ key: "server-down", text: `Сервер Minecraft недоступен${status.server.error ? `: ${status.server.error}` : "."}` });
  }
  for (const agent of Array.isArray(status.agents) ? status.agents : []) {
    if (!agent || !agent.name) continue;
    if (agent.alive === false) continue;
    const label = `${agent.team ? `${agent.team}/` : ""}${agent.name}`;
    const badStatus = ["stuck", "error", "disconnected", "offline", "crashed"].includes(String(agent.status || "").toLowerCase());
    if (badStatus) {
      anomalies.push({ key: `agent:${label}:status:${agent.status}`, text: `Агент ${label} в проблемном статусе: ${agent.status}.` });
    }
    const beat = toMs(agent.lastHeartbeat);
    if (beat !== null && now - beat > agentStaleMs) {
      anomalies.push({ key: `agent:${label}:stale`, text: `Агент ${label} молчит ${Math.round((now - beat) / 1000)} с (порог ${Math.round(agentStaleMs / 1000)} с).` });
    }
  }
  return anomalies;
}

export function readMinecraftStatus(statusFile) {
  if (!existsSync(statusFile)) return { exists: false, status: null };
  return { exists: true, status: readJsonFile(statusFile, null) };
}

export function normalizeAnomalyKey(key) {
  return String(key || "").replace(/[^a-zа-яё0-9:_\-/.]+/gi, "_").slice(0, 160);
}
