import type { ConversationTurn, KeyResultJob, KnowledgeSession, SessionMessage, ToolApprovalOut, ToolRuntimeStatusOut } from "@gunther/contracts";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AnswerStoppedError, ServiceUnavailableError, knowledgeApi, type AnswerEvent } from "../api";
import { forgetAskSkills } from "../components/search/skills";
import { readApprovalMode, WEB_PREFERENCE_KEY } from "../models/askModel";
import { persistentStorage } from "../persistentStorage";
import { makeBase, makeSource } from "../test/fixtures";
import { toolsApi } from "../toolsApi";
import { EvidencePane } from "./EvidencePane";
import { HomePage } from "./HomePage";
import { KnowledgeBaseWorkspace } from "./KnowledgeBaseWorkspace";
import { Composer, ConversationMessage, SessionWorkspace } from "./SessionWorkspace";
import { useLibraryChats } from "./useLibraryChats";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); window.localStorage.clear(); });

const renderComposer = (ready: boolean) => {
  const onChange = vi.fn();
  const onSend = vi.fn();
  render(
    <Composer
      value="What does this source support?"
      sending={false}
      sourceCount={0}
      onChange={onChange}
      onSend={onSend}
      onStop={vi.fn()}
      onSources={vi.fn()}
      readOnly={false}
      ready={ready}
    />,
  );
  return { onChange, onSend };
};

const capTrigger = () => screen.getByRole("button", { name: /^Capabilities:/ });
const openCap = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.click(capTrigger());
  return screen.getByRole("dialog", { name: "Capabilities and permissions" });
};

