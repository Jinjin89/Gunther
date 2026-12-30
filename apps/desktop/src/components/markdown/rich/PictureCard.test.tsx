import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import mermaid from "mermaid";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AnswerBody } from "../../../pages/AnswerBody";
import { saveBlob } from "../../../saveBlob";
import { ImageLightbox } from "../../ImageLightbox";
import { PrintCodeContext } from "./CodeBlock";
import { LiveMarkdownContext } from "./components";
import { DIAGRAM_PALETTE } from "./diagramTheme";
import { hasSingleSvgRoot, prepareSvg, sanitizeSvg } from "./svg";

const maxTextSize = vi.hoisted(() => 100);
vi.mock("mermaid", () => ({ default: {
  initialize: vi.fn(),
  render: vi.fn(),
  mermaidAPI: { defaultConfig: { maxTextSize, secure: ["securityLevel", "maxTextSize"] } },
} }));
vi.mock("../../../saveBlob", () => ({ saveBlob: vi.fn() }));
vi.mock("./highlightCode", () => ({ highlightCode: vi.fn().mockResolvedValue(null) }));

const svg = `<svg xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 80 40" onload="run()">
  <script>run()</script>
  <foreignObject><p>Embedded HTML</p></foreignObject>
  <rect id="shape" width="80" height="40" onclick="run()"/>
  <a href="#shape" xlink:href="#shape"><text>Shape</text></a>
  <a href="https://example.org" xlink:href="data:image/png;base64,AAAA"><text>External</text></a>
</svg>`;
const themedSvg = `<svg viewBox="0 0 240 480">
  <title>Stages &amp; timing</title>
  <text x="20" y="40" fill="var(--d-ink)">Start</text>
</svg>`;
const flow = "flowchart LR\n  A --> B";
const result = { svg, diagramType: "flowchart" };
const fence = (language: string, source: string, closed = true) => `\`\`\`${language}\n${source}${closed ? "\n```" : ""}`;
const createUrl = vi.fn<(blob: Blob) => string>();
const revokeUrl = vi.fn<(url: string) => void>();
const initialTheme = document.documentElement.dataset.theme;

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

function readBlob(blob: Blob) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(blob);
  });
}

beforeEach(() => {
  document.documentElement.dataset.theme = "light";
  vi.mocked(mermaid.initialize).mockClear();
  vi.mocked(mermaid.render).mockReset().mockResolvedValue(result);
  vi.mocked(saveBlob).mockReset().mockResolvedValue(true);
  revokeUrl.mockClear();
  createUrl.mockReset().mockImplementation(() => `blob:diagram-${createUrl.mock.calls.length}`);
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = createUrl;
    static revokeObjectURL = revokeUrl;
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  if (initialTheme === undefined) delete document.documentElement.dataset.theme;
  else document.documentElement.dataset.theme = initialTheme;
});

