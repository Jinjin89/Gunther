import type {
  ConversationTurn, CreateSessionMessageInput, KnowledgeSession, ToolApprovalDecisionInput, ToolApprovalOut,
} from "@gunther/contracts";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { AnswerStoppedError, knowledgeApi, type AnswerEvent } from "../api";
import { writeApprovalMode } from "../models/askModel";
import { toolsApi } from "../toolsApi";
import { readAloud } from "../speech/readAloud";
import { hasSavedQuestion } from "./interrupted";
import { applyAnswerEvent, approvalFlow, isApproval, type LiveAnswerState } from "./liveAnswer";

interface PendingAnswer {
  question: string;
  skill: string | null;
}

interface Listener {
  controller: AbortController;
  workspace: [string] | [];
  sessionId: string | null;
  pending: PendingAnswer | null;
  streamEnded?: boolean;
}

interface AnswerFailure {
  question: string;
  reason: unknown;
  fresh: KnowledgeSession | null;
  readError: unknown;
  stopped: AnswerStoppedError | null;
  message: string | null;
}

interface AnswerRunOptions {
  session: KnowledgeSession | null;
  onNotify: (message: string) => void;
  onToolError?: (reason: unknown) => void;
  expectedWorkspaceId?: string | undefined;
  readSession: (id: string) => Promise<KnowledgeSession>;
  refreshAfterFollow?: boolean;
  onStart?: () => void;
  onSaved: (id: string, turn: ConversationTurn | null, fresh: KnowledgeSession | null) => void;
  onFailure: (failure: AnswerFailure) => void;
}

type Decision = ToolApprovalDecisionInput["decision"];
export type SavedApproval = ToolApprovalOut & { undone?: boolean; continueTurn?: () => void };
export interface ApprovalActions {
  busy: boolean;
  resolve: (card: ToolApprovalOut) => SavedApproval | undefined;
  decide: (card: ToolApprovalOut, decision: Decision, approvedQueries?: string[], switchToAuto?: boolean) => void;
  undo: (card: ToolApprovalOut, batchId: string) => void;
}

function refreshSources() {
  window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
  window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
}

function ownsApproval(session: KnowledgeSession, card: ToolApprovalOut) {
  // Branches copy message history, but never the authority to act on its approvals.
  return (!card.sessionId || card.sessionId === session.id)
    && (!card.knowledgeBaseId || card.knowledgeBaseId === session.knowledgeBaseId);
}

function matchesDecision(session: KnowledgeSession, proposal: ToolApprovalOut, receipt: ToolApprovalOut, queries?: string[]) {
  if (!isApproval(receipt) || !ownsApproval(session, receipt)
    || receipt.id !== proposal.id || receipt.kind !== proposal.kind) return false;
  if (!queries) return receipt.payloadDigest === proposal.payloadDigest;

  // Query edits change the digest and can reassign operation IDs within the reviewed batch.
  return receipt.kind === "web_search" && receipt.status === "approved"
    && JSON.stringify(receipt.payload.provider) === JSON.stringify(proposal.payload.provider)
    && JSON.stringify(receipt.payload.options) === JSON.stringify(proposal.payload.options)
    && JSON.stringify(receipt.payload.queries) === JSON.stringify(queries);
}

const EMPTY: LiveAnswerState = { steps: [], text: "" };

function newListener(sessionId: string | null, workspaceId?: string): Listener {
  return { controller: new AbortController(), sessionId, pending: null, workspace: workspaceId ? [workspaceId] : [] };
}

