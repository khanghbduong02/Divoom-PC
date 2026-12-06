"""The local agent: REST for editing/pushing, WebSocket for live preview."""

from __future__ import annotations

import ast
import asyncio
import base64
import contextlib
import json
import logging
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from datetime import datetime
from typing import Literal
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event, Lock, RLock, Thread
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .auth import TokenAuthMiddleware
from .config import ConfigStore
from .desktop import autostart_enabled, autostart_supported, set_autostart
from .device import (
    DeviceError,
    DeviceErrorKind,
    DeviceTransport,
    ExternalSnapshot,
    ExternalWatchError,
    FrameIds,
    diff_snapshots,
    discover,
    discover_cloud,
    fetch_snapshot,
    probe_endpoint,
    probe_host,
    scan_subnet,
)
from .device.discovery import local_prefixes
from .library import SavedLibrary
from .models import (
    CHART_PLATE_SECONDS,
    MAX_NATIVE_ITEMS,
    MIN_ARTWORK_REFRESH,
    MIN_SMOOTH_REFRESH,
    SMOOTH_SECONDS,
    AppConfig,
    AppSettings,
    Background,
    DeviceConfig,
    Panel,
    PausedPanel,
    Theme,
    artwork_interval,
    smooth_interval,
    is_native_layer,
)
from .units import is_temperature
from .native import (
    NativePanel,
    build_items,
    frames_digest,
    prune_backgrounds,
    save_background,

    setup_items,
    snapshot_layers,
)
from .panel_exchange import (
    MAX_PANEL_FILE_BYTES,
    build_panel_export,
    export_filename,
    parse_panel_import,
)
from .presets import list_presets, load_preset
from .render import encode_jpeg, encode_png, render_all, render_all_frames
from .render.renderer import render_test_panel
from .sensors import SensorCollector
from .update import (
    UpdateError,
    UpdateInfo,
    check_for_update,
    download_update,
    launch_updater,
    pending_download,
    install_state,
    read_update_log,
    running_from_update_folder,
    schedule_app_exit,
    smart_app_control_state,
    update_log_path,
)

log = logging.getLogger(__name__)

#: How many frame uploads to allow before clearing the device's frame-ID
#: cache. The Times Gate starts showing "Loading" again after roughly 100
#: frames in one PicID sequence, so reset with a safety margin below that.
#: Resetting every 32 frames (the old behavior) made the loading flash too often.
#: How often the overlay is cleared before a frame, as a guard against an item
#: list the external watcher did not see.  A clear can briefly show the device's
#: own face, so this is a safety net, not a refresh.
SMOOTH_CLEAR_EVERY = 300.0

PIC_RESET_EVERY = 80

STATIC_DIR = Path(__file__).parent / "static"


