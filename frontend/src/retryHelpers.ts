import type { DownloadRequest, RetrySummary } from "./components/Types";

export function canRetryFailedTracks(
  request: Pick<DownloadRequest, "status" | "url" | "failedTracks">
): boolean {
  return request.status === "completed" && Boolean(request.url) && (request.failedTracks?.length ?? 0) > 0;
}

export function isRetryActive(
  request: Pick<DownloadRequest, "status" | "isRetrying">
): boolean {
  return request.status === "retrying" || (request.status === "queued" && Boolean(request.isRetrying));
}

export type RetrySummaryKind = "error" | "all_succeeded" | "partial" | "none_succeeded" | null;

export function retrySummaryKind(summary: RetrySummary | undefined): RetrySummaryKind {
  if (!summary) {
    return null;
  }
  if (summary.error) {
    return "error";
  }
  const attempted = summary.attempted ?? summary.results?.length ?? 0;
  if (attempted <= 0) {
    return null;
  }
  const succeeded = summary.succeeded ?? 0;
  const failed = summary.failed ?? Math.max(0, attempted - succeeded);
  if (failed === 0 && succeeded > 0) {
    return "all_succeeded";
  }
  if (succeeded > 0) {
    return "partial";
  }
  return "none_succeeded";
}

export function withCacheBuster(url: string, version: number = Date.now()): string {
  if (!url) {
    return url;
  }
  const separator = url.includes("?") ? "&" : "?";
  return `${url}${separator}v=${version}`;
}
