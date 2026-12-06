"""Check GitHub Releases and install the portable Windows build in place."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from . import __version__

GITHUB_REPO = "khanghbduong02/Divoom-PC"
LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
APP_ASSET_NAME = "GateThemeStudio.exe"
CHECKSUM_ASSET_NAME = "GateThemeStudio.exe.sha256"
#: Written by the signed build after every bundled native image was verified.
#: Under Smart App Control the updater only accepts a release that has it.
SAC_READY_ASSET_NAME = "sac-ready.json"
UPDATE_LOG_NAME = "apply-update.log"
UPDATE_SCRIPT_NAME = "apply-update.ps1"
INSTALL_PENDING_NAME = "install-pending.json"
USER_AGENT = "GateThemeStudio-updater"
REQUEST_TIMEOUT = 12.0
DOWNLOAD_TIMEOUT = 180.0
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
#: How long a just-started copy must stay alive before an update counts as
#: successful. Smart App Control blocks a module before the app can run, so an
#: immediate exit is the signal to restore the previous version.
STARTUP_GRACE_SECONDS = 6.0


class UpdateError(RuntimeError):
    """An update cannot be checked, downloaded or started."""


@dataclass(frozen=True)
class UpdateInfo:
    current_version: str
    latest_version: str | None
    available: bool
    can_install: bool
    install_supported: bool
    download_url: str | None
    checksum_url: str | None
    checksum: str | None
    download_size: int | None
    notes: str | None
    tag: str | None
    sac_ready: bool = False
    #: The release marker payload, kept in memory so a download can write the
    #: same attestation beside the fallback exe. It is not sent to the editor.
    sac_ready_marker: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "current_version": self.current_version,
            "latest_version": self.latest_version,
            "available": self.available,
            "can_install": self.can_install,
            "install_supported": self.install_supported,
            "download_size": self.download_size,
            "notes": self.notes,
            "tag": self.tag,
            "sac_ready": self.sac_ready,
        }


def install_supported() -> bool:
    """The portable exe can replace itself; a source checkout cannot."""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


_SAC_STATES = {0: "off", 1: "on", 2: "evaluation"}


def _sac_state_name(value: object) -> str:
    """Map the Smart App Control registry value to a readable state."""
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "unknown"
    return _SAC_STATES.get(number, "unknown")


def smart_app_control_state() -> str:
    """Windows 11 Smart App Control: off, on, evaluation, unknown or unavailable.

    In enforcement (``on``) Windows blocks apps it cannot identify and that are
    not signed by a CA-trusted publisher. That is what stops a downloaded,
    unsigned build from starting even though the copy already on the PC runs.
    """
    if sys.platform != "win32":
        return "unavailable"
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\CI\Policy",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "VerifiedAndReputablePolicyState")
    except (OSError, ImportError, TypeError, ValueError):
        return "unknown"
    return _sac_state_name(value)


def update_log_path(app_data_dir: Path | None) -> Path | None:
    """Where the update helper writes what it did last time."""
    if app_data_dir is None:
        return None
    return Path(app_data_dir) / "updates" / UPDATE_LOG_NAME


def read_update_log(app_data_dir: Path | None, limit: int = 25) -> list[str]:
    """The helper's last lines, so a failed update can explain itself."""
    path = update_log_path(app_data_dir)
    if path is None:
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    cleaned = [line.strip() for line in lines if line.strip()]
    return cleaned[-max(1, limit) :]


_PENDING_NAME = re.compile(r"^GateThemeStudio-(?P<version>\d[0-9A-Za-z._-]*)\.exe$")


def running_from_update_folder(app_data_dir: Path | None) -> bool:
    """Whether this copy is the downloaded fallback, not the installed app."""
    if app_data_dir is None or not getattr(sys, "frozen", False):
        return False
    try:
        exe_dir = Path(sys.executable).resolve().parent
        updates = (Path(app_data_dir) / "updates").resolve()
    except OSError:
        return False
    return exe_dir == updates


def pending_install(app_data_dir: Path | None) -> dict[str, object] | None:
    """Whether the installed exe still needs replacing by hand.

    The helper and the recovery step write this after a failed copy so the
    editor can say it is running the downloaded copy while the installed file
    is still old, instead of looking like a normal session.
    """
    if app_data_dir is None:
        return None
    marker = Path(app_data_dir) / "updates" / INSTALL_PENDING_NAME
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("target"):
        return None
    return {
        "version": str(data.get("version") or ""),
        "target": str(data["target"]),
        "source": str(data.get("source") or ""),
    }


