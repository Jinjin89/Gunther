import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import {
  allIdentifiers,
  IdentifierPill,
  LinkifiedText,
  LinkPillStrip,
  safeExternalUrl,
} from "./feedLinks";

describe("safeExternalUrl", () => {
  it("accepts standard http and https URLs", () => {
    expect(safeExternalUrl("https://example.org/paper?a=1")?.href).toBe("https://example.org/paper?a=1");
    expect(safeExternalUrl("  http://news.example/item  ")?.href).toBe("http://news.example/item");
  });

  it("rejects non-http protocols, credentials, loopback hosts, whitespace, and oversized URLs", () => {
    expect(safeExternalUrl("javascript:alert(1)")).toBeNull();
    expect(safeExternalUrl("file:///etc/passwd")).toBeNull();
    expect(safeExternalUrl("mailto:a@example.org")).toBeNull();
    expect(safeExternalUrl("https://user:pass@example.org/")).toBeNull();
    expect(safeExternalUrl("http://localhost:3000/")).toBeNull();
    expect(safeExternalUrl("http://foo.localhost/")).toBeNull();
    expect(safeExternalUrl("http://0.0.0.0:8080/")).toBeNull();
    expect(safeExternalUrl("http://127.0.0.1:8000/")).toBeNull();
    expect(safeExternalUrl("http://127.5.4.3/")).toBeNull();
    expect(safeExternalUrl("http://[::1]:8000/")).toBeNull();
    expect(safeExternalUrl("http://[::ffff:127.0.0.1]/")).toBeNull();
    expect(safeExternalUrl("https://localhost./foo")).toBeNull();
    expect(safeExternalUrl("http://./foo")).toBeNull();
    expect(safeExternalUrl("https://.../foo")).toBeNull();
    expect(safeExternalUrl("https://example.org/has space")).toBeNull();
    expect(safeExternalUrl(`https://example.org/${"a".repeat(4096)}`)).toBeNull();
  });
});

describe("allIdentifiers", () => {
  it("maps doi, arxiv, pmid, and extra.pmcid to canonical URLs without duplicates", () => {
    const ids = allIdentifiers({
      identifiers: ["doi:10.1000/xyz/1", "arxiv:2612.12345", "pmid:12345", "url:https://ignored.example"],
      extra: { pmcid: "PMC987654" },
    });
    expect(ids).toEqual([
      { kind: "doi", label: "DOI", value: "10.1000/xyz/1", href: "https://doi.org/10.1000/xyz/1" },
      { kind: "arxiv", label: "arXiv", value: "2612.12345", href: "https://arxiv.org/abs/2612.12345" },
      { kind: "pmid", label: "PMID", value: "12345", href: "https://pubmed.ncbi.nlm.nih.gov/12345/" },
      { kind: "pmcid", label: "PMCID", value: "PMC987654", href: "https://pmc.ncbi.nlm.nih.gov/articles/PMC987654/" },
    ]);

    const deduped = allIdentifiers({
      identifiers: ["pmcid:pmc987654"],
      extra: { pmcid: "PMC987654" },
    });
    expect(deduped).toHaveLength(1);
  });

  it("ignores invalid extra.pmcid values", () => {
    expect(allIdentifiers({ identifiers: [], extra: { pmcid: "not-a-pmc" } })).toEqual([]);
  });

  it("preserves slash in legacy arXiv IDs and returns null href for malformed identifiers", () => {
    const ids = allIdentifiers({
      identifiers: [
        "arxiv:hep-th/9901001v2",
        "arxiv:not-an-arxiv-id",
        "doi:not-a-doi",
        "pmid:abc123",
        "pmcid:PMC-BAD",
      ],
      extra: {},
    });
    expect(ids).toEqual([
      { kind: "arxiv", label: "arXiv", value: "hep-th/9901001v2", href: "https://arxiv.org/abs/hep-th/9901001v2" },
      { kind: "arxiv", label: "arXiv", value: "not-an-arxiv-id", href: null },
      { kind: "doi", label: "DOI", value: "not-a-doi", href: null },
      { kind: "pmid", label: "PMID", value: "abc123", href: null },
      { kind: "pmcid", label: "PMCID", value: "PMC-BAD", href: null },
    ]);
  });
});

describe("IdentifierPill", () => {
  it("renders a clickable link and a separate copy button", async () => {
    const onNotify = vi.fn();
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    render(
      <IdentifierPill
        id={{ kind: "doi", label: "DOI", value: "10.1000/abc", href: "https://doi.org/10.1000/abc" }}
        onNotify={onNotify}
      />,
    );
    const link = screen.getByRole("link", { name: /DOI 10\.1000\/abc/ });
    expect(link).toHaveAttribute("href", "https://doi.org/10.1000/abc");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(link).toHaveAttribute("target", "_blank");

    await user.click(screen.getByRole("button", { name: "Copy DOI 10.1000/abc" }));
    expect(writeText).toHaveBeenCalledWith("10.1000/abc");
    expect(onNotify).toHaveBeenCalledWith("DOI copied.");
  });
});

describe("LinkifiedText", () => {
  it("preserves balanced parentheses while stripping trailing sentence punctuation", () => {
    const { container } = render(
      <p>
        <LinkifiedText text="See (https://example.org/CRISPR_(gene)). Also doi: 10.1038/s41586-024-00001-2, and https://example.org/a)." />
      </p>,
    );
    const links = screen.getAllByRole("link");
    expect(links).toHaveLength(3);
    expect(links[0]).toHaveAttribute("href", "https://example.org/CRISPR_(gene)");
    expect(links[1]).toHaveAttribute("href", "https://doi.org/10.1038/s41586-024-00001-2");
    expect(links[2]).toHaveAttribute("href", "https://example.org/a");
    expect(container.textContent).toBe(
      "See (https://example.org/CRISPR_(gene)). Also doi: 10.1038/s41586-024-00001-2, and https://example.org/a).",
    );
  });

  it("truncates URL labels longer than 56 characters while preserving the full href in title", () => {
    const longUrl = "https://example.org/research/2026/december/very-long-article-slug-exceeding-limit";
    render(<LinkifiedText text={longUrl} />);
    const link = screen.getByRole("link");
    expect(link).toHaveAttribute("href", longUrl);
    expect(link).toHaveAttribute("title", longUrl);
    expect(link.textContent!.length).toBeLessThanOrEqual(56);
    expect(link.textContent).toMatch(/…$/);
  });

  it("does not link localhost or loopback URLs", () => {
    render(<LinkifiedText text="Local http://127.0.0.1:8000/test and http://localhost/x stay text." />);
    expect(screen.queryAllByRole("link")).toHaveLength(0);
  });
});

describe("LinkPillStrip", () => {
  it("renders only safe external pill links", () => {
    render(
      <LinkPillStrip
        label="Related links"
        links={[
          { text: "Paper", url: "https://arxiv.org/abs/2612.12345" },
          { text: "Bad", url: "javascript:alert(1)" },
          { text: "", url: "https://news.example/story" },
        ]}
      />,
    );
    const links = screen.getAllByRole("link");
    expect(links).toHaveLength(2);
    expect(links[0]).toHaveAttribute("href", "https://arxiv.org/abs/2612.12345");
    expect(links[0]).toHaveTextContent("Paper");
    expect(links[1]).toHaveAttribute("href", "https://news.example/story");
    expect(links[1]).toHaveTextContent("news.example");
  });
});
