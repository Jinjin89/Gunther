"""Ask v4 context fitting, evidence identities, budgets and published conversation memory."""

from __future__ import annotations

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
    is_keeping_brief,
    model,
)
from sqlalchemy import select
from test_agent import SIDECAR, app_for, lib, passage, ready_session

from evals.sse import ask_turn
from gunther import brief
from gunther.agent import AskAgent
from gunther.ask_research import Budget
from gunther.ask_transcript import (
    StoredTranscriptRecord,
    TranscriptDeps,
    evaluate_eligibility,
)
from gunther.ask_turns import MAX_KEPT_REASONING, conversation_history
from gunther.claim_checks import check_evidence_hash
from gunther.context import STOPPED_MARKER, ContextLimits, Cost
from gunther.evidence import Tool, Toolbox
from gunther.llm import ContextLengthError, ModelError, Turn, WireItem
from gunther.models import (
    ContentBlock,
    KnowledgeBaseSource,
    KnowledgeSession,
    SessionMessage,
    SourceIndexHead,
    utc_now,
)
from gunther.output_checks import check_part, check_projected_parts
from gunther.run_budget import BudgetedGateway, RunBudget
from gunther.skillbook import SkillBudget, ask_skills
from gunther.tools.registry import ToolContext, ToolResult

ANSWER = {"action": "answer"}


def overflow(**kwargs):
    return ContextLengthError("Input exceeds context window", model_ref="test", **kwargs)


def user(request):
    return request["messages"][-1]["content"]


def ask(client, session_id, content="Continue"):
    return ask_turn(client, session_id, {"content": content}, headers=SIDECAR)


def run(fake, *, history=(), tools=None, **options):
    models = gateway(fake)
    return AskAgent(models).run(
        "Compare.", history, tools or Toolbox(), models.models[0], "high", **options,
    )


def snapshot(message):
    assert message["role"] == "user"
    warning, quoted = message["content"].split("\n", 1)
    assert "history" in warning and "evidence" in warning
    return json.loads(quoted)


def record_history(history):
    return tuple(
        StoredTranscriptRecord(
            WireItem(turn.role, turn.content, reasoning=turn.reasoning),
            deps=TranscriptDeps(), seq=seq, epoch_id="prior",
        )
        for seq, turn in enumerate(history, 1)
    )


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


@pytest.mark.parametrize("known", [False, True])
def test_prefix_is_replayed_exactly_while_there_is_room(monkeypatch, known):
    fake = FakeProvider(agent_replies("A new answer.", ANSWER))
    target = model()
    models = gateway(fake, target)
    if known:
        monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=100_000))
    history = conversation_history(exchanges(20))
    records = record_history(history)
    result = AskAgent(models).run(
        "Next question", history, Toolbox(notes=("Library note",)), target, "high",
        transcript_records=records, brief="Keep it short", epoch_id="prior",
    )
    generation, audit = fake.requests
    assert not result.rebuilt_notice and result.epoch_id == "prior"
    assert [row.item.kind for row in result.new_transcript_records] == ["user", "assistant"]
    assert generation["messages"][1:-1] == [
        {"role": turn.role, "content": turn.content} for turn in history
    ]
    settings = json.loads(user(generation).splitlines()[1])
    assert settings["brief"] == "Keep it short"
    assert settings["scopeNotes"] == ["Library note"]
    assert user(generation).endswith("Next question")
    assert generation["messages"] == audit["messages"][:-2]
    assert generation["tools"] == audit["tools"]


