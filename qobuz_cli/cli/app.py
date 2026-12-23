"""
Defines the command-line interface for the application using Typer.
Enhanced with stdin URL processing support.
"""

import asyncio
import logging
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from enum import StrEnum
from pathlib import Path

import aiohttp
import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.markup import escape

from qobuz_cli import __version__
from qobuz_cli.api.client import QobuzAPIClient
from qobuz_cli.core.download_manager import DownloadManager
from qobuz_cli.core.track_processor import extract_booklet_url
from qobuz_cli.exceptions import QobuzCliError
from qobuz_cli.media import FileIntegrityChecker
from qobuz_cli.media.downloader import close_connection_pool
from qobuz_cli.storage.archive import TrackArchive
from qobuz_cli.storage.config_manager import ConfigManager
from qobuz_cli.utils.formatting import describe_error
from qobuz_cli.utils.path import parse_qobuz_url
from qobuz_cli.web.bundle_fetcher import BundleFetcher

from .formatters import (
    print_album_info,
    print_album_list,
    print_config,
    print_output_template_help,
    print_stats_table,
    print_summary_panel,
    print_validation_table,
)
from .progress_manager import ProgressManager

console = Console()

logging.basicConfig(
    level="INFO",
    format="%(message)s",
    datefmt="[%X]",
    handlers=[
        RichHandler(
            console=console,
            rich_tracebacks=True,
            show_path=False,
            show_level=False,
            markup=True,
        )
    ],
)
log = logging.getLogger("qobuz_cli")

app = typer.Typer(
    name="qobuz-cli",
    help=(
        "A fast, modern, and concurrent music downloader from Qobuz. Use 'qcli"
        " <command> --help' for more info."
    ),
    rich_markup_mode="rich",
    pretty_exceptions_show_locals=False,
    add_completion=False,
)


class LyricsMode(StrEnum):
    """How fetched lyrics should be saved."""

    embed = "embed"
    lrc = "lrc"
    both = "both"


def get_config_dir() -> Path:
    if os.name == "nt":
        base_dir = Path(os.getenv("APPDATA", "~\\AppData\\Roaming"))
    else:
        base_dir = Path(os.getenv("XDG_CONFIG_HOME", "~/.config"))
    return base_dir.expanduser() / "qobuz-cli"


CONFIG_DIR = get_config_dir()
CONFIG_FILE = CONFIG_DIR / "config.ini"


@app.callback(invoke_without_command=True)
def main_callback(
    ctx: typer.Context,
    verbose: int = typer.Option(
        0,
        "--verbose",
        "-v",
        count=True,
        help="Increase logging verbosity (-vv for debug).",
    ),
    version: bool = typer.Option(
        False, "--version", help="Show version and exit.", is_eager=True
    ),
    show_config: bool = typer.Option(
        False, "--show-config", help="Display the current configuration."
    ),
    output_help: bool = typer.Option(
        False,
        "--output-help",
        help="Show detailed help for formatting the output path and exit.",
        is_eager=True,
    ),
    clear_cache: bool = typer.Option(
        False, "--clear-cache", help="Clear the metadata cache and exit."
    ),
):
    """Qobuz Downloader CLI"""
    if output_help:
        print_output_template_help()
        raise typer.Exit()

    if version:
        console.print(f"[bold]qobuz-cli[/bold] version [cyan]{__version__}[/cyan]")
        raise typer.Exit()

    log_level = "INFO"
    if verbose >= 2:
        log_level = "DEBUG"
    logging.getLogger("qobuz_cli").setLevel(log_level)

    if clear_cache:
        from qobuz_cli.storage.cache import CacheManager

        cache = CacheManager(CONFIG_DIR)
        console.print("[cyan]Clearing metadata cache...[/cyan]")

        cache_files_before = list(cache.cache_dir.glob("*.json"))
        files_count = len(cache_files_before)

        if cache.clear():
            console.print(
                f"[green]✓ Cache cleared successfully ({files_count} entries removed"
                ").[/green]"
            )
        else:
            console.print("[red]✗ Failed to clear cache.[/red]")
        raise typer.Exit()

    if show_config:
        if not CONFIG_FILE.is_file():
            console.print(
                "[red]✗ Config file not found.[/] Run [cyan]qobuz-cli init[/cyan]"
                " first."
            )
            raise typer.Exit(code=1)
        config_manager = ConfigManager(CONFIG_FILE)
        config_manager._parser.read(CONFIG_FILE, encoding="utf-8")
        try:
            config_data = config_manager._get_config_as_dict()
        except QobuzCliError as e:
            console.print(f"[red]✗ {escape(str(e))}[/red]")
            raise typer.Exit(code=1) from e
        print_config(CONFIG_FILE, config_data)
        raise typer.Exit()

    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())


