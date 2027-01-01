import type { ServiceField, ServiceSettings as Service, ServiceSettingValue, ServiceTestResult } from "@gunther/contracts";
import { AudioLines, Check, ChevronRight, CircleAlert, FileText, Globe, Plug, TriangleAlert } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { knowledgeApi } from "../api";
import { SecretField, ServiceStatusBadge, useSaveGuard } from "./SettingsFields";
import { announceModelsChanged, confirmDiscardSettingsDrafts, MODELS_CHANGED_EVENT } from "../models/askModel";

type Draft = Record<string, ServiceSettingValue>;
type Values = Record<string, ServiceSettingValue>;

const SERVICE_ICONS: Record<string, ReactNode> = {
  web_search: <Globe size={15} />,
  transcription: <AudioLines size={15} />,
  summaries: <FileText size={15} />,
};

const message = (reason: unknown, fallback: string) => reason instanceof Error ? reason.message : fallback;

/** The values a service's form shows: what is in use, with unsaved changes on top. */
const currentValues = (service: Service, draft: Draft): Values =>
  Object.fromEntries(service.fields.map((field) => [field.key, field.key in draft ? draft[field.key] ?? null : field.value]));

const isShown = (field: ServiceField, values: Values) =>
  !field.shownWhen || field.shownWhen.values.includes(String(values[field.shownWhen.key]));

/** What is wrong with a value, in the words the service would use; null when it can be saved. */
export function fieldProblem(field: ServiceField, value: ServiceSettingValue): string | null {
  if (field.kind === "secret" || field.kind === "toggle" || field.kind === "select") return null;
  const text = value === null || value === undefined ? "" : String(value).trim();
  if (!text) return field.required ? "This cannot be empty." : null;
  if (field.kind === "url") {
    try {
      const url = new URL(text);
      if (url.protocol !== "http:" && url.protocol !== "https:") throw new Error("scheme");
    } catch {
      return "Use a full address starting with http:// or https://.";
    }
  }
  if (field.kind === "number") {
    const number = Number(text);
    if (!Number.isFinite(number)) return "Enter a number.";
    if ((field.min !== null && number < field.min) || (field.max !== null && number > field.max)) return `Use a number from ${field.min} to ${field.max}.`;
  }
  if (field.pattern && !new RegExp(`^(?:${field.pattern})$`).test(text)) return field.patternMessage || "This value is not supported.";
  return null;
}

/** Picking an option (a provider) fills in its defaults, unless someone typed their own. */
function applyPresets(field: ServiceField, choice: string, values: Values): Draft {
  const chosen = field.options.find((option) => option.value === choice);
  const next: Draft = { [field.key]: choice };
  if (!chosen) return next;
  for (const [key, preset] of Object.entries(chosen.presets)) {
    const current = values[key];
    const untouched = current === null || current === "" || field.options.some((option) => option.presets[key] === current);
    if (untouched) next[key] = preset;
  }
  return next;
}

