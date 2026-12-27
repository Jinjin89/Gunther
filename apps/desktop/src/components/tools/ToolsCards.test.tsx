import type { ToolApprovalOut, ToolDeliverableOut } from "@gunther/contracts";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { saveBlob } from "../../saveBlob";
import { ApprovalCard } from "./ApprovalCard";
import { DeliverableCard, DeliverableList } from "./DeliverableCard";

vi.mock("../../saveBlob", () => ({ saveBlob: vi.fn() }));
afterEach(() => { vi.unstubAllGlobals(); });

function file(name: string, preview: ToolDeliverableOut["preview"], mediaType = "text/plain"): ToolDeliverableOut {
  return {
    runId: "run-1", name, mediaType, sizeBytes: 2048, sha256: "a".repeat(64),
    downloadUrl: `/api/tools/runs/run-1/files/${encodeURIComponent(name)}`, preview,
  };
}

function decision(kind: ToolApprovalOut["kind"], payload: ToolApprovalOut["payload"], title = "Review changes"): ToolApprovalOut {
  return {
    id: "approval-1", runId: "run-1", sessionId: "session", knowledgeBaseId: "library",
    kind, title, summary: title, payload, payloadDigest: "d".repeat(64), status: "pending",
    batchId: null, createdAt: "2026-10-05T10:00:00Z", resolvedAt: null,
  };
}

const handlers = () => ({ onApprove: vi.fn(), onReject: vi.fn(), onUndoBatch: vi.fn() });

