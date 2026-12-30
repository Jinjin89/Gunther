import type {
  ActivityItem, ActivityOpen, AskRetryOptions, ConversationCitation, FeedItemsAskOut, HomeInboxSummary, HomeRow,
  HomeSearchKind, HomeSectionIssue, HomeSummary,
} from "@gunther/contracts";
import {
  ArrowRight, BookPlus, CircleAlert, CircleCheck, Clock3, FileText, Globe2, LoaderCircle,
  MessageSquareText, Plus, Presentation, Rss, X,
} from "lucide-react";
import { useCallback, useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from "react";
import { kickActivity } from "../activity/events";
import { isActive } from "../activity/summary";
import { useActivity } from "../activity/useActivity";
import { ApiRequestError, knowledgeApi } from "../api";
import type { AtlasMode, KnowledgeBase } from "../atlas";
import { isWebCitation } from "../components/evidence/citationKind";
import { EvidencePanel } from "../components/evidence/EvidencePanel";
import { resetAskFeedsScope, useAskFeeds } from "../components/search/FeedsToggle";
import { HomeAsk } from "../components/search/HomeAsk";
import { SearchComposer, useAskTools, type HomeComposerMode, type SearchComposerHandle } from "../components/search/SearchComposer";
import { SearchResults } from "../components/search/SearchResults";
import { useAskSkills } from "../components/search/skills";
import { useKnowledgeSearch, type SubmittedSearch } from "../components/search/useKnowledgeSearch";
import { kindIcon } from "../contents/ContentsRow";
import { LibraryGlyph } from "../design/LibraryGlyph";
import type { ItemRef } from "../items/itemRef";
import { keyResultCitation } from "../keyResults/KeyResultsGroup";
import { readAnswerStyle, usableChoice, useApprovalMode, useDeviceChoice, useModelMenu, WEB_SEARCH_HINT } from "../models/askModel";
import { ModelPicker } from "../models/ModelPicker";
import { persistentStorage } from "../persistentStorage";
import { useHomeAsk } from "./useHomeAsk";

export type HomeCaptureKind = "note" | "link" | "file" | "image" | "recording" | "table";

interface HomePageProps {
  bases: KnowledgeBase[];
  /** False until the first library list has loaded, so empty states never flash. */
  basesReady?: boolean;
  inboxCount: number;
  /** Increment to move keyboard focus into the search composer. */
  focusRequest?: number;
  onCapture: (kind?: HomeCaptureKind) => void;
  onOpenBase: (id: string, mode?: AtlasMode) => void;
  onOpenActivity?: (target: ActivityOpen) => void;
  onOpenNote: (id: string) => void;
  /** Open a note or source in its own page; `queue` is what J / K step through. */
  onOpenItem?: (item: ItemRef, queue: ItemRef[]) => void;
  /** Coming back from an item, restore the search or conversation it came from. */
  resumeSearch?: boolean;
  onCreateBase: () => void;
  onOpenInbox: () => void;
  onOpenFeeds?: () => void;
  onFeedsUnreadChange?: (count: number) => void;
  initialFeedAsk?: (FeedItemsAskOut & { workspaceId: string }) | null;
  onNotify: (message: string) => void;
  resolveWorkspaceId: () => Promise<string>;
}

/** One trip to the item reader. Never carry Web consent or an Ask draft across pages. */
let homeReturn: ({ workspaceId: string } & (SubmittedSearch | { sessionId: string })) | null = null;

function useHomeSummary(resolveWorkspaceId: HomePageProps["resolveWorkspaceId"], items: ActivityItem[]) {
  const [workspaceId, setWorkspaceId] = useState<string | null>(null);
  const [checking, setChecking] = useState(false);
  const [summary, setSummary] = useState<HomeSummary | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  const scheduled = useRef<number | null>(null);
  const resolving = useRef<Promise<string> | null>(null);

  // A capture announces both sources and Inbox. Focus and visibility also arrive together.
  const refresh = useCallback(() => {
    if (scheduled.current !== null) return;
    scheduled.current = window.requestAnimationFrame(() => {
      scheduled.current = null;
      setRevision((value) => value + 1);
    });
  }, []);

  // A 409 can also mean the conversation was filed. Keep its draft bound to
  // the old ID until bootstrap tells us whether the workspace really changed.
  const rebootstrap = useCallback(() => {
    homeReturn = null;
    setSummary(null);
    setError(null);
    setChecking(true);
    setRevision((value) => value + 1);
  }, []);

  const load = useEffectEvent(async (signal: AbortSignal) => {
    let id = checking ? null : workspaceId;
    try {
      if (!id) {
        resolving.current ??= resolveWorkspaceId().finally(() => { resolving.current = null; });
        id = await resolving.current;
      }
      if (signal.aborted) return;
      if (!id) throw new Error("The workspace could not be identified.");
      if (workspaceId && id !== workspaceId) {
        // Refresh the app-owned library list, Inbox count and activity feed too.
        window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
        window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
        kickActivity();
      }
      setWorkspaceId(id);
      const next = await knowledgeApi.homeSummary(id, signal);
      if (signal.aborted) return;
      if (next.workspaceId !== id) throw new ApiRequestError("The workspace changed. Refresh Home to try again.", 409);
      setSummary(next);
      setError(null);
    } catch (reason) {
      if (signal.aborted) return;
      const conflict = reason instanceof ApiRequestError && reason.status === 409;
      // Retry once. A second mismatch needs an explicit retry, never a fetch loop.
      if (conflict && !checking) return rebootstrap();
      if (!id || conflict) setWorkspaceId(null);
      setError(reason instanceof Error ? reason.message : "Home could not be refreshed.");
    } finally {
      if (checking && !signal.aborted) setChecking(false);
    }
  });
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [revision]);

  useEffect(() => {
    if (checking) return;
    const visible = () => { if (document.visibilityState === "visible") refresh(); };
    window.addEventListener("gunther:sources-updated", refresh);
    window.addEventListener("gunther:inbox-updated", refresh);
    window.addEventListener("gunther:feeds-updated", refresh);
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", visible);
    return () => {
      window.removeEventListener("gunther:sources-updated", refresh);
      window.removeEventListener("gunther:inbox-updated", refresh);
      window.removeEventListener("gunther:feeds-updated", refresh);
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", visible);
      if (scheduled.current !== null) window.cancelAnimationFrame(scheduled.current);
      scheduled.current = null;
    };
  }, [checking, refresh]);

  const previous = useRef(items);
  useEffect(() => {
    const before = new Map(previous.current.map((item) => [item.id, item.state]));
    previous.current = items;
    if (!checking && items.some((item) => !isActive(item) && before.get(item.id) !== item.state)) refresh();
  }, [checking, items, refresh]);

  return { workspaceId, checking, rebootstrap, summary, error, refresh };
}

