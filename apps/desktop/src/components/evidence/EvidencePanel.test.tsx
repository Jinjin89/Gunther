import type { Artifact, ConversationCitation, KnowledgeSession, SearchedHit, SessionMessage, SourceDetail, SourceStructure, WebCaptureResult } from "@gunther/contracts";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiRequestError, knowledgeApi } from "../../api";
import { feedsApi } from "../../feedsApi";
import { EvidencePane } from "../../pages/EvidencePane";
import { useLibraryChats } from "../../pages/useLibraryChats";
import { makeSource } from "../../test/fixtures";
import { HomeAsk } from "../search/HomeAsk";
import { EvidenceDetail } from "./EvidenceDetail";
import { EvidencePanel } from "./EvidencePanel";

vi.mock("./PdfViewer", () => ({ default: ({ page, quote }: { page?: number; quote?: string }) => <div data-testid="pdf" data-page={page} data-quote={quote} /> }));
vi.mock("../../api", async (importOriginal) => {
  const original = await importOriginal<typeof import("../../api")>();
  return { ...original, knowledgeApi: { ...original.knowledgeApi, source: vi.fn(), sourceStructure: vi.fn(), captureWeb: vi.fn() } };
});

const web: ConversationCitation = { id: "c_web", kind: "web", url: "https://www.example.org/post", sourceId: "", sourceTitle: "A post", assertionId: null, quote: "CD3D marks T cells.", locator: "example.org", status: "provisional", confidence: 0 };
const library: ConversationCitation = { id: "c_lib", sourceId: "src_1", sourceTitle: "Cell paper", assertionId: null, quote: "Second block.", locator: "Page 3", status: "verified", confidence: 1, blockId: "b2", sourceRevisionId: "rev_1", anchor: { page: 3 } };
const at = "2026-12-29T12:00:00Z";
const feed: ConversationCitation = {
  ...web, id: "feed-cite", kind: "feed", feedItemId: "item", url: null, publishedAt: at,
  sourceTitle: "Daily bulletin", locator: "Publisher · 2026-12-29", quote: "The original bulletin.",
};
const feedHit: SearchedHit = {
  kind: "feed", feedItemId: "uncited", feedVersion: "version-2", title: "Uncited", sourceId: null, url: null,
  locator: "Publisher · Seen 2026-12-29", snippet: "More news.", query: "", kept: false,
};
const answer: SessionMessage = {
  id: "answer", sessionId: "chat", role: "assistant", content: "The bulletin [1].", citations: [feed], createdAt: at,
  context: { sourcesConsidered: 1, assertionsConsidered: 0, verifiedAssertions: 0, retrievalMode: "all", responderMode: "model" },
};
const receipt = { itemId: "item", sourceId: "kept", knowledgeBaseId: "library", status: "imported", note: null } as const;
const webCapture: WebCaptureResult = {
  asset: { id: "snapshot", contentHash: "hash", originalName: "page", mediaType: "text/html", sizeBytes: 1, downloadUrl: "", createdAt: at },
  snapshot: { originalUrl: web.url!, finalUrl: web.url!, capturedAt: at, status: 200, contentType: "text/html", contentHash: "hash", assetId: "snapshot" },
  importResult: { source: makeSource({ id: "fallback" }), created: { entities: 0, assertions: 0 }, extractionMode: "local", duplicate: false },
  idempotentReplay: false,
};

function paneProps(selected = answer) {
  const session: KnowledgeSession = {
    id: "chat", knowledgeBaseId: "library", title: "Reading", summary: "", focusChapterId: null,
    selectedSourceIds: [], pinned: false, archived: false, parentSessionId: null, branchedFromMessageId: null,
    messageCount: 1, createdAt: at, updatedAt: at, messages: [selected],
  };
  return {
    session, selected, chatVisible: true, sources: [], selectedSourceIds: [], allSelected: true, webEnabled: false,
    baseId: "library", workspaceId: "workspace", onFocusSources: vi.fn(), onOpen: vi.fn(), onStep: vi.fn(),
    onBack: vi.fn(), onOpenSource: vi.fn(), onOpenLibrarySource: vi.fn(), onSourceCount: vi.fn(), onNotify: vi.fn(),
  };
}

