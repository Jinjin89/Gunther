"""Ask's native calls, pinned reads, ordered observations and replay contracts."""

from __future__ import annotations

import json
from dataclasses import replace
from threading import Barrier, Event

import pytest
from fake_models import FakeProvider, agent_replies, gateway, model
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from test_agent import SIDECAR, app_for, lib, passage, ready_session

from evals.sse import AnswerStreamError, ask_turn
from gunther import trace
from gunther.agent import CORE_SYSTEM, AskAgent, Limits
from gunther.ask_research import Budget
from gunther.ask_turns import _pool_state, _requested_refs, conversation_history, conversation_pool
from gunther.claim_checks import check_evidence_hash
from gunther.context import STOPPED_MARKER
from gunther.database import Base
from gunther.evidence import CONTEXT_CHARS, KeyResultMatch, Toolbox, ToolFailure
from gunther.evidence_reader import OUTLINE_CHARS, read_snapshot, read_targeted, source_outline
from gunther.evidence_service import EvidenceService, _LibraryScope
from gunther.key_result_origins import _pieces
from gunther.llm import REQUEST_ADMISSION, Turn
from gunther.models import (
    ContentBlock,
    KnowledgeBaseSource,
    KnowledgeSession,
    SessionMessage,
    Source,
    SourceIndexHead,
    SourceRevision,
    utc_now,
)
from gunther.schemas import (
    ConversationCitationOut,
    CreateKnowledgeSessionInput,
    CreateSessionMessageInput,
)
from gunther.skillbook import ask_skills
from gunther.tools.registry import ToolContext

ANSWER = {"action": "answer"}


def call(name, **arguments):
    return {"name": name, "arguments": arguments}


def batch(*calls):
    return {"calls": list(calls)}


def run(fake, toolbox, question="Compare.", history=(), **kwargs):
    models = gateway(fake)
    return AskAgent(models).run(question, history, toolbox, models.models[0], "high", **kwargs)


def observations(request):
    return [
        json.loads(message["content"])
        for message in request["messages"] if message["role"] == "tool"
    ]


def test_read_informs_the_next_decision_without_replacing_the_preview():
    card = passage("Report", "A short card.")
    expanded = "A new lead. " + "Background. " * 30 + "The endpoint was independently checked."
    fake = FakeProvider(agent_replies(
        "It was checked [1].",
        batch(call("search_library", query="endpoint")),
        batch(call("read_source", ref=1)),
        ANSWER,
    ))
    tools = Toolbox((lib(lambda _: [card]),), reader=lambda _: expanded)
    result = run(fake, tools)
    first, search, read, audit = fake.requests
    assert not observations(first)
    [hit] = observations(search)
    [preview] = hit["results"]
    assert preview["text"] == card.text and preview["ref"] == 1
    assert expanded not in str(search)
    earlier, full = observations(read)
    assert earlier == hit
    assert full["ref"] == preview["ref"] and full["text"] == expanded
    assert full["quote"] == card.text
    assert read["messages"] == audit["messages"][:-2]
    [cited] = result.evidence
    assert cited.text == card.text and cited.context == expanded
    assert card.ref is None and not card.context


@pytest.fixture
def reading():
    engine = create_engine("sqlite://")
    tables = [Source, SourceRevision, SourceIndexHead, ContentBlock]
    Base.metadata.create_all(engine, tables=[table.__table__ for table in tables])
    sessions = sessionmaker(engine)
    blocks = [
        ("h1", "heading", "Approach", "Approach", 1, ""),
        ("start", "paragraph", "The first estimate.", "Approach", 1, ""),
        ("h2", "heading", "Results", "Results", 2, ""),
        ("data", "paragraph", "The measured value rose.", "Results", 2, ""),
        ("grid", "table", "A | 37", "Results", 3, "Table 2. Counts"),
        ("plot", "figure", "Plot detail", "Results", 3, "Figure 1. Change"),
        ("h3", "heading", "Discussion", "Discussion", 4, ""),
        ("last", "paragraph", "A remaining uncertainty.", "Discussion", 4, ""),
        ("ref", "reference", "Excluded text", "Bibliography", 5, ""),
    ]
    with sessions.begin() as db:
        db.add(Source(id="s", title="Report", kind="note", content="", content_hash="hash"))
        for revision in ("pinned", "new"):
            db.add(SourceRevision(id=revision, source_id="s", fingerprint=revision, parser="text"))
        db.add(SourceIndexHead(source_id="s", revision_id="new"))
        for order, (key, kind, text, heading, page, caption) in enumerate(blocks):
            db.add(
                ContentBlock(
                    id=key,
                    revision_id="pinned",
                    ordinal=order,
                    kind=kind,
                    content=text,
                    heading_path_json=json.dumps([heading]),
                    locator=f"Page {page}",
                    anchor_json=json.dumps({"page": page}),
                    payload_json=json.dumps({"caption": caption}),
                )
            )
        db.add(
            ContentBlock(
                id="replacement",
                revision_id="new",
                ordinal=0,
                kind="heading",
                content="Replacement",
                locator="Page 1",
            )
        )
    citation = ConversationCitationOut(
        id="citation",
        source_id="s",
        source_title="Report",
        quote="The first estimate.",
        source_revision_id="pinned",
        block_id="start",
        locator="Page 1",
        confidence=1.0,
        status="verified",
        ref=1,
    )
    service = EvidenceService()
    service.sessions = sessions
    item = replace(passage("Report", citation.quote, 1), payload=(citation, None))
    yield service, item
    engine.dispose()