@app.command()
def init(
    token: str = typer.Argument(
        ...,
        help="Your Qobuz auth token (see the README for how to find it).",
        metavar="<TOKEN>",
    ),
    force: bool = typer.Option(
        False, "--force", "-f", help="Overwrite existing credentials without asking."
    ),
    app_id: str | None = typer.Option(
        None,
        "--app-id",
        help="Provide the Qobuz app ID manually (skips the web-player fetch).",
    ),
    app_secret: str | None = typer.Option(
        None,
        "--app-secret",
        help="Provide the Qobuz app secret manually (requires --app-id).",
    ),
):
    """Initialize configuration with your Qobuz token."""
    if (
        CONFIG_FILE.exists()
        and not force
        and not typer.confirm(
            "Configuration file already exists. Overwrite the credentials?"
        )
    ):
        raise typer.Abort()

    if bool(app_id) != bool(app_secret):
        console.print(
            "[red]✗ --app-id and --app-secret must be provided together.[/red]"
        )
        raise typer.Exit(code=1)

    config_manager = ConfigManager(CONFIG_FILE)
    try:
        # A new token must not reset quality, output template and so on.
        old_settings = config_manager.read_settings()
    except QobuzCliError as e:
        console.print(f"[red]✗ {escape(str(e))}. Correct it and try again.[/red]")
        raise typer.Exit(code=1) from e

    async def _init_async():
        if app_id and app_secret:
            console.print(
                "[cyan]Using the provided app ID and secret "
                "(skipping the web-player fetch).[/cyan]"
            )
            settings = {"app_id": app_id, "secrets": [app_secret]}
        else:
            console.print(
                "\n[cyan]Fetching API secrets from Qobuz web player...[/cyan]"
            )
            try:
                bundle = await BundleFetcher.fetch()
                fetched_app_id = bundle.extract_app_id()
                secrets = list(bundle.extract_secrets().values())
                console.print("[green]✓ Secrets fetched successfully.[/green]")
            except Exception as e:
                detail = str(e) or type(e).__name__
                console.print(f"[red]✗ Failed to fetch secrets: {detail}[/red]")
                raise typer.Exit(code=1) from e
            settings = {"app_id": fetched_app_id, "secrets": secrets}

        settings["token"] = token
        console.print("[green]✓ Using token authentication.[/green]")

        config_manager.save_new_config({**old_settings, **settings})
        console.print(
            f"\n[bold green]✓ Configuration saved to '{CONFIG_FILE}'[/bold green]"
        )
        console.print("Ready to download! Try: [cyan]qobuz-cli download <URL>[/cyan]")

    asyncio.run(_init_async())


def _read_urls_from_stdin() -> list[str]:
    """Reads URLs from stdin, one per line."""
    if sys.stdin.isatty():
        console.print(
            "[yellow]⚠️  No input detected on stdin. Please pipe URLs or redirect"
            " a file.[/yellow]"
        )
        console.print(
            "[dim]Examples:[/dim]\n"
            "  [cyan]cat urls.txt | qcli download --stdin[/cyan]\n"
            "  [cyan]qcli download --stdin < urls.txt[/cyan]\n"
            "  [cyan]echo 'https://...' | qcli download --stdin[/cyan]"
        )
        raise typer.Exit(code=1)

    urls = []
    console.print("[dim]Reading URLs from stdin...[/dim]")
    try:
        for line in sys.stdin:
            line = line.strip()
            if line and not line.startswith("#"):
                urls.append(line)
    except KeyboardInterrupt:
        console.print("\n[yellow]⚠️  Input interrupted.[/yellow]")
        raise typer.Exit(code=1) from None

    if not urls:
        console.print("[yellow]⚠️  No valid URLs found in stdin.[/yellow]")
        raise typer.Exit(code=1)

    console.print(f"[green]✓ Read {len(urls)} URLs from stdin.[/green]")
    return urls


