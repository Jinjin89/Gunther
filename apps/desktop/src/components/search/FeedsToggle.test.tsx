import { createSessionMessageSchema, type FeedGroupOut, type FeedSubscriptionOut, type KnowledgeSession, type SessionMessage } from "@gunther/contracts";
import { act, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "../../api";
import { feedsApi } from "../../feedsApi";
import { MODELS_CHANGED_EVENT } from "../../models/askModel";
import { HomePage } from "../../pages/HomePage";
import { SessionWorkspace } from "../../pages/SessionWorkspace";
import { OPEN_HOME_SESSION_KEY, useHomeAsk } from "../../pages/useHomeAsk";
import { useLibraryChats } from "../../pages/useLibraryChats";
import { readAloud } from "../../speech/readAloud";
import { makeBase } from "../../test/fixtures";
import { toolsApi } from "../../toolsApi";
import { CapabilitiesControl } from "./CapabilitiesPopover";
import {
  __resetAskFeedsCacheForTest, resetAskFeedsScope, transferAskFeedsScope, useAskFeeds,
} from "./FeedsToggle";
import { FollowUpState, SearchComposer } from "./SearchComposer";

const { ApiRequestError, knowledgeApi } = api;
const workspaceId = "workspace";
const enabled = { enabled: true } as FeedSubscriptionOut;
const group = (id: string, name: string): FeedGroupOut => ({
  id, name, position: 0, subscriptionCount: 1, errorCount: 0, unreadCount: 0,
  knowledgeBaseId: null, libraryTitle: null, focus: null, createdAt: "2026-10-01T00:00:00Z",
});
const science = group("g1", "研究");
const reports = group("g2", "Reports");

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

function Control({ scope = "home", workspace = workspaceId, disabled = false } = {}) {
  const props = useAskFeeds(scope, workspace);
  return <>
    {props.available && <CapabilitiesControl feedsProps={props} web={false} onWebChange={vi.fn()} approvalMode="ask" onApprovalModeChange={vi.fn()} disabled={disabled} />}
    <output>{props.ready && JSON.stringify(props.requestScope)}</output>
  </>;
}

const request = () => JSON.parse(screen.getByRole("status").textContent!);
const button = () => screen.getByRole("button", { name: /^Capabilities:/ });
const openCap = () => {
  fireEvent.click(button());
  return screen.getByRole("dialog", { name: "Capabilities and permissions" });
};
const select = (name: string) => {
  const dialog = screen.queryByRole("dialog", { name: "Capabilities and permissions" }) ?? openCap();
  if (name === "Off") {
    const sw = within(dialog).getByRole("switch", { name: "Feeds" });
    if ((sw as HTMLInputElement).checked) fireEvent.click(sw);
    return;
  }
  const sw = within(dialog).getByRole("switch", { name: "Feeds" });
  if (!(sw as HTMLInputElement).checked) fireEvent.click(sw);
  const sel = within(dialog).getByRole("combobox", { name: "Feed group" });
  const opt = within(sel).getAllByRole("option").find((o) => o.textContent === name)!;
  fireEvent.change(sel, { target: { value: (opt as HTMLOptionElement).value } });
};
const refresh = (id?: string) => act(() => {
  window.dispatchEvent(new CustomEvent("gunther:feeds-updated", { detail: { workspaceId: id } }));
});

beforeEach(() => {
  __resetAskFeedsCacheForTest();
  vi.spyOn(feedsApi, "listSubscriptions").mockResolvedValue([enabled]);
  vi.spyOn(feedsApi, "listGroups").mockResolvedValue([]);
});

describe("message feed scope validation", () => {
  it("allows omitted or null groups, trims IDs and accepts the inclusive limits", () => {
    const message = { content: "Question" };
    const ids = Array.from({ length: 20 }, (_, i) => String(i).padStart(40, "0"));
    expect(createSessionMessageSchema.parse(message)).toEqual(message);
    expect(createSessionMessageSchema.parse({ ...message, feeds: false, feedGroupIds: null }).feedGroupIds).toBeNull();
    expect(createSessionMessageSchema.parse({
      ...message, feeds: true, feedGroupIds: ids.map((id) => ` ${id} `),
    }).feedGroupIds).toEqual(ids);
  });

  it.each([
    { feedGroupIds: ["a"] }, { feeds: false, feedGroupIds: ["a"] },
    { feeds: true, feedGroupIds: [] }, { feeds: true, feedGroupIds: ["  "] },
    { feeds: true, feedGroupIds: ["a", " a "] }, { feeds: true, feedGroupIds: ["a".repeat(41)] },
    { feeds: true, feedGroupIds: Array.from({ length: 21 }, (_, i) => String(i)) },
  ])("reports invalid group scope on feedGroupIds for %o", (scope) => {
    const result = createSessionMessageSchema.safeParse({ content: "Question", ...scope });
    expect(result.error?.issues[0]?.path[0]).toBe("feedGroupIds");
  });
});

describe("feed source updates", () => {
  it("announces each completed source edit once without an unread event or an event on failure", async () => {
    const http = vi.spyOn(api, "requestResponse").mockImplementation(async (_, init) =>
      init?.method === "DELETE" ? new Response(null, { status: 204 }) : Response.json({}));
    const events = vi.spyOn(window, "dispatchEvent");
    const writes = [
      () => feedsApi.createGroup(workspaceId, { name: science.name }),
      () => feedsApi.updateGroup(workspaceId, science.id, { name: reports.name }),
      () => feedsApi.deleteGroup(workspaceId, science.id),
      () => feedsApi.subscribe(workspaceId, { adapter: "rss_atom", config: {} }),
      () => feedsApi.updateSubscription(workspaceId, "stream", { enabled: false }),
      () => feedsApi.deleteSubscription(workspaceId, "stream"),
      () => feedsApi.importOpml(workspaceId, { xml: "<opml/>" }),
      () => feedsApi.importPack(workspaceId, { content: "{}" }),
    ];
    for (const write of writes) {
      events.mockClear();
      const pending = write();
      expect(events).not.toHaveBeenCalled();
      await pending;
      expect(events).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
        type: "gunther:feed-sources-updated", detail: { workspaceId },
      }));
    }
    events.mockClear();
    http.mockRejectedValueOnce(new ApiRequestError("Conflict", 409));
    await expect(feedsApi.deleteGroup(workspaceId, science.id)).rejects.toThrow("Conflict");
    expect(events).not.toHaveBeenCalled();
  });

  it("reflects creation while away and waits for the new group list after a deletion", async () => {
    vi.spyOn(api, "requestResponse").mockResolvedValueOnce(Response.json(science))
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    const view = render(<Control />);
    await screen.findByRole("button", { name: /^Capabilities:/ });
    view.unmount();
    vi.mocked(feedsApi.listGroups).mockResolvedValueOnce([science]);
    expect(await feedsApi.createGroup(workspaceId, { name: science.name })).toEqual(science);
    render(<Control />);
    await screen.findByRole("button", { name: /^Capabilities:/ });
    select(science.name);
    const groups = deferred<FeedGroupOut[]>();
    vi.mocked(feedsApi.listGroups).mockReturnValueOnce(groups.promise);
    await act(async () => feedsApi.deleteGroup(workspaceId, science.id));
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
    await act(async () => groups.resolve([reports]));
    expect(request()).toEqual({ feeds: true });
  });
});

