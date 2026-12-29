import { describe, expect, it } from "vitest";
import {
  DictationInsertion,
  dictationText,
  finalizeDictation,
  splitDictationParts,
  updateDictation,
  type DictationText,
} from "./dictationText";

const piece = (id: string, text: string, start_ms = 0, final = false) => ({ type: "transcript.piece", id, text, start_ms, final });

describe("live dictation text", () => {
  it("keeps committed spans immutable in arrival order and ignores exact duplicate finals and late drafts", () => {
    let text: DictationText = [];
    text = updateDictation(text, piece("a", "今天"));
    text = updateDictation(text, piece("a", "今天天气很好。", 0, true));
    text = updateDictation(text, piece("c", "再见。", 2000, true));
    text = updateDictation(text, piece("b", "我们去散步。", 1000, true));
    const confirmed = text;
    expect(updateDictation(text, piece("a", "今天", 0, false))).toBe(confirmed);
    expect(updateDictation(text, piece("a", "今天天气很好。", 0, true))).toBe(confirmed);
    // Arrival order is preserved — jittery start_ms never re-sorts finalized spans.
    expect(dictationText(text)).toBe("今天天气很好。再见。我们去散步。");
  });

  it("never erases existing text on empty drafts or empty final retractions", () => {
    let text: DictationText = [];
    text = updateDictation(text, piece("s1", "持续的草稿内容", 100, false));
    const draft = text;
    expect(updateDictation(text, piece("s1", "", 100, false))).toBe(draft);
    expect(updateDictation(text, piece("s1", "   ", 100, true))).toBe(draft);
    expect(dictationText(text)).toBe("持续的草稿内容");
    // The piece remains open for a non-empty replacement or finalization on Stop.
    text = updateDictation(text, piece("s1", "持续的草稿内容已确认。", 100, true));
    expect(dictationText(text)).toBe("持续的草稿内容已确认。");
  });

  it("preserves new speech when a provider reuses an already-finalized piece id", () => {
    let text: DictationText = [];
    text = updateDictation(text, piece("0", "First sentence.", 0, true));
    // Different final text reusing id "0" (same or later start_ms) creates a distinct entry.
    text = updateDictation(text, piece("0", "Second sentence.", 0, true));
    expect(dictationText(text)).toBe("First sentence. Second sentence.");
    expect(text).toHaveLength(2);
    expect(text[0]!.id).not.toBe(text[1]!.id);
    // A new draft reusing id "0" at a later start_ms also survives.
    text = updateDictation(text, piece("0", "Third draft", 1500, false));
    expect(splitDictationParts(text)).toEqual({
      committed: "First sentence. Second sentence.",
      draft: "Third draft",
    });
    const finalized = finalizeDictation(text);
    expect(finalized.every((p) => p.final)).toBe(true);
    expect(dictationText(finalized)).toBe("First sentence. Second sentence. Third draft");
  });

  it("splits committed text from trailing draft text and finalizes pending drafts", () => {
    let pieces = updateDictation([], piece("a", "Hello.", 0, true));
    pieces = updateDictation(pieces, piece("b", "More words", 1000, false));
    expect(splitDictationParts(pieces)).toEqual({ committed: "Hello.", draft: "More words" });
    expect(dictationText(pieces)).toBe("Hello. More words");
    const done = finalizeDictation(pieces);
    expect(splitDictationParts(done)).toEqual({ committed: "Hello. More words", draft: "" });
    expect(finalizeDictation(done)).toBe(done);
  });

  it("promotes an earlier unfinalized draft in place when a later sentence finalizes first", () => {
    let pieces = updateDictation([], piece("a", "Hello", 0, false));
    pieces = updateDictation(pieces, piece("b", "world", 1000, false));
    pieces = updateDictation(pieces, piece("b", "world.", 1000, true));
    expect(dictationText(pieces)).toBe("Hello world.");
    expect(pieces.map((p) => [p.id, p.final])).toEqual([["a", true], ["b", true]]);
  });
});