@pytest.mark.parametrize("keep", [0, 5, 20])
def test_pressure_quotes_a_deterministic_suffix_of_complete_turns_and_keeps_refs(
    monkeypatch, keep,
):
    history = [
        turn for i in range(20) for turn in (
            Turn("user", f"Question {i}"),
            Turn("assistant", f"Answer {i} [1][37][!2].", reasoning=f"private chain {i}"),
        )
    ]
    pool = [passage("Earlier", "Older fact.", 1), passage("Recent", "Newer fact.", 37)]
    records = record_history(history)
    expected = [
        {"question": user.content, "answer": answer.content}
        for user, answer in zip(history[::2], history[1::2], strict=True)
    ][20 - keep:]
    fake = FakeProvider(agent_replies("Finished.", ANSWER))
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=32_000))
    measure = models.measure_step

    def room_for_suffix(target, request):
        cost = measure(target, request)
        first = request.items[0]
        if first == records[0].item:
            return replace(cost, input=32_000)
        if len(json.loads(first.content.split("\n", 1)[1])["publishedTurns"]) > keep:
            return replace(cost, input=32_000)
        return cost

    monkeypatch.setattr(models, "measure_step", room_for_suffix)
    for _ in range(2):
        result = AskAgent(models).run(
            "Current question", history, Toolbox(), models.models[0], "high", pool=pool,
            brief="Retain dispute markers", transcript_records=records, epoch_id="prior",
        )
        assert result.epoch_id != "prior" and result.rebuilt_notice
        first, current, final = result.new_transcript_records
        assert first.event_type == "compaction" and first.item.kind == current.item.kind == "user"
        assert final.item.kind == "assistant"
        assert first.deps.refs == {1, 37}
        assert all(row.epoch_id == result.epoch_id for row in result.new_transcript_records)
    opened, _, replay, _ = fake.requests
    assert opened["messages"] == replay["messages"]
    assert [m["role"] for m in opened["messages"]] == ["system", "user", "user"]
    quoted = snapshot(opened["messages"][1])
    assert quoted["brief"] == "Retain dispute markers"
    assert quoted["publishedTurns"] == expected
    assert quoted["survivingRefs"] == [1, 37]
    assert [entry.split()[0] for entry in quoted["ledger"]] == ["[1]", "[37]"]
    assert quoted["highWater"] == pool[-1].ref
    for card, row in zip(pool, quoted["observations"], strict=True):
        assert row["ref"] == card.ref and row["deps"]["refs"] == [card.ref]
        assert row["snapshot"] == list(card.key)
        assert row["text"] == card.text and row["locator"] == card.locator
    assert "private chain" not in str(fake.requests)
    assert user(opened).endswith("Current question")
    assert all(card.text not in user(opened) for card in pool)


def test_compaction_after_search_keeps_the_open_group_and_observation_verbatim(monkeypatch):
    history = [Turn("user", "Earlier question"), Turn("assistant", "Earlier answer [8].")]
    cards = [passage("First", "Stored fact.", 8)]
    found = passage("Last", "New detail.")
    fake = FakeProvider(agent_replies(
        "New detail [9].", {"action": "search_library", "query": "detail"}, ANSWER,
    ))
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=32_000))
    measure = models.measure_step

    def room_for_one_tool_group(target, request):
        cost = measure(target, request)
        if request.items[0].content == history[0].content and any(
            item.kind == "tool_result" for item in request.items
        ):
            return replace(cost, input=32_000)
        return cost

    monkeypatch.setattr(models, "measure_step", room_for_one_tool_group)
    result = AskAgent(models).run(
        "Look again.", history, Toolbox((lib(lambda _: [found]),)), models.models[0], "high",
        transcript_records=record_history(history), epoch_id="prior", pool=cards,
        brief="Check the latest evidence.",
    )
    initial, final, audit = fake.requests
    assert initial["messages"][1:3] == [
        {"role": t.role, "content": t.content} for t in history
    ]
    _, summary, question, action, observation = final["messages"]
    assert snapshot(summary)["publishedTurns"] == [
        {"question": history[0].content, "answer": history[1].content},
    ]
    assert question == initial["messages"][-1]
    [call] = action["tool_calls"]
    assert observation["role"] == "tool" and observation["tool_call_id"] == call["id"]
    [item] = json.loads(observation["content"])["results"]
    assert item["text"] == found.text and item["ref"] == 9
    assert audit["messages"][:-2] == final["messages"]
    assert result.new_transcript_records[0].event_type == "compaction"
    assert [r.item.kind for r in result.new_transcript_records[1:]] == [
        "user", "assistant", "tool_result", "assistant",
    ]
    assert result.evidence[0].ref == 9
    assert result.checked and result.content == "New detail [1]."


