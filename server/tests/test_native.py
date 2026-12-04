"""Native item-list rendering tests (no hardware required)."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from gate_studio import api
from gate_studio.api import (
    _native_background_due,
    _native_refresh_panels,
    _refresh_native_background,
)
from gate_studio.config import ConfigStore
from gate_studio.device.errors import DeviceError, DeviceErrorKind
from gate_studio.models import Layer, Panel
from gate_studio.native import (
    build_items,
    dynamic_layers,
    prune_backgrounds,
    save_background,
    setup_items,
    snapshot_layers,
)


def _panel() -> Panel:
    return Panel(
        layers=[
            Layer(kind="text", text="Mimi PC", source="static", x=6, y=4, w=116, h=14),
            Layer.metric_layer(
                "cpu_percent",
                widget="number",
                x=32,
                y=32,
                w=26,
                h=11,
                align="center",
            ),
            Layer.metric_layer("cpu_percent", widget="line", x=6, y=44, w=54, h=32),
            Layer(kind="text", text="", source="clock", x=0, y=0, w=40, h=20),
        ]
    )


def test_native_items_are_only_dynamic_layers() -> None:
    panel = _panel()
    assert [index for index, _ in dynamic_layers(panel)] == [1, 3]

    items = build_items(panel, {"cpu_percent": 12.0}, datetime(2026, 1, 2, 3, 4))
    assert [item["TextId"] for item in items] == [2, 4]
    assert items[0]["TextString"] == "12%"
    assert items[1]["TextString"] == "03:04"
    assert all(item["type"] == 22 for item in items)
    assert all(item["font"] == 80 for item in items)
    assert all(item["Textheight"] == 16 for item in items)
    assert all(item["align"] == 1 for item in items)


def test_snapshot_layers_are_the_baked_widgets() -> None:
    """Bars, gauge rings and history graphs need a background refresh; numbers,
    temperatures and gauge values are live items."""
    panel = Panel(
        layers=[
            Layer.metric_layer("cpu_percent", widget="number"),
            Layer.metric_layer("cpu_percent", widget="bar"),
            Layer.metric_layer("gpu_percent", widget="gauge"),
            Layer.metric_layer("ram_percent", widget="line"),
            Layer.metric_layer("cpu_temp", widget="number"),
            Layer.metric_layer("vram_percent", widget="bar", visible=False),
            Layer(kind="text", source="clock"),
            Layer(kind="text", text="PC", source="static"),
        ]
    )
    assert [layer.widget for layer in snapshot_layers(panel)] == [
        "bar",
        "gauge",
        "line",
    ]


def test_baked_widgets_trigger_a_slow_background_refresh() -> None:
    """Gauges and graphs must not stay frozen forever after the last Apply."""
    panel = Panel(layers=[Layer.metric_layer("ram_percent", widget="gauge")])
    settings = SimpleNamespace(artwork_refresh=30)
    state = SimpleNamespace(
        native_layouts={0: object()},
        native_setup_at=time.monotonic() - 301,
        applied_theme=SimpleNamespace(panels=[panel]),
        paused_indices=lambda: set(),
        config=SimpleNamespace(settings=settings),
    )
    assert _native_background_due(state) is True  # type: ignore[arg-type]

    state.native_setup_at = time.monotonic() - 5
    assert _native_background_due(state) is False  # type: ignore[arg-type]

    text_only = Panel(layers=[Layer.metric_layer("ram_percent", widget="number")])
    state.applied_theme = SimpleNamespace(panels=[text_only])
    state.native_setup_at = time.monotonic() - 301
    assert _native_background_due(state) is False  # type: ignore[arg-type]

    # A temperature is a live item now, so it must not reload the artwork.
    temperature = Panel(layers=[Layer.metric_layer("cpu_temp", widget="number")])
    state.applied_theme = SimpleNamespace(panels=[temperature])
    assert _native_background_due(state) is False  # type: ignore[arg-type]

    # Baked widgets track the sensors, so the default cadence stays short.
    assert api.AppSettings().artwork_refresh <= 60

    # Zero turns the timer off entirely: Apply is the only redraw, which is
    # how the user avoids the device's Loading screen completely.
    settings.artwork_refresh = 0
    state.native_setup_at = time.monotonic() - 301
    assert _native_background_due(state) is False  # type: ignore[arg-type]


def test_background_refresh_ignores_paused_panels() -> None:
    """A Divoom-app pause must not be undone by the slow refresh."""
    gauge = Panel(layers=[Layer.metric_layer("ram_percent", widget="gauge")])
    state = SimpleNamespace(
        native_layouts={0: object(), 1: object()},
        native_setup_at=time.monotonic() - 301,
        applied_theme=SimpleNamespace(panels=[gauge, gauge]),
        paused_indices=lambda: {0},
        config=SimpleNamespace(settings=SimpleNamespace(artwork_refresh=30)),
    )
    assert _native_refresh_panels(state) == [1]  # type: ignore[arg-type]

    state.paused_indices = lambda: {0, 1}
    assert _native_background_due(state) is False  # type: ignore[arg-type]
    assert _native_refresh_panels(state) == []  # type: ignore[arg-type]


def test_background_refresh_keeps_text_only_layouts(monkeypatch) -> None:
    """Refreshing one gauge panel must not forget the other native panels."""
    gauge = Panel(layers=[Layer.metric_layer("ram_percent", widget="gauge")])
    text = Panel(layers=[Layer.metric_layer("cpu_percent", widget="number")])
    static = Panel(layers=[Layer(kind="text", text="PC", source="static")])
    state = SimpleNamespace(
        native_layouts={0: "old-gauge", 1: "text", 2: "stale-static"},
        native_setup_at=time.monotonic() - 301,
        applied_theme=SimpleNamespace(panels=[gauge, text, static]),
        paused_indices=lambda: set(),
        last_error=None,
        note_device_offline=lambda: None,
        maybe_rediscover=lambda: None,
        config=SimpleNamespace(settings=SimpleNamespace(artwork_refresh=30)),
    )

    def fake_setup(state, theme, panels):
        assert panels == [0]
        state.native_layouts = {0: "new-gauge"}
        return True

    monkeypatch.setattr(api, "_setup_native", fake_setup)
    assert _refresh_native_background(state) is True  # type: ignore[arg-type]
    assert state.native_layouts == {0: "new-gauge", 1: "text"}


def test_background_refresh_does_not_mark_a_healthy_gate_offline(monkeypatch) -> None:
    """No active target (e.g. everything paused) is not a device failure."""
    gauge = Panel(layers=[Layer.metric_layer("ram_percent", widget="gauge")])
    offline: list[bool] = []
    state = SimpleNamespace(
        native_layouts={0: "old"},
        native_setup_at=time.monotonic() - 301,
        applied_theme=SimpleNamespace(panels=[gauge]),
        paused_indices=lambda: {0},
        last_error=None,
        note_device_offline=lambda: offline.append(True),
        maybe_rediscover=lambda: None,
    )
    monkeypatch.setattr(api, "_setup_native", lambda *args: False)

    assert _refresh_native_background(state) is False  # type: ignore[arg-type]
    assert offline == []
    assert state.native_layouts == {0: "old"}


def test_temperature_item_is_only_the_number() -> None:
    """A temperature's number updates every push; its degree and unit are baked
    into the artwork because no Gate font carries a ° glyph."""
    panel = Panel(
        layers=[
            Layer.metric_layer(
                "cpu_temp", widget="number", x=31, y=29, w=26, h=15, align="center"
            ),
            Layer.metric_layer(
                "gpu_temp", widget="number", x=96, y=28, w=20, h=15, align="center"
            ),
        ]
    )
    assert [index for index, _ in dynamic_layers(panel)] == [0, 1]
    items = build_items(
        panel, {"cpu_temp": 33.0, "gpu_temp": 51.0}, datetime(2026, 1, 2)
    )
    assert [item["TextString"] for item in items] == ["33", "51"]
    assert [item["font"] for item in items] == [526, 526]
    assert all(item["Textheight"] >= 16 for item in items)
    # The number ends one pixel before the baked °C/°F suffix.
    assert items[0]["x"] == 33
    assert items[0]["y"] == 33
    assert items[1]["x"] == 95
    assert items[1]["y"] == 32
    # Nothing about a temperature is baked any more.
    assert snapshot_layers(panel) == []


def test_active_native_includes_a_temperature_only_panel() -> None:
    """A panel whose only reading is a temperature still needs a hosted
    background and its live temperature item."""
    state = SimpleNamespace(paused_indices=lambda: set())
    panel = Panel(layers=[Layer.metric_layer("cpu_temp", widget="number")])
    theme = SimpleNamespace(panels=[panel])
    assert api._active_native_panels(state, theme, [0]) == [0]  # type: ignore[arg-type]


def test_native_date_item_stays_inside_the_uppercase_charset() -> None:
    """The device faces have uppercase letters only, and the editor uppercases
    too, so a date is sent as ``FRI 02.01`` rather than losing glyphs."""
    panel = Panel(layers=[Layer(kind="text", source="date", x=0, y=0, w=64, h=16)])
    items = build_items(panel, {}, datetime(2026, 1, 2, 3, 4))
    assert items[0]["TextString"] == "FRI 02.01"
    assert items[0]["font"] == 42


def test_decimal_temperature_uses_a_face_with_a_dot() -> None:
    """The 5x7 face has no '.', so a decimal value uses the 7x9 face."""
    panel = Panel(
        layers=[
            Layer.metric_layer(
                "gpu_temp",
                widget="number",
                x=0,
                y=0,
                w=40,
                h=16,
                align="center",
                decimals=1,
            )
        ]
    )
    items = build_items(panel, {"gpu_temp": 46.5}, datetime(2026, 1, 2, 3, 4))
    assert items[0]["TextString"] == "46.5"
    assert items[0]["font"] == 42


def test_fahrenheit_temperature_item_is_only_the_number() -> None:
    panel = Panel(layers=[Layer.metric_layer("cpu_temp", x=0, y=0, w=60, h=20)])
    items = build_items(
        panel, {"cpu_temp": 60.0}, datetime(2026, 1, 2, 3, 4), "f"
    )
    assert items[0]["TextString"] == "140"
    assert items[0]["font"] == 420


def test_gauge_value_is_a_live_item_while_the_ring_is_artwork() -> None:
    """The ring is pixels, the number inside it updates with every push."""
    panel = Panel(
        layers=[
            Layer.metric_layer(
                "ram_percent", widget="gauge", x=30, y=87, w=28, h=26
            )
        ]
    )
    items = build_items(panel, {"ram_percent": 23.0}, datetime(2026, 1, 2, 3, 4))
    assert items[0]["TextString"] == "23%"
    assert items[0]["font"] == 80
    assert [layer.widget for layer in snapshot_layers(panel)] == ["gauge"]


def test_decimal_gauge_uses_a_face_with_a_dot() -> None:
    """The 5x7 percentage face has no '.', so a decimal gauge value uses 7x9."""
    panel = Panel(
        layers=[
            Layer.metric_layer(
                "ram_percent", widget="gauge", x=30, y=87, w=28, h=26, decimals=1
            )
        ]
    )
    items = build_items(panel, {"ram_percent": 23.5}, datetime(2026, 1, 2, 3, 4))
    assert items[0]["TextString"] == "23.5%"
    assert items[0]["font"] == 42


def test_every_temperature_scale_uses_its_digit_face() -> None:
    """Only the digits travel, so each fitted size uses the matching Gate face
    and oversized temperatures stay oversized."""
    for width, height, expected in ((20, 8, 526), (60, 16, 420), (80, 24, 448), (100, 32, 522)):
        panel = Panel(
            layers=[
                Layer.metric_layer(
                    "cpu_temp", x=0, y=0, w=width, h=height, scale=8
                )
            ]
        )
        items = build_items(panel, {"cpu_temp": 41.0}, datetime(2026, 1, 2, 3, 4))
        assert items[0]["TextString"] == "41"
        assert items[0]["font"] == expected


def test_temperature_gauge_sends_only_the_number() -> None:
    panel = Panel(
        layers=[Layer.metric_layer("cpu_temp", widget="gauge", w=80, h=80)]
    )
    items = build_items(panel, {"cpu_temp": 45.0}, datetime(2026, 1, 2, 3, 4))
    assert items[0]["TextString"] == "45"
    assert items[0]["font"] == 420


def test_fahrenheit_gauge_reserves_room_for_three_digits() -> None:
    """A 100+ °F gauge reading must stay inside the gauge, not run off-panel."""
    layer = Layer.metric_layer("cpu_temp", widget="gauge", x=24, y=24, w=80, h=80)
    items = build_items(
        Panel(layers=[layer]),
        {"cpu_temp": 45.0},
        datetime(2026, 1, 2, 3, 4),
        "f",
    )
    assert items[0]["TextString"] == "113"
    assert items[0]["font"] == 526
    assert int(items[0]["x"]) >= layer.x
    assert int(items[0]["x"]) + 3 * 5 <= layer.x + layer.w


def test_large_gauge_keeps_a_three_digit_fahrenheit_reading_inside() -> None:
    """A 212°F reading in a full-size gauge must not draw over its ring."""
    layer = Layer.metric_layer("cpu_temp", widget="gauge", x=0, y=0, w=128, h=128)
    items = build_items(
        Panel(layers=[layer]),
        {"cpu_temp": 100.0},
        datetime(2026, 1, 2, 3, 4),
        "f",
    )
    assert items[0]["TextString"] == "212"
    assert items[0]["font"] == 420
    assert int(items[0]["x"]) >= 20


def test_native_text_geometry_matches_the_editor_box() -> None:
    """Native text is placed by us, left-aligned, with enough width and height
    that neither a wide glyph nor the trailing '%' can be clipped."""
    panel = Panel(
        layers=[
            Layer.metric_layer(
                "cpu_percent", widget="number", x=30, y=29, w=27, h=15, align="center"
            ),
            Layer.metric_layer(
                "gpu_percent", widget="number", x=94, y=28, w=20, h=15, align="center"
            ),
            Layer.metric_layer(
                "ram_percent", widget="number", x=31, y=41, w=26, h=11, align="center"
            ),
        ]
    )
    items = build_items(
        panel,
        {"cpu_percent": 46.0, "gpu_percent": 57.0, "ram_percent": 33.0},
        datetime(2026, 1, 2, 3, 4),
    )

    cpu, gpu, ram = items
    assert cpu["TextString"] == "46%"
    assert cpu["font"] == 80
    assert cpu["x"] == 36  # (27 - 15) // 2 = 6, plus the layer's x
    assert cpu["y"] == 33  # (15 - 7) // 2 = 4, plus the layer's y
    assert cpu["TextWidth"] == 15 + 24
    assert cpu["Textheight"] == 16
    assert cpu["align"] == 1

    assert gpu["TextString"] == "57%"
    assert gpu["x"] == 96  # (20 - 15) // 2 = 2, plus the layer's x
    assert gpu["y"] == 32

    assert ram["TextString"] == "33%"
    assert ram["font"] == 80
    assert ram["x"] == 36  # (26 - 15) // 2 = 5, plus the layer's x
    assert ram["y"] == 43
    assert ram["TextWidth"] == 15 + 24


def test_setup_items_gives_a_gauge_panel_a_live_value_and_a_throwaway_item() -> None:
    """The background needs a non-empty item list, and a gauge's value is one."""
    panel = Panel(
        layers=[
            Layer.metric_layer("ram_percent", widget="gauge", w=40, h=40),
            Layer(kind="text", text="RAM", source="static"),
        ]
    )
    items = setup_items(panel, {}, datetime(2026, 1, 2, 3, 4))
    assert len(items) == 2
    assert items[0]["TextString"] == "."
    assert items[1]["TextString"] == "--"