describe("Session composer durability boundary", () => {
  it("does not accept a question until its durable session is ready", async () => {
    const user = userEvent.setup();
    const { onSend } = renderComposer(false);

    expect(screen.getByRole("textbox", { name: "Message Gunther" })).toBeDisabled();
    expect(screen.getByText("Preparing a durable conversation before accepting questions…")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Send message" }));
    expect(onSend).not.toHaveBeenCalled();
  });

  it("enables sending after the durable session is ready", async () => {
    const user = userEvent.setup();
    const { onSend } = renderComposer(true);

    expect(screen.getByRole("textbox", { name: "Message Gunther" })).toBeEnabled();
    expect(document.querySelector(".composer-note")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Send message" }));
    expect(onSend).toHaveBeenCalledOnce();
  });

  it("has a Web switch that reflects whether web search is set up", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const { rerender } = render(
      <Composer value="" sending={false} sourceCount={0} onChange={vi.fn()} onSend={vi.fn()} onStop={vi.fn()} onSources={vi.fn()} readOnly={false} ready web={{ available: false, enabled: false, onChange }} />,
    );
    const dialog = await openCap(user);
    const webSwitch = within(dialog).getByRole("switch", { name: "Web search" });
    expect(webSwitch).toBeDisabled();
    expect(within(dialog).getByText(/Settings → Search/)).toBeVisible();
    rerender(
      <Composer value="" sending={false} sourceCount={0} onChange={vi.fn()} onSend={vi.fn()} onStop={vi.fn()} onSources={vi.fn()} readOnly={false} ready web={{ available: true, enabled: false, onChange }} />,
    );
    await user.click(within(dialog).getByRole("switch", { name: "Web search" }));
    expect(onChange).toHaveBeenCalledWith(true);
  });
});


const answer: SessionMessage = {
  id: "msg_1",
  sessionId: "ses_1",
  role: "assistant",
  content: "CD3D marks T cells. [1]",
  citations: [{ id: "cit_1", sourceId: "src_1", sourceTitle: "Marker paper", assertionId: null, quote: "CD3D is a T-cell marker.", locator: "p. 2", status: "verified", confidence: 0.9, ref: 1 }],
  context: { sourcesConsidered: 1, assertionsConsidered: 1, verifiedAssertions: 1, retrievalMode: "all", responderMode: "model" },
  createdAt: "2026-10-01T08:00:00.000Z",
};

const sessionWithAnswer = (knowledgeBaseId: string): KnowledgeSession => ({
  id: answer.sessionId, knowledgeBaseId, title: "Markers", summary: "", focusChapterId: null,
  selectedSourceIds: [], pinned: false, archived: false, parentSessionId: null, branchedFromMessageId: null,
  messageCount: 1, createdAt: answer.createdAt, updatedAt: answer.createdAt,
  brief: { goal: "", constraints: [], settled: [], open: [], edited: [], error: null },
  messages: [answer],
});

it("marks numbered evidence by pool ref and uses the display position for older citations", () => {
  const citation = answer.citations[0]!;
  const selected: SessionMessage = {
    ...answer, citations: [
      { ...citation, ref: 9 },
      { ...citation, id: "computed", ref: 1, kind: "run", runId: "run" },
      { ...citation, id: "legacy", ref: null },
    ],
    context: { ...answer.context, coverage: {
      status: "complete", considered: 3, checked: 3, unchecked: 0,
      claims: [
        { id: "passage", n: 1, text: "Disputed finding", refs: [9], verdict: "disputed", reason: "" },
        { id: "total", n: 2, text: "Computed sum", refs: [1], verdict: "supported", computed: true, reason: "" },
        { id: "old", n: 3, text: "Older finding", refs: [3], verdict: "partly", reason: "" },
      ],
    } },
  };
  render(<EvidencePane session={sessionWithAnswer("library")} selected={selected} chatVisible
    sources={[]} selectedSourceIds={[]} allSelected webEnabled={false} detail={null}
    onFocusSources={vi.fn()} onSourceCount={vi.fn()} onOpen={vi.fn()} onStep={vi.fn()}
    onBack={vi.fn()} onOpenSource={vi.fn()} />);
  const cited = within(screen.getByRole("region", { name: "Cited sources" }));
  const [passage, run, legacy] = cited.getAllByRole("article");
  expect(passage).toHaveTextContent("[1]");
  expect(passage).toHaveTextContent("Disputed");
  expect(run).toHaveTextContent("[2]");
  expect(run).toHaveTextContent("1 matching claim");
  expect(legacy).toHaveTextContent("Partly supported");
});

function WorkspaceHarness({ base, inspect = false }: { base: ReturnType<typeof makeBase>; inspect?: boolean }) {
  const chats = useLibraryChats(base.id, () => {}, () => {});
  return <>
    <SessionWorkspace base={base} chats={chats} onNotify={() => {}} onInspectSources={() => {}} onInspectCitation={() => {}} />
    {inspect && <output data-testid="active-session">{JSON.stringify(chats.activeSession)}</output>}
  </>;
}

function renderWorkspace(base: ReturnType<typeof makeBase>, reactStrictMode = false, inspect = false) {
  vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
  return render(<WorkspaceHarness base={base} inspect={inspect} />, { reactStrictMode });
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

describe("Library Chat actions", () => {
  const base = makeBase({ id: "chat-actions" });
  const first = sessionWithAnswer(base.id);
  const second = { ...first, id: "second", title: "Reading notes", messageCount: 0, messages: [] };
  const runtime: ToolRuntimeStatusOut = {
    available: true, runnerAvailable: true, starterReady: true, containmentOk: true, containmentMode: "landlock+seccomp",
    runnerPath: null, uvPath: null, pythonPath: null, runtimeDir: "", starterPackages: [], detail: "", diskBytes: 0,
  };
  const approval: ToolApprovalOut = {
    id: "permission", sessionId: first.id, knowledgeBaseId: base.id, runId: "run", kind: "web_url",
    status: "pending", title: "Review URL", summary: "", payload: { url: "https://example.org" },
    payloadDigest: "exact-digest", batchId: null, createdAt: answer.createdAt, resolvedAt: null,
  };
  const original: SessionMessage = { ...answer, id: "question", role: "user", content: "Analyze this data", citations: [] };
  const withCard = (card: ToolApprovalOut): KnowledgeSession => ({
    ...first, messageCount: 2, messages: [original, {
      ...answer, content: "Awaiting approval", citations: [],
      context: { ...answer.context, pendingApproval: { ...card } },
    }],
  });

  beforeEach(() => {
    const saved = new Map([first, second].map((chat) => [chat.id, chat]));
    vi.spyOn(knowledgeApi, "sessions").mockImplementation(async (_id, includeArchived) =>
      [...saved.values()].filter((chat) => includeArchived || !chat.archived));
    vi.spyOn(knowledgeApi, "session").mockImplementation(async (id) => saved.get(id)!);
    vi.spyOn(knowledgeApi, "updateSession").mockImplementation(async (id, patch) => {
      const chat = saved.get(id)!;
      const updated = { ...chat, title: patch.title ?? chat.title, pinned: patch.pinned ?? chat.pinned, archived: patch.archived ?? chat.archived };
      saved.set(id, updated);
      return updated;
    });
    vi.spyOn(knowledgeApi, "followAnswer").mockResolvedValue(null);
    vi.spyOn(knowledgeApi, "modelMenu").mockResolvedValue({ models: [], default: null, efforts: [] });
    vi.spyOn(toolsApi, "getRuntime").mockResolvedValue(runtime);
    vi.spyOn(toolsApi, "listFolders").mockResolvedValue([]);
    vi.spyOn(toolsApi, "listMcpServers").mockResolvedValue([]);
    vi.spyOn(toolsApi, "listApprovals").mockResolvedValue([approval]);
    vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));
  });

  it("keeps Tools off if the containment check failed and points to settings", async () => {
    const user = userEvent.setup();
    vi.mocked(toolsApi.getRuntime).mockResolvedValue({ ...runtime, containmentOk: false });
    renderWorkspace(base);
    const dialog = await openCap(user);
    const tools = within(dialog).getByRole("switch", { name: "Tools & Python" });
    await waitFor(() => expect(within(dialog).getByText(/containment/i)).toBeVisible());
    expect(within(dialog).getByRole("button", { name: "Settings → Tools" })).toBeVisible();
    expect(tools).toBeDisabled();
    expect(tools).not.toBeChecked();
    vi.mocked(toolsApi.getRuntime).mockResolvedValue(runtime);
    act(() => { window.dispatchEvent(new CustomEvent("gunther:tools-runtime-updated")); });
    await waitFor(() => expect(tools).toBeEnabled());
    vi.mocked(toolsApi.getRuntime).mockResolvedValue({ ...runtime, starterReady: false });
    act(() => { window.dispatchEvent(new CustomEvent("gunther:tools-runtime-updated")); });
    await waitFor(() => expect(within(dialog).getByText(/starter pack/i)).toBeVisible());
    expect(tools).toBeDisabled();
  });

  it("sends only the selected grants with Web and remembers them only in their chat", async () => {
    const user = userEvent.setup();
    vi.spyOn(knowledgeApi, "health").mockResolvedValue({
      status: "ok", extractionMode: "local", webSearchMode: "tavily", transcriptionMode: "not_configured",
      transcriptionProvider: "none", transcriptionModel: "", summaryMode: "off",
    });
    vi.spyOn(knowledgeApi, "workspaceBootstrap").mockResolvedValue({
      workspaceId: "local", workspaceName: "Local", authKind: "sidecar", capabilities: [], deviceId: null,
      protocolVersion: 1, minimumProtocolVersion: 1, scopes: [],
    });
    vi.mocked(toolsApi.listFolders).mockResolvedValue([{ id: "folder", alias: "Samples", rootPath: "/files", createdAt: answer.createdAt }]);
    const server = { name: "Data", id: "server", enabled: true, transport: "http" as const,
      pinnedSchemaDigest: null, lastCheckedAt: null, createdAt: answer.createdAt };
    vi.mocked(toolsApi.listMcpServers).mockResolvedValue([server, { ...server, id: "other", name: "Other", enabled: false }]);
    const send = vi.spyOn(knowledgeApi, "sendMessageStream").mockResolvedValue({
      session: first, userMessage: original, assistantMessage: { ...answer, id: "new" },
    });
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(first.brief!);
    renderWorkspace(base);
    const dialog = await openCap(user);
    const tools = within(dialog).getByRole("switch", { name: "Tools & Python" });
    await waitFor(() => expect(tools).toBeEnabled());
    expect(tools).not.toBeChecked();
    await user.click(within(dialog).getByRole("switch", { name: "Web search" }));
    await user.click(tools);
    expect(tools).toBeChecked();
    expect(document.querySelector(".composer-note")).toBeNull();
    expect(within(dialog).queryByText("Other")).toBeNull();
    await user.click(await within(dialog).findByRole("checkbox", { name: /Samples/ }));
    await user.click(within(dialog).getByRole("checkbox", { name: /Data/ }));
    await user.keyboard("{Escape}");
    await user.type(screen.getByRole("textbox", { name: "Message Gunther" }), "Analyze{Enter}");
    await waitFor(() => expect(send).toHaveBeenCalledWith(first.id, expect.objectContaining({
      useTools: true, web: true, attachedFolderIds: ["folder"], enabledMcpServerIds: ["server"], approvalMode: "ask",
    }), expect.any(Function), expect.any(AbortSignal), "local"));
    expect(capTrigger()).toHaveAttribute("aria-label", expect.stringContaining("Tools (2 grants)"));
    const open = async (session: KnowledgeSession) => {
      act(() => { window.dispatchEvent(new CustomEvent("gunther:open-session", {
        detail: { libraryId: base.id, sessionId: session.id },
      })); });
      await screen.findByText(session.title);
    };
    await open(second);
    expect(capTrigger()).toHaveAttribute("aria-label", expect.not.stringContaining("Tools"));
    await open(first);
    expect(capTrigger()).toHaveAttribute("aria-label", expect.stringContaining("Tools (2 grants)"));
  });

  it("shows both grants for an explicit Home skill, resets after send and separates run matches from verified sources", async () => {
    const user = userEvent.setup();
    const session = { ...first, knowledgeBaseId: "@home", messages: [], messageCount: 0 };
    vi.mocked(knowledgeApi.modelMenu).mockResolvedValue({
      models: [{ ref: "analysis", label: "Analysis", display: "Analysis", provider: "Provider", vision: false, levels: [] }],
      default: { model: "analysis", effort: "high" }, efforts: [],
    });
    vi.spyOn(knowledgeApi, "homeSummary").mockResolvedValue({
      workspaceId: "local", asOf: answer.createdAt, chats: [], outputs: [], captures: [], keyResults: [], issues: [],
      feedsSubscribed: 0, feedsUnread: 0,
      inbox: { unfiled: 0, needsReview: 0, total: 0, latestTitle: null },
    });
    vi.spyOn(knowledgeApi, "health").mockResolvedValue({
      status: "ok", extractionMode: "local", webSearchMode: "tavily", transcriptionMode: "not_configured",
      transcriptionProvider: "none", transcriptionModel: "", summaryMode: "off",
    });
    vi.spyOn(knowledgeApi, "createSession").mockResolvedValue(session);
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(first.brief!);
    vi.spyOn(knowledgeApi, "askSkills").mockResolvedValue([{ command: "ingest", title: "Ingest", description: "", budgets: [] }]);
    const send = vi.spyOn(knowledgeApi, "sendMessageStream").mockResolvedValue({
      session, userMessage: original, assistantMessage: {
        ...answer, content: "Computed result [1].", citations: [{ ...answer.citations[0]!, kind: "run", runId: "run" }],
        context: { ...answer.context, coverage: {
          status: "complete", considered: 1, checked: 1, unchecked: 0,
          claims: [{ id: "c", n: 1, text: "Computed result", verdict: "supported", refs: [1], reason: "" }],
        } },
      },
    });
    forgetAskSkills();
    try {
      render(<HomePage bases={[base]} inboxCount={0} resolveWorkspaceId={async () => "local"} onCapture={vi.fn()}
        onOpenBase={vi.fn()} onOpenNote={vi.fn()} onCreateBase={vi.fn()} onOpenInbox={vi.fn()} onNotify={vi.fn()} />);
      await waitFor(() => expect(toolsApi.getRuntime).toHaveBeenCalled());
      expect(screen.queryByRole("button", { name: /^Capabilities:/ })).toBeNull();
      await user.type(screen.getByRole("textbox", { name: "Search your workspace" }), "/ingest");
      await user.click(await screen.findByRole("option", { name: "Ingest, /ingest" }));
      await waitFor(() => expect(capTrigger()).toHaveAttribute("aria-label", expect.stringContaining("Web search, Tools")));
      expect(screen.getByRole("textbox", { name: "Ask Gunther" }))
        .not.toHaveAccessibleDescription(/file names and tool output|offline sandbox|may send a search query/);
      const dialog = await openCap(user);
      expect(within(dialog).getByRole("switch", { name: "Tools & Python" })).toBeChecked();
      expect(within(dialog).getByRole("switch", { name: "Web search" })).toBeChecked();
      expect(within(dialog).getByText(/Offline Python sandbox, files & library actions/)).toBeVisible();
      expect(within(dialog).getByText(/queries leave workspace/)).toBeVisible();
      await user.keyboard("{Escape}");
      await user.type(screen.getByRole("textbox", { name: "Ask Gunther" }), "Analyze this data{Enter}");
      const checks = await screen.findByRole("button", { name: /Evidence & checks/ });
      expect(checks).not.toHaveTextContent("verified");
      expect(checks).toHaveTextContent("1 run");
      expect(checks).not.toHaveTextContent("1 source");
      expect(send).toHaveBeenCalledExactlyOnceWith(session.id, expect.objectContaining({
        skill: "ingest", web: true, useTools: true, expectedKnowledgeBaseId: "@home",
      }), expect.any(Function), expect.any(AbortSignal), "local");
      expect(capTrigger()).toHaveAttribute("aria-label", expect.not.stringContaining("Web search"));
      expect(capTrigger()).toHaveAttribute("aria-label", expect.not.stringContaining("Tools"));
    } finally {
      forgetAskSkills();
    }
  });

  it("explains the rebuilt context and sends a repair for the flagged answer in the current scope", async () => {
    const user = userEvent.setup();
    const flagged: SessionMessage = {
      ...answer, context: {
        ...answer.context, rebuiltNotice: "Context rebuilt without the removed attachment.",
        checklistFailures: [{ item: "Compare both groups", why: "One group was omitted." }],
        coverage: {
          status: "complete", considered: 4, checked: 4, unchecked: 0,
          claims: ["not", "partly", "unsourced", "supported"].map((verdict, n) => ({
            id: String(n), n, text: "Claim " + n, refs: [], verdict, reason: "",
          })),
        },
      },
    };
    const saved = { ...first, messages: [original, flagged], messageCount: 2 };
    vi.mocked(knowledgeApi.session).mockResolvedValue(saved);
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(first.brief!);
    const result = deferred<ConversationTurn>();
    const send = vi.spyOn(knowledgeApi, "sendMessageStream").mockReturnValue(result.promise);
    renderWorkspace(base);
    const fix = await screen.findByRole("button", { name: "Fix them" });
    expect(screen.getByText("Context rebuilt without the removed attachment.")).toBeVisible();
    expect(screen.getByText("3 claims unsupported")).toBeVisible();
    await user.click(screen.getByText("1 checklist item unmet"));
    expect(screen.getByText("Compare both groups")).toBeVisible();
    expect(screen.getByText("One group was omitted.")).toBeVisible();
    await user.click(fix);
    expect(send).toHaveBeenCalledExactlyOnceWith(first.id, expect.objectContaining({
      content: "Verify and fix", fixMessageId: flagged.id, selectedSourceIds: [], useTools: false,
    }), expect.any(Function), expect.any(AbortSignal));
    expect(screen.queryByRole("button", { name: "Fix them" })).toBeNull();
    await act(async () => result.resolve({
      session: saved, userMessage: { ...original, id: "repair" },
      assistantMessage: { ...answer, id: "repaired", content: "Rechecked both groups." },
    }));
    expect(await screen.findByText("Rechecked both groups.")).toBeVisible();
  });

  it("resumes a web-only search with just the checked, edited queries", async () => {
    const search: ToolApprovalOut = {
      ...approval, kind: "web_search", title: "Review searches",
      payload: { provider: "Search", options: { depth: "basic" }, queries: ["first query", "second query"] },
    };
    const paused = withCard(search);
    vi.mocked(knowledgeApi.session).mockResolvedValue(paused);
    vi.mocked(toolsApi.listApprovals).mockResolvedValue([search]);
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(first.brief!);
    vi.spyOn(knowledgeApi, "workspaceBootstrap").mockResolvedValue({
      workspaceId: "local", workspaceName: "Local", authKind: "sidecar", capabilities: [], deviceId: null,
      protocolVersion: 1, minimumProtocolVersion: 1, scopes: [],
    });
    const decide = vi.spyOn(toolsApi, "decideApproval").mockResolvedValue({
      ...search, status: "approved", payloadDigest: "edited-digest",
      payload: { ...search.payload, queries: ["public data"] },
    });
    const resume = vi.spyOn(toolsApi, "resumeApprovalStream").mockResolvedValue({
      session: paused, userMessage: original, assistantMessage: { ...answer, content: "Search finished." },
    });
    renderWorkspace(base);
    const user = userEvent.setup();
    const query = await screen.findByRole("textbox", { name: "Query 1" });
    expect(capTrigger()).toHaveAttribute("aria-label", expect.not.stringContaining("Tools"));
    await user.clear(query);
    await user.type(query, "  public data  ");
    await user.click(screen.getByRole("checkbox", { name: "Include query 2" }));
    await user.click(screen.getByRole("button", { name: "Search & continue" }));
    expect(await screen.findByText("Search finished.")).toBeVisible();
    expect(decide).toHaveBeenCalledExactlyOnceWith(search.id, "approve", search.payloadDigest, ["public data"]);
    expect(resume).toHaveBeenCalledExactlyOnceWith(first.id, search.id, expect.any(Function), expect.any(AbortSignal));
    expect(screen.queryByText("Awaiting approval")).toBeNull();
  });

  it("switches to Auto from the approval card and sends approvalMode auto while hiding approval-only body duplicates", async () => {
    const search: ToolApprovalOut = {
      ...approval, kind: "web_search", title: "Review searches",
      payload: { provider: "Search", options: { depth: "basic" }, queries: ["site counts"] },
    };
    const paused: KnowledgeSession = {
      ...first,
      messages: [
        original,
        {
          ...answer,
          content: "Allow these web searches?",
          context: { ...answer.context, pendingApproval: { ...search }, approvalOnly: true },
        },
      ],
      messageCount: 2,
    };
    vi.mocked(knowledgeApi.session).mockResolvedValue(paused);
    vi.mocked(toolsApi.listApprovals).mockResolvedValue([search]);
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(first.brief!);
    vi.spyOn(knowledgeApi, "workspaceBootstrap").mockResolvedValue({
      workspaceId: "local", workspaceName: "Local", authKind: "sidecar", capabilities: [], deviceId: null,
      protocolVersion: 1, minimumProtocolVersion: 1, scopes: [],
    });
    const decide = vi.spyOn(toolsApi, "decideApproval").mockResolvedValue({
      ...search, status: "approved", payloadDigest: search.payloadDigest,
    });
    const resume = vi.spyOn(toolsApi, "resumeApprovalStream").mockResolvedValue({
      session: paused, userMessage: original, assistantMessage: { ...answer, content: "Search finished." },
    });
    const send = vi.spyOn(knowledgeApi, "sendMessageStream").mockResolvedValue({
      session: paused, userMessage: original, assistantMessage: { ...answer, id: "auto-turn" },
    });
    renderWorkspace(base);
    const user = userEvent.setup();
    expect(await screen.findByRole("button", { name: "Search & switch to Auto" })).toBeVisible();
    expect(screen.queryByText("Allow these web searches?")).not.toBeInTheDocument();
    expect(screen.queryByText("Not from your sources")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Search & switch to Auto" }));
    expect(await screen.findByText("Search finished.")).toBeVisible();
    expect(decide).toHaveBeenCalledExactlyOnceWith(search.id, "approve", search.payloadDigest, ["site counts"], true);
    expect(resume).toHaveBeenCalledExactlyOnceWith(first.id, search.id, expect.any(Function), expect.any(AbortSignal));
    const autoPill = screen.getByRole("button", { name: "Auto-approve on; click to switch to Ask first" });
    expect(autoPill).toBeVisible();
    await user.type(screen.getByRole("textbox", { name: "Message Gunther" }), "Next question{Enter}");
    await waitFor(() => expect(send).toHaveBeenCalledWith(first.id, expect.objectContaining({
      approvalMode: "auto",
    }), expect.any(Function), expect.any(AbortSignal), "local"));
    await user.click(autoPill);
    expect(screen.queryByRole("button", { name: "Auto-approve on; click to switch to Ask first" })).not.toBeInTheDocument();
  });

  it("does not persist Auto when Search & switch to Auto fails", async () => {
    const search: ToolApprovalOut = {
      ...approval, kind: "web_search", title: "Review searches",
      payload: { provider: "Search", options: { depth: "basic" }, queries: ["site counts"] },
    };
    const paused: KnowledgeSession = {
      ...first,
      messages: [
        original,
        {
          ...answer,
          content: "Allow these web searches?",
          context: { ...answer.context, pendingApproval: { ...search }, approvalOnly: true },
        },
      ],
      messageCount: 2,
    };
    vi.mocked(knowledgeApi.session).mockResolvedValue(paused);
    vi.mocked(toolsApi.listApprovals).mockResolvedValue([search]);
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(first.brief!);
    const decide = vi.spyOn(toolsApi, "decideApproval").mockRejectedValue(new Error("The approval changed. Reopen this chat to review it."));
    const resume = vi.spyOn(toolsApi, "resumeApprovalStream");
    const send = vi.spyOn(knowledgeApi, "sendMessageStream").mockResolvedValue({
      session: paused, userMessage: original, assistantMessage: { ...answer, id: "ask-turn" },
    });
    renderWorkspace(base);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Search & switch to Auto" }));
    await waitFor(() => expect(decide).toHaveBeenCalledExactlyOnceWith(search.id, "approve", search.payloadDigest, ["site counts"], true));
    expect(resume).not.toHaveBeenCalled();
    expect(readApprovalMode()).toBe("ask");
    expect(screen.queryByRole("button", { name: "Auto-approve on; click to switch to Ask first" })).not.toBeInTheDocument();
    await user.type(screen.getByRole("textbox", { name: "Message Gunther" }), "Next question{Enter}");
    await waitFor(() => expect(send).toHaveBeenCalledWith(first.id, expect.objectContaining({
      approvalMode: "ask",
    }), expect.any(Function), expect.any(AbortSignal)));
  });

  it("overrides stale Web retry options with the current Web switch state and sends workspaceId in Auto mode", async () => {
    const failed: SessionMessage = {
      ...answer,
      content: "Interrupted.",
      context: {
        ...answer.context,
        interrupted: "failed",
        askFailure: { hasTrace: false, needsModel: false, options: { web: true, approvalMode: "ask" } },
      },
    };
    const saved = { ...first, messages: [original, failed], messageCount: 2 };
    vi.mocked(knowledgeApi.session).mockResolvedValue(saved);
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(first.brief!);
    vi.spyOn(knowledgeApi, "health").mockResolvedValue({
      status: "ok", extractionMode: "local", webSearchMode: "tavily", transcriptionMode: "not_configured",
      transcriptionProvider: "none", transcriptionModel: "", summaryMode: "off",
    });
    vi.spyOn(knowledgeApi, "workspaceBootstrap").mockResolvedValue({
      workspaceId: "local", workspaceName: "Local", authKind: "sidecar", capabilities: [], deviceId: null,
      protocolVersion: 1, minimumProtocolVersion: 1, scopes: [],
    });
    const send = vi.spyOn(knowledgeApi, "sendMessageStream").mockResolvedValue({
      session: saved, userMessage: original, assistantMessage: { ...answer, id: "retried", content: "Retried cleanly." },
    });
    const user = userEvent.setup();
    persistentStorage.setItem(WEB_PREFERENCE_KEY, "on");
    renderWorkspace(base);
    const dialog = await openCap(user);
    const webSwitch = within(dialog).getByRole("switch", { name: "Web search" });
    await waitFor(() => expect(webSwitch).toBeChecked());
    await user.click(webSwitch);
    expect(webSwitch).not.toBeChecked();
    await user.click(within(dialog).getByRole("radio", { name: "Auto" }));
    await user.keyboard("{Escape}");
    await user.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(send).toHaveBeenCalledWith(first.id, expect.objectContaining({
      web: false, approvalMode: "auto",
    }), expect.any(Function), expect.any(AbortSignal), "local"));
  });

  it.each(["approved", "rejected"] as const)("continues an already %s turn after reopening", async (status) => {
    const saved = withCard({ ...approval, kind: "web_search", status,
      payload: { queries: ["reviewed"] }, payloadDigest: "reviewed-digest" });
    vi.mocked(knowledgeApi.session).mockResolvedValue(saved);
    vi.mocked(toolsApi.listApprovals).mockResolvedValue([]);
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(first.brief!);
    const decide = vi.spyOn(toolsApi, "decideApproval");
    const resume = vi.spyOn(toolsApi, "resumeApprovalStream").mockResolvedValue({
      session: saved, userMessage: original, assistantMessage: { ...answer, content: "Review complete." },
    });
    renderWorkspace(base);
    const next = await screen.findByRole("button", { name: "Continue" });
    expect(resume).not.toHaveBeenCalled();
    await userEvent.click(next);
    expect(await screen.findByText("Review complete.")).toBeVisible();
    expect(decide).not.toHaveBeenCalled();
    expect(resume).toHaveBeenCalledExactlyOnceWith(first.id, approval.id, expect.any(Function), expect.any(AbortSignal));
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
  });

  it("keeps reviewed edits available after validation fails and checks the receipt before resuming", async () => {
    const search: ToolApprovalOut = {
      ...approval, kind: "web_search", payload: {
        provider: "Public search", options: { depth: "basic" }, queries: ["original"],
      },
    };
    vi.mocked(knowledgeApi.session).mockResolvedValue(withCard(search));
    vi.mocked(toolsApi.listApprovals).mockResolvedValue([search]);
    const decide = vi.spyOn(toolsApi, "decideApproval")
      .mockRejectedValueOnce(new Error("The search query needs editing."))
      .mockResolvedValueOnce({
        ...search, status: "approved", payloadDigest: "changed",
        payload: { ...search.payload, queries: ["edited again"], options: { depth: "advanced" } },
      });
    const resume = vi.spyOn(toolsApi, "resumeApprovalStream");
    renderWorkspace(base);
    const user = userEvent.setup();
    const input = await screen.findByRole("textbox", { name: "Query 1" });
    const send = screen.getByRole("button", { name: "Search & continue" });
    await user.clear(input);
    await user.type(input, "edited");
    await user.click(send);
    await waitFor(() => expect(send).toBeEnabled());
    expect(input).toHaveValue("edited");
    await user.type(input, " again");
    await user.click(send);
    await waitFor(() => expect(send).toBeEnabled());
    expect(decide).toHaveBeenLastCalledWith(search.id, "approve", search.payloadDigest, ["edited again"]);
    expect(resume).not.toHaveBeenCalled();
  });

  it("approves once and streams the continuation into the existing message pair", async () => {
    const paused = withCard(approval);
    vi.mocked(knowledgeApi.session).mockResolvedValue(paused);
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(first.brief!);
    const decide = vi.spyOn(toolsApi, "decideApproval").mockResolvedValue({ ...approval, status: "approved" });
    const result = deferred<ConversationTurn>();
    const resume = vi.spyOn(toolsApi, "resumeApprovalStream").mockImplementation((_session, _approval, hear) => {
      hear({ type: "text", text: "Continuing" });
      return result.promise;
    });
    renderWorkspace(base, false, true);
    await userEvent.setup().click(await screen.findByRole("button", { name: "Fetch & continue" }));
    expect(decide).toHaveBeenCalledExactlyOnceWith(approval.id, "approve", approval.payloadDigest);
    expect(resume).toHaveBeenCalledExactlyOnceWith(first.id, approval.id, expect.any(Function), expect.any(AbortSignal));
    expect(await screen.findByText("Continuing")).toBeVisible();
    const file = { runId: "run", name: "data.csv", sizeBytes: 8, mediaType: "text/csv", sha256: "hash", preview: null, downloadUrl: "" };
    await act(async () => result.resolve({ session: paused, userMessage: original, assistantMessage: {
      ...answer, content: "Finished", context: { ...answer.context, deliverables: [file] },
    } }));
    expect(await screen.findByText("data.csv")).toBeVisible();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
    expect(JSON.parse(screen.getByTestId("active-session").textContent!).messages.map((item: SessionMessage) => item.content))
      .toEqual([original.content, "Finished"]);
  });

  it("resumes a skipped action so the writer can finish the saved answer", async () => {
    const paused = withCard(approval);
    vi.mocked(knowledgeApi.session).mockResolvedValue(paused);
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(first.brief!);
    const decide = vi.spyOn(toolsApi, "decideApproval").mockResolvedValue({ ...approval, status: "rejected" });
    const resume = vi.spyOn(toolsApi, "resumeApprovalStream").mockResolvedValue({
      session: paused, userMessage: original, assistantMessage: { ...answer, content: "Finished without fetching." },
    });
    renderWorkspace(base);
    await userEvent.setup().click(await screen.findByRole("button", { name: "Skip" }));
    expect(decide).toHaveBeenCalledExactlyOnceWith(approval.id, "reject", approval.payloadDigest);
    expect(resume).toHaveBeenCalledExactlyOnceWith(first.id, approval.id, expect.any(Function), expect.any(AbortSignal));
    expect(await screen.findByText("Finished without fetching.")).toBeVisible();
    expect(screen.queryByText("Awaiting approval")).toBeNull();
  });

  it("offers Stop while approved work resumes in the same session", async () => {
    const paused = withCard(approval);
    vi.mocked(knowledgeApi.session).mockResolvedValue(paused);
    vi.spyOn(toolsApi, "decideApproval").mockResolvedValue({ ...approval, status: "consumed" });
    const result = deferred<ConversationTurn>();
    vi.spyOn(toolsApi, "resumeApprovalStream").mockReturnValue(result.promise);
    const stop = vi.spyOn(knowledgeApi, "stopAnswer").mockResolvedValue(undefined);
    renderWorkspace(base);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Fetch & continue" }));
    await user.click(await screen.findByRole("button", { name: "Stop waiting for response" }));
    expect(stop).toHaveBeenCalledExactlyOnceWith(first.id);
    await act(async () => { result.reject(new AnswerStoppedError()); });
    expect(screen.getByRole("button", { name: "Send message" })).toBeVisible();
  });

  it.each(["approved", "consumed", "rejected"] as const)("preserves a saved %s batch when the pending list is empty", async (status) => {
    const saved = withCard({ ...approval, kind: "save_library", batchId: "saved", status });
    vi.mocked(knowledgeApi.session).mockResolvedValue(saved);
    vi.mocked(toolsApi.listApprovals).mockResolvedValue([]);
    renderWorkspace(base);
    expect(await screen.findByText(status === "rejected" ? "Rejected" : "Saved to library")).toBeVisible();
    expect(Boolean(screen.queryByRole("button", { name: "Undo" }))).toBe(status !== "rejected");
    expect(screen.queryByRole("button", { name: "Apply" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
  });

  it("does not offer a copied or already decided approval when reopening a chat", async () => {
    const stale = withCard(approval);
    const copied = withCard({ ...approval, id: "copied", sessionId: second.id, title: "Original session" });
    vi.mocked(knowledgeApi.session).mockResolvedValue({
      ...stale, messages: [...stale.messages, { ...copied.messages[1]!, id: "copy" }],
    });
    vi.mocked(toolsApi.listApprovals).mockResolvedValue([]);
    renderWorkspace(base);
    await waitFor(() => expect(toolsApi.listApprovals).toHaveBeenCalledWith(first.id));
    await waitFor(() => expect(screen.queryByText(approval.title)).toBeNull());
    expect(screen.queryByText("Original session")).toBeNull();
  });

  it("counts a run once and restores focus after dismissing an uncited file's receipt", async () => {
    const run = { ...answer.citations[0]!, id: "computed", kind: "run" as const, sourceId: "", runId: "compute" };
    const file = { runId: "export", name: "output.csv", sizeBytes: 12, preview: null };
    vi.mocked(knowledgeApi.session).mockResolvedValue({ ...first, messages: [{
      ...answer, citations: [...answer.citations, run, { ...run, id: "another" }],
      context: { ...answer.context, deliverables: [file] },
    }] });
    const load = vi.spyOn(toolsApi, "getRun").mockRejectedValue(new Error("Unavailable"));
    const user = userEvent.setup();
    renderWorkspace(base);
    expect(await screen.findByRole("button", { name: "1 source · 1 run" })).toBeVisible();
    const inspect = screen.getByRole("button", { name: "Inspect run" });
    await user.click(inspect);
    expect(load).toHaveBeenCalledWith("export");
    expect(screen.getByRole("button", { name: "Close receipt" })).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("button", { name: "Close receipt" })).toBeNull();
    expect(inspect).toHaveFocus();
  });

  it("refreshes library sources on batch approval and Undo, without replaying a stale card", async () => {
    const user = userEvent.setup();
    const card: ToolApprovalOut = { ...approval, kind: "save_library", title: "Save report", payload: {}, batchId: "batch" };
    vi.mocked(knowledgeApi.session).mockResolvedValue(withCard(card));
    vi.spyOn(toolsApi, "decideApproval").mockResolvedValue({ ...card, status: "approved" });
    const undo = vi.spyOn(toolsApi, "undoBatch").mockResolvedValue({ undonePlacements: 0, undoneSources: 1 });
    const refresh = vi.fn();
    window.addEventListener("gunther:sources-updated", refresh);
    try {
      renderWorkspace(base);
      await user.click(await screen.findByRole("button", { name: "Apply" }));
      expect(await screen.findByText("Saved to library")).toBeVisible();
      await user.click(screen.getByRole("button", { name: "Undo" }));
      expect(undo).toHaveBeenCalledExactlyOnceWith("batch");
      expect(await screen.findByText("Undone")).toBeVisible();
      expect(refresh).toHaveBeenCalledTimes(2);
      expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
    } finally {
      window.removeEventListener("gunther:sources-updated", refresh);
    }
  });

  it.each([
    { isComposing: true, keyCode: 13 },
    { isComposing: false, keyCode: 229 },
    { isComposing: false, keyCode: 13 },
  ])("commits Chinese text without sending on IME Enter (composing=$isComposing, code=$keyCode)", async (key) => {
    const content = "请解释这个观点";
    const send = vi.spyOn(knowledgeApi, "sendMessageStream").mockResolvedValue({
      session: first,
      userMessage: { ...answer, id: "question", role: "user", content, citations: [] },
      assistantMessage: { ...answer, id: "reply" },
    });
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(first.brief!);
    renderWorkspace(base);
    const composer = screen.getByRole("textbox", { name: "Message Gunther" });
    await waitFor(() => expect(composer).toBeEnabled());
    await userEvent.setup().click(composer);
    fireEvent.compositionStart(composer);
    fireEvent.change(composer, { target: { value: content } });
    if (!key.isComposing) fireEvent.compositionEnd(composer, { data: content });
    fireEvent.keyDown(composer, { key: "Enter", ...key });
    if (key.isComposing) fireEvent.compositionEnd(composer, { data: content });
    fireEvent.keyUp(composer, { key: "Enter" });
    expect(send).not.toHaveBeenCalled();
    expect(composer).toHaveValue(content);

    fireEvent.keyDown(composer, { key: "Enter", keyCode: 13 });
    await waitFor(() => expect(send).toHaveBeenCalledOnce());
    expect(send.mock.calls[0]?.[1].content).toBe(content);
  });

  it("starts a new chat without a history action", async () => {
    const user = userEvent.setup();
    const created = { ...second, id: "new", title: "New conversation" };
    const create = vi.spyOn(knowledgeApi, "createSession").mockResolvedValue(created);
    renderWorkspace(base);
    const composer = screen.getByRole("textbox", { name: "Message Gunther" });
    await waitFor(() => expect(composer).toBeEnabled());
    await user.type(composer, "A draft in the first chat");

    const actions = screen.getByRole("button", { name: "Chat actions" });
    await user.click(actions);
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
      "New chat", "Rename", "Export Markdown", "Archive",
    ]);
    await user.click(screen.getByRole("menuitem", { name: "New chat" }));
    expect(await screen.findByText(created.title)).toBeVisible();
    expect(create).toHaveBeenCalledExactlyOnceWith(base.id, { focusChapterId: null, selectedSourceIds: [] });
    expect(composer).toHaveValue("");

    expect(screen.queryByRole("dialog", { name: "Session history" })).not.toBeInTheDocument();
  });

  it("renames and archives the active chat through its menu", async () => {
    const user = userEvent.setup();
    renderWorkspace(base);
    expect(await screen.findByText(first.title)).toBeVisible();
    const actions = screen.getByRole("button", { name: "Chat actions" });
    await user.click(actions);
    await user.click(screen.getByRole("menuitem", { name: "Rename" }));
    const title = screen.getByRole("textbox", { name: "Session title" });
    await user.clear(title);
    await user.type(title, "Lab discussion{Enter}");
    expect(await screen.findByText("Lab discussion")).toBeVisible();
    expect(knowledgeApi.updateSession).toHaveBeenLastCalledWith(first.id, { title: "Lab discussion" });

    await user.click(actions);
    await user.click(screen.getByRole("menuitem", { name: "Archive" }));
    expect(await screen.findByText(second.title)).toBeVisible();
    expect(knowledgeApi.updateSession).toHaveBeenLastCalledWith(first.id, { archived: true });
    expect(screen.queryByRole("dialog", { name: "Session history" })).not.toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Message Gunther" })).toBeEnabled();
  });

  it("exports the active chat as Markdown with its citations", async () => {
    const user = userEvent.setup();
    const createObjectURL = vi.fn((_: Blob) => "blob:session-export");
    const revokeObjectURL = vi.fn();
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL = createObjectURL;
      static revokeObjectURL = revokeObjectURL;
    });
    const download = vi.fn();
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      download(this.download);
    });
    const timeoutSpy = vi.spyOn(window, "setTimeout");
    renderWorkspace(base);
    expect(await screen.findByText(first.title)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Chat actions" }));
    await user.click(screen.getByRole("menuitem", { name: "Export Markdown" }));
    expect(download).toHaveBeenCalledExactlyOnceWith("markers.md");
    const blob = createObjectURL.mock.calls[0]![0];
    const markdown = await new Promise((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.readAsText(blob);
    });
    expect(markdown).toContain("# Markers");
    expect(markdown).toContain("> CD3D is a T-cell marker.");
    const revokeTimer = timeoutSpy.mock.calls.find(([, delay]) => delay === 60_000);
    expect(revokeTimer).toBeDefined();
    (revokeTimer![0] as () => void)();
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:session-export");
  });

  it.each([1280, 1024])("focuses the cited sources heading from an answer at %dpx", async (width) => {
    const user = userEvent.setup();
    const earlier = { ...answer, id: "earlier-answer", content: "An older answer [1].", citations: [{ ...answer.citations[0]!, sourceTitle: "Earlier notes" }] };
    vi.mocked(knowledgeApi.session).mockResolvedValue({ ...first, messages: [earlier, answer], messageCount: 2 });
    vi.spyOn(knowledgeApi, "contents").mockResolvedValue({ sections: [], placements: [], sources: [] });
    vi.stubGlobal("innerWidth", width);
    vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      return this.classList.contains("library-workspace") ? new DOMRect(0, 0, width - 50, 720) : new DOMRect();
    });
    render(<KnowledgeBaseWorkspace base={base} workspaceId={null} onAdd={vi.fn()} onNotify={vi.fn()} onOpenSource={vi.fn()} onTrashed={vi.fn()} />);

    const [earlierSources] = await screen.findAllByRole("button", { name: "1 source" });
    if (width >= 1080) expect(screen.getByRole("tab", { name: "Studio" })).toHaveAttribute("aria-selected", "true");
    else expect(screen.getByRole("button", { name: "Expand Evidence" })).toBeVisible();
    await user.click(earlierSources!);

    const evidence = within(screen.getByRole("tabpanel", { name: "Evidence" }));
    const cited = within(evidence.getByRole("region", { name: "Cited sources" }));
    expect(cited.getByRole("heading", { name: "Cited (1)" })).toHaveFocus();
    expect(cited.getByText("Earlier notes")).toBeVisible();
  });
});

