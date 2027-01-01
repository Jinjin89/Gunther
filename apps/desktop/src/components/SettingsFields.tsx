import type { ModelsOverview, SpeechOverview, TtsOverview, ModelProvider, ServiceCheck, ServiceState, SharedKeySource, SpeechModelCheck, SpeechProvider, TtsProvider } from "@gunther/contracts";
import { Check, ChevronRight, CircleAlert, Eye, EyeOff, KeyRound, Plug, Plus, Trash2, TriangleAlert, X } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { ApiRequestError, knowledgeApi } from "../api";
import { announceModelsChanged, registerSettingsDirtyGuard } from "../models/askModel";
import { isImeEvent } from "../shortcuts/ime";

const STATE_LABELS: Record<ServiceState, string> = {
  configured: "Set up",
  not_configured: "Not set up",
  error: "Needs attention",
  off: "Off",
};

export function ServiceStatusBadge({ status }: { status: { state: ServiceState; check: ServiceCheck | null } }) {
  const { state, check } = status;
  if (state === "configured" && check?.ok && check.warning) {
    return <span className="service-badge is-warning" title={check.warning}><TriangleAlert size={12} aria-hidden="true" />Connected · warning</span>;
  }
  const label = state === "configured" && check?.ok ? "Connected" : STATE_LABELS[state];
  return <span className={`service-badge is-${state}`}><i aria-hidden="true" />{label}</span>;
}

interface SecretFieldProps {
  inputId: string;
  label: string;
  describedBy?: string;
  placeholder: string;
  isSet: boolean;
  canReplace?: boolean;
  hint: string | null;
  /** undefined keeps the current key; an empty string removes it. */
  value: string | undefined;
  onChange: (value: string | undefined) => void;
}

export function SecretField({
  inputId, label, describedBy, placeholder, isSet, hint, value, onChange, canReplace = true,
}: SecretFieldProps) {
  const [visible, setVisible] = useState(false);
  const [replacing, setReplacing] = useState(false);
  useEffect(() => {
    setReplacing(false);
    setVisible(false);
  }, [hint, isSet]);

  if (isSet && !replacing && !value) {
    const removing = value === "";
    return <div className="service-secret-saved">
      <span className={`service-secret-mask ${removing ? "is-removing" : ""}`}>
        <KeyRound size={13} aria-hidden="true" />
        {removing ? "Removed when you save" : `•••• ${hint ?? "saved"}`}
      </span>
      {removing
        ? <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={() => onChange(undefined)}>Undo</button>
        : <>
          {canReplace && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => setReplacing(true)}>Replace</button>}
          <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={() => onChange("")}>Remove</button>
        </>}
    </div>;
  }

  return <div className="service-secret-input">
    <input
      id={inputId}
      type={visible ? "text" : "password"}
      value={value ?? ""}
      placeholder={placeholder}
      autoComplete="off"
      spellCheck={false}
      autoFocus={replacing}
      aria-describedby={describedBy}
      onChange={(event) => onChange(event.target.value || undefined)}
    />
    <button type="button" className="gx-icon-button" aria-label={visible ? `Hide ${label}` : `Show ${label}`} title={visible ? "Hide" : "Show"} onClick={() => setVisible((current) => !current)}>
      {visible ? <EyeOff size={14} /> : <Eye size={14} />}
    </button>
    {replacing && <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={() => { setVisible(false); setReplacing(false); onChange(undefined); }}>Cancel</button>}
  </div>;
}

type Provider = ModelProvider | SpeechProvider | TtsProvider;
type KeyedProvider = Pick<ModelProvider, "name" | "keySet" | "keyHint" | "keyOptional"> & {
  keySource?: ModelProvider["keySource"];
  keyShared?: boolean;
  sharedFrom?: SharedKeySource | null;
};

const sourceNames: Record<SharedKeySource["area"], string> = {
  models: "Models",
  transcription: "Transcription",
  read_aloud: "Read aloud",
};

export function sharedKeySummary(source?: SharedKeySource | null) {
  return source ? `Using ${source.providerName} key from ${sourceNames[source.area]}` : null;
}

function keyDescription(provider: KeyedProvider) {
  const shared = sharedKeySummary(provider.sharedFrom);
  const env = provider.keySource === "environment";
  if (shared) return env ? `${shared} · from .env` : shared;
  if (provider.keyShared) return "Using a shared key";
  return env ? "from .env" : null;
}

export function ProviderKeyField({ provider, ...input }: Omit<SecretFieldProps, "label" | "isSet" | "hint" | "placeholder"> & {
  provider: KeyedProvider;
}) {
  const source = keyDescription(provider);
  const placeholder = provider.keyShared && source ? source : (provider.keyOptional ? "Only if your server asks for one" : "Paste your key");
  return <>
    <SecretField {...input} label="API key" isSet={provider.keySet && provider.keySource !== "none"} hint={provider.keyHint} placeholder={placeholder} />
    {source && input.value === undefined && <small>{source}</small>}
  </>;
}

