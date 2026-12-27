"""Ask compaction keeps intact evidence, whole exchanges and exact pool identities."""

import hashlib
import json
from dataclasses import replace
from datetime import timedelta
from threading import Barrier, Event, get_ident
from types import SimpleNamespace

import openai
import pytest
from fake_models import (
    FakeProvider,
    agent_replies,
    api_error,
    gateway,
    is_framing,
    is_keeping_brief,
    is_looking_up,
    is_planning,
    is_revising,
    is_sentence_checking,
    model,
)
from test_agent import (
    CHECKED_ANSWER,
    COMPARE,
    RESEARCH,
    app_for,
    ask,
    lib,
    method_check,
    passage,
    ready_session,
    search,
    web,
)

from gunther import brief, trace
from gunther.agent import CORE_SYSTEM, PLAN_STAGE, WRITE_STAGE, AskAgent, Plan, _history_excerpt
from gunther.ask_research import Budget, Frame, Notes
from gunther.ask_turns import MAX_KEPT_REASONING, conversation_history
from gunther.claim_checks import check_evidence_hash
from gunther.context import SOFT_INPUT_TOKENS, STOPPED_MARKER, ContextLimits, Cost
from gunther.evidence import KeyResultMatch, Toolbox
from gunther.llm import ContextLengthError, ModelError, Turn
from gunther.models import KnowledgeSession, SessionMessage, utc_now
from gunther.output_checks import check_part, check_projected_parts
from gunther.run_budget import BudgetedGateway, RunBudget

ANSWER = {"action": "answer"}


def overflow(**kwargs):
    return ContextLengthError("Input exceeds context window", model_ref="test", **kwargs)


def user(request):
    return request["messages"][-1]["content"]


def writer(request):
    return request["messages"][0]["content"] == CORE_SYSTEM and WRITE_STAGE in user(request)


def cards():
    return [
        replace(passage(f"Paper {ref}", f"Card {ref}", ref), context=f"Body {ref}. " + "z" * 4200)
        for ref in [1, 2, 3, 4, 5, 6, 7, 23]
    ]


@pytest.mark.parametrize("known", [True, False])
def test_under_budget_planning_and_writing_have_identical_wire_requests(monkeypatch, known):
    question, history = "New question", [Turn("user", "Q"), Turn("assistant", "A")]
    tools, pool = Toolbox(notes=("Library note",)), [passage("Report", "Passage", 7)]
    chosen = model("custom", kind="compatible", dialect="reasoning_effort")
    fake = FakeProvider(agent_replies("A [7].", ANSWER))
    models = gateway(fake, chosen)
    if known:
        monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=100_000))
    AskAgent(models).run(
        question,
        history,
        tools,
        chosen,
        "high",
        pool=pool,
        cache_key="session",
        brief="Goal: Summarize",
    )
    plan, write = fake.requests[:2]
    assert is_planning(plan) and writer(write)
    assert plan["messages"][:-1] == write["messages"][:-1] == [
        {"role": "system", "content": CORE_SYSTEM},
        {"role": "user", "content": "Q"},
        {"role": "assistant", "content": "A"},
    ]
    assert plan["reasoning_effort"] == "low" and write["reasoning_effort"] == "high"
    assert plan["prompt_cache_key"] == write["prompt_cache_key"] == "session"
    task, schema = user(plan).split("JSON schema:\n")
    assert json.loads(schema) == Plan.model_json_schema()
    assert "JSON schema:" not in CORE_SYSTEM
    for request, stage in ((plan, PLAN_STAGE), (write, WRITE_STAGE)):
        prompt = user(request)
        assert prompt.index("[7]") < prompt.index("Goal: Summarize") < prompt.index(stage)
        assert prompt.index(stage) < prompt.index("Latest message:\nNew question")
        assert "Library note" in prompt
    assert task.index("Already tried:") < task.index("Budget left:") < task.index("New question")
    assert user(write).endswith("Latest message:\nNew question")


def test_four_expanded_passages_share_the_full_writer_and_checker_snapshot():
    pool = cards()[:4]
    fake = FakeProvider(
        agent_replies(
            "Combined [1][2][3][4].",
            ANSWER,
            checked={"sentences": [{"n": 1, "verdict": "supported"}]},
        )
    )
    models = gateway(fake)
    result = AskAgent(models).run("Compare", [], Toolbox(), models.models[0], "high", pool=pool)
    [write] = [user(r) for r in fake.requests if writer(r)]
    [check] = [user(r) for r in fake.requests if is_sentence_checking(r)]
    for item in pool:
        line = f"[{item.ref}] (library · {item.title} · line 1) {item.context}"
        assert line in write.splitlines() and line in check.splitlines()
    [claim] = result.coverage["claims"]
    assert claim["evidenceHash"] == check_evidence_hash([1, 2, 3, 4], {i.ref: i for i in pool})


@pytest.mark.parametrize("persistent", [True, False])
def test_planner_overflow_reduces_glances_without_an_unsolicited_search(persistent):
    searches = []
    plans = []

    def rule(request):
        if is_planning(request):
            plans.append(user(request))
            if persistent or len(plans) == 1:
                raise overflow()

    fake = FakeProvider(agent_replies("Latest [23].", ANSWER), rule=rule)
    models = gateway(fake)
    result = AskAgent(models).run(
        "The question",
        [],
        Toolbox((lib(lambda q: searches.append(q) or []),)),
        models.models[0],
        "high",
        pool=cards(),
    )
    assert not searches
    assert len(plans) >= 2 and len(plans[1]) < len(plans[0])
    assert all("The question" in p and "Budget left" in p for p in plans)
    assert any("Planning reached" in note for note in result.notes) == persistent
    assert result.evidence[0].ref == 23


def test_irreducible_plan_never_triggers_the_generic_search_fallback():
    fake = FakeProvider(overflow())
    models = gateway(fake)
    with pytest.raises(ContextLengthError):
        AskAgent(models).run(
            "x" * 5000,
            [],
            Toolbox((lib(lambda q: pytest.fail(q)),)),
            models.models[0],
            "high",
        )
    assert len(fake.requests) == 1


