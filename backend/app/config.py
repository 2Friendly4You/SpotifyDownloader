import os
import platform
import secrets
import shlex

SECRET_KEY = os.environ.get('FLASK_SECRET_KEY')
if not SECRET_KEY:
    SECRET_KEY = secrets.token_hex(32)
    print("WARNING: Using randomly generated secret key. Set FLASK_SECRET_KEY environment variable for persistence.")

ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD')
if not ADMIN_PASSWORD:
    print("WARNING: ADMIN_PASSWORD environment variable not set. Admin panel will be inaccessible.")
    ADMIN_PASSWORD = secrets.token_hex(32)

MUSIC_DIR = os.environ.get(
    'MUSIC_DIR',
    "C:/SpotifyDownloader/music/" if platform.system() == 'Windows' else "/var/www/SpotifyDownloader/"
)
SEARCHES_FILE = os.environ.get('SEARCHES_FILE', 'searches.json')

# Progress-based idle timeout and hard runtime ceiling for running jobs.
# PENDING_TTL_SECONDS is kept as a backwards-compatible alias for JOB_IDLE_TIMEOUT_SECONDS.
DEFAULT_JOB_IDLE_TIMEOUT_SECONDS = 3600.0
DEFAULT_JOB_MAX_RUNTIME_SECONDS = 28800.0
DEFAULT_JOB_TIMEOUT_GRACE_SECONDS = 15.0
PENDING_TTL_SECONDS = int(os.environ.get('PENDING_TTL_SECONDS', int(DEFAULT_JOB_IDLE_TIMEOUT_SECONDS)))

VALID_AUDIO_PROVIDERS = {'youtube-music', 'youtube', 'soundcloud', 'bandcamp', 'piped', 'yt-dlp'}
VALID_LYRICS_PROVIDERS = {'none', 'musixmatch', 'genius', 'azlyrics', 'synced'}
VALID_OUTPUT_FORMATS = {'mp3', 'm4a', 'wav', 'flac', 'ogg', 'opus'}


def retention_seconds():
    return int(os.getenv('CLEANUP_RETENTION_DAYS', '14')) * 86400


def load_queue_limit():
    try:
        parsed = int(os.environ.get('MAX_QUEUED_REQUESTS', 20))
    except (TypeError, ValueError):
        return 20
    return max(0, parsed)


DEFAULT_SPOTDL_THREADS = 4
DEFAULT_METADATA_THREADS = 4
DEFAULT_SPOTIFY_CACHE_TTL_SECONDS = 3600.0
DEFAULT_MAX_CONCURRENT_YOUTUBE_DOWNLOADS = 4
DEFAULT_YOUTUBE_THROTTLE_MAX_DELAY = 30.0
DEFAULT_YOUTUBE_THROTTLE_RECOVERY_SUCCESSES = 5
DEFAULT_YOUTUBE_THROTTLE_RECOVERY_SECONDS = 120.0
DEFAULT_SOUNDCLOUD_ALBUM_LOOKUP_LIMIT = 0
DEFAULT_LYRICS_TIMEOUT_SECONDS = 5.0
DEFAULT_YTDLP_SLEEP_REQUESTS = 1.0
DEFAULT_YTDLP_RETRIES = 3
DEFAULT_YTDLP_SOCKET_TIMEOUT = 30.0


def _env_int(env, name, default, minimum=0):
    raw = env.get(name)
    if raw is None or str(raw).strip() == '':
        return default
    try:
        return max(minimum, int(raw))
    except (TypeError, ValueError):
        return default


def _env_float(env, name, default, minimum=0.0):
    raw = env.get(name)
    if raw is None or str(raw).strip() == '':
        return default
    try:
        return max(minimum, float(raw))
    except (TypeError, ValueError):
        return default


def spotdl_threads(env=None):
    """Number of parallel track downloads inside one spotDL job."""
    env = os.environ if env is None else env
    return _env_int(env, 'SPOTDL_THREADS', DEFAULT_SPOTDL_THREADS, minimum=1)


