import { persistentStorage } from "../persistentStorage";
import type {
  ApprovalMode,
  AskRetryOptions,
  ConversationCitation,
  ConversationContext,
  KnowledgeSession,
  SessionMessage,
  ToolApprovalOut,
} from "@gunther/contracts";
import {
  Archive,
  ArrowRight,
  ArrowUp,
  Check,
  ChevronRight,
  CircleAlert,
  Copy,
  Download,
  FolderOpen,
  GitBranch,
  MoreHorizontal,
  Plus,
  Rss,
  ShieldCheck,
  Square,
  SquarePen,
  UserRound,
  X,
} from "lucide-react";
import { useAutosize } from "../services/useAutosize";
import { CapabilitiesControl } from "../components/search/CapabilitiesPopover";
import { useAskFeeds, type FeedsProps } from "../components/search/FeedsToggle";
import { AnswerTools, hasPendingApproval, isApprovalOnlyMessage } from "../components/search/HomeAsk";
import { selectSkillTools, useAskTools } from "../components/search/SearchComposer";
import { isApproval } from "./liveAnswer";
import { SkillChip, useAskSkills, useSkillMenu, type SkillBudget } from "../components/search/skills";
import { withoutTrigger } from "../components/search/TriggerMenu";
import { InterruptedNote, isInterrupted } from "./interrupted";
import { DictationStatus, MicGlyph } from "../components/Dictation";
import { useDictatedField } from "../services/useDictatedField";
import { useEscape, withShortcut } from "../shortcuts/shortcuts";
import { useCallback, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type ReactNode, type Ref } from "react";
import type { KnowledgeBase } from "../atlas";
import { ServiceUnavailableError, knowledgeApi } from "../api";
import { lastAnswerChoice, MODELS_CHANGED_EVENT, readAnswerStyle, usableChoice, useApprovalMode, useDeviceChoice, useModelMenu, useWebSearch, type AskChoice } from "../models/askModel";
import { SpeakerButton } from "../speech/SpeakerButton";
import { readAloud } from "../speech/readAloud";
import { saveBlob } from "../saveBlob";
import { AnswerBody, AnswerGaps, AnswerHistory, LiveAnswer, citationNumbers, noSourcesNeeded, usedSkill } from "./AnswerBody";
import { useAnswerRun, type ApprovalActions } from "./useAnswerRun";
import { KeyResultsStatus } from "../keyResults/KeyResultsStatus";
import { ModelPicker } from "../models/ModelPicker";
import { BrandMark } from "../design/BrandMark";
import { PopMenu } from "../contents/SectionMenu";
import { CitationDetails } from "../components/evidence/CitationButton";
import { citationSummary } from "./EvidencePrimitives";
import { LibraryWelcome } from "./LibraryWelcome";
import type { UseLibraryChats } from "./useLibraryChats";
import { isImeEvent } from "../shortcuts/ime";
import "../session.css";

const CITATION_PULSE_MS = 1_200;

export interface LibraryChatActions {
  ask: (text: string, submit: boolean) => void;
  locateCitation: (index: number, focus: boolean) => boolean;
}

interface SessionWorkspaceProps {
  base: KnowledgeBase;
  workspaceId?: string | null;
  chats: UseLibraryChats;
  sourceIds?: string[];
  sourceScopeEmpty?: boolean;
  sourceScopeSelected?: boolean;
  visible?: boolean;
  onFocusSources?: () => void;
  onClearSources?: () => void;
  chatActions?: Ref<LibraryChatActions>;
  onNotify: (message: string) => void;
  onInspectSources: (message: SessionMessage) => void;
  onInspectCitation: (message: SessionMessage, index: number) => void;
  onOpenTrace?: ((message: SessionMessage) => void) | undefined;
  traceEnabled?: boolean;
  onOnlineStatus?: ((online: boolean) => void) | undefined;
  onWebStatus?: ((status: { available: boolean; enabled: boolean }) => void) | undefined;
}

function renderInline(value: string, onCitation?: () => void) {
  return value.split(/(\*\*[^*]+\*\*|\[\d+\])/g).filter(Boolean).map((part, index) => {
    if (part.startsWith("**") && part.endsWith("**")) return <strong key={index}>{part.slice(2, -2)}</strong>;
    if (/^\[\d+\]$/.test(part)) return <sup key={index}>{onCitation ? <button onClick={(event) => { event.stopPropagation(); onCitation(); }} aria-label={`Inspect citation ${part.slice(1, -1)}`}>{part}</button> : part}</sup>;
    return <span key={index}>{part}</span>;
  });
}

function MessageContent({ content, onCitation }: { content: string; onCitation?: () => void }) {
  return <>{content.split("\n").map((line, index) => line.trim() ? <p key={index}>{renderInline(line, onCitation)}</p> : <span className="message-spacer" key={index} />)}</>;
}

/** Which model wrote an answer, at what effort, and anything it has to admit. */
function AnswerModel({ context }: { context: ConversationContext }) {
  const byModel = context.responderMode !== "local";
  const name = context.modelLabel ?? (context.responderMode === "deepseek" ? "DeepSeek" : "Language model");
  const label = byModel
    ? [name, context.effortLabel].filter(Boolean).join(" · ")
    : context.modelError ? "Quotes only" : "Local evidence synthesis";
  const notes = context.notes ?? [];
  return <span className="message-method message-model">
    <i className={byModel ? "is-ai" : ""} />{label}
    {context.skill && <small className="message-model-note">· {usedSkill(context.skill)}</small>}
    {notes.length > 0 && <small className="message-model-note">· {notes.join(" ")}</small>}
  </span>;
}

