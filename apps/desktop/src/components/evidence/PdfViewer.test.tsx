import { fireEvent, render, screen, within } from "@testing-library/react";
import { useEffect, type ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import PdfViewer from "./PdfViewer";

const pages = [
  [{ str: "The rate was 18% for this group." }],
  [{ str: "Keep the original wording." }],
  [{ str: "heat", hasEOL: true }, { str: "Here, heat " }, { str: "moves", hasEOL: true }, { str: "outwards over time." }],
];

vi.mock("react-pdf", () => ({
  pdfjs: { GlobalWorkerOptions: {} },
  Document({ children, onLoadSuccess }: { children: ReactNode; onLoadSuccess: (pdf: { numPages: number }) => void }) {
    useEffect(() => { onLoadSuccess({ numPages: pages.length }); }, []);
    return <div data-testid="pdf-document">{children}</div>;
  },
  Page({ pageNumber, customTextRenderer, onGetTextSuccess }: {
    pageNumber: number;
    customTextRenderer?: (item: { str: string; itemIndex: number }) => string;
    onGetTextSuccess: (content: { items: (typeof pages)[number] }) => void;
  }) {
    const items = pages[pageNumber - 1]!;
    useEffect(() => { onGetTextSuccess({ items }); }, [items]);
    return <div aria-label={`Original page ${pageNumber}`}>
      {items.map(({ str }, itemIndex) => customTextRenderer
        ? <span key={itemIndex} dangerouslySetInnerHTML={{ __html: customTextRenderer({ str, itemIndex }) }} />
        : <span key={itemIndex}>{str}</span>)}
    </div>;
  },
}));

afterEach(() => vi.unstubAllGlobals());

it("keeps the loaded PDF in place and reveals a late anchor on the same URL", async () => {
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(640);
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(480);
  const measure = HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.classList.contains("gx-pdf-stage")) return new DOMRect(0, 100, 640, 480);
    if (this.dataset.page) {
      const scrollTop = this.closest(".gx-pdf-stage")?.scrollTop ?? 0;
      return new DOMRect(12, 112 + (Number(this.dataset.page) - 1) * 800 - scrollTop, 616, 788);
    }
    return measure.call(this);
  });
  vi.stubGlobal("IntersectionObserver", undefined);
  const fetchFile = vi.fn().mockResolvedValue(new Response(new Uint8Array([1, 2, 3])));
  vi.stubGlobal("fetch", fetchFile);

  const url = "/evidence/original.pdf";
  const { container, rerender } = render(<PdfViewer url={url} quote="18%" title="Original evidence" />);
  const stage = container.querySelector<HTMLDivElement>(".gx-pdf-stage")!;
  const scroll = vi.fn((options: ScrollToOptions | number = {}, y?: number) => {
    stage.scrollTop = typeof options === "number" ? y ?? 0 : options.top ?? 0;
  });
  stage.scrollTo = scroll;
  expect(await screen.findByText("Page 1 of 3")).toBeVisible();
  const document = screen.getByTestId("pdf-document");
  const firstPage = await screen.findByLabelText("Original page 1");
  const targetPage = screen.getByLabelText("Original page 3");
  expect(await within(firstPage).findByText("18%", { selector: "mark" })).toBeInTheDocument();
  expect(targetPage.querySelector("mark")).toBeNull();

  fireEvent.scroll(stage);
  scroll.mockClear();
  rerender(<PdfViewer url={url} page={3} quote="heat moves outwards" title="Original evidence" />);

  expect(screen.getByText("Page 3 of 3")).toBeVisible();
  expect(screen.getByTestId("pdf-document")).toBe(document);
  expect(screen.getByLabelText("Original page 3")).toBe(targetPage);
  expect(screen.getByLabelText("Original page 1")).toBe(firstPage);
  expect(firstPage.querySelector("mark")).toBeNull();
  expect(Array.from(targetPage.querySelectorAll("mark"), (mark) => mark.textContent)).toEqual(["heat ", "moves", "outwards"]);
  expect(within(targetPage).getByText("heat", { selector: "span" })).not.toContainElement(targetPage.querySelector("mark"));
  expect(scroll).toHaveBeenCalledWith({ top: 1600, behavior: "auto" });
  fireEvent.scroll(stage);
  expect(screen.getByText("Page 3 of 3")).toBeVisible();
  expect(fetchFile).toHaveBeenCalledOnce();
});
