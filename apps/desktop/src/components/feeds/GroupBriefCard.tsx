import type { FeedBriefCitationOut, FeedGroupBriefOut } from "@gunther/contracts";
import { ArrowUpRight, ChevronDown, ChevronUp, CircleAlert, LoaderCircle, RefreshCw, Sparkles } from "lucide-react";
import { openSettings } from "../SettingsLayout";

export interface GroupBriefCardProps {
  scopeLabel: string;
  brief: FeedGroupBriefOut | null;
  loading: boolean;
  expanded: boolean;
  error: string | null;
  needsModel: boolean;
  now: Date;
  onToggleExpanded: () => void;
  onRefresh: () => void;
  onOpenItem: (itemId: string) => void;
  onInvestigateCluster: (itemIds: string[]) => void;
  onRetry: () => void;
  onOpenModelsSettings?: (() => void) | undefined;
}

const compact = "gx-btn gx-btn-ghost gx-btn-sm";
const quiet = "gx-btn gx-btn-quiet gx-btn-sm";
const shortDay = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });

function relativeTime(iso: string, now: Date): string {
  const stamp = Date.parse(iso);
  if (!Number.isFinite(stamp)) return "";
  const minutes = Math.max(0, Math.floor((now.getTime() - stamp) / 60_000));
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  if (minutes < 24 * 60) return `${Math.floor(minutes / 60)}h ago`;
  return shortDay.format(stamp);
}

/** Calm, editorial on-demand AI brief card pinned above the reading list. */
export function GroupBriefCard({
  scopeLabel,
  brief,
  loading,
  expanded,
  error,
  needsModel,
  now,
  onToggleExpanded,
  onRefresh,
  onOpenItem,
  onInvestigateCluster,
  onRetry,
  onOpenModelsSettings,
}: GroupBriefCardProps) {
  if (!brief && !loading && !error && !needsModel) return null;

  const themeCount = brief?.clusters.length ?? 0;

  if (!expanded && !loading) {
    if (!brief) return null;
    return (
      <div className="feed-brief-collapsed" role="region" aria-label={scopeLabel}>
        <button type="button" className="feed-brief-bar-toggle" onClick={onToggleExpanded}>
          <Sparkles size={13} aria-hidden="true" />
          <span>
            Brief ready{themeCount > 0 ? ` · ${themeCount} theme${themeCount === 1 ? "" : "s"}` : ""} · Show
          </span>
          <ChevronDown size={13} aria-hidden="true" />
        </button>
      </div>
    );
  }

  const citationMap = new Map<string, { citation: FeedBriefCitationOut; number: number }>();
  (brief?.citations ?? []).forEach((citation, idx) => {
    citationMap.set(citation.id, { citation, number: idx + 1 });
  });

  const when = brief ? relativeTime(brief.generatedAt, now) : "";
  const metaParts = brief
    ? [
        `Generated from ${brief.itemCount} recent title${brief.itemCount === 1 ? "" : "s"} & summaries`,
        brief.model,
        when,
      ].filter(Boolean)
    : [];

  return (
    <section className="feed-brief-card" aria-label={scopeLabel}>
      <header className="feed-brief-header">
        <div className="feed-brief-title">
          <Sparkles size={14} aria-hidden="true" />
          <strong>{scopeLabel}</strong>
        </div>
        {metaParts.length > 0 && (
          <span className="feed-brief-meta">{metaParts.join(" · ")}</span>
        )}
        <div className="feed-brief-actions">
          <button
            type="button"
            className={compact}
            disabled={loading}
            onClick={onRefresh}
            title="Regenerate brief from current items"
          >
            {loading ? <LoaderCircle size={12} className="spin" aria-hidden="true" /> : <RefreshCw size={12} aria-hidden="true" />}
            <span>Refresh</span>
          </button>
          <button
            type="button"
            className={compact}
            onClick={onToggleExpanded}
            aria-label="Hide brief"
          >
            <ChevronUp size={13} aria-hidden="true" />
            <span>Hide</span>
          </button>
        </div>
      </header>

      {needsModel && (
        <div className="feed-brief-notice" role="status">
          <span>Set up an Analysis model to generate briefs.</span>
          <button
            type="button"
            className={quiet}
            onClick={() => (onOpenModelsSettings ?? (() => openSettings("models")))()}
          >
            Settings → Models
          </button>
        </div>
      )}

      {!needsModel && error && (
        <div className="feed-brief-notice is-error" role="alert">
          <span className="feed-brief-error-text">
            <CircleAlert size={14} aria-hidden="true" />
            <span>{error}</span>
          </span>
          <button type="button" className={compact} disabled={loading} onClick={onRetry}>
            Retry
          </button>
        </div>
      )}

      {!needsModel && !error && loading && !brief && (
        <div className="feed-brief-loading" role="status">
          <LoaderCircle size={14} className="spin" aria-hidden="true" />
          <span>Generating brief from recent titles &amp; summaries…</span>
        </div>
      )}

      {brief && (
        <div className="feed-brief-body">
          {brief.overview && <p className="feed-brief-overview">{brief.overview}</p>}
          {brief.clusters.length > 0 && (
            <div className="feed-brief-clusters">
              {brief.clusters.slice(0, 5).map((cluster) => (
                <article className="feed-brief-cluster" key={cluster.id}>
                  <h3>{cluster.headline}</h3>
                  <p className="feed-brief-summary">{cluster.summary}</p>
                  {cluster.whyItMatters && (
                    <p className="feed-brief-why">
                      <span>Why it matters</span> {cluster.whyItMatters}
                    </p>
                  )}
                  <footer className="feed-brief-cluster-foot">
                    <div className="feed-brief-citations">
                      {cluster.itemIds.map((itemId, idx) => {
                        const entry = citationMap.get(itemId);
                        const num = entry?.number ?? idx + 1;
                        const tooltip = entry
                          ? [entry.citation.title, entry.citation.publisher].filter(Boolean).join(" — ")
                          : itemId;
                        return (
                          <button
                            key={itemId}
                            type="button"
                            className="feed-brief-cite"
                            title={tooltip}
                            aria-label={`Citation ${num}: ${tooltip}`}
                            onClick={() => onOpenItem(itemId)}
                          >
                            [{num}]
                          </button>
                        );
                      })}
                    </div>
                    <button
                      type="button"
                      className="gx-btn gx-btn-ghost gx-btn-sm feed-brief-ask"
                      onClick={() => onInvestigateCluster(cluster.itemIds)}
                    >
                      <Sparkles size={11} aria-hidden="true" />
                      <span>Investigate in Ask</span>
                      <ArrowUpRight size={11} aria-hidden="true" />
                    </button>
                  </footer>
                </article>
              ))}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