export function ConversationMessage({ message, libraryId, visible, actions, onNotify, onApproveAndAuto, suppressApprovalId, retryDisabled, onRetry, onEdit, onCite, onFix,
  selected, latest = false, branching, onSelect, onSources, onCopy, onBranch, onTrace }: {
  message: SessionMessage;
  actions?: ApprovalActions;
  onNotify?: (message: string) => void;
  onApproveAndAuto?: ((approval: ToolApprovalOut, approvedQueries?: string[]) => void) | undefined;
  suppressApprovalId?: string | null | undefined;
  libraryId?: string;
  visible?: boolean;
  retryDisabled: boolean;
  onRetry: () => void;
  onFix?: ((question: string, options: AskRetryOptions) => void) | undefined;
  onEdit: () => void;
  onCite: (citation: ConversationCitation, index: number) => void;
  selected: boolean;
  latest?: boolean;
  branching: boolean;
  onSelect: () => void;
  onSources?: (() => void) | undefined;
  onCopy: () => void;
  onBranch: () => void;
  onTrace?: (() => void) | undefined;
}) {
  const isAssistant = message.role === "assistant";
  // Small talk and follow-ups on the conversation itself need no sources.
  const conversational = noSourcesNeeded(message.context);
  const evidence = citationSummary(message.citations, true);
  const pendingCard = isAssistant && isApproval(message.context.pendingApproval) ? message.context.pendingApproval : undefined;
  const savedApproval = pendingCard ? actions ? actions.resolve(pendingCard) : pendingCard : undefined;
  const approvalOnly = isAssistant && isApprovalOnlyMessage(message, savedApproval);
  return (
    <article className={`conversation-message role-${message.role} ${selected ? "is-selected" : ""} ${latest ? "is-latest" : ""} ${isInterrupted(message) ? "is-interrupted" : ""}`} onClick={isAssistant ? onSelect : undefined}>
      <div className="message-author">
        {isAssistant ? <span className="assistant-mark"><BrandMark size={16} /></span> : <span className="user-mark"><UserRound size={14} /></span>}
        <span>{isAssistant ? "Gunther" : "You"}</span>
        <time dateTime={message.createdAt}>{new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(new Date(message.createdAt))}</time>
      </div>
      {isAssistant && <AnswerHistory context={message.context} />}
      {!approvalOnly && <div className="message-body">{isAssistant ? <CitationDetails.Provider value={message.citations}>
        <AnswerBody content={message.content} numbers={citationNumbers(message.citations)} onCitation={(index) => { onSelect(); const citation = message.citations[index]; if (citation) onCite(citation, index); }} supportNotes={message.context.supportNotes} coverage={message.context.coverage} />
      </CitationDetails.Provider> : <MessageContent content={message.content} />}</div>}
      {isAssistant && !approvalOnly && onFix && <AnswerGaps message={message} onAsk={onFix} />}
      {isAssistant && onNotify && <AnswerTools message={message} actions={actions} onNotify={onNotify}
        onApproveAndAuto={onApproveAndAuto} suppressApprovalId={suppressApprovalId}
        onInspect={(index) => { onSelect(); onCite(message.citations[index]!, index); }} />}
      {message.context.interrupted && <InterruptedNote message={message} disabled={retryDisabled} onRetry={onRetry} onEdit={onEdit} />}
      {isAssistant && message.context.modelError && <p className="message-model-error" role="note"><CircleAlert size={13} /><span>{message.context.modelError}{message.citations.length > 0 && " The quotes stand in for its answer."}</span></p>}
      {isAssistant && message.context.reasoning && <details className="message-thinking" onClick={(event) => event.stopPropagation()}><summary><ChevronRight size={12} />Thinking</summary><pre>{message.context.reasoning}</pre></details>}
      {isAssistant && !approvalOnly && <footer className="message-footer">
        <div className="message-actions">{evidence ? <button type="button" className="message-sources-button" data-opens-evidence onClick={(event) => {
          event.stopPropagation(); onSelect(); onSources?.();
        }}>{evidence}</button>
          : conversational ? null : <span className="no-citation-state"><CircleAlert size={12} />Not from your sources</span>}
        {onTrace && <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={(event) => { event.stopPropagation(); onTrace(); }}>Trace</button>}
        <button className="copy-answer" onClick={(event) => { event.stopPropagation(); onCopy(); }}><Copy size={12} />Copy</button>
        <SpeakerButton message={message} />
        <button className="branch-answer" disabled={branching} onClick={(event) => { event.stopPropagation(); onBranch(); }}><GitBranch size={12} />{branching ? "Branching…" : "Branch"}</button>
        {libraryId && message.keyResults && <KeyResultsStatus key={message.keyResults.id} baseId={libraryId}
          initial={message.keyResults} visible={visible ?? true} />}
        </div>
        <AnswerModel context={message.context} />
      </footer>}
    </article>
  );
}

