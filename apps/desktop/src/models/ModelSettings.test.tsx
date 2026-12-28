import type { ModelProvider, ModelsOverview } from "@gunther/contracts";
import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ModelSettings } from "./ModelSettings";

const api = vi.hoisted(() => ({
  modelsOverview: vi.fn(),
  saveModelRoles: vi.fn(),
  addProvider: vi.fn(),
  updateProvider: vi.fn(),
  removeProvider: vi.fn(),
  testProvider: vi.fn(),
}));
vi.mock("../api", () => ({ knowledgeApi: api }));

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
  beforeEach(() => {
    Object.values(api).forEach((mock) => mock.mockReset());
    api.modelsOverview.mockResolvedValue(overview());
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
    await userEvent.type(key, "{Enter}");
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
    await userEvent.click(await screen.findByRole("button", { name: /Add provider/ }));
    await userEvent.click(screen.getByRole("button", { name: "Kimi" }));
    expect(api.addProvider).toHaveBeenCalledWith({ kind: "kimi" });
    expect(await screen.findByRole("button", { name: /^Kimi/ })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByPlaceholderText("Paste your key")).toBeInTheDocument();
  });
});
