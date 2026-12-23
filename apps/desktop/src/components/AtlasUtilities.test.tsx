import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createKnowledgeBaseSchema } from "@gunther/contracts";
import { StrictMode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiRequestError, knowledgeApi } from "../api";
import type { MobileGatewayStatus, MobileRelaySettings } from "../devicePairing";
import * as recordingSpool from "../services/recordingSpool";
import { CaptureSheet, CreateKnowledgeBaseSheet, SettingsPageV2 } from "./AtlasUtilities";

it("explains missing library details and saves the chosen accent with the trimmed fields", async () => {
  const user = userEvent.setup();
  const onSave = vi.fn().mockResolvedValue(undefined);
  render(<CreateKnowledgeBaseSheet open onClose={vi.fn()} onSave={onSave} />);
  const dialog = within(screen.getByRole("dialog", { name: "Create library" }));
  const save = dialog.getByRole("button", { name: "Create library" });
  expect(save).toBeDisabled();
  expect(save).toHaveAccessibleDescription(/name/);
  await user.type(dialog.getByRole("textbox", { name: "Name" }), " Archive ");
  await user.type(dialog.getByRole("textbox", { name: "Guiding question" }), "How did it change?");
  expect(save).toHaveAccessibleDescription(/description/);
  await user.type(dialog.getByRole("textbox", { name: "Description" }), "Field notes");
  const blue = dialog.getByRole("button", { name: "Use blue accent" });
  await user.click(blue);
  expect(blue).toHaveAttribute("aria-pressed", "true");
  await user.click(save);
  expect(onSave).toHaveBeenCalledWith(expect.objectContaining({
    title: "Archive", question: "How did it change?", description: "Field notes", color: "blue",
  }));
});

it("keeps a 1,000-unit guiding question and ends its subtitle before a split emoji", async () => {
  const onSave = vi.fn().mockResolvedValue(undefined);
  render(<CreateKnowledgeBaseSheet open onClose={vi.fn()} onSave={onSave} />);
  const dialog = within(screen.getByRole("dialog", { name: "Create library" }));
  const prefix = "a".repeat(236);
  const question = `${prefix}👩‍🔬`.padEnd(1000, "b");
  fireEvent.change(dialog.getByLabelText("Name"), { target: { value: "Research" } });
  fireEvent.change(dialog.getByLabelText("Guiding question"), { target: { value: question } });
  fireEvent.change(dialog.getByLabelText("Description"), { target: { value: "Field notes" } });
  await userEvent.click(dialog.getByRole("button", { name: "Create library" }));
  expect(createKnowledgeBaseSchema.parse(onSave.mock.calls[0]?.[0])).toMatchObject({ question, subtitle: prefix });
});

const menuBar = vi.hoisted(() => ({
  getMenuBarMode: vi.fn(),
  setMenuBarMode: vi.fn(),
  isTauriRuntime: vi.fn().mockReturnValue(false),
}));

vi.mock("../capture/captureBridge", async (importOriginal) => ({
  ...await importOriginal<typeof import("../capture/captureBridge")>(),
  ...menuBar,
}));

vi.mock("../api", async (importOriginal) => ({
  ...await importOriginal<typeof import("../api")>(),
  knowledgeApi: {
    recordings: vi.fn().mockResolvedValue([]),
    health: vi.fn().mockResolvedValue({
      status: "ok",
      extractionMode: "local",
      webSearchMode: "not_configured",
      transcriptionMode: "sensevoice_local",
      transcriptionProvider: "sensevoice",
      transcriptionModel: "sensevoice-small",
      summaryMode: "off",
    }),
    search: vi.fn().mockResolvedValue([]),
    webSearch: vi.fn().mockResolvedValue({ query: "", answer: "", sources: [], mode: "not_configured" }),
    pairedDevices: vi.fn().mockResolvedValue([]),
    mobileGatewayStatus: vi.fn().mockResolvedValue(null),
    refreshMobileGateway: vi.fn().mockResolvedValue(null),
    mobileRelaySettings: vi.fn().mockResolvedValue(null),
    saveMobileRelaySettings: vi.fn(),
    clearMobileRelaySettings: vi.fn(),
    createDevicePairing: vi.fn(),
    modelsOverview: vi.fn().mockResolvedValue({ roles: [] }),
    speechOverview: vi.fn().mockResolvedValue({ roles: [] }),
    ttsOverview: vi.fn().mockResolvedValue({ roles: [] }),
  },
}));

