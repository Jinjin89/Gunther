import type { ConversationBrief, ConversationContext, KnowledgeSession, SessionMessage } from "@gunther/contracts";
import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AnswerEvent } from "../api";
import { useHomeAsk } from "./useHomeAsk";

const api = vi.hoisted(() => ({
  sessions: vi.fn(),
  session: vi.fn(),
  createSession: vi.fn(),
  sendMessageStream: vi.fn(),
  followAnswer: vi.fn(),
  stopAnswer: vi.fn(),
  fileSession: vi.fn(),
  refreshBrief: vi.fn(),
  editBrief: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), knowledgeApi: api }));
const reading = vi.hoisted(() => ({ auto: vi.fn(), focusSession: vi.fn() }));
vi.mock("../speech/readAloud", () => ({ readAloud: reading }));

const { AnswerStoppedError } = await import("../api");

const workspaceId = "wsp_home";
const at = "2026-10-02T08:00:00Z";
const home = (patch: Partial<KnowledgeSession> = {}): KnowledgeSession => ({
  id: "ses_home", knowledgeBaseId: "@home", title: "Markers", summary: "", focusChapterId: null,
  selectedSourceIds: [], pinned: false, archived: false, parentSessionId: null, branchedFromMessageId: null,
  messages: [], messageCount: patch.messages?.length ?? 0, createdAt: at, updatedAt: at, ...patch,
});
const message = (id: string, role: SessionMessage["role"], content: string, context: Partial<ConversationContext> = {}): SessionMessage => ({
  id, role, content, sessionId: "ses_home", createdAt: at, citations: [],
  context: { sourcesConsidered: 0, assertionsConsidered: 0, verifiedAssertions: 0, retrievalMode: "all", responderMode: "model", ...context },
});
const brief: ConversationBrief = { goal: "Compare markers", constraints: [], settled: [], open: [], edited: [], error: null };

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

/** A stream that waits until the test ends it, as a real answer being written does. */
function held() {
  let finish!: (value: unknown) => void;
  let fail!: (reason: unknown) => void;
  let signal: AbortSignal | undefined;
  const promise = new Promise((resolve, reject) => { finish = resolve; fail = reject; });
  api.sendMessageStream.mockImplementation((_id: string, _body: unknown, _hear: unknown, given?: AbortSignal) => {
    signal = given;
    given?.addEventListener("abort", () => fail(new DOMException("Aborted", "AbortError")));
    return promise;
  });
  return { finish, fail, aborted: () => Boolean(signal?.aborted) };
}

