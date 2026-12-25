import { textWidth } from "./measure";
/**
 * The inline Markdown of a slide's text as tokens: **bold**, *italic*, `code`, and citation marks
 * ([3], [1, 2], [?], and the Checker's [i:3] [p:3] [d:3]). Adjacent marks join: [1][2] is 1,2.
 * Pure, so the renderer and the PowerPoint/Word exports read the text the same way.
 */
const TOKEN = /(\*\*|__)(.+?)\1|\*([^*\s][^*]*?)\*|`([^`]+)`|\\([\\`*_{}[\]()#+\-.!|])|\[(?:[ipd]:)?(\d+(?:\s*[,，、]\s*\d+)*)\]|\[\?\]/g;

export type Token = { t: "text"; v: string } | { t: "bold"; v: string } | { t: "em"; v: string } | { t: "code"; v: string } | { t: "cite"; n: number[]; unverified: boolean };

export function tokens(raw: string): Token[] {
  const out: Token[] = [];
  let last = 0;
  for (const m of raw.matchAll(TOKEN)) {
    let before = raw.slice(last, m.index);
    const cite = m[6] !== undefined || m[0] === "[?]";
    if (cite) before = before.replace(/[ \t ]+$/, "");
    if (before) out.push({ t: "text", v: before });
    if (m[2] !== undefined) out.push({ t: "bold", v: m[2] });
    else if (m[3] !== undefined) out.push({ t: "em", v: m[3] });
    else if (m[4] !== undefined) out.push({ t: "code", v: m[4] });
    else if (m[5] !== undefined) out.push({ t: "text", v: m[5] });
    else if (m[6] !== undefined) {
      const n = m[6].split(/[,，、]/).map((part) => Number(part.trim()));
      const previous = out.at(-1);
      if (previous?.t === "cite" && !previous.unverified) previous.n.push(...n); else out.push({ t: "cite", n, unverified: false });
    } else out.push({ t: "cite", n: [], unverified: true });
    last = (m.index ?? 0) + m[0].length;
  }
  if (last < raw.length) out.push({ t: "text", v: raw.slice(last) });
  return out;
}

/** The numbers of the sources a Markdown slice cites, and whether it has an unverified [?]. */
export function citedIn(raw: string): { numbers: number[]; unverified: boolean } {
  const numbers: number[] = [];
  let unverified = false;
  for (const token of tokens(raw)) {
    if (token.t === "cite") { if (token.unverified) unverified = true; else for (const n of token.n) if (!numbers.includes(n)) numbers.push(n); }
    else if (token.t === "bold" || token.t === "em") {
      const inner = citedIn(token.v);
      unverified ||= inner.unverified;
      for (const n of inner.numbers) if (!numbers.includes(n)) numbers.push(n);
    }
  }
  return { numbers, unverified };
}

/** The short name of a source for a foot line: its "(Okafor 2025)" if it has one with words in it, else its title cut at a word. */
export function shortSource(source: string, limit = 40): string {
  const title = source.split(/ [·›] /)[0]!.trim();
  const paren = /\(([^()]*\p{L}[^()]*)\)\s*$/u.exec(title);
  if (paren?.[1]) return paren[1].trim();
  if (title.length <= limit) return title;
  const cut = title.slice(0, limit).replace(/\s+\S*$/, "");
  return `${cut || title.slice(0, limit)}…`;
}

/**
 * The source line of a slide: the sources its text cites, in order, each once (several citations of
 * one source are one entry), without their places. If it would not fit on one line, the first
 * sources and "+N more".
 */
export function sourceLine(text: string, numbers: number[], sources: string[] | undefined, width = 1000): string {
  const { numbers: cited, unverified } = citedIn(text);
  const names = [...new Set(cited.map((n) => sources?.[numbers.indexOf(n)]).filter((s): s is string => !!s).map((s) => shortSource(s)))];
  // Keep the legend visible when the source list is shortened.
  const legend = unverified ? "✦ model knowledge" : "";
  if (!names.length) return legend ? `Sources: ${legend}` : "";
  for (let keep = names.length; keep >= 1; keep -= 1) {
    const more = keep < names.length ? ` +${names.length - keep} more` : "";
    const line = `Sources: ${names.slice(0, keep).join("; ")}${more}${legend ? `; ${legend}` : ""}`;
    if (keep === 1 || textWidth(line, 14) <= width) return line;
  }
  return "";
}

/** The same sources with their places, for a tooltip. */
export function sourceDetail(text: string, numbers: number[], sources: string[] | undefined): string {
  return [...new Set(citedIn(text).numbers.map((n) => sources?.[numbers.indexOf(n)]).filter((s): s is string => !!s))].join("\n");
}

/**
 * A number with its unit or sign stays on one line: "11.86万亿元", "+38.7%", "5.0%", "2.1 °C". Chinese text
 * has no spaces to break at, so without this a line can end inside a figure.
 */
export const NUMBER_UNIT = /\d{1,2}月\d{1,2}日|\d{4}年\d{1,2}月(?:\d{1,2}日)?|[+\-−~≈≥≤<>＋]?\d[\d,，.]*(?:\s?(?:°C|℃|%|‰)|%|‰|[万亿千百兆]{1,3}[元美欧]?|[元倍个年月日]|季度|小时|个百分点)?/g;

/** Text cut into the stretches that must not break and the rest. */
export function numberPieces(text: string): Array<{ text: string; keep: boolean }> {
  const out: Array<{ text: string; keep: boolean }> = [];
  let last = 0;
  for (const match of text.matchAll(NUMBER_UNIT)) {
    if (match[0].length < 2 && !/^[+\-−~≈≥≤<>＋]/.test(match[0])) continue;
    if ((match.index ?? 0) > last) out.push({ text: text.slice(last, match.index), keep: false });
    out.push({ text: match[0], keep: true });
    last = (match.index ?? 0) + match[0].length;
  }
  if (last < text.length) out.push({ text: text.slice(last), keep: false });
  return out;
}

/** The text with word joiners (U+2060) inside each number-and-unit group, for places that cannot style a span (PowerPoint, Word). */
export const joinNumbers = (text: string): string =>
  numberPieces(text).map((piece) => piece.keep ? [...piece.text].join("\u2060") : piece.text).join("");
