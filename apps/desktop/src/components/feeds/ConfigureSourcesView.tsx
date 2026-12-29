import type {
  FeedAdapterKind,
  FeedBridgeSettingsOut,
  FeedCatalogEntryOut,
  FeedCatalogOut,
  FeedCategory,
  FeedDiscoveredLinkOut,
  FeedDomain,
  FeedGroupCreateInput,
  FeedGroupOut,
  FeedGroupUpdateInput,
  FeedImportPreviewOut,
  FeedPreviewAdapterKind,
  FeedPreviewEntryOut,
  FeedPreviewOut,
  FeedReaderPolicy,
  FeedSetupPlanOut,
  FeedSubscriptionInput,
  FeedSubscriptionOut,
  FeedSubscriptionUpdateInput,
  FeedTargetLanguage,
} from "@gunther/contracts";
import {
  AlertTriangle,
  ArrowDown,
  ArrowLeft,
  ArrowUp,
  Check,
  ChevronDown,
  Download,
  FileUp,
  Globe,
  LoaderCircle,
  Pause,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Search,
  Settings2,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { ApiRequestError, knowledgeApi } from "../../api";
import type { KnowledgeBase } from "../../atlas";
import { feedsApi, isFeedWorkspaceConflict } from "../../feedsApi";
import { PopMenu } from "../../contents/SectionMenu";
import { LibraryPicker } from "../../items/LibraryPicker";
import { useEscape } from "../../shortcuts/shortcuts";
import { openSettings } from "../SettingsLayout";
import { FeedPackImportModal } from "./FeedPackImportModal";
import {
  CategorySelect,
  FEED_CATEGORIES,
  FEED_DEPTH,
  FEED_DOMAINS,
  ReaderPolicy,
  RefreshInterval,
  StreamConfigFields,
} from "./StreamConfigFields";
import {
  cadenceShort,
  describeAdapterConfig,
  describeSubscription,
  isFeedAdapter,
  isRadarOrFilingAdapter,
  isWatchAdapter,
} from "./streamDescriptions";
import "./configureSources.css";

export interface ConfigureSourcesViewProps {
  workspaceId: string;
  onWorkspaceConflict: () => void;
  bases: KnowledgeBase[];
  streams: FeedSubscriptionOut[];
  groups: FeedGroupOut[];
  initialTab?: "manage" | "add";
  initialEditId?: string | null;
  initialGroupId?: string | null;
  initialAddIntent?: "directory" | "watch" | "website";
  busy: boolean;
  onBack: () => void;
  onChooseStream: (streamId: string) => void;
  onChooseGroup: (groupId: string) => void;
  onRefreshStream: (streamId: string) => void;
  onRefreshGroup: (groupId: string) => void;
  onSubscribed: (sub: FeedSubscriptionOut) => void;
  onEditStream: (stream: FeedSubscriptionOut, changes: FeedSubscriptionUpdateInput) => Promise<boolean>;
  onRemoveStream: (stream: FeedSubscriptionOut) => Promise<boolean>;
  onCreateGroup: (input: FeedGroupCreateInput) => Promise<FeedGroupOut | null>;
  onUpdateGroup: (id: string, input: FeedGroupUpdateInput) => Promise<FeedGroupOut | null>;
  onDeleteGroup: (id: string) => Promise<boolean>;
  onSourcesImported: () => void;
  onExportFeeds: (opts?: { format?: "pack" | "opml"; groupId?: string; groupName?: string }) => Promise<void>;
  onNotify: (message: string) => void;
  onOpenSearchSettings?: () => void;
  onOpenFeedsSettings?: () => void;
}

type SourceFilter = "all" | "watches" | "feeds" | "radars" | "errors";
type AddIntent = "directory" | "watch" | "website";

interface WatchScope {
  id: string;
  title: string;
  description: string;
  adapter: FeedAdapterKind;
  defaultCategory: FeedCategory;
  defaultInterval: number;
  defaultConfig: Record<string, unknown>;
}

const WATCH_SCOPES: WatchScope[] = [
  {
    id: "news",
    title: "Breaking & Industry News",
    description: 'Track keywords or companies across editions (e.g. "NVIDIA", "FDA clinical hold").',
    adapter: "google_news",
    defaultCategory: "news",
    defaultInterval: 60,
    defaultConfig: { mode: "search", query: "", edition: "en-US" },
  },
  {
    id: "sec",
    title: "Company Material Events & Filings",
    description: "SEC EDGAR 8-K material events alongside 10-Q and 10-K filings.",
    adapter: "sec_edgar",
    defaultCategory: "releases",
    defaultInterval: 240,
    defaultConfig: { cik: "", forms: ["8-K", "10-Q", "10-K"] },
  },
  {
    id: "biomed",
    title: "Biomedical Literature",
    description: "PubMed & Europe PMC studies, clinical trials, and bioRxiv/medRxiv preprints.",
    adapter: "pubmed",
    defaultCategory: "papers",
    defaultInterval: 240,
    defaultConfig: { query: "" },
  },
  {
    id: "arxiv",
    title: "AI & Preprints",
    description: "arXiv category watches with optional title, author, or keyword queries.",
    adapter: "arxiv",
    defaultCategory: "papers",
    defaultInterval: 240,
    defaultConfig: { categories: ["cs.AI", "cs.LG"], query: "" },
  },
  {
    id: "openalex",
    title: "All-Discipline Academic",
    description: "OpenAlex newest or most-cited papers across science and humanities.",
    adapter: "openalex",
    defaultCategory: "papers",
    defaultInterval: 240,
    defaultConfig: { query: "", sortBy: "date", openAccessOnly: false },
  },
  {
    id: "web",
    title: "Web Search Watch",
    description: "Broad topic watch powered by Tavily (Settings → Search).",
    adapter: "web_watch",
    defaultCategory: "news",
    defaultInterval: 0,
    defaultConfig: { query: "", topic: "news", domains: [] },
  },
];

const clock = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const publication = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" });

function stableJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(stableJson).join(",")}]`;
  if (value && typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>)
      .filter(([, v]) => v !== undefined)
      .sort(([a], [b]) => a.localeCompare(b));
    return `{${entries.map(([k, v]) => `${JSON.stringify(k)}:${stableJson(v)}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

function publishedText(entry: FeedPreviewEntryOut): string {
  if (entry.publishedText) return `Published ${entry.publishedText}`;
  const date = entry.publishedAt ? Date.parse(entry.publishedAt) : NaN;
  return Number.isFinite(date) ? `Published ${publication.format(date)}` : "Publication date unstated";
}

function hostOf(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return "";
  }
}

function canAutoRead(adapter: FeedAdapterKind, category: FeedCategory): boolean {
  return category !== "papers"
    && adapter !== "arxiv"
    && adapter !== "pubmed"
    && adapter !== "europe_pmc"
    && adapter !== "openalex"
    && adapter !== "sec_edgar";
}

function canPreviewConfig(adapter: FeedAdapterKind, config: Record<string, unknown>): boolean {
  switch (adapter) {
    case "google_news":
      return config.mode === "topic" ? Boolean(String(config.topic ?? "").trim()) : Boolean(String(config.query ?? "").trim());
    case "trending":
      return Boolean(String(config.source ?? "").trim());
    case "sec_edgar":
      return Boolean(String(config.cik ?? "").trim()) && Array.isArray(config.forms) && config.forms.length > 0;
    case "arxiv":
      return Boolean(String(config.query ?? "").trim()) || (Array.isArray(config.categories) && config.categories.length > 0);
    case "rsshub":
      return Boolean(String(config.route ?? "").trim());
    case "rss_atom":
    case "page_links":
    case "sitemap":
      return Boolean(String(config.url ?? "").trim());
    default:
      return Boolean(String(config.query ?? "").trim());
  }
}

function buildSubscribePayload(input: {
  adapter: FeedAdapterKind;
  config: Record<string, unknown>;
  title: string | null;
  category: FeedCategory;
  groupId: string;
  createGroup?: FeedGroupCreateInput | null;
  refreshIntervalMinutes: number;
  readerPolicy: FeedReaderPolicy;
  catalogId?: string | null;
  domain?: FeedDomain | null;
}): FeedSubscriptionInput {
  return {
    adapter: input.adapter,
    config: input.config,
    title: input.title,
    category: input.category,
    knowledgeBaseId: null,
    refreshIntervalMinutes: input.refreshIntervalMinutes,
    readerPolicy: input.readerPolicy,
    ...(input.catalogId && { catalogId: input.catalogId }),
    ...(input.domain && { domain: input.domain }),
    ...(input.createGroup ? { createGroup: input.createGroup } : input.groupId ? { groupId: input.groupId } : {}),
  };
}

function PreviewCard({
  preview,
  onClear,
  onFollow,
  followLabel,
  busy,
}: {
  preview: FeedPreviewOut;
  onClear?: (() => void) | undefined;
  onFollow?: (() => void) | undefined;
  followLabel?: string | undefined;
  busy?: boolean | undefined;
}) {
  const desc = describeAdapterConfig(preview.adapter, preview.resolvedConfig);
  return <section className="cs-preview" aria-label="Feed preview">
    <div className="cs-preview-head">
      <h3>
        Preview
        <span className="cs-kind-badge" data-tone={desc.tone}>{desc.kindLabel}</span>
      </h3>
      <div className="cs-catalog-actions">
        {onClear && <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={busy} onClick={onClear}>Dismiss</button>}
        {onFollow && (
          <button type="button" className="gx-btn gx-btn-primary gx-btn-sm" disabled={busy} onClick={onFollow}>
            {followLabel ?? "Follow"}
          </button>
        )}
      </div>
    </div>
    {preview.warning && <small className="cs-hint">{preview.warning}</small>}
    {preview.entries.slice(0, 3).map((entry, index) => (
      <article key={`${entry.url}-${index}`} className="cs-preview-entry">
        <small><bdi>{hostOf(entry.url)}</bdi> · {publishedText(entry)}</small>
        <h4 dir="auto">{entry.title || entry.url}</h4>
        {entry.summary && <p dir="auto">{entry.summary}</p>}
      </article>
    ))}
    {!preview.entries.length && <p className="cs-hint">No entries to preview yet.</p>}
    {preview.skippedCount > 0 && <small className="cs-hint">{preview.skippedCount} skipped during preview</small>}
  </section>;
}

const FOCUS_PLACEHOLDER = "Optional focus for Group Briefs & signal scoring, e.g. AI chips, biotech trials, macro policy; skip entertainment";

function InlineNewGroupForm({
  bases,
  busy,
  onCreate,
  onCancel,
}: {
  bases: KnowledgeBase[];
  busy: boolean;
  onCreate: (input: FeedGroupCreateInput) => Promise<void>;
  onCancel: () => void;
}) {
  const [name, setName] = useState("");
  const [libraryId, setLibraryId] = useState("");
  const [focus, setFocus] = useState("");
  const trimmed = name.trim();
  return <form
    className="cs-inline-form"
    aria-label="New group"
    onSubmit={(event) => {
      event.preventDefault();
      if (!trimmed || busy) return;
      void onCreate({
        name: trimmed,
        knowledgeBaseId: libraryId || null,
        focus: focus.trim() || null,
      });
    }}
  >
    <label className="cs-field">Group name
      <input
        className="cs-input"
        autoFocus
        maxLength={80}
        disabled={busy}
        value={name}
        placeholder="e.g. Biology, AI & Chips, Market Radar"
        onChange={(event) => setName(event.target.value)}
      />
    </label>
    <div className="cs-field">
      <span>Default Keep library</span>
      <LibraryPicker
        label="Default Keep library"
        bases={bases}
        value={libraryId}
        noneLabel="Inbox"
        disabled={busy}
        onChange={setLibraryId}
      />
    </div>
    <label className="cs-field cs-field-wide">Focus note (optional)
      <input
        className="cs-input"
        maxLength={500}
        disabled={busy}
        value={focus}
        placeholder={FOCUS_PLACEHOLDER}
        onChange={(event) => setFocus(event.target.value)}
      />
    </label>
    <div className="cs-inline-form-actions">
      <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={busy} onClick={onCancel}>Cancel</button>
      <button type="submit" className="gx-btn gx-btn-primary gx-btn-sm" disabled={busy || !trimmed}>Create group</button>
    </div>
  </form>;
}

function normalizeBridgeUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  const trimmed = url.trim().replace(/\/+$/, "");
  return trimmed || null;
}

function InlineStreamEditor({
  stream,
  bases,
  groups,
  busy,
  activeBridgeUrl,
  onSave,
  onCancel,
  onOpenSearchSettings,
}: {
  stream: FeedSubscriptionOut;
  bases: KnowledgeBase[];
  groups: FeedGroupOut[];
  busy: boolean;
  activeBridgeUrl?: string | null | undefined;
  onSave: (changes: FeedSubscriptionUpdateInput) => Promise<boolean>;
  onCancel: () => void;
  onOpenSearchSettings?: (() => void) | undefined;
}) {
  const [title, setTitle] = useState(stream.title);
  const [groupId, setGroupId] = useState(stream.groupId ?? "");
  const [category, setCategory] = useState<FeedCategory>(stream.category ?? "articles");
  const [interval, setIntervalMinutes] = useState(stream.refreshIntervalMinutes);
  const [policy, setPolicy] = useState<FeedReaderPolicy>(stream.readerPolicy);
  const [libraryId, setLibraryId] = useState(stream.knowledgeBaseId ?? "");
  const [config, setConfig] = useState<Record<string, unknown>>(() => ({ ...(stream.config ?? {}) }));
  const [saving, setSaving] = useState(false);

  const configChanged = useMemo(
    () => stableJson(config) !== stableJson(stream.config ?? {}),
    [config, stream.config],
  );

  const changes: FeedSubscriptionUpdateInput = {};
  if (title.trim() !== stream.title) changes.title = title.trim();
  if (groupId !== (stream.groupId ?? "")) {
    if (groupId) changes.groupId = groupId;
    else changes.clearGroup = true;
  }
  if (category !== (stream.category ?? "articles")) changes.category = category;
  if (interval !== stream.refreshIntervalMinutes) changes.refreshIntervalMinutes = interval;
  if (policy !== stream.readerPolicy) changes.readerPolicy = policy;
  if (libraryId !== (stream.knowledgeBaseId ?? "")) {
    if (libraryId) changes.knowledgeBaseId = libraryId;
    else changes.clearKnowledgeBase = true;
  }
  if (configChanged) {
    changes.config = config;
    changes.expectedRevision = stream.editVersion ?? 0;
    changes.confirmReplace = true;
  }

  const disabled = busy || saving;
  const canSave = !disabled && Boolean(title.trim()) && Object.keys(changes).length > 0 && (!configChanged || canPreviewConfig(stream.adapter, config));

  return <form
    className="cs-row-editor"
    aria-label={`Edit ${stream.title}`}
    onSubmit={(event) => {
      event.preventDefault();
      if (!canSave) return;
      setSaving(true);
      void onSave(changes).then((ok) => {
        if (ok) onCancel();
      }).finally(() => setSaving(false));
    }}
  >
    <div className="cs-editor-grid">
      <label className="cs-field">Source name
        <input
          className="cs-input"
          value={title}
          disabled={disabled}
          required
          onChange={(event) => setTitle(event.target.value)}
        />
      </label>
      <label className="cs-field gx-select-label">Group
        <select value={groupId} disabled={disabled} onChange={(event) => setGroupId(event.target.value)}>
          <option value="">Ungrouped</option>
          {groups.map((group) => <option key={group.id} value={group.id}>{group.name}</option>)}
        </select>
      </label>
      <CategorySelect value={category} onChange={setCategory} disabled={disabled} />
      <RefreshInterval value={interval} onChange={setIntervalMinutes} disabled={disabled} />
    </div>

    <div className="cs-field">
      <span>Keep destination override (optional)</span>
      <LibraryPicker
        label="Keep destination override"
        bases={bases}
        value={libraryId}
        noneLabel="Use group default"
        disabled={disabled}
        onChange={setLibraryId}
      />
    </div>

    {(policy === "on_open" || canAutoRead(stream.adapter, category)) && (
      <ReaderPolicy value={policy} onChange={setPolicy} disabled={disabled} />
    )}

    <StreamConfigFields
      adapter={stream.adapter}
      config={config}
      onChange={setConfig}
      disabled={disabled}
      onOpenSearchSettings={onOpenSearchSettings}
    />

    {stream.adapter === "rsshub" && typeof config.bridgeOrigin === "string" && config.bridgeOrigin && (() => {
      const storedUrl = normalizeBridgeUrl(config.bridgeOrigin);
      const currentUrl = normalizeBridgeUrl(activeBridgeUrl);
      const mismatch = Boolean(storedUrl && currentUrl && storedUrl !== currentUrl);
      return <div className={mismatch ? "cs-replace-warning" : "cs-editor-grid"} role={mismatch ? "alert" : undefined}>
        {mismatch && <AlertTriangle size={15} aria-hidden="true" />}
        <span style={{ fontSize: "var(--gx-text-xs)" }}>
          {mismatch
            ? <>This RSSHub stream is bound to <code>{config.bridgeOrigin}</code>, but your active bridge is <code>{activeBridgeUrl}</code>.</>
            : <>Bound to bridge <code>{config.bridgeOrigin}</code>.</>}
        </span>
        {activeBridgeUrl && (
          <button
            type="button"
            className="gx-btn gx-btn-quiet gx-btn-sm"
            disabled={disabled}
            onClick={() => {
              const normalized = normalizeBridgeUrl(activeBridgeUrl);
              if (normalized) setConfig({ ...config, bridgeOrigin: normalized });
            }}
          >
            Rebind to current bridge
          </button>
        )}
      </div>;
    })()}

    {configChanged && (
      <div className="cs-replace-warning" role="alert">
        <AlertTriangle size={15} aria-hidden="true" />
        <span>Changing the source replaces unstarred history for this stream; starred and kept items stay.</span>
      </div>
    )}

    <div className="cs-editor-footer">
      <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={saving} onClick={onCancel}>Cancel</button>
      <button type="submit" className="gx-btn gx-btn-primary gx-btn-sm" disabled={!canSave}>
        {configChanged ? "Verify & replace" : "Save changes"}
      </button>
    </div>
  </form>;
}

/**
 * Full-height Configure Sources surface replacing both `SubscribeSheet` and
 * `StreamsDialog` with grouped management (`Your Sources`) and 3 plain-language
 * intake intents (`+ Add Sources`).
 */
export function ConfigureSourcesView({
  workspaceId,
  onWorkspaceConflict,
  bases,
  streams,
  groups,
  initialTab = "manage",
  initialEditId = null,
  initialGroupId = null,
  initialAddIntent = "directory",
  busy,
  onBack,
  onChooseStream,
  onChooseGroup,
  onRefreshStream,
  onRefreshGroup,
  onSubscribed,
  onEditStream,
  onRemoveStream,
  onCreateGroup,
  onUpdateGroup,
  onDeleteGroup,
  onSourcesImported,
  onExportFeeds,
  onNotify,
  onOpenSearchSettings,
  onOpenFeedsSettings,
}: ConfigureSourcesViewProps) {
  const [tab, setTab] = useState<"manage" | "add">(initialTab);
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>("all");
  const [search, setSearch] = useState("");
  const [creatingGroup, setCreatingGroup] = useState(false);
  const [groupBusy, setGroupBusy] = useState(false);
  const [editingStreamId, setEditingStreamId] = useState<string | null>(initialEditId);
  const [confirmRemoveId, setConfirmRemoveId] = useState<string | null>(null);
  const [renamingGroupId, setRenamingGroupId] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState("");
  const [focusDraft, setFocusDraft] = useState("");
  const [confirmDeleteGroupId, setConfirmDeleteGroupId] = useState<string | null>(null);
  const [previewingPack, setPreviewingPack] = useState(false);
  const [importingPack, setImportingPack] = useState(false);
  const [packError, setPackError] = useState<string | null>(null);
  const [packModal, setPackModal] = useState<{
    sessionKey: number;
    filename: string;
    content: string;
    preview: FeedImportPreviewOut;
  } | null>(null);
  const [exportingFeeds, setExportingFeeds] = useState(false);
  const packRequestSeq = useRef(0);
  const packSessionSeq = useRef(0);
  const exportSeq = useRef(0);
  const importButtonRef = useRef<HTMLButtonElement>(null);
  const packErrorBannerRef = useRef<HTMLDivElement>(null);
  const hadPackModalRef = useRef(false);
  const skipRestoreImportFocus = useRef(false);

  // AI Source Setup Assistant state
  const [setupGoal, setSetupGoal] = useState("");
  const [setupLang, setSetupLang] = useState<FeedTargetLanguage>("en");
  const [setupDrafting, setSetupDrafting] = useState(false);
  const [setupApplying, setSetupApplying] = useState(false);
  const [setupNeedsModel, setSetupNeedsModel] = useState(false);
  const [setupError, setSetupError] = useState<string | null>(null);
  const [setupPlan, setSetupPlan] = useState<FeedSetupPlanOut | null>(null);
  const [planGroupName, setPlanGroupName] = useState("");
  const [planGroupFocus, setPlanGroupFocus] = useState("");
  const [planExistingGroupId, setPlanExistingGroupId] = useState("");
  const [planChecked, setPlanChecked] = useState<Set<number>>(() => new Set());
  const planRequestSeq = useRef(0);
  const mountedRef = useRef(true);
  const workspaceRef = useRef(workspaceId);
  workspaceRef.current = workspaceId;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      planRequestSeq.current++;
      packRequestSeq.current++;
      exportSeq.current++;
    };
  }, []);

  useEffect(() => {
    planRequestSeq.current++;
    packRequestSeq.current++;
    exportSeq.current++;
    if (hadPackModalRef.current) skipRestoreImportFocus.current = true;
    setSetupPlan(null);
    setSetupDrafting(false);
    setSetupApplying(false);
    setSetupNeedsModel(false);
    setSetupError(null);
    setPackModal(null);
    setPreviewingPack(false);
    setImportingPack(false);
    setPackError(null);
    setExportingFeeds(false);
  }, [workspaceId]);

  useEffect(() => {
    if (packModal) {
      hadPackModalRef.current = true;
      skipRestoreImportFocus.current = false;
      return;
    }
    if (!hadPackModalRef.current) return;
    hadPackModalRef.current = false;
    if (skipRestoreImportFocus.current) {
      skipRestoreImportFocus.current = false;
      return;
    }
    const raf = window.requestAnimationFrame(() => {
      importButtonRef.current?.focus();
    });
    return () => window.cancelAnimationFrame(raf);
  }, [packModal]);

  useEffect(() => {
    if (packError && !packModal) {
      packErrorBannerRef.current?.scrollIntoView?.({ block: "nearest" });
    }
  }, [packError, packModal]);

  // Add tab state
  const [targetGroupId, setTargetGroupId] = useState(initialGroupId ?? "");
  const [addIntent, setAddIntent] = useState<AddIntent>(initialAddIntent);
  const [catalog, setCatalog] = useState<FeedCatalogOut | null>(null);
  const [catalogError, setCatalogError] = useState(false);
  const [catalogDomain, setCatalogDomain] = useState<FeedDomain | "">("");
  const [catalogLang, setCatalogLang] = useState<FeedTargetLanguage | "">("");
  const [catalogSearch, setCatalogSearch] = useState("");
  const [followedCatalogIds, setFollowedCatalogIds] = useState<Set<string>>(() => new Set());
  const [followingCatalogId, setFollowingCatalogId] = useState<string | null>(null);
  const [catalogPreview, setCatalogPreview] = useState<{ entry: FeedCatalogEntryOut; preview: FeedPreviewOut } | null>(null);
  const [addError, setAddError] = useState<{ message: string; setupBridge?: boolean } | null>(null);
  const [addBusy, setAddBusy] = useState<"preview" | "subscribe" | null>(null);

  // Watch intent state
  const [scopeId, setScopeId] = useState<string>("news");
  const [watchAdapter, setWatchAdapter] = useState<FeedAdapterKind>("google_news");
  const [watchConfig, setWatchConfig] = useState<Record<string, unknown>>({ mode: "search", query: "", edition: "en-US" });
  const [watchCategory, setWatchCategory] = useState<FeedCategory>("news");
  const [watchInterval, setWatchInterval] = useState(60);
  const [watchPolicy, setWatchPolicy] = useState<FeedReaderPolicy>("manual");
  const [watchTitle, setWatchTitle] = useState<string | null>(null);
  const [watchPreview, setWatchPreview] = useState<FeedPreviewOut | null>(null);
  const [webStatus, setWebStatus] = useState<"checking" | "ready" | "unconfigured" | "offline">("checking");

  // Website / Feed / RSSHub intent state
  const [urlInput, setUrlInput] = useState("");
  const [websiteChoices, setWebsiteChoices] = useState<FeedDiscoveredLinkOut[]>([]);
  const [websiteDiscoveryConfig, setWebsiteDiscoveryConfig] = useState<Record<string, unknown> | null>(null);
  const [websiteCandidate, setWebsiteCandidate] = useState<FeedDiscoveredLinkOut | null>(null);
  const [websitePreview, setWebsitePreview] = useState<FeedPreviewOut | null>(null);
  const [websiteTitle, setWebsiteTitle] = useState<string | null>(null);
  const [websiteCategory, setWebsiteCategory] = useState<FeedCategory>("articles");
  const [websiteInterval, setWebsiteInterval] = useState(240);
  const [websitePolicy, setWebsitePolicy] = useState<FeedReaderPolicy>("manual");

  const fileInputRef = useRef<HTMLInputElement>(null);
  const watchInputRef = useRef<HTMLInputElement>(null);
  const urlInputRef = useRef<HTMLInputElement>(null);
  const bridgeRef = useRef<Promise<FeedBridgeSettingsOut | null> | null>(null);
  const [activeBridgeUrl, setActiveBridgeUrl] = useState<string | null>(null);
  const requestSeq = useRef(0);
  const groupRefs = useRef(new Map<string, HTMLElement>());

  const hasOpenSubState = Boolean(
    editingStreamId || confirmRemoveId || renamingGroupId || confirmDeleteGroupId || creatingGroup,
  );

  useEscape(() => {
    if (confirmRemoveId) setConfirmRemoveId(null);
    else if (confirmDeleteGroupId) setConfirmDeleteGroupId(null);
    else if (renamingGroupId) setRenamingGroupId(null);
    else if (editingStreamId) setEditingStreamId(null);
    else if (creatingGroup) setCreatingGroup(false);
    else onBack();
  }, true, hasOpenSubState ? "close" : "blur");

  useEffect(() => {
    if (tab === "manage" && initialGroupId) {
      const node = groupRefs.current.get(initialGroupId);
      node?.scrollIntoView?.({ block: "nearest" });
    }
  }, [initialGroupId, tab]);

  useEffect(() => {
    if (tab !== "add" || catalog || catalogError) return;
    let active = true;
    void feedsApi.getCatalog(workspaceId).then((data) => {
      if (active) setCatalog(data);
    }).catch((reason) => {
      if (!active) return;
      if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
      setCatalogError(true);
    });
    return () => { active = false; };
  }, [tab, catalog, catalogError, workspaceId, onWorkspaceConflict]);

  const hasRsshubStream = useMemo(
    () => streams.some((stream) => stream.adapter === "rsshub"),
    [streams],
  );

  useEffect(() => {
    if ((tab === "add" && addIntent === "website") || (tab === "manage" && hasRsshubStream)) {
      let active = true;
      bridgeRef.current ??= feedsApi.getBridgeSettings(workspaceId).catch(() => null);
      void bridgeRef.current.then((settings) => {
        if (active) setActiveBridgeUrl(settings?.url || null);
      });
      return () => { active = false; };
    }
    return undefined;
  }, [tab, addIntent, hasRsshubStream, workspaceId]);

  useEffect(() => {
    if (tab !== "add" || addIntent !== "watch" || watchAdapter !== "web_watch" || webStatus !== "checking") return;
    let active = true;
    void knowledgeApi.health().then((health) => {
      if (active) setWebStatus(health.webSearchMode === "tavily" ? "ready" : "unconfigured");
    }).catch(() => {
      if (active) setWebStatus("offline");
    });
    return () => { active = false; };
  }, [tab, addIntent, watchAdapter, webStatus]);

  useEffect(() => () => { requestSeq.current++; }, []);

  const sortedGroups = useMemo(
    () => [...groups].sort((a, b) => a.position - b.position || a.name.localeCompare(b.name)),
    [groups],
  );

  const errorCount = useMemo(
    () => streams.filter((stream) => stream.lastStatus === "error").length,
    [streams],
  );

  const groupNameById = useMemo(
    () => new Map(groups.map((group) => [group.id, group.name])),
    [groups],
  );
  const activeTargetGroupId = targetGroupId && groupNameById.has(targetGroupId) ? targetGroupId : "";

  const filteredStreams = useMemo(() => {
    const needle = search.trim().toLocaleLowerCase();
    return streams.filter((stream) => {
      if (sourceFilter === "watches" && !isWatchAdapter(stream.adapter, stream.config)) return false;
      if (sourceFilter === "feeds" && !isFeedAdapter(stream.adapter, stream.config)) return false;
      if (sourceFilter === "radars" && !isRadarOrFilingAdapter(stream.adapter)) return false;
      if (sourceFilter === "errors" && stream.lastStatus !== "error") return false;
      if (!needle) return true;
      const desc = describeSubscription(stream);
      const groupName = stream.groupName ?? (stream.groupId ? groupNameById.get(stream.groupId) : "") ?? "";
      return [stream.title, desc.kindLabel, desc.recipe, stream.siteUrl ?? "", stream.finalUrl ?? "", groupName]
        .some((value) => value.toLocaleLowerCase().includes(needle));
    });
  }, [streams, sourceFilter, search, groupNameById]);

  const streamsByGroup = useMemo(() => {
    const map = new Map<string, FeedSubscriptionOut[]>();
    const ungrouped: FeedSubscriptionOut[] = [];
    for (const stream of filteredStreams) {
      if (stream.groupId && groupNameById.has(stream.groupId)) {
        const list = map.get(stream.groupId) ?? [];
        list.push(stream);
        map.set(stream.groupId, list);
      } else {
        ungrouped.push(stream);
      }
    }
    return { map, ungrouped };
  }, [filteredStreams, groupNameById]);

  const totalCountByGroupId = useMemo(() => {
    const counts = new Map<string, number>();
    for (const stream of streams) {
      if (stream.groupId) counts.set(stream.groupId, (counts.get(stream.groupId) ?? 0) + 1);
    }
    return counts;
  }, [streams]);

  const filtersActive = Boolean(search.trim()) || sourceFilter !== "all";
  const allBusy = busy || groupBusy || previewingPack || importingPack || exportingFeeds || setupApplying;

  const followedIds = useMemo(() => {
    const ids = new Set(followedCatalogIds);
    for (const stream of streams) {
      if (stream.catalogId) ids.add(stream.catalogId);
    }
    return ids;
  }, [streams, followedCatalogIds]);

  const filteredCatalog = useMemo(() => {
    if (!catalog) return [];
    const term = catalogSearch.trim().toLocaleLowerCase();
    return catalog.entries.filter((entry) => {
      if (catalogDomain && entry.domain !== catalogDomain) return false;
      if (catalogLang && entry.language !== catalogLang) return false;
      if (!term) return true;
      return [entry.title, entry.titleZh, entry.publisher, entry.description, entry.descriptionZh]
        .some((value) => value.toLocaleLowerCase().includes(term));
    });
  }, [catalog, catalogDomain, catalogLang, catalogSearch]);

  async function handleCreateGroup(input: FeedGroupCreateInput, selectAfter = false) {
    setGroupBusy(true);
    try {
      const created = await onCreateGroup(input);
      if (created) {
        setCreatingGroup(false);
        if (selectAfter) setTargetGroupId(created.id);
      }
    } finally {
      setGroupBusy(false);
    }
  }

  async function handleMoveGroup(index: number, delta: -1 | 1) {
    const reordered = [...sortedGroups];
    const [moved] = reordered.splice(index, 1);
    if (!moved) return;
    const nextIndex = index + delta;
    if (nextIndex < 0 || nextIndex >= sortedGroups.length) return;
    reordered.splice(nextIndex, 0, moved);
    const updates = reordered
      .map((group, position) => ({ group, position }))
      .filter(({ group, position }) => group.position !== position);
    if (!updates.length) return;
    setGroupBusy(true);
    try {
      for (const { group, position } of updates) {
        const updated = await onUpdateGroup(group.id, { position });
        if (!updated) return;
      }
    } finally {
      setGroupBusy(false);
    }
  }

  async function handlePackFile(file: File) {
    if (previewingPack || importingPack) return;
    setPackError(null);
    if (file.size > 2 * 1024 * 1024) {
      const message = "Choose a feeds pack or OPML file of 2 MiB or less.";
      setPackError(message);
      onNotify(message);
      return;
    }
    const seq = ++packRequestSeq.current;
    const targetWorkspace = workspaceId;
    setPreviewingPack(true);
    try {
      const content = await file.text();
      if (!mountedRef.current || seq !== packRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
      const preview = await feedsApi.previewPackImport(targetWorkspace, { content });
      if (!mountedRef.current || seq !== packRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
      setPackModal({ sessionKey: ++packSessionSeq.current, filename: file.name, content, preview });
    } catch (reason) {
      if (!mountedRef.current || seq !== packRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
      if (isFeedWorkspaceConflict(reason)) {
        onWorkspaceConflict();
        return;
      }
      const message = reason instanceof Error ? reason.message : "Could not read feeds file.";
      setPackError(message);
      onNotify(message);
    } finally {
      if (mountedRef.current && seq === packRequestSeq.current) setPreviewingPack(false);
    }
  }

  async function handleRefreshPackPreview() {
    if (!packModal || previewingPack || importingPack) return;
    const current = packModal;
    const seq = ++packRequestSeq.current;
    const targetWorkspace = workspaceId;
    setPreviewingPack(true);
    setPackError(null);
    try {
      const preview = await feedsApi.previewPackImport(targetWorkspace, { content: current.content });
      if (!mountedRef.current || seq !== packRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
      setPackModal({ sessionKey: current.sessionKey, filename: current.filename, content: current.content, preview });
    } catch (reason) {
      if (!mountedRef.current || seq !== packRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
      if (isFeedWorkspaceConflict(reason)) {
        skipRestoreImportFocus.current = true;
        setPackModal(null);
        onWorkspaceConflict();
        return;
      }
      const message = reason instanceof Error ? reason.message : "Could not refresh import preview.";
      setPackError(message);
      onNotify(message);
    } finally {
      if (mountedRef.current && seq === packRequestSeq.current) setPreviewingPack(false);
    }
  }

  function handleClosePackModal(opts?: { skipFocusRestore?: boolean }) {
    if (importingPack) return;
    packRequestSeq.current++;
    setPreviewingPack(false);
    if (opts?.skipFocusRestore) skipRestoreImportFocus.current = true;
    setPackModal(null);
    setPackError(null);
  }

  async function handleConfirmPackImport(selectedIndices: number[]) {
    if (!packModal || importingPack || previewingPack) return;
    const current = packModal;
    const seq = ++packRequestSeq.current;
    const targetWorkspace = workspaceId;
    setImportingPack(true);
    setPackError(null);
    try {
      const result = await feedsApi.importPack(targetWorkspace, {
        content: current.content,
        selectedIndices,
        bridgeRevision: current.preview.bridgeRevision,
      });
      if (!mountedRef.current || seq !== packRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
      setPackModal(null);
      setTab("manage");
      setSourceFilter("all");
      setSearch("");
      onSourcesImported();
      const parts = [`Imported ${result.added} ${result.added === 1 ? "source" : "sources"}`];
      if (result.skipped > 0) parts.push(`${result.skipped} skipped`);
      if (result.existing > 0) parts.push(`${result.existing} already subscribed`);
      onNotify(`${parts.join(" · ")}.`);
    } catch (reason) {
      if (!mountedRef.current || seq !== packRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
      if (isFeedWorkspaceConflict(reason)) {
        skipRestoreImportFocus.current = true;
        setPackModal(null);
        onWorkspaceConflict();
        return;
      }
      setPackError(reason instanceof Error ? reason.message : "Could not import sources.");
    } finally {
      if (mountedRef.current && seq === packRequestSeq.current) setImportingPack(false);
    }
  }

  async function handleDraftSetupPlan() {
    const goal = setupGoal.trim();
    if (!goal || setupDrafting || setupApplying) return;
    const seq = ++planRequestSeq.current;
    const targetWorkspace = workspaceId;
    setSetupDrafting(true);
    setSetupNeedsModel(false);
    setSetupError(null);
    setSetupPlan(null);
    try {
      const plan = await feedsApi.draftSetupPlan(targetWorkspace, { goal, language: setupLang });
      if (!mountedRef.current || seq !== planRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
      setSetupPlan(plan);
      setPlanGroupName(plan.groupName);
      setPlanGroupFocus(plan.groupFocus ?? "");
      setPlanExistingGroupId("");
      setPlanChecked(new Set(
        plan.items.flatMap((item, index) => (item.alreadyFollowed ? [] : [index])),
      ));
    } catch (reason) {
      if (!mountedRef.current || seq !== planRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
      if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
      if (reason instanceof ApiRequestError && reason.status === 409) {
        setSetupNeedsModel(true);
      } else {
        setSetupError(reason instanceof Error ? reason.message : "Could not draft a setup plan.");
      }
    } finally {
      if (mountedRef.current && seq === planRequestSeq.current) setSetupDrafting(false);
    }
  }

  async function handleApplySetupPlan() {
    if (!setupPlan || setupApplying) return;
    const selectedEntries = setupPlan.items
      .map((item, index) => ({ item, index }))
      .filter(({ item, index }) => !item.alreadyFollowed && planChecked.has(index));
    if (!selectedEntries.length) return;
    const chosenExisting = planExistingGroupId
      ? groups.find((group) => group.id === planExistingGroupId) ?? null
      : null;
    if (planExistingGroupId && !chosenExisting) {
      setSetupError("The selected destination group no longer exists. Choose another group or create a new one.");
      return;
    }
    const desiredName = planGroupName.trim();
    if (!chosenExisting && !desiredName) return;

    if (!chosenExisting) {
      const collision = groups.find(
        (group) => group.name.trim().toLocaleLowerCase() === desiredName.toLocaleLowerCase(),
      );
      if (collision) {
        setSetupError(`A group named "${collision.name}" already exists. Select it under Destination or choose a different name.`);
        return;
      }
    }

    const seq = ++planRequestSeq.current;
    const targetWorkspace = workspaceId;
    setSetupApplying(true);
    setSetupError(null);
    try {
      let resolvedGroupId: string | null = chosenExisting?.id ?? null;
      let resolvedGroupName = chosenExisting?.name ?? desiredName;
      let added = 0;
      const succeededIndices = new Set<number>();
      const failures: string[] = [];
      let missingGroupAttachment = false;
      for (const { item, index } of selectedEntries) {
        if (!mountedRef.current || seq !== planRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
        const catalogEntry = item.catalogId
          ? catalog?.entries.find((entry) => entry.id === item.catalogId)
          : undefined;
        const refreshIntervalMinutes = catalogEntry
          ? catalogEntry.refreshIntervalMinutes
          : item.adapter === "web_watch" ? 0 : 240;
        const createGroup = !resolvedGroupId
          ? { name: desiredName, focus: planGroupFocus.trim() || null }
          : null;
        try {
          const sub = await feedsApi.subscribe(targetWorkspace, buildSubscribePayload({
            adapter: item.adapter,
            config: item.config,
            title: item.title,
            category: item.category,
            groupId: resolvedGroupId ?? "",
            createGroup,
            refreshIntervalMinutes,
            readerPolicy: "manual",
            catalogId: item.catalogId,
            domain: catalogEntry?.domain ?? null,
          }));
          if (!mountedRef.current || seq !== planRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
          if (createGroup) {
            if (!sub.groupId) {
              missingGroupAttachment = true;
              failures.push(item.title);
              onSubscribed(sub);
              continue;
            }
            resolvedGroupId = sub.groupId;
            resolvedGroupName = sub.groupName ?? desiredName;
          } else if (sub.groupId !== resolvedGroupId) {
            missingGroupAttachment = true;
            failures.push(item.title);
            onSubscribed(sub);
            continue;
          }
          added += 1;
          succeededIndices.add(index);
          if (item.catalogId) {
            setFollowedCatalogIds((prev) => new Set(prev).add(item.catalogId!));
          }
          onSubscribed(sub);
        } catch (reason) {
          if (isFeedWorkspaceConflict(reason)) {
            onWorkspaceConflict();
            return;
          }
          failures.push(item.title);
        }
      }

      if (!mountedRef.current || seq !== planRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
      if (added > 0 && chosenExisting && !chosenExisting.focus?.trim() && planGroupFocus.trim()) {
        await onUpdateGroup(chosenExisting.id, { focus: planGroupFocus.trim() });
        if (!mountedRef.current || seq !== planRequestSeq.current || workspaceRef.current !== targetWorkspace) return;
      }
      if (added > 0) {
        onNotify(
          failures.length
            ? `Added ${added} ${added === 1 ? "source" : "sources"} to ${resolvedGroupName} (${failures.length} failed).`
            : `Added ${added} ${added === 1 ? "source" : "sources"} to ${resolvedGroupName}.`,
        );
      }
      if (failures.length > 0) {
        setSetupPlan((current) => current ? {
          ...current,
          items: current.items.map((item, idx) => (
            succeededIndices.has(idx) ? { ...item, alreadyFollowed: true } : item
          )),
        } : null);
        if (added > 0 && resolvedGroupId) setPlanExistingGroupId(resolvedGroupId);
        setPlanChecked((prev) => {
          const next = new Set(prev);
          for (const idx of succeededIndices) next.delete(idx);
          return next;
        });
        setSetupError(
          missingGroupAttachment
            ? `Could not attach to group: ${failures.join(", ")}. You can retry or move them from Your Sources.`
            : `Could not add: ${failures.join(", ")}. You can retry the remaining checked sources.`,
        );
        return;
      }
      setSetupPlan(null);
      setSetupGoal("");
    } finally {
      if (mountedRef.current && seq === planRequestSeq.current) setSetupApplying(false);
    }
  }

  async function handleExport(opts?: { format?: "pack" | "opml"; groupId?: string; groupName?: string }) {
    if (exportingFeeds) return;
    const seq = ++exportSeq.current;
    const targetWorkspace = workspaceId;
    setExportingFeeds(true);
    try {
      await onExportFeeds(opts);
    } finally {
      if (mountedRef.current && seq === exportSeq.current && workspaceRef.current === targetWorkspace) {
        setExportingFeeds(false);
      }
    }
  }

  async function followCatalogEntry(entry: FeedCatalogEntryOut) {
    if (followingCatalogId || addBusy) return;
    setFollowingCatalogId(entry.id);
    setAddError(null);
    try {
      const sub = await feedsApi.subscribe(workspaceId, buildSubscribePayload({
        adapter: entry.adapter,
        config: entry.config,
        title: entry.title,
        category: entry.category,
        groupId: activeTargetGroupId,
        refreshIntervalMinutes: entry.refreshIntervalMinutes,
        readerPolicy: "manual",
        catalogId: entry.id,
        domain: entry.domain,
      }));
      setFollowedCatalogIds((prev) => new Set(prev).add(entry.id));
      setCatalogPreview((current) => current?.entry.id === entry.id ? null : current);
      onSubscribed(sub);
      onNotify(`Following ${entry.title}.`);
    } catch (reason) {
      if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
      setAddError({ message: reason instanceof Error ? reason.message : "Could not follow this source." });
    } finally {
      setFollowingCatalogId(null);
    }
  }

  async function previewCatalogEntry(entry: FeedCatalogEntryOut) {
    if (addBusy || followingCatalogId) return;
    const seq = ++requestSeq.current;
    setAddBusy("preview");
    setAddError(null);
    setCatalogPreview(null);
    try {
      const result = await feedsApi.preview(workspaceId, {
        adapter: entry.adapter as FeedPreviewAdapterKind,
        config: entry.config,
      });
      if (seq !== requestSeq.current) return;
      setCatalogPreview({ entry, preview: result });
    } catch (reason) {
      if (seq !== requestSeq.current) return;
      if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
      setAddError({ message: reason instanceof Error ? reason.message : "Could not preview this source." });
    } finally {
      if (seq === requestSeq.current) setAddBusy(null);
    }
  }

  function selectWatchScope(scope: WatchScope) {
    requestSeq.current++;
    setScopeId(scope.id);
    setWatchAdapter(scope.adapter);
    setWatchConfig({ ...scope.defaultConfig });
    setWatchCategory(scope.defaultCategory);
    setWatchInterval(scope.defaultInterval);
    setWatchPolicy("manual");
    setWatchTitle(null);
    setWatchPreview(null);
    setAddError(null);
    setAddBusy(null);
    if (scope.adapter === "web_watch") setWebStatus("checking");
    watchInputRef.current?.focus();
  }

  async function previewWatch() {
    if (addBusy || !canPreviewConfig(watchAdapter, watchConfig)) return;
    if (watchAdapter === "web_watch" && webStatus !== "ready") return;
    const seq = ++requestSeq.current;
    setAddBusy("preview");
    setAddError(null);
    setWatchPreview(null);
    try {
      const result = await feedsApi.preview(workspaceId, {
        adapter: watchAdapter as FeedPreviewAdapterKind,
        config: watchConfig,
      });
      if (seq !== requestSeq.current) return;
      setWatchPreview(result);
      setWatchCategory(result.suggestedCategory ?? watchCategory);
    } catch (reason) {
      if (seq !== requestSeq.current) return;
      if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
      setAddError({ message: reason instanceof Error ? reason.message : "Could not preview this watch." });
    } finally {
      if (seq === requestSeq.current) setAddBusy(null);
    }
  }

  async function subscribeWatch() {
    if (!watchPreview || addBusy) return;
    const seq = ++requestSeq.current;
    setAddBusy("subscribe");
    setAddError(null);
    try {
      const sub = await feedsApi.subscribe(workspaceId, buildSubscribePayload({
        adapter: watchPreview.adapter,
        config: watchPreview.resolvedConfig,
        title: (watchTitle ?? watchPreview.suggestedTitle).trim() || null,
        category: watchCategory,
        groupId: activeTargetGroupId,
        refreshIntervalMinutes: watchInterval,
        readerPolicy: canAutoRead(watchPreview.adapter, watchCategory) ? watchPolicy : "manual",
      }));
      if (seq !== requestSeq.current) return;
      onSubscribed(sub);
      onNotify("Watch added.");
      setWatchPreview(null);
      setWatchTitle(null);
    } catch (reason) {
      if (seq !== requestSeq.current) return;
      if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
      setAddError({ message: reason instanceof Error ? reason.message : "Could not add this watch." });
    } finally {
      if (seq === requestSeq.current) setAddBusy(null);
    }
  }

  async function previewWebsite(choice?: FeedDiscoveredLinkOut) {
    const raw = (choice?.url ?? urlInput).trim();
    if (addBusy || !raw) return;
    const seq = ++requestSeq.current;
    let query = raw;
    const adapter: FeedAdapterKind | "auto" = choice?.adapter ?? "auto";
    if (adapter === "auto" && !/^[a-z][a-z0-9+.-]*:/i.test(query)) query = `https://${query}`;
    const config: Record<string, unknown> = adapter === "rsshub"
      ? { route: query.replace(/^rsshub:\/\//i, ""), ...(choice?.bridgeOrigin ? { bridgeOrigin: choice.bridgeOrigin } : {}) }
      : adapter === "sitemap" && websiteDiscoveryConfig && websiteDiscoveryConfig.url === query
        ? websiteDiscoveryConfig
        : { url: query };

    setAddBusy("preview");
    setAddError(null);
    setWebsitePreview(null);
    if (!choice) setWebsiteChoices([]);
    setWebsiteCandidate(choice ?? null);
    if (websiteCandidate !== (choice ?? null)) setWebsiteTitle(null);

    const bridge = adapter === "auto" ? await bridgeRef.current : null;
    try {
      if (seq !== requestSeq.current) return;
      const result = await feedsApi.preview(workspaceId, {
        adapter: adapter as FeedPreviewAdapterKind,
        config,
        ...(bridge?.url && bridge.radarEnabled ? { allowBridgeRadar: true } : {}),
      });
      if (seq !== requestSeq.current) return;
      if (result.discoveredFeeds.length) {
        setWebsiteChoices(result.discoveredFeeds);
        setWebsiteDiscoveryConfig(result.resolvedConfig ?? null);
        setWebsiteCandidate(null);
      } else {
        setWebsitePreview(result);
        setWebsiteCategory(result.suggestedCategory ?? "articles");
      }
    } catch (reason) {
      if (seq !== requestSeq.current) return;
      setWebsiteCandidate(null);
      if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
      setAddError({
        message: reason instanceof Error ? reason.message : "Could not find a feed at that address.",
        setupBridge: adapter === "auto" && !bridge?.url && /^rsshub:\/\//i.test(query),
      });
    } finally {
      if (seq === requestSeq.current) setAddBusy(null);
    }
  }

  async function subscribeWebsite() {
    if (!websitePreview || addBusy) return;
    const seq = ++requestSeq.current;
    setAddBusy("subscribe");
    setAddError(null);
    try {
      const sub = await feedsApi.subscribe(workspaceId, buildSubscribePayload({
        adapter: websitePreview.adapter,
        config: websitePreview.resolvedConfig,
        title: (websiteTitle ?? websitePreview.suggestedTitle).trim() || null,
        category: websiteCategory,
        groupId: activeTargetGroupId,
        refreshIntervalMinutes: websiteInterval,
        readerPolicy: canAutoRead(websitePreview.adapter, websiteCategory) ? websitePolicy : "manual",
      }));
      if (seq !== requestSeq.current) return;
      onSubscribed(sub);
      onNotify("Subscribed to the source.");
      setUrlInput("");
      setWebsiteChoices([]);
      setWebsiteCandidate(null);
      setWebsitePreview(null);
      setWebsiteTitle(null);
    } catch (reason) {
      if (seq !== requestSeq.current) return;
      if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
      setAddError({ message: reason instanceof Error ? reason.message : "Could not subscribe to this source." });
    } finally {
      if (seq === requestSeq.current) setAddBusy(null);
    }
  }

  function renderStreamItem(stream: FeedSubscriptionOut) {
    const desc = describeSubscription(stream);
    const isEditing = editingStreamId === stream.id;
    const isConfirmingRemove = confirmRemoveId === stream.id;
    const retryMs = stream.retryAfter ? Date.parse(stream.retryAfter) : NaN;
    const hasFutureRetry = Number.isFinite(retryMs) && retryMs > Date.now();
    const statusParts = [cadenceShort(stream.refreshIntervalMinutes)];
    if (stream.skippedEntriesCount > 0) statusParts.push(`${stream.skippedEntriesCount} skipped`);

    return <li
      key={stream.id}
      className={`cs-stream-item${isEditing ? " is-open" : ""}${!stream.enabled ? " is-paused" : ""}`}
    >
      <div className="cs-stream-row">
        <div className="cs-stream-main">
          <div className="cs-stream-topline">
            <button
              type="button"
              className="cs-stream-title-btn"
              onClick={() => onChooseStream(stream.id)}
              title={`Open ${stream.title} on desk`}
            >
              {stream.title}
            </button>
            <span className="cs-kind-badge" data-tone={desc.tone}>{desc.kindLabel}</span>
            {stream.unreadCount > 0 && <span className="cs-unread-pill">{stream.unreadCount}</span>}
            {!stream.enabled && <span className="cs-paused-pill">Paused</span>}
          </div>
          <span className="cs-stream-recipe" title={desc.recipe}>{desc.recipe}</span>
          <div className="cs-stream-meta">
            <span>{statusParts.join(" · ")}</span>
          </div>
        </div>
        <div className="cs-stream-controls">
          <select
            className="cs-stream-group-select"
            aria-label={`Group for ${stream.title}`}
            value={stream.groupId ?? ""}
            disabled={allBusy}
            onChange={(event) => {
              const nextGroupId = event.target.value;
              void onEditStream(stream, nextGroupId ? { groupId: nextGroupId } : { clearGroup: true });
            }}
          >
            <option value="">Ungrouped</option>
            {sortedGroups.map((group) => <option key={group.id} value={group.id}>{group.name}</option>)}
          </select>
          <button
            type="button"
            className="gx-icon-button"
            aria-label={`Refresh ${stream.title}`}
            title="Refresh"
            disabled={allBusy || !stream.enabled}
            onClick={() => onRefreshStream(stream.id)}
          >
            <RefreshCw size={14} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="gx-icon-button"
            aria-label={`${stream.enabled ? "Pause" : "Resume"} ${stream.title}`}
            title={stream.enabled ? "Pause" : "Resume"}
            disabled={allBusy}
            onClick={() => void onEditStream(stream, { enabled: !stream.enabled })}
          >
            {stream.enabled ? <Pause size={14} aria-hidden="true" /> : <Play size={14} aria-hidden="true" />}
          </button>
          <button
            type="button"
            className="gx-icon-button"
            aria-label={`Edit ${stream.title}`}
            aria-expanded={isEditing}
            title="Edit"
            disabled={allBusy}
            onClick={() => {
              setConfirmRemoveId(null);
              setEditingStreamId(isEditing ? null : stream.id);
            }}
          >
            <Pencil size={14} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="gx-icon-button"
            aria-label={`Unsubscribe from ${stream.title}`}
            title="Unsubscribe"
            disabled={allBusy}
            onClick={() => {
              setEditingStreamId(null);
              setConfirmRemoveId(isConfirmingRemove ? null : stream.id);
            }}
          >
            <Trash2 size={14} aria-hidden="true" />
          </button>
        </div>
      </div>

      {(stream.lastStatus === "error" || hasFutureRetry) && (
        <div className="cs-stream-notices">
          {stream.lastStatus === "error" && (
            <div className="cs-stream-error" role="alert">
              <span>{stream.lastError || "Refresh failed. Try refreshing again."}</span>
              {onOpenFeedsSettings && (
                <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={onOpenFeedsSettings}>
                  Settings → Feeds
                </button>
              )}
            </div>
          )}
          {hasFutureRetry && stream.retryKind === "publisher" && (
            <span className="cs-stream-retry is-publisher">
              Publisher retry window until {clock.format(retryMs)}.
            </span>
          )}
          {hasFutureRetry && stream.retryKind === "automatic" && (
            <span className="cs-stream-retry">
              Automatic retry at {clock.format(retryMs)} — click Refresh to retry now.
            </span>
          )}
        </div>
      )}

      {isConfirmingRemove && (
        <div className="cs-confirm-bar" role="alertdialog" aria-label={`Unsubscribe from ${stream.title}`}>
          <div>
            <strong>Unsubscribe from {stream.title}?</strong>
            <p>Unstarred entries from this stream will be removed from Feeds. Starred items and permanent copies in Inbox or libraries will stay.</p>
          </div>
          <div className="cs-catalog-actions">
            <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={() => setConfirmRemoveId(null)}>Cancel</button>
            <button
              type="button"
              className="gx-btn gx-btn-quiet gx-btn-sm"
              disabled={allBusy}
              onClick={() => void onRemoveStream(stream).then((ok) => { if (ok) setConfirmRemoveId(null); })}
            >
              Unsubscribe
            </button>
          </div>
        </div>
      )}

      {isEditing && (
        <InlineStreamEditor
          key={`${stream.id}:${stream.editVersion ?? 0}`}
          stream={stream}
          bases={bases}
          groups={sortedGroups}
          busy={allBusy}
          activeBridgeUrl={activeBridgeUrl}
          onSave={(changes) => onEditStream(stream, changes)}
          onCancel={() => setEditingStreamId(null)}
          onOpenSearchSettings={onOpenSearchSettings}
        />
      )}
    </li>;
  }

  return <section className="cs-view" aria-label="Configure Sources" data-has-open-state={hasOpenSubState}>
    <header className="cs-header">
      <div className="cs-header-left">
        <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={onBack}>
          <ArrowLeft size={14} aria-hidden="true" />Back to reading
        </button>
        <h1>Configure Sources</h1>
      </div>

      <div className="gx-tabs cs-header-tabs" role="tablist" aria-label="Configure Sources tabs">
        <button
          type="button"
          role="tab"
          aria-selected={tab === "manage"}
          className={tab === "manage" ? "is-active" : ""}
          onClick={() => setTab("manage")}
        >
          Your Sources ({streams.length})
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === "add"}
          className={tab === "add" ? "is-active" : ""}
          onClick={() => { setTab("add"); setAddError(null); }}
        >
          + Add Sources
        </button>
      </div>

      <div className="cs-header-right">
        <input
          ref={fileInputRef}
          type="file"
          accept=".json,.opml,.xml,application/json,text/xml,application/xml"
          hidden
          aria-label="Feeds pack or OPML file"
          onChange={(event) => {
            const file = event.target.files?.[0];
            event.target.value = "";
            if (file) void handlePackFile(file);
          }}
        />
        <button
          ref={importButtonRef}
          type="button"
          className="gx-btn gx-btn-quiet gx-btn-sm"
          title="Import a Gunther Feeds Pack (.json) or OPML (.opml, .xml)"
          disabled={allBusy}
          onClick={() => fileInputRef.current?.click()}
        >
          {previewingPack ? <LoaderCircle size={13} className="spin" aria-hidden="true" /> : <FileUp size={13} aria-hidden="true" />}
          <span>{previewingPack ? "Reading…" : "Import"}</span>
        </button>
        <PopMenu
          label="Export feeds"
          triggerLabel="Export feeds"
          triggerClass="gx-btn gx-btn-ghost gx-btn-sm"
          trigger={
            <>
              <Download size={13} aria-hidden="true" />
              <span>Export</span>
              <ChevronDown size={12} aria-hidden="true" />
            </>
          }
          items={[
            {
              label: "Export Gunther Pack (.json)",
              icon: Download,
              disabled: streams.length === 0 || allBusy,
              onSelect: () => void handleExport({ format: "pack" }),
            },
            {
              label: "Export OPML (.opml)",
              icon: Download,
              disabled: !streams.some((stream) => stream.adapter === "rss_atom") || allBusy,
              onSelect: () => void handleExport({ format: "opml" }),
            },
          ]}
        />
        {onOpenFeedsSettings && (
          <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={onOpenFeedsSettings}>
            <Settings2 size={13} aria-hidden="true" />RSSHub settings
          </button>
        )}
      </div>
    </header>

    <div className="cs-scroll">
      <div className="cs-container">
        {packError && !packModal && (
          <div ref={packErrorBannerRef} className="cs-error-banner" role="alert">
            <AlertTriangle size={14} aria-hidden="true" />
            <span>{packError}</span>
            <button
              type="button"
              className="gx-icon-button"
              aria-label="Dismiss import error"
              onClick={() => setPackError(null)}
            >
              <X size={13} aria-hidden="true" />
            </button>
          </div>
        )}
        {tab === "manage" ? (
          <>
            <div className="cs-toolbar">
              <label className="gx-filter cs-search">
                <Search size={13} aria-hidden="true" />
                <input
                  type="search"
                  value={search}
                  aria-label="Filter sources"
                  placeholder="Filter by name, keyword, or URL…"
                  onChange={(event) => setSearch(event.target.value)}
                />
              </label>
              <div className="cs-chip-row" role="group" aria-label="Source filter">
                {([
                  ["all", "All"],
                  ["watches", "Watches"],
                  ["feeds", "Feeds"],
                  ["radars", "Radars & Filings"],
                ] as const).map(([id, label]) => (
                  <button
                    key={id}
                    type="button"
                    className="gx-chip"
                    aria-pressed={sourceFilter === id}
                    onClick={() => setSourceFilter(id)}
                  >
                    {label}
                  </button>
                ))}
                <button
                  type="button"
                  className="gx-chip is-attention"
                  aria-pressed={sourceFilter === "errors"}
                  onClick={() => setSourceFilter("errors")}
                >
                  Needs attention ({errorCount})
                </button>
              </div>
              <div className="cs-toolbar-end">
                <button
                  type="button"
                  className="gx-btn gx-btn-quiet gx-btn-sm"
                  disabled={allBusy}
                  onClick={() => setCreatingGroup((open) => !open)}
                >
                  <Plus size={13} aria-hidden="true" />New group
                </button>
              </div>
            </div>

            {creatingGroup && (
              <InlineNewGroupForm
                bases={bases}
                busy={allBusy}
                onCreate={(input) => handleCreateGroup(input)}
                onCancel={() => setCreatingGroup(false)}
              />
            )}

            {sortedGroups.map((group, index) => {
              const members = streamsByGroup.map.get(group.id) ?? [];
              const totalGroupCount = totalCountByGroupId.get(group.id) ?? 0;
              if (filtersActive && members.length === 0) return null;
              const isRenaming = renamingGroupId === group.id;
              const isConfirmingDelete = confirmDeleteGroupId === group.id;
              return <section
                key={group.id}
                ref={(node) => {
                  if (node) groupRefs.current.set(group.id, node);
                  else groupRefs.current.delete(group.id);
                }}
                className={`service-settings cs-group-card${initialGroupId === group.id ? " is-highlighted" : ""}`}
                aria-label={`Group ${group.name}`}
              >
                <header className="cs-group-header">
                  <div className="cs-group-title">
                    {isRenaming ? (
                      <form
                        className="cs-group-edit-form"
                        onSubmit={(event) => {
                          event.preventDefault();
                          const nextName = renameDraft.trim();
                          const nextFocus = focusDraft.trim();
                          if (!nextName) return;
                          const patch: FeedGroupUpdateInput = {};
                          if (nextName !== group.name) patch.name = nextName;
                          if (nextFocus !== (group.focus ?? "")) {
                            if (nextFocus) patch.focus = nextFocus;
                            else patch.clearFocus = true;
                          }
                          if (!Object.keys(patch).length) {
                            setRenamingGroupId(null);
                            return;
                          }
                          setGroupBusy(true);
                          void onUpdateGroup(group.id, patch)
                            .then((updated) => { if (updated) setRenamingGroupId(null); })
                            .finally(() => setGroupBusy(false));
                        }}
                      >
                        <input
                          className="cs-input"
                          autoFocus
                          maxLength={80}
                          aria-label="Group name"
                          value={renameDraft}
                          disabled={allBusy}
                          onChange={(event) => setRenameDraft(event.target.value)}
                        />
                        <input
                          className="cs-input cs-group-focus-input"
                          maxLength={500}
                          aria-label={`Focus note for ${group.name}`}
                          placeholder={FOCUS_PLACEHOLDER}
                          value={focusDraft}
                          disabled={allBusy}
                          onChange={(event) => setFocusDraft(event.target.value)}
                        />
                        <div className="cs-inline-form-actions">
                          <button type="submit" className="gx-btn gx-btn-primary gx-btn-sm" disabled={allBusy || !renameDraft.trim()}>Save</button>
                          <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={() => setRenamingGroupId(null)}>Cancel</button>
                        </div>
                      </form>
                    ) : (
                      <>
                        <button
                          type="button"
                          className="cs-group-name-btn"
                          title="Click to edit group name and focus note"
                          onClick={() => {
                            setRenamingGroupId(group.id);
                            setRenameDraft(group.name);
                            setFocusDraft(group.focus ?? "");
                          }}
                        >
                          <span>{group.name}</span>
                          <Pencil size={12} aria-hidden="true" />
                        </button>
                        <span className="cs-group-count">
                          {members.length} {members.length === 1 ? "source" : "sources"}
                        </span>
                        <button
                          type="button"
                          className="gx-btn gx-btn-ghost gx-btn-sm"
                          onClick={() => onChooseGroup(group.id)}
                        >
                          Open
                        </button>
                      </>
                    )}
                  </div>
                  <div className="cs-group-actions">
                    <button
                      type="button"
                      className="gx-icon-button"
                      aria-label={`Move ${group.name} up`}
                      title="Move up"
                      disabled={allBusy || index === 0}
                      onClick={() => void handleMoveGroup(index, -1)}
                    >
                      <ArrowUp size={13} aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      className="gx-icon-button"
                      aria-label={`Move ${group.name} down`}
                      title="Move down"
                      disabled={allBusy || index === sortedGroups.length - 1}
                      onClick={() => void handleMoveGroup(index, 1)}
                    >
                      <ArrowDown size={13} aria-hidden="true" />
                    </button>
                    <LibraryPicker
                      label={`Default Keep library for ${group.name}`}
                      bases={bases}
                      value={group.knowledgeBaseId ?? ""}
                      noneLabel="Inbox"
                      disabled={allBusy}
                      onChange={(nextLibraryId) => {
                        setGroupBusy(true);
                        void onUpdateGroup(
                          group.id,
                          nextLibraryId ? { knowledgeBaseId: nextLibraryId } : { clearKnowledgeBase: true },
                        ).finally(() => setGroupBusy(false));
                      }}
                    />
                    <button
                      type="button"
                      className="gx-btn gx-btn-ghost gx-btn-sm"
                      disabled={allBusy || members.length === 0}
                      onClick={() => onRefreshGroup(group.id)}
                    >
                      <RefreshCw size={13} aria-hidden="true" />Refresh group
                    </button>
                    <button
                      type="button"
                      className="gx-btn gx-btn-ghost gx-btn-sm"
                      aria-label={`Export group ${group.name}`}
                      title={totalGroupCount === 0
                        ? "Add a source to export this group"
                        : `Export all ${totalGroupCount} ${totalGroupCount === 1 ? "source" : "sources"} in ${group.name}`}
                      disabled={allBusy || totalGroupCount === 0}
                      onClick={() => void handleExport({ format: "pack", groupId: group.id, groupName: group.name })}
                    >
                      <Download size={13} aria-hidden="true" />Export
                    </button>
                    <button
                      type="button"
                      className="gx-icon-button"
                      aria-label={`Delete group ${group.name}`}
                      title="Delete group"
                      disabled={allBusy}
                      onClick={() => setConfirmDeleteGroupId(isConfirmingDelete ? null : group.id)}
                    >
                      <Trash2 size={14} aria-hidden="true" />
                    </button>
                  </div>
                </header>

                {!isRenaming && group.focus && (
                  <p className="cs-group-focus" title={group.focus}>
                    <span>Focus:</span> {group.focus}
                  </p>
                )}

                {isConfirmingDelete && (
                  <div className="cs-confirm-bar" role="alertdialog" aria-label={`Delete group ${group.name}`}>
                    <div>
                      <strong>Delete {group.name}?</strong>
                      <p>Streams stay on your desk as Ungrouped.</p>
                    </div>
                    <div className="cs-catalog-actions">
                      <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={() => setConfirmDeleteGroupId(null)}>Cancel</button>
                      <button
                        type="button"
                        className="gx-btn gx-btn-quiet gx-btn-sm"
                        disabled={allBusy}
                        onClick={() => {
                          setGroupBusy(true);
                          void onDeleteGroup(group.id)
                            .then((ok) => {
                              if (ok) {
                                setConfirmDeleteGroupId(null);
                                setTargetGroupId((current) => current === group.id ? "" : current);
                              }
                            })
                            .finally(() => setGroupBusy(false));
                        }}
                      >
                        Delete group
                      </button>
                    </div>
                  </div>
                )}

                {members.length > 0 ? (
                  <ul className="cs-stream-list">
                    {members.map(renderStreamItem)}
                  </ul>
                ) : (
                  <p className="cs-group-empty">No streams in this group yet. Add one from + Add Sources or move an existing stream here.</p>
                )}
              </section>;
            })}

            {streamsByGroup.ungrouped.length > 0 && (
              <section className="service-settings cs-group-card" aria-label="Ungrouped">
                <header className="cs-group-header">
                  <div className="cs-group-title">
                    <strong>Ungrouped</strong>
                    <span className="cs-group-count">
                      {streamsByGroup.ungrouped.length} {streamsByGroup.ungrouped.length === 1 ? "source" : "sources"}
                    </span>
                  </div>
                </header>
                <ul className="cs-stream-list">
                  {streamsByGroup.ungrouped.map(renderStreamItem)}
                </ul>
              </section>
            )}

            {filteredStreams.length === 0 && (sortedGroups.length === 0 || filtersActive) && (
              <div className="cs-empty">
                <p>{streams.length === 0 ? "No sources configured yet." : "No sources match this filter."}</p>
                {streams.length === 0 ? (
                  <button type="button" className="gx-btn gx-btn-primary gx-btn-sm" onClick={() => setTab("add")}>
                    <Plus size={14} aria-hidden="true" />Add Sources
                  </button>
                ) : (
                  <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={() => { setSearch(""); setSourceFilter("all"); }}>
                    Clear filters
                  </button>
                )}
              </div>
            )}
          </>
        ) : (
          <>
            <div className="cs-dest-bar">
              <label className="cs-dest-picker">Add to group:
                <select
                  value={activeTargetGroupId}
                  disabled={allBusy}
                  onChange={(event) => {
                    if (event.target.value === "__new__") {
                      setCreatingGroup(true);
                      return;
                    }
                    setTargetGroupId(event.target.value);
                  }}
                >
                  <option value="">Ungrouped</option>
                  {sortedGroups.map((group) => <option key={group.id} value={group.id}>{group.name}</option>)}
                  <option value="__new__">+ New group…</option>
                </select>
              </label>
              <small className="cs-hint">New items stay in Feeds temporarily until you choose Keep.</small>
            </div>

            {creatingGroup && (
              <InlineNewGroupForm
                bases={bases}
                busy={allBusy}
                onCreate={(input) => handleCreateGroup(input, true)}
                onCancel={() => setCreatingGroup(false)}
              />
            )}

            <section className="cs-assistant" aria-label="AI source setup assistant">
              <form
                className="cs-assistant-form"
                onSubmit={(event) => {
                  event.preventDefault();
                  void handleDraftSetupPlan();
                }}
              >
                <label className="cs-field cs-assistant-field">
                  <span className="cs-assistant-label">
                    <Sparkles size={13} aria-hidden="true" />
                    Describe what you want to follow
                  </span>
                  <input
                    className="cs-input"
                    maxLength={1000}
                    disabled={setupDrafting || setupApplying}
                    value={setupGoal}
                    placeholder="e.g. Track single-cell immunology papers, NVIDIA & AI chip shocks, and China macro…"
                    onChange={(event) => setSetupGoal(event.target.value)}
                  />
                </label>
                <select
                  className="cs-stream-group-select"
                  aria-label="Plan language"
                  disabled={setupDrafting || setupApplying}
                  value={setupLang}
                  onChange={(event) => setSetupLang(event.target.value as FeedTargetLanguage)}
                >
                  <option value="en">EN</option>
                  <option value="zh">中文</option>
                </select>
                <button
                  type="submit"
                  className="gx-btn gx-btn-quiet gx-btn-sm"
                  disabled={!setupGoal.trim() || setupDrafting || setupApplying}
                >
                  <Sparkles size={13} aria-hidden="true" />
                  {setupDrafting ? "Drafting…" : "Draft plan"}
                </button>
              </form>

              {setupNeedsModel && (
                <div className="cs-assistant-notice" role="status">
                  <span>Set up an Analysis model in Settings → Models to draft source plans automatically.</span>
                  <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => openSettings("models")}>
                    Settings → Models
                  </button>
                </div>
              )}

              {setupError && <div className="cs-error-banner" role="alert">{setupError}</div>}

              {setupPlan && (() => {
                const checkedCount = setupPlan.items.filter((item, idx) => !item.alreadyFollowed && planChecked.has(idx)).length;
                const applyLabel = planExistingGroupId
                  ? `Follow ${checkedCount} ${checkedCount === 1 ? "source" : "sources"}`
                  : `Create group & follow ${checkedCount} ${checkedCount === 1 ? "source" : "sources"}`;
                return <div className="cs-plan-card" role="region" aria-label="Proposed setup plan">
                  <div className="cs-plan-head">
                    <strong>Proposed setup plan</strong>
                    <span className="cs-plan-model">{setupPlan.model}</span>
                  </div>
                  <div className="cs-plan-group-grid">
                    <label className="cs-field gx-select-label">Destination
                      <select
                        value={planExistingGroupId}
                        disabled={setupApplying}
                        onChange={(event) => setPlanExistingGroupId(event.target.value)}
                      >
                        <option value="">Create new group</option>
                        {sortedGroups.map((group) => <option key={group.id} value={group.id}>Add to {group.name}</option>)}
                      </select>
                    </label>
                    {!planExistingGroupId && (
                      <>
                        <label className="cs-field">Group name
                          <input
                            className="cs-input"
                            maxLength={80}
                            disabled={setupApplying}
                            value={planGroupName}
                            onChange={(event) => setPlanGroupName(event.target.value)}
                          />
                        </label>
                        <label className="cs-field cs-field-wide">Focus note
                          <input
                            className="cs-input"
                            maxLength={500}
                            disabled={setupApplying}
                            value={planGroupFocus}
                            placeholder={FOCUS_PLACEHOLDER}
                            onChange={(event) => setPlanGroupFocus(event.target.value)}
                          />
                        </label>
                      </>
                    )}
                  </div>

                  <ul className="cs-plan-list">
                    {setupPlan.items.map((item, idx) => {
                      const desc = describeAdapterConfig(item.adapter, item.config);
                      const checked = !item.alreadyFollowed && planChecked.has(idx);
                      return <li key={`${item.adapter}:${item.catalogId ?? item.title}:${idx}`} className="cs-plan-item">
                        <input
                          type="checkbox"
                          aria-label={`Include ${item.title}`}
                          checked={checked}
                          disabled={item.alreadyFollowed || setupApplying}
                          onChange={(event) => {
                            setPlanChecked((prev) => {
                              const next = new Set(prev);
                              if (event.target.checked) next.add(idx);
                              else next.delete(idx);
                              return next;
                            });
                          }}
                        />
                        <div className="cs-plan-item-body">
                          <div className="cs-stream-topline">
                            <strong>{item.title}</strong>
                            <span className="cs-kind-badge" data-tone={desc.tone}>{desc.kindLabel}</span>
                            {item.alreadyFollowed && <span className="cs-paused-pill">Following ✓</span>}
                          </div>
                          <span className="cs-stream-recipe" title={desc.recipe}>{desc.recipe}</span>
                          {item.adapter === "rsshub" && typeof item.config.bridgeOrigin === "string" && item.config.bridgeOrigin && (
                            <small className="cs-hint">Bridge: <code>{item.config.bridgeOrigin}</code></small>
                          )}
                          {item.reason && <p>{item.reason}</p>}
                        </div>
                      </li>;
                    })}
                  </ul>

                  <div className="cs-editor-footer">
                    <button
                      type="button"
                      className="gx-btn gx-btn-ghost gx-btn-sm"
                      disabled={setupApplying}
                      onClick={() => { setSetupPlan(null); setSetupError(null); }}
                    >
                      Dismiss
                    </button>
                    <button
                      type="button"
                      className="gx-btn gx-btn-primary gx-btn-sm"
                      disabled={checkedCount === 0 || setupApplying || (!planExistingGroupId && !planGroupName.trim())}
                      onClick={() => void handleApplySetupPlan()}
                    >
                      {setupApplying ? "Applying…" : applyLabel}
                    </button>
                  </div>
                </div>;
              })()}
            </section>

            <div className="cs-intent-tabs" role="group" aria-label="Add source method">
              <button
                type="button"
                className="cs-intent-tab"
                aria-pressed={addIntent === "directory"}
                onClick={() => { setAddIntent("directory"); setAddError(null); }}
              >
                <strong><Sparkles size={14} aria-hidden="true" />Curated Directory</strong>
                <small>Follow vetted publications, news desks, and live heatboards in one click.</small>
              </button>
              <button
                type="button"
                className="cs-intent-tab"
                aria-pressed={addIntent === "watch"}
                onClick={() => { setAddIntent("watch"); setAddError(null); }}
              >
                <strong><Search size={14} aria-hidden="true" />Watch a Topic or Keyword</strong>
                <small>Track breaking news, SEC 8-K filings, literature, or web searches.</small>
              </button>
              <button
                type="button"
                className="cs-intent-tab"
                aria-pressed={addIntent === "website"}
                onClick={() => { setAddIntent("website"); setAddError(null); }}
              >
                <strong><Globe size={14} aria-hidden="true" />Website, Feed or RSSHub</strong>
                <small>Paste any blog, RSS/Atom URL, or self-hosted rsshub:// route.</small>
              </button>
            </div>

            {addError && (
              <div className="cs-error-banner" role="alert">
                <span>{addError.message}</span>
                {addError.setupBridge && onOpenFeedsSettings && (
                  <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={onOpenFeedsSettings}>
                    Set up RSSHub bridge in Settings → Feeds
                  </button>
                )}
              </div>
            )}

            {addIntent === "directory" && (
              <div className="cs-panel">
                {catalog ? (
                  <>
                    <div className="cs-catalog-filters">
                      <label className="gx-filter cs-search" style={{ maxWidth: "100%" }}>
                        <Search size={13} aria-hidden="true" />
                        <input
                          type="search"
                          aria-label="Search curated directory"
                          placeholder="Search publications, topics, or publishers…"
                          value={catalogSearch}
                          onChange={(event) => setCatalogSearch(event.target.value)}
                        />
                      </label>
                      <div className="cs-catalog-bar">
                        <div className="cs-chip-row" role="group" aria-label="Catalog domain">
                          <button type="button" className="gx-chip" aria-pressed={!catalogDomain} onClick={() => setCatalogDomain("")}>All</button>
                          {Object.entries(FEED_DOMAINS).map(([id, label]) => (
                            <button
                              key={id}
                              type="button"
                              className="gx-chip"
                              aria-pressed={catalogDomain === id}
                              onClick={() => setCatalogDomain(id as FeedDomain)}
                            >
                              {label}
                            </button>
                          ))}
                        </div>
                        <div className="gx-tabs" role="group" aria-label="Catalog language">
                          {(["", "zh", "en"] as const).map((code) => (
                            <button
                              key={code}
                              type="button"
                              aria-pressed={catalogLang === code}
                              className={catalogLang === code ? "is-active" : ""}
                              onClick={() => setCatalogLang(code)}
                            >
                              {code === "zh" ? "中文" : code === "en" ? "EN" : "All"}
                            </button>
                          ))}
                        </div>
                      </div>
                    </div>

                    {catalogPreview && (
                      <PreviewCard
                        preview={catalogPreview.preview}
                        busy={Boolean(addBusy || followingCatalogId)}
                        onClear={() => setCatalogPreview(null)}
                        onFollow={followedIds.has(catalogPreview.entry.id)
                          ? undefined
                          : () => void followCatalogEntry(catalogPreview.entry)}
                        followLabel={`+ Follow ${catalogPreview.entry.title}`}
                      />
                    )}

                    <div className="cs-catalog-list">
                      {filteredCatalog.map((entry) => {
                        const zh = catalogLang === "zh" || (!catalogLang && entry.language === "zh");
                        const titles = zh ? [entry.titleZh, entry.title] : [entry.title, entry.titleZh];
                        const desc = describeAdapterConfig(entry.adapter, entry.config);
                        const isFollowed = followedIds.has(entry.id);
                        const isFollowing = followingCatalogId === entry.id;
                        const bridgeBlocked = entry.requiresBridge && !catalog.bridgeConfigured;
                        return <article key={entry.id} className="cs-catalog-row">
                          <div className="cs-catalog-row-body">
                            <h3 dir="auto">{[...new Set(titles.filter(Boolean))].join(" · ")}</h3>
                            <div className="cs-catalog-meta">
                              <bdi>{entry.publisher}</bdi>
                              <span className="cs-kind-badge" data-tone={desc.tone}>{desc.kindLabel}</span>
                              <span>{entry.language === "zh" ? "中文" : entry.language.toUpperCase()}</span>
                              <span>{FEED_DEPTH[entry.expectedDepth]}</span>
                              {entry.requiresBridge && (
                                <span className="cs-bridge-note">
                                  Needs RSSHub
                                  {bridgeBlocked && onOpenFeedsSettings && (
                                    <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={onOpenFeedsSettings}>
                                      Configure
                                    </button>
                                  )}
                                </span>
                              )}
                            </div>
                            <p dir="auto">{zh ? entry.descriptionZh || entry.description : entry.description || entry.descriptionZh}</p>
                          </div>
                          <div className="cs-catalog-actions">
                            <button
                              type="button"
                              className="gx-btn gx-btn-ghost gx-btn-sm"
                              disabled={Boolean(addBusy || followingCatalogId || bridgeBlocked)}
                              onClick={() => void previewCatalogEntry(entry)}
                            >
                              Preview
                            </button>
                            <button
                              type="button"
                              className={isFollowed ? "gx-btn gx-btn-ghost gx-btn-sm" : "gx-btn gx-btn-quiet gx-btn-sm"}
                              disabled={isFollowed || isFollowing || bridgeBlocked}
                              onClick={() => void followCatalogEntry(entry)}
                            >
                              {isFollowed ? <><Check size={13} aria-hidden="true" />Following ✓</> : isFollowing ? "Following…" : "+ Follow"}
                            </button>
                          </div>
                        </article>;
                      })}
                      {!filteredCatalog.length && (
                        <p className="cs-group-empty">No curated sources match these filters.</p>
                      )}
                    </div>
                  </>
                ) : catalogError ? (
                  <div className="cs-empty">
                    <p>Couldn’t load the curated directory.</p>
                    <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => setCatalogError(false)}>Retry</button>
                  </div>
                ) : (
                  <p className="cs-group-empty" role="status">Loading curated directory…</p>
                )}
              </div>
            )}

            {addIntent === "watch" && (
              <form
                className="cs-panel"
                onSubmit={(event) => {
                  event.preventDefault();
                  void previewWatch();
                }}
              >
                <div className="cs-scope-grid" role="group" aria-label="Watch scope">
                  {WATCH_SCOPES.map((scope) => (
                    <button
                      key={scope.id}
                      type="button"
                      className="cs-scope-card"
                      aria-pressed={scopeId === scope.id}
                      onClick={() => selectWatchScope(scope)}
                    >
                      <strong>{scope.title}</strong>
                      <small>{scope.description}</small>
                    </button>
                  ))}
                </div>

                {scopeId === "biomed" && (
                  <div className="gx-tabs" role="group" aria-label="Biomedical database">
                    {([["pubmed", "PubMed"], ["europe_pmc", "Europe PMC"]] as const).map(([id, label]) => (
                      <button
                        key={id}
                        type="button"
                        aria-pressed={watchAdapter === id}
                        className={watchAdapter === id ? "is-active" : ""}
                        onClick={() => {
                          setWatchAdapter(id);
                          setWatchConfig(id === "europe_pmc" ? { query: "", scope: "all", openAccessOnly: false } : { query: "" });
                          setWatchPreview(null);
                          setAddError(null);
                        }}
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                )}

                <StreamConfigFields
                  adapter={watchAdapter}
                  config={watchConfig}
                  onChange={(next) => {
                    setWatchConfig(next);
                    setWatchPreview(null);
                    setAddError(null);
                  }}
                  disabled={addBusy === "subscribe"}
                  primaryInputRef={watchInputRef}
                  onOpenSearchSettings={onOpenSearchSettings}
                  webSearchStatus={watchAdapter === "web_watch" ? webStatus : undefined}
                  onRetryWebSearchCheck={() => setWebStatus("checking")}
                />

                <div className="cs-editor-footer">
                  <button
                    type="submit"
                    className="gx-btn gx-btn-quiet gx-btn-sm"
                    disabled={Boolean(addBusy) || !canPreviewConfig(watchAdapter, watchConfig) || (watchAdapter === "web_watch" && webStatus !== "ready")}
                  >
                    {addBusy === "preview" ? "Loading preview…" : "Preview"}
                  </button>
                </div>

                {watchPreview && (
                  <>
                    <PreviewCard preview={watchPreview} busy={Boolean(addBusy)} />
                    <div className="cs-editor-grid">
                      <label className="cs-field">Name
                        <input
                          className="cs-input"
                          value={watchTitle ?? watchPreview.suggestedTitle}
                          disabled={addBusy === "subscribe"}
                          onChange={(event) => setWatchTitle(event.target.value)}
                        />
                      </label>
                      <CategorySelect value={watchCategory} onChange={setWatchCategory} disabled={Boolean(addBusy)} />
                      <RefreshInterval value={watchInterval} onChange={setWatchInterval} disabled={Boolean(addBusy)} />
                    </div>
                    {canAutoRead(watchPreview.adapter, watchCategory) && (
                      <ReaderPolicy value={watchPolicy} onChange={setWatchPolicy} disabled={Boolean(addBusy)} />
                    )}
                    <div className="cs-editor-footer">
                      <button
                        type="button"
                        className="gx-btn gx-btn-primary gx-btn-sm"
                        disabled={Boolean(addBusy)}
                        onClick={() => void subscribeWatch()}
                      >
                        {addBusy === "subscribe" ? "Adding…" : "Add watch"}
                      </button>
                    </div>
                  </>
                )}
              </form>
            )}

            {addIntent === "website" && (
              <form
                className="cs-panel"
                onSubmit={(event) => {
                  event.preventDefault();
                  void previewWebsite();
                }}
              >
                <div className="cs-url-line">
                  <label className="cs-field">Website, blog, RSS/Atom feed, or rsshub:// route
                    <input
                      ref={urlInputRef}
                      className="cs-input is-mono"
                      inputMode="url"
                      autoComplete="off"
                      autoCapitalize="none"
                      spellCheck={false}
                      disabled={addBusy === "subscribe"}
                      value={urlInput}
                      placeholder="https://example.com or rsshub://cls/telegraph"
                      onChange={(event) => {
                        requestSeq.current++;
                        setUrlInput(event.target.value);
                        setWebsiteChoices([]);
                        setWebsiteCandidate(null);
                        setWebsitePreview(null);
                        setWebsiteTitle(null);
                        setAddError(null);
                        setAddBusy(null);
                      }}
                    />
                  </label>
                  <button type="submit" className="gx-btn gx-btn-quiet" disabled={Boolean(addBusy) || !urlInput.trim()}>
                    {addBusy === "preview" ? "Finding…" : "Find feed"}
                  </button>
                </div>

                {websiteChoices.length > 0 && (
                  <div className="cs-choices" role="group" aria-label="Discovered feeds">
                    <small className="cs-hint">Choose a feed to preview:</small>
                    {websiteChoices.map((feed) => {
                      const desc = describeAdapterConfig(feed.adapter, { url: feed.url });
                      return <button
                        key={`${feed.adapter}:${feed.url}`}
                        type="button"
                        disabled={Boolean(addBusy)}
                        aria-pressed={feed === websiteCandidate}
                        onClick={() => void previewWebsite(feed)}
                      >
                        <span>
                          <strong dir="auto">{feed.title || feed.mediaType}</strong>
                          <small dir="ltr">{feed.url}</small>
                          {feed.note && <small dir="auto">{feed.note}</small>}
                        </span>
                        <span className="cs-kind-badge" data-tone={desc.tone}>{desc.kindLabel}</span>
                      </button>;
                    })}
                  </div>
                )}

                {websitePreview && (
                  <>
                    <PreviewCard preview={websitePreview} busy={Boolean(addBusy)} />
                    <div className="cs-editor-grid">
                      <label className="cs-field">Name
                        <input
                          className="cs-input"
                          value={websiteTitle ?? websitePreview.suggestedTitle}
                          disabled={addBusy === "subscribe"}
                          onChange={(event) => setWebsiteTitle(event.target.value)}
                        />
                      </label>
                      <CategorySelect value={websiteCategory} onChange={setWebsiteCategory} disabled={Boolean(addBusy)} />
                      <RefreshInterval value={websiteInterval} onChange={setWebsiteInterval} disabled={Boolean(addBusy)} />
                    </div>
                    {canAutoRead(websitePreview.adapter, websiteCategory) && (
                      <ReaderPolicy value={websitePolicy} onChange={setWebsitePolicy} disabled={Boolean(addBusy)} />
                    )}
                    <div className="cs-editor-footer">
                      <button
                        type="button"
                        className="gx-btn gx-btn-primary gx-btn-sm"
                        disabled={Boolean(addBusy)}
                        onClick={() => void subscribeWebsite()}
                      >
                        {addBusy === "subscribe" ? "Following…" : "Follow"}
                      </button>
                    </div>
                  </>
                )}
              </form>
            )}
          </>
        )}
      </div>
    </div>
    {packModal && (
      <FeedPackImportModal
        filename={packModal.filename}
        preview={packModal.preview}
        sessionKey={packModal.sessionKey}
        importing={importingPack}
        refreshingPreview={previewingPack}
        error={packError}
        onConfirm={(selectedIndices) => void handleConfirmPackImport(selectedIndices)}
        onClose={() => handleClosePackModal()}
        {...(packError || previewingPack ? { onRefreshPreview: () => void handleRefreshPackPreview() } : {})}
        {...(onOpenFeedsSettings
          ? {
              onOpenFeedsSettings: () => {
                handleClosePackModal({ skipFocusRestore: true });
                onOpenFeedsSettings();
              },
            }
          : {})}
      />
    )}
  </section>;
}