def test_reactive_writer_learns_limit_keeps_transcript_and_freezes_evidence():
    target = model("custom", kind="compatible", dialect="always_thinks")
    history = [
        Turn("user", "Earlier goal"),
        Turn("assistant", "Earlier answer", target.ref, "R" * 9000),
    ]
    pool = cards()
    sent = []

    def reject_first_writer(request):
        if writer(request):
            sent.append(request)
            if len(sent) == 1:
                raise api_error(openai.BadRequestError, 400, "maximum input tokens is 5,000")

    fake = FakeProvider(
        agent_replies(
            "Seen [23]. Absent [1].",
            ANSWER,
            checked={"sentences": [{"n": 1, "verdict": "supported"}]},
        ),
        rule=reject_first_writer,
    )
    models = gateway(fake, target)
    agent = AskAgent(models)
    recording = trace.Trace()
    with trace.tracing(recording):
        result = agent.run("Compare", history, Toolbox(), target, "high", pool=pool)
    assert len(sent) == 2 and models.context_limits(target).input == 5000
    assert sent[0]["messages"][2]["reasoning_content"] == history[1].reasoning
    assert sent[1]["messages"][:-1] == sent[0]["messages"][:-1]
    assert pool[-1].context in user(sent[1]) and "Body 1." not in user(sent[1])
    assert result.content == "Seen [1]. Absent."
    assert result.evidence == [pool[-1]]
    first, second = result.coverage["claims"]
    assert first["refs"] == [23]
    assert first["evidenceHash"] == check_evidence_hash([23], {23: pool[-1]})
    assert second["verdict"] == "unchecked" and "unavailable" in second["reason"]
    [check] = [r for r in fake.requests if is_sentence_checking(r)]
    assert pool[-1].context in user(check) and "Body 1." not in user(check)
    assert sum("context window" in note for note in result.notes) == 1
    assert "compaction" in str(recording.out())
    assert pool[0].text == "Card 1" and pool[0].context.startswith("Body 1.")
    agent.run("Compare", history, Toolbox(), target, "high", pool=pool)
    assert len(sent) == 3 and sent[1]["messages"] == sent[2]["messages"]


def test_preflight_keeps_newly_gathered_evidence_and_omits_whole_older_cards(monkeypatch):
    pool = cards()
    new = passage("New report", "Current detail.")
    fake = FakeProvider(agent_replies("Current [24].", search("search_library", "details"), ANSWER))
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=3400))
    result = AskAgent(models).run(
        "Compare", [], Toolbox((lib(lambda _: [new]),)), models.models[0], "high", pool=pool
    )
    [prompt] = [user(r) for r in fake.requests if writer(r)]
    assert "What I did:" not in prompt and "omitted" in prompt
    assert "Body 1." not in prompt
    assert prompt.index("[23]") < prompt.index("[24]")
    assert pool[-1].context in prompt and result.evidence[0].ref == 24


def test_omissions_do_not_appear_as_an_empty_search(monkeypatch):
    pool = [replace(passage("Title", "Short", 9), context="文" * 5900)]
    fake = FakeProvider(agent_replies("No evidence.", ANSWER))
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=2400))
    AskAgent(models).run("Read", [], Toolbox(), models.models[0], "low", pool=pool)
    [prompt] = [user(r) for r in fake.requests if writer(r)]
    assert "no passages fit" in prompt and "nothing relevant" not in prompt
    assert "Short" not in prompt and "文" not in prompt


def test_no_retry_after_first_stream_chunk():
    class Interrupted(FakeProvider):
        def create(self, **request):
            chunks = super().create(**request)
            if writer(request):
                yield next(chunks)
                raise api_error(openai.BadRequestError, 400, "maximum input tokens is 2,500")
            yield from chunks

    fake = Interrupted(agent_replies("Visible text.", ANSWER))
    models = gateway(fake)
    events = []
    result = AskAgent(models).run(
        "Read", [], Toolbox(), models.models[0], "high", pool=cards(), events=events.append
    )
    assert result.error
    assert [event["text"] for event in events if event["type"] == "text"] == ["Visible"]
    assert sum(writer(r) for r in fake.requests) == 1


def test_truncated_writer_keeps_text_and_reports_its_limit():
    fake = FakeProvider(agent_replies({"content": "Partial answer", "finish": "length"}, ANSWER))
    chosen = gateway(fake)
    result = AskAgent(chosen).run("Why?", [], Toolbox(), chosen.models[0], "high")
    assert result.content == "Partial answer"
    assert any("output limit" in note for note in result.notes)


def test_checks_isolate_checklist_then_split_identical_sentences_by_position():
    prompts = []

    def check(request):
        prompts.append(user(request))
        if len(prompts) <= 2:
            raise overflow()
        return json.dumps(
            {
                "sentences": [
                    {"n": 1, "verdict": "supported" if len(prompts) == 3 else "inference"},
                    {"n": 2, "verdict": "not"},
                ]
            }
        )

    fake = FakeProvider(check)
    chosen = gateway(fake)
    notes = []
    checked = AskAgent(chosen).check_claim_records(
        chosen.models[0],
        "Compare",
        "Same [1]. Same [1].",
        {1: passage("Title", "Same", 1)},
        checklist=["Required item"],
        notes=notes,
    )
    assert len(prompts) == 4
    assert ["Whole answer:" in p for p in prompts] == [True, False, False, False]
    assert "(2) Same" in prompts[1] and prompts[2] == prompts[3]
    assert [(v.n, v.verdict) for v in checked.sentences] == [(1, "supported"), (2, "inference")]
    assert not checked.checklist and any("checklist" in note for note in notes)
    claims = checked._coverage["claims"]
    assert claims[0]["start"] < claims[1]["start"]


def test_preflight_bisects_exact_evidence_and_leaves_indivisible_claim_unchecked(monkeypatch):
    fake = FakeProvider(json.dumps({"sentences": [{"n": 1, "verdict": "supported"}]}))
    chosen = gateway(fake)
    monkeypatch.setattr(chosen, "context_limits", lambda _: ContextLimits(input=2400))
    items = {
        1: replace(passage("Large", "Card", 1), context="文" * 4000),
        2: passage("Small", "Small passage.", 2),
    }
    agent = AskAgent(chosen)
    checked = agent.check_claim_records(chosen.models[0], "Question", "Big [1]. Small [2].", items)
    assert len(fake.requests) == 1 and "Small passage." in user(fake.requests[0])
    first, second = checked._coverage["claims"]
    assert first["reason"] == "Could not check: exceeded this model's context window"
    assert first["verdict"] == "unchecked" and second["verdict"] == "supported"
    with pytest.raises(ContextLengthError):
        agent.check_claim_records(
            chosen.models[0], "Question", "Big [1].", items, raise_model_error=True
        )


