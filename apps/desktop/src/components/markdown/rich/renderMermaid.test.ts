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
] as const)("keeps security and sizing invariants in %s theme after parsing a diagram's %s", async (theme, _kind, config) => {
  const effectiveConfig = vi.fn();
  vi.spyOn(mermaid, "render").mockImplementation(async (_id, source) => {
    // Use the real configuration parser without depending on SVG layout in jsdom.
    await mermaid.parse(source);
    effectiveConfig(mermaid.mermaidAPI.getConfig());
    return { diagramType: "flowchart", svg: '<svg viewBox="-8.5 -12 250.25 104"><g/></svg>' };
  });

  const markup = await renderMermaid(`${config}\n${flow}`, theme);
  expect(effectiveConfig).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
    htmlLabels: false,
    securityLevel: "strict",
    arrowMarkerAbsolute: false,
    flowchart: expect.objectContaining({ htmlLabels: false, useMaxWidth: false }),
    sequence: expect.objectContaining({ useMaxWidth: false }),
    secure: expect.arrayContaining([
      ...(mermaid.mermaidAPI.defaultConfig.secure ?? []), "securityLevel", "startOnLoad", "htmlLabels", "useMaxWidth", "maxTextSize", "maxEdges",
      "themeCSS", "arrowMarkerAbsolute",
    ]),
  }));
  const secureKeys = mermaid.mermaidAPI.getConfig().secure ?? [];
  for (const unlocked of ["theme", "look", "dropShadow", "themeVariables", "fontFamily", "fontSize", "curve", "nodeSpacing", "rankSpacing", "padding", "diagramPadding", "mirrorActors", "actorMargin", "messageMargin"]) {
    expect(secureKeys, unlocked).not.toContain(unlocked);
  }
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

it("applies the Margin baseline palette when the diagram supplies no overrides", async () => {
  const effectiveConfig = vi.fn();
  vi.spyOn(mermaid, "render").mockImplementation(async (_id, source) => {
    await mermaid.parse(source);
    effectiveConfig(mermaid.mermaidAPI.getConfig());
    return { diagramType: "flowchart", svg: '<svg viewBox="0 0 100 40"><g/></svg>' };
  });
  await renderMermaid(flow, "dark");
  const p = DIAGRAM_PALETTE.dark;
  expect(effectiveConfig).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
    theme: "base",
    look: "classic",
    fontFamily: diagramSystemFont(),
    themeVariables: expect.objectContaining({
      background: p.bg, primaryColor: p.card, primaryBorderColor: p.line, primaryTextColor: p.ink,
      fontFamily: diagramSystemFont(), fontSize: "14px", dropShadow: "none",
    }),
  }));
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
