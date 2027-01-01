import type { TtsOption, TtsOverview, TtsPreset, TtsRole, TtsRoleInput, TtsSampleInput } from "@gunther/contracts";
import { CircleAlert, Loader2, Play, Volume2, X } from "lucide-react";
import { useEffect, useId, useState } from "react";
import { knowledgeApi } from "../api";
import { ProviderEditorShell, ProviderListShell, sameConnection, useRoleChoice, SettingsAreaControls, useAreaOverview, type RoleWrite, voiceDraft, VoiceModels } from "../components/SettingsFields";
import { announceModelsChanged } from "../models/askModel";
import { readAloud } from "./readAloud";
import { allowSpeakerSound, SPEAKER_HINT } from "./speakerAccess";
import { isImeEvent } from "../shortcuts/ime";

const message = (reason: unknown, fallback: string) => reason instanceof Error ? reason.message : fallback;
const megabytes = (bytes: number) => bytes < 1024 * 1024 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;

/** One sample at a time, across the page: a new one stops the last. */
type VoicePreview = { url: string | null; player: HTMLAudioElement | null };
let preview: VoicePreview | null = null;

function releaseSample(sample: VoicePreview) {
  const { player, url } = sample;
  sample.player = null;
  sample.url = null;
  if (player) {
    player.onended = player.onerror = null;
    player.pause();
  }
  if (url) URL.revokeObjectURL(url);
}

function stopSample() {
  const sample = preview;
  preview = null;
  if (sample) releaseSample(sample);
}

async function playSample(payload: TtsSampleInput, onSpeaker: (blocked: boolean) => void): Promise<boolean> {
  stopSample();
  const sample: VoicePreview = { url: null, player: null };
  preview = sample;
  readAloud.stop();
  // On a Mac, ask for what the built-in speakers need while the sample is made.
  try {
    const [, blob] = await Promise.all([
      allowSpeakerSound().then((access) => {
        if (preview === sample) onSpeaker(access === "denied" || access === "restricted");
      }),
      knowledgeApi.ttsSample(payload),
    ]);
    if (preview !== sample) return false;
    sample.url = URL.createObjectURL(blob);
    const player = new Audio(sample.url);
    sample.player = player;
    player.onended = player.onerror = () => releaseSample(sample);
    await player.play();
    return preview === sample && sample.player === player;
  } catch (reason) {
    if (preview !== sample) return false;
    stopSample();
    throw reason;
  }
}

function OptionField({ option, value, onChange }: { option: TtsOption; value: string; onChange: (value: string) => void }) {
  const id = useId();
  const listed = option.choices.some((choice) => choice.value === value);
  const [custom, setCustom] = useState(!listed && option.choices.length > 0 ? true : option.choices.length === 0);
  const [typed, setTyped] = useState(value);
  useEffect(() => setTyped(value), [value]);
  const commit = () => { if (typed.trim() && typed.trim() !== value) onChange(typed.trim()); };
  return <span className="tts-option" title={option.help || undefined}>
    <label htmlFor={id}>{option.label}</label>
    {custom
      ? <input id={id} type="text" value={typed} maxLength={80} spellCheck={false} onChange={(event) => setTyped(event.target.value)} onBlur={commit} onKeyDown={(event) => { if (event.key === "Enter" && !isImeEvent(event)) { event.preventDefault(); commit(); } }} />
      : <select id={id} value={value} onChange={(event) => { if (event.target.value === "\u0000custom") setCustom(true); else onChange(event.target.value); }}>
        {option.choices.map((choice) => <option key={choice.value} value={choice.value}>{choice.label}</option>)}
        {option.allowCustom && <option value={"\u0000custom"}>Other…</option>}
      </select>}
    {custom && option.choices.length > 0 && <button type="button" className="gx-icon-button" aria-label={`Choose ${option.label.toLowerCase()} from the list`} title="Use the list" onClick={() => { setCustom(false); onChange(option.default); }}><X size={12} /></button>}
  </span>;
}

