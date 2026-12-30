import type {
  FeedCatalogEntryOut,
  FeedContentBlockOut,
  FeedGroupOut,
  FeedItemOut,
  FeedItemsPageOut,
  FeedPreferencesOut,
  FeedReaderOut,
  FeedSubscriptionOut,
  FeedTranslationOut,
} from "@gunther/contracts";
import { createHash, webcrypto } from "node:crypto";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiRequestError, requestResponse } from "../api";
import { openSettings } from "../components/SettingsLayout";
import { feedsApi, refreshDueFeeds } from "../feedsApi";
import { persistentStorage } from "../persistentStorage";
import { saveBlob } from "../saveBlob";
import { makeBase } from "../test/fixtures";
import { FeedsPage, resolveOpmlFilename } from "./FeedsPage";
import { HomePage } from "./HomePage";

const homeApi = vi.hoisted(() => ({
  health: vi.fn(async () => ({ webSearchMode: "tavily" })),
  askSkills: vi.fn(async () => []),
  modelMenu: vi.fn(async () => ({ models: [], default: null, efforts: [] })),
  homeSummary: vi.fn(),
  createSession: vi.fn(),
  sendMessageStream: vi.fn(),
}));
vi.mock("../activity/useActivity", () => ({ useActivity: () => ({ items: [] }) }));
vi.mock("../saveBlob", async (importOriginal) => ({
  ...await importOriginal<typeof import("../saveBlob")>(),
  saveBlob: vi.fn(async () => true),
}));
vi.mock("../externalLinks", async (importOriginal) => ({
  ...await importOriginal<typeof import("../externalLinks")>(),
  openExternalUrl: vi.fn(async () => true),
}));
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
const provenance = {
  catalogId: null,
  domain: null,
  language: null,
  readerPolicy: "manual",
  groupId: null,
  groupName: null,
  retryKind: null,
  editVersion: 0,
} as const;

const groupBio: FeedGroupOut = {
  id: "g-bio",
  name: "Biology",
  position: 0,
  knowledgeBaseId: "ecology",
  libraryTitle: "Ecology",
  focus: "Life sciences",
  subscriptionCount: 1,
  unreadCount: 2,
  errorCount: 1,
  createdAt: stamp,
};

const stream: FeedSubscriptionOut = {
  ...provenance,
  id: "s1",
  adapter: "rss_atom",
  category: "papers",
  title: "Field notes",
  config: { url: "https://papers.example/feed" },
  siteUrl: null,
  finalUrl: null,
  knowledgeBaseId: "design",
  libraryTitle: "Design",
  refreshIntervalMinutes: 240,
  lastFetchedAt: stamp,
  retryAfter: null,
  lastStatus: "ok",
  lastError: null,
  skippedEntriesCount: 0,
  unreadCount: 3,
  enabled: true,
  createdAt: stamp,
  updatedAt: stamp,
};
const blogStream: FeedSubscriptionOut = {
  ...provenance,
  id: "s2",
  adapter: "page_links",
  category: "articles",
  title: "Engineering Notes",
  config: { url: "https://blog.example/" },
  siteUrl: null,
  finalUrl: null,
  knowledgeBaseId: null,
  libraryTitle: null,
  refreshIntervalMinutes: 60,
  lastFetchedAt: stamp,
  retryAfter: null,
  lastStatus: "ok",
  lastError: null,
  skippedEntriesCount: 0,
  unreadCount: 1,
  enabled: true,
  createdAt: stamp,
  updatedAt: stamp,
};
const handoff = {
  knowledgeBaseId: "design",
  sourceIds: ["source-one"],
  prompt: "Compare these entries.",
  urls: [],
  feedContext: null,
};

function entry(id: string, title: string, partial: Partial<FeedItemOut> = {}): FeedItemOut {
  const url = `https://papers.example/${id}`;
  return {
    id,
    title,
    url,
    host: "papers.example",
    canonicalUrl: url,
    pdfUrl: null,
    authors: ["Jo Lin"],
    venue: null,
    identifiers: [],
    summary: "",
    publishedAt: null,
    publishedText: null,
    firstSeenAt: stamp,
    state: "unread",
    bookmarked: false,
    versionDigest: `v-${id}`,
    subscriptionIds: [stream.id],
    sources: [{ subscriptionId: stream.id, title: stream.title, adapter: stream.adapter, category: stream.category, knowledgeBaseId: "design" }],
    categories: ["papers"],
    media: [],
    readingMinutes: null,
    blocks: [],
    images: [],
    hasReaderCache: false,
    language: "en",
    depth: "summary",
    readerCapability: "web",
    translation: null,
    libraryMatches: [],
    extra: {},
    trending: null,
    ...partial,
  };
}
const first = entry("one", "Reading the landscape", {
  readerCapability: "arxiv_html",
  depth: "abstract",
  publishedAt: "2026-12-25T00:00:00Z",
  summary: "#### METHODS\nWe recorded the paths.\n\n#### RESULTS\nTwo crossed at https://papers.example/map.",
  venue: "Public spaces",
  identifiers: ["doi:10.1000/123", "arxiv:2612.12345", "pmid:101"],
  extra: { pmcid: "PMC998877" },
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
    articles: 0,
    news: 0,
    papers: 0,
    trending: 0,
    media: 0,
    discussions: 0,
    releases: 0,
  };
  for (const item of items) {
    if (item.state !== "unread") continue;
    for (const cat of new Set(item.categories)) byCategory[cat] = (byCategory[cat] ?? 0) + 1;
  }
  return {
    items,
    nextCursor,
    hasModel: true,
    counts: {
      unread: items.filter((item) => item.state === "unread").length,
      saved: items.filter((item) => item.bookmarked).length,
      all: items.length,
      byCategory,
    },
  };
}
function block(kind: FeedContentBlockOut["kind"], text: string, extra: Partial<FeedContentBlockOut> = {}): FeedContentBlockOut {
  return {
    kind,
    text,
    level: null,
    items: [],
    ordered: false,
    runs: [],
    itemRuns: [],
    caption: null,
    headers: [],
    rows: [],
    url: null,
    alt: null,
    links: [],
    ...extra,
  };
}

function translated(item: FeedItemOut, changes: Partial<FeedTranslationOut> = {}): FeedTranslationOut {
  return {
    itemId: item.id,
    scope: "card",
    targetLanguage: "zh",
    sourceLanguage: "en",
    title: "城市与自然",
    summary: changes.scope === "article" ? null : "观察路线。",
    blocks: [],
    model: "Analysis",
    truncated: false,
    cached: true,
    createdAt: stamp,
    ...changes,
  };
}

function setup() {
  const props = {
    workspaceId,
    onWorkspaceConflict: vi.fn(),
    bases,
    onNotify: vi.fn(),
    onAskFromFeeds: vi.fn(),
    onOpenItem: vi.fn(),
    onOpenBase: vi.fn(),
    onUnreadChange: vi.fn(),
    onOpenFeedsSettings: vi.fn(),
  };
  const user = userEvent.setup();
  return { user, props, ...props, ...render(<FeedsPage {...props} />) };
}
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const ready = () => screen.findByRole("button", { name: first.title });

