"""Regression tests for the problems fixed in this fork."""

import asyncio
import os
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, TXXX
from typer.testing import CliRunner

from qobuz_cli import __main__ as main_module
from qobuz_cli.api.client import QobuzAPIClient
from qobuz_cli.cli import app as cli_app
from qobuz_cli.cli.formatters import print_summary_panel
from qobuz_cli.core import download_manager
from qobuz_cli.exceptions import ConfigurationError, QobuzCliError
from qobuz_cli.media import FileIntegrityChecker
from qobuz_cli.media.downloader import Downloader, close_connection_pool
from qobuz_cli.media.lyrics import LyricsProvider, LyricsUnavailableError
from qobuz_cli.media.tagger import PerformersParser, Tagger
from qobuz_cli.storage.archive import TrackArchive
from qobuz_cli.storage.config_manager import DEFAULT_OUTPUT_TEMPLATE, ConfigManager
from qobuz_cli.utils.discography import smart_discography_filter
from qobuz_cli.utils.formatting import describe_error, parse_pause
from qobuz_cli.utils.path import PathFormatter, parse_qobuz_url, safe_dir_name

TOKEN = "SECRET-TOKEN"


def flac_bytes(seconds: int) -> bytes:
    """A FLAC header announcing the given length, without audio frames."""
    packed = (44100 << 44) | (1 << 41) | (15 << 36) | (seconds * 44100)
    info = struct.pack(">HH", 4096, 4096) + bytes(6) + packed.to_bytes(8, "big")
    info += bytes(16)
    return b"fLaC\x80" + len(info).to_bytes(3, "big") + info


class FakeQobuz:
    """Settings for the fake server, plus what it was asked."""

    def __init__(self):
        self.track_ids = [1, 2]
        self.withdrawn: set[str] = set()
        self.lists_tracks = False
        self.sample = False
        self.seconds = 300
        self.album_status = 200
        self.listed: int | None = None  # how many tracks album/get lists itself
        self.album: dict = {}  # extra or changed album fields
        self.albums: dict[str, dict] = {}  # the same per album ID
        self.dead_albums: set[str] = set()
        self.cover_status = 200
        self.playlist: list = []
        self.page_size = 200
        self.same_title = False
        self.announced: int | None = None  # tracks_count/albums_count to claim
        self.albums_count: int | None = None
        self.upc = "111"
        self.audio: list[bytes] = []  # files to send, the last one repeatedly
        self.audio_failures = 0  # how many audio requests to refuse
        self.audio_links = 0
        self.artist_name = "Artist"
        self.playlist_albums: dict[int, dict] = {}  # album fields per track
        self.requests: list[web.Request] = []

    def track(self, track_id):
        return {
            "id": int(track_id),
            "title": "T" if self.same_title else f"T{track_id}",
            "track_number": 1 if self.same_title else int(track_id),
            "duration": 300,
            "performer": None,
            "composer": None,
        }

    async def handle(self, request):
        self.requests.append(request)
        path, query = request.path, request.query
        if path.endswith("user/get"):
            return web.json_response({"credential": {"parameters": {"x": 1}}})
        if path.endswith("track/get"):
            if query["track_id"] in self.withdrawn:
                return web.Response(status=404)
            return web.json_response(self.track(query["track_id"]))
        if path.endswith("track/getFileUrl"):
            self.audio_links += 1
            url = request.url.with_path("/audio").with_query(sig=self.audio_links)
            url = str(url)
            return web.json_response(
                {"url": url, "format_id": 6, "sample": self.sample}
            )
        if path.endswith("album/get"):
            album_id = query["album_id"]
            if album_id in self.dead_albums or self.album_status != 200:
                return web.Response(status=404)
            extra = {**self.album, **self.albums.get(album_id, {})}
            track_ids = extra.pop("track_ids", self.track_ids)
            if query.get("extra") == "track_ids":
                return web.json_response({"track_ids": track_ids})
            album = {
                "id": album_id,
                "title": "Album",
                "upc": self.upc,
                "label": None,
                "streamable": True,
                "tracks_count": len(track_ids),
                "artist": {"name": "Artist"},
                "release_date_original": "2000-01-01",
                **extra,
            }
            if self.lists_tracks:
                items = [self.track(i) for i in track_ids[: self.listed]]
                album["tracks"] = {"items": items}
            return web.json_response(album)
        if path.endswith("album/search"):
            found = [
                {"id": i, "title": f"Title {i}", "streamable": True, **album}
                for i, album in self.albums.items()
            ]
            return web.json_response(
                {
                    "albums": {
                        "total": len(found),
                        "items": found[: int(query["limit"])],
                    }
                }
            )
        if path.endswith("playlist/get"):
            offset = int(query.get("offset", 0))
            page = self.playlist[offset : offset + self.page_size]
            album = {"id": "p", "title": "Album", "artist": {"name": "Artist"}}
            tracks = [
                {**self.track(i), "album": {**album, **self.playlist_albums.get(i, {})}}
                for i in page
            ]
            return web.json_response(
                {
                    "name": "List",
                    "tracks_count": self.announced or len(self.playlist),
                    "tracks": {"items": tracks},
                }
            )
        if path.endswith(("artist/get", "label/get")):
            albums = [{"id": i, "artist": {"name": "Artist"}} for i in self.albums]
            return web.json_response(
                {
                    "name": self.artist_name,
                    "albums": {"items": albums},
                    "albums_count": self.albums_count,
                }
            )
        if path.endswith((".jpg", ".pdf")):
            return web.Response(status=self.cover_status, body=path.encode())
        if self.audio_failures:
            self.audio_failures -= 1
            return web.Response(status=403)
        if self.audio:
            body = self.audio.pop(0) if len(self.audio) > 1 else self.audio[0]
            return web.Response(body=body)
        return web.Response(body=flac_bytes(self.seconds))

    def count(self, ending: str) -> int:
        return sum(request.path.endswith(ending) for request in self.requests)


@pytest.fixture
def qobuz(tmp_path, monkeypatch):
    """Runs ``qcli download`` in tmp_path against a fake Qobuz."""
    server = FakeQobuz()
    config_dir = tmp_path / "config"
    ConfigManager(config_dir / "config.ini").save_new_config(
        {"token": TOKEN, "app_id": "123456789", "secrets": ["s"]}
    )
    monkeypatch.setattr(cli_app, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cli_app, "CONFIG_FILE", config_dir / "config.ini")
    monkeypatch.chdir(tmp_path)
    real_execute = download_manager.DownloadManager.execute_downloads
    real_auth = cli_app.QobuzAPIClient._initialize_session

    async def start(client):
        if not hasattr(client, "_fake"):
            app = web.Application()
            app.router.add_get("/{path:.*}", server.handle)
            client._fake = web.AppRunner(app)
            await client._fake.setup()
            site = web.TCPSite(client._fake, "127.0.0.1", 0)
            await site.start()
            port = client._fake.addresses[0][1]
            client.BASE_URL = f"http://127.0.0.1:{port}/"
        await real_auth(client)

    async def execute(manager):
        try:
            await real_execute(manager)
        finally:
            await close_connection_pool()
            await manager.api_client.close()
            await manager.api_client._fake.cleanup()

    monkeypatch.setattr(QobuzAPIClient, "_initialize_session", start)
    monkeypatch.setattr(download_manager.DownloadManager, "execute_downloads", execute)

    def download(*args, urls=("https://play.qobuz.com/album/a",), cover=False):
        options = [*args] if cover else ["--no-cover", *args]
        return CliRunner().invoke(cli_app.app, ["download", *options, *urls])

    server.download = download
    server.files = lambda: sorted(p.name for p in tmp_path.rglob("*.flac"))
    return server


def test_missing_track_list_is_rebuilt(qobuz):
    result = qobuz.download()
    assert result.exit_code == 0, result.output
    assert qobuz.files() == ["01. T1.flac", "02. T2.flac"]


def test_listed_tracks_are_not_looked_up_again(qobuz):
    qobuz.lists_tracks = True
    assert qobuz.download().exit_code == 0
    assert not [r for r in qobuz.requests if r.path.endswith("track/get")]


def test_withdrawn_track_fails_alone(qobuz):
    qobuz.withdrawn = {"1"}
    assert qobuz.download().exit_code == 1
    assert qobuz.files() == ["02. T2.flac"]


def test_failed_album_sets_exit_code(qobuz):
    qobuz.album_status = 404
    assert qobuz.download().exit_code == 1


def test_token_is_only_sent_as_header(qobuz):
    qobuz.download()
    api = [r for r in qobuz.requests if r.path != "/audio"]
    assert api
    assert all(r.headers["X-User-Auth-Token"] == TOKEN for r in api)
    assert not any(TOKEN in str(r.url) for r in qobuz.requests)
    audio = [r for r in qobuz.requests if r.path == "/audio"]
    assert audio
    assert not any("X-User-Auth-Token" in r.headers for r in audio)


