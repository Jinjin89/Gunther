import { invoke } from "@tauri-apps/api/core";
import { message, save } from "@tauri-apps/plugin-dialog";
import { writeFile } from "@tauri-apps/plugin-fs";

function isIpv4InLoopback(host: string): boolean {
  const parts = host.split(".");
  if (parts.length !== 4) return false;
  const octets = parts.map((part) => (/^\d{1,3}$/.test(part) ? Number(part) : -1));
  if (octets.some((n) => n < 0 || n > 255)) return false;
  return octets[0] === 127 || (octets[0] === 0 && octets[1] === 0 && octets[2] === 0 && octets[3] === 0);
}

/** True for loopback/unspecified hostnames (including `*.localhost`, `::`, and IPv4-mapped IPv6 forms). */
export function isLoopbackHost(hostname: string): boolean {
  const normalized = hostname.trim().toLowerCase().replace(/^\[|\]$/g, "").replace(/\.+$/, "");
  if (!normalized) return false;
  if (
    normalized === "localhost"
    || normalized.endsWith(".localhost")
    || normalized === "::1"
    || normalized === "::"
    || normalized === "0:0:0:0:0:0:0:0"
    || normalized === "0:0:0:0:0:0:0:1"
  ) return true;
  if (isIpv4InLoopback(normalized)) return true;
  if (normalized.startsWith("::ffff:")) {
    const tail = normalized.slice("::ffff:".length);
    if (isIpv4InLoopback(tail)) return true;
    const match = /^([0-9a-f]{1,4}):([0-9a-f]{1,4})$/.exec(tail);
    if (match) {
      const hi = parseInt(match[1]!, 16);
      if ((hi >>> 8) === 0x7f) return true;
    }
  }
  return false;
}

/** The external web or mail link a click should hand to the system, if any. */
export function externalLinkFor(target: EventTarget | null, pageOrigin: string): string | null {
  const anchor = target instanceof Element ? target.closest<HTMLAnchorElement>("a[href]") : null;
  if (!anchor || anchor.hasAttribute("download")) return null;
  let url: URL;
  try {
    url = new URL(anchor.href, pageOrigin);
  } catch {
    return null;
  }
  if (url.protocol === "mailto:") return url.href;
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  // Links to Gunther's own service carry its private token; they never leave the app.
  if (!url.hostname.replace(/\.+$/, "") || isLoopbackHost(url.hostname)) return null;
  if (url.origin === pageOrigin && anchor.target !== "_blank") return null;
  return url.href;
}

const fileNameOf = (anchor: HTMLAnchorElement, response: Response) => {
  const named = anchor.getAttribute("download")?.trim();
  if (named) return named;
  const header = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(response.headers.get("content-disposition") ?? "")?.[1];
  if (header) {
    try { return decodeURIComponent(header); } catch { return header; }
  }
  return decodeURIComponent(new URL(anchor.href).pathname.split("/").pop() || "download");
};

/**
 * The desktop web view cannot download: following a `download` link would
 * replace the whole app with the file. Ask where to save it, then write it.
 */
export async function saveDownload(anchor: HTMLAnchorElement): Promise<void> {
  const response = await fetch(anchor.href, { cache: "no-store" }).catch((error) => {
    throw new Error(`The file could not be fetched from ${new URL(anchor.href).origin}: ${error instanceof Error ? error.message : error}`);
  });
  if (!response.ok) throw new Error(`The file could not be fetched (${response.status}).`);
  const bytes = new Uint8Array(await response.arrayBuffer());
  const path = await save({ defaultPath: fileNameOf(anchor, response) });
  if (path) await writeFile(path, bytes);
}

const MAX_EXTERNAL_URL_LEN = 4096;

/**
 * Validate and open an external `http:`, `https:`, or `mailto:` URL.
 * Rejects loopback hosts, embedded credentials, and oversized URLs.
 */
export async function openExternalUrl(rawUrl: string): Promise<boolean> {
  if (!rawUrl || rawUrl.length > MAX_EXTERNAL_URL_LEN) return false;
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return false;
  }
  if (parsed.protocol === "mailto:") {
    // Allow mailto links directly.
  } else if (parsed.protocol === "http:" || parsed.protocol === "https:") {
    if (parsed.username || parsed.password || !parsed.hostname.replace(/\.+$/, "") || isLoopbackHost(parsed.hostname)) return false;
  } else {
    return false;
  }
  if (typeof window !== "undefined" && "__TAURI_INTERNALS__" in window) {
    try {
      await invoke("open_external_url", { url: parsed.href });
      return true;
    } catch {
      return false;
    }
  }
  if (typeof window !== "undefined") {
    window.open(parsed.href, "_blank", "noopener,noreferrer");
    return true;
  }
  return false;
}

/**
 * WebKit ignores `target="_blank"` inside the desktop app, so external links
 * would silently do nothing. Route them to the user's browser or mail app.
 */
export function installExternalLinkHandler(): void {
  document.addEventListener("click", (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.shiftKey || event.altKey) return;
    const download = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>("a[download][href]") : null;
    if (download) {
      event.preventDefault();
      void saveDownload(download).catch((error) => message(`${error instanceof Error ? error.message : String(error)}`, { title: "The file could not be saved", kind: "error" }));
      return;
    }
    const anchor = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>("a[href]") : null;
    if (anchor && !anchor.hasAttribute("download")) {
      try {
        const candidate = new URL(anchor.href, window.location.origin);
        if ((candidate.protocol === "http:" || candidate.protocol === "https:")
          && isLoopbackHost(candidate.hostname)
          && candidate.origin !== window.location.origin) {
          event.preventDefault();
          return;
        }
      } catch {
        // Invalid URLs fall through harmlessly.
      }
    }
    const url = externalLinkFor(event.target, window.location.origin);
    if (!url) return;
    event.preventDefault();
    void openExternalUrl(url);
  }, true);
}
