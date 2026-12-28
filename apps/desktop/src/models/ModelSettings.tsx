import type { Effort, ModelProvider, ModelRole, ModelsOverview, ProviderKind, ProviderTestResult, WireApi } from "@gunther/contracts";
import { EFFORTS } from "@gunther/contracts";
import { Check, ChevronRight, CircleAlert, Plug, Plus, RefreshCw, Server, Trash2, TriangleAlert, X } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { knowledgeApi } from "../api";
import { ProviderKeyField, ServiceStatusBadge } from "../components/SettingsFields";
import { announceModelsChanged, EFFORT_NAMES, resolveEffort } from "./askModel";
import { isImeEvent } from "../shortcuts/ime";

const message = (reason: unknown, fallback: string) => reason instanceof Error ? reason.message : fallback;

interface ModelDraft {
  id: string;
  label: string;
  /** null: what Gunther knows about this model. */
  vision: boolean | null;
  dialect: string | null;
}

const protocolNames = {
  auto: "Auto",
  chat: "Chat Completions",
  responses: "OpenAI Responses",
  messages: "Anthropic Messages",
} satisfies Record<WireApi, string>;

interface ProviderDraft {
  api: WireApi;
  name: string;
  baseUrl: string;
  /** undefined: keep the saved key; "": remove it. */
  apiKey?: string | undefined;
  models: ModelDraft[];
}

const draftOf = (provider: ModelProvider): ProviderDraft => ({
  name: provider.name,
  api: provider.api ?? "auto",
  baseUrl: provider.baseUrl,
  models: provider.models.map((model) => ({
    id: model.id,
    label: model.label,
    vision: model.vision === model.visionBuiltIn ? null : model.vision,
    dialect: model.dialect === model.dialectBuiltIn ? null : model.dialect,
  })),
});

function providerOrigin(value: string) {
  try {
    const url = new URL(value.trim());
    return url.protocol === "http:" || url.protocol === "https:" ? url.origin : null;
  } catch {
    return null;
  }
}

const detectedProtocols = { chat: "Chat", responses: "Responses", messages: "Messages" };

function connectionProtocol(result: ProviderTestResult) {
  const probe = result.probe ?? result.toolProbe;
  const api = result.probedApi ?? probe?.probedApi ?? probe?.wireApi ?? result.wireApi;
  if (!api) return null;
  const fallback = result.nativeTools === false || probe?.nativeTools === false || probe?.ok === false;
  return detectedProtocols[api] + (fallback ? " · Text fallback" : "");
}

