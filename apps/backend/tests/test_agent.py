"""Ask's native trajectory, evidence, private audit, and persisted conversation turns."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import openai
import pytest
from fake_models import (
    FakeProvider,
    agent_replies,
    api_error,
    cite_search_pool,
    gateway,
)
from fastapi.testclient import TestClient
from sqlalchemy import select

from evals.sse import AnswerStreamError, ask_turn, read_events
from gunther import online_search, trace
from gunther.agent import CORE_SYSTEM, FORMAT, AskAgent
from gunther.answer_runs import AnswerRun, Stopped
from gunther.ask_research import Budget
from gunther.ask_turns import conversation_history
from gunther.citations import (
    _aligned_notes,
    check_citations,
    collapse_citations,
    leads_in,
    renumber_citations,
    sentence_spans,
)
from gunther.config import Settings
from gunther.context import STOPPED_MARKER
from gunther.database import session_scope
from gunther.evidence import Evidence, Tool, Toolbox, ToolFailure
from gunther.llm import ModelError, Turn
from gunther.main import create_app
from gunther.models import ContentBlock, SessionMessage, SourceIndexHead
from gunther.schemas import CreateSessionMessageInput
from gunther.skillbook import ask_skills
from gunther.web_capture import (
    PublicWebUrlPolicy,
    WebCaptureError,
    WebFetchResponse,
    fetch_public_page,
)

SIDECAR_TOKEN = "sidecar-token-with-at-least-256-bits-000000000000000000000000"
SIDECAR = {"X-Gunther-Token": SIDECAR_TOKEN}


def passage(title: str, text: str, ref: int | None = None) -> Evidence:
    return Evidence(kind="library", title=title, text=text, locator="line 1", ref=ref)


def page(title: str, url: str, text: str) -> Evidence:
    return Evidence(kind="web", title=title, text=text, url=url, locator="example.org")


def lib(search) -> Tool:
    return Tool(
        "search_library", "the user's library, 3 sources", search, "your library", grade=True
    )


def web(search) -> Tool:
    return Tool("search_web", "the public web", search, "the web")


def box(*tools: Tool, notes: tuple[str, ...] = ()) -> Toolbox:
    return Toolbox(tuple(tools), notes)


def run(
    fake: FakeProvider,
    toolbox: Toolbox,
    question: str = "What marks T cells?",
    history=(),
    **kwargs,
):
    if (tool := toolbox.get("search_web")) and "web_search_batch" not in kwargs:
        def batch(queries):
            return [(query, tool.run(query), None) for query in queries]

        kwargs["web_search_batch"] = batch
    chosen = gateway(fake)
    model = chosen.models[0]
    return AskAgent(chosen).run(question, list(history), toolbox, model, "high", **kwargs)


def call(name: str, **arguments) -> dict:
    return {"name": name, "arguments": arguments}


def acts(*requests: dict) -> dict:
    return {
        "calls": [
            item
            for request in requests
            for item in request.get("calls", [request])
        ]
    }


def search(tool: str, query: str) -> dict:
    if tool == "search_web":
        return acts(call(tool, queries=[query]))
    if tool in {"read_source", "outline"}:
        number, _, target = query.partition(":")
        ref = int(number) if number.isdecimal() else number
        if target:
            return acts(call(tool, ref=ref, at=target.strip()))
        return acts(call(tool, ref=ref))
    return acts(call(tool, query=query))


def audit_request(request: dict) -> bool:
    last = request["messages"][-1]
    return last["role"] == "user" and '"draftHash"' in last["content"]


def generation_requests(fake: FakeProvider) -> list[dict]:
    """Main Chat steps only, excluding memory maintenance and the private audit fork."""
    return [
        request for request in fake.requests
        if any(t["function"]["name"] == "report_checks" for t in request.get("tools", ()))
        and not audit_request(request)
    ]


def writer_prompts(fake: FakeProvider) -> list[str]:
    """The wire context of each generation which returned the turn's answer."""
    prompts = []
    for request in fake.requests:
        if request.get("tools") and audit_request(request):
            prompts.append("\n".join(m["content"] or "" for m in request["messages"][:-2]))
    return prompts


def tool_results(request: dict) -> list[dict]:
    return [json.loads(m["content"]) for m in request["messages"] if m["role"] == "tool"]


COMPARE = ask_skills()["compare"]
RESEARCH = ask_skills()["research"]
CHECKED_ANSWER = "Harlow found 18% [1]. Okafor found 9% [1]."


def method_check(passed: tuple[bool, ...], sentences: list[dict] | None = None):
    """Provide numbered verdict overrides for the private report_checks call."""

    def reply(_request: dict) -> dict:
        return {
            "sentences": sentences or [],
            "checklist": [
                {"item": n, "passed": ok, "why": "" if ok else f"item {n} is missing"}
                for n, ok in enumerate(passed, start=1)
            ],
        }

    return reply


def test_small_talk_can_finish_immediately_without_searching() -> None:
    fake = FakeProvider(agent_replies("Hello!", {"action": "answer"}))
    answer = run(fake, box(lib(pytest.fail)), "hi")
    assert answer.content == "Hello!"
    assert answer.evidence == [] and answer.steps == []
    [request] = generation_requests(fake)
    system, opening = request["messages"]
    assert system["role"] == "system" and system["content"].startswith(CORE_SYSTEM)
    assert FORMAT in system["content"]
    assert opening["role"] == "user" and opening["content"].endswith("hi")
    assert not request.get("response_format")


def test_library_search_and_private_audit_share_the_native_answer_prefix() -> None:
    queries = []

    def lookup(query):
        queries.append(query)
        return [passage("Cell note", "CD3D marks T cells."), passage("Other", "Another cell.")]

    fake = FakeProvider(agent_replies(
        "CD3D marks T cells [1].",
        search("search_library", "T cell marker CD3D"),
    ))
    history = [Turn("user", "Tell me about CD3D"), Turn("assistant", "It is a gene.")]
    kept = trace.Trace()
    with trace.tracing(kept):
        result = run(fake, box(lib(lookup)), "and T cells?", history)
    sends = [step for step in kept.steps if step["kind"] == "model"]
    assert [step["toolCalls"] for step in sends] == [1, 0, 1]
    assert [step["wireApi"] for step in sends] == ["chat"] * 3
    assert queries == ["T cell marker CD3D"]
    assert result.content == "CD3D marks T cells [1]."
    assert [(item.title, item.ref) for item in result.evidence] == [("Cell note", 1)]
    assert result.steps[0].found == 2 and result.checked

    first, final = generation_requests(fake)
    [audit] = [r for r in fake.requests if audit_request(r)]
    assert first["tools"] == final["tools"] == audit["tools"]
    assert first["messages"] == final["messages"][:-2]
    assert "Tell me about CD3D" in str(first["messages"])
    assistant, observation = final["messages"][-2:]
    [issued] = assistant["tool_calls"]
    assert issued["function"]["name"] == "search_library"
    assert json.loads(issued["function"]["arguments"]) == {"query": queries[0]}
    assert issued["id"] == observation["tool_call_id"] == result.steps[0].call_id
    assert [hit["ref"] for hit in json.loads(observation["content"])["results"]] == [1, 2]
    assert audit["messages"][:-2] == final["messages"]
    draft, instruction = audit["messages"][-2:]
    assert draft["role"] == "assistant" and draft["content"] == result.content
    assert instruction["role"] == "user"
    items = [r.item for r in result.new_transcript_records]
    assert [i.kind for i in items[-4:]] == ["user", "assistant", "tool_result", "assistant"]
    assert items[-1].content == draft["content"] and not items[-1].calls


def test_parallel_tool_results_keep_the_assistants_order_and_citation_identity() -> None:
    pending = acts(
        search("search_library", "alpha"),
        search("search_library", "beta"),
    )
    fake = FakeProvider(agent_replies("Beta [2]. Alpha [1].", pending))
    result = run(fake, box(lib(lambda q: [passage(q, q)])))
    first, second = generation_requests(fake)
    assert second["messages"][:len(first["messages"])] == first["messages"]
    assistant, *observations = second["messages"][len(first["messages"]):]
    ids = [call["id"] for call in assistant["tool_calls"]]
    assert len(set(ids)) == 2
    assert [step.call_id for step in result.steps] == ids
    assert [m["tool_call_id"] for m in observations] == ids
    assert [row["results"][0]["title"] for row in tool_results(second)] == ["alpha", "beta"]
    assert result.content == "Beta [1]. Alpha [2]."
    assert [(e.ref, e.title) for e in result.evidence] == [(2, "beta"), (1, "alpha")]


def test_a_duplicate_search_returns_an_error_without_repeating_the_work() -> None:
    queries = []
    request = search("search_library", "same words")
    fake = FakeProvider(agent_replies("No results.", request, request))
    result = run(fake, box(lib(lambda q: queries.append(q) or [])))
    assert queries == ["same words"]
    assert result.content == "No results."
    assert result.steps[0].found == 0 and result.steps[1].error
    good, rejected = tool_results(generation_requests(fake)[-1])
    assert good["status"] == "ok" and rejected["status"] == "error"


