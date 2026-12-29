import type {
  LectureSummary,
  RecordingAsset,
  RecordingCheckpointInput,
  RecordingMoment,
  RecordingSession,
} from "@gunther/contracts";
import { forwardRef, useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState, type ChangeEvent } from "react";
import {
  AudioLines,
  Bookmark,
  CircleAlert,
  Download,
  HardDrive,
  LoaderCircle,
  Pause,
  Play,
  RotateCcw,
  Sparkles,
  Square,
  Upload,
  X,
} from "lucide-react";
import { knowledgeApi, recordingAssetUrl } from "../api";
import { flushAudio, offerAudio } from "../services/audioQueue";
import {
  appendLiveAudio,
  commitLiveAudio,
  openLiveTranscription,
  readLiveTranscriptionEvent,
} from "../services/liveTranscriptionTransport";
import { runOnce } from "../services/singleFlight";
import { encodePcm16, pcm16Length } from "../services/pcm";
import {
  applyGrouping,
  applyLiveEvent,
  applyRetry,
  applyWindowResult,
  beginCheck,
  beginGrouping,
  beginRetry,
  confirmLive,
  editParagraph,
  emptyTranscript,
  hasTranscriptContent,
  groupingRequest,
  decodeTranscriptState,
  nextWindow,
  renderTranscript,
  retryRange,
  storableTranscript,
  tokenize,
  transcriptFromText,
  type GroupingOutcome,
  type TranscriptState,
  type WindowOutcome,
} from "../services/liveTranscript";
import { parseTranscript } from "../items/sourceContent";
import { isMac } from "../shortcuts/shortcuts";
import { TranscriptParagraphs } from "./TranscriptParagraphs";
import { preserveRecordingDraft, type ImportedAudioDraft, type RecordingDraft } from "../services/recordingDrafts";
import {
  assertRecordingSpoolAvailable,
  bindRecordingSpoolWorkspace,
  deleteAcknowledgedRecordingSpool,
  deleteRecordingSpoolChunk,
  listRecordingSpool,
  spoolRecordingChunk,
  type RecordingSpoolChunk,
} from "../services/recordingSpool";

export type RecorderPhase = "idle" | "requesting" | "importing" | "recording" | "paused" | "stopped" | "error";

export interface RecorderSnapshot {
  phase: RecorderPhase;
  seconds: number;
  persistence: "idle" | "saving" | "saved" | "recovering";
  transcriptWords: number;
  transcriptionLabel: string;
  markedMoments: number;
}

export interface LectureRecorderHandle {
  start: () => void;
  pause: () => void;
  resume: () => void;
  stop: () => void;
  markMoment: () => void;
  restore: (draft: RecordingDraft) => void;
  /** Freeze the latest text for saving, without waiting for transcript work. */
  prepareSave: () => string | null;
}

const IMPORT_CHUNK_SIZE_BYTES = 8 * 1024 * 1024;
const IMPORT_MAX_SIZE_BYTES = 2 * 1024 * 1024 * 1024;
export const MICROPHONE_PERMISSION_TIMEOUT_MS = 15_000;

export class MicrophonePermissionTimeoutError extends Error {
  constructor() {
    super("The microphone permission request timed out.");
    this.name = "MicrophonePermissionTimeoutError";
  }
}

/** What the header shows for the transcription service that answered: its name and model. */
export function transcriptionLabelFor(ready: Record<string, unknown>): string {
  const provider = typeof ready.provider === "string" ? ready.provider : "";
  const model = typeof ready.model === "string" ? ready.model : "";
  if (provider === "sensevoice") return "SenseVoice · local";
  const names: Record<string, string> = { qwen: "Qwen", compatible: "Transcription server" };
  const name = names[provider] ?? (provider || "Transcription");
  return model ? `${name} · ${model}` : name;
}

function stopMediaStream(stream: MediaStream) {
  stream.getTracks().forEach((track) => track.stop());
}

/**
 * `getUserMedia` has no portable cancellation primitive. Once Gunther stops
 * waiting, a late permission grant still resolves the browser promise, so the
 * returned tracks must be stopped explicitly instead of leaking a live mic.
 */
export function requestMicrophoneStream(
  mediaDevices: Pick<MediaDevices, "getUserMedia">,
  constraints: MediaStreamConstraints,
  options: { signal?: AbortSignal; timeoutMs?: number } = {},
): Promise<MediaStream> {
  const { signal, timeoutMs = MICROPHONE_PERMISSION_TIMEOUT_MS } = options;
  return new Promise<MediaStream>((resolve, reject) => {
    let finished = false;
    let timeoutId: number | null = null;

    const cleanup = () => {
      if (timeoutId !== null) window.clearTimeout(timeoutId);
      timeoutId = null;
      signal?.removeEventListener("abort", onAbort);
    };
    const rejectOnce = (reason: unknown) => {
      if (finished) return;
      finished = true;
      cleanup();
      reject(reason);
    };
    const onAbort = () => {
      rejectOnce(new DOMException("The microphone request was cancelled.", "AbortError"));
    };

    if (signal?.aborted) {
      onAbort();
      return;
    }
    signal?.addEventListener("abort", onAbort, { once: true });
    timeoutId = window.setTimeout(() => {
      rejectOnce(new MicrophonePermissionTimeoutError());
    }, timeoutMs);

    try {
      void mediaDevices.getUserMedia(constraints).then(
        (stream) => {
          if (finished || signal?.aborted) {
            stopMediaStream(stream);
            return;
          }
          finished = true;
          cleanup();
          resolve(stream);
        },
        (reason: unknown) => rejectOnce(reason),
      );
    } catch (reason) {
      rejectOnce(reason);
    }
  });
}

type MicrophoneIssue = "timeout" | "denied" | "unavailable" | "failed";

function microphoneFailure(reason: unknown): { issue: MicrophoneIssue; notice: string } {
  const name = reason && typeof reason === "object" && "name" in reason
    ? String(reason.name)
    : "";
  // Use Gunther's desktop guidance when there is no platform identifier.
  const mac = !navigator.platform || isMac();
  if (name === "MicrophonePermissionTimeoutError") {
    return {
      issue: "timeout",
      notice: mac
        ? "macOS has not answered the microphone request. Check for a permission dialog behind this window. If none appears, open System Settings → Privacy & Security → Microphone, enable Gunther, then choose Retry microphone."
        : "The microphone request timed out. Check for a permission dialog behind this window. If none appears, allow Gunther to use the microphone in your system settings, then choose Retry microphone.",
    };
  }
  if (name === "NotAllowedError" || name === "SecurityError") {
    return {
      issue: "denied",
      notice: mac
        ? "Microphone access was denied. Open macOS System Settings → Privacy & Security → Microphone, enable Gunther, then return here and choose Retry microphone."
        : "Microphone access was denied. Allow Gunther to use the microphone in your system settings, then choose Retry microphone.",
    };
  }
  if (name === "NotFoundError" || name === "OverconstrainedError") {
    return {
      issue: "unavailable",
      notice: mac
        ? "macOS could not find an available microphone. Connect or enable an input in System Settings → Sound → Input, then choose Retry microphone."
        : "No microphone is available. Connect a microphone or enable an input in your system sound settings, then choose Retry microphone.",
    };
  }
  const detail = reason instanceof Error ? reason.message : "Unknown microphone error";
  return {
    issue: "failed",
    notice: mac
      ? `macOS could not open the microphone. Check System Settings → Privacy & Security → Microphone and Sound → Input, then choose Retry microphone. Details: ${detail}`
      : `Could not open the microphone. Check microphone permissions and audio input in your system settings, then choose Retry microphone. Details: ${detail}`,
  };
}

/** Keep enough headroom for IndexedDB bookkeeping and normal app writes. */
export function importStorageHasCapacity(
  estimate: { quota?: number; usage?: number },
  fileSizeBytes: number,
): boolean {
  if (!Number.isFinite(estimate.quota) || !Number.isFinite(estimate.usage)) return true;
  const quota = estimate.quota ?? 0;
  const usage = estimate.usage ?? 0;
  const reserve = Math.max(64 * 1024 * 1024, Math.ceil(fileSizeBytes * 0.05));
  return Math.max(0, quota - usage) >= fileSizeBytes + reserve;
}

export function importedAudioSpoolIsComplete(
  imported: ImportedAudioDraft,
  chunks: Array<Pick<RecordingSpoolChunk, "sequence" | "sizeBytes" | "source">>,
  acknowledged: Pick<RecordingSession, "nextExpectedSequence" | "sizeBytes"> = {
    nextExpectedSequence: 0, sizeBytes: 0,
  },
): boolean {
  const start = acknowledged.nextExpectedSequence;
  const prefixBytes = Math.min(start * imported.chunkSizeBytes, imported.sizeBytes);
  return Number.isSafeInteger(start) && start >= 0
    && acknowledged.sizeBytes === prefixBytes
    && chunks.length === imported.chunkCount - start
    && chunks.every((chunk, index) => {
      const sequence = start + index;
      const size = Math.min(imported.chunkSizeBytes, imported.sizeBytes - sequence * imported.chunkSizeBytes);
      return chunk.sequence === sequence && chunk.source === "import" && chunk.sizeBytes === size;
    });
}

async function assertImportedAudioStorageAvailable(fileSizeBytes: number): Promise<void> {
  const storage = navigator.storage;
  if (!storage) return;
  try {
    await storage.persist?.();
  } catch {
    // Persistence is an optimization. IndexedDB errors remain authoritative.
  }
  const estimate = await storage.estimate?.();
  if (estimate && !importStorageHasCapacity(estimate, fileSizeBytes)) {
    throw new Error("This device does not have enough durable app storage for a recoverable copy of this audio file.");
  }
}

function isRecordingSession(recording: RecordingAsset): recording is RecordingSession {
  return "checkpointRevision" in recording && "recovery" in recording;
}

function mergeTranscript(
  localTranscript: string,
  remoteTranscript: string,
  localUpdatedAt: string,
  remoteUpdatedAt: string | null,
) {
  const local = localTranscript.trim();
  const remote = remoteTranscript.trim();
  if (!local) return remote;
  if (!remote) return local;
  if (local.includes(remote)) return local;
  if (remote.includes(local)) return remote;
  if (remoteUpdatedAt && remoteUpdatedAt > localUpdatedAt) return remote;
  if (localUpdatedAt) return local;
  return remote.length > local.length ? remote : local;
}

function mergeMoments(local: RecordingMoment[], remote: RecordingMoment[]) {
  const merged = new Map<string, RecordingMoment>();
  [...remote, ...local].forEach((moment) => {
    merged.set(`${moment.seconds}:${moment.label}`, moment);
  });
  return [...merged.values()].sort((left, right) => left.seconds - right.seconds);
}

/** Live audio waits this long for a connection, then the oldest goes (it stays in the saved file). */
const PENDING_AUDIO_MS = 60_000;
/** Audio already sent is kept this long, to send again if the connection drops before it is heard. */
const SENT_AUDIO_MS = 30_000;
/** Pause and Stop wait this long for the last sentence before going on without it. */
const FLUSH_WAIT_MS = 10_000;
const LIVE_RATE = 16_000;