describe("Menu bar preference", () => {
  it("keeps the saved choice after a failed write and changes it after a successful retry", async () => {
    window.localStorage.clear();
    menuBar.isTauriRuntime.mockReturnValue(true);
    let finishEarlierRead!: () => void;
    menuBar.getMenuBarMode.mockImplementationOnce(() => new Promise((resolve) => {
      finishEarlierRead = () => resolve("whileCapturing");
    })).mockResolvedValue("whileCapturing");
    let rejectSave!: (message: string) => void;
    menuBar.setMenuBarMode.mockImplementationOnce(() => new Promise<void>((_resolve, reject) => {
      rejectSave = reject;
    })).mockResolvedValueOnce(undefined);
    const onNotify = vi.fn();
    const user = userEvent.setup();
    try {
      render(<StrictMode><SettingsPageV2 theme="light" onTheme={vi.fn()} onNotify={onNotify} /></StrictMode>);
      const select = screen.getByRole("combobox", { name: "Menu bar" });
      await waitFor(() => expect(select).toHaveValue("whileCapturing"));

      await user.selectOptions(select, "always");
      expect(menuBar.setMenuBarMode).toHaveBeenCalledWith("always");
      expect(select).toHaveValue("whileCapturing");
      expect(select).toBeDisabled();

      await act(async () => rejectSave("The menu bar preference could not be saved."));
      await waitFor(() => expect(select).toBeEnabled());
      expect(select).toHaveValue("whileCapturing");
      expect(onNotify).toHaveBeenCalledWith("The menu bar preference could not be saved.");

      await user.selectOptions(select, "always");
      await waitFor(() => expect(select).toHaveValue("always"));
      expect(onNotify).toHaveBeenCalledWith("Gunther stays in the menu bar.");
      await act(async () => finishEarlierRead());
      expect(select).toHaveValue("always");
    } finally {
      menuBar.isTauriRuntime.mockReturnValue(false);
    }
  });
});

