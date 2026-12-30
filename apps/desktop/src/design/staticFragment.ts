import { isTokenWhiteSpaceOrComment, tokenize, TokenType, type CSSToken } from "@csstools/css-tokenizer";
import DOMPurify, { type DOMPurify as Purifier } from "dompurify";
import {
  VISUAL_FONT_VAR_MAP, VISUAL_PALETTE_VAR_MAP, VISUAL_TOKEN_MAP, type DiagramTheme,
} from "../components/markdown/rich/diagramTheme";
import { closingParen } from "../components/markdown/rich/svgCss";

export type StaticFragmentProfile = "visual" | "slide";

export interface PreparedStaticFragment {
  readonly profile: StaticFragmentProfile;
  /** True when the visual adapts to the active host theme; false for literal-only light-paper artwork. */
  readonly themed: boolean;
  /** True when the slide contains an empty `<gunther-chart>` placeholder. */
  readonly hasChartSlot: boolean;
  /** Mount a fresh, passive, ID-scoped copy of the validated tree into `doc`. */
  instantiate(doc: Document, theme?: DiagramTheme): DocumentFragment;
}

const SVG_NS = "http://www.w3.org/2000/svg";

// Proposed engineering ceilings for bounded synchronous parsing, layout, and paint.
const MAX_SCALARS = 60_000;
const MAX_BYTES = 240_000;
const MAX_NODES = 2_048;
const MAX_DEPTH = 32;
const MAX_ATTRS = 8_192;
const MAX_CSS_TOKENS = 16_384;
const MAX_RULES = 128;
const MAX_APPLIED_DECLS = 8_192;
const MAX_PATH_ITEMS = 8_192;
const MAX_GRADIENT_STOPS = 16;
const MAX_GRID_SPAN = 64;
const MAX_ABS_LENGTH = 4_096;
const MAX_PERCENT = 100;
const MAX_FONT_SIZE_PX = 256;
const MAX_LINE_HEIGHT_PX = 512;
const MAX_FN_DEPTH = 8;

