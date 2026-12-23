"""
Provides methods for checking the integrity of downloaded media files.
"""

import asyncio
import logging
from pathlib import Path

from mutagen import MutagenError
from mutagen.flac import FLAC, FLACNoHeaderError
from mutagen.id3 import ID3
from mutagen.mp3 import MP3, HeaderNotFoundError

log = logging.getLogger(__name__)


class FileIntegrityChecker:
    """A collection of static methods for validating media file integrity."""

    @staticmethod
    def read_barcode(filepath: str) -> str | None:
        """Returns the barcode tag of a file, or None if there is none to read."""
        try:
            if filepath.lower().endswith(".mp3"):
                frame = ID3(filepath).get("TXXX:BARCODE")
                values = frame.text if frame else []
            else:
                values = FLAC(filepath).get("BARCODE", [])
        except (MutagenError, OSError):
            return None
        return str(values[0]) if values else None

    @staticmethod
    def find_barcode(folder: Path) -> str | None:
        """Returns the first barcode found in the audio files of a folder."""
        for path in sorted(folder.rglob("*")):
            if path.suffix.lower() in {".flac", ".mp3"} and (
                barcode := FileIntegrityChecker.read_barcode(str(path))
            ):
                return barcode
        return None

    @staticmethod
    def is_same_barcode(first: str, second: str) -> bool:
        """Compares barcodes: UPC and EAN of a release differ in leading zeros."""
        return str(first).lstrip("0") == str(second).lstrip("0")

    @staticmethod
    def is_same_release(filepath: str, upc: str | None) -> bool:
        """
        Tells whether an existing file belongs to the release with this barcode.

        Different editions can map to the same path. Files without a readable
        barcode get the benefit of the doubt.
        """
        barcode = FileIntegrityChecker.read_barcode(filepath)
        if not upc or not barcode:
            return True
        return FileIntegrityChecker.is_same_barcode(barcode, upc)

    @staticmethod
    def get_duration(filepath: str, is_mp3: bool) -> float:
        """Returns the playing time in seconds, or 0 if it can't be read."""
        try:
            # The type is passed in: temporary files have no telling extension.
            audio = MP3(filepath) if is_mp3 else FLAC(filepath)
        except (MutagenError, OSError):
            return 0.0
        return audio.info.length if audio.info else 0.0

    @staticmethod
    def check_flac(filepath: str) -> bool:
        """
        Performs a basic integrity check on a FLAC file.

        Checks if the file can be opened by mutagen and has valid stream info.

        Args:
            filepath: Path to the FLAC file.

        Returns:
            True if the file appears to be a valid FLAC file, False otherwise.
        """
        try:
            audio = FLAC(filepath)
            # A valid FLAC file should have stream info with a positive duration
            if audio.info and audio.info.length > 0:
                return True
            log.warning(
                f"FLAC integrity check failed for '{filepath}': No valid stream info."
            )
            return False
        except FLACNoHeaderError:
            log.warning(
                f"FLAC integrity check failed for '{filepath}': Missing FLAC header."
            )
            return False
        except Exception as e:
            log.debug(f"FLAC check failed for '{filepath}' with unexpected error: {e}")
            return False

    @staticmethod
    def check_mp3(filepath: str) -> bool:
        """
        Performs a basic integrity check on an MP3 file.

        Checks if the file can be opened by mutagen and has valid stream info.

        Args:
            filepath: Path to the MP3 file.

        Returns:
            True if the file appears to be a valid MP3 file, False otherwise.
        """
        try:
            audio = MP3(filepath)
            if audio.info and audio.info.length > 0:
                return True
            log.warning(
                f"MP3 integrity check failed for '{filepath}': No valid stream info."
            )
            return False
        except HeaderNotFoundError:
            log.warning(
                f"MP3 integrity check failed for '{filepath}': Missing MP3 header."
            )
            return False
        except Exception as e:
            log.debug(f"MP3 check failed for '{filepath}' with unexpected error: {e}")
            return False

    @staticmethod
    async def check_flac_async(filepath: str) -> bool:
        """Async wrapper for the FLAC integrity check."""
        return await asyncio.to_thread(FileIntegrityChecker.check_flac, filepath)

    @staticmethod
    async def check_mp3_async(filepath: str) -> bool:
        """Async wrapper for the MP3 integrity check."""
        return await asyncio.to_thread(FileIntegrityChecker.check_mp3, filepath)
