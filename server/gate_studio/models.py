"""Theme, layer and device configuration models.

The JSON shapes here are the contract between the browser editor, the renderer
and the on-disk config file, so they stay deliberately flat and versioned.
"""

from __future__ import annotations

import re
import time
import uuid
from typing import Literal

from pydantic import BaseModel, Field, field_validator

PANEL_COUNT = 5
PANEL_SIZE = 128
THEME_SCHEMA_VERSION = 1
#: SendHttpItemList accepts text IDs 1..39 on this firmware.
MAX_NATIVE_ITEMS = 39
#: Items a panel may carry before the Gate stops answering.  It rebooted with
#: 33- and 39-item lists, so every push stays below that whatever the chart
#: widths are; the shipped stats panel lands at 27.
SAFE_NATIVE_ITEMS = 28
#: Seconds between redraws of a plate that carries charts.  The Gate cannot
#: draw a line as a text item, so the editor's own line only exists in the
#: hosted picture; that picture has to be re-sent for the line to follow the
#: readings.  A redraw replaces the panel image, while item updates (numbers,
#: temperatures, clocks) stay flash-free between them.
CHART_PLATE_SECONDS = 60
#: Fastest redraw the classic picker offers.  Every redraw makes the Gate fetch
#: a new picture and show Loading, so this is the trade-off floor, not a
#: performance limit.
MIN_ARTWORK_REFRESH = 15
#: Fastest cadence for the live frame push.  The Gate needs about a second and
#: a half to paint a 128x128 JPEG, so a faster push only replaces a frame it
#: has not drawn yet; two seconds is the floor and three is the default.
MIN_SMOOTH_REFRESH = 2
SMOOTH_SECONDS = 3


def artwork_interval(live_marks: bool, stored: int) -> int:
    """The redraw interval the settings actually mean.

    Live text marks keep the plate fixed, so their timer is off; a classic
    plate redraws on the interval the user picked, one minute by default.
    """
    if live_marks:
        return 0
    return max(MIN_ARTWORK_REFRESH, stored or CHART_PLATE_SECONDS)


def smooth_interval(stored: int) -> int:
    """Seconds between live whole-panel frame pushes."""
    return max(MIN_SMOOTH_REFRESH, stored or SMOOTH_SECONDS)

#: Metrics the agent can supply. Anything missing renders as ``--``.
METRICS: tuple[str, ...] = (
    "cpu_percent",
    "cpu_temp",
    "gpu_percent",
    "gpu_temp",
    "vram_percent",
    "ram_percent",
    "disk_percent",
    "net_up",
    "net_down",
    "fan_percent",
)

#: Readings that are temperatures: the app stores Celsius and shows °C or °F.
TEMPERATURE_METRICS: frozenset[str] = frozenset({"cpu_temp", "gpu_temp"})


def is_temperature(metric: str) -> bool:
    return metric in TEMPERATURE_METRICS


#: Default unit + range per metric, used by the editor when a layer is created.
METRIC_DEFAULTS: dict[str, dict[str, object]] = {
    "cpu_percent": {"unit": "%", "min": 0, "max": 100, "decimals": 0},
    "cpu_temp": {"unit": "C", "min": 20, "max": 100, "decimals": 0},
    "gpu_percent": {"unit": "%", "min": 0, "max": 100, "decimals": 0},
    "gpu_temp": {"unit": "C", "min": 20, "max": 100, "decimals": 0},
    "vram_percent": {"unit": "%", "min": 0, "max": 100, "decimals": 0},
    "ram_percent": {"unit": "%", "min": 0, "max": 100, "decimals": 0},
    "disk_percent": {"unit": "%", "min": 0, "max": 100, "decimals": 0},
    "net_up": {"unit": "MB/s", "min": 0, "max": 10, "decimals": 1},
    "net_down": {"unit": "MB/s", "min": 0, "max": 10, "decimals": 1},
    "fan_percent": {"unit": "%", "min": 0, "max": 100, "decimals": 0},
}

_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


def _check_color(value: str) -> str:
    if not _HEX_COLOR.match(value):
        raise ValueError("colour must look like #RRGGBB")
    return value.upper()


