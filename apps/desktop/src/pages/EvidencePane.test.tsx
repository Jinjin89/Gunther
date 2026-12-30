import type { ContentsSource, ConversationCitation, KnowledgeSession, SessionMessage, SourceDetail, ToolRunOut } from "@gunther/contracts";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { knowledgeApi } from "../api";
import { CitationButton, CitationDetails } from "../components/evidence/CitationButton";
import { AnswerCitationNavigation } from "../components/evidence/EvidenceDetail";
import * as downloads from "../saveBlob";
import { makeSource } from "../test/fixtures";
import { toolsApi } from "../toolsApi";
import { EvidencePane, type EvidenceTarget } from "./EvidencePane";

vi.mock("../components/evidence/PdfViewer", () => ({
  default: ({ page }: { page?: number }) => <div data-testid="pdf" data-page={page} />,
}));

const at = "2026-10-01T00:05:00Z";
const source: ContentsSource = { ...makeSource({ id: "paper", title: "Paper", kind: "paper" }), durationSeconds: null,
  authors: null, year: null, pages: null, mediaType: null, host: null, processing: "ready" };
const paper: ConversationCitation = { id: "paper-cite", ref: 2, sourceId: "paper", sourceTitle: "Paper", assertionId: null,
  locator: "Page 2", quote: "A paper passage.", status: "verified", confidence: 1 };
const web: ConversationCitation = { id: "web-cite", ref: 3, kind: "web", url: "https://example.org/post", sourceId: "",
  sourceTitle: "Web page", assertionId: null, locator: "Public web", quote: "A web passage.", status: "provisional", confidence: 0 };
const earlier: ConversationCitation = { ...paper, id: "earlier", ref: 1, sourceTitle: "Earlier paper", locator: "Source text" };
const answer = (id: string, citations: ConversationCitation[]): SessionMessage => ({ id, sessionId: "chat", role: "assistant",
  content: "Answer", citations, createdAt: at,
  context: { sourcesConsidered: 2, assertionsConsidered: 1, verifiedAssertions: 1, retrievalMode: "all", responderMode: "model" } });
const previous = answer("previous", [earlier]);
const selected: SessionMessage = { ...answer("selected", [paper, web]), context: { ...answer("selected", []).context,
  steps: [{ tool: "search_web", label: "Searched the web", query: "question", found: 2, error: null }],
  coverage: { status: "complete", considered: 3, checked: 3, unchecked: 0, claims: [
    { id: "partial", n: 1, text: "The readings matched [p:1].", refs: [2], verdict: "partly", reason: "Only the morning was measured." },
    { id: "supported", n: 2, text: "A second finding [2].", refs: [3], verdict: "supported", reason: "" },
    { id: "transition", n: 3, text: "Here is what comes next.", refs: [], verdict: "nonfactual", reason: "" },
  ] },
  searched: [{ kind: "library", sourceId: source.id, title: "Searched paper", url: null, locator: "Page 1", snippet: "Another passage.", query: "question", kept: true }],
  research: { state: "done", budget: "standard", used: { searches: 1, reads: 1 }, limits: { searches: 4, reads: 4 }, coreQuestion: "What changed?", doneWhen: "" },
} };
const session: KnowledgeSession = { id: "chat", knowledgeBaseId: "library", title: "Chat", summary: "", focusChapterId: null,
  selectedSourceIds: [], pinned: false, archived: false, parentSessionId: null, branchedFromMessageId: null,
  messageCount: 2, createdAt: at, updatedAt: at, messages: [previous, selected] };
const handlers = () => ({ onOpen: vi.fn(), onStep: vi.fn(), onBack: vi.fn(), onOpenSource: vi.fn(), onSourceCount: vi.fn() });
const props = () => ({ session, selected, chatVisible: true, sources: [source], selectedSourceIds: [source.id], allSelected: true,
  webEnabled: false, onFocusSources: vi.fn(), detail: null as EvidenceTarget | null, ...handlers() });