def _resource_root() -> Path:
    """Project root in a source checkout, bundle root inside the one-file exe."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parents[2]


#: Windows sensor helper bundled with the exe or kept in tools/ in a checkout
SENSOR_SETUP_SCRIPT = _resource_root() / "tools" / "setup-sensors.ps1"


class AppState:
    """Everything the routes share, kept off module globals so tests can isolate."""

    def __init__(
        self,
        store: ConfigStore,
        collector: SensorCollector | None = None,
        port: int = 8765,
    ) -> None:
        self.store = store
        self.port = port
        self.library = SavedLibrary(store.data_dir)
        self.config: AppConfig = store.load()
        #: what the panels currently show; edits only replace it on Apply/Send
        self.applied_theme: Theme = (self.config.applied_theme or self.config.theme).model_copy(
            deep=True
        )
        if self.config.applied_theme is None:
            # Remember the first design as applied, so later drafts stay drafts
            # even if the app restarts before the user presses Apply/Send all.
            self.config.applied_theme = self.applied_theme.model_copy(deep=True)
            self.save()
        self.collector = collector or SensorCollector()
        #: Only one replacement may be in flight: a second click used to start a
        #: second helper, and two helpers fighting over the same file is how an
        #: update ends up half applied. The app exits seconds later, so the lock
        #: is never released on the success path.
        self.update_install_lock = Lock()
        self.ids = FrameIds()
        self.frames_since_reset = 0
        self._transport: DeviceTransport | None = None
        self._transport_key: tuple | None = None
        # Re-entrant: native setup may be entered from the push loop, which
        # already holds this lock, while /api/send enters it directly.
        self.frame_lock = RLock()
        self.last_replies: list[dict[str, object]] = []
        self.last_error: dict[str, object] | None = None
        #: native item-list layouts currently installed on the device
        self.native_layouts: dict[int, NativePanel] = {}
        #: evidence that the Gate actually fetched a hosted native plate
        self.native_fetches = 0
        self.native_last_fetch: dict[str, object] | None = None
        self.native_last_fetch_by_panel: dict[int, dict[str, object]] = {}
        #: plate fetches since the last install; two mean a real re-fetch
        self.native_post_install_fetches: dict[int, int] = {}
        #: when a re-fetch was last handled per panel and its current backoff
        self.native_recovered_at: dict[int, float] = {}
        self.native_recovery_backoff: dict[int, float] = {}
        self.native_recoveries = 0
        #: first time a line panel asked for more history; bounds that wait
        self.line_wait_since: dict[int, float] = {}
        #: panels whose requested plate is not installed yet (line history)
        self.native_pending: set[int] = set()
        #: panels whose old plate was kept because their line history is short
        self.native_stale: set[int] = set()
        #: the pixels last pushed per panel, so an idle panel is not rewritten
        self.smooth_hashes: dict[int, bytes] = {}
        self.smooth_due: float = 0.0
        self.smooth_frames: int = 0
        #: last overlay clear per panel; a slow safety clear guards against a
        #: Divoom-app item list appearing after the first frame
        self.smooth_cleared_at: dict[int, float] = {}
        #: when the hosted artwork (a text-mark or classic plate) was refreshed
        self.native_setup_at = 0.0
        #: consecutive failed text pushes; a single one must not rebuild panels
        self.native_failures = 0
        self.native_failure_since = 0.0
        self.native_rebuild_at = 0.0

        # screens another app changed; persisted so a restart cannot overwrite them
        self._pause_lock = Lock()
        self.paused_panels: dict[int, PausedPanel] = {
            panel.panel: panel for panel in self.config.paused_panels
        }
        #: the last Divoom-app layout we saw (not what our own pushes drew)
        self.external_snapshot: ExternalSnapshot | None = None
        self.external_status: dict[str, object] = {
            "ok": False,
            "last_checked": None,
            "message": None,
        }

        # always-on pushing
        self.last_frames: dict[int, bytes] = {}
        self.last_push_at: float | None = None
        self.skipped_frames = 0
        self._push_thread: Thread | None = None
        self._stop_push = Event()
        self._next_push = 0.0
        self.device_online = False
        #: take the screens back after the Gate was unreachable, without letting
        #: the Divoom-app watcher pause them again while it boots
        self.takeover_pending = bool(self.config.settings.restore_on_start)
        self._last_rediscovery = 0.0

        #: the Gate was deliberately left showing "--" because this PC is
        #: shutting down, sleeping, signing out or quitting the app
        self.metrics_offline = False
        self.offline_since: float | None = None
        self.offline_reason = ""
        #: monotonic instant before which the push loop must not overwrite the
        #: offline frames (a shutdown or sleep can take several seconds)
        self.offline_until = 0.0

        # Divoom-cloud watcher; separate from the push loop so a slow cloud
        # request can never hold up sensor updates.
        self._watch_thread: Thread | None = None
        self._stop_watch = Event()
        self._watch_stopping = False
        self._watch_next = 0.0
        self._watch_ready = Event()
        self._watch_restarts = 0
        self._takeover_version = 0
        self._skip_external_once = False

    def start_pusher(self) -> None:
        if self._push_thread and self._push_thread.is_alive():
            return
        self._stop_push.clear()
        self._push_thread = Thread(
            target=_push_loop, args=(self,), name="auto-push", daemon=True
        )
        self._push_thread.start()

    def stop_pusher(self) -> None:
        self._stop_push.set()
        if self._push_thread:
            self._push_thread.join(timeout=2.0)
            self._push_thread = None

    def start_watcher(self) -> None:
        if self._watch_thread and self._watch_thread.is_alive():
            return
        self._watch_stopping = False
        self._stop_watch.clear()
        self._watch_thread = Thread(
            target=_watch_loop, args=(self,), name="external-watch", daemon=True
        )
        self._watch_thread.start()
        log.info("external watch started")

    def ensure_watcher(self) -> None:
        """Restart the Divoom-app watcher if it died unexpectedly."""
        if self._stop_push.is_set() or self._watch_stopping:
            return
        settings = self.config.settings
        if not settings.external_watch or not self.config.device.configured:
            return
        thread = self._watch_thread
        if thread is not None and thread.is_alive():
            return
        log.warning("external watch stopped; restarting it")
        self._watch_restarts += 1
        try:
            self.start_watcher()
        except Exception:  # noqa: BLE001 - never let a watcher restart stop pushes
            log.exception("could not restart external watch")

    def stop_watcher(self) -> None:
        self._watch_stopping = True
        self._stop_watch.set()
        if self._watch_thread:
            self._watch_thread.join(timeout=2.0)
            self._watch_thread = None

    # -- config --------------------------------------------------------
    def save(self) -> None:
        self.store.save(self.config)

    def apply_config(self, config: AppConfig) -> None:
        self.config = config
        self.close_transport()
        # A different device has not seen these frames, and even the same device
        # may have forgotten them while the config was being changed.
        self.last_frames.clear()
        self.native_layouts.clear()
        self.line_wait_since.clear()
        self.native_pending.clear()
        self.native_stale.clear()
        self.reset_smooth_state()
        self.native_setup_at = 0.0
        self.external_snapshot = None
        self._watch_next = 0.0

    def close_transport(self) -> None:
        if self._transport is not None:
            self._transport.close()
        self._transport = None
        self._transport_key = None

    def transport(self) -> DeviceTransport:
        device = self.config.device
        if not device.configured:
            raise DeviceError(
                DeviceErrorKind.NOT_CONFIGURED,
                "No device is configured yet.",
                hint="Run the connection wizard and enter the Times Gate IP address.",
            )
        key = (device.host, device.port, device.protocol, device.local_token)
        if self._transport is None or self._transport_key != key:
            self.close_transport()
            self._transport = DeviceTransport(
                device.host or "",
                device.port,
                device.local_token,
                device.protocol,
            )
            self._transport_key = key
        return self._transport

    def note_device_offline(self) -> None:
        """Forget device-held state so the next connection rebuilds it.

        A Times Gate does not keep local custom item lists across every reboot.
        Keeping ``native_layouts`` around would make the next successful call
        send only text updates to a panel whose background is gone.
        """
        self.device_online = False
        self.native_layouts.clear()
        self.line_wait_since.clear()
        self.native_pending.clear()
        self.native_stale.clear()
        self.reset_smooth_state()
        self.native_setup_at = 0.0
        self.last_frames.clear()
        if self.config.settings.restore_on_start:
            self.takeover_pending = True

    def reset_smooth_state(self) -> None:
        """Forget per-panel frame state after a device change."""
        self.smooth_cleared_at.clear()
        self.smooth_hashes.clear()
        self.smooth_due = 0.0

    def reset_smooth_panel(self, index: int) -> None:
        self.smooth_cleared_at.pop(index, None)
        self.smooth_hashes.pop(index, None)

    # -- offline display -----------------------------------------------
    def offline_status(self) -> dict[str, object]:
        return {
            "active": self.metrics_offline,
            "since": self.offline_since,
            "reason": self.offline_reason,
        }

    def show_pc_offline(
        self,
        reason: str = "the PC is offline",
        *,
        hold: float = 60.0,
        budget: float = 20.0,
        timeout: float = 2.5,
    ) -> bool:
        """Leave every panel showing an offline state before this PC goes away.

        Numbers become ``--`` and bars, gauge sweeps and graphs go to zero, so
        a display that is no longer receiving sensor data cannot be mistaken
        for a live one.  This is called from the Windows session hook (a
        shutdown, restart, sign-out or sleep), from a tray/headless quit, and
        from ``POST /api/system/offline``.

        Live text is blanked in place.  A panel that also has baked bars, gauge
        sweeps or graphs is redrawn as a whole offline frame, because those are
        pixels and would otherwise keep yesterday's reading underneath.  Only
        the redrawn panels lose their native layout, so a text-only panel can
        come back with a flash-free text update instead of a Loading screen.
        """
        # A shutdown and its end-session message should not push twice.
        if self.metrics_offline and hold > 0 and time.monotonic() < self.offline_until:
            return True
        if not self.config.device.configured:
            return False
        theme = self.applied_theme
        paused = self.paused_indices()
        targets = [
            index
            for index, panel in enumerate(theme.panels)
            if index not in paused and not _is_empty_panel(panel)
        ]
        if not targets:
            return False

        # An empty values mapping is "no metric is available": every number
        # formats as --, and every baked widget paints its empty state.
        values: dict[str, float | None] = {}
        now = datetime.now()
        unit = self.config.settings.temperature_unit
        deadline = time.monotonic() + max(0.5, budget)
        # Never wait on the push loop forever: Windows gives a shutdown a few
        # seconds, and this call runs inside the window procedure.
        if not self.frame_lock.acquire(timeout=min(1.5, max(0.25, budget))):
            log.warning("display stayed live: the update loop was busy")
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self.frame_lock.release()
            log.warning("display stayed live: no time left for a push")
            return False
        # Each request may use at most what is left of the budget, so a slow
        # first answer cannot make a shutdown wait past Windows' patience.
        transport = self._offline_transport(min(timeout, remaining))
        complete = True
        try:
            native = {
                index
                for index in self.native_layouts
                if index in targets and index < len(theme.panels)
            }
            # A panel whose readings are all live text needs no new artwork:
            # its numbers can become "--" without making the Gate reload a
            # GIF and flash its Loading screen.  A baked bar, ring or graph
            # does need a redrawn picture to reach zero.
            raster = [
                index
                for index in targets
                if index not in native or bool(snapshot_layers(theme.panels[index]))
            ]
            # The offline picture owns these panels from now on (whether or not
            # the push below fits in the shutdown budget), so the next live pass
            # must repaint them even if the readings are unchanged.
            for index in raster:
                self.smooth_hashes.pop(index, None)
            def time_left() -> float:
                """Never let one request outlast the little time we have."""
                return min(timeout, max(0.25, deadline - time.monotonic()))

            # A redrawn panel is one request and the most visible part, so it
            # goes first.  A text-only panel needs only the item lists below.
            if raster:
                if time.monotonic() >= deadline:
                    complete = False
                else:
                    images = render_all(
                        theme,
                        values,
                        self.store.media_dir,
                        now,
                        history={},
                        temperature_unit=unit,
                    )
                    results = _push(
                        self,
                        raster,
                        images,
                        transport=transport,
                        timeout=time_left(),
                        deadline=deadline,
                    )
                    if len(results) != len(raster):
                        complete = False
                    # The device now shows the offline picture for these
                    # panels, so drop their live layout even if a later text
                    # send runs out of time.  Otherwise the next push would
                    # put live numbers over the zeroed bars and graphs.
                    for index in raster:
                        self.native_layouts.pop(index, None)
                        self.last_frames.pop(index, None)
                    self.native_setup_at = 0.0
            # Blank the live numbers too: the frame above contains them as
            # pixels, but a device that keeps its old item layer would draw the
            # previous reading on top of it.
            for index in sorted(native):
                if time.monotonic() >= deadline:
                    complete = False
                    break
                items = build_items(theme.panels[index], values, now, unit, marks=False)
                if not items:
                    continue
                transport.send_item_list(index, items, timeout=time_left())
                log.info(
                    "offline panel %d: %s",
                    index,
                    " ".join(str(item["TextString"]) for item in items),
                )
            if not complete:
                log.warning(
                    "ran out of time leaving the display offline; it will retry"
                )
                return False

            # Set the hold while this thread still owns the push lock, or the
            # update loop could send one live reading between the release and
            # the assignment.  Text-only panels keep their layout and come
            # back with a flash-free text update; the redrawn panels were
            # invalidated above.
            self.metrics_offline = True
            self.offline_since = time.time()
            self.offline_reason = reason
            self.offline_until = time.monotonic() + max(0.0, hold)
            self.device_online = True
            self.takeover_pending = False
            self.last_error = None
        except DeviceError as exc:
            log.warning("could not leave the display offline: %s", exc.message)
            self.last_error = exc.as_dict()
            return False
        finally:
            self.frame_lock.release()
            transport.close()

        log.info("display left offline (%s)", reason)
        return True

    def resume_metrics(self) -> None:
        """Let the push loop take the panels back with live readings."""
        self.offline_until = 0.0
        self.metrics_offline = False
        self.offline_since = None
        self.offline_reason = ""
        self._next_push = 0.0
        # A live pass must repaint the "--" panels even if the readings match
        # what was on screen before the hold.
        self.smooth_hashes.clear()
        self.smooth_due = 0.0

    def _offline_transport(self, timeout: float = 2.5) -> DeviceTransport:
        """A short-timeout connection for a push that must finish quickly."""
        device = self.config.device
        return DeviceTransport(
            device.host or "",
            device.port,
            device.local_token,
            device.protocol,
            timeout=timeout,
        )

    def maybe_rediscover(self) -> bool:
        """Follow a Gate whose DHCP address changed after a reboot.

        The saved IP is only a hint. Divoom's LAN discovery returns the
        current address; match it by the stable device id and probe both
        hardware revisions before updating the config.
        """
        device = self.config.device
        if not device.configured or device.device_id is None:
            return False
        now = time.monotonic()
        if now - self._last_rediscovery < 30.0:
            return False
        self._last_rediscovery = now
        try:
            found = discover_cloud(timeout=4.0)
        except DeviceError:
            return False
        candidates = [
            item
            for item in found
            if str(item.get("device_id")) == str(device.device_id)
            and item.get("ip")
        ]
        if not candidates:
            # Divoom's cloud discovery is often empty even when the Gate is on
            # the LAN.  Fall back to the same subnet scan the wizard uses and
            # match the stable DeviceId from the reply.
            for prefix in local_prefixes()[:2]:
                for outcome in scan_subnet(prefix, device.local_token, timeout=0.8):
                    if not outcome.ok or not outcome.raw:
                        continue
                    try:
                        raw = ast.literal_eval(outcome.raw)
                    except (ValueError, SyntaxError):
                        continue
                    if isinstance(raw, dict) and str(raw.get("DeviceId")) == str(device.device_id):
                        candidates = [{"ip": outcome.host, "protocol": outcome.protocol}]
                        break
                if candidates:
                    break
        for candidate in candidates:
            host = str(candidate["ip"])
            known_protocol = candidate.get("protocol")
            preferred = (
                known_protocol
                if known_protocol in ("hw400", "hw402")
                else device.protocol
            )
            protocols = (preferred, "hw400" if preferred == "hw402" else "hw402")
            for protocol in dict.fromkeys(protocols):
                outcome = probe_endpoint(host, protocol, device.local_token, timeout=6.0)
                if not outcome.ok:
                    continue
                if host != device.host or outcome.protocol != device.protocol:
                    log.info(
                        "device moved to %s:%s (%s); updating saved connection",
                        host,
                        outcome.port,
                        outcome.protocol,
                    )
                    device.host = host
                    device.port = outcome.port
                    device.protocol = outcome.protocol
                    self.close_transport()
                    self.external_snapshot = None
                    self._watch_next = 0.0
                    self.save()
                self.device_online = True
                return True
        return False

    def device_summary(self) -> dict[str, object]:
        device = self.config.device
        return {
            "configured": device.configured,
            "host": device.host,
            "port": device.port,
            "protocol": device.protocol,
            "local_token_set": device.local_token is not None,
            "name": device.name,
            "device_id": device.device_id,
        }

    # -- external apps / paused screens --------------------------------
    def paused_snapshot(self) -> list[dict[str, object]]:
        with self._pause_lock:
            return [
                panel.model_dump(mode="json")
                for panel in self.paused_panels.values()
            ]

    def paused_indices(self) -> set[int]:
        with self._pause_lock:
            return set(self.paused_panels)

    def _save_pauses_locked(self) -> None:
        self.config.paused_panels = [
            self.paused_panels[index] for index in sorted(self.paused_panels)
        ]
        self.save()

    def pause_panels(
        self,
        panels: list[int],
        source: Literal["external", "manual"] = "manual",
        reason: str = "",
    ) -> list[dict[str, object]]:
        """Stop sending these screens until the user resumes them."""
        indices = [int(panel) for panel in dict.fromkeys(panels) if 0 <= int(panel) <= 4]
        if not indices:
            return self.paused_snapshot()
        with self.frame_lock:
            with self._pause_lock:
                for index in indices:
                    self.paused_panels[index] = PausedPanel(
                        panel=index, source=source, reason=reason
                    )
                    # force a fresh frame when the screen is resumed
                    self.last_frames.pop(index, None)
                self._save_pauses_locked()
        return self.paused_snapshot()

    def resume_panels(self, panels: list[int]) -> list[dict[str, object]]:
        indices = {int(panel) for panel in panels if 0 <= int(panel) <= 4}
        if not indices:
            return self.paused_snapshot()
        with self.frame_lock:
            with self._pause_lock:
                # An explicit resume/Apply owns these screens now.  A cloud
                # read that started before this moment must not pause them
                # again when it returns, and the next read becomes the new
                # baseline instead of reviving the old pause.
                self._takeover_version += 1
                self._skip_external_once = True
                changed = False
                for index in indices:
                    if self.paused_panels.pop(index, None) is not None:
                        self.last_frames.pop(index, None)
                        # Its background may not have survived the pause (the
                        # Gate could have rebooted, or a setup may have dropped
                        # it).  Drop only this layout; the push loop re-installs
                        # it, and the other panels keep updating without a
                        # full reload.
                        self.native_layouts.pop(index, None)
                        self.line_wait_since.pop(index, None)
                        self.native_pending.discard(index)
                        self.native_stale.discard(index)
                        self.reset_smooth_panel(index)
                        changed = True
                if changed:
                    self._save_pauses_locked()
        return self.paused_snapshot()

    def resume_external_pauses(self) -> list[int]:
        """Take back screens the Divoom app changed while our app was away.

        Manual pauses are deliberate and stay.  External pauses are cleared
        when restoring after an app/device restart.
        """
        with self._pause_lock:
            indices = [
                index
                for index, panel in self.paused_panels.items()
                if panel.source == "external"
            ]
        if indices:
            self.resume_panels(indices)
            log.info("restored %d screen(s) after restart", len(indices))
        return indices

    def clear_pauses(self) -> None:
        self.resume_panels(list(range(5)))

    def external_watch_state(self) -> dict[str, object]:
        return {
            "enabled": bool(self.config.settings.external_watch),
            "ok": bool(self.external_status.get("ok")),
            "last_checked": self.external_status.get("last_checked"),
            "message": self.external_status.get("message"),
        }

    def takeover_version(self) -> int:
        with self._pause_lock:
            return self._takeover_version

    def apply_external_snapshot(
        self, snapshot: ExternalSnapshot, takeover_version: int | None = None
    ) -> list[int]:
        """Pause screens the Divoom app changed since the previous cloud read."""
        changed = diff_snapshots(self.external_snapshot, snapshot)
        self.external_snapshot = snapshot
        if takeover_version is not None and takeover_version != self.takeover_version():
            # The user pressed Apply/Resume while this read was in flight.
            return []
        with self._pause_lock:
            if self._skip_external_once:
                # Apply/Resume wins; make this layout the new baseline.
                self._skip_external_once = False
                return []
        if changed:
            reason = (
                "The Divoom app changed the display layout. Updates are paused so it is not overwritten."
                if len(changed) == 5
                else "The Divoom app changed this screen. Updates are paused so it is not overwritten."
            )
            self.pause_panels(changed, source="external", reason=reason)
        return changed

    def ensure_device_id(self) -> int | None:
        """Fetch the Divoom device id once, using a separate short connection."""
        device = self.config.device
        if device.device_id is not None:
            return device.device_id
        if not device.configured:
            return None
        transport = DeviceTransport(
            device.host or "",
            device.port,
            device.local_token,
            device.protocol,
        )
        try:
            reply = transport.get_all_conf()
        finally:
            transport.close()
        raw = reply.get("DeviceId") or reply.get("device_id")
        try:
            device_id = int(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            device_id = None
        if device_id is not None:
            device.device_id = device_id
            self.save()
        return device_id


# -- request bodies ----------------------------------------------------
class ProbeRequest(BaseModel):
    host: str = Field(min_length=1, max_length=253)
    local_token: int | None = None


class ConnectRequest(BaseModel):
    host: str = Field(min_length=1, max_length=253)
    port: int = 80
    protocol: str = "hw400"
    local_token: int | None = None


class SendRequest(BaseModel):
    panels: list[int] | None = None
    #: the editor's current draft, so a click on Apply is not raced by the
    #: editor's debounced autosave
    theme: Theme | None = None


class TestFrameRequest(BaseModel):
    panel: int = 0


class ApplyPresetRequest(BaseModel):
    #: when set, only this panel is replaced instead of the whole theme
    panel: int | None = None


class SettingsPatch(BaseModel):
    refresh_interval: float | None = None
    push_interval: float | None = None
    auto_push: bool | None = None
    restore_on_start: bool | None = None
    external_watch: bool | None = None
    external_check_interval: float | None = Field(default=None, ge=2, le=60)
    autostart: bool | None = None
    temperature_unit: Literal["c", "f"] | None = None
    #: push the editor's own rendering as a whole-panel frame
    smooth_live: bool | None = None
    #: charts travel as device text marks on a fixed plate
    live_marks: bool | None = None
    #: seconds between frame pushes, or between classic plate redraws
    artwork_refresh: int | None = Field(
        default=None, ge=MIN_SMOOTH_REFRESH, le=3600
    )


class PanelPauseRequest(BaseModel):
    paused: bool = True
    source: Literal["external", "manual"] = "manual"
    reason: str = Field(default="", max_length=300)


class SaveThemeRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class SavePanelRequest(BaseModel):
    panel: int = Field(ge=0, le=4)
    name: str = Field(min_length=1, max_length=80)


class ApplySavedPanelRequest(BaseModel):
    panel: int = Field(ge=0, le=4)


class AutostartRequest(BaseModel):
    enabled: bool


class OfflineRequest(BaseModel):
    #: true leaves the Gate showing "--"; false brings live readings back
    active: bool = True


# -- helpers -----------------------------------------------------------
def _error_response(exc: DeviceError, status: int = 502) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": exc.as_dict()})


def _is_empty_panel(panel: Panel) -> bool:
    """A panel nobody has given layers or a background to yet.

    Its accent does not draw anything on its own, so changing only the accent
    still leaves the screen empty. A custom background is visible and counts
    as content, even when there are no layers on top of it.
    """
    return not panel.layers and panel.background == Background()


def _edited_panels(theme: Theme) -> list[int]:
    return [index for index, panel in enumerate(theme.panels) if not _is_empty_panel(panel)]


def _native_gif_panel(name: str) -> int | None:
    """The panel in a ``native-<theme>-<panel>-<hex>.gif`` media name."""
    parts = name.split("-", 3)
    if len(parts) != 4 or parts[0] != "native":
        return None
    try:
        panel = int(parts[2])
    except ValueError:
        return None
    return panel if 0 <= panel <= 4 else None


def _live_marks_active(state: AppState) -> bool:
    """Whether charts are drawn as live text marks.

    The gauge marker, bar fill and line series move as items; the plate keeps
    only each chart's track.  Marks need native mode: without text items and a
    LAN-fetched background the panel is a plain JPEG, so it keeps the smooth
    charts.
    """
    settings = state.config.settings
    return bool(
        not settings.smooth_live
        and settings.native_stats
        and settings.allow_lan
        and settings.live_marks
    )


def _smooth_active(state: AppState) -> bool:
    """Whether the live whole-panel frame path runs for this configuration.

    Frames travel inside the request, so unlike the hosted plate they do not
    need the app's LAN server.
    """
    settings = state.config.settings
    return bool(settings.native_stats and settings.smooth_live)


def _theme_history(
    state: AppState, theme: Theme
) -> dict[str, list[tuple[float, float | None]]]:
    """History windows for every line layer, shared by artwork and live marks."""
    windows: dict[str, int] = {}
    for panel in theme.panels:
        for layer in panel.layers:
            if layer.kind == "metric" and layer.visible and layer.widget == "line":
                windows[layer.metric] = max(windows.get(layer.metric, 0), layer.history_minutes)
    if not windows:
        return {}
    full = state.collector.history_window(max(windows.values()) * 60)
    return {metric: full[metric] for metric in windows if metric in full}


def _render_theme(state: AppState, theme: Theme, *, static_only: bool = False) -> list:
    """Render every panel, giving line layers only the history they ask for."""
    return render_all(
        theme,
        state.collector.snapshot(),
        state.store.media_dir,
        history=_theme_history(state, theme),
        temperature_unit=state.config.settings.temperature_unit,
        static_only=static_only,
        live_marks=_live_marks_active(state),
    )


def _render_theme_frames(
    state: AppState, theme: Theme, *, static_only: bool = False
) -> list[list[tuple]]:
    """Render every panel without collapsing animated GIF backgrounds."""
    return render_all_frames(
        theme,
        state.collector.snapshot(),
        state.store.media_dir,
        history=_theme_history(state, theme),
        temperature_unit=state.config.settings.temperature_unit,
        static_only=static_only,
        live_marks=_live_marks_active(state),
        max_frames=40,
    )


#: Without live marks a static plate bakes the line graph, so give the
#: collector a few real samples first.  Installing a blank graph and then
#: replacing it would flash Loading twice; the previous screen stays for a few
#: seconds instead.  With live marks the line is an item, so there is no wait.
CHART_LINE_MIN_SAMPLES = 8
#: A missing sensor must not block a panel forever: after this long, install
#: the plate with whatever history exists (the outline and live numbers still
#: work), and let a later Apply fill in the graph.
CHART_LINE_WAIT_SECONDS = 30.0


def _line_history_ready(
    panel: Panel, history: dict[str, list[tuple[float, float | None]]]
) -> bool:
    """Whether every visible line layer has enough points for a useful plate."""
    lines = [
        layer
        for layer in panel.layers
        if layer.visible and layer.kind == "metric" and layer.widget == "line"
    ]
    if not lines:
        return True
    return all(
        len([value for _stamp, value in history.get(layer.metric, []) if value is not None])
        >= CHART_LINE_MIN_SAMPLES
        for layer in lines
    )


def _lan_ip() -> str | None:
    """Best-effort LAN address the Times Gate can use to fetch a background."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def _background_url(state: AppState, name: str) -> str | None:
    host = _lan_ip()
    if host is None:
        return None
    return (
        f"http://{host}:{state.port}/media/{name}"
        f"?token={quote(state.store.token())}"
    )