function RoleRow({ role: saved, overview, writeRole, onNotify, sample }: { role: TtsRole; overview: TtsOverview; writeRole: RoleWrite<TtsOverview>; onNotify: (message: string) => void; sample: (payload: TtsSampleInput) => Promise<boolean> }) {
  const id = useId();
  const [hearing, setHearing] = useState(false);
  const [pending, write] = useRoleChoice<TtsRoleInput, TtsOverview>(
    "tts", saved, overview.providers,
    () => ({}),
    (changes) => knowledgeApi.saveTtsRoles({ [saved.id]: changes }),
    writeRole,
    () => onNotify(`${saved.label} saved.`),
    (reason) => onNotify(message(reason, "That could not be saved.")),
  );
  const model = pending.model === undefined ? saved.model : pending.model;
  const provider = overview.providers.find((item) => item.models.some((entry) => entry.ref === model));
  const kind = provider?.kind ?? null;
  const defaults = kind === saved.kind ? saved.options : {};
  const role = { ...saved, ...pending, model, kind, options: pending.options ?? defaults };
  const preset: TtsPreset | undefined = overview.presets.find((item) => item.kind === role.kind);
  const hear = async () => {
    setHearing(true);
    try {
      const voice = provider?.models.find((entry) => entry.ref === role.model);
      await sample({
        options: role.options,
        ...(provider && voice && { providerId: provider.id, model: voice.id }),
      });
    } catch (reason) {
      onNotify(message(reason, "The sample could not be played."));
    } finally {
      setHearing(false);
    }
  };
  return <div className={`model-role tts-role ${role.problem ? "has-problem" : ""}`}>
    <span className="model-role-name"><strong id={`${id}-label`}>{role.label}</strong><small>{role.description}</small></span>
    <div className="model-role-controls">
      <select aria-labelledby={`${id}-label`} value={role.model ?? ""} onChange={(event) => {
        const model = event.target.value || null;
        write((latest) => {
          const change = { ...latest, model };
          const destination = overview.providers.find((item) => item.models.some((option) => option.ref === model));
          if (destination?.kind !== role.kind) delete change.options;
          return change;
        });
      }}>
        <option value="">Off</option>
        {overview.providers.map((provider) => <optgroup key={provider.id} label={provider.name}>
          {provider.models.map((model) => <option key={model.ref} value={model.ref}>{model.label}{provider.keySet || provider.keyShared || provider.keyOptional ? "" : " (needs a key)"}</option>)}
        </optgroup>)}
      </select>
      {role.model && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={hearing || Boolean(role.problem)} onClick={() => void hear()}>{hearing ? <Loader2 size={13} className="is-spinning" /> : <Play size={13} />}Hear</button>}
    </div>
    {role.model && preset && <div className="tts-role-options">
      {preset.options.map((option) => <OptionField key={`${role.kind}-${option.key}`} option={option} value={role.options[option.key] ?? option.default} onChange={(value) => write((latest) => ({ ...latest, options: { ...(latest.options ?? defaults), [option.key]: value } }))} />)}
      <label className="speech-live" title="When an answer is finished it is spoken, like a conversation. You can pause it from the answer.">
        <input type="checkbox" role="switch" checked={role.autoRead} onChange={(event) => write({ autoRead: event.target.checked })} />
        <span>Read new answers automatically</span>
      </label>
    </div>}
    {role.problem && <small className="model-role-problem"><CircleAlert size={12} />{role.problem}</small>}
  </div>;
}