def test_preview_is_refused(qobuz):
    qobuz.sample = True
    assert qobuz.download().exit_code == 1
    assert qobuz.files() == []


def test_broken_file_is_not_kept(qobuz):
    qobuz.seconds = 0
    assert qobuz.download().exit_code == 1
    assert qobuz.files() == []
    qobuz.seconds = 300
    assert qobuz.download().exit_code == 0
    assert len(qobuz.files()) == 2


def test_full_length_file_gives_no_warning(qobuz, caplog):
    assert qobuz.download().exit_code == 0
    assert "but Qobuz lists" not in caplog.text


def test_short_file_warns_but_is_kept(qobuz, caplog):
    qobuz.seconds = 100
    result = qobuz.download()
    assert result.exit_code == 0
    assert "is 100s long, but Qobuz lists 300s" in caplog.text
    assert len(qobuz.files()) == 2


def test_archive_accepts_tracks_without_performer(qobuz):
    assert qobuz.download("--archive").exit_code == 0


def test_other_edition_is_not_skipped_silently(qobuz, tmp_path):
    assert qobuz.download().exit_code == 0
    assert qobuz.download().exit_code == 0  # same edition: just skipped
    for path in tmp_path.rglob("*.flac"):
        audio = FLAC(path)
        audio["BARCODE"] = "222"
        audio.save()
    assert qobuz.download().exit_code == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_config_is_private(tmp_path):
    path = tmp_path / "config.ini"
    path.write_text("old")
    path.chmod(0o644)
    ConfigManager(path).save_new_config({"token": TOKEN})
    assert path.stat().st_mode & 0o777 == 0o600


def test_partial_asset_is_removed(tmp_path):
    async def cut_off(request):
        response = web.StreamResponse(headers={"Content-Length": "100000"})
        await response.prepare(request)
        await response.write(b"x" * 500)
        request.transport.close()
        return response

    async def scenario():
        app = web.Application()
        app.router.add_get("/", cut_off)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/"
        downloader = Downloader(base_delay=0)
        await downloader.download_asset(url, str(tmp_path / "booklet.pdf"), False)
        await close_connection_pool()
        await runner.cleanup()

    asyncio.run(scenario())
    assert list(tmp_path.iterdir()) == []


def format_path(track=None, **album) -> Path:
    album = {"artist": {"name": "A"}, "title": "Album", **album}
    track = {"title": "x", "track_number": 1, **(track or {})}
    return PathFormatter(DEFAULT_OUTPUT_TEMPLATE).format_path(track, album, "flac")


@pytest.mark.parametrize("letter", ["a", "ä", "音"])
def test_long_names_fit_the_file_system(tmp_path, letter):
    path = tmp_path / format_path({"title": letter * 400}, title=letter * 400)
    path.parent.mkdir(parents=True)
    path.touch()
    assert path.suffix == ".flac"


def test_editions_get_their_own_folder():
    assert format_path(version="Deluxe") != format_path()


def test_names_cannot_leave_the_download_folder():
    assert ".." not in format_path(artist={"name": ".."}).parts
    assert safe_dir_name("..") == "_"


def test_empty_metadata_fields():
    album = {"artist": None, "label": None, "media_count": None}
    track = {"title": "x", "composer": None, "performer": None}
    assert Tagger(False)._get_common_tags(track, album)["artist"] == ["Unknown Artist"]
    assert format_path(track, **album).name == "01. x.flac"


def test_archive_accepts_empty_performer(tmp_path):
    archive = TrackArchive(tmp_path)
    assert archive._add_batch_sync([{"id": 1, "performer": None, "album": None}])


def test_smart_filter_keeps_numbered_works():
    def album(title):
        return {"artist": {"name": "K"}, "title": title}

    works = [album(f"Beethoven: Symphony No. {i}") for i in range(1, 10)]
    works += [album("Bach: Suite II"), album("Bach: Suite III")]
    assert len(smart_discography_filter(works)) == 11
    assert len(smart_discography_filter([album("X"), album("X (Deluxe)")])) == 1


# --- Second round: partial lists, clashes, reporting


def test_partial_track_list_is_completed(qobuz):
    qobuz.track_ids = [1, 2, 3, 4]
    qobuz.lists_tracks, qobuz.listed = True, 2
    assert qobuz.download().exit_code == 0
    assert len(qobuz.files()) == 4
    assert qobuz.count("track/get") == 2  # only the ones left out


def test_tracks_qobuz_does_not_name_are_failures(qobuz):
    qobuz.album = {"tracks_count": 5}
    result = qobuz.download()
    assert result.exit_code == 1
    assert len(qobuz.files()) == 2
    assert "Failed: 3" in " ".join(result.output.replace("│", " ").split())


def test_album_without_any_tracks_is_a_failure(qobuz):
    qobuz.track_ids = []
    assert qobuz.download().exit_code == 1


def test_incomplete_list_is_not_cached(qobuz):
    qobuz.withdrawn = {"1"}
    assert qobuz.download().exit_code == 1
    qobuz.withdrawn = set()
    assert qobuz.download().exit_code == 0
    assert len(qobuz.files()) == 2


def test_unavailable_album_is_a_failure(qobuz):
    qobuz.album = {"streamable": False}
    assert qobuz.download().exit_code == 1
    assert qobuz.files() == []


def test_two_editions_in_one_run_do_not_overwrite(qobuz):
    qobuz.albums = {
        "a": {"upc": "111", "track_ids": [1, 2]},
        "b": {"upc": "222", "track_ids": [1, 2, 3]},
    }
    qobuz.track = lambda i: {
        "id": int(i),
        "title": "T",
        "track_number": 1,
        "duration": 300,
    }
    urls = [f"https://play.qobuz.com/album/{i}" for i in ("a", "b")]
    result = qobuz.download(urls=urls)
    assert result.exit_code == 1
    assert len(qobuz.files()) == 1


def test_discs_with_equal_names_do_not_overwrite(qobuz):
    qobuz.same_title = True
    result = qobuz.download("-o", "{album}/{tracknumber}. {tracktitle}.{ext}")
    assert result.exit_code == 1
    assert qobuz.files() == ["01. T.flac"]
    assert qobuz.count("/audio") == 1


def test_track_requested_twice_is_downloaded_once(qobuz):
    qobuz.playlist = [1, 1, 2]
    url = "https://play.qobuz.com/playlist/9"
    result = qobuz.download(urls=[url])
    assert result.exit_code == 0, result.output
    assert len(qobuz.files()) == 2
    assert qobuz.count("/audio") == 2


def test_short_pages_do_not_end_a_playlist(qobuz):
    qobuz.playlist, qobuz.page_size = list(range(1, 31)), 10
    url = "https://play.qobuz.com/playlist/9"
    assert qobuz.download(urls=[url]).exit_code == 0
    assert len(qobuz.files()) == 30


def test_links_are_fetched_when_needed(qobuz):
    qobuz.track_ids = list(range(1, 11))
    assert qobuz.download("-w", "1").exit_code == 0
    kinds = [
        "link" if r.path.endswith("getFileUrl") else "audio"
        for r in qobuz.requests
        if r.path.endswith(("getFileUrl", "/audio"))
        and r.query.get("track_id") != "5966783"  # the login check
    ]
    assert kinds == ["link", "audio"] * 10


def test_one_dead_album_does_not_stop_an_artist(qobuz):
    qobuz.albums = {"a": {"title": "One"}, "b": {"title": "Two"}}
    qobuz.dead_albums = {"a"}
    result = qobuz.download(urls=["https://play.qobuz.com/artist/1"])
    assert result.exit_code == 1
    assert len(qobuz.files()) == 2


def test_failed_album_shows_in_the_summary(qobuz):
    qobuz.dead_albums = {"a"}
    output = qobuz.download().output
    assert "Albums/links failed" in output
    assert "Download Complete" not in output
    assert (
        "Download Complete"
        in qobuz.download(urls=["https://play.qobuz.com/album/b"]).output
    )


def test_unusable_input_is_a_failure(qobuz, tmp_path):
    assert qobuz.download(urls=["https://example.com/x"]).exit_code == 1
    bad = tmp_path / "list.txt"
    bad.write_bytes(b"\xff\xfe\xff")
    assert qobuz.download(urls=[str(bad)]).exit_code == 1


