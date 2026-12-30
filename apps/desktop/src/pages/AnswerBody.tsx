import type {
  AskPlanItemOut, AskRetryOptions, ConversationContext, OutputSection, ResearchUsed, SessionMessage,
} from "@gunther/contracts";
import {
  BookOpen, ChevronRight, CircleAlert, ClipboardCheck, Code2, Cpu, FilePenLine, FolderOutput,
  FolderPlus, Globe2, Library, ListChecks, LoaderCircle, PenLine, Plug, Rss, type LucideIcon,
} from "lucide-react";
import type { Root } from "mdast";
import { useMemo, useRef, type ReactNode } from "react";
import Markdown, { type Components } from "react-markdown";
import { CitationButton } from "../components/evidence/CitationButton";
import { LiveMarkdownContext, MarkdownLink, markdownUrlTransform, richComponents } from "../components/markdown/rich/components";
import { richRemarkPlugins } from "../components/markdown/rich/plugins";
import { remarkCitations } from "../components/markdown/rich/remarkCitations";
import { BrandMark } from "../design/BrandMark";
import type { LiveAnswerState, LiveStep } from "./liveAnswer";
import { stepResult } from "./stepResult";
import "../components/tools/tools.css";

const CITE_LINK = /^#cite-(\d+)$/;
const UNSOURCED_LINK = "#unverified";
const INFER_LINK = /^#infer-(\d+(?:-\d+)*)$/;
const DISPUTED_LINK = /^#disputed-(\d+(?:-\d+)*)$/;
const PARTLY_LINK = /^#partly-(\d+)-(\d+)$/;

/** An answer numbers its sources 1, 2, 3 in the order the text first cites them, and lists them the same way. */
export function citationNumbers(citations: unknown[]): number[] {
  return citations.map((_, index) => index + 1);
}

/** A conversational reply with no searches or citations did not need sources. */
export function noSourcesNeeded(context: ConversationContext): boolean {
  if (context.approvalOnly) return true;
  if (context.research?.state === "asking") return true;
  if (context.intent) return context.intent === "chat" || context.intent === "followup" || context.intent === "clarify";
  return !(context.steps?.length);
}

export { withoutMarks } from "../components/evidence/citationMarks";

export function verificationNotice(coverage: OutputSection["coverage"]): string | undefined {
  if (coverage?.audit?.status === "unavailable") return "Source audit unavailable";
  if (coverage?.status === "unavailable" || coverage?.status === "failed") return "Source check unavailable";
  if (coverage?.status === "partial") {
    const unchecked = Math.max(coverage.unchecked, coverage.support?.unchecked ?? 0);
    return unchecked ? `Partially checked · ${unchecked} unchecked` : "Partially checked";
  }
}

// A nonbreaking space starts a paragraph while preserving inline delimiter boundaries.
// Remove it after the citation pass has used the parser's source offsets.
const INLINE_BOUNDARY = "\u00a0";

function remarkInlineMarkdown() {
  return (tree: Root) => {
    const paragraph = tree.children[0];
    const first = paragraph?.type === "paragraph" ? paragraph.children[0] : undefined;
    if (first?.type === "text" && first.value.startsWith(INLINE_BOUNDARY)) first.value = first.value.slice(INLINE_BOUNDARY.length);
  };
}

