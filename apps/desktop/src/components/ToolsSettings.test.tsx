import type { McpServerOut, ToolRuntimeStatusOut } from "@gunther/contracts";
import { open } from "@tauri-apps/plugin-dialog";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AnswerStoppedError, AnswerStreamError } from "../api";
import { toolsApi } from "../toolsApi";
import { ToolsSettings } from "./ToolsSettings";

vi.mock("@tauri-apps/plugin-dialog", () => ({ open: vi.fn() }));
vi.mock("@tauri-apps/api/core", async (original) => ({
  ...await original<typeof import("@tauri-apps/api/core")>(),
  invoke: vi.fn().mockResolvedValue({ baseUrl: "http://127.0.0.1:29001", authToken: "sidecar-only" }),
}));

const ready: ToolRuntimeStatusOut = {
  available: true, runnerAvailable: true, runnerPath: "/runner", uvPath: "/uv", runtimeDir: "/runtime",
  containmentMode: "landlock+seccomp", containmentOk: true, starterReady: true, starterPackages: ["numpy", "pandas"],
  diskBytes: 2 * 1024 * 1024, pythonPath: "/runtime/bin/python", detail: "",
};
const empty = { ...ready, available: false, starterReady: false, pythonPath: null, diskBytes: 0 };
const failedCheck = {
  ...ready, available: false, runnerAvailable: true, containmentMode: "seatbelt", containmentOk: false, uvPath: null,
  detail: "pre_exec:setrlimit(RLIMIT_NOFILE): Invalid argument (os error 22)",
};
const server: McpServerOut = {
  id: "s1", name: "Reference tools", transport: "stdio", command: ["/bin/tool", "private-argument"],
  enabled: false, envKeys: ["DEMO_KEY"], pinnedSchemaDigest: "pin", lastCheckedAt: null, createdAt: "",
};
const routes = new Map<string, unknown>();
const requests: Array<{ key: string; url: string; body: unknown; headers: Headers; signal: AbortSignal | null | undefined }> = [];
const button = (name: string) => screen.getByRole("button", { name });
const notify = vi.fn();
const setup = () => {
  const user = userEvent.setup();
  render(<ToolsSettings onNotify={notify} />);
  return user;
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

beforeEach(() => {
  routes.clear();
  requests.length = 0;
  routes.set("GET /workspace/bootstrap", { workspaceId: "workspace" });
  routes.set("GET /tools/runtime", ready);
  for (const resource of ["folders", "mcp", "commands", "skills"]) routes.set(`GET /tools/${resource}`, []);
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit = {}) => {
    const key = `${init.method ?? "GET"} ${url.slice(url.indexOf("/api/") + 4)}`;
    requests.push({ key, url, body: init.body && JSON.parse(String(init.body)), headers: new Headers(init.headers), signal: init.signal });
    if (!routes.has(key)) throw new Error(`Unexpected request ${key}`);
    const result = await routes.get(key);
    return result instanceof Response ? result : Response.json(result);
  }));
});
afterEach(() => vi.unstubAllGlobals());