class Layer(BaseModel):
    """One drawable element on a panel, positioned in 128x128 device pixels."""

    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:8])
    kind: Literal["metric", "text"] = "metric"

    # metric layers
    metric: str = "cpu_percent"
    #: number = value right now, bar = horizontal fill, gauge = dial,
    #: line = history over ``history_minutes``
    widget: Literal["number", "bar", "line", "gauge"] = "number"
    history_minutes: int = 10

    # text layers
    text: str = ""
    source: Literal["static", "clock", "date"] = "static"

    x: int = 0
    y: int = 0
    w: int = PANEL_SIZE
    h: int = 40

    color: str = "#FFFFFF"
    track_color: str = "#2A2A2A"
    scale: int = 2
    #: when true the text grows/shrinks to fill the layer box, so dragging the
    #: box corner scales the content instead of needing a separate size value
    auto_scale: bool = False
    decimals: int = 0
    unit: str = ""
    min_value: float = 0
    max_value: float = 100
    align: Literal["left", "center", "right"] = "left"
    visible: bool = True

    @field_validator("color", "track_color")
    @classmethod
    def _validate_color(cls, value: str) -> str:
        return _check_color(value)

    @field_validator("metric")
    @classmethod
    def _validate_metric(cls, value: str) -> str:
        if value not in METRICS:
            raise ValueError(f"unknown metric {value!r}")
        return value

    @field_validator("x", "y")
    @classmethod
    def _validate_position(cls, value: int) -> int:
        return max(-PANEL_SIZE, min(PANEL_SIZE * 2, value))

    @field_validator("w", "h")
    @classmethod
    def _validate_size(cls, value: int) -> int:
        return max(1, min(PANEL_SIZE * 2, value))

    @field_validator("scale")
    @classmethod
    def _validate_scale(cls, value: int) -> int:
        return max(1, min(8, value))

    @field_validator("history_minutes")
    @classmethod
    def _validate_history(cls, value: int) -> int:
        return max(1, min(180, value))

    @classmethod
    def metric_layer(cls, metric: str, **overrides: object) -> "Layer":
        defaults = METRIC_DEFAULTS.get(metric, {})
        payload: dict[str, object] = {
            "kind": "metric",
            "metric": metric,
            "widget": "number",
            "history_minutes": 10,
            "unit": defaults.get("unit", ""),
            "min_value": defaults.get("min", 0),
            "max_value": defaults.get("max", 100),
            "decimals": defaults.get("decimals", 0),
        }
        payload.update(overrides)
        return cls(**payload)  # type: ignore[arg-type]


def is_native_layer(layer: Layer) -> bool:
    """Whether the Gate can draw this layer as a live text item.

    These are the layers left out of the hosted background so an old value is
    not baked underneath the new native text.  Temperatures are text items too:
    their number is live, while their degree and unit are baked because no Gate
    font has a ° glyph.
    """
    if layer.kind == "metric":
        return layer.widget == "number"
    return layer.kind == "text" and layer.source in ("clock", "date")


