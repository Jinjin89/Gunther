import type { Assertion, NotebookNote, SourceDetail, SourceStructure } from "@gunther/contracts";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiRequestError } from "../api";
import type { MarkdownEditorProps } from "../components/markdown/MarkdownEditor";
import { KEY_RESULTS_CHANGED_EVENT } from "../keyResults/events";
import { makeBase, makeTrashItem } from "../test/fixtures";
import { ItemPage, type ItemPageProps } from "./ItemPage";

const api = vi.hoisted(() => ({
  workspaceBootstrap: vi.fn(),
  source: vi.fn(),
  sourceDigest: vi.fn(),
  updateSourceContent: vi.fn(),
  retrySourceAnalysis: vi.fn(),
  sourceDocument: vi.fn(),
  sourceStructure: vi.fn(),
  notes: vi.fn(),
  updateNote: vi.fn(),
  fileNote: vi.fn(),
  fileSource: vi.fn(),
  updateSourceAssertionStatuses: vi.fn(),
  updateAssertionStatus: vi.fn(),
  reprocessSource: vi.fn(),
  sourcePaper: vi.fn(),
  trashSource: vi.fn(),
  trashNote: vi.fn(),
  restoreFromTrash: vi.fn(),
  transcribeAgainStatus: vi.fn(),
  transcribeAgain: vi.fn(),
}));

vi.mock("../api", async (importOriginal) => ({
  ApiRequestError: (await importOriginal<typeof import("../api")>()).ApiRequestError,
  knowledgeApi: api,
  sourceAssetUrl: (id: string) => `/api/assets/${id}`,
  recordingAssetUrl: (id: string) => `/api/recordings/${id}`,
}));

vi.mock("../components/markdown/MarkdownEditor", () => ({
  preloadMarkdownEditor: vi.fn(),
  MarkdownEditor: ({ value, onChange, ariaLabel, onEscape, disabled, maxLength }: MarkdownEditorProps) => (
    <textarea aria-label={ariaLabel} value={value} disabled={disabled} maxLength={maxLength}
      onChange={(event) => onChange(event.target.value)}
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          onEscape?.();
        }
      }}
    />
  ),
}));

const bases = [makeBase({ id: "biology", title: "Biology" }), makeBase({ id: "computing", title: "Computing", color: "blue" })];

const source = (overrides: Partial<SourceDetail> = {}): SourceDetail => ({
  id: "src_1",
  title: "Captured item",
  kind: "note",
  createdAt: "2026-09-20T10:00:00.000Z",
  assertionCount: 0,
  entityCount: 0,
  content: "Plain **text**.",
  assertions: [],
  webSnapshot: null,
  knowledgeBases: [],
  ...overrides,
});

const note = (overrides: Partial<NotebookNote> = {}): NotebookNote => ({
  id: "note_1",
  title: "Reading plan",
  content: "## This week\n\n- [ ] Read chapter 2\n- [x] Buy the book",
  status: "inbox",
  pinned: false,
  knowledgeBaseId: null,
  promotedSourceId: null,
  createdAt: "2026-09-20T10:00:00.000Z",
  updatedAt: "2026-09-20T10:00:00.000Z",
  ...overrides,
});

const structure = (blocks: SourceStructure["blocks"], state: SourceStructure["processing"]["state"] = "ready"): SourceStructure => ({
  sourceId: "src_1",
  revisionId: "rev_1",
  processing: { state, jobId: null, revisionId: "rev_1", warning: null },
  parser: "gunther-asset-v1",
  nextOffset: null,
  blocks,
});

const olderPhoto = () => source({
  kind: "image",
  title: "Whiteboard",
  content: [
    "# Original file\n\nFile: board.png\nMedia type: image/png",
    "## OCR provenance\n\nOCR status: complete\nOCR provider: vision",
    "## Processing note\n\nSome lines were not recognised.",
    "## Extracted content\n\n<!-- gunther:page=1 -->\n"
      + "<!-- gunther:ocr-region=1,2,3,4 unit=ppm provider=vision -->\nText from the saved photo.",
  ].join("\n\n"),
  asset: { id: "ast_photo", contentHash: "abc", originalName: "board.png", mediaType: "image/png", sizeBytes: 100, downloadUrl: "", createdAt: "" },
});

const renderPage = (overrides: Partial<ItemPageProps> = {}) => {
  const props: ItemPageProps = {
    item: { type: "source", id: "src_1" },
    bases,
    backLabel: "Inbox",
    position: { index: 0, total: 3 },
    onBack: vi.fn(),
    onPrevious: null,
    onNext: vi.fn(),
    onResolved: vi.fn(),
    onOpenBase: vi.fn(),
    onOpenNotebook: vi.fn(),
    onCreateBase: vi.fn(),
    onNotify: vi.fn(),
    onTitle: vi.fn(),
    ...overrides,
  };
  return { ...render(<ItemPage {...props} />), props };
};

beforeEach(() => {
  Object.values(api).forEach((mock) => mock.mockReset());
  api.workspaceBootstrap.mockResolvedValue({ workspaceId: "wsp_main" });
  api.sourceDigest.mockResolvedValue({ state: "off", offReason: "setting" });
  api.sourceDocument.mockResolvedValue(null);
  api.sourceStructure.mockResolvedValue(structure([]));
  api.sourcePaper.mockRejectedValue(new Error("This source has not been read yet"));
  api.fileSource.mockResolvedValue({});
  api.updateSourceAssertionStatuses.mockResolvedValue([]);
});

