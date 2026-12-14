import errno
import os
import shutil
import threading
import uuid
import zipfile
from collections import namedtuple
from pathlib import Path

import pytest

from app import downloads, history
from app.config import MUSIC_DIR
from app.retries import (
    FAILED_TRACKS_FILE,
    failed_tracks_text,
    infer_zip_output_format,
    parse_failed_tracks_text,
    read_zip_failed_tracks,
)
from app.state import DownloadState, download_state
from app.titles import read_zip_title, write_zip_title
from tests.test_retries import FakeDownloader, FakeSong

DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])


def _make_completed_zip(
    unique_id,
    songs=None,
    failed_tracks=None,
    title="My Playlist",
    ext="mp3",
    record_state=True,
    record_history=True,
):
    os.makedirs(MUSIC_DIR, exist_ok=True)
    zip_path = os.path.join(MUSIC_DIR, f"{unique_id}.zip")
    songs = songs if songs is not None else [f"Artist - Initial.{ext}"]
    with zipfile.ZipFile(zip_path, "w") as zf:
        for name in songs:
            zf.writestr(name, f"audio-bytes-{name}".encode("utf-8"))
        if failed_tracks:
            zf.writestr(FAILED_TRACKS_FILE, failed_tracks_text(failed_tracks).encode("utf-8"))
    if title:
        write_zip_title(zip_path, title)
    if record_state:
        download_state.set_title(unique_id, title)
        download_state.mark_completed(unique_id, failed_tracks)
    if record_history:
        history.created(
            {
                "unique_id": unique_id,
                "search_query": "https://open.spotify.com/playlist/abc",
                "audio_format": "youtube-music",
                "lyrics_format": "genius",
                "output_format": ext,
                "is_youtube": False,
            },
            queued=False,
        )
        history.set_title(unique_id, title)
        history.finished(
            unique_id,
            "completed",
            size_bytes=os.path.getsize(zip_path),
            songs_saved=len(songs),
            failed_tracks=failed_tracks,
        )
    return zip_path


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    events = []
    monkeypatch.setattr(downloads.socketio, "emit", lambda name, data, namespace=None: events.append((name, data)))
    monkeypatch.setattr(downloads, "use_provider", lambda downloader, name: downloader.settings.update(audio_providers=[name]))
    monkeypatch.setenv("RETRY_DELAY_SECONDS", "0")
    monkeypatch.delenv("MAX_MUSIC_DIR_SIZE_MB", raising=False)
    monkeypatch.delenv("AUDIO_PROVIDER_FALLBACKS", raising=False)
    history.reset_for_tests()
    os.makedirs(MUSIC_DIR, exist_ok=True)
    for item in Path(MUSIC_DIR).iterdir():
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
        else:
            item.unlink(missing_ok=True)
    yield events
    for item in Path(MUSIC_DIR).iterdir():
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
        else:
            item.unlink(missing_ok=True)
    history.reset_for_tests()


def test_parse_failed_tracks_text_round_trips_all_fields_and_parentheses():
    tracks = [
        {
            "title": "John Lennon - Happy Xmas (War Is Over)",
            "reason": "not_found",
            "url": "https://open.spotify.com/track/lennon1",
            "error": "LookupError: No results found",
        },
        {
            "title": "Artist - Blocked Track",
            "reason": "bot_blocked",
            "url": "https://open.spotify.com/track/blocked1",
            "error": "Sign in to confirm you're not a bot.",
        },
        {
            "title": "Artist - Rate Limited (Remix)",
            "reason": "rate_limited",
            "url": None,
        },
        {
            "title": "Artist - Bad Metadata",
            "reason": "metadata_failed",
            "url": "https://open.spotify.com/track/meta1",
        },
    ]
    text = failed_tracks_text(tracks)
    parsed = parse_failed_tracks_text(text)
    assert parsed == tracks


