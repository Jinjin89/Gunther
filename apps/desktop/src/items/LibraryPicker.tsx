import { Check, ChevronDown, Inbox, Plus, Search } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import type { KnowledgeBase } from "../atlas";
import { OptionList } from "../components/OptionList";
import { LibraryGlyph } from "../design/LibraryGlyph";
import { useEscape } from "../shortcuts/shortcuts";
import { isImeEvent } from "../shortcuts/ime";

interface LibraryPickerProps {
  bases: KnowledgeBase[];
  value: string;
  onChange: (id: string) => void;
  onCreate?: (() => void) | undefined;
  disabled?: boolean;
  label?: string;
  /** Open upwards, for pickers near the bottom of a panel. */
  placement?: "below" | "above";
  /** Offer "no library" (value "") first, labelled like "Inbox". */
  noneLabel?: string;
}

/** Choose a library by its identity glyph and name; filters as you type. */
export function LibraryPicker({ bases, value, onChange, onCreate, disabled = false, label = "Library", placement = "below", noneLabel }: LibraryPickerProps) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const listId = useId();
  const selected = bases.find((base) => base.id === value) ?? null;
  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const matches = needle ? bases.filter((base) => `${base.title} ${base.eyebrow}`.toLowerCase().includes(needle)) : bases;
    // "No library" is listed first as a pseudo-library with an empty id.
    return noneLabel && (!needle || noneLabel.toLowerCase().includes(needle)) ? [null, ...matches] : matches;
  }, [bases, noneLabel, query]);
  const options = onCreate ? filtered.length + 1 : filtered.length;
  const showFilter = bases.length > 6;
  const active = Math.min(activeIndex, options - 1);
  const optionId = (index: number) => `${listId}-option-${index}`;
  const activeId = active >= 0 ? optionId(active) : undefined;

  const show = () => {
    setActiveIndex(Math.max(0, filtered.findIndex((base) => (base?.id ?? "") === value)));
    setOpen(true);
  };
  const close = (refocus = true) => {
    setOpen(false);
    setQuery("");
    if (refocus) trigger.current?.focus({ preventScroll: true });
  };
  useEscape(() => close(), open);

  useLayoutEffect(() => {
    if (open) root.current?.querySelector<HTMLElement>('input, [role="listbox"]')?.focus({ preventScroll: true });
  }, [open, showFilter]);

  useEffect(() => {
    if (!open) return undefined;
    const onPointer = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) close(false);
    };
    document.addEventListener("pointerdown", onPointer);
    return () => document.removeEventListener("pointerdown", onPointer);
  }, [open]);

  const choose = (index: number) => {
    if (index < 0 || index >= options) return;
    if (index < filtered.length) {
      onChange(filtered[index]?.id ?? "");
      close();
    } else if (onCreate) {
      close(false);
      onCreate();
    }
  };

  const onKeyDown = (event: KeyboardEvent) => {
    if (isImeEvent(event)) return;
    if (!open) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        show();
      }
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const step = event.key === "ArrowDown" ? 1 : -1;
      if (options) setActiveIndex((active + step + options) % options);
    } else if (event.key === "Enter") {
      event.preventDefault();
      choose(active);
    } else if (event.key === "Tab") {
      close(false);
    }
  };

  return (
    <div className={`gx-picker ${open ? "is-open" : ""} opens-${placement}`} ref={root} onKeyDown={onKeyDown}>
      <button
        ref={trigger}
        type="button"
        className="gx-picker-trigger gx-choice-trigger"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listId : undefined}
        aria-label={`${label}: ${selected?.title ?? noneLabel ?? "none"}`}
        disabled={disabled || (!bases.length && !onCreate && !noneLabel)}
        onClick={() => open ? close() : show()}
      >
        {selected ? <LibraryGlyph base={selected} size="sm" /> : noneLabel ? <span className="gx-picker-inbox"><Inbox size={12} /></span> : <span className="gx-picker-empty-glyph" />}
        <span className="gx-picker-value" key={value}>{selected?.title ?? noneLabel ?? (bases.length ? "Choose a library" : "No libraries yet")}</span>
        <ChevronDown size={13} className="gx-choice-chevron" aria-hidden="true" />
      </button>
      {open && (
        <div className="gx-picker-menu gx-choice-menu" role="presentation">
          {showFilter && (
            <label className="gx-picker-filter">
              <Search size={13} />
              <input
                value={query}
                onChange={(event) => { setQuery(event.target.value); setActiveIndex(0); }}
                placeholder="Find a library"
                aria-label="Find a library"
                aria-controls={listId}
                aria-autocomplete="list"
                aria-activedescendant={activeId}
              />
            </label>
          )}
          <OptionList id={listId} label={label} tabIndex={showFilter ? -1 : 0} activeId={activeId}>
            {filtered.map((base, index) => (
              <div
                key={base?.id ?? ""}
                id={optionId(index)}
                role="option"
                aria-selected={(base?.id ?? "") === value}
                className={`gx-picker-option ${index === active ? "is-active" : ""}`}
                onMouseMove={() => { if (index !== active) setActiveIndex(index); }}
                onClick={() => choose(index)}
              >
                {base ? <LibraryGlyph base={base} size="sm" /> : <span className="gx-picker-inbox"><Inbox size={12} /></span>}
                <span className="gx-picker-copy">
                  <strong>{base?.title ?? noneLabel}</strong>
                  <small>{base ? `${base.sourceCount} source${base.sourceCount === 1 ? "" : "s"}` : "Decide where it belongs later"}</small>
                </span>
                {(base?.id ?? "") === value && <Check size={15} className="gx-picker-check" aria-hidden="true" />}
              </div>
            ))}
            {!filtered.length && <p className="gx-picker-none">No library matches “{query}”.</p>}
            {onCreate && (
              <div
                id={optionId(filtered.length)}
                role="option"
                aria-selected={false}
                className={`gx-picker-option is-create ${active === filtered.length ? "is-active" : ""}`}
                onMouseMove={() => { if (active !== filtered.length) setActiveIndex(filtered.length); }}
                onClick={() => choose(filtered.length)}
              >
                <span className="gx-picker-plus"><Plus size={13} /></span>
                <strong>New library…</strong>
              </div>
            )}
          </OptionList>
        </div>
      )}
    </div>
  );
}