it.each(["success", "failure"])("preserves a saved turn and session fields when brief refresh returns %s", async (result) => {
  const user = userEvent.setup();
  const base = makeBase({ id: `brief-${result}` });
  const session = sessionWithAnswer(base.id);
  const question = { ...answer, id: "question", role: "user" as const, content: "What changed?", citations: [] };
  const reply = { ...answer, id: "new-answer", content: "The new answer." };
  const updated = { ...session, title: "Updated title", summary: "Updated summary", messageCount: 3 };
  vi.spyOn(knowledgeApi, "sessions").mockResolvedValue([session]);
  vi.spyOn(knowledgeApi, "session").mockResolvedValue(session);
  vi.spyOn(knowledgeApi, "followAnswer").mockResolvedValue(null);
  vi.spyOn(knowledgeApi, "modelMenu").mockResolvedValue({ models: [], default: null, efforts: [] });
  vi.spyOn(knowledgeApi, "sendMessageStream").mockResolvedValue({ session: updated, userMessage: question, assistantMessage: reply });
  const refresh = vi.spyOn(knowledgeApi, "refreshBrief");
  if (result === "success") refresh.mockResolvedValue({ ...session.brief!, goal: "A refreshed goal" });
  else refresh.mockRejectedValue(new Error("Brief unavailable"));
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));
  renderWorkspace(base, false, true);

  const composer = screen.getByRole("textbox", { name: "Message Gunther" });
  await waitFor(() => expect(composer).toBeEnabled());
  await user.type(composer, `${question.content}{Enter}`);
  await waitFor(() => {
    const active = JSON.parse(screen.getByTestId("active-session").textContent!) as KnowledgeSession;
    expect(active).toMatchObject({ title: updated.title, summary: updated.summary, messageCount: 3 });
    expect(active.messages.map((message) => message.id)).toEqual([answer.id, question.id, reply.id]);
    expect(active.brief).toMatchObject(result === "success" ? { goal: "A refreshed goal", error: null } : { error: "Brief unavailable" });
  });
  expect(screen.getByText("The new answer.")).toBeVisible();
});

