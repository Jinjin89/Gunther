import type { FeedGroupOut, FeedSubscriptionOut } from "@gunther/contracts";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiRequestError } from "../../api";
import type { KnowledgeBase } from "../../atlas";
import { openSettings } from "../SettingsLayout";
import {
  ConfigureSourcesView,
  type ConfigureSourcesViewProps,
} from "./ConfigureSourcesView";

const apiMock = vi.hoisted(() => ({
  getCatalog: vi.fn(),
  getBridgeSettings: vi.fn(),
  preview: vi.fn(),
  subscribe: vi.fn(),
  updateSubscription: vi.fn(),
  importOpml: vi.fn(),
  draftSetupPlan: vi.fn(),
}));

const knowledgeMock = vi.hoisted(() => ({
  health: vi.fn(),
}));

vi.mock("../../feedsApi", () => ({
  feedsApi: apiMock,
  isFeedWorkspaceConflict: () => false,
}));

vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return { ...actual, knowledgeApi: knowledgeMock };
});

vi.mock("../SettingsLayout", () => ({
  openSettings: vi.fn(),
}));

const BASES: KnowledgeBase[] = [
  {
    id: "kb_bio",
    title: "Biology",
    eyebrow: "LIFE SCIENCES",
    description: "Papers and notes",
    glyph: "leaf",
    accent: "green",
    sourceCount: 4,
    inboxCount: 0,
    updatedAt: "2026-12-29T00:00:00Z",
  } as unknown as KnowledgeBase,
  {
    id: "kb_ai",
    title: "AI & Chips",
    eyebrow: "COMPUTING",
    description: "Semiconductors and models",
    glyph: "cpu",
    accent: "blue",
    sourceCount: 7,
    inboxCount: 0,
    updatedAt: "2026-12-29T00:00:00Z",
  } as unknown as KnowledgeBase,
];

const GROUPS: FeedGroupOut[] = [
  {
    id: "grp_bio",
    name: "Biology",
    position: 0,
    knowledgeBaseId: "kb_bio",
    libraryTitle: "Biology",
    focus: null,
    subscriptionCount: 1,
    unreadCount: 3,
    errorCount: 0,
    createdAt: "2026-12-29T00:00:00Z",
  },
  {
    id: "grp_news",
    name: "Market Radar",
    position: 1,
    knowledgeBaseId: null,
    libraryTitle: null,
    focus: null,
    subscriptionCount: 2,
    unreadCount: 5,
    errorCount: 1,
    createdAt: "2026-12-29T00:00:00Z",
  },
];

const futureIso = () => new Date(Date.now() + 30 * 60_000).toISOString();

