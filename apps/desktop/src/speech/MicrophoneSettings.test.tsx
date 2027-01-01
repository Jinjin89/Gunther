// @vitest-environment jsdom
import "../test/setup";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  MIC_DEVICE_STORAGE_KEY,
  buildAudioConstraints,
  enumerateMicrophones,
  readMicrophoneDeviceId,
  writeMicrophoneDeviceId,
} from "../services/microphone";
import { formatCombo } from "../shortcuts/shortcuts";
import { MicrophoneSettings } from "./MicrophoneSettings";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

function device(deviceId: string, label = "", kind: MediaDeviceKind = "audioinput") {
  return { deviceId, label, kind } as MediaDeviceInfo;
}

function input() {
  const tracks = Array.from({ length: 2 }, () => ({
    stop: vi.fn(),
    onended: null as (() => void) | null,
  }));
  return { tracks, stream: { getTracks: () => tracks } as unknown as MediaStream };
}

function graph() {
  const analyser = {
    fftSize: 512,
    getByteTimeDomainData: vi.fn((samples: Uint8Array) => samples.fill(192)),
  };
  const source = { connect: vi.fn(), disconnect: vi.fn() };
  const context = {
    close: vi.fn().mockResolvedValue(undefined),
    createAnalyser: vi.fn(() => analyser),
    createMediaStreamSource: vi.fn(() => source),
    state: "running",
    resume: vi.fn().mockResolvedValue(undefined),
  };
  const construct = vi.fn(function () { return context; });
  vi.stubGlobal("AudioContext", construct);
  const schedule = vi.fn(() => 7);
  const cancel = vi.fn();
  vi.stubGlobal("requestAnimationFrame", schedule);
  vi.stubGlobal("cancelAnimationFrame", cancel);
  return { analyser, context, source, construct, schedule, cancel };
}

const originalDevices = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
const originalPermissions = Object.getOwnPropertyDescriptor(navigator, "permissions");
const media = Object.assign(new EventTarget(), {
  enumerateDevices: vi.fn<MediaDevices["enumerateDevices"]>(),
  getUserMedia: vi.fn<MediaDevices["getUserMedia"]>(),
});
const status = Object.assign(new EventTarget(), { state: "prompt" as PermissionState });
const query = vi.fn();
const notify = vi.fn();

beforeEach(() => {
  localStorage.removeItem(MIC_DEVICE_STORAGE_KEY);
  media.enumerateDevices.mockReset().mockResolvedValue([]);
  media.getUserMedia.mockReset();
  status.state = "prompt";
  query.mockReset().mockResolvedValue(status);
  Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: media });
  Object.defineProperty(navigator, "permissions", { configurable: true, value: { query } });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.removeItem(MIC_DEVICE_STORAGE_KEY);
  if (originalDevices) Object.defineProperty(navigator, "mediaDevices", originalDevices);
  else Reflect.deleteProperty(navigator, "mediaDevices");
  if (originalPermissions) Object.defineProperty(navigator, "permissions", originalPermissions);
  else Reflect.deleteProperty(navigator, "permissions");
});

const panel = () => act(async () => render(<MicrophoneSettings onNotify={notify} />));
const select = () => screen.getByRole("combobox", { name: "Input device" });
const toggle = (name = "Test microphone") => fireEvent.click(screen.getByRole("button", { name }));
const level = () => screen.getByRole<HTMLMeterElement>("meter", { name: "Microphone level" });

