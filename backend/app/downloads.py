import asyncio
import collections
import concurrent.futures
import errno
import os
import shutil
import tempfile
import threading
import time
import zipfile

import yt_dlp
from spotdl.download.progress_handler import ProgressHandler
from spotdl.types.song import Song
from spotdl.utils.config import SPOTIFY_OPTIONS
from spotdl.utils.formatter import create_file_name
from spotdl.utils.search import get_simple_songs, reinit_song
from spotdl.utils.spotify import SpotifyClient, SpotifyError

from cleanup_service import get_directory_size

from app import cancellation, history
from app.cancellation import JobCancelled
from app.config import (
    DEFAULT_METADATA_THREADS,
    MUSIC_DIR,
    metadata_threads,
    spotdl_threads,
    ytdlp_cli_args,
    ytdlp_python_opts,
    ytdlp_sleep_requests,
)
from app.extensions import socketio
from app.progress import EtaEstimator, SongProgress, ThroughputEta, round_eta
from app.providers import AppDownloader as Downloader
from app.retries import (
    FAILED_TRACKS_FILE,
    MAX_FAILED_TRACKS,
    classify_error,
    describe_exception,
    errors_by_url,
    failed_tracks_text,
    failure_entry,
    fallback_song_limit,
    reasons_by_url,
    relaxed_song,
    retry_backoff_delay,
    retry_delay,
    retry_plan,
    should_skip_provider_for_reason,
    use_provider,
)
from app.spotify_cache import install_spotify_cache
from app.state import PROGRESS_DETAIL_KEYS, TIMEOUT_IDLE, download_state, timeout_message
from app.titles import clean_title, read_zip_title, spotify_kind, title_from_songs, write_zip_title
from app.youtube_throttle import youtube_throttle

_spotify_init_lock = threading.Lock()

# The overall bar is split into phases so it never runs backwards:
# 0-1 % while spotDL fetches the song list, 1-5 % while it resolves each
# song's metadata, 5-95 % for the downloads and the rest for packaging.
SEARCH_LIST_PERCENT = 1.0
SEARCH_DONE_PERCENT = 5.0
METADATA_THREADS = DEFAULT_METADATA_THREADS
# Lookups that failed are tried again one by one after these pauses (seconds).
METADATA_RETRY_DELAYS = (2.0, 5.0, 10.0)
DOWNLOAD_DONE_PERCENT = 95.0
RETRY_SEARCH_DONE_PERCENT = 15.0
RETRY_DOWNLOAD_DONE_PERCENT = 90.0
MIN_RETRY_HEADROOM_BYTES = 10 * 1024 * 1024
ESTIMATED_BYTES_PER_SONG = 5 * 1024 * 1024


def _logger():
    from app import app
    return app.logger


def report_progress(unique_id, percent, message, force=False, details=None, extra=None):
    stored_percent, stored_message, should_emit = download_state.update_progress(
        unique_id, percent, message, details=details
    )
    if not should_emit and not force:
        return
    payload = {
        'unique_id': unique_id,
        'progress': round(stored_percent, 1),
        'message': stored_message,
    }
    for key in PROGRESS_DETAIL_KEYS:
        value = (details or {}).get(key)
        if value is not None:
            payload[key] = value
    if download_state.is_retry(unique_id):
        payload['retrying'] = True
        retry_results = download_state.retry_results(unique_id)
        if retry_results:
            payload['retry_results'] = retry_results
    if extra:
        payload.update(extra)
    socketio.emit('download_progress', payload, namespace='/')


class SpotdlProgress:
    """Turn spotDL's search and download phases into one progress bar with an ETA.

    While songs are being looked up there is no estimate: the card says the
    time is still being calculated. Each download round (the first one and
    every retry) gets its own throughput-based estimate.

    The song counter is "saved songs of the whole job". Failed songs do not
    count, and a retry round adds to what earlier rounds saved. Counting
    failures as done and restarting the counter per round made it jump
    backwards, from "1/1" to "0/1", whenever a song was retried.
    """

    def __init__(self, unique_id, clock=time.monotonic, workers=4):
        self.unique_id = unique_id
        self.total = 0
        self._clock = clock
        self._workers = workers
        self._retry_total = 0
        self._saved_before = 0
        self._eta = None
        self._songs = SongProgress(0)

    def searching(self):
        report_progress(self.unique_id, SEARCH_LIST_PERCENT, 'Searching', force=True)

    def resolved(self, done, total):
        """``done`` of ``total`` songs have their metadata."""
        self.total = total
        fraction = done / total if total else 1.0
        percent = SEARCH_LIST_PERCENT + (SEARCH_DONE_PERCENT - SEARCH_LIST_PERCENT) * fraction
        report_progress(self.unique_id, percent, 'Searching', details={
            'songs_done': done,
            'songs_total': total,
        })

    def downloading(self, count):
        """``count`` songs start downloading.

        The counter keeps the size of the whole playlist from the search, so
        a song whose lookup failed still shows up as missing ("106/115").
        The estimate only covers the songs that are actually downloaded.
        """
        self.total = max(self.total, count)
        self._eta = ThroughputEta(count, workers=self._workers, clock=self._clock)
        self._songs = SongProgress(count)
        self._saved_before = 0
        history.set_songs(self.unique_id, self.total)
        report_progress(self.unique_id, SEARCH_DONE_PERCENT, 'Downloading', force=True, details={
            'songs_done': 0,
            'songs_total': self.total,
        })

    def song_update(self, key, percent, message):
        """One song changed. The card shows the aggregate, not the song's own step."""
        prev_done = self._songs.done
        done, running, fraction = self._songs.update(key, percent, message)
        if done > prev_done:
            # Both finished and permanently failed songs count as forward progress.
            download_state.touch_progress(self.unique_id)
        batch = self._retry_total or self.total
        left = self._eta.update(done, fraction * batch)
        details = {
            'songs_done': self._saved_total(),
            'songs_total': self.total,
            'songs_running': running,
            'eta_seconds': round_eta(left),
        }
        if self._retry_total:
            report_progress(self.unique_id, None, 'Retrying', details=details)
            return
        percent = SEARCH_DONE_PERCENT + (DOWNLOAD_DONE_PERCENT - SEARCH_DONE_PERCENT) * fraction
        report_progress(self.unique_id, percent, 'Downloading', details=details)

    def _saved_total(self):
        return min(self._saved_before + self._songs.saved, self.total)

    def retrying(self, count):
        """A retry round for ``count`` failed songs starts. The bar and the counter stay."""
        self._saved_before = self._saved_total()
        self._retry_total = count
        self._eta = ThroughputEta(count, workers=self._workers, clock=self._clock)
        self._songs = SongProgress(count)
        report_progress(self.unique_id, None, 'Retrying', force=True, details={
            'songs_done': self._saved_before,
            'songs_total': self.total,
        })


class RetryProgress(SpotdlProgress):
    """Progress tracker for a manual retry-failed-songs run."""

    def __init__(self, unique_id, total_failed, clock=time.monotonic, workers=4):
        super().__init__(unique_id, clock=clock, workers=workers)
        self.total = max(int(total_failed), 0)

    def resolving(self, done, total):
        fraction = done / total if total else 1.0
        percent = RETRY_SEARCH_DONE_PERCENT * fraction
        report_progress(self.unique_id, percent, 'Retrying', force=(done == 0 or done == total), details={
            'songs_done': 0,
            'songs_total': self.total,
        })

    def downloading(self, count):
        self.total = max(self.total, count)
        self._eta = ThroughputEta(count, workers=self._workers, clock=self._clock)
        self._songs = SongProgress(count)
        self._saved_before = 0
        report_progress(self.unique_id, RETRY_SEARCH_DONE_PERCENT, 'Retrying', force=True, details={
            'songs_done': 0,
            'songs_total': self.total,
        })

    def song_update(self, key, percent, message):
        prev_done = self._songs.done
        done, running, fraction = self._songs.update(key, percent, message)
        if done > prev_done:
            download_state.touch_progress(self.unique_id)
        batch = self._retry_total or self.total
        left = self._eta.update(done, fraction * batch)
        details = {
            'songs_done': self._saved_total(),
            'songs_total': self.total,
            'songs_running': running,
            'eta_seconds': round_eta(left),
        }
        if self._retry_total:
            report_progress(self.unique_id, None, 'Retrying', details=details)
            return
        percent = RETRY_SEARCH_DONE_PERCENT + (RETRY_DOWNLOAD_DONE_PERCENT - RETRY_SEARCH_DONE_PERCENT) * fraction
        report_progress(self.unique_id, percent, 'Retrying', details=details)


