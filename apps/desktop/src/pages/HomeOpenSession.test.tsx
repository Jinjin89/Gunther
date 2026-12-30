import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { persistentStorage } from "../persistentStorage";
import { makeBase } from "../test/fixtures";
import { HomePage } from "./HomePage";
import { OPEN_HOME_SESSION_KEY } from "./useHomeAsk";

const api = vi.hoisted(() => ({
  homeSummary: vi.fn().mockResolvedValue({
    workspaceId: "wsp", chats: [], outputs: [], captures: [], keyResults: [], issues: [],
    inbox: { total: 0, unfiled: 0, needsReview: 0, latestTitle: null },
  }),
  health: vi.fn().mockResolvedValue({ webSearchMode: "tavily" }),
  askSkills: vi.fn().mockResolvedValue([]),
  modelMenu: vi.fn().mockResolvedValue(null),
  session: vi.fn(),
  followAnswer: vi.fn().mockResolvedValue(null),
}));
vi.mock("../api", () => ({ knowledgeApi: api, AnswerStoppedError: class extends Error {} }));

const base = makeBase({ id: "field", title: "Field notes" });

function renderHome(resolveWorkspaceId: () => Promise<string>) {
  render(<StrictMode>
    <HomePage bases={[base]} inboxCount={0} onCapture={vi.fn()} onOpenBase={vi.fn()}
      onOpenNote={vi.fn()} onCreateBase={vi.fn()} onOpenInbox={vi.fn()}
      onNotify={vi.fn()} resolveWorkspaceId={resolveWorkspaceId} />
  </StrictMode>);
}

describe("Activity opens a Home conversation", () => {
  beforeEach(() => {
    window.localStorage.clear();
    vi.clearAllMocks();
    api.session.mockImplementation(async (id: string) => ({
      id, knowledgeBaseId: "@home", title: "Sampling sites", archived: false,
      messages: [{
        id: "answer", sessionId: id, role: "assistant", content: "Two sites were surveyed.", citations: [],
        context: { knowledgeBaseIds: [base.id], webSearched: true }, createdAt: "2026-10-12T10:00:00Z",
      }],
    }));
  });

  it.each(["before mount", "while visible"])("consumes a handoff %s once and restores the thread's scope", async (when) => {
    const user = userEvent.setup();
    const id = "ses_9";
    let identify!: (id: string) => void;
    const workspace = new Promise<string>((resolve) => { identify = resolve; });
    const resolveWorkspaceId = vi.fn(() => workspace);
    if (when === "before mount") persistentStorage.setItem(OPEN_HOME_SESSION_KEY, id);
    renderHome(resolveWorkspaceId);
    await screen.findByRole("textbox", { name: "Search your workspace" });
    expect(resolveWorkspaceId).toHaveBeenCalledOnce();
    expect(api.session).not.toHaveBeenCalled();
    if (when === "before mount") expect(persistentStorage.getItem(OPEN_HOME_SESSION_KEY)).toBe(id);
    await act(async () => { identify("wsp"); });
    if (when === "while visible") {
      expect(api.session).not.toHaveBeenCalled();
      act(() => {
        persistentStorage.setItem(OPEN_HOME_SESSION_KEY, id);
        window.dispatchEvent(new CustomEvent(OPEN_HOME_SESSION_KEY, { detail: { sessionId: id } }));
      });
    }

    const region = await screen.findByRole("region", { name: "Sampling sites" });
    expect(region).toHaveFocus();
    const thread = within(region);
    expect(thread.getByRole("heading", { level: 1, name: "Sampling sites" })).toBeVisible();
    expect(thread.getByText("Two sites were surveyed.")).toBeVisible();
    expect(await thread.findByRole("button", { name: "Remove Field notes" })).toBeVisible();
    await user.click(thread.getByRole("button", { name: /^Capabilities:/ }));
    const capDialog = screen.getByRole("dialog", { name: "Capabilities and permissions" });
    expect(within(capDialog).getByRole("switch", { name: "Web search" })).not.toBeChecked();
    await user.keyboard("{Escape}");
    expect(screen.getAllByRole("textbox")).toEqual([thread.getByRole("textbox", { name: "Ask a follow-up" })]);
    expect(api.session.mock.calls).toEqual([[id, "wsp"], [id, "wsp"]]);
    expect(api.followAnswer).toHaveBeenCalledExactlyOnceWith(id, expect.any(Function), expect.any(AbortSignal), "wsp");
    expect(persistentStorage.getItem(OPEN_HOME_SESSION_KEY)).toBeNull();

    await user.click(thread.getByRole("button", { name: "Back to Home" }));
    expect(screen.getByRole("textbox", { name: "Search your workspace" })).toHaveFocus();
    expect(screen.queryByRole("button", { name: "Remove Field notes" })).not.toBeInTheDocument();
  });
});
