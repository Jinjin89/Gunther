"""Cache contracts at the provider boundary. All replies and rendering are fake."""

import contextvars
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fake_models import FakeProvider, agent_replies, gateway, is_orchestrating, model
from pydantic import BaseModel
from test_artifact_agent import a_gate, planning_agent
from test_studio_pipeline import (
    DECK,
    UNSUPPORTED_DECK,
    FakeRenderer,
    build_studio,
    pool,
    request_text,
    router,
)
from test_studio_science import pixels, science_pool, science_router

from gunther import citations, llm, usage
from gunther.agent import AskAgent, _history_excerpt
from gunther.artifact_workspace import PartRec
from gunther.context import (
    COMPACTED_MARKER,
    STOPPED_MARKER,
    ContextLimits,
    Transcript,
    budget_for_limits,
    fit_transcript,
)
from gunther.evidence import Evidence, Tool, Toolbox
from gunther.llm import (
    ContextLengthError,
    ModelError,
    StructuredOutputError,
    TruncatedOutputError,
    Turn,
)
from gunther.outputs import Draft, Notes, Spec
from gunther.run_budget import BudgetedGateway, RunBudget
from gunther.studio import design as D
from gunther.studio import format as fmt
from gunther.studio import material
from gunther.studio import prompts as P
from gunther.studio.pipeline import StudioAgents
from gunther.studio.requests import material_request, warm_map
from gunther.studio.state import Run
from gunther.studio.work import StudioWorkAgents

REPORT = """<!-- report: v2 -->
# Plan with the adjusted saving

## Cool roofs save less after adjustment
The adjusted saving is 9% [2].
- **A large trial**: 412 buildings were followed [1].

## Weather adjustment changes the estimate
The raw saving was 18% [2].

## Reflectivity falls over time
Albedo fell from 0.82 to 0.55 within 18 months [3].
"""


def task_of(request):
    text = request_text(request)
    return text.split(P.TASK_BOUNDARY, 1)[-1]


def step_of(request):
    task = task_of(request)
    # Repairs contain the original writing/planning instructions as well.
    for marker, step in [
        ("You own the presentation purpose decision", "purpose"),
        ("Your report breaks", "report repair"),
        ("A senior partner reviewed", "story revision"),
        ("lead analyst", "memo"),
        ("Plan the storyline of a", "story"),
        ("planning a written report", "story"),
        ("Review this storyline before any slide is written.", "critic"),
        ("Write the full deck below", "deck writer"),
        ("best writer", "report writer"),
        ("sentence-checking step", "claim check"),
        ("A fact-checker", "claim repair"),
        ("A deck's subtitle", "cover"),
        ("Design ONE slide of a deck as HTML.", "design"),
        ("Choose the visual style", "style"),
        ("Review the slides below as rendered", "look"),
        ("Some slides break", "slide format"),
    ]:
        if marker in task:
            return step
    raise AssertionError(task[:200])


def build_router(request):
    step = step_of(request)
    if step == "critic":
        return json.dumps(
            {
                "verdict": "revise",
                "problems": [
                    {"where": "overall", "problem": "The decision is late", "fix": "Lead with it"}
                ],
            }
        )
    if step in ("story", "story revision") and "planning a written report" in task_of(request):
        return json.dumps(
            {
                "title": "Plan with the adjusted saving",
                "summary_heading": "Cool roofs save less after adjustment",
                "summary_job": "Lead with the adjusted saving and the size of the trial",
                "summary_refs": [2, 1],
                "sections": [
                    {"heading": "Weather adjustment changes the estimate", "refs": [2]},
                    {"heading": "Reflectivity falls over time", "refs": [3]},
                ],
            }
        )
    if step == "report writer":
        # Exercise report repair without patching the format checker.
        return REPORT.replace(
            "Weather adjustment changes the estimate", "W" * (fmt.REPORT_HEADING_UNITS + 1)
        )
    if step == "report repair":
        return REPORT
    if step == "look":
        return '{"findings": []}'
    return router(request, UNSUPPORTED_DECK)


class TrackedProvider(FakeProvider):
    """Records completion only after the final streamed chunk has been consumed."""

    def __init__(self, route):
        super().__init__(route)
        self.events = []
        self.lock = threading.Lock()

    def create(self, **request):
        step = step_of(request)
        with self.lock:
            self.events.append(("start", step))
        yield from super().create(**request)
        with self.lock:
            self.events.append(("end", step))


@pytest.mark.parametrize("kind", ["report", "slides"])
def test_build_requests_share_material_and_warm_workers(kind, tmp_path):
    fake = TrackedProvider(build_router)
    agents = StudioAgents(gateway(fake), use="talk", renderer=FakeRenderer(tmp_path, crowded=()))
    sources = pool()
    notes = Notes(knowledge=[("Preference", "Keep the distinction between raw and adjusted")])
    material = agents._notes_text(notes) + agents._material(sources.items)
    assert all(material.count(item.text) == 1 for item in sources.items)
    spec = Spec(kind, "collaborator", brief="A short briefing")
    built = build_studio(agents, model(), "high", spec, sources, notes)
    assert built.content
    expected_system, expected_prompt = material_request(material, "")
    material_calls = []
    steps = set()
    for request in fake.requests:
        step = step_of(request)
        steps.add(step)
        system = request["messages"][0]["content"]
        if step in {"design", "style", "look", "slide format", "purpose"}:
            assert material not in request_text(request)
            assert "The material:\n\n" not in request_text(request)
            continue
        material_calls.append(request)
        assert system == expected_system
        assert request["messages"][1]["content"].startswith(expected_prompt)
        assert request["messages"][1]["content"].count(material) == 1
        assert request_text(request).count(P.TASK_BOUNDARY) == 1
        if request.get("response_format"):
            assert "JSON schema:" not in system
            assert "JSON schema:" in request["messages"][1]["content"].split(P.TASK_BOUNDARY)[1]
    assert {"memo", "story", "critic", "story revision", "claim check"} <= steps
    assert material_calls
    if kind == "report":
        assert {"report writer", "report repair"} <= steps
    else:
        assert {"deck writer", "claim repair", "cover", "design", "look"} <= steps
        designs = [r["messages"][0]["content"] for r in fake.requests if step_of(r) == "design"]
        assert len({s.split("This is slide ")[0] for s in designs}) == 1
        assert "Deck outline" in designs[0].split("This is slide ")[0]
    for step in ("claim check", "design") if kind == "slides" else ("claim check",):
        events = [state for state, name in fake.events if name == step]
        assert events.count("start") > 1
        assert events[:2] == ["start", "end"]
    # Reproducible character counts, including the system, task and JSON schema;
    # excludes wire framing, images and generated output. Visible with pytest -s.
    shared = len(expected_system) + len(expected_prompt)
    for request in material_calls:
        total = sum(len(m["content"]) for m in request["messages"])
        print(f"{kind}: {step_of(request)}: shared {shared} / total {total} characters")


