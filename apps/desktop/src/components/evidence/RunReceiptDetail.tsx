import type { ConversationCitation, ReproduceResultOut, ToolRunOut } from "@gunther/contracts";
import { Download, RotateCcw } from "lucide-react";
import { useEffect, useState } from "react";
import { formatBytes } from "../../items/sourceContent";
import { EvidenceDisclosure } from "../../pages/EvidencePrimitives";
import { saveBlob } from "../../saveBlob";
import { toolsApi } from "../../toolsApi";
import { runCitationLabel } from "./citationKind";

interface ReceiptProps {
  citation: ConversationCitation;
  onNotify?: ((message: string) => void) | undefined;
}

// Nested manifests are JSON from the producer, while the envelope uses API field names.
function text(record: Record<string, unknown>, ...fields: string[]) {
  for (const field of fields) {
    const value = record[field];
    if (typeof value === "string" && value.trim()) return value;
  }
  return "";
}

function warningText(value: unknown) {
  if (typeof value === "string") return value;
  if (!value || typeof value !== "object") return "";
  return text(value as Record<string, unknown>, "message", "detail", "warning", "reason") || JSON.stringify(value);
}

function receiptLabel(citation: ConversationCitation, run?: ToolRunOut, result?: ReproduceResultOut) {
  const label = result?.status ?? citation.epistemicLabel?.toLowerCase();
  if (label === "matches_output" || label === "matches output") return "Matches output";
  if (label === "reproduced") return "Reproduced";
  if (label === "differs") return "Differs";
  if (!run) return runCitationLabel(citation);
  return run.originKind === "python" ? "Computed" : `From ${run.toolName}`;
}

function verdict(result: ReproduceResultOut) {
  if (result.status === "reproduced") return "Reproduced — outputs match pinned inputs";
  const names = result.diffs.map((diff) => text(diff, "name", "field", "summary", "message")).filter(Boolean);
  return `Differs — ${names.length ? names.join(", ") : "the outputs changed"}`;
}

function Transcript({ children }: { children: string }) {
  return <pre style={{ margin: 0, whiteSpace: "pre-wrap", overflowWrap: "anywhere", fontFamily: "var(--gx-font-mono)", lineHeight: 1.5 }}>{children}</pre>;
}

