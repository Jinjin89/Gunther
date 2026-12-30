import type { ContentsSource, ConversationCitation, KeyResult, SourceDetail, SourceSummary } from "@gunther/contracts";
import { ArrowRight, RefreshCw } from "lucide-react";
import { useEffect, useState } from "react";
import { knowledgeApi } from "../api";
import { isDerivedSource } from "../components/evidence/citationKind";
import { useRunReceipt } from "../components/evidence/RunReceiptDetail";
import { keyResultCitation } from "../keyResults/KeyResultsGroup";
import { KEY_RESULTS_CHANGED_EVENT, type KeyResultsChange } from "../keyResults/events";
import { toolsApi } from "../toolsApi";
import { runReceiptCitation, SourceKindMark, sourceKindMeta } from "./EvidencePrimitives";

const ORIGIN: Record<KeyResult["origin"]["kind"], string> = {
  answer: "From chat", output: "From output", saved_answer: "From saved answer",
};

type Provenance = Pick<SourceSummary, "id" | "isDerived" | "upstreamStale" | "origin">;
function provenanceOf({ id, isDerived, upstreamStale, origin }: SourceDetail): Provenance {
  return { id, isDerived: isDerived ?? false, upstreamStale: upstreamStale ?? false, origin: origin ?? null };
}

type Notify = ((message: string) => void) | undefined;
interface EvidenceLinks {
  onOpenSource: (id: string) => void;
  onOpen: (citations: ConversationCitation[], index: number, passageSelector?: boolean) => void;
}

function DerivedCard({ source, sourceTitle, onNotify, onOpen, onOpenSource }: EvidenceLinks & {
  source: Provenance; sourceTitle: string; onNotify: Notify;
}) {
  const { origin } = source;
  const runId = typeof origin?.runId === "string" ? origin.runId : null;
  const recordedTool = typeof origin?.toolName === "string" ? origin.toolName : null;
  const [updating, setUpdating] = useState(false);
  const [updated, setUpdated] = useState(false);
  const [error, setError] = useState("");
  const pinned: unknown[] | undefined = Array.isArray(origin?.inputs) ? origin.inputs : undefined;
  const { run } = useRunReceipt(recordedTool && pinned ? null : runId);
  const inputs = pinned ?? run?.inputManifest;
  const sources = new Map<string, string>();
  for (const input of inputs ?? []) {
    if (!input || typeof input !== "object") continue;
    const id = "sourceId" in input ? input.sourceId : "source_id" in input ? input.source_id : null;
    if (typeof id !== "string" || !id) continue;
    sources.set(id, "title" in input && typeof input.title === "string" && input.title ? input.title : id);
  }
  const tool = recordedTool ?? run?.toolName;

  const refresh = async () => {
    setError("");
    setUpdating(true);
    try {
      await toolsApi.refreshDerivedSource(source.id);
      setUpdated(true);
      window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
      onNotify?.("Derived source updated.");
    } catch (failure) {
      const message = failure instanceof Error && failure.message ? failure.message : "Could not update the derived source.";
      setError(message);
      onNotify?.(message);
    } finally {
      setUpdating(false);
    }
  };

  return <section className="evidence-card evidence-context" aria-label="Derived source">
    <header>
      <span className="evidence-pill">Derived</span>
      {inputs && <span className="evidence-meta">{inputs.length} pinned {inputs.length === 1 ? "input" : "inputs"}</span>}
    </header>
    {tool && <strong>{tool}</strong>}
    {runId ? <button type="button" className="gx-link"
      onClick={() => onOpen([runReceiptCitation(runId, sourceTitle, tool)], 0)}>Run <code>{runId}</code></button>
      : <span className="evidence-meta">No saved run ID.</span>}
    {sources.size > 0 && <ul className="gx-tool-items" aria-label="Pinned input sources">
      {Array.from(sources, ([id, title]) => <li key={id}>
        <button type="button" className="gx-link" onClick={() => onOpenSource(id)}>{title}</button>
      </li>)}
    </ul>}
    <p>Derived sources stay out of Key Results.</p>
    {source.upstreamStale && !updated && <div className="gx-banner"><span>
      <small>An upstream source changed since this file was generated.</small>
      <button type="button" className="gx-link" style={{ justifySelf: "start", whiteSpace: "normal" }}
        onClick={() => void refresh()} disabled={updating}>
        <RefreshCw size={13} aria-hidden />{updating ? "Updating…" : "Update derived source"}
      </button>
      {error && <small role="alert">{error}</small>}
    </span></div>}
    {updated && <span className="evidence-meta" role="status">Derived source updated.</span>}
  </section>;
}

export function UnavailableSourceEvidence({ sourceId, onCount, trashed, error, onRetry }: {
  sourceId: string;
  onCount: (id: string, count: number) => void;
  trashed: boolean;
  error: string | null | undefined;
  onRetry: (() => void) | undefined;
}) {
  useEffect(() => { onCount(sourceId, 0); }, [sourceId, onCount]);
  return <div className="evidence-overview evidence-bands" aria-label="Evidence overview">
    {error ? <p role="alert">{error}{onRetry && <> <button type="button" className="gx-link" onClick={onRetry}>Retry</button></>}</p>
      : <p role="status">{trashed ? "This source is in Trash." : "Source unavailable."}</p>}
  </div>;
}

