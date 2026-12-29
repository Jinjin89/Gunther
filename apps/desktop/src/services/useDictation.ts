import { useCallback, useEffect, useRef, useState } from "react";
import { isMac } from "../shortcuts/shortcuts";
import { flushAudio } from "./audioQueue";
import {
  appendLiveAudio,
  commitLiveAudio,
  openLiveTranscription,
  readLiveTranscriptionEvent,
} from "./liveTranscriptionTransport";
import { encodePcm16, pcm16Length } from "./pcm";
import {
  dictationText,
  finalizeDictation,
  updateDictation,
  type DictationText,
} from "./dictationText";

export type DictationState = "idle" | "starting" | "listening" | "finishing";
export type DictationCompletion = "completed" | "no_speech" | "cancelled";
const CONNECT_TIMEOUT_MS = 10_000;
const STOP_BEFORE_READY_TIMEOUT_MS = 1_500;
const FLUSH_TIMEOUT_MS = 2_800;
const RATE = 16_000;
const BATCH_SAMPLES = 1_600; // 100 ms at 16 kHz, matching backend FRAME_BYTES.
const MAX_PENDING_SAMPLES = RATE * 30;
const MAX_BUFFERED_BYTES = 2 * 1024 * 1024;
const LEVEL_INTERVAL_MS = 60;
const MIC_DISCONNECTED = "The microphone disconnected. Please try again.";
const SOCKET_UNAVAILABLE = "Could not reach the transcription service. Your text has been kept.";
const SOCKET_CLOSED = "The transcription connection closed before it finished. Your text has been kept.";

interface QueuedAudio {
  audio: string;
  offsetMs: number;
}

interface Session {
  stream: MediaStream | null;
  track: MediaStreamTrack | null;
  context: AudioContext | null;
  source: MediaStreamAudioSourceNode | null;
  processor: ScriptProcessorNode | null;
  socket: WebSocket | null;
  graphReady: boolean;
  captured: boolean;
  ready: boolean;
  stopping: boolean;
  committed: boolean;
  transientError: boolean;
  queue: QueuedAudio[];
  pendingSource: Float32Array[];
  pendingSourceLen: number;
  pendingOutputLen: number;
  batchStartSource: number;
  sourceRate: number;
  submittedSamples: number;
  pieces: DictationText;
  micTimer: number | undefined;
  socketTimer: number | undefined;
}
export interface DictationOptions {
  onStart?: () => void;
  onComplete?: (text: string, outcome: DictationCompletion) => void;
  onError?: (message: string) => void;
}
let owner: Session | null = null;

function micMessage(reason: unknown): string {
  const name = reason instanceof DOMException ? reason.name : "";
  if (name === "NotAllowedError" || name === "SecurityError") {
    return isMac()
      ? "Microphone access was denied. Allow Gunther in System Settings → Privacy & Security → Microphone."
      : "Microphone access was denied. Allow Gunther to use the microphone in your system settings.";
  }
  if (name === "NotFoundError") return "No microphone was found.";
  return "The microphone is busy or unavailable.";
}

function encodePendingBatch(session: Session) {
  if (session.pendingSourceLen === 0) return;
  let combined: Float32Array;
  if (session.pendingSource.length === 1) {
    combined = session.pendingSource[0]!;
  } else {
    combined = new Float32Array(session.pendingSourceLen);
    let offset = 0;
    for (const chunk of session.pendingSource) {
      combined.set(chunk, offset);
      offset += chunk.length;
    }
  }
  const length = pcm16Length(combined.length, session.sourceRate, RATE, session.batchStartSource);
  const offsetMs = Math.floor((session.submittedSamples * 1000) / RATE);
  if (length > 0) {
    const audio = encodePcm16(combined, session.sourceRate, RATE, session.batchStartSource);
    session.queue.push({ audio, offsetMs });
    session.submittedSamples += length;
  }
  session.batchStartSource += combined.length;
  session.pendingSource.length = 0;
  session.pendingSourceLen = 0;
  session.pendingOutputLen = 0;
}