@pytest.mark.parametrize("scientific", [False, True])
@usage.job("outputs", ref="deck-conversation")
def test_part_edits_share_system_material_and_whole_deck(scientific):
    fake = FakeProvider("UNCHANGED")
    info = model("gpt-4o", kind="openai")
    agents = StudioWorkAgents(gateway(fake, info), "slides")
    if scientific:
        agents.scientific_context = {
            "purpose": "explain_study",
            "study_map": {
                "study_type": "experimental",
                "question": "How much did cooling change?",
                "contribution": "An adjusted comparison",
                "claims": [{"claim": "The trial lasted three summers.", "refs": [1]}],
            },
        }
    sources = pool()
    spec = Spec("slides", "colleagues", brief="Discuss the trial", emphasize=("uncertainty",))
    notes = Notes(knowledge=(("Team decision", "Focus on comparisons"),))
    parts = fmt.split_slides(DECK)
    titles = [fmt.parse_slide(part).title for part in parts]
    instructions = ["Shorten the methods.", "Explain the adjusted estimate."]
    for index, instruction in enumerate(instructions, 1):
        agents.write_part(
            info, "low", spec, parts, titles, index, sources, notes=notes, refs=[index],
            instruction=instruction, writer_notes=f"Edit note {index}",
        )

    first, second = fake.requests
    assert first["prompt_cache_key"] == second["prompt_cache_key"] == "studio:deck-conversation"
    system = first["messages"][0]["content"]
    assert system == second["messages"][0]["content"]
    assert "working on one slide" in system and P.TRUTH in system
    assert (P.SCIENCE_TRUTH in system) == scientific
    prefix, first_task = first["messages"][1]["content"].split(P.TASK_BOUNDARY)
    shared, second_task = second["messages"][1]["content"].split(P.TASK_BOUNDARY)
    assert prefix == shared and prefix.startswith("The material:\n\n")
    material, whole = prefix.split("\n\nThe whole ", 1)
    assert all(material.count(item.text) == 1 for item in sources.items)
    assert all(fmt.without_design(part) in whole for part in parts)
    assert "Focus on comparisons" in whole and spec.brief in whole
    assert ("An adjusted comparison" in whole) == scientific
    for index, task in enumerate((first_task, second_task), 1):
        assert f"Rewrite slide {index + 1} as instructed" in task
        assert instructions[index - 1] in task and f"Edit note {index}" in task
        assert f"The slide now:\n{fmt.without_design(parts[index])}" in task
        assert "uncertainty" in task
        assert instructions[index - 1] not in system + prefix
        assert "The slide now:" not in system + prefix


def test_large_pool_keeps_part_specific_selection_after_the_shared_document():
    fake = FakeProvider("UNCHANGED")
    agents = StudioWorkAgents(gateway(fake), "slides")
    sources = pool()
    # More than the 60,000-character editing budget, with different priority references.
    for index in range(24):
        sources.adopt(Evidence("library", f"Reading {index}", "Measurements. " * 250))
    parts = fmt.split_slides(DECK)
    titles = [fmt.parse_slide(part).title for part in parts]
    for index, item in enumerate(sources.items[-2:], 1):
        agents.write_part(
            model(), "low", Spec("slides", "colleagues"), parts, titles, index, sources,
            instruction="Use the measurements.", refs=[item.ref],
        )
    first, second = [r["messages"][1]["content"].split(P.TASK_BOUNDARY) for r in fake.requests]
    assert first[0] == second[0] and "The whole " in first[0]
    assert "Reading 22" in first[1] and "Reading 23" not in first[1]
    assert "Reading 23" in second[1] and "Reading 22" not in second[1]


def test_slide_fit_shares_rules_and_keeps_problems_with_the_slide():
    fixed = "<!-- layout: points -->\n## Cooling fell in the trial\n- First point\n- Second point"
    fake = FakeProvider(fixed)
    info = model("gpt-4o", kind="openai")
    agents = StudioWorkAgents(gateway(fake, info), "slides", cache_key="fit")
    sources = pool()
    slides = [
        "<!-- layout: points -->\n## The main findings [2][2]",
        "<!-- layout: section -->\n# The conclusion\nFirst line\nSecond line",
    ]
    for index, slide in enumerate(slides, 1):
        assert agents.fit(info, "low", Spec("slides", "team"), index, sources, slide) == fixed

    first, second = fake.requests
    assert first["prompt_cache_key"] == second["prompt_cache_key"] == "fit"
    system = first["messages"][0]["content"]
    assert system == second["messages"][0]["content"] and system.startswith("Some slides break")
    assert first["messages"][1]["content"].split(P.TASK_BOUNDARY)[0] == (
        "The material:\n\n" + agents._passage(sources.by_ref()[2])
    )
    assert second["messages"][1]["content"].startswith(P.TASK_BOUNDARY)
    for index, (slide, request) in enumerate(zip(slides, fake.requests, strict=True), 2):
        shared, task = request["messages"][1]["content"].split(P.TASK_BOUNDARY)
        assert slide not in system + shared
        assert all(item.text not in task + system for item in sources.items)
        assert f"Slide {index} problems:" in task and f"Slide {index} as written:\n{slide}" in task
        problems = fmt.check_slide(fmt.parse_slide(slide), first=False, read=False)
        assert problems and all(p in task and p not in system + shared for p in problems)


