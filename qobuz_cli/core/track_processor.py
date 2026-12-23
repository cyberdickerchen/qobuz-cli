"""
Handles the processing of a single track, from download to tagging.
"""

import asyncio
import logging
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

import aiohttp
from rich.markup import escape

from qobuz_cli.cli.progress_manager import ProgressManager
from qobuz_cli.exceptions import FileIntegrityError, QobuzCliError
from qobuz_cli.media import Downloader, FileIntegrityChecker, LyricsProvider, Tagger
from qobuz_cli.models.config import DownloadConfig, get_quality_info
from qobuz_cli.models.stats import DownloadStats
from qobuz_cli.storage.archive import TrackArchive
from qobuz_cli.utils.formatting import describe_error, get_track_title
from qobuz_cli.utils.path import PathFormatter, create_dir, safe_dir_name

log = logging.getLogger(__name__)


def extract_booklet_url(album_meta: dict[str, Any]) -> str | None:
    """Returns the URL of the album's digital booklet (PDF), if present."""
    for goodie in album_meta.get("goodies") or []:
        if goodie.get("file_format_id") == 21 and goodie.get("url"):
            return goodie["url"]
    return None


def _remove_stale_temp_files(folder: Path, track_id: str) -> None:
    """
    Removes what an earlier run left behind when it was killed. Files written to
    within the last hour may belong to a run that is still going.
    """
    for pattern in (f".{track_id}.*.tmp", "cover*.part", "booklet*.part"):
        for path in folder.glob(pattern):
            with suppress(OSError):
                if time.time() - path.stat().st_mtime > 3600:
                    path.unlink()


