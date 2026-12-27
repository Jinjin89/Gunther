"""Ask's planning, inspection, concurrency and writer continuation contracts."""

import json
from dataclasses import replace
from threading import Barrier, Event

import pytest
from fake_models import (
    FakeProvider,
    agent_replies,
    gateway,
    is_grading_notes,
    is_looking_up,
    is_planning,
    is_revising,
    is_sentence_checking,
    model,
)
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from test_agent import (
    CHECKED_ANSWER,
    COMPARE,
    RESEARCH,
    acts,
    app_for,
    ask,
    lib,
    method_check,
    passage,
    ready_session,
    run,
    search,
    web,
    writer_prompts,
)

from gunther import trace
from gunther.agent import (
    CORE_SYSTEM,
    PLAN_STAGE,
    WRITE_STAGE,
    AskAgent,
    Limits,
    _plan_prompt,
    _write_prompt,
)
from gunther.ask_research import Budget, Graded, Selected
from gunther.ask_turns import _pool_state, _requested_refs, conversation_history, conversation_pool
from gunther.claim_checks import check_evidence_hash
from gunther.context import STOPPED_MARKER
from gunther.database import Base
from gunther.evidence import CONTEXT_CHARS, KeyResultMatch, Step, Toolbox, ToolFailure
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
from gunther.tools.registry import ToolContext

ANSWER = {"action": "answer"}


def test_a_read_informs_the_next_decision_and_keeps_the_citation_short():
    card = passage("Report", "A short card.", ref=1)
    expanded = "A new lead. " + "Background. " * 30 + "The endpoint was independently checked."
    fake = FakeProvider(agent_replies("It was checked [1].", search("read_source", "1"), ANSWER))
    result = run(fake, Toolbox(reader=lambda _: expanded), pool=[card])
    first, second = [r["messages"][-1]["content"] for r in fake.requests if is_planning(r)]
    assert "A short card." in first and "A new lead." not in first
    assert "(read) A new lead." in second and "independently checked" in second
    assert "A new lead." in second.partition("Already tried:")[2]
    assert result.evidence[0].text == card.text
    assert result.evidence[0].context == expanded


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


@pytest.mark.parametrize("query", ["1: Results", "1 Results"])
def test_open_then_read_a_named_section_of_the_pinned_source(reading, query):
    service, item = reading
    scope = _LibraryScope(["s"], [], None, {})
    tools = Toolbox(
        reader=service._ask_reader(False, scope),
        inspector=service._ask_inspector(scope),
        targeted_reader=service._ask_targeted_reader(scope),
    )
    fake = FakeProvider(
        agent_replies(
            "An estimate [1]. The value rose [2].",
            search("open_source", "1"),
            search("read_source", "[1]"),
            search("read_source", query),
            ANSWER,
        )
    )
    result = run(fake, tools, pool=[item])
    plans = [r["messages"][-1]["content"] for r in fake.requests if is_planning(r)]
    assert "open_source" in plans[0] and "1: Results" in plans[0]
    contents = plans[1].partition("Already tried:")[2]
    assert "Results · 4 blocks · pp. 2–3" in contents
    assert "Table 2. Counts" in contents and "Figure 1. Change" in contents
    assert "Replacement" not in contents and "Bibliography" not in contents
    assert "The measured value rose." not in contents
    assert "The measured value rose." in plans[-1]
    assert result.steps[0].label == "Opened contents of “Report”"
    assert result.steps[-1].label == "Read “Report” · Results"
    assert result.budget_usage["used"]["reads"] == 3
    assert "[2] Results The measured value rose." in plans[-1].partition("Already tried:")[2]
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
    assert read.context in writer_prompts(fake)[0]
    checker = next(r for r in fake.requests if is_sentence_checking(r))
    assert read.context in checker["messages"][-1]["content"]
    assert result.coverage["claims"][1]["evidenceHash"] == check_evidence_hash([2], {2: read})
    with service.sessions() as db:
        pieces = _pieces(db, read.citation)
        assert ("data", "The measured value rose.") in [(b.id, text) for b, text in pieces]
        assert not any(block.id == "start" for block, _ in pieces)


