import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { externalLinkFor, installExternalLinkHandler, isLoopbackHost, openExternalUrl } from "./externalLinks";

const invokeMock = vi.hoisted(() => vi.fn<(cmd: string, args?: Record<string, unknown>) => Promise<void>>(() => Promise.resolve()));

vi.mock("@tauri-apps/api/core", () => ({ invoke: invokeMock }));
vi.mock("@tauri-apps/plugin-dialog", () => ({ message: vi.fn(), save: vi.fn() }));
vi.mock("@tauri-apps/plugin-fs", () => ({ writeFile: vi.fn() }));

const link = (href: string, attributes: Record<string, string> = {}) => {
  const anchor = document.createElement("a");
  anchor.setAttribute("href", href);
  Object.entries(attributes).forEach(([name, value]) => anchor.setAttribute(name, value));
  const inner = document.createElement("span");
  anchor.append(inner);
  document.body.append(anchor);
  return inner;
};

describe("external links", () => {
  const origin = "tauri://localhost";

  beforeAll(() => {
    installExternalLinkHandler();
  });

  beforeEach(() => {
    invokeMock.mockClear();
    document.body.innerHTML = "";
  });

  it("hands web and mail links to the system", () => {
    expect(externalLinkFor(link("https://example.com/page", { target: "_blank" }), origin)).toBe("https://example.com/page");
    expect(externalLinkFor(link("mailto:someone@example.com"), origin)).toBe("mailto:someone@example.com");
  });

  it("keeps downloads, in-app anchors and the private local service inside the app", () => {
    expect(externalLinkFor(link("https://example.com/file.pdf", { download: "" }), origin)).toBeNull();
    expect(externalLinkFor(link("#user-content-fn-1"), origin)).toBeNull();
    expect(externalLinkFor(link("http://127.0.0.1:8787/api/assets/ast_1?token=secret", { target: "_blank" }), origin)).toBeNull();
    expect(externalLinkFor(link("javascript:alert(1)"), origin)).toBeNull();
    expect(externalLinkFor(document.createElement("span"), origin)).toBeNull();
  });

  it("opens external links on plain click, Cmd+Click, and Ctrl+Click", () => {
    const tauriWindow = window as Window & { __TAURI_INTERNALS__?: Record<string, unknown> };
    tauriWindow.__TAURI_INTERNALS__ = {};
    try {
      const target = link("https://example.com/article", { target: "_blank" });

      for (const mods of [{}, { metaKey: true }, { ctrlKey: true }]) {
        invokeMock.mockClear();
        const event = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...mods });
        target.dispatchEvent(event);
        expect(event.defaultPrevented).toBe(true);
        expect(invokeMock).toHaveBeenCalledExactlyOnceWith("open_external_url", {
          url: "https://example.com/article",
        });
      }
    } finally {
      delete tauriWindow.__TAURI_INTERNALS__;
    }
  });

  it("ignores shift, alt, middle, and right clicks", () => {
    const target = link("https://example.com/article", { target: "_blank" });

    for (const init of [
      { button: 0, shiftKey: true },
      { button: 0, altKey: true },
      { button: 1 },
      { button: 2 },
    ]) {
      invokeMock.mockClear();
      const event = new MouseEvent("click", { bubbles: true, cancelable: true, ...init });
      target.dispatchEvent(event);
      expect(event.defaultPrevented).toBe(false);
      expect(invokeMock).not.toHaveBeenCalled();
    }
  });

  it("blocks all loopback and IPv4-mapped IPv6 loopback host forms", () => {
    for (const host of [
      "localhost",
      "LOCALHOST.",
      "app.localhost",
      "0.0.0.0",
      "127.0.0.1",
      "127.42.0.9",
      "::",
      "::1",
      "[::1]",
      "0:0:0:0:0:0:0:0",
      "0:0:0:0:0:0:0:1",
      "::ffff:127.0.0.1",
      "[::ffff:7f00:1]",
    ]) {
      expect(isLoopbackHost(host)).toBe(true);
    }
    for (const host of ["example.com", "192.168.1.10", "127.example.com", "::2", "::ffff:0808:0808"]) {
      expect(isLoopbackHost(host)).toBe(false);
    }
  });

  it("prevents WebKit navigation on loopback links without opening them externally", () => {
    const target = link("http://127.0.0.1:8787/api/assets/ast_1?token=secret", { target: "_blank" });
    const event = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    target.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(true);
    expect(invokeMock).not.toHaveBeenCalled();
  });

  it("validates URLs in openExternalUrl for both browser and Tauri runtimes", async () => {
    const tauriWindow = window as Window & { __TAURI_INTERNALS__?: Record<string, unknown> };
    const openSpy = vi.spyOn(window, "open").mockReturnValue(null);

    try {
      // Rejected forms
      for (const bad of [
        "",
        "javascript:alert(1)",
        "http://127.0.0.1:8000/secret",
        "https://user:pass@example.com/",
        `https://example.com/${"a".repeat(4100)}`,
      ]) {
        await expect(openExternalUrl(bad)).resolves.toBe(false);
      }
      expect(openSpy).not.toHaveBeenCalled();
      expect(invokeMock).not.toHaveBeenCalled();

      // Browser mode
      await expect(openExternalUrl("https://example.com/paper")).resolves.toBe(true);
      expect(openSpy).toHaveBeenCalledWith("https://example.com/paper", "_blank", "noopener,noreferrer");

      // Tauri mode
      tauriWindow.__TAURI_INTERNALS__ = {};
      invokeMock.mockResolvedValueOnce(undefined);
      await expect(openExternalUrl("mailto:team@example.com")).resolves.toBe(true);
      expect(invokeMock).toHaveBeenCalledWith("open_external_url", { url: "mailto:team@example.com" });

      invokeMock.mockRejectedValueOnce(new Error("blocked"));
      await expect(openExternalUrl("https://example.com/paper")).resolves.toBe(false);
    } finally {
      delete tauriWindow.__TAURI_INTERNALS__;
      openSpy.mockRestore();
    }
  });
});
