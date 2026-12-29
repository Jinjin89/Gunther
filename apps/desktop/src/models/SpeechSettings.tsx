import {
  SPEECH_VOCABULARY_MAX_TERM_CHARS,
  SPEECH_VOCABULARY_MAX_TERMS,
  type SpeechKind,
  type SpeechOverview,
  type SpeechProvider,
  type SpeechRole,
  type SpeechTestResult,
} from "@gunther/contracts";
import { AudioLines, Check, ChevronRight, CircleAlert, Plug, Plus, Server, Trash2, TriangleAlert, X } from "lucide-react";
import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import { knowledgeApi } from "../api";
import { ProviderKeyField, ServiceStatusBadge } from "../components/SettingsFields";
import { isImeEvent } from "../shortcuts/ime";

const message = (reason: unknown, fallback: string) => reason instanceof Error ? reason.message : fallback;

interface ProviderDraft {
  name: string;
  baseUrl: string;
  /** undefined: keep the saved key; "": remove it. */
  apiKey?: string | undefined;
  models: { id: string; label: string }[];
}

const draftOf = (provider: SpeechProvider): ProviderDraft => ({
  name: provider.name,
  baseUrl: provider.baseUrl,
  models: provider.models.map((model) => ({ id: model.id, label: model.label })),
});

const validUrl = (value: string) => {
  try {
    const url = new URL(value.trim());
    return url.protocol === "http:" || url.protocol === "https:";
  } catch {
    return false;
  }
};

/**
 * A provider's fields as typed, saved as soon as a change is finished (a model added or
 * removed, a field left, Enter): what is on screen is what is saved, with no Save step to
 * forget. Saves run one after another; `pending` resolves when the last one is done, so a
 * test or sample can wait for it. Shared by Transcription and Read aloud.
 */
export function useSavedDraft<D extends object>(saved: D, persist: (draft: D) => Promise<D>) {
  const [draft, setDraft] = useState<D>(saved);
  const current = useRef(draft);
  const stored = useRef(JSON.stringify(saved));
  const pending = useRef<Promise<void>>(Promise.resolve());
  const [state, setState] = useState<"idle" | "saving" | "saved">("idle");
  const [error, setError] = useState<string | null>(null);
  const edit = (patch: Partial<D>) => {
    const next = { ...current.current, ...patch };
    current.current = next;
    setDraft(next);
    setError(null);
    setState((was) => (was === "saved" ? "idle" : was));
    return next;
  };
  const commit = (patch: Partial<D> = {}) => {
    const next = edit(patch);
    pending.current = pending.current.then(async () => {
      if (JSON.stringify(next) === stored.current) return;
      setState("saving");
      try {
        const result = await persist(next);
        stored.current = JSON.stringify(result);
        // Typing that went on during the save stays on screen, to be saved in turn.
        if (JSON.stringify(current.current) === JSON.stringify(next)) {
          current.current = result;
          setDraft(result);
        }
        setState("saved");
      } catch (reason) {
        setError(message(reason, "This could not be saved."));
        setState("idle");
      }
    });
    return pending.current;
  };
  return { draft, current, edit, commit, pending, state, error, setError };
}

