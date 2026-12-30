import type { SourceDetail } from "@gunther/contracts";
import { ArrowRight, PenLine, RotateCcw, Trash2 } from "lucide-react";
import { useEffect, useState } from "react";
import { knowledgeApi } from "../api";
import type { KnowledgeBase } from "../atlas";
import { formatCombo, useShortcut, withShortcut } from "../shortcuts/shortcuts";
import { ClaimsList, FileDecision, ReviewDecision, SettledDecision } from "./Decision";
import { AsideSection, DetailsList, ItemHeader, ItemLayout, ItemSkeleton, type ItemNavigation } from "./ItemLayout";
import { SOURCE_KIND_LABEL } from "./itemRef";
import { LibraryNoteEditor, type SourceEditState } from "./LibraryNoteEditor";
import { AnalysisNotice, SourceContent, useSourceReading } from "./SourceReading";
import { announceSourceRefreshed, useSourceDetail, type UseSourceDetailResult } from "./useSourceDetail";

export { canLeaveNote, type SourceEditState } from "./LibraryNoteEditor";

export interface SourceItemProps {
  source: SourceDetail;
  workspaceId: string;
  onEditStateChange: (state: SourceEditState | null) => void;
  bases: KnowledgeBase[];
  nav: ItemNavigation;
  onResolved: (message: string) => void;
  onOpenBase: (id: string) => void;
  onCreateBase: () => void;
  onNotify: (message: string) => void;
  onTitle: (title: string) => void;
}

export function SourceItem({ source: initial, workspaceId, onEditStateChange, nav, onNotify, onTitle, ...decisions }: SourceItemProps) {
  const [editing, setEditing] = useState(false);
  const [restoring, setRestoring] = useState(false);
  const detail = useSourceDetail({ sourceId: initial.id, workspaceId, initial, editing });
  const { source } = detail;
  const title = source?.title ?? (detail.notFound ? "Source unavailable" : "Couldn’t open this source");
  useEffect(() => { if (!detail.loading) onTitle(title); }, [detail.loading, onTitle, title]);

  if (!source || source.trashedAt) {
    const navigation = { ...nav, onTrash: null };
    const header = <header className="gx-item-header"><h1 className="gx-item-title">{title}</h1></header>;
    if (detail.loading) return <ItemSkeleton nav={navigation} />;
    if (detail.notFound) return (
      <ItemLayout nav={navigation} header={header}>
        <p className="gx-item-empty-line">This source is no longer available.</p>
      </ItemLayout>
    );
    if (!source || detail.error) return (
      <ItemLayout nav={navigation} header={header}>
        <div className="gx-banner is-error" role="alert">
          <span>{detail.error}</span>
          <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={detail.retry}>Retry</button>
        </div>
      </ItemLayout>
    );

    const restore = async () => {
      setRestoring(true);
      try {
        await knowledgeApi.restoreFromTrash("source", source.id, { workspaceId });
        // Notify the other lists even if the follow-up read failed. Only this reader already requested it.
        const refreshed = await detail.refresh().then(() => true, () => false);
        window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
        announceSourceRefreshed(source.id);
        window.dispatchEvent(new CustomEvent("gunther:trash-updated"));
        onNotify(refreshed ? "Restored from Trash." : "Restored from Trash. The source could not be refreshed.");
      } catch (reason) {
        onNotify(reason instanceof Error ? reason.message : "This source could not be restored.");
      } finally {
        setRestoring(false);
      }
    };
    return (
      <ItemLayout nav={navigation} header={header}>
        <div className="gx-banner" role="status">
          <Trash2 size={16} />
          <span><strong>This source is in Trash</strong><small>It stays out of Inbox, search and Ask until you restore it.</small></span>
          <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled={restoring} onClick={() => void restore()}>
            <RotateCcw size={13} />Restore
          </button>
        </div>
      </ItemLayout>
    );
  }

  if (editing) {
    return <LibraryNoteEditor
      source={source}
      workspaceId={workspaceId}
      nav={nav}
      onEditStateChange={onEditStateChange}
      onCommit={detail.setSource}
      onClose={() => setEditing(false)}
      onNotify={onNotify}
    />;
  }

  return <SourceReader {...decisions} source={source} workspaceId={workspaceId} nav={nav} onNotify={onNotify}
    setSource={detail.setSource} refresh={detail.refresh} onEdit={() => setEditing(true)} />;
}

type SourceReaderProps = Omit<SourceItemProps, "onEditStateChange" | "onTitle">
  & Pick<UseSourceDetailResult, "setSource" | "refresh"> & { onEdit: () => void };