def test_crash_is_a_failure(qobuz, monkeypatch):
    async def crash(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(download_manager.DownloadManager, "execute_downloads", crash)
    assert qobuz.download().exit_code == 1


def test_missing_cover_is_tried_once_and_only_warns(qobuz, caplog):
    qobuz.track_ids = list(range(1, 9))
    qobuz.cover_status = 404
    qobuz.album = {"image": {"large": "http://127.0.0.1:1/x_600.jpg"}}
    original = Downloader.download_file

    async def local(self, url, *args, **kwargs):
        if url.endswith(".jpg"):
            url = next(str(r.url.with_path("/x.jpg")) for r in qobuz.requests)
        await original(self, url, *args, **kwargs)

    Downloader.download_file = local
    try:
        assert qobuz.download(cover=True).exit_code == 0
    finally:
        Downloader.download_file = original
    assert qobuz.count(".jpg") == 1
    assert caplog.text.count("Could not download the cover") == 1


def test_booklet_only_leaves_the_archive_alone(qobuz, tmp_path):
    booklet = {"file_format_id": 21, "url": "http://127.0.0.1:1/b.pdf"}
    qobuz.album = {"goodies": [booklet]}

    async def save(self, url, destination_path, *args, **kwargs):
        Path(destination_path).write_bytes(b"pdf")
        return True

    original, Downloader.download_asset = Downloader.download_asset, save
    try:
        assert qobuz.download("--booklet-only", "--archive").exit_code == 0
    finally:
        Downloader.download_asset = original
    assert len(list(tmp_path.rglob("booklet.pdf"))) == 1
    assert qobuz.count("getFileUrl") == 1  # the login check only
    assert qobuz.download("--archive").exit_code == 0
    assert len(qobuz.files()) == 2


def test_booklet_of_an_archived_album_can_still_be_fetched(qobuz, tmp_path):
    assert qobuz.download("--archive").exit_code == 0
    qobuz.album = {"goodies": [{"file_format_id": 21, "url": "http://127.0.0.1:1/b"}]}

    async def save(self, url, destination_path, *args, **kwargs):
        Path(destination_path).write_bytes(b"pdf")
        return True

    original, Downloader.download_asset = Downloader.download_asset, save
    (tmp_path / "config" / "cache").rename(tmp_path / "old-cache")
    try:
        assert qobuz.download("--booklet-only", "--archive").exit_code == 0
    finally:
        Downloader.download_asset = original
    assert len(list(tmp_path.rglob("booklet.pdf"))) == 1


def test_missing_booklet_fails_in_booklet_only_mode(qobuz):
    booklet = {"file_format_id": 21, "url": "http://127.0.0.1:1/b.pdf"}
    qobuz.album = {"goodies": [booklet]}

    async def fail(self, *args, **kwargs):
        return False

    original, Downloader.download_asset = Downloader.download_asset, fail
    try:
        assert qobuz.download("--booklet-only").exit_code == 1
    finally:
        Downloader.download_asset = original


def test_empty_fields_do_not_fail_tracks(qobuz):
    qobuz.album = {"image": None, "goodies": None, "media_count": None}
    track = qobuz.track
    qobuz.track = lambda i: {**track(i), "duration": None, "title": None}
    assert qobuz.download(cover=True).exit_code == 0
    assert len(qobuz.files()) == 2


def test_lastfm_lookup_failures_count(qobuz):
    async def scenario():
        client = QobuzAPIClient("123456789", ["s"])

        async def fail(track_id):
            raise RuntimeError("gone")

        client.fetch_track_metadata = fail
        manager = download_manager.DownloadManager.__new__(
            download_manager.DownloadManager
        )
        manager.api_client = client
        manager.config = type("C", (), {"dry_run": True, "no_m3u": True})()
        manager.stats = download_manager.DownloadStats()
        manager._processed_ids_lock = asyncio.Lock()
        manager._processed_playlist_ids = set()
        manager.track_processor = type("T", (), {})()
        manager.track_processor.progress_manager = type(
            "P", (), {"add_to_total": lambda *a: 0, "log_message": lambda *a: 0}
        )()
        await manager._process_playlist("x", "Title", ["1", "2"])
        return manager.stats

    assert asyncio.run(scenario()).tracks_failed == 2


def test_cut_connection_without_length_is_noticed(tmp_path):
    """Without a length, a cut-off download looks complete."""

    async def answer(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"x" * 500)
        await writer.drain()
        writer.close()

    async def scenario():
        server = await asyncio.start_server(answer, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        url, path = f"http://127.0.0.1:{port}/", str(tmp_path / "x")
        try:
            with pytest.raises(aiohttp.ClientPayloadError):
                await Downloader(base_delay=0).download_file(url, path, 0)
        finally:
            await close_connection_pool()
            server.close()

    asyncio.run(scenario())


def test_original_cover_falls_back_to_normal_size(tmp_path):
    asked = []

    async def fake(url, path, **kwargs):
        asked.append(url)
        if "_org." in url:
            raise RuntimeError("404")
        Path(path).write_bytes(b"jpg")

    downloader = Downloader()
    downloader.download_file = fake
    target = tmp_path / "cover.jpg"
    assert asyncio.run(downloader.download_asset("u_600.jpg", str(target), True))
    assert asked == ["u_org.jpg", "u_600.jpg"]
    assert target.exists()


def test_mp3_editions_are_told_apart(tmp_path):
    path = tmp_path / "x.mp3"
    tags = ID3()
    tags.add(TXXX(encoding=3, desc="BARCODE", text="0111"))
    tags.save(path)
    assert FileIntegrityChecker.is_same_release(str(path), "111")
    assert not FileIntegrityChecker.is_same_release(str(path), "222")


def test_cancelling_exits_with_130(monkeypatch):
    def cancel():
        raise KeyboardInterrupt

    monkeypatch.setattr(main_module, "app", cancel)
    with pytest.raises(SystemExit) as error:
        main_module.main()
    assert error.value.code == 130


def test_shortened_names_stay_distinct():
    formatter = PathFormatter("{tracktitle} - {tracknumber}.{ext}")
    tracks = [{"title": "a" * 300, "track_number": i} for i in (1, 2)]
    paths = {formatter.format_path(t, {"title": "A"}, "flac") for t in tracks}
    assert len(paths) == 2


def test_empty_first_placeholder_stays_below_the_folder():
    for template in ("{composer}/{tracknumber}.{ext}", "{producer}/{tracknumber}"):
        path = PathFormatter(template).format_path({}, {"title": "A"}, "flac")
        assert not path.is_absolute()
        assert len(path.parts) == 2
    slashes = PathFormatter("%{?is_multidisc,x|}/{tracknumber}.{ext}")
    assert not slashes.format_path({}, {"title": "A"}, "flac").is_absolute()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_old_config_becomes_private_when_read(tmp_path):
    path = tmp_path / "config.ini"
    settings = {"token": TOKEN, "app_id": "123456789", "secrets": ["s"]}
    ConfigManager(path).save_new_config(settings)
    path.chmod(0o644)
    ConfigManager(path).load_config()
    assert path.stat().st_mode & 0o777 == 0o600


def test_smart_filter_tells_volumes_and_keys_apart():
    def kept(*titles):
        albums = [{"title": t, "artist": {"name": "K"}} for t in titles]
        return len(smart_discography_filter(albums))

    assert kept("Songs (Vol. 1)", "Songs (Vol. 2)") == 2
    assert kept("Box [CD 1]", "Box [CD 2]") == 2
    assert kept("Greatest Hits Volume One", "Greatest Hits Volume Two") == 2
    assert kept("Violin Concerto in A Major", "Violin Concerto in D Major") == 2
    assert kept("Album", "Album (2011 Remaster)") == 1


# --- Third round: slow API, outages, missing list items, editions


async def _lookups(count: int, handler, workers: int = 2, prepare=None):
    """Looks up many tracks at once against a server with the given handler."""
    app = web.Application()
    app.router.add_get("/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    client = QobuzAPIClient("123456789", ["s"], workers)
    client.BASE_URL = f"http://127.0.0.1:{runner.addresses[0][1]}/"
    client._rate_limiter._rate = client._rate_limiter._max_rate = 1000.0
    client._rate_limiter._min_interval = 0.001
    if prepare:
        prepare(client)
    calls = (client.fetch_track_metadata(str(i)) for i in range(count))
    results = await asyncio.gather(*calls, return_exceptions=True)
    await client.close()
    await runner.cleanup()
    return [r for r in results if isinstance(r, Exception)]


def test_waiting_for_a_free_connection_is_not_a_timeout():
    """
    aiohttp counts the wait for a pooled connection towards "total" and "connect".
    With limits there, long queues failed whenever the API was slow.
    """

    async def timeouts():
        client = QobuzAPIClient("123456789", ["s"], 2)
        await client._initialize_session()
        timeout = client._session.timeout
        await client.close()
        return timeout

    timeout = asyncio.run(timeouts())
    assert timeout.total is None
    assert timeout.connect is None
    assert timeout.sock_connect
    assert timeout.sock_read


def _fast_retries(client):
    client.RETRY_DELAY = 0.01
    client._circuit_breaker.recovery_timeout = 0.05


def test_outage_is_waited_out():
    down = {"left": 60}

    async def flaky(request):
        if down["left"] > 0:
            down["left"] -= 1
            return web.Response(status=503)
        return web.json_response({"id": 1})

    assert asyncio.run(_lookups(40, flaky, prepare=_fast_retries)) == []


def test_long_outage_ends_for_all_calls_together():
    requests = []

    async def dead(request):
        requests.append(1)
        return web.Response(status=503)

    def prepare(client):
        _fast_retries(client)
        client.OUTAGE_PATIENCE = 1.0

    started = time.monotonic()
    failures = asyncio.run(_lookups(200, dead, prepare=prepare))
    assert time.monotonic() - started < 5
    assert len(failures) == 200
    # Only a few test requests while the service is down.
    assert len(requests) < 150
    assert all("503" in str(f) for f in failures)


def test_silent_server_does_not_hold_up_the_queue():
    async def hang(request):
        await asyncio.sleep(0.2)
        request.transport.close()
        return web.Response()

    def prepare(client):
        _fast_retries(client)
        client.OUTAGE_PATIENCE = 1.0

    started = time.monotonic()
    assert len(asyncio.run(_lookups(100, hang, prepare=prepare))) == 100
    assert time.monotonic() - started < 5


def test_one_broken_item_does_not_wait_for_an_outage():
    async def handler(request):
        if request.query["track_id"] == "0":
            return web.Response(status=500)
        await asyncio.sleep(0.02)
        return web.json_response({"id": 1})

    started = time.monotonic()
    failures = asyncio.run(_lookups(150, handler, prepare=_fast_retries))
    assert len(failures) == 1
    assert time.monotonic() - started < 10


def test_page_instead_of_json_is_retried():
    answers = iter([1])

    async def handler(request):
        if next(answers, None):
            return web.Response(text="<html>", content_type="text/html")
        return web.json_response({"id": 1})

    assert asyncio.run(_lookups(1, handler, prepare=_fast_retries)) == []


def test_playlist_with_missing_tracks_is_a_failure(qobuz):
    qobuz.playlist, qobuz.announced = [1, 2], 5
    url = "https://play.qobuz.com/playlist/9"
    assert qobuz.download(urls=[url]).exit_code == 1
    assert len(qobuz.files()) == 2


@pytest.mark.parametrize("kind", ["artist", "label"])
@pytest.mark.parametrize("option", ["--smart", "--no-smart"])
def test_discography_with_missing_albums_is_a_failure(qobuz, kind, option):
    url = f"https://play.qobuz.com/{kind}/1"
    assert qobuz.download(option, urls=[url]).exit_code == 1  # nothing listed
    qobuz.albums, qobuz.albums_count = {"a": {}}, 3
    assert qobuz.download(option, urls=[url]).exit_code == 1
    qobuz.albums_count = 1
    assert qobuz.download(option, urls=[url]).exit_code == 0
    assert len(qobuz.files()) == 2


@pytest.mark.parametrize("kind", ["artist", "label"])
def test_dead_album_does_not_stop_the_rest(qobuz, kind):
    qobuz.albums = {"a": {"title": "One"}, "b": {"title": "Two"}}
    qobuz.dead_albums = {"a"}
    result = qobuz.download(urls=[f"https://play.qobuz.com/{kind}/1"])
    assert result.exit_code == 1
    assert len(qobuz.files()) == 2


def test_failed_search_is_a_failure():
    class Client:
        async def search_tracks(self, **kwargs):
            raise RuntimeError("down")

    manager = download_manager.DownloadManager.__new__(download_manager.DownloadManager)
    manager.api_client, manager.cache = Client(), None
    manager.stats = download_manager.DownloadStats()
    assert asyncio.run(manager._search_for_track_id("x")) is None
    assert manager.stats.has_failures


def test_conditionals_see_a_missing_composer():
    template = "%{?composer,Classical/|Soundtracks/}{composer} {tracknumber}.{ext}"
    formatter = PathFormatter(template)
    path = formatter.format_path({"composer": {"name": "Bach"}}, {}, "flac")
    assert path.parts == ("Classical", "Bach 00.flac")
    path = formatter.format_path({}, {}, "flac")
    assert path.parts == ("Soundtracks", "Unknown Composer 00.flac")


def test_smart_filter_goes_by_the_requested_artist():
    def album(title, artist):
        return {"title": title, "artist": {"id": artist, "name": str(artist)}}

    works = [album("Duets", 7), album("One", 5), album("Two", 5)]
    kept = smart_discography_filter(works, artist_id="5")
    assert [a["title"] for a in kept] == ["One", "Two"]
    assert len(smart_discography_filter(works, artist_id="9")) == 3


def test_editions_with_other_track_titles_are_not_mixed(qobuz):
    assert qobuz.download().exit_code == 0
    qobuz.track_ids, qobuz.upc = [3, 4], "222"
    result = qobuz.download(urls=["https://play.qobuz.com/album/b"])
    assert result.exit_code == 1
    assert qobuz.files() == ["01. T1.flac", "02. T2.flac"]


def test_editions_in_one_run_are_not_mixed(qobuz):
    qobuz.albums = {
        "a": {"upc": "111", "track_ids": [1, 2]},
        "b": {"upc": "222", "track_ids": [3, 4]},
    }
    urls = [f"https://play.qobuz.com/album/{i}" for i in ("a", "b")]
    assert qobuz.download(urls=urls).exit_code == 1
    assert len(qobuz.files()) == 2


def test_shared_folders_may_hold_several_albums(qobuz):
    template = "Mix/{album} {tracknumber}. {tracktitle}.{ext}"
    assert qobuz.download("-o", template).exit_code == 0
    qobuz.track_ids, qobuz.upc = [3, 4], "222"
    result = qobuz.download("-o", template, urls=["https://play.qobuz.com/album/b"])
    assert result.exit_code == 0
    assert len(qobuz.files()) == 4


def test_multidisc_album_is_one_edition(qobuz):
    track = qobuz.track
    qobuz.track = lambda i: {**track(i), "media_number": int(i)}
    qobuz.album = {"media_count": 2}
    assert qobuz.download().exit_code == 0
    qobuz.track_ids, qobuz.upc = [3], "222"  # a third disc, of another edition
    assert qobuz.download(urls=["https://play.qobuz.com/album/b"]).exit_code == 1
    assert len(qobuz.files()) == 2


def test_archived_and_withdrawn_track_is_not_a_failure(qobuz):
    assert qobuz.download("--archive").exit_code == 0
    qobuz.withdrawn, qobuz.track_ids = {"1"}, [1, 2, 3]
    before = qobuz.count("track/get")
    result = qobuz.download("--archive", urls=["https://play.qobuz.com/album/b"])
    assert result.exit_code == 0, result.output
    assert qobuz.count("track/get") == before + 1
    # The shortcut must not end up in the cache.
    qobuz.withdrawn = set()
    result = qobuz.download(urls=["https://play.qobuz.com/album/b"])
    assert result.exit_code == 0
    assert len(qobuz.files()) == 3


def test_excluded_releases_are_not_looked_up(qobuz):
    qobuz.album, qobuz.withdrawn = {"release_type": "single"}, {"1"}
    qobuz.albums = {"a": {}}
    url = "https://play.qobuz.com/artist/1"
    assert qobuz.download("--albums-only", urls=[url]).exit_code == 0
    assert qobuz.count("track/get") == 0


def test_albums_only_does_not_apply_to_a_linked_album(qobuz):
    qobuz.album = {"release_type": "live"}
    assert qobuz.download("--albums-only").exit_code == 0
    assert len(qobuz.files()) == 2


def test_temporary_names_differ_between_processes(qobuz, monkeypatch):
    names = []
    original = Downloader.download_file

    async def spy(self, url, destination_path, *args, **kwargs):
        names.append(Path(destination_path).name)
        await original(self, url, destination_path, *args, **kwargs)

    monkeypatch.setattr(Downloader, "download_file", spy)
    assert qobuz.download().exit_code == 0
    assert names
    assert all(str(os.getpid()) in name for name in names)


# --- Fourth round: outages, shared folders, lyrics, messages


def test_failed_audio_gets_a_fresh_link(qobuz):
    qobuz.track_ids, qobuz.audio_failures = [1], 1
    assert qobuz.download().exit_code == 0
    links = [r.query["sig"] for r in qobuz.requests if r.path == "/audio"]
    assert len(links) == len(set(links)) == 2


def test_links_are_not_logged(qobuz, caplog):
    qobuz.track_ids, qobuz.audio_failures = [1], 99
    result = qobuz.download()
    assert result.exit_code == 1
    assert "HTTP 403" in caplog.text
    assert "sig=" not in caplog.text + result.output


def test_playlist_may_mix_editions(qobuz):
    qobuz.playlist = [1, 2]
    qobuz.playlist_albums = {1: {"upc": "111"}, 2: {"upc": "222"}}
    result = qobuz.download(urls=["https://play.qobuz.com/playlist/9"])
    assert result.exit_code == 0, result.output
    assert len(qobuz.files()) == 2


def test_self_titled_album_may_share_the_artist_folder(qobuz):
    qobuz.albums = {
        "a": {"title": "Other", "upc": "111", "track_ids": [1]},
        "b": {"title": "Artist", "upc": "222", "track_ids": [2]},
        "c": {"title": "Artist", "upc": "333", "track_ids": [3]},
    }
    template = "{album}/{tracknumber}. {tracktitle}.{ext}"
    result = qobuz.download("-o", template, urls=["https://play.qobuz.com/artist/1"])
    assert result.exit_code == 0, result.output
    assert len(qobuz.files()) == 3


def test_album_id_keeps_equal_editions_apart(qobuz):
    qobuz.albums = {"a": {"upc": "111"}, "b": {"upc": "222"}}
    template = "{album} [{album_id}]/{tracknumber}. {tracktitle}.{ext}"
    result = qobuz.download("-o", template, urls=["https://play.qobuz.com/artist/1"])
    assert result.exit_code == 0, result.output
    assert len(qobuz.files()) == 4


def test_artist_folder_is_not_nested_for_special_names(qobuz, tmp_path):
    artist = {"name": "AC/DC"}
    qobuz.albums = {"a": {"artist": artist}}
    qobuz.artist_name = "AC/DC"
    url = "https://play.qobuz.com/artist/1"
    assert qobuz.download(urls=[url]).exit_code == 0
    folders = {p.parent.relative_to(tmp_path) for p in tmp_path.rglob("*.flac")}
    assert folders == {Path("AC_DC/Album (2000)")}


def test_label_folder_is_named_after_the_label(qobuz, tmp_path):
    qobuz.albums = {"a": {}}
    qobuz.artist_name = "Label"
    assert qobuz.download(urls=["https://play.qobuz.com/label/1"]).exit_code == 0
    assert (tmp_path / "Label").is_dir()


def test_albums_in_one_folder_get_their_own_cover(qobuz, tmp_path, monkeypatch):
    async def save(self, url, destination_path, *args, **kwargs):
        Path(destination_path).write_bytes(url.encode())
        return True

    monkeypatch.setattr(Downloader, "download_asset", save)
    qobuz.albums = {
        i: {"title": i, "track_ids": [n], "image": {"large": f"http://x/{i}.jpg"}}
        for n, i in enumerate("ab", 1)
    }
    urls = [f"https://play.qobuz.com/album/{i}" for i in "ab"]
    template = "{tracknumber}. {tracktitle}.{ext}"
    result = qobuz.download("--embed-art", "-o", template, urls=urls, cover=True)
    assert result.exit_code == 0, result.output
    pictures = [FLAC(p).pictures[0].data for p in sorted(tmp_path.glob("*.flac"))]
    assert pictures == [b"http://x/a.jpg", b"http://x/b.jpg"]


def test_files_of_a_killed_run_are_removed(qobuz, tmp_path):
    folder = tmp_path / "Artist" / "Album (2000)"
    folder.mkdir(parents=True)
    old, active = folder / ".1.99.tmp", folder / ".1.98.tmp"
    for path in (old, active):
        path.touch()
    os.utime(old, (0, 0))
    assert qobuz.download().exit_code == 0
    assert not old.exists()
    assert active.exists()


def test_album_without_booklet_warns(qobuz, caplog):
    assert qobuz.download("--booklet-only").exit_code == 0
    assert "has no booklet" in caplog.text


def test_artist_without_albums_is_no_failure(qobuz):
    qobuz.albums_count = 0
    assert qobuz.download(urls=["https://play.qobuz.com/artist/1"]).exit_code == 0


def test_markup_in_names_does_not_break_the_display(qobuz):
    qobuz.album = {"title": "Odd [/b] name", "artist": {"name": "[/x]"}}
    assert qobuz.download().exit_code == 0


def test_lyrics_lookups_stop_when_the_service_is_down(monkeypatch, caplog):
    asked = []

    class Session:
        def get(self, *args, **kwargs):
            asked.append(1)
            raise aiohttp.ClientConnectionError("down")

    async def pool():
        return Session()

    monkeypatch.setattr("qobuz_cli.media.lyrics.get_connection_pool", pool)
    provider = LyricsProvider()

    async def scenario():
        for _ in range(10):
            with pytest.raises(LyricsUnavailableError):
                await provider._fetch("A", "T", "", None)

    asyncio.run(scenario())
    assert len(asked) == LyricsProvider.MAX_FAILURES * 2  # with one retry each
    assert caplog.text.count("LRCLIB is not answering") == 1


def test_missing_lyrics_service_is_reported(qobuz, monkeypatch):
    async def down(self, *args):
        raise LyricsUnavailableError("down")

    monkeypatch.setattr(LyricsProvider, "process", down)
    result = qobuz.download("--lyrics")
    assert result.exit_code == 0
    assert "Lyrics not fetched" in result.output


def test_with_in_a_title_names_an_artist_only_if_credited():
    def featured(title):
        parser = PerformersParser("A, MainArtist - Elton John, Piano", title)
        return parser.get_performers_by_role("Featured")

    assert featured("Love Me (With All Your Heart)") == []
    assert featured("Song (with Elton John)") == ["Elton John"]
    assert featured("Song (feat. Someone)") == ["Someone"]


def test_init_keeps_other_settings(tmp_path, monkeypatch):
    path = tmp_path / "config.ini"
    settings = {"token": "old", "app_id": "1", "secrets": ["s"]}
    settings |= {"quality": 27, "download_archive": True, "output_template": "{x}"}
    ConfigManager(path).save_new_config(settings)
    monkeypatch.setattr(cli_app, "CONFIG_FILE", path)
    arguments = ["init", "new", "-f", "--app-id", "123456789", "--app-secret", "t"]
    assert CliRunner().invoke(cli_app.app, arguments).exit_code == 0
    saved = ConfigManager(path).read_settings()
    assert saved["token"] == "new"
    assert saved["secrets"] == ["t"]
    assert saved["quality"] == 4
    assert saved["download_archive"]
    assert saved["output_template"] == "{x}"


@pytest.mark.parametrize(("status", "is_valid"), [(400, False), (404, True)])
def test_secret_check_goes_by_the_answer(status, is_valid):
    assert asyncio.run(_check_secret(status)) == is_valid


def test_secret_check_during_an_outage_blames_nobody():
    with pytest.raises(aiohttp.ClientResponseError):
        asyncio.run(_check_secret(503))


async def _check_secret(status):
    async def handler(request):
        return web.Response(status=status)

    app = web.Application()
    app.router.add_get("/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    client = QobuzAPIClient("123456789", ["s"], 2)
    client.BASE_URL = f"http://127.0.0.1:{runner.addresses[0][1]}/"
    client.OUTAGE_PATIENCE = 0
    try:
        return await client.authenticator._test_secret("s")
    finally:
        await client.close()
        await runner.cleanup()


def test_unexpected_errors_are_readable(monkeypatch, capsys):
    def fail():
        raise OSError("disk on fire")

    monkeypatch.setattr(main_module, "app", fail)
    with pytest.raises(SystemExit):
        main_module.main()
    assert "disk on fire" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_terminating_cleans_up(tmp_path):
    """Runs the real program, stops it during a download and checks the folder."""
    script = tmp_path / "run.py"
    script.write_text(STOP_SCRIPT)
    folder = tmp_path / "out"
    folder.mkdir()
    process = subprocess.Popen(
        [sys.executable, str(script), str(tmp_path / "config")],
        cwd=folder,
        stdout=subprocess.DEVNULL,
    )
    try:
        for _ in range(200):
            if list(folder.rglob("*.tmp")):
                break
            time.sleep(0.1)
        assert list(folder.rglob("*.tmp"))
        process.send_signal(signal.SIGTERM)
        assert process.wait(10) == 130
    finally:
        process.kill()
    assert not [p for p in folder.rglob("*") if p.is_file()]


# --- Fifth round: names with commas, links in messages, half outages


@pytest.mark.parametrize(
    ("performers", "name"),
    [
        ("Earth, Wind & Fire, MainArtist, AssociatedPerformer", "Earth, Wind & Fire"),
        (
            "X, Composer - Tyler, The Creator, Producer, MainArtist",
            "Tyler, The Creator",
        ),
        (
            "Choir of King's College, Cambridge, MainArtist, Choir",
            "Choir of King's College, Cambridge",
        ),
        ("Otto Klemperer, Conductor, MainArtist", "Otto Klemperer"),
    ],
)
def test_artist_names_with_a_comma_stay_whole(performers, name):
    track = {"title": "T", "performers": performers, "performer": {"name": name}}
    assert Tagger(False)._get_common_tags(track, {})["artist"] == [name]
    path = PathFormatter("{artist}/{tracknumber}.{ext}").format_path(track, {}, "flac")
    assert path.parts[0] == name


def test_featured_name_with_a_comma_stays_whole():
    name = "Emerson, Lake & Palmer"
    title = f"Song (feat. {name})"
    parser = PerformersParser("A, MainArtist", title, [name])
    assert parser.get_performers_by_role("Featured") == [name]
    parser = PerformersParser("A, MainArtist", "Song (feat. B, C & D)", [name])
    assert parser.get_performers_by_role("Featured") == ["B", "C", "D"]


def test_error_text_has_no_link_parameters():
    error = aiohttp.ConnectionTimeoutError(
        "Connection timeout to host https://cdn.example/file?uid=7&hmac=SIGNATURE"
    )
    assert describe_error(error) == (
        "Connection timeout to host https://cdn.example/file"
    )
    assert describe_error(TimeoutError()) == "TimeoutError"


def test_verbose_output_has_no_signed_links(qobuz, caplog):
    qobuz.track_ids, qobuz.audio_failures = [1], 99
    CliRunner().invoke(
        cli_app.app,
        ["-vv", "download", "--no-cover", "https://play.qobuz.com/album/a"],
    )
    assert "HTTP 403" in caplog.text
    assert "sig=" not in caplog.text


def _serve(handler, scenario):
    """Runs scenario(url) against a server with the given handler."""

    async def run():
        app = web.Application()
        app.router.add_get("/{path:.*}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        try:
            return await scenario(f"http://127.0.0.1:{runner.addresses[0][1]}/")
        finally:
            await close_connection_pool()
            await runner.cleanup()

    return asyncio.run(run())


def test_silent_download_server_is_given_up_for_all_tracks(tmp_path):
    requests, is_down = [], [True]

    async def handler(request):
        requests.append(1)
        return web.Response(status=503) if is_down else web.Response(body=b"x")

    async def scenario(url):
        downloader = Downloader(max_attempts=2, base_delay=0)
        downloader.HOST_PATIENCE = 0.05
        path = str(tmp_path / "x")
        with pytest.raises(aiohttp.ClientError):
            await downloader.download_file(url, path, 0)
        await asyncio.sleep(0.1)
        asked = len(requests)
        for _ in range(20):
            with pytest.raises(aiohttp.ClientConnectionError):
                await downloader.download_file(url, path, 0)
        assert len(requests) == asked
        # It is tested again now and then, and used normally once it answers.
        is_down.clear()
        downloader.HOST_TEST_INTERVAL = 0
        await downloader.download_file(url, path, 0)
        downloader.HOST_TEST_INTERVAL = 60
        await downloader.download_file(url, path, 0)

    _serve(handler, scenario)


def test_one_dead_endpoint_does_not_hold_up_every_track():
    requests = []

    async def handler(request):
        if request.path.endswith("getFileUrl"):
            requests.append(1)
            return web.Response(status=503)
        return web.json_response({"id": 1})

    async def scenario(url):
        client = QobuzAPIClient("123456789", ["s"], 2)
        client.BASE_URL, client.app_secret = url, "s"
        _fast_retries(client)
        client._rate_limiter._min_interval = 0.001
        for _ in range(40):
            with pytest.raises(aiohttp.ClientResponseError):
                await client.fetch_track_url("1", 6)
        assert len(await client.fetch_track_metadata("1")) == 1
        await client.close()

    _serve(handler, scenario)
    assert len(requests) < 70


def _scripted(answers, prepare=None):
    """Sends one lookup to a server that gives these answers, then succeeds."""
    answers = iter(answers)

    async def handler(request):
        return next(answers, None) or web.json_response({"id": 1})

    async def scenario(url):
        client = QobuzAPIClient("123456789", ["s"], 2)
        client.BASE_URL = url
        _fast_retries(client)
        if prepare:
            prepare(client)
        try:
            return await client.fetch_track_metadata("1")
        finally:
            await client.close()

    return _serve(handler, scenario)


def test_broken_json_is_retried():
    broken = web.Response(text="{", content_type="application/json")
    assert _scripted([broken]) == {"id": 1}


def test_item_gets_a_last_try_after_the_service_check():
    failures = [web.Response(status=503) for _ in range(5)]
    assert _scripted([*failures, web.json_response({})]) == {"id": 1}


@pytest.mark.parametrize("status", [200, 404])
def test_any_answer_ends_an_outage(status):
    async def handler(request):
        track_id = request.query["track_id"]
        if track_id == "answer":
            return web.json_response({"id": 1}, status=status)
        if track_id not in seen:
            seen.add(track_id)
            return web.Response(status=503)
        return web.json_response({"id": 1})

    seen: set[str] = set()

    async def scenario(url):
        client = QobuzAPIClient("123456789", ["s"], 2)
        client.BASE_URL, client.OUTAGE_PATIENCE = url, 0.5
        _fast_retries(client)
        client._outage_start = time.monotonic() - 100  # an earlier hiccup
        try:
            await client.fetch_track_metadata("answer")
        except aiohttp.ClientResponseError as e:
            assert e.status == status
        try:
            return await client.fetch_track_metadata("hiccup")
        finally:
            await client.close()

    assert _serve(handler, scenario) == {"id": 1}


def test_redirects_are_not_followed():
    """The token header would go along to the other host."""
    moved = web.Response(status=302, headers={"Location": "/elsewhere"})
    with pytest.raises(QobuzCliError, match="redirect"):
        _scripted([moved])


@pytest.mark.parametrize("change", [{"format_id": 5}, {"sample": True}])
def test_fresh_link_must_be_for_the_same_file(qobuz, monkeypatch, change):
    original = QobuzAPIClient.fetch_track_url
    links = []

    async def fetch(self, track_id, format_id):
        links.append(1)
        data = await original(self, track_id, format_id)
        return {**data, **change} if len(links) > 1 else data

    monkeypatch.setattr(QobuzAPIClient, "fetch_track_url", fetch)
    qobuz.track_ids, qobuz.audio_failures = [1], 1
    assert qobuz.download().exit_code == 1
    assert qobuz.count("/audio") == 1


def test_fresh_links_are_limited(qobuz):
    qobuz.track_ids, qobuz.audio_failures = [1], 99
    assert qobuz.download().exit_code == 1
    assert qobuz.count("/audio") == 3


def test_announced_albums_may_come_from_the_list_itself(qobuz, monkeypatch):
    original = QobuzAPIClient.api_call

    async def call(self, endpoint, **kwargs):
        answer = await original(self, endpoint, **kwargs)
        if endpoint == "artist/get":
            answer["albums"]["total"] = 3
        return answer

    monkeypatch.setattr(QobuzAPIClient, "api_call", call)
    qobuz.albums = {"a": {}}
    assert qobuz.download(urls=["https://play.qobuz.com/artist/1"]).exit_code == 1


@pytest.mark.parametrize("status", [400, 404])
def test_unknown_songs_do_not_switch_lyrics_off(monkeypatch, status):
    async def handler(request):
        if request.query["track_name"] == "down":
            return web.Response(status=503)
        return web.Response(status=status)

    async def scenario(url):
        monkeypatch.setattr("qobuz_cli.media.lyrics.LRCLIB_GET_URL", url)
        provider = LyricsProvider()
        for _ in range(4):
            with pytest.raises(LyricsUnavailableError):
                await provider._fetch("A", "down", "", None)
            assert await provider._fetch("A", "T", "", None) == (None, None)

    _serve(handler, scenario)


def test_lyrics_lookups_slow_down_when_asked_to(monkeypatch):
    refusals = iter([1] * 4)

    async def handler(request):
        if next(refusals, None):
            return web.Response(status=429, headers={"Retry-After": "0"})
        return web.json_response({"plainLyrics": "La"})

    async def scenario(url):
        monkeypatch.setattr("qobuz_cli.media.lyrics.LRCLIB_GET_URL", url)
        return await LyricsProvider()._fetch("A", "T", "", None)

    assert _serve(handler, scenario) == (None, "La")


@pytest.mark.parametrize("text", [f"token = {TOKEN}", f"[DEFAULT]\n{TOKEN}"])
def test_broken_config_does_not_show_the_token(tmp_path, text):
    path = tmp_path / "config.ini"
    path.write_text(text)
    with pytest.raises(ConfigurationError) as error:
        ConfigManager(path).load_config()
    assert TOKEN not in str(error.value)
    assert "line" in str(error.value)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("www.qobuz.com/us-en/label/ecm/download-streaming-albums/42", ("label", "42")),
        ("www.qobuz.com/gb-en/album/some-name/abc1?x=1", ("album", "abc1")),
        ("www.qobuz.com/us-en/interpreter/some-name/7/", ("artist", "7")),
        ("open.qobuz.com/track/5#a", ("track", "5")),
        ("play.qobuz.com/album/0002894757323", ("album", "0002894757323")),
    ],
)
def test_link_ids(url, expected):
    assert parse_qobuz_url(f"https://{url}") == expected


STOP_SCRIPT = """
import asyncio, sys
from pathlib import Path
from aiohttp import web
from qobuz_cli import __main__ as program
from qobuz_cli.api.client import QobuzAPIClient
from qobuz_cli.cli import app
from qobuz_cli.storage.config_manager import ConfigManager

config = Path(sys.argv[1])
ConfigManager(config / "config.ini").save_new_config(
    {"token": "t", "app_id": "123456789", "secrets": ["s"]}
)
app.CONFIG_DIR, app.CONFIG_FILE = config, config / "config.ini"
initialize = QobuzAPIClient._initialize_session


async def handle(request):
    if request.path.endswith("audio"):
        response = web.StreamResponse(headers={"Content-Length": "100000"})
        await response.prepare(request)
        await response.write(b"x" * 500)
        await asyncio.sleep(60)
    if request.path.endswith("getFileUrl"):
        return web.json_response({"url": str(request.url.with_path("/audio"))})
    track = {"id": 1, "title": "T"}
    return web.json_response(
        {
            "credential": {"parameters": {"x": 1}},
            "title": "A",
            "streamable": True,
            "tracks_count": 1,
            "tracks": {"items": [track]},
        }
    )


async def start(client):
    if client.BASE_URL.startswith("https"):
        server = web.Application()
        server.router.add_get("/{path:.*}", handle)
        runner = web.AppRunner(server)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        client.BASE_URL = f"http://127.0.0.1:{runner.addresses[0][1]}/"
    await initialize(client)


QobuzAPIClient._initialize_session = start
sys.argv = ["qcli", "download", "--no-cover", "https://play.qobuz.com/album/a"]
program.main()
"""


# --- Checking files, pausing, searching


@pytest.fixture(scope="session")
def audio(tmp_path_factory):
    """Real audio: five minutes (as the fake lists it), and the same, damaged."""
    if not FileIntegrityChecker.can_verify():
        pytest.skip("ffmpeg is not installed")
    folder = tmp_path_factory.mktemp("audio")
    noise = "anoisesrc=d=300:r=8000:a=0.1:seed=1"
    for name in ("sound.flac", "sound.mp3"):
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", noise, folder / name],
            check=True,
        )
    sound = (folder / "sound.flac").read_bytes()
    middle = len(sound) // 2
    # One changed bit, in a file without a checksum of the whole audio like Qobuz's.
    damaged = bytearray(sound)
    damaged[26:42] = bytes(16)
    damaged[middle] ^= 1
    return {
        "sound": sound,
        "damaged": bytes(damaged),
        "html": b"<html>Try again later</html>",
        "cut": sound[:middle],
        "mp3": (folder / "sound.mp3").read_bytes(),
    }


@pytest.mark.parametrize("kind", ["damaged", "cut", "html"])
def test_verify_fetches_a_damaged_file_again(qobuz, audio, kind):
    qobuz.track_ids, qobuz.audio = [1], [audio[kind], audio["sound"]]
    result = qobuz.download("--verify")
    assert result.exit_code == 0
    assert qobuz.audio_links == 3  # signing in asks for one, too
    assert "Verified: 1" in " ".join(result.output.split())
    assert next(Path.cwd().rglob("*.flac")).stat().st_size > len(audio["cut"]) * 1.5


def test_verify_does_not_keep_a_file_that_stays_damaged(qobuz, audio):
    qobuz.track_ids, qobuz.audio = [1], [audio["damaged"]]
    result = qobuz.download("--verify", "--archive")
    assert result.exit_code == 1
    assert qobuz.files() == []
    assert not list(Path.cwd().rglob("*.tmp"))
    qobuz.audio = [audio["sound"]]
    assert qobuz.download("--verify", "--archive").exit_code == 0  # not archived


def test_verify_reports_a_damaged_file_that_exists_but_keeps_it(qobuz, audio, caplog):
    qobuz.track_ids, qobuz.audio = [1], [audio["damaged"]]
    assert qobuz.download().exit_code == 0
    assert qobuz.files() == ["01. T1.flac"]
    result = qobuz.download("--verify")
    assert result.exit_code == 1
    assert "Damaged" in caplog.text
    assert qobuz.files() == ["01. T1.flac"]


def test_verify_mentions_other_lengths(qobuz, audio, monkeypatch):
    qobuz.track_ids, qobuz.audio = [1], [audio["sound"]]
    track = qobuz.track
    monkeypatch.setattr(qobuz, "track", lambda i: {**track(i), "duration": 296})
    result = qobuz.download("--verify")
    assert result.exit_code == 0
    assert "Length differs: 1" in " ".join(result.output.split())


def test_verify_checks_mp3(tmp_path, monkeypatch, audio):
    monkeypatch.chdir(tmp_path)
    path = Path("Bach: a.mp3")  # ffmpeg could take "Bach:" for a protocol
    sound = audio["mp3"]
    middle = len(sound) // 2
    for content, is_sound in (
        (sound, True),
        (sound[:middle] + bytes(20000) + sound[middle + 20000 :], False),
        (sound[: sound.index(sound[417:419], middle)], False),  # whole frames
        (b"no audio at all" * 1000, False),
    ):
        path.write_bytes(content)
        damage = asyncio.run(FileIntegrityChecker.find_damage(str(path), True))
        assert (damage is None) == is_sound


def test_verify_without_ffmpeg_stops_at_once(qobuz, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: None)
    result = qobuz.download("--verify")
    assert result.exit_code == 1
    assert "needs ffmpeg" in result.output
    assert qobuz.audio_links == 0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", (0, 0)),
        ("0", (0, 0)),
        ("90s", (90, 90)),
        ("1.5h", (5400, 5400)),
        ("5-15m", (300, 900)),
        ("90s - 5m", (90, 300)),
    ],
)
def test_pause_is_parsed(text, expected):
    assert parse_pause(text) == expected