describe("Ask feed scope", () => {
  it.each(["remount", "online", MODELS_CHANGED_EVENT])("recovers from a failed metadata read on %s", async (trigger) => {
    if (trigger === "remount") vi.mocked(feedsApi.listSubscriptions).mockRejectedValueOnce(new ApiRequestError("Denied", 403));
    else vi.mocked(feedsApi.listGroups).mockRejectedValueOnce(
      trigger === "online" ? new Error("Offline") : new ApiRequestError("Unavailable", 503),
    );
    const view = render(<Control />);
    await screen.findByText(JSON.stringify({ feeds: false }));
    expect(screen.queryByRole("button")).toBeNull();
    if (trigger === "remount") {
      view.unmount();
      render(<Control />);
    } else act(() => { window.dispatchEvent(new Event(trigger)); });
    await screen.findByRole("button", { name: /^Capabilities:/ });
    expect(feedsApi.listSubscriptions).toHaveBeenCalledTimes(2);
    expect(feedsApi.listGroups).toHaveBeenCalledTimes(2);
  });

  it("resets an unsent Home choice on close", async () => {
    const home = renderHook(() => useHomeAsk(workspaceId));
    render(<Control />);
    await screen.findByRole("button", { name: /^Capabilities:/ });
    const dialog = openCap();
    fireEvent.click(within(dialog).getByRole("switch", { name: "Feeds" }));
    expect(request()).toEqual({ feeds: false });
    act(() => home.result.current.close());
    expect(request()).toEqual({ feeds: true });
  });

  it("hides when all subscriptions are disabled or unavailable, even with groups", async () => {
    vi.mocked(feedsApi.listGroups).mockResolvedValue([science]);
    vi.mocked(feedsApi.listSubscriptions).mockResolvedValueOnce([{ ...enabled, enabled: false }]);
    render(<Control />);
    await screen.findByText(JSON.stringify({ feeds: false }));
    expect(screen.queryByRole("button")).toBeNull();
    refresh();
    await screen.findByRole("button", { name: /^Capabilities:/ });
    vi.mocked(feedsApi.listSubscriptions).mockRejectedValueOnce(new Error("Forbidden"));
    refresh();
    await waitFor(() => expect(screen.queryByRole("button")).toBeNull());
    expect(request()).toEqual({ feeds: false });
  });

  it.each(["empty", "forbidden"])("shows a direct Feeds switch inside Capabilities when the groups list is %s", async (state) => {
    if (state === "forbidden") vi.mocked(feedsApi.listGroups).mockRejectedValueOnce(new ApiRequestError("Forbidden", 403));
    const view = render(<Control />);
    const toggle = await screen.findByRole("button", { name: /^Capabilities:/ });
    expect(request()).toEqual({ feeds: true });
    const dialog = openCap();
    const sw = within(dialog).getByRole("switch", { name: "Feeds" });
    expect(within(dialog).queryByRole("combobox", { name: "Feed group" })).toBeNull();
    expect(sw).toBeChecked();
    fireEvent.click(sw);
    expect(sw).not.toBeChecked();
    expect(request()).toEqual({ feeds: false });
    fireEvent.click(sw);
    expect(sw).toBeChecked();
    expect(request()).toEqual({ feeds: true });
    view.rerender(<Control disabled />);
    expect(toggle).toBeDisabled();
    act(() => { window.dispatchEvent(new Event("online")); });
    expect(feedsApi.listGroups).toHaveBeenCalledOnce();
  });

  it("uses an inline Feed group select with the current selection and sends only the selected ID", async () => {
    vi.mocked(feedsApi.listGroups).mockResolvedValue([science, reports]);
    render(<Control />);
    const toggle = await screen.findByRole("button", { name: /^Capabilities:/ });
    expect(toggle).not.toHaveClass("is-on");
    expect(request()).toEqual({ feeds: true });
    const dialog = openCap();
    const sel = within(dialog).getByRole("combobox", { name: "Feed group" });
    expect(within(sel).getAllByRole("option").map((o) => o.textContent)).toEqual(["All feeds", science.name, reports.name]);
    fireEvent.change(sel, { target: { value: science.id } });
    expect(toggle).toHaveClass("is-on");
    expect(toggle).toHaveTextContent(science.name);
    expect(request()).toEqual({ feeds: true, feedGroupIds: [science.id] });
    fireEvent.click(within(dialog).getByRole("switch", { name: "Feeds" }));
    expect(toggle).not.toHaveClass("is-on");
    expect(request()).toEqual({ feeds: false });
    fireEvent.click(within(dialog).getByRole("switch", { name: "Feeds" }));
    fireEvent.change(within(dialog).getByRole("combobox", { name: "Feed group" }), { target: { value: "" } });
    expect(request()).toEqual({ feeds: true });
  });

  it("keeps groups with the same names as commands distinct", async () => {
    const errors = vi.spyOn(console, "error");
    vi.mocked(feedsApi.listGroups).mockResolvedValue([group("a", "All feeds"), group("b", "Off")]);
    render(<Control />);
    await screen.findByRole("button", { name: /^Capabilities:/ });
    const dialog = openCap();
    const sel = within(dialog).getByRole("combobox", { name: "Feed group" });
    fireEvent.change(sel, { target: { value: "a" } });
    expect(request()).toEqual({ feeds: true, feedGroupIds: ["a"] });
    fireEvent.change(sel, { target: { value: "b" } });
    expect(request()).toEqual({ feeds: true, feedGroupIds: ["b"] });
    expect(errors).not.toHaveBeenCalled();
  });

  it("resolves deleted groups to All feeds and ignores stale refreshes", async () => {
    vi.mocked(feedsApi.listGroups).mockResolvedValue([science, reports]);
    render(<Control />);
    await screen.findByRole("button", { name: /^Capabilities:/ });
    select(science.name);
    const older = deferred<FeedGroupOut[]>();
    vi.mocked(feedsApi.listGroups).mockReturnValueOnce(older.promise)
      .mockResolvedValueOnce([reports]);
    refresh("other");
    expect(feedsApi.listGroups).toHaveBeenCalledOnce();
    refresh(workspaceId);
    refresh();
    await waitFor(() => expect(request()).toEqual({ feeds: true }));
    await act(async () => older.resolve([science]));
    expect(button()).not.toHaveClass("is-on");
    expect(request()).toEqual({ feeds: true });
  });

  it("moves Home choices into a new chat and shares workspace metadata", async () => {
    vi.mocked(feedsApi.listGroups).mockResolvedValue([science]);
    const view = render(<Control />, { reactStrictMode: true });
    await screen.findByRole("button");
    select(science.name);
    act(() => transferAskFeedsScope(workspaceId, "home", "home"));
    expect(request()).toEqual({ feeds: true, feedGroupIds: [science.id] });
    act(() => transferAskFeedsScope(workspaceId, "home", "thread"));
    expect(request()).toEqual({ feeds: true });
    view.rerender(<Control scope="thread" />);
    expect(request()).toEqual({ feeds: true, feedGroupIds: [science.id] });
    select("Off");
    view.rerender(<Control scope="another" />);
    expect(request()).toEqual({ feeds: true });
    view.unmount();
    const again = render(<Control scope="thread" />);
    expect(request()).toEqual({ feeds: false });
    expect(feedsApi.listSubscriptions).toHaveBeenCalledExactlyOnceWith(workspaceId);
    expect(feedsApi.listGroups).toHaveBeenCalledExactlyOnceWith(workspaceId);
    again.rerender(<Control scope="thread" workspace="other" />);
    await screen.findByRole("button");
    expect(request()).toEqual({ feeds: true });
    expect(feedsApi.listGroups).toHaveBeenLastCalledWith("other");
    again.rerender(<Control scope="thread" />);
    expect(request()).toEqual({ feeds: false });
    act(() => resetAskFeedsScope(workspaceId, "thread"));
    expect(request()).toEqual({ feeds: true });
  });

  it("invalidates metadata while the composer is unmounted", async () => {
    const view = render(<Control />);
    await screen.findByRole("button");
    view.unmount();
    vi.mocked(feedsApi.listSubscriptions).mockResolvedValue([]);
    refresh(workspaceId);
    render(<Control />);
    await screen.findByText(JSON.stringify({ feeds: false }));
    expect(screen.queryByRole("button")).toBeNull();
  });
});

