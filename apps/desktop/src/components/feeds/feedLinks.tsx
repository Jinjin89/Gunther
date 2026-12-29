import type { FeedInlineLinkOut, FeedItemOut } from "@gunther/contracts";
import { Copy, ExternalLink } from "lucide-react";
import type { ReactNode } from "react";
import { isLoopbackHost as isSharedLoopbackHost } from "../../externalLinks";

const IDENTIFIER_LABELS: Record<string, string> = {
  doi: "DOI",
  arxiv: "arXiv",
  pmid: "PMID",
  pmcid: "PMCID",
};

const IDENTIFIER_PATTERNS: Record<string, RegExp> = {
  doi: /^10\.\d{4,9}\/\S+$/i,
  arxiv: /^(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?\/\d{7})(?:v\d+)?$/i,
  pmid: /^\d+$/,
  pmcid: /^PMC\d+$/i,
};

function isLoopbackHost(rawHost: string): boolean {
  if (isSharedLoopbackHost(rawHost)) return true;
  const host = rawHost.trim().toLowerCase().replace(/^\[|\]$/g, "").replace(/\.+$/, "");
  return !host || host.endsWith(".localhost") || host === "::" || host === "0:0:0:0:0:0:0:0" || host === "0:0:0:0:0:0:0:1";
}

/** Validates an external http(s) URL before rendering it as a clickable link. */
export function safeExternalUrl(raw: string | null | undefined): URL | null {
  if (!raw) return null;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.length > 4096) return null;
  // Match src-tauri/src/external_links.rs: reject whitespace and control chars.
  if (/[\u0000-\u001f\u007f\s]/.test(trimmed)) return null;
  let url: URL;
  try {
    url = new URL(trimmed);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  if (url.username || url.password) return null;
  if (isLoopbackHost(url.hostname)) return null;
  if (url.href.length > 4096) return null;
  return url;
}

export interface NormalizedIdentifier {
  kind: string;
  label: string;
  value: string;
  href: string | null;
}

function canonicalIdentifierHref(kind: string, value: string): string | null {
  const pattern = IDENTIFIER_PATTERNS[kind];
  if (!pattern || !pattern.test(value)) return null;
  let raw: string | null = null;
  switch (kind) {
    case "doi":
      raw = `https://doi.org/${value.split("/").map(encodeURIComponent).join("/")}`;
      break;
    case "arxiv":
      raw = `https://arxiv.org/abs/${value.split("/").map(encodeURIComponent).join("/")}`;
      break;
    case "pmid":
      raw = `https://pubmed.ncbi.nlm.nih.gov/${encodeURIComponent(value)}/`;
      break;
    case "pmcid":
      raw = `https://pmc.ncbi.nlm.nih.gov/articles/${encodeURIComponent(value.toUpperCase())}/`;
      break;
    default:
      return null;
  }
  return safeExternalUrl(raw)?.href ?? null;
}

/** Merges item.identifiers with item.extra.pmcid and attaches canonical paper URLs. */
export function allIdentifiers(
  item: Pick<FeedItemOut, "identifiers" | "extra">,
): NormalizedIdentifier[] {
  const result: NormalizedIdentifier[] = [];
  const seen = new Set<string>();

  const push = (rawKind: string, rawValue: string) => {
    const kind = rawKind.trim().toLowerCase();
    const value = rawValue.trim();
    if (!value || kind === "url") return;
    const dedupeKey = `${kind}:${value.toLowerCase()}`;
    if (seen.has(dedupeKey)) return;
    seen.add(dedupeKey);
    const label = IDENTIFIER_LABELS[kind] ?? "";
    const href = canonicalIdentifierHref(kind, value);
    result.push({ kind, label, value, href });
  };

  for (const entry of item.identifiers) {
    const sep = entry.indexOf(":");
    if (sep === -1) {
      push("", entry);
      continue;
    }
    const kind = entry.slice(0, sep);
    const value = entry.slice(sep + 1);
    push(kind, value);
  }

  const extraPmcid = item.extra?.pmcid;
  if (typeof extraPmcid === "string") {
    const match = /^(PMC\d+)$/i.exec(extraPmcid.trim());
    if (match?.[1]) push("pmcid", match[1].toUpperCase());
  }

  return result;
}