def test_recheck_of_moved_claims_keeps_the_new_heading_after_a_split():
    claims = "It decreased beta [1]. It reduced pain [1]."
    draft = f"# Study\n## Drug A\n{claims}\n\n## Drug B\nStable [1]."
    revised = f"# Study\n## Drug A\n\n## Drug B\nStable [1].\n\n{claims}"
    evidence = {1: passage("Results", "Both changes occurred only for A.", 1)}
    prompts = []

    def judge(request):
        body = user(request).split("Answer, by sentence:\n")[1]
        prompts.append(body)
        if len(prompts) == 1:
            assert body == (
                "(1) # Study\n(2) ## Drug A\n(3) It decreased beta [1].\n"
                "(4) It reduced pain [1].\n(5) ## Drug B\n(6) Stable [1]."
            )
            return {"sentences": [
                {"n": n, "verdict": "nonfactual" if n in {1, 2, 5} else "supported"}
                for n in range(1, 7)
            ]}
        if "(2)" in body:
            raise overflow()
        verdict = "not" if "## Drug B" in body else "supported"
        return {"sentences": [{"n": 1, "verdict": verdict}]}

    models = gateway(FakeProvider(agent_replies("unused", checked=judge)))
    agent, target = AskAgent(models), models.models[0]
    _, prior, _, _ = agent.check_sentences(target, "Compare", draft, evidence)
    marked, result, _, _ = agent.check_sentences(
        target, "Compare", revised, evidence, prior=prior,
    )
    note = "Context (for reference only, do not return a verdict): "
    headings = f"{note}# Study\n{note}## Drug B\n"
    assert prompts[1:] == [
        headings + "(1) It decreased beta [1].\n(2) It reduced pain [1].",
        headings + "(1) It decreased beta [1].",
        headings + f"{note}It decreased beta [1].\n(1) It reduced pain [1].",
    ]
    assert result._coverage["status"] == "complete"
    assert marked.endswith("It decreased beta [?]. It reduced pain [?].")


def test_parallel_overflow_splits_wait_for_both_batches_then_spend_in_source_order():
    caller, both_started, second_finished = get_ident(), Barrier(2), Event()
    splits = []

    def check(request):
        prompt = user(request)
        if "(2)" in prompt:
            assert get_ident() != caller
            both_started.wait(timeout=5)
            if "One [1]" in prompt:
                assert second_finished.wait(timeout=5)
            else:
                second_finished.set()
            raise overflow()
        assert get_ident() == caller
        splits.append(prompt.split("(1) ")[1])
        return json.dumps({"sentences": [{"n": 1, "verdict": "supported"}]})

    fake = FakeProvider(check)
    models = gateway(fake)
    budget = RunBudget(0, 0, 5, 5)
    result = AskAgent(BudgetedGateway(models, budget)).check_claim_records(
        models.models[0], "Compare", "One [1]. Two [1]. Three [1]. Four [1].",
        {1: passage("Trial", "Results", 1)}, limit=2, parallel=True,
    )
    assert len(fake.requests) == budget.model_calls == 5
    assert splits == ["One [1].", "Two [1].", "Three [1]."]
    assert [v.n for v in result.sentences] == [1, 2, 3] and result._coverage["unchecked"] == 1


def test_checker_never_retries_repair_overflow_or_spends_missing_calls():
    for error in (overflow(repair=True), overflow()):
        fake = FakeProvider(error)
        models = gateway(fake)
        limit = RunBudget(0, 0, 1, 1)
        check = AskAgent(BudgetedGateway(models, limit)).check_claim_records(
            models.models[0],
            "Question",
            "One [1]. Two [1].",
            {1: passage("Paper", "X", 1)},
        )
        assert check._coverage["unchecked"] == 2
        assert len(fake.requests) == limit.model_calls == 1


def test_research_frame_uses_the_same_fitted_transcript(monkeypatch):
    fake = FakeProvider(agent_replies(
        "Done.", ANSWER,
        framed={"sub_questions": [{"text": "Which result?", "query": "result"}]},
    ))
    chosen = model("custom", kind="compatible", dialect="always_thinks")
    models = gateway(fake, chosen)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=8000))
    history = [
        Turn("user", "Original purpose"),
        Turn("assistant", "Prior result", chosen.ref, "hidden" * 6000),
        Turn("user", "New constraint"),
        Turn("assistant", "Latest answer", chosen.ref, "intact"),
    ]
    result = AskAgent(models).run(
        "Research this.", history, Toolbox(), chosen, "high", skill=RESEARCH
    )
    assert result.content == "Done."
    frame, plan, write = [r for r in fake.requests if is_framing(r) or is_planning(r) or writer(r)]
    assert frame["messages"][:-1] == plan["messages"][:-1] == write["messages"][:-1]
    assert frame["messages"][0] == {"role": "system", "content": CORE_SYSTEM}
    assert "reasoning_content" not in frame["messages"][2]
    assert frame["messages"][4]["reasoning_content"] == "intact"
    assert [m["content"] for m in frame["messages"][1:-1]] == [turn.content for turn in history]
    task, schema = user(frame).split("JSON schema:\n")
    assert task.index("You are the framing step") < task.index("Latest message:\nResearch this.")
    assert json.loads(schema) == Frame.model_json_schema()


def test_small_evidence_pool_leaves_more_than_half_the_window_for_conversation(monkeypatch):
    fake = FakeProvider(agent_replies("Done.", ANSWER))
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=20_000))
    history = [
        turn for n in range(10)
        for turn in (Turn("user", str(n)), Turn("assistant", "detail " * 700))
    ]
    # Roughly 12k of a 17.5k usable window. The evidence and both stage tails fit.
    result = AskAgent(models).run(
        "Summarize", history, Toolbox(), models.models[0], "high",
        pool=[passage("Report", "A short conclusion.", 1)],
    )
    plan, write = fake.requests[:2]
    assert plan["messages"][:-1] == write["messages"][:-1]
    assert [m["content"] for m in plan["messages"][1:-1]] == [turn.content for turn in history]
    assert not any("compacted" in note for note in result.notes)


@pytest.mark.parametrize("stage", [is_framing, is_planning, writer])
def test_smaller_learned_window_refits_the_shared_history_before_emission(stage):
    attempts = []

    def reject_first(request):
        if stage(request):
            attempts.append(request)
            if len(attempts) == 1:
                raise api_error(openai.BadRequestError, 400, "maximum input tokens is 8,000")

    fake = FakeProvider(agent_replies(
        "Done.", ANSWER, framed={"sub_questions": [{"text": "Results?", "query": "result"}]},
    ), rule=reject_first)
    chosen = model("custom", kind="compatible", dialect="reasoning_effort")
    models = gateway(fake, chosen)
    history = [
        turn for n in range(9)
        for turn in (Turn("user", f"Question {n}"), Turn("assistant", f"Answer {n} " + "a" * 4800))
    ]
    history += [Turn("user", "Correction"), Turn("assistant", STOPPED_MARKER)]
    result = AskAgent(models).run(
        "Continue", history, Toolbox(), chosen, "high",
        skill=RESEARCH if stage is is_framing else None,
    )
    original, retry = attempts
    assert models.context_limits(chosen).input == 8000
    assert original["messages"][2]["content"] == history[1].content
    assert len(retry["messages"][2]["content"]) <= 400
    assert retry["messages"][-5:-1] == original["messages"][-5:-1]
    assert retry["messages"][1:-1:2] == original["messages"][1:-1:2]
    accepted = [r for r in fake.requests if writer(r)][-1]
    assert accepted["messages"][:-1] == retry["messages"][:-1]
    assert result.content == "Done." and any("compacted" in note for note in result.notes)