@pytest.mark.parametrize("reading_field", ["context", "text", "snapshot"])
def test_decisions_keep_the_outline_and_show_the_new_reading(reading_field):
    fake = FakeProvider(
        '{"actions":[{"do":"read_source","source":1}]}',
        '{"actions":[{"do":"reply","text":"I read the passage."}]}',
    )
    info = model("gpt-4o", kind="openai")
    budget = RunBudget(8, 8, 200, 200, phase="turn")
    gate = a_gate()
    gate.work.version_map = [2, 1]
    passage = "Measurements began in June. " + "More data. " * 20 + "The trial ended in August."
    full = passage + " Details." * 100 + "Beyond the limit."

    def read(item):
        assert item.ref == 2
        if reading_field == "snapshot":
            citation = item.citation.model_copy(update={
                "quote": full, "support_text": full,
                "support_spans": [{"block_id": item.citation.block_id}],
            })
            return replace(item, text=full, payload=(citation, None))
        return replace(item, **{reading_field: full})

    agent = planning_agent(
        gate, fake, model=info, budget=budget, gateway=BudgetedGateway(gateway(fake, info), budget),
        reader=read, seeds=pool().items, notes=Notes(sources=(("Trial", "A brief summary"),)),
    )
    result = agent.run()
    assert result.outcome == "replied"
    assert "Measurements began in June." in result.steps[0]["note"]
    assert "ended in August" not in result.steps[0]["note"]
    first, second = fake.requests
    assert is_orchestrating(first) and first["messages"][0] == second["messages"][0]
    assert first["prompt_cache_key"] == second["prompt_cache_key"] == "studio:conv"
    before, after = [r["messages"][-1]["content"] for r in fake.requests]
    shared = before.split("Conversation:")[0]
    assert after.startswith(shared)
    assert shared.index("Brief (") < shared.index("A brief summary") < shared.index("Pool:")
    assert (
        shared.index("[1] Source 2") < shared.index("[2] Source 1")
        < shared.index("[3] Source 3") < shared.index("Parts:")
    )
    assert passage not in before and f"[1] {passage}" in after and "Beyond the limit." not in after
    assert after.index("Parts:") < after.index("This turn so far:") < after.index("Budget left:")
    assert before.endswith("Budget left: 12 decisions · 200 model calls · 8 searches")
    assert after.endswith("Budget left: 11 decisions · 199 model calls · 7 searches")

    # Reopening the same stored workspace must not cost another tool call.
    resumed = FakeProvider('{"actions":[{"do":"reply","text":"I remember."}]}')
    next_turn = planning_agent(gate, resumed, kind="continue")
    held = next_turn.pool.by_ref()[2]
    assert held.context == full
    if reading_field == "snapshot":
        assert held.citation.support_spans == [{"block_id": held.citation.block_id}]
    else:
        assert held.citation.quote == pool().by_ref()[2].text
    assert next_turn.run().outcome == "replied"
    reopened = resumed.requests[0]["messages"][-1]["content"]
    assert f"[1] {passage}" in reopened and "Beyond the limit." not in reopened
    assert next_turn.ctx.budget.searches == 0
    scoped = planning_agent(gate, resumed, evidence_allowed=lambda item: item.ref != 2)
    assert passage not in scoped._view()


def test_planning_appends_new_sources_without_changing_the_existing_prefix():
    fake = FakeProvider(
        '{"actions":[{"do":"search_library","query":"weather adjustment"}]}',
        '{"actions":[{"do":"reply","text":"I found another source."}]}',
    )
    info = model("gpt-4o", kind="openai")
    sources = pool().items
    tool = Tool("search_library", "the library", lambda _: sources[2:], "your library", grade=False)
    with usage.job("outputs", ref="plan-conversation"):
        agent = planning_agent(
            a_gate(authority=None), fake, gateway=gateway(fake, info), model=info,
            seeds=sources[:2], library_tool=tool, history=[("Previous question", "Previous reply")],
        )
        assert agent.run().outcome == "replied"
    first, second = fake.requests
    assert first["prompt_cache_key"] == second["prompt_cache_key"] == "studio:plan-conversation"
    before, after = [r["messages"][-1]["content"] for r in fake.requests]
    prefix = before.split("\nArtifacts:")[0]
    assert "[1] Source 1" in prefix and "[2] Source 2" in prefix
    assert prefix.index("Parts:") < prefix.index("Conversation:") < prefix.index("Previous reply")
    assert after.startswith(prefix + "\nAdded to the pool this turn:\n  [3] Source 3")
    assert "2 sources found since it was written" in before
    assert "3 sources found since it was written" in after
    assert after.index("Conversation:") < after.index("Artifacts:") < after.index("Approach:")


class Answer(BaseModel):
    answer: str


@pytest.mark.parametrize(
    "reported,cached",
    [
        ({"prompt_cache_hit_tokens": 0, "prompt_tokens_details": {"cached_tokens": 1}}, 0),
        (
            {
                "prompt_tokens_details": {"cached_tokens": 2},
                "input_tokens_details": {"cached_tokens": 3},
            },
            2,
        ),
        (
            {
                "input_tokens_details": SimpleNamespace(cached_tokens=3),
                "cache_read_input_tokens": 4,
            },
            3,
        ),
        ({"prompt_tokens": 20, "cache_read_input_tokens": 4, "cached_tokens": 5}, 4),
        ({"prompt_cache_hit_tokens": -1, "cache_read_input_tokens": True, "cached_tokens": 5}, 5),
    ],
)
def test_cache_usage_preserves_provider_precedence_and_reported_zero(reported, cached):
    counts = SimpleNamespace(input_tokens=20, output_tokens=7, **reported)
    assert llm._usage(counts) == {"input": 20, "output": 7, "cached": cached, "reasoning": None}
    chat = dict(vars(counts), prompt_tokens=19, completion_tokens=0)
    assert llm._usage(chat) == {"input": 19, "output": 0, "cached": cached, "reasoning": None}


