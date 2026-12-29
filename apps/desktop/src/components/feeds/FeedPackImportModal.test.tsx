import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { FeedImportPreviewOut } from "@gunther/contracts";
import { FeedPackImportModal } from "./FeedPackImportModal";
import { cadenceShort } from "./streamDescriptions";

const basePreview: FeedImportPreviewOut = {
  format: "gunther.feeds.pack",
  groups: [
    {
      name: "Quant",
      focus: "Factor research and market microstructure",
      status: "new",
      existingHasFocus: false,
      existingFocus: null,
    },
    {
      name: "Biology",
      focus: "New pack biology focus",
      status: "existing",
      existingHasFocus: false,
      existingFocus: null,
    },
    {
      name: "Macro",
      focus: "Incoming macro focus",
      status: "existing",
      existingHasFocus: true,
      existingFocus: "Local macro focus",
    },
  ],
  items: [
    {
      index: 0,
      adapter: "arxiv",
      title: "arXiv q-fin",
      group: "Quant",
      category: "papers",
      domain: "finance_macro",
      catalogId: "arxiv.qfin",
      readerPolicy: "manual",
      refreshIntervalMinutes: 1440,
      enabled: true,
      config: { categories: ["q-fin"], query: "" },
      status: "add",
      reason: null,
      notice: null,
      needsBridge: false,
    },
    {
      index: 1,
      adapter: "rss_atom",
      title: "Quant Blog",
      group: "Quant",
      category: "blogs",
      domain: "finance_macro",
      catalogId: null,
      readerPolicy: "manual",
      refreshIntervalMinutes: 0,
      enabled: false,
      config: { url: "https://example.org/quant.xml" },
      status: "add",
      reason: null,
      notice: "Imported paused",
      needsBridge: false,
    },
    {
      index: 2,
      adapter: "rss_atom",
      title: "Already Followed Bio",
      group: "Biology",
      category: "blogs",
      domain: "biomed",
      catalogId: null,
      readerPolicy: "manual",
      refreshIntervalMinutes: 240,
      enabled: true,
      config: { url: "https://example.org/bio.xml" },
      status: "existing",
      reason: "Already subscribed",
      notice: null,
      needsBridge: false,
    },
    {
      index: 3,
      adapter: "rsshub",
      title: "Macro Channel",
      group: "Macro",
      category: "news",
      domain: "finance_macro",
      catalogId: null,
      readerPolicy: "manual",
      refreshIntervalMinutes: 120,
      enabled: true,
      config: { route: "/macro/daily" },
      status: "invalid",
      reason: "Configure an RSSHub bridge to import this channel.",
      notice: null,
      needsBridge: true,
    },
  ],
  addCount: 2,
  existingCount: 1,
  invalidCount: 1,
  rsshubConfigured: false,
  bridgeRevision: null,
  warnings: ["RSSHub entries require a configured bridge."],
};

