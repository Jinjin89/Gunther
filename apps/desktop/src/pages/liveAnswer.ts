import type { AgentStep, ResearchUsed, ToolApprovalOut } from "@gunther/contracts";
import type { AnswerEvent } from "../api";

interface RunProgress {
  runId?: string;
  wallMs?: number;
  status?: string;
}

export interface LiveStep extends AgentStep, RunProgress {
  running?: boolean;
}

// The stream forwards the runner's raw step fields as well as API-shaped events.
type LiveEvent = Exclude<AnswerEvent, { type: "step" }>
  | (Extract<AnswerEvent, { type: "step" }> & RunProgress & { run_id?: string; wall_ms?: number })
  | { type: "approval" | "paused"; approval?: ToolApprovalOut; pendingApproval?: ToolApprovalOut };

export const approvalFlow = {
  packages: "resume", packages_lookup: "resume", web_url: "resume", mcp_call: "resume", command: "resume",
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
  /** Deep research: what it set out to find, and how much of its budget the latest step had used. */
  research?: {
    coreQuestion: string;
    subQuestions: Array<{ id: string; text: string }>;
    limits: { searches: number; reads: number };
    used?: ResearchUsed;
  };
}

export function applyAnswerEvent(state: LiveAnswerState, event: LiveEvent): LiveAnswerState {
  if (event.type === "text") return { ...state, text: state.text + event.text };
  if (event.type === "resumed") return state.pendingApproval ? { ...state, pendingApproval: null } : state;
  if (event.type === "approval" || event.type === "paused") {
    const card = event.approval ?? event.pendingApproval;
    return isApproval(card) ? { ...state, pendingApproval: card } : state;
  }
  if (event.type === "research_plan") {
    return { ...state, research: { coreQuestion: event.coreQuestion, subQuestions: event.subQuestions, limits: event.limits } };
  }
  if (event.type !== "step") return state;
  const runId = event.runId ?? event.run_id;
  const wallMs = event.wallMs ?? event.wall_ms;
  let at = runId ? state.steps.findIndex((item) => item.running && item.runId === runId) : -1;
  if (at === -1) {
    at = state.steps.findIndex((item) => item.running && (!runId || !item.runId)
      && item.tool === event.tool && item.label === event.label);
  }
  const step: LiveStep = {
    ...state.steps[at],
    ...(runId && { runId }),
    ...(wallMs != null && { wallMs }),
    ...(event.status && { status: event.status }),
    tool: event.tool,
    label: event.label,
    query: event.query ?? "",
    found: event.found ?? 0,
    error: event.error ?? null,
    running: event.state === "running",
  };
  const steps = at === -1 ? [...state.steps, step] : state.steps.map((item, index) => index === at ? step : item);
  const research = event.used && state.research ? { ...state.research, used: event.used } : state.research;
  return { ...state, steps, ...(research ? { research } : {}) };
}
