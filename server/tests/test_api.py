"""API tests driven through the ASGI app, with a throwaway data folder."""

from __future__ import annotations

import io
import json
import time
from datetime import datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from gate_studio.api import (
    _active_native_panels,
    _missing_native_panels,
    _native_background_due,
    _push,
    _setup_native,
    _update_native,
    create_app,
)
from gate_studio.config import ConfigStore
from gate_studio.device.external import ExternalSnapshot
from gate_studio.library import SavedLibrary
from gate_studio.models import Background, Layer, Panel, PausedPanel
from gate_studio.native import NativePanel
from gate_studio.update import UpdateError, UpdateInfo


@pytest.fixture()
def store(tmp_path: Path) -> ConfigStore:
    return ConfigStore(tmp_path / "data")


@pytest.fixture()
def client(store: ConfigStore):
    app = create_app(store, static_dir=tmp_path_missing())
    with TestClient(app) as test_client:
        test_client.headers.update({"Authorization": f"Bearer {store.token()}"})
        # Most API tests exercise the JPEG/native fallback; the frame path
        # has its own focused tests.
        test_client.app.state.gate.config.settings.allow_lan = False
        test_client.app.state.gate.config.settings.smooth_live = False
        yield test_client


def tmp_path_missing() -> Path:
    return Path(__file__).parent / "no-such-static-dir"


def test_health_requires_token(client: TestClient, store: ConfigStore) -> None:
    anonymous = TestClient(client.app)
    assert anonymous.get("/api/health").status_code == 401
    assert anonymous.get(f"/api/health?token={store.token()}").status_code == 200


def test_health_reports_version_and_device(client: TestClient) -> None:
    body = client.get("/api/health").json()
    assert body["ok"] is True
    assert body["device"]["configured"] is False


def test_startup_restores_external_pauses(store: ConfigStore) -> None:
    config = store.load()
    config.paused_panels = [
        PausedPanel(panel=0, source="external", reason="Divoom app"),
        PausedPanel(panel=1, source="manual", reason="keep this off"),
    ]
    config.settings.restore_on_start = True
    store.save(config)

    app = create_app(store, static_dir=tmp_path_missing())
    with TestClient(app) as test_client:
        test_client.headers.update({"Authorization": f"Bearer {store.token()}"})
        paused = test_client.app.state.gate.paused_snapshot()

    assert [(item["panel"], item["source"]) for item in paused] == [(1, "manual")]


def test_rediscovery_follows_a_changed_device_address(
    client: TestClient, monkeypatch
) -> None:
    from gate_studio.device import ProbeOutcome

    state = client.app.state.gate
    state.config.device.host = "192.0.2.1"
    state.config.device.port = 9000
    state.config.device.protocol = "hw402"
    state.config.device.device_id = 123

    monkeypatch.setattr(
        "gate_studio.api.discover_cloud",
        lambda timeout=4.0: [{"ip": "192.0.2.9", "device_id": 123}],
    )
    monkeypatch.setattr(
        "gate_studio.api.probe_endpoint",
        lambda host, protocol, token, timeout: ProbeOutcome(
            host=host,
            port=9000,
            protocol=protocol,
            ok=True,
            kind="ok",
            message="ok",
        ),
    )

    assert state.maybe_rediscover() is True
    assert state.config.device.host == "192.0.2.9"
    assert state.config.device.port == 9000


def test_rediscovery_scans_the_lan_when_cloud_discovery_is_empty(
    client: TestClient, monkeypatch
) -> None:
    from gate_studio.device import ProbeOutcome

    state = client.app.state.gate
    state.config.device.host = "192.0.2.1"
    state.config.device.port = 9000
    state.config.device.protocol = "hw402"
    state.config.device.device_id = 123

    monkeypatch.setattr("gate_studio.api.discover_cloud", lambda timeout=4.0: [])
    monkeypatch.setattr("gate_studio.api.local_prefixes", lambda: ["192.0.2"])
    monkeypatch.setattr(
        "gate_studio.api.scan_subnet",
        lambda prefix, token, timeout=0.8: [
            ProbeOutcome(
                host="192.0.2.9",
                port=9000,
                protocol="hw402",
                ok=True,
                kind="ok",
                message="ok",
                raw="{'DeviceId': 123}",
            )
        ],
    )
    monkeypatch.setattr(
        "gate_studio.api.probe_endpoint",
        lambda host, protocol, token, timeout: ProbeOutcome(
            host=host,
            port=9000,
            protocol=protocol,
            ok=True,
            kind="ok",
            message="ok",
        ),
    )

    assert state.maybe_rediscover() is True
    assert state.config.device.host == "192.0.2.9"


def test_slow_device_reset_does_not_block_startup(store: ConfigStore, monkeypatch) -> None:
    config = store.load()
    config.device.host = "192.0.2.1"
    config.device.port = 9000
    config.device.protocol = "hw402"
    config.device.device_id = 123
    config.settings.auto_push = False
    config.settings.external_watch = False
    store.save(config)

    reset_started = Event()
    release_reset = Event()

    def slow_reset(_state) -> None:  # noqa: ANN001 - test double
        reset_started.set()
        release_reset.wait(timeout=5)

    monkeypatch.setattr("gate_studio.api._reset_pic_ids_on_start", slow_reset)
    app = create_app(store, static_dir=tmp_path_missing())
    started_at = time.monotonic()
    try:
        with TestClient(app) as test_client:
            assert time.monotonic() - started_at < 2.5
            assert reset_started.wait(timeout=1.0)
            test_client.headers.update({"Authorization": f"Bearer {store.token()}"})
            assert test_client.get("/api/health").status_code == 200
            release_reset.set()
    finally:
        release_reset.set()


def test_theme_round_trip(client: TestClient) -> None:
    theme = client.get("/api/theme").json()["theme"]
    assert len(theme["panels"]) == 5

    theme["panels"][1]["layers"].append(
        Layer.metric_layer("gpu_temp", y=10, scale=3).model_dump(mode="json")
    )
    theme["panels"][1]["background"]["color"] = "#123456"
    response = client.put("/api/theme", json=theme)
    assert response.status_code == 200

    stored = client.get("/api/theme").json()["theme"]
    assert stored["panels"][1]["background"]["color"] == "#123456"
    assert stored["panels"][1]["layers"][0]["metric"] == "gpu_temp"


def test_theme_rejects_unknown_metric(client: TestClient) -> None:
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["layers"] = [{"kind": "metric", "metric": "moon_phase"}]
    assert client.put("/api/theme", json=theme).status_code == 422


def test_presets_list_and_apply(client: TestClient) -> None:
    presets = client.get("/api/presets").json()["presets"]
    ids = {preset["id"] for preset in presets}
    assert {"nvidia-hud", "minimal-mono", "retro-terminal"} <= ids

    applied = client.post("/api/presets/nvidia-hud/apply")
    assert applied.status_code == 200
    theme = applied.json()["theme"]
    assert theme["name"] == "NVIDIA HUD"
    assert len(theme["panels"][0]["layers"]) >= 2
    assert client.post("/api/presets/nope/apply").status_code == 404


def test_send_without_device_explains_the_problem(client: TestClient) -> None:
    # Send all skips untouched empty panels, so give panel 1 something to send.
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["background"]["color"] = "#112233"
    assert client.put("/api/theme", json=theme).status_code == 200

    response = client.post("/api/send")
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["kind"] == "not_configured"
    assert "wizard" in (error["hint"] or "").lower()


def test_editing_the_draft_does_not_change_the_applied_design(client: TestClient) -> None:
    state = client.app.state.gate
    original = state.applied_theme.panels[0].background.color

    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["background"]["color"] = "#123456"
    assert client.put("/api/theme", json=theme).status_code == 200

    assert state.config.theme.panels[0].background.color == "#123456"
    assert state.applied_theme.panels[0].background.color == original


def test_send_applies_only_the_requested_panel(client: TestClient, monkeypatch) -> None:
    state = client.app.state.gate
    before_other = state.applied_theme.panels[0].background.color

    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["background"]["color"] = "#AAAAAA"
    theme["panels"][1]["background"]["color"] = "#BBBBBB"
    assert client.put("/api/theme", json=theme).status_code == 200

    monkeypatch.setattr("gate_studio.api._push", lambda *args, **kwargs: [])
    response = client.post("/api/send", json={"panels": [1]})
    assert response.status_code == 200

    assert state.applied_theme.panels[0].background.color == before_other
    assert state.applied_theme.panels[1].background.color == "#BBBBBB"


