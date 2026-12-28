"""Ask v4 boundaries test against SQLite and inspected, disposable file trees."""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from fastapi import HTTPException
from PIL import Image as PillowImage
from sqlalchemy import delete, inspect, select
from sqlalchemy.exc import IntegrityError

from gunther import brief as briefs
from gunther.actions_api import _review_queries, _save_card, decide
from gunther.actions_store import canonical_digest
from gunther.ask_api import _device_message
from gunther.ask_transcript import (
    AskTranscriptStore,
    StoredTranscriptRecord,
    TranscriptDeps,
    build_compaction_item,
    evaluate_eligibility,
)
from gunther.ask_turns import (
    AskTurns,
    SessionConflict,
    _Answer,
    _fix_target,
    _history_messages,
    _pool_state,
    _prepare_replay,
)
from gunther.database import create_database_engine, create_session_factory, session_scope
from gunther.evidence import Evidence, Step, ToolFailure
from gunther.evidence_reader import read_figure, read_snapshot
from gunther.evidence_service import EvidenceService, _LibraryScope
from gunther.llm import StepCall, WireItem
from gunther.migrations import MIGRATIONS, run_migrations
from gunther.models import (
    AskTranscriptEntry,
    Asset,
    Base,
    ContentBlock,
    DocumentElement,
    ElementAsset,
    KnowledgeBaseRecord,
    KnowledgeSession,
    SessionMessage,
    Source,
    SourceRevision,
    ToolApproval,
    ToolRun,
)
from gunther.schemas import (
    ConversationContextOut,
    CreateSessionMessageInput,
    DraftToStepEvent,
    SessionMessageOut,
    ToolApprovalDecisionInput,
    UpdateKnowledgeSessionInput,
    UsedKeyResultOut,
)
from gunther.service import KnowledgeService
from gunther.service_records import HOME_SCOPE
from gunther.skillbook import ask_skills, load_ask_skill
from gunther.tools.deliverables import artifact_preview
from gunther.tools.python_tool import finish_run, guest_directory, run_python_step, snapshot_inputs
from gunther.tools.registry import RESUME_KINDS, ToolContext
from gunther.tools.staging import put


@pytest.fixture
def sessions(tmp_path: Path):
    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'ask.sqlite'}")
    try:
        run_migrations(engine, Base.metadata)
        yield create_session_factory(engine)
    finally:
        engine.dispose()


def _entry(entry_id: str) -> AskTranscriptEntry:
    return AskTranscriptEntry(
        id=entry_id, session_id="s", epoch_id="history", seq=1, event_type="user",
        wire_api="chat", profile_digest="p" * 64, payload_json="{}", integrity_digest="a" * 64,
    )


def test_transcript_reapply_unique_sequence_and_session_cascade(sessions):
    engine = sessions.kw["bind"]
    with engine.begin() as connection:
        MIGRATIONS[-1].upgrade(connection, Base.metadata)
        MIGRATIONS[-1].upgrade(connection, Base.metadata)
    assert "ask_transcript_entries" in inspect(engine).get_table_names()
    with session_scope(sessions) as db:
        db.add(KnowledgeSession(id="s", knowledge_base_id="owner"))
        db.flush()
        db.add(_entry("first"))
    with pytest.raises(IntegrityError), session_scope(sessions) as db:
        db.add(_entry("duplicate"))
        db.flush()
    with session_scope(sessions) as db:
        saved = db.get(AskTranscriptEntry, "first")
        assert saved.call_ids_json == "[]" and saved.deps_json == "{}"
        db.execute(delete(KnowledgeSession).where(KnowledgeSession.id == "s"))
        assert db.scalar(select(AskTranscriptEntry.id)) is None


def test_approval_joins_checkpoint_rollback_and_default_path_still_commits(tmp_path, sessions):
    assert "web_search" in RESUME_KINDS
    ctx = ToolContext(tmp_path, sessions=sessions, session_id="s", knowledge_base_id="library")
    payload = {"queries": ["first", "second"]}
    with session_scope(sessions) as db:
        db.add(KnowledgeSession(id="s", knowledge_base_id="library"))
    with sessions() as db:
        db.add(_entry("checkpoint"))
        card = ctx.approval("web_search", "Review queries", payload, session=db).pending_approval
        assert db.get(ToolApproval, card["id"]).kind == "web_search"
        db.rollback()
    with sessions() as db:
        assert db.get(ToolApproval, card["id"]) is None
        assert db.get(AskTranscriptEntry, "checkpoint") is None
    saved = ctx.approval("web_search", "Review queries", payload).pending_approval
    with sessions() as db:
        assert db.get(ToolApproval, saved["id"]).payload_digest == saved["payloadDigest"]


