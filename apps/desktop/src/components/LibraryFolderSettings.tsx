import type { StorageStatus } from "@gunther/contracts";
import { CircleAlert, Copy, Download, FolderInput, FolderOpen, HardDrive } from "lucide-react";
import { useEffect, useState } from "react";
import { knowledgeApi } from "../api";
import { isTauriRuntime } from "../capture/captureBridge";
import { type LibraryLocation, libraryLocation, moveLibraries, pickLibraryDestination } from "../libraryLocation";
import { formatBytes } from "../items/sourceContent";
import { announceModelsChanged } from "../models/askModel";
import { saveBlob } from "../saveBlob";
import { isMac } from "../shortcuts/shortcuts";

interface LibraryFolderSettingsProps {
  onNotify: (message: string) => void;
  onCopy: (label: string, value: string) => void;
}

const updatedAt = (value: string) => new Date(value).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
const message = (reason: unknown, fallback: string) => reason instanceof Error ? reason.message : typeof reason === "string" ? reason : fallback;

/** Where libraries live on disk: open it, or move it somewhere else (the desktop app owns the choice). */
export function LibraryFolderSettings({ onNotify, onCopy }: LibraryFolderSettingsProps) {
  const [storage, setStorage] = useState<StorageStatus | null>(null);
  const [exporting, setExporting] = useState(false);
  const [copyJson, setCopyJson] = useState<string | null>(null);
  const [statusFailure, setStatusFailure] = useState<"initial" | "moved" | "unknown" | null>(null);
  const [location, setLocation] = useState<LibraryLocation | null>(null);
  const [moving, setMoving] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    void knowledgeApi.storage(true).then((status) => {
      if (active) setStorage(status);
    }).catch(() => {
      if (active) setStatusFailure("initial");
    });
    void libraryLocation().then((found) => { if (active) setLocation(found); });
    return () => { active = false; };
  }, []);

  const reveal = async () => {
    try {
      await knowledgeApi.revealLibraryFolder();
    } catch (reason) {
      onNotify(reason instanceof Error ? reason.message : "The library folder could not be opened.");
    }
  };

  const exportSettings = async () => {
    setExporting(true);
    setCopyJson(null);
    try {
      const settings = await knowledgeApi.exportRedactedSettings();
      const json = JSON.stringify(settings, null, 2);
      const file = new Blob([json], { type: "application/json" });
      const desktop = isTauriRuntime();
      try {
        if (await saveBlob(file, "settings-redacted.json")) {
          onNotify("Redacted settings exported.");
          return;
        }
      } catch (reason) {
        if (desktop) throw reason;
      }
      // A dismissed native picker ends the export. Browser users can
      // explicitly opt into copying the JSON if download is unavailable.
      if (!desktop) setCopyJson(json);
    } catch {
      onNotify("Settings could not be exported. Please try again.");
    } finally {
      setExporting(false);
    }
  };

  const change = async () => {
    const from = storage?.libraryRoot;
    if (!storage || !from || pathLocked) return;
    let to: string | null;
    try {
      to = await pickLibraryDestination(from);
    } catch (reason) {
      onNotify(message(reason, "That folder cannot hold your libraries."));
      return;
    }
    if (!to) return;
    if (!window.confirm(`Move your libraries to ${to}?\n\nGunther pauses its local service while the folder moves, then carries on from there.`)) return;
    setMoving(to);
    let moved: string | null = null;
    try {
      moved = await moveLibraries(from, to);
    } catch (reason) {
      onNotify(message(reason, "The move could not be confirmed. Check the current location."));
    }

    // The native service restarts on both outcomes. Keep all path-dependent
    // controls locked until we have reconciled its current folder.
    const [status, found] = await Promise.allSettled([knowledgeApi.storage(true), libraryLocation()]);
    if (found.status === "fulfilled") setLocation(found.value);
    if (status.status === "fulfilled") {
      setStorage(status.value);
      setStatusFailure(null);
    } else if (moved !== null) {
      setStorage({ ...storage, libraryRoot: moved });
      setStatusFailure("moved");
    } else {
      setStatusFailure("unknown");
    }
    setMoving(null);
    announceModelsChanged();
    if (moved !== null) {
      const note = status.status === "rejected" ? " The updated storage status is unavailable." : "";
      onNotify(`Your libraries now live in ${moved}.${note}`);
    }
  };

  const canChange = Boolean(location?.canChange);
  const unknown = statusFailure === "unknown";
  const pathLocked = Boolean(moving) || unknown;
  return <section className="library-folder-settings" aria-labelledby="library-folder-heading">
    <div className="setting-heading"><HardDrive size={16} /><span><strong id="library-folder-heading">Library folder</strong><small>Your documents, conversations, saved outputs and recordings</small></span></div>

    {location?.configurationRoot && <div className="setting-row"><span><strong>Configuration</strong><code className="library-folder-path">{location.configurationRoot}</code><small>Settings are stored separately from your library data.</small></span></div>}

    {!storage && !statusFailure && <div className="setting-row"><span><strong>Checking…</strong><small>Asking the local service where your libraries are kept.</small></span></div>}
    {statusFailure && !moving && <div className="setting-row is-problem" role="alert">
      <span><strong>Unavailable</strong><small>
        {statusFailure === "moved" && "The folder moved. Reopen Settings to check storage again."}
        {unknown && "The current library location could not be verified. Reopen Settings after the service reconnects."}
        {statusFailure === "initial" && "Reconnect the local service to see where your libraries are kept."}
      </small></span>
    </div>}

    {!statusFailure && storage?.usedBytes != null && <div className="setting-row">
      <span><strong>Disk usage</strong><small>{formatBytes(storage.usedBytes)} used{storage.quotaBytes != null && ` of ${formatBytes(storage.quotaBytes)}`}</small></span>
      {storage.quotaBytes != null && storage.quotaBytes > 0 &&
        <meter aria-label="Storage used" min={0} max={storage.quotaBytes} value={storage.usedBytes} />}
    </div>}
    {!statusFailure && storage?.trashRetentionDays != null && <div className="setting-row">
      <span><strong>Trash retention</strong><small>Items in Trash are kept for {storage.trashRetentionDays} days.</small></span>
    </div>}
    {!statusFailure && storage?.lastBackupAt && <div className="setting-row">
      <span><strong>Latest automatic backup</strong><time dateTime={storage.lastBackupAt}>{new Date(storage.lastBackupAt).toLocaleString()}</time></span>
    </div>}

    {storage?.foldersEnabled && storage.libraryRoot && <>
      <div className="setting-row">
        <span><strong>Location</strong><code className="library-folder-path">
          {moving ? `Moving to ${moving}…` : unknown ? "Unknown" : storage.libraryRoot}
        </code></span>
        <span className="setting-actions">
          <button type="button" className="gx-icon-button" aria-label="Copy library folder path" title="Copy path" disabled={pathLocked} onClick={() => onCopy("Library folder path", storage.libraryRoot ?? "")}><Copy size={14} /></button>
          <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={pathLocked} onClick={() => void reveal()}><FolderOpen size={13} />{isMac() ? "Show in Finder" : "Open folder"}</button>
          {canChange && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={pathLocked} onClick={() => void change()}><FolderInput size={13} />{moving ? "Moving…" : "Change…"}</button>}
        </span>
      </div>
      {!statusFailure && <div className="setting-row">
        <span><strong>Readable folders</strong><small>{storage.lastError ? `The last update did not finish: ${storage.lastError}` : "Each library is a folder of ordinary files: the originals, their text as Markdown, and what Gunther knows about each source. Gunther keeps it up to date; edits made there are not read back."}</small></span>
        <span className={`setting-state ${storage.lastError ? "is-muted" : ""}`}><i />{storage.lastError ? "Needs attention" : storage.lastSyncedAt ? `Updated ${updatedAt(storage.lastSyncedAt)}` : "Updating…"}</span>
      </div>}
      {!canChange && import.meta.env.DEV && <p className="library-folder-note">In development the backend runs on its own: set <code>LIBRARY_ROOT</code> for it and restart it to move the folder. The installed app moves it from here.</p>}
    </>}

    {storage && !storage.foldersEnabled && storage.problem && <div className="setting-row is-problem">
      <span><strong><CircleAlert size={13} />Not in use</strong><small>{storage.problem} Until then, originals stay in Gunther’s data folder.</small></span>
    </div>}
    {storage && !storage.foldersEnabled && !storage.problem && <div className="setting-row">
      <span><strong>Not set</strong><small>Originals stay in Gunther’s data folder. Set <code>LIBRARY_ROOT</code> for the backend, for example <code>~/Gunther</code>, and restart it to get one readable folder per library.</small></span>
    </div>}
    <div className="setting-row">
      <span><strong>Settings export</strong><small>The JSON includes settings and your custom transcription vocabulary. It omits API keys, tokens and other secrets.</small></span>
      <button className="gx-btn gx-btn-quiet gx-btn-sm" type="button" disabled={exporting || Boolean(moving)}
        onClick={() => void exportSettings()}><Download size={14} />{exporting ? "Exporting…" : "Export settings (redacted)"}</button>
    </div>
    {copyJson && <div className="setting-row">
      <span role="status">Download unavailable. You can copy the JSON, including your custom vocabulary, to the clipboard.</span>
      <button className="gx-btn gx-btn-quiet gx-btn-sm" type="button"
        onClick={() => onCopy("Redacted settings", copyJson)}><Copy size={14} />Copy JSON</button>
    </div>}
  </section>;
}
