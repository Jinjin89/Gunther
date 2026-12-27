import type {
  FeedAdapterKind, FeedBridgeSettingsOut, FeedCategory, FeedDiscoveredLinkOut, FeedOpmlImportOut,
  FeedPreviewAdapterKind, FeedPreviewEntryOut, FeedPreviewOut, FeedSubscriptionOut,
} from "@gunther/contracts";
import { Check, FileUp, Rss, X } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { knowledgeApi } from "../../api";
import type { KnowledgeBase } from "../../atlas";
import { feedsApi, isFeedWorkspaceConflict } from "../../feedsApi";
import { useEscape } from "../../shortcuts/shortcuts";
import { useModalFocusTrap } from "../../shortcuts/useModalFocusTrap";
import { openSettings } from "../SettingsLayout";
import "../../pages/feeds.css";

interface SubscribeSheetProps {
  open: boolean;
  workspaceId: string;
  onWorkspaceConflict: () => void;
  bases: KnowledgeBase[];
  initialAdapter?: FeedPreviewAdapterKind;
  initialLibraryId?: string | null;
  onClose: () => void;
  onSubscribed: (sub: FeedSubscriptionOut) => void;
  onOpmlImported?: (result: FeedOpmlImportOut) => void;
  onNotify: (message: string) => void;
  onOpenSearchSettings?: () => void;
  onOpenFeedsSettings?: () => void;
}

export const FEED_CATEGORIES: Record<FeedCategory, string> = {
  articles: "Articles", news: "News", papers: "Papers",
  media: "Media", discussions: "Discussions", releases: "Releases",
};

