import { Fragment, useCallback, useEffect, useId, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { DndContext, KeyboardSensor, PointerSensor, closestCenter, pointerWithin, useSensor, useSensors, type CollisionDetection, type DragEndEvent, type DragMoveEvent, type DragStartEvent } from "@dnd-kit/core";
import { ChevronDown, ChevronRight, ChevronsDownUp, ChevronsUpDown, Plus, Search, X } from "lucide-react";
import type { ContentsItemRef, LibraryContents as Contents, TrashItem } from "@gunther/contracts";
import { persistentStorage } from "../persistentStorage";
import { ApiRequestError, knowledgeApi } from "../api";
import { moveToTrash } from "../trash/trash";
import { applyMove, buildTree, dropTarget, findSource, naturalOrder, nodeRef, sourcesIn, subtreeStats, visibleRows, type ContentsNode, type ContentsRow, type DropPosition } from "./contentsTree";
import { EmptyRow, ScopeTick, SectionRow, SourceRow, UnplacedRow, type DropMark } from "./ContentsRow";
import { allSources, type SourceSelection } from "./sourceScope";
import { MovePicker } from "./MovePicker";
import { SectionSuggestions } from "./SectionPanels";
import { isImeEvent } from "../shortcuts/ime";
import "./contents.css";

const message = (reason: unknown, fallback: string) => reason instanceof Error ? reason.message : fallback;
const plural = (count: number, word: string) => `${count.toLocaleString()} ${word}${count === 1 ? "" : "s"}`;
const SUGGEST_FROM = 6;
const POLL_MS = 2500;

type SourceRename = { id: string; kind: "source"; expectedTitle: string; workspaceId: string | null | undefined };
type InlineEdit = SourceRename | { id: string; kind: "section"; fresh: boolean };
type Picker = { mode: "move"; moving: ContentsItemRef[] } | { mode: "add"; section: { id: string; title: string } };
type SectionNode = Extract<ContentsNode, { type: "section" }>;

// Rows are stacked without gaps, so the pointer is always over one; fall back to the
// nearest centre when it is not.
const collide: CollisionDetection = (args) => {
  const hits = pointerWithin(args);
  return hits.length > 0 ? hits : closestCenter(args);
};

const readCollapsed = (baseId: string): Set<string> => {
  try {
    const raw = JSON.parse(persistentStorage.getItem(`gunther:contents-collapsed:${baseId}`) ?? "[]") as unknown;
    return new Set(Array.isArray(raw) ? raw.filter((item): item is string => typeof item === "string") : []);
  } catch { return new Set(); }
};

export function SourceTree({ baseId, workspaceId, contents, onContents, loadFailed, onLoadFailedChange, selection, selectedIds,
  onScope, activeSourceId, onSource, onBeforeRename, onBeforeTrash, onPendingTrashChange, onTrashed, open, onOpenChange }: {
  baseId: string;
  workspaceId?: string | null;
  contents: Contents | null;
  onContents: (contents: Contents | null) => void;
  loadFailed: boolean;
  onLoadFailedChange: (failed: boolean) => void;
  selection: SourceSelection;
  selectedIds: string[];
  onScope: (selection: SourceSelection) => void;
  activeSourceId: string | null;
  onSource: (id: string) => void;
  onBeforeRename?: (id: string) => boolean;
  onBeforeTrash?: (id: string) => boolean;
  onPendingTrashChange?: (id: string, pending: boolean) => void;
  onTrashed: (entry: TrashItem, boundWorkspaceId?: string) => void;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const bodyId = useId();
  const [error, setError] = useState("");
  const [collapsed, setCollapsed] = useState<Set<string>>(() => readCollapsed(baseId));
  const [filter, setFilter] = useState("");
  const [editing, setEditing] = useState<InlineEdit | null>(null);
  const [conflict, setConflict] = useState<{ id: string; title: string } | null>(null);
  const [picker, setPicker] = useState<Picker | null>(null);
  const [noteSection, setNoteSection] = useState<string | null>(null);
  const [suggesting, setSuggesting] = useState(false);
  const [dragging, setDragging] = useState<ContentsItemRef | null>(null);
  const [drop, setDrop] = useState<DropMark | null>(null);
  // Where the pointer is while dragging: the chip follows it, and it decides above/below.
  const [pointer, setPointer] = useState<{ x: number; y: number } | null>(null);
  const pointerRef = useRef<{ x: number; y: number } | null>(null);
  useEffect(() => {
    if (!dragging) return;
    const follow = (event: PointerEvent) => {
      pointerRef.current = { x: event.clientX, y: event.clientY };
      setPointer(pointerRef.current);
    };
    window.addEventListener("pointermove", follow, true);
    return () => window.removeEventListener("pointermove", follow, true);
  }, [dragging]);
  const contentsRef = useRef<Contents | null>(null);
  const trashing = useRef(new Set<string>());
  contentsRef.current = contents;

  const tree = useMemo(() => buildTree(contents ?? { sections: [], placements: [], sources: [] }), [contents]);
  const filtering = filter.trim() !== "";
  const rows = useMemo(() => visibleRows(tree, collapsed, filter), [tree, collapsed, filter]);
  const selected = new Set(selectedIds);
  const check = (ids: string[], checked: boolean) => {
    const next = new Set(selectedIds);
    for (const id of ids) {
      if (checked) next.add(id); else next.delete(id);
    }
    onScope({ mode: "selected", sourceIds: [...next] });
  };
  const only = (ids: string[]) => onScope({ mode: "selected", sourceIds: [...new Set(ids)] });

  const readContents = useCallback(async () => {
    try {
      const next = await knowledgeApi.contents(baseId);
      onLoadFailedChange(false);
      return next;
    } catch (reason) {
      onLoadFailedChange(true);
      throw reason;
    }
  }, [baseId, onLoadFailedChange]);
  const load = useCallback(() => readContents().then(onContents, () => undefined), [onContents, readContents]);

  useEffect(() => {
    void load();
    const refresh = () => void load();
    window.addEventListener("gunther:sources-updated", refresh);
    window.addEventListener("gunther:topics-updated", refresh);
    return () => { window.removeEventListener("gunther:sources-updated", refresh); window.removeEventListener("gunther:topics-updated", refresh); };
  }, [baseId, load]);

  // Sources still being read change on their own: look again until they are done.
  const reading = contents?.sources.some((source) => source.processing === "reading" || source.durationPending) ?? false;
  useEffect(() => {
    if (!reading) return;
    const timer = window.setTimeout(() => void load(), POLL_MS);
    return () => window.clearTimeout(timer);
  }, [reading, contents, load]);

  const remember = (next: Set<string>) => {
    setCollapsed(next);
    persistentStorage.setItem(`gunther:contents-collapsed:${baseId}`, JSON.stringify([...next]));
  };
  const toggle = (id: string) => { const next = new Set(collapsed); if (!next.delete(id)) next.add(id); remember(next); };
  const expand = (ids: string[]) => {
    if (!ids.some((id) => collapsed.has(id))) return;
    const next = new Set(collapsed);
    for (const id of ids) next.delete(id);
    remember(next);
  };
  const withChildren = [...tree.sections.values()].filter((node) => node.children.some((child) => child.type === "section" || child.type === "source"));
  const anyOpen = withChildren.some((node) => !collapsed.has(node.id));
  const toggleAll = () => remember(anyOpen ? new Set(withChildren.map((node) => node.id)) : new Set());

  /** Show the result at once, ask the server, then take the server's word; on failure put the rows back. */
  const change = async (optimistic: Contents | null, call: () => Promise<Contents>) => {
    const before = contentsRef.current;
    if (optimistic) onContents(optimistic);
    setError("");
    try {
      onContents(await call());
    } catch (reason) {
      if (before) onContents(before);
      setError(message(reason, "That change could not be saved."));
    }
  };
  const move = (items: ContentsItemRef[], parentId: string | null, index: number | null) => {
    const now = contentsRef.current;
    if (!now || items.length === 0) return Promise.resolve();
    if (parentId) expand([parentId]);
    return change(applyMove(now, { items, parentId, index }), () => knowledgeApi.moveContents(baseId, { items, parentId, index }));
  };

  const addSection = async (parentId: string | null) => {
    setError("");
    try {
      const created = await knowledgeApi.saveTopic(baseId, { title: "New section", description: "", parentId });
      if (parentId) expand([parentId]);
      await load();
      setEditing({ id: created.id, kind: "section", fresh: true });
    } catch (reason) { setError(message(reason, "The section could not be added.")); }
  };
  const saveSection = async (id: string, patch: { title?: string; description?: string }) => {
    const section = contentsRef.current?.sections.find((item) => item.id === id);
    setEditing(null);
    if (!section) return;
    const title = patch.title ?? section.title;
    const description = patch.description ?? section.description;
    if (section.title === title && section.description === description) return;
    const now = contentsRef.current!;
    onContents({ ...now, sections: now.sections.map((item) => item.id === id ? { ...item, title, description } : item) });
    try {
      await knowledgeApi.saveTopic(baseId, { title, description, parentId: section.parentId, version: section.version }, id);
    } catch (reason) { setError(message(reason, "The section could not be saved.")); }
    await load();
  };
  const beginRename = (id: string, expectedTitle: string) => {
    if (onBeforeRename && !onBeforeRename(id)) return;
    setEditing({ id, kind: "source", expectedTitle, workspaceId });
  };
  const renameSource = async ({ id, expectedTitle, workspaceId: startedIn }: SourceRename, title: string) => {
    setEditing(null);
    if (!title || title === expectedTitle) return;
    if (workspaceId === null || workspaceId !== startedIn) {
      setError("Workspace is unavailable.");
      return;
    }
    setError("");
    try {
      await knowledgeApi.renameSource(id, title, workspaceId ? { expectedTitle, workspaceId } : { expectedTitle });
      setConflict((pending) => pending?.id === id ? null : pending);
      // Both the Contents row and an open reader need the committed title.
      window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
    } catch (reason) {
      if (reason instanceof ApiRequestError && reason.status === 409) {
        setConflict({ id, title });
        await load();
      } else {
        setError(message(reason, "The source could not be renamed."));
      }
    }
  };
  const cancelEdit = async () => {
    const was = editing;
    setEditing(null);
    if (was?.kind === "section" && was.fresh) await change(null, () => knowledgeApi.deleteSection(baseId, was.id));
  };
  const sortSection = (node: SectionNode) => {
    const now = contentsRef.current;
    if (!now || node.children.length < 2) return;
    const children = naturalOrder(node.children).map(nodeRef);
    void change(applyMove(now, { items: children, parentId: node.id, index: 0 }), () => knowledgeApi.orderContents(baseId, { parentId: node.id, children }));
  };
  const trashSource = async (id: string) => {
    if (trashing.current.has(id)) return;
    const boundWorkspaceId = workspaceId;
    if (boundWorkspaceId === null) {
      setError("Workspace is unavailable.");
      return;
    }
    if (onBeforeTrash && !onBeforeTrash(id)) return;
    trashing.current.add(id);
    setError("");
    try {
      onPendingTrashChange?.(id, true);
      const entry = await moveToTrash(boundWorkspaceId ? { kind: "source", id, workspaceId: boundWorkspaceId } : { kind: "source", id });
      if (boundWorkspaceId) onTrashed(entry, boundWorkspaceId);
      else onTrashed(entry);
    } catch (reason) {
      setError(message(reason, "This source could not be moved to Trash."));
    } finally {
      trashing.current.delete(id);
      onPendingTrashChange?.(id, false);
    }
  };

  const navigable = rows.filter((row) => row.type === "section" || row.type === "source");
  const focusRow = (row: ContentsRow | undefined) => {
    if (row) document.querySelector<HTMLElement>(`[data-focus="${CSS.escape(row.key)}"]`)?.focus();
  };
  const keys = (event: KeyboardEvent) => {
    const key = (event.target as HTMLElement).dataset?.focus;
    if (!key) return;
    const at = navigable.findIndex((row) => row.key === key);
    const row = navigable[at];
    if (!row) return;
    if (event.key === "ArrowDown") { event.preventDefault(); focusRow(navigable[at + 1]); }
    else if (event.key === "ArrowUp") { event.preventDefault(); focusRow(navigable[at - 1]); }
    else if (event.key === "ArrowRight" && row.type === "section") {
      event.preventDefault();
      if (row.collapsed) toggle(row.id); else focusRow(navigable[at + 1]?.parentId === row.id ? navigable[at + 1] : undefined);
    } else if (event.key === "ArrowLeft") {
      event.preventDefault();
      if (row.type === "section" && !row.collapsed) toggle(row.id);
      else if (row.parentId) focusRow(navigable.find((item) => item.type === "section" && item.id === row.parentId));
    }
  };

  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 6 } }), useSensor(KeyboardSensor));
  const carried = (key: string): ContentsItemRef | null => {
    const row = rows.find((item) => item.key === key);
    if (!row || (row.type !== "section" && row.type !== "source")) return null;
    return { kind: row.type, id: row.id };
  };
  const place = (event: DragMoveEvent | DragEndEvent, item: ContentsItemRef) => {
    const over = event.over;
    const row = over && rows.find((item) => item.key === over.id);
    if (!over || !row) return null;
    const rect = over.rect;
    const box = event.active.rect.current.translated;
    const y = pointerRef.current?.y ?? (box ? box.top + box.height / 2 : rect.top + rect.height / 2);
    const fraction = rect.height > 0 ? (y - rect.top) / rect.height : 0.5;
    const position: DropPosition = row.type === "unplaced" || row.type === "empty" ? "on" : row.type === "section" ? (fraction < 0.25 ? "before" : "on") : (fraction < 0.5 ? "before" : "after");
    return { row, position, target: dropTarget(tree, rows, row.key, position, [item]) };
  };
  const onDragStart = (event: DragStartEvent) => {
    const start = event.activatorEvent;
    pointerRef.current = start instanceof MouseEvent ? { x: start.clientX, y: start.clientY } : null;
    setPointer(pointerRef.current);
    setDragging(carried(String(event.active.id)));
  };
  const markDrop = (event: DragMoveEvent) => {
    const found = dragging ? place(event, dragging) : null;
    setDrop(found ? { key: found.row.key, position: found.position, allowed: found.target !== null } : null);
  };
  const onDragEnd = (event: DragEndEvent) => {
    const item = carried(String(event.active.id));
    const found = item ? place(event, item) : null;
    setDragging(null); setDrop(null); setPointer(null); pointerRef.current = null;
    if (item && found?.target) void move([item], found.target.parentId, found.target.index);
  };
  const stopDrag = () => { setDragging(null); setDrop(null); setPointer(null); pointerRef.current = null; };

  const unplacedPapers = tree.unplaced.filter((source) => source.kind === "paper").length;
  const sectionActions = (node: SectionNode) => ({
    onAddSubsection: () => void addSection(node.id),
    onRename: () => setEditing({ id: node.id, kind: "section", fresh: false }),
    onAddSources: () => setPicker({ mode: "add", section: { id: node.id, title: node.section.title } }),
    onSort: () => sortSection(node),
    onMove: () => setPicker({ mode: "move", moving: [{ kind: "section", id: node.id }] }),
    onEditNote: () => setNoteSection(node.id),
    onDelete: () => {
      const { sections, sources } = subtreeStats(node);
      const children = sections ? ` and its ${plural(sections, "sub-section")}` : "";
      const unplaced = sources ? ` Move ${plural(sources, "source")} to Not placed yet.` : "";
      if (window.confirm(`Delete “${node.section.title}”${children}?${unplaced}`)) {
        void change(null, () => knowledgeApi.deleteSection(baseId, node.id));
      }
    },
  });

  return <section className={`contents${open ? "" : " is-collapsed"}`} aria-label="Sources">
    <header className="contents-section-header">
      <button type="button" className="contents-section-title" aria-expanded={open} aria-controls={bodyId} onClick={() => onOpenChange(!open)}>
        {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}<span>Sources</span>
      </button>
      {open && withChildren.length > 0 && !filtering && <button type="button" className="contents-icon-btn" aria-label={anyOpen ? "Collapse all" : "Expand all"} title={anyOpen ? "Collapse all" : "Expand all"} onClick={toggleAll}>
        {anyOpen ? <ChevronsDownUp size={15} /> : <ChevronsUpDown size={15} />}
      </button>}
      {open && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" aria-label="Add section" onClick={() => void addSection(null)}><Plus size={13} />Section</button>}
    </header>
    <div className="contents-body" id={bodyId} hidden={!open}>
      <div className="contents-top">
        <label className="contents-filter"><Search size={14} />
          <input value={filter} placeholder="Filter contents" aria-label="Filter contents" onChange={(event) => setFilter(event.target.value)} onKeyDown={(event) => { if (event.key === "Escape" && !isImeEvent(event) && filter) { event.stopPropagation(); setFilter(""); } }} />
          {filter && <button type="button" aria-label="Clear filter" onClick={() => setFilter("")}><X size={13} /></button>}
        </label>
      {conflict && <p role="alert" className="contents-error">
        The source changed while you were renaming it. Choose Rename again to review “{conflict.title}”.
        <button type="button" aria-label="Discard proposed name" onClick={() => setConflict(null)}><X size={13} /></button>
      </p>}
      {error && <p role="alert" className="contents-error">{error}<button type="button" aria-label="Dismiss" onClick={() => setError("")}><X size={13} /></button></p>}
      <label className="contents-scope">
        <ScopeTick label="All sources" checked={selection.mode === "all"} mixed={selection.mode === "selected" && selected.size > 0}
          onCheck={(checked) => onScope(checked ? allSources : { mode: "selected", sourceIds: [] })} />
        <span>All sources</span><small>{contents?.sources.length ?? ""}</small>
      </label>
      {contents && selection.mode === "selected" && selected.size === 0 && <p id="empty-source-scope" className="contents-loading" role="status">Select at least one source</p>}
      </div>
      <div className="contents-scroll">
      {!contents && <p className="contents-loading">{loadFailed ? "Sources could not be loaded." : "Loading sources…"}</p>}
      {contents?.sources.length === 0 && <p className="contents-loading">No sources yet.</p>}
      {contents && filtering && rows.length === 0 && <p className="contents-loading">No sources match “{filter.trim()}”.</p>}
      <DndContext sensors={sensors} collisionDetection={collide} onDragStart={onDragStart} onDragMove={markDrop} onDragOver={markDrop} onDragEnd={onDragEnd} onDragCancel={stopDrag}>
        <div className="contents-list" onKeyDown={keys}>
          {rows.map((row) => {
            const mark = drop?.key === row.key ? drop : null;
            if (row.type === "unplaced") {
              return <Fragment key={row.key}>
                <UnplacedRow row={row} drop={mark} onSuggest={unplacedPapers >= SUGGEST_FROM && !filtering ? () => setSuggesting((value) => !value) : null} />
                {suggesting && <SectionSuggestions baseId={baseId} onCreated={() => void load()} onClose={() => setSuggesting(false)} />}
              </Fragment>;
            }
            if (row.type === "empty") {
              const node = tree.sections.get(row.id);
              return <EmptyRow key={row.key} row={row} drop={mark} onAddSubsection={() => void addSection(row.id)}
                onAddSources={() => setPicker({ mode: "add", section: { id: row.id, title: node?.section.title ?? "" } })} />;
            }
            if (row.type === "source") {
              const source = row.source;
              if (!source) return null;
              const rename = editing?.kind === "source" && editing.id === row.id ? editing : null;
              const pending = conflict?.id === row.id ? conflict : null;
              const displayRow = rename && pending ? { ...row, source: { ...source, title: pending.title } } : row;
              return <SourceRow key={row.key} row={displayRow} dragDisabled={filtering} drop={mark}
                current={activeSourceId === row.id} checked={selected.has(row.id)}
                editing={Boolean(rename)}
                onSelect={() => onSource(row.id)} onCheck={(checked) => check([row.id], checked)} onOnly={() => only([row.id])}
                onRename={() => beginRename(source.id, source.title)}
                onSave={(title) => { if (rename) void renameSource(rename, title); }}
                onCancel={() => { setEditing(null); if (pending) setConflict(null); }}
                onMove={() => setPicker({ mode: "move", moving: [{ kind: "source", id: row.id }] })}
                onTakeOut={() => void move([{ kind: "source", id: row.id }], null, null)}
                onTrash={() => void trashSource(row.id)} />;
            }
            const node = tree.sections.get(row.id);
            if (!node) return null;
            const ids = sourcesIn(node).map((item) => item.id);
            const checked = ids.length > 0 && ids.every((id) => selected.has(id));
            return <Fragment key={row.key}>
              <SectionRow row={row} dragDisabled={filtering} drop={mark}
                editing={editing?.kind === "section" && editing.id === row.id}
                sourceCount={ids.length}
                scope={{ checked, mixed: !checked && ids.some((id) => selected.has(id)), disabled: !ids.length, onCheck: (value) => check(ids, value), onOnly: () => only(ids) }}
                actions={sectionActions(node)}
                onToggle={() => toggle(row.id)}
                onSave={(title) => void saveSection(row.id, { title })}
                onCancel={() => void cancelEdit()} />
              {noteSection === row.id && <form className="contents-note-edit" onSubmit={(event) => {
                event.preventDefault();
                const description = String(new FormData(event.currentTarget).get("note") ?? "").trim();
                setNoteSection(null);
                void saveSection(row.id, { description });
              }}>
                <textarea aria-label="Section note" name="note" defaultValue={node.section.description} autoFocus />
                <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => setNoteSection(null)}>Cancel</button>
                <button type="submit" className="gx-btn gx-btn-primary gx-btn-sm">Save note</button>
              </form>}
            </Fragment>;
          })}
        </div>
        {dragging && pointer && createPortal(<div className="contents-drag-chip" style={{ left: pointer.x + 14, top: pointer.y + 10 }}>{dragTitle(tree, dragging)}</div>, document.body)}
      </DndContext>
      </div>
    </div>

    {picker && <MovePicker tree={tree} onClose={() => setPicker(null)} {...(picker.mode === "move"
      ? { mode: "move" as const, moving: picker.moving, onChoose: (parentId: string | null) => { setPicker(null); void move(picker.moving, parentId, null); } }
      : { mode: "add" as const, section: picker.section, onAdd: (ids: string[]) => { setPicker(null); void move(ids.map((id) => ({ kind: "source" as const, id })), picker.section.id, null); } })} />}
  </section>;
}

function dragTitle(tree: ReturnType<typeof buildTree>, ref: ContentsItemRef) {
  if (ref.kind === "section") return tree.sections.get(ref.id)?.section.title ?? "Section";
  return findSource(tree, ref.id)?.title ?? "Source";
}
