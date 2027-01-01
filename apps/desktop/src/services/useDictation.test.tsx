// @vitest-environment jsdom
import "../test/setup";
import { act, cleanup, renderHook } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { log } from "../log";
import { useDictatedField } from "./useDictatedField";
import { MIC_DEVICE_STORAGE_KEY, writeMicrophoneDeviceId } from "./microphone";
import { useDictation } from "./useDictation";

class Socket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 3;
  static instances: Socket[] = [];
  readyState = Socket.CONNECTING;
  bufferedAmount = 0;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  sent: Array<Record<string, unknown>> = [];
  constructor(public url: string) { Socket.instances.push(this); }
  send = vi.fn((data: string) => {
    if (this.readyState !== Socket.OPEN) throw new Error("Socket is not open.");
    this.sent.push(JSON.parse(data));
  });
  close = vi.fn(() => { this.readyState = Socket.CLOSED; });
  disconnect() {
    this.readyState = Socket.CLOSED;
    this.onclose?.();
  }
  receive(event: Record<string, unknown>) {
    if (this.readyState === Socket.CONNECTING) this.readyState = Socket.OPEN;
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(event) }));
  }
}

function microphone() {
  const track = {
    readyState: "live" as MediaStreamTrackState, muted: false,
    onended: null as (() => void) | null, onmute: null as (() => void) | null, stop: vi.fn(),
  };
  const stream = { getTracks: () => [track], getAudioTracks: () => [track] } as unknown as MediaStream;
  return { track, stream };
}

function audioContext() {
  const processor = { onaudioprocess: null as ((event: AudioProcessingEvent) => void) | null, connect: vi.fn(), disconnect: vi.fn() };
  const source = { connect: vi.fn(), disconnect: vi.fn() };
  return {
    processor,
    source,
    sampleRate: 16_000,
    state: "running",
    onstatechange: null as (() => void) | null,
    destination: {},
    resume: vi.fn<() => Promise<void>>().mockResolvedValue(undefined),
    close: vi.fn().mockResolvedValue(undefined),
    createScriptProcessor: vi.fn(() => processor),
    createMediaStreamSource: vi.fn(() => source),
  };
}

const getUserMedia = vi.fn<MediaDevices["getUserMedia"]>();
let mic: ReturnType<typeof microphone>;
let context: ReturnType<typeof audioContext>;
const phrase = (text: string, final = false) => ({ type: "transcript.piece", id: "sentence", start_ms: 0, text, final });
const ready = { type: "service.ready", stream: true, protocol: 2, live: "stream" };
const flushed = (until_ms: number) => ({ type: "transcript.flushed", until_ms });

beforeEach(() => {
  Socket.instances = [];
  mic = microphone();
  context = audioContext();
  getUserMedia.mockReset().mockResolvedValue(mic.stream);
  Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: { getUserMedia } });
  vi.stubGlobal("WebSocket", Socket);
  vi.stubGlobal("AudioContext", vi.fn(function () { return context; }));
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); });

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

function audioEvent(sample = 0) {
  return { inputBuffer: { getChannelData: () => new Float32Array(1_024).fill(sample) } } as unknown as AudioProcessingEvent;
}

function audio(sample = 0) {
  context.processor.onaudioprocess?.(audioEvent(sample));
}

function appendedPcm(socket: Socket) {
  return socket.sent.flatMap(({ audio }) => typeof audio === "string" ? [window.atob(audio)] : []);
}

function renderDictation() {
  const onText = vi.fn(), onStart = vi.fn(), onComplete = vi.fn(), onError = vi.fn();
  const hook = renderHook(() => useDictation(onText, { onStart, onComplete, onError }));
  return { ...hook, onText, onStart, onComplete, onError };
}

async function setup() {
  const take = renderDictation();
  await act(async () => { await take.result.current.start(); });
  return { ...take, socket: Socket.instances[0]! };
}