describe("microphone input", () => {
  it("lists only inputs without requesting permission and shares a removable preference", async () => {
    media.enumerateDevices.mockResolvedValue([
      device("screen", "Display", "videoinput"), device("desk"), device("usb", "USB microphone"),
      device("speaker", "Speakers", "audiooutput"),
    ]);
    const changed = vi.fn();
    window.addEventListener("gunther:mic-device-changed", changed);
    try {
      const { unmount } = await panel();
      expect(await screen.findByRole("option", { name: "Microphone 1" })).toHaveValue("desk");
      expect(screen.getAllByRole("option")).toHaveLength(3);
      expect(select()).toHaveDisplayValue("System default");
      expect(media.getUserMedia).not.toHaveBeenCalled();
      const recording = { echoCancellation: true, noiseSuppression: true, autoGainControl: true };
      expect(buildAudioConstraints(recording).audio).toBe(recording);
      fireEvent.change(select(), { target: { value: "usb" } });
      expect(localStorage.getItem(MIC_DEVICE_STORAGE_KEY)).toBe("usb");
      expect(buildAudioConstraints(recording)).toEqual({
        audio: { ...recording, deviceId: { ideal: "usb" } },
      });
      expect(recording).not.toHaveProperty("deviceId");
      expect(changed).toHaveBeenCalledTimes(1);
      unmount();
      await panel();
      expect(await screen.findByRole("option", { name: "USB microphone" })).toBeInTheDocument();
      expect(select()).toHaveDisplayValue("USB microphone");
      fireEvent.change(select(), { target: { value: "" } });
      expect(readMicrophoneDeviceId()).toBe("");
      expect(localStorage.getItem(MIC_DEVICE_STORAGE_KEY)).toBeNull();
      expect(changed).toHaveBeenCalledTimes(2);
    } finally {
      window.removeEventListener("gunther:mic-device-changed", changed);
    }
  });

  it("handles refresh, hot-plug and cross-window preference changes in the latest order", async () => {
    const first = deferred<MediaDeviceInfo[]>();
    media.enumerateDevices.mockReturnValueOnce(first.promise)
      .mockResolvedValueOnce([device("usb", "Studio")]);
    writeMicrophoneDeviceId("usb");
    const { unmount } = await panel();
    toggle("Refresh devices");
    await waitFor(() => expect(select()).toHaveDisplayValue("Studio"));
    await act(async () => { first.resolve([device("old", "Outdated")]); });
    expect(select()).toHaveDisplayValue("Studio");
    media.enumerateDevices.mockResolvedValue([device("new", "Headset")]);
    act(() => { media.dispatchEvent(new Event("devicechange")); });
    expect(await screen.findByRole("option", { name: "Headset" })).toBeInTheDocument();
    expect(select()).toHaveDisplayValue("Saved microphone (not listed)");
    expect(readMicrophoneDeviceId()).toBe("usb");
    localStorage.setItem(MIC_DEVICE_STORAGE_KEY, "new");
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: MIC_DEVICE_STORAGE_KEY, newValue: "new" }));
    });
    expect(select()).toHaveDisplayValue("Headset");
    unmount();
    media.dispatchEvent(new Event("devicechange"));
    expect(media.enumerateDevices).toHaveBeenCalledTimes(3);
  });

  it("keeps the default usable when WebKit hides the device and permissions APIs", async () => {
    query.mockRejectedValue(new TypeError("unsupported"));
    media.enumerateDevices.mockRejectedValue(new Error("unavailable"));
    expect(await enumerateMicrophones()).toEqual([]);
    Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: undefined });
    expect(await enumerateMicrophones()).toEqual([]);
    await panel();
    await waitFor(() => expect(query).toHaveBeenCalledWith({ name: "microphone" }));
    expect(screen.getByText("Ask on use")).toBeVisible();
    expect(select()).toHaveDisplayValue("System default");
    toggle();
    expect(await screen.findByRole("alert")).toHaveTextContent(/unavailable/i);
    expect(screen.getByRole("button", { name: "Test microphone" })).toBeEnabled();
  });

  it("keeps the blocked guidance across input changes without the Permissions API", async () => {
    Object.defineProperty(navigator, "permissions", { configurable: true, value: undefined });
    media.enumerateDevices.mockResolvedValue([device("usb", "USB microphone")]);
    const retry = deferred<MediaStream>();
    const { stream, tracks } = input();
    media.getUserMedia.mockRejectedValueOnce(new DOMException("Access denied", "NotAllowedError"))
      .mockReturnValueOnce(retry.promise);
    await panel();
    toggle();
    expect(await screen.findByText("Blocked")).toBeVisible();
    expect(screen.getByText(/System Settings → Privacy & Security → Microphone/)).toBeVisible();

    toggle();
    expect(media.getUserMedia).toHaveBeenCalledTimes(2);
    fireEvent.change(select(), { target: { value: "usb" } });
    expect(select()).toHaveDisplayValue("USB microphone");
    expect(screen.getByRole("button", { name: "Test microphone" })).toBeEnabled();
    expect(screen.getByText("Blocked")).toBeVisible();
    expect(screen.getByText(/System Settings → Privacy & Security → Microphone/)).toBeVisible();

    await act(async () => { retry.resolve(stream); await retry.promise; });
    for (const track of tracks) expect(track.stop).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Blocked")).toBeVisible();
  });

  it("observes permission changes and shows macOS steps after a blocked test", async () => {
    status.state = "denied";
    const { unmount } = await panel();
    expect(await screen.findByText("Blocked")).toBeVisible();
    expect(screen.getByText(/System Settings → Privacy & Security → Microphone/)).toBeVisible();
    act(() => {
      status.state = "granted";
      status.dispatchEvent(new Event("change"));
    });
    expect(screen.getByText("Allowed")).toBeVisible();
    expect(screen.queryByText(/Privacy & Security/)).toBeNull();
    media.getUserMedia.mockRejectedValueOnce(new DOMException("private detail", "NotAllowedError"));
    toggle();
    expect(await screen.findByText("Blocked")).toBeVisible();
    expect(screen.getByText(/Privacy & Security/)).toBeVisible();
    expect(screen.queryByText(/private detail/)).toBeNull();
    unmount();
    expect(notify).not.toHaveBeenCalled();
  });
});

