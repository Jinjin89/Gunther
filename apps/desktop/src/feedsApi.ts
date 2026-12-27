import type {
  FeedBridgeSettingsInput, FeedBridgeSettingsOut, FeedBridgeTestOut, FeedCategory,
  FeedItemImportInput, FeedItemImportOut, FeedItemsAskInput, FeedItemsAskOut, FeedItemsPageOut,
  FeedItemStateInput, FeedOpmlImportInput, FeedOpmlImportOut, FeedPreviewInput, FeedPreviewOut,
  FeedReaderOut, FeedRefreshOut, FeedSubscriptionInput, FeedSubscriptionOut, FeedSubscriptionUpdateInput,
} from "@gunther/contracts";
import { isWorkspaceIdentityMismatch, knowledgeApi, requestResponse } from "./api";

interface FeedItemsParams {
  tab?: "unread" | "saved" | "all";
  category?: FeedCategory;
  subscriptionId?: string;
  knowledgeBaseId?: string;
  q?: string;
  cursor?: string;
  limit?: number;
}

export { isWorkspaceIdentityMismatch as isFeedWorkspaceConflict };

export function announceFeeds(unread: number, detail?: {
  workspaceId?: string;
  newUnread?: number;
  refreshed?: boolean;
  arrivals?: Record<string, number>;
}) {
  window.dispatchEvent(new CustomEvent("gunther:feeds-updated", {
    detail: { ...detail, unread, newUnread: detail?.newUnread ?? 0 },
  }));
}

// The page owns the verified ID. Bootstrapping here could silently retarget a draft.
async function responseFor(workspaceId: string, path: string, method = "GET", body?: unknown) {
  if (!workspaceId) throw new Error("Connect to a workspace before using Feeds.");
  return requestResponse(path, { method, body: JSON.stringify(body), redirect: "error", cache: "no-store" }, {
    expectedWorkspaceId: workspaceId,
    jsonHeader: body !== undefined,
    logErrors: false,
    // Validation errors on credential forms can echo the submitted access key.
    errorDetails: !path.startsWith("/feeds/bridge"),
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

function query(params: FeedItemsParams & { dueOnly?: boolean }) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined) search.set(key, String(value));
  }
  return search.size ? `?${search}` : "";
}

// A due-only check does not satisfy a manual refresh of the same stream.
const refreshing = new Map<string, Promise<FeedRefreshOut>>();
function refresh(workspaceId: string, subscriptionId?: string, opts?: { dueOnly?: boolean; category?: FeedCategory }) {
  const suffix = query({
    ...(subscriptionId && { subscriptionId }),
    ...(opts?.dueOnly && { dueOnly: true }),
    ...(opts?.category && { category: opts.category }),
  });
  const key = JSON.stringify([workspaceId, suffix]);
  const running = refreshing.get(key);
  if (running) return running;
  const pending = json<FeedRefreshOut>(workspaceId, `/feeds/refresh${suffix}`, "POST")
    .finally(() => refreshing.delete(key));
  refreshing.set(key, pending);
  return pending;
}

// The settings endpoints require the same desktop workspace header as the desk.
async function bridge<T>(method: "GET" | "PUT" | "POST", workspaceId?: string, input?: FeedBridgeSettingsInput) {
  const id = workspaceId ?? (await knowledgeApi.workspaceBootstrap()).workspaceId;
  return json<T>(id, method === "POST" ? "/feeds/bridge/test" : "/feeds/bridge", method, input);
}

// Each state change must follow the last queued change to every item it touches.
const stateTails = new Map<string, Promise<{ updated: number }>>();
async function updateItemState(workspaceId: string, input: FeedItemStateInput) {
  const send = () => json<{ updated: number }>(workspaceId, "/feeds/items/state", "POST", input);
  if (input.state == null) return send();

  const keys = input.itemIds.map((id) => JSON.stringify([workspaceId, id]));
  const preceding = new Set(keys.map((key) => stateTails.get(key)).filter((tail) => tail !== undefined));
  const request = preceding.size ? Promise.allSettled(preceding).then((results) => {
    for (const result of results) {
      if (result.status === "rejected" && isWorkspaceIdentityMismatch(result.reason)) throw result.reason;
    }
    return send();
  }) : send();
  // Publish the whole chain before yielding so later batches also wait for queued writes.
  for (const key of keys) stateTails.set(key, request);
  try {
    return await request;
  } finally {
    for (const key of keys) {
      if (stateTails.get(key) === request) stateTails.delete(key);
    }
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
  loadReader: (workspaceId: string, itemId: string, expectedVersion?: string | null) =>
    json<FeedReaderOut>(workspaceId, `/feeds/items/${segment(itemId)}/reader`, "POST", { expectedVersion }),
  async loadImageBlob(workspaceId: string, itemId: string, url: string): Promise<Blob> {
    const response = await responseFor(workspaceId, `/feeds/items/${segment(itemId)}/image`, "POST", { url });
    return response.blob();
  },
  getBridgeSettings: (workspaceId?: string) => bridge<FeedBridgeSettingsOut>("GET", workspaceId),
  saveBridgeSettings: (input: FeedBridgeSettingsInput, workspaceId?: string) =>
    bridge<FeedBridgeSettingsOut>("PUT", workspaceId, input),
  testBridgeSettings: (input?: FeedBridgeSettingsInput, workspaceId?: string) =>
    bridge<FeedBridgeTestOut>("POST", workspaceId, input),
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

export const FEED_CHECK_MS = 5 * 60_000;
const WAKE_COOLDOWN_MS = 60_000;

/** The service owns cadence, manual-only streams and publisher retry windows. */
export async function refreshDueFeeds(workspaceId: string, signal: AbortSignal, lastAttempt: Map<string, number>) {
  if (signal.aborted) return;
  const now = Date.now();
  const last = lastAttempt.get(workspaceId);
  if (last !== undefined && now >= last && now - last < WAKE_COOLDOWN_MS) return;
  lastAttempt.set(workspaceId, now);
  const result = await feedsApi.refresh(workspaceId, undefined, { dueOnly: true });
  // Unchanged and failed polls still update stream status and retry times.
  const checked = result.refreshed > 0 || result.failed > 0;
  if (signal.aborted || !checked) return;
  const { counts } = await feedsApi.listItems(workspaceId, { limit: 1 });
  if (signal.aborted) return;
  const arrivals: Record<string, number> = {};
  for (const { subscriptionId, newUnread } of result.results) {
    if (newUnread > 0) arrivals[subscriptionId] = newUnread;
  }
  announceFeeds(counts.unread, { workspaceId, newUnread: result.newUnread, refreshed: true, arrivals });
}
