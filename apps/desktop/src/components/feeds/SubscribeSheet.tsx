import type {
  FeedAdapterKind, FeedDiscoveredLinkOut, FeedOpmlImportOut, FeedPreviewEntryOut,
  FeedPreviewOut, FeedSubscriptionOut,
} from "@gunther/contracts";
import { Check, FileUp, Rss, X } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { knowledgeApi } from "../../api";
import type { KnowledgeBase } from "../../atlas";
import { feedsApi, isFeedWorkspaceConflict } from "../../feedsApi";
import { LibraryPicker } from "../../items/LibraryPicker";
import { useEscape } from "../../shortcuts/shortcuts";
import { useModalFocusTrap } from "../../shortcuts/useModalFocusTrap";
import { openSettings } from "../SettingsLayout";
import "../../pages/feeds.css";

interface SubscribeSheetProps {
  open: boolean;
  workspaceId: string;
  onWorkspaceConflict: () => void;
  bases: KnowledgeBase[];
  initialAdapter?: FeedAdapterKind;
  initialLibraryId?: string | null;
  onClose: () => void;
  onSubscribed: (sub: FeedSubscriptionOut) => void;
  onOpmlImported?: (result: FeedOpmlImportOut) => void;
  onNotify: (message: string) => void;
  onOpenSearchSettings?: () => void;
}

const intervals = new Map([[0, "Manual only"], [240, "Every 4 hours"], [1440, "Daily"]]);

export function RefreshInterval({ value, onChange, disabled }: {
  value: number; onChange: (minutes: number) => void; disabled: boolean;
}) {
  return <label className="gx-subscribe-field gx-select-label">Refresh interval
    <select value={value} onChange={(event) => onChange(Number(event.target.value))} disabled={disabled}>
      {!intervals.has(value) && <option value={value}>Every {value} minutes</option>}
      {[...intervals].map(([minutes, name]) => <option key={minutes} value={minutes}>{name}</option>)}
    </select>
  </label>;
}

const adapters = [
  { id: "rss_atom", label: "Feed URL", field: "Feed or website URL", placeholder: "https://…",
    hint: "Paste an RSS, Atom or JSON Feed link, or a homepage to find its feeds." },
  { id: "arxiv", label: "arXiv", field: "arXiv query (optional)", placeholder: 'ti:"world model"',
    hint: "Choose one or more categories, enter a query, or combine both." },
  { id: "pubmed", label: "PubMed", field: "PubMed query", placeholder: '"GLP-1"[Title/Abstract]',
    hint: "Use PubMed field tags and AND, OR or NOT to refine your search." },
  { id: "web_watch", label: "Web Watch", field: "Topic", placeholder: "What would you like to follow?",
    hint: "Preview and refresh send this topic to your web search provider." },
] as const;
const categories = ["cs.AI", "cs.LG", "cs.CL", "stat.ML", "q-fin", "cond-mat", "q-bio", "physics"];
const publication = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" });

function published(entry: FeedPreviewEntryOut) {
  if (entry.publishedText) return `Published ${entry.publishedText}`;
  const date = entry.publishedAt ? Date.parse(entry.publishedAt) : NaN;
  return Number.isFinite(date) ? `Published ${publication.format(date)}` : "Publication date unstated";
}

function host(url: string) {
  try { return new URL(url).host; } catch { return ""; }
}

function FeedPreview({ preview }: { preview: FeedPreviewOut }) {
  return <section className="gx-subscribe-preview" aria-label="Feed preview">
    <h3>Preview</h3>
    {preview.entries.slice(0, 3).map((entry, index) => (
      <article key={`${entry.url}-${index}`}>
        <small><bdi>{host(entry.url)}</bdi> · {published(entry)}</small>
        <h4 dir="auto">{entry.title || entry.url}</h4>
        {entry.summary && <p dir="auto">{entry.summary}</p>}
      </article>
    ))}
    {!preview.entries.length && <p>No entries to preview yet.</p>}
    {preview.skippedCount > 0 && <small>{preview.skippedCount} skipped during preview</small>}
  </section>;
}

// Unmount on close so queries and preview results never cross subscriptions.
export function SubscribeSheet(props: SubscribeSheetProps) {
  return props.open ? createPortal(<SubscribeDialog key={props.workspaceId} {...props} />, document.body) : null;
}

