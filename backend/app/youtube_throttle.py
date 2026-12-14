"""Global YouTube concurrency semaphore with AIMD adaptive throttling.

All download jobs share a single concurrency cap for YouTube extractions and
downloads so raising ``SPOTDL_THREADS`` speeds up single playlists without
increasing peak concurrent YouTube traffic when multiple jobs run at once.

When YouTube responds with ``bot_blocked`` or ``rate_limited``, AIMD
(Additive Increase / Multiplicative Decrease) doubles the inter-request pause
(starting from ``YTDLP_SLEEP_REQUESTS`` up to ``YOUTUBE_THROTTLE_MAX_DELAY``)
and halves the allowed concurrency (down to a minimum of 1). After enough
consecutive successes or block-free time, both values step back toward their
configured base levels.
"""
from contextlib import contextmanager
import logging
import threading
import time
from urllib.parse import urlparse

from app.cancellation import JobCancelled
from app.config import (
    max_concurrent_youtube_downloads,
    youtube_throttle_max_delay,
    youtube_throttle_recovery_seconds,
    youtube_throttle_recovery_successes,
    ytdlp_sleep_requests,
)

logger = logging.getLogger(__name__)

_YOUTUBE_HOSTS = {
    'youtube.com',
    'www.youtube.com',
    'm.youtube.com',
    'music.youtube.com',
    'youtu.be',
    'www.youtu.be',
}


def is_youtube_target(url):
    """True if ``url`` (or a ytsearch query) targets YouTube / YouTube Music."""
    if not url:
        return False
    text = str(url).strip()
    lower = text.lower()
    if lower.startswith('ytsearch'):
        return True
    try:
        host = (urlparse(text).hostname or '').lower()
    except ValueError:
        return False
    return host in _YOUTUBE_HOSTS or host.endswith('.youtube.com') or host.endswith('.googlevideo.com')