def test_send_clears_old_overlays_before_a_smooth_frame(
    client: TestClient, monkeypatch
) -> None:
    """Apply/Send all owns the screen even if the external watcher has not paused
    it: it must re-clear any surviving item list before the first frame."""
    state = client.app.state.gate
    state.config.settings.native_stats = True
    state.config.settings.allow_lan = True
    state.config.settings.smooth_live = True
    # An old item list may still be on the Gate after an Apply.

    class SmoothTransport:
        def __init__(self) -> None:
            self.events: list[tuple[str, int]] = []

        def clear_text(self, panel: int) -> None:
            self.events.append(("clear", panel))

        def send_frame(self, payload, panels, pic_id, timeout=None):
            self.events.append(("frame", panels[0]))
            return {"error_code": 0}

    transport = SmoothTransport()
    state.transport = lambda: transport  # type: ignore[method-assign]
    monkeypatch.setattr("gate_studio.api._lan_ip", lambda: "192.168.0.10")

    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][4]["layers"] = [
        {
            "id": "temp",
            "kind": "metric",
            "metric": "cpu_temp",
            "widget": "number",
            "x": 8,
            "y": 8,
            "w": 48,
            "h": 16,
        }
    ]
    assert client.put("/api/theme", json=theme).status_code == 200

    response = client.post("/api/send", json={"panels": [4]})

    assert response.status_code == 200
    assert transport.events[:2] == [("clear", 4), ("frame", 4)]


def test_send_routes_a_temperature_only_panel_to_native_artwork(
    client: TestClient, monkeypatch
) -> None:
    """A temperature-only panel uses native mode: its value is a live item and
    its background is hosted once, not re-uploaded as JPEG frames."""
    state = client.app.state.gate
    state.config.settings.native_stats = True
    state.config.settings.allow_lan = True
    state.config.settings.smooth_live = False
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][4]["layers"] = [
        {
            "id": "temp",
            "kind": "metric",
            "metric": "cpu_temp",
            "widget": "number",
            "x": 8,
            "y": 8,
            "w": 48,
            "h": 16,
        }
    ]
    assert client.put("/api/theme", json=theme).status_code == 200

    native: list[list[int]] = []
    pushed: list[list[int]] = []

    def fake_native(state, theme_obj, panels):  # noqa: ANN001 - test double
        native.append(list(panels))
        return True

    def fake_push(state, panels, images):  # noqa: ANN001 - test double
        pushed.append(list(panels))
        return []

    monkeypatch.setattr("gate_studio.api._setup_native", fake_native)
    monkeypatch.setattr("gate_studio.api._push", fake_push)

    assert client.post("/api/send", json={"panels": [4]}).status_code == 200
    assert native == [[4]]
    assert pushed == []


def test_send_all_applies_edited_panels(client: TestClient, monkeypatch) -> None:
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][2]["background"]["color"] = "#CCCCCC"
    assert client.put("/api/theme", json=theme).status_code == 200

    monkeypatch.setattr("gate_studio.api._push", lambda *args, **kwargs: [])
    response = client.post("/api/send")
    assert response.status_code == 200
    assert response.json()["skipped"] == [0, 1, 3, 4]

    state = client.app.state.gate
    assert state.applied_theme.panels[2].background.color == "#CCCCCC"
    assert state.config.applied_theme is not None
    assert state.config.applied_theme.panels[2].background.color == "#CCCCCC"


def test_send_all_skips_empty_panels(client: TestClient, monkeypatch) -> None:
    pushed: list[list[int]] = []

    def fake_push(state, panels, images):  # noqa: ANN001 - test double
        pushed.append(list(panels))
        return []

    monkeypatch.setattr("gate_studio.api._push", fake_push)
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][1]["layers"].append(
        {
            "kind": "text",
            "source": "static",
            "text": "Edited",
            "x": 4,
            "y": 4,
            "w": 80,
            "h": 20,
        }
    )
    assert client.put("/api/theme", json=theme).status_code == 200

    response = client.post("/api/send")
    assert response.status_code == 200
    assert pushed == [[1]]
    assert response.json()["skipped"] == [0, 2, 3, 4]


def test_send_all_with_only_empty_panels_does_nothing(client: TestClient, monkeypatch) -> None:
    pushed: list[list[int]] = []
    monkeypatch.setattr(
        "gate_studio.api._push",
        lambda state, panels, images: pushed.append(list(panels)) or [],
    )

    response = client.post("/api/send")
    assert response.status_code == 200
    assert response.json() == {"results": [], "skipped": [0, 1, 2, 3, 4]}
    assert pushed == []


def test_apply_empty_panel_still_clears_that_panel(client: TestClient, monkeypatch) -> None:
    pushed: list[list[int]] = []
    monkeypatch.setattr(
        "gate_studio.api._push",
        lambda state, panels, images: pushed.append(list(panels)) or [],
    )

    assert client.post("/api/send", json={"panels": [0]}).status_code == 200
    assert pushed == [[0]]


def test_paused_panel_round_trip_and_preview_state(client: TestClient, store: ConfigStore) -> None:
    paused = client.post("/api/panels/1/pause", json={"paused": True})
    assert paused.status_code == 200
    body = paused.json()["paused_panels"]
    assert body[0]["panel"] == 1
    assert body[0]["source"] == "manual"
    assert json.loads(store.config_path.read_text(encoding="utf-8"))["paused_panels"][0][
        "panel"
    ] == 1

    with client.websocket_connect(f"/ws?token={store.token()}") as websocket:
        tick = websocket.receive_json()
    assert [item["panel"] for item in tick["paused"]] == [1]

    resumed = client.post("/api/panels/1/pause", json={"paused": False})
    assert resumed.json()["paused_panels"] == []


def test_send_resumes_a_paused_panel(client: TestClient, monkeypatch) -> None:
    assert client.post("/api/panels/1/pause", json={"paused": True}).status_code == 200
    monkeypatch.setattr("gate_studio.api._push", lambda *args, **kwargs: [])
    assert client.post("/api/send", json={"panels": [1]}).status_code == 200
    assert client.app.state.gate.paused_snapshot() == []


def test_send_uses_image_updates_when_native_has_no_lan(client: TestClient, monkeypatch) -> None:
    state = client.app.state.gate
    state.config.settings.native_stats = True
    state.config.settings.allow_lan = False
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["layers"].append(
        {
            "kind": "text",
            "source": "static",
            "text": "TEST",
            "x": 4,
            "y": 4,
            "w": 80,
            "h": 20,
        }
    )
    assert client.put("/api/theme", json=theme).status_code == 200

    called: dict[str, bool] = {}
    monkeypatch.setattr(
        "gate_studio.api._setup_native",
        lambda *args, **kwargs: called.setdefault("native", True) or True,
    )
    monkeypatch.setattr(
        "gate_studio.api._push",
        lambda *args, **kwargs: called.setdefault("jpeg", True) or [],
    )

    assert client.post("/api/send").status_code == 200
    assert called == {"jpeg": True}


def test_native_setup_without_lan_is_a_silent_fallback(client: TestClient) -> None:
    state = client.app.state.gate
    state.config.settings.native_stats = True
    state.config.settings.allow_lan = False
    state.last_error = None

    assert _setup_native(state, state.applied_theme, [0]) is False
    assert state.last_error is None


def test_send_uses_the_draft_sent_with_apply(client: TestClient, monkeypatch) -> None:
    state = client.app.state.gate
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][1]["background"]["color"] = "#0A0B0C"
    monkeypatch.setattr("gate_studio.api._push", lambda *args, **kwargs: [])

    response = client.post("/api/send", json={"panels": [1], "theme": theme})

    assert response.status_code == 200
    assert state.config.theme.panels[1].background.color == "#0A0B0C"
    assert state.applied_theme.panels[1].background.color == "#0A0B0C"


def test_active_native_includes_a_gauge_only_panel(client: TestClient) -> None:
    state = client.app.state.gate
    theme = state.config.theme.model_copy(deep=True)
    theme.panels[0].layers = [Layer.metric_layer("ram_percent", widget="gauge")]
    assert 0 in _active_native_panels(state, theme, [0])


def test_active_native_includes_a_background_only_panel(client: TestClient) -> None:
    """A panel with only a background must not fall back to a JPEG push."""
    state = client.app.state.gate
    theme = state.config.theme.model_copy(deep=True)
    theme.panels[0] = Panel(background=Background(color="#123456"))
    assert 0 in _active_native_panels(state, theme, [0])


