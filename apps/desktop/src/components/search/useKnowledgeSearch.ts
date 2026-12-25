import type { HomeSearchKind, HomeSearchResponse } from "@gunther/contracts";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiRequestError, knowledgeApi } from "../../api";

export interface SubmittedSearch {
  query: string;
  baseIds: string[];
  kind: HomeSearchKind;
}

export function useKnowledgeSearch(onWorkspaceConflict?: () => void) {
  const [submitted, setSubmitted] = useState<SubmittedSearch | null>(null);
  const [response, setResponse] = useState<HomeSearchResponse | null>(null);
  const [searching, setSearching] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const generation = useRef(0);
  const request = useRef<AbortController | null>(null);

  const abort = useCallback(() => {
    generation.current += 1;
    request.current?.abort();
    request.current = null;
  }, []);
  useEffect(() => abort, [abort]);

  const reset = useCallback(() => {
    abort();
    setSubmitted(null);
    setResponse(null);
    setSearching(false);
    setError(null);
  }, [abort]);

  const run = useCallback(async (query: string, baseIds: string[], kind: HomeSearchKind = "all", workspaceId?: string) => {
    const needle = query.trim();
    if (!needle) return reset();
    abort();
    const id = generation.current;
    const controller = new AbortController();
    request.current = controller;
    const { signal } = controller;
    const isCurrent = () => generation.current === id && !signal.aborted;
    setSubmitted({ query: needle, baseIds, kind });
    // The list is replaced for each request. SearchResults keeps just the
    // unchanged facets mounted while the next page of hits is loading.
    setResponse(null);
    setSearching(true);
    setError(null);
    try {
      const results = await knowledgeApi.homeSearch(needle, {
        kind, knowledgeBaseIds: baseIds, signal, ...(workspaceId ? { expectedWorkspaceId: workspaceId } : {}),
      });
      if (isCurrent()) setResponse(results);
    } catch (reason) {
      if (!isCurrent()) return;
      if (reason instanceof ApiRequestError && reason.status === 409 && onWorkspaceConflict) {
        reset();
        onWorkspaceConflict();
        return;
      }
      setError(reason instanceof Error ? reason.message : "Your workspace could not be searched.");
    } finally {
      if (isCurrent()) {
        request.current = null;
        setSearching(false);
      }
    }
  }, [abort, onWorkspaceConflict, reset]);

  return { submitted, response, searching, error, run, reset };
}
