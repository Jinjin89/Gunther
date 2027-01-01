import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { buildDownloadFilename, saveBlob } from "./saveBlob";

const dialogMock = vi.hoisted(() => ({
  save: vi.fn<(opts?: { defaultPath?: string }) => Promise<string | null>>(),
  message: vi.fn<(text: string, opts?: { title?: string; kind?: string }) => Promise<void>>(),
}));
const fsMock = vi.hoisted(() => ({
  writeFile: vi.fn<(path: string, data: Uint8Array) => Promise<void>>(),
}));

vi.mock("@tauri-apps/plugin-dialog", () => dialogMock);
vi.mock("@tauri-apps/plugin-fs", () => fsMock);

const tauriWindow = window as Window & { __TAURI_INTERNALS__?: Record<string, unknown> };

async function blobBytes(blob: Blob): Promise<Uint8Array> {
  if (typeof blob.arrayBuffer === "function") {
    return new Uint8Array(await blob.arrayBuffer());
  }
  return new Uint8Array(await new Response(blob).arrayBuffer());
}

describe("saveBlob", () => {
  const originalCreate = URL.createObjectURL;
  const originalRevoke = URL.revokeObjectURL;
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers();
    delete tauriWindow.__TAURI_INTERNALS__;
  });

  afterEach(() => {
    delete tauriWindow.__TAURI_INTERNALS__;
    URL.createObjectURL = originalCreate;
    URL.revokeObjectURL = originalRevoke;
    globalThis.fetch = originalFetch;
    vi.useRealTimers();
    document.body.innerHTML = "";
  });

  it("uses an object URL anchor download outside Tauri and revokes it later", async () => {
    const createObjectURL = vi.fn(() => "blob:http://localhost/abc");
    const revokeObjectURL = vi.fn();
    URL.createObjectURL = createObjectURL;
    URL.revokeObjectURL = revokeObjectURL;
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      expect(this.getAttribute("download")).toBe("report.pdf");
      expect(this.getAttribute("href")).toBe("blob:http://localhost/abc");
    });

    const blob = new Blob(["hello world"], { type: "text/plain" });
    await expect(saveBlob(blob, "nested/path/report.pdf")).resolves.toBe(true);

    expect(createObjectURL).toHaveBeenCalledExactlyOnceWith(blob);
    expect(click).toHaveBeenCalledTimes(1);
    expect(dialogMock.save).not.toHaveBeenCalled();
    expect(fsMock.writeFile).not.toHaveBeenCalled();

    vi.advanceTimersByTime(60_000);
    expect(revokeObjectURL).toHaveBeenCalledExactlyOnceWith("blob:http://localhost/abc");
    click.mockRestore();
  });

  it.each(["download", "createObjectURL"])("leaves the page alone when the browser lacks %s", async (missing) => {
    const create = vi.fn();
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click");
    vi.stubGlobal("URL", { createObjectURL: missing === "createObjectURL" ? undefined : create });
    const createElement = vi.spyOn(document, "createElement");
    if (missing === "download") {
      // Simulate an anchor without a download attribute.
      createElement.mockReturnValueOnce(document.createElement("span"));
    }
    try {
      await expect(saveBlob(new Blob(["data"]), "settings.json")).resolves.toBe(false);
      expect(create).not.toHaveBeenCalled();
      expect(click).not.toHaveBeenCalled();
      expect(document.body).toBeEmptyDOMElement();
    } finally {
      createElement.mockRestore();
      click.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it("writes exact bytes via Tauri dialog and fs without calling fetch or createObjectURL", async () => {
    tauriWindow.__TAURI_INTERNALS__ = {};
    const fetchSpy = vi.fn();
    globalThis.fetch = fetchSpy as typeof fetch;
    const createObjectURL = vi.fn();
    URL.createObjectURL = createObjectURL;
    dialogMock.save.mockResolvedValue("/Users/me/Downloads/export.json");
    fsMock.writeFile.mockResolvedValue(undefined);

    const payload = new Uint8Array([0, 1, 2, 127, 255]);
    const blob = new Blob([payload], { type: "application/octet-stream" });

    await expect(saveBlob(blob, "export.json")).resolves.toBe(true);

    expect(dialogMock.save).toHaveBeenCalledExactlyOnceWith({ defaultPath: "export.json" });
    expect(fsMock.writeFile).toHaveBeenCalledTimes(1);
    const [writtenPath, writtenBytes] = fsMock.writeFile.mock.calls[0]!;
    expect(writtenPath).toBe("/Users/me/Downloads/export.json");
    expect(writtenBytes).toEqual(await blobBytes(blob));
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(createObjectURL).not.toHaveBeenCalled();
    expect(dialogMock.message).not.toHaveBeenCalled();
  });

  it("returns false silently when the Tauri save dialog is cancelled", async () => {
    tauriWindow.__TAURI_INTERNALS__ = {};
    dialogMock.save.mockResolvedValue(null);

    await expect(saveBlob(new Blob(["abc"]), "notes.md")).resolves.toBe(false);

    expect(fsMock.writeFile).not.toHaveBeenCalled();
    expect(dialogMock.message).not.toHaveBeenCalled();
  });

  it("sanitizes unsafe filenames before passing defaultPath to the save dialog", async () => {
    tauriWindow.__TAURI_INTERNALS__ = {};
    dialogMock.save.mockResolvedValue(null);

    const cases: Array<[string, string]> = [
      ["../../etc/passwd", "passwd"],
      ["dir\\sub/file.pdf", "file.pdf"],
      ["...hidden.txt", "hidden.txt"],
      ["a/b\u0000\nname.md", "bname.md"],
      ["...", "download"],
      ["/", "download"],
      ["", "download"],
    ];

    for (const [input, expected] of cases) {
      dialogMock.save.mockClear();
      await saveBlob(new Blob(["x"]), input);
      expect(dialogMock.save).toHaveBeenCalledWith({ defaultPath: expected });
    }
  });

  it("shows an error dialog and returns false when writing fails in Tauri", async () => {
    tauriWindow.__TAURI_INTERNALS__ = {};
    dialogMock.save.mockResolvedValue("/readonly/file.txt");
    fsMock.writeFile.mockRejectedValue(new Error("Permission denied"));
    dialogMock.message.mockResolvedValue(undefined);

    await expect(saveBlob(new Blob(["data"]), "file.txt")).resolves.toBe(false);

    expect(dialogMock.message).toHaveBeenCalledExactlyOnceWith("Permission denied", {
      title: "The file could not be saved",
      kind: "error",
    });
  });

  it("aborts silently when shouldCommit returns false before or after the save dialog", async () => {
    tauriWindow.__TAURI_INTERNALS__ = {};

    // Aborted before dialog opens
    await expect(saveBlob(new Blob(["data"]), "file.txt", { shouldCommit: () => false })).resolves.toBe(false);
    expect(dialogMock.save).not.toHaveBeenCalled();
    expect(fsMock.writeFile).not.toHaveBeenCalled();

    // Aborted after dialog resolves
    let allow = true;
    dialogMock.save.mockImplementation(async () => {
      allow = false;
      return "/tmp/file.txt";
    });
    await expect(saveBlob(new Blob(["data"]), "file.txt", { shouldCommit: () => allow })).resolves.toBe(false);
    expect(dialogMock.save).toHaveBeenCalledTimes(1);
    expect(fsMock.writeFile).not.toHaveBeenCalled();
  });

  it("aborts silently when shouldCommit turns false during async blob.arrayBuffer()", async () => {
    tauriWindow.__TAURI_INTERNALS__ = {};
    let allow = true;
    dialogMock.save.mockResolvedValue("/tmp/export.opml");
    const blob = new Blob(["<opml/>"], { type: "application/xml" });
    Object.defineProperty(blob, "arrayBuffer", {
      value: async () => {
        allow = false;
        return new TextEncoder().encode("<opml/>").buffer;
      },
    });

    await expect(saveBlob(blob, "export.opml", { shouldCommit: () => allow })).resolves.toBe(false);
    expect(dialogMock.save).toHaveBeenCalledTimes(1);
    expect(fsMock.writeFile).not.toHaveBeenCalled();
    expect(dialogMock.message).not.toHaveBeenCalled();
  });

  it("bounds CJK filenames to <= 200 UTF-8 bytes while preserving extension and strips illegal chars", async () => {
    tauriWindow.__TAURI_INTERNALS__ = {};
    dialogMock.save.mockResolvedValue(null);

    const longCjk = `${"量化".repeat(50)}.gunther-feeds.json`;
    await saveBlob(new Blob(["{}"]), longCjk);
    const chosen = dialogMock.save.mock.calls[0]![0]!.defaultPath!;
    expect(chosen.endsWith(".gunther-feeds.json")).toBe(true);
    expect(new TextEncoder().encode(chosen).length).toBeLessThanOrEqual(200);

    dialogMock.save.mockClear();
    await saveBlob(new Blob(["x"]), "AI:Chips?*.md");
    expect(dialogMock.save).toHaveBeenCalledWith({ defaultPath: "AI-Chips-.md" });
  });

  it("guards reserved dotted stems like CON.1 and blank dotted names like ' . .json'", async () => {
    tauriWindow.__TAURI_INTERNALS__ = {};
    dialogMock.save.mockResolvedValue(null);

    await saveBlob(new Blob(["x"]), "CON.1");
    expect(dialogMock.save).toHaveBeenCalledWith({ defaultPath: "download.1" });

    dialogMock.save.mockClear();
    await saveBlob(new Blob(["x"]), " . .json");
    expect(dialogMock.save).toHaveBeenCalledWith({ defaultPath: "download.json" });
  });

  it("respects shouldCommit: () => false in web/browser downloads too", async () => {
    const createObjectURL = vi.fn(() => "blob:http://localhost/should-not-create");
    URL.createObjectURL = createObjectURL;
    await expect(saveBlob(new Blob(["data"]), "file.txt", { shouldCommit: () => false })).resolves.toBe(false);
    expect(createObjectURL).not.toHaveBeenCalled();
  });
});

describe("buildDownloadFilename", () => {
  it("preserves CJK names, replaces slashes and illegal chars, and guards reserved names", () => {
    expect(buildDownloadFilename("量化", ".gunther-feeds.json")).toBe("量化.gunther-feeds.json");
    expect(buildDownloadFilename("量化/宏观", ".gunther-feeds.json")).toBe("量化-宏观.gunther-feeds.json");
    expect(buildDownloadFilename("AI: Chips? <macro>", ".gunther-feeds.json")).toBe("AI- Chips- -macro.gunther-feeds.json");
    expect(buildDownloadFilename("CON", ".gunther-feeds.json")).toBe("gunther-feeds.gunther-feeds.json");
    expect(buildDownloadFilename("CON.1", ".gunther-feeds.json")).toBe("gunther-feeds.gunther-feeds.json");
    expect(buildDownloadFilename("NUL.quant", ".gunther-feeds.json")).toBe("gunther-feeds.gunther-feeds.json");
    expect(buildDownloadFilename("nul", ".opml")).toBe("gunther-feeds.opml");
    expect(buildDownloadFilename("???", ".gunther-feeds.json")).toBe("gunther-feeds.gunther-feeds.json");
    expect(buildDownloadFilename("a\u202eb\u0000c", ".gunther-feeds.json")).toBe("abc.gunther-feeds.json");
  });

  it("caps long CJK stems to <= 48 Unicode code points", () => {
    const stem = "量化".repeat(40); // 80 chars, 240 UTF-8 bytes
    const filename = buildDownloadFilename(stem, ".gunther-feeds.json");
    expect(filename.endsWith(".gunther-feeds.json")).toBe(true);
    const resultStem = filename.slice(0, -".gunther-feeds.json".length);
    expect([...resultStem].length).toBe(48);
    expect(new TextEncoder().encode(filename).length).toBeLessThanOrEqual(255);
  });
});
