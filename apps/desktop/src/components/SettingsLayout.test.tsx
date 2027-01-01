// @vitest-environment jsdom
import "../test/setup";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { feedsApi } from "../feedsApi";
import { FeedsSettings } from "./FeedsSettings";
import { confirmDiscardSettingsDrafts, MODELS_CHANGED_EVENT, OPEN_SETTINGS_EVENT, registerSettingsDirtyGuard } from "../models/askModel";
import { ModelTabs, SettingsNav, openSettings, trackSettingsWrite, useSettingsAttention, useSettingsPane } from "./SettingsLayout";

const api = vi.hoisted(() => ({
  modelsOverview: vi.fn(),
  speechOverview: vi.fn(),
  ttsOverview: vi.fn(),
  mobileGatewayStatus: vi.fn(),
  mobileRelaySettings: vi.fn(),
  pairedDevices: vi.fn(),
  storage: vi.fn(),
}));
vi.mock("../api", () => ({ knowledgeApi: api }));
vi.mock("../feedsApi", () => ({
  feedsApi: {
    getPreferences: vi.fn(),
    savePreferences: vi.fn(),
    getBridgeSettings: vi.fn(),
    testBridgeSettings: vi.fn(),
    saveBridgeSettings: vi.fn(),
  },
}));

function Harness() {
  const [pane, setPane, tab, setTab] = useSettingsPane();
  const attention = useSettingsAttention(pane);
  return <><SettingsNav pane={pane} attention={attention} onPane={setPane} />{pane === "models" && <ModelTabs tab={tab} onChange={setTab}><p>{tab}</p></ModelTabs>}<p data-testid="pane">{pane}</p></>;
}