export function Composer({
  picker,
  feedsProps,
  web,
  access,
  approvalMode = "ask",
  onApprovalModeChange,
  draftChips,
  deciding = false,
  value,
  sending,
  sourceCount,
  sourceScopeEmpty = false,
  sourceScopeSelected = false,
  onChange,
  onSend,
  onStop,
  onSources,
  onClearSources,
  readOnly,
  ready,
  allowDraft = false,
  offline = false,
  skill = null,
  onSkillChange,
  budget,
  onBudgetChange,
  stopLabel = "Stop",
}: {
  /** The skill chosen with `/` (its command); it applies to the next message. */
  skill?: string | null;
  onSkillChange?: (command: string | null) => void;
  /** The depth chosen for a skill that has budgets (research). */
  budget?: SkillBudget;
  onBudgetChange?: (budget: SkillBudget) => void;
  /** What Stop does while an answer is worked out: "Stop and write" for research that is still gathering. */
  stopLabel?: string;
  /** The model and effort chips. */
  picker?: ReactNode;
  access?: ReturnType<typeof useAskTools>;
  feedsProps?: FeedsProps;
  approvalMode?: ApprovalMode;
  onApprovalModeChange?: (mode: ApprovalMode) => void;
  draftChips?: ReactNode;
  deciding?: boolean;
  /** The Web switch: whether web search is set up, and whether it is on for questions. */
  web?: { available: boolean; enabled: boolean; onChange: (next: boolean) => void };
  value: string;
  sending: boolean;
  sourceCount: number;
  sourceScopeEmpty?: boolean;
  sourceScopeSelected?: boolean;
  onChange: (value: string) => void;
  onSend: () => void;
  onStop: () => void;
  onSources?: (() => void) | undefined;
  onClearSources?: (() => void) | undefined;
  readOnly: boolean;
  ready: boolean;
  allowDraft?: boolean;
  offline?: boolean;
}) {
  const canSend = ready && !readOnly && !sourceScopeEmpty && !deciding;
  const composerDisabled = (!ready && !allowDraft && !offline) || readOnly;
  const dictation = useDictatedField(value, onChange, { enabled: canSend });
  const field = useRef<HTMLTextAreaElement>(null);
  useAutosize(field, value, 220);
  const submit = () => { if (!canSend || dictation.dictating) return; dictation.discard(); onSend(); };
  const [caret, setCaret] = useState(0);
  const pendingCaret = useRef<number | null>(null);
  const skills = useAskSkills();
  const slash = useSkillMenu(value, caret, skills, (chosen, at) => pick(chosen.command, at), Boolean(onSkillChange) && !skill && !composerDisabled);
  const pick = (command: string, at: { start: number; query: string }) => {
    onChange(withoutTrigger(value, at, field.current?.selectionStart ?? caret));
    onSkillChange?.(command);
    if (access) selectSkillTools(command, access, !!web?.available, (next) => web?.onChange(next));
    slash.reset();
    pendingCaret.current = at.start;
    field.current?.focus();
  };
  // Put the caret back once React has written the edited text into the field.
  useLayoutEffect(() => {
    const element = field.current;
    if (!element || pendingCaret.current === null) return;
    const position = Math.min(pendingCaret.current, element.value.length);
    pendingCaret.current = null;
    element.setSelectionRange(position, position);
    setCaret(position);
  }, [value]);
  const onKeyDown = (event: ReactKeyboardEvent<HTMLTextAreaElement>) => {
    if (isImeEvent(event)) return;
    if (slash.keyDown(event)) return;
    if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); submit(); return; }
    // Backspace at the very start takes the skill off.
    if (event.key === "Backspace" && skill && event.currentTarget.selectionStart === 0 && event.currentTarget.selectionEnd === 0) {
      event.preventDefault();
      onSkillChange?.(null);
    }
  };
  const note = dictation.dictating
    ? <DictationStatus state={dictation.state} subscribeLevel={dictation.subscribeLevel} warning={dictation.error} onFinishNow={dictation.finishNow} />
    : dictation.error || (offline ? "Reconnect to send your draft."
    : !ready ? (allowDraft ? "Load the Ask settings to send your draft." : "Preparing a durable conversation before accepting questions…")
    : readOnly ? "Archived sessions are read-only. Restore this session from its options to continue."
    : null);
  return (
    <div className="composer-wrap">
      <div className={`composer ${dictation.dictating ? "is-dictating" : ""}`}>
        {(skill || draftChips) && (
          <div className="composer-skill">
            {skill && <SkillChip command={skill} {...(budget ? { budget } : {})} {...(onBudgetChange ? { onBudgetChange } : {})} onRemove={() => { onSkillChange?.(null); field.current?.focus(); }} />}
            {draftChips}
          </div>
        )}
        <textarea ref={field} value={value} rows={1} disabled={composerDisabled} onChange={(event) => { onChange(event.target.value); setCaret(event.target.selectionStart ?? event.target.value.length); }} onSelect={(event) => setCaret(event.currentTarget.selectionStart ?? 0)} onKeyDown={onKeyDown} onBlur={slash.dismiss} aria-autocomplete="list" aria-controls={slash.open ? slash.listId : undefined} aria-activedescendant={slash.activeId} placeholder={readOnly ? "Restore this session to continue the conversation." : (offline || (allowDraft && !ready)) ? "Draft a question…" : !ready ? "Opening a durable session…" : "Ask, compare, challenge, or trace a claim…"} aria-label="Message Gunther" onFocus={() => { dictation.claim(); slash.reset(); }} />
        <div className="composer-toolbar">
          <div className="composer-controls">
            {onSources && (
              <div className="scope-chip-group">
                <button type="button" className="scope-chip" onClick={onSources} aria-describedby={sourceScopeEmpty ? "empty-source-scope" : undefined}>
                  <FolderOpen size={14} /><span>{sourceScopeSelected ? `${sourceCount} selected` : "All sources"}</span>
                </button>
                {sourceScopeSelected && onClearSources && (
                  <button type="button" className="scope-clear" aria-label="Clear source selection" title="Clear source selection" onClick={onClearSources}>
                    <X size={11} />
                  </button>
                )}
              </div>
            )}
            {(access || feedsProps || web) && (
              <CapabilitiesControl
                {...(access ?? {})}
                feedsProps={feedsProps}
                web={Boolean(web?.enabled)}
                webAvailable={Boolean(web?.available)}
                onWebChange={(next) => web?.onChange(next)}
                approvalMode={approvalMode}
                onApprovalModeChange={onApprovalModeChange ?? (() => undefined)}
                disabled={readOnly}
                placement="up"
              />
            )}
          </div>
          <div className="composer-actions">
            {picker}
            <button type="button" className={`mic-button ${dictation.dictating ? "is-on" : ""} is-${dictation.state}`} disabled={!canSend || sending} onClick={dictation.toggle} aria-pressed={dictation.listening} aria-label={dictation.state === "finishing" ? "Finishing voice input" : dictation.listening ? "Stop voice input" : "Voice input"} title={dictation.error ?? withShortcut(dictation.state === "finishing" ? "Finishing voice input" : dictation.listening ? "Stop voice input" : "Speak instead of typing", "dictate")}><MicGlyph state={dictation.state} /></button>
            <button type="button" className={`gx-send send-button ${sending ? "is-stop" : ""} ${sending && stopLabel !== "Stop" ? "has-label" : ""}`} disabled={!sending && (!canSend || !value.trim() || dictation.dictating)} onClick={sending ? onStop : submit} aria-label={sending ? (stopLabel === "Stop" ? "Stop waiting for response" : stopLabel) : "Send message"}>{sending ? <><Square size={12} fill="currentColor" />{stopLabel !== "Stop" && <span>{stopLabel}</span>}</> : <ArrowUp size={16} />}</button>
          </div>
        </div>
        {slash.menu}
      </div>
      {note && <p className="composer-note" role={!dictation.dictating && dictation.error ? "alert" : undefined}>{note}</p>}
    </div>
  );
}