// Persisted checks are already bound to an effective credential by the service.
// Compare visible connection fields again for replies crossing provider edits.
export function sameConnection(current: Provider, tested: Provider) {
  if (current.id !== tested.id || current.kind !== tested.kind || current.baseUrl !== tested.baseUrl) return false;
  if (current.keySet !== tested.keySet || current.keyHint !== tested.keyHint) return false;
  if ("keyShared" in current && "keyShared" in tested && current.keyShared !== tested.keyShared) return false;
  if ("api" in current && "api" in tested && current.api !== tested.api) return false;
  return current.models.length === tested.models.length && current.models.every((item, index) => {
    const other = tested.models[index];
    if (item.id !== other?.id) return false;
    return !("dialect" in item && "dialect" in other) || item.dialect === other.dialect;
  });
}

type EditorState = { dirty: boolean; locked: boolean };
export interface EditorControls {
  onState: (state: EditorState) => void;
  onRemoved: () => void;
  onNotify: (message: string) => void;
}

export function ProviderListShell<P extends Provider, K extends string>({
  providers, presets, add, children, onNotify,
}: {
  providers: P[];
  presets: { kind: K; name: string }[];
  add: (kind: K) => Promise<{ providers: P[] }>;
  children: (provider: P, controls: EditorControls) => ReactNode;
  onNotify: (message: string) => void;
}) {
  const id = useId();
  const [open, setOpen] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [creating, setCreating] = useState(false);
  const [{ dirty, locked }, setState] = useState<EditorState>({ dirty: false, locked: false });
  const close = () => {
    setOpen(null);
    setState({ dirty: false, locked: false });
  };
  const switchTo = (next: string | null) => {
    const current = providers.find((provider) => provider.id === open);
    if (locked || creating) return false;
    if (dirty && current && !window.confirm(`Discard unsaved changes to ${current.name}?`)) return false;
    close();
    setOpen(next);
    setAdding(false);
    return true;
  };
  const create = async (kind: K) => {
    setCreating(true);
    try {
      const before = new Set(providers.map((provider) => provider.id));
      const next = await add(kind);
      setOpen(next.providers.find((item) => !before.has(item.id))?.id ?? null);
      setAdding(false);
    } catch (reason) {
      onNotify(reason instanceof Error ? reason.message : "The provider could not be added.");
    } finally {
      setCreating(false);
    }
  };

  return <>
    <div className="gx-menu-label model-providers-label">Providers</div>
    <ul className="service-list">
      {providers.map((provider) => {
        const expanded = open === provider.id;
        const panelId = `${id}-${provider.id}`;
        const source = keyDescription(provider);
        return <li key={provider.id} className={`service-item ${expanded ? "is-open" : ""}`}>
          <button type="button" className="service-summary" aria-expanded={expanded} aria-controls={panelId}
            disabled={locked || creating} onClick={() => switchTo(expanded ? null : provider.id)}>
            <span className="service-icon" aria-hidden="true"><span className="provider-initial">{provider.name.slice(0, 1)}</span></span>
            <span className="service-heading">
              <strong>{provider.name}</strong>
              <small>{provider.status.summary}{provider.models.length > 0 && provider.status.state !== "error" && ` · ${provider.models.map((model) => model.label).join(", ")}`}</small>
              {source && !expanded && <small>{source}</small>}
              {provider.note && !expanded && <small style={{ whiteSpace: "normal" }}>{provider.note}</small>}
            </span>
            <ServiceStatusBadge status={provider.status} />
            <ChevronRight size={15} className="service-chevron" aria-hidden="true" />
          </button>
          {expanded && <div id={panelId} className="service-panel">
            {children(provider, { onState: setState, onRemoved: close, onNotify })}
          </div>}
        </li>;
      })}
      <li className="service-item provider-add">
        {!adding
          ? <button type="button" className="service-summary" disabled={locked} onClick={() => { if (switchTo(null)) setAdding(true); }}>
            <span className="service-icon" aria-hidden="true"><Plus size={15} /></span>
            <span className="service-heading"><strong>Add provider</strong><small>{presets.map((preset) => preset.name).join(", ")}</small></span>
          </button>
          : <div className="provider-presets" role="group" aria-label="Choose a provider">
            {presets.map((preset) => <button type="button" key={preset.kind} className="gx-chip" disabled={creating} onClick={() => void create(preset.kind)}>
              <span className="provider-initial" aria-hidden="true">{preset.name.slice(0, 1)}</span><span>{preset.name}</span>
            </button>)}
            <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={creating} onClick={() => setAdding(false)}>Cancel</button>
          </div>}
      </li>
    </ul>
  </>;
}

function confirmProviderRemoval(providerName: string, affectedJobs: string[], sharedDependents: string[] = []) {
  const jobs = affectedJobs.length ? affectedJobs.join("\n") : "No jobs use this selection.";
  const keys = sharedDependents.length ? `\n\nAlso using this key: ${sharedDependents.join(", ")}. Check their access after removal.` : "";
  return window.confirm(`Remove ${providerName}?\n\n${jobs}${keys}`);
}

type Area = SharedKeySource["area"];
async function keyDependents(provider: Provider, area: Area) {
  if (!provider.keySet) return [];
  // Only the other two provider overviews know which keys they currently borrow.
  const readers = {
    transcription: () => knowledgeApi.speechOverview(),
    read_aloud: () => knowledgeApi.ttsOverview(),
  };
  const groups = await Promise.all(Object.entries(readers).filter(([key]) => key !== area).map(async ([key, read]) => {
    try {
      const { providers } = await read();
      return providers.filter((p) => p.sharedFrom?.area === area && p.sharedFrom.providerId === provider.id)
        .map((p) => `${sourceNames[key as Area]} · ${p.name}`);
    } catch {
      return [`${sourceNames[key as Area]} (could not check key sharing)`];
    }
  }));
  return groups.flat();
}