def test_reading_a_table_already_in_context_keeps_the_other_section(reading):
    service, item = reading
    scope = _LibraryScope(["s"], [], None, {})
    tools = Toolbox(targeted_reader=service._ask_targeted_reader(scope))
    fake = FakeProvider(
        agent_replies(
            "An estimate [1]. The value rose [2].",
            search("read_source", "1: Approach"),
            search("read_source", "1: Results"),
            search("read_source", "1: Table 2"),
            ANSWER,
        )
    )
    result = run(fake, tools, pool=[item])
    assert result.steps[-1].label == "Read “Report” · Table 2"
    original, read = result.evidence
    assert "The first estimate." in original.context
    assert "The first estimate." not in read.context
    assert read.context.count("The measured value rose.") == 1
    spans = read.citation.support_spans
    assert len(spans) == len({span["blockId"] for span in spans}) == 4
    assert "[3] (library" not in writer_prompts(fake)[0]


def test_lookup_uses_the_new_ref_and_hashes_the_targeted_passage(reading):
    service, item = reading
    tools = Toolbox(
        targeted_reader=service._ask_targeted_reader(_LibraryScope(["s"], [], None, {}))
    )
    fake = FakeProvider(
        agent_replies(
            "The measured value rose [?].",
            search("read_source", "1: Results"),
            ANSWER,
            checked={"sentences": [{"n": 1, "verdict": "unsourced"}]},
            lookups={"claims": [{"claim": 1, "supports": [1]}]},
        )
    )
    result = run(fake, tools, pool=[item])
    [target] = result.evidence
    assert target.ref == 2 and target.citation.block_id == "h2"
    assert item.citation.block_id == "start" and not item.citation.support_spans
    [lookup] = [r["messages"][-1]["content"] for r in fake.requests if is_looking_up(r)]
    assert target.context in lookup and item.text not in lookup
    [claim] = result.coverage["claims"]
    assert claim["refs"] == [2] and claim["verdict"] == "supported"
    assert claim["evidenceHash"] == check_evidence_hash([2], {2: target})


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
    fake = FakeProvider(
        agent_replies(
            "Measurement [1].",
            search("read_source", "1"),
            search("read_source", "1: detail"),
            ANSWER,
        )
    )
    [read] = run(fake, tools, pool=[item]).evidence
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


def test_writer_and_checker_see_all_four_expansions():
    cards = [passage(f"Source {n}", f"Card {n}", n) for n in range(1, 5)]
    plans = [search("read_source", str(card.ref)) for card in cards]
    fake = FakeProvider(
        agent_replies("They agree [1][2][3][4].", acts(*plans[:3]), plans[3], ANSWER)
    )
    tools = Toolbox(reader=lambda item: f"Full passage {item.ref}.")
    result = run(fake, tools, pool=cards, budget=Budget(reads=4))
    writer = writer_prompts(fake)[0]
    checker = next(r["messages"][-1]["content"] for r in fake.requests if is_sentence_checking(r))
    assert len(result.evidence) == 4
    for item in result.evidence:
        assert item.context in writer and item.context in checker
        assert item.text not in writer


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
        assert (
            read_targeted(db, item, "Results", block_ids=allowed).text == "The measured value rose."
        )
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
    scope = _LibraryScope(["s"], [], ["start", "data", "plot"], {}, live=lambda db: (["s"], blocks))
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
    fake = FakeProvider(
        agent_replies(
            "First [1]. Second [3].",
            acts(*(search("search_library", q) for q in queries)),
            ANSWER,
        )
    )
    token = REQUEST_ADMISSION.set(admit)
    try:
        with trace.tracing(current_trace):
            result = run(fake, tools, budget=Budget(searches=2), events=events.append)
    finally:
        REQUEST_ADMISSION.reset(token)
    assert finished == ["second", "first"]
    assert [step.query for step in result.steps] == ["first", "second"]
    assert [(e["tool"], e["query"]) for e in events if e.get("state") == "done"] == [
        ("search_library", "first"), ("search_library", "second"), ("check", ""),
    ]
    assert [(item.ref, item.title) for item in result.evidence] == [(1, "first"), (3, "second")]
    assert [entry.id for entry in result.key_results_used] == ["first", "second"]
    assert [hit.query for hit in result.searched] == ["first", "second"]
    assert result.budget_usage["used"]["searches"] == 2
    assert sum(is_grading_notes(r) for r in fake.requests) == 1


