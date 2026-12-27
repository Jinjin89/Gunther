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
  id: "s1", adapter: "rss_atom", category: "papers", title: "Field notes", config: {}, siteUrl: null, finalUrl: null,
  knowledgeBaseId: "design", libraryTitle: "Design", refreshIntervalMinutes: 240, lastFetchedAt: stamp, retryAfter: null,
  lastStatus: "ok", lastError: null, skippedEntriesCount: 0, unreadCount: 3, enabled: true,
  createdAt: stamp, updatedAt: stamp,
};
const blogStream: FeedSubscriptionOut = {
  id: "s2", adapter: "page_links", category: "articles", title: "Engineering Notes", config: {}, siteUrl: null, finalUrl: null,
  knowledgeBaseId: null, libraryTitle: null, refreshIntervalMinutes: 60, lastFetchedAt: stamp, retryAfter: null,
  lastStatus: "ok", lastError: null, skippedEntriesCount: 0, unreadCount: 1, enabled: true,
  createdAt: stamp, updatedAt: stamp,
};
const handoff = { knowledgeBaseId: "design", sourceIds: ["source-one"], prompt: "Compare these entries.", urls: [] };

function entry(id: string, title: string, partial: Partial<FeedItemOut> = {}): FeedItemOut {
  const url = `https://papers.example/${id}`;
  return {
    id, title, url, host: "papers.example", canonicalUrl: url, pdfUrl: null, authors: ["Jo Lin"], venue: null,
    identifiers: [], summary: "", publishedAt: null, publishedText: null, firstSeenAt: stamp,
    state: "unread", bookmarked: false, versionDigest: `v-${id}`, subscriptionIds: [stream.id],
    sources: [{ subscriptionId: stream.id, title: stream.title, adapter: stream.adapter, category: stream.category, knowledgeBaseId: "design" }],
    categories: ["papers"], media: [], readingMinutes: null, blocks: [], images: [], hasReaderCache: false,
    libraryMatches: [], extra: {}, ...partial,
  };
}
const first = entry("one", "Reading the landscape", {
  publishedAt: "2026-12-25T00:00:00Z", summary: "#### METHODS\nWe recorded the paths.\n\n#### RESULTS\nTwo crossed.",
  venue: "Public spaces", identifiers: ["doi:10.1000/123", "arxiv:2612.12345", "pmid:101"],
  pdfUrl: "https://papers.example/one.pdf",
});
const second = entry("two", "A new city atlas", {
  categories: ["articles"],
  sources: [{ subscriptionId: blogStream.id, title: blogStream.title, adapter: blogStream.adapter, category: "articles", knowledgeBaseId: null }],
  readingMinutes: 5,
});
const third = entry("three", "Estuary habitats");

function page(items: FeedItemOut[], nextCursor: string | null = null): FeedItemsPageOut {
  const byCategory: FeedItemsPageOut["counts"]["byCategory"] = {
    articles: 0, news: 0, papers: 0, media: 0, discussions: 0, releases: 0,
  };
  for (const item of items) {
    if (item.state !== "unread") continue;
    for (const cat of new Set(item.categories)) byCategory[cat] = (byCategory[cat] ?? 0) + 1;
  }
  return {
    items, nextCursor, counts: {
      unread: items.filter((item) => item.state === "unread").length,
      saved: items.filter((item) => item.bookmarked).length,
      all: items.length,
      byCategory,
    },
  };
}
function setup() {
  const props = {
    workspaceId, onWorkspaceConflict: vi.fn(), bases, onNotify: vi.fn(), onAskFromFeeds: vi.fn(),
    onOpenItem: vi.fn(), onOpenBase: vi.fn(), onUnreadChange: vi.fn(), onOpenFeedsSettings: vi.fn(),
  };
  const user = userEvent.setup();
  return { user, props, ...props, ...render(<FeedsPage {...props} />) };
}
function observeUpdates() {
  const dispatch = vi.spyOn(window, "dispatchEvent");
  return () => dispatch.mock.calls.flatMap(([event]) => event.type === "gunther:feeds-updated"
    ? [(event as CustomEvent<{ unread: number; newUnread?: number }>).detail.unread] : []);
}
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const ready = () => screen.findByRole("button", { name: first.title });