export function CategorySelect({ value, onChange, disabled }: {
  value: FeedCategory; onChange: (category: FeedCategory) => void; disabled?: boolean;
}) {
  return <label className="gx-subscribe-field gx-select-label">Category
    <select value={value} onChange={(event) => onChange(event.target.value as FeedCategory)} disabled={disabled}>
      {Object.entries(FEED_CATEGORIES).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
    </select>
  </label>;
}

const intervals = new Map([
  [0, "Manual only"], [30, "Every 30 min"], [60, "Hourly"], [240, "Every 4 hours"], [1440, "Daily"],
]);

export function RefreshInterval({ value, onChange, disabled }: {
  value: number; onChange: (minutes: number) => void; disabled?: boolean;
}) {
  return <label className="gx-subscribe-field gx-select-label">Refresh cadence
    <select value={value} onChange={(event) => onChange(Number(event.target.value))} disabled={disabled}>
      {!intervals.has(value) && <option value={value}>Every {value} minutes</option>}
      {[...intervals].map(([minutes, name]) => <option key={minutes} value={minutes}>{name}</option>)}
    </select>
  </label>;
}

const modes = [
  { id: "auto", label: "Website or feed" },
  { id: "web_watch", label: "Topic watch" },
  { id: "arxiv", label: "Literature" },
] as const;
const fields = {
  auto: { field: "Website, blog, channel, forum, rsshub:// or feed URL", placeholder: "https://example.com or rsshub://…",
    hint: "Works with RSS, Atom, or JSON feeds, official platform feeds, and web pages without RSS." },
  arxiv: { field: "arXiv query (optional)", placeholder: 'ti:"world model"',
    hint: "Choose one or more categories, enter a query, or combine both." },
  pubmed: { field: "PubMed query", placeholder: '"GLP-1"[Title/Abstract]',
    hint: "Use PubMed field tags and AND, OR or NOT to refine your search." },
  web_watch: { field: "Topic", placeholder: "What would you like to follow?",
    hint: "Preview and refresh send this topic to Tavily, configured in Settings → Search." },
};
const categories = ["cs.AI", "cs.LG", "cs.CL", "stat.ML", "q-fin", "cond-mat", "q-bio", "physics"];
const publication = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" });

function intakeMode(adapter: keyof typeof fields) {
  return adapter === "pubmed" ? "arxiv" : adapter;
}

function published(entry: FeedPreviewEntryOut) {
  if (entry.publishedText) return `Published ${entry.publishedText}`;
  const date = entry.publishedAt ? Date.parse(entry.publishedAt) : NaN;
  return Number.isFinite(date) ? `Published ${publication.format(date)}` : "Publication date unstated";
}

function host(url: string) {
  try { return new URL(url).host; } catch { return ""; }
}

const adapterNames: Record<FeedAdapterKind, string> = {
  rss_atom: "Direct feed", page_links: "Page links", sitemap: "Sitemap", rsshub: "RSSHub",
  arxiv: "arXiv", pubmed: "PubMed", web_watch: "Topic watch",
};

function DiscoveryBadge({ adapter, method }: { adapter: FeedAdapterKind; method: string | null }) {
  const label = method === "official_route" ? "Official route"
    : method === "rsshub_radar" ? "RSSHub Radar" : adapterNames[adapter];
  return <span className="service-badge" style={{ display: "inline-flex", textTransform: "none", letterSpacing: "normal" }}>{label}</span>;
}

function FeedPreview({ preview, candidate }: { preview: FeedPreviewOut; candidate: FeedDiscoveredLinkOut | null }) {
  return <section className="gx-subscribe-preview" aria-label="Feed preview">
    <h3>Preview <DiscoveryBadge adapter={preview.adapter} method={candidate?.method ?? preview.discoveryMethod} /></h3>
    {preview.warning && <small>{preview.warning}</small>}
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
  workspaceId, onWorkspaceConflict, initialAdapter = "auto", onClose, onSubscribed,
  onOpmlImported, onNotify, onOpenSearchSettings = () => openSettings("search"),
  onOpenFeedsSettings = () => openSettings("feeds"),
}: SubscribeSheetProps) {
  const titleId = useId();
  const hintId = useId();
  const dialog = useRef<HTMLElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const revision = useRef(0);
  const bridge = useRef<Promise<FeedBridgeSettingsOut | null> | null>(null);
  const [adapter, setAdapter] = useState<keyof typeof fields>(
    initialAdapter === "arxiv" || initialAdapter === "pubmed" || initialAdapter === "web_watch" ? initialAdapter : "auto",
  );
  const [source, setSource] = useState("");
  const [selected, setSelected] = useState<string[]>([]);
  const [topic, setTopic] = useState<"general" | "news">("general");
  const [webStatus, setWebStatus] = useState<"checking" | "ready" | "unconfigured" | "offline">("checking");
  const [choices, setChoices] = useState<FeedDiscoveredLinkOut[]>([]);
  const [discoveryConfig, setDiscoveryConfig] = useState<Record<string, unknown> | null>(null);
  const [candidate, setCandidate] = useState<FeedDiscoveredLinkOut | null>(null);
  const [preview, setPreview] = useState<FeedPreviewOut | null>(null);
  const [customName, setCustomName] = useState<string | null>(null);
  const [categoryOverride, setCategory] = useState<FeedCategory | null>(null);
  const [intervalMinutes, setIntervalMinutes] = useState(initialAdapter === "web_watch" ? 0 : 240);
  const [busy, setBusy] = useState<"preview" | "subscribe" | "import" | null>(null);
  const [error, setError] = useState<{ message: string; setupBridge?: boolean } | null>(null);
  const saving = busy === "subscribe" || busy === "import";
  const current = fields[adapter];
  const website = adapter === "auto";
  const web = adapter === "web_watch";
  const mode = intakeMode(adapter);
  const literature = mode === "arxiv";
  const name = customName ?? preview?.suggestedTitle ?? "";
  const category = categoryOverride ?? preview?.suggestedCategory ?? candidate?.category
    ?? (literature ? "papers" : web ? "news" : "articles");
  const canPreview = (!web || webStatus === "ready") && (!!source.trim() || (adapter === "arxiv" && selected.length > 0));

  const close = () => { if (!saving) onClose(); };
  useModalFocusTrap(dialog, true, input);
  useEscape(close);
  useEffect(() => () => { revision.current++; }, []);
  useEffect(() => {
    // Native discovery still works if the optional bridge settings are unavailable.
    if (website) bridge.current ??= feedsApi.getBridgeSettings(workspaceId).catch(() => null);
  }, [website, workspaceId]);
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
    setDiscoveryConfig(null);
    setCandidate(null);
    setCustomName(null);
    setError(null);
  }

  function switchAdapter(next: keyof typeof fields) {
    if (next === adapter) return;
    invalidate();
    if (intakeMode(next) !== mode) setCategory(null);
    setAdapter(next);
    setSource("");
    setSelected([]);
    setTopic("general");
    setWebStatus("checking");
    setIntervalMinutes(next === "web_watch" ? 0 : 240);
    input.current?.focus();
  }

  async function previewSource(choice?: FeedDiscoveredLinkOut) {
    if (busy || !canPreview) return;
    const request = ++revision.current;
    const kind = choice?.adapter ?? adapter;
    let query = choice?.url ?? source.trim();
    if (kind === "auto" && !choice && !/^[a-z][a-z0-9+.-]*:/i.test(query)) query = "https://" + query;
    const config = kind === "arxiv" ? { query, categories: selected }
      : kind === "pubmed" ? { query }
      : kind === "web_watch" ? { query, topic }
      : kind === "rsshub" ? {
        route: query.replace(/^rsshub:\/\//i, ""),
        ...(choice?.bridgeOrigin ? { bridgeOrigin: choice.bridgeOrigin } : {}),
      }
      : kind === "sitemap" && discoveryConfig && discoveryConfig.url === query ? discoveryConfig
      : { url: query };
    setBusy("preview");
    setError(null);
    setPreview(null);
    if (candidate !== (choice ?? null)) setCustomName(null);
    setCandidate(choice ?? null);
    if (!choice) setChoices([]);
    const settings = kind === "auto" ? await bridge.current : null;
    try {
      if (request !== revision.current) return;
      const result = await feedsApi.preview(workspaceId, {
        adapter: kind, config,
        ...(settings?.url && settings.radarEnabled && { allowBridgeRadar: true }),
      });
      if (request !== revision.current) return;
      if (result.discoveredFeeds.length) {
        setChoices(result.discoveredFeeds);
        setDiscoveryConfig(result.resolvedConfig ?? null);
        setCandidate(null);
      } else setPreview(result);
    } catch (reason) {
      if (request !== revision.current) return;
      setCandidate(null);
      if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
      setError({
        message: reason instanceof Error ? reason.message : "Could not preview the feed.",
        setupBridge: kind === "auto" && !settings?.url && /^rsshub:\/\//i.test(query),
      });
    } finally {
      if (request === revision.current) setBusy(null);
    }
  }

  async function save(file?: File) {
    if (busy || (!file && !preview)) return;
    const request = ++revision.current;
    setBusy(file ? "import" : "subscribe");
    setError(null);
    try {
      if (file) {
        // Match the OPML decoder's size limit before loading the whole file.
        if (file.size > 2 * 1024 * 1024) throw new Error("Choose an OPML file of 2 MiB or less.");
        const xml = await file.text();
        if (request !== revision.current) return;
        const result = await feedsApi.importOpml(workspaceId, { xml, knowledgeBaseId: null, refreshIntervalMinutes: 0 });
        if (request !== revision.current) return;
        onOpmlImported?.(result);
        onNotify(`OPML · ${result.added} added · ${result.existing} existing · ${result.skipped} skipped${result.errors[0] ? `. ${result.errors[0]}` : ""}`);
      } else if (preview) {
        const subscription = await feedsApi.subscribe(workspaceId, {
          adapter: preview.adapter, config: preview.resolvedConfig, title: name.trim() || null,
          category, knowledgeBaseId: null, refreshIntervalMinutes: intervalMinutes,
        });
        if (request !== revision.current) return;
        onSubscribed(subscription);
        onNotify("Subscribed to the stream.");
      }
      onClose();
    } catch (reason) {
      if (request !== revision.current) return;
      if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
      setError({ message: reason instanceof Error ? reason.message : "Could not save the subscription." });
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
        <div className="gx-tabs gx-subscribe-adapters" role="group" aria-label="Stream type"
          style={{ gridTemplateColumns: "minmax(0, 1.35fr) repeat(2, minmax(0, 1fr))" }}>
          {modes.map(({ id, label }) => <button type="button" key={id} disabled={saving}
            aria-pressed={id === mode} className={id === mode ? "is-active" : ""}
            onClick={() => { if (id !== mode) switchAdapter(id); }}>{label}</button>)}
        </div>
        <form className="gx-subscribe-source" onSubmit={(event) => { event.preventDefault(); void previewSource(); }}>
          {literature && <div className="gx-tabs" role="group" aria-label="Literature source">
            {(["arxiv", "pubmed"] as const).map((kind) => <button key={kind} type="button"
              disabled={saving} aria-pressed={adapter === kind} className={adapter === kind ? "is-active" : ""}
              onClick={() => switchAdapter(kind)}>{kind === "arxiv" ? "arXiv" : "PubMed"}</button>)}
          </div>}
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
                inputMode={website ? "url" : "text"} autoComplete="off" autoCapitalize="none" spellCheck={false}
                placeholder={current.placeholder} onChange={(event) => { invalidate(); setSource(event.target.value); }} />
            </label>
            <button type="submit" className="gx-btn gx-btn-quiet" disabled={!!busy || !canPreview}>
              {busy === "preview" && <span className="gx-spinner" aria-hidden="true" />}
              {website ? "Find updates" : "Preview"}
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
          {choices.map((feed) => <button type="button" key={`${feed.adapter}:${feed.url}`} disabled={!!busy}
            aria-pressed={feed === candidate} onClick={() => void previewSource(feed)}>
            <span>
              <bdi>{feed.title || feed.mediaType}</bdi>
              <small dir="ltr">{feed.url}</small>
              {feed.note && <small dir="auto">{feed.note}</small>}
            </span>
            <DiscoveryBadge adapter={feed.adapter} method={feed.method} />
            {feed === candidate && <Check size={15} aria-hidden="true" />}
          </button>)}
        </div>}
        <span className="gx-sr-only" role="status">
          {busy === "preview" ? "Loading preview…" : preview ? `Preview ready. ${Math.min(3, preview.entries.length)} entries.`
            : choices.length ? `${choices.length} feeds found. Choose a feed to preview.` : ""}
        </span>
        {preview && <>
          <FeedPreview preview={preview} candidate={candidate} />
          <label className="gx-subscribe-field">Custom name
            <input className="gx-subscribe-input" value={name} disabled={saving} placeholder={preview.suggestedTitle}
              onChange={(event) => setCustomName(event.target.value)} />
          </label>
        </>}
        <div className="gx-subscribe-options">
          <CategorySelect value={category} onChange={setCategory} disabled={!!busy} />
          <RefreshInterval value={intervalMinutes} onChange={setIntervalMinutes} disabled={saving} />
        </div>
      </div>
      {error && <div className="gx-subscribe-error" role="alert">
        {error.message}
        {error.setupBridge && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm"
          style={{ display: "flex", whiteSpace: "normal", marginTop: 6 }}
          onClick={() => { onClose(); onOpenFeedsSettings(); }}>
          Set up RSSHub bridge in Settings → Feeds
        </button>}
      </div>}
      <small style={{ padding: "0 var(--inset) 14px" }}>
        New items stay in Feeds temporarily for browsing (unstarred read &amp; dismissed items clear after 14 days of absence from their streams). Nothing enters Inbox or a library until you choose Keep.
      </small>
      <footer>
        <input ref={fileInput} type="file" accept=".opml,.xml" hidden aria-label="OPML file"
          onChange={(event) => {
            const file = event.target.files?.[0];
            event.target.value = "";
            if (file) void save(file);
          }} />
        <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={!!busy}
          onClick={() => fileInput.current?.click()} title="Import streams with manual refresh">
          <FileUp size={14} aria-hidden="true" />{busy === "import" ? "Importing…" : "Import OPML…"}
        </button>
        <button type="button" className="gx-btn gx-btn-quiet" disabled={saving} onClick={close}>Cancel</button>
        <button type="button" className="gx-btn gx-btn-primary" onClick={() => void save()}
          disabled={!!busy || !preview}>{busy === "subscribe" ? "Subscribing…" : "Subscribe"}</button>
      </footer>
    </section>
  </div>;
}
