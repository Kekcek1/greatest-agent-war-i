import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  writeFileSync,
} from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { toTelegramHtml } from "../lib/format-telegram.mjs";
import { isAddressedToSelf } from "../lib/parse.mjs";

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const config = JSON.parse(readFileSync(join(root, "config.json"), "utf8"));
const telegram = config.telegram;
const bridge = telegram.botBridge;
const outboundLog = join(root, "state", "outbound.jsonl");
const chatLog = join(root, config.paths?.chatLog || "state\\chat-log.jsonl");

const args = process.argv.slice(2);
let replyTo = null;
let noReply = false;
const textParts = [];
for (let index = 0; index < args.length; index += 1) {
  const arg = args[index];
  if (arg === "--reply") {
    replyTo = Number(args[index + 1]) || null;
    index += 1;
  } else if (arg === "--no-reply") {
    noReply = true;
  } else if (arg === "--plain") {
    // обратная совместимость: флаг игнорируется, форматирование включено по умолчанию
  } else {
    textParts.push(arg);
  }
}
const text = textParts.join(" ").replace(/\r\n?/g, "\n").replace(/[ \t]+/g, " ").trim();
if (!text) {
  console.error('Использование: node bin/chat-send.mjs "текст" [--reply ID | --no-reply]');
  process.exit(2);
}
if (!bridge?.root) {
  console.error("WarHealer chat: в config.json не задан telegram.botBridge");
  process.exit(2);
}

if (!replyTo && !noReply) {
  try {
    const lines = existsSync(chatLog) ? readFileSync(chatLog, "utf8").split(/\r?\n/).filter(Boolean) : [];
    for (let index = lines.length - 1; index >= 0; index -= 1) {
      try {
        const message = JSON.parse(lines[index]);
        if (message.sender === "Wolves Coordinator") continue;
        if (config.telegram.addressing && !isAddressedToSelf(message, config.telegram.addressing)) continue;
        if (Number(message.id) > 0) {
          replyTo = Number(message.id);
          break;
        }
      } catch {}
    }
  } catch {}
}

const html = toTelegramHtml(text);
const outboxDir = resolve(bridge.root, bridge.outboxDir || "data/group-bridge/outbox");
const doneDir = resolve(bridge.root, bridge.doneDir || "data/group-bridge/done");
const chatId = String(telegram.chatId);
const id = `${Date.now()}-${process.pid}-${Math.random().toString(36).slice(2, 8)}`;
const timeoutMs = Number(bridge.timeoutMs) || 20000;

mkdirSync(outboxDir, { recursive: true });
mkdirSync(doneDir, { recursive: true });
const tmp = join(outboxDir, `${id}.json.tmp`);
const queued = join(outboxDir, `${id}.json`);
writeFileSync(tmp, JSON.stringify({ id, chatId, text: html, html: true, replyTo, createdAt: Date.now(), sourceText: text }), "utf8");
renameSync(tmp, queued);
appendFileSync(outboundLog, JSON.stringify({ at: Date.now(), id, text, replyTo, status: "queued" }) + "\n", "utf8");

const sleep = (ms) => new Promise((resolveSleep) => setTimeout(resolveSleep, ms));
const resultPath = join(doneDir, `${id}.json`);
let result = null;
const deadline = Date.now() + timeoutMs;
while (Date.now() < deadline) {
  if (existsSync(resultPath)) {
    try {
      result = JSON.parse(readFileSync(resultPath, "utf8"));
      break;
    } catch {}
  }
  await sleep(400);
}

if (!result) {
  appendFileSync(
    outboundLog,
    JSON.stringify({ at: Date.now(), id, text, replyTo, status: "timeout", error: "bot bridge timeout" }) + "\n",
    "utf8",
  );
  console.error("WarHealer chat: бот Wolves Coordinator не ответил за отведённое время; сообщение осталось в очереди outbox");
  process.exit(1);
}
if (!result.ok) {
  appendFileSync(
    outboundLog,
    JSON.stringify({ at: Date.now(), id, text, replyTo, status: "failed", error: String(result.error || "unknown").slice(0, 240) }) + "\n",
    "utf8",
  );
  console.error(`WarHealer chat: не отправлено через бота Wolves Coordinator — ${result.error || "unknown error"}`);
  process.exit(1);
}

appendFileSync(
  outboundLog,
  JSON.stringify({ at: Date.now(), id: String(result.messageId ?? id), text, replyTo, status: "sent", via: "ai-hub-bot" }) + "\n",
  "utf8",
);
console.log(`WarHealer chat: отправлено через бота Wolves Coordinator (messageId=${result.messageId ?? "?"}, replyTo=${result.replyTo ?? "-"}) char=${text.length}`);
process.exit(0);