beforeEach(() => {
  vi.stubGlobal("innerWidth", 1280);
  vi.spyOn(feedsApi, "preview");
  vi.spyOn(feedsApi, "subscribe");
  vi.spyOn(feedsApi, "getBridgeSettings").mockResolvedValue({
    url: "", hasAccessKey: false, accessKeyHint: null, radarEnabled: false,
  });
  vi.spyOn(feedsApi, "listSubscriptions").mockResolvedValue([stream]);
  vi.spyOn(feedsApi, "listItems").mockResolvedValue(page([first, second, third]));
  vi.spyOn(feedsApi, "updateItemState").mockImplementation(async (_workspace, { itemIds }) => ({ updated: itemIds.length }));
  vi.spyOn(feedsApi, "prepareAsk").mockResolvedValue(handoff);
  vi.spyOn(feedsApi, "importItem").mockImplementation(async (_workspace, itemId, { knowledgeBaseId }) => ({
    itemId, knowledgeBaseId: knowledgeBaseId ?? null, sourceId: `source-${itemId}`, status: "imported" as const, note: null,
  }));
  vi.spyOn(feedsApi, "loadImageBlob").mockResolvedValue(new Blob(["png"], { type: "image/png" }));
  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:http://127.0.0.1/img-1");
  vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
  vi.spyOn(feedsApi, "loadReader").mockResolvedValue({
    itemId: second.id, url: second.url, finalUrl: second.url, host: second.host, title: second.title, byline: "A. Author",
    blocks: [
      { kind: "heading", text: "Overview", level: 2, items: [], url: null, alt: null, links: [] },
      { kind: "paragraph", text: "Clean full article text.", level: null, items: [], url: null, alt: null, links: [] },
    ],
    images: [{ kind: "image", text: "", level: null, items: [], url: "https://cdn.example/photo.jpg", alt: "City map", links: [] }],
    truncated: false, cached: false, wordCount: 420, readingMinutes: 2,
  });
  vi.spyOn(feedsApi, "updateSubscription").mockResolvedValue({ ...stream, category: "articles" });
  vi.spyOn(feedsApi, "deleteSubscription").mockResolvedValue(undefined);
  vi.spyOn(feedsApi, "exportOpml").mockResolvedValue("<opml />");
  vi.spyOn(feedsApi, "refresh").mockResolvedValue({
    refreshed: 1, added: 0, newUnread: 0, updated: 0, unchanged: 1, failed: 0, results: [],
  });
});
afterEach(() => vi.unstubAllGlobals());

