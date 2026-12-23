"""
Handles the low-level downloading of files over HTTP with adaptive chunk sizing
and compression support for optimal performance.
"""

import asyncio
import logging
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiofiles
import aiohttp
from rich.progress import TaskID

from qobuz_cli.cli.progress_manager import ProgressManager
from qobuz_cli.models.stats import DownloadStats
from qobuz_cli.utils.formatting import describe_error

log = logging.getLogger(__name__)

_connection_pool: aiohttp.ClientSession | None = None
_pool_lock = asyncio.Lock()


async def get_connection_pool(max_workers: int = 8) -> aiohttp.ClientSession:
    """
    Gets or creates a shared aiohttp ClientSession for downloads.

    This function ensures that only one connection pool is created for the
    lifetime of the application run.

    Args:
        max_workers: Maximum concurrent connections (should match config.max_workers).
    """
    global _connection_pool
    async with _pool_lock:
        if _connection_pool and not _connection_pool.closed:
            return _connection_pool

        connector = aiohttp.TCPConnector(
            limit=max_workers * 2,  # Total connections
            limit_per_host=max_workers,  # Per-host (Qobuz CDN)
            ttl_dns_cache=600,  # 10 minutes
            keepalive_timeout=30,
            enable_cleanup_closed=True,
            force_close=False,
        )
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=90)
        _connection_pool = aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            headers={
                "Accept-Encoding": "gzip, deflate",
            },
        )
        log.debug(f"Created download pool with limit_per_host={max_workers}")

    return _connection_pool


async def close_connection_pool() -> None:
    """Closes the shared global connection pool."""
    global _connection_pool
    async with _pool_lock:
        if _connection_pool and not _connection_pool.closed:
            await _connection_pool.close()
            _connection_pool = None
            log.debug("Shared downloader connection pool closed.")


