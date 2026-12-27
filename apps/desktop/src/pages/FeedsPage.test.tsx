import type { FeedItemOut, FeedItemsPageOut, FeedSubscriptionOut } from "@gunther/contracts";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiRequestError, requestResponse } from "../api";
import { feedsApi, refreshDueFeeds } from "../feedsApi";
import { saveBlob } from "../saveBlob";
import { makeBase } from "../test/fixtures";
import { FeedsPage } from "./FeedsPage";
import { HomePage } from "./HomePage";

const homeApi = vi.hoisted(() => ({
  health: vi.fn(async () => ({ webSearchMode: "tavily" })),
  askSkills: vi.fn(async () => []),
  modelMenu: vi.fn(async () => ({ models: [], default: null, efforts: [] })),
  homeSummary: vi.fn(), createSession: vi.fn(), sendMessageStream: vi.fn(),
}));
vi.mock("../activity/useActivity", () => ({ useActivity: () => ({ items: [] }) }));
vi.mock("../saveBlob", () => ({ saveBlob: vi.fn() }));
vi.mock("../components/SettingsLayout", () => ({ openSettings: vi.fn() }));
vi.mock("../api", async (importOriginal) => ({
  ...await importOriginal<typeof import("../api")>(),
  requestResponse: vi.fn(),
  knowledgeApi: homeApi,
}));

const api = vi.mocked(feedsApi);
const workspaceId = "wsp_desk";
const bases = [makeBase({ id: "design", title: "Design" }), makeBase({ id: "ecology", title: "Ecology" })];
const stamp = "2026-12-26T08:30:00Z";
const stream: FeedSubscriptionOut = {
  id: "s1", adapter: "rss_atom", title: "Field notes", config: {}, siteUrl: null, finalUrl: null,
  knowledgeBaseId: "design", libraryTitle: "Design", refreshIntervalMinutes: 240, lastFetchedAt: stamp,
  lastStatus: "ok", lastError: null, skippedEntriesCount: 0, unreadCount: 3, enabled: true,
  createdAt: stamp, updatedAt: stamp,
};
const handoff = { knowledgeBaseId: "design", sourceIds: ["source-one"], prompt: "Compare these entries.", urls: [] };

function entry(id: string, title: string, partial: Partial<FeedItemOut> = {}): FeedItemOut {
  const url = `https://papers.example/${id}`;
  return {
    id, title, url, host: "papers.example", canonicalUrl: url, pdfUrl: null, authors: ["Jo Lin"], venue: null,
    identifiers: [], summary: "", publishedAt: null, publishedText: null, firstSeenAt: stamp,
    state: "unread", bookmarked: false, versionDigest: `v-${id}`, subscriptionIds: [stream.id],
    sources: [{ subscriptionId: stream.id, title: stream.title, adapter: stream.adapter, knowledgeBaseId: "design" }],
    libraryMatches: [], extra: {}, ...partial,
  };
}
const first = entry("one", "Reading the landscape", {
  publishedAt: "2026-12-25T00:00:00Z", summary: "#### METHODS\nWe recorded the paths.\n\n#### RESULTS\nTwo crossed.",
  venue: "Public spaces", identifiers: ["doi:10.1000/123", "arxiv:2612.12345", "pmid:101"],
  pdfUrl: "https://papers.example/one.pdf",
});
const second = entry("two", "A new city atlas");
const third = entry("three", "Estuary habitats");

function page(items: FeedItemOut[], nextCursor: string | null = null): FeedItemsPageOut {
  return { items, nextCursor, counts: {
    unread: items.filter((item) => item.state === "unread").length,
    saved: items.filter((item) => item.bookmarked).length, all: items.length,
  } };
}
function setup() {
  const props = {
    workspaceId, onWorkspaceConflict: vi.fn(), bases, onNotify: vi.fn(), onAskFromFeeds: vi.fn(),
    onOpenItem: vi.fn(), onOpenBase: vi.fn(), onUnreadChange: vi.fn(),
  };
  const user = userEvent.setup();
  return { user, props, ...props, ...render(<FeedsPage {...props} />) };
}
function observeUpdates() {
  const dispatch = vi.spyOn(window, "dispatchEvent");
  return () => dispatch.mock.calls.flatMap(([event]) => event.type === "gunther:feeds-updated"
    ? [(event as CustomEvent<{ unread: number }>).detail.unread] : []);
}
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const ready = () => screen.findByRole("button", { name: first.title });