def test_native_empty_capacity_returns_no_items() -> None:
    panel = Panel(
        layers=[Layer.metric_layer("cpu_percent", widget="line", w=40, h=30)]
    )
    assert build_items(panel, {"cpu_percent": 5.0}, datetime.now()) == []


class _Collector:
    """Minimal sensor stand-in so a refresh can change what the gauge shows."""

    value = 30.0
    temp = 44.0

    def snapshot(self) -> dict[str, float]:
        return {"ram_percent": self.value, "cpu_temp": self.temp}

    def history_window(self, seconds: int) -> dict[str, list]:
        return {}


class _Transport:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def send_item_list(self, panel, items, background_gif=None, new_flag=False):
        self.calls.append(
            {
                "panel": panel,
                "items": [item["TextString"] for item in items],
                "background": background_gif,
                "new_flag": new_flag,
            }
        )
        return {"error_code": 0}


def _native_state(tmp_path: Path, monkeypatch) -> tuple[object, _Transport, ConfigStore]:
    """An agent state holding one gauge panel and one live-text panel."""
    store = ConfigStore(tmp_path / "data")
    state = api.AppState(store, port=8765)
    state.config.settings.native_stats = True
    state.config.settings.allow_lan = True
    gauge = Panel(
        layers=[Layer.metric_layer("ram_percent", widget="gauge", x=20, y=20, w=80, h=80)]
    )
    text = Panel(
        layers=[Layer.metric_layer("cpu_temp", widget="number", x=10, y=10, w=60, h=16)]
    )
    state.applied_theme.panels = [gauge, text]
    state.collector = _Collector()
    transport = _Transport()
    state.transport = lambda: transport  # type: ignore[method-assign]
    monkeypatch.setattr(api, "_lan_ip", lambda: "192.168.0.10")
    return state, transport, store


