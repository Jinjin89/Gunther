import mermaid from "mermaid";
import { expect, it, vi } from "vitest";
import { DIAGRAM_PALETTE, diagramSystemFont } from "./diagramTheme";
import { renderMermaid } from "./renderMermaid";
import { prepareSvg } from "./svg";

const flow = "flowchart LR\n  A[Start] --> B[Done]";
const overrides = {
  htmlLabels: true,
  securityLevel: "loose",
  theme: "forest",
  look: "neo",
  themeCSS: "text { fill: red; }",
  fontFamily: "monospace",
  fontSize: 36,
  arrowMarkerAbsolute: true,
  themeVariables: { primaryColor: "#112233", fontSize: "36px", dropShadow: "drop-shadow(1px 1px 2px #777)" },
  flowchart: { htmlLabels: true, useMaxWidth: true, curve: "linear", nodeSpacing: 8, rankSpacing: 8, padding: 4 },
  sequence: { mirrorActors: true, actorMargin: 4, messageMargin: 4 },
};

it.each([
  ["light", "frontmatter", `---\nconfig: ${JSON.stringify(overrides)}\n---`],
  ["dark", "init directive", `%%{init: ${JSON.stringify(overrides)}}%%`],
] as const)("keeps the %s Margin theme after parsing a diagram's %s", async (theme, _kind, config) => {
  const effectiveConfig = vi.fn();
  vi.spyOn(mermaid, "render").mockImplementation(async (_id, source) => {
    // Use the real configuration parser without depending on SVG layout in jsdom.
    await mermaid.parse(source);
    effectiveConfig(mermaid.mermaidAPI.getConfig());
    return { diagramType: "flowchart", svg: '<svg viewBox="-8.5 -12 250.25 104"><g/></svg>' };
  });

  const markup = await renderMermaid(`${config}\n${flow}`, theme);
  const p = DIAGRAM_PALETTE[theme];
  expect(effectiveConfig).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
    htmlLabels: false,
    securityLevel: "strict",
    theme: "base",
    look: "classic",
    arrowMarkerAbsolute: false,
    fontFamily: diagramSystemFont(),
    flowchart: expect.objectContaining({
      htmlLabels: false, useMaxWidth: false, curve: "basis",
      nodeSpacing: 34, rankSpacing: 46, padding: 12, diagramPadding: 16,
    }),
    sequence: expect.objectContaining({
      useMaxWidth: false, mirrorActors: false, actorMargin: 44, messageMargin: 32,
    }),
    themeVariables: expect.objectContaining({
      background: p.bg,
      primaryColor: p.card, primaryBorderColor: p.line, primaryTextColor: p.ink,
      textColor: p.ink, nodeTextColor: p.ink, titleColor: p.ink,
      secondaryColor: p.surface, secondaryBorderColor: p.line, secondaryTextColor: p.ink,
      tertiaryColor: p.accentSoft, tertiaryBorderColor: p.accent, tertiaryTextColor: p.ink,
      lineColor: p.edge, arrowheadColor: p.edge, edgeLabelBackground: p.bg,
      clusterBkg: p.surface, clusterBorder: p.line,
      actorBkg: p.card, actorBorder: p.line, actorTextColor: p.ink,
      signalColor: p.edge, signalTextColor: p.ink,
      noteBkgColor: p.accentSoft, noteBorderColor: p.accent, noteTextColor: p.ink,
      fontFamily: diagramSystemFont(), fontSize: "14px", dropShadow: "none",
    }),
    secure: expect.arrayContaining([
      ...(mermaid.mermaidAPI.defaultConfig.secure ?? []), "htmlLabels", "theme", "look", "dropShadow",
      "themeVariables", "themeCSS", "fontFamily", "fontSize", "layout", "arrowMarkerAbsolute",
      "useMaxWidth", "curve", "nodeSpacing", "rankSpacing", "padding", "diagramPadding", "mirrorActors",
    ]),
  }));
  expect(mermaid.mermaidAPI.getConfig().themeCSS).toBe(mermaid.mermaidAPI.defaultConfig.themeCSS);

  const root = new DOMParser().parseFromString(markup, "image/svg+xml").documentElement;
  const paper = root.firstElementChild;
  expect(paper?.localName).toBe("rect");
  expect(paper?.getAttribute("data-gx-backdrop")).toBe("1");
  expect(paper?.getAttribute("fill")).toBe(theme === "light" ? "#fbfaf8" : "#202020");
  expect(["x", "y", "width", "height"].map((name) => paper?.getAttribute(name)))
    .toEqual(["-8.5", "-12", "250.25", "104"]);
  const prepared = prepareSvg(markup, { theme, isMermaid: true });
  expect(prepared.themed).toBe(true);
  expect(prepared.svg.match(/data-gx-backdrop=/g)).toHaveLength(1);
});

it("waits for fonts, tolerates a failed font load and cleans up the measurement container", async () => {
  const descriptor = Object.getOwnPropertyDescriptor(document, "fonts");
  let rejectFonts!: (error: Error) => void;
  const ready = new Promise<FontFaceSet>((_, reject) => { rejectFonts = reject; });
  const getFonts = vi.fn(() => ({ ready }));
  Object.defineProperty(document, "fonts", { configurable: true, get: getFonts });
  try {
    const render = vi.spyOn(mermaid, "render").mockImplementation(async (_id, _source, container) => {
      expect(container?.isConnected).toBe(true);
      expect(container).toHaveStyle({ visibility: "hidden" });
      expect(container?.getAttribute("aria-hidden")).toBe("true");
      return { diagramType: "flowchart", svg: '<svg viewBox="0 0 0 40"/>' };
    });
    const drawing = renderMermaid(flow);
    await vi.waitFor(() => expect(getFonts).toHaveBeenCalled());
    expect(render).not.toHaveBeenCalled();
    rejectFonts(new Error("Font unavailable"));
    expect(await drawing).not.toContain("data-gx-backdrop");
    expect(render.mock.calls[0]?.[2]?.isConnected).toBe(false);
  } finally {
    if (descriptor) Object.defineProperty(document, "fonts", descriptor);
    else Reflect.deleteProperty(document, "fonts");
  }
});