def test_public_contracts_accept_camel_case_and_preserve_optional_history():
    message = CreateSessionMessageInput.model_validate({"content": "Repair", "fixMessageId": "m"})
    assert message.fix_message_id == "m"
    context = ConversationContextOut(
        verification_status="partial", rebuilt_notice="Updated scope",
        plan_items=[{"id": "claim", "text": "Units", "state": "gap", "refs": [2]}],
        checklist_failures=[{"item": "Currency", "why": "Missing unit"}],
    ).model_dump(mode="json", by_alias=True)
    assert context["verificationStatus"] == "partial"
    assert context["planItems"][0]["refs"] == [2]
    assert context["checklistFailures"][0]["why"] == "Missing unit"
    event = DraftToStepEvent.model_validate({
        "type": "draft_to_step", "draftId": "draft", "stepId": "step", "callId": "c",
    })
    assert event.call_id == "c"
    review = ToolApprovalDecisionInput.model_validate({
        "decision": "approve", "expectedDigest": "d" * 64, "approvedQueries": ["edited"],
    })
    assert review.approved_queries == ["edited"]


def test_tables_use_source_positions_escape_pipes_and_expose_only_rendered_rows():
    cells = [
        {"start_row_offset_idx": r, "start_col_offset_idx": c, "text": value,
         "column_header": r == 0}
        for r, values in enumerate([["Arm", "Mean"], ["A | B", "0"], ["Other", "12"]])
        for c, value in enumerate(values)
    ]
    block = ContentBlock(
        id="block", revision_id="revision", ordinal=7, kind="table",
        content="Arm | Mean\nA | B | 0\nOther | 12", locator="p. 3", anchor_json="{}",
        payload_json=json.dumps({"elementOrdinal": 2, "table": {"table_cells": cells[::-1]}}),
    )
    reading = read_snapshot([block])
    first, second = reading.table_rows
    assert first["row_id"] != second["row_id"]
    assert first["headers"] == ["Arm", "Mean"] and first["cells"] == ["A | B", "0"]
    assert first["block_id"] == "block" and first["revision_id"] == "revision"
    assert "| Row ID | Arm | Mean |" in reading.text and r"A \| B" in reading.text
    assert first["row_id"] in reading.text and reading.pieces()[0][1] == reading.text
    clipped = read_snapshot([block], limit=reading.text.rindex("\n"))
    assert clipped.table_rows == [first] and "12" not in clipped.text
    block.content = "Other | 12"
    full = "Arm | Mean\nA | B | 0\n" + block.content
    block.anchor_json = json.dumps({
        "elementCharStart": len(full) - len(block.content), "elementCharEnd": len(full),
    })
    assert read_snapshot([block]).table_rows == [second]


def test_figure_scope_pins_caption_and_optional_managed_image(sessions, tmp_path):
    path = tmp_path / "figure.png"
    PillowImage.new("RGB", (2, 2), "blue").save(path)
    data = path.read_bytes()
    with session_scope(sessions) as db:
        db.add(Source(id="doc", title="Paper", kind="pdf", content="text", content_hash="c" * 64))
        db.flush()
        db.add(SourceRevision(id="rev", source_id="doc", fingerprint="f" * 64, parser="document"))
        db.flush()
        element = DocumentElement(
            id="chart", revision_id="rev", kind="figure", ordinal=0, content="Extracted values",
            locator="p. 4", payload_json=json.dumps({"caption": "Distribution", "ocrText": "42%"}),
        )
        db.add(element)
        db.flush()
        scope = ({"doc"}, {"doc": ("rev", "c" * 64)})
        resolved = read_figure(db, "chart", *scope)
        assert (resolved.source_id, resolved.revision_id) == ("doc", "rev")
        image, text, locator = resolved.image, resolved.caption, resolved.locator
        assert image is None and "42%" in text and "Distribution" in text and locator == "p. 4"
        for allowed, pins in ((set(), scope[1]), ({"doc"}, {"doc": "stale"})):
            with pytest.raises(ToolFailure):
                read_figure(db, "chart", allowed, pins)
        db.add(Asset(
            id="crop", original_name="figure.png", relative_path=path.name, size_bytes=len(data),
            media_type="image/png", content_hash=hashlib.sha256(data).hexdigest(),
        ))
        db.flush()
        db.add(ElementAsset(element_id=element.id, asset_id="crop"))
        element.payload_json = json.dumps({"imageAssetId": "crop", "caption": "Distribution"})
        db.flush()
        image, _, _ = read_figure(db, {"elementId": "chart"}, *scope, assets_dir=tmp_path)
        assert image and image.media_type == "image/png" and image.data == data
        path.write_bytes(b"!" * len(data))
        assert read_figure(db, "chart", *scope, assets_dir=tmp_path)[0] is None


def test_step_only_emits_optional_metadata_when_present():
    assert "call_id" not in Step("outline", "Reading").out()
    step = Step("read", "Reading", call_id="call-1", note="Check units").out()
    assert step["call_id"] == "call-1" and step["note"] == "Check units"