describe("Deliverable cards", () => {
  it("omits an empty list", () => {
    expect(render(<DeliverableList deliverables={[]} />).container).toBeEmptyDOMElement();
  });

  it("switches worksheets by click and keyboard, limits the rows and keeps formulas literal", async () => {
    const user = userEvent.setup();
    const book = file("Results.xlsx", {
      sheets: ["Summary", "Data"], formula_count: 38,
      worksheets: [
        { name: "Summary", rows: [["Total", "=SUM(Data!A1:A13)"]] },
        { name: "Data", rows: Array.from({ length: 13 }, (_, i) => [`Record ${i + 1}`, i]) },
      ],
    });
    const onDownload = vi.fn();
    const onInspectRun = vi.fn();
    render(<DeliverableList deliverables={[book]} onDownload={onDownload} onInspectRun={onInspectRun} />);
    expect(screen.getByRole("heading", { name: book.name })).toBeVisible();
    expect(screen.getByText("2 KB")).toBeVisible();
    expect(screen.getByText(/38 formulas/)).toHaveTextContent("fx 38 formulas");
    expect(screen.getByText("Formulas are saved; values recalculate when opened in Excel.")).toBeVisible();
    const summary = screen.getByRole("tab", { name: "Summary", selected: true });
    expect(screen.getByText("=SUM(Data!A1:A13)")).toBeVisible();
    await user.click(screen.getByRole("tab", { name: "Data" }));
    expect(screen.getByRole("tabpanel", { name: "Data" })).toHaveTextContent("Record 12");
    expect(screen.getAllByRole("row")).toHaveLength(12);
    expect(screen.queryByText("Record 13")).toBeNull();
    await user.keyboard("{ArrowLeft}");
    expect(summary).toHaveFocus();
    expect(summary).toHaveAttribute("aria-selected", "true");
    await user.click(screen.getByRole("button", { name: "Download" }));
    expect(onDownload).toHaveBeenCalledExactlyOnceWith(book);
    expect(saveBlob).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Inspect run" }));
    expect(onInspectRun).toHaveBeenCalledExactlyOnceWith(book.runId);
  });

  it.each(["csv", "tsv"])("distinguishes the total row count from the %s preview width", (extension) => {
    const table = file(`records.${extension}`, { row_count: 90, rows: [["Name", "Rank"], ["<b>abc</b>", 0]] });
    render(<DeliverableCard deliverable={table} />);
    expect(screen.getByText("90 rows · 2 columns in preview")).toBeVisible();
    expect(screen.getByRole("columnheader", { name: "Name" })).toHaveAttribute("scope", "col");
    expect(screen.getByRole("columnheader", { name: "Rank" }).closest("thead")).not.toBeNull();
    expect(screen.getByRole("cell", { name: "<b>abc</b>" })).toBeVisible();
    expect(screen.getByRole("cell", { name: "0" })).toBeVisible();
  });

  it("loads a PNG onto paper with a local blob URL and revokes it on unmount", async () => {
    const image = file("Plot.png", { width: 240, height: 80 }, "image/png");
    const blob = new Blob(["pixels"], { type: image.mediaType });
    const load = vi.fn().mockResolvedValue(blob);
    const create = vi.fn(() => "blob:preview");
    const revoke = vi.fn();
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL = create;
      static revokeObjectURL = revoke;
    });
    const { unmount } = render(<DeliverableCard deliverable={image} loadBlob={load} />);
    const preview = await screen.findByRole("img", { name: image.name });
    expect(load).toHaveBeenCalledExactlyOnceWith(image.runId, image.name);
    expect(create).toHaveBeenCalledWith(blob);
    expect(preview).toHaveClass("gx-tool-paper");
    expect(preview).toHaveAttribute("src", "blob:preview");
    unmount();
    expect(revoke).toHaveBeenCalledExactlyOnceWith("blob:preview");
  });

  it("downloads the workspace file by run and name, ignoring a supplied URL", async () => {
    const fetch = vi.fn<typeof window.fetch>()
      .mockResolvedValueOnce(Response.json({ workspaceId: "workspace" }))
      .mockResolvedValueOnce(new Response("data"));
    vi.stubGlobal("fetch", fetch);
    const entry = { ...file("a b.json", null), downloadUrl: "https://untrusted.example/fake" };
    render(<DeliverableCard deliverable={entry} />);
    await userEvent.click(screen.getByRole("button", { name: "Download" }));
    await waitFor(() => expect(saveBlob).toHaveBeenCalledWith(expect.objectContaining({ size: 4 }), entry.name));
    const [path, init] = fetch.mock.calls[1]!;
    expect(path).toMatch(/\/api\/tools\/runs\/run-1\/files\/a%20b\.json$/);
    expect(new Headers(init?.headers).get("X-Gunther-Workspace-Id")).toBe("workspace");
  });

  it("leaves download available after a failed image request and reports a failed download", async () => {
    const load = vi.fn().mockRejectedValue(new Error("unavailable"));
    const onNotify = vi.fn();
    render(<DeliverableCard deliverable={file("plot.png", null)} loadBlob={load} onNotify={onNotify} />);
    expect(await screen.findByText("Image preview unavailable.")).toBeVisible();
    const button = screen.getByRole("button", { name: "Download" });
    await userEvent.click(button);
    await waitFor(() => expect(onNotify).toHaveBeenCalledWith(expect.stringContaining("plot.png")));
    expect(button).toBeEnabled();
    expect(saveBlob).not.toHaveBeenCalled();
  });

  it("folds Python after 20 lines and copies the complete preview while folded", async () => {
    const user = userEvent.setup();
    const text = Array.from({ length: 21 }, (_, i) => `print(${i + 1})`).join("\n");
    render(<DeliverableCard deliverable={file("analysis.py", { text })} />);
    const code = screen.getByRole("code");
    expect(code.textContent?.split("\n")).toHaveLength(20);
    expect(code).not.toHaveTextContent("print(21)");
    await user.click(screen.getByRole("button", { name: "Copy" }));
    expect(await navigator.clipboard.readText()).toBe(text);
    await user.click(screen.getByRole("button", { name: "Show all" }));
    expect(code.textContent).toBe(text);
    await user.click(screen.getByRole("button", { name: "Show less" }));
    expect(code).not.toHaveTextContent("print(21)");
  });

  it("discloses an MCP receipt without offering a file download", async () => {
    const entry = { ...file("request", {
      server: "Notes", tool: "list", summary: "Found two notes.", receipt: { count: 2 },
    }), kind: "mcp_receipt" };
    const onInspectRun = vi.fn();
    render(<DeliverableCard deliverable={entry} onInspectRun={onInspectRun} />);
    expect(screen.getByText("Notes · list")).toBeVisible();
    expect(screen.getByText("Found two notes.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Download" })).toBeNull();
    const json = screen.getByText(/"count"/);
    expect(json).not.toBeVisible();
    await userEvent.click(screen.getByText("JSON receipt"));
    expect(json).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Inspect run" }));
    expect(onInspectRun).toHaveBeenCalledWith(entry.runId);
  });
});

