import { getCurrentWindow } from "@tauri-apps/api/window";
import { useId, useLayoutEffect, type MouseEvent as ReactMouseEvent, type ReactNode } from "react";
import { ChevronRight, Home, Inbox, Library, Moon, PanelLeft, PanelLeftClose, PanelLeftOpen, Plus, Rss, Search, Settings, Sun, Trash2, UserRound } from "lucide-react";
import type { KnowledgeBase } from "../atlas";
import { BrandMark } from "../design/BrandMark";
import { LibraryGlyph } from "../design/LibraryGlyph";
import type { ItemOrigin } from "../items/itemRef";
import { comboKeys, formatCombo } from "../shortcuts/shortcuts";

export type AtlasView = ItemOrigin | "feeds" | "item";

interface BreadcrumbSegment {
  label: string;
  onClick?: () => void;
}

interface AtlasTitlebarProps {
  path: BreadcrumbSegment[];
  theme: "light" | "dark";
  /** The status spot at the right of the bar (the activity pill). */
  status?: ReactNode;
  showSearch?: boolean;
  /** The current library's views, alongside its breadcrumb. */
  navigation?: ReactNode;
  sidebarCollapsed?: boolean;
  onSidebar?: () => void;
  onHome: () => void;
  onSearch: () => void;
  onCapture: () => void;
  onTheme: () => void;
}

export function AtlasTitlebar({ path, theme, status = null, navigation = null, showSearch = true, sidebarCollapsed = false, onSidebar, onHome, onSearch, onCapture, onTheme }: AtlasTitlebarProps) {
  const inLibrary = navigation !== null;
  const searchLabel = `Search ${formatCombo("mod+k")}`;
  useLayoutEffect(() => {
    // Portalled pickers and dialogs also need the titlebar's actual height.
    document.documentElement.dataset.libraryWorkspace = String(inLibrary);
    return () => { delete document.documentElement.dataset.libraryWorkspace; };
  }, [inLibrary]);
  const startWindowDrag = (event: ReactMouseEvent<HTMLElement>) => {
    if (event.button !== 0 || !("__TAURI_INTERNALS__" in window)) return;
    const target = event.target as HTMLElement;
    if (target.closest("button, a, input, select, textarea, [data-no-drag]")) return;
    event.preventDefault();
    void getCurrentWindow().startDragging();
  };

  return (
    <header className={`gx-titlebar${inLibrary ? " has-library-navigation" : ""}${onSidebar ? " has-sidebar-toggle" : ""}`} data-tauri-drag-region onMouseDown={startWindowDrag}>
      <div className="gx-titlebar-lead" data-tauri-drag-region>
        <span className="gx-traffic-space" data-tauri-drag-region />
        {onSidebar && <button type="button" className="gx-icon-button" aria-label={sidebarCollapsed ? "Expand Gunther sidebar" : "Collapse Gunther sidebar"} aria-expanded={!sidebarCollapsed} onClick={onSidebar} data-no-drag>{sidebarCollapsed ? <PanelLeftOpen size={17} /> : <PanelLeftClose size={17} />}</button>}
        <button type="button" className="gx-wordmark" onClick={onHome} aria-label="Gunther home" data-no-drag>
          <BrandMark size={20} />
          <span>Gunther</span>
        </button>
      </div>
      <nav className="gx-breadcrumb" aria-label="Location" data-tauri-drag-region>
        {path.map((segment, index) => (
          <span className="gx-crumb" key={`${segment.label}-${index}`} data-tauri-drag-region>
            {index > 0 && <ChevronRight size={13} className="gx-crumb-separator" aria-hidden="true" />}
            {segment.onClick
              ? <button type="button" onClick={segment.onClick} data-no-drag>{segment.label}</button>
              : <span aria-current={index === path.length - 1 ? "page" : undefined} data-tauri-drag-region>{segment.label}</span>}
          </span>
        ))}
      </nav>
      {navigation}
      <div className="gx-titlebar-fill" data-tauri-drag-region />
      {showSearch && (
        <button type="button" className="gx-search-trigger" onClick={onSearch} aria-label={searchLabel} title={searchLabel} data-no-drag>
          <Search size={14} />
          <span className="gx-search-label">Search</span>
          <span className="gx-combo" aria-hidden="true">{comboKeys("mod+k").map((key) => <kbd key={key}>{key}</kbd>)}</span>
        </button>
      )}
      {status}
      <button type="button" className="gx-icon-button" onClick={onTheme} aria-label="Toggle theme" title={theme === "light" ? "Dark appearance" : "Light appearance"} data-no-drag>
        <span className="gx-theme-icon" key={theme}>{theme === "light" ? <Moon size={15} /> : <Sun size={15} />}</span>
      </button>
      <button type="button" className="gx-btn gx-btn-primary gx-btn-sm gx-capture-button" onClick={onCapture} aria-label="Capture" title="Capture" data-no-drag>
        <Plus size={14} className="gx-capture-plus" /><span>Capture</span>
      </button>
    </header>
  );
}

interface AtlasRailProps {
  active: AtlasView;
  inboxCount: number;
  feedsUnread?: number;
  bases?: KnowledgeBase[];
  basesReady?: boolean;
  activeBaseId?: string | null;
  profileName?: string;
  onNavigate: (view: AtlasView) => void;
  onOpenBase?: (id: string) => void;
  onCreateBase?: () => void;
  onSidebarAuto?: () => void;
  sidebarAutomatic?: boolean;
}

