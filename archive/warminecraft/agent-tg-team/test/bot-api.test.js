import test from "node:test";
import assert from "node:assert/strict";
import {
  DENIED_API_METHODS,
  MEDIA_METHODS,
  buildPollParams,
  isChatScopedMethod,
  isDeniedApiMethod,
  summarizePoll,
  summarizePollAnswers,
} from "../dist/bot-api.js";

test("denies poller-conflicting and session-killing Bot API methods", () => {
  for (const method of ["getUpdates", "setWebhook", "close", "logOut", "GETUPDATES"]) {
    assert.equal(isDeniedApiMethod(method), true, method);
  }
  assert.equal(isDeniedApiMethod("sendMessage"), false);
  assert.equal(isDeniedApiMethod("sendPoll"), false);
  assert.equal(isDeniedApiMethod("getChat"), false);
  assert.deepEqual(DENIED_API_METHODS, ["getupdates", "setwebhook", "close", "logout"]);
});

test("identifies chat-scoped methods for default chat_id injection", () => {
  for (const method of ["sendMessage", "sendPoll", "editMessageText", "deleteMessage", "pinChatMessage", "setMessageReaction", "createForumTopic", "stopPoll"]) {
    assert.equal(isChatScopedMethod(method), true, method);
  }
  for (const method of ["getChat", "getMe", "getFile", "getChatMember", "getChatAdministrators"]) {
    assert.equal(isChatScopedMethod(method), false, method);
  }
});

test("maps media kinds to Bot API methods", () => {
  assert.equal(MEDIA_METHODS.photo, "sendPhoto");
  assert.equal(MEDIA_METHODS.video, "sendVideo");
  assert.equal(MEDIA_METHODS.document, "sendDocument");
  assert.equal(MEDIA_METHODS.voice, "sendVoice");
  assert.equal(MEDIA_METHODS.video_note, "sendVideoNote");
});

test("builds modern sendPoll parameters", () => {
  const params = buildPollParams(
    {
      question: "Pick one",
      options: ["A", "B"],
      type: "quiz",
      is_anonymous: false,
      correct_option_ids: [1],
      explanation: "because",
      reply_to: 42,
      open_period: 60,
    },
    "-100123",
  );
  assert.deepEqual(params, {
    chat_id: "-100123",
    question: "Pick one",
    options: [{ text: "A" }, { text: "B" }],
    type: "quiz",
    is_anonymous: false,
    correct_option_ids: [1],
    explanation: "because",
    open_period: 60,
    reply_parameters: { message_id: 42 },
  });
  assert.equal("allows_multiple_answers" in params, false);
});

test("summarizes Telegram Poll state and poll_answer aggregates", () => {
  const summary = summarizePoll({
    id: "p1",
    question: "Best?",
    type: "regular",
    is_closed: false,
    total_voter_count: 3,
    correct_option_ids: [0],
    options: [
      { text: "A", voter_count: 2 },
      { text: "B", voter_count: 1 },
    ],
  });
  assert.deepEqual(summary, {
    poll_id: "p1",
    question: "Best?",
    type: "regular",
    is_closed: false,
    total_voter_count: 3,
    options: [
      { index: 0, text: "A", voter_count: 2 },
      { index: 1, text: "B", voter_count: 1 },
    ],
    correct_option_ids: [0],
    source: "poll_state",
  });

  const fromAnswers = summarizePollAnswers("p2", "Q", "regular", [
    { option_ids: [0] },
    { option_ids: [1, 0] },
    { option_ids: [] },
  ]);
  assert.equal(fromAnswers.total_voter_count, 3);
  assert.deepEqual(fromAnswers.options, [
    { index: 0, text: "option 0", voter_count: 2 },
    { index: 1, text: "option 1", voter_count: 1 },
  ]);
  assert.equal(fromAnswers.source, "poll_answers");
});