def _write_install_pending(marker: Path, target: Path) -> None:
    try:
        marker.write_text(
            json.dumps(
                {
                    "version": __version__,
                    "target": str(target),
                    # The exe that actually has the new build, so the editor can
                    # say exactly which file to copy where.
                    "source": str(Path(sys.executable).resolve()),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass


def install_state(app_data_dir: Path | None) -> dict[str, object]:
    """The installed-copy state the editor shows, and its cleanup.

    A marker only means something while this session is the fallback copy. Once
    the app runs from its real install path again (the user replaced the file),
    the marker is stale and would otherwise warn forever.
    """
    running = running_from_update_folder(app_data_dir)
    pending = pending_install(app_data_dir) if running else None
    if not running and app_data_dir is not None:
        try:
            (Path(app_data_dir) / "updates" / INSTALL_PENDING_NAME).unlink(missing_ok=True)
        except OSError:
            pass
    return {"install_pending": pending, "running_from_updates": running}


def pending_download(app_data_dir: Path | None, current_version: str) -> dict[str, object] | None:
    """A newer exe that was downloaded but never installed.

    The helper leaves the downloaded file behind when it cannot replace the
    installed exe. Reporting it turns "the update did nothing" into something
    the editor can show (and the next launch can retry).
    """
    if app_data_dir is None:
        return None
    folder = Path(app_data_dir) / "updates"
    try:
        entries = list(folder.iterdir())
    except OSError:
        return None
    newest: dict[str, object] | None = None
    for entry in entries:
        match = _PENDING_NAME.match(entry.name)
        if not match or not entry.is_file():
            continue
        version = match.group("version")
        if not is_newer(version, current_version):
            continue
        try:
            size = entry.stat().st_size
        except OSError:
            # The helper may clean the folder while this runs.
            continue
        if newest is None or is_newer(version, str(newest["version"])):
            newest = {"version": version, "path": str(entry), "size": size}
    return newest


def _version_parts(value: str) -> tuple[int, ...]:
    cleaned = str(value).strip().lstrip("vV").split("-", 1)[0].split("+", 1)[0]
    return tuple(int(part) for part in re.findall(r"\d+", cleaned))


def is_newer(candidate: str, current: str) -> bool:
    """Compare dotted numeric versions without requiring packaging."""
    left = _version_parts(candidate)
    right = _version_parts(current)
    if not left or not right:
        return False
    width = max(len(left), len(right))
    return left + (0,) * (width - len(left)) > right + (0,) * (width - len(right))


def _asset_by_name(assets: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    return next((asset for asset in assets if asset.get("name") == name), None)


def _sha256_from_digest(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"sha256:([0-9a-fA-F]{64})", value.strip())
    return match.group(1).lower() if match else None


def _sha256_from_checksum(text: str) -> str | None:
    match = re.search(r"\b([0-9a-fA-F]{64})\b", text)
    return match.group(1).lower() if match else None


def _request(client: httpx.Client | None, method: str, url: str, **kwargs: Any) -> httpx.Response:
    request_client = client or httpx
    headers = {"User-Agent": USER_AGENT}
    headers.update(kwargs.pop("headers", {}) or {})
    try:
        response = request_client.request(method, url, headers=headers, **kwargs)
    except httpx.HTTPError as exc:
        raise UpdateError("Could not reach GitHub to check for updates.") from exc
    return response


def check_for_update(
    current_version: str | None = None,
    client: httpx.Client | None = None,
) -> UpdateInfo:
    """Return the latest release details, without downloading anything."""
    current = current_version or __version__
    supported = install_supported()
    response = _request(
        client,
        "GET",
        LATEST_RELEASE_API,
        headers={"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT},
        timeout=REQUEST_TIMEOUT,
        follow_redirects=True,
    )
    if response.status_code == 404:
        raise UpdateError("No published Gate Theme Studio release was found.")
    if response.status_code != 200:
        raise UpdateError(f"GitHub returned HTTP {response.status_code} while checking for updates.")
    try:
        release = response.json()
    except ValueError as exc:
        raise UpdateError("GitHub returned an invalid release response.") from exc
    if not isinstance(release, dict):
        raise UpdateError("GitHub returned an invalid release response.")

    tag = str(release.get("tag_name") or "").strip()
    latest = tag.lstrip("vV") if tag else ""
    if not latest:
        raise UpdateError("The latest release has no version tag.")
    assets = release.get("assets") or []
    if not isinstance(assets, list):
        assets = []
    app_asset = _asset_by_name(assets, APP_ASSET_NAME)
    if not app_asset or not app_asset.get("browser_download_url"):
        raise UpdateError("The latest release has no GateThemeStudio.exe download.")
    checksum_asset = _asset_by_name(assets, CHECKSUM_ASSET_NAME)
    size_value = app_asset.get("size")
    try:
        size = int(size_value) if size_value is not None else None
    except (TypeError, ValueError):
        size = None
    notes = release.get("body")
    if notes is not None:
        notes = str(notes).strip()[:4000] or None
    app_sha = _sha256_from_digest(app_asset.get("digest"))
    resolved_checksum = app_sha

    # The marker is a release-level statement that every native module inside
    # the one-file exe was signed. The app cannot inspect those modules without
    # extracting them first, so a signed outer exe alone is not enough under
    # Smart App Control. A missing or unreadable marker only makes the update
    # unavailable on SAC machines; it never breaks checking for updates.
    sac_ready = False
    sac_ready_marker: dict[str, Any] | None = None
    sac_asset = _asset_by_name(assets, SAC_READY_ASSET_NAME)
    if sac_asset and sac_asset.get("browser_download_url"):
        try:
            marker_response = _request(
                client,
                "GET",
                str(sac_asset["browser_download_url"]),
                timeout=REQUEST_TIMEOUT,
                follow_redirects=True,
            )
            if marker_response.status_code == 200:
                marker = marker_response.json()
                if isinstance(marker, dict) and marker.get("fully_signed") is True:
                    marker_sha = str(marker.get("sha256") or "").lower()
                    marker_version = str(marker.get("version") or "")
                    native_files = marker.get("native_files")
                    if (
                        re.fullmatch(r"[0-9a-f]{64}", marker_sha)
                        and marker_version == latest
                        and type(native_files) is int
                        and native_files > 0
                    ):
                        # Bind the marker to the release bytes. GitHub normally
                        # exposes the upload digest; when it does not, read the
                        # published checksum so a marker for another file cannot
                        # authorize this download under Smart App Control.
                        bound_sha = app_sha
                        if (
                            not bound_sha
                            and checksum_asset
                            and checksum_asset.get("browser_download_url")
                        ):
                            checksum_response = _request(
                                client,
                                "GET",
                                str(checksum_asset["browser_download_url"]),
                                timeout=REQUEST_TIMEOUT,
                                follow_redirects=True,
                            )
                            if checksum_response.status_code == 200:
                                bound_sha = _sha256_from_checksum(checksum_response.text)
                        if bound_sha and marker_sha == bound_sha:
                            sac_ready = True
                            sac_ready_marker = marker
                            resolved_checksum = bound_sha
        except (UpdateError, TypeError, ValueError):
            sac_ready = False
            sac_ready_marker = None

    # Do not offer an install that the guard will refuse after the download.
    # The editor disables the button from this value; the API checks again.
    can_install = supported and not (
        smart_app_control_state() == "on" and not sac_ready
    )

    return UpdateInfo(
        current_version=current,
        latest_version=latest,
        available=is_newer(latest, current),
        can_install=can_install,
        install_supported=supported,
        download_url=str(app_asset["browser_download_url"]),
        checksum_url=(
            str(checksum_asset["browser_download_url"])
            if checksum_asset and checksum_asset.get("browser_download_url")
            else None
        ),
        checksum=resolved_checksum,
        download_size=size,
        notes=notes,
        tag=tag,
        sac_ready=sac_ready,
        sac_ready_marker=sac_ready_marker,
    )


def _download_checksum(info: UpdateInfo, client: httpx.Client | None) -> str:
    if info.checksum:
        return info.checksum
    if not info.checksum_url:
        raise UpdateError("The latest release has no SHA-256 checksum to verify the download.")
    response = _request(
        client,
        "GET",
        info.checksum_url,
        timeout=REQUEST_TIMEOUT,
        follow_redirects=True,
    )
    if response.status_code != 200:
        raise UpdateError("Could not download the update checksum.")
    checksum = _sha256_from_checksum(response.text)
    if not checksum:
        raise UpdateError("The update checksum file is invalid.")
    return checksum


def download_update(
    info: UpdateInfo,
    target_dir: Path,
    client: httpx.Client | None = None,
) -> Path:
    """Download and verify the release executable, returning its local path."""
    if not info.download_url:
        raise UpdateError("The latest release has no downloadable app.")
    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    version = re.sub(r"[^A-Za-z0-9._-]+", "-", info.latest_version or "latest").strip(".-") or "latest"
    target = target_dir / f"GateThemeStudio-{version}.exe"
    partial = target.with_suffix(".exe.download")
    if partial.exists():
        partial.unlink()

    expected = _download_checksum(info, client)
    hasher = hashlib.sha256()
    total = 0
    request_client = client or httpx
    try:
        with request_client.stream(
            "GET",
            info.download_url,
            headers={"User-Agent": USER_AGENT},
            timeout=DOWNLOAD_TIMEOUT,
            follow_redirects=True,
        ) as response:
            if response.status_code != 200:
                raise UpdateError(f"GitHub returned HTTP {response.status_code} for the update.")
            with partial.open("wb") as handle:
                for chunk in response.iter_bytes(1024 * 1024):
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise UpdateError("The update file is unexpectedly large.")
                    handle.write(chunk)
                    hasher.update(chunk)
    except httpx.HTTPError as exc:
        partial.unlink(missing_ok=True)
        raise UpdateError("The update download was interrupted.") from exc
    except Exception:
        partial.unlink(missing_ok=True)
        raise

    if hasher.hexdigest().lower() != expected.lower():
        partial.unlink(missing_ok=True)
        raise UpdateError("The downloaded update did not match its SHA-256 checksum.")
    if info.download_size is not None and total != info.download_size:
        partial.unlink(missing_ok=True)
        raise UpdateError("The downloaded update was incomplete.")

    try:
        os.replace(partial, target)
    except OSError as exc:
        partial.unlink(missing_ok=True)
        raise UpdateError("Could not save the downloaded update.") from exc

    # Keep the release's signed-build attestation beside this download. If the
    # helper cannot replace the installed exe, this copy runs as the fallback;
    # recovery must be able to prove it is the same fully signed file before it
    # copies it over the install under Smart App Control.
    sidecar = target.with_name(target.name + ".sac-ready.json")
    sidecar.unlink(missing_ok=True)
    marker = info.sac_ready_marker
    if info.sac_ready and isinstance(marker, dict):
        marker_sha = str(marker.get("sha256") or "").lower()
        if marker_sha == hasher.hexdigest().lower():
            try:
                sidecar.write_text(json.dumps(marker, indent=2), encoding="utf-8")
            except OSError:
                pass
    return target


def _ps_quote(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def signature_status(path: Path) -> str:
    """Authenticode status of a file (``Valid``, ``NotSigned``, …).

    Smart App Control only falls back to a signature when it has no reputation
    for a file, so an unsigned update is the case that must not be installed.
    PowerShell is already a dependency of the update helper; reading the status
    costs one short-lived process on an install, not on every status poll.
    """
    if sys.platform != "win32":
        return "unknown"
    command = (
        f"(Get-AuthenticodeSignature -LiteralPath {_ps_quote(str(path))}).Status"
    )
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                command,
            ],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if result.returncode != 0:
        return "unknown"
    status = (result.stdout or "").strip()
    return status or "unknown"


_RESTART_LINE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T[0-9:.]+(?:[+-]\d{2}:\d{2}|Z))\s+new process started\s*$"
)


def restarted_by_updater(data_dir: Path | None, window: float = 180.0) -> bool:
    """Whether this process was just started by an older update helper.

    Builds before 0.2.15 relaunch the new exe with their own arguments, so a
    ``--silent`` install comes back invisible. Their helper still logs ``new
    process started`` immediately before the launch, so a fresh entry in the
    shared log identifies this process as that restart and lets it reopen the
    editor even though it never received ``--restarted``.
    """
    if data_dir is None:
        return False
    log = Path(data_dir) / "updates" / "apply-update.log"
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    for line in reversed(lines[-20:]):
        match = _RESTART_LINE.match(line.strip())
        if not match:
            continue
        try:
            stamp = datetime.fromisoformat(match.group(1))
        except ValueError:
            return False
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - stamp.astimezone(timezone.utc)).total_seconds()
        # A little negative slack covers clock rounding between the helper and
        # this process; an old helper run must not open a window at next login.
        return -30.0 <= age <= window
    return False


def _restart_args() -> list[str]:
    """Arguments for the copy the updater starts.

    ``--restarted`` makes the new process reopen the editor even when the app
    was started at login with ``--silent``. Without it an update restarts into
    an invisible background process, which looks exactly like a crash.
    """
    args = [str(value) for value in sys.argv[1:] if value != "--restarted"]
    args.append("--restarted")
    return args


_TARGET_LINE = re.compile(r"^\$target\s*=\s*'((?:[^']|'')*)'\s*$", re.MULTILINE)
_VERSION_LINE = re.compile(r"^\$version\s*=\s*'((?:[^']|'')*)'\s*$", re.MULTILINE)


def _target_from_update_script(script: Path) -> Path | None:
    """Read the install path an interrupted update helper was about to use."""
    try:
        text = script.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    match = _TARGET_LINE.search(text)
    if not match:
        return None
    value = match.group(1).replace("''", "'").strip()
    return Path(value) if value else None


def _version_from_update_script(script: Path) -> str | None:
    """Read the version a kept-behind helper script was installing."""
    try:
        text = script.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    match = _VERSION_LINE.search(text)
    if not match:
        return None
    value = match.group(1).replace("''", "'").strip()
    return value or None


def _clean_pyinstaller_environment() -> dict[str, str]:
    """Do not let a restarted PyInstaller app inherit the old temp folder.

    A one-file app starts its child with ``_PYI_APPLICATION_HOME_DIR`` set. If
    the app starts another copy without clearing that variable, the new copy
    reuses the old ``_MEI`` directory after it has been deleted and fails to
    load ``python313.dll`` before any Python code runs.
    """
    env = os.environ.copy()
    for name in (
        "_PYI_APPLICATION_HOME_DIR",
        "_PYI_ARCHIVE_FILE",
        "_PYI_PARENT_PROCESS_LEVEL",
        "_MEIPASS2",
        "_MEIPASS",
    ):
        env.pop(name, None)
    return env


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fallback_sac_ready(exe: Path) -> bool:
    """Whether a fallback exe carries the same attestation as its download.

    The release marker is written beside the downloaded file by
    ``download_update``. Recovery only trusts it when it names this exact exe
    (version and SHA-256) and says every bundled native module was signed.
    Without that sidecar, Smart App Control recovery keeps the running copy.
    """
    marker = exe.with_name(exe.name + ".sac-ready.json")
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("fully_signed") is not True:
        return False
    if str(data.get("version") or "") != __version__:
        return False
    expected = str(data.get("sha256") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        return False
    try:
        return _sha256_file(exe).lower() == expected
    except OSError:
        return False


def recover_from_failed_update() -> bool:
    """Finish an update that the old helper left sitting in the updates folder.

    A copy of the new exe can be launched directly from
    ``%APPDATA%\\GateThemeStudio\\updates`` after an interrupted update. If the
    previous helper left ``apply-update.ps1`` behind, use its target path to put
    this newer exe back in the installed location and start that copy.
    """
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return False
    here = Path(sys.executable).resolve()
    updates_dir = here.parent
    script = updates_dir / UPDATE_SCRIPT_NAME
    marker = updates_dir / INSTALL_PENDING_NAME
    target = _target_from_update_script(script)
    if target is None:
        return False
    # The script is only kept after a failed replacement, and it names the
    # version it was installing. An older script must never copy itself over
    # an install that has since moved on.
    script_version = _version_from_update_script(script)
    if script_version is not None and script_version != __version__:
        return False
    target = target.resolve()
    if target == here or not target.is_file():
        return False
    try:
        # A newer exe was installed after this download (a manual upgrade);
        # never put this older copy back over it.
        if target.stat().st_mtime > here.stat().st_mtime:
            script.unlink(missing_ok=True)
            marker.unlink(missing_ok=True)
            here.with_name(here.name + ".sac-ready.json").unlink(missing_ok=True)
            return False
        # A read-only copy (common after unzipping or a backup tool) is the
        # usual reason the helper could not replace it in the first place.
        target.chmod(target.stat().st_mode | stat.S_IWRITE)
    except OSError:
        _write_install_pending(marker, target)
        return False
    # Check SAC only after the downgrade guard: with a newer install there is
    # nothing to recover, and a marker would tell the user to copy this older
    # fallback over it. Under SAC the fallback must carry the marker written
    # beside the download and still match this exact file; an outer signature
    # alone does not prove the bundled native modules are signed. Do not hash a
    # large fallback when SAC is off.
    sac_ready = smart_app_control_state() == "on" and _fallback_sac_ready(here)
    if _sac_blocks_update(here, sac_ready=sac_ready):
        _write_install_pending(marker, target)
        return False
    # Keep the installed file so an early exit can put it back. Without this,
    # the marker would tell the user to copy the same blocked build over
    # itself while autostart still pointed at it.
    backup = target.with_name(target.name + ".old")
    try:
        backup.unlink(missing_ok=True)
        shutil.copy2(target, backup)
    except OSError:
        _write_install_pending(marker, target)
        return False
    try:
        shutil.copy2(here, target)
    except OSError:
        try:
            shutil.copy2(backup, target)
        except OSError:
            pass
        _write_install_pending(marker, target)
        return False
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        process = subprocess.Popen(
            [str(target)],
            cwd=str(target.parent),
            env=_clean_pyinstaller_environment(),
            creationflags=flags,
            close_fds=True,
        )
    except OSError:
        return False
    # A signed outer exe can still load an unsigned bundled module that SAC
    # refuses. Leave this copy running and the script in place unless the new
    # process survives its first seconds.
    time.sleep(STARTUP_GRACE_SECONDS)
    if process.poll() is not None:
        # The copied build died (SAC blocking a module is the usual reason).
        # Put the installed file back so autostart and shortcuts still point at
        # a working version, then keep this fallback session running. Do not
        # write the "old file could not be replaced" marker: the target was
        # replaced and is now restored, so that banner would be false.
        restored = True
        try:
            shutil.copy2(backup, target)
        except OSError:
            # Keep the script for a later retry if the restore failed.
            restored = False
        else:
            for leftover in (
                backup,
                script,
                marker,
                here.with_name(here.name + ".sac-ready.json"),
            ):
                try:
                    leftover.unlink(missing_ok=True)
                except OSError:
                    pass
        try:
            with (updates_dir / UPDATE_LOG_NAME).open("a", encoding="utf-8") as log:
                state = "restored the previous version" if restored else "could not restore"
                log.write(
                    f"{time.strftime('%Y-%m-%dT%H:%M:%S')} recovery: new process "
                    f"exited; {state}\n"
                )
        except OSError:
            pass
        return False
    # The copy worked and the new process is alive, so the kept-behind helper
    # has nothing left to do; it must not re-copy this exe over a later upgrade.
    backup.unlink(missing_ok=True)
    here.with_name(here.name + ".sac-ready.json").unlink(missing_ok=True)
    for leftover in (script, marker):
        try:
            leftover.unlink(missing_ok=True)
        except OSError:
            pass
    try:
        with (updates_dir / UPDATE_LOG_NAME).open("a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} recovery: installed to {target}\n")
    except OSError:
        pass
    return True


def _sac_blocks_update(new_exe: Path, sac_ready: bool = False) -> bool:
    """Whether Smart App Control would stop this update after the restart.

    A blocked launch happens after the helper has replaced the installed exe,
    so the app would disappear rather than come back as the old version. Stop
    before that point. The outer exe must be validly signed, and the release
    must carry the marker the signed build writes after it verified every
    bundled native module. Any other status is treated as unsigned: an
    unreadable signature is not something Windows will vouch for either.
    """
    if smart_app_control_state() != "on":
        return False
    if not sac_ready:
        return True
    return signature_status(new_exe) != "Valid"


def launch_updater(
    new_exe: Path,
    *,
    current_exe: Path | None = None,
    restart_args: list[str] | None = None,
    data_dir: Path | None = None,
    new_version: str | None = None,
    sac_ready: bool = False,
) -> Path:
    """Start a detached PowerShell helper that replaces the exe after exit."""
    if sys.platform != "win32":
        raise UpdateError("In-app updates are available in the Windows app only.")
    new_exe = Path(new_exe).resolve()
    target = Path(current_exe or sys.executable).resolve()
    if not new_exe.is_file():
        raise UpdateError("The downloaded update file is missing.")
    if not target.is_file():
        raise UpdateError("The running application path could not be found.")
    if _sac_blocks_update(new_exe, sac_ready=sac_ready):
        # Do not leave a refused download in the updates folder: the pending
        # banner would invite the user to run the build Windows just blocked.
        try:
            new_exe.unlink(missing_ok=True)
            new_exe.with_name(new_exe.name + ".sac-ready.json").unlink(missing_ok=True)
        except OSError:
            pass
        raise UpdateError(
            "Windows Smart App Control is on and this update could not be verified "
            "as signed by a trusted publisher, so Windows may block it after the "
            "restart. "
            "Turn Smart App Control off in Windows Security → App & browser control, "
            "or install a build that is fully signed by a trusted publisher."
        )

    script_dir = (Path(data_dir) if data_dir else new_exe.parent).resolve()
    script_dir.mkdir(parents=True, exist_ok=True)
    script = script_dir / "apply-update.ps1"
    # These must be absolute: the helper's working directory is script_dir,
    # so a relative marker would resolve to script_dir/updates/... and never
    # be seen by the app waiting in script_dir.
    log = (script_dir / "apply-update.log").resolve()
    ready = (script_dir / "apply-update.ready").resolve()
    ready.unlink(missing_ok=True)
    args = restart_args if restart_args is not None else _restart_args()
    arg_array = "@(" + ", ".join(_ps_quote(arg) for arg in args) + ")"
    script.write_text(
        "\n".join(
            [
                "$ErrorActionPreference = 'Stop'",
                f"$target = {_ps_quote(target)}",
                f"$new = {_ps_quote(new_exe)}",
                "$newMarker = $new + '.sac-ready.json'",
                f"$version = {_ps_quote(new_version or '')}",
                f"$backup = {_ps_quote(str(target) + '.old')}",
                f"$selfPid = {os.getpid()}",
                f"$restartArgs = {arg_array}",
                f"$log = {_ps_quote(log)}",
                f"$ready = {_ps_quote(ready)}",
                "function Write-UpdateLog([string]$message) {",
                "  try { Add-Content -LiteralPath $log -Value ((Get-Date -Format o) + ' ' + $message) -ErrorAction SilentlyContinue } catch {}",
                "}",
                "function Clear-PyInstallerEnvironment() {",
                "  foreach ($name in @('_PYI_APPLICATION_HOME_DIR','_PYI_ARCHIVE_FILE','_PYI_PARENT_PROCESS_LEVEL','_MEIPASS2','_MEIPASS')) {",
                "    Remove-Item -Path ('Env:' + $name) -ErrorAction SilentlyContinue",
                "  }",
                "}",
                "trap { Write-UpdateLog ('fatal: ' + $_); exit 1 }",
                "Write-UpdateLog ('helper started; target=' + $target + '; new=' + $new)",
                "try { Set-Content -LiteralPath $ready -Value 'ready' -Encoding ASCII -ErrorAction Stop } catch { Write-UpdateLog ('ready marker failed: ' + $_) }",
                "try { Wait-Process -Id $selfPid -Timeout 60 -ErrorAction SilentlyContinue } catch { Write-UpdateLog ('wait failed: ' + $_) }",
                "Write-UpdateLog 'application process exited'",
                "Start-Sleep -Milliseconds 600",
                "$replaced = $false",
                "for ($i = 0; $i -lt 60; $i++) {",
                "  try {",
                "    if (Test-Path -LiteralPath $backup) { Remove-Item -LiteralPath $backup -Force -ErrorAction Stop }",
                "    if (Test-Path -LiteralPath $target) {",
                "      try { (Get-Item -LiteralPath $target).IsReadOnly = $false } catch {}",
                "    }",
                "    Move-Item -LiteralPath $target -Destination $backup -Force -ErrorAction Stop",
                "    Copy-Item -LiteralPath $new -Destination $target -Force -ErrorAction Stop",
                "    $replaced = $true",
                "    Write-UpdateLog 'replacement complete'",
                "    break",
                "  } catch {",
                "    Write-UpdateLog ('replace attempt ' + ($i + 1) + ' failed: ' + $_)",
                "    if (-not (Test-Path -LiteralPath $target) -and (Test-Path -LiteralPath $backup)) {",
                "      try { Move-Item -LiteralPath $backup -Destination $target -Force -ErrorAction Stop } catch {}",
                "    }",
                "    Start-Sleep -Milliseconds 500",
                "  }",
                "}",
                "if ($replaced) {",
                "  try {",
                "    Clear-PyInstallerEnvironment",
                "    $startArgs = @{ FilePath = $target; WorkingDirectory = (Split-Path -Parent $target) }",
                "    if ($restartArgs.Count -gt 0) { $startArgs.ArgumentList = $restartArgs }",
                "    $process = Start-Process @startArgs -PassThru -ErrorAction Stop",
                f"    Start-Sleep -Seconds {STARTUP_GRACE_SECONDS:g}",
                "    if ($process.HasExited) {",
                "      Write-UpdateLog ('new process exited immediately with code ' + $process.ExitCode + '; restoring the previous version')",
                "      if (Test-Path -LiteralPath $backup) {",
                "        Remove-Item -LiteralPath $target -Force -ErrorAction SilentlyContinue",
                "        Move-Item -LiteralPath $backup -Destination $target -Force -ErrorAction Stop",
                "        Clear-PyInstallerEnvironment",
                "        $fallbackArgs = @{ FilePath = $target; WorkingDirectory = (Split-Path -Parent $target) }",
                "        if ($restartArgs.Count -gt 0) { $fallbackArgs.ArgumentList = $restartArgs }",
                "        Start-Process @fallbackArgs",
                "        Remove-Item -LiteralPath $new -Force -ErrorAction SilentlyContinue",
                "        Remove-Item -LiteralPath $newMarker -Force -ErrorAction SilentlyContinue",
                "        Write-UpdateLog 'previous version started again'",
                "      }",
                "    } else {",
                "      Write-UpdateLog 'new process started'",
                "      Remove-Item -LiteralPath $new -Force -ErrorAction SilentlyContinue",
                "      Remove-Item -LiteralPath $newMarker -Force -ErrorAction SilentlyContinue",
                "    }",
                "  } catch {",
                "    Write-UpdateLog ('could not start new process: ' + $_)",
                "    if (Test-Path -LiteralPath $backup) {",
                "      Remove-Item -LiteralPath $target -Force -ErrorAction SilentlyContinue",
                "      Move-Item -LiteralPath $backup -Destination $target -Force -ErrorAction SilentlyContinue",
                "      Clear-PyInstallerEnvironment",
                "      $fallbackArgs = @{ FilePath = $target; WorkingDirectory = (Split-Path -Parent $target) }",
                "      if ($restartArgs.Count -gt 0) { $fallbackArgs.ArgumentList = $restartArgs }",
                "      Start-Process @fallbackArgs",
                "      Remove-Item -LiteralPath $new -Force -ErrorAction SilentlyContinue",
                "      Remove-Item -LiteralPath $newMarker -Force -ErrorAction SilentlyContinue",
                "      Write-UpdateLog 'fallback process started'",
                "    }",
                "  }",
                "} else {",
                "  # The installed file could not be replaced (read-only, locked by a",
                "  # scanner, or a folder this user cannot write). Start the downloaded",
                "  # copy in place instead of silently coming back as the old version:",
                "  # it runs the new code, and its own recovery step retries the copy on",
                "  # every launch while this script is still here.",
                "  Write-UpdateLog 'replacement failed; trying the downloaded copy'",
                "  $startedNew = $false",
                "  if (Test-Path -LiteralPath $new) {",
                "    try {",
                "      Clear-PyInstallerEnvironment",
                "      $newArgs = @{ FilePath = $new; WorkingDirectory = (Split-Path -Parent $new) }",
                "      if ($restartArgs.Count -gt 0) { $newArgs.ArgumentList = $restartArgs }",
                "      Start-Process @newArgs -ErrorAction Stop",
                "      Write-UpdateLog 'new process started from the updates folder'",
                "      $startedNew = $true",
                "    } catch {",
                "      Write-UpdateLog ('could not start the downloaded copy: ' + $_)",
                "    }",
                "  }",
                "  if (-not $startedNew -and (Test-Path -LiteralPath $backup)) {",
                "    Write-UpdateLog 'starting the previous version'",
                "    Move-Item -LiteralPath $backup -Destination $target -Force -ErrorAction SilentlyContinue",
                "    Clear-PyInstallerEnvironment",
                "    $fallbackArgs = @{ FilePath = $target; WorkingDirectory = (Split-Path -Parent $target) }",
                "    if ($restartArgs.Count -gt 0) { $fallbackArgs.ArgumentList = $restartArgs }",
                "    Start-Process @fallbackArgs",
                "  }",
                "  Remove-Item -LiteralPath $ready -Force -ErrorAction SilentlyContinue",
                "  exit 1",
                "}",
                "Remove-Item -LiteralPath $ready -Force -ErrorAction SilentlyContinue",
                "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue",
                "",
            ]
        ),
        encoding="utf-8-sig",
    )
    # DETACHED_PROCESS makes Windows PowerShell exit without running the script.
    # A new process group with no console keeps the helper independent of the app.
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    try:
        helper = subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-WindowStyle",
                "Hidden",
                "-File",
                str(script),
            ],
            cwd=str(script_dir),
            creationflags=flags,
            close_fds=True,
        )
    except OSError as exc:
        raise UpdateError("Could not start the update helper.") from exc

    # Do not leave the app until the helper has really started. This turns a
    # silent PowerShell failure into a visible message instead of a closed app.
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        if ready.exists():
            return script
        if helper.poll() is not None:
            break
        time.sleep(0.1)
    try:
        helper.terminate()
    except OSError:
        pass
    raise UpdateError(
        "The update helper did not start. Gate Theme Studio is still running; try again."
    )


def schedule_app_exit(delay: float = 1.2) -> None:
    """Give the HTTP response time to leave before the updater takes over."""
    import threading

    def _exit() -> None:
        time.sleep(delay)
        os._exit(0)

    threading.Thread(target=_exit, name="update-exit", daemon=True).start()


__all__ = [
    "UpdateError",
    "UpdateInfo",
    "check_for_update",
    "download_update",
    "install_supported",
    "install_state",
    "is_newer",
    "launch_updater",
    "pending_download",
    "pending_install",
    "read_update_log",
    "recover_from_failed_update",
    "SAC_READY_ASSET_NAME",
    "restarted_by_updater",
    "running_from_update_folder",
    "schedule_app_exit",
    "signature_status",
    "smart_app_control_state",
    "update_log_path",
]
