// @vitest-environment jsdom
import "../test/setup";
import type { AnswerTrace as Trace, BackgroundJob } from "@gunther/contracts";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AnswerTrace } from "./AnswerTrace";
import { DeveloperSettings } from "./DeveloperSettings";
import { useTraces } from "./useTraces";

const api = vi.hoisted(() => ({
  messageTrace: vi.fn(),
  developerSettings: vi.fn(),
  saveDeveloperSettings: vi.fn(),
  clearDeveloperTraces: vi.fn(),
  retryDeveloperJob: vi.fn(),
  developerDiagnostics: vi.fn(),
  developerLogs: vi.fn(),
  developerJobsPage: vi.fn(),
}));
vi.mock("../api", () => ({ knowledgeApi: api }));

const trace: Trace = {
  version: 1,
  totalMs: 2400,
  steps: [
    {
      kind: "plan", label: "Deciding what to look up", atMs: 0, ms: 600, action: "search_library", query: "CD3D",
      children: [{ kind: "model", label: "DeepSeek · Flash", atMs: 1, ms: 590, model: "deepseek/deepseek-flash", effort: "off", system: "You plan searches. Reply with one JSON object.", messages: [{ role: "user", content: "Question: What marks T cells?" }], reply: "{\"action\":\"search_library\"}", usage: { prompt_tokens: 812, completion_tokens: 21 } }],
    },
    { kind: "search", label: "Searched your library for “CD3D”", atMs: 610, results: [{ title: "Markers", kind: "library", where: "p. 2", text: "CD3D is a marker of T cells." }] },
    { kind: "write", label: "Writing the answer", atMs: 700, ms: 1600, style: "balanced", sources: ["[1] Markers"] },
    { kind: "cite", label: "Numbering the sources in reading order", atMs: 2390, sources: ["[1] Markers (pool 1)"], uncited: [] },
  ],
};

describe("the Trace tab", () => {
  beforeEach(() => Object.values(api).forEach((mock) => mock.mockReset()));

  it("shows each step and, opened, the exact prompt and reply", async () => {
    const user = userEvent.setup();
    const onCopy = vi.fn();
    api.messageTrace.mockResolvedValue(trace);
    render(<AnswerTrace sessionId="ses_1" messageId="msg_1" onCopy={onCopy} />);
    expect(await screen.findByText("4 steps")).toBeTruthy();
    expect(api.messageTrace).toHaveBeenCalledWith("ses_1", "msg_1");
    expect(screen.getByText("search_library “CD3D”")).toBeTruthy();
    expect(screen.getByText("1 found")).toBeTruthy();
    expect(screen.getByText("deepseek/deepseek-flash · off · 812 → 21 tokens")).toBeTruthy();
    await user.click(screen.getByText("DeepSeek · Flash"));
    expect(screen.getByText("You plan searches. Reply with one JSON object.")).toBeTruthy();
    expect(screen.getByText("Question: What marks T cells?")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: /Copy/ }));
    expect(onCopy).toHaveBeenCalledWith("Trace", JSON.stringify(trace, null, 2));
  });

  it("says why there is none", async () => {
    api.messageTrace.mockRejectedValue(new Error("No trace was kept for this answer. Turn on “Keep how answers are made” in Settings → Developer, then ask again."));
    render(<AnswerTrace sessionId="ses_1" messageId="msg_1" onCopy={vi.fn()} />);
    expect(await screen.findByText(/No trace was kept/)).toBeTruthy();
  });
});

