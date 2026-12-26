import { ArrowUp, AtSign, ChevronDown, Globe2, Square, X } from "lucide-react";
import {
  createContext, forwardRef, useContext, useId, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState,
  type FormEvent, type KeyboardEvent, type ReactNode, type RefObject,
} from "react";
import type { KnowledgeBase } from "../../atlas";
import { LibraryGlyph } from "../../design/LibraryGlyph";
import { DictationStatus, MicGlyph } from "../Dictation";
import { useDictatedField } from "../../services/useDictatedField";
import { formatCombo, useEscape, withShortcut } from "../../shortcuts/shortcuts";
import { SkillChip, useAskSkills, useSkillMenu, type SkillBudget } from "./skills";
import { MatchedTitle, TriggerMenu, useTriggerMenu, withoutTrigger } from "./TriggerMenu";
import { isImeEvent } from "../../shortcuts/ime";

export type HomeComposerMode = "search" | "ask";

/** Lets an interrupted question return to the controlled draft in the supplied composer. */
export const FollowUpEditor = createContext<RefObject<((text: string) => void) | null> | null>(null);
export const FollowUpState = createContext({ filing: false, evidenceOpen: false });

export interface SearchComposerHandle {
  focus: () => void;
}

export interface SearchComposerProps {
  mode: HomeComposerMode;
  onModeChange?: (mode: HomeComposerMode) => void;
  inThread?: boolean;
  bases: KnowledgeBase[];
  value: string;
  mentionIds: string[];
  web: boolean;
  webAvailable?: boolean;
  busy: boolean;
  disabled?: boolean;
  stopLabel?: string | null;
  onStop?: () => void;
  placeholder?: string;
  onValueChange: (value: string) => void;
  onMentionsChange: (ids: string[]) => void;
  onWebChange: (web: boolean) => void;
  onSubmit: () => void;
  onOpenLibrary?: (id: string) => void;
  onClear: () => void;
  /** Called on ↓ at the end of the text; return true when focus moved elsewhere. */
  onArrowDown?: (() => boolean) | undefined;
  /** The model and effort chips for questions asked from here. */
  picker?: ReactNode;
  /** The command chosen with `/` for the next question. */
  skill?: string | null;
  onSkillChange?: ((command: string | null) => void) | undefined;
  /** The depth chosen for a skill that has budgets (research). */
  budget?: SkillBudget | undefined;
  onBudgetChange?: ((budget: SkillBudget) => void) | undefined;
}

const MAX_OPTIONS = 8;
const MAX_TEXTAREA_HEIGHT = 168;

/** Match Home search's query parameters and the session message schema before dispatch. */
function inputError(mode: HomeComposerMode, text: string, count: number) {
  if (count > 20) return "Choose at most 20 libraries.";
  if (mode === "search" && Array.from(text.trim()).length > 500) return "Shorten your search to 500 characters or fewer.";
  if (mode === "ask" && text.trim().length > 20_000) return "Shorten your question to 20,000 characters or fewer.";
  return null;
}

const acronym = (title: string) => title.split(/[\s-]+/).map((word) => word[0] ?? "").join("").toLowerCase();

/** Title prefix, then title word, then acronym, then field label — best matches first. */
const matchScore = (base: KnowledgeBase, needle: string) => {
  if (!needle) return 1;
  const title = base.title.toLowerCase();
  if (title.startsWith(needle)) return 4;
  if (title.split(/[\s-]+/).some((word) => word.startsWith(needle))) return 3;
  if (title.includes(needle) || acronym(base.title).startsWith(needle)) return 2;
  return base.eyebrow.toLowerCase().includes(needle) ? 1 : 0;
};

