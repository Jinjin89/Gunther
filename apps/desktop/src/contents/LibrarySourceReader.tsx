import type { ContentsSource, ConversationCitation, SourceDetail } from "@gunther/contracts";
import { ArrowLeft, NotebookText, PenLine } from "lucide-react";
import { useId, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { createPortal } from "react-dom";
import { knowledgeApi } from "../api";
import { DetailsList, ItemHeader } from "../items/ItemLayout";
import { SOURCE_KIND_LABEL } from "../items/itemRef";
import { useNoteEditor, type SourceEditState, type UseNoteEditorOptions } from "../items/LibraryNoteEditor";
import { AnalysisNotice, buildDigestCitations, SourceContent, useSourceReading } from "../items/SourceReading";
import { announceSourceRefreshed, type UseSourceDetailResult } from "../items/useSourceDetail";
import { DigestCard } from "../items/views/DigestCard";
import { formatCombo, useShortcut, withShortcut } from "../shortcuts/shortcuts";
import { kindIcon } from "./ContentsRow";
import { addedOn, fileDetail, recordingLength } from "./contentsTree";

interface ReaderProps {
  sourceId: string;
  summary?: ContentsSource;
  detail: UseSourceDetailResult;
  workspaceId: string | null;
  onBack: () => void;
  onAsk: (question: string, submit: boolean) => void;
  onCite: (citations: ConversationCitation[], index: number) => void;
  onNotify: (message: string) => void;
  onEditStateChange: (state: SourceEditState | null) => void;
  onEditingChange?: (editing: boolean) => void;
  shortcutsBlocked: boolean;
  overlayOpen: boolean;
  trashPending: boolean;
}

function ReaderPage({ onBack, actionsRef, containerRef, children }: {
  onBack: () => void;
  actionsRef: (node: HTMLDivElement | null) => void;
  containerRef: RefObject<HTMLElement | null>;
  children: ReactNode;
}) {
  return <>
    <div className="library-middle-bar">
      <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={onBack}>
        <ArrowLeft size={14} />Back to chat
      </button>
      <div className="library-middle-bar-actions" ref={actionsRef} />
    </div>
    <article className="library-reading" aria-label="Source reader" ref={containerRef}>{children}</article>
  </>;
}

function InlineEditor({ actions, trashPending, onEditingChange, ...options }: UseNoteEditorOptions
  & Pick<ReaderProps, "onEditingChange" | "trashPending"> & { actions: HTMLDivElement | null }) {
  const editor = useNoteEditor(options);
  useLayoutEffect(() => {
    onEditingChange?.(true);
    return () => onEditingChange?.(false);
  }, [onEditingChange]);
  // Retain the hook's exact draft while no input or save action can reach it.
  if (trashPending) return <p role="status">Moving to Trash…</p>;
  return <>
    {actions && createPortal(editor.actions, actions)}
    <ItemHeader icon={NotebookText} tone="clay" kicker="Note" title={editor.draft.title}
      titleSlot={editor.titleInput} meta={editor.meta} />
    {editor.editorBody}
  </>;
}

function processingStatus(summary?: ContentsSource) {
  if (summary?.processing === "reading") return "Being read…";
  if (summary?.processing === "failed") return "Couldn’t be read";
  return null;
}

function LoadedSource({ source, detail, summary, workspaceId, onCite, onNotify, shortcutsBlocked,
  trashPending, actions, content, onEdit }: ReaderProps & {
    source: SourceDetail;
    actions: HTMLDivElement | null;
    content: HTMLDivElement | null;
    onEdit: () => void;
  }) {
  const [detailsOpen, setDetailsOpen] = useState(false);
  const [restoring, setRestoring] = useState(false);
  const contentHeadingId = useId();
  const reading = useSourceReading(source, {
    onRefresh: detail.refresh,
    onInspectCitation: (citation) => onCite([citation], 0),
  });
  const editable = reading.editable && !source.trashedAt && !trashPending;
  useShortcut(["e", "mod+e"], onEdit, { enabled: editable && !shortcutsBlocked, allowInInputs: false });

  const restore = async () => {
    setRestoring(true);
    try {
      await knowledgeApi.restoreFromTrash("source", source.id, workspaceId ? { workspaceId } : undefined);
      const refreshed = await detail.refresh().then(() => true, () => false);
      window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
      window.dispatchEvent(new CustomEvent("gunther:trash-updated"));
      announceSourceRefreshed(source.id);
      onNotify(refreshed ? "Restored from Trash." : "Restored from Trash. The source could not be refreshed.");
    } catch (reason) {
      onNotify(reason instanceof Error ? reason.message : "The source could not be restored.");
    } finally {
      setRestoring(false);
    }
  };
  return <>
    {actions && !source.trashedAt && createPortal(<>
      {reading.details.some(Boolean) && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm"
        aria-expanded={detailsOpen} onClick={() => setDetailsOpen(!detailsOpen)}>Details</button>}
      {editable && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={onEdit}
        title={`${withShortcut("Edit", "note-edit")} / ${formatCombo("mod+e")}`}><PenLine size={14} />Edit</button>}
    </>, actions)}
    <ItemHeader icon={reading.identity.icon} tone={reading.identity.tone} kicker={reading.kicker}
      title={source.title} meta={[...reading.meta, processingStatus(summary)]} />
    {source.trashedAt ? <div className="gx-banner" role="status">
      <span>This source is in Trash</span>
      <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={restoring || trashPending} onClick={() => void restore()}>Restore</button>
    </div> : <>
      {detailsOpen && <section className="library-reading-details" aria-label="Source details">
        <DetailsList rows={[...reading.details, { label: "Kind", value: SOURCE_KIND_LABEL[source.kind] }]} />
      </section>}
      <AnalysisNotice source={source} workspaceId={workspaceId} inline onNotify={onNotify}
        onUpdate={(analysis) => detail.setSource((current) => current === source ? { ...current, analysis: analysis ?? null } : current)} />
      {content && createPortal(<SourceContent omitDigest source={source} workspaceId={workspaceId} reading={reading}
        fallbackMediaType={summary?.mediaType ?? null} contentHeadingId={contentHeadingId} />, content)}
    </>}
  </>;
}

export function LibrarySourceReader(props: ReaderProps) {
  const { detail, summary, sourceId, workspaceId, onBack, onAsk, onCite, onNotify, onEditStateChange,
    onEditingChange, overlayOpen, shortcutsBlocked, trashPending } = props;
  const { source } = detail;
  const containerRef = useRef<HTMLElement>(null);
  const [editing, setEditing] = useState(false);
  // The loaded reading supplies actions and content on either side of the persistent digest.
  const [actions, setActions] = useState<HTMLDivElement | null>(null);
  const [content, setContent] = useState<HTMLDivElement | null>(null);
  const [digestEpoch, setDigestEpoch] = useState(0);
  const lastHash = useRef<string | null>(null);
  const hash = source?.contentHash;
  useLayoutEffect(() => {
    if (hash == null) return;
    if (lastHash.current !== null && lastHash.current !== hash) setDigestEpoch((epoch) => epoch + 1);
    lastHash.current = hash;
  }, [hash]);

  const onWritten = async () => {
    try {
      await detail.refresh();
      announceSourceRefreshed(sourceId);
    } catch { /* The detail hook keeps the current reading on a transient failure. */ }
  };
  const showEditor = editing && source && !source.trashedAt;
  return <ReaderPage onBack={onBack} actionsRef={setActions} containerRef={containerRef}>
    {showEditor ? <InlineEditor source={source} workspaceId={workspaceId} actions={actions} containerRef={containerRef}
      trashPending={trashPending} escapeEnabled={!shortcutsBlocked && !trashPending} shortcutsEnabled={!overlayOpen && !trashPending}
      onEditStateChange={onEditStateChange} {...(onEditingChange && { onEditingChange })}
      onCommit={detail.setSource} onClose={() => setEditing(false)} onNotify={onNotify} />
      : source ? <LoadedSource {...props} source={source} actions={actions} content={content} onEdit={() => setEditing(true)} />
      : summary && <ItemHeader icon={kindIcon[summary.kind]} tone="neutral" kicker={SOURCE_KIND_LABEL[summary.kind]}
        title={summary.title} meta={[addedOn(summary), fileDetail(summary), summary.durationSeconds ? recordingLength(summary.durationSeconds) : null,
          summary.host, processingStatus(summary)]} />}
    <div className="library-reading-digest" hidden={Boolean(showEditor || source?.trashedAt || detail.notFound || detail.error)}>
      <DigestCard key={`${sourceId}:${digestEpoch}`} sourceId={sourceId} {...(workspaceId == null ? {} : { workspaceId })}
        onWritten={onWritten} onAsk={onAsk} onCite={(digest, clicked) => {
          const identity = source ?? summary ?? { id: sourceId, title: "Source" };
          const { citations, index } = buildDigestCitations(identity, digest, clicked);
          onCite(citations, index);
        }} />
    </div>
    <div className="library-reading-content" ref={setContent} />
    {!source && (detail.notFound ? <p className="gx-item-empty-line">Source unavailable.</p>
      : detail.error ? <div className="gx-banner is-error" role="alert">
        <span>{detail.error}</span>
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={detail.retry}>Retry</button>
      </div> : <div className="gx-reading-skeleton" role="status" aria-label="Opening source"><b /><b /><b /><b /></div>)}
  </ReaderPage>;
}
