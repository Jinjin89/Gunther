import { persistentStorage } from "./persistentStorage";
import { ActivityStatus } from "./activity/ActivityStatus";
import { publishRecordingStatus } from "./activity/recordingStatus";
import { ActivityProvider } from "./activity/useActivity";
import { Check } from "lucide-react";
import type { ActivityOpen, CreateKnowledgeBaseInput, FeedItemsAskOut, NotebookNote, OutputActivityOpen, TrashItem } from "@gunther/contracts";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { KnowledgeBase } from "./atlas";
import { AtlasPage, AtlasRail, AtlasTitlebar, type AtlasView } from "./components/AtlasChrome";
import { useSidebarLayout } from "./components/useSidebarLayout";
import { AccountPageV2, CaptureSheet, CreateKnowledgeBaseSheet, SettingsPageV2, type CaptureKind } from "./components/AtlasUtilities";
import { openSettings } from "./components/SettingsLayout";
import { AtlasLibraryPage } from "./pages/AtlasLibraryPage";
import { FeedsPage } from "./pages/FeedsPage";
import { HomePage, type HomeCaptureKind } from "./pages/HomePage";
import { InboxPageV3 } from "./pages/InboxPage";
import { KnowledgeBaseWorkspace } from "./pages/KnowledgeBaseWorkspace";
import { LibraryActions } from "./components/LibraryActions";
import { outputTargetKey } from "./outputs/artifactConversations";
import { discardOutputEdit } from "./outputs/EditPane";
import { NotebookPage } from "./pages/NotebookPage";
import { TrashPage } from "./pages/TrashPage";
import { knowledgeApi } from "./api";
import { FEED_CHECK_MS, feedsApi, isFeedWorkspaceConflict, refreshDueFeeds } from "./feedsApi";
import { loadStoredCaptures } from "./localCaptureQueue";
import { isTauriRuntime, listenForCaptureSaved, listenForMenuCommand, listenForOpenSearch, openCaptureWindow, type MenuCommand } from "./capture/captureBridge";
import { persistAssetCapture, persistTextCapture } from "./capture/capturePersistence";
import { CAPTURE_SWITCH_DOM_EVENT, type CaptureLaunchRequest } from "./capture/captureTypes";
import type { RecorderSnapshot } from "./components/LectureRecorder";
import { applyTheme, readThemePreference, resolveTheme, THEME_STORAGE_KEY, watchSystemTheme, type ThemePreference } from "./design/theme";
import { ItemPage } from "./items/ItemPage";
import { OPEN_SETTINGS_EVENT } from "./models/askModel";
import { OPEN_HOME_SESSION_KEY } from "./pages/useHomeAsk";
import { itemKey, sameItem, type ItemRef } from "./items/itemRef";
import { ShortcutSheet } from "./shortcuts/ShortcutSheet";
import { formatCombo, useShortcut } from "./shortcuts/shortcuts";
import { moveToTrash, restoreFromTrash, trashedMessage } from "./trash/trash";
import "./atlas.css";

type RecordingContext = "lecture" | "meeting" | "memo";
type PageView = Exclude<AtlasView, "item">;

const WORKSPACE_ID_STORAGE_KEY = "gunther:workspace-id";
const PROFILE_STORAGE_KEY = "gunther:profile";
const DEFAULT_PROFILE_NAME = "Knowledge explorer";
const VIEW_LABEL: Record<PageView, string> = { home: "Home", library: "Libraries", base: "Library", notebook: "Notebook", inbox: "Inbox", feeds: "Feeds", settings: "Settings", account: "Account", trash: "Trash" };

/** A toast's one follow-up, such as Undo after moving something to Trash. */
interface ToastAction {
  label: string;
  run: () => void;
}

export type Notify = (message: string, action?: ToastAction) => void;

interface OpenItemState {
  ref: ItemRef;
  from: PageView;
  queue: ItemRef[];
}

/** The local profile name, or an empty string while it is still the placeholder. */
const readProfileName = () => {
  try {
    const profile = JSON.parse(persistentStorage.getItem(PROFILE_STORAGE_KEY) ?? "null") as { name?: unknown } | null;
    const name = typeof profile?.name === "string" ? profile.name.trim() : "";
    return name === DEFAULT_PROFILE_NAME ? "" : name;
  } catch {
    return "";
  }
};

let storedCaptureRecovery: Promise<number> | null = null;

const recoverStoredCaptures = (workspaceId: string | null) => {
  if (!storedCaptureRecovery) {
    storedCaptureRecovery = (async () => {
      if (!workspaceId) return 0;
      const bootstrap = await knowledgeApi.workspaceBootstrap();
      if (bootstrap.workspaceId !== workspaceId) return 0;
      const captures = loadStoredCaptures();
      let recovered = 0;
      for (const capture of captures.filter((candidate) => candidate.workspaceId === workspaceId)) {
        try {
          const result = await persistTextCapture({
            title: capture.title,
            content: capture.content,
            kind: capture.kind as CaptureKind,
            baseId: capture.baseId,
            captureId: capture.id,
            url: capture.url,
            workspaceId,
          });
          if (result.savedToService) recovered += 1;
        } catch {
          // Keep the local retry copy untouched until the service is available.
        }
      }
      return recovered;
    })().finally(() => {
      storedCaptureRecovery = null;
    });
  }
  return storedCaptureRecovery;
};