function renderHome(messages: SessionMessage[], workspaceId: string) {
  const onAsk = vi.fn();
  const onNotify = vi.fn();
  render(<HomeAsk active session={null} messages={messages} bases={[]} pending={null} live={null} error={null}
    composer={null} scopeSummary="All libraries" webUsedInSession={false} workspaceId={workspaceId} onAsk={onAsk}
    onBackToSearch={vi.fn()} onNew={vi.fn()} onFile={vi.fn()} onOpenSource={vi.fn()} onNotify={onNotify} />);
  return { onAsk, onNotify };
}

const block = (id: string, content: string) => ({ id, parentId: null, kind: "paragraph", content, locator: "", headings: [], anchor: {} });
const source = (asset: { mediaType: string; originalName: string } | null) => ({ id: "src_1", title: "Cell paper", kind: "file", asset: asset ? { id: "asset_1", sizeBytes: 10, ...asset } : null }) as unknown as SourceDetail;
const structure = (citedText = library.quote): SourceStructure => ({
  sourceId: library.sourceId, revisionId: "rev_1", parser: null, nextOffset: null,
  processing: { state: "ready", jobId: null, revisionId: "rev_1", warning: null },
  blocks: [block("b1", "First block."), block("b2", citedText), block("b3", "Third block.")],
});

beforeEach(() => {
  window.localStorage.clear();
  vi.mocked(knowledgeApi.sourceStructure).mockResolvedValue(structure());
});

