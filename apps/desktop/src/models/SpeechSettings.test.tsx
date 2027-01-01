// @vitest-environment jsdom
import "../test/setup";
import type { SpeechOverview } from "@gunther/contracts";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { registerSettingsDirtyGuard, confirmDiscardSettingsDrafts, MODELS_CHANGED_EVENT } from "./askModel";
import { ApiRequestError } from "../api";
import { SpeechSettings } from "./SpeechSettings";

const api = vi.hoisted(() => ({
  speechOverview: vi.fn(),
  saveSpeechRoles: vi.fn(),
  addSpeechProvider: vi.fn(),
  updateSpeechProvider: vi.fn(),
  removeSpeechProvider: vi.fn(),
  testSpeechProvider: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => {
  const { ApiRequestError } = await importOriginal<typeof import("../api")>();
  return { ApiRequestError, knowledgeApi: api };
});

const overview = (patch: Partial<SpeechOverview> = {}): SpeechOverview => ({
  persisted: true,
  fromEnvironment: false,
  providers: [
    { id: "sensevoice", name: "SenseVoice", kind: "sensevoice", baseUrl: "http://127.0.0.1:8765", keySet: false, keyHint: null, keySource: "saved", keyShared: false, keyOptional: true, note: "", allowsCustomModels: true, acceptsApiKey: false, models: [{ id: "sensevoice-small", ref: "sensevoice/sensevoice-small", label: "sensevoice-small", supportsLive: false, supportsUpload: true, supportsRecheck: false, acceptsHints: false, acceptsLanguage: false, hintMode: "none" }], status: { state: "configured", summary: "1 model", check: null } },
    { id: "qwen", name: "Qwen", kind: "qwen", baseUrl: "https://maas.qianwenaiapi.com", keySet: true, keyHint: "1234", keySource: "saved", keyShared: false, keyOptional: false, note: "", allowsCustomModels: true, acceptsApiKey: true, models: [{ id: "qwen-audio-3.1-asr-flash", ref: "qwen/qwen-audio-3.1-asr-flash", label: "qwen-audio-3.1-asr-flash", supportsLive: true, supportsUpload: true, supportsRecheck: true, acceptsHints: true, acceptsLanguage: true, hintMode: "context" }], status: { state: "configured", summary: "1 model", check: null } },
  ],
  roles: [
    { id: "recording", label: "Recording", description: "Writes the words while you record.", model: "sensevoice/sensevoice-small", stream: true, language: "", problem: null },
    { id: "dictation", label: "Dictation & voice input", description: "Writes the words when you speak into Ask.", model: "sensevoice/sensevoice-small", stream: false, language: "", problem: null },
  ],
  presets: [{ kind: "openai", name: "OpenAI", baseUrl: "https://api.openai.com/v1", models: ["whisper-1"], keyOptional: false, note: "" }],
  ...patch,
});

describe("SpeechSettings", () => {
  afterEach(() => { vi.restoreAllMocks(); });

  beforeEach(() => {
    vi.spyOn(window, "confirm").mockReturnValue(true);
    Object.values(api).forEach((mock) => mock.mockReset());
    api.speechOverview.mockResolvedValue(overview());
    // The service answers a save with the provider as saved (an empty label becomes the id).
    api.updateSpeechProvider.mockImplementation(async (_id: string, body: { baseUrl: string; models: { id: string; label: string }[] }) => {
      const next = overview();
      next.providers[1] = { ...next.providers[1]!, baseUrl: body.baseUrl, models: body.models.map((model) => ({ id: model.id, ref: `qwen/${model.id}`, label: model.label || model.id })) };
      return next;
    });
  });

  it("shows each job with its model and no live switch", async () => {
    render(<SpeechSettings onNotify={() => undefined} />);
    const jobs = await screen.findByRole("group", { name: "Used for" });
    expect(within(jobs).queryAllByRole("switch")).toEqual([]);
    expect(screen.getByText("Qwen")).toBeTruthy();
  });

  it("turns checking each minute again off from the Recording job, keeping its model", async () => {
    const withSwitch = overview();
    withSwitch.roles[0]!.checkAgain = true;
    withSwitch.roles[0]!.model = "qwen/qwen-audio-3.1-asr-flash";
    api.speechOverview.mockResolvedValue(withSwitch);
    api.saveSpeechRoles.mockResolvedValue(withSwitch);
    render(<SpeechSettings onNotify={() => undefined} />);
    expect(await screen.findByText("Sends the audio a second time for better text.")).toBeTruthy();
    const toggle = screen.getByRole("switch", { name: "Re-check each minute after recording" });
    expect(toggle).toBeChecked();
    await userEvent.click(toggle);
    expect(api.saveSpeechRoles).toHaveBeenCalledWith({ recording: { model: "qwen/qwen-audio-3.1-asr-flash", stream: true, language: "", check_again: false } });
  });

  it("shows the minute check as off and disabled for SenseVoice, with the reason", async () => {
    const withSwitch = overview();
    withSwitch.roles[0]!.checkAgain = true;
    api.speechOverview.mockResolvedValue(withSwitch);
    render(<SpeechSettings onNotify={() => undefined} />);
    expect(await screen.findByText(/Re-checking needs a model that accepts hints/)).toBeTruthy();
    const toggle = screen.getByRole("switch", { name: "Re-check each minute after recording" });
    expect(toggle).not.toBeChecked();
    expect(toggle).toBeDisabled();
  });

  it("shows a shared key as ready and applies each model's own speech controls", async () => {
    const saved = overview();
    const qwen = saved.providers[1]!;
    qwen.keySet = false;
    qwen.keyShared = true;
    qwen.models = [
      { id: "live", ref: "qwen/live", label: "Live", acceptsHints: true, acceptsLanguage: true, supportsUpload: false, supportsRecheck: false },
      { id: "paired", ref: "qwen/paired", label: "Paired", acceptsHints: true, acceptsLanguage: false, supportsUpload: true, supportsRecheck: true },
    ];
    saved.roles[0] = { ...saved.roles[0]!, model: "qwen/live", checkAgain: true };
    saved.roles[1] = { ...saved.roles[1]!, model: "qwen/paired" };
    api.speechOverview.mockResolvedValue(saved);
    api.saveSpeechRoles.mockResolvedValue({
      ...saved, roles: [{ ...saved.roles[0]!, model: "qwen/paired" }, saved.roles[1]!],
    });
    render(<SpeechSettings onNotify={vi.fn()} />);
    const recording = await screen.findByLabelText("Recording", { selector: "select" });
    expect(within(recording).getByRole("option", { name: /^Live/ })).toBeInTheDocument();
    expect(screen.queryByText(/needs a key/)).not.toBeInTheDocument();
    expect(screen.getByLabelText("Recording language")).toBeEnabled();
    expect(screen.getByLabelText("Dictation & voice input language")).toBeDisabled();
    const toggle = screen.getByRole("switch");
    expect(toggle).toBeDisabled();
    expect(toggle).not.toBeChecked();
    await userEvent.selectOptions(recording, "qwen/paired");
    expect(toggle).toBeEnabled();
    expect(toggle).toBeChecked();
    expect(screen.getByLabelText("Recording language")).toBeDisabled();
  });

  it("requires a model before enabling the language and minute controls", async () => {
    const jobs = overview();
    jobs.roles[0] = { ...jobs.roles[0]!, model: null, checkAgain: true };
    jobs.roles[1]!.model = "missing/recogniser";
    api.speechOverview.mockResolvedValue(jobs);
    render(<SpeechSettings onNotify={vi.fn()} />);
    expect(await screen.findByLabelText("Recording language")).toBeDisabled();
    expect(screen.getByLabelText("Dictation & voice input language")).toBeDisabled();
    expect(screen.getByRole("switch")).toBeDisabled();
    expect(screen.getByRole("switch")).not.toBeChecked();
    expect(screen.getAllByRole("option", { name: "Choose a model" })).toHaveLength(2);
    expect(api.saveSpeechRoles).not.toHaveBeenCalled();
  });

  it.each(["vocabulary", "provider test"])("keeps the new job selection after a late %s reply", async (source) => {
    const old = overview();
    const cloud = old.providers[1]!.models[0]!.ref;
    const switched = overview({ vocabulary: source === "vocabulary" ? ["FastAPI"] : [] });
    switched.roles[0]!.model = cloud;
    let finish!: (response: SpeechOverview) => void;
    const delayed = new Promise<SpeechOverview>((resolve) => { finish = resolve; });
    api.saveSpeechRoles.mockResolvedValue(switched);
    render(<SpeechSettings onNotify={vi.fn()} />);
    const select = await screen.findByLabelText("Recording", { selector: "select" });
    if (source === "vocabulary") {
      api.saveSpeechRoles.mockReturnValueOnce(delayed);
      await userEvent.type(screen.getByLabelText("Custom terms"), "FastAPI");
      await userEvent.click(screen.getByRole("button", { name: "Save terms" }));
      expect(api.saveSpeechRoles).toHaveBeenCalledWith({}, ["FastAPI"]);
    } else {
      api.testSpeechProvider.mockReturnValueOnce(delayed.then((next) => ({
        ok: true, message: "Service answered.", warning: null, overview: next,
      })));
      await userEvent.click(screen.getByRole("button", { name: /^Qwen/ }));
      await userEvent.click(screen.getByRole("button", { name: "Test connection" }));
      expect(api.testSpeechProvider).toHaveBeenCalledTimes(1);
    }
    await userEvent.selectOptions(select, cloud);
    expect(select).toHaveValue(cloud);
    if (source === "vocabulary") expect(api.saveSpeechRoles).toHaveBeenCalledTimes(1);
    await act(async () => { finish({ ...old, vocabulary: ["FastAPI"] }); });
    if (source === "vocabulary") expect(api.saveSpeechRoles).toHaveBeenCalledTimes(2);
    expect(select).toHaveValue(cloud);
    if (source === "vocabulary") expect(screen.getByLabelText("Custom terms")).toHaveValue("FastAPI");
    else expect(screen.getByLabelText("Custom terms")).toHaveValue("");
  });

  it("keeps a newly added GLM provider and its Recording assignment after a delayed connection test", async () => {
    const initial = overview();
    const preset: SpeechOverview["presets"][number] = {
      kind: "glm", name: "GLM", baseUrl: "https://asr.example/v1",
      models: ["glm-asr-2512"], keyOptional: false, note: "",
    };
    initial.presets.push(preset);
    api.speechOverview.mockResolvedValue(initial);
    const added = overview({ presets: initial.presets });
    const ref = `glm/${preset.models[0]}`;
    added.providers.push({
      ...added.providers[1]!, ...preset, id: "glm",
      models: [{ id: preset.models[0]!, ref, label: "GLM ASR" }],
    });
    api.addSpeechProvider.mockResolvedValue(added);
    const saved = { ...added, roles: [{ ...added.roles[0]!, model: ref }, added.roles[1]!] };
    api.saveSpeechRoles.mockResolvedValue(saved);

    let finish!: (reply: SpeechOverview) => void;
    const delayed = new Promise<SpeechOverview>((resolve) => { finish = resolve; });
    api.testSpeechProvider.mockReturnValueOnce(delayed.then((snapshot) => ({
      ok: true, message: "Service answered.", warning: null, overview: snapshot,
    })));
    const notify = vi.fn();
    render(<SpeechSettings onNotify={notify} />);
    await userEvent.click(await screen.findByRole("button", { name: /^Qwen/ }));
    await userEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(api.testSpeechProvider).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: /^Add provider/ }));
    await userEvent.click(screen.getByRole("button", { name: "GLM" }));
    const recording = screen.getByLabelText("Recording", { selector: "select" });
    await userEvent.selectOptions(recording, ref);
    expect(notify).toHaveBeenCalledWith("Recording saved.");
    expect(recording).toHaveValue(ref);

    const stale = overview({ vocabulary: ["Older terms"] });
    const check = { ok: true, message: "Service answered.", warning: null, checkedAt: "2026-01-01T00:00:00Z" };
    stale.providers[1]!.status = { state: "configured", summary: "1 model", check };
    stale.providers[0]!.status = { state: "error", summary: "Old problem", check: null };
    await act(async () => { finish(stale); });

    expect(screen.getByRole("button", { name: /^Qwen.*Connected/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^GLM/ })).toBeInTheDocument();
    expect(within(recording).getByRole("option", { name: /^GLM ASR/ })).toBeInTheDocument();
    expect(recording).toHaveValue(ref);
    expect(screen.queryByText("Old problem")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Custom terms")).toHaveValue("");
  });

  it("ignores a check for the old address after closing and reopening the editor", async () => {
    const stale = overview();
    stale.providers[1]!.status = {
      state: "configured", summary: "1 model",
      check: { ok: true, message: "Old connection.", warning: null, checkedAt: "2026-01-01T00:00:00Z" },
    };
    let finish!: () => void;
    api.testSpeechProvider.mockReturnValueOnce(new Promise((resolve) => {
      finish = () => resolve({ ok: true, message: "Old connection.", warning: null, overview: stale });
    }));
    render(<SpeechSettings onNotify={vi.fn()} />);
    const provider = await screen.findByRole("button", { name: /^Qwen/ });
    await userEvent.click(provider);
    await userEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await userEvent.click(provider);
    await userEvent.click(provider);
    const address = screen.getByLabelText("Address");
    await userEvent.clear(address);
    await userEvent.type(address, "https://new-asr.example");
    expect(api.updateSpeechProvider).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    await act(async () => { finish(); });
    expect(within(provider).queryByText("Connected")).not.toBeInTheDocument();
    await userEvent.click(provider);
    await userEvent.click(provider);
    expect(screen.getByLabelText("Address")).toHaveValue("https://new-asr.example");
  });

  it.each(["succeeds", "fails"])("preserves a new language draft when the preceding save %s", async (result) => {
    const first = overview();
    const job = first.roles[0]!;
    job.model = first.providers[1]!.models[0]!.ref;
    api.speechOverview.mockResolvedValue(first);
    const saved = (language: string) => ({
      ...first, roles: [{ ...job, language }, first.roles[1]!],
    });
    let finish!: (reply: SpeechOverview) => void;
    let fail!: (reason: Error) => void;
    api.saveSpeechRoles.mockReturnValueOnce(new Promise((resolve, reject) => {
      finish = resolve;
      fail = reject;
    })).mockResolvedValueOnce(saved("de"));
    render(<SpeechSettings onNotify={vi.fn()} />);
    const field = await screen.findByLabelText("Recording language");
    await userEvent.type(field, "fr{Enter}");
    expect(api.saveSpeechRoles).toHaveBeenCalledWith({
      recording: { model: job.model, stream: true, language: "fr" },
    });
    await userEvent.clear(field);
    await userEvent.type(field, "de");
    await act(async () => {
      if (result === "fails") fail(new Error("Language save failed."));
      else finish(saved("fr"));
    });
    expect(field).toHaveValue("de");
    expect(api.saveSpeechRoles).toHaveBeenCalledTimes(1);
    await userEvent.tab();
    expect(api.saveSpeechRoles).toHaveBeenCalledTimes(2);
    expect(api.saveSpeechRoles).toHaveBeenLastCalledWith({
      recording: { model: job.model, stream: true, language: "de" },
    });
    expect(field).toHaveValue("de");
  });

  it.each(["succeeds", "fails"])("keeps the saved language when the queued model switch %s", async (result) => {
    const first = overview();
    const job = first.roles[0]!;
    job.model = first.providers[1]!.models[0]!.ref;
    job.checkAgain = true;
    const nextRef = "qwen/second";
    first.providers[1]!.models.push({ id: "second", ref: nextRef, label: "Second", acceptsLanguage: true });
    api.speechOverview.mockResolvedValue(first);
    let finishBlur!: (result: SpeechOverview) => void;
    let finishSwitch!: (result: SpeechOverview) => void;
    let failSwitch!: (reason: Error) => void;
    api.saveSpeechRoles
      .mockReturnValueOnce(new Promise((resolve) => { finishBlur = resolve; }))
      .mockReturnValueOnce(new Promise((resolve, reject) => {
        finishSwitch = resolve;
        failSwitch = reject;
      }));
    const notify = vi.fn();
    render(<SpeechSettings onNotify={notify} />);
    const field = await screen.findByLabelText("Recording language");
    const model = screen.getByLabelText("Recording", { selector: "select" });
    await userEvent.type(field, "fr");
    await userEvent.selectOptions(model, nextRef);
    expect(api.saveSpeechRoles).toHaveBeenCalledTimes(1);
    expect(api.saveSpeechRoles).toHaveBeenCalledWith({
      recording: { model: job.model, stream: true, language: "fr", check_again: true },
    });

    const earlier = { ...first, roles: [{ ...job, language: "fr" }, first.roles[1]!] };
    await act(async () => { finishBlur(earlier); });
    api.speechOverview.mockResolvedValue(earlier);
    expect(api.saveSpeechRoles).toHaveBeenCalledTimes(2);
    expect(api.saveSpeechRoles).toHaveBeenLastCalledWith({
      recording: { model: nextRef, stream: true, language: "fr", check_again: true },
    });
    expect(model).toHaveValue(nextRef);
    expect(field).toHaveValue("fr");
    expect(notify).not.toHaveBeenCalled();
    await act(async () => {
      if (result === "fails") failSwitch(new Error("Could not switch models."));
      else finishSwitch({
        ...first, roles: [{ ...job, model: nextRef, language: "fr" }, first.roles[1]!],
      });
    });
    expect(model).toHaveValue(result === "fails" ? job.model : nextRef);
    expect(field).toHaveValue("fr");
    expect(notify).toHaveBeenCalledTimes(1);
    if (result === "fails") expect(notify).toHaveBeenCalledWith("Could not switch models.");
  });

  it("keeps a fixed ASR model id and lets the user rename it", async () => {
    const saved = overview();
    const provider = saved.providers[1]!;
    Object.assign(provider, {
      id: "deepseek", name: "DeepSeek", kind: "deepseek", allowsCustomModels: false, acceptsApiKey: true,
      baseUrl: "https://api.deepseek.com",
      models: [{ id: "deepseek-asr", ref: "deepseek/deepseek-asr", label: "DeepSeek ASR" }],
    });
    api.speechOverview.mockResolvedValue(saved);
    api.updateSpeechProvider.mockResolvedValue(saved);
    render(<SpeechSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^DeepSeek/ }));
    expect(screen.getByText("API key")).toBeInTheDocument();
    expect(screen.queryByLabelText("Model id to add")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove deepseek-asr" })).not.toBeInTheDocument();
    const label = screen.getByLabelText("Name for deepseek-asr");
    await userEvent.clear(label);
    await userEvent.type(label, "Lectures");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateSpeechProvider).toHaveBeenCalledWith("deepseek", expect.objectContaining({
      models: [{ id: "deepseek-asr", label: "Lectures" }],
    }));
  });

  it("changes one job without touching the other", async () => {
    api.saveSpeechRoles.mockResolvedValue(overview());
    render(<SpeechSettings onNotify={() => undefined} />);
    const select = await screen.findByLabelText("Dictation & voice input", { selector: "select" });
    await userEvent.selectOptions(select, "qwen/qwen-audio-3.1-asr-flash");
    expect(api.saveSpeechRoles).toHaveBeenCalledWith({ dictation: { model: "qwen/qwen-audio-3.1-asr-flash", stream: false, language: "" } });
  });

  it("tests staged models without persisting them, then saves the draft once", async () => {
    api.testSpeechProvider.mockResolvedValue({ ok: true, message: "Current model checked.", warning: null });
    render(<SpeechSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^Qwen/ }));
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    await userEvent.type(screen.getByLabelText("Model id to add"), "provider-supplied-asr");
    await userEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(api.updateSpeechProvider).not.toHaveBeenCalled();
    expect(screen.getByText("Unsaved changes")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Remove qwen-audio-3.1-asr-flash" }));
    expect(api.updateSpeechProvider).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(api.testSpeechProvider).toHaveBeenCalledWith("qwen", {
      name: "Qwen", baseUrl: "https://maas.qianwenaiapi.com",
      models: [{ id: "provider-supplied-asr", label: "" }],
    });
    expect(await screen.findByText("Current model checked.")).toBeInTheDocument();
    expect(api.updateSpeechProvider).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateSpeechProvider).toHaveBeenCalledTimes(1);
    expect(api.updateSpeechProvider).toHaveBeenCalledWith("qwen", expect.objectContaining({
      models: [{ id: "provider-supplied-asr", label: "" }],
    }));
    // Closing and opening the provider again shows what was saved, not an older model.
    await userEvent.click(screen.getByRole("button", { name: /^Qwen/ }));
    await userEvent.click(screen.getByRole("button", { name: /^Qwen/ }));
    expect(screen.getByText("provider-supplied-asr", { selector: "code" })).toBeInTheDocument();
    expect(screen.queryByText("qwen-audio-3.1-asr-flash", { selector: "code" })).not.toBeInTheDocument();
  });

  it("stages an address, shows invalid input and waits for an explicit Save", async () => {
    render(<SpeechSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^Qwen/ }));
    const address = screen.getByLabelText("Address");
    await userEvent.clear(address);
    await userEvent.type(address, "not an address");
    await userEvent.tab();
    expect(api.updateSpeechProvider).not.toHaveBeenCalled();
    expect(screen.getByText(/Use a full address/)).toBeInTheDocument();
    await userEvent.clear(address);
    await userEvent.type(address, "https://dashscope.aliyuncs.com");
    expect(api.updateSpeechProvider).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateSpeechProvider).toHaveBeenCalledWith("qwen", expect.objectContaining({ baseUrl: "https://dashscope.aliyuncs.com" }));
  });

  it("can undo a failed key removal and inherit the Models key after a successful removal", async () => {
    const inherited = overview();
    inherited.providers[1] = { ...inherited.providers[1]!, keySet: false, keyHint: null, keyShared: true, sharedFrom: { area: "models", providerId: "cloud", providerName: "Studio" } };
    api.updateSpeechProvider
      .mockRejectedValueOnce(new Error("Could not save key"))
      .mockResolvedValueOnce(inherited);
    render(<SpeechSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^Qwen/ }));
    const keyField = within(screen.getByText("API key", { selector: "label" }).closest(".service-field")!);

    await userEvent.click(keyField.getByRole("button", { name: "Remove" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not save key");
    expect(screen.getByText("Removed when you save")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(screen.getByText(/1234/)).toBeInTheDocument();
    expect(api.updateSpeechProvider).toHaveBeenCalledTimes(1);

    await userEvent.click(keyField.getByRole("button", { name: "Remove" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByPlaceholderText("Using Studio key from Models")).toHaveValue("");
    expect(api.updateSpeechProvider.mock.calls.map(([, body]) => body.apiKey)).toEqual(["", ""]);
  });

  it("loads, edits, saves, validates, and clears Vocabulary & terms while preserving undefined compatibility", async () => {
    const withVocab = overview({ vocabulary: ["git", "Worktree"] });
    api.speechOverview.mockResolvedValueOnce(withVocab);
    api.saveSpeechRoles.mockImplementation(async (_roles: Record<string, unknown>, vocabulary?: string[]) =>
      overview({ vocabulary: vocabulary ?? [] }),
    );
    const onNotify = vi.fn();
    render(<SpeechSettings onNotify={onNotify} />);
    const field = await screen.findByLabelText("Custom terms");
    expect(field).toHaveValue("git, Worktree");
    expect(screen.getByText("2 / 60 terms")).toBeVisible();
    expect(screen.getByText(/Recording \(.*\)\./)).toBeVisible();

    await userEvent.clear(field);
    await userEvent.type(field, "FastAPI, scRNA-seq\ngit, FastAPI");
    await userEvent.click(screen.getByRole("button", { name: "Save terms" }));
    expect(api.saveSpeechRoles).toHaveBeenCalledWith({}, ["FastAPI", "scRNA-seq", "git"]);
    expect(onNotify).toHaveBeenCalledWith("Vocabulary saved.");
    expect(field).toHaveValue("FastAPI, scRNA-seq, git");

    await userEvent.clear(field);
    await userEvent.tab();
    expect(api.saveSpeechRoles).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Save terms" }));
    expect(api.saveSpeechRoles).toHaveBeenLastCalledWith({}, []);
    expect(onNotify).toHaveBeenLastCalledWith("Vocabulary cleared.");
  });

  it("defaults to empty vocabulary when overview.vocabulary is omitted and keeps Re-check each minute after recording opt-in off", async () => {
    const withSwitch = overview();
    withSwitch.roles[0]!.model = "qwen/qwen-audio-3.1-asr-flash";
    withSwitch.roles[0]!.checkAgain = false;
    api.speechOverview.mockResolvedValue(withSwitch);
    render(<SpeechSettings onNotify={() => undefined} />);
    const field = await screen.findByLabelText("Custom terms");
    expect(field).toHaveValue("");
    const toggle = screen.getByRole("switch", { name: "Re-check each minute after recording" });
    expect(toggle).not.toBeChecked();
  });

  it("rejects more than 60 vocabulary terms without calling saveSpeechRoles", async () => {
    render(<SpeechSettings onNotify={vi.fn()} />);
    const field = await screen.findByLabelText("Custom terms");
    const many = Array.from({ length: 61 }, (_, i) => `term${i}`).join(", ");
    await userEvent.clear(field);
    await userEvent.type(field, many);
    expect(screen.getByText(/Keep vocabulary to 60 terms or fewer/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Save terms" })).toBeDisabled();
    await userEvent.tab();
    expect(api.saveSpeechRoles).not.toHaveBeenCalled();
  });

  it("counts vocabulary term length by Unicode code points, matching Python len()", async () => {
    render(<SpeechSettings onNotify={vi.fn()} />);
    const field = await screen.findByLabelText("Custom terms");
    // 80 astral emoji characters = 160 UTF-16 code units, 80 Unicode code points (valid).
    await userEvent.clear(field);
    await userEvent.type(field, "😀".repeat(80));
    expect(screen.queryByText(/Each term must be 80 characters or fewer/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save terms" })).toBeEnabled();

    // 81st code point exceeds the limit.
    await userEvent.type(field, "😀");
    expect(screen.getByText(/Each term must be 80 characters or fewer/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Save terms" })).toBeDisabled();
  });

  it("stages terms on blur and lets Discard restore the saved list", async () => {
    render(<SpeechSettings onNotify={vi.fn()} />);
    const field = await screen.findByLabelText("Custom terms");
    await userEvent.type(field, "FastAPI");
    await userEvent.tab();
    expect(api.saveSpeechRoles).not.toHaveBeenCalled();
    expect(screen.getByText("Unsaved changes")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(field).toHaveValue("");
    expect(api.saveSpeechRoles).not.toHaveBeenCalled();
  });

  it("preserves newer typing during an explicit save until the next Save terms", async () => {
    let finish!: (value: SpeechOverview) => void;
    api.saveSpeechRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce(overview({ vocabulary: ["alpha", "beta"] }));
    const user = userEvent.setup();
    render(<SpeechSettings onNotify={vi.fn()} />);
    const field = await screen.findByLabelText("Custom terms");
    await user.type(field, "alpha");
    const save = screen.getByRole("button", { name: "Save terms" });
    await user.click(save);
    await user.type(field, ", beta");
    await user.tab();
    await act(async () => finish(overview({ vocabulary: ["alpha"] })));
    expect(field).toHaveValue("alpha, beta");
    expect(screen.queryByText("Saved")).toBeNull();
    expect(api.saveSpeechRoles).toHaveBeenCalledTimes(1);
    expect(save).toBeEnabled();
    await user.click(save);
    expect(api.saveSpeechRoles).toHaveBeenLastCalledWith({}, ["alpha", "beta"]);
    expect(await screen.findByText("Saved")).toBeVisible();
  });

  it("discards a late test result when its model has been changed", async () => {
    let finish!: (value: unknown) => void;
    api.testSpeechProvider.mockReturnValue(new Promise((resolve) => { finish = resolve; }));
    render(<SpeechSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^Qwen/ }));
    await userEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await userEvent.click(screen.getByRole("button", { name: "Remove qwen-audio-3.1-asr-flash" }));
    await act(async () => { finish({ ok: true, message: "Old model checked.", warning: null }); });
    expect(screen.queryByText("Old model checked.")).not.toBeInTheDocument();
  });

  it("cancels a replacement without saving on blur and discards staged removal", async () => {
    const user = userEvent.setup();
    render(<SpeechSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: /^Qwen/ });
    await user.click(row);
    const key = within(screen.getByText("API key", { selector: "label" }).closest(".service-field")!);
    await user.click(key.getByRole("button", { name: "Replace" }));
    await user.type(key.getByLabelText("API key"), "draft-credential");
    await user.click(key.getByRole("button", { name: "Cancel" }));
    expect(key.getByText(/1234/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.click(key.getByRole("button", { name: "Remove" }));
    expect(screen.getByText("Removed when you save")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Discard" }));
    expect(key.getByText(/1234/)).toBeVisible();
    expect(api.updateSpeechProvider).not.toHaveBeenCalled();
  });

  it("saves Off explicitly, keeps missing selections visible and resumes with a model", async () => {
    const before = overview();
    const job = before.roles[0]!;
    const model = job.model;
    before.roles[0] = { ...job, model: null, disabled: false, problem: "Choose a model." };
    api.speechOverview.mockResolvedValue(before);
    const disabled = { ...job, model: null, disabled: true, problem: null };
    api.saveSpeechRoles.mockResolvedValueOnce({ ...before, roles: [disabled] }).mockResolvedValueOnce(overview());
    const changed = vi.fn();
    window.addEventListener(MODELS_CHANGED_EVENT, changed);
    const user = userEvent.setup();
    render(<SpeechSettings onNotify={vi.fn()} />);
    const recording = await screen.findByLabelText("Recording", { selector: "select" });
    expect(recording).toHaveValue("");
    expect(screen.getByText("Choose a model.", { selector: "small" })).toBeVisible();
    await user.selectOptions(recording, "off");
    expect(api.saveSpeechRoles).toHaveBeenCalledWith({ [job.id]: expect.objectContaining({ model: null, disabled: true }) });
    expect(recording).toHaveValue("off");
    expect(screen.queryByText("Choose a model.")).toBeNull();
    await user.selectOptions(recording, model!);
    expect(api.saveSpeechRoles).toHaveBeenLastCalledWith({ [job.id]: expect.objectContaining({ model, disabled: false }) });
    expect(changed).toHaveBeenCalledTimes(2);
    window.removeEventListener(MODELS_CHANGED_EVENT, changed);
  });

  it("explains live, language, upload and vocabulary scope from the selected model flags", async () => {
    const saved = overview();
    const [input] = saved.providers[1]!.models;
    const liveModel = {
      ...input!, label: "Fast", maxClipMs: 150_000, supportsLive: true, supportsUpload: false, acceptsLanguage: true,
      defaultLanguages: ["zh", "en"], hintMode: "hotwords" as const,
    };
    const clip = {
      ...input!, id: "clip", ref: "custom/clip", label: "Clip", supportsLive: false, supportsUpload: true,
      acceptsHints: false, hintMode: "none" as const, acceptsLanguage: false,
      maxClipMs: 28_000, maxUploadBytes: 8 * 1024 * 1024, audioProblem: "Check the sample rate.",
    };
    saved.providers[1]!.models = [liveModel, clip];
    saved.roles[0] = { ...saved.roles[0]!, model: liveModel.ref, checkAgain: true };
    saved.roles[1]!.model = clip.ref;
    api.speechOverview.mockResolvedValue(saved);
    render(<SpeechSettings onNotify={vi.fn()} />);
    const recording = await screen.findByLabelText("Recording", { selector: "select" });
    expect(within(recording).getByRole("option", { name: "Fast · Live only" })).toBeInTheDocument();
    expect(recording).toHaveAccessibleDescription(/Live streaming.*Hotwords.*Defaults to zh, en/);
    expect(recording).not.toHaveAccessibleDescription(/150s|per clip/);
    expect(screen.getByLabelText("Dictation & voice input", { selector: "select" })).toHaveAccessibleDescription(/up to 28s per clip.*8 MiB.*Transcribe again/);
    expect(screen.getByText("Check the sample rate.")).toBeInTheDocument();
    expect(screen.getByText(/Sent as hotwords to .*Fast.*Not used by .*Clip/)).toBeVisible();
    expect(screen.getByRole("switch")).toBeDisabled();
  });

  it("shows the actual key source and model results and retains a saved warning", async () => {
    const checked = overview();
    const provider = checked.providers[1]!;
    provider.keySet = false;
    provider.keyShared = true;
    provider.sharedFrom = { area: "read_aloud", providerId: "voice", providerName: "Narration" };
    provider.note = "Available in your selected region.";
    api.speechOverview.mockResolvedValue(checked);
    const warning = "Only upload is available.";
    const models = [
      { id: "paired", ok: true, message: "Upload worked.", warning: "Live service is unavailable." },
      { id: "other", ok: false, message: "An audio format is unsupported." },
    ];
    const status = { ...provider.status, check: {
      ok: true, message: "Connected.", warning, checkedAt: "2026-01-02T03:04:05Z", models,
    } };
    api.testSpeechProvider.mockResolvedValue({
      ok: true, message: "Connected.", warning, models,
      overview: { ...checked, providers: [{ ...provider, status }] },
    });
    const user = userEvent.setup();
    render(<SpeechSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: /^Qwen/ });
    const shared = "Using Narration key from Read aloud";
    expect(within(row).getByText(shared)).toBeVisible();
    expect(within(row).getByText(provider.note)).toBeVisible();
    await user.click(row);
    expect(screen.getByPlaceholderText(shared)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(await screen.findByText(/Live service is unavailable/)).toBeVisible();
    expect(screen.getByText(/An audio format is unsupported/)).toBeVisible();
    await user.click(row);
    expect(within(row).getByText("Connected · warning")).toBeInTheDocument();
    await user.click(row);
    expect(screen.getByText(warning)).toBeVisible();
    expect(screen.getByText(/Last checked/)).toBeVisible();
  });

  it("offers credentials based on authentication support, separately from custom models", async () => {
    const stored = overview();
    const user = userEvent.setup();
    render(<SpeechSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: new RegExp(`^${stored.providers[0]!.name}`) });
    await user.click(row);
    expect(screen.queryByText("API key")).toBeNull();
    expect(screen.getByLabelText("Model id to add")).toBeEnabled();
    await user.click(await screen.findByRole("button", { name: /^Qwen/ }));
    expect(screen.getByText("API key")).toBeInTheDocument();
  });

  it("allows only removal of a legacy secret on an endpoint that does not authenticate", async () => {
    const initial = overview();
    const local = initial.providers[0]!;
    Object.assign(local, { keySet: true, keyHint: "4599" });
    api.speechOverview.mockResolvedValue(initial);
    const user = userEvent.setup();
    render(<SpeechSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: /^SenseVoice/ }));
    const field = within(screen.getByText("API key").closest(".service-field")!);
    expect(field.queryByRole("button", { name: "Replace" })).toBeNull();
    await user.click(field.getByRole("button", { name: "Remove" }));
    expect(field.getByText("Removed when you save")).toBeVisible();
    expect(api.updateSpeechProvider).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateSpeechProvider).toHaveBeenCalledWith(local.id, expect.objectContaining({ apiKey: "" }));
  });

  it("keeps saved warning evidence after testing then discarding a different connection", async () => {
    const saved = overview();
    const provider = saved.providers[1]!;
    const warning = "The saved model needs a second review.";
    provider.status.check = {
      ok: true, message: "Saved connection verified.", warning, checkedAt: "2026-03-02T03:04:05Z",
    };
    api.speechOverview.mockResolvedValue(saved);
    api.testSpeechProvider.mockResolvedValue({
      ok: false, message: "Draft failed.", warning: null,
      models: { probe: { ok: false } }, overview: overview(),
    });
    const user = userEvent.setup();
    render(<SpeechSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: /^Qwen/ });
    await user.click(row);
    await user.type(screen.getByLabelText("Address"), "/preview");
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(await screen.findByText("Draft failed.")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Discard" }));
    expect(screen.getByText(warning)).toBeVisible();
    expect(row).toHaveTextContent("Connected · warning");
    expect(api.updateSpeechProvider).not.toHaveBeenCalled();
  });

  it("guards vocabulary independently and removes the guard after saving or discarding", async () => {
    vi.mocked(window.confirm).mockReturnValue(false);
    api.saveSpeechRoles.mockResolvedValue(overview({ vocabulary: ["spoken"] }));
    const user = userEvent.setup();
    render(<SpeechSettings onNotify={vi.fn()} />);
    const terms = await screen.findByLabelText("Custom terms");
    await user.type(terms, "draft");
    expect(confirmDiscardSettingsDrafts()).toBe(false);
    await user.click(screen.getByRole("button", { name: "Discard" }));
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    await user.type(terms, "spoken");
    await user.click(screen.getByRole("button", { name: "Save terms" }));
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    expect(window.confirm).toHaveBeenCalledTimes(1);
  });

  it("keeps a just-saved assignment when an older provider response arrives", async () => {
    const initial = overview();
    const selected = initial.providers[1]!.models[0]!;
    const changed = overview();
    changed.roles[0]!.model = selected.ref;
    api.saveSpeechRoles.mockResolvedValue(changed);
    let finish!: (value: SpeechOverview) => void;
    api.updateSpeechProvider.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const user = userEvent.setup();
    render(<SpeechSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: /^Qwen/ }));
    await user.type(screen.getByLabelText("Name"), " studio");
    await user.click(screen.getByRole("button", { name: "Save" }));
    const recording = await screen.findByLabelText("Recording", { selector: "select" });
    await user.selectOptions(recording, selected.ref);
    await act(async () => finish(initial));
    expect(recording).toHaveValue(selected.ref);
  });

  it("shows one confirmation for both drafts and describes a submitted save separately", async () => {
    const user = userEvent.setup();
    const notify = vi.fn();
    let reject!: (reason: Error) => void;
    api.updateSpeechProvider.mockReturnValueOnce(new Promise((_, fail) => { reject = fail; }));
    const view = render(<SpeechSettings onNotify={notify} />);
    const provider = overview().providers[1]!;
    await user.click(await screen.findByText(provider.name, { selector: "strong" }));
    await user.type(screen.getByLabelText("Name"), " office");
    await user.type(screen.getByLabelText("Custom terms"), "draft");
    const confirm = vi.mocked(window.confirm).mockReturnValue(false);
    const unregister = registerSettingsDirtyGuard(() => ({ message: "Discard unsaved vocabulary changes?" }));
    expect(confirmDiscardSettingsDrafts()).toBe(false);
    unregister();
    expect(confirm).toHaveBeenCalledTimes(1);
    const prompt = confirm.mock.calls[0]![0]!;
    expect(prompt).toContain(provider.name);
    expect(prompt.match(/vocabulary/g)).toHaveLength(1);

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(confirmDiscardSettingsDrafts()).toBe(false);
    const mixed = confirm.mock.calls[1]![0]!;
    expect(mixed).toContain("Discard unsaved vocabulary changes?");
    expect(mixed).toMatch(/still saving/i);
    expect(mixed).toContain(provider.name);
    expect(mixed).not.toContain(`Discard unsaved changes to ${provider.name}`);

    const vocabulary = screen.getByRole("group", { name: "Vocabulary & terms" });
    await user.click(within(vocabulary).getByRole("button", { name: "Discard" }));
    expect(confirmDiscardSettingsDrafts()).toBe(false);
    expect(confirm.mock.calls[2]![0]).toMatch(/still saving/i);
    expect(confirm.mock.calls[2]![0]).not.toMatch(/discard/i);
    view.unmount();
    await act(async () => reject(new Error("Provider save failed.")));
    expect(notify).toHaveBeenCalledExactlyOnceWith("Provider save failed.");
    expect(confirmDiscardSettingsDrafts()).toBe(true);
  });

  it("guards submitted terms and reports a failed save even after leaving Transcription", async () => {
    const notify = vi.fn();
    let reject!: (reason: Error) => void;
    api.saveSpeechRoles.mockReturnValueOnce(new Promise((_, fail) => { reject = fail; }));
    const view = render(<SpeechSettings onNotify={notify} />);
    const user = userEvent.setup();
    const field = await screen.findByLabelText("Custom terms");
    await user.type(field, "first");
    await user.click(screen.getByRole("button", { name: "Save terms" }));
    const confirm = vi.mocked(window.confirm).mockReturnValue(false);
    expect(confirmDiscardSettingsDrafts()).toBe(false);
    expect(confirm).toHaveBeenCalledExactlyOnceWith(expect.stringMatching(/Vocabulary.*still saving/i));
    expect(confirm.mock.calls[0]![0]).not.toMatch(/discard/i);
    await user.type(field, ", second");
    expect(confirmDiscardSettingsDrafts()).toBe(false);
    expect(confirm.mock.calls[1]![0]).toMatch(/Discard unsaved vocabulary changes/);
    expect(confirm.mock.calls[1]![0]).toMatch(/still saving/i);
    view.unmount();
    await act(async () => reject(new Error("Terms rejected.")));
    expect(notify).toHaveBeenCalledExactlyOnceWith("Terms rejected.");
    expect(confirmDiscardSettingsDrafts()).toBe(true);
  });

  it.each(["direct", "shared"])("adopts stored key provenance on the first job save with a %s environment key", async (source) => {
    const initial = overview({ fromEnvironment: true, persisted: false });
    const provider = initial.providers[1]!;
    provider.keySource = "environment";
    if (source === "shared") Object.assign(provider, { keySet: false, keyHint: null, keyShared: true, sharedFrom: { area: "models", providerId: "cloud", providerName: "Studio" } });
    const saved = overview();
    saved.providers[1] = { ...provider, keySource: "saved" };
    saved.roles[0] = { ...saved.roles[0]!, model: null, disabled: true };
    api.speechOverview.mockResolvedValue(initial);
    api.saveSpeechRoles.mockResolvedValue(saved);
    const user = userEvent.setup();
    render(<SpeechSettings onNotify={vi.fn()} />);
    const recording = await screen.findByLabelText("Recording", { selector: "select" });
    const row = screen.getByText(provider.name, { selector: "strong" }).closest("button")!;
    expect(row).toHaveTextContent("from .env");
    await user.selectOptions(recording, "off");
    expect(recording).toHaveValue("off");
    expect(row).not.toHaveTextContent("from .env");
    if (source === "shared") expect(row).toHaveTextContent("Using Studio key from Models");
    else expect(row).not.toHaveTextContent("Using a shared key");
  });

  it("materializes environment providers without reverting vocabulary saved during the job write", async () => {
    const initial = overview({ fromEnvironment: true });
    const stored = overview();
    stored.roles[0] = { ...stored.roles[0]!, model: null, disabled: true };
    let finish!: (next: SpeechOverview) => void;
    api.speechOverview.mockResolvedValue(initial);
    api.saveSpeechRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce(overview({ vocabulary: ["new"] }));
    const user = userEvent.setup();
    render(<SpeechSettings onNotify={vi.fn()} />);
    await user.selectOptions(await screen.findByLabelText("Recording", { selector: "select" }), "off");
    const terms = screen.getByLabelText("Custom terms");
    await user.type(terms, "new");
    await user.click(screen.getByRole("button", { name: "Save terms" }));
    expect(api.saveSpeechRoles).toHaveBeenCalledTimes(1);
    await act(async () => finish(stored));
    expect(api.saveSpeechRoles).toHaveBeenCalledTimes(2);
    expect(terms).toHaveValue("new");
    expect(screen.queryByText("Unsaved changes")).toBeNull();
  });

  it.each([true, false])("uses the returned default assignment with explicit Off set to %s", async (staysOff) => {
    const initial = overview({ providers: [] });
    const [first, second] = initial.roles;
    initial.roles = [
      { ...first!, model: null, disabled: true },
      { ...second!, model: null, problem: "Choose a model." },
    ];
    const next = overview({ providers: [overview().providers[1]!] });
    next.roles = next.roles.map((job) => staysOff && job.id === first!.id
      ? initial.roles[0]!
      : { ...job, model: next.providers[0]!.models[0]!.ref, disabled: false },
    );
    api.speechOverview.mockResolvedValue(initial);
    api.addSpeechProvider.mockResolvedValue(next);
    const user = userEvent.setup();
    render(<SpeechSettings onNotify={vi.fn()} />);
    const disabled = await screen.findByLabelText(first!.label, { selector: "select" });
    const unassigned = screen.getByLabelText(second!.label, { selector: "select" });
    expect(unassigned).toHaveValue("");
    await user.click(screen.getByRole("button", { name: /Add provider/ }));
    await user.click(screen.getByRole("button", { name: initial.presets[0]!.name }));
    expect(disabled).toHaveValue(staysOff ? "off" : next.roles[0]!.model);
    expect(unassigned).toHaveValue(next.roles[1]!.model);
    expect(screen.queryByText("Choose a model.", { selector: "small" })).toBeNull();
  });

  it("attaches the duration to clips for a paired live and upload model", async () => {
    const initial = overview();
    const model = initial.providers[1]!.models[0]!;
    model.supportsLive = true;
    model.supportsUpload = true;
    model.maxClipMs = 90_000;
    initial.roles[0]!.model = model.ref;
    api.speechOverview.mockResolvedValue(initial);
    render(<SpeechSettings onNotify={vi.fn()} />);
    const recording = await screen.findByLabelText("Recording", { selector: "select" });
    expect(recording).toHaveAccessibleDescription(/Live \+ upload.*up to 90s per clip/);
  });

  it("waits for a background terms save before reopening and appending more terms", async () => {
    const user = userEvent.setup();
    const saved = overview({ vocabulary: ["alpha", "beta"] });
    let finish!: (value: SpeechOverview) => void;
    api.speechOverview.mockResolvedValueOnce(overview({ vocabulary: ["alpha"] })).mockResolvedValue(saved);
    api.saveSpeechRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce(overview({ vocabulary: ["alpha", "beta", "gamma"] }));
    const view = render(<SpeechSettings onNotify={vi.fn()} />);
    await user.type(await screen.findByLabelText("Custom terms"), ", beta");
    await user.click(screen.getByRole("button", { name: "Save terms" }));
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    expect(window.confirm).toHaveBeenCalledWith(expect.stringMatching(/saving/i));
    view.unmount();

    await act(async () => { render(<SpeechSettings onNotify={vi.fn()} />); });
    expect(api.speechOverview).toHaveBeenCalledTimes(1);
    await act(async () => finish(saved));
    const terms = await screen.findByLabelText("Custom terms");
    expect(terms).toHaveValue("alpha, beta");
    await user.type(terms, ", gamma");
    await user.click(screen.getByRole("button", { name: "Save terms" }));
    expect(api.saveSpeechRoles).toHaveBeenLastCalledWith({}, ["alpha", "beta", "gamma"]);
    expect(terms).toHaveValue("alpha, beta, gamma");
  });

  it("refreshes a mounted view when another view finishes saving and preserves newer typing", async () => {
    const user = userEvent.setup();
    const saved = overview({ vocabulary: ["server"] });
    let finish!: (value: SpeechOverview) => void;
    api.speechOverview.mockResolvedValueOnce(overview()).mockResolvedValueOnce(overview()).mockResolvedValue(saved);
    api.saveSpeechRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const first = render(<SpeechSettings onNotify={vi.fn()} />);
    const writer = within(first.container);
    await user.type(await writer.findByLabelText("Custom terms"), "server");
    const second = render(<SpeechSettings onNotify={vi.fn()} />);
    const reader = within(second.container);
    const terms = await reader.findByLabelText("Custom terms");
    await user.click(writer.getByRole("button", { name: "Save terms" }));
    first.unmount();
    await user.type(terms, "draft");
    await act(async () => finish(saved));
    expect(api.speechOverview).toHaveBeenCalledTimes(3);
    expect(terms).toHaveValue("draft");
    await user.click(reader.getByRole("button", { name: "Discard" }));
    expect(terms).toHaveValue("server");
  });

  it.each(["available", "offline"])("verifies a lost assignment immediately with the service %s", async (service) => {
    const user = userEvent.setup();
    const before = overview();
    const recording = before.roles[0]!;
    before.roles[0] = { ...recording, model: null, disabled: true };
    const provider = before.providers[1]!;
    const enabled = overview();
    enabled.roles[0] = { ...recording, model: provider.models[0]!.ref, disabled: false };
    let recover!: (reply: SpeechOverview) => void;
    let offline!: (reason: Error) => void;
    api.speechOverview.mockResolvedValueOnce(before)
      .mockReturnValueOnce(new Promise((resolve, reject) => { recover = resolve; offline = reject; }))
      .mockResolvedValueOnce(enabled);
    api.saveSpeechRoles.mockRejectedValueOnce(new ApiRequestError("Response lost.", 502));
    const notify = vi.fn();
    render(<SpeechSettings onNotify={notify} />);
    const job = await screen.findByLabelText(recording.label, { selector: "select" });
    expect(job).toHaveValue("off");
    await user.selectOptions(job, enabled.roles[0]!.model!);
    expect(notify).toHaveBeenCalledWith("Response lost.");
    expect(api.speechOverview).toHaveBeenCalledTimes(2);
    expect(job).toBeDisabled();
    const retry = screen.getByRole("button", { name: "Retry" });
    expect(retry).toBeDisabled();
    if (service === "offline") {
      await act(async () => offline(new Error("Offline")));
      expect(screen.getByRole("alert")).toHaveTextContent(/unverified/i);
      expect(retry).toBeEnabled();
      expect(job).toBeDisabled();
      await user.selectOptions(job, "off");
      expect(api.saveSpeechRoles).toHaveBeenCalledOnce();
      await user.click(retry);
    } else {
      await act(async () => recover(enabled));
    }
    expect(api.speechOverview).toHaveBeenCalledTimes(service === "offline" ? 3 : 2);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(job).toBeEnabled();
    expect(job).toHaveValue(provider.models[0]!.ref);
  });

  it.each(["before", "during"])("keeps a failed connection check that finishes %s a terms save", async (order) => {
    const user = userEvent.setup();
    const tested = overview();
    const provider = tested.providers[1]!;
    const check = {
      ok: false, message: "Connection failed.", warning: null, checkedAt: "2026-01-01T00:00:00Z",
    };
    provider.status = { state: "error", summary: check.message, check };
    api.testSpeechProvider.mockResolvedValue({ ...check, overview: tested });
    let finish!: (reply: SpeechOverview) => void;
    api.saveSpeechRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    render(<SpeechSettings onNotify={vi.fn()} />);
    const field = await screen.findByLabelText("Custom terms");
    await user.type(field, "FastAPI");
    const save = screen.getByRole("button", { name: "Save terms" });
    const row = screen.getByRole("button", { name: new RegExp(`^${provider.name}`) });
    await user.click(row);
    if (order === "during") await user.click(save);
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(row).toHaveTextContent("Needs attention");
    if (order === "before") await user.click(save);
    expect(api.saveSpeechRoles).toHaveBeenCalledWith({}, ["FastAPI"]);
    await act(async () => finish(overview({ vocabulary: ["FastAPI"] })));
    expect(field).toHaveValue("FastAPI");
    expect(screen.getByText("Saved")).toBeVisible();
    expect(row).toHaveTextContent("Needs attention");
  });

  it.each(["reopening read", "job save"])("retains the checked failure and accepts a second failure after a stale %s", async (source) => {
    const user = userEvent.setup();
    const tested = overview();
    const provider = tested.providers[1]!;
    const check = {
      ok: false, message: "Connection failed.", warning: null, checkedAt: "2026-01-01T00:00:00Z",
    };
    provider.status = { state: "error", summary: check.message, check };
    api.testSpeechProvider.mockResolvedValue({ ...check, overview: tested });
    const connected = overview();
    const prior = { ...check, ok: true, message: "Connected." };
    for (const item of connected.providers) {
      item.status = { state: "configured", summary: prior.message, check: prior };
    }
    api.speechOverview.mockResolvedValue(connected);
    let finish!: (reply: SpeechOverview) => void;
    const pending = new Promise<SpeechOverview>((resolve) => { finish = resolve; });
    const pane = within(render(<SpeechSettings onNotify={vi.fn()} />).container);
    const row = await pane.findByRole("button", { name: new RegExp(`^${provider.name}`) });
    expect(row).toHaveTextContent("Connected");
    await user.click(row);
    const recording = pane.getByLabelText(connected.roles[0]!.label, { selector: "select" });
    const selected = provider.models[0]!.ref;
    const reply = structuredClone(connected);
    const other = reply.providers[0]!;
    const second = pane.getByRole("button", { name: new RegExp(`^${other.name}`) });
    expect(second).toHaveTextContent("Connected");
    const otherCheck = { ...check, message: "Second connection failed." };
    other.status = { state: "error", summary: otherCheck.message, check: otherCheck };
    if (source === "reopening read") {
      const replacement = overview({ providers: [other, provider] });
      api.speechOverview.mockReturnValueOnce(pending).mockResolvedValueOnce(replacement);
      render(<SpeechSettings onNotify={vi.fn()} />);
      await waitFor(() => expect(api.speechOverview).toHaveBeenCalledTimes(2));
    } else {
      api.saveSpeechRoles.mockReturnValueOnce(pending);
      reply.roles[0]!.model = selected;
      await user.selectOptions(recording, selected);
      expect(api.saveSpeechRoles).toHaveBeenCalledOnce();
    }
    await user.click(pane.getByRole("button", { name: "Test connection" }));
    expect(row).toHaveTextContent("Needs attention");
    await act(async () => finish(source === "reopening read" ? connected : reply));
    expect(row).toHaveTextContent("Needs attention");
    expect(recording).toHaveValue(reply.roles[0]!.model);
    expect(second).toHaveTextContent("Needs attention");
    if (source === "reopening read") {
      expect(api.speechOverview).toHaveBeenCalledTimes(3);
      expect(screen.getAllByText("Needs attention")).toHaveLength(4);
    }
  });
});
