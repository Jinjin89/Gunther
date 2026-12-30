import { MoreHorizontal, type LucideIcon } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useRef, useState, type CSSProperties, type KeyboardEvent, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { isImeEvent } from "../shortcuts/ime";
import "../contents/contents.css";

export interface MenuItem {
  id?: string;
  label: string;
  icon?: LucideIcon;
  onSelect: () => void;
  checked?: boolean;
  danger?: boolean;
  disabled?: boolean;
  /** A thin line above this item. */
  divider?: boolean;
}

type MenuProps = {
  label: string;
  items: MenuItem[];
  trigger?: ReactNode;
  triggerLabel?: string | null;
  triggerClass?: string;
  disabled?: boolean;
  align?: "start" | "end";
  className?: string;
};

const VIEWPORT_INSET = 8;
const TRIGGER_GAP = 5;

/** Portaling keeps row menus clear of their scroller's clipping boundaries. */
export function ArtifactMenu({ label, items, trigger, triggerLabel, triggerClass, disabled, align = "end", className }: MenuProps) {
  const [open, setOpen] = useState(false);
  const [position, setPosition] = useState<CSSProperties>();
  const menuId = useId();
  const button = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const close = () => {
    setOpen(false);
    button.current?.focus({ preventScroll: true });
  };

  useLayoutEffect(() => {
    if (!open) return;
    if (disabled) { setOpen(false); return; }
    const popup = menu.current;
    const anchor = button.current?.getBoundingClientRect();
    if (!popup || !anchor) return;

    const { innerWidth, innerHeight } = window;
    const top = Math.max(VIEWPORT_INSET, anchor.bottom + TRIGGER_GAP);
    const bottom = Math.max(VIEWPORT_INSET, innerHeight - anchor.top + TRIGGER_GAP);
    const roomBelow = innerHeight - top - VIEWPORT_INSET;
    const roomAbove = innerHeight - bottom - VIEWPORT_INSET;
    const height = popup.scrollHeight + popup.offsetHeight - popup.clientHeight;
    const flip = height > roomBelow && roomAbove > roomBelow;
    const width = popup.offsetWidth;
    const left = align === "start" ? anchor.left : anchor.right - width;
    setPosition({
      left: Math.max(VIEWPORT_INSET, Math.min(left, innerWidth - width - VIEWPORT_INSET)),
      ...(flip ? { bottom } : { top }),
      maxHeight: Math.max(0, flip ? roomAbove : roomBelow),
      transformOrigin: `${flip ? "bottom" : "top"} ${align === "start" ? "left" : "right"}`,
    });
    (popup.querySelector<HTMLButtonElement>("button:not(:disabled)") ?? popup).focus({ preventScroll: true });
  }, [align, open, disabled]);

  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => {
      if (!button.current?.contains(event.target as Node) && !menu.current?.contains(event.target as Node)) setOpen(false);
    };
    const escape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape" || isImeEvent(event)) return;
      event.preventDefault();
      event.stopPropagation();
      close();
    };
    const scroll = ({ target }: Event) => {
      if (target instanceof Node && target !== button.current && target.contains(button.current)) close();
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape, true);
    window.addEventListener("resize", close);
    document.addEventListener("scroll", scroll, true);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("keydown", escape, true);
      window.removeEventListener("resize", close);
      document.removeEventListener("scroll", scroll, true);
    };
  }, [open]);

  const navigate = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === "Tab") {
      close();
      return;
    }
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
    event.preventDefault();
    event.stopPropagation();
    const buttons = [...event.currentTarget.querySelectorAll<HTMLButtonElement>("button:not(:disabled)")];
    if (!buttons.length) return;
    const index = buttons.findIndex((item) => item === document.activeElement);
    const next = event.key === "ArrowDown" ? (index + 1) % buttons.length : (index > 0 ? index - 1 : buttons.length - 1);
    buttons[next]?.focus();
  };

  const name = triggerLabel === null ? undefined : triggerLabel ?? label;
  return <span className={className ? `contents-menu ${className}` : "contents-menu"} onDoubleClick={(event) => event.stopPropagation()}>
    <button ref={button} type="button" className={triggerClass ?? (trigger ? "gx-icon-button" : "contents-icon-btn")}
      aria-label={name} title={name} disabled={disabled} aria-haspopup="menu" aria-expanded={open}
      aria-controls={open ? menuId : undefined} onClick={(event) => {
        event.stopPropagation();
        setOpen((value) => !value);
      }}>
      {trigger ?? <MoreHorizontal size={15} aria-hidden="true" />}
    </button>
    {open && createPortal(<div ref={menu} id={menuId} className="contents-menu-list artifact-portal-menu" role="menu"
      aria-label={label} tabIndex={-1} style={position} onKeyDown={navigate} onClick={(event) => event.stopPropagation()}>
      {items.map(({ id, label: text, icon: Icon, checked, disabled, divider, danger, onSelect }) => (
        <button key={id ?? text} type="button" role={checked !== undefined ? "menuitemradio" : "menuitem"} aria-checked={checked}
          tabIndex={-1} disabled={disabled} data-divider={divider || undefined}
          className={danger ? "is-danger" : undefined} onClick={() => { close(); onSelect(); }}>
          {Icon && <Icon size={14} aria-hidden="true" />}{text}
        </button>
      ))}
    </div>, document.body)}
  </span>;
}
