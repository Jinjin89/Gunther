import type {
  FeedCategory,
  FeedDisplayMode,
  FeedGroupBriefOut,
  FeedGroupCreateInput,
  FeedGroupOut,
  FeedGroupUpdateInput,
  FeedItemImportOut,
  FeedItemOut,
  FeedItemSignalOut,
  FeedItemsAskOut,
  FeedItemsPageOut,
  FeedLibraryMatchOut,
  FeedPreferencesOut,
  FeedReaderOut,
  FeedSubscriptionOut,
  FeedSubscriptionUpdateInput,
  FeedTargetLanguage,
  FeedTranslationOut,
  FeedViewMode,
} from "@gunther/contracts";
import {
  ArchiveX,
  ArrowLeft,
  ArrowRight,
  ArrowUp,
  BookOpen,
  Check,
  CheckCheck,
  ChevronDown,
  ChevronRight,
  CircleAlert,
  Columns2,
  Copy,
  ExternalLink,
  Folder,
  Globe,
  GraduationCap,
  Headphones,
  Layers,
  LayoutList,
  LoaderCircle,
  Maximize2,
  MessageSquare,
  Minimize2,
  MoreHorizontal,
  Newspaper,
  Plus,
  RefreshCw,
  Search,
  Settings2,
  Sparkles,
  Star,
  Tag,
  TrendingUp,
  X,
} from "lucide-react";
import {
  useEffect,
  useEffectEvent,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { KnowledgeBase } from "../atlas";
import { ConfigureSourcesView } from "../components/feeds/ConfigureSourcesView";
import { cadenceShort } from "../components/feeds/streamDescriptions";
import {
  depthLabel,
  FeedArticle,
  type FontScale,
  formatDuration,
  isExcerpt,
  langFor,
  matchLabel,
  primaryCategory,
  publishedDate,
  type Reading,
} from "../components/feeds/FeedArticle";
import { safeExternalUrl } from "../components/feeds/feedLinks";
import { GroupBriefCard } from "../components/feeds/GroupBriefCard";
import { FEED_CATEGORIES } from "../components/feeds/StreamConfigFields";
import { READING_MODES } from "../components/FeedsSettings";
import { openSettings } from "../components/SettingsLayout";
import { ApiRequestError } from "../api";
import { openExternalUrl } from "../externalLinks";
import { LibraryGlyph } from "../design/LibraryGlyph";
import { announceFeeds, feedsApi, isFeedWorkspaceConflict } from "../feedsApi";
import type { ItemRef } from "../items/itemRef";
import { LibraryPicker } from "../items/LibraryPicker";
import { persistentStorage } from "../persistentStorage";
import { buildDownloadFilename, saveBlob } from "../saveBlob";
import { SHORTCUTS, useEscape, useShortcut, withShortcut, type ShortcutId } from "../shortcuts/shortcuts";
import "./feeds.css";

interface FeedsPageProps {
  workspaceId: string;
  onWorkspaceConflict: () => void;
  bases: KnowledgeBase[];
  onOpenBase: (id: string) => void;
  onOpenItem?: (item: ItemRef) => void;
  onAskFromFeeds: (handoff: FeedItemsAskOut) => void | Promise<void>;
  onUnreadChange?: (count: number) => void;
  onNotify: (message: string) => void;
  onOpenSearchSettings?: () => void;
  onOpenFeedsSettings?: () => void;
}

const TABS = { unread: "Unread", saved: "Starred", all: "All" } as const;
type Tab = keyof typeof TABS;
type AddIntent = "directory" | "watch" | "website";

const CATEGORY_ORDER: FeedCategory[] = [
  "articles",
  "news",
  "papers",
  "trending",
  "media",
  "discussions",
  "releases",
];
const CATEGORY_ICONS: Record<FeedCategory, typeof BookOpen> = {
  articles: BookOpen,
  news: Newspaper,
  papers: GraduationCap,
  trending: TrendingUp,
  media: Headphones,
  discussions: MessageSquare,
  releases: Tag,
};

const STARTERS = [
  { intent: "directory" as AddIntent, title: "Curated directory", icon: BookOpen },
  { intent: "website" as AddIntent, title: "Website or feed", icon: Globe },
  { intent: "watch" as AddIntent, title: "Watch a topic", icon: Search },
] as const;

const ASK_LIMIT = 10;
const TRIAGE_LIMIT = 25;
const EMPTY_SIGNALS: Record<string, FeedItemSignalOut> = {};
const compact = "gx-btn gx-btn-ghost gx-btn-sm";
const primary = "gx-btn gx-btn-primary gx-btn-sm";
const quiet = "gx-btn gx-btn-quiet gx-btn-sm";
const clock = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
const shortDay = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });
const longDay = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric" });
// Calendar-only publication dates must not shift a day in the reader's time zone.
const publication = new Intl.DateTimeFormat(undefined, {
  month: "short",
  day: "numeric",
  year: "numeric",
  timeZone: "UTC",
});

function dateGroup(item: FeedItemOut, now: Date) {
  const published = publishedDate(item);
  const date = published
    ? new Date(published.getUTCFullYear(), published.getUTCMonth(), published.getUTCDate())
    : new Date(item.firstSeenAt);
  const label = (period: string) => (published ? period : `Fetched ${period.toLowerCase()}`);
  const start = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  if (published && date > start) return publication.format(published);
  if (date >= start) return label("Today");
  start.setDate(start.getDate() - 1);
  if (date >= start) return label("Yesterday");
  const monday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - ((now.getDay() + 6) % 7));
  return label(date >= monday ? "This week" : "Earlier");
}

function heartbeatText(streams: FeedSubscriptionOut[], now: Date, offline: boolean) {
  if (offline) return "Offline · Cached desk";
  if (!streams.length) return "Ready";
  const active = streams.filter((stream) => stream.enabled && stream.refreshIntervalMinutes > 0);
  const latest = streams.reduce(
    (stamp, stream) => Math.max(stamp, stream.lastFetchedAt ? Date.parse(stream.lastFetchedAt) : 0),
    0,
  );
  const checked = !latest
    ? "Ready to check"
    : (() => {
        const minutes = Math.floor((now.getTime() - latest) / 60_000);
        if (minutes < 1) return "Checked just now";
        if (minutes < 60) return `Checked ${minutes}m ago`;
        if (minutes < 24 * 60) return `Checked ${Math.floor(minutes / 60)}h ago`;
        return `Checked ${shortDay.format(latest)}`;
      })();
  if (!active.length) {
    const anyEnabled = streams.some((stream) => stream.enabled);
    return `${anyEnabled ? "Manual refresh" : "Paused"} · ${checked}`;
  }
  const minCadence = Math.min(...active.map((stream) => stream.refreshIntervalMinutes));
  const nextAt = active.reduce((earliest, stream) => {
    const base = stream.lastFetchedAt ? Date.parse(stream.lastFetchedAt) : now.getTime();
    const retry = stream.retryKind !== "automatic" && stream.retryAfter ? Date.parse(stream.retryAfter) : 0;
    const due = Math.max(base + stream.refreshIntervalMinutes * 60_000, retry);
    return Math.min(earliest, due);
  }, Number.POSITIVE_INFINITY);
  const nextLabel = Number.isFinite(nextAt) && nextAt > now.getTime() ? ` · Next ~${clock.format(nextAt)}` : "";
  return `Auto · ${cadenceShort(minCadence)} · ${checked}${nextLabel}`;
}

function prefsStorageKey(workspaceId: string) {
  return `gunther:feeds-prefs:${workspaceId}`;
}

function collapsedGroupsKey(workspaceId: string) {
  return `gunther:feeds-collapsed-groups:${workspaceId}`;
}

function readCachedPrefs(workspaceId: string): FeedPreferencesOut | null {
  try {
    const raw = persistentStorage.getItem(prefsStorageKey(workspaceId));
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<FeedPreferencesOut>;
    const displayMode: FeedDisplayMode =
      parsed.displayMode === "bilingual" || parsed.displayMode === "translated" || parsed.displayMode === "original"
        ? parsed.displayMode
        : "original";
    const readingLanguage: FeedTargetLanguage | null =
      parsed.readingLanguage === "zh" || parsed.readingLanguage === "en" ? parsed.readingLanguage : null;
    const viewMode: FeedViewMode = parsed.viewMode === "split" ? "split" : "magazine";
    return { displayMode, readingLanguage, viewMode };
  } catch {
    return null;
  }
}

function writeCachedPrefs(workspaceId: string, prefs: FeedPreferencesOut) {
  try {
    persistentStorage.setItem(prefsStorageKey(workspaceId), JSON.stringify(prefs));
  } catch {
    // Storage cache is best-effort.
  }
}

function readCollapsedGroups(workspaceId: string): Set<string> {
  try {
    const raw = persistentStorage.getItem(collapsedGroupsKey(workspaceId));
    if (!raw) return new Set();
    const parsed: unknown = JSON.parse(raw);
    return Array.isArray(parsed) ? new Set(parsed.filter((v): v is string => typeof v === "string")) : new Set();
  } catch {
    return new Set();
  }
}

function writeCollapsedGroups(workspaceId: string, collapsed: Set<string>) {
  try {
    persistentStorage.setItem(collapsedGroupsKey(workspaceId), JSON.stringify([...collapsed]));
  } catch {
    // Storage cache is best-effort.
  }
}

function Welcome({ onAdd }: { onAdd: (intent: AddIntent) => void }) {
  return (
    <div className="feed-welcome">
      <section>
        <svg className="feed-sunrise" viewBox="0 0 172 86" fill="none" stroke="currentColor" strokeLinecap="round" aria-hidden="true">
          <g className="feed-rays">
            {Array.from({ length: 19 }, (_, ray) => (
              <path
                key={ray}
                d={ray % 3 ? "M86 19v7" : "M86 12v14"}
                transform={`rotate(${(ray - 9) * 9} 86 49)`}
              />
            ))}
            <path d="M68 49a18 18 0 0 1 36 0M11 49h150" />
          </g>
          <path
            d="M86 74C75 64 57 60 32 60V41c20 0 40 6 54 17 14-11 34-17 54-17v19c-25 0-43 4-54 14Zm0-16v16"
            fill="var(--gx-canvas)"
            strokeWidth="1.5"
          />
          <path d="M27 48v16c23 0 42 3 54 11m64-27v16c-23 0-42 3-54 11M22 55v13c14 0 26 1 37 3m91-16v13c-14 0-26 1-37 3" />
        </svg>
        <h2>Your reading desk</h2>
        <p>
          Follow websites, blogs, releases, podcasts, papers, trending boards and news in one temporary browsing space.
          Nothing enters Inbox or a library until you choose Keep.
        </p>
        <button type="button" className="gx-btn gx-btn-primary" onClick={() => onAdd("directory")}>
          <Plus size={16} />Browse curated directory
        </button>
        <div className="feed-starters">
          {STARTERS.map(({ intent, title, icon: Icon }) => (
            <button type="button" key={intent} className={compact} onClick={() => onAdd(intent)}>
              <Icon size={14} />{title}
            </button>
          ))}
        </div>
      </section>
    </div>
  );
}

function inDestination(item: FeedItemOut, destination: string) {
  return item.libraryMatches.find((match) => (destination ? match.knowledgeBaseId === destination : match.inInbox));
}

function withReceipt(item: FeedItemOut, receipt: FeedItemImportOut, bases: KnowledgeBase[]): FeedItemOut {
  const { knowledgeBaseId, sourceId } = receipt;
  const match = {
    sourceId,
    knowledgeBaseId,
    inInbox: !knowledgeBaseId,
    libraryTitle: bases.find((base) => base.id === knowledgeBaseId)?.title ?? null,
  };
  const others = item.libraryMatches.filter((known) => known.sourceId !== sourceId);
  return { ...item, state: "read", libraryMatches: [match, ...others] };
}

