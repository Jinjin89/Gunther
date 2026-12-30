import { describe, expect, it } from "vitest";
import { supportsExcerptAutoRead } from "./streamDescriptions";

describe("supportsExcerptAutoRead", () => {
  it("allows article and web stream adapters outside papers", () => {
    for (const adapter of ["rss_atom", "page_links", "sitemap", "rsshub", "web_watch"]) {
      expect(supportsExcerptAutoRead(adapter, "articles"), `${adapter}/articles`).toBe(true);
      expect(supportsExcerptAutoRead(adapter, "news"), `${adapter}/news`).toBe(true);
      expect(supportsExcerptAutoRead(adapter, "media"), `${adapter}/media`).toBe(true);
      expect(supportsExcerptAutoRead(adapter, "papers"), `${adapter}/papers`).toBe(false);
    }
  });

  it("excludes literature watches, filings, radars, and unknown adapters", () => {
    for (const adapter of [
      "arxiv",
      "pubmed",
      "europe_pmc",
      "openalex",
      "sec_edgar",
      "trending",
      "google_news",
      "google_trends",
      "wikimedia_top",
      "future_record_adapter",
    ]) {
      expect(supportsExcerptAutoRead(adapter, "articles"), `${adapter}/articles`).toBe(false);
      expect(supportsExcerptAutoRead(adapter, "news"), `${adapter}/news`).toBe(false);
      expect(supportsExcerptAutoRead(adapter, "trending"), `${adapter}/trending`).toBe(false);
      expect(supportsExcerptAutoRead(adapter, "papers"), `${adapter}/papers`).toBe(false);
    }
  });
});