def test_send_reports_when_the_plate_is_still_preparing(
    client: TestClient, monkeypatch
) -> None:
    """Do not tell the user a chart panel was applied while its plate waits for
    history; the push loop installs it a few seconds later."""
    state = client.app.state.gate
    state.config.settings.native_stats = True
    state.config.settings.allow_lan = True
    state.config.settings.smooth_live = False
    state.last_error = None
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["layers"] = [
        {"kind": "metric", "metric": "ram_percent", "widget": "gauge"}
    ]
    assert client.put("/api/theme", json=theme).status_code == 200
    pushed: list[list[int]] = []
    monkeypatch.setattr("gate_studio.api._setup_native", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        "gate_studio.api._push",
        lambda state, panels, images: pushed.append(list(panels)) or [],
    )

    response = client.post("/api/send", json={"panels": [0]})

    assert response.status_code == 200
    assert response.json()["preparing"] is True
    assert response.json()["results"] == []
    assert pushed == []


def test_send_reports_a_kept_chart_plate(
    client: TestClient, monkeypatch
) -> None:
    """An existing chart plate kept for short history is not 'preparing':
    the push loop will not retry it, so the user must Apply again later."""
    state = client.app.state.gate
    state.config.settings.native_stats = True
    state.config.settings.allow_lan = True
    state.config.settings.smooth_live = False
    state.last_error = None
    state.native_stale = {0}
    state.native_pending.clear()
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["layers"] = [
        {"kind": "metric", "metric": "ram_percent", "widget": "line"}
    ]
    assert client.put("/api/theme", json=theme).status_code == 200
    monkeypatch.setattr("gate_studio.api._setup_native", lambda *args, **kwargs: True)

    response = client.post("/api/send", json={"panels": [0]})

    assert response.status_code == 200
    assert response.json()["stale"] is True
    assert "preparing" not in response.json()


def test_native_background_fetch_is_reported(
    client: TestClient, store: ConfigStore
) -> None:
    """A command reply is not proof that the Gate fetched the hosted plate."""
    state = client.app.state.gate
    name = "native-test-2-abc123.gif"
    store.ensure_dirs()
    Image.new("RGB", (2, 2), (1, 2, 3)).save(store.media_path(name), format="GIF")

    assert client.get(f"/media/{name}").status_code == 200
    assert state.native_fetches == 1
    assert state.native_last_fetch["panel"] == 2
    assert state.native_last_fetch_by_panel[2]["name"] == name

    diagnostics = client.get("/api/diagnostics").json()["native"]
    assert diagnostics["fetches"] == 1
    assert diagnostics["last_fetch"]["name"] == name


def test_native_update_skips_a_panel_with_no_text(client: TestClient) -> None:
    """A panel with no visible items must not send an empty ItemList (the
    device rejects it and the old code marked the whole Gate offline)."""
    state = client.app.state.gate
    state.applied_theme = state.applied_theme.model_copy(deep=True)
    state.applied_theme.panels[0].layers = [
        Layer.metric_layer("ram_percent", widget="number", visible=False)
    ]
    state.native_layouts = {0: NativePanel(panel=0, background_name="native.gif")}
    sent: list[object] = []

    class Transport:
        def send_item_list(self, *args, **kwargs):
            sent.append((args, kwargs))

    state.transport = lambda: Transport()
    assert _update_native(state) is True
    assert sent == []


def test_settings_api_switches_the_chart_mode_and_keeps_invariants(
    client: TestClient,
) -> None:
    """The style switch rebuilds every panel; the removed switches stay off."""
    state = client.app.state.gate
    state.config.settings.live_marks = False
    state.config.settings.artwork_refresh = 60
    state.config.settings.smooth_live = False
    state.config.settings.native_stats = True
    state.config.settings.allow_lan = True
    state.native_layouts = {0: NativePanel(panel=0, background_name="native.gif")}

    body = client.put(
        "/api/config/settings",
        json={
            "smooth_live": True,
            "native_stats": False,
            "allow_lan": False,
        },
    ).json()

    assert state.config.settings.smooth_live is True
    assert state.config.settings.live_marks is False
    assert state.config.settings.native_stats is True
    assert state.config.settings.allow_lan is True
    # A classic plate's minute is a redraw gap, not a frame cadence: entering
    # Smooth without an interval clamps it to the three-second default.
    assert state.config.settings.artwork_refresh == 3
    assert body["settings"]["smooth_live"] is True
    # The panels carry the other style's pixels, so they are rebuilt.
    assert state.native_layouts == {}

    body = client.put("/api/config/settings", json={"artwork_refresh": 2}).json()
    assert body["settings"]["artwork_refresh"] == 2

    body = client.put(
        "/api/config/settings", json={"smooth_live": False, "live_marks": True}
    ).json()
    assert body["settings"]["live_marks"] is True
    assert body["settings"]["artwork_refresh"] == 0
    # The plate pixels differ between the two styles, so it has to be rebuilt.
    assert state.native_layouts == {}
    swapped = client.put("/api/config/settings", json={"live_marks": False}).json()
    assert swapped["settings"]["live_marks"] is False
    assert swapped["settings"]["smooth_live"] is False
    assert swapped["settings"]["artwork_refresh"] == 60

    # Text marks are an explicit choice: the stored file never keeps both on.
    client.put("/api/config/settings", json={"smooth_live": True})
    both = client.put("/api/config/settings", json={"live_marks": True}).json()
    assert both["settings"]["smooth_live"] is False
    assert both["settings"]["live_marks"] is True
    assert both["settings"]["artwork_refresh"] == 0

    # One request that asks for both keeps frames, as the normalizer does.
    frames = client.put(
        "/api/config/settings", json={"smooth_live": True, "live_marks": True}
    ).json()
    assert frames["settings"]["smooth_live"] is True
    assert frames["settings"]["live_marks"] is False


def test_a_cadence_change_pushes_on_the_new_clock(client: TestClient) -> None:
    """Picking 2 s while the old 5-minute clock is armed must not wait it out."""
    state = client.app.state.gate
    state.config.settings.smooth_live = True
    state.smooth_due = time.monotonic() + 600.0

    client.put("/api/config/settings", json={"artwork_refresh": 2})

    assert state.smooth_due == 0.0


def test_a_classic_redraw_interval_is_the_users_choice(client: TestClient) -> None:
    """A classic plate can follow the readings every 15 s if the user accepts
    that many Loading screens; live marks ignore the interval entirely."""
    state = client.app.state.gate
    state.config.settings.live_marks = False
    state.config.settings.artwork_refresh = 60

    body = client.put("/api/config/settings", json={"artwork_refresh": 15}).json()
    assert body["settings"]["artwork_refresh"] == 15
    assert state.config.settings.artwork_refresh == 15

    client.put("/api/config/settings", json={"live_marks": True})
    body = client.put("/api/config/settings", json={"artwork_refresh": 15}).json()
    assert body["settings"]["artwork_refresh"] == 0


def test_a_fifteen_second_plate_is_due_after_fifteen_seconds(
    client: TestClient, monkeypatch
) -> None:
    """The picker is not decorative: the redraw clock honours 15 s, and live
    marks never schedule a redraw whatever the stored interval is."""
    state = client.app.state.gate
    state.config.settings.native_stats = True
    state.config.settings.allow_lan = True
    state.config.settings.live_marks = False
    state.config.settings.artwork_refresh = 15
    state.applied_theme.panels[0].layers = [
        Layer(kind="metric", metric="cpu_percent", widget="gauge")
    ]
    state.native_layouts = {
        0: NativePanel(
            panel=0,
            background_name="native.gif",
            installed_at=100.0,
            redraw_at=100.0,
        )
    }

    monkeypatch.setattr("gate_studio.api.time.monotonic", lambda: 110.0)
    assert _native_background_due(state) is False
    monkeypatch.setattr("gate_studio.api.time.monotonic", lambda: 116.0)
    assert _native_background_due(state) is True

    state.config.settings.live_marks = True
    assert _native_background_due(state) is False


def test_a_scheduled_redraw_resumes_text_pushes_before_a_fresh_install(
    client: TestClient, monkeypatch
) -> None:
    """Apply installs a plate the Gate has never fetched, so its text hold stays
    the full 6 s; a timer redraw replaces a plate already on the panel and must
    not freeze the numbers for two fifths of a 15 s cadence."""
    state = client.app.state.gate
    state.config.settings.native_stats = True
    state.config.settings.allow_lan = True
    state.config.settings.live_marks = False
    state.config.settings.artwork_refresh = 15
    state.applied_theme.panels[0].layers = [
        Layer(kind="metric", metric="cpu_percent", widget="gauge")
    ]

    class Transport:
        def clear_text(self, *args, **kwargs):  # noqa: ANN002, ANN003 - test double
            return {}

        def send_item_list(self, *args, **kwargs):  # noqa: ANN002, ANN003
            return {}

    monkeypatch.setattr(state, "transport", lambda: Transport())
    monkeypatch.setattr(
        "gate_studio.api._background_url",
        lambda *args, **kwargs: "http://127.0.0.1:8765/media/native.gif",  # noqa: ARG005
    )

    state._next_push = 0.0
    assert _setup_native(state, state.applied_theme, [0]) is True
    assert state._next_push - time.monotonic() > 4.0

    state.native_layouts = {}
    state._next_push = 0.0
    assert _setup_native(state, state.applied_theme, [0], scheduled=True) is True
    assert 0.5 < state._next_push - time.monotonic() < 4.0


