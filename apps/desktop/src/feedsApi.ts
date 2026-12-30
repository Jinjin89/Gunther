import type {
  FeedArticleTranslationInput, FeedBridgeSettingsInput, FeedBridgeSettingsOut, FeedBridgeTestOut,
  FeedCardTranslationBatchInput, FeedCardTranslationBatchOut, FeedCatalogOut, FeedCategory, FeedDomain, FeedExportOut,
  FeedGroupBriefInput, FeedGroupBriefOut, FeedGroupCreateInput, FeedGroupOut, FeedGroupTriageInput,
  FeedGroupTriageOut, FeedGroupUpdateInput,
  FeedImportCommitInput, FeedImportCommitOut, FeedImportPreviewInput, FeedImportPreviewOut,
  FeedItemImportInput, FeedItemImportOut, FeedItemsAskInput, FeedItemsAskOut, FeedItemsPageOut,
  FeedItemStateInput, FeedOpmlImportInput, FeedOpmlImportOut, FeedPreviewInput, FeedPreviewOut,
  FeedLanguage, FeedPreferencesInput, FeedPreferencesOut, FeedReaderInput, FeedReaderOut, FeedRefreshOut,
  FeedSetupPlanInput, FeedSetupPlanOut,
  FeedSubscriptionInput, FeedSubscriptionOut, FeedSubscriptionUpdateInput, FeedTargetLanguage, FeedTranslationOut,
} from "@gunther/contracts";
import { isWorkspaceIdentityMismatch, knowledgeApi, requestResponse } from "./api";

interface FeedItemsParams {
  tab?: "unread" | "saved" | "all";
  language?: FeedLanguage;
  domain?: FeedDomain;
  targetLanguage?: FeedTargetLanguage;
  category?: FeedCategory;
  subscriptionId?: string;
  groupId?: string;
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
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

// A source edit can finish after the Feeds page unmounts, without changing unread counts.
async function writeSources<T = void>(workspaceId: string, path: string, method: "POST" | "PATCH" | "DELETE", body?: unknown) {
  const result = await json<T>(workspaceId, path, method, body);
  window.dispatchEvent(new CustomEvent("gunther:feed-sources-updated", { detail: { workspaceId } }));
  return result;
}

function readHeaderCount(response: Response, name: string): number {
  const raw = response.headers?.get(name);
  if (!raw) return 0;
  const parsed = Number.parseInt(raw, 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
}

async function readExport(response: Response): Promise<FeedExportOut> {
  const content = await response.text();
  return {
    content,
    omittedCount: readHeaderCount(response, "X-Gunther-Export-Omitted"),
    redactedCount: readHeaderCount(response, "X-Gunther-Export-Redacted"),
  };
}

function segment(id: string) {
  if (!id || id === "." || id === ".." || /[/\\]/.test(id)) throw new Error("Invalid feed resource ID.");
  return encodeURIComponent(id);
}

function query(params: FeedItemsParams & { dueOnly?: boolean; scope?: "card" | "article"; source?: "feed" | "reader" }) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined) search.set(key, String(value));
  }
  return search.size ? `?${search}` : "";
}

