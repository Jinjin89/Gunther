import { isTokenWhiteSpaceOrComment, tokenize, TokenType } from "@csstools/css-tokenizer";
import DOMPurify, { type DOMPurify as Purifier } from "dompurify";
import {
  currentDiagramTheme, DIAGRAM_PALETTE, DIAGRAM_VAR_MAP, type DiagramPalette, type DiagramTheme,
} from "./diagramTheme";
import { localSvgCss } from "./svgCss";

export interface PreparedSvg {
  svg: string;
  themed: boolean;
  width: number | null;
  height: number | null;
  title: string | null;
}

const SVG_NAMESPACE = "http://www.w3.org/2000/svg";
const COLOR_ATTRIBUTES = ["fill", "stroke", "color", "stop-color"];
const URI_PRESENTATION_ATTRIBUTES = new Set([
  ...COLOR_ATTRIBUTES, "clip-path", "color-profile", "cursor", "filter", "marker", "marker-end", "marker-mid", "marker-start", "mask",
]);
let purifier: Purifier | undefined;

function singleSvgRoot(source: string): Element | null {
  const parsed = new DOMParser().parseFromString(source, "image/svg+xml");
  const root = parsed.documentElement;
  return parsed.childNodes.length === 1 && root.tagName === "svg"
    && (root.namespaceURI === SVG_NAMESPACE || root.namespaceURI === null) ? root : null;
}

export function hasSingleSvgRoot(source: string): boolean {
  return singleSvgRoot(source) !== null;
}

function svgPurifier(): Purifier {
  if (purifier) return purifier;
  const clean = DOMPurify(window);
  clean.addHook("uponSanitizeAttribute", (_node, data) => {
    const name = data.attrName.toLowerCase();
    const isLink = name === "href" || name === "xlink:href";
    if (name.startsWith("on") || (isLink && !data.attrValue.startsWith("#"))) {
      data.keepAttr = false;
    } else if (name === "style") {
      data.attrValue = localSvgCss(data.attrValue);
    } else if (URI_PRESENTATION_ATTRIBUTES.has(name)) {
      data.keepAttr = localSvgCss(data.attrValue) === data.attrValue;
    }
  });
  purifier = clean;
  return clean;
}

function sanitizedRoot(source: string): Element {
  const input = source.trim();
  if (!hasSingleSvgRoot(input)) throw new Error("Expected a single SVG element.");
  const clean = svgPurifier().sanitize(input, {
    USE_PROFILES: { svg: true, svgFilters: true },
    FORBID_TAGS: ["foreignObject", "script"],
    FORBID_ATTR: ["xml:base"],
    RETURN_DOM_FRAGMENT: true,
  });
  const root = clean.firstElementChild;
  if (clean.childElementCount !== 1 || root?.namespaceURI !== SVG_NAMESPACE || root.tagName !== "svg") {
    throw new Error("Expected a single SVG element.");
  }
  for (const sheet of root.querySelectorAll("style")) sheet.textContent = localSvgCss(sheet.textContent ?? "");
  return root;
}

export function sanitizeSvg(source: string): string {
  // The standalone image also needs a namespace when the authored inline SVG omitted it.
  return new XMLSerializer().serializeToString(sanitizedRoot(source));
}

interface ViewBox {
  x: number;
  y: number;
  width: number;
  height: number;
}

function svgNumber(value: string): number {
  return /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(value) ? Number(value) : NaN;
}

function viewBox(root: Element): ViewBox | null {
  const parts = root.getAttribute("viewBox")?.trim().split(/\s*,\s*|\s+/).map(svgNumber);
  if (parts?.length !== 4 || !parts.every(Number.isFinite)) return null;
  const [x, y, width, height] = parts as [number, number, number, number];
  return width > 0 && height > 0 ? { x, y, width, height } : null;
}

function pixels(element: Element, name: string): number {
  return svgNumber(element.getAttribute(name)?.trim().replace(/px$/i, "") ?? "");
}

function hasNonPixelLength(value: string | null): boolean {
  if (!value) return false;
  // Let the browser validate absolute, font-relative and viewport units without converting them.
  const style = document.createElement("span").style;
  style.width = value;
  const length = Number.parseFloat(style.width);
  return Number.isFinite(length) && length > 0 && !style.width.endsWith("%") && !style.width.endsWith("px");
}

function dimensions(root: Element, box: ViewBox | null) {
  const w = pixels(root, "width");
  const h = pixels(root, "height");
  const width = Number.isFinite(w) && w > 0 ? w : null;
  const height = Number.isFinite(h) && h > 0 ? h : null;
  if (!box || (width && height)) return { width, height };

  // Keep both authored axes together when sizing depends on the viewing environment.
  if ((!width && hasNonPixelLength(root.getAttribute("width"))) ||
      (!height && hasNonPixelLength(root.getAttribute("height")))) {
    return { width: null, height: null };
  }

  const round = (size: number) => Math.max(1, Math.round(size));
  const scaledWidth = width ?? round(height ? height * box.width / box.height : box.width);
  const scaledHeight = height ?? round(width ? width * box.height / box.width : box.height);
  if (!Number.isFinite(scaledWidth) || !Number.isFinite(scaledHeight)) return { width, height };
  if (!width) root.setAttribute("width", String(scaledWidth));
  if (!height) root.setAttribute("height", String(scaledHeight));
  return { width: scaledWidth, height: scaledHeight };
}

