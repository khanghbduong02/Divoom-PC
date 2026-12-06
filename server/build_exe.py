"""Build GateThemeStudio.exe — one file, no Python needed on the user's PC.

    pip install pyinstaller
    python build_exe.py

The executable lands in ``server/dist/GateThemeStudio.exe``. It starts the local
agent, opens the editor, adds itself to the Windows startup list and lives in the
system tray.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PACKAGE = ROOT / "gate_studio"
DIST = ROOT / "dist"
BUILD = ROOT / "build"
TOOLS = ROOT.parent / "tools"
SENSOR_HELPER = TOOLS / "LibreHardwareMonitor"
SENSOR_SETUP = TOOLS / "setup-sensors.ps1"

#: Modules PyInstaller cannot infer from the entry point alone. Shared with the
#: signed build spec so both builds package the same runtime.
HIDDEN_IMPORTS = [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan.on",
    "pystray._win32",
]


def write_checksum(exe: Path) -> Path:
    """Write the publisher-style .sha256 sidecar next to a built exe."""
    digest = hashlib.sha256()
    with exe.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    sidecar = exe.with_name(exe.name + ".sha256")
    # Write bytes so Windows does not turn the line ending into CRLF;
    # sha256sum reads the sidecar literally.
    sidecar.write_bytes(f"{digest.hexdigest()} *dist/{exe.name}\n".encode("utf-8"))
    return sidecar


def make_icon(path: Path) -> Path | None:
    """Render the tray logo to an .ico so the exe has a real icon."""
    try:
        from gate_studio.desktop import tray_image
    except Exception:  # noqa: BLE001 - icon is cosmetic
        return None
    try:
        image = tray_image(256)
        path.parent.mkdir(parents=True, exist_ok=True)
        image.save(path, sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
        return path
    except Exception:  # noqa: BLE001
        return None


def main() -> int:
    if not (PACKAGE / "static" / "index.html").exists():
        print("The editor bundle is missing. Run `npm install && npm run build` in ui/ first.")
        return 1
    if not SENSOR_SETUP.exists():
        print(f"The sensor setup script is missing: {SENSOR_SETUP}")
        return 1

    icon = make_icon(BUILD / "app.ico")
    separator = ";" if os.name == "nt" else ":"

    args = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        "GateThemeStudio",
        "--add-data",
        f"{PACKAGE / 'presets'}{separator}gate_studio/presets",
        "--add-data",
        f"{PACKAGE / 'static'}{separator}gate_studio/static",
        "--add-data",
        f"{SENSOR_SETUP}{separator}tools",
    ]
    for module in HIDDEN_IMPORTS:
        args.extend(["--hidden-import", module])
    if (SENSOR_HELPER / "LibreHardwareMonitor.exe").exists():
        # Bundle it when available so first-run setup works offline.  If this
        # checkout does not have the ignored tools folder, the setup script
        # downloads the official release on the target PC instead.
        args.extend(
            [
                "--add-data",
                f"{SENSOR_HELPER}{separator}tools/LibreHardwareMonitor",
            ]
        )
    if icon is not None:
        args += ["--icon", str(icon)]
    args.append(str(ROOT / "run_agent.py"))

    print("Building GateThemeStudio.exe …")
    result = subprocess.run(args, cwd=ROOT)
    if result.returncode != 0:
        return result.returncode

    produced = DIST / ("GateThemeStudio.exe" if os.name == "nt" else "GateThemeStudio")
    if produced.exists():
        size_mb = produced.stat().st_size / (1024 * 1024)
        sidecar = write_checksum(produced)
        print(f"Done: {produced} ({size_mb:.1f} MB)")
        print(f"Checksum: {sidecar}")
    spec = ROOT / "GateThemeStudio.spec"
    if spec.exists():
        spec.unlink()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