@pytest.mark.parametrize("stop_after", [1, 2])
def test_stop_between_admission_and_dispatch_never_starts_or_charges_a_search(stop_after):
    signal = Event()
    events, launched = [], []

    def emit(event):
        if event.get("tool") == "search_web":
            events.append(event)
            if len(events) == stop_after:
                signal.set()

    frame = {"sub_questions": [{"text": q, "query": q} for q in ("first", "second")]}
    fake = FakeProvider(agent_replies("No results yet.", framed=frame))
    tools = Toolbox((web(lambda query: launched.append(query) or []),))
    result = run(fake, tools, skill=RESEARCH, events=emit, stopping=signal.is_set)
    assert launched == []
    running = [e["label"] for e in events if e["state"] == "running"]
    settled = [e["label"] for e in events if e["state"] == "done"]
    assert len(running) == stop_after and settled == running
    assert all(e.get("error") for e in events if e["state"] == "done")
    assert result.research["state"] == "stopped_early"
    assert result.budget_usage["used"]["searches"] == result.research["used"]["searches"] == 0
    assert not any(s.tool == "search_web" for s in result.steps)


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

    fake = FakeProvider(
        agent_replies(
            "No citations.",
            acts(search("search_library", "first"), search("search_library", "second")),
            ANSWER,
        )
    )
    chosen = gateway(fake)
    agent = AskAgent(chosen, limits=Limits(evidence=1))
    result = agent.run("Compare.", [], Toolbox((lib(fetch),)), chosen.models[0], "high")
    assert finished == ["second", "first"]
    assert [(s.query, s.found) for s in result.steps] == [("first", 1), ("second", 0)]
    assert [(hit.query, hit.kept) for hit in result.searched] == [
        ("first", True),
        ("second", False),
    ]


def test_failed_parallel_tool_keeps_its_slot_and_other_results():
    def fetch(query):
        if query == "missing":
            raise ToolFailure("Not available")
        return [passage(query, "A usable result.")]

    fake = FakeProvider(
        agent_replies(
            "A result [1].",
            acts(search("search_library", "ok"), search("search_library", "missing")),
            ANSWER,
        )
    )
    result = run(fake, Toolbox((lib(fetch),)))
    assert [(s.query, s.error) for s in result.steps] == [
        ("ok", None),
        ("missing", "Not available"),
    ]
    assert result.evidence[0].title == "ok"


@pytest.mark.parametrize(
    ("sufficient", "keep", "plans"),
    [
        (True, [1], 1),
        (False, [1], 2),
        (None, [1], 2),
        (True, [], 2),
        (True, [9], 2),
        (True, [True], 2),
        (True, [1, 99], 2),
        ("true", [1], 2),
    ],
)
def test_only_sufficient_kept_evidence_skips_replanning(sufficient, keep, plans):
    grade = {"keep": keep}
    if sufficient is not None:
        grade["sufficient"] = sufficient
    fake = FakeProvider(
        agent_replies(
            "An answer [1].",
            search("search_library", "topic"),
            ANSWER,
            kept=lambda _: json.dumps(grade),
        )
    )
    result = run(fake, Toolbox((lib(lambda _: [passage("Finding", "A result.")]),)))
    assert sum(is_planning(r) for r in fake.requests) == plans
    assert result.content.startswith("An answer")


@pytest.mark.parametrize(("schema", "row"), [(Selected, True), (Graded, {"n": True})])
def test_grading_requires_integer_ids_and_boolean_sufficiency(schema, row):
    with pytest.raises(ValidationError):
        schema.model_validate({"keep": [row], "sufficient": True})
    with pytest.raises(ValidationError):
        schema.model_validate({"keep": [], "sufficient": 1})


def test_sufficiency_does_not_suppress_a_requested_read_or_thin_research():
    def grade(_):
        return json.dumps(
            {"keep": [{"n": 1, "serves": "q1", "says": "A lead."}], "sufficient": True}
        )

    tools = Toolbox((lib(lambda _: [passage("Result", "A lead.")]),), reader=lambda _: "New detail")
    fake = FakeProvider(
        agent_replies(
            "Result [1].",
            acts(search("search_library", "topic"), search("read_source", "1")),
            ANSWER,
            kept=lambda _: json.dumps({"keep": [1], "sufficient": True}),
        )
    )
    run(fake, tools)
    assert sum(is_planning(r) for r in fake.requests) == 2
    assert "New detail" in writer_prompts(fake)[0]

    frame = {"sub_questions": [{"text": "Which result?", "query": "result"}]}
    fake = FakeProvider(agent_replies("Result [1].", ANSWER, framed=frame, kept=grade))
    result = run(fake, tools, skill=RESEARCH)
    assert result.work.status("q1") == "thin"
    assert sum(is_planning(r) for r in fake.requests) == 1


