import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { makeBase, makeInboxItem, makeTrashItem } from "../test/fixtures";
import { InboxPageV3 } from "./InboxPage";

const api = vi.hoisted(() => ({
  inbox: vi.fn(),
  fileSource: vi.fn(),
  fileNote: vi.fn(),
  updateSourceAssertionStatuses: vi.fn(),
  trashSource: vi.fn(),
  trashNote: vi.fn(),
}));

vi.mock("../api", () => ({
  knowledgeApi: api,
}));

const bases = [
  makeBase({ id: "biology", title: "Biology" }),
  makeBase({ id: "computing", title: "Computing" }),
];

const unfiled = makeInboxItem();
const sourceReview = makeInboxItem({
  id: "review-source",
  state: "needs_review",
  title: "Candidate findings",
  sourceId: "source-review",
  assertionCount: 2,
  knowledgeBases: [{ id: "biology", title: "Biology" }],
});

const renderInbox = (overrides: Partial<React.ComponentProps<typeof InboxPageV3>> = {}) => {
  const props: React.ComponentProps<typeof InboxPageV3> = {
    bases,
    onOpenBase: vi.fn(),
    onOpenNote: vi.fn(),
    onCapture: vi.fn(),
    onCountChange: vi.fn(),
    onNotify: vi.fn(),
    ...overrides,
  };
  return { ...render(<InboxPageV3 {...props} />), props };
};

