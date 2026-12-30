import type { ContentsSource, ConversationCitation, DigestCitation, SourceDetail, SourceDigest } from "@gunther/contracts";
import { AudioLines, Camera, FileText, Globe, NotebookText, Search, Table2, type LucideIcon } from "lucide-react";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { knowledgeApi, recordingAssetUrl, sourceAssetUrl } from "../api";
import { preloadMarkdownEditor } from "../components/markdown/MarkdownEditor";
import { countWords } from "../components/markdown/markdownEditing";
import { openSettings } from "../components/SettingsLayout";
import { AsideSection, formatDate, shortHash, type DetailRow, type IdentityTone } from "./ItemLayout";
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
import { announceSourceRefreshed } from "./useSourceDetail";
import { DigestCard } from "./views/DigestCard";
import { DocumentBody, useStructure } from "./views/DocumentView";
import { ImageBody } from "./views/ImageView";
import { PaperCard } from "./views/PaperCard";
import { ResearchBody, TextBody, WebBody } from "./views/ReaderViews";
import { RecordingBody } from "./views/RecordingView";
import { TableBody } from "./views/TableView";

export interface SourceReadingModel {
  view: SourceView;
  editable: boolean;
  identity: { icon: LucideIcon; tone: IdentityTone; label: string };
  kicker: string;
  meta: Array<string | null>;
  details: Array<DetailRow | null>;
  body: ReactNode;
  structureRevisionId: string | null;
}

const VIEW_IDENTITY: Record<SourceView, SourceReadingModel["identity"]> = {
  recording: { icon: AudioLines, tone: "rose", label: "Recording" },
  web: { icon: Globe, tone: "amber", label: "Web page" },
  research: { icon: Search, tone: "amber", label: "Web research" },
  document: { icon: FileText, tone: "blue", label: "Document" },
  image: { icon: Camera, tone: "violet", label: "Photo or scan" },
  table: { icon: Table2, tone: "green", label: "Table" },
  text: { icon: NotebookText, tone: "clay", label: "Note" },
};

export function useSourceReading(source: SourceDetail, { onRefresh, onInspectCitation }: {
  onRefresh: () => Promise<unknown>;
  onInspectCitation?: (citation: ConversationCitation) => void;
}): SourceReadingModel {
  const view = useMemo(() => source.canEditContent ? "text"
    : sourceView(source.kind, source.content, source.asset?.mediaType, Boolean(source.asset), source.recordingId),
  [source.canEditContent, source.kind, source.content, source.asset, source.recordingId]);
  const editable = source.canEditContent ?? (
    source.kind === "note" && view === "text" && !source.asset && !source.isDerived && !source.trashedAt && !source.webSnapshot
  );
  useEffect(() => {
    if (editable) preloadMarkdownEditor();
  }, [editable]);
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
  const revisionKey = [source.processing?.revisionId, source.contentHash, source.asset?.id].filter(Boolean).join(":") || null;
  const structure = useStructure(source.id, isFile, revisionKey);
  const manifest = structure.data?.document?.manifest;
  const file = useMemo(() => isFile ? parseFileContent(source.content, manifest) : null, [isFile, source.content, manifest]);
  const table = useMemo(() => (view === "table" ? parseDelimitedTable(source.content) : null), [source.content, view]);

  const text = useMemo(() => view === "text" ? {
    content: withoutRepeatedTitle(source.content, source.title),
    words: countWords(source.content),
  } : null, [view, source.content, source.title]);

  const created = formatDate(source.createdAt);
  let kicker = identity.label;
  let meta: Array<string | null> = [created];
  let details: Array<DetailRow | null> = [];
  let body: ReactNode;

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
    body = <RecordingBody
      parsed={recording}
      audioUrl={recording.recordingId ? recordingAssetUrl(recording.recordingId) : null}
      downloadName={`${source.title}.webm`}
      onTranscribed={() => { void onRefresh().then(() => announceSourceRefreshed(source.id)).catch(() => undefined); }}
    />;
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
      : <DocumentBody source={source} file={file} structure={structure} onInspectCitation={onInspectCitation} />;
  } else if (view === "table") {
    meta = [created, table ? `${table.rows.length.toLocaleString()} rows · ${table.header.length} columns` : null];
    details = [
      table ? { label: "Rows", value: table.rows.length.toLocaleString() } : null,
      table ? { label: "Columns", value: table.header.length } : null,
      { label: "Captured", value: formatDate(source.createdAt, true) },
    ];
    body = <TableBody content={source.content} />;
  } else if (text) {
    kicker = SOURCE_KIND_LABEL[source.kind];
    const { words } = text;
    meta = [created, `${words.toLocaleString()} ${words === 1 ? "word" : "words"}`];
    details = [{ label: "Captured", value: formatDate(source.createdAt, true) }, { label: "Length", value: `${words.toLocaleString()} words` }];
    body = <TextBody content={text.content} />;
  }

  return {
    view, editable, identity, kicker, meta, details, body,
    structureRevisionId: structure.data?.revisionId ?? null,
  };
}