def test_revision_continues_the_same_writer_at_the_requested_effort_and_cache_key():
    revised = f"{CHECKED_ANSWER} Their methods differed [1]."
    fake = FakeProvider(
        agent_replies(
            CHECKED_ANSWER,
            search("search_library", "claim"),
            ANSWER,
            checked=method_check(
                (True, False, True), [{"n": n, "verdict": "supported"} for n in range(1, 4)]
            ),
            revised=revised,
        )
    )
    target = model("custom", kind="compatible", dialect="reasoning_effort")
    agent = AskAgent(gateway(fake, target))
    result = agent.run(
        "Compare the measurements.",
        [Turn("user", "Use the first report.")],
        Toolbox((lib(lambda _: [passage("Report", "Two measurements.")]),)),
        target,
        "high",
        skill=COMPARE,
        cache_key="session-key",
    )
    assert result.content == revised
    assert all(r["prompt_cache_key"] == "session-key" for r in fake.requests)
    [writer] = [
        r
        for r in fake.requests
        if not (is_planning(r) or is_grading_notes(r) or is_sentence_checking(r) or is_revising(r))
    ]
    [revision] = [r for r in fake.requests if is_revising(r)]
    assert revision["reasoning_effort"] == writer["reasoning_effort"] == "high"
    assert revision["messages"][:-2] == writer["messages"]
    assert revision["messages"][-2] == {"role": "assistant", "content": CHECKED_ANSWER}
    assert revision["messages"][-1]["role"] == "user"
    assert "item 2 is missing" in revision["messages"][-1]["content"]