beforeEach(() => {
  window.localStorage.clear();
  vi.stubGlobal("innerWidth", 1280);
  vi.stubGlobal("crypto", webcrypto);
  let serverPrefs: FeedPreferencesOut = {
    displayMode: "original",
    readingLanguage: null,
    viewMode: "magazine",
  };
  vi.spyOn(feedsApi, "getPreferences").mockImplementation(async () => ({ ...serverPrefs }));
  vi.spyOn(feedsApi, "savePreferences").mockImplementation(async (changes) => {
    serverPrefs = {
      displayMode: changes.displayMode ?? serverPrefs.displayMode,
      readingLanguage: changes.clearReadingLanguage
        ? null
        : (changes.readingLanguage !== undefined ? changes.readingLanguage : serverPrefs.readingLanguage),
      viewMode: changes.viewMode ?? serverPrefs.viewMode,
    };
    return { ...serverPrefs };
  });
  vi.spyOn(feedsApi, "getCatalog").mockResolvedValue({ entries: [], bridgeConfigured: false });
  vi.spyOn(feedsApi, "translateCards").mockResolvedValue({ translations: [], skippedIds: [] });
  vi.spyOn(feedsApi, "translateArticle").mockResolvedValue(translated(first, { scope: "article" }));
  vi.spyOn(feedsApi, "getCachedTranslation").mockRejectedValue(new ApiRequestError("No cached translation", 404));
  vi.spyOn(feedsApi, "preview");
  vi.spyOn(feedsApi, "subscribe");
  vi.spyOn(feedsApi, "getBridgeSettings").mockResolvedValue({
    url: "",
    hasAccessKey: false,
    accessKeyHint: null,
    radarEnabled: false,
  });
  vi.spyOn(feedsApi, "listSubscriptions").mockResolvedValue([stream]);
  vi.spyOn(feedsApi, "listGroups").mockResolvedValue([]);
  vi.spyOn(feedsApi, "createGroup").mockResolvedValue(groupBio);
  vi.spyOn(feedsApi, "updateGroup").mockResolvedValue(groupBio);
  vi.spyOn(feedsApi, "deleteGroup").mockResolvedValue(undefined);
  if (typeof feedsApi.getGroupBrief === "function") {
    vi.spyOn(feedsApi, "getGroupBrief").mockResolvedValue(null);
  }
  if (typeof feedsApi.generateGroupBrief === "function") {
    vi.spyOn(feedsApi, "generateGroupBrief").mockResolvedValue({
      groupId: "all",
      generatedAt: stamp,
      fromCache: false,
      model: "Analysis",
      language: "zh",
      itemCount: 3,
      overview: "Overview text.",
      clusters: [],
      citations: [],
    });
  }
  if (typeof feedsApi.triageGroupItems === "function") {
    vi.spyOn(feedsApi, "triageGroupItems").mockResolvedValue({
      groupId: groupBio.id,
      model: null,
      scoredAt: null,
      scores: [],
    });
  }
  vi.spyOn(feedsApi, "listItems").mockResolvedValue(page([first, second, third]));
  vi.spyOn(feedsApi, "updateItemState").mockImplementation(async (_workspace, { itemIds }) => ({ updated: itemIds.length }));
  vi.spyOn(feedsApi, "prepareAsk").mockResolvedValue(handoff);
  vi.spyOn(feedsApi, "importItem").mockImplementation(async (_workspace, itemId, { knowledgeBaseId }) => ({
    itemId,
    knowledgeBaseId: knowledgeBaseId ?? null,
    sourceId: `source-${itemId}`,
    status: "imported" as const,
    note: null,
  }));
  vi.spyOn(feedsApi, "loadImageBlob").mockResolvedValue(new Blob(["png"], { type: "image/png" }));
  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:http://127.0.0.1/img-1");
  vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined);
  vi.spyOn(feedsApi, "loadReader").mockImplementation(async (_workspace, itemId): Promise<FeedReaderOut> => {
    const item = [first, second, third].find((entry) => entry.id === itemId)!;
    return {
      itemId,
      contentDigest: "reader-" + itemId,
      language: "en",
      url: item.url,
      finalUrl: item.url,
      host: item.host,
      title: item.title,
      byline: "A. Author",
      sourceKind: item.readerCapability === "arxiv_html" ? "arxiv_html" : "web",
      blocks: [
        block("heading", "Overview", { level: 2 }),
        block("paragraph", "Clean full article text."),
      ],
      images: [block("image", "", { url: "https://cdn.example/photo.jpg", alt: "City map" })],
      truncated: false,
      cached: false,
      wordCount: 420,
      readingMinutes: 2,
    };
  });
  vi.spyOn(feedsApi, "updateSubscription").mockResolvedValue({ ...stream, category: "articles" });
  vi.spyOn(feedsApi, "deleteSubscription").mockResolvedValue(undefined);
  vi.spyOn(feedsApi, "exportOpml").mockResolvedValue({ content: "<opml />", omittedCount: 0, redactedCount: 0 });
  vi.spyOn(feedsApi, "exportPack").mockResolvedValue({
    content: '{"format":"gunther.feeds.pack","schemaVersion":1,"groups":[],"subscriptions":[{"adapter":"rss_atom"}]}',
    omittedCount: 0,
    redactedCount: 0,
  });
  vi.spyOn(feedsApi, "refresh").mockResolvedValue({
    refreshed: 1,
    added: 0,
    newUnread: 0,
    updated: 0,
    unchanged: 1,
    failed: 0,
    results: [],
  });
});
afterEach(() => vi.unstubAllGlobals());