def youtube_download_percent(data):
    info = data.get('info_dict') or {}
    total = data.get('total_bytes') or data.get('total_bytes_estimate') or 0
    downloaded = data.get('downloaded_bytes') or 0
    fraction = (downloaded / total) if total else 0
    index = data.get('playlist_index') or info.get('playlist_index') or 1
    count = data.get('playlist_count') or info.get('playlist_count') or info.get('n_entries') or 1
    try:
        index = max(int(index), 1)
        count = max(int(count), 1)
    except (TypeError, ValueError):
        index, count = 1, 1
    if index > count:
        count = index
    return ((index - 1) + fraction) / count * 90


def attach_spotdl_progress(downloader, progress, error_sink=None, on_song_done=None):
    """Give the downloader a fresh progress handler that feeds ``progress``.

    With ``error_sink`` (a dict) the real cause of each failed song is kept
    there by song URL. spotDL itself only records a generic text such as
    "YT-DLP download error - <url>".
    """
    tracker_songs = {}
    reported_done = set()

    def callback(tracker, message):
        # Raising here aborts the yt-dlp download or spotDL step that reported.
        check_cancelled(progress.unique_id)
        progress.song_update(id(tracker), tracker.progress, message)
        if on_song_done is not None:
            is_success = message in ('Done', 'Skipped') or ((tracker.progress or 0) >= 100 and message != 'Error')
            if is_success and id(tracker) not in reported_done:
                song = tracker_songs.get(id(tracker))
                if song is not None:
                    reported_done.add(id(tracker))
                    on_song_done(song)

    handler = ProgressHandler(
        simple_tui=True,
        update_callback=callback,
        web_ui=True,
    )
    if error_sink is not None or on_song_done is not None:
        new_tracker = handler.get_new_tracker

        def get_new_tracker(song):
            tracker = new_tracker(song)
            if on_song_done is not None:
                tracker_songs[id(tracker)] = song
            if error_sink is not None:
                notify_error = tracker.notify_error

                def record_error(message, traceback, finish=False):
                    url = getattr(song, 'url', None)
                    if url and isinstance(traceback, BaseException):
                        error_sink[url] = describe_exception(traceback)
                    return notify_error(message, traceback, finish)

                tracker.notify_error = record_error
            return tracker

        handler.get_new_tracker = get_new_tracker
    downloader.progress_handler = handler


def publish_title(unique_id, title):
    """Tell the card what this job is called once the name is known."""
    title = clean_title(title)
    if not title or title == download_state.title(unique_id):
        return
    download_state.set_title(unique_id, title)
    history.set_title(unique_id, title)
    socketio.emit('download_title', {'unique_id': unique_id, 'title': title}, namespace='/')


def job_download_url(unique_id):
    """Served by the app so the zip gets a readable file name (the file stays <uuid>.zip)."""
    return f'/api/download/{unique_id}'


def playlist_song(song):
    """A downloadable song from the playlist's own data, or None.

    Used when the full lookup of a song keeps failing. The playlist already
    has the title, artists and length, which is all the search needs. The
    album details spotDL would look up are filled with neutral values so it
    does not try the failing lookup again during the download.
    """
    data = getattr(song, 'json', None)
    if not isinstance(data, dict):
        return None
    artists = data.get('artists') or ([data['artist']] if data.get('artist') else [])
    if not data.get('name') or not artists:
        return None
    data = dict(data)
    data['artists'] = artists
    data['artist'] = data.get('artist') or artists[0]
    defaults = {
        'genres': [],
        'disc_number': 1,
        'track_number': 1,
        'album_name': data['name'],
        'album_artist': data['artist'],
        'album_id': '',
        'publisher': '',
        'explicit': False,
        # mutagen refuses None for these tags, so spotDL would fail to tag the file.
        'date': '',
        'isrc': '',
    }
    for key, value in defaults.items():
        if data.get(key) is None:
            data[key] = value
    if data.get('disc_count') is None:
        data['disc_count'] = data['disc_number']
    if data.get('tracks_count') is None:
        data['tracks_count'] = data['track_number']
    try:
        return Song(**{key: data.get(key) for key in Song.__dataclass_fields__})  # pylint: disable=E1101
    except TypeError:
        return None


def _sleep(seconds, is_cancelled=None):
    """Sleep, but stop early once the job is cancelled."""
    deadline = time.monotonic() + seconds
    while True:
        if is_cancelled is not None and is_cancelled():
            raise JobCancelled()
        left = deadline - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, 0.5))


def song_needs_reinit(song):
    """True when ``song`` is missing metadata that ``reinit_song`` fetches from Spotify.

    Single Spotify track URLs already go through ``Song.from_url`` inside
    ``get_simple_songs``, so reinitializing them a second time would only
    double the Spotify API work.
    """
    required_attrs = (
        'name',
        'artists',
        'album_name',
        'album_id',
        'album_artist',
        'genres',
        'disc_count',
        'tracks_count',
        'track_number',
    )
    for attr in required_attrs:
        value = getattr(song, attr, None)
        if value is None:
            return True
        if attr in ('name', 'artists', 'album_name', 'album_id', 'album_artist') and not value:
            return True
    return False


def search_songs(downloader, search_query, on_resolved, is_cancelled=None, on_title=None):
    """spotDL's parse_query, reporting each song whose metadata is resolved.

    Mirrors spotdl.utils.search.parse_query (spotDL 4.6.0) so the search
    phase can show "x/y songs" instead of a frozen bar. Songs that already
    have full metadata (e.g. single track URLs) skip the redundant lookup.
    Lookups that fail are retried one by one after METADATA_RETRY_DELAYS.
    """
    settings = downloader.settings
    simple_songs = get_simple_songs(
        [search_query],
        use_ytm_data=settings["ytm_data"],
        playlist_numbering=settings["playlist_numbering"],
        album_type=settings["album_type"],
        playlist_retain_track_cover=settings["playlist_retain_track_cover"],
    )
    if on_title is not None:
        on_title(title_from_songs(search_query, simple_songs))
    total = len(simple_songs)
    if total:
        on_resolved(0, total)

    def check():
        if is_cancelled is not None and is_cancelled():
            raise JobCancelled()

    resolved = [None] * total
    pending = {}
    to_reinit = []
    done = 0
    for index, song in enumerate(simple_songs):
        check()
        if not song_needs_reinit(song):
            resolved[index] = song
            done += 1
            on_resolved(done, total)
        else:
            to_reinit.append((index, song))

    if to_reinit:
        workers = min(metadata_threads(), len(to_reinit))
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        try:
            futures = {executor.submit(reinit_song, song): index for index, song in to_reinit}
            for future in concurrent.futures.as_completed(futures):
                check()
                index = futures[future]
                try:
                    resolved[index] = future.result()
                except Exception as exc:
                    pending[index] = exc
                done += 1
                on_resolved(done, total)
        finally:
            # Do not wait for lookups that are no longer needed after a cancel.
            executor.shutdown(wait=False, cancel_futures=True)

    for attempt, delay in enumerate(METADATA_RETRY_DELAYS, start=1):
        if not pending:
            break
        _logger().info(
            "Retrying the lookup of %d songs (attempt %d) in %.0f s", len(pending), attempt, delay
        )
        _sleep(delay, is_cancelled)
        for index in list(pending):
            check()
            try:
                resolved[index] = reinit_song(simple_songs[index])
                del pending[index]
            except Exception as exc:
                pending[index] = exc

    failed = []
    for index, exc in sorted(pending.items()):
        song = simple_songs[index]
        fallback = playlist_song(song)
        if fallback is not None:
            _logger().warning(
                "Lookup of %s kept failing (%s), using the playlist data", song.display_name, exc
            )
            resolved[index] = fallback
            continue
        _logger().error("%s generated an exception: %s", song.display_name, exc)
        failed.append(failure_entry(song, 'metadata_failed', describe_exception(exc)))
    songs = [song for song in resolved if song is not None]
    return songs, failed


# spotDL cleans the output path, so no leading dot here.
COPY_FOLDER_PREFIX = 'copy-'