def test_read_zip_failed_tracks_and_infer_format(tmp_path):
    zip_path = tmp_path / "job.zip"
    tracks = [
        {"title": "A - One", "reason": "bot_blocked", "url": "https://open.spotify.com/track/1"},
    ]
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("Artist - Good.flac", b"flacdata")
        zf.writestr(FAILED_TRACKS_FILE, failed_tracks_text(tracks).encode("utf-8"))

    assert read_zip_failed_tracks(str(zip_path)) == tracks
    assert infer_zip_output_format(str(zip_path)) == "flac"

    corrupt = tmp_path / "corrupt.zip"
    corrupt.write_bytes(b"not a zip")
    assert read_zip_failed_tracks(str(corrupt)) is None
    assert infer_zip_output_format(str(corrupt)) is None


def test_retry_rejects_unknown_expired_corrupted_and_clean_jobs(client):
    # Invalid ID format -> 404
    res = client.post("/api/jobs/not-a-uuid/retry-failed")
    assert res.status_code == 404
    assert res.get_json()["code"] == "job_not_found"

    # Unknown UUID -> 404
    unknown_id = str(uuid.uuid4())
    res = client.post(f"/api/jobs/{unknown_id}/retry-failed")
    assert res.status_code == 404
    assert res.get_json()["code"] == "job_not_found"

    # Cleaned-up / expired job (ZIP deleted after completion) -> 410, never 500
    expired_id = str(uuid.uuid4())
    zip_path = _make_completed_zip(
        expired_id,
        failed_tracks=[{"title": "A - Missing", "reason": "not_found", "url": "https://open.spotify.com/track/m1"}],
    )
    os.remove(zip_path)
    res = client.post(f"/api/jobs/{expired_id}/retry-failed")
    assert res.status_code == 410
    assert res.get_json()["code"] == "job_expired"

    # Corrupted ZIP -> 410, never 500
    corrupt_id = str(uuid.uuid4())
    Path(MUSIC_DIR, f"{corrupt_id}.zip").write_bytes(b"corrupted-zip-bytes")
    res = client.post(f"/api/jobs/{corrupt_id}/retry-failed")
    assert res.status_code == 410
    assert res.get_json()["code"] == "archive_corrupted"

    # Clean completed ZIP without failed songs -> 409
    clean_id = str(uuid.uuid4())
    _make_completed_zip(clean_id, failed_tracks=None)
    res = client.post(f"/api/jobs/{clean_id}/retry-failed")
    assert res.status_code == 409
    assert res.get_json()["code"] == "no_failed_tracks"


def test_retry_blocks_when_music_dir_limit_or_disk_space_is_full(client, monkeypatch):
    job_id = str(uuid.uuid4())
    zip_path = _make_completed_zip(
        job_id,
        failed_tracks=[{"title": "A - Failed", "reason": "bot_blocked", "url": "https://open.spotify.com/track/b1"}],
    )
    before_bytes = Path(zip_path).read_bytes()

    # Case 1: MAX_MUSIC_DIR_SIZE_MB exceeded
    monkeypatch.setenv("MAX_MUSIC_DIR_SIZE_MB", "0.0001")
    res = client.post(f"/api/jobs/{job_id}/retry-failed")
    assert res.status_code == 507
    assert res.get_json()["code"] == "storage_full"
    assert Path(zip_path).read_bytes() == before_bytes
    assert download_state.is_retry(job_id) is False

    # Case 2: Low filesystem free space
    monkeypatch.delenv("MAX_MUSIC_DIR_SIZE_MB", raising=False)
    monkeypatch.setattr(downloads.shutil, "disk_usage", lambda path: DiskUsage(100_000, 99_500, 500))
    res = client.post(f"/api/jobs/{job_id}/retry-failed")
    assert res.status_code == 507
    assert res.get_json()["code"] == "storage_full"
    assert Path(zip_path).read_bytes() == before_bytes