describe("Mobile gateway settings", () => {
  const apiMock = vi.mocked(knowledgeApi);
  const lanGateway: MobileGatewayStatus = {
    enabled: true,
    running: true,
    mode: "lan",
    address: "https://192.168.1.20:8788/api/",
    caFingerprint: "E1:9E:F7:1A:A2:30:5C:CF:5E:6C:41:49:4B:CC:EA:AA:AD:1D:57:CC:07:70:60:25:F2:BD:15:F1:A2:19:6E:27",
    caCertificatePem: "-----BEGIN CERTIFICATE-----\nAQID\n-----END CERTIFICATE-----",
    protocolVersion: 1,
    error: null,
  };
  const relayUrl = "https://relay.example.net";
  const customPhoneUrl = "https://phone.relay.example.net";
  const relayGateway: MobileGatewayStatus = { ...lanGateway, mode: "relay", address: `${customPhoneUrl}/api/` };
  const disconnected: MobileRelaySettings = { enabled: false, url: null, publicUrl: null, tokenSet: false };
  const connected: MobileRelaySettings = { enabled: true, url: relayUrl, publicUrl: customPhoneUrl, tokenSet: true };

  beforeEach(() => {
    window.localStorage.clear();
    apiMock.mobileRelaySettings.mockReset().mockResolvedValue(disconnected);
    apiMock.refreshMobileGateway.mockReset().mockResolvedValue(lanGateway);
    apiMock.mobileGatewayStatus.mockReset().mockResolvedValue(lanGateway);
    apiMock.saveMobileRelaySettings.mockReset();
    apiMock.clearMobileRelaySettings.mockReset();
    apiMock.createDevicePairing.mockResolvedValue({
      pairingId: "pair_0123456789abcdef01234567",
      pairingCode: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQ",
      workspaceId: "wsp_0123456789abcdef0123456789abcdef",
      workspaceName: "My Gunther Workspace",
      protocolVersion: 1,
      scopes: ["api:access", "transcription:stream"],
      createdAt: new Date().toISOString(),
      expiresAt: new Date(Date.now() + 120_000).toISOString(),
    });
  });

  it("refreshes the gateway when opening Devices and falls back on clipboard rejection", async () => {
    const originalExecCommand = document.execCommand;
    const execCommand = vi.fn().mockReturnValue(true);
    document.execCommand = execCommand;
    const onNotify = vi.fn();
    const user = userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(
      new DOMException("Not allowed", "NotAllowedError"),
    );
    try {
      render(<SettingsPageV2 theme="light" onTheme={vi.fn()} onNotify={onNotify} />);
      await user.click(screen.getByRole("button", { name: /Devices/i }));
      await waitFor(() => expect(apiMock.refreshMobileGateway).toHaveBeenCalledTimes(1));
      await waitFor(() => expect(screen.getByText("https://192.168.1.20:8788/api/")).toBeInTheDocument());

      await user.click(screen.getByRole("button", { name: /Generate 2-minute code/i }));
      await waitFor(() => expect(screen.getByRole("button", { name: /Copy all details/i })).toBeEnabled());
      await user.click(screen.getByRole("button", { name: /Copy all details/i }));

      await waitFor(() => expect(execCommand).toHaveBeenCalledWith("copy"));
      expect(writeText).toHaveBeenCalledTimes(1);
      expect(onNotify).toHaveBeenCalledWith("Pairing details copied.");
    } finally {
      writeText.mockRestore();
      document.execCommand = originalExecCommand;
    }
  });

  async function openRelayForm() {
    const user = userEvent.setup();
    const onNotify = vi.fn();
    render(<SettingsPageV2 theme="light" onTheme={vi.fn()} onNotify={onNotify} />);
    expect(apiMock.mobileRelaySettings).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Devices" }));
    const form = within(screen.getByRole("region", { name: "Remote relay" }));
    const save = form.getByRole("button", { name: "Save & connect" });
    const url = form.getByLabelText("Relay URL");
    await waitFor(() => expect(url).toBeEnabled());
    return { user, onNotify, form, save, url, token: form.getByLabelText("Relay token") };
  }

  it("keeps the token for equivalent relay URLs and phone URL edits, then clears it after saving", async () => {
    apiMock.saveMobileRelaySettings.mockResolvedValue(connected);
    apiMock.mobileGatewayStatus.mockResolvedValue(relayGateway);
    const { user, onNotify, form, url, token, save } = await openRelayForm();
    await user.click(screen.getByRole("button", { name: "Generate 2-minute code" }));
    expect(await screen.findByRole("button", { name: "Copy all details" })).toBeEnabled();

    const replacement = "relay-credential-for-test";
    expect(token).toHaveAttribute("type", "password");
    expect(token).toHaveAttribute("autocomplete", "off");
    await user.type(url, relayUrl);
    await user.type(token, replacement);
    const equivalentUrl = "https://RELAY.example.net:443/";
    fireEvent.change(url, { target: { value: equivalentUrl } });
    expect(token).toHaveValue(replacement);
    await user.click(form.getByText("Advanced: custom phone URL (optional)"));
    await user.type(form.getByLabelText("Custom phone URL"), customPhoneUrl);
    expect(token).toHaveValue(replacement);
    await user.click(save);

    expect(apiMock.saveMobileRelaySettings).toHaveBeenCalledExactlyOnceWith({ url: relayUrl, token: replacement, publicUrl: customPhoneUrl });
    expect(await screen.findByText(`${customPhoneUrl}/api/`)).toBeVisible();
    expect(screen.getByText(/Remote relay ready · works from any network/)).toBeVisible();
    expect(apiMock.mobileGatewayStatus).toHaveBeenCalledOnce();
    expect(apiMock.refreshMobileGateway).toHaveBeenCalledOnce();
    expect(token).toHaveValue("");
    expect(token).toHaveAttribute("placeholder", "Saved · leave blank to keep");
    expect(screen.queryByRole("button", { name: "Copy all details" })).not.toBeInTheDocument();
    expect(screen.queryByText(replacement)).not.toBeInTheDocument();
    expect(onNotify).toHaveBeenCalledWith("Remote relay settings saved.");
  });

  it("submits canonical ASCII relay and phone origins with the draft token", async () => {
    const relayOrigin = "https://xn---1-ibcq.example";
    const phoneOrigin = "https://relay.xn--mxahsa5b";
    apiMock.saveMobileRelaySettings.mockResolvedValue({ ...connected, url: relayOrigin, publicUrl: phoneOrigin });
    const { user, form, url, token, save } = await openRelayForm();
    const replacement = "example-relay-replacement";
    fireEvent.change(url, { target: { value: "https://ΟΣ-1.example" } });
    await user.type(token, replacement);
    await user.click(form.getByText("Advanced: custom phone URL (optional)"));
    fireEvent.change(form.getByLabelText("Custom phone URL"), { target: { value: "https://relay.ΕΛΛΑΣ" } });
    await user.click(save);

    expect(apiMock.saveMobileRelaySettings).toHaveBeenCalledExactlyOnceWith({
      url: relayOrigin,
      token: replacement,
      publicUrl: phoneOrigin,
    });
  });

  it("disconnects the relay, clears its form and pairing, and shows the local Wi-Fi address", async () => {
    apiMock.mobileRelaySettings.mockResolvedValue(connected);
    apiMock.refreshMobileGateway.mockResolvedValue(relayGateway);
    apiMock.clearMobileRelaySettings.mockResolvedValue(disconnected);
    const { user, onNotify, form, url, token } = await openRelayForm();
    expect(screen.getByText(`${customPhoneUrl}/api/`)).toBeVisible();
    expect(url).toHaveValue(relayUrl);
    expect(token).toHaveValue("");
    await user.click(screen.getByRole("button", { name: "Generate 2-minute code" }));
    expect(await screen.findByRole("button", { name: "Copy all details" })).toBeEnabled();
    await user.click(form.getByText("Advanced: custom phone URL (optional)"));
    const phoneUrl = form.getByLabelText("Custom phone URL");
    expect(phoneUrl).toHaveValue(customPhoneUrl);

    await user.click(form.getByRole("button", { name: "Use local Wi-Fi" }));

    expect(apiMock.clearMobileRelaySettings).toHaveBeenCalledOnce();
    expect(await screen.findByText(lanGateway.address!)).toBeVisible();
    expect(screen.getByText(/keep both devices on the same network/)).toBeVisible();
    expect(form.queryByRole("button", { name: "Use local Wi-Fi" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy all details" })).not.toBeInTheDocument();
    expect(url).toHaveValue("");
    expect(token).toHaveValue("");
    expect(phoneUrl).toHaveValue("");
    expect(onNotify).toHaveBeenCalledWith("Remote relay disconnected. Local Wi-Fi is selected.");
  });

  it("clears the token draft on a new relay origin and shows feedback for the missing replacement", async () => {
    apiMock.mobileRelaySettings.mockResolvedValue(connected);
    apiMock.refreshMobileGateway.mockResolvedValue(relayGateway);
    apiMock.saveMobileRelaySettings.mockRejectedValue(new ApiRequestError("Request failed with status 422", 422));
    const { user, form, url, token, save } = await openRelayForm();
    expect(token).toHaveAttribute("placeholder", "Saved · leave blank to keep");
    fireEvent.change(url, { target: { value: "https://RELAY.example.net" } });
    expect(token).toHaveAttribute("placeholder", "Saved · leave blank to keep");
    await user.type(token, "example-relay-replacement");

    const nextUrl = "https://next.example.net";
    fireEvent.change(url, { target: { value: nextUrl } });
    expect(token).toHaveValue("");
    expect(token).toHaveAttribute("placeholder", "Enter relay token");
    await user.click(save);

    expect(apiMock.saveMobileRelaySettings).toHaveBeenCalledExactlyOnceWith({ url: nextUrl, publicUrl: customPhoneUrl });
    expect(await form.findByRole("alert")).toHaveTextContent("Enter the relay token for this server address.");
    expect(form.getByRole("button", { name: "Use local Wi-Fi" })).toBeEnabled();
    expect(apiMock.mobileGatewayStatus).not.toHaveBeenCalled();
    expect(screen.getByText(`${customPhoneUrl}/api/`)).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(apiMock.mobileRelaySettings).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(save).toBeEnabled());
    expect(url).toHaveValue(nextUrl);
  });

  it("requires a nonblank URL to save and leaves disconnection to Use local Wi-Fi", async () => {
    apiMock.mobileRelaySettings.mockResolvedValue(connected);
    const { user, form, url, save } = await openRelayForm();
    expect(save).toBeEnabled();
    await user.clear(url);

    expect(save).toBeDisabled();
    expect(form.getByRole("button", { name: "Use local Wi-Fi" })).toBeEnabled();
    fireEvent.submit(save.closest("form")!);
    expect(apiMock.saveMobileRelaySettings).not.toHaveBeenCalled();
    expect(apiMock.clearMobileRelaySettings).not.toHaveBeenCalled();
  });

  it("keeps input editing available while the gateway refresh is pending", async () => {
    let finishRefresh!: (status: MobileGatewayStatus) => void;
    apiMock.refreshMobileGateway.mockReturnValueOnce(new Promise((resolve) => { finishRefresh = resolve; }));
    const { user, url, token, save } = await openRelayForm();
    expect(url).toBeEnabled();
    expect(token).toBeEnabled();

    await user.type(url, relayUrl);
    expect(url).toHaveValue(relayUrl);
    expect(save).toBeDisabled();
    await act(async () => { finishRefresh(lanGateway); });
    expect(save).toBeEnabled();
  });

  it("allows Use local Wi-Fi to clear the backend's invalid saved relay error", async () => {
    const error = "Saved relay settings are invalid. Re-enter or clear them in Settings → Devices.";
    apiMock.mobileRelaySettings.mockResolvedValue({ ...disconnected, error });
    apiMock.refreshMobileGateway.mockResolvedValue({ ...relayGateway, running: false, address: null, error });
    apiMock.clearMobileRelaySettings.mockResolvedValue(disconnected);
    const { user, form, save } = await openRelayForm();
    expect(form.getByRole("alert")).toHaveTextContent(error);
    expect(save).toBeDisabled();

    await user.click(form.getByRole("button", { name: "Use local Wi-Fi" }));

    expect(apiMock.clearMobileRelaySettings).toHaveBeenCalledOnce();
    expect(await screen.findByText(lanGateway.address!)).toBeVisible();
    expect(form.queryByRole("alert")).not.toBeInTheDocument();
    expect(form.queryByRole("button", { name: "Use local Wi-Fi" })).not.toBeInTheDocument();
  });

  it("explains a validation error for matching normalized relay and phone origins", async () => {
    apiMock.saveMobileRelaySettings.mockRejectedValue(new ApiRequestError("Request failed with status 422", 422));
    const { user, form, url, save } = await openRelayForm();
    fireEvent.change(url, { target: { value: relayUrl } });
    await user.click(form.getByText("Advanced: custom phone URL (optional)"));
    fireEvent.change(form.getByLabelText("Custom phone URL"), { target: { value: "https://RELAY.example.net:443/" } });
    await user.click(save);

    expect(await form.findByRole("alert")).toHaveTextContent("Public phone URL must differ from the relay URL.");
  });

  it("omits the token while the relay URL is invalid and clears it when the URL is replaced", async () => {
    apiMock.saveMobileRelaySettings.mockRejectedValue(new ApiRequestError("Request failed with status 422", 422));
    const { user, form, url, token, save } = await openRelayForm();
    const invalidUrl = "http://relay.example.net";
    fireEvent.change(url, { target: { value: invalidUrl } });
    await user.type(token, "example-relay-replacement");
    await user.click(save);

    expect(apiMock.saveMobileRelaySettings).toHaveBeenCalledExactlyOnceWith({ url: invalidUrl, publicUrl: null });
    expect(await form.findByRole("alert")).toHaveTextContent("Use valid HTTPS origins for the URLs and a relay token of 16 to 512 characters without whitespace.");
    fireEvent.change(url, { target: { value: relayUrl } });
    expect(token).toHaveValue("");
  });

  it("reads back committed settings if the gateway refresh fails after a save", async () => {
    apiMock.mobileRelaySettings.mockResolvedValueOnce(disconnected).mockResolvedValue(connected);
    apiMock.saveMobileRelaySettings.mockRejectedValue(new ApiRequestError("Request failed with status 503", 503));
    apiMock.mobileGatewayStatus.mockResolvedValue({ ...relayGateway, running: false, address: null, error: "The relay gateway could not start." });
    const { user, form, url, token, save } = await openRelayForm();
    await user.click(screen.getByRole("button", { name: "Generate 2-minute code" }));
    expect(await screen.findByRole("button", { name: "Copy all details" })).toBeEnabled();
    await user.type(url, relayUrl);
    await user.type(token, "example-relay-credential");
    await user.click(save);

    expect(await form.findByRole("alert")).toHaveTextContent("Could not confirm the relay change.");
    expect(apiMock.mobileRelaySettings).toHaveBeenCalledTimes(2);
    expect(form.getByRole("button", { name: "Use local Wi-Fi" })).toBeEnabled();
    expect(token).toHaveValue("");
    expect(token).toHaveAttribute("placeholder", "Saved · leave blank to keep");
    expect(screen.getByText("The relay gateway could not start.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Copy all details" })).not.toBeInTheDocument();
  });
});

describe("CaptureSheet web snapshots", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
  });

  const renderSheet = (workspaceId: string | null = null) => {
    const onCaptured = vi.fn().mockResolvedValue(undefined);
    render(
      <CaptureSheet
        open
        bases={[]}
        workspaceId={workspaceId}
        onClose={vi.fn()}
        onCaptured={onCaptured}
        onAssetCaptured={vi.fn().mockResolvedValue(undefined)}
      />,
    );
    return onCaptured;
  };

  it("separates the page URL from notes and sends a normalized snapshot request", async () => {
    const user = userEvent.setup();
    const onCaptured = renderSheet("wsp_primary");

    await user.click(screen.getByRole("tab", { name: /Web page/i }));
    await user.type(screen.getByRole("textbox", { name: "Web page URL" }), "example.org/article#section");
    await user.type(screen.getByRole("textbox", { name: "Title" }), "Primary article");
    await user.type(screen.getByRole("textbox", { name: "Source content" }), "Preserve the methods section.");
    await user.click(screen.getByRole("button", { name: /Save web page/i }));

    await waitFor(() => expect(onCaptured).toHaveBeenCalledOnce());
    expect(onCaptured).toHaveBeenCalledWith(
      "Primary article",
      null,
      "Preserve the methods section.",
      "link",
      expect.stringMatching(/^cap-\d+-[a-z0-9]{6}$/),
      "https://example.org/article",
      "wsp_primary",
    );
  });

  it("does not enable capture for embedded credentials or non-http URLs", async () => {
    const user = userEvent.setup();
    renderSheet();

    await user.click(screen.getByRole("tab", { name: /Web page/i }));
    const url = screen.getByRole("textbox", { name: "Web page URL" });
    const submit = screen.getByRole("button", { name: /Save web page/i });
    await user.type(url, "https://user:secret@example.org/private");
    expect(submit).toBeDisabled();
    await user.clear(url);
    await user.type(url, "file:///etc/passwd");
    expect(submit).toBeDisabled();
  });

  it("quarantines a damaged local queue without losing the new capture", async () => {
    window.localStorage.setItem("gunther:local-captures", "{damaged-json");
    const user = userEvent.setup();
    const onCaptured = renderSheet("wsp_primary");

    const content = "Do not lose this note.";
    await user.type(screen.getByRole("textbox", { name: "Source content" }), `  ${content}  `);
    await user.click(screen.getByRole("button", { name: /Save note/i }));

    await waitFor(() => expect(onCaptured).toHaveBeenCalledOnce());
    expect(window.localStorage.getItem("gunther:local-captures-quarantine")).toContain("{damaged-json");
    const [queued] = JSON.parse(window.localStorage.getItem("gunther:local-captures") ?? "[]");
    expect(queued).toMatchObject({
      title: "Untitled source", content, kind: "note", workspaceId: "wsp_primary",
    });
    expect(onCaptured).toHaveBeenCalledExactlyOnceWith(
      queued.title, null, queued.content, "note", queued.id, undefined, "wsp_primary",
    );
  });
});