def metadata_threads(env=None):
    """Number of parallel Spotify metadata lookups inside one playlist job."""
    env = os.environ if env is None else env
    return _env_int(env, 'METADATA_THREADS', DEFAULT_METADATA_THREADS, minimum=1)


def spotify_cache_ttl_seconds(env=None):
    """TTL in seconds for cached Spotify web-player hashes and metadata lookups."""
    env = os.environ if env is None else env
    return _env_float(env, 'SPOTIFY_CACHE_TTL_SECONDS', DEFAULT_SPOTIFY_CACHE_TTL_SECONDS, minimum=0.0)


def nginx_accel_redirect_prefix(env=None):
    """Internal nginx prefix for X-Accel-Redirect ZIP delivery, or empty when disabled."""
    env = os.environ if env is None else env
    raw = (env.get('NGINX_ACCEL_REDIRECT_PREFIX') or '').strip().rstrip('/')
    if not raw:
        return ''
    return raw if raw.startswith('/') else f'/{raw}'


def soundcloud_album_lookup_limit(env=None):
    """Max SoundCloud search hits for which extra album lookups are performed."""
    env = os.environ if env is None else env
    return _env_int(env, 'SOUNDCLOUD_ALBUM_LOOKUP_LIMIT', DEFAULT_SOUNDCLOUD_ALBUM_LOOKUP_LIMIT, minimum=0)


def lyrics_timeout_seconds(env=None):
    """Max seconds to wait for optional lyrics lookup per song."""
    env = os.environ if env is None else env
    return _env_float(env, 'LYRICS_TIMEOUT_SECONDS', DEFAULT_LYRICS_TIMEOUT_SECONDS, minimum=0.0)


def max_concurrent_youtube_downloads(env=None):
    """Global cap on concurrent YouTube extractions/downloads across all jobs."""
    env = os.environ if env is None else env
    return _env_int(env, 'MAX_CONCURRENT_YOUTUBE_DOWNLOADS', DEFAULT_MAX_CONCURRENT_YOUTUBE_DOWNLOADS, minimum=1)


def youtube_throttle_max_delay(env=None):
    """Upper cap in seconds for AIMD adaptive YouTube request delay."""
    env = os.environ if env is None else env
    return _env_float(env, 'YOUTUBE_THROTTLE_MAX_DELAY', DEFAULT_YOUTUBE_THROTTLE_MAX_DELAY, minimum=0.0)


def youtube_throttle_recovery_successes(env=None):
    """Consecutive YouTube successes required before stepping AIMD throttle back."""
    env = os.environ if env is None else env
    return _env_int(env, 'YOUTUBE_THROTTLE_RECOVERY_SUCCESSES', DEFAULT_YOUTUBE_THROTTLE_RECOVERY_SUCCESSES, minimum=1)


def youtube_throttle_recovery_seconds(env=None):
    """Seconds without a YouTube block before stepping AIMD throttle back."""
    env = os.environ if env is None else env
    return _env_float(env, 'YOUTUBE_THROTTLE_RECOVERY_SECONDS', DEFAULT_YOUTUBE_THROTTLE_RECOVERY_SECONDS, minimum=1.0)


def job_idle_timeout_seconds(env=None):
    """Seconds without meaningful progress before a running job times out.

    Falls back to the legacy ``PENDING_TTL_SECONDS`` variable when
    ``JOB_IDLE_TIMEOUT_SECONDS`` is unset.
    """
    env = os.environ if env is None else env
    raw = env.get('JOB_IDLE_TIMEOUT_SECONDS')
    if raw is not None and str(raw).strip() != '':
        return _env_float(env, 'JOB_IDLE_TIMEOUT_SECONDS', DEFAULT_JOB_IDLE_TIMEOUT_SECONDS, minimum=0.1)
    legacy = env.get('PENDING_TTL_SECONDS')
    if legacy is not None and str(legacy).strip() != '':
        return _env_float(env, 'PENDING_TTL_SECONDS', DEFAULT_JOB_IDLE_TIMEOUT_SECONDS, minimum=0.1)
    return DEFAULT_JOB_IDLE_TIMEOUT_SECONDS