def test_outline_then_read_a_named_section_of_the_pinned_source(reading):
    service, item = reading
    scope = _LibraryScope(["s"], [], None, {})
    tools = Toolbox(
        reader=service._ask_reader(False, scope),
        inspector=service._ask_inspector(scope),
        targeted_reader=service._ask_targeted_reader(scope),
    )
    fake = FakeProvider(agent_replies(
        "An estimate [1]. The value rose [2].",
        batch(call("outline", ref=1)),
        batch(call("read_source", ref=1)),
        batch(call("read_source", ref=1, at="Results")),
        ANSWER,
    ))
    result = run(fake, tools, pool=[item])
    opened, outlined, read, final, audit = fake.requests
    assert "outline" in [tool["function"]["name"] for tool in opened["tools"]]
    [index] = observations(outlined)
    contents = index["outline"]
    assert "Results" in contents and "4 blocks" in contents and "pp. 2–3" in contents
    assert "Table 2. Counts" in contents and "Figure 1. Change" in contents
    assert "Replacement" not in contents and "Bibliography" not in contents
    assert "The measured value rose." not in contents
    _, first = observations(read)
    _, prior, targeted = observations(final)
    assert first == prior and first["ref"] == 1
    assert targeted["ref"] == 2 and targeted["text"].startswith("Results\n\n")
    assert result.budget_usage["used"]["reads"] == 3
    original, read = result.evidence
    assert original.ref == 1 and original.citation.block_id == "start"
    assert original.context == "Approach\n\nThe first estimate."
    assert original.citation.quote == item.text
    assert read.ref == read.citation.ref == 2
    assert read.citation.block_id == "h2" and read.citation.source_revision_id == "pinned"
    assert read.text == read.citation.quote == "Results"
    assert read.locator == read.citation.locator == "Page 2"
    assert read.citation.anchor == {"page": 2}
    assert read.citation.id != original.citation.id and read.citation.assertion_id is None
    assert "A | 37" in read.context and "first estimate" not in read.context
    assert read.citation.support_text == read.context
    assert [s["blockId"] for s in read.citation.support_spans] == ["h2", "data", "grid", "plot"]
    assert final["messages"] == audit["messages"][:-2]
    assert result.checked and result.coverage["claims"][-1]["refs"] == [2]
    assert result.coverage["claims"][-1]["evidenceHash"] == check_evidence_hash([2], {2: read})
    with service.sessions() as db:
        pieces = _pieces(db, read.citation)
        assert ("data", "The measured value rose.") in [(b.id, text) for b, text in pieces]
        assert not any(block.id == "start" for block, _ in pieces)


def test_reading_a_table_already_in_context_keeps_the_other_section(reading):
    service, item = reading
    scope = _LibraryScope(["s"], [], None, {})
    tools = Toolbox(targeted_reader=service._ask_targeted_reader(scope))
    fake = FakeProvider(agent_replies(
        "An estimate [1]. The value rose [2].",
        batch(call("read_source", ref=1, at="Approach")),
        batch(call("read_source", ref=1, at="Results")),
        batch(call("read_source", ref=1, at="Table 2")),
        ANSWER,
    ))
    result = run(fake, tools, pool=[item])
    original, read = result.evidence
    assert "The first estimate." in original.context
    assert "The first estimate." not in read.context
    assert read.context.count("The measured value rose.") == 1
    spans = read.citation.support_spans
    assert len(spans) == len({span["blockId"] for span in spans}) == 4
    sent = observations(fake.requests[-2])
    assert [row["ref"] for row in sent] == [1, 2, 2]
    assert all("A | 37" in row["text"] for row in sent[1:])


