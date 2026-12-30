import type { SourceDetail } from "@gunther/contracts";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ApiRequestError, knowledgeApi } from "../api";

export interface UseSourceDetailOptions {
  sourceId: string | null;
  workspaceId?: string | null;
  initial?: SourceDetail | null;
  editing?: boolean;
}

export interface UseSourceDetailResult {
  source: SourceDetail | null;
  loading: boolean;
  error: string | null;
  notFound: boolean;
  setSource: React.Dispatch<React.SetStateAction<SourceDetail | null>>;
  refresh: () => Promise<SourceDetail | null>;
  retry: () => void;
}

const POLL_MS = 2_500;
const OPEN_ERROR = "This source could not be opened.";

/** Notify other views after this reader has already loaded or committed the source. */
export function announceSourceRefreshed(sourceId: string) {
  window.dispatchEvent(new CustomEvent("gunther:sources-updated", { detail: { refreshedSourceId: sourceId } }));
}

export function useSourceDetail({
  sourceId, workspaceId, initial, editing = false,
}: UseSourceDetailOptions): UseSourceDetailResult {
  const workspace = workspaceId ?? "";
  const key = useMemo(() => ({ sourceId, workspaceId: workspaceId ?? undefined }), [sourceId, workspace]);
  const seed = initial?.id === sourceId ? initial : null;
  type Snapshot = Pick<UseSourceDetailResult, "source" | "loading" | "error" | "notFound"> & { key: typeof key; seed: SourceDetail | null };
  const start = useMemo<Snapshot>(() => ({
    key, seed, source: seed, loading: key.sourceId !== null && !seed, error: null, notFound: false,
  }), [key, seed]);
  const [result, setResult] = useState<Snapshot | null>(null);
  const active = useRef<Snapshot | null>(null);
  const generation = useRef(0);
  const staleWhileEditing = useRef(false);
  const publish = useCallback((next: Snapshot) => {
    active.current = next;
    setResult(next);
  }, []);

  useLayoutEffect(() => {
    active.current = start;
    staleWhileEditing.current = false;
    setResult(null);
    return () => {
      active.current = null;
      generation.current += 1;
    };
  }, [start]);

  const setSource = useCallback<UseSourceDetailResult["setSource"]>((update) => {
    const current = active.current;
    if (!current || current.key !== key || key.sourceId === null) return;
    const next = typeof update === "function" ? update(current.source) : update;
    if (next === current.source || (next && next.id !== key.sourceId)) return;
    generation.current += 1;
    staleWhileEditing.current = false;
    publish({ ...current, source: next, loading: false, error: null, notFound: false });
  }, [key, publish]);

  const refresh = useCallback(async () => {
    const current = active.current;
    if (!current || current.key !== key || key.sourceId === null) return null;
    const run = ++generation.current;
    if (!current.loading) publish({ ...current, loading: true, error: null, notFound: false });
    try {
      const next = await knowledgeApi.source(key.sourceId, key.workspaceId);
      // A newer request, a local commit, or leaving and reopening this source wins.
      if (run !== generation.current) return null;
      if (next.id !== key.sourceId) throw new Error(OPEN_ERROR);
      publish({ ...current, source: next, loading: false, error: null, notFound: false });
      return next;
    } catch (reason) {
      if (run !== generation.current) return null;
      const notFound = reason instanceof ApiRequestError && reason.status === 404;
      const error = reason instanceof Error ? reason.message : OPEN_ERROR;
      publish({ ...current, source: notFound ? null : current.source, loading: false, error, notFound });
      throw reason;
    }
  }, [key, publish]);

  const retry = useCallback(() => { void refresh().catch(() => undefined); }, [refresh]);
  useEffect(() => {
    if (sourceId !== null && !seed) retry();
  }, [sourceId, seed, retry]);

  useLayoutEffect(() => {
    if (key.sourceId === null) return;
    // Preserve the editor's base revision and catch up once when the reader returns.
    const current = active.current;
    if (editing && current?.source && current.loading) {
      generation.current += 1;
      staleWhileEditing.current = true;
      publish({ ...current, loading: false });
    } else if (!editing && staleWhileEditing.current) {
      staleWhileEditing.current = false;
      retry();
    }
    const onSourcesUpdated = (event: Event) => {
      if (event instanceof CustomEvent && event.detail?.refreshedSourceId === key.sourceId) return;
      if (editing) staleWhileEditing.current = true;
      else retry();
    };
    window.addEventListener("gunther:sources-updated", onSourcesUpdated);
    return () => window.removeEventListener("gunther:sources-updated", onSourcesUpdated);
  }, [editing, key, publish, retry]);

  // Hide the last source during the render before the new selection's effects run.
  const snapshot = result?.key === key && result.seed === seed ? result : start;
  const { source, loading, error, notFound } = snapshot;
  useEffect(() => {
    if (editing || loading || !source || (!source.recordingDurationPending
      && source.analysis?.state !== "queued" && source.analysis?.state !== "running")) return;
    // Each settled request schedules the next poll, including transient failures.
    const scheduled = generation.current;
    const timer = window.setTimeout(() => {
      if (scheduled !== generation.current) return;
      void refresh().then((next) => {
        if (next && next.assertionCount !== source.assertionCount) {
          window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
        }
      }).catch(() => undefined);
    }, POLL_MS);
    return () => window.clearTimeout(timer);
  }, [editing, snapshot, refresh]);

  return { source, loading: loading && !source, error, notFound, setSource, refresh, retry };
}
