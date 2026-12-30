import type { ApprovalMode, FeedGroupOut } from "@gunther/contracts";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { APPROVAL_MODE_KEY, OPEN_SETTINGS_EVENT, readApprovalMode, useApprovalMode } from "../../models/askModel";
import { toolsApi } from "../../toolsApi";
import { CapabilitiesControl } from "./CapabilitiesPopover";
import type { FeedsProps } from "./FeedsToggle";

const groups: FeedGroupOut[] = [
  { id: "g1", name: "Biology", position: 0, subscriptionCount: 2, errorCount: 0, unreadCount: 1, knowledgeBaseId: null, libraryTitle: null, focus: null, createdAt: "2026-10-01T00:00:00Z" },
  { id: "g2", name: "Markets", position: 1, subscriptionCount: 1, errorCount: 0, unreadCount: 0, knowledgeBaseId: null, libraryTitle: null, focus: null, createdAt: "2026-10-01T00:00:00Z" },
];

function Harness({
  webAvailable = true,
  toolsAvailable = true,
  toolsUnavailableReason = null,
  feedsAvailable = true,
  initialMode = "ask",
  initialFolders = [] as string[],
  initialMcp = [] as string[],
}: {
  webAvailable?: boolean;
  toolsAvailable?: boolean;
  toolsUnavailableReason?: string | null;
  feedsAvailable?: boolean;
  initialMode?: ApprovalMode;
  initialFolders?: string[];
  initialMcp?: string[];
}) {
  const [web, setWeb] = useState(false);
  const [tools, setTools] = useState(false);
  const [feeds, setFeeds] = useState(true);
  const [groupId, setGroupId] = useState<string | null>(null);
  const [attachedFolderIds, setAttachedFolderIds] = useState(initialFolders);
  const [enabledMcpIds, setEnabledMcpIds] = useState(initialMcp);
  const [approvalMode, setApprovalMode] = useState<ApprovalMode>(initialMode);
  const feedsProps: FeedsProps = {
    available: feedsAvailable,
    feeds,
    groupId,
    groups: feedsAvailable ? groups : [],
    onChange: (next) => { setFeeds(next.feeds); setGroupId(next.groupId); },
    requestScope: feeds ? { feeds: true, ...(groupId && { feedGroupIds: [groupId] }) } : { feeds: false },
  };
  return (
    <CapabilitiesControl
      feedsProps={feedsProps}
      web={web}
      webAvailable={webAvailable}
      onWebChange={setWeb}
      tools={tools}
      toolsAvailable={toolsAvailable}
      toolsUnavailableReason={toolsUnavailableReason}
      onToolsChange={setTools}
      attachedFolderIds={attachedFolderIds}
      onAttachedFoldersChange={setAttachedFolderIds}
      enabledMcpIds={enabledMcpIds}
      onEnabledMcpChange={setEnabledMcpIds}
      approvalMode={approvalMode}
      onApprovalModeChange={setApprovalMode}
    />
  );
}

beforeEach(() => {
  vi.spyOn(toolsApi, "listFolders").mockResolvedValue([
    { id: "f1", alias: "Samples", rootPath: "/samples", createdAt: "2026-10-01T00:00:00Z" },
  ]);
  vi.spyOn(toolsApi, "listMcpServers").mockResolvedValue([
    { id: "m1", name: "Data MCP", enabled: true, transport: "http", pinnedSchemaDigest: null, lastCheckedAt: null, createdAt: "2026-10-01T00:00:00Z" },
    { id: "m2", name: "Disabled MCP", enabled: false, transport: "http", pinnedSchemaDigest: null, lastCheckedAt: null, createdAt: "2026-10-01T00:00:00Z" },
  ]);
});

afterEach(() => vi.restoreAllMocks());

