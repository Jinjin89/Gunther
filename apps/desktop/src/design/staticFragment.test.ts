import { describe, expect, it } from "vitest";
import { DIAGRAM_PALETTE, VISUAL_FONT_STACKS, VISUAL_TOKEN_MAP } from "../components/markdown/rich/diagramTheme";
import { prepareStaticFragment } from "./staticFragment";

function mount(source: string, profile: "visual" | "slide" = "visual", theme: "light" | "dark" = "light") {
  const prepared = prepareStaticFragment(source, profile);
  const host = document.createElement("div");
  host.append(prepared.instantiate(document, theme));
  return { prepared, host };
}

describe("prepareStaticFragment — visual profile", () => {
  it("compiles a single leading <style> block into inline declarations and strips classes and <style>", () => {
    const source = `<style>
      .card, .box { padding: 12px; color: var(--ink); background-color: var(--card); }
      .card { padding: 16px; border: 1px solid var(--line); }
    </style>
    <div class="card" style="padding: 20px; color: var(--accent)">
      <p class="box">Hello</p>
    </div>`;
    const { prepared, host } = mount(source, "visual", "dark");
    expect(prepared.themed).toBe(true);
    expect(host.querySelector("style")).toBeNull();
    expect(host.querySelector("[class]")).toBeNull();
    const card = host.querySelector("div")!;
    expect(card.style.padding).toBe("20px");
    expect(card.style.color).toBeTruthy();
    expect(card.style.backgroundColor).toBeTruthy();
    expect(card.style.border).toBeTruthy();
    const box = host.querySelector("p")!;
    expect(box.style.padding).toBe("12px");
    expect(box.textContent).toBe("Hello");
  });

  it("resolves all semantic tokens and all 13 --d-* aliases in light and dark themes", () => {
    const source = `<div style="background: var(--bg); color: var(--ink); border-color: var(--d-line); font-family: var(--font-sans)">
      <span style="color: var(--amber); background-color: var(--amber-soft); font-family: var(--font-mono)">A</span>
      <span style="color: var(--d-accent); background-color: var(--d-green-soft); font-family: var(--font-serif)">B</span>
    </div>`;
    for (const theme of ["light", "dark"] as const) {
      const { host } = mount(source, "visual", theme);
      const root = host.querySelector("div")!;
      expect(root.style.getPropertyValue("background")).toBe("rgb(251, 250, 248)".replace("251, 250, 248", theme === "light" ? "251, 250, 248" : "32, 32, 32"));
      expect(root.style.getPropertyValue("color")).toBe(theme === "light" ? "rgb(38, 38, 42)" : "rgb(244, 242, 239)");
      expect(root.style.getPropertyValue("border-color")).toBe(theme === "light" ? "rgb(201, 196, 190)" : "rgb(78, 75, 73)");
      expect(root.style.getPropertyValue("font-family")).toContain("Inter");
      const [a, b] = Array.from(host.querySelectorAll("span"));
      expect(a!.style.getPropertyValue("color")).toBe(theme === "light" ? "rgb(138, 97, 33)" : "rgb(224, 185, 115)");
      expect(a!.style.getPropertyValue("background-color")).toBe(theme === "light" ? "rgb(247, 240, 226)" : "rgb(56, 47, 30)");
      expect(a!.style.getPropertyValue("font-family")).toBe(VISUAL_FONT_STACKS.mono);
      expect(VISUAL_TOKEN_MAP[theme]["--d-accent"]).toBe(DIAGRAM_PALETTE[theme].accent);
      expect(b!.style.getPropertyValue("color")).toBe(theme === "light" ? "rgb(133, 86, 74)" : "rgb(226, 179, 163)");
      expect(b!.style.getPropertyValue("background-color")).toBe(theme === "light" ? "rgb(235, 243, 238)" : "rgb(35, 51, 42)");
      expect(b!.style.getPropertyValue("font-family")).toBe(VISUAL_FONT_STACKS.serif);
    }
  });

  it("marks literal-only opaque light artwork as unthemed for paper backing", () => {
    const { prepared } = mount(`<div style="background-color: #ffffff; color: #222">Literal card</div>`, "visual");
    expect(prepared.themed).toBe(false);
    const { prepared: transparent } = mount(`<div>Plain text</div>`, "visual");
    expect(transparent.themed).toBe(true);
    const { prepared: themed } = mount(`<div style="background-color: #ffffff; color: var(--ink)">Hybrid</div>`, "visual");
    expect(themed.themed).toBe(true);
  });

  it.each([
    ["multiple <style> tags", `<style>.a{color:red}</style><style>.b{color:blue}</style><div class="a">x</div>`],
    ["<style> with attributes", `<style media="all">.a{color:red}</style><div class="a">x</div>`],
    ["non-leading <style>", `<div>hi</div><style>.a{color:red}</style>`],
    ["@import rule", `<style>@import "https://evil.example/a.css";</style><div>x</div>`],
    ["@font-face rule", `<style>@font-face{font-family:X;src:url(a.woff2)}</style><div>x</div>`],
    ["pseudo-class selector", `<style>.a:hover{color:red}</style><div class="a">x</div>`],
    [":host selector", `<style>:host{color:red}</style><div>x</div>`],
    ["unknown element selector", `<style>marquee{color:red}</style><div>x</div>`],
    ["ID selector", `<style>#x{color:red}</style><div>x</div>`],
    ["nested block", `<style>.a{.b{color:red}}</style><div>x</div>`],
    ["nested <template>", `<div><template><p>x</p></template></div>`],
  ])("rejects %s", (_label, source) => {
    expect(() => prepareStaticFragment(source, "visual")).toThrow();
  });

  it("supports passive tag/class/combinator selectors, specificity ordering, and skips @media blocks", () => {
    const source = `<style>
      div p { color: #111111; padding: 4px; }
      div.card > p.lead { color: var(--accent); }
      @media (max-width: 540px) { .card { padding: 2px; } }
    </style>
    <div class="card"><p class="lead">Hi</p></div>`;
    const { prepared, host } = mount(source, "visual", "light");
    expect(prepared.themed).toBe(true);
    expect(host.querySelector("style")).toBeNull();
    expect(host.querySelector("[class]")).toBeNull();
    const p = host.querySelector("p")!;
    expect(p.style.getPropertyValue("color")).toBe("rgb(133, 86, 74)");
    expect(p.style.getPropertyValue("padding")).toBe("4px");
  });

  it("supports var(--name, fallback) and treats font tokens separately from color theme tokens", () => {
    const withKnown = mount(`<div style="color: var(--ink, #222222)">A</div>`, "visual", "dark");
    expect(withKnown.prepared.themed).toBe(true);
    expect(withKnown.host.querySelector("div")!.style.getPropertyValue("color")).toBe("rgb(244, 242, 239)");

    const withFallback = mount(`<div style="color: var(--custom, #222222); font-family: var(--font-sans)">B</div>`, "visual", "dark");
    expect(withFallback.prepared.themed).toBe(false);
    expect(withFallback.host.querySelector("div")!.style.getPropertyValue("color")).toBe("rgb(34, 34, 34)");
    expect(withFallback.host.querySelector("div")!.style.getPropertyValue("font-family")).toContain("Inter");

    const darkRoot = mount(`<div style="background-color: #18181b; color: #f4f4f5">Dark</div>`, "visual", "dark");
    expect(darkRoot.prepared.themed).toBe(true);
  });

  it("isolates sibling SVG def IDs, preserves stop-color/stop-opacity, and allows percentage rect geometry", () => {
    const source = `<div>
      <svg viewBox="0 0 20 20"><defs><clipPath id="plot"><rect width="100%" height="100%"/></clipPath><linearGradient id="g"><stop offset="0%" stop-color="#405f7b" stop-opacity="0.8"/><stop offset="100%" stop-color="#85564a"/></linearGradient></defs><rect width="100%" height="100%" fill="url(#g)" clip-path="url(#plot)"/></svg>
      <svg viewBox="0 0 20 20"><defs><clipPath id="plot"><rect width="100%" height="100%"/></clipPath></defs><rect width="50%" height="100%" clip-path="url(#plot)"/></svg>
    </div>`;
    const { host } = mount(source, "visual", "light");
    const [svg1, svg2] = Array.from(host.querySelectorAll("svg"));
    const cp1 = svg1!.querySelector("clipPath")!.getAttribute("id")!;
    const cp2 = svg2!.querySelector("clipPath")!.getAttribute("id")!;
    expect(cp1).not.toBe(cp2);
    expect(svg1!.querySelector(":scope > rect")!.getAttribute("clip-path")).toBe(`url(#${cp1})`);
    expect(svg2!.querySelector(":scope > rect")!.getAttribute("clip-path")).toBe(`url(#${cp2})`);
    expect(svg1!.querySelector(":scope > rect")!.getAttribute("width")).toBe("100%");
    const firstStop = svg1!.querySelector("stop")!;
    expect(firstStop.getAttribute("stop-color")).toBe("#405f7b");
    expect(firstStop.getAttribute("stop-opacity")).toBe("0.8");
  });

  it("enforces cumulative nested em font-size and expanded grid track ceilings", () => {
    const nested = `<div style="font-size: 20px"><div style="font-size: 2em"><div style="font-size: 2em"><div style="font-size: 2em"><div style="font-size: 2em">X</div></div></div></div></div>`;
    const { host } = mount(nested, "visual");
    const divs = Array.from(host.querySelectorAll("div"));
    expect(divs[3]!.style.getPropertyValue("font-size")).toBe("2em");
    expect(divs[4]!.style.getPropertyValue("font-size")).toBe("");

    const overGrid = `<div style="display: grid; grid-template-columns: repeat(33, 1fr 2fr)">G</div>`;
    const gHost = mount(overGrid, "visual").host;
    expect(gHost.querySelector("div")!.style.getPropertyValue("grid-template-columns")).toBe("");
  });

  it("supports grid-auto-rows and font-weight: var(--head-weight) in slide profile", () => {
    const slide = mount(`<section class="slide" style="display:grid;grid-auto-rows:1fr"><h2 style="font-weight:var(--head-weight)">Title</h2></section>`, "slide");
    expect(slide.host.querySelector("section")!.style.getPropertyValue("grid-auto-rows")).toBe("1fr");
    expect(slide.host.querySelector("h2")!.style.getPropertyValue("font-weight")).toBe("var(--head-weight)");
  });

  it("drops unsafe CSS declarations and preserves safe ones", () => {
    const source = `<div style="color: #112233; position: fixed; z-index: 999; background: url(https://evil.example/a.png); font-family: var(--gx-secret); filter: blur(4px); animation: spin 1s; padding: 8px !important; width: 120px; background-color: var(--bg)">Keep</div>`;
    const { host } = mount(source, "visual", "light");
    const div = host.querySelector("div")!;
    expect(div.style.getPropertyValue("color")).toBe("rgb(17, 34, 51)");
    expect(div.style.getPropertyValue("width")).toBe("120px");
    expect(div.style.getPropertyValue("background-color")).toBe("rgb(251, 250, 248)");
    expect(div.style.getPropertyValue("position")).toBe("");
    expect(div.style.getPropertyValue("z-index")).toBe("");
    expect(div.style.getPropertyValue("background")).toBe("");
    expect(div.style.getPropertyValue("font-family")).toBe("");
    expect(div.style.getPropertyValue("filter")).toBe("");
    expect(div.style.getPropertyValue("animation")).toBe("");
    expect(div.style.getPropertyValue("padding")).toBe("");
  });

  it("allows non-repeating linear/radial gradients and rejects repeating ones", () => {
    const ok = mount(`<div style="background: linear-gradient(to right, var(--blue-soft), var(--accent-soft))">G</div>`);
    expect(ok.host.querySelector("div")!.style.getPropertyValue("background")).toContain("linear-gradient");
    const bad = mount(`<div style="background: repeating-linear-gradient(red, blue)">G</div>`);
    expect(bad.host.querySelector("div")!.style.getPropertyValue("background")).toBe("");
  });

  it("scopes SVG definition IDs freshly per instance and validates typed url(#id) references", () => {
    const source = `<svg viewBox="0 0 100 40">
      <defs>
        <linearGradient id="grad" x1="0" y1="0" x2="1" y2="0">
          <stop offset="0" stop-color="#405f7b"/>
          <stop offset="1" stop-color="#85564a"/>
        </linearGradient>
        <clipPath id="clip"><rect x="0" y="0" width="80" height="40"/></clipPath>
      </defs>
      <rect x="0" y="0" width="100" height="40" fill="url(#grad)" clip-path="url(#clip)"/>
      <circle cx="10" cy="10" r="5" fill="url(#clip)"/>
      <circle cx="20" cy="20" r="5" fill="url(#missing)"/>
    </svg>`;
    const prepared = prepareStaticFragment(source, "visual");
    const first = document.createElement("div");
    const second = document.createElement("div");
    first.append(prepared.instantiate(document, "light"));
    second.append(prepared.instantiate(document, "dark"));

    const id1 = first.querySelector("linearGradient")!.getAttribute("id")!;
    const id2 = second.querySelector("linearGradient")!.getAttribute("id")!;
    expect(id1).toMatch(/^gxv-\d+-s\d+-grad$/);
    expect(id2).toMatch(/^gxv-\d+-s\d+-grad$/);
    expect(id1).not.toBe(id2);
    expect(first.querySelector("svg > rect")!.getAttribute("fill")).toBe(`url(#${id1})`);
    expect(second.querySelector("svg > rect")!.getAttribute("fill")).toBe(`url(#${id2})`);
    const clip1 = first.querySelector("clipPath")!.getAttribute("id")!;
    expect(first.querySelector("svg > rect")!.getAttribute("clip-path")).toBe(`url(#${clip1})`);
    const circles = first.querySelectorAll("circle");
    expect(circles[0]!.getAttribute("fill")).toBeNull(); // wrong type (clipPath used as fill)
    expect(circles[1]!.getAttribute("fill")).toBeNull(); // unresolved target
  });

  it("rejects duplicate SVG definition IDs and enforces input byte/scalar bounds", () => {
    expect(() => prepareStaticFragment(
      `<svg viewBox="0 0 10 10"><defs><linearGradient id="d"/><radialGradient id="d"/></defs></svg>`,
      "visual",
    )).toThrow(/Duplicate SVG definition id/);
    expect(() => prepareStaticFragment(`<div>${"a".repeat(60_001)}</div>`, "visual")).toThrow(/exceeds/);
  });

  it("strips dangerous elements and attributes while preserving passive text", () => {
    const source = `<div data-x="1" aria-label="auth" onclick="evil()" tabindex="0">
      <script>evil()</script>
      <img src="https://evil.example/x.png"/>
      <iframe src="https://evil.example"></iframe>
      <form><input value="x"/></form>
      <svg viewBox="0 0 20 20"><foreignObject><p>bad</p></foreignObject><use href="#x"/><text x="2" y="12">kept</text></svg>
      <span>ok</span>
    </div>`;
    const { host } = mount(source, "visual");
    expect(host.querySelector("script, img, iframe, form, input, foreignObject, use")).toBeNull();
    const div = host.querySelector("div")!;
    expect(div.getAttribute("data-x")).toBeNull();
    expect(div.getAttribute("aria-label")).toBeNull();
    expect(div.getAttribute("onclick")).toBeNull();
    expect(div.getAttribute("tabindex")).toBeNull();
    expect(host.querySelector("text")?.textContent).toBe("kept");
    expect(host.querySelector("span")?.textContent).toBe("ok");
  });

  it("enforces profile separation for <gunther-chart> and slide variables", () => {
    const chartHtml = `<section class="slide dark" style="background: var(--dark-bg)"><gunther-chart onclick="x()"></gunther-chart><a href="https://evil.example">label</a></section>`;
    const slide = mount(chartHtml, "slide");
    expect(slide.prepared.hasChartSlot).toBe(true);
    const sec = slide.host.querySelector("section")!;
    expect(sec.getAttribute("class")).toBe("slide dark");
    expect(sec.style.getPropertyValue("background")).toBe("var(--dark-bg)");
    expect(slide.host.querySelector("gunther-chart")?.attributes.length).toBe(0);
    expect(slide.host.querySelector("a")).toBeNull();
    expect(slide.host.querySelector("span")?.textContent).toBe("label");

    const visual = mount(chartHtml, "visual");
    expect(visual.prepared.hasChartSlot).toBe(false);
    expect(visual.host.querySelector("gunther-chart")).toBeNull();
    expect(visual.host.querySelector("section")?.getAttribute("class")).toBeNull();
    expect(visual.host.querySelector("section")?.style.getPropertyValue("background")).toBe("");
  });

  it("resolves winning font-size once against parent rather than chaining class + inline on same element", () => {
    const source = `<style>.small { font-size: 12px; }</style>
      <div style="font-size: 160px"><p class="small" style="font-size: 2em">Too big</p></div>`;
    const { host } = mount(source, "visual");
    expect(host.querySelector("div")!.style.getPropertyValue("font-size")).toBe("160px");
    // 2em against 160px parent = 320px > 256px ceiling, so font-size is dropped (not computed as 2em * 12px = 24px).
    expect(host.querySelector("p")!.style.getPropertyValue("font-size")).toBe("");
  });

  it("charges a multi-selector rule once per matched element", () => {
    const decls = [
      "padding: 4px", "margin: 0", "font-size: 12px", "line-height: 1.4",
      "text-align: left", "vertical-align: top", "font-weight: 500", "letter-spacing: 0",
      "border-style: solid", "border-width: 1px", "border-color: var(--line)",
      "color: var(--ink)", "background-color: var(--card)", "display: table-cell",
    ].join("; ");
    const rows = `<tr>${'<td class="metric">1</td>'.repeat(300)}</tr>`;
    const source = `<style>td, .metric { ${decls}; }</style><table><tbody>${rows}</tbody></table>`;
    // 300 cells * 14 declarations = 4,200 <= 8,192 (double-counting would hit 8,400 and throw).
    const { host } = mount(source, "visual");
    expect(host.querySelectorAll("td")).toHaveLength(300);
    expect(host.querySelector("td")!.style.getPropertyValue("padding")).toBe("4px");
  });

  it("backtracks for chained descendant and general-sibling selectors", () => {
    const desc = `<style>section > div span { color: var(--accent); }</style>
      <section><div><div><span>Value</span></div></div></section>`;
    expect(mount(desc, "visual", "light").host.querySelector("span")!.style.getPropertyValue("color"))
      .toBe("rgb(133, 86, 74)");

    const sib = `<style>h2 ~ div span { color: var(--blue); }</style>
      <div><h2>Title</h2><p>Note</p><div><span>Later</span></div></div>`;
    expect(mount(sib, "visual", "light").host.querySelector("span")!.style.getPropertyValue("color"))
      .toBe("rgb(64, 95, 123)");
  });

  it("computes theme/literal paint flags and named-color luminance from surviving winning declarations", () => {
    const overridden = `<style>.card { background: var(--surface); }</style>
      <div class="card" style="background: white">Paper</div>`;
    expect(mount(overridden, "visual", "dark").prepared.themed).toBe(false);

    const navyDark = `<div style="background: navy; color: #f8fafc">Dark card</div>`;
    expect(mount(navyDark, "visual", "dark").prepared.themed).toBe(true);
  });

  it("resolves rem against document root size and emits canonical px so child em ceiling stays consistent", () => {
    const source = `<div style="font-size: 9rem"><p style="font-size: 2em">Overflow</p></div>`;
    const { host } = mount(source, "visual");
    // 9rem at 16px root = 144px; child 2em = 288px > 256px ceiling, so child font-size is dropped.
    expect(host.querySelector("div")!.style.getPropertyValue("font-size")).toBe("144px");
    expect(host.querySelector("p")!.style.getPropertyValue("font-size")).toBe("");
  });

  it("handles chained general-sibling selectors over 300 rows in linear time via memoization", () => {
    const rows = [
      `<tr class="selected"><td>0</td></tr>`,
      ...Array.from({ length: 299 }, (_, i) => `<tr><td>${i + 1}</td></tr>`),
    ].join("");
    const source = `<style>tr.selected ~ tr ~ tr ~ tr { color: var(--accent); }</style><table><tbody>${rows}</tbody></table>`;
    const start = performance.now();
    const { host } = mount(source, "visual", "light");
    const elapsedMs = performance.now() - start;
    const allRows = host.querySelectorAll("tr");
    expect(allRows).toHaveLength(300);
    expect(allRows[2]!.style.getPropertyValue("color")).toBe("");
    expect(allRows[3]!.style.getPropertyValue("color")).toBe("rgb(133, 86, 74)");
    expect(elapsedMs).toBeLessThan(1_000);
  });

  it("separates effective background-color from background shorthand so longhand overrides clear theme var", () => {
    const source = `<style>.card { background: var(--surface); }</style>
      <div class="card" style="background-color: white">Paper card</div>`;
    expect(mount(source, "visual", "dark").prepared.themed).toBe(false);
  });
});
