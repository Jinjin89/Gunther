type TextRun = { str: string; hasEOL?: boolean } | { type: string };
type Range = { start: number; end: number };

const escapeHtml = (text: string) => text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

function normalize(text: string, offsets?: Range[]): string {
  let normalized = "";
  for (const { 0: part, index: start } of text.matchAll(/\s+|\S/gu)) {
    const folded = part.trim() ? part.toLowerCase() : " ";
    normalized += folded;
    // Case folding can expand a character, and collapsed whitespace can cover several.
    if (offsets) {
      const range = { start, end: start + part.length };
      for (let index = 0; index < folded.length; index++) offsets.push(range);
    }
  }
  return normalized;
}

function quoteRanges(needle: string, items: readonly TextRun[]): Range[][] {
  if (!needle) return [];

  let text = "";
  const runs = items.map((item) => {
    if (!("str" in item)) return null;
    const start = text.length;
    text += item.str;
    const end = text.length;
    // PDF.js emits word spacing in the text itself. Adjacent runs can split a word.
    if (item.hasEOL) text += "\n";
    return { start, end };
  });

  const offsets: Range[] = [];
  const normalized = normalize(text, offsets);
  const matches: Range[] = [];
  for (let at = normalized.indexOf(needle); at !== -1; at = normalized.indexOf(needle, at + needle.length)) {
    const start = offsets[at]!.start;
    const end = offsets[at + needle.length - 1]!.end;
    const previous = matches.at(-1);
    if (previous && start < previous.end) previous.end = end;
    else matches.push({ start, end });
  }

  let next = 0;
  return runs.map((run) => {
    const slices: Range[] = [];
    if (!run || run.start === run.end) return slices;
    while (matches[next] && matches[next]!.end <= run.start) next++;
    for (let index = next; matches[index] && matches[index]!.start < run.end; index++) {
      const match = matches[index]!;
      slices.push({ start: Math.max(match.start, run.start) - run.start, end: Math.min(match.end, run.end) - run.start });
    }
    return slices;
  });
}

/** Finds complete occurrences on the page and renders each run with its matching slices marked. */
export function highlightRenderer(quote: string, items?: readonly TextRun[]) {
  const needle = normalize(quote).trim();
  const ranges = items && quoteRanges(needle, items);

  return ({ str, itemIndex = 0 }: { str: string; itemIndex?: number }): string => {
    const slices = (ranges ?? quoteRanges(needle, [{ str }]))[itemIndex];
    let html = "";
    let cursor = 0;
    for (const { start, end } of slices ?? []) {
      html += `${escapeHtml(str.slice(cursor, start))}<mark>${escapeHtml(str.slice(start, end))}</mark>`;
      cursor = end;
    }
    return html + escapeHtml(str.slice(cursor));
  };
}
