import type { ToolApprovalOut } from "@gunther/contracts";
import { Check, FolderPlus, Undo2 } from "lucide-react";
import { useId, useState } from "react";
import { formatBytes } from "../../items/sourceContent";
import type { SavedApproval } from "../../pages/useAnswerRun";
import "./tools.css";

interface ApprovalCardProps {
  approval: SavedApproval;
  busy?: boolean;
  onApprove: (approval: ToolApprovalOut, approvedQueries?: string[]) => void;
  onApproveAndAuto?: ((approval: ToolApprovalOut, approvedQueries?: string[]) => void) | undefined;
  onReject: (approval: ToolApprovalOut) => void;
  onUndoBatch?: (batchId: string) => void;
}

function canSwitchToAuto(approval: ToolApprovalOut): boolean {
  return approval.kind === "web_search"
    || approval.kind === "web_url"
    || approval.kind === "packages_lookup"
    || (approval.kind === "mcp_call" && approval.payload.write !== true);
}

const actions: Record<ToolApprovalOut["kind"], [string, string]> = {
  packages_lookup: ["Look up packages", "Discard"],
  packages: ["Install & run", "Discard"],
  save_library: ["Apply", "Discard"],
  export_folder: ["Export", "Discard"],
  web_url: ["Fetch & continue", "Skip"],
  web_search: ["Search & continue", "Skip"],
  command: ["Run command", "Cancel"],
  mcp_call: ["Send & continue", "Cancel"],
  organize: ["Apply changes", "Discard"],
};

// The reviewed payload is a JSON dictionary, including the original keys covered by the digest.
type Payload = ToolApprovalOut["payload"];
const isRecord = (value: unknown): value is Payload =>
  value !== null && typeof value === "object" && !Array.isArray(value);
const items = (value: unknown): Payload[] => Array.isArray(value) ? value.filter(isRecord) : [];
const text = (value: unknown) => typeof value === "string" ? value : "";

// Match the server's splitlines boundaries, including separators a text input can retain.
const singleLine = (value: string) => value.replace(/[\r\n\v\f\u001c-\u001e\u0085\u2028\u2029]+/g, " ");

const queryIdentity = (value: string) => value.trim().replace(/\s+/g, " ").toLowerCase().toUpperCase();