def test_unified_and_legacy_workspace_methods_keep_checklists_and_map_budgets(tmp_path):
    manifest = """name = "custom"
version = 1
kind = "ask"
command = "custom"
title = "Local"
description = "Local instructions."
[budgets.standard]
steps = 9
tool_calls = 12
check_sentences = 5
[budgets.deep]
searches = 4
reads = 8
calls = 20
leads = 2
sub_questions = [3, 6]
"""
    (tmp_path / "skill.toml").write_text(manifest, encoding="utf-8")
    method = tmp_path / "SKILL.md"
    method.write_text("Study the evidence.\n\n## check\n- Check figures.", encoding="utf-8")
    skill = load_ask_skill(tmp_path)
    assert skill.unified_method() == "Study the evidence."
    assert skill.checklist == ("Check figures.",)
    assert (skill.budget().steps, skill.budget().tool_calls) == (9, 12)
    assert (skill.budget("deep").steps, skill.budget("deep").tool_calls) == (20, 14)
    method.write_text(
        "Preamble.\n## plan\nLook.\n## code\nCalculate.\n## write\nAnswer.\n"
        "## check\n- Check figures.", encoding="utf-8",
    )
    legacy = load_ask_skill(tmp_path)
    assert legacy.unified_method() == "Preamble.\n\nLook.\n\nCalculate.\n\nAnswer."
    assert legacy.method("write") == "Preamble.\nAnswer."
    assert legacy.checklist == ("Check figures.",)
    research = ask_skills()["research"]
    assert research.checklist and research.checklist[0] not in research.unified_method()


@pytest.mark.parametrize(("name", "data", "headers", "row"), [
    ("records.csv", "x,y\n1,2\n3,4\n5,6\n7,8\n", ["x", "y"], ["1", "2"]),
    ("records.json", '[{"x":1},{"x":2},{"x":3},{"x":4}]', ["x"], [1]),
])
def test_artifact_preview_is_byte_bounded_and_shows_the_first_three_rows(
    tmp_path, name, data, headers, row,
):
    path = tmp_path / name
    path.write_text(data, encoding="utf-8")
    preview = artifact_preview(path)
    assert preview["columns"] == headers and preview["rowCount"] == 4
    assert len(preview["sampleRows"]) == 3 and preview["sampleRows"][0] == row
    path.write_text(data.replace("x", "🐈" * 1000), encoding="utf-8")
    assert len(json.dumps(artifact_preview(path, max_bytes=200)).encode()) <= 200


def test_workbook_preview_uses_inert_cells_and_binary_is_rejected(tmp_path):
    path = tmp_path / "work.xlsx"
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "xl/workbook.xml", '<workbook><sheets><sheet name="Grid"/></sheets></workbook>',
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet><sheetData><row><c t="inlineStr"><is><t>Score</t></is></c></row>'
            "<row><c><v>7</v></c></row></sheetData></worksheet>",
        )
    assert artifact_preview(path) == {
        "columns": ["Score"], "sampleRows": [["7"]], "rowCount": 1,
    }
    binary = tmp_path / "unsupported.parquet"
    binary.write_bytes(b"PAR1")
    with pytest.raises(ValueError, match="preview"):
        artifact_preview(binary)


@pytest.fixture
def first_output(sessions, tmp_path):
    ctx = ToolContext(
        work_root=tmp_path / "scratch", runs_dir=tmp_path / "runs", sessions=sessions,
        session_id="chat", knowledge_base_id="base",
        runtime=SimpleNamespace(tool_version_info=lambda: {"python": "offline"}),
    )
    with session_scope(sessions) as db:
        db.add(KnowledgeSession(id="chat", knowledge_base_id="base"))
        db.add(KnowledgeSession(id="different", knowledge_base_id="base"))
    put(ctx.work_root / "inputs" / "index.json", b"[]")
    work = tmp_path / "isolated"
    put(work / "outputs" / "data.csv", b"name,value\none,2\n")
    run_id = ctx.begin_run("run_python", "python", code_text="pass")
    outcome = SimpleNamespace(
        ok=True, canary_ok=True, killed=False, timed_out=False, containment_mode="isolated",
        stderr="", stdout="Done", exit_code=0, wall_ms=1,
    )
    result = finish_run(ctx, run_id, work, outcome)
    (card,) = result.files
    (artifact,) = result.receipt["artifacts"]
    assert card["artifact_id"] == artifact["artifact_id"] == run_id + ":data.csv"
    assert card["preview"] == artifact["preview"] == {
        "columns": ["name", "value"], "sampleRows": [["one", "2"]], "rowCount": 1,
    }
    assert card["sha256"] == artifact["sha256"] and card["sizeBytes"] == artifact["bytes"]
    return ctx, artifact


def test_python_handoff_freezes_distinct_read_only_bytes_and_lineage(first_output):
    ctx, artifact = first_output
    run_id = ctx.begin_run("run_python", "python")
    manifest, pins = snapshot_inputs(ctx, run_id, artifact_ids=[artifact["artifact_id"]])
    path = "artifacts/data.csv"
    assert pins[path] == artifact["sha256"] == manifest[-1]["sha256"]
    assert manifest[-1]["artifact_id"] == artifact["artifact_id"]
    staged = ctx.runs_dir / run_id / "inputs" / path
    source = ctx.runs_dir / manifest[-1]["run_id"] / "outputs" / "data.csv"
    assert staged.read_bytes() == source.read_bytes() and not staged.samefile(source)
    assert staged.stat().st_mode & 0o222 == 0
    assert not (ctx.work_root / "inputs" / path).exists()
    source.chmod(0o600)
    source.write_bytes(b"tampered")
    assert hashlib.sha256(staged.read_bytes()).hexdigest() == artifact["sha256"]
    with guest_directory(ctx, run_id, pins) as (work, inputs):
        guest = work / "inputs" / path
        assert guest.read_bytes() == staged.read_bytes() and not guest.samefile(staged)
        assert guest.samefile(inputs / path) and guest.stat().st_mode & 0o222 == 0
    with pytest.raises(ValueError, match="digest"):
        snapshot_inputs(ctx, "tampered", artifact_ids=[artifact["artifact_id"]])