const readLabels = { models: "models", settings: "Ask settings" };
type StartupRead = keyof typeof readLabels;
const startupReads = Object.keys(readLabels) as StartupRead[];
// The current session supplies the durable destination for a send.
const sendReads = ["models", "settings"] as const;

interface ScopedFeedContext {
  workspaceId: string;
  sessionId: string;
  feedContext: string;
}

function chatWorkspaceId(workspaceId?: string | null) {
  return workspaceId === undefined ? persistentStorage.getItem("gunther:workspace-id") : workspaceId;
}

function readScopedFeedContext(key: string, workspaceId: string | null): ScopedFeedContext | null {
  const raw = persistentStorage.getItem(key);
  if (!raw) return null;
  persistentStorage.removeItem(key);
  try {
    const parsed = JSON.parse(raw) as Partial<ScopedFeedContext>;
    if (
      typeof parsed?.workspaceId !== "string"
      || typeof parsed?.sessionId !== "string"
      || typeof parsed?.feedContext !== "string"
      || !parsed.feedContext.trim()
    ) {
      return null;
    }
    if (workspaceId && parsed.workspaceId !== workspaceId) return null;
    return {
      workspaceId: parsed.workspaceId,
      sessionId: parsed.sessionId,
      feedContext: parsed.feedContext,
    };
  } catch {
    return null;
  }
}

