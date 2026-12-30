import { currentDiagramTheme, DIAGRAM_PALETTE, diagramSystemFont, type DiagramTheme } from "./diagramTheme";
import { withMermaidBackdrop } from "./svg";

let queue: Promise<unknown> = Promise.resolve();
let nextId = 0;

export function renderMermaid(source: string, theme: DiagramTheme = currentDiagramTheme()): Promise<string> {
  // Mermaid's configuration and drawing state are global. Keep them in one queue.
  const drawing = queue.then(async () => {
    const { default: mermaid } = await import("mermaid");
    const defaults = mermaid.mermaidAPI.defaultConfig;
    const { maxTextSize } = defaults;
    if (maxTextSize !== undefined && source.length > maxTextSize) {
      throw new Error(`Mermaid diagrams are limited to ${maxTextSize} characters.`);
    }

    await document.fonts?.ready.catch(() => undefined);
    const p = DIAGRAM_PALETTE[theme];
    const fontFamily = diagramSystemFont();
    const sizes = Object.fromEntries(Object.entries(defaults).flatMap(([name, config]) =>
      config && typeof config === "object" && "useMaxWidth" in config ? [[name, { useMaxWidth: false }]] : [],
    ));
    mermaid.initialize({
      ...sizes,
      startOnLoad: false,
      securityLevel: "strict",
      secure: [
        ...(defaults.secure ?? []), "htmlLabels", "theme", "look", "dropShadow", "useMaxWidth",
        "themeVariables", "themeCSS", "fontFamily", "fontSize", "layout", "arrowMarkerAbsolute",
        "curve", "nodeSpacing", "rankSpacing", "padding", "diagramPadding", "mirrorActors",
        "actorMargin", "messageMargin",
      ],
      htmlLabels: false,
      flowchart: {
        htmlLabels: false, useMaxWidth: false, curve: "basis",
        nodeSpacing: 34, rankSpacing: 46, padding: 12, diagramPadding: 16,
      },
      sequence: { useMaxWidth: false, mirrorActors: false, actorMargin: 44, messageMargin: 32 },
      theme: "base",
      look: "classic",
      themeVariables: {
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
        fontFamily, fontSize: "14px", dropShadow: "none",
      },
      fontFamily,
      fontSize: 14,
      suppressErrorRendering: true,
    });
    const container = document.createElement("div");
    container.style.position = "absolute";
    container.style.visibility = "hidden";
    container.setAttribute("aria-hidden", "true");
    document.body.append(container);
    try {
      const { svg } = await mermaid.render(`gx-mermaid-${++nextId}`, source, container);
      return withMermaidBackdrop(svg, p.bg);
    } finally {
      container.remove();
    }
  });
  queue = drawing.catch(() => undefined);
  return drawing;
}