describe("CaptureSheet overlay dismissal", () => {
  function renderOverlay() {
    const onClose = vi.fn();
    const onSearch = vi.fn();
    render(<CaptureSheet open bases={[]} onClose={onClose} onSearch={onSearch} onCaptured={vi.fn()} onAssetCaptured={vi.fn()} />);
    return { onClose, onSearch };
  }

  it.each(["backdrop", "Close capture", "Search your knowledge"])("checks unsaved work before dismissal via %s", async (action) => {
    const user = userEvent.setup();
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    const { onClose, onSearch } = renderOverlay();
    const source = screen.getByRole("textbox", { name: "Source content" });
    await user.type(source, "Keep this draft while I decide.");
    const dismiss = async () => {
      if (action === "backdrop") fireEvent.mouseDown(screen.getByRole("dialog", { name: "Capture something" }));
      else await user.click(screen.getByRole("button", { name: action }));
    };

    await dismiss();
    expect(confirm).toHaveBeenCalledExactlyOnceWith("Discard this unsaved Capture? This cannot be undone.");
    expect(onClose).not.toHaveBeenCalled();
    expect(onSearch).not.toHaveBeenCalled();
    expect(source).toHaveValue("Keep this draft while I decide.");

    await dismiss();
    expect(confirm).toHaveBeenCalledTimes(2);
    expect(onClose).toHaveBeenCalledOnce();
    expect(onSearch).toHaveBeenCalledTimes(action === "Search your knowledge" ? 1 : 0);
  });

  it("dismisses an empty overlay on backdrop press without confirmation", () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const { onClose } = renderOverlay();
    fireEvent.mouseDown(screen.getByRole("dialog", { name: "Capture something" }));
    expect(onClose).toHaveBeenCalledOnce();
    expect(confirm).not.toHaveBeenCalled();
  });

  it("minimizes an open microphone request on Escape and keeps the note beside it", async () => {
    const user = userEvent.setup();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const onClose = vi.fn();
    let denyMicrophone!: (error: DOMException) => void;
    const pending = new Promise<MediaStream>((_resolve, reject) => { denyMicrophone = reject; });
    const getUserMedia = vi.fn().mockReturnValue(pending);
    const originalMedia = Object.getOwnPropertyDescriptor(navigator, "mediaDevices");
    Object.defineProperty(navigator, "mediaDevices", { configurable: true, value: { getUserMedia } });
    vi.spyOn(navigator, "platform", "get").mockReturnValue("Win32");
    vi.spyOn(recordingSpool, "assertRecordingSpoolAvailable").mockResolvedValue(undefined);
    const view = render(<>
      <main data-testid="workspace" />
      <CaptureSheet open bases={[]} workspaceId="wsp_primary" onClose={onClose} onCaptured={vi.fn()} onAssetCaptured={vi.fn()} />
    </>);
    try {
      await user.type(screen.getByRole("textbox", { name: "Source content" }), "A note beside the recording.");
      await user.click(screen.getByRole("tab", { name: "Recording" }));
      await user.click(screen.getByRole("button", { name: "Start recording" }));
      await waitFor(() => expect(getUserMedia).toHaveBeenCalledOnce());
      expect(screen.getByTestId("workspace")).toHaveAttribute("inert");

      await user.keyboard("{Escape}");
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(screen.getByTestId("workspace")).not.toHaveAttribute("inert");
      expect(onClose).not.toHaveBeenCalled();
      expect(confirm).not.toHaveBeenCalled();

      await user.click(screen.getByRole("button", { name: "Expand recording" }));
      await user.click(screen.getByRole("tab", { name: "Note" }));
      expect(screen.getByRole("textbox", { name: "Source content" })).toHaveValue("A note beside the recording.");
      await user.click(screen.getByRole("tab", { name: /^Recording\b/ }));
      await user.keyboard("{Escape}");
      await act(async () => { denyMicrophone(new DOMException("Denied", "NotAllowedError")); });
      expect(screen.getByRole("alert")).toHaveTextContent("Allow Gunther to use the microphone in your system settings");
    } finally {
      view.unmount();
      if (originalMedia) Object.defineProperty(navigator, "mediaDevices", originalMedia);
      else Reflect.deleteProperty(navigator, "mediaDevices");
    }
  });
});