def file_key(downloader, song):
    """The file name spotDL will give ``song``, case-folded for case-insensitive file systems."""
    settings = downloader.settings
    try:
        path = create_file_name(
            song=song,
            template=settings['output'],
            file_extension=settings['format'],
            restrict=settings.get('restrict'),
            file_name_length=settings.get('max_filename_length'),
        )
        return str(path).casefold()
    except Exception:
        return str(getattr(song, 'display_name', None) or getattr(song, 'url', '')).casefold()


def copy_slots(downloader, songs):
    """Number songs that would share a file name: the second gets 2, the third 3...

    spotDL skips a song when its file already exists, so two different
    tracks with the same artists and title would end up as one file.
    """
    if not downloader.settings.get('output'):
        return {}
    seen = collections.Counter()
    slots = {}
    for song in songs:
        key = file_key(downloader, song)
        seen[key] += 1
        if seen[key] > 1:
            slots[id(song)] = seen[key]
    return slots


def download_batch(downloader, songs, slots, copies=None):
    """download_multiple_songs, with each later copy of a file name in its own folder.

    The files saved for later copies are added to ``copies`` as (path, number).
    """
    if not slots:
        return downloader.download_multiple_songs(songs)
    template = downloader.settings['output']
    groups = collections.defaultdict(list)
    for song in songs:
        groups[slots.get(id(song), 1)].append(song)
    results = []
    try:
        for slot in sorted(groups):
            if slot == 1:
                downloader.settings['output'] = template
            else:
                folder, name = os.path.split(template)
                downloader.settings['output'] = os.path.join(folder, f"{COPY_FOLDER_PREFIX}{slot}", name)
            batch = downloader.download_multiple_songs(groups[slot])
            if slot > 1 and copies is not None:
                copies.extend((str(path), slot) for _, path in batch if path)
            results.extend(batch)
    finally:
        downloader.settings['output'] = template
    return results


def collect_copies(copies, download_folder):
    """Move the files of later copies next to the others as "Name (2).mp3"."""
    for path, number in copies:
        if not os.path.isfile(path):
            continue
        base, ext = os.path.splitext(os.path.basename(path))
        suffix = number
        target = os.path.join(download_folder, f"{base} ({suffix}){ext}")
        while os.path.exists(target):
            suffix += 1
            target = os.path.join(download_folder, f"{base} ({suffix}){ext}")
        os.replace(path, target)
        folder = os.path.dirname(path)
        if os.path.abspath(folder) != os.path.abspath(download_folder) and not os.listdir(folder):
            os.rmdir(folder)


def download_with_retries(downloader, songs, primary, progress, sleep=None, on_song_succeeded=None, copies=None):
    """Download ``songs``, then retry the failures with the retry plan.

    Returns the successful (song, path) pairs and a failure entry for each
    song that failed every attempt. Each song gets one more try with the
    user's provider, and up to FALLBACK_SONG_LIMIT songs then get one try per
    fallback provider. The reason shown is the one from the
    user's own provider, because the fallbacks often just do not have the
    song.
    """
    if sleep is None:
        sleep = lambda seconds: _sleep(seconds, lambda: download_state.is_cancelled(progress.unique_id))
    slots = copy_slots(downloader, songs)
    causes = {}
    attach_spotdl_progress(downloader, progress, causes, on_song_done=on_song_succeeded)
    progress.downloading(len(songs))
    errors_before = len(downloader.errors)
    if copies is None:
        copies = []
    results = download_batch(downloader, songs, slots, copies)
    check_cancelled(progress.unique_id)

    succeeded = [(song, path) for song, path in results if path]
    if on_song_succeeded is not None:
        for song, _ in succeeded:
            on_song_succeeded(song)
    failed = [song for song, path in results if not path]
    reasons = reasons_by_url(downloader.errors[errors_before:], failed)
    details = errors_by_url(downloader.errors[errors_before:], failed)
    for url, text in causes.items():
        if text:
            details[url] = text
            cause_reason = classify_error(text)
            if cause_reason != 'download_failed' or url not in reasons:
                reasons[url] = cause_reason

    delay = retry_delay()
    limit = fallback_song_limit()
    attempt = 0
    for provider in retry_plan(primary):
        eligible = []
        skipped = []
        for song in failed:
            if should_skip_provider_for_reason(provider, reasons.get(song.url)):
                skipped.append(song)
            else:
                eligible.append(song)
        if provider == primary:
            batch = eligible
        else:
            batch, extra_skipped = eligible[:limit], eligible[limit:]
            skipped.extend(extra_skipped)
        if not batch:
            continue
        check_cancelled(progress.unique_id)
        attempt += 1
        _logger().info("Retrying %d failed songs with %s", len(batch), provider)
        wait = retry_backoff_delay(attempt, base_delay=delay)
        if wait:
            sleep(wait)
        use_provider(downloader, provider)
        causes = {}
        attach_spotdl_progress(downloader, progress, causes, on_song_done=on_song_succeeded)
        progress.retrying(len(batch))
        errors_before = len(downloader.errors)
        results = download_batch(downloader, batch, slots, copies)
        check_cancelled(progress.unique_id)
        failed = [song for song, path in results if not path] + skipped
        round_succeeded = [(song, path) for song, path in results if path]
        succeeded.extend(round_succeeded)
        if on_song_succeeded is not None:
            for song, _ in round_succeeded:
                on_song_succeeded(song)
        round_reasons = reasons_by_url(downloader.errors[errors_before:], failed)
        round_details = errors_by_url(downloader.errors[errors_before:], failed)
        for url, text in causes.items():
            if text:
                round_details[url] = text
                cause_reason = classify_error(text)
                if cause_reason != 'download_failed' or url not in round_reasons:
                    round_reasons[url] = cause_reason
        if provider == primary:
            reasons.update(round_reasons)
            details.update(round_details)
        else:
            # Upgrade a generic primary failure when a fallback reveals a bot block or rate limit.
            for url, reason in round_reasons.items():
                if reason in ('bot_blocked', 'rate_limited') and reasons.get(url, 'download_failed') == 'download_failed':
                    reasons[url] = reason
                    if round_details.get(url):
                        details[url] = round_details[url]

    # One final relaxed lookup round for tracks that failed with LookupError:
    # strip Remaster/Soundtrack suffixes and turn off strict result filtering.
    not_found = [song for song in failed if reasons.get(song.url) == 'not_found']
    relaxed_batch = not_found[:limit]
    if relaxed_batch:
        check_cancelled(progress.unique_id)
        relaxed_provider = 'youtube' if primary != 'youtube' else 'youtube-music'
        attempt += 1
        _logger().info(
            "Retrying %d not-found songs with relaxed search on %s", len(relaxed_batch), relaxed_provider
        )
        wait = retry_backoff_delay(attempt, base_delay=delay)
        if wait:
            sleep(wait)
        previous_filter = downloader.settings.get('filter_results', True)
        had_filter = 'filter_results' in downloader.settings
        downloader.settings['filter_results'] = False
        try:
            use_provider(downloader, relaxed_provider)
            causes = {}
            originals = {}
            relaxed_songs = []
            for song in relaxed_batch:
                candidate = relaxed_song(song)
                originals[id(candidate)] = song
                relaxed_songs.append(candidate)
            relaxed_done = (
                (lambda candidate: on_song_succeeded(originals.get(id(candidate), candidate)))
                if on_song_succeeded is not None
                else None
            )
            attach_spotdl_progress(downloader, progress, causes, on_song_done=relaxed_done)
            progress.retrying(len(relaxed_batch))
            results = download_batch(downloader, relaxed_songs, slots, copies)
            check_cancelled(progress.unique_id)
            recovered = set()
            for candidate, path in results:
                original = originals.get(id(candidate), candidate)
                if path:
                    succeeded.append((original, path))
                    recovered.add(id(original))
                    if on_song_succeeded is not None:
                        on_song_succeeded(original)
            if recovered:
                failed = [song for song in failed if id(song) not in recovered]
        finally:
            if had_filter:
                downloader.settings['filter_results'] = previous_filter
            else:
                downloader.settings.pop('filter_results', None)

    failures = [
        failure_entry(song, reasons.get(song.url, 'download_failed'), details.get(song.url))
        for song in failed
    ]
    folder = os.path.dirname(downloader.settings.get('output') or '')
    if copies and folder:
        collect_copies(copies, folder)
    return succeeded, failures


