import type { AskRetryOptions, ConversationCitation, KnowledgeSessionSummary, SessionMessage } from "@gunther/contracts";
import { ArrowUp, Globe2, MessageSquareText, Plus, Search, Square, X } from "lucide-react";
import { useEffect, useRef, useState, type FormEvent } from "react";
import type { KnowledgeBase } from "../../atlas";
import { BrandMark } from "../../design/BrandMark";
import { LibraryPicker } from "../../items/LibraryPicker";
import { SpeakerButton } from "../../speech/SpeakerButton";
import { AgentSteps, AnswerBody, LiveAnswer, ResearchPlan, citationNumbers, usedSkill } from "../../pages/AnswerBody";
import { EvidencePanel } from "../evidence/EvidencePanel";
import { CitationDetails } from "../evidence/CitationButton";
import { isWebCitation } from "../evidence/citationKind";
import type { LiveAnswerState } from "../../pages/liveAnswer";
import type { ItemRef } from "../../items/itemRef";
import { useAutosize } from "../../services/useAutosize";
import { InterruptedNote, isInterrupted } from "../../pages/interrupted";
import { DictationStatus, MicGlyph } from "../Dictation";
import { useDictatedField } from "../../services/useDictatedField";
import { formatCombo, withShortcut } from "../../shortcuts/shortcuts";
import { SkillChip, type SkillBudget } from "./skills";

interface HomeAskProps {
  /** What is in the search box, the question Ask would take. */
  query: string;
  bases: KnowledgeBase[];
  messages: SessionMessage[];
  pending: string | null;
  live: LiveAnswerState | null;
  error: string | null;
  /** A conversation is on screen (or being started). */
  active: boolean;
  skill?: string | null;
  budget?: SkillBudget;
  onBudgetChange?: (budget: SkillBudget) => void;
  onRemoveSkill?: () => void;
  onAsk: (question: string, retry?: AskRetryOptions) => void;
  onCancel: () => void;
  onClose: () => void;
  onNew: () => void;
  onFile: (libraryId: string) => void;
  onOpenSource: (item: ItemRef) => void;
  /** The search results the conversation covered; offered in its header when there are some. */
  results?: { open: boolean; onToggle: () => void } | undefined;
}

function Sources({ citations, onOpen }: { citations: ConversationCitation[]; onOpen: (citation: ConversationCitation, index: number) => void }) {
  if (!citations.length) return null;
  return <ol className="gx-home-sources" aria-label="Sources cited">
    {citations.map((citation, index) => <li key={citation.id}>
      <i>{index + 1}</i>
      <button type="button" onClick={() => onOpen(citation, index)} title={citation.quote} aria-label={`Show evidence ${index + 1}: ${citation.sourceTitle}`}>
        {isWebCitation(citation) && <Globe2 size={12} />}<span>{citation.sourceTitle}</span><small>{citation.locator}</small>
      </button>
    </li>)}
  </ol>;
}

