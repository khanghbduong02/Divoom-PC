import { useCallback, useEffect, useRef, useState } from "react";
import { ApiFailure, api, wsUrl } from "./api";
import type {
  DeviceSummary,
  Layer,
  MetricKey,
  Panel,
  PausedPanel,
  PresetMeta,
  SavedLibrary,
  SensorValues,
  Theme,
  WireStatus,
} from "./types";
import { METRICS, PANEL_SIZE, formatMetricValue, layerLabel, metricMeta, totalSentBytes } from "./types";
import Toolbar from "./components/Toolbar";
import PanelRail from "./components/PanelRail";
import Stage from "./components/Stage";
import LayerList from "./components/LayerList";
import Inspector from "./components/Inspector";
import DeviceWizard from "./components/DeviceWizard";
import Diagnostics from "./components/Diagnostics";
import Settings from "./components/Settings";
import Help from "./components/Help";
import SaveDialog from "./components/SaveDialog";

type SaveState = "idle" | "saving" | "saved" | "error";

type SaveTarget =
  | { kind: "theme"; defaultName: string }
  | { kind: "panel"; panel: number; defaultName: string };

interface Notice {
  tone: "ok" | "error" | "info";
  text: string;
  hint?: string | null;
  raw?: string | null;
}

function newId(): string {
  return Math.random().toString(16).slice(2, 10);
}

function saveName(value: string): string {
  return value.trim().slice(0, 80);
}

function clampFree(value: number): number {
  return Math.max(-PANEL_SIZE, Math.min(PANEL_SIZE * 2, Math.round(value)));
}

/** Pasted or duplicated layers stay on the 128 px canvas, nudged 4 px along. */
function offsetInside(layer: Layer): { x: number; y: number } {
  return {
    x: Math.max(0, Math.min(PANEL_SIZE - layer.w, layer.x + 4)),
    y: Math.max(0, Math.min(PANEL_SIZE - layer.h, layer.y + 4)),
  };
}

function makeMetricLayer(metric: MetricKey, stacked: number): Layer {
  const meta = metricMeta(metric);
  return {
    id: newId(),
    kind: "metric",
    metric,
    widget: "number",
    history_minutes: 10,
    text: "",
    source: "static",
    x: 6,
    y: Math.min(88, 8 + stacked * 22),
    w: 116,
    h: 40,
    color: "#FFFFFF",
    track_color: "#2A2A2A",
    scale: 8,
    auto_scale: true,
    decimals: meta.decimals,
    unit: meta.unit,
    min_value: meta.min,
    max_value: meta.max,
    align: "center",
    visible: true,
  };
}

function makeTextLayer(stacked: number): Layer {
  return {
    id: newId(),
    kind: "text",
    metric: "cpu_percent",
    widget: "number",
    history_minutes: 10,
    text: "LABEL",
    source: "static",
    x: 6,
    y: Math.min(104, 8 + stacked * 22),
    w: 116,
    h: 14,
    color: "#FFFFFF",
    track_color: "#2A2A2A",
    scale: 8,
    auto_scale: true,
    decimals: 0,
    unit: "",
    min_value: 0,
    max_value: 100,
    align: "left",
    visible: true,
  };
}

const RECENT_COLORS_KEY = "gate-studio.recent-colors";
const HISTORY_LIMIT = 120;
const COALESCE_WINDOW = 900;

