import type {
  AskRetryOptions, ConversationBriefInput, ConversationCitation, KnowledgeSession, SessionMessage, ToolApprovalOut, ToolDeliverableOut,
} from "@gunther/contracts";
import { ArrowLeft, Check, ClipboardCheck, Code2, Globe2, Inbox, Plus, RotateCcw, Rss, X } from "lucide-react";
import { useEffect, useId, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { createPortal } from "react-dom";
import type { KnowledgeBase } from "../../atlas";
import { BrandMark } from "../../design/BrandMark";
import type { ItemRef } from "../../items/itemRef";
import { LibraryPicker } from "../../items/LibraryPicker";
import { AnswerBody, AnswerGaps, AnswerHistory, LiveAnswer, citationNumbers, usedSkill } from "../../pages/AnswerBody";
import { EvidencePane, answerCheckClaims, type EvidenceTarget } from "../../pages/EvidencePane";
import { citationSummary, claimVerdict, runReceiptCitation } from "../../pages/EvidencePrimitives";
import { InterruptedNote, isInterrupted } from "../../pages/interrupted";
import { isApproval, type LiveAnswerState } from "../../pages/liveAnswer";
import type { ApprovalActions, SavedApproval } from "../../pages/useAnswerRun";
import { captureExternalFind, externalFindKey, webFindOf, type WebFind } from "../../pages/useImportWebFind";
import { useEscape } from "../../shortcuts/shortcuts";
import { SpeakerButton } from "../../speech/SpeakerButton";
import type { SourceUpdate } from "../../trash/trash";
import { CitationDetails } from "../evidence/CitationButton";
import { isExternalCitation, isFeedCitation, isRunCitation, isWebCitation } from "../evidence/citationKind";
import { RunReceiptDetail } from "../evidence/RunReceiptDetail";
import { ApprovalCard } from "../tools/ApprovalCard";
import { DeliverableList } from "../tools/DeliverableCard";
import { FollowUpEditor, FollowUpState } from "./SearchComposer";

export interface HomeAskProps {
  session: KnowledgeSession | null;
  bases: KnowledgeBase[];
  messages: SessionMessage[];
  pending: string | null;
  live: LiveAnswerState | null;
  actions?: ApprovalActions;
  error: string | null;
  active: boolean;
  composer: ReactNode;
  scopeSummary: string;
  webUsedInSession: boolean;
  workspaceId?: string | null;
  focusMessageId?: string | null;
  filing?: boolean;
  scopeReady?: boolean;
  onAsk: (question: string, retry?: AskRetryOptions) => void;
  onBackToSearch: () => void;
  onNew: () => void;
  onFile: (libraryId: string) => void;
  onOpenSource: (item: ItemRef) => void;
  onNotify: (message: string) => void;
  onApproveAndAuto?: ((approval: ToolApprovalOut, approvedQueries?: string[]) => void) | undefined;
  brief?: {
    updating: boolean;
    save: (input: ConversationBriefInput) => Promise<void>;
    retry: () => void;
    ask?: (text: string) => void;
  };
}

function isDeliverable(item: Record<string, unknown>): item is Record<string, unknown> & ToolDeliverableOut {
  return typeof item?.runId === "string" && typeof item.name === "string" && typeof item.sizeBytes === "number";
}

export function hasPendingApproval(messages: SessionMessage[], actions?: ApprovalActions) {
  return messages.some(({ context }) => {
    const card = context.pendingApproval;
    if (!isApproval(card) || card.status !== "pending") return false;
    return !actions || actions.resolve(card)?.status === "pending";
  });
}

export function isApprovalOnlyMessage(message: SessionMessage, approval?: SavedApproval): boolean {
  if (message.context.approvalOnly) return true;
  return Boolean(approval?.status === "pending" && message.content.trim() === approval.title.trim());
}

/** Home and Library Chat share the same saved cards and live approval preview. */
export function AnswerTools({ message, live, actions, onInspect, onNotify, onApproveAndAuto, suppressApprovalId, disabled }: {
  message?: SessionMessage;
  live?: LiveAnswerState;
  actions?: ApprovalActions | undefined;
  onInspect?: (index: number) => void;
  onNotify: (message: string) => void;
  onApproveAndAuto?: ((approval: ToolApprovalOut, approvedQueries?: string[]) => void) | undefined;
  suppressApprovalId?: string | null | undefined;
  disabled?: boolean;
}) {
  const [receipt, setReceipt] = useState<ToolDeliverableOut | null>(null);
  const receiptOpener = useRef<HTMLElement | null>(null);
  const closeReceipt = () => {
    setReceipt(null);
    receiptOpener.current?.focus({ preventScroll: true });
  };
  useEscape(closeReceipt, Boolean(receipt));
  const files = (message?.context.deliverables ?? []).filter(isDeliverable);
  const card = live?.pendingApproval ?? message?.context.pendingApproval;
  const resolved = isApproval(card) ? actions ? actions.resolve(card) : card : undefined;
  const approval = suppressApprovalId && resolved?.id === suppressApprovalId ? undefined : resolved;
  if (!files.length && approval === undefined) return null;

  const inspect = (runId: string) => {
    const index = message?.citations.findIndex((item) => item.kind === "run" && item.runId === runId) ?? -1;
    if (index >= 0 && onInspect) onInspect(index);
    else {
      receiptOpener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      setReceipt(files.find((file) => file.runId === runId) ?? null);
    }
  };
  return <>
    <DeliverableList deliverables={files} onInspectRun={inspect} onNotify={onNotify} />
    {/* A file need not be cited in the answer. Open its receipt without adding to the citation pool. */}
    {receipt && <div className="gx-tool-card">
      <button type="button" autoFocus className="gx-btn gx-btn-quiet gx-btn-sm" onClick={closeReceipt}>Close receipt</button>
      <RunReceiptDetail onNotify={onNotify} citation={runReceiptCitation(receipt.runId, receipt.name)} />
    </div>}
    {approval && <ApprovalCard approval={approval} busy={disabled || !actions || actions.busy}
      onApprove={(card, queries) => actions?.decide(card, "approve", queries)}
      onApproveAndAuto={onApproveAndAuto}
      onReject={(card) => actions?.decide(card, "reject")}
      onUndoBatch={(batchId) => actions?.undo(approval, batchId)} />}
  </>;
}

function checkSummary(message: SessionMessage) {
  let verified = 0;
  let flagged = 0;
  for (const claim of answerCheckClaims(message)) {
    const { tone } = claimVerdict(claim.verdict);
    if (tone === "verified") verified++;
    else if (tone !== "neutral") flagged++;
  }
  return [
    verified > 0 && `${verified} verified`,
    flagged > 0 && `${flagged} flagged`,
    citationSummary(message.citations) || "0 sources",
  ].filter(Boolean).join(" · ");
}

function retryOptions({ context }: SessionMessage): AskRetryOptions {
  const options = { ...context.askFailure?.options };
  if (context.knowledgeBaseIds != null) options.knowledgeBaseIds = context.knowledgeBaseIds;
  delete options.web;
  delete options.feeds;
  delete options.feedGroupIds;
  delete options.useTools;
  delete options.attachedFolderIds;
  delete options.enabledMcpServerIds;
  return options;
}

type InboxCapture = { status: "saving" | "failed"; input: WebFind & { clientCaptureId: string } }
  | { status: "saved"; sourceId: string };

// The Inbox and trash can both be visited while Home is unmounted.
let captures = new Map<string, InboxCapture>();
const subscribers = new Set<() => void>();
function subscribe(notify: () => void) {
  subscribers.add(notify);
  return () => { subscribers.delete(notify); };
}
function updateCapture(key: string, entry?: InboxCapture) {
  captures = new Map(captures);
  if (entry) captures.set(key, entry);
  else captures.delete(key);
  subscribers.forEach((notify) => notify());
}
if (typeof window !== "undefined") window.addEventListener("gunther:sources-updated", (event) => {
  const id = (event as CustomEvent<SourceUpdate>).detail?.trashedSourceId;
  if (!id) return;
  for (const [key, entry] of captures) {
    if (entry.status === "saved" && entry.sourceId === id) updateCapture(key);
  }
});

/** The key identifies the feed version. A retry must also respect changes to its public link. */
function useInboxCapture(workspaceId: string | null, onNotify: HomeAskProps["onNotify"]) {
  const pages = useSyncExternalStore(subscribe, () => captures);
  const capture = async (key: string, find: WebFind) => {
    if (!workspaceId) return;
    const previous = captures.get(key);
    if (previous && previous.status !== "failed") return;
    const retry = previous && (!find.feedItemId || previous.input.url === find.url);
    const input = retry ? previous.input : { ...find, clientCaptureId: crypto.randomUUID() };
    updateCapture(key, { input, status: "saving" });
    try {
      const { sourceId, note } = await captureExternalFind(input, workspaceId, null, input.clientCaptureId);
      updateCapture(key, { status: "saved", sourceId });
      window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
      window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
      onNotify(note || (input.feedItemId ? "Saved to Inbox." : "Page captured to Inbox."));
    } catch (reason) {
      updateCapture(key, { input, status: "failed" });
      onNotify(reason instanceof Error ? reason.message : "The item could not be saved. Try again.");
    }
  };

  return (citation: ConversationCitation, compact: boolean) => {
    if (!isExternalCitation(citation)) return null;
    const find = webFindOf(citation);
    const address = externalFindKey(find);
    if (!address) return null;
    const key = `${workspaceId ?? ""}::${address}`;
    const status = pages.get(key)?.status;
    const label = isFeedCitation(citation)
      ? status === "saved" ? "Saved to Inbox" : status === "saving" ? "Saving…" : "Save to Inbox"
      : status === "saved" ? "Captured to Inbox" : status === "saving" ? "Capturing…" : "Capture page to Inbox";
    const Icon = status === "saved" ? Check : status === "failed" ? RotateCcw : Inbox;
    return <button type="button" className={compact ? "gx-home-capture" : "gx-btn gx-btn-quiet gx-btn-sm gx-home-capture"}
      title={!workspaceId ? "Waiting for the workspace" : status === "failed" ? "Retry capture to Inbox" : label}
      aria-label={`${label}: ${find.title}`}
      disabled={!workspaceId || status === "saving" || status === "saved"} onClick={() => void capture(key, find)}>
      <Icon size={14} />{!compact && label}
    </button>;
  };
}

interface Inspection {
  messageId: string;
  detail: EvidenceTarget | null;
}

export function HomeAsk({
  session, bases, messages, pending, live, actions, error, active, composer, scopeSummary, webUsedInSession, workspaceId = null,
  focusMessageId, filing = false, scopeReady = true, onAsk, onBackToSearch, onNew, onFile, onOpenSource, onNotify, onApproveAndAuto, brief,
}: HomeAskProps) {
  const [inspection, setInspection] = useState<Inspection | null>(null);
  const selected = inspection && messages.find((message) => message.role === "assistant" && message.id === inspection.messageId);
  const detail = inspection?.detail ?? null;
  const page = detail?.citations[detail.index];
  const captureButton = useInboxCapture(workspaceId, onNotify);
  const editor = useRef<((text: string) => void) | null>(null);
  const conversation = useRef<HTMLElement>(null);
  const titleId = useId();
  const match = useRef<HTMLElement>(null);
  const matchId = messages.find(({ id }) => id === focusMessageId)?.id;
  const tail = useRef<HTMLDivElement>(null);
  const panelId = useId();
  const opener = useRef<HTMLElement | null>(null);
  const busy = pending !== null;
  const canFix = scopeReady && !busy && !filing && !actions?.busy && !session?.archived
    && !hasPendingApproval(messages, actions);

  const inspect = (message: SessionMessage, index?: number) => {
    if (index !== undefined && !message.citations[index]) return;
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setInspection({
      messageId: message.id,
      detail: index === undefined ? null : { contextKey: message.id, citations: message.citations, index },
    });
  };
  const closeEvidence = () => {
    setInspection(null);
    opener.current?.focus({ preventScroll: true });
  };
  useEscape(closeEvidence, active && Boolean(selected));
  useEffect(() => {
    setInspection(null);
  }, [session?.id, active]);
  useLayoutEffect(() => {
    if (active && session?.id) conversation.current?.focus({ preventScroll: true });
  }, [session?.id, active]);
  useEffect(() => {
    const article = match.current;
    if (!active || !matchId || !article) return;
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    article.scrollIntoView?.({ block: "center", behavior: reduced ? "auto" : "smooth" });
    article.style.outline = "2px solid var(--gx-focus)";
    const clear = () => { article.style.removeProperty("outline"); };
    const timer = window.setTimeout(clear, 2000);
    return () => { window.clearTimeout(timer); clear(); };
  }, [active, session?.id, matchId]);
  // Bring the latest exchange into view once, then let the reader scroll as the answer grows.
  useEffect(() => { if (active && busy && !matchId) tail.current?.scrollIntoView?.({ block: "nearest" }); }, [active, busy, matchId]);

  if (!active) return null;

  return <section ref={conversation} className="gx-home-ask is-open" tabIndex={-1} aria-labelledby={titleId}>
    <header>
      <h1 id={titleId} className="gx-home-ask-title">
        <BrandMark size={17} busy={busy} />{session?.title || "New conversation"}
        <small aria-live="polite">{busy ? "Answering…" : filing ? "Filing…" : ""}</small>
      </h1>
      <span className="gx-home-ask-scope evidence-pill">{scopeSummary}</span>
      <div className="gx-home-ask-actions">
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={onBackToSearch}><ArrowLeft size={13} />Back to Home</button>
        <div className="gx-home-filing">
          {bases.length > 0 && <span aria-hidden="true">File in</span>}
          <LibraryPicker bases={bases} value="" onChange={onFile} label="File in a library" disabled={busy || filing || actions?.busy || !messages.length} />
        </div>
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={onNew}><Plus size={13} />New</button>
      </div>
    </header>
    <div className="gx-home-thread">
      {messages.map((message) => {
        const { id, content, context, citations } = message;
        if (message.role === "user") {
          const interrupted = isInterrupted(message);
          return <article key={id} data-message-id={id} ref={matchId === id ? match : undefined}
            className={`gx-home-question${interrupted ? " is-interrupted" : ""}`}>
            <p>{content}</p>
            {interrupted && <InterruptedNote message={message} disabled={busy || filing || !!actions?.busy}
              onRetry={() => onAsk(content, retryOptions(message))} onEdit={() => editor.current?.(content)} />}
          </article>;
        }
        const expanded = selected?.id === id;
        const metadata = [context.modelLabel, context.effortLabel, context.skill && usedSkill(context.skill)].filter(Boolean).join(" · ");
        const rawApproval = context.pendingApproval;
        const savedApproval = isApproval(rawApproval) ? (actions ? actions.resolve(rawApproval) : rawApproval) : undefined;
        const approvalOnly = isApprovalOnlyMessage(message, savedApproval);
        return <article key={id} data-message-id={id} ref={matchId === id ? match : undefined} className="gx-home-answer">
          <AnswerHistory context={context} />
          {!approvalOnly && <>
            <CitationDetails.Provider value={citations}>
              <AnswerBody content={content} numbers={citationNumbers(citations)} onCitation={(index) => inspect(message, index)}
                supportNotes={context.supportNotes} coverage={context.coverage} />
            </CitationDetails.Provider>
            {canFix && <AnswerGaps message={message} onAsk={onAsk} />}
          </>}
          <AnswerTools message={message} actions={actions} disabled={filing} onNotify={onNotify}
            onInspect={(index) => inspect(message, index)}
            onApproveAndAuto={onApproveAndAuto}
            suppressApprovalId={live?.pendingApproval?.id} />
          {context.modelError && <p className="message-model-error" role="note">{context.modelError}{citations.length > 0 && " The quotes stand in for its answer."}</p>}
          {citations.length > 0 && <ol className="gx-home-sources" aria-label="Sources cited">
            {citations.map((citation, index) => <li key={citation.id}>
              <i>{index + 1}</i>
              <button type="button" onClick={() => inspect(message, index)} title={citation.quote}
                aria-label={`Show evidence ${index + 1}: ${citation.sourceTitle}`}>
                {isRunCitation(citation) && <Code2 size={12} aria-hidden />}
                {isFeedCitation(citation) && <Rss size={12} aria-hidden />}
                {isWebCitation(citation) && <Globe2 size={12} aria-hidden />}
                <span>{citation.sourceTitle}</span><small>{citation.locator}</small>
              </button>
              {!(expanded && page?.id === citation.id) && captureButton(citation, true)}
            </li>)}
          </ol>}
          {!approvalOnly && <footer>
            <SpeakerButton message={message} />
            {metadata && <small>{metadata}</small>}
            <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm gx-home-checks"
              aria-expanded={expanded} aria-controls={expanded ? panelId : undefined}
              onClick={() => expanded ? closeEvidence() : inspect(message)}>
              <ClipboardCheck size={14} />Evidence &amp; checks <small>{checkSummary(message)}</small>
            </button>
          </footer>}
        </article>;
      })}
      {pending !== null && <>
        {pending && <article className="gx-home-question"><p>{pending}</p></article>}
        {live && <LiveAnswer state={live} className="gx-home-live" />}
        {live?.pendingApproval && <AnswerTools live={live} actions={actions} disabled onNotify={onNotify} onApproveAndAuto={onApproveAndAuto} />}
      </>}
      {error && <p className="gx-inline-alert" role="alert">{error}</p>}
      <div ref={tail} />
    </div>
    <div className="gx-home-followup-wrap">
      <FollowUpState.Provider value={{ filing, evidenceOpen: Boolean(selected) }}>
        <FollowUpEditor.Provider key={session?.id} value={editor}>{composer}</FollowUpEditor.Provider>
      </FollowUpState.Provider>
    </div>
    {selected && createPortal(<aside id={panelId} className="gx-evidence gx-home-evidence-panel" aria-label="Evidence">
      <header>
        <strong>Evidence &amp; checks</strong>
        {page && captureButton(page, false)}
        <button type="button" className="gx-icon-button" autoFocus onClick={closeEvidence} aria-label="Close evidence" title="Close evidence (Esc)">
          <X size={15} />
        </button>
      </header>
      <EvidencePane session={session} selected={selected} chatVisible sources={[]} selectedSourceIds={[]} allSelected
        webEnabled={webUsedInSession} workspaceId={workspaceId} onNotify={onNotify}
        brief={brief && { ...brief, readOnly: busy || filing || Boolean(session?.archived),
          ask: brief.ask && ((text) => { setInspection(null); brief.ask?.(text); }) }}
        onFocusSources={() => undefined} onSourceCount={() => undefined}
        detail={detail}
        onOpen={(citations, index, passageSelector = false) => setInspection({
          messageId: selected.id, detail: { contextKey: selected.id, citations, index, passageSelector },
        })}
        onStep={(index) => { if (detail) setInspection({ messageId: selected.id, detail: { ...detail, index } }); }}
        onBack={() => setInspection({ messageId: selected.id, detail: null })}
        onOpenSource={(id) => { setInspection(null); onOpenSource({ type: "source", id }); }}
      />
    </aside>, document.body)}
  </section>;
}
