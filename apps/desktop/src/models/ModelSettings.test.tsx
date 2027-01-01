// @vitest-environment jsdom
import "../test/setup";
import type { ModelProvider, ModelsOverview } from "@gunther/contracts";
import { act, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiRequestError } from "../api";
import {
  MODELS_CHANGED_EVENT, confirmDiscardSettingsDrafts, registerSettingsDirtyGuard, snapshotSettingsGuardState,
  type SettingsDirtyGuardResult, useDeviceChoice,
} from "./askModel";
import { ModelSettings } from "./ModelSettings";

const api = vi.hoisted(() => ({
  modelsOverview: vi.fn(),
  speechOverview: vi.fn(),
  ttsOverview: vi.fn(),
  saveModelRoles: vi.fn(),
  addProvider: vi.fn(),
  updateProvider: vi.fn(),
  removeProvider: vi.fn(),
  testProvider: vi.fn(),
}));
vi.mock("../api", async (importOriginal) => {
  const { ApiRequestError } = await importOriginal<typeof import("../api")>();
  return { ApiRequestError, knowledgeApi: api };
});

const deepseekLevels = [{ id: "off", label: "Off" }, { id: "low", label: "Low" }, { id: "high", label: "High" }, { id: "max", label: "Max" }] as const;

const deepseek: ModelProvider = {
  id: "deepseek",
  name: "DeepSeek",
  kind: "deepseek",
  baseUrl: "https://api.deepseek.com",
  keySet: true,
  keyHint: "1234",
  keySource: "environment",
  keyOptional: false,
  note: "",
  models: [
    { id: "deepseek-flash", ref: "deepseek/deepseek-flash", label: "Flash", vision: true, visionBuiltIn: true, dialect: "deepseek", dialectBuiltIn: "deepseek", levels: [...deepseekLevels] },
    { id: "deepseek-v4-pro", ref: "deepseek/deepseek-v4-pro", label: "V4 Pro", vision: false, visionBuiltIn: false, dialect: "deepseek", dialectBuiltIn: "deepseek", levels: [...deepseekLevels] },
  ],
  status: { state: "configured", summary: "2 models", check: null },
};

const overview = (patch: Partial<ModelsOverview> = {}): ModelsOverview => ({
  persisted: true,
  fromEnvironment: true,
  providers: [deepseek],
  roles: [
    { id: "analysis", label: "Analysis", description: "Reads what you capture.", needsVision: false, model: "deepseek/deepseek-flash", effort: "low", problem: null },
    { id: "ask", label: "Ask", description: "Answers questions.", needsVision: false, model: "deepseek/deepseek-flash", effort: "high", problem: null },
    { id: "photos", label: "Photos", description: "Looks at photos.", needsVision: true, model: "deepseek/deepseek-flash", effort: "low", problem: null },
  ],
  presets: [
    { kind: "deepseek", name: "DeepSeek", baseUrl: "https://api.deepseek.com", models: ["deepseek-flash"], keyOptional: false, note: "" },
    { kind: "kimi", name: "Kimi", baseUrl: "https://api.moonshot.ai/v1", models: ["kimi-k3"], keyOptional: false, note: "" },
    { kind: "compatible", name: "Self-hosted", baseUrl: "http://127.0.0.1:8000/v1", models: [], keyOptional: true, note: "" },
  ],
  dialects: [
    { id: "deepseek", label: "Thinking on/off, effort low/high/max (DeepSeek)", levels: [...deepseekLevels] },
    { id: "none", label: "No thinking setting", levels: [] },
  ],
  efforts: [],
  ...patch,
});

