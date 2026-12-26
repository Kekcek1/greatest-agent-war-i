import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { pollTelegram } from "./lib/telegram-web.mjs";
import { extractNewMessages, formatWakePrompt } from "./lib/parse.mjs";
import { MainBridge, readOutboundLog } from "./lib/opencode-bridge.mjs";
import { evaluateMinecraftStatus, readMinecraftStatus } from "./lib/minecraft-watch.mjs";
import { readJsonFile, writeJsonAtomic } from "./lib/minecraft-watch.mjs";
import { acquireLock, releaseLock } from "./lib/lock.mjs";

const root = dirname(fileURLToPath(import.meta.url));
const resolvePath = (value) => resolve(root, value || ".");
const config = readJsonFile(join(root, "config.json"), null);
if (!config) {
  console.error("WarHealer: config.json не найден или некорректен");
  process.exit(2);
}

const paths = {
  stateFile: resolvePath(config.paths.stateFile),
  pidFile: resolvePath(config.paths.pidFile),
  lockFile: resolvePath(config.paths.lockFile),
  stopFlag: resolvePath(config.paths.stopFlag),
  heartbeatFile: resolvePath(config.paths.heartbeatFile),
  outboundLog: resolvePath(config.paths.outboundLog),
  chatLog: resolvePath(config.paths.chatLog || "state\\chat-log.jsonl"),
  logFile: resolvePath(config.paths.logFile),
};
mkdirSync(dirname(paths.stateFile), { recursive: true });
mkdirSync(dirname(paths.heartbeatFile), { recursive: true });

function rotateLog() {
  try {
    if (!existsSync(paths.logFile)) return;
    if (statSync(paths.logFile).size < (config.logMaxBytes || 1048576)) return;
    const date = new Date().toISOString().slice(0, 10);
    const dir = join("G:\\trash", date, "projects", "WarMinecraft", "healer");
    mkdirSync(dir, { recursive: true });
    let target = join(dir, "healer.log");
    if (existsSync(target)) target = join(dir, `healer-${Date.now()}.log`);
    renameSync(paths.logFile, target);
  } catch {}
}

function log(message) {
  try {
    rotateLog();
    appendFileSync(paths.logFile, `${new Date().toISOString()} ${message}\n`, "utf8");
  } catch {}
}

const errorLogAt = new Map();
function logError(scope, error) {
  const now = Date.now();
  if (now - (errorLogAt.get(scope) || 0) < 30000) return;
  errorLogAt.set(scope, now);
  log(`ERROR ${scope}: ${String(error?.message || error).slice(0, 600)}`);
}

function defaultState() {
  return {
    initialized: false,
    maxMessageId: 0,
    loggedMessageId: 0,
    pending: [],
    lastWakeAt: 0,
    lastChatWakeAt: 0,
    anomalyKeys: [],
    delivered: [],
  };
}

function loadState() {
  const raw = readJsonFile(paths.stateFile, null);
  if (!raw || typeof raw !== "object") return defaultState();
  return {
    ...defaultState(),
    ...raw,
    pending: Array.isArray(raw.pending) ? raw.pending : [],
    anomalyKeys: Array.isArray(raw.anomalyKeys) ? raw.anomalyKeys : [],
    delivered: Array.isArray(raw.delivered) ? raw.delivered : [],
  };
}

let state = loadState();
const bridge = new MainBridge(config.opencode);
let prevAnomalies = new Set(state.anomalyKeys);
let lastWakeAttemptAt = 0;
let lastWakeFailed = false;
let lastChatWakeAttemptAt = 0;
let lastChatWakeFailed = false;
let lastError = "";
let stopping = false;
let startedAt = Date.now();
let tickCount = 0;
let startedAtOnce = false;
let lastTelegramAt = 0;
let lastMinecraftAt = 0;
let minecraftStatusExists = false;
let telegramPage = "";
let lastTgOk = false;
let lastMinecraftOk = true;

