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

# Pending downloads used to expire via a one-hour Redis TTL. Keep that limit so a
# hung worker cannot hold a concurrency slot until the process restarts.
PENDING_TTL_SECONDS = int(os.environ.get('PENDING_TTL_SECONDS', 3600))

VALID_AUDIO_PROVIDERS = {'youtube-music', 'youtube', 'soundcloud', 'bandcamp', 'piped', 'yt-dlp'}
VALID_LYRICS_PROVIDERS = {'musixmatch', 'genius', 'azlyrics', 'synced'}
VALID_OUTPUT_FORMATS = {'mp3', 'm4a', 'wav', 'flac', 'ogg', 'opus'}


def retention_seconds():
    return int(os.getenv('CLEANUP_RETENTION_DAYS', '14')) * 86400


def load_queue_limit():
    try:
        parsed = int(os.environ.get('MAX_QUEUED_REQUESTS', 20))
    except (TypeError, ValueError):
        return 20
    return max(0, parsed)


DEFAULT_SPOTDL_THREADS = 2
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
