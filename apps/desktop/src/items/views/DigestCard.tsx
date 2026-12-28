import type { DigestCitation, SourceDigest, SourceDigestState } from "@gunther/contracts";
import { ArrowUp, CircleAlert, LoaderCircle, RefreshCw, Sparkles } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { knowledgeApi } from "../../api";

type Profile = SourceDigest["profile"];

/** What each kind of capture is summarized as, and what its sections are called. */
const PROFILE_TEXT: Record<Profile, { heading: string; points: string; actions: string }> = {
  lecture: { heading: "Study notes", points: "Key ideas", actions: "Homework and next steps" },
  meeting: { heading: "Meeting notes", points: "Decisions and key points", actions: "Action items" },
  memo: { heading: "The thought, clearly", points: "Ideas", actions: "To do" },
  image: { heading: "What it shows", points: "Key points", actions: "To do" },
  table: { heading: "About this table", points: "What stands out", actions: "To do" },
  paper: { heading: "Summary", points: "Contributions and findings", actions: "To do" },
  document: { heading: "Summary", points: "Key points", actions: "To do" },
  web: { heading: "Summary", points: "Key points", actions: "To do" },
  note: { heading: "Summary", points: "Key points", actions: "To do" },
};

const POLL_MS = 2_500;
const POLL_LIMIT = 120;

function engineLabel(digest: SourceDigest): string {
  // The provider by name ("DeepSeek", "Kimi", "My server"); older summaries say "openai" / "deepseek".
  const legacy: Record<string, string> = { openai: "OpenAI", deepseek: "DeepSeek" };
  return `Written by ${legacy[digest.engine] ?? digest.engine}${digest.model ? ` ${digest.model}` : ""}`;
}

/**
 * A capture's summary. Each key point can open the passages it came from.
 */
