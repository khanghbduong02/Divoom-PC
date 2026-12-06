"""Native Times Gate text overlay support.

Continuously pushing JPEG frames makes the Times Gate flash its loading screen.
For a stable dashboard we upload the static part of a panel once as a hosted
GIF background and then update only text items with ``Draw/SendHttpItemList``.
The device can update those items without re-drawing the whole panel.
"""

from __future__ import annotations

import contextlib
import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PIL import Image

from .config import ConfigStore
from .models import (
    BAKED_WIDGETS,
    MAX_NATIVE_ITEMS,
    SAFE_NATIVE_ITEMS,
    Layer,
    Panel,
    is_native_layer,
)
from .render import font as glyphs, widgets
from .units import is_temperature


@dataclass(frozen=True)
class NativePanel:
    """A panel whose background is hosted by the agent and whose values are items."""

    panel: int
    background_name: str
    #: fingerprint of the artwork that background holds, so identical redraws
    #: do not make the panel reload for nothing
    digest: str = ""
    #: monotonic clock when this artwork was last installed on the device
    installed_at: float = 0.0
    #: monotonic clock when the chart redraw timer last ran.  Separate from
    #: ``installed_at``: an unchanged plate (identical pixels) restarts the
    #: redraw timer without resetting the safety re-install timer.
    redraw_at: float = 0.0
    #: wall-clock install time; a later plate fetch means the Gate reloaded
    #: the background and may have lost the item layout
    installed_wall: float = 0.0


def dynamic_layers(panel: Panel) -> list[tuple[int, Layer]]:
    """Layers the Gate can update as native items on every push.

    That includes metric numbers, including temperatures, and gauge values:
    the ring stays in the artwork, the number inside it is an item.  A
    temperature's degree and unit are artwork, so only its number is live.
    ``_add_marks`` adds a live gauge marker, bar fill and line dashes; the
    rings, fills' tracks and line tracks stay in the artwork.
    """
    return [
        (index, layer)
        for index, layer in enumerate(panel.layers)
        if layer.visible
        and (
            is_native_layer(layer)
            or (layer.kind == "metric" and layer.widget == "gauge")
        )
    ]


def snapshot_layers(panel: Panel) -> list[Layer]:
    """Visible metric widgets that stay baked into the hosted artwork.

    Bars, gauge rings and history graphs are pixels, so only the background
    re-render changes their tracks.  With live marks on, the gauge marker,
    bar fill and line series are text items on top of those tracks; with marks
    off they are baked into the picture.  A temperature's number is always
    live; its degree and unit are baked, because no Gate font has a ° glyph.
    """
    return [
        layer
        for layer in panel.layers
        if layer.visible
        and layer.kind == "metric"
        and layer.widget in BAKED_WIDGETS
    ]


#: Device faces, from Divoom's own font catalogue (``GetTimeDialFontList``),
#: as (advance width, glyph height).  80 is the 5x7 face that matches the
#: editor's bitmap font, so live numbers, temperatures, percentages and clocks
#: keep the editor's proportions.  42 is the 7x9 face that also has the '.'
#: glyph, used for decimals and dates.
_FONTS: dict[int, tuple[int, int]] = {80: (5, 7), 42: (7, 9)}

#: Device faces for a temperature's *number*.  The degree and unit are baked
#: into the artwork, so these faces only need digits (and '.' for decimals);
#: using the Gate's temperature faces keeps oversized temperatures oversized
#: while the unit is painted by the editor's own font, ° included.
_TEMPERATURE_FACES: tuple[tuple[int, int, int], ...] = (
    (526, 5, 7),
    (420, 14, 13),
    (448, 19, 23),
    (522, 24, 32),
)

#: A decimal temperature needs a '.' glyph, which the 5x7 face lacks.  42 is
#: the small 7x9 face that has one; 420 is the larger temperature face that does.
_TEMPERATURE_DECIMAL_FACES: tuple[tuple[int, int, int], ...] = (
    (42, 7, 9),
    (420, 14, 13),
    (420, 14, 13),
    (420, 14, 13),
)

#: Faces for a gauge's live percent value: 80 matches the editor at scale 1,
#: 170 is the 9x10 general face, and 32 is the 16x16 bitmap for larger gauges.
_GAUGE_FACES: tuple[tuple[int, int, int], ...] = (
    (80, 5, 7),
    (170, 9, 10),
    (32, 16, 16),
)

#: A decimal gauge value needs a '.' glyph, which the 5x7 face 80 lacks.  42 is
#: the small 7x9 face that has one; 170 and 32 already carry it.
_GAUGE_DECIMAL_FACES: tuple[tuple[int, int, int], ...] = (
    (42, 7, 9),
    (170, 9, 10),
    (32, 16, 16),
)


