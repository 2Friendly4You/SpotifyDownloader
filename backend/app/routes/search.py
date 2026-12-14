import os
import time
import uuid
import zipfile
from collections import deque
from datetime import datetime

from flask import Blueprint, jsonify, request

from app.config import (
    MUSIC_DIR,
    VALID_AUDIO_PROVIDERS,
    VALID_LYRICS_PROVIDERS,
    VALID_OUTPUT_FORMATS,
)
from app.downloads import (
    cancel_running_job,
    check_storage_for_retry,
    emit_queue_update,
    expire_download_state,
    job_download_url,
    start_download_job,
)
from app.extensions import socketio
from app import history
from app.retries import infer_zip_output_format, read_zip_failed_tracks
from app.searches import record_search
from app.state import PROGRESS_DETAIL_KEYS, download_state
from app.titles import is_job_id, read_zip_title
from app.validation import is_youtube_url, validate_format_options, validate_input

search_bp = Blueprint('search', __name__)
search_request_log = deque(maxlen=50)


@search_bp.after_request
def log_response_info(response):
    if request.path == '/api/search' and request.method == 'POST' and 'search_log_data' in request.environ:
        log_entry = request.environ['search_log_data']
        log_entry['status_code'] = response.status_code
        search_request_log.append(log_entry)
        del request.environ['search_log_data']
    return response


@search_bp.route('/api/search', methods=['POST'])
def search():
    data = request.get_json(silent=True) or {}
    search_query = (data.get('search_query') or '').strip()
    audio_format = data.get('audio_format')
    lyrics_format = data.get('lyrics_format')
    output_format = data.get('output_format')

    request.environ['search_log_data'] = {
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'time': time.time(),
        'ip': request.remote_addr,
        'search_query': search_query,
        'audio_format': audio_format,
        'lyrics_format': lyrics_format,
        'output_format': output_format,
        'status_code': None
    }

    if not search_query:
        return jsonify({'status': 'error', 'message': 'Search query is required'}), 400

    if len(search_query) > 2000:
        return jsonify({'status': 'error', 'message': 'Search query is too long'}), 400

    if is_youtube_url(search_query):
        if output_format not in VALID_OUTPUT_FORMATS:
            return jsonify({'status': 'error', 'message': 'Invalid output format'}), 400
    elif not all([
        validate_input(search_query),
        validate_format_options(audio_format, lyrics_format, output_format)
    ]):
        return jsonify({'status': 'error', 'message': 'Invalid input provided'}), 400

    expire_download_state()
    unique_id = str(uuid.uuid4())
    job = {
        'unique_id': unique_id,
        'search_query': search_query,
        'audio_format': audio_format,
        'lyrics_format': lyrics_format,
        'output_format': output_format,
        'is_youtube': is_youtube_url(search_query),
    }
    outcome, position = download_state.accept(job)
    if outcome == 'full':
        return jsonify({
            'status': 'error',
            'message': 'Download queue is full. Please try again later.',
        }), 429

    record_search()
    history.created(job, queued=outcome != 'started')

    if outcome == 'started':
        start_download_job(job)
        return jsonify({
            'status': 'success',
            'message': 'Download started',
            'unique_id': unique_id,
            'queued': False,
            'position': None,
        }), 202

    emit_queue_update()
    return jsonify({
        'status': 'success',
        'message': 'Download queued',
        'unique_id': unique_id,
        'queued': True,
        'position': position,
    }), 202


def _retry_in_progress_response(unique_id, already_running=True):
    kind, extra = download_state.lookup(unique_id)
    results = download_state.retry_results(unique_id)
    if kind == 'queued':
        body = {
            'status': 'queued',
            'unique_id': unique_id,
            'queued': True,
            'position': extra,
            'retrying': True,
            'already_running': already_running,
        }
        if results:
            body['songs_total'] = len(results)
            body['retry_results'] = results
        return jsonify(body), 202

    progress = download_state.get_progress(unique_id)
    body = {
        'status': 'retrying',
        'unique_id': unique_id,
        'queued': False,
        'position': None,
        'retrying': True,
        'already_running': already_running,
        'progress': round(progress['percent'], 1),
        'progress_message': progress['message'],
    }
    for key in PROGRESS_DETAIL_KEYS:
        if key in progress:
            body[key] = progress[key]
    if results:
        body['songs_total'] = len(results)
        body['retry_results'] = results
    return jsonify(body), 202