describe("FeedPackImportModal", () => {
  it("pre-selects addable items, discloses group focus merge rules, deduplicates RSSHub warning, and submits sorted indices", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const onClose = vi.fn();

    render(
      <FeedPackImportModal
        filename="quant.gunther-feeds.json"
        preview={basePreview}
        importing={false}
        error={null}
        onConfirm={onConfirm}
        onClose={onClose}
      />,
    );

    expect(screen.getByRole("heading", { name: "Import Feeds Pack" })).toBeVisible();
    expect(screen.getByText("quant.gunther-feeds.json")).toBeVisible();
    expect(screen.getByText("2 new · 1 already subscribed · 1 unavailable")).toBeVisible();
    // Selected item 0 is enabled with positive cadence -> accurate background refresh disclosure.
    expect(screen.getByText("Nothing is fetched immediately; scheduled sources will refresh automatically on their cadence.")).toBeVisible();
    // Duplicate backend warning is filtered out when the RSSHub banner is rendered.
    expect(screen.queryByText("RSSHub entries require a configured bridge.")).not.toBeInTheDocument();
    // Redundant "Already subscribed" reason paragraph is suppressed.
    expect(screen.getAllByText("Already subscribed")).toHaveLength(1);

    // Group focus merge disclosures
    expect(screen.getByText("New group")).toBeVisible();
    expect(screen.getByText(/Factor research and market microstructure/)).toBeVisible();
    expect(screen.getByText("Pack focus (applied only when importing a new source in this group):")).toBeVisible();
    expect(screen.getByText("Keeps your existing focus note")).toBeVisible();
    expect(screen.getByText("Pack focus (not applied):")).toBeVisible();

    // Status pills & disabled non-addable checkboxes
    expect(screen.getByText("Paused")).toBeVisible();
    expect(screen.getByText("Imported paused")).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Already Followed Bio" })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "Macro Channel" })).toBeDisabled();
    expect(screen.getByText("Needs RSSHub")).toBeVisible();

    // Deselect item 0 (scheduled) -> footer switches to manual-only copy and group box is indeterminate.
    const quantGroupBox = screen.getByRole("checkbox", { name: "Select all new sources in Quant" }) as HTMLInputElement;
    expect(quantGroupBox.checked).toBe(true);
    expect(quantGroupBox.indeterminate).toBe(false);

    await user.click(screen.getByRole("checkbox", { name: "arXiv q-fin" }));
    expect(quantGroupBox.indeterminate).toBe(true);
    expect(screen.getByText("Nothing is fetched online until you refresh.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Import 1 source" })).toBeEnabled();

    await user.click(screen.getByRole("button", { name: "Import 1 source" }));
    expect(onConfirm).toHaveBeenCalledExactlyOnceWith([1]);
  });

  it("hides 'New group' when 0 items in a new group are selected", async () => {
    const user = userEvent.setup();
    render(
      <FeedPackImportModal
        filename="quant.gunther-feeds.json"
        preview={basePreview}
        importing={false}
        error={null}
        onConfirm={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText("New group")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Clear selection" }));
    expect(screen.queryByText("New group")).not.toBeInTheDocument();
    expect(screen.getByText("Not created (0 selected)")).toBeVisible();
  });

  it("lets users swap selection between in-file duplicate copies", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const dupPreview: FeedImportPreviewOut = {
      format: "gunther.feeds.pack",
      groups: [
        { name: "Group A", focus: null, status: "new", existingHasFocus: false, existingFocus: null },
        { name: "Group B", focus: null, status: "new", existingHasFocus: false, existingFocus: null },
      ],
      items: [
        {
          ...basePreview.items[0]!,
          index: 0,
          title: "Feed Copy 1",
          group: "Group A",
          status: "add",
          duplicateOfIndex: null,
        },
        {
          ...basePreview.items[0]!,
          index: 1,
          title: "Feed Copy 2",
          group: "Group B",
          status: "existing",
          reason: "Duplicate entry in this file",
          notice: "Same URL as copy 1",
          duplicateOfIndex: 0,
        },
      ],
      addCount: 1,
      existingCount: 1,
      invalidCount: 0,
      rsshubConfigured: true,
      bridgeRevision: null,
      warnings: [],
    };

    render(
      <FeedPackImportModal
        filename="dups.gunther-feeds.json"
        preview={dupPreview}
        importing={false}
        error={null}
        onConfirm={onConfirm}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText("Duplicate in file")).toBeVisible();
    expect(screen.getByText("Same URL as copy 1")).toBeVisible();
    expect(screen.queryByText("Duplicate entry in this file")).not.toBeInTheDocument();

    const copy1 = screen.getByRole("checkbox", { name: "Feed Copy 1" }) as HTMLInputElement;
    const copy2 = screen.getByRole("checkbox", { name: "Feed Copy 2" }) as HTMLInputElement;
    expect(copy1.checked).toBe(true);
    expect(copy2.checked).toBe(false);
    expect(copy2).toBeEnabled();

    await user.click(copy2);
    expect(copy1.checked).toBe(false);
    expect(copy2.checked).toBe(true);

    // Group B has no `add` items of its own, yet selecting Copy #2 shows 1/1 selected and allows group toggle.
    const groupB = screen.getByRole("checkbox", { name: "Select all new sources in Group B" }) as HTMLInputElement;
    expect(groupB).toBeEnabled();
    expect(groupB.checked).toBe(true);
    expect(screen.getByText("1/1 selected", { exact: true })).toBeVisible();
    await user.click(groupB);
    expect(copy2.checked).toBe(false);
    expect(screen.getByRole("button", { name: "Import 0 sources" })).toBeDisabled();
    await user.click(groupB);
    expect(copy2.checked).toBe(true);

    await user.click(screen.getByRole("button", { name: "Import 1 source" }));
    expect(onConfirm).toHaveBeenCalledExactlyOnceWith([1]);
  });

  it("keeps selectable file-local duplicates visible when Hide already subscribed is enabled", async () => {
    const user = userEvent.setup();
    const preview: FeedImportPreviewOut = {
      format: "gunther.feeds.pack",
      groups: [
        { name: "Group A", focus: null, status: "new", existingHasFocus: false, existingFocus: null },
        { name: "Group B", focus: null, status: "new", existingHasFocus: false, existingFocus: null },
      ],
      items: [
        { ...basePreview.items[0]!, index: 0, title: "Copy 1", group: "Group A", status: "add", duplicateOfIndex: null },
        { ...basePreview.items[0]!, index: 1, title: "Copy 2", group: "Group B", status: "existing", duplicateOfIndex: 0 },
        ...Array.from({ length: 6 }, (_, i) => ({
          ...basePreview.items[2]!,
          index: 2 + i,
          title: `Workspace Existing ${i}`,
          group: "Group A",
          status: "existing" as const,
          duplicateOfIndex: null,
        })),
      ],
      addCount: 1,
      existingCount: 7,
      invalidCount: 0,
      rsshubConfigured: true,
      bridgeRevision: null,
      warnings: [],
    };

    render(
      <FeedPackImportModal
        filename="mixed.gunther-feeds.json"
        preview={preview}
        importing={false}
        error={null}
        onConfirm={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("checkbox", { name: "Hide already subscribed" }));
    expect(screen.queryByRole("checkbox", { name: "Workspace Existing 0" })).not.toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Copy 2" })).toBeVisible();
  });

  it("disables actions while refreshingPreview and preserves deselections for the same sessionKey", async () => {
    const user = userEvent.setup();
    const { rerender } = render(
      <FeedPackImportModal
        filename="quant.gunther-feeds.json"
        preview={basePreview}
        importing={false}
        error="RSSHub bridge changed."
        onConfirm={vi.fn()}
        onClose={vi.fn()}
        onRefreshPreview={vi.fn()}
        refreshingPreview={false}
        sessionKey={7}
      />,
    );

    // User explicitly deselects item 1.
    await user.click(screen.getByRole("checkbox", { name: "Quant Blog" }));
    expect(screen.getByRole("button", { name: "Import 1 source" })).toBeEnabled();

    // While refresh is in flight, Import and Refresh preview are disabled.
    rerender(
      <FeedPackImportModal
        filename="quant.gunther-feeds.json"
        preview={basePreview}
        importing={false}
        error="RSSHub bridge changed."
        onConfirm={vi.fn()}
        onClose={vi.fn()}
        onRefreshPreview={vi.fn()}
        refreshingPreview={true}
        sessionKey={7}
      />,
    );
    expect(screen.getByRole("button", { name: "Import 1 source" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Refreshing…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();

    // Updated preview arrives for the same sessionKey with RSSHub now addable;
    // explicit deselection of item 1 stays deselected and newly eligible item 3 starts unchecked.
    const refreshed: FeedImportPreviewOut = {
      ...basePreview,
      rsshubConfigured: true,
      addCount: 3,
      invalidCount: 0,
      items: basePreview.items.map((item) => (
        item.index === 3 ? { ...item, status: "add", reason: null, needsBridge: false } : item
      )),
    };
    rerender(
      <FeedPackImportModal
        filename="quant.gunther-feeds.json"
        preview={refreshed}
        importing={false}
        error={null}
        onConfirm={vi.fn()}
        onClose={vi.fn()}
        onRefreshPreview={vi.fn()}
        refreshingPreview={false}
        sessionKey={7}
      />,
    );
    expect((screen.getByRole("checkbox", { name: "arXiv q-fin" }) as HTMLInputElement).checked).toBe(true);
    expect((screen.getByRole("checkbox", { name: "Quant Blog" }) as HTMLInputElement).checked).toBe(false);
    expect((screen.getByRole("checkbox", { name: "Macro Channel" }) as HTMLInputElement).checked).toBe(false);
  });

  it("formats exact cadences accurately via cadenceShort", () => {
    expect(cadenceShort(0)).toBe("Manual");
    expect(cadenceShort(90)).toBe("90m");
    expect(cadenceShort(60)).toBe("1h");
    expect(cadenceShort(240)).toBe("4h");
    expect(cadenceShort(1440)).toBe("Daily");
    expect(cadenceShort(10080)).toBe("Every 7d");
  });

  it("shows 0-other-sources RSSHub copy when no direct sources can be imported", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const onOpenFeedsSettings = vi.fn();
    const rsshubOnly: FeedImportPreviewOut = {
      ...basePreview,
      items: [
        {
          ...basePreview.items[3]!,
          index: 0,
          title: "",
          config: { route: "/macro/daily" },
        },
      ],
      addCount: 0,
      existingCount: 0,
      invalidCount: 1,
    };

    render(
      <FeedPackImportModal
        filename="rsshub.gunther-feeds.json"
        preview={rsshubOnly}
        importing={false}
        error={null}
        onConfirm={vi.fn()}
        onClose={onClose}
        onOpenFeedsSettings={onOpenFeedsSettings}
      />,
    );

    expect(screen.getByText(/Configure RSSHub in Settings → Feeds, then import this pack again\./)).toBeVisible();
    expect(screen.queryByText(/import the other 0/)).not.toBeInTheDocument();
    // Untitled invalid item falls back to recipe for checkbox accessible name.
    expect(screen.getByRole("checkbox", { name: "rsshub://macro/daily" })).toBeDisabled();

    const btn = screen.getByRole("button", { name: "Configure RSSHub in Settings → Feeds" });
    await user.click(btn);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onOpenFeedsSettings).toHaveBeenCalledTimes(1);
  });

  it("supports tri-state group toggle, Select all new, Clear selection, and Hide already subscribed", async () => {
    const user = userEvent.setup();
    const manyExisting: FeedImportPreviewOut = {
      ...basePreview,
      items: [
        ...basePreview.items,
        ...Array.from({ length: 5 }, (_, i) => ({
          ...basePreview.items[2]!,
          index: 4 + i,
          title: `Existing ${i}`,
        })),
      ],
      existingCount: 6,
    };

    render(
      <FeedPackImportModal
        filename="many.gunther-feeds.json"
        preview={manyExisting}
        importing={false}
        error={null}
        onConfirm={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    const quantGroupBox = screen.getByRole("checkbox", { name: "Select all new sources in Quant" });
    await user.click(quantGroupBox);
    expect(screen.getByRole("button", { name: "Import 0 sources" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Select all new" }));
    expect(screen.getByRole("button", { name: "Import 2 sources" })).toBeEnabled();

    await user.click(screen.getByRole("button", { name: "Clear selection" }));
    expect(screen.getByRole("button", { name: "Import 0 sources" })).toBeDisabled();

    const hideToggle = screen.getByRole("checkbox", { name: "Hide already subscribed" });
    await user.click(hideToggle);
    expect(screen.queryByRole("checkbox", { name: "Already Followed Bio" })).not.toBeInTheDocument();
  });

  it("blocks Escape, backdrop click, filter toggle, and buttons while importing", () => {
    const onClose = vi.fn();
    const manyExisting: FeedImportPreviewOut = {
      ...basePreview,
      items: [
        ...basePreview.items,
        ...Array.from({ length: 5 }, (_, i) => ({
          ...basePreview.items[2]!,
          index: 4 + i,
          title: `Existing ${i}`,
        })),
      ],
      existingCount: 6,
    };
    const { container } = render(
      <FeedPackImportModal
        filename="pack.gunther-feeds.json"
        preview={manyExisting}
        importing={true}
        error={null}
        onConfirm={vi.fn()}
        onClose={onClose}
      />,
    );

    expect(screen.getByRole("button", { name: "Close import preview" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Importing…" })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "Hide already subscribed" })).toBeDisabled();
    fireEvent.mouseDown(container.querySelector(".atlas-overlay")!);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();
  });

  it("renders Refresh preview on error when provided and handles OPML empty state + Escape", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const onRefreshPreview = vi.fn();
    const opmlPreview: FeedImportPreviewOut = {
      format: "opml",
      groups: [],
      items: [
        {
          ...basePreview.items[0]!,
          index: 0,
          group: null,
          status: "existing",
        },
      ],
      addCount: 0,
      existingCount: 1,
      invalidCount: 0,
      rsshubConfigured: true,
      bridgeRevision: null,
      warnings: [],
    };

    render(
      <FeedPackImportModal
        filename="feeds.opml"
        preview={opmlPreview}
        importing={false}
        error="RSSHub bridge changed."
        onConfirm={vi.fn()}
        onClose={onClose}
        onRefreshPreview={onRefreshPreview}
      />,
    );

    expect(screen.getByRole("heading", { name: "Import OPML" })).toBeVisible();
    expect(within(screen.getByRole("dialog")).getByRole("alert")).toHaveTextContent("RSSHub bridge changed.");
    await user.click(screen.getByRole("button", { name: "Refresh preview" }));
    expect(onRefreshPreview).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "All valid sources already followed" })).toBeDisabled();

    fireEvent.keyDown(document, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
