import {
  createSessionMessageSchema, type ConversationBriefInput, type CreateSessionMessageInput,
  type KnowledgeSession, type KnowledgeSessionSummary, type SessionMessage,
} from "@gunther/contracts";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ApiRequestError, knowledgeApi } from "../api";
import { resetAskFeedsScope, transferAskFeedsScope } from "../components/search/FeedsToggle";
import type { SkillBudget } from "../components/search/skills";
import { persistentStorage } from "../persistentStorage";
import { readAloud } from "../speech/readAloud";
import { useAnswerRun } from "./useAnswerRun";

/** Home's conversations belong to no library; the service files them under this id. */
const HOME_SCOPE = "@home";
const NEW_DRAFT = "__new__";
/** Set (and announced as a window event of the same name) when Activity asks Home to show a conversation. */
export const OPEN_HOME_SESSION_KEY = "gunther:open-home-session";

type AskOptions = Omit<CreateSessionMessageInput, "content">;

interface HomeDraft {
  text: string;
  /** Only null inherits the last turn. An empty array explicitly selects all libraries. */
  mentionIds: string[] | null;
  skill: string | null;
  budget: SkillBudget;
}
type DraftChange = Partial<HomeDraft> | ((draft: HomeDraft) => Partial<HomeDraft>);
const emptyDraft: HomeDraft = { text: "", mentionIds: null, skill: null, budget: "standard" };

const draftKey = (workspaceId?: string | null, id?: string | null) => `${workspaceId ?? ""}::${id ?? NEW_DRAFT}`;

function latestScope(messages: SessionMessage[]): string[] {
  for (let i = messages.length - 1; i >= 0; i--) {
    const message = messages[i]!;
    if (message.role === "assistant" || (message.role === "user" && message.context?.interrupted)) {
      return message.context?.knowledgeBaseIds ?? message.context?.askFailure?.options?.knowledgeBaseIds ?? [];
    }
  }
  return [];
}

const isHomeSession = (session: KnowledgeSessionSummary) => session.knowledgeBaseId === HOME_SCOPE && !session.archived;

function isWorkspaceConflict(reason: unknown): reason is ApiRequestError {
  // apiError maps the workspace middleware's string detail to message. A moved or busy session also returns 409.
  return reason instanceof ApiRequestError && reason.status === 409 && reason.message === "Workspace identity changed";
}

