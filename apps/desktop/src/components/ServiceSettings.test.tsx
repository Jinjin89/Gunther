import type { ServiceField, ServiceSettings as Service } from "@gunther/contracts";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { announceModelsChanged, confirmDiscardSettingsDrafts, snapshotSettingsGuardState } from "../models/askModel";
import { fieldProblem, ServiceSettings } from "./ServiceSettings";

const api = vi.hoisted(() => ({ serviceSettings: vi.fn(), saveServiceSettings: vi.fn(), testServiceSettings: vi.fn() }));
vi.mock("../api", () => ({ knowledgeApi: api }));

const field = (overrides: Partial<ServiceField> & Pick<ServiceField, "key" | "label" | "kind">): ServiceField => ({
  help: "", placeholder: "", options: [], min: null, max: null, step: null, required: false, pattern: null,
  patternMessage: "", shownWhen: null, value: null, default: null, isSet: false, hint: null, source: "default",
  envVar: overrides.key.toUpperCase(), ...overrides,
});

const languageModel = (overrides: Partial<Service> = {}, key: Partial<ServiceField> = {}): Service => ({
  id: "language_model",
  title: "Language model",
  description: "Reads what you capture.",
  note: "",
  canTest: true,
  status: { state: "not_configured", summary: "No key yet.", checkedAt: null, check: null },
  fields: [
    field({ key: "llm_provider", label: "Provider", kind: "select", value: "deepseek", options: [
      { value: "deepseek", label: "DeepSeek", description: "", presets: { llm_base_url: "https://api.deepseek.com", llm_model: "deepseek-v4-flash" } },
      { value: "openai", label: "OpenAI", description: "", presets: { llm_base_url: "https://api.openai.com/v1", llm_model: "gpt-5.6" } },
      { value: "compatible", label: "Other", description: "Any OpenAI-compatible endpoint", presets: {} },
    ] }),
    field({ key: "llm_api_key", label: "API key", kind: "secret", ...key }),
    field({ key: "llm_base_url", label: "Base URL", kind: "url", required: true, value: "https://api.deepseek.com" }),
    field({ key: "llm_model", label: "Model", kind: "text", required: true, value: "deepseek-v4-flash", pattern: "[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}", patternMessage: "Use the model's id, without spaces." }),
  ],
  ...overrides,
});

const transcription: Service = {
  id: "transcription",
  title: "Transcription",
  description: "Turns speech into words while you record.",
  note: "",
  canTest: true,
  status: { state: "error", summary: "OpenAI is chosen, but OpenAI has no API key.", checkedAt: null, check: null },
  fields: [
    field({ key: "stt_provider", label: "Engine", kind: "select", value: "openai", options: [
      { value: "auto", label: "Automatic", description: "", presets: {} },
      { value: "sensevoice", label: "SenseVoice", description: "Private, on this device", presets: {} },
      { value: "openai", label: "OpenAI", description: "", presets: {} },
    ] }),
    field({ key: "sensevoice_url", label: "SenseVoice address", kind: "url", required: true, value: "http://127.0.0.1:8765", shownWhen: { key: "stt_provider", values: ["auto", "sensevoice"] } }),
  ],
};

const open = async (title: string) => {
  await userEvent.click(await screen.findByRole("button", { name: new RegExp(title) }));
};

