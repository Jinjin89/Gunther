import type {
  FeedCategory,
  FeedContentBlockOut,
  FeedDisplayMode,
  FeedInlineRunOut,
  FeedItemOut,
  FeedLibraryMatchOut,
  FeedMediaOut,
  FeedReaderOut,
  FeedTargetLanguage,
  FeedTranslatedBlockOut,
  FeedTranslationOut,
} from "@gunther/contracts";
import {
  BookOpen,
  CircleAlert,
  Copy,
  ExternalLink,
  FileText,
  Headphones,
  Image as ImageIcon,
  LoaderCircle,
  MessageSquare,
  RefreshCw,
  Sparkles,
} from "lucide-react";
import { Fragment, type ReactNode, useEffect, useRef, useState } from "react";
import { feedsApi } from "../../feedsApi";
import {
  allIdentifiers,
  IdentifierPill,
  LinkifiedText,
  LinkPillStrip,
  safeExternalUrl,
} from "./feedLinks";
import { FEED_CATEGORIES, FEED_DEPTH } from "./StreamConfigFields";

export type FontScale = "sm" | "md" | "lg";

export interface TextDisplay {
  mode: FeedDisplayMode;
  lang: FeedTargetLanguage;
  sourceLang?: string | null | undefined;
}

export interface Reading extends TextDisplay {
  translation: FeedTranslationOut | null;
}

const compact = "gx-btn gx-btn-ghost gx-btn-sm";
const quiet = "gx-btn gx-btn-quiet gx-btn-sm";

const clock = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const longDay = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric" });
// Calendar-only publication dates must not shift a day in the reader's time zone.
const publication = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  year: "numeric",
  timeZone: "UTC",
});

export function langFor(code: string | null | undefined) {
  return code === "zh" || code === "en" ? code : undefined;
}

export function publishedDate(item: FeedItemOut) {
  const stamp = item.publishedAt ? Date.parse(item.publishedAt) : NaN;
  return Number.isFinite(stamp) ? new Date(stamp) : null;
}