def test_grade_partition_restores_local_ordinals_in_input_order(monkeypatch):
    batches = []

    def grade(request):
        rows = user(request).split("Results:\n")[1].splitlines()
        indices = [int(row.split("] ")[1].split(":")[0]) for row in rows]
        assert rows[0].startswith("[1] ")
        batches.append(indices)
        return json.dumps({"keep": [1], "sufficient": True})

    fake = FakeProvider(grade)
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=1400))
    items = [passage(str(i), "字" * 300) for i in range(8)]
    kept, sufficient = AskAgent(models).grade_round(
        models.models[0],
        "Question",
        [(lib(lambda _: []), "query", items)],
        Notes(),
    )
    assert sufficient and len(batches) > 1
    assert [n for batch in batches for n in batch] == list(range(len(items)))
    assert list(kept.items()) == [(id(items[batch[0]]), ("", "")) for batch in batches]


def test_overflow_grading_preserves_original_indices_and_stops_early_only_when_complete():
    calls = []

    def grade(request):
        calls.append(user(request))
        if len(calls) == 1:
            raise overflow()
        if len(calls) == 3:
            raise ModelError("unavailable")
        return json.dumps({"keep": [1], "sufficient": True})

    fake = FakeProvider(grade)
    models = gateway(fake)
    items = [passage(str(i), "文" * 290) for i in range(10)]
    notes = []
    kept, sufficient = AskAgent(models).grade_round(
        models.models[0],
        "Question",
        [(lib(lambda _: []), "query", items)],
        Notes(),
        notes=notes,
    )
    assert len(calls) == 3 and len(calls[1]) < len(calls[0])
    assert "[1] 0:" in calls[1] and "[1] 0:" not in calls[2]
    assert list(kept) == [id(items[0])] and not sufficient and notes


def test_rediscovery_beyond_the_tail_reuses_the_original_ref_and_high_water_mark():
    pool = [passage(f"Report {ref}", f"Fact {ref}.", ref) for ref in range(1, 64)]
    fake = FakeProvider(
        agent_replies("Old [1]. New [81].", search("search_library", "old and new"), ANSWER)
    )
    models = gateway(fake)
    tools = Toolbox((lib(lambda _: [replace(pool[0], ref=None), passage("New", "New.")]),))
    result = AskAgent(models).run(
        "Compare", [], tools, models.models[0], "high", pool=pool, numbered=80
    )
    assert [item.ref for item in result.evidence] == [1, 81]
    assert result.evidence[0] is pool[0]
    [plan, second] = [user(r) for r in fake.requests if is_planning(r)]
    assert "[1] library" not in plan and "[1] library" in second


def test_lookup_grants_only_the_judged_marker_and_uses_the_canonical_snapshot(monkeypatch):
    pool = cards()
    pool[0] = replace(pool[0], context="Exact supporting statement. " + "e" * 4000)
    fake = FakeProvider(
        agent_replies(
            "Hidden [1]. Separate claim [?].",
            ANSWER,
            checked={"sentences": [{"n": 1, "verdict": "unsourced"}]},
            lookups={"claims": [{"claim": 1, "supports": [1]}]},
        )
    )
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=3400))
    tools = Toolbox((lib(lambda _: [replace(pool[0], context="Changed", ref=None)]),))
    result = AskAgent(models).run("Explain", [], tools, models.models[0], "high", pool=pool)
    [lookup] = [user(r) for r in fake.requests if is_looking_up(r)]
    assert pool[0].context in lookup and "Changed" not in lookup
    assert result.content == "Hidden. Separate claim [1]."
    assert result.evidence == [pool[0]]


@pytest.mark.parametrize("case", ["history", "no_history", "no_budget", "failed_recheck"])
def test_revision_keeps_checked_draft_when_continuation_or_recheck_cannot_fit(case):
    attempts = []
    checks = []

    def rule(request):
        if is_revising(request):
            attempts.append(request)
            if len(attempts) == 1 and case != "failed_recheck":
                raise overflow()
        if is_sentence_checking(request):
            checks.append(request)
            if case == "failed_recheck" and len(checks) > 1:
                raise overflow()

    revised = CHECKED_ANSWER + " Revised [1]."
    fake = FakeProvider(
        agent_replies(
            CHECKED_ANSWER,
            ANSWER,
            checked=method_check(
                (True, False, True), [{"n": n, "verdict": "supported"} for n in range(1, 4)]
            ),
            revised=revised,
        ),
        rule=rule,
    )
    models = gateway(fake)
    history = [Turn("user", "x" * 25000), Turn("assistant", "Prior")] if case == "history" else []
    result = AskAgent(models).run(
        "Compare",
        history,
        Toolbox(),
        models.models[0],
        "high",
        pool=[passage("Title", "Details", 1)],
        skill=COMPARE,
        budget=Budget(total_calls=4 if case == "no_budget" else 15),
    )
    assert result.content == CHECKED_ANSWER
    assert any("Kept the" in note for note in result.notes)
    assert len(attempts) == (0 if case == "no_budget" else 1)
    if attempts:
        [draft] = [r for r in fake.requests if writer(r)]
        assert attempts[0]["messages"][:-2] == draft["messages"]


def test_revision_can_cross_the_soft_cap_when_the_model_has_no_known_limit():
    fake = FakeProvider("Revised.")
    models = gateway(fake)
    chosen = models.models[0]
    # The original request fits. Adding the draft crosses the default soft limit.
    turns = [Turn("user", "a" * ((SOFT_INPUT_TOKENS - 1000) * 4))]
    draft = Turn("assistant", "b" * 5000)
    result = AskAgent(models)._revise(
        chosen, turns, draft, [("Clarity", "Explain it")], [], [], lambda _: None,
        effort="high", cache_key=None, accounting=None, stopping=lambda: False,
    )
    assert result and result.text == "Revised."
    [request] = fake.requests
    assert request["messages"][1]["content"] == turns[0].content
    assert request["messages"][2]["content"] == draft.content


