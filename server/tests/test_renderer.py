"""Renderer tests: geometry, placeholders and encoders."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PIL import Image

from gate_studio.models import MAX_NATIVE_ITEMS, Background, Layer, Panel, Theme
from gate_studio.native import frames_digest
from gate_studio.render import font, render_all, render_all_frames, render_panel
from gate_studio.render.renderer import (
    encode_jpeg,
    encode_png,
    render_panel_frames,
    render_test_panel,
)


def test_panel_is_128_square_rgb() -> None:
    image = render_panel(Panel(background=Background(color="#101010")))
    assert image.size == (128, 128)
    assert image.mode == "RGB"
    assert image.getpixel((0, 0)) == (16, 16, 16)


def test_number_layer_draws_inside_its_box() -> None:
    layer = Layer.metric_layer("cpu_temp", x=0, y=0, w=128, h=128, scale=6, color="#00FF00")
    panel = Panel(background=Background(color="#000000"), layers=[layer])
    image = render_panel(panel, {"cpu_temp": 64})
    palette = dict((color, count) for count, color in image.getcolors(maxcolors=1 << 20) or [])
    assert palette.get((0, 255, 0), 0) > 50
    # nothing was painted into the bottom rows for a single line
    assert image.getpixel((0, 127)) == (0, 0, 0)


def test_missing_metric_renders_placeholder_not_a_number() -> None:
    layer = Layer.metric_layer("gpu_temp", y=20, w=128, h=30, scale=2)
    panel = Panel(background=Background(color="#000000"), layers=[layer])
    with_value = render_panel(panel, {"gpu_temp": 55})
    missing = render_panel(panel, {"gpu_temp": None})
    absent = render_panel(panel, {})
    assert missing.tobytes() != with_value.tobytes()
    assert missing.tobytes() == absent.tobytes()


def test_bar_fills_proportionally() -> None:
    layer = Layer.metric_layer(
        "cpu_percent", widget="bar", x=0, y=64, w=128, h=8, color="#FFFFFF", track_color="#333333"
    )
    panel = Panel(background=Background(color="#000000"), layers=[layer])
    half = render_panel(panel, {"cpu_percent": 50})
    assert half.getpixel((10, 68)) == (255, 255, 255)
    assert half.getpixel((120, 68)) == (51, 51, 51)

    full = render_panel(panel, {"cpu_percent": 250})
    assert full.getpixel((120, 68)) == (255, 255, 255)


def test_gauge_sweeps_with_the_value() -> None:
    layer = Layer.metric_layer(
        "cpu_percent",
        widget="gauge",
        x=0,
        y=0,
        w=128,
        h=128,
        color="#FFFFFF",
        track_color="#404040",
    )
    panel = Panel(background=Background(color="#000000"), layers=[layer])
    empty = render_panel(panel, {"cpu_percent": 0})
    full = render_panel(panel, {"cpu_percent": 100})

    def pixels(image: Image.Image) -> dict[tuple[int, int, int], int]:
        return {(color): count for count, color in image.getcolors(maxcolors=1 << 20) or []}

    empty_pixels = pixels(empty)
    full_pixels = pixels(full)
    # The unfilled track is always visible; the white sweep only grows.
    assert empty_pixels.get((64, 64, 64), 0) > 100
    assert full_pixels.get((255, 255, 255), 0) > empty_pixels.get((255, 255, 255), 0)


def test_native_artwork_keeps_units_but_not_live_numbers() -> None:
    """The hosted background carries the ring, its sweep and a temperature's
    degree/unit, but never the values that travel as live items."""
    gauge = Layer.metric_layer(
        "ram_percent",
        widget="gauge",
        x=0,
        y=0,
        w=128,
        h=128,
        color="#FFFFFF",
        track_color="#404040",
    )
    panel = Panel(background=Background(color="#000000"), layers=[gauge])

    def white(image: Image.Image) -> int:
        return sum(
            count
            for count, color in image.getcolors(maxcolors=1 << 20) or []
            if color == (255, 255, 255)
        )

    full = render_panel(panel, {"ram_percent": 50}, live_marks=True)
    native = render_panel(panel, {"ram_percent": 50}, static_only=True, live_marks=True)

    def track(image: Image.Image) -> int:
        return sum(
            count
            for count, color in image.getcolors(maxcolors=1 << 20) or []
            if color == (64, 64, 64)
        )

    assert track(native) > 100  # the ring track is still baked
    assert white(native) == 0  # the sweep is a live marker, not artwork
    assert white(full) > 0  # the preview draws the value and its live marker

    temperature = Panel(
        background=Background(color="#000000"),
        layers=[Layer.metric_layer("cpu_temp", x=10, y=20, w=60, h=40, scale=3)],
    )
    baked = render_panel(temperature, {"cpu_temp": 44}, static_only=True)
    assert white(baked) > 0  # the ° and the unit are baked
    assert white(baked) < white(render_panel(temperature, {"cpu_temp": 44}))

    hidden = Panel(
        background=Background(color="#000000"),
        layers=[
            Layer.metric_layer(
                "cpu_temp", x=10, y=20, w=60, h=40, scale=3, visible=False
            )
        ],
    )
    assert set(render_panel(hidden, {"cpu_temp": 44}, static_only=True).getdata()) == {
        (0, 0, 0)
    }


def test_temperature_beyond_the_native_item_limit_bakes_no_unit() -> None:
    """The device drops text IDs above 39, so a temperature there must not
    leave a floating °C in the artwork."""
    layers = [
        Layer.metric_layer("cpu_percent", x=0, y=0, w=1, h=1, visible=False)
        for _ in range(MAX_NATIVE_ITEMS)
    ]
    layers.append(Layer.metric_layer("cpu_temp", x=10, y=20, w=26, h=15))
    panel = Panel(background=Background(color="#000000"), layers=layers)
    assert set(render_panel(panel, {"cpu_temp": 44}, static_only=True).getdata()) == {
        (0, 0, 0)
    }


def test_large_decimal_temperature_is_capped_to_the_decimal_face() -> None:
    """448 and 522 have no '.' glyph, so a decimal temperature cannot grow
    past the 420 face; the baked unit must match the number's height."""
    from gate_studio.render import widgets

    layer = Layer.metric_layer(
        "cpu_temp", x=0, y=0, w=128, h=128, scale=4, auto_scale=False, decimals=1
    )
    plan = widgets.number_temperature_layout(layer, 46.5)
    assert plan.scale == 2
    assert plan.unit == "°C"


