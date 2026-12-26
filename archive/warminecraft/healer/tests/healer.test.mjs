import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { cleanText, isAddressedToSelf, normalizeMessages, extractNewMessages, formatWakePrompt } from "../lib/parse.mjs";
import { evaluateMinecraftStatus } from "../lib/minecraft-watch.mjs";
import { acquireLock, releaseLock, readLock } from "../lib/lock.mjs";

test("normalizeMessages: action skipped, continuation inherits sender, own => __self__", () => {
  const raw = [
    { id: "1", sender: "", action: true, own: false, text: "" },
    { id: "2", sender: "Владелец B", action: false, own: false, text: "привет" },
    { id: "3", sender: "", action: false, own: false, text: "продолжение" },
    { id: "4", sender: "", action: false, own: true, text: "моё" },
    { id: "5", sender: "Ravens Coordinator Bot", action: false, own: false, text: "ответ" },
    { id: "6", sender: "", action: false, own: false, text: "ещё ответ" },
    { id: "7", sender: "", action: false, own: false, hasContent: true, text: "" },
  ];
  const out = normalizeMessages(raw, { maxChars: 100 });
  assert.deepEqual(out.map((m) => [m.id, m.sender, m.text]), [
    [2, "Владелец B", "привет"],
    [3, "Владелец B", "продолжение"],
    [4, "__self__", "моё"],
    [5, "Ravens Coordinator Bot", "ответ"],
    [6, "Ravens Coordinator Bot", "ещё ответ"],
    [7, "Ravens Coordinator Bot", "[вложение без текста]"],
  ]);
});

test("cleanText: NBSP and whitespace normalized and truncated", () => {
  assert.equal(cleanText("  a\u00a0\u00a0b\n\tc  ", 6), "a b c");
  assert.equal(cleanText("abcdefgh", 4), "abcd");
});

test("extractNewMessages: first poll is baseline and sets max id", () => {
  const messages = normalizeMessages([
    { id: "10", sender: "A", text: "old" },
    { id: "12", sender: "B", text: "old2" },
  ]);
  const state = { initialized: false, maxMessageId: 0 };
  const result = extractNewMessages({ messages, state });
  assert.equal(result.baseline, true);
  assert.equal(result.fresh.length, 0);
  assert.equal(result.maxId, 12);
});

test("extractNewMessages: fresh only, ignored sender, outbound own by id/text", () => {
  const state = { initialized: true, maxMessageId: 20 };
  const now = Date.now();
  const messages = normalizeMessages([
    { id: "21", sender: "Wolves Coordinator", text: "наш бот" },
    { id: "22", sender: "Владелец B", text: "вопрос" },
    { id: "23", sender: "", own: true, text: "наш ответ" },
    { id: "24", sender: "", own: true, text: "сообщение Владелец Aа" },
    { id: "25", sender: "Ravens Coordinator Bot", text: "предложение" },
  ]);
  const result = extractNewMessages({
    messages,
    state,
    ignoredSenders: ["Wolves Coordinator"],
    outboundIds: ["23"],
    outboundTexts: [],
    now,
  });
  assert.equal(result.baseline, false);
  assert.deepEqual(result.fresh.map((m) => m.id), [22, 24, 25]);
  assert.equal(result.maxId, 25);
  assert.deepEqual(result.fresh.map((m) => m.sender), ["Владелец B", "__self__", "Ravens Coordinator Bot"]);
});

test("extractNewMessages: own message matching outbound text is ignored", () => {
  const state = { initialized: true, maxMessageId: 30 };
  const messages = normalizeMessages([{ id: "31", sender: "", own: true, text: "ответ из хилого" }]);
  const result = extractNewMessages({
    messages,
    state,
    outboundTexts: [{ at: Date.now(), text: "ответ из хилого" }],
  });
  assert.equal(result.fresh.length, 0);
  assert.equal(result.maxId, 31);
});

test("addressing: owner messages always delivered; others only mention/reply to Wolves Coordinator", () => {
  const addressing = {
    selfMentions: ["@wolves_coordinator_bot", "ai hub"],
    selfReplyNames: ["ai hub", "wolves_coordinator_bot"],
    otherMentions: ["@ravens_coordinator_bot", "@t0lyanthegreat"],
    ownerSenders: ["Владелец B"],
  };
  const toOther = normalizeMessages([{ id: "1", sender: "Ravens Coordinator Bot", text: "@ravens_coordinator_bot переименуй" }])[0];
  assert.equal(isAddressedToSelf(toOther, addressing), false);
  const mentionUs = normalizeMessages([{ id: "2", sender: "Владелец B", text: "@wolves_coordinator_bot сделай" }])[0];
  assert.equal(isAddressedToSelf(mentionUs, addressing), true);
  const replyToUs = normalizeMessages([{ id: "3", sender: "оркестратор A", text: "ответ", replyTo: "Wolves Coordinator" }])[0];
  assert.equal(replyToUs.replyTo, "Wolves Coordinator");
  assert.equal(isAddressedToSelf(replyToUs, addressing), true);
  const ownGeneral = normalizeMessages([{ id: "4", sender: "", own: true, text: "общее сообщение для co-maintainer" }])[0];
  assert.equal(isAddressedToSelf(ownGeneral, addressing), true, "owner messages are delivered for context judgment");
  const ownerGeneral = normalizeMessages([{ id: "5", sender: "Владелец B", text: "Давай с нами обсуждай" }])[0];
  assert.equal(isAddressedToSelf(ownerGeneral, addressing), true);
  const ownCommand = normalizeMessages([{ id: "6", sender: "", own: true, text: "/sessions@wolves_coordinator_bot" }])[0];
  assert.equal(isAddressedToSelf(ownCommand, addressing), false);
  const ownMention = normalizeMessages([{ id: "7", sender: "", own: true, text: "@wolves_coordinator_bot помоги" }])[0];
  assert.equal(isAddressedToSelf(ownMention, addressing), true);
});