@pytest.mark.parametrize("overflow", [False, True])
def test_overlapping_reads_merge_by_block_and_reopen_with_the_saved_spans(reading, overflow):
    service, item = reading
    with service.sessions() as db:
        left, middle, right = (db.get(ContentBlock, key) for key in ("h1", "start", "h2"))
        left.content = (
            "Earlier\n\nparagraph."
            if not overflow
            else "x" * (CONTEXT_CHARS - len(middle.content) - 2)
        )
        right.content = "A new detail."
        first = read_snapshot([left, middle])
        second = read_snapshot([middle, right])
    tools = Toolbox(reader=lambda _: first, targeted_reader=lambda *_: second)
    fake = FakeProvider(agent_replies(
        "Measurement [1].",
        batch(call("read_source", ref=1)),
        batch(call("read_source", ref=1, at="detail")),
        ANSWER,
    ))
    result = run(fake, tools, pool=[item])
    [read] = result.evidence
    earlier, later = observations(fake.requests[-2])
    assert earlier["ref"] == later["ref"] == 1
    assert earlier["text"] == first.text and later["text"] == second.text
    expected = ["start", "h2"] if overflow else ["h1", "start", "h2"]
    assert [span["blockId"] for span in read.citation.support_spans] == expected
    assert read.context == (second.text if overflow else first.text + "\n\nA new detail.")
    assert len(read.context) <= CONTEXT_CHARS and read.context.count(item.text) == 1

    def saved(citation):
        return SessionMessage(role="assistant", citations_json=json.dumps([citation.model_dump()]))

    [reopened] = conversation_pool(
        [saved(item.citation), saved(read.citation), saved(item.citation)]
    )
    assert reopened.key == read.key and reopened.context == read.context
    assert reopened.citation.support_spans == read.citation.support_spans


def test_four_reads_are_in_the_generation_prefix_and_the_private_audit():
    cards = [passage(f"Source {n}", f"Card {n}", n) for n in range(1, 5)]
    reads = [call("read_source", ref=card.ref) for card in cards]
    fake = FakeProvider(agent_replies(
        "They agree [1][2][3][4].", batch(*reads[:3]), batch(reads[3]), ANSWER,
    ))
    tools = Toolbox(reader=lambda item: f"Full passage {item.ref}.")
    result = run(fake, tools, pool=cards, budget=Budget(reads=4))
    generation, audit = fake.requests[-2:]
    assert audit["messages"][:-2] == generation["messages"]
    assert result.checked and len(result.evidence) == 4
    for item, observed in zip(result.evidence, observations(generation), strict=True):
        assert observed["ref"] == item.ref
        assert observed["text"] == item.context == f"Full passage {item.ref}."
        assert observed["quote"] == item.text


def test_explicit_headings_without_stored_paths_still_separate_sections(reading):
    service, item = reading
    with service.sessions() as db:
        for block in db.scalars(select(ContentBlock).where(ContentBlock.revision_id == "pinned")):
            block.heading_path_json = "[]"
        outline = source_outline(db, item)
        assert "Approach · 2 blocks" in outline and "Discussion · 2 blocks" in outline
        assert "Results · 4 blocks" in outline
        read = read_targeted(db, item, "Results")
        assert "The measured value rose." in read.text
        assert "first estimate" not in read.text and "uncertainty" not in read.text


def test_targeting_respects_the_revision_anchor_and_allowed_blocks(reading):
    service, item = reading
    with service.sessions() as db:
        for focus in ("Table 2", "mEasUred value", "Figure 1"):
            read = read_targeted(db, item, focus)
            assert "The measured value rose." in read.text and "first estimate" not in read.text
            assert all(span["revisionId"] == "pinned" for span in read.spans)
        assert "first estimate" in read_targeted(db, item, "  ").text
        allowed = ["start", "data"]
        contents = source_outline(db, item, block_ids=allowed)
        assert "Results" in contents and "Table 2" not in contents
        limited = read_targeted(db, item, "Results", block_ids=allowed)
        assert limited.text == "The measured value rose."
        for focus in ("Table 2", "Replacement", "Excluded text"):
            with pytest.raises(ToolFailure):
                read_targeted(db, item, focus, block_ids=allowed)
        for restrictions in ({"source_ids": []}, {"block_ids": ["data"]}, {"block_ids": []}):
            with pytest.raises(ToolFailure):
                source_outline(db, item, **restrictions)
            with pytest.raises(ToolFailure):
                read_targeted(db, item, "Results", **restrictions)
        db.add_all(
            ContentBlock(
                id=f"h{i}",
                revision_id="pinned",
                ordinal=i,
                kind="heading",
                content=f"Section {i}",
                heading_path_json=json.dumps([f"Section {i}"]),
                locator=f"Page {i}",
            )
            for i in range(10, 150)
        )
        outline = source_outline(db, item)
        assert len(outline) <= OUTLINE_CHARS and outline.endswith("…")


def test_readers_revalidate_live_sources_and_block_permissions(reading):
    service, item = reading
    blocks = ["start", "data"]
    scope = _LibraryScope(
        ["s"], [], ["start", "data", "plot"], {}, live=lambda db: (["s"], blocks),
    )
    inspect = service._ask_inspector(scope)
    read = service._ask_targeted_reader(scope)
    assert "Results" in inspect(item) and "Figure" not in inspect(item)
    blocks.remove("data")
    assert "Results" not in inspect(item)
    with pytest.raises(ToolFailure):
        read(item, "Results")
    with service.sessions.begin() as db:
        db.get(Source, "s").trashed_at = utc_now()
    for operation in (
        inspect,
        lambda entry: read(entry, "Approach"),
        service._ask_reader(False, scope),
    ):
        with pytest.raises(ToolFailure):
            operation(item)
    pinned = service._source_reader([], pinned_keys={item.key})(item)
    assert pinned is not None and item.text in pinned.text


