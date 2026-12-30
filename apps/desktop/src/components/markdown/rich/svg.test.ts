import { expect, it } from "vitest";
import { currentDiagramTheme, DIAGRAM_PALETTE, DIAGRAM_VAR_MAP, diagramSystemFont } from "./diagramTheme";
import { hasSingleSvgRoot, prepareSvg, sanitizeSvg } from "./svg";

function rootOf(svg: string) {
  return new DOMParser().parseFromString(svg, "image/svg+xml").documentElement;
}

it("gives a viewBox-only image its intrinsic size without changing the sanitize-only API", () => {
  const input = '<svg viewBox="0 0 680 300"><path d="M0 0 H680"/></svg>';
  const result = prepareSvg(input);
  expect(result).toMatchObject({ themed: false, title: null, width: 680, height: 300 });
  const root = rootOf(result.svg);
  expect(root.namespaceURI).toBe("http://www.w3.org/2000/svg");
  expect(root.getAttribute("viewBox")).toBe("0 0 680 300");
  expect(root.getAttribute("width")).toBe("680");
  expect(root.getAttribute("height")).toBe("300");
  expect(rootOf(sanitizeSvg(input)).hasAttribute("width")).toBe(false);
});

it.each(['width="340"', 'height="150"', 'width="100%" height="150"', 'width="340" height="invalid"'])(
  "recovers a proportional pixel size from %s and the viewBox", (size) => {
    const result = prepareSvg(`<svg ${size} viewBox="0 0 680 300"/>`);
    expect(result).toMatchObject({ width: 340, height: 150 });
    const root = rootOf(result.svg);
    expect(root.getAttribute("width")).toBe("340");
    expect(root.getAttribute("height")).toBe("150");
  },
);

it("uses the unrounded pixel axis to scale a percentage dimension", () => {
  const result = prepareSvg('<svg viewBox="-8, 2, 411.7, 502.6" width="144.5px" height="100%"/>');
  expect(result).toMatchObject({ width: 144.5, height: 176 });
  expect(rootOf(result.svg).getAttribute("width")).toBe("144.5px");
  expect(rootOf(result.svg).getAttribute("height")).toBe("176");
  expect(prepareSvg('<svg viewBox="0 0 100 50" width="29" height="100%"/>').height).toBe(15);
});

it("recovers two missing axes and respects two explicit pixel dimensions", () => {
  expect(prepareSvg('<svg width="0" height="-1" viewBox="0 0 1e2 2.2e2"/>'))
    .toMatchObject({ width: 100, height: 220 });
  const result = prepareSvg('<svg width="12" height="25px" viewBox="0 0 200 100"/>');
  expect(result).toMatchObject({ width: 12, height: 25 });
  expect(rootOf(result.svg).getAttribute("height")).toBe("25px");
  expect(prepareSvg('<svg width="12" height="25px"/>')).toMatchObject({ width: 12, height: 25 });
});

it.each([
  ['width="10cm" height="5cm"', "10cm", "5cm"],
  ['width="25mm"', "25mm", null],
  ['height="1.2em"', null, "1.2em"],
  ['width="100%" height="2rem"', "100%", "2rem"],
  ['width="144px" height="72pt"', "144px", "72pt"],
] as const)("preserves non-pixel sizing in %s", (size, width, height) => {
  const result = prepareSvg(`<svg ${size} viewBox="0 0 200 100"/>`);
  expect(result).toMatchObject({ width: null, height: null });
  const root = rootOf(result.svg);
  expect(root.getAttribute("width")).toBe(width);
  expect(root.getAttribute("height")).toBe(height);
});

it.each(["", "0 0 1", "0 0 1 2 3", "0,0,,4", "0 0 2 0", "0 0 -1 2", "0 0 1e400 5", "NaN 0 1 2", "0 0 12px 5"])(
  "ignores invalid viewBox %j for intrinsic sizing and export paper", (box) => {
    const result = prepareSvg('<svg width="100%" viewBox="' + box + '" fill="var(--d-bg)"/>', { forExport: true });
    expect(result).toMatchObject({ themed: true, width: null, height: null });
    expect(result.svg).not.toContain("data-gx-backdrop");
  },
);

