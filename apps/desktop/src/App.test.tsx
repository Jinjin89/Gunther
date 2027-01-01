import type { Artifact, ArtifactSummary, KeyResult } from "@gunther/contracts";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "./App";
import { activityItem } from "./activity/fixtures";
import { knowledgeApi } from "./api";
import { feedsApi } from "./feedsApi";
import { openSettings } from "./components/SettingsLayout";
import { appendStoredCapture, loadStoredCaptures } from "./localCaptureQueue";
import * as storage from "./persistentStorage";
import { makeBase, makeTrashItem } from "./test/fixtures";

HTMLElement.prototype.scrollTo ??= () => undefined;

const savedLibrary = makeBase({
  id: "single-cell-annotation",
  title: "Field recordings",
  description: "Recordings from the research trip.",
  sourceCount: 0,
});
const savedSession = {
  id: "field-session", knowledgeBaseId: savedLibrary.id, title: "Field trip discussion", summary: "",
  focusChapterId: null, selectedSourceIds: [], pinned: false, archived: false,
  parentSessionId: null, branchedFromMessageId: null, messageCount: 0, messages: [],
  createdAt: savedLibrary.createdAt, updatedAt: savedLibrary.updatedAt,
};

beforeEach(() => {
  window.localStorage.clear();
  vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path.endsWith("/workspace/bootstrap")
    ? Response.json({ workspaceId: "wsp" }) : Response.json([])));
  vi.spyOn(knowledgeApi, "activity").mockResolvedValue({ version: 1, items: [] });
  vi.spyOn(knowledgeApi, "knowledgeBases").mockResolvedValue([savedLibrary]);
  vi.spyOn(knowledgeApi, "modelMenu").mockResolvedValue({ models: [], default: null, efforts: [] });
  vi.spyOn(knowledgeApi, "sessions").mockResolvedValue([savedSession]);
  vi.spyOn(knowledgeApi, "session").mockResolvedValue(savedSession);
  vi.spyOn(knowledgeApi, "followAnswer").mockResolvedValue(null);
  vi.spyOn(knowledgeApi, "topics").mockResolvedValue([]);
  vi.spyOn(knowledgeApi, "contents").mockResolvedValue({
    sections: [{ id: "trip", parentId: null, title: "Autumn field trip", description: "", position: 0, version: 1, passageCount: 0 }],
    placements: [], sources: [],
  });
});

afterEach(() => vi.unstubAllGlobals());

function mockDeviceSettings() {
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path.endsWith("/workspace/bootstrap")) return Response.json({ workspaceId: "wsp" });
    if (path.endsWith("/settings/models") || path.endsWith("/settings/speech") || path.endsWith("/settings/tts")) {
      return Response.json({ roles: [] });
    }
    return Response.json([]);
  }));
  vi.spyOn(knowledgeApi, "pairedDevices").mockResolvedValue([]);
  vi.spyOn(knowledgeApi, "mobileRelaySettings").mockResolvedValue({
    enabled: false, url: null, publicUrl: null, tokenSet: false,
  });
}

async function editRelayDraft(user: ReturnType<typeof userEvent.setup>) {
  act(() => openSettings("devices"));
  await user.click(await screen.findByText("Remote relay"));
  const url = screen.getByLabelText("Relay URL");
  await waitFor(() => expect(url).toBeEnabled());
  await user.type(url, "https://relay.example");
}

function expectRelayDraft() {
  expect(screen.getByRole("button", { name: "Devices" })).toHaveAttribute("aria-current", "page");
  expect(screen.getByLabelText("Relay URL")).toHaveValue("https://relay.example");
}