def test_disabled_tools_and_audit_only_calls_are_closed_with_errors() -> None:
    fake = FakeProvider(agent_replies(
        "I need an accessible source.",
        acts(
            search("search_library", "x"),
            search("search_web", "x"),
            acts(call("report_checks", sentences=[])),
            acts(call("unknown_tool")),
        ),
    ))
    result = run(fake, box())
    assert result.content == "I need an accessible source."
    assert all(step.error for step in result.steps)
    [disabled, web_off, audit, unknown] = tool_results(generation_requests(fake)[-1])
    assert disabled["code"] == web_off["code"] == "disabled"
    assert audit["code"] == "audit_only"
    assert unknown["code"] == "invalid_call"


def test_tool_failure_is_visible_and_the_agent_can_recover() -> None:
    def fail(_query):
        raise ToolFailure("The library index is unavailable.")

    fake = FakeProvider(agent_replies("I could not search.", search("search_library", "x")))
    result = run(fake, box(lib(fail)))
    [step] = result.steps
    assert step.error == "The library index is unavailable."
    [failure] = tool_results(generation_requests(fake)[-1])
    assert failure["error"] == step.error
    assert result.content == "I could not search."


def test_a_generation_failure_does_not_publish_an_answer() -> None:
    fake = FakeProvider(api_error(openai.RateLimitError, 429, "Insufficient Balance"))
    with pytest.raises(ModelError, match="(?i)balance|credit|busy"):
        run(fake, box())


def test_the_search_budget_forces_a_final_generation_from_available_evidence() -> None:
    calls = []
    fake = FakeProvider(agent_replies(
        "The first study [1].",
        search("search_library", "first"),
        search("search_library", "second"),
    ))
    result = run(
        fake, box(lib(lambda q: calls.append(q) or [passage("First", "The first study.")])),
        budget=Budget(searches=1),
    )
    assert calls == ["first"]
    assert result.content == "The first study [1]."
    assert result.budget_usage["used"]["searches"] == 1
    last = generation_requests(fake)[-1]["messages"][-1]
    assert last["role"] == "user" and "final answer" in last["content"]


def test_transcript_continuation_inherits_the_same_policy_and_keeps_the_audit_private() -> None:
    fake = FakeProvider(agent_replies("One match [1].", search("search_library", "cells")))
    toolbox = box(lib(lambda q: [passage("Cells", "One match.")]))
    answer = run(fake, toolbox)
    follow = run(
        fake, toolbox, "More?", transcript_records=answer.new_transcript_records,
        pool=answer.evidence,
    )
    assert follow.epoch_id == answer.epoch_id
    assert follow.steps == [] and follow.evidence == answer.evidence
    _, answer_request, follow_up = generation_requests(fake)
    head = answer_request["messages"]
    assert answer_request["tools"] == follow_up["tools"]
    assert follow_up["messages"][:len(head)] == head
    draft, question = follow_up["messages"][len(head):]
    assert draft["content"] == answer.content
    assert question["content"].endswith("More?")
    assert '"draftHash"' not in str(follow_up["messages"])
    assert [row.item.kind for row in follow.new_transcript_records] == ["user", "assistant"]


def test_citations_are_kept_only_when_they_exist_and_keep_their_numbers() -> None:
    text, used = check_citations("A [3] and B [1, 3]; C [9] too.", {1, 3, 4})
    assert text == "A [3] and B [1][3]; C too."
    assert used == [3, 1]
    assert check_citations("No citations here.", {1}) == ("No citations here.", [])
    assert check_citations("Own knowledge [?].", {1}) == ("Own knowledge [?].", [])


def test_leads_are_the_claims_marked_as_the_models_own() -> None:
    text = "Sourced fact [1]. Water boils at 100 C [?]. 另一个说法[?]。Third [?]."
    assert [claim for _, _, claim in leads_in(text, 2)] == [
        "Water boils at 100 C",
        "另一个说法",
    ]
    assert leads_in("Nothing marked [1].", 3) == []


def test_the_pool_keeps_numbers_and_a_search_only_adds_what_is_new() -> None:
    site = Evidence(kind="web", title="Site", text="x", url="https://a.org", ref=5)
    held = [passage("Cell note", "CD3D marks T cells.", ref=4), site]
    searched: list[str] = []

    def search_library(query: str) -> list[Evidence]:
        searched.append(query)
        return [passage("Cell note", "CD3D marks T cells."), passage("Lung note", "AT2 cells.")]

    fake = FakeProvider(
        agent_replies(
            "CD3D [4] and AT2 [6]; the site [5].",
            {"action": "search_library", "query": "lung"},
            {"action": "answer"},
        )
    )
    result = run(fake, box(lib(search_library)), "and the lung?", pool=held)
    # The known passage keeps [4]; only the lung note is new and follows the highest number.
    # Hidden ids stay 4, 6, 5; the answer shows them as 1, 2, 3 in the order it cites them.
    assert [item.ref for item in result.evidence] == [4, 6, 5]
    assert result.content == "CD3D [1] and AT2 [2]; the site [3]."
    assert result.steps[0].found == 2
    [observation] = tool_results(generation_requests(fake)[-1])
    assert [entry["ref"] for entry in observation["results"]] == [4, 6]


def test_a_follow_up_can_answer_from_the_pool_without_searching() -> None:
    held = [passage("Cell note", "CD3D marks T cells.", ref=2)]
    calls: list[str] = []
    fake = FakeProvider(agent_replies("In short: CD3D [2].", {"action": "answer"}))
    result = run(fake, box(lib(lambda q: calls.append(q) or [])), "shorter", pool=held)
    assert calls == [] and result.steps == []
    assert [item.ref for item in result.evidence] == [2]


def test_inference_and_partly_supported_are_labelled_and_survive_renumbering() -> None:
    held = [passage("A", "Alpha.", ref=7), passage("B", "Beta.", ref=9)]
    fake = FakeProvider(
        agent_replies(
            "A follows from the notes [7]. B is half stated [9]. C is stated [9].",
            {"action": "answer"},
            checked={
                "sentences": [
                    {"n": 1, "verdict": "inference"},
                    {"n": 2, "verdict": "partly", "missing": "no date"},
                    {"n": 3, "verdict": "supported"},
                ]
            },
        )
    )
    result = run(fake, box(lib(lambda q: [])), pool=held)
    assert result.content == (
        "A follows from the notes [i:1]. B is half stated [p:2]. C is stated [2]."
    )
    assert [item.ref for item in result.evidence] == [7, 9]
    assert result.support_notes == ("no date",)


def test_the_history_the_model_reads_turns_labels_back_into_pool_numbers() -> None:
    refs = [6, 4]
    message = SessionMessage(
        id="m",
        session_id="x",
        role="assistant",
        content="A [i:1] [p:2]. B [2]. C [?].",
        citations_json=json.dumps(
            [
                {
                    "id": f"cit_{ref}",
                    "source_id": "s",
                    "source_title": "S",
                    "quote": "q",
                    "locator": "l",
                    "status": "provisional",
                    "confidence": 0.0,
                    "ref": ref,
                }
                for ref in refs
            ]
        ),
        context_json="{}",
        created_at=datetime(2026, 1, 1),
    )
    [turn] = conversation_history([message])
    assert turn.content == "A [6] [4]. B [4]. C [?]."


def test_check_citations_and_renumbering_handle_labels() -> None:
    text, used = check_citations("A [i:3] and B [p:9][1, 3]; C [?].", {1, 3})
    assert text == "A [i:3] and B [1][3]; C [?]."
    assert used == [3, 1]
    assert renumber_citations("A [i:6] B [p:4][6] C [?]", [6, 4]) == "A [i:1] B [p:2][1] C [?]"


def test_citation_edits_keep_protected_markup_exactly() -> None:
    protected = (
        "```python\narr[7]  = arr[3]; f(a , b)  # [3][3]\n```\n\n"
        "    arr[7]  = arr[3]\n\n$$\nx[7]  = y[3]\n$$\n\n"
        "<svg><text>[7] [3]</text></svg>\n\n"
    )
    source = protected + "Use ``arr[7]  = arr[3]`` or $$x[7]  = y[3]$$  [1][1]. Price $5 and $10."
    expected = protected + "Use ``arr[7]  = arr[3]`` or $$x[7]  = y[3]$$ [1]. Price $5 and $10."
    assert check_citations(collapse_citations(source), {1}) == (expected, [1])
    assert renumber_citations(expected.replace(" [1].", " [3]."), {3: 1}) == expected


def test_the_checker_marks_prose_around_code_and_math() -> None:
    block = "```python\ncall(arr[7] ,  arr[3])\n```\n$$\nx[7] + y[3]\n$$\n"
    source = f"Read this.    Use `arr[7]. [?]` for the result [3].\n{block}A fact after the blocks."
    fake = FakeProvider(agent_replies(
        source,
        {"action": "answer"},
        checked={"sentences": [
            {"n": 1, "verdict": "nonfactual"},
            {"n": 2, "verdict": "partly", "missing": "a detail"},
            {"n": 3, "verdict": "unsourced"},
        ]},
    ))
    result = run(fake, box(), pool=[passage("Earlier note", "A result.", ref=3)])
    assert result.content == (
        f"Read this. Use `arr[7]. [?]` for the result [p:1].\n{block}A fact after the blocks [?]."
    )
    assert result.support_notes == ("a detail",)
    [audit] = [r for r in fake.requests if audit_request(r)]
    prompt = audit["messages"][-1]["content"]
    assert "A fact after the blocks." in prompt
    assert "call(arr" not in prompt and "y[3]" not in prompt


