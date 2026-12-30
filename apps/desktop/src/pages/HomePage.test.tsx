import type {
  ActivityItem, CreateSessionMessageInput, HomeRow, HomeSearchHit, HomeSearchMatch, HomeSearchResponse,
  HomeSummary, KeyResultEvidence, ModelMenu, SessionMessage, ToolApprovalOut,
} from "@gunther/contracts";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { forgetAskSkills } from "../components/search/skills";
import { WEB_PREFERENCE_KEY } from "../models/askModel";
import { persistentStorage } from "../persistentStorage";
import { makeBase, makeSource } from "../test/fixtures";
import { toolsApi } from "../toolsApi";
import { HomePage } from "./HomePage";

const api = vi.hoisted(() => ({
  homeSummary: vi.fn(), homeSearch: vi.fn(), webSearch: vi.fn(),
  askSkills: vi.fn(), modelMenu: vi.fn(), health: vi.fn(),
  session: vi.fn(), createSession: vi.fn(), sendMessageStream: vi.fn(), followAnswer: vi.fn(), refreshBrief: vi.fn(), fileSession: vi.fn(),
  keyResults: vi.fn(), source: vi.fn(), sourceStructure: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), knowledgeApi: api }));
const activity = vi.hoisted(() => ({ items: [] as ActivityItem[] }));
vi.mock("../activity/useActivity", () => ({ useActivity: () => activity }));

const workspaceId = "wsp_primary";
const at = "2026-10-02T08:00:00Z";
const base = makeBase({ id: "field", title: "Field notes", color: "blue" });
const libraries = [{ id: base.id, title: base.title }];
const summary = (patch: Partial<HomeSummary> = {}): HomeSummary => ({
  workspaceId, asOf: at, chats: [], outputs: [], captures: [], keyResults: [], issues: [],
  feedsSubscribed: 0, feedsUnread: 0,
  inbox: { unfiled: 0, needsReview: 0, total: 0, latestTitle: null }, ...patch,
});
const chat: HomeRow = {
  kind: "chat", id: "chat-row", title: "Sampling sites", detail: "Home", libraries: [], at,
  preview: "Compare the two sites", previewKind: "excerpt", target: { kind: "home_chat", sessionId: "home-chat" },
};
const libraryChat: HomeRow = {
  ...chat, id: "library-row", title: "Survey method", libraries, detail: "Chat", at: "2026-10-02T06:00:00Z",
  target: { kind: "library_chat", libraryId: base.id, sessionId: "library-chat", answerId: "answer-1" },
};
const output: HomeRow = {
  kind: "output", id: "output-row", title: "Survey slides", detail: "Slides", libraries, at: "2026-10-02T07:00:00Z",
  preview: "Ready", previewKind: "status", target: {
    kind: "output", libraryId: base.id, conversationId: "talk", typeId: "deck", lineageId: "work", artifactId: "version", planId: "plan",
  },
};
const paper: HomeRow = {
  kind: "capture", id: "paper-row", title: "Habitat survey", detail: "Paper", libraries, at, sourceKind: "paper",
  preview: "Changes in coastal species", previewKind: "summary", target: { kind: "item", itemType: "source", id: "src_1" },
};
const note: HomeRow = {
  kind: "capture", id: "note-row", title: "Sampling log", detail: "Note", libraries: [], at, sourceKind: "note",
  preview: "Monday at high tide", previewKind: "excerpt", target: { kind: "item", itemType: "note", id: "note_1" },
};
const result: HomeRow = {
  kind: "key_result", id: "result-row", title: "Counts increased at both sites.", libraries, at,
  preview: "", previewKind: "excerpt", detail: "Key result", meta: "2 passages",
  target: { kind: "key_result", libraryId: base.id, resultId: "kr_1" },
};
const hit = (row: HomeRow, match: Partial<HomeSearchMatch> = {}): HomeSearchHit => ({
  row, match: { field: "body", method: "keyword", locator: null, segments: [{ text: row.preview, match: false }], ...match },
});
const results = (patch: Partial<HomeSearchResponse> = {}): HomeSearchResponse => ({
  query: "sampling", items: [], indexState: "ready", countsByKind: {}, hasMore: false, ...patch,
});
const session = { id: "home-chat", title: chat.title, knowledgeBaseId: "@home", messages: [], archived: false, messageCount: 0 };
const question: SessionMessage = {
  id: "question", sessionId: session.id, role: "user", content: "sampling", citations: [], createdAt: at,
  context: { sourcesConsidered: 1, assertionsConsidered: 0, verifiedAssertions: 0, retrievalMode: "all", responderMode: "model" },
};
const answer: SessionMessage = { ...question, id: "answer", role: "assistant", content: "Two sites were surveyed." };
const modelMenu: ModelMenu = {
  models: ["Summary", "Analysis"].map((label) => ({
    ref: label, provider: "Provider", label, display: label, vision: false,
    levels: [{ id: "low", label: "Low" }, { id: "high", label: "High" }],
  })),
  default: { model: "Summary", effort: "high" }, efforts: [],
};

beforeEach(() => {
  window.localStorage.clear();
  forgetAskSkills();
  activity.items = [];
  Object.values(api).forEach((mock) => mock.mockReset());
  api.homeSummary.mockResolvedValue(summary());
  api.homeSearch.mockResolvedValue(results());
  api.askSkills.mockResolvedValue([]);
  api.modelMenu.mockResolvedValue(modelMenu);
  api.health.mockResolvedValue({ webSearchMode: "tavily" });
  api.session.mockResolvedValue({ ...session, messages: [question, answer], messageCount: 2 });
  api.createSession.mockResolvedValue(session);
  api.followAnswer.mockResolvedValue(null);
  api.refreshBrief.mockResolvedValue({ goal: "", constraints: [], settled: [], open: [], edited: [], error: null });
  api.sendMessageStream.mockImplementation(async (id: string, input: CreateSessionMessageInput) => {
    const turn = api.sendMessageStream.mock.calls.length;
    return {
      session: { id, knowledgeBaseId: "@home", messageCount: 2 * turn },
      userMessage: { ...question, id: "q-" + turn, content: input.content },
      assistantMessage: { ...answer, id: "a-" + turn, context: { ...answer.context, knowledgeBaseIds: input.knowledgeBaseIds } },
    };
  });
});
afterEach(() => vi.restoreAllMocks());

async function renderHome(overrides: Partial<React.ComponentProps<typeof HomePage>> = {}) {
  const user = userEvent.setup();
  const props: React.ComponentProps<typeof HomePage> = {
    bases: [base], inboxCount: 0, resolveWorkspaceId: vi.fn().mockResolvedValue(workspaceId),
    onCapture: vi.fn(), onOpenBase: vi.fn(), onOpenActivity: vi.fn(), onOpenNote: vi.fn(),
    onOpenItem: vi.fn(), onCreateBase: vi.fn(), onOpenInbox: vi.fn(), onNotify: vi.fn(),
    ...overrides,
  };
  const page = render(<HomePage {...props} />);
  await waitFor(() => expect(screen.queryByRole("status", { name: "Loading Home" })).not.toBeInTheDocument());
  return { ...page, props, user };
}

const searchBox = () => screen.getByRole("textbox", { name: "Search your workspace" });
const askBox = () => screen.getByRole("textbox", { name: "Ask Gunther" });
const followUpBox = () => screen.getByRole("textbox", { name: "Ask a follow-up" });
const mode = (name: "Search" | "Ask") => within(screen.getByRole("group", { name: "Home mode" })).getByRole("button", { name });
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const capTrigger = () => screen.getByRole("button", { name: /^Capabilities:/ });
const openCap = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.click(capTrigger());
  return screen.getByRole("dialog", { name: "Capabilities and permissions" });
};

async function openThread(messages: SessionMessage[], bases = [base]) {
  api.homeSummary.mockResolvedValue(summary({ chats: [chat] }));
  api.session.mockResolvedValue({ ...session, messages, messageCount: messages.length });
  const page = await renderHome({ bases });
  await page.user.click(button(/Sampling sites/));
  await screen.findByRole("region", { name: session.title });
  return page;
}

