import type { FeedDepth, FeedReaderPolicy } from "@gunther/contracts";
import { useEffect, useState, type RefObject } from "react";
import { GOOGLE_NEWS_EDITIONS, GOOGLE_NEWS_TOPICS, TRENDING_SOURCES } from "./streamDescriptions";

// Frozen Wave 1 literal types matching `.review/TASK-COMMON.md` Section 1.
export type WaveFeedAdapterKind =
  | "rss_atom" | "page_links" | "sitemap" | "rsshub"
  | "arxiv" | "pubmed" | "web_watch" | "europe_pmc"
  | "openalex" | "sec_edgar" | "google_news" | "trending";

export type WaveFeedCategory =
  | "articles" | "news" | "papers" | "trending"
  | "media" | "discussions" | "releases";

export type WaveFeedDomain =
  | "medicine" | "research_ai" | "finance_macro"
  | "chinese_finance_tech" | "trending";

export const FEED_CATEGORIES: Record<WaveFeedCategory, string> = {
  articles: "Articles",
  news: "News",
  papers: "Papers",
  trending: "Trending",
  media: "Media",
  discussions: "Discussions",
  releases: "Releases",
};

export const FEED_DEPTH: Record<FeedDepth, string> = {
  unknown: "Unknown depth",
  link: "Link",
  snippet: "Excerpt",
  summary: "Summary",
  abstract: "Abstract",
  body: "Full text",
  record: "Record",
};

export const FEED_DOMAINS: Record<WaveFeedDomain, string> = {
  medicine: "Medicine & Biology",
  research_ai: "AI & Computing",
  finance_macro: "Finance & Macro",
  chinese_finance_tech: "中文财经与前沿",
  trending: "Breaking & Heatboards",
};

export const ARXIV_CATEGORIES = [
  "cs.AI", "cs.LG", "cs.CL", "cs.CV", "cs.SE", "stat.ML",
  "q-fin", "q-bio", "econ", "physics", "math", "cond-mat",
] as const;

export const SEC_FILING_FORMS = ["8-K", "10-Q", "10-K", "20-F", "6-K"] as const;

// Quick issuer directory shortcuts; any CIK is accepted.
export const SEC_ISSUERS = [
  ["NVIDIA", "0001045810"],
  ["Apple", "0000320193"],
  ["Microsoft", "0000789019"],
] as const;

// Native PubMed filter syntax chips.
export const PUBMED_FILTERS = [
  ["Clinical Trials", "Clinical Trial[pt]"],
  ["Reviews", "Review[pt]"],
  ["Open Access", "free full text[sb]"],
] as const;

export const WEB_WATCH_FOCUSES: Record<string, string> = {
  "All web": "",
  Academic: "arxiv.org, nature.com, pubmed.ncbi.nlm.nih.gov, nber.org",
  Finance: "sec.gov, federalreserve.gov, bis.org, ft.com, wsj.com",
};

const INTERVALS = new Map<number, string>([
  [0, "Manual only"],
  [30, "Every 30 min"],
  [60, "Hourly"],
  [240, "Every 4 hours"],
  [1440, "Daily"],
]);