def test_open_binds_a_legacy_quote_once_across_index_changes(reading):
    service, item = reading
    item.citation.block_id = item.citation.source_revision_id = None
    scope = _LibraryScope(["s"], [], None, {})
    with service.sessions.begin() as db:
        db.get(SourceIndexHead, "s").revision_id = "pinned"
    assert "Results" in service._ask_inspector(scope)(item)
    assert item.citation.source_revision_id == "pinned" and item.citation.block_id == "start"
    with service.sessions.begin() as db:
        db.get(SourceIndexHead, "s").revision_id = "new"
        db.get(ContentBlock, "replacement").content = item.text
    result = service._ask_targeted_reader(scope)(item, "Results")
    assert "The measured value rose." in result.text
    assert all(span["revisionId"] == "pinned" for span in result.spans)


@pytest.mark.parametrize("duplicate", [False, True])
def test_legacy_quote_requires_a_unique_anchor(reading, duplicate):
    service, item = reading
    item.citation.block_id = item.citation.source_revision_id = None
    with service.sessions() as db:
        if duplicate:
            db.get(SourceIndexHead, "s").revision_id = "pinned"
            db.get(ContentBlock, "last").content = item.text
        with pytest.raises(ToolFailure):
            source_outline(db, item)
        with pytest.raises(ToolFailure):
            read_targeted(db, item, "Results")
        assert item.citation.block_id is None and item.citation.source_revision_id is None


def test_exhibit_numbers_and_stable_outline_labels_select_the_right_blocks(reading):
    service, item = reading
    with service.sessions() as db:
        db.get(ContentBlock, "grid").payload_json = json.dumps({"caption": "Table 10. Earlier"})
        db.get(ContentBlock, "h3").content = "Results"
        for key in ("h3", "last"):
            db.get(ContentBlock, key).heading_path_json = '["Results"]'
        db.add(
            ContentBlock(
                id="late",
                revision_id="pinned",
                ordinal=9,
                kind="table",
                content="Later numbers.",
                heading_path_json='["Results"]',
                locator="Page 4",
                payload_json=json.dumps({"caption": "Table 1. Later"}),
            )
        )
        contents = source_outline(db, item)
        assert "Table 10. Earlier @5" in contents and "Table 1. Later @10" in contents
        assert "Results · 4 blocks · pp. 2–3 @3" in contents
        assert "Results · 3 blocks · p. 4 @7" in contents
        for focus in ("Table   1", "@7", "@10"):
            target = read_targeted(db, item, focus)
            assert "Later numbers." in target.text and "A | 37" not in target.text
        allowed = ["start", "grid"]
        assert "Table 10. Earlier @5" in source_outline(db, item, block_ids=allowed)
        assert read_targeted(db, item, "@5", block_ids=allowed).text == "A | 37"
        for focus in ("@10", "Table 1"):
            with pytest.raises(ToolFailure):
                read_targeted(db, item, focus, block_ids=allowed)


@pytest.mark.parametrize("queries", [("first", "second", "third"), ("first", "FIRST", "second")])
def test_search_admission_precedes_parallel_work_and_merging_follows_request_order(queries):
    barrier = Barrier(2, timeout=5)
    second_done = Event()
    finished = []
    events = []
    current_trace = trace.Trace()

    def admit():
        pass

    def fetch(query):
        assert trace.current() is current_trace
        assert REQUEST_ADMISSION.get() is admit
        assert query in {"first", "second"}
        barrier.wait()
        if query == "first":
            assert second_done.wait(5)
        finished.append(query)
        if query == "second":
            second_done.set()
        return [passage(query, query), passage(f"extra {query}", f"extra {query}")]

    def matches(query):
        return [KeyResultMatch(query, f"Claim {query}", ((passage(query, query),),))]

    tools = Toolbox((replace(lib(fetch), key_results=matches),))
    fake = FakeProvider(agent_replies(
        "First [1]. Second [3].",
        batch(*(call("search_library", query=query) for query in queries)),
        ANSWER,
    ))
    token = REQUEST_ADMISSION.set(admit)
    try:
        with trace.tracing(current_trace):
            result = run(fake, tools, budget=Budget(searches=2), events=events.append)
    finally:
        REQUEST_ADMISSION.reset(token)
    assert finished == ["second", "first"]
    assert [step.query for step in result.steps] == list(queries)
    admitted = [step for step in result.steps if not step.error]
    assert [step.query for step in admitted] == ["first", "second"]
    assert [(entry.ref, entry.title) for entry in result.evidence] == [(1, "first"), (3, "second")]
    assert [(entry.id, entry.refs) for entry in result.key_results_used] == [
        ("first", [1]), ("second", [2]),
    ]
    assert [hit.query for hit in result.searched] == ["first", "second"]
    assert result.budget_usage["used"]["searches"] == 2
    assert result.budget_usage["used"]["toolCalls"] == 3

    # A budget notice may follow the batch. Match observations by their wire call IDs.
    messages = fake.requests[1]["messages"]
    [dispatch] = [row for row in messages if row.get("tool_calls")]
    calls = dispatch["tool_calls"]
    ids = [tool["id"] for tool in calls]
    responses = [row for row in messages if row["role"] == "tool"]
    assert [row["tool_call_id"] for row in responses] == ids
    rows = observations(fake.requests[1])
    assert [row["status"] for row in rows] == [
        "ok" if q in {"first", "second"} else "error" for q in queries
    ]
    assert [row["remaining"]["searches"] for row in rows] == [0, 0, 0]
    assert [(event["state"], event["callId"]) for event in events if event["type"] == "step"] == [
        (state, key) for state in ("running", "done") for key in ids
    ]