@pytest.mark.parametrize(
    "reported,total,cached",
    [
        (
            {
                "input_tokens": 50,
                "cache_read_input_tokens": 1000,
                "cache_creation_input_tokens": 100,
            },
            1150, 1000,
        ),
        ({"input_tokens": 1150, "input_tokens_details": {"cached_tokens": 1000}}, 1150, 1000),
        ({"input_tokens": 50, "cache_read_input_tokens": 1000}, 1050, 1000),
        ({"input_tokens": 0, "cache_creation_input_tokens": 100}, 100, None),
        ({"input_tokens": 0, "cache_read_input_tokens": 0}, 0, 0),
        ({"cache_read_input_tokens": 1000}, None, 1000),
        ({"input_tokens": 20, "prompt_cache_hit_tokens": 0, "cache_read_input_tokens": 4}, 20, 0),
        ({"input_tokens": 20, "prompt_tokens_details": {}, "cache_read_input_tokens": 4}, 20, 4),
    ],
)
def test_usage_sums_only_split_input_counters(reported, total, cached):
    counts = llm._usage(reported)
    assert (counts["input"], counts["cached"]) == (total, cached)


def test_oversized_citation_numbers_are_ignored_without_losing_other_references():
    digits = "9" * 5000
    assert citations.citation_numbers("[" + digits + "]") == []
    assert citations.citation_numbers("[123456,1234567]") == [123456]
    mixed = f"[2, {digits}，3][d:{digits}][1]"
    assert citations.citation_numbers(mixed) == [2, 3, 1]
    assert citations.check_citations(mixed, {1, 2, 3}) == ("[2][3][1]", [2, 3, 1])
    assert citations.collapse_citations(mixed) == "[2][3][1]"
    assert citations.renumber_citations(mixed, [2, 3, 1]) == "[1][2][3]"


def test_transcript_preserves_the_verbatim_wire_prefix_through_twenty_exchanges():
    info = model("gpt-4o", kind="openai")
    fake = FakeProvider('{"answer":"ok"}')
    models = gateway(fake, info)
    history = tuple(
        turn for i in range(20)
        for turn in (Turn("user", f"问题 {i}"), Turn("assistant", f"Answer {i}\n" + "字" * 500))
    )

    def measure(turns):
        return models.measure(info, system="Shared", messages=turns).input

    budget = measure(history)
    for end in (len(history) - 2, len(history)):
        fitted = fit_transcript(
            history[:end], budget_tokens=budget, measure=measure, excerpt_fn=_history_excerpt,
        )
        assert fitted == Transcript(list(history[:end]))
        models.complete_json(
            info, Answer, system="Shared", prompt=f"Task {end}", history=fitted.turns,
            schema_at="end",
        )
    before, after = (request["messages"] for request in fake.requests)
    prefix = json.dumps(before[:-1], ensure_ascii=False).encode()
    assert json.dumps(after[:-3], ensure_ascii=False).encode() == prefix


def _transcript_size(turns):
    return sum(len(turn.content) for turn in turns)


def test_transcript_cuts_a_stable_block_of_old_answers_only_on_overflow():
    # The first cut would split a run of adjacent citations.
    answer = "开头".ljust(264, "x") + "[1][2]" + "y" * 728 + "结尾"
    history = [
        turn for i in range(12)
        for turn in (Turn("user", f"Q{i}"), Turn("assistant", answer, "model", "reasoning"))
    ]
    original = list(history)
    budget = _transcript_size(history) - 1

    def fit(turns):
        return fit_transcript(
            turns, budget_tokens=budget, measure=_transcript_size, excerpt_fn=_history_excerpt,
        )

    fitted = fit(history)
    assert history == original and fit(history) == fitted
    assert fitted.turns[::2] == history[::2]
    assert 1 < fitted.excerpted < len(history) // 2 and fitted.omitted == 0
    assert _transcript_size(history) - _transcript_size(fitted.turns) >= budget // 4
    cut = fitted.excerpted * 2
    assert fitted.turns[cut:] == history[cut:]
    for turn in fitted.turns[1:cut:2]:
        assert turn.role == "assistant" and turn.reasoning is None
        assert turn.content == _history_excerpt(answer, 400)
        assert turn.content.startswith("开头") and turn.content.endswith("结尾")
        assert "[" not in turn.content and "]" not in turn.content
    appended = fit([*history, Turn("user", "Next"), Turn("assistant", "New reply")])
    assert appended.turns[:len(history)] == fitted.turns


def test_transcript_omits_only_after_excerpts_and_preserves_unpaired_turns():
    history = [
        Turn("assistant", "A" * 900), Turn("user", "First"), Turn("user", "Correction"),
        Turn("assistant", "B" * 900), Turn("user", "Latest"),
        Turn("assistant", "C" * 700, "model", "original reasoning"),
    ]
    expected = [
        Turn("assistant", COMPACTED_MARKER), *history[1:3],
        Turn("assistant", _history_excerpt(history[3].content, 400)), *history[-2:],
    ]
    fitted = fit_transcript(
        history, budget_tokens=_transcript_size(expected), measure=_transcript_size,
        excerpt_fn=_history_excerpt,
    )
    assert fitted == Transcript(expected, excerpted=1, omitted=1)
    mandatory = [Turn("user", "A question"), Turn("assistant", "Yes"), *history[-2:]]
    assert fit_transcript(
        mandatory, budget_tokens=1, measure=_transcript_size, excerpt_fn=_history_excerpt,
    ) == Transcript(mandatory)


