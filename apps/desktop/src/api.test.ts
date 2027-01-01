// @vitest-environment jsdom
import "./test/setup";
import type { CreationTurn, WorkPlan, WorkPlanPatch } from "@gunther/contracts";
import { afterEach, beforeEach, describe, expect, expectTypeOf, it, vi } from "vitest";
import { AnswerStoppedError, AnswerStreamError, ApiRequestError, knowledgeApi, OutputStoppedError, recordingAssetUrl, recordingSocketUrl, ServiceUnavailableError, sourceAssetUrl } from "./api";
import { ACTIVITY_CHANGED_EVENT } from "./activity/events";
import { RunStreamError } from "./sse";

const response = (data: unknown, status = 200): Response => ({
  ok: status >= 200 && status < 300,
  status,
  json: vi.fn().mockResolvedValue(data),
} as unknown as Response);

const events = (...blocks: Array<[string, unknown]>) => new ReadableStream<Uint8Array>({
  start(controller) {
    const encoder = new TextEncoder();
    for (const [name, data] of blocks) controller.enqueue(encoder.encode(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`));
    controller.close();
  },
});
const stream = (body: ReadableStream<Uint8Array>) => new Response(body);

describe("desktop knowledge API contract", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(response({}));
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("accepts disabled speech roles without streaming or language options", async () => {
    const roles = { recording: { model: null, disabled: true }, dictation: { model: "voice", check_again: true } };
    await knowledgeApi.saveSpeechRoles(roles, []);
    expect(fetchMock).toHaveBeenCalledWith("/api/settings/speech/roles", expect.objectContaining({
      method: "PUT", body: JSON.stringify({ roles, vocabulary: [] }),
    }));
  });

  it("restricts Developer filters to states accepted by the service", async () => {
    expectTypeOf(knowledgeApi.developerJobsPage).parameter(0).toEqualTypeOf<
      "queued" | "running" | "done" | "failed" | null | undefined
    >();
    await knowledgeApi.developerJobsPage("done");
    await knowledgeApi.developerJobsPage(null);
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/developer/jobs?state=done", "/api/developer/jobs",
    ]);
  });

  it("encodes Inbox filters and keeps credentials out of web URLs", async () => {
    fetchMock.mockResolvedValueOnce(response([]));

    await knowledgeApi.inbox({ state: "needs_review", itemType: "quick_note" });

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/inbox?state=needs_review&itemType=quick_note");
    expect(url).not.toContain("token=");
    expect(init.method).toBeUndefined();
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/json");
  });

  it("explains an unreachable service but keeps cancellations distinguishable", async () => {
    fetchMock.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await expect(knowledgeApi.inbox()).rejects.toBeInstanceOf(ServiceUnavailableError);

    const abort = new DOMException("The operation was aborted.", "AbortError");
    fetchMock.mockRejectedValueOnce(abort);
    await expect(knowledgeApi.inbox()).rejects.toBe(abort);
  });

  it("scopes knowledge search to encoded library identifiers", async () => {
    fetchMock.mockResolvedValue(response([]));

    await knowledgeApi.search("marker & genes");
    await knowledgeApi.search("marker", 40, ["biology", "lab/notes"]);

    expect(fetchMock.mock.calls[0]?.[0]).toBe("/api/search?q=marker%20%26%20genes&limit=20");
    expect(fetchMock.mock.calls[1]?.[0]).toBe("/api/search?q=marker&limit=40&knowledgeBaseId=biology&knowledgeBaseId=lab%2Fnotes");
  });

  it("loads the Home summary for the requested workspace and forwards cancellation", async () => {
    const { signal } = new AbortController();
    await knowledgeApi.homeSummary("wsp_primary", signal);

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/home/summary");
    expect(init.method ?? "GET").toBe("GET");
    expect(init.signal).toBe(signal);
    expect(new Headers(init.headers).get("X-Gunther-Workspace-Id")).toBe("wsp_primary");
  });

  it("encodes the Home query and each library with the requested facet, limit and workspace", async () => {
    const { signal } = new AbortController();
    await knowledgeApi.homeSearch("cells & genes+");
    await knowledgeApi.homeSearch("C# / 细胞", {
      kind: "key_result", limit: 12, knowledgeBaseIds: ["lab/notes", "a&b"], expectedWorkspaceId: "wsp_secondary", signal,
    });

    expect(fetchMock.mock.calls[0]?.[0]).toBe("/api/home/search?q=cells%20%26%20genes%2B&kind=all&limit=24");
    const [url, init] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(url).toBe("/api/home/search?q=C%23%20%2F%20%E7%BB%86%E8%83%9E&kind=key_result&limit=12&knowledgeBaseId=lab%2Fnotes&knowledgeBaseId=a%26b");
    expect(init.method ?? "GET").toBe("GET");
    expect(init.signal).toBe(signal);
    expect(new Headers(init.headers).get("X-Gunther-Workspace-Id")).toBe("wsp_secondary");
  });

  it("binds the Home conversation, streams, brief, evidence and filing to the same workspace", async () => {
    const workspaceId = "wsp_home";
    const { signal } = new AbortController();
    const payload = { content: "What changed?", knowledgeBaseIds: ["field"], expectedKnowledgeBaseId: "@home" };
    await knowledgeApi.createSession("@home", { selectedSourceIds: [] }, workspaceId);
    await knowledgeApi.session("chat/1", workspaceId);
    fetchMock.mockResolvedValueOnce(stream(events(["done", { assistantMessage: { id: "answer" } }])));
    await knowledgeApi.sendMessageStream("chat/1", payload, vi.fn(), signal, workspaceId);
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
    await expect(knowledgeApi.followAnswer("chat/1", vi.fn(), signal, workspaceId)).resolves.toBeNull();
    await knowledgeApi.stopAnswer("chat/1", workspaceId);
    await knowledgeApi.refreshBrief("chat/1", workspaceId);
    await knowledgeApi.editBrief("chat/1", { goal: "Compare sites", constraints: [], settled: [], open: [] }, workspaceId);
    await knowledgeApi.keyResults("field", signal, undefined, workspaceId);
    await knowledgeApi.fileSession("chat/1", "field", workspaceId);

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/knowledge-bases/%40home/sessions", "/api/sessions/chat%2F1",
      "/api/sessions/chat%2F1/messages/stream", "/api/sessions/chat%2F1/answer/stream",
      "/api/sessions/chat%2F1/answer/stop", "/api/sessions/chat%2F1/brief/refresh",
      "/api/sessions/chat%2F1/brief", "/api/knowledge-bases/field/key-results", "/api/sessions/chat%2F1/file",
    ]);
    for (const [, init] of fetchMock.mock.calls) {
      expect(new Headers(init.headers).get("X-Gunther-Workspace-Id")).toBe(workspaceId);
    }
    expect(JSON.parse(fetchMock.mock.calls[2]![1].body)).toEqual(payload);
    for (const index of [2, 3, 7]) expect(fetchMock.mock.calls[index]![1].signal).toBe(signal);
  });

  it("keeps the durable output address in both Trash responses", async () => {
    const open = { view: "library", libraryId: "biology", tab: "outputs", conversationId: "talk",
      planId: "draft_1", artifactId: "saved-version", lineageId: "work", typeId: "report" };
    const item = { id: "trash/batch", kind: "output", open };
    fetchMock.mockResolvedValueOnce(response([item])).mockResolvedValueOnce(response(item));

    await expect(knowledgeApi.trash()).resolves.toEqual([item]);
    await expect(knowledgeApi.restoreFromTrash("output", item.id)).resolves.toEqual(item);
    expect(fetchMock.mock.calls[0]?.[0]).toBe("/api/trash");
    expect(fetchMock.mock.calls[1]).toEqual(["/api/trash/output/trash%2Fbatch/restore", expect.objectContaining({ method: "POST" })]);
  });

  it("encodes resource identifiers instead of allowing path injection", async () => {
    fetchMock.mockResolvedValue(response([]));

    await knowledgeApi.sources("biology/team?draft=true");
    await knowledgeApi.source("source/../../other");

    expect(fetchMock.mock.calls[0]?.[0]).toBe("/api/knowledge-bases/biology%2Fteam%3Fdraft%3Dtrue/sources");
    expect(fetchMock.mock.calls[1]?.[0]).toBe("/api/sources/source%2F..%2F..%2Fother");
  });

  it("sends filing and review decisions with their exact methods and JSON bodies", async () => {
    fetchMock.mockResolvedValue(response({}));

    await knowledgeApi.fileSource("source/1", "base-2");
    await knowledgeApi.updateSourceAssertionStatuses("source/1", {
      status: "verified",
      reason: "Reviewed against the original transcript",
    });

    const [fileUrl, fileInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(fileUrl).toBe("/api/sources/source%2F1/file");
    expect(fileInit.method).toBe("POST");
    expect(JSON.parse(fileInit.body as string)).toEqual({ knowledgeBaseId: "base-2" });

    const [reviewUrl, reviewInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(reviewUrl).toBe("/api/sources/source%2F1/assertions/status");
    expect(reviewInit.method).toBe("PATCH");
    expect(JSON.parse(reviewInit.body as string)).toEqual({
      status: "verified",
      reason: "Reviewed against the original transcript",
    });
  });

  it("can save sources before model analysis and cancel optional transcript requests", async () => {
    const capture = { title: "Recording", content: "Saved transcript", kind: "recording" as const };
    await knowledgeApi.importSource(capture, "wsp-primary", { deferAnalysis: true });
    expect(fetchMock.mock.calls[0]?.[0]).toBe("/api/sources?deferAnalysis=true");
    expect(new Headers(fetchMock.mock.calls[0]?.[1].headers).get("X-Gunther-Workspace-Id")).toBe("wsp-primary");

    const controller = new AbortController();
    await knowledgeApi.relistenRecording("recording", {
      startMs: 0, endMs: 60_000, pass: "minute", context: { terms: [], before: "" },
    }, controller.signal);
    await knowledgeApi.groupParagraphs("recording", { sentences: ["Saved transcript"], before: "", pass: "live" }, controller.signal);
    expect(fetchMock.mock.calls[1]?.[1].signal).toBe(controller.signal);
    expect(fetchMock.mock.calls[2]?.[1].signal).toBe(controller.signal);
  });

  it("validates and sends immutable web capture requests through the dedicated endpoint", async () => {
    fetchMock.mockResolvedValueOnce(response({
      asset: {},
      importResult: {},
      snapshot: {},
      idempotentReplay: false,
    }, 201));

    await knowledgeApi.captureWeb({
      url: "https://example.org/article",
      title: "Primary article",
      knowledgeBaseId: "biology",
      clientCaptureId: "capture_web_0001",
    }, "wsp_primary");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/captures/web");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("X-Gunther-Workspace-Id")).toBe("wsp_primary");
    expect(JSON.parse(init.body as string)).toEqual({
      url: "https://example.org/article",
      title: "Primary article",
      notes: "",
      knowledgeBaseId: "biology",
      clientCaptureId: "capture_web_0001",
    });
  });

  it("binds original file uploads to the workspace captured by the UI", async () => {
    const receipt = {
      asset: { id: "ast_file" },
      importResult: { source: { id: "src_file", processing: { state: "queued" } }, duplicate: false },
    };
    fetchMock.mockResolvedValueOnce(response(receipt, 201));
    const file = new File(["preserved bytes"], "paper.txt", { type: "text/plain" });

    const saved = await knowledgeApi.captureAsset(
      file,
      "Primary paper",
      "file",
      null,
      "Read the methods",
      "wsp_primary",
    );

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toContain("/api/captures/assets?");
    expect(new URL(url, "http://localhost").searchParams.has("deferProcessing")).toBe(false);
    expect(new Headers(init.headers).get("X-Gunther-Workspace-Id")).toBe("wsp_primary");
    expect(init.body).toBe(file);
    expect(saved).toEqual(receipt);
  });

  it("binds durable recording session creation to its originating workspace", async () => {
    fetchMock.mockResolvedValueOnce(response({ id: "rec_1" }, 201));

    await knowledgeApi.startRecordingSession(
      "Lecture recording",
      "audio/webm",
      "wsp_primary",
    );

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toContain("/api/recordings/sessions?");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("X-Gunther-Workspace-Id")).toBe("wsp_primary");
  });

  it("reuses the verified durable checksum when retrying a recording chunk", async () => {
    fetchMock.mockResolvedValueOnce(response({ id: "rec_1", nextExpectedSequence: 4 }));
    const checksum = "ab".repeat(32);
    const chunk = new Blob(["durable chunk"], { type: "audio/webm" });

    await knowledgeApi.appendRecordingChunk("rec_1", chunk, 3, "wsp_primary", checksum);

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/recordings/rec_1/chunks?sequence=3");
    expect(init.method).toBe("PUT");
    expect(init.body).toBe(chunk);
    expect(new Headers(init.headers).get("X-Chunk-SHA256")).toBe(checksum);
    expect(new Headers(init.headers).get("X-Gunther-Workspace-Id")).toBe("wsp_primary");
  });

  it("keeps output routes inside both workspace and library boundaries", async () => {
    fetchMock.mockResolvedValue(response({ id: "art_1" }));
    const workspace = (call: number) => new Headers((fetchMock.mock.calls[call]?.[1] as RequestInit).headers).get("X-Gunther-Workspace-Id");

    await knowledgeApi.artifacts("biology/team", "wsp_primary");
    await knowledgeApi.artifact("biology/team", "art/1", "wsp_primary");
    await knowledgeApi.editOutput("biology/team", "art/1", { clientRequestId: "edit_request_1", content: "# Typed" }, "wsp_primary");
    await knowledgeApi.checkOutput("biology/team", "art/1", "wsp_primary");
    await knowledgeApi.stopArtifactTurn("biology/team", "talk/1", "wsp_primary");

    expect(fetchMock.mock.calls.map((call) => call[0])).toEqual([
      "/api/knowledge-bases/biology%2Fteam/artifacts",
      "/api/knowledge-bases/biology%2Fteam/artifacts/art%2F1",
      "/api/knowledge-bases/biology%2Fteam/artifacts/art%2F1/edits",
      "/api/knowledge-bases/biology%2Fteam/artifacts/art%2F1/check",
      "/api/knowledge-bases/biology%2Fteam/artifact-conversations/talk%2F1/stop",
    ]);
    for (const call of [0, 1, 2, 3, 4]) expect(workspace(call)).toBe("wsp_primary");
    const edit = fetchMock.mock.calls[2]?.[1] as RequestInit;
    expect(edit.method).toBe("POST");
    expect(JSON.parse(edit.body as string)).toEqual({ clientRequestId: "edit_request_1", content: "# Typed" });
  });

  it("uses the installed connection and token with the requested workspace", async () => {
    const install = vi.fn().mockResolvedValue({ baseUrl: "http://127.0.0.1:28789", authToken: "desktop-token" });
    vi.stubGlobal("__TAURI_INTERNALS__", { invoke: install });
    vi.resetModules();
    const { knowledgeApi: installedApi } = await import("./api");
    fetchMock.mockResolvedValueOnce(response({ status: "ok", extractionMode: "local" }));
    fetchMock.mockResolvedValueOnce(response([]));
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));

    await installedApi.artifacts("biology", "wsp_primary");
    await installedApi.followArtifactTurn("biology", "talk", "wsp_primary", () => undefined);

    expect(install).toHaveBeenCalledOnce();
    expect(install.mock.calls[0]?.[0]).toBe("backend_connection");
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "http://127.0.0.1:28789/api/health",
      "http://127.0.0.1:28789/api/knowledge-bases/biology/artifacts",
      "http://127.0.0.1:28789/api/knowledge-bases/biology/artifact-conversations/talk/stream",
    ]);
    for (const [, init] of fetchMock.mock.calls.slice(1)) {
      const headers = new Headers(init.headers);
      expect(headers.get("X-Gunther-Workspace-Id")).toBe("wsp_primary");
      expect(headers.get("X-Gunther-Token")).toBe("desktop-token");
    }
  });

  describe("an output being built", () => {
    const request = { clientRequestId: "review_request_1" };

    it("hands over each event, then the saved version, to a workspace-bound request", async () => {
      fetchMock.mockResolvedValueOnce(stream(events(
        ["outline", { type: "outline", title: "Markers", sections: [{ heading: "T cells", goal: "" }] }],
        ["text", { type: "text", section: 0, text: "Hello" }],
        ["done", { id: "art_1", title: "Markers" }],
      )));
      const heard: unknown[] = [];

      const saved = await knowledgeApi.reviewSlidesStream("biology/team", "deck/1", request, "wsp_primary", (event) => heard.push(event));

      expect(saved).toEqual({ id: "art_1", title: "Markers" });
      expect(heard).toEqual([
        { type: "outline", title: "Markers", sections: [{ heading: "T cells", goal: "" }] },
        { type: "text", section: 0, text: "Hello" },
      ]);
      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).toBe("/api/knowledge-bases/biology%2Fteam/artifacts/deck%2F1/visual-review/stream");
      expect(init.method).toBe("POST");
      expect(JSON.parse(init.body as string)).toEqual(request);
      expect(new Headers(init.headers).get("X-Gunther-Workspace-Id")).toBe("wsp_primary");
    });

    it("accepts a saved version when the terminal CRLF crosses chunks", async () => {
      fetchMock.mockResolvedValueOnce(stream(new ReadableStream({
        start(controller) {
          const encoder = new TextEncoder();
          controller.enqueue(encoder.encode('event: done\r\ndata: {"id":"art_1"}\r\n\r'));
          controller.enqueue(encoder.encode("\n"));
          controller.close();
        },
      })));

      await expect(knowledgeApi.reviewSlidesStream("biology", "deck", request, "wsp_primary", () => undefined))
        .resolves.toEqual({ id: "art_1" });
    });

    it("sends a message to the Artifacts agent and hands over its events, then how the turn ended", async () => {
      fetchMock.mockResolvedValueOnce(stream(events(
        ["turn", { type: "turn", conversationId: "talk", messageId: "acm_1" }],
        ["action", { type: "action", id: "a1", state: "done", label: "Wrote slide 2", note: "" }],
        ["done", { outcome: "replied", reply: "Done.", question: null, artifact: null, changes: [], message: { id: "acm_2" } }],
      )));
      const heard: unknown[] = [];

      const ended = await knowledgeApi.artifactTurnStream("biology/team", "talk/1", { clientRequestId: "turn_request_1", text: "Shorten 2", focus: { section: 2, selected: false } }, "wsp_primary", (event) => heard.push(event));

      expect(ended.outcome).toBe("replied");
      expect(heard).toEqual([
        { type: "turn", conversationId: "talk", messageId: "acm_1" },
        { type: "action", id: "a1", state: "done", label: "Wrote slide 2", note: "" },
      ]);
      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).toBe("/api/knowledge-bases/biology%2Fteam/artifact-conversations/talk%2F1/messages/stream");
      expect(init.method).toBe("POST");
      expect(new Headers(init.headers).get("X-Gunther-Workspace-Id")).toBe("wsp_primary");

      fetchMock.mockResolvedValueOnce(stream(events(["stopped", { type: "stopped" }])));
      await expect(knowledgeApi.artifactTurnStream("biology", "talk", { clientRequestId: "turn_request_2", text: "Go" }, "wsp_primary", () => undefined)).rejects.toBeInstanceOf(OutputStoppedError);
      fetchMock.mockResolvedValueOnce(stream(events(["error", { status: 502, detail: "The model is down." }])));
      await expect(knowledgeApi.artifactTurnStream("biology", "talk", { clientRequestId: "turn_request_3", text: "Go" }, "wsp_primary", () => undefined)).rejects.toThrow("The model is down.");
      fetchMock.mockResolvedValueOnce(stream(events(["error", { status: 502 }])));
      await expect(knowledgeApi.artifactTurnStream("biology", "talk", { clientRequestId: "turn_request_4", text: "Go" }, "wsp_primary", () => undefined))
        .rejects.toMatchObject({ message: "The message could not be handled.", status: 502 });
    });

    it("patches the exact workspace work and returns the committed detail", async () => {
      const patch: WorkPlanPatch = {
        baseEditVersion: 7, count: { mode: "exact", value: 12 },
        coverage: [{ id: "topic_a", text: "The main finding" }],
      };
      const detail = { id: "talk/1", editVersion: 8, works: [{ key: "draft/1" }] };
      fetchMock.mockResolvedValueOnce(response(detail));

      await expect(knowledgeApi.patchArtifactWork("biology/team", "talk/1", "draft/1", patch, "wsp_primary")).resolves.toEqual(detail);

      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).toBe("/api/knowledge-bases/biology%2Fteam/artifact-conversations/talk%2F1/works/draft%2F1");
      expect(init.method).toBe("PATCH");
      expect(new Headers(init.headers).get("X-Gunther-Workspace-Id")).toBe("wsp_primary");
      expect(JSON.parse(init.body as string)).toEqual(patch);
    });

    it("submits the first typed planning turn and decodes its committed plan and terminal revision", async () => {
      const turn: CreationTurn = {
        kind: "plan", clientRequestId: "plan_request_1", planId: "draft_1",
        setup: { type: "report", scope: { mode: "library", sourceIds: [], unitIds: [], sessionIds: [] } },
      };
      const plan: WorkPlan = {
        planId: turn.planId, planRevision: "p1-revision", planStatus: "ready", basis: "assistant", blocker: null,
        options: { ...turn.setup, focus: "", title: null, audience: "student", length: null, language: null, use: null,
          theme: null, designVersion: null, voices: null, web: false, model: "provider/model", effort: null },
        preferences: { emphasize: [], avoid: [] }, outline: null, pending: null, attempt: null, approvedRevision: null,
        proposal: { title: "Markers", summary: "Key distinctions", angle: "", coverage: [], count: { mode: "auto", value: 4 }, targetMinutes: null },
      };
      const committed = { type: "plan", conversationId: "talk", workKey: turn.planId, plan, editVersion: 2 };
      const ended = { outcome: "planned", reply: "Plan ready.", question: null, artifact: null, changes: [], message: null, plan, editVersion: 2 };
      fetchMock.mockResolvedValueOnce(stream(events(["plan", committed], ["done", ended])));
      const hear = vi.fn();
      const signal = new AbortController().signal;

      await expect(knowledgeApi.artifactTurnStream("biology", "talk", turn, "wsp_primary", hear, signal)).resolves.toEqual(ended);
      expect(hear).toHaveBeenCalledExactlyOnceWith(committed);
      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).toBe("/api/knowledge-bases/biology/artifact-conversations/talk/messages/stream");
      expect(new Headers(init.headers).get("X-Gunther-Workspace-Id")).toBe("wsp_primary");
      expect(init.signal).toBe(signal);
      expect(JSON.parse(init.body as string)).toEqual(turn);

      fetchMock.mockResolvedValueOnce(stream(events(["plan", committed], ["done", ended])));
      await expect(knowledgeApi.followArtifactTurn("biology", "talk", "wsp_primary", hear)).resolves.toEqual(ended);
      expect(hear).toHaveBeenLastCalledWith(committed);
    });

    it.each(["plan_required", "plan_changed", "question_changed", "edit_conflict", "run_active", "already_saved", "request_id_conflict"])(
      "decodes %s before and after SSE headers", async (code) => {
        const conflict = { code, detail: "Review the current work.", planId: "draft_1" };
        fetchMock.mockResolvedValueOnce(response({ detail: conflict }, 409));
        const patch = knowledgeApi.patchArtifactWork("biology", "talk", "draft_1", { baseEditVersion: 1 }, "wsp_primary");
        await expect(patch).rejects.toBeInstanceOf(ApiRequestError);
        await expect(patch).rejects.toMatchObject({ status: 409, code, message: conflict.detail, detail: conflict });

        fetchMock.mockResolvedValueOnce(stream(events(["error", { status: 409, ...conflict }])));
        const turn: CreationTurn = { kind: "approve", clientRequestId: "approve_0123", planId: "draft_1", planRevision: "p1-revision" };
        await expect(knowledgeApi.artifactTurnStream("biology", "talk", turn, "wsp_primary", vi.fn()))
          .rejects.toMatchObject({ status: 409, code, message: conflict.detail, detail: conflict });
      },
    );

    it("retains the field and row identity of a work validation error", async () => {
      const detail = [{ loc: ["outline", 0, "heading"], rowId: "first", msg: "Enter a heading." }];
      fetchMock.mockResolvedValueOnce(response({ detail }, 422));
      await expect(knowledgeApi.patchArtifactWork("biology", "talk", "draft_1", { baseEditVersion: 1 }, "wsp_primary"))
        .rejects.toMatchObject({ status: 422, detail });
    });

    it("says why nothing was saved, and tells a stop from a failure", async () => {
      fetchMock.mockResolvedValueOnce(stream(events(["error", { status: 502, detail: "DeepSeek did not accept the API key." }])));
      await expect(knowledgeApi.reviewSlidesStream("biology", "deck", request, "wsp_primary", () => undefined))
        .rejects.toMatchObject({ name: RunStreamError.name, message: "DeepSeek did not accept the API key.", status: 502 });

      fetchMock.mockResolvedValueOnce(stream(events(["stopped", { type: "stopped" }])));
      await expect(knowledgeApi.reviewSlidesStream("biology", "deck", request, "wsp_primary", () => undefined)).rejects.toBeInstanceOf(OutputStoppedError);

      fetchMock.mockResolvedValueOnce(stream(events(["text", { type: "text", section: 0, text: "Half" }])));
      await expect(knowledgeApi.reviewSlidesStream("biology", "deck", request, "wsp_primary", () => undefined)).rejects.toThrow("The connection closed before the output was finished.");

      fetchMock.mockResolvedValueOnce({ ok: false, status: 409, body: null, json: vi.fn().mockResolvedValue({ detail: "Gunther is still working on this output." }) } as unknown as Response);
      await expect(knowledgeApi.reviewSlidesStream("biology", "deck", request, "wsp_primary", () => undefined))
        .rejects.toMatchObject({ message: "Gunther is still working on this output.", status: 409 });
    });

    it("follows a build that is running, and gets nothing when none is", async () => {
      fetchMock.mockResolvedValueOnce({ ok: true, status: 204, body: null, json: vi.fn() } as unknown as Response);
      expect(await knowledgeApi.followArtifactTurn("biology", "talk", "wsp_primary", () => undefined)).toBeNull();
      expect((fetchMock.mock.calls[0]?.[1] as RequestInit).method).toBe("GET");

      fetchMock.mockResolvedValueOnce(stream(events(["resumed", { type: "resumed", question: "Cover B cells", startedAt: 1 }], ["done", { id: "art_1" }])));
      const heard: unknown[] = [];
      expect(await knowledgeApi.followArtifactTurn("biology", "talk", "wsp_primary", (event) => heard.push(event))).toEqual({ id: "art_1" });
      expect(heard).toEqual([{ type: "resumed", question: "Cover B cells", startedAt: 1 }]);
    });
  });

  it("keeps Ask progress, the completed turn and Start's activity notification", async () => {
    const progress = { type: "text", text: "Line\u2028separator\u2029next" };
    const turn = { userMessage: { id: "msg_1" }, assistantMessage: { id: "msg_2", content: progress.text } };
    const heard = vi.fn();
    const activity = vi.fn();
    window.addEventListener(ACTIVITY_CHANGED_EVENT, activity);
    try {
      fetchMock.mockResolvedValueOnce(stream(events(["text", progress], ["done", turn])));
      await expect(knowledgeApi.sendMessageStream("session/1", { content: "What changed?" }, heard)).resolves.toEqual(turn);
      expect(heard.mock.calls).toEqual([[progress]]);
      expect(activity).toHaveBeenCalledOnce();

      const replay = { type: "resumed", question: "What changed?", startedAt: 1 };
      fetchMock.mockResolvedValueOnce(stream(events(["resumed", replay], ["done", turn])));
      await expect(knowledgeApi.followAnswer("session/1", heard)).resolves.toEqual(turn);
      expect(heard.mock.calls).toEqual([[progress], [replay]]);
      expect(activity).toHaveBeenCalledOnce();
    } finally {
      window.removeEventListener(ACTIVITY_CHANGED_EVENT, activity);
    }
  });

  it("keeps Ask's saved question ID and distinguishes Stop from failure on replay", async () => {
    const follow = () => knowledgeApi.followAnswer("session", vi.fn());
    fetchMock.mockResolvedValueOnce(stream(events(["error", { status: 502, detail: "The model is down.", questionId: "msg_1" }])));
    await expect(follow()).rejects.toMatchObject({
      name: AnswerStreamError.name, status: 502, message: "The model is down.", questionId: "msg_1",
    });
    fetchMock.mockResolvedValueOnce(stream(events(["stopped", { type: "stopped" }])));
    await expect(follow()).rejects.toBeInstanceOf(AnswerStoppedError);
    fetchMock.mockResolvedValueOnce(stream(events(["text", { type: "text", text: "Partial" }])));
    await expect(follow()).rejects.toThrow("The connection closed before the answer was finished.");
  });

  it("keeps a no-content follow distinct from a server failure or a bodyless start", async () => {
    const heard = vi.fn();
    const empty = new Response(null, { status: 204 });
    const json = vi.spyOn(empty, "json");
    fetchMock.mockResolvedValueOnce(empty).mockResolvedValueOnce(empty);
    await expect(knowledgeApi.stopAnswer("session")).resolves.toBeUndefined();
    await expect(knowledgeApi.followAnswer("session", heard)).resolves.toBeNull();
    expect(json).not.toHaveBeenCalled();

    fetchMock.mockResolvedValueOnce(new Response(null, { status: 200 }));
    await expect(knowledgeApi.followAnswer("session", heard)).resolves.toBeNull();
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 200 }));
    await expect(knowledgeApi.sendMessageStream("session", { content: "Ask" }, heard))
      .rejects.toMatchObject({ status: 200 });
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 503 }));
    await expect(knowledgeApi.followAnswer("session", heard)).rejects.toMatchObject({ status: 503 });
    expect(heard).not.toHaveBeenCalled();
  });

  it("preserves the abort reason when stopping a follow listener", async () => {
    const controller = new AbortController();
    const reason = new TypeError("Left the conversation");
    fetchMock.mockImplementationOnce((_url, init: RequestInit) => new Promise<Response>((_resolve, reject) => {
      init.signal?.addEventListener("abort", () => reject(init.signal?.reason), { once: true });
    }));
    const pending = knowledgeApi.followAnswer("session", vi.fn(), controller.signal);
    await vi.waitFor(() => expect(fetchMock.mock.calls[0]?.[1].signal).toBe(controller.signal));
    controller.abort(reason);
    await expect(pending).rejects.toBe(reason);
  });

  it("preserves backend error detail and provides a status fallback", async () => {
    fetchMock.mockResolvedValueOnce(response({ detail: "Knowledge base no longer exists" }, 404));
    await expect(knowledgeApi.knowledgeBases()).rejects.toEqual(new ApiRequestError("Knowledge base no longer exists", 404));

    fetchMock.mockResolvedValueOnce(response({}, 503));
    await expect(knowledgeApi.sources()).rejects.toMatchObject({ status: 503, message: "Request failed with status 503" });

    fetchMock.mockResolvedValueOnce(response({ detail: [{ msg: "Field required" }] }, 422));
    await expect(knowledgeApi.speechPart("job", 0)).rejects.toMatchObject({ status: 422, message: "Request failed with status 422" });
  });

  it("starts readings and fetches their parts, scripts, and kept audio", async () => {
    const job = { clip: null, jobId: "job/one", parts: 2 };
    const audio = () => new Response("audio", { headers: { "Content-Type": "audio/wav" } });
    fetchMock.mockResolvedValueOnce(response(job))
      .mockResolvedValueOnce(audio())
      .mockResolvedValueOnce(response({ script: "Job script" }))
      .mockResolvedValueOnce(response({ script: "Kept script" }))
      .mockResolvedValueOnce(audio());
    await expect(knowledgeApi.beginSpeech("ses/one", "msg/one", true)).resolves.toEqual(job);
    await expect(knowledgeApi.speechPart("job/one", 0)).resolves.toMatchObject({ type: "audio/wav" });
    await expect(knowledgeApi.speechScript({ jobId: "job/one" })).resolves.toEqual({ script: "Job script" });
    await expect(knowledgeApi.speechScript({ clipId: "clip/one" })).resolves.toEqual({ script: "Kept script" });
    await expect(knowledgeApi.speechAudio("clip/one")).resolves.toMatchObject({ type: "audio/wav" });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/api/sessions/ses%2Fone/messages/msg%2Fone/speech/begin?fresh=true",
      "/api/speech/jobs/job%2Fone/parts/0",
      "/api/speech/jobs/job%2Fone/script",
      "/api/speech/clips/clip%2Fone/script",
      "/api/speech/clips/clip%2Fone/audio",
    ]);
    expect(fetchMock.mock.calls[0]?.[1].method).toBe("POST");
  });

  const desktopConnection = { baseUrl: "http://127.0.0.1:28789", authToken: "desktop-token" };

  function installDesktopRuntime() {
    const invoke = vi.fn().mockResolvedValue(desktopConnection);
    vi.stubGlobal("__TAURI_INTERNALS__", { invoke });
    vi.resetModules();
    return invoke;
  }

  it("shares the shell's startup diagnostic and retries the connection on the next take", async () => {
    const invoke = installDesktopRuntime();
    const why = "The local knowledge service exited during startup. Please reopen the app.";
    invoke.mockRejectedValueOnce(why);
    const api = await import("./api");
    const { log } = await import("./log");
    const startupError = vi.spyOn(log, "error").mockImplementation(() => {});
    const pending = await Promise.allSettled([api.ensureBackendReady(), api.ensureBackendReady()]);
    expect(startupError).toHaveBeenCalledExactlyOnceWith("startup", why);
    startupError.mockRestore();
    for (const result of pending) {
      expect(result).toMatchObject({ status: "rejected", reason: { message: why } });
    }
    expect(invoke).toHaveBeenCalledOnce();
    expect(fetchMock).not.toHaveBeenCalled();
    fetchMock.mockResolvedValueOnce(response({ status: "ok", extractionMode: "local" }));
    await expect(api.ensureBackendReady()).resolves.toBeUndefined();
    expect(invoke).toHaveBeenCalledTimes(2);
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("accepts a 70-second cold launch inside the shell's startup window", async () => {
    const invoke = installDesktopRuntime();
    const api = await import("./api");
    vi.useFakeTimers();
    try {
      invoke.mockReturnValueOnce(new Promise((resolve) => {
        window.setTimeout(() => resolve(desktopConnection), 70_000);
      }));
      fetchMock.mockResolvedValueOnce(response({ status: "ok", extractionMode: "local" }));
      await Promise.all([
        expect(api.ensureBackendReady()).resolves.toBeUndefined(),
        vi.advanceTimersByTimeAsync(70_000),
      ]);
      expect(invoke).toHaveBeenCalledOnce();
      expect(fetchMock).toHaveBeenCalledExactlyOnceWith(`${desktopConnection.baseUrl}/api/health`, expect.anything());
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(["timeout", "reconnect"] as const)("ignores a late shell connection after %s and a successful new launch", async (cause) => {
    const invoke = installDesktopRuntime();
    let finishFirst!: (connection: { baseUrl: string; authToken: string }) => void;
    invoke.mockReturnValueOnce(new Promise((resolve) => { finishFirst = resolve; }));
    const api = await import("./api");
    vi.useFakeTimers();
    try {
      const first = Promise.allSettled([api.ensureBackendReady(), api.ensureBackendReady()]);
      fetchMock.mockResolvedValueOnce(response({ status: "ok", extractionMode: "local" }));
      if (cause === "timeout") {
        await vi.advanceTimersByTimeAsync(94_999);
        expect(invoke).toHaveBeenCalledOnce();
        expect(fetchMock).not.toHaveBeenCalled();
        expect(vi.getTimerCount()).toBe(1);
        await vi.advanceTimersByTimeAsync(1);
        for (const result of await first) {
          expect(result).toMatchObject({ status: "rejected", reason: { message: expect.stringContaining("timed out") } });
        }
        await api.ensureBackendReady();
      } else {
        await api.reconnectBackend();
      }
      finishFirst({ baseUrl: "http://127.0.0.1:28790", authToken: "old-token" });
      await vi.advanceTimersByTimeAsync(0);
      expect((await first).map((result) => result.status)).toEqual(["rejected", "rejected"]);
      await api.knowledgeApi.inbox();
      expect(invoke.mock.calls.filter(([command]) => command === "backend_connection")).toHaveLength(2);
      const [url, init] = fetchMock.mock.calls.at(-1)!;
      expect(url).toBe("http://127.0.0.1:28789/api/inbox");
      expect(new Headers(init.headers).get("X-Gunther-Token")).toBe("desktop-token");
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(["fetch", "body"])("aborts a stalled health %s and evicts the failed shared readiness check", async (stage) => {
    const invoke = installDesktopRuntime();
    const api = await import("./api");
    vi.useFakeTimers();
    try {
      const stalled = new Promise<never>(() => {});
      if (stage === "fetch") fetchMock.mockReturnValue(stalled);
      else fetchMock.mockResolvedValue({ ok: true, json: () => stalled });
      const first = api.ensureBackendReady();
      const shared = api.ensureBackendReady();
      const settled = Promise.allSettled([first, shared]);
      await vi.advanceTimersByTimeAsync(1_999);
      expect(fetchMock).toHaveBeenCalledOnce();
      const signal = fetchMock.mock.calls[0]![1].signal as AbortSignal;
      expect(signal.aborted).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      expect(signal.aborted).toBe(true);
      await vi.runAllTimersAsync();
      for (const result of await settled) {
        expect(result).toMatchObject({ status: "rejected", reason: { message: expect.stringContaining("health check") } });
      }
      expect(fetchMock).toHaveBeenCalledTimes(40);
      expect(fetchMock.mock.calls.every(([, init]) => init.signal.aborted)).toBe(true);
      fetchMock.mockResolvedValueOnce(response({ status: "ok", extractionMode: "local" }));
      await expect(api.ensureBackendReady()).resolves.toBeUndefined();
      expect(invoke.mock.calls.filter(([name]) => name === "backend_connection")).toHaveLength(1);
      expect(fetchMock).toHaveBeenCalledTimes(41);
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  async function installedMediaApi() {
    installDesktopRuntime();
    const api = await import("./api");
    fetchMock.mockResolvedValueOnce(response({ status: "ok", extractionMode: "local" }));
    await api.ensureBackendReady();
    fetchMock.mockClear();
    return api;
  }

  const ticket = (value: string) => response({ ticket: value, expiresAt: new Date(Date.now() + 60_000).toISOString() });

  it("warms a cold media URL asynchronously and shares a single header-authenticated request", async () => {
    const api = await installedMediaApi();
    const xhr = vi.fn();
    vi.stubGlobal("XMLHttpRequest", xhr);
    fetchMock.mockResolvedValueOnce(ticket("asset-grant"));
    const plain = "http://127.0.0.1:28789/api/assets/image";
    expect(api.sourceAssetUrl("image")).toBe(plain);
    expect(api.sourceAssetUrl("image")).toBe(plain);
    const [resolved] = await Promise.all([api.resolveMediaUrl("/api/assets/image"), api.warmMediaTicket("/api/assets/image")]);
    expect(resolved).toBe(`${plain}?ticket=asset-grant`);
    expect(api.sourceAssetUrl("image")).toBe(resolved);
    expect(xhr).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://127.0.0.1:28789/api/auth/media-ticket");
    expect(init).toMatchObject({ method: "POST", redirect: "error", cache: "no-store" });
    expect(new Headers(init.headers).get("X-Gunther-Token")).toBe("desktop-token");
    expect(JSON.parse(init.body as string)).toEqual({ path: "/api/assets/image" });
    await expect(api.resolveMediaUrl("https://example.org/api/assets/image")).rejects.toThrow("local media path");
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("renews playback tickets before expiry and never serves expired credentials", async () => {
    const api = await installedMediaApi();
    const now = Date.now();
    const clock = vi.spyOn(Date, "now").mockReturnValue(now);
    try {
      const path = "/api/recordings/lecture";
      fetchMock.mockResolvedValueOnce(ticket("first"));
      await api.warmMediaTicket(path);
      clock.mockReturnValue(now + 58_000);
      fetchMock.mockResolvedValueOnce(ticket("next"));
      expect(api.recordingAssetUrl("lecture")).toContain("?ticket=first");
      await api.warmMediaTicket(path);
      expect(api.recordingAssetUrl("lecture")).toContain("?ticket=next");
      clock.mockReturnValue(now + 120_000);
      fetchMock.mockResolvedValueOnce(ticket("fresh"));
      expect(api.recordingAssetUrl("lecture")).not.toContain("ticket=");
      expect(await api.resolveMediaUrl(path)).toContain("?ticket=fresh");
      expect(fetchMock).toHaveBeenCalledTimes(3);
    } finally {
      clock.mockRestore();
    }
  });

  it.each(["POST", "response body"])("aborts a stalled media ticket %s and releases the next take", async (stage) => {
    const api = await installedMediaApi();
    vi.useFakeTimers();
    try {
      const stalled = new Promise<never>(() => {});
      if (stage === "POST") fetchMock.mockReturnValueOnce(stalled);
      else fetchMock.mockResolvedValueOnce({ ok: true, json: () => stalled });
      const open = () => api.recordingSocketUrlAsync("", "dictation");
      const waiters = Promise.allSettled([open(), open()]);
      await vi.advanceTimersByTimeAsync(4_999);
      expect(fetchMock).toHaveBeenCalledOnce();
      const signal = fetchMock.mock.calls[0]![1].signal as AbortSignal;
      expect(signal.aborted).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      expect(signal.aborted).toBe(true);
      for (const result of await waiters) {
        expect(result).toMatchObject({ status: "rejected", reason: { message: expect.stringContaining("timed out") } });
      }
      fetchMock.mockResolvedValueOnce(ticket("fresh"));
      expect(await open()).toContain("&ticket=fresh");
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it("bounds retries when live tickets expire between validation and consumption", async () => {
    const api = await installedMediaApi();
    const now = Date.now();
    const grant = ticket("short");
    const clock = vi.spyOn(Date, "now").mockReturnValue(now);
    try {
      fetchMock.mockImplementation(async () => {
        // The grant is live at POST validation and expired by the time it is taken.
        clock.mockReturnValueOnce(now).mockReturnValue(now + 60_001);
        return grant;
      });
      await expect(api.recordingSocketUrlAsync("", "dictation")).rejects.toThrow("valid live transcription ticket");
      expect(fetchMock).toHaveBeenCalledTimes(3);
      fetchMock.mockResolvedValueOnce(ticket("renewed"));
      expect(await api.recordingSocketUrlAsync("", "dictation")).toContain("&ticket=renewed");
    } finally {
      clock.mockRestore();
    }
  });

  it("binds tickets to the full live query and reserves a separate grant for every socket", async () => {
    const api = await installedMediaApi();
    fetchMock.mockResolvedValueOnce(ticket("one")).mockResolvedValueOnce(ticket("two"));
    const options = ["lecture & lab", "recording", { offsetMs: 42, recordingId: "rec_1" }] as const;
    const plain = api.recordingSocketUrl(...options);
    const sockets = await Promise.all([api.recordingSocketUrlAsync(...options), api.recordingSocketUrlAsync(...options)]);
    expect(new Set(sockets)).toEqual(new Set([`${plain}&ticket=one`, `${plain}&ticket=two`]));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    for (const [, init] of fetchMock.mock.calls) {
      expect(JSON.parse(init.body)).toEqual({ path: "/api/recordings/live?context=lecture%20%26%20lab&protocol=2&sample_rate=16000&offset_ms=42&recording_id=rec_1" });
    }
  });

  it("keeps the render workspace in the grant and drops tickets on reconnect", async () => {
    const api = await installedMediaApi();
    fetchMock.mockResolvedValueOnce(ticket("render"));
    const plain = api.artifactRenderUrl("base", "deck", "workspace", "snapshot", "page.png");
    const rendered = await api.resolveMediaUrl(plain);
    expect(rendered).toBe(`${plain}&ticket=render`);
    const init = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect(JSON.parse(init.body as string)).toEqual({ path: new URL(plain).pathname + "?workspace_id=workspace" });
    expect(new Headers(init.headers).get("X-Gunther-Workspace-Id")).toBe("workspace");
    fetchMock.mockResolvedValueOnce(response({ status: "ok", extractionMode: "local" })).mockResolvedValueOnce(response({}, 401));
    await api.reconnectBackend();
    await expect(api.resolveMediaUrl(plain)).rejects.toThrow("authorize");
    fetchMock.mockResolvedValueOnce(ticket("renewed"));
    expect(await api.resolveMediaUrl(plain)).toBe(`${plain}&ticket=renewed`);
  });

  it("builds encoded web asset and live recording routes without touching port 8787", () => {
    expect(recordingSocketUrl("lecture & lab")).toBe("ws://localhost:3000/api/recordings/live?context=lecture%20%26%20lab&protocol=2&sample_rate=16000&offset_ms=0");
    expect(recordingSocketUrl("lab", "recording", { offsetMs: 61_230.4, recordingId: "rec_1" })).toBe("ws://localhost:3000/api/recordings/live?context=lab&protocol=2&sample_rate=16000&offset_ms=61230&recording_id=rec_1");
    expect(recordingSocketUrl("", "dictation")).toBe("ws://localhost:3000/api/recordings/live?context=&purpose=dictation&protocol=2&sample_rate=16000&offset_ms=0&stream=true");
    expect(recordingAssetUrl("rec/one")).toBe("/api/recordings/rec%2Fone");
    expect(sourceAssetUrl("asset/one")).toBe("/api/assets/asset%2Fone");
  });
});