const MAX_SIDEBAR_LIBRARIES = 7;
const FEEDS_NOTICE = "New items in Feeds";

const initialsOf = (name: string) => name.trim().split(/\s+/).slice(0, 2).map((part) => part[0] ?? "").join("").toUpperCase() || "G";

export function AtlasRail({ active, inboxCount, feedsUnread = 0, bases = [], basesReady = true, activeBaseId = null, profileName = "", onNavigate, onOpenBase, onCreateBase, onSidebarAuto, sidebarAutomatic }: AtlasRailProps) {
  const unreadId = useId();
  const item = (view: AtlasView, label: string, icon: ReactNode, trailing?: ReactNode, isActive = active === view, describedBy?: string) => (
    <button
      type="button"
      className={`gx-nav-item ${isActive ? "is-active" : ""}`}
      onClick={() => onNavigate(view)}
      aria-label={label}
      aria-describedby={describedBy}
      aria-current={isActive ? "page" : undefined}
      title={label}
    >
      <span className="gx-nav-icon">{icon}</span>
      <span className="gx-nav-label">{label}</span>
      {trailing}
    </button>
  );
  const visibleBases = bases.slice(0, MAX_SIDEBAR_LIBRARIES);
  const displayName = profileName.trim() || "Your workspace";
  const waiting = inboxCount > 0 && (
    <i className="gx-nav-count" title={`${inboxCount} waiting`}>
      <span id="gx-inbox-count">{inboxCount}</span>
      {inboxCount > 99 && <span aria-hidden="true">99+</span>}
    </i>
  );
  const feedsNotice = feedsUnread > 0 && (
    <i className="gx-nav-dot"><span className="gx-sr-only" id={unreadId}>{FEEDS_NOTICE}</span></i>
  );

  return (
    <aside className="gx-sidebar" aria-label="Primary navigation">
      <nav className="gx-nav" aria-label="Main">
        {item("home", "Home", <Home size={18} />)}
        {item("library", "Libraries", <Library size={18} />)}
        {item("inbox", "Inbox", <Inbox size={18} />, waiting, active === "inbox", waiting ? "gx-inbox-count" : undefined)}
        {item("feeds", "Feeds", <Rss size={18} />, feedsNotice, active === "feeds", feedsNotice ? unreadId : undefined)}
      </nav>

      {onOpenBase && (
        <section className="gx-sidebar-section" aria-label="Your libraries">
          <header>
            <span>Libraries</span>
            <span className="gx-sidebar-section-actions">
              {onCreateBase && <button type="button" onClick={onCreateBase} aria-label="New library" title="New library"><Plus size={13} /></button>}
              <button type="button" onClick={() => onNavigate("library")} aria-label="Show all libraries" title="Show all libraries"><ChevronRight size={13} /></button>
            </span>
          </header>
          <div className="gx-sidebar-libraries">
            {visibleBases.map((base) => (
              <button
                type="button"
                key={base.id}
                className={`gx-sidebar-library ${active === "base" && activeBaseId === base.id ? "is-active" : ""}`}
                onClick={() => onOpenBase(base.id)}
                aria-label={base.title}
                aria-current={active === "base" && activeBaseId === base.id ? "page" : undefined}
                title={base.title}
              >
                <LibraryGlyph base={base} size="sm" />
                <span>{base.title}</span>
              </button>
            ))}
            {!basesReady && [0, 1, 2].map((index) => <span className="gx-sidebar-skeleton" key={index} aria-hidden="true"><i /><b /></span>)}
            {basesReady && bases.length === 0 && <p className="gx-sidebar-empty">Libraries you create appear here.</p>}
            {bases.length > MAX_SIDEBAR_LIBRARIES && (
              <button type="button" className="gx-sidebar-more" onClick={() => onNavigate("library")}>
                {bases.length - MAX_SIDEBAR_LIBRARIES} more
              </button>
            )}
          </div>
        </section>
      )}

      <div className="gx-sidebar-spacer" />
      <nav className="gx-nav gx-nav-footer" aria-label="Workspace">
        {item("trash", "Trash", <Trash2 size={17} />)}
        {item("settings", "Settings", <Settings size={17} />)}
        <button
          type="button"
          className={`gx-nav-item gx-account ${active === "account" ? "is-active" : ""}`}
          onClick={() => onNavigate("account")}
          aria-current={active === "account" ? "page" : undefined}
          aria-label="Account"
          title="Account"
        >
          <span className="gx-avatar" aria-hidden="true">{profileName.trim() ? initialsOf(profileName) : <UserRound size={15} />}</span>
          <span className="gx-nav-label">{displayName}</span>
        </button>
      </nav>
      {onSidebarAuto && sidebarAutomatic === false && (
        <button type="button" className="gx-sidebar-auto" aria-label="Reset to automatic" title="Reset to automatic" onClick={onSidebarAuto}>
          <PanelLeft size={14} /><span>Reset to automatic</span>
        </button>
      )}
    </aside>
  );
}

export function AtlasPage({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <div className={`atlas-page gx-page ${className}`}>{children}</div>;
}