beforeEach(() => {
  vi.spyOn(feedsApi, "preview");
  vi.spyOn(feedsApi, "subscribe");
  vi.spyOn(feedsApi, "listSubscriptions").mockResolvedValue([stream]);
  vi.spyOn(feedsApi, "listItems").mockResolvedValue(page([first, second, third]));
  vi.spyOn(feedsApi, "updateItemState").mockImplementation(async (_workspace, { itemIds }) => ({ updated: itemIds.length }));
  vi.spyOn(feedsApi, "prepareAsk").mockResolvedValue(handoff);
  vi.spyOn(feedsApi, "importItem").mockImplementation(async (_workspace, itemId, { knowledgeBaseId }) => ({
    itemId, knowledgeBaseId: knowledgeBaseId ?? null, sourceId: `source-${itemId}`, status: "imported" as const, note: null,
  }));
  vi.spyOn(feedsApi, "updateSubscription").mockResolvedValue({ ...stream, knowledgeBaseId: "ecology", libraryTitle: "Ecology" });
  vi.spyOn(feedsApi, "deleteSubscription").mockResolvedValue(undefined);
  vi.spyOn(feedsApi, "exportOpml").mockResolvedValue("<opml />");
  vi.spyOn(feedsApi, "refresh").mockResolvedValue({ refreshed: 1, added: 0, updated: 0, unchanged: 1, failed: 0, results: [] });
});
afterEach(() => vi.unstubAllGlobals());

