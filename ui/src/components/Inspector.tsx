import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import type {
  Align,
  Layer,
  MetricKey,
  Panel,
  PausedPanel,
  PresetMeta,
  SavedItem,
  Widget,
} from "../types";
import { METRICS, PANEL_SIZE, isTemperatureMetric, metricMeta } from "../types";
import { mediaUrl } from "../api";
import { SendIcon } from "./icons";

/** A dial needs a square box, so thin number/bar layers are grown to fit one. */
function boxForGauge(layer: Layer): Pick<Layer, "x" | "y" | "w" | "h"> {
  const side = Math.min(64, Math.max(40, Math.round(Math.max(layer.w, layer.h) * 0.8)));
  const centreX = layer.x + layer.w / 2;
  const centreY = layer.y + layer.h / 2;
  const x = Math.round(Math.min(PANEL_SIZE - side, Math.max(0, centreX - side / 2)));
  const y = Math.round(Math.min(PANEL_SIZE - side, Math.max(0, centreY - side / 2)));
  return { x, y, w: side, h: side };
}

interface Props {
  panel: Panel;
  panelIndex: number;
  layer: Layer | null;
  presets: PresetMeta[];
  savedPanels: SavedItem[];
  uploading: boolean;
  importingPanel: boolean;
  applying: boolean;
  pausedPanel: PausedPanel | null;
  temperatureUnit: "c" | "f";
  recentColors: string[];
  onColorUsed: (color: string) => void;
  onLayer: (patch: Partial<Layer>) => void;
  onPanel: (patch: Partial<Panel>) => void;
  onBackground: (patch: Partial<Panel["background"]>) => void;
  onUpload: (file: File) => void;
  onApplyPanelPreset: (presetId: string) => void;
  onSavedPanel: (savedId: string) => void;
  onExportPanel: (savedId: string) => void;
  onImportPanel: (file: File) => void;
  onSavePanel: () => void;
  onApplyPanel: () => void;
  onPausePanel: () => void;
  onResumePanel: () => void;
  onClearLayers: () => void;
}

