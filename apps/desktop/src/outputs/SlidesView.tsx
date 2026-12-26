import type { Artifact, ConversationCitation } from "@gunther/contracts";
import { Deck, Slide } from "@revealjs/react";
import type { RevealApi } from "reveal.js";
import { Check, Circle, type LucideIcon, Maximize2, MessageSquarePlus, Palette, X } from "lucide-react";
import { useCallback, useEffect, useId, useMemo, useRef, useState, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import { citationNumbers } from "../pages/AnswerBody";
import { CitationDetails } from "../components/evidence/CitationButton";
import { useModalFocusTrap } from "../shortcuts/useModalFocusTrap";
import { ArtifactMenu } from "./ArtifactMenu";
import { sectionCheckSummary, SectionStatus } from "./OutputParts";
import { SlideFace } from "./SlideFace";
import { SlideStylePicker } from "./SlideStylePicker";
import { ACCENTS, THEMES, type DeckStyle, type DeckTheme, attrsOf, parseSlides, slideLayouts, splitDocument } from "./sections";
import { ACCENT_COLOURS, ACCENT_LABELS, type Accent, isAccent, themeAccentColour } from "./slides/accent";
import { slideThemeStyle } from "./slides/themes";
import { deckStageStyle } from "./deck/theme";
import { useBrandTheme } from "./deck/brandStore";
import { DeckThemeMenu } from "./deck/DeckThemeMenu";
import { DeckStyleMenu } from "./deck/DeckStyleMenu";
import { isImeEvent } from "../shortcuts/ime";
import "reveal.js/reveal.css";

/** Reveal's settings: a 16:9 deck inside its box, moved by keys only while it has focus. */
const DECK = {
  embedded: true,
  hash: false,
  history: false,
  width: 1280,
  height: 720,
  margin: 0,
  center: false,
  controls: true,
  // Arrows at the two edges, where the slide's text never runs.
  controlsLayout: "edges",
  progress: true,
  slideNumber: "c/t",
  transition: "fade",
  mouseWheel: false,
  help: false,
} as const;

const indexOf = (event: Event) => (event as Event & { indexh?: number }).indexh ?? 0;

/** A dot in a colour, for the Accent menu, in the shape of an icon so that the menu draws it as one. */
const SWATCHES = Object.fromEntries(ACCENTS.map((name) => {
  const Swatch = ({ size = 14 }: { size?: number | string }) => <Circle size={size} fill={ACCENT_COLOURS[name]} stroke={ACCENT_COLOURS[name]} />;
  return [name, Swatch as unknown as LucideIcon];
})) as Record<Accent, LucideIcon>;

/**
 * Slides, shown in a reveal.js deck: arrows and progress inside the page, a strip of
 * thumbnails to jump by, the presenter's notes under the deck, and Present.
 *
 * Present fills the app's window with the deck, starting at the slide in view; Esc or ✕
 * leaves. It is a layer of the page (not a pop-up window, which the app does not allow, and
 * not the screen's full-screen mode: the window keeps its size, and a person who wants the
 * whole screen can use the window's own button).
 */
export function SlidesView({ artifact, onCite, onSlide, onAsk, goTo, changed, onAccent, onTheme, onDeckTheme, onDeckStyle, onNotice, accentDisabled = false, deckStyleDisabled = accentDisabled, pendingDeckStyle = null, compact = false }: {
  artifact: Artifact;
  onCite: (citation: ConversationCitation, index: number) => void;
  /** The slide in view (counted from 0), told on every change: the part a message is about when nothing is chosen. */
  onSlide?: ((index: number) => void) | undefined;
  /** "Refine slide": the slide in view is what the next message is about. Without it the bar has no such button. */
  onAsk?: ((index: number) => void) | undefined;
  /** Move to this slide (counted from 0). A new `nonce` moves again to the same slide. */
  goTo?: { index: number; nonce: number } | null | undefined;
  /** The slides (counted from 0) this version changed, marked in the strip. */
  changed?: readonly number[] | undefined;
  /** Changes the deck's accent colour. Without it the toolbar has no Accent menu. */
  onAccent?: ((accent: Accent) => void) | undefined;
  /** Changes the deck's visual theme through the version edit path. */
  onTheme?: ((theme: string) => void) | undefined;
  /** Changes the studio deck's theme (Paper, Ink, Editorial or the imported template). Without it the toolbar has no theme menu for studio decks. */
  onDeckTheme?: ((theme: DeckTheme) => void) | undefined;
  /** Changes a designed deck's style (Light, Dark, Bold). Without it the toolbar has no Style menu for designed decks. */
  onDeckStyle?: ((style: DeckStyle) => void) | undefined;
  /** Said to the person (a template was imported, with what was adjusted). */
  onNotice?: ((text: string) => void) | undefined;
  /** The Accent menu is there but cannot be used now (something is being saved, or this is not the latest version). */
  accentDisabled?: boolean;
  /** The latest style choice can wait during a redesign while edits and template changes stay disabled. */
  deckStyleDisabled?: boolean;
  pendingDeckStyle?: DeckStyle | null;
  /** A small preview (beside the editor): no arrows over the slide, the thumbnails move it. */
  compact?: boolean;
}) {
  const deck = useRef<RevealApi | null>(null);
  const stage = useRef<HTMLDivElement>(null);
  const layer = useRef<HTMLDivElement>(null);
  const checkStatus = useRef<HTMLElement>(null);
  const checkId = useId();
  const [current, setCurrent] = useState(0);
  const [presenting, setPresenting] = useState(false);
  const [fitNotes, setFitNotes] = useState<Record<number, { fit: number; overflow: boolean }>>({});
  const [sceneIssues, setSceneIssues] = useState<Record<number, string>>({});
  const numbers = useMemo(() => citationNumbers(artifact.citations), [artifact.citations]);
  const sources = useMemo(() => artifact.citations.map((citation) => [citation.sourceTitle, citation.locator].filter(Boolean).join(" · ")), [artifact.citations]);
  const slides = useMemo(() => parseSlides(artifact.content), [artifact.content]);
  const layouts = useMemo(() => slideLayouts(artifact), [artifact.content, artifact.outline]);
  const attrs = useMemo(() => splitDocument(artifact.content, "slides").sections.map(attrsOf), [artifact.content]);
  // The title slide's colour is the whole deck's. Only a title slide holds one, so a deck that opens
  // with another layout has nowhere to keep it.
  const accent = slides[0]?.accent ?? null;
  const theme = slides[0]?.theme ?? "classic";
  const designVersion = slides[0]?.designVersion ?? 0;
  const deckTheme = slides[0]?.deckTheme ?? "paper";
  // A designed deck has a style; its slides are drawn from their own HTML and the theme/accent menus give way to one Style menu.
  const deckStyle = designVersion === 2 ? slides[0]?.style ?? null : null;
  const brand = useBrandTheme();
  // A studio deck (design v2) is drawn in its own theme: the stage takes its colours.
  const stageStyle = (designVersion === 2 ? deckStageStyle(deckStyle === "dark" ? "ink" : deckTheme, accent, brand) : { ...slideThemeStyle(theme), "--outputs-accent": themeAccentColour(accent, theme) }) as CSSProperties;
  const canAccent = !slides[0]?.layout || slides[0].layout === "title";
  const canTheme = canAccent && designVersion !== 2;
  const reportFit = useCallback((index: number, fit: number, overflow: boolean) => setFitNotes((previous) => {
    const old = previous[index];
    if (old?.fit === fit && old.overflow === overflow) return previous;
    return { ...previous, [index]: { fit, overflow } };
  }), []);
  const cite = useCallback((index: number) => {
    const citation = artifact.citations[index];
    if (citation) onCite(citation, index);
  }, [artifact.citations, onCite]);
  const reportSceneIssue = useCallback((index: number, issue: string | null) => setSceneIssues((previous) => {
    if (!issue && previous[index] === undefined) return previous;
    if (issue && previous[index] === issue) return previous;
    const next = { ...previous };
    if (issue) next[index] = issue; else delete next[index];
    return next;
  }), []);
  const fitCallbacks = useMemo(() => slides.map((_, index) => (fit: number, overflow: boolean) => reportFit(index, fit, overflow)), [slides, reportFit]);
  const sceneCallbacks = useMemo(() => slides.map((_, index) => (issue: string | null) => reportSceneIssue(index, issue)), [slides, reportSceneIssue]);

  // A new version is a new deck, from its first slide.
  useEffect(() => setCurrent(0), [artifact.id]);

  const go = (index: number) => {
    setCurrent(index);
    deck.current?.slide(index);
  };
  const at = useRef(0);
  at.current = current;
  // A request to show a slide (a row of a change list) moves the deck, after the reset above when it comes with a new version.
  useEffect(() => {
    if (goTo && goTo.index >= 0 && goTo.index < slides.length) go(goTo.index);
  }, [goTo?.nonce]);
  useEffect(() => { if (slides.length) onSlide?.(Math.min(current, slides.length - 1)); }, [current, artifact.id, slides.length]);

  const leave = useCallback(() => setPresenting(false), []);
  useModalFocusTrap(layer, presenting, layer);
  useEffect(() => {
    if (!presenting) return undefined;
    // Reveal takes Esc for its overview and cancels the event, so Esc has to be taken before it gets there.
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || isImeEvent(event) || !layer.current?.contains(document.activeElement)) return;
      event.preventDefault();
      event.stopPropagation();
      leave();
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [presenting, leave]);

  // Reveal scales the deck to its box when it starts and when the window changes, but not when
  // only the box does (the sidebar closing, another page width), so it is told.
  const hasSlides = slides.length > 0;
  useEffect(() => {
    const box = stage.current;
    if (!box || typeof ResizeObserver === "undefined") return undefined;
    const watcher = new ResizeObserver(() => deck.current?.layout());
    watcher.observe(box);
    return () => watcher.disconnect();
  }, [hasSlides]);

  const track = compact ? "full" : "deck";
  if (!hasSlides) return <p className="outputs-noslides reader-track" data-track={track}>This deck has no slides yet.</p>;
  const position = Math.min(current, slides.length - 1);
  const here = slides[position];
  const check = artifact.sections[position];
  const checkSummary = sectionCheckSummary(check);
  const sceneIssue = sceneIssues[position];
  const fitNote = fitNotes[position];
  return <CitationDetails.Provider value={artifact.citations}><div className="outputs-slides reader-track" data-track={track}>
    <div className="outputs-slides-bar">
      <div className="outputs-slides-position">
        <span aria-live="polite">Slide {position + 1} of {slides.length}{changed?.includes(position) && <em className="outputs-changed"> · Changed</em>}</span>
        {checkSummary && <button type="button" className={checkSummary.severe ? "outputs-check-pill is-severe" : "outputs-check-pill"}
          aria-controls={checkId} onClick={() => {
          checkStatus.current?.focus({ preventScroll: true });
          checkStatus.current?.scrollIntoView?.({ block: "nearest" });
        }}>{checkSummary.label}</button>}
      </div>
      <span className="outputs-slides-tools">
        {onAsk && <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => onAsk(position)}><MessageSquarePlus size={13} aria-hidden="true" />Refine slide</button>}
        {onTheme && canTheme && <SlideStylePicker value={theme} accent={accent} designVersion={designVersion} disabled={accentDisabled} onSelect={onTheme} numbers={numbers} sources={sources} samples={[0, slides.findIndex((_, index) => index > 0)].filter(index => index >= 0).map(index => ({ body: slides[index]!.body, title: index === 0, layout: layouts[index], composition: slides[index]!.composition, scene: slides[index]!.scene }))} />}
        {deckStyle && canAccent && onDeckStyle && onDeckTheme && <DeckStyleMenu style={deckStyle} pendingStyle={pendingDeckStyle} theme={deckTheme} disabled={deckStyleDisabled} templateDisabled={accentDisabled} onStyle={onDeckStyle} onTemplate={(on) => onDeckTheme(on ? "brand" : "paper")} onNotice={(text) => onNotice?.(text)} />}
        {!deckStyle && onDeckTheme && designVersion === 2 && canAccent && <DeckThemeMenu value={deckTheme} disabled={accentDisabled} onSelect={onDeckTheme} onNotice={(text) => onNotice?.(text)} />}
        {onAccent && canAccent && !deckStyle && (accentDisabled
          ? <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" disabled><Palette size={13} />Accent</button>
          : <ArtifactMenu label="Accent colour" triggerLabel="Accent colour" triggerClass="gx-btn gx-btn-quiet gx-btn-sm" trigger={<><Palette size={13} />Accent</>}
            items={ACCENTS.map((name) => ({ label: ACCENT_LABELS[name], icon: name === (isAccent(accent) ? accent : "ink") ? Check : SWATCHES[name], onSelect: () => onAccent(name) }))} />)}
        <button type="button" className="gx-btn gx-btn-quiet gx-btn-sm" onClick={() => setPresenting(true)}><Maximize2 size={13} />Present</button>
      </span>
    </div>
    <div ref={stage} className={`outputs-stage theme-${theme}`} data-theme={theme} style={stageStyle}>
      <Deck
        key={artifact.id}
        deckRef={deck}
        className="outputs-reveal"
        config={{ ...DECK, controls: !compact, keyboardCondition: "focused" }}
        onReady={(shown) => { if (at.current > 0) shown.slide(at.current); }}
        onSlideChange={(event: Event) => setCurrent(indexOf(event))}
      >
        {slides.map((slide, index) => <Slide key={index}>
          <SlideFace body={slide.body} title={index === 0} layout={layouts[index]} accent={accent} theme={theme} designVersion={designVersion} attrs={attrs[index]} deckTheme={deckTheme} first={index === 0} page={index + 1} composition={slide.composition} scene={slide.scene} design={slide.design} deckStyle={slides[0]?.style} numbers={numbers} sources={sources} onCite={cite} onSceneIssue={sceneCallbacks[index]} onFitChange={fitCallbacks[index]} />
        </Slide>)}
      </Deck>
    </div>
    {sceneIssue && <p className="outputs-scene-note" role="status">
      {sceneIssue.startsWith("Graphic elements fell back")
        ? `Some graphic elements use their complete source content: ${sceneIssue}`
        : `Composed layout unavailable: ${sceneIssue} The complete slide text is shown.`}
    </p>}
    {fitNote && (fitNote.overflow || fitNote.fit < 0.8) && <p className="outputs-fit-note" role="status">
      {fitNote.overflow
        ? "Some content still extends beyond this slide. Consider splitting it, shortening the text, or moving detail to speaker notes."
        : "This slide needed noticeably smaller text to fit. Consider splitting it, shortening the text, or moving detail to speaker notes."}
    </p>}
    {/* On the document body, not here: the page's entrance animation leaves a transform on it, and a
        fixed layer inside a transformed element fills that element, not the window. */}
    {presenting && createPortal(
      <div ref={layer} className={`outputs-stage is-presenting theme-${theme}`} data-theme={theme} style={stageStyle} role="dialog" aria-modal="true" aria-label="Presenting" tabIndex={-1}>
        <button type="button" className="outputs-leave gx-icon-button" onClick={leave} aria-label="Leave Present"><X size={16} /></button>
        <Deck
          className="outputs-reveal"
          config={{ ...DECK, keyboardCondition: null }}
          onReady={(shown) => shown.slide(current)}
          onSlideChange={(event: Event) => go(indexOf(event))}
        >
          {slides.map((slide, index) => <Slide key={index}>
            <SlideFace body={slide.body} title={index === 0} layout={layouts[index]} accent={accent} theme={theme} designVersion={designVersion} attrs={attrs[index]} deckTheme={deckTheme} first={index === 0} page={index + 1} composition={slide.composition} scene={slide.scene} design={slide.design} deckStyle={slides[0]?.style} numbers={numbers} sources={sources} />
          </Slide>)}
        </Deck>
      </div>,
      document.body,
    )}
    <ol className="outputs-thumbs" aria-label="Slides">
      {slides.map((slide, index) => <li key={index}>
        <button type="button" className={index === current ? "is-active" : ""} aria-label={`Go to slide ${index + 1}`} aria-current={index === current ? "true" : undefined} onClick={() => go(index)}>
          <span className="outputs-thumb-frame"><span className="outputs-thumb-scale"><SlideFace body={slide.body} title={index === 0} layout={layouts[index]} accent={accent} theme={theme} designVersion={designVersion} attrs={attrs[index]} deckTheme={deckTheme} first={index === 0} page={index + 1} composition={slide.composition} scene={slide.scene} design={slide.design} deckStyle={slides[0]?.style} numbers={numbers} sources={sources} /></span></span>
          <small>{index + 1}{changed?.includes(index) && <em className="outputs-changed">Changed</em>}</small>
        </button>
      </li>)}
    </ol>
    {checkSummary && <section ref={checkStatus} id={checkId} className="outputs-slide-check" aria-label="Slide source check" tabIndex={-1}>
      <SectionStatus key={`${artifact.id}:${position}`} info={check} />
    </section>}
    <section className="outputs-notes" aria-label="Speaker notes">
      <h3>Notes</h3>
      {here?.notes ? <p>{here.notes}</p> : <p className="is-empty">No notes for this slide.</p>}
    </section>
  </div></CitationDetails.Provider>;
}
