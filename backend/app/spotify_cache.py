"""Thread-safe caching for spotDL's SpotipyFree / spotapi Spotify client.

SpotipyFree creates a brand-new ``spotapi.Song`` / ``Artist`` / ``PublicAlbum``
/ ``PublicPlaylist`` object on every API call. Each one instantiates a fresh
``spotapi.BaseClient`` that fetches ``open.spotify.com``, ``/api/token``,
``clienttoken.spotify.com``, and ~74 web-player JS chunk files (~7.4 MB) just
to extract a single GraphQL ``sha256Hash`` and auth token.

This module shares the web-player hashes and anonymous session tokens across
``BaseClient`` instances (with TTL + automatic refresh on 401/hash miss), gives
each thread its own ``TLSClient`` so concurrent metadata threads never race on
spotapi's shared mutable default client, and caches repeated ``artist()`` and
``album()`` lookups.
"""
import collections
import copy
import logging
import threading
import time

from app.config import spotify_cache_ttl_seconds

logger = logging.getLogger(__name__)

_install_lock = threading.Lock()
_installed = False

_bootstrap_lock = threading.RLock()
_state_lock = threading.Lock()
_thread_local = threading.local()

_HASH_STATE = {
    'js_pack': None,
    'client_version': None,
    'raw_hashes': None,
    'fetched_at': 0.0,
}

_AUTH_STATE = {
    'access_token': None,
    'access_token_expires_at_ms': 0.0,
    'client_id': None,
    'device_id': None,
    'client_token': None,
    'client_token_fetched_at': 0.0,
}

_CLIENT_TOKEN_TTL_SECONDS = 1800.0
_METADATA_CACHE_MAX_ENTRIES = 512


class _TTLCache:
    """Small thread-safe LRU+TTL cache for immutable/copied metadata dicts."""

    def __init__(self, maxsize=_METADATA_CACHE_MAX_ENTRIES, clock=time.monotonic):
        self._lock = threading.Lock()
        self._maxsize = maxsize
        self._clock = clock
        self._items = collections.OrderedDict()

    def get(self, key, ttl):
        if ttl <= 0:
            return None
        now = self._clock()
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if now >= expires_at:
                self._items.pop(key, None)
                return None
            self._items.move_to_end(key)
            return copy.deepcopy(value)

    def set(self, key, value, ttl):
        if ttl <= 0 or value is None:
            return
        expires_at = self._clock() + ttl
        with self._lock:
            self._items[key] = (expires_at, copy.deepcopy(value))
            self._items.move_to_end(key)
            while len(self._items) > self._maxsize:
                self._items.popitem(last=False)

    def clear(self):
        with self._lock:
            self._items.clear()


_artist_cache = _TTLCache()
_album_cache = _TTLCache()


def clear_spotify_cache():
    """Clear cached hashes, tokens, and metadata (used in tests and on auth resets)."""
    with _state_lock:
        for key in _HASH_STATE:
            _HASH_STATE[key] = 0.0 if key == 'fetched_at' else None
        for key in _AUTH_STATE:
            _AUTH_STATE[key] = 0.0 if key.endswith(('_ms', '_at')) else None
    _artist_cache.clear()
    _album_cache.clear()


def _is_defined(value, undefined_sentinel):
    return value is not None and value is not undefined_sentinel


def _hydrate_hashes(base_client, undefined_sentinel, now=None):
    ttl = spotify_cache_ttl_seconds()
    if ttl <= 0:
        return False
    now = time.monotonic() if now is None else now
    with _state_lock:
        if (
            _HASH_STATE['raw_hashes']
            and _HASH_STATE['client_version']
            and (now - _HASH_STATE['fetched_at']) < ttl
        ):
            base_client.js_pack = _HASH_STATE['js_pack'] or base_client.js_pack
            base_client.client_version = _HASH_STATE['client_version']
            base_client.raw_hashes = _HASH_STATE['raw_hashes']
            return True
    return False


