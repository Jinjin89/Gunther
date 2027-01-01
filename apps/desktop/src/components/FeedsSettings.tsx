import type {
  FeedBridgeSettingsInput, FeedBridgeSettingsOut, FeedDisplayMode, FeedPreferencesOut, FeedTargetLanguage,
} from "@gunther/contracts";
import { BookOpen, Copy, ExternalLink, Rss } from "lucide-react";
import { useEffect, useEffectEvent, useId, useRef, useState } from "react";
import { feedsApi } from "../feedsApi";
import { registerSettingsDirtyGuard } from "../models/askModel";
import { persistentStorage } from "../persistentStorage";
import { awaitSettingsWrites, settingsWriteRevision, subscribeSettingsWrites, trackSettingsWrite } from "./SettingsLayout";

interface Props {
  onNotify: (message: string) => void;
  workspaceId?: string | null | undefined;
  copyText?: (value: string) => Promise<void>;
}

const dockerCommand = "docker run -d --name rsshub -p 127.0.0.1:1200:1200 diygod/rsshub";
const quiet = "gx-btn gx-btn-quiet gx-btn-sm";
const primary = "gx-btn gx-btn-primary gx-btn-sm";
const ghost = "gx-btn gx-btn-ghost gx-btn-sm";
const wrap = { flexWrap: "wrap", maxWidth: "100%" } as const;
const connectionError = "Couldn’t connect to RSSHub. Check the bridge URL and access key.";