function FieldControl({ field, value, draftValue, onChange, inputId, describedBy, invalid }: {
  field: ServiceField;
  value: ServiceSettingValue;
  draftValue: ServiceSettingValue | undefined;
  onChange: (value: ServiceSettingValue | undefined) => void;
  inputId: string;
  describedBy: string;
  invalid: boolean;
}) {
  if (field.kind === "secret") return <SecretField
    inputId={inputId}
    describedBy={describedBy}
    label={field.label}
    isSet={field.isSet}
    hint={field.hint}
    placeholder={field.isSet ? "Paste a new key" : field.placeholder || "Paste your key"}
    value={typeof draftValue === "string" ? draftValue : undefined}
    onChange={onChange}
  />;
  if (field.kind === "toggle") {
    return <label className="service-switch">
      <input id={inputId} type="checkbox" role="switch" checked={Boolean(value)} aria-describedby={describedBy} onChange={(event) => onChange(event.target.checked)} />
      <i aria-hidden="true" />
    </label>;
  }
  if (field.kind === "select") {
    return <div className="service-segmented" role="radiogroup" aria-labelledby={`${inputId}-label`} aria-describedby={describedBy}>
      {field.options.map((option) => <button
        key={option.value}
        type="button"
        role="radio"
        aria-checked={value === option.value}
        className={value === option.value ? "is-selected" : ""}
        title={option.description || undefined}
        onClick={() => onChange(option.value)}
      >{option.label}</button>)}
    </div>;
  }
  return <input
    id={inputId}
    className={field.kind === "url" ? "is-mono" : ""}
    type={field.kind === "number" ? "number" : field.kind === "url" ? "url" : "text"}
    inputMode={field.kind === "number" ? "decimal" : undefined}
    min={field.min ?? undefined}
    max={field.max ?? undefined}
    step={field.step ?? undefined}
    value={value === null || value === undefined ? "" : String(value)}
    placeholder={field.placeholder || (field.default !== null ? String(field.default) : "")}
    spellCheck={false}
    autoComplete="off"
    aria-invalid={invalid || undefined}
    aria-describedby={describedBy}
    onChange={(event) => onChange(field.kind === "number" && event.target.value !== "" ? Number(event.target.value) : event.target.value)}
  />;
}