describe("ItemPage navigation", () => {
  it("goes back with Esc and steps through the queue with J / K", async () => {
    api.source.mockResolvedValue(source());
    const onPrevious = vi.fn();
    const { props } = renderPage({ onPrevious });
    await screen.findByRole("heading", { name: "Captured item", level: 1 });
    expect(screen.getByText("1 of 3")).toBeInTheDocument();
    fireEvent.keyDown(window, { key: "j" });
    expect(props.onNext).toHaveBeenCalledOnce();
    fireEvent.keyDown(window, { key: "k" });
    expect(onPrevious).toHaveBeenCalledOnce();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(props.onBack).toHaveBeenCalledOnce();
    // The title is reported from an effect, which can land after the heading renders.
    await waitFor(() => expect(props.onTitle).toHaveBeenCalledWith("Captured item"));
  });

  it("explains a missing item and retries", async () => {
    api.source.mockRejectedValueOnce(new Error("Source src_1 was not found")).mockResolvedValueOnce(source());
    const user = userEvent.setup();
    renderPage();
    expect(await screen.findByText("Source src_1 was not found")).toBeVisible();
    await user.click(screen.getByRole("button", { name: /Retry/ }));
    expect(await screen.findByRole("heading", { name: "Captured item", level: 1 })).toBeVisible();
  });
});