describe("Library Ask startup selection", () => {
  beforeEach(() => {
    vi.spyOn(knowledgeApi, "followAnswer").mockResolvedValue(null);
    vi.spyOn(knowledgeApi, "modelMenu").mockResolvedValue({ models: [], default: null, efforts: [] });
    vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));
  });

  it("opens saved history when StrictMode replays a pending startup read", async () => {
    const base = makeBase({ id: "strict-library" });
    const first = sessionWithAnswer(base.id);
    const remembered = { ...first, id: "remembered", title: "Remembered discussion", messages: [] };
    const history = deferred<KnowledgeSession[]>();
    vi.spyOn(knowledgeApi, "sessions").mockReturnValue(history.promise);
    vi.spyOn(knowledgeApi, "session").mockImplementation(async (id) => id === first.id ? first : remembered);
    persistentStorage.setItem(`gunther:active-session:${base.id}`, remembered.id);
    persistentStorage.setItem(`gunther:ask-draft:${base.id}`, "Continue our discussion.");

    renderWorkspace(base, true);
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
    await act(async () => history.resolve([first, remembered]));
    expect(await screen.findByText(remembered.title)).toBeVisible();
    expect(screen.getByRole("button", { name: "Send message" })).toBeEnabled();
  });

  it("opens the first session if an Activity lookup fails during startup", async () => {
    const base = makeBase({ id: "activity-library" });
    const first = sessionWithAnswer(base.id);
    const history = deferred<KnowledgeSession[]>();
    vi.spyOn(knowledgeApi, "sessions").mockReturnValue(history.promise);
    const detail = vi.spyOn(knowledgeApi, "session").mockImplementation(async (id) => {
      if (id === first.id) return first;
      throw new Error("Conversation unavailable");
    });

    renderWorkspace(base);
    await act(async () => {
      window.dispatchEvent(new CustomEvent("gunther:open-session", { detail: { libraryId: base.id, sessionId: "missing" } }));
    });
    expect(detail.mock.calls.map(([id]) => id)).toContain("missing");
    await act(async () => history.resolve([first]));
    expect(await screen.findByText(first.title)).toBeVisible();
  });

  it("skips a remembered archived session when opening Library Ask", async () => {
    const base = makeBase({ id: "archived-library" });
    const first = sessionWithAnswer(base.id);
    const archived = { ...first, id: "archived", title: "Archived discussion", archived: true, messages: [] };
    vi.spyOn(knowledgeApi, "sessions").mockResolvedValue([first]);
    const detail = vi.spyOn(knowledgeApi, "session").mockImplementation(async (id) => id === archived.id ? archived : first);
    persistentStorage.setItem(`gunther:active-session:${base.id}`, archived.id);

    renderWorkspace(base);
    expect(await screen.findByText(first.title)).toBeVisible();
    expect(detail.mock.calls.map(([id]) => id)).toEqual([first.id]);
    expect(screen.getByRole("textbox", { name: "Message Gunther" })).toBeEnabled();
  });

  it("opens a later Home selection after leaving a pending Activity lookup", async () => {
    const base = makeBase({ id: "home-selection-library" });
    const first = sessionWithAnswer(base.id);
    const later = { ...first, id: "from-home", title: "Selected from Home", messages: [] };
    const activity = { ...first, id: "activity", title: "Activity discussion", messages: [] };
    const pending = deferred<KnowledgeSession>();
    const activeKey = `gunther:active-session:${base.id}`;
    vi.spyOn(knowledgeApi, "sessions").mockResolvedValue([first, later, activity]);
    const detail = vi.spyOn(knowledgeApi, "session").mockImplementation(async (id) => {
      if (id === activity.id) return pending.promise;
      return id === later.id ? later : first;
    });

    const view = renderWorkspace(base);
    await screen.findByText(first.title);
    act(() => {
      window.dispatchEvent(new CustomEvent("gunther:open-session", { detail: { libraryId: base.id, sessionId: activity.id } }));
    });
    expect(detail.mock.calls.map(([id]) => id)).toContain(activity.id);
    view.unmount();

    persistentStorage.setItem(activeKey, later.id);
    renderWorkspace(base);
    await act(async () => pending.resolve(activity));
    expect(await screen.findByText(later.title)).toBeVisible();
    expect(persistentStorage.getItem(activeKey)).toBe(later.id);
  });
});

