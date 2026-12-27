import type {
  FeedItemImportInput, FeedItemImportOut, FeedItemsAskInput, FeedItemsAskOut, FeedItemsPageOut,
  FeedItemStateInput, FeedOpmlImportInput, FeedOpmlImportOut, FeedPreviewInput, FeedPreviewOut,
  FeedRefreshOut, FeedSubscriptionInput, FeedSubscriptionOut, FeedSubscriptionUpdateInput,
} from "@gunther/contracts";
import { ApiRequestError, requestResponse } from "./api";

interface FeedItemsParams {
  tab?: "unread" | "saved" | "all";
  subscriptionId?: string;
  knowledgeBaseId?: string;
  q?: string;
  cursor?: string;
  limit?: number;
}

export function isFeedWorkspaceConflict(reason: unknown) {
  return reason instanceof ApiRequestError && reason.status === 409 && reason.message === "Workspace identity changed";
}

export function announceFeeds(unread: number) {
  window.dispatchEvent(new CustomEvent("gunther:feeds-updated", { detail: { unread } }));
}

// The page owns the verified ID. Bootstrapping here could silently retarget a draft.
async function responseFor(workspaceId: string, path: string, method = "GET", body?: unknown) {
  if (!workspaceId) throw new Error("Connect to a workspace before using Feeds.");
  return requestResponse(path, { method, body: JSON.stringify(body), redirect: "error", cache: "no-store" }, {
    expectedWorkspaceId: workspaceId,
    jsonHeader: body !== undefined,
    logErrors: false,
  });
}

async function json<T>(workspaceId: string, path: string, method = "GET", body?: unknown): Promise<T> {
  const response = await responseFor(workspaceId, path, method, body);
  return response.json() as Promise<T>;
}

function segment(id: string) {
  if (!id || id === "." || id === ".." || /[/\\]/.test(id)) throw new Error("Invalid feed resource ID.");
  return encodeURIComponent(id);
}

function query(params: FeedItemsParams) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined) search.set(key, String(value));
  }
  return search.size ? `?${search}` : "";
}

// Manual checks and automatic checks for the same stream share one network request.
const refreshing = new Map<string, Promise<FeedRefreshOut>>();
function refresh(workspaceId: string, subscriptionId?: string) {
  const key = JSON.stringify([workspaceId, subscriptionId]);
  const running = refreshing.get(key) ?? refreshing.get(JSON.stringify([workspaceId, null]));
  if (running) return running;
  const path = "/feeds/refresh" + (subscriptionId ? query({ subscriptionId }) : "");
  const pending = json<FeedRefreshOut>(workspaceId, path, "POST").finally(() => refreshing.delete(key));
  refreshing.set(key, pending);
  return pending;
}

// The state endpoint sets the requested value unconditionally. Only an earlier
// read of the same item can overwrite a later dismissal. Leave bookmarks,
// imports and other rows independent, even across visits to the desk.
const reads = new Map<string, Promise<{ updated: number }>>();
async function updateItemState(workspaceId: string, input: FeedItemStateInput) {
  const keys = input.itemIds.map((id) => JSON.stringify([workspaceId, id]));
  if (input.state === "dismissed") {
    const preceding = keys.map((key) => reads.get(key)).filter((request) => request !== undefined);
    if (preceding.length) {
      for (const result of await Promise.allSettled(preceding)) {
        if (result.status === "rejected" && isFeedWorkspaceConflict(result.reason)) throw result.reason;
      }
    }
  }
  const request = json<{ updated: number }>(workspaceId, "/feeds/items/state", "POST", input);
  if (input.state !== "read") return request;
  for (const key of keys) reads.set(key, request);
  try {
    return await request;
  } finally {
    for (const key of keys) if (reads.get(key) === request) reads.delete(key);
  }
}

export const feedsApi = {
  listSubscriptions: (workspaceId: string) => json<FeedSubscriptionOut[]>(workspaceId, "/feeds"),
  preview: (workspaceId: string, input: FeedPreviewInput) =>
    json<FeedPreviewOut>(workspaceId, "/feeds/preview", "POST", input),
  subscribe: (workspaceId: string, input: FeedSubscriptionInput) =>
    json<FeedSubscriptionOut>(workspaceId, "/feeds", "POST", input),
  updateSubscription: (workspaceId: string, id: string, input: FeedSubscriptionUpdateInput) =>
    json<FeedSubscriptionOut>(workspaceId, `/feeds/${segment(id)}`, "PATCH", input),
  async deleteSubscription(workspaceId: string, id: string): Promise<void> {
    await responseFor(workspaceId, `/feeds/${segment(id)}`, "DELETE");
  },
  refresh,
  listItems: (workspaceId: string, params: FeedItemsParams = {}) =>
    json<FeedItemsPageOut>(workspaceId, `/feeds/items${query(params)}`),
  updateItemState,
  importItem: (workspaceId: string, itemId: string, input: FeedItemImportInput) =>
    json<FeedItemImportOut>(workspaceId, `/feeds/items/${segment(itemId)}/import`, "POST", input),
  prepareAsk: (workspaceId: string, input: FeedItemsAskInput) =>
    json<FeedItemsAskOut>(workspaceId, "/feeds/items/ask", "POST", input),
  importOpml: (workspaceId: string, input: FeedOpmlImportInput) =>
    json<FeedOpmlImportOut>(workspaceId, "/feeds/opml/import", "POST", input),
  async exportOpml(workspaceId: string): Promise<string> {
    return (await responseFor(workspaceId, "/feeds/opml/export")).text();
  },
};

export const FEED_CHECK_MS = 15 * 60_000;

/** Check the local schedule on wake. A failed poll may retry at the next interval,
 * but rapid visibility changes must never keep contacting the same publisher. */
export async function refreshDueFeeds(workspaceId: string, signal: AbortSignal, lastAttempt: Map<string, number>) {
  if (signal.aborted) return;
  const streams = await feedsApi.listSubscriptions(workspaceId);
  const cutoff = Date.now() - FEED_CHECK_MS;
  for (const [id, time] of lastAttempt) if (time <= cutoff) lastAttempt.delete(id);
  let refreshed = false;
  for (const stream of streams) {
    if (signal.aborted) return;
    if (!stream.enabled || stream.refreshIntervalMinutes <= 0 || lastAttempt.has(stream.id)) continue;
    // A list imported from OPML has never been checked. Its first refresh is manual.
    if (!stream.lastFetchedAt && stream.lastStatus === "idle") continue;
    const now = Date.now();
    if (stream.lastFetchedAt && now - Date.parse(stream.lastFetchedAt) < stream.refreshIntervalMinutes * 60_000) continue;
    lastAttempt.set(stream.id, now);
    try {
      await feedsApi.refresh(workspaceId, stream.id);
      refreshed = true;
    } catch (reason) {
      // A deleted subscription must not prevent the other due streams from refreshing.
      if (isFeedWorkspaceConflict(reason)) throw reason;
      if (!(reason instanceof ApiRequestError)) break;
    }
  }
  if (refreshed && !signal.aborted) {
    const { counts } = await feedsApi.listItems(workspaceId, { limit: 1 });
    if (!signal.aborted) announceFeeds(counts.unread);
  }
}
