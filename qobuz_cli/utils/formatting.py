"""
Helper functions for formatting data into human-readable strings.
"""

import re
from typing import Any


def format_size(bytes_size: int) -> str:
    """Formats bytes into a human-readable size string (e.g., '145.3 MB')."""
    if bytes_size <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    while bytes_size >= 1024 and i < len(units) - 1:
        bytes_size /= 1024
        i += 1
    return f"{bytes_size:.1f} {units[i]}"


def format_duration(seconds: float) -> str:
    """
    Formats a duration in seconds into a human-readable string (e.g., '2h 34m 12s').
    """
    s = int(seconds)
    hours, remainder = divmod(s, 3600)
    minutes, secs = divmod(remainder, 60)
    parts = []
    if hours > 0:
        parts.append(f"{hours}h")
    if minutes > 0:
        parts.append(f"{minutes}m")
    if secs > 0 or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def parse_pause(text: str) -> tuple[float, float]:
    """
    Parses a pause such as "10m" or a range such as "5-15m" or "90s-1h" into the
    shortest and longest number of seconds. Empty or "0" means no pause.
    """
    text = text.strip().lower()
    if text in {"", "0"}:
        return 0.0, 0.0
    match = re.fullmatch(
        r"(\d+(?:\.\d+)?)\s*([smh]?)(?:\s*-\s*(\d+(?:\.\d+)?)\s*([smh]))?", text
    )
    if not match or not (match[2] or match[4]):
        raise ValueError(
            f"Invalid pause '{text}'. Give a time with its unit (s, m or h), such as "
            "10m, or a range for a random pause, such as 5-15m."
        )
    seconds = {"s": 1, "m": 60, "h": 3600}
    shortest = float(match[1]) * seconds[match[2] or match[4]]
    longest = float(match[3]) * seconds[match[4]] if match[3] else shortest
    if longest < shortest:
        raise ValueError(f"Invalid pause '{text}': the longer time comes second.")
    if longest > 24 * 3600:
        raise ValueError(f"Invalid pause '{text}': 24h is the longest possible.")
    return shortest, longest


def get_track_title(track_meta: dict[str, Any]) -> str:
    """Constructs a full track title including its version, if available."""
    title = track_meta.get("title", "Unknown Title")
    if (version := track_meta.get("version")) and version.lower() not in title.lower():
        title = f"{title} ({version})"
    return title


def get_album_title(album_meta: dict[str, Any]) -> str:
    """Constructs a full album title including its version, if available."""
    title = album_meta.get("title") or "Unknown Album"
    if (version := album_meta.get("version")) and version.lower() not in title.lower():
        title = f"{title} ({version})"
    return title


def extract_artist_name(
    api_response: dict[str, Any], fallback_id: str | None = None
) -> str:
    """
    Extracts an artist's name from various possible API response structures.

    Args:
        api_response: The dictionary from a Qobuz API call.
        fallback_id: An ID to use if no name can be found.

    Returns:
        The extracted artist name or a fallback identifier.
    """
    if name := api_response.get("name"):
        return name
    if (artist := api_response.get("artist")) and (name := artist.get("name")):
        return name
    if (
        (albums := api_response.get("albums", {}).get("items"))
        and albums
        and (artist := albums[0].get("artist", {}).get("name"))
    ):
        return artist
    return f"Artist ID {fallback_id or api_response.get('id', 'Unknown')}"


def describe_error(error: BaseException) -> str:
    """
    Describes an error for logs and messages. aiohttp's own text for HTTP errors
    contains the full URL, which for file links includes their signature.
    """
    status = getattr(error, "status", None)
    if status and hasattr(error, "request_info"):
        return f"HTTP {status} {getattr(error, 'message', '')}".rstrip()
    return re.sub(r"(https?://[^\s?'\"]+)\?[^\s'\"]*", r"\1", str(error)) or (
        type(error).__name__
    )
