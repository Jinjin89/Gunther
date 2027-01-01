// @vitest-environment jsdom
import "../test/setup";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import type { DictationText } from "../services/dictationText";
import type { DictationCompletion, DictationState } from "../services/useDictation";
import type { CompleteResult, DictationEvent, DictationOutcome, DictationRequest, StopResult, VisibleOutcome } from "./bridge";
import DictationWindowApp from "./DictationWindowApp";

type HookOptions = {
  onComplete: (text: string, outcome: DictationCompletion, warning?: string) => void;
  onError: (message: string, warning?: string) => void;
};

const mock = vi.hoisted(() => ({
  options: null as HookOptions | null,
  onText: null as ((text: string) => void) | null,
  request: null as ((event: DictationEvent) => void) | null,
  listen: vi.fn<(handler: (event: DictationEvent) => void) => Promise<() => void>>(),
  realCapture: false,
  capture: { state: "idle" as DictationState, transcript: "", pieces: [] as DictationText, error: null as string | null },
  levelListener: null as ((level: number) => void) | null,
  levelRef: { current: 0 },
  subscribeLevel: vi.fn((fn: (level: number) => void) => {
    mock.levelListener = fn;
    fn(mock.levelRef.current);
    return () => { if (mock.levelListener === fn) mock.levelListener = null; };
  }),
  finishNow: vi.fn(),
  snapshot: vi.fn<() => Promise<DictationRequest>>(),
  start: vi.fn(),
  stop: vi.fn(),
  cancel: vi.fn(),
  complete: vi.fn<(takeId: number, outcome: DictationOutcome) => Promise<CompleteResult>>(),
  stopWindow: vi.fn<(takeId: number, revision: number) => Promise<StopResult>>(),
  drag: vi.fn(),
}));

vi.mock("../services/useDictation", async (importOriginal) => {
  const real = await importOriginal<typeof import("../services/useDictation")>();
  return {
    ...real,
    useDictation: (onText: (text: string) => void, options: HookOptions) => {
      if (mock.realCapture) return real.useDictation(onText, options);
      mock.options = options;
      mock.onText = onText;
      return {
        ...mock.capture,
        levelRef: mock.levelRef,
        subscribeLevel: mock.subscribeLevel,
        start: mock.start,
        stop: mock.stop,
        cancel: mock.cancel,
        finishNow: mock.finishNow,
      };
    },
  };
});

vi.mock("./bridge", () => ({
  listenForDictation: mock.listen,
  pendingDictationRequest: () => mock.snapshot(),
  completeDictation: (takeId: number, outcome: DictationOutcome) => mock.complete(takeId, outcome),
  stopDictation: (takeId: number, revision: number) => mock.stopWindow(takeId, revision),
  dragDictation: () => mock.drag(),
}));

const startRequest: DictationRequest = { revision: 1, takeId: 1, action: "start" };
const stopRequest: DictationRequest = { revision: 2, takeId: 1, action: "stop" };
const nextStart: DictationRequest = { revision: 5, takeId: 5, action: "start" };
const ignored: CompleteResult = { status: "ignored", copied: false };

function outcomeRequest(outcome: VisibleOutcome, revision = 3) {
  return { revision, takeId: 1, action: "outcome" as const, outcome };
}

function reported(request: ReturnType<typeof outcomeRequest>, status: CompleteResult["status"] = "applied"): CompleteResult {
  return { status, copied: request.outcome.copied, request };
}

const idleRequest: DictationRequest = { revision: 3, takeId: 1, action: "idle" };
const copyRefused = outcomeRequest({
  kind: "copy_failed", copied: false, text: "保留下来的文字。", message: "无法完成复制，文字已保留。",
});