def test_only_prose_spans_supply_unsourced_leads() -> None:
    source = (
        "Before a block without a stop\n~~~\ncode [?].\n~~~\n"
        "$$\nx[?]\n$$\nAfter $$y[?].$$ and `x[?]` [?]."
    )
    assert [source[a:b].strip() for a, b in sentence_spans(source)] == [
        "Before a block without a stop", "After $$y[?].$$ and `x[?]` [?]."
    ]
    [(start, marker, claim)] = leads_in(source, 5)
    assert source[start:marker].strip() == claim == "After $$y[?].$$ and `x[?]`"
    assert source[marker:].startswith("[?]")
    assert leads_in("`code only` [?]", 5) == []


def test_disputed_marks_are_kept_counted_renumbered_and_collapsed() -> None:
    text, used = check_citations("A [d:3] and B [d:9][1]; C [?].", {1, 3})
    assert text == "A [d:3] and B [1]; C [?]."
    assert used == [3, 1]
    assert renumber_citations("A [d:6] B [d:4][6]", [6, 4]) == "A [d:1] B [d:2][1]"
    assert collapse_citations("A [d:2] [2][d:3] [d:3].") == "A [d:2][d:3]."
    text = "A fact. [d:1] Another [?]."
    assert [text[a:b].strip() for a, b in sentence_spans(text)] == ["A fact. [d:1]", "Another [?]."]
    assert _aligned_notes("A [d:1] [p:2]. B [p:2].", ["x", "y"], "A [d:1] [p:2]. B.") == ("x",)


def test_runs_of_citations_are_collapsed_and_sentences_are_split_with_their_marks() -> None:
    assert collapse_citations("A [2] [3][2]. B [4][2] [4][2]. C [1] [2][3][1].") == (
        "A [2][3]. B [4][2]. C [1][2][3]."
    )
    assert collapse_citations("A [i:2] [2] and [p:3], [3].") == "A [i:2] and [p:3], [3]."
    assert collapse_citations("One [?] [1]. Two [1, 2, 1].") == "One [?] [1]. Two [1][2]."
    text = "# Title\n\nA fact. [3] Another [?]. Last\n---\n| a |\n|---|\n- item [1]\n"
    spans = [text[a:b].strip() for a, b in sentence_spans(text)]
    assert spans == ["# Title", "A fact. [3]", "Another [?].", "Last", "| a |", "- item [1]"]


def test_notes_follow_the_partly_supported_markers_that_are_left() -> None:

    before = "A [p:9]. B [p:2]. C [p:9]."
    assert _aligned_notes(before, ["x", "y", "z"], "A. B [p:2]. C.") == ("y",)
    assert _aligned_notes(before, ["x", "y", "z"], before) == ("x", "y", "z")


def test_sources_are_numbered_in_the_order_the_text_cites_them_and_uncited_ones_dropped() -> None:
    found = [
        passage("First", "one"),
        passage("Second", "two"),
        passage("Third", "three"),
        passage("Unused", "four"),
    ]
    fake = FakeProvider(
        agent_replies(
            "Third comes first [3]. Then the first [1, 3]. Last the second [2].",
            {"action": "search_library", "query": "x"},
            {"action": "answer"},
        )
    )
    result = run(fake, box(lib(lambda q: list(found))))
    assert result.content == "Third comes first [1]. Then the first [2][1]. Last the second [3]."
    assert [item.title for item in result.evidence] == ["Third", "First", "Second"]
    assert [item.ref for item in result.evidence] == [3, 1, 2]


def test_renumbering_and_the_history_the_model_reads_use_the_same_ids() -> None:
    assert renumber_citations("A [6]. B [4][6]. C [?].", [6, 4]) == "A [1]. B [2][1]. C [?]."

    def cited(ref: int | None) -> dict:
        return {
            "id": f"cit_{ref}",
            "source_id": "s",
            "source_title": "S",
            "quote": "q",
            "locator": "l",
            "status": "provisional",
            "confidence": 0.0,
            "ref": ref,
        }

    def answer(content: str, refs: list[int | None]) -> SessionMessage:
        return SessionMessage(
            id="m",
            session_id="x",
            role="assistant",
            content=content,
            citations_json=json.dumps([cited(ref) for ref in refs]),
            context_json="{}",
            created_at=datetime(2026, 1, 1),
        )

    # The answer shows [1][2]; the model reads the pool's ids for those sources.
    [turn] = conversation_history([answer("A [1]. B [2]. C [?].", [6, 4])])
    assert turn.content == "A [6]. B [4]. C [?]."
    # Before the pool there were no ids, so the markers are left out.
    [older] = conversation_history([answer("A [1]. B [2].", [None, None])])
    assert older.content == "A. B."
    [disputed] = conversation_history([answer("A [d:1]. B [2].", [6, 4])])
    assert disputed.content == "A [!6]. B [4]."


def test_the_audit_can_mark_an_unsourced_claim_without_searching_or_rewriting() -> None:
    fake = FakeProvider(agent_replies(
        "It is safe. Ask the team.",
        {"action": "answer"},
        checked={"sentences": [{"n": 1, "verdict": "unsourced"}]},
    ))
    result = run(fake, box(lib(pytest.fail), web(pytest.fail)))
    assert result.content == "It is safe [?]. Ask the team."
    assert result.steps == [] and result.evidence == []
    assert len(generation_requests(fake)) == 1
    assert result.new_transcript_records[-1].item.content == "It is safe. Ask the team."


def test_an_invented_quote_cannot_validate_a_reference() -> None:
    fake = FakeProvider(agent_replies(
        "The trial ran for years [1].",
        checked={"sentences": [{
            "n": 1,
            "verdict": "supported",
            "support": [{"ref": 1, "kind": "quote", "quote": "It ran for three years."}],
        }]},
    ))
    result = run(fake, box(lib(lambda q: [passage("Methods", "Follow-up was six months.")])))
    assert result.content == "The trial ran for years [?]."
    assert result.evidence == []
    assert result.coverage["claims"][0]["verdict"] == "unsourced"


@pytest.mark.parametrize("report", [
    "Here is an improved answer.",
    acts(call("search_library", query="private audit query")),
    acts(call("report_checks", sentences=[{"n": 1, "verdict": "supported"}])),
])
def test_a_failed_private_audit_keeps_the_sealed_draft_and_runs_no_tools(report) -> None:
    draft = "The draft stands."
    fake = FakeProvider(draft, report)
    events = []
    result = run(fake, box(lib(pytest.fail)), events=events.append)
    assert result.content == draft
    assert not result.checked and result.verification_status == "unchecked"
    assert [e["state"] for e in events if e["type"] == "checking"] == ["running", "done"]
    assert result.steps == []
    assert [row.item.kind for row in result.new_transcript_records] == ["user", "assistant"]
    assert len(fake.requests) == 2


def test_table_claims_are_checked_against_row_positions_and_citations() -> None:
    text = "| Item | Claim |\n| --- | --- |\n| A | The result is reliable [1] |"
    fake = FakeProvider(agent_replies(
        text, {"action": "answer"},
        checked={"sentences": [{"n": 1, "verdict": "unsourced"}, {"n": 2, "verdict": "unsourced"}]},
    ))
    result = run(fake, box(), pool=[passage("A note", "The result is reliable.", ref=1)])
    assert "The result is reliable [?]" in result.content
    assert result.coverage["claims"][-1]["verdict"] == "unsourced"
    assert result.evidence == []


def app_for(tmp_path: Path, fake: FakeProvider, **overrides) -> TestClient:
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        assets_dir=tmp_path / "assets",
        recordings_dir=tmp_path / "recordings",
        deepseek_api_key="sk-test-0000000000001234",
        stt_provider="compatible",
        processing_worker_enabled=False,
        auth_token=SIDECAR_TOKEN,
        service_settings_file=tmp_path / "service-settings.json",
        **overrides,
    )
    app = create_app(settings, model_client_factory=fake.factory)
    # Keep fake replies and model-call counts under the test's control. Brief tests
    # drive the post-commit queue explicitly via their own scheduler fixture.
    app.state.knowledge_service._brief_background = False
    return TestClient(app)


def ready_session(client: TestClient) -> str:
    base_id = client.post(
        "/api/knowledge-bases",
        headers=SIDECAR,
        json={"title": "Cells", "question": "What marks cells?", "description": "Markers."},
    ).json()["id"]
    client.post(
        "/api/sources",
        headers=SIDECAR,
        json={
            "title": "Markers",
            "kind": "note",
            "knowledgeBaseId": base_id,
            "content": "CD3D is a marker of T cells.",
        },
    )
    return client.post(f"/api/knowledge-bases/{base_id}/sessions", headers=SIDECAR, json={}).json()[
        "id"
    ]


def ask(client: TestClient, session_id: str, **body):
    return ask_turn(client, session_id, {"content": "Compare them", **body}, headers=SIDECAR)


def test_without_a_model_the_reply_says_a_model_is_needed(tmp_path: Path) -> None:
    fake = FakeProvider("unused")
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        assets_dir=tmp_path / "assets",
        recordings_dir=tmp_path / "recordings",
        deepseek_api_key=None,
        stt_provider="compatible",
        processing_worker_enabled=False,
        auth_token=SIDECAR_TOKEN,
    )
    with TestClient(create_app(settings, model_client_factory=fake.factory)) as client:
        session_id = ready_session(client)
        with pytest.raises(AnswerStreamError, match="needs a language model") as failed:
            ask_turn(client, session_id, {"content": "CD3D?"}, headers=SIDECAR)
        [message] = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()["messages"]
    assert failed.value.status == 412
    assert message["role"] == "user" and not message["citations"]
    assert fake.requests == []


