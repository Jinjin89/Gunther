const CONTROL_AND_BIDI = /[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/g;
const WINDOWS_RESERVED = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)/i;
const MAX_DOWNLOAD_STEM_CODEPOINTS = 48;
const MAX_FILENAME_BYTES = 200;
const utf8 = new TextEncoder();

function trimToUtf8Bytes(value: string, maxBytes: number): string {
  if (utf8.encode(value).length <= maxBytes) return value;
  const chars = [...value];
  let out = "";
  let used = 0;
  for (const ch of chars) {
    const len = utf8.encode(ch).length;
    if (used + len > maxBytes) break;
    out += ch;
    used += len;
  }
  return out;
}

/**
 * Build a cross-platform download filename from an arbitrary user label (e.g. a group name)
 * and a fixed extension (e.g. ".gunther-feeds.json" or ".opml").
 */
export function buildDownloadFilename(stem: string, extension: string, fallbackStem = "gunther-feeds"): string {
  let clean = stem
    .normalize("NFC")
    .replace(CONTROL_AND_BIDI, "")
    .replace(/[\\/:*?"<>|]+/g, "-")
    .replace(/\s+/g, " ")
    .replace(/^[.\s-]+|[.\s-]+$/g, "");
  clean = [...clean].slice(0, MAX_DOWNLOAD_STEM_CODEPOINTS).join("").replace(/[.\s-]+$/g, "");
  if (!clean || WINDOWS_RESERVED.test(clean)) clean = fallbackStem;
  return `${clean}${extension}`;
}

function sanitizeFilename(filename: string): string {
  const withoutControls = filename.normalize("NFC").replace(CONTROL_AND_BIDI, "");
  const segments = withoutControls.split(/[\\/]+/).filter(Boolean);
  const cleaned = (segments.pop() ?? "")
    .replace(/[<>:"|?*]+/g, "-")
    .replace(/\s+$/g, "");
  if (!cleaned) return "download";

  const lower = cleaned.toLocaleLowerCase();
  const compoundExt = lower.endsWith(".gunther-feeds.json") && cleaned.length > ".gunther-feeds.json".length
    ? cleaned.slice(-".gunther-feeds.json".length)
    : null;
  const lastDot = cleaned.lastIndexOf(".");
  const ext = compoundExt ?? (lastDot > 0 && lastDot < cleaned.length - 1 && cleaned.length - lastDot <= 32 ? cleaned.slice(lastDot) : "");
  const rawStem = (ext ? cleaned.slice(0, cleaned.length - ext.length) : cleaned).replace(/^[.\s]+|[.\s]+$/g, "");
  if (!rawStem || WINDOWS_RESERVED.test(rawStem)) return `download${ext}`;
  const extBytes = utf8.encode(ext).length;
  const maxStemBytes = Math.max(1, MAX_FILENAME_BYTES - extBytes);
  const boundedStem = trimToUtf8Bytes(rawStem, maxStemBytes).replace(/^[.\s]+|[.\s]+$/g, "");
  if (!boundedStem || WINDOWS_RESERVED.test(boundedStem)) return `download${ext}`;
  return boundedStem + ext;
}

export interface SaveBlobOptions {
  /** Checked before opening the save dialog and again before writing to disk. */
  shouldCommit?: () => boolean;
}

/**
 * Save a generated Blob to disk. In the desktop shell, write directly through
 * the native save dialog and filesystem plugin so WebKit never tries to fetch
 * a `blob:tauri://` URL. Returns `false` when cancelled, aborted, or failed.
 */
export async function saveBlob(blob: Blob, filename: string, options?: SaveBlobOptions): Promise<boolean> {
  if (options?.shouldCommit?.() === false) return false;
  const safeName = sanitizeFilename(filename);
  if (typeof window !== "undefined" && "__TAURI_INTERNALS__" in window) {
    let showMessage: typeof import("@tauri-apps/plugin-dialog").message | undefined;
    try {
      const dialog = await import("@tauri-apps/plugin-dialog");
      showMessage = dialog.message;
      const { writeFile } = await import("@tauri-apps/plugin-fs");
      const path = await dialog.save({ defaultPath: safeName });
      if (!path || options?.shouldCommit?.() === false) return false;
      const buffer = typeof blob.arrayBuffer === "function"
        ? await blob.arrayBuffer()
        : await new Response(blob).arrayBuffer();
      const bytes = new Uint8Array(buffer);
      if (options?.shouldCommit?.() === false) return false;
      await writeFile(path, bytes);
      return true;
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      if (showMessage) {
        try {
          await showMessage(detail, { title: "The file could not be saved", kind: "error" });
        } catch {
          // Dialog unavailable — nothing further to surface safely.
        }
      }
      return false;
    }
  }
  const anchor = document.createElement("a");
  if (!("download" in anchor) || typeof URL.createObjectURL !== "function") return false;
  const url = URL.createObjectURL(blob);
  anchor.href = url;
  anchor.download = safeName;
  document.body.appendChild(anchor);
  try {
    anchor.click();
  } finally {
    anchor.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
  }
  return true;
}
