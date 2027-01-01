import { persistentStorage } from "../persistentStorage";
import { Brain, HardDrive, Search, Settings2, Smartphone, SquareTerminal, Wrench } from "lucide-react";
import type { ReactNode } from "react";
import { useCallback, useEffect, useId, useState } from "react";
import { knowledgeApi } from "../api";
import { confirmDiscardSettingsDrafts, MODELS_CHANGED_EVENT, OPEN_SETTINGS_EVENT } from "../models/askModel";

// A request can outlive its pane. Keep only its ordering and settlement
// signals here. Each editor owns its draft, reply and failure handling.
type WriteScope = { revision: number; pending: Promise<void> | null; listeners: Set<() => void> };
const settingsWrites = new Map<string, WriteScope>();
function writesFor(scope: string) {
  let state = settingsWrites.get(scope);
  if (!state) {
    state = { revision: 0, pending: null, listeners: new Set() };
    settingsWrites.set(scope, state);
  }
  return state;
}

export function trackSettingsWrite<T>(scope: string, work: () => Promise<T>): Promise<T> {
  const state = writesFor(scope);
  state.revision++;
  const request = (state.pending ?? Promise.resolve()).then(work);
  const settled = () => {
    if (state.pending === tail) state.pending = null;
    state.revision++;
    for (const refresh of state.listeners) refresh();
  };
  const tail = request.then(settled, settled);
  state.pending = tail;
  return request;
}

export async function awaitSettingsWrites(scope: string): Promise<void> {
  const state = writesFor(scope);
  while (state.pending) await state.pending;
}

export function settingsWriteRevision(scope: string) {
  return writesFor(scope).revision;
}

export function subscribeSettingsWrites(scope: string, onSettled: () => void) {
  const { listeners } = writesFor(scope);
  listeners.add(onSettled);
  return () => { listeners.delete(onSettled); };
}

type PrimaryPane = "general" | "models" | "search" | "tools" | "library" | "devices" | "developer";
export type SettingsPaneId = PrimaryPane | "voice" | "usage" | "feeds";

export interface SettingsPane {
  id: PrimaryPane;
  label: string;
  description: string;
  icon: ReactNode;
}

export const SETTINGS_PANES: SettingsPane[] = [
  { id: "general", label: "General", description: "Appearance, answer style and preferences for this computer.", icon: <Settings2 size={15} /> },
  { id: "models", label: "Models & Voice", description: "Choose models for answers, speech, dictation and playback. Review usage by model and job.", icon: <Brain size={15} /> },
  { id: "search", label: "Search & Feeds", description: "Search your libraries and the web, and choose how to read feeds.", icon: <Search size={15} /> },
  { id: "tools", label: "Tools", description: "Python runtime, connected MCP servers, authorized folders, local commands and custom skills.", icon: <Wrench size={15} /> },
  { id: "library", label: "Library & storage", description: "Where your libraries and their files live on this computer.", icon: <HardDrive size={15} /> },
  { id: "devices", label: "Devices", description: "Phones paired with this computer.", icon: <Smartphone size={15} /> },
  { id: "developer", label: "Developer", description: "How answers are made, the local service's recent lines, and background jobs.", icon: <SquareTerminal size={15} /> },
];

const MODEL_TABS = [
  { id: "language", label: "Language models" },
  { id: "transcription", label: "Transcription" },
  { id: "read-aloud", label: "Read aloud" },
  { id: "microphone", label: "Dictation & microphone" },
  { id: "usage", label: "Usage" },
] as const;
type ModelTab = typeof MODEL_TABS[number]["id"];
interface Destination {
  pane: PrimaryPane;
  tab: ModelTab;
  section?: string | undefined;
}

const PANE_KEY = "gunther:settings-pane";
const TAB_KEY = PANE_KEY + ":tab";
const isPane = (value: unknown): value is SettingsPaneId =>
  value === "voice" || value === "usage" || value === "feeds" || SETTINGS_PANES.some((pane) => pane.id === value);