describe("Inline approvals", () => {
  it("reviews the requested package, exact resolved versions, wheel count, size and index", async () => {
    const actions = handlers();
    const approval = decision("packages", {
      packages: ["metrics>=1"], index_url: "https://packages.example/simple",
      plan: { resolved_versions: { metrics: "1.2", stats: "2.0" }, wheel_hashes: { a: "a", b: "b" }, estimated_bytes: 3072 },
    });
    render(<ApprovalCard approval={approval} {...actions} />);
    const card = within(screen.getByRole("region", { name: approval.title }));
    expect(card.getByText("metrics>=1")).toBeVisible();
    expect(card.getByText("metrics==1.2")).toBeVisible();
    expect(card.getByText("stats==2.0")).toBeVisible();
    expect(card.getByText("2 wheels · 3 KB")).toBeVisible();
    expect(card.getByText("https://packages.example/simple")).toBeVisible();
    expect(card.getByRole("button", { name: "Discard" })).toBeEnabled();
    await userEvent.click(card.getByRole("button", { name: "Install & run" }));
    expect(actions.onApprove).toHaveBeenCalledExactlyOnceWith(approval);
  });

  it("distinguishes lookup from the later lock decision and disables both actions while busy", () => {
    render(<ApprovalCard approval={decision("packages_lookup", { packages: ["metrics"] })} {...handlers()} busy />);
    expect(screen.getByText("metrics")).toBeVisible();
    expect(screen.getByText(/review the resolved versions/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Look up packages" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Install & run" })).toBeNull();
    for (const button of screen.getAllByRole("button")) expect(button).toBeDisabled();
  });

  it.each(["approved", "consumed"] as const)("applies a mixed save and offers Undo for the %s batch", async (status) => {
    const actions = handlers();
    const approval = { ...decision("save_library", { files: [
      { name: "plot.png", title: "Trend", run_id: "first" },
      { name: "web", title: "Method", url: "https://example.org", run_id: "second" },
    ] }), batchId: "save-batch" };
    const { rerender } = render(<ApprovalCard approval={approval} {...actions} />);
    expect(screen.getByText("Derived").closest("li")).toHaveTextContent("plot.png");
    expect(screen.getByText("Library source").closest("li")).toHaveTextContent("https://example.org");
    expect(screen.getByText(/Paired devices/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(actions.onApprove).toHaveBeenCalledExactlyOnceWith(approval);
    rerender(<ApprovalCard approval={{ ...approval, status }} {...actions} />);
    expect(screen.getByRole("status")).toHaveTextContent("Saved to library");
    expect(screen.queryByRole("button", { name: "Apply" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(actions.onUndoBatch).toHaveBeenCalledExactlyOnceWith("save-batch");
  });

  it.each([{ undone: true }, { payload: { undone: true } }])("honors persisted Undo even when a batch ID is retained", (flags) => {
    const approval = { ...decision("save_library", {}), status: "consumed" as const, batchId: "batch", ...flags };
    render(<ApprovalCard approval={approval} {...handlers()} />);
    expect(screen.getByRole("status")).toHaveTextContent("Undone");
    expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
  });

  it.each(["expired", "rejected"] as const)("offers no action for a %s proposal with a batch ID", (status) => {
    render(<ApprovalCard approval={{ ...decision("save_library", {}), status, batchId: "batch" }} {...handlers()} />);
    expect(screen.getByRole("status")).toHaveTextContent(new RegExp(status, "i"));
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("shows the full MCP payload as inert text and distinguishes writes from reads", async () => {
    const actions = handlers();
    const args = { title: "<script>example</script>", tags: ["one", "two"], options: { publish: false } };
    const payload = { server: "Notes", name: "update", arguments: args, write: true };
    const approval = decision("mcp_call", payload);
    const { rerender } = render(<ApprovalCard approval={approval} {...actions} />);
    expect(screen.getByText("Notes")).toBeVisible();
    expect(screen.getByText("update")).toBeVisible();
    expect(screen.getByLabelText("Request arguments").textContent).toBe(JSON.stringify(args, null, 2));
    expect(screen.getByText("External · Cannot be undone by Gunther")).toBeVisible();
    expect(screen.getByRole("button", { name: "Send & continue" })).toBeEnabled();
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(actions.onReject).toHaveBeenCalledExactlyOnceWith(approval);
    rerender(<ApprovalCard approval={decision("mcp_call", { ...payload, write: false })} {...actions} />);
    expect(screen.queryByText(/Cannot be undone/)).toBeNull();
  });

  it("shows the final export path, no-clobber filename and digest prefix", () => {
    const approval = decision("export_folder", { root: "/reports", files: [
      { name: "plot.png", filename: "plot-2.png", sha256: "a".repeat(64) },
    ] });
    render(<ApprovalCard approval={approval} {...handlers()} />);
    expect(screen.getByText("/reports")).toBeVisible();
    expect(screen.getByText("plot-2.png")).toBeVisible();
    expect(screen.getByText("SHA-256 aaaaaaaaaaaa")).toBeVisible();
    expect(screen.getByText("No-clobber export · Cannot be undone by Gunther")).toBeVisible();
    expect(screen.getByRole("button", { name: "Export" })).toBeEnabled();
  });

  it("identifies an escalated URL and allows skipping it", async () => {
    const actions = handlers();
    const approval = decision("web_url", { url: "https://example.org/?a=1&b=two" });
    render(<ApprovalCard approval={approval} {...actions} />);
    expect(screen.getByText("https://example.org/?a=1&b=two")).toBeVisible();
    expect(screen.getByText(/links you provided/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Fetch & continue" })).toBeEnabled();
    await userEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(actions.onReject).toHaveBeenCalledExactlyOnceWith(approval);
  });

  it("preserves argument boundaries for a registered command", () => {
    const argv = ["--input", "a b", "", "--mode=fast"];
    const approval = decision("command", { executable: "/bin/report", argv }, "Run Report?");
    render(<ApprovalCard approval={approval} {...handlers()} />);
    expect(screen.getByRole("heading", { name: "Run Report?" })).toBeVisible();
    expect(screen.getByText("/bin/report")).toBeVisible();
    expect(screen.getByLabelText("Command arguments").textContent).toBe(JSON.stringify(argv, null, 2));
    expect(screen.getByRole("button", { name: "Run command" })).toBeEnabled();
  });

  it("shows planned section and source names, Inbox trash and the applied batch’s Undo", async () => {
    const actions = handlers();
    const approval = { ...decision("organize", {
      libraryTitle: "Field notes",
      plan: { sections: [{ id: "s1", title: "Charts", parent_id: "parent", sectionTitle: "Results" }],
        filings: [{ source_id: "a", section_id: "s1" }],
        triage: [{ source_id: "b", action: "trash" }] },
      before: { a: { title: "Plot" }, b: { title: "Old" } },
    }), batchId: "organize-batch" };
    const { rerender } = render(<ApprovalCard approval={approval} {...actions} />);
    expect(screen.getByText(/Create section/)).toHaveTextContent("Charts");
    expect(screen.getByText(/Create section/)).toHaveTextContent("Field notes → Results");
    expect(screen.getByText("Plot").closest("li")).toHaveTextContent("Field notes → Charts");
    expect(screen.getByText("Old").closest("li")).toHaveTextContent("Trash");
    expect(screen.getByRole("button", { name: "Apply changes" })).toBeEnabled();
    rerender(<ApprovalCard approval={{ ...approval, status: "consumed" }} {...actions} />);
    await userEvent.click(screen.getByRole("button", { name: "Undo" }));
    expect(actions.onUndoBatch).toHaveBeenCalledExactlyOnceWith("organize-batch");
  });
});