@search_bp.route('/api/jobs/<unique_id>/retry-failed', methods=['POST'])
def retry_failed_songs(unique_id):
    if not is_job_id(unique_id):
        return jsonify({
            'status': 'error',
            'code': 'job_not_found',
            'message': 'This download is no longer available or has expired.',
        }), 404

    expire_download_state()

    # Idempotent: if a retry is already running or queued for this job, return its live state.
    if download_state.is_retry(unique_id):
        return _retry_in_progress_response(unique_id, already_running=True)

    kind, _ = download_state.lookup(unique_id)
    if kind in ('pending', 'queued'):
        return jsonify({
            'status': 'error',
            'code': 'job_active',
            'message': 'This download is still in progress.',
        }), 409

    zip_path = os.path.join(MUSIC_DIR, unique_id + '.zip')
    hist_entry = history.get(unique_id)
    if not os.path.isfile(zip_path):
        if hist_entry is not None or kind in ('completed', 'failed'):
            return jsonify({
                'status': 'error',
                'code': 'job_expired',
                'message': 'This download has already been cleaned up or has expired.',
            }), 410
        return jsonify({
            'status': 'error',
            'code': 'job_not_found',
            'message': 'This download is no longer available or has expired.',
        }), 404

    try:
        with zipfile.ZipFile(zip_path, 'r') as zf:
            zf.infolist()
    except (zipfile.BadZipFile, OSError):
        return jsonify({
            'status': 'error',
            'code': 'archive_corrupted',
            'message': 'The download archive is damaged or no longer available.',
        }), 410

    failed_tracks = download_state.failed_tracks(unique_id) or read_zip_failed_tracks(zip_path)
    if not failed_tracks:
        return jsonify({
            'status': 'error',
            'code': 'no_failed_tracks',
            'message': 'There are no failed songs left to retry.',
        }), 409

    storage_error = check_storage_for_retry(MUSIC_DIR, zip_path, len(failed_tracks))
    if storage_error:
        return jsonify({
            'status': 'error',
            'code': 'storage_full',
            'message': storage_error,
        }), 507

    data = request.get_json(silent=True) or {}
    req_audio = data.get('audio_format')
    req_lyrics = data.get('lyrics_format')
    req_output = data.get('output_format')

    audio_format = (hist_entry or {}).get('provider') or req_audio or 'youtube-music'
    lyrics_format = (hist_entry or {}).get('lyrics_format')
    if lyrics_format is None and 'lyrics_format' in data:
        lyrics_format = req_lyrics
    output_format = (
        (hist_entry or {}).get('format')
        or req_output
        or infer_zip_output_format(zip_path)
        or 'mp3'
    )

    if (
        audio_format not in VALID_AUDIO_PROVIDERS
        or output_format not in VALID_OUTPUT_FORMATS
        or (lyrics_format is not None and lyrics_format != '' and lyrics_format not in VALID_LYRICS_PROVIDERS)
    ):
        return jsonify({
            'status': 'error',
            'code': 'invalid_options',
            'message': 'Invalid input provided',
        }), 400

    # Keep the title and failed tracks cached in memory in case the server restarted.
    title = download_state.title(unique_id) or (hist_entry or {}).get('title') or read_zip_title(zip_path)
    if title:
        download_state.set_title(unique_id, title)
    if download_state.failed_tracks(unique_id) is None:
        download_state.mark_completed(unique_id, failed_tracks)

    initial_results = [
        {
            'title': track.get('title') or 'Unknown song',
            'url': track.get('url'),
            'status': 'pending',
        }
        for track in failed_tracks
    ]
    job = {
        'unique_id': unique_id,
        'is_retry': True,
        'failed_tracks': [dict(track) for track in failed_tracks],
        'audio_format': audio_format,
        'lyrics_format': lyrics_format,
        'output_format': output_format,
    }
    outcome, position = download_state.accept_retry(job, initial_results=initial_results)
    if outcome in ('already_running', 'already_queued'):
        return _retry_in_progress_response(unique_id, already_running=True)
    if outcome == 'active':
        return jsonify({
            'status': 'error',
            'code': 'job_active',
            'message': 'This download is still in progress.',
        }), 409
    if outcome == 'full':
        return jsonify({
            'status': 'error',
            'code': 'queue_full',
            'message': 'Download queue is full. Please try again later.',
        }), 429

    queued = outcome == 'queued'
    socketio.emit('retry_started', {
        'unique_id': unique_id,
        'queued': queued,
        'position': position,
        'songs_total': len(initial_results),
        'retry_results': initial_results,
    }, namespace='/')

    if not queued:
        start_download_job(job)
        return _retry_in_progress_response(unique_id, already_running=False)

    emit_queue_update()
    return _retry_in_progress_response(unique_id, already_running=False)


@search_bp.route('/api/search/<unique_id>', methods=['DELETE'])
def cancel_search(unique_id):
    outcome, was_retry = download_state.request_cancel_with_kind(unique_id)
    if outcome == 'queued':
        if was_retry:
            payload = {'unique_id': unique_id, 'url': job_download_url(unique_id)}
            title = download_state.title(unique_id)
            if title:
                payload['title'] = title
            failed_tracks = download_state.failed_tracks(unique_id)
            if failed_tracks:
                payload['failed_tracks'] = failed_tracks
            socketio.emit('download_complete', payload, namespace='/')
        else:
            history.finished(unique_id, 'cancelled')
        emit_queue_update()
        return jsonify({'status': 'success', 'cancelled': True})
    if outcome == 'running':
        cancel_running_job(unique_id)
        return jsonify({'status': 'success', 'cancelled': True, 'running': True}), 202
    return jsonify({
        'status': 'error',
        'message': 'Request is not running or queued.',
        'cancelled': False,
    }), 404
