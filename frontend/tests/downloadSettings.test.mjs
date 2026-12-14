// Run with `pnpm test` (Node's built-in runner; Node strips the TypeScript types).
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  DEFAULT_DOWNLOAD_SETTINGS,
  DOWNLOAD_SETTINGS_STORAGE_KEY,
  loadDownloadSettings,
  sanitizeDownloadSettings,
  saveDownloadSettings,
} from "../src/downloadSettings.ts";

function createMemoryStorage(initial = {}) {
  const store = new Map(Object.entries(initial));
  return {
    getItem(key) {
      return store.has(key) ? store.get(key) : null;
    },
    setItem(key, value) {
      store.set(key, String(value));
    },
    dump() {
      return Object.fromEntries(store.entries());
    },
  };
}

test("saves and restores valid download settings under the versioned storage key", () => {
  const storage = createMemoryStorage();
  const chosen = {
    audioFormat: "soundcloud",
    lyricsFormat: "genius",
    outputFormat: "m4a",
  };

  assert.equal(saveDownloadSettings(chosen, storage), true);
  assert.ok(storage.getItem(DOWNLOAD_SETTINGS_STORAGE_KEY));
  assert.deepEqual(loadDownloadSettings(storage), chosen);
});

test("returns defaults when nothing is stored", () => {
  const storage = createMemoryStorage();
  assert.deepEqual(loadDownloadSettings(storage), DEFAULT_DOWNLOAD_SETTINGS);
});

test("discards removed or invalid values like bandcamp and keeps valid fields", () => {
  const storage = createMemoryStorage({
    [DOWNLOAD_SETTINGS_STORAGE_KEY]: JSON.stringify({
      audioFormat: "bandcamp",
      lyricsFormat: "synced",
      outputFormat: "aac",
    }),
  });

  assert.deepEqual(loadDownloadSettings(storage), {
    audioFormat: DEFAULT_DOWNLOAD_SETTINGS.audioFormat,
    lyricsFormat: "synced",
    outputFormat: DEFAULT_DOWNLOAD_SETTINGS.outputFormat,
  });

  // yt-dlp is only used transiently for YouTube URLs and must never be restored as audio provider
  assert.deepEqual(
    sanitizeDownloadSettings({ audioFormat: "yt-dlp", lyricsFormat: 123, outputFormat: "flac" }),
    {
      audioFormat: DEFAULT_DOWNLOAD_SETTINGS.audioFormat,
      lyricsFormat: DEFAULT_DOWNLOAD_SETTINGS.lyricsFormat,
      outputFormat: "flac",
    }
  );
});

test("handles corrupted JSON and non-object payloads without throwing", () => {
  for (const broken of ["{not-json", "null", "[]", '"mp3"', "42", ""]) {
    const storage = createMemoryStorage({ [DOWNLOAD_SETTINGS_STORAGE_KEY]: broken });
    assert.deepEqual(loadDownloadSettings(storage), DEFAULT_DOWNLOAD_SETTINGS);
  }
});

test("handles missing or throwing localStorage (e.g. Private Mode / quota errors)", () => {
  assert.deepEqual(loadDownloadSettings(null), DEFAULT_DOWNLOAD_SETTINGS);
  assert.equal(saveDownloadSettings({ outputFormat: "flac" }, null), false);

  const throwingStorage = {
    getItem() {
      throw new Error("SecurityError: localStorage is disabled");
    },
    setItem() {
      throw new Error("QuotaExceededError");
    },
  };
  assert.deepEqual(loadDownloadSettings(throwingStorage), DEFAULT_DOWNLOAD_SETTINGS);
  assert.equal(saveDownloadSettings({ outputFormat: "flac" }, throwingStorage), false);
});

test("saved user values take precedence over custom or backend defaults", () => {
  const backendDefaults = {
    audioFormat: "youtube",
    lyricsFormat: "azlyrics",
    outputFormat: "ogg",
  };

  // No saved value -> use provided defaults
  const emptyStorage = createMemoryStorage();
  assert.deepEqual(loadDownloadSettings(emptyStorage, backendDefaults), backendDefaults);

  // Saved valid user values override defaults; invalid saved field falls back to provided default
  const storage = createMemoryStorage({
    [DOWNLOAD_SETTINGS_STORAGE_KEY]: JSON.stringify({
      audioFormat: "bandcamp",
      lyricsFormat: "genius",
      outputFormat: "m4a",
    }),
  });
  assert.deepEqual(loadDownloadSettings(storage, backendDefaults), {
    audioFormat: "youtube",
    lyricsFormat: "genius",
    outputFormat: "m4a",
  });
});

test("sanitizes invalid values before saving to storage", () => {
  const storage = createMemoryStorage();
  assert.equal(
    saveDownloadSettings({ audioFormat: "bandcamp", lyricsFormat: "genius", outputFormat: "m4a" }, storage),
    true
  );
  assert.deepEqual(JSON.parse(storage.getItem(DOWNLOAD_SETTINGS_STORAGE_KEY)), {
    audioFormat: DEFAULT_DOWNLOAD_SETTINGS.audioFormat,
    lyricsFormat: "genius",
    outputFormat: "m4a",
  });
});

test("supports disabling lyrics with 'none' and persists it cleanly", () => {
  const storage = createMemoryStorage();
  assert.equal(DEFAULT_DOWNLOAD_SETTINGS.lyricsFormat, "none");
  assert.equal(saveDownloadSettings({ lyricsFormat: "none", outputFormat: "opus" }, storage), true);
  assert.deepEqual(loadDownloadSettings(storage), {
    audioFormat: DEFAULT_DOWNLOAD_SETTINGS.audioFormat,
    lyricsFormat: "none",
    outputFormat: "opus",
  });
});