function destination(id: SettingsPaneId, section?: string): Destination {
  switch (id) {
    case "voice":
      return { pane: "models", tab: section === "tts-settings-heading" ? "read-aloud" : "transcription", section };
    case "usage":
      return { pane: "models", tab: "usage", section };
    case "feeds":
      return { pane: "search", tab: "language", section: section ?? "feeds-settings" };
    default:
      return { pane: id, tab: "language", section };
  }
}

function remembered(): Destination {
  try {
    const id = persistentStorage.getItem(PANE_KEY);
    if (id === "models") {
      const saved = persistentStorage.getItem(TAB_KEY);
      const tab = MODEL_TABS.find((item) => item.id === saved);
      if (tab) return { pane: id, tab: tab.id };
    }
    if (isPane(id)) return destination(id);
  } catch { /* Storage is optional. */ }
  return destination("general");
}

function remember({ pane, tab, section }: Destination) {
  try {
    persistentStorage.setItem(PANE_KEY, section === "feeds-settings" ? "feeds" : pane);
    if (pane === "models") persistentStorage.setItem(TAB_KEY, tab);
  } catch { /* Navigation still works without storage. */ }
}

export function openSettings(pane?: SettingsPaneId, section?: string) {
  // Check before saving the target or asking the app to reveal Settings.
  if (pane && !confirmDiscardSettingsDrafts()) return;
  if (pane) remember(destination(pane, section));
  window.dispatchEvent(new CustomEvent(OPEN_SETTINGS_EVENT, { detail: pane ? { pane, section } : undefined }));
}

export function useSettingsPane() {
  const [target, setTarget] = useState(remembered);
  const select = useCallback((id: SettingsPaneId, section?: string) => {
    const next = destination(id, section);
    if ((next.pane !== target.pane || next.tab !== target.tab) && !confirmDiscardSettingsDrafts()) return false;
    remember(next);
    setTarget(next);
    return true;
  }, [target.pane, target.tab]);
  const selectTab = (tab: ModelTab) => {
    const next: Destination = { pane: "models", tab };
    remember(next);
    setTarget(next);
  };
  useEffect(() => {
    const onOpen = (event: Event) => {
      const detail = (event as CustomEvent<{ pane?: unknown; section?: string } | undefined>).detail;
      if (isPane(detail?.pane)) setTarget(destination(detail.pane, detail.section));
    };
    window.addEventListener(OPEN_SETTINGS_EVENT, onOpen);
    return () => window.removeEventListener(OPEN_SETTINGS_EVENT, onOpen);
  }, []);
  useEffect(() => {
    if (target.section) document.getElementById(target.section)?.scrollIntoView?.({ block: "start" });
  }, [target]);
  return [target.pane, select, target.tab, selectTab] as const;
}

export function ModelTabs({ tab, onChange, children }: {
  tab: ModelTab;
  onChange: (tab: ModelTab) => boolean | void;
  children: ReactNode;
}) {
  const id = useId();
  return <>
    <div role="tablist" aria-label="Models & Voice" className="settings-subtabs">
      {MODEL_TABS.map((item, index) => <button key={item.id} type="button" role="tab"
        id={`${id}-${item.id}`} aria-controls={id} aria-selected={tab === item.id}
        tabIndex={tab === item.id ? 0 : -1}
        onMouseDown={(event) => event.preventDefault()}
        onClick={(event) => {
          if (onChange(item.id) !== false) event.currentTarget.focus();
        }}
        onKeyDown={(event) => {
          const last = MODEL_TABS.length - 1;
          const next = { ArrowLeft: index ? index - 1 : last, ArrowRight: index === last ? 0 : index + 1,
            Home: 0, End: last }[event.key];
          if (next === undefined) return;
          event.preventDefault();
          const target = MODEL_TABS[next]!;
          if (onChange(target.id) !== false) document.getElementById(`${id}-${target.id}`)?.focus();
        }}>{item.label}</button>)}
    </div>
    <div id={id} role="tabpanel" className="settings-pane" aria-labelledby={`${id}-${tab}`} tabIndex={0}>{children}</div>
  </>;
}