export function CategorySelect({ value, onChange, disabled }: {
  value: WaveFeedCategory;
  onChange: (category: WaveFeedCategory) => void;
  disabled?: boolean;
}) {
  return <label className="cs-field gx-select-label">Category
    <select value={value} onChange={(event) => onChange(event.target.value as WaveFeedCategory)} disabled={disabled}>
      {Object.entries(FEED_CATEGORIES).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
    </select>
  </label>;
}

export function RefreshInterval({ value, onChange, disabled }: {
  value: number;
  onChange: (minutes: number) => void;
  disabled?: boolean;
}) {
  return <label className="cs-field gx-select-label">Refresh cadence
    <select value={value} onChange={(event) => onChange(Number(event.target.value))} disabled={disabled}>
      {!INTERVALS.has(value) && <option value={value}>Every {value} minutes</option>}
      {[...INTERVALS].map(([minutes, name]) => <option key={minutes} value={minutes}>{name}</option>)}
    </select>
  </label>;
}

export function ReaderPolicy({ value, onChange, disabled }: {
  value: FeedReaderPolicy;
  onChange: (policy: FeedReaderPolicy) => void;
  disabled: boolean;
}) {
  return <label className="cs-policy">
    <input
      type="checkbox"
      checked={value === "on_open"}
      disabled={disabled}
      onChange={(event) => onChange(event.target.checked ? "on_open" : "manual")}
    />
    <span>Auto-load full article on open for short excerpts
      <small>Opening an excerpt contacts the publisher through Gunther. Images still require a click.</small>
    </span>
  </label>;
}

function asString(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function asStringArray(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

function splitTopLevelAnd(query: string): string[] {
  const parts: string[] = [];
  let depth = 0;
  let inQuotes = false;
  let start = 0;
  for (let i = 0; i < query.length; i++) {
    const ch = query[i]!;
    if (ch === '"' && query[i - 1] !== "\\") {
      inQuotes = !inQuotes;
    } else if (!inQuotes) {
      if (ch === "(") depth++;
      else if (ch === ")" && depth > 0) depth--;
      else if (depth === 0 && /^AND\b/i.test(query.slice(i))) {
        const prev = query[i - 1];
        if (prev === undefined || /\s/.test(prev)) {
          parts.push(query.slice(start, i).trim());
          i += 2;
          start = i + 1;
        }
      }
    }
  }
  const tail = query.slice(start).trim();
  if (tail) parts.push(tail);
  return parts.filter(Boolean);
}

function hasTopLevelOr(query: string): boolean {
  let depth = 0;
  let inQuotes = false;
  for (let i = 0; i < query.length; i++) {
    const ch = query[i]!;
    if (ch === '"' && query[i - 1] !== "\\") {
      inQuotes = !inQuotes;
    } else if (!inQuotes) {
      if (ch === "(") depth++;
      else if (ch === ")" && depth > 0) depth--;
      else if (depth === 0 && /^OR\b/i.test(query.slice(i))) {
        const prev = query[i - 1];
        if (prev === undefined || /\s/.test(prev)) return true;
      }
    }
  }
  return false;
}

function unwrapOuterParens(clause: string): string {
  let value = clause.trim();
  while (value.startsWith("(") && value.endsWith(")")) {
    let depth = 0;
    let inQuotes = false;
    let wrapsWhole = true;
    for (let i = 0; i < value.length; i++) {
      const ch = value[i]!;
      if (ch === '"' && value[i - 1] !== "\\") inQuotes = !inQuotes;
      else if (!inQuotes) {
        if (ch === "(") depth++;
        else if (ch === ")") {
          depth--;
          if (depth === 0 && i < value.length - 1) {
            wrapsWhole = false;
            break;
          }
        }
      }
    }
    if (!wrapsWhole || depth !== 0) break;
    value = value.slice(1, -1).trim();
  }
  return value;
}

function isPubmedFilterClause(clause: string, token: string): boolean {
  return unwrapOuterParens(clause).toLocaleLowerCase() === token.toLocaleLowerCase();
}

function togglePubmedFilter(query: string, token: string): string {
  const clauses = splitTopLevelAnd(query);
  if (clauses.some((clause) => isPubmedFilterClause(clause, token))) {
    return clauses.filter((clause) => !isPubmedFilterClause(clause, token)).join(" AND ");
  }
  const trimmed = query.trim();
  if (!trimmed) return token;
  const lhs = hasTopLevelOr(trimmed) ? `(${trimmed})` : trimmed;
  return `${lhs} AND ${token}`;
}

function hasPubmedFilter(query: string, token: string): boolean {
  return splitTopLevelAnd(query).some((clause) => isPubmedFilterClause(clause, token));
}

function parseDomains(raw: string): string[] {
  return raw.split(",").map((part) => part.trim()).filter(Boolean);
}

function WebWatchFields({
  config,
  onChange,
  disabled,
  primaryInputRef,
  onOpenSearchSettings,
  webSearchStatus,
  onRetryWebSearchCheck,
}: Omit<StreamConfigFieldsProps, "adapter">) {
  const patch = (changes: Record<string, unknown>) => onChange({ ...config, ...changes });
  const topic = config.topic === "news" ? "news" : "general";
  const domains = asStringArray(config.domains);
  const [domainsDraft, setDomainsDraft] = useState(() => domains.join(", "));
  const domainsKey = JSON.stringify(domains);

  useEffect(() => {
    setDomainsDraft((current) =>
      JSON.stringify(parseDomains(current)) === domainsKey ? current : domains.join(", "),
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [domainsKey]);

  const domainsNormalized = domains.join(", ");
  return <div className="cs-config-fields">
    <div className="cs-config-row">
      <div className="gx-tabs" role="group" aria-label="Web search type">
        {(["general", "news"] as const).map((kind) => (
          <button
            key={kind}
            type="button"
            disabled={disabled}
            aria-pressed={topic === kind}
            className={topic === kind ? "is-active" : ""}
            onClick={() => patch({ topic: kind })}
          >
            {kind === "general" ? "General" : "News"}
          </button>
        ))}
      </div>
      <div className="cs-chip-row" role="group" aria-label="Source focus">
        {Object.entries(WEB_WATCH_FOCUSES).map(([label, preset]) => (
          <button
            key={label}
            type="button"
            className="gx-chip"
            disabled={disabled}
            aria-pressed={domainsNormalized === preset}
            onClick={() => {
              setDomainsDraft(preset);
              patch({ domains: parseDomains(preset) });
            }}
          >
            {label}
          </button>
        ))}
      </div>
    </div>
    <label className="cs-field">Source domains (optional)
      <input
        className="cs-input is-mono"
        disabled={disabled}
        value={domainsDraft}
        placeholder="Comma-separated domains, e.g. ft.com, reuters.com"
        onChange={(event) => {
          const next = event.target.value;
          setDomainsDraft(next);
          patch({ domains: parseDomains(next) });
        }}
      />
    </label>
    <label className="cs-field">Topic
      <input
        ref={primaryInputRef}
        className="cs-input"
        disabled={disabled}
        value={asString(config.query)}
        placeholder="What would you like to follow?"
        onChange={(event) => patch({ query: event.target.value })}
      />
      <small className="cs-hint">
        Uses Tavily configured in Settings → Search. For full primary sources, try Curated Directory or Literature Watch.
      </small>
    </label>
    {webSearchStatus === "checking" && <small className="cs-hint" role="status">Checking web search…</small>}
    {webSearchStatus === "offline" && onRetryWebSearchCheck && (
      <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={disabled} onClick={onRetryWebSearchCheck}>
        Couldn’t check web search. Try again
      </button>
    )}
    {webSearchStatus === "unconfigured" && onOpenSearchSettings && (
      <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={disabled} onClick={onOpenSearchSettings}>
        Set up web search in Settings → Search
      </button>
    )}
  </div>;
}

export interface StreamConfigFieldsProps {
  adapter: WaveFeedAdapterKind;
  config: Record<string, unknown>;
  onChange: (next: Record<string, unknown>) => void;
  disabled?: boolean | undefined;
  primaryInputRef?: RefObject<HTMLInputElement | null> | undefined;
  onOpenSearchSettings?: (() => void) | undefined;
  webSearchStatus?: "checking" | "ready" | "unconfigured" | "offline" | undefined;
  onRetryWebSearchCheck?: (() => void) | undefined;
}

/**
 * Shared typed config editor used by both inline stream editing (`Your Sources`)
 * and new watch creation (`+ Add Sources`).
 */
function normalizeSecForm(raw: string): string {
  return raw.trim().replace(/\s+/g, " ").toUpperCase();
}

function SecEdgarFields({
  config,
  onChange,
  disabled,
  primaryInputRef,
}: Omit<StreamConfigFieldsProps, "adapter">) {
  const patch = (changes: Record<string, unknown>) => onChange({ ...config, ...changes });
  const [customForm, setCustomForm] = useState("");
  const seen = new Set<string>();
  const forms: string[] = [];
  for (const raw of asStringArray(config.forms)) {
    const normalized = normalizeSecForm(raw);
    if (normalized && !seen.has(normalized)) {
      seen.add(normalized);
      forms.push(normalized);
    }
  }
  const allForms: string[] = [...SEC_FILING_FORMS];
  for (const form of forms) {
    if (!allForms.includes(form)) allForms.push(form);
  }
  const cik = asString(config.cik);

  const addCustomForm = () => {
    const normalized = normalizeSecForm(customForm);
    if (!normalized) return;
    if (!forms.includes(normalized)) patch({ forms: [...forms, normalized] });
    setCustomForm("");
  };

  return <div className="cs-config-fields">
    <div className="cs-chip-row" role="group" aria-label="Filing forms">
      {allForms.map((form) => {
        const active = forms.includes(form);
        return <button
          key={form}
          type="button"
          className={`gx-chip${form === "8-K" ? " is-highlight" : ""}`}
          disabled={disabled}
          aria-pressed={active}
          onClick={() => patch({ forms: active ? forms.filter((item) => item !== form) : [...forms, form] })}
        >
          {form === "8-K" ? "8-K · Material Events" : form}
        </button>;
      })}
    </div>
    <div className="cs-url-line">
      <label className="cs-field">Add custom filing form
        <input
          className="cs-input is-mono"
          disabled={disabled}
          value={customForm}
          placeholder="e.g. SC 13G, SC 13D/A, S-1"
          onChange={(event) => setCustomForm(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault();
              event.stopPropagation();
              addCustomForm();
            }
          }}
        />
      </label>
      <button
        type="button"
        className="gx-btn gx-btn-quiet gx-btn-sm"
        disabled={disabled || !normalizeSecForm(customForm)}
        onClick={addCustomForm}
      >
        Add form
      </button>
    </div>
    <div className="cs-chip-row" role="group" aria-label="Example issuers">
      {SEC_ISSUERS.map(([issuer, code]) => (
        <button
          key={code}
          type="button"
          className="gx-chip"
          disabled={disabled}
          aria-pressed={cik === code}
          onClick={() => {
            patch({ cik: code });
            primaryInputRef?.current?.focus();
          }}
        >
          {issuer} · {code}
        </button>
      ))}
    </div>
    <label className="cs-field">Issuer CIK
      <input
        ref={primaryInputRef}
        className="cs-input is-mono"
        disabled={disabled}
        value={cik}
        placeholder="1–10 digits, e.g. 0001045810"
        onChange={(event) => patch({ cik: event.target.value })}
      />
      <small className="cs-hint">Use the issuer’s SEC Central Index Key and select at least one filing form. 8-K captures material events immediately.</small>
    </label>
  </div>;
}

export function StreamConfigFields({
  adapter,
  config,
  onChange,
  disabled = false,
  primaryInputRef,
  onOpenSearchSettings,
  webSearchStatus,
  onRetryWebSearchCheck,
}: StreamConfigFieldsProps) {
  const patch = (changes: Record<string, unknown>) => onChange({ ...config, ...changes });

  switch (adapter) {
    case "rss_atom":
    case "page_links":
    case "sitemap": {
      const label = adapter === "rss_atom" ? "Feed URL" : adapter === "sitemap" ? "Sitemap URL" : "Page URL";
      return <div className="cs-config-fields">
        <label className="cs-field">{label}
          <input
            ref={primaryInputRef}
            className="cs-input is-mono"
            type="url"
            inputMode="url"
            autoComplete="off"
            autoCapitalize="none"
            spellCheck={false}
            disabled={disabled}
            value={asString(config.url)}
            placeholder="https://example.com/feed.xml"
            onChange={(event) => patch({ url: event.target.value })}
          />
        </label>
        {adapter === "sitemap" && (
          <label className="cs-field">Path prefix (optional)
            <input
              className="cs-input is-mono"
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              disabled={disabled}
              value={asString(config.prefix)}
              placeholder="/blog/"
              onChange={(event) => patch({ prefix: event.target.value })}
            />
          </label>
        )}
      </div>;
    }

    case "rsshub": {
      const route = asString(config.route).replace(/^rsshub:\/\//i, "");
      return <div className="cs-config-fields">
        <label className="cs-field">RSSHub route
          <input
            ref={primaryInputRef}
            className="cs-input is-mono"
            autoComplete="off"
            autoCapitalize="none"
            spellCheck={false}
            disabled={disabled}
            value={route}
            placeholder="cls/telegraph"
            onChange={(event) => patch({ route: event.target.value.replace(/^rsshub:\/\//i, "") })}
          />
        </label>
        {typeof config.bridgeOrigin === "string" && config.bridgeOrigin && (
          <small className="cs-hint">Bridge origin: <code>{config.bridgeOrigin}</code></small>
        )}
      </div>;
    }

    case "google_news": {
      const mode = config.mode === "topic" ? "topic" : "search";
      const edition = asString(config.edition, "en-US");
      const topic = asString(config.topic, "TECHNOLOGY");
      const query = asString(config.query);
      return <div className="cs-config-fields">
        <div className="cs-config-row">
          <div className="gx-tabs" role="group" aria-label="Google News mode">
            {(["search", "topic"] as const).map((nextMode) => (
              <button
                key={nextMode}
                type="button"
                disabled={disabled}
                aria-pressed={mode === nextMode}
                className={mode === nextMode ? "is-active" : ""}
                onClick={() => {
                  if (nextMode === "topic") {
                    const next: Record<string, unknown> = { mode: "topic", topic: topic || "TECHNOLOGY", edition };
                    onChange(next);
                  } else {
                    const next: Record<string, unknown> = { mode: "search", query, edition };
                    onChange(next);
                  }
                }}
              >
                {nextMode === "search" ? "Keyword watch" : "Topic feed"}
              </button>
            ))}
          </div>
          <label className="cs-field gx-select-label">Edition
            <select value={edition} disabled={disabled} onChange={(event) => patch({ edition: event.target.value })}>
              {Object.entries(GOOGLE_NEWS_EDITIONS).map(([code, label]) => (
                <option key={code} value={code}>{label}</option>
              ))}
            </select>
          </label>
        </div>
        {mode === "topic" ? (
          <label className="cs-field gx-select-label">News topic
            <select value={topic} disabled={disabled} onChange={(event) => patch({ topic: event.target.value })}>
              {Object.entries(GOOGLE_NEWS_TOPICS).map(([code, label]) => (
                <option key={code} value={code}>{label}</option>
              ))}
            </select>
          </label>
        ) : (
          <label className="cs-field">Keywords or boolean query
            <input
              ref={primaryInputRef}
              className="cs-input"
              maxLength={200}
              disabled={disabled}
              value={query}
              placeholder='"NVIDIA" OR "Jensen Huang"'
              onChange={(event) => patch({ mode: "search", query: event.target.value, edition })}
            />
            <small className="cs-hint">Tracks breaking &amp; industry headlines (1–200 characters). Try <code>&quot;FDA clinical hold&quot;</code> or <code>AI chips</code>.</small>
          </label>
        )}
      </div>;
    }

    case "trending": {
      const source = asString(config.source, "hacker_news");
      const geo = asString(config.geo, "US");
      const project = asString(config.project, "en.wikipedia");
      return <div className="cs-config-fields">
        <div className="cs-config-row">
          <label className="cs-field gx-select-label">Heatboard source
            <select
              value={source}
              disabled={disabled}
              onChange={(event) => {
                const nextSource = event.target.value;
                const next: Record<string, unknown> = { source: nextSource };
                if (nextSource === "google_trends") next.geo = geo || "US";
                if (nextSource === "wikimedia_top") next.project = project || "en.wikipedia";
                onChange(next);
              }}
            >
              {Object.entries(TRENDING_SOURCES).map(([code, label]) => (
                <option key={code} value={code}>{label}</option>
              ))}
            </select>
          </label>
          {source === "google_trends" && (
            <label className="cs-field">Region (ISO code)
              <input
                ref={primaryInputRef}
                className="cs-input is-mono"
                maxLength={2}
                disabled={disabled}
                value={geo}
                placeholder="US"
                onChange={(event) => patch({ geo: event.target.value.toUpperCase().replace(/[^A-Z]/g, "").slice(0, 2) })}
              />
            </label>
          )}
          {source === "wikimedia_top" && (
            <label className="cs-field">Wiki project
              <input
                ref={primaryInputRef}
                className="cs-input is-mono"
                disabled={disabled}
                value={project}
                placeholder="en.wikipedia"
                onChange={(event) => patch({ project: event.target.value.trim() })}
              />
            </label>
          )}
        </div>
      </div>;
    }

    case "arxiv": {
      const selected = asStringArray(config.categories);
      const query = asString(config.query);
      return <div className="cs-config-fields">
        <div className="cs-chip-row" role="group" aria-label="arXiv categories">
          {ARXIV_CATEGORIES.map((code) => {
            const active = selected.includes(code);
            return <button
              key={code}
              type="button"
              className="gx-chip"
              disabled={disabled}
              aria-pressed={active}
              onClick={() => patch({ categories: active ? selected.filter((item) => item !== code) : [...selected, code] })}
            >
              {code}
            </button>;
          })}
        </div>
        <label className="cs-field">arXiv query (optional)
          <input
            ref={primaryInputRef}
            className="cs-input"
            disabled={disabled}
            value={query}
            placeholder='ti:"world model"'
            onChange={(event) => patch({ query: event.target.value })}
          />
          <small className="cs-hint">Choose one or more categories, enter a query, or combine both.</small>
        </label>
      </div>;
    }

    case "pubmed": {
      const query = asString(config.query);
      return <div className="cs-config-fields">
        <div className="cs-chip-row" role="group" aria-label="PubMed filters">
          {PUBMED_FILTERS.map(([label, token]) => {
            const active = hasPubmedFilter(query, token);
            return <button
              key={token}
              type="button"
              className="gx-chip"
              disabled={disabled}
              aria-pressed={active}
              onClick={() => patch({ query: togglePubmedFilter(query, token) })}
            >
              {label}
            </button>;
          })}
        </div>
        <label className="cs-field">PubMed query
          <input
            ref={primaryInputRef}
            className="cs-input"
            disabled={disabled}
            value={query}
            placeholder='"GLP-1"[Title/Abstract]'
            onChange={(event) => patch({ query: event.target.value })}
          />
          <small className="cs-hint">Combine field tags and publication filters with AND, OR or NOT.</small>
        </label>
      </div>;
    }

    case "europe_pmc": {
      const scope = asString(config.scope, "all");
      const openAccessOnly = config.openAccessOnly === true || config.open_access_only === true;
      const oaKey = "open_access_only" in config && !("openAccessOnly" in config) ? "open_access_only" : "openAccessOnly";
      return <div className="cs-config-fields">
        <div className="cs-config-row">
          <label className="cs-field gx-select-label">Scope
            <select disabled={disabled} value={scope} onChange={(event) => patch({ scope: event.target.value })}>
              <option value="all">All</option>
              <option value="preprints">Preprints (bioRxiv &amp; medRxiv)</option>
              <option value="exclude_preprints">Exclude preprints</option>
            </select>
          </label>
          <label className="cs-policy cs-policy-inline">
            <input
              type="checkbox"
              checked={openAccessOnly}
              disabled={disabled}
              onChange={(event) => patch({ [oaKey]: event.target.checked })}
            />
            <span>Open access only</span>
          </label>
        </div>
        <label className="cs-field">Europe PMC query
          <input
            ref={primaryInputRef}
            className="cs-input"
            disabled={disabled}
            value={asString(config.query)}
            placeholder="Enter a research topic"
            onChange={(event) => patch({ query: event.target.value })}
          />
          <small className="cs-hint">Search life sciences publications and preprints.</small>
        </label>
      </div>;
    }

    case "openalex": {
      const sortKey = "sort_by" in config && !("sortBy" in config) ? "sort_by" : "sortBy";
      const oaKey = "open_access_only" in config && !("openAccessOnly" in config) ? "open_access_only" : "openAccessOnly";
      const sortBy = asString(config.sortBy ?? config.sort_by, "date");
      const openAccessOnly = config.openAccessOnly === true || config.open_access_only === true;
      return <div className="cs-config-fields">
        <div className="cs-config-row">
          <label className="cs-field gx-select-label">Sort
            <select disabled={disabled} value={sortBy} onChange={(event) => patch({ [sortKey]: event.target.value })}>
              <option value="date">Newest</option>
              <option value="cited">Most cited</option>
            </select>
          </label>
          <label className="cs-policy cs-policy-inline">
            <input
              type="checkbox"
              checked={openAccessOnly}
              disabled={disabled}
              onChange={(event) => patch({ [oaKey]: event.target.checked })}
            />
            <span>Open access only</span>
          </label>
        </div>
        <label className="cs-field">OpenAlex query
          <input
            ref={primaryInputRef}
            className="cs-input"
            disabled={disabled}
            value={asString(config.query)}
            placeholder="Enter a research topic"
            onChange={(event) => patch({ query: event.target.value })}
          />
          <small className="cs-hint">Search publications across disciplines.</small>
        </label>
      </div>;
    }

    case "sec_edgar":
      return <SecEdgarFields
        config={config}
        onChange={onChange}
        disabled={disabled}
        primaryInputRef={primaryInputRef}
      />;

    case "web_watch":
      return <WebWatchFields
        config={config}
        onChange={onChange}
        disabled={disabled}
        primaryInputRef={primaryInputRef}
        onOpenSearchSettings={onOpenSearchSettings}
        webSearchStatus={webSearchStatus}
        onRetryWebSearchCheck={onRetryWebSearchCheck}
      />;
  }
}