function makeStreams(): FeedSubscriptionOut[] {
  return [
    {
      id: "sub_gnews",
      adapter: "google_news",
      category: "news",
      catalogId: null,
      domain: "finance_macro",
      language: "en",
      readerPolicy: "manual",
      title: "NVIDIA Headlines",
      config: { mode: "search", query: "NVIDIA OR Jensen", edition: "en-US" },
      siteUrl: "https://news.google.com",
      finalUrl: "https://news.google.com",
      knowledgeBaseId: null,
      libraryTitle: null,
      groupId: "grp_news",
      groupName: "Market Radar",
      refreshIntervalMinutes: 60,
      lastFetchedAt: "2026-12-29T01:00:00Z",
      retryAfter: futureIso(),
      retryKind: "automatic",
      editVersion: 2,
      lastStatus: "error",
      lastError: "Temporary network timeout",
      skippedEntriesCount: 0,
      unreadCount: 5,
      enabled: true,
      createdAt: "2026-12-29T00:00:00Z",
      updatedAt: "2026-12-29T01:00:00Z",
    },
    {
      id: "sub_bio",
      adapter: "rss_atom",
      category: "papers",
      catalogId: "cat_cell",
      domain: "medicine",
      language: "en",
      readerPolicy: "manual",
      title: "Cell",
      config: { url: "https://www.cell.com/cell/current.rss" },
      siteUrl: "https://www.cell.com",
      finalUrl: "https://www.cell.com/cell/current.rss",
      knowledgeBaseId: null,
      libraryTitle: null,
      groupId: "grp_bio",
      groupName: "Biology",
      refreshIntervalMinutes: 240,
      lastFetchedAt: "2026-12-29T01:00:00Z",
      retryAfter: futureIso(),
      retryKind: "publisher",
      editVersion: 0,
      lastStatus: "ok",
      lastError: null,
      skippedEntriesCount: 0,
      unreadCount: 3,
      enabled: true,
      createdAt: "2026-12-29T00:00:00Z",
      updatedAt: "2026-12-29T01:00:00Z",
    },
    {
      id: "sub_hn",
      adapter: "trending",
      category: "trending",
      catalogId: "cat_hn",
      domain: "trending",
      language: "en",
      readerPolicy: "manual",
      title: "Hacker News",
      config: { source: "hacker_news" },
      siteUrl: "https://news.ycombinator.com",
      finalUrl: "https://news.ycombinator.com",
      knowledgeBaseId: null,
      libraryTitle: null,
      groupId: null,
      groupName: null,
      refreshIntervalMinutes: 60,
      lastFetchedAt: "2026-12-29T01:00:00Z",
      retryAfter: null,
      retryKind: null,
      editVersion: 0,
      lastStatus: "ok",
      lastError: null,
      skippedEntriesCount: 0,
      unreadCount: 0,
      enabled: true,
      createdAt: "2026-12-29T00:00:00Z",
      updatedAt: "2026-12-29T01:00:00Z",
    },
  ];
}

function makeProps(overrides: Partial<ConfigureSourcesViewProps> = {}): ConfigureSourcesViewProps {
  return {
    workspaceId: "ws_1",
    onWorkspaceConflict: vi.fn(),
    bases: BASES,
    streams: makeStreams(),
    groups: GROUPS,
    busy: false,
    onBack: vi.fn(),
    onChooseStream: vi.fn(),
    onChooseGroup: vi.fn(),
    onRefreshStream: vi.fn(),
    onRefreshGroup: vi.fn(),
    onSubscribed: vi.fn(),
    onEditStream: vi.fn().mockResolvedValue(true),
    onRemoveStream: vi.fn().mockResolvedValue(true),
    onCreateGroup: vi.fn().mockResolvedValue({
      id: "grp_new",
      name: "New Group",
      position: 2,
      knowledgeBaseId: null,
      libraryTitle: null,
      focus: null,
      subscriptionCount: 0,
      unreadCount: 0,
      errorCount: 0,
      createdAt: "2026-12-29T00:00:00Z",
    }),
    onUpdateGroup: vi.fn().mockResolvedValue(GROUPS[0]),
    onDeleteGroup: vi.fn().mockResolvedValue(true),
    onOpmlImported: vi.fn(),
    onExportOpml: vi.fn().mockResolvedValue(undefined),
    onNotify: vi.fn(),
    onOpenSearchSettings: vi.fn(),
    onOpenFeedsSettings: vi.fn(),
    ...overrides,
  };
}