// A due-only check does not satisfy a manual refresh of the same stream.
const refreshing = new Map<string, Promise<FeedRefreshOut>>();
function refresh(
  workspaceId: string,
  subscriptionId?: string,
  opts?: { dueOnly?: boolean; category?: FeedCategory; groupId?: string },
) {
  const suffix = query({
    ...(subscriptionId && { subscriptionId }),
    ...(opts?.dueOnly && { dueOnly: true }),
    ...(opts?.category && { category: opts.category }),
    ...(opts?.groupId && { groupId: opts.groupId }),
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
async function settings<T>(path: string, method: "GET" | "PUT" | "POST", workspaceId?: string, input?: unknown) {
  const id = workspaceId ?? (await knowledgeApi.workspaceBootstrap()).workspaceId;
  return json<T>(id, path, method, input);
}

// The desk and Settings can mount independently while another view is still saving.
const preferenceTails = new Map<string, Promise<FeedPreferencesOut>>();
async function preferences(workspaceId?: string, input?: FeedPreferencesInput) {
  const id = workspaceId ?? (await knowledgeApi.workspaceBootstrap()).workspaceId;
  const send = () => json<FeedPreferencesOut>(id, "/feeds/preferences", input ? "PUT" : "GET", input);
  const previous = preferenceTails.get(id);
  const request = previous ? previous.then(send, (reason) => {
    if (isWorkspaceIdentityMismatch(reason)) throw reason;
    return send();
  }) : send();
  preferenceTails.set(id, request);
  try {
    return await request;
  } finally {
    if (preferenceTails.get(id) === request) preferenceTails.delete(id);
  }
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
  getCatalog: (workspaceId: string) => json<FeedCatalogOut>(workspaceId, "/feeds/catalog"),
  getPreferences: (workspaceId?: string) => preferences(workspaceId),
  savePreferences: (input: FeedPreferencesInput, workspaceId?: string) => preferences(workspaceId, input),
  translateCards: (workspaceId: string, input: FeedCardTranslationBatchInput) =>
    json<FeedCardTranslationBatchOut>(workspaceId, "/feeds/items/translations", "POST", input),
  translateArticle: (workspaceId: string, itemId: string, input: FeedArticleTranslationInput) =>
    json<FeedTranslationOut>(workspaceId, `/feeds/items/${segment(itemId)}/translation`, "POST", input),
  getCachedTranslation: (workspaceId: string, itemId: string, params: {
    scope: FeedTranslationOut["scope"]; targetLanguage: FeedTargetLanguage; source?: "feed" | "reader";
  }) => json<FeedTranslationOut>(workspaceId, `/feeds/items/${segment(itemId)}/translation${query(params)}`),
  listSubscriptions: (workspaceId: string) => json<FeedSubscriptionOut[]>(workspaceId, "/feeds"),
  listGroups: (workspaceId: string) => json<FeedGroupOut[]>(workspaceId, "/feeds/groups"),
  createGroup: (workspaceId: string, input: FeedGroupCreateInput) =>
    writeSources<FeedGroupOut>(workspaceId, "/feeds/groups", "POST", input),
  updateGroup: (workspaceId: string, id: string, input: FeedGroupUpdateInput) =>
    writeSources<FeedGroupOut>(workspaceId, `/feeds/groups/${segment(id)}`, "PATCH", input),
  deleteGroup: (workspaceId: string, id: string) =>
    writeSources(workspaceId, `/feeds/groups/${segment(id)}`, "DELETE"),
  getGroupBrief: (workspaceId: string, groupId: string, language: FeedTargetLanguage) =>
    json<FeedGroupBriefOut | null>(
      workspaceId,
      `/feeds/groups/${segment(groupId)}/brief?language=${encodeURIComponent(language)}`,
    ),
  generateGroupBrief: (workspaceId: string, groupId: string, input: FeedGroupBriefInput) =>
    json<FeedGroupBriefOut>(workspaceId, `/feeds/groups/${segment(groupId)}/brief`, "POST", input),
  draftSetupPlan: (workspaceId: string, input: FeedSetupPlanInput) =>
    json<FeedSetupPlanOut>(workspaceId, "/feeds/setup-plan", "POST", input),
  triageGroupItems: (workspaceId: string, groupId: string, input: FeedGroupTriageInput) =>
    json<FeedGroupTriageOut>(workspaceId, `/feeds/groups/${segment(groupId)}/triage`, "POST", input),
  preview: (workspaceId: string, input: FeedPreviewInput) =>
    json<FeedPreviewOut>(workspaceId, "/feeds/preview", "POST", input),
  subscribe: (workspaceId: string, input: FeedSubscriptionInput) =>
    writeSources<FeedSubscriptionOut>(workspaceId, "/feeds", "POST", input),
  updateSubscription: (workspaceId: string, id: string, input: FeedSubscriptionUpdateInput) =>
    writeSources<FeedSubscriptionOut>(workspaceId, `/feeds/${segment(id)}`, "PATCH", input),
  deleteSubscription: (workspaceId: string, id: string) =>
    writeSources(workspaceId, `/feeds/${segment(id)}`, "DELETE"),
  refresh,
  listItems: (workspaceId: string, params: FeedItemsParams = {}) =>
    json<FeedItemsPageOut>(workspaceId, `/feeds/items${query(params)}`),
  loadReader: (workspaceId: string, itemId: string, expectedVersion?: string | null, opts?: Omit<FeedReaderInput, "expectedVersion">) =>
    json<FeedReaderOut>(workspaceId, `/feeds/items/${segment(itemId)}/reader`, "POST", { ...opts, expectedVersion }),
  async loadImageBlob(workspaceId: string, itemId: string, url: string): Promise<Blob> {
    const response = await responseFor(workspaceId, `/feeds/items/${segment(itemId)}/image`, "POST", { url });
    return response.blob();
  },
  getBridgeSettings: (workspaceId?: string) => settings<FeedBridgeSettingsOut>("/feeds/bridge", "GET", workspaceId),
  saveBridgeSettings: (input: FeedBridgeSettingsInput, workspaceId?: string) =>
    settings<FeedBridgeSettingsOut>("/feeds/bridge", "PUT", workspaceId, input),
  testBridgeSettings: (input?: FeedBridgeSettingsInput, workspaceId?: string) =>
    settings<FeedBridgeTestOut>("/feeds/bridge/test", "POST", workspaceId, input),
  updateItemState,
  importItem: (workspaceId: string, itemId: string, input: FeedItemImportInput) =>
    json<FeedItemImportOut>(workspaceId, `/feeds/items/${segment(itemId)}/import`, "POST", input),
  prepareAsk: (workspaceId: string, input: FeedItemsAskInput) =>
    json<FeedItemsAskOut>(workspaceId, "/feeds/items/ask", "POST", input),
  importOpml: (workspaceId: string, input: FeedOpmlImportInput) =>
    writeSources<FeedOpmlImportOut>(workspaceId, "/feeds/opml/import", "POST", input),
  previewPackImport: (workspaceId: string, input: FeedImportPreviewInput) =>
    json<FeedImportPreviewOut>(workspaceId, "/feeds/import/preview", "POST", input),
  importPack: (workspaceId: string, input: FeedImportCommitInput) =>
    writeSources<FeedImportCommitOut>(workspaceId, "/feeds/import", "POST", input),
  async exportPack(workspaceId: string, groupId?: string): Promise<FeedExportOut> {
    const suffix = groupId ? `?groupId=${encodeURIComponent(groupId)}` : "";
    return readExport(await responseFor(workspaceId, `/feeds/pack/export${suffix}`));
  },
  async exportOpml(workspaceId: string, groupId?: string): Promise<FeedExportOut> {
    const suffix = groupId ? `?groupId=${encodeURIComponent(groupId)}` : "";
    return readExport(await responseFor(workspaceId, `/feeds/opml/export${suffix}`));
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
