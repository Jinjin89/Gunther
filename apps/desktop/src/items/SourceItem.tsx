import type { SourceDetail } from "@gunther/contracts";
import { ArrowRight, AudioLines, Camera, CircleAlert, FileText, Globe, LoaderCircle, NotebookText, PenLine, Search, Table2, type LucideIcon } from "lucide-react";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ApiRequestError, knowledgeApi, recordingAssetUrl, sourceAssetUrl } from "../api";
import type { KnowledgeBase } from "../atlas";
import { MarkdownEditor, preloadMarkdownEditor } from "../components/markdown/MarkdownEditor";
import { countWords } from "../components/markdown/markdownEditing";
import { openSettings } from "../components/SettingsLayout";
import { keyResultsChanged } from "../keyResults/events";
import { formatCombo, useEscape, useShortcut, withShortcut } from "../shortcuts/shortcuts";
import { ClaimsList, FileDecision, ReviewDecision, SettledDecision } from "./Decision";
import { AsideSection, DetailsList, formatDate, ItemHeader, ItemLayout, shortHash, type DetailRow, type IdentityTone, type ItemNavigation } from "./ItemLayout";
import { SOURCE_KIND_LABEL } from "./itemRef";
import {
  formatBytes,
  formatDuration,
  hostOf,
  mediaTypeLabel,
  parseDelimitedTable,
  parseFileContent,
  parseRecordingContent,
  parseResearchContent,
  parseWebContent,
  sourceView,
  withoutRepeatedTitle,
  type SourceView,
} from "./sourceContent";
import { DigestCard } from "./views/DigestCard";
import { DocumentBody, useStructure } from "./views/DocumentView";
import { ImageBody } from "./views/ImageView";
import { ResearchBody, TextBody, WebBody } from "./views/ReaderViews";
import { RecordingBody } from "./views/RecordingView";
import { TableBody } from "./views/TableView";

const VIEW_IDENTITY: Record<SourceView, { icon: LucideIcon; tone: IdentityTone; label: string }> = {
  recording: { icon: AudioLines, tone: "rose", label: "Recording" },
  web: { icon: Globe, tone: "amber", label: "Web page" },
  research: { icon: Search, tone: "amber", label: "Web research" },
  document: { icon: FileText, tone: "blue", label: "Document" },
  image: { icon: Camera, tone: "violet", label: "Photo or scan" },
  table: { icon: Table2, tone: "green", label: "Table" },
  text: { icon: NotebookText, tone: "clay", label: "Note" },
};

export interface SourceEditState {
  dirty: boolean;
  saving: boolean;
}

export function canLeaveNote(edit: SourceEditState | null) {
  if (edit?.saving) return false;
  return !edit?.dirty || window.confirm("Discard unsaved edits to this note?");
}

export interface SourceItemProps {
  source: SourceDetail;
  workspaceId: string;
  onEditStateChange: (state: SourceEditState | null) => void;
  bases: KnowledgeBase[];
  nav: ItemNavigation;
  onResolved: (message: string) => void;
  onOpenBase: (id: string) => void;
  onCreateBase: () => void;
  onNotify: (message: string) => void;
  onTitle: (title: string) => void;
}