const plural = (count: number, singular: string) => `${count} ${singular}${count === 1 ? "" : "s"}`;
const shortDate = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });
const issueLabel: Record<HomeSectionIssue["section"] | "feeds", string> = {
  chats: "Chats", outputs: "Outputs", captures: "Recent captures", key_results: "Checked key results", inbox: "Inbox", feeds: "Feeds",
};

function inboxDetail(inbox?: HomeInboxSummary) {
  if (!inbox) return null;
  return [
    inbox.unfiled && `${inbox.unfiled} unfiled`,
    inbox.needsReview && `${plural(inbox.needsReview, "claim")} to review`,
  ].filter(Boolean).join(" · ") || inbox.latestTitle;
}

function ActivityRow({ item, onOpen }: { item: ActivityItem; onOpen: HomePageProps["onOpenActivity"] }) {
  const { state, open, progress } = item;
  const Icon = state === "failed" ? CircleAlert : state === "waiting" ? Clock3 : LoaderCircle;
  const content = <>
    <span className="gx-desk-mark" aria-hidden="true"><Icon size={18} className={state === "running" ? "is-spinning" : ""} /></span>
    <span className="gx-desk-copy">
      <strong>{item.title}</strong>
      <small>{[item.about, item.detail].filter(Boolean).join(" · ")}</small>
      {item.error && <small className="gx-desk-failure">{item.error}</small>}
      {progress !== null && <progress className="gx-desk-progress" value={progress} max={1} aria-label={item.title} />}
    </span>
  </>;
  return open && onOpen
    ? <button className="gx-desk-row" type="button" onClick={() => onOpen(open)}>{content}
        <span className="gx-desk-action">Open <ArrowRight size={14} /></span>
      </button>
    : <div className="gx-desk-row">{content}</div>;
}

// Six keeps the other sections close. Reserve the last place for a missing kind.
const CONTINUE_LIMIT = 6;
function continueRows(rows: HomeRow[]) {
  const first = rows.slice(0, CONTINUE_LIMIT);
  if (rows.length > first.length && first.every((row) => row.kind === first[0]?.kind)) {
    const other = rows.find((row) => row.kind !== first[0]?.kind);
    if (other) first[first.length - 1] = other;
  }
  return first;
}

function DeskRow({ row, base, onOpen }: { row: HomeRow; base: KnowledgeBase | undefined; onOpen: () => void }) {
  const capture = row.kind === "capture";
  const result = row.kind === "key_result";
  const Icon = capture ? (row.sourceKind ? kindIcon[row.sourceKind] : FileText)
    : result ? CircleCheck : row.kind === "output" ? Presentation : MessageSquareText;
  const libraries = row.libraries.map((library) => library.title).join(", ") || (capture ? "Inbox" : "");
  const context = [libraries, !result && row.detail, row.meta].filter(Boolean).join(" · ");
  const preview = !result && row.preview !== row.title && row.preview !== row.meta && row.preview;
  const date = new Date(row.at);
  return <button type="button" className="gx-desk-row" data-opens-evidence={result || undefined} onClick={onOpen}>
    <span className="gx-desk-mark" aria-hidden="true">
      {base ? <LibraryGlyph base={base} /> : <Icon size={18} />}
      {base && (capture || result) && <span><Icon size={12} /></span>}
    </span>
    <span className="gx-desk-copy">
      <strong>{row.title}</strong>
      <small className="gx-desk-substance">
        {context}
        {preview && <>{context && " · "}{capture && row.previewKind === "summary" && <><em>Summary</em>{" "}</>}{preview}</>}
      </small>
    </span>
    {!Number.isNaN(date.getTime()) && <time dateTime={row.at} title={date.toLocaleString()}>{shortDate.format(date)}</time>}
  </button>;
}