function ProviderEditor({ provider, overview, onOverview, onRemoved, onNotify }: {
  provider: ModelProvider;
  overview: ModelsOverview;
  onOverview: (next: ModelsOverview) => void;
  onRemoved: () => void;
  onNotify: (message: string) => void;
}) {
  const baseId = useId();
  const initial = draftOf(provider);
  const [draft, setDraft] = useState<ProviderDraft>(initial);
  const currentDraft = useRef(draft);
  currentDraft.current = draft;
  const [newModel, setNewModel] = useState("");
  const [available, setAvailable] = useState<string[] | null>(null);
  const [result, setResult] = useState<ProviderTestResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<"saving" | "testing" | "removing" | null>(null);
  const changed = JSON.stringify(draft) !== JSON.stringify(initial);
  const origin = providerOrigin(draft.baseUrl);
  const newServer = provider.keySet && origin !== null && origin !== providerOrigin(provider.baseUrl);
  const apiKey = newServer ? draft.apiKey?.trim() ?? "" : draft.apiKey;
  const needsKey = newServer && !provider.keyOptional && !apiKey;
  const urlProblem = origin ? null : "Use a full address starting with http:// or https://.";
  const blocked = busy !== null || Boolean(urlProblem) || needsKey;
  const known = new Map(provider.models.map((model) => [model.id, model]));

  const edit = (next: Partial<ProviderDraft>) => {
    setDraft((current) => {
      const updated = { ...current, ...next };
      if ("baseUrl" in next && providerOrigin(current.baseUrl) !== providerOrigin(updated.baseUrl)) {
        delete updated.apiKey;
      }
      return updated;
    });
    setResult(null);
    setError(null);
    if ("baseUrl" in next || "apiKey" in next || "api" in next) setAvailable(null);
  };
  const editModel = (id: string, next: Partial<ModelDraft>) => edit({ models: draft.models.map((model) => model.id === id ? { ...model, ...next } : model) });
  const addModel = (id: string) => {
    const clean = id.trim();
    if (!clean || /\s/.test(clean) || draft.models.some((model) => model.id === clean)) return;
    edit({ models: [...draft.models, { id: clean, label: "", vision: null, dialect: null }] });
    setNewModel("");
  };

  const input = {
    name: draft.name, baseUrl: draft.baseUrl.trim(), api: draft.api, models: draft.models,
    ...(apiKey !== undefined ? { apiKey } : {}),
  };

  const test = async (probeTools = false) => {
    if (blocked) return;
    setBusy("testing");
    setError(null);
    setResult(null);
    const testedDraft = JSON.stringify(draft);
    try {
      const tested = await knowledgeApi.testProvider(provider.id, probeTools ? { ...input, probeTools } : input);
      if (JSON.stringify(currentDraft.current) !== testedDraft) return;
      setResult(tested);
      setAvailable(tested.ok ? tested.available : null);
      if (tested.overview) onOverview(tested.overview);
    } catch (reason) {
      if (JSON.stringify(currentDraft.current) === testedDraft) setError(message(reason, "The connection could not be tested."));
    } finally {
      setBusy(null);
    }
  };

  const save = async () => {
    if (blocked || !changed) return;
    setBusy("saving");
    setError(null);
    try {
      const next = await knowledgeApi.updateProvider(provider.id, input);
      onOverview(next);
      announceModelsChanged();
      setDraft(draftOf(next.providers.find((item) => item.id === provider.id) ?? provider));
      onNotify(`${draft.name} saved.`);
    } catch (reason) {
      setError(message(reason, `${provider.name} could not be saved.`));
    } finally {
      setBusy(null);
    }
  };

  const remove = async () => {
    if (!window.confirm(`Remove ${provider.name}? Jobs that use its models move to another model.`)) return;
    setBusy("removing");
    try {
      onOverview(await knowledgeApi.removeProvider(provider.id));
      announceModelsChanged();
      onRemoved();
      onNotify(`${provider.name} removed.`);
    } catch (reason) {
      setError(message(reason, `${provider.name} could not be removed.`));
      setBusy(null);
    }
  };

  const offered = available?.filter((id) => !draft.models.some((model) => model.id === id)) ?? [];
  const protocol = result?.ok ? connectionProtocol(result) : null;
  const outcome = error
    ? <p className="service-outcome is-error" role="alert"><CircleAlert size={14} />{error}</p>
    : result
      ? <p className={`service-outcome ${result.ok ? result.warning ? "is-warning" : "is-ok" : "is-error"}`} role={result.ok ? "status" : "alert"}>
        {result.ok ? result.warning ? <TriangleAlert size={14} /> : <Check size={14} /> : <CircleAlert size={14} />}
        <span>
          {result.message}{result.ok && ` ${result.available.length} models offered.`}
          {protocol && <small>Protocol: {protocol}</small>}
          {result.warning && <small>{result.warning}</small>}
        </span>
      </p>
      : busy === "testing" ? <p className="service-outcome" role="status"><span className="gx-spinner" aria-hidden="true" />Connecting…</p> : null;

  return <form className="service-editor" noValidate onSubmit={(event) => { event.preventDefault(); void save(); }}>
    {provider.note && <p className="service-editor-lead">{provider.note}</p>}
    <div className="service-fields">
      <div className="service-field">
        <label htmlFor={`${baseId}-name`}>Name</label>
        <div className="service-control"><input id={`${baseId}-name`} type="text" value={draft.name} maxLength={60} onChange={(event) => edit({ name: event.target.value })} /></div>
      </div>
      <div className={`service-field ${urlProblem ? "has-problem" : ""}`}>
        <label htmlFor={`${baseId}-url`}>Base URL</label>
        <div className="service-control">
          <input id={`${baseId}-url`} className="is-mono" type="url" value={draft.baseUrl} spellCheck={false} aria-invalid={Boolean(urlProblem) || undefined} onChange={(event) => edit({ baseUrl: event.target.value })} />
          <small className={urlProblem ? "is-problem" : ""}>{urlProblem ?? "Where the provider accepts API requests."}</small>
        </div>
      </div>
      <div className="service-field">
        <label htmlFor={`${baseId}-protocol`}>Protocol</label>
        <div className="service-control gx-select-label">
          <select id={`${baseId}-protocol`} value={draft.api} onChange={(event) => edit({ api: event.target.value as WireApi })}>
            {Object.entries(protocolNames).map(([api, label]) => <option key={api} value={api}>{label}</option>)}
          </select>
          {draft.api === "auto" && provider.wireApi && !protocol && draft.baseUrl.trim() === provider.baseUrl && <small>Active: {protocolNames[provider.wireApi]}</small>}
        </div>
      </div>
      <div className="service-field">
        <label htmlFor={`${baseId}-key`}>API key{!newServer && provider.keySource === "environment" && draft.apiKey === undefined && <span className="service-source" title="Set in the backend's environment or .env file. A key saved here takes its place.">from .env</span>}</label>
        <div className="service-control">
          <ProviderKeyField provider={newServer ? { ...provider, keySet: false, keyHint: null } : provider}
            value={draft.apiKey} inputId={`${baseId}-key`} onChange={(apiKey) => edit({ apiKey })}
            {...(newServer && { describedBy: `${baseId}-key-change` })} />
          {newServer && <small id={`${baseId}-key-change`} className={needsKey ? "is-problem" : ""} role={needsKey ? "alert" : "note"}>
            {provider.keyOptional
              ? "Server changed. The saved key will be cleared. Leave blank for a keyless local server, or enter a new key."
              : "Changing the server address clears the saved key. Enter a key for the new server before testing or saving."}
          </small>}
        </div>
      </div>
      <div className="service-field">
        <label>Models</label>
        <div className="service-control">
          <div className="provider-models">
            {draft.models.map((model) => {
              const saved = known.get(model.id);
              const vision = model.vision ?? saved?.visionBuiltIn ?? false;
              return <div className="provider-model" key={model.id}>
                <input className="provider-model-label" type="text" value={model.label} placeholder={model.id} aria-label={`Name for ${model.id}`} onChange={(event) => editModel(model.id, { label: event.target.value })} />
                <code title={model.id}>{model.id}</code>
                <label className="provider-model-vision" title="Whether it can look at photos">
                  <input type="checkbox" checked={vision} onChange={(event) => editModel(model.id, { vision: event.target.checked === (saved?.visionBuiltIn ?? false) ? null : event.target.checked })} />
                  <span>Sees images</span>
                </label>
                <select aria-label={`Thinking setting for ${model.id}`} value={model.dialect ?? ""} onChange={(event) => editModel(model.id, { dialect: event.target.value || null })}>
                  <option value="">{saved ? `Built in: ${overview.dialects.find((dialect) => dialect.id === saved.dialectBuiltIn)?.label ?? "none"}` : "Automatic"}</option>
                  {overview.dialects.map((dialect) => <option key={dialect.id} value={dialect.id}>{dialect.label}</option>)}
                </select>
                <button type="button" className="gx-icon-button" aria-label={`Remove ${model.id}`} title="Remove" onClick={() => edit({ models: draft.models.filter((item) => item.id !== model.id) })}><X size={13} /></button>
              </div>;
            })}
            {draft.models.length === 0 && <p className="provider-models-empty">No models yet. Fetch the ones it offers, or type a model's id.</p>}
          </div>
          <div className="provider-model-add">
            <input type="text" className="is-mono" value={newModel} placeholder="Model id, e.g. glm-5.3-flash" spellCheck={false} aria-label="Model id to add" onChange={(event) => setNewModel(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter" && !isImeEvent(event)) { event.preventDefault(); addModel(newModel); } }} />
            <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={!newModel.trim()} onClick={() => addModel(newModel)}><Plus size={13} />Add</button>
            <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={blocked} onClick={() => void test()}><RefreshCw size={13} />Fetch models</button>
          </div>
          {available && <div className="provider-offered" aria-label="Models this provider offers">
            {offered.length === 0 ? <small>Every model it offers is already added.</small> : offered.slice(0, 60).map((id) => <button type="button" key={id} className="gx-chip" onClick={() => addModel(id)}><Plus size={12} /><span>{id}</span></button>)}
            {offered.length > 60 && <small>and {offered.length - 60} more; type an id to add it.</small>}
          </div>}
        </div>
      </div>
    </div>
    <footer className="service-editor-footer">
      <div className="service-outcome-slot" aria-live="polite">{outcome}</div>
      <div className="service-actions">
        <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm provider-remove" disabled={busy !== null} onClick={() => void remove()}><Trash2 size={13} />Remove</button>
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={blocked} onClick={() => void test(true)}><Plug size={13} />{busy === "testing" ? "Testing…" : "Test connection"}</button>
        {changed && <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={busy !== null} onClick={() => { setDraft(initial); setResult(null); setError(null); }}>Discard</button>}
        <button type="submit" className="gx-btn gx-btn-primary gx-btn-sm" disabled={!changed || blocked}>{busy === "saving" ? "Saving…" : "Save"}</button>
      </div>
    </footer>
  </form>;
}

function RoleRow({ role, overview, onSave }: { role: ModelRole; overview: ModelsOverview; onSave: (role: ModelRole["id"], choice: { model: string | null; effort: Effort }) => void }) {
  const id = useId();
  const current = overview.providers.flatMap((provider) => provider.models).find((model) => model.ref === role.model);
  return <div className={`model-role ${role.problem ? "has-problem" : ""}`}>
    <span className="model-role-name"><strong id={`${id}-label`}>{role.label}</strong><small>{role.description}</small></span>
    <div className="model-role-controls">
      <select aria-labelledby={`${id}-label`} value={role.model ?? ""} onChange={(event) => onSave(role.id, { model: event.target.value || null, effort: role.effort })}>
        {!role.model && <option value="">Choose a model</option>}
        {overview.providers.map((provider) => <optgroup key={provider.id} label={provider.name}>
          {provider.models.map((model) => <option key={model.ref} value={model.ref}>{model.label}{role.needsVision && !model.vision ? " (text only)" : ""}{provider.keySet || provider.keyOptional ? "" : " (needs a key)"}</option>)}
        </optgroup>)}
      </select>
      <select aria-label={`${role.label} thinking effort`} value={role.effort} disabled={!current || !current.levels.length} onChange={(event) => onSave(role.id, { model: role.model, effort: event.target.value as Effort })}>
        {EFFORTS.map((effort) => {
          const used = current ? resolveEffort(effort, current.levels) : null;
          return <option key={effort} value={effort}>{EFFORT_NAMES[effort]}{used && used.id !== effort ? ` (uses ${used.label})` : ""}</option>;
        })}
      </select>
    </div>
    {role.problem && <small className="model-role-problem"><CircleAlert size={12} />{role.problem}</small>}
  </div>;
}

/** Settings → Models: which model does each job, and the providers they come from. */
export function ModelSettings({ onNotify }: { onNotify: (message: string) => void }) {
  const [overview, setOverview] = useState<ModelsOverview | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);

  useEffect(() => {
    let active = true;
    void knowledgeApi.modelsOverview().then((next) => { if (active) setOverview(next); }).catch((reason) => {
      if (active) setProblem(message(reason, "Models could not be loaded."));
    });
    return () => { active = false; };
  }, []);

  const saveRole = async (role: ModelRole["id"], choice: { model: string | null; effort: Effort }) => {
    try {
      const next = await knowledgeApi.saveModelRoles({ [role]: choice });
      setOverview(next);
      announceModelsChanged();
      const chosen = next.providers.flatMap((provider) => provider.models.map((model) => ({ ...model, provider: provider.name }))).find((model) => model.ref === choice.model);
      const label = next.roles.find((item) => item.id === role)?.label ?? role;
      onNotify(chosen ? `${label} uses ${chosen.provider} · ${chosen.label}, ${EFFORT_NAMES[choice.effort]} effort.` : `${label} saved.`);
    } catch (reason) {
      onNotify(message(reason, "The job could not be saved."));
    }
  };

  const add = async (kind: ProviderKind) => {
    try {
      const before = new Set(overview?.providers.map((provider) => provider.id));
      const next = await knowledgeApi.addProvider({ kind });
      setOverview(next);
      announceModelsChanged();
      setAdding(false);
      setOpen(next.providers.find((provider) => !before.has(provider.id))?.id ?? null);
    } catch (reason) {
      onNotify(message(reason, "The provider could not be added."));
    }
  };

  return <section className="service-settings model-settings" aria-label="Models">
    {!overview && !problem && <div className="setting-row"><span><strong>Loading…</strong><small>Asking the local service which models are set up.</small></span></div>}
    {problem && <div className="setting-row is-problem"><span><strong><CircleAlert size={13} />Unavailable</strong><small>{problem}</small></span></div>}
    {overview && <>
      <div className="model-roles" role="group" aria-label="Used for">
        <div className="gx-menu-label">Used for{overview.roles.some((role) => role.problem) && <span className="model-roles-alert">{overview.roles.filter((role) => role.problem).length} need attention</span>}</div>
        {overview.roles.map((role) => <RoleRow key={role.id} role={role} overview={overview} onSave={(id, choice) => void saveRole(id, choice)} />)}
        <p className="model-roles-note">Ask can switch model and effort in any conversation; these are where new ones start.</p>
      </div>
      <div className="gx-menu-label model-providers-label">Providers</div>
      <ul className="service-list">
        {overview.providers.map((provider) => {
          const expanded = open === provider.id;
          const panelId = `provider-panel-${provider.id}`;
          return <li key={provider.id} className={`service-item ${expanded ? "is-open" : ""}`}>
            <button type="button" className="service-summary" aria-expanded={expanded} aria-controls={panelId} onClick={() => setOpen(expanded ? null : provider.id)}>
              <span className="service-icon" aria-hidden="true">{provider.kind === "compatible" ? <Server size={15} /> : <span className="provider-initial">{provider.name.slice(0, 1)}</span>}</span>
              <span className="service-heading"><strong>{provider.name}</strong><small>{provider.status.summary}{provider.models.length > 0 && provider.status.state !== "error" ? ` · ${provider.models.map((model) => model.label).join(", ")}` : ""}</small></span>
              <ServiceStatusBadge status={provider.status} />
              <ChevronRight size={15} className="service-chevron" aria-hidden="true" />
            </button>
            {expanded && <div id={panelId} className="service-panel">
              <ProviderEditor key={provider.id} provider={provider} overview={overview} onOverview={setOverview} onRemoved={() => setOpen(null)} onNotify={onNotify} />
            </div>}
          </li>;
        })}
        <li className="service-item provider-add">
          {!adding
            ? <button type="button" className="service-summary" onClick={() => setAdding(true)}><span className="service-icon" aria-hidden="true"><Plus size={15} /></span><span className="service-heading"><strong>Add provider</strong><small>DeepSeek, Kimi, GLM, Qwen, OpenAI, or your own server</small></span></button>
            : <div className="provider-presets" role="group" aria-label="Choose a provider">
              {overview.presets.map((preset) => <button type="button" key={preset.kind} className="gx-chip" onClick={() => void add(preset.kind)}>{preset.kind === "compatible" ? <Server size={14} aria-hidden="true" /> : <span className="provider-initial" aria-hidden="true">{preset.name.slice(0, 1)}</span>}<span>{preset.name}</span></button>)}
              <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={() => setAdding(false)}>Cancel</button>
            </div>}
        </li>
      </ul>
      {overview.fromEnvironment && import.meta.env.DEV && <p className="library-folder-note">These come from the backend’s .env (LLM_* or DEEPSEEK_* settings). Anything you change here is saved in Gunther’s own settings and takes their place.</p>}
      {!overview.persisted && <p className="library-folder-note">This backend has no settings file, so changes last until it restarts.</p>}
    </>}
  </section>;
}
