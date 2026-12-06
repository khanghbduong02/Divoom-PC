"""Draws a whole 128x128 panel headlessly, then encodes it for the device.

Rendering app-side (instead of the device's text commands) is what buys free
positioning, arbitrary fonts and gauges — the panel just receives one JPEG.
"""

from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw

from ..models import MAX_NATIVE_ITEMS, Layer, Panel, Theme, is_native_layer
from ..units import is_temperature
from . import backgrounds, font, widgets

PANEL_SIZE = 128


def parse_color(value: str) -> tuple[int, int, int]:
    text = value.strip().lstrip("#")
    if len(text) != 6:
        return (255, 255, 255)
    try:
        return (int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))
    except ValueError:
        return (255, 255, 255)


History = dict[str, list[tuple[float, float | None]]]


def _draw_layer(
    draw: ImageDraw.ImageDraw,
    layer: Layer,
    values: dict[str, float | None],
    now: datetime,
    history: History,
    temperature_unit: str,
    draw_gauge_value: bool = True,
    draw_unit: bool = True,
    draw_shapes: bool = True,
    draw_marks: bool = False,
) -> None:
    if not layer.visible:
        return
    value = values.get(layer.metric) if layer.kind == "metric" else None
    if layer.kind == "metric" and layer.widget == "gauge":
        # The ring stays in the artwork; the value is a live native item.  For
        # a temperature the degree/unit is artwork even when the value is not.
        widgets.draw_gauge(
            draw,
            layer,
            value,
            temperature_unit,
            draw_value=draw_gauge_value,
            draw_unit=draw_unit,
            draw_sweep=draw_shapes,
        )
        if draw_marks:
            point = widgets.gauge_point(layer, value)
            if point is not None:
                x, y = point
                draw.rectangle(
                    (round(x) - widgets.DASH_HALF_WIDTH, round(y), round(x) + widgets.DASH_HALF_WIDTH, round(y)),
                    fill=layer.color,
                )
    elif layer.kind == "metric" and layer.widget == "bar":
        widgets.draw_bar(draw, layer, value, draw_fill=draw_shapes)
        if draw_marks:
            cells = widgets.bar_fill_cells(layer, value)
            if cells > 0:
                top = layer.y + max(
                    0, (layer.h - widgets.BAR_HEIGHT) // 2
                )
                draw.rectangle(
                    (
                        layer.x,
                        top,
                        layer.x + cells * widgets.BAR_CELL - 1,
                        top + widgets.BAR_HEIGHT - 1,
                    ),
                    fill=layer.color,
                )
    elif layer.kind == "metric" and layer.widget == "line":
        cutoff = now.timestamp() - max(1, layer.history_minutes) * 60
        samples = [
            (stamp, item) for stamp, item in history.get(layer.metric, []) if stamp >= cutoff
        ]
        widgets.draw_line(
            draw, layer, samples, temperature_unit, draw_series=draw_shapes
        )
        if draw_marks:
            # The preview shows the same filled area the device receives, so
            # the editor cannot promise a line the Gate will not draw.
            for left, y, text in widgets.line_rows(
                layer,
                widgets.line_points(layer, samples, temperature_unit),
                widgets.line_mark_limit(layer),
            ):
                top = y - widgets.LINE_BLOCK_HEIGHT // 2
                for index, cell in enumerate(text):
                    if cell != widgets.LINE_BLOCK:
                        continue
                    start = left + index * widgets.LINE_CELL
                    draw.rectangle(
                        (
                            start,
                            top,
                            start + widgets.LINE_CELL - 1,
                            top + widgets.LINE_BLOCK_HEIGHT - 1,
                        ),
                        fill=layer.color,
                    )
    else:
        widgets.draw_number(draw, layer, value, now, temperature_unit)