function SearchReview({ approval, busy, onApprove, onApproveAndAuto, onReject }: ApprovalCardProps) {
  const { payload } = approval;
  const [queries, setQueries] = useState(() => {
    const proposed = Array.isArray(payload.queries) ? payload.queries : [];
    return proposed.filter((value): value is string => typeof value === "string")
      .map((value) => ({ value: singleLine(value), checked: true }));
  });
  const hint = useId();
  const selected = queries.filter((query) => query.checked).map((query) => query.value.trim());
  const earlier = new Set(Array.isArray(payload.alreadySearched)
    ? payload.alreadySearched.filter((value): value is string => typeof value === "string").map(queryIdentity)
    : []);
  const repeated = queries.findIndex(({ value, checked }) => checked && earlier.has(queryIdentity(value)));
  const normalized = selected.map(queryIdentity);
  const duplicates = new Set(normalized.filter((query, index) => normalized.indexOf(query) !== index));
  const problem = !selected.length ? "Select at least one query to search."
    : selected.includes("") ? "Enter a search query or uncheck the empty row."
    : repeated >= 0 ? `Query ${repeated + 1} was already searched this turn. Edit or uncheck it.`
    : duplicates.size ? "Duplicate queries. Edit or uncheck one of the matching rows."
    : null;
  const [approve, reject] = actions.web_search;
  const options = isRecord(payload.options) ? { ...payload, ...payload.options } : payload;
  const provider = text(payload.provider) || text(payload.destination);
  // Limit the disclosure to public search settings. The provider config may contain credentials.
  const details = [
    ["Topic", options.topic], ["Domains", options.domains ?? options.include_domains ?? options.includeDomains],
    ["Exclude", options.exclude_domains ?? options.excludeDomains], ["Language", options.language],
    ["Region", options.region], ["Days", options.days], ["Results", options.max_results ?? options.maxResults],
    ["Depth", options.depth ?? options.search_depth ?? options.searchDepth],
  ] as const;
  const update = (index: number, patch: Partial<{ checked: boolean; value: string }>) => {
    setQueries((rows) => rows.map((row, at) => at === index ? { ...row, ...patch } : row));
  };

  return <form className="gx-tool-search" onSubmit={(event) => {
    event.preventDefault();
    if (!busy && !problem) onApprove(approval, selected);
  }}>
    <div className="gx-tool-row">
      <span className="gx-tool-badge">{provider && <><bdi>{provider}</bdi> · </>}Public web search</span>
      {details.map(([label, option]) => {
        const value = Array.isArray(option) ? option.map(text).filter(Boolean).join(", ")
          : typeof option === "number" ? String(option) : text(option);
        return value && <span className="gx-tool-note" key={label}>{label} · <bdi>{value}</bdi></span>;
      })}
    </div>
    <p id={hint} className={problem ? "gx-tool-note gx-tool-warning" : "gx-tool-note"} aria-live="polite">
      {problem ?? "Edit or uncheck queries before sending them to the search provider."}
    </p>
    <div role="group" aria-label="Search queries" className="gx-tool-queries">
      {queries.map(({ value, checked }, index) => <div className="gx-tool-query" key={index}>
        <label>
          <input type="checkbox" aria-label={`Include query ${index + 1}`} checked={checked} disabled={busy}
            onChange={(event) => update(index, { checked: event.target.checked })} />
        </label>
        <input type="text" dir="auto" aria-label={`Query ${index + 1}`} value={value} disabled={busy}
          autoComplete="off" spellCheck={false} aria-describedby={hint}
          aria-invalid={checked && (!value.trim() || earlier.has(queryIdentity(value)) || duplicates.has(queryIdentity(value))) || undefined}
          onPaste={(event) => {
            // Single-line inputs silently concatenate pasted lines. Preserve the word boundary.
            const pasted = event.clipboardData.getData("text/plain");
            const clean = singleLine(pasted);
            if (clean === pasted) return;
            event.preventDefault();
            const input = event.currentTarget;
            input.setRangeText(clean, input.selectionStart ?? 0, input.selectionEnd ?? 0, "end");
            update(index, { value: input.value });
          }}
          onChange={(event) => update(index, { value: singleLine(event.target.value) })} />
      </div>)}
    </div>
    <div className="gx-tool-row">
      <button type="submit" className="gx-btn gx-btn-primary" disabled={busy || Boolean(problem)}>{approve}</button>
      {onApproveAndAuto && (
        <button type="button" className="gx-btn gx-btn-quiet" disabled={busy || Boolean(problem)}
          onClick={() => { if (!busy && !problem) onApproveAndAuto(approval, selected); }}>
          Search &amp; switch to Auto
        </button>
      )}
      <button type="button" className="gx-btn gx-btn-ghost" disabled={busy} onClick={() => onReject(approval)}>{reject}</button>
    </div>
  </form>;
}

