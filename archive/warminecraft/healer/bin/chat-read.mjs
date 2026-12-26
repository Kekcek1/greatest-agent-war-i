import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const config = JSON.parse(readFileSync(join(root, "config.json"), "utf8"));
const logPath = join(root, config.paths.chatLog || "state\\chat-log.jsonl");
const cursorPath = join(root, config.paths.chatCursor || "state\\chat-cursor.json");
const args = process.argv.slice(2);
const jsonOut = args.includes("--json");
const peek = args.includes("--peek");

function readCursor() {
  try {
    return JSON.parse(readFileSync(cursorPath, "utf8"));
  } catch {
    return { lastId: 0 };
  }
}

let since = Number(readCursor().lastId) || 0;
let limit = 20;
for (let index = 0; index < args.length; index += 1) {
  if (args[index] === "--since") since = Number(args[index + 1]) || 0;
  if (args[index] === "--last") limit = Math.max(1, Number(args[index + 1]) || 20);
  if (args[index] === "--all") {
    since = 0;
    limit = 100000;
  }
}

const messages = [];
if (existsSync(logPath)) {
  for (const line of readFileSync(logPath, "utf8").split(/\r?\n/)) {
    if (!line.trim()) continue;
    try {
      const message = JSON.parse(line);
      if (Number(message.id) > since) messages.push(message);
    } catch {}
  }
}
messages.sort((a, b) => Number(a.id) - Number(b.id));
const list = messages.slice(-limit);

if (jsonOut) {
  console.log(JSON.stringify(list, null, 2));
} else if (!list.length) {
  console.log("(новых сообщений нет)");
} else {
  for (const message of list) {
    console.log(`#${message.id} [${message.sender}] ${message.text}`);
  }
}

if (!peek && messages.length) {
  const lastId = Math.max(...messages.map((message) => Number(message.id) || 0));
  mkdirSync(dirname(cursorPath), { recursive: true });
  writeFileSync(cursorPath, JSON.stringify({ lastId, updatedAt: Date.now() }), "utf8");
  if (!jsonOut) console.log(`(прочитано ${messages.length}, курсор #${lastId})`);
}