export default function App() {
  const [bases, setBases] = useState<KnowledgeBase[]>([]);
  const [basesReady, setBasesReady] = useState(false);
  const [view, setView] = useState<AtlasView>("home");
  const [activeBaseId, setActiveBaseId] = useState<string | null>(null);
  const [outputActivity, setOutputActivity] = useState<OutputActivityOpen | null>(null);
  const trashedOutputs = useRef(new Map<string, OutputActivityOpen>());
  const clearOutputActivity = useCallback((target: OutputActivityOpen) => {
    setOutputActivity((current) => current === target ? null : current);
  }, []);
  const editDirty = useRef(false);
  const chatVisible = useRef(true);
  const onChatVisible = useCallback((value: boolean) => { chatVisible.current = value; }, []);
  const sidebar = useSidebarLayout(view === "base");
  const [captureOpen, setCaptureOpen] = useState(false);
  const [captureRecordingActive, setCaptureRecordingActive] = useState(false);
  const [captureKind, setCaptureKind] = useState<CaptureKind | null>(null);
  const [captureTargetBaseId, setCaptureTargetBaseId] = useState<string | null>(null);
  const [recordingContext, setRecordingContext] = useState<RecordingContext>("lecture");
  const [createBaseOpen, setCreateBaseOpen] = useState(false);
  const [editingBaseId, setEditingBaseId] = useState<string | null>(null);
  const [themePreference, setThemePreference] = useState<ThemePreference>(readThemePreference);
  const [, setSystemThemeVersion] = useState(0);
  const theme = resolveTheme(themePreference);
  const [toast, setToast] = useState<{ id: number; message: string; action?: ToastAction } | null>(null);
  const [focusNoteId, setFocusNoteId] = useState<string | null>(null);
  const [inboxCount, setInboxCount] = useState(0);
  const [feedsUnread, setUnreadCount] = useState(0);
  const unreadRevision = useRef(0);
  const setFeedsUnread = useCallback((count: number) => {
    // A page update supersedes any count request started by an earlier event.
    unreadRevision.current++;
    setUnreadCount(count);
  }, []);
  const [feedAsk, setFeedAsk] = useState<(FeedItemsAskOut & { workspaceId: string }) | null>(null);
  const feedVisit = useRef(0);
  const [searchFocusRequest, setSearchFocusRequest] = useState(0);
  const [serviceOnline, setServiceOnline] = useState(true);
  const checkServiceRef = useRef<() => void>(() => undefined);
  const [profileName, setProfileName] = useState(readProfileName);
  // A persisted id is useful diagnostics, but it is never trusted as the
  // active destination until this launch has verified it with the backend.
  const [workspaceId, setWorkspaceId] = useState<string | null>(null);
  const [captureWorkspaceId, setCaptureWorkspaceId] = useState<string | null>(null);
  const [openItemState, setOpenItemState] = useState<OpenItemState | null>(null);
  const [itemTitle, setItemTitle] = useState("");
  const [lastItemKey, setLastItemKey] = useState<string | null>(null);
  const [homeResume, setHomeResume] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const toastTimer = useRef<number | null>(null);

  const activeBase = bases.find((base) => base.id === activeBaseId);
  const editingBase = editingBaseId ? bases.find((base) => base.id === editingBaseId) : undefined;
  const pendingCount = inboxCount;

  const refreshWorkspaceId = useCallback(async () => {
    const bootstrap = await knowledgeApi.workspaceBootstrap();
    persistentStorage.setItem(WORKSPACE_ID_STORAGE_KEY, bootstrap.workspaceId);
    setWorkspaceId(bootstrap.workspaceId);
    return bootstrap.workspaceId;
  }, []);

  const refreshKnowledgeBases = useCallback(async () => {
    setBases(await knowledgeApi.knowledgeBases());
  }, []);

  const notify = useCallback<Notify>((message, action) => {
    setToast((current) => ({ id: (current?.id ?? 0) + 1, message, ...(action ? { action } : {}) }));
    if (toastTimer.current) window.clearTimeout(toastTimer.current);
    // An offer to undo stays long enough to read and reach.
    toastTimer.current = window.setTimeout(() => setToast(null), action ? 6000 : 2800);
  }, []);

  const openCapture = useCallback((rawKind: CaptureKind | null = null, context: RecordingContext = "lecture", targetBaseId: string | null = null) => {
    // A click handler passed straight in hands over its event; only a real kind gets through
    // (an event cannot be serialised for the capture window).
    const kind = typeof rawKind === "string" ? rawKind : null;
    if (isTauriRuntime()) {
      void openCaptureWindow({
        kind,
        recordingContext: context,
        targetBaseId,
        source: view,
      }).catch((reason: unknown) => {
        notify(reason instanceof Error ? `Capture could not open: ${reason.message}` : "Capture could not open.");
      });
      return;
    }
    if (captureOpen && captureRecordingActive) {
      // The recording keeps going; the open Capture switches to what was asked for.
      window.dispatchEvent(new CustomEvent(CAPTURE_SWITCH_DOM_EVENT, { detail: { kind, recordingContext: context, targetBaseId } satisfies CaptureLaunchRequest }));
      return;
    }
    setCaptureRecordingActive(false);
    const lastVerifiedWorkspaceId = workspaceId;
    setCaptureWorkspaceId(null);
    void refreshWorkspaceId()
      .then(setCaptureWorkspaceId)
      .catch(() => setCaptureWorkspaceId(lastVerifiedWorkspaceId));
    setCaptureKind(kind);
    setCaptureTargetBaseId(targetBaseId);
    setRecordingContext(context);
    setCaptureOpen(true);
  }, [captureOpen, captureRecordingActive, notify, refreshWorkspaceId, view, workspaceId]);

  // Unsaved text in Capture's other tabs, so saving a recording leaves it open.
  const captureUnsavedRef = useRef(false);
  const trackCaptureSnapshot = useCallback((snapshot: RecorderSnapshot, title: string, hasUnreviewedWork: boolean) => {
    captureUnsavedRef.current = hasUnreviewedWork;
    // In the desktop app the Capture window reports its own status; here the sheet is the recorder.
    if (!isTauriRuntime()) publishRecordingStatus({ ...snapshot, title });
  }, []);

  /** Move to a top-level view; Home only restores a search when coming back from a result. */
  const navigate = useCallback((next: AtlasView) => {
    if (!discardOutputEdit(editDirty)) return;
    setHomeResume(false);
    setView(next);
  }, []);

  const openSearch = useCallback(() => {
    navigate("home");
    setSearchFocusRequest((current) => current + 1);
  }, [navigate]);

  const openItem = useCallback((ref: ItemRef, from: PageView, queue: ItemRef[] = [ref]) => {
    if (!discardOutputEdit(editDirty)) return;
    setOpenItemState({ ref, from, queue: queue.some((candidate) => sameItem(candidate, ref)) ? queue : [ref, ...queue] });
    setItemTitle("");
    setLastItemKey(itemKey(ref));
    setView("item");
  }, []);

  const originOf = useCallback((current: AtlasView): PageView => current === "item" ? openItemState?.from ?? "inbox" : current, [openItemState]);

  const closeItem = useCallback(() => {
    const from = openItemState?.from ?? "inbox";
    setHomeResume(from === "home");
    setView(from);
  }, [openItemState]);

  const stepItem = useCallback((delta: number) => {
    setOpenItemState((current) => {
      if (!current) return current;
      const index = current.queue.findIndex((candidate) => sameItem(candidate, current.ref));
      const next = current.queue[index + delta];
      if (!next) return current;
      setLastItemKey(itemKey(next));
      setItemTitle("");
      return { ...current, ref: next };
    });
  }, []);

  // The open item is done with (decided, or moved to Trash): move to the next one.
  const advanceItem = useCallback(() => {
    const current = openItemState;
    if (!current) return;
    const index = current.queue.findIndex((candidate) => sameItem(candidate, current.ref));
    const remaining = current.queue.filter((candidate) => !sameItem(candidate, current.ref));
    const next = remaining[Math.min(Math.max(index, 0), remaining.length - 1)];
    if (next) {
      setOpenItemState({ ...current, ref: next, queue: remaining });
      setLastItemKey(itemKey(next));
      setItemTitle("");
    } else {
      setOpenItemState({ ...current, queue: remaining });
      setHomeResume(current.from === "home");
      setView(current.from);
    }
  }, [openItemState]);

  const resolveItem = useCallback((message: string) => {
    notify(message);
    advanceItem();
  }, [advanceItem, notify]);

  const reopenRestoredOutput = useCallback((entry: TrashItem) => {
    if (entry.kind !== "output") return;
    const target = entry.open ?? trashedOutputs.current.get(entry.id);
    trashedOutputs.current.delete(entry.id);
    if (target && outputTargetKey(target) && discardOutputEdit(editDirty)) {
      setActiveBaseId(target.libraryId);
      setView("base");
      setOutputActivity({ ...target });
    }
  }, []);

  const undoTrash = useCallback(async (entry: TrashItem) => {
    try {
      const restored = await restoreFromTrash(entry);
      if (entry.kind === "library") await refreshKnowledgeBases();
      reopenRestoredOutput({ ...restored, open: restored.open ?? entry.open ?? null });
      notify(`Restored “${entry.title}”.`);
    } catch (reason) {
      notify(reason instanceof Error ? reason.message : `“${entry.title}” could not be restored.`);
    }
  }, [notify, refreshKnowledgeBases, reopenRestoredOutput]);

  // Something went to Trash: offer Undo, and stop showing a library that went.
  const trashed = useCallback((entry: TrashItem, reopen?: OutputActivityOpen) => {
    if (reopen) trashedOutputs.current.set(entry.id, reopen);
    notify(trashedMessage(entry), { label: "Undo", run: () => void undoTrash(entry) });
    if (entry.kind !== "library") return;
    setBases((current) => current.filter((base) => base.id !== entry.id));
    if (view === "base" && activeBaseId === entry.id) navigate("library");
  }, [activeBaseId, navigate, notify, undoTrash, view]);

  const runToastAction = useCallback(() => {
    const action = toast?.action;
    if (!action) return;
    setToast(null);
    action.run();
  }, [toast]);

  const openQuickNote = useCallback(async () => {
    try {
      const created = await knowledgeApi.createNote();
      window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
      openItem({ type: "note", id: created.id }, originOf(view));
    } catch (reason) {
      notify(reason instanceof Error ? `Note not created: ${reason.message}` : "A new note could not be created.");
    }
  }, [notify, openItem, originOf, view]);

  const openBase = useCallback((id: string) => {
    if (view === "base" && activeBaseId === id) return true;
    if (!discardOutputEdit(editDirty)) return false;
    chatVisible.current = true;
    setActiveBaseId(id);
    setView("base");
    return true;
  }, [activeBaseId, view]);

  useLayoutEffect(() => {
    // A delayed create must never take over a later visit or a different workspace.
    return () => { feedVisit.current++; };
  }, [view, workspaceId]);

  const handleAskFromFeeds = useCallback(async (handoff: FeedItemsAskOut) => {
    if (!workspaceId) return;
    const id = handoff.knowledgeBaseId;
    if (id && bases.some((base) => base.id === id)) {
      const visit = feedVisit.current;
      const selectedSourceIds = [...new Set(handoff.sourceIds)];
      const session = await knowledgeApi.createSession(id, { focusChapterId: null, selectedSourceIds }, workspaceId);
      if (visit !== feedVisit.current) return;
      if (session.knowledgeBaseId !== id || session.archived) throw new Error("Could not start a new library chat.");
      // The chat and its source picker must agree on the scope before either mounts.
      const selection = selectedSourceIds.length ? { mode: "selected", sourceIds: selectedSourceIds } : { mode: "all" };
      persistentStorage.setItem(`gunther:library-sources:${id}`, JSON.stringify(selection));
      persistentStorage.setItem(`gunther:active-session:${id}`, session.id);
      persistentStorage.removeItem(`gunther:selected-message:${id}`);
      persistentStorage.removeItem(`gunther:open-source:${id}`);
      persistentStorage.setItem(`gunther:ask-draft:${id}`, handoff.prompt);
      setOutputActivity(null);
      openBase(id);
      return;
    }
    // Home keeps a missing library as an unavailable mention until the user edits it.
    persistentStorage.removeItem(OPEN_HOME_SESSION_KEY);
    setSearchFocusRequest(0);
    setFeedAsk({ ...handoff, workspaceId });
    navigate("home");
  }, [bases, navigate, openBase, workspaceId]);

  useEffect(() => {
    // Home takes ownership on mount. A later visit must never replay the prompt.
    if (feedAsk) setFeedAsk(null);
  }, [feedAsk]);

  /** Go to the page an Activity row stands for; also works when that page is already open. */
  const openActivity = useCallback((target: ActivityOpen) => {
    if (target.view === "item") {
      openItem({ type: "source", id: target.id }, originOf(view));
    } else if (target.view === "library") {
      if (target.tab === "ask" && !discardOutputEdit(editDirty)) return;
      if (!openBase(target.libraryId)) return;
      if (target.tab === "outputs") {
        setOutputActivity(outputTargetKey(target) ? { ...target } : null);
      }
      if (target.tab === "ask" && target.sessionId) {
        persistentStorage.setItem(`gunther:active-session:${target.libraryId}`, target.sessionId);
      }
      if (target.tab === "ask") {
        window.dispatchEvent(new CustomEvent("gunther:open-session", { detail: { libraryId: target.libraryId, sessionId: target.sessionId } }));
      }
    } else {
      persistentStorage.setItem(OPEN_HOME_SESSION_KEY, target.sessionId);
      navigate("home");
      window.dispatchEvent(new CustomEvent(OPEN_HOME_SESSION_KEY, { detail: { sessionId: target.sessionId } }));
    }
  }, [navigate, openBase, openItem, originOf, view]);

  /** Whether the page on screen already shows what an Activity row would open. */
  const isActivityHere = useCallback((target: ActivityOpen) => {
    if (target.view === "item") return view === "item" && openItemState?.ref.type === "source" && openItemState.ref.id === target.id;
    if (target.view === "library") {
      if (target.tab === "outputs" && outputTargetKey(target)) return false;
      return view === "base" && activeBaseId === target.libraryId && chatVisible.current;
    }
    return view === "home";
  }, [activeBaseId, openItemState, view]);

  const exportBase = useCallback(async () => {
    if (!activeBase) return;
    notify("Preparing a complete local workbook…");
    try {
      const boundWorkspaceId = await refreshWorkspaceId();
      const [
        metadataItems, sourceSummaries, knowledgeUnits, sessionSummaries, proposals,
        artifactSummaries, keyResults,
      ] = await Promise.all([
        knowledgeApi.knowledgeBases(),
        knowledgeApi.sources(activeBase.id),
        knowledgeApi.knowledgeUnits(activeBase.id),
        knowledgeApi.sessions(activeBase.id, true),
        knowledgeApi.proposals(activeBase.id),
        knowledgeApi.artifacts(activeBase.id, boundWorkspaceId),
        knowledgeApi.keyResults(activeBase.id),
      ]);
      const [indexedSources, sessions, artifacts] = await Promise.all([
        Promise.all(sourceSummaries.map((source) => knowledgeApi.source(source.id))),
        Promise.all(sessionSummaries.map((session) => knowledgeApi.session(session.id))),
        Promise.all(artifactSummaries.map((artifact) => knowledgeApi.artifact(activeBase.id, artifact.id, boundWorkspaceId))),
      ]);
      const payload = {
        format: "gunther-local-workbook-v3",
        exportedAt: new Date().toISOString(),
        ownerProfile: (() => { try { return JSON.parse(persistentStorage.getItem("gunther:profile") ?? "null") as unknown; } catch { return null; } })(),
        knowledgeBase: metadataItems.find((item) => item.id === activeBase.id) ?? activeBase,
        indexedSources,
        knowledgeUnits,
        sessions,
        proposals,
        artifacts,
        keyResults,
        reviewModel: "durable-unified-inbox",
      };
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `${activeBase.id}.gunther.json`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1_000);
      const plural = (count: number, singular: string) => `${count} ${singular}${count === 1 ? "" : "s"}`;
      notify(`Exported ${plural(indexedSources.length, "source")}, ${plural(sessions.length, "session")}, ${plural(knowledgeUnits.length, "knowledge unit")}, and ${plural(artifacts.length, "Artifact version")}.`);
    } catch (reason) {
      notify(reason instanceof Error ? `Export failed: ${reason.message}` : "The complete workbook could not be exported.");
    }
  }, [activeBase, notify, refreshWorkspaceId]);

  useEffect(() => {
    if (!serviceOnline) return;
    void refreshKnowledgeBases().catch(() => undefined).finally(() => setBasesReady(true));
  }, [refreshKnowledgeBases, serviceOnline]);
  useEffect(() => {
    const refreshSourceCounts = () => void refreshKnowledgeBases().catch(() => undefined);
    window.addEventListener("gunther:sources-updated", refreshSourceCounts);
    return () => window.removeEventListener("gunther:sources-updated", refreshSourceCounts);
  }, [refreshKnowledgeBases]);
  useEffect(() => {
    // Anything can ask for Settings to open.
    const showSettings = () => navigate("settings");
    window.addEventListener(OPEN_SETTINGS_EVENT, showSettings);
    return () => window.removeEventListener(OPEN_SETTINGS_EVENT, showSettings);
  }, [navigate]);
  useLayoutEffect(() => { setFeedsUnread(0); }, [workspaceId, setFeedsUnread]);
  useEffect(() => {
    if (!workspaceId) return;
    const controller = new AbortController();
    const attempts = new Map<string, number>();
    let checking = false;
    const check = async () => {
      if (checking || controller.signal.aborted) return;
      checking = true;
      try {
        await refreshDueFeeds(workspaceId, controller.signal, attempts);
      } catch (reason) {
        // Keep cached entries available offline. The next check will retry.
        if (!controller.signal.aborted && isFeedWorkspaceConflict(reason)) checkServiceRef.current();
      } finally {
        checking = false;
      }
    };
    const visible = () => { if (document.visibilityState === "visible") void check(); };
    void check();
    const interval = window.setInterval(check, FEED_CHECK_MS);
    document.addEventListener("visibilitychange", visible);
    return () => {
      controller.abort();
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [workspaceId]);
  useEffect(() => {
    const refresh = (event: Event) => {
      const detail = (event as CustomEvent<number | { unread?: number; feedsUnread?: number }>).detail;
      const count = typeof detail === "number" ? detail : detail?.feedsUnread ?? detail?.unread;
      if (typeof count === "number") return setFeedsUnread(count);
      // Home already refreshes its summary on this event.
      if (view === "home" || !workspaceId) return;
      const current = ++unreadRevision.current;
      void feedsApi.listItems(workspaceId, { limit: 1 }).then(({ counts }) => {
        if (current === unreadRevision.current) setFeedsUnread(counts.unread);
      }).catch(() => undefined);
    };
    window.addEventListener("gunther:feeds-updated", refresh);
    return () => {
      unreadRevision.current++;
      window.removeEventListener("gunther:feeds-updated", refresh);
    };
  }, [view, workspaceId, setFeedsUnread]);
  useEffect(() => {
    const refreshInboxCount = () => void knowledgeApi.inbox().then((items) => setInboxCount(items.length)).catch(() => undefined);
    refreshInboxCount();
    window.addEventListener("gunther:inbox-updated", refreshInboxCount);
    return () => window.removeEventListener("gunther:inbox-updated", refreshInboxCount);
  }, []);
  useEffect(() => {
    let active = true;
    const recover = () => void refreshWorkspaceId().then((currentWorkspaceId) => {
      if (active) setServiceOnline(true);
      return recoverStoredCaptures(currentWorkspaceId);
    }).then((recovered) => {
      if (!active || !recovered) return;
      window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
      window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
      notify(`${recovered} locally preserved capture${recovered === 1 ? "" : "s"} recovered.`);
    }).catch(() => {
      // The local service is unreachable; captures stay queued on this device.
      if (active) setServiceOnline(false);
    });
    checkServiceRef.current = recover;
    const recoverWhenVisible = () => {
      if (document.visibilityState === "visible") recover();
    };
    recover();
    const interval = window.setInterval(recover, 30_000);
    window.addEventListener("online", recover);
    document.addEventListener("visibilitychange", recoverWhenVisible);
    return () => {
      active = false;
      window.clearInterval(interval);
      window.removeEventListener("online", recover);
      document.removeEventListener("visibilitychange", recoverWhenVisible);
    };
  }, [notify, refreshWorkspaceId]);
  // While the service is away, check back often so the app recovers quickly.
  useEffect(() => {
    if (serviceOnline) return undefined;
    const interval = window.setInterval(() => checkServiceRef.current(), 5_000);
    return () => window.clearInterval(interval);
  }, [serviceOnline]);
  useEffect(() => {
    applyTheme(theme);
    persistentStorage.setItem(THEME_STORAGE_KEY, themePreference);
  }, [theme, themePreference]);
  useEffect(() => themePreference === "system" ? watchSystemTheme(() => setSystemThemeVersion((current) => current + 1)) : undefined, [themePreference]);
  useEffect(() => {
    if (!isTauriRuntime()) return undefined;
    let disposed = false;
    const unlisteners: Array<() => void> = [];
    void Promise.all([
      listenForCaptureSaved(({ message }) => {
        void refreshKnowledgeBases().catch(() => undefined);
        window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
        window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
        notify(message);
      }),
      listenForOpenSearch(openSearch),
      listenForMenuCommand((command) => menuCommand.current(command)),
    ]).then((dispose) => {
      if (disposed) dispose.forEach((unlisten) => unlisten());
      else unlisteners.push(...dispose);
    }).catch(() => undefined);
    return () => {
      disposed = true;
      unlisteners.forEach((unlisten) => unlisten());
    };
  }, [notify, openSearch, refreshKnowledgeBases]);
  useEffect(() => () => { if (toastTimer.current) window.clearTimeout(toastTimer.current); }, []);
  useEffect(() => { setProfileName(readProfileName()); }, [view]);
  useEffect(() => {
    document.querySelector<HTMLElement>(".atlas-workspace")?.scrollTo({ top: 0, behavior: "instant" as ScrollBehavior });
  }, [view, activeBaseId, openItemState?.ref]);

  const newNote = useCallback(() => {
    if (view === "base" && chatVisible.current) window.dispatchEvent(new CustomEvent("gunther:new-session"));
    else void openQuickNote();
  }, [openQuickNote, view]);
  const toggleTheme = useCallback(() => setThemePreference(theme === "light" ? "dark" : "light"), [theme]);
  // In the desktop app the native menu owns these keys (and shows them), so
  // the web layer only handles them in a browser; one path, never two.
  const menuOwnsKeys = isTauriRuntime();
  useShortcut("/", openSearch);
  useShortcut("mod+k", openSearch, { enabled: !menuOwnsKeys });
  useShortcut("mod+,", () => navigate("settings"), { enabled: !menuOwnsKeys });
  useShortcut("mod+1", () => navigate("home"));
  useShortcut("mod+2", () => navigate("library"));
  useShortcut("mod+3", () => navigate("inbox"));
  useShortcut("mod+4", () => navigate("feeds"));
  useShortcut("mod+shift+c", () => openCapture(), { enabled: !menuOwnsKeys });
  useShortcut("mod+shift+r", () => openCapture("recording", "lecture", view === "base" ? activeBase?.id ?? null : null), { enabled: !menuOwnsKeys });
  useShortcut("mod+shift+l", toggleTheme, { enabled: !menuOwnsKeys });
  useShortcut("?", () => setShortcutsOpen((current) => !current), { allowInModal: shortcutsOpen });
  useShortcut("mod+/", () => setShortcutsOpen((current) => !current), { allowInModal: shortcutsOpen, enabled: !menuOwnsKeys });
  useShortcut("mod+[", () => navigate("library"), { enabled: view === "base" });
  useShortcut("mod+n", newNote, { enabled: !menuOwnsKeys });
  // ⌘Z inside a field stays the field's own undo.
  useShortcut("mod+z", runToastAction, { enabled: Boolean(toast?.action), allowInInputs: false });

  // Native menu commands (File ▸ New Note, Gunther ▸ Settings…, View ▸ …).
  const menuCommand = useRef<(command: MenuCommand) => void>(() => undefined);
  menuCommand.current = (command) => {
    if (command === "new-note") newNote();
    else if (command === "settings") navigate("settings");
    else if (command === "shortcuts") setShortcutsOpen(true);
    else if (command === "theme") toggleTheme();
  };
  useEffect(() => {
    const show = () => setShortcutsOpen(true);
    window.addEventListener("gunther:show-shortcuts", show);
    return () => window.removeEventListener("gunther:show-shortcuts", show);
  }, []);

  const itemBackLabel = openItemState?.from === "base" ? activeBase?.title ?? "Library" : VIEW_LABEL[openItemState?.from ?? "inbox"];
  const path = view === "base"
    ? [{ label: "Libraries", onClick: () => navigate("library") }, { label: activeBase?.title ?? "Library" }]
    : view === "item"
      ? [
        ...(openItemState?.from === "base" ? [{ label: "Libraries", onClick: () => navigate("library") }] : []),
        { label: itemBackLabel, onClick: closeItem },
        { label: itemTitle || "…" },
      ]
      : [{ label: VIEW_LABEL[view] }];
  const itemIndex = openItemState ? openItemState.queue.findIndex((candidate) => sameItem(candidate, openItemState.ref)) : -1;

  return (
    <ActivityProvider>
    <div className={`app-shell atlas-app-shell has-adaptive-sidebar${sidebar.collapsed ? " is-sidebar-collapsed" : " is-sidebar-expanded"}`}>
      <AtlasTitlebar path={path} theme={theme} sidebarCollapsed={sidebar.collapsed} onSidebar={sidebar.toggle} status={<ActivityStatus serviceOnline={serviceOnline} onOpen={openActivity} isHere={isActivityHere} />} navigation={view === "base" && activeBase ? <LibraryActions onEdit={() => setEditingBaseId(activeBase.id)} onExport={exportBase} /> : null} showSearch={view !== "home"} onHome={() => navigate("home")} onSearch={openSearch} onCapture={() => openCapture()} onTheme={() => setThemePreference(theme === "light" ? "dark" : "light")} />
      <div className="atlas-app-body">
        <AtlasRail active={view} inboxCount={pendingCount} feedsUnread={feedsUnread} bases={bases} basesReady={basesReady} activeBaseId={activeBaseId} profileName={profileName} onNavigate={navigate} onOpenBase={(id) => openBase(id)} onCreateBase={() => setCreateBaseOpen(true)} onSidebarAuto={sidebar.reset} sidebarAutomatic={sidebar.automatic} />
        <main className="atlas-workspace" id="main-content">
          {view === "home" && <AtlasPage className="gx-page-home"><HomePage bases={bases} onOpenActivity={openActivity} basesReady={basesReady} inboxCount={pendingCount} focusRequest={searchFocusRequest} onCapture={(kind?: HomeCaptureKind) => openCapture(kind ?? null)} onOpenBase={openBase} onOpenNote={(id) => openItem({ type: "note", id }, "home")} onOpenItem={(ref, queue) => openItem(ref, "home", queue)} resumeSearch={homeResume} onCreateBase={() => setCreateBaseOpen(true)} onOpenInbox={() => navigate("inbox")} onNotify={notify} resolveWorkspaceId={refreshWorkspaceId}
            onOpenFeeds={() => navigate("feeds")} onFeedsUnreadChange={setFeedsUnread} initialFeedAsk={feedAsk} /></AtlasPage>}
          {view === "library" && <AtlasPage><AtlasLibraryPage bases={bases} loading={!basesReady} onOpen={openBase} onAdd={() => openCapture()} onCreateBase={() => setCreateBaseOpen(true)} /></AtlasPage>}
          {view === "base" && (activeBase ? <KnowledgeBaseWorkspace key={activeBase.id} base={activeBase} workspaceId={workspaceId} editDirty={editDirty} onChatVisible={onChatVisible} onOpenSource={(id, queue) => openItem({ type: "source", id }, "base", queue.map((sourceId): ItemRef => ({ type: "source", id: sourceId })))} onAdd={(kind) => openCapture(kind, "lecture", activeBase.id)} onNotify={notify} onTrashed={trashed}
            outputActivity={outputActivity?.libraryId === activeBase.id ? outputActivity : null} onOutputActivity={clearOutputActivity} /> : <AtlasPage>
            <header className="gx-page-header">
              <h1>{basesReady ? "Library unavailable" : "Opening library…"}</h1>
              {basesReady && <div className="gx-page-actions">
                <button type="button" className="gx-btn gx-btn-quiet" onClick={() => navigate("library")}>Back to Libraries</button>
                <button type="button" className="gx-btn gx-btn-primary" onClick={() => void refreshKnowledgeBases().catch(() => notify("Could not load libraries. Try reconnecting."))}>Retry</button>
              </div>}
            </header>
          </AtlasPage>)}
          {view === "notebook" && <NotebookPage bases={bases} focusNoteId={focusNoteId} onFocused={() => setFocusNoteId(null)} onNotify={notify} onFiled={(note: NotebookNote, baseId) => {
            const base = bases.find((item) => item.id === baseId);
            void refreshKnowledgeBases().catch(() => undefined);
            window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
            window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
            notify(base ? `Filed “${note.title}” into ${base.title}.` : `Filed “${note.title}”.`);
          }} />}
          {view === "inbox" && <AtlasPage><InboxPageV3 bases={bases} onOpenBase={openBase} onOpenNote={(id) => openItem({ type: "note", id }, "inbox")} onOpenItem={(ref, queue) => openItem(ref, "inbox", queue)} focusItemKey={lastItemKey} onCapture={() => openCapture()} onCreateBase={() => setCreateBaseOpen(true)} onCountChange={setInboxCount} onNotify={notify} onTrashed={trashed} /></AtlasPage>}
          {view === "feeds" && <AtlasPage className="gx-page-feeds">{workspaceId ? <FeedsPage
            workspaceId={workspaceId}
            onWorkspaceConflict={() => checkServiceRef.current()}
            bases={bases}
            onOpenBase={openBase}
            onOpenItem={(ref) => openItem(ref, "feeds")}
            onAskFromFeeds={handleAskFromFeeds}
            onUnreadChange={setFeedsUnread}
            onNotify={notify}
            onOpenSearchSettings={() => openSettings("search")}
          /> : <div className="feed-message" role="status">Connecting to your workspace…</div>}</AtlasPage>}
          {view === "item" && openItemState && <AtlasPage className="gx-page-item"><ItemPage
            item={openItemState.ref}
            bases={bases}
            backLabel={itemBackLabel}
            position={itemIndex >= 0 ? { index: itemIndex, total: openItemState.queue.length } : null}
            onBack={closeItem}
            onPrevious={itemIndex > 0 ? () => stepItem(-1) : null}
            onNext={itemIndex >= 0 && itemIndex < openItemState.queue.length - 1 ? () => stepItem(1) : null}
            onResolved={resolveItem}
            onOpenBase={(id) => openBase(id)}
            onOpenNotebook={(id) => { setFocusNoteId(id); navigate("notebook"); }}
            onCreateBase={() => setCreateBaseOpen(true)}
            onNotify={notify}
            onTitle={setItemTitle}
            onTrashed={(entry) => { trashed(entry); advanceItem(); }}
          /></AtlasPage>}
          {view === "trash" && <AtlasPage><TrashPage onNotify={notify} onRestored={(entry) => {
            if (entry.kind === "library") void refreshKnowledgeBases();
            reopenRestoredOutput(entry);
          }} /></AtlasPage>}
          {view === "settings" && <AtlasPage><SettingsPageV2 theme={themePreference} onTheme={setThemePreference} onNotify={notify} /></AtlasPage>}
          {view === "account" && <AtlasPage><AccountPageV2 bases={bases} /></AtlasPage>}
        </main>
      </div>

      <CaptureSheet open={captureOpen} bases={bases} workspaceId={captureWorkspaceId} resolveWorkspaceId={refreshWorkspaceId} baseId={captureTargetBaseId} initialKind={captureKind} initialRecordingContext={recordingContext} onRecordingState={setCaptureRecordingActive} onRecorderSnapshot={trackCaptureSnapshot} onClose={() => setCaptureOpen(false)} onSearch={openSearch} onCaptured={async (title, baseId, content, kind, captureId, url, boundWorkspaceId) => {
        const result = await persistTextCapture({ title, baseId, content, kind, captureId, url, workspaceId: boundWorkspaceId });
        await refreshKnowledgeBases().catch(() => undefined);
        window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
        window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
        // Capture itself clears what was saved; it stays open for what is left.
        const continues = kind === "recording" ? captureUnsavedRef.current : captureRecordingActive;
        if (!continues) {
          setCaptureRecordingActive(false);
          setCaptureOpen(false);
        }
        notify(result.message);
      }} onAssetCaptured={async (file, title, baseId, kind, notes, boundWorkspaceId) => {
        const result = await persistAssetCapture({ file, title, baseId, kind, notes, workspaceId: boundWorkspaceId });
        await refreshKnowledgeBases().catch(() => undefined);
        window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
        window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
        if (!captureRecordingActive) setCaptureOpen(false);
        notify(result.message);
      }} />
      <CreateKnowledgeBaseSheet open={createBaseOpen} onClose={() => setCreateBaseOpen(false)} onSave={async (payload: CreateKnowledgeBaseInput) => {
        const created = await knowledgeApi.createKnowledgeBase(payload);
        setBases((current) => [created, ...current.filter((base) => base.id !== created.id)]);
        setCreateBaseOpen(false);
        openBase(created.id);
        notify(`Created “${created.title}”. Capture a source or file one from Inbox.`);
      }} />
      <CreateKnowledgeBaseSheet open={Boolean(editingBase)} base={editingBase} onClose={() => setEditingBaseId(null)} onTrash={() => {
        if (!editingBase) return;
        const id = editingBase.id;
        setEditingBaseId(null);
        void moveToTrash({ kind: "library", id }).then(trashed).catch((reason: unknown) => {
          notify(reason instanceof Error ? reason.message : "This library could not be moved to Trash.");
        });
      }} onSave={async (payload: CreateKnowledgeBaseInput) => {
        if (!editingBase) return;
        const metadata = await knowledgeApi.updateKnowledgeBase(editingBase.id, payload);
        setBases((current) => current.map((base) => base.id === editingBase.id ? metadata : base));
        setEditingBaseId(null);
        notify(`Updated “${metadata.title}” without changing its sessions or revisions.`);
      }} />
      <ShortcutSheet open={shortcutsOpen} onClose={() => setShortcutsOpen(false)} />
      {toast && <div className="atlas-toast" role="status" key={toast.id}>
        <Check size={14} />{toast.message}
        {toast.action && <button type="button" className="gx-toast-action" onClick={runToastAction} aria-label={toast.action.label}>{toast.action.label}<kbd aria-hidden="true">{formatCombo("mod+z")}</kbd></button>}
      </div>}
    </div>
    </ActivityProvider>
  );
}
