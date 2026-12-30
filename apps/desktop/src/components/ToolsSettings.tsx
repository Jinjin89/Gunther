import type { McpServerInput, McpServerOut, RegisteredCommandOut } from "@gunther/contracts";
import { open } from "@tauri-apps/plugin-dialog";
import { BookOpen, FolderOpen, Plug, ShieldCheck } from "lucide-react";
import { useEffect, useId, useState, type FormEvent, type ReactNode } from "react";
import { isTauriRuntime } from "../capture/captureBridge";
import { formatBytes } from "../items/sourceContent";
import { toolsApi } from "../toolsApi";

type Props = { onNotify: (message: string) => void };
const quiet = "gx-btn gx-btn-quiet gx-btn-sm";
const primary = "gx-btn gx-btn-primary gx-btn-sm";
const ghost = "gx-btn gx-btn-ghost gx-btn-sm";
const wrap = { flexWrap: "wrap", maxWidth: "100%" } as const;
const value = (data: FormData, key: string) => String(data.get(key) ?? "").trim();

function Row({ title, children, actions }: { title: ReactNode; children?: ReactNode; actions?: ReactNode }) {
  return <div className="setting-row" style={wrap}>
    <span style={{ flex: "1 1 15em", minWidth: 0, overflowWrap: "anywhere" }}>
      <strong>{title}</strong>{children}
    </span>
    {actions && <div className="service-actions" style={wrap}>{actions}</div>}
  </div>;
}

function Badge({ children, state = "" }: { children: ReactNode; state?: "" | "configured" | "error" }) {
  return <span className={`service-badge ${state && `is-${state}`}`}
    style={{ display: "inline-flex", whiteSpace: "normal", overflowWrap: "anywhere" }}>
    {state && <i aria-hidden="true" />}{children}
  </span>;
}

function Field({ label, name, hint, children, optional, type = "text", ...props }: {
  label: string; name: string; hint?: string; children?: ReactNode; optional?: boolean;
  type?: string; defaultValue?: string; readOnly?: boolean; maxLength?: number; placeholder?: string;
}) {
  const id = useId();
  return <div className="service-field">
    <label htmlFor={children ? undefined : id}>{label}</label>
    <div className="service-control">
      {children ?? <input {...props} id={id} name={name} type={type} autoComplete="off" required={!optional}
        aria-describedby={hint ? `${id}-help` : undefined} />}
      {hint && <small id={`${id}-help`}>{hint}</small>}
    </div>
  </div>;
}

function Editor({ submit, busy, onSave, cancel, children }: {
  submit: string; busy: boolean; onSave: (data: FormData) => void; cancel: () => void; children: ReactNode;
}) {
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!busy) onSave(new FormData(event.currentTarget));
  }
  return <form className="service-editor" aria-label={submit} onSubmit={save} autoComplete="off">
    <fieldset className="service-fields" disabled={busy} style={{ minWidth: 0, padding: 0, margin: 0, border: 0 }}>
      {children}
    </fieldset>
    <footer className="service-editor-footer">
      <button className={ghost} type="button" disabled={busy} onClick={cancel}>Cancel</button>
      <button className={primary} type="submit" disabled={busy}>{submit}</button>
    </footer>
  </form>;
}

// Keep each resource independent. A slow Python setup or an unavailable server
// should leave the other settings usable.
function useResource<T>(load: () => Promise<T>, label: string) {
  const [data, setData] = useState<T>();
  const [busy, setBusy] = useState("Loading…");
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    let active = true;
    setBusy("Loading…");
    setError("");
    void load().then((result) => {
      if (active) setData(result);
    }).catch(() => {
      if (active) setError(`Could not load ${label}.`);
    }).finally(() => { if (active) setBusy(""); });
    return () => { active = false; };
  }, [load, label, revision]);

  async function change(progress: string, action: (previous: T) => Promise<T>, failure?: string) {
    if (busy || data === undefined) return;
    setBusy(progress);
    setError("");
    try {
      setData(await action(data));
    } catch (reason) {
      setError(failure ?? (reason instanceof Error ? reason.message : `Could not update ${label}.`));
    } finally {
      setBusy("");
    }
  }

  const feedback = (error || busy) && <div className="setting-row" style={wrap}>
    {error ? <p className="service-outcome is-error" role="alert">{error}</p>
      : <p className="service-outcome" role="status">{busy}</p>}
    {error && data === undefined && <button type="button" className={quiet} onClick={() => setRevision(revision + 1)}>Retry</button>}
  </div>;
  return { data, busy: Boolean(busy), change, feedback, setError };
}