beforeEach(() => {
  mock.options = null;
  mock.onText = null;
  mock.request = null;
  mock.listen.mockReset().mockImplementation(async (handler) => {
    mock.request = handler;
    return vi.fn<() => void>();
  });
  mock.realCapture = false;
  mock.capture = { state: "starting", transcript: "", pieces: [], error: null };
  mock.levelListener = null;
  mock.levelRef.current = 0;
  mock.subscribeLevel.mockClear();
  mock.finishNow.mockReset();
  mock.snapshot.mockReset().mockResolvedValue(startRequest);
  mock.start.mockReset().mockResolvedValue(undefined);
  mock.stop.mockReset().mockReturnValue("stopping");
  mock.cancel.mockReset();
  mock.complete.mockReset().mockResolvedValue({ status: "applied", copied: false });
  mock.stopWindow.mockReset().mockResolvedValue({ status: "applied", request: stopRequest });
  mock.drag.mockReset().mockResolvedValue(undefined);
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

async function openPanel() {
  const view = render(<DictationWindowApp />);
  await waitFor(() => expect(mock.start).toHaveBeenCalledTimes(1));
  return {
    unmount: view.unmount,
    signal: view.container.querySelector<HTMLElement>(".dictation-signal")!,
    capture(state: DictationState, transcript = "", level = 0, pieces: DictationText = [], error: string | null = null) {
      mock.levelRef.current = level;
      mock.capture = { state, transcript, pieces, error };
      mock.onText!(transcript);
      mock.levelListener?.(level);
      view.rerender(<DictationWindowApp />);
    },
  };
}

function deliver(event: DictationEvent) {
  act(() => mock.request!(event));
}

async function deliverOutcome(snapshot: ReturnType<typeof outcomeRequest>) {
  const { takeId, revision, action } = snapshot;
  mock.snapshot.mockResolvedValueOnce(snapshot);
  await act(async () => { mock.request!({ takeId, revision, action }); });
}

const preview = () => screen.getByLabelText("Transcribed text");
const stopButton = () => screen.getByRole("button", { name: "Stop voice input" });
const dismissButton = () => screen.getByRole("button", { name: "Dismiss voice input" });

it("handles shortcut Stop while backend readiness is still pending on cold startup", async () => {
  const ready = deferred<void>();
  const ensureBackendReady = vi.fn(() => ready.promise);
  vi.doMock("../api", () => ({ ensureBackendReady }));
  vi.doMock("../App", () => ({ default: () => null }));
  vi.doMock("../capture/CaptureWindowApp", () => ({ default: () => null }));
  const { createRoot } = await import("react-dom/client");
  const container = document.createElement("div");
  container.id = "root";
  document.body.append(container);
  const root = createRoot(container);
  vi.doMock("react-dom/client", () => ({ createRoot: () => root }));
  const previousUrl = window.location.href;
  try {
    window.history.replaceState(null, "", "?surface=dictation");
    await act(async () => { await import("../main"); });
    expect(ensureBackendReady).toHaveBeenCalledOnce();
    expect(mock.start).toHaveBeenCalledOnce();
    deliver(stopRequest);
    expect(mock.stop).toHaveBeenCalledOnce();
    await act(async () => ready.reject(new Error("Unavailable")));
    expect(preview()).toBeVisible();
  } finally {
    act(() => root.unmount());
    container.remove();
    window.history.replaceState(null, "", previousUrl);
    vi.doUnmock("react-dom/client");
    vi.doUnmock("../App");
    vi.doUnmock("../capture/CaptureWindowApp");
    vi.doUnmock("../api");
  }
});

it("shows startup, capture and finishing using the actual microphone state", async () => {
  const panel = await openPanel();
  expect(screen.getByRole("status")).toHaveTextContent("Voice input");
  expect(preview()).toHaveTextContent("Starting…");
  expect(preview()).toHaveClass("is-empty");
  expect(panel.signal).toHaveClass("is-starting");
  expect(panel.signal).not.toHaveAttribute("style");

  panel.capture("listening", "", 0.6);
  expect(preview()).toHaveTextContent("Listening…");
  expect(panel.signal).toHaveClass("is-listening");
  expect(panel.signal).toHaveStyle({ opacity: "0.78" });

  deliver(stopRequest);
  expect(mock.stop).toHaveBeenCalledTimes(1);
  expect(mock.snapshot).toHaveBeenCalledTimes(2); // At mount and once the listener attaches.
  panel.capture("finishing", "听到的文字", 0.6);
  expect(screen.getByRole("status")).toHaveTextContent("Finishing…");
  expect(preview()).toHaveTextContent("听到的文字");
  expect(panel.signal).not.toHaveClass("is-starting");
  expect(panel.signal).not.toHaveClass("is-listening");
  expect(panel.signal.style.opacity).toBe("");
  expect(panel.signal.style.transform).toBe("");
});

it.each([["MacIntel", "⌥Space"], ["Win32", "Alt+Space"]])("formats the voice input shortcut on %s", async (platform, shortcut) => {
  vi.spyOn(navigator, "platform", "get").mockReturnValue(platform);
  await openPanel();
  expect(screen.getByText(shortcut)).toBeVisible();
  expect(stopButton()).toHaveAttribute("title", `Stop voice input · ${shortcut}`);

  await deliverOutcome(copyRefused);
  expect(screen.getByRole("button", { name: "Retry copy" })).toBeVisible();
  expect(dismissButton()).toHaveAttribute("title", "Dismiss voice input");
});

it("follows the transcript until the reader scrolls up and resumes near the bottom", async () => {
  const panel = await openPanel();
  const pane = preview();
  let height = 200;
  Object.defineProperties(pane, {
    clientHeight: { value: 44 },
    scrollHeight: { get: () => height },
  });

  panel.capture("listening", "First lines of the live transcript.");
  expect(pane.scrollTop).toBe(height);
  pane.scrollTop = 40;
  fireEvent.scroll(pane);
  height += 40;
  panel.capture("listening", "First lines of the live transcript. A few more words follow.");
  expect(pane.scrollTop).toBe(40);

  pane.scrollTop = height - pane.clientHeight - 12;
  fireEvent.scroll(pane);
  height += 40;
  panel.capture("listening", "First lines of the live transcript. A few more words follow. More dictation.");
  expect(pane.scrollTop).toBe(height);

  pane.scrollTop = 40;
  fireEvent.scroll(pane);
  deliver(nextStart);
  height = 100;
  panel.capture("listening", "A new take.");
  expect(pane.scrollTop).toBe(height);
});

it("keeps the terminal presentation until native completion and clears on native dismissal", async () => {
  const panel = await openPanel();
  const terminal = deferred<CompleteResult>();
  mock.complete.mockReturnValueOnce(terminal.promise);
  fireEvent.click(stopButton());
  expect(mock.stopWindow).toHaveBeenCalledExactlyOnceWith(1, 1);
  expect(mock.complete).not.toHaveBeenCalled();
  deliver(stopRequest);
  panel.capture("finishing", "语音预览。");

  act(() => { mock.options!.onComplete("完整的语音文字。", "completed"); });
  panel.capture("idle", "完整的语音文字。");
  expect(mock.complete).toHaveBeenCalledExactlyOnceWith(1, { kind: "completed", text: "完整的语音文字。" });
  expect(screen.getByRole("status")).toHaveTextContent("Finishing…");
  expect(preview()).toHaveTextContent("完整的语音文字。");

  await act(async () => terminal.resolve({ status: "applied", copied: true }));
  deliver({ revision: 3, takeId: 1, action: "idle" });
  expect(preview()).not.toHaveTextContent("完整的语音文字。");
});

it("settles a no-speech take through native closure without asking for dismissal", async () => {
  const panel = await openPanel();
  const terminal = deferred<CompleteResult>();
  mock.complete.mockReturnValueOnce(terminal.promise);
  deliver(stopRequest);
  panel.capture("idle");

  act(() => { mock.options!.onComplete("", "no_speech"); });
  expect(mock.complete).toHaveBeenCalledExactlyOnceWith(1, { kind: "no_speech" });
  expect(screen.getByRole("status")).toHaveTextContent("Finishing…");
  await act(async () => terminal.resolve({ status: "applied", copied: false, request: idleRequest }));

  expect(screen.getByRole("status")).toHaveTextContent("Voice input");
  expect(preview()).toHaveTextContent("Starting…");
  expect(preview()).toHaveClass("is-empty");
  expect(screen.queryByRole("button", { name: "Dismiss voice input" })).not.toBeInTheDocument();
  expect(mock.stopWindow).not.toHaveBeenCalled();
  deliver(nextStart);
  expect(mock.start).toHaveBeenCalledTimes(2);
});

it("releases the microphone when native rolls back a delivered Start to a newer idle revision", async () => {
  const panel = await openPanel();
  panel.capture("listening", "Discard this take");
  deliver({ revision: 2, takeId: 0, action: "idle" });
  expect(mock.cancel).toHaveBeenCalledOnce();
  expect(preview()).toHaveTextContent("Starting…");
  deliver(startRequest);
  await act(async () => mock.options!.onComplete("Late words", "completed"));
  expect(mock.start).toHaveBeenCalledOnce();
  expect(mock.complete).not.toHaveBeenCalled();
  deliver(nextStart);
  expect(mock.start).toHaveBeenCalledTimes(2);
});

it("keeps a settled empty take idle when an older initial snapshot arrives", async () => {
  const initial = deferred<DictationRequest>();
  mock.snapshot.mockReturnValueOnce(initial.promise);
  mock.complete.mockResolvedValueOnce({ status: "applied", copied: false, request: idleRequest });
  render(<DictationWindowApp />);
  await waitFor(() => expect(mock.snapshot).toHaveBeenCalledTimes(1));
  deliver(startRequest);
  deliver(stopRequest);
  await act(async () => mock.options!.onComplete("", "no_speech"));
  expect(preview()).toHaveTextContent("Starting…");

  await act(async () => initial.resolve(stopRequest));
  expect(preview()).toHaveTextContent("Starting…");
  expect(mock.start).toHaveBeenCalledTimes(1);
  expect(mock.stop).toHaveBeenCalledTimes(1);
  expect(mock.complete).toHaveBeenCalledTimes(1);
});

it("reports cancellation before capture for the current take", async () => {
  await openPanel();
  deliver(stopRequest);
  await act(async () => mock.options!.onComplete("", "cancelled"));
  expect(mock.complete).toHaveBeenCalledExactlyOnceWith(1, { kind: "cancelled" });
});

it("settles an unseen stop snapshot without starting or calling the capture hook", async () => {
  mock.snapshot.mockResolvedValue({ revision: 8, takeId: 7, action: "stop" });
  render(<DictationWindowApp />);
  await waitFor(() => expect(mock.complete).toHaveBeenCalledExactlyOnceWith(7, { kind: "cancelled" }));
  expect(mock.start).not.toHaveBeenCalled();
  expect(mock.stop).not.toHaveBeenCalled();
  deliver({ revision: 7, takeId: 7, action: "start" });
  expect(mock.start).not.toHaveBeenCalled();
});

it.each([
  { revision: 4, takeId: 1, action: "idle" } as const,
  nextStart,
])("cancels a locally owned capture when $action supersedes it", async (event) => {
  await openPanel();
  mock.cancel.mockImplementationOnce(() => {
    mock.options!.onComplete("Retired take", "completed");
  });
  deliver(event);

  expect(mock.cancel).toHaveBeenCalledTimes(1);
  expect(mock.complete).not.toHaveBeenCalled();
  expect(mock.start).toHaveBeenCalledTimes(event.action === "start" ? 2 : 1);
});

it("cancels on an outcome notice before fetching its details and ignores the stale reply", async () => {
  await openPanel();
  const details = deferred<DictationRequest>();
  mock.snapshot.mockReturnValueOnce(details.promise);
  deliver({ revision: copyRefused.revision, takeId: copyRefused.takeId, action: "outcome" });

  expect(mock.cancel).toHaveBeenCalledTimes(1);
  expect(mock.snapshot).toHaveBeenCalledTimes(3);
  deliver(nextStart);
  await act(async () => details.resolve(copyRefused));
  expect(mock.start).toHaveBeenCalledTimes(2);
  expect(mock.cancel).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(preview()).toHaveTextContent("Starting…");
});

it("sends the displayed take and revision when Dismiss races a new Start", async () => {
  await openPanel();
  const failure = outcomeRequest({ kind: "error", copied: false, message: "Service disconnected" });
  await deliverOutcome(failure);
  const dismiss = dismissButton();

  act(() => {
    mock.request!(nextStart);
    fireEvent.click(dismiss);
  });

  expect(mock.stopWindow).toHaveBeenCalledExactlyOnceWith(failure.takeId, failure.revision);
  expect(mock.start).toHaveBeenCalledTimes(2);
});

it("retains the latest preview and reports capture and transcription errors", async () => {
  const panel = await openPanel();
  const terminal = deferred<CompleteResult>();
  mock.complete.mockReturnValueOnce(terminal.promise);
  panel.capture("idle");
  const text = "保留的预览";
  const message = "The transcription service timed out.";
  act(() => {
    mock.onText!(text);
    mock.options!.onError(message);
  });
  expect(mock.complete).toHaveBeenCalledExactlyOnceWith(1, { kind: "error", text, message });
  expect(screen.getByRole("status")).toHaveTextContent("Finishing…");
  expect(preview()).toHaveTextContent(text);

  await act(async () => terminal.resolve(reported(outcomeRequest({ kind: "error", copied: false, text, message }))));
  expect(screen.getByRole("alert")).toHaveTextContent(message);
  expect(preview()).toHaveTextContent(text);
  const copy = screen.getByRole("button", { name: "Copy" });
  expect(copy).toBeVisible();
  mock.complete.mockResolvedValueOnce({ status: "applied", copied: true });
  await act(async () => { fireEvent.click(copy); });
  expect(mock.complete).toHaveBeenLastCalledWith(1, { kind: "completed", text });
});

it.each(["rejected", "stale", "busy"] as const)("keeps the live preview and session through a %s Cancel", async (status) => {
  const panel = await openPanel();
  panel.capture("listening", "听到的文字");
  deliver(stopRequest);
  panel.capture("finishing", "听到的文字");
  const cancel = screen.getByRole("button", { name: "Cancel voice input" });
  expect(cancel).toHaveAttribute("title", "Cancel voice input");

  mock.snapshot.mockResolvedValueOnce(stopRequest);
  if (status === "rejected") mock.stopWindow.mockRejectedValueOnce(new Error("close failed"));
  else mock.stopWindow.mockResolvedValueOnce({ status, request: stopRequest });
  await act(async () => { fireEvent.click(cancel); });
  expect(mock.cancel).not.toHaveBeenCalled();
  expect(mock.snapshot).toHaveBeenCalledTimes(3);
  expect(preview()).toHaveTextContent("听到的文字");
  expect(cancel).toBeEnabled();
  expect(mock.stopWindow).toHaveBeenCalledExactlyOnceWith(stopRequest.takeId, stopRequest.revision);
  expect(screen.getByRole("alert")).toHaveTextContent("Could not close voice input. Try again.");

  await deliverOutcome(outcomeRequest({ kind: "error", copied: false, text: "   ", message: "No connection" }));
  expect(mock.cancel).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("button", { name: "Copy" })).not.toBeInTheDocument();
  expect(dismissButton()).toBeVisible();
});

it.each(["stale", "applied"] as const)("recovers missed Stop from a %s reply without retargeting the button", async (status) => {
  const panel = await openPanel();
  panel.capture("listening", "Still recording");
  mock.stopWindow.mockResolvedValueOnce({ status, request: stopRequest });
  mock.snapshot.mockResolvedValueOnce(stopRequest);
  await act(async () => { fireEvent.click(stopButton()); });
  expect(mock.stopWindow).toHaveBeenCalledExactlyOnceWith(1, 1);
  expect(mock.stop).toHaveBeenCalledOnce();
  expect(mock.cancel).not.toHaveBeenCalled();
  expect(mock.snapshot).toHaveBeenCalledTimes(status === "stale" ? 3 : 2);
  deliver(stopRequest);
  expect(mock.stop).toHaveBeenCalledOnce();
});

it("keeps capture until an accepted Cancel returns idle even if the native event is lost", async () => {
  const panel = await openPanel();
  deliver(stopRequest);
  panel.capture("finishing", "Pending draft");
  const closing = deferred<StopResult>();
  mock.stopWindow.mockReturnValueOnce(closing.promise);
  fireEvent.click(screen.getByRole("button", { name: "Cancel voice input" }));
  expect(mock.cancel).not.toHaveBeenCalled();
  expect(preview()).toHaveTextContent("Pending draft");
  await act(async () => closing.resolve({ status: "applied", request: idleRequest }));
  expect(mock.cancel).toHaveBeenCalledOnce();
  expect(preview()).toHaveTextContent("Starting…");
  expect(preview()).not.toHaveTextContent("Pending draft");
});

it("reconciles a rejected Stop that was already applied", async () => {
  await openPanel();
  mock.stopWindow.mockRejectedValueOnce(new Error("Lost response"));
  mock.snapshot.mockResolvedValueOnce(stopRequest);
  await act(async () => { fireEvent.click(stopButton()); });
  expect(mock.stop).toHaveBeenCalledOnce();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("detects a lost Stop in a visible panel and stops polling immediately after acceptance", async () => {
  vi.useFakeTimers();
  try {
    mock.capture.state = "listening";
    const view = render(<DictationWindowApp />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(mock.start).toHaveBeenCalledOnce();
    const read = deferred<DictationRequest>();
    mock.snapshot.mockReturnValueOnce(read.promise);
    await act(async () => vi.advanceTimersByTimeAsync(2_000));
    expect(mock.snapshot).toHaveBeenCalledTimes(3);
    expect(mock.stop).not.toHaveBeenCalled();
    await act(async () => read.resolve(stopRequest));
    expect(mock.stop).toHaveBeenCalledOnce();
    expect(mock.stopWindow).not.toHaveBeenCalled();
    mock.capture.state = "finishing";
    view.rerender(<DictationWindowApp />);
    await act(async () => vi.advanceTimersByTimeAsync(3_000));
    expect(mock.snapshot).toHaveBeenCalledTimes(4); // One coalesced read follows the slow read.
    expect(mock.stop).toHaveBeenCalledOnce();
    expect(mock.cancel).not.toHaveBeenCalled();
  } finally {
    vi.useRealTimers();
  }
});

it("loads the take through a hung listener, retries registration and removes the late listener", async () => {
  vi.useFakeTimers();
  try {
    const registration = deferred<() => void>();
    const removeLate = vi.fn<() => void>();
    const removeActive = vi.fn<() => void>();
    mock.listen.mockReturnValueOnce(registration.promise).mockImplementationOnce(async (handler) => {
      mock.request = handler;
      return removeActive;
    });
    const panel = render(<DictationWindowApp />);
    const detached = mock.listen.mock.calls[0]![0];
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(mock.start).toHaveBeenCalledOnce();
    expect(mock.request).toBeNull();
    await act(async () => vi.advanceTimersByTimeAsync(5_500));
    expect(mock.listen).toHaveBeenCalledTimes(2);
    act(() => detached(stopRequest));
    expect(mock.stop).not.toHaveBeenCalled();
    await act(async () => registration.resolve(removeLate));
    expect(removeLate).toHaveBeenCalledOnce();
    deliver(stopRequest);
    expect(mock.stop).toHaveBeenCalledOnce();
    panel.unmount();
    expect(removeActive).toHaveBeenCalledOnce();
    expect(removeLate).toHaveBeenCalledOnce();
  } finally {
    vi.useRealTimers();
  }
});

it("coalesces wake and registration into one fresh read after an old idle snapshot", async () => {
  const first = deferred<DictationRequest>();
  const registration = deferred<() => void>();
  mock.listen.mockReturnValueOnce(registration.promise);
  mock.snapshot.mockReturnValueOnce(first.promise).mockResolvedValueOnce(startRequest);
  render(<DictationWindowApp />);
  expect(mock.snapshot).toHaveBeenCalledOnce();
  // A Start is published while the old idle read and listener registration are pending.
  await act(async () => {
    registration.resolve(vi.fn<() => void>());
    window.dispatchEvent(new Event("pageshow"));
    window.dispatchEvent(new Event("pageshow"));
  });
  expect(mock.snapshot).toHaveBeenCalledOnce();
  expect(mock.start).not.toHaveBeenCalled();
  await act(async () => first.resolve({ revision: 0, takeId: 0, action: "idle" }));
  expect(mock.snapshot).toHaveBeenCalledTimes(2);
  expect(mock.start).toHaveBeenCalledOnce();
});

it("recovers a missed Start when the post-registration read fails after an idle snapshot", async () => {
  vi.useFakeTimers();
  try {
    const first = deferred<DictationRequest>();
    mock.snapshot.mockReturnValueOnce(first.promise)
      .mockRejectedValueOnce(new Error("Bridge busy"))
      .mockResolvedValueOnce(startRequest);
    render(<DictationWindowApp />);
    // Start happened before attachment. Resolving the older read now triggers
    // the queued reconciliation, and only that read fails.
    await act(async () => vi.advanceTimersByTimeAsync(0));
    await act(async () => first.resolve({ revision: 0, takeId: 0, action: "idle" }));
    expect(mock.snapshot).toHaveBeenCalledTimes(2);
    expect(mock.start).not.toHaveBeenCalled();
    await act(async () => vi.advanceTimersByTimeAsync(1_000));
    expect(mock.listen).toHaveBeenCalledOnce();
    expect(mock.snapshot).toHaveBeenCalledTimes(3);
    expect(mock.start).toHaveBeenCalledOnce();
  } finally {
    vi.useRealTimers();
  }
});

it.each(["newer notification", "unmount"])("ends repeated idle reconciliation retries on %s", async (end) => {
  vi.useFakeTimers();
  try {
    mock.snapshot.mockResolvedValueOnce({ revision: 0, takeId: 0, action: "idle" })
      .mockRejectedValue(new Error("Bridge busy"));
    const panel = render(<DictationWindowApp />);
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(mock.snapshot).toHaveBeenCalledTimes(2);
    await act(async () => vi.advanceTimersByTimeAsync(1_000));
    expect(mock.snapshot).toHaveBeenCalledTimes(3);
    if (end === "unmount") panel.unmount();
    else deliver(idleRequest);
    await act(async () => vi.advanceTimersByTimeAsync(5_000));
    expect(mock.snapshot).toHaveBeenCalledTimes(3);
    expect(mock.listen).toHaveBeenCalledOnce();
    expect(mock.start).not.toHaveBeenCalled();
  } finally {
    vi.useRealTimers();
  }
});

it("retries initial listener registration, reconciles on success and detaches on unmount", async () => {
  mock.listen.mockRejectedValueOnce(new Error("Bridge starting"));
  vi.useFakeTimers();
  try {
    const panel = render(<DictationWindowApp />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(mock.start).toHaveBeenCalledOnce();
    expect(mock.request).toBeNull();
    const unlisten = vi.fn<() => void>();
    mock.listen.mockImplementationOnce(async (handler) => {
      mock.request = handler;
      return unlisten;
    });
    await act(async () => vi.advanceTimersByTimeAsync(500));
    expect(mock.listen).toHaveBeenCalledTimes(2);
    expect(mock.snapshot).toHaveBeenCalledTimes(3);
    expect(mock.start).toHaveBeenCalledOnce();
    deliver(stopRequest);
    expect(mock.stop).toHaveBeenCalledOnce();
    panel.unmount();
    expect(unlisten).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(mock.listen).toHaveBeenCalledTimes(2);
    expect(mock.snapshot).toHaveBeenCalledTimes(3);
  } finally {
    vi.useRealTimers();
  }
});

it("settles Stop when the hook has already gone idle", async () => {
  await openPanel();
  mock.stop.mockReturnValueOnce("idle");
  await act(async () => { mock.request!(stopRequest); });
  expect(mock.complete).toHaveBeenCalledExactlyOnceWith(1, { kind: "cancelled" });
});

it("makes a stalled submission and a stalled Retry read retryable and ignores both late replies", async () => {
  await openPanel();
  deliver(stopRequest);
  vi.useFakeTimers();
  try {
    const lost = deferred<CompleteResult>();
    const read = deferred<DictationRequest>();
    const second = deferred<CompleteResult>();
    mock.complete.mockReturnValueOnce(lost.promise).mockReturnValueOnce(second.promise);
    mock.snapshot.mockReturnValueOnce(read.promise).mockResolvedValueOnce(stopRequest);
    const retry = () => screen.getByRole("button", { name: "Retry" });
    act(() => { mock.options!.onComplete("Retained", "completed"); });
    await act(async () => vi.advanceTimersByTimeAsync(7_999));
    expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
    await act(async () => vi.advanceTimersByTimeAsync(1));
    expect(screen.getByRole("alert")).toHaveTextContent("Please retry");
    expect(preview()).toHaveTextContent("Retained");
    fireEvent.click(retry());
    await act(async () => vi.advanceTimersByTimeAsync(5_000));
    expect(mock.complete).toHaveBeenCalledOnce();
    expect(retry()).toBeEnabled();
    await act(async () => { fireEvent.click(retry()); });
    expect(mock.complete).toHaveBeenCalledTimes(2);
    expect(mock.complete.mock.calls[1]).toEqual(mock.complete.mock.calls[0]);
    await act(async () => {
      lost.resolve({ status: "applied", copied: true, request: idleRequest });
      read.resolve(nextStart);
    });
    expect(preview()).toHaveTextContent("Retained");
    expect(mock.start).toHaveBeenCalledOnce();
    expect(mock.stopWindow).not.toHaveBeenCalled();
    await act(async () => second.resolve(reported(copyRefused, "copy_failed")));
    expect(screen.getByRole("button", { name: "Retry copy" })).toBeEnabled();
  } finally {
    vi.useRealTimers();
  }
});

it.each(["idle", "partial_copied"] as const)("accepts an authoritative %s after a timed-out completion without a false failure or duplicate", async (kind) => {
  await openPanel();
  deliver(stopRequest);
  vi.useFakeTimers();
  try {
    const warning = "Some audio was lost.";
    const text = "Already copied";
    const message = `Copied partial text. ${warning}`;
    mock.complete.mockReturnValueOnce(new Promise(() => {}));
    act(() => { mock.options!.onComplete(text, "completed", kind === "idle" ? undefined : warning); });
    await act(async () => vi.advanceTimersByTimeAsync(8_000));
    mock.snapshot.mockResolvedValueOnce(kind === "idle" ? idleRequest : outcomeRequest({
      kind, copied: true, text, message,
    }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Retry" })); });
    expect(mock.complete).toHaveBeenCalledOnce();
    expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
    if (kind === "idle") {
      expect(preview()).toHaveTextContent("Starting…");
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    } else {
      expect(preview()).toHaveTextContent(text);
      expect(screen.getByRole("alert").textContent).toBe(message);
      expect(dismissButton()).toBeVisible();
    }
  } finally {
    vi.useRealTimers();
  }
});

it("bounds a stalled Stop, keeps the preview and ignores a late reply after a second attempt", async () => {
  const panel = await openPanel();
  panel.capture("listening", "Retained speech");
  vi.useFakeTimers();
  try {
    const stalled = deferred<StopResult>();
    mock.stopWindow.mockReturnValueOnce(stalled.promise);
    fireEvent.click(stopButton());
    await act(async () => vi.advanceTimersByTimeAsync(5_000));
    expect(screen.getByRole("alert")).toHaveTextContent("Try stopping again");
    expect(preview()).toHaveTextContent("Retained speech");
    expect(mock.cancel).not.toHaveBeenCalled();
    await act(async () => { fireEvent.click(stopButton()); });
    expect(mock.stop).toHaveBeenCalledOnce();
    await act(async () => stalled.resolve({ status: "applied", request: nextStart }));
    expect(mock.start).toHaveBeenCalledOnce();
  } finally {
    vi.useRealTimers();
  }
});

it.each(["before", "after"])("forwards the loss notice when a fatal error reaches the panel %s Stop", async (delivery) => {
  const panel = await openPanel();
  const warning = "A segment is missing.";
  const message = "Provider disconnected.";
  const text = "Retained preview.";
  panel.capture("listening", text);
  const partial = outcomeRequest({
    kind: "partial_copied", copied: true, text, message: `Copied partial text. ${warning}`,
  });
  const reply = deferred<CompleteResult>();
  mock.complete.mockReturnValueOnce(reply.promise);
  if (delivery === "after") deliver(stopRequest);
  act(() => { mock.options!.onError(message, warning); });
  if (delivery === "before") deliver(stopRequest);
  await act(async () => reply.resolve(reported(partial)));
  expect(mock.complete).toHaveBeenCalledExactlyOnceWith(1, { kind: "error", text, message, warning });
  expect(screen.getByRole("alert")).toHaveTextContent(partial.outcome.message!);
  expect(preview()).toHaveTextContent(text);
  expect(screen.queryByRole("button", { name: /copy/i })).not.toBeInTheDocument();
});

it.each(["middle", "tail"])("passes a %s loss notice to Rust and keeps the copied preview dismissible", async (position) => {
  const panel = await openPanel();
  const warning = "One segment could not be transcribed.";
  const text = position === "middle" ? "First. Last." : "First.";
  panel.capture("listening", text);
  deliver(stopRequest);
  const snapshot = outcomeRequest({
    kind: "partial_copied", copied: true, message: `Copied partial text. ${warning}`, text,
  });
  mock.complete.mockResolvedValueOnce(reported(snapshot));
  await act(async () => { await mock.options!.onComplete(text, "completed", warning); });
  expect(mock.complete).toHaveBeenCalledExactlyOnceWith(1, { kind: "completed", text, warning });
  expect(screen.getByRole("alert")).toHaveTextContent(`Copied partial text. ${warning}`);
  expect(preview()).toHaveTextContent(text);
  expect(screen.queryByRole("button", { name: /copy/i })).not.toBeInTheDocument();
  mock.stopWindow.mockResolvedValueOnce({ status: "applied", request: { ...idleRequest, revision: 4 } });
  await act(async () => { fireEvent.click(dismissButton()); });
  expect(mock.stopWindow).toHaveBeenCalledExactlyOnceWith(1, snapshot.revision);
  expect(mock.complete).toHaveBeenCalledOnce();
  expect(preview()).toHaveTextContent("Starting…");
});

it("keeps Retry available when a late idle snapshot predates the pending Stop", async () => {
  await openPanel();
  deliver(stopRequest);
  mock.complete.mockRejectedValueOnce(new Error("Lost reply"));
  await act(async () => { await mock.options!.onComplete("Keep these words", "completed"); });
  mock.snapshot.mockResolvedValueOnce({ revision: 0, takeId: 0, action: "idle" }).mockResolvedValueOnce(stopRequest);
  const retry = () => screen.getByRole("button", { name: "Retry" });
  await act(async () => { fireEvent.click(retry()); });
  expect(mock.complete).toHaveBeenCalledOnce();
  expect(preview()).toHaveTextContent("Keep these words");
  await act(async () => { fireEvent.click(retry()); });
  expect(mock.complete).toHaveBeenCalledTimes(2);
  expect(mock.complete).toHaveBeenLastCalledWith(1, { kind: "completed", text: "Keep these words" });
});

it("allows a failed completion to retry the retained payload after checking native state", async () => {
  const panel = await openPanel();
  deliver(stopRequest);
  panel.capture("finishing", "Draft text");
  mock.complete.mockRejectedValueOnce(new Error("lost invoke"));
  await act(async () => { await mock.options!.onComplete("Exact final text", "completed"); });
  expect(preview()).toHaveTextContent("Exact final text");
  expect(stopButton()).toBeDisabled();
  const retry = screen.getByRole("button", { name: "Retry" });
  const native = deferred<DictationRequest>();
  mock.snapshot.mockReturnValueOnce(native.promise);
  mock.complete.mockResolvedValueOnce({ status: "applied", copied: true, request: idleRequest });
  fireEvent.click(retry);
  expect(mock.snapshot).toHaveBeenCalledTimes(3);
  expect(mock.complete).toHaveBeenCalledOnce();
  await act(async () => native.resolve(stopRequest));
  expect(mock.complete).toHaveBeenCalledTimes(2);
  expect(mock.complete.mock.calls[1]).toEqual([1, { kind: "completed", text: "Exact final text" }]);
  expect(mock.stopWindow).not.toHaveBeenCalled();
  expect(preview()).toHaveTextContent("Starting…");
});

it.each(["dismissed", "settled", "replaced"])("reconciles a %s take before retry so a lost reply cannot duplicate a copy", async (status) => {
  await openPanel();
  deliver(stopRequest);
  mock.complete.mockRejectedValueOnce(new Error("Lost reply"));
  await act(async () => { await mock.options!.onComplete("Ready", "completed"); });
  const request = status === "dismissed" ? idleRequest : status === "settled" ? copyRefused : nextStart;
  mock.snapshot.mockResolvedValueOnce(request);
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Retry" })); });
  expect(mock.complete).toHaveBeenCalledOnce();
  expect(mock.stopWindow).not.toHaveBeenCalled();
  if (status === "settled") expect(screen.getByRole("button", { name: "Retry copy" })).toBeVisible();
  else expect(preview()).toHaveTextContent("Starting…");
});

it.each([
  ["Copy", outcomeRequest({ kind: "error", copied: false, text: "Recovered preview", message: "Transcription failed." })],
  ["Retry copy", copyRefused],
] as const)("restores %s and the original preview after invocation fails", async (label, snapshot) => {
  await openPanel();
  await deliverOutcome(snapshot);
  const copy = () => screen.getByRole("button", { name: label });
  mock.complete.mockRejectedValueOnce(new Error("copy failed"));
  await act(async () => { fireEvent.click(copy()); });
  expect(preview()).toHaveTextContent(snapshot.outcome.text!);
  expect(copy()).toBeEnabled();
  await act(async () => { fireEvent.click(copy()); });
  expect(mock.complete).toHaveBeenCalledTimes(2);
  expect(mock.complete).toHaveBeenLastCalledWith(snapshot.takeId, { kind: "completed", text: snapshot.outcome.text });
  expect(mock.stopWindow).not.toHaveBeenCalled();
});

it("reconciles a timed-out manual Copy against the native result before offering another write", async () => {
  await openPanel();
  await deliverOutcome(copyRefused);
  vi.useFakeTimers();
  try {
    mock.complete.mockReturnValueOnce(new Promise(() => {}));
    fireEvent.click(screen.getByRole("button", { name: "Retry copy" }));
    await act(async () => vi.advanceTimersByTimeAsync(8_000));
    mock.snapshot.mockResolvedValueOnce({ ...idleRequest, revision: 4 });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Retry" })); });
    expect(mock.complete).toHaveBeenCalledOnce();
    expect(preview()).toHaveTextContent("Starting…");
  } finally {
    vi.useRealTimers();
  }
});

it("reconciles missed Stop and dismissal on pageshow and a visible document", async () => {
  const panel = await openPanel();
  panel.capture("listening", "Spoken words");
  mock.snapshot.mockResolvedValueOnce(stopRequest).mockResolvedValueOnce(idleRequest);
  await act(async () => { window.dispatchEvent(new Event("pageshow")); });
  expect(mock.stop).toHaveBeenCalledOnce();
  panel.capture("finishing", "Spoken words");
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValueOnce("hidden").mockReturnValue("visible");
  try {
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
    expect(mock.cancel).not.toHaveBeenCalled();
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
    expect(mock.cancel).toHaveBeenCalledOnce();
    expect(preview()).toHaveTextContent("Starting…");
  } finally {
    visibility.mockRestore();
  }
  panel.unmount();
  window.dispatchEvent(new Event("pageshow"));
  expect(mock.snapshot).toHaveBeenCalledTimes(4);
});

it("makes an outcome notice retryable after a stale snapshot and discards old previews", async () => {
  const panel = await openPanel();
  panel.capture("listening", "Retired words");
  const event = { action: "outcome", revision: 3, takeId: 1 } as const;
  mock.snapshot.mockResolvedValueOnce(startRequest).mockResolvedValueOnce(copyRefused);
  await act(async () => { mock.request!(event); });
  const retry = screen.getByRole("button", { name: "Retry loading" });
  await act(async () => { fireEvent.click(retry); });
  expect(screen.getByRole("button", { name: "Retry copy" })).toBeVisible();
  expect(preview()).toHaveTextContent(copyRefused.outcome.text!);
  deliver({ revision: 4, takeId: 1, action: "idle" });
  expect(preview()).toHaveTextContent("Starting…");
  const terminal = deferred<CompleteResult>();
  mock.complete.mockReturnValueOnce(terminal.promise);
  deliver({ revision: 6, takeId: 5, action: "stop" });
  expect(preview()).toHaveTextContent("Finishing…");
  expect(preview()).not.toHaveTextContent("Retired words");
  expect(mock.complete).toHaveBeenCalledExactlyOnceWith(5, { kind: "cancelled" });
  await act(async () => terminal.resolve({ status: "applied", copied: false }));
});

it("lets a stalled outcome read be retried safely even if the original reply eventually arrives", async () => {
  await openPanel();
  vi.useFakeTimers();
  try {
    const read = deferred<DictationRequest>();
    mock.snapshot.mockReturnValueOnce(read.promise).mockResolvedValueOnce(copyRefused);
    deliver({ takeId: 1, revision: 3, action: "outcome" });
    await act(async () => vi.advanceTimersByTimeAsync(5_000));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Retry loading" })); });
    expect(screen.getByRole("button", { name: "Retry copy" })).toBeVisible();
    await act(async () => read.resolve(startRequest));
    expect(preview()).toHaveTextContent(copyRefused.outcome.text!);
    expect(mock.start).toHaveBeenCalledOnce();
  } finally {
    vi.useRealTimers();
  }
});

it("withholds Copy now while an interrupted microphone drains until native Stop commits", async () => {
  const panel = await openPanel();
  vi.useFakeTimers();
  try {
    panel.capture("finishing", "Saved preview");
    act(() => vi.advanceTimersByTime(600));
    expect(screen.queryByRole("button", { name: "Copy now" })).not.toBeInTheDocument();
    expect(mock.finishNow).not.toHaveBeenCalled();
    deliver(stopRequest);
    fireEvent.click(screen.getByRole("button", { name: "Copy now" }));
    expect(mock.finishNow).toHaveBeenCalledOnce();
  } finally {
    vi.useRealTimers();
  }
});

it("rejects a Copy now click during the render gap after a replacement Start", async () => {
  const panel = await openPanel();
  vi.useFakeTimers();
  try {
    deliver(stopRequest);
    panel.capture("finishing", "Old preview");
    act(() => vi.advanceTimersByTime(600));
    const stale = screen.getByRole("button", { name: "Copy now" });
    act(() => {
      mock.request!(nextStart);
      fireEvent.click(stale);
    });
    expect(mock.start).toHaveBeenCalledTimes(2);
    expect(mock.finishNow).not.toHaveBeenCalled();
    expect(mock.complete).not.toHaveBeenCalled();
    expect(preview()).not.toHaveTextContent("Old preview");
    expect(screen.queryByRole("button", { name: "Copy now" })).not.toBeInTheDocument();
    await act(async () => { await mock.options!.onError("New capture failed"); });
    expect(mock.complete).toHaveBeenCalledExactlyOnceWith(5, {
      kind: "error", text: "", message: "New capture failed",
    });
  } finally {
    vi.useRealTimers();
  }
});

it("resubmits an ignored ASR error after the next Stop without calling the released hook", async () => {
  const panel = await openPanel();
  const reconciliation = deferred<DictationRequest>();
  mock.snapshot.mockResolvedValueOnce(startRequest).mockReturnValueOnce(reconciliation.promise);
  const text = "语音预览。";
  const message = "ASR disconnected.";
  mock.complete.mockResolvedValueOnce(ignored).mockResolvedValueOnce(reported(
    outcomeRequest({ kind: "error", copied: false, text, message }, 4),
  ));

  mock.stopWindow.mockRejectedValueOnce(new Error("Stop delivery failed"));
  await act(async () => { fireEvent.click(stopButton()); });
  panel.capture("idle", text);
  act(() => { mock.options!.onError(message); });
  await waitFor(() => expect(mock.snapshot).toHaveBeenCalledTimes(4));

  const retriedStop: DictationRequest = { revision: 3, takeId: 1, action: "stop" };
  deliver(retriedStop);
  expect(mock.stop).not.toHaveBeenCalled();
  await act(async () => reconciliation.resolve(startRequest));
  expect(mock.complete.mock.calls).toEqual([
    [1, { kind: "error", text, message }],
    [1, { kind: "error", text, message }],
  ]);
  expect(screen.getByRole("alert")).toHaveTextContent(message);

  deliver(nextStart);
  expect(mock.start).toHaveBeenCalledTimes(2);
  expect(mock.stop).not.toHaveBeenCalled();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("retries an ignored reply once against the same active snapshot revision", async () => {
  await openPanel();
  mock.complete.mockResolvedValue(ignored);
  await act(async () => mock.options!.onError("ASR disconnected."));
  expect(mock.complete).toHaveBeenCalledTimes(2);
  expect(mock.snapshot).toHaveBeenCalledTimes(4);
  expect(mock.stop).not.toHaveBeenCalled();
});

it("drops an ignored terminal payload when native has already dismissed its take", async () => {
  await openPanel();
  mock.complete.mockResolvedValueOnce(ignored);
  mock.snapshot.mockResolvedValueOnce({ revision: 3, takeId: 1, action: "idle" });
  await act(async () => mock.options!.onError("ASR disconnected."));
  expect(mock.complete).toHaveBeenCalledTimes(1);
  expect(preview()).toHaveTextContent("Starting…");
  deliver(nextStart);
  expect(mock.start).toHaveBeenCalledTimes(2);
  expect(mock.stop).not.toHaveBeenCalled();
});

it("surfaces a failed Stop command while the microphone remains active", async () => {
  const panel = await openPanel();
  panel.capture("listening");
  mock.stopWindow.mockRejectedValueOnce(new Error("Stop delivery failed"));
  fireEvent.click(stopButton());

  expect(await screen.findByRole("alert")).toHaveTextContent("Voice input is still running. Try stopping again.");
  expect(preview()).toHaveTextContent("Listening…");
  expect(panel.signal).toHaveClass("is-listening");
  expect(mock.stop).not.toHaveBeenCalled();
  fireEvent.click(stopButton());
  deliver(stopRequest);
  expect(mock.stop).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("retains failed clipboard text and retries the same take without dragging either button", async () => {
  await openPanel();
  fireEvent.mouseDown(screen.getByRole("status"), { button: 0 });
  const stop = stopButton();
  fireEvent.mouseDown(stop.querySelector("svg")!, { button: 0 });
  fireEvent.click(stop);
  expect(mock.stopWindow).toHaveBeenCalledTimes(1);
  expect(mock.drag).toHaveBeenCalledTimes(1);
  deliver(stopRequest);
  mock.complete.mockResolvedValueOnce(reported(copyRefused, "copy_failed"));
  const text = copyRefused.outcome.text!;
  await act(async () => mock.options!.onComplete(text, "completed"));

  expect(screen.getByRole("alert")).toHaveTextContent("无法完成复制");
  expect(preview()).toHaveTextContent(text);
  const retry = screen.getByRole("button", { name: "Retry copy" });
  fireEvent.mouseDown(retry, { button: 0 });
  expect(mock.drag).toHaveBeenCalledTimes(1);

  const terminal = deferred<CompleteResult>();
  mock.complete.mockReturnValueOnce(terminal.promise);
  fireEvent.click(retry);
  expect(mock.complete).toHaveBeenCalledTimes(2);
  expect(mock.complete).toHaveBeenLastCalledWith(1, { kind: "completed", text });
  expect(screen.getByRole("status")).toHaveTextContent("Finishing…");
  expect(preview()).toHaveTextContent(text);
  await act(async () => terminal.resolve({ status: "applied", copied: true }));
});

it("restores a refused copy and its same-take retry from a snapshot after remount", async () => {
  const first = await openPanel();
  deliver(stopRequest);
  mock.complete.mockResolvedValueOnce(reported(copyRefused, "copy_failed"));
  const text = copyRefused.outcome.text!;
  await act(async () => mock.options!.onComplete(text, "completed"));
  first.unmount();

  mock.snapshot.mockResolvedValueOnce(copyRefused);
  render(<DictationWindowApp />);
  const retry = await screen.findByRole("button", { name: "Retry copy" });
  expect(preview()).toHaveTextContent(text);
  expect(screen.getByRole("alert")).toHaveTextContent("无法完成复制");
  await act(async () => { fireEvent.click(retry); });
  expect(mock.complete).toHaveBeenLastCalledWith(1, { kind: "completed", text });
  expect(mock.start).toHaveBeenCalledTimes(1);
});

it("preserves the copy retry when an attempted restart restores the same visible outcome", async () => {
  await openPanel();
  deliver(stopRequest);
  mock.complete.mockResolvedValueOnce(reported(copyRefused, "copy_failed"));
  const text = copyRefused.outcome.text!;
  await act(async () => mock.options!.onComplete(text, "completed"));

  const restored = { ...copyRefused, revision: 5 };
  await deliverOutcome(restored);
  mock.complete.mockResolvedValueOnce(ignored);
  mock.snapshot.mockResolvedValueOnce(restored);
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Retry copy" })); });
  expect(preview()).toHaveTextContent(text);
  expect(screen.getByRole("alert")).toHaveTextContent("无法完成复制");
  expect(mock.complete).toHaveBeenCalledTimes(2);

  mock.complete.mockResolvedValueOnce({ status: "applied", copied: true });
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Retry copy" })); });
  expect(mock.complete).toHaveBeenLastCalledWith(1, { kind: "completed", text });
  expect(mock.start).toHaveBeenCalledTimes(1);
});

it.each(["无法自动收起窗口", "无法开始下一次语音输入"])(
  "reports a successful copy with a presentation failure (%s) and offers dismissal",
  async (problem) => {
    await openPanel();
    deliver(stopRequest);
    const message = `已复制到剪贴板，但${problem}。`;
    mock.complete.mockResolvedValueOnce(reported(outcomeRequest({
      kind: "copied_presentation_failed", copied: true, message,
    }), "presentation_failed"));

    await act(async () => mock.options!.onComplete("已经复制的文字。", "completed"));
    expect(screen.getByRole("alert")).toHaveTextContent(message);
    expect(screen.queryByRole("button", { name: "Retry copy" })).not.toBeInTheDocument();
    await act(async () => { fireEvent.click(dismissButton()); });
    expect(mock.stopWindow).toHaveBeenCalledTimes(1);
    expect(mock.complete).toHaveBeenCalledTimes(1);
  },
);

it.each(["dismiss", "restart"])("recovers from delayed hide failure with %s", async (action) => {
  const panel = await openPanel();
  deliver(stopRequest);
  panel.capture("idle");
  mock.complete.mockResolvedValueOnce({ status: "applied", copied: true });
  await act(async () => mock.options!.onComplete("已经复制的文字。", "completed"));
  expect(screen.getByRole("status")).toHaveTextContent("Finishing…");

  await deliverOutcome(outcomeRequest({
    kind: "copied_presentation_failed", copied: true, message: "已复制到剪贴板，但无法自动收起窗口。",
  }, 4));
  expect(screen.getByRole("alert")).toHaveTextContent("已复制到剪贴板");
  expect(screen.queryByRole("button", { name: "Retry copy" })).not.toBeInTheDocument();
  if (action === "dismiss") {
    await act(async () => { fireEvent.click(dismissButton()); });
    expect(mock.stopWindow).toHaveBeenCalledTimes(1);
  } else {
    deliver(nextStart);
    panel.capture("starting");
    expect(mock.start).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  }
  expect(mock.complete).toHaveBeenCalledTimes(1);
});

it("keeps over-limit text visible with a permanent error and dismissal", async () => {
  await openPanel();
  deliver(stopRequest);
  const text = "é".repeat(100_001);
  mock.complete.mockResolvedValueOnce(reported(outcomeRequest({
    kind: "invalid_text", copied: false, text, message: "文字超过 200000 字节，无法复制。",
  }), "invalid_text"));

  await act(async () => mock.options!.onComplete(text, "completed"));
  expect(screen.getByRole("alert")).toHaveTextContent("文字超过 200000 字节");
  expect(preview().textContent).toBe(text);
  expect(screen.queryByRole("button", { name: "Retry copy" })).not.toBeInTheDocument();
  await act(async () => { fireEvent.click(dismissButton()); });
  expect(mock.stopWindow).toHaveBeenCalledTimes(1);
  expect(mock.complete).toHaveBeenCalledTimes(1);
});

it("deduplicates revisions and starts a native queued take even while the old reply is pending", async () => {
  const panel = await openPanel();
  deliver(startRequest);
  expect(mock.start).toHaveBeenCalledTimes(1);
  deliver(stopRequest);
  deliver(stopRequest);
  expect(mock.stop).toHaveBeenCalledTimes(1);
  const terminal = deferred<CompleteResult>();
  mock.complete.mockReturnValueOnce(terminal.promise);
  act(() => { mock.options!.onComplete("上一段。", "completed"); });
  panel.capture("idle", "上一段。");

  deliver(nextStart);
  panel.capture("starting");
  expect(mock.start).toHaveBeenCalledTimes(2);
  await act(async () => terminal.reject(new Error("old reply lost")));
  deliver({ takeId: copyRefused.takeId, revision: copyRefused.revision, action: "outcome" });
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(preview()).toHaveTextContent("Starting…");
});

class CaptureSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 3;
  static instances: CaptureSocket[] = [];
  readyState = CaptureSocket.CONNECTING;
  bufferedAmount = 0;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  send = vi.fn<(data: string) => void>();
  close = vi.fn(() => { this.readyState = CaptureSocket.CLOSED; });

  constructor() {
    CaptureSocket.instances.push(this);
  }

  receive(frame: Record<string, unknown>) {
    if (this.readyState === CaptureSocket.CONNECTING) this.readyState = CaptureSocket.OPEN;
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(frame) }));
  }
}

function microphone() {
  const track = { readyState: "live", muted: false, onended: null, stop: vi.fn() };
  const stream = { getTracks: () => [track], getAudioTracks: () => [track] } as unknown as MediaStream;
  return { track, stream };
}

it("releases a superseded real capture and submits only the replacement take's transcript", async () => {
  mock.realCapture = true;
  CaptureSocket.instances = [];
  const oldMic = microphone();
  const freshMic = microphone();
  const permission = deferred<MediaStream>();
  const details = deferred<DictationRequest>();
  const retired = outcomeRequest({
    kind: "error", copied: false, text: "Retired preview", message: "The previous capture ended.",
  }, 2);
  const getUserMedia = vi.fn<MediaDevices["getUserMedia"]>()
    .mockReturnValueOnce(permission.promise).mockResolvedValueOnce(freshMic.stream);
  const originalMedia = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
  Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: { getUserMedia } });

  const processor = {
    onaudioprocess: null as ((event: AudioProcessingEvent) => void) | null,
    connect: vi.fn(),
    disconnect: vi.fn(),
  };
  const context = {
    sampleRate: 16_000,
    destination: {},
    resume: vi.fn().mockResolvedValue(undefined),
    close: vi.fn().mockResolvedValue(undefined),
    createScriptProcessor: vi.fn(() => processor),
    createMediaStreamSource: vi.fn(() => ({ connect: vi.fn(), disconnect: vi.fn() })),
  };
  vi.stubGlobal("WebSocket", CaptureSocket);
  vi.stubGlobal("AudioContext", vi.fn(function () { return context; }));

  try {
    render(<DictationWindowApp />);
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(1));
    const oldSocket = CaptureSocket.instances[0]!;
    const oldReceive = oldSocket.onmessage!;
    act(() => oldSocket.receive({ type: "service.ready" }));
    mock.snapshot.mockReturnValueOnce(details.promise);
    deliver({ revision: retired.revision, takeId: retired.takeId, action: "outcome" });
    expect(oldSocket.close).toHaveBeenCalledTimes(1);
    expect(oldSocket.readyState).toBe(CaptureSocket.CLOSED);

    await act(async () => details.resolve(retired));
    expect(screen.getByRole("alert")).toHaveTextContent("The previous capture ended.");
    deliver({ revision: 3, takeId: 1, action: "idle" });
    await act(async () => permission.resolve(oldMic.stream));
    expect(oldMic.track.stop).toHaveBeenCalledTimes(1);
    expect(oldSocket.send).not.toHaveBeenCalled();
    expect(context.createScriptProcessor).not.toHaveBeenCalled();

    deliver({ revision: 4, takeId: 4, action: "start" });
    await waitFor(() => expect(context.createScriptProcessor).toHaveBeenCalledTimes(1));
    expect(getUserMedia).toHaveBeenCalledTimes(2);
    expect(CaptureSocket.instances).toHaveLength(2);
    const freshSocket = CaptureSocket.instances[1]!;
    act(() => {
      freshSocket.receive({ type: "service.ready" });
      processor.onaudioprocess?.({
        inputBuffer: { getChannelData: () => new Float32Array(1_024).fill(0.25) },
      } as unknown as AudioProcessingEvent);
      freshSocket.receive({ type: "transcript.piece", id: "fresh", start_ms: 0, text: "Fresh take", final: true });
      oldReceive(new MessageEvent("message", {
        data: JSON.stringify({ type: "service.error", message: "Late failure from the retired capture." }),
      }));
    });
    expect(preview()).toHaveTextContent("Fresh take");
    deliver({ revision: 5, takeId: 4, action: "stop" });
    expect(freshMic.track.stop).toHaveBeenCalledTimes(1);
    expect(freshSocket.send.mock.calls.map(([frame]) => JSON.parse(frame).type)).toEqual([
      "input_audio_buffer.append", "input_audio_buffer.commit",
    ]);
    await act(async () => freshSocket.receive({ type: "transcript.flushed", until_ms: 64 }));
    expect(mock.complete).toHaveBeenCalledExactlyOnceWith(4, { kind: "completed", text: "Fresh take" });
    expect(oldSocket.send).not.toHaveBeenCalled();
  } finally {
    cleanup();
    if (originalMedia) Object.defineProperty(navigator, "mediaDevices", originalMedia);
    else Reflect.deleteProperty(navigator, "mediaDevices");
    vi.unstubAllGlobals();
  }
});

it("keeps a failed outcome notice dismissible at its real revision and allows snapshot retry", async () => {
  render(<DictationWindowApp />);
  await waitFor(() => expect(mock.start).toHaveBeenCalledTimes(1));

  deliver({ revision: 2, takeId: 1, action: "stop" });
  await act(async () => mock.options?.onComplete("已复制的文字。", "completed"));
  expect(mock.complete).toHaveBeenCalledExactlyOnceWith(1, { kind: "completed", text: "已复制的文字。" });

  // Delayed native hide failure publishes outcome notice at revision 4, and the first snapshot read fails.
  const delayedOutcome = outcomeRequest({
    kind: "copied_presentation_failed",
    copied: true,
    text: "已复制的文字。",
    message: "已复制到剪贴板，但无法自动收起窗口。",
  }, 4);
  mock.snapshot.mockRejectedValueOnce(new Error("ipc busy")).mockResolvedValueOnce(delayedOutcome);
  deliver({ revision: 4, takeId: 1, action: "outcome" });
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the voice input result.");

  // Dismissing while details failed to load targets revision 4, not obsolete revision 2.
  fireEvent.click(screen.getByRole("button", { name: "Dismiss voice input" }));
  expect(mock.stopWindow).toHaveBeenCalledExactlyOnceWith(1, 4);

  // Redelivering revision 4 (or retrying snapshot read) recovers the outcome with no second clipboard write.
  deliver({ revision: 4, takeId: 1, action: "outcome" });
  expect(await screen.findByRole("alert")).toHaveTextContent("已复制到剪贴板，但无法自动收起窗口。");
  expect(screen.queryByRole("button", { name: "Retry copy" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry loading" })).not.toBeInTheDocument();
  expect(mock.complete).toHaveBeenCalledTimes(1);

  // A higher revision supersedes an in-flight outcome read.
  const lateRead = deferred<DictationRequest>();
  mock.snapshot.mockReturnValueOnce(lateRead.promise);
  deliver({ revision: 5, takeId: 1, action: "outcome" });
  deliver({ revision: 6, takeId: 2, action: "start" });
  await act(async () => lateRead.resolve(outcomeRequest({ kind: "error", copied: false, message: "Service disconnected" }, 5)));
  expect(mock.start).toHaveBeenCalledTimes(2);
  expect(preview()).toHaveTextContent("Starting…");
});

it("protects capturedText against blank updates, styles draft tails distinctly, and offers Copy now after 1.2s", async () => {
  const panel = await openPanel();
  const pieces: DictationText = [
    { id: "p1", start: 0, text: "Committed text.", final: true },
    { id: "p2", start: 500, text: "Pending tail", final: false },
  ];
  panel.capture("listening", "Committed text. Pending tail", 0.5, pieces);
  const draftEl = preview().querySelector(".dictation-draft");
  expect(draftEl).not.toBeNull();
  expect(draftEl?.textContent).toBe(" Pending tail");
  expect(preview().textContent).toBe("Committed text. Pending tail");

  // Imperative meter updates DOM directly without React rerender.
  act(() => mock.levelListener?.(0.8));
  expect(panel.signal.style.opacity).toBe(String(0.45 + 0.8 * 0.55));

  // A blank update must not wipe capturedText before an error finishes the take.
  act(() => { mock.onText!("   "); });
  await act(async () => { await mock.options!.onError("Connection lost."); });
  expect(mock.complete).toHaveBeenCalledWith(1, {
    kind: "error",
    text: "Committed text. Pending tail",
    message: "Connection lost.",
  });

  // Restart and test slow-finish Copy now CTA at 600 ms (keeps "Finishing…" despite transient warning).
  vi.useFakeTimers();
  try {
    deliver(nextStart);
    deliver({ ...nextStart, revision: nextStart.revision + 1, action: "stop" });
    panel.capture("finishing", "Almost done", 0, [{ id: "f1", start: 0, text: "Almost done", final: false }], "Transient gap.");
    expect(screen.getByRole("status")).toHaveTextContent("Finishing…");
    expect(screen.queryByRole("button", { name: "Copy now" })).not.toBeInTheDocument();
    act(() => vi.advanceTimersByTime(600));
    const copyNow = screen.getByRole("button", { name: "Copy now" });
    fireEvent.click(copyNow);
    expect(mock.finishNow).toHaveBeenCalledTimes(1);
  } finally {
    vi.useRealTimers();
  }
});
