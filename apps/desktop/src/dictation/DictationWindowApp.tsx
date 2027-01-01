import { useEffect, useRef, useState } from "react";
import { Square, X } from "lucide-react";
import { dictationText, splitDictationParts } from "../services/dictationText";
import { useDictation } from "../services/useDictation";
import { formatCombo } from "../shortcuts/shortcuts";
import {
  completeDictation,
  dragDictation,
  listenForDictation,
  pendingDictationRequest,
  stopDictation,
  type DictationEvent,
  type DictationOutcome,
  type DictationRequest,
  type VisibleOutcome,
} from "./bridge";
import "./dictation.css";

// Local control commands share the setup window. Completion also covers a
// four-second native clipboard reservation and scheduling the panel dismissal.
const BRIDGE_TIMEOUT_MS = 5_000;
const COMPLETE_TIMEOUT_MS = 8_000;
const RECONCILE_INTERVAL_MS = 1_000; // Maximum normal mic overrun after a lost Stop notification.

function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
  let timer: number | undefined;
  const timeout = new Promise<never>((_, reject) => {
    timer = window.setTimeout(() => reject(new DOMException("Voice input did not respond in time.", "TimeoutError")), ms);
  });
  return Promise.race([promise, timeout]).finally(() => window.clearTimeout(timer));
}

const readRequest = () => withTimeout(pendingDictationRequest(), BRIDGE_TIMEOUT_MS);

type Presentation =
  | { phase: "active" }
  | { phase: "finishing"; text: string; retry?: boolean }
  | { phase: "outcome"; outcome: VisibleOutcome };

interface PendingOutcome {
  takeId: number;
  outcome: DictationOutcome;
  inFlight: boolean;
  attempt: number;
  retriedRevision: number;
}