describe("CapabilitiesControl & CapabilitiesPopover", () => {
  it("stays open across multi-toggle clicks, prefetches folders/MCP, updates summary, and uses Auto brake", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    await waitFor(() => expect(toolsApi.listFolders).toHaveBeenCalledOnce());

    const trigger = screen.getByRole("button", { name: /^Capabilities:/ });
    expect(trigger).toHaveAttribute("aria-haspopup", "dialog");
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(trigger).toHaveAttribute("data-capabilities-trigger", "true");
    // Baseline default-ON All feeds stays visually quiet (no .is-on fill).
    expect(trigger).not.toHaveClass("is-on");
    expect(screen.queryByRole("button", { name: /Auto-approve on/ })).toBeNull();

    await user.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    const dialog = screen.getByRole("dialog", { name: "Capabilities and permissions" });

    // Flip Web, pick Feed group, flip Tools, attach folder + MCP, switch to Auto — dialog stays open.
    await user.click(within(dialog).getByRole("switch", { name: "Web search" }));
    await user.selectOptions(within(dialog).getByRole("combobox", { name: "Feed group" }), "g1");
    await user.click(within(dialog).getByRole("switch", { name: "Tools & Python" }));
    expect(within(dialog).queryByText("Disabled MCP")).toBeNull();
    await user.click(within(dialog).getByRole("checkbox", { name: /Samples/ }));
    await user.click(within(dialog).getByRole("checkbox", { name: /Data MCP/ }));
    const perms = within(dialog).getByRole("radiogroup", { name: "Permissions" });
    await user.click(within(perms).getByRole("radio", { name: "Auto" }));

    expect(dialog).toBeVisible();
    expect(trigger).toHaveClass("is-on");
    expect(trigger).toHaveTextContent("Biology · Web · Tools (2)");

    // Pressing Escape closes popover and restores focus to trigger.
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(trigger).toHaveFocus();

    // Dedicated Auto brake pill switches back to Ask first in 1 click.
    const brake = screen.getByRole("button", { name: "Auto-approve on; click to switch to Ask first" });
    expect(brake).toHaveAttribute("aria-pressed", "true");
    await user.click(brake);
    expect(screen.queryByRole("button", { name: /Auto-approve on/ })).toBeNull();
  });

  it("shows disabled Web/Tools Settings links and clears stale grants when present", async () => {
    const user = userEvent.setup();
    const events: string[] = [];
    const listener = (event: Event) => events.push((event as CustomEvent<{ pane?: string }>).detail?.pane ?? "");
    window.addEventListener(OPEN_SETTINGS_EVENT, listener);
    try {
      const { rerender } = render(
        <Harness webAvailable={false} toolsAvailable={false} toolsUnavailableReason="Python missing." feedsAvailable={false} />,
      );
      await user.click(screen.getByRole("button", { name: /^Capabilities:/ }));
      const dialog = screen.getByRole("dialog", { name: "Capabilities and permissions" });
      expect(within(dialog).getByRole("switch", { name: "Web search" })).toBeDisabled();
      expect(within(dialog).getByRole("switch", { name: "Tools & Python" })).toBeDisabled();
      expect(within(dialog).getByText(/Python missing\./)).toBeVisible();

      await user.click(within(dialog).getByRole("button", { name: "Settings → Search" }));
      expect(events).toEqual(["search"]);
      expect(window.localStorage.getItem("gunther:settings-pane")).toBe("search");

      rerender(<Harness key="stale" webAvailable toolsAvailable initialFolders={["revoked-folder"]} />);
      await user.click(screen.getByRole("button", { name: /^Capabilities:/ }));
      const openDialog = screen.getByRole("dialog", { name: "Capabilities and permissions" });
      await user.click(within(openDialog).getByRole("switch", { name: "Tools & Python" }));
      const clear = await within(openDialog).findByRole("button", { name: "Clear tool access" });
      await user.click(clear);
      expect(within(openDialog).queryByRole("button", { name: "Clear tool access" })).toBeNull();
    } finally {
      window.removeEventListener(OPEN_SETTINGS_EVENT, listener);
    }
  });

  it("supports full keyboard open, traversal, arrow-key radio toggle, and exit back to trigger", async () => {
    const user = userEvent.setup();
    render(<Harness feedsAvailable={false} />);
    const trigger = screen.getByRole("button", { name: /^Capabilities:/ });
    await user.click(trigger);
    const dialog = screen.getByRole("dialog", { name: "Capabilities and permissions" });
    const webSwitch = within(dialog).getByRole("switch", { name: "Web search" });
    expect(webSwitch).toHaveFocus();

    // Shift+Tab from first tabbable element closes and restores focus to trigger.
    await user.tab({ shift: true });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(trigger).toHaveFocus();

    // Reopen, arrow-key toggle Permissions radiogroup, and exit via Tab from last element.
    await user.click(trigger);
    const reopened = screen.getByRole("dialog", { name: "Capabilities and permissions" });
    const askRadio = within(reopened).getByRole("radio", { name: "Ask first" });
    const autoRadio = within(reopened).getByRole("radio", { name: "Auto" });
    askRadio.focus();
    await user.keyboard("{ArrowRight}");
    expect(autoRadio).toHaveFocus();
    expect(autoRadio).toHaveAttribute("aria-checked", "true");
    await user.keyboard("{ArrowLeft}");
    expect(askRadio).toHaveFocus();
    expect(askRadio).toHaveAttribute("aria-checked", "true");
    autoRadio.focus();
    await user.tab();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(trigger).toHaveFocus();
  });

  it("keeps the Auto brake in memory across composers and remounts when localStorage.setItem throws", async () => {
    const user = userEvent.setup();
    window.localStorage.setItem(APPROVAL_MODE_KEY, "auto");
    function ModeProbe({ label }: { label: string }) {
      const [mode, setMode] = useApprovalMode();
      return (
        <div>
          <span data-testid={label}>{mode}</span>
          {label === "a" && <button type="button" onClick={() => setMode("ask")}>Brake</button>}
        </div>
      );
    }
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("QuotaExceededError");
    });
    try {
      const view = render(<><ModeProbe label="a" /><ModeProbe label="b" /></>);
      expect(screen.getByTestId("a")).toHaveTextContent("auto");
      expect(screen.getByTestId("b")).toHaveTextContent("auto");
      await user.click(screen.getByRole("button", { name: "Brake" }));
      expect(screen.getByTestId("a")).toHaveTextContent("ask");
      expect(screen.getByTestId("b")).toHaveTextContent("ask");
      expect(readApprovalMode()).toBe("ask");

      // Unrelated storage events must not clobber the in-memory brake.
      window.dispatchEvent(new StorageEvent("storage", { key: "unrelated-key" }));
      expect(screen.getByTestId("a")).toHaveTextContent("ask");

      // Remounting still reflects "ask" even though storage remained "auto".
      view.unmount();
      render(<ModeProbe label="remount" />);
      expect(screen.getByTestId("remount")).toHaveTextContent("ask");
    } finally {
      setItem.mockRestore();
      window.localStorage.removeItem(APPROVAL_MODE_KEY);
      window.dispatchEvent(new StorageEvent("storage", { key: APPROVAL_MODE_KEY }));
    }
  });
});