def _active_native_panels(state: AppState, theme: Theme, requested: list[int] | None = None) -> list[int]:
    paused = state.paused_indices()
    candidates = requested if requested is not None else _edited_panels(theme)
    return [
        index
        for index in candidates
        if 0 <= index < len(theme.panels)
        and index not in paused
        and not _is_empty_panel(theme.panels[index])
    ]


#: Seconds to hold text pushes after the plate is installed, so the Gate can
#: fetch it before an item list arrives.  A first install fetches the whole
#: plate; a scheduled redraw replaces one the device is already serving, and a
#: six-second hold there would freeze the numbers for two fifths of a 15 s
#: cadence.
FIRST_INSTALL_HOLD = 6.0
REDRAW_HOLD = 2.5


def _setup_native(
    state: AppState, theme: Theme, panels: list[int], *, scheduled: bool = False
) -> bool:
    """Install a stable background and native text for ``panels``.

    The device fetches the static artwork once via ``BackgroudGif`` and then
    only ``SendHttpItemList`` items change, avoiding repeated JPEG uploads.
    ``scheduled`` is set only by the timer redraw: the device is already
    serving this panel's plate, so the text push after it can resume sooner
    than after a plate the Gate has never fetched (Apply, restart, recovery).
    """
    if not state.config.settings.native_stats:
        return False
    if not state.config.settings.allow_lan:
        # Callers already fall back to JPEG updates when LAN access is off.
        # Do not leave a red "device error" behind for a supported fallback.
        return False
    targets = _active_native_panels(state, theme, panels)
    if not targets:
        return False
    values = state.collector.snapshot()
    now = datetime.now()
    history = _theme_history(state, theme)
    rendered = _render_theme_frames(state, theme, static_only=True)
    marks = _live_marks_active(state)
    # Applying one panel must not forget the item layouts of the other native
    # panels: they still need their text updates on every push.  Keep only
    # layouts that are still active, so a deleted or paused panel is dropped.
    still_active = set(
        _active_native_panels(
            state, theme, list(range(len(theme.panels)))
        )
    )
    layouts: dict[int, NativePanel] = {
        index: layout
        for index, layout in state.native_layouts.items()
        if index in still_active
    }
    pending: set[int] = set()
    kept: set[int] = set()
    installed_artwork = False
    with state.frame_lock:
        try:
            transport = state.transport()
            for index in targets:
                # With live marks the plate holds only the graph's track and the
                # series is sent as text items, so a short history is not baked
                # as an empty chart: install immediately instead of waiting.
                if not marks and not _line_history_ready(theme.panels[index], history):
                    # The line is baked into a still plate.  Wait for a few real
                    # samples instead of installing a blank graph, then let the
                    # push loop retry; a later second setup would flash Loading.
                    # The wait is bounded: a missing sensor must not freeze the
                    # panel's live text forever.
                    if index in state.native_layouts:
                        # An old plate is better than replacing it with a
                        # blank graph; keep its live text layout while the
                        # history for a full refresh is still short.  Report
                        # this separately from the first-install wait: the
                        # push loop cannot retry it, so Apply must not claim
                        # it will appear in a few seconds.
                        kept.add(index)
                        continue
                    now_mono = time.monotonic()
                    since = state.line_wait_since.setdefault(index, now_mono)
                    if now_mono - since < CHART_LINE_WAIT_SECONDS:
                        pending.add(index)
                        continue
                else:
                    state.line_wait_since.pop(index, None)
                # One static frame on purpose.  A GIF background plus a native
                # item list puts the Gate into two rendering modes at once; the
                # HACS troubleshooting notes document that combination getting
                # stuck on Loading.  A static GIF and live text is the proven
                # hybrid.  Pressing Apply refreshes the baked chart shapes.
                frames = rendered[index][:1]
                digest = frames_digest(frames)
                current = state.native_layouts.get(index)
                # A text push proves the device accepts items, not that its
                # hosted background survived a silent reboot.  Re-install even
                # a live panel's unchanged artwork now and then so it cannot
                # stay as text on black.
                stale = (
                    current is not None
                    and current.installed_at > 0
                    and state.config.settings.artwork_refresh > 0
                    and time.monotonic() - current.installed_at
                    >= NATIVE_REINSTALL_SECONDS
                )
                if current is not None and current.digest == digest and not stale:
                    # The device already shows these exact pixels.  Re-sending
                    # the artwork would reload the panel for nothing, so keep
                    # the installed background and just refresh the text below.
                    # Restart the redraw timer: otherwise a plate whose pixels
                    # did not change (a flat line, a missing sensor) stays due
                    # forever, and every tick would land here instead of
                    # sending the live values.
                    layouts[index] = replace(
                        current, redraw_at=time.monotonic()
                    )
                    continue
                name = save_background(
                    state.store,
                    theme.id,
                    index,
                    [image for image, _delay in frames],
                    [delay for _image, delay in frames],
                )
                url = _background_url(state, name)
                if url is None:
                    raise DeviceError(
                        DeviceErrorKind.NETWORK,
                        "Could not determine this PC's LAN address for the native background.",
                    )
                items = setup_items(
                    theme.panels[index],
                    values,
                    now,
                    state.config.settings.temperature_unit,
                    variant=digest[:4],
                    history=history,
                    marks=marks,
                )
                try:
                    # The initial fetch after this install is not a re-fetch.
                    # Reset before sending so it is counted if it arrives while
                    # the request is in flight.
                    state.native_post_install_fetches[index] = 0
                    # Recover a panel left in the old item-list/GIF mode, but
                    # only when there is no live layout to protect.  Clearing
                    # an existing panel first would blank its text if the
                    # setup below failed.  A first install has nothing to
                    # lose and is the path that can be stuck on Loading.
                    if current is None:
                        clear = getattr(transport, "clear_text", None)
                        if clear is not None:
                            with contextlib.suppress(DeviceError):
                                clear(index)
                    transport.send_item_list(
                        index,
                        items,
                        background_gif=url,
                        new_flag=True,
                    )
                except DeviceError:
                    # Drop the file this attempt wrote: the device is still
                    # showing the previous artwork, which must keep being
                    # served, and an unreachable Gate must not leave a new
                    # GIF behind every two seconds.
                    with contextlib.suppress(OSError):
                        state.store.media_path(name).unlink()
                    raise
                installed_artwork = True
                # The device accepted the new artwork, so the old file it may
                # still have cached can go.
                prune_backgrounds(state.store, theme.id, index, name)
                layouts[index] = NativePanel(
                    panel=index,
                    background_name=name,
                    digest=digest,
                    installed_at=time.monotonic(),
                    redraw_at=time.monotonic(),
                    installed_wall=time.time(),
                )
                # The log shows exactly which values the device received, so a
                # real session proves the artwork carries no stale numbers.
                log.info(
                    "native panel %d: %s, %d text item(s): %s",
                    index,
                    name,
                    len(items),
                    " ".join(str(item["TextString"]) for item in items),
                )
        except DeviceError as exc:
            state.last_error = exc.as_dict()
            # Keep every layout that was already live (and any panel whose new
            # setup succeeded before this failure).  Clearing all of them would
            # freeze the healthy panels' live text until another Apply.  Their
            # redraw timer is bumped too: an unreachable Gate must not make
            # this loop re-render and rewrite a plate every few seconds.
            failed_at = time.monotonic()
            state.native_layouts = {
                index: (
                    replace(layout, redraw_at=failed_at)
                    if index in targets and layout.installed_at > 0
                    else layout
                )
                for index, layout in layouts.items()
            }
            state.native_pending.difference_update(targets)
            state.native_pending.update(pending)
            state.native_stale.difference_update(targets)
            state.native_stale.update(kept)
            state.native_setup_at = 0.0
            return False
        state.native_layouts = layouts
        state.native_pending.difference_update(targets)
        state.native_pending.update(pending)
        state.native_stale.difference_update(targets)
        state.native_stale.update(kept)
        state.native_setup_at = time.monotonic()
        state.last_push_at = time.time()
        if installed_artwork:
            # Give the Gate time to fetch and decode the new plate before the
            # first item list arrives.  A push during that fetch can time out,
            # and a timeout used to clear the layout and install the plate
            # again, which is the Loading flash this path exists to avoid.
            hold = REDRAW_HOLD if scheduled else FIRST_INSTALL_HOLD
            state._next_push = max(state._next_push, time.monotonic() + hold)
        state.last_error = None
        state.last_replies = [
            {
                "panel": index,
                "ok": True,
                "native": True,
                "background": layout.background_name,
            }
            for index, layout in layouts.items()
        ]
        return bool(layouts)


