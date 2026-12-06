"""Config storage: first run, migration from v1, atomic save."""

from __future__ import annotations

import json
from pathlib import Path

from gate_studio.config import ConfigStore
from gate_studio.models import CONFIG_VERSION


def test_first_run_creates_defaults(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path / "data")
    config = store.load()
    assert config.schema_version >= 2
    assert config.settings.auto_push is True
    assert config.settings.native_stats is True
    assert config.settings.smooth_live is True
    assert config.settings.live_marks is False
    assert config.settings.artwork_refresh == 3
    assert config.settings.allow_lan is True
    assert config.settings.autostart is True
    assert config.settings.push_interval > 0


def test_v1_config_turns_updates_on(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "device": {"host": "192.168.1.5", "port": 9000, "protocol": "hw402"},
                "settings": {"refresh_interval": 2.0, "auto_push": False},
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    config = ConfigStore(tmp_path).load()
    assert config.settings.auto_push is True
    assert config.settings.push_interval == 2.0
    assert config.settings.autostart is True
    assert config.device.host == "192.168.1.5"


def test_v2_config_keeps_its_update_choice(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "settings": {"auto_push": False, "push_interval": 4.0},
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    config = ConfigStore(tmp_path).load()
    assert config.settings.auto_push is False
    assert config.settings.push_interval == 4.0
    assert config.settings.external_watch is True
    assert config.settings.autostart is True


def test_an_explicit_autostart_choice_is_kept(tmp_path: Path) -> None:
    """Autostart is on by default, but turning it off must survive a reload."""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "settings": {"autostart": False},
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    assert ConfigStore(tmp_path).load().settings.autostart is False


def _shaped_config(version: int, refresh: int, live_marks: bool | None = None) -> dict:
    settings: dict = {"artwork_refresh": refresh}
    if live_marks is not None:
        settings["live_marks"] = live_marks
    return {
        "schema_version": version,
        "settings": settings,
        "theme": {
            "name": "Dashboard",
            "panels": [
                {
                    "layers": [
                        {"kind": "metric", "metric": "ram_percent", "widget": "gauge"},
                        {"kind": "metric", "metric": "cpu_percent", "widget": "line"},
                    ]
                }
            ],
        },
    }


def test_a_classic_plate_is_redrawn_on_the_chart_interval(tmp_path: Path) -> None:
    """A plate that carries the charts must follow them, not freeze at Apply."""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": CONFIG_VERSION,
                "settings": {
                    "smooth_live": False,
                    "live_marks": False,
                    "artwork_refresh": 0,
                },
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    config = ConfigStore(tmp_path).load()
    assert config.settings.live_marks is False
    assert config.settings.smooth_live is False
    assert config.settings.artwork_refresh == 60


def test_a_classic_plate_keeps_the_redraw_interval_the_user_chose(
    tmp_path: Path,
) -> None:
    """15 seconds is allowed: how often to flash Loading is the user's call."""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": CONFIG_VERSION,
                "settings": {
                    "smooth_live": False,
                    "live_marks": False,
                    "artwork_refresh": 15,
                },
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    assert ConfigStore(tmp_path).load().settings.artwork_refresh == 15


def test_a_slow_frame_cadence_is_kept_and_a_fast_one_floored(
    tmp_path: Path,
) -> None:
    """Frames can be pushed every few seconds; the Gate needs ~1.5 s to paint."""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": CONFIG_VERSION,
                "settings": {"smooth_live": True, "artwork_refresh": 10},
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    assert ConfigStore(tmp_path).load().settings.artwork_refresh == 10

    path.write_text(
        json.dumps(
            {
                "schema_version": CONFIG_VERSION,
                "settings": {"smooth_live": True, "artwork_refresh": 0},
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    assert ConfigStore(tmp_path).load().settings.artwork_refresh == 3


def test_an_older_frozen_plate_becomes_live_frames(tmp_path: Path) -> None:
    """A v2 config is re-saved on the live frame path, three seconds a push."""
    path = tmp_path / "config.json"
    path.write_text(json.dumps(_shaped_config(2, 0)), encoding="utf-8")
    config = ConfigStore(tmp_path).load()
    assert config.settings.smooth_live is True
    assert config.settings.live_marks is False
    assert config.settings.artwork_refresh == 3
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == CONFIG_VERSION
    assert saved["settings"]["smooth_live"] is True
    assert saved["settings"]["live_marks"] is False
    assert saved["settings"]["artwork_refresh"] == 3


def test_a_v5_plate_is_turned_into_live_frames(tmp_path: Path) -> None:
    """The one-minute classic plate shipped in 0.2.46 showed Loading, so the
    upgrade moves it to the live frame path."""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 5,
                "settings": {"live_marks": False, "artwork_refresh": 60},
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    config = ConfigStore(tmp_path).load()
    assert config.settings.smooth_live is True
    assert config.settings.live_marks is False
    assert config.settings.artwork_refresh == 3


def test_a_v6_classic_plate_moves_to_frames_too(tmp_path: Path) -> None:
    """A classic v6 plate reloaded every 60 s would look frozen on the new
    three-second frame path, so the upgrade moves it there as well."""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 6,
                "settings": {
                    "smooth_live": False,
                    "live_marks": False,
                    "artwork_refresh": 60,
                },
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    config = ConfigStore(tmp_path).load()
    assert config.settings.smooth_live is True
    assert config.settings.live_marks is False
    assert config.settings.artwork_refresh == 3


def test_a_failed_upgrade_save_does_not_stop_startup(
    tmp_path: Path, monkeypatch
) -> None:
    """A read-only data folder must not keep the app from starting."""

    def refuse(self) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ConfigStore, "save", refuse)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(_shaped_config(2, 0)), encoding="utf-8")
    assert ConfigStore(tmp_path).load().settings.artwork_refresh == 3


def test_an_already_v4_config_is_repaired(tmp_path: Path) -> None:
    """A v4 file written by an older build can still contain a removed mode;
    every load, not only a schema migration, must repair it."""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": CONFIG_VERSION,
                "settings": {
                    "smooth_live": False,
                    "live_marks": False,
                    "native_stats": False,
                    "allow_lan": False,
                    "artwork_refresh": 60,
                },
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    config = ConfigStore(tmp_path).load()
    assert config.settings.smooth_live is False
    assert config.settings.live_marks is False
    assert config.settings.native_stats is True
    assert config.settings.allow_lan is True
    assert config.settings.artwork_refresh == 60
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["settings"]["smooth_live"] is False
    assert saved["settings"]["live_marks"] is False
    assert saved["settings"]["allow_lan"] is True


def test_save_is_atomic_and_reloadable(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    config = store.load()
    config.settings.push_interval = 7.5
    store.save(config)
    assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))["settings"]["push_interval"] == 7.5
    assert ConfigStore(tmp_path).load().settings.push_interval == 7.5


def test_the_live_frame_path_is_normalized_on_load(tmp_path: Path) -> None:
    """A fresh install runs the live frame path, three seconds a push."""
    config = ConfigStore(tmp_path).load()
    assert config.settings.smooth_live is True
    assert config.settings.live_marks is False
    assert config.settings.native_stats is True
    assert config.settings.artwork_refresh == 3
    assert config.settings.allow_lan is True


def test_text_marks_and_frames_cannot_both_win(tmp_path: Path) -> None:
    """A hand-edited file that asks for both keeps the frame path: it is the
    default and the one that paints the editor's own pixels."""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": CONFIG_VERSION,
                "settings": {
                    "smooth_live": True,
                    "live_marks": True,
                    "artwork_refresh": 60,
                },
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    config = ConfigStore(tmp_path).load()
    assert config.settings.live_marks is False
    assert config.settings.smooth_live is True
    assert config.settings.artwork_refresh == 60


def test_an_old_baked_choice_becomes_live_frames(tmp_path: Path) -> None:
    """Removing the chart picker must not leave an upgraded install on Baked:
    frames paint the editor's pixels without reloading the picture."""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "settings": {
                    "smooth_live": False,
                    "live_marks": False,
                    "native_stats": False,
                    "artwork_refresh": 60,
                    "allow_lan": False,
                },
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    config = ConfigStore(tmp_path).load()
    assert config.settings.smooth_live is True
    assert config.settings.live_marks is False
    assert config.settings.native_stats is True
    assert config.settings.artwork_refresh == 3
    assert config.settings.allow_lan is True
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == CONFIG_VERSION
    assert saved["settings"]["smooth_live"] is True
    assert saved["settings"]["live_marks"] is False
    assert saved["settings"]["artwork_refresh"] == 3


def test_live_marks_keep_the_plate_fixed(tmp_path: Path) -> None:
    """Choosing text marks means the picture never needs a redraw on its own."""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": CONFIG_VERSION,
                "settings": {
                    "smooth_live": False,
                    "live_marks": True,
                    "artwork_refresh": 60,
                },
                "theme": {"name": "Old", "panels": []},
            }
        ),
        encoding="utf-8",
    )
    config = ConfigStore(tmp_path).load()
    assert config.settings.live_marks is True
    assert config.settings.artwork_refresh == 0
