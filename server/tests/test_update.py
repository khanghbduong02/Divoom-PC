"""Update-check parsing and version tests; no network is used."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gate_studio import update


class FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> dict:
        assert self._payload is not None
        return self._payload


class FakeClient:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response

    def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
        return self.response


class RoutedClient:
    """Answer each release/marker URL separately, like a real release."""

    def __init__(self, routes: dict[str, FakeResponse]) -> None:
        self.routes = routes
        self.requested: list[str] = []

    def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
        self.requested.append(url)
        return self.routes[url]


def test_numeric_versions_compare_correctly() -> None:
    assert update.is_newer("0.2.2", "0.2.1")
    assert update.is_newer("v1.0", "0.9.9")
    assert not update.is_newer("0.2.1", "0.2.1")
    assert not update.is_newer("0.2.0", "0.2.1")


def test_target_from_update_script(tmp_path: Path) -> None:
    script = tmp_path / "apply-update.ps1"
    script.write_text(
        "$target = 'C:\\Users\\test\\GateThemeStudio.exe'\n$new = 'C:\\Temp\\new.exe'\n",
        encoding="utf-8-sig",
    )
    assert update._target_from_update_script(script) == Path(
        r"C:\Users\test\GateThemeStudio.exe"
    )


def test_target_from_update_script_rejects_missing_target(tmp_path: Path) -> None:
    script = tmp_path / "apply-update.ps1"
    script.write_text("$new = 'C:\\Temp\\new.exe'\n", encoding="utf-8-sig")
    assert update._target_from_update_script(script) is None


def test_version_from_update_script(tmp_path: Path) -> None:
    script = tmp_path / "apply-update.ps1"
    script.write_text("$version = '0.2.38'\n", encoding="utf-8-sig")
    assert update._version_from_update_script(script) == "0.2.38"
    script.write_text("$target = 'C:\\App.exe'\n", encoding="utf-8-sig")
    assert update._version_from_update_script(script) is None


def test_read_update_log_returns_the_tail(tmp_path: Path) -> None:
    log = tmp_path / "updates" / "apply-update.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        "helper started\n\n application process exited \nreplacement complete\n",
        encoding="utf-8",
    )

    assert update.read_update_log(tmp_path) == [
        "helper started",
        "application process exited",
        "replacement complete",
    ]
    assert update.read_update_log(tmp_path, limit=2) == [
        "application process exited",
        "replacement complete",
    ]
    assert update.read_update_log(tmp_path / "missing") == []


def test_pending_download_reports_a_newer_exe(tmp_path: Path) -> None:
    folder = tmp_path / "updates"
    folder.mkdir()
    (folder / "GateThemeStudio-0.2.20.exe").write_bytes(b"old")
    (folder / "GateThemeStudio-0.2.38.exe").write_bytes(b"new")
    (folder / "apply-update.log").write_text("x", encoding="utf-8")

    pending = update.pending_download(tmp_path, "0.2.16")

    assert pending is not None
    assert pending["version"] == "0.2.38"
    assert pending["size"] == 3
    # Nothing to report when this build is already the newest download.
    assert update.pending_download(tmp_path, "0.2.38") is None


def test_pending_download_without_a_folder(tmp_path: Path) -> None:
    assert update.pending_download(tmp_path / "missing", "0.2.16") is None


def test_smart_app_control_state_names() -> None:
    assert update._sac_state_name(0) == "off"
    assert update._sac_state_name(1) == "on"
    assert update._sac_state_name(2) == "evaluation"
    assert update._sac_state_name(9) == "unknown"
    assert update._sac_state_name("not a number") == "unknown"


def test_sac_requires_a_fully_signed_release_when_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    new = Path("C:/Temp/GateThemeStudio.exe")
    monkeypatch.setattr(update, "smart_app_control_state", lambda: "on")
    monkeypatch.setattr(update, "signature_status", lambda path: "NotSigned")
    # An outer signature alone is not enough; the release marker is required.
    assert update._sac_blocks_update(new) is True
    assert update._sac_blocks_update(new, sac_ready=True) is True

    # A fully signed release with the marker may install.
    monkeypatch.setattr(update, "signature_status", lambda path: "Valid")
    assert update._sac_blocks_update(new) is True
    assert update._sac_blocks_update(new, sac_ready=True) is False

    # An unreadable signature is not a signature Windows will trust.
    monkeypatch.setattr(update, "signature_status", lambda path: "unknown")
    assert update._sac_blocks_update(new, sac_ready=True) is True

    # Evaluation mode and a disabled policy block nothing.
    monkeypatch.setattr(update, "smart_app_control_state", lambda: "evaluation")
    assert update._sac_blocks_update(new) is False
    monkeypatch.setattr(update, "smart_app_control_state", lambda: "off")
    assert update._sac_blocks_update(new) is False


def _recovery_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    script_version: str | None = None,
) -> tuple[Path, Path, Path, Path]:
    """A downloaded exe beside the script an interrupted helper left behind."""
    stamp = script_version or update.__version__
    updates = tmp_path / "updates"
    updates.mkdir()
    # The installed copy exists first; the download is newer, as in a real run.
    target = tmp_path / "GateThemeStudio.exe"
    target.write_bytes(b"old build")
    here = updates / f"GateThemeStudio-{update.__version__}.exe"
    here.write_bytes(b"new build")
    script = updates / "apply-update.ps1"
    script.write_text(
        f"$target = '{target}'\n$version = '{stamp}'\n", encoding="utf-8-sig"
    )
    monkeypatch.setattr(update.sys, "executable", str(here))
    monkeypatch.setattr(update.sys, "frozen", True, raising=False)
    # Keep these tests off the host's actual policy, PowerShell and delays.
    monkeypatch.setattr(update, "smart_app_control_state", lambda: "off")
    monkeypatch.setattr(update.time, "sleep", lambda seconds: None)
    return here, target, script, updates


def _write_fallback_marker(
    exe: Path,
    *,
    sha: str | None = None,
    fully_signed: bool = True,
    version: str | None = None,
) -> Path:
    marker = exe.with_name(exe.name + ".sac-ready.json")
    marker.write_text(
        json.dumps(
            {
                "fully_signed": fully_signed,
                "sha256": sha or hashlib.sha256(exe.read_bytes()).hexdigest(),
                "version": version or update.__version__,
            }
        ),
        encoding="utf-8",
    )
    return marker


def test_recovery_under_sac_requires_the_fallback_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("The in-app updater is Windows-only")
    here, target, script, updates = _recovery_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(update, "smart_app_control_state", lambda: "on")
    monkeypatch.setattr(update, "signature_status", lambda path: "Valid")

    # A valid outer signature is not enough: without the marker written beside
    # the download, SAC may still block the bundled modules after the copy.
    assert update.recover_from_failed_update() is False
    assert target.read_bytes() == b"old build"
    assert script.exists()

    # A marker for a different file is also refused.
    _write_fallback_marker(here, sha="0" * 64)
    assert update.recover_from_failed_update() is False
    assert target.read_bytes() == b"old build"

    _write_fallback_marker(here)
    started: list[list[str]] = []

    class Running:
        def poll(self) -> None:
            return None

    monkeypatch.setattr(
        update.subprocess, "Popen", lambda argv, **kwargs: started.append(argv) or Running()
    )

    assert update.recover_from_failed_update() is True
    assert target.read_bytes() == b"new build"
    assert started and started[0][0] == str(target)
    assert not script.exists()
    assert not here.with_name(here.name + ".sac-ready.json").exists()
    assert not (updates / "install-pending.json").exists()


def test_recover_from_failed_update_installs_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("The in-app updater is Windows-only")
    here, target, script, updates = _recovery_fixture(tmp_path, monkeypatch)
    started: list[list[str]] = []

    class Running:
        def poll(self) -> None:
            return None

    monkeypatch.setattr(
        update.subprocess, "Popen", lambda argv, **kwargs: started.append(argv) or Running()
    )

    assert update.recover_from_failed_update() is True

    assert target.read_bytes() == b"new build"
    assert started and started[0][0] == str(target)
    # The script must not survive a successful recovery: a leftover would copy
    # this exe over a newer install at the next launch. The backup is gone too.
    assert not script.exists()
    assert not (updates / "install-pending.json").exists()
    assert not (tmp_path / "GateThemeStudio.exe.old").exists()


def test_recover_from_failed_update_refuses_an_unsigned_build_under_smart_app_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("The in-app updater is Windows-only")
    _here, target, script, updates = _recovery_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(update, "smart_app_control_state", lambda: "on")
    monkeypatch.setattr(update, "signature_status", lambda path: "NotSigned")
    started: list[list[str]] = []
    monkeypatch.setattr(
        update.subprocess, "Popen", lambda argv, **kwargs: started.append(argv)
    )

    assert update.recover_from_failed_update() is False

    # The running fallback copy stays, the installed file is untouched, and the
    # marker explains why. The script remains for a retry once SAC is off.
    assert target.read_bytes() == b"old build"
    assert not started
    assert script.exists()
    marker = json.loads((updates / "install-pending.json").read_text(encoding="utf-8"))
    assert marker["target"] == str(target)


def test_recover_from_failed_update_keeps_the_fallback_when_the_new_copy_dies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("The in-app updater is Windows-only")
    _here, target, script, updates = _recovery_fixture(tmp_path, monkeypatch)
    started: list[list[str]] = []

    class Dead:
        def poll(self) -> int:
            return 1

    monkeypatch.setattr(
        update.subprocess, "Popen", lambda argv, **kwargs: started.append(argv) or Dead()
    )

    assert update.recover_from_failed_update() is False

    # The copy was made but did not survive; put the installed file back and
    # keep this fallback running. No false "copy this file" marker.
    assert target.read_bytes() == b"old build"
    assert started and started[0][0] == str(target)
    assert not script.exists()
    assert not (updates / "install-pending.json").exists()
    assert not (tmp_path / "GateThemeStudio.exe.old").exists()


def test_recover_from_failed_update_ignores_a_script_for_another_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("The in-app updater is Windows-only")
    _here, target, _script, updates = _recovery_fixture(
        tmp_path, monkeypatch, script_version="0.2.20"
    )

    assert update.recover_from_failed_update() is False
    assert target.read_bytes() == b"old build"
    assert not (updates / "install-pending.json").exists()


def test_recover_from_failed_update_never_downgrades_a_newer_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("The in-app updater is Windows-only")
    _here, target, script, updates = _recovery_fixture(tmp_path, monkeypatch)
    future = datetime.now(timezone.utc).timestamp() + 600
    os.utime(target, (future, future))

    assert update.recover_from_failed_update() is False
    assert target.read_bytes() == b"old build"
    assert not script.exists()
    assert not (updates / "install-pending.json").exists()


def test_recovery_sac_never_marks_a_newer_install_for_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("The in-app updater is Windows-only")
    _here, target, script, updates = _recovery_fixture(tmp_path, monkeypatch)
    future = datetime.now(timezone.utc).timestamp() + 600
    os.utime(target, (future, future))
    monkeypatch.setattr(update, "smart_app_control_state", lambda: "on")
    monkeypatch.setattr(update, "signature_status", lambda path: "NotSigned")

    assert update.recover_from_failed_update() is False

    # The downgrade check runs first: no stale script and no marker telling
    # the user to copy this older fallback over the newer installed exe.
    assert target.read_bytes() == b"old build"
    assert not script.exists()
    assert not (updates / "install-pending.json").exists()


def test_recover_from_failed_update_marks_a_copy_that_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("The in-app updater is Windows-only")
    _here, target, _script, updates = _recovery_fixture(tmp_path, monkeypatch)

    def locked(source: object, destination: object) -> None:
        raise OSError("in use by another process")

    monkeypatch.setattr(update.shutil, "copy2", locked)

    assert update.recover_from_failed_update() is False
    assert target.read_bytes() == b"old build"
    marker = json.loads((updates / "install-pending.json").read_text(encoding="utf-8"))
    assert marker["version"] == update.__version__
    assert marker["target"] == str(target)
    pending = update.pending_install(tmp_path)
    assert pending is not None
    assert pending["version"] == update.__version__
    assert pending["target"] == str(target)
    assert pending["source"].endswith(f"GateThemeStudio-{update.__version__}.exe")


def test_install_state_clears_a_stale_marker(tmp_path: Path) -> None:
    marker = tmp_path / "updates" / "install-pending.json"
    marker.parent.mkdir()
    marker.write_text(
        json.dumps({"version": "9.9.9", "target": "C:\\Apps\\GateThemeStudio.exe"}),
        encoding="utf-8",
    )

    # A normal installed app is not "running the downloaded copy", so a leftover
    # marker from an earlier fallback must not warn forever.
    state = update.install_state(tmp_path)

    assert state == {"install_pending": None, "running_from_updates": False}
    assert not marker.exists()


def test_install_state_reports_the_fallback_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "updates" / "install-pending.json"
    marker.parent.mkdir()
    marker.write_text(
        json.dumps(
            {
                "version": "9.9.9",
                "target": "C:\\Apps\\GateThemeStudio.exe",
                "source": "C:\\AppData\\updates\\GateThemeStudio-9.9.9.exe",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(update, "running_from_update_folder", lambda data_dir: True)

    state = update.install_state(tmp_path)

    assert state["running_from_updates"] is True
    assert state["install_pending"] == {
        "version": "9.9.9",
        "target": "C:\\Apps\\GateThemeStudio.exe",
        "source": "C:\\AppData\\updates\\GateThemeStudio-9.9.9.exe",
    }
    assert marker.exists()


def test_running_from_update_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    updates = tmp_path / "updates"
    updates.mkdir()
    monkeypatch.setattr(update.sys, "frozen", True, raising=False)
    monkeypatch.setattr(update.sys, "executable", str(updates / "GateThemeStudio-0.2.39.exe"))
    assert update.running_from_update_folder(tmp_path) is True

    monkeypatch.setattr(update.sys, "executable", str(tmp_path / "GateThemeStudio.exe"))
    assert update.running_from_update_folder(tmp_path) is False
    monkeypatch.setattr(update.sys, "frozen", False, raising=False)
    assert update.running_from_update_folder(tmp_path) is False


def test_check_for_update_reads_the_release_assets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update, "install_supported", lambda: True)
    # Keep this test independent of the host's Smart App Control policy.
    monkeypatch.setattr(update, "smart_app_control_state", lambda: "off")
    client = FakeClient(
        FakeResponse(
            200,
            {
                "tag_name": "v0.2.2",
                "body": "Small fixes.",
                "assets": [
                    {
                        "name": "GateThemeStudio.exe",
                        "size": 1234,
                        "browser_download_url": "https://example.test/app.exe",
                        "digest": "sha256:" + "a" * 64,
                    },
                    {
                        "name": "GateThemeStudio.exe.sha256",
                        "browser_download_url": "https://example.test/app.sha256",
                    },
                ],
            },
        )
    )

    info = update.check_for_update("0.2.1", client=client)

    assert info.latest_version == "0.2.2"
    assert info.available is True
    assert info.can_install is True
    assert info.download_url == "https://example.test/app.exe"
    assert info.checksum_url == "https://example.test/app.sha256"
    assert info.checksum == "a" * 64
    assert info.download_size == 1234
    assert info.notes == "Small fixes."
    # Releases without the signed-build marker stay installable only when SAC
    # is not enforcing.
    assert info.sac_ready is False


def test_check_for_update_disables_install_under_sac_without_a_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update, "install_supported", lambda: True)
    monkeypatch.setattr(update, "smart_app_control_state", lambda: "on")
    client = FakeClient(
        FakeResponse(
            200,
            {
                "tag_name": "v0.2.43",
                "assets": [
                    {
                        "name": "GateThemeStudio.exe",
                        "size": 1234,
                        "browser_download_url": "https://example.test/app.exe",
                    }
                ],
            },
        )
    )

    info = update.check_for_update("0.2.42", client=client)

    assert info.sac_ready is False
    assert info.install_supported is True
    # The editor disables Update & restart, so a SAC-on user is not sent
    # through a 35 MB download only to be refused by the installer.
    assert info.can_install is False


def test_check_for_update_reads_the_sac_ready_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update, "install_supported", lambda: True)
    marker_url = "https://example.test/sac-ready.json"
    client = RoutedClient(
        {
            update.LATEST_RELEASE_API: FakeResponse(
                200,
                {
                    "tag_name": "v0.2.43",
                    "assets": [
                        {
                            "name": "GateThemeStudio.exe",
                            "size": 1234,
                            "browser_download_url": "https://example.test/app.exe",
                            "digest": "sha256:" + "a" * 64,
                        },
                        {
                            "name": "sac-ready.json",
                            "browser_download_url": marker_url,
                        },
                    ],
                },
            ),
            marker_url: FakeResponse(
                200,
                {
                    "fully_signed": True,
                    "sha256": "a" * 64,
                    "version": "0.2.43",
                    "native_files": 131,
                },
            ),
        }
    )

    info = update.check_for_update("0.2.42", client=client)  # type: ignore[arg-type]

    assert info.sac_ready is True
    assert client.requested == [update.LATEST_RELEASE_API, marker_url]


def test_check_for_update_binds_a_marker_without_an_asset_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update, "install_supported", lambda: True)
    monkeypatch.setattr(update, "smart_app_control_state", lambda: "on")
    marker_url = "https://example.test/sac-ready.json"
    checksum_url = "https://example.test/app.sha256"
    client = RoutedClient(
        {
            update.LATEST_RELEASE_API: FakeResponse(
                200,
                {
                    "tag_name": "v0.2.43",
                    "assets": [
                        {
                            "name": "GateThemeStudio.exe",
                            "size": 1234,
                            "browser_download_url": "https://example.test/app.exe",
                        },
                        {
                            "name": "GateThemeStudio.exe.sha256",
                            "browser_download_url": checksum_url,
                        },
                        {
                            "name": "sac-ready.json",
                            "browser_download_url": marker_url,
                        },
                    ],
                },
            ),
            marker_url: FakeResponse(
                200,
                {
                    "fully_signed": True,
                    "sha256": "a" * 64,
                    "version": "0.2.43",
                    "native_files": 131,
                },
            ),
            checksum_url: FakeResponse(
                200, text="a" * 64 + " *GateThemeStudio.exe\n"
            ),
        }
    )

    info = update.check_for_update("0.2.42", client=client)  # type: ignore[arg-type]

    assert info.sac_ready is True
    assert info.checksum == "a" * 64
    assert info.can_install is True
    assert client.requested == [
        update.LATEST_RELEASE_API,
        marker_url,
        checksum_url,
    ]


def test_check_for_update_rejects_an_unbound_marker_without_an_asset_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update, "install_supported", lambda: True)
    monkeypatch.setattr(update, "smart_app_control_state", lambda: "on")
    marker_url = "https://example.test/sac-ready.json"
    checksum_url = "https://example.test/app.sha256"
    client = RoutedClient(
        {
            update.LATEST_RELEASE_API: FakeResponse(
                200,
                {
                    "tag_name": "v0.2.43",
                    "assets": [
                        {
                            "name": "GateThemeStudio.exe",
                            "size": 1234,
                            "browser_download_url": "https://example.test/app.exe",
                        },
                        {
                            "name": "GateThemeStudio.exe.sha256",
                            "browser_download_url": checksum_url,
                        },
                        {
                            "name": "sac-ready.json",
                            "browser_download_url": marker_url,
                        },
                    ],
                },
            ),
            marker_url: FakeResponse(
                200,
                {
                    "fully_signed": True,
                    "sha256": "b" * 64,
                    "version": "0.2.43",
                    "native_files": 131,
                },
            ),
            checksum_url: FakeResponse(
                200, text="a" * 64 + " *GateThemeStudio.exe\n"
            ),
        }
    )

    info = update.check_for_update("0.2.42", client=client)  # type: ignore[arg-type]

    assert info.sac_ready is False
    assert info.checksum is None
    assert info.can_install is False


def test_check_for_update_rejects_a_marker_for_another_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update, "install_supported", lambda: True)
    marker_url = "https://example.test/sac-ready.json"
    client = RoutedClient(
        {
            update.LATEST_RELEASE_API: FakeResponse(
                200,
                {
                    "tag_name": "v0.2.43",
                    "assets": [
                        {
                            "name": "GateThemeStudio.exe",
                            "browser_download_url": "https://example.test/app.exe",
                            "digest": "sha256:" + "a" * 64,
                        },
                        {
                            "name": "sac-ready.json",
                            "browser_download_url": marker_url,
                        },
                    ],
                },
            ),
            marker_url: FakeResponse(
                200,
                {
                    "fully_signed": True,
                    "sha256": "a" * 64,
                    "version": "0.2.42",
                    "native_files": 131,
                },
            ),
        }
    )

    info = update.check_for_update("0.2.42", client=client)  # type: ignore[arg-type]

    assert info.sac_ready is False


def test_check_for_update_rejects_a_marker_for_another_exe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update, "install_supported", lambda: True)
    marker_url = "https://example.test/sac-ready.json"
    client = RoutedClient(
        {
            update.LATEST_RELEASE_API: FakeResponse(
                200,
                {
                    "tag_name": "v0.2.43",
                    "assets": [
                        {
                            "name": "GateThemeStudio.exe",
                            "size": 1234,
                            "browser_download_url": "https://example.test/app.exe",
                            "digest": "sha256:" + "a" * 64,
                        },
                        {
                            "name": "sac-ready.json",
                            "browser_download_url": marker_url,
                        },
                    ],
                },
            ),
            marker_url: FakeResponse(
                200,
                {
                    "fully_signed": True,
                    "sha256": "b" * 64,
                    "version": "0.2.43",
                    "native_files": 131,
                },
            ),
        }
    )

    info = update.check_for_update("0.2.42", client=client)  # type: ignore[arg-type]

    assert info.sac_ready is False


def test_check_for_update_rejects_an_unsigned_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update, "install_supported", lambda: True)
    marker_url = "https://example.test/sac-ready.json"
    client = RoutedClient(
        {
            update.LATEST_RELEASE_API: FakeResponse(
                200,
                {
                    "tag_name": "v0.2.43",
                    "assets": [
                        {
                            "name": "GateThemeStudio.exe",
                            "size": 1234,
                            "browser_download_url": "https://example.test/app.exe",
                            "digest": "sha256:" + "a" * 64,
                        },
                        {
                            "name": "sac-ready.json",
                            "browser_download_url": marker_url,
                        },
                    ],
                },
            ),
            marker_url: FakeResponse(
                200,
                {
                    "fully_signed": False,
                    "sha256": "a" * 64,
                    "version": "0.2.43",
                    "native_files": 131,
                },
            ),
        }
    )

    info = update.check_for_update("0.2.42", client=client)  # type: ignore[arg-type]

    assert info.sac_ready is False


def test_check_for_update_handles_an_older_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update, "install_supported", lambda: False)
    client = FakeClient(
        FakeResponse(
            200,
            {
                "tag_name": "v0.2.1",
                "assets": [
                    {
                        "name": "GateThemeStudio.exe",
                        "browser_download_url": "https://example.test/app.exe",
                    }
                ],
            },
        )
    )

    info = update.check_for_update("0.2.1", client=client)

    assert info.available is False
    assert info.can_install is False
    assert info.install_supported is False


def test_check_for_update_rejects_a_release_without_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update, "install_supported", lambda: True)
    client = FakeClient(FakeResponse(200, {"tag_name": "v0.2.2", "assets": []}))

    with pytest.raises(update.UpdateError, match="no GateThemeStudio.exe"):
        update.check_for_update("0.2.1", client=client)


def test_clean_pyinstaller_environment_drops_restart_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", r"C:\Temp\_MEIold")
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", r"C:\App.exe")
    monkeypatch.setenv("_PYI_PARENT_PROCESS_LEVEL", "0")
    monkeypatch.setenv("KEEP_ME", "yes")
    env = update._clean_pyinstaller_environment()
    assert "_PYI_APPLICATION_HOME_DIR" not in env
    assert "_PYI_ARCHIVE_FILE" not in env
    assert "_PYI_PARENT_PROCESS_LEVEL" not in env
    assert env["KEEP_ME"] == "yes"


def test_updater_helper_clears_pyinstaller_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform != "win32":
        pytest.skip("The in-app updater is Windows-only")
    target = tmp_path / "GateThemeStudio.exe"
    new = tmp_path / "GateThemeStudio-new.exe"
    target.write_bytes(b"old")
    new.write_bytes(b"new")

    class FakeHelper:
        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            return None

    def fake_popen(*args: object, **kwargs: object) -> FakeHelper:
        (tmp_path / "apply-update.ready").write_text("ready", encoding="ascii")
        return FakeHelper()

    monkeypatch.setattr(update, "smart_app_control_state", lambda: "off")
    monkeypatch.setattr(update.subprocess, "Popen", fake_popen)
    script = update.launch_updater(
        new,
        current_exe=target,
        restart_args=["--silent", "--restarted"],
        data_dir=tmp_path,
        new_version=update.__version__,
    )
    text = script.read_text(encoding="utf-8-sig")
    assert "$restartArgs = @('--silent', '--restarted')" in text
    assert "Clear-PyInstallerEnvironment" in text
    assert "_PYI_APPLICATION_HOME_DIR" in text
    assert "_PYI_PARENT_PROCESS_LEVEL" in text
    # A read-only copy was the usual reason the old helper gave up and came
    # back as the previous version; it now clears the flag and keeps trying.
    assert "IsReadOnly = $false" in text
    assert "$i -lt 60" in text
    # If the installed file still cannot be replaced, the new exe runs from
    # the updates folder instead of silently restarting the old build.
    assert "replacement failed; trying the downloaded copy" in text
    assert "new process started from the updates folder" in text
    assert "$newMarker = $new + '.sac-ready.json'" in text
    # A new process can start and still be killed immediately (Smart App
    # Control blocking an unsigned module). Restore the previous version
    # rather than leaving an exe Windows refuses to launch.
    assert "HasExited" in text
    assert "Start-Sleep -Seconds 6" in text
    assert "restoring the previous version" in text
    assert "previous version started again" in text
    assert f"$version = '{update.__version__}'" in text
    # The helper runs with its workdir inside the updates folder. Relative
    # log/marker paths made it look for updates/updates/... and never signal
    # readiness, so the app timed out and stayed open after downloading.
    assert f"$log = '{tmp_path / 'apply-update.log'}'" in text
    assert f"$ready = '{tmp_path / 'apply-update.ready'}'" in text


def test_launch_updater_refuses_an_unsigned_update_under_smart_app_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("The in-app updater is Windows-only")
    target = tmp_path / "GateThemeStudio.exe"
    new = tmp_path / "GateThemeStudio-new.exe"
    target.write_bytes(b"old")
    new.write_bytes(b"new")
    monkeypatch.setattr(update, "smart_app_control_state", lambda: "on")
    monkeypatch.setattr(update, "signature_status", lambda path: "NotSigned")

    with pytest.raises(update.UpdateError, match="Smart App Control"):
        update.launch_updater(new, current_exe=target, data_dir=tmp_path)

    # Nothing may be scheduled: the helper would replace the working exe with
    # the build Windows refuses to start. The refused download is removed so
    # it is not advertised as a pending install.
    assert not (tmp_path / "apply-update.ps1").exists()
    assert not new.exists()


def test_signature_status_reads_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform != "win32":
        pytest.skip("Authenticode probing is Windows-only")

    class Result:
        returncode = 0
        stdout = "Valid\r\n"

    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> Result:
        calls.append(argv)
        return Result()

    monkeypatch.setattr(update.subprocess, "run", fake_run)
    assert update.signature_status(Path("C:/Temp/GateThemeStudio.exe")) == "Valid"
    assert any("Get-AuthenticodeSignature" in part for part in calls[0])

    class Failed:
        returncode = 1
        stdout = ""

    monkeypatch.setattr(update.subprocess, "run", lambda *args, **kwargs: Failed())
    assert update.signature_status(Path("C:/Temp/GateThemeStudio.exe")) == "unknown"


def test_restart_args_reopen_the_editor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update.sys, "argv", ["GateThemeStudio.exe", "--silent"])
    args = update._restart_args()
    assert "--silent" in args
    assert args.count("--restarted") == 1

    # A restart never stacks duplicate flags, even from an already
    # restarted process.
    monkeypatch.setattr(update.sys, "argv", ["GateThemeStudio.exe", "--restarted"])
    assert update._restart_args().count("--restarted") == 1


def test_download_writes_the_sac_marker_beside_the_exe(tmp_path: Path) -> None:
    payload = b"signed build bytes"
    digest = hashlib.sha256(payload).hexdigest()
    info = update.UpdateInfo(
        current_version="0.2.42",
        latest_version="0.2.43",
        available=True,
        can_install=True,
        install_supported=True,
        download_url="https://example.test/app.exe",
        checksum_url=None,
        checksum=digest,
        download_size=None,
        notes=None,
        tag="v0.2.43",
        sac_ready=True,
        sac_ready_marker={
            "fully_signed": True,
            "sha256": digest,
            "version": "0.2.43",
        },
    )

    class StreamResponse:
        status_code = 200

        def iter_bytes(self, size: int):
            yield payload

    class Stream:
        def __enter__(self) -> StreamResponse:
            return StreamResponse()

        def __exit__(self, *args: object) -> None:
            return None

    class DownloadClient:
        def stream(self, *args: object, **kwargs: object) -> Stream:
            return Stream()

    target = update.download_update(info, tmp_path, client=DownloadClient())  # type: ignore[arg-type]

    sidecar = target.with_name(target.name + ".sac-ready.json")
    assert json.loads(sidecar.read_text(encoding="utf-8"))["sha256"] == digest


def test_download_rejects_a_bad_checksum(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    info = update.UpdateInfo(
        current_version="0.2.1",
        latest_version="0.2.2",
        available=True,
        can_install=True,
        install_supported=True,
        download_url="https://example.test/app.exe",
        checksum_url=None,
        checksum="0" * 64,
        download_size=None,
        notes=None,
        tag="v0.2.2",
    )

    class StreamResponse:
        status_code = 200

        def iter_bytes(self, size: int):
            yield b"not the right bytes"

    class Stream:
        def __enter__(self) -> StreamResponse:
            return StreamResponse()

        def __exit__(self, *args: object) -> None:
            return None

    class DownloadClient:
        def stream(self, *args: object, **kwargs: object) -> Stream:
            return Stream()

    with pytest.raises(update.UpdateError, match="checksum"):
        update.download_update(info, tmp_path, client=DownloadClient())  # type: ignore[arg-type]

    assert not list(tmp_path.glob("*.exe"))


def write_helper_log(data_dir: Path, stamp: datetime) -> Path:
    """Write the tail of a helper log in the format PowerShell produces."""
    log = data_dir / "updates" / "apply-update.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        f"{stamp.isoformat()} helper started; target=C:\\Apps\\GateThemeStudio.exe\n"
        f"{stamp.isoformat()} replacement complete\n"
        f"{stamp.isoformat()} new process started\n",
        encoding="utf-8",
    )
    return log


def test_restarted_by_updater_detects_a_fresh_restart(tmp_path: Path) -> None:
    write_helper_log(tmp_path, datetime.now(timezone.utc))

    assert update.restarted_by_updater(tmp_path) is True


def test_restarted_by_updater_ignores_an_old_restart(tmp_path: Path) -> None:
    write_helper_log(tmp_path, datetime.now(timezone.utc) - timedelta(hours=3))

    assert update.restarted_by_updater(tmp_path) is False


def test_restarted_by_updater_without_helper_log(tmp_path: Path) -> None:
    assert update.restarted_by_updater(tmp_path) is False