#: Every native panel's unchanged artwork is re-installed this often: a text
#: push proves the items were accepted, not that the hosted background survived
#: a silent reboot.  Only used while the user has artwork refreshes enabled.
NATIVE_REINSTALL_SECONDS = 600.0

#: Failed text pushes before the artwork is rebuilt.  One dropped request is a
#: Wi-Fi hiccup, not a reboot: re-sending the background for it would make the
#: Gate flash its Loading screen for nothing.  A streak must also last this long
#: and rebuilds are rate-limited, so one permanently failing panel cannot turn
#: into a rebuild loop that flashes every few seconds.
NATIVE_FAILURE_LIMIT = 5
NATIVE_FAILURE_SECONDS = 20.0
NATIVE_REBUILD_COOLDOWN = 300.0

#: The initial plate download plus one later fetch is evidence that the Gate
#: reloaded the background and may have lost the item layout.  Recovery starts
#: at five minutes and doubles after each one, so a device that re-fetches
#: periodically cannot turn it into a Loading loop.
NATIVE_RECOVERY_COOLDOWN = 300.0
NATIVE_RECOVERY_BACKOFF_MAX = 3600.0


def _native_safety_due(state: AppState, index: int) -> bool:
    """Whether an unchanged panel is due for the periodic safety re-install."""
    if _live_marks_active(state):
        # A scheduled reload would flash the screen; live text marks prove the
        # device is alive without touching the picture.
        return False
    if state.config.settings.artwork_refresh <= 0:
        return False
    layout = state.native_layouts.get(index)
    installed_at = getattr(layout, "installed_at", 0.0)
    return (
        installed_at > 0
        and time.monotonic() - installed_at >= NATIVE_REINSTALL_SECONDS
    )


def _native_refresh_panels(state: AppState) -> list[int]:
    """Active native panels whose artwork contains baked tracks or labels.

    With live marks the artwork is only each chart's track, so no value can
    change it and a scheduled redraw would flash the Loading screen for
    nothing.
    """
    if _live_marks_active(state):
        return []
    paused = state.paused_indices()
    panels = state.applied_theme.panels
    return [
        index
        for index in state.native_layouts
        if index not in paused
        and 0 <= index < len(panels)
        and bool(snapshot_layers(panels[index]))
    ]


def _native_safety_panels(state: AppState) -> list[int]:
    """Panels whose unchanged artwork is due for a safety re-install."""
    paused = state.paused_indices()
    panels = state.applied_theme.panels
    return [
        index
        for index in state.native_layouts
        if index not in paused
        and 0 <= index < len(panels)
        and _native_safety_due(state, index)
    ]


def _missing_native_panels(state: AppState) -> list[int]:
    """Active native panels that have no item layout installed yet."""
    active = _active_native_panels(
        state, state.applied_theme, list(range(len(state.applied_theme.panels)))
    )
    return [index for index in active if index not in state.native_layouts]


def _native_background_due(state: AppState) -> bool:
    """Whether a panel with baked bars/graphs or gauge rings needs fresh artwork.

    Each installed layout carries its own redraw clock.  Reading the last
    successful setup instead would park a classic chart for the whole safety
    interval after one failed redraw, which is the frozen-graph symptom this
    path exists to remove.  ``installed_at`` remains the safety clock, so an
    unchanged plate (identical pixels) can restart this timer without
    postponing the periodic re-install.
    """
    if not state.native_layouts:
        return False
    interval = state.config.settings.artwork_refresh
    if interval <= 0:
        # Fixed image: only Apply redraws the artwork, so the Gate never shows
        # its Loading screen on its own.
        return False
    now = time.monotonic()
    for index in _native_refresh_panels(state):
        layout = state.native_layouts.get(index)
        redraw_at = getattr(layout, "redraw_at", 0.0) or getattr(
            layout, "installed_at", 0.0
        )
        if redraw_at > 0 and now - redraw_at >= interval:
            return True
    return False


def _native_refetch_due(state: AppState) -> list[tuple[int, float]]:
    """Panels with evidence that the Gate reloaded their installed plate.

    The first fetch after an install is the normal download.  A second fetch
    for the same layout means the Gate reloaded the background, which can
    happen on a reboot, wake or a lost screen; its item layout may be gone, so
    the panel is a candidate for one re-install.  A single stray media probe
    is not enough.  The recovery backoff starts at five minutes and doubles
    after each recovery, so a device that re-fetches periodically cannot turn
    this into a Loading loop.
    """
    now = time.time()
    paused = state.paused_indices()
    due: list[tuple[int, float]] = []
    for index, layout in list(state.native_layouts.items()):
        if index in paused or layout.installed_wall <= 0:
            continue
        if state.native_post_install_fetches.get(index, 0) < 2:
            continue
        recovered_at = state.native_recovered_at.get(index, 0.0)
        backoff = state.native_recovery_backoff.get(
            index, NATIVE_RECOVERY_COOLDOWN
        )
        if now - recovered_at < backoff:
            continue
        due.append((index, now))
    return due


def _recover_refetched(state: AppState) -> list[int]:
    """Drop a re-fetched panel's layout so the push loop re-installs it."""
    due = _native_refetch_due(state)
    dropped: list[int] = []
    for index, recovered_at in due:
        state.native_recovered_at[index] = recovered_at
        previous = state.native_recovery_backoff.get(
            index, NATIVE_RECOVERY_COOLDOWN
        )
        state.native_recovery_backoff[index] = min(
            NATIVE_RECOVERY_BACKOFF_MAX,
            max(NATIVE_RECOVERY_COOLDOWN, previous * 2),
        )
        if state.native_layouts.pop(index, None) is not None:
            dropped.append(index)
    if dropped:
        state.native_recoveries += len(dropped)
        state.native_setup_at = 0.0
        log.warning(
            "Gate re-fetched the plate for panel(s) %s; re-installing once",
            dropped,
        )
    return dropped


def _panels_showing_temperature(theme: Theme) -> set[int]:
    """Panels whose artwork carries a baked °C/°F suffix."""
    return {
        index
        for index, panel in enumerate(theme.panels)
        if any(
            layer.visible
            and layer_index + 1 <= MAX_NATIVE_ITEMS
            and layer.kind == "metric"
            and layer.widget in ("number", "gauge")
            and is_temperature(layer.metric)
            for layer_index, layer in enumerate(panel.layers)
        )
    }


def _apply_autostart(state: AppState, enabled: bool) -> bool:
    """Persist the choice only after Windows actually accepts it.

    Saving first meant the setting could read "on" forever while the Run entry
    was missing, which is how a machine ends up never starting the app at login
    and never checking for updates. If the write does not take, the saved value
    stays as it was and the caller reports the failure.
    """
    if enabled and running_from_update_folder(state.store.data_dir):
        # The login entry would point into the app-data folder, where the next
        # update deletes the file. The real install has to be replaced first.
        raise HTTPException(
            status_code=409,
            detail=(
                "This session is running the downloaded copy. Replace the installed "
                "file first, then turn on Start with Windows."
            ),
        )
    if not autostart_supported():
        state.config.settings.autostart = enabled
        state.save()
        return False
    applied = set_autostart(enabled)
    if applied != enabled:
        raise HTTPException(
            status_code=409,
            detail=(
                "Windows did not keep the startup entry. Check that this account can "
                "write its own Run key, or add the app to Startup in Windows Settings."
            ),
        )
    state.config.settings.autostart = enabled
    state.save()
    return applied