@pytest.mark.parametrize(("field", "changed"), [
    ("session_id", "different"), ("knowledge_base_id", "other"),
])
def test_artifact_scope_fails_before_package_approval_or_guest(first_output, field, changed):
    ctx, artifact = first_output
    setattr(ctx, field, changed)
    result = run_python_step(
        ctx, "pass", packages=["extra-tool"], artifact_ids=[artifact["artifact_id"]],
    )
    assert result.error and result.pending_approval is None
    with ctx.sessions() as db:
        assert db.scalar(select(ToolApproval.id)) is None
        failed = db.get(ToolRun, result.receipt["run_id"])
        assert failed.status == "failed" and failed.output_manifest_json == "[]"


def test_untrusted_outputs_have_no_artifact_identity(first_output, tmp_path):
    ctx, _ = first_output
    work = tmp_path / "blocked"
    put(work / "outputs" / "not_published.csv", b"n\n1\n")
    run_id = ctx.begin_run("run_python", "python", code_text="pass")
    outcome = SimpleNamespace(
        ok=False, canary_ok=False, killed=False, timed_out=False, containment_mode="unavailable",
        stderr="", stdout="", exit_code=1, wall_ms=1, error="Canary failed",
    )
    result = finish_run(ctx, run_id, work, outcome)
    assert result.error and result.receipt["artifacts"] == [] and result.files == []
    assert not (ctx.runs_dir / run_id / "outputs").exists()


def test_artifact_cannot_name_a_missing_file_or_escape_its_run(first_output):
    ctx, artifact = first_output
    owner, _ = artifact["artifact_id"].split(":")
    for bad in ("../../escape:data.csv", owner + ":../data.csv", owner + ":none.csv"):
        result = run_python_step(ctx, "pass", artifact_ids=[bad])
        assert result.error and result.pending_approval is None


def test_registered_fetch_and_card_reader_share_the_live_turn_gate(tmp_path):
    seen = []
    ctx = ToolContext(
        tmp_path, use_web=True, given_urls={"https://EXAMPLE.org:443/proof?q=1#section"},
    )
    scope = _LibraryScope([], [], None, {}, web_context=ctx)
    service = EvidenceService()
    service.page_reader = lambda url: (seen.append(url) or "A verified excerpt.", "Title")
    reader = service._ask_reader(True, scope)
    source = Evidence(
        kind="web", title="Report", url="https://example.org/proof?q=1", text="Excerpt.",
    )
    assert ctx.may_fetch_directly(source.url)
    assert "verified excerpt" in reader(source)
    assert seen == [source.url]
    assert not ctx.may_fetch_directly("https://example.org/proof?q=2")
    assert not ctx.may_fetch_directly("http://example.org/proof?q=1")
    for paired, tainted in ((False, True), (True, False)):
        ctx.is_paired_device, ctx.tainted_by_external = paired, tainted
        assert not ctx.may_fetch_directly(source.url)
        with pytest.raises(ToolFailure, match="web_fetch"):
            reader(source)
    assert seen == [source.url]


@pytest.mark.parametrize("queries", [
    ["one two", " ONE  two "],
    ["word", "WORD"],
    ["disclosed   before"],
    ["line\nbreak"],
    ["line\rbreak"],
    ["line\n"],
    ["   "],
    [],
])
def test_review_rejects_duplicates_prior_exposures_and_multiple_lines(queries):
    payload = {"queries": ["first", "second"], "operation_ids": ["op1", "op2"]}
    digest = canonical_digest(payload)
    approval = ToolApproval(id="card", payload_digest=digest, payload_json=json.dumps(payload))
    card = {"id": approval.id, "payloadDigest": digest, "payload": payload}
    checkpoint = {"card": card, "seen": [["search_web", "disclosed before"]]}
    message = SessionMessage(context_json=json.dumps({"action_resume": {"checkpoint": checkpoint}}))
    with pytest.raises(ValueError):
        _review_queries(approval, message, queries)
    assert approval.payload_digest == digest
    assert json.loads(approval.payload_json) == payload
    reviewed = _review_queries(approval, message, [" second ", "new"])
    assert reviewed == {"queries": ["second", "new"], "operation_ids": ["op2", "op1"]}


