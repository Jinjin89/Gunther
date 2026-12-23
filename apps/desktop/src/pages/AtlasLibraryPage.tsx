import { ArrowUpRight, FilePlus2, Files, Plus, Search, X } from "lucide-react";
import { useMemo, useState } from "react";
import type { KnowledgeBase } from "../atlas";
import { LibraryGlyph } from "../design/LibraryGlyph";
import { formatDate } from "../items/ItemLayout";

interface AtlasLibraryPageProps {
  bases: KnowledgeBase[];
  loading?: boolean;
  onOpen: (id: string) => void;
  onAdd: () => void;
  onCreateBase: () => void;
}

// Offer filtering once the collection spans more than one full desktop row.
const FILTER_THRESHOLD = 4;

export function AtlasLibraryPage({ bases, loading = false, onOpen, onAdd, onCreateBase }: AtlasLibraryPageProps) {
  const [filter, setFilter] = useState("");
  const needle = filter.trim().toLowerCase();
  const visible = useMemo(() => needle
    ? bases.filter((base) => `${base.title} ${base.eyebrow} ${base.description}`.toLowerCase().includes(needle))
    : bases, [bases, needle]);

  return (
    <div className="gx-libraries page-enter">
      <header className="gx-page-header">
        <div>
          <h1>Libraries</h1>
          <p>Keep sources, questions and conversations together by subject.</p>
        </div>
        <div className="gx-page-actions">
          <button type="button" className="gx-btn gx-btn-quiet" onClick={onAdd}><FilePlus2 size={15} />Capture</button>
          <button type="button" className="gx-btn gx-btn-primary" onClick={onCreateBase}><Plus size={15} />New library</button>
        </div>
      </header>

      <div className="gx-toolbar">
        {!loading && <span className="gx-count" role="status">{needle && `${visible.length} of `}{bases.length} {bases.length === 1 ? "library" : "libraries"}</span>}
        {(bases.length >= FILTER_THRESHOLD || filter) && (
          <label className="gx-filter">
            <Search size={14} />
            <input value={filter} onChange={(event) => setFilter(event.target.value)} placeholder="Filter libraries" aria-label="Filter libraries" />
            {filter && <button type="button" onClick={() => setFilter("")} aria-label="Clear filter"><X size={13} /></button>}
          </label>
        )}
      </div>

      <div className="gx-library-grid" aria-busy={loading}>
        {loading && [0, 1, 2].map((index) => <div className="gx-library-card is-skeleton" key={index} aria-hidden="true"><i /><b /><b /><b /></div>)}
        {!loading && visible.map((base) => (
          <button type="button" className="gx-library-card" key={base.id} onClick={() => onOpen(base.id)}>
            <span className="gx-library-card-top">
              <LibraryGlyph base={base} size="lg" />
              <span className="gx-library-eyebrow">{base.eyebrow}</span>
              <ArrowUpRight size={15} className="gx-card-arrow" />
            </span>
            <h2>{base.title}</h2>
            {base.description && <p>{base.description}</p>}
            <span className="gx-library-meta">
              <span><Files size={14} />{base.sourceCount} {base.sourceCount === 1 ? "source" : "sources"}</span>
              <time dateTime={base.updatedAt} title="Last updated">{formatDate(base.updatedAt)}</time>
            </span>
          </button>
        ))}
        {!needle && !loading && (
          <button type="button" className="gx-library-new" onClick={onCreateBase} aria-label="Start a new library">
            <Plus size={18} />
            <span>New library</span>
            <small>Begin with a question, a course or your own working notes.</small>
          </button>
        )}
      </div>
      {!loading && needle && visible.length === 0 && (
        <p className="gx-empty-line">No library matches “{filter.trim()}”.</p>
      )}
    </div>
  );
}