def test_legacy_rebuild_only_quotes_published_pairs_and_keeps_the_current_brief():
    history = [
        Turn("user", "Keep the constraints."),
        Turn("assistant", "Agreed [12].", reasoning="Private rationale."),
        Turn("user", "Interrupted draft"),
        Turn("assistant", STOPPED_MARKER),
        Turn("user", "Unanswered question"),
    ]
    fake = FakeProvider(agent_replies("Ready.", ANSWER))
    result = run(fake, history=history, brief="Use the approved units.")
    quoted, current = fake.requests[0]["messages"][1:]
    data = snapshot(quoted)
    assert data["brief"] == "Use the approved units."
    assert data["publishedTurns"] == [
        {"question": history[0].content, "answer": history[1].content},
    ]
    assert current["role"] == "user" and current["content"].endswith("Compare.")
    assert all(text not in str(fake.requests) for text in (
        "Private rationale.", "Interrupted draft", STOPPED_MARKER, "Unanswered question",
    ))
    assert result.new_transcript_records[0].event_type == "compaction"


def test_scope_cut_precedes_compaction_and_removes_every_dependent_later_turn():
    history = conversation_history(exchanges(3))
    records = list(record_history(history))
    records[3] = replace(records[3], deps=TranscriptDeps(
        source_ids=frozenset({"removed"}), revisions={"removed": "old"},
        block_ids=frozenset({"excluded"}), refs=frozenset({6}), uncited=True,
    ))
    cut = evaluate_eligibility(
        records, allowed_source_ids=set(), pinned_revisions={}, allowed_block_ids=set(),
        current_profile_digest="", current_wire_api="",
    )
    assert cut.action == "cut" and cut.surviving_records == records[:2]
    assert cut.removed_source_ids == {"removed"}
    fake = FakeProvider(agent_replies("Continue.", ANSWER))
    result = run(fake, history=history[:2], transcript_records=cut.surviving_records)
    assert result.epoch_id == "prior" and not result.rebuilt_notice
    sent = str(fake.requests)
    assert all(turn.content in sent for turn in history[:2])
    assert all(turn.content not in sent for turn in history[2:])


@pytest.mark.parametrize(("extra", "included"), [(3500, True), (3501, False)])
def test_preload_cost_is_relative_to_headroom_after_reserve(monkeypatch, extra, included):
    fake = FakeProvider(agent_replies("Ready.", ANSWER))
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=16_000))

    # 14,000 usable after the provider margin, less encoded base and output reserve.
    def measure(_, request):
        selected = any("<selected_sources>" in item.content for item in request.items)
        return Cost(input=3000 + (extra if selected else 0), reserve=1000)

    monkeypatch.setattr(models, "measure_step", measure)
    card = passage("Note", "Visible exactly once.")
    result = AskAgent(models).run(
        "Ready?", [], Toolbox(), models.models[0], "high", preload_evidence=[card, card],
        scope_summary="One eligible note.",
    )
    opening = user(fake.requests[0])
    assert opening.count(card.text) == int(included)
    assert ("<selected_sources>" in opening) is included
    assert "One eligible note." in opening and opening.endswith("Ready?")
    assert result.new_transcript_records[0].deps.refs == ({1} if included else set())


def test_a_required_turn_too_large_for_the_window_fails_before_any_dispatch(monkeypatch):
    fake = FakeProvider()
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=1))
    with pytest.raises(ModelError, match="larger context window"):
        AskAgent(models).run(
            "Read this", [], Toolbox((lib(pytest.fail),)), models.models[0], "high",
            scope_summary="Required eligibility and evidence map.",
        )
    assert fake.requests == []


def test_a_large_open_result_is_never_replaced_by_an_empty_search(monkeypatch):
    fake = FakeProvider(agent_replies(
        "This answer must never be requested.",
        {"action": "search_library", "query": "data"}, ANSWER,
    ))
    models = gateway(fake)
    marker = "The complete result must survive."
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(input=32_000))
    measure = models.measure_step

    def cost(target, request):
        measured = measure(target, request)
        if any(marker in item.content for item in request.items):
            return replace(measured, input=32_000)
        return measured

    monkeypatch.setattr(models, "measure_step", cost)
    with pytest.raises(ModelError, match="current turn is too large"):
        AskAgent(models).run(
            "Explain", [], Toolbox((lib(lambda _: [passage("Report", marker)]),)),
            models.models[0], "high",
        )
    assert len(fake.requests) == 1


