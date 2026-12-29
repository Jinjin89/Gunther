import type { SpeechOverview } from "@gunther/contracts";
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { SpeechSettings } from "./SpeechSettings";

const api = vi.hoisted(() => ({
  speechOverview: vi.fn(),
  saveSpeechRoles: vi.fn(),
  addSpeechProvider: vi.fn(),
  updateSpeechProvider: vi.fn(),
  removeSpeechProvider: vi.fn(),
  testSpeechProvider: vi.fn(),
}));
vi.mock("../api", () => ({ knowledgeApi: api }));

const overview = (patch: Partial<SpeechOverview> = {}): SpeechOverview => ({
  persisted: true,
  fromEnvironment: false,
  providers: [
    { id: "sensevoice", name: "SenseVoice", kind: "sensevoice", baseUrl: "http://127.0.0.1:8765", keySet: false, keyHint: null, keySource: "saved", keyShared: false, keyOptional: true, note: "", models: [{ id: "sensevoice-small", ref: "sensevoice/sensevoice-small", label: "sensevoice-small" }], status: { state: "configured", summary: "1 model", check: null } },
    { id: "qwen", name: "Qwen", kind: "qwen", baseUrl: "https://maas.qianwenaiapi.com", keySet: true, keyHint: "1234", keySource: "saved", keyShared: false, keyOptional: false, note: "", models: [{ id: "qwen-audio-3.1-asr-flash", ref: "qwen/qwen-audio-3.1-asr-flash", label: "qwen-audio-3.1-asr-flash" }], status: { state: "configured", summary: "1 model", check: null } },
  ],
  roles: [
    { id: "recording", label: "Recording", description: "Writes the words while you record.", model: "sensevoice/sensevoice-small", stream: true, language: "", problem: null },
    { id: "dictation", label: "Ask dictation", description: "Writes the words when you speak into Ask.", model: "sensevoice/sensevoice-small", stream: false, language: "", problem: null },
  ],
  presets: [{ kind: "openai", name: "OpenAI", baseUrl: "https://api.openai.com/v1", models: ["whisper-1"], keyOptional: false, note: "" }],
  ...patch,
});

