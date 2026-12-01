import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { makeBase } from "../../test/fixtures";
import { HomeAsk } from "./HomeAsk";

afterEach(() => vi.restoreAllMocks());

const noop = () => undefined;
const baseProps = {
  bases: [makeBase({ id: "base_1", title: "Immunology" })],
  messages: [],
  pending: null,
  live: null,
  error: null,
  active: false,
  onAsk: noop,
  onCancel: noop,
  onClose: noop,
  onNew: noop,
  onFile: noop,
  onOpenSource: noop,
};

describe("HomeAsk", () => {
  it.each(["What marks T cells?", "CD3D", "资料整理"])("offers Ask Gunther for %s", async (query) => {
    const onAsk = vi.fn();
    render(<HomeAsk {...baseProps} query={query} onAsk={onAsk} />);
    await userEvent.click(screen.getByRole("button", { name: /Ask Gunther/ }));
    expect(onAsk).toHaveBeenCalledExactlyOnceWith(query);
  });

  it("omits the offer until the search has text", () => {
    render(<HomeAsk {...baseProps} query=" " />);
    expect(screen.queryByRole("button", { name: /Ask Gunther/ })).not.toBeInTheDocument();
  });

  it.each([["MacIntel", "⌘↵"], ["Linux x86_64", "Ctrl+↵"]])("shows the Ask shortcut for %s", (platform, combo) => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue(platform);
    render(<HomeAsk {...baseProps} query="CD3D" />);
    const offer = screen.getByRole("button", { name: /Ask Gunther/ });
    expect(within(offer).getByText(combo, { selector: "kbd" })).toBeVisible();
  });

  it("shows the conversation, takes a follow-up and files it in a library", async () => {
    const onAsk = vi.fn();
    const onFile = vi.fn();
    const at = "2026-09-29T08:00:00Z";
    const context = { sourcesConsidered: 1, assertionsConsidered: 0, verifiedAssertions: 0, retrievalMode: "all" as const, responderMode: "model" as const, steps: [{ tool: "search_library" as const, label: "Searched your library for “CD3D”", query: "CD3D", found: 1, error: null }] };
    render(<HomeAsk {...baseProps} active query="" onAsk={onAsk} onFile={onFile} messages={[
      { id: "m1", sessionId: "s", role: "user", content: "Which marker?", citations: [], context, createdAt: at },
      { id: "m2", sessionId: "s", role: "assistant", content: "CD3D [1].", context, createdAt: at, citations: [
        { id: "c1", sourceId: "src_1", sourceTitle: "Cell note", assertionId: null, quote: "q", locator: "line 1", status: "provisional", confidence: 0 },
        { id: "c2", kind: "web", url: "https://example.org/x", sourceId: "", sourceTitle: "A page", assertionId: null, quote: "q", locator: "example.org", status: "provisional", confidence: 0 },
      ] },
    ]} />);
    expect(screen.getByText("Which marker?")).toBeInTheDocument();
    expect(screen.getByText("Searched your library for “CD3D”")).toBeInTheDocument();
    // A source opens its evidence at the right, with the way out to the page below it.
    await userEvent.click(screen.getByRole("button", { name: /Show evidence 2: A page/ }));
    expect(screen.getByRole("complementary", { name: "Evidence" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Open example\.org/ })).toHaveAttribute("href", "https://example.org/x");
    await userEvent.click(screen.getByRole("button", { name: "Close evidence" }));
    expect(screen.queryByRole("complementary", { name: "Evidence" })).toBeNull();
    await userEvent.type(screen.getByRole("textbox", { name: "Ask a follow-up" }), "And its gene?{Enter}");
    expect(onAsk).toHaveBeenCalledWith("And its gene?");
    const picker = screen.getByRole("button", { name: /^File in a library/ });
    await userEvent.click(picker);
    const libraries = screen.getByRole("listbox", { name: "File in a library" });
    await userEvent.click(within(libraries).getByRole("option", { name: /Immunology/ }));
    expect(onFile).toHaveBeenCalledExactlyOnceWith("base_1");
    expect(picker).toHaveFocus();
  });

  it("can be stopped while it is answering", async () => {
    const onCancel = vi.fn();
    render(<HomeAsk {...baseProps} active query="" pending="Why?" live={{ steps: [], text: "" }} onCancel={onCancel} />);
    expect(screen.getByRole("button", { name: /^File in a library/ })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(onCancel).toHaveBeenCalledOnce();
  });

  it("disables filing for a new conversation before any messages are saved", () => {
    render(<HomeAsk {...baseProps} active query="" />);
    expect(screen.getByRole("button", { name: /^File in a library/ })).toBeDisabled();
  });

  it("says it is answering, and brings the search results back on request", async () => {
    const onToggle = vi.fn();
    render(<HomeAsk {...baseProps} active query="" pending="Why?" live={{ steps: [], text: "" }} results={{ open: false, onToggle }} />);
    expect(screen.getByText("Answering…")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Search results" }));
    expect(onToggle).toHaveBeenCalledOnce();
  });
});