def test_a_cut_drops_derived_brief_lines_and_invalidates_the_old_snapshot():
    old = briefs.Stored(
        brief=briefs.Brief(
            goal="Derived goal", constraints=["Derived limit", "Keep this limit"],
            settled=[briefs.SettledItem(text="Old finding", by="sources", refs=[1])],
            open=["Derived question", "Keep this question"],
        ),
        edited=[briefs.constraint_path("Keep this limit"), briefs.open_path("Keep this question")],
        through="answer", gaps=["gap"], partial=["clipped"],
    )
    kept = briefs.load(briefs.dump(briefs.after_scope_cut(old)))
    assert kept.brief == briefs.Brief(
        constraints=["Keep this limit"], open=["Keep this question"],
    )
    assert kept.edited == old.edited and kept.through is None
    assert not kept.gaps and not kept.partial
    assert kept.scope_generation == old.scope_generation + 1


def test_brief_worker_drains_coalesced_exchanges_and_retires_atomically(sessions):
    started, release, drained = threading.Event(), threading.Event(), threading.Event()
    turns = AskTurns()
    turns.sessions = sessions
    reached = []

    def current():
        return SimpleNamespace(through=len(reached), error=None)

    def fold(_sid):
        if not reached:
            started.set()
            assert release.wait(5)
        if len(reached) < 4:
            reached.append(len(reached) + 1)
        else:
            drained.set()
        return current(), not drained.is_set()

    turns._fold_exchange = fold
    try:
        turns._schedule_brief("s")
        assert started.wait(5)
        for _ in range(3):
            turns._schedule_brief("s")
        release.set()
        assert drained.wait(5)
    finally:
        release.set()
        turns.stop_brief_workers()
    assert reached == [1, 2, 3, 4]
    assert not turns._brief_threads and not turns._brief_jobs
    turns._schedule_brief("s")
    assert not turns._brief_threads


def test_paired_history_and_final_event_hide_the_private_pool_and_untrusted_step_fields():
    step = {
        "id": "step", "tool": "search_web", "label": "private title",
        "found": 1, "status": "failed",
        "query": "private query", "args": {"path": "/local"}, "note": "private explanation",
        "error": "secret detail", "providerResponse": "future private field",
    }
    pending = ConversationContextOut(
        key_results_used=[UsedKeyResultOut(id="hit", text="private assertion", refs=[1])],
        notes=["private note"], work={"draft": "private claim"},
        steps=[step], pending_approval={"kind": "web_search", "payload": {"queries": ["secret"]}},
    )
    message = SessionMessageOut.model_construct(
        role="assistant", content="private proposal", context=pending, citations=[object()],
    )
    public = _device_message(message)
    assert public.citations == [] and public.context.pending_approval is None
    assert "private proposal" not in public.content
    assert not public.context.key_results_used and not public.context.notes
    assert public.context.work is None and pending.key_results_used[0].text == "private assertion"
    assert public.context.steps == [{
        "id": "step", "tool": "search_web", "label": "Search", "found": 1, "status": "failed",
    }]
    assert message.context.pending_approval and message.context.steps[0]["query"] == "private query"
    assert len(message.citations) == 1


def test_a_resume_can_recover_its_private_pool_without_publishing_its_cards():
    hit = {
        "id": "hit", "kind": "web", "url": "https://example.org/q", "source_id": "",
        "source_title": "Result", "quote": "Private excerpt.", "locator": "example.org",
        "status": "provisional", "confidence": 0.0, "ref": 7,
    }
    paused = SessionMessage(
        role="assistant", citations_json="[]",
        context_json=json.dumps({"action_resume": {"pool": [hit]}}),
    )
    assert _pool_state([paused])[0] == []
    [restored], highest = _pool_state([paused], resumed=paused)
    assert restored.ref == highest == 7 and restored.text == hit["quote"]


def test_stale_topic_never_expands_to_the_library(sessions):
    saved = KnowledgeSession(id="s", knowledge_base_id="library", focus_chapter_id="topic_gone")
    with session_scope(sessions) as db:
        db.add(saved)
        db.flush()
        for reading in (False, True):
            with pytest.raises(SessionConflict, match="topic"):
                AskTurns()._ask_selection(db, saved, [], None, reading=reading)


def test_switching_the_model_keeps_uncited_preload_and_passage_dependencies(sessions):
    original = TranscriptDeps(
        source_ids=frozenset({"private"}), revisions={"private": "pinned"},
        block_ids=frozenset({"passage"}), refs=frozenset({4}), private_seen=True, uncited=True,
    )
    question = SessionMessage(id="q", session_id="s", role="user", content="How much?")
    reply = SessionMessage(
        id="a", session_id="s", role="assistant", content="The measurements conflict.",
        citations_json="[]", context_json="{}",
    )
    chat = SimpleNamespace(resolved_capabilities=SimpleNamespace(wire_api="chat"))
    with session_scope(sessions) as db:
        db.add(KnowledgeSession(id="s", knowledge_base_id="library"))
        db.flush()
        db.add_all([question, reply])
        db.flush()
        AskTranscriptStore.append_records(
            db, "s", "before",
            [
                StoredTranscriptRecord(WireItem("user", question.content), original),
                StoredTranscriptRecord(WireItem("assistant", reply.content), TranscriptDeps()),
            ],
            turn_message_id="a", wire_api="chat", profile_digest="p" * 64,
        )
        db.flush()
        rebuilt = _prepare_replay(
            db, "s", [question, reply], chat, "q" * 64, {"private": ("pinned", "c" * 64)},
            None, resuming=False,
        )
        [snapshot] = rebuilt.records
        assert snapshot.deps == original
        result = evaluate_eligibility(
            rebuilt.records, allowed_source_ids=set(), pinned_revisions={}, allowed_block_ids=None,
            current_profile_digest="q" * 64, current_wire_api="chat",
        )
        assert result.action == "cut" and not result.surviving_records