class Background(BaseModel):
    kind: Literal["color", "image"] = "color"
    color: str = "#000000"
    image: str | None = None
    fit: Literal["fit", "crop", "stretch"] = "crop"
    dim: int = 0  # 0-100 black overlay, keeps text legible over photos

    @field_validator("color")
    @classmethod
    def _validate_color(cls, value: str) -> str:
        return _check_color(value)

    @field_validator("dim")
    @classmethod
    def _validate_dim(cls, value: int) -> int:
        return max(0, min(100, value))

    @field_validator("image")
    @classmethod
    def _validate_image(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.replace("\\", "/").split("/")[-1]


class Panel(BaseModel):
    background: Background = Field(default_factory=Background)
    accent: str = "#00D1FF"
    layers: list[Layer] = Field(default_factory=list)

    @field_validator("accent")
    @classmethod
    def _validate_accent(cls, value: str) -> str:
        return _check_color(value)


class Theme(BaseModel):
    schema_version: int = THEME_SCHEMA_VERSION
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    name: str = "Untitled"
    panels: list[Panel] = Field(default_factory=lambda: [Panel() for _ in range(PANEL_COUNT)])

    @field_validator("panels")
    @classmethod
    def _exactly_five_panels(cls, value: list[Panel]) -> list[Panel]:
        panels = list(value[:PANEL_COUNT])
        while len(panels) < PANEL_COUNT:
            panels.append(Panel())
        return panels


class DeviceConfig(BaseModel):
    """What the wizard learned about the user's Times Gate."""

    host: str | None = None
    port: int = 80
    protocol: Literal["hw400", "hw402"] = "hw400"
    local_token: int | None = None
    name: str | None = None
    #: Divoom's id, needed to read the app-side screen layout from the cloud
    device_id: int | None = None

    @property
    def configured(self) -> bool:
        return bool(self.host)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


class AppSettings(BaseModel):
    refresh_interval: float = 1.5
    #: keep sensor readings live in the already-applied design
    auto_push: bool = True
    push_interval: float = 2.0
    #: use native text-item updates instead of full JPEG uploads after setup
    native_stats: bool = True
    #: draw the gauge marker, bar fill and line-history points as text items
    #: on a fixed plate.  Off by default: the device font has no solid block,
    #: so a chart made of text always reads as characters.  On it never
    #: reloads the picture, which suits a slow or crowded panel.
    live_marks: bool = False
    #: push the editor's own rendering as a whole-panel frame on
    #: ``artwork_refresh`` seconds.  A single-frame ``Draw/SendHttpGif`` paints
    #: in place on this firmware, so the charts, gauges and numbers are the
    #: editor's pixels with no Loading screen; this is the default.
    smooth_live: bool = True
    #: take the screens back when the app or the Gate restarts, instead of
    #: leaving them paused because the Divoom app owned them while offline
    restore_on_start: bool = True
    #: pause a panel when the Divoom app changes it, so the two do not fight
    external_watch: bool = True
    external_check_interval: float = 5.0
    #: the Gate fetches the hosted plate from this PC over the LAN.  It is an
    #: invariant now: without it every update falls back to JPEG frames.
    allow_lan: bool = True
    autostart: bool = True
    #: how temperature readings are shown on the panels
    temperature_unit: Literal["c", "f"] = "c"
    #: seconds between live frame pushes (smooth mode) or classic plate
    #: redraws.  Smooth mode uses it as the cadence of the whole-panel frame,
    #: three seconds by default; the classic plate path is floored at fifteen
    #: because each of its redraws shows the Gate's Loading screen.
    artwork_refresh: int = SMOOTH_SECONDS

    @field_validator("refresh_interval")
    @classmethod
    def _validate_interval(cls, value: float) -> float:
        return max(0.5, min(10.0, value))

    @field_validator("push_interval")
    @classmethod
    def _validate_push_interval(cls, value: float) -> float:
        return max(2.0, min(60.0, value))

    @field_validator("external_check_interval")
    @classmethod
    def _validate_external_interval(cls, value: float) -> float:
        return max(2.0, min(60.0, value))

    @field_validator("artwork_refresh")
    @classmethod
    def _validate_artwork_refresh(cls, value: int) -> int:
        return max(0, min(3600, value))


CONFIG_VERSION = 7

#: Metric widgets whose tracks are pixels in the hosted artwork.  Numbers,
#: temperatures and gauge values are live text items; with live marks the
#: gauge marker, bar fill and line series are items too, so only the tracks
#: stay baked.  Without live marks the shapes are baked with the track.
BAKED_WIDGETS = ("bar", "gauge", "line")


class PausedPanel(BaseModel):
    """A screen Gate Theme Studio must leave alone until explicitly resumed."""

    panel: int = Field(ge=0, le=PANEL_COUNT - 1)
    source: Literal["external", "manual"] = "manual"
    reason: str = ""
    since: float = Field(default_factory=time.time)


class AppConfig(BaseModel):
    schema_version: int = CONFIG_VERSION
    device: DeviceConfig = Field(default_factory=DeviceConfig)
    settings: AppSettings = Field(default_factory=AppSettings)
    #: the editor draft; changes here wait for Apply/Send all
    theme: Theme = Field(default_factory=lambda: Theme(name="Untitled"))
    #: the design currently on the display (sensor values keep updating in it)
    applied_theme: Theme | None = None
    #: screens another app currently owns; persisted so a restart cannot overwrite them
    paused_panels: list[PausedPanel] = Field(default_factory=list)