def exchanges(count):
    now = utc_now()
    return [
        SessionMessage(
            id=f"{role}{n}",
            role=role,
            content=f"{role} message {n}",
            created_at=now + timedelta(seconds=2 * n + (role == "assistant")),
            citations_json="[]",
            context_json="{}",
        )
        for n in range(count)
        for role in ("user", "assistant")
    ]


def test_excerpts_keep_whole_citation_groups_including_disputes():
    answer = "Some reply [4][12][!8] " * 15 + "Closing."
    for size in range(112, 230):
        result = _history_excerpt(answer, size)
        assert len(result) <= size
        assert result.startswith("Some reply") and result.endswith("Closing.")
        rest = result.replace("[4][12][!8]", "")
        assert "[" not in rest and "]" not in rest


def test_a_current_brief_never_removes_covered_exchanges(tmp_path):
    fake = FakeProvider(agent_replies("Answer.", ANSWER))
    messages = exchanges(8)
    expected = [{"role": m.role, "content": m.content} for m in messages]
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        service = client.app.state.knowledge_service
        with service.sessions.begin() as db:
            row = db.get(KnowledgeSession, session_id)
            row.messages.extend(messages)
            row.brief_json = brief.dump(brief.Stored(
                brief.Brief(goal="Keep the thread"), through=messages[-1].id,
            ))
        ask(client, session_id, content="Now what?")
    plan, write = [r for r in fake.requests if is_planning(r) or writer(r)]
    for request in (plan, write):
        assert request["messages"][1:-1] == expected
        assert "Keep the thread" in user(request)


@pytest.mark.parametrize("tight", [False, True])
def test_twenty_exchanges_keep_every_question_and_latest_answer(monkeypatch, tight):
    messages = exchanges(20)
    for message in messages[1::2]:
        message.content += " " + "detail " * 280 + "Conclusion."
    history = conversation_history(messages)
    fake = FakeProvider(agent_replies("Answer.", ANSWER))
    models = gateway(fake)
    if tight:
        monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=12_000))
    result = AskAgent(models).run("Continue", history, Toolbox(), models.models[0], "high")
    plan, write = fake.requests[:2]
    assert is_planning(plan) and writer(write)
    assert plan["messages"][:-1] == write["messages"][:-1]
    sent = plan["messages"][1:-1]
    assert [m["role"] for m in sent] == ["user", "assistant"] * 20
    contents = [m["content"] for m in sent]
    original = [m.content for m in messages]
    assert contents[::2] == original[::2] and contents[-2:] == original[-2:]
    if tight:
        assert contents[1].startswith("assistant message 0 ")
        assert contents[1].endswith("Conclusion.")
        assert "…" in contents[1] and len(contents[1]) <= 400
        assert any("compacted" in note for note in result.notes)
    else:
        assert contents == original
        assert not any("compacted" in note for note in result.notes)


def test_keeper_shrinks_one_exchange_only_and_keeps_failure_cursor():
    previous = brief.Stored(brief.Brief(goal="Keep this"), edited=["goal"], through="previous")
    for succeed in (True, False):
        fake = FakeProvider(overflow(), "{}" if succeed else overflow())
        models = gateway(fake)
        result = brief.BriefKeeper(models).update(
            models.models[0],
            previous,
            "Q" * 1500,
            "A" * 6500,
            set(),
            supported_claims=["C" * 5000],
            answered_id="next",
        )
        assert len(fake.requests) == 2
        assert len(user(fake.requests[1])) < len(user(fake.requests[0]))
        assert result.brief == previous.brief and result.edited == ["goal"]
        if succeed:
            assert result.through == "next" and result.partial == ["next"] and not result.error
        else:
            assert result.through == "previous" and result.error and result.gaps == ["next"]
        assert brief.load(brief.dump(result)) == result


def test_brief_waits_for_the_published_reply_and_keeps_stopped_constraints(tmp_path):
    fake = FakeProvider(agent_replies("unused", brief={"goal": "Compare options"}))
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        service = client.app.state.knowledge_service
        messages = exchanges(3)
        first, second, question, answer = messages[0], messages[2], messages[4], messages[5]
        first.content = "排除信用卡业务"
        second.content = "用中文表格比较"
        first.context_json = second.context_json = '{"interrupted":"stopped"}'
        question.content = "另外加上坏账率"
        answer.context_json = '{"pending_approval":{"id":"card"}}'
        answer.content = "Private approval title"
        with service.sessions.begin() as db:
            row = db.get(KnowledgeSession, session_id)
            row.messages.extend([first, second, question, answer])
        assert service.refresh_brief(session_id).through_message_id is None
        assert not any(is_keeping_brief(r) for r in fake.requests)
        with service.sessions.begin() as db:
            published = db.get(SessionMessage, answer.id)
            published.context_json = "{}"
            published.content = "已按要求比较。"
        assert service.refresh_brief(session_id).through_message_id == answer.id
        [kept] = [user(r) for r in fake.requests if is_keeping_brief(r)]
        assert "排除信用卡业务\n\n用中文表格比较\n\n另外加上坏账率" in kept
        assert "已按要求比较。" in kept and "Private approval title" not in kept


def test_middle_brief_failure_is_retried_before_a_later_exchange(tmp_path):
    calls = []

    def keeper(request):
        assert is_keeping_brief(request)
        calls.append(user(request))
        if len(calls) == 1:
            raise ModelError("transient failure")
        return json.dumps({"goal": "Continue"})

    fake = FakeProvider(keeper)
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        service = client.app.state.knowledge_service
        with service.sessions.begin() as db:
            row = db.get(KnowledgeSession, session_id)
            row.messages.extend(exchanges(3))
            row.brief_json = brief.dump(
                brief.Stored(brief.Brief(goal="Goal"), through="assistant0")
            )
        assert service.refresh_brief(session_id).error
        with service.sessions() as db:
            stored = brief.load(db.get(KnowledgeSession, session_id).brief_json)
        assert stored.through == "assistant0" and stored.gaps == ["assistant1"]
        # A delayed maintenance call cannot overwrite a concurrent coverage edit.
        stale = replace(stored, gaps=[])
        service._save_brief(session_id, replace(stale, through="assistant2"), expect=stale)
        assert service.brief(session_id).through_message_id == "assistant0"
        service._catch_up_brief(session_id)
        assert service.brief(session_id).through_message_id == "assistant1"
        assert service.refresh_brief(session_id).through_message_id == "assistant2"
        assert "user message 1" in calls[0] and "user message 1" in calls[1]
        assert "user message 2" in calls[2]