export function IdentifierPill({
  id,
  onNotify,
}: {
  id: NormalizedIdentifier;
  onNotify: (message: string) => void;
}) {
  const displayName = id.label || "Identifier";
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(id.value);
      onNotify(`${displayName} copied.`);
    } catch {
      onNotify(`Could not copy ${displayName}. Select the text to copy it manually.`);
    }
  };

  return (
    <span className="feed-id-group">
      {id.href ? (
        <a
          className="feed-id-link"
          href={id.href}
          target="_blank"
          rel="noopener noreferrer"
          title={`Open ${displayName} ${id.value}`}
        >
          <span>{id.label && <b>{id.label} </b>}{id.value}</span>
          <ExternalLink size={10} aria-hidden="true" />
        </a>
      ) : (
        <span className="feed-id-text">
          {id.label && <b>{id.label} </b>}{id.value}
        </span>
      )}
      <button
        type="button"
        className="feed-id-copy"
        aria-label={`Copy ${displayName} ${id.value}`}
        title={`Copy ${displayName}`}
        onClick={() => void copy()}
      >
        <Copy size={10} aria-hidden="true" />
      </button>
    </span>
  );
}

const TOKEN_RE = /https?:\/\/[^\s<>"]+|doi:\s*10\.\d{4,9}\/[^\s<>"]+/gi;
const TRAILING_PUNCT = new Set([".", ",", ";", ":", "!", "?", "'", "\u201d", "\u2019"]);
const CLOSING_PAIRS: Record<string, string> = { ")": "(", "]": "[", "}": "{" };

function countChar(text: string, ch: string): number {
  let total = 0;
  for (let i = 0; i < text.length; i++) {
    if (text[i] === ch) total++;
  }
  return total;
}

function trimTrailingBalanced(raw: string): { token: string; trailing: string } {
  let token = raw;
  let trailing = "";
  while (token.length > 0) {
    const last = token[token.length - 1]!;
    if (TRAILING_PUNCT.has(last)) {
      trailing = last + trailing;
      token = token.slice(0, -1);
      continue;
    }
    const opener = CLOSING_PAIRS[last];
    if (opener && countChar(token, last) > countChar(token, opener)) {
      trailing = last + trailing;
      token = token.slice(0, -1);
      continue;
    }
    break;
  }
  return { token, trailing };
}

function truncateLinkLabel(url: URL, raw: string, isDoi: boolean): string {
  if (raw.length <= 56) return raw;
  if (isDoi) return `${raw.slice(0, 55)}…`;
  const path = url.pathname === "/" && !url.search && !url.hash ? "" : `${url.pathname}${url.search}${url.hash}`;
  const compact = `${url.host}${path}`;
  return compact.length > 56 ? `${compact.slice(0, 55)}…` : compact;
}

/** Auto-links plain-text http(s) URLs and DOIs while keeping balanced parentheses intact. */
export function LinkifiedText({ text }: { text: string }) {
  if (!text) return null;
  const parts: ReactNode[] = [];
  let lastIndex = 0;
  TOKEN_RE.lastIndex = 0;
  let match: RegExpExecArray | null;

  while ((match = TOKEN_RE.exec(text)) !== null) {
    const start = match.index;
    const raw = match[0];
    if (start > lastIndex) parts.push(text.slice(lastIndex, start));

    const { token, trailing } = trimTrailingBalanced(raw);
    const isDoi = /^doi:/i.test(token);
    const doiValue = isDoi ? token.replace(/^doi:\s*/i, "") : "";
    const hrefRaw = isDoi
      ? canonicalIdentifierHref("doi", doiValue)
      : token;
    const safe = safeExternalUrl(hrefRaw);

    if (safe) {
      parts.push(
        <a
          key={`${start}-${safe.href}`}
          href={safe.href}
          target="_blank"
          rel="noopener noreferrer"
          title={safe.href}
        >
          {truncateLinkLabel(safe, token, isDoi)}
        </a>,
      );
    } else {
      parts.push(token);
    }
    if (trailing) parts.push(trailing);
    lastIndex = start + raw.length;
  }

  if (lastIndex === 0) return <>{text}</>;
  if (lastIndex < text.length) parts.push(text.slice(lastIndex));
  return <>{parts}</>;
}

/** Shared horizontal row of clickable external pill chips for inline and related links. */
export function LinkPillStrip({
  links,
  label,
}: {
  links?: FeedInlineLinkOut[] | undefined;
  label?: string | undefined;
}) {
  const safeLinks = (links ?? []).flatMap((link) => {
    const safe = safeExternalUrl(link.url);
    return safe ? [{ text: link.text, safe }] : [];
  });
  if (!safeLinks.length) return null;
  return (
    <span className="feed-link-strip" {...(label ? { "aria-label": label } : {})}>
      {safeLinks.map(({ text, safe }, index) => (
        <a
          key={`${safe.href}-${index}`}
          className="feed-link-pill"
          href={safe.href}
          target="_blank"
          rel="noopener noreferrer"
          title={safe.href}
        >
          <span>{text || safe.host}</span>
          <ExternalLink size={10} aria-hidden="true" />
        </a>
      ))}
    </span>
  );
}