def check_cancelled(unique_id):
    if download_state.is_cancelled(unique_id):
        raise JobCancelled(unique_id)


# Jobs an admin cancelled. Their users get a message instead of a card
# that silently disappears.
_admin_cancelled = set()


def cancel_running_job(unique_id, by_admin=False):
    """Interrupt a running job after DownloadState flagged it as cancelled."""
    if by_admin:
        _admin_cancelled.add(unique_id)
    killed = cancellation.stop(unique_id)
    _logger().info("Cancelling download %s (killed processes: %s)", unique_id, killed or 'none')


def finish_cancelled(unique_id):
    """Remove everything a cancelled job left behind and tell the clients."""
    zip_path = os.path.join(MUSIC_DIR, unique_id + ".zip")
    if os.path.exists(zip_path):
        os.remove(zip_path)
    download_state.forget(unique_id)
    history.finished(unique_id, 'cancelled')
    payload = {'unique_id': unique_id}
    if unique_id in _admin_cancelled:
        _admin_cancelled.discard(unique_id)
        payload['by_admin'] = True
    socketio.emit('download_cancelled', payload, namespace='/')
    _logger().info("Download %s was cancelled and cleaned up", unique_id)


def mark_failed(unique_id, search_query, message, failed_tracks=None, timeout_reason=None):
    _logger().error(f"Download failed for {unique_id} ({search_query}): {message}")
    failed_tracks = (failed_tracks or [])[:MAX_FAILED_TRACKS] or None
    payload = {
        'unique_id': unique_id,
        'search_query': search_query,
        'message': message,
        'zip_url': None,
    }
    title = download_state.title(unique_id)
    if title:
        payload['title'] = title
    if failed_tracks:
        payload['failed_tracks'] = failed_tracks
    if timeout_reason:
        payload['timeout_reason'] = timeout_reason
    download_state.mark_failed(unique_id, message, failed_tracks, timeout_reason=timeout_reason)
    history.finished(unique_id, 'failed', message=message, failed_tracks=failed_tracks)
    socketio.emit('download_failed', payload, namespace='/')


def notify_client_download_complete(
    unique_id, download_url, failed_tracks=None, partial_message=None, timeout_reason=None
):
    failed_tracks = (failed_tracks or [])[:MAX_FAILED_TRACKS] or None
    download_state.mark_completed(
        unique_id, failed_tracks, partial_message=partial_message, timeout_reason=timeout_reason
    )
    payload = {
        'unique_id': unique_id,
        'url': download_url
    }
    title = download_state.title(unique_id)
    if title:
        payload['title'] = title
    if failed_tracks:
        payload['failed_tracks'] = failed_tracks
    if partial_message:
        payload['partial'] = True
        payload['message'] = partial_message
    if timeout_reason:
        payload['timeout_reason'] = timeout_reason
    socketio.emit('download_complete', payload, namespace='/')


def _zip_compression_for(filename):
    """Store already-compressed audio files directly; only compress text files."""
    if str(filename).lower().endswith('.txt'):
        return zipfile.ZIP_DEFLATED
    return zipfile.ZIP_STORED


def _prune_incomplete_files(folder):
    """Remove half-written temp/thumbnail/empty files before packaging a partial ZIP."""
    if not os.path.isdir(folder):
        return
    junk_suffixes = ('.part', '.ytdl', '.tmp', '.webp', '.jpg', '.png')
    for dirpath, _dirnames, filenames in os.walk(folder):
        for name in filenames:
            full_path = os.path.join(dirpath, name)
            lower = name.lower()
            try:
                if lower.endswith(junk_suffixes) or (not lower.endswith('.txt') and os.path.getsize(full_path) == 0):
                    os.remove(full_path)
            except OSError:
                pass


def _count_audio_files(folder):
    """Count non-empty downloaded audio files (excluding .txt metadata files)."""
    if not os.path.isdir(folder):
        return 0
    count = 0
    for dirpath, _dirnames, filenames in os.walk(folder):
        for name in filenames:
            if name.lower().endswith('.txt'):
                continue
            full_path = os.path.join(dirpath, name)
            try:
                if os.path.isfile(full_path) and os.path.getsize(full_path) > 0:
                    count += 1
            except OSError:
                pass
    return count


def create_job_zip(zip_path, download_folder, title=None):
    """Write ``download_folder`` into ``zip_path`` using ZIP_STORED for audio."""
    with zipfile.ZipFile(zip_path, 'w') as zf:
        for dirpath, dirnames, filenames in os.walk(download_folder):
            dirnames.sort()
            rel_dir = os.path.relpath(dirpath, download_folder)
            for name in sorted(filenames):
                full_path = os.path.join(dirpath, name)
                if not os.path.isfile(full_path):
                    continue
                arcname = name if rel_dir == '.' else os.path.join(rel_dir, name)
                zf.write(full_path, arcname=arcname, compress_type=_zip_compression_for(arcname))
        cleaned = clean_title(title)
        if cleaned:
            zf.comment = cleaned.encode('utf-8')[:65535]


def publish_zip(
    unique_id,
    search_query,
    download_folder,
    failed_tracks=None,
    partial_message=None,
    timeout_reason=None,
    allow_timed_out=False,
):
    if not download_state.try_claim_finish(unique_id, allow_timed_out=allow_timed_out):
        _logger().info("Skipping publish_zip for %s because the job was already finalized or timed out", unique_id)
        return False
    current = download_state.get_progress(unique_id)
    report_progress(unique_id, max(current['percent'], 95), 'Packaging', force=True)
    zip_path = os.path.join(MUSIC_DIR, unique_id + ".zip")
    title = download_state.title(unique_id)
    create_job_zip(zip_path, download_folder, title=title)

    if not os.path.isfile(zip_path):
        mark_failed(
            unique_id, search_query, "Download failed: Archive file was not created.",
            timeout_reason=timeout_reason,
        )
        return False

    try:
        with zipfile.ZipFile(zip_path, 'r') as zf:
            files = [info for info in zf.infolist() if not info.is_dir()]
            has_files = bool(files)
            songs_saved = sum(1 for info in files if not info.filename.endswith('.txt'))
    except zipfile.BadZipFile:
        mark_failed(
            unique_id, search_query, "Download failed: The downloaded archive is corrupted.",
            timeout_reason=timeout_reason,
        )
        os.remove(zip_path)
        return False

    if not has_files:
        mark_failed(
            unique_id, search_query, "Download failed: The downloaded archive is empty.",
            timeout_reason=timeout_reason,
        )
        os.remove(zip_path)
        return False

    history.finished(
        unique_id,
        'completed',
        message=partial_message,
        size_bytes=os.path.getsize(zip_path),
        songs_saved=songs_saved,
        failed_tracks=failed_tracks,
    )
    notify_client_download_complete(
        unique_id,
        job_download_url(unique_id),
        failed_tracks,
        partial_message=partial_message,
        timeout_reason=timeout_reason,
    )
    return True


def _rescue_timed_out_spotdl(
    unique_id, search_query, download_folder, songs, prior_failed, succeeded_ids, succeeded_urls, copies, reason
):
    """Package already-downloaded songs as a partial ZIP when a spotDL job times out."""
    cancellation.kill_job_processes(unique_id)
    if copies:
        collect_copies(copies, download_folder)
    _prune_incomplete_files(download_folder)

    remaining_failed = list(prior_failed or [])
    known_urls = {entry.get('url') for entry in remaining_failed if entry.get('url')}
    detail = timeout_message(reason, partial=False)
    for song in songs:
        song_url = getattr(song, 'url', None)
        if id(song) in succeeded_ids or (song_url and song_url in succeeded_urls):
            continue
        if song_url and song_url in known_urls:
            continue
        remaining_failed.append(failure_entry(song, 'timed_out', detail))
        if song_url:
            known_urls.add(song_url)

    audio_count = _count_audio_files(download_folder)
    if audio_count > 0:
        if remaining_failed:
            with open(os.path.join(download_folder, FAILED_TRACKS_FILE), 'w', encoding='utf-8') as handle:
                handle.write(failed_tracks_text(remaining_failed))
        partial_msg = timeout_message(reason, partial=True)
        _logger().warning(
            "Download %s timed out (%s): rescuing %d finished song(s) into partial ZIP (%d remaining failed)",
            unique_id, reason, audio_count, len(remaining_failed),
        )
        publish_zip(
            unique_id,
            search_query,
            download_folder,
            failed_tracks=remaining_failed,
            partial_message=partial_msg,
            timeout_reason=reason,
            allow_timed_out=True,
        )
        return

    if download_state.try_claim_finish(unique_id, allow_timed_out=True):
        _logger().error(
            "Download %s timed out (%s) with 0 finished songs; marking failed",
            unique_id, reason,
        )
        mark_failed(
            unique_id,
            search_query,
            detail,
            failed_tracks=remaining_failed or None,
            timeout_reason=reason,
        )


