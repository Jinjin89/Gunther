import type { Effort, ModelProvider, ModelRole, ModelsOverview, ProviderTestResult, WireApi } from "@gunther/contracts";
import { EFFORTS } from "@gunther/contracts";
import { CircleAlert, Plus, RefreshCw, X } from "lucide-react";
import { useId } from "react";
import { knowledgeApi } from "../api";
import {
  ProviderEditorShell, ProviderListShell, sameConnection, useRoleChoice, type EditorControls,
  SettingsAreaControls, useAreaOverview, type ProviderWrite, type RoleWrite,
} from "../components/SettingsFields";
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

const detectedProtocols = { chat: "Chat", responses: "Responses", messages: "Messages" };

function connectionProtocol(result: ProviderTestResult) {
  const probe = result.probe ?? result.toolProbe;
  const api = result.probedApi ?? probe?.probedApi ?? probe?.wireApi ?? result.wireApi;
  if (!api) return null;
  const fallback = result.nativeTools === false || probe?.nativeTools === false || probe?.ok === false;
  return detectedProtocols[api] + (fallback ? " · Text fallback" : "");
}

function ProviderEditor({ provider, overview, writeProviders, onChecked, controls }: {
  provider: ModelProvider;
  overview: ModelsOverview;
  writeProviders: ProviderWrite<ModelsOverview>;
  controls: EditorControls;
  onChecked: (provider: ModelProvider) => void;
}) {
  const baseId = useId();
  return <ProviderEditorShell provider={provider} providers={overview.providers} roles={overview.roles} area="models"
    controls={controls} draftOf={draftOf}
    writeProviders={writeProviders}
    onSave={(draft) => knowledgeApi.updateProvider(provider.id, draft)}
    onRemove={async () => { await writeProviders(() => knowledgeApi.removeProvider(provider.id)); }}
    onTest={async (input, action) => {
      const tested = await knowledgeApi.testProvider(provider.id, action === "fetch" ? input : { ...input, probeTools: true });
      const checked = tested.overview?.providers.find((item) => item.id === provider.id);
      if (checked?.status.check && sameConnection(provider, checked)) onChecked(checked);
      announceModelsChanged();
      const protocol = tested.ok ? connectionProtocol(tested) : null;
      return {
        ok: tested.ok,
        message: tested.message,
        warning: tested.warning,
        available: tested.available,
        details: <>{tested.ok && ` ${tested.available.length} models offered.`}{protocol && <small>Protocol: {protocol}</small>}</>,
      };
    }}>
    {({ draft, edit, newModel, setNewModel, removeModel, result, available, blocked, test }) => {
      const offered = available?.filter((id) => !draft.models.some((model) => model.id === id)) ?? [];
      const known = new Map(provider.models.map((model) => [model.id, model]));

      const editModel = (id: string, next: Partial<ModelDraft>) => edit({ models: draft.models.map((model) => model.id === id ? { ...model, ...next } : model) });
      const addModel = (id: string) => {
        const clean = id.trim();
        if (!clean || /\s/.test(clean) || draft.models.some((model) => model.id === clean)) return;
        edit({ models: [...draft.models, { id: clean, label: "", vision: null, dialect: null }] });
        setNewModel("");
      };
      return <>
        <div className="service-field">
          <label htmlFor={`${baseId}-protocol`}>Protocol</label>
          <div className="service-control gx-select-label">
            <select id={`${baseId}-protocol`} value={draft.api} onChange={(event) => edit({ api: event.target.value as WireApi })}>
              {Object.entries(protocolNames).map(([api, label]) => <option key={api} value={api}>{label}</option>)}
            </select>
            {draft.api === "auto" && provider.wireApi && !result && draft.baseUrl.trim() === provider.baseUrl && <small>Active: {protocolNames[provider.wireApi]}</small>}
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
                  <button type="button" className="gx-icon-button" aria-label={`Remove ${model.id}`} title="Remove" onClick={() => removeModel(model.id)}><X size={13} /></button>
                </div>;
              })}
              {draft.models.length === 0 && <p className="provider-models-empty">No models yet. Fetch the ones it offers, or type a model's id.</p>}
            </div>
            <div className="provider-model-add">
              <input type="text" className="is-mono" value={newModel} placeholder="Enter a model id" spellCheck={false} aria-label="Model id to add" onChange={(event) => setNewModel(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter" && !isImeEvent(event)) { event.preventDefault(); addModel(newModel); } }} />
              <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={!newModel.trim()} onClick={() => addModel(newModel)}><Plus size={13} />Add</button>
              <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={blocked} onClick={() => void test("fetch")}><RefreshCw size={13} />Fetch models</button>
            </div>
            {available && <div className="provider-offered" aria-label="Models this provider offers">
              {offered.length === 0 ? <small>Every model it offers is already added.</small> : offered.slice(0, 60).map((id) => <button type="button" key={id} className="gx-chip" onClick={() => addModel(id)}><Plus size={12} /><span>{id}</span></button>)}
              {offered.length > 60 && <small>and {offered.length - 60} more; type an id to add it.</small>}
            </div>}
          </div>
        </div>
      </>;
    }}
  </ProviderEditorShell>;
}