describe("Feeds v4 Desk", () => {
  it("opens Configure Sources view, adds a catalog source, and returns preserving reading desk", async () => {
    const source: FeedCatalogEntryOut = {
      id: "indexed",
      title: "Clinical letters",
      titleZh: "临床通讯",
      domain: "medicine",
      authority: "journal",
      publisher: "Science desk",
      description: "Reports from practice",
      descriptionZh: "临床研究",
      language: "en",
      category: "papers",
      expectedDepth: "abstract",
      adapter: "europe_pmc",
      config: { query: "medicine" },
      requiresBridge: false,
      reason: "Indexed records",
      verifiedAt: stamp,
      refreshIntervalMinutes: 60,
    };
    api.getCatalog.mockResolvedValue({ entries: [source], bridgeConfigured: false });
    api.subscribe.mockResolvedValue({ ...stream, catalogId: source.id });
    const { user } = setup();
    await ready();
    const addBtn = button("Add");
    expect(addBtn).toHaveClass("gx-btn-quiet");
    await user.click(addBtn);
    const sourcesView = within(await screen.findByRole("region", { name: "Configure Sources" }));
    expect(sourcesView.getByRole("button", { name: /Curated Directory/i })).toBeVisible();
    await user.click(sourcesView.getByRole("button", { name: /Medicine/i }));
    expect(await sourcesView.findByText(/Clinical letters/)).toBeVisible();
    await user.click(sourcesView.getByRole("button", { name: "Back to reading" }));
    expect(await ready()).toBeVisible();
  });

  it("renders clickable IdentifierPill (including extra.pmcid), clickable PDF without download, and clickable Source URL", async () => {
    const { user } = setup();
    await ready();
    await user.click(button(first.title));
    const article = within(screen.getByRole("article"));
    expect(article.getByRole("link", { name: /DOI 10\.1000\/123/ })).toHaveAttribute("href", "https://doi.org/10.1000/123");
    expect(article.getByRole("link", { name: /arXiv 2612\.12345/ })).toHaveAttribute("href", "https://arxiv.org/abs/2612.12345");
    expect(article.getByRole("link", { name: /PMID 101/ })).toHaveAttribute("href", "https://pubmed.ncbi.nlm.nih.gov/101/");
    expect(article.getByRole("link", { name: /PMCID PMC998877/ })).toHaveAttribute("href", "https://pmc.ncbi.nlm.nih.gov/articles/PMC998877/");

    const pdfLink = article.getByRole("link", { name: "PDF" });
    expect(pdfLink).toHaveAttribute("href", "https://papers.example/one.pdf");
    expect(pdfLink).not.toHaveAttribute("download");

    // Plain-text URL in summary is auto-linked
    expect(article.getByRole("link", { name: "https://papers.example/map" })).toHaveAttribute("href", "https://papers.example/map");

    // Source URL inside Details & provenance is clickable
    await user.click(article.getByText("Details & provenance"));
    expect(article.getByRole("link", { name: first.canonicalUrl })).toHaveAttribute("href", first.canonicalUrl);
    expect(article.getByRole("button", { name: "Copy Source URL" })).toBeVisible();

    // Reader toolbar Open link has visible label
    expect(screen.getByRole("link", { name: `Open ${first.host}` })).toHaveTextContent("Open");
  });

  it("renders trending rank pill, TrendingStrip, related links, and sends Investigate in Ask with mode", async () => {
    const trendingItem = entry("trend-1", "Breakthrough battery report", {
      categories: ["trending"],
      trending: {
        rank: 2,
        heatLabel: "412 points",
        heatValue: 412,
        heatKind: "points",
        discussionUrl: "https://news.ycombinator.com/item?id=99",
        relatedLinks: [{ text: "Paper PDF", url: "https://arxiv.org/abs/2612.99999" }],
      },
    });
    const investigateHandoff = { ...handoff, feedContext: "Quoted trending context" };
    api.prepareAsk.mockResolvedValue(investigateHandoff);
    api.listItems.mockResolvedValue(page([trendingItem]));
    const { user, onAskFromFeeds } = setup();
    const card = await screen.findByRole("button", { name: trendingItem.title });
    expect(within(card).getByText("#2")).toHaveClass("is-top");
    expect(within(card).getByText("412 points")).toBeVisible();

    await user.click(card);
    const strip = within(screen.getByRole("region", { name: "Trending context" }));
    expect(strip.getByText("#2")).toBeVisible();
    expect(strip.getByRole("link", { name: /Discussion/ })).toHaveAttribute("href", "https://news.ycombinator.com/item?id=99");
    expect(strip.getByRole("link", { name: "Paper PDF" })).toHaveAttribute("href", "https://arxiv.org/abs/2612.99999");

    await user.click(strip.getByRole("button", { name: "Investigate in Ask" }));
    expect(api.prepareAsk).toHaveBeenCalledWith(workspaceId, {
      itemIds: [trendingItem.id],
      knowledgeBaseId: "design",
      mode: "investigate",
      expectedVersions: { [trendingItem.id]: trendingItem.versionDigest },
    });
    expect(onAskFromFeeds).toHaveBeenCalledWith(investigateHandoff);
  });

  it("shows persistent inline ReaderRecoveryBanner when reader fails and clears it on Retry", async () => {
    api.loadReader.mockRejectedValueOnce(new Error("Publisher returned 403"));
    const { user } = setup();
    await ready();
    await user.click(button(first.title));
    await user.click(within(screen.getByRole("article")).getByRole("button", { name: "Read full paper" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Publisher returned 403");
    expect(within(alert).getByRole("link", { name: `Open on ${first.host}` })).toHaveAttribute("href", first.url);
    expect(within(alert).getByRole("link", { name: /Open PDF/ })).toHaveAttribute("href", first.pdfUrl);
    // Summary remains visible during failure
    expect(screen.getByText(/We recorded the paths/)).toBeVisible();

    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Clean full article text.")).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("keeps ReaderRecoveryBanner mounted with Retry focus while a retry is in flight", async () => {
    let finishRetry!: (value: FeedReaderOut) => void;
    const retryPromise = new Promise<FeedReaderOut>((resolve) => { finishRetry = resolve; });
    api.loadReader.mockRejectedValueOnce(new Error("Temporary 502")).mockReturnValueOnce(retryPromise);
    const { user } = setup();
    await ready();
    await user.click(button(first.title));
    await user.click(within(screen.getByRole("article")).getByRole("button", { name: "Read full paper" }));
    const alert = await screen.findByRole("alert");
    const retryBtn = within(alert).getByRole("button", { name: "Retry" });
    await user.click(retryBtn);
    expect(screen.getByRole("alert")).toHaveTextContent("Temporary 502");
    expect(retryBtn).toBeDisabled();
    expect(retryBtn).toBeVisible();
    await act(async () => {
      finishRetry({
        itemId: first.id,
        contentDigest: "reader-one",
        language: "en",
        url: first.url,
        finalUrl: first.url,
        host: first.host,
        title: first.title,
        byline: "A. Author",
        sourceKind: "arxiv_html",
        blocks: [block("paragraph", "Recovered article text.")],
        images: [],
        truncated: false,
        cached: false,
        wordCount: 120,
        readingMinutes: 1,
      });
      await retryPromise;
    });
    expect(await screen.findByText("Recovered article text.")).toBeVisible();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("hydrates viewMode synchronously from persistentStorage and preserves it on T shortcut", async () => {
    const splitPrefs: FeedPreferencesOut = { displayMode: "original", readingLanguage: "en", viewMode: "split" };
    persistentStorage.setItem(`gunther:feeds-prefs:${workspaceId}`, JSON.stringify(splitPrefs));
    api.getPreferences.mockResolvedValue(splitPrefs);
    api.savePreferences.mockImplementation(async (changes) => ({
      displayMode: changes.displayMode ?? splitPrefs.displayMode,
      readingLanguage: changes.clearReadingLanguage
        ? null
        : (changes.readingLanguage !== undefined ? changes.readingLanguage : splitPrefs.readingLanguage),
      viewMode: changes.viewMode ?? splitPrefs.viewMode,
    }));
    const { user } = setup();
    await ready();
    // Split pane is open immediately on first load without clicking Split
    expect(screen.getByRole("article")).toBeVisible();
    expect(button("Split")).toHaveAttribute("aria-pressed", "true");

    await user.keyboard("t");
    expect(api.savePreferences).toHaveBeenCalledWith(
      { displayMode: "bilingual", readingLanguage: "en" },
      workspaceId,
    );
    expect(button("Split")).toHaveAttribute("aria-pressed", "true");
    expect(JSON.parse(persistentStorage.getItem(`gunther:feeds-prefs:${workspaceId}`)!)).toMatchObject({
      viewMode: "split",
      displayMode: "bilingual",
    });
  });

  it("uses group default library as fallback Keep destination, generates Brief, opens citation, and investigates cluster", async () => {
    const bioStream: FeedSubscriptionOut = {
      ...blogStream,
      id: "s-bio",
      title: "Bio Dispatch",
      groupId: groupBio.id,
      groupName: groupBio.name,
      knowledgeBaseId: null,
      libraryTitle: null,
    };
    const bioItem = entry("bio-1", "CRISPR field trial update", {
      categories: ["news"],
      subscriptionIds: [bioStream.id],
      sources: [{ subscriptionId: bioStream.id, title: bioStream.title, adapter: bioStream.adapter, category: "news", knowledgeBaseId: null }],
    });
    const briefSpy = vi.spyOn(feedsApi, "generateGroupBrief").mockResolvedValue({
      groupId: groupBio.id,
      generatedAt: stamp,
      fromCache: false,
      model: "Analysis",
      language: "zh",
      itemCount: 1,
      overview: "Key developments in gene editing.",
      clusters: [{
        id: "c1",
        headline: "CRISPR trials advance",
        summary: "Field trial updates reported progress.",
        whyItMatters: "Signals clinical momentum.",
        itemIds: [bioItem.id],
      }],
      citations: [{
        id: bioItem.id,
        title: bioItem.title,
        publisher: "Bio Dispatch",
        url: bioItem.url,
        publishedAt: stamp,
      }],
    });
    api.listGroups.mockResolvedValue([groupBio]);
    api.listSubscriptions.mockResolvedValue([bioStream]);
    api.listItems.mockResolvedValue(page([bioItem]));
    const { user } = setup();
    await screen.findByRole("button", { name: bioItem.title });
    await user.click(button(/^Biology/));
    expect(button("Brief")).toBeVisible();

    await user.click(button("Brief"));
    expect(briefSpy).toHaveBeenCalledWith(workspaceId, groupBio.id, { language: "zh" });
    const card = within(await screen.findByRole("region", { name: "Biology Brief" }));
    expect(card.getByText("CRISPR trials advance")).toBeVisible();

    await user.click(card.getByRole("button", { name: "Investigate in Ask" }));
    expect(api.prepareAsk).toHaveBeenCalledWith(workspaceId, {
      itemIds: [bioItem.id],
      knowledgeBaseId: null,
      mode: "investigate",
      fromBrief: true,
      groupId: groupBio.id,
      expectedVersions: { [bioItem.id]: bioItem.versionDigest },
    });

    await user.click(card.getByRole("button", { name: /Citation 1:/ }));
    expect(screen.getByRole("heading", { name: bioItem.title })).toBeVisible();
    // Stream has null knowledgeBaseId, so destination falls back to groupBio.knowledgeBaseId ("ecology" -> "Ecology")
    expect(button(/Keep in Ecology/)).toBeVisible();
  });

  it("hides Score signal when group.focus is empty and scores/filters non-destructively when focus is set", async () => {
    const noFocusGroup: FeedGroupOut = { ...groupBio, id: "g-plain", name: "General", focus: null };
    const focusStream: FeedSubscriptionOut = {
      ...blogStream,
      id: "s-focus",
      title: "Focus Feed",
      groupId: groupBio.id,
      groupName: groupBio.name,
      knowledgeBaseId: null,
      libraryTitle: null,
    };
    const plainStream: FeedSubscriptionOut = {
      ...blogStream,
      id: "s-plain",
      title: "Plain Feed",
      groupId: noFocusGroup.id,
      groupName: noFocusGroup.name,
      knowledgeBaseId: null,
      libraryTitle: null,
    };
    const hiItem = entry("hi-1", "Breakthrough enzyme design", {
      categories: ["news"],
      subscriptionIds: [focusStream.id],
      sources: [{ subscriptionId: focusStream.id, title: focusStream.title, adapter: focusStream.adapter, category: "news", knowledgeBaseId: null }],
    });
    const loItem = entry("lo-1", "Routine conference notice", {
      categories: ["news"],
      subscriptionIds: [focusStream.id],
      sources: [{ subscriptionId: focusStream.id, title: focusStream.title, adapter: focusStream.adapter, category: "news", knowledgeBaseId: null }],
    });
    api.listGroups.mockResolvedValue([groupBio, noFocusGroup]);
    api.listSubscriptions.mockResolvedValue([focusStream, plainStream]);
    api.listItems.mockResolvedValue(page([hiItem, loItem]));
    const triageSpy = vi.spyOn(feedsApi, "triageGroupItems")
      .mockResolvedValueOnce({ groupId: groupBio.id, model: null, scoredAt: null, scores: [] })
      .mockResolvedValueOnce({
        groupId: groupBio.id,
        model: "Analysis",
        scoredAt: stamp,
        scores: [
          { itemId: hiItem.id, signal: "high", reason: "Matches life sciences focus", fromCache: false },
          { itemId: loItem.id, signal: "low", reason: "Administrative notice", fromCache: false },
        ],
      });
    const { user } = setup();
    await screen.findByRole("button", { name: hiItem.title });
    await user.click(button(/^General/));
    expect(screen.queryByRole("button", { name: "Score signal" })).not.toBeInTheDocument();

    await user.click(button(/^Biology/));
    const scoreBtn = button("Score signal");
    expect(scoreBtn).toBeVisible();
    await user.click(scoreBtn);
    await waitFor(() => expect(triageSpy).toHaveBeenLastCalledWith(workspaceId, groupBio.id, {
      itemIds: [hiItem.id, loItem.id],
      language: "zh",
    }));

    expect(await screen.findByText("High signal")).toBeVisible();
    const loCard = screen.getByRole("button", { name: loItem.title }).closest(".feed-entry");
    expect(loCard).toHaveClass("is-low-signal");
    expect(screen.getByRole("button", { name: hiItem.title })).toHaveAccessibleDescription(/High signal: Matches life sciences focus/);
    expect(screen.getByRole("button", { name: loItem.title })).toHaveAccessibleDescription(/Low signal: Administrative notice/);

    const signalFilter = within(screen.getByRole("group", { name: "Signal filter" }));
    await user.click(signalFilter.getByRole("button", { name: "High signal (1)" }));
    expect(screen.getByRole("button", { name: hiItem.title })).toBeVisible();
    expect(screen.queryByRole("button", { name: loItem.title })).not.toBeInTheDocument();

    // Mark read while High signal filter is active must touch ONLY displayed items.
    await user.click(button("Mark read"));
    await waitFor(() => expect(api.updateItemState).toHaveBeenCalledWith(workspaceId, {
      itemIds: [hiItem.id],
      state: "read",
    }));
  });

  it("shows empty High signal state in Split view without a ghost reader pane", async () => {
    const focusStream: FeedSubscriptionOut = {
      ...blogStream,
      id: "s-focus2",
      title: "Focus Feed",
      groupId: groupBio.id,
      groupName: groupBio.name,
      knowledgeBaseId: null,
      libraryTitle: null,
    };
    const loItem = entry("lo-only", "Low relevance item", {
      categories: ["news"],
      subscriptionIds: [focusStream.id],
      sources: [{ subscriptionId: focusStream.id, title: focusStream.title, adapter: focusStream.adapter, category: "news", knowledgeBaseId: null }],
    });
    api.listGroups.mockResolvedValue([groupBio]);
    api.listSubscriptions.mockResolvedValue([focusStream]);
    api.listItems.mockResolvedValue(page([loItem]));
    vi.spyOn(feedsApi, "triageGroupItems").mockResolvedValue({
      groupId: groupBio.id,
      model: "Analysis",
      scoredAt: stamp,
      scores: [{ itemId: loItem.id, signal: "low", reason: "Off topic", fromCache: true }],
    });
    const { user } = setup();
    await screen.findByRole("button", { name: loItem.title });
    await user.click(button(/^Biology/));
    await user.click(button("Split"));
    expect(screen.getByRole("article")).toBeVisible();
    const signalFilter = within(await screen.findByRole("group", { name: "Signal filter" }));
    await user.click(signalFilter.getByRole("button", { name: "High signal (0)" }));
    expect(screen.getByText("No high-signal items in this view.")).toBeVisible();
    expect(screen.queryByRole("article")).not.toBeInTheDocument();
  });

  it("does not strand Feeds on Opening feeds when pressing M (feed-view) before getPreferences resolves", async () => {
    let finishGet!: (value: FeedPreferencesOut) => void;
    api.getPreferences.mockReturnValue(new Promise((resolve) => { finishGet = resolve; }));
    api.savePreferences.mockResolvedValue({ displayMode: "original", readingLanguage: "en", viewMode: "split" });
    const { user, container } = setup();
    await user.keyboard("m");
    expect(container.querySelector(".feed-desk")).toHaveAttribute("data-view", "split");
    expect(await ready()).toBeVisible();
    await act(async () => {
      finishGet({ displayMode: "original", readingLanguage: "en", viewMode: "magazine" });
    });
  });

  it("closes GroupBriefCard error state on Hide and keeps card visible when items are empty", async () => {
    api.listItems.mockResolvedValue(page([]));
    vi.spyOn(feedsApi, "generateGroupBrief").mockRejectedValueOnce(new ApiRequestError("Needs model", 409));
    const { user } = setup();
    await screen.findByRole("heading", { name: "You’re all caught up." });
    await user.click(button("Brief"));
    const card = within(await screen.findByRole("region", { name: "Desk Brief" }));
    expect(card.getByText("Set up an Analysis model to generate briefs.")).toBeVisible();
    await user.click(card.getByRole("button", { name: "Hide brief" }));
    expect(screen.queryByRole("region", { name: "Desk Brief" })).not.toBeInTheDocument();
  });

  it("forwards subscriptionId and expectedVersions to prepareAsk when scoped to a stream", async () => {
    const { user } = setup();
    await ready();
    await user.click(button(/^Field notes/));
    await user.click(button(first.title));
    await user.click(button("Ask"));
    expect(api.prepareAsk).toHaveBeenCalledWith(workspaceId, {
      itemIds: [first.id],
      knowledgeBaseId: "design",
      mode: "summarize",
      subscriptionId: stream.id,
      expectedVersions: { [first.id]: first.versionDigest },
    });
  });

  it("does not show Publisher retry window for automatic retryKind and uses neutral wording for legacy null waits", async () => {
    api.refresh.mockResolvedValueOnce({
      refreshed: 0,
      added: 0,
      newUnread: 0,
      updated: 0,
      unchanged: 0,
      failed: 0,
      results: [{
        subscriptionId: stream.id,
        title: stream.title,
        status: "waiting",
        added: 0,
        newUnread: 0,
        error: null,
        retryAfter: "2026-12-26T09:00:00Z",
        retryKind: "automatic",
      }],
    });
    const { user, onNotify } = setup();
    await ready();
    await user.click(button("Refresh"));
    await waitFor(() => expect(onNotify).toHaveBeenCalledWith("Streams are up to date."));
    expect(onNotify).not.toHaveBeenCalledWith(expect.stringMatching(/Publisher retry window/i));

    api.refresh.mockResolvedValueOnce({
      refreshed: 0,
      added: 0,
      newUnread: 0,
      updated: 0,
      unchanged: 0,
      failed: 0,
      results: [{
        subscriptionId: stream.id,
        title: stream.title,
        status: "waiting",
        added: 0,
        newUnread: 0,
        error: null,
        retryAfter: "2026-12-26T09:00:00Z",
        retryKind: null,
      }],
    });
    await user.click(button("Refresh"));
    await waitFor(() => expect(onNotify).toHaveBeenCalledWith(expect.stringMatching(/^Waiting until /)));
    expect(onNotify).not.toHaveBeenCalledWith(expect.stringMatching(/Publisher retry window/i));
  });

  it("keeps cached viewMode on frame 1 while gating T shortcut until server hydration completes", async () => {
    let finishPrefs!: (value: FeedPreferencesOut) => void;
    const pendingPrefs = new Promise<FeedPreferencesOut>((resolve) => { finishPrefs = resolve; });
    const cached: FeedPreferencesOut = { displayMode: "original", readingLanguage: "zh", viewMode: "split" };
    persistentStorage.setItem(`gunther:feeds-prefs:${workspaceId}`, JSON.stringify(cached));
    api.getPreferences.mockReturnValue(pendingPrefs);
    const { user, container } = setup();
    expect(container.querySelector(".feed-desk")).toHaveAttribute("data-view", "split");
    await user.keyboard("t");
    expect(api.savePreferences).not.toHaveBeenCalled();
    await act(async () => {
      finishPrefs({ displayMode: "original", readingLanguage: "en", viewMode: "split" });
      await pendingPrefs;
    });
    await ready();
    expect(button("Split")).toHaveAttribute("aria-pressed", "true");
  });

  it("scopes destinationFor, format shelves, and keeps heartbeat visible inside an active group", async () => {
    const bioStream: FeedSubscriptionOut = {
      ...blogStream,
      id: "s-bio",
      title: "Bio Dispatch",
      category: "news",
      groupId: groupBio.id,
      groupName: groupBio.name,
      knowledgeBaseId: null,
      libraryTitle: null,
      unreadCount: 1,
    };
    const otherStream: FeedSubscriptionOut = {
      ...stream,
      id: "s-other",
      title: "Design Papers",
      category: "papers",
      groupId: null,
      groupName: null,
      knowledgeBaseId: "design",
      libraryTitle: "Design",
      unreadCount: 2,
    };
    const crossItem = entry("cross-1", "Shared ecology note", {
      categories: ["news", "papers"],
      subscriptionIds: [otherStream.id, bioStream.id],
      sources: [
        { subscriptionId: otherStream.id, title: otherStream.title, adapter: otherStream.adapter, category: "papers", knowledgeBaseId: "design" },
        { subscriptionId: bioStream.id, title: bioStream.title, adapter: bioStream.adapter, category: "news", knowledgeBaseId: null },
      ],
    });
    api.listGroups.mockResolvedValue([groupBio]);
    api.listSubscriptions.mockResolvedValue([otherStream, bioStream]);
    api.listItems.mockResolvedValue(page([crossItem]));
    const { user } = setup();
    await screen.findByRole("button", { name: crossItem.title });
    await user.click(button(/^Biology/));
    // Heartbeat stays visible alongside group masthead.
    expect(screen.getByRole("status")).toBeVisible();
    // Unpopulated format outside the active group is hidden.
    const formats = within(screen.getByRole("group", { name: "Content formats" }));
    expect(formats.getByRole("button", { name: /^News/ })).toBeVisible();
    expect(formats.queryByRole("button", { name: /^Articles/ })).not.toBeInTheDocument();

    // Out-of-group stream ("Design") must not override the active group's default library ("Ecology").
    await user.click(button(crossItem.title));
    expect(button(/Keep in Ecology/)).toBeVisible();
  });

  it("drops late Ask and OPML responses after unmounting or switching workspace", async () => {
    let finishAsk!: (value: typeof handoff) => void;
    let finishOpml!: (value: { content: string; omittedCount: number; redactedCount: number }) => void;
    api.prepareAsk.mockReturnValue(new Promise((resolve) => { finishAsk = resolve; }));
    api.exportOpml.mockReturnValue(new Promise((resolve) => { finishOpml = resolve; }));
    const { user, onAskFromFeeds, unmount } = setup();
    await ready();
    await user.keyboard("a");
    unmount();
    await act(async () => { finishAsk(handoff); });
    expect(onAskFromFeeds).not.toHaveBeenCalled();

    vi.mocked(saveBlob).mockClear();
    const secondMount = setup();
    await ready();
    await secondMount.user.click(button("Configure sources"));
    const view = within(await screen.findByRole("region", { name: "Configure Sources" }));
    await secondMount.user.click(view.getByRole("button", { name: "Export feeds" }));
    await secondMount.user.click(await screen.findByRole("menuitem", { name: "Export OPML (.opml)" }));
    secondMount.unmount();
    await act(async () => { finishOpml({ content: "<opml />", omittedCount: 0, redactedCount: 0 }); });
    expect(saveBlob).not.toHaveBeenCalled();
  });

  it("suppresses stale export rejection toasts and workspace conflicts after unmount", async () => {
    let rejectExport!: (reason: unknown) => void;
    api.exportPack.mockReturnValue(new Promise((_resolve, reject) => { rejectExport = reject; }));
    const { user, onNotify, onWorkspaceConflict, unmount } = setup();
    await ready();
    await user.click(button("Configure sources"));
    const view = within(await screen.findByRole("region", { name: "Configure Sources" }));
    await user.click(view.getByRole("button", { name: "Export feeds" }));
    await user.click(await screen.findByRole("menuitem", { name: "Export Gunther Pack (.json)" }));
    unmount();
    onNotify.mockClear();
    onWorkspaceConflict.mockClear();
    await act(async () => { rejectExport(new ApiRequestError("Workspace changed", 409)); });
    expect(onNotify).not.toHaveBeenCalled();
    expect(onWorkspaceConflict).not.toHaveBeenCalled();
  });

  it("falls back to generic filename when a single-group name is redacted and warns when all sources are omitted", async () => {
    const secretGroup: FeedGroupOut = {
      id: "grp_secret",
      name: "SecretBridgeKey",
      position: 0,
      knowledgeBaseId: null,
      libraryTitle: null,
      focus: null,
      subscriptionCount: 1,
      unreadCount: 0,
      errorCount: 0,
      createdAt: "2026-12-29T00:00:00Z",
    };
    api.listGroups.mockResolvedValue([secretGroup]);
    api.listSubscriptions.mockResolvedValue([{ ...stream, groupId: "grp_secret", groupName: "SecretBridgeKey" }]);
    api.exportPack.mockResolvedValueOnce({
      content: '{"format":"gunther.feeds.pack","schemaVersion":1,"groups":[],"subscriptions":[{"adapter":"rss_atom"}]}',
      omittedCount: 1,
      redactedCount: 1,
    });
    vi.mocked(saveBlob).mockClear();
    const { user, onNotify } = setup();
    await ready();
    await user.click(button("Configure sources"));
    const view = within(await screen.findByRole("region", { name: "Configure Sources" }));
    await user.click(view.getByRole("button", { name: "Export group SecretBridgeKey" }));
    await waitFor(() => expect(saveBlob).toHaveBeenCalledWith(
      expect.any(Blob),
      "gunther-feeds.gunther-feeds.json",
      expect.objectContaining({ shouldCommit: expect.any(Function) }),
    ));
    expect(onNotify).toHaveBeenLastCalledWith("Feeds pack exported (1 source omitted for privacy, 1 field redacted).");
    expect(onNotify.mock.calls.at(-1)?.[0]).not.toContain("SecretBridgeKey");

    // When 0 subscriptions remain after privacy filtering, warn without saving an empty file.
    vi.mocked(saveBlob).mockClear();
    api.exportPack.mockResolvedValueOnce({
      content: '{"format":"gunther.feeds.pack","schemaVersion":1,"groups":[],"subscriptions":[]}',
      omittedCount: 1,
      redactedCount: 0,
    });
    await user.click(view.getByRole("button", { name: "Export group SecretBridgeKey" }));
    await waitFor(() => expect(onNotify).toHaveBeenLastCalledWith("No exportable sources remained after privacy filtering."));
    expect(saveBlob).not.toHaveBeenCalled();
  });

  it("derives single-group OPML filename from the exported folder attribute rather than raw UI groupName", () => {
    const xml = '<opml version="2.0"><body><outline text="SafeFolder" title="SafeFolder"><outline type="rss" xmlUrl="https://example.com/feed.xml" /></outline></body></opml>';
    expect(resolveOpmlFilename(xml, { groupId: "grp_1", redactedCount: 0 })).toBe("SafeFolder.opml");
    expect(resolveOpmlFilename(xml, { groupId: "grp_1", redactedCount: 1 })).toBe("gunther-feeds.opml");
    expect(resolveOpmlFilename(xml, { redactedCount: 0 })).toBe("gunther-feeds.opml");
    expect(resolveOpmlFilename('<opml version="2.0"><body><outline type="rss" xmlUrl="https://example.com/feed.xml" /></body></opml>', { groupId: "grp_1", redactedCount: 0 })).toBe("gunther-feeds.opml");
  });

  it("restores focus to the opener button when closing Configure Sources", async () => {
    const { user } = setup();
    await ready();
    const trigger = button("Configure sources");
    await user.click(trigger);
    const view = within(await screen.findByRole("region", { name: "Configure Sources" }));
    await user.click(view.getByRole("button", { name: "Back to reading" }));
    await waitFor(() => expect(button("Configure sources")).toHaveFocus());
  });

  it("uses scalar offsets for inline links, rejects unsafe runs and keeps tables and figures in article order", async () => {
    const href = "https://papers.example/details";
    const photo = block("image", "", { url: "https://cdn.example/map.jpg", caption: "River map", alt: "River" });
    api.listItems.mockResolvedValue(page([{
      ...first,
      language: "other",
      blocks: [
        block("heading", "Context"),
        block("paragraph", "🧭读 docs here", {
          runs: [{ start: 3, end: 7, marks: ["strong", "code"], href }],
          links: [{ text: "legacy link", url: href }],
        }),
        block("heading", "Measurements"),
        block("paragraph", "unsafe", { runs: [{ start: 0, end: 6, marks: ["em"], href: "javascript:alert(1)" }] }),
        block("paragraph", "short", { runs: [{ start: 1, end: 100, marks: ["strong"], href }] }),
        photo,
        block("table", "", { headers: ["Site", "Count"], rows: [["North", "42"]], caption: "Crossings" }),
        block("heading", "Discussion"),
      ],
      images: [photo],
    }]));
    const { user } = setup();
    await ready();
    await user.click(button(first.title));
    const article = within(screen.getByRole("article"));
    const link = article.getByRole("link", { name: "docs" });
    expect(link).toHaveAttribute("href", href);
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(link.querySelector("strong code")).toHaveTextContent("docs");
    expect(article.queryByText("legacy link")).toBeNull();
    expect(article.getByText("unsafe").closest("a, em")).toBeNull();
    expect(article.getByText("short").closest("strong")).toBeNull();
    expect(article.getByRole("columnheader", { name: "Count" })).toBeVisible();
    expect(article.getByRole("cell", { name: "42" })).toBeVisible();
    expect(article.getByRole("region", { name: "Crossings" })).toHaveAttribute("tabindex", "0");
    expect(article.getAllByRole("button", { name: /Show image from/ })).toHaveLength(1);
    expect(api.loadImageBlob).not.toHaveBeenCalled();
    await user.click(article.getByText(/Contents · 3 sections/));
    expect(screen.getByRole("article").querySelector('[lang="other"]')).toBeNull();
    await user.click(article.getByRole("button", { name: "Measurements" }));
    expect(article.getByRole("heading", { name: "Measurements" })).toHaveFocus();
  });

  it("can load full papers alongside a PDF and limits automatic fetches to explicit opens", async () => {
    api.listSubscriptions.mockResolvedValue([{ ...stream, readerPolicy: "on_open" }]);
    const { user } = setup();
    await ready();
    await user.click(button("Split"));
    expect(api.loadReader).not.toHaveBeenCalled();
    const paper = within(screen.getByRole("article"));
    await user.click(paper.getByRole("button", { name: "Read full paper" }));
    expect(api.loadReader).toHaveBeenCalledWith(workspaceId, first.id, first.versionDigest);
    expect(button("Copy BibTeX")).toBeVisible();
    await user.click(button(third.title));
    await user.click(button(third.title));
    expect(api.loadReader).toHaveBeenCalledWith(workspaceId, third.id, third.versionDigest, {
      mode: "on_open",
      subscriptionId: stream.id,
    });
    expect(api.loadReader).toHaveBeenCalledTimes(2);
    expect(api.importItem).not.toHaveBeenCalled();
  });

  it("uses the exact auto-reader owner on shared items and respects a null owner", async () => {
    const shared = { subscriptionIds: [blogStream.id, stream.id], sources: [...second.sources, ...third.sources] };
    const blocked = { ...second, ...shared, autoReaderEligible: false };
    const unowned = { ...first, ...shared, autoReaderEligible: true, autoReaderSubscriptionId: null };
    const upgraded: FeedItemOut = {
      ...third,
      ...shared,
      depth: "unknown",
      autoReaderEligible: true,
      autoReaderSubscriptionId: stream.id,
    };
    api.listItems.mockResolvedValue(page([blocked, unowned, upgraded]));
    api.listSubscriptions.mockResolvedValue([
      { ...blogStream, readerPolicy: "on_open" },
      { ...stream, readerPolicy: "on_open" },
    ]);
    const { user } = setup();
    await ready();
    for (const item of [blocked, unowned]) {
      await user.click(button(item.title));
      expect(api.loadReader).not.toHaveBeenCalled();
      await user.click(button("Back"));
    }
    await user.click(button(upgraded.title));
    expect(api.loadReader).toHaveBeenCalledOnce();
    expect(api.loadReader).toHaveBeenCalledWith(workspaceId, upgraded.id, upgraded.versionDigest, {
      mode: "on_open",
      subscriptionId: stream.id,
    });
  });

  it("waits for the saved reading language before accepting the translation shortcut", async () => {
    let finish!: (prefs: FeedPreferencesOut) => void;
    const pending = new Promise<FeedPreferencesOut>((resolve) => { finish = resolve; });
    api.getPreferences.mockReturnValue(pending);
    const { user } = setup();
    await user.keyboard("t");
    expect(api.savePreferences).not.toHaveBeenCalled();
    await act(async () => {
      finish({ displayMode: "original", readingLanguage: "en", viewMode: "magazine" });
      await pending;
    });
    await ready();
    await user.keyboard("t");
    expect(api.savePreferences).toHaveBeenCalledOnce();
    expect(api.savePreferences).toHaveBeenCalledWith({ displayMode: "bilingual", readingLanguage: "en" }, workspaceId);
  });

  it("switches reading modes, pairs translated paragraphs and retains the original", async () => {
    const paragraph = "The paths crossed twice.";
    const original = { ...first, blocks: [block("paragraph", paragraph)] };
    api.listItems.mockResolvedValue(page([original, second]));
    const staleTitle = "过期标题";
    const stale = translated(second, { title: staleTitle, sourceDigest: "0".repeat(64) });
    api.translateCards.mockResolvedValue({ translations: [translated(first), stale], skippedIds: [] });
    api.translateArticle.mockResolvedValue(translated(first, {
      scope: "article",
      blocks: [{ index: 0, text: "路径交叉两次。", items: null, caption: null, headers: null, rows: null }],
    }));
    const { user } = setup();
    await ready();
    const modes = within(screen.getByRole("group", { name: "Desk display mode" }));
    await user.click(modes.getByRole("button", { name: "双语" }));
    expect(await screen.findByRole("button", { name: "城市与自然" })).toHaveTextContent(first.title);
    expect(api.translateCards).toHaveBeenCalledOnce();
    const digest = ({ summary, title }: FeedItemOut) =>
      createHash("sha256").update(JSON.stringify({ summary, title })).digest("hex");
    expect(api.translateCards).toHaveBeenCalledWith(workspaceId, {
      itemIds: [original.id, second.id],
      targetLanguage: "zh",
      expectedDigests: { [original.id]: digest(original), [second.id]: digest(second) },
    });
    expect(button(second.title)).toBeVisible();
    expect(screen.queryByText(staleTitle)).toBeNull();
    await user.click(button("城市与自然"));
    const article = within(screen.getByRole("article"));
    expect(await article.findByText("路径交叉两次。")).toHaveClass("feed-bi-trans");
    expect(article.getByText(paragraph)).toBeVisible();
    expect(api.translateArticle).toHaveBeenCalledWith(workspaceId, first.id, {
      source: "feed",
      expectedVersion: first.versionDigest,
      targetLanguage: "zh",
    });
    await user.click(within(screen.getByRole("group", { name: "Reader display mode" })).getByRole("button", { name: "译文" }));
    expect(article.queryByText(paragraph)).toBeNull();
    expect(article.getByText("路径交叉两次。")).toBeVisible();
    await user.click(article.getByRole("button", { name: "Show original" }));
    expect(article.getByText(paragraph)).toBeVisible();
    expect(api.savePreferences).toHaveBeenLastCalledWith({ displayMode: "original" }, workspaceId);
    expect(original.blocks[0]?.text).toBe(paragraph);
    expect(api.listItems.mock.calls.filter(([, params]) => params?.tab === "unread")).toHaveLength(1);
    expect(api.translateArticle).toHaveBeenCalledOnce();
  });

  it("offers model settings when a language filter is in use and translation needs a model", async () => {
    api.listItems.mockResolvedValue({ ...page([first]), hasModel: false });
    const { user } = setup();
    await ready();
    await user.click(within(screen.getByRole("group", { name: "Language filter" })).getByRole("button", { name: "EN" }));
    await waitFor(() => expect(api.listItems).toHaveBeenLastCalledWith(workspaceId, { tab: "unread", language: "en" }));
    await user.keyboard("t");
    await user.click(await screen.findByRole("button", { name: "Settings → Models" }));
    expect(openSettings).toHaveBeenCalledWith("models");
    expect(api.translateCards).not.toHaveBeenCalled();
    expect(api.translateArticle).not.toHaveBeenCalled();
  });

  it("filters by populated formats and switches between Magazine, Split, and Focus views", async () => {
    const { user } = setup();
    await ready();
    expect(screen.queryByRole("article")).not.toBeInTheDocument();
    // Unpopulated format shelves are hidden once streams exist
    expect(screen.queryByRole("button", { name: /^Releases/ })).not.toBeInTheDocument();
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
    expect(api.prepareAsk).toHaveBeenCalledWith(workspaceId, {
      itemIds: ["two"],
      knowledgeBaseId: null,
      mode: "summarize",
      expectedVersions: { two: "v-two" },
    });
    expect(onAskFromFeeds).toHaveBeenCalledWith(handoff);
  });

  it("treats summaries as text and never renders unsafe links or auto-fetched images", async () => {
    api.listItems.mockResolvedValue(page([{
      ...first,
      url: "javascript:alert(1)",
      publishedAt: null,
      publishedText: "Winter 2026",
      summary: '<img src="https://counter.example/t"><script>void 0</script>',
    }]));
    const { user, container } = setup();
    await ready();
    await user.click(button("Split"));
    expect(container.querySelector("img, script, iframe")).toBeNull();
    expect(within(screen.getByRole("article")).getByText(/<img src/)).toBeVisible();
  });

  it("exports pack/OPML and unsubscribes via Configure Sources view", async () => {
    const { user } = setup();
    await ready();
    await user.click(button("Configure sources"));
    const view = within(await screen.findByRole("region", { name: "Configure Sources" }));
    await user.click(view.getByRole("button", { name: "Export feeds" }));
    await user.click(await screen.findByRole("menuitem", { name: "Export OPML (.opml)" }));
    expect(saveBlob).toHaveBeenCalledWith(
      expect.any(Blob),
      "gunther-feeds.opml",
      expect.objectContaining({ shouldCommit: expect.any(Function) }),
    );
    await user.click(view.getByRole("button", { name: "Export feeds" }));
    await user.click(await screen.findByRole("menuitem", { name: "Export Gunther Pack (.json)" }));
    expect(saveBlob).toHaveBeenCalledWith(
      expect.any(Blob),
      "gunther-feeds.gunther-feeds.json",
      expect.objectContaining({ shouldCommit: expect.any(Function) }),
    );
    await user.click(view.getByRole("button", { name: "Unsubscribe from Field notes" }));
    expect(api.deleteSubscription).not.toHaveBeenCalled();
    api.listSubscriptions.mockResolvedValue([]);
    api.listItems.mockResolvedValue(page([]));
    const confirm = within(view.getByRole("alertdialog", { name: "Unsubscribe from Field notes" }));
    await user.click(confirm.getByRole("button", { name: "Unsubscribe" }));
    expect(api.deleteSubscription).toHaveBeenCalledWith(workspaceId, "s1");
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

  it("forwards server feedContext cleanly without client-side excerpt concatenation", async () => {
    const matched = { sourceId: "source-one", knowledgeBaseId: "design", libraryTitle: "Design", inInbox: false };
    const serverHandoff = {
      ...handoff,
      urls: [first.canonicalUrl],
      feedContext: "Quoted excerpt data from server",
    };
    api.listItems.mockResolvedValue(page([{ ...first, libraryMatches: [matched] }, second]));
    api.prepareAsk.mockResolvedValue(serverHandoff);
    const { user, onAskFromFeeds } = setup();
    await ready();
    await user.keyboard("xjxa");
    expect(onAskFromFeeds).toHaveBeenCalledWith(serverHandoff);
  });
});

describe("Workspace-bound feed requests", () => {
  it("commits the final Original selection after closing Feeds and before the next preferences read", async () => {
    api.getPreferences.mockRestore();
    api.savePreferences.mockRestore();
    const original: FeedPreferencesOut = { displayMode: "original", readingLanguage: "en", viewMode: "magazine" };
    const bilingual: FeedPreferencesOut = { ...original, displayMode: "bilingual" };
    const reply = (value: FeedPreferencesOut) => new Response(JSON.stringify(value));
    let finish!: (response: Response) => void;
    const transport = vi.mocked(requestResponse)
      .mockResolvedValueOnce(reply(original))
      .mockReturnValueOnce(new Promise<Response>((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce(reply(original))
      .mockResolvedValueOnce(reply(original));
    const { user, unmount } = setup();
    await ready();
    const modes = within(screen.getByRole("group", { name: "Desk display mode" }));
    await user.click(modes.getByRole("button", { name: "双语" }));
    await user.click(modes.getByRole("button", { name: "原文" }));
    unmount();
    const reopening = feedsApi.getPreferences(workspaceId);
    expect(transport).toHaveBeenCalledTimes(2);
    finish(reply(bilingual));
    await expect(reopening).resolves.toEqual(original);
    expect(transport.mock.calls.map(([, init]) => [init?.method, init?.body])).toEqual([
      ["GET", undefined],
      ["PUT", JSON.stringify({ displayMode: "bilingual", readingLanguage: "en" })],
      ["PUT", JSON.stringify({ displayMode: "original", readingLanguage: "en" })],
      ["GET", undefined],
    ]);
    for (const [path, , options] of transport.mock.calls) {
      expect(path).toBe("/feeds/preferences");
      expect(options).toMatchObject({ expectedWorkspaceId: workspaceId });
    }
  });

  it("orders a dismissal after its own read without holding up a bookmark", async () => {
    api.updateItemState.mockRestore();
    let finish!: (response: Response) => void;
    const receipt = () => new Response(JSON.stringify({ updated: 1 }));
    const transport = vi.mocked(requestResponse)
      .mockReturnValueOnce(new Promise<Response>((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce(receipt())
      .mockResolvedValueOnce(receipt());
    const itemIds = [first.id];
    const reading = feedsApi.updateItemState(workspaceId, { itemIds, state: "read" });
    const dismissing = feedsApi.updateItemState(workspaceId, { itemIds, state: "dismissed" });
    await feedsApi.updateItemState(workspaceId, { itemIds, bookmarked: true });
    expect(transport).toHaveBeenCalledTimes(2);
    finish(receipt());
    await Promise.all([reading, dismissing]);
    expect(transport.mock.calls.map(([, init]) => JSON.parse(String(init?.body)))).toEqual([
      { itemIds, state: "read" },
      { itemIds, bookmarked: true },
      { itemIds, state: "dismissed" },
    ]);
  });

  it("uses server dueOnly refresh, throttles repeat wakes and emits scoped newUnread", async () => {
    const dispatched: Array<{ workspaceId?: string; unread?: number; newUnread?: number }> = [];
    const spy = vi.spyOn(window, "dispatchEvent").mockImplementation((ev) => {
      if (ev.type === "gunther:feeds-updated") dispatched.push((ev as CustomEvent).detail);
      return true;
    });
    api.refresh.mockResolvedValueOnce({
      refreshed: 1,
      added: 2,
      newUnread: 2,
      updated: 0,
      unchanged: 0,
      failed: 0,
      results: [],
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
      workspaceId,
      asOf: stamp,
      chats: [],
      outputs: [],
      captures: [],
      keyResults: [],
      issues: [],
      feedsSubscribed: 1,
      feedsUnread: 3,
      inbox: { unfiled: 0, needsReview: 0, total: 0, latestTitle: null },
    });
    const onNotify = vi.fn();
    const onOpenFeeds = vi.fn();
    const user = userEvent.setup();
    render(
      <HomePage
        bases={bases}
        inboxCount={0}
        resolveWorkspaceId={async () => workspaceId}
        initialFeedAsk={{ ...handoff, knowledgeBaseId: null, workspaceId: openingWorkspace }}
        onOpenFeeds={onOpenFeeds}
        onNotify={onNotify}
        onCapture={vi.fn()}
        onOpenBase={vi.fn()}
        onOpenNote={vi.fn()}
        onOpenInbox={vi.fn()}
        onCreateBase={vi.fn()}
      />,
    );
    return { user, onOpenFeeds, onNotify };
  }

  it("keeps Feeds in the attention section and sends the selected evidence only on submit", async () => {
    homeApi.createSession.mockResolvedValue({
      id: "home",
      title: "New chat",
      knowledgeBaseId: "@home",
      messages: [],
      archived: false,
    });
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

describe("Wave 3 polish", () => {
  it("resets signalFilter to all when switching from Focus A (High) to Focus B and scoring", async () => {
    const groupA: FeedGroupOut = { ...groupBio, id: "g-a", name: "Alpha", focus: "CRISPR" };
    const groupB: FeedGroupOut = { ...groupBio, id: "g-b", name: "Beta", focus: "Macro" };
    const streamA: FeedSubscriptionOut = { ...blogStream, id: "s-a", title: "Feed A", groupId: "g-a", groupName: "Alpha" };
    const streamB: FeedSubscriptionOut = { ...blogStream, id: "s-b", title: "Feed B", groupId: "g-b", groupName: "Beta" };
    const itemA = entry("ia", "Alpha high item", {
      subscriptionIds: ["s-a"],
      sources: [{ subscriptionId: "s-a", title: "Feed A", adapter: blogStream.adapter, category: "news", knowledgeBaseId: null }],
    });
    const itemBHi = entry("ib-hi", "Beta high item", {
      subscriptionIds: ["s-b"],
      sources: [{ subscriptionId: "s-b", title: "Feed B", adapter: blogStream.adapter, category: "news", knowledgeBaseId: null }],
    });
    const itemBLo = entry("ib-lo", "Beta low item", {
      subscriptionIds: ["s-b"],
      sources: [{ subscriptionId: "s-b", title: "Feed B", adapter: blogStream.adapter, category: "news", knowledgeBaseId: null }],
    });

    api.listGroups.mockResolvedValue([groupA, groupB]);
    api.listSubscriptions.mockResolvedValue([streamA, streamB]);
    api.listItems.mockImplementation(async (_ws, params) => {
      if (params?.groupId === "g-b") return page([itemBHi, itemBLo]);
      return page([itemA]);
    });
    vi.spyOn(feedsApi, "triageGroupItems").mockImplementation(async (_ws, groupId, input) => {
      if (input.cachedOnly) return { groupId, model: null, scoredAt: null, scores: [] };
      if (groupId === "g-a") {
        return { groupId, model: "m", scoredAt: stamp, scores: [{ itemId: "ia", signal: "high", reason: "Match", fromCache: false }] };
      }
      return {
        groupId,
        model: "m",
        scoredAt: stamp,
        scores: [
          { itemId: "ib-hi", signal: "high", reason: "Match", fromCache: false },
          { itemId: "ib-lo", signal: "low", reason: "Off-focus", fromCache: false },
        ],
      };
    });

    const { user } = setup();
    await screen.findByRole("button", { name: "Alpha high item" });
    const rail = within(screen.getByRole("group", { name: "Groups and sources" }));
    await user.click(rail.getByRole("button", { name: /^Alpha/ }));
    await user.click(button("Score signal"));
    await user.click(await screen.findByRole("button", { name: /High signal \(1\)/i }));

    await user.click(rail.getByRole("button", { name: /^Beta/ }));
    expect(await screen.findByRole("button", { name: "Beta low item" })).toBeVisible();
    await user.click(button("Score signal"));
    await screen.findByRole("button", { name: /High signal \(1\)/i });
    // After scoring Focus B, filter must still be "All" — Beta low item stays visible!
    expect(screen.getByRole("button", { name: "Beta low item" })).toBeVisible();
  });

  it("prefers brief citation versionDigest over loaded item digest in investigateCluster", async () => {
    const bioItem = entry("bio-1", "Loaded updated title", {
      versionDigest: "loaded-new-digest",
      subscriptionIds: [blogStream.id],
      sources: [{ subscriptionId: blogStream.id, title: blogStream.title, adapter: blogStream.adapter, category: "papers", knowledgeBaseId: null }],
    });
    api.listGroups.mockResolvedValue([groupBio]);
    api.listSubscriptions.mockResolvedValue([{ ...blogStream, groupId: groupBio.id, groupName: groupBio.name }]);
    api.listItems.mockResolvedValue(page([bioItem]));
    vi.spyOn(feedsApi, "generateGroupBrief").mockResolvedValue({
      groupId: groupBio.id,
      generatedAt: stamp,
      fromCache: false,
      model: "deepseek-chat",
      language: "zh",
      itemCount: 1,
      overview: "Overview",
      clusters: [{ id: "c1", headline: "Cluster", summary: "Sum", whyItMatters: "Why", itemIds: ["bio-1"] }],
      citations: [{ id: "bio-1", title: "Original", publisher: "Bio", url: "https://example.org/bio-1", publishedAt: stamp, versionDigest: "cited-original-digest" }],
    });

    const { user } = setup();
    await screen.findByRole("button", { name: bioItem.title });
    await user.click(button(/^Biology/));
    await user.click(button("Brief"));
    const card = within(await screen.findByRole("region", { name: "Biology Brief" }));
    await user.click(card.getByRole("button", { name: "Investigate in Ask" }));
    expect(api.prepareAsk).toHaveBeenCalledWith(workspaceId, {
      itemIds: ["bio-1"],
      knowledgeBaseId: null,
      mode: "investigate",
      fromBrief: true,
      groupId: groupBio.id,
      expectedVersions: { "bio-1": "cited-original-digest" },
    });
  });

  it("evicts an open cached brief when one of its unstarred cited items is dismissed", async () => {
    const bioItem = entry("bio-dismiss", "Temporary finding", {
      subscriptionIds: [blogStream.id],
      sources: [{ subscriptionId: blogStream.id, title: blogStream.title, adapter: blogStream.adapter, category: "papers", knowledgeBaseId: null }],
    });
    api.listGroups.mockResolvedValue([groupBio]);
    api.listSubscriptions.mockResolvedValue([{ ...blogStream, groupId: groupBio.id, groupName: groupBio.name }]);
    api.listItems.mockResolvedValue(page([bioItem]));
    vi.spyOn(feedsApi, "getGroupBrief").mockResolvedValue({
      groupId: groupBio.id,
      generatedAt: stamp,
      fromCache: true,
      model: "deepseek-chat",
      language: "zh",
      itemCount: 1,
      overview: "Cached overview",
      clusters: [{ id: "c1", headline: "Stale cluster", summary: "Sum", whyItMatters: "Why", itemIds: ["bio-dismiss"] }],
      citations: [{ id: "bio-dismiss", title: "Temporary finding", publisher: "Bio", url: "https://example.org/bio-dismiss", publishedAt: stamp }],
    });

    const { user } = setup();
    await screen.findByRole("button", { name: "Temporary finding" });
    await user.click(button(/^Biology/));
    await user.click(button("Brief"));
    expect(await screen.findByText("Stale cluster")).toBeVisible();

    await user.click(screen.getByRole("checkbox", { name: "Select Temporary finding" }));
    await user.click(button("Dismiss"));
    await waitFor(() => expect(api.updateItemState).toHaveBeenCalledWith(workspaceId, { itemIds: ["bio-dismiss"], state: "dismissed" }));
    expect(screen.queryByText("Stale cluster")).not.toBeInTheDocument();
  });

  it("strips and renders general Markdown ATX heading levels in plain summary fallback", async () => {
    const item = entry("atx-1", "Multi-level summary", {
      summary: "## Background\nAlpha context.\n\n### Findings\nBeta result.\n\n###### Appendix\nGamma note.",
      blocks: [],
    });
    api.listItems.mockResolvedValue(page([item]));
    const { user } = setup();
    const row = (await screen.findByRole("button", { name: "Multi-level summary" })).closest(".feed-entry")!;
    expect(row.textContent).not.toContain("## Background");
    expect(row.textContent).not.toContain("### Findings");
    expect(row.textContent).not.toContain("###### Appendix");
    expect(row.textContent).toContain("Alpha context.");

    await user.click(within(row as HTMLElement).getByRole("button", { name: "Multi-level summary" }));
    const article = within(screen.getByRole("article"));
    expect(article.getByRole("heading", { name: "Background" })).toBeVisible();
    expect(article.getByRole("heading", { name: "Findings" })).toBeVisible();
    expect(article.getByRole("heading", { name: "Appendix" })).toBeVisible();
  });

  it("translates items with inferred language when confirmedLanguage is null and does not inherit reader language from listing", async () => {
    const mixed = entry("mixed-1", "Mixed language post", {
      language: "en",
      confirmedLanguage: null,
      summary: "English lead with 中文核心内容。",
      blocks: [block("paragraph", "English lead with 中文核心内容。")],
    });
    const skippedItem = entry("skip-1", "Skipped post", {
      language: "en",
      confirmedLanguage: null,
      summary: "Already English body.",
      blocks: [block("paragraph", "Already English body.")],
    });
    const confirmedEn = entry("en-1", "Confirmed English post", {
      language: "en",
      confirmedLanguage: "en",
      summary: "Declared English text.",
      blocks: [block("paragraph", "Declared English text.")],
    });
    const splitPrefs: FeedPreferencesOut = { displayMode: "bilingual", readingLanguage: "en", viewMode: "split" };
    api.getPreferences.mockResolvedValue(splitPrefs);
    api.listItems.mockResolvedValue(page([mixed, skippedItem, confirmedEn]));
    api.translateCards.mockResolvedValue({
      translations: [translated(mixed, { targetLanguage: "en", title: "Translated mixed post" })],
      skippedIds: [skippedItem.id],
    });
    api.loadReader.mockResolvedValue({
      itemId: confirmedEn.id,
      contentDigest: "reader-digest-1",
      sourceKind: "web",
      language: "en",
      confirmedLanguage: null,
      url: confirmedEn.canonicalUrl,
      finalUrl: confirmedEn.canonicalUrl,
      host: confirmedEn.host,
      title: confirmedEn.title,
      byline: null,
      blocks: [block("paragraph", "Reader body with 中文段落。")],
      images: [],
      truncated: false,
      cached: true,
      wordCount: 5,
      readingMinutes: 1,
    });
    api.translateArticle.mockResolvedValue(translated(confirmedEn, {
      scope: "article",
      targetLanguage: "en",
      sourceDigest: "reader-digest-1",
      blocks: [{ index: 0, text: "Reader body with Chinese paragraph.", items: null, caption: null, headers: null, rows: null }],
    }));

    const { user } = setup();
    await screen.findByRole("button", { name: "Translated mixed post" });
    expect(api.translateCards).toHaveBeenCalledOnce();
    const batchCall = api.translateCards.mock.calls[0]![1];
    expect(batchCall.itemIds).toEqual([mixed.id, skippedItem.id]);
    expect(batchCall.targetLanguage).toBe("en");

    // Select the confirmed-English listing item, then load its reader which has confirmedLanguage: null.
    await user.click(screen.getByRole("button", { name: confirmedEn.title }));
    await user.click(button("Read full"));
    await waitFor(() => expect(api.translateArticle).toHaveBeenCalledWith(workspaceId, confirmedEn.id, {
      source: "reader",
      targetLanguage: "en",
      expectedVersion: confirmedEn.versionDigest,
      expectedContentDigest: "reader-digest-1",
    }));
    // Skipped card stays cached as null and is not re-requested on re-render/selection.
    expect(api.translateCards).toHaveBeenCalledOnce();
  });
});