def test_rediscovery_preserves_an_old_ref_and_the_reserved_high_water_mark():
    pool = [passage(f"Paper {ref}", f"Fact {ref}.", ref) for ref in range(1, 65)]
    old = replace(pool[0], ref=None)
    new = passage("New", "New.")
    fake = FakeProvider(agent_replies(
        "Old [1]. New [81].", {"action": "search_library", "query": "old and new"}, ANSWER,
    ))
    result = run(fake, tools=Toolbox((lib(lambda _: [old, new]),)), pool=pool, numbered=80)
    hits = json.loads(fake.requests[1]["messages"][-1]["content"])["results"]
    assert [hit["ref"] for hit in hits] == [1, 81]
    assert [(entry.ref, entry.key) for entry in result.evidence] == [(1, old.key), (81, new.key)]
    assert result.content == "Old [1]. New [2]."
    assert old.ref is None and new.ref is None


@pytest.mark.parametrize("rows", [1, 2])
def test_an_audit_context_rejection_cannot_rewrite_or_retry_visible_text(rows):
    draft = " ".join(f"Finding {i} [1]." for i in range(rows))
    fake = FakeProvider(draft, overflow())
    events = []
    result = run(fake, events=events.append, preload_evidence=[passage("Study", "Findings.")])
    generation, audit = fake.requests
    assert generation["messages"] == audit["messages"][:-2]
    assert audit["messages"][-2]["content"] == draft
    assert "".join(e["text"] for e in events if e["type"] == "text") == draft
    assert result.content == draft and not result.checked
    assert result.verification_status == "unchecked"
    assert result.coverage["unchecked"] == rows
    assert result.budget_usage["used"]["modelCalls"] == 2


def test_overflow_after_the_first_chunk_never_restarts_generation():
    class Interrupted(FakeProvider):
        def create(self, **request):
            yield next(super().create(**request))
            raise api_error(openai.BadRequestError, 400, "maximum input tokens is 2,500")

    fake = Interrupted("Visible text.")
    events = []
    with pytest.raises(ModelError):
        run(fake, events=events.append)
    assert len(fake.requests) == 1
    assert [e["text"] for e in events if e["type"] == "text"] == ["Visible"]
    assert not any(e["type"] == "checking" for e in events)


def test_incomplete_stream_never_becomes_a_published_answer_or_a_private_audit():
    fake = FakeProvider({"content": "Partial answer", "finish": "length"})
    events = []
    with pytest.raises(ModelError):
        run(fake, events=events.append)
    assert len(fake.requests) == 1
    assert "".join(e["text"] for e in events if e["type"] == "text") == "Partial answer"
    assert not any(e["type"] == "checking" for e in events)


def test_research_ask_user_stops_after_the_clarification_and_preserves_the_method():
    question = "Which cohort should be compared?"
    options = ["Adults", "Children"]
    skill = ask_skills()["research"]
    fake = FakeProvider(agent_replies(
        "Unexpected follow-up",
        {"action": "ask_user", "args": {"question": question, "options": options}},
        ANSWER,
    ))
    events = []
    result = run(fake, skill=skill, events=events.append)
    [generation] = fake.requests
    settings = json.loads(user(generation).splitlines()[1])
    assert settings["skill"]["method"] == skill.unified_method()
    assert settings["skill"]["check"] == list(skill.checklist)
    assert "ask_user" in settings["available"]
    assert result.content == "\n".join([question, "- Adults", "- Children"])
    assert result.research["state"] == "asking"
    assert result.budget_usage["used"]["modelCalls"] == 1
    assert result.verification_status == "skipped" and not result.evidence
    question_turn, assistant, reply = (row.item for row in result.new_transcript_records)
    assert (question_turn.kind, assistant.kind, reply.kind) == ("user", "assistant", "tool_result")
    [call] = assistant.calls
    assert call.name == reply.tool_name == "ask_user"
    assert call.call_id == reply.call_id and not reply.is_error
    assert json.loads(reply.content)["question"] == result.content
    assert not any(e["type"] == "checking" for e in events)
    assert "".join(e["text"] for e in events if e["type"] == "text") == result.content


