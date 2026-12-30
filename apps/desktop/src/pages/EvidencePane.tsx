import type { Artifact, ContentsSource, ConversationBriefInput, ConversationCitation, KnowledgeSession, SessionMessage, SourceDetail } from "@gunther/contracts";
import { useMemo, useRef, useState } from "react";
import { EvidenceDetail, ShowInAnswerButton } from "../components/evidence/EvidenceDetail";
import { citationKind, isExternalCitation, isRunCitation, runCitationLabel } from "../components/evidence/citationKind";
import { WebFindActions } from "../components/evidence/WebFindActions";
import { kindCounts } from "../contents/contentsTree";
import { AnswerTrace } from "../developer/AnswerTrace";
import { ChecklistFailures, ResearchPlan, noSourcesNeeded, savedResearchPlan, verificationNotice } from "./AnswerBody";
import { BriefPanel, type BriefCitation } from "./ConversationBrief";
import { claimVerdict, citationMeta, CoverageMeter, evidenceClaims, EvidenceDisclosure, SourceKindMark, StepTimeline } from "./EvidencePrimitives";
import { CitedHeader, SearchEvidence } from "./EvidenceSearch";
import { OutputEvidence } from "./OutputEvidence";
import { SourceEvidence, UnavailableSourceEvidence } from "./SourceEvidence";
import { useImportWebFind, webFindOf } from "./useImportWebFind";
import "./evidencePane.css";

export interface EvidenceTarget {
  contextKey: string;
  citations: ConversationCitation[];
  index: number;
  passageSelector?: boolean;
}
export interface TraceTarget { kind: "trace"; contextKey: string; sessionId: string; messageId: string }

function identity(citation: ConversationCitation) {
  const passage = citation.ref != null ? `ref:${citation.ref}` : `id:${citation.id}`;
  return `${citationKind(citation)}:${citation.feedItemId ?? ""}:${passage}`;
}

/** The audit can mark computed support even when the receipt is outside the visible citations. */
export function answerCheckClaims(message: SessionMessage) {
  return evidenceClaims(message).map((claim) =>
    claim.verdict === "supported" && "computed" in claim && claim.computed === true
      ? { ...claim, verdict: "matches_output" } : claim,
  );
}

function answerCoverage(message: SessionMessage) {
  const { coverage, checked } = message.context;
  const claims = answerCheckClaims(message);
  const matchesByRef = new Map<number, number>();
  let matches = 0;
  const counts = { verified: 0, warning: 0, danger: 0, neutral: 0 };
  const flags = new Map<string, number>();
  const marks = new Map<number, { label: string; tone: "warning" | "danger" }>();
  for (const claim of claims) {
    const verdict = claimVerdict(claim.verdict);
    counts[verdict.tone] += 1;
    if (claim.verdict === "matches_output") {
      matches += 1;
      for (const ref of new Set(claim.refs)) {
        matchesByRef.set(ref, (matchesByRef.get(ref) ?? 0) + 1);
      }
    }
    if ("tally" in verdict) {
      flags.set(verdict.tally, (flags.get(verdict.tally) ?? 0) + 1);
      if (verdict.markCitation) for (const ref of claim.refs) {
        if (verdict.tone === "danger" || !marks.has(ref)) marks.set(ref, verdict);
      }
    }
  }
  const segments = (["verified", "warning", "danger", "neutral"] as const).map((tone) => ({ tone, count: counts[tone] }));
  const total = claims.length - counts.neutral;
  const unchecked = coverage?.status === "skipped" ? "Source check skipped" : "Source check not recorded";
  let summary = verificationNotice(coverage) ?? (checked || coverage?.status === "complete" ? "Sources checked" : unchecked);
  if (total > 0) {
    const verified = counts.verified === total ? (total === 1 ? "1" : `All ${total}`) : `${counts.verified} of ${total}`;
    summary = [`${verified} ${total === 1 ? "claim" : "claims"} verified`,
      ...[...flags].map(([label, count]) => `${count} ${label}`)].join(" · ");
  } else if (claims.length > 0) {
    summary = "No factual claims to check";
  }
  if (matches) {
    const matched = matches === 1 ? "1 claim matches output" : `${matches} claims match output`;
    summary = total ? `${summary} · ${matched}` : matched;
  }
  return { summary, segments, claims, marks, matchesByRef };
}

