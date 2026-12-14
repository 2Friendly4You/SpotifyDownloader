"""Tests for progress-based idle timeouts, max-runtime hardlimits, partial-ZIP rescue, and race-free shutdown."""
import os
import shutil
import threading
import time
import uuid
import zipfile
from pathlib import Path

import pytest

from app import cancellation, downloads, history
from app.cancellation import JobCancelled
from app.config import (
    MUSIC_DIR,
    job_idle_timeout_seconds,
    job_max_runtime_seconds,
    job_timeout_grace_seconds,
)
from app.retries import FAILED_TRACKS_FILE, read_zip_failed_tracks
from app.state import (
    TIMEOUT_IDLE,
    TIMEOUT_MAX_RUNTIME,
    DownloadState,
    download_state,
    timeout_message,
)
from app.youtube_throttle import YouTubeThrottle
from tests.test_retries import FakeDownloader, FakeSong


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    events = []
    monkeypatch.setattr(downloads.socketio, "emit", lambda name, data, namespace=None: events.append((name, data)))
    monkeypatch.setattr(downloads, "use_provider", lambda d, name: d.settings.update(audio_providers=[name]))
    monkeypatch.setattr(downloads, "ensure_spotify_client", lambda: None)
    monkeypatch.setattr(cancellation, "kill_job_processes", lambda unique_id: [])
    monkeypatch.setenv("RETRY_DELAY_SECONDS", "0")
    monkeypatch.delenv("JOB_IDLE_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("JOB_MAX_RUNTIME_SECONDS", raising=False)
    monkeypatch.delenv("JOB_TIMEOUT_GRACE_SECONDS", raising=False)
    monkeypatch.delenv("PENDING_TTL_SECONDS", raising=False)
    history.reset_for_tests()
    os.makedirs(MUSIC_DIR, exist_ok=True)
    for item in Path(MUSIC_DIR).iterdir():
        shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink(missing_ok=True)
    yield events
    for item in Path(MUSIC_DIR).iterdir():
        shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink(missing_ok=True)
    history.reset_for_tests()


# --- 1. Progress-based idle timeout + hardlimit ---


def test_timeout_config_defaults_and_legacy_pending_ttl_alias():
    assert job_idle_timeout_seconds({}) == 3600.0
    assert job_max_runtime_seconds({}) == 28800.0
    assert job_timeout_grace_seconds({}) == 15.0

    # Legacy alias PENDING_TTL_SECONDS still works if JOB_IDLE_TIMEOUT_SECONDS is unset.
    assert job_idle_timeout_seconds({"PENDING_TTL_SECONDS": "1200"}) == 1200.0
    # Explicit JOB_IDLE_TIMEOUT_SECONDS takes precedence over legacy alias.
    assert job_idle_timeout_seconds({"PENDING_TTL_SECONDS": "1200", "JOB_IDLE_TIMEOUT_SECONDS": "900"}) == 900.0
    assert job_max_runtime_seconds({"JOB_MAX_RUNTIME_SECONDS": "7200"}) == 7200.0


def test_idle_timeout_does_not_fire_while_progress_continues(monkeypatch):
    now = {"t": 1_000.0}
    monkeypatch.setattr("app.state.time.time", lambda: now["t"])
    monkeypatch.setenv("JOB_IDLE_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("JOB_MAX_RUNTIME_SECONDS", "300")

    state = DownloadState(1, 1)
    state.accept({"unique_id": "alive"})

    # Keep making progress every 45 s past the 60 s idle limit (up to 225 s < 300 s hardlimit).
    for step in range(1, 5):
        now["t"] = 1_000.0 + step * 45.0
        state.update_progress("alive", step * 10.0, "Downloading", details={"songs_done": step, "songs_total": 10})
        timed_out, promoted = state.expire_stale()
        assert timed_out == []
        assert promoted == []
        assert state.lookup("alive") == ("pending", None)

    # Also test touch_progress (e.g. failed song or phase change like Retrying / Packaging).
    now["t"] = 1_220.0
    state.touch_progress("alive")
    now["t"] = 1_270.0  # 50 s since touch_progress, 270 s total (< 300 s hardlimit)
    timed_out, _ = state.expire_stale()
    assert timed_out == []


def test_idle_timeout_fires_without_progress_and_stalled_updates_do_not_reset_it(monkeypatch):
    now = {"t": 2_000.0}
    monkeypatch.setattr("app.state.time.time", lambda: now["t"])
    monkeypatch.setenv("JOB_IDLE_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("JOB_MAX_RUNTIME_SECONDS", "600")

    state = DownloadState(1, 1)
    state.accept({"unique_id": "stuck"})
    state.update_progress("stuck", 25.0, "Downloading", details={"songs_done": 2, "songs_total": 10})

    # Identical repeated update at t+40s does NOT reset idle timer.
    now["t"] = 2_040.0
    state.update_progress("stuck", 25.0, "Downloading", details={"songs_done": 2, "songs_total": 10})

    now["t"] = 2_060.0
    timed_out, _ = state.expire_stale()
    assert timed_out == ["stuck"]
    assert state.timeout_reason("stuck") == TIMEOUT_IDLE
    assert state.is_cancelled("stuck") is True
    assert state.lookup("stuck") == ("failed", timeout_message(TIMEOUT_IDLE, partial=False))


def test_max_runtime_hardlimit_fires_even_with_continuous_progress_and_excludes_queue_wait(monkeypatch):
    now = {"t": 5_000.0}
    monkeypatch.setattr("app.state.time.time", lambda: now["t"])
    monkeypatch.setenv("JOB_IDLE_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("JOB_MAX_RUNTIME_SECONDS", "120")

    state = DownloadState(1, 2)
    state.accept({"unique_id": "first"})
    state.accept({"unique_id": "queued-job"})

    # Keep advancing progress on "first" every 30 s until t+120 s hardlimit.
    for offset in (30.0, 60.0, 90.0):
        now["t"] = 5_000.0 + offset
        state.touch_progress("first")
        timed_out, _ = state.expire_stale()
        assert timed_out == []

    now["t"] = 5_120.0
    timed_out, promoted = state.expire_stale()
    assert timed_out == ["first"]
    assert state.timeout_reason("first") == TIMEOUT_MAX_RUNTIME
    assert state.lookup("first") == ("failed", timeout_message(TIMEOUT_MAX_RUNTIME, partial=False))
    # Queued job promoted at t=5120 -> its max_runtime starts NOW, not at t=5000!
    assert [j["unique_id"] for j in promoted] == ["queued-job"]

    now["t"] = 5_150.0  # only 30 s since real start (150 s since queued)
    state.touch_progress("queued-job")
    assert state.expire_stale()[0] == []


# --- 2. Partial ZIP rescue on timeout + retryability (#99) ---


def test_timeout_rescues_finished_songs_into_partial_zip_and_allows_retry_failed(monkeypatch, client, _clean):
    job_id = str(uuid.uuid4())
    folder = os.path.join(MUSIC_DIR, job_id)
    songs = [
        FakeSong("one", name="One", artists=["Artist"]),
        FakeSong("two", name="Two", artists=["Artist"]),
        FakeSong("three", name="Three", artists=["Artist"]),
    ]

    class TimeoutMidPlaylistDownloader(FakeDownloader):
        def download_multiple_songs(self, batch):
            os.makedirs(self.folder, exist_ok=True)
            # First two songs finish cleanly and notify progress tracker.
            for s in batch[:2]:
                p = os.path.join(self.folder, f"{s.name}.mp3")
                with open(p, "wb") as handle:
                    handle.write(f"audio-{s.name}".encode("utf-8"))
                tracker = self.progress_handler.get_new_tracker(s)
                tracker.progress = 100
                self.progress_handler.update_callback(tracker, "Done")
            # Half-written 0-byte temp file for song 3 must be pruned.
            with open(os.path.join(self.folder, "Three.mp3.part"), "wb") as handle:
                handle.write(b"partial-junk")
            with open(os.path.join(self.folder, "Three.mp3"), "wb") as handle:
                handle.write(b"")

            # Simulate idle timeout arriving mid-download.
            with download_state._lock:
                download_state._cancelled[job_id] = time.time()
                download_state._timeout_reasons[job_id] = TIMEOUT_IDLE
                download_state._timed_out[job_id] = {
                    "reason": TIMEOUT_IDLE,
                    "at": time.time(),
                    "was_retry": False,
                    "grace_until": time.time() + 15.0,
                }
            raise JobCancelled(job_id)

    monkeypatch.setattr(downloads, "Downloader", lambda settings: TimeoutMidPlaylistDownloader("youtube-music", {}, folder=folder))
    monkeypatch.setattr(downloads, "search_songs", lambda d, q, r, is_cancelled=None, on_title=None: (songs, []))

    history.created({
        "unique_id": job_id,
        "search_query": "https://open.spotify.com/playlist/xmas",
        "audio_format": "youtube-music",
        "lyrics_format": "none",
        "output_format": "mp3",
        "is_youtube": False,
    }, queued=False)
    download_state.accept({"unique_id": job_id})
    download_state.set_title(job_id, "Weihnachtshits")

    downloads.run_spotdl(job_id, "https://open.spotify.com/playlist/xmas", "youtube-music", "none", "mp3")

    # Partial ZIP exists with the 2 finished songs + failed-songs.txt (no .part or 0-byte file).
    zip_path = os.path.join(MUSIC_DIR, f"{job_id}.zip")
    assert os.path.isfile(zip_path)
    assert not os.path.exists(folder)
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = sorted(zf.namelist())
        assert names == ["One.mp3", "Two.mp3", FAILED_TRACKS_FILE]
        assert zf.read("One.mp3") == b"audio-One"
        assert zf.read("Two.mp3") == b"audio-Two"

    # failed-songs.txt is parseable and lists song 3 with its URL for #99 retry-failed!
    parsed_failed = read_zip_failed_tracks(zip_path)
    assert len(parsed_failed) == 1
    assert parsed_failed[0]["title"] == "Artist - Three"
    assert parsed_failed[0]["reason"] == "timed_out"
    assert parsed_failed[0]["url"] == "https://open.spotify.com/track/three"

    # /api/status distinguishes completed partial result + timeout_reason.
    status = client.get(f"/api/status/{job_id}").get_json()
    assert status["status"] == "completed"
    assert status["partial"] is True
    assert status["timeout_reason"] == TIMEOUT_IDLE
    assert status["message"] == timeout_message(TIMEOUT_IDLE, partial=True)
    assert status["url"] == f"/api/download/{job_id}"
    assert len(status["failed_tracks"]) == 1

    # Socket.IO emitted download_complete (partial) and NOT download_failed or download_cancelled.
    complete_events = [data for name, data in _clean if name == "download_complete"]
    assert len(complete_events) == 1
    assert complete_events[0]["partial"] is True
    assert complete_events[0]["timeout_reason"] == TIMEOUT_IDLE
    assert not any(name in ("download_failed", "download_cancelled") for name, _ in _clean)

    # Retry-failed endpoint (#99) accepts the partial job immediately!
    retry_resp = client.post(f"/api/jobs/{job_id}/retry-failed", json={})
    assert retry_resp.status_code == 202
    assert retry_resp.get_json()["songs_total"] == 1


def test_timeout_with_zero_finished_songs_marks_failed_without_zip(monkeypatch, client, _clean):
    job_id = str(uuid.uuid4())
    folder = os.path.join(MUSIC_DIR, job_id)
    songs = [FakeSong("only", name="Only", artists=["Artist"])]

    class ImmediateTimeoutDownloader(FakeDownloader):
        def download_multiple_songs(self, batch):
            with download_state._lock:
                download_state._cancelled[job_id] = time.time()
                download_state._timeout_reasons[job_id] = TIMEOUT_MAX_RUNTIME
                download_state._timed_out[job_id] = {
                    "reason": TIMEOUT_MAX_RUNTIME,
                    "at": time.time(),
                    "was_retry": False,
                    "grace_until": time.time() + 15.0,
                }
            raise JobCancelled(job_id)

    monkeypatch.setattr(downloads, "Downloader", lambda settings: ImmediateTimeoutDownloader("youtube-music", {}, folder=folder))
    monkeypatch.setattr(downloads, "search_songs", lambda d, q, r, is_cancelled=None, on_title=None: (songs, []))

    download_state.accept({"unique_id": job_id})
    downloads.run_spotdl(job_id, "https://open.spotify.com/playlist/empty", "youtube-music", "none", "mp3")

    assert not os.path.exists(os.path.join(MUSIC_DIR, f"{job_id}.zip"))
    assert not os.path.exists(folder)
    status = client.get(f"/api/status/{job_id}").get_json()
    assert status["status"] == "failed"
    assert status["timeout_reason"] == TIMEOUT_MAX_RUNTIME
    assert status["message"] == timeout_message(TIMEOUT_MAX_RUNTIME, partial=False)
    assert not any(name == "download_complete" for name, _ in _clean)


def test_retry_job_timeout_merges_partially_recovered_songs_into_existing_zip(monkeypatch, client, _clean):
    job_id = str(uuid.uuid4())
    zip_path = os.path.join(MUSIC_DIR, f"{job_id}.zip")
    failed = [
        {"title": "Artist - Rec1", "reason": "timed_out", "url": "https://open.spotify.com/track/rec1"},
        {"title": "Artist - Rec2", "reason": "timed_out", "url": "https://open.spotify.com/track/rec2"},
    ]
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("Artist - Initial.mp3", b"initial-audio")
        zf.writestr(FAILED_TRACKS_FILE, "initial failed\n")

    songs = [
        FakeSong("rec1", name="Rec1", artists=["Artist"]),
        FakeSong("rec2", name="Rec2", artists=["Artist"]),
    ]

    class PartialRetryTimeoutDownloader(FakeDownloader):
        def download_multiple_songs(self, batch):
            folder = os.path.dirname(self.settings["output"])
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, "Artist - Rec1.mp3"), "wb") as h:
                h.write(b"recovered-1")
            tracker = self.progress_handler.get_new_tracker(batch[0])
            tracker.progress = 100
            self.progress_handler.update_callback(tracker, "Done")
            with download_state._lock:
                download_state._cancelled[job_id] = time.time()
                download_state._timeout_reasons[job_id] = TIMEOUT_MAX_RUNTIME
                download_state._timed_out[job_id] = {
                    "reason": TIMEOUT_MAX_RUNTIME,
                    "at": time.time(),
                    "was_retry": True,
                    "grace_until": time.time() + 15.0,
                }
            raise JobCancelled(job_id)

    monkeypatch.setattr(
        downloads,
        "resolve_retry_songs",
        lambda d, tracks, on_track_checked=None, is_cancelled=None: ([(0, songs[0]), (1, songs[1])], []),
    )
    monkeypatch.setattr(
        downloads,
        "Downloader",
        lambda settings: PartialRetryTimeoutDownloader("youtube-music", {}, output=settings["output"]),
    )

    download_state.accept_retry(
        {"unique_id": job_id, "is_retry": True},
        initial_results=[{"title": t["title"], "url": t["url"], "status": "pending"} for t in failed],
    )
    downloads.run_retry_failed_tracks(job_id, failed, "youtube-music", "none", "mp3")

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = sorted(zf.namelist())
        assert names == ["Artist - Initial.mp3", "Artist - Rec1.mp3", FAILED_TRACKS_FILE]
    # Merged ZIP must stay readable for the non-root nginx container (X-Accel-Redirect).
    assert (os.stat(zip_path).st_mode & 0o444) == 0o444

    status = client.get(f"/api/status/{job_id}").get_json()
    assert status["status"] == "completed"
    assert status["partial"] is True
    assert status["timeout_reason"] == TIMEOUT_MAX_RUNTIME
    assert len(status["failed_tracks"]) == 1
    assert status["failed_tracks"][0]["title"] == "Artist - Rec2"


# --- 3. Race-free timeout shutdown, grace period, and cancellable sleeps ---


def test_late_publish_zip_is_blocked_after_timeout_finalization(monkeypatch, _clean):
    job_id = str(uuid.uuid4())
    folder = os.path.join(MUSIC_DIR, job_id)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "Late.mp3"), "wb") as h:
        h.write(b"late-audio")

    now = {"t": 10_000.0}
    monkeypatch.setattr("app.state.time.time", lambda: now["t"])
    monkeypatch.setenv("JOB_IDLE_TIMEOUT_SECONDS", "30")

    download_state.accept({"unique_id": job_id})
    now["t"] = 10_040.0
    downloads.expire_download_state()

    assert any(name == "download_failed" and data["unique_id"] == job_id for name, data in _clean)

    # A stale worker that wakes up later must NOT publish a ZIP or emit download_complete!
    published = downloads.publish_zip(job_id, "query", folder)
    assert published is False
    assert not os.path.exists(os.path.join(MUSIC_DIR, f"{job_id}.zip"))
    assert not any(name == "download_complete" for name, _ in _clean)