describe.each([
  { language: "svg", source: themedSvg, color: "ink" },
  { language: "mermaid", source: flow, color: "bg" },
] as const)("$language diagram previews", ({ language, source, color }) => {
  it("keeps streaming source behind Code and updates it until the fence closes", async () => {
    const user = userEvent.setup();
    const partial = source.split("\n")[0]!;
    const { container, rerender } = render(
      <LiveMarkdownContext.Provider value={true}>
        <AnswerBody content={fence(language, partial, false)} numbers={[]} />
      </LiveMarkdownContext.Provider>,
    );
    const loading = screen.getByRole("status");
    expect(loading).toHaveClass("gx-md-picture-loading");
    expect(loading).toHaveTextContent("Drawing diagram…");
    expect(container.querySelector("pre")).toBeNull();
    expect(container).not.toHaveTextContent(partial);
    expect(screen.getByRole("button", { name: "Save SVG" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Expand" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Code" }));
    expect(container.querySelector("pre code")?.textContent).toBe(partial);
    expect(screen.queryByRole("status")).toBeNull();
    rerender(
      <LiveMarkdownContext.Provider value={true}>
        <AnswerBody content={fence(language, source, false)} numbers={[]} />
      </LiveMarkdownContext.Provider>,
    );
    expect(container.querySelector("pre code")?.textContent).toBe(source);
    await user.click(screen.getByRole("button", { name: "Picture" }));
    expect(screen.getByRole("status")).toHaveTextContent("Drawing diagram…");
    expect(container.querySelector("pre")).toBeNull();
    expect(mermaid.render).not.toHaveBeenCalled();
    expect(createUrl).not.toHaveBeenCalled();
    rerender(
      <LiveMarkdownContext.Provider value={true}>
        <AnswerBody content={fence(language, source)} numbers={[]} />
      </LiveMarkdownContext.Provider>,
    );
    const image = await screen.findByRole("img");
    expect(image.parentElement).toHaveAttribute("data-diagram-surface", "themed");
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("shows Code with an incomplete notice when a settled fence is unclosed", () => {
    const partial = source.split("\n")[0]!;
    const { container } = render(<AnswerBody content={fence(language, partial, false)} numbers={[]} />);
    expect(screen.getByRole("status")).toHaveTextContent("Incomplete diagram — showing source.");
    expect(screen.getByRole("button", { name: "Picture" })).toBeDisabled();
    expect(container.querySelector("pre code")?.textContent).toBe(partial);
  });

  it("redraws in both themes and releases every superseded URL", async () => {
    const { unmount } = render(<AnswerBody content={fence(language, source)} numbers={[]} />);
    for (const [index, theme] of (["light", "dark", "light"] as const).entries()) {
      if (index) await act(async () => { document.documentElement.dataset.theme = theme; });
      const image = await screen.findByRole("img");
      expect(image).toHaveAttribute("src", `blob:diagram-${index + 1}`);
      expect(await readBlob(createUrl.mock.calls[index]![0])).toContain(`fill="${DIAGRAM_PALETTE[theme][color]}"`);
      expect(revokeUrl).toHaveBeenCalledTimes(index);
      if (index) expect(revokeUrl).toHaveBeenLastCalledWith(`blob:diagram-${index}`);
    }
    unmount();
    expect(revokeUrl).toHaveBeenCalledTimes(3);
    expect(revokeUrl).toHaveBeenLastCalledWith("blob:diagram-3");
  });

  it.each(["Save SVG", "Download original"])("saves a standalone light SVG from a dark preview via %s", async (action) => {
    document.documentElement.dataset.theme = "dark";
    const user = userEvent.setup();
    render(<AnswerBody content={fence(language, source)} numbers={[]} />);
    const image = await screen.findByRole("img");
    expect(await readBlob(createUrl.mock.calls[0]![0])).toContain(`fill="${DIAGRAM_PALETTE.dark[color]}"`);
    if (action === "Download original") await user.click(image);
    await user.click(screen.getByRole("button", { name: action }));
    await waitFor(() => expect(saveBlob).toHaveBeenCalledExactlyOnceWith(
      expect.any(Blob), "diagram.svg", { shouldCommit: expect.any(Function) },
    ));
    const saved = vi.mocked(saveBlob).mock.calls[0]![0];
    expect(saved.type).toBe("image/svg+xml");
    const text = await readBlob(saved);
    const root = new DOMParser().parseFromString(text, "image/svg+xml").documentElement;
    expect(root.namespaceURI).toBe("http://www.w3.org/2000/svg");
    expect(root.firstElementChild?.getAttribute("fill")).toBe(DIAGRAM_PALETTE.light.bg);
    expect(root.querySelectorAll("[data-gx-backdrop]")).toHaveLength(1);
    expect(root.querySelector("script, foreignObject, [onload], [onclick]")).toBeNull();
    expect(text).toContain(`fill="${DIAGRAM_PALETTE.light[color]}"`);
    expect(text).not.toContain("var(--d-");
    expect(image).toHaveAttribute("src", "blob:diagram-1");
    expect(revokeUrl).not.toHaveBeenCalled();
  });

  it("keeps both download controls locked across theme redraws until a pending save settles", async () => {
    const user = userEvent.setup();
    const pending = deferred<boolean>();
    vi.mocked(saveBlob).mockReturnValueOnce(pending.promise);
    const { unmount } = render(<AnswerBody content={fence(language, source)} numbers={[]} />);
    const image = await screen.findByRole("img");
    const save = screen.getByRole("button", { name: "Save SVG" });
    await user.click(image);
    const download = screen.getByRole("button", { name: "Download original" });
    await user.click(download);
    await waitFor(() => expect(saveBlob).toHaveBeenCalledOnce());
    const shouldCommit = vi.mocked(saveBlob).mock.calls[0]![2]?.shouldCommit;
    expect(shouldCommit?.()).toBe(true);
    expect(download).toBeDisabled();
    expect(save).toBeDisabled();
    await act(async () => { document.documentElement.dataset.theme = "dark"; });
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByRole("img")).toHaveAttribute("src", "blob:diagram-2");
    const redrawnDownload = dialog.getByRole("button", { name: "Download original" });
    expect(redrawnDownload).toBeDisabled();
    expect(shouldCommit?.()).toBe(true);
    await user.click(redrawnDownload);
    await user.keyboard("{Escape}");
    expect(save).toBeDisabled();
    await user.click(save);
    expect(saveBlob).toHaveBeenCalledOnce();
    await act(async () => { pending.resolve(true); });
    expect(save).toBeEnabled();
    unmount();
    expect(shouldCommit?.()).toBe(false);
  });
});

it("keeps the direct download link for ordinary lightbox images", () => {
  render(<ImageLightbox url="blob:photo" title="Photo" filename="photo.png" onClose={vi.fn()} />);
  const download = screen.getByRole("link", { name: "Download original" });
  expect(download).toHaveAttribute("href", "blob:photo");
  expect(download).toHaveAttribute("download", "photo.png");
});

describe("SVG picture cards", () => {
  it("preserves diagram geometry and fragment links while removing executable elements and external links", () => {
    const root = new DOMParser().parseFromString(sanitizeSvg(svg), "image/svg+xml").documentElement;
    expect(root.localName).toBe("svg");
    expect(root.namespaceURI).toBe("http://www.w3.org/2000/svg");
    expect(root.getAttribute("viewBox")).toBe("0 0 80 40");
    expect(root.querySelector("script, foreignObject, [onload], [onclick]")).toBeNull();
    const [local, external] = root.querySelectorAll("a");
    expect(local?.getAttribute("href")).toBe("#shape");
    expect(local?.getAttribute("xlink:href")).toBe("#shape");
    expect(external?.getAttribute("href")).toBeNull();
    expect(external?.getAttribute("xlink:href")).toBeNull();
  });

  it("removes stylesheet, style and presentation resources while preserving local paint and markers", () => {
    const clean = sanitizeSvg(String.raw`<svg viewBox="0 0 80 40">
      <defs><linearGradient id="paint"/><marker id="tip"/></defs>
      <style>
        @\69mport "https://assets.example.org/chart.css";
        @font-face { font-family: Chart; src: url(font.woff2); }
        .line { fill: url('#paint'); filter: u\72l(https://assets.example.org/filters.svg#blur); }
        .icon { background: image-set("//assets.example.org/icon.png" 1x); }
      </style>
      <path d="M0 0 H80" fill="url(#paint)" marker-end="url(#tip)"
        style="stroke: url(&quot;#paint&quot;); mask: url('../mask.svg#mask')" filter="url(./filters.svg#blur)"/>
    </svg>`);
    expect(clean).not.toMatch(/assets\.example\.org|font\.woff2|mask\.svg|filters\.svg/);
    const root = new DOMParser().parseFromString(clean, "image/svg+xml").documentElement;
    expect(root.querySelector("style")?.textContent).toContain("fill: url('#paint')");
    const path = root.querySelector("path");
    expect(path?.getAttribute("fill")).toBe("url(#paint)");
    expect(path?.getAttribute("marker-end")).toBe("url(#tip)");
    expect(path?.getAttribute("style")).toContain('stroke: url("#paint")');
    expect(path?.getAttribute("filter")).toBeNull();
  });

  it("shows the source and validation error in the picture card for an unsupported SVG root", () => {
    const source = `<v:svg xmlns:v="http://www.w3.org/2000/svg"><v:rect width="80" height="40"/></v:svg>`;
    expect(hasSingleSvgRoot(source)).toBe(false);
    const { container } = render(<AnswerBody content={fence("svg", source)} numbers={[]} />);
    expect(container.querySelector(".gx-md-picture pre code")?.textContent).toBe(source);
    expect(screen.getByRole("status")).toHaveTextContent(/^Couldn't draw this picture: Expected a single SVG element\.$/);
    expect(screen.getByRole("button", { name: "Code" })).toHaveAttribute("aria-pressed", "true");
    expect(createUrl).not.toHaveBeenCalled();
  });

  it("opens a legacy SVG on paper, copies source, saves sanitized SVG and reuses the lightbox", async () => {
    const user = userEvent.setup();
    const onAnswerClick = vi.fn();
    const { container } = render(<article onClick={onAnswerClick}><AnswerBody content={`A diagram\n\n${svg}`} numbers={[]} /></article>);
    const picture = await screen.findByRole("img", { name: "SVG diagram" });
    expect(picture).toHaveAttribute("src", "blob:diagram-1");
    expect(picture.parentElement).toHaveAttribute("data-diagram-surface", "paper");
    expect(picture.parentElement).not.toHaveAttribute("data-diagram-tall");
    expect(picture.parentElement).not.toHaveAttribute("tabindex");
    expect(container.querySelector("svg[viewBox='0 0 80 40']")).toBeNull();
    expect(screen.getByRole("button", { name: "Picture" })).toHaveAttribute("aria-pressed", "true");
    const blob = createUrl.mock.calls[0]![0];
    expect(blob.type).toBe("image/svg+xml");
    expect(await readBlob(blob)).toBe(prepareSvg(svg).svg);

    await user.click(screen.getByRole("button", { name: "Code" }));
    expect(screen.queryByRole("img", { name: "SVG diagram" })).toBeNull();
    expect(container.querySelector("pre code")?.textContent).toBe(svg);
    const copy = screen.getByRole("button", { name: "Copy source" });
    expect(copy).toHaveAttribute("title", "Copy source");
    await user.click(copy);
    expect(await navigator.clipboard.readText()).toBe(svg);
    await user.click(screen.getByRole("button", { name: "Picture" }));
    expect(picture.getAttribute("src")).toBe(screen.getByRole("img", { name: "SVG diagram" }).getAttribute("src"));
    const save = screen.getByRole("button", { name: "Save SVG" });
    expect(save).toHaveAttribute("title", "Save SVG");
    await user.click(save);
    expect(saveBlob).toHaveBeenCalledExactlyOnceWith(expect.any(Blob), "diagram.svg", { shouldCommit: expect.any(Function) });
    expect(await readBlob(vi.mocked(saveBlob).mock.calls[0]![0])).toBe(prepareSvg(svg, { forExport: true }).svg);

    const expand = screen.getByRole("button", { name: "Expand" });
    expect(expand).toHaveAttribute("title", "Expand");
    await user.click(expand);
    const lightbox = screen.getByRole("dialog", { name: "SVG diagram" });
    expect(lightbox.parentElement).toBe(document.body);
    expect(within(lightbox).getByRole("img")).toHaveAttribute("src", "blob:diagram-1");
    expect(within(lightbox).getByRole("img")).toHaveClass("gx-lightbox-picture", "is-paper");
    expect(within(lightbox).getByRole("button", { name: "Close" })).toHaveFocus();
    await user.click(within(lightbox).getByRole("button", { name: "Download original" }));
    expect(saveBlob).toHaveBeenCalledTimes(2);
    expect(await readBlob(vi.mocked(saveBlob).mock.calls[1]![0])).toBe(prepareSvg(svg, { forExport: true }).svg);
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(expand).toHaveFocus();
    expect(onAnswerClick).not.toHaveBeenCalled();
  });

  it("uses the SVG title for a tall preview and the lightbox opened by clicking it", async () => {
    const user = userEvent.setup();
    const onAnswerClick = vi.fn();
    render(<article onClick={onAnswerClick}><AnswerBody content={fence("svg", themedSvg)} numbers={[]} /></article>);
    const picture = await screen.findByRole("img", { name: "Stages & timing" });
    const canvas = screen.getByRole("region", { name: "Stages & timing (scrollable)" });
    expect(canvas).toHaveAttribute("data-diagram-tall", "true");
    screen.getByRole("button", { name: "Expand" }).focus();
    await user.tab();
    expect(canvas).toHaveFocus();
    expect(picture.style.getPropertyValue("--gx-picture-width")).toBe("240px");
    await user.click(picture);
    const dialog = screen.getByRole("dialog", { name: "Stages & timing" });
    const expanded = within(dialog).getByRole("img", { name: "Stages & timing" });
    expect(expanded).toHaveClass("gx-lightbox-picture");
    expect(expanded).not.toHaveClass("is-paper");
    expect(expanded).toHaveAttribute("src", picture.getAttribute("src"));
    expect(onAnswerClick).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("uses decoded dimensions when the source has no fixed size", async () => {
    render(<AnswerBody content={fence("svg", '<svg width="100%" height="100%"/>')} numbers={[]} />);
    const picture = await screen.findByRole("img");
    expect(picture.parentElement).not.toHaveAttribute("data-diagram-tall");
    Object.defineProperties(picture, { naturalWidth: { value: 640 }, naturalHeight: { value: 700 } });
    fireEvent.load(picture);
    expect(picture.style.getPropertyValue("--gx-picture-width")).toBe("640px");
    expect(picture.parentElement).toHaveAttribute("data-diagram-tall", "true");
    expect(screen.getByRole("region", { name: "SVG diagram (scrollable)" })).toHaveAttribute("tabindex", "0");
  });

  it("ignores an old image error and shows the current source if decoding fails", async () => {
    const { container, rerender, unmount } = render(<AnswerBody content={fence("svg", svg)} numbers={[]} />);
    const old = await screen.findByRole("img");
    rerender(<AnswerBody content={fence("svg", themedSvg)} numbers={[]} />);
    const current = await screen.findByRole("img", { name: "Stages & timing" });
    fireEvent.error(old);
    expect(current).toBeVisible();
    expect(screen.queryByRole("status")).toBeNull();
    fireEvent.error(current);
    expect(screen.getByRole("status")).toHaveTextContent("Could not display this diagram.");
    expect(screen.queryByRole("img")).toBeNull();
    expect(screen.getByRole("button", { name: "Code" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Copy source" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Save SVG" })).toBeDisabled();
    expect(container.querySelector("pre code")?.textContent).toBe(themedSvg);
    expect(revokeUrl).toHaveBeenLastCalledWith("blob:diagram-2");
    unmount();
    expect(revokeUrl).toHaveBeenCalledTimes(2);
  });

  it("releases the SVG blob when its source changes and on unmount", async () => {
    const { rerender, unmount } = render(<AnswerBody content={fence("svg", svg)} numbers={[]} />);
    await screen.findByRole("img", { name: "SVG diagram" });
    rerender(<AnswerBody content={fence("svg", svg.replace("External", "Revised"))} numbers={[]} />);
    expect(await screen.findByRole("img", { name: "SVG diagram" })).toHaveAttribute("src", "blob:diagram-2");
    expect(revokeUrl).toHaveBeenCalledExactlyOnceWith("blob:diagram-1");
    unmount();
    expect(revokeUrl.mock.calls).toEqual([["blob:diagram-1"], ["blob:diagram-2"]]);
  });

  it("invalidates a pending write when the source changes, even if the original source returns", async () => {
    const user = userEvent.setup();
    const first = deferred<boolean>();
    const second = deferred<boolean>();
    vi.mocked(saveBlob).mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    const original = <AnswerBody content={fence("svg", themedSvg)} numbers={[]} />;
    const { rerender, unmount } = render(original);
    const save = await screen.findByRole("button", { name: "Save SVG" });
    await user.click(save);
    const firstCommit = vi.mocked(saveBlob).mock.calls[0]![2]?.shouldCommit;
    expect(firstCommit?.()).toBe(true);
    rerender(<AnswerBody content={fence("svg", svg)} numbers={[]} />);
    expect(firstCommit?.()).toBe(false);
    rerender(original);
    expect(firstCommit?.()).toBe(false);
    expect(save).toBeEnabled();
    await user.click(save);
    const secondCommit = vi.mocked(saveBlob).mock.calls[1]![2]?.shouldCommit;
    await act(async () => { first.reject(new Error("Stale save")); });
    expect(save).toBeDisabled();
    expect(screen.queryByRole("status")).toBeNull();
    expect(secondCommit?.()).toBe(true);
    unmount();
    expect(secondCommit?.()).toBe(false);
    await act(async () => { second.resolve(false); });
  });
});

describe("Mermaid picture cards", () => {
  it("keeps the placeholder until Mermaid has finished rendering with the strict theme", async () => {
    const drawing = deferred<typeof result>();
    vi.mocked(mermaid.render).mockReturnValueOnce(drawing.promise);
    const { container } = render(<AnswerBody content={fence("mermaid", flow)} numbers={[]} />);
    await waitFor(() => expect(mermaid.render).toHaveBeenCalledOnce());
    expect(screen.getByRole("status")).toHaveTextContent("Drawing diagram…");
    expect(container.querySelector("pre")).toBeNull();
    await act(async () => { drawing.resolve(result); });
    expect(await screen.findByRole("img", { name: "Mermaid diagram" })).toHaveAttribute("src", "blob:diagram-1");
    expect(screen.queryByRole("status")).toBeNull();
    expect(mermaid.initialize).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      startOnLoad: false, securityLevel: "strict", htmlLabels: false,
      flowchart: expect.objectContaining({ htmlLabels: false, useMaxWidth: false }), theme: "base",
      themeVariables: expect.objectContaining({ background: DIAGRAM_PALETTE.light.bg, dropShadow: "none" }),
      secure: expect.arrayContaining(["securityLevel", "startOnLoad", "htmlLabels", "useMaxWidth", "maxTextSize"]),
    }));
  });

  it("skips saving when the diagram is removed during the light render", async () => {
    const user = userEvent.setup();
    const { unmount } = render(<AnswerBody content={fence("mermaid", flow)} numbers={[]} />);
    await screen.findByRole("img");
    const exporting = deferred<typeof result>();
    vi.mocked(mermaid.render).mockReturnValueOnce(exporting.promise);
    await user.click(screen.getByRole("button", { name: "Save SVG" }));
    await waitFor(() => expect(mermaid.render).toHaveBeenCalledTimes(2));
    unmount();
    await act(async () => { exporting.resolve(result); });
    expect(saveBlob).not.toHaveBeenCalled();
  });

  it("keeps the preview available for retry if rendering the light export fails", async () => {
    const user = userEvent.setup();
    document.documentElement.dataset.theme = "dark";
    render(<AnswerBody content={fence("mermaid", flow)} numbers={[]} />);
    const image = await screen.findByRole("img");
    vi.mocked(mermaid.render).mockRejectedValueOnce(new Error("Render failed"));
    const save = screen.getByRole("button", { name: "Save SVG" });
    await user.click(save);
    expect(await screen.findByRole("status")).toHaveTextContent("Could not save this diagram.");
    expect(image).toBeVisible();
    expect(saveBlob).not.toHaveBeenCalled();
    await user.click(save);
    await waitFor(() => expect(saveBlob).toHaveBeenCalledOnce());
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("serializes independent diagrams and keeps drawing after a failure", async () => {
    const drawing = deferred<typeof result>();
    vi.mocked(mermaid.render).mockReturnValueOnce(drawing.promise);
    const badFlow = "flowchart LR\n  A --> [";
    const { container } = render(<AnswerBody content={`${fence("mermaid", badFlow)}\n\n${fence("mermaid", flow)}`} numbers={[]} />);
    await waitFor(() => expect(mermaid.render).toHaveBeenCalledTimes(1));
    expect(mermaid.initialize).toHaveBeenCalledTimes(1);
    await act(async () => { drawing.reject(new Error("Parse error\nAdditional detail")); });
    expect(await screen.findByRole("img", { name: "Mermaid diagram" })).toHaveAttribute("src", "blob:diagram-1");
    expect(screen.getByRole("status")).toHaveTextContent(/^Couldn't draw this diagram: Parse error$/);
    expect(container.querySelector("pre code")?.textContent).toBe(badFlow);
    const [first, second] = vi.mocked(mermaid.render).mock.calls;
    expect(first?.[0]).not.toBe(second?.[0]);
    expect(first?.[2]?.isConnected).toBe(false);
    expect(second?.[2]?.isConnected).toBe(false);
  });

  it("shows source and the library limit for oversized Mermaid", async () => {
    const source = `${flow}${"B".repeat(maxTextSize)}`;
    const { container } = render(<AnswerBody content={fence("mermaid", source)} numbers={[]} />);
    expect(await screen.findByText(`Couldn't draw this diagram: Mermaid diagrams are limited to ${maxTextSize} characters.`)).toBeVisible();
    expect(container.querySelector("pre code")?.textContent).toBe(source);
    expect(screen.getByRole("button", { name: "Save SVG" })).toBeDisabled();
    expect(mermaid.render).not.toHaveBeenCalled();
  });
});

describe("visual canvas cards", () => {
  const visualSource = `<style>.box { padding: 12px; background-color: var(--card); color: var(--ink); }</style>
<div class="box"><svg viewBox="0 0 20 20"><defs><linearGradient id="g"><stop offset="0" stop-color="#405f7b"/><stop offset="1" stop-color="#85564a"/></linearGradient></defs><rect width="20" height="20" fill="url(#g)"/></svg><span>Canvas</span></div>`;

  it("mounts a ShadowRoot with no authored <style>, no Save SVG, and fresh ID scoping in VisualLightbox", async () => {
    const user = userEvent.setup();
    const { container } = render(<AnswerBody content={fence("visual", visualSource)} numbers={[]} />);
    expect(screen.getByRole("button", { name: "Visual" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByRole("button", { name: "Save SVG" })).toBeNull();
    const host = container.querySelector<HTMLElement>(".gx-visual-host")!;
    const root = host.shadowRoot!;
    expect(root.querySelectorAll("style")).toHaveLength(1);
    expect(root.querySelector("style")!.textContent).toContain(":host");
    expect(root.querySelector("style")!.textContent).not.toContain(".box");
    expect(root.querySelector("[class]")).toBeNull();
    expect(root.querySelector("span")?.textContent).toBe("Canvas");
    const inlineId = root.querySelector("defs")!.firstElementChild!.getAttribute("id")!;
    expect(root.querySelector("rect")!.getAttribute("fill")).toBe(`url(#${inlineId})`);

    // Expand opens a second fresh ID-scoped ShadowRoot.
    await user.click(screen.getByRole("button", { name: "Expand" }));
    const dialog = screen.getByRole("dialog", { name: "Visual" });
    const modalHost = dialog.querySelector<HTMLElement>(".gx-visual-host")!;
    const modalId = modalHost.shadowRoot!.querySelector("defs")!.firstElementChild!.getAttribute("id")!;
    expect(modalId).not.toBe(inlineId);
    expect(modalHost.shadowRoot!.querySelector("rect")!.getAttribute("fill")).toBe(`url(#${modalId})`);
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("uses paper backing with light default ink in dark mode for unthemed opaque light visuals", () => {
    document.documentElement.dataset.theme = "dark";
    const literal = `<div style="background-color: #ffffff; padding: 10px">Paper note</div>`;
    const { container } = render(<AnswerBody content={fence("visual", literal)} numbers={[]} />);
    const canvas = container.querySelector<HTMLElement>(".gx-visual-canvas")!;
    expect(canvas).toHaveAttribute("data-diagram-surface", "paper");
    const host = container.querySelector<HTMLElement>(".gx-visual-host")!;
    expect(host.shadowRoot!.querySelector("style")!.textContent).toContain(`color: ${DIAGRAM_PALETTE.light.ink}`);
  });

  it("handles open streaming vs settled incomplete visual fences and leaves html fences as CodeBlock", () => {
    const partial = `<div style="padding: 8px">Half`;
    const { container: live } = render(
      <LiveMarkdownContext.Provider value={true}>
        <AnswerBody content={fence("visual", partial, false)} numbers={[]} />
      </LiveMarkdownContext.Provider>,
    );
    expect(within(live).getByRole("status")).toHaveTextContent("Drawing visual…");
    expect(live.querySelector(".gx-visual-host")).toBeNull();

    const { container: settled } = render(<AnswerBody content={fence("visual", partial, false)} numbers={[]} />);
    expect(within(settled).getByRole("status")).toHaveTextContent("Incomplete visual — showing source.");
    expect(within(settled).getByRole("button", { name: "Visual" })).toBeDisabled();
    expect(settled.querySelector("pre code")?.textContent).toBe(partial);

    const { container: htmlBlock } = render(<AnswerBody content={fence("html", "<div>Literal HTML</div>")} numbers={[]} />);
    expect(htmlBlock.querySelector(".gx-visual-host")).toBeNull();
    expect(htmlBlock.querySelector("pre code")?.textContent).toBe("<div>Literal HTML</div>");
  });

  it("renders visual and svg synchronously in light theme without toolbar chrome while printing", () => {
    document.documentElement.dataset.theme = "dark";
    const { container } = render(
      <PrintCodeContext.Provider value={true}>
        <AnswerBody content={`${fence("visual", visualSource)}\n\n${fence("svg", themedSvg)}`} numbers={[]} />
      </PrintCodeContext.Provider>,
    );
    expect(container.querySelector(".gx-md-picture-toolbar")).toBeNull();
    const visualHost = container.querySelector<HTMLElement>(".gx-visual-host")!;
    expect(visualHost.shadowRoot!.querySelector("div")!.style.getPropertyValue("color")).toBe("rgb(38, 38, 42)");
    expect(container.querySelector("img")).toHaveAttribute("src", expect.stringMatching(/^blob:/));
  });

  it("scales wide visuals proportionally in print mode without scrolling", () => {
    const clientSpy = vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(function (this: HTMLElement) {
      return this.classList.contains("gx-visual-print-outer") ? 500 : 0;
    });
    const scrollWSpy = vi.spyOn(HTMLElement.prototype, "scrollWidth", "get").mockImplementation(function (this: HTMLElement) {
      return this.classList.contains("gx-visual-host") ? 1000 : 0;
    });
    const scrollHSpy = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (this: HTMLElement) {
      return this.classList.contains("gx-visual-print-inner") ? 400 : 0;
    });
    try {
      const { container } = render(
        <PrintCodeContext.Provider value={true}>
          <AnswerBody content={fence("visual", `<div style="width: 1000px">Wide</div>`)} numbers={[]} />
        </PrintCodeContext.Provider>,
      );
      const outer = container.querySelector<HTMLElement>(".gx-visual-print-outer")!;
      const inner = container.querySelector<HTMLElement>(".gx-visual-print-inner")!;
      const host = container.querySelector<HTMLElement>(".gx-visual-host")!;
      expect(host.shadowRoot!.querySelector("style")!.textContent).toContain("overflow: visible");
      expect(inner.style.transform).toBe("scale(0.5)");
      expect(inner.style.transformOrigin).toBe("top left");
      expect(inner.style.width).toBe("1000px");
      expect(outer.style.height).toBe("200px");
    } finally {
      clientSpy.mockRestore();
      scrollWSpy.mockRestore();
      scrollHSpy.mockRestore();
    }
  });

  it("re-measures print scaling when a hidden print root becomes visible via beforeprint / ResizeObserver", () => {
    let outerWidth = 0;
    const clientSpy = vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(function (this: HTMLElement) {
      return this.classList.contains("gx-visual-print-outer") ? outerWidth : 0;
    });
    const scrollWSpy = vi.spyOn(HTMLElement.prototype, "scrollWidth", "get").mockImplementation(function (this: HTMLElement) {
      return this.classList.contains("gx-visual-host") ? 1000 : 0;
    });
    const scrollHSpy = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (this: HTMLElement) {
      return this.classList.contains("gx-visual-print-inner") ? 400 : 0;
    });
    try {
      const { container } = render(
        <PrintCodeContext.Provider value={true}>
          <AnswerBody content={fence("visual", `<div style="width: 1000px">Wide</div>`)} numbers={[]} />
        </PrintCodeContext.Provider>,
      );
      const outer = container.querySelector<HTMLElement>(".gx-visual-print-outer")!;
      const inner = container.querySelector<HTMLElement>(".gx-visual-print-inner")!;
      expect(inner.style.transform).toBe("");

      outerWidth = 500;
      act(() => { window.dispatchEvent(new Event("beforeprint")); });
      expect(inner.style.transform).toBe("scale(0.5)");
      expect(inner.style.transformOrigin).toBe("top left");
      expect(outer.style.height).toBe("200px");
    } finally {
      clientSpy.mockRestore();
      scrollWSpy.mockRestore();
      scrollHSpy.mockRestore();
    }
  });
});
