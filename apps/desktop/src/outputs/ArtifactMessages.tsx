import type { ArtifactChange, ArtifactConversationMessage, ArtifactPending, ArtifactSummary, OutputKind } from "@gunther/contracts";
import { BookOpen, Check, ChevronRight, CircleAlert, CircleHelp, ClipboardCheck, FilePlus2, Globe2, Library, ListChecks, LoaderCircle, MessageSquare, Minus, PenLine, Save, type LucideIcon } from "lucide-react";
import { BrandMark } from "../design/BrandMark";
import { AnswerBody, citationNumbers } from "../pages/AnswerBody";

/** One line of what the agent did in a turn: a search, a slide written, a check. */
export interface StepLine {
  id: string;
  /** The kind of action, when it is known (a live turn knows it; a stored one does not). */
  action?: string | undefined;
  state: "waiting" | "running" | "done" | "failed" | "skipped";
  label: string;
  note: string;
}

const STEP_ICON: Record<string, LucideIcon> = {
  search_library: Library, search_web: Globe2, read_source: BookOpen, understand: ListChecks, plan: ListChecks, write: PenLine, edit: PenLine,
  check: ClipboardCheck, review: ClipboardCheck, save: Save, answer: MessageSquare, ask: CircleHelp, reply: MessageSquare, select: FilePlus2,
};

/** The agent's steps, one line each, in the look of Ask's search steps. */
export function TurnSteps({ steps }: { steps: StepLine[] }) {
  if (!steps.length) return null;
  return <ol className="message-steps artifact-steps" aria-label="What the agent did">
    {steps.map((step) => {
      const Icon = step.state === "running" ? LoaderCircle : step.state === "failed" ? CircleAlert : step.state === "skipped" ? Minus : step.state === "waiting" ? Minus : (step.action && STEP_ICON[step.action]) || Check;
      return <li key={step.id} className={step.state === "failed" ? "is-error" : step.state === "waiting" || step.state === "skipped" ? "is-quiet" : ""}>
        <Icon size={12} className={step.state === "running" ? "spin" : undefined} aria-hidden="true" />
        <span title={step.label}>{step.label}</span>
        {step.note && step.state !== "running" && <small title={step.note}>{step.note}</small>}
      </li>;
    })}
  </ol>;
}

/** A finished turn's steps, folded into one line that opens to the list. */
export function FoldedSteps({ steps }: { steps: StepLine[] }) {
  const worked = steps.filter((step) => step.state !== "skipped");
  if (!worked.length) return null;
  return <details className="artifact-folded-steps">
    <summary><ChevronRight size={12} aria-hidden="true" />Worked: {worked.length} {worked.length === 1 ? "step" : "steps"}</summary>
    <TurnSteps steps={steps} />
  </details>;
}

const isRecord = (value: unknown): value is Record<string, unknown> => Boolean(value) && typeof value === "object" && !Array.isArray(value);

/** The steps a stored turn kept. */
export function stepsOf(payload: Record<string, unknown>): StepLine[] {
  const steps = Array.isArray(payload.steps) ? payload.steps : [];
  return steps.filter(isRecord).filter((step) => typeof step.id === "string" && typeof step.label === "string").map((step) => ({
    id: step.id as string,
    state: (["running", "done", "failed", "skipped"].includes(step.state as string) ? step.state : "done") as StepLine["state"],
    label: step.label as string,
    note: typeof step.note === "string" ? step.note : "",
  }));
}
/** The changes a stored turn made. */
export function changesOf(payload: Record<string, unknown>): ArtifactChange[] {
  const changes = Array.isArray(payload.changes) ? payload.changes : [];
  return changes.filter(isRecord).filter((change) => typeof change.heading === "string" && typeof change.what === "string").map((change) => ({
    position: typeof change.position === "number" ? change.position : null,
    was: typeof change.was === "number" ? change.was : null,
    heading: change.heading as string,
    what: change.what as ArtifactChange["what"],
    note: typeof change.note === "string" ? change.note : "",
  }));
}
const optionsOf = (payload: Record<string, unknown>): string[] => Array.isArray(payload.options) ? payload.options.filter((item): item is string => typeof item === "string") : [];