def test_research_stop_closes_the_last_search_and_answers_from_that_evidence():
    stop, called = Event(), []

    def lookup(query):
        called.append(query)
        return [passage("Result", "The count rose.")]

    def record(event):
        if event["type"] == "step" and event["state"] == "done":
            stop.set()

    fake = FakeProvider(agent_replies(
        "The count rose [1].", {"action": "search_library", "query": "count"}, ANSWER,
    ))
    result = run(
        fake, tools=Toolbox((lib(lookup),)), skill=ask_skills()["research"],
        events=record, stopping=stop.is_set,
    )
    assert result.research["state"] == "stopped_early"
    assert result.research["used"] == {"searches": 1, "reads": 0}
    assert called == ["count"] and result.evidence[0].ref == 1
    first, closing, audit = fake.requests
    call, hit, instruction = closing["messages"][len(first["messages"]):]
    assert hit["tool_call_id"] == call["tool_calls"][0]["id"]
    assert json.loads(hit["content"])["results"][0]["ref"] == 1
    assert instruction["role"] == "user" and "Use no tools" in instruction["content"]
    assert audit["messages"][:-2] == closing["messages"]
    assert result.checked


def test_gathering_limit_preserves_one_final_step_and_one_audit():
    fake = FakeProvider(agent_replies(
        "The count rose [1].", {"action": "search_library", "query": "count"}, ANSWER,
    ))
    budget = SkillBudget(steps=2, total_calls=3, tool_calls=3)
    result = run(
        fake, budget=budget, tools=Toolbox((lib(lambda _: [passage("Count", "The count rose.")]),)),
    )
    used = result.budget_usage["used"]
    assert used["steps"] == 2 and used["modelCalls"] == len(fake.requests) == 3
    assert used["toolCalls"] == used["searches"] == 1
    assert result.checked
    instruction = fake.requests[1]["messages"][-1]
    assert instruction["role"] == "user" and "Use no tools" in instruction["content"]


@pytest.mark.parametrize(("steps", "calls"), [(1, 3), (5, 2)])
def test_finalization_refuses_to_dispatch_new_work_even_if_the_model_requests_it(steps, calls):
    attempts = []
    fake = FakeProvider(agent_replies(
        "Unreachable.", {"action": "search_library", "query": "blocked"}, ANSWER,
    ))
    with pytest.raises(ModelError, match="requested tools"):
        run(
            fake, tools=Toolbox((lib(attempts.append),)),
            budget=SkillBudget(steps=steps, total_calls=calls),
        )
    [only] = fake.requests
    assert "Use no tools" in user(only) and not attempts


def test_exhausted_tool_search_and_read_limits_produce_paired_errors_and_leave_room_to_check():
    queries, reads = [], []

    def search(query):
        queries.append(query)
        return [passage("Sample", "One finding.")]

    def open_card(item):
        reads.append(item.ref)
        return "One finding with full details."

    calls = [
        ("search_library", {"query": "allowed"}),
        ("search_library", {"query": "over budget"}),
        ("read_source", {"ref": 5}),
        ("read_source", {"ref": 6}),
        ("outline", {"ref": 5}),
    ]
    fake = FakeProvider(agent_replies(
        "One finding [5].",
        {"calls": [{"name": name, "arguments": args} for name, args in calls]},
        ANSWER,
    ))
    result = run(
        fake, budget=SkillBudget(searches=1, reads=1, tool_calls=4, steps=3),
        tools=Toolbox((lib(search),), reader=open_card),
        pool=[passage("Saved", "One finding.", 5), passage("Other", "Other.", 6)],
    )
    assert queries == ["allowed"] and reads == [5]
    assert result.checked and result.content == "One finding [1]."
    assert [step.found for step in result.steps] == [1, 0, 1, 0, 0]
    assert [bool(step.error) for step in result.steps] == [False, True, False, True, True]
    assert result.budget_usage["exhausted"] == ["searches", "reads", "toolCalls"]
    used = result.budget_usage["used"]
    assert used["toolCalls"] == 4 and used["reads"] == used["searches"] == 1
    assert used["modelCalls"] == len(fake.requests) == 3
    opened, generated, audit = fake.requests
    action, *tail = generated["messages"][len(opened["messages"]):]
    assert "Use no tools" in tail.pop()["content"]
    assert [row["tool_call_id"] for row in tail] == [call["id"] for call in action["tool_calls"]]
    assert [json.loads(row["content"])["status"] for row in tail] == [
        "ok", "error", "ok", "error", "error",
    ]
    assert audit["messages"][:-2] == generated["messages"]


