import { persistentStorage } from "../persistentStorage";
import type { ApprovalMode, Effort, EffortLevel, ModelMenu, SessionMessage } from "@gunther/contracts";
import { EFFORTS } from "@gunther/contracts";
import { useCallback, useEffect, useState } from "react";
import { knowledgeApi } from "../api";

/** Opens Settings from anywhere. */
export const OPEN_SETTINGS_EVENT = "gunther:open-settings";
/** The model and effort this device last chose for Ask; new conversations start from it. */
const ASK_CHOICE_STORAGE_KEY = "gunther:ask-model";
const LEGACY_CHOICE_KEY = "gunther.askModel";
const ASK_CHOICE_EVENT = "gunther:ask-model";
/** Providers or jobs changed in Settings: model menus and statuses reload. */
export const MODELS_CHANGED_EVENT = "gunther:models-changed";

export type SettingsDirtyGuardResult =
  | string
  | { message: string; saving?: boolean; revision?: number }
  | null;
export type SettingsDirtyGuard = () => SettingsDirtyGuardResult;

const dirtyGuards = new Set<SettingsDirtyGuard>();
let guardRevision = 0;

export function registerSettingsDirtyGuard(guard: SettingsDirtyGuard): () => void {
  const registered = () => guard();
  dirtyGuards.add(registered);
  guardRevision += 1;
  return () => {
    if (dirtyGuards.delete(registered)) guardRevision += 1;
  };
}

function activeGuardResults() {
  return Array.from(dirtyGuards, (guard) => guard()).filter((result) => result !== null);
}

/** Detect form replacement and changes from buttons that do not dispatch a DOM change. */
export function snapshotSettingsGuardState(): string {
  const states = activeGuardResults().map((result) =>
    JSON.stringify(typeof result === "string" ? result : [result.message, result.saving, result.revision]),
  );
  return [guardRevision, ...states.sort()].join("\n");
}

export function confirmDiscardSettingsDrafts(): boolean {
  const prompts = new Set<string>();
  let saving = false;
  for (const result of activeGuardResults()) {
    if (typeof result === "string") prompts.add(result);
    else {
      prompts.add(result.message);
      saving ||= Boolean(result.saving);
    }
  }
  if (saving) prompts.add("Leave this page anyway? Saving will continue in the background.");
  return prompts.size === 0 || window.confirm([...prompts].join("\n\n"));
}

export interface AskChoice {
  model: string | null;
  effort: Effort;
}

export const EFFORT_NAMES: Record<Effort, string> = { off: "Off", low: "Low", medium: "Medium", high: "High", max: "Max" };

/**
 * The level a model is sent for the effort asked, as the service decides it:
 * the same level if the model has it, else the nearest (the stronger of two);
 * asking for any thinking never turns thinking off. Null: no setting at all.
 */
export function resolveEffort(effort: Effort, levels: EffortLevel[]): EffortLevel | null {
  if (!levels.length) return null;
  const candidates = effort === "off" ? levels : levels.filter((level) => level.id !== "off");
  const exact = candidates.find((level) => level.id === effort);
  if (exact) return exact;
  const wanted = EFFORTS.indexOf(effort);
  return [...candidates].sort((a, b) => {
    const distance = Math.abs(EFFORTS.indexOf(a.id) - wanted) - Math.abs(EFFORTS.indexOf(b.id) - wanted);
    return distance || EFFORTS.indexOf(b.id) - EFFORTS.indexOf(a.id);
  })[0] ?? null;
}

function readDeviceChoice(): AskChoice | null {
  try {
    const raw = persistentStorage.getItem(ASK_CHOICE_STORAGE_KEY) ?? persistentStorage.getItem(LEGACY_CHOICE_KEY);
    const stored = JSON.parse(raw ?? "null") as Partial<AskChoice> | null;
    if (!stored || !EFFORTS.includes(stored.effort as Effort)) return null;
    return { model: typeof stored.model === "string" ? stored.model : null, effort: stored.effort as Effort };
  } catch {
    return null;
  }
}