describe("Tools settings", () => {
  it("shows containment, native commands and skills, keeping invalid manifests separate", async () => {
    routes.set("GET /tools/folders", [{ id: "f", alias: "Tables", rootPath: "/data", readOnly: true }]);
    routes.set("GET /tools/commands", [{
      id: "c", name: "Format", executablePath: "/bin/format", executableSha256: "123456789abcdef",
      argvTemplate: [{ type: "literal", value: "--in" }, { type: "input_file", name: "source" }],
    }]);
    routes.set("GET /tools/skills", [
      ...["analyze", "ingest", "extract", "organize", "summarize"].map((command) => ({
        command, title: "Title", reach: ["workbench"], custom: command === "summarize", error: null,
      })),
      { command: "broken", error: "Missing manifest" },
    ]);
    const user = setup();
    expect(await screen.findByText("landlock+seccomp")).toBeVisible();
    expect(screen.getByText("/runtime/bin/python")).toBeVisible();
    expect(screen.getByText("numpy, pandas")).toBeVisible();
    expect(screen.getByText("2.0 MB on disk")).toBeVisible();
    expect(screen.getByText("Read-only")).toBeVisible();
    expect(screen.getByText("/data")).toBeVisible();
    expect(screen.getByText(/\/bin\/format/)).toBeVisible();
    expect(screen.getByText(/SHA-256 123456789abc/)).toBeVisible();
    expect(screen.getByText(/--in.*source.*input_file/)).toBeVisible();
    expect(screen.getAllByText("Built-in")).toHaveLength(4);
    expect(screen.getByText("Custom")).toBeVisible();
    expect(screen.getByText(/\/analyze/)).toBeVisible();
    expect(screen.getAllByText("workbench")).toHaveLength(5);
    expect(screen.getByRole("alert")).toHaveTextContent("broken — Missing manifest");
    for (const [name, path] of [["Tables", "folders/f"], ["Format", "commands/c"]] as const) {
      routes.set(`DELETE /tools/${path}`, { deleted: true });
      await user.click(button(`Remove ${name}`));
      expect(screen.queryByText(name)).toBeNull();
    }
  });

  it("sets up Python, confirms cache removal and imports a pack in a browser", async () => {
    routes.set("GET /tools/runtime", empty);
    routes.set("POST /tools/runtime/setup", ready);
    routes.set("POST /tools/runtime/clear-cache", empty);
    const user = setup();
    await user.click(await screen.findByRole("button", { name: "Set up Python" }));
    expect(await screen.findByText("Starter pack ready")).toBeVisible();
    expect(requests.at(-1)?.body).toEqual({});
    await user.click(button("Clear cache"));
    expect(requests.at(-1)?.key).toBe("POST /tools/runtime/setup");
    await user.click(button("Confirm clear"));
    expect(await screen.findByText("Starter pack not installed")).toBeVisible();
    await user.click(button("Import offline pack…"));
    await user.type(screen.getByLabelText("Offline pack path"), "/tmp/starter.tar.gz");
    await user.click(button("Import pack"));
    expect(requests.at(-1)?.body).toEqual({ offlineArchive: "/tmp/starter.tar.gz" });
    expect(await screen.findByText("Starter pack ready")).toBeVisible();
    expect(open).not.toHaveBeenCalled();
  });

  it("shows a missing runner and retries an independent failed list", async () => {
    routes.set("GET /tools/runtime", {
      ...empty, runnerPath: null, runnerAvailable: false, containmentMode: "unavailable", containmentOk: false, detail: "Runner missing",
    });
    routes.set("GET /tools/skills", new Response(null, { status: 503 }));
    const user = setup();
    expect(await screen.findByText("Unavailable — Tools disabled")).toBeVisible();
    expect(screen.getByText("Runner unavailable")).toBeVisible();
    expect(screen.getByText("Runner missing")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent("Could not load skills");
    expect(button("Add MCP server")).toBeEnabled();
    routes.set("GET /tools/skills", []);
    await user.click(button("Retry"));
    expect(await screen.findByText("No skills available.")).toBeVisible();
  });

  it("shows an unavailable runner when a binary has a path but failed verification", async () => {
    const detail = "validate: Runner checksum mismatch";
    routes.set("GET /tools/runtime", {
      ...ready, available: false, runnerAvailable: false, containmentMode: "unavailable", containmentOk: false, detail,
    });
    setup();
    expect(await screen.findByText("Runner unavailable")).toBeVisible();
    expect(screen.getByText(detail)).toBeVisible();
    expect(screen.getByText("Unavailable — Tools disabled")).toHaveClass("is-error");
    expect(screen.queryByText("Runner installed — sandbox check failed")).toBeNull();
  });

  it("shows the failed sandbox stage for an installed runner and keeps setup details visible", async () => {
    routes.set("GET /tools/runtime?verify=true", failedCheck);
    const user = setup();
    await user.click(await screen.findByRole("button", { name: "Verify" }));
    expect(await screen.findByText("Runner installed — sandbox check failed")).toBeVisible();
    expect(screen.getByText("Unavailable — Tools disabled")).toHaveClass("is-error");
    expect(screen.getByText(failedCheck.detail)).toBeVisible();
    expect(screen.getByText("/runtime/bin/python")).toBeVisible();
    expect(screen.getByText("Install uv to set up or import Python packages.")).toBeVisible();
    expect(notify).toHaveBeenCalledWith(failedCheck.detail);
  });

  it("attributes a failed Python probe only to the installed starter pack", async () => {
    const detail = "starter: Python package import failed";
    routes.set("GET /tools/runtime", { ...ready, available: false, detail });
    setup();
    const sandbox = within((await screen.findByText("Sandbox ready")).closest<HTMLElement>(".setting-row")!);
    expect(sandbox.getByText(ready.containmentMode)).toHaveClass("is-configured");
    expect(sandbox.queryByText(detail)).toBeNull();
    expect(sandbox.queryByText("Unavailable — Tools disabled")).toBeNull();
    const starter = within(screen.getByText("Starter pack check failed").closest<HTMLElement>(".setting-row")!);
    expect(starter.getByText("Unavailable — Tools disabled")).toHaveClass("is-error");
    expect(starter.getByText(detail)).toBeVisible();
    expect(starter.getByText("numpy, pandas")).toBeVisible();
    expect(starter.getByText("2.0 MB on disk")).toBeVisible();
    expect(screen.queryByText("Starter pack ready")).toBeNull();
  });

  it("confirms sandbox verification and prompts for setup when the starter pack is missing", async () => {
    routes.set("GET /tools/runtime?verify=true", { ...empty, detail: "Set up the Python starter pack to run tools." });
    const user = setup();
    await user.click(await screen.findByRole("button", { name: "Verify" }));
    expect(await screen.findByText("Starter pack not installed")).toBeVisible();
    expect(screen.getByText("Sandbox ready")).toBeVisible();
    expect(notify).toHaveBeenCalledWith("Sandbox verified. Set up the Python starter pack to run tools.");
  });

  it("verifies on demand after a failure and broadcasts the updated runtime", async () => {
    routes.set("GET /tools/runtime", failedCheck);
    const check = deferred<ToolRuntimeStatusOut>();
    routes.set("GET /tools/runtime?verify=true", check.promise);
    const getRuntime = vi.spyOn(toolsApi, "getRuntime");
    const user = setup();
    expect(await screen.findByText("Runner installed — sandbox check failed")).toBeVisible();
    expect(getRuntime).toHaveBeenCalledWith();
    const updated = vi.fn();
    window.addEventListener("gunther:tools-runtime-updated", updated, { once: true });
    await user.click(button("Verify"));
    expect(getRuntime).toHaveBeenLastCalledWith(true);
    expect(requests.at(-1)?.key).toBe("GET /tools/runtime?verify=true");
    expect(button("Verify")).toBeDisabled();
    expect(screen.getByText("Verifying the sandbox…")).toBeVisible();
    expect(updated).not.toHaveBeenCalled();
    check.resolve(ready);
    expect(await screen.findByText("Sandbox ready")).toBeVisible();
    expect(screen.getByText(ready.containmentMode)).toHaveClass("is-configured");
    expect(screen.queryByText(failedCheck.detail)).toBeNull();
    expect(button("Verify")).toBeEnabled();
    expect(updated).toHaveBeenCalledOnce();
    expect(notify).toHaveBeenCalledWith("Sandbox and Python verified.");
  });

  it("locks runtime actions while picking a pack and imports the selected archive", async () => {
    vi.stubGlobal("__TAURI_INTERNALS__", {});
    const archive = deferred<string | null>();
    vi.mocked(open).mockReturnValueOnce(archive.promise);
    routes.set("GET /tools/runtime", { ...empty, diskBytes: 1024 });
    routes.set("POST /tools/runtime/setup", ready);
    const user = setup();
    await user.click(await screen.findByRole("button", { name: "Import offline pack…" }));
    for (const name of ["Set up Python", "Import offline pack…", "Verify", "Clear cache"]) {
      expect(button(name)).toBeDisabled();
    }
    await user.click(button("Verify"));
    expect(requests.some(({ key }) => key === "GET /tools/runtime?verify=true")).toBe(false);
    archive.resolve("/offline.zip");
    expect(await screen.findByText("Starter pack ready")).toBeVisible();
    expect(requests.at(-1)).toMatchObject({ key: "POST /tools/runtime/setup", body: { offlineArchive: "/offline.zip" } });
    expect(button("Verify")).toBeEnabled();
  });

  it("locks folder changes until the native folder picker is dismissed", async () => {
    vi.stubGlobal("__TAURI_INTERNALS__", {});
    const folder = deferred<string | null>();
    vi.mocked(open).mockReturnValueOnce(folder.promise);
    routes.set("GET /tools/folders", [{ id: "f", alias: "Tables", rootPath: "/data", readOnly: true }]);
    const user = setup();
    const authorize = await screen.findByRole("button", { name: "Authorize folder…" });
    await user.click(authorize);
    expect(authorize).toBeDisabled();
    expect(button("Remove Tables")).toBeDisabled();
    folder.resolve(null);
    await waitFor(() => expect(authorize).toBeEnabled());
    expect(button("Remove Tables")).toBeEnabled();
    expect(screen.queryByLabelText("Folder path")).toBeNull();
  });

  it("uses native pickers, honors cancellation and binds folder access to the picked path", async () => {
    vi.stubGlobal("__TAURI_INTERNALS__", {});
    vi.mocked(open).mockResolvedValueOnce(null).mockResolvedValueOnce("/offline.zip").mockResolvedValueOnce("/home/photos");
    routes.set("POST /tools/runtime/setup", ready);
    routes.set("POST /tools/folders", { alias: "photos", rootPath: "/home/photos", id: "a", readOnly: true });
    const user = setup();
    const picker = await screen.findByRole("button", { name: "Import offline pack…" });
    await user.click(picker);
    expect(requests.some(({ key }) => key.startsWith("POST"))).toBe(false);
    await user.click(picker);
    expect(open).toHaveBeenCalledWith(expect.objectContaining({ directory: false, multiple: false }));
    expect(requests.at(-1)?.body).toEqual({ offlineArchive: "/offline.zip" });
    await user.click(button("Authorize folder…"));
    expect(open).toHaveBeenCalledWith(expect.objectContaining({ directory: true, multiple: false }));
    expect(screen.getByLabelText("Folder path")).toHaveAttribute("readonly");
    await user.click(button("Authorize folder"));
    expect(requests.at(-1)?.body).toEqual({ alias: "photos", rootPath: "/home/photos", readOnly: true });
    expect(await screen.findByText("photos")).toBeVisible();
  });

  it("uses explicit folder grants and typed arguments including paths with spaces", async () => {
    routes.set("POST /tools/folders", { alias: "Files", rootPath: "/my files", id: "f", readOnly: false });
    routes.set("POST /tools/commands", { id: "c", name: "Report", executablePath: "/my tools/report", executableSha256: "abcd" });
    const user = setup();
    await user.click(await screen.findByRole("button", { name: "Authorize folder…" }));
    await user.type(screen.getByLabelText("Folder alias"), "Files");
    await user.type(screen.getByLabelText("Folder path"), "/my files");
    await user.click(screen.getByRole("checkbox", { name: /Allow exports/ }));
    await user.click(button("Authorize folder"));
    expect(requests.at(-1)?.body).toEqual({ alias: "Files", rootPath: "/my files", readOnly: false });
    await user.click(button("Register command"));
    await user.type(screen.getByLabelText("Command name"), "Report");
    await user.type(screen.getByLabelText("Executable path"), "/my tools/report");
    await user.click(button("Add argument"));
    await user.type(screen.getByLabelText("Argument 1 value"), "--output");
    await user.click(button("Add argument"));
    await user.selectOptions(screen.getByLabelText("Argument 2 type"), "output_file");
    await user.type(screen.getByLabelText("Argument 2 name"), "result");
    await user.click(button("Save command"));
    expect(requests.at(-1)?.body).toMatchObject({ name: "Report", executablePath: "/my tools/report",
      argvTemplate: [{ type: "literal", value: "--output" }, { type: "output_file", name: "result" }] });
  });

  it("discloses local MCP access and identifies each server's transport", async () => {
    routes.set("GET /tools/mcp", [server, {
      ...server, id: "s2", name: "Web tools", transport: "http", command: [], url: "https://example.org/mcp",
    }]);
    setup();
    const servers = within(screen.getByRole("region", { name: "MCP servers" }));
    expect(servers.getByText(/Local stdio servers run unsandboxed with your user and network access/)).toBeVisible();
    const local = within((await servers.findByText(server.name)).closest<HTMLElement>(".setting-row")!);
    const remote = within(servers.getByText("Web tools").closest<HTMLElement>(".setting-row")!);
    expect(local.getByText("stdio")).toBeVisible();
    expect(local.getByText("Local process · unsandboxed")).toBeVisible();
    expect(remote.getByText("Streamable HTTP")).toBeVisible();
    expect(remote.getByText("HTTPS endpoint")).toBeVisible();
  });

  it("toggles and tests a server, flags schema drift and never renders sensitive output", async () => {
    routes.set("GET /tools/mcp", [server]);
    routes.set("POST /tools/mcp", { ...server, enabled: true });
    routes.set("POST /tools/mcp/s1/test", { ok: false, schemaDrifted: true, detail: "private-reply", tools: [] });
    routes.set("DELETE /tools/mcp/s1", { deleted: true });
    const user = setup();
    await user.click(await screen.findByRole("switch", { name: "Enable Reference tools" }));
    expect(requests.at(-1)?.body).toMatchObject({ id: "s1", enabled: true, envKeys: ["DEMO_KEY"] });
    expect(screen.getByRole("switch")).toBeChecked();
    await user.click(button("Test connection"));
    expect(await screen.findByText("Schema changed")).toBeVisible();
    expect(document.body).not.toHaveTextContent(/private-argument|private-reply/);
    await user.click(button("Remove Reference tools"));
    expect(await screen.findByText("No servers configured")).toBeVisible();
  });

  it("accepts only environment names and sends stdio arguments separately", async () => {
    routes.set("POST /tools/mcp", server);
    const user = setup();
    await user.click(await screen.findByRole("button", { name: "Add MCP server" }));
    await user.type(screen.getByLabelText("Server name"), "Tools");
    await user.type(screen.getByLabelText("Command"), "/my tools/serve");
    await user.type(screen.getByLabelText("Arguments"), "--folder{Enter}my files");
    const field = screen.getByLabelText("Environment key names");
    await user.type(field, "KEY=raw-secret");
    await user.click(button("Save server"));
    expect(screen.getByRole("alert")).not.toHaveTextContent("raw-secret");
    expect(requests.some(({ key }) => key === "POST /tools/mcp")).toBe(false);
    await user.clear(field);
    await user.type(field, "FOO, BAR");
    await user.click(button("Save server"));
    expect(requests.at(-1)?.body).toMatchObject({
      name: "Tools", transport: "stdio", command: ["/my tools/serve", "--folder", "my files"], envKeys: ["FOO", "BAR"],
    });
  });

  it("adds Streamable HTTP servers by public endpoint and token variable", async () => {
    routes.set("POST /tools/mcp", { ...server, transport: "http" });
    const user = setup();
    await user.click(await screen.findByRole("button", { name: "Add MCP server" }));
    await user.type(screen.getByLabelText("Server name"), "Web tools");
    await user.selectOptions(screen.getByLabelText("Transport"), "http");
    await user.type(screen.getByLabelText("Server URL"), "https://example.org/mcp");
    await user.type(screen.getByLabelText("Bearer token variable"), "MCP_KEY");
    await user.click(button("Save server"));
    expect(requests.at(-1)?.body).toMatchObject({
      url: "https://example.org/mcp", transport: "http", authMode: "bearer", policy: { tokenEnv: "MCP_KEY" },
    });
    expect(within(screen.getByRole("region", { name: "MCP servers" })).getByText("Streamable HTTP")).toBeVisible();
  });
});

describe("authenticated Tools client", () => {
  it("encodes downloads as single segments and keeps both credentials in headers", async () => {
    vi.stubGlobal("__TAURI_INTERNALS__", {});
    // The shared API detects the desktop at module initialization.
    vi.resetModules();
    const { toolsApi: desktopTools } = await import("../toolsApi");
    routes.set("GET /health", { status: "ok", extractionMode: "local" });
    routes.set("GET /tools/runs/a%20b/files/c%23d%3F.csv", new Response("data"));
    const file = await desktopTools.downloadDeliverable("a b", "c#d?.csv");
    expect(await file.text()).toBe("data");
    const request = requests.at(-1)!;
    expect(request.url).toBe("http://127.0.0.1:29001/api/tools/runs/a%20b/files/c%23d%3F.csv");
    expect(request.headers.get("X-Gunther-Token")).toBe("sidecar-only");
    expect(request.headers.get("X-Gunther-Workspace-Id")).toBe("workspace");
    await expect(toolsApi.downloadDeliverable("run", "..")).rejects.toThrow();
    await expect(toolsApi.downloadDeliverable("run", "unsafe/file")).rejects.toThrow();
  });

  it("binds approvals, receipts, reruns, refreshes and undo to the workspace", async () => {
    routes.set("GET /tools/approvals?session_id=q%23x", []);
    routes.set("POST /tools/approvals/a/decision", { id: "a" });
    routes.set("POST /tools/batches/b/undo", { undoneSources: 1, undonePlacements: 0 });
    routes.set("GET /tools/runs/r", { id: "r" });
    routes.set("POST /tools/runs/r/rerun", { status: "differs" });
    routes.set("POST /sources/source%20id/refresh-derived", { id: "source id" });
    expect(await toolsApi.listApprovals("q#x")).toEqual([]);
    expect((await toolsApi.decideApproval("a", "approve", "digest")).resolvedAt).toBeNull();
    expect(requests.at(-1)?.body).toEqual({ decision: "approve", expectedDigest: "digest" });
    expect((await toolsApi.undoBatch("b")).undoneSources).toBe(1);
    expect((await toolsApi.getRun("r")).id).toBe("r");
    expect((await toolsApi.rerunRun("r")).status).toBe("differs");
    await toolsApi.refreshDerivedSource("source id");
    for (const request of requests.filter(({ key }) => !key.endsWith("/workspace/bootstrap"))) {
      expect(request.headers.get("X-Gunther-Workspace-Id")).toBe("workspace");
      expect(request.url).not.toContain("token=");
    }
  });

  it("resumes an approval with the shared SSE decoder and preserves terminal error types", async () => {
    const path = "POST /sessions/s/approvals/a/resume";
    const onEvent = vi.fn();
    const { signal } = new AbortController();
    const resume = () => toolsApi.resumeApprovalStream("s", "a", onEvent, signal, "pinned");
    routes.set(path, new Response('event: text\ndata: {"type":"text","text":"abc"}\n\nevent: done\ndata: {"id":"turn"}\n\n'));
    await expect(resume()).resolves.toEqual({ id: "turn" });
    expect(onEvent).toHaveBeenCalledWith({ type: "text", text: "abc" });
    expect(requests.at(-1)?.headers.get("X-Gunther-Workspace-Id")).toBe("pinned");
    expect(requests.at(-1)?.signal).toBe(signal);
    routes.set(path, new Response(null, { status: 204 }));
    await expect(resume()).resolves.toBeNull();
    routes.set(path, new Response('event: stopped\ndata: {}\n\n'));
    await expect(resume()).rejects.toBeInstanceOf(AnswerStoppedError);
    routes.set(path, new Response('event: error\ndata: {"detail":"Interrupted","questionId":"q"}\n\n'));
    await expect(resume()).rejects.toBeInstanceOf(AnswerStreamError);
    expect(requests).toHaveLength(4);
  });
});