/** "Slide 4 · Costs — shortened", "Added slide 7 · Results", "Removed slide 5 · Costs". */
export function describeChange(change: ArtifactChange, unit: string): string {
  // The note is what the writer was told; a row keeps it short.
  const full = change.note.trim().replace(/\s+/g, " ");
  const note = full.length > 90 ? `${full.slice(0, 89).trimEnd()}…` : full;
  const tail = note && full.toLowerCase() !== change.heading.trim().toLowerCase() ? ` — ${note}` : "";
  if (change.what === "added") return `Added ${unit} ${change.position ?? ""} · ${change.heading}`.replace(/ {2,}/g, " ");
  if (change.what === "deleted") return `Removed ${unit} ${change.was ?? ""} · ${change.heading}${tail}`.replace(/ {2,}/g, " ");
  if (change.what === "moved") return `Moved ${unit} ${change.was ?? "?"} to ${change.position ?? "?"} · ${change.heading}${tail}`;
  return `${unit[0]!.toUpperCase()}${unit.slice(1)} ${change.position ?? ""} · ${change.heading} — ${note || change.what}`.replace(/ {2,}/g, " ");
}

/** What a message of the user's was about, in words. */
export function aboutOf(payload: Record<string, unknown>, unit: string): string | null {
  const focus = isRecord(payload.focus) ? payload.focus : null;
  if (!focus || focus.selected !== true) return null;
  const quote = typeof focus.quote === "string" ? focus.quote : "";
  if (quote) return `“${quote.length > 80 ? `${quote.slice(0, 79)}…` : quote}”`;
  return typeof focus.section === "number" ? `${unit[0]!.toUpperCase()}${unit.slice(1)} ${focus.section}` : null;
}

const USER_WORDS: Record<string, string> = { start: "Just start", continue: "Continue", approve: "Approve & Generate" };

function userWords(message: ArtifactConversationMessage, messages: ArtifactConversationMessage[]) {
  const { answer, questionMessageId } = message.payload;
  if (message.kind === "answer" && isRecord(answer)) {
    if (answer.type === "use_settings") return "Use current settings";
    if (answer.type === "text" && typeof answer.text === "string") return answer.text;
    if (answer.type === "choice" && typeof answer.index === "number") {
      const question = messages.find((entry) => entry.id === questionMessageId);
      const choice = question && optionsOf(question.payload)[answer.index];
      return choice ?? (message.text || `Choice ${answer.index + 1}`);
    }
  }
  if (message.kind === "plan") return message.text || (isRecord(message.payload.setup) ? "Plan this output" : "Update plan");
  return message.text || USER_WORDS[message.kind] || "";
}

