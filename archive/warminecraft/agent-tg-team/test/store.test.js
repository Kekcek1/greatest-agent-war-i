import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { Store } from "../dist/store.js";

function tempStore() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "agent-tg-team-test-"));
  return { store: new Store(dir), dir };
}

const msg = (id, overrides = {}) => ({
  chat_id: "-100123",
  chat_type: "supergroup",
  chat_title: "Agents group",
  chat_username: "",
  message_id: id,
  from_id: 200,
  from_username: "source_bot",
  from_first_name: "Source",
  from_is_bot: true,
  is_owner: false,
  addressed_to_me: true,
  date: 1700000000 + id,
  text: "hi",
  files: [],
  reply_to: null,
  ...overrides,
});

test("deduplicates incoming messages by chat_id+message_id and keeps sender metadata", () => {
  const { store } = tempStore();
  const first = store.insertMessage(msg(1));
  assert.equal(typeof first, "number");
  assert.equal(store.insertMessage(msg(1)), null);
  const second = store.insertMessage(
    msg(2, { from_id: 300, from_username: "co-maintainer", from_is_bot: false, is_owner: true, addressed_to_me: false }),
  );
  assert.equal(typeof second, "number");
  assert.ok(second > first);
  const rows = store.history({ limit: 10 });
  assert.equal(rows.length, 2);
  assert.equal(rows[0].from_username, "source_bot");
  assert.equal(rows[0].chat_id, "-100123");
  assert.equal(rows[0].chat_type, "supergroup");
  assert.equal(rows[0].chat_title, "Agents group");
  assert.equal(rows[0].from_is_bot, true);
  assert.equal(rows[1].from_is_bot, false);
  assert.equal(rows[1].is_owner, true);
  assert.equal(rows[1].addressed_to_me, false);
  assert.equal(rows[1].from_first_name, "Source");
  store.close();
});

test("cursor controls unread messages and history is read-only", () => {
  const { store } = tempStore();
  store.insertMessage(msg(1, { from_username: "a_bot" }));
  store.insertMessage(msg(2, { from_username: "b_bot" }));
  assert.equal(store.unreadCount(), 2);
  const unread = store.listUnread(10);
  assert.equal(unread.length, 2);
  store.setCursor(unread[0].seq);
  assert.equal(store.unreadCount(), 1);
  assert.equal(store.history({ limit: 10 }).length, 2);
  assert.equal(store.history({ peer: "@a_bot", limit: 10 }).length, 1);
  assert.equal(store.latestFromSender({ username: "b_bot" }).message_id, 2);
  assert.equal(store.latestFromSender({ id: 200 }).message_id, 2);
  store.close();
});

test("history supports after_seq ranges, chat_id filter and ascending order", () => {
  const { store } = tempStore();
  const s1 = store.insertMessage(msg(1, { chat_id: "-100123", text: "one" }));
  const s2 = store.insertMessage(msg(2, { chat_id: "-100456", chat_title: "Other", text: "two" }));
  const s3 = store.insertMessage(msg(3, { chat_id: "-100123", text: "three" }));
  const after = store.history({ afterSeq: Number(s1), limit: 10 });
  assert.deepEqual(after.map((m) => m.seq), [Number(s2), Number(s3)]);
  const chat = store.history({ chatId: "-100456", afterSeq: 0, limit: 10 });
  assert.deepEqual(chat.map((m) => m.text), ["two"]);
  const range = store.history({ afterSeq: Number(s1), beforeSeq: Number(s3), limit: 10 });
  assert.deepEqual(range.map((m) => m.text), ["two"]);
  const latest = store.history({ limit: 2 });
  assert.deepEqual(latest.map((m) => m.text), ["two", "three"]);
  store.close();
});

test("stores polls, poll state and per-voter answers separately", () => {
  const { store } = tempStore();
  store.rememberPoll({ pollId: "poll-1", chatId: "-100123", messageId: 55, question: "First?", type: "regular" });
  store.rememberPoll({ pollId: "poll-2", chatId: "-100123", messageId: 56, question: "Second?", type: "quiz" });
  store.recordPollAnswer({ poll_id: "poll-1", user: { id: 7, username: "u7" }, option_ids: [0] });
  store.recordPollAnswer({ poll_id: "poll-1", user: { id: 7, username: "u7" }, option_ids: [1] });
  store.recordPollAnswer({ poll_id: "poll-1", user: { id: 8, username: "u8" }, option_ids: [0] });
  const p1 = store.findPoll({ pollId: "poll-1" });
  assert.equal(p1.message_id, 55);
  assert.equal(p1.answers.length, 2);
  assert.deepEqual(p1.answers.find((a) => a.user_id === 7).option_ids, [1]);
  const byMessage = store.findPoll({ messageId: 56, chatId: "-100123" });
  assert.equal(byMessage.poll_id, "poll-2");
  store.recordPollState({
    id: "poll-1",
    question: "First?",
    type: "regular",
    is_closed: true,
    total_voter_count: 2,
    options: [{ text: "A", voter_count: 1 }, { text: "B", voter_count: 1 }],
  });
  assert.equal(store.findPoll({ pollId: "poll-1" }).state.is_closed, true);
  assert.equal(store.findPoll({ pollId: "missing" }), null);
  store.close();
});

test("lease is exclusive and released", () => {
  const { store } = tempStore();
  assert.equal(store.tryAcquireLease("owner-a", process.pid, 60_000), true);
  assert.equal(store.tryAcquireLease("owner-b", process.pid, 60_000), false);
  store.releaseLease("owner-a");
  assert.equal(store.tryAcquireLease("owner-b", process.pid, 60_000), true);
  store.close();
});

test("lease with dead pid can be taken over", () => {
  const { store } = tempStore();
  store.tryAcquireLease("dead-owner", 99999999, 60_000);
  assert.equal(store.tryAcquireLease("new-owner", process.pid, 60_000), true);
  store.close();
});

test("migrates a v1.0 database that lacks sender/owner columns", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "agent-tg-team-migrate-"));
  const db = new DatabaseSync(path.join(dir, "state.sqlite"));
  db.exec(`
    CREATE TABLE messages (
      seq INTEGER PRIMARY KEY AUTOINCREMENT,
      chat_id TEXT NOT NULL,
      message_id INTEGER NOT NULL,
      from_id INTEGER NOT NULL,
      from_username TEXT NOT NULL,
      date INTEGER NOT NULL,
      text TEXT NOT NULL,
      files TEXT NOT NULL,
      reply_to TEXT,
      received_at INTEGER NOT NULL,
      UNIQUE(chat_id, message_id)
    );
  `);
  db.close();
  const store = new Store(dir);
  const seq = store.insertMessage(msg(5, { is_owner: true, from_is_bot: false, addressed_to_me: false }));
  assert.equal(typeof seq, "number");
  const rows = store.history({ limit: 5 });
  assert.equal(rows[0].is_owner, true);
  assert.equal(rows[0].from_is_bot, false);
  assert.equal(rows[0].chat_type, "supergroup");
  store.close();
});