@pytest.mark.parametrize("mismatch", [False, True])
def test_lookup_interns_all_leads_and_only_certifies_the_judged_snapshot(mismatch):
    source = passage("Shared source", "Shared card")
    snapshots = iter(["First passage.", "Incompatible passage."])
    tools = Toolbox((lib(lambda _: [replace(source, context=next(snapshots))]),))
    fake = FakeProvider(
        json.dumps(
            {
                "claims": [
                    {"claim": 1, "supports": [1]},
                    {"claim": 2, "supports": [1]},
                ]
            }
        )
    )
    models = gateway(fake)
    original = "The region was dry [?]. Pollution was low [?]."
    coverage = {"claims": [{"verdict": "unsourced"}, {"verdict": "unsourced"}]}
    adopted = []

    def adopt(item):
        adopted.append(item)
        return replace(item, ref=7, context="Changed" if mismatch else item.context)

    text = AskAgent(models).look_up(
        models.models[0],
        original,
        tools,
        adopt,
        [],
        [],
        lambda _: None,
        coverage=coverage,
        known={},
    )
    [request] = fake.requests
    assert user(request).count("First passage.") == 2
    assert "Incompatible passage." not in user(request)
    assert len(adopted) == 2 and adopted[0] is adopted[1]
    if mismatch:
        assert text == original
        assert coverage["claims"] == [{"verdict": "unsourced"}] * 2
    else:
        assert text == original.replace("[?]", "[7]")
        for claim in coverage["claims"]:
            assert claim["verdict"] == "supported" and claim["refs"] == [7]
            assert claim["evidenceHash"] == check_evidence_hash([7], {7: adopted[0]})


def test_lookup_does_not_search_the_web_after_the_last_local_judgment():
    fake = FakeProvider('{"claims":[]}')
    models = gateway(fake)
    budget = RunBudget(2, 0, 1, 1)
    tools = Toolbox((lib(lambda _: [passage("Local", "Unrelated")]), web(pytest.fail)))
    text = "The region was dry [?]."
    result = AskAgent(BudgetedGateway(models, budget)).look_up(
        models.models[0],
        text,
        tools,
        pytest.fail,
        [],
        [],
        lambda _: None,
        admit_search=budget.admit_search,
    )
    assert result == text and budget.model_calls == budget.searches == 1


def test_planning_spends_the_last_grading_slot_without_launching_a_search():
    fake = FakeProvider(agent_replies("Answer.", search("search_library", "query")))
    models = gateway(fake)
    result = AskAgent(models).run(
        "Help", [], Toolbox((lib(pytest.fail),)), models.models[0], "high", budget=Budget(calls=1)
    )
    assert result.content == "Answer."
    assert result.budget_usage["used"]["searches"] == 0
    assert any(writer(r) for r in fake.requests)


@pytest.mark.parametrize("failed_first", [False, True])
def test_split_research_exhaustion_keeps_only_graded_rows_and_reserves_writing(failed_first):
    attempts = []

    def grade(request):
        attempts.append(user(request))
        if len(attempts) == 1:
            raise overflow()
        return json.dumps({"keep": [{"n": 1, "serves": "q1", "says": "First."}]})

    frame = {"sub_questions": [{"text": "Which result?", "query": "result"}]}
    fake = FakeProvider(agent_replies("Done.", ANSWER, framed=frame, kept=grade))
    models = gateway(fake)
    items = [passage(f"Title {i}", "文" * 290) for i in range(10)]
    calls = 2 if failed_first else 3
    result = AskAgent(models).run(
        "Explain",
        [],
        Toolbox((lib(lambda _: items), web(pytest.fail))),
        models.models[0],
        "high",
        skill=RESEARCH,
        budget=Budget(calls=calls),
    )
    assert result.content == "Done." and result.error is None
    assert len(attempts) == calls - 1 and result.budget_usage["used"]["gatheringCalls"] == calls
    assert result.budget_usage["used"]["searches"] == 1
    assert any("could not be graded" in note for note in result.notes)
    [prompt] = [user(r) for r in fake.requests if writer(r)]
    assert ("Title 0" in prompt) == (not failed_first)
    assert "Title 1" not in prompt
    if not failed_first:
        assert len(attempts[-1]) < len(attempts[0])
        assert [item.title for item in result.work.findings] == ["Title 0"]


@pytest.mark.parametrize("revision", ["A rewrite [99].", "A rewrite [1]."])
def test_unchecked_rewrite_retains_draft_verdict_reasoning_and_support_note(revision):
    def check(request):
        if "A rewrite" in user(request):
            return {"sentences": []}
        return {
            "sentences": [{"n": 1, "verdict": "partly", "missing": "Only half."}],
            "checklist": [
                {"item": 1, "passed": True},
                {"item": 2, "passed": False, "why": "Gap"},
                {"item": 2, "passed": True},
                {"item": 3, "passed": True},
                {"item": 0, "passed": True},
                {"item": 4, "passed": False},
            ],
        }

    fake = FakeProvider(
        agent_replies(
            {"content": "A draft [1].", "reasoning": "Draft reasoning"},
            ANSWER,
            checked=check,
            revised={"content": revision, "reasoning": "Revision reasoning"},
        )
    )
    target = model("custom", kind="compatible", dialect="always_thinks")
    result = AskAgent(gateway(fake, target)).run(
        "Explain",
        [],
        Toolbox(),
        target,
        "high",
        pool=[passage("Title", "Body", 1)],
        skill=COMPARE,
    )
    assert result.content == "A draft [p:1]." and result.checked
    assert result.completion.reasoning == "Draft reasoning"
    assert result.coverage["status"] == "complete" and not result.coverage["unchecked"]
    assert result.support_notes == ("Only half.",)
    assert any("Kept the draft" in n for n in result.notes)
    assert [(s.tool, s.found) for s in result.steps] == [("check", 2), ("revise", 0)]
    assert sum(is_revising(r) for r in fake.requests) == 1


def test_checker_binds_each_measured_and_sent_batch_to_its_own_sources():
    measured, sent = [], []
    fake = FakeProvider('{"sentences":[{"n":1,"verdict":"supported"}]}')
    models = gateway(fake)

    class ScopedGateway:
        def __init__(self, refs=()):
            self.refs = tuple(refs)

        def for_refs(self, refs):
            return ScopedGateway(refs)

        def context_limits(self, _):
            return ContextLimits(input=1600)

        def measure(self, *args, **kwargs):
            measured.append(self.refs)
            return Cost(input=1000 * len(self.refs), reserve=0)

        def complete_json(self, *args, **kwargs):
            sent.append(self.refs)
            return models.complete_json(*args, **kwargs)

    checked = AskAgent(ScopedGateway()).check_claim_records(
        models.models[0],
        "Compare",
        "One [1]. Two [2].",
        {i: passage(str(i), "Text.", i) for i in (1, 2)},
    )
    assert measured == [(1, 2), (1,), (2,)] and sent == [(1,), (2,)]
    assert checked._coverage["status"] == "complete"


