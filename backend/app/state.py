import os
import threading
import time
from collections import deque

from app.config import (
    PENDING_TTL_SECONDS,
    job_idle_timeout_seconds,
    job_max_runtime_seconds,
    job_timeout_grace_seconds,
    load_queue_limit,
    retention_seconds,
)
from app.searches import load_initial_concurrent_limit


PROGRESS_DETAIL_KEYS = ('songs_done', 'songs_total', 'songs_running', 'eta_seconds')

TIMEOUT_IDLE = 'idle_timeout'
TIMEOUT_MAX_RUNTIME = 'max_runtime'

_INITIAL_PENDING_TTL = PENDING_TTL_SECONDS


def timeout_message(reason, partial=False, is_retry=False):
    """Human-readable English server message distinguishing idle vs max-runtime timeouts."""
    if is_retry:
        if reason == TIMEOUT_MAX_RUNTIME:
            if partial:
                return "Retry reached the maximum runtime limit. The songs recovered so far were added to the archive."
            return "Retry reached the maximum runtime limit."
        if partial:
            return "Retry timed out due to inactivity. The songs recovered so far were added to the archive."
        return "Retry timed out due to inactivity."

    if reason == TIMEOUT_MAX_RUNTIME:
        if partial:
            return "Download reached the maximum runtime limit. The songs downloaded so far are ready as a partial archive."
        return "Download reached the maximum runtime limit."
    if partial:
        return "Download timed out due to inactivity. The songs downloaded so far are ready as a partial archive."
    return "Download timed out due to inactivity."


def _effective_idle_timeout():
    raw = os.environ.get('JOB_IDLE_TIMEOUT_SECONDS')
    if raw is not None and str(raw).strip() != '':
        return job_idle_timeout_seconds()
    # Respect tests that monkeypatch app.state.PENDING_TTL_SECONDS directly.
    if PENDING_TTL_SECONDS != _INITIAL_PENDING_TTL:
        return max(0.1, float(PENDING_TTL_SECONDS))
    return job_idle_timeout_seconds()


def _eta_moved(previous, current):
    """True when an ETA changed enough to tell the client again."""
    if (previous is None) != (current is None):
        return True
    if previous is None:
        return False
    return abs(current - previous) >= max(10, previous * 0.1)


