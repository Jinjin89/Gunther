import type { RecordingSession } from "@gunther/contracts";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { knowledgeApi, recordingAssetUrl } from "../api";
import { parseRecordingContent } from "../items/sourceContent";
import { log } from "../log";
import { renderTranscript, transcriptFromText } from "../services/liveTranscript";
import { assertRecordingSpoolAvailable, spoolRecordingChunk, type RecordingSpoolChunk } from "../services/recordingSpool";
import * as pcm from "../services/pcm";
import { loadRecordingDrafts } from "../services/recordingDrafts";
import { CaptureSheet } from "./AtlasUtilities";

const spool = vi.hoisted(() => new Map<number, RecordingSpoolChunk>());

vi.mock("../services/recordingSpool", () => ({
  assertRecordingSpoolAvailable: vi.fn().mockResolvedValue(undefined),
  bindRecordingSpoolWorkspace: vi.fn().mockResolvedValue(undefined),
  spoolRecordingChunk: vi.fn(async (
    sessionId: string, sequence: number, blob: Blob, workspaceId: string,
    source: RecordingSpoolChunk["source"] = "live",
  ) => {
    spool.set(sequence, {
      key: `${sessionId}:${sequence}`, sessionId, sequence, blob, workspaceId,
      mimeType: blob.type, sizeBytes: blob.size, checksum: "a".repeat(64),
      source, createdAt: new Date().toISOString(),
    });
  }),
  listRecordingSpool: vi.fn(async () => [...spool.values()]),
  deleteRecordingSpoolChunk: vi.fn(async (_id: string, sequence: number) => { spool.delete(sequence); }),
  deleteAcknowledgedRecordingSpool: vi.fn(async (_id: string, next: number) => {
    for (const sequence of spool.keys()) if (sequence < next) spool.delete(sequence);
  }),
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

class RecordingSocket {
  static OPEN = 1;
  static latest: RecordingSocket;
  readyState = 1;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;
  send = vi.fn();
  close = vi.fn(() => { this.readyState = 3; this.onclose?.(); });
  constructor() { RecordingSocket.latest = this; }
  receive(event: Record<string, unknown>) { this.onmessage?.({ data: JSON.stringify(event) }); }
}

class AudioRecorder {
  static isTypeSupported = () => true;
  state = "inactive";
  ondataavailable: ((event: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  start() { this.state = "recording"; }
  pause() { this.state = "paused"; }
  resume() { this.state = "recording"; }
  requestData() { /* No periodic chunk is due in these short recordings. */ }
  stop() {
    this.state = "inactive";
    this.ondataavailable?.({ data: new Blob(["last audio bytes"], { type: "audio/webm" }) });
    this.onstop?.();
  }
}

class RecordingAudioContext {
  static latest: RecordingAudioContext;
  processor = { connect: vi.fn(), disconnect: vi.fn(), onaudioprocess: null as ((event: { inputBuffer: { getChannelData: () => Float32Array } }) => void) | null };
  constructor() { RecordingAudioContext.latest = this; }
  sampleRate = 48_000;
  destination = {};
  createMediaStreamSource() { return { connect: vi.fn() }; }
  createAnalyser() {
    return { fftSize: 512, frequencyBinCount: 256, getByteTimeDomainData: (samples: Uint8Array) => samples.fill(128) };
  }
  createScriptProcessor() { return this.processor; }
  capture(seconds: number) {
    this.processor.onaudioprocess?.({ inputBuffer: { getChannelData: () => new Float32Array(Math.round(this.sampleRate * seconds)) } });
  }
  close = vi.fn().mockResolvedValue(undefined);
  suspend = vi.fn().mockResolvedValue(undefined);
  resume = vi.fn().mockResolvedValue(undefined);
}

const originalMediaDevices = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
let server: RecordingSession;

function fixture(): RecordingSession {
  const now = new Date().toISOString();
  return {
    id: "rec_0123456789abcdef01234567", title: "Recording", fileName: "recording.webm",
    contentType: "audio/webm", status: "capturing", sizeBytes: 0, nextExpectedSequence: 0,
    transcript: "", transcriptSegments: null, durationSeconds: 0, moments: [],
    recordingContext: "lecture", knowledgeBaseId: null, checkpointRevision: 0, checkpointedAt: null,
    createdAt: now, updatedAt: now, completedAt: null, storedAt: now,
    recovery: { canResume: true, audioAvailable: false, nextExpectedSequence: 0, checkpointRevision: 0, checkpointedAt: null },
  };
}

function recordingSheet(onCaptured = vi.fn().mockResolvedValue(undefined)) {
  return render(<CaptureSheet
    open surface="window" bases={[]} workspaceId="wsp_primary" initialKind="recording"
    onClose={vi.fn()} onCaptured={onCaptured} onAssetCaptured={vi.fn()}
  />);
}

async function importRecording(file: File) {
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = () => "blob:imported-recording";
    static revokeObjectURL = () => undefined;
  });
  const view = recordingSheet();
  await act(async () => {
    fireEvent.change(screen.getByLabelText("Import audio"), { target: { files: [file] } });
  });
  await act(async () => { await vi.advanceTimersByTimeAsync(1_500); });
  return view;
}

async function startCapture(checks = true, grouping = true) {
  const onCaptured = vi.fn().mockResolvedValue(undefined);
  const view = recordingSheet(onCaptured);
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Start recording" })); });
  const socket = RecordingSocket.latest;
  await act(async () => socket.receive({ type: "service.ready", check_again: checks, group_paragraphs: grouping }));
  return { ...view, socket, onCaptured };
}

function piece(socket: RecordingSocket, id: string, start: number, end: number, text: string) {
  act(() => socket.receive({ type: "transcript.piece", id, start_ms: start, end_ms: end, text, final: true }));
}

describe("saving a recording independently of transcript processing", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    window.localStorage.clear();
    spool.clear();
    vi.mocked(assertRecordingSpoolAvailable).mockResolvedValue(undefined);
    server = fixture();
    vi.stubGlobal("WebSocket", RecordingSocket);
    vi.stubGlobal("MediaRecorder", AudioRecorder);
    vi.stubGlobal("AudioContext", RecordingAudioContext);
    vi.stubGlobal("requestAnimationFrame", vi.fn());
    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      value: { getUserMedia: vi.fn().mockResolvedValue({ getTracks: () => [{ stop: vi.fn() }] }) },
    });
    vi.spyOn(knowledgeApi, "health").mockResolvedValue({
      status: "ok", extractionMode: "local", webSearchMode: "not_configured",
      transcriptionMode: "not_configured", transcriptionProvider: "none", transcriptionModel: "", summaryMode: "off",
    });
    vi.spyOn(knowledgeApi, "recordings").mockResolvedValue([]);
    vi.spyOn(knowledgeApi, "startRecordingSession").mockImplementation(async () => ({ ...server }));
    vi.spyOn(knowledgeApi, "recordingMetadata").mockImplementation(async () => ({ ...server }));
    vi.spyOn(knowledgeApi, "checkpointRecordingSession").mockImplementation(async (_id, payload) => {
      server = { ...server, ...payload, transcriptSegments: payload.transcriptSegments ?? null, checkpointRevision: server.checkpointRevision + 1 };
      return { ...server };
    });
    vi.spyOn(knowledgeApi, "appendRecordingChunk").mockImplementation(async (_id, blob, sequence) => {
      server = { ...server, sizeBytes: server.sizeBytes + blob.size, nextExpectedSequence: sequence + 1 };
      return { ...server };
    });
    vi.spyOn(knowledgeApi, "completeRecordingSession").mockImplementation(async () => {
      server = { ...server, status: "completed", recovery: { ...server.recovery, canResume: false, audioAvailable: true } };
      return { ...server };
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    if (originalMediaDevices) Object.defineProperty(navigator, "mediaDevices", originalMediaDevices);
    else Reflect.deleteProperty(navigator, "mediaDevices");
  });

  it("waits for the last audio chunk, then saves without waiting for the live socket to flush", async () => {
    const completing = deferred<void>();
    vi.mocked(knowledgeApi.completeRecordingSession).mockImplementation(async () => {
      await completing.promise;
      return { ...server, status: "completed", recovery: { ...server.recovery, canResume: false, audioAvailable: true } };
    });
    const { socket, onCaptured } = await startCapture();
    piece(socket, "first", 0, 5_000, "Already heard text.");

    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Finish" })); });
    expect(screen.getByRole("button", { name: /Save recording/ })).toBeDisabled();
    expect(screen.getByText("Saving the last audio chunk…")).toBeVisible();
    expect(knowledgeApi.appendRecordingChunk).toHaveBeenCalledOnce();
    expect(spool.size).toBe(0);
    // Save is withheld until the audio service, rather than a model, acknowledges completion.
    expect(knowledgeApi.completeRecordingSession).toHaveBeenCalledOnce();

    await act(async () => { completing.resolve(); });
    expect(screen.getByRole("button", { name: /Save recording/ })).toBeEnabled();
    expect(screen.getByText(/Audio saved\. You can save now/)).toBeVisible();
    await act(async () => {
      socket.receive({ type: "transcript.piece", id: "tail", start_ms: 5_000, end_ms: 6_000, text: "Last sentence.", final: true });
      fireEvent.click(screen.getByRole("button", { name: /Save recording/ }));
    });
    expect(onCaptured).toHaveBeenCalledOnce();
    expect(onCaptured.mock.calls[0]?.[2]).toContain("Already heard text.");
    expect(onCaptured.mock.calls[0]?.[2]).toContain("Last sentence.");
    expect(socket.close).toHaveBeenCalled();
    expect(loadRecordingDrafts()).toEqual([]);

    // A queued socket callback cannot recreate the draft after Capture resets.
    act(() => socket.receive({ type: "transcript.piece", id: "late", start_ms: 5_000, end_ms: 6_000, text: "Late text.", final: true }));
    expect(loadRecordingDrafts()).toEqual([]);
  });

  it("keeps the recovery draft and withholds Save when audio completion fails", async () => {
    vi.mocked(knowledgeApi.completeRecordingSession).mockRejectedValue(new Error("storage unavailable"));
    const { onCaptured } = await startCapture();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Finish" })); });
    expect(screen.getByRole("button", { name: /Save recording/ })).toBeDisabled();
    expect(screen.getByText(/could not finish yet: storage unavailable/)).toBeVisible();
    expect(loadRecordingDrafts()).toHaveLength(1);
    expect(onCaptured).not.toHaveBeenCalled();
  });

  it("finishes an acknowledged import when the local spool becomes read-only", async () => {
    vi.mocked(assertRecordingSpoolAvailable).mockImplementation(async () => {
      if (server.nextExpectedSequence > 0 && server.checkpointRevision > 0) {
        throw new Error("The local recording spool is read-only");
      }
    });
    const file = new File(["existing audio"], "Field audio.webm", { type: "audio/webm" });
    await importRecording(file);

    expect(knowledgeApi.checkpointRecordingSession).toHaveBeenCalledBefore(
      vi.mocked(knowledgeApi.completeRecordingSession),
    );
    expect(knowledgeApi.completeRecordingSession).toHaveBeenCalledExactlyOnceWith(server.id, "wsp_primary");
    expect(server.sizeBytes).toBe(file.size);
    expect(screen.getByRole("button", { name: /Save recording/ })).toBeEnabled();
  });

  it("reopens completed audio with the local transcript edit after a lost finish reply", async () => {
    vi.mocked(knowledgeApi.completeRecordingSession).mockImplementationOnce(async () => {
      server = {
        ...server, status: "completed",
        recovery: { ...server.recovery, canResume: false, audioAvailable: true },
      };
      throw new Error("Connection lost after completion");
    });
    const first = await startCapture();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Finish" })); });
    expect(screen.getByText(/could not finish yet: Connection lost after completion/)).toBeVisible();
    expect(screen.getByRole("button", { name: /Save recording/ })).toBeDisabled();

    vi.mocked(knowledgeApi.checkpointRecordingSession).mockRejectedValue(new Error("Checkpoint temporarily unavailable"));
    const edit = "Transcript edited while recovering.";
    fireEvent.change(screen.getByPlaceholderText(/Paste or type a transcript|Your words will appear/), {
      target: { value: edit },
    });
    const [draft] = loadRecordingDrafts();
    expect(draft?.transcript).toBe(edit);
    first.unmount();

    const onCaptured = vi.fn().mockResolvedValue(undefined);
    recordingSheet(onCaptured);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: new RegExp(draft!.title) })); });
    expect(screen.getByRole("button", { name: /Save recording/ })).toBeEnabled();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Save recording/ })); });
    expect(onCaptured.mock.calls[0]?.[2]).toContain(edit);
    expect(knowledgeApi.appendRecordingChunk).toHaveBeenCalledOnce();
    expect(knowledgeApi.completeRecordingSession).toHaveBeenCalledOnce();
  });

  it("keeps the newer local edit when an older checkpoint commits after disconnect", async () => {
    server = {
      ...server, status: "completed", sizeBytes: 128, nextExpectedSequence: 1,
      transcript: "Initial words.", checkpointRevision: 1, checkpointedAt: server.updatedAt,
      recovery: { ...server.recovery, canResume: false, audioAvailable: true },
    };
    window.localStorage.setItem("gunther:recording-drafts", JSON.stringify([{
      id: server.id, formatVersion: 3, title: "Edited lecture", transcript: server.transcript,
      summary: null, seconds: 0, recording: server, moments: [], recordingContext: "lecture",
      knowledgeBaseId: "", workspaceId: "wsp_primary", updatedAt: server.updatedAt,
    }]));
    const first = recordingSheet();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Edited lecture/ })); });

    const delayed = deferred<void>();
    const checkpoints = vi.mocked(knowledgeApi.checkpointRecordingSession);
    checkpoints.mockImplementationOnce(async (_id, payload) => {
      await delayed.promise;
      const committedAt = new Date().toISOString();
      server = {
        ...server, ...payload, transcriptSegments: payload.transcriptSegments ?? null,
        checkpointRevision: server.checkpointRevision + 1,
        checkpointedAt: committedAt, updatedAt: committedAt,
      };
      return { ...server };
    });
    const older = "An earlier transcript was sent.";
    const newer = "I corrected the wording locally.";
    const editor = screen.getByPlaceholderText(/Paste or type a transcript|Your words will appear/);
    fireEvent.change(editor, { target: { value: older } });
    await act(async () => { await vi.advanceTimersByTimeAsync(800); });
    expect(checkpoints.mock.lastCall?.[1].transcript).toBe(older);

    act(() => { vi.advanceTimersByTime(100); });
    fireEvent.change(editor, { target: { value: newer } });
    const [draft] = loadRecordingDrafts();
    expect(draft?.transcript).toBe(newer);
    first.unmount();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
      delayed.resolve();
    });
    expect(server.transcript).toBe(older);
    expect(Date.parse(server.checkpointedAt!)).toBeGreaterThan(Date.parse(draft!.updatedAt));
    act(() => { vi.advanceTimersByTime(500); });

    const onCaptured = vi.fn().mockResolvedValue(undefined);
    recordingSheet(onCaptured);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Edited lecture/ })); });
    expect(loadRecordingDrafts()[0]?.transcript).toBe(newer);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Save recording/ })); });
    expect(onCaptured.mock.calls[0]?.[2]).toContain(newer);
  });

  it("restores an import from the server offset after a committed chunk loses its reply", async () => {
    vi.mocked(knowledgeApi.appendRecordingChunk).mockImplementationOnce(async (_id, blob, sequence) => {
      server = { ...server, sizeBytes: blob.size, nextExpectedSequence: sequence + 1 };
      throw new Error("Connection lost after the append");
    });
    const file = new File([new Uint8Array(8 * 1024 * 1024 + 1)], "Field audio.webm", {
      type: "audio/webm",
    });
    const first = await importRecording(file);
    expect(screen.getByText(/complete durable copy remains bound/)).toBeVisible();
    expect(loadRecordingDrafts()[0]?.importedAudio?.phase).toBe("uploading");
    expect([...spool.keys()]).toEqual([0, 1]);
    expect(knowledgeApi.completeRecordingSession).not.toHaveBeenCalled();
    first.unmount();

    recordingSheet();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Field audio/ })); });
    const appends = vi.mocked(knowledgeApi.appendRecordingChunk);
    expect(appends.mock.calls.map(([id, blob, sequence, workspaceId, checksum]) => (
      [id, blob.size, sequence, workspaceId, checksum]
    ))).toEqual([
      [server.id, file.size - 1, 0, "wsp_primary", "a".repeat(64)],
      [server.id, 1, 1, "wsp_primary", "a".repeat(64)],
    ]);
    expect(knowledgeApi.startRecordingSession).toHaveBeenCalledExactlyOnceWith(
      "Field audio", "audio/webm", "wsp_primary",
    );
    expect(knowledgeApi.completeRecordingSession).toHaveBeenCalledExactlyOnceWith(server.id, "wsp_primary");
    expect(knowledgeApi.checkpointRecordingSession).toHaveBeenCalledBefore(
      vi.mocked(knowledgeApi.completeRecordingSession),
    );
    expect(loadRecordingDrafts()[0]?.importedAudio?.phase).toBe("complete");
    expect(spool.size).toBe(0);
    expect(screen.getByRole("button", { name: /Save recording/ })).toBeEnabled();
  });

  it("cleans the acknowledged prefix when a later import chunk fails", async () => {
    const append = vi.mocked(knowledgeApi.appendRecordingChunk);
    append.mockImplementationOnce(append.getMockImplementation()!)
      .mockRejectedValueOnce(new Error("Second chunk interrupted"));
    const file = new File([new Uint8Array(8 * 1024 * 1024 + 1)], "Field audio.webm", {
      type: "audio/webm",
    });
    await importRecording(file);

    expect(screen.getByText(/Second chunk interrupted/)).toBeVisible();
    expect(server.nextExpectedSequence).toBe(1);
    expect([...spool.keys()]).toEqual([1]);
    expect(knowledgeApi.completeRecordingSession).not.toHaveBeenCalled();
  });

  it("preserves an incomplete import without uploading its partial draft on restore", async () => {
    await spoolRecordingChunk(
      server.id, 0, new Blob(["a"], { type: "audio/webm" }), "wsp_primary", "import",
    );
    const importedAudio = {
      fileName: "partial.webm", contentType: "audio/webm", sizeBytes: 2,
      chunkSizeBytes: 1, chunkCount: 2, stagedChunkCount: 1, checksumAlgorithm: "SHA-256", phase: "staging",
    };
    window.localStorage.setItem("gunther:recording-drafts", JSON.stringify([{
      id: server.id, formatVersion: 3, title: "Partial recording", transcript: "",
      summary: null, seconds: 0, recording: server, moments: [], recordingContext: "lecture",
      knowledgeBaseId: "", workspaceId: "wsp_primary", updatedAt: server.updatedAt, importedAudio,
    }]));
    recordingSheet();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Partial recording/ })); });

    expect(screen.getByText(/initial app-owned copy was interrupted/)).toBeVisible();
    expect(knowledgeApi.appendRecordingChunk).not.toHaveBeenCalled();
    expect(knowledgeApi.completeRecordingSession).not.toHaveBeenCalled();
    expect(loadRecordingDrafts()[0]?.importedAudio).toEqual(importedAudio);
    expect([...spool.keys()]).toEqual([0]);
  });

  it.each([
    { label: "missing suffix chunk", sequence: 0, prefixBytes: 0, local: "ab", corrupt: false },
    { label: "wrong prefix size", sequence: 1, prefixBytes: 1, local: "c", corrupt: false },
    { label: "invalid manifest", sequence: 0, prefixBytes: 0, local: "ab", corrupt: true },
  ])("verifies a resumed import with a $label before uploading any chunk", async ({
    sequence, prefixBytes, local, corrupt,
  }) => {
    server = { ...server, nextExpectedSequence: sequence, sizeBytes: prefixBytes };
    if (sequence > 0) {
      await spoolRecordingChunk(
        server.id, 0, new Blob(["ab"], { type: "audio/webm" }), "wsp_primary", "import",
      );
    }
    await spoolRecordingChunk(
      server.id, sequence, new Blob([local], { type: "audio/webm" }), "wsp_primary", "import",
    );
    const importedAudio = {
      fileName: "resume.webm", contentType: "audio/webm", sizeBytes: 3,
      chunkSizeBytes: 2, chunkCount: 2, stagedChunkCount: 2, phase: "uploading",
      checksumAlgorithm: corrupt ? "unknown" : "SHA-256",
    };
    window.localStorage.setItem("gunther:recording-drafts", JSON.stringify([{
      id: server.id, formatVersion: 3, title: "Resumed import", transcript: "",
      summary: null, seconds: 0, recording: server, moments: [], recordingContext: "lecture",
      knowledgeBaseId: "", workspaceId: "wsp_primary", updatedAt: server.updatedAt, importedAudio,
    }]));
    recordingSheet();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Resumed import/ })); });

    expect(screen.getByText(/does not match a complete import manifest/)).toBeVisible();
    expect(knowledgeApi.appendRecordingChunk).not.toHaveBeenCalled();
    expect(knowledgeApi.completeRecordingSession).not.toHaveBeenCalled();
    expect([...spool.keys()]).toEqual(sequence > 0 ? [0, sequence] : [sequence]);
  });

  it.each([
    { savedFormat: "segments without a grouping field", grouping: { state: "idle" } },
    { savedFormat: "timed text alone", grouping: { state: "off" } },
  ])("reopens and saves an accepted draft with $savedFormat when checkpoint writes fail", async ({ grouping }) => {
    const state = transcriptFromText([{ startSeconds: 9, text: "Saved lecture words." }])!;
    const transcript = renderTranscript(state);
    const segments = grouping.state === "idle" ? { ...state, grouping: undefined } : null;
    server = {
      ...server, status: "completed", durationSeconds: 15, sizeBytes: 128, transcript,
      transcriptSegments: segments, checkpointRevision: 2, checkpointedAt: server.updatedAt,
      recovery: { ...server.recovery, canResume: false, audioAvailable: true },
    };
    vi.mocked(knowledgeApi.checkpointRecordingSession)
      .mockRejectedValue(new Error("Checkpoint writes unavailable"));
    window.localStorage.setItem("gunther:recording-drafts", JSON.stringify([{
      id: server.id, formatVersion: 3, title: "Preserved lecture", transcript, segments,
      summary: null, seconds: 15, recording: server, moments: [], recordingContext: "lecture",
      knowledgeBaseId: "", workspaceId: "wsp_primary", updatedAt: server.updatedAt,
    }]));
    const onCaptured = vi.fn().mockResolvedValue(undefined);
    const { container } = recordingSheet(onCaptured);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Preserved lecture/ })); });
    expect(container.querySelector("audio")).toHaveAttribute("src", recordingAssetUrl(server.id));
    expect(screen.getByRole("button", { name: "Play from 00:09" })).toBeEnabled();
    expect(loadRecordingDrafts()[0]?.segments?.grouping).toEqual(grouping);
    await act(async () => { await vi.advanceTimersByTimeAsync(800); });
    expect(screen.getByRole("button", { name: /Save recording/ })).toBeEnabled();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Save recording/ })); });
    expect(onCaptured.mock.calls[0]?.[2]).toContain(transcript);
    expect(knowledgeApi.completeRecordingSession).not.toHaveBeenCalled();
  });

  it.each(["live", "imported"])("reopens a completed %s recording with a trailing newline despite checkpoint failure", async (kind) => {
    const transcript = "Saved words with a trailing newline.\n";
    server = {
      ...server, status: "completed", durationSeconds: 15, sizeBytes: 128, nextExpectedSequence: 1,
      transcript, checkpointRevision: 2, checkpointedAt: server.updatedAt,
      recovery: { ...server.recovery, canResume: false, audioAvailable: true },
    };
    const importedAudio = kind === "imported" ? {
      fileName: server.fileName, contentType: server.contentType, sizeBytes: server.sizeBytes,
      chunkSizeBytes: 8 * 1024 * 1024, chunkCount: 1, stagedChunkCount: 1,
      checksumAlgorithm: "SHA-256", phase: "complete",
    } : null;
    vi.mocked(knowledgeApi.checkpointRecordingSession).mockRejectedValue(new Error("Checkpoint writes unavailable"));
    window.localStorage.setItem("gunther:recording-drafts", JSON.stringify([{
      id: server.id, formatVersion: 3, title: "Saved recording", transcript,
      summary: null, seconds: server.durationSeconds, recording: server, moments: [], recordingContext: "lecture",
      knowledgeBaseId: "", workspaceId: "wsp_primary", updatedAt: server.updatedAt, importedAudio,
    }]));

    const onCaptured = vi.fn().mockResolvedValue(undefined);
    recordingSheet(onCaptured);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Saved recording/ })); });
    await act(async () => { await vi.advanceTimersByTimeAsync(800); });
    expect(screen.getByRole("button", { name: /Save recording/ })).toBeEnabled();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Save recording/ })); });
    expect(onCaptured.mock.calls[0]?.[2]).toContain(transcript.trimEnd());
    expect(server.transcript).toBe(transcript);
    expect(knowledgeApi.completeRecordingSession).not.toHaveBeenCalled();
  });

  it("reopens a v2 draft with the newer saved checkpoint and its timed audio", async () => {
    const firstCheckpoint = { ...server, transcript: "[00:00] Opening words.", checkpointRevision: 1 };
    const earlier = new Date(Date.parse(server.updatedAt) - 5_000).toISOString();
    const segments = transcriptFromText([
      { startSeconds: 0, text: "Opening words." },
      { startSeconds: 9, text: "Words from the newer checkpoint." },
    ])!;
    server = {
      ...server, status: "completed", sizeBytes: 128, nextExpectedSequence: 1, durationSeconds: 15,
      transcript: renderTranscript(segments), transcriptSegments: { ...segments, grouping: undefined },
      checkpointRevision: 2, checkpointedAt: server.updatedAt,
      recovery: { ...server.recovery, canResume: false, audioAvailable: true },
    };
    vi.mocked(knowledgeApi.checkpointRecordingSession).mockResolvedValue(server);
    window.localStorage.setItem("gunther:recording-drafts", JSON.stringify([{
      id: server.id, formatVersion: 2, title: "Saved lecture", transcript: firstCheckpoint.transcript,
      summary: null, seconds: 5, recording: firstCheckpoint, moments: [], recordingContext: "lecture",
      knowledgeBaseId: "", workspaceId: "wsp_primary", updatedAt: earlier,
    }]));

    const onCaptured = vi.fn().mockResolvedValue(undefined);
    const { container } = recordingSheet(onCaptured);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Saved lecture/ })); });
    expect(container.querySelector("audio")).toHaveAttribute("src", recordingAssetUrl(server.id));
    expect(screen.getByRole("button", { name: "Play from 00:09" })).toBeEnabled();
    expect(loadRecordingDrafts()[0]).toMatchObject({
      formatVersion: 3, transcript: server.transcript, recording: { checkpointRevision: 2 },
      segments: { grouping: { state: "idle" } },
    });

    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Save recording/ })); });
    expect(onCaptured).toHaveBeenCalledOnce();
    const content = parseRecordingContent(onCaptured.mock.calls[0]![2], {
      recordingId: server.id, recordingDurationSeconds: server.durationSeconds,
    });
    expect(content).toMatchObject({
      recordingId: server.id, durationSeconds: 15, transcriptText: server.transcript,
    });
    expect(loadRecordingDrafts()).toEqual([]);
  });

  it("freezes the latest live text and ignores late checks and grouping answers after saving", async () => {
    const checking = deferred<Awaited<ReturnType<typeof knowledgeApi.relistenRecording>>>();
    const grouping = deferred<Awaited<ReturnType<typeof knowledgeApi.groupParagraphs>>>();
    vi.spyOn(knowledgeApi, "relistenRecording").mockReturnValue(checking.promise);
    vi.spyOn(knowledgeApi, "groupParagraphs").mockReturnValue(grouping.promise);
    const { socket, onCaptured } = await startCapture(false);
    piece(socket, "confirmed", 0, 61_000, "Confirmed text.");
    expect(knowledgeApi.groupParagraphs).toHaveBeenCalledOnce();
    await act(async () => socket.receive({ type: "service.ready", check_again: true, group_paragraphs: true }));
    piece(socket, "live", 61_000, 122_000, "Latest live text.");
    expect(knowledgeApi.relistenRecording).toHaveBeenCalledOnce();

    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Finish" })); });
    act(() => socket.receive({ type: "transcript.flushed", until_ms: 122_000 }));
    expect(screen.getByRole("button", { name: /Save recording/ })).toBeEnabled();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Save recording/ })); });
    expect(onCaptured).toHaveBeenCalledOnce();
    const saved = onCaptured.mock.calls[0]?.[2] as string;
    expect(saved).toContain("Confirmed text.");
    expect(saved).toContain("Latest live text.");
    expect(vi.mocked(knowledgeApi.relistenRecording).mock.calls[0]?.[2]?.aborted).toBe(true);
    expect(vi.mocked(knowledgeApi.groupParagraphs).mock.calls[0]?.[2]?.aborted).toBe(true);

    await act(async () => {
      checking.resolve({ text: "Late replacement.", sentences: [], model: "test", provider: "test", missing: [] });
      grouping.resolve({ starts: [0, 1], model: "test" });
    });
    expect(loadRecordingDrafts()).toEqual([]);
    expect(server.transcript).toContain("Latest live text.");
    expect(server.transcript).not.toContain("Late replacement.");
    expect(knowledgeApi.groupParagraphs).toHaveBeenCalledOnce();
  });

  it("preserves typed transcripts when saving before the live transcript finishes", async () => {
    const { onCaptured } = await startCapture();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Finish" })); });
    fireEvent.change(screen.getByRole("textbox", { name: "" }), { target: { value: "My pasted transcript." } });
    expect(screen.getByRole("button", { name: /Save recording/ })).toBeEnabled();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Save recording/ })); });
    expect(onCaptured).toHaveBeenCalledOnce();
    expect(onCaptured.mock.calls[0]?.[2]).toContain("My pasted transcript.");
  });

  it("labels heard text as time windows when Analysis is unavailable", async () => {
    const { socket } = await startCapture(false, false);
    piece(socket, "heard", 0, 5_000, "Already heard text.");
    expect(screen.getByText(/New transcript text is shown by time window/)).toBeVisible();
    expect(screen.getByText("Already heard text.")).toBeVisible();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Finish" }));
      socket.receive({ type: "transcript.flushed", until_ms: 5_000 });
    });
  });

  it("logs a malformed frame and accepts the next live transcript piece", async () => {
    const { socket } = await startCapture(false, false);
    const warn = vi.spyOn(log, "warn").mockImplementation(() => undefined);

    act(() => socket.onmessage?.({ data: '{"text":"Partial transcript"' }));
    expect(warn).toHaveBeenCalledExactlyOnceWith("transcription", "Received an invalid live transcription frame.");

    piece(socket, "heard", 0, 5_000, "Words after the bad frame.");
    expect(screen.getByText("Words after the bad frame.")).toBeVisible();
  });

  it("stamps 44.1 kHz audio from the emitted samples across reconnect", async () => {
    const { socket } = await startCapture(false, false);
    const audio = RecordingAudioContext.latest;
    audio.sampleRate = 44_100;
    const captureBlock = () => audio.capture(4096 / audio.sampleRate);
    act(captureBlock);
    piece(socket, "heard", 0, 92, "First block.");
    act(() => {
      socket.close();
      captureBlock();
      vi.advanceTimersByTime(750);
    });
    const resumed = RecordingSocket.latest;
    expect(resumed).not.toBe(socket);
    act(() => {
      resumed.onopen?.();
      captureBlock();
      captureBlock();
    });
    expect(resumed.send.mock.calls.map(([frame]) => JSON.parse(frame).offset_ms)).toEqual([92, 185, 278]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Finish" }));
      resumed.receive({ type: "transcript.flushed", until_ms: 370 });
    });
  });

  it("uses audio time after delayed timer ticks and snapshots the last samples on Pause, Mark and Finish", async () => {
    vi.spyOn(pcm, "encodePcm16").mockReturnValue("audio");
    const { onCaptured } = await startCapture(false, false);
    const audio = RecordingAudioContext.latest;
    // Six seconds of real audio passed, while the UI timer got only one callback.
    act(() => { audio.capture(6.4); vi.advanceTimersByTime(1_000); });
    expect(document.querySelector(".lecture-clock strong")).toHaveTextContent("00:06");
    act(() => audio.capture(9.25));
    fireEvent.click(screen.getByRole("button", { name: "Mark moment" }));
    expect(document.querySelector(".recording-moments strong")).toHaveTextContent("00:15");
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Pause" })); });
    expect(server.durationSeconds).toBe(15);
    act(() => { vi.advanceTimersByTime(10_000); audio.capture(20); });
    expect(document.querySelector(".lecture-clock strong")).toHaveTextContent("00:15");
    fireEvent.click(screen.getByRole("button", { name: "Resume" }));
    act(() => audio.capture(2.4));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Finish" })); });
    expect(server.durationSeconds).toBe(18);
    expect(server.moments[0]?.seconds).toBe(15);
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Save recording/ })); });
    expect(onCaptured.mock.calls[0]?.[2]).toContain("Duration: 00:18");
  });

  it("slices a sent frame that straddles heardUntil when reconnecting so the heard prefix is not replayed", async () => {
    const { socket } = await startCapture(false, false);
    const audio = RecordingAudioContext.latest;
    audio.sampleRate = 44_100;
    const captureBlock = () => audio.capture(4096 / audio.sampleRate);
    act(captureBlock);
    // Boundary lands mid-frame inside block 0 (0..92 ms).
    piece(socket, "heard", 0, 50, "Partial block.");
    act(() => {
      socket.close();
      captureBlock();
      vi.advanceTimersByTime(750);
    });
    const resumed = RecordingSocket.latest;
    expect(resumed).not.toBe(socket);
    act(() => {
      resumed.onopen?.();
    });
    const frames = resumed.send.mock.calls.map(([frame]) => JSON.parse(frame));
    expect(frames.map((frame) => frame.offset_ms)).toEqual([50, 92]);
    // 1486 total 16 kHz samples minus 800 heard samples (50 ms * 16) = 686 samples (1372 bytes).
    expect(window.atob(frames[0].audio).length).toBe(1372);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Finish" }));
      resumed.receive({ type: "transcript.flushed", until_ms: 185 });
    });
  });

  it("matches transcript.flushed FIFO with tight tolerance and ignores a stale Pause flush after Resume", async () => {
    const relisten = vi.spyOn(knowledgeApi, "relistenRecording").mockResolvedValue({ text: "Before pause.", sentences: [], model: "m", provider: "p", missing: [] });
    const { socket } = await startCapture(true, false);
    const audio = RecordingAudioContext.latest;
    act(() => { audio.capture(1.0); });
    piece(socket, "p1", 0, 1_000, "Before pause.");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Resume" }));
    });
    // Record 85 ms more and Finish before the delayed 1000 ms Pause ack arrives.
    act(() => { audio.capture(0.085); });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Finish" }));
    });
    await act(async () => {
      socket.receive({ type: "transcript.flushed", until_ms: 1_000 });
    });
    // Delayed Pause ack (1000 ms) satisfies only waiter 1; Stop waiter (1085 ms) stays open.
    expect(relisten).not.toHaveBeenCalled();
    expect(socket.close).not.toHaveBeenCalled();
    await act(async () => {
      socket.receive({ type: "transcript.flushed", until_ms: 1_085 });
    });
    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(relisten).toHaveBeenCalledTimes(1);
  });

  it("still stops the recorder and closes audio if the transcription socket throws on Finish", async () => {
    const { socket } = await startCapture(false, false);
    const audio = RecordingAudioContext.latest;
    act(() => { audio.capture(1); });
    socket.send.mockImplementation(() => { throw new Error("Socket closed mid-send"); });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Finish" }));
    });
    expect(screen.getByRole("button", { name: /Save recording/ })).toBeVisible();
  });
});