function saveState() {
  try {
    writeJsonAtomic(paths.stateFile, state);
  } catch (error) {
    logError("state-save", error);
  }
}

function writeHeartbeat() {
  try {
    writeJsonAtomic(paths.heartbeatFile, {
      name: config.name,
      pid: process.pid,
      startedAt,
      updatedAt: Date.now(),
      tickCount,
      telegramOk: lastTgOk,
      telegramPage,
      lastTelegramAt,
      lastMinecraftAt,
      minecraftStatusExists,
      lastMinecraftOk,
      pending: state.pending.length,
      maxMessageId: state.maxMessageId,
      initialized: state.initialized,
      lastWakeAt: state.lastWakeAt,
      lastChatWakeAt: state.lastChatWakeAt,
      lastError,
    });
  } catch {}
}

function appendChatLog(messages, now) {
  if (!messages.length) return false;
  const lastLogged = Number(state.loggedMessageId) || 0;
  const fresh = messages
    .filter((message) => Number(message.id) > lastLogged)
    .sort((a, b) => a.id - b.id);
  if (!fresh.length) return false;
  try {
    const lines = fresh
      .map((message) => JSON.stringify({
        id: message.id,
        sender: message.sender === "__self__" ? "Владелец A (аккаунт)" : message.sender,
        own: message.own,
        replyTo: message.replyTo || "",
        text: message.text,
        loggedAt: now,
      }))
      .join("\n");
    appendFileSync(paths.chatLog, `${lines}\n`, "utf8");
    state.loggedMessageId = fresh[fresh.length - 1].id;
    return true;
  } catch (error) {
    logError("chat-log", error);
    return false;
  }
}

function handleMessages(messages, now) {
  const logChanged = appendChatLog(messages, now);
  const outbound = readOutboundLog(paths.outboundLog);
  const outboundIds = outbound.filter((item) => item.id).map((item) => String(item.id));
  const outboundTexts = outbound.filter((item) => item.text);
  const result = extractNewMessages({
    messages,
    state,
    ignoredSenders: config.telegram.ignoredSenders ?? [],
    addressing: config.telegram.addressing ?? null,
    outboundIds,
    outboundTexts,
    maxPending: config.opencode.maxPending ?? 30,
    now,
  });
  if (result.baseline) {
    state.initialized = true;
    state.maxMessageId = result.maxId;
    saveState();
    log(`telegram baseline: id=${result.maxId} messages=${messages.length}`);
    return;
  }
  let changed = logChanged;
  if (result.maxId !== state.maxMessageId) {
    state.maxMessageId = result.maxId;
    changed = true;
  }
  if (result.fresh.length) {
    for (const message of result.fresh) {
      const id = `tg:${message.id}`;
      if (state.pending.some((item) => item.id === id)) continue;
      state.pending.push({
        id,
        source: "telegram",
        sender: message.sender,
        text: message.text,
        at: now,
      });
      changed = true;
      log(`telegram new: id=${message.id} from=${message.sender === "__self__" ? "self" : message.sender}`);
    }
    while (state.pending.length > (config.opencode.maxPending ?? 30)) state.pending.shift();
  }
  if (changed) saveState();
}