def _face_for(faces: tuple[tuple[int, int, int], ...], scale: int) -> tuple[int, int, int]:
    """The face for an editor text scale, clamped to the faces we know."""
    return faces[max(0, min(len(faces) - 1, int(scale) - 1))]


def _temperature_face(layer: Layer, scale: int) -> tuple[int, int, int]:
    """The digit face for a temperature; its unit is baked, not a glyph."""
    faces = (
        _TEMPERATURE_DECIMAL_FACES if layer.decimals > 0 else _TEMPERATURE_FACES
    )
    return _face_for(faces, scale)


def _temperature_number_face(
    layer: Layer, plan: widgets.TemperatureLayout
) -> tuple[int, int, int]:
    """The face for a temperature number, placeholder included.

    The Gate's temperature faces are digit-only, so the ``--`` used when no
    reading is available (or a negative reading) would have no glyph to draw.
    Fall back to the general 5x7 face that every other placeholder uses.
    """
    text = plan.number
    if text and all(char.isdigit() or char == "." for char in text):
        return _temperature_face(layer, plan.number_scale)
    return 80, *_FONTS[80]


def _aligned_x(layer: Layer, width: int) -> int:
    """Left edge of a device text block inside its layer box."""
    x = int(layer.x)
    if layer.align == "center":
        x += (int(layer.w) - width) // 2
    elif layer.align == "right":
        x += int(layer.w) - width
    return x

# Divoom clips type-22 glyphs from the bottom when Textheight is smaller than
# the rendered face height.  These faces need a little more room than their
# nominal grid, which is how a letter at the end of a value used to disappear.
# The vendor examples and the Times Gate API notes use 16 for every small face.
_NATIVE_TEXT_HEIGHT = 16

#: Extra room after the estimated text width.  A type-22 item truncates (it does
#: not scroll) when the device measures the string wider than ``TextWidth``, and
#: a vector face advances a little more than its glyph grid, so the last
#: character is the first thing to go.
_TEXT_WIDTH_SLACK = 24


def _font_for(layer: Layer) -> int:
    # Decimals and dates need the '.' glyph, which only the 7x9 face has.
    if layer.kind == "metric" and layer.decimals > 0:
        return 42
    if layer.kind == "text" and layer.source == "date":
        return 42
    return 80


#: A history mark is a single dash.  A 7x9 dash reads as a line segment on
#: the pixel display; the glyph sits mid-cell, hence the -4 offset.
_DOT_FONT = 42
_DOT_ADVANCE = 7
_DOT_HEIGHT = 9
_DOT_OFFSET_X = widgets.DASH_HALF_WIDTH
_DOT_OFFSET_Y = widgets.DASH_ROW


def _take_id(used: set[int], ceiling: int) -> int | None:
    """Next free device ``TextId``, or None when the list is full."""
    for candidate in range(1, ceiling + 1):
        if candidate not in used:
            used.add(candidate)
            return candidate
    return None


def _dot_item(text_id: int, x: float, y: float, color: str) -> dict[str, object]:
    """One live dash at panel pixel (x, y)."""
    return {
        "TextId": text_id,
        "type": 22,
        "x": round(x) - _DOT_OFFSET_X,
        "y": round(y) - _DOT_OFFSET_Y,
        "dir": 0,
        "font": _DOT_FONT,
        "TextWidth": _DOT_ADVANCE + 1,
        "Textheight": _DOT_HEIGHT + 7,
        "TextString": "-",
        "speed": 0,
        "align": 1,
        "color": color,
    }


def _row_item(
    text_id: int, x: float, y: float, text: str, color: str
) -> dict[str, object]:
    """One row of the live area: a run of solid cells carried by one item.

    A text item is a string, so a whole horizontal run of the chart costs the
    same one item a single dash used to.  Font 80 is the Gate's 5x7 face (the
    one a bar fill uses), so a ``#`` fills its cell and the rows overlap at
    the chart's row pitch, which is what makes the fill solid instead of a
    row of characters.  ``TextWidth`` is the exact run so nothing is scaled
    or clipped.  ``y`` is the cell's centre.
    """
    return {
        "TextId": text_id,
        "type": 22,
        # A row starts at the chart's own edge, so it does not take the
        # half-cell offset a single centred mark needs.
        "x": round(x),
        "y": round(y) - widgets.LINE_BLOCK_HEIGHT // 2,
        "dir": 0,
        "font": 80,
        "TextWidth": min(128, max(1, len(text)) * widgets.LINE_CELL),
        "Textheight": widgets.BAR_HEIGHT + 9,
        "TextString": text or " ",
        "speed": 0,
        "align": 0,
        "color": color,
    }


