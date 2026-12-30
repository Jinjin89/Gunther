import type { ConversationCitation, ContentBlock, SourceDetail } from "@gunther/contracts";
import { ArrowLeft, ArrowUpLeft, ArrowUpRight, ChevronLeft, ChevronRight, Globe2, Rss } from "lucide-react";
import { createContext, lazy, Suspense, useContext, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { knowledgeApi, sourceAssetUrl } from "../../api";
import { hostOf } from "../../items/sourceContent";
import { evidenceLocator, sourceKindMeta, SourceKindMark } from "../../pages/EvidencePrimitives";
import { webFindOf, type WebFindImports } from "../../pages/useImportWebFind";
import { citationKind, isDerivedSource, isExternalCitation, isFeedCitation, isWebCitation } from "./citationKind";
import { RunReceiptDetail } from "./RunReceiptDetail";
import { WebFindActions } from "./WebFindActions";
import "../../design/evidence.css";

const PdfViewer = lazy(() => import("./PdfViewer"));
const CONTEXT_BEFORE = 3;
const CONTEXT_AFTER = 4;
const CONTEXT_STEP = 6;
const PASSAGE_CHIP_LIMIT = 5;
// Keep the preview to a short reading excerpt in the Inspector.
const PASSAGE_PREVIEW_LIMIT = 320;

export const AnswerCitationNavigation = createContext<{
  detailIndex: number | undefined;
  showInAnswer: (index: number) => void;
} | null>(null);

export function ShowInAnswerButton({ index }: { index?: number }) {
  const navigation = useContext(AnswerCitationNavigation);
  const target = index ?? navigation?.detailIndex;
  if (!navigation || target === undefined) return null;
  return <button type="button" className="gx-link gx-show-in-answer" onClick={() => navigation.showInAnswer(target)}>
    <ArrowUpLeft size={14} aria-hidden />Show in answer
  </button>;
}

function uniqueQuoteMatch(text: string, quote: string): number | null {
  if (!quote.trim() || quote.length >= text.length) return null;
  const at = text.indexOf(quote);
  return at >= 0 && text.indexOf(quote, at + 1) === -1 ? at : null;
}

/** Mark a verbatim quote when its position can be determined from the text. */
function Marked({ text, quote }: { text: string; quote: string }) {
  const at = uniqueQuoteMatch(text, quote);
  if (at === null) return <>{text}</>;
  return <>{text.slice(0, at)}<mark>{quote}</mark>{text.slice(at + quote.length)}</>;
}

function previewPassage(text: string) {
  let boundary = PASSAGE_PREVIEW_LIMIT;
  if (typeof Intl.Segmenter === "function") {
    boundary = new Intl.Segmenter(undefined, { granularity: "word" }).segment(text).containing(boundary)?.index ?? boundary;
  } else {
    // Older desktop webviews can still stop at a whitespace boundary.
    while (boundary > 0 && text.charAt(boundary).trim()) boundary -= 1;
  }
  if (boundary === 0) {
    // An unbroken token still needs a preview. Keep surrogate pairs intact.
    boundary = PASSAGE_PREVIEW_LIMIT;
    if ((text.codePointAt(boundary - 1) ?? 0) > 0xffff) boundary -= 1;
  }
  return `${text.slice(0, boundary).trimEnd()}…`;
}

function SavedPassage({ citation }: { citation: ConversationCitation }) {
  const [expanded, setExpanded] = useState(false);
  const passageId = useId();
  const { quote } = citation;
  const passage = citation.supportText || quote;
  const hasContext = uniqueQuoteMatch(passage, quote) !== null;
  const isLong = passage.length > PASSAGE_PREVIEW_LIMIT;
  const excerpt = hasContext ? quote : isLong && !expanded ? previewPassage(passage) : passage;

  return <>
    <blockquote className="gx-evidence-quote" id={hasContext ? undefined : passageId}>{excerpt}</blockquote>
    {(hasContext || isLong) && <button type="button" className="gx-evidence-more"
      aria-expanded={expanded} aria-controls={passageId} onClick={() => setExpanded((value) => !value)}>
      {hasContext ? (expanded ? "Hide context" : "Show context") : (expanded ? "Show less" : "Show full passage")}
    </button>}
    {hasContext && <blockquote className="gx-evidence-passage-context" id={passageId} hidden={!expanded}>
      <Marked text={passage} quote={quote} />
    </blockquote>}
  </>;
}

const locatorOf = (citation: ConversationCitation) => evidenceLocator(citation.locator, isWebCitation(citation) ? citation.url : null);

const isPdf = (source: SourceDetail) => source.asset?.mediaType === "application/pdf" || /\.pdf$/i.test(source.asset?.originalName ?? "");
const isImage = (source: SourceDetail) => Boolean(source.asset?.mediaType.startsWith("image/"));

function WebEvidence({ citation, locator, imports }: { citation: ConversationCitation; locator: string; imports: WebFindImports | undefined }) {
  const feed = isFeedCitation(citation);
  const Icon = feed ? Rss : Globe2;
  const page = feed ? hostOf(citation.url) : locator;
  return <>
    <div className="gx-evidence-body">
      <section aria-label={feed ? "Passage from the feed item" : "Passage from the page"}>
        <h3>{feed ? "What the feed item says" : "What the page says"}</h3>
        <SavedPassage key={citation.id} citation={citation} />
        <p className="gx-evidence-note">{feed ? "Matched from your local feed cache."
          : "The part of this page the search matched to your question. Open the page for the rest."}</p>
      </section>
    </div>
    <footer className="gx-evidence-foot">
      <WebFindActions find={webFindOf(citation)} imports={imports} outsideLabel={`Open ${page || "the page"}`} />
      {!imports && <small><Icon size={11} aria-hidden />Outside your library</small>}
    </footer>
  </>;
}

function LibraryEvidence({ citation, locator, source, failed, onOpenSource }: {
  citation: ConversationCitation;
  locator: string;
  source: SourceDetail | null;
  failed: boolean;
  onOpenSource?: ((sourceId: string) => void) | undefined;
}) {
  const hasPassage = Boolean(citation.supportText || citation.quote);
  const [blocks, setBlocks] = useState<ContentBlock[]>([]);
  const [tab, setTab] = useState<"passage" | "original">("passage");
  const [before, setBefore] = useState(CONTEXT_BEFORE);
  const [after, setAfter] = useState(CONTEXT_AFTER);
  const cited = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    let active = true;
    setBefore(CONTEXT_BEFORE);
    setAfter(CONTEXT_AFTER);
    setBlocks([]);
    setTab(hasPassage ? "passage" : "original");
    if (citation.blockId) {
      void knowledgeApi.sourceStructure(citation.sourceId, 0, citation.sourceRevisionId, null, 500)
        .then((structure) => { if (active) setBlocks(structure.blocks); })
        .catch(() => undefined);
    }
    return () => { active = false; };
  }, [citation.id, citation.sourceId, citation.blockId, citation.sourceRevisionId, citation.quote, hasPassage]);

  const at = citation.blockId ? blocks.findIndex((block) => block.id === citation.blockId) : -1;
  const from = Math.max(0, at - before);
  const to = at + after + 1;
  const context = at >= 0 ? blocks.slice(from, to).filter((block) => block.headings[0] !== "Your context") : [];
  const trail = at >= 0 ? (blocks[at]?.headings ?? []).filter((heading) => heading !== "Your context").join(" › ") : "";
  // Bring the cited passage into view once its neighbours are in, without moving the page.
  useLayoutEffect(() => {
    const node = cited.current;
    const body = node?.closest<HTMLElement>(".gx-evidence-body");
    if (node && body) body.scrollTop = Math.max(0, node.offsetTop - body.offsetTop - 72);
  }, [citation.id, at, tab]);
  const page = citation.anchor?.page ?? (at >= 0 ? blocks[at]?.anchor.page : undefined);
  const viewable = source ? (isPdf(source) ? "pdf" : isImage(source) ? "image" : null) : null;
  const assetUrl = source?.asset ? sourceAssetUrl(source.asset.id) : null;

  return <>
    {viewable && <nav className="gx-evidence-tabs" aria-label="View">
      <button type="button" className={tab === "passage" ? "is-active" : ""} onClick={() => setTab("passage")} disabled={!hasPassage}>Passage</button>
      <button type="button" className={tab === "original" ? "is-active" : ""} onClick={() => setTab("original")}>Original{page && viewable === "pdf" ? ` · p. ${page}` : ""}</button>
    </nav>}
    <div className={`gx-evidence-body ${tab === "original" && viewable ? "is-viewer" : ""}`}>
      {tab === "original" && viewable && assetUrl
        ? viewable === "pdf"
          ? <Suspense fallback={<div className="gx-pdf-loading" />}><PdfViewer url={assetUrl} page={page} quote={citation.quote} title={citation.sourceTitle} /></Suspense>
          : <div className="gx-evidence-image"><img src={assetUrl} alt={citation.sourceTitle} /></div>
        : <section aria-label="Passage from the source">
          <h3>{[locator || "Passage", trail].filter(Boolean).join(" · ")}</h3>
          {!citation.supportText && context.length > 1
            ? <div className="gx-evidence-context">
              {from > 0 && <button type="button" className="gx-evidence-more" onClick={() => setBefore((value) => value + CONTEXT_STEP)}>Show earlier</button>}
              {context.map((block) => block.id === citation.blockId
                ? <p key={block.id} ref={cited} className="is-cited"><Marked text={block.content} quote={citation.quote} /></p>
                : block.kind === "heading" ? <h4 key={block.id}>{block.content}</h4> : <p key={block.id}>{block.content}</p>)}
              {to < blocks.length && <button type="button" className="gx-evidence-more" onClick={() => setAfter((value) => value + CONTEXT_STEP)}>Show later</button>}
            </div>
            : hasPassage ? <SavedPassage key={citation.id} citation={citation} /> : <p className="gx-evidence-note">This source was opened without a specific passage.</p>}
          {failed && <p className="gx-evidence-note" role="alert">The source itself could not be loaded, only the quote is shown.</p>}
        </section>}
    </div>
    <footer className="gx-evidence-foot">
      {onOpenSource && <button type="button" className="gx-btn gx-btn-primary gx-btn-sm" onClick={() => onOpenSource(citation.sourceId)}>Open source<ArrowUpRight size={13} /></button>}
      {source && !isDerivedSource(source) && citation.status === "verified" && <small>Trusted</small>}
    </footer>
  </>;
}