@pytest.mark.parametrize(("runs", "reason"), [(2, "time"), (1, "run")])
def test_python_runs_debit_actual_wall_time_and_refuse_to_exceed_either_cap(tmp_path, runs, reason):
    # No process starts. The runner returns the same shape as a completed, timed receipt.
    dispatched = []

    def execute(args):
        dispatched.append(args["timeout_seconds"])
        return ToolResult(receipt={
            "run_id": "first", "status": "completed", "wall_ms": 1250,
            "stdout_excerpt": "5",
        })

    tool = Tool(
        "run_python", "Compute.", pytest.fail, "sandbox", kind="run", run_call=execute,
        input_schema={"properties": {"timeout_seconds": {"maximum": 60}}},
    )
    fake = FakeProvider(agent_replies(
        "The second run could not start.",
        {"action": "run_python", "code": "print(5)"},
        {"action": "run_python", "code": "print(6)"},
        ANSWER,
    ))
    result = run(
        fake, tools=Toolbox((tool,)), budget=Budget(runs=runs, run_seconds=2),
        tool_context=ToolContext(work_root=tmp_path / "work"),
    )
    assert dispatched == [2]
    assert len(result.tool_runs) == 1 and result.tool_runs[0]["wall_ms"] == 1250
    assert [step.tool for step in result.steps] == ["run_python", "run_python"]
    assert not result.steps[0].error and reason in result.steps[1].error
    assert result.budget_usage["used"]["toolCalls"] == 2
    error = json.loads(fake.requests[2]["messages"][-1]["content"])
    assert error["code"] == "budget" and error["status"] == "error"


def test_stopping_on_the_running_step_closes_the_entire_batch_before_web_dispatch():
    signal = Event()
    steps = []

    def record(event):
        if event["type"] == "step":
            steps.append(event)
            if event["state"] == "running":
                signal.set()

    fake = FakeProvider(agent_replies(
        "No data yet.",
        {"action": "search_web", "queries": ["first", "second"]}, ANSWER,
    ))
    result = run(
        fake, web_search_batch=pytest.fail, skill=ask_skills()["research"],
        events=record, stopping=signal.is_set,
    )
    started, closed = steps
    assert started["state"] == "running" and closed["state"] == "done"
    assert started["callId"] == closed["callId"] and closed["error"]
    assert result.research["state"] == "stopped_early"
    assert result.budget_usage["used"]["searches"] == 0
    [declined] = [m for m in fake.requests[1]["messages"] if m["role"] == "tool"]
    assert declined["tool_call_id"] == started["callId"]
    assert json.loads(declined["content"])["status"] == "error"


def test_cancel_before_research_dispatch_never_allocates_a_tool_or_leaks_a_request():
    queries = []
    fake = FakeProvider(agent_replies("There are no results yet.", ANSWER))
    result = run(
        fake, tools=Toolbox((lib(queries.append),)), stopping=lambda: True,
        skill=ask_skills()["research"],
    )
    assert not queries and not result.steps
    assert result.research["state"] == "stopped_early"
    assert result.research["used"] == {"searches": 0, "reads": 0}
    assert result.budget_usage["used"]["toolCalls"] == 0
    assert result.content == "There are no results yet."
    assert "Use no tools" in user(fake.requests[0])