it("keeps an offline draft editable and opens saved history on reconnect", async () => {
  const user = userEvent.setup();
  const base = makeBase({ id: "reconnect-library" });
  const section = {
    id: "topic-1", knowledgeBaseId: base.id, title: "Field observations", description: "", parentId: null,
    position: 0, version: 1, blockIds: [], sourceIds: [],
  };
  const session = { ...sessionWithAnswer(base.id), focusChapterId: section.id };
  const activeKey = `gunther:active-session:${base.id}`;
  persistentStorage.setItem(activeKey, session.id);
  persistentStorage.setItem(`gunther:ask-draft:${base.id}`, "What does this source support?");
  vi.spyOn(knowledgeApi, "sessions").mockRejectedValueOnce(new ServiceUnavailableError()).mockResolvedValue([session]);
  vi.spyOn(knowledgeApi, "session").mockResolvedValue(session);
  const follow = vi.spyOn(knowledgeApi, "followAnswer").mockResolvedValue(null);
  vi.spyOn(knowledgeApi, "modelMenu").mockResolvedValue({ models: [], default: null, efforts: [] });
  const create = vi.spyOn(knowledgeApi, "createSession");
  const send = vi.spyOn(knowledgeApi, "sendMessageStream");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));

  renderWorkspace(base);
  const reconnect = await screen.findByRole("button", { name: "Reconnect" });
  const draft = screen.getByRole("textbox", { name: "Message Gunther" });
  expect(draft).toBeEnabled();
  expect(draft).toHaveValue("What does this source support?");
  await user.type(draft, " Cite the relevant passage.{Enter}");
  expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
  expect(persistentStorage.getItem(activeKey)).toBe(session.id);
  expect(create).not.toHaveBeenCalled();
  expect(follow).not.toHaveBeenCalled();
  expect(send).not.toHaveBeenCalled();

  await user.click(reconnect);
  expect(await screen.findByText("Markers")).toBeVisible();
  expect(draft).toHaveValue("What does this source support? Cite the relevant passage.");
  expect(screen.getByRole("button", { name: "Send message" })).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Reconnect" })).not.toBeInTheDocument();
  expect(follow).toHaveBeenCalledWith(session.id, expect.any(Function), expect.any(AbortSignal));
  expect(send).not.toHaveBeenCalled();
});