class TrackProcessor:
    """
    Controls the download, tagging, and archiving of a single track.
    """

    def __init__(
        self,
        config: DownloadConfig,
        archive: TrackArchive,
        stats: DownloadStats,
        downloader: Downloader,
        tagger: Tagger,
        progress_manager: ProgressManager,
    ):
        self.config = config
        self.archive = archive
        self.stats = stats
        self.downloader = downloader
        self.tagger = tagger
        self.progress_manager = progress_manager
        self.path_formatter = PathFormatter(config.output_template)
        self.lyrics = LyricsProvider(config.lyrics_mode) if config.lyrics else None
        self._asset_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._max_locks = 1000  # Limit to 1000 concurrent album locks
        self._asset_lock_main = asyncio.Lock()
        self._failed_assets: set[Path] = set()
        # Which track writes which file in this run: two tracks must never share one.
        self._claimed_paths: dict[str, str] = {}
        # Which release (barcode) owns which album folder.
        self._folder_owners: dict[str, str] = {}
        self._folder_lock = asyncio.Lock()
        self._verify_slots = asyncio.Semaphore(4)  # decoding uses a core each

    async def _get_asset_lock(self, key: str) -> asyncio.Lock:
        """
        Gets or creates a lock for an asset file to prevent race conditions on asset
        downloads.
        """
        async with self._asset_lock_main:
            if key in self._asset_locks:
                self._asset_locks.move_to_end(key)
                return self._asset_locks[key]

            lock = asyncio.Lock()
            self._asset_locks[key] = lock

            # Evict oldest if over limit
            if len(self._asset_locks) > self._max_locks:
                self._asset_locks.popitem(last=False)

            return lock

    async def _fetch_asset(
        self, url: str, path: Path, label: str, use_original_quality: bool = False
    ) -> bool:
        """
        Downloads a cover or booklet once per file and run. Returns True if this
        call fetched it.
        """
        if path in self._failed_assets or await asyncio.to_thread(path.exists):
            return False
        async with await self._get_asset_lock(str(path)):
            if path in self._failed_assets or await asyncio.to_thread(path.exists):
                return False
            if self.config.booklet_only:
                self.stats.fetches += 1
            if await self.downloader.download_asset(
                url, str(path), use_original_quality, self.config.max_workers
            ):
                return True
            self._failed_assets.add(path)
        log.warning(
            f"  [yellow]⚠ Could not download the {label} for "
            f"{escape(str(path.parent))}[/yellow]"
        )
        if self.config.booklet_only:
            self.stats.items_failed += 1
        return False

    def _claim_path(self, path: Path, track_id: str) -> str | None:
        """
        Reserves a file for a track. Returns the ID of the track that already
        claimed it in this run, or None.
        """
        # Case-insensitive, as on Windows, macOS and network shares.
        key = str(path).casefold()
        if key in self._claimed_paths:
            return self._claimed_paths[key]
        self._claimed_paths[key] = track_id
        return None

    def _album_folder(self, final_path: Path, formatted_path: Path) -> Path | None:
        """
        Returns the folder named after the album, or None if the output template
        has none (then a folder may hold several albums).
        """
        before_album = self.config.output_template.partition("{album}")[0]
        if "%{" in before_album:  # the number of folders is not known then
            return None
        depth = before_album.count("/") + 1
        levels_up = len(formatted_path.parts) - depth
        return final_path.parents[levels_up - 1] if levels_up > 0 else None

    def _album_suffix(self, album_meta: dict[str, Any]) -> str:
        """
        Distinguishes the covers and booklets of different albums if the output
        template puts them in one folder.
        """
        folders = self.config.output_template.rpartition("/")[0]
        if "{album}" in folders or "{album_id}" in folders:
            return ""
        return safe_dir_name(f"-{album_meta.get('id') or 'unknown'}")

    async def _download_audio(
        self,
        url: str,
        temp_path: Path,
        refresh_url: Callable[[], Awaitable[str | None]] | None,
        **options: Any,
    ) -> None:
        """
        Downloads the audio file. If that keeps failing, asks for a fresh link and
        tries again; asking also waits until Qobuz can be reached again.
        """
        self.stats.fetches += 1
        for is_last in (False, False, True):
            try:
                await self.downloader.download_file(
                    url=url, destination_path=str(temp_path), **options
                )
                return
            except (TimeoutError, aiohttp.ClientError) as e:
                new_url = None
                if refresh_url and not is_last:
                    log.debug(f"Asking for a fresh link after: {describe_error(e)}")
                    new_url = await refresh_url()
                if not new_url:
                    raise
                url = new_url

    async def _is_other_edition(self, folder: Path, upc: str | None) -> bool:
        """Tells whether an album folder already belongs to a different release."""
        if not upc:
            return False
        key = str(folder).casefold()
        async with self._folder_lock:
            if key not in self._folder_owners:
                self._folder_owners[key] = (
                    await asyncio.to_thread(FileIntegrityChecker.find_barcode, folder)
                    or upc
                )
        return not FileIntegrityChecker.is_same_barcode(self._folder_owners[key], upc)

    async def _find_damage(self, path: Path, is_mp3: bool) -> str | None:
        """Returns what is wrong with a file, or None if it is sound (--verify)."""
        async with self._verify_slots:
            damage = await FileIntegrityChecker.find_damage(str(path), is_mp3)
        if not damage:
            self.stats.tracks_verified += 1
        return damage

    async def _verify_existing(
        self, path: Path, is_mp3: bool, track_meta: dict[str, Any], display_title: str
    ) -> bool:
        """
        Checks a file from an earlier run. A damaged one is only reported: it is
        the user's file by now, so it is not deleted here.
        """
        try:
            damage = await self._find_damage(path, is_mp3)
        except QobuzCliError as e:
            self.stats.tracks_failed += 1
            log.error(f"  [red]✗ Not checked:[/] {display_title} ({e})")
            return False
        if damage:
            self.stats.tracks_failed += 1
            log.error(
                f"  [red]✗ Damaged:[/] {display_title} ({damage}). Delete "
                f"{escape(str(path))} and run this again to replace it."
            )
            return False
        await self._warn_if_short(path, is_mp3, track_meta, display_title)
        return True

    async def _download_checked_audio(
        self,
        url: str,
        temp_path: Path,
        is_mp3: bool,
        display_title: str,
        refresh_url: Callable[[], Awaitable[str | None]] | None,
        **options: Any,
    ) -> None:
        """Downloads the audio; with --verify, a damaged file is fetched once more."""
        for is_last in (False, True):
            await self._download_audio(url, temp_path, refresh_url, **options)
            # Check before the file gets its final name: a bad file left there would
            # be skipped as "already exists" on the next run.
            is_valid = await (
                FileIntegrityChecker.check_mp3_async(str(temp_path))
                if is_mp3
                else FileIntegrityChecker.check_flac_async(str(temp_path))
            )
            if not self.config.verify:
                if is_valid:
                    return
                raise FileIntegrityError("Downloaded file failed integrity check.")
            damage = "not an audio file"
            if is_valid:
                damage = await self._find_damage(temp_path, is_mp3)
            if not damage:
                return
            if is_last:
                raise FileIntegrityError(f"The downloaded file is damaged: {damage}.")
            log.warning(
                f"  [yellow]⚠ {display_title} arrived damaged ({damage}). "
                "Downloading it again.[/yellow]"
            )
            url = (await refresh_url() if refresh_url else None) or url

    async def _warn_if_short(
        self, path: Path, is_mp3: bool, track_meta: dict[str, Any], display_title: str
    ) -> None:
        """
        Warns when a file is clearly shorter than Qobuz lists it. Only a warning:
        the listed durations are sometimes wrong.
        """
        listed = track_meta.get("duration") or 0
        actual = await asyncio.to_thread(
            FileIntegrityChecker.get_duration, str(path), is_mp3
        )
        if self.config.verify and listed and abs(listed - actual) > 2:
            self.stats.length_differs += 1
        elif listed - actual <= 5:
            return
        log.warning(
            f"  [yellow]⚠ {display_title} is {actual:.0f}s long, but Qobuz "
            f"lists {listed}s.[/yellow]"
        )

    async def process_track(
        self,
        track_meta: dict[str, Any],
        album_meta: dict[str, Any],
        track_url: str | None,
        output_dir_override: Path | None = None,
        album_id: str | None = None,
        actual_format_id: int | None = None,
        refresh_url: Callable[[], Awaitable[str | None]] | None = None,
    ) -> dict[str, Any] | None:
        """
        Manages the complete lifecycle of downloading and saving a track.
        """
        track_id = str(track_meta["id"])
        quality_id = (
            actual_format_id if actual_format_id is not None else self.config.quality
        )
        quality_info = get_quality_info(quality_id)
        ext = quality_info["ext"]
        is_mp3 = ext == "mp3"

        # Get the full formatted path first
        full_formatted_path = self.path_formatter.format_path(
            track_meta, album_meta, ext
        )

        # Handle output directory override
        if output_dir_override:
            first_part = full_formatted_path.parts[0]
            album_artist = (album_meta.get("artist") or {}).get("name") or ""
            if output_dir_override.name == first_part or (
                # The same name, but with other characters replaced ("AC/DC").
                self.config.output_template.startswith("{albumartist}/")
                and output_dir_override.name == safe_dir_name(album_artist)
            ):
                final_path = output_dir_override / Path(*full_formatted_path.parts[1:])
            else:
                final_path = output_dir_override / full_formatted_path
        else:
            final_path = full_formatted_path

        final_dir = final_path.parent

        # Only create directory if NOT in dry run mode
        if not self.config.dry_run:
            create_dir(final_dir)

        # Create enhanced display title with album name
        album_title = album_meta.get("title", "Unknown Album")
        track_title = get_track_title(track_meta)
        track_display_title = f"{escape(album_title)} - {escape(track_title)}"

        if self.config.dry_run:
            self.stats.tracks_downloaded += 1
            # Use console.print to ensure it appears above the Live display
            self.progress_manager.console.print(
                f"  [cyan]→ (Dry Run)[/] Would save to [dim]{escape(str(final_path))}"
                "[/dim]"
            )
            # Increment skipped for progress tracking
            self.progress_manager.increment_skipped()
            return track_meta

        album_folder = self._album_folder(final_path, full_formatted_path)
        # Only for whole albums: playlists and single tracks may mix editions as long
        # as no file clashes. A self-titled album can end up in the artist's folder.
        if (
            album_id
            and album_folder
            and album_folder != output_dir_override
            and await self._is_other_edition(album_folder, album_meta.get("upc"))
        ):
            self.stats.tracks_failed += 1
            log.error(
                f"  [red]✗ Failed:[/] {track_display_title} (the folder "
                f"{escape(str(album_folder))} holds a different edition; use another "
                "folder, or add {album_id} to the output template)"
            )
            return None

        if not self.config.booklet_only:
            owner = self._claim_path(final_path, track_id)
            if owner == track_id:
                self.stats.tracks_skipped_exists += 1
                self.progress_manager.increment_skipped()
                log.info(
                    f"  [yellow]○ Skipping:[/] [dim]{escape(final_path.name)}[/dim]"
                    " (requested twice)"
                )
                return None
            if owner is not None:
                self.stats.tracks_failed += 1
                log.error(
                    f"  [red]✗ Failed:[/] {track_display_title} (another track in "
                    f"this run uses the same file, {escape(str(final_path))}; use an "
                    "output template that tells them apart)"
                )
                return None

        # Embedded covers must be right; otherwise one picture per folder is enough.
        suffix = self._album_suffix(album_meta)
        cover_path = final_dir / f"cover{suffix if self.config.embed_art else ''}.jpg"
        cover_url = album_meta.get("image", {}).get("large")
        if cover_url and not self.config.no_cover and not self.config.booklet_only:
            await self._fetch_asset(
                cover_url, cover_path, "cover", self.config.og_cover
            )

        # Download the album's digital booklet (PDF) if one is available.
        booklet_url = extract_booklet_url(album_meta)
        if booklet_url and await self._fetch_asset(
            booklet_url, final_dir / f"booklet{suffix}.pdf", "booklet"
        ):
            self.progress_manager.log_message(
                "  [green]📖 Booklet saved:[/] [dim]booklet.pdf[/dim]"
            )

        # In booklet-only mode, stop after fetching the booklet PDF.
        if self.config.booklet_only:
            self.progress_manager.increment_skipped()
            return track_meta

        if not track_url:
            self.stats.tracks_failed += 1
            log.error(f"  [red]✗ Failed:[/] {track_display_title} (No download URL)")
            return None

        path_is_file = await asyncio.to_thread(final_path.is_file)
        if path_is_file and not await asyncio.to_thread(
            FileIntegrityChecker.is_same_release,
            str(final_path),
            album_meta.get("upc"),
        ):
            self.stats.tracks_failed += 1
            log.error(
                f"  [red]✗ Failed:[/] {track_display_title} (a different edition "
                f"already has a file at {escape(str(final_path))}; use another "
                "output template or folder)"
            )
            return None
        if path_is_file:
            if self.config.verify and not await self._verify_existing(
                final_path, is_mp3, track_meta, track_display_title
            ):
                return None
            self.stats.tracks_skipped_exists += 1
            self.progress_manager.increment_skipped()
            log.info(
                f"  [yellow]○ Skipping:[/] [dim]{escape(final_path.name)}[/dim]"
                " (already exists)"
            )
            return None

        temp_path = final_path.with_name(
            # Unique, in case another qcli process fetches the same track.
            f".{track_id}.{os.getpid()}.tmp"
        )

        await asyncio.to_thread(_remove_stale_temp_files, final_dir, track_id)

        # Estimate file size for progress bar
        size_estimate = track_meta.get("duration", 180) * (
            100 * 1024 if ext == "flac" else 40 * 1024
        )
        quality_str = quality_info["short"]

        # Estimate file size for display
        estimated_mb = size_estimate / (1024 * 1024)
        size_str = (
            f"{estimated_mb:.1f} MB"
            if estimated_mb >= 1
            else f"{estimated_mb * 1024:.0f} KB"
        )

        task_id = self.progress_manager.add_track_task(
            track_display_title,
            total_size=size_estimate,
            quality=quality_str,
            file_size_str=size_str,
        )

        try:
            await self._download_checked_audio(
                track_url,
                temp_path,
                is_mp3,
                track_display_title,
                refresh_url,
                total_size_estimate=size_estimate,
                stats=self.stats,
                progress_manager=self.progress_manager,
                task_id=task_id,
                max_workers=self.config.max_workers,
            )

            await self._warn_if_short(
                temp_path, is_mp3, track_meta, track_display_title
            )

            tag_success = await asyncio.to_thread(
                self.tagger.tag_file,
                str(temp_path),
                str(final_path),
                track_meta,
                album_meta,
                is_mp3,
                str(cover_path),
            )
            if not tag_success:
                raise QobuzCliError(
                    "Failed to write metadata tags to the downloaded file."
                )

            if self.lyrics:
                try:
                    await self.lyrics.process(
                        str(final_path), is_mp3, track_meta, album_meta
                    )
                except Exception as e:
                    self.stats.lyrics_failed += 1
                    log.debug(f"No lyrics for {track_display_title}: {e}")

            self.stats.tracks_downloaded += 1
            final_path_exists = await asyncio.to_thread(final_path.exists)
            if final_path_exists:
                downloaded_size = (await asyncio.to_thread(final_path.stat)).st_size
                self.stats.total_size_downloaded += downloaded_size

            self.progress_manager.remove_task(task_id, success=True)
            if album_id:
                self.progress_manager.increment_album_progress(album_id)
            return track_meta

        except Exception as e:
            self.stats.tracks_failed += 1
            self.progress_manager.remove_task(task_id, success=False)
            log.error(
                f"  [red]✗ Failed:[/] {track_display_title} "
                f"({escape(describe_error(e))})",
                # Not for network errors: their text has the full link.
                exc_info=log.getEffectiveLevel() == logging.DEBUG
                and not isinstance(e, aiohttp.ClientError),
            )
            return None
        finally:
            temp_path_exists = await asyncio.to_thread(temp_path.exists)
            if temp_path_exists:
                with suppress(OSError):
                    await asyncio.to_thread(temp_path.unlink)
