import { ArrowRight, CircleAlert, Copy, Globe, Laptop, RefreshCw, Smartphone } from "lucide-react";
import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { ApiRequestError, knowledgeApi } from "../api";
import {
  DEFAULT_DEVICE_SCOPES,
  buildPairingCopyText,
  findDevicePairedForSession,
  formatAbsoluteTime,
  formatDeviceLastUsed,
  formatPairingExpiry,
  isPairingExpired,
  mobileConnectionFromGateway,
  normalizeRelayOrigin,
  sortPairedDevices,
  type DevicePairingSession,
  type MobileGatewayStatus,
  type MobileRelaySettings,
  type MobileRelayTestResult,
  type PairedDevice,
} from "../devicePairing";
import { announceModelsChanged, registerSettingsDirtyGuard } from "../models/askModel";
import { runOnce } from "../services/singleFlight";
import {
  awaitSettingsWrites, settingsWriteRevision, subscribeSettingsWrites, trackSettingsWrite, writeClipboard,
} from "./SettingsLayout";

const RELAY_SCOPE = "devices:relay";

const PHASE_LABELS = {
  running: "Running", starting: "Starting…", retrying: "Retrying…", error: "Error", disabled: "Disabled",
};

function ProxyRoute({ route }: { route: string }) {
  if (route === "unknown") return null;
  // The gateway reports "direct" or the validated proxy authority. Only
  // display host and port, including when an older shell sends a full URL.
  let label = "Direct";
  if (route !== "direct") {
    label = "Via proxy";
    try {
      const address = route.startsWith("proxy (") && route.endsWith(")") ? route.slice(7, -1) : route;
      const { host } = new URL(address);
      if (host) label += ` (${host})`;
    } catch { /* A route category can be available without an address. */ }
  }
  return <span className="gateway-route"><span>Proxy route</span> {label}</span>;
}

function relayForm(settings: MobileRelaySettings | null) {
  return { settings, url: settings?.url ?? "", token: "", tokenOrigin: null as string | null, publicUrl: settings?.publicUrl ?? "" };
}

function hasRelayDraft(form: ReturnType<typeof relayForm>) {
  return form.url !== (form.settings?.url ?? "") || form.publicUrl !== (form.settings?.publicUrl ?? "") || Boolean(form.token);
}