def ensure_spotify_client():
    with _spotify_init_lock:
        install_spotify_cache()
        try:
            SpotifyClient()
        except SpotifyError:
            SpotifyClient.init(
                client_id=SPOTIFY_OPTIONS["client_id"],
                client_secret=SPOTIFY_OPTIONS["client_secret"],
                no_cache=True,
                max_retries=4,
            )


def _spotdl_bitrate(output_format):
    """Use ``disable`` for Opus so spotDL stream-copies WebM/Opus without re-encoding."""
    if str(output_format or '').lower() == 'opus':
        return 'disable'
    return 'auto'


def _spotdl_lyrics_providers(lyrics_format):
    if not lyrics_format or str(lyrics_format).strip().lower() == 'none':
        return []
    return [lyrics_format]


def run_spotdl(unique_id, search_query, audio_format, lyrics_format, output_format):
    download_state.register_worker(unique_id)
    download_folder = os.path.join(MUSIC_DIR, unique_id)
    os.makedirs(download_folder, exist_ok=True)
    downloader = None
    songs = []
    failed_tracks = []
    succeeded_ids = set()
    succeeded_urls = set()
    copies = []
    succeeded_lock = threading.Lock()
    threads = spotdl_threads()
    progress = SpotdlProgress(unique_id, workers=threads)
    progress.searching()
    # Free-text searches are named after the query right away; links get
    # their playlist, album or song name once spotDL has looked them up.
    publish_title(unique_id, title_from_songs(search_query, []))

    def record_song_succeeded(song):
        with succeeded_lock:
            succeeded_ids.add(id(song))
            url = getattr(song, 'url', None)
            if url:
                succeeded_urls.add(url)

    try:
        ensure_spotify_client()
        downloader = Downloader(settings={
            "audio_providers": [audio_format],
            "lyrics_providers": _spotdl_lyrics_providers(lyrics_format),
            "format": output_format,
            "output": os.path.join(download_folder, "{artists} - {title}.{output-ext}"),
            "threads": threads,
            "bitrate": _spotdl_bitrate(output_format),
            "simple_tui": True,
            "yt_dlp_args": ytdlp_cli_args(),
        })
        if hasattr(downloader, '_is_cancelled'):
            downloader._is_cancelled = lambda: download_state.is_cancelled(unique_id)
        cancellation.register(unique_id, cancellation.loop_stopper(downloader.loop))
        check_cancelled(unique_id)
        songs, failed_tracks = search_songs(
            downloader, search_query, progress.resolved, lambda: download_state.is_cancelled(unique_id),
            on_title=lambda title: publish_title(unique_id, title),
        )
        if not songs:
            if download_state.try_claim_finish(unique_id):
                mark_failed(
                    unique_id, search_query, "Download failed: No songs found for that search.", failed_tracks
                )
            return

        succeeded, download_failures = download_with_retries(
            downloader, songs, audio_format, progress, on_song_succeeded=record_song_succeeded, copies=copies
        )
        for song, _ in succeeded:
            record_song_succeeded(song)
        failed_tracks += download_failures
        if not succeeded:
            # The card lists each failed song with its reason, so the job
            # message stays short instead of repeating spotDL's raw error.
            if failed_tracks:
                detail = "No song could be downloaded."
            else:
                detail = downloader.errors[0] if downloader.errors else "No files were downloaded."
            if download_state.try_claim_finish(unique_id):
                mark_failed(unique_id, search_query, f"Download failed: {detail[:150]}", failed_tracks)
            return

        if failed_tracks:
            summary = [
                f"{track['title']} ({track['reason']})"
                + (f": {track['error']}" if track.get('error') else "")
                for track in failed_tracks
            ]
            _logger().warning("%d tracks failed for %s: %s", len(failed_tracks), unique_id, summary)
            with open(os.path.join(download_folder, FAILED_TRACKS_FILE), 'w', encoding='utf-8') as handle:
                handle.write(failed_tracks_text(failed_tracks))

        check_cancelled(unique_id)
        publish_zip(unique_id, search_query, download_folder, failed_tracks)
    except (JobCancelled, asyncio.CancelledError):
        if download_state.is_timed_out(unique_id):
            reason = download_state.timeout_reason(unique_id) or TIMEOUT_IDLE
            _rescue_timed_out_spotdl(
                unique_id, search_query, download_folder, songs, failed_tracks,
                succeeded_ids, succeeded_urls, copies, reason,
            )
    except Exception as e:
        if download_state.is_timed_out(unique_id):
            reason = download_state.timeout_reason(unique_id) or TIMEOUT_IDLE
            _rescue_timed_out_spotdl(
                unique_id, search_query, download_folder, songs, failed_tracks,
                succeeded_ids, succeeded_urls, copies, reason,
            )
        elif not download_state.is_cancelled(unique_id):
            _logger().error(f"Unexpected error in run_spotdl for {unique_id} ({search_query}): {e}", exc_info=True)
            if download_state.try_claim_finish(unique_id):
                mark_failed(unique_id, search_query, f"An unexpected error occurred during spotdl processing: {e}")
    finally:
        cancellation.unregister(unique_id)
        try:
            timed_out = download_state.is_timed_out(unique_id)
            user_cancelled = download_state.is_cancelled(unique_id) and not timed_out
            if user_cancelled or timed_out:
                cancellation.kill_job_processes(unique_id)
            if downloader is not None and hasattr(downloader, 'shutdown_helpers'):
                downloader.shutdown_helpers()
            if downloader is not None and not downloader.loop.is_closed():
                downloader.loop.close()
            if os.path.exists(download_folder):
                shutil.rmtree(download_folder, ignore_errors=(user_cancelled or timed_out))
            if user_cancelled:
                finish_cancelled(unique_id)
        finally:
            download_state.unregister_worker(unique_id)
            start_promoted_jobs(download_state.release(unique_id))


