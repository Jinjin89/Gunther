import type { ToolApprovalOut } from "@gunther/contracts";
import { describe, expect, it } from "vitest";
import { applyAnswerEvent, approvalFlow, isApproval, type LiveAnswerState } from "./liveAnswer";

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

  it("attaches streamed commentary to the next call and leaves the answer clean", () => {
    const lead = { type: "text", phase: "commentary" } as const;
    let state = applyAnswerEvent(start, { ...lead, text: "Comparing " });
    state = applyAnswerEvent(state, { ...lead, text: "sources." });
    expect(state).toMatchObject({ text: "", commentary: "Comparing sources." });
    state = applyAnswerEvent(state, {
      type: "step", state: "running", tool: "search_library", label: "Searching", note: "Check dates",
    });
    expect(state.steps[0]?.note).toContain("Comparing sources.");
    expect(state.steps[0]?.note).toContain("Check dates");
    expect(state.commentary).toBeFalsy();
    state = applyAnswerEvent(state, { type: "text", phase: "final_answer", text: "The answer" });
    expect(state.text).toBe("The answer");
  });

  it("moves prose to one step before its call starts, including late tokens and replayed events", () => {
    const delta = { type: "text", phase: "unknown", draftId: "d1", seq: 1, text: "I'll check" } as const;
    const move = { type: "draft_to_step", draftId: "d1", stepId: "s1", callId: "c1" } as const;
    let state = applyAnswerEvent(start, delta);
    expect(state).toMatchObject({ text: delta.text, draftId: "d1" });
    state = applyAnswerEvent(state, move);
    expect(state.text).toBe("");
    expect(state.draftId).toBeNull();
    expect(state.steps).toMatchObject([{ callId: "c1", stepId: "s1", draftText: delta.text }]);
    state = applyAnswerEvent(state, { ...delta, seq: 2, text: " the data." });
    state = applyAnswerEvent(state, {
      type: "step", state: "running", tool: "read", callId: "c1", label: "Reading", note: "Check source",
    });
    state = applyAnswerEvent(state, { ...delta, draftId: "d2", phase: "final_answer", text: "Result" });
    state = applyAnswerEvent(applyAnswerEvent(state, delta), move);
    expect(state.steps).toMatchObject([{
      callId: "c1", label: "Reading", tool: "read", note: "Check source", draftText: "I'll check the data.",
    }]);
    expect(state.text).toBe("Result");
  });

  it("binds a draft to an existing step by step ID without disturbing a later answer", () => {
    const state = applyAnswerEvent({ ...start, text: "New answer", draftId: "new" }, {
      type: "step", stepId: "step", state: "running", tool: "read", label: "Opening source",
    });
    const next = applyAnswerEvent(state, {
      type: "draft_to_step", draftId: "previous", stepId: "step", text: "Inspect source",
    });
    expect(next.steps).toMatchObject([{ tool: "read", label: "Opening source", draftText: "Inspect source" }]);
    expect(next).toMatchObject({ draftId: "new", text: "New answer" });
  });

  it("matches overlapping calls by call ID even when the run and labels coincide", () => {
    const step = { type: "step", state: "running", tool: "read", runId: "run", label: "Reading" } as const;
    let state = applyAnswerEvent(start, { ...step, callId: "a", note: "First" });
    state = applyAnswerEvent(state, { ...step, callId: "b", note: "Second", query: "record" });
    state = applyAnswerEvent(state, { ...step, callId: "b", state: "done", label: "Read", found: 2 });
    expect(state.steps).toMatchObject([
      { running: true, callId: "a", note: "First" },
      { running: false, callId: "b", note: "Second", query: "record", label: "Read", found: 2 },
    ]);
  });

  it("replaces the plan and tracks checking while retaining all streamed prose", () => {
    const item = { id: "p", text: "Check coverage", state: "open", refs: [] } as const;
    const draft = applyAnswerEvent({ ...start, text: "Answer" }, {
      type: "plan_update", items: [{ ...item, refs: [] }],
    });
    const supported = { ...item, state: "supported" as const, refs: [2] };
    const next = applyAnswerEvent(draft, { type: "plan_update", items: [supported] });
    expect(next.planItems).toEqual([supported]);
    expect(draft.planItems?.[0]?.state).toBe("open");
    const checking = applyAnswerEvent(next, { type: "checking", state: "running" });
    expect(checking.checking).toBe(true);
    expect(applyAnswerEvent(checking, { type: "checking", state: "done" }))
      .toMatchObject({ checking: false, text: "Answer", planItems: [supported] });
  });

  it("retains the exact approval across pause events and clears it on continuation", () => {
    const card: ToolApprovalOut = {
      id: "approval", kind: "packages_lookup", title: "Check packages", summary: "Look up package names",
      status: "pending", sessionId: "session", knowledgeBaseId: "library", runId: "run", batchId: null,
      payloadDigest: "digest", payload: {}, createdAt: "2026-10-01T08:00:00Z", resolvedAt: null,
    };
    const search = { ...card, kind: "web_search" as const, payload: { queries: ["a", "b"] } };
    expect(isApproval(search)).toBe(true);
    expect(approvalFlow[search.kind]).toBe("resume");
    expect(applyAnswerEvent(start, { type: "paused", approval: search }).pendingApproval).toBe(search);
    const state = applyAnswerEvent({ ...start, text: "So far" }, { type: "approval", approval: card });
    expect(state.pendingApproval).toBe(card);
    expect(applyAnswerEvent(state, { type: "paused" })).toEqual(state);
    expect(applyAnswerEvent(start, { type: "paused", pendingApproval: card }).pendingApproval).toBe(card);
    expect(applyAnswerEvent(state, { type: "resumed", question: "Continue", startedAt: 1 }))
      .toMatchObject({ text: "So far", steps: [], pendingApproval: null });
  });
});
