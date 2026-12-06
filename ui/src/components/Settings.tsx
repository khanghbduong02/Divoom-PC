import { useEffect, useState } from "react";
import { api } from "../api";
import type {
  Settings as SettingsModel,
  SystemInfo,
  UpdateInfo,
  UpdateStatus,
} from "../types";

//: Seconds offered for a live frame push.  The Gate needs about a second and a
//: half to paint one, so the list starts at the 2 s floor the server accepts.
const FRAME_REFRESH_OPTIONS = [2, 3, 5, 10, 15, 30, 60];

//: Seconds offered for a classic plate redraw.  Every redraw shows Loading, so
//: the list starts at the 15 s floor the server accepts.
const CLASSIC_REFRESH_OPTIONS = [15, 30, 60, 120, 300];

type ChartMode = "smooth" | "text" | "classic";

function chartModeOf(settings: SettingsModel): ChartMode {
  if (settings.smooth_live) return "smooth";
  return settings.live_marks ? "text" : "classic";
}

function chartModePatch(mode: string, settings: SettingsModel): Partial<SettingsModel> {
  if (mode === "text") {
    return { smooth_live: false, live_marks: true };
  }
  if (mode === "classic") {
    return {
      smooth_live: false,
      live_marks: false,
      artwork_refresh: Math.max(15, settings.artwork_refresh),
    };
  }
  // Coming from a classic plate the stored interval is a minute or more, which
  // would look static; three seconds is the default frame cadence.
  return { smooth_live: true, live_marks: false, artwork_refresh: 3 };
}

function chartRefreshLabel(seconds: number): string {
  if (seconds % 60 === 0) {
    return seconds === 60 ? "1 minute" : `${seconds / 60} minutes`;
  }
  return `${seconds} seconds`;
}

interface Props {
  open: boolean;
  onClose: () => void;
}

