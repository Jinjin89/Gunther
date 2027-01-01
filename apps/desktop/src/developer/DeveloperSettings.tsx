import type { LogLine } from "@gunther/contracts";
import { Activity, FolderOpen, Route, ScrollText, RefreshCw } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { knowledgeApi, type DeveloperJobFilter, type DeveloperJobsPage } from "../api";
import { logsFolder, showLogsFolder } from "../log";
import { writeClipboard } from "../components/SettingsLayout";
import { useTraces } from "./useTraces";

const time = (value: string) => new Date(value).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit" });
const JOB_KINDS: Record<string, string> = {
  parse_asset: "Reading",
  embed: "Search by meaning",
  summarize: "Paper details",
  digest: "Summary",
  library_overview: "Library overview",
  extract_assertions: "Extract assertions",
  measure_recording: "Measure recording",
};
const filters = [
  ["all", "All"], ["failed", "Failed"], ["running", "Running"], ["queued", "Queued"], ["done", "Done"],
] as const;
type Level = "info" | "warning" | "error";

/** Settings → Developer: keep how answers are made, and read the backend's recent lines and jobs. */
export function DeveloperSettings({ onNotify }: { onNotify: (message: string) => void }) {
  const traces = useTraces();
  const [level, setLevel] = useState<Level>("warning");
  const [lines, setLines] = useState<LogLine[] | null>(null);
  const [jobs, setJobs] = useState<DeveloperJobsPage["jobs"] | null>(null);
  const [counts, setCounts] = useState<DeveloperJobsPage["counts"]>();
  const [logFailure, setLogFailure] = useState(false);
  const [jobFailure, setJobFailure] = useState(false);
  const [folder, setFolder] = useState<string | null>(null);
  const [filter, setFilter] = useState<DeveloperJobFilter>("all");
  const [search, setSearch] = useState("");
  const [updating, setUpdating] = useState(false);
  const [copying, setCopying] = useState(false);
  const [retrying, setRetrying] = useState<string | null>(null);
  const logRequest = useRef(0);
  const jobRequest = useRef(0);
  useEffect(() => { void logsFolder().then(setFolder); }, []);

  const load = useCallback(async (chosen: Level | null, state: DeveloperJobFilter | null) => {
    // The two panels share Refresh, but each owns its responses. A retry
    // invalidates job reads without throwing away an unrelated log response.
    const logRead = chosen && ++logRequest.current;
    const jobRead = state && ++jobRequest.current;
    const [logs, work] = await Promise.allSettled([
      chosen && knowledgeApi.developerLogs(chosen),
      state && knowledgeApi.developerJobsPage(state === "all" ? null : state),
    ]);
    if (logRead === logRequest.current) {
      setLogFailure(logs.status === "rejected");
      setLines(logs.status === "fulfilled" ? logs.value : null);
    }
    if (jobRead === jobRequest.current) {
      const page = work.status === "fulfilled" ? work.value : null;
      setJobFailure(work.status === "rejected");
      setJobs(page?.jobs ?? null);
      setCounts(page?.counts);
    }
  }, []);
  useEffect(() => {
    void load("warning", "all");
    return () => { logRequest.current++; jobRequest.current++; };
  }, [load]);

  const toggle = async (on: boolean) => {
    setUpdating(true);
    try {
      const stored = await traces.change(on);
      onNotify(stored ? "New answers keep how they were made. Open one and choose Trace." : "Answers no longer keep how they were made.");
    } catch (reason) {
      onNotify(reason instanceof Error ? reason.message : "That could not be saved.");
    } finally {
      setUpdating(false);
    }
  };

  const clearTraces = async () => {
    if (!window.confirm("Permanently clear all saved traces? Your answers will stay in the library.")) return;
    setUpdating(true);
    try {
      const { deleted } = await traces.clear();
      onNotify(`Cleared ${deleted} saved ${deleted === 1 ? "trace" : "traces"}.`);
    } catch {
      onNotify("Saved traces could not be cleared.");
    } finally {
      setUpdating(false);
    }
  };

  const copyDiagnostics = async () => {
    setCopying(true);
    try {
      const diagnostics = await knowledgeApi.developerDiagnostics();
      await writeClipboard(JSON.stringify(diagnostics, null, 2));
      onNotify("Redacted diagnostics copied.");
    } catch {
      onNotify("Diagnostics could not be copied. Check the local service and clipboard access.");
    } finally {
      setCopying(false);
    }
  };

  const retry = async (id: string) => {
    const attempt = ++jobRequest.current;
    setRetrying(id);
    try {
      await knowledgeApi.retryDeveloperJob(id);
      onNotify("Job queued for retry.");
    } catch {
      onNotify("Could not retry the job. Checking its current state.");
    } finally {
      // A conflict may mean another client already queued this job.
      if (jobRequest.current === attempt) {
        await load(null, filter);
        setRetrying(null);
      }
    }
  };

  const query = search.trim().toLocaleLowerCase();
  const visibleLines = lines?.filter((line) => [line.message, line.logger, line.level, time(line.at)]
    .some((field) => field.toLocaleLowerCase().includes(query)));
  return <>
    <section>
      <div className="setting-heading"><Route size={16} /><span><strong>How answers are made</strong><small>For checking why an answer came out the way it did.</small></span></div>
      {traces.loading ? <div className="setting-row" role="status">Checking trace settings…</div>
        : traces.unavailable ? <div className="setting-row is-problem">
          <span><strong>Unavailable</strong><small>Trace settings could not be loaded.</small></span>
          <button className="quiet-button" type="button" onClick={() => void traces.reload()}>Retry</button>
        </div> : <>
      <label className="setting-row">
        <span><strong>Keep how answers are made</strong><small>Each new answer keeps its steps: what was searched and found, and the exact prompts sent to the model with its replies. Open an answer and choose Trace beside it. Kept on this computer; the latest 200.</small></span>
        <input type="checkbox" role="switch" aria-label="Keep how answers are made" checked={traces.on} disabled={updating} onChange={(event) => void toggle(event.target.checked)} />
      </label>
        <div className="setting-row">
          <span><strong>{traces.traceCount} saved {traces.traceCount === 1 ? "trace" : "traces"}</strong>
            <small>Clearing traces keeps answers and the recording preference.</small></span>
          <button type="button" className="quiet-button is-danger" disabled={updating || !traces.traceCount}
            onClick={() => void clearTraces()}>Clear saved traces</button>
        </div>
      </>}
    </section>

    <section>
      <div className="setting-heading developer-heading">
        <ScrollText size={16} />
        <span><strong>Logs</strong><small>The local service’s recent lines, newest first.</small></span>
        <span className="setting-actions">
          <select aria-label="Which lines" disabled={retrying !== null} value={level} onChange={(event) => {
            const chosen = event.target.value as Level;
            setLevel(chosen);
            setLines(null);
            void load(chosen, null);
          }}>
            <option value="info">Everything</option>
            <option value="warning">Warnings and errors</option>
            <option value="error">Errors</option>
          </select>
          <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={retrying !== null} onClick={() => void load(level, filter)}><RefreshCw size={13} />Refresh</button>
          <button className="gx-btn gx-btn-quiet gx-btn-sm" type="button" disabled={copying}
            onClick={() => void copyDiagnostics()}>{copying ? "Copying…" : "Copy diagnostics"}</button>
        </span>
      </div>
      {folder && <div className="setting-row">
        <span><strong>Log files</strong><small>Everything the app, its windows and the local service did, one file each per day, kept 14 days: <code>{folder}</code></small></span>
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => void showLogsFolder().catch((reason: unknown) => onNotify(reason instanceof Error ? reason.message : String(reason)))}><FolderOpen size={13} />Show</button>
      </div>}
      <label className="setting-row">
        <span><strong>Search logs</strong><small>Search loaded messages, timestamps, levels and modules.</small></span>
        <input type="search" placeholder="Filter logs…" aria-label="Filter logs" value={search}
          onChange={(event) => setSearch(event.currentTarget.value)} />
      </label>
      {logFailure && <div className="setting-row is-problem" role="alert">
        <span><strong>Logs unavailable</strong><small>The service could not load recent lines.</small></span>
        <button type="button" className="quiet-button" onClick={() => void load(level, null)}>Retry</button>
      </div>}
      {lines !== null && visibleLines?.length === 0 && <div className="setting-row"><span><small>{query ? "No matching lines." : "Nothing yet."}</small></span></div>}
      {visibleLines && visibleLines.length > 0 && <ol className="developer-log">{visibleLines.map((line, index) => <li key={index} className={`is-${line.level}`}>
        <time>{time(line.at)}</time><em>{line.level}</em><code>{line.logger.replace(/^gunther\./, "")}</code><p>{line.message}</p>
      </li>)}</ol>}
    </section>

    <section>
      <div className="setting-heading"><Activity size={16} /><span><strong>Background jobs</strong><small>Source and library jobs, newest first.</small></span></div>
      {jobFailure && <div className="setting-row is-problem" role="alert">
        <span><strong>Jobs unavailable</strong><small>The service could not load background jobs.</small></span>
        <button type="button" className="quiet-button" onClick={() => void load(null, filter)}>Retry</button>
      </div>}
      {jobs?.length === 0 && <div className="setting-row"><span><small>{filter === "all" ? "None yet." : "No matching jobs."}</small></span></div>}
      <div className="developer-filters" role="group" aria-label="Job state">
        {filters.map(([state, label]) => <button type="button" key={state} aria-pressed={filter === state}
          disabled={retrying !== null}
          onClick={() => {
            if (state === filter) return;
            setFilter(state);
            setJobs(null);
            void load(null, state);
          }}>{label}{counts && <span>{counts[state]}</span>}</button>)}
      </div>
      {jobs && jobs.length > 0 && <ol className="developer-jobs">{jobs.map((job) => <li key={job.id}>
        <span>
          <strong>{JOB_KINDS[job.kind] ?? job.kind.replaceAll("_", " ")}</strong>
          <small>{job.sourceTitle ?? job.knowledgeBaseTitle ?? job.sourceId ?? job.knowledgeBaseId}</small>
          {job.error && <p>{job.error}</p>}
        </span>
        <span className={`developer-job-state is-${job.state}`}>{job.state}{job.attempts > 1 ? ` · ${job.attempts} tries` : ""}</span>
        <span className="developer-job-time"><time>{time(job.updatedAt)}</time>
          {job.state === "failed" && <button type="button" className="quiet-button" disabled={retrying !== null}
            onClick={() => void retry(job.id)}>{retrying === job.id ? "Retrying…" : "Retry"}</button>}
        </span>
      </li>)}</ol>}
    </section>
  </>;
}