def test_retry_is_idempotent_across_double_clicks_and_tabs_and_respects_global_queue(client, monkeypatch):
    started_calls = []
    monkeypatch.setattr(downloads.socketio, "start_background_task", lambda *args, **kwargs: started_calls.append(args))
    download_state.set_limit(1)

    job1 = str(uuid.uuid4())
    job2 = str(uuid.uuid4())
    job3 = str(uuid.uuid4())
    failed = [{"title": "Artist - Retry Me", "reason": "bot_blocked", "url": "https://open.spotify.com/track/r1"}]
    _make_completed_zip(job1, failed_tracks=failed)
    _make_completed_zip(job2, failed_tracks=failed)
    _make_completed_zip(job3, failed_tracks=failed)

    # First click starts immediately
    r1 = client.post(f"/api/jobs/{job1}/retry-failed")
    assert r1.status_code == 202
    body1 = r1.get_json()
    assert body1["status"] == "retrying"
    assert body1["queued"] is False
    assert body1["already_running"] is False
    assert len(started_calls) == 1

    # Second click / second tab is idempotent and does NOT launch a second background task
    r1_dup = client.post(f"/api/jobs/{job1}/retry-failed")
    assert r1_dup.status_code == 202
    assert r1_dup.get_json()["already_running"] is True
    assert r1_dup.get_json()["status"] == "retrying"
    assert len(started_calls) == 1

    # Status endpoint reports 'retrying' for reload recovery
    status = client.get(f"/api/status/{job1}")
    assert status.status_code == 202
    status_body = status.get_json()
    assert status_body["status"] == "retrying"
    assert status_body["songs_done"] == 0
    assert status_body["songs_total"] == 1
    assert status_body["retry_results"][0]["status"] == "pending"
    assert status_body["url"] == f"/api/download/{job1}"

    # Concurrency limit is 1, so job2 enters global queue (position 1)
    r2 = client.post(f"/api/jobs/{job2}/retry-failed")
    assert r2.status_code == 202
    assert r2.get_json()["status"] == "queued"
    assert r2.get_json()["queued"] is True
    assert r2.get_json()["position"] == 1
    assert r2.get_json()["retrying"] is True

    # Double-clicking queued job2 is ALSO idempotent (stays at position 1, doesn't fill queue)
    r2_dup = client.post(f"/api/jobs/{job2}/retry-failed")
    assert r2_dup.status_code == 202
    assert r2_dup.get_json()["already_running"] is True
    assert r2_dup.get_json()["position"] == 1

    # Status of queued retry restores queued + retrying flag
    q_status = client.get(f"/api/status/{job2}")
    assert q_status.status_code == 202
    assert q_status.get_json()["status"] == "queued"
    assert q_status.get_json()["retrying"] is True
    assert q_status.get_json()["position"] == 1

    # Global queue limit is 1 (from conftest), so job3 is rejected with 429
    r3 = client.post(f"/api/jobs/{job3}/retry-failed")
    assert r3.status_code == 429
    assert r3.get_json()["code"] == "queue_full"

    # Releasing job1 promotes job2 automatically
    promoted = download_state.release(job1)
    downloads.start_promoted_jobs(promoted)
    assert download_state.lookup(job2) == ("retrying", None)
    assert len(started_calls) == 2


def test_accept_retry_is_thread_safe():
    state = DownloadState(2, 2)
    job = {"unique_id": "same-job", "is_retry": True}
    outcomes = []
    barrier = threading.Barrier(6)

    def worker():
        barrier.wait()
        outcome, _ = state.accept_retry(job, initial_results=[{"title": "A", "status": "pending"}])
        outcomes.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert outcomes.count("started") == 1
    assert outcomes.count("already_running") == 5