function writeDeviceChoice(choice: AskChoice) {
  try {
    persistentStorage.setItem(ASK_CHOICE_STORAGE_KEY, JSON.stringify(choice));
  } catch {
    // Private windows may refuse storage; the choice still holds for this conversation.
  }
  window.dispatchEvent(new CustomEvent(ASK_CHOICE_EVENT));
}

/** A choice the menu can honour: a model that is still set up, else the Ask default. */
export function usableChoice(menu: ModelMenu | null, ...candidates: (AskChoice | null | undefined)[]): AskChoice {
  const fallback: AskChoice = menu?.default ?? { model: null, effort: "high" };
  for (const candidate of candidates) {
    if (candidate?.model && menu?.models.some((model) => model.ref === candidate.model)) return candidate;
  }
  return fallback;
}

/** A conversation continues with the model and effort of its last answer. */
export function lastAnswerChoice(messages: SessionMessage[]): AskChoice | null {
  const last = [...messages].reverse().find((message) => message.role === "assistant" && message.context.model);
  if (!last?.context.model) return null;
  return { model: last.context.model, effort: last.context.effort ?? "high" };
}

/** Tell every model menu that providers or jobs changed (after a save in Settings). */
export function announceModelsChanged() {
  window.dispatchEvent(new CustomEvent(MODELS_CHANGED_EVENT));
}

/** The models Ask can use now, kept fresh when Settings saves. */
export function useModelMenu({ autoLoad = true } = {}) {
  const [menu, setMenu] = useState<ModelMenu | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const reload = useCallback(async () => {
    try {
      setMenu(await knowledgeApi.modelMenu());
      setUnavailable(false);
    } catch (reason) {
      setUnavailable(true);
      throw reason;
    }
  }, []);
  useEffect(() => {
    if (!autoLoad) return undefined;
    const load = () => void reload().catch(() => undefined);
    load();
    window.addEventListener(MODELS_CHANGED_EVENT, load);
    return () => window.removeEventListener(MODELS_CHANGED_EVENT, load);
  }, [autoLoad, reload]);
  return { menu, unavailable, reload };
}

/** This device's Ask choice, shared by Home and every conversation. */
export function useDeviceChoice(): [AskChoice | null, (choice: AskChoice) => void] {
  const [choice, setChoice] = useState<AskChoice | null>(() => readDeviceChoice());
  useEffect(() => {
    const sync = () => setChoice(readDeviceChoice());
    window.addEventListener(ASK_CHOICE_EVENT, sync);
    window.addEventListener("storage", sync);
    return () => {
      window.removeEventListener(ASK_CHOICE_EVENT, sync);
      window.removeEventListener("storage", sync);
    };
  }, []);
  return [choice, writeDeviceChoice];
}

/** Library Chat remembers Web on this device. Home resets Web after each question. */
export const WEB_PREFERENCE_KEY = "gunther:search-web";
export const WEB_SEARCH_HINT = "Add a Tavily key in Settings → Search to enable web search";
const WEB_PREFERENCE_EVENT = "gunther:search-web-changed";

/**
 * Whether web search is set up (a Tavily key in Settings), and whether this
 * device has it switched on for questions. Off unless it is both.
 */
export function useWebSearch({ autoLoad = true } = {}) {
  const [available, setAvailable] = useState(false);
  const [preferred, setPreferred] = useState(() => persistentStorage.getItem(WEB_PREFERENCE_KEY) === "on");
  const reload = useCallback(async () => {
    try {
      const health = await knowledgeApi.health();
      setAvailable(health.webSearchMode === "tavily");
    } catch (reason) {
      setAvailable(false);
      throw reason;
    }
  }, []);
  useEffect(() => {
    const load = () => void reload().catch(() => undefined);
    const sync = () => setPreferred(persistentStorage.getItem(WEB_PREFERENCE_KEY) === "on");
    if (autoLoad) {
      load();
      window.addEventListener(MODELS_CHANGED_EVENT, load);
    }
    window.addEventListener(WEB_PREFERENCE_EVENT, sync);
    window.addEventListener("storage", sync);
    return () => {
      window.removeEventListener(MODELS_CHANGED_EVENT, load);
      window.removeEventListener(WEB_PREFERENCE_EVENT, sync);
      window.removeEventListener("storage", sync);
    };
  }, [autoLoad, reload]);
  const setEnabled = useCallback((next: boolean) => {
    try {
      persistentStorage.setItem(WEB_PREFERENCE_KEY, next ? "on" : "off");
    } catch {
      // The choice still holds for this session of the app.
    }
    setPreferred(next);
    window.dispatchEvent(new CustomEvent(WEB_PREFERENCE_EVENT));
  }, []);
  return { available, enabled: available && preferred, preferred, setEnabled, reload };
}