function prependBackdrop(root: Element, box: ViewBox, fill: string) {
  const rect = root.ownerDocument.createElementNS(SVG_NAMESPACE, "rect");
  for (const [key, value] of Object.entries(box)) rect.setAttribute(key, String(value));
  rect.setAttribute("fill", fill);
  rect.setAttribute("data-gx-backdrop", "1");
  // Authored rect selectors can override presentation attributes on the generated paper.
  rect.setAttribute("style", `fill:${fill} !important;stroke:none !important;opacity:1 !important;fill-opacity:1 !important`);
  root.prepend(rect);
}

// Mermaid supplies SVG markup. Keep it detached until the same sanitization as authored SVG.
export function withMermaidBackdrop(svg: string, fill: string): string {
  const root = singleSvgRoot(svg);
  if (!root) return svg;
  const box = viewBox(root);
  if (!box) return svg;
  prependBackdrop(root, box, fill);
  return new XMLSerializer().serializeToString(root);
}

function opaqueColor(fill: string): boolean {
  // CSSOM normalizes opaque hex, RGB and HSL to rgb(), and retains alpha in rgba().
  // Accept concrete colors only. Inherited colors, variables and paint servers are uncertain.
  const style = document.createElement("span").style;
  style.color = fill;
  const color = style.color.toLowerCase();
  return color.startsWith("rgb(") || (/^[a-z]+$/.test(color) &&
    !["transparent", "currentcolor", "inherit", "initial", "unset", "revert"].includes(color));
}

function fullOpacity(value: string): boolean {
  if (!value) return true;
  const opacity = value.endsWith("%") ? svgNumber(value.slice(0, -1)) / 100 : svgNumber(value);
  return Number.isFinite(opacity) && opacity >= 1;
}

function hasBackdrop(root: Element, box: ViewBox): boolean {
  const rect = Array.from(root.children).find((child) =>
    !["title", "desc", "defs", "metadata", "style"].includes(child.localName),
  );
  if (!(rect instanceof SVGElement) || rect.localName !== "rect") return false;
  if ((rect.hasAttribute("x") ? pixels(rect, "x") : 0) !== box.x ||
      (rect.hasAttribute("y") ? pixels(rect, "y") : 0) !== box.y ||
      (rect.getAttribute("width")?.trim() !== "100%" && pixels(rect, "width") !== box.width) ||
      (rect.getAttribute("height")?.trim() !== "100%" && pixels(rect, "height") !== box.height)) {
    return false;
  }

  const attr = (key: string) => rect.getAttribute(key)?.trim().toLowerCase() ?? "";
  const inline = (key: string) => rect.style.getPropertyValue(key).trim().toLowerCase();
  if (!opaqueColor(inline("fill") || attr("fill"))) return false;
  return [attr, inline].every((get) =>
    fullOpacity(get("opacity")) && fullOpacity(get("fill-opacity")) &&
    get("display") !== "none" && !["hidden", "collapse"].includes(get("visibility")),
  );
}

function resolveColors(css: string, palette: DiagramPalette): string {
  if (!css.includes("--d-") && !css.includes("\\")) return css;
  // CSS tokens distinguish a var() call from a string or comment, including nested fallbacks.
  const tokens = tokenize({ css }).filter((token) => !isTokenWhiteSpaceOrComment(token));
  let resolved = "";
  let start = 0;
  for (let i = 0; i < tokens.length; i++) {
    const fn = tokens[i]!;
    if (fn[0] !== TokenType.Function || fn[4].value.toLowerCase() !== "var") continue;
    const name = tokens[i + 1];
    const next = tokens[i + 2]?.[0];
    if (name?.[0] !== TokenType.Ident || (next !== TokenType.CloseParen && next !== TokenType.Comma)) continue;
    const variable = name[4].value;
    if (!Object.hasOwn(DIAGRAM_VAR_MAP, variable)) continue;

    let depth = 1;
    while (++i < tokens.length) {
      const token = tokens[i]!;
      if (token[0] === TokenType.Function || token[0] === TokenType.OpenParen) depth++;
      if (token[0] === TokenType.CloseParen && --depth === 0) {
        resolved += css.slice(start, fn[2]) + palette[DIAGRAM_VAR_MAP[variable]!];
        start = token[3] + 1;
        break;
      }
    }
  }
  return resolved + css.slice(start);
}

function applyPalette(root: Element, palette: DiagramPalette): boolean {
  let used = false;
  const attributes = [...COLOR_ATTRIBUTES, "style"];
  for (const element of [root, ...root.querySelectorAll("*")]) {
    for (const name of attributes) {
      const value = element.getAttribute(name);
      if (!value) continue;
      const resolved = resolveColors(value, palette);
      if (value === resolved) continue;
      element.setAttribute(name, resolved);
      used = true;
    }
    if (element.localName === "style" && element.textContent) {
      const resolved = resolveColors(element.textContent, palette);
      if (resolved === element.textContent) continue;
      element.textContent = resolved;
      used = true;
    }
  }
  return used;
}

export function prepareSvg(
  source: string,
  options: { theme?: DiagramTheme; forExport?: boolean; isMermaid?: boolean } = {},
): PreparedSvg {
  const root = sanitizedRoot(source);
  const palette = DIAGRAM_PALETTE[options.forExport ? "light" : options.theme ?? currentDiagramTheme()];
  const usedDiagramVars = applyPalette(root, palette);
  const box = viewBox(root);
  const { width, height } = dimensions(root, box);
  if (options.forExport && usedDiagramVars && box && !hasBackdrop(root, box)) {
    prependBackdrop(root, box, palette.bg);
  }
  const title = Array.from(root.children).find((child) => child.localName === "title")
    ?.textContent?.trim().replace(/\s+/g, " ").slice(0, 120) || null;
  return {
    svg: new XMLSerializer().serializeToString(root),
    themed: Boolean(options.isMermaid || usedDiagramVars),
    width,
    height,
    title,
  };
}
