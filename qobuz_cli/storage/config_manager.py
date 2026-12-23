"""
Manages loading, validation, and migration of the INI configuration file.
"""

import configparser
import logging
import os
from contextlib import suppress
from pathlib import Path
from typing import Any, TextIO

from pydantic import ValidationError

from qobuz_cli.exceptions import ConfigurationError
from qobuz_cli.models.config import QUALITY_MAP, DownloadConfig

log = logging.getLogger(__name__)

DEFAULT_OUTPUT_TEMPLATE = (
    "{albumartist}/{album} ({year})/"
    "%{?is_multidisc,Disc {media_number}/|}{tracknumber}. {tracktitle}.{ext}"
)

# Reverse map to convert internal API codes back to user-friendly codes for saving
API_TO_USER_QUALITY = {
    v: k for k, v in QUALITY_MAP.items() if isinstance(k, int) and k <= 4
}


def _open_private(path: Path) -> TextIO:
    """Opens a file for writing that only its owner can read (it holds the token)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    # The mode above only applies to new files; tighten existing ones as well.
    path.chmod(0o600)
    return os.fdopen(fd, "w", encoding="utf-8")


class ConfigManager:
    """Handles all operations related to the application's INI config file."""

    def __init__(self, config_file_path: Path):
        self.config_file_path = config_file_path
        self._parser = configparser.ConfigParser(interpolation=None)

    def load_config(self, cli_options: dict[str, Any] | None = None) -> DownloadConfig:
        """
        Loads configuration from the INI file, applies CLI overrides, and validates it.

        Args:
            cli_options: A dictionary of options provided via the command line.

        Returns:
            A validated DownloadConfig object.

        Raises:
            ConfigurationError: If the config file is missing, invalid, or validation
            fails.
        """
        if not self.config_file_path.is_file():
            raise ConfigurationError(
                f"Configuration file not found at '{self.config_file_path}'. "
                "Please run 'qobuz-cli init' first."
            )

        # Files written by older versions are readable by everyone.
        with suppress(OSError):
            self.config_file_path.chmod(0o600)

        try:
            self._parser.read(self.config_file_path, encoding="utf-8")
        except (configparser.Error, UnicodeDecodeError) as e:
            # The parser's own message quotes the line, which may hold the token.
            lines = [str(number) for number, _ in getattr(e, "errors", [])]
            lines = lines or [str(getattr(e, "lineno", "?"))]
            raise ConfigurationError(
                f"The configuration file '{self.config_file_path}' can't be read "
                f"(line {', '.join(lines)})."
            ) from None

        if self._migrate_if_needed():
            log.info(
                "[yellow]Configuration file was updated with new default values."
                "[/yellow]"
            )

        config_from_file = self._get_config_as_dict()

        # Override with CLI options
        if cli_options:
            config_from_file.update(cli_options)

        try:
            config_dir = self.config_file_path.parent
            return DownloadConfig(**config_from_file, config_path=str(config_dir))
        except ValidationError as e:
            raise ConfigurationError(f"Configuration validation failed:\n{e}") from e

    def save_new_config(self, settings: dict[str, Any]) -> None:
        """
        Creates and saves a new configuration file.

        Args:
            settings: A dictionary of settings to save.
        """
        config = configparser.ConfigParser(interpolation=None)
        config["DEFAULT"] = {}

        # Get all possible keys from the model to create a complete default config
        defaults = DownloadConfig.model_construct(
            output_template=DEFAULT_OUTPUT_TEMPLATE,
            quality=6,
        )
        all_keys = DownloadConfig.get_ini_keys()

        for key in all_keys:
            # Use provided settings first, then fall back to model defaults
            value = settings.get(key, getattr(defaults, key, None))

            if key == "quality":
                # Translate internal API code back to user code for saving
                user_code = API_TO_USER_QUALITY.get(value, 2)
                if value in API_TO_USER_QUALITY.values():  # is a user code already
                    user_code = value
                config["DEFAULT"][key] = str(user_code)
            elif isinstance(value, bool):
                config["DEFAULT"][key] = "true" if value else "false"
            elif isinstance(value, list):
                config["DEFAULT"][key] = ",".join(map(str, value))
            elif key == "output_template" and value:
                # Interpolation is disabled, so "%" needs no escaping.
                config["DEFAULT"][key] = str(value)
            elif value is not None:
                config["DEFAULT"][key] = str(value)

        try:
            self.config_file_path.parent.mkdir(parents=True, exist_ok=True)
            with _open_private(self.config_file_path) as configfile:
                config.write(configfile)
        except OSError as e:
            raise ConfigurationError(f"Failed to save configuration file: {e}") from e

    def read_settings(self) -> dict[str, Any]:
        """
        Returns the settings of an existing config file; empty if there is none or
        it isn't a config file at all.

        Raises:
            ConfigurationError: If a value is invalid.
        """
        try:
            if not self._parser.read(self.config_file_path, encoding="utf-8"):
                return {}
            return self._get_config_as_dict()
        except (configparser.Error, UnicodeDecodeError):
            return {}

    def _get_config_as_dict(self) -> dict[str, Any]:
        """Reads the 'DEFAULT' section of the INI file into a dictionary."""
        try:
            return self._parse_section()
        except ValueError as e:  # e.g. "maybe" instead of true or false
            raise ConfigurationError(
                f"Invalid value in '{self.config_file_path}': {e}"
            ) from e

    def _parse_section(self) -> dict[str, Any]:
        section = self._parser["DEFAULT"]
        return {
            "token": section.get("token", ""),
            "app_id": section.get("app_id", ""),
            "secrets": [
                s.strip() for s in section.get("secrets", "").split(",") if s.strip()
            ],
            "quality": section.getint("quality", 2),
            "max_workers": section.getint("max_workers", 8),
            "output_template": (
                section.get("output_template", DEFAULT_OUTPUT_TEMPLATE) or ""
            ).replace("%%", "%"),
            "embed_art": section.getboolean("embed_art", False),
            "no_cover": section.getboolean("no_cover", False),
            "og_cover": section.getboolean("og_cover", False),
            "albums_only": section.getboolean("albums_only", False),
            "no_m3u": section.getboolean("no_m3u", False),
            "replaygain": section.getboolean("replaygain", False),
            "lyrics": section.getboolean("lyrics", False),
            "lyrics_mode": section.get("lyrics_mode", "embed"),
            "booklet_only": section.getboolean("booklet_only", False),
            "no_fallback": section.getboolean("no_fallback", False),
            "smart_discography": section.getboolean("smart_discography", False),
            "download_archive": section.getboolean("download_archive", False),
            "verify": section.getboolean("verify", False),
            "pause": section.get("pause", ""),
        }

    def _migrate_if_needed(self) -> bool:
        """Adds missing default values to an existing config file."""
        defaults = DownloadConfig.model_construct(
            output_template=DEFAULT_OUTPUT_TEMPLATE,
            quality=6,  # Internal API code
        )
        default_keys = DownloadConfig.get_ini_keys()
        needs_saving = False

        config_section = self._parser["DEFAULT"]

        for key in default_keys:
            if key not in config_section:
                default_value = getattr(defaults, key)

                if key == "quality":
                    # Add missing quality with user-friendly code
                    user_code = API_TO_USER_QUALITY.get(default_value, 2)
                    config_section[key] = str(user_code)
                elif isinstance(default_value, bool):
                    config_section[key] = "false"
                elif isinstance(default_value, list):
                    config_section[key] = ",".join(map(str, default_value))
                elif key == "output_template":
                    config_section[key] = DEFAULT_OUTPUT_TEMPLATE
                else:
                    config_section[key] = str(default_value)

                needs_saving = True
                log.debug(
                    f"Migrating config: added missing key '{key}' with "
                    f"value '{config_section[key]}'."
                )

        if needs_saving:
            try:
                with _open_private(self.config_file_path) as f:
                    self._parser.write(f)
            except OSError as e:
                log.error(f"Could not save migrated configuration file: {e}")
                return False

        return needs_saving
