import type { FeedGroupOut } from "@gunther/contracts";
import { useCallback, useSyncExternalStore } from "react";
import { ApiRequestError } from "../../api";
import { feedsApi } from "../../feedsApi";
import { MODELS_CHANGED_EVENT } from "../../models/askModel";

type FeedChoice = { feeds: boolean; groupId: string | null };
export interface FeedsProps extends FeedChoice {
  available: boolean;
  groups: FeedGroupOut[];
  onChange: (next: FeedChoice) => void;
  requestScope: { feeds: true; feedGroupIds?: string[] } | { feeds: false };
}

interface WorkspaceFeeds {
  data: { subscribedCount: number; groups: FeedGroupOut[] } | null;
  failed: boolean;
  listeners: Set<() => void>;
}

const workspaces = new Map<string, WorkspaceFeeds>();
const choices = new Map<string, FeedChoice>();
const key = (workspaceId: string, scope: string) => `${workspaceId}::${scope}`;

async function readSources(workspaceId: string) {
  const [subscriptions, groups] = await Promise.all([
    feedsApi.listSubscriptions(workspaceId),
    feedsApi.listGroups(workspaceId).catch((error) => {
      // Paired devices can search all feeds but cannot see private groups.
      if (error instanceof ApiRequestError && error.status === 403) return [];
      throw error;
    }),
  ]);
  return { subscribedCount: subscriptions.filter((sub) => sub.enabled !== false).length, groups };
}

function load(workspaceId: string, keepCurrent = false) {
  const previous = workspaces.get(workspaceId);
  const entry: WorkspaceFeeds = {
    data: keepCurrent ? previous?.data ?? null : null, failed: false, listeners: previous?.listeners ?? new Set(),
  };
  workspaces.set(workspaceId, entry);
  if (previous?.data && !entry.data) entry.listeners.forEach((notify) => notify());
  void readSources(workspaceId).catch(() => null).then((data) => {
    if (workspaces.get(workspaceId) !== entry) return;
    entry.failed = !data;
    entry.data = data ?? { subscribedCount: 0, groups: [] };
    entry.listeners.forEach((notify) => notify());
  });
  return entry;
}

function refresh(event: Event) {
  const workspaceId = (event as CustomEvent<{ workspaceId?: string }>).detail?.workspaceId;
  const retry = event.type === "online" || event.type === MODELS_CHANGED_EVENT;
  for (const [id, entry] of workspaces) {
    if ((workspaceId && workspaceId !== id) || (retry && !entry.failed)) continue;
    // An unread-count refresh can keep the current scope. A source edit may have deleted it.
    if (entry.listeners.size) load(id, !entry.failed && event.type === "gunther:feeds-updated");
    else workspaces.delete(id);
  }
}

// The Feeds page can change subscriptions or groups while both composers are unmounted.
if (typeof window !== "undefined") {
  window.addEventListener("gunther:feeds-updated", refresh);
  window.addEventListener("gunther:feed-sources-updated", refresh);
  window.addEventListener("online", refresh);
  window.addEventListener(MODELS_CHANGED_EVENT, refresh);
}

function setChoice(workspaceId: string, scope: string, choice?: FeedChoice) {
  if (choice) choices.set(key(workspaceId, scope), choice);
  else choices.delete(key(workspaceId, scope));
  workspaces.get(workspaceId)?.listeners.forEach((notify) => notify());
}

export function transferAskFeedsScope(workspaceId: string, fromScopeKey: string, toScopeKey: string) {
  if (fromScopeKey === toScopeKey) return;
  const from = key(workspaceId, fromScopeKey);
  const choice = choices.get(from);
  choices.delete(from);
  setChoice(workspaceId, toScopeKey, choice);
}

export function resetAskFeedsScope(workspaceId: string, scopeKey: string) {
  setChoice(workspaceId, scopeKey);
}

export function __resetAskFeedsCacheForTest() {
  workspaces.clear();
  choices.clear();
}

export function useAskFeeds(scopeKey: string, workspaceId: string | null): FeedsProps & { ready: boolean } {
  const subscribe = useCallback((notify: () => void) => {
    if (!workspaceId) return () => {};
    const cached = workspaces.get(workspaceId);
    const { listeners } = cached && !cached.failed ? cached : load(workspaceId);
    listeners.add(notify);
    return () => { listeners.delete(notify); };
  }, [workspaceId]);
  const data = useSyncExternalStore(subscribe, () => workspaceId ? workspaces.get(workspaceId)?.data ?? null : null);
  const choice = useSyncExternalStore(subscribe, () => workspaceId ? choices.get(key(workspaceId, scopeKey)) ?? null : null);
  const available = (data?.subscribedCount ?? 0) > 0;
  const feeds = available && choice?.feeds !== false;
  const groups = data?.groups ?? [];
  const groupId = feeds ? groups.find((group) => group.id === choice?.groupId)?.id ?? null : null;
  return {
    ready: !!data, available, feeds, groups, groupId,
    onChange: (next) => { if (workspaceId) setChoice(workspaceId, scopeKey, next); },
    requestScope: feeds ? { feeds: true, ...(groupId && { feedGroupIds: [groupId] }) } : { feeds: false },
  };
}