function loadRecentColors(): string[] {
  try {
    const stored: unknown = JSON.parse(window.localStorage.getItem(RECENT_COLORS_KEY) ?? "[]");
    if (Array.isArray(stored)) {
      return stored
        .filter((color): color is string => typeof color === "string" && /^#[0-9a-f]{6}$/i.test(color))
        .slice(0, 8);
    }
  } catch {
    // private mode or a corrupt value: start empty
  }
  return [];
}

function noticeFrom(error: unknown): Notice {
  if (error instanceof ApiFailure) {
    return { tone: "error", text: error.message, hint: error.hint, raw: error.raw };
  }
  return { tone: "error", text: error instanceof Error ? error.message : String(error) };
}

export default function App() {
  const [theme, setTheme] = useState<Theme | null>(null);
  const [presets, setPresets] = useState<PresetMeta[]>([]);
  const [library, setLibrary] = useState<SavedLibrary>({ themes: [], panels: [] });
  const [saveTarget, setSaveTarget] = useState<SaveTarget | null>(null);
  const [savingDesign, setSavingDesign] = useState(false);
  const [device, setDevice] = useState<DeviceSummary | null>(null);
  const [previews, setPreviews] = useState<string[]>([]);
  const [sensors, setSensors] = useState<SensorValues>({});
  const [selectedPanel, setSelectedPanel] = useState(0);
  const [selectedLayerId, setSelectedLayerId] = useState<string | null>(null);
  const [applyingPanel, setApplyingPanel] = useState(false);
  const [pausedPanels, setPausedPanels] = useState<PausedPanel[]>([]);
  const [recentColors, setRecentColors] = useState<string[]>(loadRecentColors);
  const [wire, setWire] = useState<WireStatus>("connecting");
  const [saveState, setSaveState] = useState<SaveState>("idle");
  const [sending, setSending] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [importingPanel, setImportingPanel] = useState(false);
  const [wizardOpen, setWizardOpen] = useState(false);
  const [diagnosticsOpen, setDiagnosticsOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [helpOpen, setHelpOpen] = useState(false);
  const [stageScale, setStageScale] = useState(4);
  const [temperatureUnit, setTemperatureUnit] = useState<"c" | "f">("c");
  const [notice, setNotice] = useState<Notice | null>(null);
  const [bootError, setBootError] = useState<string | null>(null);

  const socketRef = useRef<WebSocket | null>(null);
  const skipFirstSave = useRef(true);
  const editorRef = useRef<HTMLElement | null>(null);
  const themeRef = useRef<Theme | null>(null);
  const historyRef = useRef<{ past: Theme[]; future: Theme[]; key: string | null; at: number }>({
    past: [],
    future: [],
    key: null,
    at: 0,
  });
  const gestureRef = useRef<Theme | null>(null);
  const clipboardRef = useRef<Layer | null>(null);
  const [historyState, setHistoryState] = useState({ canUndo: false, canRedo: false });

  // the tray menu can deep-link to settings
  useEffect(() => {
    const url = new URL(window.location.href);
    if (url.searchParams.get("settings")) {
      setSettingsOpen(true);
      url.searchParams.delete("settings");
      window.history.replaceState({}, "", url.toString());
    }
  }, []);

  // scale the 128px canvas to whatever room the middle column has;
  // re-run once the editor replaces the loading screen
  const hasTheme = theme !== null;
  useEffect(() => {
    if (!hasTheme) return;
    const element = editorRef.current;
    if (!element) return;
    const measure = () => {
      const padding = 40;
      const available = element.clientWidth - padding;
      const raw = Math.min(4.5, Math.max(2.25, available / PANEL_SIZE));
      setStageScale(Math.max(2.25, Math.floor(raw * 4) / 4));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    window.addEventListener("resize", measure);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", measure);
    };
  }, [hasTheme]);

  const loadConfig = useCallback(async () => {
    const config = await api.getConfig();
    setDevice(config.device);
    setTemperatureUnit(config.settings.temperature_unit);
  }, []);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const [themeReply, presetReply, libraryReply] = await Promise.all([
          api.getTheme(),
          api.getPresets(),
          api.getLibrary(),
        ]);
        if (cancelled) return;
        setTheme(themeReply.theme);
        setPresets(presetReply.presets);
        setLibrary(libraryReply);
        await loadConfig();
      } catch (error) {
        if (!cancelled) {
          setBootError(error instanceof Error ? error.message : "Could not reach the local agent.");
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [loadConfig]);

  // live preview socket
  useEffect(() => {
    let closed = false;
    let retry = 0;

    const connect = () => {
      const socket = new WebSocket(wsUrl());
      socketRef.current = socket;
      socket.onopen = () => setWire("live");
      socket.onmessage = (event) => {
        try {
          const message = JSON.parse(event.data) as {
            type: string;
            sensors: SensorValues;
            panels: { index: number; png: string }[];
            device: DeviceSummary;
            paused?: PausedPanel[];
          };
          if (message.type !== "tick") return;
          setPreviews((current) => {
            const next = [...current];
            for (const panel of message.panels) {
              next[panel.index] = `data:image/png;base64,${panel.png}`;
            }
            return next;
          });
          setSensors(message.sensors);
          setDevice(message.device);
          if (Array.isArray(message.paused)) setPausedPanels(message.paused);
        } catch {
          // a malformed tick is not worth surfacing; the next one arrives shortly
        }
      };
      socket.onclose = () => {
        setWire("offline");
        if (!closed) {
          retry = window.setTimeout(connect, 2000);
        }
      };
      socket.onerror = () => socket.close();
    };

    connect();
    return () => {
      closed = true;
      window.clearTimeout(retry);
      socketRef.current?.close();
    };
  }, []);

  // save after the editor settles
  useEffect(() => {
    if (!theme) return;
    if (skipFirstSave.current) {
      skipFirstSave.current = false;
      return;
    }
    setSaveState("saving");
    const timer = window.setTimeout(() => {
      api
        .putTheme(theme)
        .then(() => setSaveState("saved"))
        .catch((error) => {
          setSaveState("error");
          setNotice(noticeFrom(error));
        });
    }, 450);
    return () => window.clearTimeout(timer);
  }, [theme]);

  // stream drafts to the preview renderer
  useEffect(() => {
    if (!theme) return;
    const timer = window.setTimeout(() => {
      const socket = socketRef.current;
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "theme", theme }));
      }
    }, 120);
    return () => window.clearTimeout(timer);
  }, [theme]);

  // Event handlers read the latest theme from here instead of a stale render.
  useEffect(() => {
    themeRef.current = theme;
  }, [theme]);

  const panel: Panel | null = theme ? theme.panels[selectedPanel] ?? theme.panels[0] : null;
  const selectedLayer = panel?.layers.find((layer) => layer.id === selectedLayerId) ?? null;

  // Undo, delete or a theme switch can remove the layer that was selected.
  useEffect(() => {
    if (!selectedLayerId || !panel) return;
    if (!panel.layers.some((layer) => layer.id === selectedLayerId)) {
      setSelectedLayerId(null);
    }
  }, [panel, selectedLayerId]);

  const syncHistory = useCallback(() => {
    setHistoryState({
      canUndo: historyRef.current.past.length > 0,
      canRedo: historyRef.current.future.length > 0,
    });
  }, []);

  const remember = useCallback(
    (previous: Theme, coalesceKey: string | null) => {
      const history = historyRef.current;
      const now = Date.now();
      // A held arrow key or typing in one field is one undo step.
      const merged =
        coalesceKey !== null &&
        history.key === coalesceKey &&
        now - history.at < COALESCE_WINDOW;
      history.key = coalesceKey;
      history.at = now;
      if (merged) return;
      history.past = [...history.past.slice(-(HISTORY_LIMIT - 1)), previous];
      history.future = [];
      syncHistory();
    },
    [syncHistory],
  );

  const applyTheme = useCallback(
    (producer: (current: Theme) => Theme, coalesceKey: string | null = null) => {
      const current = themeRef.current;
      if (!current) return;
      const next = producer(current);
      if (next === current) return;
      // A pointer drag records one snapshot when the drag ends.
      if (!gestureRef.current) remember(current, coalesceKey);
      themeRef.current = next;
      setTheme(next);
    },
    [remember],
  );

  const undo = useCallback(() => {
    const history = historyRef.current;
    const current = themeRef.current;
    const previous = history.past[history.past.length - 1];
    if (!current || !previous) return;
    history.past = history.past.slice(0, -1);
    history.future = [current, ...history.future].slice(0, HISTORY_LIMIT);
    history.key = null;
    history.at = 0;
    themeRef.current = previous;
    setTheme(previous);
    syncHistory();
  }, [syncHistory]);

  const redo = useCallback(() => {
    const history = historyRef.current;
    const current = themeRef.current;
    const next = history.future[0];
    if (!current || !next) return;
    history.future = history.future.slice(1);
    history.past = [...history.past.slice(-(HISTORY_LIMIT - 1)), current];
    history.key = null;
    history.at = 0;
    themeRef.current = next;
    setTheme(next);
    syncHistory();
  }, [syncHistory]);

  const beginGesture = useCallback(() => {
    // A lost pointerup must not swallow later edits: settle the old drag first.
    const stale = gestureRef.current;
    if (stale && stale !== themeRef.current) remember(stale, null);
    gestureRef.current = themeRef.current;
    historyRef.current.key = null;
    historyRef.current.at = 0;
  }, [remember]);

  const endGesture = useCallback(() => {
    const start = gestureRef.current;
    gestureRef.current = null;
    if (!start || start === themeRef.current) return;
    remember(start, null);
  }, [remember]);

  // Releasing the mouse outside the window never reaches the canvas handlers.
  useEffect(() => {
    const settle = () => endGesture();
    window.addEventListener("pointerup", settle);
    window.addEventListener("pointercancel", settle);
    window.addEventListener("blur", settle);
    return () => {
      window.removeEventListener("pointerup", settle);
      window.removeEventListener("pointercancel", settle);
      window.removeEventListener("blur", settle);
    };
  }, [endGesture]);

  const updatePanel = useCallback(
    (index: number, updater: (current: Panel) => Panel, coalesceKey: string | null = null) => {
      applyTheme((current) => {
        const existing = current.panels[index];
        if (!existing) return current;
        const updated = updater(existing);
        if (updated === existing) return current;
        return {
          ...current,
          panels: current.panels.map((panel, position) =>
            position === index ? updated : panel,
          ),
        };
      }, coalesceKey);
    },
    [applyTheme],
  );

  const updateLayer = useCallback(
    (layerId: string, patch: Partial<Layer>, coalesceKey?: string | null) => {
      const key =
        coalesceKey === undefined
          ? `layer:${layerId}:${Object.keys(patch).sort().join(",")}`
          : coalesceKey;
      updatePanel(
        selectedPanel,
        (current) => ({
          ...current,
          layers: current.layers.map((layer) =>
            layer.id === layerId ? { ...layer, ...patch } : layer,
          ),
        }),
        key,
      );
    },
    [selectedPanel, updatePanel],
  );

  // Clicking the canvas must take focus away from an inspector field, or the
  // typing guard would swallow the arrow-key and delete shortcuts.
  const selectLayer = useCallback((layerId: string | null) => {
    setSelectedLayerId(layerId);
    const active = document.activeElement as HTMLElement | null;
    const tag = active?.tagName.toLowerCase();
    if (
      active &&
      (active.isContentEditable || tag === "input" || tag === "textarea" || tag === "select")
    ) {
      active.blur();
    }
  }, []);

  const currentLayer = useCallback((): Layer | null => {
    const current = themeRef.current;
    if (!current) return null;
    const currentPanel = current.panels[selectedPanel] ?? current.panels[0];
    return currentPanel?.layers.find((layer) => layer.id === selectedLayerId) ?? null;
  }, [selectedPanel, selectedLayerId]);

  const addLayer = (layer: Layer) => {
    updatePanel(selectedPanel, (current) => ({ ...current, layers: [...current.layers, layer] }));
    setSelectedLayerId(layer.id);
  };

  const deleteLayer = (layerId: string) => {
    updatePanel(selectedPanel, (current) => ({
      ...current,
      layers: current.layers.filter((layer) => layer.id !== layerId),
    }));
    if (selectedLayerId === layerId) {
      setSelectedLayerId(null);
    }
  };

  const moveLayer = (layerId: string, direction: -1 | 1) => {
    updatePanel(selectedPanel, (current) => {
      const index = current.layers.findIndex((layer) => layer.id === layerId);
      const target = index + direction;
      if (index < 0 || target < 0 || target >= current.layers.length) {
        return current;
      }
      const layers = [...current.layers];
      const [moved] = layers.splice(index, 1);
      layers.splice(target, 0, moved);
      return { ...current, layers };
    });
  };

  const reorderSelected = useCallback(
    (mode: "forward" | "backward" | "front" | "back") => {
      const layer = currentLayer();
      if (!layer) return;
      updatePanel(selectedPanel, (current) => {
        const index = current.layers.findIndex((entry) => entry.id === layer.id);
        if (index < 0) return current;
        const target =
          mode === "front"
            ? current.layers.length - 1
            : mode === "back"
              ? 0
              : index + (mode === "forward" ? 1 : -1);
        if (target === index || target < 0 || target >= current.layers.length) return current;
        const layers = [...current.layers];
        const [moved] = layers.splice(index, 1);
        layers.splice(target, 0, moved);
        return { ...current, layers };
      });
    },
    [currentLayer, selectedPanel, updatePanel],
  );

  const copySelected = useCallback(
    (cut: boolean) => {
      const layer = currentLayer();
      if (!layer) return;
      clipboardRef.current = { ...layer };
      if (cut) {
        updatePanel(selectedPanel, (current) => ({
          ...current,
          layers: current.layers.filter((entry) => entry.id !== layer.id),
        }));
        setSelectedLayerId(null);
      }
      setNotice({
        tone: "info",
        text: `${cut ? "Cut" : "Copied"} “${layerLabel(layer)}”. Press Ctrl+V to paste it${
          cut ? "" : " — even on another panel"
        }.`,
      });
    },
    [currentLayer, selectedPanel, updatePanel],
  );

  const pasteClipboard = useCallback(() => {
    const clip = clipboardRef.current;
    if (!clip) return;
    const layer: Layer = { ...clip, id: newId(), ...offsetInside(clip) };
    updatePanel(selectedPanel, (current) => ({ ...current, layers: [...current.layers, layer] }));
    setSelectedLayerId(layer.id);
    setNotice({ tone: "info", text: `Pasted “${layerLabel(layer)}”.` });
  }, [selectedPanel, updatePanel]);

  const duplicateSelected = useCallback(() => {
    const source = currentLayer();
    if (!source) return;
    const layer: Layer = { ...source, id: newId(), ...offsetInside(source) };
    updatePanel(selectedPanel, (current) => ({ ...current, layers: [...current.layers, layer] }));
    setSelectedLayerId(layer.id);
    setNotice({ tone: "info", text: `Duplicated “${layerLabel(source)}”.` });
  }, [currentLayer, selectedPanel, updatePanel]);

  const nudgeSelected = useCallback(
    (dx: number, dy: number) => {
      const layer = currentLayer();
      if (!layer) return;
      const x = clampFree(layer.x + dx);
      const y = clampFree(layer.y + dy);
      if (x === layer.x && y === layer.y) return;
      updateLayer(layer.id, { x, y }, `nudge:${layer.id}`);
    },
    [currentLayer, updateLayer],
  );

  const loadSavedTheme = async (savedId: string) => {
    try {
      const reply = await api.applySavedTheme(savedId);
      applyTheme(() => reply.theme);
      setSelectedLayerId(null);
      setNotice({
        tone: "info",
        text: `Loaded “${reply.theme.name}” into the editor. Press “Send all” to put it on the Gate.`,
      });
    } catch (error) {
      setNotice(noticeFrom(error));
    }
  };

  const loadSavedPanel = async (savedId: string) => {
    try {
      const reply = await api.applySavedPanel(savedId, selectedPanel);
      applyTheme(() => reply.theme);
      setSelectedLayerId(null);
      setNotice({
        tone: "info",
        text: `Loaded a saved panel into panel ${selectedPanel + 1}. Press Apply above to send it; other panels are unchanged.`,
      });
    } catch (error) {
      setNotice(noticeFrom(error));
    }
  };

  const exportSavedPanel = async (savedId: string) => {
    try {
      const { blob, filename } = await api.exportSavedPanel(savedId);
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 0);
      setNotice({ tone: "info", text: "Panel downloaded. Share the JSON file with anyone who wants to use it." });
    } catch (error) {
      setNotice(noticeFrom(error));
    }
  };

  const importSavedPanel = async (file: File) => {
    setImportingPanel(true);
    try {
      const reply = await api.importSavedPanel(file);
      setLibrary(reply.library);
      setNotice({ tone: "ok", text: `Imported “${reply.item.name}” as a saved panel.` });
    } catch (error) {
      setNotice(noticeFrom(error));
    } finally {
      setImportingPanel(false);
    }
  };

  const beginSaveTheme = () => {
    if (!theme) return;
    setSaveTarget({
      kind: "theme",
      defaultName: saveName(theme.name === "Untitled" ? "My theme" : theme.name),
    });
  };

  const beginSavePanel = () => {
    setSaveTarget({
      kind: "panel",
      panel: selectedPanel,
      defaultName: saveName(
        theme
          ? `${theme.name === "Untitled" ? "My theme" : theme.name} panel ${selectedPanel + 1}`
          : `Panel ${selectedPanel + 1}`,
      ),
    });
  };

  const saveDesign = async (name: string) => {
    if (!saveTarget) return;
    setSavingDesign(true);
    try {
      const reply =
        saveTarget.kind === "theme"
          ? await api.saveTheme(name)
          : await api.savePanel(saveTarget.panel, name);
      setLibrary(reply.library);
      setNotice({
        tone: "ok",
        text:
          saveTarget.kind === "theme"
            ? `Saved theme “${name}”. Choose it under Saved themes in the top bar.`
            : `Saved panel ${saveTarget.panel + 1} as “${name}”. Choose it from Saved panels in the inspector.`,
      });
      setSaveTarget(null);
    } catch (error) {
      setNotice(noticeFrom(error));
      setSaveTarget(null);
    } finally {
      setSavingDesign(false);
    }
  };

  const applyPreset = async (presetId: string, panelIndex?: number) => {
    if (!presetId) return;
    try {
      const reply = await api.applyPreset(presetId, panelIndex);
      applyTheme(() => reply.theme);
      setSelectedLayerId(null);
      setNotice({
        tone: "info",
        text:
          panelIndex === undefined
            ? `Loaded “${reply.theme.name}” into the editor for all five panels. Press “Send all” to put it on the Gate.`
            : `Loaded a theme into panel ${panelIndex + 1} in the editor. Press Apply above to send it; other panels are unchanged.`,
      });
    } catch (error) {
      setNotice(noticeFrom(error));
    }
  };

  const movePanel = (from: number, to: number) => {
    if (from === to) return;
    applyTheme((current) => {
      const panels = [...current.panels];
      const [moved] = panels.splice(from, 1);
      panels.splice(to, 0, moved);
      return { ...current, panels };
    });
    setSelectedPanel(to);
    setSelectedLayerId(null);
  };

  const rememberColor = useCallback((color: string) => {
    const normalized = color.toUpperCase();
    setRecentColors((current) => {
      const next = [normalized, ...current.filter((entry) => entry !== normalized)].slice(0, 8);
      try {
        window.localStorage.setItem(RECENT_COLORS_KEY, JSON.stringify(next));
      } catch {
        // not fatal: the palette simply will not survive a reload
      }
      return next;
    });
  }, []);

  const applyPanel = async () => {
    setApplyingPanel(true);
    setNotice(null);
    try {
      const reply = await api.send([selectedPanel], theme ?? undefined);
      const bytes = totalSentBytes(reply.results);
      setPausedPanels((current) => current.filter((item) => item.panel !== selectedPanel));
      if (reply.stale) {
        setNotice({
          tone: "info",
          text: `Kept panel ${selectedPanel + 1}'s existing chart plate because it has less than a minute of history. Its live text is still updating; press Apply again after a minute to refresh the graph.`,
        });
        return;
      }
      if (reply.preparing) {
        setNotice({
          tone: "info",
          text: `Preparing panel ${selectedPanel + 1}'s chart plate. It will appear on the Gate in a few seconds.`,
        });
        return;
      }
      setNotice({
        tone: "ok",
        text: `Applied panel ${selectedPanel + 1} to the display${bytes > 0 ? `, ${bytes.toLocaleString()} bytes` : ""}.`,
      });
    } catch (error) {
      setNotice(noticeFrom(error));
    } finally {
      setApplyingPanel(false);
    }
  };

  const clearLayers = () => {
    updatePanel(selectedPanel, (current) => ({ ...current, layers: [] }));
    setSelectedLayerId(null);
    setNotice({ tone: "info", text: `Cleared every layer from panel ${selectedPanel + 1}.` });
  };

  const send = async () => {
    setSending(true);
    setNotice(null);
    try {
      const reply = await api.send(undefined, theme ?? undefined);
      const skipped = reply.skipped ?? [];
      const sentPanels = new Set(reply.results.map((result) => result.panel));
      setPausedPanels((current) => current.filter((item) => !sentPanels.has(item.panel)));

      if (reply.stale) {
        setNotice({
          tone: "info",
          text:
            "Kept the existing chart plates for panels with less than a minute of history. Their live text is still updating; press Send all again after a minute to refresh the graphs.",
        });
        return;
      }

      if (reply.preparing) {
        setNotice({
          tone: "info",
          text:
            "Preparing the chart plate. The edited panels will appear on the Gate in a few seconds.",
        });
        return;
      }

      if (reply.results.length === 0) {
        setNotice({
          tone: "info",
          text:
            skipped.length > 0
              ? `Nothing sent. ${skipped.length} empty panel${skipped.length === 1 ? " was" : "s were"} left unchanged.`
              : "Nothing to send.",
        });
        return;
      }

      const bytes = totalSentBytes(reply.results);
      const sentLabel = `${reply.results.length} edited panel${
        reply.results.length === 1 ? "" : "s"
      }`;
      setNotice({
        tone: "ok",
        text: `Sent to ${sentLabel}${bytes > 0 ? `, ${bytes.toLocaleString()} bytes in total` : ""}.${
          skipped.length > 0
            ? ` ${skipped.length} empty panel${skipped.length === 1 ? " was" : "s were"} left unchanged.`
            : ""
        }`,
      });
    } catch (error) {
      setNotice(noticeFrom(error));
    } finally {
      setSending(false);
    }
  };

  const setPanelPaused = async (panelIndex: number, paused: boolean) => {
    try {
      const reply = await api.setPanelPaused(panelIndex, paused);
      setPausedPanels(reply.paused_panels);
      setNotice({
        tone: "info",
        text: paused
          ? `Panel ${panelIndex + 1} is paused. Gate Theme Studio will leave it alone until you resume.`
          : `Panel ${panelIndex + 1} updates resumed.`,
      });
    } catch (error) {
      setNotice(noticeFrom(error));
    }
  };

  const upload = async (file: File) => {
    setUploading(true);
    try {
      const reply = await api.uploadMedia(file);
      updatePanel(selectedPanel, (current) => ({
        ...current,
        background: { ...current.background, kind: "image", image: reply.name },
      }));
      setNotice({ tone: "info", text: "Picture added as the panel background." });
    } catch (error) {
      setNotice(noticeFrom(error));
    } finally {
      setUploading(false);
    }
  };

  const modalOpen =
    wizardOpen || diagnosticsOpen || settingsOpen || helpOpen || saveTarget !== null;

  // Photoshop-style shortcuts. They stay out of the way while a text field has
  // focus, so typing numbers and hex colours still works normally.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      const tag = target?.tagName.toLowerCase();
      const typing =
        !!target &&
        (target.isContentEditable || tag === "input" || tag === "textarea" || tag === "select");
      const mod = event.ctrlKey || event.metaKey;
      const key = event.key;

      if (mod && !event.altKey && key.toLowerCase() === "s") {
        // Ctrl+S would otherwise open the browser's save-page dialog.
        event.preventDefault();
        if (!modalOpen) beginSaveTheme();
        return;
      }

      if (typing) {
        if (key === "Escape") target?.blur();
        return;
      }
      if (modalOpen || event.altKey) return;

      if (mod) {
        const lower = key.toLowerCase();
        if (lower === "z") {
          event.preventDefault();
          if (event.shiftKey) redo();
          else undo();
          return;
        }
        if (lower === "y") {
          event.preventDefault();
          redo();
          return;
        }
        if (lower === "c" && selectedLayerId) {
          event.preventDefault();
          copySelected(false);
          return;
        }
        if (lower === "x" && selectedLayerId) {
          event.preventDefault();
          copySelected(true);
          return;
        }
        if (lower === "v" && clipboardRef.current) {
          event.preventDefault();
          pasteClipboard();
          return;
        }
        if (lower === "d") {
          // Ctrl+D is the browser bookmark shortcut; keep it inside the editor.
          event.preventDefault();
          duplicateSelected();
          return;
        }
        if (lower === "a") {
          // There is no multi-selection yet, but selecting the whole page would
          // break the editor illusion.
          event.preventDefault();
          return;
        }
        if (event.code === "BracketRight" || event.code === "BracketLeft") {
          event.preventDefault();
          if (!selectedLayerId) return;
          const forward = event.code === "BracketRight";
          reorderSelected(
            event.shiftKey ? (forward ? "front" : "back") : forward ? "forward" : "backward",
          );
          return;
        }
      }

      if ((key === "Delete" || key === "Backspace") && selectedLayerId) {
        event.preventDefault();
        deleteLayer(selectedLayerId);
        return;
      }
      if (key === "Escape") {
        setSelectedLayerId(null);
        return;
      }
      if (key.startsWith("Arrow") && selectedLayerId) {
        event.preventDefault();
        const step = event.shiftKey ? 10 : 1;
        if (key === "ArrowLeft") nudgeSelected(-step, 0);
        else if (key === "ArrowRight") nudgeSelected(step, 0);
        else if (key === "ArrowUp") nudgeSelected(0, -step);
        else if (key === "ArrowDown") nudgeSelected(0, step);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [
    beginSaveTheme,
    copySelected,
    deleteLayer,
    duplicateSelected,
    modalOpen,
    nudgeSelected,
    pasteClipboard,
    redo,
    reorderSelected,
    selectedLayerId,
    undo,
  ]);

  if (bootError) {
    return (
      <div className="boot">
        <div className="boot-card">
          <h1>Can't reach the editor</h1>
          <p>{bootError}</p>
          <p className="hint">
            Open the link the agent printed, including the <code>?token=</code> part, then
            reload this page.
          </p>
        </div>
      </div>
    );
  }

  if (!theme || !panel) {
    return <div className="boot">Loading…</div>;
  }

  return (
    <div className="app">
      <Toolbar
        presets={presets}
        savedThemes={library.themes}
        device={device}
        wire={wire}
        sending={sending}
        saveState={saveState}
        canUndo={historyState.canUndo}
        canRedo={historyState.canRedo}
        onUndo={undo}
        onRedo={redo}
        onPreset={(id) => void applyPreset(id)}
        onSavedTheme={(id) => void loadSavedTheme(id)}
        onSaveTheme={beginSaveTheme}
        onSend={() => void send()}
        onWizard={() => setWizardOpen(true)}
        onDiagnostics={() => setDiagnosticsOpen(true)}
        onSettings={() => setSettingsOpen(true)}
        onHelp={() => setHelpOpen(true)}
      />

      <div className="workspace">
        <aside className="sidebar">
          <PanelRail
            panels={theme.panels}
            previews={previews}
            selected={selectedPanel}
            pausedPanels={pausedPanels}
            onSelect={(index) => {
              setSelectedPanel(index);
              setSelectedLayerId(null);
            }}
            onReorder={movePanel}
          />
          <LayerList
            layers={panel.layers}
            selectedId={selectedLayerId}
            onSelect={selectLayer}
            onToggle={(layer) => updateLayer(layer.id, { visible: !layer.visible })}
            onDelete={deleteLayer}
            onMove={moveLayer}
            onAddMetric={(metric) => addLayer(makeMetricLayer(metric, panel.layers.length))}
            onAddText={() => addLayer(makeTextLayer(panel.layers.length))}
          />
        </aside>

        <main className="editor" ref={editorRef}>
          <Stage
            panel={panel}
            preview={previews[selectedPanel]}
            selectedLayerId={selectedLayerId}
            scale={stageScale}
            onSelect={selectLayer}
            onGestureStart={beginGesture}
            onGestureEnd={endGesture}
            onLayerChange={(layer) =>
              updateLayer(layer.id, { x: layer.x, y: layer.y, w: layer.w, h: layer.h })
            }
          />

          {panel.layers.length === 0 && (
            <section className="empty-state">
              <h2>Panel {selectedPanel + 1} is empty</h2>
              <p className="hint">
                Add a sensor reading, or apply a ready-made theme to all five panels. A panel
                with no layers and the default black background is skipped by <strong>Send all</strong>.
              </p>
              <div className="empty-actions">
                <button
                  type="button"
                  className="button-small"
                  onClick={() => addLayer(makeMetricLayer("cpu_percent", 0))}
                >
                  Add a CPU readout
                </button>
              </div>
              <div className="preset-cards">
                {presets.map((preset) => (
                  <button
                    key={preset.id}
                    type="button"
                    className="preset-card"
                    onClick={() => void applyPreset(preset.id)}
                  >
                    <strong>{preset.name}</strong>
                    <span>{preset.description}</span>
                  </button>
                ))}
              </div>
            </section>
          )}

          <div className="sensor-row">
            {METRICS.map((metric) => {
              const value = sensors[metric.key];
              const missing = value === null || value === undefined;
              return (
                <span key={metric.key} className={missing ? "sensor is-missing" : "sensor"}>
                  <em>{metric.label}</em>
                  {" "}
                  {missing ? "—" : formatMetricValue(value, metric)}
                </span>
              );
            })}
          </div>

          {notice && (
            <div className={`notice notice-${notice.tone}`}>
              <strong>{notice.text}</strong>
              {notice.hint && <p>{notice.hint}</p>}
              {notice.raw && (
                <details className="raw-details">
                  <summary>Show details</summary>
                  <pre>{notice.raw}</pre>
                </details>
              )}
            </div>
          )}
        </main>

        <aside className="properties">
          <Inspector
            panel={panel}
            panelIndex={selectedPanel}
            layer={selectedLayer}
            presets={presets}
            savedPanels={library.panels}
            uploading={uploading}
            applying={applyingPanel}
            pausedPanel={pausedPanels.find((item) => item.panel === selectedPanel) ?? null}
            temperatureUnit={temperatureUnit}
            recentColors={recentColors}
            onColorUsed={rememberColor}
            onApplyPanel={() => void applyPanel()}
            onPausePanel={() => void setPanelPaused(selectedPanel, true)}
            onResumePanel={() => void setPanelPaused(selectedPanel, false)}
            onLayer={(patch) => selectedLayer && updateLayer(selectedLayer.id, patch)}
            onPanel={(patch) =>
              updatePanel(
                selectedPanel,
                (current) => ({ ...current, ...patch }),
                `panel:${selectedPanel}:${Object.keys(patch).join(",")}`,
              )
            }
            onBackground={(patch) =>
              updatePanel(
                selectedPanel,
                (current) => ({
                  ...current,
                  background: { ...current.background, ...patch },
                }),
                `background:${selectedPanel}:${Object.keys(patch).join(",")}`,
              )
            }
            onUpload={(file) => void upload(file)}
            onApplyPanelPreset={(presetId) => void applyPreset(presetId, selectedPanel)}
            onSavedPanel={(savedId) => void loadSavedPanel(savedId)}
            onExportPanel={(savedId) => void exportSavedPanel(savedId)}
            onImportPanel={(file) => void importSavedPanel(file)}
            importingPanel={importingPanel}
            onSavePanel={beginSavePanel}
            onClearLayers={clearLayers}
          />
        </aside>
      </div>

      <DeviceWizard
        open={wizardOpen}
        device={device}
        onClose={() => setWizardOpen(false)}
        onChanged={() => void loadConfig()}
      />
      <Diagnostics open={diagnosticsOpen} onClose={() => setDiagnosticsOpen(false)} />
      <Settings
        open={settingsOpen}
        onClose={() => {
          setSettingsOpen(false);
          void loadConfig();
        }}
      />
      <Help open={helpOpen} onClose={() => setHelpOpen(false)} />
      <SaveDialog
        open={saveTarget !== null}
        title={
          saveTarget?.kind === "theme" ? "Save theme" : `Save panel ${(saveTarget?.panel ?? 0) + 1}`
        }
        hint={
          saveTarget?.kind === "theme"
            ? "Keeps all five panels as a reusable theme on this PC."
            : "Keeps this screen as a reusable panel design on this PC."
        }
        defaultName={saveTarget?.defaultName ?? ""}
        busy={savingDesign}
        onClose={() => !savingDesign && setSaveTarget(null)}
        onSave={(name) => void saveDesign(name)}
      />
    </div>
  );
}
