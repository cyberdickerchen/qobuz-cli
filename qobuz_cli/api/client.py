"""
Enhanced API client with compression for metadata and circuit breaker protection.
"""

import asyncio
import hashlib
import logging
import time
import unicodedata
from collections.abc import AsyncGenerator
from typing import Any

import aiohttp
from rich.markup import escape

from qobuz_cli.exceptions import (
    AuthenticationError,
    InvalidAppIdError,
    InvalidAppSecretError,
    InvalidQualityError,
    QobuzCliError,
)
from qobuz_cli.utils.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerError,
    CircuitState,
)
from qobuz_cli.utils.formatting import describe_error

from .auth import QobuzAuthenticator
from .rate_limiter import AdaptiveRateLimiter

log = logging.getLogger(__name__)

# Any track will do; also used to test app secrets.
PROBE_TRACK_ID = 5966783


def _is_expected_client_error(exc: BaseException) -> bool:
    """
    Returns True for errors that mean the API responded but rejected the
    request for client-side reasons (auth/quality/4xx). These must not count as
    circuit-breaker failures -- the service itself is healthy.
    """
    if isinstance(
        exc,
        (
            AuthenticationError,
            InvalidAppIdError,
            InvalidAppSecretError,
            InvalidQualityError,
        ),
    ):
        return True
    if isinstance(exc, aiohttp.ClientResponseError):
        return 400 <= exc.status < 500 and exc.status != 429
    return False


def _is_transient(exc: BaseException) -> bool:
    """True for failures that may pass: network, timeout, 5xx, 429, no JSON."""
    return isinstance(
        exc, (aiohttp.ClientError, TimeoutError, ValueError)
    ) and not _is_expected_client_error(exc)