interface PendingAudio {
  audio: string;
  offsetMs: number;
  ms: number;
}

/** What a checkpoint or draft keeps of the transcript: no draft; lighter once it is very long. */
function segmentsPayload(state: TranscriptState): TranscriptState | null {
  if (!hasTranscriptContent(state)) return null;
  const stored = storableTranscript(state);
  return stored.sentences.length > 3_000
    ? { ...stored, windows: stored.windows.map((window) => ({ ...window, live: [] })) }
    : stored;
}

async function startRecordingUpload(title: string, contentType: string, workspaceId: string) {
  const session = await knowledgeApi.startRecordingSession(title, contentType, workspaceId);
  if (session.nextExpectedSequence !== 0 || session.sizeBytes !== 0) {
    throw new Error("A new recording session did not start with an empty server ledger.");
  }
  return session;
}

async function readBoundSpool(
  session: RecordingSession, workspaceId: string, acknowledgedSequence?: number,
) {
  // Both callers verify the session in this workspace before migrating legacy chunks.
  await bindRecordingSpoolWorkspace(session.id, workspaceId);
  if (acknowledgedSequence !== undefined) {
    await deleteAcknowledgedRecordingSpool(session.id, acknowledgedSequence, workspaceId);
  }
  return listRecordingSpool(session.id, workspaceId);
}

interface LectureRecorderProps {
  title: string;
  knowledgeBaseId: string;
  workspaceId: string | null;
  recordingContext?: "lecture" | "meeting" | "memo";
  onKnowledgeContent: (content: string) => void;
  onActiveChange?: (active: boolean) => void;
  onTitleChange?: (title: string) => void;
  onStatusChange?: (snapshot: RecorderSnapshot) => void;
  onDraftChange?: (draft: RecordingDraft | null) => void;
}

function formatTime(totalSeconds: number) {
  const hours = Math.floor(totalSeconds / 3_600);
  const minutes = Math.floor(totalSeconds / 60).toString().padStart(2, "0");
  const seconds = (totalSeconds % 60).toString().padStart(2, "0");
  return hours > 0
    ? `${hours.toString().padStart(2, "0")}:${(Math.floor(totalSeconds / 60) % 60).toString().padStart(2, "0")}:${seconds}`
    : `${minutes}:${seconds}`;
}

function knowledgeDocument(
  title: string,
  transcript: string,
  summary: LectureSummary | null,
  seconds: number,
  recording: RecordingAsset | null,
  moments: RecordingMoment[],
) {
  const heading = `# ${title.trim() || "Lecture recording"}`;
  const metadata = `Duration: ${formatTime(seconds)} · Captured: ${new Date().toLocaleString()}${recording ? ` · Local recording: ${recording.id}` : ""}`;
  const momentSection = moments.length ? `\n\n## Marked moments\n\n${moments.map((moment) => `- ${formatTime(moment.seconds)} · ${moment.label}`).join("\n")}` : "";
  if (!summary) return `${heading}\n\n${metadata}${momentSection}\n\n## Transcript\n\n${transcript.trim()}`;
  const section = (label: string, items: string[]) => items.length
    ? `\n\n## ${label}\n\n${items.map((item) => `- ${item}`).join("\n")}`
    : "";
  return `${heading}\n\n${metadata}${momentSection}\n\n## Summary\n\n${summary.overview}${section("Key points", summary.keyPoints)}${section("Actions", summary.actionItems)}${section("Open questions", summary.openQuestions)}${summary.terms.length ? `\n\nTerms: ${summary.terms.join(" · ")}` : ""}\n\n## Full transcript\n\n${transcript.trim()}`;
}