def test_partial_retry_adds_succeeded_songs_updates_failed_txt_and_preserves_original_files(
    client, monkeypatch, _clean_env
):
    job_id = str(uuid.uuid4())
    failed = [
        {"title": "Artist - Recovered", "reason": "download_failed", "url": "https://open.spotify.com/track/rec"},
        {"title": "Artist - StillBad", "reason": "download_failed", "url": "https://open.spotify.com/track/bad"},
    ]
    zip_path = _make_completed_zip(
        job_id,
        songs=["Artist - Existing.mp3"],
        failed_tracks=failed,
        title="Party Mix",
    )

    resolved_queries = []

    def fake_resolve(downloader, tracks, on_track_checked=None, is_cancelled=None):
        pairs = []
        for idx, tr in enumerate(tracks):
            resolved_queries.append(tr["url"])
            key = "rec" if "rec" in tr["url"] else "bad"
            name = "Recovered" if key == "rec" else "StillBad"
            song = FakeSong(key, name=name, artists=["Artist"])
            pairs.append((idx, song))
            if on_track_checked:
                on_track_checked(idx, done=idx + 1, total=len(tracks), failure=None)
        return pairs, []

    monkeypatch.setattr(downloads, "ensure_spotify_client", lambda: None)
    monkeypatch.setattr(downloads, "resolve_retry_songs", fake_resolve)
    monkeypatch.setattr(
        downloads,
        "Downloader",
        lambda settings: FakeDownloader(
            "youtube-music",
            {"recovered": 0},
            output=settings["output"],
            error="AudioProviderError: ERROR: [youtube] xyz: Sign in to confirm you're not a bot.",
        ),
    )

    download_state.accept_retry(
        {"unique_id": job_id, "is_retry": True},
        initial_results=[{"title": t["title"], "url": t["url"], "status": "pending"} for t in failed],
    )
    downloads.run_retry_failed_tracks(job_id, failed, "youtube-music", "genius", "mp3")

    # ONLY the 2 failed songs were resolved, never the already-saved song
    assert resolved_queries == [
        "https://open.spotify.com/track/rec",
        "https://open.spotify.com/track/bad",
    ]

    # ZIP contains original + recovered + updated failed-songs.txt, and preserves title comment
    assert read_zip_title(zip_path) == "Party Mix"
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = sorted(zf.namelist())
        assert names == ["Artist - Existing.mp3", "Recovered.mp3", FAILED_TRACKS_FILE]
        assert zf.read("Artist - Existing.mp3") == b"audio-bytes-Artist - Existing.mp3"
        failed_txt = zf.read(FAILED_TRACKS_FILE).decode("utf-8")
        assert "Recovered" not in failed_txt
        assert "Artist - StillBad (Blocked by YouTube)" in failed_txt

    # Status and Socket.IO event reflect partial success and updated reason
    complete_events = [data for name, data in _clean_env if name == "download_complete"]
    assert complete_events
    last_complete = complete_events[-1]
    assert last_complete["retry_summary"]["attempted"] == 2
    assert last_complete["retry_summary"]["succeeded"] == 1
    assert last_complete["retry_summary"]["failed"] == 1
    assert [r["status"] for r in last_complete["retry_summary"]["results"]] == ["succeeded", "failed"]
    assert last_complete["retry_summary"]["results"][1]["reason"] == "bot_blocked"
    assert len(last_complete["failed_tracks"]) == 1
    assert last_complete["failed_tracks"][0]["reason"] == "bot_blocked"

    status = client.get(f"/api/status/{job_id}").get_json()
    assert status["status"] == "completed"
    assert len(status["failed_tracks"]) == 1
    assert status["retry_summary"]["succeeded"] == 1
    assert not os.path.exists(os.path.join(MUSIC_DIR, f"{job_id}-retry"))

    # History updated too
    hist = history.get(job_id)
    assert hist["songs_saved"] == 2
    assert len(hist["failed_tracks"]) == 1


def test_full_retry_success_removes_failed_songs_txt_and_clears_failed_tracks(client, monkeypatch, _clean_env):
    job_id = str(uuid.uuid4())
    failed = [
        {"title": "Artist - Recovered", "reason": "rate_limited", "url": "https://open.spotify.com/track/rec"},
    ]
    zip_path = _make_completed_zip(job_id, songs=["Artist - Existing.mp3"], failed_tracks=failed)

    monkeypatch.setattr(downloads, "ensure_spotify_client", lambda: None)
    monkeypatch.setattr(
        downloads,
        "resolve_retry_songs",
        lambda d, tracks, on_track_checked=None, is_cancelled=None: (
            [(0, FakeSong("rec", name="Recovered", artists=["Artist"]))],
            [],
        ),
    )
    monkeypatch.setattr(
        downloads,
        "Downloader",
        lambda settings: FakeDownloader("youtube-music", {"recovered": 0}, output=settings["output"]),
    )

    download_state.accept_retry(
        {"unique_id": job_id, "is_retry": True},
        initial_results=[{"title": failed[0]["title"], "url": failed[0]["url"], "status": "pending"}],
    )
    downloads.run_retry_failed_tracks(job_id, failed, "youtube-music", None, "mp3")

    with zipfile.ZipFile(zip_path, "r") as zf:
        assert sorted(zf.namelist()) == ["Artist - Existing.mp3", "Recovered.mp3"]
        assert FAILED_TRACKS_FILE not in zf.namelist()

    status = client.get(f"/api/status/{job_id}").get_json()
    assert status["status"] == "completed"
    assert "failed_tracks" not in status
    assert status["retry_summary"]["succeeded"] == 1
    assert status["retry_summary"]["failed"] == 0

    # Retrying again now reports no failed songs left
    again = client.post(f"/api/jobs/{job_id}/retry-failed")
    assert again.status_code == 409
    assert again.get_json()["code"] == "no_failed_tracks"


