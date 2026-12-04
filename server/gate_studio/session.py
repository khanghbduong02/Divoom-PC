"""Windows session hooks: leave the Gate offline before the PC goes away.

The Gate can only be updated while this app is running, so a hard power cut
cannot be announced.  A normal shutdown, restart, sign-out or sleep *is*
announced to every top-level window first, which gives the agent one last
chance to replace the live readings with ``--`` instead of leaving the last
values frozen on the screens.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import uuid
from collections.abc import Callable
from threading import Event, Thread

log = logging.getLogger(__name__)

WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
WM_POWERBROADCAST = 0x0218
WM_WTSSESSION_CHANGE = 0x02B1

PBT_APMSUSPEND = 0x0004
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMEAUTOMATIC = 0x0012

WTS_SESSION_LOGOFF = 0x0000
WTS_SESSION_LOGON = 0x0001

#: ERROR_CLASS_ALREADY_EXISTS
_ERROR_CLASS_EXISTS = 1410


def classify(message: int, wparam: int) -> tuple[str, str] | None:
    """What a Windows session message means for the display.

    Returns ``("offline", reason)`` or ``("resume", reason)``.  Kept free of
    ctypes so the rules are testable without a window.
    """
    if message == WM_QUERYENDSESSION:
        return ("offline", "the PC is shutting down")
    if message == WM_ENDSESSION:
        if wparam:
            # Retry here on purpose: the query pass may have run out of time
            # or found the device lock busy.  A successful blank is
            # deduplicated by the agent, so this costs no request in the
            # common case.
            return ("offline", "the PC is shutting down")
        return ("resume", "the shutdown was cancelled")
    if message == WM_POWERBROADCAST:
        if wparam == PBT_APMSUSPEND:
            return ("offline", "the PC is going to sleep")
        if wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
            return ("resume", "the PC woke up")
    if message == WM_WTSSESSION_CHANGE:
        if wparam == WTS_SESSION_LOGOFF:
            return ("offline", "the PC signed out")
        if wparam == WTS_SESSION_LOGON:
            return ("resume", "the PC signed in")
    return None


class SessionWatch:
    """A hidden top-level window that hears Windows' shutdown and power events.

    The window is created on its own thread because it owns the message loop.
    Callbacks run on that thread while Windows waits for the window procedure,
    which is exactly what a final device push needs.  ``start()`` returns False
    when the platform has no such events or the window could not be created.
    """

    def __init__(
        self,
        on_offline: Callable[[str], None],
        on_resume: Callable[[], None],
    ) -> None:
        self.on_offline = on_offline
        self.on_resume = on_resume
        self._thread: Thread | None = None
        self._ready = Event()
        self._hwnd: int | None = None
        self._wndproc = None
        self._post_message = None
        self._class_name = f"GateThemeStudioSession-{uuid.uuid4().hex[:8]}"

    # -- lifecycle -----------------------------------------------------
    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        self._thread = Thread(target=self._run, name="session-watch", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)
        return self._hwnd is not None

    def stop(self) -> None:
        thread = self._thread
        if thread is None:
            return
        if self._hwnd and self._post_message is not None:
            try:
                self._post_message(self._hwnd, WM_CLOSE, 0, 0)
            except Exception:  # noqa: BLE001 - shutting down must not raise
                pass
        thread.join(timeout=2.0)
        self._thread = None

    # -- window thread -------------------------------------------------
    def _notify(self, action: str, reason: str) -> None:
        try:
            if action == "offline":
                self.on_offline(reason)
            else:
                self.on_resume()
        except Exception:  # noqa: BLE001 - a failed push must not break the loop
            log.exception("session %s handler failed", action)

    def _run(self) -> None:
        try:
            import ctypes.wintypes as wt
            from ctypes import WINFUNCTYPE, POINTER, byref, c_int, c_ssize_t

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class WNDCLASSW(ctypes.Structure):
                _fields_ = [
                    ("style", wt.UINT),
                    ("lpfnWndProc", WINFUNCTYPE(c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)),
                    ("cbClsExtra", c_int),
                    ("cbWndExtra", c_int),
                    ("hInstance", wt.HINSTANCE),
                    ("hIcon", wt.HICON),
                    ("hCursor", wt.HANDLE),
                    ("hbrBackground", wt.HBRUSH),
                    ("lpszMenuName", wt.LPCWSTR),
                    ("lpszClassName", wt.LPCWSTR),
                ]

            class MSG(ctypes.Structure):
                _fields_ = [
                    ("hwnd", wt.HWND),
                    ("message", wt.UINT),
                    ("wParam", wt.WPARAM),
                    ("lParam", wt.LPARAM),
                    ("time", wt.DWORD),
                    ("pt", wt.POINT),
                ]

            wndproc_type = WNDCLASSW._fields_[1][1]

            def proc(hwnd, message, wparam, lparam):
                try:
                    event = classify(int(message), int(wparam))
                    if event is not None:
                        self._notify(*event)
                except Exception:  # noqa: BLE001 - the message loop must survive
                    log.exception("session message handling failed")
                if message == WM_QUERYENDSESSION:
                    return 1  # yes, this app can shut down
                if message == WM_CLOSE:
                    user32.DestroyWindow(hwnd)
                    return 0
                if message == WM_DESTROY:
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hwnd, message, wparam, lparam)

            self._wndproc = wndproc_type(proc)  # keep the callback alive

            user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
            user32.DefWindowProcW.restype = c_ssize_t
            user32.CreateWindowExW.argtypes = [
                wt.DWORD,
                wt.LPCWSTR,
                wt.LPCWSTR,
                wt.DWORD,
                c_int,
                c_int,
                c_int,
                c_int,
                wt.HWND,
                wt.HANDLE,
                wt.HINSTANCE,
                wt.HANDLE,
            ]
            user32.CreateWindowExW.restype = wt.HWND
            user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
            user32.PostMessageW.restype = wt.BOOL
            self._post_message = user32.PostMessageW
            user32.PostQuitMessage.argtypes = [c_int]
            user32.DestroyWindow.argtypes = [wt.HWND]
            user32.RegisterClassW.argtypes = [POINTER(WNDCLASSW)]
            user32.RegisterClassW.restype = wt.ATOM
            user32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
            kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wt.HINSTANCE

            instance = kernel32.GetModuleHandleW(None)
            window_class = WNDCLASSW()
            window_class.lpfnWndProc = self._wndproc  # type: ignore[assignment]
            window_class.hInstance = instance
            window_class.lpszClassName = self._class_name
            if not user32.RegisterClassW(byref(window_class)):
                error = ctypes.get_last_error()
                if error != _ERROR_CLASS_EXISTS:
                    log.warning("could not register the session window (error %s)", error)
                    return
            # A hidden top-level window: message-only windows do not receive
            # WM_QUERYENDSESSION or the power broadcasts.
            hwnd = user32.CreateWindowExW(
                0,
                self._class_name,
                "Gate Theme Studio",
                0,
                0,
                0,
                0,
                0,
                None,
                None,
                instance,
                None,
            )
            if not hwnd:
                log.warning("could not create the session window (error %s)", ctypes.get_last_error())
                return

            wts = None
            try:
                wts = ctypes.WinDLL("wtsapi32", use_last_error=True)
                # NOTIFY_FOR_THIS_SESSION.  Failure only costs the sign-out
                # message; shutdown and sleep still arrive.
                if not wts.WTSRegisterSessionNotification(hwnd, 0):
                    log.info("sign-out notifications are unavailable")
                    wts = None
            except OSError:
                wts = None

            self._hwnd = int(hwnd)
            self._ready.set()
            log.info("session watch listening for shutdown, sleep and sign-out")

            message = MSG()
            while user32.GetMessageW(byref(message), None, 0, 0) > 0:
                user32.TranslateMessage(byref(message))
                user32.DispatchMessageW(byref(message))

            if wts is not None:
                wts.WTSUnRegisterSessionNotification(hwnd)
            user32.UnregisterClassW(self._class_name, instance)
        except Exception:  # noqa: BLE001 - no session events is not fatal
            log.exception("session watch could not start")
        finally:
            self._hwnd = None
            self._ready.set()


def start_session_watch(
    on_offline: Callable[[str], None],
    on_resume: Callable[[], None],
) -> SessionWatch | None:
    """Start watching Windows session events, or return None when unsupported."""
    watch = SessionWatch(on_offline, on_resume)
    if not watch.start():
        watch.stop()
        return None
    return watch
