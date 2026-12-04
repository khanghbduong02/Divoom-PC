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
from .models import MAX_NATIVE_ITEMS, Layer, Panel, is_native_layer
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


def dynamic_layers(panel: Panel) -> list[tuple[int, Layer]]:
    """Layers the Gate can update as native items on every push.

    That includes metric numbers, including temperatures, and gauge values:
    the ring stays in the artwork, the number inside it is an item.  A
    temperature's degree and unit are artwork, so only its number is live.
    Static labels, bars and line graphs are artwork only.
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

    Bars, gauge rings and history graphs are pixels, so they only change when
    the background is re-rendered.  A gauge's value is a live item on top of
    that ring.  A temperature's number is live too; its degree and unit are
    baked alongside the ring or text box, because no Gate font has a ° glyph.
    """
    return [
        layer
        for layer in panel.layers
        if layer.visible
        and layer.kind == "metric"
        and layer.widget in ("bar", "gauge", "line")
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


def build_items(
    panel: Panel,
    values: dict[str, float | None],
    now: datetime,
    temperature_unit: str = "c",
) -> list[dict[str, object]]:
    """Build the dynamic ``ItemList`` for one panel.

    Labels, gauge rings, bars and graphs stay in the background.  Numbers,
    temperatures, gauge values, clocks and dates are items, so changing them
    does not reload the screen.
    """
    items: list[dict[str, object]] = []
    for index, layer in dynamic_layers(panel):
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
) -> list[dict[str, object]]:
    """Items for a ``NewFlag: 1`` setup call, with the required throwaway first item.

    The first type-22 item is dropped by the device when ``BackgroudGif`` is
    present.  A harmless leading item absorbs that firmware quirk.  ``variant``
    is folded into that throwaway string so a refresh never sends a byte-identical
    item list: a firmware that skips an unchanged list would then keep showing
    the old background.
    """
    items = build_items(panel, values, now, temperature_unit)
    # A panel with no live text (only baked gauges/labels) still needs one item
    # in the list for the firmware to accept the background.  The dummy is the
    # throwaway first item required with ``BackgroudGif``; it never renders.
    used = {int(item["TextId"]) for item in items}
    dummy_id = next((value for value in range(1, 40) if value not in used), None)
    if dummy_id is None:
        return items
    dummy = {
        "TextId": dummy_id,
        "type": 22,
        "x": 0,
        "y": 0,
        "dir": 0,
        "font": 4,
        "TextWidth": 1,
        "Textheight": 16,
        # Non-empty so the firmware really counts it as the throwaway first
        # item; the colour makes it invisible if it is not dropped.
        "TextString": "." + variant[:4],
        "speed": 0,
        "align": 1,
        "color": panel.background.color,
    }
    return [dummy, *items]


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

    def frame(source: Image.Image) -> Image.Image:
        paletted = source.convert("RGB").quantize(colors=255)
        source_palette = (list(paletted.getpalette() or []) + [0] * 768)[:765]
        output = Image.new("P", paletted.size)
        output.putpalette([1, 2, 3, *source_palette])
        output.putdata([index + 1 for index in paletted.getdata()])
        return output

    frames = [frame(item) for item in images]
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