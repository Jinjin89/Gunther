import {
  SPEECH_VOCABULARY_MAX_TERM_CHARS,
  SPEECH_VOCABULARY_MAX_TERMS,
  type SpeechModel,
  type SpeechHintMode,
  type SpeechOverview,
  type SpeechProvider,
  type SpeechRole,
  type SpeechRoleInput,
} from "@gunther/contracts";
import { AudioLines, Check, CircleAlert } from "lucide-react";
import { useId, useRef, useState } from "react";
import { knowledgeApi } from "../api";
import {
  SettingsAreaControls, useAreaOverview, type RoleWrite, type ProviderWrite, ProviderEditorShell, ProviderListShell, sameConnection, useRoleChoice, useSaveGuard, voiceDraft, VoiceModels, type EditorControls,
} from "../components/SettingsFields";
import { announceModelsChanged } from "./askModel";
import { isImeEvent } from "../shortcuts/ime";

const message = (reason: unknown, fallback: string) => reason instanceof Error ? reason.message : fallback;


const hintLabels: Record<SpeechHintMode, string> = {
  none: "No vocabulary hints",
  prompt: "Prompt hints",
  context: "Context hints",
  hotwords: "Hotwords",
};

function assignedModel(overview: SpeechOverview, ref: string | null) {
  return overview.providers.flatMap((provider) => provider.models).find((model) => model.ref === ref);
}

function modeLabel(model: SpeechModel, compact = false) {
  if (model.supportsLive && model.supportsUpload) return "Live + upload";
  if (model.supportsLive) return compact ? "Live only" : "Live streaming";
  if (model.supportsUpload) return compact ? "Upload" : "Clip upload";
  return null;
}

function modelOption(model: SpeechModel, provider: SpeechProvider) {
  const needsKey = !provider.keySet && !provider.keyShared && !provider.keyOptional;
  const mode = modeLabel(model, true);
  return model.label + (mode ? ` · ${mode}` : "") + (needsKey ? " (needs a key)" : "");
}

function capabilitySummary(model: SpeechModel) {
  const mode = modeLabel(model);
  const limit = model.supportsUpload === true && model.maxClipMs ? `up to ${model.maxClipMs / 1000}s per clip` : null;
  const bytes = model.supportsUpload && model.maxUploadBytes
    ? `${Number((model.maxUploadBytes / (1024 * 1024)).toFixed(2))} MiB per upload` : null;
  const languages = model.defaultLanguages?.length ? `Defaults to ${model.defaultLanguages.join(", ")}`
    : model.acceptsLanguage ? "Optional language code" : "Auto-detect";
  const replay = model.supportsUpload ? "Supports Transcribe again"
    : model.supportsLive ? "Live only — cannot re-transcribe saved audio" : null;
  return [mode, limit, bytes, model.hintMode && hintLabels[model.hintMode], languages, replay]
    .filter(Boolean).join(" · ");
}

function vocabularyScope(overview: SpeechOverview) {
  return overview.roles.flatMap((role) => {
    const model = assignedModel(overview, role.model);
    if (!model || role.disabled) return [];
    const job = `${role.label} (${model.label})`;
    if (!model.hintMode) return [`Vocabulary support for ${job} is unknown.`];
    return [model.hintMode === "none" ? `Not used by ${job}.`
      : `Sent as ${hintLabels[model.hintMode].toLowerCase()} to ${job}.`];
  }).join(" ") || "Choose a model to see which jobs use your terms.";
}