def _blank_item(text_id: int, x: float, y: float) -> dict[str, object]:
    """An invisible item that keeps a mark's id stable when it has no value.

    Without it an empty history would leave the previous dashes on the Gate
    until the next Apply, because an empty item list is not accepted by the
    device.
    """
    return {
        "TextId": text_id,
        "type": 22,
        "x": round(x),
        "y": round(y),
        "dir": 0,
        "font": 4,
        "TextWidth": 1,
        "Textheight": 16,
        "TextString": " ",
        "speed": 0,
        "align": 1,
        "color": "#000000",
    }


def setup_dummy(panel: Panel, variant: str, text_id: int = 1) -> dict[str, object]:
    """The throwaway first item required with a ``BackgroudGif``.

    The firmware drops the first item when a background is present, but it
    must be counted first: keep it non-empty and coloured like the panel so it
    stays invisible if it survives.  The variant changes its text so a
    firmware that skips an unchanged list cannot keep the previous background.
    """
    return {
        "TextId": text_id,
        "type": 22,
        "x": 0,
        "y": 0,
        "dir": 0,
        "font": 4,
        "TextWidth": 1,
        "Textheight": 16,
        "TextString": "." + variant[:4],
        "speed": 0,
        "align": 1,
        "color": panel.background.color,
    }


def _gauge_item(
    layer: Layer, value: float | None, text_id: int
) -> dict[str, object]:
    """A live dash on the gauge ring at the current value."""
    point = widgets.gauge_point(layer, value)
    if point is None:
        return _blank_item(
            text_id, layer.x + layer.w / 2, layer.y + layer.h / 2
        )
    x, y = point
    return _dot_item(text_id, x, y, layer.color)