@pytest.mark.parametrize(
    "text", ["10", "5-15", "15-5m", "m", "-5m", "5m-15", "soon", "25h"]
)
def test_unclear_pause_is_refused(qobuz, text):
    with pytest.raises(ValueError, match="Invalid pause"):
        parse_pause(text)
    assert qobuz.download(f"--pause={text}").exit_code == 1
    assert qobuz.audio_links == 0


@pytest.fixture
def pauses(qobuz, monkeypatch):
    """Records the pauses instead of waiting; per pause the links asked for so far."""
    taken = []
    sleep = asyncio.sleep

    async def fake_sleep(seconds, *args):
        if 300 <= seconds <= 900:
            taken.append((seconds, qobuz.audio_links))
            seconds = 0
        await sleep(seconds, *args)

    monkeypatch.setattr(download_manager.asyncio, "sleep", fake_sleep)
    return taken


ALBUM_LINKS = tuple(f"https://play.qobuz.com/album/{i}" for i in "abc")


def test_pause_between_albums_only(qobuz, pauses):
    qobuz.albums = {i: {"title": i, "upc": i} for i in "abc"}
    result = qobuz.download("--pause", "5-15m", urls=ALBUM_LINKS)
    assert result.exit_code == 0
    assert [links for _, links in pauses] == [3, 5]  # one album at a time, plus sign-in
    assert all(300 <= seconds <= 900 for seconds, _ in pauses)
    assert pauses[0][0] != pauses[1][0]


