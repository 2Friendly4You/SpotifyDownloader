import assert from "node:assert/strict";
import { test } from "node:test";
import {
  canRetryFailedTracks,
  isRetryActive,
  retrySummaryKind,
  withCacheBuster,
} from "../src/retryHelpers.ts";

test("canRetryFailedTracks is true only for completed jobs with a ZIP url and failed tracks", () => {
  assert.equal(
    canRetryFailedTracks({
      status: "completed",
      url: "/api/download/abc",
      failedTracks: [{ title: "Artist - Song", reason: "bot_blocked" }],
    }),
    true
  );
  assert.equal(
    canRetryFailedTracks({ status: "completed", url: "/api/download/abc", failedTracks: [] }),
    false
  );
  assert.equal(
    canRetryFailedTracks({ status: "completed", url: "/api/download/abc", failedTracks: undefined }),
    false
  );
  assert.equal(
    canRetryFailedTracks({
      status: "completed",
      url: null,
      failedTracks: [{ title: "Artist - Song", reason: "not_found" }],
    }),
    false
  );
  assert.equal(
    canRetryFailedTracks({
      status: "retrying",
      url: "/api/download/abc",
      failedTracks: [{ title: "Artist - Song", reason: "not_found" }],
    }),
    false
  );
  assert.equal(
    canRetryFailedTracks({
      status: "failed",
      url: null,
      failedTracks: [{ title: "Artist - Song", reason: "not_found" }],
    }),
    false
  );
});

test("isRetryActive identifies running and queued retry jobs", () => {
  assert.equal(isRetryActive({ status: "retrying", isRetrying: true }), true);
  assert.equal(isRetryActive({ status: "retrying", isRetrying: false }), true);
  assert.equal(isRetryActive({ status: "queued", isRetrying: true }), true);
  assert.equal(isRetryActive({ status: "queued", isRetrying: false }), false);
  assert.equal(isRetryActive({ status: "completed", isRetrying: false }), false);
  assert.equal(isRetryActive({ status: "pending", isRetrying: false }), false);
});

test("retrySummaryKind classifies retry outcomes cleanly", () => {
  assert.equal(retrySummaryKind(undefined), null);
  assert.equal(retrySummaryKind({ error: "Not enough disk space available to retry failed songs." }), "error");
  assert.equal(retrySummaryKind({ attempted: 3, succeeded: 3, failed: 0 }), "all_succeeded");
  assert.equal(retrySummaryKind({ attempted: 3, succeeded: 2, failed: 1 }), "partial");
  assert.equal(retrySummaryKind({ attempted: 2, succeeded: 0, failed: 2 }), "none_succeeded");
  assert.equal(retrySummaryKind({ attempted: 0, succeeded: 0, failed: 0 }), null);
});

test("withCacheBuster appends a version query parameter cleanly", () => {
  assert.equal(withCacheBuster("/api/download/123", 42), "/api/download/123?v=42");
  assert.equal(withCacheBuster("/api/download/123?foo=bar", 42), "/api/download/123?foo=bar&v=42");
  assert.equal(withCacheBuster("", 42), "");
});