def test_fix_target_carries_the_exact_exchange_and_display_reference_mapping():
    answer = "Result [1]."
    message = SessionMessage(
        id="a", role="assistant", content=answer, citations_json=json.dumps([{"ref": 6}]),
        context_json=json.dumps({
            "coverage": {
                "answerHash": hashlib.sha256(answer.encode()).hexdigest(),
                "claims": [{"n": 1, "text": answer, "verdict": "not"}],
            },
        }),
    )
    history = [SessionMessage(id="q", role="user", content="Which result?"), message]
    fix = _fix_target(message.id, history)
    assert fix["question"] == "Which result?" and fix["answer"] == answer
    assert fix["displayToPool"] == {"1": 6}


def test_reviewed_slots_reuse_success_and_failure_and_dispatch_only_new_work(sessions):
    calls = []
    card = {
        "knowledgeBaseId": "library", "payloadDigest": "p" * 64,
        "payload": {"queries": ["a", "b", "c"], "operation_ids": ["1", "2", "3"]},
    }

    class SearchTurn(AskTurns):
        def _turn_session(self, db, sid, owner):
            return db.get(KnowledgeSession, sid), None

        def _approved_turn(self, db, current, approval_id, *, publishing):
            assert current.id == "s" and approval_id == "review" and publishing
            reviewed = SimpleNamespace(knowledge_base_ids=None)
            boundary = SimpleNamespace(decision="approved", card=card)
            return reviewed, boundary, {
                "selected": [], "sources": [], "blocks": None, "pins": {},
            }

        def web_search_batch(self, batch):
            [query] = batch
            calls.append(query)
            if query == "b":
                raise OSError("Provider timed out")
            return [(query, [], None)]

    with session_scope(sessions) as db:
        parent = KnowledgeSession(id="s", knowledge_base_id="library")
        db.add(parent)
        db.flush()
        db.add(SessionMessage(
            id="a", session_id="s", role="assistant", content="Review", context_json="{}",
        ))
    service = SearchTurn()
    service.sessions = sessions
    dispatch = service._reviewed_search("s", "a", "review", card)
    first = dispatch(["a", "b"])
    assert calls == ["a", "b"]
    assert dispatch(["a", "b", "c"]) == [*first, ("c", [], None)]
    assert calls == ["a", "b", "c"]
    with sessions() as db:
        saved = json.loads(db.get(SessionMessage, "a").context_json)["search_operations"]
    assert {key: value["status"] for key, value in saved.items()} == {
        "1": "completed", "2": "failed", "3": "completed",
    }
    assert saved["2"]["error"] == "Provider timed out"


def test_scope_generation_and_shutdown_reject_late_brief_publication(sessions):
    service = AskTurns()
    service.sessions = sessions
    before = briefs.Stored()
    reset = briefs.after_scope_cut(before)
    with session_scope(sessions) as db:
        db.add(KnowledgeSession(
            id="s", knowledge_base_id="library", brief_json=briefs.dump(reset),
        ))
    proposal = briefs.Stored(brief=briefs.Brief(goal="Stale"), through="a")
    assert service._save_brief("s", proposal, expect=before).goal == ""
    service.stop_brief_workers()
    assert service._save_brief("s", proposal, expect=reset).goal == ""
    with sessions() as db:
        assert briefs.load(db.get(KnowledgeSession, "s").brief_json) == reset


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_deciding_a_search_for_a_deleted_topic_expires_the_card(tmp_path, sessions, decision):
    turns = AskTurns()
    turns.sessions = sessions
    ctx = ToolContext(
        tmp_path, sessions=sessions, session_id="s", knowledge_base_id="library",
        knowledge_service=turns,
    )
    with session_scope(sessions) as db:
        db.add(KnowledgeBaseRecord(id="library", title="Scope", question="Q", description=""))
        db.add(KnowledgeSession(id="s", knowledge_base_id="library", focus_chapter_id="topic_gone"))
        db.flush()
        db.add(_entry("checkpoint"))
        card = ctx.approval(
            "web_search", "Review", {"queries": ["first"]}, batch_id="call", session=db,
        ).pending_approval
        db.add(SessionMessage(
            id="a", session_id="s", role="assistant", content="Review",
            context_json=json.dumps({
                "pending_approval": card,
                "action_resume": {
                    "head": "a" * 64, "branch_tip": "a", "checkpoint": {"pending_call_id": "call"},
                    "selected": [], "focus": "topic_gone", "sources": [], "blocks": [],
                },
            }),
        ))
    review = ToolApprovalDecisionInput(decision=decision, expected_digest=card["payloadDigest"])
    with pytest.raises(HTTPException) as error:
        decide(ctx, card["id"], review)
    assert error.value.status_code == 409
    with sessions() as db:
        assert db.get(ToolApproval, card["id"]).status == "expired"
        stored = json.loads(db.get(SessionMessage, "a").context_json)
        assert stored["terminal_decision"] and "action_resume" not in stored