def test_apply_sets_up_static_labels_as_native_items(
    client: TestClient, monkeypatch
) -> None:
    """A static label in a native theme must still reach the Gate, as text."""
    state = client.app.state.gate
    state.config.settings.native_stats = True
    state.config.settings.allow_lan = True
    state.config.settings.smooth_live = False
    state.last_error = None
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["layers"] = [
        {"kind": "metric", "metric": "ram_percent", "widget": "gauge"}
    ]
    theme["panels"][1]["layers"] = [
        {"kind": "metric", "metric": "cpu_temp", "widget": "number"}
    ]
    theme["panels"][2]["layers"] = [
        {"kind": "text", "text": "STATIC", "source": "static"}
    ]
    pushed: list[int] = []
    setups: list[list[int]] = []

    def fake_setup(state, theme, panels):
        setups.append(list(panels))
        state.last_replies = [
            {"panel": panel, "ok": True, "native": True} for panel in panels
        ]
        return True

    def fake_push(state, panels, images):
        pushed.extend(panels)
        return [{"panel": panel, "ok": True} for panel in panels]

    monkeypatch.setattr("gate_studio.api._setup_native", fake_setup)
    monkeypatch.setattr("gate_studio.api._push", fake_push)

    response = client.post(
        "/api/send", json={"panels": [0, 1, 2], "theme": theme}
    )

    assert response.status_code == 200
    # Static labels are native text items now, so no panel needs a JPEG.
    assert setups == [[0, 1, 2]]
    assert pushed == []
    assert {item["panel"] for item in response.json()["results"]} == {0, 1, 2}


def test_resuming_a_paused_panel_keeps_others_and_is_reinstalled(
    client: TestClient,
) -> None:
    """Resuming one screen must not freeze the other native panels; the push
    loop re-installs a layout that was dropped while it was paused."""
    state = client.app.state.gate
    state.applied_theme = state.applied_theme.model_copy(deep=True)
    state.applied_theme.panels[2].layers = [
        Layer.metric_layer("cpu_temp", widget="number")
    ]
    state.pause_panels([2], source="external", reason="test")
    # Both layouts are present; resume must drop only panel 2 so its background
    # is re-installed, while panel 1 keeps updating without a reload.
    state.native_layouts = {1: object(), 2: object()}  # type: ignore[dict-item]

    state.resume_panels([2])

    assert set(state.native_layouts) == {1}
    assert _missing_native_panels(state) == [2]


def test_stale_external_snapshot_cannot_undo_apply(client: TestClient) -> None:
    state = client.app.state.gate
    first = ExternalSnapshot(
        channel_type=1,
        clock_id=581,
        preset=973749,
        faces=tuple((0, 100 + index, "") for index in range(5)),
    )
    changed_faces = list(first.faces)
    changed_faces[2] = (0, 999, "")
    second = ExternalSnapshot(
        channel_type=1,
        clock_id=581,
        preset=973749,
        faces=tuple(changed_faces),
    )

    state.external_snapshot = first
    in_flight = state.takeover_version()
    state.resume_panels([2])

    assert state.apply_external_snapshot(second, takeover_version=in_flight) == []
    assert state.paused_snapshot() == []


def test_apply_takes_the_next_external_layout_as_the_new_baseline(
    client: TestClient,
) -> None:
    state = client.app.state.gate
    first = ExternalSnapshot(
        channel_type=1,
        clock_id=581,
        preset=973749,
        faces=tuple((0, 100 + index, "") for index in range(5)),
    )
    changed_faces = list(first.faces)
    changed_faces[2] = (0, 999, "")
    second = ExternalSnapshot(
        channel_type=1,
        clock_id=581,
        preset=973749,
        faces=tuple(changed_faces),
    )
    later_faces = list(second.faces)
    later_faces[3] = (0, 1000, "")
    later = ExternalSnapshot(
        channel_type=1,
        clock_id=581,
        preset=973749,
        faces=tuple(later_faces),
    )

    state.external_snapshot = first
    state.resume_panels([2])
    assert state.apply_external_snapshot(second) == []
    assert state.paused_snapshot() == []

    assert state.apply_external_snapshot(later) == [3]
    assert [item["panel"] for item in state.paused_snapshot()] == [3]


def test_external_change_pauses_only_that_panel(client: TestClient) -> None:
    state = client.app.state.gate
    first = ExternalSnapshot(
        channel_type=1,
        clock_id=581,
        preset=973749,
        faces=tuple((0, 100 + index, "") for index in range(5)),
    )
    changed_faces = list(first.faces)
    changed_faces[2] = (0, 999, "")
    second = ExternalSnapshot(
        channel_type=1,
        clock_id=581,
        preset=973749,
        faces=tuple(changed_faces),
    )

    assert state.apply_external_snapshot(first) == []
    assert state.apply_external_snapshot(second) == [2]
    assert [item["panel"] for item in state.paused_snapshot()] == [2]
    assert state.paused_snapshot()[0]["source"] == "external"


def test_pause_validates_the_panel_index(client: TestClient) -> None:
    assert client.post("/api/panels/9/pause", json={"paused": True}).status_code == 422


def test_external_watch_settings_round_trip(client: TestClient) -> None:
    body = client.put(
        "/api/config/settings",
        json={"external_watch": False, "external_check_interval": 12},
    ).json()
    assert body["settings"]["external_watch"] is False
    assert body["settings"]["external_check_interval"] == 12
    stored = client.get("/api/config").json()["settings"]
    assert stored["external_watch"] is False
    assert stored["external_check_interval"] == 12


def test_saved_theme_round_trip(client: TestClient, store: ConfigStore) -> None:
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["background"]["color"] = "#ABCDEF"
    assert client.put("/api/theme", json=theme).status_code == 200

    saved = client.post("/api/library/themes", json={"name": "My desk"})
    assert saved.status_code == 200
    item = saved.json()["item"]
    assert item["name"] == "My desk"
    assert saved.json()["library"]["themes"][0]["id"] == item["id"]
    assert SavedLibrary(store.data_dir).list()["themes"][0]["name"] == "My desk"

    changed = client.get("/api/theme").json()["theme"]
    changed["panels"][0]["background"]["color"] = "#000000"
    assert client.put("/api/theme", json=changed).status_code == 200

    applied = client.post(f"/api/library/themes/{item['id']}/apply")
    assert applied.status_code == 200
    assert applied.json()["theme"]["panels"][0]["background"]["color"] == "#ABCDEF"
    assert applied.json()["theme"]["name"] == "My desk"
    assert store.config_path.exists()


def test_saved_panel_replaces_only_that_panel(client: TestClient) -> None:
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][1]["background"]["color"] = "#123456"
    theme["panels"][0]["background"]["color"] = "#654321"
    assert client.put("/api/theme", json=theme).status_code == 200

    saved = client.post(
        "/api/library/panels", json={"panel": 1, "name": "My sensor tile"}
    )
    assert saved.status_code == 200
    item = saved.json()["item"]

    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][1]["background"]["color"] = "#FFFFFF"
    assert client.put("/api/theme", json=theme).status_code == 200

    applied = client.post(
        f"/api/library/panels/{item['id']}/apply", json={"panel": 1}
    )
    assert applied.status_code == 200
    stored = applied.json()["theme"]
    assert stored["panels"][1]["background"]["color"] == "#123456"
    assert stored["panels"][0]["background"]["color"] == "#654321"