describe("EvidencePane", () => {
  it("shows current scope and Web status before the Brief when no answer is selected", () => {
    const values = props();
    const conversation = { ...session, brief: { goal: "Compare sources", constraints: [], open: [], settled: [], edited: [], error: null } };
    const brief = { updating: false, readOnly: false, save: vi.fn(), retry: vi.fn() };
    const { rerender } = render(<EvidencePane {...values} session={conversation} selected={null} brief={brief} />);
    expect(screen.getByRole("region", { name: "Scope" }).nextElementSibling).toBe(screen.getByRole("region", { name: "Brief" }));
    expect(screen.getByText("All 1 source")).toBeVisible();
    expect(screen.getByText("1 paper")).toBeVisible();
    expect(screen.getByText("Web off")).toBeVisible();
    rerender(<EvidencePane {...values} session={conversation} selected={null} brief={brief} allSelected={false} selectedSourceIds={[]} webEnabled />);
    expect(screen.getByText("0 of 1 selected")).toBeVisible();
    expect(screen.queryByText("1 paper")).not.toBeInTheDocument();
    expect(screen.getByText("Web on")).toBeVisible();
  });

  it("only offers Brief when there is content, an update, an error, or messages", () => {
    const values = props();
    const empty = { ...session, messages: [], messageCount: 0,
      brief: { goal: "", constraints: [], settled: [], open: [], edited: [], error: null } };
    const brief = { updating: false, readOnly: false, save: vi.fn(), retry: vi.fn() };
    const { rerender } = render(<EvidencePane {...values} session={empty} selected={null} brief={brief} />);
    expect(screen.queryByRole("heading", { name: "Brief" })).toBeNull();
    rerender(<EvidencePane {...values} session={empty} selected={null} brief={{ ...brief, updating: true }} />);
    expect(screen.getByText("Updating…")).toBeVisible();
    rerender(<EvidencePane {...values} session={{ ...empty, brief: { ...empty.brief, goal: "A saved goal" } }} selected={null} brief={brief} />);
    expect(screen.getByText("A saved goal")).toBeVisible();
  });

  it("opens the owning citation list from Brief and prefers the selected answer for repeated refs", async () => {
    const user = userEvent.setup();
    const values = props();
    const old = answer("old", [earlier, { ...paper, sourceTitle: "Earlier version" }]);
    const conversation = { ...session, messages: [old, selected], brief: {
      goal: "Compare sources", constraints: [], open: [], edited: [], error: null,
      settled: [{ text: "Both readings support the comparison", by: "sources" as const, refs: [1, 2], because: "" }],
    } };
    const brief = { updating: false, readOnly: false, save: vi.fn(), retry: vi.fn() };
    render(<EvidencePane {...values} session={conversation} brief={brief} />);
    const card = screen.getByRole("region", { name: "Brief" });
    const check = screen.getByRole("region", { name: "Answer check" });
    const cited = screen.getByRole("region", { name: "Cited sources" });
    expect(Array.from(card.parentElement!.children)).toEqual([
      check, cited, card, screen.getByText("Also searched").closest("details"), screen.getByText("Earlier in this conversation").closest("details"),
    ]);
    expect(within(cited).getByRole("heading")).toHaveAttribute("tabindex", "-1");
    await user.click(within(card).getByRole("button", { name: "[1]" }));
    expect(values.onOpen).toHaveBeenLastCalledWith(old.citations, 0);
    await user.click(within(card).getByRole("button", { name: "[2]" }));
    expect(values.onOpen).toHaveBeenLastCalledWith(selected.citations, 0);
  });

  it("labels an older answer's conclusions and retains them alongside the newest three", async () => {
    const user = userEvent.setup();
    const values = props();
    const names = ["First dated result", "Second dated result", "Undated result", "New result A", "New result B", "New result C"];
    const conversation: KnowledgeSession = { ...session, brief: {
      goal: "", constraints: [], open: [], edited: [], error: null, throughMessageId: selected.id,
      settled: names.map((text, index) => ({ text, refs: [], by: "you", because: "", messageId: index < 2 ? previous.id : null })),
      lastChange: { messageId: selected.id, goalChanged: false,
        added: { constraints: [], settled: ["New result C"], open: [] }, removed: { constraints: [], open: ["What changed?"] } },
    } };
    const brief = { updating: false, readOnly: false, save: vi.fn(), retry: vi.fn() };
    const { rerender } = render(<EvidencePane {...values} session={conversation} brief={brief} />);
    const card = within(screen.getByRole("region", { name: "Brief" }));
    expect(card.getByText("After the last answer: +1 settled · 1 question closed")).toBeVisible();
    expect(card.queryByText("First dated result")).toBeNull();

    rerender(<EvidencePane {...values} session={conversation} brief={brief} selected={previous} />);
    expect(card.queryByText(/After the last answer/)).toBeNull();
    expect(card.queryByText("New")).toBeNull();
    expect(card.queryByText("Closed", { selector: "summary" })).toBeNull();
    expect(card.getAllByText("from this answer")).toHaveLength(2);
    expect(card.getAllByRole("listitem")).toEqual(names.filter((_, index) => index !== 2).map((name) => card.getByText(name).closest("li")));
    await user.click(card.getByRole("button", { name: "Show all 6" }));
    expect(card.getByText("Undated result")).toBeVisible();
    await user.click(card.getByRole("button", { name: "Show fewer" }));
    expect(card.queryByText("Undated result")).toBeNull();
  });

  it("shows the saved answer check, its process, and citations with the answer's numbering", async () => {
    const user = userEvent.setup();
    const values = props();
    const trace = vi.fn();
    const showInAnswer = vi.fn();
    render(<AnswerCitationNavigation.Provider value={{ detailIndex: undefined, showInAnswer }}>
      <EvidencePane {...values} traceEnabled onOpenTrace={trace} />
    </AnswerCitationNavigation.Provider>);
    const check = within(screen.getByRole("region", { name: "Answer check" }));
    const coverage = check.getByText("1 of 2 claims verified · 1 partial");
    expect(coverage.closest("details")).not.toHaveAttribute("open");
    await user.click(coverage);
    expect(check.getByText("The readings matched.")).toBeVisible();
    expect(check.getByText("Only the morning was measured.")).toBeVisible();
    const process = check.getByText("Process");
    expect(process.closest("details")).not.toHaveAttribute("open");
    expect(check.getByText("1 search · 1 step")).toBeVisible();
    await user.click(process);
    expect(check.getByText("Searched the web")).toBeVisible();
    expect(check.getByText("Research plan").closest(".evidence-disclosure")).toBe(process.closest("details"));
    await user.click(check.getByRole("button", { name: "View trace" }));
    expect(trace).toHaveBeenCalledOnce();
    const cited = within(screen.getByRole("region", { name: "Cited sources" }));
    const paperCard = cited.getByRole("button", { name: /A paper passage/ });
    const webCard = cited.getByRole("button", { name: /A web passage/ });
    expect(paperCard.querySelector(".gx-kind-icon.kind-paper")).toBeInTheDocument();
    expect(paperCard).toHaveTextContent("Paper · Page 2");
    expect(within(paperCard).getByText("[1]")).toBeVisible();
    expect(paperCard).toHaveTextContent("Partly supported");
    expect(webCard).toHaveTextContent("Web · example.org");
    expect(within(webCard).getByText("[2]")).toBeVisible();
    expect(webCard).not.toHaveTextContent("Partly supported");
    const paperJump = within(paperCard.closest("article")!).getByRole("button", { name: "Show in answer" });
    const webJump = within(webCard.closest("article")!).getByRole("button", { name: "Show in answer" });
    await user.click(paperJump);
    await user.click(webJump);
    expect(showInAnswer.mock.calls).toEqual([[0], [1]]);
    expect(values.onOpen).not.toHaveBeenCalled();
    await user.click(webCard);
    expect(values.onOpen).toHaveBeenCalledWith(selected.citations, 1);
    const earlierSources = screen.getByText("Earlier in this conversation");
    expect(earlierSources.closest("details")).not.toHaveAttribute("open");
    await user.click(earlierSources);
    expect(within(earlierSources.closest("details")!).queryByRole("button", { name: "Show in answer" })).toBeNull();
    const earlierCard = screen.getByRole("button", { name: /Earlier paper/ });
    expect(earlierCard).not.toHaveTextContent("Source text");
    await user.click(earlierCard);
    expect(values.onOpen).toHaveBeenLastCalledWith([earlier], 0);
  });

  it("shows verified coverage without a disclosure and keeps older aggregate checks readable", () => {
    const values = props();
    const base = selected.context.coverage!;
    const supported = { ...base, claims: base.claims.map((claim) => claim.verdict === "partly"
      ? { ...claim, verdict: "supported" } : claim) };
    const { rerender } = render(<EvidencePane {...values} selected={{ ...selected, context: { ...selected.context, coverage: supported } }} />);
    expect(screen.getByText("All 2 claims verified").closest("details")).toBeNull();

    const aggregate = { ...base, status: "partial" as const, checked: 1, unchecked: 1, considered: 2, claims: [] };
    rerender(<EvidencePane {...values} selected={{ ...selected, context: { ...selected.context, coverage: aggregate } }} />);
    const legacy = screen.getByText("Partially checked · 1 unchecked");
    expect(legacy.closest(".evidence-coverage")?.querySelector(".evidence-coverage-track")).toBeNull();
  });

  it("prefers the dispute mark when multiple claims flag a legacy citation", () => {
    const values = props();
    const citation = { ...paper, ref: null };
    const verdicts = ["disputed", "partly"];
    const coverage = { status: "complete" as const, considered: 2, checked: 2, unchecked: 0,
      claims: verdicts.map((verdict, index) => ({ id: verdict, n: index + 1, text: "Result", refs: [1], verdict, reason: "" })) };
    render(<EvidencePane {...values} selected={{ ...selected, citations: [citation], context: { ...selected.context, coverage } }} />);
    const cited = within(screen.getByRole("region", { name: "Cited sources" }));
    expect(cited.getByText("Disputed").className).toContain("is-danger");
    expect(cited.queryByText("Partly supported")).toBeNull();
  });

  it("handles old answers and allows stepping back from a detail", async () => {
    const user = userEvent.setup();
    const values = props();
    const old = answer("old", []);
    const { rerender } = render(<EvidencePane {...values} selected={old} />);
    expect(screen.getByText("No sources needed")).toBeVisible();
    expect(within(screen.getByRole("region", { name: "Answer check" })).getByText("Source check not recorded")).toBeVisible();
    rerender(<EvidencePane {...values} detail={{ contextKey: "chat", citations: [paper, web], index: 1 }} />);
    expect(screen.getByText("2 / 2")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Previous source" }));
    await user.click(screen.getByRole("button", { name: "All 2 sources" }));
    expect(values.onStep).toHaveBeenCalledWith(0);
    expect(values.onBack).toHaveBeenCalledOnce();
  });
});

describe("Evidence for an open source", () => {
  const detail: SourceDetail = {
    ...makeSource({ id: source.id, title: "Current title", kind: source.kind }),
    content: "Full text", assertions: [], webSnapshot: null,
  };
  const derived: SourceDetail = {
    ...detail, isDerived: true, upstreamStale: true,
    origin: { runId: "saved", toolName: "Inventory", inputs: [{ sourceId: "input", title: "Original" }] },
  };
  const pdf: SourceDetail = {
    ...detail, asset: { id: "asset", contentHash: "hash", originalName: "paper.pdf", mediaType: "application/pdf",
      sizeBytes: 10, downloadUrl: "/api/assets/asset", createdAt: at },
  };
  const reading = () => ({ ...props(), baseId: "library", sourceId: source.id, chatVisible: false, selected: null });

  it("opens the reader's original PDF and cited page without another source request", async () => {
    const user = userEvent.setup();
    const read = vi.spyOn(knowledgeApi, "source").mockResolvedValue(detail);
    const values = { ...reading(), sourceDetail: pdf, workspaceId: "workspace" };
    const citations = [{ ...paper, id: "original", quote: "", locator: "Original" }, { ...paper, anchor: { page: 2 } }];
    const target = { contextKey: "source", citations, index: 0 };
    const { rerender } = render(<EvidencePane {...values} detail={target} />);
    expect(await screen.findByTestId("pdf")).toBeVisible();
    rerender(<EvidencePane {...values} detail={{ ...target, index: 1 }} />);
    await user.click(screen.getByRole("button", { name: "Original · p. 2" }));
    expect(screen.getByTestId("pdf")).toHaveAttribute("data-page", "2");
    expect(read).not.toHaveBeenCalled();
  });

  it("scopes independent citation reads to the workspace and ignores an older response for the same ID", async () => {
    let finish!: (value: SourceDetail) => void;
    const previousRead = new Promise<SourceDetail>((resolve) => { finish = resolve; });
    const read = vi.spyOn(knowledgeApi, "source").mockReturnValueOnce(previousRead).mockResolvedValueOnce(pdf);
    const values = { ...reading(), sourceDetail: { ...detail, id: "other" },
      detail: { contextKey: "source", citations: [paper], index: 0 } };
    const { rerender } = render(<EvidencePane {...values} workspaceId="first" />);
    rerender(<EvidencePane {...values} workspaceId="second" />);
    expect(await screen.findByRole("button", { name: "Original" })).toBeVisible();
    await act(async () => { finish(detail); await previousRead; });
    expect(screen.getByRole("button", { name: "Original" })).toBeVisible();
    expect(read.mock.calls).toEqual([[paper.sourceId, "first"], [paper.sourceId, "second"]]);
  });

  it.each([
    { state: "missing", sourceDetail: null, sourceNotFound: true, message: "Source unavailable." },
    { state: "trashed", sourceDetail: { ...detail, trashedAt: at }, sourceNotFound: false, message: "This source is in Trash." },
  ])("clears the count without reading live evidence for a $state source", ({ sourceDetail, sourceNotFound, message }) => {
    const read = vi.spyOn(knowledgeApi, "source").mockResolvedValue(detail);
    const results = vi.spyOn(knowledgeApi, "keyResults").mockResolvedValue([]);
    const values = reading();
    render(<EvidencePane {...values} sourceDetail={sourceDetail} sourceNotFound={sourceNotFound}
      sourceError="Could not open the source." onRetrySource={vi.fn()} />);
    expect(screen.getByRole("status")).toHaveTextContent(message);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByText("Loading evidence…")).toBeNull();
    expect(values.onSourceCount).toHaveBeenCalledExactlyOnceWith(source.id, 0);
    expect(read).not.toHaveBeenCalled();
    expect(results).not.toHaveBeenCalled();
  });

  it("clears the count on reader failure and retries through the reader", async () => {
    const read = vi.spyOn(knowledgeApi, "source").mockResolvedValue(detail);
    const results = vi.spyOn(knowledgeApi, "keyResults").mockResolvedValue([]);
    const values = { ...reading(), onRetrySource: vi.fn() };
    const { rerender } = render(<EvidencePane {...values} sourceDetail={null} sourceError="Offline" />);
    expect(screen.getByRole("alert")).toHaveTextContent("Offline");
    expect(screen.queryByText("Loading evidence…")).toBeNull();
    expect(values.onSourceCount).toHaveBeenCalledExactlyOnceWith(source.id, 0);
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(values.onRetrySource).toHaveBeenCalledOnce();
    rerender(<EvidencePane {...values} sourceDetail={null} sourceLoading />);
    expect(screen.getByText("Loading evidence…")).toBeVisible();
    expect(read).not.toHaveBeenCalled();
    expect(results).not.toHaveBeenCalled();
    rerender(<EvidencePane {...values} sourceDetail={detail} />);
    expect(await screen.findByText("0 key results backed by this source")).toBeVisible();
    expect(results).toHaveBeenCalledOnce();
    expect(read).not.toHaveBeenCalled();
  });

  it("reads a compact row when no reader state accompanies a null detail", async () => {
    const read = vi.spyOn(knowledgeApi, "source").mockResolvedValue(derived);
    render(<EvidencePane {...reading()} sourceDetail={null} />);
    expect(await screen.findByRole("region", { name: "Derived source" })).toBeVisible();
    expect(read).toHaveBeenCalledExactlyOnceWith(source.id);
  });

  it("shares the reader request from loading through a derived source refresh", async () => {
    const user = userEvent.setup();
    const read = vi.spyOn(knowledgeApi, "source").mockResolvedValue(derived);
    const results = vi.spyOn(knowledgeApi, "keyResults").mockResolvedValue([]);
    const values = reading();
    const { rerender } = render(<EvidencePane {...values} sourceDetail={null} sourceLoading />);
    expect(screen.getByText("Loading evidence…")).toBeVisible();
    expect(read).not.toHaveBeenCalled();
    rerender(<EvidencePane {...values} sourceDetail={derived} />);
    expect(screen.getByRole("heading", { name: detail.title })).toBeVisible();
    const card = within(screen.getByRole("region", { name: "Derived source" }));
    expect(card.getByRole("button", { name: "Update derived source" })).toBeVisible();
    await user.click(card.getByRole("button", { name: "Original" }));
    expect(values.onOpenSource).toHaveBeenCalledWith("input");
    await user.click(card.getByRole("button", { name: "Run saved" }));
    expect(values.onOpen).toHaveBeenCalledWith([expect.objectContaining({ sourceTitle: detail.title })], 0);
    act(() => { window.dispatchEvent(new CustomEvent("gunther:sources-updated")); });
    rerender(<EvidencePane {...values} sourceDetail={{ ...derived, title: "Refreshed", upstreamStale: false }} />);
    expect(screen.getByRole("heading", { name: "Refreshed" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Update derived source" })).toBeNull();
    expect(values.onSourceCount).toHaveBeenCalledWith(source.id, 0);
    expect(results).not.toHaveBeenCalled();
    expect(read).not.toHaveBeenCalled();
  });

  it("shows key results for a fresh import before its row arrives and keeps live provenance", async () => {
    const read = vi.spyOn(knowledgeApi, "source").mockResolvedValue(detail);
    const results = vi.spyOn(knowledgeApi, "keyResults").mockResolvedValue([{
      id: "result", text: "One finding", evidence: [],
      origin: { id: "chat", kind: "answer", title: "Chat", sessionId: "chat", createdAt: at },
    }]);
    const values = reading();
    const { rerender, unmount } = render(<EvidencePane {...values} sources={[]} sourceDetail={detail} />);
    expect(screen.getByRole("heading", { name: detail.title })).toBeVisible();
    expect(await screen.findByText("One finding")).toBeVisible();
    expect(values.onSourceCount).toHaveBeenLastCalledWith(detail.id, 1);
    const olderRow = { ...source, isDerived: true, year: 2024, pages: 6 };
    rerender(<EvidencePane {...values} sources={[olderRow]} sourceDetail={detail} />);
    expect(screen.getByText(/2024 · 6 pages/)).toBeVisible();
    expect(screen.getByText("One finding")).toBeVisible();
    expect(screen.queryByRole("region", { name: "Derived source" })).toBeNull();
    expect(results).toHaveBeenCalledExactlyOnceWith("library", expect.any(AbortSignal), [source.id]);
    expect(read).not.toHaveBeenCalled();
    unmount();
    expect(results.mock.calls[0]?.[1]?.aborted).toBe(true);
  });

  it("ignores a different source's detail and clears a failed fallback when the reader catches up", async () => {
    const user = userEvent.setup();
    let finishRetry!: (value: SourceDetail) => void;
    const retry = new Promise<SourceDetail>((resolve) => { finishRetry = resolve; });
    const read = vi.spyOn(knowledgeApi, "source").mockRejectedValueOnce(new Error("Offline")).mockReturnValueOnce(retry);
    vi.spyOn(knowledgeApi, "keyResults").mockResolvedValue([]);
    const values = reading();
    const { rerender } = render(<EvidencePane {...values} sourceDetail={{ ...derived, id: "other" }} />);
    await user.click(await screen.findByRole("button", { name: "Retry" }));
    expect(read.mock.calls).toEqual([[source.id], [source.id]]);
    rerender(<EvidencePane {...values} sourceDetail={derived} />);
    expect(screen.queryByText(/Could not load source provenance/)).toBeNull();
    expect(screen.getByRole("region", { name: "Derived source" })).toBeVisible();
    await act(async () => { finishRetry(detail); await retry; });
    expect(screen.getByRole("region", { name: "Derived source" })).toBeVisible();
    expect(read).toHaveBeenCalledTimes(2);
  });

  it("keeps known derived provenance through a failed refresh and retries without shared detail", async () => {
    const user = userEvent.setup();
    const read = vi.spyOn(knowledgeApi, "source").mockResolvedValueOnce(derived)
      .mockRejectedValueOnce(new Error("Offline"))
      .mockResolvedValueOnce({ ...derived, upstreamStale: false });
    const results = vi.spyOn(knowledgeApi, "keyResults").mockResolvedValue([]);
    render(<EvidencePane {...reading()} />);
    await screen.findByRole("button", { name: "Update derived source" });
    act(() => { window.dispatchEvent(new CustomEvent("gunther:sources-updated")); });
    const retry = await screen.findByRole("button", { name: "Retry" });
    expect(screen.getByRole("region", { name: "Derived source" })).toBeVisible();
    await user.click(retry);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Update derived source" })).toBeNull());
    expect(screen.queryByText(/Could not load source provenance/)).toBeNull();
    expect(read.mock.calls).toEqual([[source.id], [source.id], [source.id]]);
    expect(results).not.toHaveBeenCalled();
  });
});

const runCitation: ConversationCitation = {
  ...web, kind: "run", id: "result", ref: 9, sourceTitle: "Sample total", locator: "Output",
  toolName: "run_python", runId: "run-1", epistemicLabel: "Computed", quote: "Total 42",
};
const receipt: ToolRunOut = {
  id: "run-1", sessionId: "chat", messageId: "result", knowledgeBaseId: "library",
  toolName: "run_python", originKind: "python", status: "completed", wallMs: 1425,
  inputManifest: [
    { title: "First paper", source_id: "paper", revision_id: "revision-1", content_hash: "a".repeat(64) },
    { path: "web/counts.csv", content_hash: "b".repeat(64) },
  ],
  codeText: "print(42)", codeHash: "c".repeat(64), lockHash: "d".repeat(64), args: {},
  receipt: { ungrounded_script: true, extraction_warnings: [{ message: "Missing column headers" }] },
  outputManifest: [{ name: "totals.csv", runId: "run-1", sha256: "e".repeat(64), sizeBytes: 40 }],
  stdoutExcerpt: "Result 42", stderrExcerpt: "Check units", createdAt: at, finishedAt: at, parentRunId: null,
};

describe("Run evidence", () => {
  it("distinguishes tooltips, cited runs and output matches from verified passages and web actions", async () => {
    const user = userEvent.setup();
    const external = { ...runCitation, id: "remote", ref: 10, runId: "run-2", toolName: "Inventory", epistemicLabel: "From Inventory" };
    const message = answer("answer", [runCitation, external]);
    message.context.coverage = { status: "complete", considered: 2, checked: 2, unchecked: 0, claims: [
      { id: "computed", n: 1, text: "Count", verdict: "supported", refs: [9], reason: "Matches output" },
      { id: "remote", n: 2, text: "Stock", verdict: "matches_output", refs: [10], reason: "" },
    ] };
    const values = props();
    render(<>
      <CitationDetails.Provider value={message.citations}>
        <CitationButton number={1} index={0} onCite={vi.fn()}>1</CitationButton>
        <CitationButton number={2} index={1} onCite={vi.fn()}>2</CitationButton>
      </CitationDetails.Provider>
      <EvidencePane {...values} selected={message} session={null} />
    </>);
    await user.hover(screen.getByRole("button", { name: "Inspect citation 1" }));
    expect(screen.getByRole("tooltip")).toHaveTextContent("Computed · run_python");
    await user.hover(screen.getByRole("button", { name: "Inspect citation 2" }));
    expect(screen.getByRole("tooltip")).toHaveTextContent("From Inventory");
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("tooltip")).toBeNull();
    const cited = screen.getByRole("region", { name: "Cited sources" });
    expect(cited.querySelectorAll(".kind-run")).toHaveLength(2);
    expect(cited.querySelector(".gx-web-find-actions")).toBeNull();
    expect(within(cited).getByText("From Inventory")).toHaveClass("evidence-pill");
    await user.click(within(cited).getByText("Computed"));
    expect(values.onOpen).toHaveBeenCalledWith(message.citations, 0);
    const check = within(screen.getByRole("region", { name: "Answer check" }));
    expect(check.queryByText(/verified/)).toBeNull();
    await user.click(check.getByText("2 claims match output"));
    expect(check.getAllByText("Matches output")).toHaveLength(2);
  });

  it("loads the pinned receipt in the shared navigation, folds logs and downloads by run ID", async () => {
    const user = userEvent.setup();
    const get = vi.spyOn(toolsApi, "getRun").mockResolvedValue(receipt);
    const sourceRead = vi.spyOn(knowledgeApi, "source");
    const file = new Blob(["total\n42"]);
    const download = vi.spyOn(toolsApi, "downloadDeliverable").mockResolvedValue(file);
    const save = vi.spyOn(downloads, "saveBlob").mockResolvedValue(true);
    const values = props();
    const showInAnswer = vi.fn();
    render(<AnswerCitationNavigation.Provider value={{ detailIndex: 1, showInAnswer }}>
      <EvidencePane {...values} detail={{ contextKey: "chat", citations: [paper, runCitation, web], index: 1 }} />
    </AnswerCitationNavigation.Provider>);
    const region = within(await screen.findByRole("region", { name: "Run status" }));
    expect(get).toHaveBeenCalledWith("run-1");
    expect(sourceRead).not.toHaveBeenCalled();
    expect(region.getByText("Computed")).toBeVisible();
    expect(region.getByText(/1.425 s/)).toBeVisible();
    expect(region.getByText(/No reads of the staged inputs/)).toBeVisible();
    expect(region.getByText("Missing column headers")).toBeVisible();
    const items = within(screen.getByRole("region", { name: "Pinned inputs" })).getAllByRole("listitem");
    expect(items[0]).toHaveTextContent("First paper");
    expect(items[0]).toHaveTextContent("revision-1");
    expect(items[0]).toHaveTextContent("a".repeat(64));
    expect(items[1]).toHaveTextContent("web/counts.csv");
    expect(screen.getByText("d".repeat(64))).toBeVisible();
    expect(screen.getByText("e".repeat(64))).toBeVisible();
    expect(screen.getByText("print(42)")).not.toBeVisible();
    await user.click(screen.getByText("Python script"));
    expect(screen.getByText("print(42)")).toBeVisible();
    expect(screen.getByText("Result 42")).not.toBeVisible();
    await user.click(screen.getByText("Execution log"));
    expect(screen.getByText("Result 42")).toBeVisible();
    expect(screen.getByText("Check units")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Download totals.csv" }));
    expect(download).toHaveBeenCalledWith(receipt.id, "totals.csv");
    expect(save).toHaveBeenCalledWith(file, "totals.csv");
    await user.click(screen.getByRole("button", { name: "Show in answer" }));
    expect(showInAnswer).toHaveBeenCalledWith(1);
    await user.click(screen.getByRole("button", { name: "Previous source" }));
    await user.click(screen.getByRole("button", { name: "Next source" }));
    expect(values.onStep.mock.calls).toEqual([[0], [2]]);
    await user.click(screen.getByRole("button", { name: "All 3 sources" }));
    expect(values.onBack).toHaveBeenCalledOnce();
  });

  it("reports each comparison and clears old verdicts if a later attempt fails", async () => {
    const user = userEvent.setup();
    const onNotify = vi.fn();
    vi.spyOn(toolsApi, "getRun").mockResolvedValue(receipt);
    const rerun = vi.spyOn(toolsApi, "rerunRun")
      .mockResolvedValueOnce({ status: "reproduced", newRunId: "matched", diffs: [] })
      .mockResolvedValueOnce({ status: "differs", newRunId: "changed", diffs: [{ name: "totals.csv" }, { name: "stdout" }] })
      .mockRejectedValueOnce(new Error("Pinned inputs unavailable"));
    render(<EvidencePane {...props()} onNotify={onNotify} detail={{ contextKey: "chat", citations: [runCitation], index: 0 }} />);
    const button = await screen.findByRole("button", { name: "Re-run" });
    await user.click(button);
    expect(rerun).toHaveBeenCalledWith(receipt.id);
    expect(await screen.findByText("Reproduced — outputs match pinned inputs")).toBeVisible();
    expect(screen.getByText("Reproduced")).toHaveClass("evidence-pill");
    await user.click(button);
    expect(await screen.findByText("Differs — totals.csv, stdout")).toBeVisible();
    expect(screen.getByText("Differs")).toHaveClass("evidence-pill");
    await user.click(button);
    expect(screen.getByRole("alert")).toHaveTextContent("Pinned inputs unavailable");
    expect(onNotify).toHaveBeenCalledWith("Pinned inputs unavailable");
    expect(screen.queryByText(/Differs/)).toBeNull();
  });

  it("retains the citation and allows retry when the receipt belongs to another run", async () => {
    const user = userEvent.setup();
    const get = vi.spyOn(toolsApi, "getRun")
      .mockResolvedValueOnce({ ...receipt, id: "other" })
      .mockResolvedValueOnce(receipt);
    const citation = { ...runCitation, epistemicLabel: "Matches output" };
    render(<EvidencePane {...props()} detail={{ contextKey: "chat", citations: [citation], index: 0 }} />);
    const retry = await screen.findByRole("button", { name: "Retry" });
    expect(screen.getByText("Total 42")).toBeVisible();
    expect(screen.queryByText("print(42)")).toBeNull();
    expect(screen.queryByRole("button", { name: "Re-run" })).toBeNull();
    await user.click(retry);
    expect(await screen.findByRole("button", { name: "Re-run" })).toBeVisible();
    expect(screen.getByText("Matches output")).toHaveClass("evidence-pill");
    expect(get.mock.calls).toEqual([[receipt.id], [receipt.id]]);
  });

  it("does not replay external actions or leave a previous receipt in a citation without a run ID", async () => {
    const user = userEvent.setup();
    const external = { ...runCitation, toolName: "Inventory", epistemicLabel: "From Inventory" };
    const get = vi.spyOn(toolsApi, "getRun").mockResolvedValue({
      ...receipt, originKind: "mcp", status: "uncertain", toolName: "Inventory",
      args: { quantity: 12 }, receipt: { write: true }, codeText: null, outputManifest: [],
    });
    const detail = { contextKey: "chat", citations: [external, { ...runCitation, id: "missing", runId: null }], index: 0 };
    const { rerender } = render(<EvidencePane {...props()} detail={detail} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("The write may have completed");
    expect(screen.queryByRole("button", { name: "Re-run" })).toBeNull();
    await user.click(screen.getByText("Arguments"));
    expect(screen.getByText(/"quantity": 12/)).toBeVisible();
    rerender(<EvidencePane {...props()} detail={{ ...detail, index: 1 }} />);
    expect(screen.getByText("This citation has no saved run ID.")).toBeVisible();
    expect(screen.getByText("Total 42")).toBeVisible();
    expect(screen.queryByText("Arguments")).toBeNull();
    expect(get).toHaveBeenCalledOnce();
  });

  it("uses the answer's action timings and expandable errors in the process timeline", async () => {
    const steps = [
      { tool: "run_python", label: "Computed totals", query: "", found: 0, error: null, wallMs: 1250 },
      { tool: "write_file", label: "Wrote a file", query: "", found: 1, error: "Trace\nWrite failed", wall_ms: 80 },
    ];
    render(<EvidencePane {...props()} selected={{ ...selected, context: { ...selected.context, steps } }} />);
    await userEvent.click(screen.getByText("Process"));
    const list = within(screen.getByRole("list", { name: "How this was answered" }));
    expect(list.getByText("Computed totals").closest("li")).toHaveTextContent("1.3s");
    expect(list.getByText("Wrote a file").closest("li")).toHaveTextContent("0.1s");
    expect(list.queryByText(/results?|nothing found/)).toBeNull();
    await userEvent.click(list.getByText("Write failed"));
    expect(list.getByText("Trace")).toBeVisible();
  });

  it("loads provenance for compact contents rows, refreshes a stale derived source and announces success", async () => {
    const user = userEvent.setup();
    const item = { ...source, kind: "file" as const, title: "Totals" };
    const detail = { ...makeSource({ id: item.id, title: item.title, kind: item.kind }),
      content: "Computed", assertions: [], webSnapshot: null, upstreamStale: true,
      origin: { kind: "tool_run", runId: receipt.id, inputs: [{ sourceId: "one", title: "Input table" }, { sourceId: "two" }] } };
    const read = vi.spyOn(knowledgeApi, "source").mockResolvedValueOnce(detail).mockResolvedValue({
      ...detail, isDerived: true, upstreamStale: false, origin: { ...detail.origin, runId: "updated", toolName: "run_python" },
    });
    const results = vi.spyOn(knowledgeApi, "keyResults").mockResolvedValue([]);
    vi.spyOn(toolsApi, "getRun").mockResolvedValue(receipt);
    const refresh = vi.spyOn(toolsApi, "refreshDerivedSource").mockRejectedValueOnce(new Error("Source is busy"))
      .mockResolvedValue({ ...detail, upstreamStale: false });
    const onNotify = vi.fn();
    const changed = vi.fn();
    window.addEventListener("gunther:sources-updated", changed);
    try {
      const values = props();
      render(<EvidencePane {...values} sources={[item]} sourceId={item.id} baseId="library" onNotify={onNotify} />);
      const card = within(await screen.findByRole("region", { name: "Derived source" }));
      expect(read).toHaveBeenCalledExactlyOnceWith(item.id);
      expect(card.getByText("Derived")).toBeVisible();
      expect(await card.findByText("run_python")).toBeVisible();
      expect(card.getByText("run-1")).toBeVisible();
      expect(card.getByText("2 pinned inputs")).toBeVisible();
      await user.click(card.getByRole("button", { name: "Input table" }));
      await user.click(card.getByRole("button", { name: "two" }));
      expect(values.onOpenSource.mock.calls).toEqual([["one"], ["two"]]);
      await user.click(card.getByRole("button", { name: "Run run-1" }));
      expect(values.onOpen).toHaveBeenCalledWith([expect.objectContaining({
        kind: "run", runId: receipt.id, toolName: "run_python",
      })], 0);
      expect(card.getByText("Derived sources stay out of Key Results.")).toBeVisible();
      expect(screen.queryByRole("region", { name: "Source key results" })).toBeNull();
      expect(card.getByText("An upstream source changed since this file was generated.")).toBeVisible();
      const button = card.getByRole("button", { name: "Update derived source" });
      await user.click(button);
      expect(card.getByRole("alert")).toHaveTextContent("Source is busy");
      expect(changed).not.toHaveBeenCalled();
      await user.click(button);
      expect(refresh).toHaveBeenCalledWith(item.id);
      await waitFor(() => expect(changed).toHaveBeenCalledOnce());
      expect(onNotify).toHaveBeenCalledWith("Derived source updated.");
      expect(await screen.findByText("updated")).toBeVisible();
      expect(read.mock.calls).toEqual([[item.id], [item.id]]);
      expect(screen.queryByRole("button", { name: "Update derived source" })).toBeNull();
      expect(results).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener("gunther:sources-updated", changed);
    }
  });

  it("uses supplied provenance without reloading the source or requesting Key Results", () => {
    const item = { ...source, isDerived: true, origin: { runId: "saved", toolName: "Inventory", inputs: [{}] } };
    const read = vi.spyOn(knowledgeApi, "source");
    const results = vi.spyOn(knowledgeApi, "keyResults");
    const get = vi.spyOn(toolsApi, "getRun");
    render(<EvidencePane {...props()} sources={[item]} sourceId={item.id} baseId="library" />);
    const card = within(screen.getByRole("region", { name: "Derived source" }));
    expect(card.getByText("Inventory")).toBeVisible();
    expect(card.getByText("1 pinned input")).toBeVisible();
    expect(card.queryByRole("button", { name: "Update derived source" })).toBeNull();
    expect(results).not.toHaveBeenCalled();
    expect(read).not.toHaveBeenCalled();
    expect(get).not.toHaveBeenCalled();
  });
});
