import type { SourceDetail } from "@gunther/contracts";
import { CircleAlert, LoaderCircle, NotebookText } from "lucide-react";
import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { ApiRequestError, knowledgeApi } from "../api";
import { MarkdownEditor } from "../components/markdown/MarkdownEditor";
import { keyResultsChanged } from "../keyResults/events";
import { formatCombo, useEscape, useShortcut, withShortcut } from "../shortcuts/shortcuts";
import { ItemHeader, ItemLayout, type ItemNavigation } from "./ItemLayout";
import { announceSourceRefreshed } from "./useSourceDetail";
import { TextBody } from "./views/ReaderViews";

export interface SourceEditState {
  dirty: boolean;
  saving: boolean;
}

export function canLeaveNote(edit: SourceEditState | null) {
  if (edit?.saving) return false;
  return !edit?.dirty || window.confirm("Discard unsaved edits to this note?");
}

const NOTE_BODY_LIMIT = 1_000_000;
const NOTE_MIN_LENGTH = 3;

function validateNote(title: string, content: string) {
  if (!title) return "Give this note a title.";
  if (Array.from(title).length > 160) return "Use at most 160 characters for the title.";
  // Each code point uses one or two UTF-16 units. Count only at the boundaries.
  const text = content.trim();
  if (text.length < 2 * NOTE_MIN_LENGTH && Array.from(text).length < NOTE_MIN_LENGTH) {
    return "Write at least three characters in the note.";
  }
  if (content.length > NOTE_BODY_LIMIT && Array.from(content).length > NOTE_BODY_LIMIT) {
    return "Shorten the note to 1,000,000 characters or fewer.";
  }
  return null;
}

export interface UseNoteEditorOptions {
  source: SourceDetail;
  workspaceId?: string | null;
  onEditStateChange: (state: SourceEditState | null) => void;
  onCommit: (updated: SourceDetail) => void;
  onClose: () => void;
  onNotify: (message: string) => void;
  escapeEnabled?: boolean;
  containerRef?: RefObject<HTMLElement | null>;
  shortcutsEnabled?: boolean;
}

export interface NoteEditorView {
  draft: { title: string; content: string };
  dirty: boolean;
  saving: boolean;
  preview: boolean;
  meta: Array<string | null>;
  actions: ReactNode;
  titleInput: ReactNode;
  editorBody: ReactNode;
  cancel: () => void;
}

