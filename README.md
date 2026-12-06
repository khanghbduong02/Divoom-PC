# Gate Theme Studio

A designer-first editor for the **Divoom Times Gate** (5 × 128×128 LCD). Design each
panel visually in the browser; the app keeps the display updated over your LAN.

Local web app: one small Windows app + a browser UI. Same URL works from a phone on the
same Wi-Fi. The editor is served by the app on your PC, not by a hosted dashboard; the
only online piece is the static [download page](https://site-5b02d7b84842479d9d6e7cd6dfc76009.freebuff.page).
The device API is LAN-only (see [`divoom-theme-studio-brief.md`](divoom-theme-studio-brief.md)).

**Status:** milestones M1 (transport proof), M2 (MVP) and the always-on parts of M4
(tray, autostart, automatic re-push, frame skipping) are implemented.

---

## For users (no Python, no terminal)

You need one file: **`GateThemeStudio.exe`**. Download it from the
[public download page](https://site-5b02d7b84842479d9d6e7cd6dfc76009.freebuff.page)
or the [latest GitHub release](https://github.com/khanghbduong02/Divoom-PC/releases/latest/download/GateThemeStudio.exe).
The source checkout and exe build steps are below for development.

1. **Put it anywhere** you like — Desktop, Documents, a folder on `D:`. There is no
   installer and nothing else to download for the app itself; the sensor helper is
   inside the exe.
   The same file works on another Windows PC: Python, the editor, and the sensor
   helper are bundled, so that PC needs no Python or Node installation. The first
   run there offers the one-time sensor setup and downloads PawnIO if it is missing.
2. **Double-click it.** Windows may show a blue *"Windows protected your PC"* box
   because the file is not code-signed: click **More info → Run anyway**. If Windows
   instead says the app can't run and nothing offers *Run anyway*, Smart App Control is
   blocking unsigned software — see [Smart App Control](#smart-app-control) below.
3. On the first run a small window offers to install the CPU temperature helper. Choose
   **Yes** and approve the one Windows administrator prompt. It installs the signed
   PawnIO sensor driver, turns on LibreHardwareMonitor's local sensor server, and starts
   it at every login. You can decline and use **Troubleshooting → Enable CPU temperature**
   later; everything except CPU temperature works either way.
4. The editor opens in your browser and a small icon appears in the notification area
   (bottom-right of the taskbar, possibly behind the `^` arrow).
5. **Connect the display** once:
   - Put the Times Gate on the same Wi-Fi as the PC and leave it powered on.
   - If probing fails, close the Divoom phone app while you set this up — the display can
     be holding its connection. After setup it can stay open.
   - In the editor press **Connect a display**, then **Find displays**, then pick the Gate
     that shows up. If it is not found, type the IP the Divoom app shows and press
     **Probe**.
   - That is permanent — the app reconnects by itself from then on.
6. **Design.** Pick a panel, choose a reading from the metric list and press
   **Add metric**, or **Add text** for a label. Drag things on the panel to move them,
   drag a corner to resize. Drag the dots next to a panel to reorder panels. Colours can
   be picked, typed as a `#RRGGBB` value, or chosen from the recent-colour swatches.
7. **Apply when you like it.** Edits are saved in the editor but do not touch the Gate
   until you press **Apply** in the right panel (that screen only) or **Send all** in the
   top bar (every edited panel). Panels with no layers and the default background are
   left untouched, so they cannot blank screens you have not designed yet. To clear one
   screen, select it and press **Apply** while it is empty. The design already on the Gate
   keeps its sensor readings live. Use **Save theme** in the top bar to keep all five
   panels, or **Save panel** in the inspector to keep one screen, then load either from
   its saved list later. Loading a saved design only changes the editor; press **Apply**
   or **Send all** to send it.

The app **starts with Windows** and keeps the display live. Closing the browser tab does
not stop it. **To reopen the editor later, double-click `GateThemeStudio.exe` again**
(it opens the editor of the copy that is already running), or right-click the tray icon
and choose **Open editor**. To stop it for good, right-click the tray icon and choose
**Quit Gate Theme Studio** (or untick *Start with Windows* in **Settings**).

With the tray icon you can also: open the editor, send immediately, pause/resume all
updates, and open Settings.

**Updating:** the app replaces its own exe and restarts the new version. The updater
that runs is the copy already on that PC, so a copy that cannot replace itself (a
read-only file, a scanner holding it, a folder the account cannot write) cannot install
the fix either. If an update does not take, replace the exe by hand: quit Gate Theme
Studio from the tray icon, download the latest exe from the
[download page](https://site-5b02d7b84842479d9d6e7cd6dfc76009.freebuff.page), and put it
in place of the old file. Builds from v0.2.38 also offer **Settings → Updates → Save the
exe instead**, list a downloaded update they could not install, and show the helper's
last attempt (the same log is in
`%APPDATA%\GateThemeStudio\updates\apply-update.log`). From v0.2.39, a build whose
installed file still cannot be replaced runs the downloaded copy for the session, says
so in Settings with the file to copy where, and retries the copy on the next start.
Builds before v0.2.10 may stop after downloading instead of relaunching; for those,
close the old app and run the downloaded exe once.

**Use it from your phone:** the app listens on your LAN and prints the phone address at
startup; open that address. The same listener lets the Gate fetch the hosted chart plate.
The link contains a key, so treat it like a password. Only do this on a network you trust.

**Where your designs live:** `%APPDATA%\GateThemeStudio` (the exact path is shown in
Settings). Back up that folder to keep your themes; delete it to start clean.

**Uninstalling:** Quit from the tray, untick *Start with Windows*, delete the exe and the
data folder above. If you enabled CPU temperature, also delete
`%LOCALAPPDATA%\GateThemeStudio` and the `LibreHardwareMonitor` task (Task Scheduler →
Task Scheduler Library). The PawnIO driver can be removed from Apps & features if nothing
else uses it.

### Smart App Control

Windows 11's Smart App Control (Windows Security → App & browser control) only runs
software it can identify as safe. Releases are not code-signed yet, so when Smart App
Control is **On** it blocks every new build: Microsoft's cloud has no reputation
for that file and there is no trusted signature to fall back on. A program that ran before
Smart App Control was turned on can keep running, which is why an older copy can still work
while its update cannot start. There is no per-app exclusion list, and a self-signed
certificate does not satisfy it.

To check, open Windows Security → App & browser control → Smart App Control. `On` means
new unsigned builds are blocked; `Evaluation` blocks nothing yet; `Off` does not block.
The registry value
`HKLM\SYSTEM\CurrentControlSet\Control\CI\Policy\VerifiedAndReputablePolicyState` is `1`
when it is on (`0` off, `2` evaluation), and a blocked start is listed in Protection
history and in the CodeIntegrity event log as event 3077.

Nothing has to cost money if the app only runs on PCs you control — the first option
below is free, and it is what this development PC uses. The only free route that can
cover the whole bundle is the Microsoft Store re-signing an MSIX, and it needs the app
repackaged and its updater and autostart reworked. SignPath Foundation is free but may
sign only your own binaries, and only once the exe carries the product metadata it
enforces (this build sets none); it cannot sign the upstream Pillow/psutil/pywin32
modules, so even a signed outer exe would still be blocked by SAC.
[SIGNING.md](SIGNING.md#if-you-cannot-spend-anything) explains both and what a Store
build would have to change.

Options:

- **Turn Smart App Control off** on that PC. This is the only immediate fix if you
  cannot supply a certificate, and it needs no certificate: while it is Off, unsigned
  builds start normally. Recent Windows 11 can turn it back on from the same Settings
  page without reinstalling, and a reset or a reinstall returns the machine to its
  default (On), so check the switch after either.
- **Ship a fully signed build.** Signing only `GateThemeStudio.exe` is not enough: this
  PyInstaller bundle extracts native modules such as `_imaging.pyd` (Pillow),
  `_psutil_windows.pyd`, and `win32api.pyd` at startup, and Smart App Control checks
  every loaded module. Every bundled `.exe`, `.dll`, and `.pyd` needs a valid signature
  from a CA trusted by Windows — Microsoft Artifact Signing, Certum or SSL.com — or the
  app needs to ship as an MSIX package signed by the Microsoft Store. A free SignPath
  Foundation certificate cannot sign the upstream modules, so it does not make this
  one-file bundle SAC-ready. This is also what starts the reputation that
  eventually removes the SmartScreen prompt. **[SIGNING.md](SIGNING.md)** compares the
  routes, their prices and eligibility, the documents each one asks for, and the exact
  commands.

  The build folder has a path for this: `build/signed_build.py` signs every
  bundled `.exe`/`.dll`/`.pyd` that Windows does not already trust (Microsoft and
  Python files with a valid signature keep it), signs the outer exe, timestamps every
  new signature, verifies the result, and writes
  `GateThemeStudio.exe.sac-ready.json`. The marker is bound to the release: the
  updater accepts it only when its SHA matches the release asset's GitHub digest (or
  its published checksum), its version matches the tag, and it records at least one
  signed native file. A one-file exe cannot have its inner files signed after it is
  packed, which is why the order matters. `upx` is disabled so
  compression cannot invalidate a signature. The pipeline below covers the portable
  exe; the Store/MSIX alternative needs separate packaging.

  For a SAC-ready build, a CA-trusted code-signing certificate is required. Put it in
  `CurrentUser\My` and set
  `SIGN_CERT_SHA1` to its thumbprint, or point `SIGN_PFX_PATH` at a PFX with its private
  key and set `SIGN_PFX_PASSWORD`. Then set `SIGN_CERT_PUBLIC=1` and run
  `python build/signed_build.py`. A self-signed certificate only works for testing
  (`SIGN_ALLOW_SELF_SIGNED=1`); that build writes `signed-test.json` and cannot be
  published as SAC-ready. See [Signed Windows builds](#signed-windows-builds-smart-app-control).
- **Run from source** only where the installed Python and native modules are already
  allowed; the packaged app is the supported path.

The updater reads the Smart App Control state before replacing the installed exe. When
it is on, 0.2.42 and later require the `sac-ready.json` release asset; without it, or
without a valid outer signature, the update stops with an explanation and leaves the
working copy in place. Older updaters do not know the marker, but they can install a
fully signed release directly because Windows trusts the new exe. If an older build
already replaced itself and the app no longer starts, turn Smart App Control off, then
run the app (or rename `GateThemeStudio.exe.old` back to `GateThemeStudio.exe`) and
update again. One transition case is safe but manual: a fallback downloaded by an
older build has no sidecar marker, so 0.2.42 recovery under Smart App Control refuses
to copy it even when it is fully signed. It keeps running from the updates folder;
copy it into place yourself after checking its signature in file properties.

---

## For developers

### Requirements

- Windows, macOS or Linux
- Python 3.11+
- Node 20+ — only to build the UI bundle

### Install (once)

```bash
conda create -n divoom-studio python=3.13 -y
conda activate divoom-studio
pip install -r server/requirements.txt

cd ui && npm install && npm run build && cd ..
```

The UI build lands in `server/gate_studio/static/` (gitignored) and is served by the
agent. Rebuild it after any UI change.

### Signed Windows builds (Smart App Control)

How to obtain a certificate — routes, prices, required documents, and what Smart App
Control will and will not accept — is in **[SIGNING.md](SIGNING.md)**. This section is the
build mechanics.

The signed build needs Windows PowerShell, PyInstaller, the built UI bundle, and a
code-signing certificate from a CA in Microsoft's Trusted Root Program. Keep the
certificate's private key private; the password is read from the environment and is
never written by the build.

Certificate already in `CurrentUser\My`:

```powershell
$env:SIGN_CERT_SHA1 = "<thumbprint>"
$env:SIGN_CERT_PUBLIC = "1"
python build/signed_build.py
python build/publish_release.py
```

PFX file instead:

```powershell
$env:SIGN_PFX_PATH = "C:\keys\codesign.pfx"
$env:SIGN_PFX_PASSWORD = "<password>"
$env:SIGN_CERT_PUBLIC = "1"
python build/signed_build.py
python build/publish_release.py
```

`SIGN_CERT_PUBLIC=1` is an explicit statement that the certificate chains to a CA in
Microsoft's Trusted Root Program; the build cannot check that membership offline. With
it set, every signature this build creates must be `Valid`, timestamped, and not
self-signed; already-trusted files keep their existing signature. The build fails if any
check fails, and writes the marker only after they all pass. If the default timestamp
server is unreachable, set `SIGN_TIMESTAMP_URL` to another RFC 3161 server.

For a pipeline test with a temporary self-signed certificate, set
`SIGN_ALLOW_SELF_SIGNED=1` instead. The build produces a signed exe and
`GateThemeStudio.exe.signed-test.json`, never a `sac-ready.json`, and the publisher still
refuses it. Remove the test certificate afterwards.

After any build, `.\build\sac-status.ps1` prints this PC's Smart App Control state, the
exe's signature status, issuer, expiry and timestamp, and whether its `sac-ready.json`
marker is present and matches the file's hash.

`build/publish_release.py` refuses to publish without a matching `sac-ready.json` and
uploads it as the `sac-ready.json` release asset. To publish the unsigned build on
purpose — the free route, where every user turns Smart App Control off — run
`python build/publish_release.py --unsigned`. It uploads the exe and checksum with no
marker, and such a release will not update on a PC where Smart App Control is on.
`ALLOW_UNSIGNED_RELEASE=1` does the same for one command.

The current `server/dist/GateThemeStudio.exe` is unsigned: the gate refuses it unless you
pass `--unsigned`, and a SAC-ready build needs a CA-trusted certificate.

### Run

```bash
cd server
python -m gate_studio
```

It prints the editor URL with a token, opens your browser, starts the update loop and
shows a tray icon. When no device is saved yet it also asks Divoom's discovery service
for Times Gates on this network.

```
Gate Theme Studio
  editor : http://localhost:8765/?token=...
  data   : C:\Users\you\AppData\Roaming\GateThemeStudio
  device : 192.168.68.51:9000 (hw402)
  updates: on, every 2s
```

Flags:

| Flag | Effect |
| --- | --- |
| `--port 8765` | HTTP port |
| `--lan` | also bind `0.0.0.0` so phones can connect |
| `--silent` | no browser window (what Windows autostart uses) |
| `--no-browser` | print the URL but do not open a browser |
| `--no-tray` | run headless (for servers, CI, debugging) |
| `--no-discovery` | skip the startup LAN scan |
| `--data-dir <path>` | use another data folder |
| `--host <addr>` | explicit bind address |

The UI dev server is optional: `cd ui && npm run dev`. Or just rebuild and reload
`http://localhost:8765`.

### Test

```bash
cd server
python -m pytest
```

Covers transport (against a fake gate), renderer geometry, sensor collection, presets,
config migration and the HTTP/WebSocket API. No hardware or elevation needed.

For copy-paste UI, API, exe and real-device checks, see
[`MANUAL_TESTING.md`](MANUAL_TESTING.md).

Quick manual checks:

```bash
# headless API smoke test on another port
cd server
python -m gate_studio --no-tray --no-browser --port 8799 --data-dir ../build/test-data

# in another terminal
curl -H "Authorization: Bearer $(cat build/test-data/token)" http://127.0.0.1:8799/api/health
curl -H "Authorization: Bearer $(cat build/test-data/token)" http://127.0.0.1:8799/api/system
```

### Build the single-file Windows app

```bash
conda activate divoom-studio
pip install -r server/requirements.txt     # installs pyinstaller

cd ui && npm run build && cd ..
cd server
python build_exe.py
```

Output: `server/dist/GateThemeStudio.exe` (one file, ~34 MB, no Python needed on the
target PC). It contains the UI, previews, presets, LibreHardwareMonitor and the sensor
setup script, so the one-time CPU permission prompt works on a clean PC; user data stays
in `%APPDATA%`. If `tools/LibreHardwareMonitor` is present it is bundled for offline
setup; otherwise the setup script downloads the official release on the target PC.
The PawnIO driver is installed with winget, with a verified direct download as fallback.

The packaged build registers itself in `HKCU\...\CurrentVersion\Run` as
`"…\GateThemeStudio.exe" --silent` while *Start with Windows* is on (it is on by
default). A source checkout never edits the registry unless you flip the switch. The
sensor helper is different: it is a separate `LibreHardwareMonitor` task that Windows
starts elevated at login, so the app itself never needs to run as administrator.

Smoke-test the build without touching the registry or the tray:

```bash
cd server
./dist/GateThemeStudio.exe --no-tray --no-browser --port 8799 --data-dir ../build/exe-data
```

Windows Firewall will ask once if you enable phone access. The exe is unsigned, so a
fresh machine shows a SmartScreen prompt.

### First run in 60 seconds (dev)

1. Open the URL the agent printed.
2. Apply a theme from the toolbar — *NVIDIA HUD*, *Minimal Mono* or *Retro Terminal* — to
   all five panels, or start empty.
3. **Connect a display** → **Scan network** (or type the IP) → **Probe ports** → add the
   **LocalToken** if your firmware needs one → **Send test tile**.
4. Tweak and watch the display update itself.

## Editing

- **Panel rail** — the five panels with live thumbnails. Drag the grip dots to reorder
  (works with mouse and touch); any panel can be left empty.
- **Stage** — the real 128×128 geometry, scaled to the window (and to a phone) without
  losing pixel snapping. Drag a layer to move it, drag a corner handle to resize it. Text
  and numbers fill their box unless you untick **Scale text to fit the box**.
- **Layers** — any number per panel; everything may live on one panel. Pick a metric
  from the list and press **Add metric**, or **Add text** for a label, clock or date.
  Reorder, hide or delete from the list. Each metric can be shown as the **value right
  now**, a **progress bar**, or a **line graph** of the past 5 minutes to 3 hours
  (history builds while the app runs).
- **Inspector** — per panel: background colour, image or animated GIF (fit / crop /
  stretch, dim), accent colour, **Theme for this panel only**, **Save panel** /
  **Saved panel designs**, **Pause updates for this screen**, **Remove all layers from
  this panel**. Per layer: metric, widget (big number, bar, gauge dial or line graph), position, size, colour,
  text sizing, decimals, unit, gauge min/max, alignment. In native mode a GIF
  background is baked as its first frame: an animated plate plus native text is the
  combination that leaves the Gate on Loading. Video is not accepted directly; convert
  a short clip to GIF first. The PC must stay on because the Gate fetches the plate
  over your LAN.
- **Toolbar** — choose a built-in or saved theme and press **Apply**; **Save theme** keeps
  the current five-panel draft for reuse; **Send all** forces an immediate update of the
  edited panels and skips empty ones; **Help** has the end-user guide; **Settings** controls
  updates, Divoom-app hand-off, autostart and whether temperatures read
  **°C or °F** (all panels); **Troubleshooting** shows the last device reply verbatim.

Edits autosave to `config.json` as a draft; the display keeps the last applied design.
The update loop keeps that applied design live, so sensor values follow the PC. Draft
changes reach the display only through **Apply** (one panel) or **Send all**.

By default (**Settings → Live charts → Smooth**) every live panel is sent as one
whole-frame picture: the editor's own rendering of that panel — labels, gauge rings, bar
fills, the graph's line and fill, the numbers themselves — encoded as JPEG and pushed
inline with `Draw/SendHttpGif` (`PicNum: 1`). A single frame paints in place: the Gate
downloads nothing, shows no Loading screen and starts no animation, so the panel looks
exactly like the preview. Frames go out every three seconds by default (2 s to 1 minute in
Settings; `MIN_SMOOTH_REFRESH` is the 2 s floor and `SMOOTH_SECONDS` the 3 s default) and a
panel whose pixels have not changed is skipped. **Apply** renders a change at once.

**Settings → Live charts → Text marks** installs one plate carrying only the charts'
tracks — labels, a gauge's ring, a bar's outline, a graph's track and a temperature's
degree unit — and moves every number, temperature, clock and chart mark as native text
items with `NewFlag: 0`, so nothing reloads and the panel never shows Loading. It costs no
bandwidth, but the device font has no solid block (all 318 catalogue faces are glyphs), so
a chart drawn from cells always reads as characters: a gauge marker on its ring, a bar's
fill, and the graph as nine rows of solid cells — one text item per row, a ten-by-nine grid
filled from the series down to the baseline. The item list is capped at nine rows per chart
because the Gate stops answering and reboots once a panel's list passes about thirty entries
(an earlier build sent 33 and 39 and it did); the stats panel's 18 rows, values, gauge
markers and throwaway first item come to 27.

**Settings → Live charts → Classic picture** bakes the editor's exact line, sweep and fill
into the plate and reloads that picture on the interval picked in Settings (15 s, 30 s, 1,
2 or 5 minutes; `CHART_PLATE_SECONDS` is the 60 s default). Each reload shows the Gate's
Loading screen for a moment, which is why it is not the default: 15 s keeps the line closest
to the readings at four short Loading screens a minute. An animated plate plus native text
is the combination that makes the Gate sit on Loading, so the plate is always still. The
first install and each Apply can show Loading once while the Gate downloads the plate in
the text and classic styles. The old whole-panel GIF path (`Device/PlayGif`) replaced the
picture on every push and is not used. If the Gate cannot fetch the plate, its device reply
is shown in Troubleshooting and the Gate may sit on Loading until it can reach this PC; the
app keeps its native layout rather than pushing frames, so the readings stay live without a
repaint. In the text style the plate is never redrawn on a timer, so it is installed on
Apply and re-installed only when the Gate fetches it again (after a reboot) or when a paused
panel is resumed; that is what keeps Loading away. `/api/diagnostics` reports
`native.marks`, `native.fetches`, `native.last_fetch` and `native.awaiting_fetch`, so a
successful item-list reply is not mistaken for a plate the Gate actually loaded. Nothing in
the local API returns the current pixels — `Device/GetScreenSnapshot` answers like an
unknown command on this firmware and no path on port 9000 serves a preview — so to see what
a panel really looks like, photograph the Gate or screenshot the Divoom app.
Temperatures keep a real **°C** or **°F**: the degree and unit are part of the plate.
Changing the unit in Settings reinstalls only the temperature panels once.

When the app or the Gate restarts, **Settings → Restore my panels after the Gate
restarts** clears screens the Divoom app changed while the PC was off and re-installs
the saved design. A Divoom-app pause is not treated as permanent; manual pauses stay
until you resume them. The local API cannot store a custom screen in the Gate's own
flash, so this re-push is the persistence mechanism. If the PC and Gate are both off,
there is no PC data to render; the device shows its last content until the app starts
and reconnects.

### When the Divoom app changes a screen

Leave the phone app open. Every few seconds the agent reads the Divoom-app layout from
Divoom's cloud. If the phone app puts a face on a screen, that screen gets a **paused**
badge and stops receiving frames, so the two apps cannot overwrite each other. Press
**Resume** in the inspector to hand it back, or **Apply** to take it back immediately;
**Send all** resumes every screen. **Pause updates for this screen** does the same
without waiting for the phone app.

No Divoom account is needed. The local API cannot read pixels or the current face back,
so this uses the app-side cloud state; changes another program makes only through the
local API are not visible unless that program signals the pause endpoint
(`POST /api/panels/<0-4>/pause` with the editor token). If the cloud is unreachable the
watch reports that and normal sending continues; paused screens stay paused until you
resume them. The watch and check interval are in **Settings → Other apps**.

## Metrics

| Metric | Source |
| --- | --- |
| CPU %, RAM %, disk %, network up/down | psutil |
| GPU % / temp / VRAM / fan | NVML (`nvidia-ml-py`) for NVIDIA; LibreHardwareMonitor for AMD and Intel |
| CPU temp | LibreHardwareMonitor's local web server, if it is running |

Metrics the machine cannot supply render as `--`, never as a wrong number. The same
placeholder is used when the PC itself is going away: a normal shutdown, restart,
sign-out or sleep makes the agent send one last update per panel first (numbers
`--`, bars, gauges and graphs empty; a text-only panel needs no picture reload), so
the Gate cannot keep showing the last readings as if it were still connected. Quitting the app does the same. A hard power
cut, a force-killed app or a lost network link cannot be announced — only a running
agent can update the device — so the last picture stays until the PC comes back. Windows has
no unprivileged CPU-temperature API, so CPU temperature needs **LibreHardwareMonitor**
running as administrator with its local web server on (Options → Remote Web Server →
Run). The agent reads `http://127.0.0.1:8085/data.json` every two seconds. LibreHardwareMonitor
0.9.5+ also needs its signed **PawnIO** driver; older releases still expose WMI and are
read that way.

Troubleshooting → **Enable CPU temperature** does that setup once: it installs PawnIO
(through winget), turns the web server on, and registers LibreHardwareMonitor as an
elevated logon task, so it starts hidden at every login. Windows shows one administrator
prompt the first time. Without it everything else keeps working, and Troubleshooting
explains the missing reading with a download link. NVIDIA GPU readings come from NVML and
need no helper; AMD and Intel GPU readings use the same LibreHardwareMonitor helper.

Temperatures are stored in Celsius and drawn in the unit chosen in Settings. A line
graph follows one metric over the selected window (5 min–3 h) and marks the newest
sample; the rendering keeps a gap where a reading was unavailable. On the Gate the smooth frame carries exactly this rendering, so the line, its fill and
its gaps are the editor's own. In **Text marks** the graph becomes a ten-by-nine filled
area over the plate's track — each item one row of solid cells, filled from the series down
to the baseline — so it reads as a chart but not as a smooth line, and a long outage leaves
a column-wide hole all the way down. In **Classic picture** the plate is that same
rendering, redrawn on the interval picked in Settings (1 minute by default), so the line
and its gaps match the editor exactly.

## Phone access

The agent listens on `0.0.0.0` by default and prints `http://<pc-ip>:8765/?token=...`.
The token guards the API, media and the preview socket; the static page itself is public.
The Gate uses the same listener to fetch the hosted chart plate.

## Data

One folder (override with `--data-dir` or `GATE_STUDIO_DATA_DIR`):

```
%APPDATA%\GateThemeStudio\      (macOS: ~/Library/Application Support/GateThemeStudio)
├── config.json                 device + settings + current theme (+ schema version)
├── saved.json                  named full-theme and single-panel saves
├── token                       generated on first run
├── agent.log                   log of the last runs
└── media/                      uploaded background images
```

## How it works

```
Browser UI (React)  ──HTTP/WS──▶  Agent (FastAPI)  ──HTTP──▶  Times Gate
                                      ▲
                              update loop (2 s)
```

- **Rendering is server-side**: every pixel is drawn with Pillow. By default each live
  panel is pushed as one whole-panel frame — that rendering, JPEG, inline base64 — through
  `Draw/SendHttpGif` with `PicNum: 1` and a fresh `PicID`, every few seconds; the Gate
  paints a single frame in place with no download and no Loading screen. The two other
  styles install a still plate as a GIF the Gate fetches: in **Text marks** the plate
  carries only the charts' tracks and every number, temperature, clock and chart mark
  travels as a native text item (`Draw/SendHttpItemList`, `NewFlag: 0`), which costs no
  bandwidth but reads as characters because the device font has no solid block; in
  **Classic picture** the plate carries the editor's own shapes and is reloaded on the
  interval picked in Settings (15 s to 5 minutes), showing Loading each time. An animated
  plate plus native text is the unsupported combination that can leave the panel on
  Loading. If the Gate cannot fetch the plate, the failure is reported and the Gate may sit
  on Loading until it can reach this PC. The diagnostics endpoint reports the native fetch
  count and any panel still awaiting one.
- **Two hardware revisions**: `POST http://<ip>/post` (HW 400) or
  `POST http://<ip>:9000/divoom_api` (HW 402). The wizard probes both.
- **LocalToken** is injected into every request body when set.
- **PicIDs** (frame mode only) restart after `Draw/ResetHttpGifId`, sent at startup and
  again after 80 successful frame uploads. The device starts showing "Loading" again
  after roughly 100 uploads in one sequence; 80 stays safely below that without the old
  32-frame reset, which made the loading screen flash far too often.
- **Frames are single pictures, painted in place.** `Draw/SendHttpGif` with `PicNum: 1`,
  the JPEG inline as base64, and a `PicID` that is reset with `Draw/ResetHttpGifId` and
  then counted 1, 2, 3…: one frame, no animation and no fetch, so the panel keeps showing
  its reading while the new frame paints. `Draw/ClearHttpText` goes out before the first
  frame of a panel (and again every five minutes) so no leftover item list draws over it.
- **In the text and classic styles the plate is one still GIF**, installed on Apply. It is
  built from the current readings, served from `/media/` and installed with
  `Draw/SendHttpItemList` (`NewFlag: 1`, `BackgroudGif`). In **Text marks** the plate
  carries only the charts' tracks, the item list carries the values and the marks, and
  `NewFlag: 0` updates those without touching the background. In **Classic picture** the
  shapes are pixels in the plate, so it is redrawn on the interval picked in Settings
  (`CHART_PLATE_SECONDS` is the 60 s default) and each redraw makes the Gate fetch a new
  picture. The old `Device/PlayGif` per-push path is not used: each new picture reload
  showed Loading. An animated plate plus native text is also not used: that combination
  can leave the panel on Loading.
- **Artwork is sent only when it changes**: a plate is installed on Apply, on the first
  install, and when its slow redraw is due, not on every sensor update; identical plates
  are skipped. A classic chart plate waits for a few real samples first, so a blank graph
  is not installed and then replaced. If the Gate fetches the installed plate again
  later, as after a reboot, that is treated as a possible lost item layout: the panel is
  re-installed once, with a backoff that doubles after each recovery.
- **Panel addressing**: frames carry a length-5 `LcdArray` mask; single-panel commands
  use `LcdIndex`.
- **Always-on loop**: a background thread reads fresh sensor values, updates native text
  items and retries after a device error; it backs off rather than dying. It only rebuilds
  a plate when explicitly due.
- **Offline signal**: Windows' shutdown, sleep and sign-out notifications (plus a tray or
  headless quit) make the agent send one last offline update per panel, with every metric
  at `--` or zero, and hold the push loop long enough that a final live reading cannot
  overwrite it. The hold is re-checked after the push lock, so an update that was already
  waiting cannot undo the offline frame. A redrawn frame goes first; its numbers are also
  sent as text items afterwards, so a device that keeps its item layer cannot draw the old
  readings over the offline picture. The next live push installs the native artwork again.
  A panel with charts needs this full repaint, so the final offline update can show Loading
  once; a text-only panel is blanked without reloading its picture.
- **Single instance**: launching the exe again detects the running agent and just opens
  the editor instead of starting a second copy.
- **Autostart** is a per-user `Run` entry, so no admin rights are involved.

Key files:

```
server/gate_studio/
├── __main__.py       startup: single instance, HTTP thread, tray, autostart
├── api.py            REST + WebSocket + update scheduler
├── auth.py           bearer token gate
├── config.py         %APPDATA% storage, config.json, migration, media/
├── desktop.py        tray icon + start-with-Windows helpers
├── session.py        Windows shutdown / sleep / sign-out hook
├── models.py         theme / panel / layer / device schema
├── presets.py        preset loader + presets/*.json
├── library.py        named user saves (saved.json)
├── device/           transport, error taxonomy, discovery
├── render/           font, widgets, backgrounds, renderer
└── sensors/          psutil collector, NVML + LibreHardwareMonitor
server/build_exe.py   one-file PyInstaller build
server/run_agent.py   entry point used by the packaged app
ui/src/               React editor
```

## Device wizard errors

The three failure modes are reported separately, because each has a different fix:

| Kind | Meaning | Fix |
| --- | --- | --- |
| `refused` | Host reachable, port closed | Try the other port (80 = HW 400, 9000 = HW 402) |
| `timeout` | No reply | Wrong IP, other network, device asleep, or it never got internet after boot |
| `token` | Device answered, rejected the call | Add/correct the LocalToken |

A CPU temperature stuck at `--` is not a display problem: open Troubleshooting and press
**Enable CPU temperature**, then approve the single Windows prompt. It installs
LibreHardwareMonitor's PawnIO driver, enables its local sensor server and starts it at
every login. Troubleshooting shows whether a sensor source was found.

Whatever the device replied is shown verbatim in the wizard and in **Troubleshooting**.

## Not in this milestone

- Direct video backgrounds (convert video to GIF first), panorama across five panels,
  thermometer, undo/redo, per-panel copy (M3)
- Theme export/import UI, "hand back to Divoom face" (M4 remainder)
- Divoom account import of gallery backgrounds, multiple devices, Docker image (M5)

Also deliberately absent: any elevation prompt (temps degrade instead), and any cloud
component — a hosted page cannot reach a LAN device.