@pytest.mark.parametrize("truncated", [False, True])
def test_revision_replays_its_models_reasoning_and_only_saves_a_complete_rewrite(
    tmp_path, truncated
):
    draft = "The marker is CD3D [1]."
    revision = "CD3D marks T cells [1]."
    fake = FakeProvider(
        agent_replies(
            {"content": draft, "reasoning": "draft reasoning"},
            search("search_library", "CD3D"),
            ANSWER,
            checked=method_check((True, False, True), [{"n": 1, "verdict": "supported"}]),
            revised={
                "content": revision,
                "reasoning": "revision reasoning",
                "finish": "length" if truncated else "stop",
            },
        )
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        target = model("custom", kind="compatible", dialect="always_thinks")
        client.app.state.knowledge_service.models = gateway(fake, target)
        answer = ask(client, session_id, skill="compare")["assistantMessage"]
        with client.app.state.knowledge_service.sessions() as db:
            message = db.get(SessionMessage, answer["id"])
            context = json.loads(message.context_json)
            assert message.content == (draft if truncated else revision)
    [request] = [r for r in fake.requests if is_revising(r)]
    assert request["messages"][-2] == {
        "role": "assistant",
        "content": draft,
        "reasoning_content": "draft reasoning",
    }
    feedback = request["messages"][-1]["content"]
    assert feedback.startswith("This answer did not pass") and "You are" not in feedback
    assert context["reasoning"] == ("draft reasoning" if truncated else "revision reasoning")
    assert sum(is_sentence_checking(r) for r in fake.requests) == (1 if truncated else 2)
    if truncated:
        assert any("cut short" in note for note in context["notes"])
        assert context["steps"][-1]["error"]


def test_ask_turns_recheck_library_membership_after_search_before_reading(tmp_path):
    fake = FakeProvider(
        agent_replies(
            "No further reading available.",
            search("search_library", "CD3D"),
            search("open_source", "1"),
            search("read_source", "1: marker"),
            ANSWER,
        )
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        service = client.app.state.knowledge_service

        def unfile_after_search(request):
            if is_grading_notes(request):
                with service.sessions.begin() as db:
                    base_id = db.get(KnowledgeSession, session_id).knowledge_base_id
                    link = db.scalars(
                        select(KnowledgeBaseSource).where(
                            KnowledgeBaseSource.knowledge_base_id == base_id,
                        )
                    ).one()
                    db.delete(link)

        fake.rule = unfile_after_search
        answer = ask(client, session_id, content="What marks T cells?")["assistantMessage"]
    searched, opened, targeted = answer["context"]["steps"]
    assert searched["found"] == 1
    for step in (opened, targeted):
        assert step["found"] == 0 and "outside the current source selection" in step["error"]


def test_ask_turns_scope_cache_keys_to_sessions_and_wire_the_library_readers(tmp_path):
    fake = FakeProvider(
        agent_replies(
            "CD3D marks T cells [1].",
            acts(search("search_library", "CD3D"), search("search_library", "marker")),
            search("open_source", "1"),
            search("read_source", "1: marker"),
            ANSWER,
        )
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        other_id = ready_session(client)
        target = model("custom", kind="compatible", dialect="reasoning_effort")
        client.app.state.knowledge_service.models = gateway(fake, target)

        def turn(key):
            start = len(fake.requests)
            answer = ask(client, key, content="What marks T cells?")["assistantMessage"]
            requests = fake.requests[start:]
            keys = {req["prompt_cache_key"] for req in requests if is_planning(req)}
            assert len(keys) == 1
            return keys.pop(), answer["context"]["steps"]

        cache_key, steps = turn(session_id)
        assert cache_key and session_id not in cache_key
        assert [step["tool"] for step in steps] == [
            "search_library",
            "search_library",
            "open_source",
            "read_source",
        ]
        assert all(step["found"] for step in steps)
        assert turn(session_id)[0] == cache_key
        assert turn(other_id)[0] != cache_key


def test_stable_prompts_put_evidence_before_changing_requests():
    pool = [passage("Later", "Two.", 12), passage("Earlier", "One.", 2)]
    tools = Toolbox((lib(lambda _: []),), notes=("Library description",))
    plan = _plan_prompt(
        "First question", tools, ["first try"], pool, left="Budget left: 1", brief="Keep it short"
    )
    again = _plan_prompt(
        "Another question",
        tools,
        ["next try"],
        pool[::-1],
        left="Budget left: 0",
        brief="Keep it short",
    )
    assert plan.index("[2]") < plan.index("[12]") < plan.index("Keep it short")
    assert plan.index("Library description") < plan.index(PLAN_STAGE)
    assert plan.index(PLAN_STAGE) < plan.index("Actions offered:")
    assert plan.index("Already tried:") < plan.index("Budget left:") < plan.index("First question")
    assert plan.partition("Already tried:")[0] == again.partition("Already tried:")[0]
    steps = [Step("search_library", "Search notes")]
    prompt = _write_prompt("First question", tools, pool, steps, orientation=["Checked finding"])
    other = _write_prompt(
        "Another question", tools, pool[::-1], [], orientation=["Checked finding"]
    )
    assert prompt.index("[2]") < prompt.index("[12]") < prompt.index("Checked finding")
    assert prompt.index("Checked finding") < prompt.index(WRITE_STAGE)
    assert prompt.index(WRITE_STAGE) < prompt.index("Search notes")
    assert prompt.endswith("Latest message:\nFirst question")
    assert prompt.partition("What I did:")[0] == other.partition("Latest message:")[0]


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
    fake = FakeProvider(agent_replies("New evidence [43]."))
    result = run(
        fake, Toolbox((lib(lambda _: [passage("Public", "New evidence.")]),)),
        history=conversation_history(messages), pool=public, numbered=numbered,
    )
    assert result.evidence[0].ref == 43
    assert "Private" not in str(fake.requests) and paused.content not in str(fake.requests)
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
    assert result.evidence == [source]
    [prompt] = writer_prompts(fake)
    assert source.text in prompt and "Unrelated." not in prompt
    assert prompt.endswith(question)


def test_tools_collect_feeds_and_stopped_turn_links_with_web_off(tmp_path, monkeypatch):
    monkeypatch.setattr("gunther.ask_turns._require_runner", lambda _: None)
    fake = FakeProvider(agent_replies("See https://example.org/assistant", ANSWER))
    with app_for(tmp_path, fake) as client:
        service = client.app.state.knowledge_service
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
    assert tools.given_urls == {
        "https://example.org/current", "https://example.org/prior", "https://example.org/stopped",
    }


def test_stopped_comparison_keeps_the_whole_discussion_and_checks_each_table_row():
    discussion = [
        ("数字银行和传统银行怎么比较？", "先比较渠道和风控 [1]。"),
        ("获客渠道呢？", "数字银行主要在线上获客 [1]。"),
        ("传统银行呢？", "线下网点也能获客 [1]。"),
        ("再说说成本", "成本结构取决于网点和系统 [1]。"),
        ("风控有什么区别？", "要区分数据和审核流程 [1]。"),
        ("还有哪些客户？", "小微企业也需要授信 [1]。"),
        ("为什么平台也参与？", "平台连接交易场景 [1]。"),
        ("展开第三点", "第三点讲平台获客 [1]。"),
    ]
    messages = []
    for question, answer in discussion:
        messages.extend([
            SessionMessage(role="user", content=question, context_json="{}"),
            SessionMessage(
                role="assistant", content=answer, context_json="{}", citations_json='[{"ref":1}]',
            ),
        ])
    stopped = "把之前的点放到表格里，我的意思是……"
    messages.append(SessionMessage(
        role="user", content=stopped, context_json='{"interrupted":"stopped"}',
    ))
    latest = "用表格比较数字银行和传统银行的区别"
    focus = "比较两类银行的获客渠道与授信审核"
    header = "| 维度 | 数字银行 | 传统银行 |"
    rows = ["| 获客 | 线上 [1] | 网点 [1] |", "| 授信 | 线上审核 [2] | 面谈审核 [2] |"]
    table = "\n".join([header, "| --- | --- | --- |", *rows])
    plan = acts(search("search_library", "银行授信"), search("read_source", "1"))
    fake = FakeProvider(agent_replies(
        table, {**plan, "focus": focus, "quote": discussion[-1][1]}, ANSWER,
        checked={"sentences": [
            {"n": 1, "verdict": "nonfactual"},
            {"n": 2, "verdict": "supported"},
            {"n": 3, "verdict": "supported"},
        ]},
    ))
    tools = Toolbox(
        (lib(lambda _: [passage("授信", "数字银行线上审核，传统银行可面谈审核。")]),),
        reader=lambda _: "数字银行在线上获客，传统银行也通过网点获客。",
    )
    result = run(
        fake, tools, latest, history=conversation_history(messages),
        pool=[passage("渠道", "两类银行的获客渠道不同。", 1)], brief="讨论平台获客",
    )
    assert result.content == table and result.checked and not result.rework
    assert [s.tool for s in result.steps] == ["search_library", "read_source"]
    plans = [r for r in fake.requests if is_planning(r)]
    [write] = [r for r in fake.requests if WRITE_STAGE in r["messages"][-1]["content"]]
    assert len(plans) == 2
    expected = [{"role": m.role, "content": m.content} for m in messages]
    expected.append({"role": "assistant", "content": STOPPED_MARKER})
    for request in [*plans, write]:
        assert request["messages"][0] == {"role": "system", "content": CORE_SYSTEM}
        assert request["messages"][1:-1] == expected
        assert f"Latest message:\n{latest}" in request["messages"][-1]["content"]
    assert "Not settled by the sources:" not in str(fake.requests)
    [grade] = [r for r in fake.requests if is_grading_notes(r)]
    assert focus in grade["messages"][-1]["content"]
    [check] = [r for r in fake.requests if is_sentence_checking(r)]
    for row in rows:
        assert f"{row} (Table header {header})" in check["messages"][-1]["content"]
    checked_rows = [r for r in result.coverage["claims"] if "tableRow" in r]
    assert [r["refs"] for r in checked_rows] == [[1], [2]]
    assert all(r["verdict"] == "supported" for r in checked_rows)


def test_plan_and_write_wire_prefix_only_appends_completed_exchanges():
    fake = FakeProvider(agent_replies(
        "Confirmed [1].", search("search_library", "trial"), ANSWER,
        checked={"sentences": [{"n": 1, "verdict": "supported"}]},
    ))
    target = model("custom", kind="compatible", dialect="reasoning_effort")
    agent = AskAgent(gateway(fake, target))
    toolbox = Toolbox((lib(lambda _: [passage("Trial", "Confirmed.")]),))
    history = []
    pool = []
    expected = [{"role": "system", "content": CORE_SYSTEM}]
    for number, question in enumerate(("Find the result.", "Explain it.", "Compare both.")):
        offset = len(fake.requests)
        result = agent.run(
            question, history, toolbox, target, "high", pool=pool,
            brief=f"Focus {number}", cache_key="stable-session",
        )
        calls = [r for r in fake.requests[offset:] if r["messages"][0]["content"] == CORE_SYSTEM]
        assert len(calls) == (3 if number == 0 else 2)
        assert all(is_planning(r) for r in calls[:-1])
        assert WRITE_STAGE in calls[-1]["messages"][-1]["content"]
        for request in calls:
            assert request["prompt_cache_key"] == "stable-session"
            assert json.dumps(request["messages"][:-1]).encode() == json.dumps(expected).encode()
        expected.extend([
            {"role": "user", "content": question},
            {"role": "assistant", "content": result.content},
        ])
        history.extend([Turn("user", question), Turn("assistant", result.content, target.ref)])
        pool = result.evidence
