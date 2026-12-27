import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { afterEach, describe, expect, it, vi } from "vitest";
import { makeBase } from "../test/fixtures";
import { AtlasRail, AtlasTitlebar } from "./AtlasChrome";
import { LibraryActions } from "./LibraryActions";
import { useSidebarLayout } from "./useSidebarLayout";

vi.mock("@tauri-apps/api/window", () => ({ getCurrentWindow: vi.fn() }));

function setup() {
  const onEdit = vi.fn();
  const onExport = vi.fn();
  render(<AtlasTitlebar path={[{ label: "Libraries", onClick: vi.fn() }, { label: "Test library" }]} theme="light" onHome={vi.fn()} onSearch={vi.fn()} onCapture={vi.fn()} onTheme={vi.fn()} navigation={<LibraryActions onEdit={onEdit} onExport={onExport} />} />);
  return { onEdit, onExport };
}

afterEach(() => {
  delete (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__;
  window.localStorage.removeItem("gunther:sidebar-layout");
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("library titlebar", () => {
  it("keeps library operations accessible", async () => {
    const user = userEvent.setup();
    const { onEdit, onExport } = setup();
    await user.click(screen.getByRole("button", { name: "Library actions" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit library details" }));
    expect(onEdit).toHaveBeenCalledOnce();
    await user.click(screen.getByRole("button", { name: "Library actions" }));
    await user.click(screen.getByRole("menuitem", { name: "Export library" }));
    expect(onExport).toHaveBeenCalledOnce();
    expect(screen.getByRole("button", { name: "Capture" })).toBeVisible();
  });

  it.each([
    { platform: "MacIntel", shortcut: "⌘K", keys: ["⌘", "K"] },
    { platform: "Win32", shortcut: "Ctrl+K", keys: ["Ctrl", "K"] },
  ])("shows the search shortcut on $platform", ({ platform, shortcut, keys }) => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue(platform);
    setup();
    const label = `Search ${shortcut}`;
    const search = screen.getByRole("button", { name: label });
    expect(search).toHaveAttribute("title", label);
    expect(Array.from(search.querySelectorAll("kbd"), (key) => key.textContent)).toEqual(keys);
  });

  it("allows native window dragging while excluding the library controls", () => {
    const drag = vi.fn().mockResolvedValue(undefined);
    vi.mocked(getCurrentWindow).mockReturnValue({ startDragging: drag } as unknown as ReturnType<typeof getCurrentWindow>);
    (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__ = {};
    setup();
    fireEvent.mouseDown(screen.getByRole("button", { name: "Library actions" }), { button: 0 });
    expect(drag).not.toHaveBeenCalled();
    fireEvent.mouseDown(screen.getByText("Test library"), { button: 0 });
    expect(drag).toHaveBeenCalledOnce();
  });
});

it("makes the sidebar toggle available without allowing native window dragging", async () => {
  const toggle = vi.fn(); const drag = vi.fn().mockResolvedValue(undefined);
  vi.mocked(getCurrentWindow).mockReturnValue({ startDragging: drag } as unknown as ReturnType<typeof getCurrentWindow>);
  (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__ = {};
  render(<AtlasTitlebar path={[{ label: "Library" }]} theme="light" sidebarCollapsed onSidebar={toggle} onHome={vi.fn()} onSearch={vi.fn()} onCapture={vi.fn()} onTheme={vi.fn()} />);
  const button = screen.getByRole("button", { name: "Expand Gunther sidebar" });
  expect(button).toHaveAttribute("aria-expanded", "false");
  fireEvent.mouseDown(button, { button: 0 }); await userEvent.click(button); expect(toggle).toHaveBeenCalledOnce(); expect(drag).not.toHaveBeenCalled();
});

function SidebarChrome() {
  const sidebar = useSidebarLayout(false);
  return <div className={`atlas-app-shell has-adaptive-sidebar ${sidebar.collapsed ? "is-sidebar-collapsed" : "is-sidebar-expanded"}`}>
    <AtlasTitlebar path={[{ label: "Home" }]} theme="light" sidebarCollapsed={sidebar.collapsed} onSidebar={sidebar.toggle} onHome={vi.fn()} onSearch={vi.fn()} onCapture={vi.fn()} onTheme={vi.fn()} />
    <AtlasRail active="home" inboxCount={0} feedsUnread={2} bases={[makeBase({ title: "Test library" })]} onNavigate={vi.fn()} onOpenBase={vi.fn()} onSidebarAuto={sidebar.reset} sidebarAutomatic={sidebar.automatic} />
  </div>;
}

describe("sidebar layout", () => {
  const resetName = "Reset to automatic";

  it("opens Feeds as the fourth destination and keeps its unread signal separate from Inbox", async () => {
    const onNavigate = vi.fn();
    const { rerender } = render(<AtlasRail active="home" inboxCount={3} onNavigate={onNavigate} />);
    const nav = within(screen.getByRole("navigation", { name: "Main" }));
    const feeds = nav.getByRole("button", { name: "Feeds" });
    expect(nav.getAllByRole("button").map((button) => button.getAttribute("aria-label")))
      .toEqual(["Home", "Libraries", "Inbox", "Feeds"]);
    expect(feeds).not.toHaveAttribute("aria-describedby");
    await userEvent.click(feeds);
    expect(onNavigate).toHaveBeenCalledWith("feeds");

    rerender(<AtlasRail active="feeds" inboxCount={3} feedsUnread={158} onNavigate={onNavigate} />);
    expect(feeds).toHaveAttribute("aria-current", "page");
    expect(feeds).toHaveAccessibleDescription("New items in Feeds");
    const dot = feeds.lastElementChild;
    const description = within(feeds).getByText("New items in Feeds");
    expect(description).toHaveClass("gx-sr-only");
    expect(feeds).toHaveAttribute("aria-describedby", description.id);
    expect(within(feeds).queryByRole("img")).toBeNull();
    expect(feeds.querySelector(".gx-nav-icon .gx-nav-dot")).toBeNull();
    expect(dot).toHaveClass("gx-nav-dot");
    expect(dot).not.toHaveAttribute("style");
    expect(feeds.querySelector(".gx-nav-count")).toBeNull();
    expect(feeds).not.toHaveTextContent("158");
    expect(nav.getByRole("button", { name: "Inbox" })).toHaveAccessibleDescription("3");

    rerender(<AtlasRail active="feeds" inboxCount={3} feedsUnread={0} onNavigate={onNavigate} />);
    expect(feeds).not.toHaveAttribute("aria-describedby");
    expect(dot).not.toBeInTheDocument();
  });

  it("keeps the exact Inbox count accessible when the rail abbreviates it", () => {
    const { rerender } = render(<AtlasRail active="home" inboxCount={1234} onNavigate={vi.fn()} />);
    const inbox = screen.getByRole("button", { name: "Inbox" });
    expect(inbox).toHaveAccessibleDescription("1234");
    expect(within(inbox).getByText("99+")).toHaveAttribute("aria-hidden", "true");

    rerender(<AtlasRail active="inbox" inboxCount={0} onNavigate={vi.fn()} />);
    expect(inbox).not.toHaveAttribute("aria-describedby");
    expect(inbox).toHaveAttribute("aria-current", "page");
  });

  it.each([720, 900, 1080])("can pin and reset the compact sidebar at %i px", async (width) => {
    vi.stubGlobal("innerWidth", width);
    const user = userEvent.setup();
    render(<SidebarChrome />);
    expect(screen.queryByRole("button", { name: resetName })).not.toBeInTheDocument();
    const feeds = screen.getByRole("button", { name: "Feeds" });
    expect(feeds).toHaveAccessibleDescription("New items in Feeds");
    expect(feeds.lastElementChild).toHaveClass("gx-nav-dot");

    await user.click(screen.getByRole("button", { name: "Expand Gunther sidebar" }));
    expect(screen.getByRole("button", { name: "Collapse Gunther sidebar" })).toHaveAttribute("aria-expanded", "true");
    const rail = screen.getByRole("complementary", { name: "Primary navigation" });
    expect(rail.closest(".has-adaptive-sidebar")).toHaveClass("is-sidebar-expanded");
    expect(feeds).toHaveAccessibleDescription("New items in Feeds");
    expect(feeds.lastElementChild).toHaveClass("gx-nav-dot");
    expect(within(rail).getByRole("button", { name: "Test library" })).toBeVisible();

    await user.click(screen.getByRole("button", { name: resetName }));
    expect(screen.getByRole("button", { name: "Expand Gunther sidebar" })).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("button", { name: resetName })).not.toBeInTheDocument();
  });

  it("keeps a manual collapse at wide widths after resize and remount", async () => {
    vi.stubGlobal("innerWidth", 1440);
    const user = userEvent.setup();
    const firstMount = render(<SidebarChrome />);
    expect(screen.queryByRole("button", { name: resetName })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Collapse Gunther sidebar" }));

    vi.stubGlobal("innerWidth", 900);
    fireEvent(window, new Event("resize"));
    vi.stubGlobal("innerWidth", 1440);
    fireEvent(window, new Event("resize"));
    expect(screen.getByRole("button", { name: "Expand Gunther sidebar" })).toHaveAttribute("aria-expanded", "false");

    firstMount.unmount();
    render(<SidebarChrome />);
    expect(screen.getByRole("button", { name: "Expand Gunther sidebar" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: resetName }));
    expect(screen.getByRole("button", { name: "Collapse Gunther sidebar" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.queryByRole("button", { name: resetName })).not.toBeInTheDocument();
  });
});
