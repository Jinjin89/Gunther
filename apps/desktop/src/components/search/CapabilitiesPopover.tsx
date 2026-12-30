import type { ApprovalMode, AuthorizedFolderOut, McpServerOut } from "@gunther/contracts";
import { ChevronDown, FolderOpen, Globe2, Plug, Rss, SlidersHorizontal, Wrench, X, Zap } from "lucide-react";
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type CSSProperties, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { useEscape } from "../../shortcuts/shortcuts";
import { toolsApi } from "../../toolsApi";
import { openSettings } from "../SettingsLayout";
import type { FeedsProps } from "./FeedsToggle";

export interface ToolsControlProps {
  tools?: boolean;
  toolsAvailable?: boolean;
  toolsUnavailableReason?: string | null;
  onToolsChange?: (tools: boolean) => void;
  attachedFolderIds?: string[];
  onAttachedFoldersChange?: (ids: string[]) => void;
  enabledMcpIds?: string[];
  onEnabledMcpChange?: (ids: string[]) => void;
}

export interface CapabilitiesControlProps extends ToolsControlProps {
  feedsProps?: FeedsProps | undefined;
  web: boolean;
  webAvailable?: boolean;
  onWebChange: (web: boolean) => void;
  approvalMode: ApprovalMode;
  onApprovalModeChange: (mode: ApprovalMode) => void;
  disabled?: boolean | undefined;
  placement?: "up" | "down" | undefined;
}

function toggleId(ids: string[], id: string): string[] {
  return ids.includes(id) ? ids.filter((current) => current !== id) : [...ids, id];
}

const POPOVER_MARGIN = 8;
const POPOVER_GAP = 6;
const POPOVER_DEFAULT_WIDTH = 312;
const TABBABLE_SELECTOR = "a[href], button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex=\"-1\"])";

function getTabbable(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(TABBABLE_SELECTOR)).filter((el) => el.tabIndex >= 0);
}

