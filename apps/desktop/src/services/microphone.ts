import { useSyncExternalStore } from "react";
import { persistentStorage } from "../persistentStorage";

export const MIC_DEVICE_STORAGE_KEY = "gunther:mic-device-id";
const MIC_DEVICE_CHANGED = "gunther:mic-device-changed";

export function readMicrophoneDeviceId(): string {
  try {
    return persistentStorage.getItem(MIC_DEVICE_STORAGE_KEY) ?? "";
  } catch {
    // An unavailable preferences store must still allow system-default capture.
    return "";
  }
}

export function writeMicrophoneDeviceId(deviceId: string): void {
  if (deviceId) persistentStorage.setItem(MIC_DEVICE_STORAGE_KEY, deviceId);
  else persistentStorage.removeItem(MIC_DEVICE_STORAGE_KEY);
  window.dispatchEvent(new Event(MIC_DEVICE_CHANGED));
}

function subscribe(listener: () => void) {
  const onStorage = (event: StorageEvent) => {
    if (event.key === MIC_DEVICE_STORAGE_KEY || event.key === null) listener();
  };
  window.addEventListener(MIC_DEVICE_CHANGED, listener);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(MIC_DEVICE_CHANGED, listener);
    window.removeEventListener("storage", onStorage);
  };
}

export function useMicrophoneDevice(): [string, (deviceId: string) => void] {
  const id = useSyncExternalStore(subscribe, readMicrophoneDeviceId);
  return [id, writeMicrophoneDeviceId];
}

/** Read at capture time, including in the floating dictation window. An
 * unplugged microphone should never prevent capture on an available input. */
export function buildAudioConstraints(base: MediaTrackConstraints): MediaStreamConstraints {
  const id = readMicrophoneDeviceId();
  return { audio: id ? { ...base, deviceId: { ideal: id } } : base };
}

export type MicrophoneOption = Pick<MediaDeviceInfo, "deviceId" | "label">;

export async function enumerateMicrophones(): Promise<MicrophoneOption[]> {
  try {
    const devices = await navigator.mediaDevices?.enumerateDevices?.();
    return (devices ?? [])
      .filter((device) => device.kind === "audioinput")
      .map(({ deviceId, label }) => ({ deviceId, label }));
  } catch {
    // Some WebKit versions hide the device list until a successful permission prompt.
    return [];
  }
}

export const MICROPHONE_PERMISSION_TIMEOUT_MS = 15_000;

export class MicrophonePermissionTimeoutError extends Error {
  constructor() {
    super("The microphone permission request timed out.");
    this.name = "MicrophonePermissionTimeoutError";
  }
}

export function stopMediaStream(stream: MediaStream) {
  stream.getTracks().forEach((track) => track.stop());
}

/**
 * `getUserMedia` has no portable cancellation primitive. Once Gunther stops
 * waiting, a late permission grant still resolves the browser promise, so the
 * returned tracks must be stopped explicitly instead of leaking a live mic.
 */
export function requestMicrophoneStream(
  mediaDevices: Pick<MediaDevices, "getUserMedia">,
  constraints: MediaStreamConstraints,
  options: { signal?: AbortSignal; timeoutMs?: number } = {},
): Promise<MediaStream> {
  const { signal, timeoutMs = MICROPHONE_PERMISSION_TIMEOUT_MS } = options;
  return new Promise<MediaStream>((resolve, reject) => {
    let finished = false;
    let timeoutId: number | null = null;

    const cleanup = () => {
      if (timeoutId !== null) window.clearTimeout(timeoutId);
      timeoutId = null;
      signal?.removeEventListener("abort", onAbort);
    };
    const rejectOnce = (reason: unknown) => {
      if (finished) return;
      finished = true;
      cleanup();
      reject(reason);
    };
    const onAbort = () => {
      rejectOnce(new DOMException("The microphone request was cancelled.", "AbortError"));
    };

    if (signal?.aborted) {
      onAbort();
      return;
    }
    signal?.addEventListener("abort", onAbort, { once: true });
    timeoutId = window.setTimeout(() => {
      rejectOnce(new MicrophonePermissionTimeoutError());
    }, timeoutMs);

    try {
      void mediaDevices.getUserMedia(constraints).then(
        (stream) => {
          if (finished || signal?.aborted) {
            stopMediaStream(stream);
            return;
          }
          finished = true;
          cleanup();
          resolve(stream);
        },
        (reason: unknown) => rejectOnce(reason),
      );
    } catch (reason) {
      rejectOnce(reason);
    }
  });
}
