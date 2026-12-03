"""Widget painters: number, bar, gauge and line, plus text/clock/date."""

from __future__ import annotations

from datetime import datetime

from PIL import ImageDraw

from ..models import Layer
from ..units import display_unit, is_temperature, to_display
from . import font

MISSING = "--"
MAX_TEXT_SCALE = 8
#: A gauge sweeps 270° clockwise, starting at the lower-left and ending
#: at the lower-right, which leaves room for the value above the gap.
GAUGE_START = 135.0
GAUGE_SWEEP = 270.0


def format_value(value: float | None, layer: Layer, temperature_unit: str = "c") -> str:
    """Render a metric value, or a visible placeholder when it is unavailable."""
    if value is None:
        return MISSING
    try:
        number = float(value)
    except (TypeError, ValueError):
        return MISSING
    if is_temperature(layer.metric):
        number = to_display(number, temperature_unit)
    decimals = max(0, min(3, int(layer.decimals)))
    return f"{number:.{decimals}f}{display_unit(layer, temperature_unit)}"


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


def draw_number(
    draw: ImageDraw.ImageDraw,
    layer: Layer,
    value: float | None,
    now: datetime,
    temperature_unit: str = "c",
) -> None:
    text = text_for(layer, value, now, temperature_unit)
    if not text:
        return
    preferred = MAX_TEXT_SCALE if layer.auto_scale else layer.scale
    scale = font.fit_scale(text, layer.w, max(1, preferred), layer.h)
    x = _aligned_x(layer, text, scale)
    y = layer.y + max(0, (layer.h - font.text_height(scale)) // 2)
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


def draw_gauge(
    draw: ImageDraw.ImageDraw,
    layer: Layer,
    value: float | None,
    temperature_unit: str = "c",
) -> None:
    """Dial gauge: a 270° track, a proportional sweep and the value inside."""
    if layer.w <= 2 or layer.h <= 2:
        return
    size = min(layer.w, layer.h)
    pad = max(1, round(size * 0.04))
    radius = size / 2 - pad
    if radius < 4:
        return
    cx = layer.x + layer.w / 2
    cy = layer.y + layer.h / 2
    box = (cx - radius, cy - radius, cx + radius, cy + radius)
    stroke = max(3, round(radius * 0.28))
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

    text = format_value(value, layer, temperature_unit)
    inner = max(4.0, radius - stroke)
    max_width = max(4, round(inner * 1.8))
    max_height = max(4, round(inner * 1.1))
    scale = font.fit_scale(text, max_width, MAX_TEXT_SCALE, max_height)
    width = font.text_width(text, scale)
    height = font.text_height(scale)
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
