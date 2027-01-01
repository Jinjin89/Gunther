import type { DeveloperSettings } from "@gunther/contracts";
import { useCallback, useEffect, useRef, useState } from "react";
import { knowledgeApi } from "../api";

const CHANGED = "gunther:developer-changed";

/** One desktop preference shared by Ask and the developer pane. */
export function useTraces() {
  const [saved, setSaved] = useState<DeveloperSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const version = useRef(0);
  const known = useRef<DeveloperSettings | null>(null);
  const publish = useCallback((next: DeveloperSettings | null) => {
    known.current = next;
    setSaved(next);
    setLoading(false);
  }, []);
  const reload = useCallback(async () => {
    const attempt = ++version.current;
    setLoading(true);
    try {
      const next = await knowledgeApi.developerSettings();
      if (version.current === attempt) publish(next);
    } catch {
      if (version.current === attempt) publish(null);
    }
  }, [publish]);
  useEffect(() => {
    const sync = (event: Event) => {
      const update = (event as CustomEvent<Partial<DeveloperSettings>>).detail;
      // A clear event only reports a count. It cannot establish the preference
      // while this consumer's first settings read is still pending.
      const traces = update?.traces ?? known.current?.traces;
      if (!update || traces === undefined) { void reload(); return; }
      version.current++;
      publish({ ...known.current, ...update, traces });
    };
    void reload();
    window.addEventListener(CHANGED, sync);
    return () => { version.current++; window.removeEventListener(CHANGED, sync); };
  }, [publish, reload]);
  const change = useCallback(async (traces: boolean) => {
    const next = await knowledgeApi.saveDeveloperSettings({ traces });
    window.dispatchEvent(new CustomEvent(CHANGED, { detail: next }));
    return next.traces;
  }, []);
  const clear = useCallback(async () => {
    const result = await knowledgeApi.clearDeveloperTraces();
    window.dispatchEvent(new CustomEvent(CHANGED, { detail: { traceCount: result.traceCount } }));
    return result;
  }, []);
  return { on: saved?.traces ?? false, loading, unavailable: !loading && !saved, traceCount: saved?.traceCount ?? 0, reload, clear, change };
}
