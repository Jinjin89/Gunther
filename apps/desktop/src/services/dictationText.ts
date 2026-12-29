/** Short dictation text, keyed by an internal span id and preserving the recognizer's source id. */
export interface DictationPiece { id: string; sourceId?: string; start: number; text: string; final: boolean }
export type DictationText = DictationPiece[];

export function joinDictation(before: string, after: string): string {
  if (!before || !after) return before + after;
  const tight = /\s$/.test(before) || /^\s|^[　-鿿＀-￯]/.test(after);
  return before + (tight ? "" : " ") + after;
}

function sourceKey(piece: DictationPiece): string {
  return piece.sourceId ?? piece.id;
}

function insertCommitted(pieces: DictationText, piece: DictationPiece): DictationText {
  const result: DictationPiece[] = [];
  let inserted = false;
  for (const item of pieces) {
    if (!inserted && !item.final) {
      if (item.start <= piece.start) {
        // Keep an earlier unfinalized draft ahead of this final in spoken order by promoting it in place.
        result.push({ ...item, final: true });
        continue;
      }
      result.push(piece);
      inserted = true;
    }
    result.push(item);
  }
  if (!inserted) result.push(piece);
  return result;
}

function nextInternalId(pieces: DictationText, baseId: string): string {
  const existing = new Set(pieces.map((piece) => piece.id));
  let suffix = 2;
  while (existing.has(`${baseId}#${suffix}`)) suffix += 1;
  return `${baseId}#${suffix}`;
}

export function updateDictation(pieces: DictationText, event: Record<string, unknown>): DictationText {
  if (event.type !== "transcript.piece" || typeof event.id !== "string" || typeof event.text !== "string"
    || typeof event.start_ms !== "number" || !Number.isFinite(event.start_ms) || typeof event.final !== "boolean") return pieces;
  const text = event.text.trim();
  // Never erase an existing piece or append/lock an empty retraction.
  if (!text) return pieces;

  const draftIndex = pieces.findIndex((piece) => !piece.final && sourceKey(piece) === event.id);
  if (draftIndex >= 0) {
    const previous = pieces[draftIndex]!;
    if (!event.final && previous.text === text && previous.start === event.start_ms) return pieces;
    const updated: DictationPiece = { ...previous, start: event.start_ms, text, final: event.final };
    if (!event.final) {
      const next = [...pieces];
      next[draftIndex] = updated;
      return next;
    }
    const withoutDraft = [...pieces.slice(0, draftIndex), ...pieces.slice(draftIndex + 1)];
    return insertCommitted(withoutDraft, updated);
  }

  let lastFinal: DictationPiece | undefined;
  for (let index = pieces.length - 1; index >= 0; index -= 1) {
    const candidate = pieces[index]!;
    if (candidate.final && sourceKey(candidate) === event.id) {
      lastFinal = candidate;
      break;
    }
  }

  if (lastFinal) {
    // Ignore exact duplicate finals and late drafts targeting an already-finalized span.
    if (event.final && lastFinal.text === text) return pieces;
    if (!event.final && event.start_ms <= lastFinal.start) return pieces;
    const reused: DictationPiece = {
      id: nextInternalId(pieces, event.id),
      sourceId: event.id,
      start: event.start_ms,
      text,
      final: event.final,
    };
    return event.final ? insertCommitted(pieces, reused) : [...pieces, reused];
  }

  const piece: DictationPiece = { id: event.id, start: event.start_ms, text, final: event.final };
  return event.final ? insertCommitted(pieces, piece) : [...pieces, piece];
}

export function dictationText(pieces: DictationText): string {
  return pieces.reduce((text, piece) => joinDictation(text, piece.text), "");
}

export function splitDictationParts(pieces: DictationText): { committed: string; draft: string } {
  const committed = pieces
    .filter((piece) => piece.final)
    .reduce((text, piece) => joinDictation(text, piece.text), "");
  const draft = pieces
    .filter((piece) => !piece.final)
    .reduce((text, piece) => joinDictation(text, piece.text), "");
  return { committed, draft };
}

