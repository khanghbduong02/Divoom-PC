"""Widget painters: number, bar, gauge and line, plus text/clock/date."""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from PIL import ImageDraw

from ..models import Layer
from ..units import display_unit, is_temperature, suffix, to_display
from . import font

MISSING = "--"
MAX_TEXT_SCALE = 8
#: The largest Gate temperature face that has a '.' glyph is 420 (14x13,
#: used from scale 2); 448 and 522 have no dot.  A decimal temperature is
#: capped here so its number is not dwarfed by a larger baked unit.
MAX_TEMPERATURE_DECIMAL_SCALE = 2
#: A gauge sweeps 270° clockwise, starting at the lower-left and ending
#: at the lower-right, which leaves room for the value above the gap.
GAUGE_START = 135.0
GAUGE_SWEEP = 270.0


def format_number(value: float | None, layer: Layer, temperature_unit: str = "c") -> str:
    """The numeric part of a metric value, or ``--`` when it is unavailable."""
    if value is None:
        return MISSING
    try:
        number = float(value)
    except (TypeError, ValueError):
        return MISSING
    if is_temperature(layer.metric):
        number = to_display(number, temperature_unit)
    decimals = max(0, min(3, int(layer.decimals)))
    return f"{number:.{decimals}f}"


def format_value(value: float | None, layer: Layer, temperature_unit: str = "c") -> str:
    """Render a metric value with its unit, or a placeholder when unavailable."""
    text = format_number(value, layer, temperature_unit)
    if text == MISSING:
        return MISSING
    return f"{text}{display_unit(layer, temperature_unit)}"


def text_for(layer: Layer, value: float | None, now: datetime, temperature_unit: str = "c") -> str:
    if layer.kind == "text":
        if layer.source == "clock":
            return now.strftime("%H:%M")
        if layer.source == "date":
            return now.strftime("%a %d.%m")
        return layer.text
    return format_value(value, layer, temperature_unit)


def _aligned_x(layer: Layer, text: str, scale: int) -> int:
    width = font.text_width(text, scale)
    if layer.align == "center":
        return layer.x + (layer.w - width) // 2
    if layer.align == "right":
        return layer.x + layer.w - width
    return layer.x