describe("Home Research Desk", () => {
  it("has one page heading for the desk, unsent Ask, results and the open conversation", async () => {
    const { user } = await renderHome();
    const heading = () => screen.getByRole("heading", { level: 1 });
    expect(heading()).toHaveAccessibleName("Home");
    await user.click(mode("Ask"));
    expect(heading()).toHaveAccessibleName("Ask Gunther");
    await user.click(mode("Search"));
    await user.type(searchBox(), "sampling{Enter}");
    expect(heading()).toHaveAccessibleName("sampling");
    await user.click(button("Switch to Ask"));
    expect(heading()).toHaveAccessibleName("sampling");
    await user.keyboard("{Enter}");
    await screen.findByText(answer.content);
    expect(heading()).toHaveAccessibleName(session.title);
    await user.click(button("New"));
    expect(heading()).toHaveAccessibleName("Ask Gunther");
  });

  it("starts with a focused local search and only the composer when there is no recent work", async () => {
    await renderHome({ bases: [base, makeBase(), makeBase({ id: "empty", title: "New project" })] });
    expect(api.homeSummary).toHaveBeenCalledExactlyOnceWith(workspaceId, expect.any(AbortSignal));
    expect(searchBox()).toHaveFocus();
    expect(mode("Search")).toHaveAttribute("aria-pressed", "true");
    expect(mode("Ask")).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("heading", { level: 1, name: "Home" })).toHaveClass("gx-sr-only");
    expect(screen.getAllByRole("heading")).toHaveLength(1);
    expect(screen.getAllByRole("button")).toEqual(within(screen.getByRole("search")).getAllByRole("button"));
    expect(button("Choose a library")).toBeVisible();
    expect(screen.queryByRole("button", { name: /^(Web|Model:|Thinking effort:)/ })).not.toBeInTheDocument();
  });

  it("limits attention to active or failed work and the nonempty Inbox", async () => {
    const running: ActivityItem = {
      id: "transcribe:1", kind: "transcribe", title: "Transcribing", about: "Interview", state: "running",
      detail: "Halfway", progress: 0.5, error: null, startedAt: at, endedAt: null, canStop: true,
      open: { view: "item", itemType: "source", id: "recording" },
    };
    activity.items = [
      running,
      { ...running, id: "transcribe:2", title: "Transcription failed", state: "failed", progress: null, error: "Audio unavailable", open: null },
      { ...running, id: "transcribe:3", title: "Transcript ready", state: "done" },
    ];
    api.homeSummary.mockResolvedValue(summary({ inbox: { total: 3, unfiled: 2, needsReview: 1, latestTitle: "Interview" } }));
    const { user, props } = await renderHome();
    expect(screen.getByRole("heading", { name: "In progress & needs attention" })).toBeVisible();
    expect(screen.getByRole("progressbar", { name: "Transcribing" })).toHaveAttribute("value", "0.5");
    expect(screen.getByText("Transcription failed")).toBeVisible();
    expect(screen.getByText("Audio unavailable")).toBeVisible();
    expect(screen.queryByText("Transcript ready")).not.toBeInTheDocument();
    await user.click(button(/Transcribing/));
    expect(props.onOpenActivity).toHaveBeenCalledWith(running.open);
    const inbox = button(/3 captures waiting in Inbox/);
    expect(inbox).toHaveTextContent("2 unfiled · 1 claim to review");
    await user.click(inbox);
    expect(props.onOpenInbox).toHaveBeenCalledOnce();
  });

  it("updates progress locally, then refreshes the desk once when work finishes", async () => {
    const job: ActivityItem = {
      id: "answer:1", kind: "answer", title: "Answering", about: chat.title, state: "running", detail: "",
      progress: 0.1, error: null, startedAt: at, endedAt: null, open: null, canStop: true,
    };
    activity.items = [job];
    const { props, rerender } = await renderHome({ inboxCount: 3 });
    expect(screen.queryByText(/waiting in Inbox/)).not.toBeInTheDocument();
    activity.items = [{ ...job, progress: 0.5 }];
    rerender(<HomePage {...props} />);
    expect(screen.getByRole("progressbar")).toHaveAttribute("value", "0.5");
    await act(async () => { await new Promise(requestAnimationFrame); });
    expect(api.homeSummary).toHaveBeenCalledOnce();

    api.homeSummary.mockResolvedValue(summary({ chats: [chat] }));
    activity.items = [{ ...job, state: "done", endedAt: at }];
    rerender(<HomePage {...props} />);
    window.dispatchEvent(new Event("gunther:sources-updated"));
    window.dispatchEvent(new Event("gunther:inbox-updated"));
    expect(await screen.findByText(chat.title)).toBeVisible();
    expect(screen.queryByRole("heading", { name: "In progress & needs attention" })).not.toBeInTheDocument();
    expect(api.homeSummary).toHaveBeenCalledTimes(2);
  });

  it("orders chats and outputs by recency and shows library identity, summaries, excerpts and checked results", async () => {
    api.homeSummary.mockResolvedValue(summary({ chats: [libraryChat, chat], outputs: [output], captures: [paper, note], keyResults: [result] }));
    await renderHome();
    expect(screen.getByRole("heading", { name: "Continue" })).toBeVisible();
    expect(screen.getAllByRole("button", { name: /Sampling sites|Survey slides|Survey method/ }))
      .toEqual([button(/Sampling sites/), button(/Survey slides/), button(/Survey method/)]);
    expect(screen.getByRole("heading", { name: "Recent captures" })).toBeVisible();
    const capture = button(/Habitat survey/);
    expect(within(capture).getByText("F")).toHaveClass("gx-glyph", "tone-blue");
    expect(capture).toHaveTextContent("Field notes · Paper · Summary Changes in coastal species");
    const excerpt = button(/Sampling log/);
    expect(excerpt).toHaveTextContent("Inbox · Note · Monday at high tide");
    expect(within(excerpt).queryByText("Summary")).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Checked key results" })).toBeVisible();
    expect(button(/Counts increased/)).toHaveTextContent("Field notes · 2 passages");
  });

  it.each(["chat", "output"])("reserves a Continue slot when the six newest rows are all of kind %s", async (kind) => {
    const newest = kind === "chat" ? chat : output;
    const other = kind === "chat" ? output : chat;
    const recent = Array.from({ length: 6 }, (_, i) => ({
      ...newest, id: "recent-" + i, title: "Recent " + i, at: new Date(Date.parse(at) + (6 - i) * 1000).toISOString(),
    }));
    api.homeSummary.mockResolvedValue(summary(kind === "chat" ? { chats: recent, outputs: [other] } : { chats: [other], outputs: recent }));
    const { user } = await renderHome();
    expect(screen.getAllByText(/^Recent \d$/)).toHaveLength(5);
    expect(screen.queryByText("Recent 5")).not.toBeInTheDocument();
    expect(screen.getByText(other.title)).toBeVisible();
    await user.click(button("Show more"));
    expect(screen.getByText("Recent 5")).toBeVisible();
    await user.click(button("Show less"));
    expect(screen.queryByText("Recent 5")).not.toBeInTheDocument();
  });

  it("waits for libraries before showing the three starters in a fresh workspace", async () => {
    const { user, props, rerender } = await renderHome({ bases: [], basesReady: false });
    expect(screen.queryByText("Start with one thing")).not.toBeInTheDocument();
    rerender(<HomePage {...props} basesReady />);
    await user.click(button(/^Capture /));
    expect(props.onCapture).toHaveBeenCalledExactlyOnceWith();
    await user.click(button(/^Create a library/));
    expect(props.onCreateBase).toHaveBeenCalledOnce();
    await user.click(button(/^Ask with Web/));
    expect(askBox()).toHaveFocus();
    expect(capTrigger()).toHaveAttribute("aria-label", expect.stringContaining("Web search"));
    expect(api.createSession).not.toHaveBeenCalled();
  });

  it("explains how to enable Web when it is unavailable", async () => {
    api.health.mockResolvedValue({ webSearchMode: "not_configured" });
    const { user } = await renderHome({ bases: [] });
    const starter = button(/^Ask with Web/);
    expect(starter).toBeDisabled();
    expect(starter).toHaveTextContent("Settings");
    await user.click(mode("Ask"));
    const dialog = await openCap(user);
    expect(within(dialog).getByRole("switch", { name: "Web search" })).toBeDisabled();
    expect(within(dialog).getByRole("button", { name: "Settings → Search" })).toBeVisible();
  });

  it("keeps Search and Ask usable through a summary failure and retries inline", async () => {
    api.homeSummary.mockRejectedValue(new Error("Desk unavailable"));
    const { user } = await renderHome();
    expect(screen.getByRole("alert")).toHaveTextContent("Desk unavailable");
    await user.type(searchBox(), "sampling{Enter}");
    expect(api.homeSearch).toHaveBeenCalledWith("sampling", expect.objectContaining({ expectedWorkspaceId: workspaceId }));
    await user.click(button("Switch to Ask"));
    await user.keyboard("{Enter}");
    expect(await screen.findByText(answer.content)).toBeVisible();
    await user.click(button("Back to Home"));
    await user.keyboard("{Escape}");
    const notice = screen.getByRole("alert");
    api.homeSummary.mockResolvedValue(summary({ captures: [paper] }));
    await user.click(within(notice).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(paper.title)).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("names a failed section while preserving rows that loaded", async () => {
    api.homeSummary.mockResolvedValue(summary({ issues: [{ section: "outputs", message: "Unavailable" }], captures: [note] }));
    await renderHome({ bases: [] });
    expect(screen.getByRole("status")).toHaveTextContent("Outputs Unavailable");
    expect(screen.getByText(note.title)).toBeVisible();
    expect(screen.queryByText("Start with one thing")).not.toBeInTheDocument();
  });
});

describe("Home workspace search", () => {
  it("keeps a keyboard-selected facet and its counts mounted while its results reload", async () => {
    const countsByKind = { source: 1, key_result: 1 };
    let finish!: (response: HomeSearchResponse) => void;
    const reload = new Promise<HomeSearchResponse>((resolve) => { finish = resolve; });
    api.homeSearch.mockResolvedValueOnce(results({ items: [hit(paper), hit(result)], countsByKind })).mockReturnValueOnce(reload);
    const { user } = await renderHome();
    await user.type(searchBox(), "sampling{Enter}");
    const facet = button("Key results 1");
    act(() => facet.focus());
    await user.keyboard("{Enter}");
    expect(screen.getByRole("region", { name: "Search results", busy: true })).toBeVisible();
    expect(button("Key results 1")).toBe(facet);
    expect(facet).toHaveFocus();
    expect(facet).toHaveAttribute("aria-pressed", "true");
    expect(button("Sources 1")).toBeVisible();
    expect(screen.queryByText(paper.title)).not.toBeInTheDocument();
    await act(async () => { finish(results({ items: [hit(result)], countsByKind })); });
    expect(screen.getByText(result.title)).toBeVisible();
    expect(button("Key results 1")).toBe(facet);
    expect(facet).toHaveFocus();
  });

  it("pauses a missing library scope through search, facet and Ask actions until explicitly removed", async () => {
    api.homeSearch.mockResolvedValue(results({ items: [hit(paper)], countsByKind: { source: 1 } }));
    const { props, user, rerender } = await renderHome();
    await user.type(searchBox(), "@field{Enter}sampling{Enter}");
    expect(api.homeSearch).toHaveBeenCalledExactlyOnceWith("sampling", expect.objectContaining({ knowledgeBaseIds: [base.id] }));
    rerender(<HomePage {...props} bases={[]} />);
    expect(screen.getByRole("alert")).toHaveTextContent("Unavailable library");
    expect(button("Remove unavailable library")).toBeVisible();
    expect(button("Run search")).toBeDisabled();
    await user.keyboard("{Enter}");
    await user.click(button("Sources 1"));
    expect(api.homeSearch).toHaveBeenCalledOnce();
    await user.click(button("Switch to Ask"));
    expect(askBox()).toHaveValue("sampling");
    expect(button("Remove unavailable library")).toBeVisible();
    await user.keyboard("{Enter}");
    expect(api.createSession).not.toHaveBeenCalled();
    expect(api.sendMessageStream).not.toHaveBeenCalled();
    await user.click(mode("Search"));
    expect(api.homeSearch).toHaveBeenCalledOnce();
    await user.click(button("Remove unavailable library"));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(api.homeSearch).toHaveBeenCalledTimes(2);
    expect(api.homeSearch).toHaveBeenLastCalledWith("sampling", expect.objectContaining({ knowledgeBaseIds: [] }));
  });

  it("submits Enter locally, scopes facets on the server and renders exactly the supplied match segments", async () => {
    const exact = hit(paper, {
      method: "exact", field: "passage", locator: "p. 4",
      segments: [{ text: "sampling: <b>", match: false }, { text: "Sampling", match: true }, { text: "</b> dates", match: false }],
    });
    const semantic = hit(result, { method: "semantic", field: "sentence", segments: [{ text: "Different sampling sites", match: false }] });
    const countsByKind = { source: 7, key_result: 1, chat: 2 };
    api.homeSearch.mockResolvedValueOnce(results({ items: [exact, semantic], countsByKind, hasMore: true, indexState: "indexing" }))
      .mockResolvedValueOnce(results({ items: [semantic], countsByKind }));
    const { user } = await renderHome();
    await user.type(searchBox(), "@field{Enter}sampling{Enter}");
    expect(api.homeSearch).toHaveBeenCalledExactlyOnceWith("sampling", {
      kind: "all", knowledgeBaseIds: [base.id], expectedWorkspaceId: workspaceId, signal: expect.any(AbortSignal),
    });
    expect(api.webSearch).not.toHaveBeenCalled();
    expect(api.createSession).not.toHaveBeenCalled();
    const matches = within(screen.getByRole("region", { name: "Search results" }));
    expect(matches.getByRole("heading", { name: "sampling @Field notes" })).toBeVisible();
    expect(matches.getByRole("status")).toHaveTextContent("Showing 2 of 10 matches · Indexing recent changes…");
    const facets = within(matches.getByRole("group", { name: "Filter results by type" }));
    expect(facets.getByRole("button", { name: "All 10", pressed: true })).toBeVisible();
    expect(facets.getByRole("button", { name: "Sources 7" })).toBeVisible();
    expect(facets.getByRole("button", { name: "Chats 2" })).toBeVisible();

    const source = matches.getByRole("button", { name: /Habitat survey/ });
    expect(source).toHaveTextContent("sampling: <b>Sampling</b> dates");
    expect(within(source).getByText("Sampling", { selector: "mark" })).toBeVisible();
    expect(source.querySelectorAll("mark")).toHaveLength(1);
    expect(source).toHaveTextContent("Field notes · Source · Paper · p. 4");
    expect(within(source).getByText("F")).toHaveClass("gx-glyph", "tone-blue");
    const related = matches.getByRole("button", { name: /Counts increased/ });
    expect(within(related).getByText("Related by meaning")).toBeVisible();
    expect(related.querySelector("mark")).toBeNull();

    await user.click(facets.getByRole("button", { name: "Key results 1" }));
    expect(api.homeSearch).toHaveBeenLastCalledWith("sampling", expect.objectContaining({
      kind: "key_result", knowledgeBaseIds: [base.id], expectedWorkspaceId: workspaceId,
    }));
    expect(button("Key results 1")).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByText(paper.title)).not.toBeInTheDocument();
    expect(api.webSearch).not.toHaveBeenCalled();
  });

  it("clears an empty library filter and switches a true empty search to Ask for review", async () => {
    api.homeSearch.mockResolvedValue(results({ indexState: "lexical_only" }));
    const { user } = await renderHome();
    await user.type(searchBox(), "@field{Enter}sampling{Enter}");
    expect(screen.getByText("No matches with these filters.")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent("Matching by text");
    await user.click(button("Clear filters"));
    expect(api.homeSearch).toHaveBeenLastCalledWith("sampling", expect.objectContaining({ kind: "all", knowledgeBaseIds: [] }));
    expect(screen.queryByRole("button", { name: "Remove Field notes" })).not.toBeInTheDocument();
    expect(screen.getByText("Nothing in your workspace matches yet.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument();
    await user.type(searchBox(), " unsent edit");
    await user.click(button("Switch to Ask"));
    expect(mode("Ask")).toHaveAttribute("aria-pressed", "true");
    expect(askBox()).toHaveValue("sampling");
    expect(askBox()).toHaveFocus();
    expect(api.createSession).not.toHaveBeenCalled();
  });

  it("aborts a superseded search and ignores its late response", async () => {
    let finish!: (value: HomeSearchResponse) => void;
    const older = new Promise<HomeSearchResponse>((resolve) => { finish = resolve; });
    api.homeSearch.mockReturnValueOnce(older).mockResolvedValueOnce(results({ items: [hit(note)], countsByKind: { note: 1 } }));
    const { user } = await renderHome();
    await user.type(searchBox(), "older{Enter}");
    const signal = api.homeSearch.mock.calls[0]![1].signal;
    expect(screen.getByRole("region", { name: "Search results", busy: true })).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent("Searching…");
    expect(signal.aborted).toBe(false);
    await user.clear(searchBox());
    await user.type(searchBox(), "sampling{Enter}");
    expect(signal.aborted).toBe(true);
    expect(screen.getByText(note.title)).toBeVisible();
    await act(async () => { finish(results({ query: "older", items: [hit(paper)], countsByKind: { source: 1 } })); });
    expect(screen.queryByText(paper.title)).not.toBeInTheDocument();
    expect(screen.getByText(note.title)).toBeVisible();
  });

  it("distinguishes a failed search from no matches and returns to the desk on Escape", async () => {
    api.homeSummary.mockResolvedValue(summary({ chats: [chat] }));
    api.homeSearch.mockRejectedValue(new Error("Workspace offline"));
    const { user } = await renderHome();
    await user.type(searchBox(), "sampling{Enter}");
    expect(screen.getByRole("alert")).toHaveTextContent("Workspace offline");
    expect(screen.queryByText("Nothing in your workspace matches yet.")).not.toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("region", { name: "Search results" })).not.toBeInTheDocument();
    expect(searchBox()).toHaveValue("");
    expect(screen.getByText(chat.title)).toBeVisible();
  });

  it("moves between results with the arrow keys and returns focus to the composer", async () => {
    api.homeSearch.mockResolvedValue(results({ items: [hit(paper), hit(note)], countsByKind: { source: 1, note: 1 } }));
    const { user } = await renderHome();
    await user.type(searchBox(), "sampling{Enter}");
    await user.keyboard("{ArrowDown}");
    expect(button(/Habitat survey/)).toHaveFocus();
    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(button(/Sampling log/)).toHaveFocus();
    await user.keyboard("{ArrowUp}{ArrowUp}");
    expect(searchBox()).toHaveFocus();
  });

  it("offers a separate Open action for a single library and leaves empty search disabled", async () => {
    const { user, props } = await renderHome({ bases: [base, makeBase()] });
    await user.type(searchBox(), "@fie");
    const menu = within(screen.getByRole("listbox", { name: "Libraries" }));
    expect(menu.getByRole("option", { name: /Field notes/ })).toHaveAttribute("aria-selected", "true");
    expect(menu.queryByRole("option", { name: /Bioinformatics/ })).not.toBeInTheDocument();
    await user.keyboard("{Enter}{Enter}");
    expect(searchBox()).toHaveValue("");
    expect(button("Run search")).toBeDisabled();
    expect(props.onOpenBase).not.toHaveBeenCalled();
    await user.click(button("Open Field notes"));
    expect(props.onOpenBase).toHaveBeenCalledExactlyOnceWith(base.id);
    expect(api.homeSearch).not.toHaveBeenCalled();
  });

  it("dismisses the library menu on Escape and removes the last scope with Backspace", async () => {
    const { user } = await renderHome();
    await user.type(searchBox(), "@");
    expect(screen.getByRole("listbox", { name: "Libraries" })).toBeVisible();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    await user.clear(searchBox());
    await user.click(button("Choose a library"));
    await user.keyboard("{Enter}");
    expect(button("Remove Field notes")).toBeVisible();
    await user.keyboard("{Backspace}");
    expect(screen.queryByRole("button", { name: "Remove Field notes" })).not.toBeInTheDocument();
  });

  it("opens the library menu after CJK text but leaves email addresses intact", async () => {
    const { user } = await renderHome();
    await user.type(searchBox(), "me@lab");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    await user.clear(searchBox());
    await user.type(searchBox(), "关于@field{Enter}");
    expect(button("Remove Field notes")).toBeVisible();
    expect(searchBox()).toHaveValue("关于");
  });
});

describe("Home Search and Ask modes", () => {
  it("keeps both nonempty drafts through mode changes and Switch to Ask from results", async () => {
    const { user } = await renderHome();
    await user.type(searchBox(), "@field{Enter}sampling{Enter}");
    await user.click(mode("Ask"));
    expect(askBox()).toHaveValue("sampling");
    await user.clear(askBox());
    await user.type(askBox(), "Why did the count change?");
    await user.click(button("Remove Field notes"));
    await user.click(mode("Search"));
    expect(searchBox()).toHaveValue("sampling");
    expect(button("Remove Field notes")).toBeVisible();
    await user.type(searchBox(), " log");
    await user.click(button("Switch to Ask"));
    expect(askBox()).toHaveValue("Why did the count change?");
    expect(screen.queryByRole("button", { name: "Remove Field notes" })).not.toBeInTheDocument();
    await user.click(mode("Search"));
    expect(searchBox()).toHaveValue("sampling log");
    await user.click(mode("Ask"));
    expect(askBox()).toHaveValue("Why did the count change?");
    expect(api.createSession).not.toHaveBeenCalled();
  });

  it("reports the 500-character search limit inline, preserves text and counts Unicode characters", async () => {
    const { user } = await renderHome();
    const limit = "a".repeat(499) + "🌱";
    const tooLong = limit + "b";
    fireEvent.change(searchBox(), { target: { value: tooLong } });
    expect(screen.getByRole("alert")).toHaveTextContent("500 characters");
    expect(searchBox()).toHaveAccessibleDescription("Shorten your search to 500 characters or fewer.");
    expect(searchBox()).toHaveAttribute("aria-invalid", "true");
    expect(button("Run search")).toBeDisabled();
    await user.keyboard("{Enter}");
    expect(searchBox()).toHaveValue(tooLong);
    expect(api.homeSearch).not.toHaveBeenCalled();
    await user.click(mode("Ask"));
    expect(askBox()).toHaveValue(tooLong);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await user.click(mode("Search"));
    fireEvent.change(searchBox(), { target: { value: limit } });
    expect(button("Run search")).toBeEnabled();
    await user.keyboard("{Enter}");
    expect(api.homeSearch).toHaveBeenCalledExactlyOnceWith(limit, expect.objectContaining({ expectedWorkspaceId: workspaceId }));
  });

  it("blocks a twenty-first library in both modes before starting a search or creating a conversation", async () => {
    const bases = Array.from({ length: 21 }, (_, i) => makeBase({ id: "lib-" + i, title: "Library " + (i + 1) }));
    const { user } = await renderHome({ bases });
    await user.type(searchBox(), "@{Enter}".repeat(21) + "sampling");
    expect(screen.getByRole("alert")).toHaveTextContent("Choose at most 20 libraries.");
    expect(button("Run search")).toBeDisabled();
    await user.keyboard("{Enter}");
    expect(api.homeSearch).not.toHaveBeenCalled();
    await user.click(mode("Ask"));
    expect(askBox()).toHaveAccessibleDescription("Choose at most 20 libraries.");
    await user.keyboard("{Enter}");
    expect(api.createSession).not.toHaveBeenCalled();
    expect(api.sendMessageStream).not.toHaveBeenCalled();
    expect(askBox()).toHaveValue("sampling");
    await user.click(button("Remove Library 21"));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await user.keyboard("{Enter}");
    await screen.findByText(answer.content);
    expect(api.sendMessageStream.mock.calls[0]![1].knowledgeBaseIds).toEqual(bases.slice(0, 20).map(({ id }) => id));
  });

  it.each([
    { platform: "MacIntel", combo: "⌘↵", modifier: { metaKey: true } },
    { platform: "Win32", combo: "Ctrl+↵", modifier: { ctrlKey: true } },
  ])("switches with $combo on $platform and leaves the draft ready for review", async ({ platform, combo, modifier }) => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue(platform);
    const { user } = await renderHome();
    await user.type(searchBox(), "@field{Enter}sampling");
    expect(searchBox()).toHaveAccessibleDescription(combo + " to switch to Ask");
    fireEvent.keyDown(searchBox(), { key: "Enter", ...modifier });
    expect(mode("Ask")).toHaveAttribute("aria-pressed", "true");
    expect(askBox()).toHaveValue("sampling");
    expect(askBox()).toHaveFocus();
    expect(button("Remove Field notes")).toBeVisible();
    expect(api.homeSearch).not.toHaveBeenCalled();
    expect(api.createSession).not.toHaveBeenCalled();
    expect(api.sendMessageStream).not.toHaveBeenCalled();

    fireEvent.keyDown(askBox(), { key: "Enter", ...modifier });
    expect(await screen.findByText(answer.content)).toBeVisible();
    expect(api.sendMessageStream).toHaveBeenCalledExactlyOnceWith(session.id,
      expect.objectContaining({ content: "sampling", knowledgeBaseIds: [base.id], expectedKnowledgeBaseId: "@home" }),
      expect.any(Function), expect.any(AbortSignal), workspaceId);
  });

  it("switches visibly to Ask when a skill is picked and keeps the text after the command", async () => {
    api.askSkills.mockResolvedValue([{ command: "compare", title: "Compare sources", description: "Compare evidence", budgets: [] }]);
    const { user } = await renderHome();
    await user.type(searchBox(), "/compare sampling sites");
    await user.keyboard("{Home}{ArrowRight>8/}");
    await user.click(await screen.findByRole("option", { name: "Compare sources, /compare" }));
    expect(mode("Ask")).toHaveAttribute("aria-pressed", "true");
    expect(askBox()).toHaveValue("sampling sites");
    expect(button("Remove /compare")).toBeVisible();
    expect(api.homeSearch).not.toHaveBeenCalled();
    expect(api.createSession).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    expect(askBox()).toHaveValue("");
    expect(screen.queryByRole("button", { name: "Remove /compare" })).not.toBeInTheDocument();
  });

  it("uses the selected model and effort and gets Web permission separately for each turn", async () => {
    persistentStorage.setItem(WEB_PREFERENCE_KEY, "on");
    const reads = vi.spyOn(Storage.prototype, "getItem");
    const writes = vi.spyOn(Storage.prototype, "setItem");
    const { user } = await renderHome();
    await user.type(searchBox(), "@field{Enter}sampling");
    await user.click(mode("Ask"));
    expect(button("Choose a library")).toHaveAttribute("title", "Search sources in (@)");
    expect(capTrigger()).toHaveAttribute("aria-label", expect.not.stringContaining("Web search"));
    await user.click(button("Model: Summary"));
    await user.click(screen.getByRole("menuitemradio", { name: "Analysis" }));
    await user.click(button("Thinking effort: High"));
    await user.click(screen.getByRole("menuitemradio", { name: "Low" }));
    const dialog = await openCap(user);
    await user.click(within(dialog).getByRole("switch", { name: "Web search" }));
    expect(within(dialog).getByRole("switch", { name: "Web search" })).toBeChecked();
    expect(askBox()).not.toHaveAccessibleDescription(/Queries and claims may leave your workspace\./);
    expect(within(dialog).getByText(/queries leave workspace/i)).toBeVisible();
    await user.keyboard("{Escape}");
    expect(capTrigger()).toHaveAttribute("aria-label", expect.stringContaining("Web search"));
    await user.type(askBox(), "{Enter}");
    expect(await screen.findByText(answer.content)).toBeVisible();
    expect(api.createSession).toHaveBeenCalledExactlyOnceWith("@home", { selectedSourceIds: [] }, workspaceId);
    expect(api.sendMessageStream.mock.calls[0]![1]).toMatchObject({
      content: "sampling", knowledgeBaseIds: [base.id], model: "Analysis", effort: "low", web: true, approvalMode: "ask", expectedKnowledgeBaseId: "@home",
    });
    const followUp = screen.getByRole("textbox", { name: "Ask a follow-up" });
    expect(screen.getAllByRole("textbox")).toEqual([followUp]);
    expect(capTrigger()).toHaveAttribute("aria-label", expect.not.stringContaining("Web search"));
    expect(button("Model: Analysis")).toBeVisible();
    expect(button("Thinking effort: Low")).toBeVisible();
    await user.type(followUp, "When?{Enter}");
    expect(api.sendMessageStream).toHaveBeenCalledTimes(2);
    expect(api.sendMessageStream.mock.calls[1]![1]).toMatchObject({ content: "When?", knowledgeBaseIds: [base.id], approvalMode: "ask", expectedKnowledgeBaseId: "@home" });
    expect(api.sendMessageStream.mock.calls[1]![1]).not.toHaveProperty("web");
    expect(api.webSearch).not.toHaveBeenCalled();
    expect(reads).not.toHaveBeenCalledWith(WEB_PREFERENCE_KEY);
    expect(writes).not.toHaveBeenCalledWith(WEB_PREFERENCE_KEY, expect.anything());
    expect(persistentStorage.getItem(WEB_PREFERENCE_KEY)).toBe("on");
  });

  it("keeps the failed turn's scope but requires Web consent again and uses current approval mode on Retry", async () => {
    const failed: SessionMessage = { ...question, context: {
      ...question.context, interrupted: "failed",
      askFailure: { hasTrace: false, needsModel: false, options: { knowledgeBaseIds: [base.id], web: true, approvalMode: "auto" } },
    } };
    api.homeSummary.mockResolvedValue(summary({ chats: [chat] }));
    api.session.mockResolvedValue({ ...session, messages: [failed], messageCount: 1 });
    const { user } = await renderHome();
    await user.click(button(/Sampling sites/));
    expect(await screen.findByRole("button", { name: "Remove Field notes" })).toBeVisible();
    expect(capTrigger()).toHaveAttribute("aria-label", expect.not.stringContaining("Web search"));
    await user.click(button("Retry"));
    expect(await screen.findByText(answer.content)).toBeVisible();
    expect(api.sendMessageStream.mock.calls[0]![1]).toMatchObject({ content: question.content, knowledgeBaseIds: [base.id], approvalMode: "ask" });
    expect(api.sendMessageStream.mock.calls[0]![1]).not.toHaveProperty("web");
  });

  it.each(["Back to Home", "focus request"])("restores the submitted query and focus via %s", async (method) => {
    const { user, props, rerender } = await renderHome();
    await user.type(searchBox(), "@field{Enter}sampling{Enter}");
    await user.click(button("Switch to Ask"));
    await user.keyboard("{Enter}");
    await screen.findByText(answer.content);
    await user.type(screen.getByRole("textbox", { name: "Ask a follow-up" }), "Private follow-up");
    const dialog = await openCap(user);
    await user.click(within(dialog).getByRole("switch", { name: "Web search" }));
    await user.keyboard("{Escape}");
    if (method === "Back to Home") await user.click(button("Back to Home"));
    else rerender(<HomePage {...props} focusRequest={1} />);
    expect(searchBox()).toHaveFocus();
    expect(searchBox()).toHaveValue("sampling");
    expect(button("Remove Field notes")).toBeVisible();
    expect(screen.getByRole("region", { name: "Search results" })).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Capabilities:/ })).not.toBeInTheDocument();
    await user.click(mode("Ask"));
    expect(askBox()).toHaveValue("sampling");
    expect(capTrigger()).toHaveAttribute("aria-label", expect.not.stringContaining("Web search"));
  });
});