class QobuzAPIClient:
    """
    Optimized async client for the Qobuz JSON API (v0.2).

    Features:
    - Compression for JSON/metadata responses (not audio files)
    - Circuit breaker for API resilience
    - Adaptive rate limiting
    - Connection pooling
    """

    BASE_URL = "https://www.qobuz.com/api.json/0.2/"

    def __init__(self, app_id: str, secrets: list[str], max_workers: int = 8):
        """
        Initializes the API client.

        Args:
            app_id: 9-digit Qobuz application ID from the web player.
            secrets: List of potential app secrets scraped from the web player.
            max_workers: The number of concurrent workers, used to tune the
            connection pool.
        """
        self.app_id: str = str(app_id)
        self.secrets: list[str] = secrets
        self.max_workers = max_workers

        # State set by the authenticator
        self.app_secret: str | None = None
        self.user_auth_token: str | None = None

        self._session: aiohttp.ClientSession | None = None
        self._rate_limiter = AdaptiveRateLimiter()
        self._authenticator = QobuzAuthenticator(self)

        # Circuit breaker for API resilience
        self._circuit_breaker = CircuitBreaker(
            failure_threshold=5,
            recovery_timeout=30,
            success_threshold=2,
            ignore_predicate=_is_expected_client_error,
        )
        self._slots = asyncio.Semaphore(max_workers)
        self._outage_start: float | None = None  # first failure since an answer
        self._outage_error: Exception | None = None
        self._outage_reported = False
        # Items in a row that failed per endpoint although the service was up.
        self._broken_items: dict[str, int] = {}

    @property
    def authenticator(self) -> QobuzAuthenticator:
        """Provides access to the authentication helper."""
        return self._authenticator

    async def _initialize_session(self) -> None:
        """Ensures an active aiohttp session is available with compression enabled."""
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                limit=self.max_workers * 2,
                limit_per_host=self.max_workers,
                ttl_dns_cache=300,
                enable_cleanup_closed=True,
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                headers=self._default_headers(),
                # No limit on the total time or on "connect": both include waiting
                # for a free connection, so a long queue of lookups (a 400-track
                # box set) would time out although the server answers.
                timeout=aiohttp.ClientTimeout(
                    total=None, sock_connect=15, sock_read=30
                ),
            )

    def _default_headers(self) -> dict[str, str]:
        """
        Browser-equivalent headers for the Qobuz web-player origin.

        Sending the full Client Hints / Sec-Fetch set (matching a real Chrome
        session) makes requests indistinguishable from the official web player,
        which avoids the WAF 403s and app-id bans that a bare User-Agent
        triggers. The User-Agent MUST stay consistent with the Sec-Ch-Ua brand
        list or the mismatch itself becomes a fingerprinting signal.
        """
        return {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Origin": "https://play.qobuz.com",
            "Referer": "https://play.qobuz.com/",
            "Sec-Ch-Ua": (
                '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"'
            ),
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-site",
            "X-App-Id": self.app_id,
        }

    async def close(self) -> None:
        """Gracefully closes the aiohttp session."""
        if self._session and not self._session.closed:
            await self._session.close()

    def _prepare_get_file_url_params(
        self, track_id: str, format_id: int, secret_override: str | None = None
    ) -> dict[str, Any]:
        """
        Builds the signed parameter dictionary for the 'track/getFileUrl' endpoint.
        """
        if format_id not in (5, 6, 7, 27):
            raise InvalidQualityError(
                f"Invalid format_id: {format_id}. Must be one of 5, 6, 7, or 27."
            )

        unix_ts = int(time.time())
        secret = secret_override or self.app_secret
        if not secret:
            raise InvalidAppSecretError(
                "App secret has not been configured. Cannot sign request."
            )

        sig_str = (
            f"trackgetFileUrlformat_id{format_id}intentstreamtrack_id"
            f"{track_id}{unix_ts}{secret}"
        )
        request_sig = hashlib.md5(sig_str.encode("utf-8")).hexdigest()  # noqa: S324

        return {
            "request_ts": unix_ts,
            "request_sig": request_sig,
            "track_id": track_id,
            "format_id": format_id,
            "intent": "stream",
        }

    # Failed attempts after which a call checks whether only it fails.
    MAX_API_ATTEMPTS = 5
    # How long to wait for a service that answers no call at all, in seconds. All
    # calls share this limit; once it is over, those still queued fail at once.
    OUTAGE_PATIENCE = 600.0
    RETRY_DELAY = 1.0

    async def api_call(self, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        """
        Makes an authenticated API call with rate limiting and a circuit breaker.

        Transient failures (HTTP 429, 5xx, network and timeout errors) are
        retried. If the service is down for everyone, the call waits for it.
        Client-side 4xx errors are raised immediately.
        """
        await self._initialize_session()

        failures = 0
        is_last_try = False
        delay = self.RETRY_DELAY
        while True:
            pause = delay
            try:
                # The slot comes first: calls queued for one notice an open breaker.
                async with self._slots, self._circuit_breaker:
                    result = await self._do_request(endpoint, kwargs)
                self._note_answer()
                self._broken_items.pop(endpoint, None)
                return result
            except CircuitBreakerError as e:
                error: Exception = self._outage_error or e
                pause = self._circuit_breaker.seconds_until_retry + 0.1
            except Exception as e:
                if not _is_transient(e):
                    if _is_expected_client_error(e):
                        self._note_answer()
                    raise
                error = self._outage_error = e
                if is_last_try or self._broken_items.get(endpoint, 0) >= 3:
                    # Several items in a row: this endpoint is down on its own, so
                    # don't spend the retries on every item that follows.
                    self._broken_items[endpoint] = (
                        self._broken_items.get(endpoint, 0) + 1
                    )
                    self._circuit_breaker.reset()
                    raise
                failures += 1
                delay = min(delay * 2, 30.0)
                log.debug(f"Transient failure on {endpoint}: {describe_error(e)}")
                if failures >= self.MAX_API_ATTEMPTS:
                    # Down for everyone, or is it just this item? One more try, in
                    # case the service has only just come back.
                    is_last_try = await self._is_service_up()

            now = time.monotonic()
            if self._outage_start is None:
                self._outage_start = now
            remaining = self._outage_start + self.OUTAGE_PATIENCE - now
            if remaining <= 0:
                raise error
            if (
                self._circuit_breaker.state != CircuitState.CLOSED
                and not self._outage_reported
            ):
                self._outage_reported = True
                log.warning(
                    f"[yellow]⚠ Qobuz is not answering ({escape(describe_error(error))}"
                    f"). Waiting for about {self.OUTAGE_PATIENCE / 60:.0f} minutes."
                    "[/yellow]"
                )
            await asyncio.sleep(min(pause, remaining))

    async def _is_service_up(self) -> bool:
        """Checks with a request for a different item whether the API answers."""
        try:
            async with self._slots:
                await self._do_request("track/get", {"track_id": PROBE_TRACK_ID})
        except Exception as e:
            if not _is_expected_client_error(e):
                return False
        self._note_answer()
        self._circuit_breaker.reset()
        return True

    def _note_answer(self) -> None:
        """Records that the service is up."""
        self._outage_start = None
        self._outage_error = None
        self._outage_reported = False

    async def _do_request(
        self, endpoint: str, kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        """Performs one rate-limited HTTP request and parses the JSON body."""
        await self._rate_limiter.acquire()

        params = kwargs.copy()

        if endpoint == "track/getFileUrl":
            params = self._prepare_get_file_url_params(
                track_id=params.pop("id"),
                format_id=params.pop("fmt_id"),
                secret_override=params.pop("sec", None),
            )

        # Sent as a header, never as a query parameter: aiohttp puts the full URL
        # into its error messages, which end up in logs.
        headers = {}
        if self.user_auth_token:
            headers["X-User-Auth-Token"] = self.user_auth_token

        async with self._session.get(
            self.BASE_URL + endpoint,
            params=params,
            headers=headers,
            allow_redirects=False,
        ) as r:
            if 300 <= r.status < 400:  # following it could give the token away
                raise QobuzCliError(f"Unexpected redirect from Qobuz ({endpoint}).")

            # Check if response was compressed (for logging)
            was_compressed = r.headers.get("Content-Encoding") in (
                "gzip",
                "deflate",
                "br",
            )
            if was_compressed:
                log.debug(
                    f"API response for {endpoint} was compressed "
                    f"({r.headers.get('Content-Encoding')})"
                )

            if r.status == 429:
                await self._rate_limiter.on_429()
                r.raise_for_status()

            if endpoint == "track/getFileUrl" and r.status == 400:
                raise InvalidAppSecretError("The app secret is invalid or has expired.")

            r.raise_for_status()
            return self._normalize_json_strings(await r.json())

    @staticmethod
    def _normalize_json_strings(obj: Any) -> Any:
        """
        Recursively normalize Unicode strings in an API response to NFC form.

        Qobuz returns some text in decomposed (NFD) form, which produces
        inconsistent tags and mangled filenames on Windows/macOS. We also fold
        an ASCII "..." into a real ellipsis (U+2026) since a literal "..." in a
        title tends to collide with path-truncation logic. URLs are left
        untouched.
        """
        if isinstance(obj, str):
            if "..." in obj and "://" not in obj:
                obj = obj.replace("...", "\u2026")
            return unicodedata.normalize("NFC", obj)
        if isinstance(obj, dict):
            return {
                key: QobuzAPIClient._normalize_json_strings(value)
                for key, value in obj.items()
                # An explicit null means the same as a missing field; without it
                # the defaults of .get() apply everywhere.
                if value is not None
            }
        if isinstance(obj, list):
            return [QobuzAPIClient._normalize_json_strings(item) for item in obj]
        return obj

    async def _yield_paginated(
        self, endpoint: str, item_key: str, **kwargs: Any
    ) -> AsyncGenerator[dict[str, Any], None]:
        """
        Generator for handling paginated API endpoints.
        """
        offset = 0
        limit = 200
        total_items = 0
        previous_ids: list[Any] = []

        while True:
            response = await self.api_call(
                endpoint, offset=offset, limit=limit, **kwargs
            )

            if offset == 0:
                total_items = max(
                    response.get(f"{item_key}_count", 0),
                    response.get(item_key, {}).get("total", 0),
                )

            items = response.get(item_key, {}).get("items", [])
            items_in_response = len(items)
            ids = [item.get("id") for item in items]
            # Stop at an empty page, or if the offset is ignored and the same page
            # comes back.
            # An empty first page is passed on, for the caller to compare with the
            # number of items announced.
            if offset and (not items_in_response or ids == previous_ids):
                break
            previous_ids = ids

            yield response

            if not items_in_response:
                break
            offset += items_in_response

            if total_items and offset >= total_items:
                break

    # Public API Methods
    async def fetch_album_metadata(self, album_id: str) -> dict[str, Any]:
        return await self.api_call("album/get", album_id=album_id)

    async def fetch_album_track_ids(self, album_id: str) -> list[str]:
        response = await self.api_call(
            "album/get", album_id=album_id, extra="track_ids"
        )
        return [str(track_id) for track_id in response.get("track_ids") or []]

    async def fetch_track_metadata(self, track_id: str) -> dict[str, Any]:
        return await self.api_call("track/get", track_id=track_id)

    async def fetch_track_url(self, track_id: str, format_id: int) -> dict[str, Any]:
        return await self.api_call("track/getFileUrl", id=track_id, fmt_id=format_id)

    def fetch_artist_discography(
        self, artist_id: str
    ) -> AsyncGenerator[dict[str, Any], None]:
        return self._yield_paginated(
            "artist/get", item_key="albums", artist_id=artist_id, extra="albums"
        )

    def fetch_playlist_tracks(
        self, playlist_id: str
    ) -> AsyncGenerator[dict[str, Any], None]:
        return self._yield_paginated(
            "playlist/get", item_key="tracks", playlist_id=playlist_id, extra="tracks"
        )

    def fetch_label_discography(
        self, label_id: str
    ) -> AsyncGenerator[dict[str, Any], None]:
        return self._yield_paginated(
            "label/get", item_key="albums", label_id=label_id, extra="albums"
        )

    async def search_tracks(self, query: str, limit: int = 50) -> dict[str, Any]:
        return await self.api_call("track/search", query=query, limit=limit)

    async def search_albums(self, query: str, limit: int = 10) -> dict[str, Any]:
        return await self.api_call("album/search", query=query, limit=limit)