function ProviderEditor({ provider, overview, controls, writeProviders, onChecked }: {
  provider: SpeechProvider;
  overview: SpeechOverview;
  controls: EditorControls;
  writeProviders: ProviderWrite<SpeechOverview>;
  onChecked: (tested: SpeechProvider) => void;
}) {
  return <ProviderEditorShell provider={provider} providers={overview.providers} roles={overview.roles} area="transcription"
    controls={controls} draftOf={voiceDraft}
    writeProviders={writeProviders}
    onSave={(draft) => knowledgeApi.updateSpeechProvider(provider.id, draft)}
    onRemove={async () => { await writeProviders(() => knowledgeApi.removeSpeechProvider(provider.id)); }}
    onTest={async (input) => {
      const checked = await knowledgeApi.testSpeechProvider(provider.id, input);
      const saved = checked.overview?.providers.find((item) => item.id === provider.id);
      if (saved?.status.check) onChecked(saved);
      announceModelsChanged();
      return { ...checked, modelChecks: checked.models ?? [] };
    }}>
    {(fields) => <VoiceModels fields={fields} custom={provider.allowsCustomModels !== false} />}
  </ProviderEditorShell>;
}

function RoleRow({ role, overview, writeRole, onNotify }: {
  role: SpeechRole;
  overview: SpeechOverview;
  writeRole: RoleWrite<SpeechOverview>;
  onNotify: (message: string) => void;
}) {
  const id = useId();
  const [languageDraft, setLanguageDraft] = useState<string | null>(null);
  const languageGenRef = useRef(0);
  const submitted = useRef(0);
  const [selected, write] = useRoleChoice<SpeechRoleInput, SpeechOverview>(
    "speech", role, overview.providers,
    (job) => ({
      model: job.model, stream: job.stream, language: job.language,
      ...(job.checkAgain === undefined ? {} : { check_again: job.checkAgain }),
      ...(job.disabled ? { disabled: true } : {}),
    }),
    (choice) => knowledgeApi.saveSpeechRoles({ [role.id]: choice }),
    writeRole,
    () => {
      onNotify(`${role.label} saved.`);
      if (languageGenRef.current === submitted.current) setLanguageDraft(null);
    },
    (reason) => {
      if (languageGenRef.current === submitted.current) setLanguageDraft(null);
      onNotify(message(reason, "The job could not be saved."));
    },
  );
  const language = languageDraft ?? selected.language ?? role.language;
  const save = (patch: Partial<SpeechRoleInput>) => {
    submitted.current = languageGenRef.current;
    write(patch);
  };
  const selectedModel = assignedModel(overview, selected.model);
  const acceptsLanguage = Boolean(selectedModel?.acceptsLanguage);
  const off = selected.disabled && !selected.model;
  const canRecheck = Boolean(selectedModel?.supportsUpload && selectedModel.acceptsHints && selectedModel.supportsRecheck !== false);
  const recheckNote = !selectedModel
    ? "Choose a model to enable re-checking."
    : !selectedModel.supportsUpload
      ? "Re-checking needs a model that can upload recorded audio."
      : !selectedModel.acceptsHints
        ? "Re-checking needs a model that accepts hints from the previous minute."
        : canRecheck ? "Sends the audio a second time for better text." : "This model cannot re-check a recording.";
  const commitLanguage = () => {
    if (acceptsLanguage && language.trim() !== selected.language) save({ language: language.trim() });
  };
  return <div className={`model-role ${!off && role.problem ? "has-problem" : ""}`}>
    <span className="model-role-name"><strong id={`${id}-label`}>{role.label}</strong><small>{role.description}</small></span>
    <div className="model-role-controls">
      <select aria-labelledby={`${id}-label`} aria-describedby={selectedModel ? `${id}-capabilities` : undefined}
        value={off ? "off" : selectedModel?.ref ?? ""}
        onChange={(event) => {
          const ref = event.target.value;
          if (ref === "off") save({ model: null, disabled: true });
          else if (ref) save({ model: ref, ...(off && { disabled: false }) });
        }}>
        {!selectedModel && !off && <option value="" disabled>Choose a model</option>}
        <option value="off">Off</option>
        {overview.providers.map((provider) => <optgroup key={provider.id} label={provider.name}>
          {provider.models.map((model) => <option key={model.ref} value={model.ref}>{modelOption(model, provider)}</option>)}
        </optgroup>)}
      </select>
      <input
        className="speech-language" type="text" disabled={!acceptsLanguage}
        value={acceptsLanguage ? language : ""} maxLength={12} placeholder="Language"
        aria-label={`${role.label} language`} spellCheck={false}
        title={acceptsLanguage ? "A code like en or zh. Empty lets the model detect it." : "This model detects the language automatically."}
        onChange={(event) => {
          languageGenRef.current += 1;
          setLanguageDraft(event.target.value);
        }}
        onBlur={commitLanguage}
        onKeyDown={(event) => {
          if (event.key === "Enter" && !isImeEvent(event)) {
            event.preventDefault();
            commitLanguage();
          }
        }}
      />
    </div>
    {selectedModel && <div id={`${id}-capabilities`} className="tts-role-options">
      <small className="model-roles-note">{capabilitySummary(selectedModel)}</small>
      {selectedModel.audioProblem && selectedModel.audioProblem !== role.problem &&
        <small className="model-role-problem">{selectedModel.audioProblem}</small>}
    </div>}
    {role.checkAgain !== undefined && <div className="tts-role-options">
      <label className="speech-live" title={recheckNote}>
        <input type="checkbox" role="switch" checked={Boolean(selected.check_again && canRecheck)} disabled={!canRecheck} onChange={(event) => save({ check_again: event.target.checked })} />
        <span>Re-check each minute after recording</span>
      </label>
      <small className="model-roles-note">{recheckNote}</small>
    </div>}
    {!off && role.problem && <small className="model-role-problem"><CircleAlert size={12} />{role.problem}</small>}
  </div>;
}