export const LectureRecorder = forwardRef<LectureRecorderHandle, LectureRecorderProps>(function LectureRecorder({ title, knowledgeBaseId, workspaceId, recordingContext = "lecture", onKnowledgeContent, onActiveChange, onTitleChange, onStatusChange, onDraftChange }, ref) {
  const recordingLabel = recordingContext === "lecture" ? "course recording" : recordingContext === "meeting" ? "meeting recording" : "voice memo";
  const requireWorkspaceId = useCallback(() => {
    if (!workspaceId) throw new Error("The local workspace identity is not available yet.");
    return workspaceId;
  }, [workspaceId]);
  const [phase, setPhase] = useState<RecorderPhase>("idle");
  const [seconds, setSeconds] = useState(0);
  const meterRef = useRef<HTMLDivElement>(null);
  const meterRafRef = useRef<number | null>(null);
  const startMeterRef = useRef<(() => void) | null>(null);
  const lastMeterAtRef = useRef(0);
  const setMeterLevel = useCallback((value: number, force = false) => {
    const el = meterRef.current;
    if (!el) return;
    const now = performance.now();
    if (!force && now - lastMeterAtRef.current < 60) return;
    lastMeterAtRef.current = now;
    const clamped = Math.max(0, Math.min(1, value));
    el.style.setProperty("--level", clamped.toFixed(3));
  }, []);
  const [transcript, setTranscript] = useState("");
  const [segments, setSegments] = useState<TranscriptState>(emptyTranscript);
  // What is saved of the transcript changes only when settled text does, not with every
  // rewrite of the grey sentence being heard (several a second).
  const storedSegments = useMemo(
    () => segmentsPayload(segments),
    [segments.sentences, segments.paragraphs, segments.live, segments.windows, segments.gaps, segments.confirmedUntilMs, segments.grouping, segments.heldEndMs],
  );
  const [liveNote, setLiveNote] = useState(false);
  const [finalizing, setFinalizing] = useState(false);
  // The backend has no Analysis model: paragraphs follow the minute checks, and a hint says how to group by topic.
  const [groupHint, setGroupHint] = useState(false);
  const [summary, setSummary] = useState<LectureSummary | null>(null);
  const [summarizing, setSummarizing] = useState(false);
  const [provider, setProvider] = useState<"checking" | "available" | "connecting" | "live" | "local-only">("checking");
  const [transcriptionLabel, setTranscriptionLabel] = useState("Live transcript");
  const [notice, setNotice] = useState<string | null>(null);
  const [microphoneIssue, setMicrophoneIssue] = useState<MicrophoneIssue | null>(null);
  const [audioUrl, setAudioUrl] = useState<string | null>(null);
  const [audioType, setAudioType] = useState("audio/webm");
  const [savedRecording, setSavedRecording] = useState<RecordingAsset | null>(null);
  const [moments, setMoments] = useState<RecordingMoment[]>([]);
  const [importedAudio, setImportedAudio] = useState<ImportedAudioDraft | null>(null);
  const [persistence, setPersistence] = useState<"idle" | "saving" | "saved" | "recovering">("idle");
  const phaseRef = useRef<RecorderPhase>("idle");
  const streamRef = useRef<MediaStream | null>(null);
  const microphoneRequestRef = useRef<AbortController | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const audioContextRef = useRef<AudioContext | null>(null);
  const processorRef = useRef<ScriptProcessorNode | null>(null);
  const socketRef = useRef<WebSocket | null>(null);
  const recordingSessionRef = useRef<RecordingSession | null>(null);
  const uploadChainRef = useRef<Promise<void>>(Promise.resolve());
  const checkpointChainRef = useRef<Promise<void>>(Promise.resolve());
  const checkpointRevisionRef = useRef(0);
  const checkpointSnapshotRef = useRef<Omit<RecordingCheckpointInput, "expectedRevision">>({
    transcript: "",
    durationSeconds: 0,
    moments: [],
    recordingContext,
    knowledgeBaseId: knowledgeBaseId || null,
  });
  const nextChunkSequenceRef = useRef(0);
  const nextSpoolSequenceRef = useRef(0);
  const persistenceInterruptedRef = useRef(false);
  const spoolFailureRef = useRef<Error | null>(null);
  const pendingPcmRef = useRef<PendingAudio[]>([]);
  const sentPcmRef = useRef<PendingAudio[]>([]);
  const segmentsRef = useRef<TranscriptState>(emptyTranscript());
  const audioRef = useRef<HTMLAudioElement | null>(null);
  // Count emitted PCM samples for the live clock, with pauses excluded.
  const capturedPcmSamplesRef = useRef(0);
  // Source samples captured since the recording began: the 16 kHz length of each block follows
  // from it, so the bytes sent always add up to the recording clock (no drift from rounding).
  const capturedSamplesRef = useRef(0);
  const clockBaseMsRef = useRef(0);
  // The minute check: whether the backend can listen again (per socket), the one running loop,
  // whether Pause/Stop are taking everything that is left, and whether the user skipped it.
  const checkAgainRef = useRef(false);
  const checkLoopRef = useRef<Promise<void> | null>(null);
  const closingRef = useRef(false);
  const pauseGenRef = useRef(0);
  const skipRef = useRef(false);
  const transcriptWorkRef = useRef(new AbortController());
  const groupLoopRef = useRef<Promise<void> | null>(null);
  const titleRef = useRef(title);
  titleRef.current = title;
  const flushWaitersRef = useRef<{ expectedMs: number; done: () => void }[]>([]);
  const reconnectTimerRef = useRef<number | null>(null);
  const reconnectAttemptsRef = useRef(0);
  const transcriptionEnabledRef = useRef(true);
  const timerRef = useRef<number | null>(null);
  const transcriptRef = useRef<HTMLTextAreaElement | null>(null);
  const importedAudioRef = useRef<ImportedAudioDraft | null>(null);

  const updatePhase = (next: RecorderPhase) => {
    phaseRef.current = next;
    setPhase(next);
  };

  const queueCheckpoint = useCallback((sessionOverride?: RecordingSession | null) => {
    const persist = async () => {
      const session = sessionOverride ?? recordingSessionRef.current;
      if (!session) return;
      const payload: RecordingCheckpointInput = {
        ...checkpointSnapshotRef.current,
        expectedRevision: checkpointRevisionRef.current,
      };
      try {
        const checkpointed = await knowledgeApi.checkpointRecordingSession(
          session.id,
          payload,
          requireWorkspaceId(),
        );
        if (recordingSessionRef.current?.id !== session.id) return;
        checkpointRevisionRef.current = checkpointed.checkpointRevision;
        recordingSessionRef.current = checkpointed;
        setSavedRecording((current) => (
          current?.id === checkpointed.id && current.sizeBytes > checkpointed.sizeBytes
            ? { ...checkpointed, sizeBytes: current.sizeBytes }
            : checkpointed
        ));
      } catch {
        if (recordingSessionRef.current?.id !== session.id) return;
        try {
          const recovered = await knowledgeApi.recordingMetadata(session.id, requireWorkspaceId());
          if (recordingSessionRef.current?.id !== session.id) return;
          checkpointRevisionRef.current = recovered.checkpointRevision;
          recordingSessionRef.current = recovered;
          nextChunkSequenceRef.current = Math.max(
            nextChunkSequenceRef.current,
            recovered.nextExpectedSequence,
          );
        } catch {
          // The local draft remains the fallback; the next interval retries.
        }
        if (phaseRef.current === "recording" || phaseRef.current === "paused") {
          setNotice("Transcript checkpoint was interrupted. Audio and the local draft remain safe; Gunther will retry.");
        }
      }
    };
    const queued = checkpointChainRef.current.then(persist, persist);
    checkpointChainRef.current = queued;
    return queued;
  }, [requireWorkspaceId]);

  const flushRecordingSpool = useCallback(async (
    sessionOverride: RecordingSession,
  ): Promise<RecordingSession> => {
    await assertRecordingSpoolAvailable();
    const boundWorkspaceId = requireWorkspaceId();
    let latest = await knowledgeApi.recordingMetadata(sessionOverride.id, boundWorkspaceId);
    const importManifest = importedAudioRef.current;
    let chunks = await readBoundSpool(
      latest, boundWorkspaceId, importManifest ? undefined : latest.nextExpectedSequence,
    );

    if (latest.status === "failed") {
      throw new Error("The saved recording session is marked as failed.");
    }
    if (importManifest) {
      const acknowledged = latest.nextExpectedSequence;
      chunks = chunks.filter((chunk) => chunk.sequence >= acknowledged);
      if (!importedAudioSpoolIsComplete(importManifest, chunks, latest)) {
        throw new Error("The saved audio does not match a complete import manifest.");
      }
      await deleteAcknowledgedRecordingSpool(latest.id, acknowledged, boundWorkspaceId);
    } else if (chunks.some((chunk) => chunk.source === "import")) {
      throw new Error("The saved audio does not match a complete import manifest.");
    }
    if (latest.status === "completed") {
      if (chunks.length) {
        throw new Error("The recording was completed before all durable chunks were accepted.");
      }
      recordingSessionRef.current = latest;
      checkpointRevisionRef.current = latest.checkpointRevision;
      nextChunkSequenceRef.current = latest.nextExpectedSequence;
      nextSpoolSequenceRef.current = Math.max(
        nextSpoolSequenceRef.current,
        latest.nextExpectedSequence,
      );
      setSavedRecording(latest);
      return latest;
    }

    let expectedSequence = latest.nextExpectedSequence;
    for (const chunk of chunks) {
      if (chunk.sequence < expectedSequence) {
        await deleteRecordingSpoolChunk(latest.id, chunk.sequence);
        continue;
      }
      if (chunk.sequence > expectedSequence) {
        throw new Error(
          `Durable recording chunk ${expectedSequence} is missing; later chunks were preserved.`,
        );
      }
      latest = await knowledgeApi.appendRecordingChunk(
        latest.id,
        chunk.blob,
        chunk.sequence,
        boundWorkspaceId,
        chunk.checksum,
      );
      if (latest.nextExpectedSequence <= chunk.sequence) {
        throw new Error(`The server did not acknowledge recording chunk ${chunk.sequence}.`);
      }
      await deleteRecordingSpoolChunk(latest.id, chunk.sequence);
      expectedSequence = latest.nextExpectedSequence;
    }

    // A response can be lost after the server commits. Reconcile once more so
    // only server-acknowledged entries are removed from IndexedDB.
    await deleteAcknowledgedRecordingSpool(
      latest.id,
      latest.nextExpectedSequence,
      boundWorkspaceId,
    );
    chunks = await listRecordingSpool(latest.id, boundWorkspaceId);
    if (chunks.length && chunks[0]!.sequence > latest.nextExpectedSequence) {
      throw new Error(
        `Durable recording chunk ${latest.nextExpectedSequence} is missing; later chunks were preserved.`,
      );
    }
    recordingSessionRef.current = latest;
    checkpointRevisionRef.current = latest.checkpointRevision;
    nextChunkSequenceRef.current = latest.nextExpectedSequence;
    nextSpoolSequenceRef.current = Math.max(
      nextSpoolSequenceRef.current,
      latest.nextExpectedSequence,
      ...chunks.map((chunk) => chunk.sequence + 1),
    );
    setSavedRecording(latest);
    return latest;
  }, [requireWorkspaceId]);

  useEffect(() => {
    checkpointSnapshotRef.current = {
      ...checkpointSnapshotRef.current,
      transcript,
      durationSeconds: seconds,
      moments,
      recordingContext,
      knowledgeBaseId: knowledgeBaseId || null,
    };
  }, [knowledgeBaseId, moments, recordingContext, seconds, transcript]);

  /** Replace the transcript; `transcript` (checkpoint, draft, saved note) is its rendered text. */
  const commitTranscript = useCallback((next: TranscriptState) => {
    const previous = segmentsRef.current;
    segmentsRef.current = next;
    const sameText = previous.sentences === next.sentences
      && previous.paragraphs === next.paragraphs
      && previous.live === next.live
      && previous.gaps === next.gaps;
    const text = sameText ? checkpointSnapshotRef.current.transcript : renderTranscript(next);
    checkpointSnapshotRef.current = {
      ...checkpointSnapshotRef.current,
      transcript: text,
      transcriptSegments: segmentsPayload(next) as unknown as Record<string, unknown> | null,
    };
    setSegments(next);
    setTranscript(text);
  }, []);

  const currentClockMs = () => clockBaseMsRef.current + Math.floor(capturedPcmSamplesRef.current * 1_000 / LIVE_RATE);

  // Timer callbacks can be throttled while the window is hidden. Sample time is
  // also the transcript clock, so delayed UI ticks must read it rather than count ticks.
  const syncRecordingTime = () => {
    const durationSeconds = Math.floor(currentClockMs() / 1_000);
    checkpointSnapshotRef.current = { ...checkpointSnapshotRef.current, durationSeconds };
    setSeconds(durationSeconds);
    return durationSeconds;
  };

  /** Everything heard so far is final: confirm the live sentences (Pause, Stop, a closed socket). */
  const closeOutTranscript = () => {
    const before = segmentsRef.current;
    const next = confirmLive(before, { closing: true });
    commitTranscript(next);
    if (next.sentences.length > before.sentences.length) void pumpGrouping();
  };

  /** Listen again to a stretch of the recording; the outcome is the answer, or why there is none. */
  const relistenWindow = async (range: { startMs: number; endMs: number }, pass: "minute" | "retry", signal: AbortSignal): Promise<WindowOutcome> => {
    const id = recordingSessionRef.current?.id;
    if (!id) return { error: "The recording has no saved audio to listen to again." };
    const terms = titleRef.current.trim() ? [titleRef.current.trim()] : [];
    try {
      const answer = await knowledgeApi.relistenRecording(id, {
        startMs: range.startMs,
        endMs: range.endMs,
        pass,
        context: { terms, before: "", after: "" },
      }, signal);
      return { text: answer.text, sentences: answer.sentences, model: answer.model };
    } catch (reason) {
      return { error: reason instanceof Error ? reason.message : "The check could not be completed." };
    }
  };

  /**
   * Run the minute check: one window at a time, each starting where the last result ended. It
   * goes on while there is a window to take (everything that is left once Pause or Stop has set
   * `closingRef`). A result that comes back after Pause or Stop is still applied; after Skip it
   * is dropped, the text having been confirmed as it was.
   */
  const pumpChecks = (): Promise<void> => {
    const signal = transcriptWorkRef.current.signal;
    return runOnce(checkLoopRef, async () => {
      try {
        for (let guard = 0; guard < 1_000; guard += 1) {
          if (!checkAgainRef.current || skipRef.current || signal.aborted) break;
          const closing = closingRef.current;
          const window = nextWindow(segmentsRef.current, undefined, { closing });
          if (!window) break;
          commitTranscript(beginCheck(segmentsRef.current, window));
          const outcome = await relistenWindow(window, "minute", signal);
          if (skipRef.current || signal.aborted) break;
          const before = segmentsRef.current;
          const next = applyWindowResult(before, window, outcome, { closing, now: new Date().toISOString() });
          commitTranscript(next);
          if (next.sentences.length > before.sentences.length) void pumpGrouping();
          if (next.confirmedUntilMs <= before.confirmedUntilMs && next.heldEndMs === before.heldEndMs) break;
        }
      } finally {
        if (!signal.aborted && segmentsRef.current.checking) commitTranscript({ ...segmentsRef.current, checking: null });
      }
    });
  };

  /** Ask the Analysis model where paragraphs start among these sentences. */
  const askParagraphs = async (sentences: string[], before: string, pass: "live", signal: AbortSignal): Promise<GroupingOutcome> => {
    const id = recordingSessionRef.current?.id;
    if (!id) return { error: "The recording is not saved yet." };
    try {
      const answer = await knowledgeApi.groupParagraphs(id, { sentences, before, pass }, signal);
      return { starts: answer.starts };
    } catch (reason) {
      return { error: reason instanceof Error ? reason.message : "The paragraphs could not be grouped." };
    }
  };

  /**
   * Group the newest sentences into paragraphs by topic: one request at a time, each applied to
   * the sentences it carried. If more were confirmed while it ran, it runs again. A failure stops
   * the loop with the note and its Retry; the next confirmation sends the same sentences again.
   */
  const pumpGrouping = (): Promise<void> => {
    const signal = transcriptWorkRef.current.signal;
    return runOnce(groupLoopRef, async () => {
      for (let guard = 0; guard < 1_000; guard += 1) {
        if (skipRef.current || signal.aborted) break;
        const request = groupingRequest(segmentsRef.current);
        if (!request) {
          // Nothing is left to group: an old failure has nothing to retry.
          if (segmentsRef.current.grouping.state === "failed") commitTranscript({ ...segmentsRef.current, grouping: { state: "idle" } });
          break;
        }
        commitTranscript(beginGrouping(segmentsRef.current));
        const outcome = await askParagraphs(request.sentences, request.before, "live", signal);
        if (signal.aborted) return;
        if (skipRef.current) {
          commitTranscript({ ...segmentsRef.current, grouping: { state: "idle" } });
          break;
        }
        commitTranscript(applyGrouping(segmentsRef.current, request, outcome));
        if ("error" in outcome) break;
        const open = segmentsRef.current.paragraphs.at(-1);
        if (!open || open.frozen || open.sentenceIds.at(-1) === request.sentenceIds.at(-1)) break;
      }
    });
  };

  /** After a grouping failed: send the same sentences again. */
  const retryGrouping = () => {
    void pumpGrouping();
  };

  /** Pause and Stop: listen to what is left, then confirm anything still live as it is. */
  const settleTranscript = async () => {
    if (checkAgainRef.current && !skipRef.current) {
      closingRef.current = true;
      await pumpChecks();
    }
  };

  const retryCheck = async (windowId: string) => {
    const signal = transcriptWorkRef.current.signal;
    if (signal.aborted) return;
    const range = retryRange(segmentsRef.current, windowId);
    if (!range) return;
    commitTranscript(beginRetry(segmentsRef.current, windowId));
    const outcome = await relistenWindow(range, "retry", signal);
    if (signal.aborted) return;
    commitTranscript(applyRetry(segmentsRef.current, windowId, outcome, { now: new Date().toISOString() }));
  };

  /** Skip: the live text is confirmed as it is, now. */
  const skipChecks = () => {
    skipRef.current = true;
    transcriptWorkRef.current.abort();
    // Pasted or typed text lives outside the sentence state and must stay intact.
    if (hasTranscriptContent(segmentsRef.current)) {
      commitTranscript(storableTranscript(confirmLive(segmentsRef.current, { closing: true })));
    }
    setFinalizing(false);
    socketRef.current?.close();
    socketRef.current = null;
    releaseFlushWaiters();
  };

  const releaseFlushWaiters = (untilMs = Number.POSITIVE_INFINITY) => {
    if (!Number.isFinite(untilMs)) {
      const ready = flushWaitersRef.current.splice(0);
      ready.forEach((waiter) => waiter.done());
      return;
    }
    // Match each transcript.flushed in strict FIFO order to the oldest waiter with a tight
    // rounding tolerance so a delayed Pause ack can never satisfy a later Stop commit.
    const oldest = flushWaitersRef.current[0];
    if (oldest && untilMs >= oldest.expectedMs - 20) {
      flushWaitersRef.current.shift();
      oldest.done();
    }
  };

  /** Ask the backend to finish the sentence being heard, and wait (a while) for its answer. */
  const commitAndWait = (socket: WebSocket) => new Promise<void>((resolve) => {
    const waiter = { expectedMs: currentClockMs(), done: () => { window.clearTimeout(timer); resolve(); } };
    const timer = window.setTimeout(() => {
      flushWaitersRef.current = flushWaitersRef.current.filter((item) => item !== waiter);
      resolve();
    }, FLUSH_WAIT_MS);
    flushWaitersRef.current.push(waiter);
    try {
      commitLiveAudio(socket);
    } catch {
      window.clearTimeout(timer);
      flushWaitersRef.current = flushWaitersRef.current.filter((item) => item !== waiter);
      resolve();
    }
  });

  const closeAudioPipeline = useCallback(() => {
    microphoneRequestRef.current?.abort();
    microphoneRequestRef.current = null;
    if (meterRafRef.current !== null) {
      window.cancelAnimationFrame(meterRafRef.current);
      meterRafRef.current = null;
    }
    startMeterRef.current = null;
    setMeterLevel(0, true);
    if (timerRef.current) window.clearInterval(timerRef.current);
    timerRef.current = null;
    processorRef.current?.disconnect();
    processorRef.current = null;
    void audioContextRef.current?.close().catch(() => undefined);
    audioContextRef.current = null;
    if (streamRef.current) stopMediaStream(streamRef.current);
    streamRef.current = null;
  }, [setMeterLevel]);

  const stopTranscriptionReconnect = useCallback(() => {
    transcriptionEnabledRef.current = false;
    pendingPcmRef.current = [];
    sentPcmRef.current = [];
    if (reconnectTimerRef.current) window.clearTimeout(reconnectTimerRef.current);
    reconnectTimerRef.current = null;
  }, []);

  const sendAudio = (socket: WebSocket, item: PendingAudio) => {
    appendLiveAudio(socket, item.audio, item.offsetMs);
    const sent = sentPcmRef.current;
    sent.push(item);
    while (sent.length > 1 && item.offsetMs - sent[0]!.offsetMs > SENT_AUDIO_MS) sent.shift();
  };

  const slicePendingAudio = (item: PendingAudio, fromMs: number): PendingAudio | null => {
    if (item.offsetMs >= fromMs) return item;
    if (Math.floor(item.offsetMs + item.ms) <= fromMs) return null;
    try {
      const binary = window.atob(item.audio);
      const totalSamples = Math.floor(binary.length / 2);
      if (totalSamples <= 0) return item;
      const skipSamples = Math.min(
        totalSamples,
        Math.max(0, Math.round(((fromMs - item.offsetMs) * LIVE_RATE) / 1_000)),
      );
      if (skipSamples >= totalSamples) return null;
      if (skipSamples === 0) return item;
      const remaining = binary.slice(skipSamples * 2);
      const remainingSamples = totalSamples - skipSamples;
      return {
        audio: window.btoa(remaining),
        offsetMs: item.offsetMs + Math.round((skipSamples * 1_000) / LIVE_RATE),
        ms: (remainingSamples * 1_000) / LIVE_RATE,
      };
    } catch {
      return item;
    }
  };

  /**
   * The connection dropped: audio sent after the last sentence the backend finished may never
   * have been heard. Put it back in front of the queue; slice straddling frames so the already
   * heard prefix is not replayed.
   */
  const requeueUnheardAudio = () => {
    const state = segmentsRef.current;
    const heardUntil = state.live.reduce((end, sentence) => Math.max(end, sentence.endMs), state.confirmedUntilMs);
    const unheard = sentPcmRef.current
      .map((item) => slicePendingAudio(item, heardUntil))
      .filter((item): item is PendingAudio => item !== null);
    sentPcmRef.current = [];
    if (!unheard.length) return;
    const queued = new Set(pendingPcmRef.current.map((item) => item.offsetMs));
    pendingPcmRef.current = [...unheard.filter((item) => !queued.has(item.offsetMs)), ...pendingPcmRef.current];
    let total = pendingPcmRef.current.reduce((sum, item) => sum + item.ms, 0);
    while (total > PENDING_AUDIO_MS && pendingPcmRef.current.length > 1) total -= pendingPcmRef.current.shift()!.ms;
  };

  const openTranscriptionSocket = (context: string) => {
    const { signal } = transcriptWorkRef.current;
    const isCurrent = () => !signal.aborted && transcriptionEnabledRef.current && !!streamRef.current
      && phaseRef.current !== "stopped" && phaseRef.current !== "error";
    if (!isCurrent()) return;
    setProvider("connecting");
    const reconnect = () => {
      if (!isCurrent()) return;
      reconnectAttemptsRef.current += 1;
      if (reconnectAttemptsRef.current > 8) {
        setProvider("local-only");
        setNotice("Live transcription could not reconnect. The complete audio continues saving locally.");
        return;
      }
      const delay = Math.min(8_000, 750 * 2 ** (reconnectAttemptsRef.current - 1));
      reconnectTimerRef.current = window.setTimeout(() => openTranscriptionSocket(context), delay);
    };
    // The connection starts at the oldest audio still waiting: queued audio keeps its true place.
    void openLiveTranscription([context, "recording", {
      offsetMs: pendingPcmRef.current[0]?.offsetMs ?? currentClockMs(),
      recordingId: recordingSessionRef.current?.id,
    }], isCurrent, (socket) => attachTranscriptionSocket(socket, reconnect)).catch(reconnect);
  };

  const attachTranscriptionSocket = (socket: WebSocket, reconnect: () => void) => {
    socketRef.current = socket;
    // Whether this socket replaces one that dropped (the first connection has nothing to catch up on).
    const reconnecting = reconnectAttemptsRef.current > 0;
    // Audio captured while the socket opened goes first, in order, before anything new.
    const sendQueued = () => {
      let sent = 0;
      try {
        sent = flushAudio(pendingPcmRef.current, (item) => sendAudio(socket, item));
      } catch {
        return;
      }
      if (sent && reconnecting) setNotice("Live transcription reconnected and caught up with buffered audio.");
    };
    socket.onopen = sendQueued;
    socket.onmessage = (message) => {
      if (socketRef.current !== socket) return;
      const event = readLiveTranscriptionEvent(message);
      if (!event) return;
      if (event.type === "service.ready") {
        reconnectAttemptsRef.current = 0;
        setProvider("live");
        setTranscriptionLabel(transcriptionLabelFor(event));
        setLiveNote(event.live === "segments" || event.live === "segments-fixed");
        checkAgainRef.current = event.check_again === true;
        if (typeof event.group_paragraphs === "boolean") {
          const current = segmentsRef.current;
          const open = current.paragraphs.at(-1);
          // Without an Analysis model each window stays one paragraph, as it was.
          commitTranscript(event.group_paragraphs
            ? { ...current, grouping: current.grouping.state === "off" ? { state: "idle" } : current.grouping }
            : {
              ...current,
              grouping: { state: "off" },
              paragraphs: open && !open.frozen ? [...current.paragraphs.slice(0, -1), { ...open, frozen: true }] : current.paragraphs,
            });
          setGroupHint(event.group_paragraphs === false);
        }
        sendQueued();
        if (checkAgainRef.current) void pumpChecks();
        return;
      }
      if (event.type === "service.error") {
        if (event.code === "segment_failed") {
          setNotice(String(event.message ?? "Live transcription missed one short piece; the original audio is still safe."));
          return;
        }
        if (event.code === "not_configured" || event.code === "provider_unavailable") {
          // Trying again will not help: keep recording, and keep the audio locally.
          transcriptionEnabledRef.current = false;
          pendingPcmRef.current = [];
          releaseFlushWaiters();
        }
        setProvider("local-only");
        setNotice(String(event.message ?? "Live transcription is unavailable; audio remains local."));
        return;
      }
      const next = applyLiveEvent(segmentsRef.current, event, { checks: checkAgainRef.current });
      if (next) {
        const before = segmentsRef.current;
        commitTranscript(next);
        // Checks off: live batches are confirmed as they are, and grouped like checked ones.
        if (next.sentences.length > before.sentences.length) void pumpGrouping();
        // A final piece may complete a minute: with the check on, only the check confirms text.
        if (checkAgainRef.current && event.type === "transcript.piece" && event.final === true) void pumpChecks();
        return;
      }
      if (event.type === "transcript.flushed" && typeof event.until_ms === "number") {
        releaseFlushWaiters(event.until_ms);
      }
    };
    socket.onerror = () => {
      if (transcriptionEnabledRef.current) {
        setProvider("connecting");
        setNotice("Live transcript connection was interrupted. Audio is still saving locally while Gunther reconnects.");
      }
    };
    socket.onclose = () => {
      if (socketRef.current !== socket) return;
      socketRef.current = null;
      releaseFlushWaiters();
      if (transcriptionEnabledRef.current) requeueUnheardAudio();
      reconnect();
    };
  };

  const importAudio = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    if (!file.size) {
      setNotice("Choose a non-empty audio file.");
      return;
    }
    if (file.size > IMPORT_MAX_SIZE_BYTES) {
      setNotice("Choose an audio file smaller than 2 GB.");
      return;
    }
    updatePhase("importing");
    setPersistence("saving");
    setMicrophoneIssue(null);
    setNotice("Saving the existing audio locally in reliable chunks…");
    setSummary(null);
    commitTranscript(emptyTranscript());
    setMoments([]);
    setSeconds(0);
    setSavedRecording(null);
    setImportedAudio(null);
    importedAudioRef.current = null;
    recordingSessionRef.current = null;
    checkpointChainRef.current = Promise.resolve();
    checkpointRevisionRef.current = 0;
    checkpointSnapshotRef.current = {
      transcript: "",
      durationSeconds: 0,
      moments: [],
      recordingContext,
      knowledgeBaseId: knowledgeBaseId || null,
    };
    const importedTitle = file.name.replace(/\.[^.]+$/, "") || title.trim() || "Imported recording";
    onTitleChange?.(importedTitle);
    const fileExtension = file.name.split(".").pop()?.toLowerCase() ?? "";
    const typeByExtension: Record<string, string> = { mp3: "audio/mpeg", m4a: "audio/mp4", mp4: "audio/mp4", wav: "audio/wav", flac: "audio/flac", aac: "audio/aac", webm: "audio/webm" };
    const contentType = file.type || typeByExtension[fileExtension] || "audio/webm";
    setAudioType(contentType);
    let recoverableImport: ImportedAudioDraft | null = null;
    try {
      const boundWorkspaceId = requireWorkspaceId();
      await assertRecordingSpoolAvailable();
      await assertImportedAudioStorageAvailable(file.size);

      let importedDuration = 0;
      const previewUrl = URL.createObjectURL(file);
      const probe = document.createElement("audio");
      probe.preload = "metadata";
      probe.src = previewUrl;
      await new Promise<void>((resolve) => {
        let settled = false;
        const finish = () => {
          if (settled) return;
          settled = true;
          if (Number.isFinite(probe.duration)) {
            importedDuration = Math.max(0, Math.round(probe.duration));
            setSeconds(importedDuration);
          }
          resolve();
        };
        probe.onloadedmetadata = finish;
        probe.onerror = finish;
        window.setTimeout(finish, 1_500);
      });
      URL.revokeObjectURL(previewUrl);

      const session = await startRecordingUpload(
        importedTitle,
        contentType,
        boundWorkspaceId,
      );
      recordingSessionRef.current = session;
      checkpointRevisionRef.current = session.checkpointRevision;
      setSavedRecording(session);
      const chunkCount = Math.ceil(file.size / IMPORT_CHUNK_SIZE_BYTES);
      let importState: ImportedAudioDraft = {
        fileName: file.name,
        contentType,
        sizeBytes: file.size,
        chunkSizeBytes: IMPORT_CHUNK_SIZE_BYTES,
        chunkCount,
        stagedChunkCount: 0,
        checksumAlgorithm: "SHA-256",
        phase: "staging",
      };
      const preserveImportState = (
        recording: RecordingAsset,
        nextState: ImportedAudioDraft,
      ) => {
        importState = nextState;
        recoverableImport = nextState;
        importedAudioRef.current = nextState;
        setImportedAudio(nextState);
        const draft: RecordingDraft = {
          formatVersion: 3,
          id: session.id,
          title: importedTitle,
          transcript: "",
          segments: null,
          summary: null,
          seconds: importedDuration,
          recording,
          moments: [],
          recordingContext,
          knowledgeBaseId,
          workspaceId: boundWorkspaceId,
          importedAudio: nextState,
          updatedAt: new Date().toISOString(),
        };
        preserveRecordingDraft(draft);
        onDraftChange?.(draft);
      };
      // Commit discoverability before the first upload. If the process exits or
      // a completion response is lost, reopening the exact workspace can find
      // the server ledger and the app-owned IndexedDB copy.
      preserveImportState(session, importState);
      for (let sequence = 0; sequence < chunkCount; sequence += 1) {
        const offset = sequence * IMPORT_CHUNK_SIZE_BYTES;
        const chunk = file.slice(
          offset,
          Math.min(file.size, offset + IMPORT_CHUNK_SIZE_BYTES),
          contentType,
        );
        await spoolRecordingChunk(
          session.id,
          sequence,
          chunk,
          boundWorkspaceId,
          "import",
        );
        preserveImportState(session, {
          ...importState,
          stagedChunkCount: sequence + 1,
        });
        setNotice(`Making a durable local copy… ${sequence + 1} of ${chunkCount} chunks`);
      }

      const stagedChunks = await listRecordingSpool(session.id, boundWorkspaceId);
      if (!importedAudioSpoolIsComplete(importState, stagedChunks)) {
        throw new Error("The durable audio copy did not match its import manifest.");
      }
      preserveImportState(session, { ...importState, phase: "ready" });
      setNotice("Durable local copy ready. Uploading from the confirmed server offset…");
      preserveImportState(session, { ...importState, phase: "uploading" });

      let latest = await flushRecordingSpool(session);
      if (
        latest.nextExpectedSequence !== importState.chunkCount
        || latest.sizeBytes !== importState.sizeBytes
      ) {
        throw new Error("The server ledger does not match the complete durable audio copy.");
      }
      await queueCheckpoint(latest);
      latest = recordingSessionRef.current?.id === latest.id
        ? recordingSessionRef.current
        : latest;
      const asset = latest.status === "completed"
        ? latest
        : await knowledgeApi.completeRecordingSession(session.id, boundWorkspaceId);
      recordingSessionRef.current = asset;
      checkpointRevisionRef.current = asset.checkpointRevision;
      nextChunkSequenceRef.current = asset.nextExpectedSequence;
      nextSpoolSequenceRef.current = asset.nextExpectedSequence;
      preserveImportState(asset, { ...importState, phase: "complete" });
      checkpointSnapshotRef.current = {
        transcript: "",
        durationSeconds: importedDuration,
        moments: [],
        recordingContext,
        knowledgeBaseId: knowledgeBaseId || null,
      };
      await queueCheckpoint(asset);
      setSavedRecording(asset);
      setAudioUrl(recordingAssetUrl(asset.id));
      setPersistence("saved");
      setProvider("local-only");
      setNotice("Existing audio imported. Add or paste a transcript here, then summarize it or save the recording as a source.");
      updatePhase("stopped");
    } catch (reason) {
      setPersistence("recovering");
      const failedImport = recoverableImport as ImportedAudioDraft | null;
      const canResumeWithoutFile = Boolean(failedImport && failedImport.phase !== "staging");
      updatePhase(canResumeWithoutFile ? "stopped" : "error");
      const detail = reason instanceof Error ? reason.message : "Unknown error";
      setNotice(failedImport?.phase === "staging"
        ? `The initial durable copy was interrupted: ${detail} Choose the original file again to restart the copy; already copied chunks were left untouched for diagnosis.`
        : canResumeWithoutFile
          ? `The audio import could not finish: ${detail} Its complete durable copy remains bound to this workspace and can resume without selecting the file again.`
          : `The audio import could not start: ${detail} No upload began; choose the file again after resolving the problem.`);
    }
  };

  const start = async () => {
    const resumableSession = recordingSessionRef.current?.recovery.canResume
      ? recordingSessionRef.current
      : null;
    if (resumableSession && importedAudioRef.current) {
      setPersistence("recovering");
      setNotice("This session is a durable file import. Resume its upload instead of appending microphone audio.");
      updatePhase("stopped");
      return;
    }
    microphoneRequestRef.current?.abort();
    microphoneRequestRef.current = null;
    let failureStage: "spool" | "session" | "microphone" | "draft" | "recorder" = "spool";
    updatePhase("requesting");
    setMicrophoneIssue(null);
    setNotice(null);
    setSummary(null);
    if (!resumableSession) {
      setSavedRecording(null);
      setImportedAudio(null);
      importedAudioRef.current = null;
      setMoments([]);
      setSeconds(0);
      checkpointSnapshotRef.current = {
        transcript: "",
        transcriptSegments: null,
        durationSeconds: 0,
        moments: [],
        recordingContext,
        knowledgeBaseId: knowledgeBaseId || null,
      };
      commitTranscript(emptyTranscript());
    }
    // A resumed recording continues the clock where its saved audio ends.
    clockBaseMsRef.current = resumableSession
      ? Math.max(seconds, resumableSession.durationSeconds) * 1_000
      : 0;
    capturedPcmSamplesRef.current = 0;
    capturedSamplesRef.current = 0;
    transcriptWorkRef.current.abort();
    transcriptWorkRef.current = new AbortController();
    checkLoopRef.current = null;
    groupLoopRef.current = null;
    skipRef.current = false;
    closingRef.current = false;
    pauseGenRef.current += 1;
    checkAgainRef.current = false;
    setGroupHint(false);
    sentPcmRef.current = [];
    flushWaitersRef.current = [];
    setLiveNote(false);
    setFinalizing(false);
    commitTranscript({
      ...segmentsRef.current,
      draft: null,
      confirmedUntilMs: Math.max(segmentsRef.current.confirmedUntilMs, clockBaseMsRef.current),
    });
    setPersistence("idle");
    recordingSessionRef.current = resumableSession;
    uploadChainRef.current = Promise.resolve();
    checkpointChainRef.current = Promise.resolve();
    checkpointRevisionRef.current = resumableSession?.checkpointRevision ?? 0;
    nextChunkSequenceRef.current = resumableSession?.nextExpectedSequence ?? 0;
    nextSpoolSequenceRef.current = resumableSession?.nextExpectedSequence ?? 0;
    persistenceInterruptedRef.current = false;
    spoolFailureRef.current = null;
    pendingPcmRef.current = [];
    reconnectAttemptsRef.current = 0;
    transcriptionEnabledRef.current = true;
    if (audioUrl?.startsWith("blob:")) URL.revokeObjectURL(audioUrl);
    setAudioUrl(null);
    try {
      await assertRecordingSpoolAvailable();

      let session = resumableSession;
      if (session) {
        failureStage = "session";
        session = await flushRecordingSpool(session);
        if (!session.recovery.canResume) {
          throw new Error("This recording is already complete and cannot accept more audio.");
        }
      }

      failureStage = "microphone";
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new DOMException("Microphone capture is unavailable in this environment.", "NotSupportedError");
      }
      const microphoneRequest = new AbortController();
      microphoneRequestRef.current = microphoneRequest;
      let stream: MediaStream;
      try {
        stream = await requestMicrophoneStream(
          navigator.mediaDevices,
          { audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } },
          { signal: microphoneRequest.signal },
        );
      } finally {
        if (microphoneRequestRef.current === microphoneRequest) {
          microphoneRequestRef.current = null;
        }
      }
      streamRef.current = stream;
      failureStage = "recorder";
      const preferredTypes = ["audio/webm;codecs=opus", "audio/mp4", "audio/webm"];
      const selectedType = session?.contentType
        ?? preferredTypes.find((value) => MediaRecorder.isTypeSupported(value));
      if (session && selectedType && !MediaRecorder.isTypeSupported(selectedType)) {
        throw new Error(
          `This device cannot continue the saved ${selectedType} recording. Finish its saved portion instead.`,
        );
      }
      const activeAudioType = selectedType || "audio/webm";

      if (!session) {
        failureStage = "session";
        session = await startRecordingUpload(
          title.trim() || `${recordingLabel[0]?.toUpperCase()}${recordingLabel.slice(1)}`,
          activeAudioType,
          requireWorkspaceId(),
        );
      }
      recordingSessionRef.current = session;
      checkpointRevisionRef.current = session.checkpointRevision;
      nextChunkSequenceRef.current = session.nextExpectedSequence;
      nextSpoolSequenceRef.current = session.nextExpectedSequence;
      setSavedRecording(session);
      setAudioType(session.contentType);

      // The smallest recovery record is committed before MediaRecorder starts.
      // It lets a restart discover both the server session and any IndexedDB chunks.
      failureStage = "draft";
      const minimalDraft: RecordingDraft = {
        formatVersion: 3,
        id: session.id,
        title: title.trim() || recordingLabel,
        transcript: checkpointSnapshotRef.current.transcript,
        segments: segmentsPayload(segmentsRef.current),
        summary: null,
        seconds: checkpointSnapshotRef.current.durationSeconds,
        recording: session,
        moments: checkpointSnapshotRef.current.moments,
        recordingContext,
        knowledgeBaseId,
        workspaceId: requireWorkspaceId(),
        importedAudio: null,
        updatedAt: new Date().toISOString(),
      };
      preserveRecordingDraft(minimalDraft);
      onDraftChange?.(minimalDraft);

      failureStage = "recorder";
      const recorder = new MediaRecorder(
        stream,
        selectedType ? { mimeType: selectedType } : undefined,
      );
      recorder.ondataavailable = (event) => {
        if (!event.data.size) return;
        const chunk = event.data;
        const activeSession = recordingSessionRef.current;
        if (!activeSession) {
          spoolFailureRef.current = new Error("The recording session disappeared.");
          return;
        }
        const sequence = nextSpoolSequenceRef.current;
        nextSpoolSequenceRef.current += 1;
        uploadChainRef.current = uploadChainRef.current
          .catch(() => undefined)
          .then(async () => {
            await spoolRecordingChunk(
              activeSession.id,
              sequence,
              chunk,
              requireWorkspaceId(),
              "live",
            );
            try {
              const flushed = await flushRecordingSpool(activeSession);
              persistenceInterruptedRef.current = false;
              recordingSessionRef.current = flushed;
              setPersistence("saving");
            } catch {
              // Network/server failures do not stop capture: the chunk and all
              // following chunks remain ordered in IndexedDB for a later retry.
              persistenceInterruptedRef.current = true;
              setPersistence("recovering");
              setNotice(
                "The service is offline. Audio continues into Gunther's durable device spool and will retry in order.",
              );
            }
          })
          .catch((reason: unknown) => {
            const error = reason instanceof Error
              ? reason
              : new Error("The durable recording spool failed.");
            spoolFailureRef.current = error;
            setPersistence("recovering");
            setNotice(
              `Recording stopped because durable device storage failed: ${error.message}`,
            );
            if (recorder.state !== "inactive") recorder.stop();
            closeAudioPipeline();
            updatePhase("error");
          });
      };
      recorder.onstop = async () => {
        syncRecordingTime();
        setPersistence("saving");
        await uploadChainRef.current;
        const stoppedSession = recordingSessionRef.current;
        if (!stoppedSession) return;
        if (spoolFailureRef.current) {
          setPersistence("recovering");
          return;
        }
        try {
          let flushed = await flushRecordingSpool(stoppedSession);
          await queueCheckpoint(flushed);
          flushed = await flushRecordingSpool(flushed);
          const asset = await knowledgeApi.completeRecordingSession(flushed.id, requireWorkspaceId());
          recordingSessionRef.current = asset;
          checkpointRevisionRef.current = asset.checkpointRevision;
          setSavedRecording(asset);
          setAudioUrl(recordingAssetUrl(asset.id));
          setPersistence("saved");
          setNotice((current) => current?.includes("offline")
            ? "The connection recovered and every durable chunk is now saved."
            : current);
        } catch (reason) {
          setPersistence("recovering");
          setNotice(reason instanceof Error
            ? `Audio remains in the durable device spool and could not finish yet: ${reason.message}`
            : "Audio remains in the durable device spool and could not finish yet.");
        }
      };
      recorderRef.current = recorder;

      openTranscriptionSocket(title || recordingLabel);

      const audioContext = new AudioContext();
      audioContextRef.current = audioContext;
      const source = audioContext.createMediaStreamSource(stream);
      const analyser = audioContext.createAnalyser();
      analyser.fftSize = 512;
      const processor = audioContext.createScriptProcessor(4_096, 1, 1);
      processorRef.current = processor;
      source.connect(analyser);
      source.connect(processor);
      processor.connect(audioContext.destination);
      const samples = new Uint8Array(analyser.frequencyBinCount);
      const startMeter = () => {
        if (meterRafRef.current !== null) window.cancelAnimationFrame(meterRafRef.current);
        const meter = () => {
          if (!streamRef.current || phaseRef.current !== "recording") {
            meterRafRef.current = null;
            return;
          }
          analyser.getByteTimeDomainData(samples);
          let energy = 0;
          samples.forEach((sample) => { energy += ((sample - 128) / 128) ** 2; });
          setMeterLevel(Math.sqrt(energy / samples.length) * 3.4);
          meterRafRef.current = window.requestAnimationFrame(meter);
        };
        meterRafRef.current = window.requestAnimationFrame(meter);
      };
      startMeterRef.current = startMeter;
      processor.onaudioprocess = (event) => {
        if (phaseRef.current !== "recording") return;
        const channel = event.inputBuffer.getChannelData(0);
        // Where this audio sits on the recording clock, whether or not it can be sent now.
        const offsetMs = currentClockMs();
        const startSample = capturedSamplesRef.current;
        const length = pcm16Length(channel.length, audioContext.sampleRate, LIVE_RATE, startSample);
        capturedSamplesRef.current += channel.length;
        capturedPcmSamplesRef.current += length;
        if (!transcriptionEnabledRef.current) return;
        const item: PendingAudio = {
          audio: encodePcm16(channel, audioContext.sampleRate, LIVE_RATE, startSample),
          offsetMs,
          ms: (length * 1_000) / LIVE_RATE,
        };
        // Out at once only when nothing older is waiting, so audio always goes in order; else it
        // waits (up to a minute, each piece with its own place on the clock).
        const queue = pendingPcmRef.current;
        if (offerAudio(queue, item, socketRef.current?.readyState === WebSocket.OPEN, (piece) => sendAudio(socketRef.current!, piece))) return;
        let queued = queue.reduce((total, piece) => total + piece.ms, 0);
        while (queued > PENDING_AUDIO_MS && queue.length > 1) queued -= queue.shift()!.ms;
      };
      recorder.start(10_000);
      setPersistence("saving");
      if (resumableSession) {
        setNotice("Recovered and flushed the saved recording before continuing.");
      }
      updatePhase("recording");
      startMeter();
      timerRef.current = window.setInterval(() => {
        if (phaseRef.current === "recording") syncRecordingTime();
      }, 1_000);
    } catch (reason) {
      const reasonName = reason && typeof reason === "object" && "name" in reason
        ? String(reason.name)
        : "";
      if (reasonName === "AbortError") return;
      closeAudioPipeline();
      updatePhase("error");
      const detail = reason instanceof Error ? reason.message : "Unknown error";
      if (failureStage === "microphone") {
        const failure = microphoneFailure(reason);
        setMicrophoneIssue(failure.issue);
        setNotice(failure.notice);
        return;
      }
      setMicrophoneIssue(null);
      setNotice(
        failureStage === "spool"
            ? `Recording did not start because durable device storage is unavailable: ${detail}`
            : failureStage === "session"
              ? `Recording did not start because Gunther's knowledge service is unavailable: ${detail}`
              : failureStage === "draft"
                ? `Recording did not start because its recovery draft could not be saved: ${detail}`
                : `Gunther could not start durable recording: ${detail}`,
      );
    }
  };

  const pause = () => {
    syncRecordingTime();
    const signal = transcriptWorkRef.current.signal;
    const gen = pauseGenRef.current;
    const socket = socketRef.current;
    // The sentence being said is finished; once the backend says so, everything is confirmed.
    const heard = socket?.readyState === WebSocket.OPEN && transcriptionEnabledRef.current
      ? commitAndWait(socket)
      : Promise.resolve();
    if (recorderRef.current?.state === "recording") recorderRef.current.requestData();
    recorderRef.current?.pause();
    void audioContextRef.current?.suspend();
    if (meterRafRef.current !== null) {
      window.cancelAnimationFrame(meterRafRef.current);
      meterRafRef.current = null;
    }
    setMeterLevel(0, true);
    updatePhase("paused");
    void queueCheckpoint();
    void heard.then(async () => {
      if (signal.aborted || pauseGenRef.current !== gen || phaseRef.current !== "paused") return;
      await settleTranscript();
      if (signal.aborted || pauseGenRef.current !== gen || phaseRef.current !== "paused") return;
      closeOutTranscript();
      void queueCheckpoint();
    });
  };

  const resume = () => {
    pauseGenRef.current += 1;
    closingRef.current = false;
    recorderRef.current?.resume();
    void audioContextRef.current?.resume();
    updatePhase("recording");
    startMeterRef.current?.();
  };

  const stop = () => {
    pauseGenRef.current += 1;
    syncRecordingTime();
    const signal = transcriptWorkRef.current.signal;
    const transcriptionSocket = socketRef.current;
    let heard = Promise.resolve();
    if (transcriptionSocket?.readyState === WebSocket.OPEN && transcriptionEnabledRef.current) {
      try {
        flushAudio(pendingPcmRef.current, (item) => sendAudio(transcriptionSocket, item));
        heard = commitAndWait(transcriptionSocket);
      } catch {
        // Socket closed/threw while stopping: never block stopping the recorder or closing audio.
      }
    } else {
      try {
        transcriptionSocket?.close();
      } catch {
        // Ignore close errors on already-failed sockets.
      }
    }
    stopTranscriptionReconnect();
    // Transcript work can continue during review. Only durable audio gates Save;
    // prepareSave freezes whatever text is ready when the user chooses to save.
    setFinalizing(true);
    void heard.then(async () => {
      if (signal.aborted) return;
      try {
        transcriptionSocket?.close();
      } catch {
        // Ignore close errors on already-closed sockets.
      }
      await settleTranscript();
      if (signal.aborted) return;
      closeOutTranscript();
      // Finish the open tail paragraph without reshuffling earlier finished paragraphs from 00:00.
      await pumpGrouping();
      if (!signal.aborted) setFinalizing(false);
    });
    if (recorderRef.current?.state !== "inactive") recorderRef.current?.stop();
    closeAudioPipeline();
    setMeterLevel(0, true);
    updatePhase("stopped");
  };

  const finishRecovered = async () => {
    const session = recordingSessionRef.current;
    if (!session?.recovery.canResume) return;
    setPersistence("saving");
    try {
      let flushed = await flushRecordingSpool(session);
      const importState = importedAudioRef.current;
      if (importState && (
        flushed.nextExpectedSequence !== importState.chunkCount
        || flushed.sizeBytes !== importState.sizeBytes
      )) {
        throw new Error("The server ledger does not match the durable import manifest.");
      }
      await queueCheckpoint(flushed);
      flushed = await flushRecordingSpool(flushed);
      const completed = await knowledgeApi.completeRecordingSession(flushed.id, requireWorkspaceId());
      recordingSessionRef.current = completed;
      checkpointRevisionRef.current = completed.checkpointRevision;
      nextChunkSequenceRef.current = completed.nextExpectedSequence;
      nextSpoolSequenceRef.current = completed.nextExpectedSequence;
      setSavedRecording(completed);
      if (importState) {
        const completedImport: ImportedAudioDraft = {
          ...importState,
          stagedChunkCount: importState.chunkCount,
          phase: "complete",
        };
        importedAudioRef.current = completedImport;
        setImportedAudio(completedImport);
      }
      setAudioUrl(recordingAssetUrl(completed.id));
      setPersistence("saved");
      setNotice("Flushed every durable chunk, then finished the recovered recording.");
    } catch (reason) {
      setPersistence("recovering");
      setNotice(reason instanceof Error
        ? `The recovered recording is still safe but could not be finished: ${reason.message}`
        : "The recovered recording is still safe but could not be finished.");
    }
  };

  const markMoment = () => {
    if (phaseRef.current !== "recording" && phaseRef.current !== "paused") return;
    const nextMoments = [...checkpointSnapshotRef.current.moments, {
      seconds: syncRecordingTime(),
      label: "Important moment",
    }];
    checkpointSnapshotRef.current = {
      ...checkpointSnapshotRef.current,
      moments: nextMoments,
    };
    setMoments(nextMoments);
    void queueCheckpoint();
    setNotice(`Marked ${formatTime(seconds)} for review.`);
  };

  const removeMoment = (index: number) => {
    const nextMoments = moments.filter((_, cursor) => cursor !== index);
    checkpointSnapshotRef.current = {
      ...checkpointSnapshotRef.current,
      moments: nextMoments,
    };
    setMoments(nextMoments);
    void queueCheckpoint();
  };

  /**
   * Put saved text back as paragraphs: the saved sentences if one of them renders to exactly
   * this text, else (an older draft) its "[mm:ss]" lines as locked paragraphs. Text with no
   * times, pasted or typed, stays plain text. Whatever was still live is now final.
   */
  const adoptTranscript = (text: string, candidates: (unknown)[], parseOlderText: boolean) => {
    const saved = candidates.map(decodeTranscriptState).find((candidate) => candidate && renderTranscript(candidate) === text);
    const state = saved ?? (parseOlderText ? transcriptFromText(parseTranscript(text)) : null);
    if (state) {
      commitTranscript(confirmLive({ ...state, draft: null, checking: null }, { closing: true }));
      return;
    }
    commitTranscript(emptyTranscript());
    checkpointSnapshotRef.current = { ...checkpointSnapshotRef.current, transcript: text, transcriptSegments: null };
    setTranscript(text);
  };

  const restore = (draft: RecordingDraft) => {
    const boundWorkspaceId = requireWorkspaceId();
    if (!draft.workspaceId || draft.workspaceId !== boundWorkspaceId) {
      setPersistence("recovering");
      setNotice("This recovery draft is not bound to the currently verified workspace, so Gunther left it untouched.");
      updatePhase("error");
      return;
    }
    stopTranscriptionReconnect();
    transcriptWorkRef.current.abort();
    transcriptWorkRef.current = new AbortController();
    checkLoopRef.current = null;
    groupLoopRef.current = null;
    skipRef.current = false;
    pauseGenRef.current += 1;
    setFinalizing(false);
    socketRef.current?.close();
    socketRef.current = null;
    releaseFlushWaiters();
    closeAudioPipeline();
    onTitleChange?.(draft.title);
    adoptTranscript(draft.transcript, [draft.segments], !draft.importedAudio);
    setSummary(draft.summary);
    setMoments(draft.moments ?? []);
    setSeconds(draft.seconds);
    setSavedRecording(draft.recording);
    const draftImport = draft.importedAudio ?? null;
    importedAudioRef.current = draftImport;
    setImportedAudio(draftImport);
    recordingSessionRef.current = isRecordingSession(draft.recording)
      ? draft.recording
      : null;
    checkpointRevisionRef.current = isRecordingSession(draft.recording)
      ? draft.recording.checkpointRevision
      : 0;
    nextChunkSequenceRef.current = isRecordingSession(draft.recording)
      ? draft.recording.nextExpectedSequence
      : 0;
    nextSpoolSequenceRef.current = isRecordingSession(draft.recording)
      ? draft.recording.nextExpectedSequence
      : 0;
    checkpointSnapshotRef.current = {
      transcript: checkpointSnapshotRef.current.transcript,
      transcriptSegments: checkpointSnapshotRef.current.transcriptSegments ?? null,
      durationSeconds: draft.seconds,
      moments: draft.moments ?? [],
      recordingContext: draft.recordingContext,
      knowledgeBaseId: draft.knowledgeBaseId || null,
    };
    setAudioType(draft.recording.contentType);
    setAudioUrl(recordingAssetUrl(draft.recording.id));
    setPersistence("recovering");
    setMeterLevel(0, true);
    setNotice("Recovering the server checkpoint and saved audio…");
    updatePhase("stopped");
    void (async () => {
      await assertRecordingSpoolAvailable();
      const metadata = await knowledgeApi.recordingMetadata(
        draft.recording.id,
        boundWorkspaceId,
      );
      let restoredImport = draftImport;
      if (restoredImport?.phase === "staging") {
        // A staging marker can lag one synchronous localStorage write behind the
        // final IndexedDB transaction. Promote only an exact, verified manifest.
        const stagedChunks = await readBoundSpool(metadata, boundWorkspaceId);
        if (
          metadata.nextExpectedSequence !== 0
          || metadata.sizeBytes !== 0
          || !importedAudioSpoolIsComplete(restoredImport, stagedChunks)
        ) {
          throw new Error(
            "The initial app-owned copy was interrupted before every chunk was durable. Select the original file again to restart this import.",
          );
        }
        restoredImport = {
          ...restoredImport,
          stagedChunkCount: restoredImport.chunkCount,
          phase: "ready",
        };
      }
      let server = await flushRecordingSpool(metadata);
      const mergedTranscript = mergeTranscript(
        draft.transcript,
        server.transcript,
        draft.updatedAt,
        server.checkpointedAt,
      );
      const mergedMoments = mergeMoments(draft.moments ?? [], server.moments);
      const mergedSeconds = Math.max(draft.seconds, server.durationSeconds);
      const mergedContext = server.checkpointRevision > 0
        ? server.recordingContext
        : draft.recordingContext;
      const mergedKnowledgeBaseId = server.checkpointRevision > 0
        ? server.knowledgeBaseId ?? draft.knowledgeBaseId
        : draft.knowledgeBaseId;
      checkpointSnapshotRef.current = {
        ...checkpointSnapshotRef.current,
        transcript: mergedTranscript,
        durationSeconds: mergedSeconds,
        moments: mergedMoments,
        recordingContext: mergedContext,
        knowledgeBaseId: mergedKnowledgeBaseId || null,
      };
      recordingSessionRef.current = server;
      checkpointRevisionRef.current = server.checkpointRevision;

      if (restoredImport) {
        if (
          server.nextExpectedSequence !== restoredImport.chunkCount
          || server.sizeBytes !== restoredImport.sizeBytes
        ) {
          throw new Error(
            "The verified server offset does not match this workspace's durable import manifest.",
          );
        }
        if (server.status === "failed") {
          throw new Error("The imported recording session is marked as failed.");
        }
        if (server.status !== "completed") {
          await queueCheckpoint(server);
          if (recordingSessionRef.current?.id === server.id) {
            server = recordingSessionRef.current;
          }
          server = await knowledgeApi.completeRecordingSession(server.id, boundWorkspaceId);
        }
        restoredImport = {
          ...restoredImport,
          stagedChunkCount: restoredImport.chunkCount,
          phase: "complete",
        };
        importedAudioRef.current = restoredImport;
        setImportedAudio(restoredImport);
      }
      adoptTranscript(mergedTranscript, [draft.segments, server.transcriptSegments], !restoredImport);
      const mergedDraft: RecordingDraft = {
        ...draft,
        formatVersion: 3,
        transcript: checkpointSnapshotRef.current.transcript,
        segments: segmentsPayload(segmentsRef.current),
        seconds: mergedSeconds,
        moments: mergedMoments,
        recordingContext: mergedContext,
        knowledgeBaseId: mergedKnowledgeBaseId,
        workspaceId: boundWorkspaceId,
        importedAudio: restoredImport,
        recording: server,
        updatedAt: new Date().toISOString(),
      };
      setMoments(mergedMoments);
      setSeconds(mergedSeconds);
      setSavedRecording(server);
      recordingSessionRef.current = server;
      checkpointRevisionRef.current = server.checkpointRevision;
      nextChunkSequenceRef.current = server.nextExpectedSequence;
      nextSpoolSequenceRef.current = server.nextExpectedSequence;
      setAudioType(server.contentType);
      setPersistence(server.status === "completed" ? "saved" : "recovering");
      setNotice(restoredImport
        ? "Recovered the durable imported audio from the verified server offset and finished it without selecting the file again."
        : server.recovery.canResume
          ? "Recovered the latest server checkpoint. Continue recording or finish the saved session."
          : "Recovered the complete recording and merged its latest transcript checkpoint.");
      preserveRecordingDraft(mergedDraft);
      onDraftChange?.(mergedDraft);
      if (!restoredImport && server.status !== "failed") void queueCheckpoint(server);
    })().catch((reason: unknown) => {
      setPersistence("recovering");
      setNotice(reason instanceof Error
        ? `The draft and durable audio chunks remain safe, but recovery is waiting: ${reason.message}`
        : "The draft and durable audio chunks remain safe, but recovery is waiting for the service.");
    });
  };

  useImperativeHandle(ref, () => ({
    start: () => { void start(); },
    pause,
    resume,
    stop,
    markMoment,
    restore,
    prepareSave: () => {
      if (phaseRef.current !== "stopped" || persistence !== "saved") return null;
      skipChecks();
      void queueCheckpoint();
      return knowledgeDocument(title, checkpointSnapshotRef.current.transcript, summary, seconds, savedRecording, moments);
    },
  }));

  const summarize = async () => {
    if (transcript.trim().length < 3) return;
    setSummarizing(true);
    setNotice(null);
    try {
      setSummary(await knowledgeApi.summarizeLecture({
        title: title.trim() || "Lecture recording",
        transcript: transcript.trim(),
        durationSeconds: seconds,
      }));
    } catch (reason) {
      setNotice(reason instanceof Error ? reason.message : "The lecture could not be summarized.");
    } finally {
      setSummarizing(false);
    }
  };

  const active = phase === "recording" || phase === "paused";
  const capturing = phase === "requesting" || phase === "importing" || active || phase === "stopped";
  const canRetryMicrophone = phase === "error" && microphoneIssue !== null;
  const downloadExtension = savedRecording?.fileName.split(".").pop() || (audioType.includes("mp4") ? "m4a" : "webm");
  // Words the way word processors count them: each Chinese or Japanese character is one, the
  // [mm:ss] times are not words.
  const transcriptWords = useMemo(
    () => tokenize(transcript.replace(/\[\d{1,2}:\d{2}(?::\d{2})?\]/g, " ")).length,
    [transcript],
  );
  useEffect(() => {
    onActiveChange?.(capturing);
  }, [capturing, onActiveChange]);
  useEffect(() => {
    onStatusChange?.({ phase, seconds, persistence, transcriptWords, transcriptionLabel, markedMoments: moments.length });
  }, [moments.length, onStatusChange, persistence, phase, seconds, transcriptWords, transcriptionLabel]);
  useEffect(() => {
    if (!active) return undefined;
    void queueCheckpoint();
    const checkpointTimer = window.setInterval(() => {
      if (recorderRef.current?.state === "recording") recorderRef.current.requestData();
      syncRecordingTime();
      void queueCheckpoint();
    }, 5_000);
    return () => window.clearInterval(checkpointTimer);
  }, [active, queueCheckpoint]);
  useEffect(() => {
    if (phase !== "stopped" || !recordingSessionRef.current) return undefined;
    const checkpointTimer = window.setTimeout(() => {
      void queueCheckpoint();
    }, 800);
    return () => window.clearTimeout(checkpointTimer);
  }, [knowledgeBaseId, moments, phase, queueCheckpoint, recordingContext, seconds, storedSegments, transcript]);
  useEffect(() => {
    if (!savedRecording || phase === "idle" || phase === "error" || phase === "requesting" || phase === "importing") {
      onDraftChange?.(null);
      return;
    }
    if (phase === "recording" && seconds % 5 !== 0) return;
    const draft: RecordingDraft = {
      formatVersion: 3,
      id: savedRecording.id,
      title: title.trim() || recordingLabel,
      transcript,
      segments: storedSegments,
      summary,
      seconds,
      recording: savedRecording,
      moments,
      recordingContext,
      knowledgeBaseId,
      workspaceId: requireWorkspaceId(),
      importedAudio,
      updatedAt: new Date().toISOString(),
    };
    preserveRecordingDraft(draft);
    onDraftChange?.(draft);
  }, [importedAudio, knowledgeBaseId, moments, onDraftChange, phase, recordingContext, recordingLabel, requireWorkspaceId, savedRecording, seconds, storedSegments, summary, title, transcript]);
  useEffect(() => {
    // Slow checks and paragraph grouping must not block saving durable audio.
    onKnowledgeContent(phase === "stopped" && persistence === "saved"
      ? knowledgeDocument(title, transcript, summary, seconds, savedRecording, moments)
      : "");
  }, [moments, onKnowledgeContent, persistence, phase, savedRecording, seconds, summary, title, transcript]);
  useEffect(() => {
    if (!active || !transcriptRef.current || document.activeElement === transcriptRef.current) return;
    transcriptRef.current.scrollTop = transcriptRef.current.scrollHeight;
  }, [active, transcript]);
  useEffect(() => {
    void knowledgeApi.health().then((health) => {
      setProvider(health.transcriptionMode === "not_configured" ? "local-only" : "available");
      setTranscriptionLabel(health.transcriptionProvider === "sensevoice" ? "SenseVoice · local" : health.transcriptionProvider === "qwen" ? `Qwen · ${health.transcriptionModel}` : health.transcriptionProvider === "compatible" ? `${health.transcriptionModel} · server` : "Local audio");
    }).catch(() => setProvider("local-only"));
  }, []);
  useEffect(() => () => {
    transcriptWorkRef.current.abort();
    stopTranscriptionReconnect();
    if (recorderRef.current?.state !== "inactive") recorderRef.current?.stop();
    socketRef.current?.close();
    socketRef.current = null;
    releaseFlushWaiters();
    closeAudioPipeline();
  }, [closeAudioPipeline, stopTranscriptionReconnect]);
  useEffect(() => () => { if (audioUrl?.startsWith("blob:")) URL.revokeObjectURL(audioUrl); }, [audioUrl]);

  return <section className={`lecture-recorder is-${phase}`}>
    <div className="lecture-stage">
      <div className="lecture-meter" ref={meterRef} aria-label="Microphone level">
        {Array.from({ length: 36 }, (_, index) => (
          <i
            key={index}
            style={{
              ["--dist" as string]: (Math.abs(index - 18) / 42).toFixed(4),
              transform: "scaleY(clamp(0.08, calc(var(--level, 0) * 1.8 - var(--dist)), 1))",
            }}
          />
        ))}
      </div>
      <div className="lecture-clock"><span className={active ? "is-live" : ""} /><strong>{formatTime(seconds)}</strong><small>{phase === "recording" ? "Listening" : phase === "paused" ? "Paused" : phase === "requesting" ? "Opening microphone…" : phase === "importing" ? "Importing audio…" : recordingLabel}</small></div>
      <div className="lecture-controls">
        {(phase === "idle" || phase === "error") && <><button type="button" className="record-start" onClick={() => void start()}>{canRetryMicrophone ? <RotateCcw size={16} /> : <AudioLines size={17} />}{canRetryMicrophone ? "Retry microphone" : "Start recording"}</button><label className="record-import"><input type="file" accept="audio/*,.mp3,.m4a,.wav,.webm,.mp4,.aac,.flac" onChange={(event) => void importAudio(event)} /><Upload size={15} />Import audio</label></>}
        {phase === "requesting" && <button type="button" disabled><LoaderCircle className="spin" size={16} />Requesting access</button>}
        {phase === "importing" && <button type="button" disabled><LoaderCircle className="spin" size={16} />Importing audio</button>}
        {active && <button type="button" className="record-mark" onClick={markMoment}><Bookmark size={14} />Mark moment</button>}
        {phase === "recording" && <button type="button" onClick={pause}><Pause size={15} />Pause</button>}
        {phase === "paused" && <button type="button" onClick={resume}><Play size={15} />Resume</button>}
        {active && <button type="button" className="record-stop" onClick={stop}><Square size={13} />Finish</button>}
        {phase === "stopped" && savedRecording && isRecordingSession(savedRecording) && savedRecording.recovery.canResume
          ? <>{!importedAudio && <button type="button" onClick={() => void start()}><RotateCcw size={13} />Continue recording</button>}<button type="button" className="record-stop" onClick={() => void finishRecovered()}><Square size={13} />{importedAudio ? "Resume import" : "Flush and finish"}</button></>
          : phase === "stopped" && <span className="record-review-hint"><RotateCcw size={13} />Save this session before starting another</span>}
      </div>
      <div className={`transcription-state is-${provider}`}><i />{provider === "live" ? `${transcriptionLabel} · live` : provider === "available" ? `${transcriptionLabel} ready` : provider === "connecting" || provider === "checking" ? "Checking transcript…" : "Local audio · editable text"}</div>
      <div className={`recording-persistence is-${persistence}`}><HardDrive size={13} />{persistence === "saving" ? phase === "importing" ? "Importing audio in safe chunks" : phase === "stopped" ? "Saving the last audio chunk…" : "Saving locally as you record" : persistence === "saved" ? "Complete recording saved" : persistence === "recovering" ? "Recovering local save" : "Long-session local save ready"}</div>
    </div>
    {notice && <p className="lecture-notice" role={microphoneIssue ? "alert" : "status"}><CircleAlert size={13} />{notice}</p>}
    <div className="lecture-transcript">
      <header><span><strong>Live transcript</strong><small>Editable before it becomes knowledge</small></span><em>{transcriptWords ? `${transcriptWords} words` : "Waiting for speech"}</em></header>
      {liveNote && <p className="lecture-live-note">Live text comes in short pieces for this model.</p>}
      {groupHint && hasTranscriptContent(segments) && <p className="lecture-live-note">New transcript text is shown by time window. Add an Analysis model in Settings → Models to group it into paragraphs.</p>}
      {finalizing && <p className="lecture-live-note" role="status">{persistence === "saved" ? "Audio saved. You can save now with the current transcript, or wait for it to finish." : "Finishing the transcript in the background…"} <button type="button" className="lp-retry" onClick={skipChecks}>Keep current text</button></p>}
      {hasTranscriptContent(segments)
        ? <TranscriptParagraphs
          state={segments}
          active={active}
          onRetry={(windowId) => void retryCheck(windowId)}
          onRetryGrouping={retryGrouping}
          onEdit={(paragraphId, text) => {
            commitTranscript(editParagraph(segmentsRef.current, paragraphId, text));
            setSummary(null);
          }}
          onSeek={audioUrl ? (seconds) => {
            const element = audioRef.current;
            if (!element) return;
            element.currentTime = seconds;
            void element.play().catch(() => undefined);
          } : undefined}
        />
        : <textarea ref={transcriptRef} value={transcript} onChange={(event) => {
          checkpointSnapshotRef.current = {
            ...checkpointSnapshotRef.current,
            transcript: event.target.value,
          };
          setTranscript(event.target.value);
          setSummary(null);
        }} placeholder={provider === "local-only" ? "Audio is recording locally. Paste or type a transcript here to summarize it." : "Your words will appear here as the lecture continues…"} rows={7} />}
    </div>
    {moments.length > 0 && <div className="recording-moments"><span><Bookmark size={13} />Marked for review</span>{moments.map((moment, index) => <button type="button" key={`${moment.seconds}-${index}`} onClick={() => removeMoment(index)} title="Remove this marker"><strong>{formatTime(moment.seconds)}</strong><small>{moment.label}</small><X size={11} /></button>)}</div>}
    {audioUrl && <div className="lecture-playback"><audio ref={audioRef} controls src={audioUrl} /><span className={persistence === "saved" ? "is-saved" : ""}>{persistence === "saved" && savedRecording ? `Saved locally · ${savedRecording.sizeBytes >= 1_048_576 ? `${(savedRecording.sizeBytes / 1_048_576).toFixed(1)} MB` : `${Math.max(1, Math.round(savedRecording.sizeBytes / 1024))} KB`}` : "Finishing local save…"}</span><a href={audioUrl} download={`${(title || "lecture").replace(/[^a-z0-9-_]+/gi, "-")}.${downloadExtension}`}><Download size={13} />Download</a></div>}
    <div className="lecture-summary-action">
      <span><Sparkles size={14} /><span><strong>{recordingContext === "meeting" ? "Turn the meeting into usable notes" : recordingContext === "memo" ? "Shape this thought into a clear note" : "Turn the recording into study notes"}</strong><small>Preview it here, or just save: Gunther writes the notes afterwards, citing the transcript.</small></span></span>
      <button type="button" onClick={() => void summarize()} disabled={summarizing || transcript.trim().length < 3 || active}>{summarizing ? <LoaderCircle className="spin" size={14} /> : <Sparkles size={14} />}{summarizing ? "Summarizing…" : summary ? "Refresh summary" : "Summarize recording"}</button>
    </div>
    {summary && <div className="lecture-summary-preview"><span><small>{summary.engine} summary</small><strong>{summary.overview}</strong></span>{summary.keyPoints.length > 0 && <ul>{summary.keyPoints.slice(0, 5).map((point) => <li key={point}>{point}</li>)}</ul>}</div>}
  </section>;
});