/** An answer, as Markdown, with its [n] citations as buttons that open the evidence. */
export function AnswerBody({ content, numbers, onCitation, supportNotes, coverage, hideCitations = false, tightCitations = false, inline = false, table }: {
  content: string;
  numbers: number[];
  onCitation?: ((index: number) => void) | undefined;
  supportNotes?: string[] | undefined;
  coverage?: ConversationContext["coverage"];
  hideCitations?: boolean;
  tightCitations?: boolean;
  inline?: boolean;
  table?: Components["table"];
}) {
  const current = useRef({ numbers, onCitation, supportNotes });
  current.current = { numbers, onCitation, supportNotes };
  // Keep the Markdown element types stable when the reader reports focus or scroll changes.
  const components = useMemo<Components>(() => {
    const withTail = (mark: ReactNode, tail: string | undefined, key?: string) =>
      tail ? <span className="gx-citation-tail" key={key}>{mark}{tail}</span> : mark;
    const citation = (number: string, tail?: string, className?: string, note?: string) => {
      const label = `[${number}]`;
      const { onCitation, numbers } = current.current;
      return withTail(<sup key={number}>{onCitation
        ? <CitationButton number={number} index={numbers.indexOf(Number(number))} className={className} note={note} onCite={onCitation}>{label}</CitationButton>
        : <span className={className} title={note}>{label}</span>}</sup>, tail, number);
    };
    const citationRun = (numbers: string, tail: string | undefined) =>
      numbers.split("-").map((number, index, all) => citation(number, index === all.length - 1 ? tail : undefined));
    return {
      ...richComponents,
      ...(table && { table }),
      a({ node, ...props }) {
        if (node?.properties.dataCitation !== true) return <MarkdownLink {...props} />;
        const { href } = props;
        const suffix = node.properties.dataCitationTail;
        const tail = typeof suffix === "string" ? suffix : undefined;
        if (href === UNSOURCED_LINK) return withTail(<sup className="unverified-mark" aria-label="Model knowledge" title="From the model's own knowledge; no source was found for it">✦</sup>, tail);
        const infer = href ? INFER_LINK.exec(href) : null;
        if (infer?.[1]) return <span className="inference-mark" title="Follows from these sources; they do not state it">inference · from {citationRun(infer[1], tail)}</span>;
        const disputed = href ? DISPUTED_LINK.exec(href) : null;
        if (disputed?.[1]) return <span className="inference-mark disputed-mark" title="Sources disagree with this statement from the model's own knowledge">disputed · by {citationRun(disputed[1], tail)}</span>;
        const partly = href ? PARTLY_LINK.exec(href) : null;
        if (partly?.[1] && partly[2]) {
          const note = current.current.supportNotes?.[Number(partly[2])];
          return citation(partly[1], tail, "is-partly", note ? `Partly supported: ${note}` : "Partly supported");
        }
        const cite = href ? CITE_LINK.exec(href) : null;
        if (cite?.[1]) return citation(cite[1], tail);
        return <MarkdownLink {...props} />;
      },
    };
  }, [table]);
  const notice = verificationNotice(coverage);
  return <div className="answer-markdown">
    <Markdown remarkPlugins={[
      ...richRemarkPlugins,
      [remarkCitations, { numbers, hide: hideCitations, tight: tightCitations }],
      ...(inline ? [remarkInlineMarkdown] : []),
    ]} components={components} urlTransform={markdownUrlTransform}>{inline ? INLINE_BOUNDARY + content : content}</Markdown>
    {notice && <p role="status" className="outputs-flag">{notice}</p>}
  </div>;
}

export function ChecklistFailures({ context }: { context: ConversationContext }) {
  const failures = context.checklistFailures ?? [];
  if (!failures.length) return null;
  return <details className="gx-ask-failures" onClick={(event) => event.stopPropagation()}>
    <summary>{failures.length} checklist {failures.length === 1 ? "item" : "items"} unmet</summary>
    <ul>{failures.map(({ item, why }, index) => <li key={index}>
      <strong dir="auto">{item}</strong>{why && <p dir="auto">{why}</p>}
    </li>)}</ul>
  </details>;
}

