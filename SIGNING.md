# Signing Gate Theme Studio for Smart App Control

Windows 11's Smart App Control (SAC) only starts software it can identify. When its cloud
service has no verdict for a file, it falls back to the signature: a file signed by a
certificate from a CA in Microsoft's Trusted Root Program runs, and an unsigned or
invalidly signed file is blocked. There is no per-app allowlist.

Two consequences matter here:

- **A self-signed certificate does not satisfy SAC**, even when it is installed in
  Trusted Root and Trusted Publishers: SAC only counts certificates issued by a CA in
  Microsoft's Trusted Root Program.
- **Every loaded image is checked, not only the exe.** This is a one-file PyInstaller
  bundle; at startup it unpacks and loads native modules (`_imaging.pyd` for Pillow,
  `_psutil_windows.pyd`, `win32api.pyd`, LibreHardwareMonitor's DLLs, …). Each of those
  must carry a trusted signature too, and they can only be signed *before* PyInstaller
  packs them. `build/signed_build.py` does exactly that: it signs copies of every bundled
  `.exe`/`.dll`/`.pyd` that Windows does not already trust, builds the exe from those
  copies, signs the outer exe, timestamps every new signature, and verifies the result.

## Before you start

- Windows with PowerShell 5.1 or later — the signing scripts and `sac-status.ps1` are
  Windows-only.
- The app's own prerequisites: `pip install -r server/requirements.txt`,
  `pip install pyinstaller`, and a built editor bundle (`cd ui && npm install && npm run
  build`). The signed build stops early if `server/gate_studio/static/index.html` is
  missing.
- For a cloud certificate (Certum SimplySign): the vendor's signing app installed, signed
  in and unlocked, because the private key never leaves its hardware.

## If you cannot spend anything

No certificate you can issue yourself satisfies SAC: it only trusts CAs in Microsoft's
Trusted Root Program. Three routes cost nothing — SAC off, a Store-signed MSIX, and a
free certificate through SignPath — and the right one depends on who runs the app.

**1. Turn Smart App Control off — free, immediate, that PC only.** Windows Security →
App & browser control → Smart App Control → **Off**. There is no per-app allowlist, so
this is the only way to run an unsigned build. It is a real security feature: Defender
keeps running, but SAC's app checks stop. Since the April 2026 update, current Windows 11
can switch it back on in the same Settings page; if the *On* switch is greyed out, install
the latest cumulative update (a known October 2026 bug), or on an older build reset the PC.
For a PC you own this is the whole answer, and it is what this development PC is set to
now. The app's Settings panel says the same thing when it sees SAC on and an unsigned
update.

**2. Microsoft Store, MSIX — free account, free signing.** Partner Center no longer
charges a registration fee for individual or company accounts, and the Store re-signs
MSIX packages with a Microsoft certificate after certification, so the package carries a
trusted-CA signature and users get no SmartScreen warning. Microsoft does not exempt the
Store from the SAC signature rule in writing, so check a Store-signed package on a
SAC-on PC before relying on it. What it costs is work, not money: the app has to be packaged
as a full-trust MSIX (`runFullTrust` capability), submitted, and certified (typically 1–3
business days per release). The sensor helper installs a kernel driver outside the
package, which is the kind of thing Store policy reviews closely — check that before
committing to this route. The app also needs adaptation: its updater replaces the exe
next to `sys.executable`, and autostart writes `HKCU\…\Run`; inside an MSIX the install
folder is read-only and startup is declared as a `startupTask`, so the updater and
autostart have to be reworked as well.

**3. SignPath Foundation — free CA signature, for OSI-licensed open source.** The project
has no `LICENSE` file yet, so add an OSI licence (MIT fits) and push it before applying.
Their conditions and the CI requirement are in
[Route D](#route-d--signpath-foundation-free-for-open-source-projects). Two catches for
this app: the one-file bundle's inner `.exe`/`.dll`/`.pyd` must be signed *before*
PyInstaller packs them, so signing has to run inside the CI build, and bundled third-party
binaries that are not System Libraries may not qualify. Their service is free; the cost is
the CI integration.

What is **not** free: Certum Open Source (€49+), Certum Standard (€209+), SSL.com OV
($129+), Azure Artifact Signing ($9.99/month). A self-signed certificate is free and does
not satisfy SAC.

## Which certificate to buy

SAC accepts any certificate issued by a CA in Microsoft's Trusted Root Program. In 2026
the realistic routes for one developer:

| Route | Price | Who can get it | How signing works | Works with this repo |
| --- | --- | --- | --- | --- |
| **Microsoft Store (MSIX)** | **free** (no account fee; Store signs) | anyone worldwide | Store re-signs the package | needs MSIX packaging |
| **SignPath Foundation** | **free** for OSI-licensed OSS | public open-source projects | their service, from CI | not yet — signing must run inside CI |
| **Certum Open Source in the Cloud** | from **€49/yr** (€69 with card and reader) | individuals, public OSS project, non-commercial use only | SimplySign cloud, no card or USB token | yes |
| **Certum Standard Code Signing in the Cloud** | from **€209/yr** | anyone, individual or company | SimplySign cloud | yes |
| **SSL.com OV Code Signing** | **$129/yr** plus a key option (eSigner from $15/mo, or a YubiKey) | anyone, worldwide | eSigner cloud or token | yes — cert lands in CurrentUser\My |
| **Azure Artifact Signing** (formerly Trusted Signing) | **$9.99/mo** Basic, 5,000 signatures | individuals only in the USA and Canada; organizations in the USA, Canada, EU, UK, Australia, New Zealand, Japan, South Korea, Singapore, Switzerland, Norway, Israel | service API (`trusted-signing-cli`), no token, paid Azure subscription | not yet — needs a signer adapter |
| self-signed certificate | free | — | local | test only — SAC always blocks it |

EV certificates no longer skip SmartScreen: Microsoft removed that in 2024, so EV now
builds reputation exactly like OV and costs more. OV (Standard) is enough for both SAC and
the SmartScreen reputation that eventually removes the blue "Windows protected your PC"
box. Prices are the shops' December 2026 figures; check at purchase.

### This repository has no LICENSE yet

Certum's Open Source certificate and SignPath both require an OSI-approved licence and a
public project that shows you as its maintainer. Add a `LICENSE` (MIT fits this project)
and push before applying — it is one of the documents Certum asks for.

## Route A — Certum Open Source (cheapest paid path)

1. Add `LICENSE` (MIT), push it, and make sure the public repository names you as the
   maintainer.
2. Buy the certificate at `shop.certum.eu`:
   - **Open Source Code Signing in the Cloud** (from €49) — no card and no reader. The
     shop sometimes lists it as out of stock; if it is, take the **Open Source set**
     (from €69: the same certificate on a cryptoCertum card and reader) or **Standard
     Code Signing in the Cloud** (from €209, commercial use allowed). All three are
     Certum certificates from a CA in Microsoft's Trusted Root Program.
   Cloud plans carry a monthly signature quota; one full build signs about 132 files, so
   budget for roughly 30–40 builds a month on a 5,000-signature plan.
3. Upload your identity documents and the project URL in the Certum Store, then wait for
   issuance (1–5 business days). The certificate subject becomes
   `Open Source Developer <your name>`.
4. Install **SimplySign Desktop** and the **SimplySign mobile app** (the app supplies the
   access code), sign in, and start the cloud card once. The certificate appears in your
   personal store:

   ```powershell
   Get-ChildItem Cert:\CurrentUser\My -CodeSigningCert | Format-List Subject,Thumbprint,NotAfter
   ```

5. Build and sign from the repository root:

   ```powershell
   $env:SIGN_CERT_PUBLIC = "1"
   $env:SIGN_CERT_SHA1 = "<thumbprint from step 4>"
   python build\signed_build.py
   ```

   Or from an alternative certificate file: `SIGN_PFX_PATH` plus `SIGN_PFX_PASSWORD`
   instead of `SIGN_CERT_SHA1`.

6. Confirm the result:

   ```powershell
   .\build\sac-status.ps1
   ```

   Expect `Signature : Valid`, a Certum issuer, a timestamp, and `SAC-ready marker : yes`.

7. Publish with `python build\publish_release.py`. It re-checks the signature and marker on
   this machine, then uploads `GateThemeStudio.exe`, `GateThemeStudio.exe.sha256` and the
   marker renamed to `sac-ready.json` on the release. The updater refuses a SAC-mode
   update without that asset, so it is not optional. `python build\publish_release.py
   --check` runs the same checks without uploading and prints a JSON verdict.
8. Put the signed build into use: quit the app and replace the exe you launch with this
   one (same filename, same folder), then start it. Other PCs can update through the app
   once the signed release is published. Check the installed copy with
   `.\build\sac-status.ps1 -Path <that exe>`.

## Route B — Standard OV certificates (commercial distribution)

The same steps work with any CA-trusted OV certificate: **Certum Standard in the Cloud**
(from €209/yr) or **SSL.com OV** ($129/yr plus eSigner or a YubiKey). The subject is your
name or company instead of "Open Source Developer". An Open Source certificate is revoked
if it signs commercially distributed software, so use this one if the app ever ships as a
paid product or as part of a paid service. If one CA's cloud product shows *out of stock*
(Certum's did during December 2026), buy the same certificate from another CA — the build
only needs it present in `CurrentUser\My` or as a PFX.

## Route C — Azure Artifact Signing (USA / Canada individuals)

Preferred by Microsoft and the cheapest paid subscription, but individuals outside the USA
and Canada cannot open an account. Organizations can, if based in the USA, Canada, the EU, the
UK, Australia, New Zealand, Japan, South Korea, Singapore, Switzerland, Norway or Israel.

1. A **paid** Azure subscription (free, trial and sponsored subscriptions are refused) →
   register the `Microsoft.CodeSigning` resource provider.
2. Create an **Artifact Signing Account**, complete **Identity Validation** (individual or
   organization; 1–30 business days), then a **Certificate Profile** of type "Public Trust".
3. Sign with `trusted-signing-cli` (or the `TrustedSigning@0` Azure DevOps task):

   ```powershell
   trusted-signing-cli -e https://<region>.codesigning.azure.net `
       -a <account> -c <profile> -d "Gate Theme Studio" <files...>
   ```

4. This repository's signer (`build/sign-batch.ps1`) uses a certificate in the Windows
   certificate store, which this route never issues. Using it means adding an adapter that
   signs the staged inner files through `trusted-signing-cli` before PyInstaller packs
   them, and the outer exe afterwards.

## Route D — SignPath Foundation (free for open-source projects)

Apply at `signpath.org`. The project needs an OSI-approved licence with no commercial
dual-licensing, no proprietary components, a public and actively maintained repository,
and a released build. They also ask for a code-signing policy on the project page with
their exact line — *Free code signing provided by SignPath.io, certificate by SignPath
Foundation* — a privacy policy, MFA for everyone on the team, builds on GitHub-hosted
runners they can trace back to the source, and manual approval for every release. The
certificate names **SignPath Foundation** as the publisher, not you.

Signing runs in their pipeline from a GitHub Action, so the Windows build has to run in CI
and sign the native files *before* PyInstaller packs them; the marker and release assets
then come out of CI rather than a local build.

## What the signed build produces

- `server/dist/GateThemeStudio.exe` — outer exe signed and timestamped
- `server/dist/GateThemeStudio.exe.sha256`
- `server/dist/GateThemeStudio.exe.sac-ready.json` — `fully_signed`, `sha256`, `signer`,
  `issuer`, `thumbprint`, `timestamped`, `native_files`, `version`

The SAC marker is written only when `SIGN_CERT_PUBLIC=1`. A test build with
`SIGN_ALLOW_SELF_SIGNED=1` writes `GateThemeStudio.exe.signed-test.json` instead and can
never be published as SAC-ready.

Bundled third-party binaries that already carry a valid signature (Microsoft's runtime
DLLs, Python's own modules, LibreHardwareMonitor's signed files) keep it. Unsigned ones in
the bundle get this certificate's signature, which is normal for a redistributable app and
does not change their licences; LibreHardwareMonitor is MPL-2.0 and the PawnIO driver is
downloaded at run time, never bundled.

## Checking a build

```powershell
.\build\sac-status.ps1                                  # server\dist\GateThemeStudio.exe
.\build\sac-status.ps1 -Path C:\somewhere\app.exe
```

It prints this PC's SAC state, the exe's signature status, issuer, expiry and timestamp,
and whether a SAC-ready marker sits next to it and matches its hash. It is a readout: the
publisher's gate is `python build\publish_release.py --check`, which also checks the
version, the signer identity and the release notes, and refuses to publish an unsigned
build unless you say so. For an unsigned release (the free, SAC-off distribution) run
`python build\publish_release.py --unsigned`; it publishes the exe and checksum with no
marker, and every user with Smart App Control on will have to turn it off to run the
update. A marker left next to a different build is still refused under `--unsigned`;
delete `server/dist/GateThemeStudio.exe.sac-ready.json` if an old one is in the way. In
the JSON, `publishable` means SAC-ready and `allowed` means the publisher would go ahead
(the unsigned release you asked for); the exit code is 0 when either is true. On a PC
where SAC is on, a blocked start is
listed in Windows Security → Protection history and in the CodeIntegrity event log as
event 3077.

## Troubleshooting

- **`UnknownError`, "terminated in a root certificate which is not trusted"** — you signed
  with a test certificate. Expected for `SIGN_ALLOW_SELF_SIGNED=1`; with a CA certificate
  the same line reads `Valid`.
- **`NotSigned` after a build** — the thumbprint names a different certificate, or the
  certificate has expired. Re-read the thumbprint from step 4.
- **Timestamp failures** — the default timestamp server is
  `http://timestamp.digicert.com` (override with `SIGN_TIMESTAMP_URL`). Signing needs
  outbound HTTP; a proxy can block it.
- **`Set-AuthenticodeSignature` fails with a key-provider error on SimplySign** — sign
  with SignTool instead, which talks to the same virtual card:
  `signtool sign /sha1 <thumbprint> /fd SHA256 /tr http://timestamp.digicert.com /td
  SHA256 <file>`. For a whole build, that means signing the staged files and the outer
  exe by hand; report it if you hit it, because the build would then need a SignTool
  mode.
- **`Valid` signature, still blocked** — the certificate may be revoked. Protection
  history in Windows Security names the reason.
- **The old copy still runs while the new one is blocked** — SAC checks at launch; a
  program started before SAC was turned on keeps running. Update to a signed build.
