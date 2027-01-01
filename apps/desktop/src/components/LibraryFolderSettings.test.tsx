// @vitest-environment jsdom
import "../test/setup";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LibraryFolderSettings } from "./LibraryFolderSettings";

const api = vi.hoisted(() => ({ storage: vi.fn(), revealLibraryFolder: vi.fn(), exportRedactedSettings: vi.fn() }));
vi.mock("../api", () => ({ knowledgeApi: api }));
const saveBlob = vi.hoisted(() => vi.fn());
vi.mock("../saveBlob", () => ({ saveBlob }));
const desktop = vi.hoisted(() => ({ libraryLocation: vi.fn(), pickLibraryDestination: vi.fn(), moveLibraries: vi.fn() }));
vi.mock("../libraryLocation", () => desktop);

const renderSettings = () => {
  const props = { onNotify: vi.fn(), onCopy: vi.fn() };
  return { ...render(<LibraryFolderSettings {...props} />), props };
};
const folders = (libraryRoot: string) => ({ libraryRoot, foldersEnabled: true, problem: null, lastSyncedAt: "2026-09-28T09:00:00Z", lastError: null });

describe("LibraryFolderSettings", () => {
  afterEach(() => vi.unstubAllGlobals());

  beforeEach(() => {
    Object.values(api).forEach((mock) => mock.mockReset());
    Object.values(desktop).forEach((mock) => mock.mockReset());
    saveBlob.mockReset();
    api.revealLibraryFolder.mockResolvedValue({ opened: true });
    desktop.libraryLocation.mockResolvedValue(null);
  });

  it("shows where libraries live and opens or copies that folder", async () => {
    api.storage.mockResolvedValue(folders("/Users/keke/Gunther"));
    const { props } = renderSettings();
    expect(await screen.findByText("/Users/keke/Gunther")).toBeInTheDocument();
    expect(screen.getByText(/Updated/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /Show in Finder|Open folder/ }));
    expect(api.revealLibraryFolder).toHaveBeenCalledOnce();
    expect(api.storage).toHaveBeenCalledExactlyOnceWith(true);
    await userEvent.click(screen.getByRole("button", { name: "Copy library folder path" }));
    expect(props.onCopy).toHaveBeenCalledWith("Library folder path", "/Users/keke/Gunther");
    // Outside the installed app there is nothing here to move it with.
    expect(screen.queryByRole("button", { name: /Change/ })).not.toBeInTheDocument();
  });

  it("moves the libraries to a folder picked in the installed app", async () => {
    api.storage.mockResolvedValueOnce(folders("/Users/keke/Gunther")).mockResolvedValue(folders("/Users/keke/Documents/Gunther"));
    desktop.libraryLocation.mockResolvedValue({ chosen: null, canChange: true });
    desktop.pickLibraryDestination.mockResolvedValue("/Users/keke/Documents/Gunther");
    desktop.moveLibraries.mockResolvedValue("/Users/keke/Documents/Gunther");
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const { props } = renderSettings();
    await userEvent.click(await screen.findByRole("button", { name: "Change…" }));
    expect(desktop.pickLibraryDestination).toHaveBeenCalledWith("/Users/keke/Gunther");
    expect(confirm.mock.calls[0]?.[0]).toContain("/Users/keke/Documents/Gunther");
    expect(desktop.moveLibraries).toHaveBeenCalledWith("/Users/keke/Gunther", "/Users/keke/Documents/Gunther");
    expect(await screen.findByText("/Users/keke/Documents/Gunther")).toBeInTheDocument();
    expect(props.onNotify).toHaveBeenCalledWith("Your libraries now live in /Users/keke/Documents/Gunther.");
    confirm.mockRestore();
  });

  it("says why a picked folder cannot be used, and moves nothing", async () => {
    api.storage.mockResolvedValue(folders("/Users/keke/Gunther"));
    desktop.libraryLocation.mockResolvedValue({ chosen: null, canChange: true });
    desktop.pickLibraryDestination.mockRejectedValue("The new place cannot be inside the current library folder.");
    const { props } = renderSettings();
    await userEvent.click(await screen.findByRole("button", { name: "Change…" }));
    await waitFor(() => expect(props.onNotify).toHaveBeenCalledWith("The new place cannot be inside the current library folder."));
    expect(desktop.moveLibraries).not.toHaveBeenCalled();
  });

  it("explains how to turn folders on when no root is set", async () => {
    api.storage.mockResolvedValue({ libraryRoot: null, foldersEnabled: false, problem: null, lastSyncedAt: null, lastError: null });
    renderSettings();
    expect(await screen.findByText("Not set")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Show in Finder|Open folder/ })).not.toBeInTheDocument();
  });

  it("says why a configured root is not in use", async () => {
    api.storage.mockResolvedValue({ libraryRoot: "/Users/keke/Gunther", foldersEnabled: false, problem: "/Users/keke/Gunther belongs to another Gunther workspace. Choose another LIBRARY_ROOT.", lastSyncedAt: null, lastError: null });
    renderSettings();
    expect(await screen.findByText("Not in use")).toBeInTheDocument();
    expect(screen.getByText(/belongs to another Gunther workspace/)).toBeInTheDocument();
  });

  it("reports a folder that could not be opened", async () => {
    api.storage.mockResolvedValue({ libraryRoot: "/x", foldersEnabled: true, problem: null, lastSyncedAt: null, lastError: null });
    api.revealLibraryFolder.mockRejectedValue(new Error("No file manager could open the library folder"));
    const { props } = renderSettings();
    await userEvent.click(await screen.findByRole("button", { name: /Show in Finder|Open folder/ }));
    expect(props.onNotify).toHaveBeenCalledWith("No file manager could open the library folder");
  });

  it("keeps the confirmed destination when the status read fails after a successful move", async () => {
    api.storage.mockResolvedValueOnce(folders("/library")).mockRejectedValueOnce(new Error("Cannot check status"));
    desktop.libraryLocation.mockResolvedValue({ chosen: null, canChange: true });
    desktop.pickLibraryDestination.mockResolvedValue("/new");
    desktop.moveLibraries.mockResolvedValue("/new");
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    try {
      const { props } = renderSettings();
      await userEvent.click(await screen.findByRole("button", { name: "Change…" }));
      expect(await screen.findByText("/new")).toBeVisible();
      await waitFor(() => expect(props.onNotify).toHaveBeenCalledExactlyOnceWith(expect.stringMatching(/now live in .+status is unavailable/)));
      expect(desktop.moveLibraries).toHaveBeenCalledOnce();
      expect(screen.queryByText("/library")).toBeNull();
    } finally {
      confirm.mockRestore();
    }
  });

  it("keeps the path locked while reconciling a failed move and reports an unknown location if storage fails too", async () => {
    let rejectRead!: (reason: Error) => void;
    api.storage.mockResolvedValueOnce(folders("/old")).mockReturnValueOnce(new Promise<never>((_, reject) => { rejectRead = reject; }));
    desktop.libraryLocation.mockResolvedValue({ chosen: null, canChange: true });
    desktop.pickLibraryDestination.mockResolvedValue("/picked");
    desktop.moveLibraries.mockRejectedValue(new Error("Move interrupted."));
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    try {
      const { props } = renderSettings();
      await userEvent.click(await screen.findByRole("button", { name: "Change…" }));
      await waitFor(() => expect(api.storage).toHaveBeenCalledTimes(2));
      expect(api.storage.mock.calls).toEqual([[true], [true]]);
      const copy = screen.getByRole("button", { name: "Copy library folder path" });
      const open = screen.getByRole("button", { name: /Show in Finder|Open folder/ });
      expect(copy).toBeDisabled();
      expect(open).toBeDisabled();
      expect(screen.getByRole("button", { name: "Moving…" })).toBeDisabled();
      rejectRead(new Error("Reconnecting"));
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(/location could not be verified/);
      expect(alert).not.toHaveTextContent("The folder moved");
      expect(screen.queryByText("/old")).not.toBeInTheDocument();
      expect(copy).toBeDisabled();
      expect(open).toBeDisabled();
      expect(screen.getByRole("button", { name: "Change…" })).toBeDisabled();
      expect(props.onNotify).toHaveBeenCalledExactlyOnceWith("Move interrupted.");
      expect(props.onCopy).not.toHaveBeenCalled();
      expect(api.revealLibraryFolder).not.toHaveBeenCalled();
    } finally {
      confirm.mockRestore();
    }
  });

  it("uses the verified location after the native command rejects and the service reconnects", async () => {
    api.storage.mockResolvedValueOnce(folders("/old")).mockResolvedValueOnce(folders("/active"));
    desktop.libraryLocation.mockResolvedValue({ chosen: null, canChange: true });
    desktop.pickLibraryDestination.mockResolvedValue("/suggested");
    desktop.moveLibraries.mockRejectedValue(new Error("Interrupted."));
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    try {
      const { props } = renderSettings();
      await userEvent.click(await screen.findByRole("button", { name: "Change…" }));
      expect(await screen.findByText("/active")).toBeVisible();
      await userEvent.click(screen.getByRole("button", { name: "Copy library folder path" }));
      expect(props.onCopy).toHaveBeenCalledWith("Library folder path", "/active");
      expect(screen.queryByRole("alert")).toBeNull();
    } finally {
      confirm.mockRestore();
    }
  });

  it("asks the shared save dialog to write the redacted JSON and reports a successful save", async () => {
    const lastBackupAt = "2026-09-30T08:00:00Z";
    api.storage.mockResolvedValue({ ...folders("/library"), usedBytes: 1_024, quotaBytes: 8_192, trashRetentionDays: 15, lastBackupAt });
    const settings = { version: 1, settings: { theme: "light" } };
    api.exportRedactedSettings.mockResolvedValue(settings);
    const { props } = renderSettings();
    expect(await screen.findByText("1 KB used of 8 KB")).toBeVisible();
    expect(screen.getByText(/15 days/)).toBeVisible();
    expect(screen.getByText(new Date(lastBackupAt).toLocaleString())).toBeVisible();
    expect(screen.getByText(/custom transcription vocabulary/)).toHaveTextContent(/omits API keys, tokens and other secrets/);
    saveBlob.mockResolvedValue(true);
    await userEvent.click(screen.getByRole("button", { name: "Export settings (redacted)" }));
    expect(saveBlob).toHaveBeenCalledExactlyOnceWith(expect.any(Blob), "settings-redacted.json");
    const blob = saveBlob.mock.calls[0]![0] as Blob;
    expect(blob.type).toBe("application/json");
    const reader = new FileReader();
    const contents = new Promise<string>((resolve, reject) => {
      reader.onload = () => resolve(String(reader.result));
      reader.onerror = () => reject(reader.error);
    });
    reader.readAsText(blob);
    expect(JSON.parse(await contents)).toEqual(settings);
    expect(props.onNotify).toHaveBeenCalledExactlyOnceWith("Redacted settings exported.");
    expect(props.onCopy).not.toHaveBeenCalled();
  });

  it.each(["unsupported", "error"])("offers Copy JSON only by explicit choice after a browser download is %s", async (outcome) => {
    const settings = { version: 1, settings: { theme: "light" }, vocabulary: ["custom term"] };
    api.storage.mockResolvedValue(folders("/library"));
    api.exportRedactedSettings.mockResolvedValue(settings);
    if (outcome === "unsupported") saveBlob.mockResolvedValue(false);
    else saveBlob.mockRejectedValue(new Error("Download unavailable"));
    const { props } = renderSettings();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Export settings (redacted)" }));
    expect(await screen.findByRole("status")).toHaveTextContent(/clipboard/);
    expect(props.onCopy).not.toHaveBeenCalled();
    expect(props.onNotify).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Copy JSON" }));
    expect(props.onCopy).toHaveBeenCalledExactlyOnceWith("Redacted settings", JSON.stringify(settings, null, 2));
    saveBlob.mockResolvedValue(true);
    await user.click(screen.getByRole("button", { name: "Export settings (redacted)" }));
    expect(screen.queryByRole("button", { name: "Copy JSON" })).toBeNull();
  });

  it("reports an export read failure without offering stale JSON", async () => {
    api.storage.mockResolvedValue(folders("/library"));
    api.exportRedactedSettings.mockRejectedValue(new Error("Unavailable"));
    const { props } = renderSettings();
    await userEvent.click(screen.getByRole("button", { name: "Export settings (redacted)" }));
    expect(props.onNotify).toHaveBeenCalledExactlyOnceWith("Settings could not be exported. Please try again.");
    expect(props.onCopy).not.toHaveBeenCalled();
    expect(saveBlob).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "Copy JSON" })).toBeNull();
  });

  it("treats cancellation in the native dialog as a cancelled export", async () => {
    api.storage.mockResolvedValue(folders("/library"));
    api.exportRedactedSettings.mockResolvedValue({ version: 1, settings: {} });
    vi.stubGlobal("__TAURI_INTERNALS__", {});
    saveBlob.mockResolvedValue(false);
    const { props } = renderSettings();
    const button = screen.getByRole("button", { name: "Export settings (redacted)" });
    await userEvent.click(button);
    await waitFor(() => expect(saveBlob).toHaveBeenCalledOnce());
    expect(button).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Copy JSON" })).toBeNull();
    expect(props.onNotify).not.toHaveBeenCalled();
    expect(props.onCopy).not.toHaveBeenCalled();
  });
});