describe("Feed evidence", () => {
  const revisions = { ...answer, citations: [
    { ...feed, id: "first", sourceTitle: "First bulletin", sourceMetadata: { feedVersion: "version-a" } },
    { ...feed, id: "second", sourceTitle: "Second bulletin", sourceMetadata: { feedVersion: "version-b" } },
  ] };

  it("keeps Library imports separate across versions of one feed item", async () => {
    const keep = vi.spyOn(feedsApi, "importItem").mockResolvedValue(receipt);
    const props = paneProps(revisions);
    render(<EvidencePane {...props} detail={null} />);
    const first = within(screen.getByText("First bulletin").closest("article")!);
    const second = within(screen.getByText("Second bulletin").closest("article")!);
    await userEvent.click(second.getByRole("button", { name: "+ Add to library" }));
    expect(keep).toHaveBeenCalledExactlyOnceWith("workspace", "item", { knowledgeBaseId: "library", expectedVersion: "version-b" });
    expect(second.getByRole("button", { name: "In library · Open" })).toBeEnabled();
    expect(first.getByRole("button", { name: "+ Add to library" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Add all cited (1)" })).toBeEnabled();
  });

  it("keeps Inbox saves separate across versions of one feed item", async () => {
    const keep = vi.spyOn(feedsApi, "importItem").mockResolvedValue({ ...receipt, knowledgeBaseId: null });
    renderHome([revisions], "versions");
    await userEvent.click(screen.getByRole("button", { name: "Save to Inbox: Second bulletin" }));
    expect(keep).toHaveBeenCalledExactlyOnceWith("versions", "item", { knowledgeBaseId: null, expectedVersion: "version-b" });
    expect(screen.getByRole("button", { name: "Saved to Inbox: Second bulletin" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Save to Inbox: First bulletin" })).toBeEnabled();
  });

  it("keeps a redacted citation by item and version, then opens the imported source", async () => {
    const item = { ...feed, sourceMetadata: { feedVersion: "version-1" } };
    const props = paneProps({ ...answer, citations: [item] });
    const detail = { contextKey: answer.id, citations: [item], index: 0 };
    const keep = vi.spyOn(feedsApi, "importItem").mockResolvedValue(receipt);
    const refreshed = vi.fn();
    window.addEventListener("gunther:sources-updated", refreshed, { once: true });
    render(<EvidencePane {...props} detail={detail} />);

    expect(screen.getByText(feed.sourceTitle)).toBeVisible();
    const label = screen.getByText("Feed · Publisher · 2026-12-29");
    expect(label.closest("header")?.querySelector(".kind-feed .lucide-rss")).toBeVisible();
    expect(screen.getByRole("heading", { name: "What the feed item says" })).toBeVisible();
    expect(screen.getByText(feed.quote, { selector: "blockquote" })).toBeVisible();
    expect(screen.getByText("Matched from your local feed cache.")).toBeVisible();
    expect(screen.queryByRole("link")).toBeNull();
    expect(keep).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: "+ Add to library" }));
    expect(keep).toHaveBeenCalledExactlyOnceWith("workspace", "item", { knowledgeBaseId: "library", expectedVersion: "version-1" });
    expect(refreshed).toHaveBeenCalledOnce();
    expect(knowledgeApi.captureWeb).not.toHaveBeenCalled();
    expect(knowledgeApi.source).not.toHaveBeenCalled();
    expect(knowledgeApi.sourceStructure).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "In library · Open source" }));
    expect(props.onOpenLibrarySource).toHaveBeenCalledWith(receipt.sourceId);
  });

  it("deduplicates cited feed passages by item and counts uncited feed searches separately", async () => {
    const keep = vi.spyOn(feedsApi, "importItem").mockResolvedValue(receipt);
    const props = paneProps({ ...answer, citations: [feed, { ...feed, id: "second" }, { ...web, librarySourceId: "existing" }],
      context: { ...answer.context,
        steps: [{ tool: "search_feeds", label: "Searching feeds", query: "", error: null, found: 2 }],
        searched: [feedHit],
      } });
    render(<EvidencePane {...props} detail={null} />);
    expect(screen.getByText("1 search · 1 step")).toBeVisible();
    await userEvent.click(screen.getByText("Also searched"));
    expect(screen.getByText("Feed").querySelector(".lucide-rss")).toBeVisible();
    expect(screen.getByText("Publisher · Seen 2026-12-29")).toBeVisible();
    expect(screen.getByText("More news.")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Add all cited (1)" }));
    expect(keep).toHaveBeenCalledExactlyOnceWith("workspace", "item", { knowledgeBaseId: "library" });
    expect(screen.getAllByRole("button", { name: "In library · Open" })).toHaveLength(3);
    expect(knowledgeApi.captureWeb).not.toHaveBeenCalled();
  });

  it.each([null, web.url!])("saves an uncited feed hit by ID and version with URL %s", async (url) => {
    const keep = vi.spyOn(feedsApi, "importItem").mockResolvedValue({ ...receipt, itemId: "uncited" });
    const props = paneProps({ ...answer, citations: [], context: { ...answer.context, searched: [{ ...feedHit, url }] } });
    render(<EvidencePane {...props} detail={null} />);
    await userEvent.click(screen.getByText("Also searched"));
    const row = within(screen.getByText(feedHit.title).closest("article")!);
    if (url) expect(row.getByRole("link")).toHaveAttribute("href", url);
    else expect(row.queryByRole("link")).toBeNull();
    await userEvent.click(row.getByRole("button", { name: "+ Add to library" }));
    expect(keep).toHaveBeenCalledExactlyOnceWith("workspace", "uncited", {
      knowledgeBaseId: "library", expectedVersion: "version-2",
    });
    expect(knowledgeApi.captureWeb).not.toHaveBeenCalled();
    await userEvent.click(row.getByRole("button", { name: "In library · Open" }));
    expect(props.onOpenLibrarySource).toHaveBeenCalledWith(receipt.sourceId);
  });

  it("refreshes a chat with only an uncited feed hit when its source is saved or trashed elsewhere", async () => {
    const props = paneProps({ ...answer, citations: [], context: { ...answer.context, searched: [feedHit] } });
    const { session, selected } = props;
    const saved = { ...selected, context: { ...selected.context, searched: [{ ...feedHit, librarySourceId: "matched" }] } };
    vi.spyOn(knowledgeApi, "sessions").mockResolvedValue([session]);
    vi.spyOn(knowledgeApi, "session").mockResolvedValueOnce(session)
      .mockResolvedValueOnce({ ...session, messages: [saved] }).mockResolvedValue(session);
    function Chat() {
      const { activeSession } = useLibraryChats(props.baseId, props.onNotify, props.onOpen);
      return <EvidencePane {...props} session={activeSession} selected={activeSession?.messages[0] ?? null} detail={null} />;
    }
    render(<Chat />);
    await userEvent.click(await screen.findByText("Also searched"));
    expect(screen.getByRole("button", { name: "+ Add to library" })).toBeEnabled();
    fireEvent(window, new CustomEvent("gunther:sources-updated"));
    await userEvent.click(await screen.findByRole("button", { name: "In library · Open" }));
    expect(props.onOpenLibrarySource).toHaveBeenCalledWith("matched");
    fireEvent(window, new CustomEvent("gunther:sources-updated", { detail: { trashedSourceId: "matched" } }));
    expect(await screen.findByRole("button", { name: "+ Add to library" })).toBeEnabled();
  });

  it("groups saved output passages by feed ID and shares live library matches only within that item", async () => {
    const first = { ...feed, url: web.url! };
    const other = { ...first, id: "other", feedItemId: "other-item", sourceTitle: "Another item" };
    const output: Artifact = {
      id: "deck", lineageId: "lineage", workspaceId: "workspace", knowledgeBaseId: "library", title: "Deck",
      kind: "slides", format: "slides", style: "slides", outputType: "Slides", audience: "student", origin: "build",
      versionNumber: 1, supersedesArtifactId: null, createdAt: at, contentHash: "hash", manifestHash: "seal",
      content: "", scope: null, sections: [], unitSnapshots: [], acceptedUnitIds: [], unitCount: 0, modelLabel: null,
      inputs: { sources: 0, units: 0, sessions: 0 }, brief: "", outline: [], provenance: { acceptedOnly: false,
        acceptedUnitIds: [], schemaVersion: 2, generator: "gunther.output-agents.v1", workspaceId: "workspace",
        knowledgeBaseId: "library", knowledgeBaseQuestion: "", revisionIds: [] },
      citations: [first, { ...first, id: "next", librarySourceId: "matched" }, other, web],
    };
    const props = paneProps();
    const keep = vi.spyOn(feedsApi, "importItem").mockResolvedValue({ ...receipt, itemId: "other-item" });
    render(<EvidencePane {...props} output={output} detail={null} />);
    expect(screen.getAllByRole("article")).toHaveLength(3);
    const group = within(screen.getByText(first.sourceTitle).closest("article")!);
    expect(group.getByRole("button", { name: "Inspect citation 2" })).toBeVisible();
    await userEvent.click(group.getByRole("button", { name: "In library · Open" }));
    expect(props.onOpenLibrarySource).toHaveBeenCalledWith("matched");
    await userEvent.click(within(screen.getByText(other.sourceTitle).closest("article")!).getByText("+ Add to library"));
    expect(keep).toHaveBeenCalledExactlyOnceWith("workspace", "other-item", { knowledgeBaseId: "library" });
    expect(within(screen.getByText(web.sourceTitle).closest("article")!).getByText("+ Add to library")).toBeEnabled();
  });

  it("does not turn a feed save into a web capture when the workspace is unavailable", async () => {
    const keep = vi.spyOn(feedsApi, "importItem").mockResolvedValue(receipt);
    const props = paneProps({ ...answer, citations: [{ ...feed, url: web.url! }] });
    render(<EvidencePane {...props} workspaceId={null} detail={null} />);
    await userEvent.click(screen.getByRole("button", { name: "+ Add to library" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Connect to a workspace");
    expect(keep).not.toHaveBeenCalled();
    expect(knowledgeApi.captureWeb).not.toHaveBeenCalled();
  });

  it("only falls back to the public page after a 404 and keeps the library destination", async () => {
    const item = { ...feed, url: web.url! };
    const props = paneProps({ ...answer, citations: [item] });
    vi.spyOn(feedsApi, "importItem")
      .mockRejectedValueOnce(new ApiRequestError("The item changed.", 409))
      .mockRejectedValueOnce(new ApiRequestError("Gone", 404));
    vi.mocked(knowledgeApi.captureWeb).mockResolvedValueOnce(webCapture);
    render(<EvidencePane {...props} detail={{ contextKey: answer.id, citations: [item], index: 0 }} />);
    expect(screen.getByRole("link", { name: "Open example.org" })).toHaveAttribute("href", web.url);
    await userEvent.click(screen.getByRole("button", { name: "+ Add to library" }));
    expect(screen.getByRole("alert")).toHaveTextContent("The item changed.");
    expect(knowledgeApi.captureWeb).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(knowledgeApi.captureWeb).toHaveBeenCalledExactlyOnceWith({
      url: web.url, title: feed.sourceTitle, knowledgeBaseId: "library", clientCaptureId: expect.any(String),
    }, "workspace");
    await userEvent.click(screen.getByRole("button", { name: "In library · Open source" }));
    expect(props.onOpenLibrarySource).toHaveBeenCalledWith("fallback");
  });

  it.each([null, "file:///private/path", "http://localhost/item", "https://user:pass@example.org/"])(
    "does not offer or capture an unsafe or redacted URL after a 404 (%s)", async (url) => {
      vi.spyOn(feedsApi, "importItem").mockRejectedValue(new ApiRequestError("Gone", 404));
      render(<EvidencePane {...paneProps({ ...answer, citations: [{ ...feed, url }] })} detail={null} />);
      expect(screen.queryByRole("link")).toBeNull();
      await userEvent.click(screen.getByRole("button", { name: "+ Add to library" }));
      expect(screen.getByRole("alert")).toHaveTextContent("This item is no longer available.");
      expect(knowledgeApi.captureWeb).not.toHaveBeenCalled();
    },
  );

  it("saves a redacted feed citation from Home and shares its status with the evidence detail", async () => {
    const keep = vi.spyOn(feedsApi, "importItem").mockResolvedValue({ ...receipt, knowledgeBaseId: null });
    const { onNotify } = renderHome([answer], "home");
    const card = screen.getByRole("button", { name: "Show evidence 1: Daily bulletin" });
    expect(card.querySelector(".lucide-rss")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Save to Inbox: Daily bulletin" }));
    expect(keep).toHaveBeenCalledExactlyOnceWith("home", "item", { knowledgeBaseId: null });
    expect(onNotify).toHaveBeenCalledWith("Saved to Inbox.");
    expect(screen.getByRole("button", { name: "Saved to Inbox: Daily bulletin" })).toBeDisabled();
    await userEvent.click(card);
    const detail = within(screen.getByRole("complementary", { name: "Evidence" }));
    expect(detail.getByRole("button", { name: "Saved to Inbox: Daily bulletin" })).toBeDisabled();
    expect(detail.queryByRole("link")).toBeNull();
    expect(knowledgeApi.source).not.toHaveBeenCalled();
    expect(knowledgeApi.captureWeb).not.toHaveBeenCalled();
  });

  it("uses the Inbox web capture payload when a linked feed item has been pruned", async () => {
    vi.spyOn(feedsApi, "importItem").mockRejectedValue(new ApiRequestError("Gone", 404));
    vi.mocked(knowledgeApi.captureWeb).mockResolvedValueOnce(webCapture);
    renderHome([{ ...answer, citations: [{ ...feed, url: web.url! }] }], "pruned");
    await userEvent.click(screen.getByRole("button", { name: "Save to Inbox: Daily bulletin" }));
    expect(knowledgeApi.captureWeb).toHaveBeenCalledExactlyOnceWith({
      url: web.url, title: feed.sourceTitle, clientCaptureId: expect.any(String),
    }, "pruned");
    expect(screen.getByRole("button", { name: "Saved to Inbox: Daily bulletin" })).toBeDisabled();
  });

  it("does not reuse a previous Inbox attempt's link when the current citation is redacted", async () => {
    const linked = { ...feed, id: "linked", url: web.url!, sourceTitle: "Earlier bulletin" };
    vi.spyOn(feedsApi, "importItem")
      .mockRejectedValueOnce(new ApiRequestError("Changed", 409))
      .mockRejectedValueOnce(new ApiRequestError("Gone", 404));
    const { onNotify } = renderHome([{ ...answer, citations: [linked, feed] }], "redacted");
    await userEvent.click(screen.getByRole("button", { name: "Save to Inbox: Earlier bulletin" }));
    await userEvent.click(screen.getByRole("button", { name: "Save to Inbox: Daily bulletin" }));
    expect(onNotify).toHaveBeenLastCalledWith("This item is no longer available.");
    expect(knowledgeApi.captureWeb).not.toHaveBeenCalled();
  });

  it("lets the live Home composer choose the feed scope on retry", async () => {
    const question: SessionMessage = { ...answer, role: "user", content: "What changed?", citations: [],
      context: { ...answer.context, interrupted: "failed", askFailure: {
        needsModel: false, hasTrace: false, options: { feeds: true, feedGroupIds: ["old"], web: true, skill: "compare" },
      } } };
    const { onAsk } = renderHome([question], "retry");
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onAsk).toHaveBeenCalledExactlyOnceWith(question.content, { skill: "compare" });
  });
});

describe("EvidencePanel", () => {
  it("shows the matched web passage, then a link out to the page", () => {
    render(<EvidencePanel citation={web} index={0} onClose={vi.fn()} />);
    expect(screen.getByText("CD3D marks T cells.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Show (context|full passage)/ })).not.toBeInTheDocument();
    expect(screen.getByText("Outside your library")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Open example\.org/ })).toHaveAttribute("href", "https://www.example.org/post");
    expect(screen.queryByRole("button", { name: "+ Add to library" })).toBeNull();
  });

  it.each([["web", web], ["library", library]] as const)("leads with a unique verbatim %s quote and marks it in context", async (_kind, citation) => {
    vi.mocked(knowledgeApi.source).mockResolvedValue(source(null));
    const supportText = `The passage begins here.\n\n${citation.quote} The passage continues here.`;
    render(<EvidencePanel citation={{ ...citation, supportText }} onClose={vi.fn()} />);

    const quote = screen.getByText(citation.quote, { selector: "blockquote.gx-evidence-quote" });
    const toggle = screen.getByRole("button", { name: "Show context" });
    const context = document.getElementById(toggle.getAttribute("aria-controls")!);
    expect(quote).toBeVisible();
    expect(context).not.toBeVisible();
    expect(toggle).toHaveAttribute("aria-expanded", "false");

    await userEvent.click(toggle);
    expect(toggle).toHaveAccessibleName("Hide context");
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(context).toBeVisible();
    expect(context?.textContent).toBe(supportText);
    expect(context?.querySelector("mark")?.textContent).toBe(citation.quote);
    expect(screen.queryByText("First block.")).not.toBeInTheDocument();

    await userEvent.click(toggle);
    expect(quote).toBeVisible();
    expect(context).not.toBeVisible();
  });

  const sentence = "The team compared the two records.";
  const preview = `${sentence} `.repeat(9).trimEnd();
  const passage = `${preview} Counterbalancing completed the review.`;

  it.each([
    ["a quote alone", { quote: passage }],
    ["identical support and quote", { supportText: passage, quote: passage }],
    ["a repeated quote", { supportText: passage, quote: sentence }],
    ["a quote with different casing", { supportText: passage, quote: "Counterbalancing Completed" }],
  ] as const)("previews a long passage with %s and reveals the full wording", async (_case, fields) => {
    render(<EvidencePanel citation={{ ...web, ...fields }} onClose={vi.fn()} />);
    const panel = screen.getByRole("complementary", { name: "Evidence" });
    const quote = screen.getByText(`${preview}…`, { selector: "blockquote" });
    expect(quote.textContent).toBe(`${preview}…`);
    expect(screen.queryByRole("button", { name: "Show context" })).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Show full passage" }));
    expect(quote.textContent).toBe(passage);
    expect(panel.querySelector("mark")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Show less" }));
    expect(quote.textContent).toBe(`${preview}…`);
  });

  it("previews a long passage in desktop webviews without word segmentation", () => {
    const segmenter = vi.spyOn(Intl, "Segmenter", "get").mockReturnValue(undefined as never);
    try {
      render(<EvidencePanel citation={{ ...web, quote: passage }} onClose={vi.fn()} />);
      expect(screen.getByText(`${preview}…`, { selector: "blockquote" })).toBeVisible();
    } finally {
      segmenter.mockRestore();
    }
  });

  it("shows a short saved passage directly when the citation has only support text and an original PDF", async () => {
    vi.mocked(knowledgeApi.source).mockResolvedValue(source({ mediaType: "application/pdf", originalName: "paper.pdf" }));
    render(<EvidenceDetail citation={{ ...library, quote: "", supportText: "The record ends here." }} />);

    const original = await screen.findByRole("button", { name: "Original · p. 3" });
    const passageTab = screen.getByRole("button", { name: "Passage" });
    expect(passageTab).toHaveClass("is-active");
    expect(screen.getByText("The record ends here.", { selector: "blockquote" })).toBeVisible();
    expect(screen.queryByRole("button", { name: /Show (context|full passage)/ })).not.toBeInTheDocument();

    await userEvent.click(original);
    expect(await screen.findByTestId("pdf")).toBeVisible();
    await userEvent.click(passageTab);
    expect(screen.getByText("The record ends here.", { selector: "blockquote" })).toBeVisible();
  });

  it("opens a saved web passage without an explicit kind as a web citation", () => {
    const { kind: _kind, ...older } = web;
    render(<EvidenceDetail citation={{ ...older, locator: "public web" }} />);
    expect(screen.getByText("Web · example.org")).toBeVisible();
    expect(screen.getByText("Outside your library")).toBeVisible();
    expect(screen.getByRole("link", { name: /Open example\.org/ })).toHaveAttribute("href", "https://www.example.org/post");
  });

  it("closes when the page outside it is pressed, but not for its own content or for something that opens a source", async () => {
    const onClose = vi.fn();
    render(<>
      <main>Conversation</main>
      <button type="button" aria-label="Inspect citation 2">[2]</button>
      <EvidencePanel citation={web} index={0} onClose={onClose} />
    </>);
    await userEvent.click(screen.getByText("CD3D marks T cells."));
    await userEvent.click(screen.getByRole("button", { name: "Inspect citation 2" }));
    expect(onClose).not.toHaveBeenCalled();
    await userEvent.click(screen.getByText("Conversation"));
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("switches evidence from a marked trigger while keeping the panel open", async () => {
    const second = { ...web, id: "c_second", quote: "A different passage." };
    const closed = vi.fn();
    function Reader() {
      const [citation, setCitation] = useState<ConversationCitation | null>(web);
      return <>
        <button type="button" data-opens-evidence onClick={() => setCitation(second)}>Other answer sources</button>
        {citation && <EvidencePanel citation={citation} index={0} onClose={() => { closed(); setCitation(null); }} />}
      </>;
    }
    render(<Reader />);
    const panel = screen.getByRole("complementary", { name: "Evidence" });
    await userEvent.click(screen.getByRole("button", { name: "Other answer sources" }));
    expect(closed).not.toHaveBeenCalled();
    expect(screen.getByRole("complementary", { name: "Evidence" })).toBe(panel);
    expect(screen.getByText(second.quote)).toBeVisible();
  });

  it("shows a library passage among its neighbours and opens the source", async () => {
    vi.mocked(knowledgeApi.source).mockResolvedValue(source(null));
    const onOpenSource = vi.fn();
    render(<EvidencePanel citation={library} index={1} onClose={vi.fn()} onOpenSource={onOpenSource} />);
    expect(await screen.findByText("First block.")).toBeInTheDocument();
    expect(screen.getByText("Second block.")).toHaveClass("is-cited");
    expect(screen.queryByRole("button", { name: /Original/ })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: /Open source/ }));
    expect(onOpenSource).toHaveBeenCalledWith("src_1");
  });

  it.each([
    { occurrence: "repeated", text: "Sample A showed 18% and sample B also showed 18%.", marks: [] },
    { occurrence: "unique", text: "Sample A showed 12% and sample B showed 18%.", marks: ["18%"] },
  ])("renders the full structured block when the exact quote is $occurrence", async ({ text, marks }) => {
    vi.mocked(knowledgeApi.source).mockResolvedValue(source(null));
    vi.mocked(knowledgeApi.sourceStructure).mockResolvedValue(structure(text));
    render(<EvidencePanel citation={{ ...library, quote: "18%" }} onClose={vi.fn()} />);
    const panel = screen.getByRole("complementary", { name: "Evidence" });

    expect(await screen.findByText("First block.")).toBeVisible();
    expect(panel.querySelector(".gx-evidence-context .is-cited")?.textContent).toBe(text);
    expect(Array.from(panel.querySelectorAll("mark"), (mark) => mark.textContent)).toEqual(marks);
  });

  it("views the cited PDF page at the floating panel's chosen width, and the panel closes", async () => {
    vi.mocked(knowledgeApi.source).mockResolvedValue(source({ mediaType: "application/pdf", originalName: "paper.pdf" }));
    const onClose = vi.fn();
    render(<EvidencePanel citation={library} onClose={onClose} />);
    const resize = screen.getByRole("separator", { name: "Resize evidence" });
    expect(resize).toHaveAttribute("aria-valuenow", "460");
    fireEvent.keyDown(resize, { key: "ArrowLeft" });
    expect(resize).toHaveAttribute("aria-valuenow", "484");
    await userEvent.click(await screen.findByRole("button", { name: /Original · p\. 3/ }));
    expect(await screen.findByTestId("pdf")).toHaveAttribute("data-page", "3");
    expect(resize).toHaveAttribute("aria-valuenow", "484");
    expect(screen.getByRole("complementary", { name: "Evidence" })).toHaveClass("gx-evidence");
    await userEvent.click(screen.getByRole("button", { name: "Close evidence" }));
    expect(onClose).toHaveBeenCalledOnce();
    await userEvent.keyboard("{Escape}");
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(2));
  });

  it("still shows the quote when the source cannot be loaded", async () => {
    vi.mocked(knowledgeApi.source).mockRejectedValue(new Error("gone"));
    vi.mocked(knowledgeApi.sourceStructure).mockRejectedValue(new Error("gone"));
    render(<EvidencePanel citation={library} onClose={vi.fn()} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("only the quote is shown");
    expect(screen.getByText("Second block.")).toBeInTheDocument();
  });
});

it("shares the citation viewer with inline navigation", async () => {
  const onBack = vi.fn();
  const onNext = vi.fn();
  render(<EvidenceDetail citation={web} index={0} onBack={onBack} position={0} total={2} onNext={onNext} />);
  expect(screen.getByText("1 / 2")).toBeVisible();
  expect(screen.getByRole("button", { name: "Previous source" })).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Next source" }));
  await userEvent.click(screen.getByRole("button", { name: "All 2 sources" }));
  expect(onNext).toHaveBeenCalledOnce();
  expect(onBack).toHaveBeenCalledOnce();
});

it("shows the source kind and replaces a placeholder passage heading", async () => {
  vi.mocked(knowledgeApi.source).mockResolvedValue({ ...source(null), kind: "note" });
  render(<EvidenceDetail citation={{ ...library, locator: "Source text" }} index={1} />);
  const kind = await screen.findByText("Note", { selector: ".gx-evidence-title small" });
  expect(kind.closest("header")?.querySelector(".gx-kind-icon.kind-note")).toBeVisible();
  expect(screen.getByText("[2]")).toBeVisible();
  expect(screen.getByRole("heading", { name: "Passage" })).toBeVisible();
  expect(screen.queryByText("Source text")).toBeNull();
  expect(screen.queryByRole("button", { name: "Show in answer" })).toBeNull();
});

it("uses chips through five passages and keeps the selection in the six-passage picker", async () => {
  const passages = Array.from({ length: 6 }, (_, index) => ({ ...web, id: `passage-${index}`, quote: `Quote ${index + 1}`, anchor: { page: index + 2 } }));
  const first = passages[0]!;
  const onClose = vi.fn();
  const { rerender } = render(<EvidencePanel citation={first} passages={passages.slice(0, 5)} onClose={onClose} />);
  const chip = screen.getByRole("button", { name: "Passage 5 · p. 6" });
  await userEvent.click(chip);
  expect(chip).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByText("Quote 5")).toBeVisible();
  expect(screen.queryByRole("combobox")).toBeNull();
  rerender(<EvidencePanel citation={first} passages={passages} onClose={onClose} />);
  const picker = screen.getByRole("combobox", { name: "Passage" });
  expect(picker).toHaveValue("passage-4");
  await userEvent.selectOptions(picker, "passage-5");
  expect(screen.getByText("Quote 6")).toBeVisible();
});

it("offers the library action beside the original page when a library handler is supplied", async () => {
  const openSource = vi.fn();
  const importOne = vi.fn();
  const actions = { openSource, importOne, importAll: vi.fn(), batching: false, busy: false };
  const { rerender } = render(<EvidenceDetail citation={web} webImports={{ ...actions, status: () => ({ status: "idle" }) }} />);
  await userEvent.click(screen.getByRole("button", { name: "+ Add to library" }));
  expect(importOne).toHaveBeenCalledWith(expect.objectContaining({ url: web.url, title: web.sourceTitle }));
  rerender(<EvidenceDetail citation={web} webImports={{ ...actions, status: () => ({ status: "imported", sourceId: "captured" }) }} />);
  await userEvent.click(screen.getByRole("button", { name: "In library · Open source" }));
  expect(openSource).toHaveBeenCalledWith("captured");
  expect(screen.getByRole("link", { name: "Open example.org" })).toHaveAttribute("href", web.url);
});

it("returns from an inline original PDF to its cited passage", async () => {
  vi.mocked(knowledgeApi.source).mockResolvedValue(source({ mediaType: "application/pdf", originalName: "paper.pdf" }));
  render(<EvidenceDetail citation={library} />);
  await userEvent.click(await screen.findByRole("button", { name: /Original · p\. 3/ }));
  expect(await screen.findByTestId("pdf")).toHaveAttribute("data-page", "3");
  await userEvent.click(screen.getByRole("button", { name: "Passage" }));
  expect(screen.queryByTestId("pdf")).not.toBeInTheDocument();
  expect(screen.getByText("Second block.")).toHaveClass("is-cited");
});