describe("Ask composer sends", () => {
  const base = makeBase();
  const at = "2026-10-01T00:00:00Z";
  const session: KnowledgeSession = {
    id: "thread", knowledgeBaseId: "@home", title: "Updates", summary: "", focusChapterId: null,
    selectedSourceIds: [], pinned: false, archived: false, parentSessionId: null, branchedFromMessageId: null,
    messageCount: 0, createdAt: at, updatedAt: at, messages: [],
  };
  const question: SessionMessage = {
    id: "q", sessionId: session.id, role: "user", content: "What changed?", citations: [], createdAt: at,
    context: { sourcesConsidered: 0, assertionsConsidered: 0, verifiedAssertions: 0, retrievalMode: "all", responderMode: "model" },
  };
  const failed: SessionMessage = { ...question, context: {
    ...question.context, interrupted: "failed",
    askFailure: { needsModel: false, hasTrace: false, options: { feeds: true, feedGroupIds: ["previous"] } },
  } };
  const send = () => vi.mocked(knowledgeApi.sendMessageStream).mock.calls;
  const press = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
  const ask = (field: string, content: string) => {
    const box = screen.getByRole("textbox", { name: field });
    fireEvent.change(box, { target: { value: content } });
    fireEvent.keyDown(box, { key: "Enter" });
  };

  beforeEach(() => {
    vi.mocked(feedsApi.listGroups).mockResolvedValue([science]);
    vi.spyOn(knowledgeApi, "modelMenu").mockResolvedValue({ models: [], default: null, efforts: [] });
    vi.spyOn(knowledgeApi, "health").mockResolvedValue({
      status: "ok", extractionMode: "local", webSearchMode: "tavily", transcriptionMode: "not_configured",
      transcriptionProvider: "none", transcriptionModel: "", summaryMode: "off",
    });
    vi.spyOn(knowledgeApi, "askSkills").mockResolvedValue([]);
    vi.spyOn(knowledgeApi, "followAnswer").mockResolvedValue(null);
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue({ goal: "", constraints: [], settled: [], open: [], edited: [], error: null });
    vi.spyOn(knowledgeApi, "createSession").mockResolvedValue(session);
    vi.spyOn(toolsApi, "getRuntime").mockRejectedValue(new Error("Unavailable"));
    vi.spyOn(readAloud, "auto").mockResolvedValue(undefined);
    vi.spyOn(knowledgeApi, "sendMessageStream").mockImplementation(async (_, input) => ({
      session,
      userMessage: { ...question, content: input.content, id: `q-${send().length}` },
      assistantMessage: { ...question, role: "assistant", id: `a-${send().length}`, content: `Answer ${send().length}` },
    }));
  });
  afterEach(() => window.localStorage.clear());

  function openHome(workspace = Promise.resolve(workspaceId)) {
    vi.spyOn(knowledgeApi, "homeSummary").mockResolvedValue({
      workspaceId, asOf: at, chats: [], outputs: [], captures: [], keyResults: [], issues: [], feedsUnread: 0, feedsSubscribed: 1,
      inbox: { unfiled: 0, needsReview: 0, total: 0, latestTitle: null },
    });
    render(<HomePage bases={[]} inboxCount={0} onCapture={vi.fn()} onOpenBase={vi.fn()} onOpenNote={vi.fn()}
      onCreateBase={vi.fn()} onOpenInbox={vi.fn()} onNotify={vi.fn()} resolveWorkspaceId={() => workspace} />);
    expect(screen.queryByRole("button", { name: /^Capabilities:/ })).toBeNull();
    fireEvent.click(within(screen.getByRole("group", { name: "Home mode" })).getByRole("button", { name: "Ask" }));
  }

  function Library(props: { workspaceId?: string | null }) {
    const chats = useLibraryChats(base.id, vi.fn(), vi.fn());
    return <SessionWorkspace {...props} base={base} chats={chats} onNotify={vi.fn()} onInspectSources={vi.fn()} onInspectCitation={vi.fn()} />;
  }

  it("disables Capabilities trigger while filing and prevents interaction when disabled", async () => {
    function Composer({ filing = false, disabled = false }) {
      const feedsProps = useAskFeeds("home", workspaceId);
      return <FollowUpState.Provider value={{ filing, evidenceOpen: false }}>
        <SearchComposer mode="ask" bases={[]} value="" mentionIds={[]} web={false} busy={false} feedsProps={feedsProps}
          disabled={disabled} onValueChange={vi.fn()} onMentionsChange={vi.fn()} onWebChange={vi.fn()} onSubmit={vi.fn()} onClear={vi.fn()} />
      </FollowUpState.Provider>;
    }
    const view = render(<Composer />);
    const trigger = await screen.findByRole("button", { name: /^Capabilities:/ });
    fireEvent.click(trigger);
    expect(screen.getByRole("dialog", { name: "Capabilities and permissions" })).toBeVisible();
    view.rerender(<Composer filing />);
    expect(trigger).toBeDisabled();
    expect(screen.queryByRole("dialog", { name: "Capabilities and permissions" })).toBeNull();
    view.rerender(<Composer />);
    expect(trigger).toBeEnabled();
    fireEvent.click(trigger);
    expect(screen.getByRole("dialog", { name: "Capabilities and permissions" })).toBeVisible();
    view.rerender(<Composer disabled />);
    expect(trigger).toBeDisabled();
    expect(screen.queryByRole("dialog", { name: "Capabilities and permissions" })).toBeNull();
    view.rerender(<Composer />);
    expect(trigger).toBeEnabled();
  });

  it.each(["Clear draft", "Search"])("resets unsent Home choices on %s", async (action) => {
    openHome();
    await waitFor(() => expect(button()).toHaveAttribute("aria-label", expect.stringContaining("Feeds")));
    const dialog = openCap();
    fireEvent.click(within(dialog).getByRole("switch", { name: "Feeds" }));
    expect(within(dialog).getByRole("switch", { name: "Feeds" })).not.toBeChecked();
    fireEvent.change(screen.getByRole("textbox", { name: "Ask Gunther" }), { target: { value: "Draft" } });
    press(action);
    if (action === "Search") press("Ask");
    expect(button()).toHaveAttribute("aria-label", expect.stringContaining("Feeds"));
  });

  it("keeps a Home group for follow-ups and resets on New", async () => {
    openHome();
    await waitFor(() => expect(button()).toHaveAttribute("aria-label", expect.stringContaining("Feeds")));
    select(science.name);
    await act(async () => ask("Ask Gunther", question.content));
    await screen.findByText("Answer 1");
    expect(screen.getByRole("button", { name: new RegExp(`^Capabilities:.*${science.name}`) })).toBeVisible();
    await act(async () => ask("Ask a follow-up", "When?"));
    await screen.findByText("Answer 2");
    expect(send()).toHaveLength(2);
    for (const [, payload] of send()) expect(payload).toMatchObject({ feeds: true, feedGroupIds: [science.id] });
    press("New");
    expect(button()).not.toHaveClass("is-on");
  });

  it.each([false, true])("waits for a queued question's feed scope and cancels on edits (edited=%s)", async (edit) => {
    const workspace = deferred<string>();
    const groups = deferred<FeedGroupOut[]>();
    vi.mocked(feedsApi.listGroups).mockReturnValueOnce(groups.promise);
    openHome(workspace.promise);
    ask("Ask Gunther", question.content);
    await act(async () => workspace.resolve(workspaceId));
    expect(send()).toHaveLength(0);
    if (edit) fireEvent.change(screen.getByRole("textbox", { name: "Ask Gunther" }), { target: { value: "Unsaved edit" } });
    await act(async () => groups.resolve([science]));
    if (edit) expect(send()).toHaveLength(0);
    else {
      expect(send()).toHaveLength(1);
      expect(send()[0]![1]).toMatchObject({ feeds: true, content: question.content });
      expect(send()[0]![1]).not.toHaveProperty("feedGroupIds");
    }
  });

  it.each(["follow-up", "retry", "leave"])("waits for the reopened Home thread's scope on %s", async (action) => {
    const initial = render(<Control scope={session.id} />);
    await screen.findByRole("button", { name: /^Capabilities:/ });
    select(science.name);
    initial.unmount();
    refresh(workspaceId);
    const groups = deferred<FeedGroupOut[]>();
    vi.mocked(feedsApi.listGroups).mockReturnValueOnce(groups.promise);
    vi.spyOn(knowledgeApi, "session").mockResolvedValue({ ...session, messages: [failed], messageCount: 1 });
    window.localStorage.setItem(OPEN_HOME_SESSION_KEY, session.id);
    openHome();
    await screen.findByRole("textbox", { name: "Ask a follow-up" });
    if (action === "retry") press("Retry");
    else ask("Ask a follow-up", "When?");
    expect(send()).toHaveLength(0);
    if (action === "leave") press("New");
    await act(async () => groups.resolve([science]));
    if (action === "leave") {
      expect(send()).toHaveLength(0);
      expect(button()).not.toHaveClass("is-on");
    } else {
      expect(send()).toHaveLength(1);
      expect(send()[0]![0]).toBe(session.id);
      expect(send()[0]![1]).toMatchObject({
        content: action === "retry" ? question.content : "When?", feeds: true, feedGroupIds: [science.id],
      });
    }
  });

  it("loads verified workspace feeds alongside Library chats and waits before sending a starter or draft", async () => {
    window.localStorage.setItem("gunther:workspace-id", "stale");
    window.localStorage.setItem(`gunther:ask-draft:${base.id}`, "Draft");
    const chat = { ...session, knowledgeBaseId: base.id };
    const chats = deferred<KnowledgeSession[]>();
    const groups = deferred<FeedGroupOut[]>();
    vi.spyOn(knowledgeApi, "sessions").mockReturnValue(chats.promise);
    vi.spyOn(knowledgeApi, "session").mockResolvedValue(chat);
    vi.spyOn(knowledgeApi, "libraryOverview").mockResolvedValue({
      state: "ready", summary: "Overview", suggestedQuestions: [question.content], error: null,
    });
    vi.mocked(feedsApi.listGroups).mockReturnValueOnce(groups.promise);
    vi.mocked(knowledgeApi.sendMessageStream).mockReturnValueOnce(new Promise(() => {}));
    render(<Library workspaceId={workspaceId} />);
    expect(feedsApi.listSubscriptions).toHaveBeenCalledExactlyOnceWith(workspaceId);
    expect(feedsApi.listGroups).toHaveBeenCalledExactlyOnceWith(workspaceId);
    await act(async () => chats.resolve([chat]));
    const starter = await screen.findByRole("button", { name: question.content });
    const field = screen.getByRole("textbox", { name: "Message Gunther" });
    expect(field).toHaveValue("Draft");
    expect(starter).toBeDisabled();
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
    fireEvent.keyDown(field, { key: "Enter" });
    expect(send()).toHaveLength(0);
    await act(async () => groups.resolve([science]));
    expect(starter).toBeEnabled();
    press("Send message");
    expect(send()[0]![1]).toMatchObject({ content: "Draft", feeds: true });
    expect(send()[0]![4]).toBe(workspaceId);
  });

  it("ignores stored identity when the verified workspace is null and disables archived chat choices", async () => {
    window.localStorage.setItem("gunther:workspace-id", "stale");
    const chat = { ...session, knowledgeBaseId: base.id, messages: [question], messageCount: 1 };
    vi.spyOn(knowledgeApi, "sessions").mockResolvedValue([chat]);
    vi.spyOn(knowledgeApi, "session").mockResolvedValue({ ...chat, archived: true });
    const view = render(<Library workspaceId={null} />);
    await screen.findByText(question.content);
    expect(feedsApi.listSubscriptions).not.toHaveBeenCalled();
    view.rerender(<Library workspaceId={workspaceId} />);
    expect(await screen.findByRole("button", { name: /^Capabilities:/ })).toBeDisabled();
  });

  it.each(["Off", "All feeds", science.name])("uses %s on Library Chat retries without mutating the failed turn", async (choice) => {
    window.localStorage.setItem("gunther:workspace-id", workspaceId);
    const chat = { ...session, knowledgeBaseId: base.id, messages: [failed], messageCount: 1 };
    vi.spyOn(knowledgeApi, "sessions").mockResolvedValue([chat]);
    vi.spyOn(knowledgeApi, "session").mockResolvedValue(chat);
    vi.mocked(knowledgeApi.sendMessageStream).mockReturnValueOnce(new Promise(() => {}));
    render(<Library />);
    await screen.findByText(question.content);
    await waitFor(() => expect(button()).toHaveAttribute("aria-label", expect.stringContaining("Feeds")));
    select(choice);
    press("Retry");
    const [, payload, , , workspace] = send()[0]!;
    expect(payload).toMatchObject({ feeds: choice !== "Off", content: question.content });
    if (choice === science.name) expect(payload.feedGroupIds).toEqual([science.id]);
    else expect(payload).not.toHaveProperty("feedGroupIds");
    if (choice !== "Off") expect(workspace).toBe(workspaceId);
    expect(failed.context.askFailure?.options.feedGroupIds).toEqual(["previous"]);
  });
});