def test_saved_panel_export_import_round_trip(client: TestClient) -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 20, 30)).save(buffer, format="PNG")
    upload = client.post(
        "/api/media",
        files={"file": ("background.png", buffer.getvalue(), "image/png")},
    )
    assert upload.status_code == 200
    image_name = upload.json()["name"]

    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["background"] = {
        "kind": "image",
        "color": "#102030",
        "image": image_name,
        "fit": "crop",
        "dim": 0,
    }
    theme["panels"][0]["layers"] = [
        {
            "kind": "text",
            "source": "static",
            "text": "Shared panel",
            "x": 4,
            "y": 8,
            "w": 100,
            "h": 20,
        }
    ]
    assert client.put("/api/theme", json=theme).status_code == 200
    saved = client.post(
        "/api/library/panels", json={"panel": 0, "name": "Shared tile"}
    ).json()["item"]

    exported = client.get(f"/api/library/panels/{saved['id']}/export")
    assert exported.status_code == 200
    assert "attachment" in exported.headers["content-disposition"]
    document = exported.json()
    assert document["format"] == "gate-theme-studio-panel"
    assert document["name"] == "Shared tile"
    assert document["background_image"]["filename"].endswith(".png")
    assert document["background_image"]["mime"] == "image/png"
    assert document["background_image"]["data"]

    imported = client.post(
        "/api/library/panels/import",
        files={"file": ("shared-tile.json", exported.content, "application/json")},
    )
    assert imported.status_code == 200
    imported_item = imported.json()["item"]
    assert imported_item["name"] == "Shared tile (imported)"
    assert any(item["id"] == imported_item["id"] for item in imported.json()["library"]["panels"])

    applied = client.post(
        f"/api/library/panels/{imported_item['id']}/apply", json={"panel": 0}
    )
    assert applied.status_code == 200
    panel = applied.json()["theme"]["panels"][0]
    assert panel["background"]["kind"] == "image"
    assert panel["background"]["image"] != image_name
    assert panel["layers"][0]["text"] == "Shared panel"
    assert client.get(f"/media/{panel['background']['image']}").status_code == 200


def test_saved_panel_import_rejects_unknown_files(client: TestClient) -> None:
    response = client.post(
        "/api/library/panels/import",
        files={"file": ("not-a-panel.json", b"{\"hello\": true}", "application/json")},
    )
    assert response.status_code == 422


def test_saved_names_update_in_place(client: TestClient) -> None:
    client.post("/api/library/themes", json={"name": "Desk"})
    client.post("/api/library/themes", json={"name": "Desk"})
    library = client.get("/api/library").json()
    assert [item["name"] for item in library["themes"]].count("Desk") == 1


def test_saved_library_validates_names_and_ids(client: TestClient) -> None:
    assert client.post("/api/library/themes", json={"name": "  "}).status_code == 422
    assert client.post("/api/library/themes/nope/apply").status_code == 404
    assert client.post("/api/library/panels/nope/apply", json={"panel": 0}).status_code == 404


def test_media_upload_then_serve(client: TestClient) -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 20, 30)).save(buffer, format="PNG")
    upload = client.post(
        "/api/media",
        files={"file": ("bg.png", buffer.getvalue(), "image/png")},
    )
    assert upload.status_code == 200
    name = upload.json()["name"]
    served = client.get(f"/media/{name}")
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/png"


def test_media_rejects_other_types(client: TestClient) -> None:
    response = client.post("/api/media", files={"file": ("notes.txt", b"hello", "text/plain")})
    assert response.status_code == 415


def test_settings_update(client: TestClient) -> None:
    body = client.put("/api/config/settings", json={"refresh_interval": 2.5}).json()
    assert body["settings"]["refresh_interval"] == 2.5


def test_temperature_unit_change_reinstalls_only_temperature_panels(
    client: TestClient,
) -> None:
    """The °C/°F suffix is baked, so a unit change must redraw the panels that
    show a temperature and leave every other panel alone."""
    state = client.app.state.gate
    state.applied_theme.panels[0] = Panel(
        layers=[Layer.metric_layer("cpu_temp", widget="number")]
    )
    state.applied_theme.panels[1] = Panel(
        layers=[Layer.metric_layer("cpu_percent", widget="number")]
    )
    # A temperature bar carries no baked unit, and a hidden number carries
    # nothing on the device; neither needs a new picture.
    state.applied_theme.panels[2] = Panel(
        layers=[Layer.metric_layer("cpu_temp", widget="bar", w=40, h=8)]
    )
    state.applied_theme.panels[3] = Panel(
        layers=[
            Layer.metric_layer("cpu_temp", widget="number", visible=False)
        ]
    )
    state.native_layouts = {
        0: NativePanel(panel=0, background_name="temp.gif"),
        1: NativePanel(panel=1, background_name="load.gif"),
        2: NativePanel(panel=2, background_name="bar.gif"),
        3: NativePanel(panel=3, background_name="hidden.gif"),
    }
    state.native_setup_at = 123.0

    body = client.put("/api/config/settings", json={"temperature_unit": "f"}).json()

    assert body["settings"]["temperature_unit"] == "f"
    assert set(state.native_layouts) == {1, 2, 3}
    assert state.native_setup_at == 0.0
    assert body["restart_required"] is False


def test_preview_websocket_streams_panels(client: TestClient, store: ConfigStore) -> None:
    with client.websocket_connect(f"/ws?token={store.token()}") as websocket:
        tick = websocket.receive_json()
    assert tick["type"] == "tick"
    assert len(tick["panels"]) == 5
    assert tick["panels"][0]["png"].startswith("iVBOR")  # base64 PNG magic


def test_preview_websocket_rejects_bad_token(client: TestClient) -> None:
    with pytest.raises(Exception):
        with client.websocket_connect("/ws?token=wrong") as websocket:
            websocket.receive_json()


def test_diagnostics_shape(client: TestClient) -> None:
    body = client.get("/api/diagnostics").json()
    assert set(body) >= {"device", "last_replies", "last_error", "sensors"}
    assert "cpu_percent" in body["sensors"]
    assert body["pic_id"] >= 1
    assert body["frames_since_reset"] >= 0


def test_pushes_reset_pic_ids_before_the_device_cache_fills(
    client: TestClient, monkeypatch
) -> None:
    state = client.app.state.gate

    class FakeTransport:
        def __init__(self) -> None:
            self.pic_ids: list[int] = []
            self.resets = 0

        def reset_pic_id(self) -> dict[str, object]:
            self.resets += 1
            return {}

        def send_frame(self, payload: bytes, panels: list[int], pic_id: int) -> dict[str, object]:
            self.pic_ids.append(pic_id)
            return {}

    transport = FakeTransport()
    monkeypatch.setattr(state, "transport", lambda: transport)
    monkeypatch.setattr("gate_studio.api.PIC_RESET_EVERY", 2)
    state.ids.reset()
    state.frames_since_reset = 0

    images = [Image.new("RGB", (128, 128), (index * 20, 0, 0)) for index in range(5)]
    _push(state, list(range(5)), images)

    assert transport.pic_ids == [1, 2, 1, 2, 1]
    assert transport.resets == 2
    assert state.frames_since_reset == 1


def test_push_batches_changed_panels_into_one_device_request(
    client: TestClient, monkeypatch
) -> None:
    state = client.app.state.gate

    class FakeBatchTransport:
        def __init__(self) -> None:
            self.batches: list[list[tuple[bytes, list[int], int]]] = []

        def send_frames(self, frames):  # noqa: ANN001 - test double
            self.batches.append(frames)
            return {"error_code": 0}

    transport = FakeBatchTransport()
    monkeypatch.setattr(state, "transport", lambda: transport)
    state.ids.reset()
    state.frames_since_reset = 0

    images = [Image.new("RGB", (128, 128), (index * 20, 0, 0)) for index in range(5)]
    results = _push(state, list(range(5)), images)

    assert len(transport.batches) == 1
    assert [frame[1] for frame in transport.batches[0]] == [
        [0],
        [1],
        [2],
        [3],
        [4],
    ]
    assert [frame[2] for frame in transport.batches[0]] == [1, 2, 3, 4, 5]
    assert [result["panel"] for result in results] == [0, 1, 2, 3, 4]


def test_watcher_watchdog_restarts_a_dead_watcher(client: TestClient, monkeypatch) -> None:
    state = client.app.state.gate
    state.config.device.host = "127.0.0.1"
    state.config.device.port = 9000
    state.config.device.protocol = "hw402"
    state.config.settings.external_watch = True
    state.config.settings.auto_push = False
    state.stop_watcher()
    state._watch_stopping = False
    state._stop_watch.clear()

    started = Event()

    def fake_watch_loop(_state) -> None:  # noqa: ANN001 - test double
        started.set()

    monkeypatch.setattr("gate_studio.api._watch_loop", fake_watch_loop)
    state._watch_thread = None
    state.ensure_watcher()

    assert started.wait(1.0)
    assert state._watch_restarts == 1


def test_theme_drops_missing_background_media(client: TestClient) -> None:
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["background"] = {
        "kind": "image",
        "image": "gone.png",
        "color": "#000000",
    }
    stored = client.put("/api/theme", json=theme).json()["theme"]
    assert stored["panels"][0]["background"]["kind"] == "color"
    assert stored["panels"][0]["background"]["image"] is None