it("restores Web and model settings after reconnect while history loads independently", async () => {
  const user = userEvent.setup();
  const base = makeBase({ id: "offline-library" });
  const session = sessionWithAnswer(base.id);
  const question = "Compare the field notes with current research.";
  const unreachable = new ServiceUnavailableError();
  const settings = deferred<Awaited<ReturnType<typeof knowledgeApi.health>>>();
  const model = { ref: "provider/field-model", label: "Field model", display: "Field model", provider: "Provider", vision: false, levels: [] };
  persistentStorage.setItem(WEB_PREFERENCE_KEY, "on");
  persistentStorage.setItem(`gunther:ask-draft:${base.id}`, question);
  vi.spyOn(knowledgeApi, "sessions").mockRejectedValueOnce(unreachable).mockResolvedValue([session]);
  vi.spyOn(knowledgeApi, "session").mockResolvedValue(session);
  vi.spyOn(knowledgeApi, "followAnswer").mockResolvedValue(null);
  vi.spyOn(knowledgeApi, "modelMenu").mockRejectedValueOnce(unreachable).mockResolvedValue({
    models: [model], default: { model: model.ref, effort: "high" }, efforts: [],
  });
  vi.spyOn(knowledgeApi, "health").mockRejectedValueOnce(unreachable).mockReturnValue(settings.promise);
  const send = vi.spyOn(knowledgeApi, "sendMessageStream").mockResolvedValue({
    session,
    userMessage: { ...answer, id: "question", role: "user", content: question, citations: [] },
    assistantMessage: { ...answer, id: "new-answer", content: "More context from the field notes." },
  });
  vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(session.brief!);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));

  renderWorkspace(base);
  await user.click(await screen.findByRole("button", { name: "Reconnect" }));
  expect(await screen.findByRole("button", { name: "Model: Field model" })).toBeVisible();
  expect(await screen.findByText("Markers")).toBeVisible();
  const sendButton = screen.getByRole("button", { name: "Send message" });
  expect(sendButton).toBeDisabled();
  expect(send).not.toHaveBeenCalled();

  await act(async () => settings.resolve({
    status: "ok", extractionMode: "local", webSearchMode: "tavily", transcriptionMode: "not_configured",
    transcriptionProvider: "none", transcriptionModel: "", summaryMode: "off",
  }));
  expect(capTrigger()).toHaveAttribute("aria-label", expect.stringContaining("Web search"));
  expect(sendButton).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Save as knowledge" })).not.toBeInTheDocument();

  expect(screen.getByRole("textbox", { name: "Message Gunther" })).toHaveValue(question);
  expect(sendButton).toBeEnabled();
  await user.click(sendButton);
  expect(send).toHaveBeenCalledWith(session.id, expect.objectContaining({ content: question, model: model.ref, web: true }), expect.any(Function), expect.any(AbortSignal));
});

it("requires a successful history reload after an early stream close leaves the service unreachable", async () => {
  const user = userEvent.setup();
  const base = makeBase({ id: "interrupted-library" });
  const session = sessionWithAnswer(base.id);
  const question = "Which notes support this conclusion?";
  const history = deferred<KnowledgeSession>();
  persistentStorage.setItem(`gunther:ask-draft:${base.id}`, question);
  vi.spyOn(knowledgeApi, "sessions").mockResolvedValue([session]);
  const load = vi.spyOn(knowledgeApi, "session").mockResolvedValueOnce(session)
    .mockRejectedValueOnce(new ServiceUnavailableError()).mockReturnValueOnce(history.promise);
  vi.spyOn(knowledgeApi, "followAnswer").mockResolvedValue(null);
  vi.spyOn(knowledgeApi, "modelMenu").mockResolvedValue({ models: [], default: null, efforts: [] });
  const send = vi.spyOn(knowledgeApi, "sendMessageStream");
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path.endsWith("/messages/stream")
    ? new Response('data: {"type":"text","text":"Checking the notes"}\n\n', { headers: { "Content-Type": "text/event-stream" } })
    : Response.json([])));

  renderWorkspace(base);
  const sendButton = () => screen.getByRole("button", { name: "Send message" });
  await waitFor(() => expect(sendButton()).toBeEnabled());
  await user.click(sendButton());

  const reconnect = await screen.findByRole("button", { name: "Reconnect" });
  expect(await screen.findByRole("alert")).toHaveTextContent("The connection closed before the answer was finished.");
  const draft = screen.getByRole("textbox", { name: "Message Gunther" });
  expect(draft).toHaveValue(question);
  expect(sendButton()).toBeDisabled();
  await user.type(draft, "{Enter}");
  expect(send).toHaveBeenCalledTimes(1);

  await user.click(reconnect);
  await waitFor(() => expect(load).toHaveBeenCalledTimes(3));
  expect(sendButton()).toBeDisabled();
  await act(async () => history.resolve({ ...session, title: "Reloaded field notes discussion" }));
  expect(await screen.findByText("Reloaded field notes discussion")).toBeVisible();
  expect(draft).toHaveValue(question);
  expect(sendButton()).toBeEnabled();
  expect(send).toHaveBeenCalledTimes(1);
});