def test_resume_keeps_the_cut_owned_only_by_the_approval(sessions):
    service = AskTurns()
    service.sessions = sessions
    messages = [
        SessionMessage(id="u", role="user", content="Old question"),
        SessionMessage(id="a", role="assistant", content="Old reading"),
        SessionMessage(id="q", role="user", content="New question"),
        SessionMessage(
            id="paused", role="assistant", content="Review",
            context_json=json.dumps({
                "pending_approval": {"kind": "web_search"}, "excluded_history": ["u", "a"],
            }),
        ),
    ]
    chat = SimpleNamespace(resolved_capabilities=SimpleNamespace(wire_api="chat"))
    with session_scope(sessions) as db:
        conversation = KnowledgeSession(id="s", knowledge_base_id="library", messages=messages)
        db.add(conversation)
        db.flush()
        replay = _prepare_replay(
            db, "s", messages, chat, "p" * 64, {}, None, resuming=True,
        )
        assert not replay.history and not replay.records
        published = replay.excluded_history(messages[:-2])
        assert published == ["u", "a"]
        messages[-1].context_json = json.dumps({"excluded_history": published})
        shown = service._messages_out(db, "library", messages)
        assert [m.context.excluded_from_context for m in shown] == [True, True, False, False]
        assert shown[1].context.model_dump(by_alias=True)["excludedFromContext"]


def test_uncited_live_pins_gate_both_analysis_and_late_brief_commits(sessions):
    service = KnowledgeService(sessions)
    before = briefs.Stored()
    with session_scope(sessions) as db:
        question = SessionMessage(id="q", role="user", content="Summarize")
        answer = SessionMessage(id="a", role="assistant", content="Private reading")
        db.add(KnowledgeSession(id="s", knowledge_base_id="library", messages=[question, answer]))
        db.flush()
        AskTranscriptStore.append_records(
            db, "s", "original", [
                StoredTranscriptRecord(WireItem("user", question.content), TranscriptDeps(
                    source_ids=frozenset({"removed"}), revisions={"removed": "rev"}, uncited=True,
                )),
                StoredTranscriptRecord(WireItem("assistant", answer.content), TranscriptDeps()),
            ],
            turn_message_id="a", wire_api="chat", profile_digest="p" * 64,
        )
    service.models = SimpleNamespace(for_role=lambda _: (object(), None))
    result, advanced = service._fold_exchange("s")
    assert not advanced and not result.goal
    late = briefs.Stored(brief=briefs.Brief(goal="Ineligible"), through="a")
    assert not service._save_brief("s", late, expect=before, answered=answer).goal
    with sessions() as db:
        assert briefs.load(db.get(KnowledgeSession, "s").brief_json) == before


def test_scope_patch_invalidates_derived_memory_in_the_same_update(sessions):
    service = KnowledgeService(sessions)
    before = briefs.Stored(
        brief=briefs.Brief(goal="Derived", constraints=["Edited"]),
        edited=[briefs.constraint_path("Edited")], through="answer", gaps=["gap"],
    )
    with session_scope(sessions) as db:
        db.add(KnowledgeSession(
            id="s", knowledge_base_id=HOME_SCOPE, brief_json=briefs.dump(before),
            selected_source_ids_json='["old"]',
        ))
    patch = UpdateKnowledgeSessionInput.model_validate({"selectedSourceIds": []})
    service.update_knowledge_session("s", patch)
    service.update_knowledge_session("s", patch)
    with sessions() as db:
        live = db.get(KnowledgeSession, "s")
        assert json.loads(live.selected_source_ids_json) == []
        assert briefs.load(live.brief_json) == briefs.after_scope_cut(before)


def test_empty_cut_keeps_reserved_refs_after_publishing_a_turn_with_no_reads(sessions):
    chat = SimpleNamespace(resolved_capabilities=SimpleNamespace(wire_api="chat"))
    with session_scope(sessions) as db:
        db.add(KnowledgeSession(id="s", knowledge_base_id="library"))
        db.flush()
        AskTranscriptStore.append_records(
            db, "s", "before",
            [
                StoredTranscriptRecord(WireItem("user", "Read"), TranscriptDeps(
                    source_ids=frozenset({"old"}), revisions={"old": "r"}, refs=frozenset({7}),
                )),
                StoredTranscriptRecord(WireItem("assistant", "Answer"), TranscriptDeps()),
            ],
            turn_message_id="old", wire_api="chat", profile_digest="p" * 64,
        )
        cut = _prepare_replay(db, "s", [], chat, "p" * 64, {}, None, resuming=False)
        assert cut.scope_cut and not cut.records and cut.high_water == 7
        reply = _Answer(
            content="New", evidence=[], new_transcript_records=(
                StoredTranscriptRecord(WireItem("user", "Next"), TranscriptDeps()),
                StoredTranscriptRecord(WireItem("assistant", "New"), TranscriptDeps()),
            ),
        )
        answer = SessionMessage(
            id="new", session_id="s", role="assistant", content=reply.content,
            context_json=json.dumps({"high_water": cut.publication_high_water(reply, 0)}),
        )
        db.add(answer)
        cut.publish(db, "s", "new", reply, wire_api="chat", profile_digest="p" * 64)
    with sessions() as db:
        answer = db.get(SessionMessage, "new")
        fresh = _prepare_replay(db, "s", [answer], chat, "p" * 64, {}, None, resuming=False)
        assert fresh.high_water == 7


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_terminal_proposals_never_enter_history_or_the_pool(decision):
    proposal = SessionMessage(
        id="p", role="assistant", content="Save unpublished evidence",
        context_json=json.dumps({"action_resume": {"pool": [{"ref": 9}]}}),
    )
    _save_card(proposal, {"kind": "save_library", "status": decision}, terminal=True)
    assert not _history_messages([proposal])
    assert not _pool_state([proposal])[0]
    assert "action_resume" not in json.loads(proposal.context_json)