function OutputFile({ file, runId, onNotify }: {
  file: ToolRunOut["outputManifest"][number];
  runId: string;
  onNotify: ReceiptProps["onNotify"];
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const name = text(file, "name");
  const digest = text(file, "sha256");
  const owner = text(file, "runId", "run_id");
  const size = file.sizeBytes ?? file.size_bytes;
  const download = async () => {
    setBusy(true);
    setError(false);
    try {
      await saveBlob(await toolsApi.downloadDeliverable(runId, name), name);
    } catch {
      setError(true);
      onNotify?.(`Could not download ${name}.`);
    } finally {
      setBusy(false);
    }
  };
  return <div className="evidence-card">
    <strong>{name || "Unnamed output"}</strong>
    {typeof size === "number" && <span className="evidence-meta">{formatBytes(size)}</span>}
    {digest && <span className="evidence-meta">SHA-256 <code>{digest}</code></span>}
    {name && (!owner || owner === runId) && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm"
      style={{ justifySelf: "start" }} aria-label={`Download ${name}`} disabled={busy} onClick={() => void download()}>
      <Download size={13} aria-hidden />{busy ? "Downloading…" : "Download"}
    </button>}
    {error && <span role="alert">Download failed. Try again.</span>}
  </div>;
}

function Receipt({ run, citation, onNotify }: ReceiptProps & { run: ToolRunOut }) {
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState<ReproduceResultOut>();
  const [error, setError] = useState("");
  const python = run.originKind === "python";
  const canReplay = python && run.toolName === "run_python" && run.status === "completed"
    && Boolean(run.codeText?.trim()) && run.receipt.write !== true;
  const reads = run.receipt.inputs_read ?? run.receipt.inputsRead;
  const ungrounded = run.receipt.ungrounded_script === true || run.receipt.ungroundedScript === true
    || (python && run.inputManifest.length > 0 && Array.isArray(reads) && reads.length === 0);
  const warnings = run.receipt.extraction_warnings ?? run.receipt.extractionWarnings;
  const elapsed = run.wallMs < 1000 ? `${run.wallMs} ms` : `${run.wallMs / 1000} s`;
  const replay = async () => {
    setRunning(true);
    setError("");
    setResult(undefined);
    try {
      setResult(await toolsApi.rerunRun(run.id));
    } catch (failure) {
      const message = failure instanceof Error && failure.message ? failure.message : "This run could not be repeated.";
      setError(message);
      onNotify?.(message);
    } finally {
      setRunning(false);
    }
  };

  return <>
    <div className="gx-evidence-body evidence-overview evidence-bands" role="region" aria-label="Run receipt">
      <section className="evidence-context" aria-label="Run status">
        <div className="evidence-scope-summary">
          <span className="evidence-pill" style={{ maxWidth: "100%", whiteSpace: "normal" }}>{receiptLabel(citation, run, result)}</span>
          <span className="evidence-meta">{run.status} · {elapsed}</span>
        </div>
        {run.status === "uncertain" && <p role="alert">The write may have completed. Check the destination before trying again.</p>}
        {ungrounded && <p className="gx-banner" role="status">No reads of the staged inputs were recorded. Check the script before relying on this result.</p>}
        {Array.isArray(warnings) && warnings.length > 0 && <div className="gx-banner"><span>
          <strong>Extraction warnings</strong>
          {warnings.map((warning, index) => <small key={index}>{warningText(warning)}</small>)}
        </span></div>}
        {citation.quote && citation.quote !== run.stdoutExcerpt && <blockquote className="gx-evidence-quote">{citation.quote}</blockquote>}
      </section>
      <section className="evidence-cited evidence-context" aria-label="Pinned inputs">
        <h3>Pinned inputs</h3>
        {run.inputManifest.length === 0 ? <p>No inputs were staged.</p>
          : <ol style={{ margin: 0, paddingInlineStart: "1.5em" }}>
            {run.inputManifest.map((input, index) => {
              const revision = text(input, "revision_id", "revisionId");
              const hash = text(input, "content_hash", "contentHash", "sha256");
              return <li key={index} style={{ marginBlockEnd: "0.5em" }}>
                <strong>{text(input, "title", "path", "name", "source_id", "sourceId") || `Input ${index + 1}`}</strong>
                {revision && <div className="evidence-meta">Revision <code>{revision}</code></div>}
                {hash && <div className="evidence-meta">SHA-256 <code>{hash}</code></div>}
              </li>;
            })}
          </ol>}
      </section>
      <section className="evidence-cited evidence-context" aria-label="Method and environment">
        <h3>Method &amp; environment</h3>
        <div><strong>{run.toolName}</strong><div className="evidence-meta">Run <code>{run.id}</code></div></div>
        {python && run.lockHash && <span className="evidence-meta">Dependency lock <code>{run.lockHash}</code></span>}
        {run.codeHash && <span className="evidence-meta">Script SHA-256 <code>{run.codeHash}</code></span>}
        {python && run.codeText && <EvidenceDisclosure title="Python script"><Transcript>{run.codeText}</Transcript></EvidenceDisclosure>}
        {!python && <EvidenceDisclosure title="Arguments"><Transcript>{JSON.stringify(run.args, null, 2)}</Transcript></EvidenceDisclosure>}
      </section>
      <section className="evidence-cited evidence-context" aria-label="Outputs">
        <h3>Outputs</h3>
        {run.outputManifest.length ? run.outputManifest.map((file, index) =>
          <OutputFile key={index} runId={run.id} file={file} onNotify={onNotify} />) : <p>No output files.</p>}
        <EvidenceDisclosure title="Execution log">
          <strong>stdout</strong><Transcript>{run.stdoutExcerpt || "No standard output."}</Transcript>
          <strong>stderr</strong><Transcript>{run.stderrExcerpt || "No error output."}</Transcript>
        </EvidenceDisclosure>
      </section>
    </div>
    {canReplay && <footer className="gx-evidence-foot">
      <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={running} onClick={() => void replay()}>
        <RotateCcw size={13} aria-hidden />{running ? "Re-running…" : "Re-run"}
      </button>
      {error ? <span role="alert" className="evidence-meta">{error}</span>
        : <span role="status" className="evidence-meta">{result && verdict(result)}</span>}
    </footer>}
  </>;
}

/** A source's saved origin and a citation both identify the receipt by run ID. */
export function useRunReceipt(runId: string | null | undefined) {
  const [loaded, setLoaded] = useState<{ id: string; run: ToolRunOut | null }>();
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!runId) return;
    let current = true;
    async function load(id: string) {
      try {
        const record = await toolsApi.getRun(id);
        if (current) setLoaded({ id, run: record.id === id ? record : null });
      } catch {
        if (current) setLoaded({ id, run: null });
      }
    }
    void load(runId);
    return () => { current = false; };
  }, [runId, attempt]);
  const retry = () => {
    setLoaded(undefined);
    setAttempt((value) => value + 1);
  };
  return { run: loaded?.id === runId ? loaded?.run : undefined, retry };
}

/** A receipt uses the same detail navigation as a passage, without loading a Library source. */
export function RunReceiptDetail({ citation, onNotify }: ReceiptProps) {
  const { run, retry } = useRunReceipt(citation.runId);
  if (run) return <Receipt run={run} citation={citation} onNotify={onNotify} />;
  return <div className="gx-evidence-body">
    <section aria-label="Run receipt">
      <h3>{receiptLabel(citation)}</h3>
      {(citation.supportText || citation.quote) && <blockquote className="gx-evidence-quote">{citation.supportText || citation.quote}</blockquote>}
      <p className="gx-evidence-note" role="status">{!citation.runId ? "This citation has no saved run ID."
        : run === null ? <>Could not load the run receipt. <button type="button" className="gx-link" onClick={retry}>Retry</button></>
        : "Loading run receipt…"}</p>
    </section>
  </div>;
}