@app.command(name="download")
def download_command(
    urls: list[str] | None = typer.Argument(  # noqa: B008
        None, help="One or more Qobuz URLs or paths to files containing URLs."
    ),
    # --- Core Download Options ---
    quality: int | None = typer.Option(
        None,
        "-q",
        "--quality",
        help=(
            "Set quality. 1: MP3 320, 2: CD (16/44.1), 3: Hi-Res (24/96), "
            "4: Hi-Res+ (24/192)."
        ),
    ),
    output_template: str | None = typer.Option(
        None,
        "-o",
        "--output",
        help="Define the download path. Use qcli --output-help for all placeholders.",
    ),
    workers: int | None = typer.Option(
        None,
        "-w",
        "--workers",
        help=(
            "Number of simultaneous downloads (default 8, override default in config)."
        ),
    ),
    # --- File & Artwork Options ---
    embed_art: bool | None = typer.Option(
        None,
        "--embed-art/--no-embed-art",
        help="Save the cover art inside the audio file's metadata.",
    ),
    no_cover: bool | None = typer.Option(
        None,
        "--no-cover/--cover",
        help="Do not save the separate 'cover.jpg' file.",
    ),
    og_cover: bool | None = typer.Option(
        None,
        "--og-cover/--no-og-cover",
        help="Download cover art in its original resolution (not 600x600).",
    ),
    no_m3u: bool | None = typer.Option(
        None,
        "--no-m3u/--m3u",
        help="Do not create a .m3u playlist file when downloading a playlist.",
    ),
    replaygain: bool | None = typer.Option(
        None,
        "--replaygain/--no-replaygain",
        help="Write Qobuz ReplayGain (track gain/peak) tags to downloaded files.",
    ),
    lyrics: bool | None = typer.Option(
        None,
        "--lyrics/--no-lyrics",
        help="Fetch synced lyrics from LRCLIB (embeds into tags by default).",
    ),
    lyrics_mode: LyricsMode | None = typer.Option(  # noqa: B008
        None,
        "--lyrics-mode",
        help="How to save lyrics: embed (default), lrc, or both.",
        case_sensitive=False,
    ),
    booklet_only: bool | None = typer.Option(
        None,
        "--booklet-only",
        help="Download only the album booklet PDF; skip audio, cover, tags.",
    ),
    # --- Content Filtering Options ---
    no_fallback: bool | None = typer.Option(
        None,
        "--no-fallback/--fallback",
        help="Skip tracks if requested quality is unavailable (no downgrading).",
    ),
    smart_discography: bool | None = typer.Option(
        None,
        "-s",
        "--smart/--no-smart",
        help="Filter discographies to remove duplicate albums (remasters, etc.).",
    ),
    albums_only: bool | None = typer.Option(
        None,
        "--albums-only/--all-releases",
        help="Download only full albums from discographies (skip singles/EPs).",
    ),
    # --- Behavior & Utility Options ---
    download_archive: bool | None = typer.Option(
        None,
        "--archive/--no-archive",
        help="Keep a record of downloaded tracks to avoid re-downloading them.",
    ),
    verify: bool | None = typer.Option(
        None,
        "--verify/--no-verify",
        help=(
            "Decode every file completely to check it (needs ffmpeg); a damaged "
            "download is fetched once more."
        ),
    ),
    pause: str | None = typer.Option(
        None,
        "--pause",
        help=(
            "Wait between albums, e.g. 10m, or 5-15m for a random time in that range."
        ),
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Simulate the download process without writing any files.",
    ),
    stdin: bool = typer.Option(
        False, "--stdin", help="Read URLs from standard input, one URL per line."
    ),
):
    """Download music from Qobuz."""
    if stdin and urls:
        console.print(
            "[yellow]⚠️  Both URLs and --stdin provided. Using --stdin only.[/yellow]"
        )
        urls = _read_urls_from_stdin()
    elif stdin:
        urls = _read_urls_from_stdin()
    elif not urls:
        console.print(
            "[red]✗ No URLs provided.[/red] "
            "Use: [cyan]qcli download <URL>[/cyan] or [cyan]--stdin[/cyan]"
        )
        raise typer.Exit(code=1)

    cli_options = {
        key: value
        for key, value in {
            "source_urls": urls,
            "quality": quality,
            "output_template": output_template,
            "max_workers": workers,
            "embed_art": embed_art,
            "no_cover": no_cover,
            "og_cover": og_cover,
            "albums_only": albums_only,
            "no_m3u": no_m3u,
            "replaygain": replaygain,
            "lyrics": lyrics,
            "lyrics_mode": lyrics_mode.value if lyrics_mode else None,
            "booklet_only": booklet_only,
            "no_fallback": no_fallback,
            "smart_discography": smart_discography,
            "download_archive": download_archive,
            "verify": verify,
            "pause": pause,
            "dry_run": dry_run,
        }.items()
        if value is not None
    }
    if "dry_run" not in cli_options:
        cli_options["dry_run"] = dry_run

    async def _download_async():
        api_client = None
        manager = None
        duration = 0
        progress_stats = None

        # "systemctl stop" and "kill" clean up like Ctrl-C does.
        task = asyncio.current_task()
        with suppress(NotImplementedError, RuntimeError, ValueError):
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)

        dry_run_mode = cli_options.get("dry_run", False)

        async with ProgressManager(
            console=console, dry_run=dry_run_mode
        ) as progress_manager:
            try:
                config_manager = ConfigManager(CONFIG_FILE)
                config = config_manager.load_config(cli_options)
                if (
                    config.verify
                    and not dry_run_mode
                    and not FileIntegrityChecker.can_verify()
                ):
                    raise QobuzCliError("--verify needs ffmpeg, which is not installed")

                api_client = QobuzAPIClient(
                    config.app_id, config.secrets, config.max_workers
                )

                await api_client.authenticator.authenticate_with_token(config.token)

                archive = TrackArchive(CONFIG_DIR)
                manager = DownloadManager(config, api_client, archive, progress_manager)

                if dry_run_mode:
                    console.print(
                        "[bold cyan]🎵 Starting dry run session...[/bold cyan]"
                    )
                else:
                    console.print(
                        "[bold cyan]🎵 Starting download session...[/bold cyan]"
                    )

                start_time = time.monotonic()

                try:
                    await manager.execute_downloads()
                except Exception as e:
                    manager.stats.items_failed += 1
                    log.error(f"[red]Error during downloads: {describe_error(e)}[/red]")
                    log.debug("Full traceback:", exc_info=True)

                duration = time.monotonic() - start_time
                progress_stats = progress_manager.get_statistics()

            except QobuzCliError as e:
                console.print(
                    f"[bold red]Error: {escape(describe_error(e))}[/bold red]"
                )
                raise typer.Exit(code=1) from e
            except Exception as e:
                message = escape(describe_error(e))
                console.print(f"[bold red]Unexpected error: {message}[/bold red]")
                if not isinstance(e, aiohttp.ClientError):  # its text has the full URL
                    log.debug("Full traceback:", exc_info=True)
                raise typer.Exit(code=1) from e
            finally:
                await close_connection_pool()
                if api_client:
                    await api_client.close()

        if manager:
            print_summary_panel(manager.stats, duration, progress_stats)
            if not manager.config.dry_run:
                manager.save_session_stats()
            if manager.stats.has_failures:
                raise typer.Exit(code=1)

    asyncio.run(_download_async())


