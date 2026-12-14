"""Tests for Stage 1, 2, and 3 playlist performance & AIMD throttling changes."""
import concurrent.futures
import os
import threading
import time
import types
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import downloads, spotify_cache
from app.cancellation import JobCancelled
from app.config import (
    MUSIC_DIR,
    lyrics_timeout_seconds,
    max_concurrent_youtube_downloads,
    metadata_threads,
    nginx_accel_redirect_prefix,
    soundcloud_album_lookup_limit,
    spotdl_threads,
    youtube_throttle_max_delay,
    youtube_throttle_recovery_seconds,
    youtube_throttle_recovery_successes,
    ytdlp_sleep_requests,
)
from app.providers import (
    AppDownloader,
    FastSoundCloud,
    FastYouTube,
    FastYouTubeMusic,
    parse_view_count,
    select_best_result_no_network,
)
from app.retries import FAILED_TRACKS_FILE, should_skip_provider_for_reason
from app.titles import read_zip_title
from app.validation import validate_format_options
from app.youtube_throttle import YouTubeThrottle, is_youtube_target, youtube_throttle
from tests.test_retries import FakeDownloader, FakeSong


# --- Stage 1: nginx X-Accel-Redirect, ZIP_STORED, Spotify cache, no duplicate reinit ---


def test_download_zip_uses_x_accel_redirect_when_configured(client, monkeypatch):
    unique_id = str(uuid.uuid4())
    music_dir = Path(os.environ["MUSIC_DIR"])
    music_dir.mkdir(parents=True, exist_ok=True)
    zip_path = music_dir / f"{unique_id}.zip"
    downloads.create_job_zip(str(zip_path), str(music_dir), title="Fast Mix")
    # Ensure the zip has a file inside
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("song.mp3", b"audio-bytes")
        zf.comment = b"Fast Mix"

    try:
        monkeypatch.setenv("NGINX_ACCEL_REDIRECT_PREFIX", "/_internal_music")
        res = client.get(f"/api/download/{unique_id}")
        assert res.status_code == 200
        assert res.data == b""
        assert res.headers["X-Accel-Redirect"] == f"/_internal_music/{unique_id}.zip"
        assert res.headers["Content-Disposition"] == 'attachment; filename="Fast Mix.zip"'
        assert res.mimetype == "application/zip"

        # Without the prefix, Flask falls back to send_file directly.
        monkeypatch.delenv("NGINX_ACCEL_REDIRECT_PREFIX", raising=False)
        direct = client.get(f"/api/download/{unique_id}")
        assert direct.status_code == 200
        assert "X-Accel-Redirect" not in direct.headers
        assert len(direct.data) > 0
        direct.close()
    finally:
        zip_path.unlink(missing_ok=True)


def test_create_job_zip_uses_stored_for_audio_and_deflated_for_text(tmp_path):
    folder = tmp_path / "job"
    folder.mkdir()
    (folder / "Artist - Track.mp3").write_bytes(b"mp3-audio-payload" * 50)
    (folder / FAILED_TRACKS_FILE).write_text("These 1 songs could not be downloaded:\n", encoding="utf-8")

    zip_path = tmp_path / "job.zip"
    downloads.create_job_zip(str(zip_path), str(folder), title="Playlist 🎵")

    assert read_zip_title(str(zip_path)) == "Playlist 🎵"
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = {info.filename: info for info in zf.infolist()}
        assert infos["Artist - Track.mp3"].compress_type == zipfile.ZIP_STORED
        assert infos[FAILED_TRACKS_FILE].compress_type == zipfile.ZIP_DEFLATED


