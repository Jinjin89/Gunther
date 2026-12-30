"""Offline Ask v4 replay, scope boundaries and private typed verification."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fake_models import FakeProvider, agent_replies, gateway, model
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from gunther.agent import (
    AskAgent,
    Limits,
    _compact_history,
    _Ledger,
    _renumber,
    _snapshot,
    _unverified,
)
from gunther.ask_transcript import (
    AskTranscriptStore,
    StoredTranscriptRecord,
    TranscriptDeps,
    build_compaction_item,
    closed_prefix,
    compaction_payload,
    compute_provenance,
    evaluate_eligibility,
    seed_from_legacy_history,
    wire_observations,
)
from gunther.claim_checks import (
    REPORT_CHECKS_TOOL,
    ClaimChecks,
    _lookup_tokens,
    _rank_held_candidates,
    check_claims,
    validate_typed_support,
)
from gunther.context import ContextLimits, Cost
from gunther.database import Base
from gunther.evidence import Evidence, Tool, Toolbox
from gunther.key_result_origins import _answer_claims, _claims
from gunther.llm import (
    Image,
    ModelError,
    StepCall,
    StepRequest,
    StepResult,
    ToolSpecWire,
    Turn,
    WireItem,
)
from gunther.models import (
    AskTranscriptEntry,
    ContentBlock,
    KnowledgeBaseRecord,
    KnowledgeBaseSource,
    KnowledgeSession,
    Source,
    SourceIndexHead,
    SourceRevision,
)
from gunther.schemas import ConversationCitationOut
from gunther.tools import python_tool
from gunther.tools.deliverables import artifact_preview
from gunther.tools.registry import ToolContext, ToolResult

PROFILE = hashlib.sha256(b"frozen").hexdigest()
WIRE = {"wire_api": "chat", "profile_digest": PROFILE}
PUBLIC = TranscriptDeps()
PRIVATE = TranscriptDeps(
    source_ids=frozenset({"paper"}), revisions={"paper": "rev1"},
    block_ids=frozenset({"body"}), refs=frozenset({5}), private_seen=True,
)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(
        engine, tables=[KnowledgeSession.__table__, AskTranscriptEntry.__table__],
    )
    try:
        with Session(engine) as session:
            session.add_all([
                KnowledgeSession(id=key, knowledge_base_id="kb") for key in ("main", "branch")
            ])
            session.flush()
            yield session
    finally:
        engine.dispose()


def _call(name, arguments, call_id="c1"):
    return StepCall(call_id, name, json.dumps(arguments, ensure_ascii=False), arguments)


def _exchange():
    calls = (_call("outline", {"ref": 5}), _call("read", {"ref": 5}, "c2"))
    return [
        WireItem("user", "Compare the results", images=(Image("image/png", b"\x00\xff"),)),
        WireItem(
            "assistant", calls=calls, reasoning="private reasoning",
            provider_items=({"type": "thinking", "signature": "opaque", "thinking": "α"},),
        ),
        WireItem("tool_result", "Table of contents", call_id="c1", tool_name="outline"),
        WireItem("tool_result", "Pinned excerpt β", call_id="c2", tool_name="read"),
        WireItem("assistant", "Published [5].", reasoning="hidden final reasoning"),
    ]


def _eligibility(records, **options):
    current = {
        "allowed_source_ids": {"paper"}, "pinned_revisions": {"paper": "rev1"},
        "allowed_block_ids": {"body"}, "current_profile_digest": PROFILE,
        "current_wire_api": "chat",
    }
    return evaluate_eligibility(records, **{**current, **options})


def test_private_epoch_preserves_native_blocks_and_forks_only_closed_ancestors(db):
    store = AskTranscriptStore()
    items = _exchange()
    first = store.append_records(
        db, "main", "start", [(item, PUBLIC) for item in items[:3]],
        turn_message_id="answer1", **WIRE,
    )
    assert store.fork_branch(db, "main", "branch", "answer1") is None
    with pytest.raises(ValueError, match="pending"):
        store.append_records(
            db, "main", "too-early",
            [StoredTranscriptRecord(WireItem("user", "Digest"), event_type="compaction")],
            **WIRE,
        )
    store.append_records(
        db, "main", "start", [(items[3], PRIVATE), (items[4], PUBLIC)],
        turn_message_id="answer1", **WIRE,
    )
    store.append_records(
        db, "main", "start", [WireItem("user", "Pending")], turn_message_id="turn2", **WIRE,
    )
    replay = store.load_epoch(db, "main")
    assert [row.seq for row in replay] == list(range(1, 7))
    assert replay[:3] == first and [row.item for row in replay[:5]] == items
    assert replay[1].call_ids == ("c1", "c2")
    assert replay[1].item.calls[0].arguments_raw == items[1].calls[0].arguments_raw
    assert compute_provenance(replay) == (True, True)  # Untagged last item.
    assert store.fork_branch(db, "main", "branch", "turn2") is None
    child = store.fork_branch(db, "main", "branch", "answer1")
    copied = store.load_epoch(db, "branch", epoch_id=child)
    assert child and child != "start" and [row.item for row in copied] == items
    assert compute_provenance(copied) == (True, False)
    assert copied[0].integrity_digest != first[0].integrity_digest
    assert store.load_epoch(db, "branch", epoch_id="start") == []


@pytest.mark.parametrize(
    "column", ["payload_json", "call_ids_json", "deps_json", "turn_message_id"],
)
def test_integrity_failure_discards_the_whole_epoch(db, column):
    store = AskTranscriptStore()
    store.append_records(db, "main", "old", [WireItem("user", "old")], **WIRE)
    store.append_records(db, "main", "new", _exchange(), turn_message_id="turn", **WIRE)
    row = db.scalar(select(AskTranscriptEntry).where(
        AskTranscriptEntry.epoch_id == "new", AskTranscriptEntry.seq == 4,
    ))
    assert "β" in row.payload_json and len(row.integrity_digest) == 64
    tampered = '{"tampered":true}' if column == "deps_json" else "{}"
    assert getattr(row, column) != tampered
    setattr(row, column, tampered)
    db.flush()
    assert store.load_epoch(db, "main") == store.load_epoch(db, "main", epoch_id="new") == []
    assert store.load_epoch(db, "main", epoch_id="old")[0].item.content == "old"


def test_metadata_only_removal_keeps_bytes_but_exposure_cuts_from_earliest_turn(db):
    store = AskTranscriptStore()
    first = [
        (WireItem("user", "Catalog mentions a different source"), PUBLIC),
        (WireItem("assistant", "Acknowledged."), TranscriptDeps(external_seen=True)),
    ]
    store.append_records(db, "main", "e", first, **WIRE)
    store.append_records(db, "main", "e", [
        (item, PRIVATE if item.call_id == "c2" else PUBLIC) for item in _exchange()
    ], **WIRE)
    store.append_records(db, "main", "e", [
        (WireItem("user", "Continue"), PUBLIC),
        (WireItem("assistant", "Prior result [5]."), TranscriptDeps(refs=frozenset({5}))),
    ], **WIRE)
    records = store.load_epoch(db, "main")
    kept = _eligibility(records)
    assert kept.action == "keep" and kept.surviving_records == records
    assert compute_provenance(records) == (True, True)
    for changes in (
        {"allowed_source_ids": set()}, {"pinned_revisions": {"paper": "rev2"}},
        {"allowed_block_ids": set()},
    ):
        cut = _eligibility(records, **changes)
        assert cut.action == "cut" and cut.cut_before_seq == 3
        assert cut.removed_source_ids == {"paper"} and cut.surviving_records == records[:2]
        assert compute_provenance(cut.surviving_records) == (False, True)
    assert _eligibility(records, current_wire_api="responses").action == "rebuild"
    assert _eligibility(records, current_profile_digest="different").surviving_records == []


def _agent_turn(toolbox, *actions, **options):
    fake = FakeProvider(agent_replies("Recorded.", *actions, {"action": "answer"}))
    models = gateway(fake)
    return AskAgent(models, limits=Limits(pool=1)).run(
        "Read.", (), toolbox, models.models[0], "high", **options,
    )


def test_scope_metadata_and_available_tools_follow_this_opening_and_requested_pool_ref():
    catalog = replace(PRIVATE, refs=frozenset(), block_ids=frozenset())
    result = _agent_turn(
        Toolbox(), scope_summary="Report", scope_deps=catalog, requested_refs={37},
        pool=[Evidence("library", "Other", "unrelated", ref=1), _reading(37, "body", "requested")],
    )
    first = result.new_transcript_records[0]
    settings = json.loads(first.item.content.splitlines()[1])
    assert {"run_python", "web_fetch"}.isdisjoint(settings["available"])
    assert "ask_user" in settings["available"]
    assert [entry["ref"] for entry in settings["ledger"]] == [37]
    assert first.deps.revisions == catalog.revisions and first.deps.refs == {37}
    other = _agent_turn(Toolbox(), scope_summary="Report", scope_deps=catalog)
    assert other.new_transcript_records[0].deps.source_ids == {"paper"}
    assert not other.new_transcript_records[0].deps.refs


@pytest.mark.parametrize(("name", "status"), [
    ("run_python", "completed"), ("command.check", "failed"),
])
def test_registry_keeps_failed_and_successful_run_pins_off_the_wire(tmp_path, name, status):
    pins = {
        "source_ids": ["paper"], "revision_ids": {"paper": "rev1"},
        "block_ids": ["body"], "content_hashes": {"paper": "private"},
    }
    receipt = {
        "run_id": "calc", "input_deps": pins, "status": status,
        "stdout_excerpt": "measured", "input_artifacts": [{"input_deps": pins}],
    }
    tool = Tool(
        name, "Calculate", lambda _: [], "workbench", input_schema={"type": "object"},
        run_call=lambda _: ToolResult(
            receipt=receipt, error="stopped" if status == "failed" else None,
        ),
        reach=frozenset({"command"}) if name.startswith("command.") else frozenset(),
    )
    action = {"calls": [{"name": name.replace(".", "_"), "arguments": {"code": "pass"}}]}
    result = _agent_turn(Toolbox((tool,)), action, tool_context=ToolContext(work_root=tmp_path))
    row, = (r for r in result.new_transcript_records if r.item.kind == "tool_result")
    assert row.deps.source_ids == {"paper"} and row.deps.revisions == {"paper": "rev1"}
    assert row.deps.block_ids == {"body"}
    assert row.deps.external_seen == (name == "command.check")
    assert "input_deps" not in row.item.content and "block_ids" not in row.item.content
    assert json.loads(row.item.content)["stdout"] == "measured"
    assert receipt["input_deps"] == pins


def test_compacted_run_replays_its_private_dependencies_without_listing_its_inputs():
    ledger = _Ledger()
    ledger.add(Evidence("run", "Calculation", "total", ref=5, run_id="calc"), saved=True)
    ledger.resolved[5] = replace(PRIVATE, refs=frozenset())
    summary = _compact_history([], "", ledger, lambda _: True)
    assert "paper" not in summary.content and "body" not in summary.content
    rebuilt = _Ledger()
    rebuilt.replay([StoredTranscriptRecord(summary, PRIVATE, event_type="compaction")])
    assert rebuilt.resolved[5] == ledger.resolved[5]


def test_local_python_leaves_the_clean_web_batch_eligible(tmp_path):
    tool = Tool(
        "run_python", "Calculate", lambda _: [], "workbench", input_schema={"type": "object"},
        run_call=lambda _: ToolResult(receipt={"run_id": "local", "status": "completed"}),
    )
    action = {"calls": [{"name": "run_python", "arguments": {"code": "pass"}}]}
    result = _agent_turn(Toolbox((tool,)), action, tool_context=ToolContext(work_root=tmp_path))
    observed, = (r for r in result.new_transcript_records if r.item.kind == "tool_result")
    assert not observed.deps.private_seen and not observed.deps.external_seen


def test_clarification_is_a_closed_exchange_with_only_the_original_reasoned_assistant(db):
    call = _call("ask_user", {"question": "Which period?"})
    items = [
        WireItem("user", "Compare the measurements"),
        WireItem("assistant", calls=(call,), reasoning="preserved"),
        WireItem("tool_result", "Which period?", call_id=call.call_id, tool_name=call.name),
    ]
    store = AskTranscriptStore()
    store.append_records(
        db, "main", "e", [(item, PUBLIC) for item in items], turn_message_id="clarify", **WIRE,
    )
    assert store.fork_branch(db, "main", "branch", "clarify")
    assert [row.item for row in store.load_epoch(db, "branch")] == items


def test_compaction_keeps_closed_dependencies_and_bounds_the_last_published_exchange():
    records = [
        StoredTranscriptRecord(WireItem("user", "Read the figure"), PUBLIC, turn_message_id="a"),
        StoredTranscriptRecord(WireItem("tool_result", "caption"), PRIVATE, turn_message_id="a"),
        StoredTranscriptRecord(WireItem("assistant", "A conclusion"), PUBLIC, turn_message_id="a"),
        StoredTranscriptRecord(WireItem("user", "New question"), PUBLIC, turn_message_id="b"),
    ]
    deps, boundary = closed_prefix(records)
    assert deps == PRIVATE and boundary == "a"
    summary = _compact_history(
        [], "A conclusion", _Ledger(), lambda _: True, covered_message_id=boundary,
    )
    assert compaction_payload(summary)["coveredMessageId"] == "a"
    nested = StoredTranscriptRecord(
        summary, deps, event_type="compaction", turn_message_id="b",
    )
    assert closed_prefix([nested]) == (PRIVATE, "a")


def test_compaction_and_legacy_conversion_emit_quoted_data_without_fabricated_calls():
    question, answer = "What changed?", "It changed [5]."
    pinned = Evidence("library", "Report", "pinned block", ref=5)
    snapshot = build_compaction_item(
        "Validated brief", ["[5] pinned block"], [(question, answer)], surviving_refs=[5],
        observations=[{**_snapshot(pinned), "deps": PRIVATE.as_payload()}],
    )
    assert snapshot.kind == "user" and not snapshot.calls and not snapshot.reasoning
    data = json.loads(snapshot.content.split("\n", 1)[1])
    assert data["ledger"] == ["[5] pinned block"] and data["survivingRefs"] == [5]
    assert data["publishedTurns"] == [{"question": question, "answer": answer}]
    old = [Turn("user", question), Turn("assistant", answer, reasoning="never publish")]
    seeded = seed_from_legacy_history(old, "Validated brief", ["[5] pinned block"])
    assert all(row.kind == "user" and not row.calls for row in seeded)
    assert answer in seeded[0].content and "never publish" not in seeded[0].content


def _reading(ref, block, text):
    span = {
        "blockId": block, "revisionId": "rev1", "start": 0, "end": len(text),
    }
    citation = ConversationCitationOut(
        id="anchor", source_id="paper", source_revision_id="rev1", block_id="body",
        source_title="Report", quote="original snippet", locator="Introduction",
        status="provisional", confidence=0, support_text=text, support_spans=[span], ref=ref,
    )
    return Evidence(
        "library", "Report", citation.quote, citation.locator, ref=ref, payload=(citation, None),
        context=text, status=citation.status,
    )


def test_full_read_quote_requires_consecutive_blocks_in_one_pinned_revision():
    ledger = _Ledger()
    for position, text in enumerate(("Heading", "Reported value")):
        item = _reading(5, f"b{position}", text)
        item.citation.support_spans[0]["ordinal"] = position
        ledger.add(item, saved=True, reading=True)
    expanded = ledger.require(5)
    proof = _quote(5, expanded.context)
    assert validate_typed_support(proof, ledger.by_ref)[0]
    expanded.citation.support_spans[-1]["ordinal"] += 1
    assert not validate_typed_support(proof, ledger.by_ref)[0]


def test_separate_read_windows_replay_and_survive_compaction_with_pins_and_reserved_numbers():
    ledger = _Ledger(high_water=11)
    events = []
    for block, text in (("body", "First block"), ("end", "Last block")):
        item = _reading(5, block, text)
        ledger.add(item, saved=True, reading=True)
        wire = WireItem(
            "tool_result", json.dumps(_snapshot(item)), tool_name="read_source", call_id=block,
        )
        events.append(StoredTranscriptRecord(wire, PRIVATE))
    rebuilt = _Ledger()
    rebuilt.replay(events)
    assert rebuilt.require(5) == ledger.require(5)
    assert rebuilt.require(5).context == "First block\n\nLast block"
    for excerpt in ("original snippet", "First block", "Last block"):
        assert validate_typed_support(_quote(5, excerpt), rebuilt.by_ref)[0]
    assert not validate_typed_support(_quote(5, "block Last"), rebuilt.by_ref)[0]

    table = _reading(5, "table", "Score: 57")
    table.citation.support_spans[0]["kind"] = "table"
    cells = [{"row_id": "row", "cells": ["57"], "block_id": "table"}]
    ledger.add(replace(table, table_rows=cells), saved=True, reading=True)
    snapshot = _compact_history([], "", ledger, lambda _: True)
    row, = json.loads(snapshot.content.split("\n", 1)[1])["observations"]
    deps = TranscriptDeps.from_payload(row["deps"])
    assert deps.revisions == {"paper": "rev1"} and deps.block_ids == {"body", "end", "table"}
    restored = _Ledger()
    restored.replay([StoredTranscriptRecord(snapshot, deps, event_type="compaction")])
    saved = restored.require(5)
    assert saved.key == ledger.require(5).key and saved.context == ledger.require(5).context
    assert saved.citation.support_spans == ledger.require(5).citation.support_spans
    assert restored.table_rows[5] == ledger.table_rows[5] == cells
    assert not validate_typed_support(_quote(5, "57"), restored.by_ref)[0]
    assert validate_typed_support(_quote(5, "Last block"), restored.by_ref)[0]
    assert restored.add(Evidence("library", "New", "Next block")).ref == 12

    cut = _compact_history([], "", ledger, lambda item: not list(wire_observations(item)))
    assert json.loads(cut.content.split("\n", 1)[1])["survivingRefs"] == []
    empty = _Ledger()
    empty.replay([StoredTranscriptRecord(cut, PUBLIC, event_type="compaction")])
    assert empty.by_ref == {} and empty.high_water == 11


class Audit(ClaimChecks):
    """Record the exact request and supply one private tool response offline."""

    def __init__(self, report, name="report_checks"):
        self.requests = []
        self.gateway = SimpleNamespace(
            step=self.step, context_limits=lambda _: ContextLimits(),
            measure_step=lambda *_: Cost(1, 0),
        )
        self.report = report
        self.name = name

    def step(self, target, request):
        self.requests.append(request)
        if isinstance(self.report, Exception):
            raise self.report
        report = self.report(request) if callable(self.report) else self.report
        calls = (_call(self.name, report),) if self.name else ()
        return StepResult(WireItem("assistant", calls=calls), "", calls)


def _sentence(n, *proof, verdict="supported", **optional):
    return {"n": n, "support": list(proof), "verdict": verdict, **optional}


def _quote(ref, quote):
    return {"ref": ref, "kind": "quote", "quote": quote}


def _verify(agent, text, refs, **options):
    answer = WireItem("assistant", text, reasoning="thought", provider_items=({"opaque": "A"},))
    prefix = StepRequest(
        system="Frozen rules", items=(WireItem("user", "What did the readings show?"),),
        tools=(ToolSpecWire("read", "Read a block", {}), REPORT_CHECKS_TOOL),
        effort="high", cache_key="session-prefix", parallel_tool_calls=False, wire_api="chat",
    )
    result = agent.verify_on_prefix(model(), prefix, answer, text, refs, **options)
    return result, prefix, answer


def test_private_fork_preserves_entire_generation_prefix_and_restores_compacted_evidence():
    props = REPORT_CHECKS_TOOL.parameters["properties"]["sentences"]["items"]["properties"]
    assert list(props) == ["n", "support", "verdict", "missing"]
    assert list(props["support"]["items"]["properties"])[:3] == ["ref", "kind", "quote"]
    claim = "The results increased [1]."
    original = "The measured change was positive."
    refs = {1: Evidence("library", "Report", original, ref=1)}
    audit = Audit({
        "sentences": [_sentence(1, _quote(1, original))],
        "checklist": [{"item": 1, "passed": False, "why": "The limitations are missing."}],
    })
    out, prefix, answer = _verify(audit, claim, refs, checklist=["Explain limitations"])
    request, = audit.requests
    assert request.items[:-1] == (*prefix.items, answer)
    assert request.items[-1].ephemeral_audit
    assert not request.items[-2].ephemeral_audit
    assert request.items[-1].kind == "user" and original in request.items[-1].content
    assert replace(request, items=prefix.items) == prefix and request.tools is prefix.tools
    assert out.checked and out.text == claim and out.coverage["claims"][0]["verdict"] == "supported"
    assert out.coverage["answerHash"] == hashlib.sha256(claim.encode()).hexdigest()
    assert out.checklist_failures == [
        {"item": "Explain limitations", "why": "The limitations are missing."},
    ]
    assert out.coverage["checklistFailures"] == out.checklist_failures
    _verify(audit, claim, refs, fresh_context=True)
    fresh = audit.requests[-1]
    assert fresh.tools == (REPORT_CHECKS_TOOL,) and len(fresh.items) == 1
    assert claim in fresh.items[0].content and original in fresh.items[0].content
    assert prefix.items[0].content not in fresh.items[0].content


def test_renumber_keeps_pool_provenance_for_verified_and_unchecked_claims():
    by_ref = {
        1: Evidence("library", "Earlier", "unused", ref=1),
        2: Evidence("library", "Later", "second finding", ref=2),
        17: Evidence("library", "Newest", "first finding", ref=17),
    }
    draft = "First finding [17]. Second finding [2]."
    audit = Audit({"sentences": [
        _sentence(1, _quote(17, "first finding")), _sentence(2, _quote(2, "second finding")),
    ]})
    outcome, _, _ = _verify(audit, draft, by_ref)
    for coverage in (outcome.coverage, _unverified(draft, by_ref), {}):
        text, used, _ = _renumber(draft, by_ref, (), coverage)
        assert text == "First finding [1]. Second finding [2]."
        assert [entry.ref for entry in used] == [17, 2]
        assert coverage["answerHash"] == hashlib.sha256(text.encode()).hexdigest()
        for claim, original in zip(coverage["claims"], check_claims(draft, by_ref), strict=True):
            assert claim["text"] == text[claim["start"]:claim["end"]]
            assert claim["refs"] == original["refs"]
            assert claim["evidenceHash"] == original["evidenceHash"]
            assert claim["evidence"] == original["evidence"]


def test_failed_second_audit_batch_keeps_the_first_verdict():
    refs = {1: Evidence("library", "Measurements", "baseline")}
    report = {"sentences": [_sentence(1, _quote(1, "baseline"))]}
    audit = Audit(report)
    audit.gateway.context_limits = lambda _: ContextLimits(input=200)

    def measure(_, request):
        data = json.loads(request.items[-1].content.splitlines()[-1])
        return Cost(100 * len(data["claims"]), 0)

    audit.gateway.measure_step = measure
    audit.gateway.budget = SimpleNamespace(remaining_model_calls=lambda: 1 - len(audit.requests))
    out, _, _ = _verify(audit, "A baseline [1]. Another result [1].", refs)
    assert len(audit.requests) == 1 and not out.checked
    assert out.coverage["status"] == "partial" and out.coverage["checked"] == 1
    assert [claim["verdict"] for claim in out.coverage["claims"]] == ["supported", "unchecked"]


def test_encoded_overflow_splits_only_claims_and_decodes_json_pins_once():
    passage = 'First line\n"quoted" and a backslash \\'

    refs = {5: Evidence("library", "Report", passage, ref=5)}
    observed = WireItem(
        "tool_result", json.dumps({"results": [_snapshot(refs[5])]}),
        tool_name="search_library", call_id="search",
    )
    prefix = StepRequest(system="Fixed", items=(WireItem("user", "Read"), observed))
    draft = "One result [5]. Another result [5]."
    answer = WireItem("assistant", draft, reasoning="private")
    measured = []

    def inventory(request):
        return json.loads(request.items[-1].content.splitlines()[-1])

    def measure(_, request):
        measured.append(request)
        return Cost(100 * len(inventory(request)["claims"]), 0)

    def report(request):
        assert request.items[:-1] == (*prefix.items, answer)
        data = inventory(request)
        assert not data["pinnedExcerpts"]
        claim, = data["claims"]
        assert claim["refs"] == [5]
        return {"sentences": [_sentence(claim["n"], _quote(5, passage))]}

    audit = Audit(report)
    audit.gateway.context_limits = lambda _: ContextLimits(input=200)
    audit.gateway.measure_step = measure
    out = audit.verify_on_prefix(model(), prefix, answer, draft, refs)
    assert len(measured) == 3 and audit.requests == measured[1:]
    assert out.checked and out.text == draft and out.coverage["checked"] == 2


def test_quote_boundaries_normalization_fabrication_and_marker_only_repair():
    refs = {
        1: Evidence("library", "One", "First window", context="First window\n\nSecond window"),
        2: Evidence("library", "Two", "A  ﬁrm\tbound.", ref=2),
    }
    assert not validate_typed_support(_quote(1, "window Second"), refs)[0]
    assert not validate_typed_support(_quote(1, "  \t"), refs)[0]
    assert validate_typed_support(_quote(2, "A firm bound."), refs)[0]
    audit = Audit({"sentences": [
        _sentence(1, _quote(1, "Fabricated measurement")),
        _sentence(2, _quote(2, "firm bound")),
    ]})
    out, _, _ = _verify(audit, "The estimate rose [1]. It has a bound [1].", refs)
    assert out.text == "The estimate rose [?]. It has a bound [2]."
    assert [c["refs"] for c in out.coverage["claims"]] == [[], [2]]
    assert out.coverage["claims"][0]["verdict"] == "unsourced"
    repaired = check_claims(out.text, refs)[1]
    assert out.coverage["claims"][1]["evidenceHash"] == repaired["evidenceHash"]


def test_inference_needs_each_premise_and_partial_or_disputed_spans_are_typed():
    refs = {
        1: Evidence("library", "A", "first premise"),
        2: Evidence("library", "B", "second premise"),
    }
    p, q = _quote(1, "first premise"), _quote(2, "second premise")
    audit = Audit({"sentences": [
        _sentence(1, p, q, verdict="inference"),
        _sentence(2, p, verdict="inference"),
        _sentence(3, q, verdict="partly", missing="A confidence interval"),
        _sentence(4, p, q, verdict="disputed"),
        _sentence(5, verdict="not"),
    ]})
    draft = "Both [1][2]. One [1][2]. Half [2]. In conflict [1][2]. Unrelated [1]."
    out, _, _ = _verify(audit, draft, refs)
    assert out.text == (
        "Both [i:1][i:2]. One [?]. Half [p:2]. In conflict [d:1][d:2]. Unrelated [?]."
    )
    assert "A confidence interval" in out.support_notes
    assert out.coverage["checked"] == 5


def test_computed_requires_the_same_completed_receipt_and_is_never_primary():
    refs = {
        3: Evidence("run", "Calculation", "Output", run_id="run-a", payload={"session_id": "s"}),
    }
    proof = {"ref": 3, "kind": "computed", "quote": "１２３４.５", "run_id": "run-a"}
    receipt = {"session_id": "s", "status": "completed", "stdout": "Result: 1,234.5\n"}
    audit = Audit({"sentences": [_sentence(1, proof)]})
    out, _, _ = _verify(
        audit, "The result is 1234.5 [3].", refs, run_receipts_by_id={"run-a": receipt},
    )
    row, = out.coverage["claims"]
    assert row["computed"] and row["verdict"] == "supported"
    assert out.checked
    assert _claims([row], {3: SimpleNamespace(kind="run", source_id=None)}, set()) == []
    assert not validate_typed_support(_quote(3, "Output"), refs)[0]
    for change in ({"session_id": "elsewhere"}, {"status": "failed"}, {"stdout": "1234.56"}):
        bad = {"run-a": {**receipt, **change}}
        assert not validate_typed_support(proof, refs, run_receipts_by_id=bad)[0]
    verified = {"run-a": {**receipt, "stdout": "", "verified_output_cells": [["1234.5"]]}}
    assert validate_typed_support(proof, refs, run_receipts_by_id=verified)[0]


@pytest.mark.parametrize("value", ["1e3", "1E+3", "13", "-3", "3.2", ".3", "+3", "3e-5"])
def test_computed_requires_the_whole_numeric_token(value):
    proof = {"ref": 1, "kind": "computed", "run_id": "x", "quote": "3"}
    refs = {1: Evidence("run", "Output", value, ref=1, run_id="x")}
    receipts = {"x": {"status": "completed", "stdout": value}}
    assert not validate_typed_support(proof, refs, run_receipts_by_id=receipts)[0]


def test_record_and_cell_boundaries_and_cut_edges_cannot_create_numeric_proofs(tmp_path):
    proof = {"ref": 1, "kind": "computed", "run_id": "x", "quote": "1234"}
    refs = {1: Evidence("run", "Output", "Run", ref=1, run_id="x")}

    def valid(**fields):
        receipts = {"x": {"status": "completed", **fields}}
        return validate_typed_support(proof, refs, run_receipts_by_id=receipts)[0]

    assert valid(stdout="metric = 1,234")
    assert not valid(stdout="1\n234")
    assert not valid(stdout="1\t234")
    assert not valid(verified_output_cells=[["1", "234"], ["1\n234"]])
    assert not valid(stdout="prior row\n1234", stdout_truncated=True)
    assert not valid(stdout="1234", stdout_sha256=hashlib.sha256(b"12345").hexdigest())
    assert valid(stdout="1234\nnext: 56", stdout_truncated=True)
    csv = tmp_path / "clipped.csv"
    csv.write_text("measurement\n" + "a" * 252 + "1234567\n")
    checked = artifact_preview(csv)["sampleRows"]
    assert not valid(verified_output_cells=checked)


def test_empty_stdout_is_distinct_from_inspected_output_cells_and_file_sizes(tmp_path, monkeypatch):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    csv = outputs / "result.csv"
    csv.write_text("score\n762\n")
    run = SimpleNamespace(
        id="run-a", origin_kind="python", tool_name="run_python", input_manifest_json="[]",
    )

    def update(run_id, **values):
        assert run_id == run.id
        run.status = values["status"]
        run.stdout_excerpt = values["stdout_excerpt"]
        run.receipt_json = json.dumps(values["receipt"])
        run.output_manifest_json = json.dumps(values["output_manifest"])

    ctx = SimpleNamespace(
        runs_dir=tmp_path / "runs", update_run=update,
        manager=lambda: SimpleNamespace(tool_version_info=dict),
    )
    monkeypatch.setattr(python_tool, "_load_run", lambda *_: run)
    outcome = SimpleNamespace(
        ok=True, canary_ok=True, killed=False, timed_out=False, containment_mode="isolated",
        stderr="", stdout="", exit_code=0, wall_ms=1,
    )
    result = python_tool.finish_run(ctx, run.id, tmp_path, outcome, input_deps={})
    receipt = result.receipt
    assert receipt["stdout_excerpt"] == "" and "762" in str(receipt["verified_output_cells"])
    refs = {1: replace(result.evidence[0], ref=1)}
    receipts = {run.id: {
        "status": "completed", "stdout": receipt["stdout_excerpt"], "receipt": receipt,
    }}
    proof = {"ref": 1, "kind": "computed", "run_id": run.id, "quote": "762"}
    assert validate_typed_support(proof, refs, run_receipts_by_id=receipts)[0]
    size = str(result.files[0]["sizeBytes"])
    assert size in refs[1].text
    size_only = {**proof, "quote": size}
    assert not validate_typed_support(size_only, refs, run_receipts_by_id=receipts)[0]


def test_artifact_lineage_tracks_indirect_sources_and_rejects_selection_or_pin_changes():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[
        source.__table__ for source in (
            KnowledgeBaseRecord, KnowledgeBaseSource, Source, SourceRevision, SourceIndexHead,
            ContentBlock,
        )
    ])
    sessions = sessionmaker(bind=engine)
    ctx = SimpleNamespace(
        sessions=sessions, source_ids=(), allowed_source_ids=["paper"],
        pinned_revisions={"paper": ("rev1", "pinned")}, knowledge_base_id=None,
        allowed_knowledge_base_ids=None,
    )
    with sessions.begin() as db:
        db.add_all([
            Source(id="paper", title="Report", kind="text", content="body", content_hash="pinned"),
            SourceRevision(id="rev1", source_id="paper", parser="text", fingerprint="frozen"),
            SourceIndexHead(source_id="paper", revision_id="rev1"),
            ContentBlock(
                id="body", revision_id="rev1", ordinal=0, kind="text", content="body", locator="1",
            ),
        ])
    direct = [{"source_id": "paper", "revision_id": "rev1", "content_hash": "pinned"}]
    deps = python_tool._input_deps(ctx, direct)
    assert deps["block_ids"] == ["body"] and deps["revision_ids"] == {"paper": "rev1"}
    # No file was requested. A literal in the code can still reproduce a selected block.
    visible = PRIVATE.as_payload()
    context_only = python_tool._input_deps(ctx, [{"producer": visible}])
    assert context_only["source_ids"] == ["paper"] and context_only["block_ids"] == ["body"]
    generated = [{"artifact_id": "prompt:a.csv", "input_deps": context_only}]
    assert python_tool._input_deps(ctx, generated) == context_only
    parent = [{"artifact_id": "first:a.csv", "input_deps": deps}]
    next_run = python_tool._input_deps(ctx, parent)
    assert next_run == deps
    child = [{"artifact_id": "second:b.csv", "input_deps": next_run}]
    assert python_tool._input_deps(ctx, child) == deps
    with pytest.raises(ValueError, match="traceable"):
        python_tool._input_deps(ctx, [{"artifact_id": "old:a.csv"}])
    ctx.allowed_source_ids = []
    with python_tool.producing_turn(PRIVATE):
        assert python_tool._input_deps(ctx, generated) == context_only
    with pytest.raises(ValueError, match="outside"):
        python_tool._input_deps(ctx, generated)
    with pytest.raises(ValueError, match="outside"):
        python_tool._input_deps(ctx, child)
    ctx.allowed_source_ids = ["paper"]
    ctx.pinned_revisions["paper"] = ("rev2", "pinned")
    with pytest.raises(ValueError, match="eligible"):
        python_tool._input_deps(ctx, child)
    engine.dispose()


@pytest.mark.parametrize("draft", ["A rate of 6 [1].", "A rate of 6 [1][2]."])
def test_invalid_computed_support_cannot_pass_a_mixed_claim_or_lose_its_provenance(draft):
    refs = {
        1: Evidence("library", "Design", "A rate was measured.", ref=1),
        2: Evidence("run", "Output", "The total", ref=2, run_id="x"),
    }
    invalid = {"ref": 2, "kind": "computed", "quote": "6", "run_id": "x"}
    audit = Audit({"sentences": [_sentence(1, _quote(1, "A rate"), invalid)]})
    result, _, _ = _verify(
        audit, draft, refs, run_receipts_by_id={"x": {"status": "completed", "stdout": "7"}},
    )
    claim, = result.coverage["claims"]
    assert claim["computed"] and claim["verdict"] != "supported"
    assert not claim["refs"]

    paper_only = Audit({"sentences": [_sentence(1, _quote(1, "A rate"))]})
    repaired, _, _ = _verify(paper_only, "A rate [1][2].", refs)
    assert repaired.coverage["claims"][0]["computed"]


def test_mixed_support_stays_computed_even_if_only_the_paper_is_primary(db):
    refs = {
        1: Evidence("library", "Methods", "The baseline was recorded.", ref=1),
        2: Evidence("run", "Analysis", "Output", run_id="calc", ref=2),
    }
    proof = {"ref": 2, "kind": "computed", "run_id": "calc", "quote": "32.5"}
    audit = Audit({"sentences": [_sentence(1, _quote(1, "baseline"), proof)]})
    result, _, _ = _verify(
        audit, "The adjusted baseline was 32.5 [1][2].", refs,
        run_receipts_by_id={"calc": {"status": "completed", "stdout": "32.5"}},
    )
    claim, = result.coverage["claims"]
    assert claim["verdict"] == "supported" and claim["computed"]
    Source.__table__.create(db.connection())
    # A saved paper-only projection must not become eligible when the run marker is gone.
    published = "The adjusted baseline was 32.5 [1]."
    coverage = {
        "status": "complete", "answerHash": hashlib.sha256(published.encode()).hexdigest(),
        "claims": [{**claim, "refs": [1], "text": published}],
    }
    citation = _reading(1, "body", "baseline").citation
    message = SimpleNamespace(
        role="assistant", content=published, context_json=json.dumps({"coverage": coverage}),
        citations_json=json.dumps([citation.model_dump(mode="json")]),
    )
    assert _answer_claims(db, message, published) == []
    coverage["claims"][0]["computed"] = False
    message.context_json = json.dumps({"coverage": coverage})
    assert len(_answer_claims(db, message, published)) == 1


def test_inference_checks_every_declared_premise_even_for_one_ref():
    refs = {1: Evidence("library", "Methods", "one observation and another observation")}
    first, last = _quote(1, "one observation"), _quote(1, "another observation")
    audit = Audit({"sentences": [
        _sentence(1, first, last, verdict="inference"),
        _sentence(2, first, _quote(1, "fabricated"), verdict="inference"),
    ]})
    result, _, _ = _verify(audit, "First inference [1]. Next inference [1].", refs)
    assert [row["verdict"] for row in result.coverage["claims"]] == ["inference", "unsourced"]


def test_repeated_cells_keep_markers_and_sentence_slices_keep_inline_code():
    refs = {1: Evidence("library", "Methods", "data")}
    proof = _quote(1, "data")
    draft = "| Left | Right |\n| --- | --- |\n| Value [1] | Other [1] |"
    table = Audit({"sentences": [_sentence(1, verdict="nonfactual"), _sentence(2, proof)]})
    audited, _, _ = _verify(table, draft, refs)
    assert audited.checked and audited.text == draft
    audit = Audit({"sentences": [
        _sentence(1, verdict="nonfactual"),
        _sentence(2, proof, verdict="partly", missing="uncertainty"),
    ]})
    line = "Read this.    Use `x[1]` for the result [1]."
    out, _, _ = _verify(audit, line, refs)
    assert out.text == "Read this.    Use `x[1]` for the result [p:1]."


def test_table_text_cannot_be_resubmitted_as_an_untyped_prose_quote():
    value = _reading(5, "body", "Revenue: 123")
    value.citation.support_spans[0]["kind"] = "table"
    row = {"row_id": "row-1", "headers": ["Revenue"], "cells": ["123"], "block_id": "body"}
    value = replace(value, text="Revenue: 123", table_rows=[row])
    refs = {5: value}
    for text in ("12", "123", "Revenue: 123"):
        assert not validate_typed_support(_quote(5, text), refs)[0]
    exact = {"ref": 5, "kind": "table_cell", "quote": "123", "row_id": "row-1"}
    assert validate_typed_support(exact, refs, table_rows_by_ref={5: [row]})[0]
    raw = Evidence("library", "Raw grid", "| Revenue |\n| --- |\n| 123 |")
    assert not validate_typed_support(_quote(5, "123"), {5: raw})[0]


def test_table_value_requires_exact_row_and_cell():
    refs = {4: Evidence("library", "Data", "Table excerpt")}
    rows = {4: [
        {"row_id": "row-a", "headers": ["Revenue"], "cells": ["12.5"]},
        {"row_id": "row-b", "headers": ["Revenue"], "cells": ["13"]},
    ]}
    proof = {"kind": "table_cell", "ref": 4, "quote": "12.5", "row_id": "row-a"}
    assert validate_typed_support(proof, refs, table_rows_by_ref=rows)[0]
    labeled = {**proof, "quote": "Revenue: 12.5"}
    assert validate_typed_support(labeled, refs, table_rows_by_ref=rows)[0]
    for change in (
        {"row_id": "row-b"}, {"row_id": ""}, {"quote": "12"},
        {"row_id": "row-b", "quote": "Revenue"}, {"quote": "Revenue: 13"},
    ):
        assert not validate_typed_support({**proof, **change}, refs, table_rows_by_ref=rows)[0]
    audit = Audit({"sentences": [_sentence(1, proof)]})
    out, _, _ = _verify(audit, "Revenue was 12.5 [4].", refs, table_rows_by_ref=rows)
    assert out.checked and out.text == "Revenue was 12.5 [4]."


@pytest.mark.parametrize(("report", "name"), [
    ({"sentences": [_sentence(1, _quote(1, "first"))]}, "read"),
    ({"sentences": []}, ""),
    ({"sentences": [{"n": 1, "verdict": "supported"}]}, "report_checks"),
    ({"sentences": [_sentence(1), _sentence(1)]}, "report_checks"),
    (ModelError("offline"), "report_checks"),
])
def test_audit_rejects_operations_or_malformed_arguments_and_remains_unchecked(report, name):
    draft = "Claim [1]."
    outcome, _, _ = _verify(Audit(report, name), draft, {1: Evidence("library", "A", "first")})
    assert outcome.text == draft and not outcome.checked
    assert outcome.coverage["status"] == "unchecked"
    assert outcome.coverage["claims"][0]["verdict"] == "unchecked"


def test_inventory_omits_code_equations_svg_and_diagrams():
    draft = (
        "~~~python\nx = 1\n~~~\n\n$$\nx^2\n$$\n\n"
        "<svg><text>Protected.</text></svg>\n\n"
        "~~~mermaid\ngraph TD\nA-->B\n~~~\n\nCheck this [1]."
    )
    audit = Audit({"sentences": [_sentence(1, _quote(1, "first"))]})
    outcome, _, _ = _verify(audit, draft, {1: Evidence("library", "A", "first")})
    assert outcome.coverage["considered"] == 1 and outcome.checked
    assert outcome.text == draft


def test_unsourced_claims_checks_short_text_and_skips_blank():
    calls = []

    class ShortAudit:
        def complete_json(self, _model, _schema, **_kwargs):
            calls.append(_kwargs["prompt"])
            return SimpleNamespace(claims=["GDP rose 5%."]), SimpleNamespace()

    checker = ClaimChecks()
    checker.gateway = ShortAudit()
    checker.check_effort = "low"
    assert checker.unsourced_claims(model(), "   \n  ") == []
    assert not calls
    assert checker.unsourced_claims(model(), "GDP rose 5%.") == ["GDP rose 5%."]
    assert len(calls) == 1


def test_lookup_tokens_keep_short_acronyms_numbers_and_cjk_bigrams():
    tokens = _lookup_tokens("The RNA and GDP at p<0.05 rose 12% in 2024.")
    assert {"rna", "gdp", "0.05", "rose", "12%", "2024"} <= tokens
    assert "the" not in tokens and "in" not in tokens and "and" not in tokens and "p" not in tokens
    assert _lookup_tokens("IL-2 mRNA p53") >= {"il", "2", "mrna", "p53"}
    assert _lookup_tokens("细胞分化") == {"细胞", "胞分", "分化"}
    assert _lookup_tokens("的") == {"的"}
    assert not (_lookup_tokens("我的研究") & _lookup_tokens("他的结论"))


def test_lookup_weak_held_overlap_still_searches_library_and_ranks_past_slot_eight():
    # (a) Unrelated held passage sharing only filler words or one common CJK char
    # must NOT suppress library search.
    filler_held = [
        Evidence("library", "Filler", "The note is in the book.", ref=1),
        Evidence("library", "CJK", "我的书在桌上。", ref=2),
    ]
    ranked, strong = _rank_held_candidates("The observatory closed in 2001.", filler_held)
    assert not strong and ranked == []
    cjk_ranked, cjk_strong = _rank_held_candidates("他的猫在睡觉。", filler_held)
    assert not cjk_strong and cjk_ranked == []

    # Verify via look_up() that weak held overlap triggers search_library and promotes hit.
    extra = Evidence("library", "Target", "The observatory closed in 2001.")
    weak = Evidence("library", "Weak", "The archive closed in 1995.", ref=1)
    fake = FakeProvider('{"claims":[{"claim":1,"supports":[1]}]}')
    target = model("custom", kind="compatible")
    agent = AskAgent(gateway(fake, target))
    lib_queries = []
    adopted = []

    def search_library(query):
        lib_queries.append(query)
        return [extra]

    draft = "The observatory closed in 2001 [?]."
    agent.look_up(
        target, draft,
        Toolbox((Tool("search_library", "Search", search_library, "the library"),)),
        lambda item: (adopted.append(item), replace(item, ref=2))[1],
        [], [], lambda _: None, pool=[weak], coverage={"claims": check_claims(draft, {})},
    )
    assert lib_queries == ["The observatory closed in 2001"]
    assert adopted == [extra]

    # (b) Relevant held passage past slot 8 is ranked into the top 8 (slot 0).
    pool = [
        Evidence("library", f"Noise {i}", f"The study mentions sample {i}.", ref=i + 1)
        for i in range(10)
    ]
    best = Evidence(
        "library", "Best",
        "The randomized RNA cohort reached GDP growth of 12% at p<0.05 in 2024.", ref=11,
    )
    pool.append(best)
    ranked_pool, is_strong = _rank_held_candidates(
        "RNA cohort GDP growth 12% at 0.05 in 2024", pool,
    )
    assert is_strong and ranked_pool[0] == best