def _run_lookup(lookup: Callable[[QobuzAPIClient], Awaitable[None]]) -> None:
    """Runs a read-only command with a signed-in API client."""

    async def _run():
        config = ConfigManager(CONFIG_FILE).load_config()
        api_client = QobuzAPIClient(config.app_id, config.secrets, config.max_workers)
        try:
            await api_client.authenticator.authenticate_with_token(config.token)
            await lookup(api_client)
        finally:
            await api_client.close()

    if log.level == logging.INFO:  # keep the output to the result
        log.setLevel(logging.WARNING)
    try:
        asyncio.run(_run())
    # ValueError: an answer that isn't JSON
    except (QobuzCliError, TimeoutError, aiohttp.ClientError, ValueError) as e:
        console.print(f"[bold red]Error: {escape(describe_error(e))}[/bold red]")
        raise typer.Exit(code=1) from e


@app.command()
def search(
    query: list[str] = typer.Argument(  # noqa: B008
        ..., help="What to look for, e.g. artist and title."
    ),
    limit: int = typer.Option(
        10, "-n", "--limit", min=1, max=100, help="Number of albums to show."
    ),
):
    """Search Qobuz for albums and show their quality and links."""

    async def _search(api_client: QobuzAPIClient) -> None:
        result = await api_client.search_albums(" ".join(query), limit)
        found = result.get("albums") or {}
        albums = found.get("items") or []
        if not albums:
            console.print("[yellow]No albums found.[/yellow]")
            raise typer.Exit(code=1)
        print_album_list(albums, found.get("total") or 0)

    _run_lookup(_search)