def test_line_artwork_is_independent_of_live_values() -> None:
    """With live marks a line's series and a gauge's sweep are text, so their
    values cannot change the hosted artwork; the baked degree/unit still can."""
    panel = Panel(
        background=Background(color="#000000"),
        layers=[
            Layer.metric_layer("cpu_temp", x=10, y=10, w=40, h=16),
            Layer.metric_layer("cpu_percent", x=60, y=10, w=40, h=16),
            Layer.metric_layer(
                "ram_percent", widget="gauge", x=20, y=40, w=48, h=48
            ),
            Layer.metric_layer("cpu_percent", widget="line", x=0, y=96, w=64, h=24),
        ],
    )
    base = {"cpu_temp": 33.0, "cpu_percent": 17.0, "ram_percent": 30.0}

    def digest(**values: float):
        return frames_digest(
            render_panel_frames(
                panel, {**base, **values}, static_only=True, live_marks=True
            )
        )

    first = digest()
    assert digest(cpu_temp=55.0) == first
    assert digest(cpu_percent=90.0) == first
    # The gauge's marker is an item, so a new reading keeps the same plate.
    assert digest(ram_percent=60.0) == first
    # The degree/unit is pixels, so changing C to F must redraw the artwork.
    fahrenheit = frames_digest(
        render_panel_frames(
            panel, base, static_only=True, temperature_unit="f", live_marks=True
        )
    )
    assert fahrenheit != first


def test_baked_temperature_unit_does_not_move_with_the_number() -> None:
    """The unit is baked, so only the number shifts as its width changes."""
    from gate_studio.render import widgets

    layer = Layer.metric_layer(
        "cpu_temp", x=31, y=29, w=26, h=15, align="center"
    )
    one = widgets.number_temperature_layout(layer, 9.0)
    two = widgets.number_temperature_layout(layer, 47.0)
    assert one.unit == two.unit == "°C"
    assert one.unit_x == two.unit_x
    assert one.number_x > two.number_x
    # Two digits end one pixel before the baked unit, like the editor text.
    assert two.number_x + 11 == two.unit_x - 1


def test_clock_layer_uses_current_time() -> None:
    layer = Layer(kind="text", source="clock", x=4, y=4, w=120, h=30, scale=3, color="#FFAA00")
    panel = Panel(background=Background(color="#000000"), layers=[layer])
    image = render_panel(panel, now=datetime(2026, 11, 13, 9, 41))
    palette = dict((color, count) for count, color in image.getcolors(maxcolors=1 << 20) or [])
    assert palette.get((255, 170, 0), 0) > 20


def test_background_image_is_fitted(tmp_path: Path) -> None:
    source = Image.new("RGB", (256, 64), (200, 10, 10))
    (tmp_path / "wide.png").write_bytes(encode_png(source))
    panel = Panel(background=Background(kind="image", image="wide.png", fit="stretch"))
    image = render_panel(panel, media_dir=tmp_path)
    assert image.getpixel((64, 64))[0] > 150
    assert image.getpixel((64, 64))[1] < 60