def test_config_file_is_written(client: TestClient, store: ConfigStore) -> None:
    client.put("/api/config/settings", json={"refresh_interval": 1.2})
    payload = json.loads(store.config_path.read_text(encoding="utf-8"))
    assert payload["settings"]["refresh_interval"] == 1.2


def test_preset_can_apply_to_a_single_panel(client: TestClient) -> None:
    before = client.get("/api/theme").json()["theme"]
    response = client.post("/api/presets/retro-terminal/apply", json={"panel": 2})
    assert response.status_code == 200
    after = response.json()["theme"]

    assert after["panels"][2]["background"]["color"] == "#0A0800"
    assert after["panels"][0] == before["panels"][0]
    assert after["panels"][4] == before["panels"][4]
    # the theme is no longer the preset it borrowed from
    assert not after["id"].startswith("preset-")


def test_single_panel_preset_validates_index(client: TestClient) -> None:
    assert client.post("/api/presets/minimal-mono/apply", json={"panel": 9}).status_code == 422


def test_auto_scale_survives_a_theme_round_trip(client: TestClient) -> None:
    theme = client.get("/api/theme").json()["theme"]
    layer = Layer.metric_layer("ram_percent", auto_scale=True, scale=8).model_dump(mode="json")
    theme["panels"][0]["layers"] = [layer]
    stored = client.put("/api/theme", json=theme).json()["theme"]
    assert stored["panels"][0]["layers"][0]["auto_scale"] is True


def test_system_reports_always_on_state(client: TestClient) -> None:
    body = client.get("/api/system").json()
    assert body["version"]
    assert body["auto_push"] is True
    assert "autostart" in body
    assert "last_push_at" in body


def test_update_check_endpoint(client: TestClient, monkeypatch) -> None:
    info = UpdateInfo(
        current_version="0.2.1",
        latest_version="0.2.2",
        available=True,
        can_install=True,
        install_supported=True,
        download_url="https://example.test/app.exe",
        checksum_url="https://example.test/app.sha256",
        checksum="a" * 64,
        download_size=1234,
        notes="Fixes",
        tag="v0.2.2",
        sac_ready=True,
    )
    monkeypatch.setattr("gate_studio.api.check_for_update", lambda: info)

    body = client.get("/api/update/check").json()
    assert body["available"] is True
    assert body["latest_version"] == "0.2.2"
    assert body["can_install"] is True
    assert body["sac_ready"] is True


def test_update_install_downloads_and_schedules_a_restart(client: TestClient, monkeypatch) -> None:
    info = UpdateInfo(
        current_version="0.2.1",
        latest_version="0.2.2",
        available=True,
        can_install=True,
        install_supported=True,
        download_url="https://example.test/app.exe",
        checksum_url="https://example.test/app.sha256",
        checksum="a" * 64,
        download_size=1234,
        notes=None,
        tag="v0.2.2",
        sac_ready=True,
    )
    called: dict[str, object] = {}
    monkeypatch.setattr("gate_studio.api.check_for_update", lambda: info)
    monkeypatch.setattr(
        "gate_studio.api.download_update",
        lambda current, target: called.update(download=target) or (target / "GateThemeStudio-0.2.2.exe"),
    )
    monkeypatch.setattr(
        "gate_studio.api.launch_updater",
        lambda new_exe, **kwargs: called.update(launch=new_exe, options=kwargs),
    )
    monkeypatch.setattr("gate_studio.api.schedule_app_exit", lambda: called.update(exit=True))

    response = client.post("/api/update/install")
    assert response.status_code == 200
    assert response.json() == {"started": True, "version": "0.2.2"}
    assert called["exit"] is True
    assert str(called["download"]).endswith("updates")
    assert called["options"]["sac_ready"] is True  # type: ignore[index]


def test_update_install_refuses_sac_early_before_downloading(
    client: TestClient, monkeypatch
) -> None:
    info = _update_info(sac_ready=False)
    monkeypatch.setattr("gate_studio.api.check_for_update", lambda: info)
    monkeypatch.setattr("gate_studio.api.smart_app_control_state", lambda: "on")
    downloaded: list[object] = []
    monkeypatch.setattr(
        "gate_studio.api.download_update",
        lambda *args, **kwargs: downloaded.append(args),
    )

    response = client.post("/api/update/install")

    assert response.status_code == 409
    assert "Smart App Control" in response.json()["detail"]
    assert downloaded == []


def test_update_install_rejects_an_already_current_app(client: TestClient, monkeypatch) -> None:
    info = UpdateInfo(
        current_version="0.2.1",
        latest_version="0.2.1",
        available=False,
        can_install=True,
        install_supported=True,
        download_url="https://example.test/app.exe",
        checksum_url=None,
        checksum=None,
        download_size=None,
        notes=None,
        tag="v0.2.1",
    )
    monkeypatch.setattr("gate_studio.api.check_for_update", lambda: info)
    assert client.post("/api/update/install").status_code == 409


def test_push_settings_round_trip(client: TestClient) -> None:
    body = client.put(
        "/api/config/settings", json={"push_interval": 5, "auto_push": False}
    ).json()
    assert body["settings"]["push_interval"] == 5
    assert body["settings"]["auto_push"] is False
    stored = client.get("/api/config").json()["settings"]
    assert stored["push_interval"] == 5
    assert stored["auto_push"] is False


def test_autostart_endpoint_round_trip(client: TestClient, monkeypatch) -> None:
    """The endpoint persists the choice and applies it, without touching the
    registry of the machine running the tests."""
    monkeypatch.setattr("gate_studio.api.autostart_supported", lambda: True)
    enabled = {"value": True}
    monkeypatch.setattr(
        "gate_studio.api.autostart_enabled", lambda: enabled["value"]
    )
    calls: list[bool] = []

    def fake_set(value: bool) -> bool:
        calls.append(value)
        enabled["value"] = value
        return value

    monkeypatch.setattr("gate_studio.api.set_autostart", fake_set)

    body = client.post("/api/system/autostart", json={"enabled": False}).json()
    assert body == {"autostart": False, "supported": True}
    assert client.get("/api/config").json()["settings"]["autostart"] is False

    body = client.post("/api/system/autostart", json={"enabled": True}).json()
    assert body["autostart"] is True
    assert client.get("/api/config").json()["settings"]["autostart"] is True
    assert calls == [False, True]


def test_settings_autostart_saves_when_windows_already_matches(
    client: TestClient, monkeypatch
) -> None:
    """The saved preference must change even when the current Windows state
    already happens to match the request; otherwise the next launch undoes it."""
    monkeypatch.setattr("gate_studio.api.autostart_supported", lambda: True)
    enabled = {"value": False}
    calls: list[bool] = []

    def fake_set(value: bool) -> bool:
        calls.append(value)
        enabled["value"] = value
        return value

    monkeypatch.setattr(
        "gate_studio.api.autostart_enabled", lambda: enabled["value"]
    )
    monkeypatch.setattr("gate_studio.api.set_autostart", fake_set)

    # Stored setting is on, Windows is off; turning it off must persist too.
    body = client.put("/api/config/settings", json={"autostart": False}).json()
    assert calls == [False]
    assert body["settings"]["autostart"] is False
    assert body["autostart"] is False

    # Stored setting is off, Windows is on; turning it on must persist too.
    enabled["value"] = True
    body = client.put("/api/config/settings", json={"autostart": True}).json()
    assert calls == [False, True]
    assert body["settings"]["autostart"] is True
    assert body["autostart"] is True


def test_settings_autostart_removes_a_stale_login_entry(
    client: TestClient, monkeypatch
) -> None:
    """Turning the setting off must remove an entry Windows still has, even if
    the stored setting already says off."""
    monkeypatch.setattr("gate_studio.api.autostart_supported", lambda: True)
    enabled = {"value": True}
    calls: list[bool] = []

    def fake_set(value: bool) -> bool:
        calls.append(value)
        enabled["value"] = value
        return value

    monkeypatch.setattr(
        "gate_studio.api.autostart_enabled", lambda: enabled["value"]
    )
    monkeypatch.setattr("gate_studio.api.set_autostart", fake_set)

    body = client.put("/api/config/settings", json={"autostart": False}).json()
    assert calls == [False]
    assert body["settings"]["autostart"] is False
    assert body["autostart"] is False


def test_settings_autostart_repairs_a_missing_login_entry(
    client: TestClient, monkeypatch
) -> None:
    monkeypatch.setattr("gate_studio.api.autostart_supported", lambda: True)
    enabled = {"value": False}
    calls: list[bool] = []

    def fake_set(value: bool) -> bool:
        calls.append(value)
        enabled["value"] = value
        return value

    monkeypatch.setattr(
        "gate_studio.api.autostart_enabled", lambda: enabled["value"]
    )
    monkeypatch.setattr("gate_studio.api.set_autostart", fake_set)

    body = client.put("/api/config/settings", json={"autostart": True}).json()
    assert calls == [True]
    assert body["settings"]["autostart"] is True
    assert body["autostart"] is True


