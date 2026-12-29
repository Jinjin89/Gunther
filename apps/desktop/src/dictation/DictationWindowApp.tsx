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

type Presentation =
  | { phase: "active" }
  | { phase: "finishing"; text?: string }
  | { phase: "outcome"; outcome: VisibleOutcome };

interface PendingOutcome {
  takeId: number;
  outcome: DictationOutcome;
  inFlight: boolean;
  retriedRevision: number;
}

interface PendingNotice {
  event: DictationEvent;
  inFlight: boolean;
  failed: boolean;
}

export default function DictationWindowApp() {
  const [presentation, setPresentation] = useState<Presentation>({ phase: "active" });
  const [displayedRequest, setDisplayedRequest] = useState<DictationEvent | null>(null);
  const [commandError, setCommandError] = useState<string | null>(null);
  const [outcomeReadFailed, setOutcomeReadFailed] = useState(false);
  const [slowFinish, setSlowFinish] = useState(false);
  const alive = useRef(true);
  const lastRequest = useRef<DictationRequest | null>(null);
  const pendingNotice = useRef<PendingNotice | null>(null);
  const captureTakeId = useRef<number | null>(null);
  const pendingOutcome = useRef<PendingOutcome | null>(null);
  const capturedText = useRef("");
  const preview = useRef<HTMLDivElement>(null);
  const signalRef = useRef<HTMLSpanElement>(null);
  const followTail = useRef(true);
  const latest = useRef<ReturnType<typeof useDictation> | null>(null);

  function retryPendingOutcome(explicitStop = false) {
    const pending = pendingOutcome.current;
    const request = lastRequest.current;
    if (pendingNotice.current || !pending || pending.inFlight || request?.takeId !== pending.takeId
        || (request.action !== "start" && request.action !== "stop")
        || (!explicitStop && pending.retriedRevision >= request.revision)) return;

    pending.retriedRevision = request.revision;
    void submitOutcome(pending);
  }

  async function submitOutcome(pending: PendingOutcome) {
    const isCurrent = () => alive.current && pendingOutcome.current === pending;
    pending.inFlight = true;
    try {
      const result = await completeDictation(pending.takeId, pending.outcome);
      if (!isCurrent()) return;

      if (result.status !== "ignored") {
        pendingOutcome.current = null;
        if (result.request) applyRequest(result.request);
        return;
      }

      // Keep the same payload through reconciliation. A Stop event can arrive while
      // this read is pending, so retry against the latest applied revision.
      const snapshot = await pendingDictationRequest();
      if (!isCurrent()) return;
      applyRequest(snapshot, true);
    } catch {
      if (isCurrent()) setCommandError("Could not finish voice input. Try stopping again.");
      return;
    } finally {
      pending.inFlight = false;
    }
    retryPendingOutcome();
  }

  function finish(takeId: number, outcome: DictationOutcome) {
    const pending = { takeId, outcome, inFlight: false, retriedRevision: -1 };
    pendingOutcome.current = pending;
    setCommandError(null);
    setPresentation(outcome.kind === "completed" || outcome.kind === "error"
      ? { phase: "finishing", text: outcome.text }
      : { phase: "finishing" });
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
    onComplete: (text, outcome) =>
      finishCapture(outcome === "completed" ? { kind: outcome, text } : { kind: outcome }),
    onError: (message) => finishCapture({ kind: "error", text: capturedText.current, message }),
  });
  latest.current = dictation;

  function cancelCapture() {
    if (captureTakeId.current !== null) {
      captureTakeId.current = null;
      latest.current?.cancel();
    }
  }

  function applyRequest(next: DictationRequest, reconciling = false) {
    if (!alive.current || (pendingNotice.current && next.revision < pendingNotice.current.event.revision)) return;
    const previous = lastRequest.current;
    if (previous && next.revision < previous.revision) return;
    // An ignored retry can leave the same visible outcome authoritative.
    if (next.revision === previous?.revision
        && !(reconciling && (next.action === "idle" || next.action === "outcome"))) return;
    pendingNotice.current = null;
    setOutcomeReadFailed(false);
    lastRequest.current = next;
    const { takeId, revision, action } = next;
    setDisplayedRequest({ takeId, revision, action });
    setCommandError(null);

    switch (next.action) {
      case "start":
        if (previous?.takeId === takeId && previous.action !== "idle") return;
        cancelCapture();
        pendingOutcome.current = null;
        capturedText.current = "";
        followTail.current = true;
        setPresentation({ phase: "active" });
        captureTakeId.current = takeId;
        void latest.current?.start();
        break;
      case "stop":
        if (captureTakeId.current === takeId) {
          latest.current?.stop();
        } else if (previous?.takeId === takeId && previous.action !== "idle") {
          retryPendingOutcome();
        } else {
          cancelCapture();
          void finish(takeId, { kind: "cancelled" });
        }
        break;
      case "outcome":
        cancelCapture();
        pendingOutcome.current = null;
        capturedText.current = "";
        setPresentation({ phase: "outcome", outcome: next.outcome });
        break;
      case "idle":
        cancelCapture();
        pendingOutcome.current = null;
        capturedText.current = "";
        setPresentation({ phase: "active" });
        break;
    }
  }

  function fetchOutcomeSnapshot(event: DictationEvent) {
    const notice: PendingNotice = { event, inFlight: true, failed: false };
    pendingNotice.current = notice;
    setOutcomeReadFailed(false);
    setCommandError(null);
    void pendingDictationRequest().then((snapshot) => {
      if (pendingNotice.current === notice) applyRequest(snapshot);
    }).catch(() => {
      if (pendingNotice.current === notice) {
        notice.inFlight = false;
        notice.failed = true;
        setOutcomeReadFailed(true);
        setCommandError("Could not load the voice input result.");
      }
    });
  }

  function receiveNotification(event: DictationEvent) {
    if (event.action !== "outcome") {
      applyRequest(event);
      return;
    }
    if (event.revision <= (lastRequest.current?.revision ?? -1)) return;
    const currentNotice = pendingNotice.current;
    if (currentNotice) {
      if (event.revision < currentNotice.event.revision) return;
      if (event.revision === currentNotice.event.revision && currentNotice.inFlight) return;
    }

    cancelCapture();
    setDisplayedRequest(event);
    setPresentation((current) => current.phase === "active" ? { phase: "finishing" } : current);
    fetchOutcomeSnapshot(event);
  }

  useEffect(() => {
    alive.current = true;
    document.documentElement.classList.add("dictation-window");
    let disposed = false;
    let unlisten: (() => void) | undefined;

    void (async () => {
      const cleanup = await listenForDictation((event) => {
        if (!disposed) receiveNotification(event);
      });
      if (disposed) {
        cleanup();
        return;
      }
      unlisten = cleanup;
      const snapshot = await pendingDictationRequest();
      if (!disposed) applyRequest(snapshot);
    })().catch(() => {
      if (!disposed && lastRequest.current === null) {
        setCommandError("Could not connect to voice input. Reopen Gunther to try again.");
      }
    });

    return () => {
      disposed = true;
      alive.current = false;
      cancelCapture();
      pendingOutcome.current = null;
      pendingNotice.current = null;
      lastRequest.current = null;
      unlisten?.();
      document.documentElement.classList.remove("dictation-window");
    };
  }, []);

  async function stopPanel(request: DictationEvent) {
    const { takeId, revision } = request;
    const dismissing = request.action === "outcome";
    const wasCancelling = request.action === "stop" && captureTakeId.current === takeId;
    if (wasCancelling) cancelCapture();
    setCommandError(null);
    try {
      await stopDictation(takeId, revision);
      if (alive.current && lastRequest.current?.revision === revision && captureTakeId.current !== takeId) {
        retryPendingOutcome(true);
      }
    } catch {
      if (!alive.current) return;
      const latestRequest = lastRequest.current;
      const latestRevision = Math.max(latestRequest?.revision ?? -1, pendingNotice.current?.event.revision ?? -1);
      const restoredOutcome = dismissing
        && latestRequest?.action === "outcome" && latestRequest.takeId === takeId;
      if (latestRevision !== revision && !restoredOutcome) return;
      if (dismissing || wasCancelling) {
        setCommandError("Could not close voice input. Try again.");
      } else if (captureTakeId.current === takeId) {
        setCommandError("Voice input is still running. Try stopping again.");
      } else {
        setCommandError("Could not stop voice input. Try again.");
      }
    }
  }

  const active = presentation.phase === "active";
  const listening = active && dictation.state === "listening";
  const starting = active && dictation.state === "starting";
  const waitingLiveFlush = active && dictation.state === "finishing";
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
    text = dictation.transcript;
    placeholder = "Listening…";
    showLiveParts = true;
  } else if (finishing) {
    const fixedText = presentation.phase === "finishing" ? presentation.text : undefined;
    text = fixedText ?? dictation.transcript;
    placeholder = "Finishing…";
    showLiveParts = fixedText === undefined;
  }

  const liveParts = showLiveParts && dictation.pieces.length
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
        {slowFinish && copyText === null && text.trim() && (
          <button
            type="button"
            className="dictation-retry"
            onClick={() => latest.current?.finishNow()}
          >
            Copy now
          </button>
        )}
        {copyText !== null && (
          <button type="button" className="dictation-retry" onClick={() => {
            if (displayedRequest && !pendingNotice.current
                && displayedRequest.revision === lastRequest.current?.revision) {
              void finish(displayedRequest.takeId, { kind: "completed", text: copyText });
            }
          }}>{copyLabel}</button>
        )}
        {outcomeReadFailed && pendingNotice.current && (
          <button type="button" className="dictation-retry" onClick={() => {
            const notice = pendingNotice.current;
            if (notice && !notice.inFlight) fetchOutcomeSnapshot(notice.event);
          }}>Retry loading</button>
        )}
        {!dismissing && <span className="dictation-key" aria-hidden>{shortcut}</span>}
        <button
          type="button"
          className="dictation-stop"
          aria-label={buttonLabel}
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