def test_also_searched_marks_only_admitted_hits_when_a_later_worker_finishes_first():
    second_done = Event()
    finished = []

    def fetch(query):
        if query == "first":
            assert second_done.wait(5)
        finished.append(query)
        if query == "second":
            second_done.set()
        return [passage(query, f"Passage {query}.")]

    fake = FakeProvider(agent_replies(
        "No citations.",
        batch(call("search_library", query="first"), call("search_library", query="second")),
        ANSWER,
    ))
    chosen = gateway(fake)
    agent = AskAgent(chosen, limits=Limits(evidence=1))
    result = agent.run("Compare.", [], Toolbox((lib(fetch),)), chosen.models[0], "high")
    assert finished == ["second", "first"]
    assert [(s.query, s.found) for s in result.steps] == [("first", 1), ("second", 0)]
    assert [(hit.query, hit.kept) for hit in result.searched] == [
        ("first", True),
        ("second", False),
    ]


def test_failed_parallel_tool_keeps_its_slot_and_other_observations():
    def fetch(query):
        if query == "missing":
            raise ToolFailure("Not available")
        return [passage(query, "A usable result.")]

    fake = FakeProvider(agent_replies(
        "A result [1].",
        batch(call("search_library", query="ok"), call("search_library", query="missing")),
        ANSWER,
    ))
    result = run(fake, Toolbox((lib(fetch),)))
    assert [(step.query, step.error) for step in result.steps] == [
        ("ok", None), ("missing", "Not available"),
    ]
    assert result.evidence[0].title == "ok"
    ok, failed = observations(fake.requests[1])
    assert ok["results"][0]["ref"] == 1
    assert failed["status"] == "error" and failed["error"] == "Not available"
    assert result.budget_usage["used"]["searches"] == 2


def test_invalid_and_unavailable_reads_close_their_calls_without_touching_the_reader():
    opened = []
    fake = FakeProvider(agent_replies(
        "No such passage.",
        batch(call("read_source", ref=True), call("read_source", ref=99)),
        ANSWER,
    ))
    result = run(fake, Toolbox(reader=opened.append), pool=[passage("Valid", "Safe.", 1)])
    assert not opened and not result.evidence
    assert result.budget_usage["used"]["reads"] == 1
    assert result.budget_usage["used"]["toolCalls"] == 2
    invalid, missing = observations(fake.requests[1])
    assert invalid["status"] == missing["status"] == "error"
    assert invalid["code"] == "invalid_call"
    assert all(step.error for step in result.steps)


def test_research_method_and_checklist_travel_on_the_active_turn_and_audit():
    skill = ask_skills()["research"]
    item = passage("Survey", "Two groups were observed.")
    plan = [{"id": "counts", "text": "Compare groups", "state": "open", "refs": [1]}]
    fake = FakeProvider(agent_replies(
        "Two groups were observed [1].",
        batch(call("search_library", query="groups", note="Check the group count")),
        batch(call("plan", items=plan)),
        ANSWER,
    ))
    events = []
    result = run(fake, Toolbox((lib(lambda _: [item]),)), skill=skill, events=events.append)
    initial, found, planned, audit = fake.requests
    settings = json.loads(initial["messages"][-1]["content"].splitlines()[1])
    assert initial["messages"][0]["content"].startswith(CORE_SYSTEM)
    assert settings["skill"]["method"] == skill.unified_method()
    assert settings["skill"]["check"] == list(skill.checklist)
    assert skill.unified_method() not in initial["messages"][0]["content"]
    assert [step.tool for step in result.steps] == ["search_library", "plan"]
    assert result.steps[0].note == "Check the group count"
    assert result.steps[0].label != result.steps[0].note
    assert result.plan_items == plan
    assert [e["items"] for e in events if e["type"] == "plan_update"] == [plan]
    assert result.research["state"] == "done"
    assert initial["tools"] == found["tools"] == planned["tools"] == audit["tools"]
    assert audit["messages"][:-2] == planned["messages"]
    checklist = json.loads(audit["messages"][-1]["content"].splitlines()[-1])["checklist"]
    assert checklist == [
        {"item": n, "text": task} for n, task in enumerate(skill.checklist, 1)
    ]


