import { Download, Maximize2 } from "lucide-react";
import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type CSSProperties } from "react";
import { saveBlob } from "../../../saveBlob";
import { ImageLightbox } from "../../ImageLightbox";
import { CodeBlock, CopyCodeButton, PrintCodeContext, type CodeBlockProps } from "./CodeBlock";
import { currentDiagramTheme, type DiagramTheme } from "./diagramTheme";
import { renderMermaid } from "./renderMermaid";
import { prepareSvg, type PreparedSvg } from "./svg";

type Picture = Omit<PreparedSvg, "svg"> & {
  url: string;
  release: () => void;
};
type Drawing = { code: string; mermaid: boolean; theme: DiagramTheme } & (
  { picture: Picture; error?: never } |
  { picture?: never; error: string }
);

const FILENAME = "diagram.svg";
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

export function PictureCard({ code, language, closed }: CodeBlockProps) {
  const printing = useContext(PrintCodeContext);
  const showPictures = useContext(PictureCardsContext) && !printing;
  const mermaid = language?.toLowerCase() === "mermaid";
  const title = mermaid ? "Mermaid diagram" : "SVG diagram";
  const theme = useDiagramTheme();
  const [drawing, setDrawing] = useState<Drawing>();
  const [showCode, setShowCode] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [saveState, setSaveState] = useState<"idle" | "saving" | "failed">("idle");
  const saveGeneration = useRef(0);

  // A save belongs to the mounted source across theme redraws. Invalidate it before any pending write can resume.
  useLayoutEffect(() => {
    setSaveState("idle");
    return () => { saveGeneration.current++; };
  }, [code, mermaid]);

  useEffect(() => {
    setDrawing(undefined);
    if (!closed || !showPictures) return;

    let active = true;
    let url: string | undefined;
    const release = () => {
      active = false;
      if (url) URL.revokeObjectURL(url);
      url = undefined;
    };
    const draw = async () => {
      try {
        const source = mermaid ? await renderMermaid(code, theme) : code;
        if (!active) return;
        const { svg, ...metadata } = prepareSvg(source, { theme, isMermaid: mermaid });
        url = URL.createObjectURL(svgBlob(svg));
        setDrawing({ code, mermaid, theme, picture: { ...metadata, url, release } });
      } catch (error) {
        if (!active) return;
        const message = error && typeof error === "object" && "message" in error ? error.message : error;
        const firstLine = String(message).split(/\r\n?|\n/, 1)[0];
        setDrawing({ code, mermaid, theme,
          error: `Couldn't draw this ${mermaid ? "diagram" : "picture"}: ${firstLine || "Unknown error"}` });
      }
    };
    void draw();
    return release;
  }, [code, closed, mermaid, showPictures, theme]);

  if (!showPictures) return <CodeBlock code={code} language={language} closed={closed} />;

  const current = closed && drawing?.code === code && drawing.mermaid === mermaid && drawing.theme === theme ? drawing : undefined;
  const picture = current?.picture;
  const showingCode = showCode || !!current?.error;
  const isTall = picture?.height != null && (picture.height > 620 || (picture.width != null && picture.height > picture.width * 1.8));

  function resizePicture(url: string, size: Pick<Picture, "width" | "height">) {
    setDrawing((previous) => previous?.picture?.url === url
      ? { code, mermaid, theme, picture: { ...previous.picture, ...size } } : previous);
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
          <button type="button" aria-pressed={!showingCode} disabled={!!current?.error} onClick={() => setShowCode(false)}>Picture</button>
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
      {current?.error && <div className="gx-md-picture-status" role="status">{current.error}</div>}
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
                ? { code, mermaid, theme, error: "Could not display this diagram." } : previous);
            }} />
        </div>}
      {expanded && picture && <ImageLightbox url={picture.url} title={picture.title ?? title}
        onDownload={() => void saveSvg()} downloading={saveState === "saving"}
        imageClassName={picture.themed ? "gx-lightbox-picture" : "gx-lightbox-picture is-paper"} onClose={() => setExpanded(false)} />}
    </figure>
  );
}