describe("editing library notes", () => {
  const captured = source({
    canEditContent: true,
    contentHash: "original-hash",
    content: "# Captured item\n\n- [ ] Review draft",
    knowledgeBases: bases,
  });
  const openEditor = async (overrides: Partial<ItemPageProps> = {}) => {
    api.source.mockResolvedValue(captured);
    const view = renderPage(overrides);
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    return {
      ...view,
      title: screen.getByRole("textbox", { name: "Note title" }),
      text: screen.getByRole("textbox", { name: "Note text" }),
      save: screen.getByRole("button", { name: "Save" }),
    };
  };

  it("keeps an editable note with a file-like heading in the Markdown reader after Save", async () => {
    const content = "# Original file\n\nThree ordinary words.";
    api.updateSourceContent.mockResolvedValue({ ...captured, content, contentHash: "revised" });
    const { text, save } = await openEditor();
    fireEvent.change(text, { target: { value: content } });
    fireEvent.click(save);

    expect(await screen.findByRole("heading", { name: "Original file" })).toBeVisible();
    expect(screen.getByText("Three ordinary words.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Edit" })).toBeEnabled();
    expect(api.sourceDocument).not.toHaveBeenCalled();
    expect(api.sourceStructure).not.toHaveBeenCalled();
  });

  it("validates the title and body in Unicode code points, including shared revision details", async () => {
    const { title, text, save } = await openEditor();
    expect(screen.getByText(/revision.*search.*summary.*key results/i)).toBeVisible();
    fireEvent.change(title, { target: { value: "🧭".repeat(160) } });
    expect(save).toBeEnabled();
    fireEvent.change(title, { target: { value: "🧭".repeat(161) } });
    expect(save).toBeDisabled();
    fireEvent.change(title, { target: { value: captured.title } });
    fireEvent.change(text, { target: { value: "🧭a" } });
    expect(save).toBeDisabled();
    fireEvent.change(text, { target: { value: "🧭ab" } });
    expect(save).toBeEnabled();
  });

  it("allows a CodeMirror document to shrink to the code-point limit before accepting additions", async () => {
    const { default: CodeMirrorMarkdown } = await import("../components/markdown/CodeMirrorMarkdown");
    const { EditorView } = await import("@codemirror/view");
    const onChange = vi.fn();
    render(<CodeMirrorMarkdown value="🧭abcd" maxLength={3} ariaLabel="Draft" onChange={onChange} />);
    const view = EditorView.findFromDOM(screen.getByLabelText("Draft"))!;
    act(() => { view.dispatch({ changes: { from: 2, to: 3 } }); });
    expect(onChange).toHaveBeenLastCalledWith("🧭bcd");
    act(() => { view.dispatch({ changes: { from: 2, to: 3 } }); });
    expect(onChange).toHaveBeenLastCalledWith("🧭cd");
    act(() => { view.dispatch({ changes: { from: 2, insert: "e" } }); });
    expect(onChange).toHaveBeenCalledTimes(2);
  });

  it.each([
    source({ canEditContent: false }),
    source({ isDerived: true }),
    source({ kind: "link" }),
    source({ kind: "recording" }),
    source({ asset: { ...olderPhoto().asset!, mediaType: "application/pdf", originalName: "plan.pdf" } }),
  ])("keeps ineligible sources in the reader ($kind, derived $isDerived)", async (item) => {
    api.source.mockResolvedValue(item);
    renderPage();
    await screen.findByRole("heading", { name: item.title, level: 1 });
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
    // Flush passive effects so the window keydown shortcut is attached after DOM commit.
    await act(async () => {});
    fireEvent.keyDown(window, { key: "e" });
    expect(screen.queryByLabelText("Note title")).toBeNull();
  });

  it("edits the raw note, previews a draft, and keeps an unchanged capture out of the save queue", async () => {
    api.source.mockResolvedValue(captured);
    renderPage();
    const edit = await screen.findByRole("button", { name: "Edit" });
    expect(edit.title).toMatch(/E.*E/);
    expect(screen.getAllByRole("heading", { name: captured.title })).toHaveLength(1);
    expect(screen.queryByRole("checkbox")).toBeNull();
    // Flush passive effects so the window keydown shortcut is attached after DOM commit.
    await act(async () => {});
    fireEvent.keyDown(window, { key: "e" });
    const title = screen.getByLabelText("Note title");
    const text = screen.getByLabelText("Note text");
    const save = screen.getByRole("button", { name: "Save" });
    expect(title).toHaveValue(captured.title);
    expect(text).toHaveValue(captured.content);
    expect(text).toHaveAttribute("maxlength", "1000000");
    expect(screen.getByText(/all 2 libraries/)).toBeVisible();
    expect(save).toBeDisabled();
    fireEvent.change(title, { target: { value: "   " } });
    expect(save).toBeDisabled();
    fireEvent.change(title, { target: { value: captured.title } });
    fireEvent.change(text, { target: { value: "  hi " } });
    expect(save).toBeDisabled();
    fireEvent.change(text, { target: { value: "# Original\n\n**Revised**" } });
    expect(save).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    expect(screen.getByText("Revised", { selector: "strong" })).toBeVisible();
    fireEvent.keyDown(window, { key: "e", ctrlKey: true, metaKey: true });
    const body = screen.getByLabelText("Note text");
    expect(body).toHaveValue("# Original\n\n**Revised**");
    fireEvent.change(body, { target: { value: captured.content } });
    const confirm = vi.spyOn(window, "confirm");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(confirm).not.toHaveBeenCalled();
    expect(screen.getByRole("heading", { name: captured.title })).toBeVisible();
    expect(api.updateSourceContent).not.toHaveBeenCalled();
  });

  it("PATCHes the opened revision, refreshes the digest and library counts, and stays on the item", async () => {
    const actual = await vi.importActual<typeof import("../api")>("../api");
    api.updateSourceContent.mockImplementation(actual.knowledgeApi.updateSourceContent);
    const content = "# Captured item\n\nCheck all the results.";
    const updated = { ...captured, title: "Updated title", content, contentHash: "second-hash" };
    const patch = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json(updated));
    const dispatch = vi.spyOn(window, "dispatchEvent");
    const { props, title, text, save } = await openEditor();
    expect(api.source).toHaveBeenCalledWith(captured.id, "wsp_main");
    expect(api.sourceDigest).toHaveBeenCalledOnce();
    expect(api.sourceDigest).toHaveBeenCalledWith(captured.id, { workspaceId: "wsp_main" });
    fireEvent.change(title, { target: { value: "  Updated title  " } });
    fireEvent.change(text, { target: { value: content } });
    fireEvent.click(save);

    expect(await screen.findByRole("heading", { name: updated.title, level: 1 })).toBeVisible();
    expect(patch).toHaveBeenCalledOnce();
    const [url, init] = patch.mock.calls[0]!;
    expect(url).toBe("/api/sources/src_1/content");
    expect(init?.method).toBe("PATCH");
    expect(new Headers(init?.headers).get("X-Gunther-Workspace-Id")).toBe("wsp_main");
    expect(JSON.parse(String(init?.body))).toEqual({
      title: updated.title, content, expectedTitle: captured.title, expectedContentHash: captured.contentHash,
    });
    expect(screen.getByText("Check all the results.")).toBeVisible();
    expect(screen.getAllByText("6 words").length).toBeGreaterThan(0);
    await waitFor(() => expect(props.onTitle).toHaveBeenLastCalledWith(updated.title));
    expect(props.onNotify).toHaveBeenCalledWith("Note updated.");
    expect(props.onResolved).not.toHaveBeenCalled();
    expect(props.onBack).not.toHaveBeenCalled();
    await waitFor(() => expect(api.sourceDigest).toHaveBeenCalledTimes(2));
    for (const type of ["gunther:sources-updated", "gunther:inbox-updated"]) {
      expect(dispatch).toHaveBeenCalledWith(expect.objectContaining({ type }));
    }
    for (const base of bases) {
      expect(dispatch).toHaveBeenCalledWith(expect.objectContaining({
        type: KEY_RESULTS_CHANGED_EVENT, detail: { baseId: base.id, countsChanged: true },
      }));
    }
  });

  it("ignores an analysis response started before editing, even if it arrives after the save", async () => {
    vi.useFakeTimers();
    try {
      let finishPoll!: (item: SourceDetail) => void;
      const poll = new Promise<SourceDetail>((resolve) => { finishPoll = resolve; });
      api.source.mockResolvedValueOnce({
        ...captured, analysis: { jobId: "job_1", state: "running", error: null },
      }).mockReturnValueOnce(poll);
      const updated = { ...captured, title: "Latest title" };
      api.updateSourceContent.mockResolvedValue(updated);
      renderPage();
      await act(async () => { await Promise.resolve(); });
      act(() => { vi.advanceTimersByTime(2_500); });
      expect(api.source).toHaveBeenCalledTimes(2);
      fireEvent.click(screen.getByRole("button", { name: "Edit" }));
      fireEvent.change(screen.getByLabelText("Note title"), { target: { value: updated.title } });
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Save" })); });
      await act(async () => { finishPoll(captured); });
      expect(screen.getByRole("heading", { name: updated.title, level: 1 })).toBeVisible();
      expect(api.updateSourceContent).toHaveBeenCalledWith(captured.id, expect.objectContaining({
        expectedTitle: captured.title, expectedContentHash: captured.contentHash, content: captured.content,
      }), { workspaceId: "wsp_main" });
    } finally {
      vi.useRealTimers();
    }
  });

  it("retains both fields through a conflict and a failed reload until the latest version arrives", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    api.updateSourceContent.mockRejectedValue(new ApiRequestError("The note changed elsewhere.", 409));
    const { title, text, save } = await openEditor();
    fireEvent.change(title, { target: { value: "Local title" } });
    fireEvent.change(text, { target: { value: "Local draft" } });
    fireEvent.click(save);

    expect(await screen.findByRole("alert")).toHaveTextContent("The note changed elsewhere.");
    const reload = screen.getByRole("button", { name: "Reload latest" });
    fireEvent.click(reload);
    expect(api.source).toHaveBeenCalledOnce();
    confirm.mockReturnValue(true);
    api.source.mockRejectedValueOnce(new Error("Could not connect."));
    fireEvent.click(reload);
    await screen.findByText("Could not connect.");
    expect(title).toHaveValue("Local title");
    expect(text).toHaveValue("Local draft");
    api.source.mockResolvedValueOnce(source({ title: "Other title", content: "Other edits" }));
    fireEvent.click(reload);
    expect(await screen.findByRole("heading", { name: "Other title" })).toBeVisible();
    expect(api.source).toHaveBeenLastCalledWith(captured.id, "wsp_main");
    expect(api.updateSourceContent).toHaveBeenCalledOnce();
  });

  it("keeps a dirty editor open across page shortcuts, Escape and declined toolbar actions", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const { props, title, text } = await openEditor({ onPrevious: vi.fn(), onTrashed: vi.fn() });
    fireEvent.change(title, { target: { value: "Draft" } });
    for (const key of ["j", "k"]) fireEvent.keyDown(window, { key });
    for (const key of ["[", "Backspace"]) fireEvent.keyDown(window, { key, ctrlKey: true, metaKey: true });
    expect(confirm).not.toHaveBeenCalled();
    const unload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(true);
    fireEvent.keyDown(title, { key: "Escape" });
    fireEvent.keyDown(text, { key: "Escape" });
    for (const name of ["Inbox", "Previous item", "Next item", "Move to Trash", "Cancel"]) {
      fireEvent.click(screen.getByRole("button", { name }));
    }
    expect(confirm).toHaveBeenCalledTimes(7);
    expect(props.onBack).not.toHaveBeenCalled();
    expect(props.onPrevious).not.toHaveBeenCalled();
    expect(props.onNext).not.toHaveBeenCalled();
    expect(api.trashSource).not.toHaveBeenCalled();
    expect(title).toHaveValue("Draft");
    confirm.mockReturnValue(true);
    fireEvent.keyDown(title, { key: "Escape" });
    expect(screen.getByRole("button", { name: "Edit" })).toBeVisible();
    expect(props.onBack).not.toHaveBeenCalled();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(props.onBack).toHaveBeenCalledOnce();
  });

  it("uses the Save shortcut once, locks navigation in flight and keeps the draft on failure", async () => {
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    let rejectSave!: (error: Error) => void;
    api.updateSourceContent.mockReturnValue(new Promise((_, reject) => { rejectSave = reject; }));
    api.source.mockResolvedValue(source({ contentHash: "old" }));
    const onEditStateChange = vi.fn();
    const { props } = renderPage({ onTrashed: vi.fn(), onEditStateChange });
    await screen.findByRole("button", { name: "Edit" });
    await act(async () => {});
    fireEvent.keyDown(window, { key: "e", ctrlKey: true, metaKey: true });
    const text = screen.getByLabelText("Note text");
    fireEvent.change(text, { target: { value: "Work in progress." } });
    expect(onEditStateChange).toHaveBeenLastCalledWith({ dirty: true, saving: false });
    expect(fireEvent.keyDown(text, { key: "s", ctrlKey: true, metaKey: true })).toBe(false);
    expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();
    expect(onEditStateChange).toHaveBeenLastCalledWith({ dirty: true, saving: true });
    expect(text).toBeDisabled();
    expect(screen.getByLabelText("Note title")).toBeDisabled();
    fireEvent.keyDown(window, { key: "s", ctrlKey: true, metaKey: true });
    fireEvent.keyDown(window, { key: "Escape" });
    fireEvent.click(screen.getByRole("button", { name: "Inbox" }));
    fireEvent.click(screen.getByRole("button", { name: "Move to Trash" }));
    expect(api.updateSourceContent).toHaveBeenCalledOnce();
    expect(props.onBack).not.toHaveBeenCalled();
    expect(api.trashSource).not.toHaveBeenCalled();
    expect(confirm).not.toHaveBeenCalled();
    rejectSave(new Error("Connection lost."));
    expect(await screen.findByRole("alert")).toHaveTextContent("Connection lost.");
    expect(text).toHaveValue("Work in progress.");
    expect(onEditStateChange).toHaveBeenLastCalledWith({ dirty: true, saving: false });
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onEditStateChange).toHaveBeenLastCalledWith({ dirty: false, saving: false });
  });
});