def test_continued_list_does_not_pause_for_finished_albums(qobuz, pauses):
    qobuz.albums = {
        i: {"title": i, "upc": i, "track_ids": [n, n + 1]}
        for i, n in (("a", 1), ("b", 3), ("c", 5))
    }
    qobuz.download("--archive", urls=ALBUM_LINKS[:2])
    qobuz.download("--archive", "--pause", "5m", urls=ALBUM_LINKS)
    assert pauses == []
    assert len(qobuz.files()) == 6


def test_one_pause_before_finished_albums(qobuz, pauses):
    qobuz.albums = {
        i: {"title": i, "upc": i, "track_ids": [n]}
        for i, n in (("a", 1), ("b", 2), ("c", 3))
    }
    qobuz.download("--archive", urls=ALBUM_LINKS[1:])
    qobuz.download("--archive", "--pause", "5m", urls=ALBUM_LINKS)
    assert len(pauses) == 1


def test_speed_leaves_out_the_pauses(capsys):
    stats = download_manager.DownloadStats(
        tracks_downloaded=1, total_size_downloaded=1024 * 100, paused_seconds=90
    )
    print_summary_panel(stats, 100)
    assert "10.0 KB/s" in capsys.readouterr().out


def test_pause_applies_to_discographies(qobuz, pauses):
    qobuz.albums = {i: {"title": i, "upc": i} for i in "abc"}
    qobuz.download("--pause", "5m", urls=["https://play.qobuz.com/artist/1"])
    assert len(pauses) == 2