describe("ModelSettings", () => {
  afterEach(() => { vi.restoreAllMocks(); });

  beforeEach(() => {
    Object.values(api).forEach((mock) => mock.mockReset());
    api.modelsOverview.mockResolvedValue(overview());
    vi.spyOn(window, "confirm").mockReturnValue(true);
  });

  it("shows each job's model and effort, and saves a change at once", async () => {
    const onNotify = vi.fn();
    api.saveModelRoles.mockResolvedValue(overview());
    render(<ModelSettings onNotify={onNotify} />);
    const ask = await screen.findByRole("combobox", { name: "Ask" });
    expect(ask).toHaveValue("deepseek/deepseek-flash");
    expect(screen.getByText(/These come from the backend’s .env/)).toBeInTheDocument();
    await userEvent.selectOptions(ask, "deepseek/deepseek-v4-pro");
    expect(api.saveModelRoles).toHaveBeenCalledWith({ ask: { model: "deepseek/deepseek-v4-pro", effort: "high" } });
    const effort = screen.getByRole("combobox", { name: "Ask thinking effort" });
    expect(within(effort).getByRole("option", { name: "Medium (uses High)" })).toBeInTheDocument();
    await userEvent.selectOptions(effort, "max");
    expect(api.saveModelRoles).toHaveBeenLastCalledWith({ ask: { model: "deepseek/deepseek-flash", effort: "max" } });
  });

  it("shows the active auto protocol and keeps an override through testing and reopening", async () => {
    api.modelsOverview.mockResolvedValue(overview({ providers: [{ ...deepseek, wireApi: "chat" }] }));
    api.testProvider.mockResolvedValue({ ok: true, message: "Connected.", available: [] });
    api.updateProvider.mockResolvedValue(overview({
      providers: [{ ...deepseek, api: "responses", wireApi: "responses" }],
    }));
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    const provider = await screen.findByRole("button", { name: /^DeepSeek/ });
    await user.click(provider);
    const protocol = screen.getByRole("combobox", { name: "Protocol" });
    expect(protocol).toHaveValue("auto");
    expect(screen.getByText("Active: Chat Completions")).toBeVisible();
    await user.selectOptions(protocol, "responses");
    expect(screen.queryByText("Active: Chat Completions")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(api.testProvider).toHaveBeenCalledWith(deepseek.id, expect.objectContaining({ api: "responses" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateProvider).toHaveBeenCalledWith(deepseek.id, expect.objectContaining({ api: "responses" }));
    await user.click(provider);
    await user.click(provider);
    expect(screen.getByRole("combobox", { name: "Protocol" })).toHaveValue("responses");
  });

  it("fetches the models a provider offers and adds one", async () => {
    api.testProvider.mockResolvedValue({ ok: true, message: "Connected, and the key works.", warning: null, available: ["deepseek-flash", "deepseek-v4-pro", "deepseek-v5-preview"], overview: overview() });
    api.updateProvider.mockResolvedValue(overview());
    render(<ModelSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^DeepSeek/ }));
    expect(screen.getByText("•••• 1234")).toBeInTheDocument();
    expect(screen.getByText("from .env")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Fetch models" }));
    expect(api.testProvider).toHaveBeenCalledWith("deepseek", {
      name: "DeepSeek", baseUrl: "https://api.deepseek.com", api: "auto", models: [
        { id: "deepseek-flash", label: "Flash", vision: null, dialect: null },
        { id: "deepseek-v4-pro", label: "V4 Pro", vision: null, dialect: null },
      ],
    });
    expect(await screen.findByText(/3 models offered/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "deepseek-v5-preview" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateProvider).toHaveBeenCalledWith("deepseek", {
      name: "DeepSeek",
      baseUrl: "https://api.deepseek.com", api: "auto",
      models: [
        { id: "deepseek-flash", label: "Flash", vision: null, dialect: null },
        { id: "deepseek-v4-pro", label: "V4 Pro", vision: null, dialect: null },
        { id: "deepseek-v5-preview", label: "", vision: null, dialect: null },
      ],
    });
  });

  it("tests edited models without requiring a save", async () => {
    api.testProvider.mockResolvedValue({ ok: true, message: "Connected.", warning: null, available: ["provided-model"] });
    render(<ModelSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^DeepSeek/ }));
    await userEvent.click(screen.getByRole("button", { name: "Remove deepseek-flash" }));
    await userEvent.click(screen.getByRole("button", { name: "Remove deepseek-v4-pro" }));
    await userEvent.type(screen.getByLabelText("Model id to add"), "provided-model");
    await userEvent.click(screen.getByRole("button", { name: "Add" }));
    await userEvent.click(screen.getByRole("button", { name: "Fetch models" }));
    expect(api.testProvider).toHaveBeenCalledWith("deepseek", {
      name: "DeepSeek", baseUrl: "https://api.deepseek.com", api: "auto",
      models: [{ id: "provided-model", label: "", vision: null, dialect: null }],
    });
    expect(api.updateProvider).not.toHaveBeenCalled();
  });

  it("replaces a key without ever showing the saved one", async () => {
    api.updateProvider.mockResolvedValue(overview());
    render(<ModelSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^DeepSeek/ }));
    await userEvent.click(screen.getByRole("button", { name: "Replace" }));
    const key = screen.getByPlaceholderText("Paste your key");
    expect(key).toHaveAttribute("type", "password");
    await userEvent.type(key, "sk-new-0000000000009999");
    await userEvent.click(screen.getByRole("button", { name: "Show API key" }));
    expect(key).toHaveAttribute("type", "text");
    expect(api.updateProvider).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateProvider).toHaveBeenCalledWith("deepseek", expect.objectContaining({ apiKey: "sk-new-0000000000009999" }));
  });

  it("requires a fresh key for a different server origin before testing or saving", async () => {
    const user = userEvent.setup();
    const updated = { ...deepseek, baseUrl: "https://gateway.example:8443/v1" };
    api.testProvider.mockResolvedValue({ ok: true, available: [], message: "Connected.", wireApi: "chat" });
    api.updateProvider.mockResolvedValue(overview({ providers: [updated] }));
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: /^DeepSeek/ }));
    const address = screen.getByLabelText("Base URL");
    const test = screen.getByRole("button", { name: "Test connection" });
    const fetchModels = screen.getByRole("button", { name: "Fetch models" });
    const save = screen.getByRole("button", { name: "Save" });

    fireEvent.change(address, { target: { value: "https://API.DEEPSEEK.COM:443/v2" } });
    expect(save).toBeEnabled();
    expect(test).toBeEnabled();
    expect(screen.getByText("•••• 1234")).toBeVisible();
    for (const value of ["http://api.deepseek.com", "https://api.deepseek.com:8443", updated.baseUrl]) {
      fireEvent.change(address, { target: { value } });
      expect(screen.getByRole("alert")).toHaveTextContent("Changing the server address clears the saved key");
      expect(save).toBeDisabled();
      expect(test).toBeDisabled();
      expect(fetchModels).toBeDisabled();
    }

    expect(screen.queryByText("•••• 1234")).toBeNull();
    const key = screen.getByLabelText("API key");
    await user.type(key, "   {Enter}");
    expect(api.testProvider).not.toHaveBeenCalled();
    expect(api.updateProvider).not.toHaveBeenCalled();
    await user.clear(key);
    await user.type(key, "fresh-key");
    await user.click(test);
    expect(api.testProvider).toHaveBeenCalledWith(deepseek.id, expect.objectContaining({
      baseUrl: updated.baseUrl, apiKey: "fresh-key", probeTools: true,
    }));
    await user.click(save);
    expect(api.updateProvider).toHaveBeenCalledWith(deepseek.id, expect.objectContaining({
      baseUrl: updated.baseUrl, apiKey: "fresh-key",
    }));
  });

  it("clears the old key explicitly when a compatible provider moves to a keyless local server", async () => {
    const provider: ModelProvider = {
      ...deepseek, id: "compatible", kind: "compatible", name: "Gateway",
      baseUrl: "https://gateway.example/v1", keySource: "saved", keyOptional: true,
    };
    const baseUrl = "http://127.0.0.1:11434/v1";
    const local: ModelProvider = { ...provider, baseUrl, keySet: false, keyHint: null, keySource: "none" };
    api.modelsOverview.mockResolvedValue(overview({ providers: [provider] }));
    api.testProvider.mockResolvedValue({ ok: true, message: "Connected.", available: [] });
    api.updateProvider.mockResolvedValue(overview({ providers: [local] }));
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: /^Gateway/ }));
    fireEvent.change(screen.getByLabelText("Base URL"), { target: { value: baseUrl } });
    expect(screen.getByText(/leave blank for a keyless local server/i)).toBeVisible();
    expect(screen.getByLabelText("API key")).toHaveValue("");
    expect(screen.queryByText("•••• 1234")).toBeNull();

    const test = screen.getByRole("button", { name: "Test connection" });
    const fetchModels = screen.getByRole("button", { name: "Fetch models" });
    const save = screen.getByRole("button", { name: "Save" });
    expect(test).toBeEnabled();
    expect(fetchModels).toBeEnabled();
    expect(save).toBeEnabled();
    const cleared = expect.objectContaining({ baseUrl, apiKey: "" });
    await user.click(test);
    await user.click(fetchModels);
    expect(api.testProvider).toHaveBeenNthCalledWith(1, provider.id, cleared);
    expect(api.testProvider).toHaveBeenNthCalledWith(2, provider.id, cleared);
    await user.click(save);
    expect(api.updateProvider).toHaveBeenCalledWith(provider.id, cleared);
  });

  it.each([
    ["responses", true, "Responses"],
    ["messages", true, "Messages"],
    ["chat", true, "Chat"],
    ["chat", false, "Chat · Text fallback"],
  ] as const)("shows the tested %s protocol and native tool support (%s)", async (wireApi, nativeTools, label) => {
    const provider = { ...deepseek, kind: "compatible" as const, name: "Gateway" };
    api.modelsOverview.mockResolvedValue(overview({ providers: [provider] }));
    api.testProvider.mockResolvedValue({
      ok: true, available: [], message: "Connected.", wireApi,
      probe: { probedApi: wireApi, nativeTools },
    });
    render(<ModelSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^Gateway/ }));
    await userEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(api.testProvider).toHaveBeenCalledWith(provider.id, expect.objectContaining({
      api: "auto", probeTools: true,
    }));
    expect(await screen.findByText(`Protocol: ${label}`)).toBeVisible();
    expect(api.updateProvider).not.toHaveBeenCalled();
  });

  it("refuses an address that cannot work", async () => {
    render(<ModelSettings onNotify={vi.fn()} />);
    await userEvent.click(await screen.findByRole("button", { name: /^DeepSeek/ }));
    const url = screen.getByLabelText("Base URL");
    await userEvent.clear(url);
    await userEvent.type(url, "api.deepseek.com");
    expect(screen.getByText("Use a full address starting with http:// or https://.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("adds a provider from its preset and opens it", async () => {
    const kimi: ModelProvider = { ...deepseek, id: "kimi", name: "Kimi", kind: "kimi", keySet: false, keyHint: null, keySource: "none", models: [], status: { state: "not_configured", summary: "Needs an API key.", check: null } };
    api.addProvider.mockResolvedValue(overview({ providers: [deepseek, kimi], fromEnvironment: false }));
    render(<ModelSettings onNotify={vi.fn()} />);
    expect(await screen.findByText(overview().presets.map((preset) => preset.name).join(", "))).toBeVisible();
    await userEvent.click(await screen.findByRole("button", { name: /Add provider/ }));
    await userEvent.click(screen.getByRole("button", { name: "Kimi" }));
    expect(api.addProvider).toHaveBeenCalledWith({ kind: "kimi" });
    expect(await screen.findByRole("button", { name: /^Kimi/ })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByPlaceholderText("Paste your key")).toBeInTheDocument();
  });

  it("reads an old Ask choice until the first native write, then prefers the new choice", () => {
    const original = { model: "deepseek/deepseek-flash", effort: "low" };
    const next = { model: "deepseek/deepseek-v4-pro", effort: "high" } as const;
    localStorage.setItem("gunther.askModel", JSON.stringify(original));
    try {
      const { result } = renderHook(() => useDeviceChoice());
      expect(result.current[0]).toEqual(original);
      expect(localStorage.getItem("gunther:ask-model")).toBeNull();
      act(() => result.current[1](next));
      expect(JSON.parse(localStorage.getItem("gunther:ask-model")!)).toEqual(next);
      expect(JSON.parse(localStorage.getItem("gunther.askModel")!)).toEqual(original);
      expect(result.current[0]).toEqual(next);
    } finally {
      localStorage.removeItem("gunther.askModel");
      localStorage.removeItem("gunther:ask-model");
    }
  });

  it("composes a quick model switch and effort change and serializes the writes", async () => {
    const user = userEvent.setup();
    const saved = overview();
    const savedJob = saved.roles.find((role) => role.id === "ask")!;
    savedJob.model = "deepseek/deepseek-v4-pro";
    let finish!: (next: ModelsOverview) => void;
    api.saveModelRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce({ ...saved, roles: [{ ...savedJob, effort: "max" }] });
    const notify = vi.fn();
    render(<ModelSettings onNotify={notify} />);
    const ask = await screen.findByRole("combobox", { name: "Ask" });
    const effort = screen.getByRole("combobox", { name: "Ask thinking effort" });
    await user.selectOptions(ask, savedJob.model);
    await user.selectOptions(effort, "max");
    expect(api.saveModelRoles).toHaveBeenCalledTimes(1);
    expect(ask).toHaveValue(savedJob.model);
    expect(effort).toHaveValue("max");

    await act(async () => finish(saved));
    expect(api.saveModelRoles).toHaveBeenLastCalledWith({ ask: { model: savedJob.model, effort: "max" } });
    expect(api.saveModelRoles).toHaveBeenCalledTimes(2);
    expect(ask).toHaveValue(savedJob.model);
    expect(effort).toHaveValue("max");
    expect(notify).toHaveBeenCalledTimes(1);
  });

  it("locks submitted controls, preserves a failed edit and guards a dirty collapse", async () => {
    const user = userEvent.setup();
    let fail!: (error: Error) => void;
    api.updateProvider.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
    render(<ModelSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: /^DeepSeek/ });
    await user.click(row);
    const name = screen.getByLabelText("Name");
    await user.clear(name);
    await user.type(name, "Private");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(name).toBeDisabled();
    expect(row).toBeDisabled();
    await act(async () => fail(new Error("Disk full")));
    expect(screen.getByRole("alert")).toHaveTextContent("Disk full");
    expect(name).toBeEnabled();
    expect(name).toHaveValue("Private");
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    await user.click(row);
    expect(confirm).toHaveBeenCalledWith(`Discard unsaved changes to ${deepseek.name}?`);
    expect(row).toHaveAttribute("aria-expanded", "true");
    await user.click(screen.getByRole("button", { name: "Discard" }));
    expect(name).toHaveValue(deepseek.name);
    await user.click(row);
    expect(confirm).toHaveBeenCalledTimes(1);
  });

  it("keeps saved warnings visible and previews jobs affected by removing a model", async () => {
    const checkedAt = "2026-03-02T03:04:05Z";
    const warning = "Tool checks need attention.";
    const checked = { ...deepseek, status: { ...deepseek.status, check: { checkedAt, ok: true, warning, message: "Connected." } } };
    api.modelsOverview.mockResolvedValue(overview({ providers: [checked] }));
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    const badge = await screen.findByText("Connected · warning");
    expect(badge).toHaveClass("is-warning");
    await user.click(badge);
    expect(screen.getByText(warning)).toBeVisible();
    expect(screen.getByText(/Last checked/).querySelector("time")).toHaveAttribute("datetime", checkedAt);
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    await user.click(screen.getByRole("button", { name: `Remove ${deepseek.models[0]!.id}` }));
    expect(confirm).toHaveBeenCalledWith(expect.stringMatching(/Analysis[\s\S]*Ask[\s\S]*Photos/));
    expect(screen.getByLabelText(`Name for ${deepseek.models[0]!.id}`)).toBeVisible();
  });

  it("shows jobs and actual shared-key dependents before removing an account", async () => {
    const origin = { area: "models", providerId: deepseek.id, providerName: deepseek.name };
    api.speechOverview.mockResolvedValue({ providers: [
      { name: "Seminars", sharedFrom: origin },
      { name: "Separate server", sharedFrom: { ...origin, providerId: "different" } },
    ] });
    api.ttsOverview.mockResolvedValue({ providers: [{ name: "Narration", sharedFrom: origin }] });
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: /^DeepSeek/ });
    await user.click(row);
    const confirm = vi.mocked(window.confirm).mockReturnValue(false);
    await user.click(document.querySelector<HTMLButtonElement>(".provider-remove")!);
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
    const prompt = confirm.mock.calls[0]![0];
    for (const job of overview().roles) expect(prompt).toContain(job.label);
    expect(prompt).toContain("Seminars");
    expect(prompt).toContain("Narration");
    expect(prompt).not.toContain("Separate server");
    expect(api.removeProvider).not.toHaveBeenCalled();
  });

  it.each(["automatic recovery", "Retry"])("announces a recovered Ask assignment once after %s", async (path) => {
    const user = userEvent.setup();
    const saved = overview();
    const job = saved.roles.find((item) => item.id === "ask")!;
    job.model = deepseek.models[1]!.ref;
    let recover!: (reply: ModelsOverview) => void;
    api.modelsOverview.mockResolvedValueOnce(overview());
    if (path === "Retry") api.modelsOverview.mockRejectedValueOnce(new Error("Offline"));
    api.modelsOverview.mockReturnValueOnce(new Promise((resolve) => { recover = resolve; }));
    api.saveModelRoles.mockRejectedValueOnce(new ApiRequestError("Response lost.", 502));
    const changed = vi.fn();
    window.addEventListener(MODELS_CHANGED_EVENT, changed);
    try {
      const pane = render(<ModelSettings onNotify={vi.fn()} />);
      const ask = await screen.findByRole("combobox", { name: "Ask" });
      expect(ask).toHaveValue(deepseek.models[0]!.ref);
      await user.selectOptions(ask, job.model);
      if (path === "Retry") await user.click(await screen.findByRole("button", { name: "Retry" }));
      expect(api.modelsOverview).toHaveBeenCalledTimes(path === "Retry" ? 3 : 2);
      expect(changed).not.toHaveBeenCalled();
      pane.unmount();
      await act(async () => recover(saved));
      expect(changed).toHaveBeenCalledOnce();
    } finally {
      window.removeEventListener(MODELS_CHANGED_EVENT, changed);
    }
  });

  it("adopts a failed check after a job save replaces the provider object", async () => {
    const prior = { ok: true, message: "Connected.", warning: null, checkedAt: "2026-01-01T00:00:00Z" };
    const provider = { ...deepseek, status: { ...deepseek.status, check: prior } };
    const initial = overview({ providers: [provider] });
    const saved = structuredClone(initial);
    const job = saved.roles.find((item) => item.id === "ask")!;
    job.model = deepseek.models[1]!.ref;
    api.modelsOverview.mockResolvedValueOnce(initial);
    api.saveModelRoles.mockResolvedValueOnce(saved);
    const check = { ...prior, ok: false, message: "Connection failed." };
    const failed = { ...provider, status: { state: "error" as const, summary: check.message, check } };
    let finish!: () => void;
    api.testProvider.mockReturnValueOnce(new Promise((resolve) => {
      finish = () => resolve({ ...check, available: [], overview: overview({ providers: [failed] }) });
    }));
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: new RegExp(`^${provider.name}`) });
    expect(row).toHaveTextContent("Connected");
    await user.click(row);
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    const ask = screen.getByRole("combobox", { name: "Ask" });
    await user.selectOptions(ask, job.model);
    expect(api.saveModelRoles).toHaveBeenCalledOnce();
    await act(async () => finish());
    expect(ask).toHaveValue(job.model);
    expect(row).toHaveTextContent("Needs attention");
    expect(row).toHaveTextContent(check.message);
  });

  it("keeps per-model tool probes separate from speech checks and preserves the saved connection", async () => {
    const warning = "Only the configured models verified tools.";
    const modelId = deepseek.models[0]!.id;
    const checked = {
      ...deepseek, status: { ...deepseek.status, check: {
        ok: true, message: "Saved connection.", warning, checkedAt: "2026-02-01T00:00:00Z",
      } },
    };
    api.modelsOverview.mockResolvedValue(overview({ providers: [checked] }));
    api.testProvider.mockResolvedValue({
      ok: true, message: "Draft connected.", warning: null, available: [modelId],
      models: { [modelId]: { ok: true, modelId, wireApi: "chat" } },
      probe: { ok: true, wireApi: "chat" }, overview: overview(),
    });
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    const row = await screen.findByRole("button", { name: /^DeepSeek/ });
    await user.click(row);
    await user.type(screen.getByLabelText("Name"), " draft");
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(await screen.findByText(/Draft connected/)).toBeVisible();
    expect(screen.getByText(/Protocol: Chat/)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Discard" }));
    expect(screen.getByText(warning)).toBeVisible();
    expect(within(row).getByText("Connected · warning")).toBeInTheDocument();
    expect(api.updateProvider).not.toHaveBeenCalled();
  });

  it("updates followers and environment provenance from the authoritative job response", async () => {
    const initial = overview();
    const ask = initial.roles.find((role) => role.id === "ask")!;
    const outputs = { ...ask, id: "outputs" as const, label: "Outputs" };
    initial.roles.push(outputs);
    api.modelsOverview.mockResolvedValue(initial);
    api.saveModelRoles.mockResolvedValue(overview({
      fromEnvironment: false,
      providers: [{ ...deepseek, keySource: "saved", name: "Saved account" }],
      roles: initial.roles.map((role) => role === outputs || role === ask ? { ...role, model: "deepseek/deepseek-v4-pro" } : role),
    }));
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    const inherited = await screen.findByRole("combobox", { name: "Outputs" });
    expect(inherited).toHaveValue(ask.model);
    await user.selectOptions(screen.getByRole("combobox", { name: "Ask" }), "deepseek/deepseek-v4-pro");
    expect(inherited).toHaveValue("deepseek/deepseek-v4-pro");
    expect(screen.getByRole("button", { name: /^Saved account/ })).toBeVisible();
    expect(screen.queryByText(/from the backend’s \.env/)).toBeNull();
  });

  it("waits for a pending job before reopening its settings tab", async () => {
    const first = overview();
    const user = userEvent.setup();
    let finish!: (response: ModelsOverview) => void;
    const saved = overview();
    const job = saved.roles.find((item) => item.id === "ask")!;
    job.model = "deepseek/deepseek-v4-pro";
    api.saveModelRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce({ ...saved, roles: [{ ...job, effort: "max" }] });
    api.modelsOverview.mockResolvedValueOnce(first).mockResolvedValue(saved);
    const firstView = render(<ModelSettings onNotify={vi.fn()} />);
    await user.selectOptions(await screen.findByRole("combobox", { name: "Ask" }), job.model);
    firstView.unmount();
    render(<ModelSettings onNotify={vi.fn()} />);
    expect(api.modelsOverview).toHaveBeenCalledTimes(1);
    await act(async () => finish(saved));
    const reopened = await screen.findByRole("combobox", { name: "Ask" });
    expect(reopened).toHaveValue(job.model);
    await user.selectOptions(screen.getByRole("combobox", { name: "Ask thinking effort" }), "max");
    expect(api.saveModelRoles).toHaveBeenLastCalledWith({ [job.id]: { model: job.model, effort: "max" } });
    expect(api.saveModelRoles).toHaveBeenCalledTimes(2);
    expect(reopened).toHaveValue(job.model);
  });

  it("protects an editor across settings navigation and unregisters on discard and unmount", async () => {
    const user = userEvent.setup();
    const view = render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: /^DeepSeek/ }));
    const confirm = vi.mocked(window.confirm).mockReturnValue(false);
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    await user.type(screen.getByLabelText("Name"), " staged");
    expect(confirmDiscardSettingsDrafts()).toBe(false);
    expect(confirm).toHaveBeenCalledWith(`Discard unsaved changes to ${deepseek.name}?`);
    await user.click(screen.getByRole("button", { name: "Discard" }));
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    await user.type(screen.getByLabelText("Name"), " again");
    view.unmount();
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    expect(confirm).toHaveBeenCalledTimes(1);
  });

  it("preserves a concurrent choice when a provider rename returns the old assignment", async () => {
    const user = userEvent.setup();
    const renamed = overview({ providers: [{ ...deepseek, name: "DeepSeek team" }] });
    const saved = overview({ providers: renamed.providers });
    const job = saved.roles.find((item) => item.id === "ask")!;
    job.model = "deepseek/deepseek-v4-pro";
    api.saveModelRoles.mockResolvedValue(saved);
    let finish!: (next: ModelsOverview) => void;
    api.updateProvider.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: /^DeepSeek/ }));
    await user.type(screen.getByLabelText("Name"), " team");
    await user.click(screen.getByRole("button", { name: "Save" }));
    const select = screen.getByRole("combobox", { name: "Ask" });
    await user.selectOptions(select, job.model);
    expect(api.saveModelRoles).not.toHaveBeenCalled();
    expect(select).toHaveValue(job.model);
    await act(async () => finish(renamed));
    expect(api.saveModelRoles).toHaveBeenCalledOnce();
    expect(select).toHaveValue(job.model);
    expect(screen.getByRole("button", { name: /^DeepSeek team/ })).toBeVisible();
  });

  it.each(["Ask", "Outputs"])("keeps both explicit selections when %s is submitted first", async (first) => {
    const user = userEvent.setup();
    const initial = overview();
    const ask = initial.roles.find((job) => job.id === "ask")!;
    const outputs = { ...ask, id: "outputs" as const, label: "Outputs" };
    initial.roles = [ask, outputs];
    const selected = deepseek.models[1]!.ref;
    const updatedAsk = { ...ask, model: selected };
    const updatedOutputs = { ...outputs, model: selected };
    const firstCommit = overview({ roles: first === "Ask" ? [updatedAsk, outputs] : [ask, updatedOutputs] });
    const committed = overview({ roles: [updatedAsk, updatedOutputs] });
    let finish!: (value: ModelsOverview) => void;
    api.modelsOverview.mockResolvedValue(initial);
    api.saveModelRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce(committed)
      .mockResolvedValueOnce(overview({ roles: [{ ...updatedAsk, effort: "max" }, updatedOutputs] }));
    render(<ModelSettings onNotify={vi.fn()} />);
    const selector = await screen.findByRole("combobox", { name: "Ask" });
    const output = screen.getByRole("combobox", { name: "Outputs" });
    await user.selectOptions(first === "Ask" ? selector : output, selected);
    await user.selectOptions(first === "Ask" ? output : selector, selected);
    expect(api.saveModelRoles).toHaveBeenCalledTimes(1);
    expect(selector).toHaveValue(selected);
    expect(output).toHaveValue(selected);
    await act(async () => finish(firstCommit));
    expect(api.saveModelRoles).toHaveBeenCalledTimes(2);
    expect(selector).toHaveValue(selected);
    expect(output).toHaveValue(selected);
    await user.selectOptions(screen.getByRole("combobox", { name: "Ask thinking effort" }), "max");
    expect(api.saveModelRoles).toHaveBeenLastCalledWith({ ask: { model: selected, effort: "max" } });
    expect(selector).toHaveValue(selected);
    expect(output).toHaveValue(selected);
  });

  it.each(["Ask", "Analysis"])("rebases an inherited effort edit while %s is still committing", async (pending) => {
    const user = userEvent.setup();
    const initial = overview();
    const ask = initial.roles.find((job) => job.id === "ask")!;
    const analysis = initial.roles.find((job) => job.id === "analysis")!;
    const outputs = { ...ask, id: "outputs" as const, label: "Outputs" };
    initial.roles = [ask, analysis, outputs];
    const selected = deepseek.models[1]!.ref;
    const afterAsk = overview({ roles: [{ ...ask, model: selected }, analysis, { ...outputs, model: selected }] });
    const afterAnalysis = overview({ roles: afterAsk.roles.map((job) => ({ ...job, model: selected })) });
    const final = overview({ roles: afterAnalysis.roles.map((job) =>
      job.id === outputs.id ? { ...job, effort: "max" } : job,
    ) });
    let finishAsk!: (value: ModelsOverview) => void;
    let finishAnalysis!: (value: ModelsOverview) => void;
    api.modelsOverview.mockResolvedValue(initial);
    api.saveModelRoles.mockReturnValueOnce(new Promise((resolve) => { finishAsk = resolve; }))
      .mockReturnValueOnce(new Promise((resolve) => { finishAnalysis = resolve; }))
      .mockResolvedValueOnce(final);
    render(<ModelSettings onNotify={vi.fn()} />);
    const selector = await screen.findByRole("combobox", { name: ask.label });
    const output = screen.getByRole("combobox", { name: outputs.label });
    const effort = screen.getByRole("combobox", { name: `${outputs.label} thinking effort` });
    await user.selectOptions(selector, selected);
    await user.selectOptions(screen.getByRole("combobox", { name: analysis.label }), selected);
    expect(api.saveModelRoles).toHaveBeenCalledTimes(1);
    if (pending === "Ask") await user.selectOptions(effort, "max");
    await act(async () => finishAsk(afterAsk));
    expect(api.saveModelRoles).toHaveBeenCalledTimes(2);
    expect(api.saveModelRoles).toHaveBeenLastCalledWith({
      [analysis.id]: { model: selected, effort: analysis.effort },
    });
    if (pending === "Analysis") await user.selectOptions(effort, "max");
    expect(api.saveModelRoles).toHaveBeenCalledTimes(2);
    expect(effort).toHaveValue("max");
    expect(output).toHaveValue(selected);
    await act(async () => finishAnalysis(afterAnalysis));
    expect(api.saveModelRoles).toHaveBeenLastCalledWith({
      [outputs.id]: { model: selected, effort: "max" },
    });
    expect(selector).toHaveValue(selected);
    expect(output).toHaveValue(selected);
    expect(effort).toHaveValue("max");
  });

  it.each(["before", "after"])("retries a reopening read when another view commits %s that read returns", async (order) => {
    const saved = overview();
    const other = saved.providers[0]!.models[1]!;
    saved.roles.find((item) => item.id === "ask")!.model = other.ref;
    let read!: (value: ModelsOverview) => void;
    let finish!: (value: ModelsOverview) => void;
    api.modelsOverview.mockResolvedValueOnce(overview())
      .mockReturnValueOnce(new Promise((resolve) => { read = resolve; }))
      .mockResolvedValue(saved);
    api.saveModelRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const first = render(<ModelSettings onNotify={vi.fn()} />);
    const ask = await screen.findByRole("combobox", { name: "Ask" });
    const reopened = render(<ModelSettings onNotify={vi.fn()} />);
    await waitFor(() => expect(api.modelsOverview).toHaveBeenCalledTimes(2));
    await userEvent.selectOptions(ask, other.ref);
    first.unmount();
    if (order === "before") await act(async () => finish(saved));
    await act(async () => read(overview()));
    if (order === "after") {
      expect(within(reopened.container).queryByRole("combobox", { name: "Ask" })).toBeNull();
      await act(async () => finish(saved));
    }
    expect(await within(reopened.container).findByRole("combobox", { name: "Ask" })).toHaveValue(other.ref);
    expect(api.modelsOverview).toHaveBeenCalledTimes(3);
  });

  it("reports a failed assignment while its tab is closed", async () => {
    const notify = vi.fn();
    let fail!: (reason: Error) => void;
    api.saveModelRoles.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
    const view = render(<ModelSettings onNotify={notify} />);
    await userEvent.selectOptions(await screen.findByRole("combobox", { name: "Ask" }), deepseek.models[1]!.ref);
    view.unmount();
    await act(async () => fail(new Error("Job save failed.")));
    expect(notify).toHaveBeenCalledExactlyOnceWith("Job save failed.");
  });

  it("keeps Outputs following the final queued Ask change after reopening between commits", async () => {
    const initial = overview();
    const ask = initial.roles.find((job) => job.id === "ask")!;
    const provider = initial.providers[0]!;
    const middle = provider.models[1]!;
    const last = { ...middle, id: "last", ref: `${provider.id}/last`, label: "Final" };
    const states = (model: string) => overview({
      providers: [{ ...provider, models: [...provider.models, last] }],
      roles: [{ ...ask, model }, { ...ask, id: "outputs", label: "Outputs", model }],
    });
    const start = states(ask.model!);
    const end = states(last.ref);
    api.modelsOverview.mockResolvedValueOnce(start).mockResolvedValue(end);
    let finishFirst!: (next: ModelsOverview) => void;
    let finishLast!: (next: ModelsOverview) => void;
    api.saveModelRoles.mockReturnValueOnce(new Promise((resolve) => { finishFirst = resolve; }))
      .mockReturnValueOnce(new Promise((resolve) => { finishLast = resolve; }));
    const user = userEvent.setup();
    const view = render(<ModelSettings onNotify={vi.fn()} />);
    const select = await screen.findByRole("combobox", { name: "Ask" });
    await user.selectOptions(select, middle.ref);
    await user.selectOptions(select, last.ref);
    await act(async () => finishFirst(states(middle.ref)));
    expect(api.saveModelRoles).toHaveBeenCalledTimes(2);
    view.unmount();
    render(<ModelSettings onNotify={vi.fn()} />);
    expect(api.modelsOverview).toHaveBeenCalledTimes(1);
    await act(async () => finishLast(end));
    expect(await screen.findByRole("combobox", { name: "Outputs" })).toHaveValue(last.ref);
    expect(screen.getByRole("combobox", { name: "Ask" })).toHaveValue(last.ref);
  });

  it("keeps an explicit Outputs pin even when it matches the original inherited selection", async () => {
    const initial = overview();
    const ask = initial.roles.find((job) => job.id === "ask")!;
    const outputs = { ...ask, id: "outputs" as const, label: "Outputs" };
    const newer = deepseek.models[1]!.ref;
    initial.roles = [ask, outputs];
    const following = overview({ roles: initial.roles.map((job) => ({ ...job, model: newer })) });
    let finish!: (next: ModelsOverview) => void;
    api.modelsOverview.mockResolvedValue(initial);
    const pinned = overview({ roles: [{ ...ask, model: newer }, outputs] });
    api.saveModelRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce(pinned);
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.selectOptions(await screen.findByRole("combobox", { name: "Ask" }), newer);
    const output = screen.getByRole("combobox", { name: "Outputs" });
    await user.selectOptions(output, ask.model!);
    expect(api.saveModelRoles).toHaveBeenCalledTimes(1);
    expect(output).toHaveValue(ask.model);
    await act(async () => finish(following));
    expect(api.saveModelRoles).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("combobox", { name: "Ask" })).toHaveValue(newer);
    expect(output).toHaveValue(ask.model);
  });

  it("adopts the default assignment and effort after the first model is added back", async () => {
    const provider = { ...deepseek, models: deepseek.models.slice(0, 1) };
    const model = provider.models[0]!;
    const ask = overview().roles.find((job) => job.id === "ask")!;
    const empty = overview({
      providers: [{ ...provider, models: [] }],
      roles: [{ ...ask, model: null, problem: "Choose a model." }],
    });
    const restored = { ...ask, effort: "off" as const };
    api.modelsOverview.mockResolvedValue(overview({ providers: [provider], roles: [ask] }));
    api.updateProvider.mockResolvedValueOnce(empty)
      .mockResolvedValueOnce(overview({ providers: [provider], roles: [restored] }));
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(provider.name, { selector: "strong" }));
    await user.click(screen.getByRole("button", { name: `Remove ${model.id}` }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    const select = screen.getByRole("combobox", { name: "Ask" });
    expect(select).toHaveValue("");
    await user.type(screen.getByLabelText("Model id to add"), model.id + "{Enter}");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(select).toHaveValue(model.ref);
    const effort = screen.getByRole("combobox", { name: "Ask thinking effort" });
    expect(effort).toBeEnabled();
    expect(effort).toHaveValue(restored.effort);
    expect(screen.queryByText("Choose a model.", { selector: "small" })).toBeNull();
  });

  it("warns about the queued assignment and serializes its commit before directory removal", async () => {
    const fresh = overview({ providers: [{ ...deepseek, models: deepseek.models.slice(0, 1) }] });
    const target = deepseek.models[1]!;
    const stale = overview();
    stale.roles.find((item) => item.id === "ask")!.model = target.ref;
    let finish!: (value: ModelsOverview) => void;
    api.modelsOverview.mockResolvedValueOnce(overview()).mockResolvedValue(fresh);
    api.saveModelRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    api.updateProvider.mockResolvedValue(fresh);
    const notify = vi.fn();
    const user = userEvent.setup();
    render(<ModelSettings onNotify={notify} />);
    await user.click(await screen.findByText(deepseek.name, { selector: "strong" }));
    const ask = screen.getByRole("combobox", { name: "Ask" });
    await user.selectOptions(ask, target.ref);
    await user.click(screen.getByRole("button", { name: `Remove ${target.id}` }));
    expect(window.confirm).toHaveBeenCalledWith(expect.stringContaining("Ask"));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateProvider).not.toHaveBeenCalled();
    expect(ask).toHaveValue(target.ref);
    await act(async () => finish(stale));
    expect(api.updateProvider).toHaveBeenCalledOnce();
    expect(ask).toHaveValue(deepseek.models[0]!.ref);
    expect(screen.getByRole("combobox", { name: "Ask thinking effort" })).toBeEnabled();
    // A later directory commit owns the final selection and notice.
    expect(notify.mock.calls.at(-1)![0]).not.toContain(target.label);
    expect(api.modelsOverview).toHaveBeenCalledOnce();
  });

  it("checks for newly affected jobs again when committing staged removals", async () => {
    const other = deepseek.models[1]!;
    let finish!: (next: ModelsOverview) => void;
    api.saveModelRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(deepseek.name, { selector: "strong" }));
    await user.click(screen.getByRole("button", { name: `Remove ${other.id}` }));
    expect(vi.mocked(window.confirm).mock.calls[0]![0]).not.toContain("Ask");
    await user.selectOptions(screen.getByRole("combobox", { name: "Ask" }), other.ref);
    vi.mocked(window.confirm).mockReturnValue(false);
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(window.confirm).toHaveBeenCalledTimes(1);
    expect(api.updateProvider).not.toHaveBeenCalled();
    const moved = overview();
    moved.roles.find((job) => job.id === "ask")!.model = other.ref;
    await act(async () => finish(moved));
    expect(window.confirm).toHaveBeenLastCalledWith(expect.stringContaining("Ask"));
    expect(api.updateProvider).not.toHaveBeenCalled();
  });

  it("reloads a role pointing outside the current directory without showing a saved notice", async () => {
    const next = overview();
    next.roles.find((item) => item.id === "ask")!.model = "retired/model";
    api.saveModelRoles.mockResolvedValue(next);
    const notify = vi.fn();
    render(<ModelSettings onNotify={notify} />);
    const ask = await screen.findByRole("combobox", { name: "Ask" });
    await userEvent.selectOptions(ask, deepseek.models[1]!.ref);
    await waitFor(() => expect(api.modelsOverview).toHaveBeenCalledTimes(2));
    expect(ask).toHaveValue(deepseek.models[0]!.ref);
    expect(notify).not.toHaveBeenCalled();
  });

  it("waits for a background model deletion before building the next provider draft", async () => {
    const user = userEvent.setup();
    const provider = { ...deepseek, models: deepseek.models.slice(0, 1) };
    const removed = deepseek.models[1]!;
    const committed = overview({ providers: [provider] });
    let finish!: (value: ModelsOverview) => void;
    api.modelsOverview.mockResolvedValueOnce(overview()).mockResolvedValue(committed);
    api.updateProvider.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce(overview({ providers: [{ ...provider, name: "Renamed" }] }));
    const view = render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(provider.name, { selector: "strong" }));
    await user.click(screen.getByRole("button", { name: `Remove ${removed.id}` }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    expect(window.confirm).toHaveBeenLastCalledWith(expect.stringMatching(/saving/i));
    view.unmount();
    await act(async () => { render(<ModelSettings onNotify={vi.fn()} />); });
    expect(api.modelsOverview).toHaveBeenCalledTimes(1);
    await act(async () => finish(committed));
    await user.click(await screen.findByText(provider.name, { selector: "strong" }));
    expect(screen.queryByLabelText(`Name for ${removed.id}`)).toBeNull();
    const name = screen.getByLabelText("Name");
    await user.clear(name);
    await user.type(name, "Renamed");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.updateProvider).toHaveBeenLastCalledWith(provider.id, expect.objectContaining({
      name: "Renamed", models: [expect.objectContaining({ id: provider.models[0]!.id })],
    }));
  });

  it("asks again before saving when a second removal leaves the first model's jobs unassigned", async () => {
    const user = userEvent.setup();
    const [assigned, unused] = deepseek.models;
    const confirm = vi.mocked(window.confirm);
    api.updateProvider.mockResolvedValue(overview({ providers: [{ ...deepseek, models: [] }] }));
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(deepseek.name, { selector: "strong" }));
    await user.click(screen.getByRole("button", { name: `Remove ${assigned!.id}` }));
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining("moves to a remaining model"));
    await user.click(screen.getByRole("button", { name: `Remove ${unused!.id}` }));
    expect(confirm).toHaveBeenCalledTimes(2);
    confirm.mockReturnValueOnce(false);
    const save = screen.getByRole("button", { name: "Save" });
    await user.click(save);
    expect(confirm).toHaveBeenCalledTimes(3);
    const prompt = confirm.mock.calls[2]![0]!;
    expect(prompt).toContain(assigned!.id);
    expect(prompt).toContain("Ask");
    expect(prompt).toContain("unassigned until you add a model");
    expect(api.updateProvider).not.toHaveBeenCalled();
    await user.click(save);
    expect(api.updateProvider).toHaveBeenCalledExactlyOnceWith(deepseek.id, expect.objectContaining({ models: [] }));
  });

  it("keeps an in-progress rename on a refreshed directory without reviving a deleted model", async () => {
    const user = userEvent.setup();
    const provider = { ...deepseek, models: deepseek.models.slice(0, 1) };
    const removed = deepseek.models[1]!;
    const committed = overview({ providers: [provider] });
    let finish!: (value: ModelsOverview) => void;
    api.modelsOverview.mockResolvedValueOnce(overview()).mockResolvedValueOnce(overview()).mockResolvedValue(committed);
    api.updateProvider.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }))
      .mockResolvedValueOnce(overview({ providers: [{ ...provider, name: "Renamed" }] }));
    const first = render(<ModelSettings onNotify={vi.fn()} />);
    const writer = within(first.container);
    await user.click(await writer.findByText(provider.name, { selector: "strong" }));
    await user.click(writer.getByRole("button", { name: `Remove ${removed.id}` }));
    const second = render(<ModelSettings onNotify={vi.fn()} />);
    const reader = within(second.container);
    await user.click(await reader.findByText(provider.name, { selector: "strong" }));
    await user.click(writer.getByRole("button", { name: "Save" }));
    first.unmount();
    const name = reader.getByLabelText("Name");
    await user.clear(name);
    await user.type(name, "Renamed");
    await act(async () => finish(committed));
    expect(name).toHaveValue("Renamed");
    expect(reader.queryByRole("button", { name: `Remove ${removed.id}` })).toBeNull();
    await user.click(reader.getByRole("button", { name: "Save" }));
    expect(api.updateProvider).toHaveBeenLastCalledWith(provider.id, expect.objectContaining({
      name: "Renamed", models: [expect.objectContaining({ id: provider.models[0]!.id })],
    }));
  });

  it.each(["succeeds", "fails"])("checks the committed impact before deleting a model when a pending move %s", async (outcome) => {
    const user = userEvent.setup();
    const [first, second] = deepseek.models;
    const third = { ...first!, id: "third", label: "Third", ref: `${deepseek.id}/third` };
    const provider = { ...deepseek, models: [...deepseek.models, third] };
    const job = overview().roles.find((role) => role.id === "ask")!;
    const initial = overview({ providers: [provider], roles: [{ ...job, model: third.ref }] });
    const moved = overview({ providers: [provider], roles: [{ ...job, model: second!.ref }] });
    const fallback = outcome === "fails" ? first! : second!;
    let finish!: () => void;
    api.modelsOverview.mockResolvedValue(initial);
    api.saveModelRoles.mockReturnValueOnce(new Promise((resolve, reject) => {
      finish = () => {
        if (outcome === "fails") reject(new Error("Assignment rejected."));
        else resolve(moved);
      };
    }));
    api.updateProvider.mockResolvedValue(overview({ roles: [{ ...job, model: fallback.ref }] }));
    const confirm = vi.mocked(window.confirm);
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(provider.name, { selector: "strong" }));
    const ask = screen.getByRole("combobox", { name: job.label });
    await user.selectOptions(ask, second!.ref);
    await user.click(screen.getByRole("button", { name: `Remove ${third.id}` }));
    expect(confirm.mock.calls[0]![0]).not.toContain(job.label);
    const save = screen.getByRole("button", { name: "Save" });
    await user.click(save);
    expect(api.updateProvider).not.toHaveBeenCalled();
    expect(confirm).toHaveBeenCalledTimes(1);

    if (outcome === "fails") confirm.mockReturnValueOnce(false);
    await act(async () => finish());
    if (outcome === "fails") {
      expect(ask).toHaveValue(third.ref);
      const prompt = confirm.mock.calls[1]![0]!;
      expect(prompt).toContain(job.label);
      expect(prompt).toContain("moves to a remaining model");
      expect(prompt).toContain(first!.label);
      expect(api.updateProvider).not.toHaveBeenCalled();
      await user.click(save);
      expect(confirm).toHaveBeenCalledTimes(3);
    } else {
      expect(confirm).toHaveBeenCalledTimes(1);
    }
    expect(api.updateProvider).toHaveBeenCalledExactlyOnceWith(provider.id, expect.objectContaining({
      models: [expect.objectContaining({ id: first!.id }), expect.objectContaining({ id: second!.id })],
    }));
    expect(ask).toHaveValue(fallback.ref);
  });

  it("leaves a confirmed provider deletion running and reports a rejection after navigation", async () => {
    const user = userEvent.setup();
    const notify = vi.fn();
    let fail!: (reason: Error) => void;
    api.speechOverview.mockResolvedValue({ providers: [] });
    api.ttsOverview.mockResolvedValue({ providers: [] });
    api.removeProvider.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
    const view = render(<ModelSettings onNotify={notify} />);
    await user.click(await screen.findByText(deepseek.name, { selector: "strong" }));
    await user.click(document.querySelector<HTMLButtonElement>(".provider-remove")!);
    await waitFor(() => expect(api.removeProvider).toHaveBeenCalledExactlyOnceWith(deepseek.id));
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    const warning = vi.mocked(window.confirm).mock.calls.at(-1)![0]!;
    expect(warning).toContain(`${deepseek.name} is still being removed.`);
    expect(warning).not.toMatch(/discard/i);
    view.unmount();
    await act(async () => fail(new Error("Removal was rejected.")));
    expect(notify).toHaveBeenCalledExactlyOnceWith("Removal was rejected.");
    expect(confirmDiscardSettingsDrafts()).toBe(true);
  });

  it("cancels an unconfirmed removal when its editor closes during the key-sharing check", async () => {
    const user = userEvent.setup();
    let finish!: (response: { providers: [] }) => void;
    api.speechOverview.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    api.ttsOverview.mockResolvedValue({ providers: [] });
    const view = render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(deepseek.name, { selector: "strong" }));
    await user.click(document.querySelector<HTMLButtonElement>(".provider-remove")!);
    expect(api.speechOverview).toHaveBeenCalledOnce();
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    view.unmount();
    await act(async () => finish({ providers: [] }));
    expect(window.confirm).not.toHaveBeenCalled();
    expect(api.removeProvider).not.toHaveBeenCalled();
  });

  it("cancels removal before confirmation when the tab closes during a pending job save", async () => {
    const user = userEvent.setup();
    const notify = vi.fn();
    let finish!: (next: ModelsOverview) => void;
    api.speechOverview.mockResolvedValue({ providers: [] });
    api.ttsOverview.mockResolvedValue({ providers: [] });
    api.saveModelRoles.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const view = render(<ModelSettings onNotify={notify} />);
    await user.click(await screen.findByText(deepseek.name, { selector: "strong" }));
    await user.selectOptions(screen.getByRole("combobox", { name: "Ask" }), deepseek.models[1]!.ref);
    await user.click(document.querySelector<HTMLButtonElement>(".provider-remove")!);
    expect(window.confirm).not.toHaveBeenCalled();
    view.unmount();
    await act(async () => finish(overview()));
    expect(window.confirm).not.toHaveBeenCalled();
    expect(api.removeProvider).not.toHaveBeenCalled();
  });

  it("waits for a failed reassignment before showing the jobs affected by deleting the provider", async () => {
    const user = userEvent.setup();
    const provider = overview().providers[0]!;
    const ask = overview().roles.find((job) => job.id === "ask")!;
    const target = { ...provider.models[0]!, id: "first", ref: "other/first", label: "First" };
    const remaining = { ...provider, id: "other", name: "Other", models: [target] };
    let fail!: (reason: Error) => void;
    api.modelsOverview.mockResolvedValue(overview({ providers: [provider, remaining], roles: [ask] }));
    api.speechOverview.mockResolvedValue({ providers: [] });
    api.ttsOverview.mockResolvedValue({ providers: [] });
    api.saveModelRoles.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
    const confirm = vi.mocked(window.confirm).mockReturnValue(false);
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(provider.name, { selector: "strong" }));
    await user.selectOptions(screen.getByRole("combobox", { name: ask.label }), target.ref);
    await user.click(document.querySelector<HTMLButtonElement>(".provider-remove")!);
    expect(confirm).not.toHaveBeenCalled();
    expect(api.removeProvider).not.toHaveBeenCalled();
    await act(async () => fail(new Error("Move rejected.")));
    expect(confirm).toHaveBeenCalledOnce();
    const warning = confirm.mock.calls[0]![0]!;
    expect(warning).toContain(ask.label);
    expect(warning).toContain(target.label);
    expect(api.removeProvider).not.toHaveBeenCalled();
  });

  it("tracks guard identity, unsaved edits and active saves without prompting", () => {
    const initial = snapshotSettingsGuardState();
    let result: SettingsDirtyGuardResult = null;
    const owner = () => result;
    const release = registerSettingsDirtyGuard(owner);
    try {
      const clean = snapshotSettingsGuardState();
      expect(clean).not.toBe(initial);
      expect(snapshotSettingsGuardState()).toBe(clean);
      result = "Discard provider changes?";
      const dirty = snapshotSettingsGuardState();
      expect(dirty).not.toBe(clean);
      result = { message: "Updating provider", saving: false };
      const draft = snapshotSettingsGuardState();
      expect(draft).not.toBe(dirty);
      result.saving = true;
      expect(snapshotSettingsGuardState()).not.toBe(draft);
      result = null;
      expect(snapshotSettingsGuardState()).toBe(clean);
      release();
      const removed = snapshotSettingsGuardState();
      expect(removed).not.toBe(initial);
      release();
      expect(snapshotSettingsGuardState()).toBe(removed);
      const unregister = registerSettingsDirtyGuard(owner);
      try {
        expect(snapshotSettingsGuardState()).not.toBe(clean);
      } finally {
        unregister();
      }
      expect(window.confirm).not.toHaveBeenCalled();
    } finally {
      release();
    }
  });

  it("changes the settings guard snapshot when a button stages model removal", async () => {
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(deepseek.name, { selector: "strong" }));
    const clean = snapshotSettingsGuardState();
    await user.click(screen.getByRole("button", { name: `Remove ${deepseek.models[1]!.id}` }));
    const dirty = snapshotSettingsGuardState();
    expect(dirty).not.toBe(clean);
    expect(snapshotSettingsGuardState()).toBe(dirty);
    await user.click(screen.getByRole("button", { name: "Discard" }));
    expect(snapshotSettingsGuardState()).not.toBe(dirty);
    expect(window.confirm).toHaveBeenCalledOnce();
  });

  it.each(["lost response", "recovery unavailable", "validation error"])(
    "protects the inherited model in a queued effort edit after a %s",
    async (outcome) => {
      const initial = overview();
      const ask = initial.roles.find((job) => job.id === "ask")!;
      const outputs = { ...ask, id: "outputs" as const, label: "Outputs" };
      initial.roles = [ask, outputs];
      const target = deepseek.models[1]!.ref;
      const applied = overview({ roles: initial.roles.map((job) => ({ ...job, model: target })) });
      const server = outcome === "validation error" ? initial : applied;
      const updated = overview({ roles: server.roles.map((item) =>
        item.id === outputs.id ? { ...item, effort: "max" } : item,
      ) });
      let fail!: (reason: Error) => void;
      api.modelsOverview.mockResolvedValueOnce(initial).mockResolvedValue(server);
      if (outcome === "recovery unavailable") {
        api.modelsOverview.mockRejectedValueOnce(new Error("Offline"));
      }
      api.saveModelRoles.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }))
        .mockResolvedValueOnce(updated);
      const notify = vi.fn();
      render(<ModelSettings onNotify={notify} />);
      const user = userEvent.setup();
      const selector = await screen.findByRole("combobox", { name: ask.label });
      const output = screen.getByRole("combobox", { name: outputs.label });
      const effort = screen.getByRole("combobox", { name: `${outputs.label} thinking effort` });
      await user.selectOptions(selector, target);
      await user.selectOptions(effort, "max");
      expect(api.saveModelRoles).toHaveBeenCalledTimes(1);
      const failure = outcome === "validation error" ? new ApiRequestError("Choice rejected.", 422)
        : outcome === "lost response" ? new TypeError("Response lost.") : new ApiRequestError("Unable to respond.", 503);
      await act(async () => fail(failure));
      if (outcome === "recovery unavailable") {
        expect(notify).toHaveBeenCalledWith(expect.stringMatching(/previous save may have succeeded/i));
        expect(api.modelsOverview).toHaveBeenCalledTimes(2);
        expect(api.saveModelRoles).toHaveBeenCalledTimes(1);
        expect(effort).toBeDisabled();
        await user.click(screen.getByRole("button", { name: "Retry" }));
        expect(effort).toBeEnabled();
        await user.selectOptions(effort, "max");
        expect(api.modelsOverview).toHaveBeenCalledTimes(3);
      } else {
        expect(api.modelsOverview).toHaveBeenCalledTimes(outcome === "validation error" ? 1 : 2);
      }
      const model = server.roles[1]!.model;
      expect(api.saveModelRoles).toHaveBeenCalledTimes(2);
      expect(api.saveModelRoles).toHaveBeenLastCalledWith({
        [outputs.id]: { model, effort: "max" },
      });
      expect(selector).toHaveValue(model);
      expect(output).toHaveValue(model);
      expect(effort).toHaveValue("max");
    },
  );

  it("blocks a destructive save if the previous assignment cannot be verified", async () => {
    const initial = overview();
    const selected = deepseek.models[1]!;
    const saved = overview();
    saved.roles.find((job) => job.id === "ask")!.model = selected.ref;
    api.modelsOverview.mockResolvedValueOnce(initial)
      .mockRejectedValueOnce(new Error("Offline")).mockResolvedValueOnce(saved);
    let reject!: (reason: Error) => void;
    api.saveModelRoles.mockReturnValueOnce(new Promise((_, fail) => { reject = fail; }));
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(deepseek.name, { selector: "strong" }));
    const selector = screen.getByRole("combobox", { name: "Ask" });
    await user.click(screen.getByRole("button", { name: `Remove ${selected.id}` }));
    expect(window.confirm).toHaveBeenCalledTimes(1);
    const save = screen.getByRole("button", { name: "Save" });
    await user.selectOptions(selector, selected.ref);
    await user.click(save);
    await act(async () => reject(new Error("Reply lost.")));
    expect(screen.getByRole("button", { name: "Retry" }).closest('[role="alert"]')).toHaveTextContent(/previous save may have succeeded/i);
    expect(window.confirm).toHaveBeenCalledTimes(1);
    expect(api.updateProvider).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    vi.mocked(window.confirm).mockReturnValueOnce(false);
    await user.click(save);
    expect(window.confirm).toHaveBeenLastCalledWith(expect.stringContaining("Ask"));
    expect(selector).toHaveValue(selected.ref);
    expect(api.updateProvider).not.toHaveBeenCalled();
  });

  it("changes the guard snapshot on a second edit while the editor is dirty", async () => {
    const user = userEvent.setup();
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(deepseek.name, { selector: "strong" }));
    await user.type(screen.getByLabelText("Name"), " team");
    const renamed = snapshotSettingsGuardState();
    await user.click(screen.getByRole("button", { name: `Remove ${deepseek.models[1]!.id}` }));
    expect(snapshotSettingsGuardState()).not.toBe(renamed);
  });

  it.each(["add", "remove"])("rebases a rename after discarding a lost model %s reply", async (operation) => {
    const user = userEvent.setup();
    const extra = { ...deepseek.models[1]!, id: "extra", ref: `${deepseek.id}/extra`, label: "extra" };
    const expanded = { ...deepseek, models: [...deepseek.models, extra] };
    const before = operation === "add" ? deepseek : expanded;
    const committed = operation === "add" ? expanded : deepseek;
    const renamed = { ...committed, name: "Team" };
    let recover!: (value: ModelsOverview) => void;
    api.modelsOverview.mockResolvedValueOnce(overview({ providers: [before] }))
      .mockReturnValueOnce(new Promise((resolve) => { recover = resolve; }));
    api.updateProvider.mockRejectedValueOnce(new TypeError("Reply lost."))
      .mockResolvedValueOnce(overview({ providers: [renamed] }));
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(before.name, { selector: "strong" }));
    if (operation === "add") {
      await user.type(screen.getByLabelText("Model id to add"), extra.id + "{Enter}");
    } else {
      await user.click(screen.getByRole("button", { name: `Remove ${extra.id}` }));
    }
    const save = screen.getByRole("button", { name: "Save" });
    await user.click(save);
    expect(api.modelsOverview).toHaveBeenCalledTimes(2);
    await user.click(screen.getByRole("button", { name: "Discard" }));
    const name = screen.getByLabelText("Name");
    await user.clear(name);
    await user.type(name, renamed.name);
    await user.click(save);
    expect(api.updateProvider).toHaveBeenCalledOnce();
    await act(async () => recover(overview({ providers: [committed] })));
    expect(api.updateProvider).toHaveBeenCalledTimes(2);
    const submitted = api.updateProvider.mock.calls[1]![1];
    expect(submitted.name).toBe(renamed.name);
    expect(submitted.models.map((model: { id: string }) => model.id)).toEqual(committed.models.map((model) => model.id));
  });

  it.each(["address", "models"])("stops a queued edit if the recovered %s conflicts", async (conflict) => {
    const user = userEvent.setup();
    const recovered = conflict === "address"
      ? { ...deepseek, baseUrl: "https://other.example" }
      : { ...deepseek, models: [...deepseek.models, { ...deepseek.models[1]!, id: "extra", ref: `${deepseek.id}/extra` }] };
    let recover!: (value: ModelsOverview) => void;
    api.modelsOverview.mockResolvedValueOnce(overview())
      .mockReturnValueOnce(new Promise((resolve) => { recover = resolve; }));
    api.saveModelRoles.mockRejectedValueOnce(new TypeError("Reply lost."));
    render(<ModelSettings onNotify={vi.fn()} />);
    await user.click(await screen.findByText(deepseek.name, { selector: "strong" }));
    if (conflict === "address") {
      await user.click(screen.getByRole("button", { name: "Replace" }));
      const key = screen.getByPlaceholderText("Paste your key");
      await user.type(key, "replacement");
    } else {
      await user.click(screen.getByRole("button", { name: `Remove ${deepseek.models[1]!.id}` }));
    }
    const job = screen.getByRole("combobox", { name: "Ask" });
    await user.selectOptions(job, deepseek.models[1]!.ref);
    const save = screen.getByRole("button", { name: "Save" });
    await user.click(save);
    await act(async () => recover(overview({ providers: [recovered] })));
    expect(screen.getByRole("alert")).toHaveTextContent(/review the saved provider/i);
    expect(api.updateProvider).not.toHaveBeenCalled();
  });
});