def test_stopped_followups_protect_the_last_answer_and_markers_survive_refitting():
    assert (STOPPED_MARKER, COMPACTED_MARKER) == ("<stopped/>", "<compacted/>")
    history = [
        Turn("user", "Old question"), Turn("assistant", "A" * 900),
        Turn("user", "Explain"), Turn("assistant", "B" * 900, "model", "intact"),
        Turn("user", "First correction"), Turn("assistant", STOPPED_MARKER),
        Turn("user", "Second correction"), Turn("assistant", STOPPED_MARKER),
    ]
    fitted = fit_transcript(
        history, budget_tokens=1, measure=_transcript_size, excerpt_fn=_history_excerpt,
    )
    assert fitted == Transcript(
        [history[0], Turn("assistant", COMPACTED_MARKER), *history[2:]], omitted=1,
    )

    def excerpt(text, limit):
        assert text == history[3].content
        return _history_excerpt(text, limit)

    extended = [*fitted.turns, Turn("user", "Continue"), Turn("assistant", "C" * 900)]
    refitted = fit_transcript(
        extended, budget_tokens=1, measure=_transcript_size, excerpt_fn=excerpt,
    )
    assert refitted.turns[:3] == extended[:3]
    assert refitted.turns[3].content == COMPACTED_MARKER
    assert refitted.turns[4:] == extended[4:]


def test_ask_v4_reuses_the_writer_prefix_across_reads_audit_and_followup():
    # Ten distinct, multi-paragraph previews dominate the variable cost of each request.
    passages = [
        Evidence("library", f"Survey {i}", f"Window {i}: " + "Observations of the trial. " * 18)
        for i in range(10)
    ]
    expanded = "Full read: the measured change in the first survey was 12 percent."
    library = Tool("search_library", "Library", lambda _: passages, "your library", grade=False)
    tools = Toolbox((library,), reader=lambda _: expanded)
    fake = FakeProvider(agent_replies(
        "The reported change was 12 percent [1].",
        {"action": "search_library", "query": "survey change"},
        {"action": "read_source", "ref": 1},
        {"action": "answer"},
    ))
    models = gateway(fake)
    agent = AskAgent(models)
    info = models.models[0]
    one = agent.run("How much changed?", [], tools, info, "high", cache_key="stable")
    assert one.checked
    two = agent.run(
        "Repeat the measured change.", [], tools, info, "high", cache_key="stable",
        transcript_records=one.new_transcript_records, epoch_id=one.epoch_id, pool=one.evidence,
    )
    assert two.checked
    opened, searched, write, audit, followup, followup_audit = fake.requests
    assert all(request["tools"] == opened["tools"] for request in fake.requests)
    assert any(tool["function"]["name"] == "report_checks" for tool in opened["tools"])

    def encoded(messages):
        return json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode()

    def prefix(before, after, minimum=1.0):
        old, new = before["messages"], after["messages"]
        # Compare complete messages in transmitted field order, without sorting keys away.
        common = 0
        for left, right in zip(old, new, strict=False):
            if left["role"] != right["role"]:
                break
            if encoded(left) != encoded(right):
                break
            common += 1
        fraction = len(encoded(old[:common])) / len(encoded(old))
        assert fraction >= minimum
        if minimum == 1:
            assert common == len(old)
        assert before["messages"][0] == after["messages"][0]

    prefix(opened, searched)
    prefix(searched, write)
    prefix(write, audit, 0.85)
    prefix(write, followup, 0.80)
    prefix(followup, followup_audit, 0.85)
    previews = searched["messages"][-1]
    assert previews["role"] == "tool"
    assert all(f"Window {i}:" in previews["content"] for i in range(10))
    assert expanded not in previews["content"]
    assert expanded in write["messages"][-1]["content"]
    assert write["messages"][-3] == previews
    assert audit["messages"][-2]["role"] == "assistant"
    assert '"draftHash"' in audit["messages"][-1]["content"]
    assert '"draftHash"' not in encoded(followup["messages"]).decode()
    assert followup["messages"][-2]["role"] == "assistant"
    assert followup["messages"][-2]["content"] == audit["messages"][-2]["content"]


def test_restyle_workers_and_json_use_the_job_active_at_request_time():
    fake = FakeProvider(build_router)
    info = model("gpt-4o", kind="openai")
    agents = StudioAgents(gateway(fake, info))
    with usage.job("outputs", "slides", ref="saved-deck"):
        D.restyle(agents, info, fmt.split_slides(DECK), "light", workers=12)
    assert len(fake.requests) >= 2
    assert {r["prompt_cache_key"] for r in fake.requests} == {"studio:saved-deck"}

    fake.replies[:] = ['{"answer":"ok"}']
    with usage.job("outputs", ref="another-deck"):
        agents._json(info, Answer, "Rules", "Task", "low")
    assert fake.requests[-1]["prompt_cache_key"] == "studio:another-deck"
    agents._json(info, Answer, "Rules", "Task", "low")
    assert "prompt_cache_key" not in fake.requests[-1]


@usage.job("outputs", ref="ignored-when-explicit")
def test_studio_leaves_one_schema_repair_to_the_gateway():
    fake = FakeProvider('{"wrong": 1}')
    info = model("gpt-4o", kind="openai")
    agents = StudioAgents(gateway(fake, info), cache_key="repair")
    with pytest.raises(StructuredOutputError):
        agents._json(info, Answer, "Shared rules", "Task", "low")
    first, repair = fake.requests
    assert first["prompt_cache_key"] == repair["prompt_cache_key"] == "repair"
    assert repair["messages"][:-2] == first["messages"]
    assert repair["messages"][-2]["content"] == '{"wrong": 1}'


@pytest.mark.parametrize("partial", ["", "Only the first paragraph"])
def test_studio_retries_a_truncated_response_once_at_low_effort(partial):
    fake = FakeProvider({"finish": "length", "reasoning": "Thinking", "content": partial}, "Done")
    agents = StudioAgents(gateway(fake))
    assert agents._text(model(), "Shared rules", "Task", "high") == "Done"
    assert [request["reasoning_effort"] for request in fake.requests] == ["high", "low"]