export function EvidencePane({ session, selected, chatVisible, sources, selectedSourceIds, allSelected, webEnabled, onFocusSources, detail,
  output, partInView, baseId, workspaceId, sourceId, sourceDetail, sourceLoading, sourceError, sourceNotFound, onRetrySource,
  onSourceCount, brief, traceEnabled, onOpenTrace, onNotify,
  onOpen, onStep, onBack, onOpenSource, onOpenLibrarySource }: {
  session: KnowledgeSession | null;
  selected: SessionMessage | null;
  chatVisible: boolean;
  sources: readonly ContentsSource[];
  selectedSourceIds: readonly string[];
  allSelected: boolean;
  webEnabled: boolean;
  onFocusSources: () => void;
  detail: EvidenceTarget | TraceTarget | null;
  output?: Artifact | null;
  partInView?: number | null;
  baseId?: string;
  workspaceId?: string | null;
  sourceId?: string | null;
  sourceDetail?: SourceDetail | null;
  sourceLoading?: boolean;
  sourceError?: string | null;
  sourceNotFound?: boolean;
  onRetrySource?: (() => void) | undefined;
  onSourceCount: (id: string, count: number) => void;
  brief?: {
    updating: boolean;
    readOnly: boolean;
    save: (input: ConversationBriefInput) => Promise<void>;
    retry: () => void;
    ask?: ((text: string) => void) | undefined;
  } | undefined;
  traceEnabled?: boolean;
  onOpenTrace?: (() => void) | undefined;
  onNotify?: ((message: string) => void) | undefined;
  onOpen: (citations: ConversationCitation[], index: number, passageSelector?: boolean) => void;
  onStep: (index: number) => void;
  onBack: () => void;
  onOpenSource: (id: string) => void;
  onOpenLibrarySource?: ((id: string) => void) | undefined;
}) {
  const citations = selected?.citations ?? [];
  const briefCitations = useMemo(() => {
    const targets = new Map<number, BriefCitation>();
    const remember = (message: SessionMessage) => message.citations.forEach((citation, index) => {
      if (citation.ref != null && !targets.has(citation.ref)) targets.set(citation.ref, { citations: message.citations, index });
    });
    if (selected?.role === "assistant") remember(selected);
    for (const message of session?.messages ?? []) {
      if (message.role === "assistant") remember(message);
    }
    return targets;
  }, [session?.messages, selected]);
  const [pendingBriefs, setPendingBriefs] = useState(() => new Map<string, ConversationBriefInput>());
  const briefWrites = useRef(new Map<string, Promise<void>>());
  const saveBrief = (sessionId: string, write: (input: ConversationBriefInput) => Promise<void>, input: ConversationBriefInput) => {
    // Each save replaces the whole brief. Show the pending edit immediately and send edits in order.
    setPendingBriefs((current) => new Map(current).set(sessionId, input));
    const save = () => write(input);
    const request = (briefWrites.current.get(sessionId) ?? Promise.resolve()).then(save, save);
    briefWrites.current.set(sessionId, request);
    const finish = () => {
      if (briefWrites.current.get(sessionId) !== request) return;
      briefWrites.current.delete(sessionId);
      setPendingBriefs((current) => {
        const next = new Map(current);
        next.delete(sessionId);
        return next;
      });
    };
    void request.then(finish, finish);
  };
  const savedCitations = useMemo(() => output?.citations ?? session?.messages.flatMap((message) => message.citations) ?? [], [output, session]);
  const finds = useMemo(() => [
    ...savedCitations,
    ...(output ? output.provenance.searched ?? [] : session?.messages.flatMap((message) => message.context.searched ?? []) ?? []),
  ].filter(isExternalCitation).map(webFindOf), [output, savedCitations, session]);
  const imports = useImportWebFind({ baseId, workspaceId, finds, onNotify, onOpenSource: onOpenLibrarySource });
  const earlier = useMemo(() => {
    if (!session || !selected) return [];
    const stop = session.messages.findIndex((message) => message.id === selected.id);
    if (stop < 0) return [];
    const seen = new Set(selected.citations.map(identity));
    const previous: ConversationCitation[] = [];
    for (const message of session.messages.slice(0, stop)) {
      if (message.role !== "assistant") continue;
      for (const citation of message.citations) {
        const key = identity(citation);
        if (!seen.has(key)) { seen.add(key); previous.push(citation); }
      }
    }
    return previous;
  }, [session, selected]);
  if (detail && "kind" in detail) return <div className="evidence-trace" aria-label="Trace">
    <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={onBack}>← Back to evidence</button>
    <AnswerTrace sessionId={detail.sessionId} messageId={detail.messageId} onCopy={(label, value) => void navigator.clipboard.writeText(value)
      .then(() => onNotify?.(`${label} copied.`), () => onNotify?.(`${label} could not be copied.`))} />
  </div>;
  const saved = detail?.citations[detail.index];
  const citation = saved && isExternalCitation(saved)
    ? savedCitations.find((item) => item.id === saved.id && identity(item) === identity(saved)) ?? saved : saved;
  if (detail && citation) return <EvidenceDetail citation={citation} index={sourceId && citation.ref != null ? citation.ref - 1 : detail.index}
    sourceDetail={sourceDetail?.id === citation.sourceId ? sourceDetail : undefined} workspaceId={workspaceId ?? undefined}
    passages={detail.passageSelector ? detail.citations : undefined} onPassage={detail.passageSelector ? onStep : undefined}
    onBack={onBack} position={detail.index} total={detail.citations.length}
    onPrevious={detail.index > 0 ? () => onStep(detail.index - 1) : undefined}
    onNext={detail.index + 1 < detail.citations.length ? () => onStep(detail.index + 1) : undefined}
    onOpenSource={onOpenSource} webImports={imports} onNotify={onNotify} />;

  if (output) return <OutputEvidence key={output.id} artifact={output} sources={sources} partInView={partInView ?? null} imports={imports} onOpen={onOpen} />;
  const loadingEvidence = <div className="evidence-overview evidence-bands" aria-label="Evidence overview"><p>Loading evidence…</p></div>;
  if (sourceId) {
    const shared = sourceDetail?.id === sourceId ? sourceDetail : undefined;
    const missing = !shared && sourceNotFound;
    const error = shared || missing ? null : sourceError;
    if (!shared && !missing && !error && sourceLoading) return loadingEvidence;

    // A new import can reach the reader before the next Contents response.
    const source = sources.find((item) => item.id === sourceId) ?? (shared && {
      id: shared.id, kind: shared.kind, title: shared.title, year: null, pages: null,
    });
    if (shared?.trashedAt || missing || error || !source || !baseId) {
      return <UnavailableSourceEvidence sourceId={sourceId} onCount={onSourceCount} trashed={Boolean(shared?.trashedAt)}
        error={error} onRetry={onRetrySource} />;
    }
    return <SourceEvidence key={`${baseId}:${source.id}`} baseId={baseId}
      source={source} sourceDetail={shared} onCount={onSourceCount} onOpen={onOpen} onOpenSource={onOpenSource} onNotify={onNotify} />;
  }
  if (!chatVisible) return loadingEvidence;
  const pendingBrief = session && pendingBriefs.get(session.id);
  const briefPanel = session && brief && <BriefPanel key={session.id}
    brief={pendingBrief ? { edited: [], error: null, ...session.brief, ...pendingBrief } : session.brief}
    selectedMessageId={selected?.id}
    updating={brief.updating} readOnly={brief.readOnly} hasMessages={session.messages.length > 0}
    citations={briefCitations} onSave={(input) => saveBrief(session.id, brief.save, input)} onRetry={brief.retry}
    onOpenCitation={onOpen} onAsk={brief.ask} />;
  if (!selected) {
    const chosen = new Set(selectedSourceIds);
    const scopedSources = sources.filter((item) => allSelected || chosen.has(item.id));
    const kinds = kindCounts(scopedSources).map((kind) => kind.label).join(" · ");
    return <div className="evidence-overview evidence-bands" aria-label="Evidence overview">
      <section className="evidence-context" aria-label="Scope">
        <header><h3>Scope</h3><button type="button" className="gx-link" onClick={onFocusSources}>Change</button></header>
        <div className="evidence-scope-summary">
          <span className="evidence-scope-total">{allSelected ? `All ${sources.length} ${sources.length === 1 ? "source" : "sources"}` : `${scopedSources.length} of ${sources.length} selected`}</span>
          <span className="evidence-pill">Web {webEnabled ? "on" : "off"}</span>
        </div>
        {kinds && <p>{kinds}</p>}
        <p>Ask a question to inspect its sources and searches here.</p>
      </section>
      {briefPanel}
    </div>;
  }
  const context = selected.context;
  const steps = context.steps ?? [];
  const searches = steps.filter((step) => ["search_library", "search_web", "search_feeds"].includes(step.tool)).length;
  const process = steps.length > 0 || savedResearchPlan(context) !== null;
  const processSummary = [searches > 0 && `${searches} ${searches === 1 ? "search" : "searches"}`,
    steps.length > 0 && `${steps.length} ${steps.length === 1 ? "step" : "steps"}`].filter(Boolean).join(" · ");
  const noSources = !citations.length && noSourcesNeeded(context);
  const coverage = answerCoverage(selected);
  const card = (item: ConversationCitation, index: number, list: ConversationCitation[], numbered: boolean) => {
    const meta = citationMeta(item, sources);
    const run = isRunCitation(item);
    // Cards show the answer's numbering. The Checker records references to the conversation pool.
    const ref = item.ref ?? index + 1;
    const mark = numbered ? coverage.marks.get(ref) : undefined;
    const matches = numbered && run ? coverage.matchesByRef.get(ref) : undefined;
    const key = `${identity(item)}:${index}`;
    const quote = item.supportText || item.quote;
    const content = <>
      {numbered && <span className="evidence-citation-number">[{index + 1}]</span>}
      <SourceKindMark {...meta} />
      <span className="evidence-citation-copy">
        <strong>{item.sourceTitle}</strong>
        <span className="evidence-citation-meta">
          {run ? <span className="evidence-pill" style={{ maxWidth: "100%", whiteSpace: "normal", overflowWrap: "anywhere" }}>{runCitationLabel(item)}</span>
            : <span className="evidence-meta">{[meta.kindLabel, meta.locator].filter(Boolean).join(" · ")}</span>}
          {matches && <span className="evidence-pill">{matches} matching {matches === 1 ? "claim" : "claims"}</span>}
          {mark && <span className={`evidence-pill is-${mark.tone}`}>{mark.label}</span>}
        </span>
        {quote && <span className="evidence-card-quote">{quote}</span>}
      </span>
    </>;
    return <article className="evidence-card evidence-source-group" key={key}>
      <button type="button" className="evidence-card-open evidence-citation" onClick={() => onOpen(list, index)}>{content}</button>
      {numbered && <ShowInAnswerButton index={index} />}
      {isExternalCitation(item) && <WebFindActions find={webFindOf(item)} imports={imports} />}
    </article>;
  };
  return <div className="evidence-overview evidence-bands" aria-label="Evidence overview">
    <section className="evidence-context" aria-label="Answer check">
      <header>
        <h3>Answer check</h3>
        {traceEnabled && onOpenTrace && <button type="button" className="gx-link" aria-label="View trace" onClick={onOpenTrace}>Trace ↗</button>}
      </header>
      <CoverageMeter summary={coverage.summary} segments={coverage.segments} claims={coverage.claims} />
      <ChecklistFailures context={context} />
      {process && <EvidenceDisclosure title="Process" subtitle={processSummary}>
        <StepTimeline steps={steps} />
        <ResearchPlan context={context} />
      </EvidenceDisclosure>}
    </section>
    <section className="evidence-cited" aria-label="Cited sources">
      <CitedHeader citations={citations} imports={imports} />
      {citations.length ? citations.map((item, index) => card(item, index, citations, true))
        : <p>{noSources ? "No sources needed" : "Nothing cited"}</p>}
    </section>
    {briefPanel}
    <SearchEvidence searched={context.searched} keyResultsUsed={context.keyResultsUsed}
      citations={citations} imports={imports} onOpen={onOpen} />
    {earlier.length > 0 && <EvidenceDisclosure title="Earlier in this conversation" count={earlier.length}>
      {earlier.map((item, index) => card(item, index, earlier, false))}
    </EvidenceDisclosure>}
  </div>;
}