def test_merge_retry_into_zip_stores_existing_deflated_audio_as_zip_stored(tmp_path):
    zip_path = tmp_path / "legacy.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Old - Song.mp3", b"old-audio-bytes")
        zf.writestr(FAILED_TRACKS_FILE, "old failure\n")

    retry_dir = tmp_path / "retry"
    retry_dir.mkdir()
    (retry_dir / "New - Song.mp3").write_bytes(b"new-audio-bytes")

    saved, _ = downloads.merge_retry_into_zip(
        str(zip_path),
        str(retry_dir),
        remaining_failed=[{"title": "Still - Bad", "reason": "not_found", "url": None}],
        title="Merged",
    )
    assert saved == 2
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = {info.filename: info for info in zf.infolist()}
        assert infos["Old - Song.mp3"].compress_type == zipfile.ZIP_STORED
        assert infos["New - Song.mp3"].compress_type == zipfile.ZIP_STORED
        assert infos[FAILED_TRACKS_FILE].compress_type == zipfile.ZIP_DEFLATED


def test_search_songs_skips_duplicate_reinit_for_complete_track(monkeypatch):
    complete_song = SimpleNamespace(
        name="Never Gonna Give You Up",
        artists=["Rick Astley"],
        artist="Rick Astley",
        album_name="Whenever You Need Somebody",
        album_id="album123",
        album_artist="Rick Astley",
        genres=["pop"],
        disc_count=1,
        tracks_count=10,
        track_number=1,
        url="https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT",
        display_name="Rick Astley - Never Gonna Give You Up",
        list_name=None,
    )
    assert downloads.song_needs_reinit(complete_song) is False

    reinit_calls = []
    monkeypatch.setattr(downloads, "get_simple_songs", lambda query, **kw: [complete_song])
    monkeypatch.setattr(downloads, "reinit_song", lambda s: reinit_calls.append(s) or s)

    class DummyDownloader:
        settings = {
            "ytm_data": False,
            "playlist_numbering": False,
            "album_type": None,
            "playlist_retain_track_cover": False,
        }

    resolved_ticks = []
    songs, failed = downloads.search_songs(
        DummyDownloader(),
        "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT",
        lambda done, total: resolved_ticks.append((done, total)),
    )
    assert songs == [complete_song]
    assert failed == []
    assert reinit_calls == []
    assert resolved_ticks == [(0, 1), (1, 1)]


def test_resolve_retry_songs_runs_in_parallel_and_skips_reinit_when_complete(monkeypatch):
    monkeypatch.setenv("METADATA_THREADS", "3")
    lock = threading.Lock()
    active = {"now": 0, "max": 0}
    reinit_calls = []

    def fake_get_simple(queries, **kw):
        with lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        time.sleep(0.04)
        with lock:
            active["now"] -= 1
        q = queries[0]
        return [SimpleNamespace(
            name=f"Track {q}",
            artists=["Artist"],
            artist="Artist",
            album_name="Album",
            album_id="alb1",
            album_artist="Artist",
            genres=["pop"],
            disc_count=1,
            tracks_count=10,
            track_number=1,
            url=q,
            display_name=f"Artist - Track {q}",
        )]

    monkeypatch.setattr(downloads, "get_simple_songs", fake_get_simple)
    monkeypatch.setattr(downloads, "reinit_song", lambda s: reinit_calls.append(s) or s)

    tracks = [
        {"title": f"Artist - Song {i}", "url": f"https://open.spotify.com/track/id{i}", "reason": "download_failed"}
        for i in range(6)
    ]
    resolved, failures = downloads.resolve_retry_songs(SimpleNamespace(settings={}), tracks)
    assert failures == []
    assert [idx for idx, _ in resolved] == [0, 1, 2, 3, 4, 5]
    assert reinit_calls == []
    assert active["max"] >= 2


