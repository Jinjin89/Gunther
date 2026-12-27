"""Ask's agent: tools, the source pool, cited answers, and claims from the model's own knowledge."""

import asyncio
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
import pytest
from fake_models import (
    FakeProvider,
    agent_replies,
    api_error,
    gateway,
    is_framing,
    is_grading_notes,
    is_looking_up,
    is_planning,
    is_revising,
    is_sentence_checking,
    model,
)
from fastapi.testclient import TestClient
from sqlalchemy import select

from evals.sse import AnswerStreamError, ask_turn, read_events
from gunther import online_search, trace
from gunther.agent import CORE_SYSTEM, FORMAT, WRITE_STAGE, AskAgent, writer_prompt
from gunther.answer_runs import AnswerRun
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
from gunther.llm import Turn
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
    chosen = gateway(fake)
    model = chosen.models[0]
    return AskAgent(chosen).run(question, list(history), toolbox, model, "high", **kwargs)


def writer_prompts(fake: FakeProvider) -> list[str]:
    return [
        str(r["messages"][-1]["content"])
        for r in fake.requests
        if r["messages"][0]["content"] == CORE_SYSTEM
        and WRITE_STAGE in r["messages"][-1]["content"]
    ]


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


def test_small_talk_needs_no_search_and_no_sources() -> None:
    fake = FakeProvider(agent_replies("Hi! What shall we look into?", {"action": "answer"}))
    result = run(fake, box(lib(lambda q: [passage("A", "x")])), "hi")
    assert result.content == "Hi! What shall we look into?"
    assert result.evidence == [] and result.steps == []
    assert len(writer_prompts(fake)) == 1


def test_library_question_searches_with_a_rewritten_query_then_answers_with_citations() -> None:
    searched: list[str] = []

    def search_library(query: str) -> list[Evidence]:
        searched.append(query)
        return [
            passage("Cell note", "CD3D is a marker of T cells."),
            passage("Other", "Unrelated."),
        ]

    fake = FakeProvider(
        agent_replies(
            "CD3D marks T cells [1]. Nothing else [7].",
            {"action": "search_library", "query": "T cell marker CD3D"},
            {"action": "answer"},
        )
    )
    history = [Turn("user", "Tell me about CD3D"), Turn("assistant", "It is a gene.")]
    result = run(fake, box(lib(search_library)), "and T cells?", history)
    assert searched == ["T cell marker CD3D"]
    assert result.content == "CD3D marks T cells [1]. Nothing else."
    assert [(item.title, item.ref) for item in result.evidence] == [("Cell note", 1)]
    assert result.steps[0].found == 2
    assert "[1] (library · Cell note · line 1)" in writer_prompts(fake)[0]
    # The planner saw the conversation, to resolve "and T cells?".
    planning = next(r for r in fake.requests if is_planning(r))
    assert any(m["content"] == "Tell me about CD3D" for m in planning["messages"])


def test_when_nothing_is_found_the_writer_is_still_asked_to_help() -> None:
    fake = FakeProvider(
        agent_replies(
            "I looked for that in your library and found nothing.",
            {"action": "search_library", "query": "quantum gravity"},
            {"action": "answer"},
        )
    )
    result = run(
        fake,
        box(lib(lambda q: []), notes=("the web was not searched: the Web toggle is off",)),
    )
    assert result.content.startswith("I looked for that")
    prompt = writer_prompts(fake)[0]
    assert "none of the searches found anything relevant" in prompt
    assert "the web was not searched: the Web toggle is off" in prompt


def test_tool_failures_are_reported_and_only_offered_tools_are_listed() -> None:
    def broken_web(query: str) -> list[Evidence]:
        raise ToolFailure("Tavily did not accept the API key.")

    fake = FakeProvider(
        agent_replies(
            "I could not reach the web.",
            {"action": "search_web", "query": "latest release"},
            {"action": "answer"},
        )
    )
    result = run(fake, box(web(broken_web)))
    planning = next(r for r in fake.requests if is_planning(r))
    assert "search_web: the public web" in str(planning["messages"][-1]["content"])
    assert result.steps[0].error == "Tavily did not accept the API key."
    assert "failed: Tavily did not accept the API key." in writer_prompts(fake)[0]

    fake = FakeProvider(agent_replies("ok", {"action": "answer"}))
    run(fake, box(lib(lambda q: [])))
    prompt = str(next(r for r in fake.requests if is_planning(r))["messages"][-1]["content"])
    assert "search_web" not in prompt


def test_a_search_is_never_repeated_and_the_loop_stops() -> None:
    calls: list[str] = []

    def search_library(query: str) -> list[Evidence]:
        calls.append(query)
        return []

    same = {"action": "search_library", "query": "same words"}
    fake = FakeProvider(agent_replies("Answer.", same))
    result = run(fake, box(lib(search_library)))
    assert calls == ["same words"]
    assert result.content == "Answer."


def test_an_unreadable_plan_falls_back_to_searching_the_first_tool_as_asked() -> None:
    calls: list[str] = []

    def replies(request):
        return "not json at all" if is_planning(request) else "Answer from the note [1]."

    def search_library(query: str) -> list[Evidence]:
        calls.append(query)
        return [passage("Cell note", "CD3D is a marker of T cells.")]

    result = run(FakeProvider(replies), box(lib(search_library)), "What marks T cells?")
    assert calls == ["What marks T cells?"]
    assert result.content == "Answer from the note [1]."


def test_a_model_that_cannot_answer_returns_its_error_not_an_invented_reply() -> None:
    fake = FakeProvider(api_error(openai.RateLimitError, 429, "Insufficient Balance"))
    result = run(fake, box(lib(lambda q: [passage("A", "x")])))
    assert (
        result.error
        == "DeepSeek is busy or out of credit (Insufficient Balance). Try again shortly."
    )
    assert result.content == ""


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
    prompt = writer_prompts(fake)[0]
    assert "[4] (library · Cell note" in prompt and "[6] (library · Lung note" in prompt
    planning = next(r for r in fake.requests if is_planning(r))
    assert "[5] web · Site" in str(planning["messages"][-1]["content"])


def test_a_follow_up_can_answer_from_the_pool_without_searching() -> None:
    held = [passage("Cell note", "CD3D marks T cells.", ref=2)]
    calls: list[str] = []
    fake = FakeProvider(agent_replies("In short: CD3D [2].", {"action": "answer"}))
    result = run(fake, box(lib(lambda q: calls.append(q) or [])), "shorter", pool=held)
    assert calls == [] and result.steps == []
    assert [item.ref for item in result.evidence] == [2]


def facts(*numbers: int) -> dict:
    """A checker that lists these sentences as facts with no source."""
    return {"sentences": [{"n": n, "verdict": "unsourced"} for n in numbers]}


def claim_run(lookups: dict, found: list[Evidence], answer: str, listed: tuple[int, ...] = (1,)):
    fake = FakeProvider(
        agent_replies(answer, {"action": "answer"}, lookups=lookups, checked=facts(*listed))
    )
    result = run(fake, box(lib(lambda q: list(found))), "Tell me")
    return fake, result


def test_a_claim_from_the_models_own_knowledge_gets_a_source_when_one_is_found() -> None:
    fake, result = claim_run(
        {"claims": [{"claim": 1, "supports": [1], "contradicts": []}]},
        [passage("Physics", "Water boils at 100 C at sea level.")],
        "Water boils at 100 C [?]. It is a common fact.",
    )
    assert result.content == "Water boils at 100 C [1]. It is a common fact."
    assert [(item.ref, item.kind) for item in result.evidence] == [(1, "library")]
    assert any("Checked your library" in step.label for step in result.steps)
    assert sum(is_looking_up(r) for r in fake.requests) == 1


def test_lookup_follows_an_unverified_mark_on_the_next_line() -> None:
    answer = "Water boils at 100 C at sea level.\n[?]"
    fake, result = claim_run(
        {"claims": [{"claim": 1, "supports": [1], "contradicts": []}]},
        [page("Physics", "https://a.org/p", "Water boils at 100 C at sea level.")],
        answer,
    )
    assert result.content == "Water boils at 100 C at sea level.\n[1]"
    [claim] = result.coverage["claims"]
    assert claim["verdict"] == "supported"
    assert sum(is_looking_up(r) for r in fake.requests) == 1
    assert leads_in("A fact.\n\n[?]", 1) == []
    assert leads_in("A fact.\n```\nx\n```\n[?]", 1) == []