def _bar_item(
    layer: Layer, value: float | None, text_id: int
) -> dict[str, object]:
    """A live run of 5x7 ``#`` cells for a bar's fill."""
    cells = widgets.bar_fill_cells(layer, value)
    if cells <= 0:
        return _blank_item(text_id, layer.x, layer.y + layer.h / 2)
    y = layer.y + max(0, (layer.h - widgets.BAR_HEIGHT) // 2)
    # Font 80 is the 5x7 face, so its 5 px advance matches BAR_CELL.  The 7x9
    # dot face would need a wider box and clip the run against the bar.
    return {
        "TextId": text_id,
        "type": 22,
        "x": layer.x,
        "y": y,
        "dir": 0,
        "font": 80,
        "TextWidth": cells * widgets.BAR_CELL,
        "Textheight": widgets.BAR_HEIGHT + 9,
        "TextString": "#" * cells,
        "speed": 0,
        "align": 0,
        "color": layer.color,
    }


def _add_marks(
    panel: Panel,
    values: dict[str, float | None],
    now: datetime,
    temperature_unit: str,
    history: dict[str, list[tuple[float, float | None]]] | None,
    items: list[dict[str, object]],
) -> None:
    """Append the live gauge, bar and line marks for a panel.

    Gauge rings, bar tracks and line tracks are baked; these items are what
    move on every flash-free text push.  One id is kept free for the
    throwaway first item a ``NewFlag: 1`` setup needs, and the marks share
    whatever is left of :data:`SAFE_NATIVE_ITEMS` after the values: the Gate
    stops answering and reboots once a panel's list passes about thirty, so
    widening two charts must not push the list over that line.
    """
    used = {int(item["TextId"]) for item in items}
    ceiling = MAX_NATIVE_ITEMS - 1
    lines: list[Layer] = []
    for layer in panel.layers:
        if not layer.visible or layer.kind != "metric":
            continue
        if layer.widget in ("gauge", "bar"):
            text_id = _take_id(used, ceiling)
            if text_id is None:
                return
            value = values.get(layer.metric)
            if layer.widget == "gauge":
                items.append(_gauge_item(layer, value, text_id))
            else:
                items.append(_bar_item(layer, value, text_id))
            continue
        if layer.widget == "line":
            lines.append(layer)
    if not lines:
        return
    # Values and gauge markers are already in ``items``; the throwaway slot is
    # reserved here too, so a plain update fits the same list a setup sends.
    budget = max(0, SAFE_NATIVE_ITEMS - 1 - len(items))
    share = budget // len(lines)
    for layer in lines:
        limit = min(widgets.line_mark_limit(layer), share)
        if limit < 2:
            # No room for a readable line: keep the baked track instead of
            # spending the last ids on a single dash.
            continue
        cutoff = now.timestamp() - max(1, layer.history_minutes) * 60
        samples = [
            (stamp, item)
            for stamp, item in (history or {}).get(layer.metric, [])
            if stamp >= cutoff
        ]
        points = widgets.line_points(layer, samples, temperature_unit)
        # One row of the filled area per item: a chart that used to spend an
        # item on every single mark now spends the same items on a grid of
        # cells, so the area is solid instead of sampled at nine points.  The
        # rows and their y positions come from one helper so the editor
        # preview and the device push cannot disagree about the geometry.
        rows = widgets.line_rows(layer, points, limit)
        # Always use the same number of slots: without the padding a shrinking
        # history would shift later ids and leave old rows.
        for left, row_y, text in rows:
            text_id = _take_id(used, ceiling)
            if text_id is None:
                return
            items.append(_row_item(text_id, left, row_y, text, layer.color))


def build_items(
    panel: Panel,
    values: dict[str, float | None],
    now: datetime,
    temperature_unit: str = "c",
    history: dict[str, list[tuple[float, float | None]]] | None = None,
    marks: bool = True,
) -> list[dict[str, object]]:
    """Build the dynamic ``ItemList`` for one panel.

    Labels and chart tracks stay in the background.  Numbers, temperatures,
    gauge values, clocks, dates, gauge markers, bar fills and line-history
    dots are items, so changing them does not reload the screen.
    """
    items: list[dict[str, object]] = []
    for index, layer in dynamic_layers(panel):
        if len(items) >= SAFE_NATIVE_ITEMS - 1:
            # The Gate rebooted with 39- and 33-item lists.  A panel with this
            # many layers keeps its first values and gives up the rest rather
            # than pushing the list over the line.
            break
        text_id = index + 1
        if text_id > MAX_NATIVE_ITEMS:
            continue
        value = values.get(layer.metric) if layer.kind == "metric" else None
        if layer.kind == "metric" and layer.widget == "gauge":
            # The ring is baked into the artwork; only its value is an item.
            # A temperature's degree and unit are baked with the ring too, so
            # the item is right-aligned against that suffix.
            if is_temperature(layer.metric):
                plan = widgets.gauge_temperature_layout(
                    layer, value, temperature_unit
                )
                if plan is None:
                    continue
                text = plan.number
                font, font_width, font_height = _temperature_number_face(layer, plan)
                text_width = min(128, font_width * len(text))
                gap = max(1, plan.scale)
                x = plan.unit_x - gap - text_width
                y = plan.y + round(
                    (glyphs.text_height(plan.scale) - font_height) / 2
                )
            else:
                editor_text = widgets.format_value(value, layer, temperature_unit)
                layout = widgets.gauge_text_layout(layer, editor_text)
                if layout is None:
                    continue
                scale, cx, cy, _width, _height = layout
                text = editor_text.upper()
                if not text:
                    continue
                faces = _GAUGE_DECIMAL_FACES if layer.decimals > 0 else _GAUGE_FACES
                font, font_width, font_height = _face_for(faces, scale)
                text_width = min(128, font_width * len(text))
                x = round(cx - text_width / 2)
                y = round(cy - font_height / 2)
        elif layer.kind == "metric" and is_temperature(layer.metric):
            # The number is live; the degree and unit are baked in the artwork,
            # so it is right-aligned against that suffix.  The Gate's own
            # temperature faces keep oversized readings oversized without ever
            # asking a device font for a ° or a c/f unit glyph.
            plan = widgets.number_temperature_layout(layer, value, temperature_unit)
            text = plan.number
            if not text:
                continue
            font, font_width, font_height = _temperature_number_face(layer, plan)
            text_width = min(128, font_width * len(text))
            gap = max(1, plan.scale)
            x = plan.unit_x - gap - text_width
            y = int(layer.y) + max(0, (int(layer.h) - font_height) // 2)
        else:
            text = widgets.text_for(
                layer,
                value,
                now,
                temperature_unit,
            )
            # the small device faces carry uppercase letters only
            text = text.upper()
            if not text:
                continue
            font = _font_for(layer)
            font_width, font_height = _FONTS[font]
            text_width = min(128, font_width * len(text))
            x = _aligned_x(layer, text_width)
            y = int(layer.y) + max(0, (int(layer.h) - font_height) // 2)
        # Place the text ourselves and always left-align inside a box with
        # slack.  Letting the firmware centre it inside an exact-width box
        # introduced a pixel of drift and could truncate a wide glyph.
        items.append(
            {
                "TextId": text_id,
                "type": 22,
                "x": x,
                "y": y,
                "dir": 0,
                "font": font,
                "TextWidth": min(128, text_width + _TEXT_WIDTH_SLACK),
                "Textheight": max(_NATIVE_TEXT_HEIGHT, font_height),
                "TextString": text,
                "speed": 0,
                "align": 1,
                "color": layer.color,
            }
        )
    if marks:
        _add_marks(panel, values, now, temperature_unit, history, items)
    return items


def frames_digest(frames: list[tuple[Image.Image, int]]) -> str:
    """Fingerprint of rendered frames, so identical artwork is not re-uploaded."""
    digest = hashlib.sha1()
    for image, delay in frames:
        digest.update(str(delay).encode())
        digest.update(image.convert("RGB").tobytes())
    return digest.hexdigest()


def setup_items(
    panel: Panel,
    values: dict[str, float | None],
    now: datetime,
    temperature_unit: str = "c",
    variant: str = "",
    history: dict[str, list[tuple[float, float | None]]] | None = None,
    marks: bool = True,
) -> list[dict[str, object]]:
    """Items for a ``NewFlag: 1`` setup call, with the required throwaway first item.

    The first type-22 item is dropped by the device when ``BackgroudGif`` is
    present.  A harmless leading item absorbs that firmware quirk.  ``variant``
    is folded into that throwaway string so a refresh never sends a byte-identical
    item list: a firmware that skips an unchanged list would then keep showing
    the old background.
    """
    items = build_items(
        panel, values, now, temperature_unit, history=history, marks=marks
    )
    # A panel with no live text (only baked gauges/labels) still needs one item
    # in the list for the firmware to accept the background.  The dummy is the
    # throwaway first item required with ``BackgroudGif``; it never renders.
    # ``build_items`` already stops at the safe ceiling, so the dummy only
    # fills the reserved slot; the hard 39-item limit stays a backstop.
    if len(items) >= SAFE_NATIVE_ITEMS:
        items = items[: SAFE_NATIVE_ITEMS - 1]
    used = {int(item["TextId"]) for item in items}
    dummy_id = next((value for value in range(1, 40) if value not in used), None)
    if dummy_id is None:
        return items
    return [setup_dummy(panel, variant, dummy_id), *items]


def to_device_gif(source: Image.Image) -> Image.Image:
    """Convert a panel image to a device-safe GIF frame.

    The Times Gate treats GIF palette index 0 as transparent, so index 0 is
    replaced by an unused sentinel and the rendered colours start at index 1.
    """
    paletted = source.convert("RGB").quantize(colors=255)
    source_palette = (list(paletted.getpalette() or []) + [0] * 768)[:765]
    output = Image.new("P", paletted.size)
    output.putpalette([1, 2, 3, *source_palette])
    output.putdata([index + 1 for index in paletted.getdata()])
    return output


def save_background(
    store: ConfigStore,
    theme_id: str,
    panel: int,
    image: Image.Image | list[Image.Image],
    durations: list[int] | None = None,
) -> str:
    """Save a panel background as a device-safe still or animated GIF.

    The Times Gate treats GIF palette index 0 as transparent, so index 0 is
    reserved for an unused sentinel and the rendered colours start at index 1.
    Animated backgrounds keep their frame delays and loop forever.
    """
    store.ensure_dirs()
    name = f"native-{theme_id[:10]}-{panel}-{uuid.uuid4().hex[:6]}.gif"
    path: Path = store.media_path(name)
    images = image if isinstance(image, list) else [image]
    images = images[:40]
    if not images:
        raise ValueError("background has no frames")

    frames = [to_device_gif(item) for item in images]
    delays = (durations or [100] * len(frames))[: len(frames)]
    if len(delays) < len(frames):
        delays += [delays[-1] if delays else 100] * (len(frames) - len(delays))
    frames[0].save(
        path,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=[max(30, min(1000, int(delay))) for delay in delays],
        loop=0,
        optimize=False,
        disposal=2,
    )
    return name


def prune_backgrounds(store: ConfigStore, theme_id: str, panel: int, keep: str) -> None:
    """Delete older native backgrounds for one panel, keeping ``keep``.

    Call this only after the device accepted the new artwork: deleting first
    would leave the Gate fetching a file that no longer exists if the send
    failed.
    """
    for old in store.media_dir.glob(f"native-{theme_id[:10]}-{panel}-*.gif"):
        if old.name == keep:
            continue
        with contextlib.suppress(OSError):
            old.unlink()