it("opens Models settings and offers Retry on the saved question that needs a key", async () => {
  const user = userEvent.setup();
  const retry = vi.fn();
  const message: SessionMessage = { ...answer, role: "user", content: "What is supported?", citations: [], context: {
    ...answer.context, interrupted: "failed", modelError: "Ask needs a language model or provider key.",
    askFailure: { needsModel: true, hasTrace: false, options: {} },
  } };
  render(<ConversationMessage message={message} retryDisabled={false} onRetry={retry} onEdit={vi.fn()} onCite={vi.fn()} selected={false} branching={false} onSelect={vi.fn()} onCopy={vi.fn()} onBranch={vi.fn()} />);
  expect(screen.getByText("Ask needs a language model or provider key.")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Open Settings" }));
  expect(window.localStorage.getItem("gunther:settings-pane")).toBe("models");
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(retry).toHaveBeenCalledOnce();
});

it("shows a same-question retry's HTTP 409 and restores the composer draft", async () => {
  const base = makeBase();
  const question = "What does this source support?";
  const detail = "Gunther is still answering the last question here. Wait, or stop it first.";
  const session: KnowledgeSession = {
    ...sessionWithAnswer(base.id),
    messages: [{ ...answer, role: "user", content: question, citations: [], context: {
      ...answer.context, interrupted: "failed", modelError: "Earlier failure",
    } }],
  };
  vi.spyOn(knowledgeApi, "sessions").mockResolvedValue([session]);
  vi.spyOn(knowledgeApi, "session").mockResolvedValue(session);
  vi.spyOn(knowledgeApi, "followAnswer").mockResolvedValue(null);
  vi.spyOn(knowledgeApi, "modelMenu").mockResolvedValue({ models: [], default: null, efforts: [] });
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path.endsWith("/messages/stream")
    ? Response.json({ detail }, { status: 409 }) : Response.json([])));
  renderWorkspace(base);
  await userEvent.setup().click(await screen.findByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(detail);
  expect(screen.getByRole("textbox", { name: "Message Gunther" })).toHaveValue(question);
});

it("keeps listening when Research is asked to write and when it is asked to stop", async () => {
  const base = makeBase();
  const question: SessionMessage = {
    ...answer, role: "user", content: "Find the evidence", citations: [], context: {
      ...answer.context, interrupted: "failed",
      askFailure: { needsModel: false, hasTrace: false, options: { skill: "research", budget: "deep" } },
    },
  };
  const session = { ...sessionWithAnswer(base.id), messages: [question] };
  const stopped = { ...question, context: { ...question.context, interrupted: "stopped" as const } };
  const turn = deferred<ConversationTurn>();
  let hear!: (event: AnswerEvent) => void;
  vi.spyOn(knowledgeApi, "sessions").mockResolvedValue([session]);
  vi.spyOn(knowledgeApi, "session").mockResolvedValueOnce(session)
    .mockResolvedValue({ ...session, messages: [stopped] });
  vi.spyOn(knowledgeApi, "followAnswer").mockResolvedValue(null);
  vi.spyOn(knowledgeApi, "modelMenu").mockResolvedValue({ models: [], default: null, efforts: [] });
  const send = vi.spyOn(knowledgeApi, "sendMessageStream").mockImplementation((_id, _body, onEvent) => {
    hear = onEvent;
    return turn.promise;
  });
  const stop = vi.spyOn(knowledgeApi, "stopAnswer").mockResolvedValue(undefined);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));

  renderWorkspace(base);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Retry" }));
  await user.click(await screen.findByRole("button", { name: "Stop and write" }));
  expect(stop).toHaveBeenCalledWith(session.id);
  expect(send.mock.calls[0]?.[3]?.aborted).toBe(false);

  act(() => hear({ type: "text", text: "Writing from what was found" }));
  await user.click(await screen.findByRole("button", { name: "Stop waiting for response" }));
  expect(stop.mock.calls).toEqual([[session.id], [session.id]]);
  expect(send.mock.calls[0]?.[3]?.aborted).toBe(false);

  await act(async () => { turn.reject(new AnswerStoppedError()); });
  expect(await screen.findByRole("button", { name: "Ask again" })).toBeVisible();
  expect(screen.queryByText("Writing from what was found")).not.toBeInTheDocument();
});

it("detaches the previous Library session when Activity opens another answer", async () => {
  const base = makeBase();
  const first = sessionWithAnswer(base.id);
  const second = { ...first, id: "ses_other", title: "Later discussion", messages: [] };
  const replacement = deferred<KnowledgeSession>();
  const old = deferred<ConversationTurn | null>();
  const selected = deferred<ConversationTurn | null>();
  let oldEvent!: (event: AnswerEvent) => void;
  vi.spyOn(knowledgeApi, "sessions").mockResolvedValue([first, second]);
  vi.spyOn(knowledgeApi, "session").mockImplementation(async (id) => id === first.id ? first : replacement.promise);
  const follow = vi.spyOn(knowledgeApi, "followAnswer").mockImplementation((id, hear) => {
    if (id === first.id) {
      oldEvent = hear;
      hear({ type: "resumed", question: "Question from the first session", startedAt: 1 });
      return old.promise;
    }
    hear({ type: "resumed", question: "Question from Activity", startedAt: 2 });
    return selected.promise;
  });
  const stop = vi.spyOn(knowledgeApi, "stopAnswer").mockResolvedValue(undefined);
  vi.spyOn(knowledgeApi, "modelMenu").mockResolvedValue({ models: [], default: null, efforts: [] });
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));

  renderWorkspace(base);
  await screen.findByText("Question from the first session");
  await act(async () => {
    window.dispatchEvent(new CustomEvent("gunther:open-session", { detail: { libraryId: base.id, sessionId: second.id } }));
  });
  expect(follow.mock.calls[0]?.[2]?.aborted).toBe(false);
  expect(screen.getByText("Question from the first session")).toBeVisible();
  expect(follow).toHaveBeenCalledTimes(1);
  act(() => oldEvent({ type: "text", text: "Progress while loading" }));
  expect(screen.getByText("Progress while loading")).toBeVisible();
  await act(async () => { replacement.resolve(second); });
  expect(follow.mock.calls[0]?.[2]?.aborted).toBe(true);
  await screen.findByText("Question from Activity");

  await act(async () => {
    oldEvent({ type: "text", text: "Late progress" });
    old.reject(new AnswerStoppedError());
  });
  expect(screen.queryByText("Late progress")).not.toBeInTheDocument();
  expect(stop).not.toHaveBeenCalled();
  await userEvent.setup().click(screen.getByRole("button", { name: "Stop waiting for response" }));
  expect(stop).toHaveBeenCalledExactlyOnceWith(second.id);
});

const keyResultJob = (state: KeyResultJob["state"], changes: Partial<KeyResultJob> = {}): KeyResultJob => ({
  id: "job-1", originKind: "answer", originId: answer.id, state, error: null, keptCount: 0, keptIds: [],
  ...changes,
});

function renderAnswer(job: KeyResultJob) {
  return render(<ConversationMessage message={{ ...answer, keyResults: job }} libraryId="biology"
    retryDisabled={false} onRetry={vi.fn()} onEdit={vi.fn()} onCite={vi.fn()}
    selected={false} branching={false} onSelect={vi.fn()} onCopy={vi.fn()} onBranch={vi.fn()} />);
}