def test_a_claim_with_no_source_stays_marked_and_a_contradicted_one_is_kept_as_disputed() -> None:
    _, result = claim_run(
        {"claims": [{"claim": 1, "supports": [], "contradicts": []}]},
        [page("Other", "https://a.org/o", "Unrelated.")],
        "It is likely so [?].",
    )
    assert result.content == "It is likely so [?]." and result.evidence == []

    _, result = claim_run(
        {"claims": [{"claim": 2, "supports": [], "contradicts": [1]}]},
        [page("Physics", "https://a.org/p", "Water boils at 90 C on this mountain.")],
        "Intro [?]. Water boils at 100 C here [?]. Closing.",
        (1, 2),
    )
    assert result.content == "Intro [?]. Water boils at 100 C here [d:1]. Closing."
    assert any("marked disputed (Physics)" in note for note in result.notes)
    assert [(item.ref, item.title) for item in result.evidence] == [(1, "Physics")]


def test_a_claim_left_with_no_source_and_no_marker_is_found_and_checked() -> None:
    answer = "The marker is CD3D [1]. Water boils at 100 C. It was named in 1990."
    fake = FakeProvider(
        agent_replies(
            answer,
            {"action": "search_library", "query": "cd3d"},
            {"action": "answer"},
            checked={
                "sentences": [
                    {"n": 1, "verdict": "supported"},
                    {"n": 2, "verdict": "unsourced"},
                    {"n": 3, "verdict": "unsourced"},
                ]
            },
        )
    )
    result = run(fake, box(lib(lambda q: [passage("Cell note", "CD3D marks T cells.")])))
    assert (
        result.content
        == "The marker is CD3D [1]. Water boils at 100 C [?]. It was named in 1990 [?]."
    )
    assert result.checked
    assert sum(is_sentence_checking(r) for r in fake.requests) == 1
    # The marked claims were looked up together, after the check, in one call.
    assert sum(is_looking_up(r) for r in fake.requests) == 1
    # A sentence the writer already marked is left alone, however the checker judges it.
    fake = FakeProvider(
        agent_replies(
            "It is so [?].",
            {"action": "answer"},
            checked={"sentences": [{"n": 1, "verdict": "unsourced"}]},
        )
    )
    assert run(fake, box(lib(lambda q: []))).content == "It is so [?]."


def test_at_most_a_few_claims_are_looked_up_and_style_never_overrides_the_rules() -> None:
    fake, result = claim_run(
        {"claims": []},
        [page("X", "https://a.org/x", "x")],
        "A [?]. B [?]. C [?]. D [?].",
        (1, 2, 3, 4),
    )
    [request] = [r for r in fake.requests if is_looking_up(r)]
    prompt = str(request["messages"][-1]["content"])
    assert "Claim 3:" in prompt and "Claim 4:" not in prompt
    assert sum(1 for step in result.steps if step.label.startswith("Checked")) == 3
    assert result.content == "A [?]. B [?]. C [?]. D [?]."
    concise = writer_prompt("concise")
    assert "As short as the question allows" in concise and "the rules win" in concise
    assert writer_prompt("nonsense") == writer_prompt("balanced")
    assert "[?]" in CORE_SYSTEM and "right after the claim" in CORE_SYSTEM
    assert "Never put [?] on a sentence that cites a source" in CORE_SYSTEM


def test_a_statement_about_the_sources_marked_by_the_writer_is_not_looked_up_or_removed() -> None:
    fake = FakeProvider(
        agent_replies(
            "The sources give no figure for offices [?]. Trials covered flats [1].",
            {"action": "search_library", "query": "offices"},
            {"action": "answer"},
            checked={
                "sentences": [{"n": 1, "verdict": "nonfactual"}, {"n": 2, "verdict": "supported"}]
            },
            lookups={"claims": [{"claim": 1, "contradicts": [1]}]},
        )
    )
    result = run(fake, box(lib(lambda q: [passage("Trial", "Trials covered flats.")])))
    assert result.content == "The sources give no figure for offices [?]. Trials covered flats [1]."
    assert not any(is_looking_up(r) for r in fake.requests)
    assert not any(step.label.startswith("Checked") for step in result.steps)
    assert not result.notes


def test_a_fact_written_from_memory_is_looked_up_when_the_checker_lists_it() -> None:
    fake = FakeProvider(
        agent_replies(
            "Water boils at 100 C [?]. The sources give no figure for offices [?].",
            {"action": "answer"},
            checked=facts(1),
            lookups={"claims": [{"claim": 1, "supports": [1]}]},
        )
    )
    result = run(
        fake, box(lib(lambda q: [passage("Physics", "Water boils at 100 C.")]))
    )
    assert result.content == "Water boils at 100 C [1]. The sources give no figure for offices [?]."
    [request] = [r for r in fake.requests if is_looking_up(r)]
    assert "Claim 1: Water boils at 100 C" in str(request["messages"][-1]["content"])
    assert "Claim 2" not in str(request["messages"][-1]["content"])


def test_look_ups_are_judged_in_one_call() -> None:
    fake, _ = claim_run(
        {"claims": []},
        [page("X", "https://a.org/x", "x")],
        "A [?]. B [?]. C [?].",
        (1, 2, 3),
    )
    assert sum(is_looking_up(r) for r in fake.requests) == 1
    prompt = str(next(r for r in fake.requests if is_looking_up(r))["messages"][-1]["content"])
    assert all(f"Claim {k}: " in prompt for k in (1, 2, 3))


def test_a_verified_translation_skips_gathering_and_checking() -> None:
    answer = "Water boils at 100 °C."
    fake = FakeProvider(agent_replies(
        answer, {"action": "answer", "quote": "水在 100 °C 时沸腾"},
    ))
    result = run(fake, box(lib(pytest.fail)), "Translate into English:\n水在 100 °C 时沸腾。")
    assert result.content == answer and result.rework and not result.checked
    assert result.coverage["status"] == "skipped" and not result.steps
    assert not any(is_sentence_checking(r) or is_looking_up(r) for r in fake.requests)
    assert "add no new facts" in writer_prompts(fake)[0]
    assert "any existing [n] citations" in writer_prompts(fake)[0]


def test_a_pasted_footnote_does_not_link_to_a_coincidentally_numbered_source() -> None:
    quote = "The trial ended in May [1]."
    fake = FakeProvider(agent_replies(
        "试验于五月结束 [1][d:1][!1][2].", {"quote": quote, "actions": []},
    ))
    result = run(
        fake, box(), f"Translate: {quote}",
        history=[Turn("user", "When?"), Turn("assistant", "Another event was in June [1].")],
        pool=[passage("Other event", "June.", 1), passage("Other report", "July.", 2)],
    )
    assert result.rework and result.content == "试验于五月结束 [1]."
    assert not result.evidence and not result.checked
    assert "Other event" not in writer_prompts(fake)[0]


def test_a_pasted_selection_from_the_last_answer_keeps_the_original_link() -> None:
    quote = "The trial ended in May [1]."
    fake = FakeProvider(agent_replies("Ended in May [1][2].", {"action": "answer", "quote": quote}))
    source = passage("Trial", "May.", 37)
    result = run(
        fake, box(), f"Shorten: {quote}", requested_refs={37},
        history=[Turn("user", "When?"), Turn("assistant", "The trial ended in May [37].")],
        pool=[passage("Other event", "June.", 1), source],
    )
    assert result.rework and result.content == "Ended in May [1]."
    assert result.evidence == [source]


def test_a_dispute_from_history_requires_a_fresh_verdict_and_leaves_code_intact() -> None:
    fake = FakeProvider(agent_replies(
        "The trial ended [!7]. See `[!7]`.", {"action": "answer"},
        checked={"sentences": [
            {"n": 1, "verdict": "supported"}, {"n": 2, "verdict": "nonfactual"},
        ]},
    ))
    result = run(fake, box(), pool=[passage("Trial", "The trial ended.", 7)])
    [check] = [r for r in fake.requests if is_sentence_checking(r)]
    assert "The trial ended [7]." in check["messages"][-1]["content"]
    assert result.content == "The trial ended [1]. See `[!7]`."
    assert result.checked and result.evidence[0].ref == 7


def test_a_rework_reply_is_not_looked_up_either() -> None:
    # Checks follow the same decision as searching: a marked claim in a rework reply keeps
    # its mark and nothing is searched for it.
    searched = []
    fake = FakeProvider(
        agent_replies(
            "Shorter: it boils at 100 C [?].",
            {"action": "answer", "quote": "it boils at 100 C"},
            lookups={"claims": [{"claim": 1, "supports": [1]}]},
        )
    )
    result = run(
        fake,
        box(web(lambda q: searched.append(q) or [page("Physics", "https://a.org/p", "x")])),
        "Shorten this: At sea level, it boils at 100 C [?].",
    )
    assert result.content == "Shorter: it boils at 100 C [?]."
    assert searched == []
    assert not any(is_sentence_checking(r) or is_looking_up(r) for r in fake.requests)


def test_a_factual_reply_with_no_search_is_still_checked() -> None:
    fake = FakeProvider(
        agent_replies(
            "Water boils at 100 C.",
            {"action": "answer"},
            checked={"sentences": [{"n": 1, "verdict": "unsourced"}]},
        )
    )
    result = run(fake, box(lib(lambda q: [])))
    assert result.checked and result.content == "Water boils at 100 C [?]."
    assert sum(is_sentence_checking(r) for r in fake.requests) == 1