function RuntimeSettings({ onNotify }: Props) {
  const { data: status, busy: updating, change, feedback, setError } = useResource(toolsApi.getRuntime, "the Python runtime");
  const [editor, setEditor] = useState<"clear" | "import" | null>(null);
  const [picking, setPicking] = useState(false);
  const busy = updating || picking;
  const contained = status?.runnerAvailable && status.containmentOk && status.containmentMode !== "unavailable";
  const starterFailed = Boolean(contained && status.starterReady && !status.available);
  const unavailable = <Badge state="error">Unavailable — Tools disabled</Badge>;

  function notifyRuntimeUpdate(message: string) {
    window.dispatchEvent(new CustomEvent("gunther:tools-runtime-updated"));
    onNotify(message);
  }

  function verify() {
    void change("Verifying the sandbox…", async () => {
      const result = await toolsApi.getRuntime(true);
      notifyRuntimeUpdate(result.runnerAvailable && result.containmentOk && !result.starterReady
        ? "Sandbox verified. Set up the Python starter pack to run tools."
        : result.available ? "Sandbox and Python verified." : result.detail || "Check the Python runtime.");
      return result;
    });
  }

  function setup(path?: string) {
    void change(path ? "Importing the starter pack…" : "Setting up Python…", async () => {
      const result = await toolsApi.setupRuntime(path);
      setEditor(null);
      notifyRuntimeUpdate(result.available ? "Python is ready." : result.detail || "Check the Python runtime.");
      return result;
    });
  }
  async function choosePack() {
    setError("");
    if (!isTauriRuntime()) return setEditor("import");
    setPicking(true);
    try {
      const path = await open({ title: "Import offline pack", multiple: false, directory: false,
        filters: [{ name: "Starter pack", extensions: ["zip", "tar.gz", "tgz", "gz"] }] });
      if (typeof path === "string") setup(path);
    } catch {
      setError("Could not open the file picker.");
    } finally {
      setPicking(false);
    }
  }

  return <section aria-label="Python runtime">
    <div className="setting-heading"><ShieldCheck size={16} /><span><strong>Python runtime</strong>
      <small>uv installs Python 3.12 and its packages. Scripts run locally with networking off.</small></span></div>
    {status && <>
      <Row title={contained ? "Sandbox ready" : status.runnerAvailable ? "Runner installed — sandbox check failed" : "Runner unavailable"}
        actions={contained ? <Badge state="configured">{status.containmentMode}</Badge> : unavailable}>
        {!starterFailed && status.detail && <small>{status.detail}</small>}
        {status.pythonPath && <small>{status.pythonPath}</small>}
        {!status.uvPath && <small>Install uv to set up or import Python packages.</small>}
      </Row>
      <Row title={starterFailed ? "Starter pack check failed" : status.starterReady ? "Starter pack ready" : "Starter pack not installed"}
        actions={<>
          {starterFailed && unavailable}
          <small>{formatBytes(status.diskBytes)} on disk</small>
        </>}>
        {starterFailed && status.detail && <small>{status.detail}</small>}
        <small>{status.starterPackages.join(", ")}</small>
      </Row>
      {!editor && <div className="setting-row" style={wrap}>
        <div className="service-actions" style={wrap}>
          <button type="button" className={primary} disabled={busy || !status.uvPath || status.starterReady} onClick={() => setup()}>Set up Python</button>
          <button type="button" className={quiet} disabled={busy || !status.uvPath} onClick={() => void choosePack()}>Import offline pack…</button>
          <button type="button" className={quiet} disabled={busy} onClick={verify}>Verify</button>
        </div>
        <button type="button" className={ghost} disabled={busy || (!status.diskBytes && !status.starterReady)}
          onClick={() => { setError(""); setEditor("clear"); }}>Clear cache</button>
      </div>}
      {editor === "import" && <Editor submit="Import pack" busy={busy} cancel={() => { setEditor(null); setError(""); }}
        onSave={(data) => {
          const path = value(data, "path");
          if (path) setup(path);
          else setError("Enter the path to a starter pack.");
        }}>
        <Field name="path" label="Offline pack path" hint="Choose a .zip or .tar.gz file on this computer." />
      </Editor>}
      {editor === "clear" && <Row title="Remove Python and all cached packages?" actions={<>
        <button type="button" className={ghost} disabled={busy} onClick={() => { setEditor(null); setError(""); }}>Cancel</button>
        <button type="button" className={quiet} disabled={busy} onClick={() => void change("Clearing the cache…", async () => {
          const result = await toolsApi.clearRuntimeCache();
          setEditor(null);
          notifyRuntimeUpdate("Python cache cleared.");
          return result;
        })}>Confirm clear</button>
      </>}><small>Set up Python again before running scripts. Saved library files will stay in place.</small></Row>}
    </>}
    {feedback}
  </section>;
}