export function SourceItem({ source: initial, workspaceId, onEditStateChange, bases, nav, onResolved, onOpenBase, onCreateBase, onNotify, onTitle }: SourceItemProps) {
  const [source, setSource] = useState(initial);
  const [editing, setEditing] = useState(false);
  const [retryingAnalysis, setRetryingAnalysis] = useState(false);
  useEffect(() => setSource(initial), [initial]);
  useEffect(() => onTitle(source.title), [onTitle, source.title]);
  useEffect(() => {
    if (editing) return;
    if (!source.recordingDurationPending && source.analysis?.state !== "queued" && source.analysis?.state !== "running") return;
    let alive = true;
    let timer: number;
    const check = async () => {
      try {
        const next = await knowledgeApi.source(source.id, workspaceId);
        if (alive) {
          setSource(next);
          if (next.assertionCount !== source.assertionCount) window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
        }
      } catch {
        if (alive) timer = window.setTimeout(() => void check(), 2500);
      }
    };
    timer = window.setTimeout(() => void check(), 2500);
    return () => { alive = false; window.clearTimeout(timer); };
  }, [source, editing, workspaceId]);

  const view = source.canEditContent ? "text" : sourceView(source.kind, source.content, source.asset?.mediaType, Boolean(source.asset), source.recordingId);
  const editable = source.canEditContent ?? (
    source.kind === "note" && view === "text" && !source.asset && !source.isDerived && !source.trashedAt && !source.webSnapshot
  );
  useEffect(() => {
    if (editable) preloadMarkdownEditor();
  }, [editable]);
  useShortcut(["e", "mod+e"], () => setEditing(true), { enabled: editable && !editing, allowInInputs: false });
  // Pasted text keeps the identity of the kind it was captured as.
  const identity = view === "text" && source.kind !== "note"
    ? { ...VIEW_IDENTITY[source.kind === "link" ? "web" : source.kind === "image" ? "image" : source.kind === "table" ? "table" : "document"], label: SOURCE_KIND_LABEL[source.kind] }
    : VIEW_IDENTITY[view];
  const recording = useMemo(
    () => view === "recording" ? parseRecordingContent(source.content, source) : null,
    [source, view],
  );
  const web = useMemo(() => (view === "web" ? parseWebContent(source.content) : null), [source.content, view]);
  const research = useMemo(() => (view === "research" ? parseResearchContent(source.content) : null), [source.content, view]);
  const isFile = view === "document" || view === "image";
  const structure = useStructure(source.id, isFile);
  const manifest = structure.data?.document?.manifest;
  const file = useMemo(() => isFile ? parseFileContent(source.content, manifest) : null, [isFile, source.content, manifest]);
  const table = useMemo(() => (view === "table" ? parseDelimitedTable(source.content) : null), [source.content, view]);

  const libraries = source.knowledgeBases ?? [];
  const pending = source.assertions.filter((assertion) => assertion.status === "provisional").length;
  const trusted = source.assertions.filter((assertion) => assertion.status === "verified").length;
  const state = !libraries.length ? "unfiled" : pending ? "review" : "settled";

  const refresh = async () => {
    const next = await knowledgeApi.source(source.id, workspaceId);
    // A summary or review started before a save may finish after it.
    setSource((current) => current === source ? next : current);
    return next;
  };

  const fileTo = async (baseId: string) => {
    try {
      await knowledgeApi.fileSource(source.id, baseId, { workspaceId });
      window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
      window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
      const base = bases.find((item) => item.id === baseId);
      onResolved(`Filed “${source.title}” into ${base?.title ?? "the library"}.${pending ? " Its suggestions wait in Inbox." : ""}`);
    } catch (reason) {
      onNotify(reason instanceof Error ? `Not filed: ${reason.message}` : "This source could not be filed.");
    }
  };

  const reviewAll = async (status: "verified" | "disputed") => {
    try {
      await knowledgeApi.updateSourceAssertionStatuses(source.id, {
        status,
        reason: status === "verified" ? "Accepted from the source page" : "Disputed from the source page",
      }, { workspaceId });
      window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
      onResolved(status === "verified" ? `Accepted ${pending} ${pending === 1 ? "claim" : "claims"} as trusted knowledge.` : "Claims kept as disputed evidence.");
    } catch (reason) {
      onNotify(reason instanceof Error ? reason.message : "The review decision could not be saved.");
    }
  };

  const reviewOne = async (id: string, status: "verified" | "disputed") => {
    try {
      await knowledgeApi.updateAssertionStatus(id, {
        status,
        reason: status === "verified" ? "Reviewed on the source page" : "Disputed on the source page",
      }, { workspaceId });
      await refresh();
      window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
    } catch (reason) {
      onNotify(reason instanceof Error ? reason.message : "The review decision could not be saved.");
    }
  };

  const retryAnalysis = async () => {
    setRetryingAnalysis(true);
    try {
      const analysis = await knowledgeApi.retrySourceAnalysis(source.id, { workspaceId });
      setSource((current) => current === source ? { ...current, analysis } : current);
    } catch (reason) {
      onNotify(reason instanceof Error ? reason.message : "Analysis could not be retried.");
    } finally {
      setRetryingAnalysis(false);
    }
  };
  const analysis = source.analysis;
  const canRetryAnalysis = analysis && (analysis.state === "failed" || analysis.state === "needs_model" || analysis.state === "cancelled");

  const created = formatDate(source.createdAt);
  if (editing) {
    return <LibraryNoteEditor
      source={source}
      workspaceId={workspaceId}
      nav={nav}
      onEditStateChange={onEditStateChange}
      onCommit={setSource}
      onClose={() => setEditing(false)}
      onNotify={onNotify}
    />;
  }

  let kicker = identity.label;
  let meta: Array<string | null> = [created];
  let details: Array<DetailRow | null> = [];
  let body;

  if (recording) {
    kicker = source.kind === "course" ? "Course recording" : "Recording";
    const words = recording.transcript.reduce((total, segment) => total + countWords(segment.text), 0);
    meta = [created, recording.durationSeconds ? formatDuration(recording.durationSeconds) : null, recording.moments.length ? `${recording.moments.length} marked ${recording.moments.length === 1 ? "moment" : "moments"}` : null];
    details = [
      recording.durationSeconds ? { label: "Length", value: formatDuration(recording.durationSeconds) } : null,
      { label: "Recorded", value: recording.capturedLabel ?? formatDate(source.createdAt, true) },
      { label: "Transcript", value: words ? `${words.toLocaleString()} words` : "None" },
      recording.terms.length ? { label: "Terms", value: recording.terms.slice(0, 4).join(", ") + (recording.terms.length > 4 ? "…" : "") } : null,
    ];
    body = <RecordingBody parsed={recording} audioUrl={recording.recordingId ? recordingAssetUrl(recording.recordingId) : null} downloadName={`${source.title}.webm`} onTranscribed={() => { void refresh().then(() => window.dispatchEvent(new CustomEvent("gunther:sources-updated"))).catch(() => undefined); }} />;
  } else if (web) {
    const host = hostOf(web.finalUrl ?? web.originalUrl);
    meta = [host, web.capturedAt ? `Captured ${formatDate(web.capturedAt)}` : created];
    details = [
      host ? { label: "Site", value: host } : null,
      web.originalUrl && web.finalUrl && web.originalUrl !== web.finalUrl ? { label: "Requested", value: web.originalUrl, title: web.originalUrl } : null,
      { label: "Captured", value: formatDate(web.capturedAt ?? source.createdAt, true) },
      web.httpStatus ? { label: "Response", value: `HTTP ${web.httpStatus}${web.contentType ? ` · ${web.contentType.split(";")[0]}` : ""}` } : null,
      web.sha256 ? { label: "Fingerprint", value: <code>{shortHash(web.sha256)}</code>, copy: web.sha256, title: `SHA-256 ${web.sha256}` } : null,
      source.webSnapshot ? { label: "Snapshot", value: <a className="gx-link" href={sourceAssetUrl(source.webSnapshot.assetId)} download>Download original</a> } : null,
    ];
    body = <WebBody web={web} />;
  } else if (research) {
    meta = [created, `${research.references.length} ${research.references.length === 1 ? "page" : "pages"} referenced`];
    details = [{ label: "Query", value: research.query }, { label: "Saved", value: formatDate(source.createdAt, true) }];
    body = <ResearchBody research={research} />;
  } else if (file && (view === "document" || view === "image")) {
    const asset = source.asset;
    const name = asset?.originalName ?? file.fileName;
    const type = mediaTypeLabel(asset?.mediaType ?? file.mediaType, name);
    const size = asset?.sizeBytes ?? file.sizeBytes;
    kicker = view === "image" ? "Photo or scan" : source.kind === "paper" ? "Paper" : "Document";
    meta = [created, type, size ? formatBytes(size) : null];
    details = [
      name ? { label: "File", value: name, title: name } : null,
      { label: "Type", value: type },
      size ? { label: "Size", value: formatBytes(size) } : null,
      file.ocrStatus ? { label: "Text recognition", value: `${file.ocrStatus}${file.ocrProvider ? ` · ${file.ocrProvider}` : ""}` } : null,
      file.processingNote ? { label: "Reading warning", value: file.processingNote } : null,
      (asset?.contentHash ?? file.sha256) ? { label: "Fingerprint", value: <code>{shortHash(asset?.contentHash ?? file.sha256!)}</code>, copy: asset?.contentHash ?? file.sha256!, title: "SHA-256 of the original file" } : null,
    ];
    body = view === "image"
      ? <ImageBody source={source} file={file} structure={structure} />
      : <DocumentBody source={source} file={file} structure={structure} />;
  } else if (view === "table") {
    meta = [created, table ? `${table.rows.length.toLocaleString()} rows · ${table.header.length} columns` : null];
    details = [
      table ? { label: "Rows", value: table.rows.length.toLocaleString() } : null,
      table ? { label: "Columns", value: table.header.length } : null,
      { label: "Captured", value: formatDate(source.createdAt, true) },
    ];
    body = <TableBody content={source.content} />;
  } else {
    kicker = SOURCE_KIND_LABEL[source.kind];
    const words = countWords(source.content);
    meta = [created, `${words.toLocaleString()} ${words === 1 ? "word" : "words"}`];
    details = [{ label: "Captured", value: formatDate(source.createdAt, true) }, { label: "Length", value: `${words.toLocaleString()} words` }];
    body = <TextBody content={withoutRepeatedTitle(source.content, source.title)} />;
  }

  const aside = (
    <>
      {analysis && analysis.state !== "completed" && <AsideSection title="Analysis">
        <p role={canRetryAnalysis ? "alert" : "status"}>{analysis.error ?? (analysis.state === "cancelled" ? "Analysis was cancelled." : analysis.state === "running" ? "Checking claims…" : "Waiting for Analysis…")}</p>
        {analysis.state === "needs_model" && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => openSettings("models")}>Open Settings</button>}
        {canRetryAnalysis && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={retryingAnalysis} onClick={() => void retryAnalysis()}>Retry</button>}
      </AsideSection>}
      {state === "unfiled" && <FileDecision bases={bases} what="source" onFile={fileTo} onCreateBase={onCreateBase} />}
      {state === "review" && <ReviewDecision base={libraries[0] ?? null} known={bases.find((base) => base.id === libraries[0]?.id)} pending={pending} onOpenBase={onOpenBase} onDecide={reviewAll} />}
      {state === "settled" && (
        <SettledDecision bases={bases} knowledgeBases={libraries} onOpenBase={onOpenBase}>
          {source.assertions.length > 0 && <p className="gx-decision-note">{trusted} of {source.assertions.length} extracted {source.assertions.length === 1 ? "claim is" : "claims are"} trusted.</p>}
          {nav.onNext && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={nav.onNext}>Next item<ArrowRight size={13} /></button>}
        </SettledDecision>
      )}
      {source.assertions.length > 0 && (
        <AsideSection title={pending ? `Suggested claims · ${pending} to review` : "Extracted claims"}>
          <ClaimsList assertions={source.assertions} onDecide={reviewOne} />
        </AsideSection>
      )}
      <AsideSection title="Details">
        <DetailsList rows={[...details, { label: "Kind", value: SOURCE_KIND_LABEL[source.kind] }]} />
      </AsideSection>
    </>
  );

  return (
    <ItemLayout
      nav={nav}
      actions={editable && (
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => setEditing(true)}
          title={`${withShortcut("Edit", "note-edit")} / ${formatCombo("mod+e")}`}>
          <PenLine size={14} />Edit
        </button>
      )}
      header={<ItemHeader icon={identity.icon} tone={identity.tone} kicker={kicker} title={source.title} meta={meta} />}
      aside={aside}
    >
      {/* Written after the capture is read; a placeholder title may change with it. */}
      <DigestCard key={source.contentHash} sourceId={source.id} workspaceId={workspaceId} onWritten={() => { void refresh().catch(() => undefined); }} />
      {body}
    </ItemLayout>
  );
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

