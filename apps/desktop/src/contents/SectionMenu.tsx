import type { ComponentProps } from "react";
import { ArrowDownAZ, FolderInput, FolderOutput, FolderPlus, PenLine, Plus, Trash2 } from "lucide-react";
import { ArtifactMenu } from "../outputs/ArtifactMenu";

export type { MenuItem } from "../outputs/ArtifactMenu";

export function PopMenu({ trigger, triggerClass, triggerLabel, ...props }: ComponentProps<typeof ArtifactMenu>) {
  return <ArtifactMenu {...props} trigger={trigger}
    triggerClass={triggerClass ?? (trigger ? "gx-btn gx-btn-quiet gx-btn-sm" : "contents-icon-btn")}
    triggerLabel={triggerLabel ?? (trigger == null ? props.label : null)} />;
}

export interface SectionActions {
  onAddSubsection: () => void;
  onRename: () => void;
  onAddSources: () => void;
  onSort: () => void;
  onMove: () => void;
  onEditNote: () => void;
  onDelete: () => void;
}

/** The ⋯ menu of a section heading. */
export function SectionMenu({ title, actions }: { title: string; actions: SectionActions }) {
  return <PopMenu label={`Actions for ${title}`} items={[
    { label: "Rename", icon: PenLine, onSelect: actions.onRename },
    { label: "Add sub-section", icon: FolderPlus, onSelect: actions.onAddSubsection },
    { label: "Add sources here…", icon: Plus, onSelect: actions.onAddSources },
    { label: "Sort by name", icon: ArrowDownAZ, onSelect: actions.onSort },
    { label: "Move to…", icon: FolderInput, onSelect: actions.onMove },
    { label: "Edit section note", icon: PenLine, onSelect: actions.onEditNote, divider: true },
    { label: "Delete section", icon: Trash2, onSelect: actions.onDelete, danger: true, divider: true },
  ]} />;
}

/** The ⋯ menu of a source row. */
export function SourceMenu({ title, placed, onRename, onMove, onTakeOut, onTrash }: {
  title: string; placed: boolean; onRename: () => void; onMove: () => void; onTakeOut: () => void; onTrash: () => void;
}) {
  return <PopMenu label={`Actions for ${title}`} items={[
    { label: "Rename", icon: PenLine, onSelect: onRename },
    { label: "Move to…", icon: FolderInput, onSelect: onMove },
    ...(placed ? [{ label: "Take out of section", icon: FolderOutput, onSelect: onTakeOut }] : []),
    { label: "Move to Trash", icon: Trash2, onSelect: onTrash, danger: true, divider: true },
  ]} />;
}