/** Ask Gunther from Home: an offer beside a search, and the conversation once it starts. */
export function HomeAsk({ query, bases, messages, pending, live, error, active, skill, budget, onBudgetChange, onRemoveSkill,
  onAsk, onCancel, onClose, onNew, onFile, onOpenSource, results }: HomeAskProps) {
  const [followUp, setFollowUp] = useState("");
  const [evidence, setEvidence] = useState<{ citation: ConversationCitation; index: number } | null>(null);
  const busy = pending !== null;
  // Research still gathering is stopped to write from what it found; once writing, Stop stops.
  const stopLabel = live?.research && !live.text ? "Stop and write" : null;
  const dictation = useDictatedField(followUp, setFollowUp, { enabled: active });
  const field = useRef<HTMLTextAreaElement>(null);
  useAutosize(field, followUp, 200);
  const tail = useRef<HTMLDivElement>(null);
  const card = useRef<HTMLElement>(null);
  // When the conversation opens it comes into view, so the change is seen.
  useEffect(() => {
    if (!active) {
      setEvidence(null);
      return;
    }
    const reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    card.current?.scrollIntoView?.({ block: "nearest", behavior: reduceMotion ? "auto" : "smooth" });
  }, [active]);
  // A new question brings the latest exchange into view once; after that the page is the reader's.
  useEffect(() => { if (pending !== null) tail.current?.scrollIntoView({ block: "nearest" }); }, [pending]);

  if (!active) {
    if (!query.trim()) return null;
    return <section className="gx-home-ask" aria-label="Ask Gunther">
      <button type="button" className="gx-home-ask-offer" onClick={() => onAsk(query)}>
        <BrandMark size={20} />
        <strong>Ask Gunther</strong>
        <kbd>{formatCombo("mod+enter")}</kbd>
      </button>
    </section>;
  }

  const send = (event: FormEvent) => {
    event.preventDefault();
    const text = followUp.trim();
    if (!text || busy || dictation.dictating) return;
    dictation.discard();
    setFollowUp("");
    onAsk(text);
  };

  return <section ref={card} className="gx-home-ask is-open" aria-label="Conversation with Gunther">
    <header>
      <span className="gx-home-ask-title"><BrandMark size={17} busy={busy} />Ask Gunther<small aria-live="polite">{busy ? "Answering…" : ""}</small></span>
      <div className="gx-home-ask-actions">
        {results && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={results.onToggle} aria-pressed={results.open}><Search size={13} />{results.open ? "Hide search results" : "Search results"}</button>}
        <div className="gx-home-filing">
          {bases.length > 0 && <span aria-hidden="true">File in</span>}
          <LibraryPicker bases={bases} value="" onChange={onFile} label="File in a library" disabled={busy || !messages.length} />
        </div>
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={onNew} disabled={busy}><Plus size={13} />New</button>
        <button type="button" className="gx-icon-button" onClick={onClose} aria-label="Close conversation" title="Close (it stays under Recent)"><X size={14} /></button>
      </div>
    </header>
    <div className="gx-home-thread">
      {messages.map((message) => message.role === "user"
        ? <article key={message.id} className={`gx-home-question ${isInterrupted(message) ? "is-interrupted" : ""}`}>
            <p>{message.content}</p>
            {message.context.interrupted && <InterruptedNote message={message} disabled={busy} onRetry={() => onAsk(message.content, message.context.askFailure?.options)} onEdit={() => { setFollowUp(message.content); field.current?.focus(); }} />}
          </article>
        : <article key={message.id} className="gx-home-answer">
            <ResearchPlan context={message.context} />
            <AgentSteps steps={message.context.steps ?? []} />
            <CitationDetails.Provider value={message.citations}>
              <AnswerBody content={message.content} numbers={citationNumbers(message.citations)} onCitation={(index) => { const citation = message.citations[index]; if (citation) setEvidence({ citation, index }); }} supportNotes={message.context.supportNotes} coverage={message.context.coverage} />
            </CitationDetails.Provider>
            {message.context.modelError && <p className="message-model-error" role="note">{message.context.modelError}{message.citations.length > 0 && " The quotes stand in for its answer."}</p>}
            <Sources citations={message.citations} onOpen={(citation, index) => setEvidence({ citation, index })} />
            <footer><SpeakerButton message={message} /><small>{[message.context.modelLabel, message.context.effortLabel, message.context.skill ? usedSkill(message.context.skill) : null].filter(Boolean).join(" · ")}</small></footer>
          </article>)}
      {pending !== null && <>
        <article className="gx-home-question"><p>{pending}</p></article>
        {live && <LiveAnswer state={live} className="gx-home-live" />}
      </>}
      {error && <p className="gx-inline-alert" role="alert">{error}</p>}
      <div ref={tail} />
    </div>
    <div className="gx-home-followup-wrap">
      {dictation.dictating && <DictationStatus className="gx-home-dictation" state={dictation.state} level={dictation.level} />}
      <form className={`gx-home-followup ${dictation.dictating ? "is-dictating" : ""}`} onSubmit={send}>
        {skill && onRemoveSkill && <div className="gx-home-followup-skill">
          <SkillChip command={skill} {...(budget ? { budget } : {})} {...(onBudgetChange ? { onBudgetChange } : {})}
            onRemove={() => { onRemoveSkill(); field.current?.focus(); }} />
        </div>}
        <textarea ref={field} rows={1} value={followUp} onChange={(event) => setFollowUp(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) { event.preventDefault(); event.currentTarget.form?.requestSubmit(); } }} placeholder={messages.length ? "Ask a follow-up…" : "Ask a question…"} aria-label="Ask a follow-up" disabled={busy} onFocus={dictation.claim} />
        <button type="button" className={`gx-tool gx-tool-icon gx-mic ${dictation.dictating ? "is-on" : ""} is-${dictation.state}`} onClick={dictation.toggle} disabled={busy} aria-pressed={dictation.listening} aria-label={dictation.listening ? "Stop voice input" : "Voice input"} title={dictation.error ?? withShortcut(dictation.listening ? "Stop voice input" : "Speak instead of typing", "dictate")}><MicGlyph state={dictation.state} /></button>
        {busy
          ? <button type="button" className={`gx-send is-stop ${stopLabel ? "has-label" : ""}`} onClick={onCancel} aria-label={stopLabel ?? "Stop"}><Square size={12} fill="currentColor" />{stopLabel && <span>{stopLabel}</span>}</button>
          : <button type="submit" className="gx-send" disabled={!followUp.trim() || dictation.dictating} aria-label="Send"><ArrowUp size={16} /></button>}
      </form>
    </div>
    {evidence && <EvidencePanel citation={evidence.citation} index={evidence.index} onClose={() => setEvidence(null)} onOpenSource={(id) => { setEvidence(null); onOpenSource({ type: "source", id }); }} />}
  </section>;
}

/** The latest conversations, to pick one back up. */
export function RecentQuestions({ items, onOpen }: { items: KnowledgeSessionSummary[]; onOpen: (id: string) => void }) {
  if (!items.length) return null;
  return <div className="gx-home-column gx-home-recent-questions">
    <header><h2>Recent questions</h2></header>
    {items.map((item) => <button type="button" className="gx-row" key={item.id} onClick={() => onOpen(item.id)}>
      <span className="gx-kind-icon"><MessageSquareText size={15} /></span>
      <span className="gx-row-body"><strong>{item.title}</strong><small>{item.summary || "Conversation"}</small></span>
    </button>)}
  </div>;
}

