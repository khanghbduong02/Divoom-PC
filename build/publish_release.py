"""Publish server/dist/GateThemeStudio.exe as a GitHub release.

The token comes from GH_TOKEN in the environment and is never printed.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = "khanghbduong02/Divoom-PC"
ROOT = Path(__file__).resolve().parent
SERVER = ROOT.parent / "server"
sys.path.insert(0, str(SERVER))

from gate_studio import __version__ as VERSION  # noqa: E402

TAG = f"v{VERSION}"
EXE = SERVER / "dist" / "GateThemeStudio.exe"
NOTES = ROOT / f"release-notes-{VERSION}.md"


def release_name() -> str:
    """The release title, taken from the notes' heading."""
    try:
        first = NOTES.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return TAG
    return first.removeprefix("# ").strip() or TAG


def api(url: str, data: bytes | None = None, method: str = "GET", content_type: str = "application/json"):
    token = os.environ["GH_TOKEN"]
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("User-Agent", "GateThemeStudio-publisher")
    if data is not None:
        request.add_header("Content-Type", content_type)
        request.add_header("Content-Length", str(len(data)))
    try:
        with urllib.request.urlopen(request, timeout=300) as reply:
            return reply.status, json.loads(reply.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise SystemExit(f"GitHub returned HTTP {exc.code} for {url}: {detail}") from exc


def upload(upload_url: str, name: str, payload: bytes) -> dict:
    url = upload_url.replace("{?name,label}", "?name=" + urllib.parse.quote(name))
    status, body = api(url, payload, method="POST", content_type="application/octet-stream")
    if status not in (200, 201):
        raise SystemExit(f"upload of {name} returned HTTP {status}: {body}")
    return body


def _ps_quote(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def signature_facts(path: Path) -> dict[str, object]:
    """Read the exe's Authenticode status independently of its marker."""
    command = (
        f"$s = Get-AuthenticodeSignature -LiteralPath {_ps_quote(path)}; "
        "@{status=[string]$s.Status; "
        "signer=[string]$s.SignerCertificate.Subject; "
        "issuer=[string]$s.SignerCertificate.Issuer; "
        "timestamped=[bool]$s.TimeStamperCertificate} | ConvertTo-Json -Compress"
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
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"could not verify the exe's signature: {exc}") from exc
    if result.returncode != 0:
        raise SystemExit(
            "could not verify the exe's signature: "
            + (result.stderr or "PowerShell failed").strip()[-1000:]
        )
    try:
        facts = json.loads(result.stdout or "{}")
    except ValueError as exc:
        raise SystemExit("could not read the exe's signature status") from exc
    if not isinstance(facts, dict):
        raise SystemExit("could not read the exe's signature status")
    return facts


def _marker_path(exe: Path) -> Path:
    return exe.with_name(exe.name + ".sac-ready.json")


def validate_build(
    exe: Path | None = None, *, strict: bool = True, allow_unsigned: bool | None = None
) -> tuple[dict[str, object], bytes | None]:
    """Check an exe and its SAC marker. The one owner of these rules.

    Returns ``(summary, marker_bytes)``. With ``strict`` a refusal raises
    ``SystemExit`` with the publisher's message; otherwise the summary carries
    ``publishable`` and ``reason`` for ``--check``.
    """
    if exe is None:
        exe = EXE
    if not exe.is_file():
        raise SystemExit(f"missing build: {exe}")
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    facts = signature_facts(exe)
    marker_path = _marker_path(exe)
    summary: dict[str, object] = {
        "exe": str(exe),
        "sha256": digest,
        "version": VERSION,
        "fully_signed": None,
        "native_files": None,
        "signature": facts,
        "publishable": False,
        "allowed": False,
        "reason": None,
    }

    def refuse(reason: str) -> tuple[dict[str, object], None]:
        summary["reason"] = reason
        if strict:
            raise SystemExit(reason)
        return summary, None

    if allow_unsigned is None:
        allow_unsigned = os.environ.get("ALLOW_UNSIGNED_RELEASE") == "1"

    if not marker_path.is_file():
        if allow_unsigned:
            # The publish path would proceed without a marker; --check must
            # report the same verdict, not a failure.
            summary["allowed"] = True
            summary["reason"] = "no marker; unsigned release was requested"
            return summary, None
        return refuse(
            f"missing signed-build marker: {marker_path}\n"
            "Build with build/signed_build.py and a public CA code-signing "
            "certificate first. Set ALLOW_UNSIGNED_RELEASE=1 only for a "
            "deliberate unsigned release."
        )
    try:
        raw = marker_path.read_bytes()
        marker = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        return refuse(f"invalid signed-build marker: {marker_path}: {exc}")
    if not isinstance(marker, dict) or marker.get("fully_signed") is not True:
        return refuse(f"signed-build marker is not fully signed: {marker_path}")
    summary["fully_signed"] = True
    if str(marker.get("sha256") or "").lower() != digest:
        return refuse(f"signed-build marker does not match the exe: {marker_path}")
    if str(marker.get("version") or "") != VERSION:
        return refuse(
            f"signed-build marker is for version {marker.get('version')!r}, "
            f"not {VERSION}: {marker_path}"
        )
    native_files = marker.get("native_files")
    if type(native_files) is not int or native_files <= 0:
        return refuse(f"signed-build marker has no signed native files: {marker_path}")
    summary["native_files"] = native_files

    # Do not trust the marker alone: check the exe on this machine too. This
    # catches a marker copied from another build and a self-signed test build.
    signer = str(facts.get("signer") or "")
    issuer = str(facts.get("issuer") or "")
    if str(facts.get("status") or "") != "Valid":
        return refuse(f"the exe is not validly signed: {exe} ({facts.get('status')})")
    if not signer or signer == issuer:
        return refuse(f"the exe is signed by a self-signed certificate: {exe}")
    if not facts.get("timestamped"):
        return refuse(f"the exe signature has no timestamp: {exe}")
    if str(marker.get("signer") or "") != signer:
        return refuse(f"the marker names a different signer than the exe: {marker_path}")
    summary["publishable"] = True
    return summary, raw


USAGE = "usage: publish_release.py [--unsigned] [--check [exe]]"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    allow_unsigned = os.environ.get("ALLOW_UNSIGNED_RELEASE") == "1"
    if "--unsigned" in argv:
        # Deliberate unsigned release: same gate as the environment variable,
        # spelled in the command so it is visible in the shell history.
        argv = [value for value in argv if value != "--unsigned"]
        allow_unsigned = True
    if argv and argv[0] == "--check":
        if len(argv) > 2:
            print(USAGE, file=sys.stderr)
            return 2
        exe = Path(argv[1]) if len(argv) > 1 else EXE
        if not exe.is_file():
            print(
                json.dumps(
                    {
                        "exe": str(exe),
                        "sha256": None,
                        "version": VERSION,
                        "fully_signed": None,
                        "native_files": None,
                        "signature": None,
                        "publishable": False,
                        "allowed": False,
                        "reason": f"missing build: {exe}",
                    },
                    indent=2,
                )
            )
            return 1
        summary, _marker = validate_build(
            exe, strict=False, allow_unsigned=allow_unsigned
        )
        if not NOTES.is_file():
            # Publishing would stop here whatever the marker says.
            summary["publishable"] = False
            summary["allowed"] = False
            summary["reason"] = f"missing release notes for {VERSION}: {NOTES}"
        print(json.dumps(summary, indent=2))
        return 0 if (summary.get("publishable") or summary.get("allowed")) else 1

    if argv:
        # A typo must never fall through to a real upload.
        print(f"unknown argument: {' '.join(argv)}\n{USAGE}", file=sys.stderr)
        return 2

    summary, marker = validate_build(EXE, strict=True, allow_unsigned=allow_unsigned)
    digest = str(summary["sha256"])
    checksum = f"{digest} *dist/GateThemeStudio.exe\n".encode()
    try:
        notes = NOTES.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(
            f"missing release notes for {VERSION}: {NOTES} ({exc})"
        ) from exc

    status, release = api(
        f"https://api.github.com/repos/{REPO}/releases",
        json.dumps(
            {
                "tag_name": TAG,
                "target_commitish": "main",
                "name": release_name(),
                "body": notes,
                # Upload every asset while the release is a private draft, so
                # /releases/latest never exposes a release missing its marker.
                "draft": True,
                "prerelease": False,
            }
        ).encode(),
        method="POST",
    )
    if status != 201:
        raise SystemExit(f"release creation returned HTTP {status}")
    print(f"release {release['tag_name']} created: {release['html_url']}")

    upload_url = release["upload_url"]
    assets = [
        ("GateThemeStudio.exe", EXE.read_bytes()),
        ("GateThemeStudio.exe.sha256", checksum),
    ]
    if marker is not None:
        assets.append(("sac-ready.json", marker))
    for name, payload in assets:
        body = upload(upload_url, name, payload)
        print(f"uploaded {body['name']} ({body['size']} bytes, digest {body.get('digest')})")

    status, published = api(
        f"https://api.github.com/repos/{REPO}/releases/{release['id']}",
        json.dumps({"draft": False, "prerelease": False}).encode(),
        method="PATCH",
    )
    if status != 200:
        raise SystemExit(f"publishing the draft returned HTTP {status}: {published}")
    print("published:", published.get("html_url"))

    status, latest = api(f"https://api.github.com/repos/{REPO}/releases/latest")
    print("latest:", latest.get("tag_name"), "assets:", [a["name"] for a in latest.get("assets", [])])
    return 0


if __name__ == "__main__":
    sys.exit(main())