@app.command()
def info(
    urls: list[str] = typer.Argument(  # noqa: B008
        ..., help="One or more links to Qobuz albums."
    ),
):
    """Show label, quality, track count and booklet of albums."""

    async def _info(api_client: QobuzAPIClient) -> None:
        has_failed = False
        for number, url in enumerate(urls):
            if number:
                console.print()
            kind, album_id = parse_qobuz_url(url) or ("", "")
            if kind != "album":
                console.print(f"[red]✗ Not a link to an album: {escape(url)}[/red]")
                has_failed = True
                continue
            try:
                album = await api_client.fetch_album_metadata(album_id)
            except aiohttp.ClientResponseError as e:
                if e.status != 404:
                    raise
                console.print(f"[red]✗ Qobuz has no album {escape(album_id)}.[/red]")
                has_failed = True
                continue
            print_album_info(album, bool(extract_booklet_url(album)))
        if has_failed:
            raise typer.Exit(code=1)

    _run_lookup(_info)


@app.command()
def validate():
    """Validate the current configuration."""
    try:
        config_manager = ConfigManager(CONFIG_FILE)
        config = config_manager.load_config()
        print_validation_table(config)
    except QobuzCliError as e:
        console.print(f"[red]✗ Configuration is invalid: {escape(str(e))}[/red]")
        raise typer.Exit(code=1) from e


@app.command()
def stats():
    """Show statistics from the download archive."""

    async def _get_stats():
        try:
            archive = TrackArchive(CONFIG_DIR)
            stats_data = await archive.get_stats()
            if stats_data:
                print_stats_table(stats_data)
            else:
                console.print("[yellow]Could not retrieve stats.[/yellow]")
        except Exception as e:
            console.print(f"[red]Error accessing archive: {e}[/red]")

    asyncio.run(_get_stats())


@app.command()
def vacuum():
    """Optimize the download archive database."""

    async def _vacuum():
        console.print("[cyan]Optimizing archive database...[/cyan]")
        archive = TrackArchive(CONFIG_DIR)
        if await archive.vacuum():
            console.print("[green]✓ Database optimized.[/green]")
        else:
            console.print("[red]✗ Optimization failed.[/red]")

    asyncio.run(_vacuum())


@app.command(name="clear-archive")
def clear_archive(
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Bypass the confirmation prompt.",
    ),
):
    """Clear the entire download archive database."""
    if not force and not typer.confirm(
        "Are you sure you want to clear the entire download archive? "
        "This action will erase your download history and cannot be undone."
    ):
        console.print("[yellow]Operation cancelled.[/yellow]")
        raise typer.Abort()

    async def _clear_archive_async():
        console.print("[cyan]Clearing download archive...[/cyan]")
        archive = TrackArchive(CONFIG_DIR)
        if await archive.clear():
            console.print("[green]✓ Download archive cleared successfully.[/green]")
        else:
            console.print("[red]✗ Failed to clear download archive.[/red]")

    asyncio.run(_clear_archive_async())


@app.command()
def diagnose():
    """Diagnose common configuration and connectivity issues."""
    console.print("\n[bold cyan]Running diagnostics...[/bold cyan]\n")
    issues_found = False
    if CONFIG_FILE.is_file():
        console.print(f"[green]✓[/] Config file exists at: [dim]{CONFIG_FILE}[/dim]")
    else:
        console.print(
            "[red]✗ Config file not found.[/] Run [cyan]qobuz-cli init[/cyan]."
        )
        raise typer.Exit(code=1)
    try:
        config_manager = ConfigManager(CONFIG_FILE)
        config = config_manager.load_config()
        console.print("[green]✓[/] Configuration file is valid and can be loaded.")
        if not config.app_id or not config.secrets:
            console.print("[red]✗ App ID or secrets are missing.[/] Run `init` again.")
            issues_found = True
        else:
            console.print("[green]✓[/] App ID and secrets are present.")
    except QobuzCliError as e:
        console.print(f"[red]✗ Configuration validation failed: {e}[/red]")
        issues_found = True
    console.print("\n[dim]Testing connectivity to Qobuz servers...[/dim]")

    async def test_connection():
        import aiohttp

        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with (
                aiohttp.ClientSession(timeout=timeout) as session,
                session.get("https://play.qobuz.com") as resp,
            ):
                if resp.status == 200:
                    console.print("[green]✓[/] Successfully connected to Qobuz.")
                    return True
                console.print(
                    f"[red]✗ Could not connect to Qobuz (Status: {resp.status}).[/red]"
                )
                return False
        except Exception as e:
            console.print(f"[red]✗ Connection test failed: {e}[/red]")
            return False

    if not asyncio.run(test_connection()):
        issues_found = True
    console.print()
    if not issues_found:
        console.print(
            "[bold green]✓ All checks passed! Your setup looks good.[/bold green]\n"
        )
    else:
        console.print(
            "[bold red]✗ Some issues were found. "
            "Please review the messages above.[/bold red]\n"
        )
