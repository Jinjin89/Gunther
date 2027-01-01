import type {
  AskSkill,
  AgentStep,
  AnswerEvent as AskEvent,
  ConversationContext,
  ResearchUsed,
  Artifact,
  ArtifactAgentEvent,
  ArtifactConversationDetail,
  ArtifactConversationSummary,
  ArtifactSummary,
  ArtifactTurnOut,
  CreationTurn,
  SavedArtifactTurnInput,
  WorkPlanPatch,
  CreateArtifactConversationRequest,
  ImportArtifactConversationsRequest,
  UpdateArtifactConversationRequest,
  EditOutputRequest,
  RestyleSlidesRequest,
  OutlineItem,
  OutputApproach,
  OutputType,
  StudioMemo,
  StudioReview,
  DeckUse,
  Assertion,
  AssetCaptureResult,
  ConversationTurn,
  CreateKnowledgeBaseInput,
  ConversationBrief,
  ConversationBriefInput,
  CreateKnowledgeSessionInput,
  CreateNotebookNoteInput,
  CreateSessionMessageInput,
  CreateSourceInput,
  ImportResult,
  InboxItem,
  InboxItemState,
  InboxItemType,
  FileNotebookNoteResult,
  FileSourceResult,
  HomeSearchKind,
  HomeSearchResponse,
  HomeSummary,
  KeyResult,
  KeyResultJob,
  KnowledgeGraph,
  KnowledgeBaseMetadata,
  KnowledgeProposal,
  KnowledgeSearchResult,
  KnowledgeSession,
  KnowledgeSessionSummary,
  KnowledgeUnit,
  MediaTicketOut,
  PendingSavedAnswer,
  LectureSummary,
  CreateLectureSummaryInput,
  Overview,
  NotebookNote,
  RecordingCheckpointInput,
  RecordingSession,
  TranscribeAgainStatus,
  ActivityList,
  SourceSummary,
  SourceDetail,
  SourceAnalysis,
  UpdateAssertionStatusInput,
  UpdateKnowledgeBaseInput,
  UpdateKnowledgeSessionInput,
  UpdateNotebookNoteInput,
  UpdateSourceContentInput,
  WebCaptureInput,
  WebCaptureResult,
  KnowledgeTopic,
  LibraryContents,
  LibraryOverview,
  ContentsMoveInput,
  ContentsOrderInput,
  TopicInput,
  SourceStructure,
  SourceDocument,
  SourceProcessing,
  RetrievalStatus,
  SourceDigestState,
  SourcePaper,
  TopicSuggestions,
  StorageStatus,
  ServiceSettings,
  ServiceSettingsList,
  Effort,
  ModelMenu,
  ModelsOverview,
  ModelRole,
  ProviderInput,
  ProviderTestResult,
  SpeechOverview,
  SpeechProviderInput,
  SpeechRoleInput,
  SpeechTestResult,
  SpeechStart,
  TtsProviderInput,
  TtsRoleInput,
  TtsSampleInput,
  TtsOverview,
  TtsRole,
  VoicePair,
  AnswerTrace,
  BackgroundJob,
  DeveloperSettings,
  DeveloperDiagnostics,
  ClearTracesResult,
  RedactedSettingsExport,
  LogLine,
  ServiceSettingValue,
  ServiceTestResult,
  TrashItem,
  TrashItemKind,
} from "@gunther/contracts";
import { readRunEvents, RunStreamError, type RunTerminal } from "./sse";
import { webCaptureSchema } from "@gunther/contracts";
import { invoke } from "@tauri-apps/api/core";
import { log } from "./log";
import { kickActivity } from "./activity/events";
import type { UsageRange, UsageRequest, UsageSummary } from "./usage/types";
import type {
  CreateDevicePairingInput,
  DevicePairingSession,
  MobileGatewayStatus,
  MobileRelaySettings,
  MobileRelayTestResult,
  PairedDevice,
  SaveMobileRelayInput,
  WorkspaceBootstrap,
} from "./devicePairing";

/** What the agent reports while answering (see the service's message stream). */
export type AnswerEvent =
  | Exclude<AskEvent, { type: "step" }>
  | (Extract<AskEvent, { type: "step" }> & { used?: ResearchUsed })
  /** Deep research: what it set out to find, before it searches. */
  | { type: "research_plan"; coreQuestion: string; subQuestions: Array<{ id: string; text: string }>; doneWhen: string; budget: string; limits: { searches: number; reads: number } }
  /** Following an answer again after leaving: the question it answers. */
  | { type: "resumed"; question: string; startedAt: number };

/** What the agents report while an output is built, revised or followed again. */
export type OutputEvent =
  | { type: "outline"; title: string; sections: OutlineItem[] }
  | { type: "section"; index: number; state: "researching" | "writing" | "checking" | "revising" | "done" }
  /** A step of the skill the output follows: understand, structure, write, edit_review, reader_test, revise. */
  | { type: "stage"; id: string; label: string; state: "running" | "done" | "failed"; detail?: string; seconds?: number }
  /** The studio method: what is worth saying, then the critic's look at the storyline. */
  | { type: "memo"; memo: StudioMemo }
  | { type: "storyline"; storyline: NonNullable<OutputApproach["storyline"]> }
  | { type: "review"; round: number; verdict: string; understood: string; problems: StudioReview["problems"] }
  /** What the skill decided before planning. */
  | { type: "approach"; approach: OutputApproach & { use?: DeckUse | null } }
  | { type: "step"; state: "running" | "done"; tool: AgentStep["tool"]; label: string; query?: string; found?: number; error?: string | null; section: number | null }
  | { type: "text"; section: number; text: string }
  /** Following a build again after leaving: what it was asked. */
  | { type: "resumed"; question: string; startedAt: number };

interface Health {
  status: "ok";
  extractionMode: "local" | "model";
  webSearchMode: "tavily" | "not_configured";
  transcriptionMode: "sensevoice_local" | "qwen" | "compatible" | "not_configured";
  transcriptionProvider: "sensevoice" | "qwen" | "compatible" | "none";
  transcriptionModel: string;
  /** The model that writes recording summaries ("DeepSeek · Flash"), or "off". */
  summaryMode: string;
  /** The model that writes each capture's summary, or "off". */
  digestMode?: string;
  analysisModel?: string | null;
  askModel?: string | null;
  digestImages?: boolean;
}

interface BackendConnection {
  baseUrl: string;
  authToken: string;
}

const tauriRuntime = "__TAURI_INTERNALS__" in window;
// The installed app's service listens on this computer only, on 28787 unless another
// program holds it (see src-tauri/src/lib.rs); development's backend is on 8787.
const isLocalServiceAddress = (url: string) => {
  const port = /^http:\/\/127\.0\.0\.1:(\d{1,5})$/.exec(url)?.[1];
  return port !== undefined && Number(port) > 0 && Number(port) <= 65535;
};
let configuredBase = tauriRuntime ? undefined : (import.meta.env.VITE_API_URL as string | undefined);
let apiBase = configuredBase ? `${configuredBase.replace(/\/$/, "")}/api` : "/api";
let authToken = "";
let connectionInitialization: Promise<void> | null = null;
let desktopBackendReady: Promise<void> | null = null;

const wait = (milliseconds: number) => new Promise<void>((resolve) => window.setTimeout(resolve, milliseconds));

// The ready local sidecar should answer quickly. Preserve startup retries for
// unpacking while bounding even a response whose body never finishes.
const HEALTH_ATTEMPT_TIMEOUT_MS = 2_000;
// BACKEND_WAIT_TENTHS in the shell allows 90 seconds for a cold launch. Give IPC five more seconds
// to deliver the shell's own startup diagnostic before releasing the attempt.
const BACKEND_CONNECTION_TIMEOUT_MS = 95_000;

async function withLocalDeadline<T>(
  milliseconds: number,
  message: string,
  request: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  const controller = new AbortController();
  let timer: number | undefined;
  const deadline = new Promise<never>((_, reject) => {
    timer = window.setTimeout(() => {
      reject(new Error(message));
      controller.abort();
    }, milliseconds);
  });
  try {
    return await Promise.race([request(controller.signal), deadline]);
  } finally {
    window.clearTimeout(timer);
  }
}