def test_temperature_unit_round_trip(client: TestClient) -> None:
    body = client.put("/api/config/settings", json={"temperature_unit": "f"}).json()
    assert body["settings"]["temperature_unit"] == "f"
    assert client.get("/api/config").json()["settings"]["temperature_unit"] == "f"
    assert client.get("/api/diagnostics").json()["temperature_unit"] == "f"

    # Temperatures are live items now: a unit change must not throw away the
    # installed layouts (which would reload every panel and flash the Gate).
    state = client.app.state.gate
    state.native_layouts = {0: NativePanel(panel=0, background_name="native.gif")}
    client.put("/api/config/settings", json={"temperature_unit": "c"})
    assert set(state.native_layouts) == {0}


def test_diagnostics_reports_temp_source(client: TestClient) -> None:
    hardware = client.get("/api/diagnostics").json()["hardware"]
    assert "cpu_temp_source" in hardware
    assert "cpu_temp_hint" in hardware


def test_line_layer_round_trips_through_the_theme_api(client: TestClient) -> None:
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["layers"] = [
        {
            "id": "line1", "kind": "metric", "metric": "cpu_percent", "widget": "line",
            "history_minutes": 45, "x": 0, "y": 100, "w": 128, "h": 28,
            "color": "#FFFFFF", "track_color": "#222222", "visible": True,
        }
    ]
    saved = client.put("/api/theme", json=theme).json()["theme"]
    layer = saved["panels"][0]["layers"][0]
    assert layer["widget"] == "line"
    assert layer["history_minutes"] == 45


def test_gauge_layer_round_trips_through_the_theme_api(client: TestClient) -> None:
    theme = client.get("/api/theme").json()["theme"]
    theme["panels"][0]["layers"] = [
        {
            "id": "gauge1", "kind": "metric", "metric": "gpu_percent", "widget": "gauge",
            "x": 8, "y": 8, "w": 112, "h": 112, "color": "#00FF00",
            "track_color": "#202020", "visible": True,
        }
    ]
    saved = client.put("/api/theme", json=theme).json()["theme"]
    layer = saved["panels"][0]["layers"][0]
    assert layer["widget"] == "gauge"
    assert layer["metric"] == "gpu_percent"


class _OfflineTransport:
    """Records the one push a PC-offline leave sends to the Gate."""

    def __init__(self) -> None:
        self.items: list[dict[str, object]] = []
        self.batches: list[list] = []
        self.singles: list[dict[str, object]] = []
        self.resets = 0
        self.closed = False

    def send_item_list(
        self, panel, items, background_gif=None, new_flag=False, timeout=None
    ):
        self.items.append(
            {
                "panel": panel,
                "text": [item["TextString"] for item in items],
                "fonts": [item["font"] for item in items],
            }
        )
        return {"error_code": 0}

    def send_frames(self, frames, timeout=None):
        self.batches.append(list(frames))
        return {"error_code": 0}

    def send_frame(self, payload, panels, pic_id, timeout=None):
        self.singles.append({"bytes": len(payload), "panels": list(panels)})
        return {"error_code": 0}

    def reset_pic_id(self):
        self.resets += 1
        return {"error_code": 0}

    def close(self):
        self.closed = True


def _offline_state(client: TestClient, monkeypatch):
    """An applied two-panel design that has just been installed natively."""
    state = client.app.state.gate
    state.config.settings.auto_push = False  # keep the background loop out
    state.config.device.host = "192.0.2.1"
    state.config.device.port = 9000
    state.config.device.protocol = "hw402"
    state.applied_theme.panels[0] = Panel(
        layers=[Layer.metric_layer("cpu_temp", widget="number", x=8, y=8, w=48, h=16)]
    )
    state.applied_theme.panels[1] = Panel(
        layers=[Layer.metric_layer("ram_percent", widget="gauge", x=16, y=16, w=96, h=96)]
    )
    state.native_layouts = {
        0: NativePanel(panel=0, background_name="native-a.gif", digest="a", installed_at=1.0),
        1: NativePanel(panel=1, background_name="native-b.gif", digest="b", installed_at=1.0),
    }
    state.last_frames = {0: b"old", 1: b"old"}
    transport = _OfflineTransport()
    monkeypatch.setattr(state, "_offline_transport", lambda timeout=2.5: transport)
    return state, transport


def test_offline_push_blanks_every_metric(client: TestClient, monkeypatch) -> None:
    state, transport = _offline_state(client, monkeypatch)

    assert state.show_pc_offline("test shutdown") is True

    # The raster goes first; the text items follow so a device that keeps its
    # item layer cannot draw an old reading over the offline picture.
    assert [entry["panel"] for entry in transport.items] == [0, 1]
    assert [entry["text"] for entry in transport.items] == [["--"], ["--"]]
    # 80 is the general 5x7 face (temperature placeholder); 32 is the general
    # 16x16 face the gauge already uses for its value.
    assert [entry["fonts"] for entry in transport.items] == [[80], [32]]
    # Only the gauge has baked pixels that must be redrawn to zero; the
    # temperature panel is live text and keeps its artwork (no Loading flash).
    assert transport.batches == []
    assert [entry["panels"] for entry in transport.singles] == [[1]]
    assert transport.closed is True

    assert set(state.native_layouts) == {0}
    assert state.last_frames == {0: b"old"}
    assert state.metrics_offline is True
    assert state.offline_reason == "test shutdown"
    assert state.offline_since is not None
    assert state.offline_until > time.monotonic()

    # The end-session message after a shutdown must not push a second time.
    assert state.show_pc_offline("again") is True
    assert len(transport.items) == 2 and len(transport.singles) == 1


def test_offline_honours_paused_panels(client: TestClient, monkeypatch) -> None:
    state, transport = _offline_state(client, monkeypatch)
    state.pause_panels([1], source="manual", reason="leave this screen")

    assert state.show_pc_offline("test shutdown") is True

    assert [entry["panel"] for entry in transport.items] == [0]
    assert transport.batches == []
    assert transport.singles == []


def test_an_offline_push_that_runs_out_of_time_claims_nothing(
    client: TestClient, monkeypatch
) -> None:
    """A partial push must not report the panels as offline or set the hold."""
    state, transport = _offline_state(client, monkeypatch)

    def slow_items(
        panel, items, background_gif=None, new_flag=False, timeout=None
    ):
        time.sleep(0.6)
        return _OfflineTransport.send_item_list(
            transport, panel, items, background_gif, new_flag, timeout
        )

    monkeypatch.setattr(transport, "send_item_list", slow_items)

    assert state.show_pc_offline("too slow", budget=0.5, timeout=0.2) is False

    assert state.metrics_offline is False
    assert state.offline_until == 0
    assert state.offline_reason == ""
    # The redrawn panel goes first; one text panel was blanked before the
    # second item list ran out of time, and the push must not claim success.
    assert [entry["panels"] for entry in transport.singles] == [[1]]
    assert len(transport.items) == 1
    # Its artwork is gone even though the push as a whole failed, so the next
    # live push must install the design again, not text over zeroed bars.
    assert set(state.native_layouts) == {0}


def test_offline_endpoint_round_trip(client: TestClient, monkeypatch) -> None:
    state, transport = _offline_state(client, monkeypatch)

    active = client.post("/api/system/offline", json={"active": True})
    assert active.status_code == 200
    assert active.json()["shown"] is True
    assert active.json()["offline"]["active"] is True
    assert active.json()["offline"]["reason"] == "offline was requested"
    assert [entry["panels"] for entry in transport.singles] == [[1]]

    resumed = client.post("/api/system/offline", json={"active": False})
    assert resumed.status_code == 200
    assert resumed.json()["offline"]["active"] is False


def test_offline_endpoint_is_safe_without_a_device(client: TestClient) -> None:
    response = client.post("/api/system/offline", json={"active": True})
    assert response.status_code == 200
    assert response.json()["shown"] is False
    assert response.json()["offline"]["active"] is False


def test_system_reports_the_offline_display(client: TestClient) -> None:
    state = client.app.state.gate
    state.metrics_offline = True
    state.offline_reason = "the PC is going to sleep"

    body = client.get("/api/system").json()
    assert body["offline"]["active"] is True
    assert body["offline"]["reason"] == "the PC is going to sleep"
    assert "offline" in client.get("/api/diagnostics").json()