it("preserves a Settings draft on declined navigation and confirms a Settings link once", async () => {
  const user = userEvent.setup();
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  mockDeviceSettings();
  render(<App />);
  await editRelayDraft(user);
  const libraries = screen.getByRole("button", { name: "Libraries" });
  const openLibrary = await screen.findByRole("button", { name: savedLibrary.title });
  for (const leave of [
    () => user.click(screen.getByRole("button", { name: "Home" })),
    () => user.click(libraries),
    () => user.click(openLibrary),
    () => user.click(screen.getByRole("button", { name: /^Search .+K$/i })),
    () => user.keyboard("{Control>}2{/Control}"),
    () => user.keyboard("{Control>}n{/Control}"),
  ]) {
    confirm.mockClear();
    await leave();
    expect(confirm).toHaveBeenCalledOnce();
    expectRelayDraft();
  }

  confirm.mockClear().mockReturnValue(true);
  act(() => openSettings("library"));
  expect(confirm).toHaveBeenCalledOnce();
  expect(screen.getByRole("button", { name: "Library & storage" })).toHaveAttribute("aria-current", "page");
  await user.click(libraries);
  expect(screen.getByRole("heading", { name: "Libraries" })).toBeVisible();
});

const newNote = {
  id: "new-note", title: "", content: "", pinned: false, status: "inbox",
  knowledgeBaseId: null, promotedSourceId: null, createdAt: savedLibrary.createdAt, updatedAt: savedLibrary.updatedAt,
} as const;

function mockHomeNotes(...titles: [string, ...string[]]) {
  const notes = titles.map((title, index) => ({ ...newNote, id: `note-${index}`, title }));
  vi.spyOn(knowledgeApi, "homeSummary").mockResolvedValue({
    workspaceId: "wsp", asOf: newNote.createdAt, chats: [], outputs: [], keyResults: [], issues: [],
    captures: notes.map((note) => ({
      kind: "capture", id: note.id, title: note.title, detail: "Note", libraries: [], at: note.createdAt,
      sourceKind: "note", preview: "", previewKind: "excerpt", target: { kind: "item", itemType: "note", id: note.id },
    })),
    feedsSubscribed: 0, feedsUnread: 0, inbox: { unfiled: notes.length, needsReview: 0, total: notes.length, latestTitle: titles[0] },
  });
  vi.spyOn(knowledgeApi, "notes").mockResolvedValue(notes);
  return notes;
}

async function beginArchive(user: ReturnType<typeof userEvent.setup>) {
  const notes = mockHomeNotes("Travel log", "Field log", "Equipment log");
  const completions: (() => void)[] = [];
  const archive = vi.spyOn(knowledgeApi, "updateNote").mockImplementation((id) => new Promise((resolve) => {
    const note = notes.find((candidate) => candidate.id === id)!;
    completions.push(() => resolve({ ...note, status: "archived" }));
  }));
  render(<App />);
  await user.click(await screen.findByRole("button", { name: /Travel log/ }));
  await user.click(await screen.findByRole("button", { name: "Archive note" }));
  expect(archive).toHaveBeenCalledExactlyOnceWith(notes[0]!.id, { status: "archived" });
  return (request = 0) => completions[request]!();
}

it("advances once when the archived note is still open", async () => {
  const user = userEvent.setup();
  const finish = await beginArchive(user);
  await act(async () => finish());
  expect(await screen.findByLabelText("Note title")).toHaveValue("Field log");
  expect(screen.getByText("1 of 2")).toBeVisible();
});

it("prunes the archived note and keeps the next note open when Archive finishes late", async () => {
  const user = userEvent.setup();
  const finish = await beginArchive(user);
  await user.click(screen.getByRole("button", { name: "Next item" }));
  expect(await screen.findByLabelText("Note title")).toHaveValue("Field log");
  expect(screen.getByText("2 of 3")).toBeVisible();

  await act(async () => finish());
  expect(await screen.findByText("Note archived.")).toBeVisible();
  expect(screen.getByLabelText("Note title")).toHaveValue("Field log");
  expect(screen.getByText("1 of 2")).toBeVisible();
  expect(screen.getByRole("button", { name: "Previous item" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "Next item" }));
  expect(await screen.findByLabelText("Note title")).toHaveValue("Equipment log");
});

