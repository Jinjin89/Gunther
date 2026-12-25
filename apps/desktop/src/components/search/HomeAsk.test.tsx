import type { KnowledgeSession, SessionMessage } from "@gunther/contracts";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { makeBase, makeSource } from "../../test/fixtures";
import { HomeAsk, type HomeAskProps } from "./HomeAsk";
import { SearchComposer } from "./SearchComposer";

const api = vi.hoisted(() => ({ askSkills: vi.fn().mockResolvedValue([]), source: vi.fn(), captureWeb: vi.fn() }));
vi.mock("../../api", () => ({ knowledgeApi: api }));

const bases = [makeBase({ id: "base_1", title: "Immunology" })];
const at = "2026-09-29T08:00:00Z";
const question: SessionMessage = {
  id: "m1", sessionId: "s", role: "user", content: "Which marker?", citations: [], createdAt: at,
  context: { sourcesConsidered: 1, assertionsConsidered: 0, verifiedAssertions: 0, retrievalMode: "all", responderMode: "model" },
};
const answer: SessionMessage = {
  ...question, id: "m2", role: "assistant", content: "CD3D is a marker [1]. It may be specific [2].",
  context: {
    ...question.context, modelLabel: "Analysis", effortLabel: "High", webSearched: true,
    skill: { name: "compare", title: "Compare sources", version: 1, auto: false },
    steps: [{ tool: "search_library", label: "Searched the library", query: "CD3D", found: 1, error: null }],
    coverage: {
      status: "complete", considered: 2, checked: 2, unchecked: 0,
      claims: [
        { id: "a", n: 1, text: "CD3D is a marker", refs: [1], verdict: "supported", reason: "" },
        { id: "b", n: 2, text: "It may be specific", refs: [2], verdict: "partly", reason: "Specificity was not measured." },
      ],
    },
    searched: [{
      title: "Other markers", kind: "library", sourceId: "src_2", url: null, locator: "p. 5",
      snippet: "A second panel", query: "CD3D", kept: false,
    }],
  },
  citations: [
    { id: "c1", sourceId: "src_1", sourceTitle: "Cell note", assertionId: null, quote: "CD3D marks T cells.", locator: "line 1", status: "verified", confidence: 1 },
    { id: "c2", kind: "web", url: "https://example.org/x", sourceId: "", sourceTitle: "Marker guide", assertionId: null, quote: "CD3D was detected.", locator: "example.org", status: "provisional", confidence: 0 },
  ],
};
const session: KnowledgeSession = {
  id: "s", knowledgeBaseId: "@home", title: "Cell markers", summary: "", focusChapterId: null,
  selectedSourceIds: [], pinned: false, archived: false, parentSessionId: null, branchedFromMessageId: null,
  messages: [question, answer], messageCount: 2, createdAt: at, updatedAt: at,
  brief: { goal: "Compare markers", constraints: [], settled: [], open: [], edited: [], error: null },
};

function FollowUp({ busy, onSubmit, onStop }: { busy: boolean; onSubmit: (text: string) => void; onStop: () => void }) {
  const [value, setValue] = useState("");
  return <SearchComposer mode="ask" inThread busy={busy} onStop={onStop} bases={bases}
    value={value} onValueChange={setValue} onClear={() => setValue("")} onSubmit={() => onSubmit(value)}
    mentionIds={[]} onMentionsChange={vi.fn()} web={false} onWebChange={vi.fn()} />;
}

function renderAsk(overrides: Partial<HomeAskProps> = {}) {
  const onSubmit = vi.fn();
  const onStop = vi.fn();
  const props: HomeAskProps = {
    active: true, session, bases, messages: session.messages, pending: null, live: null, error: null,
    scopeSummary: "All libraries", webUsedInSession: true, workspaceId: "wsp",
    composer: <FollowUp busy={Boolean(overrides.pending)} onSubmit={onSubmit} onStop={onStop} />,
    onAsk: vi.fn(), onNew: vi.fn(), onBackToSearch: vi.fn(), onFile: vi.fn(), onOpenSource: vi.fn(), onNotify: vi.fn(),
    brief: { updating: false, save: vi.fn(), retry: vi.fn() },
    ...overrides,
  };
  return { ...render(<HomeAsk {...props} />), props, onSubmit, onStop };
}

