import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { forgetAskSkills } from "../components/search/skills";
import { HomePage } from "./HomePage";
import { ANSWER_STYLE_KEY } from "../models/askModel";

const api = vi.hoisted(() => ({
  homeSummary: vi.fn(),
  homeSearch: vi.fn(),
  health: vi.fn(),
  modelMenu: vi.fn(),
  askSkills: vi.fn(),
  createSession: vi.fn(),
  sendMessageStream: vi.fn(),
  refreshBrief: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), knowledgeApi: api }));
vi.mock("../speech/readAloud", async (importOriginal) => ({ ...(await importOriginal<typeof import("../speech/readAloud")>()), readAloud: { auto: vi.fn(), focusSession: vi.fn() } }));

const skills = [{ command: "research", title: "Deep research", description: "Research a question in depth.", budgets: ["standard", "deep"] }];
const context = { sourcesConsidered: 0, assertionsConsidered: 0, verifiedAssertions: 0, retrievalMode: "all", responderMode: "model", modelLabel: "DeepSeek", skill: { name: "research", version: 1, title: "Deep research", auto: false } };
const turn = (research: object | null, content: string, first = 1) => ({
  session: { id: "ses_home", knowledgeBaseId: "@home", title: "Research options", messageCount: first + 1 },
  userMessage: { id: `m${first}`, sessionId: "ses_home", role: "user", content: "Compare the options.", citations: [], context: {}, createdAt: "2026-10-02T08:00:00.000Z" },
  assistantMessage: { id: `m${first + 1}`, sessionId: "ses_home", role: "assistant", content, citations: [], context: { ...context, research }, createdAt: "2026-10-02T08:00:01.000Z" },
});
const asking = { state: "asking", budget: "deep", used: { searches: 0, reads: 0 }, limits: { searches: 16, reads: 8 }, coreQuestion: "", doneWhen: "" };

const renderHome = () => render(<HomePage bases={[]} inboxCount={0} onCapture={vi.fn()} onOpenBase={vi.fn()}
  onOpenNote={vi.fn()} onCreateBase={vi.fn()} onOpenInbox={vi.fn()} onNotify={vi.fn()}
  resolveWorkspaceId={vi.fn().mockResolvedValue("wsp")} />);
async function selectResearch(user: ReturnType<typeof userEvent.setup>) {
  await user.type(screen.getByRole("textbox", { name: "Search your workspace" }), "/research");
  await screen.findByRole("option", { name: "Deep research, /research" });
  await user.keyboard("{Enter}");
  const modes = within(screen.getByRole("group", { name: "Home mode" }));
  expect(modes.getByRole("button", { name: "Ask" })).toHaveAttribute("aria-pressed", "true");
  const question = screen.getByRole("textbox", { name: "Ask Gunther" });
  expect(question).toHaveValue("");
  expect(question).toHaveFocus();
  expect(api.homeSearch).not.toHaveBeenCalled();
  expect(api.createSession).not.toHaveBeenCalled();
  return question;
}

describe("research from Home", () => {
  beforeEach(() => {
    window.localStorage.clear();
    forgetAskSkills();
    Object.values(api).forEach((mock) => mock.mockReset());
    api.homeSummary.mockResolvedValue({
      workspaceId: "wsp", chats: [], outputs: [], captures: [], keyResults: [], issues: [],
      inbox: { total: 0, unfiled: 0, needsReview: 0, latestTitle: null },
    });
    api.health.mockResolvedValue({ webSearchMode: "tavily" });
    api.modelMenu.mockResolvedValue(null);
    api.askSkills.mockResolvedValue(skills);
    api.refreshBrief.mockResolvedValue({ goal: "", constraints: [], settled: [], open: [], edited: [], error: null });
    api.createSession.mockResolvedValue({ id: "ses_home", knowledgeBaseId: "@home", messages: [], messageCount: 0 });
  });

  it("asks with the depth chosen", async () => {
    window.localStorage.setItem(ANSWER_STYLE_KEY, "academic");
    const user = userEvent.setup();
    api.sendMessageStream.mockResolvedValue(turn(null, "An answer."));
    renderHome();
    expect(screen.queryByRole("combobox", { name: "Answer style" })).not.toBeInTheDocument();
    const question = await selectResearch(user);
    await user.click(await screen.findByRole("button", { name: "Deep" }));
    await user.type(question, "Compare the options.{Enter}");
    expect(await screen.findByText("An answer.")).toBeVisible();
    expect(api.sendMessageStream).toHaveBeenCalledExactlyOnceWith("ses_home", expect.objectContaining({
      content: "Compare the options.", skill: "research", budget: "deep", style: "academic", expectedKnowledgeBaseId: "@home",
    }), expect.any(Function), expect.any(AbortSignal), "wsp");
  });

  it("puts the research chip back, at the same depth, when it asked something first", async () => {
    const user = userEvent.setup();
    api.sendMessageStream.mockResolvedValueOnce(turn(asking, "Which options?")).mockResolvedValue(turn({ ...asking, state: "done" }, "Done.", 3));
    renderHome();
    const question = await selectResearch(user);
    await user.click(await screen.findByRole("button", { name: "Deep" }));
    await user.type(question, "Compare the options.{Enter}");
    expect(await screen.findByText("Which options?")).toBeVisible();
    const thread = within(screen.getByRole("region", { name: "Research options" }));
    const reply = thread.getByRole("textbox", { name: "Ask a follow-up" });
    expect(screen.getAllByRole("textbox")).toEqual([reply]);
    expect(screen.queryByRole("group", { name: "Home mode" })).not.toBeInTheDocument();
    expect(await thread.findByRole("button", { name: "Remove /research" })).toBeVisible();
    expect(await thread.findByRole("button", { name: "Deep" })).toHaveAttribute("aria-pressed", "true");
    await user.type(reply, "Cool roofs and green roofs");
    await user.click(thread.getByRole("button", { name: "Send" }));
    expect(await thread.findByText("Done.")).toBeVisible();
    expect(api.createSession).toHaveBeenCalledExactlyOnceWith("@home", { selectedSourceIds: [] }, "wsp");
    expect(api.sendMessageStream).toHaveBeenCalledTimes(2);
    expect(api.sendMessageStream).toHaveBeenLastCalledWith("ses_home", expect.objectContaining({
      content: "Cool roofs and green roofs", skill: "research", budget: "deep", expectedKnowledgeBaseId: "@home",
    }), expect.any(Function), expect.any(AbortSignal), "wsp");
    expect(thread.queryByRole("button", { name: "Remove /research" })).not.toBeInTheDocument();
  });

  it("leaves the chip off after a research answer that did not ask", async () => {
    const user = userEvent.setup();
    api.sendMessageStream.mockResolvedValue(turn({ ...asking, state: "done" }, "An answer."));
    renderHome();
    const question = await selectResearch(user);
    await user.type(question, "Compare the options.{Enter}");
    expect(await screen.findByText("An answer.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Remove /research" })).not.toBeInTheDocument();
  });
});