def _drop_temperature_layouts(state: AppState) -> None:
    """Make panels with a baked °C/°F re-install their artwork.

    The unit setting changes pixels, not just text, so only the panels that
    actually show a temperature are dropped; the others keep their layout and
    do not flash.
    """
    changed = _panels_showing_temperature(state.applied_theme)
    keep = {
        index: layout
        for index, layout in state.native_layouts.items()
        if index not in changed
    }
    if keep != state.native_layouts:
        state.native_layouts = keep
        state.native_setup_at = 0.0


def _panel_has_live_text(panel: Panel) -> bool:
    """Whether this panel gets a text update on every push.

    A gauge counts: its ring is artwork, but the value inside it is an item.
    """
    return any(
        layer.visible
        and (
            is_native_layer(layer)
            or (layer.kind == "metric" and layer.widget == "gauge")
        )
        for layer in panel.layers
    )


def _note_native_failure(state: AppState) -> bool:
    """Count a failed text push; True when the device should be rebuilt."""
    now = time.monotonic()
    if state.native_failures == 0:
        state.native_failure_since = now
    state.native_failures += 1
    if state.native_failures < NATIVE_FAILURE_LIMIT:
        return False
    if now - state.native_failure_since < NATIVE_FAILURE_SECONDS:
        return False
    if now - state.native_rebuild_at < NATIVE_REBUILD_COOLDOWN:
        return False
    state.native_failures = 0
    state.native_failure_since = 0.0
    state.native_rebuild_at = now
    return True


def _note_native_success(state: AppState) -> None:
    state.native_failures = 0
    state.native_failure_since = 0.0


def _refresh_native_background(state: AppState) -> bool:
    """Re-render the baked bars/graphs and gauge rings, preserving text layouts.

    A no-target setup is not a device failure: paused panels must stay paused
    and must not make the app take the screens back from the Divoom app.
    """
    due = _native_refresh_panels(state)
    previous = dict(state.native_layouts)
    if due and _setup_native(state, state.applied_theme, due, scheduled=True):
        # Keep only the text-only layouts that were not part of this refresh;
        # a panel that lost all live text must not linger in the map.
        keep = {
            index: layout
            for index, layout in previous.items()
            if index not in due
            and 0 <= index < len(state.applied_theme.panels)
            and _panel_has_live_text(state.applied_theme.panels[index])
        }
        state.native_layouts = {**keep, **state.native_layouts}
        return True
    if state.last_error is not None:
        state.note_device_offline()
        state.maybe_rediscover()
    return False


def _update_smooth(state: AppState, panels: list[int] | None = None) -> bool:
    """Push the editor's own rendering as a whole-panel frame.

    A single-frame ``Draw/SendHttpGif`` paints a 128x128 JPEG in place on this
    firmware, so the charts, gauges and numbers are the editor's own pixels and
    the panel never shows the Loading screen that the picture-fetch paths do.
    The Gate needs about a second and a half to paint a frame, so the chosen
    interval is the cadence of the push; a frame whose pixels did not change is
    skipped instead of rewriting an idle panel.
    """
    settings = state.config.settings
    if not _smooth_active(state):
        return False
    if panels is None and time.monotonic() < state.smooth_due:
        return False
    theme = state.applied_theme
    paused = state.paused_indices()
    candidates = panels if panels is not None else _edited_panels(theme)
    targets = [index for index in candidates if index not in paused]
    if not targets:
        return False
    sent = 0
    # The cadence counts from when this pass started, not from when the device
    # answered: a one-second paint would otherwise stretch 3 s into 4 s.
    started = time.monotonic()
    try:
        transport = state.transport()
        images = _render_theme(state, theme)
        for index in targets:
            if (
                index not in state.smooth_cleared_at
                or time.time() - state.smooth_cleared_at[index] >= SMOOTH_CLEAR_EVERY
            ):
                # An active item list owns the screen until its overlay is
                # cleared, and a frame pushed underneath it never paints.
                transport.clear_text(index)
                state.smooth_cleared_at[index] = time.time()
                # The clear may drop the panel to its own face; forgetting the
                # pushed pixels makes the frame below land in the same pass.
                state.smooth_hashes.pop(index, None)
        changed = [
            index
            for index in targets
            if state.smooth_hashes.get(index) != images[index].tobytes()
        ]
        if changed:
            _push(state, changed, images, transport=transport)
            for index in changed:
                state.smooth_hashes[index] = images[index].tobytes()
            sent = len(changed)
    except DeviceError as exc:
        # Any panel may be the one that failed mid-push, and a partly painted
        # screen needs a fresh clear and repaint, so reset every target.
        for index in targets:
            state.reset_smooth_panel(index)
        state.last_error = exc.as_dict()
        return False
    if panels is None:
        state.smooth_due = started + smooth_interval(settings.artwork_refresh)
    state.last_error = None
    state.smooth_frames += sent
    state.last_push_at = time.time()
    state.last_replies = [
        {"panel": index, "ok": True, "smooth": True} for index in targets
    ]
    return True


def _update_native(state: AppState) -> bool:
    """Send the current values as native text items without redrawing panels."""
    if not state.native_layouts:
        return False
    values = state.collector.snapshot()
    now = datetime.now()
    history = _theme_history(state, state.applied_theme)
    transport = state.transport()
    paused = state.paused_indices()
    try:
        for index in list(state.native_layouts):
            if index in paused:
                continue
            items = build_items(
                state.applied_theme.panels[index],
                values,
                now,
                state.config.settings.temperature_unit,
                history=history,
                marks=_live_marks_active(state),
            )
            if not items:
                # Nothing visible at all: there is nothing to clear either.  A
                # chart-only panel is not empty (it sends blank mark slots), and
                # the device rejects an empty list.
                continue
            transport.send_item_list(index, items)
    except DeviceError as exc:
        state.last_error = exc.as_dict()
        # Keep the layout: the static artwork is already installed.  Retrying
        # the text update is cheap and does not flash the panel; re-uploading
        # the artwork every few seconds is what we are trying to avoid.
        return False
    state.last_error = None
    state.last_push_at = time.time()
    state.last_replies = [
        {"panel": index, "ok": True, "native": True}
        for index in state.native_layouts
    ]
    return True


def _reset_pic_ids(state: AppState, transport: DeviceTransport) -> None:
    transport.reset_pic_id()
    state.ids.reset()
    state.frames_since_reset = 0
    log.info("Reset device PicID after %d frames", PIC_RESET_EVERY)


def _reset_pic_ids_on_start(state: AppState) -> None:
    """Clear the device frame IDs without delaying the local HTTP server.

    A saved device can be asleep or slow.  Waiting for it here used to block
    uvicorn's lifespan startup for up to 12 seconds, which made the main
    process time out and report a port conflict even though no server had
    bound the port yet.  The reset is still serialized with frame sends, but
    it no longer prevents the editor from opening.
    """
    try:
        with state.frame_lock:
            transport = state.transport()
            transport.reset_pic_id()
            state.ids.reset()
            state.frames_since_reset = 0
    except DeviceError as exc:
        state.last_error = exc.as_dict()


def _push(
    state: AppState,
    panels: list[int] | None,
    images: list,
    transport: DeviceTransport | None = None,
    timeout: float | None = None,
    deadline: float | None = None,
) -> list[dict[str, object]]:
    with state.frame_lock:
        if transport is None:
            transport = state.transport()
        targets = range(len(images)) if panels is None else panels
        frames = [
            (index, encode_jpeg(images[index]))
            for index in targets
            if 0 <= index < len(images)
        ]
        results: list[dict[str, object]] = []

        batch_sender = getattr(transport, "send_frames", None)
        if len(frames) > 1 and batch_sender is not None:
            # Updating five panels as five separate requests makes the device
            # show its loading state on one screen after another. A command
            # list applies the same batch in one request.
            if state.frames_since_reset + len(frames) > PIC_RESET_EVERY:
                _reset_pic_ids(state, transport)
            batch = [
                (payload, [index], state.ids.next()) for index, payload in frames
            ]
            try:
                reply = (
                    batch_sender(batch)
                    if timeout is None
                    else batch_sender(batch, timeout=timeout)
                )
            except DeviceError as exc:
                if exc.kind is not DeviceErrorKind.DEVICE:
                    raise
                # Older firmware may reject Draw/CommandList.  Keep updating
                # the panels rather than leaving the display behind.
                log.warning("Draw/CommandList rejected; using single-panel sends")
                for index, payload in frames:
                    if deadline is not None and time.monotonic() >= deadline:
                        break
                    result = _send_panel(state, transport, payload, index, timeout)
                    state.last_frames[index] = payload
                    results.append(result)
            else:
                state.frames_since_reset += len(batch)
                for (index, payload), (_, _, pic_id) in zip(frames, batch):
                    state.last_frames[index] = payload
                    results.append(
                        {
                            "panel": index,
                            "ok": True,
                            "pic_id": pic_id,
                            "bytes": len(payload),
                            "reply": reply,
                        }
                    )
        else:
            for index, payload in frames:
                result = _send_panel(state, transport, payload, index, timeout)
                state.last_frames[index] = payload
                results.append(result)
        state.last_replies = results
        state.last_push_at = time.time()
        return results


def _send_panel(
    state: AppState,
    transport: DeviceTransport,
    payload: bytes,
    panel: int,
    timeout: float | None = None,
) -> dict[str, object]:
    """Upload one panel frame, resetting the PicID sequence when due.

    Caller must hold ``state.frame_lock``. The reset happens between frames so
    the next ID is valid for the device's fresh counter.
    """
    if state.frames_since_reset >= PIC_RESET_EVERY:
        _reset_pic_ids(state, transport)
    pic_id = state.ids.next()
    reply = (
        transport.send_frame(payload, [panel], pic_id)
        if timeout is None
        else transport.send_frame(payload, [panel], pic_id, timeout=timeout)
    )
    state.frames_since_reset += 1
    return {
        "panel": panel,
        "ok": True,
        "pic_id": pic_id,
        "bytes": len(payload),
        "reply": reply,
    }


def _apply_draft(state: AppState, panels: list[int] | None) -> None:
    """Copy the editor draft into the design the display is allowed to show."""
    if panels is None:
        state.applied_theme = state.config.theme.model_copy(deep=True)
        state.last_frames.clear()
    else:
        applied = state.applied_theme.model_copy(deep=True)
        for index in panels:
            applied.panels[index] = state.config.theme.panels[index].model_copy(deep=True)
            state.last_frames.pop(index, None)
        state.applied_theme = applied
    state.config.applied_theme = state.applied_theme.model_copy(deep=True)
    state.save()


