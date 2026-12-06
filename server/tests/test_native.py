"""Native item-list rendering tests (no hardware required)."""

from __future__ import annotations

import io
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from gate_studio import api
from gate_studio.render import widgets
from gate_studio.api import (
    _native_background_due,
    _native_refresh_panels,
    _refresh_native_background,
)
from gate_studio.config import ConfigStore
from gate_studio.device.errors import DeviceError, DeviceErrorKind
from gate_studio.models import MAX_NATIVE_ITEMS, SAFE_NATIVE_ITEMS, Layer, Panel
from gate_studio.native import (
    NativePanel,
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

    items = build_items(
        panel, {"cpu_percent": 12.0}, datetime(2026, 1, 2, 3, 4), marks=False
    )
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
    settings = SimpleNamespace(
        artwork_refresh=30,
        live_marks=False,
        native_stats=True,
        allow_lan=True,
        smooth_live=False
    )
    layout = NativePanel(
        panel=0,
        background_name="a.gif",
        installed_at=time.monotonic() - 301,
    )
    state = SimpleNamespace(
        native_layouts={0: layout},
        native_setup_at=time.monotonic() - 301,
        applied_theme=SimpleNamespace(panels=[panel]),
        paused_indices=lambda: set(),
        config=SimpleNamespace(settings=settings),
    )
    assert _native_background_due(state) is True  # type: ignore[arg-type]

    state.native_layouts[0] = replace(layout, installed_at=time.monotonic() - 5)
    assert _native_background_due(state) is False  # type: ignore[arg-type]

    # A failed redraw leaves the previous layout live but resets the setup
    # clock; the panel's own age must still bring the redraw back on time.
    state.native_layouts[0] = replace(layout, installed_at=time.monotonic() - 61)
    state.native_setup_at = 0.0
    assert _native_background_due(state) is True  # type: ignore[arg-type]

    text_only = Panel(layers=[Layer.metric_layer("ram_percent", widget="number")])
    state.applied_theme = SimpleNamespace(panels=[text_only])
    assert _native_background_due(state) is False  # type: ignore[arg-type]

    # A temperature is a live item now, so it must not reload the artwork.
    temperature = Panel(layers=[Layer.metric_layer("cpu_temp", widget="number")])
    state.applied_theme = SimpleNamespace(panels=[temperature])
    assert _native_background_due(state) is False  # type: ignore[arg-type]

    # The default is the live frame path: three seconds a push, not a plate
    # redraw, and the interval it carries is the frame cadence.
    assert api.AppSettings().smooth_live is True
    assert api.AppSettings().live_marks is False
    assert api.AppSettings().artwork_refresh == 3

    # Zero is only reachable with live chart marks: it must schedule nothing.
    settings.artwork_refresh = 0
    state.applied_theme = SimpleNamespace(panels=[panel])
    state.native_layouts[0] = layout
    assert _native_background_due(state) is False  # type: ignore[arg-type]


def test_background_refresh_ignores_paused_panels() -> None:
    """A Divoom-app pause must not be undone by the slow refresh."""
    gauge = Panel(layers=[Layer.metric_layer("ram_percent", widget="gauge")])
    state = SimpleNamespace(
        native_layouts={0: object(), 1: object()},
        native_setup_at=time.monotonic() - 301,
        applied_theme=SimpleNamespace(panels=[gauge, gauge]),
        paused_indices=lambda: {0},
        config=SimpleNamespace(
            settings=SimpleNamespace(
                artwork_refresh=30,
                live_marks=False,
                native_stats=True,
                allow_lan=True,
                smooth_live=False,
            )
        ),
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
        config=SimpleNamespace(
            settings=SimpleNamespace(
                artwork_refresh=30,
                live_marks=False,
                native_stats=True,
                allow_lan=True,
                smooth_live=False,
            )
        ),
    )

    def fake_setup(state, theme, panels, *, scheduled=False):
        assert panels == [0]
        # A timer redraw may resume text pushes early; anything else may not.
        assert scheduled is True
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
        config=SimpleNamespace(
            settings=SimpleNamespace(
                artwork_refresh=30,
                live_marks=False,
                native_stats=True,
                allow_lan=True,
                smooth_live=False,
            )
        ),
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
    items = setup_items(panel, {}, datetime(2026, 1, 2, 3, 4), marks=False)
    assert len(items) == 2
    assert items[0]["TextString"] == "."
    assert items[1]["TextString"] == "--"


def test_chart_only_panel_sends_blanks_instead_of_nothing() -> None:
    """A line with no history still sends its (invisible) slots, so the phone
    cannot keep old dashes forever after an empty update."""
    panel = Panel(
        layers=[Layer.metric_layer("cpu_percent", widget="line", w=40, h=30)]
    )
    items = build_items(panel, {"cpu_percent": 5.0}, datetime.now())
    assert len(items) == 7  # ceil(40 px / 6 px per dash)
    assert all(item["TextString"] == " " for item in items)


class _Collector:
    """Minimal sensor stand-in so a refresh can change what the gauge shows."""

    value = 30.0
    temp = 44.0

    def snapshot(self) -> dict[str, float]:
        return {"ram_percent": self.value, "cpu_temp": self.temp}

    def history_window(self, seconds: float) -> dict[str, list]:
        now = time.time()
        return {
            "ram_percent": [
                (now - 8 + index, 20.0 + index * 2) for index in range(8)
            ],
            "cpu_temp": [
                (now - 8 + index, 40.0 + index) for index in range(8)
            ],
        }


class _Transport:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.plays: list[tuple[int, str]] = []
        self.clears: list[int] = []
        self.events: list[tuple[str, int]] = []
        self.frames: list[tuple[int, int, int]] = []
        self.jpegs: list[bytes] = []

    def play_gif(self, panel, url):
        self.plays.append((panel, url))
        self.events.append(("play", panel))

    def send_frame(self, payload, panels, pic_id, timeout=None):
        self.frames.append((panels[0], len(payload), pic_id))
        self.jpegs.append(payload)
        self.events.append(("frame", panels[0]))
        return {"error_code": 0}

    def clear_text(self, panel):
        self.clears.append(panel)
        self.events.append(("clear", panel))

    def close(self) -> None:
        pass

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
    # These tests exercise the native item/mark path; the app defaults to the
    # full-panel GIF mode.
    state.config.settings.smooth_live = False
    state.config.settings.live_marks = True
    state.config.settings.artwork_refresh = 60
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


def test_static_plate_installs_without_history(tmp_path: Path, monkeypatch) -> None:
    """A chart plate no longer waits for samples or animates.

    An animated GIF background plus native text is the combination that can
    leave a Times Gate stuck on Loading; one static frame is the reliable
    hybrid.  The graph is baked at install and Apply rebuilds it.
    """
    state, transport, store = _native_state(tmp_path, monkeypatch)
    state.config.settings.live_marks = False
    monkeypatch.setattr(state.collector, "history_window", lambda seconds: {})

    assert api._setup_native(state, state.applied_theme, [0]) is True

    assert state.last_error is None
    assert transport.calls
    assert transport.clears == [0]
    layout = state.native_layouts[0]
    with Image.open(store.media_path(layout.background_name)) as plate:
        assert plate.n_frames == 1


def test_line_plate_waits_for_enough_samples(tmp_path: Path, monkeypatch) -> None:
    """A baked line needs a few samples; installing a blank graph would mean a
    second Loading flash when it is replaced."""
    state, transport, store = _native_state(tmp_path, monkeypatch)
    state.config.settings.live_marks = False
    state.applied_theme.panels[0] = Panel(
        layers=[
            Layer.metric_layer(
                "cpu_percent", widget="line", x=4, y=4, w=64, h=32, history_minutes=10
            )
        ]
    )
    monkeypatch.setattr(state.collector, "history_window", lambda seconds: {})

    assert api._setup_native(state, state.applied_theme, [0]) is False
    assert transport.calls == []
    assert 0 not in state.native_layouts

    now = time.time()
    samples = [(now - 14 + index * 2, float(20 + index)) for index in range(8)]
    monkeypatch.setattr(
        state.collector, "history_window", lambda seconds: {"cpu_percent": samples}
    )
    assert api._setup_native(state, state.applied_theme, [0]) is True
    assert transport.calls
    layout = state.native_layouts[0]
    with Image.open(store.media_path(layout.background_name)) as plate:
        assert plate.n_frames == 1


def test_skipped_line_panel_keeps_its_existing_layout(tmp_path: Path, monkeypatch) -> None:
    """A history wait must not drop the layout that is already live."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    state.config.settings.live_marks = False
    state.applied_theme.panels[0] = Panel(
        layers=[Layer.metric_layer("cpu_percent", widget="line", x=4, y=4, w=64, h=32)]
    )
    old = api.NativePanel(
        panel=0,
        background_name="old.gif",
        digest="old",
        installed_at=time.monotonic(),
    )
    state.native_layouts[0] = old
    monkeypatch.setattr(state.collector, "history_window", lambda seconds: {})

    assert api._setup_native(state, state.applied_theme, [0]) is True
    assert state.native_layouts[0] == old
    assert 0 in state.native_stale
    assert 0 not in state.native_pending
    assert transport.calls == []


def test_line_plate_installs_after_the_wait_timeout(tmp_path: Path, monkeypatch) -> None:
    """A missing sensor must eventually get a plate and live text, not freeze."""
    state, transport, store = _native_state(tmp_path, monkeypatch)
    state.config.settings.live_marks = False
    state.applied_theme.panels[0] = Panel(
        layers=[Layer.metric_layer("cpu_percent", widget="line", x=4, y=4, w=64, h=32)]
    )
    monkeypatch.setattr(state.collector, "history_window", lambda seconds: {})
    state.line_wait_since[0] = time.monotonic() - api.CHART_LINE_WAIT_SECONDS - 1

    assert api._setup_native(state, state.applied_theme, [0]) is True
    assert transport.calls
    layout = state.native_layouts[0]
    with Image.open(store.media_path(layout.background_name)) as plate:
        assert plate.n_frames == 1


def test_live_marks_install_a_line_plate_without_history(
    tmp_path: Path, monkeypatch
) -> None:
    """With live marks the plate has no series to wait for, so a chart panel
    installs immediately and its dashes move on the first text push."""
    state, transport, store = _native_state(tmp_path, monkeypatch)
    state.config.settings.live_marks = True
    state.applied_theme.panels[0] = Panel(
        layers=[
            Layer.metric_layer(
                "cpu_percent", widget="line", x=4, y=4, w=54, h=32
            )
        ]
    )
    monkeypatch.setattr(state.collector, "history_window", lambda seconds: {})

    assert api._setup_native(state, state.applied_theme, [0]) is True
    assert transport.calls
    assert 0 in state.native_layouts
    assert 0 not in state.native_pending
    assert state.line_wait_since == {}
    layout = state.native_layouts[0]
    with Image.open(store.media_path(layout.background_name)) as plate:
        assert plate.n_frames == 1


def test_new_plate_defers_the_next_push(tmp_path: Path, monkeypatch) -> None:
    """Give the Gate time to fetch a new plate before its first item push."""
    state, _transport, _store = _native_state(tmp_path, monkeypatch)
    state._next_push = 0.0
    before = time.monotonic()

    assert api._setup_native(state, state.applied_theme, [0]) is True
    assert state._next_push >= before + 5.0

    # A later setup that keeps the installed pixels must not add a delay.
    state._next_push = 0.0
    assert api._setup_native(state, state.applied_theme, [0]) is True
    assert state._next_push == 0.0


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
    # The gauge value and its live marker both travel on every push.
    assert sent == {0: ["30%", "-"], 1: ["44"]}

    transport.calls.clear()
    state.collector.value = 60.0
    state.collector.temp = 55.0
    assert api._update_native(state) is True
    sent = {call["panel"]: call["items"] for call in transport.calls}
    assert sent == {0: ["60%", "-"], 1: ["55"]}


def test_update_native_sends_moving_line_marks(
    tmp_path: Path, monkeypatch
) -> None:
    """Every live push carries the line's dashes, not just the baked track."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    state.config.settings.live_marks = True
    state.applied_theme.panels[0] = Panel(
        layers=[
            Layer.metric_layer(
                "cpu_percent", widget="line", x=0, y=0, w=54, h=32
            )
        ]
    )
    state.native_layouts[0] = api.NativePanel(panel=0, background_name="native.gif")
    now = time.time()
    monkeypatch.setattr(
        state.collector,
        "history_window",
        lambda seconds: {
            "cpu_percent": [
                (now - 60 + index, 20.0 + index) for index in range(12)
            ]
        },
    )
    transport.calls.clear()

    assert api._update_native(state) is True

    assert transport.calls[0]["panel"] == 0
    rows = transport.calls[0]["items"]
    # One item per row of the area; each row is a string of solid cells, so
    # nine items carry the fill instead of nine isolated points.
    assert len(rows) == 9
    assert any("#" in row for row in rows)


def test_live_gauge_sends_its_value_and_marker() -> None:
    """A gauge's ring is a baked track; its value and marker are live items,
    so the number and the pointer cannot disagree."""
    layer = Layer.metric_layer("ram_percent", widget="gauge", x=20, y=20, w=80, h=80)
    items = build_items(Panel(layers=[layer]), {"ram_percent": 50}, datetime.now())
    assert [item["TextString"] for item in items] == ["50%", "-"]


def test_live_line_rows_follow_the_chart_width() -> None:
    """A wide chart sends the maximum twelve rows, each as long as it fits."""
    layer = Layer.metric_layer("cpu_percent", widget="line", x=0, y=0, w=100, h=40)
    now = datetime.now()
    history = {
        "cpu_percent": [
            (now.timestamp() + index, float(10 + index)) for index in range(40)
        ]
    }
    items = build_items(
        Panel(layers=[layer]), {"cpu_percent": 50}, now, history=history
    )
    assert len(items) == 12
    # 5 px cells, capped at 18 across, so a 100 px chart fills 18 of them.
    assert max(len(str(item["TextString"])) for item in items) == 18
    assert all(int(item["TextWidth"]) <= 128 for item in items)
    assert all(item["font"] == 80 for item in items)


def test_a_flat_line_fills_the_chart_below_it() -> None:
    """The area model's whole point: a flat series fills every cell under it,
    where a row of separate marks would leave gaps that read as characters."""
    layer = Layer.metric_layer(
        "cpu_percent", widget="line", x=0, y=0, w=54, h=32
    )
    now = datetime.now()
    history = {
        "cpu_percent": [
            (now.timestamp() - 60 + index, 30.0) for index in range(24)
        ]
    }
    items = build_items(
        Panel(layers=[layer]), {"cpu_percent": 30}, now, history=history
    )
    rows = [str(item["TextString"]) for item in items]
    # 54 px at the 5 px cell pitch is ten cells.  30% sits two rows up from the
    # baseline, so the bottom rows are solid and the top ones are empty, and
    # nothing in between a filled row and the baseline may be blank.
    assert rows[-1] == "##########"
    filled = [row == "##########" for row in rows]
    assert filled == [False] * 6 + [True] * 3
    # The grid is centred inside the chart, not half a cell outside it.
    assert all(
        item["x"] == layer.x + (layer.w - 10 * widgets.LINE_CELL) // 2
        for item in items
    )


def test_line_rows_span_the_full_chart_width() -> None:
    """The newest sample must land in the last column instead of piling into
    it: the columns cover the whole chart, not just the first cols*7 pixels."""
    layer = Layer.metric_layer("cpu_percent", widget="line", x=0, y=0, w=54, h=32)
    rows = widgets.line_rows(layer, [(0, 0), (53, 0)], 9)
    assert all(text == "##########" for _x, _y, text in rows)
    diagonal = widgets.line_rows(layer, [(0, 0), (53, 31)], 9)
    # A diagonal is an area, not a stroke: every column runs from its level
    # down to the baseline, so each row is at least as wide as the one above.
    widths = [text.count("#") for _x, _y, text in diagonal]
    assert widths == sorted(widths)
    assert 0 < widths[0] < widths[-1] == 10
    for col in range(10):
        filled = [
            index
            for index, (_x, _y, text) in enumerate(diagonal)
            if text[col : col + 1] == "#"
        ]
        assert filled and filled == list(range(filled[0], 9))


def test_live_line_marks_move_with_the_history() -> None:
    """Two histories must put the dashes at different heights."""
    layer = Layer.metric_layer(
        "cpu_percent", widget="line", x=0, y=0, w=54, h=32
    )
    panel = Panel(layers=[layer])
    now = datetime.now()

    def rows(values: list[float]) -> list[str]:
        history = {
            "cpu_percent": [
                (now.timestamp() - 60 + index, value)
                for index, value in enumerate(values)
            ]
        }
        items = build_items(
            panel, {"cpu_percent": values[-1]}, now, history=history
        )
        return [str(item["TextString"]) for item in items]

    rising = rows([20.0 + index for index in range(24)])
    falling = rows([40.0 - index for index in range(24)])
    assert rising != falling


def test_live_line_rows_leave_a_hole_for_a_gap() -> None:
    """An outage must not be bridged, even inside a single row of dashes."""
    layer = Layer.metric_layer(
        "cpu_percent", widget="line", x=0, y=0, w=54, h=32
    )
    now = datetime.now()
    history = {
        "cpu_percent": [
            (now.timestamp() - 80 + index, None if 30 <= index < 50 else 30.0)
            for index in range(80)
        ]
    }
    items = build_items(
        Panel(layers=[layer]), {"cpu_percent": 30}, now, history=history
    )
    rows = [str(item["TextString"]) for item in items]
    # A hole in the middle of a row is a gap the line must not bridge; a single
    # missing sample is narrower than one cell, so the outage here is long.
    assert any("#" in row and " " in row[row.find("#") :] for row in rows)
    assert any("#" in row for row in rows)


def test_live_bar_fill_is_a_text_run() -> None:
    """A bar's track is baked; its fill moves as a run of # cells."""
    layer = Layer.metric_layer("ram_percent", widget="bar", x=0, y=0, w=40, h=20)
    items = build_items(Panel(layers=[layer]), {"ram_percent": 100}, datetime.now())
    fills = [item for item in items if str(item["TextString"]).startswith("#")]
    assert fills and fills[0]["TextString"] == "#" * 8
    assert fills[0]["font"] == 80
    assert fills[0]["TextWidth"] == 8 * 5
    assert fills[0]["color"] == layer.color


def test_live_gauge_marker_follows_the_value() -> None:
    """The baked ring is a track; the marker is the live value on it."""
    layer = Layer.metric_layer("ram_percent", widget="gauge", x=0, y=0, w=28, h=26)
    low = build_items(
        Panel(layers=[layer]), {"ram_percent": 10}, datetime.now()
    )
    high = build_items(
        Panel(layers=[layer]), {"ram_percent": 90}, datetime.now()
    )
    low_mark = next(item for item in low if item["TextString"] == "-")
    high_mark = next(item for item in high if item["TextString"] == "-")
    assert (low_mark["x"], low_mark["y"]) != (high_mark["x"], high_mark["y"])


def test_line_marks_can_be_turned_off() -> None:
    """Without live marks the graph is left to the baked artwork."""
    layer = Layer.metric_layer("cpu_percent", widget="line", x=0, y=0, w=100, h=40)
    items = build_items(
        Panel(layers=[layer]), {"cpu_percent": 50}, datetime.now(), marks=False
    )
    assert items == []


def test_live_line_without_history_keeps_its_slots() -> None:
    """An empty line still sends blanks, so old dashes are cleared instead of
    freezing because the item list would otherwise be empty."""
    layer = Layer.metric_layer("cpu_percent", widget="line", x=0, y=0, w=100, h=40)
    items = build_items(Panel(layers=[layer]), {"cpu_percent": 50}, datetime.now())
    assert len(items) == 12
    assert all(item["TextString"] == " " for item in items)


def test_setup_items_reserve_the_throwaway_slot() -> None:
    """A crowded panel stops at the safe ceiling, with the dummy first.

    The Gate rebooted at 39 items, so a panel with far more layers than fit
    keeps its first values and gives up the rest instead of reaching 39.
    """
    layers = [
        Layer.metric_layer("cpu_temp", x=0, y=0, w=8, h=4) for _ in range(38)
    ]
    layers.append(
        Layer.metric_layer("ram_percent", widget="gauge", x=20, y=40, w=60, h=60)
    )
    panel = Panel(layers=layers)
    items = setup_items(
        panel, {"cpu_temp": 30, "ram_percent": 90}, datetime.now()
    )
    assert len(items) == SAFE_NATIVE_ITEMS
    assert len(items) < MAX_NATIVE_ITEMS
    assert str(items[0]["TextString"]).startswith(".")
    assert len({item["TextId"] for item in items}) == len(items)


def test_a_real_stats_panel_stays_inside_the_item_ceiling() -> None:
    """The default theme's stats panel must stay at 27 items.

    The Gate stopped answering and rebooted with 33- and 39-item lists, so
    this is the guard for the default live-mark path: two graphs, four values
    and two gauges.
    """
    layers = [
        Layer.metric_layer("cpu_percent", widget="line", x=7, y=20, w=54, h=32),
        Layer.metric_layer("gpu_percent", widget="line", x=67, y=20, w=54, h=32),
        Layer.metric_layer("ram_percent", widget="number", x=0, y=90, w=40, h=14),
        Layer.metric_layer("vram_percent", widget="number", x=60, y=90, w=40, h=14),
        Layer.metric_layer("cpu_temp", widget="number", x=0, y=104, w=40, h=14),
        Layer.metric_layer("gpu_temp", widget="number", x=60, y=104, w=40, h=14),
        Layer.metric_layer("ram_percent", widget="gauge", x=10, y=64, w=20, h=20),
        Layer.metric_layer("vram_percent", widget="gauge", x=80, y=64, w=20, h=20),
    ]
    values = {
        "cpu_percent": 40.0,
        "gpu_percent": 20.0,
        "ram_percent": 60.0,
        "vram_percent": 30.0,
        "cpu_temp": 50.0,
        "gpu_temp": 45.0,
    }
    items = build_items(Panel(layers=layers), values, datetime.now(), marks=True)
    # The real stats panel is these eight layers plus its clock items, which
    # the app packs to 27; the Gate rebooted at 33, so the ceiling is ~30.
    assert len(items) == 26
    assert len({item["TextId"] for item in items}) == len(items)

    # Widening both graphs must not push the list over that ceiling: the
    # marks share what is left after the values instead of each taking the
    # per-chart maximum.
    wide = [
        layer.model_copy(update={"w": 100}) if layer.widget == "line" else layer
        for layer in layers
    ]
    wide_items = build_items(Panel(layers=wide), values, datetime.now(), marks=True)
    # Nine slots per chart, exactly as on the 54 px panel: the budget wins.
    assert len(wide_items) == 26
    assert len(wide_items) <= 27


def test_live_marks_fit_the_item_budget() -> None:
    """Mark items may never push the list past the device's 39-item limit."""
    layers = [
        Layer.metric_layer("cpu_temp", x=0, y=0, w=8, h=4) for _ in range(38)
    ]
    layers.append(
        Layer.metric_layer("ram_percent", widget="gauge", x=20, y=40, w=60, h=60)
    )
    items = build_items(
        Panel(layers=layers), {"cpu_temp": 30, "ram_percent": 90}, datetime.now()
    )
    assert len(items) <= MAX_NATIVE_ITEMS


def test_smooth_gauge_redraws_when_live_marks_are_off(
    tmp_path: Path, monkeypatch
) -> None:
    """With live marks off, the gauge is pixels and must be re-rendered when
    the sensor moves instead of freezing at the last Apply."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    state.config.settings.live_marks = False
    assert api._setup_native(state, state.applied_theme, [0, 1]) is True
    first = state.native_layouts[0].background_name

    state.collector.value = 90.0
    assert api._refresh_native_background(state) is True

    assert state.native_layouts[0].background_name != first
    assert set(state.native_layouts) == {0, 1}
    assert transport.calls[-1]["panel"] == 0
    assert transport.calls[-1]["new_flag"] is True


def test_live_marks_require_native_and_lan(tmp_path: Path, monkeypatch) -> None:
    """Marks are a native-mode feature; a JPEG fallback keeps smooth charts."""
    state, _transport, _store = _native_state(tmp_path, monkeypatch)
    state.config.settings.smooth_live = False
    state.config.settings.live_marks = True
    assert api._live_marks_active(state) is True

    state.config.settings.native_stats = False
    assert api._live_marks_active(state) is False

    state.config.settings.native_stats = True
    state.config.settings.allow_lan = False
    assert api._live_marks_active(state) is False

    state.config.settings.allow_lan = True
    state.config.settings.live_marks = False
    assert api._live_marks_active(state) is False

    state.config.settings.live_marks = True
    state.config.settings.smooth_live = True
    assert api._live_marks_active(state) is False


def test_smooth_live_pushes_the_editors_pixels(tmp_path: Path, monkeypatch) -> None:
    """The default mode renders the editor's smooth panel and pushes it as one
    frame: no item list, no text marks, and the editor's own line and sweep."""
    state, transport, store = _native_state(tmp_path, monkeypatch)
    state.config.settings.smooth_live = True

    assert api._update_smooth(state, [0]) is True

    # The first frame clears any old text overlay once; the frame itself is a
    # picture the Gate paints in place, so there is no fetch and no item list.
    assert transport.calls == []
    assert transport.clears == [0]
    assert [panel for panel, _size, _pic in transport.frames] == [0]
    assert not list(store.media_dir.glob("live-0-*.gif"))
    image = Image.open(io.BytesIO(transport.jpegs[0])).convert("RGB")
    assert image.size == (128, 128)
    assert sum(
        count
        for count, color in image.getcolors(maxcolors=1 << 20) or []
        if color == (255, 255, 255)
    ) > 100  # the smooth gauge sweep, not one tiny dash

    # The frame's pixels are its identity: an unchanged panel is not rewritten.
    assert api._update_smooth(state, [0]) is True
    assert len(transport.frames) == 1
    assert transport.clears == [0]


def test_smooth_safety_reclear_after_a_minute(
    tmp_path: Path, monkeypatch
) -> None:
    """A stale item list can take a screen back, so the overlay is cleared again
    on a slow safety interval."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    state.config.settings.smooth_live = True
    assert api._update_smooth(state, [0]) is True
    state.smooth_cleared_at[0] -= api.SMOOTH_CLEAR_EVERY + 1.0
    assert api._update_smooth(state, [0]) is True
    assert transport.clears == [0, 0]
    # A clear can drop the panel to its own face, so the frame has to follow
    # the clear in the same pass rather than wait for a pixel to change.
    assert len(transport.frames) == 2


def test_resuming_after_an_offline_hold_repaints_the_panel(
    tmp_path: Path, monkeypatch
) -> None:
    """The device shows the "--" picture after an offline push, so the next
    live pass must paint even if the readings are unchanged."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    state.config.settings.smooth_live = True
    assert api._update_smooth(state, [0]) is True
    assert state.smooth_hashes

    state.config.device.host = "192.168.0.10"
    monkeypatch.setattr(
        state, "_offline_transport", lambda timeout=2.5: transport
    )
    assert state.show_pc_offline(hold=0.0) is True
    assert 0 not in state.smooth_hashes

    state.resume_metrics()
    assert state.smooth_hashes == {}
    assert state.smooth_due == 0.0
    state.smooth_hashes[0] = b"gone"
    state.resume_metrics()
    assert state.smooth_hashes == {}
    assert api._update_smooth(state, [0]) is True
    assert 0 in state.smooth_hashes


def test_smooth_live_requires_native_stats(tmp_path: Path, monkeypatch) -> None:
    """Turning Native sensor updates off must stop the frame path too."""
    state, transport, store = _native_state(tmp_path, monkeypatch)
    state.config.settings.smooth_live = True
    state.config.settings.native_stats = False

    assert api._update_smooth(state, [0]) is False
    assert transport.calls == []
    assert transport.frames == []
    assert not list(store.media_dir.glob("live-0-*.gif"))


def test_resuming_a_paused_panel_repushes_its_frame(
    tmp_path: Path, monkeypatch
) -> None:
    """The Divoom app can replace a screen while it is paused; after resume the
    next frame must clear the overlay again and repaint from scratch."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    state.config.settings.smooth_live = True
    assert api._update_smooth(state, [0]) is True
    assert 0 in state.smooth_cleared_at

    state.pause_panels([0], "external", "Divoom app changed it")
    state.resume_panels([0])
    assert 0 not in state.smooth_cleared_at

    assert api._update_smooth(state, [0]) is True
    assert transport.calls == []
    assert transport.clears == [0, 0]
    assert len(transport.frames) == 2


def test_device_reset_forgets_the_smooth_setup(tmp_path: Path, monkeypatch) -> None:
    """A reconnect or a different device must repaint the whole frame."""
    state, _transport, _store = _native_state(tmp_path, monkeypatch)
    state.config.settings.smooth_live = True
    assert api._update_smooth(state, [0]) is True
    assert 0 in state.smooth_cleared_at

    state.note_device_offline()
    assert state.smooth_cleared_at == {}
    assert state.smooth_hashes == {}
    state.smooth_cleared_at[0] = time.time()
    state.apply_config(state.config)
    assert state.smooth_cleared_at == {}


def test_raster_background_keeps_smooth_line_without_native_mode(
    tmp_path: Path, monkeypatch
) -> None:
    """Without native items the hosted picture must keep the smooth line, not
    switch to a bare track with the series left to text marks."""
    state, _transport, _store = _native_state(tmp_path, monkeypatch)
    state.config.settings.live_marks = True
    state.config.settings.native_stats = False
    state.applied_theme.panels[0] = Panel(
        layers=[
            Layer.metric_layer(
                "cpu_percent",
                widget="line",
                x=0,
                y=0,
                w=64,
                h=32,
                color="#FFFFFF",
                track_color="#404040",
            )
        ]
    )
    now = time.time()
    monkeypatch.setattr(
        state.collector,
        "history_window",
        lambda seconds: {"cpu_percent": [(now - 30, 10.0), (now, 90.0)]},
    )

    def white(image: Image.Image) -> int:
        return sum(
            count
            for count, color in image.getcolors(maxcolors=1 << 20) or []
            if color == (255, 255, 255)
        )

    smooth = api._render_theme_frames(
        state, state.applied_theme, static_only=True
    )[0][0][0]
    assert white(smooth) > 10

    state.config.settings.native_stats = True
    tracks = api._render_theme_frames(
        state, state.applied_theme, static_only=True
    )[0][0][0]
    assert white(tracks) == 0


def test_live_gauge_never_reloads_its_artwork(tmp_path: Path, monkeypatch) -> None:
    """A gauge's track is baked, but a normal push never uploads a new picture;
    its value and marker are live, and only a re-fetch/Apply rebuilds the track."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    state.config.settings.live_marks = True
    assert api._setup_native(state, state.applied_theme, [0, 1]) is True
    first = state.native_layouts[0].background_name
    transport.calls.clear()

    state.collector.value = 90.0
    assert api._refresh_native_background(state) is False
    assert api._native_refresh_panels(state) == []

    assert state.native_layouts[0].background_name == first
    assert transport.calls == []


def test_refetched_plate_reinstalls_once(tmp_path: Path, monkeypatch) -> None:
    """A later fetch of the installed plate means the Gate may have lost its
    item layout; drop it so the push loop installs it once more."""
    state, _transport, _store = _native_state(tmp_path, monkeypatch)
    now = time.time()
    state.native_layouts[0] = NativePanel(
        panel=0, background_name="plate.gif", installed_wall=now - 100
    )
    state.native_post_install_fetches[0] = 2
    state.native_last_fetch_by_panel[0] = {"name": "plate.gif", "at": now - 10}

    assert api._recover_refetched(state) == [0]
    assert 0 not in state.native_layouts
    assert state.native_recoveries == 1


def test_a_fresh_plates_first_fetch_is_not_a_refetch(
    tmp_path: Path, monkeypatch
) -> None:
    """The normal download just after install must not trigger a reload."""
    state, _transport, _store = _native_state(tmp_path, monkeypatch)
    now = time.time()
    state.native_layouts[0] = NativePanel(
        panel=0, background_name="new.gif", installed_wall=now
    )
    state.native_post_install_fetches[0] = 1
    state.native_last_fetch_by_panel[0] = {"name": "new.gif", "at": now + 5}
    assert api._recover_refetched(state) == []
    assert 0 in state.native_layouts


def test_refetch_recovery_is_rate_limited(tmp_path: Path, monkeypatch) -> None:
    """A Gate that re-fetches periodically cannot cause a Loading loop."""
    state, _transport, _store = _native_state(tmp_path, monkeypatch)
    now = time.time()
    state.native_recovered_at[0] = now
    state.native_layouts[0] = NativePanel(
        panel=0, background_name="plate.gif", installed_wall=now - 100
    )
    state.native_post_install_fetches[0] = 2
    assert api._recover_refetched(state) == []
    assert 0 in state.native_layouts


def test_refetch_backoff_grows_after_recovery(
    tmp_path: Path, monkeypatch
) -> None:
    """A second re-fetch waits twice as long before another re-install."""
    state, _transport, _store = _native_state(tmp_path, monkeypatch)
    now = time.time()
    state.native_layouts[0] = NativePanel(
        panel=0, background_name="plate.gif", installed_wall=now - 100
    )
    state.native_post_install_fetches[0] = 2
    assert api._recover_refetched(state) == [0]
    assert state.native_recovery_backoff[0] == 600.0

    state.native_layouts[0] = NativePanel(
        panel=0, background_name="new.gif", installed_wall=now
    )
    state.native_post_install_fetches[0] = 2
    state.native_recovered_at[0] = now - 301
    assert api._recover_refetched(state) == []
    state.native_recovered_at[0] = now - 601
    assert api._recover_refetched(state) == [0]


def test_unchanged_artwork_is_not_reuploaded(tmp_path: Path, monkeypatch) -> None:
    """Identical pixels must not make the panel reload for nothing."""
    state, transport, store = _native_state(tmp_path, monkeypatch)
    state.config.settings.live_marks = False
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
    state.config.settings.live_marks = False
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
    state.config.settings.live_marks = False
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
    state.config.settings.live_marks = False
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


def test_unchanged_plate_restarts_the_redraw_timer(tmp_path: Path, monkeypatch) -> None:
    """A flat line must not starve the live values.

    An identical plate used to be kept without moving any clock, so the redraw
    stayed due on every tick and the text updates never ran.
    """
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    state.config.settings.live_marks = False
    state.config.settings.artwork_refresh = 60
    assert api._setup_native(state, state.applied_theme, [0]) is True
    layout = state.native_layouts[0]
    old = time.monotonic() - 61
    state.native_layouts[0] = replace(
        layout, redraw_at=old, installed_at=old
    )
    assert api._native_background_due(state) is True  # type: ignore[arg-type]
    sent = len(transport.calls)

    assert api._setup_native(state, state.applied_theme, [0]) is True

    # Identical pixels: no new plate is uploaded, but the timer restarts so the
    # next tick sends values instead of retrying this no-op redraw.
    assert len(transport.calls) == sent
    assert state.native_layouts[0].background_name == layout.background_name
    assert state.native_layouts[0].redraw_at > old
    assert api._native_background_due(state) is False  # type: ignore[arg-type]


def test_failed_redraw_waits_out_the_interval(tmp_path: Path, monkeypatch) -> None:
    """An unreachable Gate must not be re-rendered and rewritten every tick."""
    state, transport, _store = _native_state(tmp_path, monkeypatch)
    state.config.settings.live_marks = False
    state.config.settings.artwork_refresh = 60
    assert api._setup_native(state, state.applied_theme, [0]) is True
    name = state.native_layouts[0].background_name
    old = time.monotonic() - 61
    state.native_layouts[0] = replace(
        state.native_layouts[0], redraw_at=old, installed_at=old
    )
    # Force new pixels so this redraw really sends instead of being kept.
    state.applied_theme.panels[0].background.color = "#101010"

    def boom(*args, **kwargs):
        raise DeviceError(DeviceErrorKind.NETWORK, "offline")

    transport.send_item_list = boom  # type: ignore[method-assign]
    assert api._setup_native(state, state.applied_theme, [0]) is False

    assert state.native_layouts[0].background_name == name
    assert api._native_background_due(state) is False  # type: ignore[arg-type]
    # The safety re-install clock is untouched, so a reboot recovery still runs.
    assert state.native_layouts[0].installed_at == old


def test_failed_send_leaves_no_orphan_artwork(tmp_path: Path, monkeypatch) -> None:
    """The artwork written for a failed send must go, while the installed one
    keeps being served."""
    state, transport, store = _native_state(tmp_path, monkeypatch)
    assert api._setup_native(state, state.applied_theme, [0]) is True
    name = state.native_layouts[0].background_name
    # Force new pixels: a value change alone no longer alters the artwork.
    state.applied_theme.panels[0].background.color = "#101010"

    def boom(*args, **kwargs):
        raise DeviceError(DeviceErrorKind.NETWORK, "offline")

    transport.send_item_list = boom  # type: ignore[method-assign]
    assert api._setup_native(state, state.applied_theme, [0]) is False

    # The live layout survives a failed re-setup, and only the first install's
    # clear ran; a second clear would have blanked its text.
    assert state.native_layouts[0].background_name == name
    assert transport.clears == [0]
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
    items = setup_items(
        _panel(), {"cpu_percent": 12.0}, datetime(2026, 1, 2, 3, 4), marks=False
    )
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