/** How answers are worded. Only the wording: every style still cites its sources. */
export const ANSWER_STYLES = [
  { id: "balanced", label: "Balanced", hint: "The answer first, then the support" },
  { id: "concise", label: "Concise", hint: "As short as the question allows" },
  { id: "detailed", label: "Detailed", hint: "Background, reasoning and caveats" },
  { id: "academic", label: "Academic", hint: "Formal, claim by claim with evidence" },
] as const;
export const ANSWER_STYLE_KEY = "gunther:answer-style";
const ANSWER_STYLE_EVENT = "gunther:answer-style-changed";

/** The style this device last chose; balanced until then. */
export function readAnswerStyle(): string {
  const stored = persistentStorage.getItem(ANSWER_STYLE_KEY);
  return ANSWER_STYLES.some((style) => style.id === stored) ? stored! : "balanced";
}

export function useAnswerStyle(): [string, (style: string) => void] {
  const [style, setStyle] = useState(readAnswerStyle);
  useEffect(() => {
    const sync = () => setStyle(readAnswerStyle());
    window.addEventListener(ANSWER_STYLE_EVENT, sync);
    window.addEventListener("storage", sync);
    return () => {
      window.removeEventListener(ANSWER_STYLE_EVENT, sync);
      window.removeEventListener("storage", sync);
    };
  }, []);
  const choose = useCallback((next: string) => {
    try {
      persistentStorage.setItem(ANSWER_STYLE_KEY, next);
    } catch {
      // The choice still holds for this session of the app.
    }
    setStyle(next);
    window.dispatchEvent(new CustomEvent(ANSWER_STYLE_EVENT));
  }, []);
  return [style, choose];
}

/** Whether Ask pauses for review or auto-runs read/search/Python capabilities on desktop. */
export const APPROVAL_MODE_KEY = "gunther:ask-approval-mode";
const APPROVAL_MODE_EVENT = "gunther:ask-approval-mode-changed";
// Holds the latest user choice when storage writes fail so the Auto brake still wins across composers/remounts.
let unsavedApprovalMode: ApprovalMode | null = null;

export function readApprovalMode(): ApprovalMode {
  if (unsavedApprovalMode !== null) return unsavedApprovalMode;
  try {
    return persistentStorage.getItem(APPROVAL_MODE_KEY) === "auto" ? "auto" : "ask";
  } catch {
    return "ask";
  }
}

export function writeApprovalMode(next: ApprovalMode): void {
  try {
    persistentStorage.setItem(APPROVAL_MODE_KEY, next);
    unsavedApprovalMode = null;
  } catch {
    unsavedApprovalMode = next;
  }
  window.dispatchEvent(new CustomEvent(APPROVAL_MODE_EVENT));
}

export function useApprovalMode(): [ApprovalMode, (mode: ApprovalMode) => void] {
  const [mode, setMode] = useState<ApprovalMode>(readApprovalMode);
  useEffect(() => {
    const sync = () => setMode(readApprovalMode());
    const onStorage = (event: StorageEvent) => {
      if (event.key !== null && event.key !== APPROVAL_MODE_KEY) return;
      unsavedApprovalMode = null;
      sync();
    };
    window.addEventListener(APPROVAL_MODE_EVENT, sync);
    window.addEventListener("storage", onStorage);
    return () => {
      window.removeEventListener(APPROVAL_MODE_EVENT, sync);
      window.removeEventListener("storage", onStorage);
    };
  }, []);
  const choose = useCallback((next: ApprovalMode) => {
    writeApprovalMode(next);
    setMode(next);
  }, []);
  return [mode, choose];
}