def test_spotify_cache_shares_hashes_tokens_and_ttl_metadata():
    spotify_cache.install_spotify_cache()
    spotify_cache.clear_spotify_cache()

    from spotapi.client import BaseClient
    from spotapi.types.alias import _Undefined

    # Populate shared state via helper functions
    dummy = SimpleNamespace(
        js_pack="https://open.spotifycdn.com/web-player.js",
        client_version="1.2.3",
        raw_hashes='"getTrack","query","abc123"',
        access_token="tok-1",
        access_token_expires_at_ms=(time.time() + 3600) * 1000,
        client_id="cid-1",
        device_id="dev-1",
        client_token="ctok-1",
        _REFRESH_SKEW_MS=30_000,
    )
    spotify_cache._store_hashes(dummy, _Undefined)
    spotify_cache._store_auth(dummy, _Undefined)

    # A brand new BaseClient must hydrate immediately from the shared cache.
    class FakeTLS:
        impersonate = "chrome120"
        auto_retries = 4

        def __init__(self):
            self.headers = {}

    bc = BaseClient(FakeTLS())
    assert bc.raw_hashes == '"getTrack","query","abc123"'
    assert bc.access_token == "tok-1"
    assert bc.client_token == "ctok-1"
    assert bc.part_hash("getTrack") == "abc123"

    # TTL cache returns deep copies so callers cannot mutate cached dicts.
    cache = spotify_cache._TTLCache(maxsize=2)
    cache.set("a1", {"name": "Artist", "genres": ["rock"]}, ttl=60.0)
    first = cache.get("a1", ttl=60.0)
    first["genres"].append("mutated")
    assert cache.get("a1", ttl=60.0)["genres"] == ["rock"]
    spotify_cache.clear_spotify_cache()


# --- Stage 2: FastYouTubeMusic, FastYouTube, FastSoundCloud, bot_blocked, lyrics, opus ---


@pytest.mark.parametrize("raw,expected", [
    ("3,7\xa0Mrd.", 3_700_000_000),
    ("887\xa0Mio.", 887_000_000),
    ("12,5 Tsd. Wiedergaben", 12_500),
    ("185.711\xa0Wiedergaben", 185_711),
    ("1.2B views", 1_200_000_000),
    ("45.5K", 45_500),
    ("1,234,567", 1_234_567),
    (9001, 9001),
    ("", None),
    (None, None),
])
def test_parse_view_count_handles_german_and_english_formats(raw, expected):
    assert parse_view_count(raw) == expected


def test_fast_ytmusic_parses_views_and_never_calls_ytdlp_get_views():
    from spotdl.types.result import Result

    r_low = Result(
        source="YouTubeMusic", url="https://music.youtube.com/watch?v=low",
        verified=True, name="Song", duration=200, author="Artist", result_id="low", views=10_000,
    )
    r_high = Result(
        source="YouTubeMusic", url="https://music.youtube.com/watch?v=high",
        verified=True, name="Song", duration=200, author="Artist", result_id="high", views=50_000_000,
    )
    chosen, _ = select_best_result_no_network({r_low: 90.0, r_high: 88.0})
    assert chosen.result_id == "high"

    # When views are missing, return highest-scoring candidate (not the last one!)
    r_top = Result(
        source="YouTubeMusic", url="https://music.youtube.com/watch?v=top",
        verified=True, name="Song", duration=200, author="Artist", result_id="top", views=None,
    )
    r_second = Result(
        source="YouTubeMusic", url="https://music.youtube.com/watch?v=second",
        verified=True, name="Song", duration=200, author="Artist", result_id="second", views=None,
    )
    chosen_no_views, score = select_best_result_no_network({r_top: 95.0, r_second: 89.0})
    assert chosen_no_views.result_id == "top"
    assert score == 95.0

    # FastYouTubeMusic.get_results parses ytmusicapi view strings directly.
    provider = object.__new__(FastYouTubeMusic)
    provider.client = SimpleNamespace(
        search=lambda term, **kw: [
            {
                "videoId": "abc123",
                "resultType": "song",
                "title": "Blinding Lights",
                "duration": "3:20",
                "views": "3,7\xa0Mrd.",
                "artists": [{"name": "The Weeknd", "id": "1"}, {"name": "185.711\xa0Wiedergaben", "id": None}],
                "album": {"name": "After Hours"},
                "isExplicit": False,
            }
        ]
    )
    results = provider.get_results("the weeknd - blinding lights")
    assert len(results) == 1
    assert results[0].views == 3_700_000_000
    assert results[0].artists == ("The Weeknd",)
    assert provider.get_views("https://music.youtube.com/watch?v=abc123") == 0


