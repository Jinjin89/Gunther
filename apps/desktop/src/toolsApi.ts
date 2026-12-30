import type {
  AuthorizedFolderInput, AuthorizedFolderOut, ConversationTurn, CustomSkillOut, McpServerInput, McpServerOut,
  McpTestOut, RegisteredCommandInput, RegisteredCommandOut, ReproduceResultOut, SourceSummary, ToolApprovalDecisionInput,
  ToolApprovalOut, ToolDeliverableOut, ToolRunOut, ToolRuntimeStatusOut,
} from "@gunther/contracts";
import { kickActivity } from "./activity/events";
import { type AnswerEvent, answerTerminal, knowledgeApi, requestResponse } from "./api";
import { readRunEvents } from "./sse";

// Coalesce simultaneous settings reads. Never retain a workspace after a switch.
let checkingWorkspace: Promise<string> | undefined;
function workspace() {
  checkingWorkspace ??= knowledgeApi.workspaceBootstrap().then(({ workspaceId }) => workspaceId)
    .finally(() => { checkingWorkspace = undefined; });
  return checkingWorkspace;
}

function segment(value: string) {
  if (!value || value === "." || value === ".." || /[/\\]/.test(value)) throw new Error("Invalid tool resource name.");
  return encodeURIComponent(value);
}

async function responseFor(path: string, init: RequestInit = {}, workspaceId?: string): Promise<Response> {
  const id = workspaceId ?? await workspace();
  if (!id) throw new Error("Connect to a workspace before using tools.");
  return requestResponse(path, { ...init, redirect: "error", cache: "no-store" }, {
    expectedWorkspaceId: id,
    jsonHeader: Boolean(init.body),
    logErrors: false,
    // Server diagnostics can contain command arguments or remote credentials.
    errorDetails: !path.startsWith("/tools/mcp"),
  });
}

async function json<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  const response = await responseFor(path, { method, body: JSON.stringify(body) });
  return response.json() as Promise<T>;
}

async function remove(path: string): Promise<void> {
  await responseFor(path, { method: "DELETE" });
}

const runPath = (id: string) => `/tools/runs/${segment(id)}`;

export const toolsApi = {
  getRuntime: (verify?: boolean) => json<ToolRuntimeStatusOut>(verify ? "/tools/runtime?verify=true" : "/tools/runtime"),
  setupRuntime: (offlineArchivePath?: string) =>
    json<ToolRuntimeStatusOut>("/tools/runtime/setup", "POST", { offlineArchive: offlineArchivePath }),
  clearRuntimeCache: () => json<ToolRuntimeStatusOut>("/tools/runtime/clear-cache", "POST"),
  getRun: (runId: string) => json<ToolRunOut>(runPath(runId)),
  rerunRun: (runId: string) => json<ReproduceResultOut>(`${runPath(runId)}/rerun`, "POST"),
  async downloadDeliverable(runId: string, fileName: ToolDeliverableOut["name"]): Promise<Blob> {
    const response = await responseFor(`${runPath(runId)}/files/${segment(fileName)}`);
    return response.blob();
  },
  listApprovals: (sessionId?: string) => json<ToolApprovalOut[]>(
    `/tools/approvals${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`,
  ),
  async decideApproval(
    approvalId: string,
    decision: ToolApprovalDecisionInput["decision"],
    expectedDigest: string,
    approvedQueries?: string[],
    switchToAuto?: boolean,
  ): Promise<ToolApprovalOut> {
    const body: ToolApprovalDecisionInput = {
      decision,
      expectedDigest,
      ...(approvedQueries && { approvedQueries }),
      ...(switchToAuto && { switchToAuto: true }),
    };
    const card = await json<ToolApprovalOut>(`/tools/approvals/${segment(approvalId)}/decision`, "POST", body);
    return { ...card, resolvedAt: card.resolvedAt ?? null };
  },
  undoBatch: (batchId: string) => json<{ undoneSources: number; undonePlacements: number }>(
    `/tools/batches/${segment(batchId)}/undo`, "POST",
  ),
  async resumeApprovalStream(
    sessionId: string, approvalId: string, onEvent: (e: AnswerEvent) => void, signal?: AbortSignal, workspaceId?: string,
  ): Promise<ConversationTurn | null> {
    const path = `/sessions/${segment(sessionId)}/approvals/${segment(approvalId)}/resume`;
    const response = await responseFor(path, { method: "POST", ...(signal && { signal }) }, workspaceId);
    if (response.status === 204 || !response.body) return null;
    kickActivity();
    return readRunEvents<ConversationTurn, AnswerEvent>(response.body, onEvent, answerTerminal);
  },
  listFolders: () => json<AuthorizedFolderOut[]>("/tools/folders"),
  addFolder: (input: AuthorizedFolderInput) => json<AuthorizedFolderOut>("/tools/folders", "POST", input),
  deleteFolder: (id: string) => remove(`/tools/folders/${segment(id)}`),
  listCommands: () => json<RegisteredCommandOut[]>("/tools/commands"),
  addCommand: (input: RegisteredCommandInput) => json<RegisteredCommandOut>("/tools/commands", "POST", input),
  deleteCommand: (id: string) => remove(`/tools/commands/${segment(id)}`),
  listMcpServers: () => json<McpServerOut[]>("/tools/mcp"),
  saveMcpServer: (input: McpServerInput) => json<McpServerOut>("/tools/mcp", "POST", input),
  deleteMcpServer: (id: string) => remove(`/tools/mcp/${segment(id)}`),
  testMcpServer: (id: string) => json<McpTestOut>(`/tools/mcp/${segment(id)}/test`, "POST"),
  async listSkills() {
    const entries = await json<CustomSkillOut[]>("/tools/skills");
    return {
      skills: entries.filter((entry) => !entry.error),
      errors: entries.flatMap(({ command, error }) => error ? [{ skill: command, error }] : []),
    };
  },
  refreshDerivedSource: (sourceId: string) => json<SourceSummary>(`/sources/${segment(sourceId)}/refresh-derived`, "POST"),
};