def job_max_runtime_seconds(env=None):
    """Hard ceiling in seconds from a job's real start regardless of progress."""
    env = os.environ if env is None else env
    return _env_float(env, 'JOB_MAX_RUNTIME_SECONDS', DEFAULT_JOB_MAX_RUNTIME_SECONDS, minimum=0.1)


def job_timeout_grace_seconds(env=None):
    """Grace period in seconds for a timed-out worker thread to finish partial-ZIP rescue."""
    env = os.environ if env is None else env
    return _env_float(env, 'JOB_TIMEOUT_GRACE_SECONDS', DEFAULT_JOB_TIMEOUT_GRACE_SECONDS, minimum=0.0)


def ytdlp_pot_provider_url(env=None):
    """Base URL of the bgutil PO-Token HTTP server, or empty string when disabled."""
    env = os.environ if env is None else env
    return (env.get('YTDLP_POT_PROVIDER_URL') or '').strip()


def ytdlp_sleep_requests(env=None):
    env = os.environ if env is None else env
    return _env_float(env, 'YTDLP_SLEEP_REQUESTS', DEFAULT_YTDLP_SLEEP_REQUESTS, minimum=0.0)


def ytdlp_retries(env=None):
    env = os.environ if env is None else env
    return _env_int(env, 'YTDLP_RETRIES', DEFAULT_YTDLP_RETRIES, minimum=0)


def ytdlp_socket_timeout(env=None):
    env = os.environ if env is None else env
    return _env_float(env, 'YTDLP_SOCKET_TIMEOUT', DEFAULT_YTDLP_SOCKET_TIMEOUT, minimum=0.0)


def ytdlp_extractor_args(env=None):
    """yt-dlp extractor_args dict (currently PO-Token HTTP provider when configured)."""
    pot_url = ytdlp_pot_provider_url(env)
    if not pot_url:
        return {}
    return {
        'youtubepot-bgutilhttp': {
            'base_url': [pot_url],
        }
    }


def ytdlp_cli_args(env=None):
    """CLI argument string passed to spotDL's ``yt_dlp_args`` setting."""
    env = os.environ if env is None else env
    parts = []
    pot_url = ytdlp_pot_provider_url(env)
    if pot_url:
        parts.extend(['--extractor-args', shlex.quote(f'youtubepot-bgutilhttp:base_url={pot_url}')])
    sleep_req = ytdlp_sleep_requests(env)
    if sleep_req > 0:
        parts.extend(['--sleep-requests', f'{sleep_req:g}'])
    retries = ytdlp_retries(env)
    parts.extend(['--retries', str(retries)])
    timeout = ytdlp_socket_timeout(env)
    if timeout > 0:
        parts.extend(['--socket-timeout', f'{timeout:g}'])
    extra = (env.get('YTDLP_EXTRA_ARGS') or '').strip()
    if extra:
        parts.append(extra)
    return ' '.join(parts) or None


def ytdlp_python_opts(env=None):
    """Options dict merged into ``yt_dlp.YoutubeDL`` for direct YouTube downloads."""
    env = os.environ if env is None else env
    opts = {
        'retries': ytdlp_retries(env),
    }
    sleep_req = ytdlp_sleep_requests(env)
    if sleep_req > 0:
        opts['sleep_interval_requests'] = sleep_req
    timeout = ytdlp_socket_timeout(env)
    if timeout > 0:
        opts['socket_timeout'] = timeout
    extractor_args = ytdlp_extractor_args(env)
    if extractor_args:
        opts['extractor_args'] = extractor_args
    return opts