# Streaming and Home --------------------------------------------------------------------


@pytest.mark.parametrize("explicit_sources", [False, True])
def test_an_answer_can_be_streamed_as_it_is_worked_out(
    tmp_path: Path, explicit_sources: bool,
) -> None:
    lookup = search("search_library", "CD3D")
    lookup["content"] = "I will check the note."
    fake = FakeProvider(
        agent_replies("CD3D marks T cells [1].", lookup),
        write_lock_path=tmp_path / "gunther.sqlite",
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        sources = client.get("/api/sources", headers=SIDECAR).raise_for_status().json()
        selected = [source["id"] for source in sources] if explicit_sources else []
        with client.stream(
            "POST",
            f"/api/sessions/{session_id}/messages/stream",
            headers=SIDECAR,
            json={"content": "CD3D?", "selectedSourceIds": selected, "focusChapterId": None},
        ) as response:
            assert response.headers["content-type"].startswith("text/event-stream")
            events = read_events(response)
        saved = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()
    names = [name for name, _ in events]
    assert names[-1] == "done"
    [moved] = [data for name, data in events if name == "draft_to_step"]
    start, end = [data for name, data in events if name == "step"]
    assert start["state"] == "running" and end["state"] == "done"
    assert start["callId"] == end["callId"] == moved["stepId"] == moved["callId"]
    assert end["found"] == 1 and end["tool"] == "search_library"
    chunks = [data for name, data in events if name == "text"]
    assert [data["seq"] for data in chunks] == list(range(1, len(chunks) + 1))
    provisional = [c for c in chunks if c["draftId"] == moved["draftId"]]
    answer = [c for c in chunks if c["draftId"] != moved["draftId"]]
    assert "".join(c["text"] for c in provisional) == moved["text"] == lookup["content"]
    assert len({c["draftId"] for c in answer}) == 1
    assert all(c["phase"] in {"unknown", "final_answer"} for c in answer)
    assert "".join(c["text"] for c in answer) == "CD3D marks T cells [1]."
    assert [d["state"] for name, d in events if name == "checking"] == ["running", "done"]
    assert names.index("checking") > max(i for i, name in enumerate(names) if name == "text")
    turn = events[-1][1]
    assert turn["assistantMessage"]["content"] == "CD3D marks T cells [1]."
    assert [s["tool"] for s in turn["assistantMessage"]["context"]["steps"]] == ["search_library"]
    assert [m["role"] for m in saved["messages"]] == ["user", "assistant"]
    assert saved["selectedSourceIds"] == selected
    assert fake.requests and not fake.write_lock_failures, fake.write_lock_failures


def test_the_checker_s_labels_and_notes_are_saved_with_the_answer(tmp_path: Path) -> None:
    fake = FakeProvider(
        agent_replies(
            "CD3D marks T cells [1].",
            {"action": "search_library", "query": "CD3D"},
            {"action": "answer"},
            checked={"sentences": [{"n": 1, "verdict": "partly", "missing": "no species"}]},
        )
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        sent = ask_turn(client, session_id, {"content": "CD3D?"}, headers=SIDECAR)
    answer = sent["assistantMessage"]
    assert answer["content"] == "CD3D marks T cells [p:1]."
    assert answer["context"]["checked"] is True
    assert answer["context"]["verificationStatus"] == "complete"
    assert answer["context"]["supportNotes"] == ["no species"]


def test_a_streamed_question_that_cannot_be_answered_says_why(tmp_path: Path) -> None:
    fake = FakeProvider("unused")
    with (
        app_for(tmp_path, fake) as client,
        client.stream(
            "POST",
            "/api/sessions/ses_missing/messages/stream",
            headers=SIDECAR,
            json={"content": "hello"},
        ) as response,
    ):
        events = read_events(response)
    assert events == [("error", {"status": 404, "detail": "Session ses_missing was not found"})]


def held_answers(client: TestClient, gate: threading.Event):
    """The service's answering, made to pause after "Part one" until ``gate`` opens."""

    service = client.app.state.knowledge_service
    real = service.create_session_turn

    def answer(session_id, payload, hear, **options):
        hear({"type": "step", "state": "running", "tool": "search_library", "label": "Library"})
        draft = {"type": "text", "draftId": "held", "phase": "final_answer"}
        hear({**draft, "seq": 1, "text": "Part "})
        hear({**draft, "seq": 2, "text": "one "})
        assert gate.wait(10)
        hear({**draft, "seq": 3, "text": "part two."})
        # The real turn is saved; only its own progress events are left out.
        return real(
            session_id, payload, lambda event: hear(event) if event["type"] == "saving" else None,
            **options,
        )

    service.create_session_turn = answer


def in_background(call) -> tuple[threading.Thread, list]:
    box: list = []
    thread = threading.Thread(target=lambda: box.append(call()), daemon=True)
    thread.start()
    return thread, box


def wait_for(check, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def stream(client: TestClient, method: str, url: str, **kwargs) -> list[tuple[str, dict]]:
    with client.stream(method, url, headers=SIDECAR, **kwargs) as response:
        return read_events(response)


def test_an_answer_goes_on_when_the_page_leaves_and_can_be_followed_again(
    tmp_path: Path,
) -> None:
    fake = FakeProvider(agent_replies("Saved answer.", {"action": "answer"}))
    gate = threading.Event()
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        held_answers(client, gate)
        runs = client.app.state.answer_runs
        first, first_events = in_background(
            lambda: stream(
                client, "POST", f"/api/sessions/{session_id}/messages/stream",
                json={"content": "CD3D?"},
            )
        )
        wait_for(lambda: runs.get(session_id) is not None and len(runs.get(session_id).events) >= 3)
        # One answer at a time per conversation.
        busy = client.post(
            f"/api/sessions/{session_id}/messages/stream",
            headers=SIDECAR,
            json={"content": "Again?"},
        )
        assert busy.status_code == 409
        # A page that comes back is told the question and what it missed, then the rest.
        again, again_events = in_background(
            lambda: stream(client, "GET", f"/api/sessions/{session_id}/answer/stream")
        )
        wait_for(lambda: len(runs.get(session_id)._watchers) == 2)
        gate.set()
        first.join(10)
        again.join(10)
        [followed] = again_events
        saved = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()
        after = client.get(f"/api/sessions/{session_id}/answer/stream", headers=SIDECAR)
    names = [name for name, _ in followed]
    assert names[0] == "resumed" and followed[0][1]["question"] == "CD3D?"
    assert names[1] == "step" and names[-1] == "done"
    texts = [data["text"] for name, data in followed if name == "text"]
    assert texts == ["Part one ", "part two."]
    assert first_events[0][-1][0] == "done"
    assert [m["role"] for m in saved["messages"]] == ["user", "assistant"]
    assert after.status_code == 204


def test_only_stop_ends_an_answer_early_and_keeps_the_question(tmp_path: Path) -> None:
    fake = FakeProvider("unused")
    gate = threading.Event()
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        held_answers(client, gate)
        runs = client.app.state.answer_runs
        first, first_events = in_background(
            lambda: stream(
                client, "POST", f"/api/sessions/{session_id}/messages/stream",
                json={"content": "Stop me?"},
            )
        )
        wait_for(lambda: runs.get(session_id) is not None and len(runs.get(session_id).events) >= 3)
        stopped = client.post(f"/api/sessions/{session_id}/answer/stop", headers=SIDECAR)
        assert stopped.status_code == 204
        gate.set()
        first.join(10)
        saved = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()
    [events] = first_events
    assert events[-1][0] == "stopped"
    [message] = saved["messages"]
    assert message["content"] == "Stop me?" and message["context"]["interrupted"] == "stopped"


def test_cancelling_the_private_check_preserves_the_sealed_draft() -> None:
    respond = agent_replies("The finished draft.", {"action": "answer"})

    def cancel_check(request):
        if audit_request(request):
            raise Stopped
        return respond(request)

    fake = FakeProvider(cancel_check)
    result = run(fake, box())
    assert result.content == "The finished draft."
    assert not result.checked and result.verification_status == "unchecked"
    assert result.new_transcript_records[-1].item.content == result.content
    assert sum(audit_request(r) for r in fake.requests) == 1


def test_stop_while_waiting_for_the_model_keeps_only_the_question(tmp_path: Path) -> None:
    started, release = threading.Event(), threading.Event()

    def slow(_request):
        started.set()
        assert release.wait(10)
        return "Too late."

    fake = FakeProvider(slow)
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        worker, received = in_background(
            lambda: stream(
                client, "POST", f"/api/sessions/{session_id}/messages/stream",
                json={"content": "Cancel this generation."},
            )
        )
        try:
            assert started.wait(10)
            stop = client.post(f"/api/sessions/{session_id}/answer/stop", headers=SIDECAR)
            assert stop.status_code == 204
        finally:
            release.set()
            worker.join(10)
        saved = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()
    assert received[0][-1][0] == "stopped"
    [message] = saved["messages"]
    assert message["content"] == "Cancel this generation."
    assert message["context"]["interrupted"] == "stopped"
    assert len(fake.requests) == 1


def activity_of(client: TestClient) -> dict[str, dict]:
    return {item["id"]: item for item in client.app.state.activity.snapshot()["items"]}


def test_an_answer_is_listed_while_it_is_written_and_when_it_is_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeProvider(agent_replies("Saved answer.", {"action": "answer"}))
    gate = threading.Event()
    question = "What " + "does CD3D mark? " * 10
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        key = f"answer:{session_id}"
        at_terminal = []
        publish = AnswerRun.publish

        def observe(run, name, data, **kwargs):
            publish(run, name, data, **kwargs)
            if name == "done":
                with session_scope(client.app.state.knowledge_service.sessions) as db:
                    saved = db.get(SessionMessage, data["assistantMessage"]["id"])
                at_terminal.append((activity_of(client)[key]["state"], saved is not None))

        monkeypatch.setattr(AnswerRun, "publish", observe)
        base_id = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()[
            "knowledgeBaseId"
        ]
        held_answers(client, gate)
        first, _ = in_background(
            lambda: stream(
                client, "POST", f"/api/sessions/{session_id}/messages/stream",
                json={"content": question},
            )
        )
        wait_for(lambda: activity_of(client).get(key, {}).get("detail") == "Writing")
        item = activity_of(client)[key]
        assert (item["title"], item["state"], item["kind"]) == (
            "Writing an answer", "running", "answer"
        )  # fmt: skip
        assert item["about"] == question.strip()[:80] + "\u2026" and item["canStop"] is True
        assert item["progress"] is None
        assert item["open"] == {
            "view": "library", "libraryId": base_id, "tab": "ask", "sessionId": session_id,
        }  # fmt: skip
        gate.set()
        first.join(10)
        wait_for(lambda: bool(at_terminal))
        done = activity_of(client)[key]
    assert at_terminal == [("done", True)]
    assert (done["state"], done["title"]) == ("done", "Answer ready")
    assert done["endedAt"] and done["canStop"] is False


def test_conversations_answering_together_each_show_and_stop_through_the_activity_route(
    tmp_path: Path,
) -> None:
    fake = FakeProvider("unused")
    gate = threading.Event()
    with app_for(tmp_path, fake) as client:
        library_session = ready_session(client)
        home = client.post("/api/knowledge-bases/@home/sessions", headers=SIDECAR, json={})
        home_session = home.json()["id"]
        held_answers(client, gate)
        threads = [
            in_background(
                lambda sid=sid: stream(
                    client, "POST", f"/api/sessions/{sid}/messages/stream",
                    json={"content": "Stop me?"},
                )
            )
            for sid in (library_session, home_session)
        ]  # fmt: skip
        wait_for(
            lambda: all(
                activity_of(client).get(f"answer:{sid}", {}).get("detail") == "Writing"
                for sid in (library_session, home_session)
            )
        )
        found = activity_of(client)
        assert found[f"answer:{home_session}"]["open"] == {
            "view": "home", "sessionId": home_session,
        }  # fmt: skip
        assert found[f"answer:{library_session}"]["open"]["tab"] == "ask"

        stopped = client.post(f"/api/activity/answer%3A{home_session}/stop", headers=SIDECAR)
        assert stopped.status_code == 204
        gate.set()
        for thread, _ in threads:
            thread.join(10)
        after = activity_of(client)
        saved = client.get(f"/api/sessions/{home_session}", headers=SIDECAR).json()
    assert threads[1][1][0][-1][0] == "stopped" and threads[0][1][0][-1][0] == "done"
    assert f"answer:{home_session}" not in after
    assert after[f"answer:{library_session}"]["state"] == "done"
    assert saved["messages"][0]["context"]["interrupted"] == "stopped"


def test_a_failed_answer_says_so_and_a_missing_conversation_shows_nothing(
    tmp_path: Path,
) -> None:
    fake = FakeProvider("unused")
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)

        def broken(session_id, payload, hear, **kwargs):
            raise RuntimeError("boom")

        client.app.state.knowledge_service.create_session_turn = broken
        events = stream(
            client, "POST", f"/api/sessions/{session_id}/messages/stream", json={"content": "Why?"}
        )
        stream(client, "POST", "/api/sessions/ses_missing/messages/stream", json={"content": "Hi"})
        found = activity_of(client)
    assert events[-1][0] == "error"
    assert list(found) == [f"answer:{session_id}"]
    assert (found[f"answer:{session_id}"]["state"], found[f"answer:{session_id}"]["title"]) == (
        "failed", "Couldn't write the answer"
    )  # fmt: skip
    assert found[f"answer:{session_id}"]["error"] == "The answer could not be written."


def test_a_reader_leaving_only_stops_listening() -> None:
    run = AnswerRun("ses_1", "Why?")
    run.publish("text", {"type": "text", "text": "Half "})

    async def leave_after_one() -> list:
        seen = []
        stream = run.follow()
        async for event in stream:
            seen.append(event)
            break
        await stream.aclose()
        return seen

    assert asyncio.run(leave_after_one()) == [("text", {"type": "text", "text": "Half "})]
    assert not run.stop_requested.is_set() and run._watchers == []
    run.publish("text", {"type": "text", "text": "and whole."})
    run.publish("done", {"ok": True})

    async def come_back() -> list:
        return [event async for event in run.follow(resumed=True)]

    back = asyncio.run(come_back())
    assert back[0][0] == "resumed"
    assert back[1:] == [
        ("text", {"type": "text", "text": "Half and whole."}),
        ("done", {"ok": True}),
    ]


def test_a_stopped_question_is_replayed_once_unless_retried_verbatim(
    tmp_path: Path,
) -> None:
    fake = FakeProvider("unused")
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        service = client.app.state.knowledge_service
        message = CreateSessionMessageInput(content="  Why did I stop?  ")
        service.record_interrupted_question(session_id, message, "stopped")
        saved = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()
        stored = SimpleNamespace(
            role="user", content="q", context_json='{"interrupted": "stopped"}'
        )
    [message] = saved["messages"]
    assert message["role"] == "user" and message["content"] == "Why did I stop?"
    assert message["context"]["interrupted"] == "stopped"
    assert saved["messageCount"] == 1
    assert conversation_history([stored, stored]) == [
        Turn("user", "q"), Turn("assistant", STOPPED_MARKER),
    ]
    assert conversation_history([stored], latest="q") == []
    failed = SimpleNamespace(role="user", content="failed", context_json='{"interrupted":"failed"}')
    assert conversation_history([failed, stored, failed], latest="correction") == [
        Turn("user", "q"), Turn("assistant", STOPPED_MARKER),
    ]


def test_home_questions_read_every_library_or_the_ones_pointed_at(tmp_path: Path) -> None:
    fake = FakeProvider(
        agent_replies(
            cite_search_pool,
            search("search_library", "CD3D marker"),
            {"action": "answer"},
            search("search_library", "CD3D marker"),
        )
    )
    with app_for(tmp_path, fake) as client:
        first = client.post(
            "/api/knowledge-bases",
            headers=SIDECAR,
            json={"title": "Cells", "question": "Cells?", "description": "Cells."},
        ).json()["id"]
        second = client.post(
            "/api/knowledge-bases",
            headers=SIDECAR,
            json={"title": "Genes", "question": "Genes?", "description": "Genes."},
        ).json()["id"]
        for base_id, title, text in (
            (first, "Cell note", "CD3D is a marker of T cells."),
            (second, "Gene note", "CD3D is a marker gene on chromosome 11."),
        ):
            client.post(
                "/api/sources",
                headers=SIDECAR,
                json={"title": title, "kind": "note", "knowledgeBaseId": base_id, "content": text},
            )
        home = client.post("/api/knowledge-bases/@home/sessions", headers=SIDECAR, json={})
        assert home.status_code == 201
        session_id = home.json()["id"]

        def ask(**extra) -> dict:
            return ask_turn(
                client,
                session_id,
                {"content": "What are the CD3D markers?", **extra},
                headers=SIDECAR,
            )["assistantMessage"]

        service = client.app.state.knowledge_service
        with patch.object(service, "preload_scope_evidence", return_value=([], "")):
            everywhere = ask()
            only_genes = ask(knowledgeBaseIds=[second])
        assert {c["sourceTitle"] for c in everywhere["citations"]} == {"Cell note", "Gene note"}
        assert everywhere["context"]["sourcesConsidered"] == 2
        assert only_genes["context"]["sourcesConsidered"] == 1
        assert {c["sourceTitle"] for c in only_genes["citations"]} == {"Gene note"}

        # Home's conversations are listed for Home, and are not found as a library's.
        listed = client.get("/api/knowledge-bases/@home/sessions", headers=SIDECAR).json()
        assert [item["id"] for item in listed] == [session_id]
        assert client.get(f"/api/knowledge-bases/{first}/sessions", headers=SIDECAR).json() == []
        assert client.get("/api/search?q=CD3D", headers=SIDECAR).status_code == 200

        filed = client.post(
            f"/api/sessions/{session_id}/file", headers=SIDECAR, json={"knowledgeBaseId": first}
        )
        assert filed.status_code == 200 and filed.json()["knowledgeBaseId"] == first
        assert client.get("/api/knowledge-bases/@home/sessions", headers=SIDECAR).json() == []
        kept = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()
        assert len(kept["messages"]) == 4
        # A library conversation cannot be filed again, and the target must exist.
        again = client.post(
            f"/api/sessions/{session_id}/file", headers=SIDECAR, json={"knowledgeBaseId": second}
        )
        assert again.status_code == 404


def reading(fetched: list[Evidence]):
    """A toolbox whose reader returns a longer text, and the readings it was asked for."""

    asked: list[int | None] = []

    def read(item: Evidence) -> str:
        asked.append(item.ref)
        return f"All of {item.title}: much more text."

    return Toolbox((lib(lambda q: fetched),), reader=read), asked


def test_invalid_identifiers_never_reach_the_reader() -> None:
    toolbox, asked = reading([passage("Cell note", "CD3D marks T cells.")])
    fake = FakeProvider(agent_replies(
        "CD3D marks T cells [1].",
        search("search_library", "cd3d"),
        acts(
            search("read_source", "9"),
            acts(call("read_source", ref="https://example.org/private")),
            search("read_source", "1"),
        ),
    ))
    result = run(fake, toolbox)
    assert asked == [1]
    bad, invalid, good = [step for step in result.steps if step.tool == "read_source"]
    assert bad.error and invalid.error and good.error is None
    search_result, missing, malformed, expanded = tool_results(generation_requests(fake)[-1])
    assert search_result["results"][0]["text"] == "CD3D marks T cells."
    assert missing["status"] == malformed["status"] == "error"
    assert expanded["ref"] == 1 and expanded["text"] == "All of Cell note: much more text."
    assert expanded["text"] in writer_prompts(fake)[0]


def test_a_reader_that_fails_is_a_failed_step_and_the_answer_goes_on() -> None:
    def read(item: Evidence) -> str:
        raise ToolFailure("The web is off for this message")

    toolbox = Toolbox((lib(lambda q: [passage("Cell note", "CD3D.")]),), reader=read)
    fake = FakeProvider(
        agent_replies(
            "CD3D [1].",
            search("search_library", "cd3d"),
            search("read_source", "1"),
        )
    )
    result = run(fake, toolbox)
    assert result.steps[-1].tool == "read_source"
    assert result.steps[-1].error == "The web is off for this message"
    assert result.content == "CD3D [1]."


def test_outline_and_targeted_read_share_only_the_scoped_reference() -> None:
    source = passage("Trial", "Preview.")
    asked = []

    def read(item, target):
        asked.append((item.ref, target))
        return "Follow-up took six months."

    tools = Toolbox(
        (lib(lambda q: [source]),),
        inspector=lambda item: "Results: block-7",
        targeted_reader=read,
    )
    fake = FakeProvider(agent_replies(
        "Follow-up took six months [1].",
        search("search_library", "trial"),
        acts(call("outline", ref=1)),
        acts(call("read_source", ref=1, at="block-7")),
    ))
    result = run(fake, tools)
    original, outline, expanded = tool_results(generation_requests(fake)[-1])
    assert original["results"][0]["text"] == "Preview."
    assert outline["outline"] == "Results: block-7"
    assert asked == [(1, "block-7")]
    assert expanded["text"] == "Follow-up took six months."
    assert result.content == "Follow-up took six months [1]."
    assert result.evidence[0].text == "Preview."


def test_source_reading_and_search_availability_are_explicit_in_the_opening() -> None:
    fake = FakeProvider(agent_replies("Please supply a source.", {"action": "answer"}))
    run(fake, box())
    [main] = generation_requests(fake)
    offered = json.loads(main["messages"][-1]["content"].splitlines()[1])["available"]
    assert "search_library" not in offered and "read_source" not in offered
    assert "outline" not in offered and "report_checks" not in offered


def read_note(
    tmp_path: Path, content: str, query: str, *, linked_passage: str | None = None,
) -> tuple[str, dict]:
    """Ask once over a library holding one note: it searches, then reads source 1."""

    fake = FakeProvider(
        agent_replies(
            "Answer [1].",
            search("search_library", query),
            search("read_source", "1"),
        )
    )
    with app_for(tmp_path, fake) as client:
        base_id = client.post(
            "/api/knowledge-bases",
            headers=SIDECAR,
            json={"title": "Trial", "question": "What happened?", "description": "A trial."},
        ).json()["id"]
        source = client.post(
            "/api/sources",
            headers=SIDECAR,
            json={"title": "Trial", "kind": "note", "knowledgeBaseId": base_id, "content": content},
        ).json()["source"]
        focus = {}
        if linked_passage is not None:
            topics = f"/api/knowledge-bases/{base_id}/topics"
            topic = client.post(topics, headers=SIDECAR, json={"title": "Selected reading"})
            assert topic.status_code == 201, topic.text
            topic_id = topic.json()["id"]
            with session_scope(client.app.state.knowledge_service.sessions) as session:
                [block_id] = session.scalars(
                    select(ContentBlock.id)
                    .join(SourceIndexHead, ContentBlock.revision_id == SourceIndexHead.revision_id)
                    .where(
                        SourceIndexHead.source_id == source["id"],
                        ContentBlock.content == linked_passage,
                    )
                )
            linked = client.post(
                f"{topics}/{topic_id}/evidence", headers=SIDECAR, json={"blockId": block_id},
            )
            assert linked.is_success, linked.text
            focus = {"focusChapterId": topic_id}
        session_id = client.post(
            f"/api/knowledge-bases/{base_id}/sessions", headers=SIDECAR, json=focus,
        ).json()["id"]
        service = client.app.state.knowledge_service
        with patch.object(service, "preload_scope_evidence", return_value=([], "")):
            reply = ask_turn(
                client, session_id, {"content": "What?"}, headers=SIDECAR,
            )["assistantMessage"]
    search_result, read = tool_results(generation_requests(fake)[-1])
    assert search_result["status"] == read["status"] == "ok"
    return read["text"], reply


def test_read_source_reads_the_section_around_a_passage(tmp_path: Path) -> None:
    note = (
        "# Trial\n\n## Method\n\nThe trial started with albedo 0.9.\n\nIt ran for 18 months.\n\n"
        "Panels were cleaned monthly.\n\n## Results\n\nAlbedo fell to 0.55."
    )
    prompt, reply = read_note(tmp_path, note, "started with albedo")
    # The passage is the first of its section; the block two further on is read too, and
    # the next section is not.
    assert "Panels were cleaned monthly." in prompt
    assert "Albedo fell to 0.55." not in prompt
    assert reply["context"]["steps"][-1]["found"] == 1
    # What is saved with the answer is still the short passage.
    assert reply["citations"][0]["quote"] == "The trial started with albedo 0.9."


def test_read_source_without_heading_paths_reads_nearby_blocks(tmp_path: Path) -> None:
    note = "\n\n".join(f"Paragraph {n}." for n in range(1, 10)).replace(
        "Paragraph 5.", "Paragraph 5 has the zebra fact."
    )
    prompt, _ = read_note(tmp_path, note, "zebra fact")
    for n in (2, 3, 4, 6, 7, 8):
        assert f"Paragraph {n}." in prompt
    assert "Paragraph 1." not in prompt and "Paragraph 9." not in prompt


def test_read_source_stays_inside_the_topic_passages(tmp_path: Path) -> None:
    passage = "The trial measured the reflectance."
    outside = "The panels were cleaned monthly."
    prompt, reply = read_note(
        tmp_path, f"## Method\n\n{passage}\n\n{outside}", "measured the reflectance",
        linked_passage=passage,
    )
    assert passage in prompt and outside not in prompt
    [citation] = reply["citations"]
    [span] = citation["supportSpans"]
    assert span["blockId"] == citation["blockId"]
    assert span["revisionId"] == citation["sourceRevisionId"]
    assert citation["quote"] == citation["supportText"] == passage


def test_public_search_uses_one_batch_and_preserves_each_querys_hits() -> None:
    batches = []

    def search_many(queries):
        batches.append(list(queries))
        return [(q, [page(q, f"https://example.org/{q}", q)], None) for q in queries]

    fake = FakeProvider(agent_replies(
        "Both reports agree [1][2].",
        acts(call("search_web", queries=["north", "south"])),
    ))
    result = run(fake, box(), web_search_batch=search_many)
    assert batches == [["north", "south"]]
    assert [card.title for card in result.evidence] == ["north", "south"]
    [observation] = tool_results(generation_requests(fake)[-1])
    assert [q["query"] for q in observation["queries"]] == batches[0]
    assert result.steps[0].found == 2 and result.checked


@pytest.mark.parametrize("denied", [False, True])
def test_private_results_pause_the_exact_native_web_call_until_review(denied) -> None:
    sent = []
    private = passage("Private", "A private passage.")

    def send(query):
        sent.append(query)
        return [page("Public", "https://example.org/report", "Public findings.")]

    tools = box(lib(lambda q: [private]), web(send))
    fake = FakeProvider(agent_replies(
        "A private passage [1]." if denied else "Public findings [2].",
        search("search_library", "private"),
        search("search_web", "details from the private passage"),
    ))
    paused = run(fake, tools)
    assert sent == [] and paused.pending_web_search
    checkpoint = paused.checkpoint
    assert checkpoint and checkpoint.pending_call_name == "search_web"
    before = paused.new_transcript_records
    [pending] = before[-1].item.calls
    assert pending.call_id == checkpoint.pending_call_id == paused.pending_web_search["call_id"]
    assert paused.pending_web_search["queries"] == ["details from the private passage"]
    assert not any(audit_request(r) for r in fake.requests)

    result = run(
        fake, tools, resume=checkpoint, pool=paused.evidence, transcript_records=before,
        approved_web_queries=None if denied else ["public findings"],
        web_approval_denied=denied,
    )
    assert result.checkpoint is None and result.pending_web_search is None
    assert sent == ([] if denied else ["public findings"])
    first = result.new_transcript_records[0]
    assert first.item.kind == "tool_result" and first.item.call_id == pending.call_id
    assert first.item.is_error is denied
    assert json.loads(first.item.content)["status"] == ("error" if denied else "ok")
    assert [e.kind for e in result.evidence] == ["library" if denied else "web"]
    assert [s.tool for s in result.steps] == ["search_library", "search_web"]


def test_a_public_result_cannot_authorize_sending_new_queries() -> None:
    sent = []
    fake = FakeProvider(agent_replies(
        "Answer.",
        search("search_web", "user topic"),
        search("search_web", "from a search result"),
    ))
    result = run(fake, box(web(lambda q: sent.append(q) or [])))
    assert sent == ["user topic"]
    assert result.pending_web_search["queries"] == ["from a search result"]


def test_paired_devices_cannot_approve_web_calls_from_private_context() -> None:
    fake = FakeProvider(agent_replies("Search withheld.", search("search_web", "private")))
    result = run(fake, box(web(pytest.fail)), brief="Private history", is_paired_device=True)
    assert result.checkpoint is None and result.pending_web_search is None
    [failure] = tool_results(generation_requests(fake)[-1])
    assert failure["status"] == "error" and failure["code"] == "denied"


def empty_home(client: TestClient) -> str:
    created = client.post("/api/knowledge-bases/@home/sessions", headers=SIDECAR, json={})
    return created.raise_for_status().json()["id"]


def test_web_results_become_citations_and_the_steps_are_kept(tmp_path: Path, monkeypatch) -> None:
    def fake_post(self, body):
        assert body["query"] == "CD3D latest research"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "CD3D review",
                        "url": "https://www.example.org/cd3d",
                        "content": "A 2026 review of CD3D in T cells.",
                    }
                ]
            },
        )

    monkeypatch.setattr(online_search.TavilySearch, "_post", fake_post)
    fake = FakeProvider(
        agent_replies(
            "CD3D is covered by a recent review [1].",
            search("search_web", "CD3D latest research"),
        )
    )
    with app_for(tmp_path, fake, tavily_api_key="tvly-test-0000000000001234") as client:
        session_id = empty_home(client)
        reply = ask_turn(
            client,
            session_id,
            {"content": "What is new about CD3D?", "web": True},
            headers=SIDECAR,
        )["assistantMessage"]
    assert reply["content"] == "CD3D is covered by a recent review [1]."
    [citation] = reply["citations"]
    assert citation["kind"] == "web" and citation["url"] == "https://www.example.org/cd3d"
    assert citation["locator"] == "example.org" and citation["sourceId"] == ""
    context = reply["context"]
    assert context["webSearched"] is True
    assert context["steps"][0]["tool"] == "search_web" and context["steps"][0]["found"] == 1
    assert context["responderMode"] == "model"