function providerOrigin(value: string) {
  try {
    const url = new URL(value.trim());
    return !url.username && !url.password && (url.protocol === "http:" || url.protocol === "https:") ? url.origin : null;
  } catch {
    return null;
  }
}


export interface ProviderDraft {
  name: string;
  baseUrl: string;
  apiKey?: string | undefined;
  models: { id: string; label: string }[];
}

export const voiceDraft = (provider: SpeechProvider | TtsProvider): ProviderDraft => ({
  name: provider.name,
  baseUrl: provider.baseUrl,
  models: provider.models.map(({ id, label }) => ({ id, label })),
});

interface TestResult extends ServiceCheck {
  modelChecks?: SpeechModelCheck[];
  available?: string[];
  details?: ReactNode;
}

interface EditorFields<D extends ProviderDraft> {
  draft: D;
  edit: (patch: Partial<D>) => void;
  newModel: string;
  setNewModel: (id: string) => void;
  removeModel: (id: string) => void;
  blocked: boolean;
  result: TestResult | null;
  available: string[] | null;
  test: (action?: string) => Promise<void>;
  testing: string | null;
}

function ConnectionResult({ result }: { result: TestResult }) {
  const { ok, warning, message, modelChecks, details } = result;
  return <>
    <p className={`service-outcome ${!ok ? "is-error" : warning ? "is-warning" : "is-ok"}`} role={ok ? "status" : "alert"}>
      {ok ? warning ? <TriangleAlert size={14} /> : <Check size={14} /> : <CircleAlert size={14} />}
      <span>{message}{details}{warning && <small>{warning}</small>}</span>
    </p>
    {Array.isArray(modelChecks) && modelChecks.map((model) => <p key={model.id} className={`service-outcome ${!model.ok ? "is-error" : model.warning ? "is-warning" : "is-ok"}`}>
      <span><strong>{model.id} · {model.ok ? "Connected" : "Failed"}</strong>{model.message}{model.warning && <small>{model.warning}</small>}</span>
    </p>)}
  </>;
}

/** Submitted changes keep saving after navigation. Further typing can leave a separate draft. */
export function useSaveGuard(
  discard: string | null, saving: string | null,
  onNotify: (message: string) => void, setError: (message: string) => void,
  revision?: { readonly current: number },
) {
  const mounted = useRef(false);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useLayoutEffect(() => {
    if (discard) return registerSettingsDirtyGuard(() =>
      revision ? { message: discard, revision: revision.current } : discard,
    );
  }, [discard, revision]);
  useLayoutEffect(() => {
    if (saving) return registerSettingsDirtyGuard(() => ({ message: saving, saving: true }));
  }, [saving]);

  return (message: string) => {
    if (mounted.current) setError(message);
    else onNotify(message);
  };
}

type Submission<D> = Omit<D, "apiKey"> & { apiKey?: string };

interface EditorProps<P extends Provider, D extends ProviderDraft, R extends RoleOverview> {
  provider: P;
  providers: P[];
  roles: { id: string; label: string; model: string | null; needsVision?: boolean }[];
  area: Area;
  controls: EditorControls;
  draftOf: (provider: P) => D;
  writeProviders: ProviderWrite<R>;
  onSave: (draft: Submission<D>) => Promise<R>;
  onRemove: () => Promise<void>;
  onTest?: (draft: Submission<D>, action: string) => Promise<TestResult | null>;
  children: (fields: EditorFields<D>) => ReactNode;
}