export function useNoteEditor({
  source, workspaceId, onEditStateChange, onCommit, onClose, onNotify, escapeEnabled = true,
  containerRef, shortcutsEnabled = true,
}: UseNoteEditorOptions): NoteEditorView {
  // Keep the exact version the user opened, including any Markdown hidden in the reader.
  const [base, setBase] = useState(source);
  const [draft, setDraft] = useState({ title: source.title, content: source.content });
  const latest = useRef(draft);
  const [preview, setPreview] = useState(false);
  const [operation, setOperation] = useState<"save" | "reload" | null>(null);
  const pending = useRef(false);
  const saving = operation !== null;
  const [error, setError] = useState<{ message: string; conflict: boolean } | null>(null);
  const title = draft.title.trim();
  const dirty = title !== base.title || draft.content !== base.content;
  const validation = validateNote(title, draft.content);
  const canSave = dirty && !saving && !validation;

  const reportEdit = useEffectEvent(onEditStateChange);
  useLayoutEffect(() => {
    // The host can compare snapshots before opening a note created asynchronously.
    reportEdit({ dirty, saving });
  }, [dirty, saving, draft]);
  useLayoutEffect(() => () => reportEdit(null), []);

  const protectDraft = dirty || saving;

  useEffect(() => {
    if (!protectDraft) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = true;
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [protectDraft]);

  const change = (patch: Partial<typeof draft>) => {
    const next = { ...latest.current, ...patch };
    latest.current = next;
    setDraft(next);
  };
  const cancel = () => {
    if (canLeaveNote({ dirty, saving: pending.current })) onClose();
  };
  const togglePreview = () => {
    if (!pending.current) setPreview((value) => !value);
  };

  const submit = async (action: "save" | "reload") => {
    if (pending.current) return;
    const reload = action === "reload";
    if (reload && !canLeaveNote({ dirty, saving })) return;
    if (!reload && !canSave) return;
    pending.current = true;
    setOperation(action);
    if (!reload) setError(null);
    const submitted = draft;
    try {
      const updated = reload
        ? await knowledgeApi.source(base.id, workspaceId ?? undefined)
        : await knowledgeApi.updateSourceContent(base.id, {
          title,
          content: submitted.content,
          expectedContentHash: base.contentHash ?? "",
          expectedTitle: base.title,
        }, workspaceId == null ? undefined : { workspaceId });
      onCommit(updated);
      // Keep any last editor change delivered while the inputs were being disabled.
      if (latest.current === submitted) onClose();
      else {
        setBase(updated);
        setError(null);
      }
      if (reload) return;
      announceSourceRefreshed(updated.id);
      window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
      for (const library of updated.knowledgeBases ?? []) keyResultsChanged(library.id, true);
      onNotify("Note updated.");
    } catch (reason) {
      setError({
        message: reason instanceof Error ? reason.message : "The note could not be updated.",
        conflict: reload || (reason instanceof ApiRequestError && reason.status === 409),
      });
    } finally {
      pending.current = false;
      setOperation(null);
    }
  };

  const save = () => void submit("save");
  const editorShortcut = (action: () => void) => (event: KeyboardEvent) => {
    const container = containerRef?.current;
    if (container && [document.activeElement, event.target].some((target) =>
      target instanceof Element && !container.contains(target)
      && target.closest("input, textarea, select, [contenteditable]:not([contenteditable='false'])"))) return;
    action();
  };
  useEscape(cancel, escapeEnabled);
  useShortcut("mod+s", editorShortcut(save), { enabled: shortcutsEnabled, allowInInputs: true });
  useShortcut("mod+e", editorShortcut(togglePreview), { enabled: shortcutsEnabled, allowInInputs: true });

  const libraryCount = base.knowledgeBases?.length ?? 0;
  const meta = [
    libraryCount > 0 ? "Saving creates a new revision and updates search, the summary and Key Results." : null,
    libraryCount > 1 ? `Changes apply to all ${libraryCount} libraries.` : null,
  ];
  const actions = <>
    <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={saving}
      onClick={togglePreview} title={withShortcut(preview ? "Write" : "Preview", "note-preview")}>
      {preview ? "Write" : "Preview"}
    </button>
    <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={saving} onClick={cancel}>Cancel</button>
    <button type="button" className="gx-btn gx-btn-primary gx-btn-sm" disabled={!canSave}
      onClick={save} title={`Save  ${formatCombo("mod+s")}`}>
      {operation === "save" && <LoaderCircle className="spin" aria-hidden="true" size={13} />}
      {operation === "save" ? "Saving…" : "Save"}
    </button>
  </>;
  const titleInput = <input
    className="gx-item-title is-editable"
    aria-label="Note title"
    value={draft.title}
    onChange={(event) => change({ title: event.target.value })}
    disabled={saving}
    placeholder="Note title"
  />;

  const editorBody = <>
    {error && (
      <div className="gx-banner is-error" role="alert">
        <CircleAlert size={16} />
        <span><strong>{error.message}</strong>
          {error.conflict && <small>Copy any edits you want to keep before reloading.</small>}
        </span>
        {error.conflict && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm"
          disabled={saving} onClick={() => void submit("reload")}>
          {operation === "reload" ? "Reloading…" : "Reload latest"}
        </button>}
      </div>
    )}
    {validation && <p className="gx-reader-warning" role="status">{validation}</p>}
    {preview ? <TextBody content={draft.content} /> : (
      <MarkdownEditor
        value={draft.content}
        onChange={(content) => change({ content })}
        ariaLabel="Note text"
        autoFocus
        maxLength={NOTE_BODY_LIMIT}
        disabled={saving}
        onTogglePreview={togglePreview}
        onSubmit={save}
        {...(escapeEnabled ? { onEscape: cancel } : {})}
      />
    )}
  </>;

  return { draft, dirty, saving, preview, meta, actions, titleInput, editorBody, cancel };
}

export function LibraryNoteEditor({ nav, ...options }: UseNoteEditorOptions & { nav: ItemNavigation }) {
  const editor = useNoteEditor(options);
  return (
    <ItemLayout
      nav={nav}
      actions={editor.actions}
      header={<ItemHeader
        icon={NotebookText} tone="clay" kicker="Note" title={editor.draft.title}
        titleSlot={editor.titleInput} meta={editor.meta}
      />}
    >
      {editor.editorBody}
    </ItemLayout>
  );
}