def test_failed_checklist_keeps_the_streamed_answer_and_session_cache_key():
    chosen = replace(
        model("custom", kind="compatible", dialect="reasoning_effort"), api="chat",
    )
    skill = ask_skills()["compare"]
    draft = "The estimates differed [1]."
    fake = FakeProvider(agent_replies(
        draft,
        batch(call("search_library", query="estimate")),
        ANSWER,
        checked={"checklist": [
            {"item": i, "passed": i != 2, "why": "Missing uncertainty" if i == 2 else ""}
            for i, _ in enumerate(skill.checklist, 1)
        ]},
    ))
    events = []
    result = AskAgent(gateway(fake, chosen)).run(
        "Compare the measurements.", [],
        Toolbox((lib(lambda _: [passage("Report", "Two measurements.")]),)),
        chosen, "high", skill=skill, cache_key="session-key", events=events.append,
    )
    opening, generation, audit = fake.requests
    assert result.content == draft == "".join(e["text"] for e in events if e["type"] == "text")
    assert result.checklist_failures == [
        {"item": skill.checklist[1], "why": "Missing uncertainty"},
    ]
    for request in (opening, generation, audit):
        assert request["prompt_cache_key"] == "session-key"
        assert request["reasoning_effort"] == "high"
    assert audit["messages"][:-2] == generation["messages"]
    assert audit["messages"][-2]["content"] == draft
    assert "draftHash" in audit["messages"][-1]["content"]
    assert all("draftHash" not in row.item.content for row in result.new_transcript_records)


@pytest.mark.parametrize("key", ["pending_approval", "pendingApproval"])
def test_paused_evidence_is_private_and_only_the_resume_restores_its_reserved_ref(key):
    private = ConversationCitationOut(
        id="private", kind="run", run_id="run-1", ref=42, source_id="", source_title="Script",
        quote="Private stdout", locator="Run", status="provisional", confidence=0.0,
    )
    paused = SessionMessage(
        role="assistant", content="Review this action",
        context_json=json.dumps({key: {"id": "card"}, "reasoning": "Private analysis"}),
        citations_json=json.dumps([private.model_dump()]),
    )
    messages = [SessionMessage(role="user", content="Calculate", context_json="{}"), paused]
    assert conversation_history(messages) == [
        Turn("user", "Calculate"), Turn("assistant", STOPPED_MARKER),
    ]
    assert conversation_pool(messages) == []
    public, numbered = _pool_state(messages)
    assert public == [] and numbered == 42
    fake = FakeProvider(agent_replies(
        "New evidence [43].", batch(call("search_library", query="public")), ANSWER,
    ))
    result = run(
        fake, Toolbox((lib(lambda _: [passage("Public", "New evidence.")]),)),
        history=conversation_history(messages), pool=public, numbered=numbered,
    )
    assert result.evidence[0].ref == 43
    sent = str(fake.requests)
    assert private.quote not in sent and paused.content not in sent
    assert "Private analysis" not in sent
    restored, _ = _pool_state(messages, resumed=paused)
    [item] = restored
    assert (item.ref, item.run_id, item.text) == (42, "run-1", private.quote)


def test_display_number_selects_the_last_published_source_before_the_pool_cap():
    messages = [
        SessionMessage(role="user", content="Compare", context_json="{}"),
        SessionMessage(
            role="assistant", content="First [1]. Second [2].",
            citations_json='[{"ref":37},{"ref":1}]', context_json="{}",
        ),
        SessionMessage(role="user", content="Try a tool", context_json="{}"),
        SessionMessage(
            role="assistant", content="Approve this", citations_json='[{"ref":1}]',
            context_json='{"pending_approval":{"id":"card"}}',
        ),
    ]
    question = "Explain [1]."
    mapping = _requested_refs(question, messages)
    assert mapping == {1: 37}
    fake = FakeProvider(agent_replies("Explanation [37].", ANSWER))
    models = gateway(fake)
    source = passage("First", "This was displayed first.", 37)
    result = AskAgent(models, limits=Limits(pool=1)).run(
        question, conversation_history(messages), Toolbox(), models.models[0], "high",
        pool=[passage("Second", "Unrelated.", 1), source], requested_refs=set(mapping.values()),
    )
    [citation] = result.evidence
    assert citation.ref == 37 and citation.key == source.key
    assert result.content == "Explanation [1]."
    summary, current = fake.requests[0]["messages"][1:]
    assert summary["role"] == current["role"] == "user"
    assert "Approve this" not in str(fake.requests)
    assert json.loads(current["content"].splitlines()[1])["requestedRefs"] == [37]
    assert current["content"].endswith(question)
    audit_messages = str(fake.requests[-1]["messages"])
    assert source.text in audit_messages and "Unrelated." not in audit_messages