class DownloadState:
    def __init__(self, concurrent_limit, queue_limit):
        self._lock = threading.Lock()
        self._pending = {}
        self._last_progress = {}
        self._workers = {}
        self._queue = deque()
        self._failed = {}
        self._completed = {}
        self._failed_tracks = {}
        self._titles = {}
        # Cancelled job ids stay here for a while after the job released its
        # slot, so yt-dlp threads that are still finishing a request stop at
        # their next progress hook instead of downloading to the end.
        self._cancelled = {}
        self._timed_out = {}
        self._timeout_reasons = {}
        self._partial_messages = {}
        self._finalized = set()
        self._progress = {}
        self._progress_emit = {}
        self._retry_jobs = set()
        self._retry_results = {}
        self._retry_summaries = {}
        self._timed_out_retries = set()
        self._concurrent_limit = concurrent_limit
        self._queue_limit = queue_limit

    def get_limit(self):
        with self._lock:
            return self._concurrent_limit

    def get_queue_limit(self):
        with self._lock:
            return self._queue_limit

    def set_limit(self, limit):
        with self._lock:
            self._concurrent_limit = limit
            return self._promote_locked()

    def accept(self, job):
        now = time.time()
        unique_id = job['unique_id']
        with self._lock:
            if len(self._pending) < self._concurrent_limit:
                self._pending[unique_id] = now
                self._last_progress[unique_id] = now
                self._timed_out.pop(unique_id, None)
                self._timeout_reasons.pop(unique_id, None)
                self._partial_messages.pop(unique_id, None)
                self._finalized.discard(unique_id)
                return 'started', None
            if len(self._queue) >= self._queue_limit:
                return 'full', None
            self._queue.append(job)
            return 'queued', len(self._queue)

    def accept_retry(self, job, initial_results=None):
        """Accept a retry-failed job atomically, enforcing one retry per job and the global queue."""
        unique_id = job['unique_id']
        now = time.time()
        with self._lock:
            if unique_id in self._pending:
                if unique_id in self._retry_jobs:
                    return 'already_running', None
                return 'active', None
            for index, existing in enumerate(self._queue):
                if existing['unique_id'] == unique_id:
                    if unique_id in self._retry_jobs:
                        return 'already_queued', index + 1
                    return 'active', index + 1
            if len(self._pending) < self._concurrent_limit:
                self._pending[unique_id] = now
                self._last_progress[unique_id] = now
                self._retry_jobs.add(unique_id)
                self._cancelled.pop(unique_id, None)
                self._timed_out.pop(unique_id, None)
                self._timeout_reasons.pop(unique_id, None)
                self._partial_messages.pop(unique_id, None)
                self._finalized.discard(unique_id)
                self._retry_summaries.pop(unique_id, None)
                if initial_results is not None:
                    self._retry_results[unique_id] = [dict(item) for item in initial_results]
                    self._progress[unique_id] = {
                        'percent': 0.0,
                        'message': 'Retrying',
                        'songs_done': 0,
                        'songs_total': len(initial_results),
                    }
                return 'started', None
            if len(self._queue) >= self._queue_limit:
                return 'full', None
            self._queue.append(job)
            self._retry_jobs.add(unique_id)
            self._cancelled.pop(unique_id, None)
            self._timed_out.pop(unique_id, None)
            self._finalized.discard(unique_id)
            self._retry_summaries.pop(unique_id, None)
            if initial_results is not None:
                self._retry_results[unique_id] = [dict(item) for item in initial_results]
            return 'queued', len(self._queue)

    def register_worker(self, unique_id, thread=None):
        worker = threading.current_thread() if thread is None else thread
        with self._lock:
            self._workers[unique_id] = worker

    def unregister_worker(self, unique_id):
        with self._lock:
            self._workers.pop(unique_id, None)

    def touch_progress(self, unique_id):
        """Record meaningful progress on a running job, resetting its idle timer."""
        now = time.time()
        with self._lock:
            if unique_id in self._pending:
                self._last_progress[unique_id] = now

    def is_pending(self, unique_id):
        with self._lock:
            return unique_id in self._pending

    def is_timed_out(self, unique_id):
        with self._lock:
            return unique_id in self._timed_out or unique_id in self._timeout_reasons

    def timeout_reason(self, unique_id):
        with self._lock:
            info = self._timed_out.get(unique_id)
            if info is not None:
                return info['reason']
            return self._timeout_reasons.get(unique_id)

    def partial_message(self, unique_id):
        with self._lock:
            return self._partial_messages.get(unique_id)

    def try_claim_finish(self, unique_id, allow_timed_out=False):
        """Atomically claim terminal completion/failure ownership for ``unique_id``.

        Prevents races between a timeout sweeper and a worker that is finishing
        at the same instant, and blocks a timed-out worker from emitting a late
        normal ``download_complete`` (only the partial-ZIP rescue path passes
        ``allow_timed_out=True``).
        """
        with self._lock:
            if unique_id in self._finalized:
                return False
            is_timeout = unique_id in self._timed_out or unique_id in self._timeout_reasons
            if is_timeout and not allow_timed_out:
                return False
            if unique_id in self._cancelled and not is_timeout:
                return False
            self._finalized.add(unique_id)
            return True

    def is_retry(self, unique_id):
        with self._lock:
            return unique_id in self._retry_jobs

    def set_retry_results(self, unique_id, results):
        with self._lock:
            self._retry_results[unique_id] = [dict(item) for item in results]

    def retry_results(self, unique_id):
        with self._lock:
            items = self._retry_results.get(unique_id)
            return [dict(item) for item in items] if items else None

    def finish_retry(self, unique_id, failed_tracks=None, summary=None, partial_message=None, timeout_reason=None):
        with self._lock:
            self._failed.pop(unique_id, None)
            self._completed[unique_id] = time.time() + retention_seconds()
            self._set_failed_tracks_locked(unique_id, failed_tracks)
            if summary is not None:
                self._retry_summaries[unique_id] = dict(summary)
            if partial_message:
                self._partial_messages[unique_id] = partial_message
            else:
                self._partial_messages.pop(unique_id, None)
            if timeout_reason:
                self._timeout_reasons[unique_id] = timeout_reason
            else:
                self._timeout_reasons.pop(unique_id, None)
            self._retry_results.pop(unique_id, None)
            self._retry_jobs.discard(unique_id)
            self._timed_out.pop(unique_id, None)
            self._cancelled.pop(unique_id, None)

    def retry_summary(self, unique_id):
        with self._lock:
            summary = self._retry_summaries.get(unique_id)
            return dict(summary) if summary else None

    def pop_timed_out_retry(self, unique_id):
        with self._lock:
            if unique_id in self._timed_out_retries:
                self._timed_out_retries.discard(unique_id)
                return True
            return False

    def clear_cancelled(self, unique_id):
        with self._lock:
            self._cancelled.pop(unique_id, None)

    def release(self, unique_id):
        with self._lock:
            self._pending.pop(unique_id, None)
            self._last_progress.pop(unique_id, None)
            self._workers.pop(unique_id, None)
            self._progress.pop(unique_id, None)
            self._progress_emit.pop(unique_id, None)
            self._timed_out.pop(unique_id, None)
            self._retry_jobs.discard(unique_id)
            self._retry_results.pop(unique_id, None)
            return self._promote_locked()

    def cancel_queued(self, unique_id):
        with self._lock:
            for index, job in enumerate(self._queue):
                if job['unique_id'] == unique_id:
                    del self._queue[index]
                    self._retry_jobs.discard(unique_id)
                    self._retry_results.pop(unique_id, None)
                    return True
            return False

    def request_cancel(self, unique_id):
        """Cancel a job. Returns 'queued', 'running' or None if it is unknown.

        A queued job is simply removed. A running job is flagged; the worker
        stops at its next check and releases its slot as usual.
        """
        outcome, _was_retry = self.request_cancel_with_kind(unique_id)
        return outcome

    def request_cancel_with_kind(self, unique_id):
        """Cancel a job and report ``(outcome, was_retry)`` atomically."""
        with self._lock:
            was_retry = unique_id in self._retry_jobs
            for index, job in enumerate(self._queue):
                if job['unique_id'] == unique_id:
                    del self._queue[index]
                    self._retry_jobs.discard(unique_id)
                    self._retry_results.pop(unique_id, None)
                    return 'queued', was_retry
            if unique_id in self._pending:
                self._cancelled[unique_id] = time.time()
                return 'running', was_retry
            return None, False

    def is_cancelled(self, unique_id):
        with self._lock:
            return unique_id in self._cancelled

    def set_title(self, unique_id, title):
        with self._lock:
            if title:
                self._titles[unique_id] = title
            else:
                self._titles.pop(unique_id, None)

    def title(self, unique_id):
        """Display name of a job (playlist, album or song), or None while unknown."""
        with self._lock:
            return self._titles.get(unique_id)

    def forget(self, unique_id):
        """Drop every trace of a finished job, e.g. after it was cancelled late."""
        with self._lock:
            self._titles.pop(unique_id, None)
            self._failed.pop(unique_id, None)
            self._completed.pop(unique_id, None)
            self._failed_tracks.pop(unique_id, None)
            self._timed_out.pop(unique_id, None)
            self._timeout_reasons.pop(unique_id, None)
            self._partial_messages.pop(unique_id, None)
            self._finalized.discard(unique_id)
            self._retry_jobs.discard(unique_id)
            self._retry_results.pop(unique_id, None)
            self._retry_summaries.pop(unique_id, None)
            self._timed_out_retries.discard(unique_id)

    def _promote_locked(self):
        promoted = []
        now = time.time()
        while self._queue and len(self._pending) < self._concurrent_limit:
            job = self._queue.popleft()
            unique_id = job['unique_id']
            self._pending[unique_id] = now
            self._last_progress[unique_id] = now
            self._timed_out.pop(unique_id, None)
            self._timeout_reasons.pop(unique_id, None)
            self._partial_messages.pop(unique_id, None)
            self._finalized.discard(unique_id)
            promoted.append(job)
        return promoted

    def update_progress(self, unique_id, percent, message, min_interval=0.4, details=None):
        """Store progress and decide whether it is worth a socket.io event.

        ``details`` holds optional extras (``songs_done``, ``songs_total``,
        ``eta_seconds``). They replace the previous extras, so a call without
        them clears an estimate that no longer applies.
        """
        now = time.monotonic()
        wall_now = time.time()
        with self._lock:
            current = self._progress.get(unique_id, {'percent': 0.0, 'message': ''})
            prev_percent = float(current.get('percent', 0.0))
            prev_message = current.get('message', '')
            prev_counts = (
                current.get('songs_done'),
                current.get('songs_total'),
                current.get('songs_running'),
            )
            if percent is None:
                percent = current['percent']
            percent = max(0.0, min(100.0, float(percent)))
            stored = {'percent': percent, 'message': message}
            for key in PROGRESS_DETAIL_KEYS:
                value = (details or {}).get(key)
                if value is not None:
                    stored[key] = value
            self._progress[unique_id] = stored

            counts = (stored.get('songs_done'), stored.get('songs_total'), stored.get('songs_running'))
            # Touch idle timer only on genuine forward progress or phase transitions.
            if unique_id in self._pending:
                if (
                    message != prev_message
                    or counts[:2] != prev_counts[:2]
                    or percent > prev_percent + 1e-6
                ):
                    self._last_progress[unique_id] = wall_now

            last_time, last_percent, last_message, last_counts, last_eta = self._progress_emit.get(
                unique_id, (0.0, -1.0, None, (None, None, None), None)
            )
            eta = stored.get('eta_seconds')
            message_changed = message != last_message
            percent_moved = abs(percent - last_percent) >= 1
            # Song counts change at most a few times per song, so every change
            # is sent. Throttling them dropped the last songs of a burst, and
            # the counter then jumped from "75/80" straight to the next phase.
            counts_changed = counts != last_counts
            elapsed = now - last_time
            should_emit = (
                message_changed
                or counts_changed
                or percent >= 100
                or ((percent_moved or _eta_moved(last_eta, eta)) and elapsed >= min_interval)
            )
            if should_emit:
                self._progress_emit[unique_id] = (now, percent, message, counts, eta)
            return percent, message, should_emit

    def get_progress(self, unique_id):
        with self._lock:
            stored = self._progress.get(unique_id)
            if stored is None:
                if unique_id in self._retry_jobs:
                    results = self._retry_results.get(unique_id) or []
                    body = {'percent': 0.0, 'message': 'Retrying'}
                    if results:
                        body['songs_done'] = 0
                        body['songs_total'] = len(results)
                    return body
                return {'percent': 0.0, 'message': 'Searching'}
            return dict(stored)

    def mark_failed(self, unique_id, message, failed_tracks=None, timeout_reason=None):
        with self._lock:
            self._failed[unique_id] = (message, time.time() + retention_seconds())
            self._set_failed_tracks_locked(unique_id, failed_tracks)
            if timeout_reason:
                self._timeout_reasons[unique_id] = timeout_reason
            else:
                self._timeout_reasons.pop(unique_id, None)
            self._partial_messages.pop(unique_id, None)

    def mark_completed(self, unique_id, failed_tracks=None, partial_message=None, timeout_reason=None):
        with self._lock:
            self._failed.pop(unique_id, None)
            self._completed[unique_id] = time.time() + retention_seconds()
            self._set_failed_tracks_locked(unique_id, failed_tracks)
            if partial_message:
                self._partial_messages[unique_id] = partial_message
            else:
                self._partial_messages.pop(unique_id, None)
            if timeout_reason:
                self._timeout_reasons[unique_id] = timeout_reason
            else:
                self._timeout_reasons.pop(unique_id, None)

    def _set_failed_tracks_locked(self, unique_id, failed_tracks):
        if failed_tracks:
            self._failed_tracks[unique_id] = list(failed_tracks)
        else:
            self._failed_tracks.pop(unique_id, None)

    def failed_tracks(self, unique_id):
        """Songs of a finished job that could not be downloaded, or None."""
        with self._lock:
            tracks = self._failed_tracks.get(unique_id)
            return list(tracks) if tracks else None

    def pending_ids(self):
        with self._lock:
            return list(self._pending)

    def queued_ids(self):
        with self._lock:
            return [job['unique_id'] for job in self._queue]

    def queue_snapshot(self):
        with self._lock:
            return [
                {'unique_id': job['unique_id'], 'position': index + 1}
                for index, job in enumerate(self._queue)
            ]

    def lookup(self, unique_id):
        with self._lock:
            if unique_id in self._pending:
                if unique_id in self._retry_jobs:
                    return 'retrying', None
                return 'pending', None
            for index, job in enumerate(self._queue):
                if job['unique_id'] == unique_id:
                    return 'queued', index + 1
            failed = self._failed.get(unique_id)
            if failed is not None:
                return 'failed', failed[0]
            if unique_id in self._completed:
                return 'completed', None
        return 'unknown', None

    def _finalize_expired_locked(self, unique_id, reason, was_retry, now):
        self._pending.pop(unique_id, None)
        self._last_progress.pop(unique_id, None)
        self._workers.pop(unique_id, None)
        self._progress.pop(unique_id, None)
        self._progress_emit.pop(unique_id, None)
        self._timed_out.pop(unique_id, None)
        self._retry_jobs.discard(unique_id)
        self._retry_results.pop(unique_id, None)
        self._timeout_reasons[unique_id] = reason
        if was_retry:
            msg = timeout_message(reason, partial=False, is_retry=True)
            self._completed[unique_id] = now + retention_seconds()
            self._retry_summaries[unique_id] = {
                'error': msg,
                'timeout_reason': reason,
                'finished_at': now,
            }
            self._timed_out_retries.add(unique_id)
            return
        if unique_id in self._completed:
            return
        msg = timeout_message(reason, partial=False, is_retry=False)
        self._failed[unique_id] = (msg, now + retention_seconds())

    def _expire_pending_locked(self, now):
        idle_limit = _effective_idle_timeout()
        max_runtime = job_max_runtime_seconds()
        grace_seconds = job_timeout_grace_seconds()
        timed_out = []

        for unique_id, started in list(self._pending.items()):
            # Already flagged as timed out and waiting for its worker thread to wind down.
            if unique_id in self._timed_out:
                info = self._timed_out[unique_id]
                worker = self._workers.get(unique_id)
                worker_alive = worker is not None and worker.is_alive()
                if worker_alive and now < info['grace_until']:
                    continue
                self._finalize_expired_locked(unique_id, info['reason'], info['was_retry'], now)
                if unique_id not in self._finalized:
                    timed_out.append(unique_id)
                continue

            elapsed_total = now - started
            last_prog = self._last_progress.get(unique_id, started)
            elapsed_idle = now - last_prog

            if elapsed_total >= max_runtime:
                reason = TIMEOUT_MAX_RUNTIME
            elif elapsed_idle >= idle_limit:
                reason = TIMEOUT_IDLE
            else:
                continue

            was_retry = unique_id in self._retry_jobs
            # Worker already finished right before release() — do not overwrite its result.
            if unique_id in self._finalized or (not was_retry and unique_id in self._completed):
                continue

            # Always flag the job as cancelled so check_cancelled, callbacks, and sleeps abort.
            self._cancelled[unique_id] = now
            self._timeout_reasons[unique_id] = reason

            worker = self._workers.get(unique_id)
            worker_alive = worker is not None and worker.is_alive()
            if worker_alive and grace_seconds > 0:
                self._timed_out[unique_id] = {
                    'reason': reason,
                    'at': now,
                    'was_retry': was_retry,
                    'grace_until': now + grace_seconds,
                }
                timed_out.append(unique_id)
                continue

            self._finalize_expired_locked(unique_id, reason, was_retry, now)
            timed_out.append(unique_id)

        return timed_out

    def expire_stale(self):
        now = time.time()
        cancel_ttl = max(_effective_idle_timeout(), 3600.0)
        with self._lock:
            self._failed = {
                key: value for key, value in self._failed.items() if value[1] > now
            }
            self._completed = {
                key: expires_at for key, expires_at in self._completed.items() if expires_at > now
            }
            timed_out = self._expire_pending_locked(now)
            self._cancelled = {
                key: when for key, when in self._cancelled.items()
                if key in self._pending or now - when < cancel_ttl
            }
            self._failed_tracks = {
                key: tracks for key, tracks in self._failed_tracks.items()
                if key in self._failed or key in self._completed
            }
            self._retry_summaries = {
                key: summary for key, summary in self._retry_summaries.items()
                if key in self._completed
            }
            queued = {job['unique_id'] for job in self._queue}
            active_or_kept = set(self._pending) | queued | set(self._failed) | set(self._completed)
            self._titles = {
                key: title for key, title in self._titles.items()
                if key in active_or_kept
            }
            self._timeout_reasons = {
                key: reason for key, reason in self._timeout_reasons.items()
                if key in active_or_kept
            }
            self._partial_messages = {
                key: msg for key, msg in self._partial_messages.items()
                if key in active_or_kept
            }
            self._finalized = {
                key for key in self._finalized if key in active_or_kept
            }
            return timed_out, self._promote_locked()


download_state = DownloadState(load_initial_concurrent_limit(), load_queue_limit())
