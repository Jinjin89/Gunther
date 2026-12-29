import type { ToolDeliverableOut } from "@gunther/contracts";
import { ArrowUpRight, Copy, Download, FileCode2, FileImage, FileSpreadsheet, FileText, Plug } from "lucide-react";
import { useEffect, useId, useState } from "react";
import { formatBytes } from "../../items/sourceContent";
import { saveBlob } from "../../saveBlob";
import "./tools.css";

interface Actions {
  onInspectRun?: (runId: string) => void;
  onDownload?: (deliverable: ToolDeliverableOut) => void;
  onNotify?: (message: string) => void;
}

interface CardProps extends Actions {
  deliverable: ToolDeliverableOut;
  loadBlob?: typeof loadFile;
}

// Resolve files by run and name through the authenticated client. Never follow
// a URL from the model, the file preview or a stored conversation.
async function loadFile(runId: string, name: string) {
  const { toolsApi } = await import("../../toolsApi");
  return toolsApi.downloadDeliverable(runId, name);
}

type Preview = NonNullable<ToolDeliverableOut["preview"]>;
const rowsOf = (value: unknown): unknown[][] => Array.isArray(value) ? value.filter(Array.isArray) : [];

function TablePreview({ rows, name }: { rows: unknown[][]; name: string }) {
  if (!rows.length) return <p className="gx-tool-note">No rows to preview.</p>;
  return <div className="gx-data">
    <div className="gx-data-scroll" tabIndex={0} role="region" aria-label={`Preview of ${name}`}>
      <table aria-label={name}>
        <thead><tr>{rows[0]!.map((value, column) =>
          <th key={column} scope="col">{String(value ?? "")}</th>)}</tr></thead>
        <tbody>{rows.slice(1, 12).map((row, index) => <tr key={index}>
          {row.map((value, column) => {
            const cell = String(value ?? "");
            return <td key={column} className={cell.trim() && Number.isFinite(Number(cell)) ? "is-number" : undefined}>{cell}</td>;
          })}
        </tr>)}</tbody>
      </table>
    </div>
  </div>;
}

function DelimitedPreview({ preview, name }: { preview: Preview; name: string }) {
  const rows = rowsOf(preview.rows);
  const total = preview.row_count ?? preview.rowCount;
  const width = preview.column_count ?? preview.columnCount;
  const count = typeof total === "number" ? total : rows.length;
  const columns = typeof width === "number" ? width : Math.max(0, ...rows.map((row) => row.length));
  return <>
    <span className="gx-tool-badge">
      {count.toLocaleString()} {count === 1 ? "row" : "rows"} · {columns} {columns === 1 ? "column" : "columns"}
      {typeof width !== "number" && " in preview"}
    </span>
    <TablePreview name={name} rows={rows} />
  </>;
}

function Workbook({ preview }: { preview: Preview }) {
  const [selected, setSelected] = useState(0);
  const id = useId();
  const sheets = preview.worksheets ?? preview.sheets;
  const tabs = Array.isArray(sheets) ? sheets.filter((sheet): sheet is { name: string; rows: unknown } =>
    typeof sheet?.name === "string" && Array.isArray(sheet.rows)) : [];
  const active = tabs[selected] ? selected : 0;
  const sheet = tabs[active];
  const formulas = preview.formula_count ?? preview.formulaCount;
  return <>
    <div className="gx-tool-row">
      {sheet && <div className="gx-tabs" role="tablist" aria-label="Worksheets" onKeyDown={(event) => {
        let next: number;
        switch (event.key) {
          case "ArrowLeft": next = (active + tabs.length - 1) % tabs.length; break;
          case "ArrowRight": next = (active + 1) % tabs.length; break;
          case "Home": next = 0; break;
          case "End": next = tabs.length - 1; break;
          default: return;
        }
        event.preventDefault();
        setSelected(next);
        event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]')[next]?.focus();
      }}>
        {tabs.map(({ name }, index) => <button key={name} type="button" role="tab" id={`${id}-${index}`}
          aria-controls={id} aria-selected={active === index} tabIndex={active === index ? 0 : -1}
          className={active === index ? "is-active" : ""} onClick={() => setSelected(index)}>{name}</button>)}
      </div>}
      {typeof formulas === "number" && <span className="gx-tool-badge">
        <i>fx</i> {formulas} {formulas === 1 ? "formula" : "formulas"}
      </span>}
    </div>
    {sheet && <div role="tabpanel" id={id} aria-labelledby={`${id}-${active}`}>
      <TablePreview key={sheet.name} name={sheet.name} rows={rowsOf(sheet.rows)} />
    </div>}
    {typeof formulas === "number" && formulas > 0 &&
      <p className="gx-tool-note">Formulas are saved; values recalculate when opened in Excel.</p>}
    {Array.isArray(preview.sheets) && preview.sheets.length > tabs.length &&
      <p className="gx-tool-note">Download to see all {preview.sheets.length} sheets.</p>}
  </>;
}

