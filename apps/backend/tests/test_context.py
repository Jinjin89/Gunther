"""Local request sizing and ranked reductions, independent of any provider."""

import pytest

from gunther.context import (
    SOFT_INPUT_TOKENS,
    ContextLimits,
    Cost,
    Part,
    budget_for_limits,
    budget_for_window,
    fit,
    input_budget,
    next_target,
    tokens,
    trim_text,
)


@pytest.mark.parametrize(("text", "expected"), [
    ("", 0), ("a", 1), ("abcd", 1), ("abcde", 2), ("日本語한글", 5),
    ("中abc文def", 4), ("\u3000\u9fff\uac00\ud7af", 4),
])
def test_tokens(text, expected):
    assert tokens(text) == expected


@pytest.mark.parametrize(("limit", "expected"), [
    (-1, ""), (0, ""), (1, "…"), (5, "abc…"), (7, "abc def"),
])
def test_trim_text(limit, expected):
    assert trim_text(" \n abc  \t def\n", limit) == expected
    assert trim_text("a", 1) == "a"


def test_fit_starts_from_previous_levels_and_never_restores_a_cut():
    parts = [Part("task", ("必須", ""), 0), Part("history", ("full", "less", ""), 1)]
    levels = {"history": 1}
    assert fit(parts, None, levels) == (["必須", "less"], 0)
    assert fit(parts, 1, levels) == (["必須", ""], 1)
    assert levels == {"task": 0, "history": 2}
    assert fit(parts, 100, levels) == (["必須", ""], 0)
    # A temporarily shorter list of versions does not erase the prior cut.
    assert fit([Part("history", ("full", "short"))], None, levels) == (["short"], 0)
    assert levels["history"] == 2


def test_fit_moves_a_whole_rank_together_before_touching_the_next():
    parts = [
        Part("a", ("aaaa", ""), 1),
        Part("b", ("bbbbbbbb", "bbbb", ""), 2),
        Part("c", ("cccccccc", "cccc"), 2),
    ]
    assert fit(parts, None) == (["aaaa", "bbbbbbbb", "cccccccc"], 0)
    # One cut alone would already fit, but peers share the reduction.
    assert fit(parts, 5) == (["aaaa", "bbbb", "cccc"], 0)
    assert fit(parts, 3) == (["aaaa", "", "cccc"], 0)
    assert fit(parts, 2) == (["", "", "cccc"], 0)
    assert fit(parts, 0) == (["", "", "cccc"], 1)


def test_fit_counts_only_separators_between_nonempty_slots():
    parts = [Part(str(i), (s,)) for i, s in enumerate(("", "a", "", "b", ""))]
    assert fit(parts, 0, separator="分隔")[1] == tokens("a分隔b")
    assert fit([], 0) == ([], 0)


def test_budget_reserves_output_only_from_the_combined_window():
    cost = Cost(20_000, 16_000)
    assert input_budget(ContextLimits(), cost) is None
    assert input_budget(ContextLimits(), cost, soft_cap=SOFT_INPUT_TOKENS) == 60_000
    assert input_budget(ContextLimits(window=32_768), cost, soft_cap=5) == 14_672
    assert input_budget(ContextLimits(window=8_192), cost) == 0
    assert input_budget(ContextLimits(input=8_192), cost) == 7_168
    limits = ContextLimits(window=32_768, input=8_192)
    assert limits.effective_window == 8_192
    assert input_budget(limits, cost) == 7_168
    assert input_budget(ContextLimits(window=17_000, input=8_192), cost) == 875


def test_fixed_content_and_reply_reduce_the_room_for_optional_parts():
    assert budget_for_window(None, "abc", output=3) is None
    assert budget_for_window(100, "abc", "内容", output=10) == 77
    assert budget_for_window(10, "abc", output=10) == 0


def test_known_density_converts_only_the_input_remaining_after_output():
    limits = ContextLimits(window=8192, density=2)
    cost = Cost(2500, 4096)
    assert input_budget(limits, cost) == 1792
    assert input_budget(ContextLimits(window=8192, density=0.5), cost) == 3584
    assert input_budget(ContextLimits(window=8192, input=2048, density=2), cost) == 896
    assert input_budget(ContextLimits(input=4096, density=2), Cost(100, 20_000)) == 1792
    assert input_budget(ContextLimits(density=2), cost, soft_cap=900) == 900
    assert next_target(
        cost.input, limits=ContextLimits(), cost=cost, error_limit=8192, requested_input=5000,
    ) == 1792


def test_budget_for_limits_preserves_input_only_room_and_charges_fixed_text_once():
    assert budget_for_limits(ContextLimits(), "abc", output=100) is None
    assert budget_for_limits(ContextLimits(input=4096), "abc", "内容", output=4096) == 3581
    limits = ContextLimits(window=8192, input=6000, density=2)
    assert budget_for_limits(limits, "abc", "内容", output=4096) == 1789
    assert budget_for_limits(limits, "文" * 2000, output=4096) == 0


def test_retry_target_respects_both_calibration_and_learned_limits():
    kwargs = dict(cost=Cost(8_000, 1_000), error_limit=10_000, requested_input=16_000)
    assert next_target(8_000, limits=ContextLimits(), **kwargs) == 3_937
    assert next_target(8_000, limits=ContextLimits(), error_kind="input", **kwargs) == 4_375
    assert next_target(8_000, limits=ContextLimits(input=2_000), **kwargs) == 1_750


def test_retry_target_halves_if_no_useful_limit_and_stops_before_tiny_retries():
    assert next_target(800, limits=ContextLimits(), cost=Cost(800, 0)) == 400
    assert next_target(700, limits=ContextLimits(input=800), cost=Cost(700, 0)) == 350
    assert next_target(500, limits=ContextLimits(), cost=Cost(500, 0)) is None
    assert next_target(300, limits=ContextLimits(input=200), cost=Cost(300, 0)) is None
    assert next_target(0, limits=ContextLimits(), cost=Cost(0, 0), min_tokens=0) is None
