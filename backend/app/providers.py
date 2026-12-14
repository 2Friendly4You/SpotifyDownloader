"""Optimized spotDL providers, non-blocking lyrics, and YouTube throttling hooks.

This module replaces spotDL's slow defaults with drop-in subclasses:
- ``FastYouTubeMusic`` parses view counts from ytmusicapi results and never
  falls back to per-candidate ``yt-dlp extract_info`` calls (``get_views``).
- ``FastYouTube`` uses ``extract_flat='in_playlist'`` for ``ytsearch10`` so a
  fallback search takes ~1-2 s (1 request) instead of ~30-60 s (10 full
  extractions).
- ``FastSoundCloud`` bounds extra ``get_track_albums`` HTTP calls (default 0).
- ``AudioProvider.get_download_metadata`` routes YouTube targets through the
  global ``youtube_throttle`` semaphore + AIMD adaptive delay controller.
- ``AppDownloader`` runs optional lyrics lookups in parallel with audio
  search/download with a strict timeout and skips duplicate fetches on retries.
"""
import concurrent.futures
import contextvars
from contextlib import contextmanager
from itertools import islice
import logging
import re
import threading
import time

from spotdl.download import downloader as spotdl_downloader_mod
from spotdl.download.downloader import AUDIO_PROVIDERS, Downloader
from spotdl.providers.audio.base import AudioProvider
from spotdl.providers.audio.soundcloud import SoundCloud
from spotdl.providers.audio.youtube import YouTube
from spotdl.providers.audio.ytmusic import YouTubeMusic, is_view_count
from spotdl.types.result import Result
from spotdl.utils.formatter import parse_duration
from spotdl.utils.matching import get_best_matches
from yt_dlp import YoutubeDL

from app.config import lyrics_timeout_seconds, soundcloud_album_lookup_limit, ytdlp_sleep_requests
from app.retries import classify_error, describe_exception
from app.youtube_throttle import is_youtube_target, youtube_throttle

logger = logging.getLogger(__name__)

_patch_lock = threading.Lock()
_patched = False

# ContextVar cancellation check so both direct calls and asyncio
# run_in_executor worker threads abort promptly when a job is cancelled.
_cancel_var = contextvars.ContextVar('sd_cancel_check', default=None)

# Maps song key -> (Future, started_monotonic) while lyrics load in parallel.
_pending_lyrics_lock = threading.Lock()
_pending_lyrics = {}

_VIEW_MULTIPLIERS = {
    'k': 1_000,
    'tsd': 1_000,
    'm': 1_000_000,
    'mio': 1_000_000,
    'b': 1_000_000_000,
    'mrd': 1_000_000_000,
}

_VIEW_NUMBER_RE = re.compile(
    r'(\d+(?:[.,]\d+)*)\s*(mrd|mio|tsd|b|m|k)?\.?',
    re.IGNORECASE,
)


@contextmanager
def cancellation_scope(is_cancelled):
    """Bind ``is_cancelled`` for YouTube throttle waits in the current context."""
    token = _cancel_var.set(is_cancelled)
    try:
        yield
    finally:
        _cancel_var.reset(token)


def get_current_cancel_check():
    return _cancel_var.get()


