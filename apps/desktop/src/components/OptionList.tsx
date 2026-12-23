import { useLayoutEffect, useRef, type ReactNode } from "react";
import "../design/choices.css";

// The menu is positioned against its parent. Respect the space inside sheets and
// scrolling panes as well as the viewport, without moving the anchor on focus.
function fitMenu(list: HTMLElement) {
  const menu = list.parentElement!;
  const anchor = menu.parentElement!;
  const preferAbove = menu.offsetTop < 0;
  const gap = preferAbove ? -menu.offsetTop - menu.offsetHeight : menu.offsetTop - anchor.clientHeight;
  const hints = menu.querySelector<HTMLElement>(".gx-choice-hints");
  const bounds: HTMLElement[] = [];
  for (let parent = anchor.parentElement; parent; parent = parent.parentElement) {
    const overflow = getComputedStyle(parent).overflowY;
    if (overflow && overflow !== "visible") bounds.push(parent);
  }
  const fit = () => {
    let top = 0;
    let bottom = window.innerHeight;
    for (const parent of bounds) {
      const rect = parent.getBoundingClientRect();
      top = Math.max(top, rect.top);
      bottom = Math.min(bottom, rect.bottom);
    }
    const rect = anchor.getBoundingClientRect();
    // Leave one menu gap on either side, including the pane edge.
    const above = rect.top - top - 2 * gap;
    const below = bottom - rect.bottom - 2 * gap;
    const preferred = preferAbove ? above : below;
    // Measure the fixed parts independently of the current height cap. Hidden
    // hints still have their full scrollHeight, so hiding them cannot undo itself.
    const frame = list.offsetTop + 2 * menu.clientTop + (parseFloat(getComputedStyle(menu).paddingBottom) || 0);
    const first = list.firstElementChild as HTMLElement | null;
    const rowHeight = first?.offsetHeight ?? 0;
    const minimum = frame + (hints?.scrollHeight ?? 0) + rowHeight;
    const preferredHeight = minimum + (first?.nextElementSibling ? rowHeight : 0);
    const up = preferred >= preferredHeight ? preferAbove : above > below;
    const room = Math.max(0, up ? above : below);
    menu.dataset.side = up ? "above" : "below";
    menu.style.setProperty("--gx-choice-room", `${room}px`);
    menu.toggleAttribute("data-hide-hints", !!hints && room < minimum);
  };
  const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(fit);
  for (const element of [anchor, ...bounds, list.previousElementSibling, hints?.firstElementChild]) {
    if (element) observer?.observe(element);
  }
  const scrollers = [...bounds, document];
  for (const element of scrollers) element.addEventListener("scroll", fit, { passive: true });
  window.addEventListener("resize", fit);
  const cleanup = () => {
    observer?.disconnect();
    for (const element of scrollers) element.removeEventListener("scroll", fit);
    window.removeEventListener("resize", fit);
    delete menu.dataset.side;
    menu.removeAttribute("data-hide-hints");
    menu.style.removeProperty("--gx-choice-room");
  };
  return { fit, cleanup };
}

/** The scrolling part of an anchored menu. Only the focused list or its input owns focus. */
export function OptionList({ id, label, activeId, tabIndex, children }: {
  id: string;
  label: string;
  activeId: string | undefined;
  tabIndex?: number;
  children: ReactNode;
}) {
  const list = useRef<HTMLDivElement>(null);
  const refit = useRef<() => void>(null);
  const pointed = useRef<string | undefined>(undefined);
  useLayoutEffect(() => {
    const layout = fitMenu(list.current!);
    refit.current = layout.fit;
    return layout.cleanup;
  }, []);

  // Filtering can replace an option while retaining the same ordinal ID.
  useLayoutEffect(() => {
    refit.current?.();
    const pane = list.current!;
    const fromPointer = pointed.current === activeId;
    pointed.current = undefined;
    const row = activeId && document.getElementById(activeId);
    if (!row) return;
    const reveal = () => {
      const top = row.offsetTop;
      const height = row.offsetHeight;
      pane.style.setProperty("--gx-choice-y", `${top}px`);
      pane.style.setProperty("--gx-choice-height", `${height}px`);
      // A partial row under the pointer must not jump away from a click.
      if (fromPointer && row.matches(":hover")) return;
      if (top < pane.scrollTop) pane.scrollTop = top;
      else if (top + height > pane.scrollTop + pane.clientHeight) pane.scrollTop = top + height - pane.clientHeight;
    };
    reveal();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(reveal);
    observer.observe(pane);
    observer.observe(row);
    return () => observer.disconnect();
  }, [activeId, children]);

  return <div ref={list} className="gx-option-list" role="listbox" id={id} aria-label={label}
    onMouseMoveCapture={(event) => { pointed.current = (event.target as Element).closest('[role="option"]')?.id; }}
    tabIndex={tabIndex} aria-activedescendant={activeId}>
    {children}
  </div>;
}
