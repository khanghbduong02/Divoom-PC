# Gate Theme Studio 0.2.51

The live charts are now **the editor's own pixels**, pushed as whole-panel frames, and
the Gate no longer shows its Loading screen.

## What changed

The Gate has no shape widget. Every earlier live chart was therefore text: a gauge was a
marker on its ring, a bar a fill, and a graph a grid of the solid `#` cell (font 80). The
Gate's font has no solid block — all 318 catalogue faces are glyphs — so those cells read
as characters, and a filled area still showed holes. 0.2.50 drew the area; the panel still
looked like a wall of letters.

The new default is **Smooth**: each live panel is rendered by the app exactly as the
preview shows it and sent as one 128x128 JPEG, inline base64, through
`Draw/SendHttpGif` with `PicNum: 1` and a fresh `PicID`. A single frame paints in place.
It is not an animation and not a download, so the Gate does not show Loading, and at the
default three-second cadence a panel reads as a smooth chart that follows the readings.

This was measured on the unit before the change: six numbered frames at three-second
intervals, sent after `Draw/ClearHttpText`, each appeared in turn with no Loading screen.
At one-second cadence the Gate coalesces to the newest frame; at three seconds every frame
painted. That is why the cadence floor is two seconds (`MIN_SMOOTH_REFRESH`) and the
default three (`SMOOTH_SECONDS`).

## Settings

**Settings -> Live charts** now offers three styles:

- **Smooth - full frames** (default): the editor's rendering, pushed in place every 2 s to
  1 minute; a panel whose pixels have not changed is skipped.
- **Text marks**: one fixed plate and the charts as device text. No bandwidth, but the
  charts read as characters.
- **Classic picture**: the editor's shapes baked into a plate that is reloaded on a long
  interval and shows Loading each time.

Every pre-v7 config moves to Smooth at three seconds on first start, including a
classic one whose stored interval is a minute or more. `artwork_refresh` is the frame
cadence in Smooth, still the redraw interval in Classic, and 0 in Text marks. The
cadence counts from the start of a push, so three seconds is three seconds even when the
Gate takes a second to paint; a frame whose pixels did not change is skipped. A clear,
an offline push or a resume forgets the last frame, so the panel is always repainted. The
safety clear against a stray item list runs every five minutes, not every minute.

## Build

- `GateThemeStudio-0.2.51.exe`
- sha256 `40615740b82cdc369c9f77b3a730f826e3a66e43acda912b23954b5b78351a68`
- 337 tests pass; `npx tsc --noEmit` and `npm run build` pass.

## Smart App Control

This build is unsigned. If Smart App Control is on, Windows blocks it and its update: turn
Smart App Control off in Windows Security -> App & browser control, or install a signed
build when one is available. `SIGNING.md` covers the free and paid signing routes.
