import { useEffect, useId, useMemo, useRef, useState } from "react";
import { AlertCircle, CheckCircle2, LoaderCircle, Radio, X } from "lucide-react";
import type { FeedImportGroupOut, FeedImportItemOut, FeedImportPreviewOut } from "@gunther/contracts";
import { useEscape } from "../../shortcuts/shortcuts";
import { useModalFocusTrap } from "../../shortcuts/useModalFocusTrap";
import { cadenceShort, describeAdapterConfig } from "./streamDescriptions";

export interface FeedPackImportModalProps {
  filename: string;
  preview: FeedImportPreviewOut;
  importing: boolean;
  error: string | null;
  onConfirm: (selectedIndices: number[]) => void;
  onClose: () => void;
  onOpenFeedsSettings?: (() => void) | undefined;
  onRefreshPreview?: (() => void) | undefined;
  refreshingPreview?: boolean | undefined;
  sessionKey?: number | undefined;
}

interface GroupBucket {
  key: string;
  name: string;
  meta: FeedImportGroupOut | null;
  items: FeedImportItemOut[];
  selectableClusters: number[][];
  groupCapacity: number;
}

function isFileDuplicate(item: FeedImportItemOut): boolean {
  return item.status === "existing" && item.duplicateOfIndex != null;
}

function isWorkspaceDuplicate(item: FeedImportItemOut): boolean {
  return item.status === "existing" && item.duplicateOfIndex == null;
}

function isSelectable(item: FeedImportItemOut): boolean {
  return item.status === "add" || isFileDuplicate(item);
}

function isRedundantReason(reason: string | null): boolean {
  if (!reason) return true;
  const normalized = reason.trim().toLowerCase();
  return normalized === "already subscribed"
    || normalized === "duplicate entry in this file"
    || normalized === "already subscribed.";
}

function GroupCheckbox({
  checked,
  indeterminate,
  disabled,
  label,
  onChange,
}: {
  checked: boolean;
  indeterminate: boolean;
  disabled: boolean;
  label: string;
  onChange: () => void;
}) {
  const ref = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (ref.current) ref.current.indeterminate = indeterminate;
  }, [indeterminate]);
  return (
    <input
      ref={ref}
      type="checkbox"
      className="cs-pack-checkbox"
      checked={checked}
      disabled={disabled}
      aria-label={label}
      onChange={onChange}
    />
  );
}