export function SessionWorkspace({ base, workspaceId, chats, sourceIds = [], sourceScopeEmpty = false, sourceScopeSelected = false, visible = true, onFocusSources, onClearSources, chatActions, onNotify, onInspectSources, onInspectCitation, onOpenTrace, traceEnabled = false, onOnlineStatus, onWebStatus }: SessionWorkspaceProps) {
  const { activeId, activeSession, selectedMessageId, setSelectedMessageId } = chats;
  const [draft, setDraft] = useState("");
  const draftRef = useRef(draft);
  draftRef.current = draft;
  const activeIdRef = useRef(activeId);
  activeIdRef.current = activeId;
  const [pendingFeedContext, setPendingFeedContext] = useState<ScopedFeedContext | null>(null);
  const inFlightFeedContext = useRef<ScopedFeedContext | null>(null);
  const prevActiveId = useRef<string | null>(null);
  // The skill chosen with `/`; it applies to the next message only.
  const [skill, setSkill] = useState<string | null>(null);
  // How deep a skill that has budgets (research) goes; Standard unless the reader says Deep.
  const [budget, setBudget] = useState<SkillBudget>("standard");
  const askSkills = useAskSkills();
  const [branchingMessageId, setBranchingMessageId] = useState<string | null>(null);
  const [reads, setReads] = useState<Partial<Record<StartupRead, { pending: boolean; error: Error | null }>>>({});
  const inFlightReads = useRef(new Map<StartupRead, { refreshPending: boolean }>());
  const mounted = useRef(false);
  const readReady = (read: StartupRead) => reads[read]?.pending === false && !reads[read]?.error;
  const loading = chats.loading;
  const online = chats.online && !sendReads.some((read) => reads[read]?.error instanceof ServiceUnavailableError);
  const resolvedWorkspaceId = chatWorkspaceId(workspaceId);
  const feedsProps = useAskFeeds(activeId ?? "", resolvedWorkspaceId);
  const ready = activeSession !== null && activeSession.id === activeId
    && !chats.loading && !chats.readError && sendReads.every(readReady) && (!resolvedWorkspaceId || feedsProps.ready);
  const access = useAskTools(activeId ?? "", !!activeId && online && visible && !activeSession?.archived);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => { onOnlineStatus?.(online); }, [online, onOnlineStatus]);
  const [renameOpen, setRenameOpen] = useState(false);
  const [renameValue, setRenameValue] = useState("");
  const scrollPane = useRef<HTMLDivElement>(null);
  const locatedCitation = useRef<{ marker: HTMLButtonElement; timeout: number } | null>(null);
  const clearLocatedCitation = useCallback(() => {
    const located = locatedCitation.current;
    if (!located) return;
    window.clearTimeout(located.timeout);
    located.marker.classList.remove("is-located");
    locatedCitation.current = null;
  }, []);
  useEffect(() => clearLocatedCitation, [activeId, selectedMessageId, visible, clearLocatedCitation]);
  /** Whether the reader is at the bottom; only then does new text pull the view along. */
  const followTail = useRef(true);
  const scrollOffset = useRef(0);
  // Which model answers next, and how hard it thinks: what this conversation picked,
  // else the model of its last answer, else this device's last choice, else the Ask default.
  const { menu: modelMenu, reload: reloadModelMenu } = useModelMenu({ autoLoad: false });
  const { reload: reloadWebSearch, ...webSearch } = useWebSearch({ autoLoad: false });
  const [approvalMode, setApprovalMode] = useApprovalMode();
  useEffect(() => { onWebStatus?.({ available: webSearch.available, enabled: webSearch.enabled }); },
    [onWebStatus, webSearch.available, webSearch.enabled]);
  const [deviceChoice, setDeviceChoice] = useDeviceChoice();
  const [pickedChoices, setPickedChoices] = useState<Record<string, AskChoice>>({});
  const askChoice = usableChoice(
    modelMenu,
    activeId ? pickedChoices[activeId] : null,
    activeSession ? lastAnswerChoice(activeSession.messages) : null,
    deviceChoice,
  );
  const chooseModel = (next: AskChoice) => {
    if (activeId) setPickedChoices((current) => ({ ...current, [activeId]: next }));
    setDeviceChoice(next);
  };

  const finishRead = useCallback((read: StartupRead, error: Error | null) => {
    if (mounted.current) setReads((current) => ({ ...current, [read]: { pending: false, error } }));
  }, []);

  const { pending, live, follow, detach, send: sendAnswer, cancel: stopResponse, actions, deciding } = useAnswerRun({
    session: activeSession?.id === activeId ? activeSession : null,
    onNotify,
    readSession: knowledgeApi.session,
    onStart() { followTail.current = true; },
    onSaved(id, turn, fresh) {
      inFlightFeedContext.current = null;
      if (fresh) chats.mergeSession(fresh, fresh.messages);
      else if (turn) chats.saveTurn(turn);
      if (turn && !turn.assistantMessage.context.pendingApproval) void chats.refreshBrief(id);
    },
    onFailure({ question, fresh, readError, stopped, message }) {
      chats.reportReadError(readError);
      if (fresh) chats.mergeSession(fresh, fresh.messages);
      if (stopped) onNotify(stopped.message);
      if (message) {
        setDraft((current) => current || question);
        const pendingCtx = inFlightFeedContext.current;
        const currentDraft = draftRef.current.trim();
        if (
          pendingCtx
          && pendingCtx.sessionId === activeIdRef.current
          && (!currentDraft || currentDraft === question.trim())
        ) {
          setPendingFeedContext(pendingCtx);
        }
        setError(message);
      }
      inFlightFeedContext.current = null;
    },
  });
  const sending = pending !== null;
  const asking = pending?.question;

  const loadWorkspace = useCallback(function loadWorkspace(...requested: StartupRead[]) {
    const load: Record<StartupRead, () => Promise<void>> = {
      models: reloadModelMenu,
      settings: reloadWebSearch,
    };
    for (const read of requested.length ? requested : startupReads) {
      if (inFlightReads.current.has(read)) continue;
      const request = { refreshPending: false };
      inFlightReads.current.set(read, request);
      setReads((current) => ({ ...current, [read]: { pending: true, error: current[read]?.error ?? null } }));
      void load[read]().then(
        () => finishRead(read, null),
        (reason: unknown) => finishRead(read, reason instanceof Error ? reason : new Error("The request failed.")),
      ).finally(() => {
        inFlightReads.current.delete(read);
        if (request.refreshPending && mounted.current) loadWorkspace(read);
      });
    }
  }, [reloadModelMenu, reloadWebSearch, finishRead]);

  useEffect(() => {
    mounted.current = true;
    const askDraftKey = `gunther:ask-draft:${base.id}`;
    const feedContextKey = `gunther:ask-feed-context:${base.id}`;
    const handedOff = persistentStorage.getItem(askDraftKey);
    const scopedContext = readScopedFeedContext(feedContextKey, resolvedWorkspaceId);
    if (handedOff) {
      persistentStorage.removeItem(askDraftKey);
      setDraft(handedOff);
    }
    if (scopedContext) setPendingFeedContext(scopedContext);
    loadWorkspace();
    const refreshReads = (...updated: StartupRead[]) => {
      for (const read of updated) {
        const request = inFlightReads.current.get(read);
        if (request) request.refreshPending = true;
        else loadWorkspace(read);
      }
    };
    const loadSettings = () => refreshReads("models", "settings");
    window.addEventListener(MODELS_CHANGED_EVENT, loadSettings);
    return () => {
      mounted.current = false;
      window.removeEventListener(MODELS_CHANGED_EVENT, loadSettings);
    };
  }, [base.id, loadWorkspace, resolvedWorkspaceId]);

  // Scroll only the conversation pane (scrollIntoView would move every ancestor too), and only
  // while the reader is at the bottom, so reading earlier messages is never yanked away.
  useEffect(() => {
    const pane = scrollPane.current;
    if (visible && pane && followTail.current) pane.scrollTop = pane.scrollHeight;
  }, [activeSession?.messages.length, sending, asking, live?.steps.length, live?.text.length, live?.pendingApproval, visible]);
  useEffect(() => {
    if (visible && scrollPane.current && !followTail.current) scrollPane.current.scrollTop = scrollOffset.current;
  }, [visible]);
  useEffect(() => {
    followTail.current = true;
    setRenameOpen(false);
    if (prevActiveId.current && prevActiveId.current !== activeId) {
      setPendingFeedContext(null);
      inFlightFeedContext.current = null;
    } else if (activeId && pendingFeedContext && pendingFeedContext.sessionId !== activeId) {
      setPendingFeedContext(null);
    }
    prevActiveId.current = activeId;
  }, [activeId, pendingFeedContext]);
  useEffect(() => {
    if (!chats.newSessionId) return;
    setDraft("");
    setSkill(null);
    setBudget("standard");
    setPendingFeedContext(null);
    inFlightFeedContext.current = null;
  }, [chats.newSessionId]);

  const patchSession = chats.patchSession;

  const renameSession = async () => {
    const title = renameValue.trim();
    if (!activeSession || !title) return;
    try {
      await patchSession(activeSession.id, { title });
      setRenameOpen(false);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not rename the session");
    }
  };

  const archiveSession = chats.archiveSession;
  const restoreSession = chats.restoreSession;

  const canAsk = ready && !activeSession?.archived && !sending && !deciding && !sourceScopeEmpty;
  const canFix = canAsk && !hasPendingApproval(activeSession?.messages ?? [], actions);
  const send = async (again?: string, retry?: AskRetryOptions) => {
    const question = (again ?? draft).trim();
    if (!question || !canAsk || !activeSession) return;
    const skillUsed = again === undefined ? skill : retry?.skill ?? null;
    const budgeted = skillUsed !== null && (askSkills.find((item) => item.command === skillUsed)?.budgets.length ?? 0) > 1;
    const matchingContext = again === undefined && !retry && pendingFeedContext?.sessionId === activeSession.id
      ? pendingFeedContext
      : null;
    if (matchingContext) {
      const currentWorkspace = chatWorkspaceId(workspaceId);
      if (currentWorkspace && matchingContext.workspaceId !== currentWorkspace) {
        setPendingFeedContext(null);
        inFlightFeedContext.current = null;
        onNotify("The workspace changed. Choose the entries again in Feeds.");
        return;
      }
    }
    if (again === undefined) {
      setDraft("");
      setSkill(null);
      setBudget("standard");
      if (matchingContext) inFlightFeedContext.current = matchingContext;
      setPendingFeedContext(null);
    }
    setError(null);
    const session = activeSession;
    const chosen = askChoice.model && modelMenu?.models.length ? { model: askChoice.model, effort: askChoice.effort } : {};
    const options: AskRetryOptions = retry && !retry.fixMessageId ? { ...retry } : {
      style: readAnswerStyle(),
      ...(skillUsed ? { skill: skillUsed } : {}),
      ...(budgeted ? { budget } : {}),
      ...(retry?.fixMessageId ? { fixMessageId: retry.fixMessageId } : {}),
    };
    // Retries inherit this chat's current grants, including any revocations since the interruption.
    delete options.feedGroupIds;
    delete options.approvalMode;
    options.web = webSearch.enabled;
    await sendAnswer(
      session.id,
      {
        content: question, ...chosen, ...options, ...feedsProps.requestScope, selectedSourceIds: sourceIds, focusChapterId: null,
        ...(matchingContext ? { feedContext: matchingContext.feedContext } : {}),
        approvalMode,
        useTools: access.tools, attachedFolderIds: access.attachedFolderIds, enabledMcpServerIds: access.enabledMcpIds,
      },
      matchingContext?.workspaceId ?? ((feedsProps.feeds || approvalMode === "auto") ? resolvedWorkspaceId ?? undefined : undefined),
    );
  };

  useImperativeHandle(chatActions, () => ({
    ask(text, submit) {
      if (submit && canAsk) {
        void send(text);
      } else {
        setDraft(text);
        window.requestAnimationFrame(() => scrollPane.current?.parentElement?.querySelector<HTMLTextAreaElement>(".composer textarea")?.focus());
      }
    },
    locateCitation(index, focus) {
      const pane = scrollPane.current;
      if (!visible || !pane) return false;
      const marker = pane.querySelector<HTMLButtonElement>(`.conversation-message.role-assistant.is-selected [data-citation-index="${index}"]`);
      if (!marker) return false;

      clearLocatedCitation();
      const bounds = marker.getBoundingClientRect();
      const top = bounds.top - pane.getBoundingClientRect().top;
      if (top < 0 || top + bounds.height > pane.clientHeight) {
        pane.scrollTop += top - (pane.clientHeight - bounds.height) / 2;
      }
      marker.classList.add("is-located");
      locatedCitation.current = { marker, timeout: window.setTimeout(clearLocatedCitation, CITATION_PULSE_MS) };
      if (focus) marker.focus({ preventScroll: true });
      return true;
    },
  }));

  // Reading aloud goes on while its conversation is open, and stops when another one is.
  useEffect(() => { if (activeId) readAloud.focusSession(activeId); }, [activeId]);

  // Keep listening until the selected conversation has loaded.
  const loadedSessionId = activeSession?.id ?? null;
  useLayoutEffect(() => {
    if (loadedSessionId !== activeId) return;
    if (activeId && online) follow(activeId);
    else detach();
  }, [activeId, loadedSessionId, online, follow, detach]);

  // Research that asked the reader something first: the next message goes back to it, at the same depth.
  const lastMessage = activeSession?.messages.at(-1);
  useEffect(() => {
    const research = lastMessage?.role === "assistant" ? lastMessage.context.research : null;
    if (research?.state !== "asking") return;
    setSkill(lastMessage?.context.skill?.name ?? "research");
    if (research.budget) setBudget(research.budget);
  }, [lastMessage?.id]);

  // While research is still gathering, Stop writes the answer from what it found; once writing, it stops.
  const researching = sending && (pending?.skill === "research" || Boolean(live?.research));
  const stopLabel = researching && !live?.text ? "Stop and write" : "Stop";
  const branchFromMessage = async (message: SessionMessage) => {
    if (!activeSession || !online) {
      onNotify("Reconnect the knowledge service to create a durable branch.");
      return;
    }
    setBranchingMessageId(message.id);
    setError(null);
    try {
      await chats.branchSession(activeSession.id, message.id);
    } finally {
      setBranchingMessageId(null);
    }
  };

  const copyMessage = async (message: SessionMessage) => {
    try {
      await navigator.clipboard.writeText(message.content);
      onNotify("Answer copied to the clipboard.");
    } catch {
      setError("Clipboard access was unavailable. Select the answer text to copy it manually.");
    }
  };

  useEscape(() => setRenameOpen(false), renameOpen);

  const exportSession = async () => {
    if (!activeSession) return;
    const chapter = activeSession.focusChapterId
      ? (await knowledgeApi.topics(base.id).catch(() => [])).find((item) => item.id === activeSession.focusChapterId)
      : undefined;
    const scope = activeSession.selectedSourceIds.length
      ? `${activeSession.selectedSourceIds.length} explicitly selected sources`
      : "All indexed knowledge-base sources";
    const transcript = activeSession.messages.map((message) => {
      const citations = message.citations.length
        ? `\n\n### Citations\n${message.citations.map((citation, index) => `${index + 1}. ${citation.sourceTitle} — ${citation.locator}\n   > ${citation.quote}`).join("\n")}`
        : "";
      return `## ${message.role === "user" ? "You" : "Gunther"}\n\n${message.content}${citations}`;
    }).join("\n\n---\n\n");
    const markdown = `# ${activeSession.title}\n\n- Library: ${base.title}\n- Chapter focus: ${chapter?.title ?? "None"}\n- Source scope: ${scope}\n- Exported: ${new Date().toISOString()}\n\n${transcript || "_This session has no messages yet._"}\n`;
    const blob = new Blob([markdown], { type: "text/markdown;charset=utf-8" });
    const filename = `${activeSession.title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "gunther-session"}.md`;
    if (await saveBlob(blob, filename)) {
      onNotify("Session exported with its citation trail.");
    }
  };

  const currentChat = activeSession?.id === activeId ? activeSession : null;
  const latestAnswerId = activeSession?.messages.filter((message) => message.role === "assistant").at(-1)?.id;

  return (
    <div className="session-workspace">
      <section className="conversation-pane" aria-label="Conversation">
        <header className="conversation-header">
          <div className="conversation-title">
            {renameOpen ? <form onSubmit={(event) => { event.preventDefault(); void renameSession(); }}>
              <input autoFocus value={renameValue} onChange={(event) => setRenameValue(event.target.value)} aria-label="Session title" />
              <button type="submit" aria-label="Save session title"><Check size={13} /></button>
              <button type="button" onClick={() => setRenameOpen(false)} aria-label="Cancel renaming"><X size={13} /></button>
            </form> : <strong>{activeSession?.title ?? (loading ? "Opening session…" : "Conversation unavailable")}</strong>}
            {(!online || activeSession?.archived || activeSession?.parentSessionId) && <span>
              {!online ? <span><i className="is-offline" />Knowledge service unavailable</span> : activeSession?.archived ? <span>Archived session · read only</span> : null}
              {activeSession?.parentSessionId && <span><GitBranch size={10} />Branch lineage preserved</span>}
            </span>}
          </div>
          <div className="conversation-actions">
            <PopMenu label="Chat actions" triggerLabel="Chat actions" triggerClass="gx-icon-button" trigger={<MoreHorizontal size={16} />} items={[
              { label: "New chat", icon: Plus, disabled: !online || loading, onSelect: () => void chats.createSession() },
              { label: "Rename", icon: SquarePen, disabled: !online || !currentChat || currentChat.archived, onSelect: () => {
                if (currentChat) { setRenameValue(currentChat.title); setRenameOpen(true); }
              } },
              { label: "Export Markdown", icon: Download, disabled: !currentChat, onSelect: () => void exportSession() },
              { label: currentChat?.archived ? "Restore" : "Archive", icon: Archive, disabled: !online || !currentChat, onSelect: () => {
                if (currentChat) void (currentChat.archived ? restoreSession(currentChat) : archiveSession(currentChat));
              } },
            ]} />
          </div>
        </header>
        <div className="conversation-scroll" ref={scrollPane} onScroll={(event) => {
          if (!visible) return;
          const pane = event.currentTarget;
          scrollOffset.current = pane.scrollTop;
          followTail.current = pane.scrollHeight - pane.scrollTop - pane.clientHeight < 80;
        }}>
          {!online && <div className="conversation-error" role="status"><CircleAlert size={14} /><span>Reconnect to the knowledge service to continue.</span><button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={sendReads.some((read) => reads[read]?.pending)} onClick={() => { setError(null); if (!chats.online) void chats.load(); loadWorkspace(); }}>Reconnect</button></div>}
          {startupReads.map((read) => {
            const status = reads[read];
            if (!status?.error) return null;
            return <div key={read} className="conversation-error" role="status">
              <CircleAlert size={14} /><span title={status.error.message}>Could not load {readLabels[read]}.</span>
              <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" aria-label={`Retry ${readLabels[read]}`} disabled={status.pending} onClick={() => loadWorkspace(read)}>Retry</button>
            </div>;
          })}
          {error && <div className="conversation-error" role="alert"><CircleAlert size={14} /><span>{error}</span><button aria-label="Dismiss error" onClick={() => setError(null)}><X size={12} /></button></div>}
          {online && !loading && !sending && currentChat?.messages.length === 0
            ? <LibraryWelcome key={currentChat.id} base={base} visible={visible && !currentChat.archived} canAsk={canAsk} onAsk={(question) => void send(question)} />
            : <h1 className="gx-sr-only">Ask {base.title}</h1>}
          {activeSession?.messages.map((message) => <ConversationMessage key={message.id}
            message={message} libraryId={base.id} visible={visible} actions={actions} onNotify={onNotify}
            onApproveAndAuto={(card, queries) => {
              actions.decide(card, "approve", queries, true);
            }}
            suppressApprovalId={live?.pendingApproval?.id}
            retryDisabled={!ready || sending || deciding || sourceScopeEmpty || Boolean(activeSession?.archived)}
            onRetry={() => void send(message.content, message.context.askFailure?.options)}
            onFix={canFix ? send : undefined}
            onEdit={() => setDraft(message.content)} onCite={(_citation, index) => onInspectCitation(message, index)} selected={selectedMessageId === message.id} latest={message.id === latestAnswerId}
            branching={branchingMessageId === message.id} onSelect={() => setSelectedMessageId(message.id)}
            onSources={() => onInspectSources(message)}
            onCopy={() => void copyMessage(message)} onBranch={() => void branchFromMessage(message)}
            onTrace={traceEnabled && onOpenTrace ? () => onOpenTrace(message) : undefined} />)}
          {sending && asking && <article className="conversation-message role-user"><div className="message-author"><span className="user-mark"><UserRound size={13} /></span><span>You</span></div><div className="message-body"><MessageContent content={asking} /></div></article>}
          {sending && (live ? <LiveAnswer state={live} /> : <div className="thinking-row"><span className="assistant-mark"><BrandMark size={14} busy /></span><span><i /><i /><i /></span><small>Working out what to look up…</small></div>)}
          {live?.pendingApproval && <AnswerTools live={live} actions={actions} disabled onNotify={onNotify} onApproveAndAuto={(card, queries) => {
            actions.decide(card, "approve", queries, true);
          }} />}
        </div>
        <Composer access={access} feedsProps={feedsProps} deciding={deciding}
          approvalMode={approvalMode} onApprovalModeChange={setApprovalMode}
          draftChips={pendingFeedContext && pendingFeedContext.sessionId === activeId ? (
            <button type="button" className="gx-mention gx-draft-chip" onClick={() => setPendingFeedContext(null)}
              title="Remove attached feed excerpts" aria-label="Remove attached feed excerpts">
              <Rss size={12} /><span>Feed excerpts attached</span><X size={11} />
            </button>
          ) : undefined}
          picker={<ModelPicker menu={modelMenu} choice={askChoice} onChange={chooseModel} disabled={sending || Boolean(activeSession?.archived)} />} web={{ available: webSearch.available, enabled: webSearch.enabled, onChange: webSearch.setEnabled }} value={draft} sending={sending} sourceCount={sourceIds.length} sourceScopeEmpty={sourceScopeEmpty} sourceScopeSelected={sourceScopeSelected} readOnly={Boolean(activeSession?.archived)} ready={ready} allowDraft={activeSession !== null} offline={!online} skill={skill} onSkillChange={setSkill} budget={budget} onBudgetChange={setBudget} stopLabel={stopLabel} onChange={(value) => { setDraft(value); if (!value.trim()) setPendingFeedContext(null); }} onSend={() => void send()} onStop={stopResponse} onSources={onFocusSources} onClearSources={onClearSources} />
      </section>
    </div>
  );
}