def test_resume_metrics_clears_the_offline_hold(client: TestClient) -> None:
    state = client.app.state.gate
    state.metrics_offline = True
    state.offline_since = 123.0
    state.offline_reason = "test"
    state.offline_until = time.monotonic() + 60
    state._next_push = time.monotonic() + 60

    state.resume_metrics()

    assert state.metrics_offline is False
    assert state.offline_since is None
    assert state.offline_reason == ""
    assert state.offline_until == 0
    assert state._next_push == 0


def test_send_brings_the_readings_back_after_an_offline_leave(
    client: TestClient, monkeypatch
) -> None:
    state = client.app.state.gate
    state.metrics_offline = True
    state.offline_until = time.monotonic() + 60
    monkeypatch.setattr("gate_studio.api._push", lambda *args, **kwargs: [])

    assert client.post("/api/send", json={"panels": [0]}).status_code == 200

    assert state.metrics_offline is False
    assert state.offline_until == 0


def test_a_push_waiting_for_the_lock_does_not_overwrite_the_offline_panels(
    client: TestClient, monkeypatch
) -> None:
    """The hold must be re-checked after acquiring the push lock.

    Otherwise an update that passed the check before a shutdown and then
    blocked on the lock would send a live frame right after the offline one.
    """
    state = client.app.state.gate
    state.config.device.host = "192.0.2.1"
    state.config.device.port = 9000
    state.config.device.protocol = "hw402"
    state.config.settings.auto_push = True
    state.config.settings.native_stats = False
    state.config.settings.external_watch = False
    state.config.settings.restore_on_start = False
    state.config.settings.push_interval = 0.5
    state.applied_theme.panels[0] = Panel(
        layers=[Layer.metric_layer("cpu_percent", widget="number", x=0, y=0, w=40, h=16)]
    )
    state.takeover_pending = False
    state._next_push = 0
    sent: list[list[int]] = []

    class _PushOnly:
        def send_frame(self, payload, panels, pic_id):
            sent.append(list(panels))
            return {"error_code": 0}

        def send_frames(self, batch):
            sent.extend(list(panels) for _payload, panels, _pic in batch)
            return {"error_code": 0}

        def reset_pic_id(self):
            return {"error_code": 0}

    monkeypatch.setattr(state, "transport", lambda: _PushOnly())

    state.stop_pusher()
    assert state.frame_lock.acquire(timeout=1.0)
    try:
        state.start_pusher()
        # The loop passes the pre-lock hold check and blocks on the lock here.
        time.sleep(0.6)
        state.offline_until = time.monotonic() + 60
    finally:
        state.frame_lock.release()
    try:
        time.sleep(0.9)
        assert sent == []
    finally:
        state.stop_pusher()
        state.offline_until = 0


def _update_info(**overrides: object) -> UpdateInfo:
    values: dict[str, object] = {
        "current_version": "0.2.38",
        "latest_version": "0.2.40",
        "available": True,
        "can_install": True,
        "install_supported": True,
        "download_url": "https://example.test/app.exe",
        "checksum_url": None,
        "checksum": "a" * 64,
        "download_size": 3,
        "notes": None,
        "tag": "v0.2.40",
        "sac_ready": False,
    }
    values.update(overrides)
    return UpdateInfo(**values)  # type: ignore[arg-type]


def test_update_status_shows_the_helper_log_and_a_pending_download(
    client: TestClient, store: ConfigStore
) -> None:
    updates = store.data_dir / "updates"
    updates.mkdir(parents=True)
    (updates / "apply-update.log").write_text(
        "helper started\nreplacement failed; trying the downloaded copy\n",
        encoding="utf-8",
    )
    (updates / "GateThemeStudio-9.9.9.exe").write_bytes(b"exe")

    body = client.get("/api/update/status").json()

    assert body["log"] == [
        "helper started",
        "replacement failed; trying the downloaded copy",
    ]
    assert body["pending"]["version"] == "9.9.9"
    assert body["log_path"].endswith("apply-update.log")


def test_update_status_without_a_log(client: TestClient) -> None:
    body = client.get("/api/update/status").json()
    assert body["log"] == []
    assert body["pending"] is None
    assert body["install_pending"] is None


def test_update_status_reports_smart_app_control(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("gate_studio.api.smart_app_control_state", lambda: "on")

    body = client.get("/api/update/status").json()

    assert body["smart_app_control"] == "on"


def test_update_status_reports_a_pending_install(
    client: TestClient, store: ConfigStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = store.data_dir / "updates" / "install-pending.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(
        json.dumps(
            {
                "version": "0.2.39",
                "target": "C:\\Apps\\GateThemeStudio.exe",
                "source": "C:\\AppData\\updates\\GateThemeStudio-0.2.39.exe",
            }
        ),
        encoding="utf-8",
    )
    # install_state() asks the update module, not this route's import.
    monkeypatch.setattr("gate_studio.update.running_from_update_folder", lambda data_dir: True)

    body = client.get("/api/update/status").json()

    assert body["install_pending"] == {
        "version": "0.2.39",
        "target": "C:\\Apps\\GateThemeStudio.exe",
        "source": "C:\\AppData\\updates\\GateThemeStudio-0.2.39.exe",
    }
    assert body["running_from_updates"] is True


def test_update_status_clears_a_stale_pending_install(client: TestClient, store: ConfigStore) -> None:
    marker = store.data_dir / "updates" / "install-pending.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(
        json.dumps({"version": "0.2.30", "target": "C:\\Apps\\GateThemeStudio.exe"}),
        encoding="utf-8",
    )

    body = client.get("/api/update/status").json()

    assert body["install_pending"] is None
    assert not marker.exists()


def test_autostart_refuses_to_point_at_the_fallback_copy(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("gate_studio.api.running_from_update_folder", lambda data_dir: True)
    # Never touch the real Run key: this suite runs on the developer's PC.
    monkeypatch.setattr("gate_studio.api.autostart_supported", lambda: True)
    monkeypatch.setattr("gate_studio.api.set_autostart", lambda enabled: enabled)

    refused = client.post("/api/system/autostart", json={"enabled": True})
    assert refused.status_code == 409
    assert "downloaded copy" in refused.json()["detail"]

    # Turning it off is always safe.
    assert client.post("/api/system/autostart", json={"enabled": False}).status_code == 200


def test_autostart_is_not_saved_when_windows_refuses_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("gate_studio.api.autostart_supported", lambda: True)
    monkeypatch.setattr("gate_studio.api.set_autostart", lambda enabled: False)
    assert client.put("/api/config/settings", json={"autostart": False}).status_code == 200

    refused = client.post("/api/system/autostart", json={"enabled": True})

    assert refused.status_code == 409
    assert "startup entry" in refused.json()["detail"]
    # The saved setting must not claim something the registry does not have.
    assert client.get("/api/config").json()["settings"]["autostart"] is False


def test_a_second_update_request_is_rejected_while_one_runs(
    client: TestClient,
) -> None:
    state = client.app.state.gate
    assert state.update_install_lock.acquire(blocking=False)
    try:
        install = client.post("/api/update/install")
        assert install.status_code == 409
        assert "already" in install.json()["detail"]
        assert client.post("/api/update/download").status_code == 409
    finally:
        state.update_install_lock.release()


def test_update_download_saves_the_exe_for_a_manual_install(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = tmp_path / "GateThemeStudio-0.2.40.exe"
    saved.write_bytes(b"exe")
    monkeypatch.setattr("gate_studio.api.check_for_update", lambda: _update_info())
    monkeypatch.setattr(
        "gate_studio.api.download_update", lambda info, folder: saved
    )

    response = client.post("/api/update/download")

    assert response.status_code == 200
    assert response.json() == {
        "version": "0.2.40",
        "path": str(saved),
        "size": 3,
    }


def test_update_download_reports_a_failed_download(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(info: object, folder: object) -> None:
        raise UpdateError("The update download was interrupted.")

    monkeypatch.setattr("gate_studio.api.check_for_update", lambda: _update_info())
    monkeypatch.setattr("gate_studio.api.download_update", fail)

    response = client.post("/api/update/download")

    assert response.status_code == 502
    assert "interrupted" in response.json()["detail"]


def test_a_failed_update_does_not_block_the_next_attempt(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable() -> UpdateInfo:
        raise UpdateError("Could not reach GitHub to check for updates.")

    monkeypatch.setattr("gate_studio.api.check_for_update", unreachable)

    # The single-install lock must be released when nothing was started; a
    # second press has to report the same real error, not "already installing".
    assert client.post("/api/update/install").status_code == 503
    assert client.post("/api/update/install").status_code == 503