describe("Settings topics", () => {
  beforeEach(() => {
    window.localStorage.clear();
    api.modelsOverview.mockResolvedValue({ roles: [{ id: "ask", problem: "DeepSeek needs an API key." }] });
    api.speechOverview.mockResolvedValue({ roles: [{ id: "recording", problem: null }] });
    // Read aloud turned off is not a problem to flag.
    api.ttsOverview.mockResolvedValue({ roles: [{ id: "answers", model: null, problem: null }] });
    api.mobileGatewayStatus.mockReset().mockResolvedValue({ enabled: false, running: false });
    api.mobileRelaySettings.mockReset().mockResolvedValue({ enabled: false });
    api.pairedDevices.mockReset().mockResolvedValue([]);
    api.storage.mockReset().mockResolvedValue({ foldersEnabled: true });
  });

  it("presents seven topics with five keyboard-navigable model tabs", async () => {
    const user = userEvent.setup();
    const { unmount } = render(<Harness />);
    expect(screen.getByTestId("pane")).toHaveTextContent("general");
    expect(screen.getAllByRole("button").map((item) => item.textContent)).toEqual([
      "General", "Models & Voice", "Search & Feeds", "Tools", "Library & storage", "Devices", "Developer",
    ]);
    await user.click(screen.getByRole("button", { name: /Models/ }));
    expect(screen.getAllByRole("tab").map((item) => item.textContent)).toEqual([
      "Language models", "Transcription", "Read aloud", "Dictation & microphone", "Usage",
    ]);
    expect(screen.getByRole("tabpanel")).toHaveTextContent("language");
    screen.getByRole("tab", { name: "Language models" }).focus();
    await user.keyboard("{ArrowRight}");
    expect(screen.getByRole("tab", { name: "Transcription" })).toHaveFocus();
    unmount();
    render(<Harness />);
    expect(screen.getByRole("tabpanel")).toHaveTextContent("transcription");
  });

  it.each([
    ["voice", "transcription"], ["usage", "usage"], ["models", "language"],
  ] as const)("restores %s from storage and accepts legacy section navigation", async (id, tab) => {
    window.localStorage.setItem("gunther:settings-pane", id);
    render(<Harness />);
    expect(screen.getByTestId("pane")).toHaveTextContent("models");
    expect(screen.getByRole("tabpanel")).toHaveTextContent(tab);
    act(() => openSettings("voice", "tts-settings-heading"));
    expect(screen.getByRole("tab", { name: "Read aloud" })).toHaveAttribute("aria-selected", "true");
    act(() => openSettings("usage"));
    expect(screen.getByRole("tabpanel")).toHaveTextContent("usage");
    act(() => openSettings("models"));
    expect(screen.getByRole("tabpanel")).toHaveTextContent("language");
  });

  it("routes remembered and live Feeds links to the combined Search pane", () => {
    window.localStorage.setItem("gunther:settings-pane", "feeds");
    render(<Harness />);
    expect(screen.getByTestId("pane")).toHaveTextContent("search");
    act(() => openSettings("tools"));
    expect(screen.getByRole("button", { name: "Tools" })).toHaveAttribute("aria-current", "page");
    act(() => openSettings("feeds"));
    expect(screen.getByRole("button", { name: "Search & Feeds" })).toHaveAttribute("aria-current", "page");
  });

  it("counts active role problems, skips Off jobs and refreshes device and storage alerts", async () => {
    api.speechOverview.mockResolvedValue({ roles: [{ disabled: true, problem: "Off" }, { problem: "Missing audio key" }] });
    api.ttsOverview.mockResolvedValue({ roles: [{ model: null, problem: "Off" }] });
    api.mobileRelaySettings.mockResolvedValue({ enabled: true });
    api.mobileGatewayStatus.mockRejectedValue(new Error("Unavailable"));
    api.storage.mockResolvedValue({ foldersEnabled: false, problem: "Folder missing" });
    render(<Harness />);
    await waitFor(() => expect(screen.getAllByLabelText("Needs attention")).toHaveLength(3));
    expect(screen.getByRole("button", { name: /Models/ }).querySelector("i")?.title).toMatch(/2 problems.*Missing audio key/);
    expect(screen.getByRole("button", { name: /Devices/ }).querySelector("i")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Library/ }).querySelector("i")).toBeTruthy();
    api.modelsOverview.mockResolvedValue({ roles: [] });
    api.speechOverview.mockResolvedValue({ roles: [{ disabled: true, problem: "Not configured" }] });
    api.storage.mockResolvedValue({ foldersEnabled: true });
    api.mobileGatewayStatus.mockResolvedValue({ running: true });
    await act(async () => { window.dispatchEvent(new CustomEvent(MODELS_CHANGED_EVENT)); });
    expect(screen.queryByLabelText("Needs attention")).toBeNull();
  });

  it("opts into disk measurement and job filters only for callers that request them", async () => {
    const { knowledgeApi: actual } = await vi.importActual<typeof import("../api")>("../api");
    const page = { jobs: [{ id: "older" }], counts: { all: 80, failed: 1, done: 79, queued: 0, running: 0 } };
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => page })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ usedBytes: null }) })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ usedBytes: 1024 }) });
    vi.stubGlobal("fetch", fetchMock);
    try {
      await expect(actual.storage()).resolves.toEqual({ usedBytes: null });
      await expect(actual.storage(true)).resolves.toEqual({ usedBytes: 1024 });
      await expect(actual.developerJobsPage("failed")).resolves.toEqual(page);
      await expect(actual.developerJobs()).resolves.toEqual(page.jobs);
      expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
        "/api/storage", "/api/storage?measure=1", "/api/developer/jobs?state=failed", "/api/developer/jobs",
      ]);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("keeps an unused local gateway quiet and checks folder health without measuring disk usage", async () => {
    api.mobileGatewayStatus.mockResolvedValue({ mode: "lan", phase: "error", error: "No local interface" });
    render(<Harness />);
    const dot = () => screen.getByRole("button", { name: /Devices/ }).querySelector("i");
    await waitFor(() => expect(screen.getByLabelText("Needs attention")).toBeVisible());
    expect(dot()).toBeNull();
    expect(api.storage).toHaveBeenCalledExactlyOnceWith();
    const refresh = () => act(async () => { window.dispatchEvent(new Event(MODELS_CHANGED_EVENT)); });
    api.mobileGatewayStatus.mockRejectedValueOnce(new Error("No gateway"));
    api.pairedDevices.mockResolvedValue([{ revokedAt: "2026-11-09T12:00:00Z" }]);
    await refresh();
    expect(dot()).toBeNull();
    api.pairedDevices.mockResolvedValue([{ revokedAt: null }]);
    await refresh();
    expect(dot()).toHaveAttribute("title", "No local interface");
    api.pairedDevices.mockResolvedValue([]);
    api.mobileGatewayStatus.mockResolvedValue({ mode: "relay", phase: "retrying", error: "Waiting to reconnect" });
    await refresh();
    expect(dot()).toHaveAttribute("title", "Waiting to reconnect");
    api.mobileGatewayStatus.mockResolvedValue({ phase: "disabled" });
    api.mobileRelaySettings.mockResolvedValue({ enabled: false, error: "Repair saved relay settings." });
    await refresh();
    expect(dot()).toHaveAttribute("title", "Repair saved relay settings.");
    expect(api.storage.mock.calls.every((args) => args.length === 0)).toBe(true);
  });

  it("keeps the current pane, focus and remembered destination when a draft owner vetoes navigation", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    const tools = screen.getByRole("button", { name: "Tools" });
    await user.click(tools);
    const unregister = registerSettingsDirtyGuard(() => "Discard the edited provider?");
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const open = vi.fn();
    window.addEventListener(OPEN_SETTINGS_EVENT, open);
    try {
      await user.click(screen.getByRole("button", { name: /Search/ }));
      expect(tools).toHaveFocus();
      expect(tools).toHaveAttribute("aria-current", "page");
      act(() => openSettings("voice", "tts-settings-heading"));
      expect(open).not.toHaveBeenCalled();
      expect(screen.getByTestId("pane")).toHaveTextContent("tools");
      expect(window.localStorage.getItem("gunther:settings-pane")).toBe("tools");
      expect(confirm).toHaveBeenCalledTimes(2);
      confirm.mockReturnValue(true);
      act(() => openSettings("usage"));
      expect(open).toHaveBeenCalledOnce();
      expect(confirm).toHaveBeenCalledTimes(3);
      expect(screen.getByRole("tabpanel")).toHaveTextContent("usage");
    } finally {
      unregister();
      confirm.mockRestore();
      window.removeEventListener(OPEN_SETTINGS_EVENT, open);
    }
  });

});

