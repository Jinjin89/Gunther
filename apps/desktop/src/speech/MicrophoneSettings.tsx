import { Keyboard, Mic, RefreshCw, Square } from "lucide-react";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import {
  buildAudioConstraints,
  enumerateMicrophones,
  requestMicrophoneStream,
  stopMediaStream,
  useMicrophoneDevice,
  type MicrophoneOption,
} from "../services/microphone";
import { formatCombo, isMac } from "../shortcuts/shortcuts";

function useMicrophoneList() {
  const [devices, setDevices] = useState<MicrophoneOption[]>([]);
  const generation = useRef(0);
  const refresh = useCallback(async () => {
    // A pre-permission result can arrive after the browser has revealed device names.
    const request = ++generation.current;
    const inputs = await enumerateMicrophones();
    if (request === generation.current) setDevices(inputs);
  }, []);

  useEffect(() => {
    const media = navigator.mediaDevices;
    void refresh();
    media?.addEventListener?.("devicechange", refresh);
    return () => {
      generation.current++;
      media?.removeEventListener?.("devicechange", refresh);
    };
  }, [refresh]);
  return { devices, refresh };
}

const permissionLabel: Record<PermissionState, string> = {
  granted: "Allowed",
  denied: "Blocked",
  prompt: "Ask on use",
};

function useMicrophonePermission() {
  const [permission, setPermission] = useState<PermissionState | null>(null);

  useEffect(() => {
    let disposed = false;
    let status: PermissionStatus | undefined;
    const changed = () => {
      if (!status) return;
      setPermission(status.state);
    };
    async function observe() {
      try {
        const result = await navigator.permissions?.query?.({ name: "microphone" as PermissionName });
        if (disposed || !result) return;
        status = result;
        // A grant or denial during this query is more recent than its snapshot.
        setPermission((current) => current ?? result.state);
        result.addEventListener?.("change", changed);
      } catch {
        // WebKit may allow capture without implementing the microphone query.
      }
    }
    void observe();
    return () => {
      disposed = true;
      status?.removeEventListener?.("change", changed);
    };
  }, []);
  return [permission ?? "prompt", setPermission] as const;
}

function MicrophoneTest({ permission, onPermissionChange, refresh }: {
  permission: PermissionState;
  onPermissionChange: (state: PermissionState) => void;
  refresh: () => Promise<void>;
}) {
  const [testing, setTesting] = useState(false);
  const [problem, setProblem] = useState("");
  const meter = useRef<HTMLMeterElement>(null);

  useEffect(() => {
    if (permission === "denied") setTesting(false);
  }, [permission]);

  useEffect(() => {
    if (!testing) return;
    const request = new AbortController();
    const display = meter.current;
    let stream: MediaStream | undefined;
    let context: AudioContext | undefined;
    let source: MediaStreamAudioSourceNode | undefined;
    let frame: number | undefined;

    function release() {
      if (request.signal.aborted) return;
      request.abort();
      if (frame !== undefined) window.cancelAnimationFrame(frame);
      if (display) display.value = 0;
      if (stream) {
        for (const track of stream.getTracks()) track.onended = null;
        stopMediaStream(stream);
      }
      source?.disconnect();
      if (context && context.state !== "closed") void context.close().catch(() => undefined);
    }

    function failed(reason: unknown) {
      if (request.signal.aborted) return;
      release();
      setTesting(false);
      const name = reason && typeof reason === "object" && "name" in reason ? reason.name : "";
      if (name === "NotAllowedError" || name === "SecurityError") {
        onPermissionChange("denied");
      } else if (name === "NotFoundError") {
        setProblem("Connect a microphone, then refresh devices and try again.");
      } else if (name === "MicrophonePermissionTimeoutError") {
        setProblem("Check for a microphone permission prompt behind this window, then try again.");
      } else {
        setProblem("Could not test the microphone. Check your input device and try again.");
      }
    }

    async function start() {
      if (!navigator.mediaDevices?.getUserMedia) {
        setProblem("Microphone testing is unavailable on this device.");
        setTesting(false);
        return;
      }
      const granted = await requestMicrophoneStream(
        navigator.mediaDevices,
        buildAudioConstraints({ echoCancellation: { ideal: false } }),
        { signal: request.signal },
      );
      if (request.signal.aborted) {
        // The request may have resolved just before its owner was disposed.
        stopMediaStream(granted);
        return;
      }
      stream = granted;
      onPermissionChange("granted");
      void refresh();
      for (const track of granted.getTracks()) {
        track.onended = () => failed(new DOMException("Input disconnected", "NotFoundError"));
      }
      const audio = new AudioContext();
      context = audio;
      const analyser = audio.createAnalyser();
      source = audio.createMediaStreamSource(granted);
      source.connect(analyser); // Local analysis only. No speaker output or transcription.
      if (audio.state === "suspended") await audio.resume();
      if (request.signal.aborted) return;

      const samples = new Uint8Array(analyser.fftSize);
      function measure() {
        if (request.signal.aborted || !display) return;
        try {
          analyser.getByteTimeDomainData(samples);
          // In unsigned PCM, silence is 128 and full-scale peaks are 128 units away.
          let peak = 0;
          for (const sample of samples) peak = Math.max(peak, Math.abs(sample - 128));
          display.value = Math.round(peak * 100 / 128);
          frame = window.requestAnimationFrame(measure);
        } catch (reason) {
          failed(reason);
        }
      }
      measure();
    }
    void start().catch(failed);
    return release;
  }, [testing, refresh, onPermissionChange]);

  return <>
    <div className="setting-row">
      <span>
        <strong>Input level</strong>
        <small>{testing ? "Speak to check the level." : "The test measures audio locally without recording it."}</small>
        <meter ref={meter} className="mic-meter" role="meter" aria-label="Microphone level" min={0} max={100} />
      </span>
      <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => {
        setProblem("");
        setTesting(!testing);
      }}>
        {testing ? <Square size={13} /> : <Mic size={14} />}
        {testing ? "Stop test" : "Test microphone"}
      </button>
    </div>
    {problem && <div className="setting-row is-problem" role="alert"><span><small>{problem}</small></span></div>}
  </>;
}