describe("SpeechSettings", () => {
  beforeEach(() => {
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
    const toggle = screen.getByRole("switch", { name: "Check each minute again" });
    expect(toggle).toBeChecked();
    await userEvent.click(toggle);
    expect(api.saveSpeechRoles).toHaveBeenCalledWith({ recording: { model: "qwen/qwen-audio-3.1-asr-flash", stream: true, language: "", check_again: false } });
  });

  it("shows the minute check as off and disabled for SenseVoice, with the reason", async () => {
    const withSwitch = overview();
    withSwitch.roles[0]!.checkAgain = true;
    api.speechOverview.mockResolvedValue(withSwitch);
    render(<SpeechSettings onNotify={() => undefined} />);
    expect(await screen.findByText(/SenseVoice can't use what was said before/)).toBeTruthy();
    const toggle = screen.getByRole("switch", { name: "Check each minute again" });
    expect(toggle).not.toBeChecked();
    expect(toggle).toBeDisabled();
  });

  it("changes one job without touching the other", async () => {
    api.saveSpeechRoles.mockResolvedValue(overview());
    render(<SpeechSettings onNotify={() => undefined} />);
    const select = await screen.findByLabelText("Ask dictation", { selector: "select" });
    await userEvent.selectOptions(select, "qwen/qwen-audio-3.1-asr-flash");
    expect(api.saveSpeechRoles).toHaveBeenCalledWith({ dictation: { model: "qwen/qwen-audio-3.1-asr-flash", stream: false, language: "" } });
  });

  it("saves each model change at once, so Test checks what is saved", async () => {
    api.testSpeechProvider.mockResolvedValue({ ok: true, message: "Current model checked.", warning: null });
    render(<SpeechSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^Qwen/ }));
    expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("Model id to add"), "provider-supplied-asr");
    await userEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(api.updateSpeechProvider).toHaveBeenLastCalledWith("qwen", {
      name: "Qwen", baseUrl: "https://maas.qianwenaiapi.com",
      models: [{ id: "qwen-audio-3.1-asr-flash", label: "qwen-audio-3.1-asr-flash" }, { id: "provider-supplied-asr", label: "" }],
    });
    expect(await screen.findByText("Saved")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Remove qwen-audio-3.1-asr-flash" }));
    expect(api.updateSpeechProvider).toHaveBeenLastCalledWith("qwen", expect.objectContaining({ models: [{ id: "provider-supplied-asr", label: "provider-supplied-asr" }] }));
    await userEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(api.testSpeechProvider).toHaveBeenCalledWith("qwen", {
      name: "Qwen", baseUrl: "https://maas.qianwenaiapi.com",
      models: [{ id: "provider-supplied-asr", label: "provider-supplied-asr" }],
    });
    expect(await screen.findByText("Current model checked.")).toBeInTheDocument();
    // Closing and opening the provider again shows what was saved, not an older model.
    await userEvent.click(screen.getByRole("button", { name: /^Qwen/ }));
    await userEvent.click(screen.getByRole("button", { name: /^Qwen/ }));
    expect(screen.getByText("provider-supplied-asr", { selector: "code" })).toBeInTheDocument();
    expect(screen.queryByText("qwen-audio-3.1-asr-flash", { selector: "code" })).not.toBeInTheDocument();
  });

  it("saves the address when it is left, and keeps one that isn't an address on screen with its problem", async () => {
    render(<SpeechSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^Qwen/ }));
    const address = screen.getByLabelText("Address");
    await userEvent.clear(address);
    await userEvent.type(address, "not an address");
    await userEvent.tab();
    expect(api.updateSpeechProvider).not.toHaveBeenCalled();
    expect(screen.getByText(/Use a full address/)).toBeInTheDocument();
    await userEvent.clear(address);
    await userEvent.type(address, "https://dashscope.aliyuncs.com{Enter}");
    expect(api.updateSpeechProvider).toHaveBeenCalledWith("qwen", expect.objectContaining({ baseUrl: "https://dashscope.aliyuncs.com" }));
  });

  it("can undo a failed key removal and inherit the Models key after a successful removal", async () => {
    const inherited = overview();
    inherited.providers[1] = { ...inherited.providers[1]!, keySet: false, keyHint: null, keyShared: true };
    api.updateSpeechProvider
      .mockRejectedValueOnce(new Error("Could not save key"))
      .mockResolvedValueOnce(inherited);
    render(<SpeechSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^Qwen/ }));
    const keyField = within(screen.getByText("API key", { selector: "label" }).closest(".service-field")!);

    await userEvent.click(keyField.getByRole("button", { name: "Remove" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not save key");
    expect(screen.getByText("Removed when you save")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(screen.getByText(/1234/)).toBeInTheDocument();
    expect(api.updateSpeechProvider).toHaveBeenCalledTimes(1);

    await userEvent.click(keyField.getByRole("button", { name: "Remove" }));
    expect(await screen.findByPlaceholderText("Using your Qwen key from Models")).toHaveValue("");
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
    expect(screen.getByText(/SenseVoice ignores prompts/)).toBeVisible();

    await userEvent.clear(field);
    await userEvent.type(field, "FastAPI, scRNA-seq\ngit, FastAPI");
    await userEvent.click(screen.getByRole("button", { name: "Save terms" }));
    expect(api.saveSpeechRoles).toHaveBeenCalledWith({}, ["FastAPI", "scRNA-seq", "git"]);
    expect(onNotify).toHaveBeenCalledWith("Vocabulary saved.");
    expect(field).toHaveValue("FastAPI, scRNA-seq, git");

    // Clearing saves an empty array via blur.
    await userEvent.clear(field);
    await userEvent.tab();
    expect(api.saveSpeechRoles).toHaveBeenLastCalledWith({}, []);
    expect(onNotify).toHaveBeenLastCalledWith("Vocabulary cleared.");
  });

  it("defaults to empty vocabulary when overview.vocabulary is omitted and keeps Check each minute again opt-in off", async () => {
    const withSwitch = overview();
    withSwitch.roles[0]!.model = "qwen/qwen-audio-3.1-asr-flash";
    withSwitch.roles[0]!.checkAgain = false;
    api.speechOverview.mockResolvedValue(withSwitch);
    render(<SpeechSettings onNotify={() => undefined} />);
    const field = await screen.findByLabelText("Custom terms");
    expect(field).toHaveValue("");
    const toggle = screen.getByRole("switch", { name: "Check each minute again" });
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

  it("keeps textarea enabled during blur-triggered save so keyboard focus is not dropped", async () => {
    let finish!: (value: SpeechOverview) => void;
    api.saveSpeechRoles.mockReturnValue(new Promise((resolve) => { finish = resolve; }));
    render(<SpeechSettings onNotify={vi.fn()} />);
    const field = await screen.findByLabelText("Custom terms");
    await userEvent.type(field, "FastAPI");
    await userEvent.tab();
    expect(api.saveSpeechRoles).toHaveBeenCalledWith({}, ["FastAPI"]);
    expect(field).not.toBeDisabled();
    expect(document.activeElement).not.toBe(document.body);
    await act(async () => { finish(overview({ vocabulary: ["FastAPI"] })); });
    expect(await screen.findByText("Saved")).toBeInTheDocument();
  });

  it("preserves newer typing during an in-flight save and serializes a follow-up save", async () => {
    let finishFirst!: (value: SpeechOverview) => void;
    let finishSecond!: (value: SpeechOverview) => void;
    api.saveSpeechRoles
      .mockReturnValueOnce(new Promise((resolve) => { finishFirst = resolve; }))
      .mockReturnValueOnce(new Promise((resolve) => { finishSecond = resolve; }));
    render(<SpeechSettings onNotify={vi.fn()} />);
    const field = await screen.findByLabelText("Custom terms");

    await userEvent.type(field, "alpha");
    await userEvent.tab();
    expect(api.saveSpeechRoles).toHaveBeenCalledTimes(1);
    expect(api.saveSpeechRoles).toHaveBeenLastCalledWith({}, ["alpha"]);

    // Continue editing and blur while PUT #1 is still in flight.
    await userEvent.type(field, ", beta");
    await userEvent.tab();
    expect(api.saveSpeechRoles).toHaveBeenCalledTimes(1);

    // Resolving PUT #1 must NOT clobber ", beta" or show premature "Saved", and must trigger PUT #2.
    await act(async () => { finishFirst(overview({ vocabulary: ["alpha"] })); });
    expect(field).toHaveValue("alpha, beta");
    expect(screen.queryByText("Saved")).not.toBeInTheDocument();
    expect(api.saveSpeechRoles).toHaveBeenCalledTimes(2);
    expect(api.saveSpeechRoles).toHaveBeenLastCalledWith({}, ["alpha", "beta"]);

    await act(async () => { finishSecond(overview({ vocabulary: ["alpha", "beta"] })); });
    expect(field).toHaveValue("alpha, beta");
    expect(await screen.findByText("Saved")).toBeInTheDocument();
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
});