def parse_view_count(raw):
    """Parse ytmusicapi/YouTube view strings (DE/EN) into an int, or None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = int(raw)
        return val if val > 0 else None

    text = ' '.join(str(raw).split()).strip()
    if not text:
        return None

    match = _VIEW_NUMBER_RE.search(text)
    if not match:
        return None
    num_str, unit = match.group(1), (match.group(2) or '').lower()

    if unit and unit in _VIEW_MULTIPLIERS:
        # e.g. "3,7 Mrd.", "1.2M", "887 Mio." -> decimal separator
        normalized = num_str.replace(',', '.')
        try:
            value = int(float(normalized) * _VIEW_MULTIPLIERS[unit])
        except ValueError:
            return None
        return value if value > 0 else None

    # Plain integer with thousands separators ("185.711 Wiedergaben" or "1,234,567")
    digits_only = re.sub(r'[.,]', '', num_str)
    try:
        value = int(digits_only)
    except ValueError:
        return None
    return value if value > 0 else None


def select_best_result_no_network(results):
    """Choose the best match from scored ``results`` using only already-known views.

    Never invokes ``get_views()`` (``yt-dlp extract_info``), and fixes spotDL's
    loop-variable bug where ties with zero views returned the last candidate
    instead of the highest-scoring one.
    """
    best_results = get_best_matches(results, 8)
    if len(best_results) == 1:
        return best_results[0][0], best_results[0][1]

    top_result, top_score = best_results[0]
    if top_score > 80 and top_result.isrc_search:
        return top_result, top_score

    known_views = [item[0].views for item in best_results if item[0].views and item[0].views > 0]
    if len(known_views) < 2:
        return top_result, top_score

    highest_views = max(known_views)
    lowest_views = min(known_views)
    if highest_views <= lowest_views:
        return top_result, top_score

    weighted = []
    for result, score in best_results:
        views = result.views if (result.views and result.views > 0) else lowest_views
        views_score = ((views - lowest_views) / (highest_views - lowest_views)) * 15
        weighted.append((result, min(score + views_score, 100.0)))
    return max(weighted, key=lambda item: item[1])


class FastYouTubeMusic(YouTubeMusic):
    """YouTubeMusic provider that parses ytmusicapi view counts and skips yt-dlp get_views."""

    def get_views(self, url):
        return 0

    def get_best_result(self, results):
        return select_best_result_no_network(results)

    def get_results(self, search_term, log_search_failures=True, **kwargs):
        from spotdl.providers.audio.base import ISRC_REGEX

        is_isrc_result = ISRC_REGEX.search(search_term) is not None

        for attempt in range(self.SEARCH_ATTEMPTS):
            search_results = self.client.search(search_term, **kwargs)

            results = []
            for result in search_results:
                if result is None or result.get("videoId") is None:
                    continue

                raw_artists = result.get("artists") or []
                artists = []
                artist_views = None
                for artist in raw_artists:
                    name = artist.get("name")
                    if not name:
                        continue
                    if is_view_count(name):
                        if artist_views is None:
                            artist_views = parse_view_count(name)
                        continue
                    artists.append(name)

                if not artists:
                    continue

                views = parse_view_count(result.get("views")) or artist_views
                results.append(
                    Result(
                        source=self.name,
                        url=(
                            f'https://{"music" if result.get("resultType") == "song" else "www"}'
                            f".youtube.com/watch?v={result['videoId']}"
                        ),
                        verified=result.get("resultType") == "song",
                        name=result["title"],
                        result_id=result["videoId"],
                        author=artists[0],
                        artists=tuple(artists),
                        duration=parse_duration(result.get("duration")),
                        isrc_search=is_isrc_result,
                        search_query=search_term,
                        views=views,
                        explicit=result.get("isExplicit"),
                        album=(
                            result.get("album", {}).get("name")
                            if result.get("album")
                            else None
                        ),
                    )
                )

            if results:
                return results

            if attempt == self.SEARCH_ATTEMPTS - 1:
                if not log_search_failures:
                    return []
                logger.info(
                    "YouTube Music returned no usable results for %s after %s attempts",
                    search_term,
                    self.SEARCH_ATTEMPTS,
                )
                return []

            self.client = self._create_client()

        return []


class FastYouTube(YouTube):
    """YouTube search provider using ``extract_flat='in_playlist'`` (1 request instead of 10)."""

    SEARCH_LIMIT = 10

    def get_views(self, url):
        return 0

    def get_best_result(self, results):
        return select_best_result_no_network(results)

    def get_results(self, search_term, *_args, **_kwargs):
        search_opts = {
            **self.audio_handler.params,
            "skip_download": True,
            "extract_flat": "in_playlist",
        }
        # Keep yt-dlp's non-cancellable internal per-request sleep short; the full
        # adaptive AIMD pause is enforced cancellably inside youtube_throttle.slot().
        delay = min(youtube_throttle.current_delay, max(ytdlp_sleep_requests(), 2.0))
        if delay > 0:
            search_opts["sleep_interval_requests"] = delay

        query = f"ytsearch{self.SEARCH_LIMIT}:{search_term}"
        with youtube_throttle.slot(is_cancelled=get_current_cancel_check()):
            try:
                with YoutubeDL(search_opts) as ydl:
                    info = ydl.extract_info(query, download=False)
            except Exception as exc:
                reason = classify_error(describe_exception(exc))
                if reason in ('bot_blocked', 'rate_limited'):
                    youtube_throttle.record_block(reason)
                raise

        if not info or "entries" not in info:
            return []

        results = []
        for entry in info["entries"]:
            if not entry:
                continue
            video_id = entry.get("id")
            if not video_id:
                continue
            author = entry.get("uploader") or entry.get("channel") or ""
            results.append(
                Result(
                    source=self.name,
                    url=f"https://www.youtube.com/watch?v={video_id}",
                    verified=False,
                    name=entry.get("title", ""),
                    duration=entry.get("duration") or 0,
                    author=author,
                    search_query=search_term,
                    views=entry.get("view_count") or 0,
                    result_id=video_id,
                )
            )

        return results


class FastSoundCloud(SoundCloud):
    """SoundCloud provider that bounds per-track album lookups (default 0)."""

    SEARCH_SLICE = 15

    def get_views(self, url):
        return 0

    def get_best_result(self, results):
        return select_best_result_no_network(results)

    def get_results(self, search_term, *_args, **_kwargs):
        from soundcloud.resource.track import Track

        results = list(islice(self.client.search(search_term), self.SEARCH_SLICE))
        regex = r"^(.+?)-|(\(\w+[\s\S]*\))"
        edited_search_term = re.sub(regex, "", search_term)
        if edited_search_term.strip() and edited_search_term.strip() != search_term.strip():
            results.extend(list(islice(self.client.search(edited_search_term), self.SEARCH_SLICE)))

        album_limit = soundcloud_album_lookup_limit()
        album_lookups = 0
        simplified_results = []
        seen_ids = set()

        for result in results:
            if not isinstance(result, Track):
                continue
            if result.id in seen_ids:
                continue
            seen_ids.add(result.id)

            transcodings = getattr(getattr(result, 'media', None), 'transcodings', None) or []
            if not transcodings or "/preview/" in (transcodings[0].url or ""):
                continue

            album_name = None
            if album_lookups < album_limit:
                album_lookups += 1
                try:
                    album = self.client.get_track_albums(result.id)
                    album_name = next(album).title
                except StopIteration:
                    album_name = None
                except Exception:
                    album_name = None

            simplified_results.append(
                Result(
                    source="soundcloud",
                    url=result.permalink_url,
                    name=result.title,
                    verified=result.user.verified,
                    duration=result.full_duration / 1000,
                    author=result.user.username,
                    artists=(result.user.username,),
                    result_id=str(result.id),
                    isrc_search=False,
                    search_query=search_term,
                    views=result.playback_count,
                    explicit=False,
                    album=album_name,
                )
            )

        return simplified_results


def _song_lyrics_key(song):
    return getattr(song, 'url', None) or id(song)


def _await_pending_lyrics(song):
    """Resolve any in-flight background lyrics lookup for ``song`` within its timeout."""
    key = _song_lyrics_key(song)
    with _pending_lyrics_lock:
        entry = _pending_lyrics.pop(key, None)
    if entry is None:
        return
    future, started_at = entry
    if getattr(song, 'lyrics', None):
        return
    timeout = max(0.0, lyrics_timeout_seconds() - (time.monotonic() - started_at))
    try:
        lyrics = future.result(timeout=timeout)
        if lyrics:
            song.lyrics = lyrics
    except concurrent.futures.TimeoutError:
        logger.debug("Lyrics lookup timed out for %s", getattr(song, 'display_name', key))
    except Exception as exc:
        logger.debug("Lyrics lookup failed for %s: %s", getattr(song, 'display_name', key), exc)


def _patch_azlyrics_timeout(provider):
    """Ensure AzLyrics HTTP requests cannot hang indefinitely without a timeout."""
    session = getattr(provider, 'session', None)
    if session is None or getattr(session, '_sd_timeout_patched', False):
        return
    orig_request = session.request

    def request_with_timeout(method, url, **kwargs):
        kwargs.setdefault('timeout', max(2.0, lyrics_timeout_seconds() or 5.0))
        return orig_request(method, url, **kwargs)

    session.request = request_with_timeout
    session._sd_timeout_patched = True


class AppDownloader(Downloader):
    """spotDL Downloader with non-blocking parallel lyrics and retry deduplication."""

    def __init__(self, settings=None, loop=None, is_cancelled=None):
        patch_spotdl_providers()
        super().__init__(settings=settings, loop=loop)
        self._is_cancelled = is_cancelled
        self._wrap_loop_executor()
        self._lyrics_attempted = set()
        self._lyrics_executor = None
        if self.lyrics_providers:
            for provider in self.lyrics_providers:
                _patch_azlyrics_timeout(provider)
            self._lyrics_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=2, thread_name_prefix='lyrics'
            )

    def _wrap_loop_executor(self):
        if getattr(self.loop, '_sd_ctx_wrapped', False):
            return
        orig_run_in_executor = self.loop.run_in_executor

        def run_in_executor_with_ctx(executor, func, *args):
            ctx = contextvars.copy_context()
            return orig_run_in_executor(executor, ctx.run, func, *args)

        self.loop.run_in_executor = run_in_executor_with_ctx
        self.loop._sd_ctx_wrapped = True

    def search_lyrics(self, song):
        """Start lyrics lookup in the background so audio search/download runs immediately."""
        if not self.lyrics_providers:
            return None
        if getattr(song, 'lyrics', None):
            return song.lyrics
        key = _song_lyrics_key(song)
        if key in self._lyrics_attempted:
            return None
        self._lyrics_attempted.add(key)
        if self._lyrics_executor is None:
            return super().search_lyrics(song)
        started_at = time.monotonic()
        future = self._lyrics_executor.submit(super().search_lyrics, song)
        with _pending_lyrics_lock:
            _pending_lyrics[key] = (future, started_at)
        return None

    async def async_search_and_download(self, song):
        with cancellation_scope(self._is_cancelled):
            try:
                return await super().async_search_and_download(song)
            finally:
                # Drop any unused lyrics future if the song failed before embed_metadata.
                key = _song_lyrics_key(song)
                with _pending_lyrics_lock:
                    _pending_lyrics.pop(key, None)

    def shutdown_helpers(self):
        if self._lyrics_executor is not None:
            self._lyrics_executor.shutdown(wait=False, cancel_futures=True)
            self._lyrics_executor = None


def patch_spotdl_providers():
    """Register fast audio providers and YouTube throttle/lyrics hooks in spotDL."""
    global _patched
    with _patch_lock:
        if _patched:
            return

        AUDIO_PROVIDERS['youtube-music'] = FastYouTubeMusic
        AUDIO_PROVIDERS['youtube'] = FastYouTube
        AUDIO_PROVIDERS['soundcloud'] = FastSoundCloud

        orig_get_download_metadata = AudioProvider.get_download_metadata

        def throttled_get_download_metadata(self, url, download=False):
            if not is_youtube_target(url):
                return orig_get_download_metadata(self, url, download=download)

            with youtube_throttle.slot(is_cancelled=get_current_cancel_check()):
                delay = min(youtube_throttle.current_delay, max(ytdlp_sleep_requests(), 2.0))
                if delay > 0:
                    self.audio_handler.params['sleep_interval_requests'] = delay
                try:
                    data = orig_get_download_metadata(self, url, download=download)
                except Exception as exc:
                    reason = classify_error(describe_exception(exc))
                    if reason in ('bot_blocked', 'rate_limited'):
                        youtube_throttle.record_block(reason)
                    raise
                if download:
                    youtube_throttle.record_success()
                return data

        AudioProvider.get_download_metadata = throttled_get_download_metadata

        orig_embed_metadata = spotdl_downloader_mod.embed_metadata

        def embed_metadata_with_lyrics(output_file, song, *args, **kwargs):
            _await_pending_lyrics(song)
            return orig_embed_metadata(output_file, song, *args, **kwargs)

        spotdl_downloader_mod.embed_metadata = embed_metadata_with_lyrics
        _patched = True
        logger.info("Patched spotDL audio providers, YouTube throttle, and parallel lyrics hooks")