/** Models & Voice → Read aloud. */
export function TtsSettings({ onNotify }: { onNotify: (message: string) => void }) {
  const { overview, updateOverview, problem, unverified, retryRecovery, writeRole, writeArea } = useAreaOverview(
    "tts", knowledgeApi.ttsOverview, "Reading aloud could not be loaded.",
  );
  useEffect(() => stopSample, []);
  const [clearing, setClearing] = useState(false);
  const [speakerBlocked, setSpeakerBlocked] = useState(false);

  const sample = async (payload: TtsSampleInput) => {
    try {
      return await playSample(payload, setSpeakerBlocked);
    } finally {
      announceModelsChanged();
      // Update only the sample's status. A delayed overview must not undo a newer job edit.
      const { providerId } = payload;
      const previous = overview?.providers.find((item) => item.id === providerId);
      void knowledgeApi.ttsOverview().then((next) => {
        const tested = next.providers.find((item) => item.id === providerId);
        if (!tested?.status.check || !previous || !sameConnection(previous, tested)) return;
        updateOverview((current) => ({
          ...current,
          providers: current.providers.map((item) =>
            sameConnection(item, tested) ? { ...item, status: tested.status } : item,
          ),
        }));
      }).catch(() => undefined);
    }
  };

  const clear = async () => {
    setClearing(true);
    try {
      await writeArea(knowledgeApi.clearTtsCache, (latest, { cache }) => ({ ...latest, cache }));
      onNotify("Saved recordings deleted. Answers are read again when you ask.");
    } catch (reason) {
      onNotify(message(reason, "The recordings could not be deleted."));
    } finally {
      setClearing(false);
    }
  };

  const answers = overview?.roles.find((role) => role.id === "answers");
  const speaking = overview?.presets.find((preset) => preset.kind === answers?.kind);
  return <section className="service-settings model-settings tts-settings" aria-labelledby="tts-settings-heading">
    <div className="setting-heading">
      <Volume2 size={16} />
      <span><strong id="tts-settings-heading">Read aloud</strong><small>Have answers spoken to you. The first time an answer is read it is made and kept on this computer; after that it only plays.</small></span>
    </div>
    {!overview && !problem && !unverified && <div className="setting-row"><span><strong>Loading…</strong><small>Asking the local service which voices are set up.</small></span></div>}
    {problem && <div className="setting-row is-problem"><span><strong><CircleAlert size={13} />Unavailable</strong><small>{problem}</small></span></div>}
    {speakerBlocked && <p className="service-outcome is-warning" role="status"><CircleAlert size={14} />{SPEAKER_HINT}</p>}
    <SettingsAreaControls unverified={unverified} retryRecovery={retryRecovery}>
      {overview && <div className="model-roles" role="group" aria-label="Used for">
        <div className="gx-menu-label">Used for</div>
        {overview.roles.map((role) => <RoleRow key={role.id} role={role} overview={overview} writeRole={writeRole} onNotify={onNotify} sample={sample} />)}
        {answers?.model && speaking && <p className="model-roles-note">{speaking.readsStructure
          ? `${speaking.name}'s voice model reads tables and pictures itself.`
          : "Tables, pictures, code and formulas are described in words by your language model before they are spoken, instead of being read cell by cell."}</p>}
      </div>}
    </SettingsAreaControls>
    {overview && <>
      <ProviderListShell providers={overview.providers} presets={overview.presets} onNotify={onNotify}
        add={(kind) => writeArea(() => knowledgeApi.addTtsProvider({ kind }))}>
        {(provider, controls) => <ProviderEditorShell provider={provider} providers={overview.providers} roles={overview.roles}
          area="read_aloud" controls={controls} draftOf={voiceDraft}
          writeProviders={writeArea}
          onSave={(draft) => knowledgeApi.updateTtsProvider(provider.id, draft)}
          onRemove={async () => { await writeArea(() => knowledgeApi.removeTtsProvider(provider.id)); }}
          onTest={async (draft, model) => {
            const { baseUrl, apiKey } = draft;
            const modelsChanged = draft.models.length !== provider.models.length ||
              draft.models.some((item, index) => item.id !== provider.models[index]?.id);
            const played = await sample({
              providerId: provider.id, baseUrl, model, ...(apiKey !== undefined ? { apiKey } : {}),
              ...(modelsChanged && { models: draft.models }),
            });
            return played ? { ok: true, message: "Sample played.", warning: null } : null;
          }}>
          {(fields) => <VoiceModels fields={fields} samples />}
        </ProviderEditorShell>}
      </ProviderListShell>
      <div className="setting-row">
        <span><strong>Saved recordings</strong><small>{overview.cache.clips === 0 ? "None yet." : `${overview.cache.clips} ${overview.cache.clips === 1 ? "answer" : "answers"} · ${megabytes(overview.cache.bytes)}. Deleting them only means answers are made again the next time.`}</small></span>
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={clearing || overview.cache.clips === 0} onClick={() => void clear()}>Delete</button>
      </div>
      {!overview.persisted && <p className="library-folder-note">This backend has no settings file, so changes last until it restarts.</p>}
    </>}
  </section>;
}