def test_fast_youtube_uses_extract_flat(monkeypatch):
    captured = {}

    class FakeYDL:
        def __init__(self, opts):
            captured["opts"] = dict(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, query, download=False):
            captured["query"] = query
            captured["download"] = download
            return {
                "entries": [
                    {
                        "id": "vid1",
                        "title": "Artist - Song",
                        "duration": 210,
                        "channel": "Artist Topic",
                        "view_count": 123456,
                    }
                ]
            }

    monkeypatch.setattr("app.providers.YoutubeDL", FakeYDL)
    provider = object.__new__(FastYouTube)
    provider.audio_handler = SimpleNamespace(params={"quiet": True})

    results = provider.get_results("Artist - Song")
    assert captured["opts"]["extract_flat"] == "in_playlist"
    assert captured["opts"]["skip_download"] is True
    assert captured["download"] is False
    assert captured["query"] == "ytsearch10:Artist - Song"
    assert len(results) == 1
    assert results[0].result_id == "vid1"
    assert results[0].author == "Artist Topic"
    assert results[0].views == 123456


def test_fast_soundcloud_skips_album_lookups_by_default(monkeypatch):
    from soundcloud.resource.track import Track

    monkeypatch.setenv("SOUNDCLOUD_ALBUM_LOOKUP_LIMIT", "0")
    album_calls = []

    def make_track(tid):
        t = object.__new__(Track)
        t.id = tid
        t.title = f"Track {tid}"
        t.permalink_url = f"https://soundcloud.com/a/t{tid}"
        t.full_duration = 180_000
        t.playback_count = 5000
        t.user = SimpleNamespace(username="Artist", verified=True)
        t.media = SimpleNamespace(transcodings=[SimpleNamespace(url="https://api-v2.soundcloud.com/stream/1")])
        return t

    provider = object.__new__(FastSoundCloud)
    provider.client = SimpleNamespace(
        search=lambda q: iter([make_track(1), make_track(2)]),
        get_track_albums=lambda tid: album_calls.append(tid) or iter([]),
    )
    results = provider.get_results("Artist - Song")
    assert len(results) == 2
    assert album_calls == []

    # Respects explicit limit > 0
    monkeypatch.setenv("SOUNDCLOUD_ALBUM_LOOKUP_LIMIT", "1")
    provider.get_results("Artist - Song")
    assert album_calls == [1]