function stopCapture(session: Session) {
  window.clearTimeout(session.micTimer);
  session.micTimer = undefined;
  if (session.processor) {
    session.processor.onaudioprocess = null;
    session.processor.disconnect();
    session.processor = null;
  }
  session.source?.disconnect();
  session.source = null;
  if (session.track) session.track.onended = null;
  session.track = null;
  session.stream?.getTracks().forEach((track) => track.stop());
  session.stream = null;
  if (session.context) void session.context.close().catch(() => undefined);
  session.context = null;
}

/** A short, live dictation. Updates contain the whole take. Captured takes complete after the flush. */
export function useDictation(onText: (text: string, pieces: DictationText) => void, options: DictationOptions = {}) {
  const [state, setState] = useState<DictationState>("idle");
  const [error, setError] = useState<string | null>(null);
  const [transcript, setTranscript] = useState("");
  const [pieces, setPieces] = useState<DictationText>([]);
  const levelRef = useRef(0);
  const levelListeners = useRef(new Set<(level: number) => void>());
  const handler = useRef(onText);
  const callbacks = useRef(options);
  handler.current = onText;
  callbacks.current = options;
  const current = useRef<Session | null>(null);
  const mounted = useRef(true);

  const emitLevel = useCallback((next: number) => {
    levelRef.current = next;
    for (const listener of levelListeners.current) listener(next);
  }, []);

  const subscribeLevel = useCallback((listener: (level: number) => void) => {
    levelListeners.current.add(listener);
    listener(levelRef.current);
    return () => {
      levelListeners.current.delete(listener);
    };
  }, []);

  const release = useCallback((session: Session) => {
    if (current.current !== session) return;
    current.current = null;
    if (owner === session) owner = null;
    stopCapture(session);
    window.clearTimeout(session.socketTimer);
    session.socketTimer = undefined;
    if (session.socket) {
      session.socket.onmessage = null;
      session.socket.onclose = null;
      session.socket.onerror = null;
      if (session.socket.readyState <= WebSocket.OPEN) session.socket.close();
      session.socket = null;
    }
    session.queue.length = 0;
    session.pendingSource.length = 0;
    session.pendingSourceLen = 0;
    session.pendingOutputLen = 0;
    emitLevel(0);
    if (mounted.current) setState("idle");
  }, [emitLevel]);

  const completeWithPreservedText = useCallback((session: Session) => {
    if (current.current !== session) return;
    const finalized = finalizeDictation(session.pieces);
    const changed = finalized !== session.pieces;
    session.pieces = finalized;
    const text = dictationText(finalized);
    if (session.transientError) {
      session.transientError = false;
      if (mounted.current) setError(null);
    }
    if (mounted.current) {
      setPieces(finalized);
      setTranscript(text);
    }
    if (changed) handler.current(text, finalized);
    release(session);
    callbacks.current.onComplete?.(text, text.trim() ? "completed" : "no_speech");
  }, [release]);

  const fail = useCallback((session: Session, message: string) => {
    if (current.current !== session) return;
    if (mounted.current) setError(message);
    release(session);
    callbacks.current.onError?.(message);
  }, [release]);

  const cancel = useCallback(() => {
    const session = current.current;
    if (session) release(session);
    if (mounted.current) setError(null);
  }, [release]);

  const finishNow = useCallback(() => {
    const session = current.current;
    if (!session) return;
    completeWithPreservedText(session);
  }, [completeWithPreservedText]);

  const drain = useCallback((session: Session) => {
    const socket = session.socket;
    if (!session.ready || session.committed || !socket) return;
    if (socket.readyState !== WebSocket.OPEN) {
      if (session.stopping && dictationText(finalizeDictation(session.pieces)).trim()) {
        completeWithPreservedText(session);
      } else {
        fail(session, SOCKET_CLOSED);
      }
      return;
    }
    try {
      flushAudio(session.queue, (chunk) => {
        if (socket.bufferedAmount > MAX_BUFFERED_BYTES) {
          throw new Error("The transcription connection is too slow. Your text has been kept.");
        }
        appendLiveAudio(socket, chunk.audio, chunk.offsetMs);
      });
      if (session.stopping) {
        commitLiveAudio(socket);
        session.committed = true;
        session.socketTimer = window.setTimeout(() => {
          if (dictationText(finalizeDictation(session.pieces)).trim()) {
            completeWithPreservedText(session);
          } else {
            fail(session, "The voice-input connection timed out. Your text is still here.");
          }
        }, FLUSH_TIMEOUT_MS);
      }
    } catch (reason) {
      if (session.stopping && dictationText(finalizeDictation(session.pieces)).trim()) {
        completeWithPreservedText(session);
      } else {
        fail(session, reason instanceof Error ? reason.message : "Could not send voice input. Your text has been kept.");
      }
    }
  }, [completeWithPreservedText, fail]);

  const stop = useCallback(() => {
    const session = current.current;
    if (!session || session.stopping) return;
    session.stopping = true;
    if (!session.graphReady) {
      release(session);
      callbacks.current.onComplete?.("", "cancelled");
      return;
    }
    stopCapture(session);
    encodePendingBatch(session);
    emitLevel(0);
    if (!session.ready) {
      if (!session.captured || (session.submittedSamples === 0 && session.pendingOutputLen === 0)) {
        release(session);
        callbacks.current.onComplete?.("", "cancelled");
        return;
      }
      window.clearTimeout(session.socketTimer);
      session.socketTimer = window.setTimeout(() => {
        if (dictationText(finalizeDictation(session.pieces)).trim()) {
          completeWithPreservedText(session);
        } else {
          release(session);
          callbacks.current.onComplete?.("", "cancelled");
        }
      }, STOP_BEFORE_READY_TIMEOUT_MS);
    }
    setState("finishing");
    drain(session);
  }, [completeWithPreservedText, drain, emitLevel, release]);

  const start = useCallback(async () => {
    if (!mounted.current || current.current) return;
    if (owner) {
      const message = "Voice input is already active in another field. Stop it first.";
      setError(message);
      callbacks.current.onError?.(message);
      return;
    }
    const session: Session = {
      stream: null, track: null, context: null, source: null, processor: null, socket: null,
      graphReady: false, captured: false, ready: false, stopping: false, committed: false,
      transientError: false, queue: [], pendingSource: [], pendingSourceLen: 0, pendingOutputLen: 0,
      batchStartSource: 0, sourceRate: RATE, submittedSamples: 0, pieces: [],
      micTimer: undefined, socketTimer: undefined,
    };
    current.current = session;
    owner = session;
    setError(null);
    setTranscript("");
    setPieces([]);
    emitLevel(0);
    setState("starting");
    callbacks.current.onStart?.();
    if (current.current !== session || session.stopping) return;

    const onMessage = (message: MessageEvent) => {
      if (current.current !== session) return;
      const event = readLiveTranscriptionEvent(message);
      if (!event) { fail(session, "The transcription service returned an invalid response."); return; }
      if (event.type === "service.ready") {
        if (session.ready) return;
        session.ready = true;
        window.clearTimeout(session.socketTimer);
        session.socketTimer = undefined;
        drain(session);
      } else if (event.type === "transcript.gap" || (event.type === "service.error" && event.code === "segment_failed")) {
        session.transientError = true;
        if (mounted.current) {
          setError(String(event.message ?? "Some audio could not be transcribed. Your text has been kept."));
        }
      } else if (event.type === "service.error") {
        fail(session, String(event.message ?? "Some audio could not be transcribed. Your text has been kept."));
      } else if (event.type === "transcript.piece") {
        const next = updateDictation(session.pieces, event);
        if (next === session.pieces) return;
        session.pieces = next;
        if (session.transientError) {
          session.transientError = false;
          if (mounted.current) setError(null);
        }
        const text = dictationText(next);
        if (mounted.current) {
          setPieces(next);
          setTranscript(text);
        }
        handler.current(text, next);
      } else if (event.type === "transcript.flushed" && session.stopping && session.committed) {
        const untilMs = event.until_ms;
        const expectedMs = Math.floor((session.submittedSamples * 1000) / RATE);
        if (typeof untilMs !== "number" || !Number.isFinite(untilMs) || untilMs < expectedMs - 250) return;
        completeWithPreservedText(session);
      }
    };
    session.socketTimer = window.setTimeout(() => {
      fail(session, "Could not connect to live transcription. Please try again.");
    }, CONNECT_TIMEOUT_MS);
    void openLiveTranscription(["", "dictation"], () => current.current === session, (socket) => {
      session.socket = socket;
      socket.onmessage = onMessage;
      socket.onerror = () => {
        if (session.stopping) {
          if (dictationText(finalizeDictation(session.pieces)).trim()) {
            completeWithPreservedText(session);
          } else if (!session.ready) {
            release(session);
            callbacks.current.onComplete?.("", "cancelled");
          } else {
            fail(session, SOCKET_UNAVAILABLE);
          }
          return;
        }
        fail(session, SOCKET_UNAVAILABLE);
      };
      socket.onclose = () => {
        if (session.stopping) {
          if (dictationText(finalizeDictation(session.pieces)).trim()) {
            completeWithPreservedText(session);
          } else if (!session.ready) {
            release(session);
            callbacks.current.onComplete?.("", "cancelled");
          } else {
            fail(session, SOCKET_CLOSED);
          }
          return;
        }
        fail(session, SOCKET_CLOSED);
      };
    }).catch(() => fail(session, SOCKET_UNAVAILABLE));

    session.micTimer = window.setTimeout(() => {
      fail(session, "The microphone could not start. Please try again.");
    }, CONNECT_TIMEOUT_MS);
    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: { ideal: false } } });
    } catch (reason) { fail(session, micMessage(reason)); return; }
    if (current.current !== session || session.stopping) {
      // A pending permission request can still grant a stream after the take ends.
      stream.getTracks().forEach((track) => track.stop());
      return;
    }
    session.stream = stream;
    try {
      const track = stream.getAudioTracks()[0];
      if (!track || track.readyState !== "live") { fail(session, MIC_DISCONNECTED); return; }
      session.track = track;
      track.onended = () => {
        if (current.current === session && !session.stopping) fail(session, MIC_DISCONNECTED);
      };
      const context = new AudioContext();
      session.context = context;
      session.sourceRate = context.sampleRate;
      await context.resume();
      if (current.current !== session || session.stopping) return;
      const source = context.createMediaStreamSource(stream);
      session.source = source;
      const processor = context.createScriptProcessor(1_024, 1, 1);
      session.processor = processor;
      let lastLevel = -Infinity;
      processor.onaudioprocess = (event) => {
        if (current.current !== session || session.stopping || track.readyState !== "live") return;
        if (!session.captured && track.muted) return;
        const samples = event.inputBuffer.getChannelData(0);
        if (!samples.length) return;
        if (!session.captured) {
          session.captured = true;
          window.clearTimeout(session.micTimer);
          session.micTimer = undefined;
          setState("listening");
        }
        const now = performance.now();
        if (now - lastLevel >= LEVEL_INTERVAL_MS) {
          lastLevel = now;
          let sum = 0;
          for (const sample of samples) sum += sample * sample;
          emitLevel(Math.min(1, Math.sqrt(sum / samples.length) * 8));
        }
        const blockStart = session.batchStartSource + session.pendingSourceLen;
        const length = pcm16Length(samples.length, session.sourceRate, RATE, blockStart);
        if (!session.ready && session.submittedSamples + session.pendingOutputLen + length > MAX_PENDING_SAMPLES) {
          fail(session, "The transcription service did not connect in time. Please try again.");
          return;
        }
        if (samples.length > 0) {
          session.pendingSource.push(new Float32Array(samples));
          session.pendingSourceLen += samples.length;
          session.pendingOutputLen += length;
        }
        if (session.pendingOutputLen >= BATCH_SAMPLES) {
          encodePendingBatch(session);
          drain(session);
        }
      };
      source.connect(processor);
      processor.connect(context.destination);
      session.graphReady = true;
    } catch (reason) {
      fail(session, reason instanceof Error ? reason.message : "Voice input is unavailable.");
    }
  }, [completeWithPreservedText, drain, emitLevel, fail]);

  const toggle = useCallback(() => {
    if (current.current) stop();
    else void start();
  }, [start, stop]);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; cancel(); };
  }, [cancel]);

  return {
    state,
    error,
    levelRef,
    subscribeLevel,
    transcript,
    pieces,
    start,
    stop,
    toggle,
    cancel,
    finishNow,
    clearError: () => setError(null),
  };
}