function Packages({ payload, lookup }: { payload: Payload; lookup: boolean }) {
  const plan = isRecord(payload.plan) ? payload.plan : payload;
  const packages = payload.packages ?? plan.packages;
  const versions = plan.resolved_versions ?? plan.resolvedVersions;
  const hashes = plan.wheel_hashes ?? plan.wheelHashes;
  const count = isRecord(hashes) ? Object.keys(hashes).length : undefined;
  const size = plan.estimated_bytes ?? plan.estimatedBytes;
  const index = text(payload.index_url ?? payload.indexUrl ?? plan.index_url ?? plan.indexUrl);
  return <>
    {Array.isArray(packages) && <code>{packages.map(text).join(", ")}</code>}
    <p className="gx-tool-note">{index ? <>Package index · <bdi>{index}</bdi></> : "Default package index · URL unavailable"}</p>
    {lookup && <p>Gunther will send these names to the index. You’ll review the resolved versions before installation.</p>}
    {count !== undefined && <span className="gx-tool-badge">
      {count} {count === 1 ? "wheel" : "wheels"}{typeof size === "number" && size > 0 ? ` · ${formatBytes(size)}` : " · Size unavailable"}
    </span>}
    {isRecord(versions) && <ul className="gx-tool-items" aria-label="Resolved versions" tabIndex={0}>
      {Object.entries(versions).map(([name, version]) =>
        <li key={name}><code>{name}=={text(version)}</code></li>)}
    </ul>}
  </>;
}

function LibraryFiles({ payload }: { payload: Payload }) {
  return <>
    <ul className="gx-tool-items" aria-label="Sources to save" tabIndex={0}>
      {items(payload.files).map((file) => {
        const name = text(file.name);
        const title = text(file.title);
        const url = text(file.url);
        return <li key={`${text(file.run_id)}:${name}`}>
          <span className="gx-tool-badge">{url ? "Library source" : "Derived"}</span>
          <bdi>{title || url || name}</bdi>
          {title && (url || title !== name) && <bdi className="gx-tool-note">{url || name}</bdi>}
        </li>;
      })}
    </ul>
    {typeof payload.section_id === "string" && <p>In section <bdi>{payload.section_id}</bdi></p>}
    <p className="gx-tool-note">Paired devices can read saved sources.</p>
  </>;
}

function Organize({ payload }: { payload: Payload }) {
  const plan = isRecord(payload.plan) ? payload.plan : payload;
  const before = isRecord(payload.before) ? payload.before : {};
  const sections = items(plan.sections);
  const titles = new Map(sections.map((section) => [text(section.id), text(section.title)]));
  const destination = (entry: Payload, sectionId: string) => {
    const library = text(entry.libraryTitle) || text(payload.libraryTitle) || text(plan.libraryTitle) || text(plan.knowledge_base_id);
    const section = text(entry.sectionTitle) || titles.get(sectionId) || sectionId;
    return [library, section].filter(Boolean).join(" → ") || "Library";
  };
  return <ul className="gx-tool-items" aria-label="Library changes" tabIndex={0}>
    {sections.map((section) => <li key={`section:${text(section.id)}`}>
      <FolderPlus size={14} aria-hidden="true" />Create section <bdi>{text(section.title)}</bdi>
      in <bdi>{destination(section, text(section.parent_id))}</bdi>
    </li>)}
    {[...items(plan.filings), ...items(plan.triage)].map((entry) => {
      const id = text(entry.source_id);
      const source = before[id];
      const title = isRecord(source) && text(source.title);
      const trash = entry.action === "trash";
      return <li key={`source:${id}`}>
        <bdi>{title || id}</bdi> →
        {trash ? <span className="gx-tool-warning">Trash</span> : <bdi>{destination(entry, text(entry.section_id))}</bdi>}
      </li>;
    })}
  </ul>;
}