export function DigestCard({ sourceId, workspaceId, onWritten, onCite, onAsk }: {
  sourceId: string;
  workspaceId?: string;
  onWritten?: () => void;
  onCite?: (digest: SourceDigest, citation: DigestCitation) => void;
  onAsk?: (question: string, submit: boolean) => void;
}) {
  const [status, setStatus] = useState<SourceDigestState | null>(null);
  const [asking, setAsking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  // Bumped to follow a summary being written again.
  const [follow, setFollow] = useState(0);
  const polls = useRef(0);
  const wasWaiting = useRef(false);
  const onWrittenRef = useRef(onWritten);
  onWrittenRef.current = onWritten;

  useEffect(() => {
    setStatus(null);
    setOpen(null);
    wasWaiting.current = false;
  }, [sourceId, workspaceId]);

  useEffect(() => {
    let active = true;
    let timer: number | undefined;
    polls.current = 0;
    const tick = async () => {
      try {
        const next = await knowledgeApi.sourceDigest(sourceId, workspaceId ? { workspaceId } : undefined);
        if (!active) return;
        setStatus(next);
        const waiting = next.state === "reading" || next.state === "writing";
        // A summary may retitle a capture that still had a placeholder name.
        if (wasWaiting.current && next.state === "ready") onWrittenRef.current?.();
        wasWaiting.current = waiting;
        if (waiting && polls.current < POLL_LIMIT) {
          polls.current += 1;
          timer = window.setTimeout(() => void tick(), POLL_MS);
        }
      } catch {
        // The source remains readable if its summary is unavailable.
      }
    };
    void tick();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [follow, sourceId, workspaceId]);

  const writeAgain = async () => {
    setAsking(true);
    setError(null);
    try {
      setStatus(await knowledgeApi.writeSourceDigest(sourceId, workspaceId ? { workspaceId } : undefined));
      wasWaiting.current = true;
      setFollow((value) => value + 1);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The summary could not be written.");
    } finally {
      setAsking(false);
    }
  };

  if (!status || (status.state === "off" && status.offReason !== "no_key")) return null;
  if (status.state === "off") {
    return <section className="gx-digest is-empty" aria-label="Summary">
      <p className="gx-digest-waiting"><Sparkles size={14} />Summaries need an API key. Add one in Settings → Models.</p>
    </section>;
  }
  const digest = status.digest;
  const waiting = status.state === "reading" || status.state === "writing";

  if (!digest) {
    if (waiting) {
      return <section className="gx-digest is-waiting" aria-label="Summary" aria-busy="true">
        <p className="gx-digest-waiting"><LoaderCircle className="spin" size={14} />{status.state === "reading" ? "Reading it first, then writing a summary…" : "Writing a summary…"}</p>
      </section>;
    }
    const failed = status.state === "failed";
    return <section className={`gx-digest is-empty ${failed ? "is-failed" : ""}`} aria-label="Summary">
      <p className="gx-digest-waiting" role={failed ? "alert" : undefined}>{failed ? <CircleAlert size={14} /> : <Sparkles size={14} />}{failed ? status.error ?? "The model could not write the summary." : "No summary yet."}</p>
      <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={asking} onClick={() => void writeAgain()}>{asking ? <LoaderCircle className="spin" size={13} /> : failed ? <RefreshCw size={13} /> : <Sparkles size={13} />}{failed ? "Try again" : "Summarize"}</button>
      {error && <p className="gx-digest-error" role="alert">{error}</p>}
    </section>;
  }

  const text = PROFILE_TEXT[digest.profile] ?? PROFILE_TEXT.document;
  return <section className="gx-digest" aria-label={text.heading}>
    <header className="gx-digest-head">
      <Sparkles size={14} />
      <h2>{text.heading}</h2>
      <span className="gx-digest-fill" />
      {status.stale && <span className="gx-digest-status">Outdated</span>}
      {waiting
        ? <span className="gx-digest-status"><LoaderCircle className="spin" size={12} />Writing again…</span>
        : <button type="button" className="gx-icon-button" disabled={asking} onClick={() => void writeAgain()} title={status.stale ? "The source changed. Write the summary again" : "Write the summary again"} aria-label="Write the summary again"><RefreshCw size={13} /></button>}
    </header>
    {digest.overview && <p className="gx-digest-overview">{digest.overview}</p>}
    {digest.keyPoints.length > 0 && <>
      <h3>{text.points}</h3>
      <ul className="gx-digest-points">
        {digest.keyPoints.map((point, index) => {
          const id = `${index}`;
          const expanded = open === id;
          return <li key={id}>
            <span>{point.text}</span>
            {onCite ? point.citations.map((citation) => <button key={citation.blockId} type="button"
              className="gx-digest-cite" aria-label={`Inspect citation ${citation.number}`} data-opens-evidence
              onClick={() => onCite(digest, citation)}>{citation.number}</button>)
              : point.citations.length > 0 && <button
              type="button"
              className={`gx-digest-cite ${expanded ? "is-open" : ""}`}
              aria-expanded={expanded}
              aria-label={`${expanded ? "Hide" : "Show"} the ${point.citations.length === 1 ? "passage" : "passages"} this comes from`}
              title="Where this comes from"
              onClick={() => setOpen(expanded ? null : id)}
            >{point.citations.map((citation) => citation.number).join(", ")}</button>}
            {expanded && point.citations.map((citation) => <blockquote key={citation.blockId} className="gx-digest-quote">
              <p>{citation.quote}</p>
              {citation.locator && <cite>{citation.locator}</cite>}
            </blockquote>)}
          </li>;
        })}
      </ul>
    </>}
    {digest.actionItems.length > 0 && <>
      <h3>{text.actions}</h3>
      <ul className="gx-digest-actions">{digest.actionItems.map((item) => <li key={item}>{item}</li>)}</ul>
    </>}
    {digest.openQuestions.length > 0 && <>
      <h3>Open questions</h3>
      <ul className="gx-digest-list">{digest.openQuestions.map((item) => <li key={item}>
        {onAsk ? <DigestQuestion text={item} onAsk={onAsk} /> : item}
      </li>)}</ul>
    </>}
    {digest.terms.length > 0 && (onAsk ? <>
      <h3>Terms</h3>
      <ul className="gx-digest-list">{digest.terms.map((term) => <li key={term}><DigestQuestion text={term} onAsk={onAsk} /></li>)}</ul>
    </> : <p className="gx-digest-terms">{digest.terms.map((term) => <span key={term}>{term}</span>)}</p>)}
    <footer className="gx-digest-foot">
      {engineLabel(digest)} from the saved original{status.stale ? " · the source has changed since" : ""}. Use the original to verify the summary.
    </footer>
    {(error ?? status.error) && <p className="gx-digest-error" role="alert">{error ?? `Writing it again failed: ${status.error}`}</p>}
  </section>;
}

function DigestQuestion({ text, onAsk }: { text: string; onAsk: (question: string, submit: boolean) => void }) {
  return <span className="gx-digest-question">
    <button type="button" className="gx-link" onClick={() => onAsk(text, false)}>{text}</button>
    <button type="button" className="gx-icon-button" aria-label={`Send ${text} to Chat`} onClick={() => onAsk(text, true)}><ArrowUp size={13} /></button>
  </span>;
}