function serverInput(data: FormData): McpServerInput {
  const name = value(data, "name");
  if (!name) throw new Error("Enter a server name.");
  const keys = Array.from(new Set(value(data, "keys").split(/[\s,]+/).filter(Boolean)));
  if (keys.some((key) => !/^[a-z_][a-z0-9_]*$/i.test(key))) {
    throw new Error("Use environment variable names only. Remove assignments and values.");
  }
  if (data.get("transport") === "http") {
    const url = value(data, "url");
    let endpoint: URL;
    try { endpoint = new URL(url); } catch { throw new Error("Enter a public HTTPS endpoint."); }
    if (endpoint.protocol !== "https:" || endpoint.username || endpoint.password || endpoint.search || endpoint.hash) {
      throw new Error("Enter a public HTTPS endpoint without credentials, a query or a fragment.");
    }
    if (keys.length > 1) throw new Error("Enter one environment variable name for the bearer token.");
    return { name, transport: "http", url, enabled: false,
      ...(keys[0] && { authMode: "bearer", policy: { tokenEnv: keys[0] } }) };
  }
  const executable = value(data, "command");
  if (!executable) throw new Error("Enter the full path to the server executable.");
  const args = value(data, "args").split(/\r?\n/).filter(Boolean);
  return { name, transport: "stdio", command: [executable, ...args], envKeys: keys, enabled: false };
}

function toggleInput(server: McpServerOut): McpServerInput {
  const { id, name, transport, command, url, envKeys, authMode, policy } = server;
  return { id, name, transport, command: command ?? [], url: url ?? null, envKeys: envKeys ?? [],
    authMode: authMode ?? "none", enabled: !server.enabled, policy: policy ?? {} };
}