describe("InboxPageV3", () => {
  beforeEach(() => {
    api.inbox.mockResolvedValue([unfiled, sourceReview]);
    api.fileSource.mockResolvedValue({});
    api.fileNote.mockResolvedValue({});
    api.updateSourceAssertionStatuses.mockResolvedValue([]);
  });

  it("separates what needs organizing from what needs review", async () => {
    const user = userEvent.setup();
    const { props } = renderInbox();

    expect(await screen.findByText("Unsorted lecture")).toBeVisible();
    expect(screen.getByText("Candidate findings")).toBeVisible();
    expect(props.onCountChange).toHaveBeenLastCalledWith(2);

    expect(screen.getByRole("button", { name: /Needs attention\s*2/i })).toBeVisible();
    expect(screen.getByRole("button", { name: /To organize\s*1/i })).toBeVisible();
    expect(screen.getByRole("button", { name: /To review\s*1/i })).toBeVisible();
    // Saved answers are not reviewed here, so there is nothing to hold aside.
    expect(screen.queryByRole("button", { name: /Held/i })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /To review\s*1/i }));
    expect(screen.getByText("Candidate findings")).toBeVisible();
    expect(screen.queryByText("Unsorted lecture")).not.toBeInTheDocument();
  });

  it("files a source to the explicitly selected knowledge base and refreshes the inbox", async () => {
    const user = userEvent.setup();
    const onNotify = vi.fn();
    const updated = vi.fn();
    window.addEventListener("gunther:sources-updated", updated);
    const { props } = renderInbox({ onNotify });

    await screen.findByText("Unsorted lecture");
    await user.click(screen.getByRole("button", { name: /File to library: Biology/i }));
    await user.click(screen.getByRole("option", { name: /Computing/ }));
    await user.click(screen.getByRole("button", { name: /File source/i }));

    await waitFor(() => expect(api.fileSource).toHaveBeenCalledWith("source-1", "computing"));
    expect(api.inbox).toHaveBeenCalledTimes(2);
    expect(updated).toHaveBeenCalledOnce();
    expect(onNotify).toHaveBeenCalledWith("Filed “Unsorted lecture”. Any AI suggestions remain here for review.");
    expect(props.onOpenBase).not.toHaveBeenCalled();
    window.removeEventListener("gunther:sources-updated", updated);
  });

  it("records a grounded claim decision through the source review contract", async () => {
    const user = userEvent.setup();
    const onNotify = vi.fn();
    renderInbox({ onNotify });

    await screen.findByText("Candidate findings");
    await user.click(screen.getByRole("button", { name: /Accept 2/i }));

    await waitFor(() => expect(api.updateSourceAssertionStatuses).toHaveBeenCalledWith("source-review", {
      status: "verified",
      reason: "Accepted from unified Inbox",
    }));
    expect(api.inbox).toHaveBeenCalledTimes(2);
    expect(onNotify).toHaveBeenCalledWith("Claims accepted as trusted knowledge.");
  });

  it("opens any row as its own page, with the visible list as the J / K queue", async () => {
    const user = userEvent.setup();
    const onOpenItem = vi.fn();
    renderInbox({ onOpenItem });

    await user.click(await screen.findByRole("button", { name: "Candidate findings" }));
    expect(onOpenItem).toHaveBeenCalledWith(
      { type: "source", id: "source-review" },
      [{ type: "source", id: "source-1" }, { type: "source", id: "source-review" }],
    );
  });

  it("opens library creation from an unfiled capture without filing it", async () => {
    const onCreateBase = vi.fn();
    renderInbox({ bases: [], onCreateBase });

    await userEvent.click(await screen.findByRole("button", { name: "New library" }));
    expect(onCreateBase).toHaveBeenCalledOnce();
    expect(screen.getByRole("button", { name: "File source" })).toBeDisabled();
  });

  it("moves between rows with J and K and opens the focused row with Enter", async () => {
    const user = userEvent.setup();
    const onOpenItem = vi.fn();
    renderInbox({ onOpenItem });

    await screen.findByText("Unsorted lecture");
    await user.keyboard("j");
    expect(screen.getByRole("button", { name: "Unsorted lecture" })).toHaveFocus();
    await user.keyboard("j");
    expect(screen.getByRole("button", { name: "Candidate findings" })).toHaveFocus();
    await user.keyboard("k");
    expect(screen.getByRole("button", { name: "Unsorted lecture" })).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(onOpenItem).toHaveBeenCalledWith({ type: "source", id: "source-1" }, expect.any(Array));
  });

  it("returns focus to the row an item was opened from", async () => {
    renderInbox({ onOpenItem: vi.fn(), focusItemKey: "source:source-review" });
    await waitFor(() => expect(screen.getByRole("button", { name: "Candidate findings" })).toHaveFocus());
  });

  it("moves a capture to Trash from its row", async () => {
    api.trashSource.mockResolvedValue(makeTrashItem({ id: unfiled.sourceId!, title: unfiled.title }));
    const onTrashed = vi.fn();
    renderInbox({ onTrashed });
    await userEvent.click(await screen.findByRole("button", { name: `Move “${unfiled.title}” to Trash` }));
    expect(api.trashSource).toHaveBeenCalledWith(unfiled.sourceId);
    await waitFor(() => expect(onTrashed).toHaveBeenCalledWith(expect.objectContaining({ title: unfiled.title })));
    await waitFor(() => expect(api.inbox).toHaveBeenCalledTimes(2));
  });

  it("moves the focused row to Trash with ⌘⌫", async () => {
    api.trashSource.mockResolvedValue(makeTrashItem({ id: sourceReview.sourceId!, title: sourceReview.title }));
    renderInbox({ onTrashed: vi.fn() });
    const open = await screen.findByRole("button", { name: sourceReview.title });
    open.focus();
    await userEvent.keyboard("{Control>}{Meta>}{Backspace}{/Meta}{/Control}");
    await waitFor(() => expect(api.trashSource).toHaveBeenCalledWith(sourceReview.sourceId));
  });

  it("surfaces service failure and recovers through an explicit retry", async () => {
    const user = userEvent.setup();
    api.inbox.mockRejectedValueOnce(new Error("Local service is offline")).mockResolvedValueOnce([]);
    const { props } = renderInbox();

    expect(await screen.findByText("Inbox is temporarily unavailable")).toBeVisible();
    expect(screen.getByText("Local service is offline")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Retry" }));

    expect(await screen.findByText("You’re all caught up.")).toBeVisible();
    expect(api.inbox).toHaveBeenCalledTimes(2);
    expect(props.onCountChange).toHaveBeenLastCalledWith(0);
  });
});