it.each([
  { order: "first then second", first: 0, second: 1 },
  { order: "second then first", first: 1, second: 0 },
])("prunes both pending archives in one batch ($order) and keeps the third note selected", async ({ first, second }) => {
  const user = userEvent.setup();
  const finish = await beginArchive(user);
  await user.click(screen.getByRole("button", { name: "Next item" }));
  expect(await screen.findByLabelText("Note title")).toHaveValue("Field log");
  await user.click(screen.getByRole("button", { name: "Archive note" }));
  expect(knowledgeApi.updateNote).toHaveBeenCalledTimes(2);
  await user.click(screen.getByRole("button", { name: "Next item" }));
  expect(await screen.findByLabelText("Note title")).toHaveValue("Equipment log");
  expect(screen.getByText("3 of 3")).toBeVisible();

  await act(async () => {
    finish(first);
    finish(second);
  });
  expect(screen.getByLabelText("Note title")).toHaveValue("Equipment log");
  // The toolbar hides its counter and both arrows when only one item remains.
  expect(screen.queryByRole("button", { name: "Previous item" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Next item" })).toBeNull();

  // Completing the remaining item must exhaust this queue and resume its origin.
  await user.click(screen.getByRole("button", { name: "Archive note" }));
  expect(knowledgeApi.updateNote).toHaveBeenCalledTimes(3);
  await act(async () => finish(2));
  expect(await screen.findByRole("region", { name: "Your libraries" })).toBeVisible();
});

it("reports an earlier archive without leaving the dirty Settings pane or prompting", async () => {
  mockDeviceSettings();
  const user = userEvent.setup();
  const finish = await beginArchive(user);
  await editRelayDraft(user);
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  await act(async () => finish());
  expect(await screen.findByText("Note archived.")).toBeVisible();
  expect(confirm).not.toHaveBeenCalled();
  expectRelayDraft();
});

it("keeps a draft and the Trash notification when a Home note finishes moving after navigation", async () => {
  mockDeviceSettings();
  const user = userEvent.setup();
  const note = mockHomeNotes("Field log")[0]!;
  let finish!: (entry: ReturnType<typeof makeTrashItem>) => void;
  const trash = vi.spyOn(knowledgeApi, "trashNote").mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
  render(<App />);
  await user.click(await screen.findByRole("button", { name: /Field log/ }));
  await user.click(await screen.findByRole("button", { name: "Move to Trash" }));
  expect(trash).toHaveBeenCalledExactlyOnceWith(note.id, { workspaceId: "wsp" });

  await editRelayDraft(user);
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  await act(async () => finish(makeTrashItem({ kind: "note", id: note.id, title: note.title })));
  expect(await screen.findByText(`Moved “${note.title}” to Trash.`)).toBeVisible();
  expect(screen.getByRole("button", { name: "Undo" })).toBeEnabled();
  expect(confirm).not.toHaveBeenCalled();
  expectRelayDraft();
});

it("confirms a dirty Settings draft just once when New Note starts and finishes in Settings", async () => {
  mockDeviceSettings();
  const user = userEvent.setup();
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(true).mockReturnValue(false);
  vi.spyOn(knowledgeApi, "createNote").mockResolvedValueOnce(newNote);
  vi.spyOn(knowledgeApi, "notes").mockResolvedValue([newNote]);
  render(<App />);
  await editRelayDraft(user);
  await user.keyboard("{Control>}n{/Control}");
  expect(await screen.findByRole("button", { name: "Move to Trash" })).toBeVisible();
  expect(confirm).toHaveBeenCalledOnce();
});

function holdNewNote() {
  let finish!: (note: typeof newNote) => void;
  const create = vi.spyOn(knowledgeApi, "createNote").mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
  return { create, finish: () => act(async () => finish(newNote)) };
}

it("rechecks removal of a saved key by button while New Note is pending in clean Settings", async () => {
  mockDeviceSettings();
  const user = userEvent.setup();
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  vi.spyOn(feedsApi, "getPreferences").mockResolvedValue({
    displayMode: "original", readingLanguage: "zh", viewMode: "magazine",
  });
  vi.spyOn(feedsApi, "getBridgeSettings").mockResolvedValue({
    url: "", hasAccessKey: false, accessKeyHint: null, radarEnabled: false,
  });
  vi.spyOn(knowledgeApi, "serviceSettings").mockResolvedValue({ persisted: true, services: [{
    id: "web_search", title: "Search provider", description: "", note: "", canTest: false,
    status: { state: "configured", summary: "Ready", checkedAt: null, check: null },
    fields: [{
      key: "web_search_api_key", label: "API key", kind: "secret", help: "", placeholder: "", options: [],
      min: null, max: null, step: null, required: false, pattern: null, patternMessage: "", shownWhen: null,
      value: null, default: null, isSet: true, hint: "5678", source: "saved", envVar: "WEB_SEARCH_API_KEY",
    }],
  }] });
  const { create, finish } = holdNewNote();
  render(<App />);
  act(() => openSettings("search"));
  await user.click(await screen.findByRole("button", { name: /Search provider/ }));
  await user.keyboard("{Control>}n{/Control}");
  expect(create).toHaveBeenCalledOnce();
  expect(confirm).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Remove" }));
  expect(screen.getByText("Removed when you save")).toBeVisible();
  await finish();
  expect(confirm).toHaveBeenCalledExactlyOnceWith(expect.stringContaining("Search provider"));
  expect(screen.getByText("Removed when you save")).toBeVisible();
  expect(screen.getByRole("button", { name: "Undo" })).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Move to Trash" })).not.toBeInTheDocument();
});

it("rechecks edits made in the same Settings pane after confirming New Note", async () => {
  mockDeviceSettings();
  const user = userEvent.setup();
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(true).mockReturnValue(false);
  const { create, finish } = holdNewNote();
  render(<App />);
  await editRelayDraft(user);
  await user.keyboard("{Control>}n{/Control}");
  expect(create).toHaveBeenCalledOnce();
  expect(confirm).toHaveBeenCalledOnce();
  await user.type(screen.getByLabelText("Relay URL"), ".org");
  await finish();
  expect(confirm).toHaveBeenCalledTimes(2);
  expect(screen.getByLabelText("Relay URL")).toHaveValue("https://relay.example.org");
});

it("checks a Settings draft created while New Note was waiting for the service", async () => {
  mockDeviceSettings();
  const user = userEvent.setup();
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  const { create, finish } = holdNewNote();
  render(<App />);
  await user.keyboard("{Control>}n{/Control}");
  expect(create).toHaveBeenCalledOnce();
  await editRelayDraft(user);
  expect(confirm).not.toHaveBeenCalled();

  await finish();
  expect(confirm).toHaveBeenCalledOnce();
  expectRelayDraft();
});

it("keeps an unsaved Capture open on Escape until discard is confirmed, then restores focus", async () => {
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
  const user = userEvent.setup();
  render(<App />);
  const opener = screen.getByRole("button", { name: "Capture" });
  await user.click(opener);
  const dialog = screen.getByRole("dialog", { name: "Capture something" });
  const source = within(dialog).getByRole("textbox", { name: "Source content" });
  expect(source).toHaveFocus();
  await user.type(source, "An unfiled observation.");

  await user.keyboard("{Escape}");
  expect(confirm).toHaveBeenCalledOnce();
  expect(dialog).toBeInTheDocument();
  expect(source).toHaveValue("An unfiled observation.");
  await user.keyboard("{Escape}");
  expect(confirm).toHaveBeenCalledTimes(2);
  expect(dialog).not.toBeInTheDocument();
  expect(opener).toHaveFocus();
});

it("closes an empty Capture on Escape without asking to discard", async () => {
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  const user = userEvent.setup();
  render(<App />);
  const opener = screen.getByRole("button", { name: "Capture" });
  await user.click(opener);
  expect(screen.getByRole("dialog", { name: "Capture something" })).toBeVisible();
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog", { name: "Capture something" })).not.toBeInTheDocument();
  expect(confirm).not.toHaveBeenCalled();
  expect(opener).toHaveFocus();
});

it("shows an unavailable library for a stale Activity link", async () => {
  vi.spyOn(knowledgeApi, "activity").mockResolvedValue({ version: 1, items: [activityItem({
    id: "output:missing", title: "Building slides", kind: "output", about: "Removed library",
    open: { view: "library", libraryId: "missing", tab: "outputs" },
  })] });
  const user = userEvent.setup();
  render(<App />);

  await user.click(await screen.findByRole("button", { name: /Building slides/ }));
  await user.click(within(screen.getByRole("dialog", { name: "Activity" })).getByText("Building slides: Removed library"));

  expect(await screen.findByRole("heading", { name: "Library unavailable" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
  expect(screen.queryByRole("navigation", { name: "Library views" })).not.toBeInTheDocument();
  expect(knowledgeApi.contents).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Back to Libraries" }));
  expect(within(screen.getByRole("main")).getByRole("button", { name: /Field recordings/ })).toBeVisible();
});

it("uses stored metadata and Contents for a library with a former sample ID", async () => {
  vi.stubGlobal("innerWidth", 1280);
  const measure = HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    // jsdom does not measure the workspace beside the collapsed 62px sidebar.
    return this.classList.contains("library-workspace") ? new DOMRect(0, 0, 1280 - 62, 0) : measure.call(this);
  });
  const user = userEvent.setup();
  render(<App />);

  const libraries = screen.getByRole("region", { name: "Your libraries" });
  await user.click(await within(libraries).findByRole("button", { name: savedLibrary.title }));

  expect(await screen.findByRole("heading", { name: "Autumn field trip" })).toBeVisible();
  expect(screen.getByRole("heading", { name: "Library" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Sources" })).toBeVisible();
  expect(screen.getByRole("tab", { name: "Studio" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Expand Gunther sidebar" })).toBeVisible();
  expect(screen.getByText(savedLibrary.description)).toBeVisible();
  expect(knowledgeApi.contents).toHaveBeenCalledWith(savedLibrary.id);
  expect(screen.queryByText("Single-cell Best Practices · Annotation")).not.toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Add source" }));
  await user.click(screen.getByRole("menuitem", { name: "Note or pasted text" }));
  const capture = within(await screen.findByRole("dialog", { name: "Capture something" }));
  expect(capture.getByRole("tab", { name: "Note", selected: true })).toBeVisible();
  expect(capture.getByText(savedLibrary.title)).toBeVisible();
});

it("exports the library's kept usable key results in the workbook JSON", async () => {
  const finding: KeyResult = {
    id: "finding", text: "The recorder was calibrated before each run.",
    origin: { kind: "answer", id: "answer", title: savedSession.title, sessionId: savedSession.id, createdAt: savedLibrary.createdAt },
    evidence: [{
      id: "passage", sourceId: "log", revisionId: "revision", blockId: "block", regionIds: ["region"],
      sourceTitle: "Calibration log", locator: "Page 2", quote: "We calibrated the recorder before each run.",
    }],
  };
  const keyResults = vi.spyOn(knowledgeApi, "keyResults").mockResolvedValue([finding]);
  const createObjectURL = vi.fn((_: Blob) => "blob:library-workbook");
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = createObjectURL;
    static revokeObjectURL = vi.fn();
  });
  const download = vi.fn();
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    download(this.download);
  });
  const user = userEvent.setup();
  render(<App />);

  const libraries = screen.getByRole("region", { name: "Your libraries" });
  await user.click(await within(libraries).findByRole("button", { name: savedLibrary.title }));
  await user.click(await screen.findByRole("button", { name: "Library actions" }));
  await user.click(screen.getByRole("menuitem", { name: "Export library" }));
  await waitFor(() => expect(download).toHaveBeenCalledExactlyOnceWith(`${savedLibrary.id}.gunther.json`));
  expect(keyResults).toHaveBeenCalledWith(savedLibrary.id);
  const json = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(createObjectURL.mock.calls[0]![0]);
  });
  expect(JSON.parse(json).keyResults).toEqual([finding]);
});

async function trashStudioCard(user: ReturnType<typeof userEvent.setup>) {
  vi.stubGlobal("innerWidth", 1280);
  const artifact: ArtifactSummary = {
    id: "field-version", lineageId: "field-lineage", workspaceId: "wsp", knowledgeBaseId: savedLibrary.id,
    title: "Field report", kind: "report", format: "report", style: "report", outputType: "Report",
    origin: "build", versionNumber: 1, supersedesArtifactId: null, audience: "student",
    contentHash: "hash", manifestHash: "seal", acceptedUnitIds: [], unitCount: 0, createdAt: savedLibrary.createdAt,
  };
  const entry = makeTrashItem({ id: "trash-batch", title: artifact.title, kind: "output", versionCount: 1 });
  let live = true;
  vi.spyOn(knowledgeApi, "artifacts").mockImplementation(async () => live ? [artifact] : []);
  const move = vi.spyOn(knowledgeApi, "trashOutput").mockImplementation(async () => { live = false; return entry; });
  const undo = vi.spyOn(knowledgeApi, "restoreFromTrash").mockImplementation(async () => { live = true; return entry; });
  render(<App />);

  const libraries = screen.getByRole("region", { name: "Your libraries" });
  await user.click(await within(libraries).findByRole("button", { name: savedLibrary.title }));
  await user.click(await screen.findByRole("button", { name: "Actions for “Field report”" }));
  await user.click(screen.getByRole("menuitem", { name: "Move to Trash" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: /Field report Report Version 1/ })).toBeNull());
  expect(move).toHaveBeenCalledExactlyOnceWith(savedLibrary.id, artifact.id, artifact.workspaceId);
  return { entry, undo, artifact };
}

it("moves a Studio card to Trash and restores its batch with Undo", async () => {
  const user = userEvent.setup();
  const { entry, undo } = await trashStudioCard(user);
  await user.click(await screen.findByRole("button", { name: "Undo" }));
  expect(undo).toHaveBeenCalledExactlyOnceWith("output", entry.id);
  expect(await screen.findByRole("button", { name: /Field report Report Version 1/ })).toBeVisible();
});

it("asks before an earlier Undo toast reopens a library over a Settings draft", async () => {
  mockDeviceSettings();
  const user = userEvent.setup();
  const { entry, undo, artifact } = await trashStudioCard(user);
  undo.mockResolvedValueOnce({ ...entry, open: {
    view: "library", libraryId: savedLibrary.id, tab: "outputs", artifactId: artifact.id,
  } });
  await editRelayDraft(user);
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  await user.click(screen.getByRole("button", { name: "Undo" }));
  expect(undo).toHaveBeenCalledExactlyOnceWith("output", entry.id);
  expect(await screen.findByText(`Restored “${entry.title}”.`)).toBeVisible();
  expect(confirm).toHaveBeenCalledOnce();
  expectRelayDraft();
});

it("reopens the exact saved version after restoring from Trash following a remount", async () => {
  vi.stubGlobal("innerWidth", 1280);
  vi.spyOn(knowledgeApi, "followArtifactTurn").mockResolvedValue(null);
  vi.spyOn(knowledgeApi, "artifactConversations").mockResolvedValue([]);
  const turn = vi.spyOn(knowledgeApi, "artifactTurnStream");
  const original: Artifact = {
    id: "field-v1", lineageId: "field-lineage", conversationId: "field-work", workspaceId: "wsp", knowledgeBaseId: savedLibrary.id,
    title: "Field report", kind: "report", format: "report", style: "report", outputType: "Report", origin: "build",
    versionNumber: 1, supersedesArtifactId: null, audience: "student", contentHash: "hash", manifestHash: "seal",
    acceptedUnitIds: [], unitCount: 0, createdAt: savedLibrary.createdAt, content: "## First observations",
    unitSnapshots: [], sections: [], outline: [], citations: [], scope: null, brief: "", modelLabel: null,
    inputs: { sources: 0, units: 0, sessions: 0 },
    provenance: { acceptedOnly: false, acceptedUnitIds: [], schemaVersion: 2, generator: "gunther.output-agents.v1",
      workspaceId: "wsp", knowledgeBaseId: savedLibrary.id, knowledgeBaseQuestion: "", revisionIds: [] },
  };
  const head = { ...original, id: "field-v2", versionNumber: 2, supersedesArtifactId: original.id, content: "## Later observations" };
  const entry = makeTrashItem({ id: "trash-batch", title: original.title, kind: "output", versionCount: 2,
    open: { view: "library", libraryId: savedLibrary.id, tab: "outputs", conversationId: original.conversationId ?? null,
      lineageId: original.lineageId, artifactId: original.id, typeId: "report", planId: "draft_field" } });
  let trashed = false;
  vi.spyOn(knowledgeApi, "artifacts").mockImplementation(async () => trashed ? [] : [head, original]);
  const read = vi.spyOn(knowledgeApi, "artifact").mockImplementation(async (_base, id) => id === original.id ? original : head);
  vi.spyOn(knowledgeApi, "trashOutput").mockImplementation(async () => { trashed = true; return entry; });
  vi.spyOn(knowledgeApi, "trash").mockImplementation(async () => trashed ? [entry] : []);
  const restore = vi.spyOn(knowledgeApi, "restoreFromTrash").mockImplementation(async () => { trashed = false; return entry; });
  const user = userEvent.setup();
  const first = render(<App />);
  await user.click(await within(screen.getByRole("region", { name: "Your libraries" })).findByRole("button", { name: savedLibrary.title }));
  await user.click(await screen.findByRole("button", { name: /Field report Report Version 2/ }));
  await user.click(await screen.findByRole("button", { name: "Output actions" }));
  await user.click(screen.getByRole("menuitem", { name: "Versions" }));
  await user.click(screen.getByRole("button", { name: "Version 1" }));
  await user.click(await screen.findByRole("button", { name: "Output actions" }));
  await user.click(screen.getByRole("menuitem", { name: "Move to Trash" }));
  await screen.findByText("Moved “Field report” to Trash.");
  first.unmount();
  read.mockClear();

  render(<App />);
  await user.click(screen.getByRole("button", { name: "Trash" }));
  await user.click(await screen.findByRole("button", { name: "Restore “Field report”" }));
  expect(restore).toHaveBeenCalledExactlyOnceWith("output", entry.id);
  const reader = within(await screen.findByRole("article", { name: "Open output" }));
  expect(await reader.findByRole("heading", { name: "First observations" })).toBeVisible();
  expect(reader.getByText("Version 1")).toBeVisible();
  expect(read).toHaveBeenCalledExactlyOnceWith(savedLibrary.id, original.id, "wsp");
  expect(turn).not.toHaveBeenCalled();
});

it("recovers queued links according to their stored URL and workspace", async () => {
  const legacyLink = {
    id: "cap-legacy", title: "", content: "Existing reading", kind: "link",
    baseId: null, workspaceId: "wsp",
  };
  const snapshot = {
    ...legacyLink, id: "cap-snapshot", title: " Page ", content: " Notes ",
    url: "https://example.org/page", baseId: savedLibrary.id,
  };
  appendStoredCapture(legacyLink);
  appendStoredCapture(snapshot);
  appendStoredCapture({ ...snapshot, id: "cap-foreign", workspaceId: "different" });
  appendStoredCapture({ ...snapshot, id: "cap-unbound", workspaceId: null });
  const importSource = vi.spyOn(knowledgeApi, "importSource");
  const captureWeb = vi.spyOn(knowledgeApi, "captureWeb");
  render(<App />);

  expect(await screen.findByText("2 locally preserved captures recovered.")).toBeVisible();
  expect(importSource).toHaveBeenCalledExactlyOnceWith({
    title: "Untitled source", content: "Existing reading", kind: "link",
  }, "wsp", { deferAnalysis: true });
  expect(captureWeb).toHaveBeenCalledExactlyOnceWith({
    url: snapshot.url, title: "Page", notes: "Notes",
    knowledgeBaseId: savedLibrary.id, clientCaptureId: snapshot.id,
  }, "wsp");
  expect(loadStoredCaptures().map(({ id }) => id)).toEqual(["cap-foreign", "cap-unbound"]);
});

it("recovers a saved link when a storage flush would fail", async () => {
  const flush = vi.spyOn(storage, "flushPersistentStorage")
    .mockRejectedValue(new Error("Native storage is unavailable"));
  const captureWeb = vi.spyOn(knowledgeApi, "captureWeb");
  const saved = {
    id: "cap-saved-link", url: "https://example.org/page", title: "Saved page",
    content: "", kind: "link", baseId: null, workspaceId: "wsp",
  };
  appendStoredCapture(saved);
  render(<App />);

  await waitFor(() => expect(captureWeb).toHaveBeenCalledExactlyOnceWith({
    url: saved.url, title: saved.title, clientCaptureId: saved.id,
  }, saved.workspaceId));
  expect(await screen.findByText("1 locally preserved capture recovered.")).toBeVisible();
  expect(flush).not.toHaveBeenCalled();
  expect(loadStoredCaptures()).toEqual([]);
});
