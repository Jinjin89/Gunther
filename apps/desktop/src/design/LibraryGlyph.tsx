import { Library } from "lucide-react";
import type { KnowledgeBase } from "../atlas";

type GlyphSize = "xs" | "sm" | "md" | "lg";

interface LibraryGlyphProps {
  base: Pick<KnowledgeBase, "title"> & { color: KnowledgeBase["color"] | "violet" | "amber" | "rose" };
  size?: GlyphSize;
}

const initialOf = (title: string) => title.normalize().toUpperCase().match(/[\p{L}\p{N}]\p{M}*/u)?.[0];

/** A library's identity: its colour and first letter, used wherever it is referenced. */
export function LibraryGlyph({ base, size = "md" }: LibraryGlyphProps) {
  return (
    <span className={`gx-glyph gx-glyph-${size} tone-${base.color}`} aria-hidden="true">
      {initialOf(base.title) ?? <Library size="1em" />}
    </span>
  );
}
