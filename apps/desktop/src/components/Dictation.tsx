import { LoaderCircle, Mic, Square } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import type { DictationState } from "../services/useDictation";
import { formatCombo } from "../shortcuts/shortcuts";

/** The mic button's icon: a mic to start, a stop square while listening, a spinner while it gets ready or finishes. */
export function MicGlyph({ state, size = 15 }: { state: DictationState; size?: number }) {
  if (state === "listening") return <Square size={size - 3} fill="currentColor" aria-hidden />;
  if (state === "starting" || state === "finishing") return <LoaderCircle size={size} className="spin" aria-hidden />;
  return <Mic size={size} aria-hidden />;
}

/** Says that voice input is on, and moves with your voice, so it can't be missed. */
export function DictationStatus({
  state,
  subscribeLevel,
  warning,
  onFinishNow,
  className = "",
}: {
  state: DictationState;
  subscribeLevel?: ((listener: (level: number) => void) => () => void) | undefined;
  warning?: string | null | undefined;
  onFinishNow?: (() => void) | undefined;
  className?: string;
}) {
  const barsRef = useRef<HTMLSpanElement>(null);
  const [slowFinish, setSlowFinish] = useState(false);

  useEffect(() => {
    const el = barsRef.current;
    if (!el) return;
    if (state !== "listening" || !subscribeLevel) {
      el.style.setProperty("--level", "0");
      return;
    }
    return subscribeLevel((next) => {
      el.style.setProperty("--level", next.toFixed(3));
    });
  }, [state, subscribeLevel]);

  useEffect(() => {
    if (state !== "finishing" || !onFinishNow) {
      setSlowFinish(false);
      return;
    }
    const timer = window.setTimeout(() => setSlowFinish(true), 1_200);
    return () => window.clearTimeout(timer);
  }, [state, onFinishNow]);

  if (state === "idle") return null;
  const words = {
    starting: "Starting the microphone…",
    listening: `Listening — speak now. Click the mic or ${formatCombo("mod+shift+m")} to stop`,
    finishing: "Finishing…",
  };
  return <span className={`gx-dictation is-${state} ${className}`} role="status">
    <span ref={barsRef} className="gx-dictation-bars" aria-hidden><i /><i /><i /><i /></span>
    <span>{words[state]}{warning ? ` · ${warning}` : ""}</span>
    {slowFinish && onFinishNow && (
      <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={onFinishNow}>
        Done
      </button>
    )}
  </span>;
}
