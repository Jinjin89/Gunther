import type { ToolApprovalOut } from "@gunther/contracts";
import { describe, expect, it } from "vitest";
import { applyAnswerEvent, type LiveAnswerState } from "./liveAnswer";

const start: LiveAnswerState = { steps: [], text: "" };

describe("applyAnswerEvent", () => {
  it("follows a search from running to done, then the text", () => {
    let state = applyAnswerEvent(start, { type: "step", state: "running", tool: "search_library", label: "Searched your library for “x”" });
    expect(state.steps).toEqual([expect.objectContaining({ running: true })]);
    state = applyAnswerEvent(state, { type: "step", state: "done", tool: "search_library", label: "Searched your library for “x”", query: "x", found: 3 });
    expect(state.steps).toHaveLength(1);
    expect(state.steps[0]).toMatchObject({ running: false, found: 3 });
    state = applyAnswerEvent(applyAnswerEvent(state, { type: "text", text: "Hel" }), { type: "text", text: "lo" });
    expect(state.text).toBe("Hello");
  });

  it("keeps simultaneous runs separate and carries receipt fields from the wire", () => {
    const step = { type: "step", state: "running", tool: "run_python", label: "Analyzing" } as const;
    let state = applyAnswerEvent(start, { ...step, runId: "first" });
    state = applyAnswerEvent(state, { ...step, runId: "second" });
    state = applyAnswerEvent(state, { ...step, state: "done", runId: "second", wallMs: 0, status: "completed" });
    expect(state.steps).toMatchObject([
      { running: true, runId: "first" },
      { running: false, runId: "second", wallMs: 0, status: "completed" },
    ]);

    state = applyAnswerEvent(applyAnswerEvent(start, step), {
      ...step, state: "done", run_id: "new", wall_ms: 48, status: "paused",
    });
    expect(state.steps).toMatchObject([{ running: false, runId: "new", wallMs: 48, status: "paused" }]);
  });

  it("retains the exact approval across pause events and clears it on continuation", () => {
    const card: ToolApprovalOut = {
      id: "approval", kind: "packages_lookup", title: "Check packages", summary: "Look up package names",
      status: "pending", sessionId: "session", knowledgeBaseId: "library", runId: "run", batchId: null,
      payloadDigest: "digest", payload: {}, createdAt: "2026-10-01T08:00:00Z", resolvedAt: null,
    };
    const state = applyAnswerEvent({ ...start, text: "So far" }, { type: "approval", approval: card });
    expect(state.pendingApproval).toBe(card);
    expect(applyAnswerEvent(state, { type: "paused" })).toEqual(state);
    expect(applyAnswerEvent(start, { type: "paused", pendingApproval: card }).pendingApproval).toBe(card);
    expect(applyAnswerEvent(state, { type: "resumed", question: "Continue", startedAt: 1 }))
      .toMatchObject({ text: "So far", steps: [], pendingApproval: null });
  });
});