/** The active listener owns progress, recovery and Stop for one conversation. */
export function useAnswerRun(options: AnswerRunOptions) {
  const latest = useRef(options);
  latest.current = options;
  const current = useRef<Listener | null>(null);
  const [pending, setPending] = useState<PendingAnswer | null>(null);
  const [live, setLive] = useState<LiveAnswerState | null>(null);

  const [decisions, setDecisions] = useState(new Map<string, SavedApproval>());
  const [closedCards, setClosedCards] = useState(new Set<string>());
  const [deciding, setDeciding] = useState(false);
  const operation = useRef<AbortController | null>(null);
  useLayoutEffect(() => {
    setDeciding(false);
    return () => {
      operation.current?.abort();
      operation.current = null;
    };
  }, [options.session?.id, options.expectedWorkspaceId]);

  // History can still contain a pending snapshot after a decision on an earlier visit.
  const sessionId = options.session?.id;
  const messages = options.session?.messages;
  useEffect(() => {
    if (!sessionId || !messages) return;
    const cards = messages.flatMap(({ context: { pendingApproval: card } }) =>
      isApproval(card) && card.status === "pending" && !decisions.has(card.id) ? [card] : []);
    if (!cards.length) return;
    let active = true;
    void toolsApi.listApprovals(sessionId).then((pending) => {
      if (!active) return;
      const closed = cards.filter((card) => !pending.some((item) => item.id === card.id && item.payloadDigest === card.payloadDigest));
      if (closed.length) setClosedCards((previous) => new Set([...previous, ...closed.map((card) => card.id)]));
    }).catch(() => {
      // The decision endpoint still checks the digest and pending status atomically.
    });
    return () => { active = false; };
  }, [sessionId, messages, decisions]);

  const clear = useCallback(() => {
    current.current = null;
    setPending(null);
    setLive(null);
  }, []);

  const detach = useCallback(() => {
    const listener = current.current;
    clear();
    listener?.controller.abort();
  }, [clear]);
  useLayoutEffect(() => detach, [detach]);

  const show = useCallback((listener: Listener, answer: PendingAnswer) => {
    listener.pending = answer;
    setPending(answer);
    setLive(EMPTY);
    latest.current.onStart?.();
  }, []);

  const hear = useCallback((listener: Listener, event: AnswerEvent) => {
    if (current.current !== listener) return;
    if (event.type === "resumed") {
      if (!listener.pending) show(listener, { question: event.question, skill: null });
    } else if (listener.pending) {
      setLive((state) => applyAnswerEvent(state ?? EMPTY, event));
    }
  }, [show]);

  const listen = useCallback(async (
    listener: Listener, stream: () => Promise<ConversationTurn | null>, following = false,
    onIdle?: () => void,
  ) => {
    try {
      const turn = await stream().finally(() => { listener.streamEnded = true; });
      const id = listener.sessionId;
      if (current.current !== listener || !id) return;
      if (!listener.pending) {
        // A 204 has no resumed event. The caller's initial history may already be stale.
        if (turn === null) onIdle?.();
        return;
      }
      const session = latest.current.session;
      let fresh: KnowledgeSession | null = null;
      if (!turn || (following && latest.current.refreshAfterFollow)) {
        fresh = await latest.current.readSession(id);
      } else if (session?.id === id && session.messages.some((message) => message.id === turn.assistantMessage.id)) {
        // A resumed answer edits the saved pair in place, including when followed from another view.
        fresh = {
          ...session, ...turn.session,
          messages: session.messages.map((message) => message.id === turn.assistantMessage.id ? turn.assistantMessage
            : message.id === turn.userMessage.id ? turn.userMessage : message),
        };
      }
      if (current.current !== listener) return;
      if (turn || fresh) latest.current.onSaved(id, turn, fresh);
      if (turn && !turn.assistantMessage.context.pendingApproval) void readAloud.auto(turn.assistantMessage);
    } catch (reason) {
      if (current.current !== listener || !listener.pending) return;
      let fresh: KnowledgeSession | null = null;
      let readError: unknown;
      try {
        if (listener.sessionId) fresh = await latest.current.readSession(listener.sessionId);
      } catch (error) {
        readError = error;
      }
      if (current.current !== listener) return;
      const stopped = reason instanceof AnswerStoppedError ? reason : null;
      const message = stopped || hasSavedQuestion(fresh?.messages, reason) ? null
        : reason instanceof Error ? reason.message : "The answer could not be written.";
      latest.current.onFailure({ question: listener.pending.question, reason, fresh, readError, stopped, message });
    } finally {
      if (current.current === listener) clear();
    }
  }, [clear]);

  const send = useCallback(async (
    target: string | ((signal: AbortSignal) => Promise<string>),
    payload: CreateSessionMessageInput,
    requiredWorkspaceId?: string,
  ) => {
    if (current.current?.pending || operation.current) return;
    detach();
    const boundWorkspace = requiredWorkspaceId ?? latest.current.expectedWorkspaceId;
    const listener = newListener(typeof target === "string" ? target : null, boundWorkspace);
    current.current = listener;
    show(listener, { question: payload.content, skill: payload.skill ?? null });
    await listen(listener, async () => {
      const signal = listener.controller.signal;
      const id = typeof target === "string" ? target : await target(signal);
      if (current.current !== listener) return null;
      listener.sessionId = id;
      if ((payload.useTools || payload.feedContext || payload.approvalMode === "auto") && !listener.workspace.length) {
        // Library Chat normally has no workspace header. Tools, feedContext, and Auto mode require one.
        const { workspaceId } = await knowledgeApi.workspaceBootstrap();
        if (current.current !== listener) return null;
        if (!workspaceId) throw new Error("Connect to a workspace before using tools, feed excerpts, or Auto mode.");
        listener.workspace = [workspaceId];
      }
      return knowledgeApi.sendMessageStream(id, payload, (event) => hear(listener, event), signal, ...listener.workspace);
    });
  }, [detach, hear, listen, show]);

  const resumeApproval = useCallback(async (sessionId: string, approvalId: string) => {
    const session = latest.current.session;
    if (current.current?.pending || session?.id !== sessionId || session.archived) return;
    detach();
    const listener = newListener(sessionId, latest.current.expectedWorkspaceId);
    current.current = listener;
    // The saved question is already visible. Only stream the continuation.
    show(listener, { question: "", skill: null });
    await listen(listener, () => toolsApi.resumeApprovalStream(
      sessionId, approvalId, (event) => hear(listener, event), listener.controller.signal, ...listener.workspace,
    ));
  }, [detach, hear, listen, show]);

  const applyDecision = async (card: ToolApprovalOut, action: Decision | "undo", approvedQueries?: string[], switchToAuto?: boolean) => {
    const session = latest.current.session;
    if (!session || session.archived || current.current?.pending || operation.current || !ownsApproval(session, card)) return;
    const request = new AbortController();
    operation.current = request;
    setDeciding(true);
    try {
      let resolved: SavedApproval;
      if (action === "undo") {
        if (!card.batchId) return;
        await toolsApi.undoBatch(card.batchId);
        resolved = { ...card, batchId: null, undone: true };
        refreshSources();
      } else {
        const search = card.kind === "web_search" && action === "approve";
        const queries = search ? approvedQueries?.map((query) => query.trim()) : undefined;
        if (search && !queries?.length) throw new Error("Review and select at least one search query.");
        resolved = switchToAuto
          ? await toolsApi.decideApproval(card.id, action, card.payloadDigest, queries, true)
          : queries
            ? await toolsApi.decideApproval(card.id, action, card.payloadDigest, queries)
            : await toolsApi.decideApproval(card.id, action, card.payloadDigest);
        if (!matchesDecision(session, card, resolved, queries)) {
          throw new Error("The approval changed. Reopen this chat to review it.");
        }
        if (action === "approve" && approvalFlow[card.kind] === "batch") refreshSources();
      }
      if (request.signal.aborted) return;
      if (switchToAuto && action === "approve" && (resolved.status === "approved" || resolved.status === "consumed")) {
        writeApprovalMode("auto");
      }
      setDecisions((previous) => new Map(previous).set(card.id, resolved));
      // A declined action also resumes, so the writer can finish with the evidence it has.
      if (approvalFlow[card.kind] === "resume"
        && (resolved.status === "approved" || resolved.status === "consumed" || resolved.status === "rejected")) {
        await resumeApproval(session.id, card.id);
      } else {
        const fresh = await latest.current.readSession(session.id);
        if (!request.signal.aborted) latest.current.onSaved(session.id, null, fresh);
      }
    } catch (reason) {
      if (!request.signal.aborted) {
        latest.current.onToolError?.(reason);
        latest.current.onNotify(reason instanceof Error ? reason.message : "Could not update this action.");
      }
    } finally {
      if (operation.current === request) {
        operation.current = null;
        setDeciding(false);
      }
    }
  };
  const actions: ApprovalActions = {
    busy: deciding || pending !== null || !options.session || options.session.archived,
    resolve: (card) => {
      const session = options.session;
      if (session && !ownsApproval(session, card)) return undefined;
      const local = decisions.get(card.id);
      if (local?.undone) return local;
      // A saved decision supersedes a stale pending snapshot, including a revised search digest.
      const receipt = card.status === "pending" ? local : card;
      if (!receipt) return closedCards.has(card.id) ? undefined : card;
      if (!session || session.archived || approvalFlow[receipt.kind] !== "resume"
        || (receipt.status !== "approved" && receipt.status !== "rejected")) return receipt;

      // Only the current conversation head can still have an outstanding native call.
      const paused = session.messages.at(-1)?.context.pendingApproval;
      if (!isApproval(paused) || paused.id !== receipt.id || paused.kind !== receipt.kind) return receipt;
      return { ...receipt, continueTurn: () => void resumeApproval(session.id, receipt.id) };
    },
    decide: (card, decision, approvedQueries, switchToAuto) => void applyDecision(card, decision, approvedQueries, switchToAuto),
    undo: (card, batchId) => { if (card.batchId === batchId) void applyDecision(card, "undo"); },
  };

  const follow = useCallback((id: string, onIdle?: () => void) => {
    // A second open can supersede an idle check before its 204 arrives.
    if (current.current?.sessionId === id && (!onIdle || current.current.pending)) return;
    detach();
    const listener = newListener(id, latest.current.expectedWorkspaceId);
    current.current = listener;
    void listen(listener, () => knowledgeApi.followAnswer(
      id, (event) => hear(listener, event), listener.controller.signal, ...listener.workspace,
    ), true, onIdle);
  }, [detach, hear, listen]);

  const cancel = useCallback(() => {
    const listener = current.current;
    if (!listener?.pending || !listener.sessionId || listener.streamEnded) return;
    // Stop can ask Research to write from what it found. Keep the listener on success.
    void knowledgeApi.stopAnswer(listener.sessionId, ...listener.workspace).catch(() => {
      // The same listener can be refreshing history after its stream ends.
      if (current.current === listener && !listener.streamEnded) detach();
    });
  }, [detach]);

  return { pending, live, send, follow, cancel, detach, resumeApproval, actions, deciding };
}