describe("source pages", () => {
  it("keeps the captured text readable when analysis fails and retries the same source", async () => {
    api.source.mockResolvedValue(source({ analysis: { jobId: "job_1", state: "failed", error: "Analysis could not extract claims." } }));
    api.retrySourceAnalysis.mockResolvedValue({ jobId: "job_1", state: "queued", error: null });
    const user = userEvent.setup();
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("Analysis could not extract claims.");
    expect(screen.getByText("text", { selector: "strong" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(api.retrySourceAnalysis).toHaveBeenCalledWith("src_1", { workspaceId: "wsp_main" });
    expect(await screen.findByText("Waiting for Analysis…")).toBeVisible();
  });

  it("files an unfiled source into the chosen library and moves on", async () => {
    api.source.mockResolvedValue(source());
    const user = userEvent.setup();
    const { props } = renderPage();
    await screen.findByRole("heading", { name: "Choose a home" });
    await user.click(screen.getByRole("button", { name: /File to library: Biology/ }));
    await user.click(screen.getByRole("option", { name: /Computing/ }));
    await user.click(screen.getByRole("button", { name: /File to library$/ }));
    await waitFor(() => expect(api.fileSource).toHaveBeenCalledWith("src_1", "computing", { workspaceId: "wsp_main" }));
    expect(props.onResolved).toHaveBeenCalledWith("Filed “Captured item” into Computing.");
  });

  it("files with ⌘↵ / Ctrl+↵", async () => {
    api.source.mockResolvedValue(source());
    const { props } = renderPage();
    await screen.findByRole("heading", { name: "Choose a home" });
    // ⌘↵ works once filing is possible, which is when the button is: wait for it, not the heading.
    await waitFor(() => expect(screen.getByRole("button", { name: /File to library$/ })).toBeEnabled());
    fireEvent.keyDown(window, { key: "Enter", ctrlKey: true, metaKey: true });
    await waitFor(() => expect(api.fileSource).toHaveBeenCalledWith("src_1", "biology", { workspaceId: "wsp_main" }));
    expect(props.onResolved).toHaveBeenCalled();
  });

  it("reviews claims together or one at a time", async () => {
    const claim = (id: string, status: Assertion["status"]): Assertion => ({
      id,
      predicate: "marks",
      confidence: 0.8,
      status,
      qualifiers: {},
      subject: { id: "e1", label: "CD3E", type: "gene" },
      object: { id: "e2", label: "T cells", type: "cell" },
      source: { id: "src_1", title: "Captured item", kind: "paper" },
      evidence: [{ id: "ev", stance: "supports", quote: "CD3E marks T cells.", locator: "Page 1" }],
      createdAt: "2026-09-20T10:00:00.000Z",
    });
    api.source.mockResolvedValue(source({ knowledgeBases: [{ id: "biology", title: "Biology" }], assertions: [claim("a1", "provisional"), claim("a2", "verified")] }));
    api.updateAssertionStatus.mockResolvedValue({});
    const user = userEvent.setup();
    const { props } = renderPage();
    expect(await screen.findByRole("heading", { name: "Review what Gunther found" })).toBeVisible();
    expect(screen.getByText("1 claim to review")).toBeVisible();
    await user.click(screen.getByRole("button", { name: /^Accept: CD3E marks T cells/ }));
    await waitFor(() => expect(api.updateAssertionStatus).toHaveBeenCalledWith("a1", { status: "verified", reason: "Reviewed on the source page" }, { workspaceId: "wsp_main" }));
    await user.click(screen.getByRole("button", { name: /Accept all/ }));
    await waitFor(() => expect(api.updateSourceAssertionStatuses).toHaveBeenCalledWith("src_1", { status: "verified", reason: "Accepted from the source page" }, { workspaceId: "wsp_main" }));
    expect(props.onResolved).toHaveBeenCalledWith("Accepted 1 claim as trusted knowledge.");
  });

  it("presents a recording with its player, moments, summary and timed transcript", async () => {
    api.source.mockResolvedValue(source({
      kind: "recording",
      title: "Cell biology lecture",
      recordingId: "rec_0123456789abcdef01234567",
      recordingDurationSeconds: 2530,
      content: "# Cell biology lecture\n\nDuration: 00:42:10 · Captured: today · Local recording: rec_0123456789abcdef01234567\n\n## Marked moments\n\n- 00:03:05 · Definition\n\n## Summary\n\nMarkers identify **cell types**.\n\n## Key points\n\n- Context matters\n\n## Full transcript\n\n[00:00:01] Welcome back.\n[00:00:09] Today: markers.",
    }));
    const user = userEvent.setup();
    const play = vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue();
    const { container } = renderPage();
    expect(await screen.findByRole("button", { name: "Play" })).toBeVisible();
    const audio = container.querySelector("audio")!;
    expect(audio).toHaveAttribute("src", "/api/recordings/rec_0123456789abcdef01234567");
    const download = screen.getByRole("link", { name: "Download the original audio" });
    expect(download).toHaveAttribute("href", audio.getAttribute("src"));
    expect(download).toHaveAttribute("download", "Cell biology lecture.webm");
    await user.click(screen.getByRole("button", { name: "Jump to 3:05: Definition" }));
    expect(audio.currentTime).toBe(185);
    expect(play).toHaveBeenCalledOnce();
    const player = screen.getByRole("group", { name: "Audio player" });
    player.focus();
    fireEvent.keyDown(player, { key: "ArrowLeft" });
    expect(audio.currentTime).toBe(180);
    await user.click(screen.getByRole("button", { name: /3:05\s*Definition/ }));
    expect(audio.currentTime).toBe(185);
    player.focus();
    fireEvent.keyDown(player, { key: " " });
    expect(play).toHaveBeenCalledTimes(3);
    await user.click(screen.getByRole("button", { name: "Playback speed 1×" }));
    expect(audio.playbackRate).toBe(1.25);
    expect(screen.getByText("cell types").tagName).toBe("STRONG");
    expect(screen.getByText("Context matters")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Transcript" }));
    await user.click(screen.getByRole("button", { name: "Play from 0:09" }));
    expect(audio.currentTime).toBe(9);
    expect(play).toHaveBeenCalledTimes(4);
    await user.type(screen.getByRole("textbox", { name: "Find in transcript" }), "markers");
    expect(screen.getByText("1 passage")).toBeVisible();
    expect(screen.queryByText("Welcome back.")).not.toBeInTheDocument();
  });

  it("plays the audio resolved by the source API and keeps a trailing reference as transcript text", async () => {
    const recordingId = "rec_0123456789abcdef01234567";
    const trailing = "Local recording: rec_fedcba9876543210fedcba98";
    api.source.mockResolvedValue(source({
      kind: "recording",
      recordingId,
      recordingReferenceAtEnd: false,
      recordingDurationSeconds: 42,
      content: `# Lecture\n\nLocal recording: ${recordingId}\n\nPreamble.\n\n## Transcript\n\n[00:00] Words.\n\n${trailing}`,
    }));
    const { container } = renderPage();
    expect(await screen.findByText(trailing)).toBeVisible();
    expect(container.querySelector("audio")).toHaveAttribute("src", `/api/recordings/${recordingId}`);
    expect(screen.getByRole("slider", { name: "Position" })).toHaveAttribute("max", "42");
  });

  it("disables transcript playback with a reason when the original recording is missing", async () => {
    api.source.mockResolvedValue(source({
      kind: "recording",
      recordingId: null,
      content: "# Lecture\n\n## Transcript\n\n[00:09] The saved transcript is still readable.",
    }));
    renderPage();
    const timestamp = await screen.findByRole("button", { name: "Play from 0:09" });
    expect(timestamp).toBeDisabled();
    expect(timestamp).toHaveAccessibleDescription(/The audio for this recording isn’t attached/);
    expect(screen.getByText("The saved transcript is still readable.")).toBeVisible();
  });

  it("lets a recording item retry Play after a browser refusal", async () => {
    api.source.mockResolvedValue(source({ kind: "recording", recordingId: "rec_0123456789abcdef01234567" }));
    const play = vi.spyOn(HTMLMediaElement.prototype, "play")
      .mockRejectedValueOnce(new DOMException("Playback requires permission.", "NotAllowedError"))
      .mockResolvedValue();
    const { container } = renderPage();
    const control = await screen.findByRole("button", { name: "Play" });
    const audio = container.querySelector("audio");
    fireEvent.click(control);
    expect(await screen.findByRole("alert")).toHaveTextContent("Playback requires permission.");
    expect(control).toBeEnabled();
    fireEvent.click(control);
    expect(play).toHaveBeenCalledTimes(2);
    expect(container.querySelector("audio")).toBe(audio);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each([false, true])("refreshes measured recording duration (legacy %s)", async (legacy) => {
    vi.useFakeTimers();
    try {
      const recording = source({
        kind: "recording", recordingId: "rec_0123456789abcdef01234567", recordingReferenceAtEnd: legacy,
        recordingDurationSeconds: 60, recordingDurationPending: true,
        content: legacy
          ? `[00:00] Words.\n\n${"More words. ".repeat(210).trimEnd()}\n\nLocal recording: rec_0123456789abcdef01234567`
          : "# Lecture\n\nDuration: 01:00 · Captured: today · Local recording: rec_0123456789abcdef01234567\n\n## Transcript\n\n[00:00] Words.",
      });
      api.source.mockResolvedValueOnce(recording).mockResolvedValue({
        ...recording, recordingDurationSeconds: 120, recordingDurationPending: false,
      });
      const { container } = renderPage();
      await act(async () => { await Promise.resolve(); });
      expect(container.querySelector("audio")).toHaveAttribute("src", "/api/recordings/rec_0123456789abcdef01234567");
      expect(screen.getByText("Words.")).toBeVisible();
      expect(screen.getByRole("slider", { name: "Position" })).toHaveAttribute("max", "60");
      await act(async () => { vi.advanceTimersByTime(2500); });
      expect(screen.getByRole("slider", { name: "Position" })).toHaveAttribute("max", "120");
      await act(async () => { vi.advanceTimersByTime(5000); });
      expect(api.source).toHaveBeenCalledTimes(2);
    } finally { vi.useRealTimers(); }
  });

  it("presents a web snapshot as a site card, your context and the captured text", async () => {
    api.source.mockResolvedValue(source({
      kind: "link",
      title: "Marker genes explained",
      content: "# Web snapshot\n\nOriginal URL: https://example.com/markers\nFinal URL: https://www.example.com/markers\nCaptured at: 2026-09-20T10:00:00.000Z\nHTTP status: 200\nContent type: text/html\nSHA-256: abcdef0123456789abcdef0123456789\nSnapshot ID: snap_1\n\n## Your context\n\nFor the exam\n\n## Captured content\n\nFirst paragraph.\nSecond paragraph.",
    }));
    renderPage();
    expect(await screen.findByText("example.com", { selector: ".gx-site-body strong" })).toBeVisible();
    expect(screen.getByRole("link", { name: /Open page/ })).toHaveAttribute("href", "https://www.example.com/markers");
    expect(screen.getByText("For the exam")).toBeVisible();
    expect(screen.getByText("First paragraph.").tagName).toBe("P");
    expect(screen.getByText("Second paragraph.").tagName).toBe("P");
    expect(screen.getByRole("button", { name: "Copy fingerprint" })).toBeInTheDocument();
  });

  it("rebuilds a document from its indexed blocks with pages, headings and tables", async () => {
    api.source.mockResolvedValue(source({
      kind: "file",
      title: "Report",
      content: "# Original file\n\nFile: report.pdf\nMedia type: application/pdf\nSize: 2516582 bytes\nSHA-256: abc",
      asset: { id: "ast_1", contentHash: "abc", originalName: "report.pdf", mediaType: "application/pdf", sizeBytes: 2516582, downloadUrl: "", createdAt: "" },
    }));
    const block = (id: string, kind: string, content: string, page: number, charStart: number, headings: string[] = []) => ({ id, parentId: null, kind, content, locator: `Page ${page}`, headings, anchor: { page, charStart, charEnd: charStart + content.length } });
    api.sourceStructure.mockResolvedValue(structure([
      block("b1", "heading", "Methods", 1, 0, ["Methods"]),
      block("b2", "paragraph", "First sentence.", 1, 10, ["Methods"]),
      block("b3", "paragraph", "Second sentence.", 1, 26, ["Methods"]),
      block("b4", "table", "| gene | count |", 2, 100),
      block("b5", "table", "| CD3E | 12 |", 2, 117),
    ]));
    renderPage();
    expect(await screen.findByText("report.pdf", { selector: ".gx-file-body strong" })).toBeVisible();
    expect(await screen.findByText("PDF · 2.4 MB · 2 pages")).toBeVisible();
    expect(await screen.findByRole("heading", { name: "Methods" })).toBeVisible();
    expect(screen.getByText("First sentence. Second sentence.")).toBeVisible();
    expect(screen.getByRole("separator", { name: "Page 2" })).toBeInTheDocument();
    const table = screen.getByRole("region", { name: "Table" });
    expect(within(table).getByRole("columnheader", { name: "gene" })).toBeVisible();
    expect(within(table).getByText("CD3E")).toBeVisible();
  });

  it.each([null, "tesseract"])("shows saved text and the current OCR warning with provider %s", async (ocrProvider) => {
    api.source.mockResolvedValue(olderPhoto());
    const warning = "The OCR engine could not recognise any lines.";
    api.sourceDocument.mockResolvedValue({
      ...structure([], "partial"),
      elements: [],
      references: [],
      manifest: { ocrStatus: "degraded", ocrProvider, warning },
    });
    renderPage();
    const status = ocrProvider ? `degraded · ${ocrProvider}` : "degraded";
    expect(await screen.findByText(warning, { selector: ".gx-ocr p" })).toBeVisible();
    expect(screen.getByText(`Text recognition · ${status}`, { selector: ".gx-ocr p" })).toBeVisible();
    expect(screen.getByText(status, { selector: ".gx-details span" })).toBeVisible();
    expect(screen.getByText(warning, { selector: ".gx-details span" })).toBeVisible();
    expect(screen.getByText("Text from the saved photo.", { selector: ".gx-ocr p" })).toBeVisible();
    expect(screen.queryByText(/gunther:(?:page|ocr-region)/)).toBeNull();
    expect(screen.queryByText(/vision|Some lines were not recognised/)).toBeNull();
    expect(api.sourceStructure).not.toHaveBeenCalled();
  });

  it("shows the saved OCR provenance and text when an older photo has no manifest", async () => {
    api.source.mockResolvedValue(olderPhoto());
    api.sourceDocument.mockResolvedValue({ ...structure([]), elements: [], references: [], manifest: {} });
    renderPage();
    expect(await screen.findByText("Text recognition · complete · vision")).toBeVisible();
    expect(screen.getByText("complete · vision", { selector: ".gx-details span" })).toBeVisible();
    expect(screen.getByText("Some lines were not recognised.", { selector: ".gx-ocr p" })).toBeVisible();
    expect(screen.getByText("Text from the saved photo.")).toBeVisible();
  });

  it("shows the current OCR text when the reading has readable lines", async () => {
    api.source.mockResolvedValue(olderPhoto());
    api.sourceDocument.mockResolvedValue({
      ...structure([]),
      references: [],
      manifest: { ocrStatus: "completed", ocrProvider: "tesseract", warning: null },
      elements: [{
        id: "line", parentId: null, kind: "paragraph", content: "Newly recognised text.",
        locator: "Page 1", headings: [], anchor: {}, mentions: [],
      }],
    });
    renderPage();
    expect(await screen.findByText("Newly recognised text.")).toBeVisible();
    expect(screen.queryByText("Text from the saved photo.")).toBeNull();
  });

  it("shows pasted rows as a data grid", async () => {
    api.source.mockResolvedValue(source({ kind: "table", title: "Counts", content: "gene\tcount\nCD3E\t1,204\nMS4A1\t88" }));
    renderPage();
    expect(await screen.findByRole("columnheader", { name: "count" })).toHaveClass("is-number");
    expect(screen.getByText("1,204")).toBeVisible();
    expect(screen.getByText(/Tab-separated/)).toBeVisible();
  });
});

describe("moving to Trash", () => {
  it("moves the open source to Trash from the toolbar, and with ⌘⌫ outside a field", async () => {
    api.source.mockResolvedValue(source());
    api.trashSource.mockResolvedValue(makeTrashItem({ id: "src_1", title: "Captured item" }));
    const onTrashed = vi.fn();
    renderPage({ onTrashed });
    await screen.findByRole("heading", { name: "Captured item", level: 1 });

    await userEvent.click(screen.getByRole("button", { name: "Move to Trash" }));
    expect(api.trashSource).toHaveBeenCalledWith("src_1", { workspaceId: "wsp_main" });
    await waitFor(() => expect(onTrashed).toHaveBeenCalledWith(expect.objectContaining({ id: "src_1" }), "wsp_main"));

    const field = document.body.appendChild(document.createElement("input"));
    field.focus();
    fireEvent.keyDown(field, { key: "Backspace", ctrlKey: true, metaKey: true });
    expect(api.trashSource).toHaveBeenCalledTimes(1);
    field.remove();

    fireEvent.keyDown(window, { key: "Backspace", ctrlKey: true, metaKey: true });
    await waitFor(() => expect(api.trashSource).toHaveBeenCalledTimes(2));
  });

  it("moves a note to Trash as a note", async () => {
    api.notes.mockResolvedValue([note()]);
    api.trashNote.mockResolvedValue(makeTrashItem({ kind: "note", id: "note_1", title: "Reading plan" }));
    const onTrashed = vi.fn();
    renderPage({ item: { type: "note", id: "note_1" }, onTrashed });
    await userEvent.click(await screen.findByRole("button", { name: "Move to Trash" }));
    expect(api.trashNote).toHaveBeenCalledWith("note_1", { workspaceId: "wsp_main" });
    await waitFor(() => expect(onTrashed).toHaveBeenCalledOnce());
  });

  it("says why a live recording cannot go, and stays", async () => {
    api.source.mockResolvedValue(source());
    api.trashSource.mockRejectedValue(new Error("Stop the recording before moving it to Trash."));
    const { props } = renderPage({ onTrashed: vi.fn() });
    await userEvent.click(await screen.findByRole("button", { name: "Move to Trash" }));
    await waitFor(() => expect(props.onNotify).toHaveBeenCalledWith("Stop the recording before moving it to Trash."));
    expect(props.onTrashed).not.toHaveBeenCalled();
  });

  it("opens a source that is in Trash with Restore instead of filing", async () => {
    api.source.mockResolvedValueOnce(source({ trashedAt: "2026-09-27T10:00:00.000Z" })).mockResolvedValue(source());
    api.restoreFromTrash.mockResolvedValue(makeTrashItem({ id: "src_1" }));
    const { props } = renderPage({ onTrashed: vi.fn() });
    expect(await screen.findByText("This source is in Trash")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Move to Trash" })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Restore" }));
    expect(api.restoreFromTrash).toHaveBeenCalledWith("source", "src_1", { workspaceId: "wsp_main" });
    expect(api.source).toHaveBeenLastCalledWith("src_1", "wsp_main");
    expect(api.workspaceBootstrap).toHaveBeenCalledOnce();
    await waitFor(() => expect(screen.queryByText("This source is in Trash")).not.toBeInTheDocument());
    expect(props.onNotify).toHaveBeenCalledWith("Restored from Trash.");
  });
});

describe("note pages", () => {
  it("directs the user from a filed snapshot to the editable library copy", async () => {
    api.notes.mockResolvedValue([note({ status: "filed", knowledgeBaseId: "biology" })]);
    renderPage({ item: { type: "note", id: "note_1" } });
    expect(await screen.findByText(/Edit the filed note in its library/)).toBeVisible();
    // Flush passive effects so the window keydown shortcut is attached after DOM commit.
    await act(async () => {});
    fireEvent.keyDown(window, { key: "e" });
    expect(screen.queryByLabelText("Note title")).toBeNull();
  });

  it("reads as Markdown, ticks tasks in place and autosaves", async () => {
    api.notes.mockResolvedValue([note()]);
    api.updateNote.mockImplementation(async (_id: string, patch: Partial<NotebookNote>) => note({ ...patch }));
    renderPage({ item: { type: "note", id: "note_1" } });
    expect(await screen.findByRole("heading", { name: "This week" })).toBeVisible();
    const tasks = screen.getAllByRole("checkbox");
    expect(tasks.map((task) => task.getAttribute("aria-checked"))).toEqual(["false", "true"]);
    vi.useFakeTimers();
    try {
      fireEvent.click(tasks[0]!);
      await act(async () => { vi.advanceTimersByTime(700); });
    } finally {
      vi.useRealTimers();
    }
    await waitFor(() => expect(api.updateNote).toHaveBeenCalledWith("note_1", { title: "Reading plan", content: "## This week\n\n- [x] Read chapter 2\n- [x] Buy the book" }));
  });

  it("switches to writing with E and files the note after saving", async () => {
    api.notes.mockResolvedValue([note()]);
    api.fileNote.mockResolvedValue({ note: note({ status: "filed", knowledgeBaseId: "biology" }), importResult: {} });
    const user = userEvent.setup();
    const { props } = renderPage({ item: { type: "note", id: "note_1" } });
    await screen.findByRole("heading", { name: "This week" });
    // E works once the note can be edited, which is when its Read / Write switch shows.
    await screen.findByRole("button", { name: /Write/ });
    // Flush passive effects so the window keydown shortcut is attached after DOM commit.
    await act(async () => {});
    fireEvent.keyDown(window, { key: "e" });
    expect(await screen.findByRole("textbox", { name: "Note title" })).toHaveValue("Reading plan");
    await user.click(screen.getByRole("button", { name: /Read/ }));
    await user.click(screen.getByRole("button", { name: /File to library$/ }));
    await waitFor(() => expect(api.fileNote).toHaveBeenCalledWith("note_1", "biology"));
    expect(props.onResolved).toHaveBeenCalledWith("Filed “Reading plan” into Biology.");
  });
});