const IDENT_RE = /^[A-Za-z_][A-Za-z0-9_-]{0,63}$/;
const NUMBER_RE = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i;
const LANG_RE = /^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,4}$/;
const HEX_COLOR_RE = /^#(?:[0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})$/i;
const LOCAL_URL_RE = /^url\(#([A-Za-z_][A-Za-z0-9_-]{0,63})\)$/;
const HAS_ESCAPE_RE = /\\/;
const CONTROL_CHAR_RE = /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/;

const HTML_TAGS = new Set([
  "section", "article", "header", "footer", "main", "div", "span", "p",
  "h1", "h2", "h3", "h4", "h5", "h6",
  "strong", "b", "em", "i", "u", "s", "small", "mark", "sub", "sup",
  "br", "wbr", "hr", "blockquote", "pre", "code", "kbd", "samp",
  "figure", "figcaption", "ul", "ol", "li", "dl", "dt", "dd",
  "table", "caption", "colgroup", "col", "thead", "tbody", "tfoot", "tr", "th", "td",
]);

const SVG_TAGS = new Set([
  "svg", "g", "defs", "title", "desc",
  "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
  "text", "tspan",
  "linearGradient", "radialGradient", "stop", "clipPath", "marker",
]);

const SVG_TAG_CANONICAL = new Map<string, string>(
  [...SVG_TAGS].map((tag) => [tag.toLowerCase(), tag]),
);

const SVG_DEF_KIND = new Map<string, "gradient" | "clipPath" | "marker">([
  ["linearGradient", "gradient"],
  ["radialGradient", "gradient"],
  ["clipPath", "clipPath"],
  ["marker", "marker"],
]);

const SVG_REF_KIND = new Map<string, "gradient" | "clipPath" | "marker">([
  ["fill", "gradient"],
  ["stroke", "gradient"],
  ["clip-path", "clipPath"],
  ["marker-start", "marker"],
  ["marker-end", "marker"],
]);

const SVG_GEOMETRY_ATTRS = new Map<string, Set<string>>([
  ["svg", new Set(["viewBox", "width", "height", "preserveAspectRatio"])],
  ["path", new Set(["d", "transform"])],
  ["rect", new Set(["x", "y", "width", "height", "rx", "ry", "transform"])],
  ["circle", new Set(["cx", "cy", "r", "transform"])],
  ["ellipse", new Set(["cx", "cy", "rx", "ry", "transform"])],
  ["line", new Set(["x1", "y1", "x2", "y2", "transform"])],
  ["polyline", new Set(["points", "transform"])],
  ["polygon", new Set(["points", "transform"])],
  ["text", new Set(["x", "y", "dx", "dy", "transform"])],
  ["tspan", new Set(["x", "y", "dx", "dy"])],
  ["g", new Set(["transform"])],
  ["linearGradient", new Set(["id", "x1", "y1", "x2", "y2", "gradientUnits"])],
  ["radialGradient", new Set(["id", "cx", "cy", "r", "fx", "fy", "gradientUnits"])],
  ["stop", new Set(["offset"])],
  ["clipPath", new Set(["id", "clipPathUnits"])],
  ["marker", new Set(["id", "viewBox", "refX", "refY", "markerWidth", "markerHeight", "markerUnits", "orient", "preserveAspectRatio"])],
]);

const SVG_PRESENTATION_ATTRS = new Set([
  "fill", "stroke", "stop-color", "color",
  "opacity", "fill-opacity", "stroke-opacity", "stop-opacity",
  "stroke-width", "stroke-linecap", "stroke-linejoin", "stroke-dasharray", "stroke-dashoffset",
  "fill-rule", "clip-rule", "clip-path", "marker-start", "marker-end",
  "text-anchor", "dominant-baseline",
  "font-family", "font-size", "font-weight", "font-style", "letter-spacing",
]);

const SVG_ATTR_CANONICAL = new Map<string, string>();
for (const attrs of SVG_GEOMETRY_ATTRS.values()) {
  for (const attr of attrs) SVG_ATTR_CANONICAL.set(attr.toLowerCase(), attr);
}
for (const attr of SVG_PRESENTATION_ATTRS) SVG_ATTR_CANONICAL.set(attr.toLowerCase(), attr);

const SLIDE_COLOR_TOKENS = new Set([
  "--bg", "--text", "--muted", "--panel", "--line", "--dominant",
  "--accent", "--accent-soft", "--positive",
  "--dark-bg", "--on-dark", "--on-dark-muted",
]);
const SLIDE_FONT_TOKENS = new Set(["--font-head", "--font-body"]);

const CSS_WIDE_KEYWORDS = new Set(["inherit", "initial", "unset", "revert", "revert-layer"]);

// Complete W3C CSS Color 4 named-color table (single source of truth for allowlist and luminance).
const NAMED_COLOR_HEX: Readonly<Record<string, string>> = {
  aliceblue: "#f0f8ff", antiquewhite: "#faebd7", aqua: "#00ffff", aquamarine: "#7fffd4",
  azure: "#f0ffff", beige: "#f5f5dc", bisque: "#ffe4c4", black: "#000000",
  blanchedalmond: "#ffebcd", blue: "#0000ff", blueviolet: "#8a2be2", brown: "#a52a2a",
  burlywood: "#deb887", cadetblue: "#5f9ea0", chartreuse: "#7fff00", chocolate: "#d2691e",
  coral: "#ff7f50", cornflowerblue: "#6495ed", cornsilk: "#fff8dc", crimson: "#dc143c",
  cyan: "#00ffff", darkblue: "#00008b", darkcyan: "#008b8b", darkgoldenrod: "#b8860b",
  darkgray: "#a9a9a9", darkgreen: "#006400", darkgrey: "#a9a9a9", darkkhaki: "#bdb76b",
  darkmagenta: "#8b008b", darkolivegreen: "#556b2f", darkorange: "#ff8c00", darkorchid: "#9932cc",
  darkred: "#8b0000", darksalmon: "#e9967a", darkseagreen: "#8fbc8f", darkslateblue: "#483d8b",
  darkslategray: "#2f4f4f", darkslategrey: "#2f4f4f", darkturquoise: "#00ced1", darkviolet: "#9400d3",
  deeppink: "#ff1493", deepskyblue: "#00bfff", dimgray: "#696969", dimgrey: "#696969",
  dodgerblue: "#1e90ff", firebrick: "#b22222", floralwhite: "#fffaf0", forestgreen: "#228b22",
  fuchsia: "#ff00ff", gainsboro: "#dcdcdc", ghostwhite: "#f8f8ff", gold: "#ffd700",
  goldenrod: "#daa520", gray: "#808080", green: "#008000", greenyellow: "#adff2f",
  grey: "#808080", honeydew: "#f0fff0", hotpink: "#ff69b4", indianred: "#cd5c5c",
  indigo: "#4b0082", ivory: "#fffff0", khaki: "#f0e68c", lavender: "#e6e6fa",
  lavenderblush: "#fff0f5", lawngreen: "#7cfc00", lemonchiffon: "#fffacd", lightblue: "#add8e6",
  lightcoral: "#f08080", lightcyan: "#e0ffff", lightgoldenrodyellow: "#fafad2", lightgray: "#d3d3d3",
  lightgreen: "#90ee90", lightgrey: "#d3d3d3", lightpink: "#ffb6c1", lightsalmon: "#ffa07a",
  lightseagreen: "#20b2aa", lightskyblue: "#87cefa", lightslategray: "#778899", lightslategrey: "#778899",
  lightsteelblue: "#b0c4de", lightyellow: "#ffffe0", lime: "#00ff00", limegreen: "#32cd32",
  linen: "#faf0e6", magenta: "#ff00ff", maroon: "#800000", mediumaquamarine: "#66cdaa",
  mediumblue: "#0000cd", mediumorchid: "#ba55d3", mediumpurple: "#9370db", mediumseagreen: "#3cb371",
  mediumslateblue: "#7b68ee", mediumspringgreen: "#00fa9a", mediumturquoise: "#48d1cc", mediumvioletred: "#c71585",
  midnightblue: "#191970", mintcream: "#f5fffa", mistyrose: "#ffe4e1", moccasin: "#ffe4b5",
  navajowhite: "#ffdead", navy: "#000080", oldlace: "#fdf5e6", olive: "#808000",
  olivedrab: "#6b8e23", orange: "#ffa500", orangered: "#ff4500", orchid: "#da70d6",
  palegoldenrod: "#eee8aa", palegreen: "#98fb98", paleturquoise: "#afeeee", palevioletred: "#db7093",
  papayawhip: "#ffefd5", peachpuff: "#ffdab9", peru: "#cd853f", pink: "#ffc0cb",
  plum: "#dda0dd", powderblue: "#b0e0e6", purple: "#800080", rebeccapurple: "#663399",
  red: "#ff0000", rosybrown: "#bc8f8f", royalblue: "#4169e1", saddlebrown: "#8b4513",
  salmon: "#fa8072", sandybrown: "#f4a460", seagreen: "#2e8b57", seashell: "#fff5ee",
  sienna: "#a0522d", silver: "#c0c0c0", skyblue: "#87ceeb", slateblue: "#6a5acd",
  slategray: "#708090", slategrey: "#708090", snow: "#fffafa", springgreen: "#00ff7f",
  steelblue: "#4682b4", tan: "#d2b48c", teal: "#008080", thistle: "#d8bfd8",
  tomato: "#ff6347", turquoise: "#40e0d0", violet: "#ee82ee", wheat: "#f5deb3",
  white: "#ffffff", whitesmoke: "#f5f5f5", yellow: "#ffff00", yellowgreen: "#9acd32",
};
const NAMED_COLORS = new Set([...Object.keys(NAMED_COLOR_HEX), "transparent", "currentcolor"]);

const GENERIC_FONTS = new Set([
  "system-ui", "sans-serif", "serif", "monospace", "ui-sans-serif", "ui-serif", "ui-monospace",
]);

const PROPERTY_KEYWORDS = new Map<string, Set<string>>([
  ["display", new Set(["block", "inline", "inline-block", "flex", "inline-flex", "grid", "inline-grid", "table", "table-row", "table-cell", "list-item"])],
  ["box-sizing", new Set(["border-box", "content-box"])],
  ["position", new Set(["static", "relative", "absolute"])],
  ["overflow", new Set(["visible", "hidden", "clip"])],
  ["overflow-x", new Set(["visible", "hidden", "clip"])],
  ["overflow-y", new Set(["visible", "hidden", "clip"])],
  ["flex-direction", new Set(["row", "row-reverse", "column", "column-reverse"])],
  ["flex-wrap", new Set(["nowrap", "wrap", "wrap-reverse"])],
  ["align-items", new Set(["normal", "stretch", "center", "start", "end", "flex-start", "flex-end", "self-start", "self-end", "baseline"])],
  ["align-self", new Set(["auto", "normal", "stretch", "center", "start", "end", "flex-start", "flex-end", "self-start", "self-end", "baseline"])],
  ["align-content", new Set(["normal", "stretch", "center", "start", "end", "flex-start", "flex-end", "space-between", "space-around", "space-evenly"])],
  ["justify-items", new Set(["normal", "stretch", "center", "start", "end", "flex-start", "flex-end", "self-start", "self-end", "left", "right", "baseline"])],
  ["justify-self", new Set(["auto", "normal", "stretch", "center", "start", "end", "flex-start", "flex-end", "self-start", "self-end", "left", "right", "baseline"])],
  ["justify-content", new Set(["normal", "stretch", "center", "start", "end", "flex-start", "flex-end", "left", "right", "space-between", "space-around", "space-evenly"])],
  ["border-collapse", new Set(["collapse", "separate"])],
  ["table-layout", new Set(["auto", "fixed"])],
  ["font-style", new Set(["normal", "italic", "oblique"])],
  ["text-align", new Set(["left", "right", "center", "justify", "start", "end"])],
  ["text-transform", new Set(["none", "capitalize", "uppercase", "lowercase"])],
  ["white-space", new Set(["normal", "nowrap", "pre", "pre-wrap", "pre-line", "break-spaces"])],
  ["overflow-wrap", new Set(["normal", "break-word", "anywhere"])],
  ["word-break", new Set(["normal", "break-all", "keep-all", "break-word"])],
  ["list-style", new Set(["none", "disc", "circle", "square", "decimal"])],
  ["list-style-type", new Set(["none", "disc", "circle", "square", "decimal"])],
  ["stroke-linecap", new Set(["butt", "round", "square"])],
  ["stroke-linejoin", new Set(["miter", "round", "bevel"])],
  ["fill-rule", new Set(["nonzero", "evenodd"])],
  ["clip-rule", new Set(["nonzero", "evenodd"])],
  ["text-anchor", new Set(["start", "middle", "end"])],
  ["dominant-baseline", new Set(["auto", "middle", "central", "hanging", "alphabetic", "mathematical", "text-bottom", "text-top", "ideographic"])],
]);

const BORDER_STYLE_KEYWORDS = new Set(["none", "hidden", "solid", "dashed", "dotted", "double", "groove", "ridge", "inset", "outset"]);
const BORDER_WIDTH_KEYWORDS = new Set(["thin", "medium", "thick"]);
const FONT_WEIGHT_KEYWORDS = new Set(["normal", "bold", "bolder", "lighter"]);
const SIZE_KEYWORDS = new Set(["auto", "none", "min-content", "max-content", "fit-content"]);
const TEXT_DECORATION_KEYWORDS = new Set(["none", "underline", "overline", "line-through"]);
const VERTICAL_ALIGN_KEYWORDS = new Set(["baseline", "sub", "super", "text-top", "text-bottom", "middle", "top", "bottom"]);
const GRADIENT_DIRS = new Set(["to", "top", "bottom", "left", "right", "circle", "ellipse", "at", "center", "closest-side", "closest-corner", "farthest-side", "farthest-corner"]);
const PRESERVE_ASPECT_ALIGN = new Set(["none", "xMinYMin", "xMidYMin", "xMaxYMin", "xMinYMid", "xMidYMid", "xMaxYMid", "xMinYMax", "xMidYMax", "xMaxYMax"]);
const FONT_VARIANT_NUMERIC_KEYWORDS = new Set(["normal", "tabular-nums", "lining-nums", "proportional-nums", "slashed-zero"]);
const GRID_AUTO_FLOW_KEYWORDS = new Set(["row", "column", "dense"]);

const COLOR_PROPS = new Set(["color", "background-color", "border-color", "border-top-color", "border-right-color", "border-bottom-color", "border-left-color", "stop-color"]);
const PAINT_REF_PROPS = new Set(["fill", "stroke"]);
const SVG_URL_REF_PROPS = new Set(["clip-path", "marker-start", "marker-end"]);
const OPACITY_PROPS = new Set(["opacity", "fill-opacity", "stroke-opacity", "stop-opacity"]);
const INSET_PROPS = new Set(["inset", "top", "right", "bottom", "left"]);
const DIM_PROPS = new Set(["width", "height", "min-width", "min-height", "max-width", "max-height"]);
const MARGIN_PROPS = new Set(["margin", "margin-top", "margin-right", "margin-bottom", "margin-left"]);
const PADDING_PROPS = new Set(["padding", "padding-top", "padding-right", "padding-bottom", "padding-left"]);
const GAP_PROPS = new Set(["gap", "row-gap", "column-gap"]);
const RADIUS_PROPS = new Set(["border-radius", "border-top-left-radius", "border-top-right-radius", "border-bottom-right-radius", "border-bottom-left-radius"]);
const BORDER_PROPS = new Set(["border", "border-top", "border-right", "border-bottom", "border-left"]);
const BORDER_WIDTH_PROPS = new Set(["border-width", "border-top-width", "border-right-width", "border-bottom-width", "border-left-width"]);
const BORDER_STYLE_PROPS = new Set(["border-style", "border-top-style", "border-right-style", "border-bottom-style", "border-left-style"]);
const PLACE_PROPS = new Set(["place-items", "place-content"]);
const GRID_TEMPLATE_PROPS = new Set(["grid-template-columns", "grid-template-rows", "grid-auto-rows", "grid-auto-columns"]);
const GRID_SPAN_PROPS = new Set(["grid-column", "grid-row"]);

const ALLOWED_CSS_PROPS = new Set([
  ...PROPERTY_KEYWORDS.keys(),
  ...COLOR_PROPS,
  ...PAINT_REF_PROPS,
  ...SVG_URL_REF_PROPS,
  ...OPACITY_PROPS,
  ...INSET_PROPS,
  ...DIM_PROPS,
  ...MARGIN_PROPS,
  ...PADDING_PROPS,
  ...GAP_PROPS,
  ...RADIUS_PROPS,
  ...BORDER_PROPS,
  ...BORDER_WIDTH_PROPS,
  ...BORDER_STYLE_PROPS,
  ...PLACE_PROPS,
  ...GRID_TEMPLATE_PROPS,
  ...GRID_SPAN_PROPS,
  "grid-auto-flow", "order",
  "background",
  "aspect-ratio",
  "flex", "flex-grow", "flex-shrink", "flex-basis",
  "border-spacing", "vertical-align",
  "font-family", "font-size", "font-weight", "font-variant-numeric", "line-height",
  "letter-spacing", "word-spacing", "text-decoration", "text-decoration-line",
  "stroke-width", "stroke-dasharray", "stroke-dashoffset",
]);

const SVG_ONLY_CSS_PROPS = new Set([
  "fill", "stroke", "stop-color",
  "fill-opacity", "stroke-opacity", "stop-opacity",
  "stroke-width", "stroke-linecap", "stroke-linejoin", "stroke-dasharray", "stroke-dashoffset",
  "fill-rule", "clip-rule", "clip-path", "marker-start", "marker-end",
  "text-anchor", "dominant-baseline",
]);

const PATH_ARITY: Record<string, number> = {
  M: 2, L: 2, H: 1, V: 1, C: 6, S: 4, Q: 4, T: 2, A: 7, Z: 0,
};

interface StyleDecl {
  prop: string;
  value: string;
  hasColorThemeVar: boolean;
  hasLiteralColor: boolean;
  hasUrlRef: boolean;
  hasVar: boolean;
}

interface PassiveText {
  kind: "text";
  text: string;
}

interface PassiveElement {
  kind: "element";
  ns: "html" | "svg";
  tag: string;
  attrs: Array<[name: string, value: string, kind: "plain" | "defId" | "urlRef"]>;
  styles: StyleDecl[];
  children: PassiveNode[];
}

type PassiveNode = PassiveText | PassiveElement;

const ALLOWED_PURIFY_TAGS = [
  ...HTML_TAGS,
  ...SVG_TAGS,
  ...[...SVG_TAGS].map((tag) => tag.toLowerCase()),
];

const ALLOWED_PURIFY_ATTR = [
  "class", "style", "lang", "dir",
  "start", "value", "colspan", "rowspan", "span", "scope",
  "id",
  ...[...SVG_ATTR_CANONICAL.values()],
  ...[...SVG_ATTR_CANONICAL.keys()],
];

let visualPurifier: Purifier | null = null;
let slidePurifier: Purifier | null = null;
let instanceCounter = 0;

function getPurifier(profile: StaticFragmentProfile): Purifier {
  if (profile === "visual") {
    visualPurifier ??= DOMPurify(window);
    return visualPurifier;
  }
  slidePurifier ??= DOMPurify(window);
  return slidePurifier;
}

function checkInputBounds(source: string): void {
  if (source.length > MAX_BYTES) throw new Error(`Visual exceeds ${MAX_BYTES} bytes.`);
  const bytes = new TextEncoder().encode(source).length;
  if (bytes > MAX_BYTES) throw new Error(`Visual exceeds ${MAX_BYTES} bytes.`);
  let scalars = 0;
  for (const _ of source) {
    if (++scalars > MAX_SCALARS) throw new Error(`Visual exceeds ${MAX_SCALARS} characters.`);
  }
}

function significantTokens(tokens: CSSToken[]): CSSToken[] {
  return tokens.filter((t) => !isTokenWhiteSpaceOrComment(t) && t[0] !== TokenType.EOF);
}

function tokenHasEscape(token: CSSToken): boolean {
  return HAS_ESCAPE_RE.test(token[1]);
}

function checkTokenBudget(tokens: CSSToken[]): void {
  if (tokens.length > MAX_CSS_TOKENS) throw new Error(`CSS exceeds ${MAX_CSS_TOKENS} tokens.`);
  let depth = 0;
  for (const token of tokens) {
    const kind = token[0];
    if (kind === TokenType.BadString || kind === TokenType.BadURL) throw new Error("Malformed CSS string or URL.");
    if (kind === TokenType.Function || kind === TokenType.OpenParen) {
      if (++depth > MAX_FN_DEPTH) throw new Error("CSS function nesting exceeds limit.");
    } else if (kind === TokenType.CloseParen) {
      if (--depth < 0) throw new Error("Unbalanced CSS parenthesis.");
    }
  }
  if (depth !== 0) throw new Error("Unbalanced CSS parenthesis.");
}

function parseFiniteNumber(raw: string): number {
  if (!NUMBER_RE.test(raw)) return NaN;
  const n = Number(raw);
  return Number.isFinite(n) ? n : NaN;
}

function isAllowedColorVar(name: string, profile: StaticFragmentProfile): boolean {
  return profile === "visual" ? Object.hasOwn(VISUAL_PALETTE_VAR_MAP, name) : SLIDE_COLOR_TOKENS.has(name);
}

function isAllowedFontVar(name: string, profile: StaticFragmentProfile): boolean {
  return profile === "visual" ? Object.hasOwn(VISUAL_FONT_VAR_MAP, name) : SLIDE_FONT_TOKENS.has(name);
}

function isLiteralPaintColor(value: string): boolean {
  const lower = value.trim().toLowerCase();
  return Boolean(lower) && lower !== "transparent" && lower !== "currentcolor" && lower !== "none" && !lower.includes("var(");
}

function parseVarParts(tokens: CSSToken[], start: number): { name: string; fallback: CSSToken[] | null; end: number } | null {
  const fn = tokens[start];
  if (!fn || fn[0] !== TokenType.Function || fn[4].value.toLowerCase() !== "var" || tokenHasEscape(fn)) return null;
  const end = closingParen(tokens, start);
  const inner = significantTokens(tokens.slice(start + 1, end));
  if (!inner.length) return null;
  const ident = inner[0]!;
  if (ident[0] !== TokenType.Ident || tokenHasEscape(ident)) return null;
  const name = ident[4].value;
  if (!name.startsWith("--")) return null;
  if (inner.length === 1) return { name, fallback: null, end };
  if (inner[1]![0] !== TokenType.Comma || inner.length < 3) return null;
  return { name, fallback: inner.slice(2), end };
}

function validateColorTokens(
  tokens: CSSToken[],
  start: number,
  profile: StaticFragmentProfile,
): { value: string; end: number; hasColorThemeVar: boolean; hasLiteralColor: boolean } | null {
  const token = tokens[start];
  if (!token) return null;
  if (token[0] === TokenType.Hash && HEX_COLOR_RE.test(token[1])) {
    const val = token[1].toLowerCase();
    return { value: val, end: start, hasColorThemeVar: false, hasLiteralColor: true };
  }
  if (token[0] === TokenType.Ident && !tokenHasEscape(token)) {
    const lower = token[4].value.toLowerCase();
    if (NAMED_COLORS.has(lower)) {
      return { value: token[4].value, end: start, hasColorThemeVar: false, hasLiteralColor: isLiteralPaintColor(lower) };
    }
    return null;
  }
  if (token[0] === TokenType.Function && !tokenHasEscape(token)) {
    const name = token[4].value.toLowerCase();
    if (name === "var") {
      const v = parseVarParts(tokens, start);
      if (!v) return null;
      if (isAllowedColorVar(v.name, profile)) {
        return { value: `var(${v.name})`, end: v.end, hasColorThemeVar: true, hasLiteralColor: false };
      }
      if (v.fallback) {
        const fb = validateColorTokens(v.fallback, 0, profile);
        if (fb && fb.end === v.fallback.length - 1) {
          return { value: fb.value, end: v.end, hasColorThemeVar: fb.hasColorThemeVar, hasLiteralColor: fb.hasLiteralColor };
        }
      }
      return null;
    }
    if (name === "rgb" || name === "rgba" || name === "hsl" || name === "hsla") {
      const end = closingParen(tokens, start);
      const args = significantTokens(tokens.slice(start + 1, end));
      if (!args.length) return null;
      const parts: string[] = [];
      for (const arg of args) {
        const k = arg[0];
        if (k === TokenType.Number || k === TokenType.Percentage) {
          if (!Number.isFinite(arg[4].value)) return null;
          parts.push(arg[1]);
        } else if (k === TokenType.Comma || (k === TokenType.Delim && arg[4].value === "/")) {
          parts.push(arg[1]);
        } else {
          return null;
        }
      }
      return { value: `${name}(${parts.join(" ")})`, end, hasColorThemeVar: false, hasLiteralColor: true };
    }
  }
  return null;
}

function validateLengthToken(
  token: CSSToken,
  options: { allowNegative?: boolean; allowPercent?: boolean; allowFr?: boolean; maxAbs?: number; maxPct?: number } = {},
): string | null {
  const { allowNegative = false, allowPercent = true, allowFr = false, maxAbs = MAX_ABS_LENGTH, maxPct = MAX_PERCENT } = options;
  if (token[0] === TokenType.Number) return token[4].value === 0 ? "0" : null;
  if (token[0] === TokenType.Percentage) {
    if (!allowPercent) return null;
    const v = token[4].value;
    if (!Number.isFinite(v) || (!allowNegative && v < 0) || Math.abs(v) > maxPct) return null;
    return token[1];
  }
  if (token[0] === TokenType.Dimension && !tokenHasEscape(token)) {
    const unit = token[4].unit.toLowerCase();
    const v = token[4].value;
    if (!Number.isFinite(v) || (!allowNegative && v < 0)) return null;
    if (unit === "fr") return allowFr && v >= 0 && v <= MAX_GRID_SPAN ? `${v}fr` : null;
    if (unit === "px" || unit === "em" || unit === "rem") {
      const approxPx = unit === "px" ? Math.abs(v) : Math.abs(v) * 16;
      if (approxPx > maxAbs) return null;
      return `${v}${unit}`;
    }
  }
  return null;
}

function validateSvgUnitLength(token: CSSToken, allowNegative = true): string | null {
  if (token[0] === TokenType.Number) {
    const v = token[4].value;
    if (!Number.isFinite(v) || (!allowNegative && v < 0) || Math.abs(v) > MAX_ABS_LENGTH) return null;
    return String(v);
  }
  return validateLengthToken(token, { allowNegative, allowPercent: true });
}

function validateSvgGeomLength(raw: string, allowNegative = false): string | null {
  const trimmed = raw.trim();
  if (NUMBER_RE.test(trimmed)) {
    const v = Number(trimmed);
    return Number.isFinite(v) && (allowNegative || v >= 0) && Math.abs(v) <= MAX_ABS_LENGTH * 10 ? trimmed : null;
  }
  const tokens = significantTokens(tokenize({ css: trimmed }));
  if (tokens.length !== 1) return null;
  return validateLengthToken(tokens[0]!, { allowNegative, allowPercent: true, maxPct: 200 });
}

function validateGradient(
  tokens: CSSToken[],
  start: number,
  profile: StaticFragmentProfile,
): { value: string; end: number; hasColorThemeVar: boolean; hasLiteralColor: boolean } | null {
  const fn = tokens[start];
  if (!fn || fn[0] !== TokenType.Function || tokenHasEscape(fn)) return null;
  const name = fn[4].value.toLowerCase();
  if (name !== "linear-gradient" && name !== "radial-gradient") return null;
  const end = closingParen(tokens, start);
  const inner = significantTokens(tokens.slice(start + 1, end));
  const groups: CSSToken[][] = [[]];
  for (let i = 0; i < inner.length; i++) {
    const t = inner[i]!;
    if (t[0] === TokenType.Comma) { groups.push([]); continue; }
    if (t[0] === TokenType.Function || t[0] === TokenType.OpenParen) {
      const close = closingParen(inner, i);
      groups[groups.length - 1]!.push(...inner.slice(i, close + 1));
      i = close;
      continue;
    }
    groups[groups.length - 1]!.push(t);
  }
  if (groups.length < 2 || groups.length > MAX_GRADIENT_STOPS + 1) return null;
  const outParts: string[] = [];
  let hasColorThemeVar = false;
  let hasLiteralColor = false;
  let stopStart = 0;
  const first = groups[0]!;
  if (!validateColorTokens(first, 0, profile)) {
    const dirParts: string[] = [];
    for (const tok of first) {
      if (tok[0] === TokenType.Ident && !tokenHasEscape(tok) && GRADIENT_DIRS.has(tok[4].value.toLowerCase())) {
        dirParts.push(tok[4].value.toLowerCase());
      } else if (tok[0] === TokenType.Dimension && tok[4].unit.toLowerCase() === "deg" && Number.isFinite(tok[4].value) && Math.abs(tok[4].value) <= 3600) {
        dirParts.push(`${tok[4].value}deg`);
      } else {
        const len = validateLengthToken(tok, { allowNegative: true, allowPercent: true });
        if (!len) return null;
        dirParts.push(len);
      }
    }
    if (!dirParts.length) return null;
    outParts.push(dirParts.join(" "));
    stopStart = 1;
  }
  const stopCount = groups.length - stopStart;
  if (stopCount < 2 || stopCount > MAX_GRADIENT_STOPS) return null;
  for (let g = stopStart; g < groups.length; g++) {
    const seg = groups[g]!;
    const col = validateColorTokens(seg, 0, profile);
    if (!col) return null;
    if (col.hasColorThemeVar) hasColorThemeVar = true;
    if (col.hasLiteralColor) hasLiteralColor = true;
    const stopParts = [col.value];
    for (let k = col.end + 1; k < seg.length; k++) {
      const len = validateLengthToken(seg[k]!, { allowNegative: true, allowPercent: true });
      if (!len) return null;
      stopParts.push(len);
    }
    outParts.push(stopParts.join(" "));
  }
  return { value: `${name}(${outParts.join(", ")})`, end, hasColorThemeVar, hasLiteralColor };
}

function validateGridTrackTokens(tokens: CSSToken[]): { value: string; count: number } | null {
  const out: string[] = [];
  let totalTracks = 0;
  for (let i = 0; i < tokens.length; i++) {
    const t = tokens[i]!;
    if (t[0] === TokenType.Ident && !tokenHasEscape(t)) {
      const lower = t[4].value.toLowerCase();
      if (SIZE_KEYWORDS.has(lower) && lower !== "none") {
        out.push(lower);
        totalTracks += 1;
        continue;
      }
      return null;
    }
    const len = validateLengthToken(t, { allowNegative: false, allowPercent: true, allowFr: true });
    if (len) {
      out.push(len);
      totalTracks += 1;
      continue;
    }
    if (t[0] === TokenType.Function && !tokenHasEscape(t)) {
      const name = t[4].value.toLowerCase();
      const end = closingParen(tokens, i);
      const inner = significantTokens(tokens.slice(i + 1, end));
      if (name === "minmax") {
        const comma = inner.findIndex((p) => p[0] === TokenType.Comma);
        if (comma !== 1 || inner.length !== 3) return null;
        const a = validateGridTrackTokens([inner[0]!]);
        const b = validateGridTrackTokens([inner[2]!]);
        if (!a || !b) return null;
        out.push(`minmax(${a.value}, ${b.value})`);
        totalTracks += 1;
        i = end;
        continue;
      }
      if (name === "repeat") {
        const comma = inner.findIndex((p) => p[0] === TokenType.Comma);
        if (comma !== 1 || inner.length < 3) return null;
        const countTok = inner[0]!;
        if (countTok[0] !== TokenType.Number || !Number.isInteger(countTok[4].value) || countTok[4].value < 1 || countTok[4].value > MAX_GRID_SPAN) {
          return null;
        }
        const trackList = inner.slice(comma + 1);
        if (trackList.some((p) => p[0] === TokenType.Function && p[4].value.toLowerCase() === "repeat")) return null;
        const tracks = validateGridTrackTokens(trackList);
        if (!tracks) return null;
        const expanded = countTok[4].value * tracks.count;
        totalTracks += expanded;
        if (totalTracks > MAX_GRID_SPAN) return null;
        out.push(`repeat(${countTok[4].value}, ${tracks.value})`);
        i = end;
        continue;
      }
      if (name === "fit-content" && inner.length === 1) {
        const arg = validateLengthToken(inner[0]!, { allowNegative: false, allowPercent: true });
        if (!arg) return null;
        out.push(`fit-content(${arg})`);
        totalTracks += 1;
        i = end;
        continue;
      }
      return null;
    }
    return null;
  }
  if (!out.length || totalTracks > MAX_GRID_SPAN) return null;
  return { value: out.join(" "), count: totalTracks };
}

function validateSvgLocalUrlValue(rawValue: string): { id: string; value: string } | null {
  const tokens = significantTokens(tokenize({ css: rawValue }));
  if (tokens.length === 1 && tokens[0]![0] === TokenType.URL) {
    const raw = tokens[0]![4].value.trim();
    if (!raw.startsWith("#")) return null;
    const id = raw.slice(1);
    return IDENT_RE.test(id) ? { id, value: `url(#${id})` } : null;
  }
  if (tokens.length >= 2 && tokens[0]![0] === TokenType.Function && !tokenHasEscape(tokens[0]!) && tokens[0]![4].value.toLowerCase() === "url") {
    const end = closingParen(tokens, 0);
    if (end !== tokens.length - 1) return null;
    const args = significantTokens(tokens.slice(1, end));
    if (args.length === 1 && args[0]![0] === TokenType.String) {
      const target = args[0]![4].value.trim();
      if (target.startsWith("#") && IDENT_RE.test(target.slice(1))) {
        const id = target.slice(1);
        return { id, value: `url(#${id})` };
      }
    }
  }
  return null;
}

function validateFontFamilyList(tokens: CSSToken[], profile: StaticFragmentProfile): { families: string[]; hasVar: boolean } {
  const families: string[] = [];
  let hasVar = false;
  for (let i = 0; i < tokens.length; i++) {
    const tok = tokens[i]!;
    if (tok[0] === TokenType.Comma) continue;
    if (tok[0] === TokenType.Ident && !tokenHasEscape(tok)) {
      const lower = tok[4].value.toLowerCase();
      if (GENERIC_FONTS.has(lower)) families.push(lower);
      // Skip unrecognized named font families (keep approved tokens/generics).
      continue;
    }
    if (tok[0] === TokenType.String) {
      // Skip quoted arbitrary font family names rather than dropping approved fallbacks.
      continue;
    }
    if (tok[0] === TokenType.Function && tok[4].value.toLowerCase() === "var") {
      const v = parseVarParts(tokens, i);
      if (v) {
        if (isAllowedFontVar(v.name, profile)) {
          hasVar = true;
          families.push(`var(${v.name})`);
        } else if (v.fallback) {
          const fb = validateFontFamilyList(v.fallback, profile);
          families.push(...fb.families);
          if (fb.hasVar) hasVar = true;
        }
        i = v.end;
      }
      continue;
    }
    return { families: [], hasVar: false };
  }
  return { families, hasVar };
}

function validatePropertyValue(
  prop: string,
  rawTokens: CSSToken[],
  profile: StaticFragmentProfile,
  inSvg: boolean,
): StyleDecl | null {
  if (!ALLOWED_CSS_PROPS.has(prop)) return null;
  if (SVG_ONLY_CSS_PROPS.has(prop) && !inSvg) return null;
  const tokens = significantTokens(rawTokens);
  if (!tokens.length) return null;

  for (const tok of tokens) {
    if (tok[0] === TokenType.BadString || tok[0] === TokenType.BadURL) return null;
    if (tok[0] === TokenType.Delim && tok[4].value === "!") return null;
    if (CONTROL_CHAR_RE.test(tok[1])) return null;
    if ((tok[0] === TokenType.Ident || tok[0] === TokenType.Function || tok[0] === TokenType.AtKeyword) && tokenHasEscape(tok)) return null;
    if (tok[0] === TokenType.Ident && CSS_WIDE_KEYWORDS.has(tok[4].value.toLowerCase())) return null;
  }

  let hasColorThemeVar = false;
  let hasLiteralColor = false;
  let hasUrlRef = false;
  let hasVar = false;
  const finish = (value: string): StyleDecl => ({ prop, value, hasColorThemeVar, hasLiteralColor, hasUrlRef, hasVar });

  const kw = PROPERTY_KEYWORDS.get(prop);
  if (kw) {
    if (tokens.length !== 1 || tokens[0]![0] !== TokenType.Ident) return null;
    const lower = tokens[0]![4].value.toLowerCase();
    return kw.has(lower) ? finish(lower) : null;
  }

  if (COLOR_PROPS.has(prop)) {
    const col = validateColorTokens(tokens, 0, profile);
    if (!col || col.end !== tokens.length - 1) return null;
    hasColorThemeVar = col.hasColorThemeVar;
    hasLiteralColor = col.hasLiteralColor;
    hasVar = col.hasColorThemeVar;
    return finish(col.value);
  }

  if (PAINT_REF_PROPS.has(prop)) {
    if (tokens.length === 1 && tokens[0]![0] === TokenType.Ident && tokens[0]![4].value.toLowerCase() === "none") {
      return finish("none");
    }
    const localRef = validateSvgLocalUrlValue(tokens.map((t) => t[1]).join(" "));
    if (localRef) {
      hasUrlRef = true;
      return finish(localRef.value);
    }
    const col = validateColorTokens(tokens, 0, profile);
    if (!col || col.end !== tokens.length - 1) return null;
    hasColorThemeVar = col.hasColorThemeVar;
    hasLiteralColor = col.hasLiteralColor;
    hasVar = col.hasColorThemeVar;
    return finish(col.value);
  }

  if (SVG_URL_REF_PROPS.has(prop)) {
    if (tokens.length === 1 && tokens[0]![0] === TokenType.Ident && tokens[0]![4].value.toLowerCase() === "none") {
      return finish("none");
    }
    const localRef = validateSvgLocalUrlValue(tokens.map((t) => t[1]).join(" "));
    if (!localRef) return null;
    hasUrlRef = true;
    return finish(localRef.value);
  }

  if (OPACITY_PROPS.has(prop)) {
    if (tokens.length !== 1 || tokens[0]![0] !== TokenType.Number) return null;
    const v = tokens[0]![4].value;
    return Number.isFinite(v) && v >= 0 && v <= 1 ? finish(String(v)) : null;
  }

  if (prop === "background") {
    const grad = validateGradient(tokens, 0, profile);
    if (grad && grad.end === tokens.length - 1) {
      hasColorThemeVar = grad.hasColorThemeVar;
      hasLiteralColor = grad.hasLiteralColor;
      hasVar = grad.hasColorThemeVar;
      return finish(grad.value);
    }
    const col = validateColorTokens(tokens, 0, profile);
    if (col && col.end === tokens.length - 1) {
      hasColorThemeVar = col.hasColorThemeVar;
      hasLiteralColor = col.hasLiteralColor;
      hasVar = col.hasColorThemeVar;
      return finish(col.value);
    }
    return null;
  }

  if (INSET_PROPS.has(prop) || MARGIN_PROPS.has(prop)) {
    const maxParts = prop === "inset" || prop === "margin" ? 4 : 1;
    if (tokens.length > maxParts) return null;
    const parts: string[] = [];
    for (const tok of tokens) {
      if (tok[0] === TokenType.Ident && tok[4].value.toLowerCase() === "auto") { parts.push("auto"); continue; }
      const len = validateLengthToken(tok, { allowNegative: true, allowPercent: true });
      if (!len) return null;
      parts.push(len);
    }
    return finish(parts.join(" "));
  }

  if (PADDING_PROPS.has(prop) || GAP_PROPS.has(prop)) {
    const maxParts = prop === "padding" ? 4 : prop === "gap" ? 2 : 1;
    if (tokens.length > maxParts) return null;
    const parts: string[] = [];
    for (const tok of tokens) {
      const len = validateLengthToken(tok, { allowNegative: false, allowPercent: true });
      if (!len) return null;
      parts.push(len);
    }
    return finish(parts.join(" "));
  }

  if (DIM_PROPS.has(prop)) {
    if (tokens.length !== 1) return null;
    const tok = tokens[0]!;
    if (tok[0] === TokenType.Ident && SIZE_KEYWORDS.has(tok[4].value.toLowerCase())) {
      return finish(tok[4].value.toLowerCase());
    }
    const len = validateLengthToken(tok, { allowNegative: false, allowPercent: true });
    return len ? finish(len) : null;
  }

  if (prop === "aspect-ratio") {
    if (tokens.length === 1 && tokens[0]![0] === TokenType.Number && tokens[0]![4].value > 0 && tokens[0]![4].value <= 100) {
      return finish(String(tokens[0]![4].value));
    }
    if (tokens.length === 3 && tokens[0]![0] === TokenType.Number && tokens[1]![0] === TokenType.Delim && tokens[1]![4].value === "/" && tokens[2]![0] === TokenType.Number) {
      const a = tokens[0]![4].value;
      const b = tokens[2]![4].value;
      if (a > 0 && b > 0 && a <= 1000 && b <= 1000) return finish(`${a} / ${b}`);
    }
    return null;
  }

  if (prop === "flex") {
    if (tokens.length === 1 && tokens[0]![0] === TokenType.Ident && (tokens[0]![4].value.toLowerCase() === "none" || tokens[0]![4].value.toLowerCase() === "auto")) {
      return finish(tokens[0]![4].value.toLowerCase());
    }
    if (tokens.length > 3) return null;
    const parts: string[] = [];
    for (const tok of tokens) {
      if (tok[0] === TokenType.Number && Number.isFinite(tok[4].value) && tok[4].value >= 0 && tok[4].value <= 100) {
        parts.push(String(tok[4].value));
      } else if (tok[0] === TokenType.Ident && SIZE_KEYWORDS.has(tok[4].value.toLowerCase())) {
        parts.push(tok[4].value.toLowerCase());
      } else {
        const len = validateLengthToken(tok, { allowNegative: false, allowPercent: true });
        if (!len) return null;
        parts.push(len);
      }
    }
    return finish(parts.join(" "));
  }

  if (prop === "flex-grow" || prop === "flex-shrink") {
    if (tokens.length !== 1 || tokens[0]![0] !== TokenType.Number) return null;
    const v = tokens[0]![4].value;
    return Number.isFinite(v) && v >= 0 && v <= 100 ? finish(String(v)) : null;
  }

  if (prop === "flex-basis") {
    if (tokens.length !== 1) return null;
    const tok = tokens[0]!;
    if (tok[0] === TokenType.Ident && SIZE_KEYWORDS.has(tok[4].value.toLowerCase())) return finish(tok[4].value.toLowerCase());
    const len = validateLengthToken(tok, { allowNegative: false, allowPercent: true });
    return len ? finish(len) : null;
  }

  if (PLACE_PROPS.has(prop)) {
    const allowed = prop === "place-items" ? PROPERTY_KEYWORDS.get("align-items")! : PROPERTY_KEYWORDS.get("align-content")!;
    if (tokens.length < 1 || tokens.length > 2) return null;
    const parts: string[] = [];
    for (const tok of tokens) {
      if (tok[0] !== TokenType.Ident || !allowed.has(tok[4].value.toLowerCase())) return null;
      parts.push(tok[4].value.toLowerCase());
    }
    return finish(parts.join(" "));
  }

  if (GRID_TEMPLATE_PROPS.has(prop)) {
    const result = validateGridTrackTokens(tokens);
    return result ? finish(result.value) : null;
  }

  if (prop === "grid-auto-flow") {
    if (tokens.length < 1 || tokens.length > 2) return null;
    const parts: string[] = [];
    for (const tok of tokens) {
      if (tok[0] !== TokenType.Ident) return null;
      const lower = tok[4].value.toLowerCase();
      if (!GRID_AUTO_FLOW_KEYWORDS.has(lower)) return null;
      parts.push(lower);
    }
    if (parts.length === 2 && (parts[0] === "dense" || parts[1] !== "dense")) return null;
    return finish(parts.join(" "));
  }

  if (prop === "order") {
    if (tokens.length !== 1 || tokens[0]![0] !== TokenType.Number) return null;
    const v = tokens[0]![4].value;
    return Number.isInteger(v) && v >= -64 && v <= 64 ? finish(String(v)) : null;
  }

  if (GRID_SPAN_PROPS.has(prop)) {
    const parts: string[] = [];
    for (const tok of tokens) {
      if (tok[0] === TokenType.Ident && (tok[4].value.toLowerCase() === "span" || tok[4].value.toLowerCase() === "auto")) {
        parts.push(tok[4].value.toLowerCase());
      } else if (tok[0] === TokenType.Delim && tok[4].value === "/") {
        parts.push("/");
      } else if (tok[0] === TokenType.Number && Number.isInteger(tok[4].value) && Math.abs(tok[4].value) >= 1 && Math.abs(tok[4].value) <= MAX_GRID_SPAN) {
        parts.push(String(tok[4].value));
      } else {
        return null;
      }
    }
    return parts.length ? finish(parts.join(" ")) : null;
  }

  if (BORDER_PROPS.has(prop)) {
    if (tokens.length === 1 && tokens[0]![0] === TokenType.Ident && tokens[0]![4].value.toLowerCase() === "none") {
      return finish("none");
    }
    const parts: string[] = [];
    for (let i = 0; i < tokens.length; i++) {
      const tok = tokens[i]!;
      const col = validateColorTokens(tokens, i, profile);
      if (col) {
        if (col.hasColorThemeVar) { hasColorThemeVar = true; hasVar = true; }
        if (col.hasLiteralColor) hasLiteralColor = true;
        parts.push(col.value);
        i = col.end;
        continue;
      }
      if (tok[0] === TokenType.Ident && (BORDER_STYLE_KEYWORDS.has(tok[4].value.toLowerCase()) || BORDER_WIDTH_KEYWORDS.has(tok[4].value.toLowerCase()))) {
        parts.push(tok[4].value.toLowerCase());
        continue;
      }
      const len = validateLengthToken(tok, { allowNegative: false, allowPercent: false, maxAbs: 64 });
      if (len) { parts.push(len); continue; }
      return null;
    }
    return parts.length ? finish(parts.join(" ")) : null;
  }

  if (BORDER_WIDTH_PROPS.has(prop)) {
    const maxParts = prop === "border-width" ? 4 : 1;
    if (tokens.length > maxParts) return null;
    const parts: string[] = [];
    for (const tok of tokens) {
      if (tok[0] === TokenType.Ident && BORDER_WIDTH_KEYWORDS.has(tok[4].value.toLowerCase())) { parts.push(tok[4].value.toLowerCase()); continue; }
      const len = validateLengthToken(tok, { allowNegative: false, allowPercent: false, maxAbs: 64 });
      if (!len) return null;
      parts.push(len);
    }
    return finish(parts.join(" "));
  }

  if (BORDER_STYLE_PROPS.has(prop)) {
    const maxParts = prop === "border-style" ? 4 : 1;
    if (tokens.length > maxParts) return null;
    const parts: string[] = [];
    for (const tok of tokens) {
      if (tok[0] !== TokenType.Ident || !BORDER_STYLE_KEYWORDS.has(tok[4].value.toLowerCase())) return null;
      parts.push(tok[4].value.toLowerCase());
    }
    return finish(parts.join(" "));
  }

  if (RADIUS_PROPS.has(prop)) {
    const maxParts = prop === "border-radius" ? 9 : 2;
    if (tokens.length > maxParts) return null;
    const parts: string[] = [];
    for (const tok of tokens) {
      if (prop === "border-radius" && tok[0] === TokenType.Delim && tok[4].value === "/") { parts.push("/"); continue; }
      const len = validateLengthToken(tok, { allowNegative: false, allowPercent: true, maxAbs: 512 });
      if (!len) return null;
      parts.push(len);
    }
    return finish(parts.join(" "));
  }

  if (prop === "border-spacing") {
    if (tokens.length < 1 || tokens.length > 2) return null;
    const parts: string[] = [];
    for (const tok of tokens) {
      const len = validateLengthToken(tok, { allowNegative: false, allowPercent: false, maxAbs: 128 });
      if (!len) return null;
      parts.push(len);
    }
    return finish(parts.join(" "));
  }

  if (prop === "vertical-align") {
    if (tokens.length !== 1) return null;
    const tok = tokens[0]!;
    if (tok[0] === TokenType.Ident && VERTICAL_ALIGN_KEYWORDS.has(tok[4].value.toLowerCase())) return finish(tok[4].value.toLowerCase());
    const len = validateLengthToken(tok, { allowNegative: true, allowPercent: true, maxAbs: 256 });
    return len ? finish(len) : null;
  }

  if (prop === "font-family") {
    const { families, hasVar: fv } = validateFontFamilyList(tokens, profile);
    hasVar = fv; // Font tokens do NOT set hasColorThemeVar.
    return families.length ? finish(families.join(", ")) : null;
  }

  if (prop === "font-size") {
    if (tokens.length !== 1) return null;
    const tok = tokens[0]!;
    if (inSvg && tok[0] === TokenType.Number && tok[4].value > 0 && tok[4].value <= MAX_FONT_SIZE_PX) {
      return finish(`${tok[4].value}px`);
    }
    const len = validateLengthToken(tok, { allowNegative: false, allowPercent: true, maxAbs: MAX_FONT_SIZE_PX, maxPct: 200 });
    return len ? finish(len) : null;
  }

  if (prop === "font-weight") {
    if (profile === "slide" && tokens[0]![0] === TokenType.Function && tokens[0]![4].value.toLowerCase() === "var") {
      const v = parseVarParts(tokens, 0);
      if (!v || v.end !== tokens.length - 1) return null;
      if (v.name === "--head-weight") {
        hasVar = true;
        return finish("var(--head-weight)");
      }
      if (v.fallback) {
        const fb = validatePropertyValue("font-weight", v.fallback, profile, inSvg);
        return fb;
      }
      return null;
    }
    if (tokens.length !== 1) return null;
    const tok = tokens[0]!;
    if (tok[0] === TokenType.Ident && FONT_WEIGHT_KEYWORDS.has(tok[4].value.toLowerCase())) return finish(tok[4].value.toLowerCase());
    if (tok[0] === TokenType.Number && tok[4].value >= 1 && tok[4].value <= 1000) return finish(String(tok[4].value));
    return null;
  }

  if (prop === "font-variant-numeric") {
    const parts: string[] = [];
    for (const tok of tokens) {
      if (tok[0] !== TokenType.Ident || !FONT_VARIANT_NUMERIC_KEYWORDS.has(tok[4].value.toLowerCase())) return null;
      parts.push(tok[4].value.toLowerCase());
    }
    return parts.length ? finish(parts.join(" ")) : null;
  }

  if (prop === "line-height") {
    if (tokens.length !== 1) return null;
    const tok = tokens[0]!;
    if (tok[0] === TokenType.Ident && tok[4].value.toLowerCase() === "normal") return finish("normal");
    if (tok[0] === TokenType.Number && tok[4].value >= 0 && tok[4].value <= 10) return finish(String(tok[4].value));
    const len = validateLengthToken(tok, { allowNegative: false, allowPercent: true, maxAbs: MAX_LINE_HEIGHT_PX, maxPct: 300 });
    return len ? finish(len) : null;
  }

  if (prop === "letter-spacing" || prop === "word-spacing") {
    if (tokens.length !== 1) return null;
    const tok = tokens[0]!;
    if (tok[0] === TokenType.Ident && tok[4].value.toLowerCase() === "normal") return finish("normal");
    if (inSvg && tok[0] === TokenType.Number && Math.abs(tok[4].value) <= 64) return finish(`${tok[4].value}px`);
    const len = validateLengthToken(tok, { allowNegative: true, allowPercent: false, maxAbs: 64 });
    return len ? finish(len) : null;
  }

  if (prop === "text-decoration" || prop === "text-decoration-line") {
    const parts: string[] = [];
    for (const tok of tokens) {
      if (tok[0] !== TokenType.Ident || !TEXT_DECORATION_KEYWORDS.has(tok[4].value.toLowerCase())) return null;
      parts.push(tok[4].value.toLowerCase());
    }
    return parts.length ? finish(parts.join(" ")) : null;
  }

  if (prop === "stroke-width" || prop === "stroke-dashoffset") {
    if (tokens.length !== 1) return null;
    const len = validateSvgUnitLength(tokens[0]!, prop === "stroke-dashoffset");
    return len ? finish(len) : null;
  }

  if (prop === "stroke-dasharray") {
    if (tokens.length === 1 && tokens[0]![0] === TokenType.Ident && tokens[0]![4].value.toLowerCase() === "none") return finish("none");
    const parts: string[] = [];
    for (const tok of tokens) {
      if (tok[0] === TokenType.Comma) continue;
      const len = validateSvgUnitLength(tok, false);
      if (!len) return null;
      parts.push(len);
      if (parts.length > 64) return null;
    }
    return parts.length ? finish(parts.join(" ")) : null;
  }

  return null;
}

function parseDeclarationsFromTokens(tokens: CSSToken[], profile: StaticFragmentProfile, inSvg: boolean): StyleDecl[] {
  const decls: StyleDecl[] = [];
  let start = 0;
  const flush = (end: number) => {
    const slice = significantTokens(tokens.slice(start, end));
    if (!slice.length) return;
    const colon = slice.findIndex((t) => t[0] === TokenType.Colon);
    if (colon !== 1) return;
    const propTok = slice[0]!;
    if (propTok[0] !== TokenType.Ident || tokenHasEscape(propTok)) return;
    const prop = propTok[4].value.toLowerCase();
    if (prop.startsWith("-") || !ALLOWED_CSS_PROPS.has(prop)) return;
    const validated = validatePropertyValue(prop, slice.slice(2), profile, inSvg);
    if (validated) decls.push(validated);
  };

  let depth = 0;
  for (let i = 0; i < tokens.length; i++) {
    const kind = tokens[i]![0];
    if (kind === TokenType.Function || kind === TokenType.OpenParen) depth++;
    else if (kind === TokenType.CloseParen) depth--;
    else if (kind === TokenType.Semicolon && depth === 0) {
      flush(i);
      start = i + 1;
    }
  }
  flush(tokens.length);
  return decls;
}

function parseDeclarations(css: string, profile: StaticFragmentProfile, inSvg: boolean, budget: { tokens: number }): StyleDecl[] {
  const tokens = tokenize({ css });
  budget.tokens += tokens.length;
  if (budget.tokens > MAX_CSS_TOKENS) throw new Error(`CSS exceeds ${MAX_CSS_TOKENS} tokens.`);
  checkTokenBudget(tokens);
  return parseDeclarationsFromTokens(tokens, profile, inSvg);
}

type Combinator = " " | ">" | "+" | "~";

interface CompoundSelector {
  tag: string | null;
  classes: string[];
}

interface ParsedSelector {
  /** Segments from left (ancestor/previous) to right (target). */
  segments: CompoundSelector[];
  /** Combinators between segments[k] and segments[k+1]. */
  combinators: Combinator[];
  classSpec: number;
  tagSpec: number;
}

interface StyleRule {
  selectors: ParsedSelector[];
  order: number;
  rawTokens: CSSToken[];
  htmlDecls?: StyleDecl[];
  svgDecls?: StyleDecl[];
}

function parseSelectorList(raw: CSSToken[]): ParsedSelector[] {
  // Preserve whitespace tokens to distinguish descendant combinator (" ") from compound (".a.b").
  const tokens = raw.filter((t) => t[0] !== TokenType.Comment && t[0] !== TokenType.EOF);
  const parts: CSSToken[][] = [[]];
  for (const t of tokens) {
    if (t[0] === TokenType.Comma) parts.push([]);
    else parts[parts.length - 1]!.push(t);
  }
  const selectors: ParsedSelector[] = [];
  for (const part of parts) {
    let i = 0;
    while (i < part.length && part[i]![0] === TokenType.Whitespace) i++;
    let end = part.length;
    while (end > i && part[end - 1]![0] === TokenType.Whitespace) end--;
    if (i >= end) throw new Error("Empty CSS selector in visual styles.");

    const segments: CompoundSelector[] = [];
    const combinators: Combinator[] = [];
    let current: CompoundSelector | null = null;
    let pendingComb: Combinator | null = null;
    let classSpec = 0;
    let tagSpec = 0;

    while (i < end) {
      const tok = part[i]!;
      if (tok[0] === TokenType.Whitespace) {
        if (current && !pendingComb) pendingComb = " ";
        i++;
        continue;
      }
      if (tok[0] === TokenType.Delim && (tok[4].value === ">" || tok[4].value === "+" || tok[4].value === "~")) {
        if (!current) throw new Error("Invalid combinator in visual stylesheet.");
        pendingComb = tok[4].value as Combinator;
        i++;
        continue;
      }
      if (pendingComb && current) {
        segments.push(current);
        combinators.push(pendingComb);
        current = null;
        pendingComb = null;
      }
      if (tok[0] === TokenType.Ident && !tokenHasEscape(tok)) {
        const lower = tok[4].value.toLowerCase();
        if (!HTML_TAGS.has(lower) && !SVG_TAG_CANONICAL.has(lower)) {
          throw new Error(`Tag "${tok[4].value}" is not allowed in visual stylesheets.`);
        }
        if (current) throw new Error("Unexpected tag name in compound selector.");
        current = { tag: lower, classes: [] };
        tagSpec++;
        i++;
        continue;
      }
      if (tok[0] === TokenType.Delim && tok[4].value === ".") {
        const nameTok = part[++i];
        if (!nameTok || nameTok[0] !== TokenType.Ident || tokenHasEscape(nameTok) || !IDENT_RE.test(nameTok[4].value)) {
          throw new Error("Invalid class selector in visual stylesheet.");
        }
        current ??= { tag: null, classes: [] };
        current.classes.push(nameTok[4].value);
        classSpec++;
        i++;
        continue;
      }
      throw new Error("Unsupported CSS selector syntax in visual stylesheet.");
    }
    if (pendingComb && pendingComb !== " ") throw new Error("Dangling combinator in visual stylesheet.");
    if (!current || (!current.tag && !current.classes.length)) throw new Error("Invalid CSS selector in visual stylesheet.");
    segments.push(current);
    selectors.push({ segments, combinators, classSpec, tagSpec });
  }
  return selectors;
}

function matchesCompound(el: Element, compound: CompoundSelector): boolean {
  if (compound.tag && el.localName.toLowerCase() !== compound.tag) return false;
  if (compound.classes.length) {
    const classAttr = el.getAttribute("class");
    if (!classAttr) return false;
    const list = classAttr.trim().split(/\s+/);
    for (const cls of compound.classes) {
      if (!list.includes(cls)) return false;
    }
  }
  return true;
}

interface SelectorCache {
  step: WeakMap<Element, boolean>[];
  anc: WeakMap<Element, boolean>[];
  sib: WeakMap<Element, boolean>[];
}

function getSelectorCache(store: WeakMap<ParsedSelector, SelectorCache>, selector: ParsedSelector): SelectorCache {
  let cache = store.get(selector);
  if (!cache) {
    const n = selector.segments.length;
    cache = {
      step: Array.from({ length: n }, () => new WeakMap()),
      anc: Array.from({ length: n }, () => new WeakMap()),
      sib: Array.from({ length: n }, () => new WeakMap()),
    };
    store.set(selector, cache);
  }
  return cache;
}

function anyAncestorMatches(el: Element, selector: ParsedSelector, segIdx: number, cache: SelectorCache): boolean {
  const selfCached = cache.anc[segIdx]!.get(el);
  if (selfCached !== undefined) return selfCached;
  const memo = cache.anc[segIdx]!;
  const chain: Element[] = [];
  let cur = el.parentElement;
  let hit = false;
  while (cur) {
    if (matchesStep(cur, selector, segIdx, cache)) { hit = true; break; }
    const cached = memo.get(cur);
    if (cached !== undefined) { hit = cached; break; }
    chain.push(cur);
    cur = cur.parentElement;
  }
  for (const node of chain) memo.set(node, hit);
  memo.set(el, hit);
  return hit;
}

function anyPrevSiblingMatches(el: Element, selector: ParsedSelector, segIdx: number, cache: SelectorCache): boolean {
  const selfCached = cache.sib[segIdx]!.get(el);
  if (selfCached !== undefined) return selfCached;
  const memo = cache.sib[segIdx]!;
  const chain: Element[] = [];
  let cur = el.previousElementSibling;
  let hit = false;
  while (cur) {
    if (matchesStep(cur, selector, segIdx, cache)) { hit = true; break; }
    const cached = memo.get(cur);
    if (cached !== undefined) { hit = cached; break; }
    chain.push(cur);
    cur = cur.previousElementSibling;
  }
  for (const node of chain) memo.set(node, hit);
  memo.set(el, hit);
  return hit;
}

function matchesStep(el: Element, selector: ParsedSelector, segIdx: number, cache: SelectorCache): boolean {
  const memo = cache.step[segIdx]!;
  const cached = memo.get(el);
  if (cached !== undefined) return cached;
  let ok = false;
  if (matchesCompound(el, selector.segments[segIdx]!)) {
    if (segIdx === 0) ok = true;
    else {
      const comb = selector.combinators[segIdx - 1]!;
      if (comb === ">") {
        const parent = el.parentElement;
        ok = parent !== null && matchesStep(parent, selector, segIdx - 1, cache);
      } else if (comb === " ") {
        ok = anyAncestorMatches(el, selector, segIdx - 1, cache);
      } else if (comb === "+") {
        const prev = el.previousElementSibling;
        ok = prev !== null && matchesStep(prev, selector, segIdx - 1, cache);
      } else {
        ok = anyPrevSiblingMatches(el, selector, segIdx - 1, cache);
      }
    }
  }
  memo.set(el, ok);
  return ok;
}

function matchesSelector(el: Element, selector: ParsedSelector, store: WeakMap<ParsedSelector, SelectorCache>): boolean {
  return matchesStep(el, selector, selector.segments.length - 1, getSelectorCache(store, selector));
}

function getCompiledRuleDecls(rule: StyleRule, inSvg: boolean): StyleDecl[] {
  if (inSvg) {
    rule.svgDecls ??= parseDeclarationsFromTokens(rule.rawTokens, "visual", true);
    return rule.svgDecls;
  }
  rule.htmlDecls ??= parseDeclarationsFromTokens(rule.rawTokens, "visual", false);
  return rule.htmlDecls;
}

function parseLeadingStylesheet(css: string, budget: { tokens: number }): StyleRule[] {
  const tokens = tokenize({ css });
  budget.tokens += tokens.length;
  if (budget.tokens > MAX_CSS_TOKENS) throw new Error(`Stylesheet exceeds ${MAX_CSS_TOKENS} tokens.`);
  checkTokenBudget(tokens);

  const items = tokens.filter((t) => t[0] !== TokenType.Comment && t[0] !== TokenType.EOF);
  const rules: StyleRule[] = [];
  let order = 0;
  let i = 0;

  while (i < items.length) {
    while (i < items.length && items[i]![0] === TokenType.Whitespace) i++;
    if (i >= items.length) break;

    const tok = items[i]!;
    if (tok[0] === TokenType.AtKeyword) {
      const name = tok[4].value.toLowerCase();
      if (name === "media") {
        // Gracefully skip @media { ... } blocks by balancing braces.
        i++;
        while (i < items.length && items[i]![0] !== TokenType.OpenCurly) i++;
        if (i >= items.length) throw new Error("Unclosed @media block in visual stylesheet.");
        let braceDepth = 1;
        i++;
        while (i < items.length && braceDepth > 0) {
          if (items[i]![0] === TokenType.OpenCurly) braceDepth++;
          else if (items[i]![0] === TokenType.CloseCurly) braceDepth--;
          i++;
        }
        if (braceDepth !== 0) throw new Error("Unclosed @media block in visual stylesheet.");
        continue;
      }
      throw new Error(`At-rules (@${tok[4].value}) are not allowed in visual styles.`);
    }

    const selStart = i;
    while (i < items.length && items[i]![0] !== TokenType.OpenCurly) {
      const candidate = items[i]!;
      if (candidate[0] === TokenType.AtKeyword) {
        throw new Error(`At-rules (@${candidate[4].value}) are not allowed in visual styles.`);
      }
      i++;
    }
    if (i >= items.length || items[i]![0] !== TokenType.OpenCurly) {
      throw new Error("Unclosed rule in visual stylesheet.");
    }
    const selectors = parseSelectorList(items.slice(selStart, i));

    const blockStart = i + 1;
    let j = blockStart;
    while (j < items.length) {
      const kind = items[j]![0];
      if (kind === TokenType.OpenCurly) throw new Error("Nested blocks are not allowed in visual stylesheets.");
      if (kind === TokenType.CloseCurly) break;
      j++;
    }
    if (j >= items.length || items[j]![0] !== TokenType.CloseCurly) {
      throw new Error("Unclosed block in visual stylesheet.");
    }
    const declSlice = items.slice(blockStart, j);
    if (declSlice.some((t) => t[0] === TokenType.AtKeyword)) {
      throw new Error("At-rules are not allowed in visual stylesheets.");
    }
    rules.push({ selectors, order: order++, rawTokens: declSlice });
    if (rules.length > MAX_RULES) throw new Error(`Visual stylesheet exceeds ${MAX_RULES} rules.`);
    i = j + 1;
  }
  return rules;
}

function validateViewBox(raw: string): string | null {
  const parts = raw.trim().split(/\s*,\s*|\s+/).map(parseFiniteNumber);
  if (parts.length !== 4 || !parts.every(Number.isFinite)) return null;
  const [x, y, w, h] = parts as [number, number, number, number];
  if (w <= 0 || h <= 0 || Math.abs(x) > MAX_ABS_LENGTH || Math.abs(y) > MAX_ABS_LENGTH || w > MAX_ABS_LENGTH || h > MAX_ABS_LENGTH) {
    return null;
  }
  return `${x} ${y} ${w} ${h}`;
}

function validatePreserveAspectRatio(raw: string): string | null {
  const parts = raw.trim().split(/\s+/);
  if (parts.length < 1 || parts.length > 2) return null;
  if (!PRESERVE_ASPECT_ALIGN.has(parts[0]!)) return null;
  if (parts.length === 2 && parts[1] !== "meet" && parts[1] !== "slice") return null;
  return parts.join(" ");
}

function validateSvgTransform(raw: string): string | null {
  const tokens = significantTokens(tokenize({ css: raw }));
  if (!tokens.length) return null;
  const out: string[] = [];
  for (let i = 0; i < tokens.length; i++) {
    const fn = tokens[i]!;
    if (fn[0] !== TokenType.Function || tokenHasEscape(fn)) return null;
    const name = fn[4].value.toLowerCase();
    if (name !== "translate" && name !== "scale" && name !== "rotate") return null;
    const end = closingParen(tokens, i);
    const args = significantTokens(tokens.slice(i + 1, end)).filter((t) => t[0] !== TokenType.Comma);
    const nums: number[] = [];
    for (const arg of args) {
      if (arg[0] !== TokenType.Number || !Number.isFinite(arg[4].value)) return null;
      const v = arg[4].value;
      if (name === "translate" && Math.abs(v) > MAX_ABS_LENGTH) return null;
      if (name === "scale" && (Math.abs(v) > 100 || v === 0)) return null;
      if (name === "rotate" && Math.abs(v) > 3600) return null;
      nums.push(v);
    }
    if ((name === "translate" || name === "scale") && (nums.length < 1 || nums.length > 2)) return null;
    if (name === "rotate" && nums.length !== 1 && nums.length !== 3) return null;
    out.push(`${name}(${nums.join(" ")})`);
    i = end;
  }
  return out.length ? out.join(" ") : null;
}

function validatePathData(raw: string, budget: { pathItems: number }): string | null {
  const re = /([MmLlHhVvCcSsQqTtAaZz])|([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)/g;
  const tokens: string[] = [];
  let cursor = 0;
  let match: RegExpExecArray | null;
  while ((match = re.exec(raw)) !== null) {
    if (!/^[\s,]*$/.test(raw.slice(cursor, match.index))) return null;
    tokens.push(match[0]);
    cursor = re.lastIndex;
    if (++budget.pathItems > MAX_PATH_ITEMS) throw new Error(`SVG path geometry exceeds ${MAX_PATH_ITEMS} items.`);
  }
  if (!/^[\s,]*$/.test(raw.slice(cursor)) || !tokens.length) return null;

  let i = 0;
  let cmd = "";
  let first = true;
  while (i < tokens.length) {
    const tok = tokens[i]!;
    if (/^[A-Za-z]$/.test(tok)) {
      cmd = tok;
      i++;
      first = false;
      if (cmd.toUpperCase() === "Z") continue;
    } else if (first) {
      return null;
    }
    const arity = PATH_ARITY[cmd.toUpperCase()];
    if (!arity || i + arity > tokens.length) return null;
    for (let k = 0; k < arity; k++) {
      const n = parseFiniteNumber(tokens[i + k]!);
      if (!Number.isFinite(n) || Math.abs(n) > MAX_ABS_LENGTH * 10) return null;
      if (cmd.toUpperCase() === "A" && (k === 3 || k === 4) && n !== 0 && n !== 1) return null;
    }
    i += arity;
    if (cmd === "M") cmd = "L";
    if (cmd === "m") cmd = "l";
  }
  return raw.trim();
}

function validatePoints(raw: string, budget: { pathItems: number }): string | null {
  const nums = raw.trim().split(/[\s,]+/).filter(Boolean).map(parseFiniteNumber);
  if (!nums.length || nums.length % 2 !== 0) return null;
  budget.pathItems += nums.length;
  if (budget.pathItems > MAX_PATH_ITEMS) throw new Error(`SVG points exceed ${MAX_PATH_ITEMS} items.`);
  if (!nums.every((n) => Number.isFinite(n) && Math.abs(n) <= MAX_ABS_LENGTH * 10)) return null;
  return nums.join(" ");
}

function validateSvgNumberList(raw: string, allowNegative = true): string | null {
  const nums = raw.trim().split(/[\s,]+/).filter(Boolean).map(parseFiniteNumber);
  if (!nums.length || nums.length > 64) return null;
  if (!nums.every((n) => Number.isFinite(n) && (allowNegative || n >= 0) && Math.abs(n) <= MAX_ABS_LENGTH * 10)) return null;
  return nums.join(" ");
}

function parseColorLuminance(value: string): { opaque: boolean; luminance: number } | null {
  const lower = value.trim().toLowerCase();
  if (!lower || lower === "transparent" || lower === "none" || lower === "currentcolor" || lower.includes("var(")) {
    return null;
  }
  const resolved = Object.hasOwn(NAMED_COLOR_HEX, lower) ? NAMED_COLOR_HEX[lower]! : lower;
  const hex = /^#([0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})$/.exec(resolved)?.[1];
  let r = 0, g = 0, b = 0, a = 1;
  if (hex) {
    if (hex.length === 3 || hex.length === 4) {
      r = parseInt(hex[0]! + hex[0]!, 16);
      g = parseInt(hex[1]! + hex[1]!, 16);
      b = parseInt(hex[2]! + hex[2]!, 16);
      if (hex.length === 4) a = parseInt(hex[3]! + hex[3]!, 16) / 255;
    } else {
      r = parseInt(hex.slice(0, 2), 16);
      g = parseInt(hex.slice(2, 4), 16);
      b = parseInt(hex.slice(4, 6), 16);
      if (hex.length === 8) a = parseInt(hex.slice(6, 8), 16) / 255;
    }
  } else {
    const el = document.createElement("span").style;
    el.color = resolved;
    const normalized = el.color.toLowerCase();
    const rgb = /^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)$/.exec(normalized);
    if (!rgb) return null;
    r = Number(rgb[1]);
    g = Number(rgb[2]);
    b = Number(rgb[3]);
    a = rgb[4] !== undefined ? Number(rgb[4]) : 1;
  }
  const luminance = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255;
  return { opaque: a >= 0.99, luminance };
}

function resolveFontSizePx(value: string, parentPx: number, rootPx: number): number | null {
  const tokens = significantTokens(tokenize({ css: value }));
  if (tokens.length !== 1) return null;
  const tok = tokens[0]!;
  if (tok[0] === TokenType.Percentage) return (tok[4].value / 100) * parentPx;
  if (tok[0] === TokenType.Dimension) {
    const unit = tok[4].unit.toLowerCase();
    const v = tok[4].value;
    if (unit === "px") return v;
    if (unit === "em") return v * parentPx;
    if (unit === "rem") return v * rootPx;
  }
  return null;
}

function inspectRawTree(root: DocumentFragment, profile: StaticFragmentProfile): { leadingStyle: string | null } {
  const stack: Array<{ node: Node; depth: number }> = [{ node: root, depth: 0 }];
  let nodeCount = 0;
  let attrCount = 0;
  let leadingStyle: string | null = null;
  let seenStyleEl: Element | null = null;

  if (profile === "visual") {
    let firstEl: Element | null = null;
    for (let child = root.firstChild; child; child = child.nextSibling) {
      if (child.nodeType === Node.ELEMENT_NODE) { firstEl = child as Element; break; }
      if (child.nodeType === Node.TEXT_NODE && /\S/.test(child.textContent ?? "")) break;
    }
    if (firstEl && firstEl.localName.toLowerCase() === "style") {
      if (firstEl.attributes.length > 0) throw new Error("Visual <style> tag must not have attributes.");
      leadingStyle = firstEl.textContent ?? "";
      seenStyleEl = firstEl;
    }
  }

  while (stack.length) {
    const { node, depth } = stack.pop()!;
    if (depth > MAX_DEPTH) throw new Error(`Fragment exceeds maximum depth of ${MAX_DEPTH}.`);
    if (++nodeCount > MAX_NODES) throw new Error(`Fragment exceeds maximum node count of ${MAX_NODES}.`);
    if (node.nodeType === Node.ELEMENT_NODE) {
      const el = node as Element;
      const tag = el.localName.toLowerCase();
      if (tag === "template") throw new Error("Nested <template> elements are not allowed.");
      if (profile === "visual" && tag === "style" && el !== seenStyleEl) {
        throw new Error("At most one leading <style> tag is allowed in a visual.");
      }
      attrCount += el.attributes.length;
      if (attrCount > MAX_ATTRS) throw new Error(`Fragment exceeds maximum attribute count of ${MAX_ATTRS}.`);
    }
    for (let child = node.firstChild; child; child = child.nextSibling) {
      stack.push({ node: child, depth: depth + 1 });
    }
  }
  if (seenStyleEl) seenStyleEl.remove();
  return { leadingStyle };
}

function stripSlideAnchors(root: DocumentFragment): void {
  const anchors: Element[] = [];
  const collect = (node: Node) => {
    if (node.nodeType === Node.ELEMENT_NODE) {
      const el = node as Element;
      if (el.namespaceURI !== SVG_NS && el.localName.toLowerCase() === "a") anchors.push(el);
    }
    for (let child = node.firstChild; child; child = child.nextSibling) collect(child);
  };
  collect(root);
  const doc = root.ownerDocument;
  for (const anchor of anchors) {
    const span = doc.createElement("span");
    while (anchor.firstChild) span.append(anchor.firstChild);
    anchor.replaceWith(span);
  }
}

function validateSvgUrlRefs(
  nodes: PassiveNode[],
  defsById: Map<string, "gradient" | "clipPath" | "marker">,
  inDefs: boolean,
): void {
  for (const node of nodes) {
    if (node.kind !== "element") continue;
    const nowInDefs = inDefs || node.tag === "defs";
    node.attrs = node.attrs.filter(([name, value, kind]) => {
      if (kind !== "urlRef") return true;
      if (nowInDefs) return false;
      const expected = SVG_REF_KIND.get(name);
      const match = LOCAL_URL_RE.exec(value);
      if (!expected || !match) return false;
      return defsById.get(match[1]!) === expected;
    });
    node.styles = node.styles.filter((decl) => {
      if (!decl.hasUrlRef) return true;
      if (nowInDefs) return false;
      const expected = SVG_REF_KIND.get(decl.prop);
      const match = LOCAL_URL_RE.exec(decl.value);
      if (!expected || !match) return false;
      return defsById.get(match[1]!) === expected;
    });
    validateSvgUrlRefs(node.children, defsById, nowInDefs);
  }
}

export function prepareStaticFragment(source: string, profile: StaticFragmentProfile): PreparedStaticFragment {
  checkInputBounds(source);
  const inert = document.implementation.createHTMLDocument("");
  const tpl = inert.createElement("template");
  tpl.innerHTML = source;

  const { leadingStyle } = inspectRawTree(tpl.content, profile);
  const cssBudget = { tokens: 0 };
  const pathBudget = { pathItems: 0 };
  const compiledRules = profile === "visual" && leadingStyle !== null
    ? parseLeadingStylesheet(leadingStyle, cssBudget)
    : [];

  if (profile === "slide") {
    stripSlideAnchors(tpl.content);
  }

  const purifier = getPurifier(profile);
  const cleanFragment = purifier.sanitize(tpl.content, {
    ALLOWED_TAGS: ALLOWED_PURIFY_TAGS,
    ALLOWED_ATTR: ALLOWED_PURIFY_ATTR,
    ALLOW_DATA_ATTR: false,
    ALLOW_ARIA_ATTR: false,
    SAFE_FOR_XML: true,
    RETURN_DOM_FRAGMENT: true,
    ...(profile === "slide" ? {
      CUSTOM_ELEMENT_HANDLING: {
        tagNameCheck: /^gunther-chart$/,
        attributeNameCheck: () => false,
        allowCustomizedBuiltInElements: false,
      },
    } : {}),
  });

  const baseFontSize = profile === "slide" ? 20 : 14;
  const docRootFontSize = (() => {
    const computed = typeof document !== "undefined" && typeof getComputedStyle === "function"
      ? parseFloat(getComputedStyle(document.documentElement).fontSize)
      : NaN;
    return Number.isFinite(computed) && computed > 0 ? computed : 16;
  })();
  const selectorCaches = new WeakMap<ParsedSelector, SelectorCache>();
  let nodeCount = 0;
  let attrCount = 0;
  let appliedDeclCount = 0;
  let hasColorThemeVar = false;
  let hasLiteralColor = false;
  let hasChartSlot = false;

  const collectStyles = (
    el: Element,
    inSvg: boolean,
    svgFontSizeDecl: StyleDecl | null,
    inlineAttr: string | null,
    parentFontSize: number,
  ): { styles: StyleDecl[]; effectiveDecls: Map<string, StyleDecl>; fontSize: number; droppedFontSize: boolean } => {
    const matched: Array<{ rule: StyleRule; classSpec: number; tagSpec: number }> = [];
    if (compiledRules.length) {
      for (const rule of compiledRules) {
        let best: { classSpec: number; tagSpec: number } | null = null;
        for (const sel of rule.selectors) {
          if (matchesSelector(el, sel, selectorCaches)) {
            if (!best || sel.classSpec > best.classSpec || (sel.classSpec === best.classSpec && sel.tagSpec > best.tagSpec)) {
              best = { classSpec: sel.classSpec, tagSpec: sel.tagSpec };
            }
          }
        }
        if (best) matched.push({ rule, ...best });
      }
      matched.sort((a, b) =>
        (a.classSpec - b.classSpec)
        || (a.tagSpec - b.tagSpec)
        || (a.rule.order - b.rule.order),
      );
    }

    const combined: StyleDecl[] = [];
    for (const { rule } of matched) {
      const decls = getCompiledRuleDecls(rule, inSvg);
      appliedDeclCount += decls.length;
      if (appliedDeclCount > MAX_APPLIED_DECLS) {
        throw new Error(`Compiled CSS exceeds ${MAX_APPLIED_DECLS} applied declarations.`);
      }
      combined.push(...decls);
    }
    if (inlineAttr) {
      const inlineDecls = parseDeclarations(inlineAttr, profile, inSvg, cssBudget);
      appliedDeclCount += inlineDecls.length;
      if (appliedDeclCount > MAX_APPLIED_DECLS) {
        throw new Error(`Compiled CSS exceeds ${MAX_APPLIED_DECLS} applied declarations.`);
      }
      combined.push(...inlineDecls);
    }

    // Resolve the winning font-size declaration ONCE against parentFontSize (rem uses document root size).
    let winningFontSize: StyleDecl | null = svgFontSizeDecl;
    for (const decl of combined) {
      if (decl.prop === "font-size") winningFontSize = decl;
    }
    let effectiveFontSize = parentFontSize;
    let droppedFontSize = false;
    let canonicalRemPx: string | null = null;
    if (winningFontSize) {
      const resolvedPx = resolveFontSizePx(winningFontSize.value, parentFontSize, docRootFontSize);
      if (resolvedPx !== null && (!Number.isFinite(resolvedPx) || resolvedPx > MAX_FONT_SIZE_PX)) {
        droppedFontSize = true;
      } else if (resolvedPx !== null && resolvedPx > 0) {
        effectiveFontSize = resolvedPx;
        if (/rem$/i.test(winningFontSize.value.trim())) {
          canonicalRemPx = `${resolvedPx}px`;
        }
      }
    }

    // Build final surviving styles and winning effective declaration map (separating background color vs image).
    const finalStyles: StyleDecl[] = [];
    const effectiveDecls = new Map<string, StyleDecl>();
    let bgColor: StyleDecl | null = null;
    let bgImage: StyleDecl | null = null;
    for (const decl of combined) {
      if (decl.prop === "font-size") {
        if (droppedFontSize) continue;
        const normalized = canonicalRemPx && decl === winningFontSize ? { ...decl, value: canonicalRemPx } : decl;
        effectiveDecls.set("font-size", normalized);
        finalStyles.push(normalized);
        continue;
      }
      if (decl.prop === "background") {
        if (decl.value.includes("gradient(")) {
          bgImage = decl;
          bgColor = null;
        } else {
          bgColor = decl;
          bgImage = null;
        }
      } else if (decl.prop === "background-color") {
        bgColor = decl;
      } else if (decl.prop === "border") {
        for (const side of ["top", "right", "bottom", "left"]) {
          effectiveDecls.delete(`border-${side}`);
          effectiveDecls.delete(`border-${side}-color`);
        }
        effectiveDecls.delete("border-color");
        effectiveDecls.set(decl.prop, decl);
      } else {
        effectiveDecls.set(decl.prop, decl);
      }
      finalStyles.push(decl);
    }
    if (bgColor) effectiveDecls.set("background-color", bgColor);
    if (bgImage) effectiveDecls.set("background", bgImage);
    return { styles: finalStyles, effectiveDecls, fontSize: effectiveFontSize, droppedFontSize };
  };

  const recordWinningPaintFlags = (effectiveDecls: Map<string, StyleDecl>, survivingAttrs: PassiveElement["attrs"], inSvg: boolean) => {
    for (const decl of effectiveDecls.values()) {
      if (decl.hasColorThemeVar) hasColorThemeVar = true;
      if (decl.hasLiteralColor) hasLiteralColor = true;
    }
    if (inSvg) {
      for (const [name, value, kind] of survivingAttrs) {
        if (kind === "plain" && SVG_PRESENTATION_ATTRS.has(name) && !effectiveDecls.has(name)) {
          if (name === "fill" || name === "stroke" || name === "stop-color" || name === "color") {
            if (value.includes("var(--")) hasColorThemeVar = true;
            else if (isLiteralPaintColor(value)) hasLiteralColor = true;
          }
        }
      }
    }
  };

  const projectNode = (
    node: Node,
    depth: number,
    inSvg: boolean,
    inDefs: boolean,
    svgDefs: Map<string, "gradient" | "clipPath" | "marker"> | null,
    parentTag: string | null,
    isTopLevel: boolean,
    parentFontSize: number,
  ): PassiveNode | null => {
    if (depth > MAX_DEPTH) throw new Error(`Fragment exceeds maximum depth of ${MAX_DEPTH}.`);
    if (node.nodeType === Node.TEXT_NODE) {
      const text = node.textContent ?? "";
      if (!text) return null;
      if (++nodeCount > MAX_NODES) throw new Error(`Fragment exceeds maximum node count of ${MAX_NODES}.`);
      return { kind: "text", text };
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return null;
    if (++nodeCount > MAX_NODES) throw new Error(`Fragment exceeds maximum node count of ${MAX_NODES}.`);

    const el = node as Element;
    const isSvgEl = el.namespaceURI === SVG_NS || (!inSvg && el.localName.toLowerCase() === "svg");

    if (isSvgEl) {
      const tag = SVG_TAG_CANONICAL.get(el.localName.toLowerCase());
      if (!tag) return null;
      if (tag === "svg" && inSvg) return null;
      const defKind = SVG_DEF_KIND.get(tag);
      if (defKind && !inDefs) return null;
      if (parentTag === "title" || parentTag === "desc") return null;
      if ((parentTag === "linearGradient" || parentTag === "radialGradient") && tag !== "stop") return null;

      const defs = tag === "svg" ? new Map<string, "gradient" | "clipPath" | "marker">() : svgDefs;
      const nowInDefs = inDefs || tag === "defs";
      const attrs: PassiveElement["attrs"] = [];
      const inlineStyleAttr = el.getAttribute("style");
      let svgFontSizeDecl: StyleDecl | null = null;
      const rawFontSizeAttr = el.getAttribute("font-size");
      if (rawFontSizeAttr !== null) {
        const fsTokens = tokenize({ css: rawFontSizeAttr.trim() });
        cssBudget.tokens += fsTokens.length;
        if (cssBudget.tokens > MAX_CSS_TOKENS) throw new Error(`CSS exceeds ${MAX_CSS_TOKENS} tokens.`);
        checkTokenBudget(fsTokens);
        svgFontSizeDecl = validatePropertyValue("font-size", fsTokens, profile, true);
      }
      const { styles, effectiveDecls, fontSize, droppedFontSize } = collectStyles(el, true, svgFontSizeDecl, inlineStyleAttr, parentFontSize);

      const allowedGeom = SVG_GEOMETRY_ATTRS.get(tag);
      for (const attr of Array.from(el.attributes)) {
        if (++attrCount > MAX_ATTRS) throw new Error(`Fragment exceeds maximum attribute count of ${MAX_ATTRS}.`);
        const lower = attr.name.toLowerCase();
        if (lower === "style" || lower === "class") continue;
        const canonical = SVG_ATTR_CANONICAL.get(lower);
        const val = attr.value.trim();

        if (lower === "id") {
          if (!defKind || !defs || !IDENT_RE.test(val)) continue;
          if (defs.has(val)) throw new Error(`Duplicate SVG definition id "#${val}".`);
          defs.set(val, defKind);
          attrs.push(["id", val, "defId"]);
          continue;
        }
        if (!canonical) continue;

        if (canonical === "font-size") {
          if (svgFontSizeDecl && !droppedFontSize && !effectiveDecls.has("font-size")) {
            attrs.push(["font-size", svgFontSizeDecl.value, "plain"]);
          }
          continue;
        }

        if (allowedGeom?.has(canonical)) {
          if (canonical === "viewBox") {
            const vb = validateViewBox(val);
            if (vb) attrs.push([canonical, vb, "plain"]);
          } else if (canonical === "preserveAspectRatio") {
            const par = validatePreserveAspectRatio(val);
            if (par) attrs.push([canonical, par, "plain"]);
          } else if (canonical === "d") {
            const d = validatePathData(val, pathBudget);
            if (d) attrs.push([canonical, d, "plain"]);
          } else if (canonical === "points") {
            const pts = validatePoints(val, pathBudget);
            if (pts) attrs.push([canonical, pts, "plain"]);
          } else if (canonical === "transform") {
            const tf = validateSvgTransform(val);
            if (tf) attrs.push([canonical, tf, "plain"]);
          } else if (canonical === "gradientUnits" || canonical === "clipPathUnits") {
            if (val === "userSpaceOnUse" || val === "objectBoundingBox") attrs.push([canonical, val, "plain"]);
          } else if (canonical === "markerUnits") {
            if (val === "strokeWidth" || val === "userSpaceOnUse") attrs.push([canonical, val, "plain"]);
          } else if (canonical === "orient") {
            if (val === "auto" || val === "auto-start-reverse" || (NUMBER_RE.test(val) && Math.abs(Number(val)) <= 3600)) {
              attrs.push([canonical, val, "plain"]);
            }
          } else if (canonical === "offset") {
            if (NUMBER_RE.test(val) && Number(val) >= 0 && Number(val) <= 1) attrs.push([canonical, val, "plain"]);
            else if (/^\d+(?:\.\d+)?%$/.test(val) && parseFloat(val) <= 100) attrs.push([canonical, val, "plain"]);
          } else if (canonical === "x" || canonical === "y" || canonical === "dx" || canonical === "dy") {
            const len = tag === "rect" || tag === "text" || tag === "tspan"
              ? (tag === "rect" ? validateSvgGeomLength(val, true) : validateSvgNumberList(val, true))
              : validateSvgNumberList(val, true);
            if (len) attrs.push([canonical, len, "plain"]);
          } else if (canonical === "width" || canonical === "height" || canonical === "rx" || canonical === "ry" || canonical === "r" || canonical === "markerWidth" || canonical === "markerHeight") {
            const len = validateSvgGeomLength(val, false);
            if (len) attrs.push([canonical, len, "plain"]);
          } else if (canonical === "x1" || canonical === "y1" || canonical === "x2" || canonical === "y2" || canonical === "cx" || canonical === "cy" || canonical === "fx" || canonical === "fy" || canonical === "refX" || canonical === "refY") {
            const len = validateSvgGeomLength(val, true);
            if (len) attrs.push([canonical, len, "plain"]);
          }
          continue;
        }

        if (SVG_PRESENTATION_ATTRS.has(canonical)) {
          const tokens = tokenize({ css: val });
          cssBudget.tokens += tokens.length;
          if (cssBudget.tokens > MAX_CSS_TOKENS) throw new Error(`CSS exceeds ${MAX_CSS_TOKENS} tokens.`);
          checkTokenBudget(tokens);
          const decl = validatePropertyValue(canonical, tokens, profile, true);
          if (decl) {
            if (decl.hasUrlRef) attrs.push([canonical, decl.value, "urlRef"]);
            else attrs.push([canonical, decl.value, "plain"]);
          }
        }
      }

      const children: PassiveNode[] = [];
      let stopCount = 0;
      for (let child = el.firstChild; child; child = child.nextSibling) {
        if ((tag === "linearGradient" || tag === "radialGradient") && child.nodeType === Node.ELEMENT_NODE) {
          if (++stopCount > MAX_GRADIENT_STOPS) break;
        }
        const projected = projectNode(child, depth + 1, true, nowInDefs, defs, tag, false, fontSize);
        if (projected) children.push(projected);
      }

      const svgNode: PassiveElement = { kind: "element", ns: "svg", tag, attrs, styles, children };
      if (tag === "svg" && defs) {
        validateSvgUrlRefs([svgNode], defs, false);
      }
      recordWinningPaintFlags(effectiveDecls, svgNode.attrs, true);
      return svgNode;
    }

    // HTML elements.
    const tag = el.localName.toLowerCase();
    if (profile === "slide" && tag === "gunther-chart") {
      hasChartSlot = true;
      return { kind: "element", ns: "html", tag: "gunther-chart", attrs: [], styles: [], children: [] };
    }
    if (!HTML_TAGS.has(tag)) return null;

    const attrs: PassiveElement["attrs"] = [];
    const { styles, effectiveDecls, fontSize } = collectStyles(el, false, null, el.getAttribute("style"), parentFontSize);
    recordWinningPaintFlags(effectiveDecls, attrs, false);

    for (const attr of Array.from(el.attributes)) {
      if (++attrCount > MAX_ATTRS) throw new Error(`Fragment exceeds maximum attribute count of ${MAX_ATTRS}.`);
      const lower = attr.name.toLowerCase();
      if (lower === "style") continue;
      const val = attr.value.trim();

      if (lower === "class" && profile === "slide" && isTopLevel && tag === "section") {
        const kept = val.split(/\s+/).filter((t) => t === "slide" || t === "dark");
        if (kept.includes("slide")) attrs.push(["class", kept.join(" "), "plain"]);
      } else if (lower === "lang" && LANG_RE.test(val)) {
        attrs.push(["lang", val, "plain"]);
      } else if (lower === "dir" && (val === "ltr" || val === "rtl" || val === "auto")) {
        attrs.push(["dir", val, "plain"]);
      } else if ((tag === "ol" && lower === "start") || (tag === "li" && lower === "value")) {
        if (/^-?\d{1,5}$/.test(val)) attrs.push([lower, val, "plain"]);
      } else if ((tag === "td" || tag === "th") && (lower === "colspan" || lower === "rowspan")) {
        if (/^\d{1,2}$/.test(val) && Number(val) >= 1 && Number(val) <= MAX_GRID_SPAN) attrs.push([lower, val, "plain"]);
      } else if ((tag === "col" || tag === "colgroup") && lower === "span") {
        if (/^\d{1,2}$/.test(val) && Number(val) >= 1 && Number(val) <= MAX_GRID_SPAN) attrs.push([lower, val, "plain"]);
      } else if (tag === "th" && lower === "scope" && (val === "row" || val === "col" || val === "rowgroup" || val === "colgroup")) {
        attrs.push(["scope", val, "plain"]);
      }
    }

    const children: PassiveNode[] = [];
    for (let child = el.firstChild; child; child = child.nextSibling) {
      const projected = projectNode(child, depth + 1, false, false, null, tag, false, fontSize);
      if (projected) children.push(projected);
    }
    return { kind: "element", ns: "html", tag, attrs, styles, children };
  };

  const rootNodes: PassiveNode[] = [];
  for (let child = cleanFragment.firstChild; child; child = child.nextSibling) {
    const projected = projectNode(child, 0, false, false, null, null, true, baseFontSize);
    if (projected) rootNodes.push(projected);
  }

  const hasContent = rootNodes.some((n) => n.kind === "element" || /\S/.test(n.text));
  if (!hasContent) throw new Error("Fragment contains no displayable content.");

  // Determine whether a visual adapts to theme or needs light-paper backing in dark mode.
  let themed = true;
  if (profile === "visual" && !hasColorThemeVar && hasLiteralColor) {
    const firstRootEl = rootNodes.find((n): n is PassiveElement => n.kind === "element");
    let winningBg: string | null = null;
    if (firstRootEl) {
      for (const decl of firstRootEl.styles) {
        if (decl.prop === "background" || decl.prop === "background-color") {
          winningBg = decl.value;
        }
      }
    }
    const bgInfo = winningBg ? parseColorLuminance(winningBg) : null;
    themed = Boolean(bgInfo && bgInfo.opaque && bgInfo.luminance < 0.3);
  }

  const resolveVisualVars = (value: string, theme: DiagramTheme): string => {
    const tokens = VISUAL_TOKEN_MAP[theme];
    return value.replace(/var\((--[A-Za-z0-9-]+)\)/g, (full, name: string) =>
      Object.hasOwn(tokens, name) ? tokens[name]! : full,
    );
  };

  const instantiate = (doc: Document, theme: DiagramTheme = "light"): DocumentFragment => {
    const fragment = doc.createDocumentFragment();
    const instPrefix = `gxv-${++instanceCounter}-`;
    let svgIndex = 0;

    const build = (node: PassiveNode, svgPrefix: string | null): Node => {
      if (node.kind === "text") return doc.createTextNode(node.text);
      const nextSvgPrefix = node.ns === "svg" && node.tag === "svg" ? `${instPrefix}s${++svgIndex}-` : svgPrefix;
      const el = node.ns === "svg" ? doc.createElementNS(SVG_NS, node.tag) : doc.createElement(node.tag);
      for (const [name, value, kind] of node.attrs) {
        if (kind === "defId" && nextSvgPrefix) {
          el.setAttribute(name, `${nextSvgPrefix}${value}`);
        } else if (kind === "urlRef" && nextSvgPrefix) {
          const match = LOCAL_URL_RE.exec(value);
          if (match) el.setAttribute(name, `url(#${nextSvgPrefix}${match[1]!})`);
        } else {
          const resolved = profile === "visual" && node.ns === "svg" && value.includes("var(--")
            ? resolveVisualVars(value, theme)
            : value;
          el.setAttribute(name, resolved);
        }
      }
      for (const decl of node.styles) {
        let value = decl.value;
        if (decl.hasUrlRef && nextSvgPrefix) {
          const match = LOCAL_URL_RE.exec(value);
          if (match) value = `url(#${nextSvgPrefix}${match[1]!})`;
        }
        if (profile === "visual" && decl.hasVar) {
          value = resolveVisualVars(value, theme);
        }
        (el as HTMLElement | SVGElement).style.setProperty(decl.prop, value);
      }
      for (const child of node.children) {
        el.append(build(child, nextSvgPrefix));
      }
      return el;
    };

    for (const rootNode of rootNodes) {
      fragment.append(build(rootNode, null));
    }
    return fragment;
  };

  return { profile, themed, hasChartSlot, instantiate };
}