describe("Key results under a saved answer", () => {
  it("polls while queued and running and stops after showing the count", async () => {
    vi.useFakeTimers();
    try {
      const poll = vi.spyOn(knowledgeApi, "keyResultOrigin")
        .mockResolvedValueOnce(keyResultJob("running"))
        .mockResolvedValueOnce(keyResultJob("done", { keptCount: 2, keptIds: ["one", "two"] }));
      renderAnswer(keyResultJob("queued"));
      expect(screen.getByText("Checking key results…")).toBeVisible();
      await act(async () => vi.advanceTimersByTimeAsync(2_500));
      expect(screen.getByText("Checking key results…")).toBeVisible();
      await act(async () => vi.advanceTimersByTimeAsync(2_500));
      expect(screen.getByText("✓ 2 key results kept")).toBeVisible();
      await act(async () => vi.advanceTimersByTimeAsync(10_000));
      expect(poll).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("undoes the saved answer's contribution", async () => {
    const undo = vi.spyOn(knowledgeApi, "undoKeyResults").mockResolvedValue(keyResultJob("done"));
    renderAnswer(keyResultJob("done", { keptCount: 1, keptIds: ["one"] }));
    expect(screen.getByText("✓ 1 key result kept")).toBeVisible();
    await userEvent.setup().click(screen.getByRole("button", { name: "Undo" }));
    expect(await screen.findByText("Key results undone")).toBeVisible();
    expect(undo).toHaveBeenCalledWith("biology", expect.objectContaining({ originKind: "answer", originId: answer.id }));
    expect(screen.queryByRole("button", { name: "Undo" })).not.toBeInTheDocument();
  });

  it("keeps the actions quiet when the job found no results", () => {
    renderAnswer(keyResultJob("done"));
    expect(screen.queryByText(/key results/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save as knowledge" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove" })).not.toBeInTheDocument();
  });

  it("opens Models settings when Analysis is unavailable", async () => {
    const poll = vi.spyOn(knowledgeApi, "keyResultOrigin");
    renderAnswer(keyResultJob("needs_model"));
    expect(screen.getByText("Key results need an Analysis model")).toBeVisible();
    await userEvent.setup().click(screen.getByRole("button", { name: "Open Models settings" }));
    expect(persistentStorage.getItem("gunther:settings-pane")).toBe("models");
    expect(poll).not.toHaveBeenCalled();
  });

  it("shows the job error and retries that job", async () => {
    const retry = vi.spyOn(knowledgeApi, "retryKeyResults").mockResolvedValue(keyResultJob("queued"));
    renderAnswer(keyResultJob("failed", { error: "The checker was unavailable." }));
    expect(screen.getByText("The checker was unavailable.")).toBeVisible();
    await userEvent.setup().click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Checking key results…")).toBeVisible();
    expect(retry).toHaveBeenCalledExactlyOnceWith("biology", "job-1");
  });
});

describe("Feeds feedContext handoff in Library Ask", () => {
  const base = makeBase({ id: "lib_feeds", title: "Market Radar" });
  const initialSession: KnowledgeSession = {
    id: "ses_feeds", knowledgeBaseId: base.id, title: "Feed briefing", summary: "", focusChapterId: null,
    selectedSourceIds: [], pinned: false, archived: false, parentSessionId: null, branchedFromMessageId: null,
    messageCount: 0, createdAt: answer.createdAt, updatedAt: answer.createdAt,
    brief: { goal: "", constraints: [], settled: [], open: [], edited: [], error: null },
    messages: [],
  };

  function WorkspaceHarness() {
    const chats = useLibraryChats(base.id, () => {}, () => {});
    return <SessionWorkspace
      base={base}
      chats={chats}
      onFocusSources={vi.fn()}
      onNotify={vi.fn()}
      onInspectSources={vi.fn()}
      onInspectCitation={vi.fn()}
    />;
  }

  beforeEach(() => {
    forgetAskSkills();
    persistentStorage.setItem(`gunther:active-session:${base.id}`, initialSession.id);
    vi.spyOn(knowledgeApi, "sessions").mockResolvedValue([initialSession]);
    vi.spyOn(knowledgeApi, "session").mockResolvedValue(initialSession);
    vi.spyOn(knowledgeApi, "modelMenu").mockResolvedValue({ models: [], default: null, efforts: [] });
    vi.spyOn(knowledgeApi, "health").mockResolvedValue({ webSearchMode: "tavily" } as Awaited<ReturnType<typeof knowledgeApi.health>>);
    vi.spyOn(knowledgeApi, "askSkills").mockResolvedValue([]);
    vi.spyOn(knowledgeApi, "followAnswer").mockResolvedValue(null);
    vi.spyOn(knowledgeApi, "refreshBrief").mockResolvedValue(initialSession.brief!);
    vi.spyOn(toolsApi, "listApprovals").mockResolvedValue([]);
  });

  it("consumes gunther:ask-feed-context once on the first send and omits it on follow-up turns", async () => {
    const user = userEvent.setup();
    persistentStorage.setItem("gunther:workspace-id", "ws_1");
    persistentStorage.setItem(`gunther:ask-draft:${base.id}`, "Summarize these feed items");
    persistentStorage.setItem(`gunther:ask-feed-context:${base.id}`, JSON.stringify({
      workspaceId: "ws_1",
      sessionId: initialSession.id,
      feedContext: "Quoted untrusted library feed context",
    }));
    const send = vi.spyOn(knowledgeApi, "sendMessageStream").mockImplementation(async (id, input) => {
      const n = send.mock.calls.length;
      return {
        session: { ...initialSession, id, messageCount: 2 * n },
        userMessage: { ...answer, id: `q-${n}`, role: "user", content: input.content, citations: [] },
        assistantMessage: { ...answer, id: `a-${n}`, content: `Reply ${n}` },
      };
    });

    render(<WorkspaceHarness />);
    const composer = screen.getByRole("textbox", { name: "Message Gunther" });
    await waitFor(() => expect(composer).toBeEnabled());
    expect(composer).toHaveValue("Summarize these feed items");
    expect(screen.getByRole("button", { name: "Remove attached feed excerpts" })).toBeVisible();
    expect(persistentStorage.getItem(`gunther:ask-draft:${base.id}`)).toBeNull();
    expect(persistentStorage.getItem(`gunther:ask-feed-context:${base.id}`)).toBeNull();

    await user.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
    expect(send.mock.calls[0]?.[1]).toMatchObject({
      content: "Summarize these feed items",
      feedContext: "Quoted untrusted library feed context",
    });
    expect(send.mock.calls[0]?.[1]?.useTools).toBe(false);
    // Tools OFF still passes expectedWorkspaceId so the backend workspace check succeeds.
    expect(send.mock.calls[0]?.[4]).toBe("ws_1");

    await user.type(composer, "Follow-up question");
    await user.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
    expect(send.mock.calls[1]?.[1]).not.toHaveProperty("feedContext");
  });

  it("refuses to send stale feedContext if the active workspace changes before Send", async () => {
    const user = userEvent.setup();
    persistentStorage.setItem("gunther:workspace-id", "ws_1");
    persistentStorage.setItem(`gunther:ask-draft:${base.id}`, "Summarize these feed items");
    persistentStorage.setItem(`gunther:ask-feed-context:${base.id}`, JSON.stringify({
      workspaceId: "ws_1",
      sessionId: initialSession.id,
      feedContext: "Old workspace excerpt",
    }));
    const send = vi.spyOn(knowledgeApi, "sendMessageStream");

    render(<WorkspaceHarness />);
    const composer = screen.getByRole("textbox", { name: "Message Gunther" });
    await waitFor(() => expect(composer).toBeEnabled());

    // Simulate workspace switch before user hits Send.
    persistentStorage.setItem("gunther:workspace-id", "ws_other");
    await user.click(screen.getByRole("button", { name: "Send message" }));
    expect(send).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Remove attached feed excerpts" })).not.toBeInTheDocument();
  });

  it("ignores legacy unscoped or wrong-workspace feedContext and purges the key", async () => {
    const user = userEvent.setup();
    persistentStorage.setItem("gunther:workspace-id", "ws_current");
    persistentStorage.setItem(`gunther:ask-draft:${base.id}`, "Prompt");
    persistentStorage.setItem(`gunther:ask-feed-context:${base.id}`, JSON.stringify({
      workspaceId: "ws_other",
      sessionId: initialSession.id,
      feedContext: "Wrong workspace context",
    }));
    const send = vi.spyOn(knowledgeApi, "sendMessageStream").mockResolvedValue({
      session: { ...initialSession, messageCount: 2 },
      userMessage: { ...answer, id: "q-1", role: "user", content: "Prompt", citations: [] },
      assistantMessage: { ...answer, id: "a-1", content: "Reply" },
    });

    render(<WorkspaceHarness />);
    const composer = screen.getByRole("textbox", { name: "Message Gunther" });
    await waitFor(() => expect(composer).toBeEnabled());
    expect(persistentStorage.getItem(`gunther:ask-feed-context:${base.id}`)).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove attached feed excerpts" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
    expect(send.mock.calls[0]?.[1]).not.toHaveProperty("feedContext");
  });

  it("restores pending feedContext on pre-save send failure", async () => {
    const user = userEvent.setup();
    persistentStorage.setItem("gunther:workspace-id", "ws_1");
    persistentStorage.setItem(`gunther:ask-draft:${base.id}`, "Summarize");
    persistentStorage.setItem(`gunther:ask-feed-context:${base.id}`, JSON.stringify({
      workspaceId: "ws_1",
      sessionId: initialSession.id,
      feedContext: "Preserved context",
    }));
    const send = vi.spyOn(knowledgeApi, "sendMessageStream")
      .mockRejectedValueOnce(new Error("Network down"))
      .mockResolvedValueOnce({
        session: { ...initialSession, messageCount: 2 },
        userMessage: { ...answer, id: "q-1", role: "user", content: "Summarize", citations: [] },
        assistantMessage: { ...answer, id: "a-1", content: "Reply" },
      });

    render(<WorkspaceHarness />);
    const composer = screen.getByRole("textbox", { name: "Message Gunther" });
    await waitFor(() => expect(composer).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(screen.getByText("Network down")).toBeVisible());
    expect(screen.getByRole("button", { name: "Remove attached feed excerpts" })).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
    expect(send.mock.calls[1]?.[1]).toMatchObject({ feedContext: "Preserved context" });
  });

  it("clears pending feedContext when starting a new chat before sending", async () => {
    const user = userEvent.setup();
    const created: KnowledgeSession = { ...initialSession, id: "ses_new", title: "Fresh chat" };
    vi.spyOn(knowledgeApi, "createSession").mockResolvedValue(created);
    persistentStorage.setItem("gunther:workspace-id", "ws_1");
    persistentStorage.setItem(`gunther:ask-draft:${base.id}`, "Draft with context");
    persistentStorage.setItem(`gunther:ask-feed-context:${base.id}`, JSON.stringify({
      workspaceId: "ws_1",
      sessionId: initialSession.id,
      feedContext: "Stale context",
    }));
    const send = vi.spyOn(knowledgeApi, "sendMessageStream").mockResolvedValue({
      session: { ...created, messageCount: 2 },
      userMessage: { ...answer, id: "q-1", role: "user", content: "New question", citations: [] },
      assistantMessage: { ...answer, id: "a-1", content: "Reply" },
    });

    render(<WorkspaceHarness />);
    const composer = screen.getByRole("textbox", { name: "Message Gunther" });
    await waitFor(() => expect(composer).toBeEnabled());

    await user.click(screen.getByRole("button", { name: "Chat actions" }));
    await user.click(screen.getByRole("menuitem", { name: "New chat" }));
    expect(await screen.findByText(created.title)).toBeVisible();

    await user.type(composer, "New question");
    await user.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
    expect(send.mock.calls[0]?.[1]).not.toHaveProperty("feedContext");
  });
});