export function CapabilitiesControl({
  feedsProps,
  web,
  webAvailable = true,
  onWebChange,
  tools = false,
  toolsAvailable = false,
  toolsUnavailableReason = null,
  onToolsChange,
  attachedFolderIds = [],
  onAttachedFoldersChange,
  enabledMcpIds = [],
  onEnabledMcpChange,
  approvalMode,
  onApprovalModeChange,
  disabled = false,
  placement = "down",
}: CapabilitiesControlProps) {
  const [open, setOpen] = useState(false);
  const [folders, setFolders] = useState<AuthorizedFolderOut[]>([]);
  const [servers, setServers] = useState<McpServerOut[]>([]);
  const [coords, setCoords] = useState<CSSProperties | null>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const askRadioRef = useRef<HTMLButtonElement>(null);
  const autoRadioRef = useRef<HTMLButtonElement>(null);
  const dialogId = useId();
  const webId = useId();
  const feedsId = useId();
  const toolsId = useId();
  const permissionsId = useId();

  // Prefetch authorized folders and enabled MCP servers when Tools are available so opening never jumps layout.
  useEffect(() => {
    if (!toolsAvailable) {
      setFolders([]);
      setServers([]);
      return;
    }
    let current = true;
    void toolsApi.listFolders().then((items) => { if (current) setFolders(items); }).catch(() => {
      if (current) setFolders([]);
    });
    void toolsApi.listMcpServers().then((items) => { if (current) setServers(items.filter((item) => item.enabled)); }).catch(() => {
      if (current) setServers([]);
    });
    return () => { current = false; };
  }, [toolsAvailable, tools]);

  const close = useCallback((restoreFocus = false) => {
    setOpen(false);
    if (restoreFocus) triggerRef.current?.focus({ preventScroll: true });
  }, []);

  useLayoutEffect(() => {
    if (disabled && open) setOpen(false);
  }, [disabled, open]);

  useLayoutEffect(() => {
    if (!open) return;
    const dialog = dialogRef.current;
    if (!dialog) return;
    const first = dialog.querySelector<HTMLElement>("input:not(:disabled), select:not(:disabled), button:not(:disabled)");
    (first ?? dialog).focus({ preventScroll: true });
  }, [open]);

  const onDialogKeyDown = useCallback((event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "Tab") return;
    const dialog = dialogRef.current;
    if (!dialog) return;
    const items = getTabbable(dialog);
    if (items.length === 0) {
      event.preventDefault();
      close(true);
      return;
    }
    const first = items[0]!;
    const last = items[items.length - 1]!;
    const active = document.activeElement;
    if (event.shiftKey && (active === first || active === dialog)) {
      event.preventDefault();
      close(true);
    } else if (!event.shiftKey && active === last) {
      event.preventDefault();
      close(true);
    }
  }, [close]);

  const onPermissionsKeyDown = useCallback((event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (disabled) return;
    if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return;
    event.preventDefault();
    const next: ApprovalMode = approvalMode === "ask" ? "auto" : "ask";
    onApprovalModeChange(next);
    (next === "auto" ? autoRadioRef.current : askRadioRef.current)?.focus({ preventScroll: true });
  }, [approvalMode, disabled, onApprovalModeChange]);

  useEscape(() => close(true), open);

  // Close when clicking outside or tabbing past the dialog bounds.
  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (!target) return;
      if (triggerRef.current?.contains(target) || dialogRef.current?.contains(target)) return;
      close(false);
    };
    const onFocusIn = (event: FocusEvent) => {
      const target = event.target as Node | null;
      if (!target) return;
      if (triggerRef.current?.contains(target) || dialogRef.current?.contains(target)) return;
      close(false);
    };
    document.addEventListener("pointerdown", onPointerDown, true);
    document.addEventListener("focusin", onFocusIn);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      document.removeEventListener("focusin", onFocusIn);
    };
  }, [open, close]);

  const positionPopover = useCallback(() => {
    const trigger = triggerRef.current;
    if (!trigger) return;
    const rect = trigger.getBoundingClientRect();
    const width = Math.min(POPOVER_DEFAULT_WIDTH, window.innerWidth - POPOVER_MARGIN * 2);
    const dialogHeight = dialogRef.current?.offsetHeight ?? 280;
    const spaceAbove = rect.top - POPOVER_MARGIN - POPOVER_GAP;
    const spaceBelow = window.innerHeight - rect.bottom - POPOVER_MARGIN - POPOVER_GAP;
    const placeAbove = placement === "up"
      ? spaceAbove >= dialogHeight || spaceAbove >= spaceBelow
      : spaceBelow < dialogHeight && spaceAbove > spaceBelow;
    const left = Math.max(POPOVER_MARGIN, Math.min(rect.left, window.innerWidth - width - POPOVER_MARGIN));
    const maxHeight = Math.max(0, placeAbove ? spaceAbove : spaceBelow);
    const transformOrigin = placeAbove ? "bottom left" : "top left";
    setCoords(placeAbove
      ? { position: "fixed", left, bottom: Math.max(POPOVER_MARGIN, window.innerHeight - rect.top + POPOVER_GAP), width, maxHeight, transformOrigin }
      : { position: "fixed", left, top: Math.max(POPOVER_MARGIN, rect.bottom + POPOVER_GAP), width, maxHeight, transformOrigin });
  }, [placement]);

  useLayoutEffect(() => {
    if (!open) return;
    positionPopover();
    const onViewport = () => positionPopover();
    window.addEventListener("resize", onViewport);
    window.addEventListener("scroll", onViewport, true);
    const observer = typeof ResizeObserver === "undefined" || !dialogRef.current
      ? null
      : new ResizeObserver(positionPopover);
    if (dialogRef.current) observer?.observe(dialogRef.current);
    return () => {
      window.removeEventListener("resize", onViewport);
      window.removeEventListener("scroll", onViewport, true);
      observer?.disconnect();
    };
  }, [open, positionPopover, tools, feedsProps?.feeds, feedsProps?.groups.length]);

  const webActive = web && webAvailable;
  const feedsAvailable = Boolean(feedsProps?.available);
  const feedsOn = Boolean(feedsAvailable && feedsProps?.feeds);
  const activeGroup = feedsOn ? feedsProps?.groups.find((group) => group.id === feedsProps.groupId) ?? null : null;
  const toolsActive = Boolean(tools && toolsAvailable);
  const grantCount = attachedFolderIds.length + enabledMcpIds.length;
  const hasStaleGrants = grantCount > 0 && (
    attachedFolderIds.some((id) => !folders.some((item) => item.id === id))
    || enabledMcpIds.some((id) => !servers.some((item) => item.id === id))
  );

  // Explicit opt-ins highlight the trigger pill; default-ON "All feeds" stays visually quiet.
  const hasExplicitActive = Boolean(activeGroup || webActive || toolsActive);

  const wideLabel = !hasExplicitActive
    ? (feedsOn ? "Feeds · Web & tools" : "Web & tools")
    : [
      activeGroup ? activeGroup.name : feedsOn ? "Feeds" : null,
      webActive ? "Web" : null,
      toolsActive ? (grantCount > 0 ? `Tools (${grantCount})` : "Tools") : null,
    ].filter(Boolean).join(" · ");

  const ariaSummary = [
    feedsOn ? (activeGroup ? `Feeds (${activeGroup.name})` : "Feeds") : null,
    webActive ? "Web search" : null,
    toolsActive ? (grantCount > 0 ? `Tools (${grantCount} grants)` : "Tools") : null,
  ].filter(Boolean).join(", ");
  const triggerAriaLabel = ariaSummary ? `Capabilities: ${ariaSummary}` : "Capabilities: Web & tools";

  return (
    <span className="gx-cap-group">
      <button
        ref={triggerRef}
        type="button"
        className={`gx-tool gx-choice-trigger gx-cap-trigger${hasExplicitActive ? " is-on" : ""}${open ? " is-open" : ""}`}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls={open ? dialogId : undefined}
        aria-label={triggerAriaLabel}
        title={triggerAriaLabel}
        data-capabilities-trigger="true"
        disabled={disabled}
        onMouseDown={(event) => event.preventDefault()}
        onClick={() => setOpen((current) => !current)}
      >
        <SlidersHorizontal size={14} aria-hidden="true" />
        <span className="gx-cap-label-wide">{wideLabel}</span>
        <span className="gx-cap-label-compact" aria-hidden="true">
          {!hasExplicitActive ? (feedsOn ? "Feeds" : "Web & tools") : (
            <span className="gx-cap-glyphs">
              {feedsOn && <Rss size={12} />}
              {webActive && <Globe2 size={12} />}
              {toolsActive && <span className="gx-cap-tool-glyph"><Wrench size={12} />{grantCount > 0 ? grantCount : null}</span>}
            </span>
          )}
        </span>
        <ChevronDown size={11} className="gx-choice-chevron" aria-hidden="true" />
      </button>

      {approvalMode === "auto" && (
        <button
          type="button"
          className="gx-auto-pill"
          aria-pressed="true"
          aria-label="Auto-approve on; click to switch to Ask first"
          title="Auto-approve is on — click to switch back to Ask first"
          disabled={disabled}
          onClick={() => onApprovalModeChange("ask")}
        >
          <Zap size={12} aria-hidden="true" />
          <span>Auto</span>
        </button>
      )}

      {open && createPortal(
        <div
          ref={dialogRef}
          id={dialogId}
          className="gx-cap-popover"
          role="dialog"
          aria-label="Capabilities and permissions"
          tabIndex={-1}
          style={coords ?? undefined}
          onKeyDown={onDialogKeyDown}
          onMouseDown={(event) => event.stopPropagation()}
        >
          <div className="gx-cap-section">
            <div className="gx-cap-row">
              <div className="gx-cap-row-main">
                <label className="gx-cap-row-label" htmlFor={webId}>
                  <Globe2 size={15} aria-hidden="true" />
                  <span>Web search</span>
                </label>
                {webAvailable ? (
                  <p className="gx-cap-caption">Public web search &amp; page fetch · queries leave workspace</p>
                ) : (
                  <p className="gx-cap-caption">
                    Set up in{" "}
                    <button type="button" className="gx-cap-settings-link" onClick={() => { close(false); openSettings("search"); }}>
                      Settings → Search
                    </button>
                  </p>
                )}
              </div>
              <input
                id={webId}
                type="checkbox"
                role="switch"
                className="gx-cap-switch"
                aria-label="Web search"
                checked={webActive}
                disabled={disabled || !webAvailable}
                onChange={(event) => onWebChange(event.target.checked)}
              />
            </div>

            {feedsAvailable && feedsProps && (
              <div className="gx-cap-row">
                <div className="gx-cap-row-main">
                  <label className="gx-cap-row-label" htmlFor={feedsId}>
                    <Rss size={15} aria-hidden="true" />
                    <span>Feeds</span>
                  </label>
                  <p className="gx-cap-caption">Local subscribed feeds · offline</p>
                  {feedsOn && feedsProps.groups.length > 0 && (
                    <select
                      className="gx-cap-select"
                      aria-label="Feed group"
                      value={feedsProps.groupId ?? ""}
                      disabled={disabled}
                      onChange={(event) => feedsProps.onChange({ feeds: true, groupId: event.target.value || null })}
                    >
                      <option value="">All feeds</option>
                      {feedsProps.groups.map((group) => (
                        <option key={group.id} value={group.id}>{group.name}</option>
                      ))}
                    </select>
                  )}
                </div>
                <input
                  id={feedsId}
                  type="checkbox"
                  role="switch"
                  className="gx-cap-switch"
                  aria-label="Feeds"
                  checked={feedsOn}
                  disabled={disabled}
                  onChange={(event) => feedsProps.onChange({
                    feeds: event.target.checked,
                    groupId: event.target.checked ? feedsProps.groupId : null,
                  })}
                />
              </div>
            )}

            <div className="gx-cap-row">
              <div className="gx-cap-row-main">
                <label className="gx-cap-row-label" htmlFor={toolsId}>
                  <Wrench size={15} aria-hidden="true" />
                  <span>Tools &amp; Python</span>
                </label>
                {toolsAvailable ? (
                  <p className="gx-cap-caption">Offline Python sandbox, files &amp; library actions</p>
                ) : (
                  <p className="gx-cap-caption">
                    {toolsUnavailableReason || "Tools are unavailable."}{" "}
                    <button type="button" className="gx-cap-settings-link" onClick={() => { close(false); openSettings("tools"); }}>
                      Settings → Tools
                    </button>
                  </p>
                )}
                {toolsActive && (folders.length > 0 || servers.length > 0 || hasStaleGrants) && (
                  <div className="gx-cap-grants">
                    {folders.map(({ id, alias }) => {
                      const checked = attachedFolderIds.includes(id);
                      return (
                        <label key={id} className="gx-cap-grant-row">
                          <input
                            type="checkbox"
                            checked={checked}
                            disabled={disabled}
                            onChange={() => onAttachedFoldersChange?.(toggleId(attachedFolderIds, id))}
                          />
                          <FolderOpen size={13} aria-hidden="true" />
                          <span>{alias}</span>
                        </label>
                      );
                    })}
                    {servers.map(({ id, name }) => {
                      const checked = enabledMcpIds.includes(id);
                      return (
                        <label key={id} className="gx-cap-grant-row">
                          <input
                            type="checkbox"
                            checked={checked}
                            disabled={disabled}
                            onChange={() => onEnabledMcpChange?.(toggleId(enabledMcpIds, id))}
                          />
                          <Plug size={13} aria-hidden="true" />
                          <span>{name}</span>
                        </label>
                      );
                    })}
                    {hasStaleGrants && (
                      <button
                        type="button"
                        className="gx-cap-clear-grants"
                        disabled={disabled}
                        onClick={() => {
                          onAttachedFoldersChange?.([]);
                          onEnabledMcpChange?.([]);
                        }}
                      >
                        <X size={12} aria-hidden="true" />
                        <span>Clear tool access</span>
                      </button>
                    )}
                  </div>
                )}
              </div>
              <input
                id={toolsId}
                type="checkbox"
                role="switch"
                className="gx-cap-switch"
                aria-label="Tools & Python"
                checked={toolsActive}
                disabled={disabled || !toolsAvailable}
                onChange={(event) => onToolsChange?.(event.target.checked)}
              />
            </div>
          </div>

          <div className="gx-cap-divider" />

          <div className="gx-cap-section">
            <div className="gx-cap-heading" id={permissionsId}>Permissions</div>
            <div className="gx-tabs gx-cap-permissions" role="radiogroup" aria-label="Permissions" onKeyDown={onPermissionsKeyDown}>
              <button
                ref={askRadioRef}
                type="button"
                role="radio"
                className={approvalMode === "ask" ? "is-active" : ""}
                aria-checked={approvalMode === "ask"}
                disabled={disabled}
                onClick={() => onApprovalModeChange("ask")}
              >
                Ask first
              </button>
              <button
                ref={autoRadioRef}
                type="button"
                role="radio"
                className={approvalMode === "auto" ? "is-active" : ""}
                aria-checked={approvalMode === "auto"}
                disabled={disabled}
                onClick={() => onApprovalModeChange("auto")}
              >
                <Zap size={12} aria-hidden="true" />
                Auto
              </button>
            </div>
            <p className="gx-cap-caption">
              {approvalMode === "auto"
                ? "Auto-run web searches, page fetches, read-only MCP, and Python. Confirm installs, commands, and writes."
                : "Review web searches after private reads, unfamiliar URLs, and side effects."}
            </p>
          </div>
        </div>,
        document.body,
      )}
    </span>
  );
}