function RoleRow({ role, overview, writeRole, onNotify }: {
  role: ModelRole;
  overview: ModelsOverview;
  writeRole: RoleWrite<ModelsOverview>;
  onNotify: (message: string) => void;
}) {
  const [choice, save] = useRoleChoice(
    "models", role, overview.providers,
    (job: ModelRole) => ({ model: job.model, effort: job.effort }),
    (choice) => knowledgeApi.saveModelRoles({ [role.id]: choice }),
    writeRole,
    (saved) => {
      const updated = saved.roles.find((item) => item.id === role.id);
      const chosen = saved.providers.flatMap((provider) =>
        provider.models.map((model) => ({ ...model, provider: provider.name })),
      ).find((model) => model.ref === updated?.model);
      onNotify(chosen && updated
        ? `${role.label} uses ${chosen.provider} · ${chosen.label}, ${EFFORT_NAMES[updated.effort]} effort.`
        : `${role.label} saved.`);
    },
    (reason) => onNotify(message(reason, "The job could not be saved.")),
  );
  const id = useId();
  const current = overview.providers.flatMap((provider) => provider.models).find((model) => model.ref === choice.model);
  return <div className={`model-role ${role.problem ? "has-problem" : ""}`}>
    <span className="model-role-name"><strong id={`${id}-label`}>{role.label}</strong><small>{role.description}</small></span>
    <div className="model-role-controls">
      <select aria-labelledby={`${id}-label`} value={choice.model ?? ""} onChange={(event) => save({ model: event.target.value || null })}>
        {!choice.model && <option value="">Choose a model</option>}
        {overview.providers.map((provider) => <optgroup key={provider.id} label={provider.name}>
          {provider.models.map((model) => <option key={model.ref} value={model.ref}>{model.label}{role.needsVision && !model.vision ? " (text only)" : ""}{provider.keySet || provider.keyOptional ? "" : " (needs a key)"}</option>)}
        </optgroup>)}
      </select>
      <select aria-label={`${role.label} thinking effort`} value={choice.effort} disabled={!current || !current.levels.length} onChange={(event) => save({ effort: event.target.value as Effort })}>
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
  const { overview, updateOverview, problem, unverified, retryRecovery, writeRole, writeArea } = useAreaOverview(
    "models", knowledgeApi.modelsOverview, "Models could not be loaded.",
  );

  return <section className="service-settings model-settings" aria-label="Models">
    {!overview && !problem && !unverified && <div className="setting-row"><span><strong>Loading…</strong><small>Asking the local service which models are set up.</small></span></div>}
    {problem && <div className="setting-row is-problem"><span><strong><CircleAlert size={13} />Unavailable</strong><small>{problem}</small></span></div>}
    <SettingsAreaControls unverified={unverified} retryRecovery={retryRecovery}>
      {overview && <div className="model-roles" role="group" aria-label="Used for">
        <div className="gx-menu-label">Used for{overview.roles.some((role) => role.problem) && <span className="model-roles-alert">{overview.roles.filter((role) => role.problem).length} need attention</span>}</div>
        {overview.roles.map((role) => <RoleRow key={role.id} role={role} overview={overview} writeRole={writeRole} onNotify={onNotify} />)}
        <p className="model-roles-note">Ask can switch model and effort in any conversation; these are where new ones start.</p>
      </div>}
    </SettingsAreaControls>
    {overview && <>
      <ProviderListShell providers={overview.providers} presets={overview.presets} onNotify={onNotify}
        add={(kind) => writeArea(() => knowledgeApi.addProvider({ kind }))}>
        {(provider, controls) => <ProviderEditor provider={provider} overview={overview} controls={controls}
          writeProviders={writeArea} onChecked={(checked) => {
            // A delayed test describes one provider, never a snapshot of all job choices.
            updateOverview((current) => ({
              ...current,
              providers: current.providers.map((item) =>
                sameConnection(item, checked) ? { ...item, status: checked.status } : item,
              ),
            }));
          }} />}
      </ProviderListShell>

      {overview.fromEnvironment && import.meta.env.DEV && <p className="library-folder-note">These come from the backend’s .env (LLM_* or DEEPSEEK_* settings). Anything you change here is saved in Gunther’s own settings and takes their place.</p>}
      {!overview.persisted && <p className="library-folder-note">This backend has no settings file, so changes last until it restarts.</p>}
    </>}
  </section>;
}