export function ProviderEditorShell<P extends Provider, D extends ProviderDraft, R extends RoleOverview>({
  provider, providers, roles, area, controls, draftOf, writeProviders, onSave, onRemove, onTest, children,
}: EditorProps<P, D, R>) {
  const id = useId();
  const initial = draftOf(provider);
  const editBase = useRef(initial);
  // Keep only local edits so a background refresh can replace untouched provider fields.
  const [edits, setEdits] = useState<Partial<D>>({});
  const draft = { ...initial, ...edits };
  const [newModel, setNewModel] = useState("");
  const [testing, setTesting] = useState<string | null>(null);
  const [busy, setBusy] = useState<"checking" | "saving" | "removing" | null>(null);
  const [removingConfirmed, setRemovingConfirmed] = useState(false);
  const [result, setResult] = useState<TestResult | null>(null);
  // The directory belongs to the connection. Editing a model keeps the other offers.
  const [available, setCatalog] = useState<string[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reset, setReset] = useState(0);
  const editRevision = useRef(0);
  const changed = JSON.stringify(draft) !== JSON.stringify(initial);
  const dirty = changed || Boolean(newModel);
  const { onState, onRemoved, onNotify } = controls;
  const reportFailure = useSaveGuard(
    dirty && busy !== "saving" && !removingConfirmed ? `Discard unsaved changes to ${provider.name}?` : null,
    busy === "saving" ? `Changes to ${provider.name} are still saving.`
      : removingConfirmed ? `${provider.name} is still being removed.` : null,
    onNotify, setError, editRevision,
  );
  // Key sharing checks may outlive the role selection visible when Remove was clicked.
  const mounted = useRef(false);
  const confirmedRemovals = useRef(new Map<string, string>());
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useEffect(() => onState({ dirty, locked: busy !== null }), [dirty, busy, onState]);

  const origin = providerOrigin(draft.baseUrl);
  const urlProblem = origin ? null : "Use a full address starting with http:// or https://.";
  const moved = origin !== providerOrigin(provider.baseUrl);
  const clearsKey = (values: D, target: P) => providerOrigin(values.baseUrl) !== providerOrigin(target.baseUrl)
    && (target.keySet || ("keyShared" in target && target.keyShared));
  const requiresKey = (values: D, target: P) =>
    area === "models" && clearsKey(values, target) && !target.keyOptional && !values.apiKey?.trim();
  const clearKey = clearsKey(draft, provider);
  const needsKey = requiresKey(draft, provider);
  const blocked = Boolean(urlProblem) || needsKey || busy !== null || testing !== null;
  const submission = (values: D, target: P) => {
    const { apiKey: typed, ...settings } = values;
    const key = clearsKey(values, target) ? typed?.trim() ?? "" : typed;
    return { ...settings, baseUrl: values.baseUrl.trim(), ...(key !== undefined ? { apiKey: key } : {}) };
  };
  const invalidate = () => {
    editRevision.current += 1;
    setResult(null);
    setError(null);
  };
  const edit = (patch: Partial<D>) => {
    if (!changed) editBase.current = initial;
    if ("apiKey" in patch || "baseUrl" in patch || "api" in patch) setCatalog(null);
    invalidate();
    setEdits((current) => {
      const updated = { ...(changed ? current : {}), ...patch };
      // A field restored by hand should follow the next saved overview again.
      for (const key of Object.keys(updated) as (keyof D)[]) {
        if (JSON.stringify(updated[key]) === JSON.stringify(initial[key])) delete updated[key];
      }
      const baseUrl = patch.baseUrl ?? draft.baseUrl;
      if (providerOrigin(draft.baseUrl) !== providerOrigin(baseUrl)) {
        delete updated.apiKey;
      }
      // Keep a typed credential bound to the address the user entered it for.
      if (updated.apiKey !== undefined) updated.baseUrl ??= baseUrl;
      return updated;
    });
  };
  const restore = () => {
    setCatalog(null);
    invalidate();
    setEdits({});
    setNewModel("");
    confirmedRemovals.current.clear();
    // Drop password visibility and replacement state, even for an unchanged key hint.
    setReset((count) => count + 1);
  };

  const affected = (refs: string[], settled?: typeof roles) => (settled ?? roles).filter((role) => {
    // Preview the live choice when staging. Final confirmation uses the committed snapshot.
    const pending = settled ? undefined : roleDrafts.get(`${roleArea[area]}:${role.id}`)?.model;
    const ref = pending === undefined ? role.model : pending;
    return ref !== null && refs.includes(ref);
  });
  const impact = (jobs: typeof roles, modelId?: string, directory: Provider[] = providers) => {
    const remaining = directory.flatMap((item) => {
      const models = item.id !== provider.id ? item.models
        : modelId === undefined ? [] : draft.models.filter((model) => model.id !== modelId);
      return models.map((model) => {
        const saved = item.models.find((choice) => choice.id === model.id);
        const vision = "vision" in model ? model.vision : undefined;
        const builtIn = saved && "visionBuiltIn" in saved && saved.visionBuiltIn;
        return { name: model.label || model.id, vision: vision ?? builtIn };
      });
    });
    return jobs.map((role) => {
      const first = role.needsVision ? remaining.find((model) => model.vision) ?? remaining[0] : remaining[0];
      const effect = area === "transcription" ? "unassigned until you choose a model"
        : area === "read_aloud" ? first ? `moves to the first remaining voice (${first.name})` : "turns Off"
          : first ? `moves to a remaining model (${first.name})` : "unassigned until you add a model";
      return `${role.label} — ${effect}${modelId === undefined ? "" : " when you save"}`;
    });
  };
  const confirmModelRemoval = (model: { id: string; ref: string }, settled?: RoleOverview) => {
    const jobs = affected([model.ref], settled?.roles);
    const lines = impact(jobs, model.id, settled?.providers);
    const summary = lines.join("\n");
    if (confirmedRemovals.current.get(model.id) === summary) return true;
    if (!confirmProviderRemoval(model.id, lines)) return false;
    confirmedRemovals.current.set(model.id, summary);
    return true;
  };
  const removeModel = (modelId: string) => {
    const model = provider.models.find((item) => item.id === modelId);
    if (model && !confirmModelRemoval(model)) return;
    edit({ models: draft.models.filter((item) => item.id !== modelId) } as Partial<D>);
  };
  const remove = async () => {
    if (busy) return;
    setBusy("removing");
    setError(null);
    try {
      const dependents = await keyDependents(provider, area);
      if (!mounted.current) return;
      const settled = await awaitAreaWrites(roleArea[area]);
      if (!mounted.current || !settled) return;
      const directory = settled.providers;
      const target = directory.find((item) => item.id === provider.id);
      if (!target) return;
      const jobs = affected(target.models.map((model) => model.ref), settled.roles);
      if (!confirmProviderRemoval(target.name, impact(jobs, undefined, directory), dependents)) return;
      setRemovingConfirmed(true);
      await onRemove();
      onRemoved();
      onNotify(`${provider.name} removed.`);
    } catch (reason) {
      reportFailure(reason instanceof Error ? reason.message : "The provider could not be removed.");
    } finally {
      setRemovingConfirmed(false);
      setBusy(null);
    }
  };
  const save = async () => {
    if (blocked || !changed || newModel.trim()) return;
    const removing = edits.models && provider.models.some((model) =>
      !draft.models.some((item) => item.id === model.id),
    );
    setError(null);
    setBusy(removing ? "checking" : "saving");
    try {
      // The queue owns the settled directory, including any commit recovered after a lost reply.
      const reply = await writeProviders((current) => {
        const target = current.providers.find((item): item is P =>
          item.id === provider.id && item.kind === provider.kind,
        );
        if (!target) {
          reportFailure("The provider has been removed. Review your settings.");
          return null;
        }
        const latest = draftOf(target);
        const values = { ...latest, ...edits };
        const addressChanged = latest.baseUrl !== editBase.current.baseUrl
          && (edits.models || edits.baseUrl !== undefined) && latest.baseUrl !== edits.baseUrl;
        const directory = JSON.stringify(latest.models);
        const modelsChanged = edits.models && directory !== JSON.stringify(editBase.current.models)
          && directory !== JSON.stringify(edits.models);
        if (addressChanged || modelsChanged) {
          reportFailure("The saved connection or model list changed. Discard your draft and review the saved provider.");
          return null;
        }
        if (requiresKey(values, target)) {
          reportFailure("Enter a key for the new server before saving.");
          return null;
        }
        const kept = new Set(values.models.map((model) => model.id));
        for (const model of target.models) {
          if (kept.has(model.id)) continue;
          if (!mounted.current || !confirmModelRemoval(model, current)) return null;
        }
        setBusy("saving");
        return onSave(submission(values, target));
      });
      if (!reply) return;
      const saved = reply.providers.find((item) => item.id === provider.id);
      if (saved) restore();
      onNotify(`${saved?.name ?? draft.name} saved.`);
    } catch (reason) {
      reportFailure(reason instanceof Error ? reason.message : "The provider could not be saved.");
    } finally {
      setBusy(null);
    }
  };
  const test = async (action = "connection") => {
    if (!onTest || blocked) return;
    const submitted = editRevision.current;
    setTesting(action);
    setCatalog(null);
    setResult(null);
    setError(null);
    try {
      const checked = await onTest(submission(draft, provider), action);
      if (checked && editRevision.current === submitted) {
        setResult(checked);
        setCatalog(checked.ok ? checked.available ?? null : null);
      }
    } catch (reason) {
      if (editRevision.current === submitted) setError(reason instanceof Error ? reason.message : "The connection could not be tested.");
    } finally {
      setTesting(null);
    }
  };

  const fields = {
    draft, edit, newModel, removeModel, blocked, result, available, test, testing,
    setNewModel: (value: string) => {
      editRevision.current += 1;
      setNewModel(value);
    },
  };
  const check = provider.status.check;
  const keyProvider = moved ? { ...provider, keySet: false, keySource: "none" as const, keyShared: false, sharedFrom: null } : provider;
  const acceptsKey = !("acceptsApiKey" in provider) || provider.acceptsApiKey;
  const showKey = acceptsKey || (provider.keySet && !moved);

  return <div className="service-editor">
    {provider.note && <p className="service-editor-lead">{provider.note}</p>}
    {check && !result && !testing && <div className="service-editor-lead">
      <ConnectionResult result={{
        ...check,
        modelChecks: "models" in check && Array.isArray(check.models) ? check.models : [],
      }} />
      <small>Last checked <time dateTime={check.checkedAt}>{new Date(check.checkedAt).toLocaleString()}</time></small>
    </div>}
    <fieldset disabled={busy !== null} aria-label={provider.name} style={{ border: 0, margin: 0, padding: 0, minWidth: 0 }}>
      <div className="service-fields">
        <div className="service-field">
          <label htmlFor={`${id}-name`}>Name</label>
          <div className="service-control">
            <input id={`${id}-name`} type="text" maxLength={60} value={draft.name} onChange={(event) => edit({ name: event.target.value } as Partial<D>)} />
          </div>
        </div>
        <div className={`service-field ${urlProblem ? "has-problem" : ""}`}>
          <label htmlFor={`${id}-url`}>{area === "models" ? "Base URL" : "Address"}</label>
          <div className="service-control">
            <input id={`${id}-url`} className="is-mono" type="url" value={draft.baseUrl} spellCheck={false}
              aria-invalid={Boolean(urlProblem) || undefined} onChange={(event) => edit({ baseUrl: event.target.value } as Partial<D>)} />
            <small className={urlProblem ? "is-problem" : ""}>{urlProblem ?? "Where the provider accepts API requests."}</small>
          </div>
        </div>
        {showKey && <div className="service-field">
          <label htmlFor={`${id}-key`}>API key</label>
          <div className="service-control">
            <ProviderKeyField key={reset} provider={keyProvider} canReplace={acceptsKey} inputId={`${id}-key`} value={draft.apiKey}
              onChange={(apiKey) => edit({ apiKey } as Partial<D>)} {...(clearKey && { describedBy: `${id}-key-change` })} />
            {clearKey && <small id={`${id}-key-change`} className={needsKey ? "is-problem" : ""} role={needsKey ? "alert" : "note"}>
              {area !== "models" ? "The new server needs its own key or a shared key from the same server." : provider.keyOptional
              ? "Server changed. The saved key will be cleared. Leave blank for a keyless local server, or enter a new key."
              : "Changing the server address clears the saved key. Enter a key for the new server before testing or saving."}
            </small>}
          </div>
        </div>}
        {children(fields)}
      </div>
    </fieldset>
    <footer className="service-editor-footer" style={{ flexWrap: "wrap" }}>
      <div className="service-outcome-slot" aria-live="polite">
        {dirty && <p className="service-outcome">Unsaved changes</p>}
        {newModel.trim() && <small>Add or clear the model ID before saving.</small>}
        {error && <p className="service-outcome is-error" role="alert"><CircleAlert size={14} />{error}</p>}
        {result && <ConnectionResult result={result} />}
      </div>
      <div className="service-actions" style={{ flexWrap: "wrap" }}>
        <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm provider-remove" disabled={busy !== null || testing !== null} onClick={() => void remove()}>
          <Trash2 size={13} />Remove
        </button>
        {onTest && area !== "read_aloud" && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={blocked} onClick={() => void test()}>
          <Plug size={13} />{testing ? "Testing…" : "Test connection"}
        </button>}
        <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={!dirty || busy !== null} onClick={restore}>Discard</button>
        <button type="button" className="gx-btn gx-btn-primary gx-btn-sm" disabled={!changed || blocked || Boolean(newModel.trim())} onClick={() => void save()}>
          {busy === "saving" ? "Saving…" : "Save"}
        </button>
      </div>
    </footer>
  </div>;
}

