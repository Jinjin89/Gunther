import type { FeedSubscriptionOut } from "@gunther/contracts";

export type SourceTone = "news" | "papers" | "radar" | "feed" | "filings";

export interface SourceDescription {
  kindLabel: string;
  recipe: string;
  tone: SourceTone;
}

export const GOOGLE_NEWS_TOPICS = {
  BUSINESS: "Business",
  TECHNOLOGY: "Technology",
  SCIENCE: "Science",
  HEALTH: "Health",
} as const;

export const GOOGLE_NEWS_EDITIONS = {
  "en-US": "US (EN)",
  "zh-CN": "中文 (简)",
  "zh-HK": "香港 (繁)",
  "zh-TW": "台灣 (繁)",
} as const;

export const TRENDING_SOURCES = {
  hacker_news: "Hacker News Front Page",
  hf_papers: "Hugging Face Daily Papers",
  google_trends: "Google Trends",
  lobsters: "Lobsters Hottest",
  v2ex_hot: "V2EX Hot",
  wikimedia_top: "Wikimedia Top",
} as const;

function text(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function list(value: unknown): string[] {
  return Array.isArray(value) ? value.map(text).filter(Boolean) : [];
}

function editionLabel(raw: string): string {
  return GOOGLE_NEWS_EDITIONS[raw as keyof typeof GOOGLE_NEWS_EDITIONS] ?? (raw || "US (EN)");
}

function shortUrl(raw: string): string {
  if (!raw) return "URL not set";
  try {
    const parsed = new URL(raw);
    const path = parsed.pathname.replace(/\/+$/, "");
    const trimmed = path.length > 48 ? `${path.slice(0, 45)}…` : path;
    return `${parsed.host}${trimmed}`;
  } catch {
    return raw.length > 64 ? `${raw.slice(0, 61)}…` : raw;
  }
}

export function isWatchAdapter(adapter: string, config?: Record<string, unknown>): boolean {
  if (adapter === "web_watch" || adapter === "arxiv" || adapter === "pubmed" || adapter === "europe_pmc" || adapter === "openalex") {
    return true;
  }
  return adapter === "google_news" && text(config?.mode) === "search";
}

export function isRadarOrFilingAdapter(adapter: string): boolean {
  return adapter === "trending" || adapter === "sec_edgar";
}

const EXCERPT_AUTO_READ_ADAPTERS: ReadonlySet<string> = new Set([
  "rss_atom",
  "page_links",
  "sitemap",
  "rsshub",
  "web_watch",
]);

/** True for article/web stream adapters eligible to auto-load full text on open. */
export function supportsExcerptAutoRead(adapter: string, category: string): boolean {
  return category !== "papers" && EXCERPT_AUTO_READ_ADAPTERS.has(adapter);
}

export function isFeedAdapter(adapter: string, config?: Record<string, unknown>): boolean {
  return !isWatchAdapter(adapter, config) && !isRadarOrFilingAdapter(adapter);
}

/** Translate an internal feed adapter and config into plain user-facing copy. */
export function describeAdapterConfig(adapter: string, config: Record<string, unknown> = {}): SourceDescription {
  switch (adapter) {
    case "google_news": {
      const edition = editionLabel(text(config.edition));
      if (text(config.mode) === "search") {
        const query = text(config.query) || "Search query";
        return { kindLabel: "Keyword Watch · News", recipe: `"${query}" · ${edition}`, tone: "news" };
      }
      const topicCode = text(config.topic).toUpperCase();
      const topicLabel = GOOGLE_NEWS_TOPICS[topicCode as keyof typeof GOOGLE_NEWS_TOPICS] ?? (topicCode || "Top Stories");
      return { kindLabel: "Breaking News", recipe: `Google News · ${topicLabel} (${edition})`, tone: "news" };
    }
    case "trending": {
      const source = text(config.source) || "hacker_news";
      if (source === "google_trends") {
        const geo = (text(config.geo) || "US").toUpperCase();
        return { kindLabel: "Live Radar", recipe: `Google Trends (${geo})`, tone: "radar" };
      }
      if (source === "wikimedia_top") {
        const project = text(config.project) || "en.wikipedia";
        return { kindLabel: "Live Radar", recipe: `Wikimedia Top (${project})`, tone: "radar" };
      }
      const label = TRENDING_SOURCES[source as keyof typeof TRENDING_SOURCES] ?? source;
      return { kindLabel: "Live Radar", recipe: label, tone: "radar" };
    }
    case "sec_edgar": {
      const cik = text(config.cik);
      const forms = list(config.forms);
      const parts = [`SEC · CIK ${cik || "—"}`];
      if (forms.length) parts.push(forms.join(", "));
      return { kindLabel: "Company Filings", recipe: parts.join(" · "), tone: "filings" };
    }
    case "arxiv": {
      const cats = list(config.categories);
      const query = text(config.query);
      const parts = ["arXiv"];
      if (cats.length) parts.push(cats.join(", "));
      if (query) parts.push(query);
      return { kindLabel: "Literature Watch", recipe: parts.join(" · "), tone: "papers" };
    }
    case "pubmed": {
      const query = text(config.query);
      return { kindLabel: "Literature Watch", recipe: query ? `PubMed · ${query}` : "PubMed", tone: "papers" };
    }
    case "europe_pmc": {
      const query = text(config.query);
      const scope = text(config.scope);
      const parts = ["Europe PMC"];
      if (query) parts.push(query);
      if (scope === "preprints") parts.push("Preprints");
      else if (scope === "exclude_preprints") parts.push("Peer-reviewed");
      if (config.openAccessOnly === true || config.open_access_only === true) parts.push("Open access");
      return { kindLabel: "Literature Watch", recipe: parts.join(" · "), tone: "papers" };
    }
    case "openalex": {
      const query = text(config.query);
      const sort = text(config.sortBy ?? config.sort_by);
      const parts = ["OpenAlex"];
      if (query) parts.push(query);
      if (sort === "cited") parts.push("Most cited");
      if (config.openAccessOnly === true || config.open_access_only === true) parts.push("Open access");
      return { kindLabel: "Literature Watch", recipe: parts.join(" · "), tone: "papers" };
    }
    case "web_watch": {
      const query = text(config.query) || "Topic";
      const domains = list(config.domains);
      const parts = [query];
      if (text(config.topic) === "news") parts.push("News");
      if (domains.length) parts.push(domains.join(", "));
      return { kindLabel: "Web Topic Watch", recipe: parts.join(" · "), tone: "news" };
    }
    case "rsshub": {
      const route = text(config.route).replace(/^rsshub:\/\//i, "").replace(/^\/+/, "");
      return { kindLabel: "RSSHub Channel", recipe: route ? `rsshub://${route}` : "rsshub://", tone: "feed" };
    }
    case "rss_atom":
      return { kindLabel: "Direct Feed", recipe: shortUrl(text(config.url)), tone: "feed" };
    case "page_links":
    case "sitemap":
      return { kindLabel: "Page Watch", recipe: shortUrl(text(config.url)), tone: "feed" };
    default:
      return { kindLabel: "Direct Feed", recipe: shortUrl(text(config.url)) || adapter, tone: "feed" };
  }
}

export function cadenceShort(minutes: number): string {
  if (minutes <= 0) return "Manual";
  if (minutes % 1440 === 0) {
    return minutes === 1440 ? "Daily" : `Every ${minutes / 1440}d`;
  }
  if (minutes % 60 === 0) return `${minutes / 60}h`;
  return `${minutes}m`;
}

export function describeSubscription(stream: Pick<FeedSubscriptionOut, "adapter" | "config">): SourceDescription {
  return describeAdapterConfig(stream.adapter, stream.config ?? {});
}