async function initializeBackendConnection(): Promise<void> {
  if (!tauriRuntime) return;
  if (connectionInitialization) return connectionInitialization;
  const pending: Promise<void> = withLocalDeadline(
    BACKEND_CONNECTION_TIMEOUT_MS,
    "Gunther's knowledge service connection timed out. Please try again.",
    () => invoke<BackendConnection>("backend_connection"),
  ).catch((reason: unknown) => {
    const diagnostic = reason instanceof Error ? reason.message : reason;
    const why = typeof diagnostic === "string" && diagnostic
      ? diagnostic : "Gunther's knowledge service did not start.";
    log.error("startup", why);
    throw new Error(why);
  }).then((connection) => {
    // Native IPC cannot be cancelled. Only the active launch can publish its connection.
    if (connectionInitialization !== pending) throw new Error("The local service reconnected.");
    if (!isLocalServiceAddress(connection.baseUrl)) {
      throw new Error("Gunther refused an unsafe local knowledge service address.");
    }
    configuredBase = connection.baseUrl;
    apiBase = `${connection.baseUrl}/api`;
    authToken = connection.authToken;
  });
  connectionInitialization = pending;
  try {
    await pending;
  } catch (reason) {
    if (connectionInitialization === pending) connectionInitialization = null;
    throw reason;
  }
}

/** Send against the connection established by the readiness check. */
function authenticatedFetch(path: string, init?: RequestInit): Promise<Response> {
  const headers = new Headers(init?.headers);
  if (authToken) headers.set("X-Gunther-Token", authToken);
  return fetch(`${apiBase}${path}`, { ...init, headers });
}

class RecordingChunkRequestError extends Error {
  constructor(message: string, readonly retryable: boolean) {
    super(message);
    this.name = "RecordingChunkRequestError";
  }
}

async function waitForDesktopBackend(): Promise<void> {
  await initializeBackendConnection();
  if (!tauriRuntime) return;
  if (desktopBackendReady) return desktopBackendReady;
  const pending = (async () => {
    let last = "no answer";
    for (let attempt = 0; attempt < 40; attempt += 1) {
      try {
        const problem = await withLocalDeadline(HEALTH_ATTEMPT_TIMEOUT_MS, "Health check timed out.", async (signal) => {
          const response = await authenticatedFetch("/health", { cache: "no-store", signal });
          if (!response.ok) return `status ${response.status}`;
          const health = await response.json() as Partial<Health> | null;
          if (health?.status === "ok" && typeof health.extractionMode === "string") return null;
          return "an unrecognized response";
        });
        if (problem === null) return;
        last = problem;
      } catch {
        // The frozen Python sidecar may still be unpacking on first launch.
        last = "no answer";
      }
      await wait(250);
    }
    log.error("startup", `The knowledge service was ready but its health check failed (${last})`);
    throw new Error(
      `Gunther's knowledge service started but did not answer its health check (${last}). No local data was sent.`,
    );
  })();
  desktopBackendReady = pending;
  try {
    await pending;
  } catch (reason) {
    if (desktopBackendReady === pending) desktopBackendReady = null;
    throw reason;
  }
}

export const ensureBackendReady = (): Promise<void> => waitForDesktopBackend();

/** Connect again after the app restarted its local service, e.g. to move the libraries. */
export async function reconnectBackend(): Promise<void> {
  connectionInitialization = null;
  desktopBackendReady = null;
  mediaTickets.clear();
  mediaRequests.clear();
  authToken = "";
  await waitForDesktopBackend();
}

async function backendFetch(path: string, init?: RequestInit): Promise<Response> {
  await waitForDesktopBackend();
  return authenticatedFetch(path, init);
}

const mediaTickets = new Map<string, MediaTicketOut>();
const mediaRequests = new Map<string, Promise<void>>();
// Allow a seek or a queued image request to reach the service before the 60 s ticket expires.
const MEDIA_RENEW_MS = 5_000;
const MEDIA_TICKET_TIMEOUT_MS = 5_000;
const LIVE_TICKET_RETRIES = 2;
const LIVE_PATH = "/api/recordings/live";
const isLivePath = (path: string) => path === LIVE_PATH || path.startsWith(`${LIVE_PATH}?`);

function mediaPath(input: string) {
  const base = configuredBase ?? window.location.href;
  const target = new URL(input, base);
  if (target.origin.replace(/^ws/, "http") !== new URL(base).origin
    || target.username || target.password || target.searchParams.has("token")) {
    throw new Error("Expected a local media path.");
  }
  if (target.searchParams.has("ticket")) target.searchParams.delete("ticket");
  const path = target.pathname.startsWith("/api/") ? target.pathname : `/api${target.pathname}`;
  return path + target.search;
}

async function fetchMediaTicket(path: string): Promise<MediaTicketOut> {
  await waitForDesktopBackend();
  if (!authToken || !configuredBase || !isLocalServiceAddress(configuredBase)) {
    throw new Error("The local knowledge service is not connected.");
  }
  const target = new URL(path, configuredBase);
  const workspaceId = target.pathname.startsWith("/api/tools/runs/")
    ? (await knowledgeApi.workspaceBootstrap()).workspaceId : target.searchParams.get("workspace_id");
  const grant = await withLocalDeadline(MEDIA_TICKET_TIMEOUT_MS, "The local media ticket request timed out. Please try again.", async (signal) => {
    const response = await authenticatedFetch("/auth/media-ticket", {
      method: "POST", cache: "no-store", redirect: "error", signal,
      headers: { "Content-Type": "application/json", ...(workspaceId && { "X-Gunther-Workspace-Id": workspaceId }) },
      // The service compares the decoded route and parses the original query separately.
      body: JSON.stringify({ path: decodeURIComponent(target.pathname) + target.search }),
    });
    if (!response.ok) throw new Error("The local service could not authorize this file.");
    return response.json() as Promise<MediaTicketOut>;
  });
  if (typeof grant?.ticket !== "string" || !grant.ticket || !(Date.parse(grant.expiresAt) > Date.now())) {
    throw new Error("The local service returned an invalid media ticket.");
  }
  return grant;
}

/** Share one asynchronous request per resource, including its recording or render parameters. */
export async function warmMediaTicket(input: string): Promise<void> {
  if (!tauriRuntime) return;
  const path = mediaPath(input);
  const cached = mediaTickets.get(path);
  if (cached && Date.parse(cached.expiresAt) - Date.now() > MEDIA_RENEW_MS) return;
  const existing = mediaRequests.get(path);
  if (existing) return existing;
  const pending: Promise<void> = fetchMediaTicket(path).then((grant) => {
    // A reconnect invalidates even requests that were still in flight.
    if (mediaRequests.get(path) !== pending) throw new Error("The local service reconnected.");
    // Ordered by insertion, with refreshed grants moved to the end.
    const now = Date.now();
    mediaTickets.delete(path);
    for (const [key, entry] of mediaTickets) {
      if (Date.parse(entry.expiresAt) > now) break;
      mediaTickets.delete(key);
    }
    mediaTickets.set(path, grant);
  }).finally(() => {
    if (mediaRequests.get(path) === pending) mediaRequests.delete(path);
  });
  mediaRequests.set(path, pending);
  return pending;
}

function mediaUrl(path: string): string;
function mediaUrl(path: string, warm: false): string | null;
function mediaUrl(path: string, warm = true): string | null {
  const live = isLivePath(path);
  const origin = configuredBase?.replace(/\/$/, "") ?? "";
  const url = live ? (origin || window.location.origin).replace(/^http/, "ws") + path : origin + path;
  if (!tauriRuntime) return url;
  const grant = mediaTickets.get(path);
  const remaining = grant ? Date.parse(grant.expiresAt) - Date.now() : 0;
  if (warm && remaining <= MEDIA_RENEW_MS) {
    void warmMediaTicket(path).catch(() => log.warn("media", "The local service did not issue a media ticket."));
  }
  if (!grant?.ticket || !(remaining > 0)) return live && !warm ? null : url;
  if (live) mediaTickets.delete(path); // Each socket handshake consumes its own ticket.
  return `${url}${path.includes("?") ? "&" : "?"}ticket=${encodeURIComponent(grant.ticket)}`;
}