export default function DictationWindowApp() {
  const [presentation, setPresentation] = useState<Presentation>({ phase: "active" });
  const [displayedRequest, setDisplayedRequest] = useState<DictationEvent | null>(null);
  const [commandError, setCommandError] = useState<string | null>(null);
  const [outcomeReadFailed, setOutcomeReadFailed] = useState(false);
  const [slowFinish, setSlowFinish] = useState(false);
  const alive = useRef(true);
  const lastRequest = useRef<DictationRequest | null>(null);
  // An outcome notification carries its revision before the private snapshot arrives.
  const displayedRevision = useRef(-1);
  const pendingNotice = useRef<DictationEvent | null>(null);
  const reconcilePanel = useRef<(() => void) | null>(null);
  const stopAttempt = useRef(0);
  const captureTakeId = useRef<number | null>(null);
  const pendingOutcome = useRef<PendingOutcome | null>(null);
  const capturedText = useRef("");
  const preview = useRef<HTMLDivElement>(null);
  const signalRef = useRef<HTMLSpanElement>(null);
  const followTail = useRef(true);
  const latest = useRef<ReturnType<typeof useDictation> | null>(null);

  function retryPendingOutcome() {
    const pending = pendingOutcome.current;
    const request = lastRequest.current;
    if (!pending || pending.inFlight || request?.takeId !== pending.takeId
        || request.revision !== displayedRevision.current
        || (request.action !== "start" && request.action !== "stop")) return;

    if (pending.retriedRevision >= request.revision) {
      showSubmissionFailure();
      return;
    }
    pending.retriedRevision = request.revision;
    void submitOutcome(pending);
  }

  function showSubmissionFailure(needsReconciliation = false) {
    const request = lastRequest.current;
    if (!request || request.revision !== displayedRevision.current) return;
    // A failed manual Copy still has a native result with the original controls.
    if (request.action === "outcome" && !needsReconciliation) {
      applyRequest(request, true);
      setCommandError("Could not copy the voice input result. Please try again.");
      return;
    }
    setPresentation((current) => current.phase === "finishing" ? { ...current, retry: true } : current);
    setCommandError("Could not finish voice input. Please retry.");
  }

  async function submitOutcome(pending: PendingOutcome, reconcileFirst = false) {
    if (!alive.current || pending.inFlight || pendingOutcome.current !== pending) return;
    const attempt = ++pending.attempt;
    const isCurrent = () => alive.current && pendingOutcome.current === pending && pending.attempt === attempt;
    pending.inFlight = true;
    setCommandError(null);
    setPresentation({ phase: "finishing", text: "text" in pending.outcome ? pending.outcome.text : "" });
    try {
      if (reconcileFirst) {
        // A lost IPC reply may have followed a successful clipboard write.
        const snapshot = await readRequest();
        if (!isCurrent()) return;
        if (snapshot.revision < displayedRevision.current) {
          // A stale idle/outcome cannot settle the payload for a newer revision.
          showSubmissionFailure(true);
          return;
        }
        applyRequest(snapshot, true);
        if (snapshot.action === "outcome" || snapshot.action === "idle") {
          pendingOutcome.current = null;
          return;
        }
        if (!isCurrent()) return;
        if (snapshot.takeId !== pending.takeId) {
          showSubmissionFailure();
          return;
        }
        pending.retriedRevision = snapshot.revision;
      }
      const result = await withTimeout(completeDictation(pending.takeId, pending.outcome), COMPLETE_TIMEOUT_MS);
      if (!isCurrent()) return;

      if (result.status !== "ignored") {
        pendingOutcome.current = null;
        if (result.request) applyRequest(result.request);
        return;
      }

      // Keep the same payload through reconciliation. A Stop event can arrive while
      // this read is pending, so retry against the latest applied revision.
      const snapshot = await readRequest();
      if (!isCurrent()) return;
      applyRequest(snapshot, true);
    } catch (reason) {
      const timedOut = reason instanceof DOMException && reason.name === "TimeoutError";
      if (isCurrent()) showSubmissionFailure(reconcileFirst || timedOut);
      return;
    } finally {
      if (pending.attempt === attempt) pending.inFlight = false;
    }
    retryPendingOutcome();
  }

  function finish(takeId: number, outcome: DictationOutcome) {
    const pending = { takeId, outcome, inFlight: false, attempt: 0, retriedRevision: -1 };
    pendingOutcome.current = pending;
    return submitOutcome(pending);
  }

  function finishCapture(outcome: DictationOutcome) {
    const originatingTakeId = captureTakeId.current;
    captureTakeId.current = null;
    if (originatingTakeId !== null && originatingTakeId === lastRequest.current?.takeId) {
      return finish(originatingTakeId, outcome);
    }
  }

  const dictation = useDictation((text, pieces) => {
    const resolved = pieces?.length ? dictationText(pieces) : text;
    if (captureTakeId.current !== null && resolved.trim()) {
      capturedText.current = resolved;
    }
  }, {
    onComplete: (text, outcome, warning) => finishCapture(outcome === "completed"
      ? { kind: outcome, text, ...(warning && { warning }) }
      : { kind: outcome }),
    onError: (message, warning) => finishCapture({
      kind: "error", text: capturedText.current, message, ...(warning && { warning }),
    }),
  });
  latest.current = dictation;

  function cancelCapture() {
    if (captureTakeId.current === null && !capturedText.current) return;
    captureTakeId.current = null;
    capturedText.current = "";
    latest.current?.cancel();
  }

  function applyRequest(next: DictationRequest, reconciling = false) {
    if (!alive.current || next.revision < displayedRevision.current) return;
    const previous = lastRequest.current;
    // An ignored retry can leave the same visible outcome authoritative.
    if (next.revision === previous?.revision
        && !(reconciling && (next.action === "idle" || next.action === "outcome"))) return;
    pendingNotice.current = null;
    setOutcomeReadFailed(false);
    lastRequest.current = next;
    const { takeId, revision, action } = next;
    displayedRevision.current = revision;
    setDisplayedRequest({ takeId, revision, action });
    setCommandError(null);

    switch (next.action) {
      case "start":
        if (previous?.takeId === takeId && previous.action !== "idle") return;
        cancelCapture();
        pendingOutcome.current = null;
        followTail.current = true;
        setPresentation({ phase: "active" });
        captureTakeId.current = takeId;
        void latest.current?.start();
        break;
      case "stop":
        if (captureTakeId.current === takeId) {
          const status = latest.current?.stop() ?? "idle";
          if (status !== "idle") break;
          captureTakeId.current = null;
        }
        if (pendingOutcome.current?.takeId === takeId) {
          retryPendingOutcome();
        } else {
          cancelCapture();
          void finish(takeId, { kind: "cancelled" });
        }
        break;
      case "outcome":
        cancelCapture();
        pendingOutcome.current = null;
        setPresentation({ phase: "outcome", outcome: next.outcome });
        break;
      case "idle":
        cancelCapture();
        pendingOutcome.current = null;
        setPresentation({ phase: "active" });
        break;
    }
  }

  async function fetchOutcomeSnapshot(event: DictationEvent) {
    const notice = { ...event };
    pendingNotice.current = notice;
    setOutcomeReadFailed(false);
    setCommandError(null);
    const failed = () => {
      if (pendingNotice.current !== notice) return;
      pendingNotice.current = null;
      setOutcomeReadFailed(true);
      setCommandError("Could not load the voice input result.");
    };
    try {
      const snapshot = await readRequest();
      if (pendingNotice.current === notice) applyRequest(snapshot, true);
    } catch {
      // A stale reply and an IPC failure both leave this notice unresolved.
    } finally {
      failed();
    }
  }

  function receiveNotification(event: DictationEvent) {
    if (event.action !== "outcome") {
      applyRequest(event);
      return;
    }
    if (event.revision <= (lastRequest.current?.revision ?? -1)
        || event.revision < displayedRevision.current
        || event.revision === pendingNotice.current?.revision) return;

    const text = lastRequest.current?.takeId === event.takeId ? capturedText.current : "";
    cancelCapture();
    displayedRevision.current = event.revision;
    setDisplayedRequest(event);
    setPresentation({ phase: "finishing", text });
    void fetchOutcomeSnapshot(event);
  }

  useEffect(() => {
    alive.current = true;
    document.documentElement.classList.add("dictation-window");
    let disposed = false;
    let unlisten: (() => void) | undefined;

    let reading = false;
    let readQueued = false;
    let readRetry: number | undefined;
    let listenerRetry: number | undefined;
    // Retry promptly on cold startup and cap retries at one per two seconds.
    let retryDelay = 500;
    const reconcile = () => {
      if (disposed) return;
      if (reading) {
        readQueued = true;
        return;
      }
      window.clearTimeout(readRetry);
      const revision = displayedRevision.current;
      reading = true;
      void readRequest().then((snapshot) => {
        if (!disposed) applyRequest(snapshot, true);
      }).catch(() => {
        if (disposed || readQueued || displayedRevision.current !== revision) return;
        if (lastRequest.current === null) {
          setCommandError("Could not connect to voice input. Retrying…");
        }
        // A failed read can be the only evidence of a missed Start. Keep the
        // normal polling cadence even while the last known take is idle.
        readRetry = window.setTimeout(() => {
          if (displayedRevision.current === revision) reconcile();
        }, RECONCILE_INTERVAL_MS);
      }).finally(() => {
        reading = false;
        if (readQueued) {
          readQueued = false;
          reconcile();
        }
      });
    };
    reconcilePanel.current = reconcile;
    const whenVisible = () => {
      if (document.visibilityState === "visible") reconcile();
    };
    window.addEventListener("pageshow", reconcile);
    document.addEventListener("visibilitychange", whenVisible);

    let generation = 0;
    const subscribe = async () => {
      const attempt = generation;
      const current = () => !disposed && generation === attempt;
      try {
        const registration = listenForDictation((event) => {
          if (current()) receiveNotification(event);
        }).then((cleanup) => {
          if (current()) unlisten = cleanup;
          else cleanup();
        });
        await withTimeout(registration, BRIDGE_TIMEOUT_MS);
      } catch {
        if (disposed) return;
        generation += 1;
        listenerRetry = window.setTimeout(() => void subscribe(), retryDelay);
        retryDelay = Math.min(retryDelay * 2, 2_000);
      }
      // Read again to cover changes made while the listener was detached.
      reconcile();
    };
    reconcile();
    void subscribe();

    return () => {
      disposed = true;
      alive.current = false;
      stopAttempt.current += 1;
      reconcilePanel.current = null;
      window.clearTimeout(listenerRetry);
      window.clearTimeout(readRetry);
      cancelCapture();
      pendingOutcome.current = null;
      pendingNotice.current = null;
      lastRequest.current = null;
      displayedRevision.current = -1;
      window.removeEventListener("pageshow", reconcile);
      document.removeEventListener("visibilitychange", whenVisible);
      unlisten?.();
      document.documentElement.classList.remove("dictation-window");
    };
  }, []);

  async function stopPanel(request: DictationEvent) {
    const { takeId, revision } = request;
    const attempt = ++stopAttempt.current;
    const isCurrent = () => alive.current && stopAttempt.current === attempt;
    const dismissing = request.action === "outcome";
    const wasCancelling = request.action === "stop" && captureTakeId.current === takeId;
    setCommandError(null);
    try {
      const result = await withTimeout(stopDictation(takeId, revision), BRIDGE_TIMEOUT_MS);
      if (!isCurrent()) return;
      applyRequest(result.request, true);
      if (result.status === "applied") return;
    } catch {
      // The command may have reached Rust even when its reply was lost.
    }
    if (!isCurrent()) return;
    try {
      const request = await readRequest();
      if (isCurrent()) applyRequest(request, true);
    } catch {
      // Keep the current capture or visible outcome until native state changes.
    }
    if (!isCurrent() || revision !== displayedRevision.current || pendingOutcome.current?.takeId === takeId) return;
    if (dismissing || wasCancelling) {
      setCommandError("Could not close voice input. Try again.");
    } else if (captureTakeId.current === takeId) {
      setCommandError("Voice input is still running. Try stopping again.");
    } else {
      setCommandError("Could not stop voice input. Try again.");
    }
  }

  const active = presentation.phase === "active" && displayedRequest?.takeId === captureTakeId.current;
  const liveText = active && capturedText.current ? dictation.transcript : "";
  const listening = active && dictation.state === "listening";
  const starting = active && dictation.state === "starting";
  const waitingLiveFlush = active && dictation.state === "finishing";
  const recordingTake = active && displayedRequest?.action === "start" && !waitingLiveFlush
    ? displayedRequest.takeId : null;

  useEffect(() => {
    if (recordingTake === null) return;
    const timer = window.setInterval(() => {
      if (captureTakeId.current === recordingTake) reconcilePanel.current?.();
    }, RECONCILE_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [recordingTake]);
  const finishing = presentation.phase === "finishing" || waitingLiveFlush;
  const outcome = presentation.phase === "outcome" ? presentation.outcome : null;
  const copyText = outcome?.kind === "copy_failed"
    ? outcome.text ?? null
    : outcome?.kind === "error" && outcome.text?.trim()
      ? outcome.text
      : null;
  const copyLabel = outcome?.kind === "copy_failed" ? "Retry copy" : "Copy";
  const message = commandError ?? outcome?.message ?? (active && !waitingLiveFlush ? dictation.error : null);
  const shortcut = formatCombo("alt+space");
  const dismissing = Boolean(outcome || displayedRequest?.action === "outcome");
  const cancelling = !dismissing && waitingLiveFlush && displayedRequest?.action === "stop";
  const closing = dismissing || cancelling;
  const buttonLabel = dismissing ? "Dismiss voice input" : cancelling ? "Cancel voice input" : "Stop voice input";

  let text = "";
  let placeholder = "Starting…";
  let showLiveParts = false;
  if (outcome) {
    text = outcome.text ?? "";
    placeholder = "";
  } else if (listening) {
    text = liveText;
    placeholder = "Listening…";
    showLiveParts = true;
  } else if (finishing) {
    text = presentation.phase === "finishing" ? presentation.text : liveText;
    placeholder = "Finishing…";
    showLiveParts = waitingLiveFlush;
  }

  const liveParts = showLiveParts && text.length > 0 && dictation.pieces.length
    ? splitDictationParts(dictation.pieces)
    : null;
  const draftTail = liveParts && liveParts.draft ? text.slice(liveParts.committed.length) : "";

  useEffect(() => {
    const el = signalRef.current;
    if (!el) return;
    if (!listening) {
      el.style.opacity = "";
      el.style.transform = "";
      return;
    }
    const apply = (value: number) => {
      el.style.opacity = String(0.45 + value * 0.55);
      el.style.transform = `scale(${1 + value * 0.35})`;
    };
    apply(dictation.levelRef.current);
    return dictation.subscribeLevel(apply);
  }, [listening, dictation.subscribeLevel, dictation.levelRef]);

  useEffect(() => {
    if (!waitingLiveFlush) {
      setSlowFinish(false);
      return;
    }
    const timer = window.setTimeout(() => setSlowFinish(true), 600);
    return () => window.clearTimeout(timer);
  }, [waitingLiveFlush]);

  useEffect(() => {
    const pane = preview.current;
    if (pane && followTail.current) pane.scrollTop = pane.scrollHeight;
  }, [text, displayedRequest?.takeId]);

  return (
    <main className="dictation-panel" aria-label="Voice input">
      <header onMouseDown={(event) => {
        if (event.button === 0 && !(event.target as Element).closest("button")) {
          void dragDictation().catch(() => undefined);
        }
      }}>
        <span
          ref={signalRef}
          className={`dictation-signal${listening ? " is-listening" : starting ? " is-starting" : ""}`}
          aria-hidden
        />
        <span className="dictation-label" role={message ? "alert" : "status"} title={message ?? undefined}>
          {message ?? (finishing ? "Finishing…" : "Voice input")}
        </span>
        {slowFinish && waitingLiveFlush && displayedRequest?.action === "stop" && text.trim() && (
          <button
            type="button"
            className="dictation-retry"
            onClick={() => {
              if (lastRequest.current?.action === "stop" && waitingLiveFlush
                  && displayedRequest.takeId === captureTakeId.current
                  && displayedRequest.revision === displayedRevision.current) {
                latest.current?.finishNow();
              }
            }}
          >
            Copy now
          </button>
        )}
        {copyText !== null && (
          <button type="button" className="dictation-retry" onClick={() => {
            if (displayedRequest && !pendingOutcome.current
                && displayedRequest.revision === displayedRevision.current) {
              void finish(displayedRequest.takeId, { kind: "completed", text: copyText });
            }
          }}>{copyLabel}</button>
        )}
        {presentation.phase === "finishing" && presentation.retry && (
          <button type="button" className="dictation-retry" onClick={() => {
            const pending = pendingOutcome.current;
            if (pending && pending.takeId === displayedRequest?.takeId) void submitOutcome(pending, true);
          }}>Retry</button>
        )}
        {outcomeReadFailed && displayedRequest?.action === "outcome" && (
          <button type="button" className="dictation-retry" onClick={() => {
            if (!pendingNotice.current && displayedRequest.revision === displayedRevision.current) {
              void fetchOutcomeSnapshot(displayedRequest);
            }
          }}>Retry loading</button>
        )}
        {!dismissing && <span className="dictation-key" aria-hidden>{shortcut}</span>}
        <button
          type="button"
          className="dictation-stop"
          aria-label={buttonLabel}
          disabled={presentation.phase === "finishing" && !dismissing}
          title={closing ? buttonLabel : `${buttonLabel} · ${shortcut}`}
          onClick={() => { if (displayedRequest) void stopPanel(displayedRequest); }}
        >
          {closing ? <X size={13} /> : <Square size={11} fill="currentColor" />}
        </button>
      </header>
      <div
        ref={preview}
        className={`dictation-preview${text ? "" : " is-empty"}`}
        aria-label="Transcribed text"
        aria-live="polite"
        onScroll={(event) => {
          const pane = event.currentTarget;
          // Half the preview is about one line of text at its default size.
          followTail.current = pane.scrollHeight - pane.scrollTop - pane.clientHeight <= pane.clientHeight / 2;
        }}
      >
        {!text
          ? placeholder
          : liveParts
            ? <>{liveParts.committed}{draftTail && <span className="dictation-draft">{draftTail}</span>}</>
            : text}
      </div>
    </main>
  );
}