def render_panel_frames(
    panel: Panel,
    values: dict[str, float | None] | None = None,
    media_dir: Path | None = None,
    now: datetime | None = None,
    *,
    history: History | None = None,
    temperature_unit: str = "c",
    static_only: bool = False,
    live_marks: bool = False,
    max_frames: int = 40,
) -> list[tuple[Image.Image, int]]:
    """Render one panel, preserving an animated GIF background.

    A still background produces one ``(image, delay_ms)`` pair.  An animated
    GIF is fitted frame-by-frame and keeps its delays; native text is still
    drawn by the device on top of the hosted GIF.
    """
    values = values or {}
    now = now or datetime.now()
    history = history or {}
    background = panel.background
    base_color = parse_color(background.color)

    sources: list[tuple[Image.Image | None, int]] = [(None, 100)]
    if background.kind == "image":
        sources = backgrounds.load_animation(
            media_dir, background.image, max_frames=max_frames
        ) or sources

    rendered: list[tuple[Image.Image, int]] = []
    for source, delay in sources:
        if source is None:
            canvas = Image.new("RGB", (PANEL_SIZE, PANEL_SIZE), base_color)
        else:
            canvas = backgrounds.fit_image(
                source,
                (PANEL_SIZE, PANEL_SIZE),
                background.fit,
                background=base_color,
            )
            canvas = backgrounds.dim(canvas, background.dim)

        draw = ImageDraw.Draw(canvas)
        for index, layer in enumerate(panel.layers):
            if static_only and is_native_layer(layer):
                # These become native text items on the device.  Leaving them
                # out keeps the background free of stale duplicate values.
                # A temperature's degree and unit are the exception: they are
                # pixels in the artwork because no Gate font has a ° glyph,
                # while only the number is a live item.
                if (
                    layer.visible
                    and index + 1 <= MAX_NATIVE_ITEMS
                    and layer.kind == "metric"
                    and layer.widget == "number"
                    and is_temperature(layer.metric)
                ):
                    widgets.draw_temperature_unit(
                        draw,
                        layer,
                        values.get(layer.metric),
                        temperature_unit,
                    )
                continue
            _draw_layer(
                draw,
                layer,
                values,
                now,
                history,
                temperature_unit,
                draw_gauge_value=not static_only,
                draw_unit=not (
                    static_only and index + 1 > MAX_NATIVE_ITEMS
                ),
                # With live marks the plate carries only each chart's track;
                # the gauge marker, bar fill and line series arrive as items.
                # The preview draws the same marks so the editor matches the
                # Gate.
                draw_shapes=not live_marks,
                draw_marks=live_marks and not static_only,
            )
        rendered.append((canvas, delay))
    return rendered


def render_panel(
    panel: Panel,
    values: dict[str, float | None] | None = None,
    media_dir: Path | None = None,
    now: datetime | None = None,
    *,
    history: History | None = None,
    temperature_unit: str = "c",
    static_only: bool = False,
    live_marks: bool = False,
) -> Image.Image:
    """Render the first frame, used by the live editor preview."""
    return render_panel_frames(
        panel,
        values,
        media_dir,
        now,
        history=history,
        temperature_unit=temperature_unit,
        static_only=static_only,
        live_marks=live_marks,
        max_frames=1,
    )[0][0]


def render_all(
    theme: Theme,
    values: dict[str, float | None] | None = None,
    media_dir: Path | None = None,
    now: datetime | None = None,
    *,
    history: History | None = None,
    temperature_unit: str = "c",
    static_only: bool = False,
    live_marks: bool = False,
) -> list[Image.Image]:
    now = now or datetime.now()
    return [
        render_panel(
            panel,
            values,
            media_dir,
            now,
            history=history,
            temperature_unit=temperature_unit,
            static_only=static_only,
            live_marks=live_marks,
        )
        for panel in theme.panels
    ]


def render_all_frames(
    theme: Theme,
    values: dict[str, float | None] | None = None,
    media_dir: Path | None = None,
    now: datetime | None = None,
    *,
    history: History | None = None,
    temperature_unit: str = "c",
    static_only: bool = False,
    live_marks: bool = False,
    max_frames: int = 40,
) -> list[list[tuple[Image.Image, int]]]:
    """Render every panel while preserving animated backgrounds."""
    now = now or datetime.now()
    return [
        render_panel_frames(
            panel,
            values,
            media_dir,
            now,
            history=history,
            temperature_unit=temperature_unit,
            static_only=static_only,
            live_marks=live_marks,
            max_frames=max_frames,
        )
        for panel in theme.panels
    ]


def encode_png(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def encode_jpeg(image: Image.Image, quality: int = 88) -> bytes:
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="JPEG", quality=quality, subsampling=0)
    return buffer.getvalue()


def render_test_panel(index: int, color: str = "#00D1FF") -> Image.Image:
    """The M1 proof image: panel index on a coloured tile."""
    tile = Image.new("RGB", (PANEL_SIZE, PANEL_SIZE), "#0B0B0B")
    draw = ImageDraw.Draw(tile)
    tint = parse_color(color)
    draw.rectangle((0, 0, PANEL_SIZE - 1, PANEL_SIZE - 1), outline=tint, width=3)
    label = str(index + 1)
    scale = font.fit_scale(label, PANEL_SIZE - 24, 12, PANEL_SIZE - 24)
    width = font.text_width(label, scale)
    height = font.text_height(scale)
    font.draw_text(
        draw,
        ((PANEL_SIZE - width) // 2, (PANEL_SIZE - height) // 2),
        label,
        scale,
        color,
    )
    return tile