describe("streaming dictation lifecycle", () => {
  it("starts both operations immediately, batches to ~100ms, and drains remainder on stop", async () => {
    const permission = deferred<MediaStream>();
    getUserMedia.mockReturnValueOnce(permission.promise);
    const { result, onStart } = renderDictation();
    let starting!: Promise<void>;
    act(() => { starting = result.current.start(); });

    expect(onStart).toHaveBeenCalledTimes(1);
    expect(getUserMedia).toHaveBeenCalledExactlyOnceWith({ audio: { echoCancellation: { ideal: false } } });
    expect(Socket.instances).toHaveLength(1);
    const socket = Socket.instances[0]!;
    expect(socket.url).toContain("purpose=dictation&protocol=2&sample_rate=16000&offset_ms=0&stream=true");
    expect(result.current.state).toBe("starting");
    act(() => socket.receive(ready));
    expect(result.current.state).toBe("starting");

    await act(async () => { permission.resolve(mic.stream); await starting; });
    expect(context.createScriptProcessor).toHaveBeenCalledExactlyOnceWith(1_024, 1, 1);
    mic.track.muted = true;
    act(() => audio());
    expect(result.current.state).toBe("starting");
    expect(socket.sent).toHaveLength(0);

    mic.track.muted = false;
    // One 1024-sample block (64 ms) is buffered until >= 1600 samples (100 ms) accumulate.
    act(() => audio());
    expect(result.current.state).toBe("listening");
    expect(socket.sent).toHaveLength(0);
    // Second block reaches 2048 samples (128 ms) and flushes one batched frame at offset_ms 0.
    act(() => audio());
    expect(socket.sent).toHaveLength(1);
    expect(socket.sent[0]).toMatchObject({ type: "input_audio_buffer.append", offset_ms: 0 });
    expect(appendedPcm(socket)).toEqual(["\0".repeat(4_096)]);
    // A trailing partial block is drained on stop right before commit at offset_ms 128.
    act(() => { audio(0.25); result.current.stop(); });
    expect(socket.sent.map(({ type }) => type)).toEqual([
      "input_audio_buffer.append",
      "input_audio_buffer.append",
      "input_audio_buffer.commit",
    ]);
    expect(socket.sent[1]).toMatchObject({ type: "input_audio_buffer.append", offset_ms: 128 });
    expect(appendedPcm(socket)[1]!.length).toBe(2_048);
  });

  it("reads the preferred input for each new take and leaves the current take alone", async () => {
    const { result } = renderDictation();
    try {
      writeMicrophoneDeviceId("desk-input");
      await act(async () => { await result.current.start(); });
      expect(getUserMedia).toHaveBeenCalledExactlyOnceWith({
        audio: { echoCancellation: { ideal: false }, deviceId: { ideal: "desk-input" } },
      });
      writeMicrophoneDeviceId("");
      expect(getUserMedia).toHaveBeenCalledTimes(1);
      act(() => result.current.cancel());
      mic = microphone();
      getUserMedia.mockResolvedValue(mic.stream);
      await act(async () => { await result.current.start(); });
      expect(getUserMedia).toHaveBeenLastCalledWith({ audio: { echoCancellation: { ideal: false } } });
    } finally {
      localStorage.removeItem(MIC_DEVICE_STORAGE_KEY);
    }
  });

  it("updates volume meter imperatively via subscribeLevel/levelRef and syncs immediately on subscribe", async () => {
    const { result, socket } = await setup();
    const seen: number[] = [];
    const unsubscribe = result.current.subscribeLevel((lvl) => seen.push(lvl));
    expect(seen).toEqual([0]);
    act(() => audio(0.25));
    expect(result.current.state).toBe("listening");
    expect("level" in result.current).toBe(false);
    expect(result.current.levelRef.current).toBeGreaterThan(0);
    expect(seen.at(-1)).toBeGreaterThan(0);
    // Late subscriber receives current level immediately.
    const lateSeen: number[] = [];
    const unsubLate = result.current.subscribeLevel((lvl) => lateSeen.push(lvl));
    expect(lateSeen).toEqual([result.current.levelRef.current]);
    unsubLate();
    act(() => {
      socket.receive(ready);
      audio(0.5);
      result.current.stop();
    });
    expect(result.current.levelRef.current).toBe(0);
    expect(seen.at(-1)).toBe(0);
    unsubscribe();
    expect(socket.sent.map(({ type }) => type)).toEqual([
      "input_audio_buffer.append",
      "input_audio_buffer.commit",
    ]);
    expect(appendedPcm(socket)[0]!.length).toBe(4_096);
  });

  it("shows revisions before stopping and keeps the confirmed final", async () => {
    const { result, socket, onText, onComplete } = await setup();
    act(() => {
      socket.receive(ready);
      audio();
      socket.receive(phrase("今天"));
    });
    expect(result.current.transcript).toBe("今天");
    act(() => socket.receive(phrase("今天测试流式输入。", true)));
    expect(onText.mock.lastCall?.[0]).toBe("今天测试流式输入。");
    const updates = onText.mock.calls.length;
    act(() => {
      socket.receive(phrase("今天测试流式输入。", true));
      socket.receive(phrase("今天"));
      result.current.stop();
    });
    expect(onText).toHaveBeenCalledTimes(updates);
    expect(onComplete).not.toHaveBeenCalled();
    expect(result.current.state).toBe("finishing");
    act(() => socket.receive(flushed(64)));
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("今天测试流式输入。", "completed");
    expect(result.current.state).toBe("idle");
  });

  it("releases capture on Stop, drains the batched blocks in order and commits once", async () => {
    const { result, socket, onComplete } = await setup();
    const deliverBlock = context.processor.onaudioprocess!;
    act(() => { audio(0.25); audio(0.5); result.current.stop(); });
    expect(socket.sent).toHaveLength(0);
    expect(result.current.state).toBe("finishing");
    expect(result.current.levelRef.current).toBe(0);
    expect(mic.track.stop).toHaveBeenCalledTimes(1);
    expect(context.source.disconnect).toHaveBeenCalledTimes(1);
    expect(context.processor.disconnect).toHaveBeenCalledTimes(1);
    expect(context.processor.onaudioprocess).toBeNull();
    expect(context.close).toHaveBeenCalledTimes(1);
    act(() => {
      deliverBlock(audioEvent(0.75));
      socket.receive(flushed(128));
    });
    expect(onComplete).not.toHaveBeenCalled();
    act(() => {
      socket.receive(ready);
      socket.receive(ready);
      result.current.stop();
      deliverBlock(audioEvent(0.75));
    });
    expect(socket.sent.map(({ type }) => type)).toEqual([
      "input_audio_buffer.append", "input_audio_buffer.commit",
    ]);
    expect(appendedPcm(socket)[0]!.length).toBe(4_096);
    act(() => {
      socket.receive(phrase("最后一句。", true));
      socket.receive(flushed(128));
      socket.receive(flushed(128));
    });
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("最后一句。", "completed");
    expect(mic.track.stop).toHaveBeenCalledTimes(1);
    expect(context.processor.disconnect).toHaveBeenCalledTimes(1);
    expect(context.close).toHaveBeenCalledTimes(1);
    expect(socket.close).toHaveBeenCalledTimes(1);
  });

  it.each(["stop", "cancel", "unmount"] as const)("closes the connecting socket on %s during permission and releases the late stream", async (action) => {
    const permission = deferred<MediaStream>();
    getUserMedia.mockReturnValueOnce(permission.promise);
    const { result, onComplete, onError, unmount } = renderDictation();
    let starting!: Promise<void>;
    act(() => { starting = result.current.start(); });
    const socket = Socket.instances[0]!;
    expect(socket.readyState).toBe(Socket.CONNECTING);
    if (action === "unmount") unmount();
    else act(() => result.current[action]());
    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(socket.sent).toHaveLength(0);
    if (action !== "unmount") expect(result.current.state).toBe("idle");
    if (action === "stop") expect(onComplete).toHaveBeenCalledExactlyOnceWith("", "cancelled");
    else expect(onComplete).not.toHaveBeenCalled();

    await act(async () => { permission.resolve(mic.stream); await starting; });
    expect(mic.track.stop).toHaveBeenCalledTimes(1);
    expect(AudioContext).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();
    expect(socket.sent).toHaveLength(0);
  });

  it("cancels during resume without wiring the graph after resume settles", async () => {
    const resume = deferred<void>();
    context.resume.mockReturnValueOnce(resume.promise);
    const { result, onComplete, onError } = renderDictation();
    let starting!: Promise<void>;
    await act(async () => { starting = result.current.start(); });
    const socket = Socket.instances[0]!;
    expect(context.resume).toHaveBeenCalledTimes(1);
    expect(result.current.state).toBe("starting");
    act(() => result.current.stop());
    expect(result.current.state).toBe("idle");
    expect(mic.track.stop).toHaveBeenCalledTimes(1);
    expect(context.close).toHaveBeenCalledTimes(1);
    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("", "cancelled");

    await act(async () => { resume.resolve(); await starting; });
    expect(context.createMediaStreamSource).not.toHaveBeenCalled();
    expect(context.createScriptProcessor).not.toHaveBeenCalled();
    expect(result.current.state).toBe("idle");
    expect(socket.sent).toHaveLength(0);
    expect(onError).not.toHaveBeenCalled();
  });

  it.each([
    ["NotAllowedError", "Microphone access was denied"],
    ["NotFoundError", "No microphone was found"],
  ])("closes the connecting socket if permission fails with %s", async (name, message) => {
    getUserMedia.mockRejectedValueOnce(new DOMException("Microphone unavailable", name));
    const { result, socket, onComplete, onError } = await setup();
    expect(result.current.state).toBe("idle");
    expect(onError).toHaveBeenCalledExactlyOnceWith(expect.stringContaining(message));
    expect(onComplete).not.toHaveBeenCalled();
    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(socket.sent).toHaveLength(0);
    expect(AudioContext).not.toHaveBeenCalled();
  });

  it.each([
    ["a service error", (socket: Socket) => socket.receive({ type: "service.error", message: "Connection refused." }), "Connection refused"],
    ["a transport error", (socket: Socket) => socket.onerror?.(), "Could not reach"],
    ["a disconnect", (socket: Socket) => socket.disconnect(), "closed before it finished"],
  ] as const)("releases a late permission grant after %s", async (_event, failSocket, message) => {
    const permission = deferred<MediaStream>();
    getUserMedia.mockReturnValueOnce(permission.promise);
    const { result, onError, onComplete } = renderDictation();
    let starting!: Promise<void>;
    act(() => { starting = result.current.start(); });
    const socket = Socket.instances[0]!;
    act(() => failSocket(socket));
    expect(result.current.state).toBe("idle");
    expect(socket.readyState).toBe(Socket.CLOSED);
    expect(onError).toHaveBeenCalledExactlyOnceWith(expect.stringContaining(message));
    expect(onComplete).not.toHaveBeenCalled();

    await act(async () => { permission.resolve(mic.stream); await starting; });
    expect(mic.track.stop).toHaveBeenCalledTimes(1);
    expect(AudioContext).not.toHaveBeenCalled();
    expect(socket.sent).toHaveLength(0);
  });

  it.each(["permission", "resume", "first input"] as const)("keeps the 10s microphone deadline after early service readiness while waiting for %s", async (phase) => {
    vi.useFakeTimers();
    const permission = deferred<MediaStream>();
    const resume = deferred<void>();
    if (phase === "permission") getUserMedia.mockReturnValueOnce(permission.promise);
    if (phase === "resume") context.resume.mockReturnValueOnce(resume.promise);
    const { result, onError, onComplete } = renderDictation();
    let starting!: Promise<void>;
    await act(async () => { starting = result.current.start(); });
    const socket = Socket.instances[0]!;
    act(() => socket.receive(ready));
    expect(result.current.state).toBe("starting");
    act(() => vi.advanceTimersByTime(10_001));
    expect(result.current.state).toBe("idle");
    expect(onError).toHaveBeenCalledExactlyOnceWith(expect.stringContaining("microphone could not start"));
    expect(onComplete).not.toHaveBeenCalled();
    expect(socket.close).toHaveBeenCalledTimes(1);

    await act(async () => { permission.resolve(mic.stream); resume.resolve(); await starting; });
    expect(mic.track.stop).toHaveBeenCalledTimes(1);
    if (phase !== "first input") expect(context.createScriptProcessor).not.toHaveBeenCalled();
  });

  it("keeps the 10s socket readiness deadline while quiet microphone blocks keep arriving", async () => {
    vi.useFakeTimers();
    const { result, socket, onError, onComplete } = await setup();
    act(() => audio());
    expect(result.current.state).toBe("listening");
    act(() => {
      for (let second = 0; second < 10; second += 1) {
        vi.advanceTimersByTime(1_000);
        audio(0);
      }
    });
    expect(result.current.state).toBe("idle");
    expect(onError).toHaveBeenCalledExactlyOnceWith(expect.stringContaining("Could not connect to live transcription"));
    expect(onComplete).not.toHaveBeenCalled();
    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(socket.sent).toHaveLength(0);
    expect(mic.track.stop).toHaveBeenCalledTimes(1);
  });

  it("releases capture immediately when the microphone disconnects without an open socket", async () => {
    const { result, socket, onError, onComplete } = await setup();
    act(() => {
      audio();
      mic.track.readyState = "ended";
      mic.track.onended?.();
    });
    expect(result.current.state).toBe("idle");
    expect(onError).toHaveBeenCalledExactlyOnceWith(expect.stringContaining("microphone disconnected"));
    expect(onComplete).not.toHaveBeenCalled();
    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(context.close).toHaveBeenCalledTimes(1);
    expect(mic.track.stop).toHaveBeenCalledTimes(1);
  });

  it.each(["ended", "closed", "closed during callback"])("drains queued PCM on %s and reports an interruption with the flushed preview", async (source) => {
    const { result, socket, onError, onComplete, onText } = await setup();
    act(() => {
      socket.receive(ready);
      audio(0.25);
      audio(0.5);
      audio(-0.25);
      socket.receive(phrase("Before failure"));
      if (source === "ended") {
        mic.track.readyState = "ended";
        mic.track.onended?.();
      } else {
        context.state = "closed";
        if (source === "closed") context.onstatechange?.();
        else audio();
      }
    });
    expect(result.current.state).toBe("finishing");
    expect(mic.track.stop).toHaveBeenCalledOnce();
    expect(context.onstatechange).toBeNull();
    expect(socket.sent.map(({ type }) => type)).toEqual([
      "input_audio_buffer.append", "input_audio_buffer.append", "input_audio_buffer.commit",
    ]);
    expect(appendedPcm(socket).map((block) => block.length)).toEqual([4_096, 2_048]);
    expect(onError).not.toHaveBeenCalled();
    act(() => {
      socket.receive(phrase("Delivered final words"));
      socket.receive(flushed(192));
    });
    expect(onText.mock.lastCall?.[1]?.every((p: { final: boolean }) => p.final)).toBe(true);
    expect(result.current.transcript).toBe("Delivered final words");
    expect(result.current.state).toBe("idle");
    expect(onError).toHaveBeenCalledExactlyOnceWith(expect.stringMatching(/microphone/i));
    expect(onComplete).not.toHaveBeenCalled();
    expect(onText.mock.invocationCallOrder.at(-1)).toBeLessThan(onError.mock.invocationCallOrder[0]!);
  });

  it("preserves a finalized preview for manual Copy when the interruption drain expires", async () => {
    vi.useFakeTimers();
    const { result, socket, onError, onComplete } = await setup();
    act(() => {
      socket.receive(ready);
      audio();
      mic.track.onended?.();
      socket.receive(phrase("Partial preview"));
      vi.advanceTimersByTime(2_799);
    });
    expect(result.current.state).toBe("finishing");
    act(() => vi.advanceTimersByTime(1));
    expect(result.current.pieces[0]?.final).toBe(true);
    expect(result.current.transcript).toBe("Partial preview");
    expect(onError).toHaveBeenCalledExactlyOnceWith(expect.stringContaining("disconnected"));
    expect(onComplete).not.toHaveBeenCalled();
    expect(socket.close).toHaveBeenCalledOnce();
  });

  it.each([16_000, 44_100, 48_000])("requires an exact integer flush at the submitted 16 kHz boundary from %d Hz", async (rate) => {
    context.sampleRate = rate;
    const { result, socket, onComplete } = await setup();
    const sampleCount = Math.round(10 * 1_024 * 16_000 / rate);
    const until = Math.floor(sampleCount * 1000 / 16_000);
    act(() => {
      socket.receive(ready);
      for (let i = 0; i < 10; i += 1) audio();
      result.current.stop();
    });
    expect(appendedPcm(socket).reduce((bytes, frame) => bytes + frame.length, 0) / 2).toBe(sampleCount);
    act(() => {
      socket.receive(flushed(until - 1));
      socket.receive(flushed(until + 1));
      socket.receive(flushed(until + 0.5));
      socket.receive({ type: "transcript.flushed", until_ms: String(until) });
      socket.receive({ type: "transcript.flushed" });
      socket.onmessage?.(new MessageEvent("message", { data: '{"type":"transcript.flushed","until_ms":1e400}' }));
    });
    expect(result.current.state).toBe("finishing");
    expect(onComplete).not.toHaveBeenCalled();
    act(() => {
      socket.receive(phrase("Hello", true));
      socket.receive(flushed(until));
    });
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("Hello", "completed");
  });

  it("cancels immediately in 0 ms when stopped before service readiness with no captured audio", async () => {
    const { result, socket, onComplete, onError } = await setup();
    act(() => result.current.stop());
    expect(result.current.state).toBe("idle");
    expect(socket.sent).toHaveLength(0);
    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(onError).not.toHaveBeenCalled();
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("", "cancelled");
  });

  it("stops capture immediately and sends the retained last block once when ready arrives 2s later", async () => {
    vi.useFakeTimers();
    const { result, socket, onComplete, onError } = await setup();
    act(() => {
      audio(0.25);
      expect(result.current.stop()).toBe("stopping");
      expect(result.current.stop()).toBe("already_stopping");
      vi.advanceTimersByTime(2_000);
    });
    expect(mic.track.stop).toHaveBeenCalledTimes(1);
    expect(socket.sent).toHaveLength(0);
    act(() => {
      socket.receive(ready);
      socket.receive(phrase("Buffered speech", true));
      socket.receive(flushed(64));
    });
    expect(socket.sent.map(({ type }) => type)).toEqual(["input_audio_buffer.append", "input_audio_buffer.commit"]);
    expect(appendedPcm(socket)[0]).toHaveLength(2_048);
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("Buffered speech", "completed");
    expect(result.current.stop()).toBe("idle");
    expect(onError).not.toHaveBeenCalled();
  });

  it("reports a connection failure after 5s with buffered audio before readiness", async () => {
    vi.useFakeTimers();
    const { result, socket, onComplete, onError } = await setup();
    act(() => { audio(); result.current.stop(); });
    expect(result.current.state).toBe("finishing");
    act(() => vi.advanceTimersByTime(4_999));
    expect(result.current.state).toBe("finishing");
    act(() => vi.advanceTimersByTime(1));
    expect(result.current.state).toBe("idle");
    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(onError).toHaveBeenCalledExactlyOnceWith("Could not connect to live transcription. Please try again.");
    expect(onComplete).not.toHaveBeenCalled();
  });

  it.each(["close", "error", "service"] as const)("reports a pre-ready %s after Stop with queued speech", async (reason) => {
    const { result, socket, onComplete, onError } = await setup();
    act(() => {
      audio(); audio();
      result.current.stop();
      if (reason === "error") socket.onerror?.();
      if (reason === "close") socket.disconnect();
      if (reason === "service") socket.receive({ type: "service.error", message: "Setup failed." });
    });
    expect(onError).toHaveBeenCalledExactlyOnceWith("Could not connect to live transcription. Please try again.");
    expect(onComplete).not.toHaveBeenCalled();
    expect(result.current.state).toBe("idle");
  });

  it("commits at zero after Stop on a ready wired graph with no delivered blocks", async () => {
    const { result, socket, onComplete } = await setup();
    act(() => socket.receive(ready));
    act(() => result.current.stop());
    expect(result.current.state).toBe("finishing");
    expect(socket.sent).toEqual([{ type: "input_audio_buffer.commit" }]);
    expect(onComplete).not.toHaveBeenCalled();
    act(() => socket.receive(flushed(0)));
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("", "no_speech");
  });

  it("preserves non-empty draft when backend sends an empty retraction on finish", async () => {
    const { result, socket, onComplete } = await setup();
    act(() => {
      socket.receive(ready);
      audio();
      socket.receive(phrase("Draft"));
      result.current.stop();
      socket.receive(phrase(" ", true));
      socket.receive(flushed(64));
    });
    expect(result.current.transcript).toBe("Draft");
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("Draft", "completed");
  });

  it("returns the latest recognized text without adding a sentence-confirmation gate", async () => {
    const { result, socket, onComplete } = await setup();
    act(() => { socket.receive(ready); socket.receive(phrase("收到的语音文字")); result.current.stop(); });
    act(() => socket.receive(flushed(0)));
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("收到的语音文字", "completed");
    expect(result.current.error).toBeNull();
  });

  it("rejects a zero flush after a 64 ms block and accepts the matching reply later", async () => {
    const { result, socket, onComplete } = await setup();
    act(() => {
      socket.receive(ready);
      audio();
      result.current.stop();
      socket.receive(flushed(0));
    });
    expect(result.current.state).toBe("finishing");
    expect(onComplete).not.toHaveBeenCalled();
    act(() => {
      socket.receive(phrase("Delivered tail", true));
      socket.receive(flushed(64));
    });
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("Delivered tail", "completed");
  });

  it("auto-completes with preserved text when the 2.8s finish deadline expires", async () => {
    vi.useFakeTimers();
    const { result, socket, onComplete, onError, onText } = await setup();
    act(() => { socket.receive(ready); audio(); socket.receive(phrase("已收到。", false)); });
    act(() => result.current.stop());
    act(() => vi.advanceTimersByTime(2_799));
    expect(result.current.state).toBe("finishing");
    act(() => vi.advanceTimersByTime(1));
    expect(result.current.state).toBe("idle");
    expect(result.current.transcript).toBe("已收到。");
    expect(onText.mock.lastCall?.[1]?.every((p: { final: boolean }) => p.final)).toBe(true);
    expect(onError).not.toHaveBeenCalled();
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("已收到。", "completed");
  });

  it("auto-completes with preserved text when socket closes after commit during finishing", async () => {
    const { result, socket, onComplete, onError } = await setup();
    act(() => {
      socket.receive(ready);
      audio();
      socket.receive(phrase("断线前文字", false));
      result.current.stop();
      socket.disconnect();
    });
    expect(result.current.state).toBe("idle");
    expect(onError).not.toHaveBeenCalled();
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("断线前文字", "completed");
  });

  it("supports finishNow() to settle immediately with finalized draft text", async () => {
    const { result, socket, onComplete } = await setup();
    act(() => {
      socket.receive(ready);
      audio();
      socket.receive(phrase("立即完成", false));
      result.current.stop();
      result.current.finishNow();
    });
    expect(result.current.state).toBe("idle");
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("立即完成", "completed");
  });

  it.each([
    ["stream", 2_800],
    ["segments", 4_500],
    ["segments-fixed", 4_500],
    ["whole", 4_500],
  ] as const)("waits for the %s finish budget with no text", async (live, budget) => {
    vi.useFakeTimers();
    const { result, socket, onComplete, onError } = await setup();
    act(() => { socket.receive({ ...ready, live }); audio(); result.current.stop(); });
    act(() => vi.advanceTimersByTime(budget - 1));
    expect(result.current.state).toBe("finishing");
    act(() => vi.advanceTimersByTime(1));
    expect(result.current.state).toBe("idle");
    expect(onError).toHaveBeenCalledExactlyOnceWith("The voice-input connection timed out. Please try again.");
    expect(onComplete).not.toHaveBeenCalled();
  });

  it.each(["service.error", "invalid frame"] as const)("finalizes the last draft exactly once on %s during Stop", async (frame) => {
    const { result, socket, onComplete, onError } = await setup();
    act(() => {
      socket.receive(ready);
      audio();
      socket.receive(phrase("Last draft"));
      result.current.stop();
      if (frame === "service.error") socket.receive({ type: frame, code: "finish_unconfirmed" });
      else socket.onmessage?.(new MessageEvent("message", { data: "{" }));
      socket.disconnect();
    });
    expect(result.current.pieces[0]?.final).toBe(true);
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("Last draft", "completed");
    expect(onError).not.toHaveBeenCalled();
  });

  it.each([
    { type: "service.error", code: "segment_failed", stopped: false },
    { type: "transcript.gap", stopped: true },
  ])("keeps $type when a fatal provider error races Stop (delivered: $stopped)", async ({ stopped, ...loss }) => {
    const { result, socket, onComplete, onError } = await setup();
    act(() => {
      socket.receive({ ...ready, live: "segments" });
      audio();
      socket.receive({ ...loss, message: "A segment is missing." });
      socket.receive(phrase("Saved preview", true));
      if (stopped) result.current.stop();
      socket.receive({ type: "service.error", message: "Provider disconnected." });
      socket.disconnect();
    });
    expect(result.current.transcript).toBe("Saved preview");
    if (stopped) {
      expect(onComplete).toHaveBeenCalledExactlyOnceWith("Saved preview", "completed", "A segment is missing.");
      expect(onError).not.toHaveBeenCalled();
    } else {
      expect(onError).toHaveBeenCalledExactlyOnceWith("Provider disconnected.", "A segment is missing.");
      expect(onComplete).not.toHaveBeenCalled();
    }
  });

  it.each([
    { type: "service.error", code: "segment_failed" }, { type: "transcript.gap" },
  ])("reports unresolved $type instead of no speech on an empty flush", async (event) => {
    const { result, socket, onComplete, onError } = await setup();
    act(() => {
      socket.receive({ ...ready, live: "segments" });
      audio();
      result.current.stop();
      socket.receive({ ...event, message: "Audio was lost." });
      socket.receive(phrase(" ", true));
      socket.receive(flushed(64));
    });
    expect(result.current.state).toBe("idle");
    expect(onError).toHaveBeenCalledExactlyOnceWith("Audio was lost.", "Audio was lost.");
    expect(onComplete).not.toHaveBeenCalled();
  });

  it("accepts a late segmented result with a warning about the missing middle", async () => {
    vi.useFakeTimers();
    const { result, socket, onComplete, onError } = await setup();
    act(() => {
      socket.receive({ ...ready, live: "segments" });
      audio();
      result.current.stop();
      socket.receive({ type: "service.error", code: "segment_failed", message: "Audio was lost." });
      vi.advanceTimersByTime(3_800);
      socket.receive(phrase("Recovered", true));
      socket.receive(flushed(64));
    });
    expect(result.current.error).toBe("Audio was lost.");
    expect(onError).not.toHaveBeenCalled();
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("Recovered", "completed", "Audio was lost.");
  });

  it.each(["middle", "tail"])("keeps a %s gap through commit and reports partial speech exactly once", async (position) => {
    const { result, socket, onComplete, onError } = await setup();
    act(() => {
      socket.receive(ready);
      audio();
      socket.receive(phrase("First.", true));
      socket.receive({ type: "transcript.gap", message: "Audio is missing." });
      if (position === "middle") {
        socket.receive({ ...phrase("Last.", true), id: "next", start_ms: 32 });
      }
      result.current.stop();
      socket.receive(flushed(64));
      socket.receive(flushed(64));
    });
    expect(result.current.error).toBe("Audio is missing.");
    const text = position === "middle" ? "First. Last." : "First.";
    expect(onComplete).toHaveBeenCalledExactlyOnceWith(text, "completed", "Audio is missing.");
    expect(onError).not.toHaveBeenCalled();
  });

  it("keeps listening through mute recovery and regular silent callbacks", async () => {
    vi.useFakeTimers();
    const { result, socket, onError } = await setup();
    act(() => {
      socket.receive(ready);
      audio();
      mic.track.muted = true;
      mic.track.onmute?.();
      vi.advanceTimersByTime(1_000);
      mic.track.muted = false;
      audio(0);
      for (let second = 0; second < 10; second += 1) {
        vi.advanceTimersByTime(1_000);
        audio(0);
      }
    });
    expect(socket.sent).toHaveLength(6);
    expect(result.current.state).toBe("listening");
    expect(onError).not.toHaveBeenCalled();
    act(() => result.current.cancel());
  });

  it.each(["muted", "suspended", "interrupted", "missing callbacks"])("drains a stalled %s mic after the first audio block", async (state) => {
    vi.useFakeTimers();
    const { result, socket, onError } = await setup();
    act(() => {
      socket.receive(ready);
      audio();
      if (state === "muted") {
        mic.track.muted = true;
        mic.track.onmute?.();
        audio();
      } else if (state !== "missing callbacks") {
        context.resume.mockReturnValueOnce(new Promise(() => {}));
        context.state = state;
        context.onstatechange?.();
        context.onstatechange?.();
      }
      vi.advanceTimersByTime(1_999);
    });
    expect(context.resume).toHaveBeenCalledTimes(state === "muted" || state === "missing callbacks" ? 1 : 2);
    expect(result.current.state).toBe("listening");
    expect(socket.sent).toHaveLength(0);
    act(() => vi.advanceTimersByTime(1));
    expect(result.current.state).toBe("finishing");
    expect(socket.sent.map(({ type }) => type)).toEqual(["input_audio_buffer.append", "input_audio_buffer.commit"]);
    expect(appendedPcm(socket)[0]).toHaveLength(2_048);
    expect(onError).not.toHaveBeenCalled();
    act(() => socket.receive(flushed(64)));
    expect(result.current.state).toBe("idle");
    expect(onError).toHaveBeenCalledExactlyOnceWith(expect.stringContaining("interrupted"));
    expect(mic.track.stop).toHaveBeenCalledOnce();
    expect(mic.track.onmute).toBeNull();
    expect(context.onstatechange).toBeNull();
  });

  it("recovers interrupted input on the next unmuted quiet block and clears the watchdog on Stop", async () => {
    vi.useFakeTimers();
    const { result, socket, onComplete, onError } = await setup();
    act(() => {
      socket.receive(ready);
      audio();
      context.state = "interrupted";
      context.onstatechange?.();
      vi.advanceTimersByTime(1_000);
      context.state = "running";
      context.onstatechange?.();
      audio(0);
      vi.advanceTimersByTime(1_999);
    });
    expect(context.resume).toHaveBeenCalledTimes(2);
    expect(result.current.state).toBe("listening");
    act(() => {
      socket.receive(phrase("Usable words"));
      mic.track.muted = true;
      mic.track.onmute?.();
      result.current.stop();
      socket.receive(flushed(128));
      vi.advanceTimersByTime(10_001);
    });
    expect(onComplete).toHaveBeenCalledExactlyOnceWith("Usable words", "completed");
    expect(onError).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("bounds the audio retained before the service is ready", async () => {
    const { result, socket, onComplete } = await setup();
    act(() => {
      for (let block = 0; block < Math.floor(30 * 16_000 / 1_024); block += 1) audio();
    });
    expect(result.current.state).toBe("listening");
    act(() => audio());
    expect(result.current.state).toBe("idle");
    expect(result.current.error).toContain("did not connect in time");
    expect(socket.sent).toHaveLength(0);
    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(mic.track.stop).toHaveBeenCalledTimes(1);
    expect(onComplete).not.toHaveBeenCalled();
  });

  it("fails before sending the rest of the queue if draining raises socket backpressure", async () => {
    const { result, socket, onError, onComplete } = await setup();
    // 4 blocks = 2 batched chunks (2048 samples each)
    act(() => { audio(); audio(); audio(); audio(); result.current.stop(); });
    const send = socket.send.getMockImplementation()!;
    socket.send.mockImplementationOnce((data) => {
      send(data);
      socket.bufferedAmount = 2 * 1024 * 1024 + 1;
    });
    act(() => socket.receive(ready));
    expect(socket.sent.map(({ type }) => type)).toEqual(["input_audio_buffer.append"]);
    expect(result.current.state).toBe("idle");
    expect(onError).toHaveBeenCalledExactlyOnceWith(expect.stringContaining("too slow"));
    expect(onComplete).not.toHaveBeenCalled();
    expect(socket.close).toHaveBeenCalledTimes(1);
  });

  it("applies the same backpressure limit to live audio", async () => {
    const { result, socket, onError } = await setup();
    act(() => socket.receive(ready));
    socket.bufferedAmount = 2 * 1024 * 1024 + 1;
    act(() => { audio(); audio(); });
    expect(socket.sent).toHaveLength(0);
    expect(result.current.state).toBe("idle");
    expect(onError).toHaveBeenCalledExactlyOnceWith(expect.stringContaining("too slow"));
    expect(mic.track.stop).toHaveBeenCalledTimes(1);
  });

  it.each(["live audio", "queued audio", "commit"] as const)("releases the take if sending %s throws", async (message) => {
    const { result, socket, onError, onComplete } = await setup();
    socket.send.mockImplementationOnce(() => { throw new Error("Send failed."); });
    act(() => {
      if (message === "queued audio") { audio(); audio(); }
      socket.receive(ready);
      if (message === "live audio") { audio(); audio(); }
      if (message === "commit") result.current.stop();
    });
    expect(socket.send).toHaveBeenCalledTimes(1);
    expect(result.current.state).toBe("idle");
    expect(onError).toHaveBeenCalledExactlyOnceWith("Send failed.");
    expect(onComplete).not.toHaveBeenCalled();
    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(mic.track.stop).toHaveBeenCalledTimes(1);
  });

  it("ignores old audio and socket callbacks after cancel and restart", async () => {
    const { result, socket, onText, onError } = await setup();
    const oldAudio = context.processor.onaudioprocess!;
    const oldMessage = socket.onmessage!;
    const oldError = socket.onerror!;
    const oldClose = socket.onclose!;
    act(() => result.current.cancel());
    mic = microphone();
    context = audioContext();
    getUserMedia.mockResolvedValueOnce(mic.stream);
    await act(async () => { await result.current.start(); });
    act(() => {
      oldAudio(audioEvent());
      oldMessage(new MessageEvent("message", { data: JSON.stringify(phrase("Old words", true)) }));
      oldError();
      oldClose();
    });
    expect(result.current.state).toBe("starting");
    expect(result.current.transcript).toBe("");
    expect(onText).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();
    expect(Socket.instances[1]!.sent).toHaveLength(0);
  });

  it("treats segment_failed and transcript.gap as non-fatal and keeps listening", async () => {
    const { result, socket, onComplete, onError } = await setup();
    act(() => {
      socket.receive(ready);
      audio();
      socket.receive(phrase("Earlier words.", true));
    });
    expect(result.current.state).toBe("listening");
    act(() => socket.receive({ type: "service.error", code: "segment_failed", message: "A segment failed." }));
    expect(result.current.state).toBe("listening");
    expect(result.current.error).toBe("A segment failed.");
    expect(result.current.transcript).toBe("Earlier words.");
    expect(onError).not.toHaveBeenCalled();
    expect(onComplete).not.toHaveBeenCalled();

    act(() => socket.receive({ type: "transcript.gap", message: "Brief audio gap." }));
    expect(result.current.state).toBe("listening");
    expect(result.current.error).toBe("Brief audio gap.");
    expect(result.current.transcript).toBe("Earlier words.");

    // A new sentence doesn't repair the earlier lost range.
    act(() => socket.receive({ type: "transcript.piece", id: "s2", start_ms: 1000, text: "Later words.", final: true }));
    expect(result.current.error).toBe("Brief audio gap.");
    expect(result.current.transcript).toBe("Earlier words. Later words.");

    // Cancel also clears any stale transient warning.
    act(() => socket.receive({ type: "transcript.gap", message: "Another gap." }));
    expect(result.current.error).toBe("Another gap.");
    act(() => result.current.cancel());
    expect(result.current.error).toBeNull();
  });

  it("keeps the latest text when the transport receives a malformed message", async () => {
    const { result, socket, onComplete } = await setup();
    const warn = vi.spyOn(log, "warn").mockImplementation(() => undefined);
    act(() => { socket.receive(ready); socket.receive(phrase("Earlier words.", true)); });
    act(() => socket.onmessage?.(new MessageEvent("message", { data: '["Partial transcript"]' })));
    expect(warn).toHaveBeenCalledExactlyOnceWith("transcription", "Received an invalid live transcription frame.");
    expect(result.current.state).toBe("idle");
    expect(result.current.error).toBe("The transcription service returned an invalid response.");
    expect(result.current.transcript).toBe("Earlier words.");
    expect(onComplete).not.toHaveBeenCalled();
  });

  it("preserves manual field edits while streaming newly appended words during finishing", async () => {
    const { result } = renderHook(() => {
      const [value, setValue] = useState("Question:");
      const dictation = useDictatedField(value, setValue);
      return { value, setValue, dictation };
    });
    await act(async () => { await result.current.dictation.start(); });
    const socket = Socket.instances[0]!;
    act(() => { socket.receive(ready); audio(); socket.receive(phrase("hello")); });
    expect(result.current.value).toBe("Question: hello");
    act(() => result.current.setValue("Question: edited"));
    act(() => {
      result.current.dictation.stop();
      socket.receive(phrase("hello there", true));
      socket.receive({ ...phrase("New words.", true), id: "next", start_ms: 32 });
      socket.receive(flushed(64));
    });
    // Manual edit ("Question: edited") stays untouched; frozen draft prefix ("hello") is not re-inserted,
    // while newly spoken suffix words ("there") and the next sentence still append cleanly.
    expect(result.current.value).toBe("Question: edited there New words.");
    expect(result.current.dictation.state).toBe("idle");
  });
});
