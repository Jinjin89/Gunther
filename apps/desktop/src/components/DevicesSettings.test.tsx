// @vitest-environment jsdom
import "../test/setup";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiRequestError, knowledgeApi } from "../api";
import { confirmDiscardSettingsDrafts, MODELS_CHANGED_EVENT } from "../models/askModel";
import type { MobileGatewayStatus, MobileRelaySettings } from "../devicePairing";
import { DevicesSettings } from "./DevicesSettings";
import { trackSettingsWrite } from "./SettingsLayout";

vi.mock("../api", async (importOriginal) => ({
  ...await importOriginal<typeof import("../api")>(),
  knowledgeApi: {
    pairedDevices: vi.fn().mockResolvedValue([]),
    revokePairedDevice: vi.fn(),
    mobileGatewayStatus: vi.fn().mockResolvedValue(null),
    refreshMobileGateway: vi.fn().mockResolvedValue(null),
    mobileRelaySettings: vi.fn().mockResolvedValue(null),
    saveMobileRelaySettings: vi.fn(),
    testMobileRelaySettings: vi.fn(),
    clearMobileRelaySettings: vi.fn(),
    createDevicePairing: vi.fn(),
  },
}));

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
  const pairedPhone = { id: "active", name: "Phone", workspaceId: "desk", platform: "iOS", scopes: [], revokedAt: null, createdAt: new Date().toISOString(), lastUsedAt: null };
  const disconnected: MobileRelaySettings = { enabled: false, url: null, publicUrl: null, tokenSet: false };
  const connected: MobileRelaySettings = { enabled: true, url: relayUrl, publicUrl: customPhoneUrl, tokenSet: true };

  beforeEach(() => {
    apiMock.testMobileRelaySettings.mockReset();
    apiMock.pairedDevices.mockReset().mockResolvedValue([]);
    apiMock.revokePairedDevice.mockReset();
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

describe("Desktop relay probe API", () => {
  it("sends the draft to the probe route and only surfaces safe string validation details", async () => {
    const { knowledgeApi: actual } = await vi.importActual<typeof import("../api")>("../api");
    const draft = { url: "https://relay.example.com", token: "draft-secret-for-test", publicUrl: null };
    const why = "This destination is already assigned.";
    const response = (detail: unknown) => ({ ok: false, status: 422, json: async () => ({ detail }) });
    const fetchMock = vi.fn().mockResolvedValueOnce(response(why))
      .mockResolvedValueOnce(response([{ message: "Invalid", input: draft }]));
    vi.stubGlobal("fetch", fetchMock);
    try {
      await expect(actual.testMobileRelaySettings(draft)).rejects.toMatchObject({ status: 422, message: why });
      const [endpoint, options] = fetchMock.mock.calls[0]!;
      expect(endpoint).toBe("/api/mobile-gateway/relay/test");
      expect(options.method).toBe("POST");
      expect(JSON.parse(options.body)).toEqual(draft);
      await expect(actual.saveMobileRelaySettings(draft)).rejects.toMatchObject({
        status: 422, message: "Request failed with status 422", detail: undefined,
      });
    } finally {
      vi.unstubAllGlobals();
    }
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
      render(<DevicesSettings onNotify={onNotify} />);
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
    const { unmount } = render(<DevicesSettings onNotify={onNotify} />);
    const region = screen.getByRole("region", { name: "Remote relay" });
    await waitFor(() => expect(region.querySelector("fieldset")).toBeEnabled());
    const summary = within(region).getByText("Remote relay");
    if (!summary.closest("details")?.open) await user.click(summary);
    const form = within(region);
    const save = form.getByRole("button", { name: "Save & connect" });
    const url = form.getByLabelText("Relay URL");
    await waitFor(() => expect(url).toBeEnabled());
    return { user, onNotify, unmount, form, save, url, token: form.getByLabelText("Relay token") };
  }

  it.each(["Refresh", "pairing poll"])("keeps a revocation when an older %s returns an active device", async (source) => {
    vi.useFakeTimers();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    try {
      const revoked = { ...pairedPhone, revokedAt: new Date().toISOString() };
      let resolveRead!: (value: typeof pairedPhone[]) => void;
      let commit!: (value: typeof revoked) => void;
      apiMock.pairedDevices.mockResolvedValueOnce([pairedPhone])
        .mockReturnValueOnce(new Promise((resolve) => { resolveRead = resolve; }));
      apiMock.revokePairedDevice.mockReturnValueOnce(new Promise((resolve) => { commit = resolve; }));
      render(<DevicesSettings onNotify={vi.fn()} />);
      await act(async () => vi.advanceTimersByTimeAsync(0));
      if (source === "pairing poll") {
        fireEvent.click(screen.getByRole("button", { name: "Generate 2-minute code" }));
        await act(async () => vi.advanceTimersByTimeAsync(0));
      }
      fireEvent.click(screen.getByRole("button", { name: "Revoke" }));
      expect(apiMock.revokePairedDevice).toHaveBeenCalledExactlyOnceWith(pairedPhone.id);
      if (source === "Refresh") fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
      else await act(async () => vi.advanceTimersByTimeAsync(3_000));
      expect(apiMock.pairedDevices).toHaveBeenCalledTimes(2);
      await act(async () => commit(revoked));
      await act(async () => resolveRead([pairedPhone]));
      expect(screen.getByText("Revoked")).toBeVisible();
      expect(screen.getByText("0 active · 1 revoked")).toBeVisible();
      expect(screen.queryByRole("button", { name: "Revoke" })).toBeNull();
    } finally {
      confirm.mockRestore();
      vi.useRealTimers();
    }
  });

  it("guards unsaved relay fields and a pending save, then releases the guard", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const { user, url, token, save } = await openRelayForm();
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    fireEvent.change(url, { target: { value: relayUrl } });
    expect(confirmDiscardSettingsDrafts()).toBe(false);
    expect(confirm).toHaveBeenCalledWith(expect.stringMatching(/unsaved.*remote relay/i));
    fireEvent.change(url, { target: { value: "" } });
    expect(confirmDiscardSettingsDrafts()).toBe(true);

    fireEvent.change(url, { target: { value: relayUrl } });
    fireEvent.change(token, { target: { value: "new-draft-token" } });
    let finish!: (value: MobileRelaySettings) => void;
    apiMock.saveMobileRelaySettings.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    await user.click(save);
    expect(confirmDiscardSettingsDrafts()).toBe(false);
    expect(confirm).toHaveBeenLastCalledWith(expect.stringMatching(/Remote relay.*saving/i));
    expect(confirm).not.toHaveBeenCalledWith(expect.stringContaining("new-draft-token"));
    await act(async () => finish(connected));
    expect(confirmDiscardSettingsDrafts()).toBe(true);
    expect(confirm).toHaveBeenCalledTimes(2);
  });

  it("omits an unresolved proxy route from gateway and probe results", async () => {
    apiMock.refreshMobileGateway.mockResolvedValue({ ...lanGateway, proxyRoute: "unknown" });
    apiMock.testMobileRelaySettings.mockResolvedValue({ ok: false, message: "Unable to determine route.", proxyRoute: "unknown" });
    const { user, form, url } = await openRelayForm();
    fireEvent.change(url, { target: { value: relayUrl } });
    await user.click(form.getByRole("button", { name: "Test connection" }));
    expect(await form.findByRole("alert")).toHaveTextContent("Unable to determine route.");
    expect(screen.queryByText("Proxy route")).toBeNull();
    expect(screen.queryByText(/Direct|Via proxy/)).toBeNull();
  });

  it("keeps the relay editor open while correcting a validation error in local mode", async () => {
    const problem = "The proposed route is unavailable.";
    apiMock.saveMobileRelaySettings.mockRejectedValueOnce(new ApiRequestError(problem, 422));
    const { user, url, form, save } = await openRelayForm();
    fireEvent.change(url, { target: { value: relayUrl } });
    await user.click(save);
    expect(await form.findByRole("alert")).toHaveTextContent(problem);
    await user.type(url, "/");
    expect(form.queryByRole("alert")).toBeNull();
    expect(url.closest("details")).toHaveAttribute("open");
    expect(url).toBeVisible();
    expect(knowledgeApi.clearMobileRelaySettings).not.toHaveBeenCalled();
  });

  it("keeps the paired-phone notice visible outside the former relay form after disconnect", async () => {
    apiMock.pairedDevices.mockResolvedValue([pairedPhone]);
    apiMock.mobileRelaySettings.mockResolvedValue(connected);
    apiMock.refreshMobileGateway.mockResolvedValue(relayGateway);
    apiMock.clearMobileRelaySettings.mockResolvedValue(disconnected);
    const user = userEvent.setup();
    render(<DevicesSettings onNotify={vi.fn()} />);
    const form = within(screen.getByRole("region", { name: "Remote relay" }));
    const summary = form.getByText("Remote relay");
    const details = summary.closest("details")!;
    await waitFor(() => expect(details.open).toBe(true));
    const disconnect = form.getByRole("button", { name: "Use local Wi-Fi" });
    await waitFor(() => expect(disconnect).toBeEnabled());
    await user.click(disconnect);
    await screen.findByText(lanGateway.address!);
    if (details.open) await user.click(summary);
    const note = screen.getByText(/update the connection address/);
    expect(note).toBeVisible();
    expect(details).not.toContainElement(note);
  });

  it.each(["ready", "failure"] as const)("broadcasts the settled gateway status on mount and manual Refresh (%s)", async (outcome) => {
    const changed = vi.fn();
    window.addEventListener(MODELS_CHANGED_EVENT, changed);
    try {
      const user = userEvent.setup();
      render(<DevicesSettings onNotify={vi.fn()} />);
      await waitFor(() => expect(changed).toHaveBeenCalledOnce());
      if (outcome === "failure") apiMock.refreshMobileGateway.mockRejectedValueOnce(new Error("Unavailable"));
      await user.click(screen.getByRole("button", { name: "Refresh" }));
      await waitFor(() => expect(changed).toHaveBeenCalledTimes(2));
      expect(apiMock.refreshMobileGateway).toHaveBeenCalledTimes(2);
      expect(apiMock.mobileRelaySettings).toHaveBeenCalledTimes(2);
      expect(apiMock.pairedDevices).toHaveBeenCalledTimes(2);
    } finally {
      window.removeEventListener(MODELS_CHANGED_EVENT, changed);
    }
  });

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
    apiMock.saveMobileRelaySettings.mockRejectedValue(new ApiRequestError("Enter the relay token for this server address.", 422));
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
    apiMock.saveMobileRelaySettings.mockRejectedValue(new ApiRequestError("Public phone URL must differ from the relay URL.", 422));
    const { user, form, url, save } = await openRelayForm();
    fireEvent.change(url, { target: { value: relayUrl } });
    await user.click(form.getByText("Advanced: custom phone URL (optional)"));
    fireEvent.change(form.getByLabelText("Custom phone URL"), { target: { value: "https://RELAY.example.net:443/" } });
    await user.click(save);

    expect(await form.findByRole("alert")).toHaveTextContent("Public phone URL must differ from the relay URL.");
  });

  it("omits the token while the relay URL is invalid and clears it when the URL is replaced", async () => {
    apiMock.saveMobileRelaySettings.mockRejectedValue(new ApiRequestError("The relay origin or credential is invalid.", 422));
    const { user, form, url, token, save } = await openRelayForm();
    const invalidUrl = "http://relay.example.net";
    fireEvent.change(url, { target: { value: invalidUrl } });
    await user.type(token, "example-relay-replacement");
    await user.click(save);

    expect(apiMock.saveMobileRelaySettings).toHaveBeenCalledExactlyOnceWith({ url: invalidUrl, publicUrl: null });
    expect(await form.findByRole("alert")).toHaveTextContent("The relay origin or credential is invalid.");
    fireEvent.change(url, { target: { value: relayUrl } });
    expect(token).toHaveValue("");
  });

  it.each([
    { button: "Save & connect", error: new ApiRequestError("Server error", 503), uncertain: true },
    { button: "Use local Wi-Fi", error: new TypeError("Request failed"), uncertain: true },
    { button: "Save & connect", error: new ApiRequestError("Invalid input", 422), uncertain: false },
    { button: "Use local Wi-Fi", error: new ApiRequestError("Cannot clear", 409), uncertain: false },
  ])("reports a rejected $button after leaving Devices ($error)", async ({ button, error, uncertain }) => {
    apiMock.mobileRelaySettings.mockResolvedValue(connected);
    const saving = button === "Save & connect";
    const submit = saving ? apiMock.saveMobileRelaySettings : apiMock.clearMobileRelaySettings;
    let rejectWrite!: (error: Error) => void;
    submit.mockReturnValueOnce(new Promise<never>((_, reject) => { rejectWrite = reject; }));
    const { user, form, token, onNotify, unmount } = await openRelayForm();
    if (saving) fireEvent.change(token, { target: { value: "draft-value" } });
    const changed = vi.fn();
    window.addEventListener(MODELS_CHANGED_EVENT, changed);
    try {
      await user.click(form.getByRole("button", { name: button }));
      expect(submit).toHaveBeenCalledOnce();
      unmount();
      await act(async () => rejectWrite(error));
      const expected = uncertain ? "Could not confirm the relay change. Check the saved settings and gateway status."
        : saving ? "Remote relay settings could not be saved. Try again." : "The remote relay could not be disconnected. Try again.";
      expect(onNotify).toHaveBeenCalledExactlyOnceWith(expected);
      expect(changed).toHaveBeenCalledTimes(uncertain ? 1 : 0);
      expect(apiMock.mobileRelaySettings).toHaveBeenCalledOnce();
    } finally {
      window.removeEventListener(MODELS_CHANGED_EVENT, changed);
    }
  });

  it.each(["probe", "refresh"])("keeps a late relay %s failure quiet after leaving Devices", async (action) => {
    const { user, form, url, onNotify, unmount } = await openRelayForm();
    let rejectRead!: (reason: Error) => void;
    const read = new Promise<never>((_, reject) => { rejectRead = reject; });
    if (action === "probe") {
      apiMock.testMobileRelaySettings.mockReturnValueOnce(read);
      fireEvent.change(url, { target: { value: relayUrl } });
      await user.click(form.getByRole("button", { name: "Test connection" }));
      expect(apiMock.testMobileRelaySettings).toHaveBeenCalledOnce();
    } else {
      apiMock.refreshMobileGateway.mockReturnValueOnce(read);
      await user.click(screen.getByRole("button", { name: "Refresh" }));
      expect(apiMock.refreshMobileGateway).toHaveBeenCalledTimes(2);
    }
    onNotify.mockClear();
    unmount();
    await act(async () => rejectRead(new Error("Request failed")));
    expect(onNotify).not.toHaveBeenCalled();
  });

  it.each(["success", "gateway error", "network error"])(
    "waits for a disconnect from the previous pane before showing the local gateway (%s)", async (outcome) => {
      apiMock.mobileRelaySettings.mockResolvedValue(connected);
      apiMock.refreshMobileGateway.mockResolvedValue(relayGateway);
      let settle!: () => void;
      apiMock.clearMobileRelaySettings.mockReturnValueOnce(new Promise((resolve, reject) => {
        settle = () => {
          apiMock.mobileRelaySettings.mockResolvedValue(disconnected);
          apiMock.mobileGatewayStatus.mockResolvedValue(lanGateway);
          if (outcome === "success") resolve(disconnected);
          else if (outcome === "gateway error") reject(new ApiRequestError("Restart failed", 503));
          else reject(new TypeError("Connection interrupted"));
        };
      }));

      const { user, form, unmount, onNotify } = await openRelayForm();
      await user.click(form.getByRole("button", { name: "Use local Wi-Fi" }));
      expect(apiMock.clearMobileRelaySettings).toHaveBeenCalledOnce();
      const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
      expect(confirmDiscardSettingsDrafts()).toBe(true);
      expect(confirm).toHaveBeenCalledOnce();
      confirm.mockRestore();
      unmount();

      render(<DevicesSettings onNotify={vi.fn()} />);
      expect(await screen.findByText("Loading relay settings…")).toBeInTheDocument();
      expect(apiMock.mobileRelaySettings).toHaveBeenCalledOnce();
      expect(apiMock.mobileGatewayStatus).not.toHaveBeenCalled();
      expect(apiMock.refreshMobileGateway).toHaveBeenCalledOnce();
      await act(async () => settle());
      expect(await screen.findByText(lanGateway.address!)).toBeVisible();
      expect(screen.queryByText(relayGateway.address!)).toBeNull();
      const region = within(screen.getByRole("region", { name: "Remote relay" }));
      await user.click(region.getByText("Remote relay"));
      expect(region.getByLabelText("Relay URL")).toHaveValue("");
      expect(region.queryByRole("button", { name: "Use local Wi-Fi" })).toBeNull();
      expect(apiMock.mobileRelaySettings).toHaveBeenCalledTimes(2);
      expect(apiMock.mobileGatewayStatus).toHaveBeenCalledOnce();
      expect(apiMock.refreshMobileGateway).toHaveBeenCalledOnce();
      expect(onNotify).toHaveBeenCalledWith(expect.stringContaining(outcome === "success"
        ? "Remote relay disconnected" : "Could not confirm the relay change"));
    },
  );

  it("retries overlapping relay and gateway reads and ignores their delayed stale replies", async () => {
    let releaseSettings!: (value: MobileRelaySettings) => void;
    let releaseStatus!: (value: MobileGatewayStatus) => void;
    apiMock.mobileRelaySettings.mockReturnValueOnce(new Promise((resolve) => { releaseSettings = resolve; }))
      .mockResolvedValue(connected);
    apiMock.refreshMobileGateway.mockReturnValueOnce(new Promise((resolve) => { releaseStatus = resolve; }));
    apiMock.mobileGatewayStatus.mockResolvedValue(relayGateway);
    render(<DevicesSettings onNotify={vi.fn()} />);
    await waitFor(() => expect(apiMock.mobileRelaySettings).toHaveBeenCalledOnce());
    await act(async () => { await trackSettingsWrite("devices:relay", async () => connected); });
    expect(await screen.findByText(relayGateway.address!)).toBeVisible();
    await act(async () => {
      releaseSettings(disconnected);
      releaseStatus(lanGateway);
    });
    expect(apiMock.mobileRelaySettings).toHaveBeenCalledTimes(2);
    expect(apiMock.refreshMobileGateway).toHaveBeenCalledOnce();
    expect(apiMock.mobileGatewayStatus).toHaveBeenCalledOnce();
    expect(screen.getByLabelText("Relay URL")).toHaveValue(relayUrl);
    expect(screen.getByText(relayGateway.address!)).toBeVisible();
  });

  it("preserves a newer local draft while applying the committed relay and gateway status", async () => {
    const { url, token } = await openRelayForm();
    const draftUrl = "https://draft.relay.example";
    fireEvent.change(url, { target: { value: draftUrl } });
    fireEvent.change(token, { target: { value: "draft-replacement" } });
    apiMock.mobileRelaySettings.mockResolvedValue(connected);
    apiMock.mobileGatewayStatus.mockResolvedValue(relayGateway);
    await act(async () => { await trackSettingsWrite("devices:relay", async () => connected); });
    expect(await screen.findByText(relayGateway.address!)).toBeVisible();
    expect(url).toHaveValue(draftUrl);
    expect(token).toHaveValue("draft-replacement");
    expect(screen.getByRole("button", { name: "Use local Wi-Fi" })).toBeEnabled();
    expect(apiMock.refreshMobileGateway).toHaveBeenCalledOnce();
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

  it("presents local pairing first and opens relay setup on demand", async () => {
    render(<DevicesSettings onNotify={vi.fn()} />);
    expect(await screen.findByText(lanGateway.address!)).toBeVisible();
    const relay = screen.getByText("Remote relay").closest("details")!;
    expect(relay.open).toBe(false);
    expect(screen.getByText("Mobile connection & pairing").closest("section")).toContainElement(screen.getByRole("button", { name: "Refresh" }));
    expect(screen.getByText("Running")).toBeVisible();
    expect(screen.getByRole("button", { name: "Generate 2-minute code" })).toBeEnabled();
  });

  it("tests the current draft, keeps pairing and reports the tested route without saving", async () => {
    const { user, form, url, token } = await openRelayForm();
    await user.click(screen.getByRole("button", { name: "Generate 2-minute code" }));
    await screen.findByRole("button", { name: "Copy all details" });
    apiMock.testMobileRelaySettings.mockResolvedValue({ ok: true, message: "Reachable", proxyRoute: "proxy (https://proxy.invalid:3128)" });
    fireEvent.change(url, { target: { value: relayUrl } });
    fireEvent.change(token, { target: { value: "draft-relay-credential" } });
    await user.click(form.getByRole("button", { name: "Test connection" }));
    expect(apiMock.testMobileRelaySettings).toHaveBeenCalledExactlyOnceWith({ url: relayUrl, publicUrl: null, token: "draft-relay-credential" });
    expect(await form.findByText(/Reachable/)).toBeVisible();
    expect(form.getByText(/Via proxy/)).toHaveTextContent("proxy.invalid:3128");
    expect(apiMock.saveMobileRelaySettings).not.toHaveBeenCalled();
    expect(apiMock.clearMobileRelaySettings).not.toHaveBeenCalled();
    expect(apiMock.refreshMobileGateway).toHaveBeenCalledOnce();
    expect(screen.getByRole("button", { name: "Copy all details" })).toBeEnabled();
    expect(token).toHaveValue("draft-relay-credential");
    fireEvent.change(url, { target: { value: "https://other.example" } });
    expect(form.queryByText(/Reachable/)).toBeNull();
  });

  it("keeps server validation text for test and save, warns paired phones and broadcasts changes", async () => {
    const why = "That server rejected the proposed route.";
    apiMock.pairedDevices.mockResolvedValue([pairedPhone]);
    apiMock.testMobileRelaySettings.mockRejectedValue(new ApiRequestError(why, 422));
    apiMock.saveMobileRelaySettings.mockRejectedValueOnce(new ApiRequestError(why, 422)).mockResolvedValueOnce(connected);
    const { user, form, url, save } = await openRelayForm();
    const changed = vi.fn();
    window.addEventListener(MODELS_CHANGED_EVENT, changed);
    try {
      fireEvent.change(url, { target: { value: relayUrl } });
      expect(form.getByText(/update the connection address/)).toBeVisible();
      await user.click(form.getByRole("button", { name: "Test connection" }));
      expect(await form.findByRole("alert")).toHaveTextContent(why);
      expect(changed).not.toHaveBeenCalled();
      await user.click(save);
      expect(await form.findByRole("alert")).toHaveTextContent(why);
      expect(changed).not.toHaveBeenCalled();
      await user.click(save);
      await waitFor(() => expect(changed).toHaveBeenCalledOnce());
    } finally {
      window.removeEventListener(MODELS_CHANGED_EVENT, changed);
    }
  });

  it.each(["running", "error", "disabled", "unmount"] as const)("polls transitions and stops at %s", async (end) => {
    vi.useFakeTimers();
    try {
      apiMock.refreshMobileGateway.mockResolvedValue({ ...relayGateway, running: false, phase: "starting" });
      apiMock.mobileGatewayStatus.mockResolvedValueOnce({ ...relayGateway, running: false, phase: "retrying",
        error: "Waiting for the relay", nextRetryAt: new Date(Date.now() + 5_000).toISOString(), proxyRoute: "direct" })
        .mockResolvedValueOnce({ ...relayGateway, phase: end === "unmount" ? "retrying" : end, running: end === "running" });
      const view = render(<DevicesSettings onNotify={vi.fn()} />);
      await act(async () => vi.advanceTimersByTimeAsync(0));
      expect(screen.getByText("Starting…")).toBeVisible();
      await act(async () => vi.advanceTimersByTimeAsync(2_499));
      expect(apiMock.mobileGatewayStatus).not.toHaveBeenCalled();
      await act(async () => vi.advanceTimersByTimeAsync(1));
      expect(screen.getByText("Retrying…")).toBeVisible();
      expect(screen.getByText(/Waiting for the relay/)).toBeVisible();
      expect(screen.getByText(/Direct/)).toBeVisible();
      if (end === "unmount") view.unmount();
      await act(async () => vi.advanceTimersByTimeAsync(10_000));
      expect(apiMock.mobileGatewayStatus).toHaveBeenCalledTimes(end === "unmount" ? 1 : 2);
      expect(apiMock.refreshMobileGateway).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });
});
