"""Retry spotDL tracks that failed and describe the ones that still fail.

spotDL already does a little on its own: yt-dlp retries a broken HTTP
download up to 5 times, and spotDL tries each configured audio provider in
turn when a *search* finds nothing. It does not retry a track whose
download failed, and the app only passes one provider. So each failed
track gets one more attempt with the same provider and then one attempt
per fallback provider.
"""
import copy
import dataclasses
import os
import re
import zipfile

from spotdl.download.downloader import AUDIO_PROVIDERS

from app.config import VALID_OUTPUT_FORMATS, ytdlp_cli_args

# youtube-music first because it matches songs best. youtube comes second
# because mainstream tracks are much more likely to exist there than on
# SoundCloud (which often only has 30-second Go+ previews). bandcamp is left
# out because its search fails in spotDL 4.6.0 (KeyError 'view_count').
DEFAULT_FALLBACK_PROVIDERS = ('youtube-music', 'youtube', 'soundcloud')
YOUTUBE_PROVIDERS = frozenset({'youtube-music', 'youtube'})
DEFAULT_RETRY_DELAY_SECONDS = 3.0
MAX_RETRY_BACKOFF_SECONDS = 60.0
# A fallback attempt can take about a minute per song (youtube search is
# slow on the server), so a playlist where most songs fail would run into
# the one-hour job timeout. Only this many songs get the fallback attempts.
DEFAULT_FALLBACK_SONG_LIMIT = 30
MAX_FAILED_TRACKS = 500
FAILED_TRACKS_FILE = 'failed-songs.txt'

REASON_TEXT = {
    'not_found': 'Not found',
    'bot_blocked': 'Blocked by YouTube',
    'rate_limited': 'Rate limited',
    'download_failed': 'Download failed',
    'conversion_failed': 'Conversion failed',
    'metadata_failed': 'Metadata unavailable',
    'timed_out': 'Timed out',
}
_TEXT_TO_REASON = {label.casefold(): code for code, label in REASON_TEXT.items()}
_FAILED_LINE_RE = re.compile(
    r'^(?P<title>.+)\s+\((?P<reason>[^()]+)\)(?:\s+(?P<url>(?:https?://|spotify:)\S+))?\s*$'
)


def fallback_providers(primary, env=None):
    """Fallback providers from AUDIO_PROVIDER_FALLBACKS (comma-separated).

    An empty value turns the fallbacks off. Unknown names and the primary
    provider are skipped.
    """
    env = os.environ if env is None else env
    raw = env.get('AUDIO_PROVIDER_FALLBACKS')
    names = DEFAULT_FALLBACK_PROVIDERS if raw is None else [name.strip() for name in raw.split(',')]
    chain = []
    for name in names:
        if name in AUDIO_PROVIDERS and name != primary and name not in chain:
            chain.append(name)
    return chain


def retry_plan(primary, env=None):
    """The providers to try, in order, for tracks that failed the first time."""
    plan = [primary] if primary in AUDIO_PROVIDERS else []
    return plan + fallback_providers(primary, env)


def should_skip_provider_for_reason(provider, reason):
    """Avoid hammering YouTube again when a track was already bot-blocked there."""
    return reason == 'bot_blocked' and provider in YOUTUBE_PROVIDERS


def retry_delay(env=None):
    env = os.environ if env is None else env
    try:
        return max(0.0, float(env.get('RETRY_DELAY_SECONDS', DEFAULT_RETRY_DELAY_SECONDS)))
    except (TypeError, ValueError):
        return DEFAULT_RETRY_DELAY_SECONDS


def retry_backoff_delay(attempt, base_delay=None, env=None):
    """Exponential backoff delay in seconds for 1-based retry round ``attempt``."""
    base = retry_delay(env) if base_delay is None else max(0.0, float(base_delay))
    if base <= 0:
        return 0.0
    exponent = max(0, int(attempt) - 1)
    return min(base * (2 ** exponent), MAX_RETRY_BACKOFF_SECONDS)


def fallback_song_limit(env=None):
    env = os.environ if env is None else env
    try:
        return max(0, int(env.get('FALLBACK_SONG_LIMIT', DEFAULT_FALLBACK_SONG_LIMIT)))
    except (TypeError, ValueError):
        return DEFAULT_FALLBACK_SONG_LIMIT


_BOT_BLOCK_RE = re.compile(
    r"sign in to confirm|not a bot|confirm you['’]re not a bot|cookies-from-browser",
    re.IGNORECASE,
)
_RATE_LIMIT_RE = re.compile(
    r"\b429\b|too many requests|rate[- ]limit|http error 403",
    re.IGNORECASE,
)