/** A repair is a new question about this particular saved answer, including on older turns. */
export function AnswerGaps({ message, onAsk }: {
  message: SessionMessage;
  onAsk: (question: string, options: AskRetryOptions) => void;
}) {
  const { context } = message;
  if (message.role !== "assistant" || context.interrupted || context.modelError) return null;
  const unsupported = context.coverage?.claims.filter(({ verdict }) =>
    verdict === "not" || verdict === "unsourced" || verdict === "partly",
  ).length ?? 0;
  const unmet = context.checklistFailures?.length ?? 0;
  if (!unsupported && !unmet) return null;
  return <div className="gx-answer-gaps" role="group" aria-label="Answer issues">
    <div>
      {unsupported > 0 && <span>{unsupported} {unsupported === 1 ? "claim" : "claims"} unsupported</span>}
      <ChecklistFailures context={context} />
    </div>
    {!context.excludedFromContext && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={(event) => {
      event.stopPropagation();
      onAsk("Verify and fix", { fixMessageId: message.id });
    }}>Fix them</button>}
  </div>;
}

/** "Used: Compare sources": the skill an answer followed, beside the model line. */
export function usedSkill(skill: NonNullable<ConversationContext["skill"]>): string {
  return `Used: ${skill.title}${skill.auto ? " (picked by Ask)" : ""}`;
}

const RUNNING_STEP_LABELS: Readonly<Record<string, string>> = {
  search_library: "Searching your library",
  search_web: "Searching the web",
  search_feeds: "Searching feeds",
  read_source: "Reading source",
  check: "Checking citations",
  revise: "Revising answer",
  frame: "Planning answer",
  run_python: "Running Python",
  write_file: "Writing file",
  "web.fetch": "Fetching web page",
  "library.save": "Saving to library",
  "library.organize": "Organizing library",
  "folder.export": "Exporting folder",
  command: "Running command",
  mcp: "Calling tool",
};

function runningLabel(step: Pick<AnswerStep, "tool" | "label">): string {
  const normalized = step.tool.replaceAll("_", ".");
  const base = RUNNING_STEP_LABELS[step.tool]
    ?? RUNNING_STEP_LABELS[normalized]
    ?? RUNNING_STEP_LABELS[normalized.split(".", 1)[0] ?? ""]
    ?? null;
  if (!base) return step.label;
  const sep = step.label.indexOf(" · ");
  return sep >= 0 ? `${base}${step.label.slice(sep)}` : base;
}

// Saved step dictionaries keep their wire keys. Live steps use the desktop names.
type AnswerStep = LiveStep & { wall_ms?: number };

export const STEP_ICONS: ReadonlyMap<string, LucideIcon> = new Map([
  ["search_library", Library], ["search_web", Globe2], ["search_feeds", Rss],
  ["read_source", BookOpen], ["check", ClipboardCheck],
  ["revise", PenLine], ["frame", ListChecks],
]);

const actionIcons = new Map([
  ["run_python", Code2], ["write_file", FilePenLine], ["web.fetch", Globe2],
  ["library.save", FolderPlus], ["library.organize", FolderPlus], ["folder.export", FolderOutput],
  ["command", Cpu], ["mcp", Plug],
]);

function StepError({ error }: { error: string }) {
  const lines = error.trim().split(/\r?\n/);
  const last = lines.pop();
  if (!lines.length) return <small className="gx-step-error">{last}</small>;
  return <details className="gx-step-error" onClick={(event) => event.stopPropagation()}>
    <summary>{last}</summary>
    <div>{lines.join("\n")}</div>
  </details>;
}

const sentences = typeof Intl.Segmenter === "function"
  ? new Intl.Segmenter(undefined, { granularity: "sentence" }) : null;

function StepDraft({ text }: { text: string }) {
  const full = text.trim();
  const first = sentences?.segment(full).containing(0)?.segment.trim() ?? full;
  return <details className="gx-step-draft" onClick={(event) => event.stopPropagation()}>
    <summary>
      <ChevronRight size={12} aria-hidden="true" />
      <span className="gx-step-preview" dir="auto">{first}</span>
      <span className="gx-step-expanded">Step introduction</span>
    </summary>
    <div dir="auto">{full}</div>
  </details>;
}