function Review({ approval: { kind, payload } }: { approval: ToolApprovalOut }) {
  switch (kind) {
    case "packages":
    case "packages_lookup":
      return <Packages payload={payload} lookup={kind === "packages_lookup"} />;
    case "save_library":
      return <LibraryFiles payload={payload} />;
    case "organize":
      return <Organize payload={payload} />;
    case "export_folder":
      return <>
        <code>{text(payload.root)}</code>
        <ul className="gx-tool-items" aria-label="Files to export" tabIndex={0}>
          {items(payload.files).map((file) => {
            const name = text(file.filename) || text(file.name);
            return <li key={name}><bdi>{name}</bdi>
              <code className="gx-tool-note">SHA-256 {text(file.sha256).slice(0, 12)}</code>
            </li>;
          })}
        </ul>
        <p className="gx-tool-warning">No-clobber export · Cannot be undone by Gunther</p>
      </>;
    case "web_url":
      return <>
        <code dir="ltr">{text(payload.url)}</code>
        <p className="gx-tool-note">{text(payload.reason) || "This URL was not among the links you provided."}</p>
      </>;
    case "command":
      // The registered command name is in the approval title.
      return <>
        <p>Verified executable · <code>{text(payload.executable)}</code></p>
        <pre className="gx-tool-code" aria-label="Command arguments" tabIndex={0}>{JSON.stringify(payload.argv, null, 2)}</pre>
      </>;
    case "mcp_call":
      return <>
        <div className="gx-tool-row">
          <span className="gx-tool-badge"><bdi>{text(payload.server)}</bdi> · <bdi>{text(payload.name)}</bdi></span>
          {payload.write !== false && <span className="gx-tool-badge gx-tool-warning">External · Cannot be undone by Gunther</span>}
        </div>
        {payload.destination != null && <code>{text(payload.destination) || JSON.stringify(payload.destination)}</code>}
        <pre className="gx-tool-code" aria-label="Request arguments" tabIndex={0}>{JSON.stringify(payload.arguments, null, 2)}</pre>
      </>;
  }
}

const resolved = { approved: "Approved", consumed: "Completed", rejected: "Rejected", expired: "Expired" };

export function ApprovalCard(props: ApprovalCardProps) {
  const { approval, busy, onApprove, onApproveAndAuto, onReject, onUndoBatch } = props;
  const heading = useId();
  const { kind, title, summary, status, batchId } = approval;
  if (approval.undone || approval.payload.undone === true) {
    return <div className="gx-tool-resolved gx-tool-row" role="status"><Undo2 size={14} aria-hidden="true" />Undone</div>;
  }
  if (status !== "pending") {
    // Library decisions are committed with the approval, before any turn resumes.
    const applied = status === "approved" || status === "consumed";
    const library = applied && (kind === "save_library" || kind === "organize");
    return <div className="gx-tool-resolved gx-tool-row" onClick={(event) => event.stopPropagation()}>
      {applied && <Check size={14} aria-hidden="true" />}
      <span role="status">{library ? kind === "save_library" ? "Saved to library" : "Library changes applied" : resolved[status]}</span>
      {approval.continueTurn && <button type="button" className="gx-btn gx-btn-primary gx-btn-sm"
        disabled={busy} onClick={approval.continueTurn}>Continue</button>}
      {library && batchId && onUndoBatch && <button type="button" className="gx-btn gx-btn-ghost gx-btn-sm"
        disabled={busy} onClick={() => onUndoBatch(batchId)}><Undo2 size={13} aria-hidden="true" />Undo</button>}
    </div>;
  }
  const [approve, reject] = actions[kind];
  return <section className="gx-tool-card gx-tool-approval" role="region" aria-labelledby={heading}
    aria-busy={busy} onClick={(event) => event.stopPropagation()}>
    <h3 id={heading}>{title}</h3>
    {kind !== "web_search" && summary && summary !== title && <p>{summary}</p>}
    {kind === "web_search" ? <SearchReview key={approval.id + ":" + approval.payloadDigest} {...props} /> : <>
      <Review approval={approval} />
      <div className="gx-tool-row">
        <button type="button" className="gx-btn gx-btn-primary" disabled={busy} onClick={() => onApprove(approval)}>{approve}</button>
        {onApproveAndAuto && canSwitchToAuto(approval) && (
          <button type="button" className="gx-btn gx-btn-quiet" disabled={busy}
            onClick={() => onApproveAndAuto(approval)}>
            Approve &amp; switch to Auto
          </button>
        )}
        <button type="button" className="gx-btn gx-btn-ghost" disabled={busy} onClick={() => onReject(approval)}>{reject}</button>
      </div>
    </>}
  </section>;
}