def _push_loop(state: AppState) -> None:
    """Keep the applied design live: re-render and send on an interval, skipping
    frames whose bytes did not change so an idle panel is not rewritten. Draft
    edits never reach this loop until Apply/Send copies them into applied_theme."""
    while not state._stop_push.wait(0.3):
        settings = state.config.settings
        if not settings.auto_push or not state.config.device.configured:
            continue
        if time.monotonic() < state.offline_until:
            # A shutdown or sleep is about to happen; keep the "--" panels
            # instead of racing one more live reading onto the Gate.
            continue
        if state.metrics_offline:
            # The hold expired without the PC leaving (a cancelled shutdown,
            # or a sleep that did not happen): show live readings again.
            state.metrics_offline = False
            state.offline_since = None
            state.offline_reason = ""
        if state.takeover_pending and settings.restore_on_start:
            # The Gate boots into its last Divoom face. Take the screens back
            # once it is reachable again, including after a DHCP change.
            state.resume_external_pauses()
        state.ensure_watcher()
        now = time.monotonic()
        smooth = _smooth_active(state)
        if smooth:
            # The frame cadence is its own clock: gating it on push_interval
            # would turn a chosen 3 s into 4 s.
            if now < state.smooth_due:
                continue
        elif now < state._next_push:
            continue
        state._next_push = now + settings.push_interval
        try:
            with state.frame_lock:
                if time.monotonic() < state.offline_until:
                    # A shutdown or sleep blanked the panels while this pass
                    # was waiting for the lock; do not undo it with a live
                    # frame that was computed before the offline push.
                    continue
                transport = state.transport()
                if _smooth_active(state):
                    if _update_smooth(state):
                        state.device_online = True
                        state.takeover_pending = False
                        _note_native_success(state)
                        continue
                    if state.last_error is None:
                        # Nothing to paint (every panel is paused): look again
                        # on the normal tick instead of every 0.3 s.
                        state.smooth_due = time.monotonic() + settings.push_interval
                    if state.last_error is not None:
                        state.note_device_offline()
                        state.maybe_rediscover()
                        state._next_push = time.monotonic() + max(
                            3.0, settings.push_interval
                        )
                        # The frame clock ignores _next_push, so back it off too
                        # or a dead device would be retried four times a second.
                        state.smooth_due = state._next_push
                    state.last_push_at = time.time()
                    continue
                if settings.native_stats and settings.allow_lan:
                    _recover_refetched(state)
                    if not state.native_layouts:
                        if _setup_native(
                            state,
                            state.applied_theme,
                            _edited_panels(state.applied_theme),
                        ):
                            state.device_online = True
                            state.takeover_pending = False
                            _note_native_success(state)
                            state.last_push_at = time.time()
                            continue
                        if state.last_error is not None:
                            state.note_device_offline()
                            state.maybe_rediscover()
                            state._next_push = time.monotonic() + max(
                                3.0, settings.push_interval
                            )
                    if state.native_layouts:
                        # A pause/resume or a partial Apply can leave an active
                        # native panel without a layout.  Re-install it so its
                        # live values do not freeze until the next full Apply.
                        missing = _missing_native_panels(state)
                        if missing and _setup_native(
                            state, state.applied_theme, missing
                        ):
                            state.device_online = True
                            state.takeover_pending = False
                            _note_native_success(state)
                            state.last_push_at = time.time()
                            continue
                        if state.last_error is not None:
                            state.note_device_offline()
                            state.maybe_rediscover()
                            state._next_push = time.monotonic() + max(
                                3.0, settings.push_interval
                            )
                            state.last_push_at = time.time()
                            continue
                    if state.native_layouts:
                        # The ten-minute safety timer is independent of the
                        # artwork interval: a clock/temp-only panel must not
                        # wait an hour for its reboot recovery just because the
                        # user chose a long artwork interval.
                        stale = _native_safety_panels(state)
                        if stale and _setup_native(
                            state, state.applied_theme, stale
                        ):
                            state.device_online = True
                            state.takeover_pending = False
                            _note_native_success(state)
                            state.last_push_at = time.time()
                            continue
                        if state.last_error is not None:
                            state.note_device_offline()
                            state.maybe_rediscover()
                            state._next_push = time.monotonic() + max(
                                3.0, settings.push_interval
                            )
                            state.last_push_at = time.time()
                            continue
                    if state.native_layouts and _native_background_due(state):
                        # With live marks off, bars, graphs and gauge rings
                        # are baked into the hosted GIF and refresh on the
                        # slower artwork interval.  With marks on the plate is
                        # only tracks (plus labels and temperature units) and
                        # this path is skipped.  A no-target no-error refresh
                        # falls through to normal text updates instead of
                        # starving them.
                        if _refresh_native_background(state):
                            state.device_online = True
                            state.takeover_pending = False
                            _note_native_success(state)
                            state.last_push_at = time.time()
                            continue
                        if state.last_error is not None:
                            state.last_push_at = time.time()
                            continue
                    if state.native_layouts:
                        if _update_native(state):
                            state.device_online = True
                            state.takeover_pending = False
                            _note_native_success(state)
                        elif _note_native_failure(state):
                            # Only a device that keeps failing is treated as
                            # rebooted; a single dropped request must not cost
                            # the panel a full artwork reload.
                            state.note_device_offline()
                            state.maybe_rediscover()
                    # Do not fall back to a JPEG upload here: that is what
                    # causes the device-wide loading flash.  If native setup
                    # failed, the last stable screen stays untouched.
                    state.last_push_at = time.time()
                    continue
                images = _render_theme(state, state.applied_theme)
                paused = state.paused_indices()
                empty = {
                    index
                    for index, panel in enumerate(state.applied_theme.panels)
                    if _is_empty_panel(panel)
                }
                for index, image in enumerate(images):
                    if index in paused or index in empty:
                        continue
                    payload = encode_jpeg(image)
                    if state.last_frames.get(index) == payload:
                        state.skipped_frames += 1
                        continue
                    result = _send_panel(state, transport, payload, index)
                    state.last_frames[index] = payload
                    state.last_replies = [result]
                state.device_online = True
                state.takeover_pending = False
                state.last_push_at = time.time()
                state.last_error = None
        except DeviceError as exc:
            state.last_error = exc.as_dict()
            state.note_device_offline()
            state.maybe_rediscover()
            state._next_push = time.monotonic() + max(3.0, settings.push_interval)
        except Exception as exc:  # noqa: BLE001 - the loop must survive anything
            state.last_error = {
                "kind": "device",
                "message": f"Update failed: {exc}",
                "raw": None,
                "hint": None,
            }
            state.note_device_offline()


def _watch_loop(state: AppState) -> None:
    """Notice when the Divoom app changes a screen and hand that screen over."""
    try:
        while not state._stop_watch.wait(0.5):
            settings = state.config.settings
            if not settings.external_watch or not state.config.device.configured:
                continue
            now = time.monotonic()
            if now < state._watch_next:
                continue
            state._watch_next = now + settings.external_check_interval
            try:
                device_id = state.ensure_device_id()
                if device_id is None:
                    raise ExternalWatchError("The display's Divoom device id is not known yet.")
                takeover = state.takeover_version()
                snapshot = fetch_snapshot(device_id)
                if state.takeover_pending and settings.restore_on_start:
                    # The Gate is rebooting into its Divoom face. Remember the
                    # baseline but do not treat that face as a user takeover.
                    state.external_snapshot = snapshot
                else:
                    state.apply_external_snapshot(snapshot, takeover_version=takeover)
                state.external_status = {
                    "ok": True,
                    "last_checked": time.time(),
                    "message": None,
                }
            except (ExternalWatchError, DeviceError) as exc:
                state.external_status = {
                    "ok": False,
                    "last_checked": time.time(),
                    "message": exc.message,
                }
            except Exception as exc:  # noqa: BLE001 - the watcher must survive anything
                state.external_status = {
                    "ok": False,
                    "last_checked": time.time(),
                    "message": f"Divoom app watch failed: {exc}",
                }
            finally:
                # The pusher waits for this before its first frame, so startup
                # does not overwrite settings the Divoom app changed.
                state._watch_ready.set()
    except BaseException:
        log.exception("external watch stopped unexpectedly; the pusher will restart it")
        raise


def _theme_with_media(theme: Theme, store: ConfigStore) -> Theme:
    for panel in theme.panels:
        image = panel.background.image
        if image and not store.media_path(image).exists():
            panel.background.image = None
            panel.background.kind = "color"
    return theme