describe("Feeds v2", () => {
  it("opens Web-first SubscribeSheet without Default Library Inbox and binds preview/subscribe to workspace", async () => {
    const updates = observeUpdates();
    const url = "https://blog.example/";
    api.preview.mockResolvedValue({
      adapter: "rss_atom", suggestedTitle: "Engineering Blog", suggestedCategory: "articles",
      discoveryMethod: "alternate", warning: null, siteUrl: url, finalUrl: `${url}feed`,
      resolvedConfig: { url: `${url}feed` }, discoveredFeeds: [], entries: [second], skippedCount: 0,
    });
    api.subscribe.mockResolvedValue(blogStream);
    const { user } = setup();
    await ready();
    await user.click(button("Follow"));
    const dialog = screen.getByRole("dialog", { name: "Subscribe" });
    const sheet = within(dialog);
    expect(sheet.queryByText(/Default Library/i)).not.toBeInTheDocument();
    expect(sheet.getByText(/Nothing enters Inbox or a library until you choose Keep/i)).toBeVisible();
    await user.type(sheet.getByLabelText(/Website, blog, channel/i), url);
    await user.click(sheet.getByRole("button", { name: "Find updates" }));
    expect(api.preview).toHaveBeenCalledWith(workspaceId, { adapter: "auto", config: { url } });
    await user.click(sheet.getByRole("button", { name: "Subscribe" }));
    expect(api.subscribe).toHaveBeenCalledWith(workspaceId, expect.objectContaining({
      adapter: "rss_atom", category: "articles", knowledgeBaseId: null,
    }));
    await waitFor(() => expect(updates()).toEqual([3]));
  });

  it("discards a private preview and selection when the workspace changes", async () => {
    const { user, props, rerender } = setup();
    await ready();
    await user.keyboard("x");
    await user.click(button("Follow"));
    await user.type(screen.getByLabelText(/Website, blog, channel/i), "https://private.example/");
    rerender(<FeedsPage {...props} workspaceId="wsp_other" />);
    await ready();
    expect(api.listSubscriptions).toHaveBeenLastCalledWith("wsp_other");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Selected entries" })).not.toBeInTheDocument();
    await user.click(button("Follow"));
    expect(screen.getByLabelText(/Website, blog, channel/i)).toHaveValue("");
  });

  it("filters by the 6 content categories and switches between Magazine, Split, and Focus views", async () => {
    const { user } = setup();
    await ready();
    // Magazine is default: article is not open until clicked or Split mode is selected
    expect(screen.queryByRole("article")).not.toBeInTheDocument();
    await user.click(button("Split"));
    expect(screen.getByRole("article")).toBeVisible();
    await user.click(button(/^Papers/));
    expect(api.listItems).toHaveBeenLastCalledWith(workspaceId, { tab: "unread", category: "papers" });
    await user.keyboard("f");
    expect(screen.getByRole("button", { name: "Exit focus" })).toBeVisible();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("button", { name: "Exit focus" })).not.toBeInTheDocument();
  });

  it("opens full article reader temporarily on demand with opt-in images and zero library imports", async () => {
    const { user } = setup();
    await ready();
    await user.click(button(second.title));
    expect(screen.getByRole("heading", { name: second.title })).toBeVisible();
    await user.click(button("Read full"));
    expect(api.loadReader).toHaveBeenCalledWith(workspaceId, second.id, second.versionDigest);
    expect(await screen.findByText("Clean full article text.")).toBeVisible();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    await user.click(button(/Show image from cdn.example/i));
    expect(api.loadImageBlob).toHaveBeenCalledWith(workspaceId, second.id, "https://cdn.example/photo.jpg");
    expect(await screen.findByRole("img", { name: "City map" })).toHaveAttribute("src", "blob:http://127.0.0.1/img-1");
    // Toggling Full article switches back to feed summary without refetching or importing.
    await user.click(button("Show feed summary"));
    expect(screen.queryByText("Clean full article text.")).not.toBeInTheDocument();
    expect(api.loadReader).toHaveBeenCalledOnce();
    expect(api.importItem).not.toHaveBeenCalled();
  });

  it("keeps quiet on 304 updates and shows a non-jumping arrival pill only on real newUnread > 0", async () => {
    const { user } = setup();
    await ready();
    await act(async () => {
      window.dispatchEvent(new CustomEvent("gunther:feeds-updated", { detail: { workspaceId, unread: 3, newUnread: 0 } }));
    });
    expect(screen.queryByRole("button", { name: /new · Show/i })).not.toBeInTheDocument();
    await act(async () => {
      window.dispatchEvent(new CustomEvent("gunther:feeds-updated", { detail: { workspaceId, unread: 8, newUnread: 5 } }));
    });
    const pill = screen.getByRole("button", { name: /5 new · Show/i });
    expect(pill).toBeVisible();
    await user.click(pill);
    expect(screen.queryByRole("button", { name: /5 new · Show/i })).not.toBeInTheDocument();
  });

  it("supports Keep in Inbox split button, library menu, Star, Ask, and J/K keyboard triage", async () => {
    const { user, onAskFromFeeds, onOpenItem } = setup();
    await ready();
    await user.click(button("Split"));
    await user.keyboard("b");
    expect(api.updateItemState).toHaveBeenCalledWith(workspaceId, { itemIds: ["one"], bookmarked: true });
    expect(button("Star")).toHaveAttribute("aria-pressed", "true");
    await user.click(button("Choose where to keep"));
    // ArrowDown inside the open Keep menu navigates menu items without changing the underlying article.
    await user.keyboard("{ArrowDown}{Escape}");
    expect(screen.getByRole("heading", { name: first.title })).toBeVisible();
    await user.click(button("Choose where to keep"));
    await user.click(screen.getByRole("menuitem", { name: /Ecology/ }));
    expect(api.importItem).toHaveBeenCalledWith(workspaceId, "one", { knowledgeBaseId: "ecology", expectedVersion: "v-one" });
    await user.click(button(/In Ecology · Open/));
    expect(onOpenItem).toHaveBeenCalledWith({ type: "source", id: "source-one" });
    await user.keyboard("j");
    await user.keyboard("i");
    expect(api.importItem).toHaveBeenLastCalledWith(workspaceId, "two", { knowledgeBaseId: null, expectedVersion: "v-two" });
    await user.keyboard("a");
    expect(api.prepareAsk).toHaveBeenCalled();
    expect(onAskFromFeeds).toHaveBeenCalledWith(handoff);
  });

  it("treats summaries as text and never renders unsafe links or auto-fetched images", async () => {
    api.listItems.mockResolvedValue(page([{
      ...first, url: "javascript:alert(1)", publishedAt: null, publishedText: "Winter 2026",
      summary: '<img src="https://counter.example/t"><script>void 0</script>',
    }]));
    const { user, container } = setup();
    await ready();
    await user.click(button("Split"));
    expect(container.querySelector("img, script, iframe, a")).toBeNull();
    expect(within(screen.getByRole("article")).getByText(/<img src/)).toBeVisible();
  });

  it("manages streams, edits category & cadence, exports OPML and confirms unsubscribe", async () => {
    const { user } = setup();
    await ready();
    await user.click(button("Manage streams"));
    const menu = within(screen.getByRole("dialog", { name: "Manage streams" }));
    await user.click(menu.getByRole("button", { name: "Export OPML" }));
    expect(saveBlob).toHaveBeenCalledWith(expect.any(Blob), expect.stringMatching(/\.opml$/));
    await user.click(button("Edit Field notes"));
    await user.selectOptions(menu.getByRole("combobox", { name: "Category" }), "articles");
    await user.selectOptions(menu.getByRole("combobox", { name: "Refresh cadence" }), "60");
    await user.click(button("Save changes"));
    expect(api.updateSubscription).toHaveBeenCalledWith(workspaceId, "s1", {
      category: "articles", refreshIntervalMinutes: 60,
    });
    await user.click(button("Unsubscribe from Field notes"));
    expect(api.deleteSubscription).not.toHaveBeenCalled();
    api.listSubscriptions.mockResolvedValue([]);
    api.listItems.mockResolvedValue(page([]));
    await user.click(button("Unsubscribe"));
    expect(api.deleteSubscription).toHaveBeenCalledWith(workspaceId, "s1");
    expect(await screen.findByRole("heading", { name: "Your reading desk" })).toBeVisible();
  });

  it("stops a batch on workspace conflict and drops the stale desk", async () => {
    api.importItem.mockRejectedValueOnce(new ApiRequestError("Workspace identity changed", 409));
    const { user, onWorkspaceConflict } = setup();
    await ready();
    await user.keyboard("xjx");
    await user.click(button("Keep in library…"));
    await user.click(within(screen.getByRole("group", { name: "Selected entries" })).getByRole("button", { name: "Keep" }));
    expect(api.importItem).toHaveBeenCalledOnce();
    expect(onWorkspaceConflict).toHaveBeenCalledOnce();
    expect(screen.getByRole("alert")).toHaveTextContent("The workspace changed");
  });

  it("preserves matched sources and adds bounded quoted excerpts for Ask handoff", async () => {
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
    expect(onAskFromFeeds.mock.calls[0]![0].prompt.length).toBeLessThanOrEqual(20_000);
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

  it("uses server dueOnly refresh, throttles repeat wakes and emits scoped newUnread", async () => {
    const dispatched: Array<{ workspaceId?: string; unread?: number; newUnread?: number }> = [];
    const spy = vi.spyOn(window, "dispatchEvent").mockImplementation((ev) => {
      if (ev.type === "gunther:feeds-updated") dispatched.push((ev as CustomEvent).detail);
      return true;
    });
    api.refresh.mockResolvedValueOnce({
      refreshed: 1, added: 2, newUnread: 2, updated: 0, unchanged: 0, failed: 0, results: [],
    });
    const attempts = new Map<string, number>();
    const { signal } = new AbortController();
    await refreshDueFeeds(workspaceId, signal, attempts);
    await refreshDueFeeds(workspaceId, signal, attempts);
    expect(api.refresh).toHaveBeenCalledTimes(1);
    expect(api.refresh).toHaveBeenCalledWith(workspaceId, undefined, { dueOnly: true });
    expect(dispatched).toEqual([{ workspaceId, unread: 3, newUnread: 2, refreshed: true, arrivals: {} }]);
    spy.mockRestore();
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
    const attention = (await screen.findByRole("heading", { name: "In progress & needs attention" })).closest("section")!;
    expect(within(attention).getByRole("button", { name: /3 new in Feeds/ })).toBeVisible();
    await user.click(box);
    await user.keyboard("{Enter}");
    await waitFor(() => expect(homeApi.sendMessageStream).toHaveBeenCalledOnce());
  });
});
