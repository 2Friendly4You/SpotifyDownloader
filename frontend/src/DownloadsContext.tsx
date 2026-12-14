import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { io, type Socket } from "socket.io-client";
import { apiFetch } from "./api";
import { useNotification } from "./components/Notification";
import i18n from "./i18n";
import { normalizeQuery, requestName } from "./requestName";
import type {
  DownloadRequest,
  FailedTrack,
  RequestStatus,
  RetrySummary,
  RetryTrackResult,
  SearchPayload,
} from "./components/Types";
import { isRetryActive, retrySummaryKind, withCacheBuster } from "./retryHelpers";
import { createThrottledPersister, isActiveRequest, selectRequestsToPoll } from "./pollingHelpers";
import {
  loadDownloadSettings,
  sanitizeDownloadSettings,
  saveDownloadSettings,
  type DownloadSettings,
} from "./downloadSettings";
import { serverMessage } from "./serverMessages";

const STORAGE_KEY = "userDownloads";
const ACTIVE_POLL_MS = 15_000;
const DISCONNECTED_POLL_MS = 5_000;
const STORAGE_THROTTLE_MS = 1_500;

type StatusResponse = {
  status?: RequestStatus | "not_found";
  url?: string | null;
  message?: string;
  progress?: number;
  progress_message?: string;
  songs_done?: number;
  songs_total?: number;
  songs_running?: number;
  eta_seconds?: number;
  failed_tracks?: FailedTrack[];
  retrying?: boolean;
  retry_results?: RetryTrackResult[];
  retry_summary?: RetrySummary;
  position?: number;
  title?: string;
  partial?: boolean;
  timeout_reason?: string;
};

type SearchResponse = {
  status?: string;
  message?: string;
  unique_id?: string;
  queued?: boolean;
  position?: number | null;
};

type RetryFailedResponse = {
  status?: string;
  code?: string;
  message?: string;
  unique_id?: string;
  queued?: boolean;
  position?: number | null;
  retrying?: boolean;
  already_running?: boolean;
  progress?: number;
  progress_message?: string;
  songs_done?: number;
  songs_total?: number;
  songs_running?: number;
  eta_seconds?: number;
  retry_results?: RetryTrackResult[];
};

type ProgressEvent = {
  unique_id: string;
  progress?: number;
  message?: string;
  songs_done?: number;
  songs_total?: number;
  songs_running?: number;
  eta_seconds?: number;
  retrying?: boolean;
  retry_results?: RetryTrackResult[];
};

type RetryStartedEvent = {
  unique_id: string;
  queued?: boolean;
  position?: number | null;
  songs_total?: number;
  retry_results?: RetryTrackResult[];
};

type QueueUpdateEntry = {
  unique_id: string;
  position: number;
};

// Cancels a queued or running download. A running one is stopped and its
// files are deleted on the server.
function cancelOnServer(uniqueId: string) {
  void apiFetch(`/api/search/${uniqueId}`, { method: "DELETE" });
}

type DownloadsContextValue = {
  requests: DownloadRequest[];
  downloadCount: number;
  retryingRequestIds: string[];
  downloadSettings: DownloadSettings;
  updateDownloadSettings: (patch: Partial<DownloadSettings>) => void;
  submitSearch: (payload: SearchPayload) => Promise<boolean>;
  removeRequest: (uniqueId: string) => void;
  clearRequests: () => void;
  retryRequest: (uniqueId: string) => Promise<boolean>;
  retryFailedTracks: (uniqueId: string) => Promise<boolean>;
  startFileDownload: (request: DownloadRequest) => Promise<void>;
};

const DownloadsContext = createContext<DownloadsContextValue | null>(null);

