"""Transport tests against a fake Times Gate, so no hardware is required."""

from __future__ import annotations

import base64
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import httpx

from gate_studio.device import transport as transport_module
from gate_studio.device.errors import DeviceError, DeviceErrorKind
from gate_studio.device.transport import (
    HW400,
    HW402,
    DeviceTransport,
    FrameIds,
    lcd_index,
    lcd_mask,
    probe_endpoint,
)

TOKEN = 4242


class _Handler(BaseHTTPRequestHandler):
    received: list[dict] = []
    token = TOKEN

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        length = int(self.headers.get("content-length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        if payload.get("LocalToken") != self.token:
            self._send(400, {"error_code": "DeviceToken is err"})
            return
        _Handler.received.append(payload)
        command = payload.get("Command")
        if command == "Channel/GetAllConf":
            self._send(200, {"error_code": 0, "DeviceName": "Fake Gate", "Hardware": 400})
        elif command == "Draw/SendHttpGif":
            self._send(200, {"error_code": 0, "PicID": payload.get("PicID")})
        else:
            self._send(200, {"error_code": 0})

    def _send(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args: object) -> None:  # keep test output clean
        pass


@pytest.fixture()
def fake_gate():
    _Handler.received = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def test_get_all_conf_injects_local_token(fake_gate: int) -> None:
    with DeviceTransport("127.0.0.1", fake_gate, TOKEN, HW400) as gate:
        reply = gate.get_all_conf()
    assert reply["error_code"] == 0
    assert _Handler.received[-1]["LocalToken"] == TOKEN


def test_missing_token_is_reported_as_token_error(fake_gate: int) -> None:
    with DeviceTransport("127.0.0.1", fake_gate, None, HW400) as gate:
        with pytest.raises(DeviceError) as info:
            gate.get_all_conf()
    assert info.value.kind is DeviceErrorKind.TOKEN
    assert info.value.raw and "DeviceToken" in info.value.raw


def test_wrong_token_is_reported_as_token_error(fake_gate: int) -> None:
    with DeviceTransport("127.0.0.1", fake_gate, 1, HW400) as gate:
        with pytest.raises(DeviceError) as info:
            gate.get_all_conf()
    assert info.value.kind is DeviceErrorKind.TOKEN


class _FailingClient:
    """Stands in for httpx so error classification is deterministic."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def post(self, *args: object, **kwargs: object) -> object:
        raise self.exc

    def close(self) -> None:
        pass


def test_closed_port_is_reported_as_refused() -> None:
    gate = DeviceTransport(
        "127.0.0.1",
        80,
        TOKEN,
        HW400,
        client=_FailingClient(httpx.ConnectError("WinError 10061: connection refused")),
    )
    with pytest.raises(DeviceError) as info:
        gate.get_all_conf()
    assert info.value.kind is DeviceErrorKind.REFUSED
    assert "127.0.0.1:80" in info.value.message
    assert "port" in (info.value.hint or "").lower()


def test_unreachable_host_is_reported_as_network_error() -> None:
    gate = DeviceTransport(
        "10.0.0.1",
        80,
        TOKEN,
        HW400,
        client=_FailingClient(httpx.ConnectError("No route to host")),
    )
    with pytest.raises(DeviceError) as info:
        gate.get_all_conf()
    assert info.value.kind is DeviceErrorKind.NETWORK


def test_silent_socket_is_reported_as_timeout() -> None:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        with DeviceTransport("127.0.0.1", port, TOKEN, HW400, timeout=0.4) as gate:
            with pytest.raises(DeviceError) as info:
                gate.get_all_conf()
        assert info.value.kind is DeviceErrorKind.TIMEOUT
    finally:
        listener.close()


class _JsonClient:
    """Returns one canned device reply without opening a socket."""

    def __init__(self, body: dict) -> None:
        self.body = body

    def post(self, *args: object, **kwargs: object) -> httpx.Response:
        return httpx.Response(200, json=self.body)

    def close(self) -> None:
        pass


def test_device_return_code_timeout_is_reported_as_timeout() -> None:
    gate = DeviceTransport(
        "127.0.0.1",
        9000,
        TOKEN,
        HW402,
        client=_JsonClient({"ReturnCode": 1, "ReturnMessage": "command timeout"}),
    )
    with pytest.raises(DeviceError) as info:
        gate.get_all_conf()
    assert info.value.kind is DeviceErrorKind.TIMEOUT
    assert "command timeout" in info.value.message
    assert "power-cycle" in (info.value.hint or "").lower()


def test_device_return_code_error_is_not_treated_as_success() -> None:
    gate = DeviceTransport(
        "127.0.0.1",
        9000,
        TOKEN,
        HW402,
        client=_JsonClient({"ReturnCode": 1, "ReturnMessage": "Only accept JSON parameters"}),
    )
    with pytest.raises(DeviceError) as info:
        gate.get_all_conf()
    assert info.value.kind is DeviceErrorKind.DEVICE
    assert "Only accept JSON parameters" in info.value.message


def test_send_frame_encodes_jpeg_and_panel_mask(fake_gate: int) -> None:
    with DeviceTransport("127.0.0.1", fake_gate, TOKEN, HW400) as gate:
        gate.send_frame(b"\xff\xd8fake-jpeg", panels=[2], pic_id=7)
    sent = _Handler.received[-1]
    assert sent["Command"] == "Draw/SendHttpGif"
    assert sent["PicWidth"] == 128
    assert sent["PicNum"] == 1
    assert sent["PicOffset"] == 0
    assert sent["PicID"] == 7
    assert sent["PicSpeed"] == 1000
    assert sent["LcdArray"] == [0, 0, 1, 0, 0]
    assert base64.b64decode(sent["PicData"]) == b"\xff\xd8fake-jpeg"


def test_send_frames_batches_independent_panels_in_one_command_list(fake_gate: int) -> None:
    with DeviceTransport("127.0.0.1", fake_gate, TOKEN, HW400) as gate:
        gate.send_frames(
            [
                (b"\xff\xd8panel-a", [0], 11),
                (b"\xff\xd8panel-b", [3], 12),
            ]
        )
    sent = _Handler.received[-1]
    assert sent["Command"] == "Draw/CommandList"
    commands = sent["CommandList"]
    assert [item["PicID"] for item in commands] == [11, 12]
    assert [item["LcdArray"] for item in commands] == [
        [1, 0, 0, 0, 0],
        [0, 0, 0, 1, 0],
    ]
    assert base64.b64decode(commands[1]["PicData"]) == b"\xff\xd8panel-b"


def test_clear_text_removes_every_overlay(fake_gate: int) -> None:
    with DeviceTransport("127.0.0.1", fake_gate, TOKEN, HW400) as gate:
        gate.clear_text(4)
    sent = _Handler.received[-1]
    assert sent["Command"] == "Draw/ClearHttpText"
    assert sent["LcdId"] == 4
    assert sent["TextId"] == -1


def test_send_item_list_uses_fast_update_without_background(fake_gate: int) -> None:
    items = [{"TextId": 3, "type": 22, "TextString": "42%"}]
    with DeviceTransport("127.0.0.1", fake_gate, TOKEN, HW400) as gate:
        gate.send_item_list(3, items)
    sent = _Handler.received[-1]
    assert sent["Command"] == "Draw/SendHttpItemList"
    assert sent["LcdIndex"] == 3
    assert sent["NewFlag"] == 0
    assert sent["ItemList"] == items
    assert "BackgroudGif" not in sent


def test_send_item_list_setup_uses_misspelled_background_field(fake_gate: int) -> None:
    with DeviceTransport("127.0.0.1", fake_gate, TOKEN, HW400) as gate:
        gate.send_item_list(
            1,
            [{"TextId": 1, "type": 22, "TextString": "hi"}],
            background_gif="http://127.0.0.1/background.gif",
            new_flag=True,
        )
    sent = _Handler.received[-1]
    assert sent["NewFlag"] == 1
    assert sent["BackgroudGif"] == "http://127.0.0.1/background.gif"


def test_frame_ids_increase_monotonically() -> None:
    ids = FrameIds(start=5)
    allocated = [ids.next() for _ in range(3)]
    assert allocated == [5, 6, 7]
    assert ids.current == 8


def test_frame_ids_restart_after_a_device_reset() -> None:
    ids = FrameIds(start=5)
    assert [ids.next() for _ in range(2)] == [5, 6]
    ids.reset()
    assert ids.next() == 1
    assert ids.current == 2
    ids.reset(start=10)
    assert ids.next() == 10


def test_lcd_helpers() -> None:
    assert lcd_mask([0, 4]) == [1, 0, 0, 0, 1]
    assert lcd_index(3) == 3
    with pytest.raises(ValueError):
        lcd_index(5)


def test_probe_endpoint_reports_ok_and_name(fake_gate: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(transport_module.ENDPOINTS, HW400, (fake_gate, "/post"))
    outcome = probe_endpoint("127.0.0.1", HW400, TOKEN)
    assert outcome.ok is True
    assert outcome.device_name == "Fake Gate"
    assert outcome.port == fake_gate


def test_probe_endpoint_reports_token_without_failing(fake_gate: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(transport_module.ENDPOINTS, HW402, (fake_gate, "/divoom_api"))
    outcome = probe_endpoint("127.0.0.1", HW402, None)
    assert outcome.ok is False
    assert outcome.kind == DeviceErrorKind.TOKEN.value


class _TimeoutClient:
    """Records the timeout each request was sent with."""

    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def post(self, *args: object, **kwargs: object) -> httpx.Response:
        self.timeouts.append(float(kwargs["timeout"]))  # type: ignore[arg-type]
        return httpx.Response(200, json={"error_code": 0, "ReturnCode": 0})


def test_one_request_can_shorten_the_transport_timeout() -> None:
    """A shutdown push gives each request only the time it has left."""
    client = _TimeoutClient()
    transport = DeviceTransport(
        "192.0.2.1", 9000, None, HW402, timeout=12.0, client=client
    )

    transport.send_frame(b"jpeg", [0], 1, timeout=0.75)
    assert client.timeouts == [0.75]

    transport.send_item_list(
        0, [{"TextString": "--", "type": 22}], timeout=1.25
    )
    assert client.timeouts[-1] == 1.25

    transport.send_frame(b"jpeg", [0], 2)
    assert client.timeouts[-1] == 12.0
    transport.close()
