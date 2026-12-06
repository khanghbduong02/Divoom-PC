"""Build a Smart App Control-ready GateThemeStudio.exe.

A one-file PyInstaller exe cannot have its inner files signed after it is
packed, so this build signs copies of every bundled PE image Windows does not
already trust first, then lets PyInstaller pack those signed copies, then signs
the outer exe. A release marker is written only when the certificate is
declared to be from a public CA in Microsoft's Trusted Root Program. A
self-signed test build is allowed only with ``SIGN_ALLOW_SELF_SIGNED=1`` and is
never marked SAC-ready.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

BUILD_DIR = Path(__file__).resolve().parent
SERVER_DIR = BUILD_DIR.parent / "server"
sys.path.insert(0, str(BUILD_DIR))
sys.path.insert(0, str(SERVER_DIR))

from build_exe import (  # noqa: E402
    BUILD,
    DIST,
    HIDDEN_IMPORTS,
    PACKAGE,
    ROOT,
    SENSOR_HELPER,
    SENSOR_SETUP,
    make_icon,
)

SIGN_SCRIPT = BUILD_DIR / "sign-batch.ps1"
MARKER_NAME = "GateThemeStudio.exe.sac-ready.json"
TEST_MARKER_NAME = "GateThemeStudio.exe.signed-test.json"
SIGN_TIMEOUT = 300.0


class SigningError(RuntimeError):
    """The build cannot produce a trustworthy signature."""


def _is_pe(path: Path) -> bool:
    """Whether a file is a Windows PE image (exe, dll or pyd)."""
    try:
        with path.open("rb") as handle:
            return handle.read(2) == b"MZ"
    except OSError:
        return False


def _signing_mode() -> tuple[bool, bool]:
    """Return ``(public_ca, allow_self_signed)`` or explain what is missing."""
    public = os.environ.get("SIGN_CERT_PUBLIC") == "1"
    allow_self_signed = os.environ.get("SIGN_ALLOW_SELF_SIGNED") == "1"
    if public and allow_self_signed:
        raise SigningError(
            "Set only one of SIGN_CERT_PUBLIC=1 and SIGN_ALLOW_SELF_SIGNED=1."
        )
    if not public and not allow_self_signed:
        raise SigningError(
            "Refusing to build an unsigned release. Set SIGN_CERT_PUBLIC=1 when "
            "the certificate is issued by a CA in Microsoft's Trusted Root "
            "Program, or SIGN_ALLOW_SELF_SIGNED=1 for a test build that cannot "
            "be published."
        )
    if not (os.environ.get("SIGN_CERT_SHA1") or os.environ.get("SIGN_PFX_PATH")):
        raise SigningError(
            "Set SIGN_CERT_SHA1 (certificate in CurrentUser\\My) or "
            "SIGN_PFX_PATH with SIGN_PFX_PASSWORD."
        )
    pfx = os.environ.get("SIGN_PFX_PATH")
    if pfx:
        os.environ["SIGN_PFX_PATH"] = str(Path(pfx).expanduser().resolve())
    return public, allow_self_signed


def _run_signer(items: list[dict[str, object]], work_dir: Path, label: str) -> list[dict]:
    """Run the PowerShell signer once for a batch of files."""
    work_dir.mkdir(parents=True, exist_ok=True)
    manifest = work_dir / f"{label}-manifest.json"
    output = work_dir / f"{label}-signed.json"
    manifest.write_text(json.dumps(items, indent=2), encoding="utf-8")
    output.unlink(missing_ok=True)
    env = os.environ.copy()
    env.setdefault("SIGN_TIMESTAMP_URL", "http://timestamp.digicert.com")
    command = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(SIGN_SCRIPT),
        "-Manifest",
        str(manifest),
        "-Output",
        str(output),
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=SIGN_TIMEOUT,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SigningError(f"Could not run the signing helper: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise SigningError(
            "The signing helper failed"
            + (f": {detail[-2000:]}" if detail else ".")
        )
    try:
        payload = json.loads(output.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise SigningError("The signing helper did not write a valid result.") from exc
    if not isinstance(payload, list):
        payload = [payload]
    return [item for item in payload if isinstance(item, dict)]


def _verify_result(
    result: dict,
    *,
    allow_self_signed: bool,
    source: str,
) -> dict:
    """Reject a failed, self-signed or untimestamped signature."""
    status = str(result.get("status") or "")
    signer = str(result.get("signer") or "")
    issuer = str(result.get("issuer") or "")
    if allow_self_signed:
        # Windows reports "UnknownError" for a test certificate that is not in
        # Trusted Root: the signature and its timestamp are there, the chain is
        # simply not trusted.  That is exactly what a test build is.
        accepted = ("Valid", "already-valid", "UnknownError", "NotTrusted")
    else:
        accepted = ("Valid", "already-valid")
    if status not in accepted or not signer:
        raise SigningError(f"{source} was not signed correctly (status: {status or 'missing'}).")
    if not allow_self_signed:
        if signer == issuer:
            raise SigningError(
                f"{source} is signed with a self-signed certificate; Smart App "
                "Control will not trust it."
            )
        # Files that were already trusted (Microsoft, Python, etc.) do not need
        # a new timestamp; files signed in this build do.
        if status == "Valid" and not result.get("timestamped"):
            raise SigningError(
                f"{source} has no trusted timestamp; a release must be timestamped."
            )
    return result


def sign_entries(
    entries: list[tuple[str, str, str]],
    stage_dir: Path,
    label: str,
    allow_self_signed: bool,
) -> tuple[list[tuple[str, str, str]], int]:
    """Sign copies of every unsigned PE in a PyInstaller TOC.

    Returns the updated TOC and the number of native images that were checked.
    """
    entries = [tuple(entry) for entry in entries]  # type: ignore[misc]
    items: list[dict[str, object]] = []
    pe_entries: list[tuple[int, str, Path, str]] = []
    for index, (dest, source_value, typecode) in enumerate(entries):
        source = Path(str(source_value))
        # PyInstaller lists some Windows API-set DLLs that are resolved from the
        # OS at run time and do not exist as files in the build environment.
        if not source.is_file() or not _is_pe(source):
            continue
        stage = stage_dir / label / f"{index:03d}_{source.name}"
        stage.parent.mkdir(parents=True, exist_ok=True)
        items.append(
            {
                "id": str(index),
                "dest": str(dest),
                "src": str(source),
                "stage": str(stage),
                "in_place": False,
            }
        )
        pe_entries.append((index, str(dest), source, str(typecode)))
    if not items:
        return entries, 0

    results = _run_signer(items, stage_dir, label)
    by_id = {str(item.get("id")): item for item in results}
    updated = list(entries)
    signed_signers: set[str] = set()
    for index, dest, source, typecode in pe_entries:
        result = by_id.get(str(index))
        if result is None:
            raise SigningError(f"The signing helper skipped {source}.")
        _verify_result(result, allow_self_signed=allow_self_signed, source=str(source))
        if result.get("signed_now"):
            signed_signers.add(str(result.get("signer") or ""))
        updated[index] = (dest, str(result.get("path") or source), typecode)
    if not allow_self_signed and len(signed_signers) > 1:
        raise SigningError(
            "More than one signing identity was used: " + ", ".join(sorted(signed_signers))
        )
    return updated, len(pe_entries)


def sign_in_place(
    path: Path,
    stage_dir: Path,
    label: str,
    allow_self_signed: bool,
) -> dict:
    """Sign the built exe itself and return its signature summary."""
    items = [
        {
            "id": "exe",
            "dest": path.name,
            "src": str(path),
            "stage": "",
            "in_place": True,
        }
    ]
    results = _run_signer(items, stage_dir, label)
    if not results:
        raise SigningError("The signing helper returned no result for the exe.")
    result = _verify_result(
        results[0], allow_self_signed=allow_self_signed, source=str(path)
    )
    return result


def _spec_text(icon: Path | None, include_lhm: bool) -> str:
    datas: list[tuple[str, str]] = [
        (str(PACKAGE / "presets"), "gate_studio/presets"),
        (str(PACKAGE / "static"), "gate_studio/static"),
        (str(SENSOR_SETUP), "tools"),
    ]
    if include_lhm:
        datas.append((str(SENSOR_HELPER), "tools/LibreHardwareMonitor"))
    icon_value = str(icon) if icon is not None else None
    return f'''# -*- mode: python ; coding: utf-8 -*-
import json, os, sys
from pathlib import Path

sys.path.insert(0, {str(BUILD_DIR)!r})
from signed_build import sign_entries

ROOT = Path({str(ROOT)!r})
stage = Path(os.environ["GTS_SIGN_STAGE"])
allow_self_signed = os.environ.get("GTS_ALLOW_SELF_SIGNED") == "1"

a = Analysis(
    [str(ROOT / "run_agent.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas={datas!r},
    hiddenimports={HIDDEN_IMPORTS!r},
    hookspath=[],
    hooksconfig={{}},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
a.binaries, binary_count = sign_entries(a.binaries, stage, "binaries", allow_self_signed)
a.datas, data_count = sign_entries(a.datas, stage, "datas", allow_self_signed)
(stage / "counts.json").write_text(
    json.dumps({{ "binaries": binary_count, "datas": data_count}}), encoding="utf-8"
)

pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="GateThemeStudio",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon={icon_value!r},
)
'''


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build(dist: Path, work: Path) -> int:
    if sys.platform != "win32":
        raise SigningError("Signed Windows builds require Windows.")
    public, allow_self_signed = _signing_mode()
    if not (PACKAGE / "static" / "index.html").exists():
        raise SigningError(
            "The editor bundle is missing. Run `npm install && npm run build` in ui/ first."
        )
    if not SENSOR_SETUP.exists():
        raise SigningError(f"The sensor setup script is missing: {SENSOR_SETUP}")

    dist = dist.resolve()
    work = work.resolve()
    dist.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="gts-signed-", dir=str(work)))
    spec = work / "GateThemeStudio.signed.spec"
    icon = make_icon(BUILD / "app.ico")
    spec.write_text(
        _spec_text(icon, (SENSOR_HELPER / "LibreHardwareMonitor.exe").exists()),
        encoding="utf-8",
    )

    exe = dist / "GateThemeStudio.exe"
    for leftover in (exe, dist / MARKER_NAME, dist / TEST_MARKER_NAME):
        try:
            leftover.unlink(missing_ok=True)
        except OSError:
            pass

    env = os.environ.copy()
    env["GTS_SIGN_STAGE"] = str(stage)
    env["GTS_ALLOW_SELF_SIGNED"] = "1" if allow_self_signed else "0"
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--distpath",
        str(dist),
        "--workpath",
        str(work),
        str(spec),
    ]
    print("Building GateThemeStudio.exe with signed native modules …")
    result = subprocess.run(command, cwd=str(ROOT), env=env)
    if result.returncode != 0:
        print(f"Build failed; staged files and spec kept in {work}")
        return result.returncode
    if not exe.is_file():
        raise SigningError(f"PyInstaller did not produce {exe}")

    outer = sign_in_place(exe, stage, "exe", allow_self_signed)
    try:
        counts = json.loads((stage / "counts.json").read_text(encoding="utf-8"))
        native_files = int(counts.get("binaries") or 0) + int(counts.get("datas") or 0)
    except (OSError, TypeError, ValueError) as exc:
        raise SigningError("The build did not record its native signatures.") from exc
    if native_files < 1:
        raise SigningError("No bundled native files were signed; refusing this build.")

    digest = _sha256(exe)
    (exe.with_name(exe.name + ".sha256")).write_text(
        f"{digest} *dist/{exe.name}\n", encoding="utf-8"
    )
    marker = {
        "fully_signed": True,
        "sha256": digest,
        "size": exe.stat().st_size,
        "signer": outer.get("signer"),
        "issuer": outer.get("issuer"),
        "thumbprint": outer.get("thumbprint"),
        "signed_at": datetime.now(timezone.utc).isoformat(),
        "timestamped": bool(outer.get("timestamped")),
        "native_files": native_files,
        "version": __import__("gate_studio").__version__,
    }
    if public:
        marker_path = dist / MARKER_NAME
        marker_path.write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
        (dist / TEST_MARKER_NAME).unlink(missing_ok=True)
        print(f"SAC-ready marker: {marker_path}")
    else:
        marker["fully_signed"] = False
        marker["sac_ready"] = False
        marker["reason"] = "self-signed test certificate"
        test_path = dist / TEST_MARKER_NAME
        test_path.write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
        (dist / MARKER_NAME).unlink(missing_ok=True)
        print(f"TEST SIGNATURE ONLY (not publishable): {test_path}")

    print(f"Signed exe: {exe}")
    print(f"  size   : {exe.stat().st_size}")
    print(f"  sha256 : {digest}")
    print(f"  signer : {marker['signer']}")
    print(f"  native : {native_files}")
    print(f"  public : {public}")
    shutil.rmtree(stage, ignore_errors=True)
    try:
        spec.unlink(missing_ok=True)
    except OSError:
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a signed GateThemeStudio.exe")
    parser.add_argument("--dist", default=str(DIST), help="output folder")
    parser.add_argument("--work", default=str(BUILD / "signed-work"), help="PyInstaller work folder")
    args = parser.parse_args(argv)
    try:
        return build(Path(args.dist), Path(args.work))
    except SigningError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