/** Use before a download, a new playback or a socket that cannot wait for another render. */
export async function resolveMediaUrl(input: string): Promise<string> {
  const path = mediaPath(input);
  if (!tauriRuntime) return mediaUrl(path);
  // Concurrent handshakes can consume a shared grant or it can expire while
  // waiting. Take and validate the single-use grant in the same turn.
  for (let attempt = 0; attempt <= LIVE_TICKET_RETRIES; attempt += 1) {
    await warmMediaTicket(path);
    const url = mediaUrl(path, false);
    if (url !== null) return url;
  }
  throw new Error("Could not obtain a valid live transcription ticket. Please try again.");
}

function recordingSocketPath(
  context: string,
  purpose: "recording" | "dictation" = "recording",
  live: { offsetMs: number; recordingId?: string | undefined } = { offsetMs: 0 },
) {
  const clock = `&protocol=2&sample_rate=16000&offset_ms=${Math.max(0, Math.round(live.offsetMs))}`;
  const mode = purpose === "dictation" ? "&purpose=dictation" : "";
  const stream = purpose === "dictation" ? "&stream=true" : "";
  const recording = live.recordingId ? `&recording_id=${encodeURIComponent(live.recordingId)}` : "";
  return `${LIVE_PATH}?context=${encodeURIComponent(context)}${mode}${clock}${stream}${recording}`;
}

export const recordingSocketUrl = (...options: Parameters<typeof recordingSocketPath>) =>
  mediaUrl(recordingSocketPath(...options));
export const recordingSocketUrlAsync = (...options: Parameters<typeof recordingSocketPath>) =>
  resolveMediaUrl(recordingSocketPath(...options));
export const recordingAssetUrl = (id: string) =>
  mediaUrl(`/api/recordings/${encodeURIComponent(id)}`);
export const sourceAssetUrl = (id: string) =>
  mediaUrl(`/api/assets/${encodeURIComponent(id)}`);
export const artifactRenderUrl = (baseId: string, artifactId: string, workspaceId: string, snapshot: string, name: string) =>
  mediaUrl(`/api/knowledge-bases/${encodeURIComponent(baseId)}/artifacts/${encodeURIComponent(artifactId)}/renders/${encodeURIComponent(snapshot)}/${encodeURIComponent(name)}?workspace_id=${encodeURIComponent(workspaceId)}`);

async function uploadAsset(
  file: File,
  title: string,
  kind: CreateSourceInput["kind"],
  knowledgeBaseId: string | null,
  notes: string,
  expectedWorkspaceId?: string,
): Promise<AssetCaptureResult> {
  await waitForDesktopBackend();
  const params = new URLSearchParams({
    title,
    fileName: file.name,
    kind,
  });
  if (knowledgeBaseId) params.set("knowledgeBaseId", knowledgeBaseId);
  if (notes.trim()) params.set("notes", notes.trim().slice(0, 5_000));
  const response = await authenticatedFetch(`/captures/assets?${params.toString()}`, {
    method: "POST",
    headers: {
      "Content-Type": file.type || "application/octet-stream",
      ...(expectedWorkspaceId ? { "X-Gunther-Workspace-Id": expectedWorkspaceId } : {}),
    },
    body: file,
  });
  if (!response.ok) {
    const body = (await response.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(body?.detail ?? `File upload failed with status ${response.status}`);
  }
  return response.json() as Promise<AssetCaptureResult>;
}

async function startRecordingSession(title: string, contentType: string, expectedWorkspaceId?: string): Promise<RecordingSession> {
  await waitForDesktopBackend();
  const response = await authenticatedFetch(`/recordings/sessions?title=${encodeURIComponent(title)}`, {
    method: "POST",
    headers: {
      "Content-Type": contentType || "audio/webm",
      ...(expectedWorkspaceId ? { "X-Gunther-Workspace-Id": expectedWorkspaceId } : {}),
    },
  });
  if (!response.ok) {
    const body = (await response.json().catch(() => null)) as { detail?: string } | null;
    throw new Error(body?.detail ?? `Recording session failed with status ${response.status}`);
  }
  return response.json() as Promise<RecordingSession>;
}

async function recordingChunkChecksum(blob: Blob): Promise<string> {
  const digest = await window.crypto.subtle.digest("SHA-256", await blob.arrayBuffer());
  return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function appendRecordingChunk(
  id: string,
  blob: Blob,
  sequence: number,
  expectedWorkspaceId?: string,
  verifiedChecksum?: string,
): Promise<RecordingSession> {
  await waitForDesktopBackend();
  if (verifiedChecksum && !/^[0-9a-f]{64}$/.test(verifiedChecksum)) {
    throw new Error("The recording chunk SHA-256 checksum is invalid.");
  }
  const checksum = verifiedChecksum ?? await recordingChunkChecksum(blob);
  let lastFailure: unknown = null;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      const response = await backendFetch(`/recordings/${encodeURIComponent(id)}/chunks?sequence=${sequence}`, {
        method: "PUT",
        headers: {
          "Content-Type": blob.type || "audio/webm",
          "X-Chunk-SHA256": checksum,
          ...(expectedWorkspaceId ? { "X-Gunther-Workspace-Id": expectedWorkspaceId } : {}),
        },
        body: blob,
      });
      if (response.ok) return response.json() as Promise<RecordingSession>;
      const body = (await response.json().catch(() => null)) as { detail?: string } | null;
      const error = new RecordingChunkRequestError(
        body?.detail ?? `Recording chunk failed with status ${response.status}`,
        response.status >= 500 || response.status === 408 || response.status === 429,
      );
      if (response.status < 500 || attempt === 2) throw error;
      lastFailure = error;
    } catch (reason) {
      lastFailure = reason;
      if (attempt === 2 || (reason instanceof RecordingChunkRequestError && !reason.retryable)) throw reason;
    }
    await wait(180 * 2 ** attempt);
  }
  throw lastFailure instanceof Error ? lastFailure : new Error("Recording chunk could not be saved.");
}

function completeRecordingSession(id: string, expectedWorkspaceId?: string): Promise<RecordingSession> {
  return request<RecordingSession>(`/recordings/${encodeURIComponent(id)}/complete`, { method: "POST" }, expectedWorkspaceId);
}

async function checkpointRecordingSession(
  id: string,
  payload: RecordingCheckpointInput,
  expectedWorkspaceId?: string,
): Promise<RecordingSession> {
  await waitForDesktopBackend();
  let lastFailure: unknown = null;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      const response = await backendFetch(
        `/recordings/${encodeURIComponent(id)}/checkpoint`,
        {
          method: "PATCH",
          headers: {
            "Content-Type": "application/json",
            ...(expectedWorkspaceId ? { "X-Gunther-Workspace-Id": expectedWorkspaceId } : {}),
          },
          body: JSON.stringify(payload),
        },
      );
      if (response.ok) return response.json() as Promise<RecordingSession>;
      const body = (await response.json().catch(() => null)) as { detail?: string } | null;
      const error = new RecordingChunkRequestError(
        body?.detail ?? `Recording checkpoint failed with status ${response.status}`,
        response.status >= 500 || response.status === 408 || response.status === 429,
      );
      if (!error.retryable || attempt === 2) throw error;
      lastFailure = error;
    } catch (reason) {
      lastFailure = reason;
      if (attempt === 2 || (reason instanceof RecordingChunkRequestError && !reason.retryable)) {
        throw reason;
      }
    }
    await wait(180 * 2 ** attempt);
  }
  throw lastFailure instanceof Error
    ? lastFailure
    : new Error("Recording checkpoint could not be saved.");
}

/** The local knowledge service could not be reached at all (as opposed to answering with an error). */
export class ServiceUnavailableError extends Error {
  constructor() {
    super("Gunther’s local service isn’t responding. Your work is safe — try again in a moment.");
    this.name = "ServiceUnavailableError";
  }
}

/** Someone pressed Stop; the question stays in the conversation, marked. */
export class AnswerStoppedError extends Error {
  constructor() {
    super("Stopped. Your question stays in the conversation.");
    this.name = "AnswerStoppedError";
  }
}

export class AnswerStreamError extends RunStreamError {
  constructor(message: string, readonly questionId?: string, status?: number) {
    super(message, status);
    this.name = "AnswerStreamError";
  }
}

const answerTerminal: RunTerminal = {
  stopped: () => new AnswerStoppedError(),
  failed: "The answer could not be written.",
  closed: "The connection closed before the answer was finished.",
  error(message, status, payload) {
    const questionId = (payload as { questionId?: unknown } | null)?.questionId;
    return new AnswerStreamError(message, typeof questionId === "string" ? questionId : undefined, status);
  },
};