def test_dry_run_does_not_pause(qobuz, pauses):
    qobuz.download("--pause", "5m", "--dry-run", urls=ALBUM_LINKS)
    assert pauses == []


def test_settings_for_checking_and_pausing_can_be_saved(qobuz):
    manager = ConfigManager(cli_app.CONFIG_FILE)
    settings = {**manager.read_settings(), "verify": True, "pause": "5-15m"}
    manager.save_new_config(settings)
    config = ConfigManager(cli_app.CONFIG_FILE).load_config()
    assert config.verify is True
    assert config.pause == "5-15m"


def test_search_lists_albums(qobuz):
    label = {"name": "Label [x]"}
    quality = {"maximum_bit_depth": 24, "maximum_sampling_rate": 44.1}
    qobuz.albums = {"a": {"label": label, **quality}, "b": {}, "c": {}}
    result = CliRunner().invoke(cli_app.app, ["search", "two", "words", "-n", "2"])
    assert result.exit_code == 0
    assert "Title a" in result.output
    assert "Label [x] · 24/44.1" in result.output
    assert "https://play.qobuz.com/album/a\n" in result.output
    assert "2 of 3" in result.output
    assert qobuz.requests[-1].query["query"] == "two words"
    assert "Authenticating" not in result.output


def test_search_without_result_fails(qobuz):
    assert CliRunner().invoke(cli_app.app, ["search", "x"]).exit_code == 1


