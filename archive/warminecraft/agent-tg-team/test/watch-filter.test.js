import test from "node:test";
import assert from "node:assert/strict";
import {
  effectiveWatchFilter,
  matchesWatchFilter,
  parseWatchFilterOverride,
} from "../dist/watch-filter.js";

test("parses persistent and temporary watch filter overrides", () => {
  assert.deepEqual(parseWatchFilterOverride('{"filter":"owner"}', 1000), { filter: "owner" });
  assert.deepEqual(parseWatchFilterOverride('{"filter":"relevant","until":2000}', 1000), {
    filter: "relevant",
    until: 2000,
  });
  assert.equal(parseWatchFilterOverride('{"filter":"off","until":2000}', 2000), null);
  assert.deepEqual(parseWatchFilterOverride('"addressed"', 1000), { filter: "addressed" });
  assert.equal(parseWatchFilterOverride("garbage", 1000), null);
  assert.equal(parseWatchFilterOverride('{"filter":"bogus"}', 1000), null);
  assert.equal(parseWatchFilterOverride(null, 1000), null);
});

test("temporary override falls back to project config after expiry", () => {
  const raw = '{"filter":"off","until":5000}';
  assert.equal(effectiveWatchFilter(raw, "all", 1000), "off");
  assert.equal(effectiveWatchFilter(raw, "all", 5000), "all");
  assert.equal(effectiveWatchFilter(null, "relevant", 1000), "relevant");
});

test("matches filters against owner, addressed, DM and ordinary rows", () => {
  const owner = { is_owner: true, addressed: false, chat_type: "supergroup", chat_id: "-100" };
  const addressed = { is_owner: false, addressed: true, chat_type: "supergroup", chat_id: "-100" };
  const dm = { is_owner: false, addressed: false, chat_type: "private", chat_id: "50568" };
  const plain = { is_owner: false, addressed: false, chat_type: "supergroup", chat_id: "-100" };

  for (const row of [owner, addressed, dm, plain]) assert.equal(matchesWatchFilter("all", row), true);
  for (const row of [owner, addressed, dm, plain]) assert.equal(matchesWatchFilter("off", row), false);
  assert.equal(matchesWatchFilter("owner", owner), true);
  assert.equal(matchesWatchFilter("owner", addressed), false);
  assert.equal(matchesWatchFilter("owner", plain), false);
  assert.equal(matchesWatchFilter("addressed", addressed), true);
  assert.equal(matchesWatchFilter("addressed", dm), true);
  assert.equal(matchesWatchFilter("addressed", plain), false);
  assert.equal(matchesWatchFilter("relevant", owner), true);
  assert.equal(matchesWatchFilter("relevant", dm), true);
  assert.equal(matchesWatchFilter("relevant", plain), false);
});
