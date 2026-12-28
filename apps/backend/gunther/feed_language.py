"""Offline language hints for feed listings, using publisher tags and Unicode scripts."""

import re
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Literal

FeedLanguage = Literal["zh", "en", "other"]

# Short labels give too little evidence. Allow Latin technical terms in Chinese
# prose and require a stronger majority for the less distinctive Latin script.
MIN_LETTERS = 20
HAN_SHARE = 0.30
LATIN_SHARE = 0.80
# Keep inference costs independent of the full reading length during migration and polling.
LANG_SAMPLE_CHARS = 2_000


def detect_language(text: str) -> FeedLanguage | None:
    """Estimate the reading language from letters, ignoring punctuation and numbers."""
    letters = han = latin = 0
    for char in text:
        if not char.isalpha():
            continue
        name = unicodedata.name(char, "")
        if "HIRAGANA" in name or "KATAKANA" in name or "HANGUL" in name:
            return "other"
        letters += 1
        if name.startswith(("CJK UNIFIED IDEOGRAPH", "CJK COMPATIBILITY IDEOGRAPH")):
            han += 1
        elif "LATIN" in name:
            latin += 1
    if letters < MIN_LETTERS:
        return None
    if han / letters >= HAN_SHARE:
        return "zh"
    if latin / letters >= LATIN_SHARE:
        return "en"
    return "other"


def normalize_language_code(raw: str | None) -> FeedLanguage | None:
    """Use the primary BCP 47 subtag, including ISO bibliographic codes from NLM."""
    if not isinstance(raw, str):
        return None
    tag = raw.strip().lower()
    if not re.fullmatch(r"[a-z]{2,8}(?:-[a-z0-9]{1,8})*", tag):
        return None
    primary = tag.partition("-")[0]
    if primary == "und":
        return None
    if primary in ("zh", "chi", "zho"):
        return "zh"
    if primary in ("en", "eng"):
        return "en"
    return "other"


def block_text(blocks: Sequence[Mapping[str, Any]]) -> Iterator[str]:
    """Read only the visible listing fields, tolerating malformed legacy blocks."""
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        if isinstance(value := block.get("text"), str):
            yield value
        for field in ("items", "headers", "rows"):
            values = block.get(field)
            if not isinstance(values, list):
                continue
            for value in values:
                if isinstance(value, str):
                    yield value
                elif field == "rows" and isinstance(value, list):
                    yield from (cell for cell in value if isinstance(cell, str))


def detect_language_with_origin(
    title: str,
    summary: str,
    blocks: Sequence[Mapping[str, Any]] = (),
    *,
    explicit: str | None = None,
) -> tuple[FeedLanguage | None, bool]:
    """Return the language and whether a publisher declared it explicitly."""
    if language := normalize_language_code(explicit):
        return language, True
    sample = [title, summary]
    remaining = LANG_SAMPLE_CHARS
    for value in block_text(blocks):
        if value:
            sample.append(value[:remaining])
            remaining -= len(sample[-1])
            if not remaining:
                break
    return detect_language(" ".join(sample)), False


def item_language(
    title: str,
    summary: str,
    blocks: Sequence[Mapping[str, Any]] = (),
    *,
    explicit: str | None = None,
) -> FeedLanguage | None:
    """Prefer publisher metadata and fall back to the original listing's script."""
    return detect_language_with_origin(title, summary, blocks, explicit=explicit)[0]
