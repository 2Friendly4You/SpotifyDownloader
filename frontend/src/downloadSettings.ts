export const DOWNLOAD_SETTINGS_STORAGE_KEY = "sd.downloadSettings.v1";

export const AUDIO_PROVIDERS = [
  { value: "youtube-music", label: "YouTube Music" },
  { value: "youtube", label: "YouTube" },
  { value: "soundcloud", label: "SoundCloud" },
  { value: "piped", label: "Piped" },
] as const;

export const LYRICS_PROVIDERS = [
  { value: "none", label: "None" },
  { value: "musixmatch", label: "musixmatch" },
  { value: "genius", label: "genius" },
  { value: "azlyrics", label: "azlyrics" },
  { value: "synced", label: "synced" },
] as const;

export const OUTPUT_FORMATS = ["mp3", "m4a", "wav", "flac", "ogg", "opus"] as const;

export type AudioProvider = (typeof AUDIO_PROVIDERS)[number]["value"];
export type LyricsProvider = (typeof LYRICS_PROVIDERS)[number]["value"];
export type OutputFormat = (typeof OUTPUT_FORMATS)[number];

export type DownloadSettings = {
  audioFormat: AudioProvider;
  lyricsFormat: LyricsProvider;
  outputFormat: OutputFormat;
};

export type StorageLike = Pick<Storage, "getItem" | "setItem">;

export const DEFAULT_DOWNLOAD_SETTINGS: DownloadSettings = {
  audioFormat: "youtube-music",
  lyricsFormat: "none",
  outputFormat: "mp3",
};

const VALID_AUDIO_PROVIDERS: ReadonlySet<string> = new Set(AUDIO_PROVIDERS.map((provider) => provider.value));
const VALID_LYRICS_PROVIDERS: ReadonlySet<string> = new Set(LYRICS_PROVIDERS.map((provider) => provider.value));
const VALID_OUTPUT_FORMATS: ReadonlySet<string> = new Set(OUTPUT_FORMATS);

export function isAudioProvider(value: unknown): value is AudioProvider {
  return typeof value === "string" && VALID_AUDIO_PROVIDERS.has(value);
}

export function isLyricsProvider(value: unknown): value is LyricsProvider {
  return typeof value === "string" && VALID_LYRICS_PROVIDERS.has(value);
}

export function isOutputFormat(value: unknown): value is OutputFormat {
  return typeof value === "string" && VALID_OUTPUT_FORMATS.has(value);
}

function resolveDefaults(defaults?: Partial<Record<keyof DownloadSettings, unknown>>): DownloadSettings {
  if (!defaults) {
    return { ...DEFAULT_DOWNLOAD_SETTINGS };
  }
  return {
    audioFormat: isAudioProvider(defaults.audioFormat) ? defaults.audioFormat : DEFAULT_DOWNLOAD_SETTINGS.audioFormat,
    lyricsFormat: isLyricsProvider(defaults.lyricsFormat) ? defaults.lyricsFormat : DEFAULT_DOWNLOAD_SETTINGS.lyricsFormat,
    outputFormat: isOutputFormat(defaults.outputFormat) ? defaults.outputFormat : DEFAULT_DOWNLOAD_SETTINGS.outputFormat,
  };
}

export function sanitizeDownloadSettings(
  raw: unknown,
  defaults?: Partial<Record<keyof DownloadSettings, unknown>>
): DownloadSettings {
  const base = resolveDefaults(defaults);
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    return base;
  }
  const record = raw as Record<string, unknown>;
  return {
    audioFormat: isAudioProvider(record.audioFormat) ? record.audioFormat : base.audioFormat,
    lyricsFormat: isLyricsProvider(record.lyricsFormat) ? record.lyricsFormat : base.lyricsFormat,
    outputFormat: isOutputFormat(record.outputFormat) ? record.outputFormat : base.outputFormat,
  };
}

function resolveStorage(storage?: StorageLike | null): StorageLike | null {
  if (storage !== undefined) {
    return storage;
  }
  try {
    return typeof globalThis.localStorage !== "undefined" ? globalThis.localStorage : null;
  } catch {
    return null;
  }
}

export function loadDownloadSettings(
  storage?: StorageLike | null,
  defaults?: Partial<Record<keyof DownloadSettings, unknown>>
): DownloadSettings {
  const fallback = resolveDefaults(defaults);
  const target = resolveStorage(storage);
  if (!target) {
    return fallback;
  }
  try {
    const raw = target.getItem(DOWNLOAD_SETTINGS_STORAGE_KEY);
    if (!raw) {
      return fallback;
    }
    const parsed: unknown = JSON.parse(raw);
    return sanitizeDownloadSettings(parsed, fallback);
  } catch {
    return fallback;
  }
}

export function saveDownloadSettings(
  settings: Partial<Record<keyof DownloadSettings, unknown>>,
  storage?: StorageLike | null
): boolean {
  const target = resolveStorage(storage);
  if (!target) {
    return false;
  }
  const sanitized = sanitizeDownloadSettings(settings);
  try {
    target.setItem(DOWNLOAD_SETTINGS_STORAGE_KEY, JSON.stringify(sanitized));
    return true;
  } catch {
    return false;
  }
}