/** A null identity means Home is still bootstrapping. Omitted for unbound callers. */
export function useHomeAsk(
  workspaceId?: string | null, onWorkspaceConflict?: (error: ApiRequestError) => void, onNotify?: (message: string) => void,
) {
  const [session, setSession] = useState<KnowledgeSession | null>(null);
  const [shown, setShown] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [drafts, setDrafts] = useState(() => new Map<string, HomeDraft>());
  const [filing, setFiling] = useState(false);
  const [briefUpdating, setBriefUpdating] = useState(false);
  const navigation = useRef(0);
  const briefRequest = useRef(0);
  const activeId = useRef<string | null>(null);
  const workspace = useMemo<[string] | []>(() => workspaceId ? [workspaceId] : [], [workspaceId]);
  const conflict = useRef(onWorkspaceConflict);
  conflict.current = onWorkspaceConflict;
  const handleConflict = useCallback((...reasons: unknown[]) => {
    const mismatch = reasons.find(isWorkspaceConflict);
    if (mismatch) conflict.current?.(mismatch);
  }, []);
  const readSession = useCallback((id: string) => knowledgeApi.session(id, ...workspace), [workspace]);
  // Synchronous guards also cover the interval before the buttons re-render.
  const filingRequest = useRef<number | null>(null);
  const running = useRef(false);
  const submitted = useRef<HomeDraft | null>(null);

  const sessionId = session?.id;
  const key = draftKey(workspaceId, sessionId);
  const draftState = drafts.get(key) ?? emptyDraft;
  const writeDraft = useCallback((key: string, change: DraftChange) => {
    setDrafts((current) => {
      const previous = current.get(key) ?? emptyDraft;
      const draft = { ...previous, ...(typeof change === "function" ? change(previous) : change) };
      if (draft.text === previous.text && draft.mentionIds === previous.mentionIds
        && draft.skill === previous.skill && draft.budget === previous.budget) return current;
      const next = new Map(current);
      if (draft.text || draft.mentionIds || draft.skill || draft.budget !== emptyDraft.budget) next.set(key, draft);
      else next.delete(key);
      return next;
    });
  }, []);
  const setDraftState = useCallback((change: DraftChange) => writeDraft(key, change), [key, writeDraft]);
  const setDraft = useCallback((text: string) => setDraftState({ text }), [setDraftState]);

  const select = useCallback((next: KnowledgeSession | null) => {
    activeId.current = next?.id ?? null;
    briefRequest.current += 1;
    setBriefUpdating(false);
    setSession(next);
    setShown(next !== null);
    setError(null);
  }, []);

  const updateBrief = useCallback(async (id: string, input?: ConversationBriefInput) => {
    // EvidencePane can finish queued edits even after another session has opened.
    const request = id === activeId.current ? ++briefRequest.current : null;
    if (request !== null) setBriefUpdating(true);
    try {
      const brief = await (input ? knowledgeApi.editBrief(id, input, ...workspace) : knowledgeApi.refreshBrief(id, ...workspace));
      if (request === briefRequest.current) {
        setSession((current) => current?.id === id ? { ...current, brief } : current);
      }
    } catch (reason) {
      if (request !== briefRequest.current) return;
      handleConflict(reason);
      const message = reason instanceof Error ? reason.message : "The conversation brief could not be updated.";
      setSession((current) => current?.id === id ? {
        ...current,
        brief: { goal: "", constraints: [], settled: [], open: [], edited: [], ...current.brief, error: message },
      } : current);
    } finally {
      if (request === briefRequest.current) setBriefUpdating(false);
    }
  }, [handleConflict, workspace]);
  const refreshBrief = useCallback(async () => {
    if (sessionId) await updateBrief(sessionId);
  }, [sessionId, updateBrief]);
  const saveBrief = useCallback(async (input: ConversationBriefInput) => {
    if (sessionId) await updateBrief(sessionId, input);
  }, [sessionId, updateBrief]);

  const { pending, live, follow, send, cancel, detach, actions, deciding } = useAnswerRun({
    session,
    onNotify: onNotify ?? setError,
    onToolError: handleConflict,
    expectedWorkspaceId: workspaceId ?? undefined,
    readSession,
    refreshAfterFollow: true,
    onStart() { running.current = true; },
    onSaved(id, turn, fresh) {
      running.current = false;
      submitted.current = null;
      const saved = fresh ?? turn?.session;
      if (!saved || saved.id !== id || !isHomeSession(saved)) { select(null); return; }
      if (fresh) {
        setSession(fresh);
      } else if (turn) {
        setSession((current) => current?.id === id
          ? { ...current, ...turn.session, messages: [...current.messages, turn.userMessage, turn.assistantMessage] }
          : current);
      }
      if (turn && !turn.assistantMessage.context.pendingApproval) void updateBrief(id);
    },
    onFailure({ question, reason, fresh, message, readError }) {
      running.current = false;
      const target = draftKey(workspaceId, activeId.current);
      const moved = fresh && fresh.id === activeId.current && !isHomeSession(fresh);
      if (fresh && fresh.id === activeId.current && !moved) setSession(fresh);
      if (moved) activeId.current = null;
      if (message || moved) {
        setError(message || "That conversation is no longer available on Home.");
        if (question) {
          const restore = submitted.current ?? { ...emptyDraft, text: question };
          setDrafts((current) => current.has(target) ? current : new Map(current).set(target, restore));
        }
      }
      submitted.current = null;
      handleConflict(reason, readError);
    },
  });
  useLayoutEffect(() => { running.current = pending !== null; }, [pending]);

  const ask = useCallback(async (question: string, options: AskOptions = {}) => {
    const content = question.trim();
    if (workspaceId === null || !content || deciding || running.current || filingRequest.current !== null) return;
    if (sessionId && activeId.current !== sessionId) return;
    const message = createSessionMessageSchema.safeParse({ ...options, content });
    if (!message.success) {
      setError("Check the question and its options before sending.");
      return;
    }
    // Filing elsewhere can change the owner before the stream is registered.
    const payload = { ...message.data, expectedKnowledgeBaseId: HOME_SCOPE };
    navigation.current += 1;
    setError(null);
    setShown(true);
    const fromDraft = draftState.text.trim() === content;
    submitted.current = fromDraft ? draftState : {
      text: question, mentionIds: options.knowledgeBaseIds ?? null,
      skill: options.skill ?? null, budget: options.budget ?? emptyDraft.budget,
    };
    if (fromDraft) setDraftState(emptyDraft);
    await send(activeId.current ?? (async (signal) => {
      const created = await knowledgeApi.createSession(HOME_SCOPE, { selectedSourceIds: [] }, ...workspace);
      if (!signal.aborted) {
        if (!isHomeSession(created)) throw new Error("A Home conversation could not be started.");
        if (workspaceId) transferAskFeedsScope(workspaceId, "home", created.id);
        select(created);
        // A follow-up may already have been typed while the session was being created.
        setDrafts((current) => {
          const followUp = current.get(key);
          if (!followUp) return current;
          const next = new Map(current).set(draftKey(workspaceId, created.id), followUp);
          next.delete(key);
          return next;
        });
      }
      return created.id;
    }), payload);
  }, [deciding, draftState, key, select, send, sessionId, setDraftState, workspace, workspaceId]);

  const previousWorkspace = useRef(workspaceId);
  const close = useCallback(() => {
    navigation.current += 1;
    detach();
    submitted.current = null;
    running.current = false;
    if (previousWorkspace.current) resetAskFeedsScope(previousWorkspace.current, "home");
    select(null);
  }, [detach, select]);

  useLayoutEffect(() => {
    if (previousWorkspace.current === workspaceId) return;
    filingRequest.current = null;
    setFiling(false);
    close();
    previousWorkspace.current = workspaceId;
  }, [workspaceId, close]);

  const fresh = useCallback(() => {
    close();
    writeDraft(draftKey(workspaceId), emptyDraft);
  }, [close, workspaceId, writeDraft]);

  const open = useCallback(async (id: string): Promise<boolean> => {
    if (workspaceId === null || filingRequest.current !== null) return false;
    const version = ++navigation.current;
    const history = async () => {
      try {
        const loaded = await readSession(id);
        if (loaded.id !== id || !isHomeSession(loaded)) {
          if (version === navigation.current && loaded.id === id && activeId.current === id) activeId.current = null;
          throw new Error("That conversation is no longer available on Home.");
        }
        return loaded;
      } catch (reason) {
        if (version === navigation.current) {
          setError(reason instanceof Error ? reason.message : "That conversation could not be opened.");
          handleConflict(reason);
        }
        return null;
      }
    };
    const loaded = await history();
    if (!loaded || version !== navigation.current) return false;
    if (activeId.current !== loaded.id) submitted.current = null;
    select(loaded);
    const briefVersion = briefRequest.current;
    follow(loaded.id, async () => {
      if (version !== navigation.current) return;
      const latest = await history();
      if (!latest || version !== navigation.current) return;
      // A local brief edit may have finished while this history read was in flight.
      const keepBrief = briefVersion !== briefRequest.current;
      setSession((current) => {
        if (current?.id !== id || latest.messages.length < current.messages.length) return current;
        return keepBrief ? { ...current, messages: latest.messages, messageCount: latest.messageCount } : latest;
      });
    });
    return true;
  }, [follow, handleConflict, readSession, select, workspaceId]);

  // Only Activity can request an open on mount. Consume its handoff once, even in Strict Mode.
  useEffect(() => {
    if (workspaceId === null) return;
    const take = (id: string | null) => {
      if (!id) return;
      persistentStorage.removeItem(OPEN_HOME_SESSION_KEY);
      void open(id);
    };
    const heard = (event: Event) => take((event as CustomEvent<{ sessionId?: string }>).detail?.sessionId
      ?? persistentStorage.getItem(OPEN_HOME_SESSION_KEY));
    window.addEventListener(OPEN_HOME_SESSION_KEY, heard);
    let active = true;
    queueMicrotask(() => { if (active) take(persistentStorage.getItem(OPEN_HOME_SESSION_KEY)); });
    return () => {
      active = false;
      navigation.current += 1;
      window.removeEventListener(OPEN_HOME_SESSION_KEY, heard);
    };
  }, [open, workspaceId]);

  const file = useCallback(async (libraryId: string): Promise<string | null> => {
    if (!sessionId || activeId.current !== sessionId || deciding || running.current || filingRequest.current !== null) return null;
    const version = ++navigation.current;
    filingRequest.current = version;
    setFiling(true);
    setError(null);
    try {
      const filed = await knowledgeApi.fileSession(sessionId, libraryId, ...workspace);
      if (version !== navigation.current) return null;
      close();
      setDraftState(emptyDraft);
      return filed.id;
    } catch (reason) {
      if (version === navigation.current) {
        setError(reason instanceof Error ? reason.message : "The conversation could not be filed.");
        handleConflict(reason);
      }
      return null;
    } finally {
      if (filingRequest.current === version) {
        filingRequest.current = null;
        setFiling(false);
      }
    }
  }, [close, deciding, handleConflict, sessionId, setDraftState, workspace]);

  const shownId = shown ? sessionId : undefined;
  useEffect(() => { if (shownId) readAloud.focusSession(shownId); }, [shownId]);

  const messages = useMemo(() => session?.messages ?? [], [session?.messages]);
  const sessionScopeIds = useMemo(() => latestScope(messages), [messages]);
  return {
    session, messages, pending: pending?.question ?? null, live, actions, deciding, error, shown, sessionScopeIds,
    draft: draftState.text, setDraft, draftState, setDraftState,
    ask, cancel, close, fresh, open, file, filing, refreshBrief, saveBrief, briefUpdating,
  };
}