def _hydrate_auth(base_client, undefined_sentinel, now_mono=None, now_wall_ms=None):
    ttl = spotify_cache_ttl_seconds()
    if ttl <= 0:
        return False
    now_mono = time.monotonic() if now_mono is None else now_mono
    now_wall_ms = time.time() * 1000.0 if now_wall_ms is None else now_wall_ms
    skew_ms = getattr(base_client, '_REFRESH_SKEW_MS', 30_000)
    with _state_lock:
        token = _AUTH_STATE['access_token']
        expires_ms = _AUTH_STATE['access_token_expires_at_ms']
        if token and (not expires_ms or now_wall_ms + skew_ms < expires_ms):
            base_client.access_token = token
            base_client.access_token_expires_at_ms = expires_ms
            if _AUTH_STATE['client_id']:
                base_client.client_id = _AUTH_STATE['client_id']
            if _AUTH_STATE['device_id'] is not None:
                base_client.device_id = _AUTH_STATE['device_id']
            if _HASH_STATE['client_version'] and not _is_defined(base_client.client_version, undefined_sentinel):
                base_client.client_version = _HASH_STATE['client_version']
            if (
                _AUTH_STATE['client_token']
                and (now_mono - _AUTH_STATE['client_token_fetched_at']) < min(ttl, _CLIENT_TOKEN_TTL_SECONDS)
            ):
                base_client.client_token = _AUTH_STATE['client_token']
            return True
    return False


def _store_hashes(base_client, undefined_sentinel):
    with _state_lock:
        if _is_defined(base_client.js_pack, undefined_sentinel):
            _HASH_STATE['js_pack'] = base_client.js_pack
        if _is_defined(base_client.client_version, undefined_sentinel):
            _HASH_STATE['client_version'] = base_client.client_version
        if _is_defined(base_client.raw_hashes, undefined_sentinel):
            _HASH_STATE['raw_hashes'] = base_client.raw_hashes
            _HASH_STATE['fetched_at'] = time.monotonic()


def _store_auth(base_client, undefined_sentinel):
    with _state_lock:
        if _is_defined(base_client.access_token, undefined_sentinel):
            _AUTH_STATE['access_token'] = base_client.access_token
            _AUTH_STATE['access_token_expires_at_ms'] = float(
                getattr(base_client, 'access_token_expires_at_ms', 0.0) or 0.0
            )
        if _is_defined(base_client.client_id, undefined_sentinel):
            _AUTH_STATE['client_id'] = base_client.client_id
        if _is_defined(base_client.device_id, undefined_sentinel):
            _AUTH_STATE['device_id'] = base_client.device_id
        if _is_defined(base_client.client_version, undefined_sentinel):
            _HASH_STATE['client_version'] = base_client.client_version
        if _is_defined(base_client.client_token, undefined_sentinel):
            _AUTH_STATE['client_token'] = base_client.client_token
            _AUTH_STATE['client_token_fetched_at'] = time.monotonic()


def _get_thread_tls_client(tls_client_cls, template_client):
    """Return a per-thread TLSClient so concurrent lookups never race on one session."""
    client = getattr(_thread_local, 'tls_client', None)
    if client is None:
        impersonate = getattr(template_client, 'impersonate', 'chrome120')
        auto_retries = max(0, int(getattr(template_client, 'auto_retries', 4)) - 1)
        client = tls_client_cls(impersonate, '', auto_retries=auto_retries)
        _thread_local.tls_client = client
    return client


def _normalize_spotify_id(value):
    text = str(value or '').strip()
    if '/' in text:
        text = text.split('/')[-1]
    if '?' in text:
        text = text.split('?', 1)[0]
    if ':' in text:
        text = text.split(':')[-1]
    return text