function parseVocabulary(raw: string): string[] {
  const seen = new Set<string>();
  const terms: string[] = [];
  for (const part of raw.normalize("NFC").split(/[,，;；\n]/)) {
    const clean = part.trim();
    if (!clean || seen.has(clean)) continue;
    seen.add(clean);
    terms.push(clean);
  }
  return terms;
}

function vocabularyProblem(terms: string[]): string | null {
  if (terms.length > SPEECH_VOCABULARY_MAX_TERMS) {
    return `Keep vocabulary to ${SPEECH_VOCABULARY_MAX_TERMS} terms or fewer (${terms.length} entered).`;
  }
  const tooLong = terms.find((term) => [...term].length > SPEECH_VOCABULARY_MAX_TERM_CHARS);
  if (tooLong) {
    return `Each term must be ${SPEECH_VOCABULARY_MAX_TERM_CHARS} characters or fewer (“${[...tooLong].slice(0, 24).join("")}…”).`;
  }
  return null;
}

function VocabularyField({ overview, onSave, onNotify }: {
  onNotify: (message: string) => void;
  overview: SpeechOverview;
  onSave: (terms: string[]) => Promise<void>;
}) {
  const id = useId();
  const vocabulary = overview.vocabulary ?? [];
  const [draft, setDraft] = useState<string | null>(null);
  const [submitted, setSubmitted] = useState<string[] | null>(null);
  const saving = submitted !== null;
  const [savedNotice, setSavedNotice] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const text = draft ?? vocabulary.join(", ");
  const terms = parseVocabulary(text);
  const problem = vocabularyProblem(terms);
  const dirty = JSON.stringify(terms) !== JSON.stringify(submitted ?? vocabulary);
  const reportFailure = useSaveGuard(
    dirty ? "Discard unsaved vocabulary changes?" : null,
    saving ? "Vocabulary changes are still saving." : null, onNotify, setError,
  );
  const edit = (raw: string | null) => {
    setDraft(raw);
    setError(null);
    setSavedNotice(false);
  };
  const save = async () => {
    if (saving || problem || !dirty) return;
    setSubmitted(terms);
    setError(null);
    try {
      await onSave(terms);
      // Any further typing during the request belongs to the next explicit save.
      setDraft((current) => current === text ? null : current);
      setSavedNotice(true);
    } catch (reason) {
      reportFailure(message(reason, "Vocabulary could not be saved."));
    } finally {
      setSubmitted(null);
    }
  };

  return <div className="model-roles" role="group" aria-label="Vocabulary & terms">
    <div className="gx-menu-label">Vocabulary &amp; terms</div>
    <div className={`service-field ${problem || error ? "has-problem" : ""}`}>
      <label htmlFor={`${id}-vocab`}>Custom terms</label>
      <div className="service-control">
        <textarea id={`${id}-vocab`} rows={2} value={text}
          placeholder="One word or phrase per line, or separate them with commas"
          aria-invalid={Boolean(problem || error) || undefined} aria-describedby={`${id}-scope`}
          onChange={(event) => edit(event.target.value)}
          style={{ width: "100%", resize: "vertical", font: "inherit" }} />
        {problem || error ? <small role="alert" className="is-problem">{problem ?? error}</small> : null}
        <small id={`${id}-scope`}>{vocabularyScope(overview)}</small>
        <div className="service-actions" style={{ flexWrap: "wrap" }}>
          <small>{terms.length} / {SPEECH_VOCABULARY_MAX_TERMS} terms</small>
          {dirty && <small>Unsaved changes</small>}
          {savedNotice && !dirty && <span className="service-outcome is-ok" role="status"><Check size={13} />Saved</span>}
          {dirty && <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={saving} onClick={() => edit(null)}>Discard</button>}
          <button type="button" className="gx-btn gx-btn-primary gx-btn-sm" disabled={saving || Boolean(problem) || !dirty} onClick={() => void save()}>
            {saving ? "Saving…" : "Save terms"}
          </button>
        </div>
      </div>
    </div>
  </div>;
}