describe("ConfigureSourcesView", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.getBridgeSettings.mockResolvedValue({ url: "", hasAccessKey: false, accessKeyHint: null, radarEnabled: false });
    knowledgeMock.health.mockResolvedValue({ webSearchMode: "tavily" });
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("renders groups with plain-language descriptions and distinguishes retry kinds", () => {
    const props = makeProps();
    render(<ConfigureSourcesView {...props} />);

    // Plain-language kind badges & recipes
    expect(screen.getByText("Keyword Watch · News")).toBeInTheDocument();
    expect(screen.getByText(/"NVIDIA OR Jensen" · US \(EN\)/)).toBeInTheDocument();
    expect(screen.getByText("Live Radar")).toBeInTheDocument();
    expect(screen.getByText("Hacker News Front Page")).toBeInTheDocument();
    expect(screen.getByText("Direct Feed")).toBeInTheDocument();

    // Automatic retry keeps Refresh enabled and never says "Publisher retry window"
    expect(screen.getByText(/Automatic retry at .* — click Refresh to retry now/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh NVIDIA Headlines" })).not.toBeDisabled();

    // Publisher retry window only shown when retryKind === "publisher"
    expect(screen.getByText(/Publisher retry window until/i)).toBeInTheDocument();
  });

  it("filters sources by kind chip and needs attention", async () => {
    const user = userEvent.setup();
    render(<ConfigureSourcesView {...makeProps()} />);

    await user.click(screen.getByRole("button", { name: "Needs attention (1)" }));
    expect(screen.getByRole("button", { name: "NVIDIA Headlines" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cell" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Radars & Filings" }));
    expect(screen.getByRole("button", { name: "Hacker News" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "NVIDIA Headlines" })).not.toBeInTheDocument();
  });

  it("warns and sends confirmReplace + expectedRevision when editing stream config inline", async () => {
    const user = userEvent.setup();
    const onEditStream = vi.fn().mockResolvedValue(true);
    render(<ConfigureSourcesView {...makeProps({ onEditStream })} />);

    await user.click(screen.getByRole("button", { name: "Edit NVIDIA Headlines" }));
    const editor = screen.getByRole("form", { name: "Edit NVIDIA Headlines" });
    const queryInput = within(editor).getByLabelText(/Keywords or boolean query/i);

    await user.clear(queryInput);
    await user.type(queryInput, "AMD MI350");

    expect(within(editor).getByText(/replaces unstarred history/i)).toBeInTheDocument();
    await user.click(within(editor).getByRole("button", { name: "Verify & replace" }));

    await waitFor(() => {
      expect(onEditStream).toHaveBeenCalledWith(
        expect.objectContaining({ id: "sub_gnews" }),
        expect.objectContaining({
          config: { mode: "search", query: "AMD MI350", edition: "en-US" },
          expectedRevision: 2,
          confirmReplace: true,
        }),
      );
    });
  });

  it("handles Delete group confirmation with clear Ungrouped copy", async () => {
    const user = userEvent.setup();
    const onDeleteGroup = vi.fn().mockResolvedValue(true);
    render(<ConfigureSourcesView {...makeProps({ onDeleteGroup })} />);

    await user.click(screen.getByRole("button", { name: "Delete group Biology" }));
    const dialog = screen.getByRole("alertdialog", { name: "Delete group Biology" });
    expect(within(dialog).getByText("Streams stay on your desk as Ungrouped.")).toBeInTheDocument();

    await user.click(within(dialog).getByRole("button", { name: "Delete group" }));
    await waitFor(() => expect(onDeleteGroup).toHaveBeenCalledExactlyOnceWith("grp_bio"));
  });

  it("supports 1-click Follow in Curated Directory into the selected group", async () => {
    const user = userEvent.setup();
    const onSubscribed = vi.fn();
    apiMock.getCatalog.mockResolvedValue({
      bridgeConfigured: false,
      entries: [
        {
          id: "cat_hn_new",
          title: "Hacker News",
          titleZh: "黑客新闻",
          publisher: "Y Combinator",
          description: "Front page tech discussions",
          descriptionZh: "科技前沿讨论",
          category: "trending",
          domain: "trending",
          language: "en",
          authority: "official",
          reason: "",
          expectedDepth: "link",
          adapter: "trending",
          config: { source: "hacker_news" },
          requiresBridge: false,
          verifiedAt: null,
          refreshIntervalMinutes: 60,
        },
        {
          id: "cat_bridge",
          title: "CLS Telegraph",
          titleZh: "财联社电报",
          publisher: "CLS",
          description: "Market flash news",
          descriptionZh: "市场快讯",
          category: "news",
          domain: "chinese_finance_tech",
          language: "zh",
          authority: "community",
          reason: "",
          expectedDepth: "snippet",
          adapter: "rsshub",
          config: { route: "cls/telegraph" },
          requiresBridge: true,
          verifiedAt: null,
          refreshIntervalMinutes: 30,
        },
      ],
    });
    apiMock.subscribe.mockResolvedValue({
      ...makeStreams()[2],
      id: "sub_new",
      catalogId: "cat_hn_new",
      groupId: "grp_news",
    });

    render(<ConfigureSourcesView {...makeProps({ initialTab: "add", onSubscribed })} />);

    const groupSelect = screen.getByLabelText("Add to group:");
    await user.selectOptions(groupSelect, "grp_news");

    await waitFor(() => expect(screen.getByText("财联社电报 · CLS Telegraph")).toBeInTheDocument());
    expect(screen.getByText("Needs RSSHub")).toBeInTheDocument();

    const hnCard = screen.getByText("Hacker News · 黑客新闻").closest("article")!;
    const followBtn = within(hnCard).getByRole("button", { name: "+ Follow" });
    await user.click(followBtn);

    await waitFor(() => {
      expect(apiMock.subscribe).toHaveBeenCalledWith(
        "ws_1",
        expect.objectContaining({
          catalogId: "cat_hn_new",
          groupId: "grp_news",
        }),
      );
      expect(onSubscribed).toHaveBeenCalledTimes(1);
    });
    expect(within(hnCard).getByRole("button", { name: "Following ✓" })).toBeDisabled();
  });

  it("calls onBack on Escape only when no inline editor or confirmation is open", async () => {
    const user = userEvent.setup();
    const onBack = vi.fn();
    render(<ConfigureSourcesView {...makeProps({ onBack })} />);

    // Open inline editor -> Esc closes editor, NOT view
    await user.click(screen.getByRole("button", { name: "Edit Cell" }));
    expect(screen.getByRole("form", { name: "Edit Cell" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("form", { name: "Edit Cell" })).not.toBeInTheDocument();
    expect(onBack).not.toHaveBeenCalled();

    // Now no sub-state open -> Esc calls onBack
    await user.keyboard("{Escape}");
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it("blurs search input on Escape instead of exiting the view", async () => {
    const user = userEvent.setup();
    const onBack = vi.fn();
    render(<ConfigureSourcesView {...makeProps({ onBack })} />);

    const filter = screen.getByLabelText("Filter sources");
    await user.click(filter);
    expect(filter).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(filter).not.toHaveFocus();
    expect(onBack).not.toHaveBeenCalled();
  });

  it("short-circuits group reorder if the first update fails", async () => {
    const user = userEvent.setup();
    const onUpdateGroup = vi.fn().mockResolvedValueOnce(null);
    render(<ConfigureSourcesView {...makeProps({ onUpdateGroup })} />);

    await user.click(screen.getByRole("button", { name: "Move Market Radar up" }));
    await waitFor(() => expect(onUpdateGroup).toHaveBeenCalledTimes(1));
  });

  it("preserves commas/spaces in web_watch domains and parenthesizes PubMed OR queries", async () => {
    const user = userEvent.setup();
    apiMock.getCatalog.mockResolvedValue({ bridgeConfigured: false, entries: [] });
    render(<ConfigureSourcesView {...makeProps({ initialTab: "add", initialAddIntent: "watch" })} />);

    await user.click(screen.getByRole("button", { name: /Web Search Watch/i }));
    const domainsInput = screen.getByLabelText(/Source domains/i);
    await user.type(domainsInput, "ft.com, reuters.com");
    expect(domainsInput).toHaveValue("ft.com, reuters.com");

    await user.click(screen.getByRole("button", { name: /Biomedical Literature/i }));
    const queryInput = screen.getByLabelText(/PubMed query/i);
    await user.type(queryInput, "GLP-1 OR GIP");
    await user.click(screen.getByRole("button", { name: "Clinical Trials" }));
    expect(queryInput).toHaveValue("(GLP-1 OR GIP) AND Clinical Trial[pt]");

    await user.click(screen.getByRole("button", { name: "Clinical Trials" }));
    expect(queryInput).toHaveValue("(GLP-1 OR GIP)");
  });

  it("offers Rebind to current bridge on mismatched RSSHub streams and triggers Verify & replace", async () => {
    const user = userEvent.setup();
    apiMock.getBridgeSettings.mockResolvedValue({
      url: "https://new-bridge.example",
      hasAccessKey: false,
      accessKeyHint: null,
      radarEnabled: false,
    });
    const onEditStream = vi.fn().mockResolvedValue(true);
    const rsshubStream: FeedSubscriptionOut = {
      ...makeStreams()[2]!,
      id: "sub_rsshub",
      title: "CLS Telegraph",
      adapter: "rsshub",
      category: "news",
      config: { route: "cls/telegraph", bridgeOrigin: "https://old-bridge.example" },
      editVersion: 3,
    };
    render(<ConfigureSourcesView {...makeProps({ streams: [rsshubStream], onEditStream })} />);

    await user.click(screen.getByRole("button", { name: "Edit CLS Telegraph" }));
    const rebind = await screen.findByRole("button", { name: "Rebind to current bridge" });
    await user.click(rebind);

    expect(screen.getByText(/replaces unstarred history/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Verify & replace" }));
    await waitFor(() => {
      expect(onEditStream).toHaveBeenCalledWith(
        expect.objectContaining({ id: "sub_rsshub" }),
        expect.objectContaining({
          config: { route: "cls/telegraph", bridgeOrigin: "https://new-bridge.example" },
          expectedRevision: 3,
          confirmReplace: true,
        }),
      );
    });
  });

  it("creates and edits a group focus note", async () => {
    const user = userEvent.setup();
    const onCreateGroup = vi.fn().mockResolvedValue({
      ...GROUPS[0]!,
      id: "grp_ai",
      name: "AI Chips",
      focus: "NVIDIA, HBM, foundry capex",
    });
    const onUpdateGroup = vi.fn().mockResolvedValue({
      ...GROUPS[0]!,
      focus: "Immunology & single-cell genomics",
    });
    render(<ConfigureSourcesView {...makeProps({ onCreateGroup, onUpdateGroup })} />);

    await user.click(screen.getByRole("button", { name: "New group" }));
    const createForm = screen.getByRole("form", { name: "New group" });
    await user.type(within(createForm).getByLabelText("Group name"), "AI Chips");
    await user.type(within(createForm).getByLabelText(/Focus note/i), "NVIDIA, HBM, foundry capex");
    await user.click(within(createForm).getByRole("button", { name: "Create group" }));

    await waitFor(() => {
      expect(onCreateGroup).toHaveBeenCalledWith({
        name: "AI Chips",
        knowledgeBaseId: null,
        focus: "NVIDIA, HBM, foundry capex",
      });
    });

    await user.click(screen.getByRole("button", { name: "Biology" }));
    const focusInput = screen.getByLabelText("Focus note for Biology");
    await user.type(focusInput, "Immunology & single-cell genomics");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => {
      expect(onUpdateGroup).toHaveBeenCalledWith("grp_bio", {
        focus: "Immunology & single-cell genomics",
      });
    });
  });

  it("drafts and applies an AI setup plan skipping already-followed and unchecked items", async () => {
    const user = userEvent.setup();
    apiMock.getCatalog.mockResolvedValue({ bridgeConfigured: false, entries: [] });
    apiMock.draftSetupPlan.mockResolvedValue({
      model: "deepseek-chat",
      groupName: "AI & Biotech",
      groupFocus: "AI chips, clinical trials",
      items: [
        {
          kind: "watch",
          catalogId: null,
          adapter: "google_news",
          config: { mode: "search", query: "AI chips", edition: "en-US" },
          title: "AI Chip News",
          category: "news",
          reason: "Tracks breaking semiconductor headlines.",
          alreadyFollowed: false,
        },
        {
          kind: "catalog",
          catalogId: "cat_cell",
          adapter: "rss_atom",
          config: { url: "https://www.cell.com/cell/current.rss" },
          title: "Cell",
          category: "papers",
          reason: "Top biology journal.",
          alreadyFollowed: true,
        },
        {
          kind: "watch",
          catalogId: null,
          adapter: "arxiv",
          config: { categories: ["cs.AI"], query: "" },
          title: "arXiv AI",
          category: "papers",
          reason: "Latest AI preprints.",
          alreadyFollowed: false,
        },
      ],
    });
    const onCreateGroup = vi.fn().mockResolvedValue({
      ...GROUPS[0]!,
      id: "grp_plan",
      name: "AI & Biotech",
      focus: "AI chips, clinical trials",
    });
    const onSubscribed = vi.fn();
    apiMock.subscribe.mockResolvedValue({
      ...makeStreams()[0]!,
      id: "sub_from_plan",
      groupId: "grp_plan",
      groupName: "AI & Biotech",
      editVersion: 4,
    });

    render(<ConfigureSourcesView {...makeProps({
      initialTab: "add",
      onCreateGroup,
      onSubscribed,
    })} />);

    await user.type(
      screen.getByLabelText(/Describe what you want to follow/i),
      "Track AI chips and biotech trials",
    );
    await user.click(screen.getByRole("button", { name: "Draft plan" }));

    const plan = await screen.findByRole("region", { name: "Proposed setup plan" });
    expect(within(plan).getByText(/"AI chips" · US \(EN\)/)).toBeInTheDocument();
    expect(within(plan).getByText("Following ✓")).toBeInTheDocument();
    expect(within(plan).getByLabelText("Include Cell")).toBeDisabled();

    // Uncheck arXiv AI
    await user.click(within(plan).getByLabelText("Include arXiv AI"));
    await user.click(within(plan).getByRole("button", { name: "Create group & follow 1 source" }));

    await waitFor(() => {
      expect(apiMock.subscribe).toHaveBeenCalledTimes(1);
      expect(apiMock.subscribe).toHaveBeenCalledWith(
        "ws_1",
        expect.objectContaining({
          title: "AI Chip News",
          createGroup: {
            name: "AI & Biotech",
            focus: "AI chips, clinical trials",
          },
        }),
      );
      expect(apiMock.subscribe.mock.calls[0]![1]).not.toHaveProperty("groupId");
      expect(onCreateGroup).not.toHaveBeenCalled();
      expect(apiMock.updateSubscription).not.toHaveBeenCalled();
      expect(onSubscribed).toHaveBeenCalledWith(expect.objectContaining({
        id: "sub_from_plan",
        groupId: "grp_plan",
      }));
    });
  });

  it("refuses to hijack an existing group on casefold name collision and keeps partial failures open", async () => {
    const user = userEvent.setup();
    apiMock.getCatalog.mockResolvedValue({ bridgeConfigured: false, entries: [] });
    apiMock.draftSetupPlan.mockResolvedValue({
      model: "deepseek-chat",
      groupName: "biology",
      groupFocus: "Biotech updates",
      items: [
        {
          kind: "watch",
          catalogId: null,
          adapter: "web_watch",
          config: { query: "GLP-1", topic: "news", domains: [] },
          title: "GLP-1 Web Watch",
          category: "news",
          reason: "Broad web coverage.",
          alreadyFollowed: false,
        },
        {
          kind: "watch",
          catalogId: null,
          adapter: "google_news",
          config: { mode: "search", query: "CRISPR", edition: "en-US" },
          title: "CRISPR News",
          category: "news",
          reason: "Breaking biotech news.",
          alreadyFollowed: false,
        },
      ],
    });
    const onCreateGroup = vi.fn().mockResolvedValue({
      ...GROUPS[0]!,
      id: "grp_bio2",
      name: "Biology Extra",
      focus: "Biotech updates",
    });
    apiMock.subscribe
      .mockResolvedValueOnce({
        ...makeStreams()[0]!,
        id: "sub_web",
        groupId: "grp_bio2",
        groupName: "Biology Extra",
        editVersion: 0,
      })
      .mockRejectedValueOnce(new Error("Upstream timeout"));

    render(<ConfigureSourcesView {...makeProps({ initialTab: "add", onCreateGroup })} />);
    await user.type(screen.getByLabelText(/Describe what you want to follow/i), "Biotech");
    await user.click(screen.getByRole("button", { name: "Draft plan" }));

    const plan = await screen.findByRole("region", { name: "Proposed setup plan" });
    // Collides with existing "Biology" group
    await user.click(within(plan).getByRole("button", { name: "Create group & follow 2 sources" }));
    expect(await screen.findByText(/already exists/i)).toBeInTheDocument();
    expect(onCreateGroup).not.toHaveBeenCalled();

    // Rename group and apply -> web_watch uses manual (0) interval, atomic createGroup on #1, groupId on #2
    const nameInput = within(plan).getByLabelText("Group name");
    await user.clear(nameInput);
    await user.type(nameInput, "Biology Extra");
    await user.click(within(plan).getByRole("button", { name: "Create group & follow 2 sources" }));

    await waitFor(() => {
      expect(apiMock.subscribe).toHaveBeenNthCalledWith(
        1,
        "ws_1",
        expect.objectContaining({
          title: "GLP-1 Web Watch",
          refreshIntervalMinutes: 0,
          createGroup: { name: "Biology Extra", focus: "Biotech updates" },
        }),
      );
      expect(apiMock.subscribe).toHaveBeenNthCalledWith(
        2,
        "ws_1",
        expect.objectContaining({
          title: "CRISPR News",
          groupId: "grp_bio2",
        }),
      );
      expect(screen.getByText(/Could not add: CRISPR News/i)).toBeInTheDocument();
    });
    expect(within(plan).getByText("Following ✓")).toBeInTheDocument();
    expect(within(plan).getByLabelText("Include GLP-1 Web Watch")).toBeDisabled();
    expect(within(plan).getByLabelText("Include CRISPR News")).toBeChecked();
  });

  it("never calls createGroup or deleteGroup when all AI setup subscriptions fail", async () => {
    const user = userEvent.setup();
    apiMock.getCatalog.mockResolvedValue({ bridgeConfigured: false, entries: [] });
    apiMock.draftSetupPlan.mockResolvedValue({
      model: "deepseek-chat",
      groupName: "Ephemeral Group",
      groupFocus: "Should not persist",
      items: [
        {
          kind: "watch",
          catalogId: null,
          adapter: "google_news",
          config: { mode: "search", query: "Quantum", edition: "en-US" },
          title: "Quantum News",
          category: "news",
          reason: "Tracks quantum news.",
          alreadyFollowed: false,
        },
      ],
    });
    const onCreateGroup = vi.fn();
    const onDeleteGroup = vi.fn();
    apiMock.subscribe.mockRejectedValue(new Error("Upstream unreachable"));

    render(<ConfigureSourcesView {...makeProps({ initialTab: "add", onCreateGroup, onDeleteGroup })} />);
    await user.type(screen.getByLabelText(/Describe what you want to follow/i), "Quantum");
    await user.click(screen.getByRole("button", { name: "Draft plan" }));
    const plan = await screen.findByRole("region", { name: "Proposed setup plan" });
    await user.click(within(plan).getByRole("button", { name: "Create group & follow 1 source" }));

    await waitFor(() => {
      expect(apiMock.subscribe).toHaveBeenCalledTimes(1);
      expect(screen.getByText(/Could not add: Quantum News/i)).toBeInTheDocument();
    });
    expect(onCreateGroup).not.toHaveBeenCalled();
    expect(onDeleteGroup).not.toHaveBeenCalled();
  });

  it("preserves explicit default port and mount path verbatim when rebinding RSSHub bridge", async () => {
    const user = userEvent.setup();
    apiMock.getBridgeSettings.mockResolvedValue({
      url: "https://bridge.example.org:443/new/",
      hasAccessKey: false,
      accessKeyHint: null,
      radarEnabled: false,
    });
    const onEditStream = vi.fn().mockResolvedValue(true);
    const rsshubStream: FeedSubscriptionOut = {
      ...makeStreams()[2]!,
      id: "sub_rsshub_port",
      title: "Ported Feed",
      adapter: "rsshub",
      category: "news",
      config: { route: "cls/telegraph", bridgeOrigin: "https://bridge.example.org/new" },
      editVersion: 7,
    };
    render(<ConfigureSourcesView {...makeProps({ streams: [rsshubStream], onEditStream })} />);

    await user.click(screen.getByRole("button", { name: "Edit Ported Feed" }));
    expect(await screen.findByText(/active bridge is/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Rebind to current bridge" }));
    await user.click(screen.getByRole("button", { name: "Verify & replace" }));

    await waitFor(() => {
      expect(onEditStream).toHaveBeenCalledWith(
        expect.objectContaining({ id: "sub_rsshub_port" }),
        expect.objectContaining({
          config: { route: "cls/telegraph", bridgeOrigin: "https://bridge.example.org:443/new" },
          expectedRevision: 7,
          confirmReplace: true,
        }),
      );
    });
  });

  it("keeps existing bridgeOrigin when editing an RSSHub route and rebinds explicitly to normalized active mount", async () => {
    const user = userEvent.setup();
    apiMock.getBridgeSettings.mockResolvedValue({
      url: "https://bridge.example/rsshub-v2/",
      hasAccessKey: false,
      accessKeyHint: null,
      radarEnabled: false,
    });
    const onEditStream = vi.fn().mockResolvedValue(true);
    const rsshubStream: FeedSubscriptionOut = {
      ...makeStreams()[2]!,
      id: "sub_rsshub_keep",
      title: "Route Edit Feed",
      adapter: "rsshub",
      category: "news",
      config: { route: "cls/telegraph", bridgeOrigin: "https://bridge.example/rsshub-v1" },
      editVersion: 2,
    };
    render(<ConfigureSourcesView {...makeProps({ streams: [rsshubStream], onEditStream })} />);

    await user.click(screen.getByRole("button", { name: "Edit Route Edit Feed" }));
    const routeInput = screen.getByLabelText("RSSHub route");
    await user.clear(routeInput);
    await user.type(routeInput, "cls/depth");
    await user.click(screen.getByRole("button", { name: "Verify & replace" }));

    await waitFor(() => {
      expect(onEditStream).toHaveBeenCalledWith(
        expect.objectContaining({ id: "sub_rsshub_keep" }),
        expect.objectContaining({
          config: { route: "cls/depth", bridgeOrigin: "https://bridge.example/rsshub-v1" },
          expectedRevision: 2,
          confirmReplace: true,
        }),
      );
    });
  });

  it("detects RSSHub bridge mount-path mismatches (not just origin)", async () => {
    const user = userEvent.setup();
    apiMock.getBridgeSettings.mockResolvedValue({
      url: "https://bridge.example/rsshub-v2",
      hasAccessKey: false,
      accessKeyHint: null,
      radarEnabled: false,
    });
    const rsshubStream: FeedSubscriptionOut = {
      ...makeStreams()[2]!,
      id: "sub_rsshub_path",
      title: "Mounted Feed",
      adapter: "rsshub",
      category: "news",
      config: { route: "cls/telegraph", bridgeOrigin: "https://bridge.example/rsshub-v1" },
      editVersion: 1,
    };
    render(<ConfigureSourcesView {...makeProps({ streams: [rsshubStream] })} />);

    await user.click(screen.getByRole("button", { name: "Edit Mounted Feed" }));
    expect(await screen.findByText(/active bridge is/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Rebind to current bridge" }));
    await user.click(screen.getByRole("button", { name: "Verify & replace" }));
    await waitFor(() => {
      expect(screen.queryByRole("form", { name: "Edit Mounted Feed" })).not.toBeInTheDocument();
    });
  });

  it("shows a Settings → Models CTA when drafting a setup plan requires an Analysis model", async () => {
    const user = userEvent.setup();
    apiMock.getCatalog.mockResolvedValue({ bridgeConfigured: false, entries: [] });
    apiMock.draftSetupPlan.mockRejectedValue(new ApiRequestError("Analysis model required", 409));

    render(<ConfigureSourcesView {...makeProps({ initialTab: "add" })} />);
    await user.type(screen.getByLabelText(/Describe what you want to follow/i), "Biotech news");
    await user.click(screen.getByRole("button", { name: "Draft plan" }));

    expect(await screen.findByText(/Set up an Analysis model in Settings → Models/i)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Settings → Models" }));
    expect(openSettings).toHaveBeenCalledWith("models");
  });
});