function normalizeHex(input: string): string | null {
  const raw = input.trim().replace(/^#/, "");
  if (/^[0-9a-f]{3}$/i.test(raw)) {
    return `#${raw
      .split("")
      .map((char) => char + char)
      .join("")}`.toUpperCase();
  }
  if (/^[0-9a-f]{6}$/i.test(raw)) {
    return `#${raw.toUpperCase()}`;
  }
  return null;
}

function ColorField({
  label,
  value,
  recent,
  onChange,
  onRemember,
}: {
  label: string;
  value: string;
  recent: string[];
  onChange: (color: string) => void;
  onRemember: (color: string) => void;
}) {
  const [text, setText] = useState(value);
  const [invalid, setInvalid] = useState(false);

  useEffect(() => {
    setText(value);
    setInvalid(false);
  }, [value]);

  const commit = () => {
    const normalized = normalizeHex(text);
    if (!normalized) {
      setInvalid(true);
      return;
    }
    if (normalized !== value) onChange(normalized);
    onRemember(normalized);
    setText(normalized);
    setInvalid(false);
  };

  const pick = (color: string) => {
    const normalized = normalizeHex(color) ?? color.toUpperCase();
    onChange(normalized);
    onRemember(normalized);
  };

  return (
    <div className="field color-field-row">
      <span className="field-label">{label}</span>
      <div className="color-control">
        <input
          type="color"
          value={normalizeHex(value) ?? "#000000"}
          onChange={(event) => pick(event.target.value)}
        />
        <input
          className={`hex-input${invalid ? " is-invalid" : ""}`}
          value={text}
          spellCheck={false}
          aria-label={`${label} hex colour`}
          aria-invalid={invalid}
          onChange={(event) => {
            setText(event.target.value);
            setInvalid(false);
          }}
          onBlur={commit}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              commit();
              event.currentTarget.blur();
            }
          }}
        />
        {recent.length > 0 && (
          <div className="recent-colors" aria-label="Recent colours">
            <span className="recent-label">Recent</span>
            {recent.map((color) => (
              <button
                key={color}
                type="button"
                className={`color-swatch${color === value ? " is-current" : ""}`}
                style={{ background: color }}
                title={color}
                aria-label={`Use ${color}`}
                onClick={() => pick(color)}
              />
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="field">
      <span className="field-label">{label}</span>
      {children}
    </label>
  );
}

function NumberInput({
  value,
  min,
  max,
  step,
  onChange,
}: {
  value: number;
  min?: number;
  max?: number;
  step?: number;
  onChange: (value: number) => void;
}) {
  return (
    <input
      type="number"
      value={value}
      min={min}
      max={max}
      step={step}
      onChange={(event) => onChange(Number(event.target.value))}
    />
  );
}

export default function Inspector({
  panel,
  panelIndex,
  layer,
  presets,
  savedPanels,
  uploading,
  importingPanel,
  applying,
  pausedPanel,
  temperatureUnit,
  recentColors,
  onColorUsed,
  onLayer,
  onPanel,
  onBackground,
  onUpload,
  onApplyPanelPreset,
  onSavedPanel,
  onExportPanel,
  onImportPanel,
  onSavePanel,
  onApplyPanel,
  onPausePanel,
  onResumePanel,
  onClearLayers,
}: Props) {
  const [themeChoice, setThemeChoice] = useState("");
  const [savedPanelChoice, setSavedPanelChoice] = useState("");
  const background = panel.background;
  const showsValue = layer !== null && (layer.kind === "text" || layer.widget === "number");
  const temperature =
    layer !== null && layer.kind === "metric" && isTemperatureMetric(layer.metric);
  const historyOptions = [5, 10, 15, 30, 60, 120, 180];

  return (
    <div className="inspector">
      <section className="field-group">
        <div className="inspector-heading">
          <h2 className="section-title">Panel {panelIndex + 1}</h2>
          <div className="inspector-actions">
            <button
              type="button"
              className="button-small"
              title={`Save panel ${panelIndex + 1} for reuse`}
              onClick={onSavePanel}
            >
              Save panel
            </button>
            <button
              type="button"
              className="button-primary button-small"
              disabled={applying}
              title={`Send only panel ${panelIndex + 1} to the display`}
              onClick={onApplyPanel}
            >
              <SendIcon />
              {applying ? "Applying…" : "Apply"}
            </button>
          </div>
        </div>
        <p className="hint">
          Changes stay in the editor. <strong>Apply</strong> sends this panel only;{" "}
          <strong>Send all</strong> sends edited panels and leaves empty panels alone.
          Applying a paused screen takes it back.
        </p>

        {pausedPanel ? (
          <div className="pause-banner" role="status">
            <div>
              <strong>Updates paused</strong>
              <p>
                {pausedPanel.reason ||
                  "This screen belongs to another app right now. Gate Theme Studio will not overwrite it."}
              </p>
            </div>
            <button type="button" className="button-small" onClick={onResumePanel}>
              Resume
            </button>
          </div>
        ) : (
          <button type="button" className="button-quiet pause-link" onClick={onPausePanel}>
            Pause updates for this screen
          </button>
        )}

        <h2 className="section-title">Panel appearance</h2>

        <Field label="Background">
          <select
            value={background.kind}
            onChange={(event) =>
              onBackground({ kind: event.target.value as Panel["background"]["kind"] })
            }
          >
            <option value="color">Solid colour</option>
            <option value="image">Picture</option>
          </select>
        </Field>

        <ColorField
          label="Colour"
          value={background.color}
          recent={recentColors}
          onChange={(color) => onBackground({ color })}
          onRemember={onColorUsed}
        />

        {background.kind === "image" && (
          <>
            <Field label="Fit">
              <select
                value={background.fit}
                onChange={(event) =>
                  onBackground({ fit: event.target.value as Panel["background"]["fit"] })
                }
              >
                <option value="crop">Fill the panel</option>
                <option value="fit">Fit inside</option>
                <option value="stretch">Stretch</option>
              </select>
            </Field>
            <Field label="Darken">
              <NumberInput
                value={background.dim}
                min={0}
                max={100}
                onChange={(dim) => onBackground({ dim })}
              />
            </Field>
            <div className="picture-row">
              {background.image ? (
                <img className="picture-thumb" src={mediaUrl(background.image)} alt="" />
              ) : (
                <span className="picture-thumb picture-empty">None</span>
              )}
              <div className="picture-actions">
                <label className="file-button">
                  {uploading ? "Uploading…" : "Choose picture"}
                  <input
                    type="file"
                    accept="image/png,image/jpeg,image/gif,image/webp,image/bmp"
                    disabled={uploading}
                    onChange={(event) => {
                      const file = event.target.files?.[0];
                      if (file) onUpload(file);
                      event.target.value = "";
                    }}
                  />
                </label>
                {background.image && (
                  <button type="button" className="button-small" onClick={() => onBackground({ image: null })}>
                    Remove
                  </button>
                )}
              </div>
            </div>
          </>
        )}

        <ColorField
          label="Accent"
          value={panel.accent}
          recent={recentColors}
          onChange={(accent) => onPanel({ accent })}
          onRemember={onColorUsed}
        />

        <div className="subgroup">
          <span className="subgroup-title">Theme for this panel only</span>
          <div className="theme-row">
            <select value={themeChoice} onChange={(event) => setThemeChoice(event.target.value)}>
              <option value="">Choose a theme…</option>
              {presets.map((preset) => (
                <option key={preset.id} value={preset.id}>
                  {preset.name}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="button-small"
              disabled={!themeChoice}
              onClick={() => onApplyPanelPreset(themeChoice)}
            >
              Use theme
            </button>
          </div>
          <p className="hint">
            Replaces this panel in the editor. Press <strong>Apply</strong> above to send it;
            other panels stay as they are.
          </p>
        </div>

        <div className="subgroup">
          <span className="subgroup-title">Saved panel designs</span>
          {savedPanels.length > 0 ? (
            <div className="theme-row">
              <select
                value={savedPanelChoice}
                aria-label="Saved panel design"
                onChange={(event) => setSavedPanelChoice(event.target.value)}
              >
                <option value="">Choose a saved panel…</option>
                {savedPanels.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="button-small"
                disabled={!savedPanelChoice}
                onClick={() => {
                  onSavedPanel(savedPanelChoice);
                  setSavedPanelChoice("");
                }}
              >
                Use
              </button>
            </div>
          ) : (
            <p className="hint">
              Save this panel with <strong>Save panel</strong> above, then reuse it on any screen.
            </p>
          )}
          <div className="saved-panel-actions">
            <button
              type="button"
              className="button-small"
              disabled={!savedPanelChoice}
              title="Download the selected saved panel as a file"
              onClick={() => onExportPanel(savedPanelChoice)}
            >
              Export
            </button>
            <label className="file-button">
              {importingPanel ? "Importing…" : "Import"}
              <input
                type="file"
                accept="application/json,.json"
                disabled={importingPanel}
                onChange={(event) => {
                  const file = event.target.files?.[0];
                  if (file) onImportPanel(file);
                  event.target.value = "";
                }}
              />
            </label>
          </div>
          <p className="hint">
            Export the selected saved panel to share it. An import adds a new saved panel without
            replacing an existing one.
          </p>
        </div>

        <button
          type="button"
          className="button-small danger-ghost"
          disabled={panel.layers.length === 0}
          onClick={onClearLayers}
        >
          Remove all layers from this panel
        </button>
      </section>

      {layer ? (
        <section className="field-group">
          <h2 className="section-title">{layer.kind === "metric" ? "Sensor layer" : "Text layer"}</h2>

          {layer.kind === "metric" ? (
            <>
              <Field label="Shows">
                <select
                  value={layer.metric}
                  onChange={(event) => {
                    const metric = event.target.value as MetricKey;
                    const meta = metricMeta(metric);
                    onLayer({
                      metric,
                      unit: meta.unit,
                      min_value: meta.min,
                      max_value: meta.max,
                      decimals: meta.decimals,
                    });
                  }}
                >
                  {METRICS.map((metric) => (
                    <option key={metric.key} value={metric.key}>
                      {metric.label}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label="Style">
                <select
                  value={layer.widget}
                  onChange={(event) => {
                    const widget = event.target.value as Widget;
                    // A 7 px-high bar leaves no room for a dial, so give the
                    // layer a usable square instead of silently drawing nothing.
                    if (widget === "gauge" && Math.min(layer.w, layer.h) < 32) {
                      onLayer({ widget, ...boxForGauge(layer) });
                    } else {
                      onLayer({ widget });
                    }
                  }}
                >
                  <option value="number">Value right now</option>
                  <option value="bar">Progress bar</option>
                  <option value="gauge">Gauge dial</option>
                  <option value="line">Line graph (history)</option>
                </select>
              </Field>
              {layer.widget === "gauge" && (
                <p className="hint">
                  The dial fills between Minimum and Maximum and shows the value in the
                  middle. Thin layers are grown to a square when you pick a gauge. The value
                  updates with every reading; the dial itself is baked into the panel image,
                  so its fill redraws on the artwork interval in Settings (or when you press
                  Apply).
                </p>
              )}
              {layer.widget === "line" && (
                <>
                  <Field label="History window">
                    <select
                      value={layer.history_minutes}
                      onChange={(event) =>
                        onLayer({ history_minutes: Number(event.target.value) })
                      }
                    >
                      {!historyOptions.includes(layer.history_minutes) && (
                        <option value={layer.history_minutes}>
                          Past {layer.history_minutes} minutes
                        </option>
                      )}
                      {historyOptions.map((minutes) => (
                        <option key={minutes} value={minutes}>
                          {minutes === 60
                            ? "Past hour"
                            : minutes > 60
                              ? `Past ${minutes / 60} hours`
                              : `Past ${minutes} minutes`}
                        </option>
                      ))}
                    </select>
                  </Field>
                  <p className="hint">
                    The graph fills up while the app runs, so it starts empty after a restart.
                  </p>
                </>
              )}
            </>
          ) : (
            <>
              <Field label="Shows">
                <select
                  value={layer.source}
                  onChange={(event) => onLayer({ source: event.target.value as Layer["source"] })}
                >
                  <option value="static">Fixed text</option>
                  <option value="clock">Time</option>
                  <option value="date">Date</option>
                </select>
              </Field>
              {layer.source === "static" && (
                <Field label="Text">
                  <input
                    type="text"
                    value={layer.text}
                    onChange={(event) => onLayer({ text: event.target.value })}
                  />
                </Field>
              )}
            </>
          )}

          <div className="field-grid">
            <Field label="Left">
              <NumberInput value={layer.x} onChange={(x) => onLayer({ x })} />
            </Field>
            <Field label="Top">
              <NumberInput value={layer.y} onChange={(y) => onLayer({ y })} />
            </Field>
            <Field label="Width">
              <NumberInput value={layer.w} min={1} onChange={(w) => onLayer({ w })} />
            </Field>
            <Field label="Height">
              <NumberInput value={layer.h} min={1} onChange={(h) => onLayer({ h })} />
            </Field>
          </div>

          <Field label="Align">
            <select
              value={layer.align}
              onChange={(event) => onLayer({ align: event.target.value as Align })}
            >
              <option value="left">Left</option>
              <option value="center">Centre</option>
              <option value="right">Right</option>
            </select>
          </Field>

          <ColorField
            label="Colour"
            value={layer.color}
            recent={recentColors}
            onChange={(color) => onLayer({ color })}
            onRemember={onColorUsed}
          />

          {layer.kind === "metric" && layer.widget !== "number" && (
            <ColorField
              label={
                layer.widget === "line"
                  ? "Graph background"
                  : layer.widget === "gauge"
                    ? "Gauge track"
                    : "Bar track"
              }
              value={layer.track_color}
              recent={recentColors}
              onChange={(track_color) => onLayer({ track_color })}
              onRemember={onColorUsed}
            />
          )}

          {(layer.kind === "text" || layer.widget === "number") && (
            <>
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={layer.auto_scale}
                  onChange={(event) => onLayer({ auto_scale: event.target.checked })}
                />
                <span>Scale text to fit the box</span>
              </label>
              <p className="hint">
                {layer.auto_scale
                  ? "Drag the corner handles on the panel to make the text bigger or smaller."
                  : "Text keeps its size. Tick the box above to resize it by dragging."}
              </p>
            </>
          )}

          <div className="field-grid">
            {!layer.auto_scale && showsValue && (
              <Field label="Text size">
                <NumberInput
                  value={layer.scale}
                  min={1}
                  max={8}
                  onChange={(scale) => onLayer({ scale })}
                />
              </Field>
            )}
            {showsValue && (
              <>
                <Field label="Decimals">
                  <NumberInput
                    value={layer.decimals}
                    min={0}
                    max={3}
                    onChange={(decimals) => onLayer({ decimals })}
                  />
                </Field>
                <Field label="Unit">
                  {temperature ? (
                    <span className="static-value">
                      {temperatureUnit === "f" ? "°F" : "°C"}
                      <em>from Settings</em>
                    </span>
                  ) : (
                    <input
                      type="text"
                      value={layer.unit}
                      onChange={(event) => onLayer({ unit: event.target.value })}
                    />
                  )}
                </Field>
              </>
            )}
            {layer.kind === "metric" && (
              <>
                <Field label={temperature ? "Minimum (°C)" : "Minimum"}>
                  <NumberInput value={layer.min_value} onChange={(min_value) => onLayer({ min_value })} />
                </Field>
                <Field label={temperature ? "Maximum (°C)" : "Maximum"}>
                  <NumberInput value={layer.max_value} onChange={(max_value) => onLayer({ max_value })} />
                </Field>
              </>
            )}
          </div>
        </section>
      ) : (
        <p className="empty-hint">
          Select a layer on the panel or in the list to change its contents.
        </p>
      )}
    </div>
  );
}