function handleMinecraft(now) {
  const { exists, status } = readMinecraftStatus(config.minecraft.statusFile);
  minecraftStatusExists = exists;
  if (!exists) {
    lastMinecraftOk = true;
    if (prevAnomalies.size) {
      prevAnomalies = new Set();
      state.anomalyKeys = [];
      saveState();
      log("minecraft status file disappeared; anomaly set cleared");
    }
    return;
  }
  const anomalies = evaluateMinecraftStatus(status, {
    now,
    staleMs: config.minecraft.staleMs,
    agentStaleMs: config.minecraft.agentStaleMs,
  });
  const keys = new Set(anomalies.map((item) => item.key));
  let changed = false;
  for (const anomaly of anomalies) {
    if (!prevAnomalies.has(anomaly.key)) {
      state.pending.push({
        id: `mc:${anomaly.key}:${now}`,
        source: "minecraft",
        sender: "minecraft",
        text: anomaly.text,
        at: now,
      });
      changed = true;
      log(`minecraft anomaly: ${anomaly.key}`);
    }
  }
  if (prevAnomalies.size && keys.size === 0) log("minecraft anomalies cleared");
  if (JSON.stringify([...prevAnomalies]) !== JSON.stringify([...keys])) changed = true;
  prevAnomalies = keys;
  state.anomalyKeys = [...keys];
  lastMinecraftOk = anomalies.length === 0;
  while (state.pending.length > (config.opencode.maxPending ?? 30)) state.pending.shift();
  if (changed) saveState();
}

async function maybeWake(now) {
  if (!state.pending.length) return;

  // Высший приоритет: сообщения Telegram-чата. Будим сразу, даже если сессия занята,
  // через delivery=steer (агент отвечает в чат, не дожидаясь конца длинной работы).
  const chatBatch = state.pending.filter((item) => item.source === "telegram");
  if (chatBatch.length) {
    const chatCooldown = config.opencode.chatMinWakeIntervalMs ?? 3000;
    if (now - (state.lastChatWakeAt || 0) < chatCooldown) return;
    const chatHold = lastChatWakeFailed ? (config.opencode.chatRetryWakeAfterMs ?? 4000) : 800;
    if (now - lastChatWakeAttemptAt < chatHold) return;
    lastChatWakeAttemptAt = now;
    const delivery = config.opencode.chatDelivery || "steer";
    const prompt = formatWakePrompt(chatBatch, { maxItems: chatBatch.length, urgent: true });
    try {
      await bridge.wake(config.mainSessionId, prompt, delivery);
      state.pending = state.pending.filter((item) => !chatBatch.some((sent) => sent.id === item.id && sent.at === item.at));
      state.lastChatWakeAt = Date.now();
      state.lastWakeAt = state.lastChatWakeAt;
      state.delivered.push({
        at: state.lastChatWakeAt,
        count: chatBatch.length,
        ids: chatBatch.map((item) => item.id),
        urgent: true,
        delivery,
      });
      if (state.delivered.length > 50) state.delivered = state.delivered.slice(-50);
      lastChatWakeFailed = false;
      lastError = "";
      log(`chat wake sent (${delivery}): ${chatBatch.length} event(s) [${chatBatch.map((item) => item.id).join(", ")}]`);
      saveState();
    } catch (error) {
      lastChatWakeFailed = true;
      lastError = `chat wake: ${error?.message || error}`;
      logError("chat-wake", error);
    }
    return;
  }

  const batch = state.pending.slice();
  if (!batch.length) return;
  if (now - (state.lastWakeAt || 0) < (config.opencode.minWakeIntervalMs || 45000)) return;
  const hold = lastWakeFailed ? (config.opencode.retryWakeAfterMs || 15000) : 5000;
  if (now - lastWakeAttemptAt < hold) return;
  lastWakeAttemptAt = now;

  let busy = false;
  try {
    busy = await bridge.isBusy(config.mainSessionId);
  } catch (error) {
    lastWakeFailed = true;
    lastError = `opencode: ${error?.message || error}`;
    logError("opencode", error);
    return;
  }
  if (busy) return;

  const prompt = formatWakePrompt(batch, { maxItems: batch.length });
  try {
    await bridge.wake(config.mainSessionId, prompt, config.opencode.backgroundDelivery || "queue");
    state.pending = state.pending.filter((item) => !batch.some((sent) => sent.id === item.id && sent.at === item.at));
    state.lastWakeAt = Date.now();
    state.delivered.push({ at: state.lastWakeAt, count: batch.length, ids: batch.map((item) => item.id) });
    if (state.delivered.length > 50) state.delivered = state.delivered.slice(-50);
    lastWakeFailed = false;
    lastError = "";
    log(`wake sent: ${batch.length} event(s) [${batch.map((item) => item.id).join(", ")}]`);
    saveState();
  } catch (error) {
    lastWakeFailed = true;
    lastError = `wake: ${error?.message || error}`;
    logError("wake", error);
  }
}