def download_from_youtube(unique_id, url, output_format):
    download_state.register_worker(unique_id)
    download_folder = os.path.join(MUSIC_DIR, unique_id)
    os.makedirs(download_folder, exist_ok=True)
    eta = EtaEstimator()

    ydl_opts = {
        'format': 'bestaudio/best',
        'postprocessors': [
            {
                'key': 'FFmpegExtractAudio',
                'preferredcodec': output_format,
                'preferredquality': '320',
            },
            {
                'key': 'FFmpegMetadata',
                'add_metadata': True,
            },
            {
                'key': 'EmbedThumbnail',
            }
        ],
        'outtmpl': os.path.join(download_folder, '%(title)s.%(ext)s'),
        'writethumbnail': True,
        'postprocessor_args': [
            '-id3v2_version', '3',
        ],
        'progress_hooks': [lambda data: youtube_progress_hook(unique_id, data, eta)],
        'postprocessor_hooks': [lambda data: youtube_postprocessor_hook(unique_id, data)],
    }
    ydl_opts.update(ytdlp_python_opts())

    report_progress(unique_id, 0, 'Downloading', force=True)

    def rescue_youtube_timeout():
        reason = download_state.timeout_reason(unique_id) or TIMEOUT_IDLE
        cancellation.kill_job_processes(unique_id)
        _prune_incomplete_files(download_folder)
        if _count_audio_files(download_folder) > 0:
            partial_msg = timeout_message(reason, partial=True)
            _logger().warning(
                "YouTube download %s timed out (%s): rescuing %d finished file(s) into partial ZIP",
                unique_id, reason, _count_audio_files(download_folder),
            )
            publish_zip(
                unique_id, url, download_folder,
                partial_message=partial_msg, timeout_reason=reason, allow_timed_out=True,
            )
        elif download_state.try_claim_finish(unique_id, allow_timed_out=True):
            mark_failed(unique_id, url, timeout_message(reason, partial=False), timeout_reason=reason)

    try:
        with youtube_throttle.slot(is_cancelled=lambda: download_state.is_cancelled(unique_id)):
            current_delay = min(youtube_throttle.current_delay, max(ytdlp_sleep_requests(), 2.0))
            if current_delay > 0:
                ydl_opts['sleep_interval_requests'] = current_delay
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])
        youtube_throttle.record_success()

        _prune_incomplete_files(download_folder)
        check_cancelled(unique_id)
        publish_zip(unique_id, url, download_folder)

    except JobCancelled:
        if download_state.is_timed_out(unique_id):
            rescue_youtube_timeout()
    except Exception as e:
        if download_state.is_timed_out(unique_id):
            rescue_youtube_timeout()
        elif not download_state.is_cancelled(unique_id):
            reason = classify_error(describe_exception(e))
            if reason in ('bot_blocked', 'rate_limited'):
                youtube_throttle.record_block(reason)
            _logger().error(f"YouTubeDL error for {unique_id} processing {url}: {e}", exc_info=True)
            if download_state.try_claim_finish(unique_id):
                mark_failed(unique_id, url, f"YouTube download failed: {e}")
    finally:
        try:
            timed_out = download_state.is_timed_out(unique_id)
            user_cancelled = download_state.is_cancelled(unique_id) and not timed_out
            if user_cancelled or timed_out:
                cancellation.kill_job_processes(unique_id)
            if os.path.exists(download_folder):
                shutil.rmtree(download_folder, ignore_errors=(user_cancelled or timed_out))
            if user_cancelled:
                finish_cancelled(unique_id)
        finally:
            download_state.unregister_worker(unique_id)
            start_promoted_jobs(download_state.release(unique_id))


def youtube_progress_hook(unique_id, data, eta=None):
    check_cancelled(unique_id)
    info = data.get('info_dict') or {}
    publish_title(unique_id, info.get('playlist_title') or info.get('title'))
    status = data.get('status')
    if status == 'downloading':
        percent = youtube_download_percent(data)
        left = eta.update(percent / 90) if eta is not None else None
        details = {'eta_seconds': round_eta(left)} if left is not None else None
        report_progress(unique_id, percent, 'Downloading', details=details)
    elif status == 'finished':
        report_progress(unique_id, None, 'Converting')


def youtube_postprocessor_hook(unique_id, data):
    check_cancelled(unique_id)
    if data.get('status') != 'started':
        return
    name = data.get('postprocessor') or ''
    if 'FFmpegExtractAudio' in name:
        report_progress(unique_id, None, 'Converting')
    elif 'FFmpegMetadata' in name:
        report_progress(unique_id, None, 'Embedding metadata')


def check_storage_for_retry(music_dir, zip_path, song_count=1):
    """Return an English error message if retrying would exceed storage limits, else None."""
    try:
        max_mb = float(os.getenv('MAX_MUSIC_DIR_SIZE_MB', '0') or 0)
    except (TypeError, ValueError):
        max_mb = 0.0
    if max_mb > 0:
        max_bytes = max_mb * 1024 * 1024
        current_bytes = get_directory_size(music_dir)
        if current_bytes >= max_bytes:
            return "Storage limit for the music folder has been reached. Please try again later."

    try:
        free_bytes = shutil.disk_usage(music_dir).free
        zip_size = os.path.getsize(zip_path) if os.path.isfile(zip_path) else 0
    except OSError:
        return None

    needed = zip_size + max(MIN_RETRY_HEADROOM_BYTES, max(int(song_count), 1) * ESTIMATED_BYTES_PER_SONG)
    if free_bytes < needed:
        return "Not enough disk space available to retry failed songs."
    return None


