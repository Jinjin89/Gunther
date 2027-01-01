// @vitest-environment jsdom
import "../test/setup";
import type { TtsOverview } from "@gunther/contracts";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { readAloud } from "./readAloud";
import { SpeakerButton } from "./SpeakerButton";
import { MODELS_CHANGED_EVENT } from "../models/askModel";
import { TtsSettings } from "./TtsSettings";

const api = vi.hoisted(() => ({
  beginSpeech: vi.fn(),
  speechPart: vi.fn(),
  speechAudio: vi.fn(),
  ttsOverview: vi.fn(),
  saveTtsRoles: vi.fn(),
  addTtsProvider: vi.fn(),
  updateTtsProvider: vi.fn(),
  removeTtsProvider: vi.fn(),
  ttsSample: vi.fn(),
  clearTtsCache: vi.fn(),
  speechScript: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => {
  const { ApiRequestError } = await importOriginal<typeof import("../api")>();
  return { ApiRequestError, knowledgeApi: api };
});
const speaker = vi.hoisted(() => ({ allow: vi.fn() }));
vi.mock("./speakerAccess", () => ({ allowSpeakerSound: speaker.allow, SPEAKER_HINT: "Allow the microphone for the Mac's speakers." }));

const players: FakeAudio[] = [];
class FakeAudio {
  onended: (() => void) | null = null;
  onerror: (() => void) | null = null;
  paused = true;
  constructor(public src: string) { players.push(this); }
  play = vi.fn(async () => { this.paused = false; });
  pause = vi.fn(() => { this.paused = true; });
  addEventListener = vi.fn();
}

const message = { id: "m1", sessionId: "s1" };
const QWEN_OPTIONS = [
  { key: "voice", label: "Voice", default: "longanhuan_v3.6", allowCustom: true, help: "", choices: [{ value: "longanhuan_v3.6", label: "longanhuan_v3.6" }, { value: "Ethan", label: "Ethan" }] },
  ];
const overview = (patch: Partial<TtsOverview> = {}, job: Partial<TtsOverview["roles"][number]> = {}): TtsOverview => ({
  persisted: true,
  autoRead: false,
  problem: null,
  cache: { clips: 2, bytes: 3 * 1024 * 1024 },
  providers: [{
    id: "qwen", name: "Qwen", kind: "qwen", baseUrl: "https://maas.qianwenaiapi.com", keySet: true, keyHint: "1234", keyShared: false, keyOptional: false, readsStructure: false, note: "",
    models: [{ id: "qwen-audio-3.1-tts-flash", ref: "qwen/qwen-audio-3.1-tts-flash", label: "qwen-audio-3.1-tts-flash" }],
    status: { state: "configured", summary: "1 model", check: null },
  }],
  roles: [{ id: "answers", label: "Answers", description: "Speaks an answer.", model: "qwen/qwen-audio-3.1-tts-flash", kind: "qwen", options: { voice: "longanhuan_v3.6" }, autoRead: false, problem: null, ...job }],
  presets: [{ kind: "qwen", name: "Qwen", baseUrl: "https://maas.qianwenaiapi.com", models: ["qwen-audio-3.1-tts-flash"], keyOptional: false, readsStructure: false, note: "", options: QWEN_OPTIONS }],
  ...patch,
});

describe("reading an answer aloud", () => {
  beforeEach(() => {
    Object.values(api).forEach((mock) => mock.mockReset());
    speaker.allow.mockReset().mockResolvedValue("granted");
    players.length = 0;
    readAloud.stop();
    vi.stubGlobal("Audio", FakeAudio);
    URL.createObjectURL = vi.fn(() => "blob:clip");
    URL.revokeObjectURL = vi.fn();
    api.beginSpeech.mockResolvedValue({ clip: { id: "c1" }, jobId: null, parts: 1 });
    api.speechAudio.mockResolvedValue(new Blob(["x"]));
  });

  it("makes the audio once, then pauses, resumes and replays without asking again", async () => {
    const user = userEvent.setup();
    render(<SpeakerButton message={message} />);
    await user.click(screen.getByRole("button", { name: "Read aloud" }));
    expect(await screen.findByRole("button", { name: "Pause" })).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Pause" }));
    expect(players[0]?.pause).toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Resume" }));
    expect(players[0]?.paused).toBe(false);
    act(() => players[0]?.onended?.());
    await user.click(await screen.findByRole("button", { name: "Read aloud" }));
    await screen.findByRole("button", { name: "Pause" });
    expect(api.beginSpeech).toHaveBeenCalledTimes(2);
    expect(api.speechAudio).toHaveBeenCalledTimes(1);
  });

  it("opens into a player whose controls are about the audio: record again, what is spoken, stop", async () => {
    api.speechScript.mockResolvedValue({ script: "Two drugs were compared." });
    const user = userEvent.setup();
    render(<SpeakerButton message={message} />);
    expect(screen.queryByRole("button", { name: "Record again" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Read aloud" }));
    await screen.findByRole("button", { name: "Pause" });
    await user.click(screen.getByRole("button", { name: "What is spoken" }));
    expect(await screen.findByText("Two drugs were compared.")).toBeTruthy();
    expect(api.speechScript).toHaveBeenCalledWith({ clipId: "c1" });
    await user.click(screen.getByRole("button", { name: "Record again" }));
    await waitFor(() => expect(api.beginSpeech).toHaveBeenLastCalledWith("s1", "m1", true));
    await screen.findByRole("button", { name: "Pause" });
    await user.click(screen.getByRole("button", { name: "Stop" }));
    expect(await screen.findByRole("button", { name: "Read aloud" })).toBeTruthy();
  });

  it("plays a long answer part by part, fetching the next while one plays", async () => {
    api.beginSpeech.mockResolvedValue({ clip: null, jobId: "j1", parts: 2 });
    api.speechPart.mockResolvedValue(new Blob(["x"]));
    const user = userEvent.setup();
    render(<SpeakerButton message={message} />);
    await user.click(screen.getByRole("button", { name: "Read aloud" }));
    expect(await screen.findByRole("button", { name: "Pause" })).toBeTruthy();
    expect(players).toHaveLength(1);
    await waitFor(() => expect(api.speechPart).toHaveBeenCalledTimes(2));
    act(() => players[0]?.onended?.());
    await waitFor(() => expect(players).toHaveLength(2));
    act(() => players[1]?.onended?.());
    expect(await screen.findByRole("button", { name: "Read aloud" })).toBeTruthy();
    expect(api.speechPart).toHaveBeenNthCalledWith(1, "j1", 0);
    expect(api.speechPart).toHaveBeenNthCalledWith(2, "j1", 1);
  });

  it("stays stopped when the next part arrives after playback was interrupted", async () => {
    let finishPart!: (part: Blob) => void;
    const latePart = new Promise<Blob>((resolve) => { finishPart = resolve; });
    api.beginSpeech.mockResolvedValue({ clip: null, jobId: "j1", parts: 2 });
    api.speechPart.mockResolvedValueOnce(new Blob(["first"])).mockReturnValueOnce(latePart);
    const user = userEvent.setup();
    render(<SpeakerButton message={message} />);
    await user.click(screen.getByRole("button", { name: "Read aloud" }));
    await screen.findByRole("button", { name: "Pause" });
    act(() => players[0]?.onended?.());
    await waitFor(() => expect(readAloud.state).toMatchObject({ status: "making", part: 1 }));
    await user.click(screen.getByRole("button", { name: "Stop" }));
    await act(async () => { finishPart(new Blob(["late"])); });
    expect(screen.getByRole("button", { name: "Read aloud" })).toBeVisible();
    expect(players).toHaveLength(1);
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(2);
  });

  it("asks for what a Mac's speakers need, and says why they may stay silent when told no", async () => {
    const user = userEvent.setup();
    render(<SpeakerButton message={message} />);
    await user.click(screen.getByRole("button", { name: "Read aloud" }));
    await screen.findByRole("button", { name: "Pause" });
    expect(speaker.allow).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("status")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Stop" }));
    speaker.allow.mockResolvedValue("denied");
    await user.click(await screen.findByRole("button", { name: "Read aloud" }));
    await screen.findByRole("button", { name: "Pause" });
    expect((await screen.findByRole("status")).textContent).toContain("Allow the microphone");
    // Earphones play either way, so the answer is still read.
    expect(players.at(-1)?.play).toHaveBeenCalled();
  });

  it("shows why it failed and lets you retry", async () => {
    const user = userEvent.setup();
    api.beginSpeech.mockRejectedValueOnce(new Error("Qwen did not accept this API key."));
    render(<SpeakerButton message={{ id: "m-fail", sessionId: "s1" }} />);
    await user.click(screen.getByRole("button", { name: "Read aloud" }));
    expect((await screen.findByRole("alert")).textContent).toContain("did not accept");
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("button", { name: "Pause" })).toBeTruthy();
  });

  it("keeps reading while its conversation is open, and stops when another one is opened", async () => {
    await act(async () => { await readAloud.toggle(message); });
    readAloud.focusSession("s1");
    expect(readAloud.state.status).toBe("playing");
    expect(players[0]?.pause).not.toHaveBeenCalled();
    readAloud.focusSession("s2");
    expect(readAloud.state.status).toBeNull();
    expect(players[0]?.pause).toHaveBeenCalled();
  });

  it("reads one answer at a time", async () => {
    await act(async () => { await readAloud.toggle(message); });
    await act(async () => { await readAloud.toggle({ id: "m2", sessionId: "s1" }); });
    expect(players[0]?.pause).toHaveBeenCalled();
    expect(readAloud.state.messageId).toBe("m2");
  });

  it("reads a fresh answer by itself only when asked to and ready", async () => {
    api.ttsOverview.mockResolvedValueOnce(overview({ autoRead: false }));
    await readAloud.auto({ id: "auto-1", sessionId: "s1" });
    expect(api.beginSpeech).not.toHaveBeenCalled();
    api.ttsOverview.mockResolvedValueOnce(overview({ autoRead: true, problem: "Qwen needs an API key." }));
    await readAloud.auto({ id: "auto-1", sessionId: "s1" });
    expect(api.beginSpeech).not.toHaveBeenCalled();
    api.ttsOverview.mockResolvedValueOnce(overview({ autoRead: true }));
    await readAloud.auto({ id: "auto-1", sessionId: "s1" });
    await waitFor(() => expect(api.beginSpeech).toHaveBeenCalledTimes(1));
  });
});

describe("TtsSettings", () => {
  beforeEach(() => {
    Object.values(api).forEach((mock) => mock.mockReset());
    speaker.allow.mockReset().mockResolvedValue("granted");
    api.ttsOverview.mockResolvedValue(overview());
    players.length = 0;
    vi.stubGlobal("Audio", FakeAudio);
    URL.createObjectURL = vi.fn(() => "blob:sample");
    URL.revokeObjectURL = vi.fn();
  });

  it("chooses the voice on the Answers job and hears it", async () => {
    const user = userEvent.setup();
    api.saveTtsRoles.mockResolvedValue(overview({}, { options: { voice: "Ethan" } }));
    api.ttsSample.mockResolvedValue(new Blob(["x"]));
    render(<TtsSettings onNotify={() => undefined} />);
    await user.selectOptions(await screen.findByLabelText("Voice"), "Ethan");
    expect(api.saveTtsRoles).toHaveBeenCalledWith({ answers: { options: { voice: "Ethan" } } });
    await user.click(screen.getByRole("button", { name: "Hear" }));
    const provider = overview().providers[0]!;
    expect(api.ttsSample).toHaveBeenCalledWith({
      providerId: provider.id, model: provider.models[0]!.id, options: { voice: "Ethan" },
    });
  });

  it("releases the replaced sample and the current sample when Settings closes", async () => {
    const user = userEvent.setup();
    const revoke = vi.mocked(URL.revokeObjectURL);
    vi.mocked(URL.createObjectURL).mockReturnValueOnce("blob:first").mockReturnValueOnce("blob:second");
    api.ttsSample.mockResolvedValue(new Blob());
    const { unmount } = render(<TtsSettings onNotify={() => undefined} />);
    const hear = await screen.findByRole("button", { name: "Hear" });
    await user.click(hear);
    await waitFor(() => expect(hear).toBeEnabled());
    const previousEnded = players[0]?.onended;
    await user.click(hear);
    await waitFor(() => expect(players[1]?.play).toHaveBeenCalledOnce());
    expect(players[0]?.pause).toHaveBeenCalledOnce();
    expect(revoke.mock.calls).toEqual([["blob:first"]]);
    previousEnded?.();
    unmount();
    expect(players[1]?.pause).toHaveBeenCalledOnce();
    expect(revoke.mock.calls).toEqual([["blob:first"], ["blob:second"]]);
  });

  it("releases a sample when playback rejects and reports the problem", async () => {
    class FailingAudio extends FakeAudio {
      override play = vi.fn().mockRejectedValue(new Error("Playback refused"));
    }
    vi.stubGlobal("Audio", FailingAudio);
    api.ttsSample.mockResolvedValue(new Blob());
    const notify = vi.fn();
    render(<TtsSettings onNotify={notify} />);
    await userEvent.click(await screen.findByRole("button", { name: "Hear" }));
    await waitFor(() => expect(notify).toHaveBeenCalledWith("Playback refused"));
    expect(URL.revokeObjectURL).toHaveBeenCalledExactlyOnceWith("blob:sample");
  });

  it("releases finished samples and discards a pending sample on unmount", async () => {
    let finish!: (blob: Blob) => void;
    api.ttsSample.mockResolvedValueOnce(new Blob()).mockReturnValueOnce(new Promise<Blob>((resolve) => { finish = resolve; }));
    const user = userEvent.setup();
    const { unmount } = render(<TtsSettings onNotify={() => undefined} />);
    const hear = await screen.findByRole("button", { name: "Hear" });
    await user.click(hear);
    await waitFor(() => expect(players[0]?.play).toHaveBeenCalledOnce());
    players[0]?.onended?.();
    expect(URL.revokeObjectURL).toHaveBeenCalledExactlyOnceWith("blob:sample");
    await user.click(hear);
    expect(api.ttsSample).toHaveBeenCalledTimes(2);
    unmount();
    await act(async () => { finish(new Blob()); });
    expect(URL.createObjectURL).toHaveBeenCalledTimes(1);
  });

  it("turns reading off by choosing Off, and automatic reading on", async () => {
    const user = userEvent.setup();
    api.saveTtsRoles.mockResolvedValue(overview({ autoRead: true }, { autoRead: true }));
    render(<TtsSettings onNotify={() => undefined} />);
    await user.click(await screen.findByRole("switch", { name: "Read new answers automatically" }));
    expect(api.saveTtsRoles).toHaveBeenCalledWith({ answers: { autoRead: true } });
    await user.selectOptions(screen.getByLabelText("Answers"), "");
    expect(api.saveTtsRoles).toHaveBeenLastCalledWith({ answers: { model: null } });
  });

  it("tests a draft voice, stages the key and model together, then adds another provider", async () => {
    const user = userEvent.setup();
    api.ttsSample.mockResolvedValue(new Blob(["x"]));
    api.updateTtsProvider.mockImplementation(async (id: string, patch: { models: { id: string; label: string }[] }) => {
      const next = overview();
      next.providers[0]!.models = patch.models.map((entry) => ({
        ...entry, ref: `${id}/${entry.id}`, label: entry.label || entry.id,
      }));
      return next;
    });
    const two = overview();
    two.providers.push({ ...two.providers[0]!, id: "qwen-1a2b", name: "Qwen 2", keySet: false, keyHint: null, status: { state: "not_configured", summary: "Needs an API key.", check: null } });
    api.addTtsProvider.mockResolvedValue(two);
    render(<TtsSettings onNotify={() => undefined} />);
    await user.click(await screen.findByRole("button", { name: /Qwen\s+1 model/ }));
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Replace" }));
    const replacement = screen.getByPlaceholderText("Paste your key");
    await user.type(replacement, "sk-new-5678");
    await user.tab();
    expect(api.updateTtsProvider).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Test voice qwen-audio-3.1-tts-flash" }));
    expect(api.ttsSample).toHaveBeenCalledWith({
      providerId: "qwen", baseUrl: "https://maas.qianwenaiapi.com", apiKey: "sk-new-5678", model: "qwen-audio-3.1-tts-flash",
    });
    expect(api.updateTtsProvider).not.toHaveBeenCalled();
    await user.type(screen.getByLabelText("Model id to add"), "qwen-audio-3.0-tts-flash{Enter}");
    expect(api.updateTtsProvider).not.toHaveBeenCalled();
    expect(screen.getByText("Unsaved changes")).toBeVisible();
    await user.click(save);
    expect(api.updateTtsProvider).toHaveBeenCalledExactlyOnceWith("qwen", expect.objectContaining({
      apiKey: "sk-new-5678",
      models: [{ id: "qwen-audio-3.1-tts-flash", label: expect.any(String) }, { id: "qwen-audio-3.0-tts-flash", label: "" }],
    }));
    await user.click(screen.getByRole("button", { name: /Add provider/ }));
    await user.click(screen.getByRole("button", { name: "Qwen" }));
    expect(api.addTtsProvider).toHaveBeenCalledWith({ kind: "qwen" });
    expect(await screen.findByText("Qwen 2")).toBeTruthy();
  });

  it("lets Cancel, Undo and Discard restore the last saved voice key without a write", async () => {
    const user = userEvent.setup();
    render(<TtsSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: /^Qwen/ }));
    const key = within(screen.getByText("API key", { selector: "label" }).closest(".service-field")!);
    await user.click(key.getByRole("button", { name: "Replace" }));
    await user.type(key.getByLabelText("API key"), "replacement");
    await user.click(key.getByRole("button", { name: "Cancel" }));
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.click(key.getByRole("button", { name: "Remove" }));
    expect(key.getByText("Removed when you save")).toBeVisible();
    await user.click(key.getByRole("button", { name: "Undo" }));
    expect(key.getByText(/1234/)).toBeVisible();
    await user.click(key.getByRole("button", { name: "Remove" }));
    await user.click(screen.getByRole("button", { name: "Discard" }));
    expect(key.getByText(/1234/)).toBeVisible();
    expect(api.updateTtsProvider).not.toHaveBeenCalled();
  });

  it("shows the shared source, .env and saved check warning, then previews affected jobs", async () => {
    const saved = overview();
    const provider = saved.providers[0]!;
    provider.keySet = false;
    provider.keyShared = true;
    provider.keySource = "environment";
    provider.sharedFrom = { area: "transcription", providerName: "Lectures", providerId: "lectures" };
    provider.status.check = { checkedAt: "2026-01-01T00:00:00Z", ok: true, message: "Connected.", warning: "Some voices are unavailable." };
    api.ttsOverview.mockResolvedValue(saved);
    render(<TtsSettings onNotify={vi.fn()} />);
    const user = userEvent.setup();
    const row = await screen.findByRole("button", { name: /^Qwen/ });
    expect(row).toHaveTextContent("Using Lectures key from Transcription");
    expect(row).toHaveTextContent("from .env");
    expect(row).toHaveTextContent("Connected · warning");
    await user.click(row);
    expect(screen.getByPlaceholderText(/Using Lectures key from Transcription/)).toBeVisible();
    expect(screen.getByText("Some voices are unavailable.")).toBeVisible();
    expect(screen.getByText(/Last checked/)).toBeVisible();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    await user.click(screen.getByRole("button", { name: "Remove" }));
    expect(confirm).toHaveBeenCalledWith(expect.stringMatching(/Answers.*Off/));
    expect(api.removeTtsProvider).not.toHaveBeenCalled();
    confirm.mockRestore();
  });

  it("warns about discarding a voice draft and keeps a rejected save for retry", async () => {
    const user = userEvent.setup();
    api.updateTtsProvider.mockRejectedValueOnce(new Error("Storage unavailable."));
    render(<TtsSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: /^Qwen/ });
    await user.click(row);
    const name = screen.getByLabelText("Name");
    await user.type(name, " suite");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Storage unavailable.");
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    await user.click(row);
    expect(confirm).toHaveBeenCalledWith("Discard unsaved changes to Qwen?");
    expect(name).toHaveValue("Qwen suite");
    confirm.mockReturnValue(true);
    await user.click(row);
    await user.click(row);
    expect(screen.getByLabelText("Name")).toHaveValue("Qwen");
    confirm.mockRestore();
  });

  it("shows speaker help inline and broadcasts sample, job and cache updates", async () => {
    speaker.allow.mockResolvedValue("denied");
    api.ttsSample.mockResolvedValue(new Blob());
    api.saveTtsRoles.mockResolvedValue(overview({ autoRead: true }, { autoRead: true }));
    api.clearTtsCache.mockResolvedValue(overview({ cache: { clips: 0, bytes: 0 } }));
    const changed = vi.fn();
    window.addEventListener(MODELS_CHANGED_EVENT, changed);
    render(<TtsSettings onNotify={vi.fn()} />);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Hear" }));
    expect(await screen.findByText("Allow the microphone for the Mac's speakers.")).toBeVisible();
    expect(players[0]?.play).toHaveBeenCalled();
    await user.click(screen.getByRole("switch"));
    await user.click(screen.getByRole("button", { name: "Delete" }));
    expect(changed).toHaveBeenCalledTimes(3);
    window.removeEventListener(MODELS_CHANGED_EVENT, changed);
  });

  it("clears the saved recordings and says tables are described first", async () => {
    const user = userEvent.setup();
    api.clearTtsCache.mockResolvedValue(overview({ cache: { clips: 0, bytes: 0 } }));
    render(<TtsSettings onNotify={() => undefined} />);
    expect(await screen.findByText(/described in words by your language model/)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Delete" }));
    expect(api.clearTtsCache).toHaveBeenCalled();
    expect(await screen.findByText("None yet.")).toBeTruthy();
  });

  it("confirms a staged sample inline and restores the saved warning on Discard", async () => {
    const saved = overview();
    const provider = saved.providers[0]!;
    provider.status.check = {
      ok: true, message: "Voice connected.", warning: "Some voices need a regional account.",
      checkedAt: "2026-02-01T12:34:56Z",
    };
    api.ttsOverview.mockResolvedValueOnce(saved).mockResolvedValueOnce(overview());
    api.ttsSample.mockResolvedValue(new Blob(["x"]));
    const user = userEvent.setup();
    render(<TtsSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: /^Qwen/ });
    await user.click(row);
    await user.type(screen.getByLabelText("Model id to add"), "new-voice{Enter}");
    await user.click(screen.getByRole("button", { name: "Test voice new-voice" }));
    expect(await screen.findByText("Sample played.")).toBeVisible();
    expect(api.ttsSample).toHaveBeenCalledWith(expect.objectContaining({
      model: "new-voice", models: expect.arrayContaining([expect.objectContaining({ id: "new-voice" })]),
    }));
    await user.click(screen.getByRole("button", { name: "Discard" }));
    expect(screen.getByText(provider.status.check.warning!)).toBeVisible();
    expect(row).toHaveTextContent("Connected · warning");
    expect(api.updateTtsProvider).not.toHaveBeenCalled();
  });

  it("serializes voice and language changes across remounts and ignores a stale cache response", async () => {
    const initial = overview();
    initial.presets[0]!.options = [...initial.presets[0]!.options, {
      key: "locale", label: "Language", default: "auto", allowCustom: false, help: "",
      choices: [{ value: "auto", label: "Automatic" }, { value: "fr", label: "French" }],
    }];
    let finishVoice!: (value: TtsOverview) => void;
    let finishClear!: (value: TtsOverview) => void;
    const voice = { voice: "Ethan" };
    const options = { ...voice, locale: "fr" };
    api.ttsOverview.mockResolvedValueOnce(initial).mockResolvedValue(overview({ presets: initial.presets }, { options }));
    api.saveTtsRoles.mockReturnValueOnce(new Promise((resolve) => { finishVoice = resolve; }))
      .mockResolvedValueOnce(overview({ presets: initial.presets }, { options }));
    api.clearTtsCache.mockReturnValueOnce(new Promise((resolve) => { finishClear = resolve; }));

    const user = userEvent.setup();
    const first = render(<TtsSettings onNotify={vi.fn()} />);
    await user.selectOptions(await screen.findByLabelText("Voice"), voice.voice);
    await user.selectOptions(screen.getByLabelText("Language"), "fr");
    expect(api.saveTtsRoles).toHaveBeenCalledTimes(1);
    first.unmount();
    render(<TtsSettings onNotify={vi.fn()} />);
    expect(api.ttsOverview).toHaveBeenCalledTimes(1);
    await act(async () => finishVoice(overview({}, { options: voice })));
    expect(api.saveTtsRoles).toHaveBeenLastCalledWith({ answers: { options } });
    expect(await screen.findByLabelText("Voice")).toHaveValue(voice.voice);
    await user.click(screen.getByRole("button", { name: "Delete" }));
    await act(async () => finishClear(overview({ cache: { clips: 0, bytes: 0 } })));
    expect(screen.getByLabelText("Voice")).toHaveValue(voice.voice);
    expect(screen.getByLabelText("Language")).toHaveValue("fr");
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
  });

  it("keeps a newer voice choice when a provider write returns an older overview", async () => {
    const user = userEvent.setup();
    let finish!: (value: TtsOverview) => void;
    api.updateTtsProvider.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const options = { voice: "Ethan" };
    api.saveTtsRoles.mockResolvedValue(overview({}, { options }));
    render(<TtsSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: /^Qwen/ }));
    await user.type(screen.getByLabelText("Name"), " reader");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.selectOptions(screen.getByLabelText("Voice"), options.voice);
    await act(async () => finish(overview()));
    expect(screen.getByLabelText("Voice")).toHaveValue(options.voice);
  });

  it("previews the displayed voice while its job save is pending", async () => {
    const initial = overview();
    const previous = initial.providers[0]!;
    const voice = { id: "second", ref: "other/second", label: "Second" };
    const other = { ...previous, id: "other", name: "Other account", models: [voice] };
    initial.providers.push(other);
    api.ttsOverview.mockResolvedValue(initial);
    api.ttsSample.mockResolvedValue(new Blob(["audio"]));
    let finish!: (next: TtsOverview) => void;
    api.saveTtsRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const user = userEvent.setup();
    render(<TtsSettings onNotify={vi.fn()} />);
    await user.selectOptions(await screen.findByLabelText("Answers"), voice.ref);
    await user.click(screen.getByRole("button", { name: "Hear" }));
    expect(api.ttsSample).toHaveBeenCalledExactlyOnceWith({
      providerId: other.id, model: voice.id, options: initial.roles[0]!.options,
    });
    await act(async () => finish(overview({ providers: initial.providers }, { model: voice.ref })));
  });

  it.each(["resolves", "rejects"])("clears a superseded provider preview that %s after Hear fails", async (outcome) => {
    const provider = overview().providers[0]!;
    const model = provider.models[0]!;
    let finish!: () => void;
    api.ttsSample.mockReturnValueOnce(new Promise((resolve, reject) => {
      finish = () => {
        if (outcome === "rejects") reject(new Error("Earlier preview failed."));
        else resolve(new Blob(["stale"]));
      };
    })).mockRejectedValueOnce(new Error("Hear failed."));
    const notify = vi.fn();
    const user = userEvent.setup();
    render(<TtsSettings onNotify={notify} />);
    await user.click(await screen.findByText(provider.name, { selector: "strong" }));
    const test = screen.getByRole("button", { name: `Test voice ${model.id}` });
    await user.click(test);
    await user.click(screen.getByRole("button", { name: "Hear" }));
    expect(notify).toHaveBeenCalledWith("Hear failed.");
    await act(async () => finish());
    expect(test).toBeEnabled();
    expect(screen.queryByText("Sample played.")).toBeNull();
    expect(screen.queryByText("Earlier preview failed.")).toBeNull();
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });

  it.each([true, false])("follows the server's first voice default when enabled is %s", async (enabled) => {
    const empty = overview({ providers: [] }, { model: null, kind: null });
    const next = enabled ? overview() : overview({}, { model: null, kind: null });
    api.ttsOverview.mockResolvedValue(empty);
    api.addTtsProvider.mockResolvedValue(next);
    const user = userEvent.setup();
    render(<TtsSettings onNotify={vi.fn()} />);
    const answers = await screen.findByLabelText("Answers");
    expect(answers).toHaveValue("");
    await user.click(screen.getByRole("button", { name: /Add provider/ }));
    await user.click(screen.getByRole("button", { name: empty.presets[0]!.name }));
    expect(answers).toHaveValue(next.roles[0]!.model ?? "");
    expect(screen.queryByRole("button", { name: "Hear" }) !== null).toBe(enabled);
  });

  it("keeps Answers Off when a provider rename returns the earlier assignment", async () => {
    const user = userEvent.setup();
    const provider = overview().providers[0]!;
    const rename = overview({ providers: [{ ...provider, name: "Renamed voice" }] });
    let finish!: (next: TtsOverview) => void;
    api.updateTtsProvider.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    api.saveTtsRoles.mockResolvedValueOnce(overview({ providers: rename.providers }, { model: null, kind: null }));
    const notify = vi.fn();
    render(<TtsSettings onNotify={notify} />);
    await user.click(await screen.findByText(provider.name, { selector: "strong" }));
    await user.type(screen.getByLabelText("Name"), " reader");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateTtsProvider).toHaveBeenCalledOnce();

    await user.selectOptions(screen.getByLabelText("Answers"), "");
    expect(api.saveTtsRoles).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Answers")).toHaveValue("");
    await act(async () => finish(rename));
    expect(api.saveTtsRoles).toHaveBeenCalledWith({ answers: { model: null } });
    expect(notify).toHaveBeenCalledWith("Answers saved.");
    expect(screen.getByLabelText("Name")).toHaveValue("Renamed voice");
    expect(screen.getByLabelText("Answers")).toHaveValue("");
    expect(screen.queryByRole("button", { name: "Hear" })).toBeNull();
  });

  it("commits Answers Off before submitting a later provider rename", async () => {
    const user = userEvent.setup();
    const provider = overview().providers[0]!;
    const off = overview({}, { model: null, kind: null });
    const renamed = overview({ providers: [{ ...provider, name: "Renamed voice" }] }, { model: null, kind: null });
    let finishOff!: (reply: TtsOverview) => void;
    let finishRename!: (reply: TtsOverview) => void;
    api.saveTtsRoles.mockReturnValueOnce(new Promise((resolve) => { finishOff = resolve; }));
    api.updateTtsProvider.mockReturnValueOnce(new Promise((resolve) => { finishRename = resolve; }));
    render(<TtsSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(provider.name, { selector: "strong" }));
    const answers = screen.getByLabelText("Answers");
    await user.selectOptions(answers, "");
    expect(api.saveTtsRoles).toHaveBeenCalledWith({ answers: { model: null } });
    const name = screen.getByLabelText("Name");
    await user.clear(name);
    await user.type(name, "Renamed voice");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateTtsProvider).not.toHaveBeenCalled();
    expect(answers).toHaveValue("");
    await act(async () => finishOff(off));
    expect(api.updateTtsProvider).toHaveBeenCalledOnce();
    expect(answers).toHaveValue("");
    await act(async () => finishRename(renamed));
    expect(name).toHaveValue("Renamed voice");
    expect(answers).toHaveValue("");
    expect(screen.queryByRole("button", { name: "Hear" })).toBeNull();
  });

  const sampleOverview = (ok: boolean) => {
    const checked = overview();
    const provider = checked.providers[0]!;
    const check = {
      ok, message: ok ? "Connected." : "Voice unavailable.", warning: null, checkedAt: "2026-01-01T00:00:00Z",
    };
    provider.status = { state: ok ? "configured" : "error", summary: check.message, check };
    return checked;
  };

  it("applies a failed sample after a job save replaces the provider object", async () => {
    const user = userEvent.setup();
    const initial = sampleOverview(true);
    const provider = initial.providers[0]!;
    const checked = sampleOverview(false);
    const changed = structuredClone(initial);
    changed.roles[0]!.autoRead = true;
    api.ttsOverview.mockResolvedValueOnce(initial).mockResolvedValueOnce(checked);
    api.saveTtsRoles.mockResolvedValueOnce(changed);
    let fail!: (reason: Error) => void;
    api.ttsSample.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
    render(<TtsSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: new RegExp(`^${provider.name}`) });
    expect(row).toHaveTextContent("Connected");
    await user.click(screen.getByRole("button", { name: "Hear" }));
    const toggle = screen.getByRole("switch");
    await user.click(toggle);
    expect(api.saveTtsRoles).toHaveBeenCalledOnce();
    await act(async () => fail(new Error("Sample unavailable.")));
    await waitFor(() => expect(row).toHaveTextContent("Needs attention"));
    expect(toggle).toBeChecked();
  });

  it.each(["name", "address", "key"])("merges an overlapping sample when saving a voice provider's %s", async (field) => {
    const user = userEvent.setup();
    const initial = overview();
    const provider = initial.providers[0]!;
    const reply = overview();
    const saved = reply.providers[0]!;
    saved.name += " team";
    const tested = sampleOverview(false);
    api.ttsOverview.mockResolvedValueOnce(initial).mockResolvedValueOnce(tested);
    api.ttsSample.mockRejectedValueOnce(new Error("Sample unavailable."));
    let finish!: (next: TtsOverview) => void;
    api.updateTtsProvider.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    render(<TtsSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: new RegExp(`^${provider.name}`) });
    await user.click(row);
    await user.type(screen.getByLabelText("Name"), " team");
    if (field === "address") {
      saved.baseUrl += "/v2";
      await user.type(screen.getByLabelText("Address"), "/v2");
    } else if (field === "key") {
      saved.keyHint = "5678";
      await user.click(screen.getByRole("button", { name: "Replace" }));
      await user.type(screen.getByLabelText("API key"), "replacement");
    }
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateTtsProvider).toHaveBeenCalledOnce();
    await user.click(screen.getByRole("button", { name: "Hear" }));
    await waitFor(() => expect(row).toHaveTextContent("Needs attention"));
    await act(async () => finish(reply));
    expect(row).toHaveTextContent(saved.name);
    expect(row).toHaveTextContent(field === "name" ? "Needs attention" : "Set up");
  });

  it.each(["before", "during"])("keeps a failed voice check that finishes %s cache deletion", async (order) => {
    const user = userEvent.setup();
    const checked = sampleOverview(false);
    const provider = checked.providers[0]!;
    const check = provider.status.check!;
    api.ttsOverview.mockResolvedValueOnce(overview()).mockResolvedValueOnce(checked);
    api.ttsSample.mockRejectedValueOnce(new Error(check.message));
    let finish!: (reply: TtsOverview) => void;
    api.clearTtsCache.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    render(<TtsSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: new RegExp(`^${provider.name}`) });
    const clear = screen.getByRole("button", { name: "Delete" });
    if (order === "during") await user.click(clear);
    await user.click(screen.getByRole("button", { name: "Hear" }));
    await waitFor(() => expect(row).toHaveTextContent("Needs attention"));
    if (order === "before") await user.click(clear);
    expect(api.clearTtsCache).toHaveBeenCalledOnce();
    await act(async () => finish(overview({ cache: { clips: 0, bytes: 0 } })));
    expect(screen.getByText("None yet.")).toBeVisible();
    expect(clear).toBeDisabled();
    expect(row).toHaveTextContent("Needs attention");
  });

  it("pauses voice changes until Retry verifies a lost Off reply", async () => {
    const user = userEvent.setup();
    const off = overview({}, { model: null, kind: null });
    api.ttsOverview.mockResolvedValueOnce(overview()).mockRejectedValueOnce(new Error("Offline"))
      .mockResolvedValueOnce(off);
    api.saveTtsRoles.mockRejectedValueOnce(new TypeError("Reply lost."));
    render(<TtsSettings onNotify={vi.fn()} />);
    const answers = await screen.findByLabelText("Answers");
    await user.selectOptions(answers, "");
    expect(answers).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(answers).toBeEnabled();
    expect(answers).toHaveValue("");
    expect(api.saveTtsRoles).toHaveBeenCalledOnce();
    expect(api.ttsOverview).toHaveBeenCalledTimes(3);
  });
});