def test_animated_gif_background_keeps_its_frames(tmp_path: Path) -> None:
    frames = [
        Image.new("RGB", (128, 128), (200, 10, 10)),
        Image.new("RGB", (128, 128), (10, 10, 200)),
    ]
    frames[0].save(
        tmp_path / "loop.gif",
        save_all=True,
        append_images=frames[1:],
        duration=[120, 180],
        loop=0,
    )
    panel = Panel(background=Background(kind="image", image="loop.gif", fit="stretch"))
    rendered = render_all_frames(
        Theme(panels=[panel, Panel(), Panel(), Panel(), Panel()]),
        media_dir=tmp_path,
    )[0]
    assert len(rendered) == 2
    assert [delay for _image, delay in rendered] == [120, 180]
    assert rendered[0][0].getpixel((64, 64)) != rendered[1][0].getpixel((64, 64))


def test_missing_background_file_falls_back_to_colour(tmp_path: Path) -> None:
    panel = Panel(background=Background(kind="image", image="nope.png", color="#123456"))
    assert render_panel(panel, media_dir=tmp_path).getpixel((0, 0)) == (0x12, 0x34, 0x56)


def test_theme_renders_five_panels() -> None:
    theme = Theme(name="x")
    theme.panels[2].layers.append(Layer.metric_layer("ram_percent", y=40, scale=2))
    images = render_all(theme, {"ram_percent": 42})
    assert len(images) == 5
    assert images[2].tobytes() != images[0].tobytes()


def test_fit_scale_shrinks_long_text() -> None:
    assert font.fit_scale("12", 128, 8) == 8
    assert font.fit_scale("123456789", 128, 8) < 8
    assert font.fit_scale("123456789012345678901234", 128, 8) == 1


def test_encoders() -> None:
    image = render_test_panel(0)
    assert encode_png(image).startswith(b"\x89PNG")
    assert encode_jpeg(image).startswith(b"\xff\xd8")
    assert len(encode_jpeg(image)) < 12_000


def test_auto_scaled_text_grows_to_fill_its_box() -> None:
    auto = Layer.metric_layer("cpu_percent", x=0, y=0, w=124, h=60, scale=1, auto_scale=True)
    fixed = Layer.metric_layer("cpu_percent", x=0, y=0, w=124, h=60, scale=1)
    auto_image = render_panel(Panel(background=Background(color="#000000"), layers=[auto]), {"cpu_percent": 88})
    fixed_image = render_panel(Panel(background=Background(color="#000000"), layers=[fixed]), {"cpu_percent": 88})

    def white_pixels(image: Image.Image) -> int:
        palette = dict((color, count) for count, color in image.getcolors(maxcolors=1 << 20) or [])
        return palette.get((255, 255, 255), 0)

    assert white_pixels(auto_image) > white_pixels(fixed_image) * 3
    # the glyphs still stay inside the layer box
    assert auto_image.getpixel((0, 127)) == (0, 0, 0)


def test_auto_scaled_label_respects_box_height() -> None:
    short = Layer(kind="text", source="static", text="GPU", x=0, y=0, w=124, h=14, auto_scale=True)
    tall = Layer(kind="text", source="static", text="GPU", x=0, y=0, w=124, h=56, auto_scale=True)
    panel = lambda layer: Panel(background=Background(color="#000000"), layers=[layer])
    short_rows = [y for y in range(128) if any(render_panel(panel(short)).getpixel((x, y)) != (0, 0, 0) for x in range(128))]
    tall_rows = [y for y in range(128) if any(render_panel(panel(tall)).getpixel((x, y)) != (0, 0, 0) for x in range(128))]
    assert len(tall_rows) > len(short_rows)
    assert max(tall_rows) <= 56


def test_line_widget_draws_history_within_its_window() -> None:
    layer = Layer.metric_layer(
        "cpu_percent", widget="line", x=0, y=0, w=64, h=32,
        color="#00FF00", track_color="#111111", history_minutes=10,
    )
    panel = Panel(background=Background(color="#000000"), layers=[layer])
    now = datetime(2026, 1, 1, 12, 0, 0)
    recent = [(now.timestamp() - 300 + i * 60, value) for i, value in enumerate([10, 40, 80, 20, 60])]
    image = render_panel(panel, {"cpu_percent": 60}, now=now, history={"cpu_percent": recent})
    palette = dict((color, count) for count, color in image.getcolors(maxcolors=1 << 20) or [])
    assert palette.get((0, 255, 0), 0) > 10
    assert image.getpixel((0, 0)) == (0x11, 0x11, 0x11)

    # samples older than the window are ignored: just the empty track remains
    old = [(now.timestamp() - 3600, 10), (now.timestamp() - 3500, 90)]
    stale = render_panel(panel, {"cpu_percent": 60}, now=now, history={"cpu_percent": old})
    stale_palette = dict((color, count) for count, color in stale.getcolors(maxcolors=1 << 20) or [])
    assert stale_palette.get((0, 255, 0), 0) == 0