function when(timestamp: number | null): string {
  if (!timestamp) return "not yet";
  const seconds = Math.max(0, Math.round(Date.now() / 1000 - timestamp));
  if (seconds < 5) return "just now";
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`;
  return new Date(timestamp * 1000).toLocaleTimeString();
}

export default function Settings({ open, onClose }: Props) {
  const [settings, setSettings] = useState<SettingsModel | null>(null);
  const [system, setSystem] = useState<SystemInfo | null>(null);
  const [interval, setIntervalText] = useState("2");
  const [watchInterval, setWatchInterval] = useState("5");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [update, setUpdate] = useState<UpdateInfo | null>(null);
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const [installingUpdate, setInstallingUpdate] = useState(false);
  const [updateError, setUpdateError] = useState<string | null>(null);
  const [updateStatus, setUpdateStatus] = useState<UpdateStatus | null>(null);
  const [manualPath, setManualPath] = useState<string | null>(null);
  const [savingUpdate, setSavingUpdate] = useState(false);

  const loadUpdateStatus = async () => {
    try {
      setUpdateStatus(await api.updateStatus());
    } catch {
      // The log is a diagnostic; never let it hide the update controls.
    }
  };

  const checkForUpdate = async () => {
    setCheckingUpdate(true);
    setUpdateError(null);
    try {
      setUpdate(await api.checkUpdate());
      void loadUpdateStatus();
    } catch (caught) {
      setUpdate(null);
      setUpdateError(caught instanceof Error ? caught.message : String(caught));
      void loadUpdateStatus();
    } finally {
      setCheckingUpdate(false);
    }
  };

  const saveUpdateForManualInstall = async () => {
    setSavingUpdate(true);
    setUpdateError(null);
    setManualPath(null);
    try {
      const saved = await api.downloadUpdate();
      setManualPath(saved.path);
    } catch (caught) {
      setUpdateError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setSavingUpdate(false);
    }
  };

  const installUpdate = async () => {
    setInstallingUpdate(true);
    setUpdateError(null);
    setNote("Downloading the update…");
    try {
      await api.installUpdate();
      setNote("Restarting Gate Theme Studio…");
      // The app exits to let the helper replace the exe, so this page loses
      // its server for a few seconds.  Wait for the new version to answer and
      // then reload, instead of leaving the user on a dead page.
      const version = update?.latest_version ?? null;
      const deadline = Date.now() + 120_000;
      while (Date.now() < deadline) {
        await new Promise((resolve) => window.setTimeout(resolve, 1000));
        try {
          const health = await api.health();
          if (health.ok && (!version || health.version === version)) {
            window.location.reload();
            return;
          }
        } catch {
          // the old process is exiting or the new one has not bound the port yet
        }
      }
      setNote(
        "The update was installed, but the editor did not reconnect. Start Gate Theme Studio again from the Start menu or its shortcut.",
      );
      setInstallingUpdate(false);
    } catch (caught) {
      setUpdateError(caught instanceof Error ? caught.message : String(caught));
      setInstallingUpdate(false);
      void loadUpdateStatus();
    }
  };

  useEffect(() => {
    if (!open) return;
    void (async () => {
      try {
        const [config, info] = await Promise.all([api.getConfig(), api.getSystem()]);
        setSettings(config.settings);
        setIntervalText(String(config.settings.push_interval));
        setWatchInterval(String(config.settings.external_check_interval));
        setSystem(info);
        setError(null);
        setNote(null);
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : String(caught));
      }
    })();
    setManualPath(null);
    void checkForUpdate();
  }, [open]);

  if (!open) {
    return null;
  }

  const save = async (patch: Partial<SettingsModel>, message?: string) => {
    if (!settings) return;
    setBusy(true);
    setError(null);
    try {
      const reply = await api.putSettings(patch);
      setSettings(reply.settings);
      setSystem(await api.getSystem());
      setNote(
        message ??
          (reply.restart_required
            ? "Restart Gate Theme Studio for this network change to take effect."
            : null),
      );
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  };

  const toggleAutostart = async (enabled: boolean) => {
    setBusy(true);
    setError(null);
    try {
      const reply = await api.setAutostart(enabled);
      setSettings((current) => (current ? { ...current, autostart: reply.autostart } : current));
      setSystem(await api.getSystem());
      setNote(reply.autostart ? "Starts automatically next time you sign in to Windows." : "No longer starting with Windows.");
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught));
    } finally {
      setBusy(false);
    }
  };

  const chartMode = settings ? chartModeOf(settings) : "smooth";
  const refreshOptions =
    chartMode === "smooth" ? FRAME_REFRESH_OPTIONS : CLASSIC_REFRESH_OPTIONS;

  return (
    <div className="overlay" onClick={onClose}>
      <div className="modal" role="dialog" aria-modal="true" aria-label="Settings" onClick={(event) => event.stopPropagation()}>
        <div className="modal-head">
          <div>
            <h2>Settings</h2>
            <p className="hint">These apply to the background app, not just this page.</p>
          </div>
          <button type="button" className="button-quiet" onClick={onClose}>
            Close
          </button>
        </div>

        {!settings ? (
          <p className="hint" style={{ paddingTop: 16 }}>
            {error ?? "Loading…"}
          </p>
        ) : (
          <div className="steps">
            <section className="step">
              <h3>Keep the display updated</h3>
              <label className="check-row">
                <input
                  type="checkbox"
                  checked={settings.auto_push}
                  disabled={busy}
                  onChange={(event) => void save({ auto_push: event.target.checked })}
                />
                <span>
                  Keep readings live on the display
                  <em>
                    Sensor values update in the design already applied. Layout and colour changes
                    wait for <strong>Apply</strong> or <strong>Send all</strong>. Turning this off
                    freezes the readings already on the Gate.
                  </em>
                </span>
              </label>
              <div className="inline-row">
                <label htmlFor="push-interval">Update readings every</label>
                <input
                  id="push-interval"
                  type="number"
                  min={2}
                  max={60}
                  step={0.5}
                  value={interval}
                  disabled={busy || !settings.auto_push}
                  onChange={(event) => setIntervalText(event.target.value)}
                  onBlur={() => {
                    const value = Number(interval);
                    if (!Number.isFinite(value)) {
                      setIntervalText(String(settings.push_interval));
                      return;
                    }
                    const clamped = Math.min(60, Math.max(2, value));
                    setIntervalText(String(clamped));
                    if (clamped !== settings.push_interval) {
                      void save({ push_interval: clamped });
                    }
                  }}
                />
                <span className="hint">seconds</span>
              </div>
              <div className="inline-row">
                <label htmlFor="chart-mode">Live charts</label>
                <select
                  id="chart-mode"
                  value={chartMode}
                  disabled={busy}
                  onChange={(event) =>
                    void save(chartModePatch(event.target.value, settings))
                  }
                >
                  <option value="smooth">Smooth — full frames</option>
                  <option value="text">Text marks</option>
                  <option value="classic">Classic picture</option>
                </select>
              </div>
              {chartMode !== "text" && (
                <div className="inline-row">
                  <label htmlFor="chart-refresh">
                    {chartMode === "smooth"
                      ? "New frame every"
                      : "Redraw the picture every"}
                  </label>
                  <select
                    id="chart-refresh"
                    value={settings.artwork_refresh}
                    disabled={busy}
                    onChange={(event) =>
                      void save({ artwork_refresh: Number(event.target.value) })
                    }
                  >
                    {!refreshOptions.includes(settings.artwork_refresh) && (
                      <option value={settings.artwork_refresh}>
                        {chartRefreshLabel(settings.artwork_refresh)}
                      </option>
                    )}
                    {refreshOptions.map((seconds) => (
                      <option key={seconds} value={seconds}>
                        {chartRefreshLabel(seconds)}
                      </option>
                    ))}
                  </select>
                </div>
              )}
              <p className="hint">
                <strong>Smooth</strong> pushes the editor&apos;s own rendering as one
                128×128 frame every few seconds. A single frame paints in place on the
                Gate, so the graphs, gauges and numbers are the editor&apos;s pixels and
                the panel never shows its Loading screen. <strong>Text marks</strong>{" "}
                keeps one picture and moves the charts as device text — no bandwidth, but
                the device font has no solid block, so a graph reads as characters.{" "}
                <strong>Classic picture</strong> reloads a hosted picture on the picked
                interval and shows Loading each time. Press <strong>Apply</strong> after a
                layout, colour or background change.
              </p>
            </section>

            <section className="step">
              <h3>Other apps</h3>
              <label className="check-row">
                <input
                  type="checkbox"
                  checked={settings.restore_on_start}
                  disabled={busy}
                  onChange={(event) =>
                    void save({ restore_on_start: event.target.checked })
                  }
                />
                <span>
                  Restore my panels after the Gate restarts
                  <em>
                    When the app or the Gate starts again, take back screens the Divoom
                    app changed while the PC was off. Manual pauses stay paused.
                  </em>
                </span>
              </label>
              <label className="check-row">
                <input
                  type="checkbox"
                  checked={settings.external_watch}
                  disabled={busy}
                  onChange={(event) => void save({ external_watch: event.target.checked })}
                />
                <span>
                  Pause screens changed by the Divoom app
                  <em>
                    Checks Divoom's cloud for the phone app's screen layout. When a screen changes,
                    Gate Theme Studio stops updating that screen until you resume it.
                  </em>
                </span>
              </label>
              <div className="inline-row">
                <label htmlFor="watch-interval">Check every</label>
                <input
                  id="watch-interval"
                  type="number"
                  min={2}
                  max={60}
                  step={1}
                  value={watchInterval}
                  disabled={busy || !settings.external_watch}
                  onChange={(event) => setWatchInterval(event.target.value)}
                  onBlur={() => {
                    const value = Number(watchInterval);
                    if (!Number.isFinite(value)) {
                      setWatchInterval(String(settings.external_check_interval));
                      return;
                    }
                    const clamped = Math.min(60, Math.max(2, value));
                    setWatchInterval(String(clamped));
                    if (clamped !== settings.external_check_interval) {
                      void save({ external_check_interval: clamped });
                    }
                  }}
                />
                <span className="hint">seconds</span>
              </div>
              {system?.external_watch && (
                <p className="hint">
                  {system.external_watch.enabled
                    ? system.external_watch.ok
                      ? `Watching Divoom's cloud — last checked ${when(
                          system.external_watch.last_checked,
                        )}.`
                      : `Watch unavailable: ${
                          system.external_watch.message ?? "not checked yet"
                        }. Screens are not paused automatically until it reconnects.`
                    : "The Divoom-app watch is off; use Pause on a panel to hand it over manually."}
                </p>
              )}
            </section>

            <section className="step">
              <h3>Temperatures</h3>
              <div className="inline-row">
                <label htmlFor="temp-unit">Show temperatures in</label>
                <select
                  id="temp-unit"
                  value={settings.temperature_unit}
                  disabled={busy}
                  onChange={(event) =>
                    void save({ temperature_unit: event.target.value as "c" | "f" })
                  }
                >
                  <option value="c">Celsius (°C)</option>
                  <option value="f">Fahrenheit (°F)</option>
                </select>
              </div>
              <p className="hint">Applies to every CPU and GPU temperature on all panels.</p>
            </section>

            <section className="step">
              <h3>Start with Windows</h3>
              <label className="check-row">
                <input
                  type="checkbox"
                  checked={system?.autostart ?? settings.autostart}
                  disabled={busy || system?.autostart_supported === false}
                  onChange={(event) => void toggleAutostart(event.target.checked)}
                />
                <span>
                  Run Gate Theme Studio when I sign in
                  <em>
                    {system?.autostart_supported === false
                      ? "Available in the Windows build only."
                      : "New installs start with this on. It starts hidden in the system tray and keeps the display live."}
                  </em>
                </span>
              </label>
            </section>


            <section className="step">
              <h3>Updates</h3>
              {checkingUpdate ? (
                <p className="hint">Checking for updates…</p>
              ) : updateError ? (
                <p className="hint is-error">{updateError}</p>
              ) : update ? (
                <p className="hint">
                  {update.available
                    ? `Version ${update.latest_version} is available. You are running ${update.current_version}.`
                    : `You are running the latest version (${update.current_version}).`}
                </p>
              ) : (
                <p className="hint">Update status has not been checked yet.</p>
              )}
              {updateStatus?.smart_app_control === "on" && update?.available &&
                (update.sac_ready ? (
                  <p className="hint settings-note">
                    This update is fully signed for Smart App Control, including the
                    native modules bundled inside the exe.
                  </p>
                ) : (
                  <p className="hint settings-note is-error">
                    Windows Smart App Control is on and this update is unsigned, so
                    Windows will stop it before it starts. There is no per-app allowlist:
                    turn Smart App Control off in Windows Security → App &amp; browser
                    control, or install a fully signed build. Recent Windows 11 can switch
                    it back on in the same Windows Security page.
                  </p>
                ))}
              <div className="inline-row">
                <button
                  type="button"
                  className="button-small"
                  disabled={checkingUpdate || installingUpdate}
                  onClick={() => void checkForUpdate()}
                >
                  Check again
                </button>
                {update?.available && (
                  <button
                    type="button"
                    className="button-primary button-small"
                    disabled={installingUpdate || !update.can_install}
                    onClick={() => void installUpdate()}
                  >
                    {installingUpdate ? "Updating…" : "Update & restart"}
                  </button>
                )}
                {update?.available && update.install_supported && (
                  <button
                    type="button"
                    className="button-small"
                    disabled={savingUpdate || installingUpdate}
                    onClick={() => void saveUpdateForManualInstall()}
                  >
                    {savingUpdate ? "Saving…" : "Save the exe instead"}
                  </button>
                )}
              </div>
              {manualPath && (
                <p className="hint">
                  Saved to <code>{manualPath}</code>. Quit Gate Theme Studio from the tray
                  icon, put this file where the old exe is (replace it), then run it. Your
                  panels and settings stay where they are.
                </p>
              )}
              {updateStatus?.install_pending && (
                <p className="hint is-error">
                  This session runs the downloaded copy of{" "}
                  {updateStatus.install_pending.version}, because the installed file could
                  not be replaced.{" "}
                  {updateStatus.install_pending.source ? (
                    <>
                      Copy <code>{updateStatus.install_pending.source}</code> over{" "}
                      <code>{updateStatus.install_pending.target}</code>
                    </>
                  ) : (
                    <>
                      Replace <code>{updateStatus.install_pending.target}</code>
                    </>
                  )}{" "}
                  and restart. The old version stays installed until then.
                </p>
              )}
              {updateStatus?.pending && !updateStatus.install_pending && (
                <p className="hint is-error">
                  Version {updateStatus.pending.version} was downloaded but the installed
                  copy could not be replaced. Use “Save the exe instead”, or quit and run{" "}
                  <code>{updateStatus.pending.path}</code>.
                </p>
              )}
              {updateStatus && updateStatus.log.length > 0 && (
                <details className="update-log">
                  <summary>Last update attempt</summary>
                  <pre>{updateStatus.log.slice(-12).join("\n")}</pre>
                </details>
              )}
              {update && !update.install_supported && (
                <p className="hint">
                  In-app updates are available in the downloadable Windows app. This source
                  checkout can still check the latest version.
                </p>
              )}
            </section>

            <section className="step">
              <h3>About</h3>
              <dl className="facts">
                <dt>Version</dt>
                <dd>{system?.version ?? "—"}</dd>
                <dt>Last update</dt>
                <dd>{when(system?.last_push_at ?? null)}</dd>
                <dt>Running as</dt>
                <dd>{system?.frozen ? "Installed app" : "Source checkout"}</dd>
                <dt>Data folder</dt>
                <dd>
                  <code>{system?.data_dir ?? "—"}</code>
                </dd>
              </dl>
            </section>
          </div>
        )}

        {note && <p className="hint settings-note">{note}</p>}
        {error && <p className="hint settings-note is-error">{error}</p>}
        <p className="modal-footnote">
          Closing this browser tab does not stop the updates — the app keeps running in the
          notification area. Quit it from the tray icon when you want it to stop.
        </p>
      </div>
    </div>
  );
}
