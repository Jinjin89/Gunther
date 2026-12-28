import type { NotebookNote, SourceDetail, TrashItem } from "@gunther/contracts";
import { CircleAlert, RotateCcw, Trash2 } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { knowledgeApi } from "../api";
import type { KnowledgeBase } from "../atlas";
import { useEscape, useShortcut } from "../shortcuts/shortcuts";
import { moveToTrash, restoreFromTrash } from "../trash/trash";
import { ItemLayout, ItemSkeleton, type ItemNavigation } from "./ItemLayout";
import { itemKey, type ItemRef } from "./itemRef";
import { NoteItem } from "./NoteItem";
import { canLeaveNote, SourceItem, type SourceEditState } from "./SourceItem";

type Loaded =
  | { key: string; type: "source"; source: SourceDetail; workspaceId: string }
  | { key: string; type: "note"; note: NotebookNote; workspaceId: string };

export interface ItemPageProps {
  item: ItemRef;
  bases: KnowledgeBase[];
  backLabel: string;
  position: { index: number; total: number } | null;
  onBack: () => void;
  onPrevious: (() => void) | null;
  onNext: (() => void) | null;
  /** A decision was made; the host shows `message` and moves on. */
  onResolved: (message: string) => void;
  onOpenBase: (id: string) => void;
  onOpenNotebook: (noteId: string) => void;
  onCreateBase: () => void;
  onNotify: (message: string) => void;
  onTitle: (title: string) => void;
  onEditStateChange?: (state: SourceEditState) => void;
  /** The open item went to Trash; the host offers Undo and moves on. */
  onTrashed?: (entry: TrashItem, workspaceId: string) => void;
}

async function loadItem(item: ItemRef): Promise<Loaded> {
  const key = itemKey(item);
  // Every action on this item belongs to the workspace that supplied its contents.
  const { workspaceId } = await knowledgeApi.workspaceBootstrap();
  if (item.type === "source") {
    const source = await knowledgeApi.source(item.id, workspaceId);
    return { key, type: "source", source, workspaceId };
  }
  const note = (await knowledgeApi.notes(undefined, undefined, { workspaceId })).find((candidate) => candidate.id === item.id);
  if (!note) throw new Error("This note no longer exists.");
  return { key, type: "note", note, workspaceId };
}

export function ItemPage(props: ItemPageProps) {
  const { item, onBack, onNext, onPrevious } = props;
  const key = itemKey(item);
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [edit, setEdit] = useState<SourceEditState | null>(null);
  const { onEditStateChange } = props;
  const reportEdit = useCallback((state: SourceEditState | null) => {
    setEdit((previous) => previous?.dirty === state?.dirty && previous?.saving === state?.saving ? previous : state);
    onEditStateChange?.(state ?? { dirty: false, saving: false });
  }, [onEditStateChange]);
  const protectDraft = Boolean(edit?.dirty || edit?.saving);

  useEffect(() => {
    if (!protectDraft) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = true;
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [protectDraft]);

  useEffect(() => {
    let active = true;
    setError(null);
    void loadItem(item).then((next) => {
      if (active) setLoaded(next);
    }).catch((reason: unknown) => {
      if (active) setError(reason instanceof Error ? reason.message : "This item could not be opened.");
    });
    return () => { active = false; };
    // `key` identifies the item; the object itself may be recreated by the host.
  }, [attempt, key]);

  const current = loaded?.key === key ? loaded : null;
  const trashing = useRef(false);
  const inTrash = current?.type === "source" && Boolean(current.source.trashedAt);
  const canTrash = Boolean(props.onTrashed) && (current?.type === "source" || current?.type === "note") && !inTrash;
  const trash = async () => {
    if (!current || trashing.current || !canLeaveNote(edit)) return;
    trashing.current = true;
    try {
      const entry = await moveToTrash({ kind: current.type, id: item.id, workspaceId: current.workspaceId });
      props.onTrashed?.(entry, current.workspaceId);
    } catch (reason) {
      props.onNotify(reason instanceof Error ? reason.message : "This item could not be moved to Trash.");
    } finally {
      trashing.current = false;
    }
  };
  const restore = async () => {
    if (current?.type !== "source") return;
    try {
      await restoreFromTrash({ kind: "source", id: item.id }, { workspaceId: current.workspaceId });
      const source = await knowledgeApi.source(item.id, current.workspaceId);
      setLoaded((previous) => previous === current ? { ...current, source } : previous);
      props.onNotify("Restored from Trash.");
    } catch (reason) {
      props.onNotify(reason instanceof Error ? reason.message : "This item could not be restored.");
    }
  };

  useEscape(onBack, !edit, "blur");
  useShortcut("mod+[", onBack, { enabled: !edit });
  useShortcut("j", () => onNext?.(), { enabled: !edit && Boolean(onNext) });
  useShortcut("k", () => onPrevious?.(), { enabled: !edit && Boolean(onPrevious) });
  // ⌘⌫ deletes text inside a field, so it only moves the item from outside one.
  useShortcut("mod+backspace", () => void trash(), { enabled: !edit && canTrash, allowInInputs: false });

  const guarded = (go: () => void) => () => {
    if (canLeaveNote(edit)) go();
  };
  const nav: ItemNavigation = {
    backLabel: props.backLabel,
    onBack: guarded(onBack),
    position: props.position,
    onPrevious: onPrevious && guarded(onPrevious),
    onNext: onNext && guarded(onNext),
    onTrash: canTrash ? () => void trash() : null,
  };

  if (error && !current) {
    return (
      <ItemLayout nav={nav} header={<header className="gx-item-header"><h1 className="gx-item-title">Couldn’t open this item</h1></header>}>
        <div className="gx-banner is-error" role="alert">
          <CircleAlert size={16} />
          <span><strong>{error}</strong><small>Your captures are safe. It may have been filed, archived or removed elsewhere.</small></span>
          <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => setAttempt((value) => value + 1)}><RotateCcw size={13} />Retry</button>
        </div>
      </ItemLayout>
    );
  }
  if (!current) return <ItemSkeleton nav={nav} />;
  if (current.type === "source" && current.source.trashedAt) {
    return (
      <ItemLayout nav={nav} header={<header className="gx-item-header"><h1 className="gx-item-title">{current.source.title}</h1></header>}>
        <div className="gx-banner" role="status">
          <Trash2 size={16} />
          <span><strong>This source is in Trash</strong><small>It stays out of Inbox, search and Ask until you restore it.</small></span>
          <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => void restore()}><RotateCcw size={13} />Restore</button>
        </div>
      </ItemLayout>
    );
  }

  const shared = { bases: props.bases, nav, onResolved: props.onResolved, onOpenBase: props.onOpenBase, onNotify: props.onNotify, onTitle: props.onTitle };
  if (current.type === "note") return <NoteItem key={current.key} note={current.note} {...shared} onOpenNotebook={props.onOpenNotebook} onCreateBase={props.onCreateBase} />;
  return <SourceItem key={current.key} source={current.source} workspaceId={current.workspaceId}
    {...shared} onCreateBase={props.onCreateBase} onEditStateChange={reportEdit} />;
}