/** Someone pressed Stop; nothing was saved. */
export class OutputStoppedError extends Error {
  constructor() {
    super("Stopped. Nothing was saved.");
    this.name = "OutputStoppedError";
  }
}

/** What ends an output stream: a saved version, or (when the run was a turn of the Artifacts agent) how the turn ended. */
export type OutputDone = Artifact | ArtifactTurnOut;
/** Told apart by `outcome`: only a turn has one. */
export const isTurnResult = (done: OutputDone): done is ArtifactTurnOut => "outcome" in done;

/** What is heard while the Artifacts agent works on a message: its own events and the skill's. */
export type ArtifactTurnEvent = ArtifactAgentEvent | OutputEvent;
export type ArtifactTurnRequest = SavedArtifactTurnInput | CreationTurn;

const outputTerminal: RunTerminal = {
  stopped: () => new OutputStoppedError(),
  failed: "The output could not be built.",
  closed: "The connection closed before the output was finished.",
  error(message, status, payload) {
    const error = status === undefined ? undefined : apiError(payload, status, message);
    return error?.code || error?.detail ? error : new RunStreamError(message, status);
  },
};
const turnTerminal: RunTerminal = {
  ...outputTerminal,
  failed: "The message could not be handled.",
  closed: "The connection closed before the message was handled.",
};

const outputsPath = (baseId: string) => `/knowledge-bases/${encodeURIComponent(baseId)}`;
const libraryParams = (ids: readonly string[]) => ids.map((id) => `&knowledgeBaseId=${encodeURIComponent(id)}`).join("");
const keyResultsPath = (baseId: string) => `/knowledge-bases/${encodeURIComponent(baseId)}/key-results`;
const keyResultOriginPath = (baseId: string, origin: Pick<KeyResultJob, "originKind" | "originId">) =>
  `${keyResultsPath(baseId)}/origins/${origin.originKind}/${encodeURIComponent(origin.originId)}`;
const artifactConversationPath = (baseId: string, conversationId: string) =>
  `${outputsPath(baseId)}/artifact-conversations/${encodeURIComponent(conversationId)}`;

/** A failed call, in the log: method, path without its query, and what the service said. */
function logFailure(init: RequestInit | undefined, path: string, what: string) {
  log.warn("api", `${init?.method ?? "GET"} ${path.split("?")[0]} → ${what}`);
}

export class ApiRequestError extends Error {
  constructor(message: string, readonly status: number, readonly code?: string, readonly detail?: unknown) {
    super(message);
  }
}

export function isWorkspaceIdentityMismatch(reason: unknown): reason is ApiRequestError {
  return reason instanceof ApiRequestError && reason.status === 409
    && (reason.code === "workspace_identity_mismatch" || reason.message === "Workspace identity changed");
}

function apiError(payload: unknown, status: number, fallback: string) {
  type ErrorPayload = { code?: unknown; detail?: unknown; message?: unknown; issues?: unknown };
  const body = payload as ErrorPayload | null;
  const detail = body?.detail;
  const nested = detail && typeof detail === "object" && !Array.isArray(detail) ? detail as ErrorPayload : null;
  const code = nested?.code ?? body?.code;
  const message = nested?.detail ?? nested?.message ?? (typeof detail === "string" ? detail : body?.message);
  const issues = Array.isArray(detail) ? detail : Array.isArray(body?.issues) ? body.issues : undefined;
  return new ApiRequestError(
    typeof message === "string" ? message : fallback,
    status,
    typeof code === "string" ? code : undefined,
    nested ?? issues ?? (typeof code === "string" ? body : undefined),
  );
}

interface WorkspaceOptions {
  workspaceId?: string;
}

interface RequestOptions {
  expectedWorkspaceId?: string | undefined;
  logErrors?: boolean;
  jsonHeader?: boolean;
  errorDetails?: boolean | "validation";
}