const matchLibraries = (bases: KnowledgeBase[], excluded: string[], query: string) => {
  const needle = query.trim().toLowerCase();
  return bases
    .filter((base) => !excluded.includes(base.id))
    .map((base, index) => ({ base, index, score: matchScore(base, needle) }))
    .filter((candidate) => candidate.score > 0)
    .sort((a, b) => b.score - a.score || a.index - b.index)
    .slice(0, MAX_OPTIONS)
    .map((candidate) => candidate.base);
};

const sourceCount = (base: KnowledgeBase) => {
  const count = base.sourceCount;
  return `${count} ${count === 1 ? "source" : "sources"}`;
};

function SearchWebToggle({ web, webAvailable, onWebChange }: Pick<SearchComposerProps, "web" | "webAvailable" | "onWebChange">) {
  const title = !webAvailable ? "Set up web search in Settings → Search."
    : web ? "Web is on for this question. Search queries and claims may leave your workspace."
      : "Allow web search for this question. Search queries and claims may leave your workspace.";
  return <button type="button" className={`gx-tool ${web ? "is-on" : ""}`} onClick={() => onWebChange(!web)}
    aria-label="Web" aria-pressed={web} disabled={!webAvailable} title={title}>
    <Globe2 size={15} />
    <span>Web</span>
  </button>;
}