function ImagePreview({ deliverable: { runId, name }, loadBlob }: Required<Pick<CardProps, "deliverable" | "loadBlob">>) {
  const [src, setSrc] = useState<string | null>();
  useEffect(() => {
    let active = true;
    let url: string | undefined;
    void loadBlob(runId, name).then((blob) => {
      if (!active) return;
      url = URL.createObjectURL(blob);
      setSrc(url);
    }).catch(() => { if (active) setSrc(null); });
    return () => {
      active = false;
      if (url) URL.revokeObjectURL(url);
    };
  }, [runId, name, loadBlob]);
  if (!src) return <p className="gx-tool-note" role="status">{src === null ? "Image preview unavailable." : "Loading image…"}</p>;
  return <img className="gx-tool-paper" src={src} alt={name} onError={() => setSrc(null)} />;
}

function TextPreview({ text, notify }: { text: string; notify: (message: string) => void }) {
  const [expanded, setExpanded] = useState(false);
  const id = useId();
  const lines = text.split(/\r\n?|\n/);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      notify("Preview copied.");
    } catch {
      notify("Couldn’t copy the preview. Select the text to copy it manually.");
    }
  };
  return <>
    <pre className="gx-tool-code" id={id} tabIndex={0}><code>{expanded ? text : lines.slice(0, 20).join("\n")}</code></pre>
    <div className="gx-tool-row">
      {lines.length > 20 && <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" aria-controls={id}
        aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>{expanded ? "Show less" : "Show all"}</button>}
      <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={copy}>
        <Copy size={13} aria-hidden="true" />Copy
      </button>
    </div>
  </>;
}

function Receipt({ deliverable }: { deliverable: ToolDeliverableOut }) {
  const data: Preview = { ...deliverable, ...deliverable.preview };
  const server = data.server ?? data.serverName ?? data.server_name;
  const tool = data.tool ?? data.toolName ?? data.tool_name;
  return <>
    <span className="gx-tool-badge">{[server, tool].filter(Boolean).join(" · ") || "MCP"}</span>
    {typeof data.summary === "string" && <p>{data.summary}</p>}
    <details>
      <summary>JSON receipt</summary>
      <pre className="gx-tool-code" tabIndex={0}>{JSON.stringify(data.receipt ?? deliverable.preview, null, 2)}</pre>
    </details>
  </>;
}

export function DeliverableCard({ deliverable, onInspectRun, onDownload, onNotify, loadBlob = loadFile }: CardProps) {
  const [downloading, setDownloading] = useState(false);
  const [message, setMessage] = useState("");
  const heading = useId();
  const { runId, name, sizeBytes, preview } = deliverable;
  const receipt = preview?.kind === "mcp_receipt" || ("kind" in deliverable && deliverable.kind === "mcp_receipt");
  const extension = receipt ? null : name.split(".").at(-1)?.toLowerCase();
  const image = extension === "png";
  const workbook = extension === "xlsx";
  const table = extension === "csv" || extension === "tsv";
  const Icon = receipt ? Plug : image ? FileImage : workbook || table ? FileSpreadsheet
    : extension === "py" || extension === "json" ? FileCode2 : FileText;
  const notify = onNotify ?? setMessage;
  const download = async () => {
    setMessage("");
    setDownloading(true);
    try {
      if (onDownload) await onDownload(deliverable);
      else await saveBlob(await loadBlob(runId, name), name);
    } catch {
      notify(`Couldn’t download ${name}. Try again.`);
    } finally {
      setDownloading(false);
    }
  };
  return <article className="gx-tool-card" aria-labelledby={heading} onClick={(event) => event.stopPropagation()}>
    <div className="gx-tool-row">
      <Icon size={17} aria-hidden="true" />
      <h3 id={heading}>{receipt ? "MCP receipt" : name}</h3>
      {!receipt && <span className="gx-tool-note">{formatBytes(sizeBytes)}</span>}
    </div>
    {receipt ? <Receipt deliverable={deliverable} />
      : image ? <ImagePreview key={deliverable.sha256} deliverable={deliverable} loadBlob={loadBlob} />
      : workbook && preview ? <Workbook preview={preview} />
      : table && preview ? <DelimitedPreview preview={preview} name={name} />
      : typeof preview?.text === "string" && <TextPreview text={preview.text} notify={notify} />}
    {(!receipt || onInspectRun) && <div className="gx-tool-row">
      {!receipt && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={downloading} onClick={download}>
        <Download size={13} aria-hidden="true" />{downloading ? "Downloading…" : "Download"}
      </button>}
      {onInspectRun && <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm" onClick={() => onInspectRun(runId)}>
        Inspect run<ArrowUpRight size={13} aria-hidden="true" />
      </button>}
    </div>}
    {message && <p className="gx-tool-note" role="status">{message}</p>}
  </article>;
}

export function DeliverableList({ deliverables, ...actions }: Actions & { deliverables: ToolDeliverableOut[] }) {
  if (!deliverables.length) return null;
  return <div className="gx-tool-list">
    {deliverables.map((file) =>
      <DeliverableCard key={`${file.runId}:${file.name}`} deliverable={file} {...actions} />)}
  </div>;
}