export function MicrophoneSettings({ onNotify }: { onNotify: (message: string) => void }) {
  const [deviceId, chooseDevice] = useMicrophoneDevice();
  const { devices, refresh } = useMicrophoneList();
  const [permission, setPermission] = useMicrophonePermission();
  const blocked = permission === "denied";
  const inputId = useId();
  const savedDeviceMissing = deviceId && !devices.some((device) => device.deviceId === deviceId);
  const mac = isMac();
  return <>
    <section aria-label="Microphone input">
      <div className="setting-heading">
        <Mic size={16} aria-hidden="true" />
        <span><strong>Microphone input</strong><small>For dictation, global voice input and lecture recordings.</small></span>
      </div>
      <div className="setting-row">
        <span>
          <strong><label htmlFor={inputId}>Input device</label></strong>
          <small>{savedDeviceMissing
            ? "Your preferred input isn’t listed. The system default takes over if it’s unavailable."
            : "New recordings and dictation use this input."}</small>
        </span>
        <select id={inputId} value={deviceId} onChange={(event) => {
          try {
            chooseDevice(event.currentTarget.value);
          } catch {
            onNotify("Could not save your microphone choice. Try again.");
          }
        }}>
          <option value="">System default</option>
          {savedDeviceMissing && <option value={deviceId}>Saved microphone (not listed)</option>}
          {devices.map((device, index) => <option
            key={device.deviceId || index}
            value={device.deviceId}
            disabled={!device.deviceId}
          >{device.label.trim() || `Microphone ${index + 1}`}</option>)}
        </select>
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => void refresh()}>
          <RefreshCw size={13} aria-hidden="true" /> Refresh devices
        </button>
      </div>
      <div className={blocked ? "setting-row is-problem" : "setting-row"}>
        <span>
          <strong>Microphone access</strong>
          {blocked && <small>Allow Gunther to use the microphone in your system settings. On macOS, open System Settings → Privacy &amp; Security → Microphone.</small>}
        </span>
        <small role="status">{permissionLabel[permission]}</small>
      </div>
      <MicrophoneTest
        key={deviceId}
        permission={permission}
        onPermissionChange={setPermission}
        refresh={refresh}
      />
    </section>
    <section aria-label="Voice input shortcuts">
      <div className="setting-heading">
        <Keyboard size={16} aria-hidden="true" />
        <span><strong>Voice input shortcuts</strong></span>
      </div>
      <div className="setting-row">
        <span><strong>Global voice input</strong>
          <small>On macOS, Option+Space opens the floating voice input panel over any app. Stop automatically copies the transcript to your clipboard.</small>
        </span>
        {mac ? <kbd>{formatCombo("alt+space")}</kbd> : <small>macOS only</small>}
      </div>
      <div className="setting-row">
        <span><strong>In-app dictation</strong><small>Dictate directly into the Ask and Search text fields.</small></span>
        <kbd>{formatCombo("mod+shift+m")}</kbd>
      </div>
      <p className="library-folder-note">Choose the dictation model and custom vocabulary in the <strong>Transcription</strong> tab.</p>
    </section>
  </>;
}