export function VoiceModels({ fields, custom = true, samples = false }: {
  fields: EditorFields<ProviderDraft>;
  custom?: boolean;
  samples?: boolean;
}) {
  const { draft, edit, removeModel, newModel, setNewModel, testing, test, blocked } = fields;
  const add = () => {
    const id = newModel.trim();
    if (!id || /\s/.test(id) || draft.models.some((model) => model.id === id)) return;
    edit({ models: [...draft.models, { id, label: "" }] });
    setNewModel("");
  };
  return <div className="service-field">
    <label>Models</label>
    <div className="service-control">
      <div className="provider-models">
        {draft.models.map((model) => <div className="provider-model" key={model.id}>
          <input className="provider-model-label" type="text" value={model.label} placeholder={model.id} aria-label={`Name for ${model.id}`}
            onChange={(event) => edit({ models: draft.models.map((item) => item.id === model.id ? { ...item, label: event.target.value } : item) })} />
          <code title={model.id}>{model.id}</code>
          {samples && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" aria-label={`Test voice ${model.id}`}
            disabled={blocked} onClick={() => void test(model.id)}>{testing === model.id ? "Testing…" : "Test voice"}</button>}
          {custom && <button type="button" className="gx-icon-button" aria-label={`Remove ${model.id}`} title="Remove" onClick={() => removeModel(model.id)}><X size={13} /></button>}
        </div>)}
        {!draft.models.length && <p className="provider-models-empty">No models yet. Type a model ID to add one.</p>}
      </div>
      {custom && <div className="provider-model-add">
        <input type="text" className="is-mono" value={newModel} spellCheck={false} aria-label="Model id to add"
          onChange={(event) => setNewModel(event.target.value)}
          onKeyDown={(event) => { if (event.key === "Enter" && !isImeEvent(event)) { event.preventDefault(); add(); } }} />
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={!newModel.trim()} onClick={add}><Plus size={13} />Add</button>
      </div>}
    </div>
  </div>;
}


