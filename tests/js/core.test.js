// Unit tests for app/static/lyrics-core.js:  node --test tests/js/
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const C = require("../../app/static/lyrics-core.js");

test("activeIndex matches lrc.active_index", () => {
  const t = [1000, 2000, 3000];
  assert.equal(C.activeIndex(t, 0), -1);
  assert.equal(C.activeIndex(t, 999), -1);
  assert.equal(C.activeIndex(t, 1000), 0);
  assert.equal(C.activeIndex(t, 2500), 1);
  assert.equal(C.activeIndex(t, 1e9), 2);
  assert.equal(C.activeIndex([], 5), -1);
});

test("synced lyrics get an intro line when they start after 0:00", () => {
  const v = C.displayLines(["one", "two"], [4000, 9000], "synced");
  assert.deepEqual(v.texts, [C.BREAK, "one", "two"]);
  assert.deepEqual(v.times, [0, 4000, 9000]);
  assert.equal(v.shift, 1);
  assert.equal(C.syncedIndex(v, 0), 0);          // intro
  assert.equal(C.syncedIndex(v, 4000), 1);
  assert.equal(C.syncedIndex(v, 9500), 2);
  // no intro when the song starts on a line at 0, or with a break, or for plain lyrics
  assert.equal(C.displayLines(["a"], [0], "synced").shift, 0);
  assert.equal(C.displayLines([C.BREAK, "a"], [2000, 3000], "synced").shift, 0);
  assert.equal(C.displayLines(["a", "b"], [0, 0], "plain").shift, 0);
});

test("plain: fit to song spreads lines over the track", () => {
  assert.equal(C.plainIndex(10, 100000, 0, 0, null), 0);
  assert.equal(C.plainIndex(10, 100000, 55000, 0, null), 5);
  assert.equal(C.plainIndex(10, 100000, 100000, 0, null), 9);     // clamped
  assert.equal(C.plainIndex(10, 0, 5000, 0, null), 0);              // unknown length
});

test("plain: fixed pace is one line every N seconds", () => {
  assert.equal(C.plainIndex(20, 200000, 0, 4, null), 0);
  assert.equal(C.plainIndex(20, 200000, 8100, 4, null), 2);
  assert.equal(C.plainIndex(20, 200000, 1e7, 4, null), 19);
});

test("plain: after a swipe, continue from the chosen line", () => {
  const anchor = { line: 6, at: 30000 };
  // fixed pace: 4 s per line from line 6 at 0:30
  assert.equal(C.plainIndex(20, 200000, 30000, 4, anchor), 6);
  assert.equal(C.plainIndex(20, 200000, 38500, 4, anchor), 8);
  // fit to song: remaining 14 lines over remaining 170 s, ending at the last line
  assert.equal(C.plainIndex(20, 200000, 30000, 0, anchor), 6);
  assert.equal(C.plainIndex(20, 200000, 30000 + 170000 / 2, 0, anchor), 13);
  assert.equal(C.plainIndex(20, 200000, 199999, 0, anchor), 19);
  // time before the anchor doesn't go backwards
  assert.equal(C.plainIndex(20, 200000, 10000, 4, anchor), 6);
});

test("snapIndex picks the line under the focus point, with momentum", () => {
  const centers = [20, 80, 140, 200, 260];      // line centres in the list
  // list moved so that line 2 (140) sits under the focus point 100: ty = -40
  assert.equal(C.snapIndex(centers, 100, -40, 0), 2);
  assert.equal(C.snapIndex(centers, 100, -40 - 25, 0), 2);         // nearest still 2
  assert.equal(C.snapIndex(centers, 100, -40 - 35, 0), 3);
  // a quick flick upwards (list moving up, negative velocity) carries further
  assert.ok(C.snapIndex(centers, 100, -40, -0.6) > 2);
  // flick down goes back towards the start; huge velocities are capped
  assert.equal(C.snapIndex(centers, 100, -40, 50), 0);
  assert.equal(C.snapIndex([], 100, 0, 0), 0);
});

test("rubberBand resists dragging past the ends", () => {
  assert.equal(C.rubberBand(50, -500, 100), 50);
  assert.equal(C.rubberBand(200, -500, 100), 135);
  assert.equal(C.rubberBand(-600, -500, 100), -535);
});

test("resumeLeft counts down, and holds while the finger is down", () => {
  assert.equal(C.resumeLeft(1000, 1000, 6000, false), 6000);
  assert.equal(C.resumeLeft(1000, 5000, 6000, false), 2000);
  assert.equal(C.resumeLeft(1000, 9000, 6000, false), 0);
  assert.equal(C.resumeLeft(1000, 9000, 6000, true), 6000);
});

test("wheelSteps turns pixels, lines and pages into line steps", () => {
  let r = C.wheelSteps(0, 30, 0, 50);
  assert.deepEqual(r, { steps: 0, acc: 30 });
  r = C.wheelSteps(r.acc, 30, 0, 50);              // trackpad: small deltas add up
  assert.deepEqual(r, { steps: 1, acc: 10 });
  assert.equal(C.wheelSteps(0, -120, 0, 50).steps, -2);
  assert.equal(C.wheelSteps(0, 3, 1, 50).steps, 2); // DOM_DELTA_LINE: 3 lines ≈ 120 px
  assert.equal(C.wheelSteps(0, 1, 2, 50).steps, 8); // DOM_DELTA_PAGE
});

test("fmt", () => {
  assert.equal(C.fmt(0), "0:00");
  assert.equal(C.fmt(83500), "1:23");
  assert.equal(C.fmt(-5), "0:00");
});

test("retryLabel counts down whole seconds, then says it's retrying", () => {
  assert.equal(C.retryLabel(10000, 0), "retrying in 10 s");
  assert.equal(C.retryLabel(10000, 1500), "retrying in 9 s");      // 8.5 s left rounds up
  assert.equal(C.retryLabel(10000, 9001), "retrying in 1 s");
  assert.equal(C.retryLabel(10000, 10000), "retrying now…");
  assert.equal(C.retryLabel(10000, 12000), "retrying now…");       // poll in flight
  assert.equal(C.retryLabel(0, 5), "retrying…");                    // unknown time
});

test("version labels", () => {
  assert.equal(C.diffLabel(0.3), "same length");
  assert.equal(C.diffLabel(3), "+3 s");
  assert.equal(C.diffLabel(-1.4), "−1 s");
  const v = { id: 12, kind: "synced", track: "Song (Radio Edit)", album: "Single", duration: 203, diff: 3 };
  assert.equal(C.versionLine(v), "Synced · 3:23 (+3 s)");
  assert.equal(C.versionLine({ kind: "plain", duration: 0, diff: 0 }), "Plain text · length unknown");
  assert.equal(C.versionDetail(v, "Song"), "Song (Radio Edit) · Single");
  assert.equal(C.versionDetail({ track: "song", album: "Live" }, "Song"), "Live");
  assert.equal(C.versionsButton(0, null, 0, true), "");
  assert.equal(C.versionsButton(3, null, 1, true), "3 versions");
  assert.equal(C.versionsButton(1, null, 0, false), "1 other version");
  assert.equal(C.versionsButton(3, 12, 2, true), "Version 2 of 3");
});