function ProviderEditor({ provider, onOverview, onRemoved, onNotify }: {
  provider: SpeechProvider;
  onOverview: (next: SpeechOverview) => void;
  onRemoved: () => void;
  onNotify: (message: string) => void;
}) {
  const baseId = useId();
  const [newModel, setNewModel] = useState("");
  const [result, setResult] = useState<SpeechTestResult | null>(null);
  const [busy, setBusy] = useState<"testing" | "removing" | null>(null);
  const { draft, current, edit: change, commit: store, pending, state, error, setError } = useSavedDraft<ProviderDraft>(draftOf(provider), async (next) => {
    const saved = await knowledgeApi.updateSpeechProvider(provider.id, {
      name: next.name,
      baseUrl: next.baseUrl.trim(),
      ...(next.apiKey !== undefined ? { apiKey: next.apiKey } : {}),
      models: next.models,
    });
    onOverview(saved);
    return draftOf(saved.providers.find((item) => item.id === provider.id) ?? provider);
  });
  const urlProblem = validUrl(draft.baseUrl) ? null : "Use a full address starting with http:// or https://.";

  const edit = (next: Partial<ProviderDraft>) => {
    change(next);
    setResult(null);
  };
  const commit = (next: Partial<ProviderDraft> = {}) => {
    setResult(null);
    // An address that isn't one yet stays on screen with its problem, unsaved.
    if (!validUrl({ ...current.current, ...next }.baseUrl)) { change(next); return; }
    void store(next);
  };
  const enter = (event: KeyboardEvent<HTMLInputElement>) => { if (event.key === "Enter" && !isImeEvent(event)) { event.preventDefault(); commit(); } };
  const addModel = (id: string) => {
    const clean = id.trim();
    if (!clean || /\s/.test(clean) || draft.models.some((model) => model.id === clean)) return;
    commit({ models: [...draft.models, { id: clean, label: "" }] });
    setNewModel("");
  };

  /** Tests what is saved: any save still on its way finishes first. */
  const test = async () => {
    setBusy("testing");
    setError(null);
    setResult(null);
    await pending.current;
    const tested = current.current;
    const testedDraft = JSON.stringify(tested);
    try {
      const outcome = await knowledgeApi.testSpeechProvider(provider.id, {
        name: tested.name, baseUrl: tested.baseUrl.trim(), models: tested.models,
        ...(tested.apiKey !== undefined ? { apiKey: tested.apiKey } : {}),
      });
      if (JSON.stringify(current.current) !== testedDraft) return;
      setResult(outcome);
      if (outcome.overview) onOverview(outcome.overview);
    } catch (reason) {
      if (JSON.stringify(current.current) === testedDraft) setError(message(reason, "The connection could not be tested."));
    } finally {
      setBusy(null);
    }
  };

  const remove = async () => {
    if (!window.confirm(`Remove ${provider.name}? Jobs that use its models move to another model.`)) return;
    setBusy("removing");
    try {
      onOverview(await knowledgeApi.removeSpeechProvider(provider.id));
      onRemoved();
      onNotify(`${provider.name} removed.`);
    } catch (reason) {
      setError(message(reason, `${provider.name} could not be removed.`));
      setBusy(null);
    }
  };

  const outcome = error
    ? <p className="service-outcome is-error" role="alert"><CircleAlert size={14} />{error}</p>
    : result
      ? <p className={`service-outcome ${result.ok ? result.warning ? "is-warning" : "is-ok" : "is-error"}`} role={result.ok ? "status" : "alert"}>
        {result.ok ? result.warning ? <TriangleAlert size={14} /> : <Check size={14} /> : <CircleAlert size={14} />}
        <span>{result.message}{result.warning && <small>{result.warning}</small>}</span>
      </p>
      : busy === "testing" ? <p className="service-outcome" role="status"><span className="gx-spinner" aria-hidden="true" />Connecting…</p>
        : state === "saving" ? <p className="service-outcome" role="status"><span className="gx-spinner" aria-hidden="true" />Saving…</p>
          : state === "saved" ? <p className="service-outcome is-ok" role="status"><Check size={14} />Saved</p> : null;

  return <form className="service-editor" noValidate onSubmit={(event) => { event.preventDefault(); commit(); }}>
    {provider.note && <p className="service-editor-lead">{provider.note}</p>}
    <div className="service-fields">
      <div className="service-field">
        <label htmlFor={`${baseId}-name`}>Name</label>
        <div className="service-control"><input id={`${baseId}-name`} type="text" value={draft.name} maxLength={60} onChange={(event) => edit({ name: event.target.value })} onBlur={() => commit()} onKeyDown={enter} /></div>
      </div>
      <div className={`service-field ${urlProblem ? "has-problem" : ""}`}>
        <label htmlFor={`${baseId}-url`}>Address</label>
        <div className="service-control">
          <input id={`${baseId}-url`} className="is-mono" type="url" value={draft.baseUrl} spellCheck={false} aria-invalid={Boolean(urlProblem) || undefined} onChange={(event) => edit({ baseUrl: event.target.value })} onBlur={() => commit()} onKeyDown={enter} />
          <small className={urlProblem ? "is-problem" : ""}>{urlProblem ?? (provider.kind === "sensevoice" ? "Where the SenseVoice server runs." : "The base URL, without /audio/transcriptions.")}</small>
        </div>
      </div>
      {provider.kind !== "sensevoice" && <div className="service-field">
        <label htmlFor={`${baseId}-key`}>API key{provider.keySource === "environment" && draft.apiKey === undefined && <span className="service-source" title="Set in the backend's environment or .env file. A key saved here takes its place.">from .env</span>}</label>
        <div className="service-control">
          <ProviderKeyField provider={provider} value={draft.apiKey} inputId={`${baseId}-key`} onChange={(apiKey) => edit({ apiKey })} onCommit={(apiKey) => commit({ apiKey })} />
          {provider.keyShared && !provider.keySet && <small>No key needed here: the {provider.name} key you already saved is used.</small>}
        </div>
      </div>}
      <div className="service-field">
        <label>Models</label>
        <div className="service-control">
          <div className="provider-models">
            {draft.models.map((model) => <div className="provider-model" key={model.id}>
              <input className="provider-model-label" type="text" value={model.label} placeholder={model.id} aria-label={`Name for ${model.id}`} onChange={(event) => edit({ models: draft.models.map((item) => item.id === model.id ? { ...item, label: event.target.value } : item) })} onBlur={() => commit()} onKeyDown={enter} />
              <code title={model.id}>{model.id}</code>
              <button type="button" className="gx-icon-button" aria-label={`Remove ${model.id}`} title="Remove" onClick={() => commit({ models: draft.models.filter((item) => item.id !== model.id) })}><X size={13} /></button>
            </div>)}
            {draft.models.length === 0 && <p className="provider-models-empty">No models yet. Type the id of a model your provider offers.</p>}
          </div>
          <div className="provider-model-add">
            <input type="text" className="is-mono" value={newModel} placeholder="Model id, e.g. whisper-1" spellCheck={false} aria-label="Model id to add" onChange={(event) => setNewModel(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter" && !isImeEvent(event)) { event.preventDefault(); addModel(newModel); } }} />
            <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={!newModel.trim()} onClick={() => addModel(newModel)}><Plus size={13} />Add</button>
          </div>
        </div>
      </div>
    </div>
    <footer className="service-editor-footer">
      <div className="service-outcome-slot" aria-live="polite">{outcome}</div>
      <div className="service-actions">
        <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm provider-remove" disabled={busy !== null} onClick={() => void remove()}><Trash2 size={13} />Remove</button>
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={busy !== null || Boolean(urlProblem)} onClick={() => void test()}><Plug size={13} />{busy === "testing" ? "Testing…" : "Test connection"}</button>
      </div>
    </footer>
  </form>;
}

type Choice = { model: string | null; stream: boolean; language: string; check_again?: boolean };

function RoleRow({ role, overview, onSave }: { role: SpeechRole; overview: SpeechOverview; onSave: (role: SpeechRole["id"], choice: Choice) => void }) {
  const id = useId();
  const [language, setLanguage] = useState(role.language);
  useEffect(() => setLanguage(role.language), [role.language]);
  const choice = (next: Partial<Choice>): Choice => ({
    model: role.model, stream: role.stream, language: role.language,
    // Only the Recording job has the switch; saving the other job sends nothing about it.
    ...(role.checkAgain === undefined ? {} : { check_again: role.checkAgain }),
    ...next,
  });
  // SenseVoice can't take what was said before, so hearing a minute again gives it nothing.
  const providerId = role.model?.split("/")[0];
  const cannotUseContext = overview.providers.find((provider) => provider.id === providerId)?.kind === "sensevoice";
  const commitLanguage = () => { if (language.trim() !== role.language) onSave(role.id, choice({ language: language.trim() })); };
  return <div className={`model-role ${role.problem ? "has-problem" : ""}`}>
    <span className="model-role-name"><strong id={`${id}-label`}>{role.label}</strong><small>{role.description}</small></span>
    <div className="model-role-controls">
      <select aria-labelledby={`${id}-label`} value={role.model ?? ""} onChange={(event) => onSave(role.id, choice({ model: event.target.value || null }))}>
        {!role.model && <option value="">Choose a model</option>}
        {overview.providers.map((provider) => <optgroup key={provider.id} label={provider.name}>
          {provider.models.map((model) => <option key={model.ref} value={model.ref}>{model.label}{provider.keySet || provider.keyOptional ? "" : " (needs a key)"}</option>)}
        </optgroup>)}
      </select>
      <input className="speech-language" type="text" value={language} maxLength={12} placeholder="Language" aria-label={`${role.label} language`} title="A code like en or zh. Empty lets the model detect it." spellCheck={false} onChange={(event) => setLanguage(event.target.value)} onBlur={commitLanguage} onKeyDown={(event) => { if (event.key === "Enter" && !isImeEvent(event)) { event.preventDefault(); commitLanguage(); } }} />
    </div>
    {role.checkAgain !== undefined && <div className="tts-role-options">
      <label className="speech-live" title="Sends the audio a second time for better text.">
        <input type="checkbox" role="switch" checked={role.checkAgain && !cannotUseContext} disabled={cannotUseContext} onChange={(event) => onSave(role.id, choice({ check_again: event.target.checked }))} />
        <span>Check each minute again</span>
      </label>
      <small className="model-roles-note">{cannotUseContext ? "SenseVoice can't use what was said before, so hearing it again doesn't help. Live text is cut at pauses instead." : "Sends the audio a second time for better text."}</small>
    </div>}
    {role.problem && <small className="model-role-problem"><CircleAlert size={12} />{role.problem}</small>}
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

function VocabularyField({ vocabulary, onSave }: {
  vocabulary: string[];
  onSave: (terms: string[]) => Promise<void>;
}) {
  const id = useId();
  const [text, setText] = useState(() => vocabulary.join(", "));
  const [saving, setSaving] = useState(false);
  const [savedNotice, setSavedNotice] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const lastSaved = useRef(JSON.stringify(vocabulary));
  const latestTextRef = useRef(text);
  const editGenRef = useRef(0);
  const savingRef = useRef(false);
  const pendingSaveRef = useRef(false);

  useEffect(() => {
    const serialized = JSON.stringify(vocabulary);
    if (serialized !== lastSaved.current) {
      lastSaved.current = serialized;
      if (!savingRef.current) {
        const nextText = vocabulary.join(", ");
        latestTextRef.current = nextText;
        setText(nextText);
        setError(null);
      }
    }
  }, [vocabulary]);

  const parsed = parseVocabulary(text);
  const problem = vocabularyProblem(parsed);
  const dirty = JSON.stringify(parsed) !== lastSaved.current;

  const commit = async () => {
    const toSave = parseVocabulary(latestTextRef.current);
    const currentProblem = vocabularyProblem(toSave);
    if (currentProblem) {
      setError(currentProblem);
      return;
    }
    if (JSON.stringify(toSave) === lastSaved.current) return;
    if (savingRef.current) {
      pendingSaveRef.current = true;
      return;
    }
    savingRef.current = true;
    setSaving(true);
    setError(null);
    setSavedNotice(false);
    const submittedGen = editGenRef.current;
    let shouldFollowUp = false;
    try {
      await onSave(toSave);
      lastSaved.current = JSON.stringify(toSave);
      if (editGenRef.current === submittedGen) {
        const normalized = toSave.join(", ");
        latestTextRef.current = normalized;
        setText(normalized);
        setSavedNotice(true);
      }
    } catch (reason) {
      if (editGenRef.current === submittedGen) {
        setError(message(reason, "Vocabulary could not be saved."));
      }
    } finally {
      savingRef.current = false;
      setSaving(false);
      if (pendingSaveRef.current) {
        pendingSaveRef.current = false;
        shouldFollowUp = true;
      }
    }
    if (shouldFollowUp) {
      await commit();
    }
  };

  return <div className="model-roles" role="group" aria-label="Vocabulary & terms">
    <div className="gx-menu-label">Vocabulary &amp; terms</div>
    <div className={`service-field ${problem || error ? "has-problem" : ""}`}>
      <label htmlFor={`${id}-vocab`}>Custom terms</label>
      <div className="service-control">
        <textarea
          id={`${id}-vocab`}
          rows={2}
          value={text}
          placeholder="git, Worktree, FastAPI, scRNA-seq"
          aria-invalid={Boolean(problem || error) || undefined}
          aria-describedby={`${id}-vocab-help`}
          onChange={(event) => {
            editGenRef.current += 1;
            latestTextRef.current = event.target.value;
            setText(event.target.value);
            setSavedNotice(false);
            setError(null);
          }}
          onBlur={() => void commit()}
          style={{ width: "100%", resize: "vertical", font: "inherit" }}
        />
        <small id={`${id}-vocab-help`} className={problem || error ? "is-problem" : ""}>
          {problem ?? error ?? "Words and names you want recognized accurately across Recording and Dictation (sent to providers that support context hints; SenseVoice ignores prompts)."}
        </small>
        <div className="service-actions" style={{ marginTop: 6, justifyContent: "space-between", alignItems: "center" }}>
          <small>{parsed.length} / {SPEECH_VOCABULARY_MAX_TERMS} terms</small>
          <div style={{ display: "inline-flex", alignItems: "center", gap: 8 }}>
            {savedNotice && !dirty && <span className="service-outcome is-ok" role="status"><Check size={13} />Saved</span>}
            <button
              type="button"
              className="gx-btn gx-btn-quiet gx-btn-sm"
              disabled={saving || Boolean(problem) || !dirty}
              onClick={() => void commit()}
            >
              {saving ? "Saving…" : "Save terms"}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>;
}

/** Settings → Transcription: which model writes the words for recording and for Ask, and the providers they come from. */
export function SpeechSettings({ onNotify }: { onNotify: (message: string) => void }) {
  const [overview, setOverview] = useState<SpeechOverview | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);

  useEffect(() => {
    let active = true;
    void knowledgeApi.speechOverview().then((next) => { if (active) setOverview(next); }).catch((reason) => {
      if (active) setProblem(message(reason, "Transcription could not be loaded."));
    });
    return () => { active = false; };
  }, []);

  const saveRole = async (role: SpeechRole["id"], choice: Choice) => {
    try {
      const next = await knowledgeApi.saveSpeechRoles({ [role]: choice });
      setOverview(next);
      const label = next.roles.find((item) => item.id === role)?.label ?? role;
      onNotify(`${label} saved.`);
    } catch (reason) {
      onNotify(message(reason, "The job could not be saved."));
    }
  };

  const saveVocabulary = async (terms: string[]) => {
    const next = await knowledgeApi.saveSpeechRoles({}, terms);
    setOverview(next);
    onNotify(terms.length ? "Vocabulary saved." : "Vocabulary cleared.");
  };

  const add = async (kind: SpeechKind) => {
    try {
      const before = new Set(overview?.providers.map((provider) => provider.id));
      const next = await knowledgeApi.addSpeechProvider({ kind });
      setOverview(next);
      setAdding(false);
      setOpen(next.providers.find((provider) => !before.has(provider.id))?.id ?? null);
    } catch (reason) {
      onNotify(message(reason, "The provider could not be added."));
    }
  };

  return <section className="service-settings model-settings" aria-labelledby="speech-settings-heading">
    <div className="setting-heading">
      <AudioLines size={16} />
      <span><strong id="speech-settings-heading">Transcription</strong><small>Which model writes the words when you record and when you speak into Ask. Audio is always saved on this computer first.</small></span>
    </div>
    {!overview && !problem && <div className="setting-row"><span><strong>Loading…</strong><small>Asking the local service which transcription models are set up.</small></span></div>}
    {problem && <div className="setting-row is-problem"><span><strong><CircleAlert size={13} />Unavailable</strong><small>{problem}</small></span></div>}
    {overview && <>
      <div className="model-roles" role="group" aria-label="Used for">
        <div className="gx-menu-label">Used for</div>
        {overview.roles.map((role) => <RoleRow key={role.id} role={role} overview={overview} onSave={(id, choice) => void saveRole(id, choice)} />)}
      </div>
      <VocabularyField vocabulary={overview.vocabulary ?? []} onSave={saveVocabulary} />
      <div className="gx-menu-label model-providers-label">Providers</div>
      <ul className="service-list">
        {overview.providers.map((provider) => {
          const expanded = open === provider.id;
          const panelId = `speech-panel-${provider.id}`;
          return <li key={provider.id} className={`service-item ${expanded ? "is-open" : ""}`}>
            <button type="button" className="service-summary" aria-expanded={expanded} aria-controls={panelId} onClick={() => setOpen(expanded ? null : provider.id)}>
              <span className="service-icon" aria-hidden="true">{provider.kind === "compatible" || provider.kind === "sensevoice" ? <Server size={15} /> : <span className="provider-initial">{provider.name.slice(0, 1)}</span>}</span>
              <span className="service-heading"><strong>{provider.name}</strong><small>{provider.status.summary}{provider.models.length > 0 && provider.status.state !== "error" ? ` · ${provider.models.map((model) => model.label).join(", ")}` : ""}</small></span>
              <ServiceStatusBadge status={provider.status} />
              <ChevronRight size={15} className="service-chevron" aria-hidden="true" />
            </button>
            {expanded && <div id={panelId} className="service-panel">
              <ProviderEditor key={provider.id} provider={provider} onOverview={setOverview} onRemoved={() => setOpen(null)} onNotify={onNotify} />
            </div>}
          </li>;
        })}
        <li className="service-item provider-add">
          {!adding
            ? <button type="button" className="service-summary" onClick={() => setAdding(true)}><span className="service-icon" aria-hidden="true"><Plus size={15} /></span><span className="service-heading"><strong>Add provider</strong><small>SenseVoice, Qwen, OpenAI, or your own server</small></span></button>
            : <div className="provider-presets" role="group" aria-label="Choose a provider">
              {overview.presets.map((preset) => <button type="button" key={preset.kind} className="gx-chip" onClick={() => void add(preset.kind)}><span className="provider-initial" aria-hidden="true">{preset.name.slice(0, 1)}</span><span>{preset.name}</span></button>)}
              <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={() => setAdding(false)}>Cancel</button>
            </div>}
        </li>
      </ul>
      {overview.fromEnvironment && import.meta.env.DEV && <p className="library-folder-note">These come from the backend’s .env (STT_*, SENSEVOICE_* or QWEN_STT_* settings). Anything you change here is saved in Gunther’s own settings and takes their place.</p>}
      {!overview.persisted && <p className="library-folder-note">This backend has no settings file, so changes last until it restarts.</p>}
    </>}
  </section>;
}