function SourceReader({ source, workspaceId, bases, nav, onResolved, onOpenBase, onCreateBase, onNotify, setSource, refresh, onEdit }: SourceReaderProps) {
  const reading = useSourceReading(source, { onRefresh: refresh });
  const { editable, identity, kicker, meta, details } = reading;
  useShortcut(["e", "mod+e"], onEdit, { enabled: editable, allowInInputs: false });

  const libraries = source.knowledgeBases ?? [];
  const pending = source.assertions.filter((assertion) => assertion.status === "provisional").length;
  const trusted = source.assertions.filter((assertion) => assertion.status === "verified").length;
  const state = !libraries.length ? "unfiled" : pending ? "review" : "settled";

  const fileTo = async (baseId: string) => {
    try {
      await knowledgeApi.fileSource(source.id, baseId, { workspaceId });
      window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
      window.dispatchEvent(new CustomEvent("gunther:sources-updated"));
      const base = bases.find((item) => item.id === baseId);
      onResolved(`Filed “${source.title}” into ${base?.title ?? "the library"}.${pending ? " Its suggestions wait in Inbox." : ""}`);
    } catch (reason) {
      onNotify(reason instanceof Error ? `Not filed: ${reason.message}` : "This source could not be filed.");
    }
  };

  const reviewAll = async (status: "verified" | "disputed") => {
    try {
      await knowledgeApi.updateSourceAssertionStatuses(source.id, {
        status,
        reason: status === "verified" ? "Accepted from the source page" : "Disputed from the source page",
      }, { workspaceId });
      window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
      onResolved(status === "verified" ? `Accepted ${pending} ${pending === 1 ? "claim" : "claims"} as trusted knowledge.` : "Claims kept as disputed evidence.");
    } catch (reason) {
      onNotify(reason instanceof Error ? reason.message : "The review decision could not be saved.");
    }
  };

  const reviewOne = async (id: string, status: "verified" | "disputed") => {
    try {
      await knowledgeApi.updateAssertionStatus(id, {
        status,
        reason: status === "verified" ? "Reviewed on the source page" : "Disputed on the source page",
      }, { workspaceId });
      await refresh();
      window.dispatchEvent(new CustomEvent("gunther:inbox-updated"));
    } catch (reason) {
      onNotify(reason instanceof Error ? reason.message : "The review decision could not be saved.");
    }
  };

  const aside = (
    <>
      <AnalysisNotice
        source={source}
        workspaceId={workspaceId}
        onUpdate={(analysis) => setSource((current) => current === source ? { ...current, analysis: analysis ?? null } : current)}
        onNotify={onNotify}
      />
      {state === "unfiled" && <FileDecision bases={bases} what="source" onFile={fileTo} onCreateBase={onCreateBase} />}
      {state === "review" && <ReviewDecision base={libraries[0] ?? null} known={bases.find((base) => base.id === libraries[0]?.id)} pending={pending} onOpenBase={onOpenBase} onDecide={reviewAll} />}
      {state === "settled" && (
        <SettledDecision bases={bases} knowledgeBases={libraries} onOpenBase={onOpenBase}>
          {source.assertions.length > 0 && <p className="gx-decision-note">{trusted} of {source.assertions.length} extracted {source.assertions.length === 1 ? "claim is" : "claims are"} trusted.</p>}
          {nav.onNext && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={nav.onNext}>Next item<ArrowRight size={13} /></button>}
        </SettledDecision>
      )}
      {source.assertions.length > 0 && (
        <AsideSection title={pending ? `Suggested claims · ${pending} to review` : "Extracted claims"}>
          <ClaimsList assertions={source.assertions} onDecide={reviewOne} />
        </AsideSection>
      )}
      <AsideSection title="Details">
        <DetailsList rows={[...details, { label: "Kind", value: SOURCE_KIND_LABEL[source.kind] }]} />
      </AsideSection>
    </>
  );

  return (
    <ItemLayout
      nav={nav}
      actions={editable && (
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={onEdit}
          title={`${withShortcut("Edit", "note-edit")} / ${formatCombo("mod+e")}`}>
          <PenLine size={14} />Edit
        </button>
      )}
      header={<ItemHeader icon={identity.icon} tone={identity.tone} kicker={kicker} title={source.title} meta={meta} />}
      aside={aside}
    >
      <SourceContent source={source} workspaceId={workspaceId} reading={reading}
        onWritten={() => { void refresh().then(() => announceSourceRefreshed(source.id)).catch(() => undefined); }} />
    </ItemLayout>
  );
}
