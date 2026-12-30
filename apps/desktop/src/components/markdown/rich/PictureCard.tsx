import { Download, Maximize2, X } from "lucide-react";
import { createContext, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import { prepareStaticFragment, type PreparedStaticFragment } from "../../../design/staticFragment";
import { saveBlob } from "../../../saveBlob";
import { useEscape } from "../../../shortcuts/shortcuts";
import { useModalFocusTrap } from "../../../shortcuts/useModalFocusTrap";
import { ImageLightbox } from "../../ImageLightbox";
import { CodeBlock, CopyCodeButton, PrintCodeContext, type CodeBlockProps } from "./CodeBlock";
import { LiveMarkdownContext } from "./components";
import { currentDiagramTheme, DIAGRAM_PALETTE, VISUAL_FONT_STACKS, type DiagramTheme } from "./diagramTheme";
import { renderMermaid } from "./renderMermaid";
import { prepareSvg, type PreparedSvg } from "./svg";

type PictureFormat = "mermaid" | "svg" | "visual";

type Picture = Omit<PreparedSvg, "svg"> & {
  url: string;
  release: () => void;
};
type Drawing = { code: string; format: "mermaid" | "svg"; theme: DiagramTheme } & (
  { picture: Picture; error?: never } |
  { picture?: never; error: string }
);

const FILENAME = "diagram.svg";
const TALL_VISUAL_HEIGHT = 640;
export const PictureCardsContext = createContext(true);

function watchTheme(update: () => void) {
  const observer = new MutationObserver(update);
  observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  return () => observer.disconnect();
}

function useDiagramTheme() {
  return useSyncExternalStore(watchTheme, currentDiagramTheme, currentDiagramTheme);
}

function svgBlob(svg: string) {
  return new Blob([svg], { type: "image/svg+xml" });
}

function visualHostCss(theme: DiagramTheme, paper: boolean): string {
  const p = paper ? DIAGRAM_PALETTE.light : DIAGRAM_PALETTE[theme];
  return [
    `:host { display: block; width: 100%; min-width: 0; contain: content; isolation: isolate; overflow-x: auto; color: ${p.ink}; font-family: ${VISUAL_FONT_STACKS.sans}; font-size: 14px; line-height: 1.5; }`,
    `*, *::before, *::after { box-sizing: border-box; }`,
    `svg { max-width: 100%; height: auto; }`,
    `table { width: 100%; border-collapse: collapse; font-size: 13px; }`,
    `th, td { padding: 6px 10px; border-bottom: 1px solid ${p.line}; text-align: left; vertical-align: top; }`,
    `th { font-weight: 600; color: ${p.muted}; }`,
    `code, pre { font-family: ${VISUAL_FONT_STACKS.mono}; font-size: 12.5px; }`,
    `pre { margin: 0; padding: 10px 12px; overflow-x: auto; background: ${p.surface}; border-radius: 6px; }`,
  ].join(" ");
}

function errorSummary(error: unknown): string {
  const message = error && typeof error === "object" && "message" in error ? error.message : error;
  return String(message).split(/\r\n?|\n/, 1)[0] || "Unknown error";
}

function VisualSurface({ prepared, theme, className, printing = false, onTallChange, onOverflowChange }: {
  prepared: PreparedStaticFragment;
  theme: DiagramTheme;
  className?: string;
  printing?: boolean;
  onTallChange?: (tall: boolean) => void;
  onOverflowChange?: (overflows: boolean) => void;
}) {
  const host = useRef<HTMLDivElement>(null);
  const printOuter = useRef<HTMLDivElement>(null);
  const printInner = useRef<HTMLDivElement>(null);
  const paper = !prepared.themed;
  const effectiveTheme: DiagramTheme = paper ? "light" : theme;
  const [scrollable, setScrollable] = useState(false);

  useLayoutEffect(() => {
    const element = host.current;
    if (!element) return;
    const root = element.shadowRoot ?? element.attachShadow({ mode: "open" });
    const reset = document.createElement("style");
    const baseCss = visualHostCss(effectiveTheme, paper);
    reset.textContent = printing ? `${baseCss} :host { overflow: visible; }` : baseCss;
    root.replaceChildren(reset, prepared.instantiate(document, effectiveTheme));
  }, [prepared, effectiveTheme, paper, printing]);

  useLayoutEffect(() => {
    if (!printing) return;
    const element = host.current;
    const outer = printOuter.current;
    const inner = printInner.current;
    if (!element || !outer || !inner) return;
    let alive = true;
    const fitPrint = () => {
      if (!alive) return;
      inner.style.transform = "";
      inner.style.transformOrigin = "";
      inner.style.width = "";
      outer.style.height = "";
      const containerWidth = outer.clientWidth;
      const naturalWidth = element.scrollWidth;
      if (naturalWidth > containerWidth && containerWidth > 0) {
        const ratio = containerWidth / naturalWidth;
        inner.style.width = `${naturalWidth}px`;
        inner.style.transformOrigin = "top left";
        inner.style.transform = `scale(${ratio})`;
        outer.style.height = `${Math.ceil(inner.scrollHeight * ratio)}px`;
      }
    };
    fitPrint();
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(fitPrint);
    observer?.observe(outer);
    window.addEventListener("beforeprint", fitPrint);
    void document.fonts?.ready.then(fitPrint).catch(() => undefined);
    return () => {
      alive = false;
      observer?.disconnect();
      window.removeEventListener("beforeprint", fitPrint);
    };
  }, [prepared, effectiveTheme, printing]);

  useEffect(() => {
    if (printing) return;
    const element = host.current;
    if (!element) return;
    const check = () => {
      const tall = element.getBoundingClientRect().height > TALL_VISUAL_HEIGHT;
      const wide = element.scrollWidth > element.clientWidth + 1;
      onTallChange?.(tall);
      onOverflowChange?.(wide);
      setScrollable(tall || wide);
    };
    check();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(check);
    observer.observe(element);
    return () => observer.disconnect();
  }, [prepared, effectiveTheme, printing, onTallChange, onOverflowChange]);

  const surface = (
    <div
      ref={host}
      className={className ? `gx-visual-host ${className}` : "gx-visual-host"}
      tabIndex={!printing && scrollable ? 0 : undefined}
      role={!printing && scrollable ? "region" : undefined}
      aria-label={!printing && scrollable ? "Visual (scrollable)" : undefined}
    />
  );

  if (printing) {
    return (
      <div ref={printOuter} className="gx-visual-print-outer">
        <div ref={printInner} className="gx-visual-print-inner">{surface}</div>
      </div>
    );
  }
  return surface;
}

function VisualLightbox({ prepared, theme, code, title, onClose }: {
  prepared: PreparedStaticFragment;
  theme: DiagramTheme;
  code: string;
  title: string;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDivElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  useModalFocusTrap(dialog, true, closeButton);
  useEscape(onClose);
  const paper = !prepared.themed;
  return createPortal(
    <div ref={dialog} className="gx-lightbox" role="dialog" aria-modal="true" aria-label={title} tabIndex={-1}
      onClick={(event) => event.stopPropagation()}
      onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <div className="gx-lightbox-bar">
        <span>{title}</span>
        <CopyCodeButton code={code} label="Copy source" />
        <button ref={closeButton} type="button" onClick={onClose} aria-label="Close" title="Close  Esc"><X size={16} /></button>
      </div>
      <div className="gx-lightbox-stage gx-lightbox-visual-stage" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
        <div className={`gx-lightbox-visual${paper ? " is-paper" : ""}`} data-diagram-surface={paper ? "paper" : "themed"}>
          <VisualSurface prepared={prepared} theme={theme} />
        </div>
      </div>
    </div>,
    document.body,
  );
}

function formatFor(language: string | null): PictureFormat {
  const lower = language?.toLowerCase();
  if (lower === "visual") return "visual";
  if (lower === "mermaid") return "mermaid";
  return "svg";
}

function VisualCard({ code, language, closed }: CodeBlockProps) {
  const printing = useContext(PrintCodeContext);
  const showPictures = useContext(PictureCardsContext);
  const isLive = useContext(LiveMarkdownContext);
  const theme = useDiagramTheme();
  const [showCode, setShowCode] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [isTall, setIsTall] = useState(false);

  const parsed = useMemo<{ prepared: PreparedStaticFragment; error?: never } | { prepared?: never; error: string } | undefined>(() => {
    if (!closed || !showPictures) return undefined;
    try {
      return { prepared: prepareStaticFragment(code, "visual") };
    } catch (error) {
      return { error: `Couldn't draw this visual: ${errorSummary(error)}` };
    }
  }, [code, closed, showPictures]);

  if (!showPictures) return <CodeBlock code={code} language={language} closed={closed} />;

  if (printing) {
    if (!closed || !parsed?.prepared) return <CodeBlock code={code} language={language} closed={closed} />;
    return (
      <figure className="gx-md-picture is-printing">
        <div className="gx-md-picture-canvas gx-visual-canvas" data-diagram-surface={parsed.prepared.themed ? "themed" : "paper"}>
          <VisualSurface prepared={parsed.prepared} theme="light" printing />
        </div>
      </figure>
    );
  }

  const incomplete = !closed && !isLive;
  const loading = !closed && isLive;
  const prepared = parsed?.prepared;
  const errorMessage = incomplete ? "Incomplete visual — showing source." : parsed?.error;
  const showingCode = showCode || incomplete || !!parsed?.error;
  const surface = prepared && !prepared.themed ? "paper" : "themed";

  return (
    <figure className="gx-md-picture">
      <figcaption className="gx-md-picture-toolbar" onClick={(event) => event.stopPropagation()}>
        <div className="gx-md-picture-switch" role="group" aria-label="Visual view">
          <button type="button" aria-pressed={!showingCode} disabled={incomplete || !!parsed?.error} onClick={() => setShowCode(false)}>Visual</button>
          <button type="button" aria-pressed={showingCode} onClick={() => setShowCode(true)}>Code</button>
        </div>
        <div className="gx-md-picture-actions">
          <CopyCodeButton code={code} label="Copy source" />
          <button type="button" aria-label="Expand" title="Expand" disabled={!prepared} onClick={() => setExpanded(true)}>
            <Maximize2 size={12} />
          </button>
        </div>
      </figcaption>
      {errorMessage && <div className="gx-md-picture-status" role="status">{errorMessage}</div>}
      {showingCode ? <CodeBlock code={code} language={language} closed={closed} showHeader={false} />
        : loading || !prepared ? <div className="gx-md-picture-loading" role="status">Drawing visual…</div>
        : <div className="gx-md-picture-canvas gx-visual-canvas" data-diagram-surface={surface}
          data-diagram-tall={isTall ? "true" : undefined}>
          <VisualSurface prepared={prepared} theme={theme} onTallChange={setIsTall} />
        </div>}
      {expanded && prepared && <VisualLightbox prepared={prepared} theme={theme} code={code} title="Visual" onClose={() => setExpanded(false)} />}
    </figure>
  );
}

function ImageDiagramCard({ code, language, closed, format }: CodeBlockProps & { format: "mermaid" | "svg" }) {
  const printing = useContext(PrintCodeContext);
  const showPictures = useContext(PictureCardsContext);
  const isLive = useContext(LiveMarkdownContext);
  const mermaid = format === "mermaid";
  const title = mermaid ? "Mermaid diagram" : "SVG diagram";
  const theme = useDiagramTheme();
  const effectiveTheme: DiagramTheme = printing ? "light" : theme;
  const [drawing, setDrawing] = useState<Drawing>();
  const [showCode, setShowCode] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [saveState, setSaveState] = useState<"idle" | "saving" | "failed">("idle");
  const saveGeneration = useRef(0);

  // A save belongs to the mounted source across theme redraws. Invalidate it before any pending write can resume.
  useLayoutEffect(() => {
    setSaveState("idle");
    return () => { saveGeneration.current++; };
  }, [code, format]);

  // Synchronous SVG preparation so print previews render immediately in light theme.
  const syncSvg = useMemo(() => {
    if (!closed || !showPictures || mermaid) return undefined;
    try {
      return { prepared: prepareSvg(code, { theme: effectiveTheme, isMermaid: false }) };
    } catch (error) {
      return { error: `Couldn't draw this picture: ${errorSummary(error)}` };
    }
  }, [code, closed, showPictures, mermaid, effectiveTheme]);

  useLayoutEffect(() => {
    if (mermaid) return;
    if (!closed || !showPictures) {
      setDrawing(undefined);
      return;
    }
    if (syncSvg?.error) {
      setDrawing({ code, format, theme: effectiveTheme, error: syncSvg.error });
      return;
    }
    if (!syncSvg?.prepared) return;
    const { svg, ...metadata } = syncSvg.prepared;
    const url = URL.createObjectURL(svgBlob(svg));
    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      URL.revokeObjectURL(url);
    };
    setDrawing({ code, format, theme: effectiveTheme, picture: { ...metadata, url, release } });
    return release;
  }, [code, closed, format, mermaid, showPictures, effectiveTheme, syncSvg]);

  useEffect(() => {
    if (!mermaid) return;
    setDrawing(undefined);
    if (!closed || !showPictures || printing) return;

    let active = true;
    let url: string | undefined;
    const release = () => {
      active = false;
      if (url) URL.revokeObjectURL(url);
      url = undefined;
    };
    const draw = async () => {
      try {
        const source = await renderMermaid(code, theme);
        if (!active) return;
        const { svg, ...metadata } = prepareSvg(source, { theme, isMermaid: true });
        url = URL.createObjectURL(svgBlob(svg));
        setDrawing({ code, format: "mermaid", theme, picture: { ...metadata, url, release } });
      } catch (error) {
        if (!active) return;
        setDrawing({ code, format: "mermaid", theme, error: `Couldn't draw this diagram: ${errorSummary(error)}` });
      }
    };
    void draw();
    return release;
  }, [code, closed, mermaid, showPictures, printing, theme]);

  if (!showPictures) return <CodeBlock code={code} language={language} closed={closed} />;

  const current = closed && drawing?.code === code && drawing.format === format && drawing.theme === effectiveTheme ? drawing : undefined;
  const picture = current?.picture;

  if (printing) {
    if (mermaid || !closed || syncSvg?.error || !picture) return <CodeBlock code={code} language={language} closed={closed} />;
    return (
      <figure className="gx-md-picture is-printing">
        <div className="gx-md-picture-canvas" data-diagram-surface={picture.themed ? "themed" : "paper"}>
          <img src={picture.url} alt={picture.title ?? title}
            style={picture.width ? { "--gx-picture-width": `${picture.width}px` } as CSSProperties : undefined} />
        </div>
      </figure>
    );
  }

  const incomplete = !closed && !isLive;
  const errorMessage = incomplete ? "Incomplete diagram — showing source." : current?.error;
  const showingCode = showCode || incomplete || !!current?.error;
  const isTall = picture?.height != null && (picture.height > 620 || (picture.width != null && picture.height > picture.width * 1.8));

  function resizePicture(url: string, size: Pick<Picture, "width" | "height">) {
    setDrawing((previous) => previous?.picture?.url === url
      ? { code, format, theme: effectiveTheme, picture: { ...previous.picture, ...size } } : previous);
  }

  async function saveSvg() {
    if (!picture || saveState === "saving") return;
    const token = saveGeneration.current;
    const isCurrent = () => saveGeneration.current === token;
    setSaveState("saving");
    try {
      const source = mermaid ? await renderMermaid(code, "light") : code;
      if (!isCurrent()) return;
      const { svg } = prepareSvg(source, { theme: "light", forExport: true, isMermaid: mermaid });
      await saveBlob(svgBlob(svg), FILENAME, { shouldCommit: isCurrent });
      if (isCurrent()) setSaveState("idle");
    } catch {
      if (isCurrent()) setSaveState("failed");
    }
  }

  return (
    <figure className="gx-md-picture">
      <figcaption className="gx-md-picture-toolbar" onClick={(event) => event.stopPropagation()}>
        <div className="gx-md-picture-switch" role="group" aria-label={`${title} view`}>
          <button type="button" aria-pressed={!showingCode} disabled={incomplete || !!current?.error} onClick={() => setShowCode(false)}>Picture</button>
          <button type="button" aria-pressed={showingCode} onClick={() => setShowCode(true)}>Code</button>
        </div>
        <div className="gx-md-picture-actions">
          <CopyCodeButton code={code} label="Copy source" />
          <button type="button" aria-label="Save SVG" title="Save SVG" disabled={!picture || saveState === "saving"}
            onClick={() => void saveSvg()}>
            <Download size={12} />
          </button>
          <button type="button" aria-label="Expand" title="Expand" disabled={!picture} onClick={() => setExpanded(true)}>
            <Maximize2 size={12} />
          </button>
        </div>
      </figcaption>
      {errorMessage && <div className="gx-md-picture-status" role="status">{errorMessage}</div>}
      {picture && saveState === "failed" && <div className="gx-md-picture-status" role="status">Could not save this diagram.</div>}
      {showingCode ? <CodeBlock code={code} language={language} closed={closed} showHeader={false} />
        : !picture ? <div className="gx-md-picture-loading" role="status">Drawing diagram…</div>
        : <div className="gx-md-picture-canvas" data-diagram-surface={picture.themed ? "themed" : "paper"}
          data-diagram-tall={isTall ? "true" : undefined} role={isTall ? "region" : undefined}
          tabIndex={isTall ? 0 : undefined} aria-label={isTall ? `${picture.title ?? title} (scrollable)` : undefined}>
          <img key={picture.url} src={picture.url} alt={picture.title ?? title}
            style={picture.width ? { "--gx-picture-width": `${picture.width}px` } as CSSProperties : undefined}
            onClick={(event) => { event.stopPropagation(); setExpanded(true); }}
            onLoad={({ currentTarget: image }) => {
              const width = image.naturalWidth || picture.width;
              const height = image.naturalHeight || picture.height;
              if (width !== picture.width || height !== picture.height) resizePicture(picture.url, { width, height });
            }}
            onError={() => {
              picture.release();
              setDrawing((previous) => previous?.picture?.url === picture.url
                ? { code, format, theme: effectiveTheme, error: "Could not display this diagram." } : previous);
            }} />
        </div>}
      {expanded && picture && <ImageLightbox url={picture.url} title={picture.title ?? title}
        onDownload={() => void saveSvg()} downloading={saveState === "saving"}
        imageClassName={picture.themed ? "gx-lightbox-picture" : "gx-lightbox-picture is-paper"} onClose={() => setExpanded(false)} />}
    </figure>
  );
}

export function PictureCard(props: CodeBlockProps) {
  const format = formatFor(props.language);
  if (format === "visual") return <VisualCard {...props} />;
  return <ImageDiagramCard {...props} format={format} />;
}
