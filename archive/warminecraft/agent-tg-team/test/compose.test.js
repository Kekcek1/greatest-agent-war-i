import test from "node:test";
import assert from "node:assert/strict";
import {
  MAX_CAPTION_LENGTH,
  botPrefix,
  entityForPrefix,
  humanPrefix,
  planCaption,
  planTextParts,
  splitText,
} from "../dist/compose.js";

test("prefix formats for bots and humans", () => {
  assert.deepEqual(botPrefix("msg", "@Target_Bot"), {
    text: "/msg@target_bot",
    entityType: "bot_command",
  });
  assert.deepEqual(humanPrefix("@co-maintainer"), { text: "@co-maintainer", entityType: "mention" });
  assert.deepEqual(entityForPrefix(botPrefix("msg", "target_bot")), [
    { type: "bot_command", offset: 0, length: 15 },
  ]);
  assert.deepEqual(entityForPrefix(humanPrefix("co-maintainer")), [
    { type: "mention", offset: 0, length: 7 },
  ]);
});

test("reply mode sends plain chunks without prefix", () => {
  const parts = planTextParts({ text: "hello", useReply: true, replyTo: 77 });
  assert.equal(parts.length, 1);
  assert.equal(parts[0].text, "hello");
  assert.equal(parts[0].replyTo, 77);
  assert.equal(parts[0].entities, undefined);
});

test("bot mention mode prefixes text and attaches bot_command entity", () => {
  const parts = planTextParts({
    text: "hello",
    useReply: false,
    prefix: botPrefix("msg", "target_bot"),
  });
  assert.equal(parts.length, 1);
  assert.equal(parts[0].text, "/msg@target_bot hello");
  assert.deepEqual(parts[0].entities, [{ type: "bot_command", offset: 0, length: 15 }]);
});

test("human mention mode uses @username mention entity", () => {
  const parts = planTextParts({
    text: "short answer",
    useReply: false,
    prefix: humanPrefix("co-maintainer"),
  });
  assert.equal(parts[0].text, "@co-maintainer short answer");
  assert.deepEqual(parts[0].entities, [{ type: "mention", offset: 0, length: 7 }]);
});

test("broadcast mode has no prefix, entities or reply", () => {
  const parts = planTextParts({ text: "hello group", useReply: false, prefix: null });
  assert.equal(parts[0].text, "hello group");
  assert.equal(parts[0].entities, undefined);
  assert.equal(parts[0].replyTo, undefined);
});

test("long text is split into bounded mention-addressed chunks", () => {
  const text = ("word ".repeat(2000)).trim();
  const parts = planTextParts({
    text,
    useReply: false,
    prefix: botPrefix("msg", "target_bot"),
    maxLen: 500,
  });
  assert.ok(parts.length > 5);
  for (const part of parts) {
    assert.ok(part.text.length <= 500, `chunk too long: ${part.text.length}`);
    assert.ok(part.text.startsWith("/msg@target_bot "));
    assert.equal(part.entities[0].length, 15);
  }
  const joined = parts.map((p) => p.text.slice(16)).join(" ");
  assert.equal(joined.replace(/\s+/g, " "), text.replace(/\s+/g, " "));
});

test("splitText does not split surrogate pairs", () => {
  const text = "a".repeat(9) + "😀" + "b".repeat(20);
  const chunks = splitText(text, 10);
  assert.equal(chunks[0], "a".repeat(9));
  assert.equal(chunks.join(""), text);
});

test("caption respects 1024 limit and carries bot command mention", () => {
  const text = "x".repeat(5000);
  const cap = planCaption({ text, useReply: false, prefix: botPrefix("msg", "target_bot") });
  assert.ok(cap.caption.length <= MAX_CAPTION_LENGTH);
  assert.ok(cap.caption.startsWith("/msg@target_bot "));
  assert.ok(cap.rest.length > 0);
  assert.equal(cap.part.length + cap.rest.length, 5000);
});

test("caption in reply mode has no mention and may be undefined", () => {
  const empty = planCaption({ text: "", useReply: true });
  assert.equal(empty.caption, undefined);
  const short = planCaption({ text: "note", useReply: true });
  assert.equal(short.caption, "note");
  assert.equal(short.rest, "");
});

test("mention-only caption is produced when text is empty", () => {
  const cap = planCaption({ text: "", useReply: false, prefix: botPrefix("msg", "target_bot") });
  assert.equal(cap.caption, "/msg@target_bot");
  assert.deepEqual(cap.entities, [{ type: "bot_command", offset: 0, length: 15 }]);
});

test("broadcast caption caps at 1024 with no entities", () => {
  const cap = planCaption({ text: "y".repeat(2000), useReply: false, prefix: null });
  assert.equal(cap.caption.length, MAX_CAPTION_LENGTH);
  assert.equal(cap.entities, undefined);
  assert.ok(cap.rest.length > 0);
});