type RoleArea = keyof AreaOverviews;
type RoleKey = `${RoleArea}:${string}`;
const roleArea: Record<Area, RoleArea> = {
  models: "models",
  transcription: "speech",
  read_aloud: "tts",
};

interface AreaOverviews {
  models: ModelsOverview;
  speech: SpeechOverview;
  tts: TtsOverview;
}
type RoleOverview = AreaOverviews[RoleArea];

function hasModel(providers: RoleOverview["providers"], ref: string) {
  return providers.some((provider) => provider.models.some((model) => model.ref === ref));
}

// Committed choices and queued edits have different lifetimes. A tab can close during either write.
const committed: Partial<AreaOverviews> = {};
const revisions = { models: 0, speech: 0, tts: 0 };
// Each request retains its starting map. Only a new check replaces the map.
type CheckSnapshot = ReadonlyMap<string, number>;
const providerCheckSeq: Record<RoleArea, CheckSnapshot> = {
  models: new Map(), speech: new Map(), tts: new Map(),
};
const verificationFailure = "The previous save may have succeeded. We couldn’t verify the saved settings. Retry to continue.";
const verificationPending = "The last save is unverified. Checking saved settings…";
const areaChain: Record<RoleArea, Promise<void>> = {
  models: Promise.resolve(), speech: Promise.resolve(), tts: Promise.resolve(),
};
const baselineStale: Record<RoleArea, boolean> = { models: false, speech: false, tts: false };
const areaReader: Partial<Record<RoleArea, () => Promise<RoleOverview>>> = {};
const recovery: Partial<Record<RoleArea, Promise<void>>> = {};
type AreaSubscriber = (event?: "publish" | "verification") => void;
const areaSubscribers: Record<RoleArea, Set<AreaSubscriber>> = {
  models: new Set(), speech: new Set(), tts: new Set(),
};