describe("Feeds", () => {
  it("uses the shared tab controls and binds the preview and subscription to one workspace", async () => {
    const updates = observeUpdates();
    const url = "https://papers.example/feed";
    api.preview.mockResolvedValue({
      adapter: "rss_atom", suggestedTitle: stream.title, siteUrl: null, finalUrl: url,
      resolvedConfig: { url }, discoveredFeeds: [], entries: [first], skippedCount: 0,
    });
    api.subscribe.mockResolvedValue(stream);
    const { user } = setup();
    await ready();
    await user.click(button("Subscribe"));
    const dialog = screen.getByRole("dialog", { name: "Subscribe" });
    const sheet = within(dialog);
    expect(dialog.querySelector("style")).toBeNull();
    expect(sheet.getByRole("group", { name: "Stream type" })).toHaveClass("gx-tabs");
    await user.click(sheet.getByRole("button", { name: "Web Watch" }));
    expect(sheet.getByRole("group", { name: "Web search type" })).toHaveClass("gx-tabs");
    await user.click(sheet.getByRole("button", { name: "News" }));
    expect(sheet.getByRole("button", { name: "News", pressed: true })).toHaveClass("is-active");
    await user.click(sheet.getByRole("button", { name: "Feed URL" }));
    await user.type(sheet.getByLabelText("Feed or website URL"), url);
    await user.click(sheet.getByRole("button", { name: "Preview" }));
    expect(api.preview).toHaveBeenCalledWith(workspaceId, { adapter: "rss_atom", config: { url } });
    await user.click(sheet.getByRole("button", { name: "Subscribe" }));
    expect(api.subscribe).toHaveBeenCalledWith(workspaceId, expect.objectContaining({ config: { url } }));
    await waitFor(() => expect(updates()).toEqual([3]));
  });

  it("discards a private preview and selection when the workspace changes", async () => {
    const { user, props, rerender } = setup();
    await ready();
    await user.keyboard("x");
    await user.click(button("Subscribe"));
    await user.type(screen.getByLabelText("Feed or website URL"), "https://private.example/");
    rerender(<FeedsPage {...props} workspaceId="wsp_other" />);
    await ready();
    expect(api.listSubscriptions).toHaveBeenLastCalledWith("wsp_other");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Selected entries" })).not.toBeInTheDocument();
    await user.click(button("Subscribe"));
    expect(screen.getByLabelText("Feed or website URL")).toHaveValue("");
    expect(api.subscribe).not.toHaveBeenCalled();
  });

  it("stops a batch on workspace conflict and drops the stale desk", async () => {
    api.importItem.mockRejectedValueOnce(new ApiRequestError("Workspace identity changed", 409));
    const { user, onWorkspaceConflict } = setup();
    await ready();
    await user.keyboard("xjx");
    await user.click(button("Import to Library…"));
    await user.click(within(screen.getByRole("group", { name: "Selected entries" })).getByRole("button", { name: "Import" }));
    expect(api.importItem).toHaveBeenCalledOnce();
    expect(onWorkspaceConflict).toHaveBeenCalledOnce();
    expect(screen.getByRole("alert")).toHaveTextContent("The workspace changed");
    expect(screen.queryByRole("article")).not.toBeInTheDocument();
  });

  it("opens each starter on its own form without requesting a preview", async () => {
    api.listSubscriptions.mockResolvedValue([]);
    api.listItems.mockResolvedValue(page([]));
    const { user } = setup();
    expect(await screen.findByRole("heading", { name: "Your morning reading desk" })).toBeVisible();
    expect(button("Add your first stream")).toBeVisible();
    for (const name of ["Feed URL", "arXiv", "PubMed"]) {
      const opener = button(name);
      await user.click(opener);
      const sheet = within(screen.getByRole("dialog", { name: "Subscribe" }));
      expect(sheet.getByRole("button", { name, pressed: true })).toBeVisible();
      await user.keyboard("{Escape}");
      expect(opener).toHaveFocus();
    }
    expect(api.preview).not.toHaveBeenCalled();
    expect(api.refresh).not.toHaveBeenCalled();
  });

  it("separates publication from arrival, shows structured abstracts and opens live library matches", async () => {
    const match = { sourceId: "linked", knowledgeBaseId: "design", libraryTitle: "Design", inInbox: false };
    api.listItems.mockResolvedValue(page([{ ...first, libraryMatches: [match] }, second]));
    const { user, onOpenItem, onUnreadChange, onNotify } = setup();
    const row = await ready();
    expect(within(row).getByText("In Design")).toBeVisible();
    expect(onUnreadChange).toHaveBeenCalledWith(2);
    expect(screen.getByRole("heading", { name: first.title })).toBeVisible();
    const published = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" })
      .format(new Date(first.publishedAt!));
    expect(within(row).getByText(published)).toHaveAttribute("datetime", first.publishedAt);
    expect(within(button(second.title)).getByText(/^Fetched /)).toHaveAttribute("datetime", stamp);
    const article = within(screen.getByRole("article"));
    expect(article.getByText(`Published ${published}`)).toBeVisible();
    expect(article.getByText(/^Fetched /)).toHaveAttribute("datetime", stamp);
    expect(screen.getByRole("heading", { name: "METHODS" })).toBeVisible();
    expect(screen.getByText("We recorded the paths.")).toBeVisible();
    expect(screen.getByText("PDF available")).toBeVisible();
    expect(screen.getByRole("link", { name: "Open papers.example" })).toHaveAttribute("href", first.url);
    await user.click(button(/DOI.*10.1000/));
    expect(await navigator.clipboard.readText()).toBe("10.1000/123");
    expect(onNotify).toHaveBeenCalledWith("DOI copied.");
    await user.click(button(/In Design · Open/));
    expect(onOpenItem).toHaveBeenCalledWith({ type: "source", id: "linked" });
    expect(api.importItem).not.toHaveBeenCalled();
    await user.keyboard("j");
    expect(screen.getByText("Publication date unstated")).toBeVisible();
    expect(screen.getByText(/No abstract provided/)).toBeVisible();
  });

  it("groups back issues by publication day and labels undated arrivals explicitly", async () => {
    const firstSeenAt = new Date().toISOString();
    api.listItems.mockResolvedValue(page([{ ...second, firstSeenAt },
      { ...first, firstSeenAt, publishedAt: "2000-01-01T00:00:00Z" }]));
    setup();
    const old = await ready();
    expect(within(old.closest("section")!).getByRole("heading", { name: "Earlier" })).toBeVisible();
    expect(within(button(second.title).closest("section")!).getByRole("heading", { name: "Fetched today" })).toBeVisible();
  });

  it("treats summaries as text and never renders feed-supplied HTML, images or unsafe links", async () => {
    api.listItems.mockResolvedValue(page([{ ...first, url: "javascript:alert(1)", publishedAt: null, publishedText: "Winter 2026",
      summary: '<img src="https://counter.example/t"><script>void 0</script> ![pixel](https://counter.example)' }]));
    const { container } = setup();
    await ready();
    expect(container.querySelector("img, script, iframe, a")).toBeNull();
    expect(screen.getByText("Published Winter 2026")).toBeVisible();
    expect(within(button(first.title)).getByText("Winter 2026")).toBeVisible();
    expect(within(screen.getByRole("article")).getByText(/<img src/)).toBeVisible();
  });

  it("triages with J, K, B, E, S and A, retaining focus and opening the import receipt", async () => {
    const { user, onAskFromFeeds, onOpenItem, onUnreadChange } = setup();
    const row = await ready();
    await user.keyboard("j");
    expect(api.updateItemState).toHaveBeenCalledWith(workspaceId, { itemIds: ["one"], state: "read" });
    expect(button(second.title)).toHaveFocus();
    await user.keyboard("k");
    expect(row).toHaveFocus();
    await user.keyboard("b");
    expect(api.updateItemState).toHaveBeenCalledWith(workspaceId, { itemIds: ["one"], bookmarked: true });
    expect(button("Save")).toHaveAttribute("aria-pressed", "true");
    await user.keyboard("e");
    expect(api.updateItemState).toHaveBeenCalledWith(workspaceId, { itemIds: ["one"], state: "dismissed" });
    expect(row).not.toBeInTheDocument();
    expect(button(second.title)).toHaveFocus();
    expect(button(/Saved\s*1/)).toBeVisible();
    await user.keyboard("s");
    expect(api.importItem).toHaveBeenCalledWith(workspaceId, "two", { knowledgeBaseId: "design", expectedVersion: "v-two" });
    await user.click(button(/In Design · Open/));
    expect(onOpenItem).toHaveBeenCalledWith({ type: "source", id: "source-two" });
    expect(onUnreadChange).toHaveBeenLastCalledWith(1);
    await user.keyboard("a");
    expect(api.prepareAsk).toHaveBeenCalledWith(workspaceId, { itemIds: ["two"], knowledgeBaseId: "design" });
    expect(onAskFromFeeds).toHaveBeenCalledWith(handoff);
  });

  it.each(["s", "e", "b", "a"])("accepts %s immediately during a background read", async (key) => {
    const updates = observeUpdates();
    let finish!: (value: { updated: number }) => void;
    api.updateItemState.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const { user, onUnreadChange, onAskFromFeeds } = setup();
    await user.click(await ready());
    expect(onUnreadChange).toHaveBeenLastCalledWith(2);
    expect(api.updateItemState).toHaveBeenCalledWith(workspaceId, { itemIds: ["one"], state: "read" });
    for (const name of ["Import", "Dismiss", "Save", "Ask"]) expect(button(name)).toBeEnabled();
    await user.keyboard(key);
    if (key === "s") expect(api.importItem).toHaveBeenCalledOnce();
    if (key === "e") expect(api.updateItemState).toHaveBeenLastCalledWith(workspaceId, { itemIds: ["one"], state: "dismissed" });
    if (key === "b") expect(button("Save")).toHaveAttribute("aria-pressed", "true");
    if (key === "a") expect(onAskFromFeeds).toHaveBeenCalledWith(handoff);
    await act(async () => finish({ updated: 1 }));
    expect(updates().at(-1)).toBe(2);
    if (key === "e") expect(screen.queryByRole("button", { name: first.title })).not.toBeInTheDocument();
    if (key === "b") expect(button("Save")).toHaveAttribute("aria-pressed", "true");
  });

  it("reconciles an unsuccessful background read from the server", async () => {
    api.updateItemState.mockRejectedValueOnce(new Error("The item could not be marked read."));
    const { user, onUnreadChange, onNotify } = setup();
    await user.click(await ready());
    await waitFor(() => expect(api.listSubscriptions).toHaveBeenCalledTimes(2));
    expect(onUnreadChange).toHaveBeenLastCalledWith(3);
    expect(onNotify).toHaveBeenCalledWith("The item could not be marked read.");
  });

  it("preserves matched sources and adds bounded quoted excerpts for unresolved references", async () => {
    const matched = { sourceId: "source-one", knowledgeBaseId: "design", libraryTitle: "Design", inInbox: false };
    api.listItems.mockResolvedValue(page([{ ...first, libraryMatches: [matched] },
      { ...second, summary: 'See "https://extra.example/" ' + "a".repeat(20_000) }]));
    api.prepareAsk.mockResolvedValue({ ...handoff, urls: [first.canonicalUrl, second.canonicalUrl] });
    const { user, onAskFromFeeds } = setup();
    await ready();
    await user.keyboard("xjxa");
    expect(onAskFromFeeds).toHaveBeenCalledWith(expect.objectContaining({
      sourceIds: handoff.sourceIds, urls: [first.canonicalUrl, second.canonicalUrl],
      prompt: expect.stringContaining("https∶//extra.example/"),
    }));
    const prompt = onAskFromFeeds.mock.calls[0]![0].prompt;
    expect(prompt).not.toContain("We recorded the paths.");
    expect(prompt.length).toBeLessThanOrEqual(20_000);
    expect(JSON.parse(prompt.split("\n").at(-1)!)).toMatchObject({ reference: 2 });
  });

  it("imports to the explicit destination once and uses I for Inbox", async () => {
    const { user } = setup();
    await ready();
    await user.click(button("Import to: Design"));
    await user.click(screen.getByRole("option", { name: /Ecology/ }));
    await user.click(button("Import"));
    expect(api.importItem).toHaveBeenCalledWith(workspaceId, "one", { expectedVersion: "v-one", knowledgeBaseId: "ecology" });
    expect(button(/In Ecology · Open/)).toBeEnabled();
    await user.keyboard("{ArrowDown}i");
    expect(api.importItem).toHaveBeenLastCalledWith(workspaceId, "two", { expectedVersion: "v-two", knowledgeBaseId: null });
    expect(button(/In Inbox · Open/)).toBeVisible();
  });

  it("asks about selected IDs in stream order and imports the selection to a single chosen library", async () => {
    const { user, onAskFromFeeds } = setup();
    await ready();
    await user.keyboard("xj");
    await user.click(screen.getByRole("checkbox", { name: `Select ${second.title}` }));
    const batch = within(screen.getByRole("group", { name: "Selected entries" }));
    expect(batch.getByText("2 selected")).toBeVisible();
    await user.click(batch.getByRole("button", { name: "Ask Gunther" }));
    expect(api.prepareAsk).toHaveBeenCalledWith(workspaceId, { itemIds: ["one", "two"], knowledgeBaseId: "design" });
    expect(onAskFromFeeds).toHaveBeenCalledWith(handoff);
    await user.click(button("Import to Library…"));
    await user.click(button("Batch destination: Design"));
    await user.click(screen.getByRole("option", { name: /Ecology/ }));
    await user.click(batch.getByRole("button", { name: "Import" }));
    expect(api.importItem.mock.calls).toEqual([
      [workspaceId, "one", { knowledgeBaseId: "ecology", expectedVersion: "v-one" }],
      [workspaceId, "two", { knowledgeBaseId: "ecology", expectedVersion: "v-two" }],
    ]);
    expect(screen.queryByRole("group", { name: "Selected entries" })).not.toBeInTheDocument();
  });

  it("keeps failed batch entries selected and reports partial success", async () => {
    api.importItem.mockRejectedValueOnce(new Error("This version changed."));
    const { user, onNotify } = setup();
    await ready();
    await user.keyboard("xjx");
    await user.click(button("Import to Library…"));
    const batch = within(screen.getByRole("group", { name: "Selected entries" }));
    await user.click(batch.getByRole("button", { name: "Import" }));
    expect(onNotify).toHaveBeenCalledWith("1 of 2 in Design. This version changed.");
    expect(batch.getByText("1 selected")).toBeVisible();
    expect(screen.getByRole("checkbox", { name: `Select ${first.title}` })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: `Select ${second.title}` })).not.toBeChecked();
  });

  it("manages a stream, exports OPML and asks for confirmation before unsubscribing", async () => {
    const updates = observeUpdates();
    const { user } = setup();
    await ready();
    await user.click(button("Streams"));
    const menu = within(screen.getByRole("dialog", { name: "Manage streams" }));
    await user.click(menu.getByRole("button", { name: "Export OPML" }));
    expect(saveBlob).toHaveBeenCalledWith(expect.any(Blob), expect.stringMatching(/\.opml$/));
    await user.click(button("Refresh Field notes"));
    expect(api.refresh).toHaveBeenCalledWith(workspaceId, "s1");
    await waitFor(() => expect(updates()).toEqual([3]));
    await user.click(button("Edit Field notes"));
    const title = menu.getByRole("textbox", { name: "Stream name" });
    expect(title).toHaveFocus();
    await user.clear(title);
    await user.type(title, "Field observations");
    await user.selectOptions(menu.getByRole("combobox", { name: "Refresh interval" }), "1440");
    await user.click(button("Default library: Design"));
    await user.click(menu.getByRole("option", { name: /Ecology/ }));
    await user.click(button("Save changes"));
    expect(api.updateSubscription).toHaveBeenCalledWith(workspaceId, "s1", {
      knowledgeBaseId: "ecology", title: "Field observations", refreshIntervalMinutes: 1440,
    });
    await user.click(button("Unsubscribe from Field notes"));
    expect(api.deleteSubscription).not.toHaveBeenCalled();
    expect(menu.getByText("Unread entries from this stream will be removed. Bookmarked and imported items will stay.")).toBeVisible();
    api.listSubscriptions.mockResolvedValue([]);
    api.listItems.mockResolvedValue(page([]));
    await user.click(button("Unsubscribe"));
    expect(api.deleteSubscription).toHaveBeenCalledWith(workspaceId, "s1");
    expect(await screen.findByText("Your morning reading desk")).toBeVisible();
    expect(updates().at(-1)).toBe(0);
  });

  it("traps focus, pauses and resumes a stream, and returns focus to the menu trigger", async () => {
    const { user } = setup();
    await ready();
    const trigger = button("Streams");
    await user.click(trigger);
    expect(screen.getByRole("dialog", { name: "Manage streams" })).toHaveAttribute("aria-modal", "true");
    expect(button("Close streams")).toHaveFocus();
    await user.tab({ shift: true });
    expect(button("Export OPML")).toHaveFocus();
    await user.tab({ shift: true });
    expect(button("Unsubscribe from Field notes")).toHaveFocus();
    await user.tab();
    expect(button("Export OPML")).toHaveFocus();
    api.updateSubscription.mockResolvedValueOnce({ ...stream, enabled: false });
    api.listSubscriptions.mockResolvedValueOnce([{ ...stream, enabled: false }]);
    await user.click(button("Pause Field notes"));
    expect(api.updateSubscription).toHaveBeenCalledWith(workspaceId, "s1", { enabled: false });
    await waitFor(() => expect(button("Refresh Field notes")).toBeDisabled());
    api.updateSubscription.mockResolvedValueOnce({ ...stream, enabled: true });
    await user.click(button("Resume Field notes"));
    expect(api.updateSubscription).toHaveBeenLastCalledWith(workspaceId, "s1", { enabled: true });
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it("leaves saved items reachable after the last stream is removed", async () => {
    api.listSubscriptions.mockResolvedValue([]);
    api.listItems.mockResolvedValueOnce({ ...page([]), counts: { unread: 0, all: 1, saved: 1 } })
      .mockResolvedValueOnce(page([{ ...first, state: "read", bookmarked: true, sources: [], subscriptionIds: [] }]));
    const { user } = setup();
    await user.click(await screen.findByRole("button", { name: /Saved\s*1/ }));
    expect(await ready()).toBeVisible();
    expect(button("Subscribe")).toBeEnabled();
  });

  it("leaves the cached article usable if a refresh fails", async () => {
    api.refresh.mockRejectedValueOnce(new Error("The stream is offline."));
    const { user, onNotify } = setup();
    await ready();
    await user.keyboard("r");
    expect(api.refresh).toHaveBeenCalledOnce();
    expect(onNotify).toHaveBeenCalledWith("The stream is offline.");
    expect(screen.getByRole("heading", { name: first.title })).toBeVisible();
    expect(button("Import")).toBeEnabled();
  });

  it("keeps the global unread count while filtering and ignores stale pages and shortcuts in search", async () => {
    const { user, onUnreadChange } = setup();
    await ready();
    let finish!: (result: FeedItemsPageOut) => void;
    const delayed = new Promise<FeedItemsPageOut>((resolve) => { finish = resolve; });
    api.listItems.mockReturnValueOnce(delayed).mockResolvedValueOnce(page([third]));
    await user.click(button(/Field notes/));
    const input = screen.getByRole("searchbox", { name: "Filter titles & authors" });
    await user.type(input, "est");
    expect(await screen.findByRole("button", { name: third.title })).toBeVisible();
    expect(api.listItems).toHaveBeenLastCalledWith(workspaceId, { tab: "unread", subscriptionId: "s1", q: "est" });
    await act(async () => finish(page([first])));
    expect(button(third.title)).toBeVisible();
    expect(onUnreadChange).toHaveBeenLastCalledWith(3);
    expect(api.importItem).not.toHaveBeenCalled();
    expect(api.updateItemState).not.toHaveBeenCalled();
  });

  it("continues across cursor pages and limits Mark read to the loaded IDs", async () => {
    api.listItems.mockResolvedValueOnce({
      ...page([first], "next"), counts: { unread: 2, saved: 0, all: 2 },
    }).mockResolvedValueOnce({
      ...page([second]), counts: { unread: 2, saved: 0, all: 2 },
    });
    const { user } = setup();
    await ready();
    await user.keyboard("j");
    expect(api.listItems).toHaveBeenLastCalledWith(workspaceId, { tab: "unread", cursor: "next" });
    expect(button(second.title)).toHaveFocus();
    await user.click(button("Mark read"));
    expect(api.updateItemState.mock.calls).toEqual([
      [workspaceId, { itemIds: ["one"], state: "read" }],
      [workspaceId, { itemIds: ["two"], state: "read" }],
    ]);
    expect(button(first.title)).toBeVisible();
    expect(screen.queryByRole("button", { name: second.title })).not.toBeInTheDocument();
  });

  it("on a narrow desk Enter opens and marks read, then Escape or Back restores the originating row", async () => {
    vi.stubGlobal("innerWidth", 720);
    const { user } = setup();
    await ready();
    expect(screen.queryByRole("article")).not.toBeInTheDocument();
    await user.keyboard("j{Enter}");
    expect(api.updateItemState).toHaveBeenCalledWith(workspaceId, { itemIds: ["two"], state: "read" });
    expect(screen.getByRole("heading", { name: second.title })).toBeVisible();
    expect(screen.queryByRole("region", { name: "Reading stream" })).not.toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(button(second.title)).toHaveFocus();
    await user.click(button(first.title));
    await user.click(button("Back to stream"));
    expect(button(first.title)).toHaveFocus();
    expect(screen.queryByRole("article")).not.toBeInTheDocument();
  });
});