def test_stop_during_generation_pairs_the_declined_search_without_invoking_the_tool():
    stop = Event()
    queries = []
    fake = FakeProvider(agent_replies(
        "I have no observations.", {"action": "search_library", "query": "sample"}, ANSWER,
    ))
    fake.rule = lambda _: stop.set()
    result = run(
        fake, tools=Toolbox((lib(queries.append),)), stopping=stop.is_set,
        skill=ask_skills()["research"],
    )
    assert not queries and result.research["state"] == "stopped_early"
    [attempt] = result.steps
    assert attempt.error and not attempt.found
    [error] = [m for m in fake.requests[1]["messages"] if m["role"] == "tool"]
    assert json.loads(error["content"])["status"] == "error"
    assert result.content == "I have no observations."


# Studio and Key Results still use ClaimChecks' independent record batching API.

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


def test_current_brief_keeps_every_covered_published_exchange(tmp_path):
    fake = FakeProvider(agent_replies("Answer.", ANSWER))
    messages = exchanges(8)
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        service = client.app.state.knowledge_service
        service._brief_background = False
        service.models = gateway(fake)
        with service.sessions.begin() as db:
            row = db.get(KnowledgeSession, session_id)
            row.messages.extend(messages)
            row.brief_json = brief.dump(brief.Stored(
                brief.Brief(goal="Keep the thread"), through=messages[-1].id,
            ))
        ask(client, session_id, "Now what?")
    generation, audit = [r for r in fake.requests if r.get("tools")]
    quoted, current = generation["messages"][1:]
    assert snapshot(quoted)["publishedTurns"] == [
        {"question": question.content, "answer": answer.content}
        for question, answer in zip(messages[::2], messages[1::2], strict=True)
    ]
    assert "Keep the thread" in current["content"] and current["content"].endswith("Now what?")
    assert audit["messages"][:-2] == generation["messages"]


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
        service._brief_background = False
        service.models = gateway(fake)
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
        service._brief_background = False
        service.models = gateway(fake)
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
        # One refresh closes the gap, then drains the remaining published exchange.
        refreshed = service.refresh_brief(session_id)
        assert refreshed.through_message_id == "assistant2" and not refreshed.error
        assert len(calls) == 3
        assert "user message 1" in calls[0] and "user message 1" in calls[1]
        assert "user message 2" in calls[2]


@pytest.mark.parametrize("legacy", [False, True])
def test_clipped_reasoning_never_replays_but_the_entire_visible_exchange_does(legacy):
    target = replace(model("custom", kind="compatible", dialect="always_thinks"), api="chat")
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
    fake = FakeProvider(agent_replies("Summary.", ANSWER))
    result = AskAgent(gateway(fake, target)).run("Rewrite", history, Toolbox(), target, "high")
    assert result.content == "Summary."
    for request in fake.requests:
        quoted, current = request["messages"][1:3]
        assert snapshot(quoted)["publishedTurns"] == [
            {"question": messages[0].content, "answer": answer},
        ]
        assert current["content"].endswith("Rewrite")
        assert "secret" not in str(request)


def test_clipped_public_reasoning_and_complete_private_replay_have_different_lifetimes(tmp_path):
    chain = "x" * (MAX_KEPT_REASONING + 1)
    fake = FakeProvider(agent_replies(
        {"content": "An earlier reply.", "reasoning": chain}, ANSWER,
    ))
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        service = client.app.state.knowledge_service
        service._brief_background = False
        service.models = gateway(fake)
        saved = ask(client, session_id)["assistantMessage"]
        with service.sessions() as db:
            ctx = json.loads(db.get(SessionMessage, saved["id"]).context_json)
        assert ctx["reasoning"] is None and ctx["reasoningClipped"] is True
        assert chain not in json.dumps(saved)
        fake.replies[:] = [agent_replies("Continuing.", ANSWER)]
        fake.requests.clear()
        ask(client, session_id)
    replay = fake.requests[0]["messages"][-2]
    assert replay["role"] == "assistant" and replay["content"] == "An earlier reply."
    assert replay["reasoning_content"] == chain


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