function publishOverview<A extends RoleArea>(area: A, next: AreaOverviews[A]) {
  committed[area] = next;
  for (const refresh of areaSubscribers[area]) refresh("publish");
  return next;
}

function verificationStatus(area: RoleArea) {
  if (!baselineStale[area]) return null;
  return recovery[area] ? verificationPending : verificationFailure;
}

function notifyVerification(area: RoleArea) {
  for (const refresh of areaSubscribers[area]) refresh("verification");
}

// Only connection tests completed after this operation began can supersede its status.
function preserveChecks<A extends RoleArea>(area: A, next: AreaOverviews[A], started: CheckSnapshot): AreaOverviews[A] {
  const current = committed[area];
  const checks = providerCheckSeq[area];
  if (!current || checks === started) return next;
  const providers = next.providers.map((provider) => {
    if (checks.get(provider.id) === started.get(provider.id)) return provider;
    const checked = current.providers.find((item) => sameConnection(item, provider));
    return checked ? { ...provider, status: checked.status } : provider;
  });
  return { ...next, providers };
}

// Consumers outside Settings need both acknowledged saves and commits confirmed by recovery.
function publishSaved<A extends RoleArea>(area: A, reply: AreaOverviews[A], checks: CheckSnapshot) {
  const next = publishOverview(area, preserveChecks(area, reply, checks));
  announceModelsChanged();
  return next;
}

// A lost reply can hide a successful commit. Confirmation and queued edits share the same recovery read.
function recoverBaseline(area: RoleArea) {
  if (!baselineStale[area]) return;
  if (recovery[area]) return recovery[area];
  recovery[area] = Promise.resolve().then(async () => {
    try {
      const read = areaReader[area];
      if (!read) throw new Error("Settings are not loaded.");
      const checks = providerCheckSeq[area];
      const next = await read();
      baselineStale[area] = false;
      publishSaved(area, next, checks);
    } catch {
      throw new Error(verificationFailure);
    } finally {
      delete recovery[area];
    }
  });
  // Immediate recovery also runs without an awaiting caller. All callers see the same rejection.
  void recovery[area].catch(() => notifyVerification(area));
  notifyVerification(area);
  return recovery[area];
}

/** One FIFO for every mutation of an area's overview. A rejected request only fails its submitter. */
function trackAreaWrite<T>(area: RoleArea, work: () => Promise<T>, source: () => void): Promise<T> {
  if (baselineStale[area] && !recovery[area]) return Promise.reject(new Error(verificationFailure));
  revisions[area] += 1;
  let uncertain = false;
  const result = areaChain[area].then(async () => {
    await recoverBaseline(area);
    try {
      return await work();
    } catch (reason) {
      if (!(reason instanceof ApiRequestError && reason.status >= 400 && reason.status < 500)) {
        uncertain = true;
        baselineStale[area] = true;
      }
      throw reason;
    }
  });
  const settle = () => {
    revisions[area] += 1;
    if (areaChain[area] !== tail) return;
    if (baselineStale[area]) {
      // A failed recovery stays blocked for Retry. Only a lost mutation reply starts an automatic read.
      if (uncertain) recoverBaseline(area);
      return;
    }
    for (const refresh of areaSubscribers[area]) {
      if (refresh !== source) refresh();
    }
  };
  const tail = result.then(settle, settle);
  areaChain[area] = tail;
  return result;
}

async function awaitAreaWrites<A extends RoleArea>(area: A) {
  let tail: Promise<void>;
  do {
    tail = areaChain[area];
    await tail;
    if (tail === areaChain[area]) await recoverBaseline(area);
  } while (tail !== areaChain[area]);
  return committed[area];
}

export type ProviderWrite<T> = (work: (current: T) => Promise<T> | null) => Promise<T | null>;
export type RoleWrite<T> = (id: string, work: (current: T) => Promise<T>) => Promise<T | null>;