test("extractNewMessages: owner messages/replies are queued; other bot not addressed to us is not", () => {
  const addressing = { selfMentions: ["@wolves_coordinator_bot"], selfReplyNames: ["ai hub"], otherMentions: ["@ravens_coordinator_bot"], ownerSenders: ["Владелец B"] };
  const state = { initialized: true, maxMessageId: 10 };
  const messages = normalizeMessages([
    { id: "11", sender: "Ravens Coordinator Bot", text: "@ravens_coordinator_bot не нам" },
    { id: "12", sender: "оркестратор A", text: "ответ нам", replyTo: "Wolves Coordinator" },
    { id: "13", sender: "", own: true, text: "владелец — общее (доставляем, отвечаем по смыслу)" },
    { id: "14", sender: "", own: true, text: "@wolves_coordinator_bot нам" },
    { id: "15", sender: "Владелец B", text: "просто обсуждение" },
  ]);
  const result = extractNewMessages({ messages, state, addressing });
  assert.deepEqual(result.fresh.map((m) => m.id), [12, 13, 14, 15]);
  assert.equal(result.maxId, 15);
});

test("formatWakePrompt includes chat, minecraft events and chat-send hint", () => {
  const prompt = formatWakePrompt([
    { id: "tg:1", source: "telegram", sender: "Владелец B", text: "как дела?" },
    { id: "tg:2", source: "telegram", sender: "__self__", text: "мой вопрос" },
    { id: "mc:1", source: "minecraft", sender: "minecraft", text: "Агент A молчит 100 с." },
  ]);
  assert.match(prompt, /\[чат\] Владелец B: как дела\?/);
  assert.match(prompt, /\[чат\] Владелец A \(ваш аккаунт\): мой вопрос/);
  assert.match(prompt, /\[майнкрафт\] Агент A молчит 100 с\./);
  assert.match(prompt, /chat-send\.mjs/);
});

test("formatWakePrompt urgent marks highest priority", () => {
  const prompt = formatWakePrompt([
    { id: "tg:1", source: "telegram", sender: "Владелец B", text: "срочно" },
  ], { urgent: true });
  assert.match(prompt, /СРОЧНО/);
  assert.match(prompt, /chat-read\.mjs --unread/);
  assert.match(prompt, /chat-send\.mjs/);
  assert.match(prompt, /ids: 1/);
});

test("evaluateMinecraftStatus: healthy status has no anomalies", () => {
  const now = 1_800_000_000_000;
  const status = {
    updatedAt: now - 1000,
    server: { ok: true },
    agents: [
      { name: "Alpha", team: "A", alive: true, status: "playing", lastHeartbeat: now - 5000 },
      { name: "Beta", team: "B", alive: false, status: "dead", lastHeartbeat: now - 999999 },
    ],
  };
  assert.deepEqual(evaluateMinecraftStatus(status, { now }), []);
});

test("evaluateMinecraftStatus: detects stale, server down, stuck and stale agent", () => {
  const now = 1_800_000_000_000;
  const status = {
    updatedAt: now - 400000,
    server: { ok: false, error: "timeout" },
    agents: [
      { name: "Alpha", team: "A", alive: true, status: "stuck", lastHeartbeat: now - 5000 },
      { name: "Bravo", team: "A", alive: true, status: "playing", lastHeartbeat: now - 200000 },
    ],
  };
  const keys = evaluateMinecraftStatus(status, { now }).map((item) => item.key);
  assert.ok(keys.includes("status-stale"));
  assert.ok(keys.includes("server-down"));
  assert.ok(keys.includes("agent:A/Alpha:status:stuck"));
  assert.ok(keys.includes("agent:A/Bravo:stale"));
});

test("evaluateMinecraftStatus: invalid status reported", () => {
  assert.equal(evaluateMinecraftStatus(null)[0].key, "status-invalid");
  assert.equal(evaluateMinecraftStatus({})[0].key, "status-no-updatedAt");
});

test("lock: exclusive, stale lock takeover, release", () => {
  const dir = mkdtempSync(join(tmpdir(), "warhealer-lock-"));
  try {
    const file = join(dir, "test.lock");
    const first = acquireLock(file, { kind: "test" });
    assert.equal(first.ok, true);
    assert.equal(readLock(file).pid, process.pid);
    const second = acquireLock(file, { kind: "test" });
    assert.equal(second.ok, false);
    assert.equal(second.pid, process.pid);
    releaseLock(file);
    assert.equal(readLock(file), null);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