export function FeedPackImportModal({
  filename,
  preview,
  importing,
  error,
  onConfirm,
  onClose,
  onOpenFeedsSettings,
  onRefreshPreview,
  refreshingPreview = false,
  sessionKey,
}: FeedPackImportModalProps) {
  const dialogRef = useRef<HTMLDivElement>(null);
  const primaryActionRef = useRef<HTMLButtonElement>(null);
  const wasBusyRef = useRef(false);
  const prevSessionKeyRef = useRef(sessionKey);
  const titleId = useId();
  const summaryId = useId();
  const detailIdPrefix = useId();
  const busy = importing || refreshingPreview;

  const addableIndices = useMemo(
    () => preview.items.filter((item) => item.status === "add").map((item) => item.index),
    [preview.items],
  );
  const workspaceExistingCount = useMemo(
    () => preview.items.filter(isWorkspaceDuplicate).length,
    [preview.items],
  );
  const selectableByIndex = useMemo(() => {
    const map = new Map<number, FeedImportItemOut>();
    for (const item of preview.items) {
      if (isSelectable(item)) map.set(item.index, item);
    }
    return map;
  }, [preview.items]);

  // Group file-local duplicates by their root index so at most one copy per cluster can be selected.
  const duplicateClusters = useMemo(() => {
    const rootByIndex = new Map<number, number>();
    const membersByRoot = new Map<number, number[]>();
    for (const item of preview.items) {
      if (!isSelectable(item)) continue;
      const root = item.duplicateOfIndex != null ? item.duplicateOfIndex : item.index;
      rootByIndex.set(item.index, root);
      const list = membersByRoot.get(root);
      if (list) list.push(item.index);
      else membersByRoot.set(root, [item.index]);
    }
    return { rootByIndex, membersByRoot };
  }, [preview.items]);

  const [selected, setSelected] = useState<Set<number>>(() => new Set(addableIndices));
  const [hideExisting, setHideExisting] = useState(false);

  useEffect(() => {
    if (sessionKey !== undefined && prevSessionKeyRef.current === sessionKey) {
      // Same file refreshed (e.g. after 409): keep user selections/deselections intersected with
      // still-selectable items, leaving newly eligible items unchecked and preserving exclusivity.
      setSelected((prev) => {
        const next = new Set<number>();
        const usedRoots = new Set<number>();
        for (const idx of prev) {
          if (!selectableByIndex.has(idx)) continue;
          const root = duplicateClusters.rootByIndex.get(idx);
          if (root !== undefined) {
            if (usedRoots.has(root)) continue;
            usedRoots.add(root);
          }
          next.add(idx);
        }
        return next;
      });
      return;
    }
    prevSessionKeyRef.current = sessionKey;
    setSelected(new Set(addableIndices));
    setHideExisting(false);
  }, [preview, sessionKey, addableIndices, selectableByIndex, duplicateClusters]);

  // Keep focus anchored inside the dialog while busy controls are disabled.
  useEffect(() => {
    if (busy && !wasBusyRef.current) {
      dialogRef.current?.focus({ preventScroll: true });
    } else if (!busy && wasBusyRef.current) {
      const target = primaryActionRef.current && !primaryActionRef.current.disabled
        ? primaryActionRef.current
        : dialogRef.current;
      target?.focus({ preventScroll: true });
    }
    wasBusyRef.current = busy;
  }, [busy]);

  useModalFocusTrap(dialogRef, true, primaryActionRef);
  useEscape(() => {
    if (!importing) onClose();
  }, true, "close");

  const buckets = useMemo<GroupBucket[]>(() => {
    const byName = new Map<string, GroupBucket>();
    const ordered: GroupBucket[] = [];
    for (const group of preview.groups) {
      if (!byName.has(group.name)) {
        const bucket: GroupBucket = {
          key: `group:${group.name}`,
          name: group.name,
          meta: group,
          items: [],
          selectableClusters: [],
          groupCapacity: 0,
        };
        byName.set(group.name, bucket);
        ordered.push(bucket);
      }
    }
    const ungrouped: GroupBucket = {
      key: "ungrouped",
      name: "Ungrouped",
      meta: null,
      items: [],
      selectableClusters: [],
      groupCapacity: 0,
    };
    for (const item of preview.items) {
      if (!item.group) {
        ungrouped.items.push(item);
        continue;
      }
      let bucket = byName.get(item.group);
      if (!bucket) {
        bucket = {
          key: `group:${item.group}`,
          name: item.group,
          meta: null,
          items: [],
          selectableClusters: [],
          groupCapacity: 0,
        };
        byName.set(item.group, bucket);
        ordered.push(bucket);
      }
      bucket.items.push(item);
    }
    const populated = ordered.filter((bucket) => bucket.items.length > 0);
    if (ungrouped.items.length > 0) populated.push(ungrouped);

    for (const bucket of populated) {
      const clusterMap = new Map<number, number[]>();
      const clusters: number[][] = [];
      for (const item of bucket.items) {
        if (!isSelectable(item)) continue;
        const root = duplicateClusters.rootByIndex.get(item.index) ?? item.index;
        let list = clusterMap.get(root);
        if (!list) {
          list = [];
          clusterMap.set(root, list);
          clusters.push(list);
        }
        list.push(item.index);
      }
      bucket.selectableClusters = clusters;
      bucket.groupCapacity = clusters.length;
    }
    return populated;
  }, [preview.groups, preview.items, duplicateClusters]);

  const needsBridgeCount = useMemo(
    () => preview.items.filter((item) => item.needsBridge).length,
    [preview.items],
  );
  const showRsshubMissingBanner = needsBridgeCount > 0 && !preview.rsshubConfigured;
  const selectedRsshubCount = useMemo(
    () => preview.items.filter((item) => selected.has(item.index) && item.adapter === "rsshub").length,
    [preview.items, selected],
  );
  const hasScheduledSelected = useMemo(
    () => preview.items.some((item) => selected.has(item.index) && item.enabled && item.refreshIntervalMinutes > 0),
    [preview.items, selected],
  );
  const filteredWarnings = useMemo(() => {
    if (!showRsshubMissingBanner) return preview.warnings;
    return preview.warnings.filter((warning) => !warning.toLowerCase().includes("rsshub entries require"));
  }, [preview.warnings, showRsshubMissingBanner]);

  const selectedCount = selected.size;
  const totalSelectableCount = selectableByIndex.size;

  const toggleItem = (index: number) => {
    if (busy || !selectableByIndex.has(index)) return;
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(index)) {
        next.delete(index);
        return next;
      }
      // Deselect any sibling copy in the same in-file duplicate cluster.
      const root = duplicateClusters.rootByIndex.get(index);
      const siblings = root !== undefined ? duplicateClusters.membersByRoot.get(root) : undefined;
      if (siblings) {
        for (const sibling of siblings) next.delete(sibling);
      }
      next.add(index);
      return next;
    });
  };

  const toggleGroup = (bucket: GroupBucket) => {
    if (busy || bucket.groupCapacity === 0) return;
    setSelected((prev) => {
      const selectedInBucket = bucket.items.filter((item) => prev.has(item.index)).length;
      const next = new Set(prev);
      if (selectedInBucket === bucket.groupCapacity) {
        for (const item of bucket.items) next.delete(item.index);
      } else {
        for (const cluster of bucket.selectableClusters) {
          if (cluster.some((idx) => prev.has(idx))) continue;
          const pick = cluster[0]!;
          const root = duplicateClusters.rootByIndex.get(pick);
          const siblings = root !== undefined ? duplicateClusters.membersByRoot.get(root) : undefined;
          if (siblings) {
            for (const sibling of siblings) next.delete(sibling);
          }
          next.add(pick);
        }
      }
      return next;
    });
  };

  const selectAllNew = () => {
    if (!busy) setSelected(new Set(addableIndices));
  };

  const clearSelection = () => {
    if (!busy) setSelected(new Set());
  };

  const handleConfirm = () => {
    if (busy || selectedCount === 0) return;
    onConfirm([...selected].sort((a, b) => a - b));
  };

  const renderedBuckets = useMemo(() => {
    return buckets
      .map((bucket) => ({
        bucket,
        visibleItems: hideExisting
          ? bucket.items.filter((item) => !isWorkspaceDuplicate(item))
          : bucket.items,
      }))
      .filter((entry) => entry.visibleItems.length > 0);
  }, [buckets, hideExisting]);

  const heading = preview.format === "opml" ? "Import OPML" : "Import Feeds Pack";
  const emptyCtaLabel = preview.existingCount > 0
    ? "All valid sources already followed"
    : "No importable sources";

  return (
    <div
      className="atlas-overlay cs-pack-overlay"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget && !importing) onClose();
      }}
    >
      <div
        ref={dialogRef}
        className="cs-pack-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={summaryId}
        tabIndex={-1}
      >
        <header className="cs-pack-header">
          <div className="cs-pack-title-row">
            <div className="cs-pack-title-group">
              <h2 id={titleId}>{heading}</h2>
              <code className="cs-pack-filename"><bdi>{filename}</bdi></code>
            </div>
            <button
              type="button"
              className="gx-icon-button cs-pack-close"
              aria-label="Close import preview"
              disabled={importing}
              onClick={onClose}
            >
              <X size={16} aria-hidden="true" />
            </button>
          </div>
          <div className="cs-pack-summary-bar">
            <span id={summaryId} className="cs-pack-summary" aria-live="polite">
              {preview.addCount} new · {preview.existingCount} already subscribed · {preview.invalidCount} unavailable
            </span>
            <div className="cs-pack-bulk-actions">
              <button
                type="button"
                className="gx-btn gx-btn-ghost gx-btn-sm"
                disabled={busy || addableIndices.length === 0 || (selectedCount === addableIndices.length && addableIndices.every((idx) => selected.has(idx)))}
                onClick={selectAllNew}
              >
                Select all new
              </button>
              <button
                type="button"
                className="gx-btn gx-btn-ghost gx-btn-sm"
                disabled={busy || selectedCount === 0}
                onClick={clearSelection}
              >
                Clear selection
              </button>
              {workspaceExistingCount > 5 && (
                <label className="cs-pack-hide-existing">
                  <input
                    type="checkbox"
                    checked={hideExisting}
                    disabled={busy}
                    onChange={(event) => setHideExisting(event.target.checked)}
                  />
                  <span>Hide already subscribed</span>
                </label>
              )}
            </div>
          </div>
        </header>

        {showRsshubMissingBanner && (
          <div className="cs-pack-banner is-warning" role="status">
            <Radio size={15} aria-hidden="true" />
            <div className="cs-pack-banner-copy">
              <span>
                {needsBridgeCount}{" "}
                {needsBridgeCount === 1
                  ? "source uses an RSSHub route and needs a configured RSSHub bridge."
                  : "sources use RSSHub routes and need a configured RSSHub bridge."}{" "}
                {preview.addCount > 0
                  ? `You can import the other ${preview.addCount} ${preview.addCount === 1 ? "source" : "sources"} now, or configure RSSHub first and re-import this pack.`
                  : "Configure RSSHub in Settings → Feeds, then import this pack again."}
              </span>
              {onOpenFeedsSettings && (
                <button
                  type="button"
                  className="gx-btn gx-btn-quiet gx-btn-sm"
                  disabled={busy}
                  onClick={() => {
                    onClose();
                    onOpenFeedsSettings();
                  }}
                >
                  Configure RSSHub in Settings → Feeds
                </button>
              )}
            </div>
          </div>
        )}

        {preview.rsshubConfigured && selectedRsshubCount > 0 && (
          <div className="cs-pack-banner is-info" role="status">
            <CheckCircle2 size={15} aria-hidden="true" />
            <span>RSSHub channels will connect through your configured bridge.</span>
          </div>
        )}

        {filteredWarnings.length > 0 && (
          <div className="cs-pack-banner is-warning" role="status">
            <AlertCircle size={15} aria-hidden="true" />
            <ul className="cs-pack-warnings">
              {filteredWarnings.map((warning, idx) => (
                <li key={idx}><bdi>{warning}</bdi></li>
              ))}
            </ul>
          </div>
        )}

        <div className="cs-pack-body">
          {renderedBuckets.length === 0 ? (
            <p className="cs-empty">
              {preview.items.length === 0
                ? "This file does not contain any subscriptions."
                : "All entries are hidden by the current filter."}
            </p>
          ) : (
            renderedBuckets.map(({ bucket, visibleItems }) => {
              const selectedInGroup = bucket.items.filter((item) => selected.has(item.index)).length;
              const allGroupSelected = bucket.groupCapacity > 0 && selectedInGroup === bucket.groupCapacity;
              const someGroupSelected = selectedInGroup > 0 && selectedInGroup < bucket.groupCapacity;
              const meta = bucket.meta;
              return (
                <section key={bucket.key} className="service-settings cs-group-card cs-pack-group">
                  <div className="cs-pack-group-head">
                    <div className="cs-pack-group-title">
                      <GroupCheckbox
                        checked={allGroupSelected}
                        indeterminate={someGroupSelected}
                        disabled={busy || bucket.groupCapacity === 0}
                        label={`Select all new sources in ${bucket.name}`}
                        onChange={() => toggleGroup(bucket)}
                      />
                      <h3><bdi>{bucket.name}</bdi></h3>
                      {meta?.status === "new" && (
                        selectedInGroup > 0
                          ? <span className="cs-pack-pill is-new">New group</span>
                          : <span className="cs-paused-pill">Not created (0 selected)</span>
                      )}
                      {meta?.status === "existing" && (
                        <span className="cs-paused-pill">Merges into existing group</span>
                      )}
                    </div>
                    <span className="cs-pack-group-count">
                      {selectedInGroup}/{bucket.groupCapacity} selected
                    </span>
                  </div>

                  {meta?.focus && (
                    <div className="cs-pack-group-focus">
                      {meta.status === "new" && selectedInGroup > 0 && (
                        <p dir="auto">
                          <span>Focus:</span> <bdi>{meta.focus}</bdi>
                        </p>
                      )}
                      {meta.status === "new" && selectedInGroup === 0 && (
                        <p className="is-muted" dir="auto">
                          <span>Pack focus (not applied):</span> <bdi>{meta.focus}</bdi>
                        </p>
                      )}
                      {meta.status === "existing" && !meta.existingHasFocus && (
                        selectedInGroup > 0 ? (
                          <p dir="auto">
                            <span>Adds focus:</span> <bdi>{meta.focus}</bdi>
                          </p>
                        ) : (
                          <p className="is-muted" dir="auto">
                            <span>Pack focus (applied only when importing a new source in this group):</span>{" "}
                            <bdi>{meta.focus}</bdi>
                          </p>
                        )
                      )}
                      {meta.status === "existing" && meta.existingHasFocus && (
                        <div className="cs-pack-focus-kept">
                          <p>Keeps your existing focus note</p>
                          <p className="is-muted" dir="auto">
                            <span>Pack focus (not applied):</span> <bdi>{meta.focus}</bdi>
                          </p>
                        </div>
                      )}
                    </div>
                  )}

                  <ul className="cs-pack-items">
                    {visibleItems.map((item) => {
                      const desc = describeAdapterConfig(item.adapter, item.config);
                      const displayTitle = item.title.trim() || desc.recipe || `Source #${item.index + 1}`;
                      const isAdd = item.status === "add";
                      const fileDup = isFileDuplicate(item);
                      const isExisting = isWorkspaceDuplicate(item);
                      const isInvalid = item.status === "invalid";
                      const selectable = isAdd || fileDup;
                      const isChecked = selectable && selected.has(item.index);
                      const showReason = Boolean(item.reason && (isInvalid || !isRedundantReason(item.reason)));
                      const showNotice = Boolean(item.notice);
                      const reasonId = `${detailIdPrefix}-reason-${item.index}`;
                      const noticeId = `${detailIdPrefix}-notice-${item.index}`;
                      const describedBy = [showReason ? reasonId : "", showNotice ? noticeId : ""].filter(Boolean).join(" ") || undefined;

                      return (
                        <li
                          key={item.index}
                          className={`cs-pack-item is-${item.status}${isChecked ? " is-selected" : ""}`}
                        >
                          <input
                            type="checkbox"
                            className="cs-pack-checkbox"
                            checked={isChecked}
                            disabled={busy || !selectable}
                            aria-label={displayTitle}
                            aria-describedby={describedBy}
                            onChange={() => toggleItem(item.index)}
                          />
                          <div className="cs-pack-item-main">
                            <div className="cs-pack-item-top">
                              <span className="cs-kind-badge" data-tone={desc.tone}>{desc.kindLabel}</span>
                              <strong className="cs-pack-item-title"><bdi>{displayTitle}</bdi></strong>
                              <span className="cs-pack-cadence">{cadenceShort(item.refreshIntervalMinutes)}</span>
                              {!item.enabled && <span className="cs-paused-pill">Paused</span>}
                              {isAdd && <span className="cs-pack-pill is-new">New</span>}
                              {fileDup && (
                                <span className={`cs-pack-pill ${isChecked ? "is-new" : "is-muted"}`}>
                                  Duplicate in file
                                </span>
                              )}
                              {isExisting && <span className="cs-paused-pill">Already subscribed</span>}
                              {isInvalid && (
                                <span className={`cs-pack-pill ${item.needsBridge ? "is-warning" : "is-danger"}`}>
                                  {item.needsBridge ? "Needs RSSHub" : "Unavailable"}
                                </span>
                              )}
                            </div>
                            <div className="cs-pack-item-recipe" dir="auto"><bdi>{desc.recipe}</bdi></div>
                            {showReason && (
                              <p id={reasonId} className={`cs-pack-item-detail${isInvalid ? " is-error" : ""}`} dir="auto">
                                <bdi>{item.reason}</bdi>
                              </p>
                            )}
                            {showNotice && (
                              <p id={noticeId} className="cs-pack-item-detail" dir="auto">
                                <bdi>{item.notice}</bdi>
                              </p>
                            )}
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                </section>
              );
            })
          )}
        </div>

        <footer className="cs-pack-footer">
          <div className="cs-pack-footer-note">
            {error ? (
              <div className="cs-pack-error">
                <span role="alert"><bdi>{error}</bdi></span>
                {onRefreshPreview && (
                  <button
                    type="button"
                    className="gx-btn gx-btn-quiet gx-btn-sm"
                    disabled={busy}
                    onClick={onRefreshPreview}
                  >
                    {refreshingPreview && <LoaderCircle size={13} className="spin" aria-hidden="true" />}
                    {refreshingPreview ? "Refreshing…" : "Refresh preview"}
                  </button>
                )}
              </div>
            ) : (
              <small className="cs-hint">
                {hasScheduledSelected
                  ? "Nothing is fetched immediately; scheduled sources will refresh automatically on their cadence."
                  : "Nothing is fetched online until you refresh."}
              </small>
            )}
          </div>
          <div className="cs-pack-footer-actions">
            <button
              type="button"
              className="gx-btn gx-btn-ghost gx-btn-sm"
              disabled={importing}
              onClick={onClose}
            >
              Cancel
            </button>
            <button
              ref={primaryActionRef}
              type="button"
              className="gx-btn gx-btn-primary gx-btn-sm"
              disabled={busy || totalSelectableCount === 0 || selectedCount === 0}
              onClick={handleConfirm}
            >
              {importing && <LoaderCircle size={13} className="spin" aria-hidden="true" />}
              {totalSelectableCount === 0
                ? emptyCtaLabel
                : importing
                  ? "Importing…"
                  : `Import ${selectedCount} ${selectedCount === 1 ? "source" : "sources"}`}
            </button>
          </div>
        </footer>
      </div>
    </div>
  );
}