// Match the service's loopback, private LAN, shared IPv4 and unique-local IPv6 ranges.
function localBridgeHost(host: string) {
  if (host === "localhost" || host === "[::1]" || /^\[f[cd][\da-f]{2}:/.test(host)) return true;
  if (!/^\d+\.\d+\.\d+\.\d+$/.test(host)) return false;
  const [first, second = 0] = host.split(".").map(Number);
  return first === 127 || first === 10 || (first === 192 && second === 168)
    || (first === 172 && second >= 16 && second <= 31)
    || (first === 100 && second >= 64 && second <= 127);
}

function bridgeAddress(raw: string): { destination: string; error?: never } | { destination?: never; error: string } {
  const value = raw.trim();
  const authority = /^https?:\/\/([^/?#]+)/i.exec(value)?.[1];
  if (!authority) return { error: "Use an http:// or https:// bridge URL with a host." };
  if (/[\s\\]/.test(value)) return { error: "Remove spaces and backslashes from the bridge URL." };
  if (authority.includes("@") || /[?#]/.test(value)) {
    return { error: "Remove credentials, query parameters and fragments from the bridge URL." };
  }
  let parsed: URL;
  try {
    parsed = new URL(value);
  } catch {
    return { error: "Use a valid bridge host and port." };
  }
  const host = parsed.hostname.replace(/\.+$/, "");
  if (!host || authority.endsWith(":") || authority.includes("%") || parsed.port === "0") {
    return { error: "Use a valid bridge host and port." };
  }
  if (parsed.protocol === "http:" && !localBridgeHost(host)) {
    return { error: "Use HTTPS unless the bridge is on localhost or a private LAN IP." };
  }
  // URL canonicalizes IPv6 and host case but drops explicit default ports. The service retains them.
  const port = /:(\d+)$/.exec(authority)?.[1];
  const suffix = port ? ":" + Number(port) : "";
  return { destination: parsed.protocol + "//" + host + suffix + parsed.pathname.replace(/\/+$/, "") };
}

type BridgeDraft = FeedBridgeSettingsInput & { keyDestination?: string | undefined };

// The visible address can come from either a local edit or a refreshed baseline.
// Keep key replacement and removal bound to the destination where they were requested.
function draftForDestination(draft: BridgeDraft, savedUrl: string): BridgeDraft {
  if (draft.keyDestination === bridgeAddress(draft.url ?? savedUrl).destination) return draft;
  const { accessKey, keyDestination, clearAccessKey, ...remaining } = draft;
  return remaining;
}

function BridgeEditor({ workspaceId, onNotify }: Props) {
  const id = useId();
  const scope = `feeds-bridge:${workspaceId}`;
  const submitting = useRef(false);
  const revision = useRef(0);
  const mountedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  const [reload, setReload] = useState(0);
  const [saved, setSaved] = useState<FeedBridgeSettingsOut | null>(null);
  const [draft, setDraft] = useState<BridgeDraft>({});
  const [pending, setPending] = useState<"test" | "save" | "disconnect" | null>(null);
  const [connected, setConnected] = useState("");
  const [error, setError] = useState("");

  const dirty = Object.keys(draft).length > 0;
  const saving = pending === "save" || pending === "disconnect";
  useEffect(() => {
    if (!dirty && !saving) return;
    return registerSettingsDirtyGuard(() => saving
      ? { message: "RSSHub bridge settings are still saving.", saving: true }
      : "Discard unsaved changes to the RSSHub bridge?");
  }, [dirty, saving]);

  const acceptRefresh = useEffectEvent((settings: FeedBridgeSettingsOut) => {
    if (saved && bridgeAddress(saved.url).destination !== bridgeAddress(settings.url).destination) {
      // A settled connection or an outstanding probe belongs to the old bridge.
      revision.current++;
      setConnected("");
      setError("");
      setPending(null);
    }
    setSaved(settings);
    setDraft((local) => draftForDestination(local, settings.url));
  });

  useEffect(() => {
    if (workspaceId === null) return;
    let active = true;
    const load = async () => {
      // Settlement starts a fresh read, including when a write overlaps this GET.
      const version = settingsWriteRevision(scope);
      const current = () => active && version === settingsWriteRevision(scope);
      await awaitSettingsWrites(scope);
      if (!current()) return;
      try {
        const settings = await feedsApi.getBridgeSettings(workspaceId);
        if (!current()) return;
        acceptRefresh(settings);
      } catch {
        if (current()) setError("Couldn’t load the RSSHub bridge settings.");
      }
    };
    const unsubscribe = subscribeSettingsWrites(scope, () => {
      // The submitting editor applies its own response and clears only its draft.
      if (!submitting.current) void load();
    });
    void load();
    return () => {
      active = false;
      revision.current++;
      unsubscribe();
    };
  }, [workspaceId, scope, reload]);

  if (!saved) return <div className="setting-row" style={wrap}>
    {workspaceId === null ? <small>Connect to a workspace to manage the bridge.</small>
      : error ? <>
        <small role="alert">{error}</small>
        <button className={quiet} type="button" onClick={() => { setError(""); setReload(reload + 1); }}>Retry</button>
      </> : <small role="status">Loading bridge settings…</small>}
  </div>;

  const url = draft.url ?? saved.url;
  const radarEnabled = draft.radarEnabled ?? saved.radarEnabled;
  const address = bridgeAddress(url);
  const keyMatches = draft.keyDestination === address.destination;
  const typedKey = keyMatches ? draft.accessKey ?? "" : "";
  const addressChanged = address.destination !== bridgeAddress(saved.url).destination;
  const urlError = !!address.error && error === address.error;
  // A blank key at the same destination leaves the stored credential alone.
  const clearAccessKey = addressChanged || (keyMatches && Boolean(draft.clearAccessKey));
  const keyHint = saved.accessKeyHint ? `Saved key ending in ${saved.accessKeyHint}.` : "Access key saved.";
  const busy = pending !== null;
  const status = error ? "Bridge error" : connected || (saved.url ? "Configured" : "Not configured");

  function edit(changes: BridgeDraft) {
    setDraft((previous) => draftForDestination({ ...previous, ...changes }, url));
    setConnected("");
    setError("");
  }

  async function apply(action: "test" | "save" | "disconnect") {
    const disconnect = action === "disconnect";
    if (busy || workspaceId === null || (!disconnect && !url.trim())) return;
    if (!disconnect && address.error) {
      setError(address.error);
      return;
    }
    const current = ++revision.current;
    const key = typedKey.trim();
    const input: FeedBridgeSettingsInput = disconnect
      ? { url: "", clearAccessKey: true, radarEnabled: false }
      : {
        url: url.trim(), radarEnabled,
        ...(key ? { accessKey: key } : { clearAccessKey }),
      };
    setPending(action);
    setError("");
    try {
      if (action === "test") {
        setConnected("");
        const result = await feedsApi.testBridgeSettings(input, workspaceId);
        if (current !== revision.current) return;
        if (result.ok) setConnected(result.radarAvailable ? "Connected · Radar ready" : "Connected");
        else setError(result.message || connectionError);
      } else {
        submitting.current = true;
        const result = await trackSettingsWrite(scope, () => feedsApi.saveBridgeSettings(input, workspaceId));
        if (current !== revision.current) return;
        setSaved(result);
        setDraft({});
        if (disconnect) setConnected("");
        onNotify(disconnect ? "RSSHub bridge disconnected." : "RSSHub bridge settings saved.");
      }
    } catch {
      const problem = action === "test" ? connectionError
        : disconnect ? "Couldn’t disconnect the RSSHub bridge." : "Couldn’t save the bridge. Check the URL and access key.";
      if (current === revision.current) setError(problem);
      else if (!mountedRef.current && action !== "test") onNotify(problem);
    } finally {
      if (current === revision.current) {
        submitting.current = false;
        setPending(null);
      }
    }
  }

  return <details className="settings-disclosure" open={Boolean(saved.url) || dirty}>
    <summary>{saved.url ? "Edit bridge connection" : "Set up bridge connection"}</summary>
    <form className="service-editor" style={{ paddingInlineStart: 17 }} aria-label="RSSHub bridge settings"
    autoComplete="off" noValidate onSubmit={(event) => { event.preventDefault(); void apply("save"); }}>
    <fieldset className="service-fields" disabled={busy} style={{ minWidth: 0, padding: 0, margin: 0, border: 0 }}>
      <div className={urlError ? "service-field has-problem" : "service-field"}>
        <label htmlFor={`${id}-url`}>Bridge URL</label>
        <div className="service-control">
          <input id={`${id}-url`} type="url" required value={url} className="is-mono"
            spellCheck={false} autoCapitalize="none" placeholder="http://127.0.0.1:1200"
            aria-invalid={urlError} aria-describedby={urlError ? `${id}-error` : `${id}-url-help`}
            onChange={(event) => edit({ url: event.target.value })} />
          <small id={`${id}-url-help`} aria-live="polite">
            Use a local address or HTTPS, such as https://rsshub.yourdomain.com.
            {saved.url && address.destination && addressChanged && <span style={{ display: "block" }}>
              Existing RSSHub streams stay bound to the previous host and must be re-previewed before polling the new address.
            </span>}
          </small>
        </div>
      </div>
      <div className="service-field">
        <label htmlFor={`${id}-key`}>Access key (optional)</label>
        <div className="service-control">
          <input id={`${id}-key`} type="password" autoComplete="new-password" value={typedKey}
            aria-describedby={`${id}-key-help`}
            onChange={(event) => edit({ accessKey: event.target.value, keyDestination: address.destination, clearAccessKey: false })} />
          <small id={`${id}-key-help`}>
            {!saved.hasAccessKey ? "Enter a key only if your instance requires one."
              : addressChanged ? "The saved key won’t be used at a different address."
              : draft.clearAccessKey ? "Saving will remove the stored key." : keyHint}
          </small>
          {saved.hasAccessKey && !addressChanged && <label>
            <input type="checkbox" checked={!!draft.clearAccessKey}
              onChange={(event) => edit({ clearAccessKey: event.target.checked, accessKey: "", keyDestination: address.destination })} /> Clear key
          </label>}
        </div>
      </div>
      <div className="service-field">
        <label htmlFor={`${id}-radar`}>Use instance Radar rules when a site has no feed</label>
        <div className="service-control">
          <label className="service-switch">
            <input id={`${id}-radar`} type="checkbox" role="switch" checked={radarEnabled}
              onChange={(event) => edit({ radarEnabled: event.target.checked })} />
            <i aria-hidden="true" />
          </label>
        </div>
      </div>
    </fieldset>
    <footer className="service-editor-footer">
      <span role="status" className={`service-badge${error ? " is-error" : connected ? " is-configured" : ""}`}
        style={{ display: "inline-flex", whiteSpace: "normal" }}><i aria-hidden="true" />{status}</span>
      <div className="service-actions" style={wrap}>
        <button className={ghost} type="button" disabled={busy || !saved.url} onClick={() => void apply("disconnect")}>
          {pending === "disconnect" ? "Disconnecting…" : "Disconnect / Clear"}
        </button>
        <button className={quiet} type="button" disabled={busy || !url.trim()} onClick={() => void apply("test")}>
          {pending === "test" ? "Testing…" : "Test connection"}
        </button>
        <button className={primary} type="submit" disabled={busy || !url.trim()}>
          {pending === "save" ? "Saving…" : "Save"}
        </button>
      </div>
      {error && <p id={`${id}-error`} className="service-outcome is-error" role="alert">{error}</p>}
    </footer>
    </form>
  </details>;
}

export const READING_MODES: Record<FeedDisplayMode, { short: string; label: string }> = {
  original: { short: "原文", label: "Original" },
  bilingual: { short: "双语", label: "Bilingual" },
  translated: { short: "译文", label: "Translated" },
};

function ReadingPreferences({ workspaceId, onNotify }: Props) {
  const id = useId();
  const [prefs, setPrefs] = useState<FeedPreferencesOut | null>(null);
  const [reload, setReload] = useState(0);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const revision = useRef(0);
  useEffect(() => {
    if (workspaceId === null) return;
    const request = ++revision.current;
    void feedsApi.getPreferences(workspaceId).then((value) => {
      if (revision.current === request) setPrefs(value);
    }).catch(() => {
      if (revision.current === request) setError("Couldn’t load reading preferences.");
    });
    return () => { revision.current++; };
  }, [workspaceId, reload]);

  async function save(nextPrefs: FeedPreferencesOut) {
    if (saving || workspaceId === null) return;
    const request = ++revision.current;
    setError("");
    setPrefs(nextPrefs);
    setSaving(true);
    try {
      const next = await feedsApi.savePreferences({
        displayMode: nextPrefs.displayMode,
        readingLanguage: nextPrefs.readingLanguage ?? "zh",
      }, workspaceId);
      if (request !== revision.current) return;
      setPrefs(next);
      if (workspaceId) {
        try {
          persistentStorage.setItem(`gunther:feeds-prefs:${workspaceId}`, JSON.stringify(next));
        } catch {
          // Storage cache is best-effort; server already accepted the preference patch.
        }
      }
      onNotify("Reading preferences saved.");
    } catch {
      if (request !== revision.current) return;
      setPrefs(prefs);
      setError("Couldn’t save reading preferences. Try again.");
    } finally {
      if (request === revision.current) setSaving(false);
    }
  }

  return <section aria-label="Reading language & bilingual mode">
    <div className="setting-heading"><BookOpen size={16} aria-hidden="true" /><span>
      <strong>Reading language &amp; bilingual mode</strong>
      <small>In Bilingual and Translated modes your Analysis model receives visible headlines, summaries and the article you open.</small>
    </span></div>
    {prefs ? <div className="service-editor" style={{ paddingInlineStart: 17 }}>
      <div className="service-fields">
        <div className="service-field">
          <label htmlFor={`${id}-mode`}>Default mode</label>
          <div className="service-control"><select id={`${id}-mode`} disabled={saving} value={prefs.displayMode}
            onChange={(event) => void save({ ...prefs, displayMode: event.target.value as FeedDisplayMode })}>
            {Object.entries(READING_MODES).map(([mode, option]) =>
              <option key={mode} value={mode}>{option.label}</option>)}
          </select></div>
        </div>
        <div className="service-field">
          <label htmlFor={`${id}-language`}>Target language</label>
          <div className="service-control"><select id={`${id}-language`} disabled={saving} value={prefs.readingLanguage ?? "zh"}
            onChange={(event) => void save({ ...prefs, readingLanguage: event.target.value as FeedTargetLanguage })}>
            <option value="zh" lang="zh">中文</option><option value="en">English</option>
          </select></div>
        </div>
      </div>
      {saving && <small role="status">Saving…</small>}
      {error && <small role="alert">{error}</small>}
    </div> : <div className="setting-row">
      {workspaceId === null ? <small>Connect to a workspace to set reading preferences.</small>
        : error ? <><small role="alert">{error}</small>
          <button className={quiet} type="button" onClick={() => { setError(""); setReload(reload + 1); }}>Retry</button></>
        : <small role="status">Loading reading preferences…</small>}
    </div>}
  </section>;
}

export function FeedsSettings({ workspaceId, onNotify, copyText = (value) => navigator.clipboard.writeText(value) }: Props) {
  async function copyCommand() {
    try {
      await copyText(dockerCommand);
      onNotify("Docker command copied.");
    } catch {
      onNotify("Select the Docker command and copy it manually.");
    }
  }

  return <>
    <ReadingPreferences key={workspaceId} workspaceId={workspaceId} onNotify={onNotify} />
    <section aria-label="RSSHub feed bridge">
      <div className="setting-heading"><Rss size={16} aria-hidden="true" /><span>
        <strong>RSSHub feed bridge (optional)</strong>
        <small>Gunther discovers standard feeds, official routes and web pages without setup. Connect your own self-hosted RSSHub instance for routes on sites that block standard feeds.</small>
      </span></div>
      <BridgeEditor key={workspaceId} workspaceId={workspaceId} onNotify={onNotify} />
      <div className="setting-row">
        <details style={{ minWidth: 0 }}>
          <summary>Run your own RSSHub locally with Docker</summary>
          <div className="service-actions" style={{ ...wrap, marginBlock: 10 }}>
            <code style={{ flex: "1 1 20em", userSelect: "text", overflowWrap: "anywhere" }}>{dockerCommand}</code>
            <button className={quiet} type="button" onClick={() => void copyCommand()}>
              <Copy size={13} aria-hidden="true" />Copy command
            </button>
            <a className={ghost} href="https://docs.rsshub.app/deploy/" rel="noopener noreferrer" target="_blank">
              RSSHub deployment guide <ExternalLink size={13} aria-hidden="true" />
            </a>
          </div>
          <small>Use http://127.0.0.1:1200 as the bridge URL. Gunther never ships or sends routes to public third-party mirrors.</small>
        </details>
      </div>
    </section>
    <section aria-label="Temporary reading desk">
      <div className="setting-heading"><BookOpen size={16} aria-hidden="true" /><span><strong>Temporary reading desk</strong></span></div>
      <div className="setting-row"><span><strong>Ephemeral staging</strong>
        <small>Fetched entries stay in Feeds until you choose Keep. Nothing is added to Inbox or a library automatically.</small>
      </span></div>
      <div className="setting-row"><span><strong>Automatic cleanup</strong>
        <small>Read and dismissed entries absent from their stream clear after 14 days. Dismissed summaries trim once an entry is 7 days old. Starred items and permanent library copies are never removed.</small>
      </span></div>
      <div className="setting-row"><span><strong>Privacy</strong>
        <small>Reader previews load text on demand without tracking pixels or automatic external images.</small>
      </span></div>
    </section>
  </>;
}