def test_partial_setup_keeps_the_other_native_panels(tmp_path: Path, monkeypatch) -> None:
    """Applying one panel must not stop the text updates of the others."""
    state, _transport, _store = _native_state(tmp_path, monkeypatch)
    state.applied_theme.panels.append(
        Panel(
            layers=[
                Layer.metric_layer(
                    "gpu_temp", widget="number", x=10, y=10, w=60, h=16
                )
            ]
        )
    )
    assert api._setup_native(state, state.applied_theme, [0, 1, 2]) is True
    other = state.native_layouts[2]

    assert api._setup_native(state, state.applied_theme, [0]) is True

    assert set(state.native_layouts) == {0, 1, 2}
    assert state.native_layouts[2] == other


def test_fresh_live_text_panel_needs_no_artwork_refresh(
    tmp_path: Path, monkeypatch
) -> None:
    """A temperature-only panel must not reload its hosted picture at all."""
    state, _transport, _store = _native_state(tmp_path, monkeypatch)
    # Panel 1 is a temperature number, so only its safety timer applies.
    assert api._setup_native(state, state.applied_theme, [1]) is True
    assert api._native_refresh_panels(state) == []


def test_update_native_sends_every_live_value_on_each_push(
    tmp_path: Path, monkeypatch
) -> None:
    """A gauge value and a temperature are both refreshed on every text push."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    assert api._setup_native(state, state.applied_theme, [0, 1]) is True
    transport.calls.clear()

    assert api._update_native(state) is True
    sent = {call["panel"]: call["items"] for call in transport.calls}
    assert sent == {0: ["30%"], 1: ["44"]}

    transport.calls.clear()
    state.collector.value = 60.0
    state.collector.temp = 55.0
    assert api._update_native(state) is True
    sent = {call["panel"]: call["items"] for call in transport.calls}
    assert sent == {0: ["60%"], 1: ["55"]}


def test_background_refresh_redraws_a_gauge(tmp_path: Path, monkeypatch) -> None:
    """A gauge is pixels in the hosted background, so it must be re-rendered
    when the sensor moves instead of freezing at the last Apply."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    assert api._setup_native(state, state.applied_theme, [0, 1]) is True
    first = state.native_layouts[0].background_name

    state.collector.value = 90.0
    assert api._refresh_native_background(state) is True

    assert state.native_layouts[0].background_name != first
    assert set(state.native_layouts) == {0, 1}
    assert transport.calls[-1]["panel"] == 0
    assert transport.calls[-1]["new_flag"] is True