describe("asking from Home", () => {
  beforeEach(() => {
    Object.values(api).forEach((mock) => mock.mockReset());
    Object.values(reading).forEach((mock) => mock.mockClear());
    window.localStorage.clear();
    api.sessions.mockResolvedValue([]);
    api.createSession.mockResolvedValue(home());
    api.session.mockImplementation(async (id: string) => home({ id }));
    api.followAnswer.mockResolvedValue(null);
    api.stopAnswer.mockResolvedValue(undefined);
    api.refreshBrief.mockResolvedValue(brief);
  });
  afterEach(() => vi.unstubAllGlobals());

  it.each(["close", "fresh"] as const)("%s detaches the listener and starts the next Ask in a new conversation", async (action) => {
    window.localStorage.setItem("gunther:home-session", "ses_legacy");
    const stream = held();
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    act(() => { void result.current.ask("What marks T cells?"); });
    await waitFor(() => expect(api.sendMessageStream).toHaveBeenCalled());
    expect(api.createSession).toHaveBeenCalledOnce();
    expect(api.sendMessageStream.mock.calls[0]![0]).toBe("ses_home");
    act(() => result.current[action]());
    expect(stream.aborted()).toBe(true);
    await waitFor(() => expect(result.current.pending).toBeNull());
    expect(api.stopAnswer).not.toHaveBeenCalled();
    expect(result.current.session).toBeNull();
    expect(result.current.shown).toBe(false);
    expect(result.current.messages).toEqual([]);
    expect(result.current.error).toBeNull();

    api.createSession.mockResolvedValueOnce(home({ id: "ses_new" }));
    held();
    act(() => { void result.current.ask("New topic"); });
    await waitFor(() => expect(api.sendMessageStream).toHaveBeenLastCalledWith(
      "ses_new", { content: "New topic", expectedKnowledgeBaseId: "@home" }, expect.any(Function), expect.any(AbortSignal), workspaceId,
    ));
    expect(api.createSession).toHaveBeenCalledTimes(2);
    expect(api.createSession).toHaveBeenLastCalledWith("@home", { selectedSourceIds: [] }, workspaceId);
  });

  it("Stop asks the service to stop and then shows the question it kept", async () => {
    const stream = held();
    const knowledgeBaseIds = ["field"];
    const kept = home({ messages: [message("m1", "user", "Stop me?", { interrupted: "stopped", knowledgeBaseIds })] });
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    act(() => { void result.current.ask("Stop me?", { knowledgeBaseIds }); });
    await waitFor(() => expect(api.sendMessageStream).toHaveBeenCalled());
    act(() => result.current.cancel());
    expect(api.stopAnswer).toHaveBeenCalledWith("ses_home", workspaceId);
    expect(stream.aborted()).toBe(false);
    api.session.mockResolvedValue(kept);
    await act(async () => { stream.fail(new AnswerStoppedError()); });
    await waitFor(() => expect(result.current.messages).toHaveLength(1));
    expect(api.session).toHaveBeenCalledExactlyOnceWith("ses_home", workspaceId);
    expect(result.current.sessionScopeIds).toEqual(knowledgeBaseIds);
    expect(result.current.error).toBeNull();
    expect(result.current.pending).toBeNull();
  });

  it("reconciles a 204 follow with a turn saved after the first read and keeps a newer brief edit", async () => {
    const reconciliation = deferred<KnowledgeSession>();
    const answer = message("answer", "assistant", "Saved during open", { knowledgeBaseIds: ["field"] });
    api.session.mockResolvedValueOnce(home()).mockReturnValueOnce(reconciliation.promise);
    api.editBrief.mockResolvedValueOnce(brief);
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    await act(async () => { await result.current.open("ses_home"); });
    expect(api.followAnswer).toHaveBeenCalledExactlyOnceWith("ses_home", expect.any(Function), expect.any(AbortSignal), workspaceId);
    expect(api.session.mock.calls).toEqual([["ses_home", workspaceId], ["ses_home", workspaceId]]);
    expect(result.current.messages).toEqual([]);
    await act(async () => { await result.current.saveBrief(brief); });
    expect(api.editBrief).toHaveBeenCalledWith("ses_home", brief, workspaceId);
    await act(async () => {
      reconciliation.resolve(home({ messages: [answer], brief: { ...brief, goal: "Old goal" } }));
    });
    expect(result.current.messages).toEqual([answer]);
    expect(result.current.sessionScopeIds).toEqual(["field"]);
    expect(result.current.session?.brief).toEqual(brief);
    expect(result.current.pending).toBeNull();
    expect(reading.auto).not.toHaveBeenCalled();
  });

  it("ignores an idle follow's late history after moving to another conversation", async () => {
    const late = deferred<KnowledgeSession>();
    api.session.mockResolvedValueOnce(home()).mockReturnValueOnce(late.promise);
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    await act(async () => { await result.current.open("ses_home"); });
    expect(api.session).toHaveBeenCalledTimes(2);
    await act(async () => { await result.current.open("ses_other"); });
    await act(async () => { late.resolve(home({ messages: [message("a1", "assistant", "Old answer")] })); });
    expect(result.current.session?.id).toBe("ses_other");
    expect(result.current.messages).toEqual([]);
  });

  it("reopening a conversation follows the answer still being written", async () => {
    let finish!: (value: unknown) => void;
    api.followAnswer.mockImplementation((_id: string, hear: (event: AnswerEvent) => void) => {
      hear({ type: "resumed", question: "Still going?", startedAt: 1 });
      hear({ type: "text", text: "Half of it" });
      return new Promise((resolve) => { finish = resolve; });
    });
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    await act(async () => { await result.current.open("ses_home"); });
    expect(api.followAnswer).toHaveBeenCalledWith("ses_home", expect.any(Function), expect.any(AbortSignal), workspaceId);
    expect(result.current.pending).toBe("Still going?");
    expect(result.current.live?.text).toBe("Half of it");
    api.session.mockResolvedValue(home({ messageCount: 2 }));
    await act(async () => { finish({ assistantMessage: { id: "a1" } }); });
    await waitFor(() => expect(result.current.pending).toBeNull());
    expect(result.current.session?.messageCount).toBe(2);
  });

  it("replaces the Home listener only when the selected conversation loads", async () => {
    const stream = held();
    const missing = deferred<KnowledgeSession>();
    const superseded = deferred<KnowledgeSession>();
    const replacement = deferred<KnowledgeSession>();
    api.session.mockReturnValueOnce(missing.promise).mockReturnValueOnce(superseded.promise)
      .mockReturnValueOnce(replacement.promise);
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    act(() => { void result.current.ask("Keep this answer going"); });
    await waitFor(() => expect(api.sendMessageStream).toHaveBeenCalled());

    act(() => { void result.current.open("ses_missing"); });
    expect(stream.aborted()).toBe(false);
    await act(async () => { missing.reject(new Error("Conversation was removed")); });
    expect(result.current.error).toBe("Conversation was removed");
    expect(result.current.session?.id).toBe("ses_home");
    expect(result.current.pending).toBe("Keep this answer going");
    expect(stream.aborted()).toBe(false);

    act(() => {
      void result.current.open("ses_earlier");
      void result.current.open("ses_other");
    });
    await act(async () => { superseded.resolve(home({ id: "ses_earlier" })); });
    expect(result.current.session?.id).toBe("ses_home");
    expect(stream.aborted()).toBe(false);
    expect(api.followAnswer).not.toHaveBeenCalled();
    await act(async () => { replacement.resolve(home({ id: "ses_other" })); });
    expect(result.current.session?.id).toBe("ses_other");
    expect(stream.aborted()).toBe(true);
    expect(api.followAnswer).toHaveBeenCalledWith("ses_other", expect.any(Function), expect.any(AbortSignal), workspaceId);
  });

  it("keeps the saved answer when Stop fails during the follow history refresh", async () => {
    const stop = deferred<void>();
    const turn = deferred<unknown>();
    const history = deferred<KnowledgeSession>();
    api.stopAnswer.mockReturnValueOnce(stop.promise);
    api.session.mockResolvedValueOnce(home()).mockReturnValueOnce(history.promise);
    api.followAnswer.mockImplementationOnce((_id: string, hear: (event: AnswerEvent) => void) => {
      hear({ type: "resumed", question: "What was saved?", startedAt: 1 });
      return turn.promise;
    });
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    await act(async () => { await result.current.open("ses_home"); });
    act(() => result.current.cancel());
    expect(api.stopAnswer).toHaveBeenCalledWith("ses_home", workspaceId);

    const assistantMessage = message("ans_saved", "assistant", "The saved answer");
    await act(async () => { turn.resolve({ assistantMessage }); });
    expect(api.session).toHaveBeenCalledTimes(2);
    await act(async () => { stop.reject(new Error("Stop request failed")); });
    const signal = api.followAnswer.mock.calls[0]?.[2] as AbortSignal;
    expect(signal.aborted).toBe(false);

    await act(async () => { history.resolve(home({ messageCount: 1, messages: [assistantMessage] })); });
    expect(result.current.messages).toEqual([assistantMessage]);
    expect(result.current.pending).toBeNull();
  });

  it("ignores a previous follow's delayed history when another conversation is answering", async () => {
    let complete!: (turn: unknown) => void;
    let reload!: (session: KnowledgeSession) => void;
    const history = new Promise<KnowledgeSession>((resolve) => { reload = resolve; });
    api.session.mockResolvedValueOnce(home()).mockReturnValueOnce(history)
      .mockResolvedValueOnce(home({ id: "ses_other" }));
    api.followAnswer.mockImplementationOnce((_id, hear: (event: AnswerEvent) => void) => {
      hear({ type: "resumed", question: "The old question", startedAt: 1 });
      return new Promise((resolve) => { complete = resolve; });
    });
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    await act(async () => { await result.current.open("ses_home"); });
    await act(async () => { complete({ assistantMessage: { id: "old_answer" } }); });
    expect(api.session).toHaveBeenCalledTimes(2);
    const following = api.followAnswer.mock.calls[0]?.[2] as AbortSignal;
    act(() => result.current.cancel());
    expect(api.stopAnswer).not.toHaveBeenCalled();

    await act(async () => { await result.current.open("ses_other"); });
    expect(following.aborted).toBe(true);
    held();
    act(() => { void result.current.ask("The new question"); });
    await act(async () => { reload(home({ messageCount: 2 })); });
    expect(result.current.session?.id).toBe("ses_other");
    expect(result.current.pending).toBe("The new question");
    expect(reading.auto).not.toHaveBeenCalled();
    expect(api.stopAnswer).not.toHaveBeenCalled();
    act(() => result.current.cancel());
    expect(api.stopAnswer).toHaveBeenCalledWith("ses_other", workspaceId);
  });

  it("releases Home's listener when the Stop request fails", async () => {
    const stream = held();
    api.stopAnswer.mockRejectedValueOnce(new Error("Service unavailable"));
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    act(() => { void result.current.ask("Stop me?"); });
    await waitFor(() => expect(api.sendMessageStream).toHaveBeenCalled());
    await act(async () => { result.current.cancel(); });
    expect(stream.aborted()).toBe(true);
    expect(result.current.pending).toBeNull();
    expect(result.current.error).toBeNull();
  });

  it("reports a workspace conflict on send even when the recovery history read succeeds", async () => {
    const { knowledgeApi } = await vi.importActual<typeof import("../api")>("../api");
    const detail = "Workspace identity changed";
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json({ detail }, { status: 409 })));
    api.sendMessageStream.mockImplementationOnce(knowledgeApi.sendMessageStream);
    const onWorkspaceConflict = vi.fn();
    const { result } = renderHook(() => useHomeAsk(workspaceId, onWorkspaceConflict));
    await act(async () => { await result.current.open("ses_home"); });
    const draft = { text: "Compare sites", mentionIds: ["field"], skill: "research", budget: "deep" as const };
    act(() => result.current.setDraftState(draft));
    api.session.mockClear();
    await act(async () => {
      await result.current.ask(draft.text, { knowledgeBaseIds: draft.mentionIds, skill: draft.skill, budget: draft.budget });
    });
    expect(api.session).toHaveBeenCalledExactlyOnceWith("ses_home", workspaceId);
    expect(onWorkspaceConflict).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ status: 409, message: detail }));
    expect(result.current.draftState).toEqual(draft);
    expect(result.current.pending).toBeNull();
  });

  it("shows the saved failed question and retries its request in the same conversation", async () => {
    const options = { skill: "research", budget: "deep" } as const;
    const failed = message("m1", "user", "Research it", {
      interrupted: "failed", modelError: "Provider failed", askFailure: { needsModel: false, hasTrace: false, options },
    });
    const { knowledgeApi } = await vi.importActual<typeof import("../api")>("../api");
    const detail = "Gunther is still answering the last question here.";
    const event = JSON.stringify({ status: 502, detail: "Provider failed", questionId: failed.id });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(new Response(`event: error\ndata: ${event}\n\n`))
      .mockResolvedValueOnce(Response.json({ detail }, { status: 409 })));
    api.session.mockResolvedValue(home({ messages: [failed] }));
    api.sendMessageStream.mockImplementationOnce(knowledgeApi.sendMessageStream)
      .mockImplementationOnce(knowledgeApi.sendMessageStream)
      .mockResolvedValueOnce({ session: home(), userMessage: failed, assistantMessage: message("a1", "assistant", "Found it") });
    const onWorkspaceConflict = vi.fn();
    const { result } = renderHook(() => useHomeAsk(workspaceId, onWorkspaceConflict));
    await act(async () => { await result.current.ask(failed.content, options); });
    expect(result.current.messages).toEqual([failed]);
    expect(result.current.error).toBeNull();
    await act(async () => { await result.current.ask(failed.content, failed.context.askFailure?.options); });
    expect(result.current.error).toBe(detail);
    expect(onWorkspaceConflict).not.toHaveBeenCalled();
    expect(result.current.messages).toEqual([failed]);
    await act(async () => { await result.current.ask(failed.content, failed.context.askFailure?.options); });
    expect(api.createSession).toHaveBeenCalledOnce();
    expect(api.sendMessageStream).toHaveBeenLastCalledWith("ses_home", { content: failed.content, ...options, expectedKnowledgeBaseId: "@home" }, expect.any(Function), expect.any(AbortSignal), workspaceId);
    expect(api.refreshBrief).toHaveBeenCalledExactlyOnceWith("ses_home", workspaceId);
    expect(result.current.session?.brief).toEqual(brief);
  });

  it("ignores the old remembered session until an explicit open focuses it for reading", async () => {
    window.localStorage.setItem("gunther:home-session", "ses_home");
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    await act(async () => { await Promise.resolve(); });
    expect(api.session).not.toHaveBeenCalled();
    expect(api.sessions).not.toHaveBeenCalled();
    expect(api.followAnswer).not.toHaveBeenCalled();
    expect(result.current.session).toBeNull();
    expect(result.current.shown).toBe(false);
    expect(reading.focusSession).not.toHaveBeenCalled();

    await act(async () => { await expect(result.current.open("ses_home")).resolves.toBe(true); });
    expect(api.session.mock.calls).toEqual([["ses_home", workspaceId], ["ses_home", workspaceId]]);
    expect(result.current.shown).toBe(true);
    expect(reading.focusSession).toHaveBeenCalledExactlyOnceWith("ses_home");
  });

  it.each([
    ["a filed chat", { knowledgeBaseId: "library" }],
    ["an archived chat", { archived: true }],
    ["a different chat", { id: "ses_other" }],
  ] as const)("rejects %s before following it", async (_, patch) => {
    api.session.mockResolvedValue(home(patch));
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    await act(async () => { await expect(result.current.open("ses_home")).resolves.toBe(false); });
    expect(result.current.session).toBeNull();
    expect(result.current.shown).toBe(false);
    expect(api.followAnswer).not.toHaveBeenCalled();
    expect(reading.focusSession).not.toHaveBeenCalled();
  });

  it("uses the latest answer's libraries, including an unscoped turn or interrupted question", async () => {
    const first = message("a1", "assistant", "First", { knowledgeBaseIds: ["old"] });
    const last = message("a2", "assistant", "Second", { knowledgeBaseIds: ["biology", "field"] });
    const interrupted = message("q3", "user", "One more", {
      interrupted: "failed", askFailure: { needsModel: false, hasTrace: false, options: { knowledgeBaseIds: ["lab"] } },
    });
    const stopped = message("q4", "user", "Stopped", { interrupted: "stopped", knowledgeBaseIds: ["field"] });
    const unrestricted = message("q5", "user", "All", { ...interrupted.context, knowledgeBaseIds: [] });
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    for (const { messages, scope } of [
      { messages: [first, last], scope: ["biology", "field"] },
      { messages: [last, interrupted], scope: ["lab"] },
      { messages: [last, stopped], scope: ["field"] },
      { messages: [last, unrestricted], scope: [] },
      { messages: [last, message("a3", "assistant", "All libraries")], scope: [] },
    ]) {
      api.session.mockResolvedValue(home({ messages }));
      await act(async () => { await result.current.open("ses_home"); });
      expect(result.current.sessionScopeIds).toEqual(scope);
    }
  });

  it("keeps follow-up drafts with each thread and clears only the new draft on New", async () => {
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    act(() => result.current.setDraft("New question"));
    await act(async () => { await result.current.open("ses_home"); });
    expect(result.current.draft).toBe("");
    const draft = { text: "First follow-up", mentionIds: ["field"], skill: "research", budget: "deep" as const };
    act(() => result.current.setDraftState(draft));
    await act(async () => { await result.current.open("ses_other"); });
    expect(result.current.draftState).toEqual({ text: "", mentionIds: null, skill: null, budget: "standard" });
    act(() => result.current.setDraft("Second follow-up"));
    act(() => result.current.close());
    expect(result.current.draft).toBe("New question");
    await act(async () => { await result.current.open("ses_home"); });
    expect(result.current.draftState).toEqual(draft);
    act(() => result.current.fresh());
    expect(result.current.draft).toBe("");
    await act(async () => { await result.current.open("ses_other"); });
    expect(result.current.draft).toBe("Second follow-up");
  });

  it("detaches a running answer on workspace change and isolates drafts for identical session IDs", async () => {
    const stream = held();
    const { result, rerender } = renderHook((id) => useHomeAsk(id), { initialProps: workspaceId });
    await act(async () => { await result.current.open("ses_home"); });
    act(() => { void result.current.ask("Compare markers"); });
    await waitFor(() => expect(api.sendMessageStream).toHaveBeenCalledOnce());
    act(() => result.current.setDraftState({ text: "Private follow-up", mentionIds: ["field"] }));
    rerender("another-workspace");
    expect(stream.aborted()).toBe(true);
    expect(result.current).toMatchObject({ session: null, shown: false, pending: null, draft: "" });
    await act(async () => { await result.current.open("ses_home"); });
    expect(api.session).toHaveBeenLastCalledWith("ses_home", "another-workspace");
    expect(result.current.draftState).toMatchObject({ text: "", mentionIds: null });
    rerender(workspaceId);
    await act(async () => { await result.current.open("ses_home"); });
    expect(result.current.draftState).toMatchObject({ text: "Private follow-up", mentionIds: ["field"] });
  });

  it("blocks a same-tick send while filing and preserves the scoped draft if filing fails", async () => {
    const filing = deferred<KnowledgeSession>();
    api.fileSession.mockReturnValueOnce(filing.promise);
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    await act(async () => { await result.current.open("ses_home"); });
    const draft = { text: "Follow up", mentionIds: ["field"] };
    act(() => result.current.setDraftState(draft));
    await act(async () => {
      void result.current.file("destination");
      await result.current.ask(draft.text, { knowledgeBaseIds: draft.mentionIds });
      await expect(result.current.file("other")).resolves.toBeNull();
    });
    expect(api.fileSession).toHaveBeenCalledExactlyOnceWith("ses_home", "destination", workspaceId);
    expect(result.current.filing).toBe(true);
    expect(api.sendMessageStream).not.toHaveBeenCalled();
    await act(async () => { filing.reject(new Error("Filing failed")); });
    expect(result.current).toMatchObject({ filing: false, shown: true, error: "Filing failed", draftState: draft });
    held();
    act(() => { void result.current.ask(draft.text, { knowledgeBaseIds: draft.mentionIds }); });
    expect(api.sendMessageStream).toHaveBeenCalledExactlyOnceWith("ses_home", {
      content: draft.text, knowledgeBaseIds: draft.mentionIds, expectedKnowledgeBaseId: "@home",
    }, expect.any(Function), expect.any(AbortSignal), workspaceId);
  });

  it("blocks filing as soon as a send starts, before the pending state renders", async () => {
    held();
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    await act(async () => { await result.current.open("ses_home"); });
    await act(async () => {
      void result.current.ask("Follow up");
      await expect(result.current.file("destination")).resolves.toBeNull();
    });
    expect(api.sendMessageStream).toHaveBeenCalledOnce();
    expect(api.fileSession).not.toHaveBeenCalled();
    expect(result.current.pending).toBe("Follow up");
  });

  it("clears the filed thread and ignores a late brief edit from it", async () => {
    const save = deferred<ConversationBrief>();
    const answer = message("a1", "assistant", "Results", { knowledgeBaseIds: ["field"] });
    api.session.mockImplementation(async (id: string) => home({ id, messages: id === "ses_home" ? [answer] : [] }));
    api.editBrief.mockReturnValueOnce(save.promise);
    api.fileSession.mockResolvedValueOnce(home({ knowledgeBaseId: "field" }));
    const { result } = renderHook(() => useHomeAsk(workspaceId));
    await act(async () => { await result.current.open("ses_home"); });
    act(() => result.current.setDraft("About that answer"));
    act(() => { void result.current.saveBrief(brief); });
    expect(result.current.briefUpdating).toBe(true);
    await act(async () => { await expect(result.current.file("field")).resolves.toBe("ses_home"); });
    expect(api.fileSession).toHaveBeenCalledExactlyOnceWith("ses_home", "field", workspaceId);
    expect(result.current).toMatchObject({
      shown: false, session: null, messages: [], draft: "", sessionScopeIds: [], briefUpdating: false, error: null,
    });
    await act(async () => { await result.current.open("ses_other"); });
    await act(async () => { save.resolve(brief); });
    expect(result.current.session?.brief).toBeUndefined();
  });
});
