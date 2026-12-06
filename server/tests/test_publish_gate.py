"""The publisher gate: --check and --unsigned must match what publishing does."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
PUBLISHER = ROOT / "build" / "publish_release.py"


@pytest.fixture()
def publisher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("publish_release_under_test", PUBLISHER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    exe = tmp_path / "GateThemeStudio.exe"
    exe.write_bytes(b"not really an exe")
    notes = tmp_path / "release-notes-test.md"
    notes.write_text("# Test\n", encoding="utf-8")
    monkeypatch.setattr(module, "EXE", exe)
    monkeypatch.setattr(module, "NOTES", notes)
    monkeypatch.delenv("ALLOW_UNSIGNED_RELEASE", raising=False)
    return module


def _verdict(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    return json.loads(capsys.readouterr().out)


def test_check_refuses_an_unsigned_build(publisher: ModuleType, capsys) -> None:
    assert publisher.main(["--check"]) == 1
    verdict = _verdict(capsys)
    assert verdict["publishable"] is False
    assert verdict["allowed"] is False
    assert "marker" in str(verdict["reason"])


def test_unsigned_flag_allows_a_deliberate_release(publisher: ModuleType, capsys) -> None:
    assert publisher.main(["--unsigned", "--check"]) == 0
    verdict = _verdict(capsys)
    assert verdict["allowed"] is True
    assert "unsigned release was requested" in str(verdict["reason"])


def test_check_requires_release_notes(publisher: ModuleType, capsys) -> None:
    publisher.NOTES.unlink()
    assert publisher.main(["--unsigned", "--check"]) == 1
    assert "release notes" in str(_verdict(capsys)["reason"])


def test_stale_marker_is_refused_even_when_unsigned(publisher: ModuleType, capsys) -> None:
    marker = publisher.EXE.with_name(publisher.EXE.name + ".sac-ready.json")
    marker.write_text("{not json", encoding="utf-8")
    assert publisher.main(["--unsigned", "--check"]) == 1
    assert "invalid" in str(_verdict(capsys)["reason"])


def test_check_on_a_missing_build_still_prints_json(
    publisher: ModuleType, tmp_path: Path, capsys
) -> None:
    assert publisher.main(["--check", str(tmp_path / "gone.exe")]) == 1
    verdict = _verdict(capsys)
    assert verdict["publishable"] is False
    assert str(verdict["reason"]).startswith("missing build")


def test_unknown_flag_never_reaches_the_upload(
    publisher: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    def upload(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a typo must not publish")

    monkeypatch.setattr(publisher, "api", upload)
    assert publisher.main(["--unsign"]) == 2


SIGNER = "CN=Open Source Developer Jane, O=Jane"


def _facts(**overrides: object) -> dict[str, object]:
    facts: dict[str, object] = {
        "status": "Valid",
        "signer": SIGNER,
        "issuer": "CN=Certum Code Signing CA",
        "timestamped": True,
    }
    facts.update(overrides)
    return facts


def _write_marker(module: ModuleType, **overrides: object) -> Path:
    marker: dict[str, object] = {
        "fully_signed": True,
        "sha256": hashlib.sha256(module.EXE.read_bytes()).hexdigest(),
        "version": module.VERSION,
        "native_files": 131,
        "signer": SIGNER,
    }
    marker.update(overrides)
    path = module.EXE.with_name(module.EXE.name + ".sac-ready.json")
    path.write_text(json.dumps(marker), encoding="utf-8")
    return path


def test_a_valid_signed_build_is_publishable(
    publisher: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publisher, "signature_facts", lambda _path: _facts())
    _write_marker(publisher)
    summary, marker_bytes = publisher.validate_build(publisher.EXE)
    assert summary["publishable"] is True
    assert summary["native_files"] == 131
    assert marker_bytes is not None


@pytest.mark.parametrize(
    "marker_overrides",
    [
        {"version": "0.0.1"},
        {"native_files": 0},
        {"native_files": "131"},
        {"sha256": "0" * 64},
        {"signer": "CN=Someone Else"},
        {"fully_signed": False},
    ],
)
def test_a_marker_that_does_not_describe_the_exe_is_refused(
    publisher: ModuleType, monkeypatch: pytest.MonkeyPatch, marker_overrides: dict
) -> None:
    monkeypatch.setattr(publisher, "signature_facts", lambda _path: _facts())
    _write_marker(publisher, **marker_overrides)
    summary, marker_bytes = publisher.validate_build(publisher.EXE, strict=False)
    assert summary["publishable"] is False
    assert marker_bytes is None


def test_a_self_signed_exe_is_refused(
    publisher: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        publisher, "signature_facts", lambda _path: _facts(signer="CN=Me", issuer="CN=Me")
    )
    _write_marker(publisher, signer="CN=Me")
    summary, _ = publisher.validate_build(publisher.EXE, strict=False)
    assert summary["publishable"] is False
    assert "self-signed" in str(summary["reason"])


def test_an_untimestamped_signature_is_refused(
    publisher: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        publisher, "signature_facts", lambda _path: _facts(timestamped=False)
    )
    _write_marker(publisher)
    summary, _ = publisher.validate_build(publisher.EXE, strict=False)
    assert summary["publishable"] is False
    assert "timestamp" in str(summary["reason"])