describe("controlled-field insertion", () => {
  it("preserves the initial draft while replacing ASR text", () => {
    const insertion = new DictationInsertion();
    insertion.begin("已有问题：");
    let pieces = updateDictation([], piece("a", "今天"));
    let value = insertion.update("已有问题：", pieces);
    expect(value).toBe("已有问题：今天");
    pieces = updateDictation(pieces, piece("a", "今天天气很好。", 0, true));
    value = insertion.update(value, pieces);
    expect(value).toBe("已有问题：今天天气很好。");
  });

  it("never erases already-inserted text if given an empty transcript", () => {
    const insertion = new DictationInsertion();
    insertion.begin("Prefix:");
    const pieces = updateDictation([], piece("a", "kept words"));
    const value = insertion.update("Prefix:", pieces);
    expect(value).toBe("Prefix: kept words");
    expect(insertion.update(value, [])).toBe("Prefix: kept words");
  });

  it("keeps manual edits to a dictated sentence and appends the next sentence", () => {
    const insertion = new DictationInsertion();
    insertion.begin("");
    let pieces = updateDictation([], piece("a", "识别错了"));
    insertion.update("", pieces);
    pieces = updateDictation(pieces, piece("a", "识别错了。", 0, true));
    let value = insertion.update("我手动改好了。", pieces);
    expect(value).toBe("我手动改好了。");
    pieces = updateDictation(pieces, piece("b", "继续说下一句。", 1000, true));
    value = insertion.update(value, pieces);
    expect(value).toBe("我手动改好了。继续说下一句。");
  });

  it("keeps edits before and after the owned region", () => {
    const insertion = new DictationInsertion();
    insertion.begin("Question:");
    let pieces = updateDictation([], piece("a", "hello"));
    insertion.update("Question:", pieces);
    pieces = updateDictation(pieces, piece("a", "hello there"));
    let value = insertion.update("Revised question: hello", pieces);
    expect(value).toBe("Revised question: hello there");
    pieces = updateDictation(pieces, piece("a", "hello there.", 0, true));
    value = insertion.update(value + " [my note]", pieces);
    expect(value).toBe("Revised question: hello there. [my note]");
  });

  it("preserves typing that arrives before the first ASR result", () => {
    const insertion = new DictationInsertion();
    insertion.begin("");
    expect(insertion.update("Typed first.", updateDictation([], piece("a", "Spoken next.")))).toBe("Typed first. Spoken next.");
  });

  it("streams newly appended words after clearing or editing mid-sentence during an open draft", () => {
    const insertion = new DictationInsertion();
    insertion.begin("");
    let pieces = updateDictation([], piece("a", "first part", 0, false));
    expect(insertion.update("", pieces)).toBe("first part");
    // User clears the field mid-sentence; old draft prefix stays cleared, new suffix streams in.
    pieces = updateDictation(pieces, piece("a", "first part second part", 0, false));
    expect(insertion.update("", pieces)).toBe("second part");
    pieces = updateDictation(pieces, piece("a", "first part second part.", 0, true));
    expect(insertion.update("second part", pieces)).toBe("second part.");
    // Following sentence keeps the streamed suffix intact.
    pieces = updateDictation(pieces, piece("b", "Next.", 1000, true));
    expect(insertion.update("second part.", pieces)).toBe("second part. Next.");
  });

  it("does not hijack pre-existing prefix when the user deletes the dictated text back to it", () => {
    const insertion = new DictationInsertion();
    insertion.begin("Notes:");
    let pieces = updateDictation([], piece("a", "hello", 0, true));
    const afterDictation = insertion.update("Notes:", pieces);
    expect(afterDictation).toBe("Notes: hello");
    // User deletes " hello" back to "Notes:".
    pieces = updateDictation(pieces, piece("b", "world", 500, true));
    expect(insertion.update("Notes:", pieces)).toBe("Notes: world");
  });

  it("streams trailing new words even when an open draft revises a manually edited prefix", () => {
    const insertion = new DictationInsertion();
    insertion.begin("");
    let pieces = updateDictation([], piece("a", "get", 0, false));
    expect(insertion.update("", pieces)).toBe("get");
    // User manually fixes "get" -> "git", then ASR sends "git status".
    pieces = updateDictation(pieces, piece("a", "git status", 0, false));
    expect(insertion.update("git", pieces)).toBe("git status");
    // Punctuation-only correction on the same word count stays ignored.
    const insertion2 = new DictationInsertion();
    insertion2.begin("");
    let p2 = updateDictation([], piece("a", "get", 0, false));
    expect(insertion2.update("", p2)).toBe("get");
    p2 = updateDictation(p2, piece("a", "git", 0, true));
    expect(insertion2.update("git", p2)).toBe("git");
  });
});