def classify_error(text):
    """Map one of spotDL's error strings to a short reason code for the UI."""
    text = text or ''
    if 'LookupError' in text or 'No results found' in text:
        return 'not_found'
    if _BOT_BLOCK_RE.search(text):
        return 'bot_blocked'
    if _RATE_LIMIT_RE.search(text):
        return 'rate_limited'
    if 'FFmpegError' in text:
        return 'conversion_failed'
    if 'MetadataError' in text or 'reinitializ' in text or 'missing required fields' in text:
        return 'metadata_failed'
    return 'download_failed'


_LOOKUP_PAREN_SUFFIX_RE = re.compile(
    r"\s*[\(\[]"
    r"(?:"
    r"(?:from\s+[\"“”']?.*?[\"“”']?\s*(?:soundtrack|motion picture|original.*)?)"
    r"|(?:original\s+motion\s+picture\s+soundtrack)"
    r"|(?:(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?)"
    r"|(?:radio\s+edit|single\s+version|album\s+version|deluxe(?:\s+edition)?|bonus\s+track|explicit|mono|stereo)"
    r")"
    r"[\)\]]",
    re.IGNORECASE,
)
_LOOKUP_DASH_SUFFIX_RE = re.compile(
    r"\s+-\s+(?:"
    r"(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?"
    r"|radio\s+edit|single\s+version|album\s+version|deluxe(?:\s+edition)?|bonus\s+track|mono|stereo"
    r"|from\s+.*$"
    r")\s*$",
    re.IGNORECASE,
)


def clean_lookup_title(title):
    """Strip Remaster/Soundtrack/Edition suffixes that often break audio search."""
    if not title:
        return title
    cleaned = str(title)
    # Run iteratively in case a song has multiple trailing tags.
    for _ in range(3):
        updated = _LOOKUP_PAREN_SUFFIX_RE.sub('', cleaned)
        updated = _LOOKUP_DASH_SUFFIX_RE.sub('', updated)
        updated = re.sub(r'\s{2,}', ' ', updated).strip(' -')
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned or str(title).strip()


def relaxed_song(song):
    """Return a copy of ``song`` with a cleaned title for a relaxed lookup fallback."""
    name = getattr(song, 'name', None)
    if not name:
        return song
    cleaned = clean_lookup_title(name)
    if not cleaned or cleaned == name:
        return song
    if dataclasses.is_dataclass(song):
        return dataclasses.replace(song, name=cleaned)
    clone = copy.copy(song)
    clone.name = cleaned
    artist = getattr(clone, 'artist', None)
    if artist and hasattr(clone, 'display_name'):
        clone.display_name = f"{artist} - {cleaned}"
    return clone


# Kept short so the card and failed-songs.txt stay readable.
ERROR_TEXT_LIMIT = 180
_SECRET_RE = re.compile(
    r"(?i)(bearer\s+\S+|\b(?:access_?token|client_?secret|client_?token|token|key|sig|signature|auth|password)=[^&\s]+)"
)
_URL_QUERY_RE = re.compile(r"(https?://[^\s?#]+)[?#]\S*")
# yt-dlp appends long advice after the actual error ("Use --cookies ...").
_ADVICE_RE = re.compile(r"\s+(?:Use --cookies|See https?://|Also see https?://|Please report this issue).*$", re.S)


def short_error(text, limit=ERROR_TEXT_LIMIT):
    """A one-line, size-limited error text without tokens or URL query strings."""
    if text is None:
        return None
    text = ' '.join(str(text).split())
    text = re.sub(r'^(?:ERROR:\s*)+', '', text)
    text = _ADVICE_RE.sub('', text)
    text = _SECRET_RE.sub('[hidden]', text)
    text = _URL_QUERY_RE.sub(r'\1', text)
    text = text.strip()
    if not text:
        return None
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + '…'
    return text


def describe_exception(exc):
    """The innermost cause of ``exc``, e.g. yt-dlp's message behind spotDL's generic one."""
    seen = set()
    while exc.__cause__ is not None and id(exc) not in seen:
        seen.add(id(exc))
        exc = exc.__cause__
    message = str(exc).strip()
    detail = getattr(exc, 'error', None)
    if isinstance(detail, str) and detail.strip() and detail.strip() not in message:
        message = f"{message}: {detail.strip()}" if message else detail.strip()
    return short_error(message or type(exc).__name__)