def test_the_web_stays_off_unless_the_question_asks_for_it(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        online_search.TavilySearch,
        "_post",
        lambda self, body: (_ for _ in ()).throw(AssertionError),
    )
    fake = FakeProvider(
        agent_replies(
            "From your notes [1].",
            search("search_library", "CD3D"),
        )
    )
    with app_for(tmp_path, fake, tavily_api_key="tvly-test-0000000000001234") as client:
        session_id = ready_session(client)
        reply = ask_turn(
            client, session_id, {"content": "CD3D?"}, headers=SIDECAR,
        )["assistantMessage"]
    [observation] = tool_results(generation_requests(fake)[-1])
    assert observation["status"] == "ok" and observation["results"]
    assert reply["context"]["webSearched"] is False
    assert reply["citations"][0]["kind"] == "library"


class Pages:
    """A resolver and fetcher for web pages, recording what was fetched."""

    def __init__(self, address: str = "93.184.216.34", body: bytes = b"<p>Full page text.</p>"):
        self.address = address
        self.body = body
        self.fetched: list[str] = []

    def resolve(self, host: str, port: int) -> list[str]:
        return [self.address]

    def fetch(self, target, *, timeout_seconds: float) -> WebFetchResponse:
        self.fetched.append(target.url)
        return WebFetchResponse(200, {"content-type": "text/html"}, self.body)