export function finalizeDictation(pieces: DictationText): DictationText {
  let changed = false;
  const next = pieces.map((piece) => {
    if (piece.final) return piece;
    changed = true;
    return { ...piece, final: true };
  });
  return changed ? next : pieces;
}

function extractUnfrozenTail(frozenPrefix: string, current: string): string {
  if (current.startsWith(frozenPrefix)) {
    return current.slice(frozenPrefix.length).trim();
  }
  // If an ASR revision corrected a word inside the frozen prefix (e.g. "get" -> "git")
  // and appended new trailing words (e.g. "git status"), emit only the newly added tail.
  if (/\s/.test(frozenPrefix) || /\s/.test(current)) {
    const frozenWords = frozenPrefix.trim().split(/\s+/).filter(Boolean);
    const currentWords = current.trim().split(/\s+/).filter(Boolean);
    if (currentWords.length > frozenWords.length) {
      return currentWords.slice(frozenWords.length).join(" ");
    }
    return "";
  }
  const frozenChars = [...frozenPrefix];
  const currentChars = [...current];
  if (currentChars.length > frozenChars.length) {
    return currentChars.slice(frozenChars.length).join("").trim();
  }
  return "";
}

/** Track the region owned by ASR; manual edits are never overwritten by a later revision. */
export class DictationInsertion {
  private start = 0;
  private owned = "";
  private last = "";
  private seen = new Map<string, DictationPiece>();
  private frozen = new Set<string>();
  private frozenDraftPrefix = new Map<string, string>();

  begin(value: string) {
    this.start = value.length;
    this.owned = "";
    this.last = value;
    this.seen.clear();
    this.frozen.clear();
    this.frozenDraftPrefix.clear();
  }

  update(value: string, pieces: DictationText): string {
    if (value !== this.last) {
      if (!this.owned) {
        this.start = value.length;
      } else {
        // Edits wholly before/after the ASR region can keep the region anchored. If the
        // region itself was edited, freeze already-spoken text while keeping open drafts
        // able to stream newly appended words into the re-anchored insertion point.
        const prefix = this.last.slice(0, this.start);
        const suffix = this.last.slice(this.start + this.owned.length);
        if (value.startsWith(prefix + this.owned)) {
          // User changed only the suffix.
        } else if (value !== prefix && value !== prefix + suffix && value.endsWith(this.owned + suffix)) {
          this.start = value.length - this.owned.length - suffix.length;
        } else {
          for (const [id, seenPiece] of this.seen) {
            if (seenPiece.final) {
              this.frozen.add(id);
              this.frozenDraftPrefix.delete(id);
            } else {
              this.frozenDraftPrefix.set(id, seenPiece.text);
            }
          }
          this.start = value.length;
          this.owned = "";
        }
      }
    }

    const activePieces: DictationPiece[] = [];
    for (const piece of pieces) {
      if (this.frozen.has(piece.id)) continue;
      const frozenPrefix = this.frozenDraftPrefix.get(piece.id);
      if (frozenPrefix !== undefined) {
        const tail = extractUnfrozenTail(frozenPrefix, piece.text);
        // Skip empty or punctuation-only deltas after a manual edit; keep real new words.
        if (!tail || !/[\p{L}\p{N}]/u.test(tail)) continue;
        activePieces.push({ ...piece, text: tail });
      } else {
        activePieces.push(piece);
      }
    }

    const transcript = dictationText(activePieces);
    if (!transcript && this.owned) {
      this.last = value;
      return value;
    }
    const prefix = value.slice(0, this.start);
    const suffix = value.slice(this.start + this.owned.length);
    const replacement = transcript ? joinDictation(prefix, transcript).slice(prefix.length) : "";
    const next = prefix + replacement + suffix;
    this.owned = replacement;
    this.seen = new Map(pieces.map((piece) => [piece.id, piece]));
    this.last = next;
    return next;
  }
}
