import type { AgentStep, ContentsSource, ConversationCitation, ConversationContext, SessionMessage, SourceKind } from "@gunther/contracts";
import { Check, ChevronRight, FileOutput, FileText, Globe2, Rss, Terminal } from "lucide-react";
import type { ReactNode } from "react";
import { citationSourceKey, isDerivedSource, isFeedCitation, isRunCitation, isWebCitation } from "../components/evidence/citationKind";
import { withoutMarks } from "../components/evidence/citationMarks";
import { kindIcon } from "../contents/ContentsRow";
import { SOURCE_KIND_LABEL } from "../items/itemRef";
import { hostOf } from "../items/sourceContent";
import { AgentSteps, STEP_ICONS, stepIcon, StepTargets, webStepTargets } from "./AnswerBody";
import { stepResult } from "./stepResult";
import "./evidencePrimitives.css";

export function sourceKindMeta(kind: SourceKind | "web" | "feed" | "run" | "derived" | undefined) {
  if (kind === "run") return { icon: Terminal, tone: "run", kindLabel: "Run receipt" } as const;
  if (kind === "derived") return { icon: FileOutput, tone: "derived", kindLabel: "Derived" } as const;
  if (kind === "web") return { icon: Globe2, tone: "link", kindLabel: "Web" } as const;
  if (kind === "feed") return { icon: Rss, tone: "feed", kindLabel: "Feed" } as const;
  if (kind) return { icon: kindIcon[kind], tone: kind, kindLabel: SOURCE_KIND_LABEL[kind] };
  return { icon: FileText, tone: undefined, kindLabel: "Source" };
}

export function evidenceLocator(value: string, url?: string | null) {
  const host = hostOf(url) ?? "";
  const locator = value.trim();
  // These are fallback locators written by the passage readers.
  const placeholder = locator === "Source text" || (host && locator.toLowerCase() === "public web");
  return placeholder ? host : locator || host;
}

export function citationMeta(citation: ConversationCitation, sources: readonly ContentsSource[]) {
  if (isRunCitation(citation)) return { ...sourceKindMeta("run"), locator: citation.locator };
  if (isFeedCitation(citation)) return { ...sourceKindMeta("feed"), locator: citation.locator };
  const web = isWebCitation(citation);
  const source = web ? undefined : sources.find((item) => item.id === citation.sourceId);
  const kind = web ? "web" : source && isDerivedSource(source) ? "derived" : source?.kind;
  return { ...sourceKindMeta(kind), locator: evidenceLocator(citation.locator, web ? citation.url : null) };
}

/** Several passages or files may refer to the same source or run. */
export function citationSummary(citations: ConversationCitation[], includeWebCount = false) {
  const sources = new Set<string>();
  const feeds = new Set<string>();
  const web = new Set<string>();
  const runs = new Set<string>();
  for (const item of citations) {
    if (isRunCitation(item)) {
      runs.add(item.runId || item.id);
      continue;
    }
    const key = citationSourceKey(item);
    sources.add(key);
    if (isFeedCitation(item)) feeds.add(key);
    if (isWebCitation(item)) web.add(key);
  }
  return [
    sources.size && `${sources.size} ${sources.size === 1 ? "source" : "sources"}`,
    feeds.size && `${feeds.size} ${feeds.size === 1 ? "feed" : "feeds"}`,
    includeWebCount && web.size && `${web.size} web`,
    runs.size && `${runs.size} ${runs.size === 1 ? "run" : "runs"}`,
  ].filter(Boolean).join(" · ");
}

/** Open a saved run without introducing a new source or reference in the answer. */
export function runReceiptCitation(runId: string, title: string, toolName?: string): ConversationCitation {
  return {
    id: runId, kind: "run", runId, toolName: toolName ?? null, sourceTitle: title, sourceId: "",
    locator: title, quote: "", assertionId: null, status: "provisional", confidence: 0,
  };
}

export function SourceKindMark({ icon: Icon, tone }: Pick<ReturnType<typeof sourceKindMeta>, "icon" | "tone">) {
  return <span className={`gx-kind-icon evidence-kind-mark${tone ? ` kind-${tone}` : ""}`} aria-hidden="true"><Icon size={13} /></span>;
}

type CoverageSegment = { count: number; tone: "verified" | "warning" | "danger" | "neutral" };
type Claim = NonNullable<ConversationContext["coverage"]>["claims"][number];

/** A supported claim referencing computed evidence matches an output, including in older answers. */
export function evidenceClaims({ context, citations }: Pick<SessionMessage, "context" | "citations">): Claim[] {
  const claims = context.coverage?.claims ?? [];
  const runs = new Set(citations.flatMap((citation, index) => isRunCitation(citation) ? [citation.ref ?? index + 1] : []));
  if (!runs.size) return claims;
  return claims.map((claim) => claim.verdict === "supported" && claim.refs.some((ref) => runs.has(ref))
    ? { ...claim, verdict: "matches_output" } : claim);
}