def install_spotify_cache():
    """Patch spotapi.BaseClient and SpotipyFree.Spotify in-place for shared caching.

    Safe to call multiple times. Does nothing if spotapi / SpotipyFree are not
    installed (e.g. if spotDL is using a different backend).
    """
    global _installed
    with _install_lock:
        if _installed:
            return True
        try:
            import spotapi.client as spotapi_client
            from spotapi.http.request import TLSClient
            from spotapi.types.alias import _Undefined
            from SpotipyFree import Spotify as FreeSpotify
        except ImportError:
            logger.debug("spotapi or SpotipyFree not available; skipping Spotify cache patch")
            return False

        BaseClient = spotapi_client.BaseClient
        orig_init = BaseClient.__init__
        orig_get_session = BaseClient.get_session
        orig_get_auth_vars = BaseClient._get_auth_vars
        orig_get_client_token = BaseClient.get_client_token
        orig_get_sha256_hash = BaseClient.get_sha256_hash
        orig_part_hash = BaseClient.part_hash
        orig_handle_auth_failure = BaseClient._handle_auth_failure

        def cached_init(self, client, language="en"):
            # Use a thread-local TLSClient for anonymous calls (SpotipyFree passes the
            # class-default shared TLSClient) to avoid cross-thread races and atexit leaks.
            tls_client = _get_thread_tls_client(TLSClient, client) if isinstance(client, TLSClient) else client
            self.client = tls_client
            self.language = language
            self.client.authenticate = lambda kwargs: self._auth_rule(kwargs)
            self.client.on_auth_failure = lambda resp: self._handle_auth_failure(resp)

            import re
            match = re.search(r"\d+", self.client.impersonate)
            self.browser_version = match.group() if match else "120"
            self.client.headers.update({
                "Content-Type": "application/json;charset=UTF-8",
                "User-Agent": (
                    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    f"(KHTML, like Gecko) Chrome/{self.browser_version}.0.0.0 Safari/537.36"
                ),
                "Sec-Ch-Ua": (
                    f'"Chromium";v="{self.browser_version}", '
                    f'"Not(A:Brand";v="24", "Google Chrome";v="{self.browser_version}"'
                ),
            })
            _hydrate_hashes(self, _Undefined)
            _hydrate_auth(self, _Undefined)

        def cached_get_session(self):
            with _bootstrap_lock:
                _hydrate_hashes(self, _Undefined)
                if (
                    _hydrate_auth(self, _Undefined)
                    and _is_defined(self.client_version, _Undefined)
                    and _is_defined(self.js_pack, _Undefined)
                ):
                    return
                orig_get_session(self)
                _store_hashes(self, _Undefined)
                _store_auth(self, _Undefined)

        def cached_get_auth_vars(self):
            with _bootstrap_lock:
                if _hydrate_auth(self, _Undefined):
                    return
                orig_get_auth_vars(self)
                _store_auth(self, _Undefined)

        def cached_get_client_token(self):
            with _bootstrap_lock:
                if _hydrate_auth(self, _Undefined) and _is_defined(self.client_token, _Undefined):
                    return
                orig_get_client_token(self)
                _store_auth(self, _Undefined)

        def cached_get_sha256_hash(self):
            with _bootstrap_lock:
                if _hydrate_hashes(self, _Undefined):
                    return
                orig_get_sha256_hash(self)
                _store_hashes(self, _Undefined)
                _store_auth(self, _Undefined)

        def cached_part_hash(self, name):
            try:
                return orig_part_hash(self, name)
            except (IndexError, ValueError):
                # Spotify may have rotated its web-player JS bundles: refresh once.
                with _state_lock:
                    _HASH_STATE['raw_hashes'] = None
                    _HASH_STATE['js_pack'] = None
                    _HASH_STATE['fetched_at'] = 0.0
                self.raw_hashes = _Undefined
                self.js_pack = _Undefined
                return orig_part_hash(self, name)

        def cached_handle_auth_failure(self, resp):
            with _bootstrap_lock:
                if resp.status_code == 401:
                    with _state_lock:
                        _AUTH_STATE['access_token'] = None
                        _AUTH_STATE['access_token_expires_at_ms'] = 0.0
                elif resp.status_code == 400:
                    try:
                        headers = {k.lower(): v for k, v in resp.raw.headers.items()}
                    except Exception:
                        headers = {}
                    if headers.get("client-token-error") == "INVALID_CLIENTTOKEN":
                        with _state_lock:
                            _AUTH_STATE['client_token'] = None
                            _AUTH_STATE['client_token_fetched_at'] = 0.0
                handled = orig_handle_auth_failure(self, resp)
                if handled:
                    _store_auth(self, _Undefined)
                return handled

        BaseClient.__init__ = cached_init
        BaseClient.get_session = cached_get_session
        BaseClient._get_auth_vars = cached_get_auth_vars
        BaseClient.get_client_token = cached_get_client_token
        BaseClient.get_sha256_hash = cached_get_sha256_hash
        BaseClient.part_hash = cached_part_hash
        BaseClient._handle_auth_failure = cached_handle_auth_failure

        # Cache repeated artist() and album() metadata lookups on SpotipyFree.Spotify.
        orig_artist = FreeSpotify.artist
        orig_album = FreeSpotify.album

        def cached_artist(self, artistId, *args, **kwargs):
            ttl = spotify_cache_ttl_seconds()
            key = _normalize_spotify_id(artistId)
            cached = _artist_cache.get(key, ttl)
            if cached is not None:
                return cached
            result = orig_artist(self, artistId, *args, **kwargs)
            _artist_cache.set(key, result, ttl)
            return result

        def cached_album(self, albumId, *args, **kwargs):
            ttl = spotify_cache_ttl_seconds()
            key = _normalize_spotify_id(albumId)
            cached = _album_cache.get(key, ttl)
            if cached is not None:
                return cached
            result = orig_album(self, albumId, *args, **kwargs)
            _album_cache.set(key, result, ttl)
            return result

        FreeSpotify.artist = cached_artist
        FreeSpotify.album = cached_album
        # Keep reference to original init to avoid unused warning / aid debugging.
        BaseClient._orig_init = orig_init

        _installed = True
        logger.info("Installed Spotify BaseClient and metadata cache")
        return True