describe("ServiceSettings", () => {
  beforeEach(() => {
    Object.values(api).forEach((mock) => mock.mockReset());
    api.serviceSettings.mockResolvedValue({ persisted: true, services: [languageModel(), transcription] });
  });

  it("lists each service with its status", async () => {
    render(<ServiceSettings onNotify={vi.fn()} />);
    const model = await screen.findByRole("button", { name: /Language model/ });
    expect(within(model).getByText("Not set up")).toBeInTheDocument();
    expect(within(screen.getByRole("button", { name: /Transcription/ })).getByText("Needs attention")).toBeInTheDocument();
    expect(model).toHaveAttribute("aria-expanded", "false");
  });

  it("fills a provider's defaults, masks the key, and saves only what changed", async () => {
    const onNotify = vi.fn();
    const saved = languageModel({ status: { state: "configured", summary: "OpenAI · gpt-5.6", checkedAt: null, check: null } }, { isSet: true, hint: "1234" });
    api.saveServiceSettings.mockResolvedValue(saved);
    api.testServiceSettings.mockResolvedValue({ ok: true, message: "Connected. gpt-5.6 is available.", warning: null, checkedAt: "2026-09-29T10:00:00Z", service: { ...saved, status: { ...saved.status, checkedAt: "2026-09-29T10:00:00Z", check: { ok: true, message: "Connected.", warning: null } } } });
    render(<ServiceSettings onNotify={onNotify} />);
    await open("Language model");

    await userEvent.click(screen.getByRole("radio", { name: "OpenAI" }));
    expect(screen.getByLabelText("Base URL")).toHaveValue("https://api.openai.com/v1");
    expect(screen.getByLabelText("Model")).toHaveValue("gpt-5.6");

    const key = screen.getByLabelText("API key");
    expect(key).toHaveAttribute("type", "password");
    await userEvent.type(key, "sk-secret-000000001234");
    await userEvent.click(screen.getByRole("button", { name: "Show API key" }));
    expect(key).toHaveAttribute("type", "text");

    const checked = { ...saved, status: { ...saved.status, checkedAt: "2026-09-29T10:00:00Z", check: { ok: true, message: "Connected.", warning: null } } };
    api.serviceSettings.mockResolvedValue({ persisted: true, services: [checked, transcription] });
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(api.saveServiceSettings).toHaveBeenCalledWith("language_model", {
      llm_provider: "openai",
      llm_base_url: "https://api.openai.com/v1",
      llm_model: "gpt-5.6",
      llm_api_key: "sk-secret-000000001234",
    });
    // What was saved is tested right away, and its status follows.
    await waitFor(() => expect(api.testServiceSettings).toHaveBeenCalledWith("language_model", {}));
    expect(await screen.findByText("Connected. gpt-5.6 is available.")).toBeInTheDocument();
    expect(within(screen.getByRole("button", { name: /Language model/ })).getByText("Connected")).toBeInTheDocument();
    expect(screen.getByText("•••• 1234")).toBeInTheDocument();
    expect(onNotify).toHaveBeenCalledWith("Language model saved.");
  });

  it.each(["Save", "Discard"])("ends secret replacement and hides the next edit on %s with the same saved hint", async (action) => {
    const model = languageModel({ canTest: false }, { isSet: true, hint: "1234" });
    api.serviceSettings.mockResolvedValue({ persisted: true, services: [model] });
    api.saveServiceSettings.mockResolvedValue(model);
    const notify = vi.fn();
    const user = userEvent.setup();
    render(<ServiceSettings onNotify={notify} />);
    await open("Language model");
    await user.click(screen.getByRole("button", { name: "Replace" }));
    const key = screen.getByLabelText("API key");
    await user.type(key, "replacement-ending-in-1234");
    await user.click(screen.getByRole("button", { name: "Show API key" }));
    expect(key).toHaveAttribute("type", "text");
    await user.click(screen.getByRole("button", { name: action }));
    expect(await screen.findByText("•••• 1234")).toBeVisible();
    expect(screen.queryByLabelText("API key")).toBeNull();
    expect(screen.queryByDisplayValue("replacement-ending-in-1234")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Replace" }));
    expect(screen.getByLabelText("API key")).toHaveAttribute("type", "password");
    expect(screen.getByLabelText("API key")).toHaveValue("");
    expect(api.saveServiceSettings).toHaveBeenCalledTimes(action === "Save" ? 1 : 0);
  });

  it("keeps edits and the active secret replacement made while saving and tests only a clean save", async () => {
    const saved = languageModel({ status: { state: "configured", summary: "Configured", checkedAt: null, check: null } });
    let finish!: (value: Service) => void;
    api.saveServiceSettings.mockReturnValueOnce(new Promise<Service>((resolve) => { finish = resolve; }));
    const user = userEvent.setup();
    render(<ServiceSettings onNotify={vi.fn()} />);
    await open("Language model");
    const key = screen.getByLabelText("API key");
    const model = screen.getByLabelText("Model");
    await user.type(key, "submitted");
    await user.type(model, "-first");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.saveServiceSettings).toHaveBeenCalledWith("language_model", {
      llm_api_key: "submitted", llm_model: "deepseek-v4-flash-first",
    });
    await user.type(key, "-second");
    await user.type(model, "-second");
    await act(async () => finish(saved));
    expect(key).toHaveValue("submitted-second");
    expect(model).toHaveValue("deepseek-v4-flash-first-second");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    expect(api.testServiceSettings).not.toHaveBeenCalled();
  });

  it("removes only unchanged submissions when a field was restored during Save", async () => {
    const saved = languageModel({ canTest: false });
    saved.fields = saved.fields.map((item) => item.key === "llm_model" ? { ...item, value: "new-model" } : item);
    let finish!: (value: Service) => void;
    api.saveServiceSettings.mockReturnValueOnce(new Promise<Service>((resolve) => { finish = resolve; }));
    const user = userEvent.setup();
    render(<ServiceSettings onNotify={vi.fn()} />);
    await open("Language model");
    const model = screen.getByLabelText("Model");
    fireEvent.change(model, { target: { value: "new-model" } });
    await user.type(screen.getByLabelText("API key"), "submitted");
    await user.click(screen.getByRole("button", { name: "Save" }));
    fireEvent.change(model, { target: { value: "deepseek-v4-flash" } });
    api.serviceSettings.mockResolvedValue({ persisted: true, services: [saved] });
    await act(async () => finish(saved));
    expect(model).toHaveValue("deepseek-v4-flash");
    expect(screen.getByLabelText("API key")).toHaveValue("");
    api.saveServiceSettings.mockResolvedValue(saved);
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(api.saveServiceSettings).toHaveBeenLastCalledWith("language_model", { llm_model: "deepseek-v4-flash" });
  });

  it.each(["success", "error"])("ignores a late connection test %s after Discard", async (outcome) => {
    let finish!: () => void;
    api.testServiceSettings.mockReturnValueOnce(new Promise((resolve, reject) => {
      finish = () => outcome === "success"
        ? resolve({ ok: true, message: "Old result", service: languageModel() })
        : reject(new Error("Old result"));
    }));
    const user = userEvent.setup();
    render(<ServiceSettings onNotify={vi.fn()} />);
    await open("Language model");
    await user.type(screen.getByLabelText("API key"), "temporary");
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    await user.click(screen.getByRole("button", { name: "Discard" }));
    await act(async () => finish());
    expect(screen.queryByText("Old result")).toBeNull();
    expect(screen.getByRole("button", { name: "Test connection" })).toBeEnabled();
    expect(screen.getByLabelText("API key")).toHaveValue("");
  });

  it("checks first when closing a dirty service or opening a different one", async () => {
    const user = userEvent.setup();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    render(<ServiceSettings onNotify={vi.fn()} />);
    await open("Language model");
    await user.type(screen.getByLabelText("API key"), "draft");
    await open("Language model");
    await open("Transcription");
    expect(confirm).toHaveBeenCalledTimes(2);
    expect(confirm).toHaveBeenCalledWith("Discard unsaved changes to Language model?");
    expect(screen.getByLabelText("API key")).toHaveValue("draft");
    confirm.mockReturnValue(true);
    await open("Transcription");
    expect(screen.queryByLabelText("API key")).toBeNull();
    expect(screen.getByRole("button", { name: /Transcription/ })).toHaveAttribute("aria-expanded", "true");
  });

  it("warns about the pending save and reports its failure after the card closes", async () => {
    let fail!: (reason: Error) => void;
    api.saveServiceSettings.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
    const notify = vi.fn();
    const user = userEvent.setup();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    render(<ServiceSettings onNotify={notify} />);
    await open("Language model");
    await user.type(screen.getByLabelText("API key"), "draft");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await open("Language model");
    expect(confirm).toHaveBeenCalledWith(expect.stringMatching(/Language model.*saving/i));
    expect(screen.queryByLabelText("API key")).toBeNull();
    await act(async () => fail(new Error("Save failed.")));
    expect(notify).toHaveBeenCalledWith("Save failed.");
  });

  it("keeps a typed model the user chose when the provider changes", async () => {
    render(<ServiceSettings onNotify={vi.fn()} />);
    await open("Language model");
    const model = screen.getByLabelText("Model");
    await userEvent.clear(model);
    await userEvent.type(model, "my-own-model");
    await userEvent.click(screen.getByRole("radio", { name: "Other" }));
    await userEvent.click(screen.getByRole("radio", { name: "OpenAI" }));
    expect(model).toHaveValue("my-own-model");
  });

  it("refuses values that cannot work before anything is sent", async () => {
    render(<ServiceSettings onNotify={vi.fn()} />);
    await open("Language model");
    const url = screen.getByLabelText("Base URL");
    await userEvent.clear(url);
    await userEvent.type(url, "api.deepseek.com");
    expect(screen.getByText("Use a full address starting with http:// or https://.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Test connection" })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(api.saveServiceSettings).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(url).toHaveValue("https://api.deepseek.com");
  });

  it("tests unsaved values and shows why a connection failed", async () => {
    api.testServiceSettings.mockResolvedValue({ ok: false, message: "The service did not accept this API key.", warning: null, checkedAt: "2026-09-29T10:00:00Z", service: languageModel() });
    render(<ServiceSettings onNotify={vi.fn()} />);
    await open("Language model");
    await userEvent.type(screen.getByLabelText("API key"), "sk-wrong-00000000");
    await userEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(api.testServiceSettings).toHaveBeenCalledWith("language_model", { llm_api_key: "sk-wrong-00000000" });
    expect(await screen.findByRole("alert")).toHaveTextContent("The service did not accept this API key.");
    expect(api.saveServiceSettings).not.toHaveBeenCalled();
  });

  it("updates the discard guard when a saved key is removed from an already dirty service", async () => {
    const search: Service = {
      id: "web_search", title: "Web search", description: "", note: "", canTest: false,
      status: { state: "configured", summary: "Configured", checkedAt: null, check: null },
      fields: [
        field({ key: "tavily_api_key", label: "Tavily API key", kind: "secret", isSet: true, hint: "1234", source: "saved" }),
        field({ key: "web_search_depth", label: "Depth", kind: "select", value: "basic", options: [
          { value: "basic", label: "Basic", description: "", presets: {} },
          { value: "advanced", label: "Advanced", description: "", presets: {} },
        ] }),
      ],
    };
    api.serviceSettings.mockResolvedValue({ persisted: true, services: [search] });
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(true).mockReturnValue(false);
    const onNotify = vi.fn();
    const { rerender } = render(<ServiceSettings onNotify={onNotify} />);
    await open("Web search");
    await userEvent.click(screen.getByRole("radio", { name: "Advanced" }));
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    const confirmed = snapshotSettingsGuardState();

    rerender(<ServiceSettings onNotify={onNotify} />);
    expect(snapshotSettingsGuardState()).toBe(confirmed);
    expect(confirm).toHaveBeenCalledTimes(1);

    await userEvent.click(screen.getByRole("button", { name: "Remove" }));
    expect(snapshotSettingsGuardState()).not.toBe(confirmed);
    expect(confirmDiscardSettingsDrafts()).toBe(false);
    expect(screen.getByText("Removed when you save")).toBeInTheDocument();
  });

  it("replaces or removes a saved key without ever showing it", async () => {
    api.serviceSettings.mockResolvedValue({ persisted: true, services: [languageModel({}, { isSet: true, hint: "1234", source: "environment" })] });
    api.saveServiceSettings.mockResolvedValue(languageModel());
    render(<ServiceSettings onNotify={vi.fn()} />);
    await open("Language model");
    expect(screen.getByText("•••• 1234")).toBeInTheDocument();
    expect(screen.getByText("from .env")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Remove" }));
    expect(screen.getByText("Removed when you save")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(api.saveServiceSettings).toHaveBeenCalledWith("language_model", { llm_api_key: "" });
  });

  it("shows fields only for the engine that uses them", async () => {
    render(<ServiceSettings onNotify={vi.fn()} />);
    await open("Transcription");
    expect(screen.queryByLabelText("SenseVoice address")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("radio", { name: "SenseVoice" }));
    expect(screen.getByLabelText("SenseVoice address")).toHaveValue("http://127.0.0.1:8765");
    expect(screen.getByText("Private, on this device")).toBeInTheDocument();
  });

  it.each(["older data", "older error"])("keeps the newest saved limit when a delayed refresh returns %s", async (outcome) => {
    const search = (value: number): Service => languageModel({
      id: "search", title: "Search", canTest: false,
      fields: [field({ key: "max_results", label: "Results per search", kind: "number", value })],
    });
    const list = (value: number) => ({ persisted: true, services: [search(value)] });
    let settleOlder!: () => void;
    api.serviceSettings.mockResolvedValueOnce(list(3)).mockReturnValueOnce(new Promise((resolve, reject) => {
      settleOlder = () => outcome === "older data" ? resolve(list(5)) : reject(new Error("Stale read failed."));
    })).mockResolvedValueOnce(list(8));
    api.saveServiceSettings.mockImplementation(async (_id: string, draft: { max_results: number }) => search(draft.max_results));
    const user = userEvent.setup();
    render(<ServiceSettings onNotify={vi.fn()} />);
    await open("Search");
    const limit = screen.getByRole("spinbutton", { name: "Results per search" });
    const save = screen.getByRole("button", { name: "Save" });
    for (const value of [5, 8]) {
      fireEvent.change(limit, { target: { value: String(value) } });
      await user.click(save);
      expect(api.saveServiceSettings).toHaveBeenLastCalledWith("search", { max_results: value });
      await waitFor(() => expect(save).toBeDisabled());
    }
    expect(api.serviceSettings).toHaveBeenCalledTimes(3);
    expect(limit).toHaveValue(8);
    await act(async () => settleOlder());
    expect(limit).toHaveValue(8);
    expect(screen.queryByText("Unavailable")).toBeNull();
  });

  it("clears an unavailable notice when the next service list loads", async () => {
    api.serviceSettings.mockRejectedValueOnce(new Error("Service offline."));
    render(<ServiceSettings onNotify={vi.fn()} />);
    expect(await screen.findByText("Service offline.")).toBeVisible();
    act(() => announceModelsChanged());
    expect(await screen.findByRole("button", { name: /Language model/ })).toBeVisible();
    expect(screen.queryByText("Unavailable")).toBeNull();
    expect(screen.queryByText("Service offline.")).toBeNull();
  });

  it("says when the service cannot be reached", async () => {
    api.serviceSettings.mockRejectedValue(new Error("Gunther’s local service isn’t responding."));
    render(<ServiceSettings onNotify={vi.fn()} />);
    expect(await screen.findByText("Gunther’s local service isn’t responding.")).toBeInTheDocument();
  });
});

describe("fieldProblem", () => {
  it("checks numbers against their range", () => {
    const seconds = field({ key: "s", label: "Segment", kind: "number", min: 1, max: 10 });
    expect(fieldProblem(seconds, 40)).toBe("Use a number from 1 to 10.");
    expect(fieldProblem(seconds, 3.2)).toBeNull();
  });
});