type Attention = Partial<Record<SettingsPaneId, string>>;
export function useSettingsAttention(pane: SettingsPaneId) {
  const [attention, setAttention] = useState<Attention>({});
  useEffect(() => {
    let revision = 0;
    const check = async () => {
      const read = ++revision;
      const [models, speech, tts, gateway, relay, devices, storage] = await Promise.allSettled([
        knowledgeApi.modelsOverview(), knowledgeApi.speechOverview(), knowledgeApi.ttsOverview(),
        knowledgeApi.mobileGatewayStatus(), knowledgeApi.mobileRelaySettings(), knowledgeApi.pairedDevices(),
        knowledgeApi.storage(),
      ]);
      if (read !== revision) return;
      const next: Attention = {};
      const issues = [
        ...(models.status === "fulfilled" ? models.value.roles.map((role) => role.problem) : []),
        ...(speech.status === "fulfilled" ? speech.value.roles.map((role) => !role.disabled && role.problem) : []),
        ...(tts.status === "fulfilled" ? tts.value.roles.map((role) => role.model && role.problem) : []),
      ].filter(Boolean);
      if (issues.length) next.models = issues.length > 1 ? `${issues.length} problems · ${issues.join(" · ")}` : issues.join("");
      const status = gateway.status === "fulfilled" ? gateway.value : null;
      const saved = relay.status === "fulfilled" ? relay.value : null;
      const relayActive = Boolean(saved?.enabled || status?.mode === "relay");
      const paired = devices.status === "fulfilled" && devices.value.some((device) => !device.revokedAt);
      // A desktop with no mobile clients can legitimately be offline or have no LAN interface.
      const unavailable = gateway.status === "rejected" || status?.phase === "error" || status?.phase === "retrying"
        || Boolean(status?.error) || (relayActive && !status?.running && status?.phase !== "starting");
      if (saved?.error) next.devices = saved.error;
      else if ((relayActive || paired) && unavailable) {
        next.devices = status?.error || "The mobile gateway is unavailable.";
      }
      if (storage.status === "fulfilled") {
        const info = storage.value;
        const issue = info?.lastError || (!info?.foldersEnabled && info?.problem);
        if (issue) next.library = issue;
      }
      setAttention(next);
    };
    void check();
    window.addEventListener(MODELS_CHANGED_EVENT, check);
    return () => { revision++; window.removeEventListener(MODELS_CHANGED_EVENT, check); };
  }, [pane]);
  return attention;
}

export function SettingsNav({ pane, attention, onPane }: { pane: SettingsPaneId; attention: Partial<Record<SettingsPaneId, string>>; onPane: (pane: SettingsPaneId) => boolean | void }) {
  return <nav className="settings-nav" aria-label="Settings topics">
    {SETTINGS_PANES.map((item) => <button key={item.id} type="button" className="settings-nav-item" title={attention[item.id]} aria-current={pane === item.id ? "page" : undefined}
      onMouseDown={(event) => event.preventDefault()}
      onClick={(event) => { if (onPane(item.id) !== false) event.currentTarget.focus(); }}>
      <span className="settings-nav-icon" aria-hidden="true">{item.icon}</span>
      <span className="settings-nav-label">{item.label}</span>
      {attention[item.id] && <i className="settings-nav-dot" title={attention[item.id]} aria-label="Needs attention" />}
    </button>)}
  </nav>;
}

export async function writeClipboard(value: string): Promise<void> {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(value);
      return;
    } catch {
      // Fall back to execCommand when WebKit rejects the async clipboard API.
    }
  }

  const field = document.createElement("textarea");
  field.value = value;
  field.setAttribute("readonly", "");
  field.style.position = "fixed";
  field.style.opacity = "0";
  document.body.append(field);
  field.select();
  const copied = document.execCommand("copy");
  field.remove();
  if (!copied) throw new Error("Clipboard is unavailable");
}