def test_bot_blocked_song_skips_youtube_retries_and_goes_to_soundcloud(monkeypatch):
    monkeypatch.setattr(downloads.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(downloads, "use_provider", lambda d, name: d.settings.update(audio_providers=[name]))
    monkeypatch.setenv("RETRY_DELAY_SECONDS", "0")
    monkeypatch.delenv("AUDIO_PROVIDER_FALLBACKS", raising=False)

    assert should_skip_provider_for_reason("youtube-music", "bot_blocked") is True
    assert should_skip_provider_for_reason("youtube", "bot_blocked") is True
    assert should_skip_provider_for_reason("soundcloud", "bot_blocked") is False
    assert should_skip_provider_for_reason("youtube", "not_found") is False

    downloader = FakeDownloader(
        "youtube-music",
        {"blocked": "soundcloud"},
        error="AudioProviderError: ERROR: [youtube] xyz: Sign in to confirm you're not a bot.",
    )
    progress = downloads.SpotdlProgress("job-bb")
    succeeded, failures = downloads.download_with_retries(
        downloader, [FakeSong("blocked")], "youtube-music", progress
    )
    assert len(succeeded) == 1
    assert failures == []
    # Went straight from primary youtube-music to soundcloud (skipped youtube-music retry AND youtube fallback!)
    assert [provider for provider, _ in downloader.calls] == ["youtube-music", "soundcloud"]
    downloads.download_state.release("job-bb")


def test_lyrics_none_and_opus_stream_copy_settings(client):
    assert validate_format_options("youtube-music", "none", "mp3") is True
    assert validate_format_options("youtube-music", "", "mp3") is True
    assert validate_format_options("youtube-music", None, "mp3") is True
    assert validate_format_options("youtube-music", "invalid-provider", "mp3") is False

    assert downloads._spotdl_lyrics_providers("none") == []
    assert downloads._spotdl_lyrics_providers("") == []
    assert downloads._spotdl_lyrics_providers("musixmatch") == ["musixmatch"]

    assert downloads._spotdl_bitrate("opus") == "disable"
    assert downloads._spotdl_bitrate("mp3") == "auto"
    assert downloads._spotdl_bitrate("m4a") == "auto"

    res = client.post("/api/search", json={
        "search_query": "Test Song",
        "audio_format": "youtube-music",
        "lyrics_format": "none",
        "output_format": "opus",
    })
    assert res.status_code == 202


def test_app_downloader_runs_lyrics_non_blocking_and_deduplicates(monkeypatch):
    calls = []

    class SlowLyricsProvider:
        name = "SlowLyrics"

        def get_lyrics(self, name, artists):
            calls.append(name)
            time.sleep(0.05)
            return "Hello lyrics"

    dl = object.__new__(AppDownloader)
    dl.lyrics_providers = [SlowLyricsProvider()]
    dl._lyrics_attempted = set()
    dl._lyrics_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        song = FakeSong("lyric-1")
        song.lyrics = None

        t0 = time.monotonic()
        # search_lyrics returns immediately (non-blocking)
        assert dl.search_lyrics(song) is None
        assert time.monotonic() - t0 < 0.04

        # Second call (e.g. retry round) does not start another lookup
        assert dl.search_lyrics(song) is None

        from app.providers import _await_pending_lyrics
        _await_pending_lyrics(song)
        assert song.lyrics == "Hello lyrics"
        assert calls == ["Lyric-1"]
    finally:
        dl.shutdown_helpers()


# --- Stage 3: Global YouTube Semaphore + AIMD Adaptive Throttling ---


def test_aimd_tightens_on_block_and_respects_bounds():
    now = {"t": 100.0}
    throttle = YouTubeThrottle(
        base_concurrency=4,
        base_delay=1.0,
        max_delay=30.0,
        recovery_successes=3,
        recovery_seconds=60.0,
        clock=lambda: now["t"],
        wall_clock=lambda: 1700000000.0 + now["t"],
        sleep_fn=lambda s: None,
    )
    assert throttle.current_concurrency == 4
    assert throttle.current_delay == 1.0
    assert throttle.status()["throttled"] is False

    # Block 1: delay 1 -> 2, concurrency 4 -> 2
    st = throttle.record_block("bot_blocked")
    assert st["throttled"] is True
    assert st["current_delay_seconds"] == 2.0
    assert st["current_concurrency"] == 2
    assert st["total_blocks"] == 1

    # Block 2: delay 2 -> 4, concurrency 2 -> 1
    st = throttle.record_block("rate_limited")
    assert st["current_delay_seconds"] == 4.0
    assert st["current_concurrency"] == 1

    # Repeated blocks cap at max_delay=30 and concurrency floor=1
    for _ in range(5):
        st = throttle.record_block("bot_blocked")
    assert st["current_delay_seconds"] == 30.0
    assert st["current_concurrency"] == 1


def test_aimd_relaxes_after_consecutive_successes_and_after_recovery_time():
    now = {"t": 100.0}
    throttle = YouTubeThrottle(
        base_concurrency=4,
        base_delay=1.0,
        max_delay=30.0,
        recovery_successes=3,
        recovery_seconds=60.0,
        clock=lambda: now["t"],
        wall_clock=lambda: 1700000000.0 + now["t"],
        sleep_fn=lambda s: None,
    )

    throttle.record_block("bot_blocked")  # delay=2, conc=2
    throttle.record_block("bot_blocked")  # delay=4, conc=1

    # 2 successes are not enough yet
    throttle.record_success()
    throttle.record_success()
    assert throttle.current_delay == 4.0
    assert throttle.current_concurrency == 1

    # 3rd consecutive success relaxes one step: delay 4 -> 2, conc 1 -> 2
    st = throttle.record_success()
    assert st["current_delay_seconds"] == 2.0
    assert st["current_concurrency"] == 2
    assert st["consecutive_successes"] == 0

    # Time-based recovery after 120s without a block steps back twice -> back to base!
    now["t"] += 125.0
    st = throttle.status()
    assert st["current_delay_seconds"] == 1.0
    assert st["current_concurrency"] == 4
    assert st["throttled"] is False


def test_global_youtube_semaphore_bounds_concurrency_and_supports_cancel():
    throttle = YouTubeThrottle(
        base_concurrency=2,
        base_delay=0.0,
        max_delay=10.0,
        recovery_successes=5,
        recovery_seconds=60.0,
    )
    lock = threading.Lock()
    stats = {"now": 0, "max": 0}

    def worker():
        with throttle.slot():
            with lock:
                stats["now"] += 1
                stats["max"] = max(stats["max"], stats["now"])
            time.sleep(0.05)
            with lock:
                stats["now"] -= 1

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert stats["max"] == 2

    # Cancelled thread waiting on a full slot raises JobCancelled promptly.
    throttle_one = YouTubeThrottle(base_concurrency=1, base_delay=0.0, max_delay=10.0)
    cancelled = {"flag": False}
    errors = []

    def waiter():
        try:
            with throttle_one.slot(is_cancelled=lambda: cancelled["flag"]):
                pass
        except JobCancelled as exc:
            errors.append(exc)

    with throttle_one.slot():
        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.05)
        cancelled["flag"] = True
        t.join(timeout=2.0)
    assert len(errors) == 1