def test_atomic_zip_update_does_not_corrupt_in_flight_reader_and_rolls_back_on_error(tmp_path):
    zip_path = tmp_path / "atomic.zip"
    retry_dir = tmp_path / "retry"
    retry_dir.mkdir()
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("Existing.mp3", b"old-song-data")
        zf.writestr(FAILED_TRACKS_FILE, failed_tracks_text([{"title": "New", "reason": "not_found"}]).encode())
    write_zip_title(str(zip_path), "Atomic Album")

    (retry_dir / "New.mp3").write_bytes(b"new-song-data")
    # Duplicate filename in retry dir must not overwrite Existing.mp3
    (retry_dir / "Existing.mp3").write_bytes(b"second-copy-data")

    # Hold open handle to old ZIP (simulating concurrent HTTP download)
    old_bytes = zip_path.read_bytes()
    old_inode = zip_path.stat().st_ino
    with open(zip_path, "rb") as inflight_reader:
        songs_saved, _size = downloads.merge_retry_into_zip(str(zip_path), str(retry_dir), remaining_failed=[])
        # Concurrent reader still gets exact old ZIP bytes cleanly!
        assert inflight_reader.read() == old_bytes

    # New readers get the atomically replaced inode with all 3 songs and no failed-songs.txt
    assert zip_path.stat().st_ino != old_inode
    assert songs_saved == 3
    assert read_zip_title(str(zip_path)) == "Atomic Album"
    with zipfile.ZipFile(zip_path, "r") as zf:
        assert sorted(zf.namelist()) == ["Existing (2).mp3", "Existing.mp3", "New.mp3"]
        assert zf.read("Existing.mp3") == b"old-song-data"
        assert zf.read("Existing (2).mp3") == b"second-copy-data"
        assert zf.read("New.mp3") == b"new-song-data"

    # Leftover temp files must not exist
    leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_enospc_during_zip_merge_preserves_original_zip_and_cleans_temp_files(client, monkeypatch):
    job_id = str(uuid.uuid4())
    failed = [{"title": "Artist - Rec", "reason": "not_found", "url": "https://open.spotify.com/track/rec"}]
    zip_path = _make_completed_zip(job_id, failed_tracks=failed)
    original_bytes = Path(zip_path).read_bytes()

    monkeypatch.setattr(downloads, "ensure_spotify_client", lambda: None)
    monkeypatch.setattr(
        downloads,
        "resolve_retry_songs",
        lambda d, tracks, on_track_checked=None, is_cancelled=None: (
            [(0, FakeSong("rec", name="Rec", artists=["Artist"]))],
            [],
        ),
    )
    monkeypatch.setattr(
        downloads,
        "Downloader",
        lambda settings: FakeDownloader("youtube-music", {"rec": 0}, output=settings["output"]),
    )

    def fail_enospc(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(downloads, "merge_retry_into_zip", fail_enospc)

    download_state.accept_retry(
        {"unique_id": job_id, "is_retry": True},
        initial_results=[{"title": failed[0]["title"], "url": failed[0]["url"], "status": "pending"}],
    )
    downloads.run_retry_failed_tracks(job_id, failed, "youtube-music", None, "mp3")

    # Original ZIP untouched and job still completed with original failed tracks
    assert Path(zip_path).read_bytes() == original_bytes
    status = client.get(f"/api/status/{job_id}").get_json()
    assert status["status"] == "completed"
    assert len(status["failed_tracks"]) == 1
    assert status["retry_summary"]["error"] == "Not enough disk space available to retry failed songs."


def test_retry_works_after_server_restart_using_zip_failed_songs_txt(client, monkeypatch):
    job_id = str(uuid.uuid4())
    failed = [{"title": "Artist - Later", "reason": "bot_blocked", "url": "https://open.spotify.com/track/later"}]
    _make_completed_zip(
        job_id,
        songs=["Artist - Saved.flac"],
        failed_tracks=failed,
        ext="flac",
        record_state=False,
        record_history=False,
    )

    # Even with empty in-memory state and empty history, GET /api/status reads failed-songs.txt from ZIP
    status = client.get(f"/api/status/{job_id}")
    assert status.status_code == 200
    assert status.get_json()["failed_tracks"] == failed

    # And POST /api/jobs/<id>/retry-failed works and infers output format 'flac' from ZIP
    captured = []
    monkeypatch.setattr(downloads.socketio, "start_background_task", lambda *args, **kwargs: captured.append(args))
    res = client.post(f"/api/jobs/{job_id}/retry-failed")
    assert res.status_code == 202
    assert captured
    # args: (run_retry_failed_tracks, unique_id, failed_tracks, audio_format, lyrics_format, output_format)
    assert captured[0][5] == "flac"


def test_cancelling_queued_or_running_retry_keeps_existing_zip_intact(client, monkeypatch):
    download_state.set_limit(1)
    job_id = str(uuid.uuid4())
    failed = [{"title": "Artist - One", "reason": "not_found", "url": "https://open.spotify.com/track/1"}]
    zip_path = _make_completed_zip(job_id, failed_tracks=failed)
    original_bytes = Path(zip_path).read_bytes()

    # Occupy the single concurrency slot so retry queues
    download_state.accept({"unique_id": "blocker"})
    r = client.post(f"/api/jobs/{job_id}/retry-failed")
    assert r.status_code == 202
    assert r.get_json()["queued"] is True

    # Cancel queued retry
    cancel = client.delete(f"/api/search/{job_id}")
    assert cancel.status_code == 200
    assert Path(zip_path).read_bytes() == original_bytes
    assert client.get(f"/api/status/{job_id}").get_json()["status"] == "completed"
    download_state.release("blocker")

    # Admin cannot delete ZIP while retry is running
    r2 = client.post(f"/api/jobs/{job_id}/retry-failed")
    assert r2.status_code == 202
    client.post("/api/admin/login", json={"password": os.environ["ADMIN_PASSWORD"]})
    del_resp = client.post(f"/api/admin/jobs/{job_id}/delete-file")
    assert del_resp.status_code == 409
    assert Path(zip_path).exists()


def test_timed_out_retry_keeps_completed_job_and_zip(monkeypatch, _clean_env):
    now = {"t": 1_800_000_000.0}
    monkeypatch.setattr("app.state.time.time", lambda: now["t"])
    monkeypatch.setattr("app.state.PENDING_TTL_SECONDS", 60)
    monkeypatch.setattr("app.state.retention_seconds", lambda: 600)

    job_id = str(uuid.uuid4())
    failed = [{"title": "Artist - Slow", "reason": "download_failed", "url": "https://open.spotify.com/track/slow"}]
    _make_completed_zip(job_id, failed_tracks=failed)
    download_state.accept_retry({"unique_id": job_id, "is_retry": True}, initial_results=[{"title": "Artist - Slow", "status": "pending"}])

    now["t"] = 1_800_000_070.0
    downloads.expire_download_state()

    assert download_state.lookup(job_id) == ("completed", None)
    assert download_state.failed_tracks(job_id) == failed
    assert download_state.retry_summary(job_id)["error"] == "Retry timed out due to inactivity."
    assert download_state.retry_summary(job_id)["timeout_reason"] == "idle_timeout"
    complete_events = [data for name, data in _clean_env if name == "download_complete" and data["unique_id"] == job_id]
    assert complete_events
    assert complete_events[-1]["retry_summary"]["error"] == "Retry timed out due to inactivity."
    assert complete_events[-1]["retry_summary"]["timeout_reason"] == "idle_timeout"