describe("local microphone test", () => {
  it.each(["stop", "unmount", "disconnect", "change input", "permission revoked"])(
    "measures the preferred device and releases the whole graph on %s",
    async (end) => {
      const { stream, tracks } = input();
      const { source, analyser, context, schedule, cancel } = graph();
      media.enumerateDevices.mockResolvedValueOnce([device("studio")])
        .mockResolvedValue([device("studio", "Studio mic")]);
      media.getUserMedia.mockResolvedValue(stream);
      const { unmount } = await panel();
      await screen.findByRole("option", { name: "Microphone 1" });
      fireEvent.change(select(), { target: { value: "studio" } });
      toggle();
      await screen.findByRole("option", { name: "Studio mic" });
      expect(media.getUserMedia).toHaveBeenCalledExactlyOnceWith({
        audio: { echoCancellation: { ideal: false }, deviceId: { ideal: "studio" } },
      });
      expect(screen.getByText("Allowed")).toBeVisible();
      expect(source.connect).toHaveBeenCalledExactlyOnceWith(analyser);
      expect(schedule).toHaveBeenCalledTimes(1);
      expect(level().value).toBe(50);
      if (end === "unmount") unmount();
      else if (end === "disconnect") act(() => tracks[0]!.onended?.());
      else if (end === "change input") fireEvent.change(select(), { target: { value: "" } });
      else if (end === "permission revoked") act(() => {
        status.state = "denied";
        status.dispatchEvent(new Event("change"));
      });
      else toggle("Stop test");
      expect(cancel).toHaveBeenCalledWith(7);
      for (const track of tracks) expect(track.stop).toHaveBeenCalledTimes(1);
      expect(source.disconnect).toHaveBeenCalledTimes(1);
      expect(context.close).toHaveBeenCalledTimes(1);
      if (end !== "unmount") {
        expect(screen.getByRole("status")).toHaveTextContent(end === "permission revoked" ? "Blocked" : "Allowed");
        expect(level().value).toBe(0);
        expect(screen.getByRole("button", { name: "Test microphone" })).toBeEnabled();
      }
    },
  );

  it.each(["stop", "unmount"])("releases a permission grant arriving after %s", async (action) => {
    const request = deferred<MediaStream>();
    const { stream, tracks } = input();
    const { construct } = graph();
    media.getUserMedia.mockReturnValue(request.promise);
    const { unmount } = await panel();
    toggle();
    expect(media.getUserMedia).toHaveBeenCalledExactlyOnceWith({ audio: { echoCancellation: { ideal: false } } });
    if (action === "stop") toggle("Stop test");
    else unmount();
    await act(async () => { request.resolve(stream); await request.promise; });
    for (const track of tracks) expect(track.stop).toHaveBeenCalledTimes(1);
    expect(construct).not.toHaveBeenCalled();
    expect(notify).not.toHaveBeenCalled();
  });

  it("closes an acquired context and stops capture when the audio graph fails", async () => {
    const { context, schedule } = graph();
    const { stream, tracks } = input();
    context.createAnalyser.mockImplementation(() => { throw new Error("raw device ID"); });
    media.getUserMedia.mockResolvedValue(stream);
    await panel();
    toggle();
    const problem = await screen.findByRole("alert");
    expect(problem).toHaveTextContent(/could not test/i);
    expect(problem).not.toHaveTextContent("raw device ID");
    for (const track of tracks) expect(track.stop).toHaveBeenCalledTimes(1);
    expect(context.close).toHaveBeenCalledTimes(1);
    expect(schedule).not.toHaveBeenCalled();
  });

  it("stops during audio resume and ignores a late resolution", async () => {
    const { context, schedule } = graph();
    const { stream, tracks } = input();
    const resuming = deferred<void>();
    context.state = "suspended";
    context.resume.mockReturnValue(resuming.promise);
    media.getUserMedia.mockResolvedValue(stream);
    await panel();
    toggle();
    await waitFor(() => expect(context.resume).toHaveBeenCalledTimes(1));
    toggle("Stop test");
    for (const track of tracks) expect(track.stop).toHaveBeenCalledTimes(1);
    expect(context.close).toHaveBeenCalledTimes(1);
    await act(async () => { resuming.resolve(); await resuming.promise; });
    expect(schedule).not.toHaveBeenCalled();
  });
});

it.each(["MacIntel", "Linux x86_64"])("shows the voice shortcuts for %s", async (platform) => {
  vi.spyOn(navigator, "platform", "get").mockReturnValue(platform);
  await panel();
  expect(screen.getByText("Global voice input")).toBeVisible();
  expect(screen.getByText(/Option\+Space opens/)).toHaveTextContent(/clipboard/);
  expect(screen.getByText("In-app dictation")).toBeVisible();
  expect(screen.getByText(formatCombo("mod+shift+m"))).toBeVisible();
  expect(screen.getByText(/Ask and Search text fields/)).toBeVisible();
  expect(screen.getByText("Transcription")).toBeVisible();
  if (platform === "MacIntel") expect(screen.getByText(formatCombo("alt+space"))).toBeVisible();
  else expect(screen.getByText("macOS only")).toBeVisible();
});
