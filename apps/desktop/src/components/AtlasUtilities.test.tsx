// @vitest-environment jsdom
import "../test/setup";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createKnowledgeBaseSchema } from "@gunther/contracts";
import { StrictMode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { knowledgeApi } from "../api";
import { registerSettingsDirtyGuard } from "../models/askModel";
import { openSettings } from "./SettingsLayout";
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
    pairedDevices: vi.fn().mockResolvedValue([]),
    mobileGatewayStatus: vi.fn().mockResolvedValue(null),
    refreshMobileGateway: vi.fn().mockResolvedValue(null),
    mobileRelaySettings: vi.fn().mockResolvedValue(null),
    storage: vi.fn().mockResolvedValue(null),
    modelsOverview: vi.fn().mockResolvedValue({ roles: [] }),
    speechOverview: vi.fn().mockResolvedValue({ roles: [] }),
    ttsOverview: vi.fn().mockResolvedValue({ roles: [] }),
  },
}));

vi.mock("../models/SpeechSettings", () => ({ SpeechSettings: () => <p>Transcription panel</p> }));
vi.mock("../speech/TtsSettings", () => ({ TtsSettings: () => <p>Playback panel</p> }));

describe("Settings navigation", () => {
  it("keeps focus and the saved model tab when a provider edit vetoes mouse and keyboard navigation", async () => {
    const user = userEvent.setup();
    act(() => openSettings("voice"));
    const { unmount } = render(<SettingsPageV2 theme="light" onTheme={vi.fn()} onNotify={vi.fn()} />);
    expect(screen.getByText("Transcription panel")).toBeVisible();
    const current = screen.getByRole("tab", { name: "Transcription" });
    const other = screen.getByRole("tab", { name: "Read aloud" });
    const unregister = registerSettingsDirtyGuard(() => "Discard this voice provider?");
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    try {
      current.focus();
      await user.keyboard("{ArrowRight}");
      expect(current).toHaveFocus();
      await user.click(other);
      expect(current).toHaveFocus();
      expect(current).toHaveAttribute("aria-selected", "true");
      expect(screen.queryByText("Playback panel")).toBeNull();
      expect(confirm).toHaveBeenCalledTimes(2);
      expect(window.localStorage.getItem("gunther:settings-pane:tab")).toBe("transcription");
      confirm.mockReturnValueOnce(true);
      await user.click(other);
      expect(confirm).toHaveBeenCalledTimes(3);
      expect(other).toHaveFocus();
      expect(screen.getByText("Playback panel")).toBeVisible();
      expect(window.localStorage.getItem("gunther:settings-pane:tab")).toBe("read-aloud");
    } finally {
      unregister();
      confirm.mockRestore();
      unmount();
      window.localStorage.clear();
    }
  });

  it("describes review, direct URL reads and side effects for both approval modes", () => {
    act(() => openSettings("general"));
    render(<SettingsPageV2 theme="light" onTheme={vi.fn()} onNotify={vi.fn()} />);
    const selector = screen.getByRole("combobox", { name: "Tool approval in Ask" });
    expect(selector.closest("label")).toHaveTextContent(/read eligible links you supply directly/);
    expect(selector.closest("label")).toHaveTextContent(/searches, reads and Python/);
    expect(selector.closest("label")).toHaveTextContent(/MCP writes.*approval/);
    expect(within(selector).getByRole("option", { name: "Ask" })).toHaveValue("ask");
    expect(within(selector).getByRole("option", { name: "Auto" })).toHaveValue("auto");
  });
});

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