function ServiceEditor({ service, persisted, onSaved, onNotify }: {
  service: Service;
  persisted: boolean;
  onSaved: (service: Service) => void;
  onNotify: (message: string) => void;
}) {
  const baseId = useId();
  const [draft, setDraft] = useState<Draft>({});
  const [secretResets, setSecretResets] = useState<Record<string, number>>({});
  const latestDraft = useRef<Draft | null>(draft);
  const editRevision = useRef(0);
  const testSeq = useRef(0);
  const [showProblems, setShowProblems] = useState(false);
  const [submission, setSubmission] = useState<Draft | null>(null);
  const saving = submission !== null;
  const [testing, setTesting] = useState(false);
  const [result, setResult] = useState<ServiceTestResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const values = currentValues(service, draft);
  const shown = service.fields.filter((field) => isShown(field, values));
  const problems = Object.fromEntries(shown.map((field) => [field.key, fieldProblem(field, values[field.key] ?? null)]).filter(([, problem]) => problem));
  const changed = Object.keys(draft).length > 0;
  const invalid = Object.keys(problems).length > 0;

  const unsaved = Object.keys(draft).some((key) => submission?.[key] !== draft[key]);
  const reportFailure = useSaveGuard(
    unsaved ? `Discard unsaved changes to ${service.title}?` : null,
    saving ? `${service.title} changes are still saving.` : null,
    onNotify, setError, editRevision,
  );

  useLayoutEffect(() => {
    latestDraft.current = draft;
    return () => { latestDraft.current = null; };
  }, [draft]);

  useEffect(() => () => { testSeq.current++; }, []);

  const invalidateTest = () => {
    testSeq.current++;
    setTesting(false);
    setResult(null);
    setError(null);
  };

  const change = (field: ServiceField, next: ServiceSettingValue | undefined) => {
    editRevision.current += 1;
    invalidateTest();
    setDraft((current) => {
      const updated = { ...current };
      const incoming: Draft = field.kind === "select" && typeof next === "string"
        ? applyPresets(field, next, currentValues(service, current))
        : next === undefined ? {} : { [field.key]: next };
      if (next === undefined) delete updated[field.key];
      for (const [key, value] of Object.entries(incoming)) {
        const original = service.fields.find((item) => item.key === key);
        // A return to the previous value during Save is an edit to the submitted value.
        if (original && original.kind !== "secret" && original.value === value && !(submission && key in submission)) delete updated[key];
        else updated[key] = value;
      }
      return updated;
    });
  };

  const test = async (payload: Draft = draft) => {
    const seq = ++testSeq.current;
    setTesting(true);
    setError(null);
    try {
      const tested = await knowledgeApi.testServiceSettings(service.id, payload);
      if (seq !== testSeq.current) return;
      setResult(tested);
      if (Object.keys(payload).length === 0) onSaved(tested.service);
    } catch (reason) {
      if (seq === testSeq.current) setError(message(reason, "The connection could not be tested."));
    } finally {
      if (seq === testSeq.current) setTesting(false);
    }
  };

  const resetDraft = (remaining: Draft) => {
    editRevision.current += 1;
    setDraft(remaining);
    // A saved hint can stay the same after replacement. Mask only secrets
    // whose edit session ended, leaving any newer replacements in place.
    setSecretResets((previous) => {
      const next = { ...previous };
      for (const field of service.fields) {
        if (field.kind === "secret" && !(field.key in remaining)) next[field.key] = (next[field.key] ?? 0) + 1;
      }
      return next;
    });
    setShowProblems(false);
  };

  const discard = () => {
    invalidateTest();
    resetDraft({});
  };

  const save = async () => {
    invalidateTest();
    setShowProblems(true);
    if (saving || invalid || !changed) return;
    const submitted = { ...draft };
    setSubmission(submitted);
    try {
      const saved = await knowledgeApi.saveServiceSettings(service.id, submitted);
      onSaved(saved);
      onNotify(`${service.title} saved.${persisted ? "" : " It lasts until the service restarts."}`);
      if (!latestDraft.current) return;
      const remaining = Object.fromEntries(Object.entries(latestDraft.current)
        .filter(([key, value]) => submitted[key] !== value));
      resetDraft(remaining);
      if (Object.keys(remaining).length === 0 && service.canTest
        && saved.status.state !== "not_configured" && saved.status.state !== "off") void test({});
    } catch (reason) {
      reportFailure(message(reason, `${service.title} could not be saved.`));
    } finally {
      if (latestDraft.current) setSubmission(null);
    }
  };

  const outcome = error
    ? <p className="service-outcome is-error" role="alert"><CircleAlert size={14} />{error}</p>
    : result
      ? <p className={`service-outcome ${result.ok ? result.warning ? "is-warning" : "is-ok" : "is-error"}`} role={result.ok ? "status" : "alert"}>
        {result.ok ? result.warning ? <TriangleAlert size={14} /> : <Check size={14} /> : <CircleAlert size={14} />}
        <span>{result.message}{result.warning && <small>{result.warning}</small>}</span>
      </p>
      : testing ? <p className="service-outcome" role="status"><span className="gx-spinner" aria-hidden="true" />Testing the connection…</p> : null;

  return <form className="service-editor" onSubmit={(event) => { event.preventDefault(); void save(); }} noValidate>
    <p className="service-editor-lead">{service.description}{service.note && <> {service.note}</>}</p>
    <div className="service-fields">
      {shown.map((field) => {
        const inputId = `${baseId}-${field.key}`;
        const helpId = `${inputId}-help`;
        const problem = showProblems || field.key in draft ? problems[field.key] : null;
        const selected = field.kind === "select" ? field.options.find((option) => option.value === values[field.key]) : undefined;
        const help = [selected?.description, field.help].filter(Boolean).join(" ");
        return <div className={`service-field ${problem ? "has-problem" : ""}`} key={field.key}>
          <label id={`${inputId}-label`} htmlFor={field.kind === "select" ? undefined : inputId}>
            {field.label}
            {field.source === "environment" && !(field.key in draft) && <span className="service-source" title={`Set as ${field.envVar} in the backend’s environment or .env file. Saving here takes its place.`}>from .env</span>}
          </label>
          <div className="service-control">
            <FieldControl key={field.kind === "secret" ? `${field.key}-${secretResets[field.key] ?? 0}` : field.key} field={field} value={values[field.key] ?? null} draftValue={draft[field.key]} onChange={(next) => change(field, next)} inputId={inputId} describedBy={helpId} invalid={Boolean(problem)} />
            <small id={helpId} className={problem ? "is-problem" : ""}>{problem ?? help}</small>
          </div>
        </div>;
      })}
    </div>
    <footer className="service-editor-footer">
      <div className="service-outcome-slot" aria-live="polite">{outcome}</div>
      <div className="service-actions">
        {service.canTest && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={testing || saving || invalid} onClick={() => void test()}><Plug size={13} />{testing ? "Testing…" : "Test connection"}</button>}
        {changed && <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={saving} onClick={discard}>Discard</button>}
        <button type="submit" className="gx-btn gx-btn-primary gx-btn-sm" disabled={!changed || saving}>{saving ? "Saving…" : "Save"}</button>
      </div>
    </footer>
  </form>;
}