def merge_retry_into_zip(zip_path, retry_folder, remaining_failed, title=None):
    """Atomically merge retried audio files and updated failed-songs.txt into ``zip_path``.

    Writes a complete new archive to a temporary file in the same directory and
    replaces ``zip_path`` with ``os.replace`` so any concurrent download of the
    previous ZIP continues cleanly until EOF.
    """
    music_dir = os.path.dirname(os.path.abspath(zip_path))
    base_name = os.path.basename(zip_path)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{base_name}.", suffix=".tmp", dir=music_dir)
    os.close(fd)

    try:
        with zipfile.ZipFile(zip_path, 'r') as old_zf, zipfile.ZipFile(tmp_path, 'w') as new_zf:
            preserved_comment = old_zf.comment
            used_names = set()

            for info in old_zf.infolist():
                if info.is_dir():
                    continue
                if info.filename == FAILED_TRACKS_FILE:
                    continue
                dst_info = zipfile.ZipInfo(filename=info.filename, date_time=info.date_time)
                dst_info.compress_type = _zip_compression_for(info.filename)
                dst_info.external_attr = info.external_attr
                with old_zf.open(info, 'r') as src, new_zf.open(dst_info, 'w') as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                used_names.add(info.filename.casefold())

            if os.path.isdir(retry_folder):
                for name in sorted(os.listdir(retry_folder)):
                    if name == FAILED_TRACKS_FILE:
                        continue
                    filepath = os.path.join(retry_folder, name)
                    if not os.path.isfile(filepath):
                        continue
                    arcname = name
                    if arcname.casefold() in used_names:
                        stem, ext = os.path.splitext(name)
                        suffix = 2
                        while arcname.casefold() in used_names:
                            arcname = f"{stem} ({suffix}){ext}"
                            suffix += 1
                    new_zf.write(filepath, arcname=arcname, compress_type=zipfile.ZIP_STORED)
                    used_names.add(arcname.casefold())

            if remaining_failed:
                new_zf.writestr(
                    FAILED_TRACKS_FILE,
                    failed_tracks_text(remaining_failed).encode('utf-8'),
                    compress_type=zipfile.ZIP_DEFLATED,
                )

            if preserved_comment:
                new_zf.comment = preserved_comment
            else:
                cleaned = clean_title(title)
                if cleaned:
                    new_zf.comment = cleaned.encode('utf-8')[:65535]

        with zipfile.ZipFile(tmp_path, 'r') as check_zf:
            files = [info for info in check_zf.infolist() if not info.is_dir()]
            if not files:
                raise ValueError("Updated archive is empty.")
            songs_saved = sum(1 for info in files if not info.filename.endswith('.txt'))

        # mkstemp creates files with mode 0600; make the archive world-readable
        # so the separate nginx container (running as non-root) can serve it via
        # X-Accel-Redirect.
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, zip_path)
        return songs_saved, os.path.getsize(zip_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def resolve_retry_songs(downloader, failed_tracks, on_track_checked=None, is_cancelled=None):
    """Resolve spotDL Song objects for ONLY the failed tracks of a job in parallel."""
    settings = downloader.settings
    total = len(failed_tracks)
    if total == 0:
        return [], []

    def check():
        if is_cancelled is not None and is_cancelled():
            raise JobCancelled()

    def resolve_one(idx, track):
        check()
        url = (track.get('url') or '').strip()
        query = url if spotify_kind(url) else (track.get('title') or '').strip()
        if not query:
            return idx, None, {
                'title': track.get('title') or 'Unknown song',
                'reason': 'metadata_failed',
                'url': track.get('url'),
                'error': 'Missing track title and URL.',
            }

        try:
            simple = get_simple_songs(
                [query],
                use_ytm_data=settings.get("ytm_data", False),
                playlist_numbering=settings.get("playlist_numbering", False),
                album_type=settings.get("album_type"),
                playlist_retain_track_cover=settings.get("playlist_retain_track_cover", False),
            )
        except Exception as exc:
            err_text = describe_exception(exc)
            reason = classify_error(err_text)
            return idx, None, {
                'title': track.get('title') or query,
                'reason': reason if reason != 'download_failed' else 'metadata_failed',
                'url': track.get('url'),
                'error': err_text,
            }

        if not simple:
            return idx, None, {
                'title': track.get('title') or query,
                'reason': 'not_found',
                'url': track.get('url'),
                'error': 'No matching track found on Spotify.',
            }

        song = simple[0]
        if not song_needs_reinit(song):
            return idx, song, None

        last_exc = None
        full_song = None
        for _attempt, delay in enumerate((0.0,) + METADATA_RETRY_DELAYS):
            check()
            if delay:
                _sleep(delay, is_cancelled)
            try:
                full_song = reinit_song(song)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc

        if full_song is None:
            fallback = playlist_song(song)
            if fallback is not None:
                full_song = fallback
            else:
                return idx, None, {
                    'title': track.get('title') or query,
                    'reason': 'metadata_failed',
                    'url': track.get('url') or getattr(song, 'url', None),
                    'error': describe_exception(last_exc) if last_exc else 'Metadata unavailable.',
                }

        return idx, full_song, None

    resolved_by_idx = {}
    failures_by_idx = {}
    workers = min(metadata_threads(), total)
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    try:
        futures = {
            executor.submit(resolve_one, idx, track): idx
            for idx, track in enumerate(failed_tracks)
        }
        for done, future in enumerate(concurrent.futures.as_completed(futures), start=1):
            check()
            idx, full_song, failure = future.result()
            if failure is not None:
                failures_by_idx[idx] = failure
            else:
                resolved_by_idx[idx] = full_song
            if on_track_checked is not None:
                on_track_checked(idx, done=done, total=total, failure=failure)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    resolved = [(idx, resolved_by_idx[idx]) for idx in sorted(resolved_by_idx)]
    failures = [(idx, failures_by_idx[idx]) for idx in sorted(failures_by_idx)]
    return resolved, failures


def notify_retry_complete(
    unique_id, failed_tracks=None, retry_summary=None, partial_message=None, timeout_reason=None
):
    failed_tracks = (failed_tracks or [])[:MAX_FAILED_TRACKS] or None
    download_state.finish_retry(
        unique_id,
        failed_tracks,
        retry_summary,
        partial_message=partial_message,
        timeout_reason=timeout_reason,
    )
    payload = {
        'unique_id': unique_id,
        'url': job_download_url(unique_id),
    }
    title = download_state.title(unique_id)
    if title:
        payload['title'] = title
    if failed_tracks:
        payload['failed_tracks'] = failed_tracks
    if retry_summary is not None:
        payload['retry_summary'] = retry_summary
    if partial_message:
        payload['partial'] = True
        payload['message'] = partial_message
    if timeout_reason:
        payload['timeout_reason'] = timeout_reason
    socketio.emit('download_complete', payload, namespace='/')


def run_retry_failed_tracks(unique_id, failed_tracks, audio_format, lyrics_format, output_format):
    """Retry only the failed tracks of a completed job and atomically update its ZIP."""
    download_state.register_worker(unique_id)
    zip_path = os.path.join(MUSIC_DIR, unique_id + ".zip")
    retry_folder = os.path.join(MUSIC_DIR, f"{unique_id}-retry")
    if os.path.exists(retry_folder):
        shutil.rmtree(retry_folder, ignore_errors=True)
    os.makedirs(retry_folder, exist_ok=True)

    original_failed = [dict(track) for track in failed_tracks]
    results_map = [
        {
            'title': track.get('title') or 'Unknown song',
            'url': track.get('url'),
            'status': 'pending',
        }
        for track in original_failed
    ]
    total_failed = len(original_failed)
    download_state.set_retry_results(unique_id, results_map)

    downloader = None
    succeeded_indices = set()
    copies = []
    claimed_finish = False
    threads = spotdl_threads()
    progress = RetryProgress(unique_id, total_failed=total_failed, workers=threads)

    def rescue_retry_timeout():
        reason = download_state.timeout_reason(unique_id) or TIMEOUT_IDLE
        cancellation.kill_job_processes(unique_id)
        if copies:
            collect_copies(copies, retry_folder)
        _prune_incomplete_files(retry_folder)
        if not download_state.try_claim_finish(unique_id, allow_timed_out=True):
            return

        detail = timeout_message(reason, partial=False, is_retry=True)
        remaining_failed = []
        for idx, track in enumerate(original_failed):
            if idx in succeeded_indices:
                continue
            entry = {
                'title': track.get('title') or 'Unknown song',
                'reason': 'timed_out',
                'url': track.get('url'),
                'error': detail,
            }
            remaining_failed.append(entry)
            if results_map[idx]['status'] == 'pending':
                results_map[idx] = {
                    'title': entry['title'],
                    'url': entry.get('url'),
                    'status': 'failed',
                    'reason': 'timed_out',
                    'error': detail,
                }

        audio_count = _count_audio_files(retry_folder)
        if audio_count > 0 and os.path.isfile(zip_path):
            partial_msg = timeout_message(reason, partial=True, is_retry=True)
            _logger().warning(
                "Retry %s timed out (%s): merging %d recovered song(s) into existing ZIP (%d still failed)",
                unique_id, reason, audio_count, len(remaining_failed),
            )
            title = download_state.title(unique_id) or read_zip_title(zip_path)
            songs_saved, zip_size = merge_retry_into_zip(
                zip_path, retry_folder, remaining_failed, title=title
            )
            history.finished(
                unique_id,
                'completed',
                message=partial_msg,
                size_bytes=zip_size,
                songs_saved=songs_saved,
                failed_tracks=remaining_failed,
            )
            notify_retry_complete(
                unique_id,
                remaining_failed,
                retry_summary={
                    'attempted': total_failed,
                    'succeeded': max(len(succeeded_indices), audio_count),
                    'failed': len(remaining_failed),
                    'results': results_map,
                    'error': partial_msg,
                    'partial': True,
                    'timeout_reason': reason,
                    'finished_at': time.time(),
                },
                partial_message=partial_msg,
                timeout_reason=reason,
            )
            return

        _logger().error("Retry %s timed out (%s) with 0 recovered songs", unique_id, reason)
        notify_retry_complete(
            unique_id,
            original_failed,
            retry_summary={
                'attempted': total_failed,
                'succeeded': 0,
                'failed': total_failed,
                'results': results_map,
                'error': detail,
                'timeout_reason': reason,
                'finished_at': time.time(),
            },
            timeout_reason=reason,
        )

    try:
        check_cancelled(unique_id)
        if not os.path.isfile(zip_path):
            notify_retry_complete(
                unique_id,
                original_failed,
                retry_summary={
                    'attempted': total_failed,
                    'succeeded': 0,
                    'failed': total_failed,
                    'results': results_map,
                    'error': 'This download has already been cleaned up or has expired.',
                    'finished_at': time.time(),
                },
            )
            return

        storage_error = check_storage_for_retry(MUSIC_DIR, zip_path, total_failed)
        if storage_error:
            notify_retry_complete(
                unique_id,
                original_failed,
                retry_summary={
                    'attempted': total_failed,
                    'succeeded': 0,
                    'failed': total_failed,
                    'results': results_map,
                    'error': storage_error,
                    'finished_at': time.time(),
                },
            )
            return

        progress.resolving(0, total_failed)
        ensure_spotify_client()
        downloader = Downloader(settings={
            "audio_providers": [audio_format],
            "lyrics_providers": _spotdl_lyrics_providers(lyrics_format),
            "format": output_format,
            "output": os.path.join(retry_folder, "{artists} - {title}.{output-ext}"),
            "threads": threads,
            "bitrate": _spotdl_bitrate(output_format),
            "simple_tui": True,
            "yt_dlp_args": ytdlp_cli_args(),
        })
        if hasattr(downloader, '_is_cancelled'):
            downloader._is_cancelled = lambda: download_state.is_cancelled(unique_id)
        cancellation.register(unique_id, cancellation.loop_stopper(downloader.loop))
        check_cancelled(unique_id)

        def on_track_checked(idx, done, total, failure=None):
            if failure is not None:
                results_map[idx] = {
                    'title': failure['title'],
                    'url': failure.get('url'),
                    'status': 'failed',
                    'reason': failure['reason'],
                    **({'error': failure['error']} if failure.get('error') else {}),
                }
                download_state.set_retry_results(unique_id, results_map)
            progress.resolving(done, total)

        resolved_pairs, metadata_failures = resolve_retry_songs(
            downloader,
            original_failed,
            on_track_checked=on_track_checked,
            is_cancelled=lambda: download_state.is_cancelled(unique_id),
        )

        songs_to_download = [song for _, song in resolved_pairs]
        idx_by_song_id = {id(song): idx for idx, song in resolved_pairs}
        indices_by_url = collections.defaultdict(list)
        for idx, song in resolved_pairs:
            url = getattr(song, 'url', None)
            if url:
                indices_by_url[url].append(idx)

        results_lock = threading.Lock()

        def mark_song_succeeded(song):
            with results_lock:
                idx = idx_by_song_id.get(id(song))
                if idx is None:
                    url = getattr(song, 'url', None)
                    for candidate_idx in indices_by_url.get(url, ()):
                        if candidate_idx not in succeeded_indices:
                            idx = candidate_idx
                            break
                if idx is None or idx in succeeded_indices:
                    return
                succeeded_indices.add(idx)
                results_map[idx] = {
                    'title': results_map[idx]['title'],
                    'url': results_map[idx].get('url'),
                    'status': 'succeeded',
                }
                download_state.set_retry_results(unique_id, results_map)
                done_count = len(succeeded_indices)
            report_progress(unique_id, None, 'Retrying', force=True, details={
                'songs_done': done_count,
                'songs_total': total_failed,
            })

        download_failures = []
        if songs_to_download:
            succeeded_pairs, download_failures = download_with_retries(
                downloader,
                songs_to_download,
                audio_format,
                progress,
                on_song_succeeded=mark_song_succeeded,
                copies=copies,
            )
            for song, _ in succeeded_pairs:
                mark_song_succeeded(song)

        check_cancelled(unique_id)

        # Match remaining download failures back to their original indices.
        failure_by_idx = dict(metadata_failures)
        unmatched_failures = list(download_failures)
        for idx, song in resolved_pairs:
            if idx in succeeded_indices:
                continue
            song_url = getattr(song, 'url', None)
            matched = None
            for pos, entry in enumerate(unmatched_failures):
                if song_url and entry.get('url') == song_url:
                    matched = unmatched_failures.pop(pos)
                    break
            if matched is None and unmatched_failures:
                matched = unmatched_failures.pop(0)
            if matched is None:
                matched = {
                    'title': original_failed[idx].get('title') or 'Unknown song',
                    'reason': 'download_failed',
                    'url': original_failed[idx].get('url'),
                }
            failure_by_idx[idx] = matched
            results_map[idx] = {
                'title': matched['title'],
                'url': matched.get('url'),
                'status': 'failed',
                'reason': matched['reason'],
                **({'error': matched['error']} if matched.get('error') else {}),
            }

        remaining_failed = [failure_by_idx[idx] for idx in sorted(failure_by_idx)]
        download_state.set_retry_results(unique_id, results_map)

        storage_error = check_storage_for_retry(MUSIC_DIR, zip_path, max(1, len(succeeded_indices)))
        if storage_error:
            notify_retry_complete(
                unique_id,
                original_failed,
                retry_summary={
                    'attempted': total_failed,
                    'succeeded': 0,
                    'failed': total_failed,
                    'results': results_map,
                    'error': storage_error,
                    'finished_at': time.time(),
                },
            )
            return

        report_progress(unique_id, 95, 'Packaging', force=True, details={
            'songs_done': len(succeeded_indices),
            'songs_total': total_failed,
        })
        check_cancelled(unique_id)
        if not download_state.try_claim_finish(unique_id):
            return
        claimed_finish = True

        title = download_state.title(unique_id) or read_zip_title(zip_path)
        songs_saved, zip_size = merge_retry_into_zip(
            zip_path, retry_folder, remaining_failed, title=title
        )
        history.finished(
            unique_id,
            'completed',
            size_bytes=zip_size,
            songs_saved=songs_saved,
            failed_tracks=remaining_failed,
        )
        retry_summary = {
            'attempted': total_failed,
            'succeeded': len(succeeded_indices),
            'failed': len(remaining_failed),
            'results': results_map,
            'finished_at': time.time(),
        }
        notify_retry_complete(unique_id, remaining_failed, retry_summary=retry_summary)
    except (JobCancelled, asyncio.CancelledError):
        if download_state.is_timed_out(unique_id):
            rescue_retry_timeout()
    except Exception as e:
        if download_state.is_timed_out(unique_id):
            rescue_retry_timeout()
        elif not download_state.is_cancelled(unique_id):
            _logger().error("Unexpected error retrying failed songs for %s: %s", unique_id, e, exc_info=True)
            if isinstance(e, OSError) and e.errno == errno.ENOSPC:
                error_text = "Not enough disk space available to retry failed songs."
            else:
                error_text = f"Retry failed: {e}"[:180]
            if claimed_finish or download_state.try_claim_finish(unique_id):
                notify_retry_complete(
                    unique_id,
                    original_failed,
                    retry_summary={
                        'attempted': total_failed,
                        'succeeded': 0,
                        'failed': total_failed,
                        'results': results_map,
                        'error': error_text,
                        'finished_at': time.time(),
                    },
                )
    finally:
        cancellation.unregister(unique_id)
        try:
            timed_out = download_state.is_timed_out(unique_id)
            user_cancelled = download_state.is_cancelled(unique_id) and not timed_out
            if user_cancelled or timed_out:
                cancellation.kill_job_processes(unique_id)
            if downloader is not None and hasattr(downloader, 'shutdown_helpers'):
                downloader.shutdown_helpers()
            if downloader is not None and not downloader.loop.is_closed():
                downloader.loop.close()
            if os.path.exists(retry_folder):
                shutil.rmtree(retry_folder, ignore_errors=True)
            if user_cancelled:
                # Never delete the existing completed ZIP when cancelling a retry.
                notify_retry_complete(unique_id, original_failed, retry_summary=None)
        finally:
            download_state.unregister_worker(unique_id)
            start_promoted_jobs(download_state.release(unique_id))


def emit_queue_update():
    socketio.emit('queue_update', {
        'queue': download_state.queue_snapshot(),
    }, namespace='/')


def start_download_job(job, from_queue=False):
    unique_id = job['unique_id']
    if job.get('is_retry'):
        if from_queue:
            socketio.emit('download_started', {
                'unique_id': unique_id,
                'retrying': True,
            }, namespace='/')
        socketio.start_background_task(
            run_retry_failed_tracks,
            unique_id,
            job['failed_tracks'],
            job['audio_format'],
            job['lyrics_format'],
            job['output_format'],
        )
        return
    history.started(unique_id)
    if from_queue:
        socketio.emit('download_started', {
            'unique_id': unique_id,
        }, namespace='/')
    if job.get('is_youtube'):
        socketio.start_background_task(
            download_from_youtube, unique_id, job['search_query'], job['output_format']
        )
        return
    socketio.start_background_task(
        run_spotdl,
        unique_id,
        job['search_query'],
        job['audio_format'],
        job['lyrics_format'],
        job['output_format'],
    )


def start_promoted_jobs(jobs):
    for job in jobs:
        start_download_job(job, from_queue=True)
    if jobs:
        emit_queue_update()


def expire_download_state():
    timed_out, promoted = download_state.expire_stale()
    for unique_id in timed_out:
        reason = download_state.timeout_reason(unique_id) or TIMEOUT_IDLE
        killed = cancellation.stop(unique_id)
        if download_state.is_pending(unique_id):
            _logger().warning(
                "Download %s timed out (%s); signalling worker to stop and rescue partial results (stopped processes: %s)",
                unique_id,
                reason,
                killed or 'none',
            )
            continue

        if not download_state.try_claim_finish(unique_id, allow_timed_out=True):
            continue

        _logger().error(
            "Download %s timed out (%s) and released its concurrency slot (stopped processes: %s)",
            unique_id,
            reason,
            killed or 'none',
        )
        if download_state.pop_timed_out_retry(unique_id):
            payload = {
                'unique_id': unique_id,
                'url': job_download_url(unique_id),
                'retry_summary': download_state.retry_summary(unique_id),
                'timeout_reason': reason,
            }
            title = download_state.title(unique_id)
            if title:
                payload['title'] = title
            failed_tracks = download_state.failed_tracks(unique_id)
            if failed_tracks:
                payload['failed_tracks'] = failed_tracks
            socketio.emit('download_complete', payload, namespace='/')
            continue

        msg = timeout_message(reason, partial=False, is_retry=False)
        history.finished(unique_id, 'failed', message=msg)
        socketio.emit('download_failed', {
            'unique_id': unique_id,
            'message': msg,
            'timeout_reason': reason,
            'zip_url': None,
        }, namespace='/')
    start_promoted_jobs(promoted)