function HomeDesk({
  bases, basesReady, inboxCount, items, summary, error, refresh, onOpenActivity, onOpenInbox, onOpenFeeds,
  onOpenRow, onCapture, onCreateBase, onAskWithWeb, webAvailable,
}: Pick<HomePageProps, "bases" | "basesReady" | "inboxCount" | "onOpenInbox" | "onCapture" | "onCreateBase"> & {
  items: ActivityItem[];
  summary: HomeSummary | null;
  error: string | null;
  refresh: () => void;
  onOpenActivity: HomePageProps["onOpenActivity"];
  onOpenFeeds: HomePageProps["onOpenFeeds"];
  onOpenRow: (row: HomeRow, queue: HomeRow[]) => void;
  onAskWithWeb: () => void;
  webAvailable: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const jobs = items.filter((item) => isActive(item) || item.state === "failed");
  const waiting = summary?.inbox.total ?? inboxCount;
  const feedsUnread = (summary?.feedsSubscribed ?? 0) > 0 ? summary?.feedsUnread ?? 0 : 0;
  const attention = jobs.length > 0 || waiting > 0 || feedsUnread > 0;
  const recent = summary ? [...summary.chats, ...summary.outputs].sort((a, b) => Date.parse(b.at) - Date.parse(a.at)) : [];
  const captures = summary?.captures ?? [];
  const results = summary?.keyResults ?? [];
  const fresh = summary && !error && !summary.issues.length && basesReady && !bases.length
    && !attention && !recent.length && !captures.length && !results.length;

  const rows = (queue: HomeRow[]) => queue.map((row) => <DeskRow key={`${row.kind}:${row.id}`} row={row}
    base={bases.find((base) => base.id === row.libraries[0]?.id)} onOpen={() => onOpenRow(row, queue)} />);

  return <div className="gx-desk">
    {error && <div className="gx-desk-notice" role="alert">
      <span>{error}</span>
      <button className="gx-btn gx-btn-quiet gx-btn-sm" type="button" onClick={refresh}>Retry</button>
    </div>}
    {summary?.issues.map(({ section, message }) => <div key={section} className="gx-desk-notice" role="status">
      <strong>{issueLabel[section]}</strong> {message}
    </div>)}
    {attention && <section className="gx-desk-section">
      <h2>In progress &amp; needs attention</h2>
      {jobs.map((item) => <ActivityRow key={item.id} item={item} onOpen={onOpenActivity} />)}
      {waiting > 0 && <button className="gx-desk-row" type="button" onClick={onOpenInbox}>
        <span className="gx-desk-count" aria-hidden="true">{waiting}</span>
        <span className="gx-desk-copy">
          <strong>{plural(waiting, "capture")} waiting in Inbox</strong>
          <small>{inboxDetail(summary?.inbox)}</small>
        </span>
        <ArrowRight size={15} />
      </button>}
      {feedsUnread > 0 && <button className="gx-desk-row" type="button" onClick={onOpenFeeds}>
        <span className="gx-desk-mark" aria-hidden="true"><Rss size={15} /></span>
        <span className="gx-desk-copy">
          <strong>{feedsUnread} new in Feeds</strong>
          <small>Browse daily literature &amp; news streams</small>
        </span>
        <ArrowRight size={15} />
      </button>}
    </section>}
    {!summary && !error && <div role="status" aria-label="Loading Home">
      {[0, 1, 2].map((index) => <div className="gx-result-skeleton" key={index} aria-hidden="true"><i /><span><b /><b /></span></div>)}
    </div>}
    {recent.length > 0 && <section className="gx-desk-section">
      <h2>Continue</h2>
      {rows(expanded ? recent : continueRows(recent))}
      {recent.length > CONTINUE_LIMIT && <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm"
        aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>{expanded ? "Show less" : "Show more"}</button>}
    </section>}
    {captures.length > 0 && <section className="gx-desk-section">
      <h2>Recent captures</h2>
      {rows(captures)}
    </section>}
    {results.length > 0 && <section className="gx-desk-section">
      <h2>Checked key results</h2>
      {rows(results)}
    </section>}
    {fresh && <section className="gx-desk-section gx-desk-starters">
      <h2>Start with one thing</h2>
      <button className="gx-desk-row" type="button" onClick={() => onCapture()}>
        <Plus size={18} />
        <span className="gx-desk-copy"><strong>Capture</strong><small>PDF, note, web page, photo or recording</small></span>
      </button>
      <button className="gx-desk-row" type="button" onClick={onCreateBase}>
        <BookPlus size={18} />
        <span className="gx-desk-copy"><strong>Create a library</strong><small>Keep sources, questions and outputs together</small></span>
      </button>
      <button className="gx-desk-row" type="button" onClick={onAskWithWeb} disabled={!webAvailable}>
        <Globe2 size={18} />
        <span className="gx-desk-copy"><strong>Ask with Web</strong><small>{webAvailable ? "Get a cited answer even before capturing" : WEB_SEARCH_HINT}</small></span>
      </button>
    </section>}
  </div>;
}

export function HomePage({
  bases, basesReady = true, inboxCount, focusRequest = 0, resumeSearch = false,
  onCapture, onOpenBase, onOpenActivity, onOpenNote, onOpenItem, onCreateBase,
  onOpenInbox, onOpenFeeds, onFeedsUnreadChange, initialFeedAsk, onNotify, resolveWorkspaceId,
}: HomePageProps) {
  const { items } = useActivity();
  const { summary, error, refresh, workspaceId, checking, rebootstrap } = useHomeSummary(resolveWorkspaceId, items);
  useEffect(() => {
    if (summary && summary.workspaceId === workspaceId) onFeedsUnreadChange?.(summary.feedsUnread ?? 0);
  }, [summary, workspaceId, onFeedsUnreadChange]);
  const [mode, setMode] = useState<HomeComposerMode>(initialFeedAsk ? "ask" : "search");
  const [feedDraft, setFeedDraft] = useState(initialFeedAsk);
  const [feedSelection, setFeedSelection] = useState<string[] | null>(null);
  const [pendingFeedContext, setPendingFeedContext] = useState<string | null>(null);
  const inFlightFeedContext = useRef<{ question: string; feedContext: string } | null>(null);
  const [searchDraft, setSearchDraft] = useState("");
  const [searchKind, setSearchKind] = useState<HomeSearchKind>("all");
  const [searchIds, setSearchIds] = useState<string[]>([]);
  const [pendingScope, setPendingScope] = useState<string[] | null>(null);
  const [match, setMatch] = useState<{ sessionId: string; messageId: string } | null>(null);
  const [web, setWeb] = useState(false);
  const [webAvailable, setWebAvailable] = useState(false);
  const [approvalMode, setApprovalMode] = useApprovalMode();
  const askSkills = useAskSkills();
  const home = useRef<HTMLDivElement>(null);
  const composer = useRef<SearchComposerHandle>(null);
  const search = useKnowledgeSearch(rebootstrap);
  const { submitted, run, reset } = search;
  const homeAsk = useHomeAsk(workspaceId, rebootstrap, onNotify);
  const { shown, session, messages, pending, live, filing, deciding, draftState, setDraftState, open } = homeAsk;
  // Once saved, selected sources belong to this conversation. An explicit empty
  // selection also clears that server-side scope on the next question.
  const feedSources = feedSelection ?? session?.selectedSourceIds ?? [];
  useLayoutEffect(() => { setFeedSelection(null); }, [session?.id]);
  const { skill, budget } = draftState;
  const composerMode = shown ? "ask" : mode;
  const asking = composerMode === "ask";
  const feedsProps = useAskFeeds(session?.id ?? "home", workspaceId);
  const access = useAskTools("home", Boolean(workspaceId && !checking));
  const { onToolsChange } = access;
  const resetAccess = useCallback(() => {
    setWeb(false);
    onToolsChange(false);
  }, [onToolsChange]);
  const hasResults = !shown && submitted !== null;
  const queued = useRef<{ inputs: readonly unknown[]; question: string; retry: AskRetryOptions | undefined } | null>(null);
  // Never replay a queued draft or retry into a different conversation.
  useLayoutEffect(() => { queued.current = null; }, [shown, session?.id]);
  const { menu } = useModelMenu();
  const [deviceChoice, setDeviceChoice] = useDeviceChoice();
  const choice = usableChoice(menu, deviceChoice);
  const [evidence, setEvidence] = useState<ConversationCitation[]>([]);
  const inspection = useRef<AbortController | null>(null);

  // The composer can be used while the initial workspace bootstrap is in flight.
  // Move any unbound edits into the first workspace before dispatching a queued Ask.
  const initialDraft = useRef<Pick<typeof homeAsk, "draftState" | "setDraftState"> | null>(null);
  useLayoutEffect(() => {
    if (!workspaceId) initialDraft.current = { draftState, setDraftState };
    else if (initialDraft.current) {
      const initial = initialDraft.current.draftState;
      if (initial.text || initial.mentionIds || initial.skill) {
        setDraftState(initial);
        initialDraft.current.setDraftState({ text: "", mentionIds: null, skill: null, budget: "standard" });
      }
      initialDraft.current = null;
    }
  }, [workspaceId, draftState, setDraftState]);

  // Do not let an incoming draft pass through the unbound composer during bootstrap.
  useLayoutEffect(() => {
    if (!feedDraft || !workspaceId || checking) return;
    setFeedDraft(null);
    if (workspaceId !== feedDraft.workspaceId) {
      onNotify("The workspace changed. Choose the entries again in Feeds.");
      return;
    }
    const { prompt, knowledgeBaseId, sourceIds, feedContext } = feedDraft;
    setMode("ask");
    setDraftState({ text: prompt, mentionIds: knowledgeBaseId ? [knowledgeBaseId] : [], skill: null, budget: "standard" });
    setFeedSelection([...new Set(sourceIds)]);
    setPendingFeedContext(feedContext?.trim() || null);
  }, [checking, feedDraft, onNotify, setDraftState, workspaceId]);

  const clearSearch = useCallback(() => {
    setSearchDraft("");
    setSearchKind("all");
    setSearchIds([]);
    reset();
  }, [reset]);

  useLayoutEffect(() => {
    if (!checking) return;
    inspection.current?.abort();
    setEvidence([]);
    setMatch(null);
    queued.current = null;
    setFeedSelection(null);
    setPendingFeedContext(null);
    inFlightFeedContext.current = null;
    resetAccess();
    setMode("search");
    clearSearch();
  }, [checking, clearSearch, resetAccess]);

  // Chips, wrapping controls and multiline drafts all change how much of the
  // scrollport the sticky composer covers when focus moves between rows.
  useLayoutEffect(() => {
    const root = home.current;
    const bar = root?.querySelector<HTMLElement>(".gx-home-hero, .gx-home-followup-wrap");
    if (!root || !bar) return;
    const measure = () => root.style.setProperty("--gx-home-bar-height", `${bar.offsetHeight}px`);
    measure();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    observer?.observe(bar);
    return () => observer?.disconnect();
  }, [shown, checking, feedDraft]);

  useEffect(() => {
    let active = true;
    void Promise.resolve().then(async () => {
      if (!active) return;
      const health = await knowledgeApi.health();
      if (active) setWebAvailable(health.webSearchMode === "tavily");
    }).catch(() => { if (active) setWebAvailable(false); });
    return () => { active = false; };
  }, []);

  const scopeAvailable = (ids: readonly string[]) =>
    !ids.length || (basesReady && ids.every((id) => bases.some((base) => base.id === id)));
  // A null draft scope follows the latest saved turn, including a history
  // refresh after reconnecting. An explicit [] always means all libraries.
  const inherited = shown ? (pending !== null && pendingScope ? pendingScope : homeAsk.sessionScopeIds) : searchIds;
  const mentionIds = asking ? draftState.mentionIds ?? inherited : searchIds;
  const scopeReady = scopeAvailable(mentionIds);
  const unavailable = basesReady && !scopeReady;

  const runSearch = (query: string, ids: string[], kind: HomeSearchKind) => {
    // Facets and restored searches bypass the composer. Apply the API's
    // library count limit here too, and never drop a missing filter.
    if (!workspaceId || checking || ids.length > 20 || !scopeAvailable(ids)) return;
    void run(query, ids, kind, workspaceId);
  };
  const changeFilters = (ids: string[], kind: HomeSearchKind) => {
    setSearchIds(ids);
    setSearchKind(kind);
    if (submitted && !shown) runSearch(submitted.query, ids, kind);
  };

  const openHomeChat = async (sessionId: string, messageId?: string | null) => {
    if (!workspaceId || checking) return;
    setMatch(messageId ? { sessionId, messageId } : null);
    if (await open(sessionId)) return;
    onNotify("This conversation could not be opened on Home. It may have been filed.");
    refresh();
  };

  const restoreReturn = useEffectEvent(() => {
    if (!resumeSearch) homeReturn = null;
    if (!homeReturn || !workspaceId || checking) return;
    if ("query" in homeReturn && !basesReady) return;
    const saved = homeReturn;
    homeReturn = null;
    if (workspaceId !== saved.workspaceId || shown || submitted || searchDraft || mode !== "search") return;
    if ("sessionId" in saved) {
      void openHomeChat(saved.sessionId);
      return;
    }
    setSearchDraft(saved.query);
    setSearchIds(saved.baseIds);
    setSearchKind(saved.kind);
    runSearch(saved.query, saved.baseIds, saved.kind);
  });
  useEffect(() => { restoreReturn(); }, [resumeSearch, workspaceId, checking, basesReady]);

  // Permissions belong to just one question, even across Activity handoffs.
  useEffect(resetAccess, [session?.id, resetAccess]);

  const lastMessage = messages.at(-1);
  const wasPending = useRef(false);
  useEffect(() => {
    if (!checking && wasPending.current && pending === null) {
      if (shown && lastMessage) refresh();
      const pendingCtx = inFlightFeedContext.current;
      const draftText = homeAsk.draft.trim();
      if (pendingCtx && homeAsk.error && (!draftText || draftText === pendingCtx.question)) {
        setPendingFeedContext(pendingCtx.feedContext);
      }
      inFlightFeedContext.current = null;
    }
    if (pending === null) setPendingScope(null);
    wasPending.current = pending !== null;
  }, [checking, pending, shown, lastMessage, refresh, homeAsk.error, homeAsk.draft]);

  // Only seed a clarification when the user has no edits to restore.
  useEffect(() => {
    const research = lastMessage?.role === "assistant" ? lastMessage.context.research : null;
    if (research?.state !== "asking") return;
    setDraftState((draft) => draft.text || draft.skill || draft.mentionIds !== null ? {} : {
      skill: lastMessage?.context.skill?.name ?? "research",
      budget: research.budget || "standard",
    });
  }, [lastMessage?.id, setDraftState]);

  const returnToSearch = () => {
    homeAsk.close();
    queued.current = null;
    setMatch(null);
    setPendingFeedContext(null);
    inFlightFeedContext.current = null;
    resetAccess();
    setMode("search");
    composer.current?.focus();
  };
  const focusSearch = useEffectEvent(returnToSearch);
  useEffect(() => { if (focusRequest > 0) focusSearch(); }, [focusRequest]);
  useEffect(() => { if (!shown && !feedDraft) composer.current?.focus(); }, [shown, mode, feedDraft]);

  const resetDraftAccess = () => {
    queued.current = null;
    if (!shown && workspaceId) resetAskFeedsScope(workspaceId, "home");
    resetAccess();
  };

  const changeMode = (next: HomeComposerMode, query = searchDraft) => {
    if (shown || mode === next) return;
    if (next === "ask") {
      if (!homeAsk.draft) {
        setDraftState({ text: query, mentionIds: draftState.mentionIds?.length ? draftState.mentionIds : searchIds });
      }
    } else {
      if (!searchDraft) {
        setSearchDraft(homeAsk.draft);
        if (!submitted && !searchIds.length) setSearchIds(mentionIds);
      }
      resetDraftAccess();
    }
    setMode(next);
  };

  const clear = () => {
    resetDraftAccess();
    if (asking) {
      setFeedSelection([]);
      setPendingFeedContext(null);
      inFlightFeedContext.current = null;
      setDraftState({ text: "", mentionIds: [], skill: null, budget: "standard" });
    } else clearSearch();
  };

  const askNow = (question: string, retry?: AskRetryOptions) => {
    const text = question.trim();
    if (!workspaceId || checking || !text || pending !== null || deciding || filing || !scopeReady) return;
    if (retry?.knowledgeBaseIds && !scopeAvailable(retry.knowledgeBaseIds)) {
      onNotify("This question used an unavailable library. Edit the question and choose its scope before sending.");
      return;
    }
    const budgeted = skill && (askSkills.find((item) => item.command === skill)?.budgets.length ?? 0) > 1;
    // Repairs follow the current scope and model just like a question typed into the composer.
    const options: AskRetryOptions = retry && !retry.fixMessageId ? { ...retry } : {
      style: readAnswerStyle(),
      ...(retry?.fixMessageId ? { fixMessageId: retry.fixMessageId } : {}),
      ...(mentionIds.length ? { knowledgeBaseIds: mentionIds } : {}),
      ...(feedSources.length || session?.selectedSourceIds?.length ? { selectedSourceIds: feedSources } : {}),
      ...(skill ? { skill } : {}),
      ...(budgeted ? { budget } : {}),
    };
    // Off and All feeds both omit the group filter, even on a previously scoped retry.
    delete options.feedGroupIds;
    delete options.approvalMode;
    if (web && webAvailable) options.web = true;
    else delete options.web;
    // A fast reply can be saved before React paints the pending state.
    wasPending.current = true;
    setMatch(null);
    setPendingScope(options.knowledgeBaseIds ?? []);
    const feedContextToSend = !retry ? pendingFeedContext : null;
    if (feedContextToSend) {
      inFlightFeedContext.current = { question: text, feedContext: feedContextToSend };
      setPendingFeedContext(null);
    }
    void homeAsk.ask(text, {
      ...options,
      ...feedsProps.requestScope,
      ...(feedContextToSend ? { feedContext: feedContextToSend } : {}),
      approvalMode,
      useTools: access.tools,
      attachedFolderIds: access.attachedFolderIds,
      enabledMcpServerIds: access.enabledMcpIds,
      ...(choice.model && menu?.models.length ? { model: choice.model, effort: choice.effort } : {}),
    });
    resetAccess();
  };

  // Binding the draft to its first workspace replaces the draft object. Compare
  // its fields so an edit while waiting for feed metadata still cancels Enter.
  const submissionInputs = [
    mode, searchDraft, searchIds, draftState.text, draftState.mentionIds, skill, budget, web, approvalMode,
    access.tools, access.attachedFolderIds, access.enabledMcpIds, deviceChoice, feedSelection, pendingFeedContext,
  ];
  const submit = (question = homeAsk.draft, retry?: AskRetryOptions) => {
    if (checking) return;
    if (!workspaceId || (asking && !feedsProps.ready)) {
      queued.current = { inputs: submissionInputs, question, retry };
      if (!workspaceId && error) refresh();
      return;
    }
    queued.current = null;
    if (asking) askNow(question, retry);
    else runSearch(searchDraft, searchIds, searchKind);
  };
  useEffect(() => {
    if (!workspaceId) queued.current = null;
  }, [workspaceId, error]);
  const resumeSubmit = useEffectEvent(() => {
    const saved = queued.current;
    queued.current = null;
    if (saved && saved.inputs.every((value, index) => value === submissionInputs[index])) submit(saved.question, saved.retry);
  });
  useEffect(() => {
    if (!workspaceId || !queued.current || (asking && !feedsProps.ready)) return;
    let active = true;
    queueMicrotask(() => { if (active) resumeSubmit(); });
    return () => { active = false; };
  }, [workspaceId, asking, feedsProps.ready]);

  const openChat = (libraryId: string, sessionId: string, answerId?: string | null) => {
    persistentStorage.setItem(`gunther:active-session:${libraryId}`, sessionId);
    if (answerId) persistentStorage.setItem(`gunther:selected-message:${libraryId}`, answerId);
    else persistentStorage.removeItem(`gunther:selected-message:${libraryId}`);
    onOpenBase(libraryId, "ask");
  };

  const fileConversation = async (libraryId: string) => {
    if (!workspaceId || checking || filing || pending !== null) return;
    const sessionId = await homeAsk.file(libraryId);
    if (!sessionId) return;
    refresh();
    onNotify("Conversation filed in the library.");
    openChat(libraryId, sessionId);
  };

  const openItem = (item: ItemRef, queue: ItemRef[] = [item]) => {
    if (!workspaceId || checking) return;
    homeReturn = shown && session ? { workspaceId, sessionId: session.id }
      : hasResults ? { workspaceId, ...submitted } : null;
    if (onOpenItem) onOpenItem(item, queue);
    else if (item.type === "note") onOpenNote(item.id);
    else onOpenInbox();
  };

  useEffect(() => {
    setEvidence([]);
    return () => inspection.current?.abort();
  }, [submitted, shown]);

  const inspectResult = async (libraryId: string, resultId: string) => {
    if (!workspaceId || checking) return;
    const controller = new AbortController();
    inspection.current = controller;
    try {
      const results = await knowledgeApi.keyResults(libraryId, controller.signal, undefined, workspaceId);
      if (controller.signal.aborted) return;
      const result = results.find((entry) => entry.id === resultId);
      if (!result?.evidence.length) {
        onNotify("This key result no longer has current evidence.");
        refresh();
        return;
      }
      setEvidence(result.evidence.map(keyResultCitation));
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (reason instanceof ApiRequestError && reason.status === 409) return rebootstrap();
      onNotify(reason instanceof Error ? reason.message : "The evidence could not be opened.");
      refresh();
    }
  };

  const openHomeRow = (row: HomeRow, queue: HomeRow[]) => {
    inspection.current?.abort();
    setEvidence([]);
    const { target } = row;
    switch (target.kind) {
      case "home_chat":
        void openHomeChat(target.sessionId, target.messageId);
        break;
      case "library_chat":
      case "saved_answer":
        if (target.sessionId) openChat(target.libraryId, target.sessionId, target.answerId);
        else onOpenBase(target.libraryId);
        break;
      case "output":
        if (onOpenActivity) onOpenActivity({
          view: "library", libraryId: target.libraryId, tab: "outputs",
          conversationId: target.conversationId ?? null, typeId: target.typeId ?? null,
          lineageId: target.lineageId ?? null, artifactId: target.artifactId ?? null, planId: target.planId ?? null,
        });
        else onOpenBase(target.libraryId);
        break;
      case "item":
        openItem({ type: target.itemType, id: target.id }, queue.flatMap<ItemRef>(({ target: entry }) =>
          entry.kind === "item" ? [{ type: entry.itemType, id: entry.id }] : []));
        break;
      case "key_result":
        void inspectResult(target.libraryId, target.resultId);
        break;
      case "library":
        onOpenBase(target.libraryId);
        break;
    }
  };

  const focusFirstResult = () => {
    const first = home.current?.querySelector<HTMLElement>(".gx-results [data-result-item]");
    first?.focus();
    return Boolean(first);
  };
  if (checking || feedDraft) return <div className="gx-home">
    <div className="gx-desk" role="status">
      {error && !checking
        ? <div className="gx-desk-notice">{error}<button className="gx-btn gx-btn-quiet gx-btn-sm" onClick={refresh}>Retry</button></div>
        : <h1 className="gx-desk-notice">{checking ? "Refreshing workspace…" : "Opening Feeds draft…"}</h1>}
    </div>
  </div>;

  const scopeSummary = feedSources.length ? plural(feedSources.length, "source") : !mentionIds.length ? "All libraries" : unavailable ? "Unavailable library"
    : mentionIds.length > 1 ? `${mentionIds.length} libraries`
    : bases.find((base) => base.id === mentionIds[0])?.title ?? "Loading library…";
  const unifiedComposer = <>
    <SearchComposer
      ref={composer}
      mode={composerMode}
      inThread={shown}
      onModeChange={changeMode}
      bases={bases}
      value={asking ? homeAsk.draft : searchDraft}
      onValueChange={asking ? (text) => {
        if (!text) {
          if (feedSources.length) setFeedSelection([]);
          setPendingFeedContext(null);
        }
        homeAsk.setDraft(text);
      } : setSearchDraft}
      mentionIds={mentionIds}
      onMentionsChange={(ids) => {
        if (!asking) return changeFilters(ids, searchKind);
        if (feedSources.length) setFeedSelection([]);
        setPendingFeedContext(null);
        setDraftState({ mentionIds: ids });
      }}
      {...access}
      feedsProps={feedsProps}
      web={web}
      webAvailable={webAvailable}
      onWebChange={setWeb}
      approvalMode={approvalMode}
      onApprovalModeChange={setApprovalMode}
      draftChips={asking && (feedSources.length > 0 || Boolean(pendingFeedContext)) ? <>
        {feedSources.length > 0 && <button type="button" className="gx-mention gx-draft-chip" onClick={() => { setFeedSelection([]); setPendingFeedContext(null); }}
          title="Clear source selection" aria-label={`Clear selection of ${plural(feedSources.length, "source")} from Feeds`}>
          <Rss size={12} /><span>{plural(feedSources.length, "source")} from Feeds</span><X size={11} />
        </button>}
        {pendingFeedContext && <button type="button" className="gx-mention gx-draft-chip" onClick={() => setPendingFeedContext(null)}
          title="Remove attached feed excerpts" aria-label="Remove attached feed excerpts">
          <Rss size={12} /><span>Feed excerpts attached</span><X size={11} />
        </button>}
      </> : undefined}
      busy={asking ? pending !== null : search.searching}
      disabled={filing || deciding || !scopeReady}
      stopLabel={live?.research && !live.text ? "Stop and write" : "Stop"}
      onStop={homeAsk.cancel}
      skill={asking ? skill : null}
      onSkillChange={(skill) => setDraftState({ skill, budget: "standard" })}
      budget={budget}
      onBudgetChange={(budget) => setDraftState({ budget })}
      onSubmit={submit}
      onOpenLibrary={(id) => onOpenBase(id)}
      onClear={clear}
      onArrowDown={hasResults ? focusFirstResult : undefined}
      picker={<ModelPicker menu={menu} choice={choice} onChange={setDeviceChoice} placement={shown ? "up" : "down"} />}
    />
    {unavailable && <div className="gx-inline-alert" role="alert">
      <CircleAlert size={14} />Unavailable library — remove or choose another
    </div>}
  </>;

  return <div ref={home} className={hasResults ? "gx-home has-results" : "gx-home"} data-mode={composerMode}>
    {!shown && !hasResults && <h1 className="gx-sr-only">{asking ? "Ask Gunther" : "Home"}</h1>}
    {shown ? <HomeAsk
      session={session}
      bases={bases}
      messages={messages}
      pending={pending}
      live={live}
      actions={homeAsk.actions}
      error={homeAsk.error}
      active={shown}
      composer={unifiedComposer}
      scopeSummary={scopeSummary}
      webUsedInSession={messages.some((message) => message.context.webSearched || message.citations.some(isWebCitation))}
      workspaceId={workspaceId}
      filing={filing}
      scopeReady={Boolean(workspaceId && !checking && scopeReady)}
      focusMessageId={match && match.sessionId === session?.id ? match.messageId : null}
      onAsk={submit}
      onBackToSearch={returnToSearch}
      onNew={() => {
        setFeedSelection(null);
        setPendingFeedContext(null);
        inFlightFeedContext.current = null;
        homeAsk.fresh();
        setMatch(null);
        resetAccess();
        setMode("ask");
        clearSearch();
      }}
      onFile={(id) => void fileConversation(id)}
      onOpenSource={openItem}
      onNotify={onNotify}
      onApproveAndAuto={(card, queries) => {
        homeAsk.actions.decide(card, "approve", queries, true);
      }}
      brief={{
        updating: homeAsk.briefUpdating,
        save: homeAsk.saveBrief,
        retry: () => void homeAsk.refreshBrief(),
        ask: (text) => { homeAsk.setDraft(text); composer.current?.focus(); },
      }}
    /> : <>
      <div className="gx-home-hero">{unifiedComposer}</div>
      {submitted ? <SearchResults
        bases={bases}
        submitted={submitted}
        response={search.response}
        searching={search.searching}
        error={search.error}
        onKindChange={(kind) => changeFilters(searchIds, kind)}
        onOpenRow={openHomeRow}
        onSwitchToAsk={() => { changeMode("ask", submitted.query); composer.current?.focus(); }}
        onClearFilters={() => changeFilters([], "all")}
        onExit={() => composer.current?.focus()}
      /> : <HomeDesk
        bases={bases}
        basesReady={basesReady}
        inboxCount={inboxCount}
        items={items}
        summary={summary}
        error={error}
        refresh={refresh}
        onOpenActivity={onOpenActivity}
        onOpenInbox={onOpenInbox}
        onOpenFeeds={onOpenFeeds}
        onOpenRow={openHomeRow}
        onCapture={() => { if (workspaceId) onCapture(); }}
        onCreateBase={onCreateBase}
        webAvailable={webAvailable}
        onAskWithWeb={() => { changeMode("ask"); setWeb(true); composer.current?.focus(); }}
      />}
      {evidence[0] && <EvidencePanel citation={evidence[0]} passages={evidence} onClose={() => setEvidence([])}
        onOpenSource={(id) => { setEvidence([]); openItem({ type: "source", id }); }} />}
    </>}
  </div>;
}
