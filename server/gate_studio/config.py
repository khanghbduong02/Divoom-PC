"""On-disk state: one ``config.json`` plus a ``media/`` folder.

Location follows the platform convention (``%APPDATA%\\GateThemeStudio`` on
Windows) and can be overridden with ``GATE_STUDIO_DATA_DIR`` for tests.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
import tempfile
from pathlib import Path
from threading import Lock

from .models import (
    CHART_PLATE_SECONDS,
    CONFIG_VERSION,
    SMOOTH_SECONDS,
    AppConfig,
    artwork_interval,
    smooth_interval,
)

APP_DIR_NAME = "GateThemeStudio"
MEDIA_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
CONFIG_FILE = "config.json"
TOKEN_FILE = "token"


def platform_data_dir() -> Path:
    override = os.environ.get("GATE_STUDIO_DATA_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / APP_DIR_NAME

class ConfigStore:
    """Loads and saves the agent config, generating an auth token on first run."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else platform_data_dir()
        self.media_dir = self.data_dir / "media"
        self._lock = Lock()
        self._config: AppConfig | None = None

    # -- paths ---------------------------------------------------------
    @property
    def config_path(self) -> Path:
        return self.data_dir / CONFIG_FILE

    def ensure_dirs(self) -> None:
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def media_path(self, name: str) -> Path:
        safe = Path(name.replace("\\", "/")).name
        return self.media_dir / safe

    # -- auth token ----------------------------------------------------
    def token(self) -> str:
        self.ensure_dirs()
        path = self.data_dir / TOKEN_FILE
        if path.exists():
            existing = path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        token = secrets.token_urlsafe(24)
        path.write_text(token + "\n", encoding="utf-8")
        try:  # best effort: keep the token private on POSIX
            path.chmod(0o600)
        except OSError:
            pass
        return token

    # -- config --------------------------------------------------------
    def load(self) -> AppConfig:
        with self._lock:
            if self._config is not None:
                return self._config
            self.ensure_dirs()
            needs_save = False
            if self.config_path.exists():
                try:
                    raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                    # _migrate rewrites schema_version in place, so read it first.
                    stored_version = (
                        int(raw.get("schema_version") or 1)
                        if isinstance(raw, dict)
                        else 0
                    )
                    migrated = self._migrate(raw)
                    self._config = AppConfig.model_validate(migrated)
                    needs_save = stored_version < CONFIG_VERSION
                except (ValueError, OSError):
                    self._config = AppConfig()
            else:
                self._config = AppConfig()
            if self._normalize(self._config):
                needs_save = True
        if needs_save:
            # Record the upgrade once instead of re-migrating on every start.
            # A read-only or full data folder must not stop the app from
            # starting: the repaired config still works from memory.
            try:
                self.save()
            except OSError:
                pass
        return self._config

    @staticmethod
    def _normalize(config: AppConfig) -> bool:
        """Keep the chart path consistent, not a migrated preference.

        ``native_stats`` and ``allow_lan`` are invariants: the plate path needs
        the LAN server, and a removed switch must not strand an older file.
        The chart modes are the user's choice, but the interval must agree with
        the mode: text marks keep a fixed plate (0), smooth frames push on a
        2-60 second cadence, and the classic plate never redraws faster than
        15 s because every redraw shows the Loading screen.
        """
        settings = config.settings
        if settings.smooth_live and settings.live_marks:
            # Frames win: they are the default and paint the editor's pixels.
            settings.live_marks = False
        interval = (
            smooth_interval(settings.artwork_refresh)
            if settings.smooth_live
            else artwork_interval(settings.live_marks, settings.artwork_refresh)
        )
        desired = (
            ("native_stats", True),
            ("allow_lan", True),
            ("artwork_refresh", interval),
            ("push_interval", max(2.0, settings.push_interval)),
        )
        changed = False
        for name, value in desired:
            if getattr(settings, name) != value:
                setattr(settings, name, value)
                changed = True
        return changed

    @staticmethod
    def _migrate(raw: object) -> object:
        """Migrate old config shapes without clobbering newer preferences."""
        if not isinstance(raw, dict):
            return raw
        version = int(raw.get("schema_version") or 1)
        if version >= CONFIG_VERSION:
            return raw
        settings = raw.get("settings")
        if version < 2 and isinstance(settings, dict):
            # v1 had no switch for this at all, so its stored False was just the default
            settings["auto_push"] = True
            settings.setdefault("push_interval", 2.0)
            settings.setdefault("autostart", True)
        if version < 4 and isinstance(settings, dict):
            # The GIF chart path is gone: charts belong to the hosted plate and
            # the values are native text.  An old smooth choice must not bring
            # back the per-update picture reload and its Loading screen.
            settings["smooth_live"] = False
            settings["native_stats"] = True
            settings["artwork_refresh"] = artwork_interval(
                bool(settings.get("live_marks")),
                int(settings.get("artwork_refresh") or 0),
            )
        if version < 6 and isinstance(settings, dict):
            # Every plate the Gate fetches shows its Loading screen, so the
            # timed redraw is off by default: charts are live text marks and
            # the plate is installed on Apply only.  The classic picture is
            # one click away in Settings for anyone who prefers the line.
            settings["live_marks"] = True
            settings["artwork_refresh"] = 0
        if version < 7 and isinstance(settings, dict):
            # Charts made of text read as characters: the Gate's font has no
            # solid block.  A whole-panel frame paints the editor's own pixels
            # in place, without Loading on this firmware, so it becomes the
            # default: every older config moves to it, including a classic one
            # whose stored interval is a minute or more and would look frozen.
            settings["smooth_live"] = True
            settings["live_marks"] = False
            settings["artwork_refresh"] = SMOOTH_SECONDS
        raw["schema_version"] = CONFIG_VERSION
        return raw

    def save(self, config: AppConfig | None = None) -> AppConfig:
        with self._lock:
            if config is not None:
                self._config = config
            current = self._config or AppConfig()
            self.ensure_dirs()
            payload = current.model_dump(mode="json")
            # atomic replace so a crash mid-write cannot blank the theme
            fd, tmp_name = tempfile.mkstemp(dir=str(self.data_dir), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, indent=2)
                os.replace(tmp_name, self.config_path)
            finally:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
            return current

    # -- media ---------------------------------------------------------
    def save_media(self, filename: str, data: bytes) -> str:
        suffix = Path(filename).suffix.lower()
        if suffix not in MEDIA_SUFFIXES:
            raise ValueError(f"unsupported image type {suffix or '(none)'}")
        self.ensure_dirs()
        name = f"{secrets.token_hex(6)}{suffix}"
        self.media_path(name).write_bytes(data)
        return name

    def delete_media(self, name: str) -> None:
        path = self.media_path(name)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