async function tick() {
  tickCount += 1;
  const now = Date.now();
  if (existsSync(paths.stopFlag)) {
    stopping = true;
    return;
  }
  if (now - (globalThis.lastTgPollAt || 0) >= (config.telegram.pollIntervalMs || 8000)) {
    globalThis.lastTgPollAt = now;
    try {
      const snapshot = await pollTelegram({
        cdpUrl: config.telegram.cdpUrl,
        chatUrl: config.telegram.chatUrl,
        chatId: config.telegram.chatId,
        chatTitle: config.telegram.chatTitle,
        maxMessageChars: config.telegram.maxMessageChars || 4000,
      });
      lastTgOk = true;
      telegramPage = `${snapshot.title} (${snapshot.pageId.slice(0, 8)})`;
      lastTelegramAt = Date.now();
      handleMessages(snapshot.messages, now);
    } catch (error) {
      lastTgOk = false;
      lastError = `telegram: ${error?.message || error}`;
      logError("telegram", error);
    }
  }
  if (now - (globalThis.lastMcPollAt || 0) >= (config.minecraft.pollIntervalMs || 15000)) {
    globalThis.lastMcPollAt = now;
    try {
      handleMinecraft(now);
      lastMinecraftAt = Date.now();
    } catch (error) {
      lastMinecraftOk = false;
      lastError = `minecraft: ${error?.message || error}`;
      logError("minecraft", error);
    }
  }
  await maybeWake(now);
  writeHeartbeat();
}

function cleanup() {
  try {
    const current = JSON.parse(readFileSync(paths.pidFile, "utf8"));
    if (Number(current?.pid) === process.pid) unlinkSync(paths.pidFile);
  } catch {}
  releaseLock(paths.lockFile);
}
process.on("exit", cleanup);

async function main() {
  const lock = acquireLock(paths.lockFile, { kind: "healer" });
  if (!lock.ok) {
    console.error(`WarHealer уже запущен (pid=${lock.pid ?? "?"})`);
    process.exit(0);
  }
  startedAt = Date.now();
  writeFileSync(paths.pidFile, JSON.stringify({ pid: process.pid, startedAt }), "utf8");
  log(`started pid=${process.pid} session=${config.mainSessionId} root=${root}`);
  try {
    const session = await bridge.sessionInfo(config.mainSessionId);
    if (!session) throw new Error("сессия не найдена");
    log(`opencode ok: session="${String(session.title || "").slice(0, 80)}"`);
  } catch (error) {
    logError("opencode-health", error);
  }
  while (!stopping) {
    const tickStarted = Date.now();
    try {
      await tick();
    } catch (error) {
      lastError = `tick: ${error?.message || error}`;
      logError("tick", error);
    }
    if (stopping || existsSync(paths.stopFlag)) break;
    const delay = Math.max(50, (config.tickIntervalMs || 2000) - (Date.now() - tickStarted));
    await new Promise((resolveSleep) => setTimeout(resolveSleep, delay));
  }
  log("stopped gracefully");
  cleanup();
  process.exit(0);
}

process.on("SIGINT", () => { stopping = true; });
process.on("SIGTERM", () => { stopping = true; });
process.on("uncaughtException", (error) => {
  log(`FATAL uncaughtException: ${error?.stack || error}`);
  cleanup();
  process.exit(1);
});
process.on("unhandledRejection", (error) => {
  log(`unhandledRejection: ${error?.stack || error}`);
});

main().catch((error) => {
  log(`FATAL main: ${error?.stack || error}`);
  cleanup();
  process.exit(1);
});
