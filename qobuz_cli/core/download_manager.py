"""
The main logic for handling URLs, fetching metadata, and managing the download queue.
"""

import asyncio
import json
import logging
import random
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import aiofiles
import aiohttp
from bs4 import BeautifulSoup
from rich.markup import escape

from qobuz_cli.api.client import QobuzAPIClient
from qobuz_cli.cli.progress_manager import ProgressManager
from qobuz_cli.exceptions import NotStreamableError, QobuzCliError
from qobuz_cli.media import Downloader, Tagger
from qobuz_cli.models.config import (
    DownloadConfig,
    get_quality_info,
    resolve_download_format,
)
from qobuz_cli.models.stats import DownloadStats
from qobuz_cli.storage.archive import TrackArchive
from qobuz_cli.storage.cache import CacheManager
from qobuz_cli.utils.discography import smart_discography_filter
from qobuz_cli.utils.formatting import (
    describe_error,
    extract_artist_name,
    format_duration,
    get_track_title,
    parse_pause,
)
from qobuz_cli.utils.path import create_dir, parse_qobuz_url, safe_dir_name
from qobuz_cli.utils.playlist import generate_m3u

from .track_processor import TrackProcessor, extract_booklet_url

log = logging.getLogger(__name__)


class DownloadManager:
    """Controls the entire download process."""

    def __init__(
        self,
        config: DownloadConfig,
        api_client: QobuzAPIClient,
        archive: TrackArchive,
        progress_manager: ProgressManager,
    ):
        self.config = config
        self.api_client = api_client
        self.archive = archive
        self.stats = DownloadStats(dry_run=config.dry_run)
        self.start_time = time.monotonic()
        self.cache = CacheManager(Path(config.config_path))
        self.track_processor = TrackProcessor(
            config,
            archive,
            self.stats,
            Downloader(),
            Tagger(config.embed_art, config.replaygain),
            progress_manager,
        )

        def cache_stats_callback(is_hit: bool):
            if is_hit:
                self.track_processor.progress_manager.record_cache_hit()
            else:
                self.track_processor.progress_manager.record_cache_miss()

        self.cache._stats_callback = cache_stats_callback
        self.semaphore = asyncio.Semaphore(config.max_workers)
        self._processed_album_ids = set()
        self._processed_playlist_ids = set()
        self._processed_ids_lock = asyncio.Lock()  # Lock for processed sets
        self._pause = parse_pause(config.pause)
        self._fetches_at_last_pause = 0

    @property
    def _uses_archive(self) -> bool:
        """The archive is about audio: a booklet or a dry run doesn't count."""
        return (
            self.config.download_archive
            and not self.config.dry_run
            and not self.config.booklet_only
        )

    def save_session_stats(self):
        """Saves the current session's stats to a history file."""
        stats_file = Path(self.config.config_path) / "session_history.jsonl"
        try:
            with stats_file.open("a", encoding="utf-8") as f:
                elapsed_time = time.monotonic() - self.start_time
                session_data = {
                    "timestamp": int(time.time()),
                    "tracks_downloaded": self.stats.tracks_downloaded,
                    "tracks_skipped_archive": self.stats.tracks_skipped_archive,
                    "tracks_skipped_exists": self.stats.tracks_skipped_exists,
                    "tracks_skipped_quality": self.stats.tracks_skipped_quality,
                    "tracks_failed": self.stats.tracks_failed,
                    "items_failed": self.stats.items_failed,
                    "albums_skipped": self.stats.albums_skipped,
                    "total_size_downloaded": self.stats.total_size_downloaded,
                    "duration_seconds": round(elapsed_time, 2),
                    "albums_processed_count": len(self.stats.albums_processed),
                }
                json.dump(session_data, f)
                f.write("\n")
        except OSError as e:
            log.warning(f"[yellow]Could not save session stats:[/] {e}")

    async def execute_downloads(self):
        """Processes all URLs from the config and executes downloads."""
        await self.cache.start_background_cleanup()
        try:
            if not self.config.source_urls:
                log.info("No source URLs provided. Nothing to do.")
                return

            expanded_urls = []
            for source in self.config.source_urls:
                is_a_file = await asyncio.to_thread(Path(source).is_file)
                if is_a_file:
                    log.info(f"Reading URLs from file: [dim]{source}[/dim]")
                    try:
                        async with aiofiles.open(source, encoding="utf-8") as f:
                            async for line in f:
                                stripped_line = line.strip()
                                if stripped_line and not stripped_line.startswith("#"):
                                    expanded_urls.append(stripped_line)
                    except (OSError, UnicodeDecodeError) as e:
                        self.stats.items_failed += 1
                        log.error(f"[red]Could not read file {source}: {e}[/red]")
                else:
                    expanded_urls.append(source)

            unique_urls = list(dict.fromkeys(expanded_urls))
            if len(unique_urls) < len(expanded_urls):
                log.info(
                    f"Removed {len(expanded_urls) - len(unique_urls)} duplicate URLs."
                )

            if not unique_urls:
                log.warning(
                    "[yellow]No unique or valid URLs to process. Exiting.[/yellow]"
                )
                return

            self.track_processor.progress_manager.initialize_session(total_tracks=None)

            if self._pause[1]:
                for url in unique_urls:
                    await self._process_url(url)
            else:
                await asyncio.gather(*(self._process_url(url) for url in unique_urls))
        finally:
            await self.cache.stop_background_cleanup()

    async def _pause_between_items(self) -> None:
        """
        Waits before an album, playlist or single track (--pause), but only if
        something was fetched since the last pause. A list that is continued later
        so passes quickly over what is there already.
        """
        if self.config.dry_run or not self._pause[1]:
            return
        if self.stats.fetches == self._fetches_at_last_pause:
            return
        self._fetches_at_last_pause = self.stats.fetches
        seconds = random.uniform(*self._pause)  # noqa: S311
        resume_at = datetime.now().astimezone() + timedelta(seconds=seconds)
        self.track_processor.progress_manager.log_message(
            f"\n[dim]⏸ Pausing for {format_duration(seconds)}, until "
            f"{resume_at:%H:%M:%S}.[/dim]"
        )
        await asyncio.sleep(seconds)
        self.stats.paused_seconds += seconds

    async def _process_url(self, url: str):
        """Routes a single URL to the appropriate handler."""
        url_info = ("lastfm", url) if "last.fm" in url else parse_qobuz_url(url)
        if not url_info:
            self.stats.items_failed += 1
            log.error(f"[red]Invalid or unsupported URL: {escape(url)}[/red]")
            return

        url_type, item_id = url_info

        handlers = {
            "lastfm": self._process_lastfm_playlist,
            "album": self._process_album,
            "track": self._process_track,
            "artist": self._process_artist,
            "playlist": self._process_playlist,
            "label": self._process_label,
        }

        handler = handlers.get(url_type)
        if handler:
            try:
                await handler(item_id)
            except NotStreamableError as e:
                self.stats.items_failed += 1
                log.warning(f"[yellow]⚠ {e}[/yellow]")
            except Exception as e:
                self.stats.items_failed += 1
                log.error(
                    f"[red]✗ Error processing URL: {escape(describe_error(e))}[/red]"
                )
        else:
            log.warning(
                f"Handler for URL type '{escape(url_type)}' is not implemented."
            )

    def _is_filtered_out(self, album_meta: dict[str, Any], is_linked: bool) -> bool:
        """
        True if --albums-only excludes this release from a discography. An album
        that was asked for by its own link is never excluded.
        """
        return (self.config.albums_only and not is_linked) and (
            album_meta.get("release_type") != "album"
            or (album_meta.get("artist") or {}).get("name") == "Various Artists"
        )

    def _check_discography(
        self, what: str, page: dict[str, Any], album_count: int
    ) -> None:
        """Reports albums that Qobuz announces for an artist or label but omits."""
        announced = page.get("albums_count", page.get("albums", {}).get("total"))
        if announced == 0 and not album_count:
            self.track_processor.progress_manager.log_message(
                f"{what} has no albums.", level="warning"
            )
            return
        missing = max((announced or 0) - album_count, 0 if album_count else 1)
        if missing:
            self.stats.items_failed += missing
            log.error(
                f"[red]✗ {what}: Qobuz left out {missing} album(s) "
                f"({album_count} listed).[/red]"
            )

    async def _complete_track_list(
        self, album_id: str, album_meta: dict[str, Any]
    ) -> bool:
        """
        Fills in the album's tracks when Qobuz leaves out some or all of them.

        Since December 2026 ``album/get`` can return ``tracks_count`` without
        ``tracks.items``. The track IDs are still available on request, so each
        track is then looked up on its own. Tracks without metadata (withdrawn on
        Qobuz) are counted as failed.

        Returns:
            True if the track list is complete and may be cached.
        """
        expected = album_meta.get("tracks_count") or 0
        items = (album_meta.get("tracks") or {}).get("items") or []
        failed = 0
        archived: list[str] = []
        if not items or len(items) < expected:
            known = {str(item["id"]): item for item in items}
            track_ids = await self.api_client.fetch_album_track_ids(album_id)
            if not track_ids and not items:
                raise QobuzCliError(f"Qobuz sent no track list for album {album_id}")
            missing_ids = [tid for tid in track_ids if tid not in known]
            if self._uses_archive:
                # Tracks we have need no lookup, and may be withdrawn by now.
                status = await self.archive.check_if_tracks_exist(missing_ids)
                archived = [tid for tid in missing_ids if status.get(tid)]
                known.update({tid: {"id": tid} for tid in archived})
                missing_ids = [tid for tid in missing_ids if tid not in known]
            results = await asyncio.gather(
                *(self.api_client.fetch_track_metadata(tid) for tid in missing_ids),
                return_exceptions=True,
            )
            for track_id, result in zip(missing_ids, results, strict=True):
                if isinstance(result, dict):
                    known[track_id] = result
                    continue
                if not isinstance(result, Exception):
                    raise result
                failed += 1
                log.error(
                    f"[red]  ✗ Failed: no metadata for track {track_id}: "
                    f"{escape(describe_error(result))}[/red]"
                )
            order = {track_id: i for i, track_id in enumerate(track_ids)}
            items = sorted(
                known.values(), key=lambda t: order.get(str(t["id"]), len(order))
            )
            unlisted = expected - len(items) - failed
            if unlisted > 0:
                failed += unlisted
                log.error(
                    f"[red]  ✗ Failed: Qobuz lists {expected} tracks for album "
                    f"{escape(str(album_id))} but does not name {unlisted}.[/red]"
                )
            self.stats.tracks_failed += failed
        album_meta["tracks"] = {**(album_meta.get("tracks") or {}), "items": items}
        return not failed and not archived

    async def _process_discography_album(self, album_id: str, output_dir: Path) -> None:
        """Downloads one album of many; a failure must not stop the others."""
        try:
            await self._process_album(album_id, output_dir_override=output_dir)
        except Exception as e:
            self.stats.items_failed += 1
            log.error(
                f"[red]  ✗ Album {escape(str(album_id))} failed: "
                f"{escape(describe_error(e))}[/red]"
            )

    async def _process_album(
        self, album_id: str, output_dir_override: Path | None = None
    ):
        """Downloads a full album."""
        async with self._processed_ids_lock:
            if album_id in self._processed_album_ids:
                self.track_processor.progress_manager.log_message(
                    f"Album ID '{escape(album_id)}' has already been processed."
                    " Skipping."
                )
                return
            self._processed_album_ids.add(album_id)
        await self._pause_between_items()

        self.stats.albums_processed.add(f"album_{album_id}")
        is_linked = output_dir_override is None

        cache_key = f"album_meta_v2_{album_id}"  # v2: complete track lists only
        if self.cache and (cached_meta := self.cache.get(cache_key)):
            album_meta = cached_meta
            log.debug(f"Loaded album metadata for '{album_id}' from cache.")
        else:
            album_meta = await self.api_client.fetch_album_metadata(album_id)
            is_complete = (
                album_meta.get("streamable", False)
                and not self._is_filtered_out(album_meta, is_linked)
                and await self._complete_track_list(album_id, album_meta)
            )
            if self.cache and is_complete:
                self.cache.set(cache_key, album_meta)

        tracks_count = len(album_meta.get("tracks", {}).get("items", []))
        self.track_processor.progress_manager.add_to_total(tracks_count)

        if not album_meta.get("streamable", False):
            self.track_processor.progress_manager.log_message(
                f"[yellow]⚠ Album '{escape(album_meta.get('title', album_id))}'"
                " is not available for streaming. Skipping.[/yellow]",
                level="warning",
            )
            self.stats.albums_skipped = getattr(self.stats, "albums_skipped", 0) + 1
            return

        artist = (album_meta.get("artist") or {}).get("name") or "Unknown Artist"
        title = album_meta.get("title", "Unknown Album")
        self.track_processor.progress_manager.set_current_album(
            artist, title, tracks_count, album_id=album_id
        )

        if self._is_filtered_out(album_meta, is_linked):
            self.track_processor.progress_manager.log_message(
                f"Skipping non-album release: {album_meta.get('title', 'N/A')}"
            )
            # Account for skipped tracks
            self.track_processor.progress_manager.increment_skipped(tracks_count)
            self.track_processor.progress_manager.increment_album_progress(
                album_id, tracks_count
            )
            return

        year = str(album_meta.get("release_date_original", "0"))[:4]
        self.track_processor.progress_manager.log_message(
            f"\n[bold cyan]▶ Album:[/] {escape(artist)} - {escape(title)} ({year})"
        )

        if self.config.booklet_only and not extract_booklet_url(album_meta):
            log.warning("  [yellow]⚠ This album has no booklet.[/yellow]")

        tracks = album_meta.get("tracks", {}).get("items", [])
        track_ids_to_check = [str(t["id"]) for t in tracks]

        archive_status = {}
        if self._uses_archive:
            archive_status = await self.archive.check_if_tracks_exist(
                track_ids_to_check
            )

        processable_tracks = [t for t in tracks if not archive_status.get(str(t["id"]))]
        skipped_count = len(tracks) - len(processable_tracks)

        if skipped_count > 0:
            self.stats.tracks_skipped_archive += skipped_count
            self.track_processor.progress_manager.increment_skipped(skipped_count)
            self.track_processor.progress_manager.increment_album_progress(
                album_id, skipped_count
            )
            self.track_processor.progress_manager.log_message(
                f"  [yellow]○ Skipped {skipped_count} tracks (already in archive)"
                ".[/yellow]",
                level="info",
            )

        await asyncio.gather(
            *(
                self._get_and_process_track(
                    track, album_meta, output_dir_override, album_id
                )
                for track in processable_tracks
            )
        )

        self.track_processor.progress_manager.clear_current_album(album_id=album_id)

    async def _process_track(self, track_id: str):
        """Downloads a single track."""
        await self._pause_between_items()
        self.track_processor.progress_manager.add_to_total(1)
        cache_key = f"track_meta_v2_{track_id}"
        if self.cache and (cached_meta := self.cache.get(cache_key)):
            track_meta = cached_meta
            log.debug(f"Loaded track metadata for '{track_id}' from cache.")
        else:
            track_meta = await self.api_client.fetch_track_metadata(track_id)
            if self.cache:
                self.cache.set(cache_key, track_meta)

        archive_status = {}
        if self._uses_archive:
            archive_status = await self.archive.check_if_tracks_exist([str(track_id)])

        if archive_status.get(str(track_id)):
            self.stats.tracks_skipped_archive += 1
            self.track_processor.progress_manager.increment_skipped()
            self.track_processor.progress_manager.log_message(
                f"[yellow]Skipping track '{escape(get_track_title(track_meta))}'"
                " (already in archive).[/yellow]",
                level="warning",
            )
            return

        album_meta = track_meta.get("album", {})
        artist = escape(
            (album_meta.get("artist") or {}).get("name") or "Unknown Artist"
        )
        title = escape(album_meta.get("title", "Unknown Album"))
        self.track_processor.progress_manager.log_message(
            f"\n[bold cyan]▶ From Album:[/] {artist} - {title}"
        )
        await self._get_and_process_track(track_meta, album_meta)

    async def _process_artist(self, artist_id: str):
        """
        Downloads the discography of an artist, streaming albums to conserve memory.
        """
        artist_discography_gen = self.api_client.fetch_artist_discography(artist_id)
        first_page = await anext(artist_discography_gen)

        artist_name = extract_artist_name(first_page, fallback_id=artist_id)
        artist_dir = Path(safe_dir_name(artist_name))

        if not self.config.dry_run:
            create_dir(artist_dir)

        self.track_processor.progress_manager.log_message(
            f"\n[bold magenta]🎤 Artist Discography:[/] {escape(artist_name)}"
        )

        if self.config.smart_discography:
            all_albums = first_page.get("albums", {}).get("items", [])
            async for page in artist_discography_gen:
                all_albums.extend(page.get("albums", {}).get("items", []))

            self._check_discography(
                f"Artist '{escape(artist_name)}'", first_page, len(all_albums)
            )
            self.track_processor.progress_manager.log_message(
                f"  [dim]Applying smart discography filter to {len(all_albums)} "
                "albums...[/dim]"
            )
            filtered_albums = await asyncio.to_thread(
                smart_discography_filter, all_albums, artist_id=artist_id
            )
            self.track_processor.progress_manager.log_message(
                f"  [dim]{len(filtered_albums)} albums remaining after filtering.[/dim]"
            )
            for album in filtered_albums:
                await self._process_discography_album(album["id"], artist_dir)
        else:
            processed_count = 0
            for album in first_page.get("albums", {}).get("items", []):
                await self._process_discography_album(album["id"], artist_dir)
                processed_count += 1

            async for page in artist_discography_gen:
                for album in page.get("albums", {}).get("items", []):
                    await self._process_discography_album(album["id"], artist_dir)
                    processed_count += 1
            self._check_discography(
                f"Artist '{escape(artist_name)}'", first_page, processed_count
            )
            self.track_processor.progress_manager.log_message(
                f"  [dim]Processed {processed_count} total albums.[/dim]"
            )

    async def _process_playlist(
        self,
        playlist_id: str,
        lastfm_title: str | None = None,
        track_ids_override: list[str] | None = None,
    ):
        """Downloads a playlist."""
        async with self._processed_ids_lock:
            if playlist_id in self._processed_playlist_ids and not lastfm_title:
                return
            self._processed_playlist_ids.add(playlist_id)
        await self._pause_between_items()

        playlist_name, playlist_dir, all_tracks = None, None, []

        if lastfm_title:
            playlist_name = lastfm_title
            playlist_dir = Path(safe_dir_name(playlist_name))
            if not self.config.dry_run:
                create_dir(playlist_dir)
            track_meta_tasks = [
                self.api_client.fetch_track_metadata(tid) for tid in track_ids_override
            ]
            results = await asyncio.gather(*track_meta_tasks, return_exceptions=True)
            all_tracks = [r for r in results if isinstance(r, dict)]
            for track_id, result in zip(track_ids_override, results, strict=True):
                if not isinstance(result, dict):
                    self.stats.tracks_failed += 1
                    log.error(
                        f"[red]  ✗ Failed: no metadata for track {track_id}: "
                        f"{escape(describe_error(result))}[/red]"
                    )
        else:
            first_page = await self.api_client.api_call(
                "playlist/get", playlist_id=playlist_id
            )
            playlist_name = first_page.get("name", f"playlist_{playlist_id}")
            playlist_dir = Path(safe_dir_name(playlist_name))
            if not self.config.dry_run:
                create_dir(playlist_dir)
            announced = first_page.get("tracks_count") or 0
            async for page in self.api_client.fetch_playlist_tracks(playlist_id):
                all_tracks.extend(page.get("tracks", {}).get("items", []))
                announced = max(announced, page.get("tracks_count") or 0)
            if (missing := announced - len(all_tracks)) > 0:
                self.stats.tracks_failed += missing
                log.error(
                    f"[red]✗ Failed: Qobuz left out {missing} of the {announced} "
                    "tracks in this playlist.[/red]"
                )

        self.track_processor.progress_manager.add_to_total(len(all_tracks))
        self.track_processor.progress_manager.log_message(
            f"\n[bold green]🎵 Playlist:[/] {escape(playlist_name)}"
        )
        self.stats.albums_processed.add(f"playlist_{playlist_id}")

        playlist_tasks = [
            self._get_and_process_track(
                track,
                track.get("album", {}),
                output_dir_override=playlist_dir,
            )
            for track in all_tracks
        ]
        await asyncio.gather(*playlist_tasks)

        if not self.config.no_m3u and not self.config.dry_run:
            generate_m3u(playlist_dir)

    async def _process_label(self, label_id: str):
        """Downloads all albums from a label."""
        label_discography_gen = self.api_client.fetch_label_discography(label_id)
        first_page = await anext(label_discography_gen)

        label_name = first_page.get("name") or f"Label ID {label_id}"
        label_dir = Path(safe_dir_name(label_name))

        if not self.config.dry_run:
            create_dir(label_dir)

        self.track_processor.progress_manager.log_message(
            f"\n[bold yellow]🏢 Label:[/] {escape(label_name)}"
        )

        all_albums = first_page.get("albums", {}).get("items", [])
        async for page in label_discography_gen:
            all_albums.extend(page.get("albums", {}).get("items", []))
        self._check_discography(
            f"Label '{escape(label_name)}'", first_page, len(all_albums)
        )

        for album in all_albums:
            await self._process_discography_album(album["id"], label_dir)

    async def _get_and_process_track(
        self,
        track_meta: dict[str, Any],
        album_meta: dict[str, Any],
        output_dir_override: Path | None = None,
        album_id: str | None = None,
    ) -> dict[str, Any] | None:
        """
        Fetches a track's download URL and passes it to the TrackProcessor.
        """
        if self.config.dry_run or self.config.booklet_only:
            await self.track_processor.process_track(
                track_meta,
                album_meta,
                track_url=None,
                output_dir_override=output_dir_override,
                album_id=album_id,
            )
            return track_meta

        async with self.semaphore:
            try:
                # Fetched only when this track's turn comes: the links expire after
                # an hour, which large albums exceed.
                url_data = await self.api_client.fetch_track_url(
                    track_meta["id"], self.config.quality
                )

                # Without the rights to a track, Qobuz may offer a 30-second preview.
                if url_data.get("sample"):
                    raise NotStreamableError("Qobuz only offers a preview of it")

                actual_format_id, downgraded = resolve_download_format(
                    self.config.quality, url_data
                )

                if downgraded and self.config.no_fallback:
                    log.warning(
                        "  [yellow]Skipping track "
                        f"'{escape(get_track_title(track_meta))}': "
                        "requested quality not available.[/yellow]"
                    )
                    self.stats.tracks_skipped_quality += 1
                    self.track_processor.progress_manager.increment_skipped()
                    self.track_processor.progress_manager.increment_album_progress(
                        album_id
                    )
                    return None

                if downgraded:
                    title = escape(get_track_title(track_meta))
                    delivered = get_quality_info(actual_format_id)["short"]
                    requested = get_quality_info(self.config.quality)["short"]
                    log.info(
                        f"  [yellow]↓ '{title}': {requested} unavailable, "
                        f"downloading {delivered} instead.[/yellow]"
                    )
                    self.stats.tracks_downgraded += 1

                async def refresh_url() -> str | None:
                    fresh = await self.api_client.fetch_track_url(
                        track_meta["id"], self.config.quality
                    )
                    # The file name and tags are already set for this format.
                    same_format = (
                        resolve_download_format(self.config.quality, fresh)[0]
                        == actual_format_id
                    )
                    is_usable = same_format and not fresh.get("sample")
                    return fresh.get("url") if is_usable else None

                if processed_meta := await self.track_processor.process_track(
                    track_meta,
                    album_meta,
                    url_data.get("url"),
                    output_dir_override,
                    album_id,
                    actual_format_id=actual_format_id,
                    refresh_url=refresh_url,
                ):
                    if self._uses_archive:
                        await self.archive.add_tracks([processed_meta])
                    return processed_meta
            except (TimeoutError, aiohttp.ClientError) as e:
                self.stats.tracks_failed += 1
                log.error(
                    "[red]  ✗ Network error for track "
                    f"'{escape(track_meta.get('title', 'Unknown'))}': "
                    f"{escape(describe_error(e))}[/red]"
                )
            except QobuzCliError as e:
                self.stats.tracks_failed += 1
                log.error(
                    "[red]  ✗ API error for track "
                    f"'{escape(track_meta.get('title', 'Unknown'))}': "
                    f"{escape(describe_error(e))}[/red]"
                )
            except Exception as e:
                self.stats.tracks_failed += 1
                log.error(
                    "[red]  ✗ An unexpected error occurred for track "
                    f"'{escape(track_meta.get('title', 'Unknown'))}': "
                    f"{escape(describe_error(e))}[/red]",
                    # Not for network errors: their text has the full link.
                    exc_info=log.getEffectiveLevel() == logging.DEBUG
                    and not isinstance(e, aiohttp.ClientError),
                )
            # A failure here should still count toward album progress
            self.track_processor.progress_manager.increment_album_progress(album_id)
            return None

    async def _search_for_track_id(self, query: str) -> str | None:
        """Searches Qobuz for a track and returns its ID."""
        cache_key = f"search_{query}"
        if self.cache and (cached_id := self.cache.get(cache_key)):
            return cached_id

        try:
            results = await self.api_client.search_tracks(query=query, limit=1)
            if items := results.get("tracks", {}).get("items", []):
                track_id = str(items[0]["id"])
                if self.cache:
                    self.cache.set(cache_key, track_id)
                return track_id
        except Exception as e:
            self.stats.tracks_failed += 1
            log.error(
                f"[red]  ✗ Search for '{escape(query)}' failed: "
                f"{escape(describe_error(e))}[/red]"
            )
        return None

    async def _process_lastfm_playlist(self, url: str):
        """
        Fetches a Last.fm playlist, searches for tracks on Qobuz, and downloads them.
        """
        log.info(f"Processing Last.fm playlist: [dim]{url}[/dim]")
        try:
            timeout = aiohttp.ClientTimeout(total=30)
            async with (
                aiohttp.ClientSession(timeout=timeout) as session,
                session.get(url) as response,
            ):
                response.raise_for_status()
                html = await response.text()
        except (TimeoutError, aiohttp.ClientError) as e:
            self.stats.items_failed += 1
            log.error(
                f"[red]Failed to fetch Last.fm playlist: {describe_error(e)}[/red]"
            )
            return

        soup = BeautifulSoup(html, "html.parser")
        artists = [el.text.strip() for el in soup.select("td.chartlist-artist > a")]
        titles = [el.text.strip() for el in soup.select("td.chartlist-name > a")]
        pl_title_element = soup.select_one("h1.header-title")
        pl_title = (
            pl_title_element.text.strip() if pl_title_element else "Last.fm Playlist"
        )

        if not artists or not titles:
            self.stats.items_failed += 1
            log.warning("[yellow]No tracks found on Last.fm page.[/yellow]")
            return

        if len(artists) != len(titles):
            log.warning(
                "[yellow]Last.fm page returned mismatched artist/title counts "
                f"({len(artists)} artists, {len(titles)} titles); pairing up to "
                "the shorter list.[/yellow]"
            )
        search_queries = [
            f"{artist} {title}" for artist, title in zip(artists, titles, strict=False)
        ]
        log.info(f"Found {len(search_queries)} tracks. Searching for them on Qobuz...")

        search_tasks = [self._search_for_track_id(q) for q in search_queries]
        track_ids = [tid for tid in await asyncio.gather(*search_tasks) if tid]

        if not track_ids:
            log.warning("[yellow]Could not find any matching tracks on Qobuz.[/yellow]")
            return

        found_ratio = (len(track_ids) / len(search_queries)) * 100
        log.info(
            f"Found {len(track_ids)}/{len(search_queries)} matching tracks on Qobuz "
            f"({found_ratio:.0f}%)."
        )

        await self._process_playlist(
            playlist_id="lastfm_playlist",
            lastfm_title=pl_title,
            track_ids_override=track_ids,
        )