def test_info_describes_albums(qobuz):
    qobuz.album = {
        "version": "Remaster",
        "label": {"name": "Label"},
        "media_count": 2,
        "maximum_bit_depth": 24,
        "maximum_sampling_rate": 192,
        "goodies": [{"file_format_id": 21, "url": "http://x/b.pdf"}],
    }
    qobuz.dead_albums = {"gone"}
    link = "https://play.qobuz.com/album/"
    result = CliRunner().invoke(cli_app.app, ["info", link + "gone", link + "a"])
    text = " ".join(result.output.split())
    assert result.exit_code == 1  # because of the first one
    assert "no album gone" in text
    assert "Album (Remaster)" in text
    assert "Tracks: 2 on 2 discs" in text
    assert "Best quality: 24/192" in text
    assert "Booklet: yes" in text


def test_info_refuses_other_links(qobuz):
    result = CliRunner().invoke(cli_app.app, ["info", "https://play.qobuz.com/track/1"])
    assert result.exit_code == 1
    assert "Not a link to an album" in result.output


def test_verify_compares_the_checksum_of_the_file(tmp_path, audio):
    path = tmp_path / "a.flac"
    sound = bytearray(audio["sound"])
    sound[26] ^= 1  # the stored MD5
    path.write_bytes(sound)
    damage = asyncio.run(FileIntegrityChecker.find_damage(str(path), False))
    assert damage == "its checksum is wrong"