it("resolves palette references in attributes and CSS, including nested fallbacks and CJK text", () => {
  const input = '<svg viewBox="-8 -4 680 300" color="var(--d-ink, #26262a)">' +
    '<style>.zone { fill: var(--d-surface); stroke: var( --d-line, rgb(0, 0, 0) ); }</style>' +
    '<defs><linearGradient id="paint"><stop stop-color="var(--d-accent-soft)"/></linearGradient></defs>' +
    '<path fill="url(#paint)" stroke="var(--d-edge)" style="color:var(--d-blue); fill:var(--d-card)"/>' +
    '<text fill="var(--d-muted, var(--unknown))">入口</text></svg>';
  const dark = prepareSvg(input, { theme: "dark" });
  expect(dark.themed).toBe(true);
  const root = rootOf(dark.svg);
  expect(root.getAttribute("color")).toBe("#f4f2ef");
  expect(root.querySelector("style")?.textContent).toBe(".zone { fill: #262525; stroke: #4e4b49; }");
  expect(root.querySelector("stop")?.getAttribute("stop-color")).toBe("#382b27");
  expect(root.querySelector("path")?.getAttribute("fill")).toBe("url(#paint)");
  expect(root.querySelector("path")?.getAttribute("stroke")).toBe("#9e9a95");
  expect(root.querySelector("path")?.getAttribute("style")).toBe("color:#a2bfdc; fill:#2d2c2c");
  expect(root.querySelector("text")?.getAttribute("fill")).toBe("#ccc9c5");
  expect(root.querySelector("text")?.textContent).toBe("入口");
  expect(dark.svg).not.toContain("data-gx-backdrop");

  const light = prepareSvg(input, { theme: "dark", forExport: true });
  expect(light.svg).not.toContain("var(");
  const exported = rootOf(light.svg);
  expect(exported.getAttribute("color")).toBe("#26262a");
  const paper = exported.firstElementChild;
  expect(paper?.localName).toBe("rect");
  expect(paper?.getAttribute("fill")).toBe("#fbfaf8");
  expect(["x", "y", "width", "height"].map((name) => paper?.getAttribute(name)))
    .toEqual(["-8", "-4", "680", "300"]);
});

it("exports all 13 colors as concrete hex values and keeps an authored full-canvas background", () => {
  const names = Object.entries(DIAGRAM_VAR_MAP);
  expect(names).toHaveLength(13);
  const shapes = names.map(([name]) => '<circle fill="var(' + name + ')"/>').join("");
  const result = prepareSvg('<svg viewBox="0 0 80 40"><rect width="100%" height="100%" fill="var(--d-bg)"/>' +
    shapes + '</svg>', { forExport: true });
  const root = rootOf(result.svg);
  expect(root.querySelectorAll("rect")).toHaveLength(1);
  expect(root.querySelector("rect")?.getAttribute("fill")).toBe("#fbfaf8");
  expect(Array.from(root.querySelectorAll("circle"), (node) => node.getAttribute("fill")))
    .toEqual(names.map(([, key]) => DIAGRAM_PALETTE.light[key]));
  expect(result.svg).not.toContain("var(");
});

it("protects generated export paper from authored rectangle rules", () => {
  const { svg } = prepareSvg(`<svg viewBox="0 0 200 60">
    <style>rect{fill:var(--d-ink)}</style><rect width="20" height="20"/>
    <text x="30" y="20" fill="var(--d-ink)">Label</text>
  </svg>`, { forExport: true });
  const root = rootOf(svg);
  const paper = root.firstElementChild;
  expect(paper?.getAttribute("data-gx-backdrop")).toBe("1");
  expect(paper?.getAttribute("fill")).toBe("#fbfaf8");
  expect(paper?.getAttribute("style")).toBe(
    "fill:#fbfaf8 !important;stroke:none !important;opacity:1 !important;fill-opacity:1 !important",
  );
  expect(root.querySelector("style")?.textContent).toBe("rect{fill:#26262a}");
  expect(root.querySelector("text")?.textContent).toBe("Label");
});

it.each([
  'style="fill:none" stroke="var(--d-line)"',
  'fill="var(--d-bg)" opacity="0.5"',
  'fill="var(--d-bg)" fill-opacity="90%"',
  'fill="#fff" style="fill: transparent !important"',
  'fill="#fff" style="opacity: 0.4"',
  'style="fill: #fff; fill-opacity: .5"',
  'fill="#fff" visibility="hidden"',
  'fill="#fff" style="display:none"',
  'fill="none"',
  'fill="  Transparent  "',
  'fill="currentColor"',
  'fill="var(--unknown)"',
  'fill="rgba(0, 0, 0, 0.3)"',
  'fill="hsla(90, 50%, 10%, 0)"',
  'fill="rgb(0 0 0 / 50%)"',
  'fill="#fff0"',
  'style="fill: #fffffffe"',
  'class="from-sheet"',
])("adds paper behind a frame or uncertain fill with %s", (attributes) => {
  const { svg } = prepareSvg(`<svg viewBox="0 0 200 60">
    <style>.from-sheet { fill: var(--d-bg) }</style>
    <rect width="100%" height="100%" ${attributes}/><text fill="var(--d-ink)">Frame</text>
  </svg>`, { forExport: true });
  const root = rootOf(svg);
  expect(root.firstElementChild?.getAttribute("data-gx-backdrop")).toBe("1");
  expect(root.querySelectorAll("rect")).toHaveLength(2);
});