def test_is_youtube_target_and_new_config_defaults():
    assert is_youtube_target("https://music.youtube.com/watch?v=abc") is True
    assert is_youtube_target("https://www.youtube.com/watch?v=abc") is True
    assert is_youtube_target("https://youtu.be/abc") is True
    assert is_youtube_target("ytsearch10:test") is True
    assert is_youtube_target("https://soundcloud.com/artist/track") is False

    # Verify defaults (including YTDLP_SLEEP_REQUESTS untouched at 1.0)
    assert spotdl_threads({}) == 4
    assert metadata_threads({}) == 4
    assert max_concurrent_youtube_downloads({}) == 4
    assert ytdlp_sleep_requests({}) == 1.0
    assert youtube_throttle_max_delay({}) == 30.0
    assert youtube_throttle_recovery_successes({}) == 5
    assert youtube_throttle_recovery_seconds({}) == 120.0
    assert soundcloud_album_lookup_limit({}) == 0
    assert lyrics_timeout_seconds({}) == 5.0
    assert nginx_accel_redirect_prefix({}) == ""
    assert nginx_accel_redirect_prefix({"NGINX_ACCEL_REDIRECT_PREFIX": "_internal_music/"}) == "/_internal_music"


def test_admin_overview_includes_youtube_throttle_status(client):
    youtube_throttle.reset_from_env({})
    assert client.post("/api/admin/login", json={"password": os.environ["ADMIN_PASSWORD"]}).status_code == 200
    body = client.get("/api/admin/overview").get_json()
    yt = body["health"]["youtube_throttle"]
    assert yt["throttled"] is False
    assert yt["base_concurrency"] == yt["current_concurrency"]
    assert yt["base_delay_seconds"] == yt["current_delay_seconds"]