describe("Home conversation scope", () => {
  it("shows computed checks and checklist reasons in the evidence panel", async () => {
    const computed = {
      id: "total", n: 1, refs: [4], text: "There were two sites.", verdict: "supported",
      computed: true, reason: "",
    };
    const saved: SessionMessage = { ...answer, context: {
      ...answer.context,
      coverage: { status: "complete", considered: 1, checked: 1, unchecked: 0, claims: [computed] },
      checklistFailures: [{ item: "Explain the exclusions", why: "Missing exclusion criteria." }],
    } };
    const { user } = await openThread([question, saved]);
    const evidence = button(/Evidence & checks/);
    expect(evidence).not.toHaveTextContent("verified");
    await user.click(evidence);
    const check = within(screen.getByRole("region", { name: "Answer check" }));
    expect(check.getByText("1 claim matches output")).toBeVisible();
    await user.click(check.getByText("1 checklist item unmet"));
    expect(check.getByText("Explain the exclusions")).toBeVisible();
    expect(check.getByText("Missing exclusion criteria.")).toBeVisible();
  });

  it("repairs a missed checklist item using the current model, effort and library scope", async () => {
    const saved = { ...answer, context: {
      ...answer.context, knowledgeBaseIds: [base.id],
      checklistFailures: [{ item: "Describe site access", why: "Missing access details." }],
    } };
    const { user } = await openThread([question, saved]);
    await user.click(button("Model: Summary"));
    await user.click(screen.getByRole("menuitemradio", { name: "Analysis" }));
    await user.click(button("Thinking effort: High"));
    await user.click(screen.getByRole("menuitemradio", { name: "Low" }));
    await user.click(button("Fix them"));
    expect(api.sendMessageStream).toHaveBeenCalledExactlyOnceWith(session.id, expect.objectContaining({
      content: expect.stringMatching(/verify and fix/i), fixMessageId: saved.id, knowledgeBaseIds: [base.id],
      model: "Analysis", effort: "low", useTools: false, expectedKnowledgeBaseId: "@home",
    }), expect.any(Function), expect.any(AbortSignal), workspaceId);
  });

  it("sends only the reviewed search queries and resumes the paused Home answer with Tools off", async () => {
    const search: ToolApprovalOut = {
      id: "search", sessionId: session.id, knowledgeBaseId: session.knowledgeBaseId, runId: null,
      kind: "web_search", status: "pending", title: "Review searches", summary: "",
      payload: { provider: "Public search", options: { depth: "basic" }, queries: ["skip this", "site counts"] },
      payloadDigest: "original-search",
      batchId: null, createdAt: at, resolvedAt: null,
    };
    const paused = { ...answer, content: "Waiting for review.", context: {
      ...answer.context, pendingApproval: { ...search },
      checklistFailures: [{ item: "Compare sites", why: "Search pending." }],
    } };
    vi.spyOn(toolsApi, "listApprovals").mockResolvedValue([search]);
    const decide = vi.spyOn(toolsApi, "decideApproval").mockResolvedValue({
      ...search, status: "approved", payloadDigest: "reviewed-search",
      payload: { ...search.payload, queries: ["survey counts"] },
    });
    const resume = vi.spyOn(toolsApi, "resumeApprovalStream").mockResolvedValue({
      session: {
        ...session, summary: "", focusChapterId: null, selectedSourceIds: [], pinned: false,
        parentSessionId: null, branchedFromMessageId: null, createdAt: at, updatedAt: at, messageCount: 2,
      },
      userMessage: question, assistantMessage: { ...answer, content: "Comparison complete." },
    });
    const { user } = await openThread([question, paused]);
    expect(capTrigger()).toHaveAttribute("aria-label", expect.not.stringContaining("Tools"));
    expect(screen.queryByRole("button", { name: "Fix them" })).toBeNull();
    await user.click(screen.getByRole("checkbox", { name: "Include query 1" }));
    const query = screen.getByRole("textbox", { name: "Query 2" });
    await user.clear(query);
    await user.type(query, "survey counts");
    await user.click(button("Search & continue"));
    expect(await screen.findByText("Comparison complete.")).toBeVisible();
    expect(decide).toHaveBeenCalledExactlyOnceWith(search.id, "approve", search.payloadDigest, ["survey counts"]);
    expect(resume).toHaveBeenCalledExactlyOnceWith(session.id, search.id, expect.any(Function), expect.any(AbortSignal), workspaceId);
    expect(screen.getAllByText(question.content)).toHaveLength(1);
    expect(api.sendMessageStream).not.toHaveBeenCalled();
  });

  it("switches to Auto mode from the Home approval card and sends approvalMode auto", async () => {
    const search: ToolApprovalOut = {
      id: "search-auto", sessionId: session.id, knowledgeBaseId: session.knowledgeBaseId, runId: null,
      kind: "web_search", status: "pending", title: "Review searches", summary: "",
      payload: { provider: "Public search", options: { depth: "basic" }, queries: ["site counts"] },
      payloadDigest: "auto-search",
      batchId: null, createdAt: at, resolvedAt: null,
    };
    const paused = { ...answer, content: "Waiting for review.", context: { ...answer.context, pendingApproval: { ...search } } };
    vi.spyOn(toolsApi, "listApprovals").mockResolvedValue([search]);
    const decide = vi.spyOn(toolsApi, "decideApproval").mockResolvedValue({ ...search, status: "approved" });
    const resume = vi.spyOn(toolsApi, "resumeApprovalStream").mockResolvedValue({
      session: {
        ...session, summary: "", focusChapterId: null, selectedSourceIds: [], pinned: false,
        parentSessionId: null, branchedFromMessageId: null, createdAt: at, updatedAt: at, messageCount: 2,
      },
      userMessage: question, assistantMessage: { ...answer, content: "Comparison complete." },
    });
    const { user } = await openThread([question, paused]);
    await user.click(button("Search & switch to Auto"));
    expect(await screen.findByText("Comparison complete.")).toBeVisible();
    expect(decide).toHaveBeenCalledExactlyOnceWith(search.id, "approve", search.payloadDigest, ["site counts"], true);
    expect(resume).toHaveBeenCalledExactlyOnceWith(session.id, search.id, expect.any(Function), expect.any(AbortSignal), workspaceId);
    const autoPill = button("Auto-approve on; click to switch to Ask first");
    expect(autoPill).toBeVisible();
    await user.type(followUpBox(), "Follow up{Enter}");
    expect(api.sendMessageStream.mock.calls[0]![1]).toMatchObject({ approvalMode: "auto" });
    await user.click(autoPill);
    expect(screen.queryByRole("button", { name: "Auto-approve on; click to switch to Ask first" })).not.toBeInTheDocument();
  });

  it("closes Evidence on Escape from a follow-up and keeps the draft and its library scope", async () => {
    const scoped = { ...answer, context: { ...answer.context, knowledgeBaseIds: [base.id] } };
    const { user } = await openThread([question, scoped]);
    const toggle = button(/Evidence & checks/);
    await user.click(toggle);
    expect(screen.getByRole("complementary", { name: "Evidence" })).toBeVisible();
    const reply = followUpBox();
    await user.type(reply, "And when?{Escape}");
    expect(screen.queryByRole("complementary", { name: "Evidence" })).not.toBeInTheDocument();
    expect(toggle).toHaveFocus();
    expect(reply).toHaveValue("And when?");
    expect(button("Remove Field notes")).toBeVisible();
    await user.click(button("Clear draft"));
    expect(reply).toHaveValue("");
    await user.keyboard("{Escape}");
    expect(button("Remove Field notes")).toBeVisible();
    await user.type(reply, "When?{Enter}");
    expect(api.sendMessageStream.mock.calls[0]![1].knowledgeBaseIds).toEqual([base.id]);
  });

  it.each([false, true])("reconciles the last answer after an idle follow, respecting explicit scope removal (%s)", async (remove) => {
    const other = makeBase({ id: "other", title: "Second survey" });
    const initial = { ...answer, context: { ...answer.context, knowledgeBaseIds: [base.id] } };
    const saved = { ...answer, id: "later", content: "Saved while opening.", context: { ...answer.context, knowledgeBaseIds: [other.id] } };
    const latest = { ...session, messages: [question, initial, { ...question, id: "q2" }, saved], messageCount: 4 };
    let finish!: (history: typeof latest) => void;
    api.session.mockResolvedValueOnce({ ...session, messages: [question, initial], messageCount: 2 })
      .mockReturnValueOnce(new Promise<typeof latest>((resolve) => { finish = resolve; })).mockResolvedValue(latest);
    api.homeSummary.mockResolvedValue(summary({ chats: [chat] }));
    const { user } = await renderHome({ bases: [base, other] });
    await user.click(button(/Sampling sites/));
    expect(await screen.findByRole("button", { name: "Remove Field notes" })).toBeVisible();
    if (remove) await user.click(button("Remove Field notes"));
    await user.type(followUpBox(), "Unsent");
    await act(async () => { finish(latest); });
    expect(screen.getByText(saved.content)).toBeVisible();
    expect(followUpBox()).toHaveValue("Unsent");
    expect(screen.queryByRole("button", { name: "Remove Field notes" })).not.toBeInTheDocument();
    if (remove) {
      expect(screen.getByText("All libraries")).toBeVisible();
      await user.click(button("Back to Home"));
      await user.click(button(/Sampling sites/));
      expect(await screen.findByText("All libraries")).toBeVisible();
      expect(followUpBox()).toHaveValue("Unsent");
    } else {
      expect(button("Remove Second survey")).toBeVisible();
    }
  });

  it("retries a stopped question against its original library after a later turn changed the scope", async () => {
    const other = makeBase({ id: "other", title: "Second survey" });
    const stopped: SessionMessage = {
      ...question, context: { ...question.context, interrupted: "stopped", knowledgeBaseIds: [base.id] },
    };
    const later = { ...answer, context: { ...answer.context, knowledgeBaseIds: [other.id] } };
    const { user } = await openThread([stopped, { ...question, id: "q2", content: "Next site?" }, later], [base, other]);
    expect(button("Remove Second survey")).toBeVisible();
    await user.click(button("Ask again"));
    expect(api.sendMessageStream).toHaveBeenCalledExactlyOnceWith(session.id, expect.objectContaining({
      content: stopped.content, knowledgeBaseIds: [base.id], expectedKnowledgeBaseId: "@home",
    }), expect.any(Function), expect.any(AbortSignal), workspaceId);
    expect(api.sendMessageStream.mock.calls[0]![1]).not.toHaveProperty("web");
  });

  it("requires a new scope before retrying an older question whose library is unavailable", async () => {
    const stopped: SessionMessage = {
      ...question, context: { ...question.context, interrupted: "stopped", knowledgeBaseIds: ["removed"] },
    };
    const { user, props } = await openThread([stopped, { ...question, id: "q2", content: "Next site?" }, answer]);
    await user.click(button("Ask again"));
    expect(api.sendMessageStream).not.toHaveBeenCalled();
    expect(props.onNotify).toHaveBeenCalledWith(expect.stringContaining("unavailable library"));
    await user.click(button("Edit"));
    expect(followUpBox()).toHaveValue(stopped.content);
  });

  it("disables sending and retrying while filing and opens the filed session once", async () => {
    const stopped: SessionMessage = { ...question, context: { ...question.context, interrupted: "stopped" } };
    let finish!: (filed: { id: string }) => void;
    api.fileSession.mockReturnValueOnce(new Promise<{ id: string }>((resolve) => { finish = resolve; }));
    const { user, props } = await openThread([stopped]);
    await user.type(followUpBox(), "Follow-up");
    expect(button("Send")).toBeEnabled();
    await user.click(button(/^File in a library/));
    await user.click(screen.getByRole("option", { name: /Field notes/ }));
    expect(api.fileSession).toHaveBeenCalledExactlyOnceWith(session.id, base.id, workspaceId);
    expect(button(/^File in a library/)).toBeDisabled();
    expect(button("Send")).toBeDisabled();
    expect(button("Ask again")).toBeDisabled();
    await user.type(followUpBox(), "{Enter}");
    expect(api.sendMessageStream).not.toHaveBeenCalled();
    expect(props.onOpenBase).not.toHaveBeenCalled();
    await act(async () => { finish({ id: session.id }); });
    expect(props.onOpenBase).toHaveBeenCalledExactlyOnceWith(base.id, "ask");
    expect(persistentStorage.getItem("gunther:active-session:field")).toBe(session.id);
    expect(screen.queryByRole("textbox", { name: "Ask a follow-up" })).not.toBeInTheDocument();
  });
});