def test_only_current_turn_links_authorize_tools_with_web_off(tmp_path, monkeypatch):
    monkeypatch.setattr("gunther.ask_turns._require_runner", lambda _: None)
    fake = FakeProvider(agent_replies("See https://example.org/assistant", ANSWER))
    with app_for(tmp_path, fake) as client:
        service = client.app.state.knowledge_service
        service._brief_background = False
        session_id = service.create_knowledge_session("@home", CreateKnowledgeSessionInput()).id
        service.create_session_turn(
            session_id, CreateSessionMessageInput(content="Read https://example.org/prior."),
        )
        for reason in ("stopped", "failed"):
            service.record_interrupted_question(
                session_id, CreateSessionMessageInput(content=f"https://example.org/{reason}"),
                reason,
            )
        tools = ToolContext(work_root=tmp_path / "work")
        service.create_session_turn(
            session_id,
            CreateSessionMessageInput(
                content="Compare these articles\n- https://example.org/current",
                web=False, use_tools=True,
            ),
            tool_context=tools,
        )
    assert not tools.use_web
    assert tools.given_urls == {"https://example.org/current"}


def test_membership_is_rechecked_after_search_before_each_read(tmp_path, monkeypatch):
    fake = FakeProvider(agent_replies(
        "No further reading available.",
        batch(call("search_library", query="CD3D")),
        batch(call("outline", ref=1)),
        batch(call("read_source", ref=1, at="marker")),
        ANSWER,
    ))
    with app_for(tmp_path, fake) as client:
        sid = ready_session(client)
        service = client.app.state.knowledge_service
        service._brief_background = False
        monkeypatch.setattr(service, "preload_scope_evidence", lambda *args, **kw: ([], ""))

        def revoke(request):
            rows = observations(request)
            if len(rows) != 1:
                return
            [hit] = rows[0]["results"]
            assert rows[0]["status"] == "ok" and hit["ref"] == 1
            with service.sessions.begin() as db:
                base_id = db.get(KnowledgeSession, sid).knowledge_base_id
                link = db.scalars(select(KnowledgeBaseSource).where(
                    KnowledgeBaseSource.knowledge_base_id == base_id,
                )).one()
                db.delete(link)

        fake.rule = revoke
        with pytest.raises(AnswerStreamError, match="selected passages changed") as conflict:
            ask_turn(client, sid, {"content": "What marks T cells?"}, headers=SIDECAR)
        assert conflict.value.status == 409
        with service.sessions() as db:
            assert not db.get(KnowledgeSession, sid).messages

    # The final generation sees both refusals before the membership check blocks publication.
    search, outline, read = observations(fake.requests[3])
    assert search["status"] == "ok"
    for row in (outline, read):
        assert row["status"] == "error"
        assert "outside the current source selection" in row["error"]


def test_cache_keys_are_session_scoped_and_library_readers_are_connected(tmp_path, monkeypatch):
    fake = FakeProvider()
    with app_for(tmp_path, fake) as client:
        a, b = ready_session(client), ready_session(client)
        service = client.app.state.knowledge_service
        service._brief_background = False
        monkeypatch.setattr(service, "preload_scope_evidence", lambda *args, **kw: ([], ""))
        target = replace(
            model("custom", kind="compatible", dialect="reasoning_effort"), api="chat",
        )
        service.models = gateway(fake, target)

        def turn(sid):
            offset = len(fake.requests)
            fake.replies[:] = [agent_replies(
                "CD3D marks T cells [1].",
                batch(
                    call("search_library", query="CD3D"), call("search_library", query="marker"),
                ),
                batch(call("outline", ref=1)),
                batch(call("read_source", ref=1, at="marker")),
                ANSWER,
            )]
            reply = ask_turn(client, sid, {"content": "What marks T cells?"}, headers=SIDECAR)
            requests = fake.requests[offset:]
            keys = {req["prompt_cache_key"] for req in requests if req.get("tools")}
            assert len(keys) == 1
            return keys.pop(), reply["assistantMessage"]["context"]["steps"]

        key, steps = turn(a)
        assert key and a not in key
        assert [step["tool"] for step in steps] == [
            "search_library", "search_library", "outline", "read_source",
        ]
        assert all(step["found"] for step in steps)
        assert turn(a)[0] == key
        assert turn(b)[0] != key