def test_unchanged_artwork_is_not_reuploaded(tmp_path: Path, monkeypatch) -> None:
    """Identical pixels must not make the panel reload for nothing."""
    state, transport, store = _native_state(tmp_path, monkeypatch)
    assert api._setup_native(state, state.applied_theme, [0, 1]) is True
    name = state.native_layouts[0].background_name
    sent = len(transport.calls)

    assert api._refresh_native_background(state) is True

    assert len(transport.calls) == sent
    assert state.native_layouts[0].background_name == name
    # The background the device is showing must still be served.
    assert store.media_path(name).exists()


def test_unchanged_artwork_is_reinstalled_periodically(
    tmp_path: Path, monkeypatch
) -> None:
    """A Gate that rebooted without reporting an error must not stay blank:
    unchanged pixels are re-installed every ten minutes anyway."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    # A graph has no live item that would prove the device is alive.
    state.applied_theme.panels[0] = Panel(
        layers=[Layer.metric_layer("ram_percent", widget="line")]
    )
    assert api._setup_native(state, state.applied_theme, [0, 1]) is True
    name = state.native_layouts[0].background_name
    sent = len(transport.calls)

    state.native_layouts[0] = replace(
        state.native_layouts[0],
        installed_at=time.monotonic() - api.NATIVE_REINSTALL_SECONDS - 1,
    )
    assert api._refresh_native_background(state) is True

    assert len(transport.calls) > sent
    assert state.native_layouts[0].background_name != name


def test_failed_pushes_do_not_rebuild_the_artwork_in_a_hurry(
    tmp_path: Path, monkeypatch
) -> None:
    """A dropped request is a hiccup, not a reboot: rebuilding the panel for it
    would flash the Gate's Loading screen for nothing.  A sustained streak does
    rebuild, but slowly enough that a broken panel cannot flash in a loop."""
    state, _transport, _store = _native_state(tmp_path, monkeypatch)
    assert state.native_failures == 0
    for _ in range(5):
        assert api._note_native_failure(state) is False

    # A streak that lasts long enough counts as a reboot.
    state.native_failure_since = time.monotonic() - api.NATIVE_FAILURE_SECONDS - 1
    assert api._note_native_failure(state) is True
    assert state.native_failures == 0

    # The next rebuild waits out the cooldown instead of flashing every tick.
    for _ in range(5):
        state.native_failure_since = time.monotonic() - api.NATIVE_FAILURE_SECONDS - 1
        assert api._note_native_failure(state) is False


def test_zero_artwork_refresh_disables_periodic_reinstall(
    tmp_path: Path, monkeypatch
) -> None:
    """With the timer off, nothing is re-sent behind the user's back."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    assert api._setup_native(state, state.applied_theme, [0]) is True
    state.config.settings.artwork_refresh = 0
    state.native_layouts[0] = replace(
        state.native_layouts[0],
        installed_at=time.monotonic() - api.NATIVE_REINSTALL_SECONDS - 1,
    )
    sent = len(transport.calls)

    assert api._setup_native(state, state.applied_theme, [0]) is True
    assert len(transport.calls) == sent