export function formatDuration(seconds: number | null | undefined) {
  if (!seconds || !Number.isFinite(seconds) || seconds <= 0) return "";
  const total = Math.round(seconds);
  const hours = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (hours > 0) return `${hours}:${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  return `${mins}:${String(secs).padStart(2, "0")}`;
}

export function primaryCategory(
  item: FeedItemOut,
  activeCategory?: FeedCategory | "",
  activeStreamId?: string,
): FeedCategory {
  if (activeStreamId) {
    const src = item.sources.find((s) => s.subscriptionId === activeStreamId);
    if (src?.category) return src.category;
  }
  if (activeCategory && item.categories.includes(activeCategory)) return activeCategory;
  return item.categories[0] ?? item.sources[0]?.category ?? "articles";
}

export function isExcerpt(item: FeedItemOut) {
  return item.depth === "link" || item.depth === "snippet" || item.depth === "summary";
}

export function depthLabel(item: FeedItemOut) {
  if (item.depth === "record" && item.extra.filing) return "Filing";
  if (isExcerpt(item)) return "Excerpt";
  return item.depth === "unknown" ? "" : FEED_DEPTH[item.depth];
}

export function matchLabel(match: FeedLibraryMatchOut) {
  return match.inInbox ? "Inbox" : match.libraryTitle || "library";
}

function hasArticleText(block: FeedContentBlockOut) {
  if (block.kind === "image") return false;
  if (block.kind === "list") return block.items.some((entry) => entry.trim());
  if (block.kind === "table") {
    return (
      !!block.caption?.trim() ||
      block.headers.some((cell) => cell.trim()) ||
      block.rows.some((row) => row.some((cell) => cell.trim()))
    );
  }
  return !!block.text.trim();
}

export function CopyText({
  value,
  label,
  onNotify,
}: {
  value: string;
  label: string;
  onNotify: (message: string) => void;
}) {
  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      onNotify(label + " copied.");
    } catch {
      onNotify("Couldn’t copy " + label + ". Select the text and copy it manually.");
    }
  }
  return (
    <button type="button" className={compact} onClick={() => void copy()}>
      <Copy size={13} aria-hidden="true" />Copy {label}
    </button>
  );
}

export function OptInImage({
  workspaceId,
  itemId,
  block,
}: {
  workspaceId: string;
  itemId: string;
  block: FeedContentBlockOut;
}) {
  const [blob, setBlob] = useState<Blob | null>(null);
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState("");
  const mounted = useRef(true);
  const safe = block.url ? safeExternalUrl(block.url) : null;

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useEffect(() => {
    if (!blob) {
      setBlobUrl(null);
      return;
    }
    const url = URL.createObjectURL(blob);
    setBlobUrl(url);
    return () => { URL.revokeObjectURL(url); };
  }, [blob]);
  if (!safe) return null;

  const load = async () => {
    if (loading || blob || !block.url) return;
    setLoading(true);
    setFailed("");
    try {
      // Send the exact stored image string so path-normalized URLs still match server allowlists.
      const next = await feedsApi.loadImageBlob(workspaceId, itemId, block.url);
      if (mounted.current) setBlob(next);
    } catch (reason) {
      if (mounted.current) setFailed(reason instanceof Error ? reason.message : "Could not load image.");
    } finally {
      if (mounted.current) setLoading(false);
    }
  };

  if (!blobUrl) {
    return (
      <div className="feed-image-placeholder">
        <button type="button" className={quiet} disabled={loading} onClick={() => void load()}>
          {loading ? <LoaderCircle size={14} className="spin" /> : <ImageIcon size={14} aria-hidden="true" />}
          <span>{loading ? `Loading image from ${safe.host}…` : `Show image from ${safe.host}${block.alt ? ` — ${block.alt}` : ""}`}</span>
        </button>
        {block.caption && <small dir="auto">{block.caption}</small>}
        {failed && <small className="feed-image-error" role="alert">{failed}</small>}
      </div>
    );
  }
  return (
    <figure className="feed-figure">
      <img src={blobUrl} alt={block.alt ?? ""} loading="lazy" />
      {(block.caption || block.alt) && <figcaption dir="auto">{block.caption || block.alt}</figcaption>}
    </figure>
  );
}

export function MediaCard({
  media,
  fallbackUrl,
}: {
  media: FeedMediaOut[];
  fallbackUrl: URL | null;
}) {
  if (!media.length) return null;
  return (
    <div className="feed-media-stack">
      {media.slice(0, 3).map((entry, idx) => {
        const safe = safeExternalUrl(entry.url);
        if (!safe) return null;
        const duration = formatDuration(entry.durationSeconds);
        const isAudio = entry.kind === "audio";
        return (
          <div className="feed-media-card" key={`${safe.href}-${idx}`}>
            <div className="feed-media-head">
              <span className="feed-media-label">
                <Headphones size={14} aria-hidden="true" />
                <strong>{entry.title || (isAudio ? "Audio episode" : "Video")}</strong>
                {duration && <span className="feed-format-cue">{duration}</span>}
              </span>
              <a className={compact} href={(fallbackUrl ?? safe).href} rel="noopener noreferrer" target="_blank">
                <ExternalLink size={13} />{isAudio ? "Listen at publisher" : "Watch at publisher"}
              </a>
            </div>
          </div>
        );
      })}
    </div>
  );
}

export function RichText({
  text,
  runs,
  linkify = true,
}: {
  text: string;
  runs?: FeedInlineRunOut[] | undefined;
  linkify?: boolean;
}) {
  const renderPlain = (chunk: string) => (linkify ? <LinkifiedText text={chunk} /> : chunk);
  if (!runs?.length) return <>{renderPlain(text)}</>;
  // The wire format counts Unicode scalars, while JS string indices count UTF-16 units.
  const points = Array.from(text);
  const children: ReactNode[] = [];
  let offset = 0;
  for (const { start, end, marks, href } of runs) {
    if (
      !Number.isInteger(start) ||
      !Number.isInteger(end) ||
      start < offset ||
      end <= start ||
      end > points.length
    ) {
      return <>{renderPlain(text)}</>;
    }
    const link = href == null ? null : safeExternalUrl(href);
    if (href != null && !link) return <>{renderPlain(text)}</>;
    if (start > offset) {
      children.push(<Fragment key={`gap-${offset}`}>{renderPlain(points.slice(offset, start).join(""))}</Fragment>);
    }
    const rawSpan = points.slice(start, end).join("");
    const isCode = marks.includes("code");
    let node: ReactNode = link || isCode || !linkify ? rawSpan : <LinkifiedText text={rawSpan} />;
    for (const mark of [...marks].reverse()) {
      switch (mark) {
        case "strong": node = <strong>{node}</strong>; break;
        case "em": node = <em>{node}</em>; break;
        case "code": node = <code>{node}</code>; break;
        case "sub": node = <sub>{node}</sub>; break;
        case "sup": node = <sup>{node}</sup>; break;
      }
    }
    children.push(
      link
        ? <a key={start} href={link.href} target="_blank" rel="noopener noreferrer">{node}</a>
        : <Fragment key={start}>{node}</Fragment>,
    );
    offset = end;
  }
  if (offset < points.length) {
    children.push(<Fragment key={`tail-${offset}`}>{renderPlain(points.slice(offset).join(""))}</Fragment>);
  }
  return <>{children}</>;
}

export function PairedText({
  text,
  runs,
  translated,
  mode,
  lang,
  sourceLang,
  linkify = true,
}: TextDisplay & {
  text: string;
  runs?: FeedInlineRunOut[] | undefined;
  translated?: string | null | undefined;
  linkify?: boolean;
}) {
  const original = (
    <span dir="auto" lang={langFor(sourceLang)}>
      <RichText text={text} runs={runs} linkify={linkify} />
    </span>
  );
  if (!translated?.trim() || mode === "original" || text === translated) return original;
  const translatedContent = linkify ? <LinkifiedText text={translated} /> : translated;
  if (mode === "translated") return <span dir="auto" lang={lang}>{translatedContent}</span>;
  return (
    <>
      {original}
      <span className="feed-bi-trans" dir="auto" lang={lang}>{translatedContent}</span>
    </>
  );
}

export function ReaderTable({
  block,
  translated,
  ...display
}: TextDisplay & {
  block: FeedContentBlockOut;
  translated?: FeedTranslatedBlockOut | undefined;
}) {
  const headers = block.headers ?? [];
  const rows = block.rows ?? [];
  if (!headers.length && !rows.length) return null;
  return (
    <figure className="feed-table-fig">
      <div className="feed-table-wrap" tabIndex={0} role="region" aria-label={block.caption || "Data table"}>
        <table>
          {block.caption && (
            <caption>
              <PairedText text={block.caption} translated={translated?.caption} {...display} />
            </caption>
          )}
          {!!headers.length && (
            <thead>
              <tr>
                {headers.map((value, column) => (
                  <th scope="col" key={column} dir="auto">
                    <PairedText text={value} translated={translated?.headers?.[column]} {...display} />
                  </th>
                ))}
              </tr>
            </thead>
          )}
          <tbody>
            {rows.map((row, rowIndex) => (
              <tr key={rowIndex}>
                {row.map((value, column) => (
                  <td key={column} dir="auto">
                    <PairedText text={value} translated={translated?.rows?.[rowIndex]?.[column]} {...display} />
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </figure>
  );
}

export function StructuredBlocks({
  workspaceId,
  itemId,
  blocks,
  images,
  onNotify,
  reading,
}: {
  workspaceId: string;
  itemId: string;
  blocks: FeedContentBlockOut[];
  images: FeedContentBlockOut[];
  onNotify: (message: string) => void;
  reading: Reading;
}) {
  const { translation, ...display } = reading;
  const translated = new Map(translation?.blocks.map((part) => [part.index, part]));
  const illustrated = new Set(blocks.filter((block) => block.kind === "image").map((block) => block.url));
  const remaining = images.filter((block) => block.url && !illustrated.has(block.url));
  const headings = blocks.flatMap((block, index) => (block.kind === "heading" ? [{ block, index }] : []));

  function jump(index: number) {
    const heading = document.getElementById("feed-sec-" + index);
    heading?.focus({ preventScroll: true });
    heading?.scrollIntoView?.({
      behavior: window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches ? "instant" : "smooth",
      block: "start",
    });
  }

  return (
    <>
      {headings.length >= 3 && (
        <details className="feed-toc">
          <summary>Contents · {headings.length} sections</summary>
          <nav aria-label="Article sections">
            {headings.map(({ block, index }) => (
              <button
                type="button"
                key={index}
                className={compact}
                dir="auto"
                onClick={() => jump(index)}
                lang={langFor(display.mode === "translated" && translated.get(index)?.text ? display.lang : display.sourceLang)}
              >
                {display.mode === "translated" ? translated.get(index)?.text || block.text : block.text}
              </button>
            ))}
          </nav>
        </details>
      )}
      {blocks.map((block, index) => {
        const part = translated.get(index);
        const prose = <PairedText text={block.text} runs={block.runs} {...display} translated={part?.text} />;
        const legacy = !block.runs?.length && !block.itemRuns?.some((runs) => runs.length)
          ? <LinkPillStrip links={block.links} />
          : null;
        switch (block.kind) {
          case "heading": {
            const Tag = block.level && block.level <= 2 ? "h3" : "h4";
            return (
              <Tag
                id={`feed-sec-${index}`}
                tabIndex={-1}
                key={index}
                dir="auto"
                className={Tag === "h3" ? "feed-block-h3" : "gx-md-h4"}
              >
                <PairedText text={block.text} runs={block.runs} {...display} translated={part?.text} linkify={false} />
                {legacy}
              </Tag>
            );
          }
          case "quote":
            return <blockquote key={index} className="feed-block-quote" dir="auto">{prose}{legacy}</blockquote>;
          case "list": {
            const List = block.ordered ? "ol" : "ul";
            return (
              <div key={index} className="feed-block-list-wrap">
                <List className="feed-block-list">
                  {block.items.map((entry, i) => (
                    <li key={i} dir="auto">
                      <PairedText text={entry} runs={block.itemRuns?.[i]} translated={part?.items?.[i]} {...display} />
                    </li>
                  ))}
                </List>
                {legacy}
              </div>
            );
          }
          case "code":
            return (
              <div className="feed-code-wrap" key={index}>
                <CopyText value={block.text} label="code" onNotify={onNotify} />
                <pre className="feed-block-code" dir="ltr"><code>{block.text}</code></pre>
              </div>
            );
          case "image":
            return <OptInImage key={JSON.stringify([itemId, block.url, index])} workspaceId={workspaceId} itemId={itemId} block={block} />;
          case "table":
            return <ReaderTable key={index} block={block} translated={part} {...display} />;
          default:
            return <p key={index} dir="auto">{prose}{legacy}</p>;
        }
      })}
      {!!remaining.length && (
        <div className="feed-optin-images">
          {remaining.map((block, index) => (
            <OptInImage key={JSON.stringify([itemId, block.url, index])} workspaceId={workspaceId} itemId={itemId} block={block} />
          ))}
        </div>
      )}
    </>
  );
}

export function citation(item: FeedItemOut) {
  // Escape literal text from publishers before putting it in a BibTeX field.
  const escape = (text: string) =>
    text.replace(/\s+/g, " ").replace(/[\\{}%#&_@$~^]/g, (char) =>
      char === "\\" ? "\\textbackslash{}" : char === "~" ? "\\textasciitilde{}"
        : char === "^" ? "\\textasciicircum{}" : "\\" + char,
    );
  const ids = new Map(
    item.identifiers.map((value) => {
      const sep = value.indexOf(":");
      return sep === -1
        ? [value.toLowerCase(), ""]
        : [value.slice(0, sep).toLowerCase(), value.slice(sep + 1)];
    }),
  );
  const year = publishedDate(item)?.getUTCFullYear();
  const arxiv = ids.get("arxiv");
  const fields = {
    title: "{" + escape(item.title) + "}",
    author: item.authors.map(escape).join(" and "),
    journal: item.venue && escape(item.venue),
    year,
    doi: ids.get("doi") && escape(ids.get("doi")!),
    archivePrefix: arxiv && "arXiv",
    eprint: arxiv && escape(arxiv),
    url: safeExternalUrl(item.url)?.href,
  };
  const key = item.id.replace(/[^a-zA-Z0-9_-]/g, "");
  const parts = Object.entries(fields)
    .filter(([, value]) => value)
    .map(([field, value]) => `  ${field} = {${value}}`);
  return `@${item.venue ? "article" : "misc"}{feed-${key},\n${parts.join(",\n")}\n}`;
}

export function FilingStrip({ item }: { item: FeedItemOut }) {
  const filing = item.extra.filing;
  if (item.depth !== "record" || !filing || typeof filing !== "object") return null;
  return (
    <dl className="feed-filing">
      {Object.entries({
        issuer: "Issuer",
        form: "Form",
        filingDate: "Filed",
        reportDate: "Period",
        accessionNumber: "Accession",
      }).map(([field, name]) => {
        const value: unknown = Reflect.get(filing, field);
        return (
          <div key={field}>
            <dt>{name}</dt>
            <dd dir="auto">{typeof value === "string" && value ? value : "—"}</dd>
          </div>
        );
      })}
    </dl>
  );
}

function TrendingStrip({
  item,
  safeOriginal,
  onInvestigate,
}: {
  item: FeedItemOut;
  safeOriginal: URL | null;
  onInvestigate?: (() => void) | undefined;
}) {
  const trending = item.trending;
  if (!trending) return null;
  const safeDiscussion = safeExternalUrl(trending.discussionUrl);
  const showDiscussion = !!safeDiscussion && safeDiscussion.href !== safeOriginal?.href;
  const hasRank = typeof trending.rank === "number" && trending.rank > 0;
  const hasHeat = !!trending.heatLabel?.trim();
  const hasRelated = (trending.relatedLinks?.length ?? 0) > 0;
  if (!hasRank && !hasHeat && !showDiscussion && !hasRelated && !onInvestigate) return null;

  return (
    <section className="feed-trending-strip" aria-label="Trending context">
      <div className="feed-trending-row">
        {hasRank && (
          <span className={`feed-rank-pill${trending.rank! <= 3 ? " is-top" : ""}`}>
            #{trending.rank}
          </span>
        )}
        {hasHeat && <span className="feed-trending-heat">{trending.heatLabel}</span>}
        {showDiscussion && (
          <a
            className="gx-btn gx-btn-ghost gx-btn-sm feed-trending-link"
            href={safeDiscussion.href}
            target="_blank"
            rel="noopener noreferrer"
          >
            <MessageSquare size={12} aria-hidden="true" />
            <span>Discussion</span>
            <ExternalLink size={10} aria-hidden="true" />
          </a>
        )}
        {onInvestigate && (
          <button
            type="button"
            className="gx-btn gx-btn-quiet gx-btn-sm feed-trending-ask"
            onClick={onInvestigate}
          >
            <Sparkles size={12} aria-hidden="true" />
            <span>Investigate in Ask</span>
          </button>
        )}
      </div>
      {hasRelated && <LinkPillStrip links={trending.relatedLinks} label="Related links" />}
    </section>
  );
}

function ReaderRecoveryBanner({
  error,
  safeOriginal,
  safePdf,
  loading,
  onRetry,
}: {
  error: string;
  safeOriginal: URL | null;
  safePdf: URL | null;
  loading: boolean;
  onRetry: () => void;
}) {
  return (
    <div className="feed-reader-recovery" role="alert">
      <div className="feed-reader-recovery-msg">
        <CircleAlert size={15} aria-hidden="true" />
        <span>{error}</span>
      </div>
      <div className="feed-reader-recovery-actions">
        {safeOriginal && (
          <a
            className={quiet}
            href={safeOriginal.href}
            target="_blank"
            rel="noopener noreferrer"
          >
            <span>Open on {safeOriginal.host}</span>
            <ExternalLink size={11} aria-hidden="true" />
          </a>
        )}
        {safePdf && (
          <a
            className={compact}
            href={safePdf.href}
            target="_blank"
            rel="noopener noreferrer"
          >
            <FileText size={12} aria-hidden="true" />
            <span>Open PDF</span>
            <ExternalLink size={11} aria-hidden="true" />
          </a>
        )}
        <button
          type="button"
          className={compact}
          disabled={loading}
          onClick={onRetry}
        >
          {loading ? <LoaderCircle size={12} className="spin" aria-hidden="true" /> : <RefreshCw size={12} aria-hidden="true" />}
          <span>Retry</span>
        </button>
      </div>
    </div>
  );
}

function ProvenanceUrl({
  label,
  url,
  onNotify,
}: {
  label: string;
  url: string;
  onNotify: (message: string) => void;
}) {
  const safe = safeExternalUrl(url);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(safe?.href ?? url);
      onNotify(`${label} copied.`);
    } catch {
      onNotify(`Could not copy ${label}. Select the text to copy it manually.`);
    }
  };
  return (
    <>
      <dt>{label}</dt>
      <dd className="feed-provenance-url" dir="ltr">
        {safe ? (
          <a href={safe.href} target="_blank" rel="noopener noreferrer">
            {safe.href}
          </a>
        ) : (
          <span>{url}</span>
        )}
        <button
          type="button"
          className="feed-inline-copy"
          aria-label={`Copy ${label}`}
          title={`Copy ${label}`}
          onClick={() => void copy()}
        >
          <Copy size={12} aria-hidden="true" />
        </button>
      </dd>
    </>
  );
}

export interface FeedArticleProps {
  workspaceId: string;
  item: FeedItemOut;
  activeCategory: FeedCategory | "";
  activeStreamId: string;
  readerData: FeedReaderOut | null;
  readerError?: string | null | undefined;
  reading: Reading;
  showOriginal: () => void;
  loadingReader: boolean;
  fontScale: FontScale;
  now: Date;
  onLoadReader: () => void;
  onInvestigate?: (() => void) | undefined;
  onNotify: (message: string) => void;
}

export function FeedArticle({
  workspaceId,
  item,
  activeCategory,
  activeStreamId,
  reading,
  showOriginal,
  readerData,
  readerError,
  loadingReader,
  fontScale,
  now,
  onLoadReader,
  onInvestigate,
  onNotify,
}: FeedArticleProps) {
  const fetched = new Date(item.firstSeenAt);
  const seen = fetched.toDateString() === now.toDateString() ? "today" : longDay.format(fetched);
  const published = publishedDate(item);
  const date = published ? publication.format(published) : item.publishedText?.trim();
  const cat = primaryCategory(item, activeCategory, activeStreamId);
  const isPaper =
    cat === "papers" ||
    item.depth === "abstract" ||
    !!item.pdfUrl ||
    item.readerCapability === "arxiv_html" ||
    item.readerCapability === "pmc_jats";
  const { translation, ...display } = reading;
  const { mode, sourceLang } = display;
  const activeBlocks = readerData?.blocks.length ? readerData.blocks : item.blocks;
  const activeImages = readerData?.images.length ? readerData.images : item.images;
  const summary = item.summary.trim();
  const showSummary = !!summary && !activeBlocks.some(hasArticleText);
  const translatedSummary = translation?.summary ?? translation?.blocks.find((block) => block.text)?.text;
  const readingMins = readerData?.readingMinutes ?? item.readingMinutes;
  const safeOriginal = safeExternalUrl(item.url);
  const safePdf = safeExternalUrl(item.pdfUrl);
  const safeDiscussion = safeExternalUrl(item.trending?.discussionUrl);
  const showLoadPrompt = !readerData && !readerError && item.readerCapability !== "none";
  const identifiers = allIdentifiers(item);
  const distinctVenue =
    item.venue && !item.sources.some((s) => s.title.trim().toLowerCase() === item.venue!.trim().toLowerCase())
      ? item.venue
      : null;

  return (
    <article className={`feed-paper is-font-${fontScale}`} data-category={cat} aria-labelledby="feed-title">
      <div className="feed-eyebrow">
        <span className="feed-cat-tag" data-category={cat}>{FEED_CATEGORIES[cat]}</span>
        {item.sources.map((source) => (
          <span key={source.subscriptionId} className="feed-source">{source.title}</span>
        ))}
        {distinctVenue && <span>{distinctVenue}</span>}
        {!distinctVenue && !item.sources.length && item.host && <span className="feed-host-pill">{item.host}</span>}
        {isPaper && identifiers.map((id) => (
          <IdentifierPill key={`${id.kind}:${id.value}`} id={id} onNotify={onNotify} />
        ))}
        {isPaper && <CopyText label="BibTeX" value={citation(item)} onNotify={onNotify} />}
        {isPaper && (item.extra.openAccess === true || item.extra.isOpenAccess === true) && (
          <span className="feed-pdf">Open Access</span>
        )}
        {!readerData && depthLabel(item) && <span className="feed-depth">{depthLabel(item)}</span>}
        {safePdf && (
          <a
            className="feed-pdf is-link"
            href={safePdf.href}
            target="_blank"
            rel="noopener noreferrer"
            title={`Open PDF (${safePdf.host})`}
          >
            <FileText size={12} aria-hidden="true" />
            <span>PDF</span>
            <ExternalLink size={10} aria-hidden="true" />
          </a>
        )}
      </div>
      <h2 id="feed-title" dir="auto" lang={langFor(sourceLang)}>
        <PairedText
          text={readerData?.title || item.title}
          translated={translation?.title}
          {...display}
          linkify={false}
        />
      </h2>
      {translation && (
        <div className="feed-translation-note">
          <span>
            {mode === "translated" ? "Translated" : "Bilingual"} · {translation.model}
            {translation.truncated ? " · Partial" : ""}
          </span>
          <button type="button" className={compact} onClick={showOriginal}>Show original</button>
        </div>
      )}
      {(readerData?.byline || item.authors.length > 0) && (
        <p className="feed-authors" dir="auto">{readerData?.byline || item.authors.join(", ")}</p>
      )}
      <p className="feed-dates">
        {date && <><span>Published {date}</span><span aria-hidden="true">·</span></>}
        <time dateTime={item.firstSeenAt}>Fetched {seen} {clock.format(fetched)}</time>
        {readingMins && <><span aria-hidden="true">·</span><span>{readingMins} min read</span></>}
        {readerData && <><span aria-hidden="true">·</span><span className="feed-reader-pill">Full article preview (temporary)</span></>}
      </p>
      <TrendingStrip item={item} safeOriginal={safeOriginal} onInvestigate={onInvestigate} />
      {readerError && !readerData && (
        <ReaderRecoveryBanner
          error={readerError}
          safeOriginal={safeOriginal}
          safePdf={safePdf}
          loading={loadingReader}
          onRetry={onLoadReader}
        />
      )}
      <FilingStrip item={item} />
      <MediaCard media={item.media} fallbackUrl={safeOriginal} />
      <div className="gx-prose feed-abstract">
        {showSummary && (
          translatedSummary?.trim() && mode !== "original" ? (
            <p className="feed-summary" dir="auto" lang={langFor(sourceLang)}>
              <PairedText text={summary} translated={translatedSummary} {...display} />
            </p>
          ) : (
            summary.split(/\n+/).map((line, index) => {
              // Treat any Markdown ATX heading line as a section label in plain summary fallback.
              const heading = /^(#{1,6})[ \t]+(.+)$/.exec(line.trim());
              return heading
                ? <h4 key={index} className="feed-block-h3" dir="auto" lang={langFor(sourceLang)}>{heading[2]}</h4>
                : <p key={index} dir="auto" lang={langFor(sourceLang)}><LinkifiedText text={line} /></p>;
            })
          )
        )}
        {!summary && !activeBlocks.length && !activeImages.length && (
          <p className="feed-no-abstract">
            {cat === "media"
              ? "Open the publisher link above to play or watch."
              : "This stream provided a headline only. Open the publisher’s page for the full story."}
          </p>
        )}
        <StructuredBlocks
          workspaceId={workspaceId}
          itemId={item.id}
          blocks={activeBlocks}
          images={activeImages}
          reading={reading}
          onNotify={onNotify}
        />
      </div>
      {readerData?.truncated && (
        <p className="feed-reader-note">
          Preview trimmed to keep Feeds light. Open the original link or choose Keep for a permanent full capture.
        </p>
      )}
      {showLoadPrompt && (
        <div className="feed-reader-cta">
          <button type="button" className={quiet} disabled={loadingReader} onClick={onLoadReader}>
            {loadingReader ? <LoaderCircle size={14} className="spin" /> : <BookOpen size={14} />}
            <span>{loadingReader ? "Loading full article…" : isPaper ? "Read full paper" : "Read full article here (temporary · L)"}</span>
          </button>
        </div>
      )}
      <details className="feed-details-fold">
        <summary>Details &amp; provenance</summary>
        <dl>
          <dt>Status</dt>
          <dd>
            {item.libraryMatches.length
              ? `Kept in ${item.libraryMatches.map(matchLabel).join(", ")}`
              : "Temporary in Feeds (not in Inbox or any library)"}
          </dd>
          <ProvenanceUrl label="Source URL" url={item.canonicalUrl} onNotify={onNotify} />
          {safeDiscussion && (
            <ProvenanceUrl label="Discussion URL" url={safeDiscussion.href} onNotify={onNotify} />
          )}
          {item.sources.length > 0 && (
            <>
              <dt>Streams</dt>
              <dd>{item.sources.map((s) => s.title).join(", ")}</dd>
            </>
          )}
        </dl>
      </details>
    </article>
  );
}