describe("HomeAsk", () => {
  beforeEach(() => {
    window.localStorage.clear();
    api.source.mockResolvedValue(makeSource({ id: "src_1", kind: "note" }));
    api.captureWeb.mockReset();
  });

  it("renders nothing while inactive", () => {
    expect(renderAsk({ active: false }).container).toBeEmptyDOMElement();
  });

  it("places one supplied composer below the thread and offers filing and navigation", async () => {
    const user = userEvent.setup();
    const { props, onSubmit } = renderAsk();
    const region = screen.getByRole("region", { name: session.title });
    expect(region).toHaveFocus();
    const thread = within(region);
    expect(thread.getByRole("heading", { level: 1, name: session.title })).toBeVisible();
    expect(thread.getByText("All libraries")).toBeVisible();
    expect(thread.getByText(question.content)).toBeVisible();
    expect(thread.getByText("Searched the library")).toBeVisible();
    expect(thread.getByText("Analysis · High · Used: Compare sources")).toBeVisible();
    const listen = thread.getByRole("button", { name: "Read aloud" });
    const reply = thread.getByRole("textbox", { name: "Ask a follow-up" });
    expect(screen.getAllByRole("textbox")).toEqual([reply]);
    expect(listen.compareDocumentPosition(reply) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    await user.type(reply, "And its gene?{Enter}");
    expect(onSubmit).toHaveBeenCalledExactlyOnceWith("And its gene?");

    const picker = thread.getByRole("button", { name: /^File in a library/ });
    await user.click(picker);
    const libraries = screen.getByRole("listbox", { name: "File in a library" });
    await user.click(within(libraries).getByRole("option", { name: /Immunology/ }));
    expect(props.onFile).toHaveBeenCalledExactlyOnceWith("base_1");
    expect(picker).toHaveFocus();
    await user.click(thread.getByRole("button", { name: "New" }));
    expect(props.onNew).toHaveBeenCalledOnce();
    await user.click(thread.getByRole("button", { name: "Back to Home" }));
    expect(props.onBackToSearch).toHaveBeenCalledOnce();
  });

  it("opens the selected answer's checks, cited sources, other searches and brief", async () => {
    const user = userEvent.setup();
    const later: SessionMessage = { ...answer, id: "m4", content: "A clarification.", context: question.context, citations: [] };
    const messages = [...session.messages, { ...question, id: "m3" }, later];
    renderAsk({ messages, session: { ...session, messages, messageCount: messages.length } });
    const toggle = screen.getByRole("button", { name: /Evidence & checks.*1 verified · 1 flagged · 2 sources/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    await user.click(toggle);
    const panel = screen.getByRole("complementary", { name: "Evidence" });
    const evidence = within(panel);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle).toHaveAttribute("aria-controls", panel.id);
    const checks = evidence.getByRole("region", { name: "Answer check" });
    await user.click(within(checks).getByText(/1 of 2 claims verified/));
    expect(within(checks).getByText("Specificity was not measured.")).toBeVisible();
    const cited = within(evidence.getByRole("region", { name: "Cited sources" }));
    expect(cited.getByText("Cell note")).toBeVisible();
    expect(cited.getByText("Marker guide")).toBeVisible();
    expect(evidence.getByRole("region", { name: "Brief" })).toHaveTextContent("Compare markers");
    await user.click(evidence.getByText("Also searched"));
    expect(evidence.getByText("Other markers")).toBeVisible();
    await user.click(evidence.getByRole("button", { name: "Close evidence" }));
    expect(panel).not.toBeInTheDocument();
    expect(toggle).toHaveFocus();
  });

  it("opens an inline citation at its saved passage and routes to the source", async () => {
    const user = userEvent.setup();
    const { props } = renderAsk();
    await user.click(screen.getByRole("button", { name: "Inspect citation 1" }));
    const evidence = within(screen.getByRole("complementary", { name: "Evidence" }));
    expect(evidence.getByText("CD3D marks T cells.")).toBeVisible();
    await user.click(evidence.getByRole("button", { name: "Open source" }));
    expect(props.onOpenSource).toHaveBeenCalledExactlyOnceWith({ type: "source", id: "src_1" });
    expect(screen.queryByRole("complementary", { name: "Evidence" })).not.toBeInTheDocument();
  });

  it("retries a web citation from its passage with the original Inbox capture ID and workspace", async () => {
    const user = userEvent.setup();
    api.captureWeb.mockRejectedValueOnce(new Error("Page unavailable"))
      .mockResolvedValueOnce({ importResult: { source: { id: "saved-guide" } }, note: null });
    const otherPage = { ...answer.citations[1]!, id: "c3", url: "https://example.org/y", sourceTitle: "Marker table" };
    const messages = [question, { ...answer, citations: [...answer.citations, otherPage] }];
    const thread = { messages, session: { ...session, messages } };
    const first = renderAsk(thread);
    const capture = "Capture page to Inbox: Marker guide";
    expect(screen.getAllByRole("button", { name: /^Capture page to Inbox:/ })).toHaveLength(2);
    await user.click(screen.getByRole("button", { name: capture }));
    expect(first.props.onNotify).toHaveBeenCalledWith("Page unavailable");
    const [input, workspace] = api.captureWeb.mock.calls[0]!;
    expect(workspace).toBe("wsp");
    expect(input).toStrictEqual({ url: "https://example.org/x", title: "Marker guide", clientCaptureId: expect.any(String) });
    expect(input).not.toHaveProperty("knowledgeBaseId");
    const original = { ...input };

    first.unmount();
    const { props } = renderAsk(thread);
    const sources = within(screen.getByRole("list", { name: "Sources cited" }));
    await user.click(sources.getByRole("button", { name: "Show evidence 2: Marker guide" }));
    const evidence = within(screen.getByRole("complementary", { name: "Evidence" }));
    expect(evidence.getByRole("link", { name: "Open example.org" })).toHaveAttribute("href", input.url);
    const retry = evidence.getByRole("button", { name: capture });
    expect(retry).toHaveAttribute("title", "Retry capture to Inbox");
    await user.click(retry);
    expect(api.captureWeb).toHaveBeenCalledTimes(2);
    expect(api.captureWeb.mock.calls[1]).toStrictEqual([original, workspace]);
    expect(props.onNotify).toHaveBeenLastCalledWith("Page captured to Inbox.");
    expect(evidence.getByRole("button", { name: "Captured to Inbox: Marker guide" })).toBeDisabled();
    await user.click(evidence.getByRole("button", { name: "Close evidence" }));
    expect(sources.getByRole("button", { name: "Captured to Inbox: Marker guide" })).toBeDisabled();
    expect(sources.getByRole("button", { name: "Capture page to Inbox: Marker table" })).toBeEnabled();
  });

  it("remembers a pending and saved Inbox capture by workspace and page across remounts until trashed", async () => {
    const user = userEvent.setup();
    const saved = { importResult: { source: { id: "captured-page" } }, note: null };
    let finish!: (result: typeof saved) => void;
    api.captureWeb.mockReturnValueOnce(new Promise<typeof saved>((resolve) => { finish = resolve; }));
    const first = renderAsk({ workspaceId: "first" });
    await user.click(screen.getByRole("button", { name: "Capture page to Inbox: Marker guide" }));
    first.unmount();

    const samePage = { ...answer.citations[1]!, sourceTitle: "Other heading", url: "https://example.org/x#section" };
    const messages = [question, { ...answer, citations: [answer.citations[0]!, samePage] }];
    const reopened = renderAsk({ workspaceId: "first", messages, session: { ...session, messages } });
    expect(screen.getByRole("button", { name: "Capturing…: Other heading" })).toBeDisabled();
    await act(async () => { finish(saved); });
    expect(screen.getByRole("button", { name: "Captured to Inbox: Other heading" })).toBeDisabled();
    reopened.unmount();

    const again = renderAsk({ workspaceId: "first" });
    const captured = screen.getByRole("button", { name: "Captured to Inbox: Marker guide" });
    expect(captured).toBeDisabled();
    await user.click(captured);
    expect(api.captureWeb).toHaveBeenCalledOnce();
    again.unmount();
    const different = renderAsk({ workspaceId: "second" });
    expect(screen.getByRole("button", { name: "Capture page to Inbox: Marker guide" })).toBeEnabled();
    different.unmount();
    window.dispatchEvent(new CustomEvent("gunther:sources-updated", { detail: { trashedSourceId: saved.importResult.source.id } }));
    renderAsk({ workspaceId: "first" });
    expect(screen.getByRole("button", { name: "Capture page to Inbox: Marker guide" })).toBeEnabled();
  });

  it("keeps Inbox capture disabled until the workspace is known", () => {
    renderAsk({ workspaceId: null });
    expect(screen.getByRole("button", { name: "Capture page to Inbox: Marker guide" })).toBeDisabled();
  });

  it("returns an interrupted question to the follow-up composer for editing and preserves retry options", async () => {
    const user = userEvent.setup();
    const options = { knowledgeBaseIds: ["base_1"], skill: "compare" };
    const failed: SessionMessage = { ...question, context: {
      ...question.context, interrupted: "failed", askFailure: { options, needsModel: false, hasTrace: false },
    } };
    const { props, onSubmit } = renderAsk({ messages: [failed], session: { ...session, messages: [failed], messageCount: 1 } });
    await user.click(screen.getByRole("button", { name: "Edit" }));
    const draft = screen.getByRole("textbox", { name: "Ask a follow-up" });
    expect(draft).toHaveFocus();
    expect(draft).toHaveValue(failed.content);
    expect(onSubmit).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(props.onAsk).toHaveBeenCalledExactlyOnceWith(failed.content, options);
  });

  it("keeps Stop in the composer and disables filing while answering", async () => {
    const { onStop } = renderAsk({ pending: "Why?", live: { steps: [], text: "" } });
    expect(screen.getByText("Answering…")).toBeVisible();
    expect(screen.getByRole("button", { name: /^File in a library/ })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(onStop).toHaveBeenCalledOnce();
  });

  it("disables filing before a first message is saved", () => {
    renderAsk({ session: null, messages: [] });
    expect(screen.getByText("New conversation")).toBeVisible();
    expect(screen.getByRole("button", { name: /^File in a library/ })).toBeDisabled();
  });
});