function StreamEntry({
  reading,
  item,
  signal,
  active,
  checked,
  magazine,
  activeCategory,
  activeStreamId,
  now,
  onFocus,
  onOpen,
  onToggle,
}: {
  item: FeedItemOut;
  signal?: FeedItemSignalOut | undefined;
  reading: Reading;
  active: boolean;
  checked: boolean;
  magazine: boolean;
  activeCategory: FeedCategory | "";
  activeStreamId: string;
  now: Date;
  onFocus: () => void;
  onOpen: () => void;
  onToggle: () => void;
}) {
  const fetched = new Date(item.firstSeenAt);
  const published = publishedDate(item);
  const date = published ? publication.format(published) : item.publishedText?.trim();
  const arrival = fetched.toDateString() === now.toDateString() ? clock.format(fetched) : longDay.format(fetched);
  const dateLabel = date ? `Published ${date}` : `Fetched ${longDay.format(fetched)} · ${clock.format(fetched)}`;
  const match = item.libraryMatches[0];
  const cat = primaryCategory(item, activeCategory, activeStreamId);
  const streams = item.sources.map((source) => source.title).join(" · ") || item.host;
  const { lang, translation, mode } = reading;
  const sourceLang = langFor(item.language);
  const translatedTitle = translation?.title?.trim();
  const headline = translatedTitle || item.title;
  const translatedSummary = translation?.summary?.trim();
  const summary = (translatedSummary || item.summary).replace(/^#{1,6}[ \t]+.*$/gm, "").trim();
  const byline = item.authors.length > 2 ? `${item.authors[0]} et al.` : item.authors.join(", ");
  const deck = [cat === "papers" || cat === "discussions" ? byline : "", summary].filter(Boolean).join(" — ");
  const firstMedia = item.media[0];
  const duration = firstMedia ? formatDuration(firstMedia.durationSeconds) : "";
  const rank = typeof item.trending?.rank === "number" && item.trending.rank > 0 ? item.trending.rank : null;
  const heatCue = item.trending?.heatLabel?.trim() || "";
  const formatCue =
    heatCue ||
    (cat === "papers" && item.pdfUrl
      ? "PDF"
      : cat === "media" && duration
        ? `▶ ${duration}`
        : cat === "discussions"
          ? "Thread"
          : item.readingMinutes
            ? `${item.readingMinutes} min`
            : "");

  return (
    <div
      className={`feed-entry${signal?.signal === "low" ? " is-low-signal" : ""}`}
      data-active={active}
      data-unread={item.state === "unread"}
      data-selected={checked}
      data-magazine={magazine}
      data-category={cat}
    >
      <button
        type="button"
        className="feed-entry-open"
        aria-current={active || undefined}
        onFocus={onFocus}
        onClick={onOpen}
        aria-label={headline}
        title={item.host}
        aria-describedby={`feed-meta-${item.id}`}
      >
        <span className="gx-sr-only" id={`feed-meta-${item.id}`}>
          {item.state === "unread" && "Unread. "}
          {rank !== null && `Rank ${rank}. `}
          {signal?.signal === "high" && `High signal${signal.reason ? `: ${signal.reason}` : ""}. `}
          {signal?.signal === "low" && `Low signal${signal.reason ? `: ${signal.reason}` : ""}. `}
          {FEED_CATEGORIES[cat]}. {streams}. {dateLabel}. {item.bookmarked && "Starred. "}
          {match && `In ${matchLabel(match)}.`}
        </span>
        <span className="feed-meta">
          {item.state === "unread" && <span className="feed-dot" />}
          <span className="feed-cat-tag" data-category={cat}>{FEED_CATEGORIES[cat]}</span>
          <span className="feed-truncate" title={streams}>{streams}</span>
          {published && item.publishedAt ? (
            <time className="feed-entry-date" dateTime={item.publishedAt} title={dateLabel}>{date}</time>
          ) : date ? (
            <span className="feed-entry-date" title={dateLabel} dir="auto">{date}</span>
          ) : (
            <time className="feed-entry-date" dateTime={item.firstSeenAt} title={dateLabel}>Fetched {arrival}</time>
          )}
          {depthLabel(item) && <span className="feed-depth">{depthLabel(item)}</span>}
          {signal?.signal === "high" && (
            <span className="feed-signal-badge" title={signal.reason}>High signal</span>
          )}
          {translation && (
            <span className="feed-depth">{lang === "zh" ? "中" : "EN"} · {READING_MODES[mode].short}</span>
          )}
          {formatCue && <span className="feed-format-cue">{formatCue}</span>}
          {match && (
            <span className="feed-match feed-truncate" title={item.libraryMatches.map(matchLabel).join(" · ")}>
              In {matchLabel(match)}
            </span>
          )}
          {item.bookmarked && <Star size={12} fill="currentColor" className="feed-star" />}
        </span>
        <span className="feed-headline-row">
          {rank !== null && (
            <span className={`feed-rank-pill${rank <= 3 ? " is-top" : ""}`}>#{rank}</span>
          )}
          <span className="feed-headline" lang={translatedTitle ? lang : sourceLang}>
            <bdi>{headline}</bdi>
          </span>
        </span>
        {translatedTitle && mode === "bilingual" && translatedTitle !== item.title && (
          <span className="feed-source-title" dir="auto" lang={sourceLang}>{item.title}</span>
        )}
        {deck && (
          <span className="feed-deck" dir="auto" lang={translatedSummary ? lang : sourceLang}>{deck}</span>
        )}
        {signal && (signal.signal === "high" || signal.signal === "low") && signal.reason && (
          <span className="feed-signal-reason" dir="auto">{signal.reason}</span>
        )}
      </button>
      <label className="feed-select">
        <input
          type="checkbox"
          checked={checked}
          onChange={onToggle}
          aria-label={`Select ${item.title}`}
        />
      </label>
    </div>
  );
}

function KeepSplitButton({
  item,
  bases,
  destination,
  busy,
  importing,
  open,
  onOpenChange,
  onSelectTarget,
  onKeep,
  onOpenMatch,
}: {
  item: FeedItemOut;
  bases: KnowledgeBase[];
  destination: string;
  busy: boolean;
  importing: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSelectTarget: (value: string) => void;
  onKeep: (targetItem: FeedItemOut, targetId: string) => void;
  onOpenMatch: (match: FeedLibraryMatchOut) => void;
}) {
  const wrap = useRef<HTMLDivElement>(null);
  const caret = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const boundItem = useRef(item);
  const matched = inDestination(item, destination) ?? item.libraryMatches[0];
  const targetName = destination ? (bases.find((base) => base.id === destination)?.title ?? "Library") : "Inbox";

  useEffect(() => {
    if (open) {
      boundItem.current = item;
      menuRef.current?.querySelector<HTMLButtonElement>("[role='menuitem']")?.focus();
    }
  }, [open]);
  useEffect(() => {
    if (open && boundItem.current.id !== item.id) onOpenChange(false);
  }, [item.id, open, onOpenChange]);
  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => {
      if (!wrap.current?.contains(event.target as Node)) onOpenChange(false);
    };
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [open, onOpenChange]);

  const onMenuKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    const buttons = [...(menuRef.current?.querySelectorAll<HTMLButtonElement>("[role='menuitem']") ?? [])];
    const currentIdx = buttons.indexOf(document.activeElement as HTMLButtonElement);
    if (event.key === "ArrowDown") {
      event.preventDefault();
      event.stopPropagation();
      buttons[(currentIdx + 1) % Math.max(1, buttons.length)]?.focus();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      event.stopPropagation();
      buttons[(currentIdx - 1 + buttons.length) % Math.max(1, buttons.length)]?.focus();
    } else if (event.key === "Home") {
      event.preventDefault();
      event.stopPropagation();
      buttons[0]?.focus();
    } else if (event.key === "End") {
      event.preventDefault();
      event.stopPropagation();
      buttons[buttons.length - 1]?.focus();
    } else if (event.key === "Tab") {
      onOpenChange(false);
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      onOpenChange(false);
      caret.current?.focus();
    }
  };

  const commitKeep = (to: string) => {
    const targetItem = boundItem.current;
    onOpenChange(false);
    caret.current?.focus();
    onSelectTarget(to);
    onKeep(targetItem, to);
  };

  return (
    <div
      className="feed-keep-split"
      ref={wrap}
      onBlur={(event) => {
        if (open && !wrap.current?.contains(event.relatedTarget as Node | null)) onOpenChange(false);
      }}
    >
      {matched ? (
        <button
          type="button"
          className={quiet + " feed-open"}
          disabled={busy}
          onClick={() => onOpenMatch(matched)}
          title={`Open in ${matchLabel(matched)}`}
        >
          <Check size={13} />
          <span className="feed-truncate">In {matchLabel(matched)} · Open</span>
          <ArrowRight size={13} />
        </button>
      ) : (
        <button
          type="button"
          className={primary + " feed-keep-main"}
          disabled={busy}
          onClick={() => onKeep(item, destination)}
          title={withShortcut(`Keep in ${targetName}`, "feed-import")}
        >
          {importing && <LoaderCircle size={13} className="spin" />}
          <span className="feed-truncate">Keep in {targetName}</span>
        </button>
      )}
      <button
        ref={caret}
        type="button"
        className={(matched ? quiet : primary) + " feed-keep-caret"}
        aria-label="Choose where to keep"
        aria-expanded={open}
        aria-haspopup="menu"
        disabled={busy}
        onClick={() => onOpenChange(!open)}
      >
        <ChevronDown size={13} />
      </button>
      {open && (
        <div
          ref={menuRef}
          className="gx-choice-menu feed-keep-menu"
          role="menu"
          aria-label="Keep destination"
          onKeyDown={onMenuKeyDown}
        >
          <div className="feed-keep-menu-note">Saves a permanent copy out of Feeds</div>
          <button type="button" role="menuitem" onClick={() => commitKeep("")}>
            <span>Inbox</span>
            {inDestination(item, "") && <Check size={13} />}
          </button>
          {bases.map((base) => (
            <button key={base.id} type="button" role="menuitem" onClick={() => commitKeep(base.id)}>
              <span className="feed-keep-base">
                <LibraryGlyph size="xs" base={base} />
                <span className="feed-truncate">{base.title}</span>
              </span>
              {inDestination(item, base.id) && <Check size={13} />}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

const displayModes = Object.keys(READING_MODES) as FeedDisplayMode[];
const defaultPrefs: FeedPreferencesOut = { displayMode: "original", readingLanguage: null, viewMode: "magazine" };

function ReadingControls({
  prefs,
  ready,
  change,
  placement,
}: {
  prefs: FeedPreferencesOut;
  ready: boolean;
  change: (patch: Partial<FeedPreferencesOut>) => void;
  placement: string;
}) {
  const language = prefs.readingLanguage ?? "zh";
  return (
    <div className="feed-reading-controls">
      <div className="gx-tabs" role="group" aria-label={placement + " display mode"}>
        {displayModes.map((displayMode) => (
          <button
            type="button"
            key={displayMode}
            disabled={!ready}
            aria-pressed={prefs.displayMode === displayMode}
            className={prefs.displayMode === displayMode ? "is-active" : ""}
            title={withShortcut(READING_MODES[displayMode].label, "feed-translate")}
            onClick={() => change({ displayMode, readingLanguage: language })}
          >
            {READING_MODES[displayMode].short}
          </button>
        ))}
      </div>
      <button
        type="button"
        className={compact + " feed-target"}
        aria-label="Translation language"
        disabled={!ready}
        title={language === "zh" ? "Translate into English" : "Translate into Chinese"}
        onClick={() => change({ readingLanguage: language === "zh" ? "en" : "zh" })}
      >
        {language === "zh" ? "中" : "EN"}
      </button>
    </div>
  );
}

function LanguageFilter({
  value,
  onChange,
}: {
  value: FeedTargetLanguage | "";
  onChange: (code: FeedTargetLanguage | "") => void;
}) {
  return (
    <div className="feed-language-filter">
      <span className="feed-rail-label">Language</span>
      <div role="group" className="gx-tabs" aria-label="Language filter">
        {(["", "zh", "en"] as const).map((code) => (
          <button
            type="button"
            key={code}
            aria-pressed={value === code}
            className={value === code ? "is-active" : ""}
            onClick={() => onChange(code)}
          >
            {code === "zh" ? "中文" : code === "en" ? "EN" : "All"}
          </button>
        ))}
      </div>
    </div>
  );
}

function useFeedShortcut(id: ShortcutId, fn: () => void, enabled: boolean) {
  const spec = SHORTCUTS.find((shortcut) => shortcut.id === id);
  useShortcut(
    spec ? spec.keys : [],
    (event) => {
      if (!event.repeat || id === "item-next" || id === "item-previous") fn();
    },
    { enabled: enabled && !!spec, allowInInputs: false },
  );
}

function reconcile(page: FeedItemsPageOut, updates: Map<string, FeedItemOut>, remove: boolean) {
  const counts = { ...page.counts, byCategory: { ...page.counts.byCategory } };
  const items: FeedItemOut[] = [];
  for (const item of page.items) {
    const changed = updates.get(item.id);
    if (!changed) {
      items.push(item);
      continue;
    }
    if (item.state === "unread" && changed.state !== "unread") {
      counts.unread = Math.max(0, counts.unread - 1);
      for (const cat of new Set(item.categories.length ? item.categories : [primaryCategory(item)])) {
        counts.byCategory[cat] = Math.max(0, (counts.byCategory[cat] ?? 0) - 1);
      }
    }
    counts.all += Number(changed.state !== "dismissed") - Number(item.state !== "dismissed");
    counts.saved += Number(changed.bookmarked) - Number(item.bookmarked);
    if (!remove) items.push(changed);
  }
  return { ...page, counts, items };
}

function errorMessage(reason: unknown) {
  return reason instanceof Error ? reason.message : "Could not complete the request. Please try again.";
}

/** Derive a single-group OPML filename strictly from the sanitized exported folder attribute. */
export function resolveOpmlFilename(
  content: string,
  options: { groupId?: string | undefined; redactedCount: number },
): string {
  if (!options.groupId || options.redactedCount !== 0 || typeof DOMParser === "undefined") {
    return "gunther-feeds.opml";
  }
  try {
    const doc = new DOMParser().parseFromString(content, "application/xml");
    if (doc.querySelector("parsererror")) return "gunther-feeds.opml";
    const folders = Array.from(doc.querySelectorAll("body > outline")).filter(
      (node) => !node.hasAttribute("xmlUrl"),
    );
    if (folders.length !== 1) return "gunther-feeds.opml";
    const label = (folders[0]!.getAttribute("title") || folders[0]!.getAttribute("text") || "").trim();
    return label ? buildDownloadFilename(label, ".opml") : "gunther-feeds.opml";
  } catch {
    return "gunther-feeds.opml";
  }
}

export function FeedsPage(props: FeedsPageProps) {
  const [stale, setStale] = useState<string | null>(null);
  if (stale === props.workspaceId) {
    return (
      <div className="feed-message" role="alert">
        <h2>The workspace changed</h2>
        <p>Reopen Feeds to read the current workspace.</p>
        <button type="button" className={quiet} onClick={() => { setStale(null); props.onWorkspaceConflict(); }}>
          Reopen Feeds
        </button>
      </div>
    );
  }
  return (
    <FeedDesk
      key={props.workspaceId}
      {...props}
      onWorkspaceConflict={() => {
        setStale(props.workspaceId);
        props.onWorkspaceConflict();
      }}
    />
  );
}

const readerKeyFor = (item: FeedItemOut) => `${item.id}:${item.versionDigest}`;
const canReadFull = (item: FeedItemOut) => !!item.readerCapability && item.readerCapability !== "none";

function useReadingPreferences(
  workspaceId: string,
  notify: FeedsPageProps["onNotify"],
  onConflict: () => void,
) {
  const cached = useMemo(() => readCachedPrefs(workspaceId), [workspaceId]);
  const [prefs, setPrefs] = useState<FeedPreferencesOut>(() => cached ?? defaultPrefs);
  // Keep synchronous cache hydration separate from server hydration so viewMode
  // renders on frame 1 without letting stale cache unlock non-view writes or fetches.
  const [hydrated, setHydrated] = useState(false);
  const revision = useRef(0);
  const conflict = useEffectEvent(onConflict);

  useEffect(() => {
    const request = ++revision.current;
    void feedsApi
      .getPreferences(workspaceId)
      .then((result) => {
        if (request !== revision.current) return;
        const normalized: FeedPreferencesOut = {
          displayMode: result.displayMode ?? "original",
          readingLanguage: result.readingLanguage ?? null,
          viewMode: result.viewMode ?? "magazine",
        };
        setPrefs(normalized);
        setHydrated(true);
        writeCachedPrefs(workspaceId, normalized);
      })
      .catch((reason) => {
        if (request !== revision.current) return;
        if (isFeedWorkspaceConflict(reason)) conflict();
        else setHydrated(true);
      });
    return () => {
      revision.current++;
    };
  }, [workspaceId]);

  function change(patch: Partial<FeedPreferencesOut>) {
    const isViewOnly =
      patch.viewMode !== undefined &&
      patch.displayMode === undefined &&
      patch.readingLanguage === undefined;
    if (!hydrated && !isViewOnly) return;

    const request = ++revision.current;
    const next: FeedPreferencesOut = {
      ...prefs,
      ...patch,
      viewMode: patch.viewMode ?? prefs.viewMode ?? "magazine",
    };
    setPrefs(next);
    writeCachedPrefs(workspaceId, next);
    void feedsApi
      .savePreferences(patch, workspaceId)
      .then((saved) => {
        if (request !== revision.current) return;
        const normalized: FeedPreferencesOut = {
          displayMode: saved.displayMode ?? next.displayMode,
          readingLanguage: saved.readingLanguage ?? null,
          viewMode: saved.viewMode ?? next.viewMode,
        };
        setPrefs(normalized);
        setHydrated(true);
        writeCachedPrefs(workspaceId, normalized);
      })
      .catch((reason) => {
        if (request !== revision.current) return;
        if (isFeedWorkspaceConflict(reason)) onConflict();
        else {
          setHydrated(true);
          notify("Couldn’t save this reading preference. It applies to this visit.");
        }
      });
  }

  return { prefs, ready: hydrated, change };
}

type TranslationStore = Map<string, FeedTranslationOut | null>;

// Match card_source_digest on the server. The item version also covers fields
// outside the title and summary, so it cannot stand in for the card digest.
async function cardDigest({ id, title, summary }: FeedItemOut) {
  const bytes = new TextEncoder().encode(JSON.stringify({ summary, title }));
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  const hex = [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  return [id, hex] as const;
}

function useCardTranslations(
  workspaceId: string,
  page: FeedItemsPageOut | null,
  target: FeedTargetLanguage | null,
  loading: boolean,
  view: object,
  onConflict: () => void,
) {
  const [cards, setCards] = useState<TranslationStore>(new Map());
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  const inFlight = useRef(new Set<string>());
  const generation = useRef(0);
  const conflict = useEffectEvent(onConflict);

  useEffect(() => {
    const pending = inFlight.current;
    setCards(new Map());
    setFailed(false);
    return () => {
      generation.current++;
      pending.clear();
    };
  }, [workspaceId, view, target, retry]);

  useEffect(() => {
    if (!page || !target || loading || !page.hasModel || failed) return;
    const candidates = page.items.filter((item) => {
      const key = readerKeyFor(item);
      return (
        item.confirmedLanguage !== target &&
        item.translation?.targetLanguage !== target &&
        !cards.has(key) &&
        !inFlight.current.has(key)
      );
    });
    if (!candidates.length) return;
    const gen = generation.current;
    // Let quick navigation settle. The cards endpoint accepts at most 40 IDs per call.
    const timer = window.setTimeout(() => {
      const batch = candidates.slice(0, 40);
      const keys = batch.map(readerKeyFor);
      for (const key of keys) inFlight.current.add(key);
      void Promise.all(batch.map(cardDigest))
        .then(async (digests) => {
          if (gen !== generation.current) return;
          const expectedDigests = Object.fromEntries(digests);
          const result = await feedsApi.translateCards(workspaceId, {
            itemIds: batch.map((item) => item.id),
            targetLanguage: target,
            expectedDigests,
          });
          if (gen !== generation.current) return;
          const byId = new Map(result.translations.map((value) => [value.itemId, value]));
          const skipped = new Set(result.skippedIds ?? []);
          setCards((prior) => {
            const next = new Map(prior);
            for (const item of batch) {
              if (skipped.has(item.id)) {
                next.set(readerKeyFor(item), null);
                continue;
              }
              const value = byId.get(item.id);
              const matches =
                value?.scope === "card" &&
                value.targetLanguage === target &&
                (value.sourceDigest == null || value.sourceDigest === expectedDigests[item.id]);
              next.set(readerKeyFor(item), matches ? value : null);
            }
            return next;
          });
        })
        .catch((reason) => {
          if (gen !== generation.current) return;
          if (isFeedWorkspaceConflict(reason)) conflict();
          else setFailed(true);
        })
        .finally(() => {
          if (gen === generation.current) for (const key of keys) inFlight.current.delete(key);
        });
    }, 250);
    return () => window.clearTimeout(timer);
  }, [workspaceId, target, loading, page, cards, failed, retry]);

  function read(item: FeedItemOut) {
    const translation = item.translation?.targetLanguage === target ? item.translation : cards.get(readerKeyFor(item));
    return target && translation?.targetLanguage === target ? translation : null;
  }
  return { read, failed, retry: () => setRetry((count) => count + 1) };
}

function useArticleTranslation(
  workspaceId: string,
  item: FeedItemOut | undefined,
  reader: FeedReaderOut | null,
  target: FeedTargetLanguage | null,
  hasModel: boolean,
  onConflict: () => void,
) {
  const [translations, setTranslations] = useState<TranslationStore>(new Map());
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const conflict = useEffectEvent(onConflict);
  const source = reader ? "reader" : "feed";
  const confirmedLanguage = reader ? reader.confirmedLanguage : item?.confirmedLanguage;
  const enabled = !!target && target !== confirmedLanguage;
  const id = item?.id;
  const expectedVersion = item?.versionDigest;
  const contentDigest = reader?.contentDigest ?? "";
  const key = enabled && item ? JSON.stringify([readerKeyFor(item), source, contentDigest, target]) : "";
  const cached = translations.get(key);
  const found = !!cached || (!hasModel && cached === null);
  useEffect(() => {
    if (!key || !id || !expectedVersion || !target || found) return;
    let stale = false;
    setError("");
    async function translate(itemId: string, targetLanguage: FeedTargetLanguage, version: string) {
      const input = {
        source,
        targetLanguage,
        expectedVersion: version,
        ...(contentDigest && { expectedContentDigest: contentDigest }),
      } as const;
      const result = hasModel
        ? await feedsApi.translateArticle(workspaceId, itemId, input)
        : await feedsApi.getCachedTranslation(workspaceId, itemId, { scope: "article", targetLanguage, source });
      if (stale) return;
      if (
        result.itemId !== itemId ||
        result.targetLanguage !== targetLanguage ||
        result.scope !== "article" ||
        (contentDigest && result.sourceDigest != null && result.sourceDigest !== contentDigest)
      ) {
        setError("Translation doesn’t match this article.");
        return;
      }
      setTranslations((prior) => new Map(prior).set(key, result));
    }
    void translate(id, target, expectedVersion).catch((reason) => {
      if (stale) return;
      if (isFeedWorkspaceConflict(reason)) return conflict();
      if (hasModel) setError(errorMessage(reason));
      else setTranslations((prior) => new Map(prior).set(key, null));
    });
    return () => {
      stale = true;
    };
  }, [workspaceId, key, id, expectedVersion, contentDigest, target, source, found, hasModel, retry]);
  return {
    translation: cached ?? null,
    loading: !!key && !found && !error && hasModel,
    error: key && !found ? error : "",
    retry: () => setRetry((count) => count + 1),
  };
}

function FeedDesk({
  workspaceId,
  onWorkspaceConflict,
  bases,
  onOpenBase,
  onOpenItem,
  onAskFromFeeds,
  onUnreadChange,
  onNotify,
  onOpenSearchSettings,
  onOpenFeedsSettings,
}: FeedsPageProps) {
  const desk = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const reader = useRef<HTMLDivElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const moreMenuRef = useRef<HTMLDivElement>(null);
  const morePanelRef = useRef<HTMLDivElement>(null);
  const moreTriggerRef = useRef<HTMLButtonElement>(null);
  const savedScrollTop = useRef(0);
  const bgRefreshRev = useRef(0);
  const visitRef = useRef(0);
  const mountedRef = useRef(true);
  const workspaceRef = useRef(workspaceId);
  workspaceRef.current = workspaceId;
  const lastSourcesTriggerSelector = useRef<string | null>(null);
  const restoreSourcesFocus = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      visitRef.current++;
    };
  }, [workspaceId]);

  const [compactWidth, setCompactWidth] = useState(() => window.innerWidth < 1040);
  const [narrow, setNarrow] = useState(() => window.innerWidth < 820);
  const [offline, setOffline] = useState(() => typeof navigator !== "undefined" && navigator.onLine === false);
  const [focusMode, setFocusMode] = useState(false);
  const [fontScale, setFontScale] = useState<FontScale>("md");
  const [reading, setReading] = useState(false);
  const [keepMenuOpen, setKeepMenuOpen] = useState(false);
  const [moreOpen, setMoreOpen] = useState(false);
  const [collapsedGroups, setCollapsedGroups] = useState<Set<string>>(() => readCollapsedGroups(workspaceId));
  const [ungroupedExpanded, setUngroupedExpanded] = useState(true);
  const viewGen = useRef(0);
  const [now, setNow] = useState(() => new Date());

  const [surface, setSurface] = useState<"desk" | "sources">("desk");
  const [sourcesTab, setSourcesTab] = useState<"manage" | "add">("manage");
  const [sourcesEditId, setSourcesEditId] = useState<string | null>(null);
  const [sourcesGroupId, setSourcesGroupId] = useState<string | null>(null);
  const [sourcesAddIntent, setSourcesAddIntent] = useState<AddIntent>("directory");

  const [tab, setTab] = useState<Tab>("unread");
  const [category, setCategory] = useState<FeedCategory | "">("");
  const [activeGroupId, setActiveGroupId] = useState("");
  const [filter, setFilter] = useState("");
  const [query, setQuery] = useState("");
  const [streams, setStreams] = useState<FeedSubscriptionOut[]>([]);
  const [groups, setGroups] = useState<FeedGroupOut[]>([]);
  const [page, setPage] = useState<FeedItemsPageOut | null>(null);
  const [globalCounts, setGlobalCounts] = useState<FeedItemsPageOut["counts"] | null>(null);
  const [unread, setUnread] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [version, setVersion] = useState(0);
  const loadedVersion = useRef(-1);
  const publishOnLoad = useRef(false);
  const [revision, setRevision] = useState(0);
  const publishedRevision = useRef(0);
  const emitting = useRef(false);
  const [newArrivals, setNewArrivals] = useState(0);
  const [arrivalsByStream, setArrivalsByStream] = useState<Record<string, number>>({});
  const [needsReconcile, setNeedsReconcile] = useState(false);
  const readingIds = useRef(new Set<string>());
  const pendingWrites = useRef(0);
  const deferredMetaRefresh = useRef(false);
  const loadGen = useRef(0);
  const activeIdRef = useRef("");
  const [pending, setPending] = useState("");
  const writing = useRef(false);
  const [activeId, setActiveId] = useState("");
  activeIdRef.current = activeId;
  const [target, setTarget] = useState<{ itemId: string; value: string } | null>(null);
  const [selectedIds, setSelectedIds] = useState(new Set<string>());
  const [batchTarget, setBatchTarget] = useState<string | null>(null);
  const [readerCache, setReaderCache] = useState<Record<string, FeedReaderOut>>({});
  const [readerErrors, setReaderErrors] = useState<Record<string, string>>({});
  const [hiddenReaderKeys, setHiddenReaderKeys] = useState(new Set<string>());
  const [loadingReaderKey, setLoadingReaderKey] = useState<string | null>(null);
  const readerReq = useRef(0);
  const [briefByScope, setBriefByScope] = useState<Record<string, FeedGroupBriefOut>>({});
  const [briefExpandedScope, setBriefExpandedScope] = useState<string | null>(null);
  const [briefLoadingScope, setBriefLoadingScope] = useState<string | null>(null);
  const [briefError, setBriefError] = useState<{ scope: string; message: string; needsModel: boolean } | null>(null);
  const briefReq = useRef(0);
  const briefPostReq = useRef(0);
  const [signalScores, setSignalScores] = useState<Record<string, Record<string, FeedItemSignalOut>>>({});
  const [signalFilter, setSignalFilter] = useState<"all" | "high">("all");
  const [scoringGroup, setScoringGroup] = useState(false);
  const triageReq = useRef(0);
  const triagePostReq = useRef(0);
  const batchBarRef = useRef<HTMLDivElement>(null);
  const prevBatchTarget = useRef<string | null>(null);
  const refocus = useRef(false);
  const [controlFocused, setControlFocused] = useState(false);

  const { prefs, ready: prefsReady, change } = useReadingPreferences(workspaceId, onNotify, onWorkspaceConflict);
  const viewMode: FeedViewMode = prefs.viewMode ?? "magazine";

  const [language, setLanguage] = useState<FeedTargetLanguage | "">("");
  const targetLanguage = prefs.displayMode === "original" ? null : prefs.readingLanguage ?? "zh";
  const lang = prefs.readingLanguage ?? "zh";

  const activeGroup = useMemo(
    () => (activeGroupId ? groups.find((g) => g.id === activeGroupId) ?? null : null),
    [groups, activeGroupId],
  );
  const activeGroupName = activeGroup?.name ?? "";
  const activeGroupFocus = activeGroup && !filter ? activeGroup.focus?.trim() || "" : "";
  const signalKey = activeGroup && activeGroupFocus ? `${activeGroup.id}:${lang}:${activeGroupName}:${activeGroupFocus}` : "";
  const items = page?.items ?? [];
  const activeSignalMap = signalKey ? (signalScores[signalKey] ?? EMPTY_SIGNALS) : EMPTY_SIGNALS;
  const scoredCount = Object.keys(activeSignalMap).length;
  const effectiveSignalFilter: "all" | "high" = activeGroupFocus && scoredCount > 0 ? signalFilter : "all";
  const displayedItems = useMemo(() => {
    if (effectiveSignalFilter === "high") {
      return items.filter((item) => activeSignalMap[item.id]?.signal === "high");
    }
    return items;
  }, [items, effectiveSignalFilter, activeSignalMap]);
  const highSignalCount = items.filter((item) => activeSignalMap[item.id]?.signal === "high").length;

  useEffect(() => {
    if (!activeGroupFocus || scoredCount === 0) setSignalFilter("all");
  }, [activeGroupFocus, scoredCount, signalKey]);

  const rawIndex = displayedItems.findIndex((item) => item.id === activeId);
  const index = rawIndex >= 0 ? rawIndex : 0;
  const current = displayedItems[index];
  const selected = displayedItems.filter((item) => selectedIds.has(item.id));
  const visibleUnread = displayedItems.filter((item) => item.state === "unread");
  const isSplit = !narrow && viewMode === "split" && !focusMode;
  const showingReader = !!current && (isSplit || reading || focusMode);
  const busy = !!pending || loading;
  const invalidate = useEffectEvent(onWorkspaceConflict);
  const params = useMemo(
    () => ({
      tab,
      ...(language && { language }),
      ...(category && { category }),
      ...(activeGroupId && !filter && { groupId: activeGroupId }),
      ...(filter && { subscriptionId: filter }),
      ...(query.trim() && { q: query.trim() }),
    }),
    [tab, category, activeGroupId, filter, query, language],
  );
  // Hydrate cached cards on real list requests. Switching reading modes must retain
  // the open article, which may have already left the server's unread result set.
  const listParams = useEffectEvent(() => (targetLanguage ? { ...params, targetLanguage } : params));

  useLayoutEffect(() => {
    const root = desk.current;
    if (!root) return;
    const resize = () => {
      const width = root.clientWidth || window.innerWidth;
      setCompactWidth(width < 1040);
      setNarrow(width < 820);
    };
    resize();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(resize);
    observer?.observe(root);
    window.addEventListener("resize", resize);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", resize);
    };
  }, [surface]);

  useEffect(() => {
    const onOnline = () => setOffline(false);
    const onOffline = () => setOffline(true);
    window.addEventListener("online", onOnline);
    window.addEventListener("offline", onOffline);
    return () => {
      window.removeEventListener("online", onOnline);
      window.removeEventListener("offline", onOffline);
    };
  }, []);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 60_000);
    return () => window.clearInterval(timer);
  }, []);
  useEffect(() => {
    if (!moreOpen) return;
    morePanelRef.current?.querySelector<HTMLButtonElement>("[role^='menuitem']")?.focus();
    const outside = (event: PointerEvent) => {
      if (!moreMenuRef.current?.contains(event.target as Node)) setMoreOpen(false);
    };
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [moreOpen]);
  useEffect(() => {
    if (!showingReader) {
      setKeepMenuOpen(false);
      setMoreOpen(false);
    }
  }, [showingReader]);
  useEffect(() => {
    const focus = () => {
      const element = document.activeElement;
      setControlFocused(
        !!element?.matches(
          "button:not(.feed-entry-open), summary, input, select, textarea, a, [role=listbox], [contenteditable]",
        ),
      );
    };
    focus();
    document.addEventListener("focusin", focus);
    return () => document.removeEventListener("focusin", focus);
  }, []);
  useEffect(() => {
    if (unread === null) return;
    onUnreadChange?.(unread);
    if (publishedRevision.current === revision) return;
    publishedRevision.current = revision;
    emitting.current = true;
    announceFeeds(unread, { workspaceId, newUnread: 0 });
    emitting.current = false;
  }, [unread, onUnreadChange, revision, workspaceId]);

  const fetchMetadata = async () => {
    const [subs, grps, totals] = await Promise.all([
      feedsApi.listSubscriptions(workspaceId),
      feedsApi.listGroups(workspaceId),
      feedsApi.listItems(workspaceId, { limit: 1 }),
    ]);
    return { subs, grps, totals };
  };

  // Only genuine new arrivals (newUnread > 0) for this workspace raise the calm arrival pill.
  // 304 / failed background polls silently refresh stream metadata (heartbeat, retry windows, errors)
  // without replacing the current article or flashing an arrival pill.
  useEffect(() => {
    const updated = (event: Event) => {
      if (emitting.current) return;
      const detail = (
        event as CustomEvent<{
          workspaceId?: string;
          unread?: number;
          newUnread?: number;
          refreshed?: boolean;
          arrivals?: Record<string, number>;
        }>
      ).detail;
      if (detail?.workspaceId && detail.workspaceId !== workspaceId) return;
      if (typeof detail?.unread === "number") {
        setUnread(detail.unread);
        setGlobalCounts((prev) => (prev ? { ...prev, unread: detail.unread! } : prev));
      }
      if (detail?.refreshed) {
        if (pendingWrites.current > 0 || writing.current) {
          deferredMetaRefresh.current = true;
        } else {
          const rev = ++bgRefreshRev.current;
          void fetchMetadata()
            .then(({ subs, grps, totals }) => {
              if (rev !== bgRefreshRev.current || pendingWrites.current > 0 || writing.current) return;
              setStreams(subs);
              setGroups(grps);
              setGlobalCounts(totals.counts);
              setUnread(totals.counts.unread);
              setNow(new Date());
            })
            .catch(() => undefined);
        }
      }
      if (detail?.arrivals && Object.keys(detail.arrivals).length > 0) {
        setArrivalsByStream((prior) => {
          const next = { ...prior };
          for (const [id, count] of Object.entries(detail.arrivals!)) {
            if (count > 0) next[id] = (next[id] ?? 0) + count;
          }
          return next;
        });
      } else if (typeof detail?.newUnread === "number" && detail.newUnread > 0) {
        setNewArrivals((prior) => prior + detail.newUnread!);
      }
    };
    window.addEventListener("gunther:feeds-updated", updated);
    return () => window.removeEventListener("gunther:feeds-updated", updated);
  }, [workspaceId]);

  const groupById = useMemo(() => new Map(groups.map((g) => [g.id, g])), [groups]);
  const streamById = useMemo(() => new Map(streams.map((s) => [s.id, s])), [streams]);

  const scopedStreams = useMemo(() => {
    if (filter) return streams.filter((s) => s.id === filter);
    if (activeGroupId) return streams.filter((s) => s.groupId === activeGroupId);
    if (category) return streams.filter((s) => (s.category ?? "articles") === category);
    return streams;
  }, [streams, filter, activeGroupId, category]);

  const scopedIds = useMemo(() => new Set(scopedStreams.map((s) => s.id)), [scopedStreams]);
  const streamArrivalEntries = Object.entries(arrivalsByStream);
  const visibleArrivals =
    streamArrivalEntries.length > 0
      ? streamArrivalEntries.reduce((sum, [id, count]) => sum + (scopedIds.has(id) ? count : 0), 0)
      : newArrivals;
  const clearScopedArrivals = useEffectEvent(() => {
    if (Object.keys(arrivalsByStream).length > 0) {
      setArrivalsByStream((prior) => {
        const next: Record<string, number> = {};
        for (const [id, count] of Object.entries(prior)) {
          if (!scopedIds.has(id)) next[id] = count;
        }
        return next;
      });
    } else {
      setNewArrivals(0);
    }
  });

  const canAutoShow = tab === "unread" && !query.trim() && !language;
  useEffect(() => {
    if (busy || (!needsReconcile && (!canAutoShow || !visibleArrivals || current))) return;
    setNeedsReconcile(false);
    if (canAutoShow) clearScopedArrivals();
    setVersion((value) => value + 1);
  }, [busy, needsReconcile, canAutoShow, visibleArrivals, current]);

  useEffect(() => {
    if (!prefsReady) return;
    let stale = false;
    const refreshMeta = loadedVersion.current !== version;
    const scoped = !!(params.subscriptionId || params.groupId || params.category || params.q || params.language);
    setLoading(true);
    setError("");
    const load = async () => {
      try {
        const [result, subscriptions, groupList, totals] = await Promise.all([
          feedsApi.listItems(workspaceId, listParams()),
          refreshMeta ? feedsApi.listSubscriptions(workspaceId) : null,
          refreshMeta ? feedsApi.listGroups(workspaceId) : null,
          refreshMeta && scoped ? feedsApi.listItems(workspaceId, { limit: 1 }) : null,
        ]);
        if (stale) return;
        loadedVersion.current = version;
        if (subscriptions) setStreams(subscriptions);
        if (groupList) {
          setGroups(groupList);
          if (activeGroupId && !groupList.some((g) => g.id === activeGroupId)) {
            setActiveGroupId("");
          }
        }
        bgRefreshRev.current++;
        if (!scoped || totals) {
          const fresh = (totals ?? result).counts;
          setGlobalCounts(fresh);
          setUnread(fresh.unread);
          if (refreshMeta && publishOnLoad.current) {
            publishOnLoad.current = false;
            emitting.current = true;
            announceFeeds(fresh.unread, { workspaceId, newUnread: 0 });
            emitting.current = false;
          }
        } else {
          setGlobalCounts((prev) => (prev ? { ...prev, byCategory: result.counts.byCategory } : null));
        }
        loadGen.current++;
        if (params.tab === "unread" && !params.q) clearScopedArrivals();
        setPage(result);
        const liveKeys = new Set(result.items.map((item) => `${item.id}:${item.versionDigest}`));
        setReaderCache((cache) => {
          const kept: Record<string, FeedReaderOut> = {};
          let changed = false;
          for (const [key, val] of Object.entries(cache)) {
            if (liveKeys.has(key)) kept[key] = val;
            else changed = true;
          }
          return changed ? kept : cache;
        });
        setReaderErrors((errs) => {
          const kept: Record<string, string> = {};
          let changed = false;
          for (const [key, val] of Object.entries(errs)) {
            if (liveKeys.has(key)) kept[key] = val;
            else changed = true;
          }
          return changed ? kept : errs;
        });
        setSelectedIds(new Set());
        setBatchTarget(null);
        setActiveId((id) => (result.items.some((item) => item.id === id) ? id : ""));
        if (!result.items.length) {
          setReading(false);
          setFocusMode(false);
        }
      } catch (reason) {
        if (stale) return;
        if (isFeedWorkspaceConflict(reason)) return invalidate();
        setError(errorMessage(reason));
      } finally {
        if (!stale) setLoading(false);
      }
    };
    const timer = params.q && !refreshMeta ? window.setTimeout(load, 180) : undefined;
    if (timer === undefined) void load();
    return () => {
      stale = true;
      window.clearTimeout(timer);
    };
  }, [params, version, workspaceId, prefsReady]);

  const reload = (clearArrivals = true) => {
    if (clearArrivals) {
      setNewArrivals(0);
      setArrivalsByStream({});
    }
    setVersion((value) => value + 1);
  };
  const reloadAfterWrite = () => {
    publishOnLoad.current = true;
    reload();
  };

  const changeView = (
    nextTab: Tab,
    nextCategory: FeedCategory | "",
    nextFilter: string,
    text: string,
    nextLanguage = language,
    nextGroupId = activeGroupId,
  ) => {
    if (
      nextTab === tab &&
      nextCategory === category &&
      nextFilter === filter &&
      text === query &&
      nextLanguage === language &&
      nextGroupId === activeGroupId
    ) {
      return;
    }
    const onlyQuery =
      nextTab === tab &&
      nextCategory === category &&
      nextFilter === filter &&
      nextLanguage === language &&
      nextGroupId === activeGroupId;
    viewGen.current++;
    setKeepMenuOpen(false);
    setMoreOpen(false);
    setTab(nextTab);
    setCategory(nextCategory);
    setActiveGroupId(nextGroupId);
    setFilter(nextFilter);
    setQuery(text);
    setLanguage(nextLanguage);
    if (!onlyQuery) setPage(null);
    setActiveId("");
    setReading(false);
    setFocusMode(false);
    setSelectedIds(new Set());
    setBatchTarget(null);
    setTarget(null);
    if (nextGroupId !== activeGroupId || nextFilter !== filter) setSignalFilter("all");
    savedScrollTop.current = 0;
    if (list.current) list.current.scrollTop = 0;
  };

  const saveListScroll = () => {
    if (list.current) savedScrollTop.current = list.current.scrollTop;
  };

  const openSources = (opts: {
    tab?: "manage" | "add";
    editId?: string | null;
    groupId?: string | null;
    intent?: AddIntent;
  } = {}) => {
    const activeEl = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const triggerKey = activeEl?.getAttribute("data-sources-trigger");
    lastSourcesTriggerSelector.current = triggerKey ? `[data-sources-trigger="${triggerKey}"]` : null;
    saveListScroll();
    setKeepMenuOpen(false);
    setMoreOpen(false);
    setSourcesTab(opts.tab ?? "manage");
    setSourcesEditId(opts.editId ?? null);
    setSourcesGroupId(opts.groupId ?? null);
    setSourcesAddIntent(opts.intent ?? "directory");
    setSurface("sources");
  };

  const closeSources = () => {
    restoreSourcesFocus.current = true;
    setSurface("desk");
  };

  const chooseStream = (streamId: string) => {
    const nextId = streamId === filter ? "" : streamId;
    const chosen = nextId ? streamById.get(nextId) : undefined;
    const nextCategory = category && chosen && (chosen.category ?? "articles") !== category ? "" : category;
    const nextGroupId = chosen ? chosen.groupId ?? "" : activeGroupId;
    changeView(tab, nextCategory, nextId, query, language, nextGroupId);
  };

  const chooseGroup = (groupId: string) => {
    const nextGroupId = groupId === activeGroupId && !filter ? "" : groupId;
    const memberHasCat =
      !category ||
      !nextGroupId ||
      streams.some((s) => s.groupId === nextGroupId && (s.category ?? "articles") === category);
    changeView(tab, memberHasCat ? category : "", "", query, language, nextGroupId);
  };

  const toggleGroupCollapsed = (groupId: string) => {
    setCollapsedGroups((prior) => {
      const next = new Set(prior);
      if (next.has(groupId)) next.delete(groupId);
      else next.add(groupId);
      writeCollapsedGroups(workspaceId, next);
      return next;
    });
  };

  const filterLanguages = (
    <LanguageFilter value={language} onChange={(code) => changeView(tab, category, filter, query, code)} />
  );
  const cardTranslations = useCardTranslations(workspaceId, page, targetLanguage, loading, params, onWorkspaceConflict);
  const mode = prefs.displayMode;
  const showOriginal = () => change({ displayMode: "original" });

  const run = async (label: string, task: () => Promise<void>) => {
    if (writing.current) return false;
    writing.current = true;
    setPending(label);
    try {
      await task();
      return true;
    } catch (reason) {
      if (!mountedRef.current) return false;
      if (isFeedWorkspaceConflict(reason)) onWorkspaceConflict();
      else onNotify(errorMessage(reason));
      return false;
    } finally {
      writing.current = false;
      if (mountedRef.current) setPending("");
    }
  };

  const refresh = (id?: string, groupId?: string) =>
    void run("refresh", async () => {
      const opts = !id && (groupId || category)
        ? { ...(groupId && { groupId }), ...(category && !groupId && { category }) }
        : undefined;
      const result = await feedsApi.refresh(workspaceId, id, opts);
      const refreshedIds = new Set(result.results.map((r) => r.subscriptionId));
      if (refreshedIds.size > 0) {
        setArrivalsByStream((prior) => {
          const next: Record<string, number> = {};
          for (const [sid, count] of Object.entries(prior)) {
            if (!refreshedIds.has(sid)) next[sid] = count;
          }
          return next;
        });
      }
      publishOnLoad.current = true;
      reload(!id && !category && !groupId);
      setNow(new Date());
      const publisherWaiting = result.results.find(
        (stream) => stream.status === "waiting" && stream.retryKind === "publisher",
      );
      const legacyWaiting = result.results.find(
        (stream) => stream.status === "waiting" && stream.retryKind == null,
      );
      if (result.failed) {
        const failed = result.results.find((stream) => stream.status === "error");
        onNotify(failed?.error || "Some streams couldn’t refresh. Earlier entries are still available.");
      } else if (publisherWaiting && !result.newUnread && !result.added) {
        const until = publisherWaiting.retryAfter ? clock.format(Date.parse(publisherWaiting.retryAfter)) : "";
        onNotify(until ? `Publisher retry window until ${until}.` : "Publisher retry window active.");
      } else if (legacyWaiting && !result.newUnread && !result.added) {
        const until = legacyWaiting.retryAfter ? clock.format(Date.parse(legacyWaiting.retryAfter)) : "";
        onNotify(until ? `Waiting until ${until}.` : "Waiting before the next refresh.");
      } else {
        const arrivals = result.newUnread ?? result.added;
        onNotify(arrivals ? `${arrivals} new ${arrivals === 1 ? "entry" : "entries"}.` : "Streams are up to date.");
      }
    });

  const positionRow = (at: number) => {
    const button = list.current?.querySelectorAll<HTMLButtonElement>(".feed-entry-open")[at];
    button?.focus({ preventScroll: true });
    button?.scrollIntoView({ block: "nearest" });
  };
  const columnVisible = surface === "desk" && (!showingReader || isSplit);
  useLayoutEffect(() => {
    if (columnVisible && list.current && savedScrollTop.current > 0) {
      list.current.scrollTop = savedScrollTop.current;
      savedScrollTop.current = 0;
    }
    if (restoreSourcesFocus.current && surface === "desk") {
      restoreSourcesFocus.current = false;
      const selector = lastSourcesTriggerSelector.current;
      lastSourcesTriggerSelector.current = null;
      const trigger = selector ? desk.current?.querySelector<HTMLElement>(selector) : null;
      if (showingReader && !isSplit && reader.current) reader.current.focus({ preventScroll: true });
      else if (trigger) trigger.focus({ preventScroll: true });
      else if (current) positionRow(index);
      else desk.current?.focus({ preventScroll: true });
    }
    if (refocus.current && surface === "desk") {
      refocus.current = false;
      if (!current) {
        const fallback = desk.current?.querySelector<HTMLElement>(".feed-message button");
        (fallback ?? desk.current)?.focus({ preventScroll: true });
      } else if (showingReader && !isSplit) reader.current?.focus({ preventScroll: true });
      else positionRow(index);
    }
  }, [page, index, columnVisible, showingReader, isSplit, surface]);
  useLayoutEffect(() => {
    if (prevBatchTarget.current !== null && batchTarget === null) {
      batchBarRef.current?.querySelector<HTMLButtonElement>("button")?.focus();
    }
    prevBatchTarget.current = batchTarget;
  }, [batchTarget]);
  useLayoutEffect(() => {
    if (reader.current) reader.current.scrollTop = 0;
  }, [current?.id]);
  useLayoutEffect(() => {
    if (showingReader && !isSplit && reader.current && surface === "desk") {
      reader.current.focus({ preventScroll: true });
    }
  }, [current?.id, showingReader, isSplit, surface]);

  const exitFocus = () => {
    if (!reading || viewMode === "split") refocus.current = true;
    setFocusMode(false);
  };
  const back = () => {
    if (focusMode) return exitFocus();
    refocus.current = true;
    setReading(false);
  };
  const switchViewMode = (next: FeedViewMode) => {
    if (next === viewMode) return;
    saveListScroll();
    setKeepMenuOpen(false);
    setMoreOpen(false);
    setFocusMode(false);
    setReading(false);
    change({ viewMode: next });
  };
  const more = (advance = false) => {
    const cursor = page?.nextCursor;
    if (!cursor || busy) return;
    const gen = viewGen.current;
    void run("more", async () => {
      const next = await feedsApi.listItems(workspaceId, {
        ...params,
        ...(targetLanguage && { targetLanguage }),
        cursor,
      });
      if (gen !== viewGen.current) return;
      const known = new Set(items.map((item) => item.id));
      const added = next.items.filter((item) => !known.has(item.id));
      setPage((prior) => prior && { ...prior, nextCursor: next.nextCursor, items: [...prior.items, ...added] });
      if ((advance || !current) && added[0]) {
        refocus.current = true;
        setActiveId(added[0].id);
      }
    });
  };
  const move = (step: number) => {
    const next = displayedItems[index + step];
    if (!next) {
      if (step > 0) more(true);
      return;
    }
    setActiveId(next.id);
    if (showingReader) autoRead(next);
    if (!showingReader || isSplit) positionRow(index + step);
  };
  const toggleSelection = (id: string) => {
    const next = new Set(selectedIds);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setSelectedIds(next);
    setBatchTarget(null);
  };
  const clear = () => {
    setSelectedIds(new Set());
    setBatchTarget(null);
    if (!showingReader || isSplit) positionRow(index);
  };

  // Precedence: per-item user pick -> in-scope stream.knowledgeBaseId -> in-scope group.knowledgeBaseId -> Inbox ("")
  const destinationFor = (item: FeedItemOut) => {
    if (target?.itemId === item.id) return target.value;
    const validBase = (id: string | null | undefined) =>
      id && bases.some((base) => base.id === id) ? id : null;
    if (filter) {
      const scopedSource = item.sources.find((entry) => entry.subscriptionId === filter);
      const streamKb = validBase(scopedSource?.knowledgeBaseId);
      if (streamKb) return streamKb;
      const gid = streamById.get(filter)?.groupId;
      return (gid && validBase(groupById.get(gid)?.knowledgeBaseId)) || "";
    }
    if (activeGroupId) {
      const inGroup = item.sources.filter((entry) => streamById.get(entry.subscriptionId)?.groupId === activeGroupId);
      const groupStreamKb = validBase(inGroup.find((entry) => validBase(entry.knowledgeBaseId))?.knowledgeBaseId);
      if (groupStreamKb) return groupStreamKb;
      return validBase(groupById.get(activeGroupId)?.knowledgeBaseId) || "";
    }
    const streamKb = validBase(item.sources.find((entry) => validBase(entry.knowledgeBaseId))?.knowledgeBaseId);
    if (streamKb) return streamKb;
    for (const src of item.sources) {
      const gid = streamById.get(src.subscriptionId)?.groupId;
      const groupKb = gid ? validBase(groupById.get(gid)?.knowledgeBaseId) : null;
      if (groupKb) return groupKb;
    }
    return "";
  };
  const destination = current ? destinationFor(current) : "";
  const firstDestination = selected[0] ? destinationFor(selected[0]) : "";
  const commonDestination = selected.every((item) => destinationFor(item) === firstDestination) ? firstDestination : "";
  const original = current && safeExternalUrl(current.url);

  const opened = useRef(new Set<string>());
  const loadFullArticle = (item = current, subscriptionId?: string, isRetry = false) => {
    if (!item || !canReadFull(item)) return;
    const key = readerKeyFor(item);
    if (!isRetry && readerCache[key]) {
      if (subscriptionId) return;
      setHiddenReaderKeys((prev) => {
        const next = new Set(prev);
        if (next.has(key)) next.delete(key);
        else next.add(key);
        return next;
      });
      return;
    }
    if (loadingReaderKey === key) return;
    const req = ++readerReq.current;
    setLoadingReaderKey(key);
    const gen = viewGen.current;
    const request = subscriptionId
      ? feedsApi.loadReader(workspaceId, item.id, item.versionDigest, { mode: "on_open", subscriptionId })
      : feedsApi.loadReader(workspaceId, item.id, item.versionDigest);
    if (subscriptionId) opened.current.add(key);
    void request
      .then((data) => {
        if (!mountedRef.current || req !== readerReq.current || gen !== viewGen.current || data.itemId !== item.id) return;
        setReaderCache((cache) => ({ ...cache, [key]: data }));
        setReaderErrors((prev) => {
          if (!(key in prev)) return prev;
          const next = { ...prev };
          delete next[key];
          return next;
        });
        setHiddenReaderKeys((prev) => {
          if (!prev.has(key)) return prev;
          const next = new Set(prev);
          next.delete(key);
          return next;
        });
      })
      .catch((reason) => {
        if (!mountedRef.current || req !== readerReq.current) return;
        if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
        const message = errorMessage(reason);
        setReaderErrors((prev) => ({ ...prev, [key]: message }));
      })
      .finally(() => {
        if (mountedRef.current && req === readerReq.current) setLoadingReaderKey(null);
      });
  };

  const flushDeferredMeta = () => {
    if (!deferredMetaRefresh.current || pendingWrites.current > 0 || writing.current) return;
    deferredMetaRefresh.current = false;
    const rev = ++bgRefreshRev.current;
    void fetchMetadata()
      .then(({ subs, grps, totals }) => {
        if (rev !== bgRefreshRev.current) return;
        setStreams(subs);
        setGroups(grps);
        setGlobalCounts(totals.counts);
        setUnread(totals.counts.unread);
        setNow(new Date());
      })
      .catch(() => undefined);
  };

  const apply = (changed: FeedItemOut[], { remove = false, clearCompleted = false, optimistic = false } = {}) => {
    if (!page || !changed.length) return;
    bgRefreshRev.current++;
    const updates = new Map(changed.map((item) => [item.id, item]));
    const next = reconcile(page, updates, remove);
    const read = visibleUnread.filter((item) => updates.has(item.id) && updates.get(item.id)?.state !== "unread");
    if (read.length) {
      setUnread((value) => (value === null ? null : Math.max(0, value - read.length)));
      setGlobalCounts((prev) => {
        if (!prev) return prev;
        const byCat = { ...prev.byCategory };
        for (const item of read) {
          for (const cat of new Set(item.categories.length ? item.categories : [primaryCategory(item)])) {
            byCat[cat] = Math.max(0, (byCat[cat] ?? 0) - 1);
          }
        }
        return { ...prev, unread: Math.max(0, prev.unread - read.length), byCategory: byCat };
      });
      const streamDecrements = new Map<string, number>();
      const groupDecrements = new Map<string, number>();
      for (const item of read) {
        const touchedGroups = new Set<string>();
        for (const id of item.subscriptionIds) {
          streamDecrements.set(id, (streamDecrements.get(id) ?? 0) + 1);
          const gid = streamById.get(id)?.groupId;
          if (gid) touchedGroups.add(gid);
        }
        for (const gid of touchedGroups) {
          groupDecrements.set(gid, (groupDecrements.get(gid) ?? 0) + 1);
        }
      }
      setStreams((all) =>
        all.map((stream) => ({
          ...stream,
          unreadCount: Math.max(0, stream.unreadCount - (streamDecrements.get(stream.id) ?? 0)),
        })),
      );
      setGroups((all) =>
        all.map((grp) => ({
          ...grp,
          unreadCount: Math.max(0, grp.unreadCount - (groupDecrements.get(grp.id) ?? 0)),
        })),
      );
    }
    if (remove || clearCompleted) {
      setSelectedIds((ids) => new Set([...ids].filter((id) => !updates.has(id))));
      setBatchTarget(null);
    }
    const latestActiveId = activeIdRef.current;
    if (remove && latestActiveId && updates.has(latestActiveId)) {
      const latestIdx = Math.max(0, displayedItems.findIndex((item) => item.id === latestActiveId));
      const remaining = displayedItems.filter((item) => !updates.has(item.id));
      const nextItem = displayedItems.slice(latestIdx + 1).find((item) => !updates.has(item.id)) ?? remaining.at(-1);
      setActiveId(nextItem?.id ?? "");
      if (!nextItem) {
        setReading(false);
        setFocusMode(false);
      }
      refocus.current = true;
    }
    setPage(next);
    if (!optimistic) setRevision((value) => value + 1);
    if (!optimistic && !next.items.length && next.nextCursor) reload();
  };

  const triage = (rows: FeedItemOut[], state: "read" | "dismissed", bulk = false) => {
    if (!rows.length || busy) return;
    const itemIds = rows.map((item) => item.id);
    const changed = rows.map((item) => ({ ...item, state }));
    const gen = viewGen.current;
    if (bulk && state === "read") {
      void run("triage", async () => {
        const { updated } = await feedsApi.updateItemState(workspaceId, { itemIds, state });
        if (gen !== viewGen.current) return reloadAfterWrite();
        if (updated !== rows.length) return reloadAfterWrite();
        apply(changed, { remove: tab === "unread", clearCompleted: true });
      });
      return;
    }

    // Starred items remain visible in the Starred tab even when dismissed (matching backend query).
    const remove = state === "dismissed" && !(tab === "saved" && rows.every((item) => item.bookmarked));
    if (state === "dismissed") {
      evictBriefsForItems(rows.filter((item) => !item.bookmarked).map((item) => item.id));
    }
    const startLoadGen = loadGen.current;
    pendingWrites.current++;
    bgRefreshRev.current++;
    for (const id of itemIds) {
      if (state === "dismissed") readingIds.current.delete(id);
      else readingIds.current.add(id);
    }
    apply(changed, { optimistic: true, remove, clearCompleted: bulk });
    const superseded = () => state !== "dismissed" && !readingIds.current.has(itemIds[0]!);
    void feedsApi
      .updateItemState(workspaceId, { itemIds, state })
      .then(({ updated }) => {
        if (superseded()) return;
        if (
          loadGen.current !== startLoadGen ||
          gen !== viewGen.current ||
          updated !== rows.length ||
          (remove && rows.length === items.length && page?.nextCursor)
        ) {
          return reloadAfterWrite();
        }
        setRevision((value) => value + 1);
      })
      .catch((reason) => {
        if (superseded()) return;
        if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
        setNeedsReconcile(true);
        onNotify(errorMessage(reason));
      })
      .finally(() => {
        pendingWrites.current = Math.max(0, pendingWrites.current - 1);
        if (state !== "dismissed") for (const id of itemIds) readingIds.current.delete(id);
        flushDeferredMeta();
      });
  };
  const markRead = useEffectEvent((item: FeedItemOut) => {
    if (item.state === "unread" && !readingIds.current.has(item.id)) triage([item], "read");
  });
  useEffect(() => {
    if (surface === "desk" && showingReader && current && current.state === "unread") markRead(current);
  }, [surface, showingReader, current?.id]);

  function autoRead(item: FeedItemOut) {
    const key = readerKeyFor(item);
    const eligible = item.autoReaderEligible ?? (canReadFull(item) && isExcerpt(item));
    if (!eligible || readerCache[key] || opened.current.has(key)) return;
    // A null owner explicitly disables automatic loading. Older responses omit the field.
    const subscriptionId =
      item.autoReaderSubscriptionId === undefined
        ? streams.find(
            (stream) =>
              stream.enabled &&
              stream.readerPolicy === "on_open" &&
              item.subscriptionIds.includes(stream.id) &&
              (!filter || filter === stream.id),
          )?.id
        : item.autoReaderSubscriptionId;
    if (subscriptionId) loadFullArticle(item, subscriptionId);
  }

  const open = (item: FeedItemOut) => {
    autoRead(item);
    if (!isSplit) saveListScroll();
    setActiveId(item.id);
    if (!isSplit) setReading(true);
  };
  const bookmark = () => {
    if (!current) return;
    const item = current;
    const bookmarked = !item.bookmarked;
    const gen = viewGen.current;
    void run("bookmark", async () => {
      const { updated } = await feedsApi.updateItemState(workspaceId, { itemIds: [item.id], bookmarked });
      if (gen !== viewGen.current) return;
      if (!updated) return reloadAfterWrite();
      if (!bookmarked && item.state === "dismissed") {
        evictBriefsForItems([item.id]);
      }
      apply([{ ...item, bookmarked }], { remove: tab === "saved" && !bookmarked });
      setGlobalCounts((prev) => (prev ? { ...prev, saved: Math.max(0, prev.saved + (bookmarked ? 1 : -1)) } : prev));
    });
  };
  const ask = (
    overrideRows?: FeedItemOut[],
    askMode: "summarize" | "investigate" = "summarize",
    overrideKbId?: string | null,
  ) => {
    const rows = overrideRows ?? (selected.length ? selected : current ? [current] : []);
    if (rows.length > ASK_LIMIT) {
      onNotify(`Choose up to ${ASK_LIMIT} entries to ask about together.`);
      return;
    }
    if (!rows.length) return;
    void run("ask", async () => {
      const token = visitRef.current;
      const reqWorkspace = workspaceId;
      const knowledgeBaseId = overrideKbId !== undefined
        ? (overrideKbId && bases.some((b) => b.id === overrideKbId) ? overrideKbId : null)
        : ((overrideRows?.length === 1
            ? destinationFor(overrideRows[0]!)
            : selected.length
              ? commonDestination
              : destination) || null);
      const handoff = await feedsApi.prepareAsk(reqWorkspace, {
        itemIds: rows.map((item) => item.id),
        knowledgeBaseId,
        mode: askMode,
        ...(activeGroupId && !filter && { groupId: activeGroupId }),
        ...(filter && { subscriptionId: filter }),
        expectedVersions: Object.fromEntries(rows.map((row) => [row.id, row.versionDigest])),
      });
      if (!mountedRef.current || visitRef.current !== token || reqWorkspace !== workspaceId) return;
      await onAskFromFeeds(handoff);
    });
  };

  const briefScopeId = !filter ? (activeGroupId || "all") : null;
  const briefScopeLabel = activeGroup ? `${activeGroup.name} Brief` : "Desk Brief";
  const briefKey = briefScopeId ? `${briefScopeId}:${lang}` : "";
  const activeBrief = briefKey ? briefByScope[briefKey] ?? null : null;
  const activeBriefLoading = !!briefKey && briefLoadingScope === briefKey;
  const activeBriefError = briefKey && briefError?.scope === briefKey ? briefError : null;
  const activeBriefExpanded = !!briefKey && briefExpandedScope === briefKey;

  const evictBriefsForItems = (affectedIds: string[]) => {
    if (!affectedIds.length) return;
    const affected = new Set(affectedIds);
    if (briefKey && briefByScope[briefKey]?.citations.some((c) => affected.has(c.id))) {
      briefReq.current++;
    }
    setBriefByScope((prev) => {
      let changed = false;
      const next: Record<string, FeedGroupBriefOut> = {};
      for (const [key, brief] of Object.entries(prev)) {
        if (brief.citations.some((c) => affected.has(c.id))) {
          changed = true;
        } else {
          next[key] = brief;
        }
      }
      return changed ? next : prev;
    });
  };

  const hasStreams = streams.length > 0;
  useEffect(() => {
    if (!briefScopeId || !briefKey || !prefsReady || !hasStreams) return;
    let stale = false;
    const reqId = ++briefReq.current;
    void feedsApi
      .getGroupBrief(workspaceId, briefScopeId, lang)
      .then((cached) => {
        if (stale || !mountedRef.current || reqId !== briefReq.current) return;
        setBriefByScope((prev) => {
          if (!cached) {
            if (!(briefKey in prev)) return prev;
            const next = { ...prev };
            delete next[briefKey];
            return next;
          }
          return { ...prev, [briefKey]: cached };
        });
      })
      .catch(() => undefined);
    return () => {
      stale = true;
    };
  }, [workspaceId, briefScopeId, briefKey, lang, prefsReady, hasStreams, activeGroupFocus, activeGroupName]);

  const generateBrief = (force = false) => {
    if (!briefScopeId || !briefKey || activeBriefLoading) return;
    if (showingReader && !isSplit) {
      setReading(false);
      setFocusMode(false);
    }
    const token = visitRef.current;
    const reqWorkspace = workspaceId;
    const reqId = ++briefReq.current;
    const postId = ++briefPostReq.current;
    setBriefExpandedScope(briefKey);
    setBriefLoadingScope(briefKey);
    setBriefError(null);
    void feedsApi
      .generateGroupBrief(reqWorkspace, briefScopeId, {
        language: lang,
        ...(force && { force: true }),
      })
      .then((result) => {
        if (!mountedRef.current || visitRef.current !== token || reqId !== briefReq.current) return;
        setBriefByScope((prev) => ({ ...prev, [briefKey]: result }));
      })
      .catch((reason) => {
        if (!mountedRef.current || visitRef.current !== token || reqId !== briefReq.current) return;
        if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
        const needsModel = reason instanceof ApiRequestError && reason.status === 409;
        setBriefError({
          scope: briefKey,
          message: errorMessage(reason),
          needsModel,
        });
      })
      .finally(() => {
        if (mountedRef.current && postId === briefPostReq.current) setBriefLoadingScope(null);
      });
  };

  const openBriefCitation = (itemId: string) => {
    const found = items.find((item) => item.id === itemId);
    if (found) {
      if (effectiveSignalFilter === "high" && activeSignalMap[found.id]?.signal !== "high") {
        setSignalFilter("all");
      }
      open(found);
      return;
    }
    const citation = activeBrief?.citations.find((c) => c.id === itemId);
    const safe = safeExternalUrl(citation?.url);
    if (safe) {
      const token = visitRef.current;
      void openExternalUrl(safe.href).then((opened) => {
        if (opened && mountedRef.current && visitRef.current === token) {
          onNotify("Opened cited item in your browser.");
        }
      });
    } else {
      onNotify("This cited item is not currently loaded on the desk.");
    }
  };

  const investigateCluster = (clusterItemIds: string[]) => {
    const uniqueIds = [...new Set(clusterItemIds)].slice(0, ASK_LIMIT);
    if (!uniqueIds.length) return;
    void run("ask", async () => {
      const token = visitRef.current;
      const reqWorkspace = workspaceId;
      const expectedVersions: Record<string, string> = {};
      for (const itemId of uniqueIds) {
        const cited = activeBrief?.citations.find((c) => c.id === itemId);
        if (cited?.versionDigest) {
          expectedVersions[itemId] = cited.versionDigest;
        } else {
          const loaded = items.find((item) => item.id === itemId);
          if (loaded?.versionDigest) expectedVersions[itemId] = loaded.versionDigest;
        }
      }
      const handoff = await feedsApi.prepareAsk(reqWorkspace, {
        itemIds: uniqueIds,
        knowledgeBaseId: null,
        mode: "investigate",
        fromBrief: true,
        ...(activeGroupId && !filter && { groupId: activeGroupId }),
        ...(Object.keys(expectedVersions).length > 0 && { expectedVersions }),
      });
      if (!mountedRef.current || visitRef.current !== token || reqWorkspace !== workspaceId) return;
      await onAskFromFeeds(handoff);
    });
  };

  const visibleTriageItems = activeGroupFocus ? items.slice(0, TRIAGE_LIMIT) : [];
  const visibleTriageIds = visibleTriageItems.map((i) => i.id);
  const visibleTriageKey = visibleTriageIds.join(",");
  const visibleTriageDigestKey = visibleTriageItems.map((i) => `${i.id}:${i.versionDigest ?? ""}`).join(",");

  useEffect(() => {
    if (!activeGroup || !activeGroupFocus || !visibleTriageKey || !prefsReady) return;
    let stale = false;
    const reqId = ++triageReq.current;
    const targetKey = signalKey;
    const itemIds = visibleTriageKey.split(",").filter(Boolean);
    void feedsApi
      .triageGroupItems(workspaceId, activeGroup.id, {
        itemIds,
        language: lang,
        cachedOnly: true,
      })
      .then((result) => {
        if (stale || !mountedRef.current || reqId !== triageReq.current) return;
        const fresh: Record<string, FeedItemSignalOut> = {};
        for (const score of result.scores) fresh[score.itemId] = score;
        setSignalScores((prev) => ({ ...prev, [targetKey]: fresh }));
      })
      .catch(() => undefined);
    return () => {
      stale = true;
    };
  }, [workspaceId, activeGroup?.id, activeGroupName, activeGroupFocus, signalKey, visibleTriageKey, visibleTriageDigestKey, lang, prefsReady]);

  const scoreSignal = () => {
    if (!activeGroup || !activeGroupFocus || !visibleTriageIds.length || scoringGroup) return;
    const token = visitRef.current;
    const reqWorkspace = workspaceId;
    const reqId = ++triageReq.current;
    const postId = ++triagePostReq.current;
    const targetGroupId = activeGroup.id;
    const targetKey = signalKey;
    setScoringGroup(true);
    void feedsApi
      .triageGroupItems(reqWorkspace, targetGroupId, {
        itemIds: visibleTriageIds,
        language: lang,
      })
      .then((result) => {
        if (!mountedRef.current || visitRef.current !== token || reqId !== triageReq.current) return;
        const fresh: Record<string, FeedItemSignalOut> = {};
        for (const score of result.scores) fresh[score.itemId] = score;
        setSignalScores((prev) => ({ ...prev, [targetKey]: fresh }));
        const high = result.scores.filter((s) => s.signal === "high").length;
        onNotify(`Scored ${result.scores.length} item${result.scores.length === 1 ? "" : "s"} · ${high} high signal.`);
      })
      .catch((reason) => {
        if (!mountedRef.current || visitRef.current !== token || reqId !== triageReq.current) return;
        if (isFeedWorkspaceConflict(reason)) return onWorkspaceConflict();
        if (reason instanceof ApiRequestError && reason.status === 409) {
          onNotify("Set up an Analysis model in Settings → Models to score signals.");
        } else {
          onNotify(errorMessage(reason));
        }
      })
      .finally(() => {
        if (mountedRef.current && postId === triagePostReq.current) setScoringGroup(false);
      });
  };

  const openLibraryMatch = (match: FeedLibraryMatchOut) => {
    if (onOpenItem) onOpenItem({ type: "source", id: match.sourceId });
    else if (match.knowledgeBaseId) onOpenBase(match.knowledgeBaseId);
    else onNotify("This source is already in Inbox.");
  };

  const importRows = (rows: FeedItemOut[], to: string, batch = false) => {
    const existing = rows[0] && inDestination(rows[0], to);
    if (existing && !batch) return openLibraryMatch(existing);
    const gen = viewGen.current;
    void run("import", async () => {
      const done: FeedItemOut[] = [];
      const failures: string[] = [];
      let note: string | null = null;
      for (const item of rows) {
        if (inDestination(item, to)) {
          done.push(item);
          continue;
        }
        try {
          const receipt = await feedsApi.importItem(workspaceId, item.id, {
            knowledgeBaseId: to || null,
            expectedVersion: item.versionDigest,
          });
          done.push(withReceipt(item, receipt, bases));
          note = receipt.note;
        } catch (reason) {
          if (isFeedWorkspaceConflict(reason)) throw reason;
          failures.push(errorMessage(reason));
        }
      }
      if (done.length) {
        window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
        window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
      }
      if (gen === viewGen.current) apply(done, { clearCompleted: batch });
      if (!batch && done[0] && to !== destination) setTarget({ itemId: done[0].id, value: to });
      const name = bases.find((base) => base.id === to)?.title ?? "Inbox";
      if (failures.length) {
        onNotify(batch ? `${done.length} of ${rows.length} kept in ${name}. ${failures[0]}` : failures[0]!);
      } else {
        onNotify(batch ? `${done.length} kept in ${name}.` : note || `Kept in ${name}.`);
      }
    });
  };

  const handleEditStream = async (stream: FeedSubscriptionOut, changes: FeedSubscriptionUpdateInput) => {
    return run("edit", async () => {
      const updated = await feedsApi.updateSubscription(workspaceId, stream.id, changes);
      setStreams((all) => all.map((item) => (item.id === updated.id ? updated : item)));
      if (filter === updated.id && category && (updated.category ?? "articles") !== category) {
        changeView(tab, "", updated.id, query, language, updated.groupId ?? "");
      }
      setTarget(null);
      reloadAfterWrite();
    });
  };

  const handleRemoveStream = async (stream: FeedSubscriptionOut) => {
    return run("remove", async () => {
      await feedsApi.deleteSubscription(workspaceId, stream.id);
      setStreams((all) => all.filter((s) => s.id !== stream.id));
      if (filter === stream.id) changeView(tab, category, "", query);
      reloadAfterWrite();
      onNotify(`Unsubscribed from ${stream.title}.`);
    });
  };

  const handleCreateGroup = async (input: FeedGroupCreateInput): Promise<FeedGroupOut | null> => {
    let created: FeedGroupOut | null = null;
    await run("group", async () => {
      created = await feedsApi.createGroup(workspaceId, input);
      setGroups((all) => [...all, created!].sort((a, b) => a.position - b.position));
      onNotify(`Created group “${created.name}”.`);
    });
    return created;
  };

  const handleUpdateGroup = async (id: string, input: FeedGroupUpdateInput): Promise<FeedGroupOut | null> => {
    let updated: FeedGroupOut | null = null;
    await run("group", async () => {
      updated = await feedsApi.updateGroup(workspaceId, id, input);
      setGroups((all) =>
        all.map((g) => (g.id === updated!.id ? updated! : g)).sort((a, b) => a.position - b.position),
      );
      reloadAfterWrite();
    });
    return updated;
  };

  const handleDeleteGroup = async (id: string): Promise<boolean> => {
    const targetGroup = groupById.get(id);
    return run("group", async () => {
      await feedsApi.deleteGroup(workspaceId, id);
      setGroups((all) => all.filter((g) => g.id !== id));
      setStreams((all) => all.map((s) => (s.groupId === id ? { ...s, groupId: null, groupName: null } : s)));
      if (activeGroupId === id) changeView(tab, category, "", query, language, "");
      reloadAfterWrite();
      onNotify(`Removed group${targetGroup ? ` “${targetGroup.name}”` : ""}. Sources moved to Ungrouped.`);
    });
  };

  const handleExportFeeds = async (opts?: { format?: "pack" | "opml"; groupId?: string; groupName?: string }) => {
    await run("export", async () => {
      const token = visitRef.current;
      const reqWorkspace = workspaceId;
      const format = opts?.format ?? "pack";
      const shouldCommit = () =>
        mountedRef.current && visitRef.current === token && workspaceRef.current === reqWorkspace;
      const privacySuffix = (omittedCount: number, redactedCount: number) => {
        const notes: string[] = [];
        if (omittedCount > 0) notes.push(`${omittedCount} ${omittedCount === 1 ? "source" : "sources"} omitted for privacy`);
        if (redactedCount > 0) notes.push(`${redactedCount} ${redactedCount === 1 ? "field" : "fields"} redacted`);
        return notes.length ? ` (${notes.join(", ")})` : "";
      };
      try {
        if (format === "opml") {
          const { content, omittedCount, redactedCount } = await feedsApi.exportOpml(reqWorkspace, opts?.groupId);
          if (!shouldCommit()) return;
          if (omittedCount > 0 && !/\bxmlUrl\s*=/i.test(content)) {
            onNotify("No exportable sources remained after privacy filtering.");
            return;
          }
          const filename = resolveOpmlFilename(content, { groupId: opts?.groupId, redactedCount });
          const saved = await saveBlob(
            new Blob([content], { type: "application/xml" }),
            filename,
            { shouldCommit },
          );
          if (!shouldCommit()) return;
          if (saved) onNotify(`OPML exported${privacySuffix(omittedCount, redactedCount)}.`);
          return;
        }
        const { content, omittedCount, redactedCount } = await feedsApi.exportPack(reqWorkspace, opts?.groupId);
        if (!shouldCommit()) return;
        // Derive single-group filename & toast strictly from the sanitized exported pack so
        // a redacted secret group name can never leak into the suggested filename or notice.
        let exportedGroupName: string | null = null;
        let subscriptionCount: number | null = null;
        try {
          const parsed = JSON.parse(content) as { groups?: unknown; subscriptions?: unknown };
          const groups = Array.isArray(parsed.groups) ? parsed.groups : [];
          if (opts?.groupId && groups.length === 1 && groups[0] && typeof groups[0] === "object") {
            const name = (groups[0] as { name?: unknown }).name;
            if (typeof name === "string" && name.trim()) exportedGroupName = name.trim();
          }
          if (Array.isArray(parsed.subscriptions)) subscriptionCount = parsed.subscriptions.length;
        } catch {
          exportedGroupName = null;
          subscriptionCount = null;
        }
        if (omittedCount > 0 && subscriptionCount === 0) {
          onNotify("No exportable sources remained after privacy filtering.");
          return;
        }
        const filename = exportedGroupName
          ? buildDownloadFilename(exportedGroupName, ".gunther-feeds.json")
          : "gunther-feeds.gunther-feeds.json";
        const saved = await saveBlob(
          new Blob([content], { type: "application/json;charset=utf-8" }),
          filename,
          { shouldCommit },
        );
        if (!shouldCommit()) return;
        if (saved) {
          const suffix = privacySuffix(omittedCount, redactedCount);
          onNotify(
            exportedGroupName
              ? `Exported “${exportedGroupName}”${suffix}.`
              : `Feeds pack exported${suffix}.`,
          );
        }
      } catch (reason) {
        if (!shouldCommit()) return;
        throw reason;
      }
    });
  };

  const isWaitingForWindow = (stream: FeedSubscriptionOut) =>
    stream.retryKind !== "automatic" &&
    !!stream.retryAfter &&
    Date.parse(stream.retryAfter) > now.getTime();
  const canRefresh = scopedStreams.some((stream) => stream.enabled && !isWaitingForWindow(stream));
  const waitingStream = !canRefresh
    ? scopedStreams.find((stream) => stream.enabled && isWaitingForWindow(stream))
    : undefined;
  const refreshTitle = waitingStream?.retryAfter
    ? waitingStream.retryKind === "publisher"
      ? `Publisher retry window until ${clock.format(Date.parse(waitingStream.retryAfter))}`
      : `Waiting until ${clock.format(Date.parse(waitingStream.retryAfter))}`
    : withShortcut(activeGroup && !filter ? `Refresh ${activeGroup.name}` : "Refresh", "feed-refresh");
  const menuOpen = keepMenuOpen || moreOpen;
  const onDesk = surface === "desk";
  const keys = onDesk && !!current && !menuOpen && batchTarget === null;
  const ready = keys && !busy;

  useFeedShortcut("item-next", () => move(1), keys);
  useFeedShortcut("item-previous", () => move(-1), keys);
  useFeedShortcut("item-open", () => current && open(current), ready && !controlFocused);
  useFeedShortcut("feed-import", () => current && importRows([current], destination), ready);
  useFeedShortcut("item-primary", () => current && importRows([current], destination), ready);
  useFeedShortcut("feed-inbox", () => current && importRows([current], ""), ready);
  useFeedShortcut("feed-bookmark", bookmark, ready);
  useFeedShortcut("feed-dismiss", () => current && triage([current], "dismissed"), ready);
  useFeedShortcut("feed-ask", () => ask(), ready);
  useFeedShortcut("feed-select", () => current && toggleSelection(current.id), ready);
  useFeedShortcut(
    "feed-refresh",
    () => refresh(filter || undefined, activeGroupId || undefined),
    onDesk && !busy && canRefresh && !menuOpen,
  );
  useFeedShortcut(
    "feed-reader",
    () => loadFullArticle(),
    ready && showingReader && !!current && canReadFull(current),
  );
  useFeedShortcut(
    "feed-translate",
    () => {
      const next = displayModes[(displayModes.indexOf(mode) + 1) % displayModes.length] ?? "original";
      change({ displayMode: next, readingLanguage: lang });
    },
    onDesk && prefsReady && !menuOpen && batchTarget === null,
  );
  useFeedShortcut(
    "feed-focus",
    () => {
      if (!current) return;
      if (focusMode) exitFocus();
      else {
        saveListScroll();
        setFocusMode(true);
      }
    },
    ready,
  );
  useFeedShortcut(
    "feed-view",
    () => switchViewMode(viewMode === "magazine" ? "split" : "magazine"),
    onDesk && !menuOpen && !narrow,
  );
  useFeedShortcut("back", back, onDesk && showingReader && !isSplit && !menuOpen);
  useEscape(
    () => {
      if (keepMenuOpen) setKeepMenuOpen(false);
      else if (moreOpen) {
        setMoreOpen(false);
        moreTriggerRef.current?.focus();
      }
    },
    onDesk && menuOpen,
    "close",
  );
  useEscape(
    () => {
      if (batchTarget !== null) setBatchTarget(null);
      else if (focusMode) exitFocus();
      else if (showingReader && !isSplit) back();
      else clear();
    },
    onDesk && !menuOpen && (selected.length > 0 || focusMode || (showingReader && !isSplit)),
    "blur",
  );

  const dateGroups = useMemo(() => {
    const grouped: { label: string; entries: FeedItemOut[] }[] = [];
    for (const item of displayedItems) {
      const label = dateGroup(item, now);
      const previous = grouped.at(-1);
      if (previous?.label === label) previous.entries.push(item);
      else grouped.push({ label, entries: [item] });
    }
    return grouped;
  }, [displayedItems, now]);

  const ungroupedStreams = useMemo(
    () => streams.filter((s) => !s.groupId || !groupById.has(s.groupId)),
    [streams, groupById],
  );

  const isGroupScoped = !!activeGroupId && !filter;
  const shelfCounts = isGroupScoped
    ? page?.counts.byCategory
    : (globalCounts?.byCategory ?? page?.counts.byCategory);

  const visibleCategories = useMemo(() => {
    const pool = isGroupScoped ? scopedStreams : streams;
    if (!pool.length) return CATEGORY_ORDER;
    return CATEGORY_ORDER.filter((cat) => {
      if (cat === category) return true;
      const catCount = shelfCounts?.[cat] ?? 0;
      const streamCount = pool.filter((s) => (s.category ?? "articles") === cat).length;
      return streamCount > 0 || catCount > 0;
    });
  }, [isGroupScoped, scopedStreams, streams, shelfCounts, category]);

  const tabCounts = page?.counts ?? globalCounts;
  const globalUnread = unread ?? globalCounts?.unread ?? page?.counts.unread ?? 0;
  const hasDesk =
    streams.length > 0 ||
    groups.length > 0 ||
    !!(globalCounts?.saved ?? page?.counts.saved) ||
    !!(globalCounts?.all ?? page?.counts.all) ||
    !!query ||
    !!filter ||
    !!activeGroupId ||
    !!category ||
    !!language ||
    tab !== "unread";
  const empty = page && !hasDesk;
  const keptForReading = tab === "unread" ? displayedItems.length - visibleUnread.length : 0;
  const position =
    effectiveSignalFilter === "all" && page?.nextCursor
      ? page.counts[tab] + keptForReading
      : displayedItems.length;
  const showSideRail = hasDesk && !compactWidth && !focusMode;
  const activeReaderKey = current ? readerKeyFor(current) : "";
  const activeReaderData =
    activeReaderKey && !hiddenReaderKeys.has(activeReaderKey) ? (readerCache[activeReaderKey] ?? null) : null;
  const activeReaderError = activeReaderKey ? readerErrors[activeReaderKey] ?? null : null;
  const article = useArticleTranslation(
    workspaceId,
    onDesk && showingReader && !loading && loadingReaderKey !== activeReaderKey ? current : undefined,
    activeReaderData,
    targetLanguage,
    page?.hasModel ?? false,
    onWorkspaceConflict,
  );
  const readingControls = (placement: string) => (
    <ReadingControls prefs={prefs} ready={prefsReady} change={change} placement={placement} />
  );
  const showArrivals = () => {
    clearScopedArrivals();
    if (tab !== "unread" || query) {
      changeView("unread", category, filter, "", language, activeGroupId);
    } else if (list.current) {
      list.current.scrollTop = 0;
    }
    setVersion((value) => value + 1);
  };
  const onMoreMenuKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    const buttons = [
      ...(morePanelRef.current?.querySelectorAll<HTMLButtonElement>("[role^='menuitem']:not(:disabled)") ?? []),
    ];
    const currentIdx = buttons.indexOf(document.activeElement as HTMLButtonElement);
    if (event.key === "ArrowDown") {
      event.preventDefault();
      event.stopPropagation();
      buttons[(currentIdx + 1) % Math.max(1, buttons.length)]?.focus();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      event.stopPropagation();
      buttons[(currentIdx - 1 + buttons.length) % Math.max(1, buttons.length)]?.focus();
    } else if (event.key === "Home") {
      event.preventDefault();
      event.stopPropagation();
      buttons[0]?.focus();
    } else if (event.key === "End") {
      event.preventDefault();
      event.stopPropagation();
      buttons[buttons.length - 1]?.focus();
    } else if (event.key === "Tab") {
      setMoreOpen(false);
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      setMoreOpen(false);
      moreTriggerRef.current?.focus();
    }
  };

  if (surface === "sources") {
    return (
      <ConfigureSourcesView
        workspaceId={workspaceId}
        onWorkspaceConflict={onWorkspaceConflict}
        bases={bases}
        streams={streams}
        groups={groups}
        initialTab={sourcesTab}
        initialEditId={sourcesEditId}
        initialGroupId={sourcesGroupId}
        initialAddIntent={sourcesAddIntent}
        busy={!!pending}
        onBack={closeSources}
        onChooseStream={(streamId) => {
          closeSources();
          chooseStream(streamId);
        }}
        onChooseGroup={(groupId) => {
          closeSources();
          chooseGroup(groupId);
        }}
        onRefreshStream={(streamId) => refresh(streamId)}
        onRefreshGroup={(groupId) => refresh(undefined, groupId)}
        onSubscribed={(sub) => {
          setStreams((all) => (all.some((s) => s.id === sub.id) ? all.map((s) => (s.id === sub.id ? sub : s)) : [...all, sub]));
          reloadAfterWrite();
        }}
        onEditStream={handleEditStream}
        onRemoveStream={handleRemoveStream}
        onCreateGroup={handleCreateGroup}
        onUpdateGroup={handleUpdateGroup}
        onDeleteGroup={handleDeleteGroup}
        onSourcesImported={() => {
          reloadAfterWrite();
        }}
        onExportFeeds={handleExportFeeds}
        onNotify={onNotify}
        {...(onOpenSearchSettings && { onOpenSearchSettings })}
        {...(onOpenFeedsSettings && { onOpenFeedsSettings })}
      />
    );
  }

  const activeGroupLibrary = activeGroup?.knowledgeBaseId
    ? bases.find((b) => b.id === activeGroup.knowledgeBaseId) ?? null
    : null;

  return (
    <div
      className="feed-desk page-enter"
      ref={desk}
      tabIndex={-1}
      data-compact={compactWidth}
      data-narrow={narrow}
      data-view={viewMode}
      data-focus={focusMode}
      data-reading={showingReader}
      data-selecting={!!selected.length}
      onKeyDown={(event) => {
        if (event.key !== "Escape" && (event.target as Element).closest(".gx-picker.is-open")) {
          event.stopPropagation();
        }
      }}
    >
      {showSideRail && (
        <aside className="feed-rail" aria-label="Feeds navigation">
          <div className="feed-rail-head">
            <h1>Feeds</h1>
            <span className="feed-desk-tag">Temporary desk</span>
          </div>

          <nav className="gx-tabs feed-tabs" aria-label="Reading state">
            {(Object.keys(TABS) as Tab[]).map((id) => (
              <button
                type="button"
                key={id}
                className={tab === id ? "is-active" : ""}
                disabled={!!pending}
                aria-pressed={tab === id}
                onClick={() => changeView(id, category, filter, query)}
              >
                {TABS[id]} <i>{tabCounts?.[id] ?? "–"}</i>
              </button>
            ))}
          </nav>

          <div className="feed-rail-collections" role="group" aria-label="Groups and sources">
            <span className="feed-rail-label">Groups</span>
            <button
              type="button"
              className="feed-shelf-btn"
              aria-pressed={!activeGroupId && !filter && !category}
              onClick={() => changeView(tab, "", "", query, language, "")}
            >
              <Layers size={14} aria-hidden="true" />
              <span className="feed-truncate">All sources</span>
              {globalUnread > 0 && <span className="feed-count">{globalUnread}</span>}
            </button>

            {groups.map((grp) => {
              const members = streams.filter((s) => s.groupId === grp.id);
              const collapsed = collapsedGroups.has(grp.id);
              const linkedLib = grp.knowledgeBaseId ? bases.find((b) => b.id === grp.knowledgeBaseId) : null;
              return (
                <div className="feed-group-tree" key={grp.id}>
                  <div className="feed-group-row">
                    <button
                      type="button"
                      className="feed-group-toggle"
                      aria-label={`${collapsed ? "Expand" : "Collapse"} ${grp.name}`}
                      aria-expanded={!collapsed}
                      onClick={() => toggleGroupCollapsed(grp.id)}
                    >
                      {collapsed ? <ChevronRight size={12} /> : <ChevronDown size={12} />}
                    </button>
                    <button
                      type="button"
                      className="feed-group-select"
                      aria-pressed={activeGroupId === grp.id && !filter}
                      onClick={() => chooseGroup(grp.id)}
                    >
                      <Folder size={13} aria-hidden="true" />
                      <span className="feed-truncate">{grp.name}</span>
                      {linkedLib && <LibraryGlyph size="xs" base={linkedLib} />}
                      {grp.errorCount > 0 && (
                        <span
                          className="feed-dot is-error"
                          role="img"
                          aria-label={`${grp.errorCount} source error${grp.errorCount === 1 ? "" : "s"}`}
                        />
                      )}
                      {grp.unreadCount > 0 && <span className="feed-count">{grp.unreadCount}</span>}
                    </button>
                  </div>
                  {!collapsed && members.length > 0 && (
                    <div className="feed-group-children">
                      {members.map((stream) => (
                        <button
                          key={stream.id}
                          type="button"
                          className="feed-stream-item is-grouped"
                          aria-pressed={filter === stream.id}
                          title={`${stream.title} · ${cadenceShort(stream.refreshIntervalMinutes)}`}
                          onClick={() => chooseStream(stream.id)}
                        >
                          <span className="feed-truncate">{stream.title}</span>
                          <span className="feed-stream-meta">
                            {stream.lastStatus === "error" && (
                              <span className="feed-dot is-error" role="img" aria-label="Refresh failed" />
                            )}
                            {stream.unreadCount > 0 ? (
                              <span className="feed-count">{stream.unreadCount}</span>
                            ) : (
                              <span className="feed-cadence">
                                {stream.enabled ? cadenceShort(stream.refreshIntervalMinutes) : "Paused"}
                              </span>
                            )}
                          </span>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              );
            })}

            {ungroupedStreams.length > 0 && (
              <div className="feed-rail-streams">
                <div className="feed-rail-streams-head">
                  <button
                    type="button"
                    className="feed-rail-collapse"
                    aria-expanded={ungroupedExpanded}
                    onClick={() => setUngroupedExpanded((v) => !v)}
                  >
                    {ungroupedExpanded ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
                    <span>{groups.length > 0 ? `Ungrouped (${ungroupedStreams.length})` : `Sources (${ungroupedStreams.length})`}</span>
                  </button>
                </div>
                {ungroupedExpanded && (
                  <div className="feed-rail-stream-list">
                    {ungroupedStreams.map((stream) => (
                      <button
                        key={stream.id}
                        type="button"
                        className="feed-stream-item"
                        aria-pressed={filter === stream.id}
                        title={`${stream.title} · ${cadenceShort(stream.refreshIntervalMinutes)}`}
                        onClick={() => chooseStream(stream.id)}
                      >
                        <span className="feed-truncate">{stream.title}</span>
                        <span className="feed-stream-meta">
                          {stream.lastStatus === "error" && (
                            <span className="feed-dot is-error" role="img" aria-label="Refresh failed" />
                          )}
                          {stream.unreadCount > 0 ? (
                            <span className="feed-count">{stream.unreadCount}</span>
                          ) : (
                            <span className="feed-cadence">
                              {stream.enabled ? cadenceShort(stream.refreshIntervalMinutes) : "Paused"}
                            </span>
                          )}
                        </span>
                      </button>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>

          <div className="feed-shelf-group" role="group" aria-label="Content formats">
            <span className="feed-rail-label">Formats</span>
            {visibleCategories.map((cat) => {
              const Icon = CATEGORY_ICONS[cat];
              const catCount = shelfCounts?.[cat] ?? 0;
              return (
                <button
                  type="button"
                  key={cat}
                  className="feed-shelf-btn"
                  aria-pressed={category === cat && !filter}
                  onClick={() => changeView(tab, category === cat ? "" : cat, "", query, language, activeGroupId)}
                >
                  <Icon size={14} aria-hidden="true" />
                  <span className="feed-truncate">{FEED_CATEGORIES[cat]}</span>
                  {catCount > 0 && <span className="feed-count">{catCount}</span>}
                </button>
              );
            })}
          </div>

          {filterLanguages}

          <div className="feed-rail-footer">
            <button
              type="button"
              className={compact}
              data-sources-trigger="rail-manage"
              onClick={() => openSources({ tab: "manage" })}
            >
              <Settings2 size={13} aria-hidden="true" />
              <span>Configure sources ({streams.length})</span>
            </button>
            <p>Unstarred read &amp; dismissed items clear after 14 days absent from their stream.</p>
          </div>
        </aside>
      )}

      <div className="feed-main">
        {!focusMode && (
          <header className="feed-masthead">
            <div className="feed-topline">
              <div className="feed-edition">
                {(!showSideRail || !hasDesk) && <h1>Feeds</h1>}
                {hasDesk && activeGroup && !filter && (
                  <div className="feed-group-masthead">
                    <strong>{activeGroup.name}</strong>
                    <span className="feed-group-meta">
                      {activeGroup.subscriptionCount} source{activeGroup.subscriptionCount === 1 ? "" : "s"}
                    </span>
                    {activeGroupLibrary && (
                      <span className="feed-group-lib-pill" title={`Default Keep library: ${activeGroupLibrary.title}`}>
                        <LibraryGlyph size="xs" base={activeGroupLibrary} />
                        <span>{activeGroupLibrary.title}</span>
                      </span>
                    )}
                    {activeGroup.errorCount > 0 && (
                      <button
                        type="button"
                        className="feed-group-error-link"
                        data-sources-trigger="group-error"
                        onClick={() => openSources({ tab: "manage", groupId: activeGroup.id })}
                      >
                        {activeGroup.errorCount} failed · Fix
                      </button>
                    )}
                  </div>
                )}
                {hasDesk && (
                  <span className="feed-heartbeat" role="status">
                    <span
                      className={`feed-pulse${offline ? " is-offline" : pending === "refresh" ? " is-checking" : ""}`}
                      aria-hidden="true"
                    />
                    {pending === "refresh" ? "Checking streams…" : heartbeatText(scopedStreams, now, offline)}
                  </span>
                )}
                {visibleArrivals > 0 && (
                  <button type="button" className="feed-arrivals-pill" disabled={busy} onClick={showArrivals}>
                    <ArrowUp size={12} aria-hidden="true" />
                    <span>{visibleArrivals} new · Show</span>
                  </button>
                )}
              </div>

              {hasDesk && (
                <div className="feed-controls">
                  {readingControls("Desk")}
                  <div className="gx-filter feed-search">
                    <Search size={14} aria-hidden="true" />
                    <input
                      ref={search}
                      type="search"
                      maxLength={500}
                      aria-label="Filter titles & authors"
                      placeholder="Filter titles & authors…"
                      value={query}
                      readOnly={!!pending}
                      onChange={(event) => changeView(tab, category, filter, event.target.value)}
                    />
                    {query && (
                      <button
                        type="button"
                        aria-label="Clear filter"
                        disabled={!!pending}
                        onClick={() => {
                          changeView(tab, category, filter, "");
                          search.current?.focus();
                        }}
                      >
                        <X size={13} />
                      </button>
                    )}
                  </div>
                  {!narrow && (
                    <div className="gx-tabs feed-view-switch" role="group" aria-label="Browsing layout">
                      <button
                        type="button"
                        aria-pressed={viewMode === "magazine"}
                        className={viewMode === "magazine" ? "is-active" : ""}
                        title={withShortcut("Magazine list view", "feed-view")}
                        onClick={() => switchViewMode("magazine")}
                      >
                        <LayoutList size={13} />
                        <span>Magazine</span>
                      </button>
                      <button
                        type="button"
                        aria-pressed={viewMode === "split"}
                        className={viewMode === "split" ? "is-active" : ""}
                        title={withShortcut("Split triage view", "feed-view")}
                        onClick={() => switchViewMode("split")}
                      >
                        <Columns2 size={13} />
                        <span>Split</span>
                      </button>
                    </div>
                  )}
                  {briefScopeId && streams.length > 0 && (
                    <button
                      type="button"
                      className={compact}
                      disabled={busy || activeBriefLoading}
                      title={`Generate on-demand ${briefScopeLabel}`}
                      onClick={() => {
                        if (activeBrief) {
                          setBriefError((prev) => (prev?.scope === briefKey ? null : prev));
                          if (showingReader && !isSplit) {
                            setReading(false);
                            setFocusMode(false);
                          }
                          setBriefExpandedScope(briefKey);
                        } else {
                          generateBrief(false);
                        }
                      }}
                    >
                      {activeBriefLoading ? <LoaderCircle size={13} className="spin" /> : <Sparkles size={13} />}
                      <span>Brief</span>
                    </button>
                  )}
                  {activeGroup && activeGroupFocus && (
                    <button
                      type="button"
                      className={compact}
                      disabled={busy || scoringGroup || !visibleTriageIds.length}
                      title="Score visible items against this group's focus"
                      onClick={scoreSignal}
                    >
                      {scoringGroup ? <LoaderCircle size={13} className="spin" /> : <Sparkles size={13} />}
                      <span>Score signal</span>
                    </button>
                  )}
                  {!!streams.length && (
                    <button
                      type="button"
                      className={compact}
                      title={refreshTitle}
                      aria-label="Refresh"
                      disabled={busy || !canRefresh}
                      onClick={() => refresh(filter || undefined, activeGroupId || undefined)}
                    >
                      <RefreshCw size={14} />
                      <span>Refresh</span>
                    </button>
                  )}
                  {!!page?.counts.unread && (
                    <button
                      type="button"
                      className={compact}
                      disabled={busy || !visibleUnread.length}
                      aria-label="Mark read"
                      title={`Mark ${visibleUnread.length} loaded unread entries as read`}
                      onClick={() => triage(visibleUnread, "read", true)}
                    >
                      <CheckCheck size={15} />
                      <span>Mark read</span>
                    </button>
                  )}
                  <button
                    type="button"
                    className={compact}
                    aria-label="Configure sources"
                    title="Configure sources"
                    data-sources-trigger="topbar-manage"
                    disabled={!!pending}
                    onClick={() => openSources({ tab: "manage", groupId: activeGroupId || null })}
                  >
                    <Settings2 size={14} />
                    <span>Sources</span>
                  </button>
                  <button
                    type="button"
                    className={quiet}
                    data-sources-trigger="topbar-add"
                    disabled={!!pending}
                    onClick={() => openSources({ tab: "add", groupId: activeGroupId || null })}
                  >
                    <Plus size={14} />
                    <span>Add</span>
                  </button>
                </div>
              )}
            </div>

            {hasDesk && compactWidth && (
              <div className="feed-compact-filters">
                {filterLanguages}
                <nav className="gx-tabs feed-tabs" aria-label="Reading state">
                  {(Object.keys(TABS) as Tab[]).map((id) => (
                    <button
                      type="button"
                      key={id}
                      className={tab === id ? "is-active" : ""}
                      disabled={!!pending}
                      aria-pressed={tab === id}
                      onClick={() => changeView(id, category, filter, query)}
                    >
                      {TABS[id]} <i>{tabCounts?.[id] ?? "–"}</i>
                    </button>
                  ))}
                </nav>
                <div className="feed-pills" role="group" aria-label="Groups and formats">
                  <button
                    type="button"
                    aria-pressed={!activeGroupId && !category && !filter}
                    onClick={() => changeView(tab, "", "", query, language, "")}
                  >
                    All
                  </button>
                  {groups.map((grp) => (
                    <button
                      type="button"
                      key={grp.id}
                      aria-pressed={activeGroupId === grp.id && !filter}
                      onClick={() => chooseGroup(grp.id)}
                    >
                      {grp.name}
                      {grp.unreadCount > 0 && <span className="feed-count">{grp.unreadCount}</span>}
                    </button>
                  ))}
                  {visibleCategories.map((cat) => (
                    <button
                      type="button"
                      key={cat}
                      aria-pressed={category === cat && !filter}
                      onClick={() => changeView(tab, category === cat ? "" : cat, "", query, language, activeGroupId)}
                    >
                      {FEED_CATEGORIES[cat]}
                      {(shelfCounts?.[cat] ?? 0) > 0 && <span className="feed-count">{shelfCounts?.[cat]}</span>}
                    </button>
                  ))}
                </div>
                {streams.length > 0 && (
                  <button
                    type="button"
                    className={compact}
                    aria-pressed={!!filter}
                    data-sources-trigger="compact-manage"
                    onClick={() => openSources({ tab: "manage", groupId: activeGroupId || null })}
                  >
                    <span className="feed-truncate">{streamById.get(filter)?.title ?? activeGroup?.name ?? "Sources"}</span>
                    <Settings2 size={13} />
                  </button>
                )}
              </div>
            )}
          </header>
        )}

        {targetLanguage && page && !page.hasModel && (
          <div className="feed-trans-status">
            <span>Set up an Analysis model in Settings → Models to enable bilingual reading.</span>
            <button type="button" className={quiet} onClick={() => openSettings("models")}>
              Settings → Models
            </button>
          </div>
        )}
        {targetLanguage && cardTranslations.failed && (
          <div className="feed-trans-status">
            <span>Couldn’t translate headlines. Originals are available.</span>
            <button type="button" className={compact} onClick={cardTranslations.retry}>
              Retry translation
            </button>
          </div>
        )}
        {error && (
          <div className="gx-banner is-error feed-error" role="alert">
            <CircleAlert size={15} />
            <span>{error}</span>
            <button type="button" className={quiet} onClick={() => reload()}>
              Retry
            </button>
          </div>
        )}
        {loading && !page && (
          <div className="feed-message" role="status">
            <LoaderCircle className="spin" size={17} />Opening feeds…
          </div>
        )}
        {empty && <Welcome onAdd={(intent) => openSources({ tab: "add", intent })} />}
        {page && !empty && !items.length && (
          <>
            {briefScopeId && (
              <GroupBriefCard
                scopeLabel={briefScopeLabel}
                brief={activeBrief}
                loading={activeBriefLoading}
                expanded={activeBriefExpanded}
                error={activeBriefError?.message ?? null}
                needsModel={activeBriefError?.needsModel ?? false}
                now={now}
                onToggleExpanded={() => {
                  const hiding = activeBriefExpanded;
                  setBriefExpandedScope(hiding ? null : briefKey);
                  if (hiding) setBriefError((prev) => (prev?.scope === briefKey ? null : prev));
                }}
                onRefresh={() => generateBrief(true)}
                onOpenItem={openBriefCitation}
                onInvestigateCluster={investigateCluster}
                onRetry={() => generateBrief(false)}
                onOpenModelsSettings={() => openSettings("models")}
              />
            )}
            <div className="feed-message">
              <h2>
                {query
                  ? "No matching entries"
                  : tab === "unread"
                    ? "You’re all caught up."
                    : tab === "saved"
                      ? "No starred entries yet"
                      : "No entries yet"}
              </h2>
              {query ? (
                <button type="button" className={quiet} onClick={() => changeView(tab, category, filter, "")}>
                  Clear filter
                </button>
              ) : tab === "saved" ? (
                <p>Star an entry to hold it on your reading desk past the 14-day cleanup window.</p>
              ) : tab === "unread" && page.counts.all ? (
                <button type="button" className={quiet} onClick={() => changeView("all", category, filter, "")}>
                  Browse all entries
                </button>
              ) : (
                <p>{scopedStreams.find((stream) => stream.lastError)?.lastError ?? "Refresh to check for new reading."}</p>
              )}
            </div>
          </>
        )}

        {items.length > 0 && (
          <div className="feed-spread" data-layout={isSplit ? "split" : "single"}>
            {(!showingReader || isSplit) && (
              <section className="feed-column" aria-label="Reading stream">
                {briefScopeId && (
                  <GroupBriefCard
                    scopeLabel={briefScopeLabel}
                    brief={activeBrief}
                    loading={activeBriefLoading}
                    expanded={activeBriefExpanded}
                    error={activeBriefError?.message ?? null}
                    needsModel={activeBriefError?.needsModel ?? false}
                    now={now}
                    onToggleExpanded={() => {
                      const hiding = activeBriefExpanded;
                      setBriefExpandedScope(hiding ? null : briefKey);
                      if (hiding) setBriefError((prev) => (prev?.scope === briefKey ? null : prev));
                    }}
                    onRefresh={() => generateBrief(true)}
                    onOpenItem={openBriefCitation}
                    onInvestigateCluster={investigateCluster}
                    onRetry={() => generateBrief(false)}
                    onOpenModelsSettings={() => openSettings("models")}
                  />
                )}
                {activeGroupFocus && scoredCount > 0 && (
                  <div className="feed-signal-bar" role="group" aria-label="Signal filter">
                    <div className="gx-tabs">
                      <button
                        type="button"
                        aria-pressed={effectiveSignalFilter === "all"}
                        className={effectiveSignalFilter === "all" ? "is-active" : ""}
                        onClick={() => setSignalFilter("all")}
                      >
                        All ({items.length})
                      </button>
                      <button
                        type="button"
                        aria-pressed={effectiveSignalFilter === "high"}
                        className={effectiveSignalFilter === "high" ? "is-active" : ""}
                        onClick={() => setSignalFilter("high")}
                      >
                        High signal ({highSignalCount})
                      </button>
                    </div>
                  </div>
                )}
                <div className={`feed-list${!isSplit ? " is-magazine" : ""}`} ref={list}>
                  {effectiveSignalFilter === "high" && displayedItems.length === 0 && (
                    <div className="feed-message">
                      <p>No high-signal items in this view.</p>
                      <button type="button" className={quiet} onClick={() => setSignalFilter("all")}>Show all items</button>
                    </div>
                  )}
                  {dateGroups.map(({ label, entries }, groupIdx) => (
                    <section key={groupIdx}>
                      <h2>{label}</h2>
                      {entries.map((item) => (
                        <StreamEntry
                          key={item.id}
                          item={item}
                          signal={activeSignalMap[item.id]}
                          reading={{ mode, lang, translation: cardTranslations.read(item) }}
                          active={!!current && item.id === current.id}
                          magazine={!isSplit}
                          activeCategory={category}
                          activeStreamId={filter}
                          now={now}
                          onFocus={() => setActiveId(item.id)}
                          checked={selectedIds.has(item.id)}
                          onOpen={() => open(item)}
                          onToggle={() => toggleSelection(item.id)}
                        />
                      ))}
                    </section>
                  ))}
                  {page?.nextCursor && (
                    <button type="button" className={quiet + " feed-more"} disabled={busy} onClick={() => more()}>
                      {pending === "more" && <LoaderCircle size={13} className="spin" />}Load more
                    </button>
                  )}
                </div>
                <div className="feed-hints" aria-hidden="true">
                  <span><kbd>J</kbd> <kbd>K</kbd> move</span>
                  <span><kbd>Enter</kbd> read</span>
                  <span><kbd>B</kbd> star</span>
                  <span><kbd>S</kbd> keep</span>
                  <span><kbd>A</kbd> ask</span>
                  <span><kbd>F</kbd> focus</span>
                </div>
              </section>
            )}

            {showingReader && (
              <section className="feed-reader" aria-label="Reading pane">
                <div className="feed-tools">
                  <div className="feed-tools-start">
                    {!isSplit && (
                      <button type="button" className={compact + " feed-back"} onClick={back}>
                        <ArrowLeft size={14} />
                        <span>{focusMode ? "Exit focus" : "Back"}</span>
                      </button>
                    )}
                    <button
                      type="button"
                      className="gx-icon-button"
                      aria-label="Previous entry"
                      title={withShortcut("Previous entry", "item-previous")}
                      disabled={index === 0}
                      onClick={() => move(-1)}
                    >
                      <ArrowLeft size={15} />
                    </button>
                    <span className="feed-position">
                      {index + 1} of {position}
                    </span>
                    <button
                      type="button"
                      className="gx-icon-button"
                      aria-label="Next entry"
                      title={withShortcut("Next entry", "item-next")}
                      disabled={index === displayedItems.length - 1 && !page?.nextCursor}
                      onClick={() => move(1)}
                    >
                      <ArrowRight size={15} />
                    </button>
                  </div>
                  {!isSplit && readingControls("Reader")}
                  <div className="feed-tools-end">
                    <button
                      type="button"
                      className={compact}
                      aria-label="Star"
                      aria-pressed={current.bookmarked}
                      title={withShortcut(current.bookmarked ? "Remove star" : "Star on desk", "feed-bookmark")}
                      disabled={busy}
                      onClick={bookmark}
                    >
                      <Star size={14} fill={current.bookmarked ? "currentColor" : "none"} />
                      <span>{current.bookmarked ? "Starred" : "Star"}</span>
                    </button>
                    {canReadFull(current) && (
                      <button
                        type="button"
                        className={compact}
                        aria-label={
                          activeReaderData
                            ? "Show feed summary"
                            : current.readerCapability === "arxiv_html" || current.readerCapability === "pmc_jats"
                              ? "Read full paper"
                              : "Read full"
                        }
                        aria-pressed={!!activeReaderData}
                        title={withShortcut(
                          activeReaderData ? "Show feed summary" : "Read full page temporarily",
                          "feed-reader",
                        )}
                        disabled={loadingReaderKey === activeReaderKey}
                        onClick={() => loadFullArticle()}
                      >
                        {loadingReaderKey === activeReaderKey ? (
                          <LoaderCircle size={14} className="spin" />
                        ) : (
                          <BookOpen size={14} />
                        )}
                        <span>{activeReaderData ? "Full article" : "Read full"}</span>
                      </button>
                    )}
                    <KeepSplitButton
                      item={current}
                      bases={bases}
                      destination={destination}
                      busy={busy}
                      importing={pending === "import"}
                      open={keepMenuOpen}
                      onOpenChange={setKeepMenuOpen}
                      onSelectTarget={(value) => setTarget({ itemId: current.id, value })}
                      onKeep={(targetItem, to) => importRows([targetItem], to)}
                      onOpenMatch={openLibraryMatch}
                    />
                    <button
                      type="button"
                      className={compact}
                      aria-label="Ask"
                      title={withShortcut("Ask Gunther", "feed-ask")}
                      disabled={busy}
                      onClick={() => ask()}
                    >
                      <Sparkles size={14} />
                      <span>Ask</span>
                    </button>
                    {original && (
                      <a
                        className={compact + " feed-open-original"}
                        href={original.href}
                        title={`Open ${original.host}`}
                        aria-label={`Open ${original.host}`}
                        rel="noopener noreferrer"
                        target="_blank"
                      >
                        <ExternalLink size={14} />
                        <span>Open</span>
                      </a>
                    )}
                    <button
                      type="button"
                      className="gx-icon-button"
                      aria-label={focusMode ? "Exit focus reader" : "Focus reader"}
                      title={withShortcut(focusMode ? "Exit focus" : "Focus reader", "feed-focus")}
                      onClick={() => {
                        if (focusMode) exitFocus();
                        else {
                          saveListScroll();
                          setFocusMode(true);
                        }
                      }}
                    >
                      {focusMode ? <Minimize2 size={14} /> : <Maximize2 size={14} />}
                    </button>
                    <div
                      className="feed-more-wrap"
                      ref={moreMenuRef}
                      onBlur={(event) => {
                        if (moreOpen && !moreMenuRef.current?.contains(event.relatedTarget as Node | null)) {
                          setMoreOpen(false);
                        }
                      }}
                    >
                      <button
                        type="button"
                        ref={moreTriggerRef}
                        className="gx-icon-button"
                        aria-label="More actions"
                        aria-haspopup="menu"
                        aria-expanded={moreOpen}
                        onClick={() => setMoreOpen((v) => !v)}
                      >
                        <MoreHorizontal size={15} />
                      </button>
                      {moreOpen && (
                        <div
                          ref={morePanelRef}
                          className="gx-choice-menu feed-more-menu"
                          role="menu"
                          aria-label="More actions"
                          onKeyDown={onMoreMenuKeyDown}
                        >
                          <div className="feed-font-row" role="none">
                            <span>Text size</span>
                            <div className="gx-tabs" role="group" aria-label="Reader text size">
                              {(["sm", "md", "lg"] as FontScale[]).map((size) => (
                                <button
                                  key={size}
                                  type="button"
                                  role="menuitemradio"
                                  aria-checked={fontScale === size}
                                  className={fontScale === size ? "is-active" : ""}
                                  onClick={() => setFontScale(size)}
                                >
                                  {size === "sm" ? "A−" : size === "md" ? "A" : "A+"}
                                </button>
                              ))}
                            </div>
                          </div>
                          <button
                            type="button"
                            role="menuitem"
                            disabled={busy}
                            onClick={() => {
                              setMoreOpen(false);
                              moreTriggerRef.current?.focus();
                              triage([current], "dismissed");
                            }}
                          >
                            <ArchiveX size={14} />Dismiss entry (E)
                          </button>
                          {original && (
                            <button
                              type="button"
                              role="menuitem"
                              onClick={() => {
                                setMoreOpen(false);
                                moreTriggerRef.current?.focus();
                                void navigator.clipboard
                                  ?.writeText(original.href)
                                  .then(() => onNotify("Link copied."))
                                  .catch(() => undefined);
                              }}
                            >
                              <Copy size={14} />Copy link
                            </button>
                          )}
                        </div>
                      )}
                    </div>
                  </div>
                </div>
                <div className="feed-reading" tabIndex={0} ref={reader} aria-label="Article preview">
                  {article.loading && (
                    <div className="feed-trans-status" role="status">
                      <LoaderCircle size={13} className="spin" aria-hidden="true" />Translating…
                    </div>
                  )}
                  {article.error && (
                    <div className="feed-trans-status" role="status">
                      <span>{article.error}</span>
                      <button type="button" className={compact} onClick={article.retry}>
                        Retry translation
                      </button>
                    </div>
                  )}
                  <FeedArticle
                    workspaceId={workspaceId}
                    item={current}
                    activeCategory={category}
                    activeStreamId={filter}
                    reading={{
                      mode,
                      lang,
                      sourceLang: activeReaderData?.language ?? current.language,
                      translation: article.translation,
                    }}
                    showOriginal={showOriginal}
                    key={activeReaderKey}
                    readerData={activeReaderData}
                    readerError={activeReaderError}
                    loadingReader={loadingReaderKey === activeReaderKey}
                    fontScale={fontScale}
                    now={now}
                    onLoadReader={() => loadFullArticle(current, undefined, !!activeReaderError)}
                    onInvestigate={
                      current.trending ? () => ask([current], "investigate") : undefined
                    }
                    onNotify={onNotify}
                  />
                </div>
              </section>
            )}
          </div>
        )}

        {selected.length > 0 && (
          <div className="feed-batch" ref={batchBarRef} role="group" aria-label="Selected entries">
            <strong aria-live="polite">{selected.length} selected</strong>
            {batchTarget === null ? (
              <>
                <button type="button" className={primary} disabled={busy} onClick={() => setBatchTarget(commonDestination)}>
                  Keep in library…
                </button>
                <button type="button" className={compact} disabled={busy} onClick={() => ask()}>
                  <Sparkles size={14} />Ask Gunther
                </button>
                <button type="button" className={compact} disabled={busy} onClick={() => triage(selected, "read", true)}>
                  Mark read
                </button>
                <button type="button" className={compact} disabled={busy} onClick={() => triage(selected, "dismissed", true)}>
                  Dismiss
                </button>
                <button type="button" className={compact} disabled={busy} onClick={clear}>
                  Clear
                </button>
              </>
            ) : (
              <>
                <LibraryPicker
                  bases={bases}
                  value={batchTarget}
                  onChange={setBatchTarget}
                  placement="above"
                  noneLabel="Inbox"
                  label="Batch destination"
                  disabled={busy}
                />
                <button type="button" className={primary} disabled={busy} onClick={() => importRows(selected, batchTarget, true)}>
                  {pending === "import" && <LoaderCircle size={13} className="spin" />}Keep
                </button>
                <button type="button" className={compact} disabled={busy} onClick={() => setBatchTarget(null)}>
                  Cancel
                </button>
              </>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