export function DevicesSettings({ onNotify }: { onNotify: (message: string) => void }) {
  const mountedRef = useRef(false);
  const devicesRevision = useRef(0);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      devicesRevision.current++;
    };
  }, []);

  const [devices, setDevices] = useState<PairedDevice[]>([]);
  const [devicesLoading, setDevicesLoading] = useState(true);
  const [devicesError, setDevicesError] = useState<string | null>(null);
  const [gatewayStatus, setGatewayStatus] = useState<MobileGatewayStatus | null>(null);
  const [gatewayLoading, setGatewayLoading] = useState(true);
  const [gatewayError, setGatewayError] = useState<string | null>(null);
  const [relay, setRelay] = useState(() => relayForm(null));
  const [relayOpen, setRelayOpen] = useState(false);
  const [relayError, setRelayError] = useState<string | null>(null);
  const [relayAction, setRelayAction] = useState<"loading" | "saving" | "testing" | "disconnecting" | null>(null);
  const relayRequest = useRef<Promise<void> | null>(null);
  const submitting = useRef(false);
  const relayId = useId();
  const [pairing, setPairing] = useState<DevicePairingSession | null>(null);
  const [pairingWorking, setPairingWorking] = useState(false);
  const [revokingDeviceId, setRevokingDeviceId] = useState<string | null>(null);
  const [nowMilliseconds, setNowMilliseconds] = useState(() => Date.now());
  const [testResult, setTestResult] = useState<MobileRelayTestResult | null>(null);
  const [modeChanged, setModeChanged] = useState(false);
  const connection = useMemo(() => {
    const current = mobileConnectionFromGateway(gatewayStatus);
    return gatewayError ? { ...current, explanation: gatewayError } : current;
  }, [gatewayError, gatewayStatus]);

  const loadDevices = useCallback(async (announce = false) => {
    const revision = ++devicesRevision.current;
    setDevicesLoading(true);
    setDevicesError(null);
    try {
      const nextDevices = sortPairedDevices(await knowledgeApi.pairedDevices());
      if (revision !== devicesRevision.current) return;
      setDevices(nextDevices);
      if (announce) onNotify(`Device access refreshed · ${nextDevices.filter((device) => !device.revokedAt).length} active.`);
    } catch (error) {
      if (revision !== devicesRevision.current) return;
      setDevicesError(error instanceof Error ? error.message : "Device access could not be loaded.");
      if (announce) onNotify("Device access could not be refreshed.");
    } finally {
      setDevicesLoading(false);
    }
  }, [onNotify]);

  const loadGateway = useCallback(async ({ announce = false, refresh = false } = {}) => {
    const version = settingsWriteRevision(RELAY_SCOPE);
    setGatewayLoading(true);
    setGatewayError(null);
    try {
      const status = refresh
        ? await knowledgeApi.refreshMobileGateway()
        : await knowledgeApi.mobileGatewayStatus();
      if (!mountedRef.current || version !== settingsWriteRevision(RELAY_SCOPE)) return;
      setGatewayStatus(status ?? null);
      if (announce) onNotify(status?.running ? "Secure mobile gateway is ready." : "Secure mobile gateway is not available yet.");
    } catch (error) {
      if (!mountedRef.current || version !== settingsWriteRevision(RELAY_SCOPE)) return;
      setGatewayStatus(null);
      setGatewayError(error instanceof Error ? error.message : "Secure mobile gateway status could not be loaded.");
      if (announce) onNotify("Secure mobile gateway status could not be refreshed.");
    } finally {
      if (version === settingsWriteRevision(RELAY_SCOPE)) setGatewayLoading(false);
    }
  }, [onNotify]);

  const loadRelay = useCallback(async (keepDraft = false) => {
    const version = settingsWriteRevision(RELAY_SCOPE);
    try {
      const settings = await knowledgeApi.mobileRelaySettings() ?? null;
      if (!mountedRef.current || version !== settingsWriteRevision(RELAY_SCOPE)) return;
      setRelay((current) => keepDraft && hasRelayDraft(current) ? { ...current, settings } : relayForm(settings));
    } catch {
      if (!mountedRef.current || version !== settingsWriteRevision(RELAY_SCOPE)) return;
      setRelayError("Remote relay settings could not be loaded. Refresh to try again.");
    }
  }, []);
  const loadConnection = useCallback(async ({ announce = false, refresh = false } = {}) => {
    const version = settingsWriteRevision(RELAY_SCOPE);
    setTestResult(null);
    setRelayAction("loading");
    setRelayError(null);
    await awaitSettingsWrites(RELAY_SCOPE);
    // A settlement schedules a replacement read. Only that read may fill the form.
    if (!mountedRef.current || version !== settingsWriteRevision(RELAY_SCOPE)) return;
    await Promise.all([
      loadGateway({ announce, refresh }),
      loadRelay(true).finally(() => {
        if (version === settingsWriteRevision(RELAY_SCOPE)) setRelayAction(null);
      }),
    ]);
  }, [loadGateway, loadRelay]);

  const refreshDevices = useCallback((announce = false) => runOnce(relayRequest, async () => {
    await Promise.all([loadDevices(announce), loadConnection({ announce, refresh: true })]);
    if (mountedRef.current) announceModelsChanged();
  }), [loadDevices, loadConnection]);

  useEffect(() => {
    const unsubscribe = subscribeSettingsWrites(RELAY_SCOPE, () => {
      // The writer uses its reply or reconciles an uncertain outcome below.
      if (!submitting.current) void loadConnection({ refresh: false });
    });
    void refreshDevices();
    return unsubscribe;
  }, [refreshDevices, loadConnection]);

  const relayChanging = relayAction === "saving" || relayAction === "disconnecting";
  const relayDirty = hasRelayDraft(relay);
  useEffect(() => {
    if (!relayDirty && !relayChanging) return;
    return registerSettingsDirtyGuard(() => relayChanging
      ? { message: "Remote relay settings are still saving.", saving: true }
      : "Discard unsaved changes to the remote relay?");
  }, [relayDirty, relayChanging]);

  const relayActionsDisabled = relayAction !== null || gatewayLoading || devicesLoading || pairingWorking;
  const relayUrl = relay.url.trim();
  const relayOrigin = normalizeRelayOrigin(relayUrl);
  const keepsRelayToken = Boolean(relay.settings?.tokenSet && relay.settings.url && relayOrigin === relay.settings.url);
  const relayFeedback = [relay.settings?.error, relayError].filter(Boolean).join(" ");
  const needsRelay = Boolean(relay.settings?.enabled || relay.settings?.error || relayError);
  useEffect(() => {
    if (needsRelay) setRelayOpen(true);
  }, [needsRelay]);
  const editRelay = (field: "url" | "token" | "publicUrl", value: string) => {
    setRelay((current) => {
      if (field === "token") {
        const tokenOrigin = value ? normalizeRelayOrigin(current.url) ?? current.url.trim() : null;
        return { ...current, token: value, tokenOrigin };
      }
      if (field === "url" && current.token && current.tokenOrigin !== (normalizeRelayOrigin(value) ?? value.trim())) {
        return { ...current, url: value, token: "", tokenOrigin: null };
      }
      return { ...current, [field]: value };
    });
    setRelayError(null);
    setTestResult(null);
  };

  const phase = gatewayStatus?.phase ?? (gatewayError ? "error" : !gatewayStatus?.enabled ? "disabled"
    : gatewayStatus.running ? "running" : "error");
  useEffect(() => {
    if ((phase !== "starting" && phase !== "retrying") || gatewayLoading || relayChanging) return;
    let disposed = false;
    let reading = false;
    // Only the sidecar owns retry scheduling. Read transitions at most once
    // every 2.5 seconds and never restart the gateway from this timer.
    const poll = async () => {
      if (reading) return;
      reading = true;
      try {
        const next = await knowledgeApi.mobileGatewayStatus();
        if (disposed) return;
        setGatewayStatus(next);
        setGatewayError(null);
        if (next.phase !== "starting" && next.phase !== "retrying") window.clearInterval(timer);
        if (next.phase !== phase) announceModelsChanged();
      } catch {
        if (!disposed) setGatewayError("Gateway status could not be refreshed. Retrying…");
      } finally {
        reading = false;
      }
    };
    const timer = window.setInterval(() => void poll(), 2_500);
    return () => {
      disposed = true;
      window.clearInterval(timer);
    };
  }, [phase, gatewayLoading, relayChanging]);

  const changeRelay = (action: "test" | "save" | "disconnect") => {
    const disconnect = action === "disconnect";
    if (relayActionsDisabled || (!disconnect && !relayUrl)) return;
    void runOnce(relayRequest, async () => {
      const token = relayOrigin && relay.tokenOrigin === relayOrigin ? relay.token : "";
      const url = relayOrigin ?? (relayUrl || null);
      const publicOrigin = normalizeRelayOrigin(relay.publicUrl);
      const publicUrl = publicOrigin ?? (relay.publicUrl.trim() || null);
      const input = { url, ...(token ? { token } : {}), publicUrl };
      const testing = action === "test";
      setRelayAction(testing ? "testing" : disconnect ? "disconnecting" : "saving");
      setTestResult(null);
      setRelayError(null);
      try {
        if (testing) {
          const result = await knowledgeApi.testMobileRelaySettings(input);
          if (mountedRef.current) setTestResult(result);
          return;
        }
        submitting.current = true;
        const saved = await trackSettingsWrite(RELAY_SCOPE, () => disconnect
          ? knowledgeApi.clearMobileRelaySettings()
          : knowledgeApi.saveMobileRelaySettings(input));
        if (!saved) throw new Error("Remote relay settings are unavailable.");
        if (mountedRef.current) {
          setModeChanged(Boolean(relay.settings?.enabled) !== saved.enabled);
          setRelay(relayForm(saved));
          setPairing(null);
          await loadGateway({ refresh: false });
        }
        announceModelsChanged();
        onNotify(saved.enabled ? "Remote relay settings saved." : "Remote relay disconnected. Local Wi-Fi is selected.");
      } catch (error) {
        const validation = error instanceof ApiRequestError && error.status === 422 ? error.message.trim() : "";
        if (testing) {
          if (mountedRef.current) setRelayError(validation || "The relay could not be tested. Check the settings and try again.");
          return;
        }

        const uncertain = !(error instanceof ApiRequestError) || error.status >= 500;
        if (uncertain) {
          // The write may have committed before a gateway restart or network failure.
          if (mountedRef.current) {
            setPairing(null);
            setRelay((current) => ({ ...current, token: "", tokenOrigin: null }));
            await Promise.all([loadRelay(), loadGateway({ refresh: false })]);
          }
          announceModelsChanged();
        }
        const problem = uncertain ? "Could not confirm the relay change. Check the saved settings and gateway status."
          : disconnect ? "The remote relay could not be disconnected. Try again." : "Remote relay settings could not be saved. Try again.";
        if (mountedRef.current) setRelayError(validation || problem);
        else onNotify(problem);
      } finally {
        submitting.current = false;
        if (mountedRef.current) setRelayAction(null);
      }
    });
  };

  useEffect(() => {
    if (!pairing) return;
    setNowMilliseconds(Date.now());
    const timer = window.setInterval(() => setNowMilliseconds(Date.now()), 1_000);
    return () => window.clearInterval(timer);
  }, [pairing]);

  const pairingExpired = pairing ? isPairingExpired(pairing.expiresAt, nowMilliseconds) : false;

  useEffect(() => {
    if (!pairing || pairingExpired) return;
    let stopped = false;
    let requestInFlight = false;
    const checkForPairedDevice = async () => {
      if (requestInFlight) return;
      requestInFlight = true;
      const revision = devicesRevision.current;
      try {
        const nextDevices = sortPairedDevices(await knowledgeApi.pairedDevices());
        if (stopped || revision !== devicesRevision.current) return;
        setDevices(nextDevices);
        const pairedDevice = findDevicePairedForSession(pairing, nextDevices);
        if (!pairedDevice) return;
        announceModelsChanged();
        setPairing(null);
        onNotify(`${pairedDevice.name} is securely connected. You can pair another device now.`);
      } catch {
        // Pairing remains usable until expiry; transient polling failures stay quiet.
      } finally {
        requestInFlight = false;
      }
    };
    const timer = window.setInterval(() => void checkForPairedDevice(), 3_000);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [onNotify, pairing, pairingExpired]);

  const activeDeviceCount = devices.filter((device) => !device.revokedAt).length;

  const createPairing = async () => {
    if (relayChanging) return;
    if (connection.kind !== "secure") {
      onNotify("Start the secure mobile gateway before creating a pairing code.");
      return;
    }
    setPairingWorking(true);
    setDevicesError(null);
    try {
      const created = await knowledgeApi.createDevicePairing({
        scopes: [...DEFAULT_DEVICE_SCOPES],
        expiresInSeconds: 120,
      });
      setPairing(created);
      setNowMilliseconds(Date.now());
      onNotify("A one-time pairing code was created. It expires in two minutes.");
    } catch (error) {
      setDevicesError(error instanceof Error ? error.message : "A pairing code could not be created.");
      onNotify("A pairing code could not be created.");
    } finally {
      setPairingWorking(false);
    }
  };

  const copyValue = async (label: string, value: string) => {
    try {
      await writeClipboard(value);
      onNotify(`${label} copied.`);
    } catch {
      onNotify("Copy is unavailable. Select the value and copy it manually.");
    }
  };

  const copyPairingBundle = (currentPairing: DevicePairingSession) => {
    try {
      void copyValue("Pairing details", buildPairingCopyText(currentPairing, connection));
    } catch {
      onNotify("Secure gateway details are incomplete. Refresh before pairing.");
    }
  };

  const revokeDevice = async (device: PairedDevice) => {
    if (!window.confirm(`Revoke access for “${device.name}”? This device will need to pair again.`)) return;
    setRevokingDeviceId(device.id);
    setDevicesError(null);
    try {
      const revoked = await knowledgeApi.revokePairedDevice(device.id);
      // Discard any list or pairing poll that began before revocation committed.
      devicesRevision.current++;
      setDevices((current) => sortPairedDevices(current.map((item) => item.id === revoked.id ? revoked : item)));
      announceModelsChanged();
      onNotify(`${device.name} can no longer access this workspace.`);
    } catch (error) {
      setDevicesError(error instanceof Error ? error.message : "Device access could not be revoked.");
      onNotify("Device access could not be revoked.");
    } finally {
      setRevokingDeviceId(null);
    }
  };
  const switching = relay.settings?.enabled || Boolean(relayUrl);
  return <>
    <section className="mobile-connection-settings">
      <div className="setting-heading"><Smartphone size={16} /><span><strong>Mobile connection &amp; pairing</strong><small>Pair a phone without exposing your desktop token</small></span>
        <button className="quiet-button" type="button" disabled={devicesLoading || gatewayLoading || relayAction !== null} onClick={() => void refreshDevices(true)}><RefreshCw size={13} />Refresh</button>
      </div>
      <div className="gateway-badges" role="status">
        <span className={`gateway-phase is-${phase}`}>{gatewayLoading ? "Checking…" : PHASE_LABELS[phase]}</span>
        {gatewayStatus?.proxyRoute && <ProxyRoute route={gatewayStatus.proxyRoute} />}
      </div>
      <div className="mobile-connection-overview">
        <div className={`mobile-address-boundary is-${connection.kind}`}>
          <span><Laptop size={17} /></span>
          <div><small>Phone connection address</small><strong>{gatewayLoading ? "Checking secure gateway…" : connection.displayValue}</strong>{connection.explanation !== relay.settings?.error && <p>{connection.explanation}</p>}{connection.caFingerprint && <code className="gateway-ca-fingerprint">CA SHA-256 · {connection.caFingerprint}</code>}</div>
        </div>
        {!gatewayLoading && connection.kind !== "secure"
          ? null
          : <button className="primary-button" type="button" disabled={gatewayLoading || connection.kind !== "secure" || pairingWorking || relayChanging || Boolean(pairing && !pairingExpired)} onClick={() => void createPairing()}>
          {gatewayLoading ? "Checking gateway…" : connection.kind !== "secure" ? "Gateway unavailable" : pairingWorking ? "Creating…" : pairing && !pairingExpired ? "Pairing code active" : pairing ? "Generate a new code" : "Generate 2-minute code"}
          <ArrowRight size={13} />
        </button>}
      </div>

      {devicesError && devicesError !== connection.explanation && <p className="mobile-connection-error"><CircleAlert size={14} />{devicesError}</p>}

      {pairing && !relayChanging && <article className={`pairing-details ${pairingExpired ? "is-expired" : ""}`}>
        <header>
          <span><small>One-time pairing</small><strong>{pairing.workspaceName}</strong></span>
          <em>{formatPairingExpiry(pairing.expiresAt, nowMilliseconds)}</em>
        </header>
        <div className="pairing-field-grid">
          <div className="pairing-field is-wide"><small>Connection address</small><span><code>{connection.displayValue}</code>{connection.connectionAddress && <button type="button" title="Copy connection address" aria-label="Copy connection address" onClick={() => void copyValue("Connection address", connection.connectionAddress ?? "")}><Copy size={13} /></button>}</span></div>
          <div className="pairing-field"><small>Pairing ID</small><span><code title={pairing.pairingId}>{pairing.pairingId}</code><button type="button" title="Copy pairing ID" aria-label="Copy pairing ID" disabled={pairingExpired} onClick={() => void copyValue("Pairing ID", pairing.pairingId)}><Copy size={13} /></button></span></div>
          <div className="pairing-field is-code"><small>Pairing code</small><span><code title={pairing.pairingCode}>{pairing.pairingCode}</code><button type="button" title="Copy pairing code" aria-label="Copy pairing code" disabled={pairingExpired} onClick={() => void copyValue("Pairing code", pairing.pairingCode)}><Copy size={13} /></button></span></div>
          <div className="pairing-field"><small>CA SHA-256</small><span><code title={connection.caFingerprint ?? "Unavailable"}>{connection.caFingerprint ?? "Unavailable"}</code>{connection.caFingerprint && <button type="button" title="Copy CA fingerprint" aria-label="Copy CA fingerprint" disabled={pairingExpired} onClick={() => void copyValue("CA fingerprint", connection.caFingerprint ?? "")}><Copy size={13} /></button>}</span></div>
          <div className="pairing-field"><small>Workspace ID</small><span><code title={pairing.workspaceId}>{pairing.workspaceId}</code><button type="button" title="Copy workspace ID" aria-label="Copy workspace ID" disabled={pairingExpired} onClick={() => void copyValue("Workspace ID", pairing.workspaceId)}><Copy size={13} /></button></span></div>
          <div className="pairing-field"><small>Protocol and expiry</small><span><code>v{connection.protocolVersion ?? pairing.protocolVersion} · {formatAbsoluteTime(pairing.expiresAt)}</code></span></div>
        </div>
        {connection.caCertificatePem && <details className="pairing-ca-certificate"><summary>CA certificate <span>Public trust anchor</span></summary><pre>{connection.caCertificatePem}</pre><button className="quiet-button" type="button" disabled={pairingExpired} onClick={() => void copyValue("CA certificate", connection.caCertificatePem ?? "")}><Copy size={13} />Copy certificate</button></details>}
        <footer>
          <span>{pairingExpired ? "This code can no longer be exchanged. Generate a new one." : "The code is shown once. Share it only with the phone you are pairing."}</span>
          <button className="primary-button" type="button" disabled={pairingExpired || connection.kind !== "secure"} onClick={() => copyPairingBundle(pairing)}><Copy size={13} />Copy all details</button>
        </footer>
      </article>}
      <div className="paired-devices-heading">
        <span><strong>Paired devices</strong><small>{devicesLoading ? "Loading access…" : `${activeDeviceCount} active · ${devices.length - activeDeviceCount} revoked`}</small></span>
      </div>
      {devicesLoading ? <div className="paired-devices-empty"><span className="gx-spinner" aria-hidden="true" /><p>Checking device access…</p></div> : devices.length === 0 ? <div className="paired-devices-empty"><Smartphone size={20} /><strong>No paired devices</strong><p>Generate a one-time code when your secure mobile gateway is ready.</p></div> : <div className="paired-device-list">
        {devices.map((device) => <article key={device.id} className={device.revokedAt ? "is-revoked" : ""}>
          <span className="paired-device-icon"><Smartphone size={16} /></span>
          <div>
            <span className="paired-device-name"><strong>{device.name}</strong><em>{device.revokedAt ? "Revoked" : "Active"}</em></span>
            <small>{device.platform} · {formatDeviceLastUsed(device.lastUsedAt, nowMilliseconds)} · paired {formatAbsoluteTime(device.createdAt)}</small>
            <p>{device.scopes.includes("transcription:stream") ? "Knowledge access and live transcription" : "Knowledge access"}</p>
          </div>
          {device.revokedAt ? <span className="revoked-at">{formatAbsoluteTime(device.revokedAt)}</span> : <button className="quiet-button is-danger" type="button" disabled={revokingDeviceId === device.id} onClick={() => void revokeDevice(device)}>{revokingDeviceId === device.id ? "Revoking…" : "Revoke"}</button>}
        </article>)}
      </div>}
    </section>

    <section aria-labelledby={`${relayId}-title`}>
      <details className="settings-disclosure" open={relayOpen} onToggle={(event) => setRelayOpen(event.currentTarget.open)}>
        <summary><Globe size={16} /><span><strong id={`${relayId}-title`}>Remote relay</strong><small>Connect from other networks through your own server.</small></span></summary>
      <form className="service-editor mobile-relay-form" noValidate onSubmit={(event) => { event.preventDefault(); changeRelay("save"); }}>
        <fieldset className="service-fields" disabled={relayAction !== null}>
          <div className="service-field">
            <label htmlFor={`${relayId}-url`}>Relay URL</label>
            <div className="service-control"><input id={`${relayId}-url`} type="url" placeholder="https://relay.yourdomain.com" value={relay.url}
              autoComplete="off" spellCheck={false} onChange={(event) => editRelay("url", event.target.value)} /></div>
          </div>
          <div className="service-field">
            <label htmlFor={`${relayId}-token`}>Relay token</label>
            <div className="service-control"><input id={`${relayId}-token`} type="password" placeholder={keepsRelayToken ? "Saved · leave blank to keep" : "Enter relay token"}
              value={relay.token} autoComplete="off" spellCheck={false} onChange={(event) => editRelay("token", event.target.value)} /></div>
          </div>
          <details>
            <summary>Advanced: custom phone URL (optional)</summary>
            <div className="service-field">
              <label htmlFor={`${relayId}-public-url`}>Custom phone URL</label>
              <div className="service-control">
                <input id={`${relayId}-public-url`} type="url" placeholder="https://phone.relay.yourdomain.com" value={relay.publicUrl}
                  autoComplete="off" spellCheck={false} aria-describedby={`${relayId}-public-url-help`} onChange={(event) => editRelay("publicUrl", event.target.value)} />
                <small id={`${relayId}-public-url-help`}>Optional — leave blank to use port 6100 on your relay host; set only if sharing port 443 via SNI.</small>
              </div>
            </div>
          </details>
        </fieldset>
        <footer className="service-editor-footer">
          <div className="service-outcome-slot">
            {relayFeedback && !testResult ? <p className="service-outcome is-error" role="alert"><CircleAlert size={14} />{relayFeedback}</p>
              : relayAction === "loading" && <p className="service-outcome" role="status">Loading relay settings…</p>}
            {testResult && <p className={`service-outcome${testResult.ok ? "" : " is-error"}`} role={testResult.ok ? "status" : "alert"}>
              {testResult.message} <ProxyRoute route={testResult.proxyRoute} />
            </p>}
          </div>
          <div className="service-actions">
            {(relay.settings?.enabled || relay.settings?.error) && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={relayActionsDisabled}
              onClick={() => changeRelay("disconnect")}>{relayAction === "disconnecting" ? "Disconnecting…" : "Use local Wi-Fi"}</button>}
            <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={relayActionsDisabled || !relayUrl}
              onClick={() => changeRelay("test")}>{relayAction === "testing" ? "Testing…" : "Test connection"}</button>
            <button type="submit" className="gx-btn gx-btn-primary gx-btn-sm" disabled={relayActionsDisabled || !relayUrl}>{relayAction === "saving" ? "Saving…" : "Save & connect"}</button>
          </div>
        </footer>
      </form>
      </details>
      {activeDeviceCount > 0 && (switching || modeChanged) && <p className="settings-inset-note">
        If you switch between the remote relay and local Wi-Fi and the host changes, update the connection address on your paired phones.
      </p>}
    </section>
  </>;
}