interface LibraryNoteEditorProps extends Pick<SourceItemProps, "source" | "workspaceId" | "nav" | "onEditStateChange" | "onNotify"> {
  onCommit: (updated: SourceDetail) => void;
  onClose: () => void;
}

function LibraryNoteEditor({ source, workspaceId, nav, onEditStateChange, onCommit, onClose, onNotify }: LibraryNoteEditorProps) {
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

  useLayoutEffect(() => {
    // The host can compare snapshots before opening a note created asynchronously.
    onEditStateChange({ dirty, saving });
  }, [dirty, saving, draft, onEditStateChange]);
  useLayoutEffect(() => () => onEditStateChange(null), [onEditStateChange]);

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
        ? await knowledgeApi.source(base.id, workspaceId)
        : await knowledgeApi.updateSourceContent(base.id, {
          title,
          content: submitted.content,
          expectedContentHash: base.contentHash ?? "",
          expectedTitle: base.title,
        }, { workspaceId });
      onCommit(updated);
      // Keep any last editor change delivered while the inputs were being disabled.
      if (latest.current === submitted) onClose();
      else {
        setBase(updated);
        setError(null);
      }
      if (reload) return;
      window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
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
  useEscape(cancel);
  useShortcut("mod+s", save);
  useShortcut("mod+e", togglePreview);

  const libraryCount = base.knowledgeBases?.length ?? 0;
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
  const titleSlot = <input
    className="gx-item-title is-editable"
    aria-label="Note title"
    value={draft.title}
    onChange={(event) => change({ title: event.target.value })}
    disabled={saving}
    placeholder="Note title"
  />;

  return (
    <ItemLayout
      nav={nav}
      actions={actions}
      header={<ItemHeader
        icon={NotebookText} tone="clay" kicker="Note" title={draft.title} titleSlot={titleSlot}
        meta={[
          libraryCount > 0 ? "Saving creates a new revision and updates search, the summary and Key Results." : null,
          libraryCount > 1 ? `Changes apply to all ${libraryCount} libraries.` : null,
        ]}
      />}
    >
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
          onEscape={cancel}
        />
      )}
    </ItemLayout>
  );
}