def test_verify_notices_missing_frames(tmp_path, audio):
    path = tmp_path / "a.flac"
    sound = bytearray(audio["sound"])
    sound[26:42] = bytes(16)  # like Qobuz's files, without a stored MD5
    first = sound.index(b"\xff\xf8")
    start = bytes(sound[first : first + 4])
    frames = [first]
    while (position := sound.find(start, frames[-1] + 4)) > 0:
        frames.append(position)
    for content, is_sound in (
        (sound, True),
        (sound + b"TAG" + bytes(125), True),  # not audio
        (sound[: frames[3]] + sound[frames[4] :], False),
        (sound[: frames[-1]], False),
    ):
        path.write_bytes(content)
        damage = asyncio.run(FileIntegrityChecker.find_damage(str(path), False))
        assert (damage is None) == is_sound


@pytest.mark.skipif(os.name == "nt", reason="uses a shell script")
def test_stopped_ffmpeg_is_not_taken_for_damage(qobuz, monkeypatch, caplog):
    qobuz.track_ids = [1]
    qobuz.download()
    tool = Path("bin/ffmpeg")
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\nkill -9 $$\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tool.parent.resolve()}:{os.environ['PATH']}")
    result = qobuz.download("--verify")
    assert result.exit_code == 1
    assert "Not checked" in caplog.text
    assert "Delete" not in caplog.text


def test_verify_ignores_an_odd_cover(tmp_path, audio):
    path = tmp_path / "a.flac"
    path.write_bytes(audio["sound"])
    file, cover = FLAC(path), Picture()
    cover.type, cover.mime, cover.data = 3, "image/jpeg", b"\xff\xd8\xff" + b"x" * 999
    file.add_picture(cover)
    file.add_picture(Picture())  # empty
    file.save()
    assert asyncio.run(FileIntegrityChecker.find_damage(str(path), False)) is None


@pytest.mark.skipif(os.name == "nt", reason="uses a shell script")
def test_stopping_while_verifying_ends_ffmpeg(tmp_path, monkeypatch):
    tool, pid_file = tmp_path / "ffmpeg", tmp_path / "pid"
    tool.write_text(f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 60\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    path = tmp_path / "a.flac"
    path.write_bytes(flac_bytes(5))

    async def scenario():
        task = asyncio.create_task(FileIntegrityChecker.find_damage(str(path), False))
        while not (pid_file.exists() and pid_file.read_text().strip()):
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_no_pause_after_what_was_not_fetched(qobuz, pauses, audio):
    qobuz.albums = {i: {"title": i, "upc": i} for i in "abc"}
    qobuz.audio = [audio["damaged"]]
    qobuz.download(urls=ALBUM_LINKS[:2])
    qobuz.dead_albums = {"gone"}
    bad = ("https://play.qobuz.com/albun/a", "https://play.qobuz.com/album/gone")
    result = qobuz.download("--verify", "--pause", "5m", urls=(*bad, *ALBUM_LINKS))
    assert result.exit_code == 1
    assert pauses == []


def test_pause_applies_to_booklets(qobuz, pauses, monkeypatch):
    async def fetch(*args, **kwargs):
        return True

    monkeypatch.setattr(Downloader, "download_asset", fetch)
    booklet = [{"file_format_id": 21, "url": "http://x/b.pdf"}]
    qobuz.albums = {i: {"title": i, "upc": i, "goodies": booklet} for i in "abc"}
    qobuz.download("--booklet-only", "--pause", "5m", urls=ALBUM_LINKS)
    assert len(pauses) == 2


def test_failing_lastfm_link_does_not_end_the_list(qobuz, monkeypatch):
    async def fail(self, url):
        raise FileExistsError("List")

    monkeypatch.setattr(
        download_manager.DownloadManager, "_process_lastfm_playlist", fail
    )
    links = ("https://www.last.fm/user/x/playlists/1", ALBUM_LINKS[0])
    result = qobuz.download("--pause", "5m", urls=links)
    assert result.exit_code == 1
    assert len(qobuz.files()) == 2


def test_invalid_switch_in_the_config_is_explained(qobuz):
    text = cli_app.CONFIG_FILE.read_text(encoding="utf-8")
    cli_app.CONFIG_FILE.write_text(text.replace("verify = false", "verify = maybe"))
    for command in (["search", "x"], ["validate"], ["--show-config"]):
        result = CliRunner().invoke(cli_app.app, command)
        assert result.exit_code == 1
        assert "maybe" in result.output


def test_init_does_not_drop_settings_it_cannot_read(qobuz):
    text = cli_app.CONFIG_FILE.read_text(encoding="utf-8")
    text = text.replace("verify = false", "verify = maybe")
    cli_app.CONFIG_FILE.write_text(text, encoding="utf-8")
    args = ["init", "NEW", "--force", "--app-id", "123456789", "--app-secret", "s"]
    result = CliRunner().invoke(cli_app.app, args)
    assert result.exit_code == 1
    assert cli_app.CONFIG_FILE.read_text(encoding="utf-8") == text


def test_titles_cannot_control_the_terminal(qobuz):
    qobuz.albums = {"a": {"title": "A\x1b[31m\x07 :smile:\nB"}}
    result = CliRunner().invoke(cli_app.app, ["search", "x"])
    assert "A[31m :smile: B" in result.output
