import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { feedsApi } from "../feedsApi";
import { FeedsSettings } from "./FeedsSettings";
import { SettingsNav, openSettings, useSettingsAttention, useSettingsPane } from "./SettingsLayout";

const api = vi.hoisted(() => ({
  modelsOverview: vi.fn(),
  speechOverview: vi.fn(),
  ttsOverview: vi.fn(),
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
  const [pane, setPane] = useSettingsPane();
  const attention = useSettingsAttention(pane);
  return <><SettingsNav pane={pane} attention={attention} onPane={setPane} /><p data-testid="pane">{pane}</p></>;
}

describe("Settings topics", () => {
  beforeEach(() => {
    window.localStorage.clear();
    api.modelsOverview.mockResolvedValue({ roles: [{ id: "ask", problem: "DeepSeek needs an API key." }] });
    api.speechOverview.mockResolvedValue({ roles: [{ id: "recording", problem: null }] });
    // Read aloud turned off is not a problem to flag.
    api.ttsOverview.mockResolvedValue({ roles: [{ id: "answers", model: null, problem: null }] });
  });

  it("shows one topic, remembers it, and marks a topic that needs attention", async () => {
    const user = userEvent.setup();
    const { unmount } = render(<Harness />);
    expect(screen.getByTestId("pane").textContent).toBe("general");
    expect(screen.getByRole("button", { name: "General" }).getAttribute("aria-current")).toBe("page");
    await user.click(screen.getByRole("button", { name: /Voice/ }));
    expect(screen.getByTestId("pane").textContent).toBe("voice");
    const models = await screen.findByRole("button", { name: /Models/ });
    await waitFor(() => expect(models.querySelector(".settings-nav-dot")).not.toBeNull());
    expect(screen.getByRole("button", { name: /Voice/ }).querySelector(".settings-nav-dot")).toBeNull();
    unmount();
    render(<Harness />);
    expect(screen.getByTestId("pane").textContent).toBe("voice");
  });

  it("opens on the topic asked for from elsewhere", () => {
    render(<Harness />);
    act(() => openSettings("search"));
    expect(screen.getByTestId("pane").textContent).toBe("search");
  });

  it("places Feeds between Search and Tools and opens each from its shortcut", async () => {
    const user = userEvent.setup();
    render(<Harness />);
    const feeds = screen.getByRole("button", { name: "Feeds" });
    const tools = screen.getByRole("button", { name: "Tools" });
    expect(screen.getByRole("button", { name: "Search" }).nextElementSibling).toBe(feeds);
    expect(feeds.nextElementSibling).toBe(tools);
    await user.click(feeds);
    expect(screen.getByTestId("pane").textContent).toBe("feeds");
    await user.click(tools);
    expect(screen.getByTestId("pane").textContent).toBe("tools");
    act(() => openSettings("feeds"));
    expect(feeds.getAttribute("aria-current")).toBe("page");
    act(() => openSettings("tools"));
    expect(tools.getAttribute("aria-current")).toBe("page");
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
    vi.mocked(feedsApi.savePreferences).mockResolvedValue(preferences);
    render(<FeedsSettings workspaceId="desk" onNotify={onNotify} />);

    const mode = await screen.findByLabelText("Default mode");
    expect(feedsApi.getPreferences).toHaveBeenCalledWith("desk");
    await user.selectOptions(mode, "Bilingual");
    await user.selectOptions(screen.getByLabelText("Target language"), "English");
    await user.click(screen.getByRole("button", { name: "Save reading preferences" }));

    expect(feedsApi.savePreferences).toHaveBeenCalledWith({
      displayMode: "bilingual",
      readingLanguage: "en",
    }, "desk");
    expect(onNotify).toHaveBeenCalledWith("Reading preferences saved.");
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

  it("keeps a newly entered key when correcting a typo in the bridge URL", async () => {
    const user = userEvent.setup();
    const corrected = "https://bridge.example";
    const key = "new-bridge-key";
    bridge.testBridgeSettings.mockResolvedValue({ ok: true, message: "Connected.", radarAvailable: false });
    bridge.saveBridgeSettings.mockResolvedValue({ ...saved, url: corrected, accessKeyHint: "-key" });
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    const url = await screen.findByLabelText("Bridge URL");
    const password = screen.getByLabelText("Access key (optional)");
    await user.clear(url);
    await user.type(url, "https://brigde.example");
    await user.type(password, key);
    await user.clear(url);
    await user.type(url, corrected);
    expect(password).toHaveValue(key);

    const input = { url: corrected, radarEnabled: true, accessKey: key };
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(bridge.testBridgeSettings).toHaveBeenCalledWith(input, "desk");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(bridge.saveBridgeSettings).toHaveBeenCalledWith(input, "desk");
    expect(password).toHaveValue("");
  });

  it("explicitly clears any environment key when testing and saving after disconnect", async () => {
    const user = userEvent.setup();
    const disconnected = { url: "", hasAccessKey: false, accessKeyHint: null, radarEnabled: false };
    bridge.saveBridgeSettings.mockResolvedValueOnce(disconnected)
      .mockResolvedValueOnce({ ...disconnected, url: saved.url });
    bridge.testBridgeSettings.mockResolvedValue({ ok: true, message: "Connected.", radarAvailable: false });
    render(<FeedsSettings workspaceId="desk" onNotify={vi.fn()} />);
    await user.click(await screen.findByRole("button", { name: "Disconnect / Clear" }));
    expect(await screen.findByText("Not configured")).toBeVisible();
    await user.type(screen.getByLabelText("Bridge URL"), saved.url);
    expect(screen.getByLabelText("Access key (optional)")).toHaveValue("");

    const input = { url: saved.url, radarEnabled: false, clearAccessKey: true };
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(bridge.testBridgeSettings).toHaveBeenCalledWith(input, "desk");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(bridge.saveBridgeSettings).toHaveBeenNthCalledWith(2, input, "desk");

    // Keep the clear explicit even once the address matches the saved URL again.
    await user.click(screen.getByRole("button", { name: "Test connection" }));
    expect(bridge.testBridgeSettings).toHaveBeenNthCalledWith(2, input, "desk");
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
    expect(await screen.findByText("Not configured")).toBeVisible();
    expect(screen.getByRole("switch")).not.toBeChecked();
  });
});