def test_projected_output_snapshot_invalidates_reuse_beyond_ask_excerpt():
    anchor = SimpleNamespace(source_id="source", source_revision_id="revision", block_id="block")
    original = replace(passage("Title", "x" * 900 + "true", 1), payload=anchor)
    changed = replace(original, text="x" * 900 + "false")
    assert original.key == changed.key
    assert check_evidence_hash([1], {1: original}) == check_evidence_hash([1], {1: changed})

    def snapshot(item):
        return item.context or item.text

    fake = FakeProvider(
        '{"sentences":[{"n":1,"verdict":"supported"}]}',
        '{"sentences":[{"n":1,"verdict":"not"}]}',
    )
    models = gateway(fake)
    checker, target = AskAgent(models), models.models[0]
    text = "A claim [1]."
    [prior] = check_projected_parts(
        checker, target, "report", [text], {1: original}, limit=10, snapshot=snapshot
    )
    assert all("has_unsourced" not in row for row in prior.values())
    for item in (original, changed):
        active = check_part(
            checker,
            target,
            "Check",
            text,
            {1: item},
            limit=10,
            prior=prior,
            snapshot=snapshot,
        )
        [claim] = active.values()
        assert claim["evidenceHash"] == check_evidence_hash([1], {1: item}, snapshot=snapshot)
        assert claim["verdict"] == ("supported" if item is original else "unsupported")
    assert len(fake.requests) == 2


def test_large_newest_card_does_not_displace_a_smaller_usable_passage(monkeypatch):
    pool = [
        passage("Small", "An older fact.", 1),
        replace(passage("Large", "Too big", 2), context="文" * 5000),
    ]
    fake = FakeProvider(agent_replies("The fact [1].", ANSWER))
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=2400))
    result = AskAgent(models).run("Explain", [], Toolbox(), models.models[0], "high", pool=pool)
    [prompt] = [user(r) for r in fake.requests if writer(r)]
    assert "An older fact." in prompt and "文" not in prompt
    assert result.evidence == pool[:1] and result.content == "The fact [1]."


@pytest.mark.parametrize("oversized", [True, False])
def test_followups_keep_recent_citations_even_outside_the_pool_tail(monkeypatch, oversized):
    pool = [passage(f"Card {n}", f"Body {n}.", n) for n in range(1, 64)]
    if oversized:
        pool[0] = replace(pool[0], context="文" * 5000)
    # Newer cards compete with references used in both prior answers.
    pool[2:] = [replace(item, context=str(item.ref) + "字" * 620) for item in pool[2:]]
    history = [
        Turn("user", "First?"), Turn("assistant", "The latter [2]."),
        Turn("user", "Next?"), Turn("assistant", "The former [1]."),
    ]
    fake = FakeProvider(agent_replies("Former [1]. Latter [2].", ANSWER))
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=2400))
    result = AskAgent(models).run(
        "Compare the two.", history, Toolbox(), models.models[0], "high", pool=pool
    )
    [request] = [r for r in fake.requests if writer(r)]
    assert request["messages"][-2]["content"] == "The former [1]."
    assert "Body 2." in user(request)
    assert any("context window" in n for n in result.notes)
    assert not result.rework and any(is_sentence_checking(r) for r in fake.requests)
    if oversized:
        assert result.evidence == pool[1:2] and result.content == "Former. Latter [1]."
    else:
        assert result.evidence == pool[:2] and result.content == "Former [1]. Latter [2]."


@pytest.mark.parametrize("oversized", [False, True])
def test_brief_pins_older_evidence_and_hides_conclusions_missing_support(monkeypatch, oversized):
    pool = [passage(f"Report {n}", "字" * 620, n) for n in range(1, 66)]
    pool[0] = replace(
        pool[0],
        text="Pin this.",
        context="字" * 5000 if oversized else None,
    )
    pool[1] = replace(pool[1], text="Second source.")
    rendered = (
        "Constraints:\n- Keep this constraint\nSettled:\n- Both sources agree [1][2]\n"
        "- A separate finding [2]\nOpen:\n- What changed?"
    )
    fake = FakeProvider(agent_replies("Done.", ANSWER))
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=2400))
    AskAgent(models).run(
        "Continue", [], Toolbox(), models.models[0], "high", pool=pool, brief=rendered,
    )
    [prompt] = [user(r) for r in fake.requests if writer(r)]
    assert "Second source." in prompt and "Settled:\n" in prompt
    assert "- A separate finding [2]" in prompt
    assert "Keep this constraint" in prompt and "What changed?" in prompt
    if oversized:
        assert "Both sources agree" not in prompt and "[1]" not in prompt
    else:
        assert "Pin this." in prompt and "Both sources agree [1][2]" in prompt


def test_writer_retry_does_not_claim_dropped_orientation():
    item = passage("Report", "Original material.")
    match = KeyResultMatch("key", "Orientation. " * 500, ((item,),))
    tools = Toolbox((replace(lib(lambda _: [item]), key_results=lambda _: [match]),))
    writers = []

    def reject_first(request):
        if writer(request):
            writers.append(user(request))
            if len(writers) == 1:
                raise overflow()

    fake = FakeProvider(agent_replies("Report [1]."), rule=reject_first)
    models = gateway(fake)
    result = AskAgent(models).run("Explain", [], tools, models.models[0], "high")
    assert len(writers) == 2 and "Orientation." in writers[0] and "Orientation." not in writers[1]
    assert "Original material." in writers[1] and result.evidence[0].key == item.key
    assert result.key_results_used == []