describe("Settings → Developer", () => {
  const counts = { all: 215, failed: 12, queued: 1, running: 2, done: 200 };
  const sample = [
    { id: "job_1", kind: "digest", state: "failed", attempts: 3, error: "The model could not write the summary.", sourceId: "src_1", sourceTitle: "Markers", createdAt: "2026-09-30T08:00:00Z", updatedAt: "2026-09-30T08:01:00Z" },
    {
      id: "job_2", kind: "library_overview", state: "queued", attempts: 0, error: null,
      sourceId: null, sourceTitle: null, knowledgeBaseId: "kb_1", knowledgeBaseTitle: "Cell biology",
      createdAt: "2026-09-30T08:02:00Z", updatedAt: "2026-09-30T08:02:00Z",
    },
  ] satisfies BackgroundJob[];

  beforeEach(() => {
    Object.values(api).forEach((mock) => mock.mockReset());
    api.developerSettings.mockResolvedValue({ traces: false });
    api.saveDeveloperSettings.mockResolvedValue({ traces: true });
    api.developerLogs.mockResolvedValue([{ at: "2026-09-30T08:00:00Z", level: "warning", logger: "gunther.processing", message: "Knowledge job failed (RuntimeError)" }]);
    api.developerJobsPage.mockImplementation(async (state: string | null) => ({
      jobs: state ? sample.filter((item) => item.state === state) : sample, counts,
    }));
  });

  it("turns traces on and shows recent lines and jobs", async () => {
    const user = userEvent.setup();
    const onNotify = vi.fn();
    render(<DeveloperSettings onNotify={onNotify} />);
    expect(await screen.findByText("Knowledge job failed (RuntimeError)")).toBeTruthy();
    expect(api.developerLogs).toHaveBeenCalledWith("warning");
    expect(screen.getByText("Summary")).toBeTruthy();
    expect(screen.getByText("Markers")).toBeTruthy();
    expect(screen.getByText("Library overview")).toBeTruthy();
    expect(screen.getByText("Cell biology")).toBeTruthy();
    expect(screen.getByText("failed · 3 tries")).toBeTruthy();
    expect(screen.queryByLabelText("Method")).toBeNull();
    expect(screen.queryByRole("switch", { name: "Make outputs with skills" })).toBeNull();
    await user.click(screen.getByRole("switch", { name: "Keep how answers are made" }));
    expect(api.saveDeveloperSettings).toHaveBeenCalledWith({ traces: true });
    await waitFor(() => expect(onNotify).toHaveBeenCalledWith(expect.stringMatching(/choose Trace/)));
    await user.selectOptions(screen.getByLabelText("Which lines"), "info");
    await waitFor(() => expect(api.developerLogs).toHaveBeenLastCalledWith("info"));
  });

  it("distinguishes a failed trace read from Off, retries and clears the saved count", async () => {
    api.developerSettings.mockRejectedValueOnce(new Error("Unavailable")).mockResolvedValue({ traces: true, traceCount: 4 });
    api.clearDeveloperTraces.mockResolvedValue({ deleted: 4, traceCount: 0 });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const user = userEvent.setup();
    const onNotify = vi.fn();
    try {
      render(<DeveloperSettings onNotify={onNotify} />);
      const unavailable = await screen.findByText("Unavailable");
      expect(screen.queryByRole("switch")).toBeNull();
      await user.click(within(unavailable.closest(".setting-row")!).getByRole("button", { name: "Retry" }));
      expect(await screen.findByRole("switch")).toBeChecked();
      expect(screen.getByText("4 saved traces")).toBeVisible();
      const clear = screen.getByRole("button", { name: "Clear saved traces" });
      await user.click(clear);
      expect(api.clearDeveloperTraces).toHaveBeenCalledOnce();
      expect(await screen.findByText("0 saved traces")).toBeVisible();
      expect(clear).toBeDisabled();
      expect(screen.getByRole("switch")).toBeChecked();
      expect(api.saveDeveloperSettings).not.toHaveBeenCalled();
    } finally {
      confirm.mockRestore();
    }
  });

  it("filters recent lines and copies only the diagnostics response", async () => {
    const user = userEvent.setup();
    const snapshot = { platform: "linux", failedJobs: 1, recentWarnings: [{ message: "[redacted]" }] };
    api.developerDiagnostics.mockResolvedValue(snapshot);
    const copy = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    try {
      render(<DeveloperSettings onNotify={vi.fn()} />);
      const line = await screen.findByText("Knowledge job failed (RuntimeError)");
      const input = screen.getByRole("searchbox", { name: "Filter logs" });
      await user.type(input, "other module");
      expect(line).not.toBeInTheDocument();
      await user.clear(input);
      await user.type(input, "RUNTIME");
      expect(screen.getByText("Knowledge job failed (RuntimeError)")).toBeVisible();
      await user.click(screen.getByRole("button", { name: "Copy diagnostics" }));
      await waitFor(() => expect(copy).toHaveBeenCalledExactlyOnceWith(JSON.stringify(snapshot, null, 2)));
      expect(api.developerLogs).toHaveBeenCalledOnce();
    } finally {
      copy.mockRestore();
    }
  });

  it("uses global counts and requests failed work beyond the most recent page", async () => {
    const user = userEvent.setup();
    const success = { ...sample[0], state: "done", sourceTitle: "Finished article", error: null };
    const late = { ...sample[0], id: "older", sourceTitle: "Old failure", kind: "rebuild_search_index" };
    api.developerJobsPage.mockResolvedValueOnce({ jobs: [success], counts }).mockResolvedValueOnce({ jobs: [late], counts });
    render(<DeveloperSettings onNotify={vi.fn()} />);
    const failed = await screen.findByRole("button", { name: "Failed 12" });
    expect(api.developerJobsPage).toHaveBeenCalledExactlyOnceWith(null);
    expect(screen.getByRole("button", { name: "All 215" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Done 200" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Running 2" })).toBeVisible();
    expect(screen.getByText("Finished article")).toBeVisible();
    await user.click(failed);
    expect(await screen.findByText("Old failure")).toBeVisible();
    expect(screen.getByText("rebuild search index")).toBeVisible();
    expect(api.developerJobsPage).toHaveBeenLastCalledWith("failed");
    expect(screen.queryByText("Finished article")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Done 200" }));
    expect(api.developerJobsPage).toHaveBeenLastCalledWith("done");
  });

  it.each(["logs", "jobs"])("shows a recoverable alert on %s failure without hiding the healthy section", async (section) => {
    const user = userEvent.setup();
    const logs = section === "logs";
    const failing = logs ? api.developerLogs : api.developerJobsPage;
    failing.mockRejectedValueOnce(new Error("unavailable"));
    render(<DeveloperSettings onNotify={vi.fn()} />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(logs ? "Logs unavailable" : "Jobs unavailable");
    expect(screen.getByText(logs ? "Markers" : "Knowledge job failed (RuntimeError)")).toBeVisible();
    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(logs ? "Knowledge job failed (RuntimeError)" : "Markers")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(failing).toHaveBeenCalledTimes(2);
    expect(logs ? api.developerJobsPage : api.developerLogs).toHaveBeenCalledOnce();
    failing.mockRejectedValueOnce(new Error("unavailable"));
    await user.click(screen.getByRole("button", { name: "Refresh" }));
    await screen.findByRole("alert");
    expect(screen.queryByText(logs ? "Knowledge job failed (RuntimeError)" : "Markers")).toBeNull();
    expect(screen.getByText(logs ? "Markers" : "Knowledge job failed (RuntimeError)")).toBeVisible();
  });

  it("shows exactly one empty-log message with and without a search", async () => {
    api.developerLogs.mockResolvedValue([]);
    render(<DeveloperSettings onNotify={vi.fn()} />);
    expect(await screen.findAllByText("Nothing yet.")).toHaveLength(1);
    await userEvent.type(screen.getByRole("searchbox", { name: "Filter logs" }), "text");
    expect(screen.getAllByText("No matching lines.")).toHaveLength(1);
    expect(screen.queryByText("Nothing yet.")).toBeNull();
  });

  it.each([true, false])("supersedes a slow Refresh and rereads the active filter and counts after Retry (accepted: %s)", async (accepted) => {
    const user = userEvent.setup();
    const onNotify = vi.fn();
    render(<DeveloperSettings onNotify={onNotify} />);
    await user.click(await screen.findByRole("button", { name: "Failed 12" }));
    const retry = await screen.findByRole("button", { name: "Retry" });
    let resolveRefresh!: (page: { jobs: BackgroundJob[]; counts: typeof counts }) => void;
    const earlier = new Promise<{ jobs: BackgroundJob[]; counts: typeof counts }>((resolve) => { resolveRefresh = resolve; });
    api.developerJobsPage.mockReturnValueOnce(earlier).mockResolvedValueOnce({
      jobs: [], counts: { ...counts, failed: 11, queued: 2 },
    });
    if (accepted) api.retryDeveloperJob.mockResolvedValue({ ...sample[0], state: "queued", error: null });
    else api.retryDeveloperJob.mockRejectedValue({ status: 409, message: "Only failed jobs can be retried." });
    await user.click(screen.getByRole("button", { name: "Refresh" }));
    await user.click(retry);
    expect(api.retryDeveloperJob).toHaveBeenCalledExactlyOnceWith("job_1");
    expect(await screen.findByRole("button", { name: "Failed 11" })).toHaveAttribute("aria-pressed", "true");
    expect(api.developerJobsPage.mock.calls).toEqual([[null], ["failed"], ["failed"], ["failed"]]);
    expect(screen.getByRole("button", { name: "Queued 2" })).toBeVisible();
    expect(onNotify).toHaveBeenCalledWith(expect.stringContaining(accepted ? "queued for retry" : "Could not retry"));
    await act(async () => resolveRefresh({ jobs: sample, counts }));
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.getByRole("button", { name: "Failed 11" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByText("Markers")).toBeNull();
  });

  it("reloads a new trace consumer when another consumer clears before its preference read resolves", async () => {
    let finishOld!: (value: { traces: boolean; traceCount: number }) => void;
    const old = new Promise<{ traces: boolean; traceCount: number }>((resolve) => { finishOld = resolve; });
    api.developerSettings.mockResolvedValueOnce({ traces: true, traceCount: 5 })
      .mockReturnValueOnce(old).mockResolvedValueOnce({ traces: true, traceCount: 0 });
    api.clearDeveloperTraces.mockResolvedValue({ deleted: 5, traceCount: 0 });
    function Consumer({ label }: { label: string }) {
      const traces = useTraces();
      return <button type="button" disabled={traces.loading} onClick={() => void traces.clear()}>
        {label} {traces.loading ? "Loading" : traces.on ? "On" : "Off"} {traces.traceCount}
      </button>;
    }
    render(<><Consumer label="First" /><Consumer label="New" /></>);
    const clear = await screen.findByRole("button", { name: "First On 5" });
    expect(screen.getByRole("button", { name: "New Loading 0" })).toBeDisabled();
    await userEvent.click(clear);
    expect(await screen.findByRole("button", { name: "New On 0" })).toBeEnabled();
    expect(api.developerSettings).toHaveBeenCalledTimes(3);
    expect(clear).toHaveTextContent("First On 0");
    await act(async () => finishOld({ traces: false, traceCount: 5 }));
    expect(screen.queryByText(/New Off/)).toBeNull();
    expect(screen.getByRole("button", { name: "New On 0" })).toBeEnabled();
  });
});