function McpSettings({ onNotify }: Props) {
  const { data, busy, change, feedback, setError } = useResource(toolsApi.listMcpServers, "MCP servers");
  const [adding, setAdding] = useState(false);
  const [http, setHttp] = useState(false);
  const [testing, setTesting] = useState<Record<string, string>>({});
  function save(form: FormData) {
    let input: McpServerInput;
    try {
      input = serverInput(form);
    } catch (error) {
      setError(error instanceof Error ? error.message : "Check the server fields.");
      return;
    }
    if (data?.some((server) => server.name === input.name)) {
      setError("A server already uses this name.");
      return;
    }
    void change("Saving the server…", async (servers) => {
      const saved = await toolsApi.saveMcpServer(input);
      setAdding(false);
      onNotify("Server added. Test the connection before enabling it.");
      return [...servers, saved];
    }, "Could not save this server. Check the address, command and environment key names.");
  }
  return <section aria-label="MCP servers">
    <div className="setting-heading"><Plug size={16} /><span><strong>MCP servers</strong>
      <small>Test a trusted server to discover its tools. Local stdio servers run unsandboxed with your user and network access.</small></span></div>
    {data?.map((server) => {
      const drifted = server.policy?.schemaDrifted === true;
      const stdio = server.transport === "stdio";
      return <Row key={server.id} title={server.name} actions={<>
        <label className="service-switch">
          <input type="checkbox" role="switch" aria-label={`Enable ${server.name}`} checked={Boolean(server.enabled)}
            disabled={busy} onChange={() => void change("Updating the server…", async (servers) => {
              const saved = await toolsApi.saveMcpServer(toggleInput(server));
              return servers.map((item) => item.id === saved.id ? saved : item);
            }, "Could not change this server’s status.")} />
          <i aria-hidden="true" />
        </label>
        <button type="button" className={quiet} disabled={busy} onClick={() => void change("Testing the connection…", async (servers) => {
          const result = await toolsApi.testMcpServer(server.id);
          const summary = result.schemaDrifted ? "Review the changed tools before using this server."
            : result.ok ? `Connected · ${result.tools.length} tools` : "Connection failed. Check the server and its credentials.";
          setTesting((old) => ({ ...old, [server.id]: summary }));
          return servers.map((item) => item.id !== server.id ? item : {
            ...item, policy: { ...item.policy, schemaDrifted: result.schemaDrifted || drifted },
          });
        }, "Could not test this server. Check the connection.")}>Test connection</button>
        <button type="button" className={ghost} disabled={busy} aria-label={`Remove ${server.name}`}
          onClick={() => void change("Removing the server…", async (servers) => {
            await toolsApi.deleteMcpServer(server.id);
            return servers.filter((item) => item.id !== server.id);
          }, "Could not remove this server.")}>Remove</button>
      </>}>
        <small><Badge>{stdio ? "stdio" : "Streamable HTTP"}</Badge>{" "}
          {drifted && <Badge state="error">Schema changed</Badge>}</small>
        <small>{stdio ? "Local process · unsandboxed" : "HTTPS endpoint"}</small>
        {testing[server.id] && <small role="status">{testing[server.id]}</small>}
      </Row>;
    })}
    {data && !adding && <Row title={data.length ? "Connect another server" : "No servers configured"} actions={
      <button type="button" className={quiet} disabled={busy} onClick={() => { setHttp(false); setAdding(true); setError(""); }}>Add MCP server</button>
    } />}
    {adding && <Editor busy={busy} submit="Save server" onSave={save} cancel={() => { setAdding(false); setError(""); }}>
      <Field label="Server name" name="name" maxLength={160} />
      <Field label="Transport" name="transport">
        <select name="transport" aria-label="Transport" value={http ? "http" : "stdio"} onChange={(e) => setHttp(e.target.value === "http")}>
          <option value="stdio">stdio</option><option value="http">Streamable HTTP</option>
        </select>
      </Field>
      {http ? <Field name="url" label="Server URL" type="url" hint="Use a public HTTPS endpoint without credentials." /> : <>
        <Field name="command" label="Command" hint="Enter the full executable path. Testing starts this process on your computer." />
        <Field name="args" label="Arguments" hint="Enter one argument per line. Keep secrets out of the command.">
          <textarea aria-label="Arguments" name="args" rows={2} spellCheck={false} />
        </Field>
      </>}
      <Field key={http ? "http" : "stdio"} name="keys" optional label={http ? "Bearer token variable" : "Environment key names"}
        hint={http ? "Optional. Enter the name of the variable holding your token." : "Optional. Separate names with commas. Keep the values in your environment."} />
    </Editor>}
    {feedback}
  </section>;
}