it.each(['fill="var(--d-bg)"', 'style="fill: var(--d-bg); opacity: 100%"', 'fill="#fffF"', 'fill="#ffffffFF"',
  'fill="rgba(255, 255, 255, 1)"', 'fill="white"'])(
  "recognizes an opaque first rectangle after metadata with %s", (attributes) => {
    const { svg } = prepareSvg(`<svg viewBox="-8 4 200 60">
      <title>Canvas</title><desc>Diagram</desc><defs/><metadata/><style>text { fill: var(--d-ink) }</style>
      <rect x="-8" y="4" width="200" height="60" ${attributes}/><text>Frame</text>
    </svg>`, { forExport: true });
    expect(svg).not.toContain("data-gx-backdrop");
  },
);

it.each([
  '<path d="M0 0 H20"/><rect width="200" height="60" fill="var(--d-bg)"/>',
  '<rect x="1" width="200" height="60" fill="var(--d-bg)"/>',
  '<rect width="200" height="30" fill="var(--d-bg)"/>',
])("requires the first painted child to cover the viewBox for %s", (content) => {
  const { svg } = prepareSvg(`<svg viewBox="0 0 200 60">${content}</svg>`, { forExport: true });
  expect(rootOf(svg).firstElementChild?.getAttribute("data-gx-backdrop")).toBe("1");
});

it("leaves unrelated variables, CSS strings, comments and visible text alone", () => {
  const input = '<svg viewBox="0 0 80 40" fill="var(--unknown)" stroke="var(--d-ink-extra)">' +
    '<style>/* var(--d-bg) */ text { font-family: "var(--d-card)"; color: var(--d-INK) }</style>' +
    '<text>var(--d-green)</text></svg>';
  const result = prepareSvg(input, { theme: "dark", forExport: true });
  expect(result.themed).toBe(false);
  expect(result.svg).toContain("var(--unknown)");
  expect(result.svg).toContain("var(--d-ink-extra)");
  expect(result.svg).not.toContain("data-gx-backdrop");
  expect(rootOf(result.svg).querySelector("text")?.textContent).toBe("var(--d-green)");
  expect(prepareSvg(input, { isMermaid: true }).themed).toBe(true);
});

it("selects the current document theme by default and uses a self-contained font stack", () => {
  const { dataset } = document.documentElement;
  const before = dataset.theme;
  try {
    delete dataset.theme;
    expect(currentDiagramTheme()).toBe("light");
    dataset.theme = "dark";
    expect(currentDiagramTheme()).toBe("dark");
    expect(prepareSvg('<svg fill="var(--d-green)"/>').svg).toContain('fill="#9fc8af"');
    expect(diagramSystemFont()).toContain('"Noto Sans CJK SC"');
    expect(diagramSystemFont()).not.toContain("Inter");
  } finally {
    if (before === undefined) delete dataset.theme;
    else dataset.theme = before;
  }
});

it("uses only the first direct title and bounds the normalized plain text", () => {
  const source = '<svg><g><title>Nested label</title></g><title>  Steps\n  A &amp; B  </title><title>Later</title></svg>';
  expect(prepareSvg(source).title).toBe("Steps A & B");
  expect(prepareSvg("<svg><g><title>Nested</title></g></svg>").title).toBeNull();
  expect(prepareSvg("<svg><title>  </title></svg>").title).toBeNull();
  expect(prepareSvg("<svg><title>" + "図".repeat(130) + "</title></svg>").title).toBe("図".repeat(120));
});

it("sanitizes before detecting colors and preserves only local paint and link references", () => {
  const input = '<svg viewBox="0 0 40 10" onload="run()" xml:base="https://assets.invalid/">' +
    '<script>run()</script><foreignObject><p style="color:var(--d-ink)">html</p></foreignObject>' +
    '<stop color="url(https://assets.invalid/color)" stop-color="url(https://assets.invalid/stop)"/>' +
    '<style>.zone { fill: url(https://assets.invalid/paint.svg); stroke: url("#edge") }</style>' +
    '<a href="https://assets.invalid/"><rect style="filter:url(https://assets.invalid/blur)" onclick="run()"/></a>' +
    '<a href="#edge"><path fill="url(https://assets.invalid/image)" marker-end="url(#tip)"/></a></svg>';
  const result = prepareSvg(input, { forExport: true });
  expect(result.themed).toBe(false);
  expect(result.svg).not.toMatch(/script|foreignObject|onload|onclick|xml:base|assets\.invalid|run\(\)/i);
  const root = rootOf(result.svg);
  expect(root.querySelector("style")?.textContent).toContain('url("#edge")');
  expect(root.querySelector("a[href]")?.getAttribute("href")).toBe("#edge");
  expect(root.querySelector("path")?.getAttribute("marker-end")).toBe("url(#tip)");
});

it.each(["<svg/><svg/>", "<div><svg/></div>", "<svg>", '<v:svg xmlns:v="http://www.w3.org/2000/svg"/>'])(
  "rejects malformed or non-single SVG roots in both APIs", (source) => {
    expect(hasSingleSvgRoot(source)).toBe(false);
    expect(() => sanitizeSvg(source)).toThrow("Expected a single SVG element");
    expect(() => prepareSvg(source)).toThrow("Expected a single SVG element");
  },
);