/** Keep the latest complete service reply. Drafts live in the fields that own them. */
export function useAreaOverview<A extends RoleArea>(area: A, read: () => Promise<AreaOverviews[A]>, fallback: string) {
  type T = AreaOverviews[A];
  const [overview, setOverview] = useState<T | null>(null);
  const [unverified, setUnverified] = useState(() => verificationStatus(area));
  const [problem, setProblem] = useState<string | null>(null);
  const reload = useRef<AreaSubscriber>(() => {});

  useEffect(() => {
    let active = true;
    let loading = false;
    let ready = false;
    areaReader[area] = read;
    const load = async () => {
      if (loading) return;
      loading = true;
      while (active) {
        const revision = revisions[area];
        try {
          const recovering = baselineStale[area];
          const settled = await awaitAreaWrites(area);
          if (!active) return;
          if (revision !== revisions[area]) continue;
          const checks = providerCheckSeq[area];
          const next = recovering && settled ? settled : await read();
          if (!active) return;
          if (revision !== revisions[area]) continue;
          ready = true;
          publishOverview(area, preserveChecks(area, next, checks));
        } catch (reason) {
          if (!active) return;
          if (revision !== revisions[area]) continue;
          // A successful Retry from another pane can also complete this pane’s first load.
          if (baselineStale[area]) ready = true;
          else setProblem(reason instanceof Error ? reason.message : fallback);
        }
        loading = false;
        return;
      }
    };
    const refresh: AreaSubscriber = (event) => {
      setUnverified(verificationStatus(area));
      if (!event) void load();
      else if (event === "publish" && ready) {
        setOverview(committed[area] ?? null);
        setProblem(null);
      }
    };
    reload.current = refresh;
    areaSubscribers[area].add(refresh);
    refresh();
    return () => {
      active = false;
      areaSubscribers[area].delete(refresh);
    };
  }, [area, read, fallback]);

  const updateOverview = (updater: (current: T) => T) => {
    const current = committed[area];
    if (!current) return;
    const next = updater(current);
    const changed = next.providers.filter((provider) => {
      const prior = current.providers.find((item) => item.id === provider.id);
      return prior && prior.status.check !== provider.status.check;
    });
    if (!changed.length) return;
    const checks = new Map(providerCheckSeq[area]);
    for (const { id } of changed) checks.set(id, (checks.get(id) ?? 0) + 1);
    providerCheckSeq[area] = checks;
    revisions[area] += 1;
    publishOverview(area, next);
  };

  function writeArea(work: (current: T) => Promise<T>, merge?: (current: T, reply: T) => T): Promise<T>;
  function writeArea(work: (current: T) => Promise<T> | null): Promise<T | null>;
  function writeArea(work: (current: T) => Promise<T> | null, merge?: (current: T, reply: T) => T) {
    return trackAreaWrite(area, async () => {
      // A provider editor may cancel before sending if recovery changed the impact.
      const checks = providerCheckSeq[area];
      const pending = work(committed[area]!);
      if (!pending) return null;
      const next = await pending;
      return publishSaved(area, merge ? merge(committed[area]!, next) : next, checks);
    }, reload.current);
  }
  const writeRole: RoleWrite<T> = (id, work) => trackAreaWrite(area, async () => {
    const checks = providerCheckSeq[area];
    const next = await work(committed[area]!);
    const job = next.roles.find((item) => item.id === id);
    if (job?.model && !hasModel(next.providers, job.model)) {
      reload.current();
      return null;
    }
    return publishSaved(area, next, checks);
  }, reload.current);

  const retryRecovery = () => {
    if (baselineStale[area] && !recovery[area]) reload.current();
  };
  return { overview, updateOverview, problem, unverified, retryRecovery, writeRole, writeArea };
}

/** Keep unverified assignments visible with an explanation and pause changes until a fresh read. */
export function SettingsAreaControls({ unverified, retryRecovery, children }: {
  unverified: string | null;
  retryRecovery: () => void;
  children: ReactNode;
}) {
  return <>
    {unverified && <div role="alert" className="setting-row is-problem">
      <span><strong>Settings unverified</strong><small>{unverified}</small></span>
      <button type="button" className="gx-btn gx-btn-primary gx-btn-sm" disabled={unverified === verificationPending}
        onClick={retryRecovery}>Retry</button>
    </div>}
    <fieldset disabled={unverified !== null} style={{ display: "contents" }}>{children}</fieldset>
  </>;
}

// Only edits are optimistic. Compose the submitted choice from the last committed role
// at execution time, including changes inherited from a different job.
const roleDrafts = new Map<RoleKey, { model?: string | null | undefined }>();
const draftSubscribers = new Set<() => void>();

function subscribeDrafts(refresh: () => void) {
  draftSubscribers.add(refresh);
  return () => { draftSubscribers.delete(refresh); };
}

function publishDraft(key: RoleKey, draft: { model?: string | null | undefined } | null) {
  if (draft) roleDrafts.set(key, draft);
  else roleDrafts.delete(key);
  draftSubscribers.forEach((refresh) => refresh());
}

export function useRoleChoice<C extends { model?: string | null }, R extends RoleOverview>(
  area: RoleArea, role: R["roles"][number], providers: RoleOverview["providers"],
  choiceOf: (job: R["roles"][number]) => C,
  write: (choice: C) => Promise<R>,
  writeRole: RoleWrite<R>,
  onSuccess: (next: R) => void,
  onError: (reason: unknown) => void,
) {
  const key: RoleKey = `${area}:${role.id}`;
  const draft = useSyncExternalStore(subscribeDrafts, () => roleDrafts.get(key) as Partial<C> | undefined);
  const available = (changes: Partial<C> | undefined) =>
    changes?.model && !hasModel(providers, changes.model) ? undefined : changes;
  const saved = choiceOf(role);
  const update = (patch: Partial<C> | ((latest: C) => C)) => {
    const pending = available(roleDrafts.get(key) as Partial<C> | undefined);
    const edits = typeof patch === "function" ? patch({ ...saved, ...pending }) : { ...pending, ...patch };
    publishDraft(key, edits);
    const submit = async () => {
      try {
        const response = await writeRole(role.id, (current) => {
          const latest = current.roles.find((item) => item.id === role.id) ?? role;
          return write({ ...choiceOf(latest), ...edits });
        });
        if (response && roleDrafts.get(key) === edits) onSuccess(response);
      } catch (reason) {
        if (roleDrafts.get(key) === edits) onError(reason);
      } finally {
        if (roleDrafts.get(key) === edits) publishDraft(key, null);
      }
    };
    void submit();
  };
  return [{ ...saved, ...available(draft) }, update] as const;
}