function PassagePicker({ passages, selectedId, onPassage }: {
  passages: readonly ConversationCitation[];
  selectedId: string;
  onPassage: (index: number) => void;
}) {
  if (passages.length <= PASSAGE_CHIP_LIMIT) return <div className="gx-evidence-passages gx-evidence-passage-chips" role="group" aria-label="Passages">
    {passages.map((passage, index) => {
      const page = passage.anchor?.page;
      const locator = page != null ? `p. ${page}` : locatorOf(passage);
      const label = locator ? `${index + 1} · ${locator}` : String(index + 1);
      return <button key={passage.id} type="button" aria-label={`Passage ${label}`} aria-pressed={passage.id === selectedId}
        title={[passage.sourceTitle, locator].filter(Boolean).join(" · ")} onClick={() => onPassage(index)}>{label}</button>;
    })}
  </div>;
  return <label className="gx-evidence-passages">Passage
    <select value={selectedId} onChange={(event) => onPassage(passages.findIndex((passage) => passage.id === event.currentTarget.value))}>
      {passages.map((passage, index) => <option key={passage.id} value={passage.id}>
        {index + 1}. {[passage.sourceTitle, locatorOf(passage)].filter(Boolean).join(" · ")}
      </option>)}
    </select>
  </label>;
}

/** A citation's shared passage or original viewer, optionally within a source list. */
export function EvidenceDetail({ citation, sourceDetail, workspaceId, index, passages, onPassage, onOpenSource, headerAction, onBack,
  position, total, onPrevious, onNext, webImports, onNotify }: {
  citation: ConversationCitation;
  sourceDetail?: SourceDetail | null | undefined;
  workspaceId?: string | null | undefined;
  index?: number | undefined;
  passages?: readonly ConversationCitation[] | undefined;
  onPassage?: ((index: number) => void) | undefined;
  onOpenSource?: ((sourceId: string) => void) | undefined;
  headerAction?: ReactNode;
  onBack?: (() => void) | undefined;
  position?: number | undefined;
  total?: number | undefined;
  onPrevious?: (() => void) | undefined;
  onNext?: (() => void) | undefined;
  webImports?: WebFindImports | undefined;
  onNotify?: ((message: string) => void) | undefined;
}) {
  const kind = citationKind(citation);
  const run = kind === "run";
  const sourceId = kind === "library" ? citation.sourceId : null;
  const shared = sourceId !== null && sourceDetail?.id === sourceId ? sourceDetail : null;
  const requestedId = shared ? null : sourceId;
  const request = useMemo(() => ({ id: requestedId, workspaceId: workspaceId ?? undefined }), [requestedId, workspaceId]);
  const [read, setRead] = useState<{ request: typeof request; source: SourceDetail | null }>();
  useEffect(() => {
    if (request.id === null) return;
    let active = true;
    const publish = (source: SourceDetail | null) => {
      if (active) setRead({ request, source: source?.id === request.id ? source : null });
    };
    void knowledgeApi.source(request.id, request.workspaceId).then(publish, () => publish(null));
    return () => { active = false; };
  }, [request]);
  const loaded = read?.request === request ? read : undefined;
  const source = shared ?? loaded?.source ?? null;
  const mark = sourceKindMeta(kind !== "library" ? kind : source && isDerivedSource(source) ? "derived" : source?.kind);
  const locator = locatorOf(citation);
  const label = kind === "web" && citation.sourceOrigin === "web_supplement" ? "Web supplement" : mark.kindLabel;
  const scope = citation.sourceOrigin === "selected" ? "Selected material"
    : citation.sourceOrigin === "library_supplement" ? "Library supplement" : null;
  const metadata = (run ? [mark.kindLabel, citation.toolName] : [label, locator, scope]).filter(Boolean).join(" · ");
  return <div className="gx-evidence-detail">
    {onBack && <nav className="gx-evidence-navigation" aria-label="Evidence navigation">
      <button type="button" onClick={onBack}><ArrowLeft size={14} />All {total ?? 0} {total === 1 ? "source" : "sources"}</button>
      {position !== undefined && total !== undefined && <span>{position + 1} / {total}</span>}
      <button type="button" aria-label="Previous source" disabled={!onPrevious} onClick={onPrevious}><ChevronLeft size={15} /></button>
      <button type="button" aria-label="Next source" disabled={!onNext} onClick={onNext}><ChevronRight size={15} /></button>
    </nav>}
    <header>
      {index !== undefined && <span className="gx-evidence-number">[{index + 1}]</span>}
      <SourceKindMark {...mark} />
      <span className="gx-evidence-title">
        <strong title={citation.sourceTitle}>{citation.sourceTitle}</strong>
        <small title={metadata}>{metadata}</small>
      </span>
      <ShowInAnswerButton />
      {headerAction}
    </header>
    {passages && passages.length > 1 && onPassage && <PassagePicker passages={passages} selectedId={citation.id} onPassage={onPassage} />}
    {run ? <RunReceiptDetail key={citation.runId ?? citation.id} citation={citation} onNotify={onNotify} />
      : isExternalCitation(citation) ? <WebEvidence citation={citation} locator={locator} imports={webImports} />
      : <LibraryEvidence citation={citation} locator={locator} source={source} failed={loaded?.source === null}
        onOpenSource={onOpenSource} />}
  </div>;
}