describe("CaptureSheet native window surface", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
  });

  it("renders as a non-modal movable surface and hides without unmounting its content", async () => {
    const user = userEvent.setup();
    const onHide = vi.fn();
    const onClose = vi.fn();
    const onRecorderSnapshot = vi.fn();
    const view = render(
      <CaptureSheet
        open
        surface="window"
        bases={[]}
        workspaceId="wsp_primary"
        initialKind="note"
        onHide={onHide}
        onClose={onClose}
        onRecorderSnapshot={onRecorderSnapshot}
        onCaptured={vi.fn()}
        onAssetCaptured={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    expect(view.container.querySelector(".capture-window-surface")).toBeInTheDocument();
    expect(view.container.querySelector(".atlas-overlay")).not.toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Source content" })).toBeInTheDocument();
    expect(onRecorderSnapshot).toHaveBeenCalledWith(expect.objectContaining({ phase: "idle" }), "", false);

    await user.click(screen.getByRole("button", { name: "Hide to menu bar" }));

    expect(onHide).toHaveBeenCalledOnce();
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole("textbox", { name: "Source content" })).toBeInTheDocument();
  });

  it("reports unsaved text immediately and clears ownership when the draft is cleared", async () => {
    const user = userEvent.setup();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const onRecorderSnapshot = vi.fn();
    render(
      <CaptureSheet
        open
        surface="window"
        bases={[]}
        workspaceId="wsp_primary"
        initialKind="note"
        onClose={vi.fn()}
        onRecorderSnapshot={onRecorderSnapshot}
        onCaptured={vi.fn()}
        onAssetCaptured={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    await user.type(screen.getByRole("textbox", { name: "Title" }), "Unfiled thought");
    await user.type(screen.getByRole("textbox", { name: "Source content" }), "Still needs review.");
    await waitFor(() => expect(onRecorderSnapshot).toHaveBeenLastCalledWith(
      expect.objectContaining({ phase: "idle" }),
      "Unfiled thought",
      true,
    ));

    await user.click(screen.getByRole("button", { name: "Discard this capture" }));
    await waitFor(() => expect(onRecorderSnapshot).toHaveBeenLastCalledWith(
      expect.objectContaining({ phase: "idle" }),
      "",
      false,
    ));
    expect(confirm).toHaveBeenCalledOnce();
    confirm.mockRestore();
  });

  it("does not discard an in-progress Capture when Back is cancelled", async () => {
    const user = userEvent.setup();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    render(
      <CaptureSheet
        open
        surface="window"
        bases={[]}
        workspaceId="wsp_primary"
        initialKind="link"
        onClose={vi.fn()}
        onCaptured={vi.fn()}
        onAssetCaptured={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    const url = screen.getByRole("textbox", { name: "Web page URL" });
    await user.type(url, "example.org/keep-me");
    await user.click(screen.getByRole("button", { name: "Discard this capture" }));

    expect(confirm).toHaveBeenCalledOnce();
    expect(screen.getByRole("textbox", { name: "Web page URL" })).toHaveValue("example.org/keep-me");
    confirm.mockRestore();
  });
});
