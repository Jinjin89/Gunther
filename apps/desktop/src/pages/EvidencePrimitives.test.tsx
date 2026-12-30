import type { ConversationCitation } from "@gunther/contracts";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Rss } from "lucide-react";
import { expect, it } from "vitest";
import { citationKind, isExternalCitation, isFeedCitation, isRunCitation, isWebCitation } from "../components/evidence/citationKind";
import { AgentSteps } from "./AnswerBody";
import { citationMeta, citationSummary, CoverageMeter, sourceKindMeta, StepTimeline } from "./EvidencePrimitives";
import { externalFindKey, webFindOf } from "./useImportWebFind";

const page: ConversationCitation = {
  id: "passage", sourceId: "", sourceTitle: "Daily reading", url: "https://example.org/post#section",
  quote: "Original text.", locator: "example.org", assertionId: null, status: "provisional", confidence: 0,
};
const feed: ConversationCitation = {
  ...page, kind: "feed", feedItemId: "item-a", publishedAt: null, locator: "Publisher · Seen 2026-12-29",
};

it("classifies explicit citations before considering the older URL and source ID convention", () => {
  for (const citation of [feed, { ...feed, url: null }]) {
    expect(citationKind(citation)).toBe("feed");
    expect(isFeedCitation(citation)).toBe(true);
    expect(isExternalCitation(citation)).toBe(true);
    expect(isWebCitation(citation)).toBe(false);
    expect(isRunCitation(citation)).toBe(false);
  }
  expect(citationKind(page)).toBe("web");
  expect(isWebCitation(page)).toBe(true);
  expect(isExternalCitation(page)).toBe(true);
  expect(isFeedCitation(page)).toBe(false);
  expect(citationKind({ ...page, sourceId: "src" })).toBe("library");
  expect(citationKind({ ...page, url: null })).toBe("library");
  expect(isExternalCitation({ ...page, kind: "library" })).toBe(false);
  expect(isExternalCitation({ ...page, kind: "run" })).toBe(false);
});

it("keeps the feed locator and counts distinct feed items even when several share a web URL", () => {
  const mark = { icon: Rss, tone: "feed", kindLabel: "Feed" };
  expect(sourceKindMeta("feed")).toEqual(mark);
  expect(citationMeta(feed, [])).toEqual({ ...mark, locator: feed.locator });
  const otherPassage = { ...feed, id: "next", url: null };
  expect(citationSummary([feed, otherPassage])).toBe("1 source · 1 feed");
  expect(citationSummary([feed, otherPassage, { ...feed, feedItemId: "item-b" }, page], true))
    .toBe("3 sources · 2 feeds · 1 web");
});

it("uses stable import keys and accepts only a string feed version from saved metadata", () => {
  const invalid = { ...feed, sourceMetadata: { feedVersion: 42 } };
  expect(webFindOf(invalid).feedVersion).toBeUndefined();
  expect(externalFindKey(webFindOf(feed))).toBe("feed:item-a");
  expect(externalFindKey(webFindOf({ ...feed, url: null }))).toBe("feed:item-a");
  expect(externalFindKey(webFindOf(page))).toBe("https://example.org/post");
});

it("marks feed searches in both the compact timeline and the answer steps", () => {
  const steps = [{ tool: "search_feeds", label: "Searching feeds", query: "", found: 3, error: null }];
  const { rerender } = render(<StepTimeline steps={steps} />);
  const row = screen.getByRole("listitem");
  expect(row.querySelector(".lucide-rss")).toBeVisible();
  expect(within(row).getByText("3")).toBeVisible();
  rerender(<AgentSteps steps={steps} />);
  expect(screen.getByRole("listitem").querySelector(".lucide-rss")).toBeVisible();
  expect(screen.getByText("3 results")).toBeVisible();
});

it("shows search counts including zero and shows errors for method steps", () => {
  render(<StepTimeline steps={[
    { tool: "search_library", label: "Searched the library", query: "", found: 2, error: null },
    { tool: "search_web", label: "Searched the web", query: "", found: 0, error: null },
    { tool: "check", label: "Checked the method", query: "", found: 4, error: null },
    { tool: "revise", label: "Revised the answer", query: "", found: 0, error: null },
    { tool: "frame", label: "Framed the question", query: "", found: 3, error: null },
    { tool: "revise", label: "Revision failed", query: "", found: 1, error: "The revision timed out" },
  ]} />);

  const timeline = within(screen.getByRole("list", { name: "How this was answered" }));
  expect(timeline.getByText("2").closest("li")).toHaveTextContent("Searched the library");
  expect(timeline.getByText("0").closest("li")).toHaveTextContent("Searched the web");
  for (const label of ["Checked the method", "Revised the answer", "Framed the question"]) {
    expect(timeline.getByText(label).closest("li")?.textContent).toBe(label);
  }
  const error = timeline.getByText("The revision timed out");
  expect(error).toHaveClass("is-error");
  expect(error.closest("li")).toHaveTextContent("Revision failed");
  expect(timeline.queryByText("1")).not.toBeInTheDocument();
});

it("shows the verified check alongside nonfactual segments in a single summary line", () => {
  const { container } = render(<CoverageMeter summary="2 claims verified" segments={[
    { tone: "verified", count: 2 }, { tone: "neutral", count: 1 },
  ]} />);

  expect(screen.getByText("2 claims verified")).toBeVisible();
  expect(container.querySelector(".evidence-coverage-line .lucide-check")).toBeInTheDocument();
  expect(container.querySelector("details")).not.toBeInTheDocument();
});

it("opens the flagged claims and leaves unflagged claims out of the disclosure", async () => {
  const user = userEvent.setup();
  const { container } = render(<CoverageMeter summary="1 of 2 claims verified" segments={[
    { tone: "verified", count: 1 }, { tone: "warning", count: 1 },
  ]} claims={[
    { id: "verified", n: 1, text: "A supported finding", refs: [1], verdict: "supported", reason: "" },
    { id: "partial", n: 2, text: "A qualified finding uses `arr[1]` [2].", refs: [2], verdict: "partly", reason: "Only one condition was measured" },
  ]} />);

  const summary = screen.getByText("1 of 2 claims verified");
  const reason = screen.getByText("Only one condition was measured");
  expect(summary.closest("details")).not.toHaveAttribute("open");
  expect(reason).not.toBeVisible();
  expect(container.querySelector(".evidence-coverage-line .lucide-check")).not.toBeInTheDocument();

  await user.click(summary);
  expect(screen.getByText("Partly supported")).toBeVisible();
  const finding = screen.getByText(/A qualified finding/);
  expect(finding).toBeVisible();
  expect(finding).toHaveTextContent("A qualified finding uses `arr[1]`.");
  expect(reason).toBeVisible();
  expect(screen.queryByText("A supported finding")).not.toBeInTheDocument();
});