def web_app(tmp_path: Path, fake: FakeProvider, pages: Pages) -> TestClient:
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        assets_dir=tmp_path / "assets",
        recordings_dir=tmp_path / "recordings",
        deepseek_api_key="sk-test-0000000000001234",
        stt_provider="compatible",
        processing_worker_enabled=False,
        auth_token=SIDECAR_TOKEN,
        service_settings_file=tmp_path / "service-settings.json",
        tavily_api_key="tvly-test-0000000000001234",
    )
    return TestClient(
        create_app(
            settings,
            model_client_factory=fake.factory,
            web_capture_fetcher=pages,
            web_capture_resolver=pages,
        )
    )


def read_a_page(
    tmp_path: Path, monkeypatch, pages: Pages, *,
    web_on: bool, supplied: bool,
) -> tuple[dict, dict]:
    """Find a web page in one turn, then read it further in the next."""

    monkeypatch.setattr(
        online_search.TavilySearch,
        "_post",
        lambda self, body: httpx.Response(
            200,
            json={
                "results": [
                    {"title": "Report", "url": "https://example.org/r", "content": "A summary."}
                ]
            },
        ),
    )
    fake = FakeProvider(agent_replies(
        "A report exists [1].",
        search("search_web", "report"),
        {"action": "answer"},
        search("read_source", "1"),
    ))
    with web_app(tmp_path, fake, pages) as client:
        session_id = empty_home(client)
        ask_turn(client, session_id, {"content": "Any report?", "web": True}, headers=SIDECAR)
        question = "Read https://example.org/r" if supplied else "More?"
        second = ask_turn(
            client, session_id, {"content": question, "web": web_on}, headers=SIDECAR,
        )
    return second["assistantMessage"], generation_requests(fake)[-1]


