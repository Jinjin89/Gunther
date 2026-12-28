import type { AgentStep, AskPlanItemOut, ResearchUsed, ToolApprovalOut } from "@gunther/contracts";
import type { AnswerEvent } from "../api";

interface RunProgress {
  runId?: string;
  wallMs?: number;
  status?: string;
}

export interface LiveStep extends AgentStep, RunProgress {
  running?: boolean;
  stepId?: string;
  draftId?: string;
  draftText?: string | null;
  draftSeq?: number;
}

// The stream forwards the runner's raw step fields as well as API-shaped events.
type LiveEvent = Exclude<AnswerEvent, { type: "step" }>
  | (Extract<AnswerEvent, { type: "step" }> & RunProgress & {
    run_id?: string; wall_ms?: number; call_id?: string; step_id?: string;
  })
  | { type: "approval" | "paused"; approval?: ToolApprovalOut; pendingApproval?: ToolApprovalOut };

export const approvalFlow = {
  packages: "resume", packages_lookup: "resume", web_url: "resume", web_search: "resume", mcp_call: "resume", command: "resume",
  save_library: "batch", organize: "batch", export_folder: "batch",
} satisfies Record<ToolApprovalOut["kind"], "resume" | "batch">;

// Stored context is an open JSON record. Never offer a decision on an unknown or unbound card.
export function isApproval(card: unknown): card is ToolApprovalOut {
  return !!card && typeof card === "object"
    && "kind" in card && typeof card.kind === "string" && Object.hasOwn(approvalFlow, card.kind)
    && "id" in card && typeof card.id === "string" && !!card.id
    && "payloadDigest" in card && typeof card.payloadDigest === "string" && !!card.payloadDigest
    && "payload" in card && !!card.payload && typeof card.payload === "object"
    && "status" in card && typeof card.status === "string";
}

/** An answer being worked out: what the agent is doing and the text so far. */
export interface LiveAnswerState {
  steps: LiveStep[];
  pendingApproval?: ToolApprovalOut | null;
  text: string;
  draftId?: string | null;
  draftSeq?: number;
  commentary?: string;
  planItems?: AskPlanItemOut[];
  checking?: boolean;
  /** Deep research: what it set out to find, and how much of its budget the latest step had used. */
  research?: {
    coreQuestion: string;
    subQuestions: Array<{ id: string; text: string }>;
    limits: { searches: number; reads: number };
    used?: ResearchUsed;
  };
}

function withStep(steps: LiveStep[], at: number, step: LiveStep) {
  return at === -1 ? [...steps, step] : steps.map((item, index) => index === at ? step : item);
}

function appendText(state: LiveAnswerState, event: Extract<LiveEvent, { type: "text" }>): LiveAnswerState {
  if (event.phase === "commentary") {
    return { ...state, commentary: (state.commentary ?? "") + event.text };
  }
  const { draftId, seq } = event;
  if (!draftId) return { ...state, text: state.text + event.text };
  const at = state.steps.findIndex((step) => step.draftId === draftId);
  const moved = state.steps[at];
  const previousSeq = moved?.draftSeq ?? (draftId === state.draftId ? state.draftSeq : undefined);
  if (seq != null && previousSeq != null && seq <= previousSeq) return state;
  // A tool call can redirect a draft before its last streamed tokens arrive.
  if (moved) {
    const step = { ...moved, draftText: (moved.draftText ?? "") + event.text, ...(seq != null && { draftSeq: seq }) };
    return { ...state, steps: withStep(state.steps, at, step) };
  }
  const next = { ...state, draftId, text: state.text + event.text };
  if (draftId !== state.draftId) delete next.draftSeq;
  if (seq != null) next.draftSeq = seq;
  return next;
}

export function applyAnswerEvent(state: LiveAnswerState, event: LiveEvent): LiveAnswerState {
  if (event.type === "text") return appendText(state, event);
  if (event.type === "plan_update") return { ...state, planItems: event.items };
  if (event.type === "checking") return { ...state, checking: event.state === "running" };
  if (event.type === "resumed") return state.pendingApproval ? { ...state, pendingApproval: null } : state;
  if (event.type === "approval" || event.type === "paused") {
    const card = event.approval ?? event.pendingApproval;
    return isApproval(card) ? { ...state, pendingApproval: card } : state;
  }
  if (event.type === "research_plan") {
    return { ...state, research: { coreQuestion: event.coreQuestion, subQuestions: event.subQuestions, limits: event.limits } };
  }
  if (event.type !== "step" && event.type !== "draft_to_step") return state;
  const move = event.type === "draft_to_step";
  const callId = event.callId ?? (!move ? event.call_id : undefined);
  const stepId = event.stepId ?? (!move ? event.step_id : undefined);
  const runId = !move ? event.runId ?? event.run_id : undefined;
  const wallMs = !move ? event.wallMs ?? event.wall_ms : undefined;

  // Concurrent calls can share a label and a run. Distinct call IDs never merge.
  const compatible = (step: LiveStep) => !callId || !step.callId || step.callId === callId;
  let at = callId ? state.steps.findIndex((step) => step.callId === callId) : -1;
  if (at === -1 && stepId) {
    at = state.steps.findIndex((step) => compatible(step) && (step.stepId ?? step.callId) === stepId);
  }
  if (at === -1 && runId) {
    at = state.steps.findIndex((step) => step.running && compatible(step) && step.runId === runId);
  }
  if (at === -1 && !move) {
    at = state.steps.findIndex((step) => step.running && compatible(step) && (!runId || !step.runId)
      && (!stepId || !step.stepId) && step.tool === event.tool && step.label === event.label);
  }
  const previous = state.steps[at];
  const step: LiveStep = {
    ...previous,
    ...(callId && { callId }),
    ...(stepId && { stepId }),
    tool: move ? previous?.tool ?? "" : event.tool,
    label: move ? previous?.label ?? "Preparing a tool call" : event.label,
    query: previous?.query ?? "",
    found: previous?.found ?? 0,
    error: previous?.error ?? null,
    running: move ? previous?.running ?? true : event.state === "running",
  };
  const note = !move && event.note;
  if (state.commentary || note) {
    const lines = new Set([previous?.note, state.commentary, note].filter(Boolean));
    step.note = [...lines].join("\n");
  }

  if (move) {
    if (previous?.draftId === event.draftId) return state;
    const active = state.draftId == null || event.draftId === state.draftId;
    step.draftId = event.draftId;
    step.draftText = event.text || (active ? state.text : "");
    if (active && state.draftSeq != null) step.draftSeq = state.draftSeq;
    const next = { ...state, steps: withStep(state.steps, at, step), commentary: "" };
    if (active) {
      next.text = "";
      next.draftId = null;
      delete next.draftSeq;
    }
    return next;
  }
  if (runId) step.runId = runId;
  if (wallMs != null) step.wallMs = wallMs;
  if (event.status) step.status = event.status;
  if (event.query != null) step.query = event.query;
  if (event.found != null) step.found = event.found;
  if (event.error !== undefined) step.error = event.error;
  const research = event.used && state.research ? { ...state.research, used: event.used } : state.research;
  return { ...state, steps: withStep(state.steps, at, step), commentary: "", ...(research && { research }) };
}