export function buildDigestCitations(
  source: Pick<ContentsSource | SourceDetail, "id" | "title">,
  digest: SourceDigest,
  clicked: DigestCitation,
): { citations: ConversationCitation[]; index: number } {
  const byNumber = new Map(digest.keyPoints.flatMap((point) =>
    point.citations.map((citation) => [citation.number, citation] as const)));
  const citations = [...byNumber.values()].sort((a, b) => a.number - b.number);
  return {
    citations: citations.map((citation) => ({
      id: `${digest.revisionId}:${citation.blockId}`, sourceId: source.id, sourceTitle: source.title,
      assertionId: null, quote: citation.quote, locator: citation.locator, status: "provisional",
      confidence: 0, sourceRevisionId: digest.revisionId, blockId: citation.blockId, ref: citation.number,
    })),
    index: citations.findIndex((citation) => citation.number === clicked.number),
  };
}

export function SourceContent({
  source, workspaceId, reading, fallbackMediaType, onCite, contentHeadingId, omitDigest = false, ...digestActions
}: {
  source: SourceDetail;
  workspaceId?: string | null;
  reading: SourceReadingModel;
  fallbackMediaType?: string | null;
  omitDigest?: boolean;
  onWritten?: () => void;
  onCite?: (citations: ConversationCitation[], index: number) => void;
  onAsk?: (question: string, submit: boolean) => void;
  contentHeadingId?: string;
}) {
  const cite = onCite && ((digest: SourceDigest, clicked: DigestCitation) => {
    const mapped = buildDigestCitations(source, digest, clicked);
    onCite(mapped.citations, mapped.index);
  });
  // DocumentBody already shows the paper once the file has been read.
  const showPaper = reading.view !== "document" && (source.kind === "paper" || fallbackMediaType === "application/pdf");
  return <>
    {!omitDigest && <DigestCard
      key={source.contentHash ?? source.id}
      sourceId={source.id}
      {...(workspaceId == null ? {} : { workspaceId })}
      {...(cite ? { onCite: cite } : {})}
      {...digestActions}
    />}
    {showPaper && <PaperCard sourceId={source.id} revisionId={reading.structureRevisionId ?? source.processing?.revisionId ?? null} />}
    {contentHeadingId ? (
      <section aria-labelledby={contentHeadingId}>
        <h2 id={contentHeadingId} tabIndex={-1} className="library-reading-section-heading">Full content</h2>
        {reading.body}
      </section>
    ) : reading.body}
  </>;
}

export function AnalysisNotice({ source, workspaceId, onUpdate, onNotify, inline = false }: {
  source: SourceDetail;
  workspaceId?: string | null;
  onUpdate: (analysis: SourceDetail["analysis"]) => void;
  onNotify: (message: string) => void;
  inline?: boolean;
}) {
  const [retrying, setRetrying] = useState(false);
  const { analysis } = source;
  if (!analysis || analysis.state === "completed") return null;
  const canRetry = analysis.state === "failed" || analysis.state === "needs_model" || analysis.state === "cancelled";
  if (inline && !canRetry) return null;

  const retry = async () => {
    setRetrying(true);
    try {
      onUpdate(await knowledgeApi.retrySourceAnalysis(source.id, workspaceId == null ? undefined : { workspaceId }));
    } catch (reason) {
      onNotify(reason instanceof Error ? reason.message : "Analysis could not be retried.");
    } finally {
      setRetrying(false);
    }
  };

  const message = analysis.error ?? (analysis.state === "cancelled" ? "Analysis was cancelled."
    : analysis.state === "running" ? "Checking claims…" : "Waiting for Analysis…");
  const actions = <>
    {analysis.state === "needs_model" && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => openSettings("models")}>Open Settings</button>}
    {canRetry && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={retrying} onClick={() => void retry()}>Retry</button>}
  </>;
  if (inline) return <div className="gx-banner is-error" role="alert"><span>{message}</span>{actions}</div>;
  return (
    <AsideSection title="Analysis">
      <p role={canRetry ? "alert" : "status"}>{message}</p>
      {actions}
    </AsideSection>
  );
}
