import { useLayoutEffect, type RefObject } from "react";

const FOCUSABLE = "a[href], area[href], button, input:not([type=hidden]), select, textarea, summary, iframe, audio[controls], video[controls], [tabindex], [contenteditable]:not([contenteditable=false])";

type Modal = { dialog: HTMLElement; opener: HTMLElement | null };
const modals: Modal[] = [];
let restoreBackground: (() => void) | undefined;

function canFocus(element: HTMLElement, dialog: HTMLElement) {
  if (element.matches(":disabled") || getComputedStyle(element).visibility !== "visible") return false;
  for (let node: HTMLElement | null = element; node; node = node.parentElement) {
    if (node.matches("[hidden], [inert], [aria-hidden=true]") || getComputedStyle(node).display === "none") return false;
    if (node === dialog) break;
  }
  return true;
}

function tabStops(dialog: HTMLElement) {
  return Array.from(dialog.querySelectorAll<HTMLElement>(FOCUSABLE))
    .filter((element) => (!element.hasAttribute("tabindex") || element.tabIndex >= 0) && canFocus(element, dialog))
    // Positive tab indices take precedence over the document order of ordinary controls.
    .sort((a, b) => (a.tabIndex > 0 ? a.tabIndex : Number.MAX_SAFE_INTEGER) - (b.tabIndex > 0 ? b.tabIndex : Number.MAX_SAFE_INTEGER));
}

function syncBackground() {
  restoreBackground?.();
  restoreBackground = undefined;
  const dialog = modals.at(-1)?.dialog;
  if (!dialog) return;

  const branches = new Map<Element, Element>();
  for (let node: Element = dialog; node !== dialog.ownerDocument.body && node.parentElement; node = node.parentElement) {
    branches.set(node.parentElement, node);
  }
  const madeInert = new Set<Element>();
  const syncSiblings = () => {
    const outside = new Set<Element>();
    for (const [parent, branch] of branches) {
      for (const sibling of parent.children) if (sibling !== branch) outside.add(sibling);
    }
    for (const element of madeInert) {
      if (outside.has(element)) continue;
      element.removeAttribute("inert");
      madeInert.delete(element);
    }
    for (const element of outside) {
      if (element.hasAttribute("inert")) continue;
      // The reflected attribute also works where the inert property is unavailable.
      element.setAttribute("inert", "");
      madeInert.add(element);
    }
  };
  syncSiblings();
  const observer = new MutationObserver(syncSiblings);
  for (const parent of branches.keys()) observer.observe(parent, { childList: true });
  restoreBackground = () => {
    observer.disconnect();
    for (const element of madeInert) element.removeAttribute("inert");
  };
}

/** For an aria-modal dialog whose container has tabIndex={-1}. */
export function useModalFocusTrap(
  ref: RefObject<HTMLElement | null>,
  open = true,
  initialFocus?: RefObject<HTMLElement | null>,
) {
  useLayoutEffect(() => {
    const dialog = ref.current;
    if (!open || !dialog) return undefined;

    const doc = dialog.ownerDocument;
    const opener = doc.activeElement;
    const modal: Modal = { dialog, opener: opener instanceof HTMLElement ? opener : null };
    modals.push(modal);
    syncBackground();

    const initial = initialFocus?.current;
    const focusFirst = () => (tabStops(dialog)[0] ?? dialog).focus({ preventScroll: true });
    if (initial && dialog.contains(initial) && canFocus(initial, dialog)) initial.focus({ preventScroll: true });
    if (!dialog.contains(doc.activeElement)) focusFirst();

    const containFocus = (event: FocusEvent) => {
      if (modals.at(-1) === modal && !dialog.contains(event.target as Node)) focusFirst();
    };
    const containTab = (event: KeyboardEvent) => {
      if (modals.at(-1) !== modal || event.key !== "Tab" || event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
      const stops = tabStops(dialog);
      const index = stops.findIndex((element) => element === doc.activeElement);
      if (index !== -1 && index !== (event.shiftKey ? 0 : stops.length - 1)) return;
      event.preventDefault();
      (stops[event.shiftKey ? stops.length - 1 : 0] ?? dialog).focus();
    };
    doc.addEventListener("focusin", containFocus);
    doc.addEventListener("keydown", containTab);
    return () => {
      doc.removeEventListener("focusin", containFocus);
      doc.removeEventListener("keydown", containTab);
      const index = modals.indexOf(modal);
      const above = modals[index + 1];
      modals.splice(index, 1);
      if (above) {
        if (dialog.contains(above.opener)) above.opener = modal.opener;
        return;
      }

      syncBackground();
      const remaining = modals.at(-1)?.dialog;
      if (modal.opener?.isConnected && (!remaining || remaining.contains(modal.opener))) {
        modal.opener.focus({ preventScroll: true });
      } else if (remaining && !remaining.contains(doc.activeElement)) {
        (tabStops(remaining)[0] ?? remaining).focus({ preventScroll: true });
      }
    };
  }, [ref, open, initialFocus]);
}