export function SourceEvidence({ baseId, source, sourceDetail, onOpen, onOpenSource, onCount, onNotify }: EvidenceLinks & {
  baseId: string;
  source: Pick<ContentsSource, "kind" | "title" | "year" | "pages"> & Provenance;
  sourceDetail?: SourceDetail | null | undefined;
  onCount: (id: string, count: number) => void;
  onNotify?: Notify;
}) {
  const sourceId = source.id;
  const shared = sourceDetail?.id === sourceId ? sourceDetail : null;
  const title = shared?.title ?? source.title;
  const [read, setRead] = useState<Provenance>();
  const [readFailed, setReadFailed] = useState(false);
  const [generation, setGeneration] = useState(0);
  const hasOrigin = source.isDerived !== undefined || source.origin !== undefined;
  // The reader refreshes its own detail on source updates. Only compact rows need a separate read.
  const needsRead = !shared && (!hasOrigin || generation > 0);
  useEffect(() => {
    if (!needsRead) {
      setRead(undefined);
      setReadFailed(false);
      return;
    }
    let active = true;
    void knowledgeApi.source(sourceId).then((detail) => {
      if (!active) return;
      setReadFailed(detail.id !== sourceId);
      if (detail.id === sourceId) setRead(provenanceOf(detail));
    }).catch(() => { if (active) setReadFailed(true); });
    return () => { active = false; };
  }, [sourceId, needsRead, generation]);
  const provenance = shared ? provenanceOf(shared) : needsRead && read?.id === sourceId ? read : source;
  const derived = isDerivedSource(provenance);
  const waiting = needsRead && !hasOrigin && read?.id !== sourceId && !readFailed;
  const [results, setResults] = useState<KeyResult[] | null>(null);
  const [error, setError] = useState(false);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const changed = (event: Event) => {
      if ((event as CustomEvent<KeyResultsChange>).detail?.baseId === baseId) setRevision((value) => value + 1);
    };
    const sourcesChanged = () => {
      setRevision((value) => value + 1);
      setGeneration((value) => value + 1);
    };
    window.addEventListener(KEY_RESULTS_CHANGED_EVENT, changed);
    window.addEventListener("gunther:sources-updated", sourcesChanged);
    return () => { window.removeEventListener(KEY_RESULTS_CHANGED_EVENT, changed); window.removeEventListener("gunther:sources-updated", sourcesChanged); };
  }, [baseId]);
  useEffect(() => {
    const controller = new AbortController();
    setResults(null); setError(false); onCount(sourceId, 0);
    if (derived || waiting) return;
    void knowledgeApi.keyResults(baseId, controller.signal, [sourceId]).then((items) => {
      if (!controller.signal.aborted) { setResults(items); onCount(sourceId, items.length); }
    }).catch(() => { if (!controller.signal.aborted) { setError(true); onCount(sourceId, 0); } });
    return () => controller.abort();
  }, [baseId, sourceId, revision, onCount, derived, waiting]);
  const meta = sourceKindMeta(source.kind);
  const description = [meta.kindLabel, source.year, source.pages && `${source.pages} ${source.pages === 1 ? "page" : "pages"}`].filter(Boolean).join(" · ");
  return <div className="evidence-overview evidence-bands" aria-label="Evidence overview">
    <section className="evidence-context" aria-label="Source details">
      <header className="evidence-source-heading">
        <SourceKindMark {...(derived ? sourceKindMeta("derived") : meta)} />
        <div><h3>{title}</h3><span className="evidence-meta">{description}</span></div>
      </header>
      {needsRead && readFailed && <p role="status">Could not load source provenance. <button type="button" className="gx-link"
        onClick={() => setGeneration((value) => value + 1)}>Retry</button></p>}
      {!derived && results && <p>{results.length} {results.length === 1 ? "key result" : "key results"} backed by this source</p>}
    </section>
    {waiting ? <p role="status">Loading source details…</p>
      : derived ? <DerivedCard key={String(provenance.origin?.runId ?? sourceId)} source={provenance} sourceTitle={title}
        onOpen={onOpen} onOpenSource={onOpenSource} onNotify={onNotify} />
      : <section className="evidence-cited" aria-label="Source key results">
      <h3>Key results{results && <> <span className="evidence-count">({results.length})</span></>}</h3>
      {error ? <p role="status">Could not load key results. <button type="button" className="gx-link" onClick={() => setRevision((value) => value + 1)}>Retry</button></p>
        : !results ? <p>Loading key results…</p>
          : results.length === 0 ? <div className="evidence-card evidence-results-empty">Checked findings appear here when this source supports them.</div>
            : results.map((result) => <button type="button" className="evidence-card evidence-result" key={result.id}
              disabled={result.evidence.length === 0} onClick={() => onOpen(result.evidence.map(keyResultCitation), 0, true)}>
              <strong>{result.text}</strong>
              <span className="evidence-meta">{[ORIGIN[result.origin.kind], result.origin.title].filter(Boolean).join(" · ")}</span>
              <span className="evidence-pill">{result.evidence.length} {result.evidence.length === 1 ? "passage" : "passages"}<ArrowRight size={12} aria-hidden="true" /></span>
            </button>)}
    </section>}
  </div>;
}
