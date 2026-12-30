import type { ConversationCitation, SearchedHit, SourceSummary } from "@gunther/contracts";

export type CitationKind = NonNullable<ConversationCitation["kind"]>;

/** Older citations may omit kind; a URL without a library source identifies a web passage. */
export function citationKind(citation: ConversationCitation | SearchedHit): CitationKind {
  if (citation.kind) return citation.kind;
  return !citation.sourceId && citation.url ? "web" : "library";
}

export function isExternalCitation(citation: ConversationCitation | SearchedHit): boolean {
  const kind = citationKind(citation);
  return kind === "web" || kind === "feed";
}

export function isWebCitation(citation: ConversationCitation): boolean {
  return citationKind(citation) === "web";
}

export function isFeedCitation(citation: ConversationCitation): boolean {
  return citation.kind === "feed";
}

/** Passages from the same feed item share a source even if its URL is redacted. */
export function citationSourceKey(citation: ConversationCitation): string {
  const id = isExternalCitation(citation)
    ? (isFeedCitation(citation) && citation.feedItemId) || citation.url
    : citation.sourceId;
  return `${citationKind(citation)}:${id || citation.id}`;
}

export function isRunCitation(citation: ConversationCitation): boolean {
  return citation.kind === "run";
}

export function runCitationLabel({ toolName, epistemicLabel }: ConversationCitation): string {
  if (!toolName || toolName === "run_python" || epistemicLabel?.toLowerCase() === "computed") return "Computed";
  return `From ${toolName}`;
}

export function isDerivedSource(source: Pick<SourceSummary, "id" | "isDerived" | "origin">): boolean {
  return source.isDerived === true || source.origin?.kind === "tool_run";
}
