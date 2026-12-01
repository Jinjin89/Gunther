import { expect, it } from "vitest";
import { highlightRenderer } from "./highlight";

function renderPage(quote: string, items: Array<{ str: string; hasEOL?: boolean } | { type: string }>) {
  const render = highlightRenderer(quote, items);
  return items.map((item, itemIndex) => "str" in item ? render({ str: item.str, itemIndex }) : null);
}

it("marks only a short quote within a longer text run", () => {
  expect(renderPage(" 18% ", [{ str: "The rate rose to 18% last year." }])).toEqual([
    "The rate rose to <mark>18%</mark> last year.",
  ]);
});

it("folds case and whitespace while leaving the original wording in each matched slice", () => {
  expect(renderPage("new  results", [{ str: "More NEW\t\n results came in. Some New Results arrived late." }])).toEqual([
    "More <mark>NEW\t\n results</mark> came in. Some <mark>New Results</mark> arrived late.",
  ]);
});

it("marks the suffix, middle, and prefix of consecutive runs without marking isolated words", () => {
  const items = [
    { str: "heat", hasEOL: true },
    { str: "The tests show that heat " },
    { str: "moves", hasEOL: true },
    { type: "beginMarkedContent" },
    { str: "toward the surface in this material." },
    { str: "moves", hasEOL: true },
  ];
  expect(renderPage("heat moves toward the surface", items)).toEqual([
    "heat",
    "The tests show that <mark>heat </mark>",
    "<mark>moves</mark>",
    null,
    "<mark>toward the surface</mark> in this material.",
    "moves",
  ]);
});

it("uses decoded spaces and line breaks without inserting spaces into split words", () => {
  const items = [{ str: "a micro" }, { str: "scope" }, { str: "\u00a0" }, { str: "slide" }];
  expect(renderPage("microscope slide", items)).toEqual([
    "a <mark>micro</mark>", "<mark>scope</mark>", "<mark>\u00a0</mark>", "<mark>slide</mark>",
  ]);
  expect(renderPage("micro scope", items)).toEqual(items.map(({ str }) => str));
});

it("escapes both matched and unmatched text and leaves an absent quote unmarked", () => {
  const items = [{ str: "<heading>Find <note> & more" }];
  expect(renderPage("<note>", items)).toEqual(["&lt;heading&gt;Find <mark>&lt;note&gt;</mark> &amp; more"]);
  expect(renderPage("more <note>", items)).toEqual(["&lt;heading&gt;Find &lt;note&gt; &amp; more"]);
  expect(renderPage("\n\t", items)).toEqual(["&lt;heading&gt;Find &lt;note&gt; &amp; more"]);
});

it("keeps match boundaries on original characters when lowercasing expands one", () => {
  expect(renderPage("İ", [{ str: "Before İ after" }])).toEqual(["Before <mark>İ</mark> after"]);
});