@pytest.mark.parametrize("partial", ["", "Only the first paragraph"])
def test_studio_reports_stream_truncation_without_appending_another_stream(partial):
    fake = FakeProvider({"finish": "length", "content": partial}, "Another response")
    chunks = []
    with pytest.raises(TruncatedOutputError):
        StudioAgents(gateway(fake))._text(model(), "Rules", "Task", "high", on_text=chunks.append)
    assert len(fake.requests) == 1 and "".join(chunks) == partial


@pytest.mark.parametrize("effort, calls", [("low", 1), ("high", 2)])
def test_studio_never_accepts_incomplete_buffered_text(effort, calls):
    fake = FakeProvider({"finish": "length", "content": "Only the first paragraph"})
    with pytest.raises(TruncatedOutputError):
        StudioAgents(gateway(fake))._text(model(), "Rules", "Task", effort)
    assert len(fake.requests) == calls


@pytest.mark.parametrize("effort", [None, "off", "low", "high"])
def test_studio_does_not_retry_low_effort_or_match_error_words(effort):
    error = ModelError("ran out of room") if effort == "high" else TruncatedOutputError("limit")
    fake = FakeProvider(error)
    with pytest.raises(type(error)):
        StudioAgents(gateway(fake))._text(model(), "Shared rules", "Task", effort)
    assert len(fake.requests) == 1


@pytest.mark.parametrize("schema_at", ["system", "end"])
def test_json_schema_placement_and_retry_preserve_history(schema_at):
    fake = FakeProvider('{"wrong": 1}', '{"answer": "ok"}')
    history = [Turn("user", "Earlier question"), Turn("assistant", "Earlier reply")]
    kwargs = {"schema_at": "end"} if schema_at == "end" else {}  # test the default too
    models = gateway(fake)
    info = models.models[0]
    messages = [*history, Turn("user", "Task")]
    with patch.object(llm, "_input_cost", wraps=llm._input_cost) as cost:
        models.measure(info, system="Shared rules", messages=messages, schema=Answer, **kwargs)
        measured = cost.call_args.args[0]
    assert messages == [*history, Turn("user", "Task")]
    result, _ = models.complete_json(
        info, Answer, system="Shared rules", prompt="Task", history=history, **kwargs
    )
    assert result.answer == "ok"
    first, retry = [r["messages"] for r in fake.requests]
    assert measured == first
    schema = "Reply with one JSON object and nothing else. It must match this JSON schema:\n" + (
        json.dumps(Answer.model_json_schema(), ensure_ascii=False)
    )
    assert first[1:3] == [
        {"role": "user", "content": "Earlier question"},
        {"role": "assistant", "content": "Earlier reply"},
    ]
    assert first[0]["content"] == (
        "Shared rules" if schema_at == "end" else "Shared rules\n\n" + schema
    )
    assert first[-1]["content"] == ("Task\n\n" + schema if schema_at == "end" else "Task")
    assert retry[: len(first)] == first
    assert retry[-1]["content"].startswith("That was not valid JSON")


def test_warm_map_runs_remaining_items_concurrently_and_keeps_context():
    context = contextvars.ContextVar("cache_test", default="missing")
    context.set("build")
    first_done = threading.Event()
    fanout = threading.Barrier(2)

    def worker(index):
        assert context.get() == "build"
        if index == 0:
            first_done.set()
        else:
            assert first_done.is_set()
            fanout.wait(timeout=5)
        return index

    assert warm_map(worker, [0, 1, 2], 2) == [0, 1, 2]
    assert warm_map(worker, [], 2) == []
    assert warm_map(worker, [0], 2) == [0]


def test_design_warms_first_actual_request_after_a_figure():
    figure = "<!-- layout: figure -->\n## A figure\n![Figure](gunther-asset:figure)"
    slides = [figure, *fmt.split_slides(DECK)[:2]]
    fake = TrackedProvider(build_router)
    D.design_slides(StudioAgents(gateway(fake)), model(), slides, "light", workers=2)
    assert fake.events[:2] == [("start", "design"), ("end", "design")]
    assert len(fake.requests) == 2


def _prefix(request):
    return request["messages"][1]["content"].split(P.TASK_BOUNDARY)[0]


def test_large_material_keeps_index_in_fixed_order_and_checks_originals(monkeypatch):
    monkeypatch.setattr(material, "DIRECT_TOKENS", 1)
    monkeypatch.setattr(material, "PART_TOKENS", 1)
    sources = pool()
    sample = science_pool(warning=True).items[0]
    for i, item in enumerate(sources.items):
        citation = item.citation.model_copy(update={
            "figures": sample.citation.figures, "source_metadata": {"year": 2026},
        })
        sources.items[i] = replace(
            item, locator=f"p. {item.ref}", payload=(citation, None),
            context=item.text + " Background." * 100 + f" End of passage {item.ref}.",
            extraction_warnings=sample.extraction_warnings,
        )
    sources.items.reverse()

    def route(request):
        if "research analyst reading part" in task_of(request):
            ref = next(i.ref for i in sources.items if i.context in _prefix(request))
            return json.dumps({"facts": [{"text": "Reading note", "refs": [ref]}]})
        return build_router(request)

    fake = FakeProvider(route)
    agents = StudioAgents(gateway(fake), design=False)
    build_studio(agents, model(), "high", Spec("report", "collaborator"), sources, Notes())
    calls = [r for r in fake.requests if "research analyst reading part" not in task_of(r)]
    prefix = _prefix(calls[0])
    assert "Notes from the material" in prefix and prefix.count("Reading note") == 3
    offsets = [prefix.index(f"[{n}] (Source {n} · p. {n})") for n in (1, 2, 3)]
    assert offsets == sorted(offsets)
    for marker in (
        "gunther-asset:ast_signal", "Figure provenance:", "Extraction warnings:",
        'Source metadata: {"year": 2026}',
    ):
        assert prefix.count(marker) == 3
    assert "End of passage" not in prefix
    checks = []
    for request in calls:
        seen = _prefix(request)
        if step_of(request) == "claim check":
            checks.append(seen)
            assert "Cited passages (in full):" in seen
            assert "Notes from the material" not in seen and "Reading note" not in seen
        else:
            assert seen == prefix
    for item in sources.items:
        assert any(agents._passage(item) in check for check in checks)
        assert any(agents._passage(item) not in check for check in checks)