/** Keys, addresses and models for the outside services Gunther uses, drawn from what the service declares. */
/**
 * Online services and their keys. `only` shows some of them, under their own heading, so each can
 * sit in the Settings topic it belongs to (summaries with Models, web search with Search).
 */
export function ServiceSettings({ onNotify, only, heading }: {
  onNotify: (message: string) => void;
  only?: string[];
  heading?: { title: string; description: string };
}) {
  const [services, setServices] = useState<Service[] | null>(null);
  const [persisted, setPersisted] = useState(true);
  const [problem, setProblem] = useState<string | null>(null);
  const [open, setOpen] = useState<string | null>(null);

  const loadSeq = useRef(0);
  useEffect(() => {
    const load = async () => {
      const seq = ++loadSeq.current;
      try {
        const list = await knowledgeApi.serviceSettings();
        if (seq !== loadSeq.current) return;
        setServices(list.services);
        setPersisted(list.persisted);
        setProblem(null);
      } catch (reason) {
        if (seq === loadSeq.current) setProblem(message(reason, "Service settings could not be loaded."));
      }
    };
    void load();
    // Summaries follow the Analysis model: their status changes with Models.
    window.addEventListener(MODELS_CHANGED_EVENT, load);
    return () => {
      loadSeq.current++;
      window.removeEventListener(MODELS_CHANGED_EVENT, load);
    };
  }, []);

  // Refresh every service after a save, and tell Ask (its Web switch follows the key).
  const saved = (next: Service) => {
    // A read started before this save or check knows an older service state.
    loadSeq.current++;
    setServices((current) => current?.map((service) => service.id === next.id ? next : service) ?? null);
    announceModelsChanged();
  };

  return <section className="service-settings" aria-labelledby="service-settings-heading">
    <div className="setting-heading">
      <Plug size={16} />
      <span><strong id="service-settings-heading">{heading?.title ?? "Services"}</strong><small>{heading?.description ?? "Web search and summaries. Changes apply right away, and keys stay on this computer."}</small></span>
    </div>
    {!services && !problem && <div className="setting-row"><span><strong>Loading…</strong><small>Asking the local service which services it uses.</small></span></div>}
    {problem && <div className="setting-row is-problem"><span><strong><CircleAlert size={13} />Unavailable</strong><small>{problem}</small></span></div>}
    {services && <ul className="service-list">
      {services.filter((service) => !only || only.includes(service.id)).map((service) => {
        const expanded = open === service.id;
        const panelId = `service-panel-${service.id}`;
        return <li key={service.id} className={`service-item ${expanded ? "is-open" : ""}`}>
          <button type="button" className="service-summary" aria-expanded={expanded} aria-controls={panelId} onClick={() => {
            if (open === null || confirmDiscardSettingsDrafts()) setOpen(expanded ? null : service.id);
          }}>
            <span className="service-icon" aria-hidden="true">{SERVICE_ICONS[service.id] ?? <Plug size={15} />}</span>
            <span className="service-heading"><strong>{service.title}</strong><small>{service.status.summary}</small></span>
            <ServiceStatusBadge status={service.status} />
            <ChevronRight size={15} className="service-chevron" aria-hidden="true" />
          </button>
          {expanded && <div id={panelId} className="service-panel">
            <ServiceEditor service={service} persisted={persisted} onSaved={saved} onNotify={onNotify} />
          </div>}
        </li>;
      })}
    </ul>}
    {services && !persisted && <p className="library-folder-note">This backend has no settings file, so changes last until it restarts.</p>}
  </section>;
}