function SubscribeDialog({
  workspaceId, onWorkspaceConflict,
  bases, initialAdapter = "rss_atom", initialLibraryId, onClose, onSubscribed,
  onOpmlImported, onNotify, onOpenSearchSettings = () => openSettings("search"),
}: SubscribeSheetProps) {
  const titleId = useId();
  const hintId = useId();
  const dialog = useRef<HTMLElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const revision = useRef(0);
  const [adapter, setAdapter] = useState(initialAdapter);
  const [source, setSource] = useState("");
  const [selected, setSelected] = useState<string[]>([]);
  const [topic, setTopic] = useState<"general" | "news">("general");
  const [webStatus, setWebStatus] = useState<"checking" | "ready" | "unconfigured" | "offline">("checking");
  const [choices, setChoices] = useState<FeedDiscoveredLinkOut[]>([]);
  const [preview, setPreview] = useState<FeedPreviewOut | null>(null);
  const [customName, setCustomName] = useState<string | null>(null);
  const [libraryId, setLibraryId] = useState(initialLibraryId ?? "");
  const [intervalMinutes, setIntervalMinutes] = useState(initialAdapter === "web_watch" ? 0 : 240);
  const [busy, setBusy] = useState<"preview" | "subscribe" | "import" | null>(null);
  const [error, setError] = useState("");
  const saving = busy === "subscribe" || busy === "import";
  const current = adapters.find((option) => option.id === adapter)!;
  const web = adapter === "web_watch";
  const name = customName ?? preview?.suggestedTitle ?? "";
  const libraryMissing = !!libraryId && !bases.some((base) => base.id === libraryId);
  const canPreview = (!web || webStatus === "ready") && (!!source.trim() || (adapter === "arxiv" && selected.length > 0));

  const close = () => { if (!saving) onClose(); };
  useModalFocusTrap(dialog, true, input);
  useEscape(close);
  useEffect(() => () => { revision.current++; }, []);
  useEffect(() => {
    if (!web || webStatus !== "checking") return;
    let active = true;
    void knowledgeApi.health().then((health) => {
      if (active) setWebStatus(health.webSearchMode === "tavily" ? "ready" : "unconfigured");
    }).catch(() => { if (active) setWebStatus("offline"); });
    return () => { active = false; };
  }, [web, webStatus]);

  // A preview belongs to exactly one set of source inputs. A late reply cannot
  // re-enable Subscribe after the reader has edited the query or changed tabs.
  function invalidate() {
    revision.current++;
    setBusy(null);
    setPreview(null);
    setChoices([]);
    setError("");
  }

  function switchAdapter(next: FeedAdapterKind) {
    if (next === adapter) return;
    invalidate();
    setAdapter(next);
    setSource("");
    setSelected([]);
    setTopic("general");
    setWebStatus("checking");
    setCustomName(null);
    setIntervalMinutes(next === "web_watch" ? 0 : 240);
    input.current?.focus();
  }

  async function previewSource(discoveredUrl?: string) {
    if (busy || !canPreview) return;
    const request = ++revision.current;
    const query = source.trim();
    const config = adapter === "rss_atom" ? { url: discoveredUrl ?? query }
      : adapter === "arxiv" ? { query, categories: selected }
      : web ? { query, topic } : { query };
    if (discoveredUrl) setSource(discoveredUrl);
    setBusy("preview");
    setError("");
    setPreview(null);
    try {
      const result = await feedsApi.preview(workspaceId, { adapter, config });
      if (request !== revision.current) return;
      if (result.discoveredFeeds.length) setChoices(result.discoveredFeeds);
      else setPreview(result);
    } catch (reason) {
      if (request !== revision.current) return;
      if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
      setError(reason instanceof Error ? reason.message : "Could not preview the feed.");
    } finally {
      if (request === revision.current) setBusy(null);
    }
  }

  async function save(file?: File) {
    if (busy || libraryMissing || (!file && !preview)) return;
    const request = ++revision.current;
    const knowledgeBaseId = libraryId || null;
    setBusy(file ? "import" : "subscribe");
    setError("");
    try {
      if (file) {
        // Match the OPML decoder's size limit before loading the whole file.
        if (file.size > 2 * 1024 * 1024) throw new Error("Choose an OPML file of 2 MiB or less.");
        const xml = await file.text();
        if (request !== revision.current) return;
        const result = await feedsApi.importOpml(workspaceId, { xml, knowledgeBaseId });
        if (request !== revision.current) return;
        onOpmlImported?.(result);
        onNotify(`OPML · ${result.added} added · ${result.existing} existing · ${result.skipped} skipped${result.errors[0] ? `. ${result.errors[0]}` : ""}`);
      } else if (preview) {
        const subscription = await feedsApi.subscribe(workspaceId, {
          adapter: preview.adapter, config: preview.resolvedConfig, title: name.trim() || null,
          knowledgeBaseId, refreshIntervalMinutes: intervalMinutes,
        });
        if (request !== revision.current) return;
        onSubscribed(subscription);
        onNotify("Subscribed to the stream.");
      }
      onClose();
    } catch (reason) {
      if (request !== revision.current) return;
      if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
      setError(reason instanceof Error ? reason.message : "Could not save the subscription.");
    } finally {
      if (request === revision.current) setBusy(null);
    }
  }

  return <div className="gx-sheet-scrim gx-subscribe-scrim" role="presentation" onMouseDown={(event) => {
    if (event.target === event.currentTarget) close();
  }}>
    <section ref={dialog} className="gx-subscribe-sheet" role="dialog" aria-modal="true" aria-labelledby={titleId} tabIndex={-1}>
      <header>
        <Rss size={17} aria-hidden="true" />
        <h2 id={titleId}>Subscribe</h2>
        <button type="button" className="gx-icon-button" onClick={close} disabled={saving} aria-label="Close" title="Close  Esc"><X size={16} /></button>
      </header>
      <div className="gx-subscribe-body">
        <div className="gx-tabs gx-subscribe-adapters" role="group" aria-label="Stream type">
          {adapters.map(({ id, label }) => <button type="button" key={id} disabled={saving}
            aria-pressed={id === adapter} className={id === adapter ? "is-active" : ""}
            onClick={() => switchAdapter(id)}>{label}</button>)}
        </div>
        <form className="gx-subscribe-source" onSubmit={(event) => { event.preventDefault(); void previewSource(); }}>
          {adapter === "arxiv" && <div className="gx-subscribe-categories" role="group" aria-label="arXiv categories">
            {categories.map((category) => {
              const active = selected.includes(category);
              return <button type="button" key={category} className="gx-chip" disabled={saving} aria-pressed={active}
                onClick={() => {
                  invalidate();
                  setSelected(active ? selected.filter((code) => code !== category) : [...selected, category]);
                }}>{category}</button>;
            })}
          </div>}
          {web && <div className="gx-tabs" role="group" aria-label="Web search type">
            {(["general", "news"] as const).map((kind) => <button key={kind} type="button"
              disabled={saving} aria-pressed={topic === kind} className={topic === kind ? "is-active" : ""}
              onClick={() => { if (topic !== kind) { invalidate(); setTopic(kind); } }}>
              {kind === "general" ? "General" : "News"}
            </button>)}
          </div>}
          <div className="gx-subscribe-line">
            <label className="gx-subscribe-field">{current.field}
              <input ref={input} className="gx-subscribe-input" value={source} disabled={saving} aria-describedby={hintId}
                inputMode={adapter === "rss_atom" ? "url" : "text"} autoComplete="off" autoCapitalize="none" spellCheck={false}
                placeholder={current.placeholder} onChange={(event) => { invalidate(); setSource(event.target.value); }} />
            </label>
            <button type="submit" className="gx-btn gx-btn-quiet" disabled={!!busy || !canPreview}>
              {busy === "preview" && <span className="gx-spinner" aria-hidden="true" />}Preview
            </button>
          </div>
          <small id={hintId}>{current.hint}</small>
          {web && webStatus === "checking" && <small role="status">Checking web search…</small>}
          {web && webStatus === "offline" && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm"
            onClick={() => setWebStatus("checking")} disabled={saving}>Couldn’t check web search. Try again</button>}
          {web && webStatus === "unconfigured" && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm"
            onClick={() => { onClose(); onOpenSearchSettings(); }} disabled={saving}>
            Set up web search in Settings → Search
          </button>}
        </form>
        {choices.length > 0 && <div className="gx-subscribe-choices" role="group" aria-label="Discovered feeds">
          <strong>Choose a feed to preview</strong>
          {choices.map((feed) => <button type="button" key={feed.url} disabled={!!busy}
            aria-pressed={feed.url === source} onClick={() => void previewSource(feed.url)}>
            <span><bdi>{feed.title || feed.mediaType}</bdi><small dir="ltr">{feed.url}</small></span>
            {feed.url === source && <Check size={15} aria-hidden="true" />}
          </button>)}
        </div>}
        <span className="gx-sr-only" role="status">
          {busy === "preview" ? "Loading preview…" : preview ? `Preview ready. ${Math.min(3, preview.entries.length)} entries.`
            : choices.length ? `${choices.length} feeds found. Choose a feed to preview.` : ""}
        </span>
        {preview && <FeedPreview preview={preview} />}
        <label className="gx-subscribe-field">Custom name
          <input className="gx-subscribe-input" value={name} disabled={saving} placeholder="Use the suggested name"
            onChange={(event) => setCustomName(event.target.value)} />
        </label>
        <div className="gx-subscribe-options">
          <div className="gx-subscribe-field">Default Library
            <LibraryPicker bases={bases} value={libraryId} onChange={setLibraryId} label="Default Library"
              noneLabel="Inbox" placement="above" disabled={saving} />
          </div>
          <RefreshInterval value={intervalMinutes} onChange={setIntervalMinutes} disabled={saving} />
        </div>
      </div>
      {(libraryMissing || error) && <div className="gx-subscribe-error" role="alert">
        {libraryMissing ? "This library is unavailable. Choose another library or Inbox." : error}
      </div>}
      <footer>
        <input ref={fileInput} type="file" accept=".opml,.xml" hidden aria-label="OPML file"
          onChange={(event) => {
            const file = event.target.files?.[0];
            event.target.value = "";
            if (file) void save(file);
          }} />
        <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={!!busy || libraryMissing}
          onClick={() => fileInput.current?.click()} title="Import a list of feeds with this default library">
          <FileUp size={14} aria-hidden="true" />{busy === "import" ? "Importing…" : "Import OPML…"}
        </button>
        <button type="button" className="gx-btn gx-btn-quiet" disabled={saving} onClick={close}>Cancel</button>
        <button type="button" className="gx-btn gx-btn-primary" onClick={() => void save()}
          disabled={!!busy || !preview || libraryMissing}>{busy === "subscribe" ? "Subscribing…" : "Subscribe"}</button>
      </footer>
    </section>
  </div>;
}