function FolderSettings({ onNotify }: Props) {
  const { data, busy: updating, change, feedback, setError } = useResource(toolsApi.listFolders, "authorized folders");
  const [path, setPath] = useState<string | null>(null);
  const [picking, setPicking] = useState(false);
  const busy = updating || picking;

  async function chooseFolder() {
    setError("");
    if (!isTauriRuntime()) return setPath("");
    setPicking(true);
    try {
      const picked = await open({ directory: true, multiple: false, title: "Authorize a folder" });
      if (typeof picked === "string") setPath(picked);
    } catch {
      setError("Could not open the folder picker.");
    } finally {
      setPicking(false);
    }
  }

  return <>
    <Row title="Authorized folders" actions={data && path === null &&
      <button className={quiet} type="button" disabled={busy} onClick={() => void chooseFolder()}>Authorize folder…</button>}>
      <small>Attach a folder in Ask to share a read-only snapshot of its files.</small>
    </Row>
    {data?.map((folder) => <Row key={folder.id} title={folder.alias} actions={<>
      <Badge>{folder.readOnly === false ? "Export with approval" : "Read-only"}</Badge>
      <button className={ghost} type="button" disabled={busy} aria-label={`Remove ${folder.alias}`}
        onClick={() => void change("Removing folder access…", async (folders) => {
          await toolsApi.deleteFolder(folder.id);
          return folders.filter((item) => item.id !== folder.id);
        })}>Remove</button>
    </>}><small>{folder.rootPath}</small></Row>)}
    {path !== null && <Editor busy={busy} submit="Authorize folder" cancel={() => { setPath(null); setError(""); }}
      onSave={(form) => void change("Authorizing the folder…", async (folders) => {
        const alias = value(form, "alias");
        const rootPath = path || value(form, "path");
        if (!alias || !rootPath) throw new Error("Enter a folder alias and path.");
        const folder = await toolsApi.addFolder({ alias, rootPath, readOnly: !form.has("exports") });
        setPath(null);
        onNotify("Folder authorized.");
        return [...folders, folder];
      })}>
      <Field name="alias" label="Folder alias" maxLength={160} defaultValue={path.split(/[/\\]/).pop() ?? ""} />
      <Field name="path" label="Folder path" defaultValue={path} readOnly={isTauriRuntime()} />
      <label className="service-outcome"><input type="checkbox" name="exports" />Allow exports after approval</label>
    </Editor>}
    {feedback}
  </>;
}

const argumentTypes = {
  literal: "Literal", string: "Text", number: "Number", input_file: "Input file", output_file: "Output file",
};
type Slot = { id: number; type: string };

function argvPreview(template: RegisteredCommandOut["argvTemplate"]) {
  if (!template?.length) return "No arguments";
  return template.map((slot) => slot.type === "literal" ? JSON.stringify(slot.value) : `<${slot.name} · ${slot.type}>`).join(" ");
}

