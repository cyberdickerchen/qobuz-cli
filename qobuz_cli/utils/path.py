"""
Utilities for handling file paths, templates, and URL parsing.
"""

import hashlib
import re
from pathlib import Path
from typing import Any

from pathvalidate import sanitize_filename, sanitize_filepath

from qobuz_cli.utils.formatting import get_album_title, get_track_title

MAX_COMPONENT_BYTES = 255


def parse_qobuz_url(url: str) -> tuple[str, str] | None:
    """
    Parses a Qobuz URL to extract the content type and ID.
    Handles multiple URL formats.
    """
    pattern = re.compile(
        r"qobuz\.com/(?:[^/]+/)?(?P<type>album|artist|track|playlist|label|interpreter)/(?:[^/?#\s]+/)*(?P<id>[\w-]+)/?(?:[?#\s]|$)"
    )
    match = pattern.search(url)
    if match:
        url_type = match.group("type")
        if url_type == "interpreter":
            url_type = "artist"
        return url_type, match.group("id")
    return None


def create_dir(directory_path: Path) -> None:
    """Creates a directory if it does not already exist."""
    directory_path.mkdir(parents=True, exist_ok=True)


def limit_component(name: str) -> str:
    """
    Makes one path component safe to create: never "." or "..", and at most 255
    bytes, the limit of common filesystems (non-ASCII letters take several).
    """
    if name in {"", ".", ".."}:
        return "_"
    if len(name.encode("utf-8")) <= MAX_COMPONENT_BYTES:
        return name
    match = re.search(r"\.(?:flac|mp3|m3u)$", name)
    extension = match.group() if match else ""
    # The hash keeps names apart that differ only in the part cut off.
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    suffix = f"~{digest}{extension}"
    stem = name.removesuffix(extension).encode("utf-8")
    limit = MAX_COMPONENT_BYTES - len(suffix)
    return stem[:limit].decode("utf-8", errors="ignore").rstrip(" .") + suffix


def safe_dir_name(name: str) -> str:
    """Turns an artist, label or playlist name into a single directory name."""
    return limit_component(re.sub(r'[<>:"/\\|?*]', "_", name).strip())


class PathFormatter:
    """
    Formats an output path template string using track and album metadata.
    """

    def __init__(self, template: str) -> None:
        self.template = template

    def format_path(
        self,
        track_meta: dict[str, Any],
        album_meta: dict[str, Any],
        file_extension: str,
    ) -> Path:
        """
        Generates a final, sanitized file path from the template.
        """
        template_vars = self._get_template_vars(track_meta, album_meta, file_extension)
        formatted_str = self._resolve_conditionals(self.template, template_vars)
        # Only now, so that conditionals still see whether there is a value.
        for key in ("composer", "producer"):
            template_vars[key] = template_vars[key] or f"Unknown {key.capitalize()}"
        try:
            final_str = formatted_str.format(**template_vars)
        except KeyError as e:
            raise ValueError(
                f"Unknown placeholder {e} in output template. "
                f"Valid placeholders: {', '.join(sorted(template_vars))}."
            ) from e
        path = Path(sanitize_filepath(final_str, platform="auto"))
        # Drop a leading "/" (from an empty first placeholder): the result must stay
        # below the download folder.
        parts = [part for part in path.parts if part != path.anchor]
        return Path(*(limit_component(part) for part in parts))

    def _resolve_conditionals(
        self, template_str: str, variables: dict[str, Any]
    ) -> str:
        pattern = re.compile(r"%\{\?(\w+),([^|]*?)\|([^}]*?)\}")

        def replacer(match: re.Match) -> str:
            key, true_val, false_val = match.groups()
            return true_val if variables.get(key) else false_val

        return pattern.sub(replacer, template_str)

    def _get_template_vars(
        self, track_meta: dict[str, Any], album_meta: dict[str, Any], ext: str
    ) -> dict[str, Any]:
        """Builds the variable dictionary for template formatting."""
        from qobuz_cli.media.tagger import PerformersParser, get_known_names

        # Instantiate the parser with both performers string and title to get all roles
        parser = PerformersParser(
            track_meta.get("performers"),
            track_meta.get("title"),
            get_known_names(track_meta, album_meta),
        )

        # Get main artists, with a fallback to the performer field
        main_artists = parser.get_primary_artists() or [
            (track_meta.get("performer") or {}).get("name") or "Unknown Artist"
        ]

        # Get all featured artists (from both performers string and title)
        featured_artists = parser.get_performers_by_role("Featured")

        # Combine them for the {artist} tag
        all_artists_list = list(dict.fromkeys(main_artists + featured_artists))

        # Build the {artist_featuring} tag string
        artist_featuring_str = main_artists[0] if main_artists else "Unknown Artist"
        if featured_artists:
            artist_featuring_str += f" (feat. {', '.join(featured_artists)})"

        return {
            "tracknumber": f"{track_meta.get('track_number') or 0:02}",
            "tracktitle": sanitize_filename(get_track_title(track_meta)),
            "artist": sanitize_filename(
                ", ".join(all_artists_list) or "Unknown Artist"
            ),
            "artist_featuring": sanitize_filename(
                artist_featuring_str or "Unknown Artist"
            ),
            "albumartist": sanitize_filename(
                (album_meta.get("artist") or {}).get("name") or "Unknown Artist"
            ),
            "album": sanitize_filename(get_album_title(album_meta)),
            "album_id": sanitize_filename(str(album_meta.get("id") or "0")),
            "year": str(album_meta.get("release_date_original") or "0")[:4],
            "media_number": str(track_meta.get("media_number") or 1),
            "ext": ext,
            "is_multidisc": 1 if (album_meta.get("media_count") or 1) > 1 else 0,
            "composer": sanitize_filename(
                ", ".join(p for p in parser.get_performers_by_role("Composer") if p)
                or (track_meta.get("composer") or {}).get("name")
                or ""
            ),
            "producer": sanitize_filename(
                ", ".join(p for p in parser.get_performers_by_role("Producer") if p)
            ),
        }