@pytest.mark.parametrize("legacy", [False, True])
def test_clipped_reasoning_never_replays_but_the_entire_visible_exchange_does(legacy):
    target = model("custom", kind="compatible", dialect="always_thinks")
    messages = exchanges(1)
    answer = "Opening. " + "A" * 7000 + " Closing."
    messages[-1].content = answer
    context = {"model": target.ref}
    if legacy:
        context["reasoning"] = "secret" * (MAX_KEPT_REASONING // 6)
    else:
        context.update(reasoning="secret", reasoningClipped=True)
    messages[-1].context_json = json.dumps(context)
    history = conversation_history(messages)
    fake = FakeProvider(agent_replies("Summary.", {"action": "answer", "quote": "Opening."}))
    result = AskAgent(gateway(fake, target)).run("Rewrite", history, Toolbox(), target, "high")
    assert result.content == "Summary." and not result.rework
    plan, write = fake.requests[:2]
    assert is_planning(plan) and writer(write)
    for request in (plan, write):
        assert "secret" not in str(request)
        assert request["messages"][1:-1] == [
            {"role": "user", "content": "user message 0"},
            {"role": "assistant", "content": answer},
        ]
        assert answer not in user(request)
    assert any(is_sentence_checking(r) for r in fake.requests)


def test_overlong_reasoning_is_marked_in_storage_and_never_sent_natively(tmp_path):
    fake = FakeProvider(
        agent_replies(
            {"content": "An earlier reply.", "reasoning": "x" * (MAX_KEPT_REASONING + 1)},
            ANSWER,
        )
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        service = client.app.state.knowledge_service
        target = model("custom", kind="compatible", dialect="always_thinks")
        service.models = gateway(fake, target)
        message = ask(client, session_id)["assistantMessage"]
        with service.sessions() as db:
            context = json.loads(db.get(SessionMessage, message["id"]).context_json)
        assert context["reasoning"] is None and context["reasoningClipped"] is True
        fake.requests.clear()
        ask(client, session_id, content="Continue")
    [plan] = [r for r in fake.requests if is_planning(r)]
    assert plan["messages"][-2] == {"role": "assistant", "content": "An earlier reply."}


def test_brief_settles_only_matching_claim_and_pool_refs_with_their_origin():
    def conclusion(text, *refs, origin=None):
        return brief.SettledItem(text=text, by="sources", refs=list(refs), message_id=origin)

    previous = brief.Stored(brief.Brief(settled=[conclusion("Earlier", 1, origin="old")]))
    verified = [("Later [1].", (37,)), ("Other [2].", (1,))]
    for refs in [(1,), (37, 1), (37, 99)]:
        proposed = brief.Brief(settled=[conclusion("Later", *refs)])
        checked = brief.merge(previous, proposed, {1, 37}, supported_claims=verified)
        assert not checked.settled and checked.open == ["Later"]
    proposed = brief.Brief(settled=[conclusion("Earlier", 1), conclusion("Later", 37)])
    merged = brief.merge(previous, proposed, {1, 37}, supported_claims=verified, answered_id="new")
    assert merged.settled == [
        conclusion("Earlier", 1, origin="old"),
        conclusion("Later", 37, origin="new"),
    ]
    changed = brief.merge(
        previous,
        brief.Brief(settled=[conclusion("Earlier", 37)]),
        {1, 37},
        supported_claims=[("Earlier [1].", (37,))],
        answered_id="new",
    )
    assert changed.settled == [conclusion("Earlier", 37, origin="new")]


def verified_message(message, text, ref):
    message.content = text
    message.citations_json = json.dumps(
        [
            {
                "id": f"citation{ref}",
                "ref": ref,
                "kind": "library",
                "source_id": f"outside{ref}",
                "source_title": "Prior source",
                "quote": "Prior passage",
                "locator": "Line",
                "status": "verified",
                "confidence": 1,
            }
        ]
    )
    message.context_json = json.dumps(
        {
            "coverage": {
                "answerHash": hashlib.sha256(text.encode()).hexdigest(),
                "claims": [{"text": text, "verdict": "supported", "refs": [ref]}],
            }
        }
    )


@pytest.mark.parametrize("version", [0, 1])
def test_brief_migration_keeps_legacy_cursor_and_only_offers_current_claims(tmp_path, version):
    fake = FakeProvider(
        agent_replies(
            "Answer.",
            ANSWER,
            brief={
                "goal": "Updated",
                "settled": [{"text": "Current statement", "by": "sources", "refs": [37]}],
            },
        )
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        service = client.app.state.knowledge_service
        messages = exchanges(4)
        verified_message(messages[1], "Historical " + "a" * 8100 + " [1].", 1)
        verified_message(messages[3], "Other statement [1].", 2)
        verified_message(messages[5], "Legacy cursor [1].", 3)
        verified_message(messages[7], "Current statement [1].", 37)
        old = brief.Stored(
            brief.Brief(goal="Previous"), through="assistant2", coverage_version=version
        )
        with service.sessions.begin() as db:
            row = db.get(KnowledgeSession, session_id)
            row.messages.extend(messages)
            row.brief_json = brief.dump(old)
        service.refresh_brief(session_id)
        with service.sessions() as db:
            stored = brief.load(db.get(KnowledgeSession, session_id).brief_json)
    [prompt] = [user(r) for r in fake.requests if is_keeping_brief(r)]
    claims = prompt.split("Verified claims eligible to settle (copy wording):\n")[1]
    assert claims == "Current statement. [37]"
    assert stored.through == "assistant3" and stored.coverage_version == 2
    assert stored.partial == ["assistant0", "assistant1", "assistant2"]
    [item] = stored.brief.settled
    assert item.refs == [37] and item.message_id == "assistant3"


def test_scoped_ask_omits_a_whole_sourced_conclusion_without_changing_storage(tmp_path):
    fake = FakeProvider(agent_replies("Reply.", ANSWER))
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        service = client.app.state.knowledge_service
        messages = exchanges(1)
        verified_message(messages[1], "Prior [1].", 37)
        [outside] = json.loads(messages[1].citations_json)
        available = {
            **outside,
            "kind": "web",
            "id": "citation1",
            "source_id": "",
            "url": "https://example.invalid/report",
            "ref": 1,
        }
        messages[1].citations_json = json.dumps([outside, available])
        stored = brief.Stored(
            brief.Brief(
                goal="In scope",
                settled=[
                    brief.SettledItem(text="Requires both", by="sources", refs=[1, 37]),
                    brief.SettledItem(text="Available", by="sources", refs=[1]),
                    brief.SettledItem(text="Agreement", by="you", because="Agreed"),
                ],
            ),
            through="assistant0",
        )
        with service.sessions.begin() as db:
            row = db.get(KnowledgeSession, session_id)
            row.messages.extend(messages)
            row.brief_json = brief.dump(stored)
        ask(client, session_id)
        with service.sessions() as db:
            assert brief.load(db.get(KnowledgeSession, session_id).brief_json) == stored
    plan, write = [r for r in fake.requests if is_planning(r) or writer(r)]
    for request in (plan, write):
        assert "Requires both" not in user(request)
        assert "Available [1]" in user(request)
        assert "Goal: In scope" in user(request) and "Agreement" in user(request)