def verified_message(message, text, ref, *, pins=None):
    source, revision, block = pins or (f"outside{ref}", f"revision{ref}", f"block{ref}")
    message.content = text
    message.citations_json = json.dumps(
        [
            {
                "id": f"citation{ref}",
                "ref": ref,
                "kind": "library",
                "source_id": source,
                "source_revision_id": revision,
                "block_id": block,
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
        service._brief_background = False
        service.models = gateway(fake)
        messages = exchanges(4)
        old = brief.Stored(
            brief.Brief(goal="Previous"), through="assistant2", coverage_version=version
        )
        with service.sessions.begin() as db:
            row = db.get(KnowledgeSession, session_id)
            # The brief rechecks the entire cited prefix against the live library.
            pins = db.execute(
                select(KnowledgeBaseSource.source_id, SourceIndexHead.revision_id, ContentBlock.id)
                .join(SourceIndexHead, SourceIndexHead.source_id == KnowledgeBaseSource.source_id)
                .join(ContentBlock, ContentBlock.revision_id == SourceIndexHead.revision_id)
                .where(KnowledgeBaseSource.knowledge_base_id == row.knowledge_base_id)
                .order_by(ContentBlock.ordinal)
            ).first()
            assert pins is not None
            verified_message(messages[1], "Historical " + "a" * 8100 + " [1].", 1, pins=pins)
            verified_message(messages[3], "Other statement [1].", 2, pins=pins)
            verified_message(messages[5], "Legacy cursor [1].", 3, pins=pins)
            verified_message(messages[7], "Current statement [1].", 37, pins=pins)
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


@pytest.mark.parametrize("revoked", [True, False])
def test_scoped_ask_resets_derived_memory_only_on_a_scope_cut(tmp_path, revoked):
    fake = FakeProvider(agent_replies("Reply.", ANSWER))
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        service = client.app.state.knowledge_service
        service._brief_background = False
        service.models = gateway(fake)
        messages = exchanges(1)
        verified_message(messages[1], "Prior [1].", 37)
        [outside] = json.loads(messages[1].citations_json)
        available = {
            **outside,
            "kind": "web",
            "id": "citation1",
            "source_id": "",
            "source_revision_id": None,
            "block_id": None,
            "url": "https://example.invalid/report",
            "ref": 1,
        }
        messages[1].citations_json = json.dumps([outside, available] if revoked else [available])
        edited = "Use the units I specified."
        stored = brief.Stored(
            brief.Brief(
                goal="In scope",
                constraints=[edited, "Derived constraint"],
                settled=[
                    brief.SettledItem(text="Requires both", by="sources", refs=[1, 37]),
                    brief.SettledItem(text="Available", by="sources", refs=[1]),
                    brief.SettledItem(text="Agreement", by="you", because="Agreed"),
                ],
            ),
            edited=[brief.constraint_path(edited)],
            through="assistant0",
        )
        with service.sessions.begin() as db:
            row = db.get(KnowledgeSession, session_id)
            row.messages.extend(messages)
            row.brief_json = brief.dump(stored)
        ask(client, session_id)
        with service.sessions() as db:
            saved = brief.load(db.get(KnowledgeSession, session_id).brief_json)
    [opening, *later] = [request for request in fake.requests if request.get("tools")]
    assert opening["messages"] == later[-1]["messages"][:-2]
    sent = "\n".join(row["content"] for row in opening["messages"])
    assert "Requires both" not in sent
    assert edited in sent
    if revoked:
        assert saved.scope_generation == 1 and saved.through is None
        assert saved.brief == brief.Brief(constraints=[edited])
        assert saved.edited == stored.edited
        assert "Derived constraint" not in sent
        assert "Prior [1]." not in sent and "Prior passage" not in sent
        assert "Goal: In scope" not in sent and "Agreement" not in sent
        assert "Available [1]" not in sent
    else:
        assert saved == stored
        assert "Derived constraint" in sent
        assert "Available [1]" in sent
        assert "Goal: In scope" in sent and "Agreement" in sent