class YouTubeThrottle:
    """Thread-safe global YouTube concurrency gate and AIMD throttle controller."""

    def __init__(
        self,
        base_concurrency=None,
        base_delay=None,
        max_delay=None,
        recovery_successes=None,
        recovery_seconds=None,
        clock=time.monotonic,
        wall_clock=time.time,
        sleep_fn=time.sleep,
    ):
        self._cond = threading.Condition(threading.Lock())
        self._clock = clock
        self._wall_clock = wall_clock
        self._sleep = sleep_fn

        self._base_concurrency = max(
            1, int(max_concurrent_youtube_downloads() if base_concurrency is None else base_concurrency)
        )
        self._base_delay = max(
            0.0, float(ytdlp_sleep_requests() if base_delay is None else base_delay)
        )
        resolved_max_delay = youtube_throttle_max_delay() if max_delay is None else float(max_delay)
        self._max_delay = max(self._base_delay, resolved_max_delay)
        self._recovery_successes = max(
            1,
            int(youtube_throttle_recovery_successes() if recovery_successes is None else recovery_successes),
        )
        self._recovery_seconds = max(
            1.0,
            float(youtube_throttle_recovery_seconds() if recovery_seconds is None else recovery_seconds),
        )

        self._current_concurrency = self._base_concurrency
        self._current_delay = self._base_delay
        self._in_flight = 0
        self._consecutive_successes = 0
        self._last_block_mono = None
        self._last_block_at = None
        self._last_step_mono = None
        self._next_start_mono = 0.0
        self._total_blocks = 0
        self._total_recoveries = 0

    def _is_throttled_locked(self):
        return (
            self._current_delay > self._base_delay + 1e-9
            or self._current_concurrency < self._base_concurrency
        )

    def _step_back_locked(self, now, trigger, step_time=None):
        if not self._is_throttled_locked():
            return False
        old_delay = self._current_delay
        old_conc = self._current_concurrency

        next_delay = max(self._base_delay, self._current_delay / 2.0)
        if next_delay - self._base_delay < 0.05:
            next_delay = self._base_delay
        next_conc = min(self._base_concurrency, self._current_concurrency + 1)

        self._current_delay = next_delay
        self._current_concurrency = next_conc
        self._consecutive_successes = 0
        self._last_step_mono = now if step_time is None else step_time
        self._total_recoveries += 1
        self._cond.notify_all()
        logger.info(
            "YouTube throttle relaxed (%s): delay %.1fs -> %.1fs, concurrency %d -> %d",
            trigger,
            old_delay,
            next_delay,
            old_conc,
            next_conc,
        )
        return True

    def _maybe_recover_locked(self, now):
        steps = 0
        while (
            self._is_throttled_locked()
            and self._last_step_mono is not None
            and (now - self._last_step_mono) >= self._recovery_seconds
        ):
            next_step_time = self._last_step_mono + self._recovery_seconds
            self._step_back_locked(
                now,
                f"{int(self._recovery_seconds)}s without block",
                step_time=next_step_time,
            )
            steps += 1
        return steps

    def record_block(self, reason='bot_blocked'):
        """React to a YouTube bot-block or rate-limit with multiplicative decrease."""
        with self._cond:
            now = self._clock()
            old_delay = self._current_delay
            old_conc = self._current_concurrency

            if self._current_delay <= 0.0:
                new_delay = min(1.0, self._max_delay)
            else:
                new_delay = min(self._current_delay * 2.0, self._max_delay)
            new_conc = max(1, self._current_concurrency // 2)

            self._current_delay = new_delay
            self._current_concurrency = new_conc
            self._consecutive_successes = 0
            self._last_block_mono = now
            self._last_block_at = self._wall_clock()
            self._last_step_mono = now
            self._next_start_mono = max(self._next_start_mono, now + new_delay)
            self._total_blocks += 1

            logger.warning(
                "YouTube throttle tightened (%s): delay %.1fs -> %.1fs, concurrency %d -> %d (total blocks: %d)",
                reason,
                old_delay,
                new_delay,
                old_conc,
                new_conc,
                self._total_blocks,
            )
            return self._status_locked(now)

    def record_success(self):
        """Record a successful YouTube download and relax throttling after a streak."""
        with self._cond:
            now = self._clock()
            self._maybe_recover_locked(now)
            if not self._is_throttled_locked():
                return self._status_locked(now)
            self._consecutive_successes += 1
            if self._consecutive_successes >= self._recovery_successes:
                self._step_back_locked(now, f"{self._recovery_successes} consecutive successes")
            return self._status_locked(now)

    @property
    def current_delay(self):
        with self._cond:
            self._maybe_recover_locked(self._clock())
            return self._current_delay

    @property
    def current_concurrency(self):
        with self._cond:
            self._maybe_recover_locked(self._clock())
            return self._current_concurrency

    def _sleep_cancellable(self, seconds, is_cancelled):
        deadline = self._clock() + seconds
        while True:
            if is_cancelled is not None and is_cancelled():
                raise JobCancelled()
            left = deadline - self._clock()
            if left <= 0:
                return
            self._sleep(min(left, 0.25))

    @contextmanager
    def slot(self, is_cancelled=None):
        """Acquire a global YouTube concurrency slot and honor adaptive pacing."""
        wait_seconds = 0.0
        with self._cond:
            while True:
                if is_cancelled is not None and is_cancelled():
                    raise JobCancelled()
                now = self._clock()
                self._maybe_recover_locked(now)
                if self._in_flight < self._current_concurrency:
                    self._in_flight += 1
                    if self._is_throttled_locked():
                        wait_until = self._next_start_mono
                        self._next_start_mono = max(now, wait_until) + self._current_delay
                        wait_seconds = max(0.0, wait_until - now)
                    break
                self._cond.wait(timeout=0.25)

        try:
            if wait_seconds > 0:
                self._sleep_cancellable(wait_seconds, is_cancelled)
            yield self
        finally:
            with self._cond:
                self._in_flight = max(0, self._in_flight - 1)
                self._cond.notify_all()

    def _status_locked(self, now):
        self._maybe_recover_locked(now)
        return {
            'throttled': self._is_throttled_locked(),
            'current_concurrency': self._current_concurrency,
            'base_concurrency': self._base_concurrency,
            'in_flight': self._in_flight,
            'current_delay_seconds': round(self._current_delay, 2),
            'base_delay_seconds': round(self._base_delay, 2),
            'max_delay_seconds': round(self._max_delay, 2),
            'consecutive_successes': self._consecutive_successes,
            'recovery_successes': self._recovery_successes,
            'recovery_seconds': round(self._recovery_seconds, 1),
            'total_blocks': self._total_blocks,
            'total_recoveries': self._total_recoveries,
            'last_block_at': self._last_block_at,
        }

    def status(self):
        with self._cond:
            return self._status_locked(self._clock())

    def reset_from_env(self, env=None):
        """Re-read limits from environment variables and reset runtime throttle state."""
        with self._cond:
            self._base_concurrency = max(1, int(max_concurrent_youtube_downloads(env)))
            self._base_delay = max(0.0, float(ytdlp_sleep_requests(env)))
            self._max_delay = max(self._base_delay, float(youtube_throttle_max_delay(env)))
            self._recovery_successes = max(1, int(youtube_throttle_recovery_successes(env)))
            self._recovery_seconds = max(1.0, float(youtube_throttle_recovery_seconds(env)))
            self._current_concurrency = self._base_concurrency
            self._current_delay = self._base_delay
            self._consecutive_successes = 0
            self._last_block_mono = None
            self._last_block_at = None
            self._last_step_mono = None
            self._next_start_mono = 0.0
            self._total_blocks = 0
            self._total_recoveries = 0
            self._cond.notify_all()


youtube_throttle = YouTubeThrottle()