def test_stopped_followup_imports_only_published_turns_and_audits_each_table_row():
    exchanges = [
        ("比较两个渠道。", "先看线上申请 [1]。"),
        ("还有哪些渠道？", "线下网点也能获客 [1]。"),
        ("审核呢？", "要区分线上和面谈 [1]。"),
    ]
    messages = []
    for question, answer in exchanges:
        messages.extend([
            SessionMessage(role="user", content=question, context_json="{}"),
            SessionMessage(role="assistant", content=answer, context_json="{}",
                           citations_json='[{"ref":1}]'),
        ])
    interrupted = "做成表格，我的意思是……"
    messages.append(SessionMessage(
        role="user", content=interrupted, context_json='{"interrupted":"stopped"}',
    ))
    latest = "用表格比较两组"
    header = "| 维度 | 甲 | 乙 |"
    rows = ["| 获客 | 线上 [1] | 网点 [1] |", "| 授信 | 线上审核 [2] | 面谈审核 [2] |"]
    table = "\n".join([header, "| --- | --- | --- |", *rows])
    fake = FakeProvider(agent_replies(
        table,
        batch(call("search_library", query="授信"), call("read_source", ref=1)),
        ANSWER,
        checked={"sentences": [{"n": 1, "verdict": "nonfactual", "support": []}]},
    ))
    tools = Toolbox(
        (lib(lambda _: [passage("授信", "甲方线上审核，乙方可面谈审核。")]),),
        reader=lambda _: "甲方在线上获客，乙方也通过网点获客。",
    )
    result = run(
        fake, tools, latest, history=conversation_history(messages),
        pool=[passage("渠道", "两组的获客渠道不同。", 1)], brief="讨论平台获客",
    )
    assert result.content == table and result.checked
    opening, generation, audit = fake.requests
    assert [item["role"] for item in opening["messages"]] == ["system", "user", "user"]
    quoted, current = opening["messages"][1:]
    data = json.loads(quoted["content"].split("\n", 1)[1])
    assert data["publishedTurns"] == [{"question": q, "answer": a} for q, a in exchanges]
    assert data["brief"] == "讨论平台获客"
    assert interrupted not in quoted["content"] and STOPPED_MARKER not in quoted["content"]
    assert current["content"].endswith(latest)
    assert audit["messages"][:-2] == generation["messages"]
    checked = [claim for claim in result.coverage["claims"] if "tableRow" in claim]
    assert [claim["refs"] for claim in checked] == [[1], [2]]
    assert all(claim["verdict"] == "supported" for claim in checked)
    for row, claim in zip(rows, checked, strict=True):
        assert row in claim["text"] and header in claim["tableHeader"]


def test_wire_prefix_only_appends_closed_exchanges_and_excludes_private_audits():
    fake = FakeProvider()
    tools = Toolbox((lib(lambda _: [passage("Trial", "Confirmed.")]),), notes=("Library note",))
    target = replace(
        model("custom", kind="compatible", dialect="reasoning_effort"), api="chat",
    )
    agent = AskAgent(gateway(fake, target))
    records = ()
    previous = []
    for index, question in enumerate(("Find the result.", "Explain it.", "Compare both.")):
        fake.replies[:] = [agent_replies(
            "Confirmed [1].", batch(call("search_library", query="trial")), ANSWER,
        )]
        start = len(fake.requests)
        result = agent.run(
            question, [], tools, target, "high", cache_key="shared-key",
            transcript_records=records, brief=f"Focus {index}",
        )
        opened, generation, audit = fake.requests[start:]
        system, *visible = opened["messages"]
        assert system["role"] == "system" and system["content"].startswith(CORE_SYSTEM)
        assert visible[:-1] == previous
        assert visible[-1]["content"].endswith(question)
        assert "Library note" in visible[-1]["content"]
        assert "draftHash" not in str(visible)
        for request in (opened, generation, audit):
            assert request["tools"] == fake.requests[0]["tools"]
            assert request["messages"][0] == fake.requests[0]["messages"][0]
            assert request["prompt_cache_key"] == "shared-key"
        assert generation["messages"][:-2] == opened["messages"]
        assert audit["messages"][:-2] == generation["messages"]
        previous = audit["messages"][1:-1]
        records += result.new_transcript_records
        assert records[-1].item.content == result.content
        assert result.checked


def test_draft_moves_before_the_first_step_and_checking_follows_final_text():
    first = batch(call("search_library", query="total", note="Read the counts"))
    first["content"] = "I will check the count."
    final = "The total rose [1]."
    fake = FakeProvider(first, agent_replies(final, ANSWER))
    events = []
    result = run(
        fake, Toolbox((lib(lambda _: [passage("Report", "The total rose.")]),)),
        events=events.append,
    )
    [redirect] = [event for event in events if event["type"] == "draft_to_step"]
    draft = [e for e in events if e["type"] == "text" and e["draftId"] == redirect["draftId"]]
    answer = [e for e in events if e["type"] == "text" and e["draftId"] != redirect["draftId"]]
    assert "".join(e["text"] for e in draft) == redirect["text"] == first["content"]
    assert "".join(e["text"] for e in answer) == result.content == final
    start, done = [e for e in events if e["type"] == "step"]
    assert start["callId"] == done["callId"] == redirect["stepId"] == result.steps[0].call_id
    checking = [e for e in events if e["type"] == "checking"]
    assert [event["state"] for event in checking] == ["running", "done"]
    ordered = [draft[-1], redirect, start, done, answer[0], answer[-1], *checking]
    assert [events.index(event) for event in ordered] == sorted(events.index(e) for e in ordered)