def errors_by_url(errors, songs):
    """spotDL's error text per song, without the "<song url> - " prefix."""
    texts = {}
    for song in songs:
        if not song.url:
            continue
        prefix = f"{song.url} - "
        for error in errors:
            if error.startswith(prefix):
                texts[song.url] = short_error(error[len(prefix):])
    return texts


def reasons_by_url(errors, songs):
    """Reason codes for the songs that the given spotDL errors belong to.

    spotDL formats download errors as "<song url> - <Exception>: <message>".
    """
    reasons = {}
    for song in songs:
        if not song.url:
            continue
        prefix = f"{song.url} - "
        for error in errors:
            if error.startswith(prefix):
                reasons[song.url] = classify_error(error)
    return reasons


def track_label(song):
    artists = getattr(song, 'artists', None) or ([song.artist] if getattr(song, 'artist', None) else [])
    name = getattr(song, 'name', None)
    if name and artists:
        return f"{', '.join(artists)} - {name}"
    return getattr(song, 'display_name', None) or name or getattr(song, 'url', None) or 'Unknown song'


def failure_entry(song, reason, error=None):
    entry = {'title': track_label(song), 'reason': reason, 'url': getattr(song, 'url', None)}
    error = short_error(error)
    if error:
        entry['error'] = error
    return entry


def use_provider(downloader, name):
    """Point an existing Downloader at a different audio provider.

    This reuses the downloader's event loop, thread limit and settings, and
    only swaps the provider that spotDL's search and download step use.
    """
    from app.providers import patch_spotdl_providers

    patch_spotdl_providers()
    settings = downloader.settings
    settings['audio_providers'] = [name]
    yt_dlp_args = settings.get('yt_dlp_args') or ytdlp_cli_args()
    downloader.audio_providers = [
        AUDIO_PROVIDERS[name](
            output_format=settings['format'],
            cookie_file=settings.get('cookie_file'),
            search_query=settings.get('search_query'),
            filter_results=settings.get('filter_results', True),
            yt_dlp_args=yt_dlp_args,
        )
    ]


def failed_tracks_text(failed_tracks):
    lines = [f"These {len(failed_tracks)} songs could not be downloaded:", '']
    for track in failed_tracks:
        reason = REASON_TEXT.get(track['reason'], track['reason'])
        line = f"{track['title']} ({reason})"
        if track.get('url'):
            line += f" {track['url']}"
        lines.append(line)
        if track.get('error'):
            lines.append(f"    Error: {track['error']}")
    return '\n'.join(lines) + '\n'


def parse_failed_tracks_text(text):
    """Parse ``failed-songs.txt`` back into failed-track dicts."""
    if not text:
        return []
    tracks = []
    for raw_line in str(text).splitlines():
        if not raw_line.strip():
            continue
        if raw_line.startswith('    Error:'):
            if tracks:
                detail = short_error(raw_line[len('    Error:'):].strip())
                if detail:
                    tracks[-1]['error'] = detail
            continue
        stripped = raw_line.strip()
        if stripped.startswith('These ') and stripped.endswith('could not be downloaded:'):
            continue
        match = _FAILED_LINE_RE.match(stripped)
        if not match:
            continue
        raw_reason = match.group('reason').strip()
        if raw_reason in REASON_TEXT:
            reason = raw_reason
        else:
            reason = _TEXT_TO_REASON.get(raw_reason.casefold(), 'download_failed')
        entry = {
            'title': match.group('title').strip(),
            'reason': reason,
            'url': match.group('url') or None,
        }
        tracks.append(entry)
    return tracks[:MAX_FAILED_TRACKS]


def read_zip_failed_tracks(zip_path):
    """Read and parse ``failed-songs.txt`` from a finished job ZIP, or return None."""
    try:
        with zipfile.ZipFile(zip_path, 'r') as archive:
            if FAILED_TRACKS_FILE not in archive.namelist():
                return None
            raw = archive.read(FAILED_TRACKS_FILE).decode('utf-8', errors='replace')
    except (OSError, zipfile.BadZipFile, KeyError):
        return None
    tracks = parse_failed_tracks_text(raw)
    return tracks or None


def infer_zip_output_format(zip_path):
    """Infer audio output format (e.g. 'mp3', 'flac') from files inside a ZIP."""
    try:
        with zipfile.ZipFile(zip_path, 'r') as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                _, ext = os.path.splitext(info.filename)
                candidate = ext.lstrip('.').lower()
                if candidate in VALID_OUTPUT_FORMATS:
                    return candidate
    except (OSError, zipfile.BadZipFile):
        return None
    return None
