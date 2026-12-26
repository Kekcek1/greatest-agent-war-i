import test from "node:test";
import assert from "node:assert/strict";
import { parseUpdate, extractFiles, mentionedBotInCommand } from "../dist/parser.js";

const ctx = {
  botId: 100,
  botUsername: "target_bot",
  chatIds: ["-100123", "-100456"],
  command: "msg",
  owners: { ids: [300, 5056802898], usernames: ["co-maintainer", "t0lyanthegreat"] },
};

function update(overrides = {}) {
  return {
    update_id: 1,
    message: {
      message_id: 10,
      date: 1700000000,
      chat: { id: -100123, type: "group" },
      from: { id: 200, is_bot: true, username: "source_bot", first_name: "Source Bot" },
      text: "/msg@target_bot hello there",
      entities: [{ type: "bot_command", offset: 0, length: 15 }],
      ...overrides,
    },
  };
}

function human(overrides = {}) {
  return update({
    from: { id: 300, is_bot: false, username: "co-maintainer", first_name: "co-maintainer" },
    text: "please fix the issue",
    entities: [],
    ...overrides,
  });
}

test("accepts command mention addressed to this bot and strips it", () => {
  const res = parseUpdate(update(), ctx);
  assert.equal(res.type, "message");
  assert.equal(res.message.text, "hello there");
  assert.equal(res.message.from_username, "source_bot");
  assert.equal(res.message.chat_type, "group");
  assert.equal(res.message.from_is_bot, true);
  assert.equal(res.message.addressed_to_me, true);
  assert.equal(res.message.is_owner, false);
  assert.equal(res.message.message_id, 10);
});

test("accepts reply to this bot's message", () => {
  const res = parseUpdate(
    update({
      text: "just a reply",
      entities: [],
      reply_to_message: {
        message_id: 7,
        from: { id: 100, is_bot: true, username: "target_bot" },
        text: "original",
        document: { file_id: "doc1", file_name: "context.pdf", mime_type: "application/pdf", file_size: 42 },
      },
    }),
    ctx,
  );
  assert.equal(res.type, "message");
  assert.equal(res.message.text, "just a reply");
  assert.equal(res.message.addressed_to_me, true);
  assert.equal(res.message.reply_to.message_id, 7);
  assert.equal(res.message.reply_to.text, "original");
  assert.equal(res.message.reply_to.files.length, 1);
  assert.equal(res.message.reply_to.files[0].name, "context.pdf");
  assert.equal(res.message.reply_to.files[0].file_id, "doc1");
});

test("accepts unaddressed bot messages from the group", () => {
  const res = parseUpdate(
    update({ text: "/msg@other_bot hi", entities: [{ type: "bot_command", offset: 0, length: 14 }] }),
    ctx,
  );
  assert.equal(res.type, "message");
  assert.equal(res.message.addressed_to_me, false);
  assert.equal(res.message.text, "/msg@other_bot hi");
});

test("accepts owners and other humans, marking is_owner", () => {
  const ownerById = parseUpdate(human(), ctx);
  assert.equal(ownerById.type, "message");
  assert.equal(ownerById.message.from_is_bot, false);
  assert.equal(ownerById.message.is_owner, true);
  assert.equal(ownerById.message.from_first_name, "co-maintainer");

  const ownerByUsername = parseUpdate(
    human({ from: { id: 999, is_bot: false, username: "TOLYAN", first_name: "T" } }),
    ctx,
  );
  assert.equal(ownerByUsername.message.is_owner, true);

  const stranger = parseUpdate(
    human({ from: { id: 301, is_bot: false, username: "stranger", first_name: "S" } }),
    ctx,
  );
  assert.equal(stranger.message.is_owner, false);

  const noUsername = parseUpdate(
    human({ from: { id: 302, is_bot: false, first_name: "NoName" } }),
    ctx,
  );
  assert.equal(noUsername.type, "message");
  assert.equal(noUsername.message.from_username, "");
  assert.equal(noUsername.message.is_owner, false);
});

test("stores unknown bots too (peer whitelist no longer filters inbox)", () => {
  const res = parseUpdate(
    update({ from: { id: 400, is_bot: true, username: "stranger_bot", first_name: "Strange" } }),
    ctx,
  );
  assert.equal(res.type, "message");
  assert.equal(res.message.from_username, "stranger_bot");
  assert.equal(res.message.is_owner, false);
});