describe("Home row navigation", () => {
  it("focuses the matched message and returns from a cited source to that conversation only once", async () => {
    const matched: HomeRow = { ...chat, target: { kind: "home_chat", sessionId: session.id, messageId: answer.id } };
    const cited: SessionMessage = { ...answer, citations: [{
      id: "citation", sourceId: "src_1", sourceTitle: paper.title, assertionId: null,
      quote: "Both sites were surveyed.", locator: "p. 4", status: "verified", confidence: 1,
    }] };
    api.session.mockResolvedValue({ ...session, messages: [question, cited], messageCount: 2 });
    api.homeSearch.mockResolvedValue(results({ items: [hit(matched)], countsByKind: { chat: 1 } }));
    api.source.mockResolvedValue(makeSource({ id: "src_1", kind: "paper" }));
    const first = await renderHome();
    await first.user.type(searchBox(), "sampling{Enter}");
    const scroll = vi.spyOn(Element.prototype, "scrollIntoView");
    await first.user.click(button(/Sampling sites/));
    const article = (await screen.findByText(answer.content)).closest("article");
    expect(scroll.mock.contexts).toContain(article);
    expect(screen.getByRole("region", { name: session.title })).toHaveFocus();
    await first.user.click(button("Show evidence 1: Habitat survey"));
    await first.user.click(button("Open source"));
    const item = { type: "source", id: "src_1" };
    expect(first.props.onOpenItem).toHaveBeenCalledExactlyOnceWith(item, [item]);
    first.unmount();

    const second = await renderHome({ resumeSearch: true });
    expect(await screen.findByRole("region", { name: session.title })).toHaveFocus();
    expect(screen.getByText(answer.content)).toBeVisible();
    expect(api.followAnswer).toHaveBeenCalledTimes(2);
    expect(api.followAnswer).toHaveBeenLastCalledWith(session.id, expect.any(Function), expect.any(AbortSignal), workspaceId);
    expect(api.homeSearch).toHaveBeenCalledOnce();
    second.unmount();
    await renderHome({ resumeSearch: true });
    expect(searchBox()).toHaveValue("");
    expect(api.followAnswer).toHaveBeenCalledTimes(2);
  });

  it("opens a Home chat by session ID and sends follow-ups to that thread", async () => {
    api.homeSummary.mockResolvedValue(summary({ chats: [chat] }));
    const { user } = await renderHome();
    expect(api.session).not.toHaveBeenCalled();
    await user.click(button(/Sampling sites/));
    const region = await screen.findByRole("region", { name: session.title });
    expect(region).toHaveFocus();
    const thread = within(region);
    expect(api.session.mock.calls).toEqual([[session.id, workspaceId], [session.id, workspaceId]]);
    expect(api.followAnswer).toHaveBeenCalledExactlyOnceWith(session.id, expect.any(Function), expect.any(AbortSignal), workspaceId);
    expect(thread.getByText(answer.content)).toBeVisible();
    await user.type(thread.getByRole("textbox", { name: "Ask a follow-up" }), "Why?{Enter}");
    expect(api.createSession).not.toHaveBeenCalled();
    expect(api.sendMessageStream).toHaveBeenCalledExactlyOnceWith(session.id,
      expect.objectContaining({ content: "Why?", expectedKnowledgeBaseId: "@home" }), expect.any(Function), expect.any(AbortSignal), workspaceId);
  });

  it("routes library chats and outputs to their exact saved locations", async () => {
    api.homeSummary.mockResolvedValue(summary({ chats: [libraryChat], outputs: [output] }));
    const { props, user } = await renderHome();
    await user.click(button(/Survey method/));
    expect(persistentStorage.getItem("gunther:active-session:field")).toBe("library-chat");
    expect(persistentStorage.getItem("gunther:selected-message:field")).toBe("answer-1");
    expect(props.onOpenBase).toHaveBeenCalledExactlyOnceWith(base.id, "ask");
    expect(api.session).not.toHaveBeenCalled();
    await user.click(button(/Survey slides/));
    expect(props.onOpenActivity).toHaveBeenCalledExactlyOnceWith({
      view: "library", libraryId: base.id, tab: "outputs", conversationId: "talk", typeId: "deck",
      lineageId: "work", artifactId: "version", planId: "plan",
    });
  });

  it("opens library and saved-answer search targets and clears a stale answer selection", async () => {
    const library: HomeRow = {
      ...libraryChat, kind: "library", id: base.id, title: base.title, target: { kind: "library", libraryId: base.id },
    };
    const saved: HomeRow = {
      ...libraryChat, kind: "saved_answer", id: "saved", title: "Saved protocol",
      target: { kind: "saved_answer", libraryId: base.id, unitId: "unit", sessionId: "origin" },
    };
    persistentStorage.setItem("gunther:selected-message:field", "old");
    api.homeSearch.mockResolvedValue(results({ items: [hit(library), hit(saved)], countsByKind: { library: 1, saved_answer: 1 } }));
    const { props, user } = await renderHome();
    await user.type(searchBox(), "sampling{Enter}");
    await user.click(button(/^Field notes/));
    expect(props.onOpenBase).toHaveBeenCalledWith(base.id);
    await user.click(button(/Saved protocol/));
    expect(props.onOpenBase).toHaveBeenLastCalledWith(base.id, "ask");
    expect(persistentStorage.getItem("gunther:active-session:field")).toBe("origin");
    expect(persistentStorage.getItem("gunther:selected-message:field")).toBeNull();
  });

  it.each([
    { title: /Habitat survey/, item: { type: "source", id: "src_1" } },
    { title: /Sampling log/, item: { type: "note", id: "note_1" } },
  ])("opens a $item.type with only the items in result order for the reader", async ({ title, item }) => {
    api.homeSearch.mockResolvedValue(results({
      items: [hit(note), hit(chat), hit(paper)], countsByKind: { note: 1, chat: 1, source: 1 },
    }));
    const { user, props } = await renderHome();
    await user.type(searchBox(), "sampling{Enter}");
    await user.click(button(title));
    expect(props.onOpenItem).toHaveBeenCalledExactlyOnceWith(item, [
      { type: "note", id: "note_1" }, { type: "source", id: "src_1" },
    ]);
  });

  it.each([workspaceId, "wsp_other"])("restores a scoped search only once in the originating workspace on return to %s", async (returnId) => {
    const response = results({ items: [hit(paper)], countsByKind: { source: 1 } });
    api.homeSearch.mockResolvedValue(response);
    const first = await renderHome();
    await first.user.type(searchBox(), "@field{Enter}sampling{Enter}");
    await first.user.click(button("Sources 1"));
    await first.user.type(searchBox(), " extra draft");
    await first.user.click(button(/Habitat survey/));
    first.unmount();

    api.homeSearch.mockClear();
    api.homeSummary.mockResolvedValue(summary({ workspaceId: returnId }));
    const second = await renderHome({ resumeSearch: true, resolveWorkspaceId: vi.fn().mockResolvedValue(returnId) });
    if (returnId === workspaceId) {
      expect(await screen.findByRole("button", { name: "Sources 1", pressed: true })).toBeVisible();
      expect(api.homeSearch).toHaveBeenCalledExactlyOnceWith("sampling", {
        kind: "source", knowledgeBaseIds: [base.id], expectedWorkspaceId: workspaceId, signal: expect.any(AbortSignal),
      });
      expect(searchBox()).toHaveValue("sampling");
      expect(button("Remove Field notes")).toBeVisible();
    } else {
      expect(api.homeSearch).not.toHaveBeenCalled();
      expect(searchBox()).toHaveValue("");
    }
    second.unmount();
    api.homeSearch.mockClear();
    api.homeSummary.mockResolvedValue(summary());
    await renderHome({ resumeSearch: true });
    expect(api.homeSearch).not.toHaveBeenCalled();
    expect(searchBox()).toHaveValue("");
  });

  it("loads the selected key result on demand and opens the source of the chosen passage", async () => {
    const first: KeyResultEvidence = {
      id: "passage-a", sourceId: "src_1", sourceTitle: paper.title, revisionId: "rev_a", blockId: "a",
      regionIds: [], locator: "p. 4", quote: "The first count doubled.",
    };
    const second: KeyResultEvidence = {
      ...first, id: "passage-b", sourceId: "src_2", sourceTitle: "Second survey", revisionId: "rev_b", blockId: "b",
      locator: "p. 6", quote: "There were ten more birds.",
    };
    api.homeSummary.mockResolvedValue(summary({ keyResults: [result] }));
    api.keyResults.mockResolvedValue([{ id: "other", evidence: [] }, { id: "kr_1", evidence: [first, second] }]);
    api.source.mockImplementation(async (id: string) => makeSource({ id, kind: "paper" }));
    api.sourceStructure.mockResolvedValue({ blocks: [] });
    const { user, props } = await renderHome();
    expect(api.keyResults).not.toHaveBeenCalled();
    await user.click(button(/Counts increased/));
    expect(api.keyResults).toHaveBeenCalledExactlyOnceWith(base.id, expect.any(AbortSignal), undefined, workspaceId);
    const panel = within(await screen.findByRole("complementary", { name: "Evidence" }));
    expect(panel.getByText(first.quote)).toBeVisible();
    const passages = within(panel.getByRole("group", { name: "Passages" }));
    await user.click(passages.getByRole("button", { name: "Passage 2 · p. 6" }));
    expect(panel.getByText(second.quote)).toBeVisible();
    await user.click(panel.getByRole("button", { name: "Open source" }));
    const item = { type: "source", id: "src_2" };
    expect(props.onOpenItem).toHaveBeenCalledExactlyOnceWith(item, [item]);
    expect(screen.queryByRole("complementary", { name: "Evidence" })).not.toBeInTheDocument();
  });

  it("refreshes the desk when a checked result loses its evidence", async () => {
    api.homeSummary.mockResolvedValueOnce(summary({ keyResults: [result] }));
    api.keyResults.mockResolvedValue([]);
    const { user, props } = await renderHome();
    await user.click(button(/Counts increased/));
    expect(props.onNotify).toHaveBeenCalledWith("This key result no longer has current evidence.");
    await waitFor(() => expect(screen.queryByText(result.title)).not.toBeInTheDocument());
    expect(api.homeSummary).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("complementary", { name: "Evidence" })).not.toBeInTheDocument();
  });

  it("forwards initialFeedAsk.feedContext on the first turn only and leaves Web off", async () => {
    const { user } = await renderHome({
      initialFeedAsk: {
        workspaceId,
        knowledgeBaseId: null,
        prompt: "Summarize these updates",
        sourceIds: [],
        urls: ["https://example.com/story"],
        feedContext: "Quoted untrusted excerpt data",
      },
    });
    expect(askBox()).toHaveValue("Summarize these updates");
    expect(screen.getByRole("button", { name: "Remove attached feed excerpts" })).toBeVisible();
    await user.click(askBox());
    await user.keyboard("{Enter}");

    await waitFor(() => expect(api.sendMessageStream).toHaveBeenCalledTimes(1));
    const firstPayload = api.sendMessageStream.mock.calls[0]![1];
    expect(firstPayload).toMatchObject({
      content: "Summarize these updates",
      feedContext: "Quoted untrusted excerpt data",
    });
    expect(firstPayload).not.toHaveProperty("web", true);

    await user.type(followUpBox(), "Follow-up question{Enter}");

    await waitFor(() => expect(api.sendMessageStream).toHaveBeenCalledTimes(2));
    const secondPayload = api.sendMessageStream.mock.calls[1]![1];
    expect(secondPayload).not.toHaveProperty("feedContext");
  });

  it("clears feedContext when the user removes the attached chip or clears the draft", async () => {
    const { user } = await renderHome({
      initialFeedAsk: {
        workspaceId,
        knowledgeBaseId: null,
        prompt: "Summarize these updates",
        sourceIds: [],
        urls: ["https://example.com/story"],
        feedContext: "Quoted untrusted excerpt data",
      },
    });
    await user.click(screen.getByRole("button", { name: "Remove attached feed excerpts" }));
    expect(screen.queryByRole("button", { name: "Remove attached feed excerpts" })).not.toBeInTheDocument();

    await user.click(askBox());
    await user.keyboard("{Enter}");
    await waitFor(() => expect(api.sendMessageStream).toHaveBeenCalledTimes(1));
    expect(api.sendMessageStream.mock.calls[0]![1]).not.toHaveProperty("feedContext");
  });

  it("restores pending feedContext on pre-save failure", async () => {
    api.sendMessageStream
      .mockRejectedValueOnce(new Error("Temporary failure"))
      .mockImplementationOnce(async (id: string, input: CreateSessionMessageInput) => ({
        session: { id, knowledgeBaseId: "@home", messageCount: 2 },
        userMessage: { ...question, id: "q-1", content: input.content },
        assistantMessage: { ...answer, id: "a-1" },
      }));
    const { user } = await renderHome({
      initialFeedAsk: {
        workspaceId,
        knowledgeBaseId: null,
        prompt: "Summarize these updates",
        sourceIds: [],
        urls: ["https://example.com/story"],
        feedContext: "Retryable excerpt data",
      },
    });
    await user.click(askBox());
    await user.keyboard("{Enter}");
    await waitFor(() => expect(screen.getByText("Temporary failure")).toBeVisible());
    expect(screen.getByRole("button", { name: "Remove attached feed excerpts" })).toBeVisible();

    await user.click(followUpBox());
    await user.keyboard("{Enter}");
    await waitFor(() => expect(api.sendMessageStream).toHaveBeenCalledTimes(2));
    expect(api.sendMessageStream.mock.calls[1]![1]).toMatchObject({ feedContext: "Retryable excerpt data" });
  });
});
