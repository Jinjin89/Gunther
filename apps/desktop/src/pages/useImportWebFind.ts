import type { ConversationCitation, SearchedHit } from "@gunther/contracts";
import { useEffect, useMemo, useRef, useState } from "react";
import { ApiRequestError, knowledgeApi } from "../api";
import { safeExternalUrl } from "../components/feeds/feedLinks";
import { feedsApi } from "../feedsApi";
import type { SourceUpdate } from "../trash/trash";

export interface WebFind {
  title: string;
  url?: string | null | undefined;
  librarySourceId?: string | null | undefined;
  feedItemId?: string | null | undefined;
  feedVersion?: string | null | undefined;
}

type ImportState = { status: "idle" | "importing" }
  | { status: "imported"; sourceId: string }
  | { status: "error"; message: string };

export interface WebFindImports {
  status: (find: WebFind) => ImportState;
  importOne: (find: WebFind) => Promise<void>;
  importAll: (finds: WebFind[]) => Promise<void>;
  openSource: (id: string) => void;
  batching: boolean;
  busy: boolean;
}

export function webFindOf(item: ConversationCitation | SearchedHit): WebFind {
  const cited = "sourceTitle" in item;
  const find = { title: cited ? item.sourceTitle : item.title, url: item.url, librarySourceId: item.librarySourceId };
  if (item.kind !== "feed") return find;
  const version = cited ? item.sourceMetadata?.feedVersion : item.feedVersion;
  return { ...find, feedItemId: item.feedItemId, feedVersion: typeof version === "string" ? version : undefined };
}

export function webFindKey(url: WebFind["url"]): string | null {
  const link = safeExternalUrl(url);
  if (!link) return null;
  link.hash = "";
  return link.href;
}

export function externalFindKey(find: WebFind): string | null {
  if (!find.feedItemId) return webFindKey(find.url);
  const item = `feed:${find.feedItemId}`;
  return find.feedVersion ? `${item}:${find.feedVersion}` : item;
}

/** Library and Inbox saves use the cited item first. Only a pruned item can fall back to its public page. */
export async function captureExternalFind(
  find: WebFind, workspaceId: string | null | undefined, knowledgeBaseId: string | null, clientCaptureId?: string,
) {
  if (find.feedItemId) {
    if (!workspaceId) throw new Error("Connect to a workspace before saving a feed item.");
    try {
      return await feedsApi.importItem(workspaceId, find.feedItemId, {
        knowledgeBaseId, ...(find.feedVersion ? { expectedVersion: find.feedVersion } : {}),
      });
    } catch (reason) {
      if (!(reason instanceof ApiRequestError) || reason.status !== 404) throw reason;
    }
  }
  if (!find.url || !webFindKey(find.url)) throw new Error("This item is no longer available.");
  // webCaptureSchema limits titles to 160 UTF-16 units. Keep a final surrogate pair intact.
  const text = find.title.trim();
  const title = text.slice(0, (text.codePointAt(159) ?? 0) > 0xffff ? 159 : 160);
  const result = await knowledgeApi.captureWeb({
    url: find.url, ...(title ? { title } : {}), ...(knowledgeBaseId ? { knowledgeBaseId } : {}),
    clientCaptureId: clientCaptureId ?? crypto.randomUUID(),
  }, workspaceId ?? undefined);
  return { sourceId: result.importResult.source.id, note: result.note };
}

export function useImportWebFind({ baseId, workspaceId, finds, onNotify, onOpenSource }: {
  baseId: string | undefined;
  workspaceId: string | null | undefined;
  finds: WebFind[];
  onNotify: ((message: string) => void) | undefined;
  onOpenSource: ((id: string) => void) | undefined;
}): WebFindImports | undefined {
  const [entries, setEntries] = useState(new Map<string, ImportState>());
  const current = useRef(entries);
  const [batching, setBatching] = useState(false);
  const batchInFlight = useRef(false);
  const sourceChanges = useRef(0);
  const trashedAt = useRef(new Map<string, number>());
  const liveMatches = useMemo(() => {
    const matches = new Map<string, string>();
    for (const find of finds) {
      const key = externalFindKey(find);
      if (key && find.librarySourceId) matches.set(key, find.librarySourceId);
    }
    return matches;
  }, [finds]);

  useEffect(() => {
    if (!baseId) return;
    const refresh = (event: Event) => {
      const sourceId = (event as CustomEvent<SourceUpdate>).detail?.trashedSourceId;
      if (!sourceId) return;
      trashedAt.current.set(sourceId, ++sourceChanges.current);
      const remaining = new Map([...current.current].filter(([, entry]) =>
        entry.status !== "imported" || entry.sourceId !== sourceId));
      if (remaining.size === current.current.size) return;
      current.current = remaining;
      setEntries(remaining);
    };
    window.addEventListener("gunther:sources-updated", refresh);
    return () => window.removeEventListener("gunther:sources-updated", refresh);
  }, [baseId]);

  if (!baseId || !onOpenSource) return undefined;

  const statusOf = (find: WebFind, saved: ReadonlyMap<string, ImportState>): ImportState => {
    const key = externalFindKey(find);
    const entry = key ? saved.get(key) : undefined;
    const sourceId = find.librarySourceId ?? (key ? liveMatches.get(key) : undefined);
    return sourceId ? { status: "imported", sourceId } : entry ?? { status: "idle" };
  };
  const update = (key: string, status: ImportState) => {
    current.current = new Map(current.current).set(key, status);
    setEntries(current.current);
  };
  const capture = async (find: WebFind) => {
    const key = externalFindKey(find);
    const prior = statusOf(find, current.current);
    if (!key || prior.status === "importing" || prior.status === "imported") return;
    const startedAt = sourceChanges.current;
    update(key, { status: "importing" });
    try {
      const { sourceId, note } = await captureExternalFind(find, workspaceId, baseId);
      update(key, (trashedAt.current.get(sourceId) ?? 0) > startedAt
        ? { status: "idle" } : { status: "imported", sourceId });
      window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
      if (note) onNotify?.(note);
    } catch (reason) {
      update(key, { status: "error", message: reason instanceof Error ? reason.message : "The item could not be added." });
    }
  };
  const loading = (saved: ReadonlyMap<string, ImportState>) => [...saved.values()].some((entry) => entry.status === "importing");
  return {
    status: (find) => statusOf(find, entries),
    openSource: onOpenSource,
    batching,
    busy: batching || loading(entries),
    importOne: async (find) => { if (!batchInFlight.current) await capture(find); },
    importAll: async (pending) => {
      if (batchInFlight.current || loading(current.current)) return;
      batchInFlight.current = true;
      setBatching(true);
      try {
        for (const find of pending) await capture(find);
      } finally {
        batchInFlight.current = false;
        setBatching(false);
      }
    },
  };
}