def test_scientific_notes_keep_figures_warnings_and_exact_cited_text(tmp_path, monkeypatch):
    sources = science_pool(warning=True)
    sources.items[0] = replace(
        sources.items[0], context=sources.items[0].text + " More text." * 100 + "Final detail.",
    )
    science = science_router()

    def route(request):
        if "research analyst reading part" in task_of(request):
            return '{"facts":[{"text":"Study note","refs":[1]}]}'
        return science(request)

    fake = FakeProvider(route)
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(window=32_000))
    agents = StudioAgents(models, use="read", design=False, asset_reader=pixels(tmp_path))
    built = build_studio(
        agents, model(), "low", Spec("slides", "Researchers", brief="Explain this study"),
        sources, Notes(),
    )
    assert built.approach["purpose"] == "explain_study"
    assert "gunther-asset:ast_signal" in built.content
    source = material.Material.of(sources.items, ContextLimits(window=32_000))
    assert source.figures == "![Controlled experiments](gunther-asset:ast_signal)"
    assert source.figures in agents._figures(source)
    writer = next(r for r in fake.requests if task_of(r).startswith("Write the scientific"))
    prefix = _prefix(writer)
    assert "Study note" in prefix and "Final detail." not in prefix
    for marker in (
        source.figures, "Figure provenance:", "Extraction warnings:", "Source metadata:",
    ):
        assert marker in prefix
    checks = [_prefix(r) for r in fake.requests if "sentence-checking step" in task_of(r)]
    assert any(agents._passage(sources.items[0]) in check for check in checks)
    assert all("Actual image readings" in check and "Study note" not in check for check in checks)


@pytest.mark.parametrize("window", [None, 32_000, 128_000])
def test_conversation_checks_and_replanning_use_the_known_window(monkeypatch, window):
    sources = pool()
    sources.items[:] = [
        replace(i, context=i.text + " Some context." * 100 + f" Tail {i.ref}.")
        for i in sources.items
    ]

    def route(request):
        if "research analyst reading part" in task_of(request):
            return '{"facts":[{"text":"Saved note","refs":[2]}]}'
        return router(request)

    fake = FakeProvider(route)
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(window=window))
    agents = StudioWorkAgents(models, "report")
    agents.check_built(model(), "## Savings\nThe adjusted saving was 9% [2].", sources, 1)
    check = _prefix(fake.requests[0])
    agents.replan_work(
        model(), "low", Spec("report", "collaborator"), sources, Notes(), lambda _: None,
        {"answer": "Compare the savings."}, [], [], "",
    )
    story = next(_prefix(r) for r in fake.requests if "planning a written report" in task_of(r))
    reads = [r for r in fake.requests if "research analyst reading part" in task_of(r)]
    if window == 32_000:
        assert len(reads) == 1
        assert "Cited passages (in full):" in check and "Tail 2." in check
        assert "Tail 1." not in check and "Tail 3." not in check
        assert "Saved note" in story and "Tail" not in story
    else:
        assert check == story == "The material:\n\n" + agents._material(sources.items)
        assert not reads


def test_check_measurement_includes_the_wrapped_cited_material_and_image_readings(monkeypatch):
    fake = FakeProvider('{"answer":"ok"}')
    models = gateway(fake)
    monkeypatch.setattr(models, "context_limits", lambda _: ContextLimits(window=32_000))
    sources = pool()
    agents = StudioAgents(models)
    agents.scientific_context = {"figure_readings": [{"asset_id": "figure"}]}
    checker = agents._checker(model(), sources.by_ref(), None, cited=[2]).gateway
    assert checker.context_window(model()) == 32_000
    assert checker.context_limits(model()) == models.context_limits(model())
    cost = checker.measure(model(), system="Rules", messages="Check", schema=Answer)
    checker.complete_json(model(), Answer, system="Rules", prompt="Check")
    system, prompt = fake.requests[0]["messages"]
    assert "Actual image readings" in prompt["content"]
    assert agents._passage(sources.items[1]) in prompt["content"]
    assert cost == models.measure(model(), system=system["content"], messages=prompt["content"])


def test_check_view_reduces_duplicates_then_tails_without_using_notes():
    items = [
        replace(item, text="Start " + "x" * 900 + f" EVIDENCE {item.ref}.")
        for item in pool().items
    ]
    limits = ContextLimits(window=32_000)
    source = material.Material.of(items, limits)
    source.digest = ["Reading notes"]
    refs = [i.ref for i in items]
    full = source.text(view="check", cited=refs)
    room = budget_for_limits(limits)
    tails = source.text(room - 160, view="check", cited=refs)
    index = source.text(room - 35, view="check", cited=refs)
    assert "Reading notes" not in full + tails + index
    assert "Cited passages (continued)" in tails and "Start" not in tails
    assert "Notes cut" not in tails + index and "EVIDENCE" not in index
    for item in items:
        assert StudioAgents._passage(item) in full
        assert f"EVIDENCE {item.ref}" in tails
        assert f"[{item.ref}] ({item.title})" in index