def test_live_text_panel_is_reinstalled_periodically(
    tmp_path: Path, monkeypatch
) -> None:
    """A text push proves the items were accepted, not that the hosted
    background survived a silent reboot; unchanged artwork is re-installed."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    state.applied_theme.panels[0] = Panel(
        layers=[
            Layer.metric_layer("ram_percent", widget="number", x=10, y=10, w=40, h=16)
        ]
    )
    assert api._setup_native(state, state.applied_theme, [0]) is True
    name = state.native_layouts[0].background_name
    state.native_layouts[0] = replace(
        state.native_layouts[0],
        installed_at=time.monotonic() - api.NATIVE_REINSTALL_SECONDS - 1,
    )
    sent = len(transport.calls)

    # A number-only panel has no baked shapes, but its safety timer still runs,
    # independently of the artwork interval.
    assert api._native_refresh_panels(state) == []
    assert api._native_safety_panels(state) == [0]
    assert api._setup_native(state, state.applied_theme, [0]) is True
    assert len(transport.calls) > sent
    assert state.native_layouts[0].background_name != name

    # Right after the re-install it is not due again.
    assert api._native_safety_panels(state) == []

    state.config.settings.artwork_refresh = 3600
    state.native_setup_at = time.monotonic() - 100
    state.native_layouts[0] = replace(
        state.native_layouts[0],
        installed_at=time.monotonic() - api.NATIVE_REINSTALL_SECONDS - 1,
    )
    assert api._native_safety_panels(state) == [0]
    assert api._native_background_due(state) is False


def test_failed_send_leaves_no_orphan_artwork(tmp_path: Path, monkeypatch) -> None:
    """The artwork written for a failed send must go, while the installed one
    keeps being served."""
    state, transport, store = _native_state(tmp_path, monkeypatch)
    assert api._setup_native(state, state.applied_theme, [0]) is True
    name = state.native_layouts[0].background_name
    state.collector.value = 90.0

    def boom(*args, **kwargs):
        raise DeviceError(DeviceErrorKind.NETWORK, "offline")

    transport.send_item_list = boom  # type: ignore[method-assign]
    assert api._setup_native(state, state.applied_theme, [0]) is False

    assert store.media_path(name).exists()
    assert [path.name for path in store.media_dir.glob("native-*.gif")] == [name]


def test_prune_keeps_only_the_installed_background(tmp_path: Path) -> None:
    """Old artwork may only be deleted once the device accepted a new one."""
    store = ConfigStore(tmp_path / "data")
    images = [Image.new("RGB", (16, 16), "red")]
    first = save_background(store, "theme-123456789", 2, images, [100])
    second = save_background(store, "theme-123456789", 2, images, [100])

    assert store.media_path(first).exists()

    prune_backgrounds(store, "theme-123456789", 2, second)

    assert store.media_path(second).exists()
    assert not store.media_path(first).exists()


def test_setup_items_adds_a_throwaway_first_item() -> None:
    """The device drops the first type-22 item when a background URL is present."""
    items = setup_items(_panel(), {"cpu_percent": 12.0}, datetime(2026, 1, 2, 3, 4))
    assert len(items) == 3
    assert items[0]["TextString"] == "."
    assert items[0]["TextId"] not in {item["TextId"] for item in items[1:]}
    assert items[1]["TextString"] == "12%"


def test_temperature_placeholder_uses_a_face_with_a_minus_glyph() -> None:
    """The Gate's temperature faces are digit-only; ``--`` needs the general
    face or the offline placeholder would draw nothing at all."""
    panel = Panel(
        layers=[Layer.metric_layer("cpu_temp", widget="number", x=8, y=8, w=48, h=16)]
    )
    missing = build_items(panel, {}, datetime(2026, 1, 2, 3, 4))
    assert missing[0]["TextString"] == "--"
    assert missing[0]["font"] == 80

    live = build_items(panel, {"cpu_temp": 46.0}, datetime(2026, 1, 2, 3, 4))
    assert live[0]["TextString"] == "46"
    assert live[0]["font"] in (526, 420, 448, 522)

    # A negative reading has a '-' too, so it must not use a digit face either.
    negative = build_items(panel, {"cpu_temp": -5.0}, datetime(2026, 1, 2, 3, 4))
    assert negative[0]["TextString"] == "-5"
    assert negative[0]["font"] == 80


def test_temperature_gauge_placeholder_uses_the_general_face() -> None:
    panel = Panel(
        layers=[Layer.metric_layer("gpu_temp", widget="gauge", x=16, y=16, w=96, h=96)]
    )
    items = build_items(panel, {}, datetime(2026, 1, 2, 3, 4))
    assert items[0]["TextString"] == "--"
    assert items[0]["font"] == 80


def test_setup_items_varies_the_throwaway_item() -> None:
    """A refresh must not send a byte-identical item list: a firmware that
    skips an unchanged list would keep showing the old background."""
    panel = _panel()
    first = setup_items(
        panel, {"cpu_percent": 12.0}, datetime(2026, 1, 2, 3, 4), variant="a1b2"
    )
    second = setup_items(
        panel, {"cpu_percent": 12.0}, datetime(2026, 1, 2, 3, 4), variant="c3d4"
    )
    assert first[0]["TextString"] == ".a1b2"
    assert second[0]["TextString"] == ".c3d4"
    assert first != second


def test_save_background_writes_an_animated_gif(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path / "data")
    frames = [
        Image.new("RGB", (128, 128), (200, 10, 10)),
        Image.new("RGB", (128, 128), (10, 10, 200)),
    ]
    name = save_background(store, "theme-123456789", 2, frames, [120, 180])
    path = store.media_path(name)
    with Image.open(path) as output:
        assert output.n_frames == 2
        assert output.info.get("duration") in (120, 180)