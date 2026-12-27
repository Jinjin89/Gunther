"""Shared estimates and ordered reductions for model input."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gunther.llm import Turn

SOFT_INPUT_TOKENS = 60_000
STOPPED_MARKER = "<stopped/>"
COMPACTED_MARKER = "<compacted/>"


def _quarters(text: str) -> int:
    # Keep fractional costs until the parts and separators have been combined.
    if text.isascii():
        return len(text)
    wide = sum("\u3000" <= ch <= "\u9fff" or "\uac00" <= ch <= "\ud7af" for ch in text)
    return len(text) + 3 * wide


def tokens(text: str) -> int:
    """Estimate one token per CJK character and one per four other characters."""
    return (_quarters(text) + 3) // 4


def trim_text(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    text = " ".join(text.split())
    if len(text) <= max_chars:
        return text
    return text[:max_chars - 1].rstrip() + "…"


@dataclass(frozen=True)
class ContextLimits:
    """Ceilings in provider tokens, with a conversion for estimated input."""

    window: int | None = None  # input plus output
    input: int | None = None  # input alone
    density: float = 1.0  # provider tokens per estimated input token

    @property
    def effective_window(self) -> int | None:
        """Conservative ceiling for callers that only accept a single window."""
        return min((v for v in (self.window, self.input) if v is not None), default=None)


@dataclass(frozen=True)
class Cost:
    input: int
    reserve: int
    uncertain: bool = False


@dataclass(frozen=True)
class Transcript:
    turns: list[Turn]
    excerpted: int = 0
    omitted: int = 0


def fit_transcript(
    history: Sequence[Turn],
    *,
    budget_tokens: int,
    measure: Callable[[Sequence[Turn]], int],
    excerpt_fn: Callable[[str, int], str],
    allow_retire: bool = False,
) -> Transcript:
    """Shorten old answers in place, preserving every question and the last real answer.

    The mandatory turns can exceed the requested share. Leave them intact for
    the caller to measure against the full request budget.
    """
    turns = list(history)
    size = measure(turns)
    if size <= budget_tokens:
        return Transcript(turns)

    # Structural markers are already final. Stopped follow-ups cannot displace
    # the last real answer, even when refitting an already compacted transcript.
    answers = [
        i for i, turn in enumerate(turns)
        if turn.role == "assistant" and turn.content not in (STOPPED_MARKER, COMPACTED_MARKER)
    ]
    protected_from = answers[-1] if answers else len(turns)
    if protected_from > 0 and turns[protected_from - 1].role == "user":
        protected_from -= 1

    # Anchor each block at the oldest remaining answer. Saving a quarter of the
    # share at a time lets subsequent appends reuse the same prefix until full.
    block = max(1, budget_tokens // 4)
    excerpted: set[int] = set()
    omitted = 0
    older_answers = answers[:-1] if len(answers) >= 2 else []
    for omit in (False, True):
        if not older_answers:
            break
        freed = 0
        for i in older_answers:
            answer = turns[i]
            content = COMPACTED_MARKER if omit else excerpt_fn(answer.content, 400)
            if content == answer.content and not answer.reasoning:
                continue
            # A changed answer cannot replay the original model's reasoning.
            candidate = replace(answer, content=content, reasoning=None)
            # The fixed prompt cost cancels. Avoid remeasuring the entire
            # conversation for each answer, and never expand a short reply.
            saving = measure([answer]) - measure([candidate])
            if saving <= 0:
                continue
            turns[i] = candidate
            if omit:
                excerpted.discard(i)
                omitted += 1
            else:
                excerpted.add(i)
            freed += saving
            size -= saving
            if freed < block:
                continue
            freed = 0
            if size <= budget_tokens:
                size = measure(turns)
                if size <= budget_tokens:
                    return Transcript(turns, len(excerpted), omitted)
        size = measure(turns)
        if size <= budget_tokens:
            return Transcript(turns, len(excerpted), omitted)

    # Final fallback (hard context overflow only): if questions and markers alone
    # still exceed a small window, excerpt older questions first, then retire
    # oldest turns while preserving the latest real exchange.
    if allow_retire and size > budget_tokens and protected_from > 0:
        for i in range(protected_from):
            if turns[i].role != "user":
                continue
            short = excerpt_fn(turns[i].content, 400)
            if short == turns[i].content:
                continue
            candidate = replace(turns[i], content=short)
            if measure([turns[i]]) - measure([candidate]) > 0:
                turns[i] = candidate
                size = measure(turns)
                if size <= budget_tokens:
                    return Transcript(turns, len(excerpted), omitted)
        cut = 0
        while cut < protected_from and measure(turns[cut:]) > budget_tokens:
            paired = (
                cut + 1 < protected_from
                and turns[cut].role == "user"
                and turns[cut + 1].role == "assistant"
            )
            cut += 2 if paired else 1
        if cut:
            turns = turns[cut:]
            omitted += cut
    return Transcript(turns, len(excerpted), omitted)


@dataclass(frozen=True)
class Part:
    name: str
    versions: tuple[str, ...]
    rank: int = 0  # required at zero, highest gives way first


def fit(
    parts: Sequence[Part],
    budget: int | None,
    levels: dict[str, int] | None = None,
    *,
    separator: str = "\n",
) -> tuple[list[str], int]:
    """Reduce each rank together. Preserve slots and any previous cuts."""
    prior = levels if levels is not None else {}
    chosen = [min(prior.get(p.name, 0), len(p.versions) - 1) for p in parts]
    texts = [p.versions[level] for p, level in zip(parts, chosen, strict=True)]
    overflow = 0
    if budget is not None:
        ranks: dict[int, list[int]] = {}
        for i, part in enumerate(parts):
            if part.rank > 0:
                ranks.setdefault(part.rank, []).append(i)
        gap = _quarters(separator)

        def cost(text: str) -> int:
            return _quarters(text) + gap if text else 0

        # Charge a separator to each nonempty slot and waive the first one.
        # Updating only changed slots keeps distinct recency ranks inexpensive.
        costs = [cost(text) for text in texts]
        total = sum(costs)
        allowed = budget * 4 + gap
        for rank in sorted(ranks, reverse=True):
            indices = ranks[rank]
            while indices and total > allowed:
                indices = [i for i in indices if chosen[i] + 1 < len(parts[i].versions)]
                for i in indices:
                    chosen[i] += 1
                    texts[i] = parts[i].versions[chosen[i]]
                    total -= costs[i]
                    costs[i] = cost(texts[i])
                    total += costs[i]
            if total <= allowed:
                break
        overflow = max(0, (max(0, total - gap) + 3) // 4 - budget)

    if levels is not None:
        for part, level in zip(parts, chosen, strict=True):
            levels[part.name] = max(levels.get(part.name, 0), level)
    return texts, overflow


def input_budget(
    limits: ContextLimits, cost: Cost, *, soft_cap: int | None = None,
) -> int | None:
    """Reserve output in provider tokens before converting the remaining input."""
    scale = max(1.0, limits.density)
    ceilings = []
    if limits.window is not None:
        available = max(0, limits.window - cost.reserve)
        ceilings.append(int(available / scale) * 7 // 8)
    if limits.input is not None:
        ceilings.append(int(limits.input / scale) * 7 // 8)
    return min(ceilings, default=soft_cap)


def budget_for_limits(limits: ContextLimits, *fixed: str, output: int = 0) -> int | None:
    """Room for optional material after accounting for the fixed input and reply."""
    budget = input_budget(limits, Cost(0, output))
    if budget is None:
        return None
    return max(0, budget - sum(tokens(x) for x in fixed))


def budget_for_window(window: int | None, *fixed: str, output: int = 0) -> int | None:
    """Room for optional material after fixed content, output and a tenth for error."""
    if window is None:
        return None
    return max(0, window - output - window // 10 - sum(tokens(x) for x in fixed))


def next_target(
    current_input: int,
    *,
    limits: ContextLimits,
    cost: Cost,
    error_limit: int | None = None,
    error_kind: str = "window",
    requested_input: int | None = None,
    min_tokens: int = 256,
) -> int | None:
    """Calibrate a smaller retry to this request's reported token density."""
    targets = [input_budget(limits, cost)]
    if error_limit and requested_input and requested_input > 0 and current_input > 0:
        available = error_limit - (cost.reserve if error_kind == "window" else 0)
        scaled = max(0, available) * current_input // requested_input
        targets.append(scaled * 7 // 8)
    target = min(
        (value for value in targets if value is not None and 0 < value < current_input),
        default=current_input // 2,
    )
    return target if min_tokens <= target < current_input else None