describe("Feeds settings", () => {
  const bridge = vi.mocked(feedsApi);
  const saved = { url: "http://127.0.0.1:1200", hasAccessKey: true, accessKeyHint: "6789", radarEnabled: true };

  beforeEach(() => {
    vi.mocked(feedsApi.getPreferences).mockResolvedValue({ displayMode: "original", readingLanguage: "zh", viewMode: "magazine" });
    vi.mocked(feedsApi.savePreferences).mockReset();
    bridge.getBridgeSettings.mockResolvedValue(saved);
    bridge.saveBridgeSettings.mockReset();
    bridge.testBridgeSettings.mockReset();
  });

  it("saves bilingual mode and the target language for the active workspace", async () => {
    const user = userEvent.setup();
    const onNotify = vi.fn();
    const preferences = { displayMode: "bilingual", readingLanguage: "en", viewMode: "magazine" } as const;
    vi.mocked(feedsApi.savePreferences)
      .mockResolvedValueOnce({ ...preferences, readingLanguage: "zh" }).mockResolvedValueOnce(preferences);
    render(<FeedsSettings workspaceId="desk" onNotify={onNotify} />);

    const mode = await screen.findByLabelText("Default mode");
    expect(feedsApi.getPreferences).toHaveBeenCalledWith("desk");
    await user.selectOptions(mode, "Bilingual");
    await user.selectOptions(screen.getByLabelText("Target language"), "English");
    expect(screen.queryByRole("button", { name: "Save reading preferences" })).toBeNull();
    expect(feedsApi.savePreferences).toHaveBeenNthCalledWith(1, { displayMode: "bilingual", readingLanguage: "zh" }, "desk");
    expect(feedsApi.savePreferences).toHaveBeenCalledTimes(2);

    expect(feedsApi.savePreferences).toHaveBeenCalledWith({
      displayMode: "bilingual",
      readingLanguage: "en",
    }, "desk");
    expect(onNotify).toHaveBeenCalledWith("Reading preferences saved.");
  });

  it.each([
    { button: "Save", expected: "Couldn’t save the bridge. Check the URL and access key." },
    { button: "Disconnect / Clear", expected: "Couldn’t disconnect the RSSHub bridge." },
    { button: "Test connection", expected: null },
  ])("reports only a submitted write when $button fails after closing Feeds", async ({ button, expected }) => {
    const user = userEvent.setup();
    const onNotify = vi.fn();
    let rejectRequest!: (reason: Error) => void;
    const pending = new Promise<never>((_, reject) => { rejectRequest = reject; });
    const submit = button === "Test connection" ? bridge.testBridgeSettings : bridge.saveBridgeSettings;
    submit.mockReturnValueOnce(pending);
    const { unmount } = render(<FeedsSettings workspaceId="desk" onNotify={onNotify} />);
    const key = await screen.findByLabelText("Access key (optional)");
    fireEvent.change(key, { target: { value: "draft-access-key" } });
    await user.click(screen.getByRole("button", { name: button }));
    expect(submit).toHaveBeenCalledOnce();
    unmount();
    await act(async () => rejectRequest(new Error("Failed request with draft-access-key")));
    if (expected) expect(onNotify).toHaveBeenCalledExactlyOnceWith(expected);
    else expect(onNotify).not.toHaveBeenCalled();
  });

  it("keeps an abandoned bridge read quiet when it fails after unmount", async () => {
    let rejectRead!: (reason: Error) => void;
    bridge.getBridgeSettings.mockReturnValueOnce(new Promise((_, reject) => { rejectRead = reject; }));
    const onNotify = vi.fn();
    const { unmount } = render(<FeedsSettings workspaceId="desk" onNotify={onNotify} />);
    await waitFor(() => expect(bridge.getBridgeSettings).toHaveBeenCalledWith("desk"));
    unmount();
    await act(async () => rejectRead(new Error("Connection closed.")));
    expect(onNotify).not.toHaveBeenCalled();
  });

  it("waits for the previous bridge key save before reopening and preserves it on a Radar-only save", async () => {
    const user = userEvent.setup();
    const blank = { ...saved, hasAccessKey: false, accessKeyHint: null };
    let commit!: (result: typeof saved) => void;
    bridge.getBridgeSettings.mockResolvedValue(blank);
    bridge.saveBridgeSettings.mockReturnValueOnce(new Promise((resolve) => { commit = resolve; }))
      .mockResolvedValueOnce({ ...saved, radarEnabled: false });
    const first = render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    fireEvent.change(await screen.findByLabelText("Access key (optional)"), { target: { value: "replacement-6789" } });
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(bridge.saveBridgeSettings).toHaveBeenCalledExactlyOnceWith({
      url: saved.url, radarEnabled: true, accessKey: "replacement-6789",
    }, "desk");
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    expect(confirm).toHaveBeenCalledOnce();
    confirm.mockRestore();
    first.unmount();

    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    expect(await screen.findByText("Loading bridge settings…")).toBeVisible();
    expect(bridge.getBridgeSettings).toHaveBeenCalledOnce();
    bridge.getBridgeSettings.mockResolvedValue(saved);
    await act(async () => commit(saved));
    expect(await screen.findByText(/Saved key ending in 6789/)).toBeVisible();
    expect(bridge.getBridgeSettings).toHaveBeenCalledTimes(2);
    await user.click(screen.getByRole("switch"));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(bridge.saveBridgeSettings).toHaveBeenNthCalledWith(2, {
      url: saved.url, radarEnabled: false, clearAccessKey: false,
    }, "desk");
    expect(screen.getByLabelText("Clear key")).not.toBeChecked();
  });

  it("preserves a newer address and ignores an older GET that overlaps a background bridge write", async () => {
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    const address = await screen.findByLabelText("Bridge URL");
    fireEvent.change(address, { target: { value: "https://draft.example/rss" } });
    let finish!: (value: typeof saved) => void;
    bridge.getBridgeSettings.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    await waitFor(() => expect(bridge.getBridgeSettings).toHaveBeenCalledTimes(2));

    const updated = { ...saved, radarEnabled: false };
    bridge.getBridgeSettings.mockResolvedValue(updated);
    await act(async () => { await trackSettingsWrite("feeds-bridge:desk", async () => updated); });
    expect(bridge.getBridgeSettings).toHaveBeenCalledTimes(4);
    expect(address).toHaveValue("https://draft.example/rss");
    for (const toggle of screen.getAllByRole("switch")) expect(toggle).not.toBeChecked();
    await act(async () => finish(saved));
    for (const toggle of screen.getAllByRole("switch")) expect(toggle).not.toBeChecked();
  });

  it("protects the bridge draft and distinguishes a pending write from unsaved edits", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    let finish!: (value: typeof saved) => void;
    bridge.saveBridgeSettings.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const user = userEvent.setup();
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    const url = await screen.findByLabelText("Bridge URL");
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    await user.clear(url);
    await user.type(url, "https://bridge.example");
    expect(confirmDiscardSettingsDrafts()).toBe(false);
    expect(confirm).toHaveBeenCalledWith(expect.stringMatching(/unsaved.*RSSHub bridge/i));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(confirmDiscardSettingsDrafts()).toBe(false);
    expect(confirm).toHaveBeenLastCalledWith(expect.stringMatching(/RSSHub bridge.*saving/i));
    await act(async () => finish({ ...saved, url: "https://bridge.example" }));
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    expect(confirm).toHaveBeenCalledTimes(2);
    confirm.mockRestore();
  });

  it("tests an edited address without saving or reusing the previous access key", async () => {
    const user = userEvent.setup();
    bridge.testBridgeSettings.mockResolvedValue({ ok: true, message: "Connected.", radarAvailable: true });
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    const url = await screen.findByLabelText("Bridge URL");
    expect(bridge.getBridgeSettings).toHaveBeenCalledWith("desk");
    expect(screen.getByText(/ending in 6789/)).toBeVisible();
    expect(screen.getByLabelText("Access key (optional)")).toHaveValue("");
    await user.clear(url);
    await user.type(url, "https://bridge.example");
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(bridge.testBridgeSettings).toHaveBeenCalledWith({
      url: "https://bridge.example", radarEnabled: true, clearAccessKey: true,
    }, "desk");
    expect(bridge.saveBridgeSettings).not.toHaveBeenCalled();
    expect(await screen.findByText("Connected · Radar ready")).toBeVisible();
    await user.click(screen.getByRole("switch"));
    expect(screen.queryByText("Connected · Radar ready")).toBeNull();
  });

  it.each([
    { change: "host capitalization", url: "https://BRIDGE.Example/rss", clearAccessKey: false },
    { change: "scheme capitalization and trailing slash", url: "HTTPS://bridge.example/rss/", clearAccessKey: false },
    { change: "mount path capitalization", url: "https://bridge.example/RSS", clearAccessKey: true },
    { change: "an explicit port", url: "https://bridge.example:443/rss", clearAccessKey: true },
  ])("sends clearAccessKey=$clearAccessKey for $change", async ({ url, clearAccessKey }) => {
    const user = userEvent.setup();
    const original = { ...saved, url: "https://bridge.example/rss" };
    bridge.getBridgeSettings.mockResolvedValue(original);
    bridge.testBridgeSettings.mockResolvedValue({ ok: true, message: "Connected.", radarAvailable: true });
    bridge.saveBridgeSettings.mockResolvedValue(clearAccessKey
      ? { ...original, url, hasAccessKey: false, accessKeyHint: null } : original);
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    const address = await screen.findByLabelText("Bridge URL");
    await user.clear(address);
    await user.type(address, url);
    const input = { url, radarEnabled: true, clearAccessKey };
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(bridge.testBridgeSettings).toHaveBeenCalledWith(input, "desk");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(bridge.saveBridgeSettings).toHaveBeenCalledWith(input, "desk");
  });

  it("preserves the saved key for equivalent IPv6 loopback spellings", async () => {
    const user = userEvent.setup();
    const original = { ...saved, url: "http://[::1]:1200" };
    const url = "http://[0:0:0:0:0:0:0:1]:1200";
    bridge.getBridgeSettings.mockResolvedValue(original);
    bridge.testBridgeSettings.mockResolvedValue({ ok: true, message: "Connected.", radarAvailable: true });
    bridge.saveBridgeSettings.mockResolvedValue(original);
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    fireEvent.change(await screen.findByLabelText("Bridge URL"), { target: { value: url } });
    expect(screen.getByText(/ending in 6789/)).toBeVisible();
    expect(screen.queryByText(/stay bound to the previous host/)).toBeNull();
    const input = { url, radarEnabled: true, clearAccessKey: false };
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(bridge.testBridgeSettings).toHaveBeenCalledWith(input, "desk");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(bridge.saveBridgeSettings).toHaveBeenCalledWith(input, "desk");
  });

  it.each([
    ["https://bridge.example/rss?query=1", "Remove credentials, query parameters and fragments from the bridge URL."],
    ["https://bridge.example/rss#tag", "Remove credentials, query parameters and fragments from the bridge URL."],
    ["https://user@bridge.example", "Remove credentials, query parameters and fragments from the bridge URL."],
    ["http://bridge.example", "Use HTTPS unless the bridge is on localhost or a private LAN IP."],
    ["ftp://bridge.example", "Use an http:// or https:// bridge URL with a host."],
  ])("explains why %s is invalid before testing or saving", async (url, message) => {
    const user = userEvent.setup();
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    const address = await screen.findByLabelText("Bridge URL");
    for (const action of ["Test connection", "Save"]) {
      fireEvent.change(address, { target: { value: url } });
      await user.click(screen.getByRole("button", { name: action }));
      expect(screen.getByRole("alert").textContent).toBe(message);
      expect(address).toHaveAccessibleDescription(message);
      await user.clear(address);
    }
    expect(bridge.testBridgeSettings).not.toHaveBeenCalled();
    expect(bridge.saveBridgeSettings).not.toHaveBeenCalled();
  });

  it("drops a key typed for the previous bridge when another editor saves a different destination", async () => {
    const user = userEvent.setup();
    const replacement = { ...saved, url: "https://next.example/rss", hasAccessKey: false, accessKeyHint: null };
    bridge.testBridgeSettings.mockResolvedValue({ ok: true, message: "Connected.", radarAvailable: false });
    bridge.saveBridgeSettings.mockResolvedValue(replacement);
    const first = within(render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />).container);
    const second = within(render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />).container);
    const firstUrl = await first.findByLabelText("Bridge URL");
    const key = await first.findByLabelText("Access key (optional)");
    expect(firstUrl).toHaveValue(saved.url);
    await user.type(key, "first-destination-draft");
    expect(key).toHaveValue("first-destination-draft");

    fireEvent.change(await second.findByLabelText("Bridge URL"), { target: { value: replacement.url } });
    bridge.getBridgeSettings.mockResolvedValue(replacement);
    await user.click(second.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(firstUrl).toHaveValue(replacement.url));
    expect(key).toHaveValue("");
    expect(confirmDiscardSettingsDrafts()).toBe(true);

    const input = { url: replacement.url, radarEnabled: true, clearAccessKey: false };
    await user.click(first.getByRole("button", { name: "Test connection" }));
    expect(bridge.testBridgeSettings).toHaveBeenCalledExactlyOnceWith(input, "desk");
    await user.click(first.getByRole("button", { name: "Save" }));
    expect(bridge.saveBridgeSettings).toHaveBeenNthCalledWith(2, input, "desk");
    expect(bridge.saveBridgeSettings).toHaveBeenCalledTimes(2);
  });

  it.each(["completed", "pending"])("drops the old key removal and %s connection check after another editor changes the bridge", async (phase) => {
    const user = userEvent.setup();
    const replacement = { ...saved, url: "https://next.example/rss", accessKeyHint: "4321" };
    const first = within(render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />).container);
    const second = within(render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />).container);
    const firstUrl = await first.findByLabelText("Bridge URL");
    const clear = first.getByLabelText("Clear key");
    await user.click(clear);
    expect(clear).toBeChecked();
    await user.click(first.getByRole("switch"));

    const connected = { ok: true, message: "Connected.", radarAvailable: false };
    let finish!: () => void;
    if (phase === "pending") {
      bridge.testBridgeSettings.mockReturnValueOnce(new Promise((resolve) => { finish = () => resolve(connected); }));
    } else {
      bridge.testBridgeSettings.mockResolvedValue(connected);
    }
    await user.click(first.getByRole("button", { name: "Test connection" }));
    expect(bridge.testBridgeSettings).toHaveBeenCalledExactlyOnceWith({
      url: saved.url, radarEnabled: false, clearAccessKey: true,
    }, "desk");
    if (phase === "completed") expect(await first.findByText("Connected")).toBeVisible();

    fireEvent.change(await second.findByLabelText("Bridge URL"), { target: { value: replacement.url } });
    fireEvent.change(second.getByLabelText("Access key (optional)"), { target: { value: "replacement-4321" } });
    bridge.saveBridgeSettings.mockResolvedValue(replacement);
    bridge.getBridgeSettings.mockResolvedValue(replacement);
    await user.click(second.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(firstUrl).toHaveValue(replacement.url));
    expect(first.getByLabelText("Clear key")).not.toBeChecked();
    expect(first.getByText(/Saved key ending in 4321/)).toBeVisible();
    expect(first.getByRole("switch")).not.toBeChecked();
    expect(first.getByRole("button", { name: "Save" })).toBeEnabled();
    if (phase === "pending") await act(async () => finish());
    expect(first.queryByText("Connected")).toBeNull();
    expect(first.getByText("Configured")).toBeVisible();

    await user.click(first.getByRole("button", { name: "Save" }));
    expect(bridge.saveBridgeSettings).toHaveBeenNthCalledWith(2, {
      url: replacement.url, radarEnabled: false, clearAccessKey: false,
    }, "desk");
  });

  it("keeps a replacement key for an equivalent bridge destination", async () => {
    const user = userEvent.setup();
    bridge.getBridgeSettings.mockResolvedValue({ ...saved, url: "https://bridge.example/rss" });
    bridge.testBridgeSettings.mockResolvedValue({ ok: true, message: "Connected.", radarAvailable: false });
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    const input = await screen.findByLabelText("Access key (optional)");
    await user.type(input, "replacement-key");
    const url = "https://BRIDGE.example/rss/";
    fireEvent.change(screen.getByLabelText("Bridge URL"), { target: { value: url } });
    expect(input).toHaveValue("replacement-key");
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(bridge.testBridgeSettings).toHaveBeenCalledExactlyOnceWith({
      url, radarEnabled: true, accessKey: "replacement-key",
    }, "desk");
  });

  it("requires re-entry after correcting a different host and sends only the new key", async () => {
    const user = userEvent.setup();
    const corrected = "https://bridge.example";
    bridge.testBridgeSettings.mockResolvedValue({ ok: true, message: "Connected.", radarAvailable: false });
    bridge.saveBridgeSettings.mockResolvedValue({ ...saved, url: corrected });
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    const url = await screen.findByLabelText("Bridge URL");
    const password = screen.getByLabelText("Access key (optional)");
    fireEvent.change(url, { target: { value: "https://brigde.example" } });
    await user.type(password, "previous-destination-draft");
    fireEvent.change(url, { target: { value: corrected } });
    expect(password).toHaveValue("");
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(bridge.testBridgeSettings).toHaveBeenCalledExactlyOnceWith({
      url: corrected, radarEnabled: true, clearAccessKey: true,
    }, "desk");

    await user.type(password, "fresh-replacement");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(bridge.saveBridgeSettings).toHaveBeenCalledExactlyOnceWith({
      url: corrected, radarEnabled: true, accessKey: "fresh-replacement",
    }, "desk");
    expect(password).toHaveValue("");
  });

  it("clears a key on a new destination after disconnect and preserves it on subsequent checks", async () => {
    const user = userEvent.setup();
    const disconnected = { url: "", hasAccessKey: false, accessKeyHint: null, radarEnabled: false };
    bridge.saveBridgeSettings.mockResolvedValueOnce(disconnected)
      .mockResolvedValueOnce({ ...disconnected, url: saved.url });
    bridge.testBridgeSettings.mockResolvedValue({ ok: true, message: "Connected.", radarAvailable: false });
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: "Disconnect / Clear" }));
    await user.click(await screen.findByText("Set up bridge connection"));
    expect(await screen.findByText("Not configured")).toBeVisible();
    await user.type(screen.getByLabelText("Bridge URL"), saved.url);
    expect(screen.getByLabelText("Access key (optional)")).toHaveValue("");

    const input = { url: saved.url, radarEnabled: false, clearAccessKey: true };
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(bridge.testBridgeSettings).toHaveBeenCalledWith(input, "desk");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(bridge.saveBridgeSettings).toHaveBeenNthCalledWith(2, input, "desk");

    // Once this destination is saved, an empty key field leaves credentials alone.
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(bridge.testBridgeSettings).toHaveBeenNthCalledWith(2, { ...input, clearAccessKey: false }, "desk");
  });

  it("can remove the key separately and disconnect the bridge with Radar disabled", async () => {
    const user = userEvent.setup();
    const withoutKey = { ...saved, hasAccessKey: false, accessKeyHint: null };
    bridge.saveBridgeSettings.mockResolvedValueOnce(withoutKey)
      .mockResolvedValueOnce({ ...withoutKey, url: "", radarEnabled: false });
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    await user.click(await screen.findByLabelText("Clear key"));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(bridge.saveBridgeSettings).toHaveBeenCalledWith({
      url: saved.url, radarEnabled: true, clearAccessKey: true,
    }, "desk");
    expect(screen.queryByLabelText("Clear key")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Disconnect / Clear" }));
    expect(bridge.saveBridgeSettings).toHaveBeenLastCalledWith({
      url: "", radarEnabled: false, clearAccessKey: true,
    }, "desk");
    await user.click(await screen.findByText("Set up bridge connection"));
    expect(await screen.findByText("Not configured")).toBeVisible();
    expect(screen.getByRole("switch")).not.toBeChecked();
  });
});