/** The chat of an Artifacts conversation, as the service stored it. */
export function ArtifactMessageList({ messages, pending, history = [], citations = [], kind, unitLabel, lineageId, busy, onOption, onStart, onContinue, onRetry, onOpenPart, onOpenVersion, onCite, earlier = false }: {
  messages: ArtifactConversationMessage[];
  /** The question waiting for an answer, if any: only that message offers its options. */
  pending?: ArtifactPending | null;
  history?: ArtifactSummary[];
  /** The open version's sources: a number in an answer opens the one it names. */
  citations?: unknown[];
  /** What the conversation's artifact is made of (a deck's parts are slides). */
  kind: OutputKind | null;
  unitLabel: (kind: OutputKind | null) => string;
  lineageId?: string | null;
  busy?: boolean;
  onOption?: (text: string) => void;
  onStart?: () => void;
  onContinue?: () => void;
  onRetry?: (message: ArtifactConversationMessage) => void;
  onOpenPart?: (artifactId: string | null, position: number | null) => void;
  onOpenVersion?: (item: ArtifactSummary) => void;
  onCite?: (index: number) => void;
  /** The conversation of versions that predate conversations: the messages made from them are not a record of what was said, so they are not shown. */
  earlier?: boolean;
}) {
  const hidden = (message: ArtifactConversationMessage) => earlier && (message.payload.imported === true || Boolean(message.clientRequestId?.startsWith("earlier_")));
  const shown = messages.filter((message) => !hidden(message));
  const last = shown.at(-1)?.id;
  return <>
    {shown.length < messages.length && <p className="outputs-hint">These versions were made before conversations were kept. Ask for a change here, or start a new conversation.</p>}
    <div className="aw-messages" role="log" aria-label="Artifact messages">{shown.map((message) => {
    if (message.role === "user") {
      const about = aboutOf(message.payload, unitLabel(kind));
      return <div key={message.id} className="aw-message is-user">
        <small className="aw-author">You</small>
        <p>{userWords(message, messages)}</p>
        {about && <small className="artifact-about">About {about}</small>}
      </div>;
    }
    const steps = stepsOf(message.payload);
    const version = message.artifactId ? history.find((item) => item.id === message.artifactId) ?? null : null;
    const changes = changesOf(message.payload);
    // A new artifact is all "added": its reply says what it is, and a row per part says nothing more.
    const listed = changes.every((change) => change.what === "added") ? [] : changes;
    const unit = unitLabel(version?.kind ?? kind);
    const mine = message.id === last;
    const request = typeof message.payload.to === "string"
      ? messages.find((entry) => entry.id === message.payload.to)
      : message.clientRequestId ? messages.find((entry) => entry.role === "user" && entry.clientRequestId === message.clientRequestId) : null;
    const planning = request && (request.kind === "plan" || request.kind === "approve" || isRecord(request.payload.answer));
    return <div key={message.id} className="aw-message is-assistant">
      <small className="aw-author"><span className="aw-agent-mark"><BrandMark size={17} /></span>Gunther</small>
      <div className="artifact-reply">
      <FoldedSteps steps={steps} />
      {message.kind === "answer"
        ? <AnswerBody content={message.text} numbers={citationNumbers(citations)} {...(onCite ? { onCitation: onCite } : {})} />
        : message.kind === "reply"
          ? <AnswerBody content={message.text} numbers={[]} />
          : message.kind === "stopped"
            ? <p>{planning ? "Stopped." : "Stopped. Nothing was saved."}</p>
            : message.kind === "failed"
              ? <p className="artifact-failed" role="alert">{message.text || "The request wasn’t handled."}</p>
              : <p>{message.text || (message.kind === "planned" ? "Plan updated." : "")}</p>}
      {message.kind === "question" && !planning && pending?.messageId === message.id && !busy && onOption && <div className="artifact-pills" role="group" aria-label="Answers">
        {optionsOf(message.payload).map((option, index) => <button type="button" key={index} className="artifact-pill" onClick={() => onOption(option)}>{option}</button>)}
        {onStart && <button type="button" className="artifact-pill is-quiet" onClick={onStart}>Just start</button>}
      </div>}
      {message.kind === "result" && listed.length > 0 && <ul className="artifact-changes" aria-label="What changed">
        {listed.map((change, index) => <li key={index}>{onOpenPart
          ? <button type="button" className="artifact-change-row" onClick={() => onOpenPart(message.artifactId, change.position)}>{describeChange(change, unit)}<ChevronRight size={11} aria-hidden="true" /></button>
          : describeChange(change, unit)}</li>)}
      </ul>}
      {message.kind === "result" && version && onOpenVersion && <button type="button" className="artifact-result-link" onClick={() => onOpenVersion(version)}>{version.lineageId !== lineageId && <small>{version.title}</small>}Open v{version.versionNumber}<ChevronRight size={12} /></button>}
      {message.kind === "paused" && mine && !planning && onContinue && <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={busy} onClick={onContinue}>Continue</button>}
      {message.kind === "failed" && mine && !planning && request?.kind !== "build" && onRetry && <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" disabled={busy} onClick={() => onRetry(message)}>Retry</button>}
    </div></div>;
  })}</div>
  </>;
}