def test_a_citation_the_source_does_not_support_becomes_unverified_and_is_looked_up() -> None:
    fake = FakeProvider(
        agent_replies(
            "CD3D marks B cells [1], and it is sparse [1][1].",
            {"action": "search_library", "query": "cd3d"},
            {"action": "answer"},
            checked={"sentences": [{"n": 1, "verdict": "not"}]},
        )
    )
    result = run(fake, box(lib(lambda q: [passage("Cell note", "CD3D marks T cells.")])))
    assert result.content == "CD3D marks B cells, and it is sparse [?]."
    assert result.evidence == []
    assert sum(is_looking_up(r) for r in fake.requests) == 1
    checking = next(r for r in fake.requests if is_sentence_checking(r))
    prompt = str(checking["messages"][-1]["content"])
    assert "(1) CD3D marks B cells [1]" in prompt and "[1] (library · Cell note" in prompt


def test_unsourced_sentences_found_by_the_checker_are_marked_and_looked_up() -> None:
    def lookup(request: dict) -> dict:
        supports = [1] if "[1] Physics:" in request["messages"][-1]["content"] else []
        return {"claims": [{"claim": 1, "supports": supports}]}

    web_queries: list[str] = []
    fake = FakeProvider(
        agent_replies(
            "The marker is CD3D [1]. Water boils at 100 C.",
            {"action": "search_library", "query": "cd3d"},
            {"action": "answer"},
            checked={"sentences": [{"n": 2, "verdict": "unsourced"}]},
            lookups=lookup,
        )
    )

    def library(query):
        if "boils" in query.lower():
            return [passage("Physics", "Water boils at 100 C.")]
        return [passage("Cell note", "CD3D marks T cells.")]

    def online(query):
        web_queries.append(query)
        return [page("Web Physics", "https://a.org/p", "Water boils at 100 C.")]

    result = run(fake, box(lib(library), web(online)))
    assert result.content == "The marker is CD3D [1]. Water boils at 100 C [2]."
    assert [item.kind for item in result.evidence] == ["library", "library"]
    assert web_queries == []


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


def test_a_failed_check_keeps_the_answer_and_says_so() -> None:
    inner = agent_replies("Water boils at 100 C.", {"action": "answer"})

    def replies(request):
        if is_sentence_checking(request):
            return api_error(openai.RateLimitError, 429, "Insufficient Balance")
        return inner(request)

    result = run(FakeProvider(replies), box(lib(lambda q: [])))
    assert result.content == "Water boils at 100 C." and not result.checked
    assert any(note.startswith("Citations were not checked:") for note in result.notes)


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
    checking = next(r for r in fake.requests if is_sentence_checking(r))
    prompt = str(checking["messages"][-1]["content"])
    assert "(3) A fact after the blocks." in prompt
    assert "call(arr" not in prompt and "y[3]" not in prompt


def test_the_checker_uses_the_table_row_offsets_to_find_unverified_marks() -> None:
    text = (
        "| Syntax | Claim | Syntax |\n| --- | --- | --- |\n"
        "| `open | The result is reliable [1] [?] | close` |"
    )
    fake = FakeProvider(agent_replies(
        text,
        {"action": "answer"},
        checked={"sentences": [{"n": 2, "verdict": "supported"}]},
    ))
    result = run(fake, box(), pool=[passage("A note", "The result is reliable.", ref=1)])
    row = next(claim for claim in result.coverage["claims"] if claim.get("tableRow") == [0, 2])
    assert row["refs"] == [1]
    assert row["verdict"] == "unsourced"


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


def test_writer_prompt_puts_the_format_before_style() -> None:
    assert writer_prompt("concise").startswith(f"{WRITE_STAGE}\n\n{FORMAT}\n\nStyle: ")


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