type ClaimVerdict = { tone: "verified" | "neutral" }
  | { tone: "neutral"; label: "Matches output" }
  | { tone: "warning" | "danger"; label: string; tally: string; markCitation?: boolean };
const UNCHECKED = { tone: "warning", label: "Unchecked", tally: "unchecked" } as const;
const CLAIM_VERDICTS = new Map<string, ClaimVerdict>([
  ["supported", { tone: "verified" }], ["nonfactual", { tone: "neutral" }],
  ["matches_output", { tone: "neutral", label: "Matches output" }],
  ["partly", { tone: "warning", label: "Partly supported", tally: "partial", markCitation: true }],
  ["inference", { tone: "warning", label: "Inference", tally: "inferred" }],
  ["disputed", { tone: "danger", label: "Disputed", tally: "disputed", markCitation: true }],
  ["not", { tone: "danger", label: "Unsupported", tally: "unsupported" }],
  ["unsourced", { tone: "warning", label: "No source cited", tally: "unsourced" }],
  ["unchecked", UNCHECKED],
]);

export function claimVerdict(verdict: string): ClaimVerdict {
  return CLAIM_VERDICTS.get(verdict) ?? UNCHECKED;
}

export function CoverageMeter({ summary, segments, claims = [] }: {
  summary: string; segments: readonly CoverageSegment[]; claims?: readonly Claim[];
}) {
  const filled = segments.filter((segment) => segment.count > 0);
  const verified = filled.some((segment) => segment.tone === "verified")
    && filled.every((segment) => segment.tone === "verified" || segment.tone === "neutral");
  const flagged = claims.flatMap((claim) => {
    const verdict = claimVerdict(claim.verdict);
    return "label" in verdict ? [{ ...claim, label: verdict.label }] : [];
  });
  const meter = <>
    <span className="evidence-coverage-line">
      {verified && <Check size={14} aria-hidden="true" />}
      <span>{summary}</span>
      {flagged.length > 0 && <ChevronRight size={13} className="evidence-chevron" aria-hidden="true" />}
    </span>
    {filled.length > 0 && <span className="evidence-coverage-track" aria-hidden="true">
      {filled.map(({ tone, count }, index) => <span key={index} className={`is-${tone}`} style={{ flexGrow: count }} />)}
    </span>}
  </>;
  if (!flagged.length) return <div className="evidence-coverage">{meter}</div>;
  return <details className="evidence-coverage">
    <summary>{meter}</summary>
    <ul>{flagged.map(({ id, label, text, reason }) => <li key={id}>
      <strong>{label}</strong> {withoutMarks(text)}{reason && reason !== label && <small>{reason}</small>}
    </li>)}</ul>
  </details>;
}

export function StepTimeline({ steps }: { steps: readonly AgentStep[] }) {
  if (!steps.length) return null;
  // The answer renderer owns action icons, timing and expandable diagnostics.
  if (steps.some((step) => !STEP_ICONS.has(step.tool) || "wallMs" in step || "wall_ms" in step)) {
    return <AgentSteps steps={[...steps]} />;
  }
  return <ol className="evidence-timeline" aria-label="How this was answered">
    {steps.map((step, index) => {
      const Icon = stepIcon(step.tool);
      const result = stepResult(step);
      const hasWebTarget = webStepTargets(step) !== null;
      return <li key={index}>
        <span className="evidence-timeline-node"><Icon size={11} aria-hidden="true" /></span>
        <span className="evidence-timeline-body">
          <span className="evidence-timeline-label">{step.label}
            {!hasWebTarget && step.query && !step.label.includes(step.query) && <small>{step.query}</small>}
          </span>
          {hasWebTarget && <StepTargets step={step} />}
        </span>
        {result !== null && <span className={`evidence-timeline-result${step.error ? " is-error" : ""}`}>{result}</span>}
      </li>;
    })}
  </ol>;
}

export function EvidenceDisclosure({ title, count, subtitle, className, children }: {
  title: string; count?: number; subtitle?: string; className?: string; children: ReactNode;
}) {
  return <details className={`evidence-disclosure${className ? ` ${className}` : ""}`}>
    <summary>
      <ChevronRight size={13} className="evidence-chevron" aria-hidden="true" />
      <span>{title}</span>
      {count !== undefined && <span className="evidence-count">{count}</span>}
      {subtitle && <small className="evidence-disclosure-subtitle">{subtitle}</small>}
    </summary>
    <div className="evidence-disclosure-content">{children}</div>
  </details>;
}