def test_grace_period_waits_for_live_worker_before_promoting_queued_job(monkeypatch, _clean):
    now = {"t": 20_000.0}
    monkeypatch.setattr("app.state.time.time", lambda: now["t"])
    monkeypatch.setenv("JOB_IDLE_TIMEOUT_SECONDS", "30")
    monkeypatch.setenv("JOB_TIMEOUT_GRACE_SECONDS", "15")

    state = DownloadState(1, 2)
    state.accept({"unique_id": "worker-job"})
    state.accept({"unique_id": "queued-next"})

    release_worker = threading.Event()
    worker = threading.Thread(target=lambda: release_worker.wait(timeout=5.0))
    worker.start()
    try:
        state.register_worker("worker-job", worker)

        # Idle timeout fires at t+30: flags cancelled/timed_out, keeps slot during 15s grace!
        now["t"] = 20_030.0
        timed_out, promoted = state.expire_stale()
        assert timed_out == ["worker-job"]
        assert promoted == []
        assert state.is_cancelled("worker-job") is True
        assert state.is_pending("worker-job") is True
        assert state.lookup("queued-next") == ("queued", 1)

        # Still inside grace period at t+40 -> still not force-released.
        now["t"] = 20_040.0
        timed_out, promoted = state.expire_stale()
        assert timed_out == []
        assert promoted == []

        # Past grace period at t+46 -> force-released and queued job promoted!
        now["t"] = 20_046.0
        timed_out, promoted = state.expire_stale()
        assert timed_out == ["worker-job"]
        assert [j["unique_id"] for j in promoted] == ["queued-next"]
        assert state.lookup("worker-job") == ("failed", timeout_message(TIMEOUT_IDLE, partial=False))
    finally:
        release_worker.set()
        worker.join(timeout=2.0)