async function requestResponse(
  path: string, init?: RequestInit,
  { expectedWorkspaceId, logErrors = true, jsonHeader = true, errorDetails = true }: RequestOptions = {},
): Promise<Response> {
  await waitForDesktopBackend();
  const headers = new Headers(init?.headers);
  if (jsonHeader && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  if (expectedWorkspaceId) headers.set("X-Gunther-Workspace-Id", expectedWorkspaceId);
  let response: Response;
  try {
    response = await authenticatedFetch(path, { ...init, headers });
  } catch (reason) {
    // Fetch uses TypeError for a network failure. An aborted request can carry any reason.
    if (reason instanceof TypeError && !init?.signal?.aborted) {
      if (logErrors) logFailure(init, path, `unreachable (${reason.message})`);
      throw new ServiceUnavailableError();
    }
    throw reason;
  }

  if (!response.ok) {
    const fallback = `Request failed with status ${response.status}`;
    // Credential forms must not expose the body of a validation error, which may echo inputs.
    if (!errorDetails || (errorDetails === "validation" && response.status !== 422)) {
      throw new ApiRequestError(fallback, response.status);
    }
    const body: unknown = await response.json().catch((reason: unknown) => {
      if (init?.signal?.aborted) throw reason;
      return null;
    });
    if (errorDetails === "validation") {
      // The relay parser publishes safe validation text. Discard structured
      // validation issues, which can contain the submitted credentials.
      const detail = body && typeof body === "object" && "detail" in body ? body.detail : null;
      throw new ApiRequestError(typeof detail === "string" ? detail : fallback, response.status);
    }
    const error = apiError(body, response.status, fallback);
    if (logErrors) logFailure(init, path, `${response.status} ${error.message}`);
    throw error;
  }
  return response;
}

async function request<T>(path: string, init?: RequestInit, options?: string | RequestOptions): Promise<T> {
  const response = await requestResponse(path, init, typeof options === "string" ? { expectedWorkspaceId: options } : options);
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

async function requestBlob(path: string, init?: RequestInit): Promise<Blob> {
  const response = await requestResponse(path, init);
  return response.blob();
}

function requireStreamBody(response: Response): ReadableStream<Uint8Array> {
  if (!response.body) throw new ApiRequestError(`Request failed with status ${response.status}`, response.status);
  return response.body;
}

async function startRun<Result, Progress>(
  path: string, payload: unknown, onEvent: (event: Progress) => void, terminal: RunTerminal,
  signal?: AbortSignal, expectedWorkspaceId?: string,
): Promise<Result> {
  const response = await requestResponse(path, {
    method: "POST",
    body: JSON.stringify(payload),
    ...(signal ? { signal } : {}),
  }, { expectedWorkspaceId, logErrors: false });
  const body = requireStreamBody(response);
  kickActivity();
  return readRunEvents<Result, Progress>(body, onEvent, terminal);
}

async function writeKnowledgeBase(payload: UpdateKnowledgeBaseInput, expectedWorkspaceId: string, id?: string) {
  if (!expectedWorkspaceId?.trim()) throw new Error("Connect to a workspace before saving a library.");
  const path = id === undefined ? "/knowledge-bases" : `/knowledge-bases/${encodeURIComponent(id)}`;
  return request<KnowledgeBaseMetadata>(path, {
    method: id === undefined ? "POST" : "PATCH",
    body: JSON.stringify(payload),
  }, expectedWorkspaceId);
}

export type DeveloperJobFilter = "all" | "queued" | "running" | "done" | "failed";
export interface DeveloperJobsPage {
  jobs: BackgroundJob[];
  counts?: Record<DeveloperJobFilter, number>;
}

export const knowledgeApi = {
  health: () => request<Health>("/health"),
  mobileGatewayStatus: () => request<MobileGatewayStatus>("/mobile-gateway/status"),
  refreshMobileGateway: () => request<MobileGatewayStatus>("/mobile-gateway/refresh", { method: "POST" }),
  mobileRelaySettings: () => request<MobileRelaySettings>("/mobile-gateway/relay"),
  testMobileRelaySettings: (payload: SaveMobileRelayInput) =>
    request<MobileRelayTestResult>("/mobile-gateway/relay/test", { method: "POST", body: JSON.stringify(payload) }, { errorDetails: "validation", logErrors: false }),
  saveMobileRelaySettings: (payload: SaveMobileRelayInput) =>
    request<MobileRelaySettings>("/mobile-gateway/relay", { method: "PUT", body: JSON.stringify(payload) }, { errorDetails: "validation", logErrors: false }),
  clearMobileRelaySettings: () => request<MobileRelaySettings>("/mobile-gateway/relay", { method: "DELETE" }),
  workspaceBootstrap: () => request<WorkspaceBootstrap>("/workspace/bootstrap"),
  createDevicePairing: (payload: CreateDevicePairingInput) =>
    request<DevicePairingSession>("/pairing/sessions", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  pairedDevices: () => request<PairedDevice[]>("/devices"),
  revokePairedDevice: (id: string) =>
    request<PairedDevice>(`/devices/${encodeURIComponent(id)}/revoke`, {
      method: "POST",
    }),
  /** Search local knowledge, optionally only inside the given libraries. */
  search: (query: string, limit = 20, knowledgeBaseIds: readonly string[] = []) =>
    request<KnowledgeSearchResult[]>(
      `/search?q=${encodeURIComponent(query)}&limit=${limit}${libraryParams(knowledgeBaseIds)}`,
    ),
  homeSummary: (expectedWorkspaceId?: string, signal?: AbortSignal) =>
    request<HomeSummary>("/home/summary", signal ? { signal } : undefined, expectedWorkspaceId),
  homeSearch: (query: string, {
    kind = "all", limit = 24, knowledgeBaseIds = [], expectedWorkspaceId, signal,
  }: {
    kind?: HomeSearchKind;
    limit?: number;
    knowledgeBaseIds?: readonly string[];
    expectedWorkspaceId?: string;
    signal?: AbortSignal;
  } = {}) => request<HomeSearchResponse>(
    `/home/search?q=${encodeURIComponent(query)}&kind=${kind}&limit=${limit}${libraryParams(knowledgeBaseIds)}`,
    signal ? { signal } : undefined, expectedWorkspaceId,
  ),
  summarizeLecture: (payload: CreateLectureSummaryInput) =>
    request<LectureSummary>("/lectures/summarize", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  captureAsset: uploadAsset,
  sourceStructure: (id: string, offset = 0, revisionId?: string | null, blockId?: string | null, limit?: number) =>
    request<SourceStructure>(`/sources/${encodeURIComponent(id)}/structure?offset=${offset}${revisionId ? `&revision_id=${encodeURIComponent(revisionId)}` : ""}${blockId ? `&block_id=${encodeURIComponent(blockId)}` : ""}${limit ? `&limit=${limit}` : ""}`),
  sourceDocument: (id: string, offset = 0, revisionId?: string | null, limit = 500) =>
    request<SourceDocument>(`/sources/${encodeURIComponent(id)}/document?offset=${offset}&limit=${limit}&reading=true${revisionId ? `&revision_id=${encodeURIComponent(revisionId)}` : ""}`),
  reprocessSource: (id: string) => request<SourceProcessing>(`/sources/${encodeURIComponent(id)}/reprocess`, { method: "POST" }),
  topics: (baseId: string) => request<KnowledgeTopic[]>(`/knowledge-bases/${encodeURIComponent(baseId)}/topics`),
  saveTopic: (baseId: string, payload: TopicInput, id?: string) => request<KnowledgeTopic>(
    `/knowledge-bases/${encodeURIComponent(baseId)}/topics${id ? `/${encodeURIComponent(id)}` : ""}`,
    { method: id ? "PATCH" : "POST", body: JSON.stringify(payload) },
  ),
  contents: (baseId: string) => request<LibraryContents>(`/knowledge-bases/${encodeURIComponent(baseId)}/contents`),
  moveContents: (baseId: string, payload: ContentsMoveInput) => request<LibraryContents>(
    `/knowledge-bases/${encodeURIComponent(baseId)}/contents/move`,
    { method: "POST", body: JSON.stringify(payload) },
  ),
  orderContents: (baseId: string, payload: ContentsOrderInput) => request<LibraryContents>(
    `/knowledge-bases/${encodeURIComponent(baseId)}/contents/order`,
    { method: "PUT", body: JSON.stringify(payload) },
  ),
  deleteSection: (baseId: string, sectionId: string) => request<LibraryContents>(
    `/knowledge-bases/${encodeURIComponent(baseId)}/topics/${encodeURIComponent(sectionId)}`,
    { method: "DELETE" },
  ),
  topicSuggestions: (baseId: string) => request<TopicSuggestions>(`/knowledge-bases/${encodeURIComponent(baseId)}/topic-suggestions`),
  sourcePaper: (id: string) => request<SourcePaper>(`/sources/${encodeURIComponent(id)}/paper`),
  sourceDigest: (id: string, options?: WorkspaceOptions) => request<SourceDigestState>(`/sources/${encodeURIComponent(id)}/digest`, undefined, options?.workspaceId),
  writeSourceDigest: (id: string, options?: WorkspaceOptions) => request<SourceDigestState>(`/sources/${encodeURIComponent(id)}/digest`, { method: "POST" }, options?.workspaceId),
  captureWeb: (payload: WebCaptureInput, expectedWorkspaceId?: string) =>
    request<WebCaptureResult>("/captures/web", {
      method: "POST",
      body: JSON.stringify(webCaptureSchema.parse(payload)),
    }, expectedWorkspaceId),
  startRecordingSession,
  appendRecordingChunk,
  checkpointRecordingSession,
  completeRecordingSession,
  recordings: (expectedWorkspaceId?: string) => request<RecordingSession[]>("/recordings", undefined, expectedWorkspaceId),
  recordingMetadata: (id: string, expectedWorkspaceId?: string) => request<RecordingSession>(`/recordings/${encodeURIComponent(id)}/metadata`, undefined, expectedWorkspaceId),
  inbox: (filters: { state?: InboxItemState; itemType?: InboxItemType } = {}) => {
    const params = new URLSearchParams();
    if (filters.state) params.set("state", filters.state);
    if (filters.itemType) params.set("itemType", filters.itemType);
    return request<InboxItem[]>(`/inbox${params.size ? `?${params.toString()}` : ""}`);
  },
  notes: (status?: NotebookNote["status"], query?: string, options?: WorkspaceOptions) => {
    const params = new URLSearchParams();
    if (status) params.set("status", status);
    if (query?.trim()) params.set("q", query.trim());
    const suffix = params.size ? `?${params.toString()}` : "";
    return request<NotebookNote[]>(`/notes${suffix}`, undefined, options?.workspaceId);
  },
  createNote: (payload: CreateNotebookNoteInput = {}, expectedWorkspaceId?: string) =>
    request<NotebookNote>("/notes", {
      method: "POST",
      body: JSON.stringify(payload),
    }, expectedWorkspaceId),
  updateNote: (id: string, payload: UpdateNotebookNoteInput) =>
    request<NotebookNote>(`/notes/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  fileNote: (id: string, knowledgeBaseId: string, expectedWorkspaceId?: string) =>
    request<FileNotebookNoteResult>(`/notes/${encodeURIComponent(id)}/file`, {
      method: "POST",
      body: JSON.stringify({ knowledgeBaseId }),
    }, expectedWorkspaceId),
  knowledgeBases: (expectedWorkspaceId?: string) =>
    request<KnowledgeBaseMetadata[]>("/knowledge-bases", undefined, expectedWorkspaceId),
  libraryOverview: (baseId: string, retry: boolean, signal?: AbortSignal) =>
    request<LibraryOverview>(`${outputsPath(baseId)}/overview${retry ? "?retry=true" : ""}`, {
      method: "POST", ...(signal ? { signal } : {}),
    }),
  createKnowledgeBase: (payload: CreateKnowledgeBaseInput, expectedWorkspaceId: string) =>
    writeKnowledgeBase(payload, expectedWorkspaceId),
  updateKnowledgeBase: (id: string, payload: UpdateKnowledgeBaseInput, expectedWorkspaceId: string) =>
    writeKnowledgeBase(payload, expectedWorkspaceId, id),
  overview: () => request<Overview>("/overview"),
  graph: () => request<KnowledgeGraph>("/graph"),
  sources: (knowledgeBaseId?: string) => request<SourceSummary[]>(knowledgeBaseId ? `/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}/sources` : "/sources"),
  source: (id: string, expectedWorkspaceId?: string) =>
    request<SourceDetail>(`/sources/${encodeURIComponent(id)}`, undefined, expectedWorkspaceId),
  updateSourceContent: (sourceId: string, payload: UpdateSourceContentInput, options?: WorkspaceOptions) =>
    request<SourceDetail>(`/sources/${encodeURIComponent(sourceId)}/content`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }, options?.workspaceId),
  retrySourceAnalysis: (id: string, options?: WorkspaceOptions) =>
    request<SourceAnalysis>(`/sources/${encodeURIComponent(id)}/analysis/retry`, { method: "POST" }, options?.workspaceId),
  renameSource: (id: string, title: string, options?: WorkspaceOptions & { expectedTitle?: string }) =>
    request<SourceSummary>(`/sources/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify({ title, expectedTitle: options?.expectedTitle }),
    }, options?.workspaceId),
  assertions: (status?: Assertion["status"]) =>
    request<Assertion[]>(`/assertions${status ? `?status=${status}` : ""}`),
  importSource: (payload: CreateSourceInput, expectedWorkspaceId?: string, options?: { deferAnalysis?: boolean }) =>
    request<ImportResult>(options?.deferAnalysis ? "/sources?deferAnalysis=true" : "/sources", {
      method: "POST",
      body: JSON.stringify(payload),
    }, expectedWorkspaceId),
  fileSource: (id: string, knowledgeBaseId: string, options?: WorkspaceOptions) =>
    request<FileSourceResult>(`/sources/${encodeURIComponent(id)}/file`, {
      method: "POST",
      body: JSON.stringify({ knowledgeBaseId }),
    }, options?.workspaceId),
  storage: (measure = false) => request<StorageStatus>(measure ? "/storage?measure=1" : "/storage"),
  exportRedactedSettings: () => request<RedactedSettingsExport>("/storage/settings-export"),
  retrievalStatus: () => request<RetrievalStatus>("/retrieval/status"),
  revealLibraryFolder: () => request<{ opened: boolean }>("/storage/reveal", { method: "POST" }),
  serviceSettings: () => request<ServiceSettingsList>("/settings/services"),
  /** Save a service's values: null goes back to the default; a secret left out stays. */
  saveServiceSettings: (id: string, values: Record<string, ServiceSettingValue>) =>
    request<ServiceSettings>(`/settings/services/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify({ values }),
    }),
  /** The models Ask can use now, for the model menu. */
  modelMenu: () => request<ModelMenu>("/models"),
  modelsOverview: () => request<ModelsOverview>("/settings/models"),
  usageSummary: (range: UsageRange, tzOffset: number) =>
    request<UsageSummary>(`/usage/summary?range=${range}&tzOffset=${tzOffset}`),
  usageRecent: (limit = 50) => request<{ requests: UsageRequest[] }>(`/usage/recent?limit=${limit}`).then((body) => body.requests),
  clearUsage: () => request<void>("/usage", { method: "DELETE" }),
  addProvider: (payload: ProviderInput) =>
    request<ModelsOverview>("/settings/providers", { method: "POST", body: JSON.stringify(payload) }),
  updateProvider: (id: string, payload: ProviderInput) =>
    request<ModelsOverview>(`/settings/providers/${encodeURIComponent(id)}`, { method: "PUT", body: JSON.stringify(payload) }),
  removeProvider: (id: string) =>
    request<ModelsOverview>(`/settings/providers/${encodeURIComponent(id)}`, { method: "DELETE" }),
  /** Try a provider with the values on screen; without an id, one not added yet. */
  testProvider: (id: string | null, payload: ProviderInput) =>
    request<ProviderTestResult>(id ? `/settings/providers/${encodeURIComponent(id)}/test` : "/settings/providers/test", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  saveModelRoles: (roles: Partial<Record<ModelRole["id"], { model: string | null; effort: Effort }>>) =>
    request<ModelsOverview>("/settings/model-roles", { method: "PUT", body: JSON.stringify({ roles }) }),
  speechOverview: () => request<SpeechOverview>("/settings/speech"),
  addSpeechProvider: (payload: SpeechProviderInput) =>
    request<SpeechOverview>("/settings/speech/providers", { method: "POST", body: JSON.stringify(payload) }),
  updateSpeechProvider: (id: string, payload: SpeechProviderInput) =>
    request<SpeechOverview>(`/settings/speech/providers/${encodeURIComponent(id)}`, { method: "PUT", body: JSON.stringify(payload) }),
  removeSpeechProvider: (id: string) =>
    request<SpeechOverview>(`/settings/speech/providers/${encodeURIComponent(id)}`, { method: "DELETE" }),
  testSpeechProvider: (id: string, payload: SpeechProviderInput) =>
    request<SpeechTestResult>(`/settings/speech/providers/${encodeURIComponent(id)}/test`, { method: "POST", body: JSON.stringify(payload) }),
  ttsOverview: () => request<TtsOverview>("/settings/tts"),
  addTtsProvider: (payload: TtsProviderInput) =>
    request<TtsOverview>("/settings/tts/providers", { method: "POST", body: JSON.stringify(payload) }),
  updateTtsProvider: (id: string, payload: TtsProviderInput) =>
    request<TtsOverview>(`/settings/tts/providers/${encodeURIComponent(id)}`, { method: "PUT", body: JSON.stringify(payload) }),
  removeTtsProvider: (id: string) =>
    request<TtsOverview>(`/settings/tts/providers/${encodeURIComponent(id)}`, { method: "DELETE" }),
  saveTtsRoles: (roles: Partial<Record<TtsRole["id"], TtsRoleInput>>) =>
    request<TtsOverview>("/settings/tts/roles", { method: "PUT", body: JSON.stringify({ roles }) }),
  clearTtsCache: () => request<TtsOverview>("/settings/tts/cache", { method: "DELETE" }),
  clearDeveloperTraces: () => request<ClearTracesResult>("/developer/traces", { method: "DELETE" }),
  retryDeveloperJob: (jobId: string) =>
    request<BackgroundJob>(`/developer/jobs/${encodeURIComponent(jobId)}/retry`, { method: "POST" }),
  developerDiagnostics: () => request<DeveloperDiagnostics>("/developer/diagnostics"),
  developerSettings: () => request<DeveloperSettings>("/settings/developer"),
  saveDeveloperSettings: (settings: DeveloperSettings) =>
    request<DeveloperSettings>("/settings/developer", { method: "PUT", body: JSON.stringify(settings) }),
  /** How an answer was made; fails with a reason when it was not kept. */
  messageTrace: (sessionId: string, messageId: string) =>
    request<AnswerTrace>(`/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/trace`),
  developerLogs: (level: "info" | "warning" | "error" = "info") =>
    request<{ lines: LogLine[] }>(`/developer/logs?level=${level}`).then((body) => body.lines),
  developerJobsPage: (state?: Exclude<DeveloperJobFilter, "all"> | null) =>
    request<DeveloperJobsPage>(state ? `/developer/jobs?state=${encodeURIComponent(state)}` : "/developer/jobs"),
  developerJobs: (): Promise<BackgroundJob[]> => knowledgeApi.developerJobsPage().then((page) => page.jobs),
  /** A short line spoken with the settings on screen, saved or not. */
  ttsSample: (payload: TtsSampleInput) => requestBlob("/settings/tts/sample", { method: "POST", body: JSON.stringify(payload) }),
  /** Find the audio of an answer, or start making it in parts that can play as they arrive. */
  beginSpeech: (sessionId: string, messageId: string, fresh = false) =>
    request<SpeechStart>(`/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/speech/begin${fresh ? "?fresh=true" : ""}`, { method: "POST" }),
  speechPart: (jobId: string, index: number) => requestBlob(`/speech/jobs/${encodeURIComponent(jobId)}/parts/${index}`),
  /** What was (or is being) spoken for an answer: tables and pictures as the narrator put them. */
  speechScript: (source: { clipId: string } | { jobId: string }) =>
    request<{ script: string }>("clipId" in source ? `/speech/clips/${encodeURIComponent(source.clipId)}/script` : `/speech/jobs/${encodeURIComponent(source.jobId)}/script`),
  speechAudio: (clipId: string) => requestBlob(`/speech/clips/${encodeURIComponent(clipId)}/audio`),
  saveSpeechRoles: (roles: Record<string, SpeechRoleInput>, vocabulary?: string[]) =>
    request<SpeechOverview>("/settings/speech/roles", { method: "PUT", body: JSON.stringify({ roles, ...(vocabulary !== undefined ? { vocabulary } : {}) }) }),
  /** Listen again to a stretch of a recording that is being captured (the backend keeps a copy of its audio). */
  relistenRecording: (id: string, body: {
    startMs: number;
    endMs: number;
    pass: "minute" | "retry" | "final";
    context: { terms: string[]; before: string; after?: string };
  }, signal?: AbortSignal) =>
    request<{
      text: string;
      sentences: { start_ms: number; end_ms: number; text: string }[];
      model: string;
      provider: string;
      missing: [number, number][];
    }>(`/recordings/${encodeURIComponent(id)}/relisten`, { method: "POST", body: JSON.stringify(body), signal: signal ?? null }),
  /** Where paragraphs start among these sentences, by content (the Analysis model). Whole numbers only: no text comes back. */
  groupParagraphs: (id: string, body: { sentences: string[]; before: string; pass: "live" }, signal?: AbortSignal) =>
    request<{ starts: number[]; model: string }>(`/recordings/${encodeURIComponent(id)}/paragraphs`, { method: "POST", body: JSON.stringify(body), signal: signal ?? null }),
  /** How transcribing a recording again stands. */
  transcribeAgainStatus: (recordingId: string) => request<TranscribeAgainStatus>(`/recordings/${encodeURIComponent(recordingId)}/transcribe-again`),
  /** Hear a recording's saved audio again with the Recording model and replace its transcript. */
  transcribeAgain: (recordingId: string) =>
    request<TranscribeAgainStatus>(`/recordings/${encodeURIComponent(recordingId)}/transcribe-again`, { method: "POST" }).then((status) => { kickActivity(); return status; }),
  /** What Gunther is working on. With `after`, waits (up to 25 s) until the list changes. */
  activity: (after?: number, signal?: AbortSignal) =>
    request<ActivityList>(`/activity${after === undefined ? "" : `?after=${after}`}`, signal ? { signal } : undefined),
  stopActivity: (id: string) =>
    request<void>(`/activity/${encodeURIComponent(id)}/stop`, { method: "POST" }).finally(kickActivity),
  dismissActivity: (id: string) =>
    request<void>(`/activity/${encodeURIComponent(id)}/dismiss`, { method: "POST" }).finally(kickActivity),
  clearActivity: () => request<void>(`/activity/clear`, { method: "POST" }).finally(kickActivity),
  testServiceSettings: (id: string, values: Record<string, ServiceSettingValue>) =>
    request<ServiceTestResult>(`/settings/services/${encodeURIComponent(id)}/test`, {
      method: "POST",
      body: JSON.stringify({ values }),
    }),
  /** An output entry carries the saved address to reopen after restore. */
  trash: () => request<TrashItem[]>("/trash"),
  trashSource: (id: string, options?: WorkspaceOptions) =>
    request<TrashItem>(`/sources/${encodeURIComponent(id)}/trash`, { method: "POST" }, options?.workspaceId),
  trashNote: (id: string, options?: WorkspaceOptions) =>
    request<TrashItem>(`/notes/${encodeURIComponent(id)}/trash`, { method: "POST" }, options?.workspaceId),
  trashLibrary: (id: string, options?: WorkspaceOptions) =>
    request<TrashItem>(`/knowledge-bases/${encodeURIComponent(id)}/trash`, { method: "POST" }, options?.workspaceId),
  trashOutput: (baseId: string, artifactId: string, workspaceId: string) =>
    request<TrashItem>(`${outputsPath(baseId)}/artifacts/${encodeURIComponent(artifactId)}/trash`, { method: "POST" }, workspaceId),
  trashOutputConversation: (baseId: string, conversationId: string, workspaceId: string) =>
    request<TrashItem>(`${artifactConversationPath(baseId, conversationId)}/trash`, { method: "POST" }, workspaceId),
  restoreFromTrash: (kind: TrashItemKind, id: string, options?: WorkspaceOptions) =>
    request<TrashItem>(`/trash/${kind}/${encodeURIComponent(id)}/restore`, { method: "POST" }, options?.workspaceId),
  deleteForever: (kind: TrashItemKind, id: string) =>
    request<TrashItem>(`/trash/${kind}/${encodeURIComponent(id)}`, { method: "DELETE" }),
  emptyTrash: () => request<{ deleted: number }>("/trash", { method: "DELETE" }),
  updateAssertionStatus: (id: string, payload: UpdateAssertionStatusInput, options?: WorkspaceOptions) =>
    request<Assertion>(`/assertions/${id}/status`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }, options?.workspaceId),
  updateSourceAssertionStatuses: (id: string, payload: UpdateAssertionStatusInput, options?: WorkspaceOptions) =>
    request<Assertion[]>(`/sources/${encodeURIComponent(id)}/assertions/status`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }, options?.workspaceId),
  sessions: (knowledgeBaseId: string, includeArchived = false) =>
    request<KnowledgeSessionSummary[]>(
      `/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}/sessions${includeArchived ? "?includeArchived=true" : ""}`,
    ),
  createSession: (knowledgeBaseId: string, payload: CreateKnowledgeSessionInput = { selectedSourceIds: [] }, expectedWorkspaceId?: string) =>
    request<KnowledgeSession>(`/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}/sessions`, {
      method: "POST",
      body: JSON.stringify(payload),
    }, expectedWorkspaceId),
  /** The skills the composer's `/` menu offers. */
  askSkills: () => request<AskSkill[]>("/ask/skills"),
  session: (id: string, expectedWorkspaceId?: string) =>
    request<KnowledgeSession>(`/sessions/${encodeURIComponent(id)}`, undefined, expectedWorkspaceId),
  branchSession: (sessionId: string, messageId: string) =>
    request<KnowledgeSession>(`/sessions/${encodeURIComponent(sessionId)}/messages/${encodeURIComponent(messageId)}/branch`, {
      method: "POST",
    }),
  updateSession: (id: string, payload: UpdateKnowledgeSessionInput) =>
    request<KnowledgeSessionSummary>(`/sessions/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  /** Send a message and hear the agent at work; resolves with the saved turn. */
  sendMessageStream: (
    id: string, payload: CreateSessionMessageInput, onEvent: (event: AnswerEvent) => void, signal?: AbortSignal, expectedWorkspaceId?: string,
  ) => startRun<ConversationTurn, AnswerEvent>(
    `/sessions/${encodeURIComponent(id)}/messages/stream`, payload, onEvent, answerTerminal, signal, expectedWorkspaceId,
  ),
  /**
   * Follow an answer still being written in this conversation: what it did so far, then live.
   * Null when none is. Aborting only stops listening; the answer is still saved.
   */
  followAnswer: async (
    id: string, onEvent: (event: AnswerEvent) => void, signal?: AbortSignal, expectedWorkspaceId?: string,
  ): Promise<ConversationTurn | null> => {
    const response = await requestResponse(`/sessions/${encodeURIComponent(id)}/answer/stream`,
      signal ? { signal } : {}, { expectedWorkspaceId, logErrors: false, jsonHeader: false });
    if (response.status === 204 || !response.body) return null;
    return readRunEvents<ConversationTurn, AnswerEvent>(response.body, onEvent, answerTerminal);
  },
  /** Stop the answer being written; its stream then ends with AnswerStoppedError. */
  stopAnswer: (id: string, expectedWorkspaceId?: string) =>
    request<void>(`/sessions/${encodeURIComponent(id)}/answer/stop`, { method: "POST" }, expectedWorkspaceId),
  /** Fold the last answer into the conversation's brief; a failure comes back as `error`. */
  refreshBrief: (id: string, expectedWorkspaceId?: string) =>
    request<ConversationBrief>(`/sessions/${encodeURIComponent(id)}/brief/refresh`, { method: "POST" }, expectedWorkspaceId),
  editBrief: (id: string, brief: ConversationBriefInput, expectedWorkspaceId?: string) =>
    request<ConversationBrief>(`/sessions/${encodeURIComponent(id)}/brief`, {
      method: "PATCH",
      body: JSON.stringify(brief),
    }, expectedWorkspaceId),
  fileSession: (id: string, knowledgeBaseId: string, expectedWorkspaceId?: string) =>
    request<KnowledgeSessionSummary>(`/sessions/${encodeURIComponent(id)}/file`, {
      method: "POST",
      body: JSON.stringify({ knowledgeBaseId }),
    }, expectedWorkspaceId),
  proposals: (knowledgeBaseId: string, status?: KnowledgeProposal["status"]) =>
    request<KnowledgeProposal[]>(`/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}/proposals${status ? `?status=${status}` : ""}`),
  knowledgeUnits: (knowledgeBaseId: string) =>
    request<KnowledgeUnit[]>(`/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}/units`),
  keyResults: (baseId: string, signal?: AbortSignal, sourceIds?: readonly string[], expectedWorkspaceId?: string) =>
    request<KeyResult[]>(keyResultsPath(baseId), {
      ...(signal ? { signal } : {}),
      ...(sourceIds === undefined ? {} : { method: "POST", body: JSON.stringify({ sourceIds }) }),
    }, expectedWorkspaceId),
  pendingSavedAnswers: (baseId: string, signal: AbortSignal) =>
    request<PendingSavedAnswer[]>(`${keyResultsPath(baseId)}/pending-saved-answers`, { signal }),
  keyResultOrigin: (baseId: string, origin: Pick<KeyResultJob, "originKind" | "originId">, signal: AbortSignal) =>
    request<KeyResultJob>(keyResultOriginPath(baseId, origin), { signal }),
  undoKeyResults: (baseId: string, origin: Pick<KeyResultJob, "originKind" | "originId">) =>
    request<KeyResultJob>(`${keyResultOriginPath(baseId, origin)}/undo`, { method: "POST" }),
  retryKeyResults: (baseId: string, jobId: string) =>
    request<KeyResultJob>(`${keyResultsPath(baseId)}/jobs/${encodeURIComponent(jobId)}/retry`, { method: "POST" }),
  removeKeyResult: (baseId: string, id: string) =>
    request<{ removedAt: string }>(`${keyResultsPath(baseId)}/${encodeURIComponent(id)}/remove?withUndo=true`, { method: "POST" }),
  restoreKeyResult: (baseId: string, id: string, removedAt: string) =>
    request<void>(`${keyResultsPath(baseId)}/${encodeURIComponent(id)}/restore?removedAt=${encodeURIComponent(removedAt)}`, { method: "POST" }),
  outputTypes: (signal: AbortSignal) => request<OutputType[]>("/output-types", { signal }),
  artifacts: (knowledgeBaseId: string, expectedWorkspaceId: string) =>
    request<ArtifactSummary[]>(
      `/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}/artifacts`,
      undefined,
      expectedWorkspaceId,
    ),
  /** Read a saved version with its canonical outline IDs. */
  artifact: (knowledgeBaseId: string, artifactId: string, expectedWorkspaceId: string) =>
    request<Artifact>(
      `/knowledge-bases/${encodeURIComponent(knowledgeBaseId)}/artifacts/${encodeURIComponent(artifactId)}`,
      undefined,
      expectedWorkspaceId,
    ),
  /** Send one Artifacts turn and hear the agents at work. */
  artifactTurnStream: (baseId: string, conversationId: string, payload: ArtifactTurnRequest, workspaceId: string, onEvent: (event: ArtifactTurnEvent) => void, signal?: AbortSignal) =>
    startRun<ArtifactTurnOut, ArtifactTurnEvent>(`${artifactConversationPath(baseId, conversationId)}/messages/stream`, payload, onEvent, turnTerminal, signal, workspaceId),
  /** Replay and follow this conversation's live run. Aborting only stops listening. */
  followArtifactTurn: async (baseId: string, conversationId: string, workspaceId: string, onEvent: (event: ArtifactTurnEvent) => void, signal?: AbortSignal): Promise<OutputDone | null> => {
    const response = await requestResponse(`${artifactConversationPath(baseId, conversationId)}/stream`, {
      method: "GET",
      ...(signal ? { signal } : {}),
    }, { expectedWorkspaceId: workspaceId, logErrors: false });
    if (response.status === 204) return null;
    return readRunEvents<OutputDone, ArtifactTurnEvent>(requireStreamBody(response), onEvent, outputTerminal);
  },
  /** The Artifacts conversations of a library, the latest first. */
  artifactConversations: (baseId: string, workspaceId: string) =>
    request<ArtifactConversationSummary[]>(`${outputsPath(baseId)}/artifact-conversations`, undefined, workspaceId),
  /** One conversation: its messages, brief and works. */
  artifactConversation: (baseId: string, conversationId: string, workspaceId: string) =>
    request<ArtifactConversationDetail>(artifactConversationPath(baseId, conversationId), undefined, workspaceId),
  patchArtifactWork: (baseId: string, conversationId: string, workKey: string, input: WorkPlanPatch, workspaceId: string) =>
    request<ArtifactConversationDetail>(`${artifactConversationPath(baseId, conversationId)}/works/${encodeURIComponent(workKey)}`, {
      method: "PATCH", body: JSON.stringify(input),
    }, workspaceId),
  /** Start a conversation under the id given; asking for one that exists returns it. */
  createArtifactConversation: (baseId: string, payload: CreateArtifactConversationRequest, workspaceId: string) =>
    request<ArtifactConversationDetail>(`${outputsPath(baseId)}/artifact-conversations`, { method: "POST", body: JSON.stringify(payload) }, workspaceId),
  /** Rename a conversation, change what it reads from, or archive it. */
  updateArtifactConversation: (baseId: string, conversationId: string, payload: UpdateArtifactConversationRequest, workspaceId: string) =>
    request<ArtifactConversationDetail>(artifactConversationPath(baseId, conversationId), { method: "PATCH", body: JSON.stringify(payload) }, workspaceId),
  /** Take in the conversations a device kept; ids the service has are skipped. */
  importArtifactConversations: (baseId: string, payload: ImportArtifactConversationsRequest, workspaceId: string) =>
    request<ArtifactConversationSummary[]>(`${outputsPath(baseId)}/artifact-conversations/import`, { method: "POST", body: JSON.stringify(payload) }, workspaceId),
  /** Stop the run owned by this conversation. */
  stopArtifactTurn: (baseId: string, conversationId: string, workspaceId: string) =>
    request<void>(`${artifactConversationPath(baseId, conversationId)}/stop`, { method: "POST" }, workspaceId),
  /** Save typed text as the next version, exactly as typed. */
  editOutput: (baseId: string, artifactId: string, payload: EditOutputRequest, workspaceId: string) =>
    request<Artifact>(`${outputsPath(baseId)}/artifacts/${encodeURIComponent(artifactId)}/edits`, { method: "POST", body: JSON.stringify(payload) }, workspaceId),
  /** Have the Checker look at the sections it has not checked as they read now. */
  reviewSlidesStream: (baseId: string, artifactId: string, payload: { clientRequestId: string; model?: string; effort?: string }, workspaceId: string, onEvent: (event: OutputEvent) => void, signal?: AbortSignal) =>
    startRun<Artifact, OutputEvent>(`${outputsPath(baseId)}/artifacts/${encodeURIComponent(artifactId)}/visual-review/stream`, payload, onEvent, outputTerminal, signal, workspaceId),
  /** Draw every slide of the latest version again in another style: the next version. */
  restyleSlidesStream: (baseId: string, artifactId: string, payload: RestyleSlidesRequest, workspaceId: string, onEvent: (event: OutputEvent) => void, signal?: AbortSignal) =>
    startRun<Artifact, OutputEvent>(`${outputsPath(baseId)}/artifacts/${encodeURIComponent(artifactId)}/restyle/stream`, payload, onEvent, outputTerminal, signal, workspaceId),
  retryAudioStream: (baseId: string, artifactId: string, payload: { voices?: VoicePair }, workspaceId: string, onEvent: (event: OutputEvent) => void, signal?: AbortSignal) =>
    startRun<Artifact, OutputEvent>(`${outputsPath(baseId)}/artifacts/${encodeURIComponent(artifactId)}/audio/stream`, payload, onEvent, outputTerminal, signal, workspaceId),
  checkOutput: (baseId: string, artifactId: string, workspaceId: string) =>
    request<Artifact>(`${outputsPath(baseId)}/artifacts/${encodeURIComponent(artifactId)}/check`, { method: "POST" }, workspaceId),
};

export { requestResponse, answerTerminal };