function loadStoredRequests(): DownloadRequest[] {
  const raw = localStorage.getItem(STORAGE_KEY);
  if (!raw) {
    return [];
  }
  try {
    const parsed = JSON.parse(raw) as DownloadRequest[];
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function persistRequests(requests: DownloadRequest[]) {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(requests));
}

function sortRequests(requests: DownloadRequest[]) {
  return [...requests].sort((a, b) => {
    const timeDiff = new Date(b.timestamp).getTime() - new Date(a.timestamp).getTime();
    return timeDiff !== 0 ? timeDiff : b.unique_id.localeCompare(a.unique_id);
  });
}

function triggerBrowserDownload(url: string) {
  const iframe = document.createElement("iframe");
  iframe.style.display = "none";
  iframe.src = withCacheBuster(url);
  document.body.appendChild(iframe);
  window.setTimeout(() => {
    iframe.remove();
  }, 15_000);
}

export function DownloadsProvider({ children }: { children: ReactNode }) {
  const { notify } = useNotification();
  const [requests, setRequests] = useState<DownloadRequest[]>(() => loadStoredRequests());
  const [downloadCount, setDownloadCount] = useState(0);
  const [downloadSettings, setDownloadSettings] = useState<DownloadSettings>(() => loadDownloadSettings());
  const [socketConnected, setSocketConnected] = useState(false);
  const [retryingRequestIds, setRetryingRequestIds] = useState<string[]>([]);
  const submittingRetryRef = useRef<Set<string>>(new Set());
  const requestsRef = useRef<DownloadRequest[]>(requests);
  const refreshInFlightRef = useRef(false);
  const persisterRef = useRef(createThrottledPersister<DownloadRequest[]>(persistRequests, STORAGE_THROTTLE_MS));

  useEffect(() => {
    requestsRef.current = requests;
  }, [requests]);

  useEffect(() => {
    const persister = persisterRef.current;
    const flush = () => persister.flush();
    window.addEventListener("pagehide", flush);
    window.addEventListener("beforeunload", flush);
    return () => {
      window.removeEventListener("pagehide", flush);
      window.removeEventListener("beforeunload", flush);
      persister.flush();
    };
  }, []);

  const updateDownloadSettings = useCallback((patch: Partial<DownloadSettings>) => {
    setDownloadSettings((current) => {
      const next = sanitizeDownloadSettings({ ...current, ...patch }, current);
      saveDownloadSettings(next);
      return next;
    });
  }, []);

  const updateRequests = useCallback(
    (
      updater: (current: DownloadRequest[]) => DownloadRequest[],
      options?: { throttlePersist?: boolean; skipSort?: boolean }
    ) => {
      setRequests((current) => {
        const updated = updater(current);
        const next = options?.skipSort ? updated : sortRequests(updated);
        if (options?.throttlePersist) {
          persisterRef.current.schedule(next);
        } else {
          persisterRef.current.writeNow(next);
        }
        return next;
      });
    },
    []
  );

  const upsertRequest = useCallback((nextItem: DownloadRequest) => {
    updateRequests((current) => {
      const index = current.findIndex((item) => item.unique_id === nextItem.unique_id);
      if (index === -1) {
        return [nextItem, ...current];
      }
      const copy = [...current];
      copy[index] = { ...copy[index], ...nextItem };
      return copy;
    });
  }, [updateRequests]);

  useEffect(() => {
    const loadCounter = async () => {
      try {
        const result = await apiFetch<{ total: number }>("/api/download_counter");
        setDownloadCount(result.data.total ?? 0);
      } catch {
        setDownloadCount(0);
      }
    };
    loadCounter();
  }, []);

  const refreshStored = useCallback(async (onlyActive: boolean = false) => {
    if (refreshInFlightRef.current) {
      return;
    }
    const baseList = onlyActive ? requestsRef.current : loadStoredRequests();
    const targets = selectRequestsToPoll(baseList, onlyActive);
    if (targets.length === 0) {
      return;
    }

    refreshInFlightRef.current = true;
    try {
      const results = await Promise.all(
        targets.map(async (item): Promise<{ id: string; next: DownloadRequest | null }> => {
          try {
            const result = await apiFetch<StatusResponse>(`/api/status/${item.unique_id}`);
            if (result.data.message === "File was marked completed but is now missing.") {
              return { id: item.unique_id, next: null };
            }
            if (result.status === 404 || result.data.status === "not_found") {
              return { id: item.unique_id, next: item.status === "failed" ? item : null };
            }
            const nextStatus = (result.data.status as RequestStatus) || item.status;
            const retryingNow = nextStatus === "retrying" || (nextStatus === "queued" && Boolean(result.data.retrying));
            return {
              id: item.unique_id,
              next: {
                ...item,
                status: nextStatus,
                url: result.data.url ?? item.url,
                message: nextStatus === "completed" ? (result.data.message ?? "") : (result.data.message || item.message),
                progress: result.data.progress ?? item.progress,
                progressMessage: result.data.progress_message ?? item.progressMessage,
                songsDone: result.data.songs_done,
                songsTotal: result.data.songs_total,
                songsRunning: result.data.songs_running,
                etaSeconds: result.data.eta_seconds,
                etaReceivedAt: Date.now(),
                title: result.data.title ?? item.title,
                // For completed jobs the server reads failed-songs.txt from the ZIP even after a restart.
                failedTracks:
                  nextStatus === "completed"
                    ? result.data.failed_tracks
                    : (result.data.failed_tracks ?? item.failedTracks),
                isRetrying: retryingNow,
                retryResults: retryingNow ? (result.data.retry_results ?? item.retryResults) : undefined,
                retrySummary: nextStatus === "completed" ? (result.data.retry_summary ?? item.retrySummary) : undefined,
                queuePosition: nextStatus === "queued" ? result.data.position ?? item.queuePosition : undefined,
              },
            };
          } catch {
            return { id: item.unique_id, next: item };
          }
        })
      );

      const updates = new Map(results.map((entry) => [entry.id, entry.next]));
      updateRequests((current) => {
        const merged: DownloadRequest[] = [];
        for (const item of current) {
          if (!updates.has(item.unique_id)) {
            merged.push(item);
            continue;
          }
          const updated = updates.get(item.unique_id);
          if (updated) {
            merged.push(updated);
          }
        }
        return merged;
      });
    } finally {
      refreshInFlightRef.current = false;
    }
  }, [updateRequests]);

  const hasActiveRequests = useMemo(
    () => requests.some(isActiveRequest),
    [requests]
  );

  useEffect(() => {
    void refreshStored(false);
  }, [refreshStored]);

  useEffect(() => {
    if (!hasActiveRequests) {
      return undefined;
    }
    const intervalMs = socketConnected ? ACTIVE_POLL_MS : DISCONNECTED_POLL_MS;
    const timer = window.setInterval(() => {
      void refreshStored(true);
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [hasActiveRequests, refreshStored, socketConnected]);

  useEffect(() => {
    const socket: Socket = io({
      reconnection: true,
      reconnectionDelay: 1000,
      reconnectionDelayMax: 5000,
    });

    socket.on("connect", () => {
      setSocketConnected(true);
      void refreshStored(false);
    });

    socket.on("disconnect", () => {
      setSocketConnected(false);
    });

    socket.on("connect_error", () => {
      setSocketConnected(false);
    });

    socket.on("retry_started", (data: RetryStartedEvent) => {
      const queued = Boolean(data.queued);
      updateRequests((current) =>
        current.map((item) =>
          item.unique_id === data.unique_id
            ? {
                ...item,
                status: queued ? "queued" : "retrying",
                isRetrying: true,
                queuePosition: queued ? data.position ?? undefined : undefined,
                progress: queued ? undefined : 0,
                progressMessage: queued ? undefined : "Retrying",
                songsDone: 0,
                songsTotal: data.songs_total ?? item.failedTracks?.length,
                songsRunning: undefined,
                etaSeconds: undefined,
                retryResults: data.retry_results ?? item.retryResults,
                retrySummary: undefined,
              }
            : item
        )
      );
    });

    socket.on("download_progress", (data: ProgressEvent) => {
      updateRequests(
        (current) =>
          current.map((item) => {
            if (item.unique_id !== data.unique_id) {
              return item;
            }
            const retryingNow = Boolean(data.retrying) || item.status === "retrying" || Boolean(item.isRetrying);
            if (!retryingNow && item.status !== "pending" && item.status !== "queued") {
              return item;
            }
            return {
              ...item,
              status: retryingNow ? "retrying" : "pending",
              isRetrying: retryingNow,
              queuePosition: undefined,
              progress: data.progress ?? item.progress,
              progressMessage: data.message || item.progressMessage,
              // The server sends these with every update that has them, so a
              // missing field means the value no longer applies.
              songsDone: data.songs_done,
              songsTotal: data.songs_total,
              songsRunning: data.songs_running,
              etaSeconds: data.eta_seconds,
              etaReceivedAt: Date.now(),
              retryResults: data.retry_results ?? (retryingNow ? item.retryResults : undefined),
            };
          }),
        { throttlePersist: true, skipSort: true }
      );
    });

    socket.on("download_title", (data: { unique_id: string; title: string }) => {
      updateRequests((current) =>
        current.map((item) => (item.unique_id === data.unique_id ? { ...item, title: data.title } : item))
      );
    });

    socket.on("download_started", (data: { unique_id: string; retrying?: boolean }) => {
      updateRequests((current) =>
        current.map((item) => {
          if (item.unique_id !== data.unique_id) {
            return item;
          }
          const retryingNow = Boolean(data.retrying) || Boolean(item.isRetrying);
          return {
            ...item,
            status: retryingNow ? "retrying" : "pending",
            isRetrying: retryingNow,
            queuePosition: undefined,
            progress: item.progress ?? 0,
            progressMessage: retryingNow ? "Retrying" : (item.progressMessage || "Searching"),
          };
        })
      );
    });

    socket.on("queue_update", (data: { queue?: QueueUpdateEntry[] }) => {
      const positions = new Map((data.queue ?? []).map((entry) => [entry.unique_id, entry.position]));
      updateRequests((current) =>
        current.map((item) => {
          if (item.status !== "queued") {
            return item;
          }
          const position = positions.get(item.unique_id);
          return position === undefined ? item : { ...item, queuePosition: position };
        })
      );
    });

    socket.on("download_cancelled", (data: { unique_id: string; by_admin?: boolean }) => {
      if (!data.by_admin) {
        updateRequests((current) => current.filter((item) => item.unique_id !== data.unique_id));
        return;
      }
      // Cancelled by the operator: keep the card with a reason, so it does
      // not just vanish, and the user can start it again.
      updateRequests((current) =>
        current.map((item) =>
          item.unique_id === data.unique_id
            ? {
                ...item,
                status: "failed",
                message: i18n.t("RequestComponent.cancelledByAdmin"),
                progress: undefined,
                progressMessage: undefined,
                etaSeconds: undefined,
              }
            : item
        )
      );
    });

    socket.on(
      "download_complete",
      (data: {
        unique_id: string;
        url: string;
        message?: string;
        partial?: boolean;
        timeout_reason?: string;
        failed_tracks?: FailedTrack[];
        title?: string;
        retry_summary?: RetrySummary;
      }) => {
        submittingRetryRef.current.delete(data.unique_id);
        setRetryingRequestIds((ids) => ids.filter((id) => id !== data.unique_id));
        updateRequests((current) =>
          current.map((item) =>
            item.unique_id === data.unique_id
              ? {
                  ...item,
                  status: "completed",
                  url: data.url,
                  message: data.message ?? "",
                  isRetrying: false,
                  queuePosition: undefined,
                  progress: undefined,
                  progressMessage: undefined,
                  songsDone: undefined,
                  songsTotal: undefined,
                  songsRunning: undefined,
                  etaSeconds: undefined,
                  failedTracks: data.failed_tracks,
                  retryResults: undefined,
                  retrySummary: data.retry_summary,
                  title: data.title ?? item.title,
                }
              : item
          )
        );
        const kind = retrySummaryKind(data.retry_summary);
        if (kind === "error" && data.retry_summary?.error) {
          notify(
            "error",
            i18n.t("Toasts.retryFailedErrorTitle"),
            serverMessage(data.retry_summary.error, i18n.language)
          );
        } else if (kind === "all_succeeded") {
          notify(
            "success",
            i18n.t("Toasts.retryCompleteTitle"),
            i18n.t("Toasts.retryAllSucceededMessage", { count: data.retry_summary?.succeeded ?? 0 })
          );
        } else if (kind === "partial") {
          notify(
            "success",
            i18n.t("Toasts.retryCompleteTitle"),
            i18n.t("Toasts.retryPartialMessage", {
              succeeded: data.retry_summary?.succeeded ?? 0,
              attempted: data.retry_summary?.attempted ?? 0,
              failed: data.retry_summary?.failed ?? 0,
            })
          );
        } else if (kind === "none_succeeded") {
          notify(
            "info",
            i18n.t("Toasts.retryCompleteTitle"),
            i18n.t("Toasts.retryNoneSucceededMessage", {
              failed: data.retry_summary?.failed ?? data.retry_summary?.attempted ?? 0,
            })
          );
        }
      }
    );

    socket.on(
      "download_failed",
      (data: {
        unique_id: string;
        message?: string;
        search_query?: string;
        zip_url?: string | null;
        failed_tracks?: FailedTrack[];
        title?: string;
      }) => {
        updateRequests((current) =>
          current.map((item) =>
            item.unique_id === data.unique_id
              ? {
                  ...item,
                  status: "failed",
                  message: data.message || item.message,
                  url: data.zip_url ?? item.url,
                  failedTracks: data.failed_tracks,
                  title: data.title ?? item.title,
                }
              : item
          )
        );
        notify(
          "error",
          i18n.t("Toasts.downloadFailedTitle"),
          `${data.title || data.search_query || ""}: ${serverMessage(data.message || "", i18n.language)}`
        );
      }
    );

    return () => {
      socket.disconnect();
    };
  }, [notify, refreshStored, updateRequests]);

  const submitSearch = useCallback(async (payload: SearchPayload) => {
    try {
      const result = await apiFetch<SearchResponse>("/api/search", {
        method: "POST",
        body: JSON.stringify(payload),
      });

      if (result.ok && result.data.status === "success" && result.data.unique_id) {
        const queued = Boolean(result.data.queued);
        // A restart of something already in the list keeps its known name
        // until the server sends its own.
        const key = normalizeQuery(payload.search_query);
        const knownTitle = requests.find((item) => item.title && normalizeQuery(item.searchQuery) === key)?.title;
        upsertRequest({
          unique_id: result.data.unique_id,
          searchQuery: payload.search_query,
          title: knownTitle,
          url: null,
          status: queued ? "queued" : "pending",
          message: "",
          progress: queued ? undefined : 0,
          progressMessage: queued ? undefined : "Searching",
          queuePosition: queued ? result.data.position ?? undefined : undefined,
          timestamp: new Date().toISOString(),
          audio_format: payload.audio_format,
          lyrics_format: payload.lyrics_format,
          output_format: payload.output_format,
        });
        setDownloadCount((count) => count + 1);
        notify(
          "success",
          i18n.t(queued ? "Toasts.queuedTitle" : "Toasts.sentTitle"),
          i18n.t(queued ? "Toasts.queuedMessage" : "Toasts.sentMessage", { query: payload.search_query })
        );
        return true;
      }

      notify("error", i18n.t("Toasts.searchErrorTitle"), serverMessage(result.data.message || "", i18n.language) || i18n.t("Toasts.searchErrorMessage"));
      return false;
    } catch {
      notify("error", i18n.t("Toasts.errorTitle"), i18n.t("Toasts.networkMessage"));
      return false;
    }
  }, [notify, requests, upsertRequest]);

  const removeRequest = useCallback((uniqueId: string) => {
    updateRequests((current) => {
      const existing = current.find((item) => item.unique_id === uniqueId);
      if (existing && isRetryActive(existing)) {
        // Cancel only the retry run; the completed ZIP stays available on the card.
        cancelOnServer(uniqueId);
        return current;
      }
      if (existing?.status === "queued" || existing?.status === "pending") {
        cancelOnServer(uniqueId);
      }
      return current.filter((item) => item.unique_id !== uniqueId);
    });
  }, [updateRequests]);

  const clearRequests = useCallback(() => {
    persisterRef.current.cancel();
    setRequests((current) => {
      for (const item of current) {
        if (item.status === "queued" || item.status === "pending" || item.status === "retrying") {
          cancelOnServer(item.unique_id);
        }
      }
      return [];
    });
    localStorage.removeItem(STORAGE_KEY);
  }, []);

  const retryRequest = useCallback(async (uniqueId: string) => {
    const existing = requests.find((item) => item.unique_id === uniqueId);
    if (!existing) {
      return false;
    }
    removeRequest(uniqueId);
    return submitSearch({
      search_query: existing.searchQuery,
      audio_format: existing.audio_format,
      lyrics_format: existing.lyrics_format,
      output_format: existing.output_format,
    });
  }, [removeRequest, requests, submitSearch]);

  const retryFailedTracks = useCallback(async (uniqueId: string) => {
    const existing = requests.find((item) => item.unique_id === uniqueId);
    if (!existing || isRetryActive(existing) || submittingRetryRef.current.has(uniqueId)) {
      return false;
    }

    submittingRetryRef.current.add(uniqueId);
    setRetryingRequestIds((ids) => (ids.includes(uniqueId) ? ids : [...ids, uniqueId]));
    try {
      const result = await apiFetch<RetryFailedResponse>(`/api/jobs/${uniqueId}/retry-failed`, {
        method: "POST",
        body: JSON.stringify({
          audio_format: existing.audio_format,
          lyrics_format: existing.lyrics_format,
          output_format: existing.output_format,
        }),
      });

      if (result.ok) {
        const queued = Boolean(result.data.queued);
        updateRequests((current) =>
          current.map((item) =>
            item.unique_id === uniqueId
              ? {
                  ...item,
                  status: queued ? "queued" : "retrying",
                  isRetrying: true,
                  queuePosition: queued ? result.data.position ?? undefined : undefined,
                  progress: queued ? undefined : (result.data.progress ?? 0),
                  progressMessage: queued ? undefined : (result.data.progress_message || "Retrying"),
                  songsDone: result.data.songs_done ?? 0,
                  songsTotal: result.data.songs_total ?? item.failedTracks?.length,
                  songsRunning: result.data.songs_running,
                  etaSeconds: result.data.eta_seconds,
                  etaReceivedAt: Date.now(),
                  retryResults: result.data.retry_results ?? item.retryResults,
                  retrySummary: undefined,
                }
              : item
          )
        );
        if (!result.data.already_running) {
          notify(
            "success",
            i18n.t(queued ? "Toasts.retryQueuedTitle" : "Toasts.retryStartedTitle"),
            i18n.t(queued ? "Toasts.retryQueuedMessage" : "Toasts.retryStartedMessage", {
              query: requestName(existing),
            })
          );
        }
        return true;
      }

      const translated = serverMessage(result.data.message || "", i18n.language);
      if (result.status === 404 || result.status === 410) {
        notify("error", i18n.t("Toasts.retryFailedErrorTitle"), translated || i18n.t("Toasts.fileGoneMessage"));
        updateRequests((current) => current.filter((item) => item.unique_id !== uniqueId));
        return false;
      }

      if (result.status === 409 && result.data.code === "no_failed_tracks") {
        notify("info", i18n.t("Toasts.retryCompleteTitle"), translated);
        updateRequests((current) =>
          current.map((item) => (item.unique_id === uniqueId ? { ...item, failedTracks: undefined } : item))
        );
        return false;
      }

      notify(
        "error",
        i18n.t("Toasts.retryFailedErrorTitle"),
        translated || i18n.t("Toasts.retryFailedErrorMessage")
      );
      return false;
    } catch {
      notify("error", i18n.t("Toasts.errorTitle"), i18n.t("Toasts.networkMessage"));
      return false;
    } finally {
      submittingRetryRef.current.delete(uniqueId);
      setRetryingRequestIds((ids) => ids.filter((id) => id !== uniqueId));
    }
  }, [notify, requests, updateRequests]);

  const startFileDownload = useCallback(async (request: DownloadRequest) => {
    try {
      const result = await apiFetch<StatusResponse>(`/api/status/${request.unique_id}`);
      if (result.data.status === "completed" && (result.data.url || request.url)) {
        triggerBrowserDownload(result.data.url || request.url || "");
        notify("success", i18n.t("Toasts.downloadStartedTitle"), i18n.t("Toasts.downloadStartedMessage", { query: requestName(request) }));
        return;
      }
      if (result.data.status === "failed" && (result.data.url || request.url)) {
        triggerBrowserDownload(result.data.url || request.url || "");
        notify("info", i18n.t("Toasts.errorLogTitle"), i18n.t("Toasts.errorLogMessage", { query: requestName(request) }));
        return;
      }
      notify("error", i18n.t("Toasts.errorTitle"), i18n.t("Toasts.fileGoneMessage"));
      removeRequest(request.unique_id);
    } catch {
      notify("error", i18n.t("Toasts.errorTitle"), i18n.t("Toasts.fileGoneMessage"));
      removeRequest(request.unique_id);
    }
  }, [notify, removeRequest]);

  const value = useMemo(
    () => ({
      requests,
      downloadCount,
      retryingRequestIds,
      downloadSettings,
      updateDownloadSettings,
      submitSearch,
      removeRequest,
      clearRequests,
      retryRequest,
      retryFailedTracks,
      startFileDownload,
    }),
    [
      clearRequests,
      downloadCount,
      downloadSettings,
      removeRequest,
      requests,
      retryFailedTracks,
      retryRequest,
      retryingRequestIds,
      startFileDownload,
      submitSearch,
      updateDownloadSettings,
    ]
  );

  return <DownloadsContext.Provider value={value}>{children}</DownloadsContext.Provider>;
}

export function useDownloads() {
  const context = useContext(DownloadsContext);
  if (!context) {
    throw new Error("useDownloads must be used within DownloadsProvider");
  }
  return context;
}