function CommandSettings({ onNotify }: Props) {
  const { data, busy, change, feedback, setError } = useResource(toolsApi.listCommands, "registered commands");
  const [adding, setAdding] = useState(false);
  const [slots, setSlots] = useState<Slot[]>([]);
  function submit(form: FormData) {
    void change("Registering the command…", async (commands) => {
      const name = value(form, "name");
      const executablePath = value(form, "path");
      if (!name || !executablePath) throw new Error("Enter a name and executable path.");
      const argvTemplate = slots.map(({ type, id }) => {
        const text = value(form, `arg-${id}`);
        return type === "literal" ? { type, value: text } : { type, name: text };
      });
      const saved = await toolsApi.addCommand({ name, executablePath, description: value(form, "description"), argvTemplate });
      setAdding(false);
      onNotify("Command registered.");
      return [...commands, saved];
    });
  }
  return <>
    <Row title="Registered commands" actions={data && !adding &&
      <button type="button" className={quiet} disabled={busy}
        onClick={() => { setAdding(true); setSlots([]); setError(""); }}>Register command</button>}>
      <small>Pin an executable and the arguments it accepts. Each run needs your approval.</small>
    </Row>
    {data?.map((command) => <Row key={command.id} title={command.name} actions={
      <button type="button" className={ghost} disabled={busy} aria-label={`Remove ${command.name}`}
        onClick={() => void change("Removing the command…", async (commands) => {
          await toolsApi.deleteCommand(command.id);
          return commands.filter((item) => item.id !== command.id);
        })}>Remove</button>
    }>
      {command.description && <small>{command.description}</small>}
      <small>{command.executablePath} · <code title={command.executableSha256}>SHA-256 {command.executableSha256.slice(0, 12)}…</code></small>
      <small>argv · <code>{argvPreview(command.argvTemplate)}</code></small>
    </Row>)}
    {adding && <Editor submit="Save command" busy={busy} onSave={submit} cancel={() => { setAdding(false); setError(""); }}>
      <Field name="name" label="Command name" maxLength={160} />
      <Field name="path" label="Executable path" hint="Enter the full path to a single executable." />
      <Field name="description" label="Description" optional />
      {slots.map((slot, index) => {
        const label = `Argument ${index + 1}`;
        return <Field key={slot.id} name={`arg-${slot.id}`} label={label}>
          <div className="service-actions" style={wrap}>
            <select aria-label={`${label} type`} value={slot.type}
              onChange={(e) => setSlots(slots.map((s) => s.id === slot.id ? { ...s, type: e.target.value } : s))}>
              {Object.entries(argumentTypes).map(([type, title]) => <option value={type} key={type}>{title}</option>)}
            </select>
            <button type="button" className={ghost} aria-label={`Remove argument ${index + 1}`}
              onClick={() => setSlots(slots.filter((s) => s.id !== slot.id))}>Remove</button>
          </div>
          <input key={slot.type} name={`arg-${slot.id}`} required autoComplete="off"
            placeholder={slot.type === "literal" ? "Fixed value" : "Unique argument name"}
            aria-label={`${label} ${slot.type === "literal" ? "value" : "name"}`} />
        </Field>;
      })}
      <div><button className={quiet} type="button"
        onClick={() => setSlots([...slots, { id: (slots.at(-1)?.id ?? 0) + 1, type: "literal" }])}>Add argument</button></div>
    </Editor>}
    {feedback}
  </>;
}

function SkillSettings() {
  const { data, feedback } = useResource(toolsApi.listSkills, "skills");
  return <section aria-label="Skills">
    <div className="setting-heading"><BookOpen size={16} /><span><strong>Skills</strong>
      <small>Use a slash command in Ask. Add custom skills in <code>~/Gunther/Skills/</code>.</small></span></div>
    {data?.errors.map(({ skill, error }) => <div className="setting-row is-problem" key={skill}>
      <p className="service-outcome is-error" role="alert" style={{ overflowWrap: "anywhere" }}>{skill} — {error}</p>
    </div>)}
    {data?.skills.map((skill) => <Row key={skill.command} title={<>/{skill.command} · {skill.title}</>}
      actions={<Badge>{skill.custom ? "Custom" : "Built-in"}</Badge>}>
      <small>{skill.description}</small>
      {skill.reach.length > 0 && <div className="service-actions" style={wrap}>
        {skill.reach.map((reach) => <Badge key={reach}>{reach.replaceAll("_", " ")}</Badge>)}
      </div>}
    </Row>)}
    {data && !data.skills.length && <div className="setting-row"><small>No skills available.</small></div>}
    {feedback}
  </section>;
}

export function ToolsSettings({ onNotify }: Props) {
  return <>
    <RuntimeSettings onNotify={onNotify} />
    <McpSettings onNotify={onNotify} />
    <section aria-label="Authorized folders and registered commands">
      <div className="setting-heading"><FolderOpen size={16} /><span><strong>Local access</strong>
        <small>Choose folders and commands that Ask can use on this computer.</small></span></div>
      <FolderSettings onNotify={onNotify} />
      <CommandSettings onNotify={onNotify} />
    </section>
    <SkillSettings />
  </>;
}