def create_app(
    store: ConfigStore | None = None,
    static_dir: Path | None = None,
    port: int = 8765,
) -> FastAPI:
    store = store or ConfigStore()
    state = AppState(store, port=port)
    static_root = Path(static_dir) if static_dir else STATIC_DIR

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state.collector.start()
        # The device and the PC usually restart together. Screens the Divoom
        # app owned while the PC was off must not keep blocking our design.
        # Manual pauses are left alone.
        if state.config.settings.restore_on_start:
            state.resume_external_pauses()
        state.native_layouts.clear()
        state.native_setup_at = 0.0
        if state.config.device.configured:
            # PicIDs must start clean once per process or panels stay on
            # "loading", but a slow/asleep device must not hold up startup.
            Thread(
                target=_reset_pic_ids_on_start,
                args=(state,),
                name="device-reset",
                daemon=True,
            ).start()
        state.start_watcher()
        if state.config.settings.external_watch and state.config.device.configured:
            # Establish the Divoom-app baseline before the first automatic frame.
            # A timeout keeps a cloud outage from blocking the local display.
            state._watch_ready.wait(timeout=2.5)
        state.start_pusher()
        try:
            yield
        finally:
            state.stop_watcher()
            state.stop_pusher()
            state.collector.stop()
            state.close_transport()

    app = FastAPI(title="Gate Theme Studio", version=__version__, lifespan=lifespan)
    app.state.gate = state
    app.add_middleware(TokenAuthMiddleware, token=store.token())

    # -- basics --------------------------------------------------------
    @app.get("/api/health")
    def health() -> dict[str, object]:
        return {
            "ok": True,
            "version": __version__,
            "device": state.device_summary(),
            "sensors_ok": state.collector.psutil_ok,
        }

    @app.get("/api/config")
    def get_config() -> dict[str, object]:
        return {
            "device": state.device_summary(),
            "settings": state.config.settings.model_dump(),
            "media_dir": str(store.media_dir),
            "data_dir": str(store.data_dir),
        }

    @app.put("/api/config/settings")
    def put_settings(patch: SettingsPatch) -> dict[str, object]:
        settings = state.config.settings
        if patch.refresh_interval is not None:
            settings.refresh_interval = patch.refresh_interval
        if patch.push_interval is not None:
            settings.push_interval = patch.push_interval
        if patch.auto_push is not None:
            settings.auto_push = patch.auto_push
            if patch.auto_push:
                # Resume immediately after an offline leave (for example a
                # cancelled shutdown) instead of waiting out the hold.
                state.resume_metrics()
        if patch.restore_on_start is not None:
            settings.restore_on_start = patch.restore_on_start
            state.native_layouts.clear()
            state.native_setup_at = 0.0
            if patch.restore_on_start:
                state.resume_external_pauses()
        if patch.external_watch is not None:
            if settings.external_watch != patch.external_watch:
                state.external_snapshot = None
                state._watch_next = 0.0
            settings.external_watch = patch.external_watch
        if patch.external_check_interval is not None:
            settings.external_check_interval = patch.external_check_interval
            state._watch_next = 0.0
        restart_required = False
        if patch.temperature_unit is not None:
            if settings.temperature_unit != patch.temperature_unit:
                settings.temperature_unit = patch.temperature_unit
                # The degree and unit are baked into the panel image, so a
                # temperature panel must fetch a new one before the change
                # shows.  Other panels are not touched.
                _drop_temperature_layouts(state)
        if patch.smooth_live is not None:
            if settings.smooth_live != patch.smooth_live:
                was_classic = not settings.live_marks
                settings.smooth_live = patch.smooth_live
                if patch.smooth_live:
                    # Frames paint the editor's own pixels, so text marks stand
                    # down; the config normalizer keeps the same precedence.
                    settings.live_marks = False
                    if was_classic:
                        # A classic plate's stored interval is a redraw gap, not
                        # a frame cadence: a minute would look frozen.
                        settings.artwork_refresh = SMOOTH_SECONDS
                # Whichever path takes over, the panels carry the other style's
                # pixels, so every one of them has to be rebuilt.
                with state.frame_lock:
                    state.native_layouts.clear()
                    state.native_pending.clear()
                    state.native_stale.clear()
                    state.native_setup_at = 0.0
                state.reset_smooth_state()
            settings.artwork_refresh = (
                smooth_interval(settings.artwork_refresh)
                if settings.smooth_live
                else artwork_interval(settings.live_marks, settings.artwork_refresh)
            )
        # A request that also asks for frames leaves live_marks False: the
        # config normalizer keeps the same precedence.
        if patch.live_marks is not None and not patch.smooth_live:
            if patch.live_marks and settings.smooth_live:
                # Choosing text marks is explicit; frames must not fight it.
                settings.smooth_live = False
                state.reset_smooth_state()
            if settings.live_marks != patch.live_marks:
                settings.live_marks = patch.live_marks
                # The plate's pixels differ between the two styles (a baked
                # line, sweep and fill versus their tracks), so every native
                # panel has to be rebuilt before the new choice can show.  Take
                # the frame lock: an install already in flight writes its own
                # layout map back at the end of ``_setup_native``.
                with state.frame_lock:
                    state.native_layouts.clear()
                    state.native_pending.clear()
                    state.native_stale.clear()
                    state.native_setup_at = 0.0
            # A classic plate follows the readings by being redrawn; a plate
            # with live marks is already current and must stay fixed.  Frames
            # own the interval while they are on.
            if not settings.smooth_live:
                settings.artwork_refresh = artwork_interval(
                    settings.live_marks, settings.artwork_refresh
                )
        if patch.artwork_refresh is not None and not settings.live_marks:
            # How often a plate may reload (or a frame may be pushed) is the
            # user's trade-off; each path has its own floor.
            settings.artwork_refresh = (
                smooth_interval(patch.artwork_refresh)
                if settings.smooth_live
                else artwork_interval(False, patch.artwork_refresh)
            )
        if patch.autostart is not None and (
            settings.autostart != patch.autostart
            or autostart_enabled() != patch.autostart
        ):
            _apply_autostart(state, patch.autostart)
        # A mode or cadence change is felt now, not on the old clock.
        state.smooth_due = 0.0
        state._next_push = 0.0
        state.save()
        return {
            "settings": AppSettings.model_validate(settings.model_dump()).model_dump(),
            "restart_required": restart_required,
            "autostart": autostart_enabled(),
        }

    @app.get("/api/system")
    def system() -> dict[str, object]:
        return {
            "version": __version__,
            "autostart": autostart_enabled(),
            "autostart_supported": autostart_supported(),
            "frozen": bool(getattr(sys, "frozen", False)),
            "data_dir": str(store.data_dir),
            "auto_push": state.config.settings.auto_push,
            "push_interval": state.config.settings.push_interval,
            "last_push_at": state.last_push_at,
            "skipped_frames": state.skipped_frames,
            "paused_panels": state.paused_snapshot(),
            "external_watch": state.external_watch_state(),
            "offline": state.offline_status(),
        }

    @app.post("/api/system/sensors/install")
    def install_sensor_helper() -> dict[str, object]:
        """Ask Windows (with a normal UAC prompt) to install the CPU sensor helper."""
        if sys.platform != "win32":
            raise HTTPException(status_code=400, detail="CPU temperature sensors are Windows-only.")
        if not SENSOR_SETUP_SCRIPT.exists():
            raise HTTPException(
                status_code=404,
                detail="The sensor helper is not available in this build — see README → Metrics.",
            )
        command = (
            "Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList "
            f"'-NoProfile','-ExecutionPolicy','Bypass','-File','{SENSOR_SETUP_SCRIPT}'"
        )
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {"started": True}

    @app.post("/api/system/autostart")
    def set_autostart_state(body: AutostartRequest) -> dict[str, object]:
        return {
            "autostart": _apply_autostart(state, body.enabled),
            "supported": autostart_supported(),
        }

    @app.post("/api/system/offline")
    def set_offline(body: OfflineRequest) -> dict[str, object]:
        """Blank the Gate (or bring it back) without waiting for a shutdown.

        The Windows session hook uses the same state, so this endpoint is also
        how the feature can be exercised and checked on a running app.
        """
        shown = state.show_pc_offline("offline was requested") if body.active else False
        if not body.active:
            state.resume_metrics()
        return {"shown": shown, "offline": state.offline_status()}

    # -- updates -------------------------------------------------------
    def _latest_or_error(*, needs_installer: bool) -> UpdateInfo:
        """The latest release, or the HTTP answer that explains why not."""
        try:
            info = check_for_update()
        except UpdateError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if not info.available:
            raise HTTPException(status_code=409, detail="Gate Theme Studio is already up to date.")
        if needs_installer and not info.install_supported:
            raise HTTPException(
                status_code=409,
                detail="Updates are a Windows app; this copy is a source checkout.",
            )
        return info

    def _download_or_error(info: UpdateInfo, folder: Path) -> Path:
        try:
            return download_update(info, folder)
        except UpdateError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/update/check")
    def update_check() -> dict[str, object]:
        try:
            return check_for_update().as_dict()
        except UpdateError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get("/api/update/status")
    def update_status() -> dict[str, object]:
        """What the last update attempt did, and any exe it left behind."""
        log_path = update_log_path(store.data_dir)
        return {
            "log": read_update_log(store.data_dir),
            "log_path": str(log_path) if log_path else None,
            "pending": pending_download(store.data_dir, __version__),
            "smart_app_control": smart_app_control_state(),
            **install_state(store.data_dir),
        }

    @app.post("/api/update/download")
    def update_download() -> dict[str, object]:
        """Save the release exe somewhere the user can run it by hand.

        The in-app helper cannot always replace a running exe (a read-only
        file, a scanner holding it, a folder this account cannot write). This
        path always works: the file lands in Downloads and the editor says
        exactly where it is.
        """
        if not state.update_install_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="An update is already running.")
        try:
            info = _latest_or_error(needs_installer=True)
            folder = Path.home() / "Downloads"
            if not folder.is_dir():
                folder = store.data_dir / "updates"
            saved = _download_or_error(info, folder)
        finally:
            state.update_install_lock.release()
        return {
            "version": info.latest_version,
            "path": str(saved),
            "size": saved.stat().st_size,
        }

    @app.post("/api/update/install")
    def update_install() -> dict[str, object]:
        if not state.update_install_lock.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail="An update is already being installed. Gate Theme Studio is restarting.",
            )
        started = False
        try:
            info = _latest_or_error(needs_installer=True)
            if smart_app_control_state() == "on" and not info.sac_ready:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Windows Smart App Control is on and this update is not "
                        "a fully signed release, so it was not downloaded. Turn "
                        "Smart App Control off, or install a release signed by a "
                        "trusted publisher."
                    ),
                )
            new_exe = _download_or_error(info, store.data_dir / "updates")
            try:
                launch_updater(
                    new_exe,
                    data_dir=store.data_dir / "updates",
                    new_version=info.latest_version,
                    sac_ready=info.sac_ready,
                )
            except UpdateError as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc
            schedule_app_exit()
            started = True
            return {"started": True, "version": info.latest_version}
        finally:
            if not started:
                state.update_install_lock.release()

    # -- device --------------------------------------------------------
    @app.post("/api/device/probe")
    def probe(body: ProbeRequest) -> dict[str, object]:
        outcomes = probe_host(body.host.strip(), body.local_token)
        return {"outcomes": [outcome.as_dict() for outcome in outcomes]}

    @app.post("/api/device/discover")
    def discovery(body: dict | None = None) -> dict[str, object]:
        host = (body or {}).get("host") if isinstance(body, dict) else None
        token = (body or {}).get("local_token") if isinstance(body, dict) else None
        return discover(host=host, local_token=token)

    @app.post("/api/device/connect")
    def connect(body: ConnectRequest) -> dict[str, object]:
        host = body.host.strip()
        if body.protocol not in ("hw400", "hw402"):
            raise HTTPException(status_code=422, detail="protocol must be hw400 or hw402")
        transport = DeviceTransport(host, body.port, body.local_token, body.protocol)
        try:
            reply = transport.get_all_conf()
        except DeviceError as exc:
            state.last_error = exc.as_dict()
            return _error_response(exc)
        finally:
            transport.close()

        name = None
        for key in ("DeviceName", "ShortName", "Name"):
            if isinstance(reply.get(key), str):
                name = str(reply[key])
                break
        raw_id = reply.get("DeviceId") or reply.get("device_id")
        try:
            device_id = int(raw_id) if raw_id not in (None, "") else None
        except (TypeError, ValueError):
            device_id = None
        state.apply_config(
            state.config.model_copy(
                update={
                    "device": DeviceConfig(
                        host=host,
                        port=body.port,
                        protocol=body.protocol,  # type: ignore[arg-type]
                        local_token=body.local_token,
                        name=name,
                        device_id=device_id,
                    )
                }
            )
        )
        state.clear_pauses()
        state.external_status = {"ok": False, "last_checked": None, "message": None}
        state.save()
        state.last_error = None
        return {"device": state.device_summary(), "reply": reply}

    @app.delete("/api/device")
    def forget_device() -> dict[str, object]:
        state.apply_config(state.config.model_copy(update={"device": DeviceConfig()}))
        state.clear_pauses()
        state.external_status = {"ok": False, "last_checked": None, "message": None}
        state.save()
        return {"device": state.device_summary()}

    @app.post("/api/device/test-frame")
    def test_frame(body: TestFrameRequest) -> dict[str, object]:
        """M1 proof: one coloured, numbered tile on a chosen panel."""
        if not 0 <= body.panel <= 4:
            raise HTTPException(status_code=422, detail="panel must be 0..4")
        images = [render_test_panel(i) if i == body.panel else None for i in range(5)]
        state.resume_panels([body.panel])
        try:
            results = _push(state, [body.panel], images)
        except DeviceError as exc:
            state.last_error = exc.as_dict()
            return _error_response(exc)
        state.last_error = None
        return {"results": results}

    @app.post("/api/panels/{panel}/pause")
    def set_panel_pause(panel: int, body: PanelPauseRequest) -> dict[str, object]:
        """Signal from the editor or another local app to hand a screen over."""
        if not 0 <= panel <= 4:
            raise HTTPException(status_code=422, detail="panel must be 0..4")
        if body.paused:
            reason = body.reason or (
                "Another app changed this screen. Updates are paused so it is not overwritten."
                if body.source == "external"
                else "Updates for this screen are paused."
            )
            state.pause_panels([panel], source=body.source, reason=reason)
        else:
            state.resume_panels([panel])
        return {"paused_panels": state.paused_snapshot()}

    # -- theme ---------------------------------------------------------
    @app.get("/api/theme")
    def get_theme() -> dict[str, object]:
        return {"theme": state.config.theme.model_dump(mode="json")}

    @app.put("/api/theme")
    def put_theme(theme: Theme) -> dict[str, object]:
        state.config.theme = _theme_with_media(theme, store)
        state.save()
        return {"theme": state.config.theme.model_dump(mode="json")}

    @app.get("/api/presets")
    def presets() -> dict[str, object]:
        return {"presets": list_presets()}

    @app.post("/api/presets/{preset_id}/apply")
    def apply_preset(preset_id: str, body: ApplyPresetRequest | None = None) -> dict[str, object]:
        try:
            preset = load_preset(preset_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        if body is not None and body.panel is not None:
            if not 0 <= body.panel <= 4:
                raise HTTPException(status_code=422, detail="panel must be 0..4")
            panels = list(state.config.theme.panels)
            panels[body.panel] = preset.panels[body.panel]
            merged = state.config.theme.model_copy(
                update={"panels": panels, "id": uuid.uuid4().hex[:12]}
            )
            state.config.theme = _theme_with_media(merged, store)
        else:
            state.config.theme = _theme_with_media(preset, store)
        state.save()
        return {"theme": state.config.theme.model_dump(mode="json")}

    # -- saved library --------------------------------------------------
    @app.get("/api/library")
    def get_library() -> dict[str, object]:
        return state.library.list()

    @app.post("/api/library/themes")
    def save_library_theme(body: SaveThemeRequest) -> dict[str, object]:
        try:
            item = state.library.save_theme(body.name, state.config.theme)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"item": item, "library": state.library.list()}

    @app.post("/api/library/panels")
    def save_library_panel(body: SavePanelRequest) -> dict[str, object]:
        panel = state.config.theme.panels[body.panel]
        try:
            item = state.library.save_panel(body.name, panel)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"item": item, "library": state.library.list()}

    @app.get("/api/library/panels/{saved_id}/export")
    def export_saved_panel(saved_id: str) -> Response:
        try:
            saved = state.library.get_panel(saved_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="saved panel not found") from exc
        try:
            payload = build_panel_export(saved, store.media_dir)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        return Response(
            content=body,
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{export_filename(saved.name)}"'
            },
        )

    @app.post("/api/library/panels/import")
    async def import_saved_panel(file: UploadFile) -> dict[str, object]:
        data = await file.read(MAX_PANEL_FILE_BYTES + 1)
        if len(data) > MAX_PANEL_FILE_BYTES:
            raise HTTPException(status_code=413, detail="panel file must be 12 MB or smaller")
        try:
            imported = parse_panel_import(data, store)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        item = state.library.save_panel_unique(imported.name, imported.panel)
        return {"item": item, "library": state.library.list()}

    @app.post("/api/library/themes/{saved_id}/apply")
    def apply_saved_theme(saved_id: str) -> dict[str, object]:
        try:
            saved = state.library.get_theme(saved_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="saved theme not found") from exc
        theme = saved.theme.model_copy(deep=True)
        theme.id = uuid.uuid4().hex[:12]
        theme.name = saved.name
        state.config.theme = _theme_with_media(theme, store)
        state.save()
        return {"theme": state.config.theme.model_dump(mode="json")}

    @app.post("/api/library/panels/{saved_id}/apply")
    def apply_saved_panel(
        saved_id: str, body: ApplySavedPanelRequest
    ) -> dict[str, object]:
        try:
            saved = state.library.get_panel(saved_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="saved panel not found") from exc
        panels = list(state.config.theme.panels)
        panels[body.panel] = saved.panel.model_copy(deep=True)
        merged = state.config.theme.model_copy(
            update={"panels": panels, "id": uuid.uuid4().hex[:12]}
        )
        state.config.theme = _theme_with_media(merged, store)
        state.save()
        return {"theme": state.config.theme.model_dump(mode="json")}

    # -- media ---------------------------------------------------------
    @app.post("/api/media")
    async def upload_media(file: UploadFile) -> dict[str, object]:
        data = await file.read()
        if len(data) > 8 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="image must be 8 MB or smaller")
        try:
            name = store.save_media(file.filename or "upload.png", data)
        except ValueError as exc:
            raise HTTPException(status_code=415, detail=str(exc)) from exc
        return {"name": name, "url": f"/media/{name}"}

    @app.get("/media/{name}")
    def media(name: str) -> FileResponse:
        path = store.media_path(name)
        if not path.exists():
            raise HTTPException(status_code=404, detail="not found")
        native_panel = _native_gif_panel(path.name)
        if native_panel is not None:
            state.native_fetches += 1
            fetch = {"name": path.name, "panel": native_panel, "at": time.time()}
            state.native_last_fetch = fetch
            state.native_last_fetch_by_panel[native_panel] = fetch
            state.native_post_install_fetches[native_panel] = (
                state.native_post_install_fetches.get(native_panel, 0) + 1
            )
            log.info("native background fetched: %s", path.name)
        return FileResponse(path)

    # -- sensors / push ------------------------------------------------
    @app.get("/api/sensors")
    def sensors() -> dict[str, object]:
        return {
            "values": state.collector.snapshot(),
            "history": state.collector.history(),
            "hardware": state.collector.hardware(),
        }

    @app.post("/api/send")
    def send(body: SendRequest | None = None) -> dict[str, object]:
        if body is not None and body.theme is not None:
            # The UI sends the live draft with Apply; this avoids racing its
            # debounced PUT /api/theme with the frame upload.
            state.config.theme = _theme_with_media(body.theme, store)
            state.save()
        requested = body.panels if body else None
        if requested is not None:
            if any(not 0 <= panel <= 4 for panel in requested):
                raise HTTPException(status_code=422, detail="panels must be 0..4")
            panels = requested
            skipped: list[int] = []
        else:
            panels = _edited_panels(state.config.theme)
            targets = set(panels)
            skipped = [index for index in range(5) if index not in targets]

        # Send all is a no-op when every panel is still empty. It must not
        # blank screens that the user has not designed yet.
        if not panels:
            return {"results": [], "skipped": skipped}

        _apply_draft(state, panels)
        # An explicit Apply or Send all is the user taking the screens back,
        # including from an offline "--" left by a cancelled shutdown.
        state.resume_metrics()
        state.resume_panels(panels)
        # An explicit Apply owns these screens even if the external watcher has
        # not seen the Divoom app replace them yet.  Re-clear their old text
        # overlays before the first frame or item list, or a surviving list can
        # keep the panel off our picture.
        for index in panels:
            state.reset_smooth_panel(index)
        if _smooth_active(state):
            with state.frame_lock:
                updated = _update_smooth(state, panels)
            if updated:
                return {"results": state.last_replies, "skipped": skipped}
            if state.last_error is not None:
                return JSONResponse(
                    status_code=502,
                    content={"error": state.last_error},
                )
        native_panels = _active_native_panels(state, state.applied_theme, panels)
        if (
            state.config.settings.native_stats
            and state.config.settings.allow_lan
            and native_panels
        ):
            if _setup_native(state, state.applied_theme, panels):
                if state.last_error is not None:
                    return JSONResponse(
                        status_code=502,
                        content={"error": state.last_error},
                    )
                native_replies = list(state.last_replies)
                # Static-only panels in the same Apply still need one image
                # push; they have no native items and would otherwise never
                # reach the Gate.
                native_set = set(native_panels)
                remaining = [panel for panel in panels if panel not in native_set]
                if remaining:
                    images = _render_theme(state, state.applied_theme)
                    try:
                        raster_replies = _push(state, remaining, images)
                    except DeviceError as exc:
                        state.last_error = exc.as_dict()
                        return _error_response(exc)
                    state.last_replies = [*native_replies, *raster_replies]
                preparing = bool(state.native_pending & set(native_panels))
                stale = bool(state.native_stale & set(native_panels))
                return {
                    "results": state.last_replies,
                    "skipped": skipped,
                    "native": True,
                    **({"preparing": True} if preparing else {}),
                    **({"stale": True} if stale else {}),
                }
            if state.last_error is not None:
                return JSONResponse(
                    status_code=502,
                    content={"error": state.last_error},
                )
            # Native mode owns these screens even while an animated plate is
            # waiting for its first few history samples.  Falling through to a
            # JPEG upload would be the Loading path this build removes; the
            # push loop installs the plate as soon as history is available.
            return {
                "results": [],
                "skipped": skipped,
                "native": True,
                "preparing": True,
            }
        images = _render_theme(state, state.applied_theme)
        try:
            results = _push(state, panels, images)
        except DeviceError as exc:
            state.last_error = exc.as_dict()
            return _error_response(exc)
        state.last_error = None
        return {"results": results, "skipped": skipped}

    @app.get("/api/diagnostics")
    def diagnostics() -> dict[str, object]:
        return {
            "device": state.device_summary(),
            "last_replies": state.last_replies,
            "last_error": state.last_error,
            "smooth": {
                "frames": state.smooth_frames,
                "panels": sorted(state.smooth_hashes),
                "cadence": smooth_interval(state.config.settings.artwork_refresh),
            },
            "native": {
                "fetches": state.native_fetches,
                "marks": _live_marks_active(state),
                "recoveries": state.native_recoveries,
                "pending": sorted(state.native_pending),
                "stale": sorted(state.native_stale),
                "last_fetch": state.native_last_fetch,
                "awaiting_fetch": sorted(
                    index
                    for index, layout in state.native_layouts.items()
                    if (
                        state.native_last_fetch_by_panel.get(index) or {}
                    ).get("name")
                    != layout.background_name
                ),
                "layouts": [
                    {
                        "panel": index,
                        "background": layout.background_name,
                        "fetched_at": (
                            state.native_last_fetch_by_panel.get(index) or {}
                        ).get("at"),
                    }
                    for index, layout in state.native_layouts.items()
                ],
            },
            "sensors": state.collector.snapshot(),
            "data_dir": str(store.data_dir),
            "auto_push": state.config.settings.auto_push,
            "last_push_at": state.last_push_at,
            "skipped_frames": state.skipped_frames,
            "pic_id": state.ids.current,
            "frames_since_reset": state.frames_since_reset,
            "pic_reset_every": PIC_RESET_EVERY,
            "paused_panels": state.paused_snapshot(),
            "external_watch": state.external_watch_state(),
            "watch_thread_alive": bool(
                state._watch_thread and state._watch_thread.is_alive()
            ),
            "watch_restarts": state._watch_restarts,
            "watch_ready": state._watch_ready.is_set(),
            "hardware": state.collector.hardware(),
            "temperature_unit": state.config.settings.temperature_unit,
            "offline": state.offline_status(),
        }

    # -- live preview --------------------------------------------------
    @app.websocket("/ws")
    async def preview(websocket: WebSocket) -> None:
        if websocket.query_params.get("token") != store.token():
            await websocket.close(code=4401)
            return
        await websocket.accept()
        draft: dict[str, Theme] = {}

        async def read_theme() -> None:
            try:
                while True:
                    message = await websocket.receive_json()
                    if isinstance(message, dict) and message.get("type") == "theme":
                        with contextlib.suppress(Exception):
                            draft["theme"] = Theme.model_validate(message.get("theme"))
            except (WebSocketDisconnect, RuntimeError):
                return

        reader = asyncio.create_task(read_theme())
        try:
            while True:
                theme = draft.get("theme") or state.config.theme
                values = state.collector.snapshot()
                images = _render_theme(state, theme)
                await websocket.send_json(
                    {
                        "type": "tick",
                        "sensors": values,
                        "panels": [
                            {"index": index, "png": base64.b64encode(encode_png(image)).decode()}
                            for index, image in enumerate(images)
                        ],
                        "device": state.device_summary(),
                        "paused": state.paused_snapshot(),
                        "external": state.external_watch_state(),
                    }
                )
                await asyncio.sleep(state.config.settings.refresh_interval)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader

    # -- static UI -----------------------------------------------------
    if static_root.exists():
        app.mount("/", StaticFiles(directory=static_root, html=True), name="ui")
    else:

        @app.get("/")
        def missing_ui() -> HTMLResponse:
            return HTMLResponse(
                "<h1>Gate Theme Studio agent is running</h1>"
                "<p>The editor bundle is not built yet. Run <code>npm install &amp;&amp; npm run build</code> "
                "in <code>ui/</code>, then reload.</p>",
                status_code=200,
            )

    return app


def app_factory() -> FastAPI:  # pragma: no cover - uvicorn entrypoint helper
    return create_app()