describe("Workspace-bound feed requests", () => {
  it("orders a dismissal after its own read without holding up a bookmark", async () => {
    api.updateItemState.mockRestore();
    let finish!: (response: Response) => void;
    const receipt = () => new Response(JSON.stringify({ updated: 1 }));
    const transport = vi.mocked(requestResponse)
      .mockReturnValueOnce(new Promise<Response>((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce(receipt()).mockResolvedValueOnce(receipt());
    const itemIds = [first.id];
    const reading = feedsApi.updateItemState(workspaceId, { itemIds, state: "read" });
    const dismissing = feedsApi.updateItemState(workspaceId, { itemIds, state: "dismissed" });
    await feedsApi.updateItemState(workspaceId, { itemIds, bookmarked: true });
    expect(transport).toHaveBeenCalledTimes(2);
    finish(receipt());
    await Promise.all([reading, dismissing]);
    expect(transport.mock.calls.map(([, init]) => JSON.parse(String(init?.body)))).toEqual([
      { itemIds, state: "read" }, { itemIds, bookmarked: true }, { itemIds, state: "dismissed" },
    ]);
  });

  it("uses the opening workspace for transport and refuses unbound previews", async () => {
    api.preview.mockRestore();
    const body = { adapter: stream.adapter, config: { url: "https://private.example/" } };
    vi.mocked(requestResponse).mockResolvedValueOnce(new Response("{}"));
    await feedsApi.preview(workspaceId, body);
    expect(requestResponse).toHaveBeenCalledWith("/feeds/preview",
      expect.objectContaining({ method: "POST", body: JSON.stringify(body) }),
      expect.objectContaining({ expectedWorkspaceId: workspaceId }));
    await expect(feedsApi.preview("", body)).rejects.toThrow(/workspace/);
    expect(requestResponse).toHaveBeenCalledOnce();
  });

  it("only polls due, enabled subscriptions, throttles repeat wakes and announces the global count", async () => {
    const updates = observeUpdates();
    const old = new Date(Date.now() - 240 * 60_000).toISOString();
    api.listSubscriptions.mockResolvedValue([
      { ...stream, lastFetchedAt: old },
      { ...stream, id: "paused", lastFetchedAt: old, enabled: false },
      { ...stream, id: "manual", lastFetchedAt: old, refreshIntervalMinutes: 0 },
      { ...stream, id: "imported", lastFetchedAt: null, lastStatus: "idle" },
      { ...stream, id: "recent", lastFetchedAt: new Date().toISOString() },
    ]);
    const attempts = new Map<string, number>();
    const { signal } = new AbortController();
    await refreshDueFeeds(workspaceId, signal, attempts);
    await refreshDueFeeds(workspaceId, signal, attempts);
    expect(api.listSubscriptions).toHaveBeenCalledWith(workspaceId);
    expect(api.refresh.mock.calls).toEqual([[workspaceId, stream.id]]);
    expect(api.listItems).toHaveBeenCalledWith(workspaceId, { limit: 1 });
    expect(updates()).toEqual([3]);
  });

  it("stops checking streams and suppresses stale notifications on workspace change", async () => {
    const updates = observeUpdates();
    const controller = new AbortController();
    const due = { ...stream, lastFetchedAt: new Date(0).toISOString() };
    api.listSubscriptions.mockResolvedValue([due, { ...due, id: "later" }]);
    api.refresh.mockImplementationOnce(async () => {
      controller.abort();
      return { refreshed: 1, added: 0, updated: 0, unchanged: 1, failed: 0, results: [] };
    });
    await refreshDueFeeds(workspaceId, controller.signal, new Map());
    expect(api.refresh.mock.calls).toEqual([[workspaceId, stream.id]]);
    expect(api.listItems).not.toHaveBeenCalled();
    expect(updates()).toEqual([]);
  });
});

describe("Home handoff", () => {
  function openHome(openingWorkspace = workspaceId) {
    homeApi.homeSummary.mockResolvedValue({
      workspaceId, asOf: stamp, chats: [], outputs: [], captures: [], keyResults: [], issues: [],
      feedsSubscribed: 1, feedsUnread: 3, inbox: { unfiled: 0, needsReview: 0, total: 0, latestTitle: null },
    });
    const onNotify = vi.fn();
    const onOpenFeeds = vi.fn();
    const user = userEvent.setup();
    render(<HomePage bases={bases} inboxCount={0} resolveWorkspaceId={async () => workspaceId}
      initialFeedAsk={{ ...handoff, knowledgeBaseId: null, workspaceId: openingWorkspace }}
      onOpenFeeds={onOpenFeeds} onNotify={onNotify} onCapture={vi.fn()} onOpenBase={vi.fn()}
      onOpenNote={vi.fn()} onOpenInbox={vi.fn()} onCreateBase={vi.fn()} />);
    return { user, onOpenFeeds, onNotify };
  }

  it("keeps Feeds in the attention section and sends the selected evidence only on submit", async () => {
    homeApi.createSession.mockResolvedValue({ id: "home", title: "New chat", knowledgeBaseId: "@home", messages: [], archived: false });
    homeApi.sendMessageStream.mockReturnValue(new Promise(() => {}));
    const { user } = openHome();
    const box = await screen.findByRole("textbox", { name: "Ask Gunther" });
    expect(box).toHaveValue(handoff.prompt);
    expect(button("Clear selection of 1 source from Feeds")).toBeVisible();
    const attention = (await screen.findByRole("heading", { name: "In progress & needs attention" })).closest("section")!;
    expect(within(attention).getByRole("button", { name: /3 new in Feeds/ })).toBeVisible();
    expect(homeApi.sendMessageStream).not.toHaveBeenCalled();
    await user.click(box);
    await user.keyboard("{Enter}");
    await waitFor(() => expect(homeApi.sendMessageStream).toHaveBeenCalledOnce());
    const payload = homeApi.sendMessageStream.mock.calls[0]![1];
    expect(payload).toMatchObject({ content: handoff.prompt, selectedSourceIds: handoff.sourceIds, useTools: false });
    expect(payload).not.toHaveProperty("web");
  });

  it("discards a draft originating in a different workspace", async () => {
    const { onNotify } = openHome("wsp_previous");
    expect(await screen.findByRole("textbox", { name: "Ask Gunther" })).toHaveValue("");
    expect(onNotify).toHaveBeenCalledWith(expect.stringContaining("workspace changed"));
    expect(homeApi.createSession).not.toHaveBeenCalled();
  });
});
