import type { ConversationCitation, SourceSummary } from "@gunther/contracts";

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

/** Older citations may omit kind; a URL without a library source identifies a web passage. */
export function isWebCitation(citation: ConversationCitation): boolean {
  return citation.kind ? citation.kind === "web" : !citation.sourceId && Boolean(citation.url);
}
