import assert from "node:assert/strict";
import { test } from "node:test";
import { createThrottledPersister, isActiveRequest, selectRequestsToPoll } from "../src/pollingHelpers.ts";

function req(unique_id, status) {
  return {
    unique_id,
    searchQuery: unique_id,
    url: null,
    status,
    message: "",
    timestamp: "2026-01-01T00:00:00.000Z",
    audio_format: "youtube-music",
    lyrics_format: "none",
    output_format: "mp3",
  };
}

test("periodic polling only targets active requests while full refresh includes all", () => {
  const list = [
    req("a", "pending"),
    req("b", "queued"),
    req("c", "retrying"),
    req("d", "completed"),
    req("e", "failed"),
  ];

  assert.equal(isActiveRequest(list[0]), true);
  assert.equal(isActiveRequest(list[3]), false);

  assert.deepEqual(
    selectRequestsToPoll(list, true).map((item) => item.unique_id),
    ["a", "b", "c"]
  );
  assert.deepEqual(
    selectRequestsToPoll(list, false).map((item) => item.unique_id),
    ["a", "b", "c", "d", "e"]
  );
});

test("throttled persister coalesces rapid progress writes and flushes immediately on structural changes", () => {
  const writes = [];
  let scheduledFn = null;
  let nextId = 1;
  const timers = {
    setTimeout(fn) {
      scheduledFn = fn;
      return nextId++;
    },
    clearTimeout() {
      scheduledFn = null;
    },
  };

  const persister = createThrottledPersister((val) => writes.push(val), 1500, timers);

  persister.schedule([1]);
  persister.schedule([1, 2]);
  persister.schedule([1, 2, 3]);
  assert.deepEqual(writes, []);

  // Timer fires once with the latest snapshot
  assert.ok(scheduledFn);
  scheduledFn();
  assert.deepEqual(writes, [[1, 2, 3]]);

  // Structural writeNow cancels pending throttled write and writes right away
  persister.schedule([4]);
  persister.writeNow([5]);
  assert.deepEqual(writes, [[1, 2, 3], [5]]);
  assert.equal(scheduledFn, null);

  // Explicit flush drains pending write
  persister.schedule([6]);
  persister.flush();
  assert.deepEqual(writes, [[1, 2, 3], [5], [6]]);
});