export function webStepTargets(step: Pick<AnswerStep, "tool" | "query">): { kind: "queries" | "url"; values: string[] } | null {
  const raw = step.query?.trim();
  if (!raw) return null;
  if (step.tool === "search_web") {
    const values = raw.split(/\r?\n+/).map((line) => line.trim()).filter(Boolean);
    return values.length ? { kind: "queries", values } : null;
  }
  if (step.tool.replaceAll("_", ".") === "web.fetch") {
    return { kind: "url", values: [raw] };
  }
  return null;
}

export function StepTargets({ step }: { step: Pick<AnswerStep, "tool" | "query"> }) {
  const targets = webStepTargets(step);
  if (!targets) return null;
  if (targets.kind === "url") {
    const url = targets.values[0]!;
    return <span className="gx-step-target" title={url} dir="ltr">{url}</span>;
  }
  return <span className="gx-step-targets" aria-label="Search queries">
    {targets.values.map((query, index) => (
      <span key={`${index}:${query}`} className="gx-step-target" dir="auto" title={query}>{query}</span>
    ))}
  </span>;
}

export function stepIcon(tool: string): LucideIcon {
  const normalized = tool.replaceAll("_", ".");
  return actionIcons.get(tool)
    ?? actionIcons.get(normalized)
    ?? actionIcons.get(normalized.split(".", 1)[0] ?? "")
    ?? STEP_ICONS.get(tool)
    ?? Library;
}

/** What the agent did to answer, including the time spent on each action. */
export function AgentSteps({ steps }: { steps: AnswerStep[] }) {
  if (!steps.length) return null;
  return <ol className="message-steps" aria-label="How this was answered">
    {steps.map((step, index) => {
      const normalizedTool = step.tool.replaceAll("_", ".");
      const action = actionIcons.get(step.tool) ?? actionIcons.get(normalizedTool) ?? actionIcons.get(normalizedTool.split(".", 1)[0] ?? "");
      const Icon = stepIcon(step.tool);
      const running = step.running ?? step.status === "running";
      const paused = !running && step.status === "paused";
      const error = running || paused ? null : step.error || (step.status === "failed" ? "Failed" : null);
      const elapsed = step.wallMs ?? step.wall_ms;
      const result = running || paused || error || action ? null : stepResult(step);
      const detail = result === 0 ? "nothing found" : typeof result === "number"
        ? `${result} ${result === 1 ? "result" : "results"}` : result;
      return <li key={step.stepId ?? step.callId ?? index} className={error ? "is-error" : paused ? "is-paused" : ""}>
        {running ? <LoaderCircle size={12} className="spin" /> : error ? <CircleAlert size={12} /> : <Icon size={12} />}
        <span>{running ? runningLabel(step) : step.label}</span>
        {detail !== null && <small>{detail}</small>}
        {!running && !paused && typeof elapsed === "number" && Number.isFinite(elapsed) && elapsed >= 0 &&
          <small className="gx-step-duration">{(elapsed / 1000).toFixed(1)}s</small>}
        {paused && <small>Waiting for approval</small>}
        {error && <StepError error={error} />}
        {!paused && <StepTargets step={step} />}
        {step.note && <div className="gx-step-note" dir="auto">{step.note}</div>}
        {step.draftText?.trim() && <StepDraft text={step.draftText} />}
      </li>;
    })}
  </ol>;
}

/** "Searches 5/8 · Reads 2/4": how much of a research budget is used. */
export function researchUsage(used: { searches: readonly [number, number]; reads: readonly [number, number] }): string {
  return `Searches ${used.searches[0]}/${used.searches[1]} · Reads ${used.reads[0]}/${used.reads[1]}`;
}

/** What a research answer set out to find, above its steps while it runs. */
function LiveResearch({ research }: { research: NonNullable<LiveAnswerState["research"]> }) {
  const used: ResearchUsed = research.used ?? { searches: [0, research.limits.searches], reads: [0, research.limits.reads] };
  return <section className="research-plan is-live" aria-label="Research plan">
    {research.coreQuestion && <p className="research-core">{research.coreQuestion}</p>}
    <ol>{research.subQuestions.map((item) => <li key={item.id}>{item.text}</li>)}</ol>
    <small>{researchUsage(used)}</small>
  </section>;
}