@pytest.mark.parametrize("verified", [True, False])
def test_branch_uses_the_original_epoch_or_hides_unverified_exchanges(sessions, verified):
    service = KnowledgeService(sessions)
    with session_scope(sessions) as db:
        db.add(KnowledgeSession(
            id="s", knowledge_base_id=HOME_SCOPE, messages=[
                SessionMessage(id="q", role="user", content="Explain"),
                SessionMessage(
                    id="a", role="assistant", content="From the first reading",
                    context_json=json.dumps({"transcript_epoch": "old", "high_water": 7}),
                ),
            ],
        ))
        db.flush()
        if verified:
            AskTranscriptStore.append_records(
                db, "s", "old", [
                    StoredTranscriptRecord(WireItem("user", "Explain"), TranscriptDeps(
                        source_ids=frozenset({"private"}), revisions={"private": "r"},
                    )),
                    StoredTranscriptRecord(WireItem("assistant", "First"), TranscriptDeps()),
                ],
                turn_message_id="a", wire_api="chat", profile_digest="p" * 64,
            )
        AskTranscriptStore.append_records(
            db, "s", "latest", [WireItem("user", "Sibling"), WireItem("assistant", "Second")],
            turn_message_id="later", wire_api="chat", profile_digest="q" * 64,
        )
    branch = service.branch_knowledge_session("s", "a")
    assert len(branch.messages) == 2
    assert all(m.context.excluded_from_context is not verified for m in branch.messages)
    with sessions() as db:
        prefix = AskTranscriptStore.load_epoch(db, branch.id)
        if verified:
            assert len(prefix) == 2 and prefix[0].deps.revisions == {"private": "r"}
            assert prefix[-1].turn_message_id == "a"
        else:
            assert not prefix
        [tip] = db.scalars(select(SessionMessage).where(
            SessionMessage.session_id == branch.id, SessionMessage.role == "assistant",
        ))
        assert json.loads(tip.context_json)["high_water"] == 7


def test_compaction_after_an_abandoned_card_uses_the_last_closed_exchange(sessions):
    chat = SimpleNamespace(resolved_capabilities=SimpleNamespace(wire_api="chat"))
    with session_scope(sessions) as db:
        db.add(KnowledgeSession(id="s", knowledge_base_id="library"))
        db.flush()
        AskTranscriptStore.append_records(
            db, "s", "pending", [
                WireItem("user", "Question"), WireItem("assistant", "Published"),
                WireItem("user", "Look this up"), WireItem(
                    "assistant", calls=(StepCall("c", "search_web", "{}", {}),),
                ),
            ],
            wire_api="chat", profile_digest="p" * 64,
        )
        draft = _prepare_replay(db, "s", [], chat, "p" * 64, {}, None, resuming=False)
        assert [row.item.content for row in draft.records] == ["Question", "Published"]
        snapshot = build_compaction_item(
            "", [], [("Question", "Published")], surviving_refs=[], covered_message_id="first",
        )
        compacted = _Answer(
            content="New", evidence=[], epoch_id="after",
            new_transcript_records=(
                StoredTranscriptRecord(snapshot, TranscriptDeps(), event_type="compaction"),
                StoredTranscriptRecord(WireItem("user", "Next"), TranscriptDeps()),
                StoredTranscriptRecord(WireItem("assistant", "New"), TranscriptDeps()),
            ),
        )
        draft.publish(db, "s", "next", compacted, wire_api="chat", profile_digest="p" * 64)
    with sessions() as db:
        assert AskTranscriptStore.load_epoch(db, "s")[-1].item.content == "New"
        assert len(AskTranscriptStore.load_epoch(db, "s", epoch_id="pending")) == 4


def test_fix_target_reports_the_scope_cut_before_generic_validation():
    hidden = SessionMessage(id="a", role="assistant", content="Out of scope")
    latest = SessionMessage(
        role="assistant", context_json=json.dumps({"excluded_history": ["a"]}),
    )
    with pytest.raises(SessionConflict) as error:
        _fix_target("a", [hidden, latest])
    assert str(error.value) == (
        "This answer depends on a source no longer in scope. Re-select it to repair."
    )
