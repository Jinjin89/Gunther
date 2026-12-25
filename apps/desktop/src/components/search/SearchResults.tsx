import type { HomeRow, HomeSearchKind, HomeSearchResponse } from "@gunther/contracts";
import {
  BookOpen, Bookmark, ChevronRight, CircleAlert, CircleCheck, FileText, MessageSquareText,
  Presentation, Sparkles, StickyNote, type LucideIcon,
} from "lucide-react";
import { useEffect, useState, type KeyboardEvent } from "react";
import type { KnowledgeBase } from "../../atlas";
import { LibraryGlyph } from "../../design/LibraryGlyph";
import { formatDate } from "../../items/ItemLayout";
import type { SubmittedSearch } from "./useKnowledgeSearch";

type ResultKind = Exclude<HomeSearchKind, "all">;
const kinds: Record<ResultKind, { facet: string; label: string; Icon: LucideIcon }> = {
  source: { facet: "Sources", label: "Source", Icon: FileText },
  chat: { facet: "Chats", label: "Chat", Icon: MessageSquareText },
  output: { facet: "Outputs", label: "Output", Icon: Presentation },
  key_result: { facet: "Key results", label: "Key result", Icon: CircleCheck },
  note: { facet: "Notes", label: "Note", Icon: StickyNote },
  library: { facet: "Libraries", label: "Library", Icon: BookOpen },
  saved_answer: { facet: "Saved answers", label: "Saved answer", Icon: Bookmark },
};
const facets: HomeSearchKind[] = ["all", ...Object.keys(kinds) as ResultKind[]];

export interface SearchResultsProps {
  bases: KnowledgeBase[];
  submitted: SubmittedSearch;
  response: HomeSearchResponse | null;
  searching: boolean;
  error: string | null;
  onKindChange: (kind: HomeSearchKind) => void;
  onOpenRow: (row: HomeRow, queue: HomeRow[]) => void;
  onSwitchToAsk: () => void;
  onClearFilters: () => void;
  onExit?: () => void;
}

/** ↑ / ↓ move between results; ↑ from the first one or Esc returns to the search box. */
const moveFocus = (event: KeyboardEvent<HTMLElement>, onExit?: () => void) => {
  if (event.key !== "ArrowDown" && event.key !== "ArrowUp" && event.key !== "Escape") return;
  const items = Array.from(event.currentTarget.querySelectorAll<HTMLElement>("[data-result-item]"));
  const index = items.indexOf(document.activeElement as HTMLElement);
  if (index < 0) return;
  event.preventDefault();
  event.stopPropagation();
  const next = event.key === "Escape" ? -1 : index + (event.key === "ArrowDown" ? 1 : -1);
  if (next < 0) onExit?.();
  else items[Math.min(next, items.length - 1)]?.focus();
};