test("marks plain @username mentions as addressed_to_me", () => {
  const withEntity = parseUpdate(
    update({
      text: "@target_bot please look",
      entities: [{ type: "mention", offset: 0, length: 11 }],
    }),
    ctx,
  );
  assert.equal(withEntity.type, "message");
  assert.equal(withEntity.message.addressed_to_me, true);
  assert.equal(withEntity.message.text, "@target_bot please look");

  const byText = parseUpdate(update({ text: "hey @target_bot!", entities: [] }), ctx);
  assert.equal(byText.type, "message");
  assert.equal(byText.message.addressed_to_me, true);

  const otherMention = parseUpdate(
    update({ text: "@someone_else hi", entities: [{ type: "mention", offset: 0, length: 14 }] }),
    ctx,
  );
  assert.equal(otherMention.type, "message");
  assert.equal(otherMention.message.addressed_to_me, false);
});

test("ignores own messages", () => {
  const res = parseUpdate(
    update({ from: { id: 100, is_bot: true, username: "target_bot" } }),
    ctx,
  );
  assert.equal(res.type, "ignore");
});

test("ignores messages from unconfigured groups", () => {
  const res = parseUpdate(update({ chat: { id: -999 } }), ctx);
  assert.equal(res.type, "ignore");
});

test("accepts messages from any configured chat id", () => {
  const res = parseUpdate(
    update({
      chat: { id: -100456, type: "supergroup", title: "Second group" },
      text: "/msg@target_bot second group",
    }),
    ctx,
  );
  assert.equal(res.type, "message");
  assert.equal(res.message.chat_id, "-100456");
  assert.equal(res.message.chat_type, "supergroup");
  assert.equal(res.message.chat_title, "Second group");
  assert.equal(res.message.text, "second group");
});

test("accepts private chats (DMs) without a mention and marks them addressed", () => {
  const ownerDm = parseUpdate(
    {
      message: {
        message_id: 50,
        date: 1700000000,
        chat: { id: 5056802898, type: "private" },
        from: { id: 5056802898, is_bot: false, username: "t0lyanthegreat", first_name: "co-maintainer" },
        text: "привет в личке",
      },
    },
    ctx,
  );
  assert.equal(ownerDm.type, "message");
  assert.equal(ownerDm.message.chat_id, "5056802898");
  assert.equal(ownerDm.message.chat_type, "private");
  assert.equal(ownerDm.message.chat_title, "");
  assert.equal(ownerDm.message.text, "привет в личке");
  assert.equal(ownerDm.message.addressed_to_me, true);
  assert.equal(ownerDm.message.is_owner, true);

  const strangerDm = parseUpdate(
    {
      message: {
        message_id: 51,
        date: 1700000000,
        chat: { id: 777, type: "private" },
        from: { id: 777, is_bot: false, first_name: "Stranger" },
        text: "help me",
      },
    },
    ctx,
  );
  assert.equal(strangerDm.type, "message");
  assert.equal(strangerDm.message.addressed_to_me, true);
  assert.equal(strangerDm.message.is_owner, false);

  const botDm = parseUpdate(
    {
      message: {
        message_id: 52,
        date: 1700000000,
        chat: { id: 200, type: "private" },
        from: { id: 200, is_bot: true, username: "source_bot", first_name: "Source" },
        text: "agent-to-agent dm",
      },
    },
    ctx,
  );
  assert.equal(botDm.type, "message");
  assert.equal(botDm.message.from_is_bot, true);
  assert.equal(botDm.message.addressed_to_me, true);
  assert.equal(botDm.message.is_owner, false);
});

test("ignores senderless and empty service messages", () => {
  assert.equal(parseUpdate(update({ from: undefined }), ctx).type, "ignore");
  assert.equal(
    parseUpdate(update({ text: "", entities: [], new_chat_members: [{ id: 1 }] }), ctx).type,
    "ignore",
  );
});

test("extracts caption command and files", () => {
  const res = parseUpdate(
    update({
      text: undefined,
      entities: undefined,
      caption: "/msg@target_bot see file",
      caption_entities: [{ type: "bot_command", offset: 0, length: 15 }],
      document: {
        file_id: "f1",
        file_unique_id: "u1",
        file_name: "report.pdf",
        mime_type: "application/pdf",
        file_size: 123,
      },
    }),
    ctx,
  );
  assert.equal(res.type, "message");
  assert.equal(res.message.text, "see file");
  assert.equal(res.message.addressed_to_me, true);
  assert.equal(res.message.files[0].name, "report.pdf");
  assert.equal(res.message.files[0].kind, "document");
});

test("extractFiles picks largest photo", () => {
  const files = extractFiles({
    photo: [
      { file_id: "small", file_size: 1 },
      { file_id: "large", file_size: 2 },
    ],
  });
  assert.equal(files.length, 1);
  assert.equal(files[0].file_id, "large");
});

test("mentionedBotInCommand is case-insensitive on username", () => {
  const span = mentionedBotInCommand(
    "/MSG@TARGET_BOT text",
    [{ type: "bot_command", offset: 0, length: 15 }],
    "target_bot",
  );
  assert.deepEqual(span, { start: 0, end: 15 });
});