# Through the API ----------------------------------------------------------------------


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
    return TestClient(create_app(settings, model_client_factory=fake.factory))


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
            {
                "action": "search_web",
                "query": "CD3D latest research",
            },
            {"action": "answer"},
        )
    )
    with app_for(tmp_path, fake, tavily_api_key="tvly-test-0000000000001234") as client:
        session_id = ready_session(client)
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
            {"action": "search_library", "query": "CD3D"},
            {"action": "answer"},
        )
    )
    with app_for(tmp_path, fake, tavily_api_key="tvly-test-0000000000001234") as client:
        session_id = ready_session(client)
        reply = ask_turn(
            client, session_id, {"content": "CD3D?"}, headers=SIDECAR,
        )["assistantMessage"]
    planning = next(r for r in fake.requests if is_planning(r))
    assert "search_web:" not in planning["messages"][-1]["content"]
    assert "the web was not searched" not in writer_prompts(fake)[0]
    assert reply["context"]["webSearched"] is False
    assert reply["citations"][0]["kind"] == "library"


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
    fake = FakeProvider(
        agent_replies(
            "CD3D marks T cells [1].",
            {"action": "search_library", "query": "CD3D"},
            {"action": "answer"},
        ),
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
    assert names[-1] == "done" and "intent" not in names
    steps = [data for name, data in events if name == "step"]
    assert [s["state"] for s in steps] == ["running", "done", "running", "done"]
    assert steps[1]["found"] == 1
    assert all(s["tool"] == "check" and s["label"] == "Checked citations" for s in steps[2:])
    assert steps[-1]["error"] == "Citation checking was partial."
    assert "".join(data["text"] for name, data in events if name == "text") == (
        "CD3D marks T cells [1]."
    )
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
    assert answer["context"]["supportNotes"] == ["no species"]


def test_rejected_and_looked_up_claims_reload_without_draft_marker_state(tmp_path: Path) -> None:
    fake = FakeProvider(
        agent_replies(
            "CD3D marks B cells [1]. CD3D marks T cells [?].",
            {"action": "search_library", "query": "CD3D"},
            {"action": "answer"},
            checked={"sentences": [{"n": 1, "verdict": "not"}, {"n": 2, "verdict": "unsourced"}]},
            lookups={"claims": [{"claim": 2, "supports": [1]}]},
        )
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        sent = ask_turn(client, session_id, {"content": "CD3D?"}, headers=SIDECAR)
        saved = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()
    for answer in (sent["assistantMessage"], saved["messages"][-1]):
        assert answer["content"] == "CD3D marks B cells [?]. CD3D marks T cells [1]."
        claims = answer["context"]["coverage"]["claims"]
        assert [row["verdict"] for row in claims] == ["not", "supported"]
        assert all("has_unsourced" not in row for row in claims)


def test_notes_follow_the_partly_supported_markers_that_are_left() -> None:
    from gunther.citations import _aligned_notes

    before = "A [p:9]. B [p:2]. C [p:9]."
    assert _aligned_notes(before, ["x", "y", "z"], "A. B [p:2]. C.") == ("y",)
    assert _aligned_notes(before, ["x", "y", "z"], before) == ("x", "y", "z")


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

    def answer(session_id, payload, hear):
        hear({"type": "step", "state": "running", "tool": "search_library", "label": "Library"})
        hear({"type": "text", "text": "Part "})
        hear({"type": "text", "text": "one "})
        assert gate.wait(10)
        hear({"type": "text", "text": "part two."})
        # The real turn is saved; only its own progress events are left out.
        return real(
            session_id, payload, lambda event: hear(event) if event["type"] == "saving" else None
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


def test_stop_while_waiting_for_another_requests_cache_probe(tmp_path, monkeypatch):
    probing, waiting, release = threading.Event(), threading.Event(), threading.Event()

    def reply(request):
        if request.get("prompt_cache_key") == "owner":
            probing.set()
            assert release.wait(10)
        return "OK"

    target = model("custom", kind="compatible")
    fake = FakeProvider(reply)
    models = gateway(fake, target)
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        client.app.state.knowledge_service.models = models
        owner, owner_result = in_background(
            lambda: models.complete(target, system="", messages="Owner", cache_key="owner")
        )
        try:
            assert probing.wait(5)
            probe = models._cache_key_probes[target.ref]
            wait = probe.wait

            def observe_wait(timeout=None):
                waiting.set()
                return wait(timeout)

            monkeypatch.setattr(probe, "wait", observe_wait)
            worker, received = in_background(
                lambda: stream(
                    client, "POST", f"/api/sessions/{session_id}/messages/stream",
                    json={"content": "Do not dispatch this question."},
                )
            )
            assert waiting.wait(5)
            stop = client.post(f"/api/sessions/{session_id}/answer/stop", headers=SIDECAR)
            assert stop.status_code == 204
        finally:
            release.set()
            owner.join(10)
        worker.join(10)
    assert owner_result[0].text == "OK"
    assert received[0][-1][0] == "stopped"
    assert [r["prompt_cache_key"] for r in fake.requests] == ["owner"]


def test_stop_during_parallel_checks_cancels_queued_work_and_json_repairs(tmp_path: Path) -> None:
    release = threading.Event()
    answer = " ".join(f"Claim {n}." for n in range(81))
    respond = agent_replies(answer, {"action": "answer"})

    def reply(request):
        if is_sentence_checking(request):
            assert release.wait(10)
            return "malformed"
        return respond(request)

    fake = FakeProvider(reply)
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        worker, received = in_background(
            lambda: stream(
                client, "POST", f"/api/sessions/{session_id}/messages/stream",
                json={"content": "Check these claims."},
            )
        )
        try:
            wait_for(lambda: sum(is_sentence_checking(r) for r in fake.requests) == 4)
            stop = client.post(f"/api/sessions/{session_id}/answer/stop", headers=SIDECAR)
            assert stop.status_code == 204
        finally:
            release.set()
            worker.join(10)
        saved = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()
    [events] = received
    assert events[-1][0] == "stopped"
    assert [e["state"] for _, e in events if e.get("tool") == "check"] == ["running"]
    assert sum(is_sentence_checking(r) for r in fake.requests) == 4
    [question] = saved["messages"]
    assert question["context"]["interrupted"] == "stopped"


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

        def observe(run, name, data):
            publish(run, name, data)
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

        def broken(session_id, payload, hear):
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
            "Both notes agree [1][2].",
            {"action": "search_library", "query": "CD3D marker"},
            {"action": "answer"},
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

        everywhere = ask()
        assert {c["sourceTitle"] for c in everywhere["citations"]} == {"Cell note", "Gene note"}
        assert everywhere["context"]["sourcesConsidered"] == 2
        only_genes = ask(knowledgeBaseIds=[second])
        assert only_genes["context"]["sourcesConsidered"] == 1
        assert {c["sourceTitle"] for c in only_genes["citations"]} <= {"Gene note"}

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


def test_library_hits_about_something_else_are_dropped_before_the_answer() -> None:
    hits = [
        passage("T cell note", "CD3D marks T cells."),
        passage("Lung note", "AT2 cells make surfactant."),
    ]
    fake = FakeProvider(
        agent_replies(
            "AT2 cells make surfactant [1].",
            {"action": "search_library", "query": "lung epithelium"},
            {"action": "answer"},
            relevant=[2],
        )
    )
    result = run(fake, box(lib(lambda q: list(hits))), "lung epithelial markers?")
    assert [item.title for item in result.evidence] == ["Lung note"]
    assert result.steps[0].found == 1
    prompt = writer_prompts(fake)[0]
    assert "Lung note" in prompt and "T cell note" not in prompt


def test_unreadable_plan_falls_back_and_ungraded_hits_reach_the_writer() -> None:
    def replies(request):
        if is_planning(request) or is_grading_notes(request):
            return "not json"
        return "CD3D marks T cells [1]."

    kept, events = trace.Trace(), []
    with trace.tracing(kept):
        result = run(FakeProvider(replies), box(lib(lambda q: [passage("Cell note", "CD3D")])),
                     events=events.append)
    assert result.content == "CD3D marks T cells [1]."
    assert [item.title for item in result.evidence] == ["Cell note"]
    assert result.work is None and result.steps[-1].query == "What marks T cells?"
    assert any(step["kind"] == "plan" and step.get("failed") for step in kept.steps)
    assert any(step["kind"] == "grade" and step.get("error") for step in kept.steps)
    assert any(event.get("tool") == "grade" and event.get("error") for event in events)


def test_another_tool_can_be_tried_when_the_first_finds_nothing_relevant() -> None:
    web_queries: list[str] = []

    def search_web(query: str) -> list[Evidence]:
        web_queries.append(query)
        return [
            page("Lung atlas", "https://example.org/lung", "AT1, AT2, club and ciliated cells.")
        ]

    fake = FakeProvider(
        agent_replies(
            "The lung epithelium has AT1, AT2, club and ciliated cells [1].",
            {"action": "search_library", "query": "lung epithelium"},
            {"action": "search_web", "query": "lung epithelium cell types"},
            {"action": "answer"},
            kept=lambda request: json.dumps(
                {"keep": [1] if "Lung atlas" in request["messages"][-1]["content"] else []}
            ),
        )
    )
    result = run(
        fake,
        box(lib(lambda q: [passage("T cell note", "CD3D.")]), web(search_web)),
        "What are the lung epithelial cell types?",
    )
    assert web_queries == ["lung epithelium cell types"]
    assert [step.tool for step in result.steps] == ["search_library", "search_web"]
    assert result.steps[0].found == 0
    assert [item.title for item in result.evidence] == ["Lung atlas"]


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
    from gunther.ask_turns import conversation_history
    from gunther.citations import renumber_citations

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


def acts(*actions: dict) -> dict:
    return {"actions": list(actions)}


def search(tool: str, query: str) -> dict:
    return {"action": tool, "query": query}


def test_a_plan_can_run_several_actions_in_order() -> None:
    order: list[str] = []

    def search_library(query: str) -> list[Evidence]:
        order.append(f"library:{query}")
        return [passage("Cell note", "CD3D marks T cells.")]

    def search_web(query: str) -> list[Evidence]:
        order.append(f"web:{query}")
        return [page("Review", "https://example.org/r", "A review of CD3D.")]

    fake = FakeProvider(
        agent_replies(
            "CD3D marks T cells [1] and has a review [2].",
            acts(
                search("search_library", "cd3d"),
                search("search_web", "cd3d review"),
                {"action": "answer"},
            ),
        )
    )
    result = run(fake, box(lib(search_library), web(search_web)))
    # Workers can start in either order. The merged steps follow the plan.
    assert sorted(order) == ["library:cd3d", "web:cd3d review"]
    assert [step.tool for step in result.steps] == ["search_library", "search_web"]
    assert [step.query for step in result.steps] == ["cd3d", "cd3d review"]
    # "answer" ended gathering: the plan was asked once.
    assert sum(is_planning(r) for r in fake.requests) == 1


def test_the_budget_ends_gathering() -> None:
    queries: list[str] = []

    def search_library(query: str) -> list[Evidence]:
        queries.append(query)
        return [passage(f"Note {len(queries)}", f"Fact {len(queries)}.")]

    plans = [acts(search("search_library", f"query {n}")) for n in range(1, 8)]
    fake = FakeProvider(agent_replies("Fact 1 [1].", *plans))
    run(fake, box(lib(search_library)), budget=Budget(searches=2))
    assert queries == ["query 1", "query 2"]

    queries.clear()
    fake = FakeProvider(agent_replies("Fact 1 [1].", *plans))
    run(fake, box(lib(search_library)), budget=Budget(calls=3))
    # The second plan used the last call. Its search would have no grader.
    assert queries == ["query 1"]
    assert sum(is_planning(r) for r in fake.requests) == 2

    # A round that runs nothing ends gathering too, even with budget left.
    queries.clear()
    fake = FakeProvider(agent_replies("Hello.", acts(search("no_such_tool", "x"))))
    run(fake, box(lib(search_library)))
    assert sum(is_planning(r) for r in fake.requests) == 1


def test_normal_grading_selects_numbers_and_planner_gets_the_longer_excerpt() -> None:
    detail = "CD3D marks T cells. " + "x" * 200 + " Qualification. " + "y" * 120
    fake = FakeProvider(
        agent_replies(
            "CD3D marks T cells [1].",
            acts(search("search_library", "cd3d"), search("search_web", "cd3d")),
            acts({"action": "answer"}),
            kept=[1, 3],
        )
    )
    result = run(
        fake,
        box(
            lib(lambda q: [passage("Cell note", detail), passage("Other", "Nope.")]),
            web(lambda q: [page("Review", "https://example.org/r", "A review of CD3D.")]),
        ),
    )
    graded = [r for r in fake.requests if is_grading_notes(r)]
    assert len(graded) == 1
    system = system_of(graded[0])
    assert "says" not in system and "serves" not in system
    schema = json.loads(system.split("JSON schema:\n")[1])
    assert schema["title"] == "Selected"
    assert schema["properties"]["keep"]["items"] == {"type": "integer"}
    listing = str(graded[0]["messages"][-1]["content"])
    assert "[1] Cell note" in listing and "[3] Review" in listing
    excerpt = detail.split(" y")[0] + "…"
    assert excerpt in listing and result.work is None
    again = [r for r in fake.requests if is_planning(r)][1]["messages"][-1]["content"]
    assert "Notes:" not in again and excerpt in again
    assert "[2] web · Review: A review of CD3D." in again and "Nope." not in again
    assert "Budget left: searches 2/4, reads 3/3" in again
    # Only what was kept is in the pool.
    assert [item.title for item in result.evidence] == ["Cell note"]


def test_grader_and_planner_share_the_unread_excerpt_at_a_numeric_boundary() -> None:
    detail = "x" * 297 + " 10 patients"
    fake = FakeProvider(agent_replies(
        "Result [1].", search("search_library", "result"), {"action": "answer"}, kept=[1],
    ))
    run(fake, box(lib(lambda _: [passage("Trial", detail)])))
    [grading] = [r["messages"][-1]["content"] for r in fake.requests if is_grading_notes(r)]
    planning = [r["messages"][-1]["content"] for r in fake.requests if is_planning(r)][1]
    graded = grading.split("[1] Trial: ")[1].splitlines()[0]
    planned = planning.split("[1] library · Trial: ")[1].splitlines()[0]
    assert graded == planned == "x" * 297 + "…"


def test_a_grader_that_fails_keeps_every_result_and_no_notes() -> None:
    def replies(request):
        if is_planning(request):
            return json.dumps(acts(search("search_library", "cd3d")))
        return "not json" if is_grading_notes(request) else "CD3D marks T cells [1]."

    result = run(
        FakeProvider(replies), box(lib(lambda q: [passage("Cell note", "CD3D marks T cells.")]))
    )
    assert [item.title for item in result.evidence] == ["Cell note"]
    assert result.work is None


def reading(fetched: list[Evidence]):
    """A toolbox whose reader returns a longer text, and the readings it was asked for."""

    asked: list[int | None] = []

    def read(item: Evidence) -> str:
        asked.append(item.ref)
        return f"All of {item.title}: much more text."

    return Toolbox((lib(lambda q: fetched),), reader=read), asked


def test_only_pool_sources_can_be_read() -> None:
    toolbox, asked = reading([passage("Cell note", "CD3D marks T cells.")])
    fake = FakeProvider(
        agent_replies(
            "CD3D marks T cells [1].",
            acts(search("search_library", "cd3d")),
            acts(
                search("read_source", "9"),
                search("read_source", "https://evil.example/secret"),
                search("read_source", "1"),
            ),
            acts({"action": "answer"}),
        )
    )
    result = run(fake, toolbox)
    # The reader only ever saw source 1; the number not in the pool and the URL the model
    # typed were refused without reaching it.
    assert asked == [1]
    errors = [step.error for step in result.steps if step.tool == "read_source"]
    assert errors[0] == "No source [9] in this conversation"
    assert errors[1] and "in this conversation" in errors[1]
    assert errors[2] is None
    prompt = writer_prompts(fake)[0]
    assert "All of Cell note: much more text." in prompt


def test_a_reader_that_fails_is_a_failed_step_and_the_answer_goes_on() -> None:
    def read(item: Evidence) -> str:
        raise ToolFailure("The web is off for this message")

    toolbox = Toolbox((lib(lambda q: [passage("Cell note", "CD3D.")]),), reader=read)
    fake = FakeProvider(
        agent_replies(
            "CD3D [1].",
            acts(search("search_library", "cd3d")),
            acts(search("read_source", "1")),
            acts({"action": "answer"}),
        )
    )
    result = run(fake, toolbox)
    assert result.steps[-1].tool == "read_source"
    assert result.steps[-1].error == "The web is off for this message"
    assert result.content == "CD3D [1]."


def test_read_source_is_not_offered_without_a_reader_or_a_pool() -> None:
    fake = FakeProvider(agent_replies("Hi.", {"action": "answer"}))
    run(fake, box(lib(lambda q: [])))
    toolbox, _ = reading([])
    run(fake, toolbox)
    plans = [str(r["messages"][-1]["content"]) for r in fake.requests if is_planning(r)]
    assert all("read_source" not in plan for plan in plans)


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


def read_a_page(tmp_path: Path, monkeypatch, pages: Pages, *, web_on: bool) -> tuple[dict, list]:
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
    fake = FakeProvider(
        agent_replies(
            "A report exists [1].",
            acts(search("search_web", "report")),
            acts({"action": "answer"}),
            acts(search("read_source", "1")),
            acts({"action": "answer"}),
        )
    )
    with web_app(tmp_path, fake, pages) as client:
        session_id = ready_session(client)
        ask_turn(client, session_id, {"content": "Any report?", "web": True}, headers=SIDECAR)
        second = ask_turn(client, session_id, {"content": "More?", "web": web_on}, headers=SIDECAR)
    return second["assistantMessage"], fake.requests


def test_reading_a_web_page_needs_the_web_switch(tmp_path: Path, monkeypatch) -> None:
    pages = Pages()
    reply, requests = read_a_page(tmp_path, monkeypatch, pages, web_on=False)
    [step] = [s for s in reply["context"]["steps"] if s["tool"] == "read_source"]
    assert step["error"] == "The web is off for this message"
    assert pages.fetched == []

    pages = Pages()
    (tmp_path / "on").mkdir()
    reply, requests = read_a_page(tmp_path / "on", monkeypatch, pages, web_on=True)
    [step] = [s for s in reply["context"]["steps"] if s["tool"] == "read_source"]
    assert step["error"] is None and step["found"] == 1
    assert pages.fetched == ["https://example.org/r"]
    writing = [str(r["messages"][-1]["content"]) for r in requests if not is_planning(r)
               and not is_grading_notes(r) and not is_sentence_checking(r)
               and not is_looking_up(r)]
    assert "Full page text." in writing[-1]
    # The saved citation keeps its short quote, not the page.
    assert reply["citations"][0]["quote"] == "A summary."


def test_reading_a_private_address_is_refused(tmp_path: Path, monkeypatch) -> None:
    pages = Pages(address="10.0.0.1")
    reply, _ = read_a_page(tmp_path, monkeypatch, pages, web_on=True)
    [step] = [s for s in reply["context"]["steps"] if s["tool"] == "read_source"]
    assert step["error"] == "Web capture only connects to publicly routable addresses"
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


def read_note(
    tmp_path: Path, content: str, query: str, *, linked_passage: str | None = None,
) -> tuple[str, dict]:
    """Ask once over a library holding one note: it searches, then reads source 1."""

    fake = FakeProvider(
        agent_replies(
            "Answer [1].",
            acts(search("search_library", query)),
            acts(search("read_source", "1")),
            acts({"action": "answer"}),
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
        reply = ask_turn(
            client, session_id, {"content": "What?"}, headers=SIDECAR,
        )["assistantMessage"]
    return writer_prompts(fake)[-1], reply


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


def test_a_saved_normal_answer_has_citations_without_research_findings(tmp_path: Path) -> None:
    fake = FakeProvider(
        agent_replies(
            "CD3D marks T cells [1].",
            acts(search("search_library", "CD3D")),
            acts({"action": "answer"}),
            kept=[{"n": 1, "says": "CD3D marks T cells."}],
        )
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        reply = ask_turn(
            client, session_id, {"content": "CD3D?"}, headers=SIDECAR,
        )["assistantMessage"]
    assert reply["context"]["work"] is None
    assert reply["citations"] and reply["content"] == "CD3D marks T cells [1]."


# Skills ---------------------------------------------------------------------------------------


def system_of(request: dict) -> str:
    return str(request["messages"][0]["content"])


COMPARE = ask_skills()["compare"]
METHOD = "Method (from the skill “Compare sources”)"


def test_a_skill_adds_its_method_to_the_planner_and_writer() -> None:
    fake = FakeProvider(
        agent_replies(
            "A says 18% [1]. B says 9% [1].",
            {"action": "search_library", "query": "cooling"},
            {"action": "answer"},
        )
    )
    result = run(fake, box(lib(lambda q: [passage("Trial", "18%")])), skill=COMPARE)
    planner = next(r["messages"][-1]["content"] for r in fake.requests if is_planning(r))
    assert METHOD in planner and "Find each position's own source first" in planner
    assert "Never merge two sources" not in planner  # the writing section is not the planner's
    assert "If the method conflicts with the rules above, the rules win." in planner
    [writer] = writer_prompts(fake)
    assert METHOD in writer and "Never merge two sources into one claim" in writer
    assert writer.index(WRITE_STAGE) < writer.index(METHOD) < writer.index("Latest message:")
    assert all(METHOD not in system_of(request) for request in fake.requests)
    assert result.skill is COMPARE


def test_a_skill_with_no_budgets_uses_asks_default_one() -> None:
    from gunther.skillbook import AskSkill

    assert COMPARE.budget() == Budget() and COMPARE.budget("deep") == Budget()
    own = AskSkill(
        "x", 1, "xx", "X", "x", False, {"standard": Budget(searches=2), "deep": Budget(searches=9)},
        "", {}, (),
    )  # fmt: skip
    assert own.budget().searches == 2 and own.budget("deep").searches == 9


ASKED_CHECKLIST = "each numbered item of this checklist"
CHECKED_ANSWER = "Harlow found 18% [1]. Okafor found 9% [1]."


def method_check(passed: tuple[bool, ...], sentences: list[dict] | None = None):
    """A sentence checker that answers the checklist only when it is asked for it."""

    def reply(request: dict) -> dict:
        found = {"sentences": sentences or []}
        if ASKED_CHECKLIST in request["messages"][-1]["content"]:
            found["checklist"] = [
                {"item": n, "passed": ok, "why": "" if ok else f"item {n} is missing"}
                for n, ok in enumerate(passed, start=1)
            ]
        return found

    return reply


def skilled(answer, checked, revised=None, plan=None, **kwargs):
    fake = FakeProvider(
        agent_replies(
            answer,
            plan or {"action": "search_library", "query": "x"},
            {"action": "answer"},
            checked=checked,
            revised=revised,
        )
    )
    result = run(fake, box(lib(lambda q: [passage("Trial", "18%")])), skill=COMPARE, **kwargs)
    return fake, result


def test_a_failed_checklist_item_revises_once_then_checks_sentences_again() -> None:
    events = []
    fake, result = skilled(
        CHECKED_ANSWER,
        method_check(
            (True, False, True), [{"n": n, "verdict": "supported"} for n in range(1, 4)]
        ),
        revised=f"{CHECKED_ANSWER} The weather adjustment explains it [1].",
        events=events.append,
    )
    assert result.content.endswith("The weather adjustment explains it [1].")
    checks = [r for r in fake.requests if is_sentence_checking(r)]
    assert len(checks) == 2
    assert system_of(checks[0]) == system_of(checks[1])
    assert ASKED_CHECKLIST in checks[0]["messages"][-1]["content"]
    assert ASKED_CHECKLIST not in checks[1]["messages"][-1]["content"]
    assert checks[1]["messages"][-1]["content"].endswith(
        "Answer, by sentence:\n"
        "Context (for reference only, do not return a verdict): Okafor found 9% [1].\n"
        "(1) The weather adjustment explains it [1]."
    )
    [revising] = [r for r in fake.requests if is_revising(r)]
    prompt = str(revising["messages"][-1]["content"])
    assert revising["messages"][-2]["role"] == "assistant"
    assert revising["messages"][-2]["content"] == CHECKED_ANSWER
    assert "Items not passed:\n- Every disagreement names a likely reason" in prompt
    assert "item 2 is missing" in prompt and "The pool:" in revising["messages"][-3]["content"]
    labels = [step.label for step in result.steps]
    assert labels[-2:] == ["Checked the method", "Revised to follow the method"]
    assert "Checked citations" not in labels
    progress = [
        e for e in events if e.get("label") in {"Checked citations", "Checked the revision"}
    ]
    start = {"type": "step", "state": "running", "tool": "check", "label": "Checked citations"}
    done = {**start, "state": "done", "query": "", "found": 0, "error": None}
    assert progress == [
        start, done, {**start, "label": "Checked the revision"},
        {**done, "label": "Checked the revision"},
    ]
    assert [e["label"] for e in events if e.get("type") == "step"][-4:] == [
        "Revised to follow the method", "Checked the revision", "Checked the revision",
        "Revised to follow the method",
    ]
    assert result.coverage["status"] == "complete" and result.checked


def test_revision_rechecks_only_changed_added_and_moved_citation_sentences() -> None:
    draft = "One [1]. A [1], B. Previous [1].\n\nUnchanged [1]."
    revised = "One [1]. A, B [1]. Replacement [1].\n\nUnchanged [1]. Added [1]."
    fake, result = skilled(
        draft,
        method_check(
            (True, False, True), [{"n": n, "verdict": "supported"} for n in range(1, 5)],
        ),
        revised=revised,
    )
    _, recheck = [r for r in fake.requests if is_sentence_checking(r)]
    assert recheck["messages"][-1]["content"].split("Answer, by sentence:\n")[1] == (
        "Context (for reference only, do not return a verdict): One [1].\n"
        "(1) A, B [1].\n(2) Replacement [1].\n"
        "Context (for reference only, do not return a verdict): Unchanged [1].\n"
        "(3) Added [1]."
    )
    assert result.content == revised and result.checked
    assert [c["n"] for c in result.coverage["claims"]] == [1, 2, 3, 4, 5]


def test_identical_revision_finishes_the_live_recheck_without_another_model_call() -> None:
    events = []
    fake, result = skilled(
        CHECKED_ANSWER,
        method_check(
            (True, False, True), [{"n": n, "verdict": "supported"} for n in (1, 2)],
        ),
        revised=CHECKED_ANSWER, events=events.append,
    )
    assert sum(is_sentence_checking(r) for r in fake.requests) == 1
    assert sum(is_revising(r) for r in fake.requests) == 1
    assert result.checked and result.coverage["unchecked"] == 0
    for label in ("Checked citations", "Checked the revision"):
        assert [e["state"] for e in events if e.get("label") == label] == ["running", "done"]
    assert result.budget_usage["used"]["modelCalls"] == len(fake.requests)


def test_only_the_accepted_candidates_verification_notes_survive() -> None:
    revised = "Harlow found 18% [1]. Okafor found a different result [1]."
    fake, result = skilled(
        {"content": CHECKED_ANSWER, "finish": "length"},
        method_check((True, False, True), [{"n": 1, "verdict": "supported"}]),
        revised=revised,
    )
    assert sum(is_sentence_checking(r) for r in fake.requests) == 2
    assert result.content == revised and result.coverage["status"] == "complete"
    assert any("output limit" in note for note in result.notes)
    assert not any("remain unchecked" in note for note in result.notes)


def test_code_only_answer_skips_live_citation_progress() -> None:
    events = []
    fake = FakeProvider(agent_replies("~~~python\nprint(5)\n~~~", {"action": "answer"}))
    result = run(fake, box(), events=events.append)
    assert result.coverage["status"] == "skipped" and not result.coverage["claims"]
    assert not any(is_sentence_checking(r) for r in fake.requests)
    assert not any(e.get("tool") == "check" for e in events)


def test_citation_progress_closes_even_when_checking_raises(monkeypatch) -> None:
    events = []

    def interrupted(*args, **kwargs):
        raise RuntimeError("stopped")

    monkeypatch.setattr(AskAgent, "check_sentences", interrupted)
    fake = FakeProvider(agent_replies("Answer.", {"action": "answer"}))
    with pytest.raises(RuntimeError, match="stopped"):
        run(fake, box(), events=events.append)
    running, done = [e for e in events if e.get("tool") == "check"]
    assert running["state"] == "running" and done["state"] == "done"
    assert done["label"] == "Checked citations" and "unavailable" in done["error"]


def test_the_writer_and_reviser_keep_indented_code_at_the_start_of_the_answer() -> None:
    code = "    first = arr[7]  \n    second = arr[3]"
    written = f"{code}\n\n{CHECKED_ANSWER}"
    revised = f"{written} Weather adjustment explains the gap [1]."
    fake, result = skilled(
        f"\n \n{written}\n\n",
        method_check(
            (True, False, True), [{"n": n, "verdict": "supported"} for n in range(1, 4)]
        ),
        revised=f"\n\n{revised}\n \n",
    )
    [request] = [r for r in fake.requests if is_revising(r)]
    assert request["messages"][-2]["content"] == written
    assert "Items not passed:" in request["messages"][-1]["content"]
    assert result.content == revised


def test_an_answer_that_passes_the_checklist_is_not_revised() -> None:
    fake, result = skilled(CHECKED_ANSWER, method_check((True, True, True)))
    assert not any(is_revising(r) for r in fake.requests)
    assert sum(is_sentence_checking(r) for r in fake.requests) == 1
    assert [step.label for step in result.steps][-1] == "Checked the method"


def test_an_answer_is_revised_at_most_once() -> None:
    # Whatever the second check says, it does not ask for the checklist, so no second go.
    fake, _ = skilled(CHECKED_ANSWER, method_check((False, False, False)), revised="Better [1].")
    assert sum(is_revising(r) for r in fake.requests) == 1
    assert sum(is_sentence_checking(r) for r in fake.requests) == 2


def test_a_reviser_that_cannot_answer_leaves_the_answer_and_says_so() -> None:
    _, result = skilled(
        CHECKED_ANSWER,
        method_check((False, True, True)),
        revised=lambda r: api_error(openai.BadRequestError, 400, "no"),
    )
    assert result.content == CHECKED_ANSWER
    assert any(n.startswith("The answer was not revised to follow") for n in result.notes)
    assert result.steps[-1].label == "Revised to follow the method" and result.steps[-1].error


def test_a_skill_answer_is_always_checked() -> None:
    # Even a matching quote cannot bypass a selected skill's checklist.
    answer = {"action": "answer", "quote": "What marks T cells?"}
    fake, result = skilled("Shorter: 18% [?].", method_check((True, True, True)), plan=answer)
    assert result.coverage["status"] == "partial" and not result.checked
    assert any(is_sentence_checking(r) for r in fake.requests)
    assert "add no new facts" not in writer_prompts(fake)[0]


@pytest.mark.parametrize("quote", ["", "   ", "The trial found a reduction."])
def test_a_quote_from_an_earlier_reply_cannot_bypass_checks(quote: str) -> None:
    history = [Turn("user", "Results?"), Turn("assistant", "The trial found a reduction. [7]")]
    fake = FakeProvider(agent_replies(
        "It fell [7].", {"action": "answer", "quote": quote},
        checked={"sentences": [{"n": 1, "verdict": "supported"}]},
    ))
    result = run(
        fake, box(lib(pytest.fail)), "Summarize our discussion.", history=history,
        pool=[passage("Trial", "It fell.", ref=7)],
    )
    assert result.checked and not result.rework
    assert result.content == "It fell [1]."
    assert any(is_sentence_checking(r) for r in fake.requests)
    assert "add no new facts" not in writer_prompts(fake)[0]


def ask(client: TestClient, session_id: str, **body):
    return ask_turn(client, session_id, {"content": "Compare them", **body}, headers=SIDECAR)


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


def test_plain_ask_ignores_a_skill_in_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASK_AUTO_SKILLS", "true")
    fake = FakeProvider(agent_replies("A.", {"action": "answer", "skill": "compare"}))
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        answer = ask(client, session_id)["assistantMessage"]
    assert answer["content"] == "A."
    assert answer["context"]["skill"] is None
    assert sum(is_planning(r) for r in fake.requests) == 1
    for request in fake.requests:
        assert "Skills you may use" not in str(request["messages"])
        assert "Method (from" not in str(request["messages"])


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


# Research -------------------------------------------------------------------------------------

RESEARCH = ask_skills()["research"]
FRAME = {
    "clear": True,
    "core_question": "How well do cool roofs work in Velmora?",
    "sub_questions": [
        {"text": "What did the trial measure?", "query": "trial results"},
        {"text": "Do other sources disagree?", "query": "reanalysis"},
        {"text": "What are the downsides?", "query": "downsides"},
    ],
    "done_when": "the energy saving is supported by two sources",
}


def doc(query: str, n: int = 1) -> list[Evidence]:
    """Results that say which query found them, so a grader can tell what they serve."""

    return [passage(f"Doc {query} {k}", f"About {query} {k}.") for k in range(1, n + 1)]


def serving(request: dict) -> str:
    """A grader that keeps every result and says it serves the sub-question its query names."""

    import re

    prompt = str(request["messages"][-1]["content"])
    queries = {"trial results": "q1", "reanalysis": "q2", "downsides": "q3"}
    keep = []
    for n, title in re.findall(r"^\[(\d+)\] (.*?):", prompt.split("Results:")[-1], flags=re.M):
        query = title.removeprefix("Doc ").rsplit(" ", 1)[0]
        keep.append({"n": int(n), "serves": queries.get(query, ""), "says": f"{title} says so"})
    return json.dumps({"keep": keep})


def researched(*plans, framed=None, library=None, web_tool=None, **kwargs):
    fake = FakeProvider(
        agent_replies(
            "The trial found 18% [1].",
            *(plans or ({"action": "answer"},)),
            framed=FRAME if framed is None else framed,
            kept=serving,
        )
    )
    tools = [lib(library or (lambda q: doc(q)))]
    if web_tool:
        tools.append(web_tool)
    events: list[dict] = []
    result = run(
        fake, box(*tools), "Research cool roofs", skill=RESEARCH, events=events.append, **kwargs
    )
    return fake, result, events


def test_an_ambiguous_research_question_asks_first_and_searches_nothing() -> None:
    searched: list[str] = []

    def search(query: str) -> list[Evidence]:
        searched.append(query)
        return doc(query)

    fake = FakeProvider(
        agent_replies(
            "never written",
            framed={"clear": False, "ask_user": ["Which options?", "For which years?"]},
        )
    )
    events: list[dict] = []
    result = run(
        fake, box(lib(search)), "Compare the options", skill=RESEARCH, events=events.append
    )
    assert searched == [] and result.evidence == [] and result.error is None
    assert result.content == "- Which options?\n- For which years?"
    assert result.research["state"] == "asking" and result.research["budget"] == "standard"
    assert not any(is_planning(r) for r in fake.requests) and writer_prompts(fake) == []
    assert not any(e["type"] == "research_plan" for e in events)
    assert not result.checked and result.work is None


def test_the_framer_knows_what_the_library_is_about() -> None:
    # Without it, "cool roofs in Velmora" was answered with "Which Velmora do you mean?".
    fake = FakeProvider(
        agent_replies("never written", framed={"clear": False, "ask_user": ["Which?"]})
    )
    run(fake, box(lib(lambda q: [])), "How well do cool roofs work here?", skill=RESEARCH)
    [framing] = [r for r in fake.requests if is_framing(r)]
    prompt = str(framing["messages"][-1]["content"])
    assert "What can be searched:" in prompt
    assert "- search_library: the user's library, 3 sources" in prompt


def test_one_question_back_is_shown_as_it_is() -> None:
    fake = FakeProvider(agent_replies("x", framed={"clear": False, "ask_user": ["Which city?"]}))
    result = run(fake, box(lib(lambda q: [])), "Compare", skill=RESEARCH)
    assert result.content == "Which city?"


def test_a_failed_framing_is_the_answer_and_nothing_is_searched() -> None:
    searched: list[str] = []
    fake = FakeProvider(
        agent_replies(
            "x", framed=lambda r: api_error(openai.AuthenticationError, 401, "The key was refused")
        )
    )
    result = run(fake, box(lib(lambda q: searched.append(q) or [])), skill=RESEARCH)
    assert "API key" in (result.error or "") and searched == [] and result.content == ""
    assert writer_prompts(fake) == [] and not any(is_planning(r) for r in fake.requests)


def test_a_framing_with_no_sub_questions_is_an_error_not_a_made_up_plan() -> None:
    fake = FakeProvider(agent_replies("x", framed={"clear": True, "sub_questions": []}))
    result = run(fake, box(lib(lambda q: [])), skill=RESEARCH)
    assert result.error and result.content == ""


def test_research_searches_every_sub_question_first_then_plans() -> None:
    searched: list[str] = []

    def search(query: str) -> list[Evidence]:
        searched.append(query)
        return doc(query)

    fake, result, events = researched(
        {"action": "search_library", "query": "more on downsides"},
        {"action": "answer"},
        library=search,
    )
    initial = ["trial results", "reanalysis", "downsides"]
    assert sorted(searched[:3]) == sorted(initial)
    assert [s.query for s in result.steps if s.tool == "search_library"][:3] == initial
    assert searched[3:] == ["more on downsides"]
    order = [
        "frame" if is_framing(r) else "grade" if is_grading_notes(r) else "plan"
        for r in fake.requests
        if is_framing(r) or is_grading_notes(r) or is_planning(r)
    ]
    assert order[:3] == ["frame", "grade", "plan"]  # one grading round, then the first plan
    grading = next(r for r in fake.requests if is_grading_notes(r))
    assert '"says"' in system_of(grading) and '"serves"' in system_of(grading)
    assert json.loads(system_of(grading).split("JSON schema:\n")[1])["title"] == "Graded"
    assert any(f.serves == "q1" and f.says for f in result.work.findings)
    assert "q1: What did the trial measure?" in str(grading["messages"][-1]["content"])
    prompt = str(next(r for r in fake.requests if is_planning(r))["messages"][-1]["content"])
    assert "This is a research question." in prompt
    assert "Method (from the skill “Deep research”)" in prompt and "Search wide first" in prompt
    assert "Core question: How well do cool roofs work in Velmora?" in prompt
    assert "Done when: the energy saving is supported by two sources" in prompt
    assert "q1 (one source): What did the trial measure?" in prompt
    plan = next(e for e in events if e["type"] == "research_plan")
    assert plan["coreQuestion"] == FRAME["core_question"] and plan["budget"] == "standard"
    assert [q["id"] for q in plan["subQuestions"]] == ["q1", "q2", "q3"]
    assert plan["limits"] == {"searches": 8, "reads": 4}
    assert result.research["state"] == "done"
    assert result.research["used"] == {"searches": 4, "reads": 0}
    assert [s.id for s in result.work.sub_questions] == ["q1", "q2", "q3"]
    writer = writer_prompts(fake)[0]
    assert "This is a research answer." in writer and "q2: Do other sources disagree?" in writer
    assert result.coverage["status"] == "partial" and not result.checked
    assert any(is_sentence_checking(r) for r in fake.requests)


def test_the_web_fills_only_sub_questions_the_library_left_thin() -> None:
    web_queries: list[str] = []

    def library(query: str) -> list[Evidence]:
        return doc(query, 2 if query == "trial results" else 1 if query == "reanalysis" else 0)

    def search_web(query: str) -> list[Evidence]:
        web_queries.append(query)
        return [page(f"Web {query}", f"https://example.org/{query}", "web text")]

    fake, result, events = researched(
        library=library, web_tool=web(search_web)
    )
    expected = ["reanalysis", "downsides"]  # q1 has two library findings
    assert sorted(web_queries) == sorted(expected)
    assert [s.query for s in result.steps if s.tool == "search_web"] == expected
    assert sum(is_grading_notes(r) for r in fake.requests) == 2  # library round, web round
    assert result.research["used"]["searches"] == 5


def test_with_no_web_tool_the_web_is_never_searched() -> None:
    fake, result, events = researched()
    assert not any(step.tool == "search_web" for step in result.steps)
    assert not any(e.get("tool") == "search_web" for e in events)


def test_a_sub_question_never_repeats_a_search() -> None:
    searched: list[str] = []
    same = {"clear": True, "sub_questions": [
        {"text": "A?", "query": "same words"}, {"text": "B?", "query": "same words"}
    ], "core_question": "c", "done_when": "d"}
    fake, result, _ = researched(
        framed=same, library=lambda q: searched.append(q) or doc(q)
    )
    assert searched == ["same words"]


def test_research_stays_within_its_budget() -> None:
    for name, searches in (("standard", 8), ("deep", 16)):
        searched: list[str] = []

        def search(query: str, searched=searched) -> list[Evidence]:
            searched.append(query)
            return doc(query)

        plans = [{"action": "search_library", "query": f"narrow {n}"} for n in range(30)]
        fake, result, events = researched(*plans, library=search, budget_name=name)
        assert len(searched) == searches, name
        assert result.research["budget"] == name
        assert result.research["limits"]["searches"] == searches
        last = [e for e in events if e["type"] == "step"][-1]
        assert last["used"]["searches"] == [searches, searches] and last["used"]["reads"][1] == (
            4 if name == "standard" else 8
        )
        gathering = sum(
            is_framing(r) or is_planning(r) or is_grading_notes(r) for r in fake.requests
        )
        assert gathering <= (30 if name == "standard" else 50)


def test_a_deep_budget_allows_more_sub_questions_than_a_standard_one() -> None:
    many = {**FRAME, "sub_questions": [{"text": f"Q{n}?", "query": f"q {n}"} for n in range(8)]}
    _, standard, _ = researched(framed=many)
    _, deep, _ = researched(framed=many, budget_name="deep")
    assert len(standard.work.sub_questions) == 5 and len(deep.work.sub_questions) == 8


def test_the_framer_is_told_how_many_sub_questions_to_make() -> None:
    fake, _, _ = researched()
    request = next(r for r in fake.requests if is_framing(r))
    assert system_of(request) == CORE_SYSTEM
    framing = request["messages"][-1]["content"]
    assert "You are the framing step" in framing
    assert "split the question into 3–5 sub-questions" in framing
    assert "Method (from the skill “Deep research”)" in framing


def test_stopping_during_gathering_writes_from_what_was_found() -> None:
    stopped = threading.Event()
    searched: list[str] = []

    def search(query: str) -> list[Evidence]:
        searched.append(query)
        stopped.set()  # This search launched before Stop, so its result is available.
        return doc(query)

    fake, result, _ = researched(
        framed={"sub_questions": FRAME["sub_questions"][:1]},
        library=search,
        stopping=stopped.is_set,
    )
    assert searched == ["trial results"]
    assert result.research["state"] == "stopped_early"
    assert "Stopped early: written from what was found so far." in result.notes
    assert result.content and result.evidence  # written, from the one result it had
    assert sum(is_grading_notes(r) for r in fake.requests) == 0  # no call spent on grading
    assert not any(is_planning(r) for r in fake.requests)


def test_a_normal_question_is_not_research() -> None:
    fake = FakeProvider(agent_replies("A [1].", {"action": "search_library"}, {"action": "answer"}))
    result = run(fake, box(lib(lambda q: doc(q))))
    assert result.research is None and not any(is_framing(r) for r in fake.requests)


def held_research(client: TestClient, gate: threading.Event):
    """A turn that starts writing, then pauses until ``gate`` opens (like held_answers)."""

    service = client.app.state.knowledge_service
    real = service.create_session_turn

    def answer(session_id, payload, hear, stopping=None):
        hear({"type": "step", "state": "running", "tool": "search_library", "label": "Library"})
        hear({"type": "text", "text": "Part "})
        hear({"type": "text", "text": "one "})
        assert gate.wait(10)
        hear({"type": "text", "text": "part two."})
        return real(
            session_id, payload, lambda event: hear(event) if event["type"] == "saving" else None
        )

    service.create_session_turn = answer


def test_stop_during_writing_still_drops_a_research_answer(tmp_path: Path) -> None:
    fake = FakeProvider("unused")
    gate = threading.Event()
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        held_research(client, gate)
        runs = client.app.state.answer_runs
        first, first_events = in_background(
            lambda: stream(
                client, "POST", f"/api/sessions/{session_id}/messages/stream",
                json={"content": "Why?", "skill": "research"},
            )
        )
        wait_for(lambda: runs.get(session_id) is not None and len(runs.get(session_id).events) >= 3)
        client.post(f"/api/sessions/{session_id}/answer/stop", headers=SIDECAR)
        gate.set()
        first.join(10)
        saved = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()
    assert first_events[0][-1][0] == "stopped"
    [message] = saved["messages"]
    assert message["context"]["interrupted"] == "stopped"


def test_stop_during_research_writes_from_what_was_found(tmp_path: Path) -> None:
    gate, started = threading.Event(), threading.Event()

    def framed(request: dict) -> str:
        started.set()
        assert gate.wait(10)
        return json.dumps(FRAME)

    fake = FakeProvider(
        agent_replies("Written from little [1].", framed=framed, checked=None)
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        first, first_events = in_background(
            lambda: stream(
                client, "POST", f"/api/sessions/{session_id}/messages/stream",
                json={"content": "Research cool roofs", "skill": "research", "budget": "deep"},
            )
        )
        assert started.wait(10)
        assert client.post(
            f"/api/sessions/{session_id}/answer/stop", headers=SIDECAR
        ).status_code == 204
        gate.set()
        first.join(15)
    [events] = first_events
    names = [name for name, _ in events]
    assert names[-1] == "done" and "stopped" not in names and "research_plan" in names
    answer = events[-1][1]["assistantMessage"]
    assert answer["content"].startswith("Written from little")
    research = answer["context"]["research"]
    assert research["state"] == "stopped_early" and research["budget"] == "deep"
    assert research["used"] == {"searches": 0, "reads": 0}
    assert "Stopped early: written from what was found so far." in answer["context"]["notes"]


def test_research_grading_failure_keeps_the_original_request_for_retry(tmp_path: Path) -> None:
    framed = {"sub_questions": [{"text": "What marks T cells?", "query": "CD3D"}]}
    fake = FakeProvider(agent_replies("unused", framed=framed, kept=lambda _: "not json"))
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        with pytest.raises(AnswerStreamError, match="Research could not grade") as failed:
            ask(client, session_id, skill="research", budget="deep")
        assert failed.value.status == 502
        [question] = client.get(f"/api/sessions/{session_id}", headers=SIDECAR).json()["messages"]
    assert question["context"]["askFailure"]["options"] == {"skill": "research", "budget": "deep"}
    assert not writer_prompts(fake)


def test_the_research_state_is_kept_with_the_saved_answer(tmp_path: Path) -> None:
    fake = FakeProvider(agent_replies("Cool roofs help [1].", framed=FRAME, kept=serving))
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        answer = ask(client, session_id, skill="research")["assistantMessage"]
        plain = ask(client, session_id)["assistantMessage"]
    research = answer["context"]["research"]
    assert research["state"] == "done" and research["coreQuestion"] == FRAME["core_question"]
    assert research["doneWhen"] == FRAME["done_when"]
    assert answer["context"]["skill"]["name"] == "research"
    assert [q["id"] for q in answer["context"]["work"]["subQuestions"]] == ["q1", "q2", "q3"]
    assert plain["context"]["research"] is None


def test_an_asking_answer_is_saved_and_the_next_turn_can_answer_it(tmp_path: Path) -> None:
    first = {"clear": False, "ask_user": ["Which options?"]}
    replies = [first, FRAME]
    fake = FakeProvider(
        agent_replies("Cool roofs help [1].", framed=lambda r: json.dumps(replies.pop(0)))
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        asking = ask(client, session_id, skill="research")["assistantMessage"]
        assert asking["content"] == "Which options?"
        assert asking["context"]["research"]["state"] == "asking" and asking["citations"] == []
        done = ask(client, session_id, skill="research", content="Cool roofs and green roofs")
    assert done["assistantMessage"]["context"]["research"]["state"] == "done"
    framing = [r for r in fake.requests if is_framing(r)][-1]
    roles = [m["role"] for m in framing["messages"]]
    assert "assistant" in roles  # the second framing sees the question it asked
