"""Windows session messages that blank the Gate before the PC goes away."""

from __future__ import annotations

import sys
import time

import pytest

from gate_studio.session import (
    PBT_APMRESUMEAUTOMATIC,
    PBT_APMRESUMESUSPEND,
    PBT_APMSUSPEND,
    WTS_SESSION_LOGOFF,
    WTS_SESSION_LOGON,
    WM_ENDSESSION,
    WM_POWERBROADCAST,
    WM_QUERYENDSESSION,
    WM_WTSSESSION_CHANGE,
    SessionWatch,
    classify,
)


def test_shutdown_blanks_the_display_with_a_retry() -> None:
    assert classify(WM_QUERYENDSESSION, 0) == ("offline", "the PC is shutting down")
    # The end-session pass retries a blank that ran out of time or found the
    # device busy; a successful first blank is deduplicated by the agent.
    assert classify(WM_ENDSESSION, 1) == ("offline", "the PC is shutting down")


def test_a_cancelled_shutdown_brings_the_readings_back() -> None:
    assert classify(WM_ENDSESSION, 0) == ("resume", "the shutdown was cancelled")


def test_sleep_and_wake() -> None:
    assert classify(WM_POWERBROADCAST, PBT_APMSUSPEND) == (
        "offline",
        "the PC is going to sleep",
    )
    assert classify(WM_POWERBROADCAST, PBT_APMRESUMEAUTOMATIC) == (
        "resume",
        "the PC woke up",
    )
    assert classify(WM_POWERBROADCAST, PBT_APMRESUMESUSPEND) == (
        "resume",
        "the PC woke up",
    )


def test_sign_out_and_sign_in() -> None:
    assert classify(WM_WTSSESSION_CHANGE, WTS_SESSION_LOGOFF) == (
        "offline",
        "the PC signed out",
    )
    assert classify(WM_WTSSESSION_CHANGE, WTS_SESSION_LOGON) == (
        "resume",
        "the PC signed in",
    )


def test_unrelated_messages_are_left_alone() -> None:
    assert classify(0x0001, 0) is None  # WM_CREATE
    assert classify(WM_POWERBROADCAST, 0x0013) is None  # PBT_APMRESUMECRITICAL
    assert classify(WM_WTSSESSION_CHANGE, 0x0007) is None  # lock/unlock are live


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows messages")
def test_hidden_window_receives_shutdown_sleep_and_wake() -> None:
    """Exercise the real window (handle widths, message loop and stop path)."""
    events: list[tuple[str, str | None]] = []
    watch = SessionWatch(
        lambda reason: events.append(("offline", reason)),
        lambda: events.append(("resume", None)),
    )
    if not watch.start():
        pytest.skip("no window station available")
    try:
        for message, wparam in (
            (WM_QUERYENDSESSION, 0),
            (WM_ENDSESSION, 1),
            (WM_ENDSESSION, 0),
            (WM_POWERBROADCAST, PBT_APMSUSPEND),
            (WM_POWERBROADCAST, PBT_APMRESUMEAUTOMATIC),
        ):
            assert watch._post_message(watch._hwnd, message, wparam, 0)
            time.sleep(0.1)
    finally:
        watch.stop()

    assert watch._hwnd is None
    assert events == [
        ("offline", "the PC is shutting down"),
        ("offline", "the PC is shutting down"),
        ("resume", None),
        ("offline", "the PC is going to sleep"),
        ("resume", None),
    ]