export function savedResearchPlan(context: ConversationContext) {
  const research = context.research;
  return research && research.state !== "asking" && (research.coreQuestion || context.work?.subQuestions?.length)
    ? research : null;
}

/** A saved research answer's plan, folded away: its core question, sub-questions and what each found. */
export function ResearchPlan({ context }: { context: ConversationContext }) {
  const research = savedResearchPlan(context);
  if (!research) return null;
  const subQuestions = context.work?.subQuestions ?? [];
  const found = (id: string) => (context.work?.findings ?? []).filter((item) => item.serves === id).length;
  return <details className="research-plan" onClick={(event) => event.stopPropagation()}>
    <summary><ChevronRight size={12} />Research plan</summary>
    {research.coreQuestion && <p className="research-core">{research.coreQuestion}</p>}
    <ol>{subQuestions.map((item) => <li key={item.id}>{item.text}{found(item.id) > 0 && <small>{found(item.id)} {found(item.id) === 1 ? "source" : "sources"}</small>}</li>)}</ol>
    <small>{researchUsage({ searches: [research.used.searches, research.limits.searches], reads: [research.used.reads, research.limits.reads] })}</small>
  </details>;
}

export function AnswerHistory({ context }: { context: ConversationContext }) {
  return <>
    {context.excludedFromContext && <p className="gx-rebuilt-note" role="note">Not in current context</p>}
    {context.rebuiltNotice && <p className="gx-rebuilt-note" role="note" dir="auto">{context.rebuiltNotice}</p>}
    <ResearchPlan context={context} />
    <AgentSteps steps={context.steps ?? []} />
  </>;
}

const planStates: Record<AskPlanItemOut["state"], string> = {
  open: "Open", supported: "Supported", contested: "Contested", gap: "Gap",
};

function AnswerPlan({ items }: { items: AskPlanItemOut[] }) {
  return <ol className="gx-answer-plan" aria-label="Research plan">
    {items.map(({ id, text, state, refs }) => <li key={id}>
      <span className="gx-plan-state" data-state={state}>{planStates[state]}</span>
      <div dir="auto">{text}
        {refs.map((ref) => <span key={ref} className="gx-plan-ref" role="img"
          aria-label={`Evidence reference ${ref}`}>[{ref}]</span>)}
      </div>
    </li>)}
  </ol>;
}

/** The answer while it is being written: the searches so far, then the text as it arrives. */
export function LiveAnswer({ state, className = "" }: { state: LiveAnswerState; className?: string }) {
  const activeStep = state.steps.filter((step) => step.running).at(-1);
  return <article className={`conversation-message role-assistant is-live ${className}`} aria-live="polite" aria-busy={!state.checking}>
    <div className="message-author"><span className="assistant-mark"><BrandMark size={14} busy /></span><span>Gunther</span></div>
    {state.planItems?.length ? <AnswerPlan items={state.planItems} />
      : state.research && <LiveResearch research={state.research} />}
    <AgentSteps steps={state.steps} />
    {state.text && <div className="message-body">
      <LiveMarkdownContext.Provider value={true}>
        <AnswerBody content={state.text} numbers={[]} hideCitations />
      </LiveMarkdownContext.Provider>
    </div>}
    {state.checking
      ? <div className="live-wait gx-claim-check" role="status">
        <ClipboardCheck size={13} aria-hidden="true" /><small>Checking claims…</small>
      </div>
      : (!state.text || activeStep) && <div className="live-wait" role="status">
        <span><i /><i /><i /></span>
        <small>{activeStep && state.text ? runningLabel(activeStep) + "…"
          : state.steps.length ? "Reading what it found…" : "Working out what to look up…"}</small>
      </div>}
  </article>;
}