def test_bisected_checks_bind_child_refs_and_keep_cache_key(monkeypatch):
    info = model("gpt-4o", kind="openai")
    sources = pool()
    sources.items[:] = [
        replace(i, text="研" * 950 + f" Detail {i.ref}.") for i in sources.items[:2]
    ]
    refused = []

    def reply(request):
        # The provider can reject an eligible batch even after a local size check.
        if "(2) " in task_of(request):
            refused.append(request)
            raise ContextLengthError("Cannot fit both", model_ref=info.ref)
        return router(request)

    fake = FakeProvider(reply)
    models = gateway(fake, info)
    limits = ContextLimits(input=4000)
    monkeypatch.setattr(models, "context_limits", lambda _: limits)
    agents = StudioAgents(models, cache_key="studio:checking")
    verdicts = agents._claims(
        info, "The trial followed 412 buildings [1].\nThe adjusted saving was 9% [2].",
        sources.by_ref(),
    )
    assert len(verdicts) == 2 and all(v["verdict"] == "supported" for v in verdicts.values())
    children = [r for r in fake.requests if r not in refused]
    assert len(children) == 2
    for i, request in enumerate(children, 1):
        assert request["prompt_cache_key"] == "studio:checking"
        assert f"Detail {i}." in _prefix(request) and f"Detail {3 - i}." not in _prefix(request)
        assert material.tokens(request_text(request)) <= budget_for_limits(limits)


@pytest.mark.parametrize("kind", ["report", "audio"])
def test_unchecked_claims_are_reported_at_verification(kind):
    fake = FakeProvider('{"sentences":[]}')
    agents = StudioAgents(gateway(fake))
    run = Run(Spec(kind, "collaborator"), "")
    sources = pool()
    parts = ["A: The trial followed 412 buildings [1]."]
    drafts = agents.verify(model(), run, parts, sources, lambda _: None)
    assert any(v["verdict"] == "unchecked" for v in drafts[0].verdicts.values())
    assert agents.skipped[-1]["label"] == "Some claims could not be checked"
    assert "unchecked" in agents.trail[-1]["detail"]


def test_same_key_evidence_change_past_900_invalidates_studio_verdict():
    sources = pool()
    original = replace(sources.items[0], text="x" * 920 + " The result was true.")
    sources.items[0] = original
    text = "The result was true [1]."
    fake = FakeProvider(router)
    agents = StudioWorkAgents(gateway(fake), "report")
    previous = agents.check_built(model(), text, sources, 1).verdicts
    assert agents._claims(model(), text, sources.by_ref(), prior=previous) == previous
    assert len(fake.requests) == 1
    sources.items[0] = replace(original, text="x" * 920 + " The result was false.")
    assert sources.items[0].key == original.key
    checked = agents.check_edit(
        model(), text, sources, PartRec(text=text, inputs="same", verdicts=previous), 1, None,
    )
    assert len(fake.requests) == 2 and "The result was false." in _prefix(fake.requests[-1])
    assert checked.verdicts.keys() != previous.keys()


def test_optional_repairs_skip_on_fitted_refusal_and_cover_reserves_actual_output(monkeypatch):
    error = ContextLengthError("Over the limit", model_ref=model().ref)
    fake = FakeProvider(error)
    models = gateway(fake)
    limits = ContextLimits(window=32_000)
    monkeypatch.setattr(models, "context_limits", lambda _: limits)
    agents = StudioAgents(models)
    sources = pool()
    for n in range(100):
        sources.adopt(Evidence("library", f"Study {n}", "測" * 200))
    run = Run(Spec("slides", "scientist"), "talk")
    run.material = material.Material.of(sources.items, limits)
    drafts = [Draft(text, {}) for text in fmt.split_slides(DECK)]

    def try_optional(step):
        return agents._within_window(
            model(), run, sources, Notes(), lambda _: None, {}, None, step,
        )

    assert try_optional(lambda: agents._cover(model(), drafts, sources, run.material)) is drafts
    assert try_optional(lambda: agents._fix_claims(
        model(), drafts[:1], sources.by_ref(), material=run.material,
    )) is None
    assert len(fake.requests) == 2 and len(agents.skipped) == 2
    for request in fake.requests:
        assert material.tokens(request_text(request)) <= budget_for_limits(limits, output=16_000)
    assert all(row["reason"] == "Over the limit" for row in agents.skipped)


def test_edit_and_fit_keep_selected_content_within_measured_input(monkeypatch):
    fixed = "<!-- layout: points -->\n## Cooling fell in the trial\n- One point\n- Another point"
    fake = FakeProvider("UNCHANGED", fixed)
    models = gateway(fake)
    limits = ContextLimits(window=24_000, input=6000, density=1.1)
    monkeypatch.setattr(models, "context_limits", lambda _: limits)
    agents = StudioWorkAgents(models, "slides")
    sources = pool()
    sources.items[:] = [replace(i, context="研" * 3000) for i in sources.items]
    parts = fmt.split_slides(DECK)
    titles = [fmt.parse_slide(part).title for part in parts]
    parts[-1] += "\n" + "字" * 9000
    spec = Spec("slides", "team")
    assert agents.write_part(
        model(), "low", spec, parts, titles, 1, sources, instruction="Clarify it.", refs=[1],
    ) == parts[1]
    slide = "<!-- layout: points -->\n## The main findings [1][2][3]"
    assert agents.fit(model(), "low", spec, 1, sources, slide) == fixed
    first, second = fake.requests
    assert parts[1] in task_of(first) and "Clarify it." in task_of(first)
    assert slide in task_of(second)
    for request in fake.requests:
        assert "[1] (Source 1)" in request_text(request)
        assert material.tokens(request_text(request)) <= budget_for_limits(limits, output=16_000)


def test_concurrent_checks_do_not_replace_asks_gateway():
    fake = FakeProvider(router)
    agents = StudioAgents(gateway(fake))
    original = agents.ask.gateway
    sources = pool().by_ref()
    materials = ["First build material", "Second build material"]
    with ThreadPoolExecutor(2) as workers:
        list(
            workers.map(
                lambda material: agents._claims(
                    model(), "The adjusted saving is 9% [2].", sources, material=material
                ),
                materials,
            )
        )
    assert agents.ask.gateway is original
    prefixes = [r["messages"][1]["content"].split(P.TASK_BOUNDARY)[0] for r in fake.requests]
    assert set(prefixes) == {"The material:\n\n" + m for m in materials}