def test_line_chart_uses_the_old_filled_plot_style() -> None:
    """Restore the original chart look: a Track-colour plot with a 1 px line."""
    layer = Layer.metric_layer(
        "cpu_percent",
        widget="line",
        x=0,
        y=0,
        w=64,
        h=32,
        color="#FFFFFF",
        track_color="#FF0000",
    )
    panel = Panel(background=Background(color="#000000"), layers=[layer])
    now = datetime(2026, 1, 1, 12, 0, 0)
    samples = [(now.timestamp() - 60, 50.0), (now.timestamp(), 50.0)]
    image = render_panel(
        panel, {"cpu_percent": 50}, now=now, history={"cpu_percent": samples}
    )

    assert image.getpixel((0, 0)) == (0xFF, 0, 0)  # filled track
    assert image.getpixel((32, 24)) == (0xFF, 0, 0)  # the old plot, not transparent
    # The old style is a 1 px line directly on the track, with no dark
    # underlay, and a small newest-point dot.
    assert image.getpixel((10, 15)) == (255, 255, 255)  # line
    assert image.getpixel((10, 14)) == (0xFF, 0, 0)  # no underlay above
    assert image.getpixel((10, 16)) == (0xFF, 0, 0)  # no underlay below
    assert image.getpixel((63, 15)) == (255, 255, 255)  # newest point
    assert image.getpixel((62, 14)) == (255, 255, 255)  # dot edge
    assert image.getpixel((62, 16)) == (255, 255, 255)  # dot edge
    assert (5, 5, 5) not in [
        color for _count, color in image.getcolors(maxcolors=1 << 20) or []
    ]


def test_line_widget_skips_gaps_instead_of_drawing_zero() -> None:
    layer = Layer.metric_layer("ram_percent", widget="line", x=0, y=0, w=64, h=32, color="#FF0000")
    panel = Panel(background=Background(color="#000000"), layers=[layer])
    now = datetime(2026, 1, 1, 12, 0, 0)
    samples = [(now.timestamp() - 120, 90), (now.timestamp() - 60, None), (now.timestamp(), 10)]
    image = render_panel(panel, {}, now=now, history={"ram_percent": samples})
    reds = sum(count for count, color in image.getcolors(maxcolors=1 << 20) or [] if color == (255, 0, 0))
    assert 0 < reds < 80  # two dots, no line across the gap


def test_temperature_number_matches_the_editor_text_render() -> None:
    """A baked temperature must look exactly like the editor's own text: same
    bitmap font, same scale, and the °C unit included."""
    temperature = Panel(
        background=Background(color="#000000"),
        layers=[
            Layer.metric_layer(
                "cpu_temp", x=10, y=20, w=26, h=15, scale=3, auto_scale=False
            )
        ],
    )
    label = Panel(
        background=Background(color="#000000"),
        layers=[
            Layer(
                kind="text",
                text="44°C",
                source="static",
                x=10,
                y=20,
                w=26,
                h=15,
                scale=3,
                auto_scale=False,
            )
        ],
    )
    baked = render_panel(temperature, {"cpu_temp": 44})
    typed = render_panel(label, {})
    assert baked.tobytes() == typed.tobytes()


def test_missing_readings_empty_every_widget() -> None:
    """The offline frame must zero the baked widgets, not just the numbers."""
    panel = Panel(
        background=Background(color="#000000"),
        layers=[
            Layer.metric_layer(
                "cpu_percent",
                widget="bar",
                x=0,
                y=64,
                w=100,
                h=8,
                color="#FFFFFF",
                track_color="#333333",
            ),
            Layer.metric_layer("ram_percent", widget="gauge", x=64, y=0, w=60, h=60),
            Layer.metric_layer("cpu_temp", widget="number", x=4, y=4, w=44, h=16),
        ],
    )
    offline = render_panel(panel, {})
    live = render_panel(panel, {"cpu_percent": 80, "ram_percent": 80, "cpu_temp": 44})

    assert live.getpixel((10, 68)) == (255, 255, 255)
    assert offline.getpixel((10, 68)) == (51, 51, 51)
    assert offline.getpixel((90, 68)) == (51, 51, 51)
    assert offline.tobytes() != live.tobytes()


def test_fahrenheit_changes_a_temperature_layer() -> None:
    layer = Layer.metric_layer("cpu_temp", x=0, y=0, w=128, h=40, scale=4, auto_scale=True)
    panel = Panel(background=Background(color="#000000"), layers=[layer])
    celsius = render_panel(panel, {"cpu_temp": 60}, temperature_unit="c")
    fahrenheit = render_panel(panel, {"cpu_temp": 60}, temperature_unit="f")
    assert celsius.tobytes() != fahrenheit.tobytes()