class Downloader:
    """A low-level file downloader with retry logic and adaptive chunk sizing."""

    MIN_CHUNK_SIZE = 131072  # 128 KB
    MAX_CHUNK_SIZE = 1048576  # 1 MB
    _shared_chunk_size = MIN_CHUNK_SIZE
    _chunk_lock = asyncio.Lock()

    # After this many seconds without any data from a host, downloads from it fail at
    # once, except for a test now and then.
    HOST_PATIENCE = 600.0
    HOST_TEST_INTERVAL = 60.0

    def __init__(self, max_attempts: int = 5, base_delay: float = 1.5):
        self._down_since: dict[str, float] = {}
        self._last_try: dict[str, float] = {}
        self.max_attempts = max_attempts
        self.base_delay = base_delay

    @classmethod
    async def _adapt_chunk_size_shared(cls, current_speed_bps: float) -> int:
        """Adapts the shared chunk size based on current network speed."""
        async with cls._chunk_lock:
            if current_speed_bps > 10 * 1024 * 1024:  # > 10 MB/s
                cls._shared_chunk_size = cls.MAX_CHUNK_SIZE
            elif current_speed_bps > 5 * 1024 * 1024:  # > 5 MB/s
                cls._shared_chunk_size = 524288  # 512 KB
            elif current_speed_bps > 1 * 1024 * 1024:  # > 1 MB/s
                cls._shared_chunk_size = 262144  # 256 KB
            else:
                cls._shared_chunk_size = cls.MIN_CHUNK_SIZE
            return cls._shared_chunk_size

    def _is_given_up(self, host: str) -> bool:
        """True if a host has been silent for longer than HOST_PATIENCE."""
        down_since = self._down_since.get(host)
        return (
            down_since is not None
            and time.monotonic() - down_since > self.HOST_PATIENCE
        )

    async def download_file(
        self,
        url: str,
        destination_path: str,
        total_size_estimate: int,
        stats: DownloadStats | None = None,
        progress_manager: ProgressManager | None = None,
        task_id: TaskID | None = None,
        max_workers: int = 8,
    ) -> None:
        """
        Downloads a file from a URL with adaptive chunking, updating a Rich Progress
        instance.
        """
        host = urlsplit(url).netloc
        last_try = self._last_try.get(host, 0.0)
        if (
            self._is_given_up(host)
            and time.monotonic() - last_try < self.HOST_TEST_INTERVAL
        ):
            raise aiohttp.ClientConnectionError(f"{host} is not answering")

        last_exception = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                self._last_try[host] = time.monotonic()
                session = await get_connection_pool(max_workers)
                async with session.get(url, allow_redirects=True) as response:
                    response.raise_for_status()

                    # Without a length, a cut connection looks like a finished
                    # download, and nothing later would notice.
                    if (
                        "Content-Length" not in response.headers
                        and "chunked"
                        not in response.headers.get("Transfer-Encoding", "").lower()
                    ):
                        raise aiohttp.ClientPayloadError(
                            "the server did not say how long the file is"
                        )

                    effective_total_size = int(
                        response.headers.get("Content-Length", total_size_estimate)
                    )
                    if progress_manager and task_id is not None:
                        progress_manager.update_task_total(
                            task_id, total=effective_total_size
                        )

                    async with aiofiles.open(destination_path, "wb") as f:
                        bytes_downloaded = 0
                        last_speed_check = asyncio.get_event_loop().time()
                        chunk_size = self._shared_chunk_size
                        stream = response.content

                        # Manual read loop (instead of iter_chunked) so an
                        # adapted chunk size actually takes effect mid-download.
                        while True:
                            chunk = await stream.read(chunk_size)
                            if not chunk:
                                break
                            self._down_since.pop(host, None)
                            await f.write(chunk)
                            bytes_downloaded += len(chunk)

                            if stats:
                                # Report only this chunk's bytes; DownloadStats
                                # aggregates them into a session-wide counter for
                                # accurate concurrent speed measurement.
                                await stats.record_progress(
                                    len(chunk), progress_manager
                                )
                                now = asyncio.get_event_loop().time()
                                if now - last_speed_check > 2.0:
                                    chunk_size = await self._adapt_chunk_size_shared(
                                        stats.current_speed_bps
                                    )
                                    last_speed_check = now

                            if progress_manager and task_id is not None:
                                progress_manager.update_task_progress(
                                    task_id, completed=bytes_downloaded
                                )
                return
            except (TimeoutError, aiohttp.ClientError) as e:
                last_exception = e
                # The server's "no" won't change on a retry (429 = slow down).
                if (
                    isinstance(e, aiohttp.ClientResponseError)
                    and 400 <= e.status < 500
                    and e.status not in (408, 429)
                ):
                    self._down_since.pop(host, None)
                    raise
                self._down_since.setdefault(host, time.monotonic())
                if self._is_given_up(host):
                    raise
                log.debug(
                    f"Download attempt {attempt}/{self.max_attempts} for "
                    f"'{Path(destination_path).name}' failed: "
                    f"{describe_error(e)}. Retrying..."
                )
                if attempt < self.max_attempts:
                    await asyncio.sleep(self.base_delay * (2 ** (attempt - 1)))

        if last_exception:
            raise last_exception

    async def download_asset(
        self,
        url: str,
        destination_path: str,
        use_original_quality: bool,
        max_workers: int = 8,
    ) -> bool:
        """
        Downloads an asset (like a cover image or booklet) if it doesn't already exist.

        Returns:
            True if the file is there afterwards.
        """
        path_exists = await asyncio.to_thread(Path(destination_path).is_file)
        if path_exists:
            return True

        original_url = url.replace("_600.", "_org.")
        if use_original_quality and original_url != url:
            if await self.download_asset(
                original_url, destination_path, False, max_workers
            ):
                return True
            log.debug("No original-size cover; falling back to the normal one.")

        # Download next to the target and rename when complete, so an interrupted
        # transfer never leaves a partial file that later runs would keep.
        part_path = Path(f"{destination_path}.{os.getpid()}.part")
        try:
            await self.download_file(
                url, str(part_path), total_size_estimate=0, max_workers=max_workers
            )
            await asyncio.to_thread(part_path.replace, destination_path)
            return True
        except Exception as e:
            await asyncio.to_thread(part_path.unlink, missing_ok=True)
            log.debug(
                f"Failed to download asset '{Path(destination_path).name}': "
                f"{describe_error(e)}"
            )
            return False
