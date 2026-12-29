function sanitizeFilename(filename: string): string {
  const withoutControls = filename.replace(/[\u0000-\u001f\u007f]/g, "");
  const segments = withoutControls.split(/[\\/]+/).filter(Boolean);
  const base = (segments.pop() ?? "").trim().replace(/^\.+/, "").trim();
  return base || "download";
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
  const safeName = sanitizeFilename(filename);
  if (typeof window !== "undefined" && "__TAURI_INTERNALS__" in window) {
    if (options?.shouldCommit?.() === false) return false;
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
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = safeName;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
  return true;
}