/** Models & Voice → Transcription. Job selections save immediately. */
export function SpeechSettings({ onNotify }: { onNotify: (message: string) => void }) {
  const { overview, updateOverview, problem, unverified, retryRecovery, writeRole, writeArea } = useAreaOverview(
    "speech", knowledgeApi.speechOverview, "Transcription could not be loaded.",
  );

  const saveVocabulary = async (terms: string[]) => {
    await writeArea(
      () => knowledgeApi.saveSpeechRoles({}, terms),
      (latest, reply) => ({ ...latest, vocabulary: reply.vocabulary ?? terms }),
    );
    onNotify(terms.length ? "Vocabulary saved." : "Vocabulary cleared.");
  };

  const providerChecked = (tested: SpeechProvider) => {
    updateOverview((current) => ({
      ...current,
      providers: current.providers.map((provider) =>
        sameConnection(provider, tested) ? { ...provider, status: tested.status } : provider,
      ),
    }));
  };

  return <section className="service-settings model-settings" aria-labelledby="speech-settings-heading">
    <div className="setting-heading">
      <AudioLines size={16} />
      <span><strong id="speech-settings-heading">Transcription</strong><small>Choose a model for each job or turn it off. Audio is saved on this computer first.</small></span>
    </div>
    {!overview && !problem && !unverified && <div className="setting-row"><span><strong>Loading…</strong><small>Asking the local service which transcription models are set up.</small></span></div>}
    {problem && <div className="setting-row is-problem"><span><strong><CircleAlert size={13} />Unavailable</strong><small>{problem}</small></span></div>}
    <SettingsAreaControls unverified={unverified} retryRecovery={retryRecovery}>
      {overview && <div className="model-roles" role="group" aria-label="Used for">
        <div className="gx-menu-label">Used for</div>
        {overview.roles.map((role) => <RoleRow key={role.id} role={role} overview={overview} writeRole={writeRole} onNotify={onNotify} />)}
      </div>}
    </SettingsAreaControls>
    {overview && <>
      <VocabularyField overview={overview} onSave={saveVocabulary} onNotify={onNotify} />
      <ProviderListShell providers={overview.providers} presets={overview.presets} onNotify={onNotify}
        add={(kind) => writeArea(() => knowledgeApi.addSpeechProvider({ kind }))}>
        {(provider, controls) => <ProviderEditor provider={provider} overview={overview} controls={controls}
          writeProviders={writeArea} onChecked={providerChecked} />}
      </ProviderListShell>
      {!overview.persisted && <p className="library-folder-note">This backend has no settings file, so changes last until it restarts.</p>}
    </>}
  </section>;
}