export const SearchComposer = forwardRef<SearchComposerHandle, SearchComposerProps>(function SearchComposer({
  mode,
  onModeChange,
  inThread = false,
  bases,
  value,
  mentionIds,
  web,
  webAvailable = true,
  busy,
  disabled = false,
  stopLabel,
  onStop,
  placeholder,
  onValueChange,
  onMentionsChange,
  onWebChange,
  onSubmit,
  onOpenLibrary,
  onClear,
  onArrowDown,
  picker,
  skill = null,
  onSkillChange,
  budget,
  onBudgetChange,
}, ref) {
  const asking = mode === "ask";
  const textarea = useRef<HTMLTextAreaElement>(null);
  const [caret, setCaret] = useState(0);
  const [focused, setFocused] = useState(false);
  // The Library button previews a trigger until the user actually edits the field.
  const [insertion, setInsertion] = useState<{ text?: string; at: number; end: number } | null>(null);
  const fieldValue = insertion?.text ?? value;
  const pendingCaret = useRef<[number, number] | null>(null);
  const askAfterPick = useRef(false);
  const hintId = useId();
  const skills = useAskSkills();

  const dictation = useDictatedField(value, onValueChange, { onAppended: (next) => { setInsertion(null); pendingCaret.current = [next.length, next.length]; } });
  const { listening, dictating } = dictation;

  useImperativeHandle(ref, () => ({ focus: () => textarea.current?.focus() }), []);
  const editor = useContext(FollowUpEditor);
  const { filing, evidenceOpen } = useContext(FollowUpState);
  useImperativeHandle(editor, () => (text: string) => {
    setInsertion(null);
    onValueChange(text);
    placeCaret(text.length);
  });

  const mentioned = useMemo(() => mentionIds.map((id) => bases.find((base) => base.id === id)), [bases, mentionIds]);
  const libraries = useTriggerMenu({ text: fieldValue, caret, char: "@", options: (query) => matchLibraries(bases, mentionIds, query) });
  const { trigger, options, open: librariesOpen, active: activeOption } = libraries;
  const slash = useSkillMenu(fieldValue, caret, skills, (chosen, at) => selectSkill(chosen.command, at), Boolean(onSkillChange) && !skill);
  const menuOpen = librariesOpen || slash.open;
  const openTarget = !asking && !value.trim() && mentionIds.length === 1 ? mentioned[0] : undefined;
  const invalid = inputError(mode, value, mentionIds.length);
  const canSubmit = Boolean(value.trim()) && !invalid && !disabled && !filing && !dictating && !(asking && busy) && mentioned.every(Boolean);

  useLayoutEffect(() => {
    const element = textarea.current;
    if (!element) return;
    element.style.height = "auto";
    element.style.height = `${Math.min(element.scrollHeight, MAX_TEXTAREA_HEIGHT)}px`;
    // Restore the caret once React has written an edited value into the field.
    if (pendingCaret.current !== null) {
      element.setSelectionRange(...pendingCaret.current);
      pendingCaret.current = null;
      setCaret(element.selectionStart);
    }
  }, [fieldValue, insertion, mentionIds, skill]);

  // Home copies the search draft on mode change. Let the trigger removal commit first.
  useLayoutEffect(() => {
    if (askAfterPick.current) {
      askAfterPick.current = false;
      onModeChange?.("ask");
    }
  });

  const placeCaret = (position: number) => {
    pendingCaret.current = [position, position];
    textarea.current?.focus();
  };

  const discardInsertion = () => {
    if (!insertion) return;
    pendingCaret.current = [insertion.at, insertion.end];
    setInsertion(null);
  };

  // Let the same Escape stack that owns Evidence and dialogs choose the top layer.
  // In a thread the field only dismisses its menus. Clearing text is explicit.
  const canClear = Boolean(value || (!inThread && (mentionIds.length || skill)));
  useEscape(() => {
    if (insertion) discardInsertion();
    else if (slash.open) slash.dismiss();
    else if (librariesOpen) libraries.dismiss();
    else if (!inThread) onClear();
  }, focused && !evidenceOpen && Boolean(insertion || menuOpen || (!inThread && canClear)));

  const trackSelection = (field: HTMLTextAreaElement) => {
    const { selectionStart, selectionEnd } = field;
    if (insertion?.text === field.value) {
      const width = field.value.length - value.length;
      if (selectionStart !== insertion.at + width || selectionEnd !== selectionStart) {
        // Remove the preview before an edit elsewhere, retaining the original range for Escape.
        const inDraft = (offset: number) => offset <= insertion.at ? offset : Math.max(insertion.at, offset - width);
        pendingCaret.current = [inDraft(selectionStart), inDraft(selectionEnd)];
        setInsertion({ at: insertion.at, end: insertion.end });
        return;
      }
    }
    setCaret(selectionStart);
  };

  const selectLibrary = (base: KnowledgeBase) => {
    if (!trigger) return;
    if (insertion?.text) discardInsertion();
    else {
      setInsertion(null);
      onValueChange(withoutTrigger(value, trigger, textarea.current?.selectionStart ?? caret));
      placeCaret(trigger.start);
    }
    onMentionsChange([...mentionIds, base.id]);
    libraries.reset();
  };

  const selectSkill = (command: string, at: { start: number; query: string }) => {
    askAfterPick.current = !asking;
    onValueChange(withoutTrigger(value, at, textarea.current?.selectionStart ?? caret));
    onSkillChange?.(command);
    slash.reset();
    placeCaret(at.start);
  };

  const insertMention = () => {
    const element = textarea.current;
    if (insertion || librariesOpen) { discardInsertion(); libraries.dismiss(); return; }
    if (libraries.available) {
      libraries.reset();
      element?.focus();
      return;
    }
    const position = element?.selectionStart ?? value.length;
    const before = value.slice(0, position);
    const spacer = before && !/\s$/.test(before) ? " " : "";
    setInsertion({ text: `${before}${spacer}@${value.slice(position)}`, at: position, end: element?.selectionEnd ?? position });
    libraries.reset();
    placeCaret(position + spacer.length + 1);
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!canSubmit) return;
    dictation.discard();
    onSubmit();
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (isImeEvent(event)) return;
    if (event.key === "Enter" && event.shiftKey) return;
    if (event.key === "Enter" && dictating) { event.preventDefault(); return; }
    if (event.key === "Escape") return;
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      if (asking) return submit(event);
      event.preventDefault();
      discardInsertion();
      libraries.dismiss();
      slash.dismiss();
      onModeChange?.("ask");
      return;
    }
    if (slash.keyDown(event) || libraries.onKeyDown(event, (base) => selectLibrary(base))) return;
    if (event.key === "Enter") return submit(event);
    const element = event.currentTarget;
    if (event.key === "ArrowDown" && !event.shiftKey && onArrowDown && element.selectionStart === element.value.length && onArrowDown()) {
      event.preventDefault();
      return;
    }
    if (event.key === "Backspace" && (skill || mentionIds.length) && element.selectionStart === 0 && element.selectionEnd === 0) {
      event.preventDefault();
      // The chip nearest the text goes first.
      if (skill) onSkillChange?.(null);
      else onMentionsChange(mentionIds.slice(0, -1));
    }
  };

  const fieldLabel = asking ? (inThread ? "Ask a follow-up" : "Ask Gunther") : "Search your workspace";
  const submitLabel = asking ? (inThread ? "Send" : "Ask") : "Run search";
  const hint = asking && web && webAvailable ? "Queries and claims may leave your workspace."
    : !value.trim() ? ""
    : !asking && onModeChange ? `${formatCombo("mod+enter")} to switch to Ask`
    : `${formatCombo("shift+enter")} for a new line`;

  return (
    <form className={`gx-composer ${menuOpen ? "is-menu-open" : ""} ${dictating ? "is-dictating" : ""}`} role={asking ? undefined : "search"} onSubmit={submit}>
      {!inThread && onModeChange && (
        <div className="gx-tabs gx-home-mode" role="group" aria-label="Home mode">
          <button type="button" className={!asking ? "is-active" : ""} aria-pressed={mode === "search"}
            onClick={() => { if (asking) onModeChange("search"); textarea.current?.focus(); }}>Search</button>
          <button type="button" className={asking ? "is-active" : ""} aria-pressed={mode === "ask"}
            onClick={() => { if (!asking) onModeChange("ask"); textarea.current?.focus(); }}>Ask</button>
        </div>
      )}
      <div className="gx-composer-field" onMouseDown={(event) => { if (event.target === event.currentTarget) { event.preventDefault(); textarea.current?.focus(); } }}>
        {mentioned.map((base, index) => (
          <span className="gx-mention" key={mentionIds[index]}>
            {base && <LibraryGlyph base={base} size="xs" />}
            <span>{base?.title ?? "Unavailable library"}</span>
            <button type="button" onClick={() => { onMentionsChange(mentionIds.filter((id) => id !== mentionIds[index])); textarea.current?.focus(); }} aria-label={`Remove ${base?.title ?? "unavailable library"}`}>
              <X size={11} />
            </button>
          </span>
        ))}
        {skill && <SkillChip command={skill} {...(budget ? { budget } : {})} {...(onBudgetChange ? { onBudgetChange } : {})} onRemove={() => { onSkillChange?.(null); textarea.current?.focus(); }} />}
        <textarea
          ref={textarea}
          rows={1}
          value={fieldValue}
          autoFocus={!inThread}
          spellCheck={false}
          placeholder={!asking && mentioned.length ? `Search in ${mentioned.length === 1 && mentioned[0] ? mentioned[0].title : "these libraries"}…` : placeholder ?? `${fieldLabel}…`}
          aria-label={fieldLabel}
          aria-autocomplete="list"
          aria-controls={librariesOpen ? libraries.listId : slash.open ? slash.listId : undefined}
          aria-activedescendant={libraries.activeId ?? slash.activeId}
          aria-describedby={hintId}
          aria-invalid={Boolean(invalid)}
          onChange={(event) => { setInsertion(null); onValueChange(event.target.value); setCaret(event.target.selectionStart ?? event.target.value.length); }}
          onSelect={(event) => trackSelection(event.currentTarget)}
          onKeyDown={handleKeyDown}
          onBlur={() => { setFocused(false); discardInsertion(); libraries.dismiss(); slash.dismiss(); }}
          onFocus={() => { setFocused(true); dictation.claim(); libraries.reset(); slash.reset(); }}
        />
      </div>

      <div className="gx-composer-toolbar">
        <div className="gx-composer-controls">
          <button type="button" className="gx-tool gx-choice-trigger" onClick={insertMention} title={asking ? "Search sources in (@)" : "Choose a library (@)"} aria-label="Choose a library"
            onMouseDown={(event) => event.preventDefault()}
            aria-haspopup="listbox" aria-expanded={librariesOpen} aria-controls={librariesOpen ? libraries.listId : undefined}>
            <AtSign size={15} />
            <span>Library <ChevronDown size={12} className="gx-choice-chevron" aria-hidden="true" /></span>
          </button>
          {asking && <SearchWebToggle web={web} webAvailable={webAvailable} onWebChange={onWebChange} />}
          {asking && picker}
        </div>
        <span className="gx-composer-hint" id={hintId} role={invalid || dictation.error ? "alert" : undefined}>
          {invalid ?? dictation.error ?? (dictating ? <DictationStatus state={dictation.state} level={dictation.level} /> : hint)}
        </span>
        <div className="gx-composer-actions">
          <button type="button" className={`gx-tool gx-tool-icon gx-mic ${dictating ? "is-on" : ""} is-${dictation.state}`} onClick={dictation.toggle} aria-pressed={listening} aria-label={listening ? "Stop voice input" : "Voice input"} title={withShortcut(listening ? "Stop voice input" : "Speak instead of typing", "dictate")}>
            <MicGlyph state={dictation.state} />
          </button>
          {canClear && (
            <button type="button" className="gx-tool gx-tool-icon" onClick={() => { if (inThread) onValueChange(""); else onClear(); textarea.current?.focus(); }} aria-label={asking ? "Clear draft" : "Clear search"} title="Clear">
              <X size={15} />
            </button>
          )}
          {openTarget && onOpenLibrary && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm gx-open-library"
            onClick={() => onOpenLibrary(openTarget.id)}>Open {openTarget.title}</button>}
          {asking && busy
            ? <button type="button" className={`gx-send is-stop${stopLabel ? " has-label" : ""}`} onClick={onStop} disabled={!onStop} aria-label={stopLabel ?? "Stop"}>
                <Square size={12} fill="currentColor" />{stopLabel && <span>{stopLabel}</span>}
              </button>
            : <button type="submit" className={`gx-send${busy ? " is-busy" : ""}`} disabled={!canSubmit} aria-label={submitLabel} title={`${submitLabel} (↵)`}>
                {busy ? <span className="gx-spinner" aria-hidden="true" /> : <ArrowUp size={16} />}
              </button>}
        </div>
      </div>

      <TriggerMenu
        open={librariesOpen}
        listId={libraries.listId}
        activeId={libraries.activeId}
        label="Libraries"
        announce={`${options.length} ${options.length === 1 ? "library" : "libraries"} available`}
        empty={options.length === 0 ? <div className="gx-mention-empty">{bases.length ? `No library matches “${trigger?.query}”` : "No libraries yet. Create one from Libraries."}</div> : undefined}
      >
        {options.map((base, index) => (
          <div
            key={base.id}
            id={libraries.optionId(base.id)}
            role="option"
            aria-label={`${base.title}, ${sourceCount(base)}`}
            aria-selected={activeOption?.id === base.id}
            className={`gx-mention-option ${activeOption?.id === base.id ? "is-active" : ""}`}
            onMouseMove={() => { if (activeOption !== base) libraries.setActiveIndex(index); }}
            onClick={() => selectLibrary(base)}
          >
            <LibraryGlyph base={base} size="sm" />
            <span className="gx-mention-title"><MatchedTitle title={base.title} query={trigger?.query ?? ""} /></span>
            <small>{sourceCount(base)}</small>
          </div>
        ))}
      </TriggerMenu>
      {slash.menu}
    </form>
  );
});