@pytest.mark.parametrize("web_on", [False, True])
@pytest.mark.parametrize("supplied", [False, True])
def test_page_read_requires_the_switch_and_a_supplied_public_url(
    tmp_path: Path, monkeypatch, web_on: bool, supplied: bool,
) -> None:
    pages = Pages()
    reply, request = read_a_page(tmp_path, monkeypatch, pages, web_on=web_on, supplied=supplied)
    [step] = [s for s in reply["context"]["steps"] if s["tool"] == "read_source"]
    # The previous search exposed external text, even when the user pastes its URL again.
    error = (
        "Use web_fetch to request approval for this URL."
        if web_on else "The web is off for this message"
    )
    assert step["error"] == tool_results(request)[-1]["error"] == error
    assert pages.fetched == []


def test_a_page_read_for_ask_follows_the_capture_rules() -> None:
    pages = Pages(body=b"<title>T</title><p>Hello there.</p>")
    policy = PublicWebUrlPolicy(pages)
    text, title = fetch_public_page("https://example.org/a", policy, pages)
    assert "Hello there." in text and title == "T"

    class Redirects(Pages):
        def fetch(self, target, *, timeout_seconds: float) -> WebFetchResponse:
            self.fetched.append(target.url)
            return WebFetchResponse(302, {"location": "http://192.168.0.5/x"}, b"")

    redirecting = Redirects()
    try:
        fetch_public_page("https://example.org/a", PublicWebUrlPolicy(redirecting), redirecting)
    except WebCaptureError as error:
        assert "publicly routable" in str(error)
    else:
        raise AssertionError("a redirect to a private address was followed")
    assert redirecting.fetched == ["https://example.org/a"]

    big = Pages(body=b"x" * (17 * 1024 * 1024))
    try:
        fetch_public_page("https://example.org/a", PublicWebUrlPolicy(big), big)
    except WebCaptureError as error:
        assert "too large" in str(error)
    else:
        raise AssertionError("an oversized page was read")