export function SearchResults({
  bases, submitted, response, searching, error, onKindChange, onOpenRow, onSwitchToAsk, onClearFilters, onExit,
}: SearchResultsProps) {
  const { query, kind, baseIds } = submitted;
  const libraries = new Map(bases.map((base) => [base.id, base]));
  const filtered = kind !== "all" || baseIds.length > 0;
  const hits = response?.items ?? [];
  const queue = hits.map(({ row }) => row);
  // Changing just the facet leaves these counts valid. Keep its button (and focus)
  // mounted while the list is replaced, without carrying hits into another search.
  const scope = JSON.stringify([query, baseIds]);
  const [previous, setPrevious] = useState<{ scope: string; counts: HomeSearchResponse["countsByKind"] } | null>(null);
  useEffect(() => {
    if (response) setPrevious({ scope, counts: response.countsByKind });
  }, [scope, response]);
  const facetCounts = response?.countsByKind ?? (previous?.scope === scope ? previous.counts : null);
  const counts = facetCounts ?? {};
  const total = Object.values(counts).reduce((sum, count) => sum + count, 0);
  const countFor = (key: HomeSearchKind) => key === "all" ? total : counts[key] ?? 0;
  const count = countFor(kind);
  const status = response?.hasMore ? `Showing ${hits.length} of ${count} matches`
    : `${hits.length} ${hits.length === 1 ? "match" : "matches"}`;
  const indexNote = response?.indexState === "indexing" ? "Indexing recent changes…"
    : response?.indexState === "lexical_only" && (kind === "all" || kind === "source" || kind === "key_result")
      ? "Matching by text" : null;

  return (
    <section className="gx-results" aria-label="Search results" aria-busy={searching} onKeyDown={(event) => moveFocus(event, onExit)}>
      <header className="gx-results-header">
        <h1>
          <span className="gx-results-query">{query}</span>
          {baseIds.length > 0 && <span className="gx-results-scope">
            {baseIds.map((id) => {
              const base = libraries.get(id);
              return <span key={id} className="gx-library-pill">
                {base && <LibraryGlyph base={base} size="xs" />}<span>@{base?.title ?? "Unavailable library"}</span>
              </span>;
            })}
          </span>}
        </h1>
        <p role="status">
          {searching ? "Searching…" : error || !response ? null : status}
          {!searching && !error && indexNote && <span className="gx-results-index"> · {indexNote}</span>}
        </p>
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" title="Switch to Ask with this query" onClick={onSwitchToAsk}>
          <Sparkles size={14} />Switch to Ask
        </button>
      </header>
      {facetCounts && <div className="gx-tabs gx-desk-facets" role="group" aria-label="Filter results by type">
        {facets.map((key) => {
          const active = kind === key;
          const matches = countFor(key);
          if (!matches && !active && key !== "all") return null;
          return <button type="button" key={key} className={active ? "is-active" : ""} aria-pressed={active}
            onClick={() => { if (!active) onKindChange(key); }}>
            <span>{key === "all" ? "All" : kinds[key].facet}</span><i>{matches}</i>
          </button>;
        })}
      </div>}
      {searching ? (
        <div className="gx-result-list" aria-hidden="true">
          {[0, 1, 2].map((index) => <div className="gx-result-skeleton" key={index}><i /><span><b /><b /></span></div>)}
        </div>
      ) : error ? (
        <p className="gx-inline-alert" role="alert"><CircleAlert size={14} />{error}</p>
      ) : response && !hits.length ? (
        <div className="gx-results-empty">
          {filtered ? <>
            <strong>No matches with these filters.</strong>
            <button type="button" className="gx-link" onClick={onClearFilters}>Clear filters</button>
          </> : <>
            <strong>Nothing in your workspace matches yet.</strong>
            <span>Switch to Ask or try other words.</span>
          </>}
        </div>
      ) : (
        <div className="gx-result-list">
          {hits.map(({ row, match }) => {
            const first = row.libraries[0];
            const base = first && libraries.get(first.id);
            const type = row.target.kind === "item" ? row.target.itemType : row.kind === "capture" ? "source" : row.kind;
            const { Icon, label } = kinds[type];
            const scope = row.libraries.map((library) => library.title).join(", ") || (row.kind === "capture" ? "Inbox" : "Unfiled");
            const metadata = [...new Set([scope, label, row.detail, match.locator, row.meta].filter(Boolean))];
            return <button type="button" className="gx-result" data-result-item key={JSON.stringify([row.kind, row.id, row.target])} onClick={() => onOpenRow(row, queue)}>
              <span className="gx-result-icon" aria-hidden="true">{base ? <LibraryGlyph base={base} size="sm" /> : <Icon size={16} />}</span>
              <span className="gx-result-body">
                <strong>{row.title}</strong>
                <p>{match.segments.map((segment, index) => segment.match ? <mark key={index}>{segment.text}</mark> : segment.text)}</p>
                <small>
                  {metadata.join(" · ")}
                  {row.at && <><i>·</i><time dateTime={row.at}>{formatDate(row.at)}</time></>}
                  {match.method === "semantic" && <span className="gx-result-semantic evidence-pill">Related by meaning</span>}
                </small>
              </span>
              <ChevronRight size={15} className="gx-result-chevron" aria-hidden="true" />
            </button>;
          })}
        </div>
      )}
    </section>
  );
}