def number_layout(layer: Layer, text: str) -> tuple[int, int, int, int, int]:
    """The editor's bitmap layout for one number: scale, x, y, width, height.

    Native updates use the same fitted scale as the preview so a temperature
    item can pick the device face that matches the text the user approved.
    """
    preferred = MAX_TEXT_SCALE if layer.auto_scale else layer.scale
    scale = font.fit_scale(text, layer.w, max(1, preferred), layer.h)
    width = font.text_width(text, scale)
    height = font.text_height(scale)
    x = _aligned_x(layer, text, scale)
    y = layer.y + max(0, (layer.h - height) // 2)
    return scale, x, y, width, height


class TemperatureLayout(NamedTuple):
    """Editor pixels for a temperature whose degree and unit are baked.

    ``scale`` sizes the unit (and usually the number); ``number_scale`` can be
    smaller inside a gauge, where a 100+ reading still has to clear the ring.
    """

    scale: int
    number_scale: int
    number: str
    unit: str
    number_x: int
    unit_x: int
    y: int


def _field_text(layer: Layer, digits: int) -> str:
    decimals = max(0, min(3, int(layer.decimals)))
    return "8" * digits + ("." + "8" * decimals if decimals else "")


def temperature_field(
    layer: Layer, scale: int, max_width: int, temperature_unit: str = "c"
) -> str:
    """The value field that holds the baked unit at a stable spot.

    Two integer digits are the common temperature, so the field is two digits
    unless the layer has room for three; then a 100+ reading still fits.  The
    field never depends on the current reading, so the unit does not move.
    """
    gap = font.advance(scale) - font.GLYPH_WIDTH * scale
    unit_width = font.text_width(suffix(temperature_unit), scale)
    for digits in (3, 2):
        field = _field_text(layer, digits)
        if font.text_width(field, scale) + gap + unit_width <= max_width:
            return field
    return _field_text(layer, 2)


def _temperature_width(scale: int, unit: str, field: str) -> int:
    gap = font.advance(scale) - font.GLYPH_WIDTH * scale
    return (
        font.text_width(field, scale)
        + gap
        + font.text_width(suffix(unit), scale)
    )


def _temperature_layout(
    layer: Layer,
    value: float | None,
    temperature_unit: str,
    scale: int,
    field: str,
    start: int,
    y: int,
    number_scale: int | None = None,
) -> TemperatureLayout:
    number = format_number(value, layer, temperature_unit)
    unit = suffix(temperature_unit)
    gap = font.advance(scale) - font.GLYPH_WIDTH * scale
    unit_x = start + font.text_width(field, scale) + gap
    if number_scale is None:
        number_scale = scale
    number_x = unit_x - gap - font.text_width(number, number_scale)
    return TemperatureLayout(scale, number_scale, number, unit, number_x, unit_x, y)


def number_temperature_layout(
    layer: Layer, value: float | None, temperature_unit: str = "c"
) -> TemperatureLayout:
    """Layout for a plain temperature: live number, baked degree and unit."""
    preferred = MAX_TEXT_SCALE if layer.auto_scale else layer.scale
    if layer.decimals > 0:
        preferred = min(preferred, MAX_TEMPERATURE_DECIMAL_SCALE)
    scale = font.fit_scale(
        _field_text(layer, 2) + suffix(temperature_unit),
        layer.w,
        max(1, preferred),
        layer.h,
    )
    field = temperature_field(layer, scale, layer.w, temperature_unit)
    total = _temperature_width(scale, temperature_unit, field)
    if layer.align == "left":
        start = layer.x
    elif layer.align == "right":
        start = layer.x + layer.w - total
    else:
        start = layer.x + (layer.w - total) // 2
    y = layer.y + max(0, (layer.h - font.text_height(scale)) // 2)
    return _temperature_layout(
        layer, value, temperature_unit, scale, field, start, y
    )


def gauge_temperature_layout(
    layer: Layer, value: float | None, temperature_unit: str = "c"
) -> TemperatureLayout | None:
    """Layout for a temperature inside a gauge, centred as a two-digit field."""
    geometry = gauge_geometry(layer)
    if geometry is None:
        return None
    cx, cy, radius, stroke, max_width, max_height = geometry
    preferred = MAX_TEXT_SCALE
    if layer.decimals > 0:
        preferred = MAX_TEMPERATURE_DECIMAL_SCALE
    scale = font.fit_scale(
        _field_text(layer, 2) + suffix(temperature_unit),
        max_width,
        max(1, preferred),
        max_height,
    )
    field = temperature_field(layer, scale, max_width, temperature_unit)
    total = _temperature_width(scale, temperature_unit, field)
    start = round(cx - total / 2)
    y = round(cy - font.text_height(scale) / 2)
    gap = font.advance(scale) - font.GLYPH_WIDTH * scale
    unit_x = start + font.text_width(field, scale) + gap
    # A 100+ °F reading inside a small gauge needs a smaller digit face; the
    # unit stays where it was baked.  Prefer the plan's scale when it fits.
    number = format_number(value, layer, temperature_unit)
    # The Gate's 420/448 digit faces are up to two pixels wider per glyph than
    # the editor's at these scales; reserve that so the live number cannot
    # start left of the gauge even though the preview would fit.  The bound is
    # the inner ring (2px of tolerance), so a 100+ reading does not run over
    # the stroke.
    device_slack = 2 * len(number)
    inner_left = round(cx - (radius - stroke)) - 2
    left_bound = max(layer.x, inner_left)
    number_scale = scale
    for candidate in range(scale, 0, -1):
        width = font.text_width(number, candidate) + device_slack
        if unit_x - gap - width >= left_bound:
            number_scale = candidate
            break
    return _temperature_layout(
        layer,
        value,
        temperature_unit,
        scale,
        field,
        start,
        y,
        number_scale=number_scale,
    )


def draw_temperature(
    draw: ImageDraw.ImageDraw,
    layer: Layer,
    value: float | None,
    temperature_unit: str = "c",
    *,
    unit_only: bool = False,
) -> None:
    """Draw a temperature's degree/unit and, unless ``unit_only``, its number."""
    layout = number_temperature_layout(layer, value, temperature_unit)
    if not unit_only and layout.number:
        number_y = layout.y + (
            font.text_height(layout.scale) - font.text_height(layout.number_scale)
        ) // 2
        font.draw_text(
            draw,
            (layout.number_x, number_y),
            layout.number,
            layout.number_scale,
            layer.color,
        )
    if layout.unit:
        font.draw_text(
            draw,
            (layout.unit_x, layout.y),
            layout.unit,
            layout.scale,
            layer.color,
        )


def draw_temperature_unit(
    draw: ImageDraw.ImageDraw,
    layer: Layer,
    value: float | None,
    temperature_unit: str = "c",
) -> None:
    """Draw only the degree and unit, for artwork whose number is a live item."""
    draw_temperature(draw, layer, value, temperature_unit, unit_only=True)


def draw_number(
    draw: ImageDraw.ImageDraw,
    layer: Layer,
    value: float | None,
    now: datetime,
    temperature_unit: str = "c",
) -> None:
    if is_temperature(layer.metric):
        # The unit is baked into the same layout, so the editor preview and the
        # device agree even though only the number is sent to the device.
        draw_temperature(draw, layer, value, temperature_unit)
        return
    text = text_for(layer, value, now, temperature_unit)
    if not text:
        return
    scale, x, y, _width, _height = number_layout(layer, text)
    font.draw_text(draw, (x, y), text, scale, layer.color)


def draw_bar(draw: ImageDraw.ImageDraw, layer: Layer, value: float | None) -> None:
    """Horizontal gauge: a track with a proportional fill."""
    if layer.w <= 0 or layer.h <= 0:
        return
    box = (layer.x, layer.y, layer.x + layer.w - 1, layer.y + layer.h - 1)
    draw.rectangle(box, fill=layer.track_color)
    if value is None:
        return
    span = float(layer.max_value) - float(layer.min_value)
    ratio = 0.0 if span == 0 else (float(value) - float(layer.min_value)) / span
    ratio = max(0.0, min(1.0, ratio))
    filled = int(round(layer.w * ratio))
    if filled <= 0:
        return
    draw.rectangle(
        (box[0], box[1], box[0] + filled - 1, box[3]),
        fill=layer.color,
    )


def gauge_geometry(layer: Layer) -> tuple[float, float, float, float, int, int] | None:
    """Centre, radius, stroke and the room left for the value inside a gauge."""
    if layer.w <= 2 or layer.h <= 2:
        return None
    size = min(layer.w, layer.h)
    pad = max(1, round(size * 0.04))
    radius = size / 2 - pad
    if radius < 4:
        return None
    cx = layer.x + layer.w / 2
    cy = layer.y + layer.h / 2
    stroke = max(3, round(radius * 0.28))
    inner = max(4.0, radius - stroke)
    return cx, cy, radius, stroke, max(4, round(inner * 1.8)), max(4, round(inner * 1.1))


def gauge_text_layout(
    layer: Layer, text: str
) -> tuple[int, int, int, int, int] | None:
    """The value's bitmap layout inside a gauge: scale, cx, cy, width, height."""
    geometry = gauge_geometry(layer)
    if geometry is None:
        return None
    cx, cy, _radius, _stroke, max_width, max_height = geometry
    scale = font.fit_scale(text, max_width, MAX_TEXT_SCALE, max_height)
    width = font.text_width(text, scale)
    height = font.text_height(scale)
    return scale, round(cx), round(cy), width, height


def draw_gauge(
    draw: ImageDraw.ImageDraw,
    layer: Layer,
    value: float | None,
    temperature_unit: str = "c",
    draw_value: bool = True,
    draw_unit: bool = True,
) -> None:
    """Dial gauge: a 270° track, a proportional sweep and the value inside.

    ``draw_value`` is off for native backgrounds: the number is sent as a live
    item so it can change on every push.  A temperature's degree and unit stay
    in the artwork in both modes, because no Gate font has a ° glyph.
    """
    geometry = gauge_geometry(layer)
    if geometry is None:
        return
    cx, cy, radius, stroke, _max_width, _max_height = geometry
    box = (cx - radius, cy - radius, cx + radius, cy + radius)
    draw.arc(
        box, GAUGE_START, GAUGE_START + GAUGE_SWEEP, fill=layer.track_color, width=stroke
    )

    span = float(layer.max_value) - float(layer.min_value)
    ratio = 0.0 if value is None or span == 0 else (float(value) - float(layer.min_value)) / span
    ratio = max(0.0, min(1.0, ratio))
    if ratio > 0:
        draw.arc(
            box,
            GAUGE_START,
            GAUGE_START + GAUGE_SWEEP * ratio,
            fill=layer.color,
            width=stroke,
        )

    if is_temperature(layer.metric):
        # The number is live; the degree and unit are baked with the ring so
        # the device never has to find a ° glyph (no Gate font has one).
        layout = gauge_temperature_layout(layer, value, temperature_unit)
        if layout is None:
            return
        if draw_value:
            number_y = layout.y + (
                font.text_height(layout.scale)
                - font.text_height(layout.number_scale)
            ) // 2
            font.draw_text(
                draw,
                (layout.number_x, number_y),
                layout.number,
                layout.number_scale,
                layer.color,
            )
        if draw_unit:
            font.draw_text(
                draw,
                (layout.unit_x, layout.y),
                layout.unit,
                layout.scale,
                layer.color,
            )
        return
    if not draw_value:
        return
    text = format_value(value, layer, temperature_unit)
    if not text:
        return
    layout = gauge_text_layout(layer, text)
    if layout is None:
        return
    scale, _cx, _cy, width, height = layout
    font.draw_text(
        draw,
        (round(cx - width / 2), round(cy - height / 2)),
        text,
        scale,
        layer.color,
    )


def draw_line(
    draw: ImageDraw.ImageDraw,
    layer: Layer,
    samples: list[tuple[float, float | None]],
    temperature_unit: str = "c",
) -> None:
    """History sparkline: past ``history_minutes`` of one metric.

    ``samples`` arrive oldest-first as ``(timestamp, value)``; gaps (``None``)
    break the line instead of being drawn as zero.
    """
    if layer.w <= 1 or layer.h <= 1:
        return
    left, top = layer.x, layer.y
    right, bottom = layer.x + layer.w - 1, layer.y + layer.h - 1
    box = (left, top, right, bottom)
    draw.rectangle(box, fill=layer.track_color)

    points: list[tuple[float, float]] = [
        (stamp, float(value)) for stamp, value in samples if value is not None
    ]
    if not points:
        return

    low = float(layer.min_value)
    high = float(layer.max_value)
    if is_temperature(layer.metric):
        low = to_display(low, temperature_unit)
        high = to_display(high, temperature_unit)
    if high <= low:
        high = low + 1.0

    first = samples[0][0]
    last = samples[-1][0]
    span = max(1e-6, last - first)
    width = max(1, right - left)
    height = max(1, bottom - top)

    def px(stamp: float) -> int:
        return left + min(width, max(0, round((stamp - first) / span * width)))

    def py(raw: float) -> int:
        shown = to_display(raw, temperature_unit) if is_temperature(layer.metric) else raw
        ratio = max(0.0, min(1.0, (shown - low) / (high - low)))
        return bottom - round(ratio * height)

    segment: list[tuple[int, int]] = []
    last_point: tuple[int, int] | None = None

    def flush() -> None:
        if len(segment) > 1:
            draw.line(segment, fill=layer.color, width=1)

    for stamp, value in samples:
        if value is None:
            flush()
            segment = []
            continue
        point = (px(stamp), py(float(value)))
        segment.append(point)
        last_point = point
    flush()

    # mark the newest reading so a flat line still says where "now" is
    if last_point is not None:
        x, y = last_point
        draw.rectangle(
            (max(left, x - 1), max(top, y - 1), min(right, x + 1), min(bottom, y + 1)),
            fill=layer.color,
        )