def test_retry_backoff_and_throttle_sleeps_abort_promptly_on_cancel(monkeypatch, _clean):
    # 1) download_with_retries backoff sleep (30s configured) aborts in <1s on cancel.
    monkeypatch.setenv("RETRY_DELAY_SECONDS", "30")
    job_id = "cancel-sleep-job"
    download_state.accept({"unique_id": job_id})

    def cancel_soon():
        time.sleep(0.15)
        download_state.request_cancel(job_id)

    t = threading.Thread(target=cancel_soon)
    t.start()
    t0 = time.monotonic()
    with pytest.raises(JobCancelled):
        downloads.download_with_retries(
            FakeDownloader("youtube-music", {}),
            [FakeSong("x")],
            "youtube-music",
            downloads.SpotdlProgress(job_id),
        )
    elapsed = time.monotonic() - t0
    t.join(timeout=2.0)
    download_state.release(job_id)
    assert elapsed < 1.5

    # 2) Adaptive YouTubeThrottle delay sleep (10s) aborts in <1s on cancel.
    throttle = YouTubeThrottle(base_concurrency=2, base_delay=1.0, max_delay=30.0)
    throttle.record_block("bot_blocked")  # delay = 2s
    throttle.record_block("bot_blocked")  # delay = 4s
    throttle.record_block("bot_blocked")  # delay = 8s

    cancelled = {"flag": False}

    def trigger_cancel():
        time.sleep(0.15)
        cancelled["flag"] = True

    t2 = threading.Thread(target=trigger_cancel)
    t2.start()
    t0 = time.monotonic()
    with pytest.raises(JobCancelled):
        with throttle.slot(is_cancelled=lambda: cancelled["flag"]):
            pass
    elapsed2 = time.monotonic() - t0
    t2.join(timeout=2.0)
    assert elapsed2 < 1.5