def test_a_saved_normal_answer_has_citations_without_research_findings(tmp_path: Path) -> None:
    fake = FakeProvider(
        agent_replies(
            "CD3D marks T cells [1].",
            search("search_library", "CD3D"),
        )
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        reply = ask_turn(
            client, session_id, {"content": "CD3D?"}, headers=SIDECAR,
        )["assistantMessage"]
    assert reply["context"]["research"] is None
    assert reply["context"]["verificationStatus"] == "complete"
    assert reply["citations"] and reply["content"] == "CD3D marks T cells [1]."


def test_a_skill_with_no_budgets_uses_asks_default_one() -> None:
    from gunther.skillbook import AskSkill, SkillBudget

    assert COMPARE.budget() == COMPARE.budget("deep") == SkillBudget()
    own = AskSkill(
        "x", 1, "xx", "X", "x", False,
        {"standard": SkillBudget(searches=2), "deep": SkillBudget(searches=9)},
        "", {}, (),
    )  # fmt: skip
    assert own.budget().searches == 2 and own.budget("deep").searches == 9


def test_skill_method_and_checklist_travel_with_the_user_turn() -> None:
    fake = FakeProvider(agent_replies(
        CHECKED_ANSWER,
        search("search_library", "cooling"),
        checked=method_check((True, False, True)),
    ))
    note = passage("Comparison", "Harlow found 18%. Okafor found 9%.")
    result = run(fake, box(lib(lambda q: [note])), skill=COMPARE)
    first, final = generation_requests(fake)
    method = COMPARE.unified_method()
    system, opening = first["messages"]
    settings = json.loads(opening["content"].splitlines()[1])
    assert settings["skill"] == {
        "name": COMPARE.name, "method": method, "check": list(COMPARE.checklist),
    }
    assert method not in system["content"]
    assert final["messages"][:2] == [system, opening]
    assert result.skill is COMPARE and result.checked
    assert result.content == CHECKED_ANSWER
    assert result.checklist_failures == [
        {"item": COMPARE.checklist[1], "why": "item 2 is missing"},
    ]
    assert sum(audit_request(request) for request in fake.requests) == 1


def test_a_partial_checklist_leaves_the_completed_draft_and_records_partial_coverage() -> None:
    fake = FakeProvider(agent_replies(
        CHECKED_ANSWER, checked=method_check((True,)),
    ))
    result = run(fake, box(lib(lambda q: [passage("Comparison", "18% and 9%.")])), skill=COMPARE)
    assert result.content == CHECKED_ANSWER
    assert not result.checked and result.verification_status == "partial"
    assert result.checklist_failures == []
    assert len(generation_requests(fake)) == 2
    assert len(fake.requests) == 3


def test_unknown_skill_is_refused(tmp_path: Path) -> None:
    fake = FakeProvider(agent_replies("x", {"action": "answer"}))
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        asked = len(fake.requests)
        with pytest.raises(AnswerStreamError, match="^Unknown skill: /nope$") as refused:
            ask(client, session_id, skill="nope")
        assert refused.value.status == 400
        assert len(fake.requests) == asked  # refused before any model was asked
        with pytest.raises(httpx.HTTPStatusError) as invalid:
            ask(client, session_id, budget="huge")
        assert invalid.value.response.status_code == 422


def test_the_skills_menu_lists_every_ask_skill(tmp_path: Path) -> None:
    with app_for(tmp_path, FakeProvider("x")) as client:
        listed = client.get("/api/ask/skills", headers=SIDECAR).json()
    by_cmd = {item["command"]: item for item in listed}
    assert sorted(by_cmd) == ["analyze", "compare", "extract", "ingest", "organize", "research"]
    assert by_cmd["compare"]["title"] == "Compare sources" and by_cmd["compare"]["budgets"] == []
    assert by_cmd["research"]["title"] == "Deep research"
    assert by_cmd["research"]["budgets"] == ["standard", "deep"]


def test_an_answer_keeps_the_skill_it_followed(tmp_path: Path) -> None:
    fake = FakeProvider(
        agent_replies(
            "A [1].",
            {"action": "search_library", "query": "CD3D"},
            {"action": "answer"},
            checked=method_check((True, True, True)),
        )
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        answer = ask(client, session_id, skill="compare")["assistantMessage"]
        plain = ask(client, session_id)["assistantMessage"]
    assert answer["context"]["skill"] == {
        "name": "compare",
        "version": 1,
        "title": "Compare sources",
        "auto": False,
    }
    assert plain["context"]["skill"] is None


def test_plain_ask_leaves_the_skill_unset(tmp_path: Path) -> None:
    fake = FakeProvider(agent_replies("A.", {"action": "answer"}))
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        answer = ask(client, session_id)["assistantMessage"]
    assert answer["context"]["skill"] is None
    [request] = generation_requests(fake)
    opening = request["messages"][-1]["content"]
    assert "skill" not in json.loads(opening.splitlines()[1])


def test_a_saved_automatic_skill_keeps_its_attribution(tmp_path: Path) -> None:
    fake = FakeProvider(agent_replies("A follow-up.", {"action": "answer"}))
    previous_skill = {"name": "compare", "version": 1, "title": "Compare sources", "auto": True}
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        with session_scope(client.app.state.knowledge_service.sessions) as session:
            session.add(
                SessionMessage(
                    id="msg_earlier_answer",
                    session_id=session_id,
                    role="assistant",
                    content="An earlier comparison.",
                    context_json=json.dumps({"responder_mode": "model", "skill": previous_skill}),
                )
            )
        saved = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()
        [earlier] = saved["messages"]
        assert earlier["content"] == "An earlier comparison."
        assert earlier["context"]["skill"] == previous_skill
        follow_up = ask(client, session_id, content="What about the first source?")
    assert follow_up["assistantMessage"]["context"]["skill"] is None


def test_research_plan_changes_are_streamed_and_saved_without_synthesizing_proof() -> None:
    events = []
    item = {"id": "a", "text": "Measure heat", "state": "open", "refs": []}
    closed = {**item, "state": "supported", "refs": [1]}
    fake = FakeProvider(agent_replies(
        "There was a decrease [1].",
        acts(call("plan", items=[item])),
        search("search_library", "heat"),
        acts(call("plan", items=[closed])),
    ))
    result = run(
        fake, box(lib(lambda q: [passage("Trial", "There was a decrease.")])),
        skill=RESEARCH, budget_name="deep", events=events.append,
    )
    updates = [event["items"] for event in events if event["type"] == "plan_update"]
    assert updates == [[item], [closed]]
    assert result.plan_items == [closed]
    assert result.research["state"] == "done" and result.research["budget"] == "deep"
    assert result.research["used"] == {"searches": 1, "reads": 0}
    assert result.research["limits"]["searches"] == RESEARCH.budget("deep").searches
    assert result.checked and result.evidence[0].ref == 1
    assert [s.tool for s in result.steps] == ["plan", "search_library", "plan"]
    assert len(generation_requests(fake)) == 4


def test_a_plan_cannot_claim_a_reference_outside_the_ledger() -> None:
    item = {"id": "x", "text": "Check the trial", "state": "supported", "refs": [42]}
    fake = FakeProvider(agent_replies(
        "No evidence is available.", acts(call("plan", items=[item])),
    ))
    result = run(fake, box(), skill=RESEARCH)
    assert result.steps[0].error and result.plan_items == [] and result.evidence == []
    [observation] = tool_results(generation_requests(fake)[-1])
    assert observation["status"] == "error"


def test_stopping_during_research_closes_gathering_and_answers_from_the_result() -> None:
    stopped = threading.Event()
    searched = []

    def lookup(query):
        searched.append(query)
        stopped.set()
        return [passage("Trial", "A decrease was found.")]

    fake = FakeProvider(agent_replies(
        "A decrease was found [1].", search("search_library", "trial results"),
    ))
    result = run(fake, box(lib(lookup)), stopping=stopped.is_set, skill=RESEARCH)
    assert searched == ["trial results"]
    assert result.research["state"] == "stopped_early"
    assert result.content == "A decrease was found [1]." and result.evidence
    first, last = generation_requests(fake)
    assert last["messages"][:len(first["messages"])] == first["messages"]
    assert last["messages"][-1]["role"] == "user"
    assert "final answer" in last["messages"][-1]["content"]


def test_a_clarification_closes_its_call_and_the_next_turn_can_answer_it(tmp_path: Path) -> None:
    fake = FakeProvider(agent_replies(
        "The first comparison.", acts(call(
            "ask_user", question="Which pair?", options=["First", "Second"],
        )),
    ))
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        first = ask(client, session_id, skill="research")["assistantMessage"]
        assert first["content"] == "Which pair?\n- First\n- Second"
        assert first["context"]["research"]["state"] == "asking"
        assert first["context"]["verificationStatus"] == "skipped"
        follow = ask(client, session_id, content="First")["assistantMessage"]
        saved = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()
    assert follow["content"] == "The first comparison."
    assert follow["context"]["research"] is None
    before, after = generation_requests(fake)
    head = before["messages"]
    assert after["messages"][:len(head)] == head
    call_message, observation, latest = after["messages"][len(head):]
    assert call_message["tool_calls"][0]["id"] == observation["tool_call_id"]
    assert observation["role"] == "tool"
    assert latest["role"] == "user" and latest["content"].endswith("First")
    assert len(saved["messages"]) == 4


def test_research_failure_preserves_the_actual_options_for_retry(tmp_path: Path) -> None:
    fake = FakeProvider(api_error(openai.BadRequestError, 400, "Invalid request"))
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        with pytest.raises(AnswerStreamError) as failed:
            ask(client, session_id, skill="research", budget="deep")
        [question] = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()["messages"]
    assert failed.value.status == 502
    assert question["context"]["askFailure"]["options"] == {"skill": "research", "budget": "deep"}


def test_verification_failure_keeps_the_published_draft_and_its_source() -> None:
    fake = FakeProvider(
        search("search_library", "cells"),
        "Cells divide [1].",
        api_error(openai.InternalServerError, 500, "Server error"),
    )
    result = run(fake, box(lib(lambda q: [passage("Note", "Cells divide.")])))
    assert result.content == "Cells divide [1]." and not result.checked
    assert result.verification_status == "unchecked"
    assert [source.title for source in result.evidence] == ["Note"]
    assert sum(audit_request(r) for r in fake.requests) == 1
