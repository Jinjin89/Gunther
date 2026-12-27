import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, inspect, select, text

from gunther import key_result_origins
from gunther.actions_store import (
    ActionsStore,
    canonical_digest,
    compute_upstream_stale,
    is_derived_source,
    parse_source_origin,
)
from gunther.database import Base, create_database_engine, create_session_factory
from gunther.knowledge_index import KnowledgeIndex
from gunther.library_folders import LibraryFolders
from gunther.migrations import MIGRATIONS, run_migrations
from gunther.models import (
    Artifact,
    Asset,
    ContentBlock,
    KeyResultJob,
    KnowledgeBaseRecord,
    KnowledgeBaseSource,
    KnowledgeSession,
    SessionMessage,
    Source,
    SourceIndexHead,
    SourceRevision,
    TopicNode,
    TopicSourceLink,
    utc_now,
)
from gunther.outputs import document_units, section_hash
from gunther.schemas import (
    ConversationCitationOut,
    ConversationContextOut,
    CreateSessionMessageInput,
    SourceSummaryOut,
    ToolApprovalDecisionInput,
)
from gunther.source_api import _with_origins


@pytest.fixture
def sessions(tmp_path):
    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}")
    try:
        run_migrations(engine, Base.metadata)
        yield create_session_factory(engine)
    finally:
        engine.dispose()


def test_migration_36_upgrades_existing_sources_and_is_idempotent(tmp_path):
    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'previous.sqlite'}")
    tables = {
        "tool_runs", "tool_approvals", "approved_package_locks", "authorized_folders",
        "registered_commands", "mcp_servers",
    }
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:35])
        with engine.begin() as conn:
            for table in tables:
                Base.metadata.tables[table].drop(conn)
            conn.exec_driver_sql("ALTER TABLE sources DROP COLUMN origin_json")
            conn.exec_driver_sql(
                "INSERT INTO sources (id,title,kind,content,content_hash,created_at) "
                "VALUES ('prior','Prior','paper','Text','hash',CURRENT_TIMESTAMP)"
            )
        history = run_migrations(engine, Base.metadata)
        assert (history[35].version, history[35].name) == (36, "actions_v2_tables")
        assert tables.issubset(inspect(engine).get_table_names())
        with engine.begin() as conn:
            MIGRATIONS[35].upgrade(conn, Base.metadata)
            prior = conn.exec_driver_sql("SELECT id,origin_json FROM sources").one()
            assert prior == ("prior", None)
    finally:
        engine.dispose()


def test_migration_37_widens_save_origin_and_preserves_existing_receipts(tmp_path):
    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'v36.sqlite'}")
    store = ActionsStore()
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:36])
        with engine.begin() as conn:
            ddl = conn.exec_driver_sql(
                "SELECT sql FROM sqlite_schema WHERE type='table' AND name='tool_runs'"
            ).scalar_one()
            Base.metadata.tables["tool_runs"].drop(conn)
            old = ddl.replace(",'save'", "")
            assert old != ddl
            conn.exec_driver_sql(old)
            for index in Base.metadata.tables["tool_runs"].indexes:
                index.create(conn)
        sessions = create_session_factory(engine)
        with sessions.begin() as session:
            prior = store.create_run(
                session, tool_name="run_python", origin_kind="python", receipt={"data": "kept"},
            )
        run_migrations(engine, Base.metadata)
        with engine.begin() as conn:
            MIGRATIONS[36].upgrade(conn, Base.metadata)
            indexes = inspect(conn).get_indexes("tool_runs")
            assert "ix_tool_runs_session_created" in {index["name"] for index in indexes}
        with sessions.begin() as session:
            assert json.loads(store.get_run(session, prior.id).receipt_json) == {"data": "kept"}
            saved = store.create_run(session, tool_name="library.save", origin_kind="save")
            assert saved.origin_kind == "save"
    finally:
        engine.dispose()


def _approval(session, **kwargs):
    return ActionsStore().create_approval(
        session, session_id="chat", knowledge_base_id="base", run_id=None,
        kind="packages_lookup", title="Review packages", summary="Look up these names?",
        payload={"names": ["a", "b"], "args": {"source": "café"}}, **kwargs,
    )


def test_approval_checks_digest_payload_and_single_use_across_sessions(sessions):
    store = ActionsStore()
    payload = {"args": {"source": "café"}, "names": ["a", "b"]}
    digest = canonical_digest(payload)
    assert digest == hashlib.sha256(
        '{"args":{"source":"café"},"names":["a","b"]}'.encode()
    ).hexdigest()
    with sessions.begin() as session:
        card = _approval(session)
        assert card.payload_digest == digest
        assert store.list_pending_approvals(session, session_id="chat") == [card]
        assert store.list_pending_approvals(session, session_id="different") == []
        with pytest.raises(ValueError):
            store.consume_approval(session, card.id, expected_digest="0" * 64, decision="approved")
        assert card.status == "pending"
    with sessions() as stale:
        cached = store.get_approval(stale, card.id)
        assert cached.status == "pending"
        with sessions.begin() as other:
            resolved = store.consume_approval(
                other, card.id, expected_digest=digest, decision="approved",
            )
            assert resolved.status == "approved" and resolved.resolved_at
        with pytest.raises(ValueError):
            store.consume_approval(stale, card.id, expected_digest=digest, decision="rejected")
    with sessions.begin() as session:
        assert store.get_approval(session, card.id).status == "approved"
        assert not store.list_pending_approvals(session)
        tampered = _approval(session)
        tampered.payload_json = '{"names":["changed"]}'
        with pytest.raises(ValueError):
            store.consume_approval(
                session, tampered.id, expected_digest=digest, decision="approved",
            )
        tampered.payload_digest = "1" * 64
        with pytest.raises(ValueError):
            store.consume_approval(
                session, tampered.id, expected_digest=canonical_digest({"names": ["changed"]}),
                decision="approved",
            )
        rejected = store.consume_approval(
            session, _approval(session).id, expected_digest=digest, decision="rejected",
        )
        assert rejected.status == "rejected"
        with pytest.raises(LookupError):
            store.consume_approval(session, "missing", expected_digest=digest, decision="approved")


def test_runs_retain_receipts_after_session_deletion(sessions):
    store = ActionsStore()
    with sessions.begin() as session:
        chat = KnowledgeSession(id="chat", knowledge_base_id="base")
        session.add(chat)
        session.flush()
        run = store.create_run(
            session, session_id=chat.id, tool_name="write", origin_kind="mcp",
            input_manifest=[{"sourceId": "a"}], args_json='{"x":1}',
        )
        assert run.status == "running"
        assert json.loads(run.args_json) == {"x": 1}
        assert json.loads(run.input_manifest_json) == [{"sourceId": "a"}]
        store.update_run(session, run.id, status="uncertain", receipt={"reason": "timeout"})
        assert run.finished_at
        assert store.list_session_runs(session, chat.id) == [run]
        assert store.list_session_runs(session, "other") == []
        session.delete(chat)
    with sessions() as session:
        stored = store.get_run(session, run.id)
        assert stored.session_id is None and stored.status == "uncertain"
        assert json.loads(stored.receipt_json) == {"reason": "timeout"}
        with pytest.raises(LookupError):
            store.update_run(session, "missing", status="stopped")


def test_managed_actions_and_immutable_lock(sessions):
    store = ActionsStore()
    with sessions.begin() as session:
        params = dict(
            target_platform="linux", python_version="3.12", packages=["a"], lock_text="a==1",
            lock_hash=canonical_digest("a==1"), wheel_hashes={"wheel": "hash"},
        )
        record = store.record_approved_lock(session, **params)
        assert store.record_approved_lock(session, **params) == record
        assert store.list_approved_locks(session) == [record]
        with pytest.raises(ValueError):
            store.record_approved_lock(session, **{**params, "lock_text": "a==2"})
        folder = store.add_folder(session, alias="data", root_path="/data")
        command = store.add_command(
            session, name="tool", description="Read a file", executable_path="/bin/tool",
            executable_sha256="a" * 64, argv_template=[{"type": "input_file"}],
        )
        server = store.upsert_mcp_server(
            session, name="local", transport="stdio", command=["server"], env_keys=["LANG"],
            policy={"readonly": True},
        )
        assert not server.enabled
        store.upsert_mcp_server(session, id=server.id, enabled=True)
    with sessions.begin() as session:
        assert store.list_folders(session)[0].read_only
        [stored_command] = store.list_commands(session)
        assert json.loads(stored_command.argv_template_json) == [{"type": "input_file"}]
        [stored_server] = store.list_mcp_servers(session)
        assert stored_server.enabled and json.loads(stored_server.env_keys_json) == ["LANG"]
        assert json.loads(stored_server.policy_json) == {"readonly": True}
        assert store.delete_folder(session, folder.id)
        assert store.delete_command(session, command.id)
        assert store.delete_mcp_server(session, server.id)
        assert not store.delete_folder(session, folder.id)
        assert not store.list_commands(session) and not store.list_mcp_servers(session)


def _library(session, sessions):
    session.add(KnowledgeBaseRecord(id="base", title="A library", question="Why?", description=""))
    paper = Source(id="paper", title="Original", kind="paper", content="Data.", content_hash="h")
    session.add(paper)
    session.flush()
    session.add(TopicNode(id="section", knowledge_base_id="base", title="Figures"))
    KnowledgeIndex(sessions).add_source(session, paper)
    return paper


def _save(
    session, file: Path, batch="batch", section="section", knowledge_base_id="base", **kwargs,
):
    head = session.get(SourceIndexHead, "paper")
    return ActionsStore().save_derived_source(
        session, knowledge_base_id=knowledge_base_id, section_id=section, file_path=file,
        title="Computed",
        content_md="Derived measurement", media_type="text/csv", batch_id=batch,
        origin={"runId": "run", "codeHash": "recipe", "lockHash": "lock", "inputs": [{
            "sourceId": "paper", "revisionId": head.revision_id, "contentHash": "h",
        }]}, **kwargs,
    )


def test_derivation_is_searchable_pinned_exported_and_reversible(sessions, tmp_path):
    file = tmp_path / "result.csv"
    file.write_bytes(b"value\n5\n")
    with sessions.begin() as session:
        paper = _library(session, sessions)
        assert not is_derived_source(paper)
        result = _save(session, file)
        second = _save(session, file, batch="other")
        assert second.id != result.id and second.asset_id == result.asset_id
        asset = session.get(Asset, result.asset_id)
        assert asset.content_hash == hashlib.sha256(file.read_bytes()).hexdigest()
        assert session.scalar(select(func.count()).select_from(Asset)) == 1
        assert is_derived_source(result) and not compute_upstream_stale(session, result)
        origin = parse_source_origin(result)
        assert origin["kind"] == "tool_run" and origin["batchId"] == "batch"
        assert origin["codeHash"] == "recipe" and origin["lockHash"] == "lock"
        head = session.get(SourceIndexHead, result.id)
        assert session.get(SourceRevision, head.revision_id).source_id == result.id
        block = session.scalar(select(ContentBlock).filter_by(revision_id=head.revision_id))
        assert block.content == result.content
        assert session.scalar(
            text("SELECT count(*) FROM knowledge_fts WHERE block_id=:block"), {"block": block.id},
        ) == 1
        assert session.scalar(
            select(KnowledgeBaseSource.knowledge_base_id).filter_by(source_id=result.id)
        ) == "base"
        assert session.scalar(
            select(TopicSourceLink.topic_id).filter_by(source_id=result.id)
        ) == "section"

    file.write_bytes(b"changed")
    managed = tmp_path / "assets"
    assert (managed / asset.relative_path).read_bytes() == b"value\n5\n"
    root = tmp_path / "Library"
    root.mkdir()
    LibraryFolders(sessions, root, assets_dir=managed, recordings_dir=tmp_path / "audio").sync()
    exported = [json.loads(path.read_text()) for path in root.rglob("source.json")]
    card = next(card for card in exported if card["id"] == result.id)
    assert card["origin"] == origin and card["derived"] is True
    assert "derived" not in next(card for card in exported if card["id"] == paper.id)
    with sessions.begin() as session:
        live = session.get(Source, paper.id)
        live.content_hash = "changed"
        assert compute_upstream_stale(session, result)
        live.content_hash = "h"
        live.trashed_at = utc_now()
        assert compute_upstream_stale(session, result)
        live.trashed_at = None
        assert not compute_upstream_stale(session, result)
        live.content = "New edition."
        KnowledgeIndex(sessions).add_source(session, live)
        assert compute_upstream_stale(session, result)
        store = ActionsStore()
        assert store.undo_batch(session, "batch") == {"undoneSources": 1, "undonePlacements": 0}
        assert session.get(Source, result.id).trashed_at
        assert session.get(Source, second.id).trashed_at is None and live.trashed_at is None
        assert store.undo_batch(session, "batch")["undoneSources"] == 0
        with pytest.raises(ValueError):
            store.undo_batch(session, "")


@pytest.mark.parametrize("destination", ["@home", None])
def test_inbox_save_is_unfiled_and_undo_respects_later_filing(sessions, tmp_path, destination):
    file = tmp_path / "result.csv"
    file.write_text("value\n5\n")
    with sessions.begin() as session:
        _library(session, sessions)
        source = _save(session, file, section=None, knowledge_base_id=destination)
        assert not session.scalar(select(KnowledgeBaseSource).filter_by(source_id=source.id))
        assert not session.scalar(select(TopicSourceLink).filter_by(source_id=source.id))
        session.add(KnowledgeBaseSource(
            id="new-filing", knowledge_base_id="base", source_id=source.id,
        ))
        result = ActionsStore().undo_batch(session, "batch")
        assert result == {"undoneSources": 0, "undonePlacements": 0}
        assert source.trashed_at is None and session.get(KnowledgeBaseSource, "new-filing")


@pytest.mark.parametrize("change", ["hash", "revision", "refreshed", "section", "moved"])
def test_undo_skips_changed_or_refiled_derived_sources(sessions, tmp_path, change):
    file = tmp_path / "result.csv"
    file.write_text("value\n5\n")
    with sessions.begin() as session:
        _library(session, sessions)
        source = _save(session, file)
        if change == "hash":
            source.content_hash = "new-hash"
        elif change == "revision":
            source.content = "Revised reading"
            KnowledgeIndex(sessions).add_source(session, source)
        elif change == "refreshed":
            origin = parse_source_origin(source)
            origin.pop("batchState")
            origin["runId"] = "new-run"
            source.origin_json = json.dumps(origin)
        else:
            session.delete(session.scalar(select(TopicSourceLink).filter_by(source_id=source.id)))
            if change == "moved":
                session.add(KnowledgeBaseRecord(
                    id="other", title="Library", question="Why?", description="",
                ))
                member = session.scalar(select(KnowledgeBaseSource).filter_by(source_id=source.id))
                member.knowledge_base_id = "other"
        result = ActionsStore().undo_batch(session, "batch")
        assert result == {"undoneSources": 0, "undonePlacements": 0}
        assert source.trashed_at is None
        assert session.scalar(select(KnowledgeBaseSource).filter_by(source_id=source.id))


def test_undo_unfiles_only_the_batch_membership_if_another_library_uses_source(sessions, tmp_path):
    file = tmp_path / "result.csv"
    file.write_text("value\n5\n")
    with sessions.begin() as session:
        _library(session, sessions)
        source = _save(session, file)
        session.add(KnowledgeBaseRecord(id="other", title="Library", question="?", description=""))
        session.add(KnowledgeBaseSource(
            id="added", knowledge_base_id="other", source_id=source.id,
        ))
        result = ActionsStore().undo_batch(session, "batch")
        assert result == {"undoneSources": 0, "undonePlacements": 1}
        assert source.trashed_at is None
        assert session.scalars(
            select(KnowledgeBaseSource.id).filter_by(source_id=source.id)
        ).all() == ["added"]
        assert not session.scalar(select(TopicSourceLink).filter_by(source_id=source.id))
        assert ActionsStore().undo_batch(session, "batch")["undonePlacements"] == 0


def test_source_list_uses_one_query_for_all_upstream_pins(sessions, tmp_path):
    file = tmp_path / "result.csv"
    file.write_text("value\n5\n")
    with sessions.begin() as session:
        paper = _library(session, sessions)
        first = _save(session, file)
        second = _save(session, file, batch="second")
        origin = parse_source_origin(second)
        origin["inputs"].append({"source_id": "missing", "content_hash": "old"})
        second.origin_json = json.dumps(origin)
        engine = session.get_bind()
    summaries = [
        SourceSummaryOut(
            id=source.id, title=source.title, kind=source.kind, created_at="today",
            assertion_count=0, entity_count=0,
        )
        for source in (first, second, paper, first)
    ]
    queries = []

    def count_reads(_conn, _cursor, statement, *_args):
        if "source_index_heads" in statement:
            queries.append(statement)

    service = SimpleNamespace(sessions=sessions)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(knowledge_service=service)))
    event.listen(engine, "before_cursor_execute", count_reads)
    try:
        entries = _with_origins(request, summaries)
    finally:
        event.remove(engine, "before_cursor_execute", count_reads)
    assert [row.upstream_stale for row in entries] == [False, True, False, False]
    assert [row.is_derived for row in entries] == [True, True, False, True]
    assert len(queries) == 1


def test_failed_batch_rolls_back_database_and_new_files(sessions, tmp_path):
    file = tmp_path / "result.csv"
    file.write_text("value\n5\n")
    with sessions.begin() as session:
        _library(session, sessions)
    with pytest.raises(LookupError), sessions.begin() as session:
        _save(session, file)
        _save(session, file, section="outside")
    with sessions() as session:
        assert not session.scalar(select(Asset))
        assert not session.scalar(select(Source).where(Source.origin_json.is_not(None)))
        assert not session.scalar(select(TopicSourceLink))
    assert not any(path.is_file() for path in (tmp_path / "assets").rglob("*"))


def _citation(source_id, ref, kind="library"):
    return ConversationCitationOut(
        id=f"citation-{ref}", ref=ref, source_id=source_id, source_title="Reference",
        kind=kind, quote="Passage.", locator="Page 1", status="provisional", confidence=1.0,
        run_id="run" if kind == "run" else None,
    )


def test_saved_web_pages_remain_eligible_for_key_results(sessions):
    with sessions.begin() as session:
        page = _library(session, sessions)
        page.origin_json = json.dumps({"kind": "web", "runId": "ingest"})
        citation = _citation(page.id, 1)
        answer = "The page describes the method [1]."
        message = SessionMessage(
            id="answer", role="assistant", content=answer,
            citations_json=json.dumps([citation.model_dump(by_alias=True)]),
            context_json=json.dumps({"coverage": {
                "status": "complete", "answerHash": hashlib.sha256(answer.encode()).hexdigest(),
                "claims": [{"text": answer, "refs": [1], "verdict": "supported"}],
            }}),
        )
        [claim] = key_result_origins._answer_claims(session, message, answer)
        assert claim.citations == (citation,)
        page.origin_json = "invalid"
        assert not key_result_origins._derived_source_ids(session, [citation])


@pytest.mark.parametrize("excluded", ["run", "web", "derived", "missing"])
def test_mixed_claims_never_become_paper_results(sessions, excluded):
    with sessions.begin() as session:
        _library(session, sessions)
        session.add(Source(
            id="derived", title="Derived", kind="file", content="Computed", content_hash="value",
            origin_json=json.dumps({"kind": "tool_run", "runId": "run"}),
        ))
        citations = [_citation("paper", 1)]
        if excluded != "missing":
            citations.append(
                _citation("derived", 5) if excluded == "derived" else _citation("", 5, excluded)
            )
        saved = json.dumps([citation.model_dump(by_alias=True) for citation in citations])
        answer = "A computed value [1][5]."
        mixed = {"text": answer, "refs": [1, 5], "verdict": "supported"}
        clean = {"text": "The paper describes a method [1].", "refs": [1], "verdict": "supported"}
        coverage = {
            "status": "complete", "answerHash": hashlib.sha256(answer.encode()).hexdigest(),
            "claims": [mixed],
        }
        message = SessionMessage(
            id="answer", role="assistant", content=answer, citations_json=saved,
            context_json=json.dumps({"coverage": coverage}),
        )
        key_result_origins.enqueue_answer(session, "base", message)
        assert not session.scalar(select(KeyResultJob))
        assert not key_result_origins._answer_claims(session, message, answer)
        # Older saved answers use display order rather than conversation pool numbers.
        assert not key_result_origins._answer_claims(session, message, "A computed value [1][2].")
        coverage["claims"].append(clean)
        message.context_json = json.dumps({"coverage": coverage})
        [accepted] = key_result_origins._answer_claims(session, message, answer)
        assert accepted.citations == (citations[0],)

        artifact = Artifact(
            id="output", knowledge_base_id="base", origin="build", kind="report",
            content="## Results\n" + answer, citations_json=saved,
        )
        [unit] = document_units(artifact.content, artifact.kind)
        verdicts = {"mixed": {**mixed, "stage": "checker"}}
        records = {section_hash(unit): {"verdicts": verdicts}}
        key_result_origins.enqueue_output(session, artifact, records)
        assert not session.scalar(select(KeyResultJob))
        verdicts["clean"] = {**clean, "stage": "checker"}
        assert key_result_origins._output_claims(session, artifact, records) == [accepted]


def test_action_contracts_use_camel_case_and_preserve_legacy_defaults():
    legacy = CreateSessionMessageInput(content="Explain.")
    assert not legacy.use_tools
    assert not legacy.attached_folder_ids and not legacy.enabled_mcp_server_ids
    current = CreateSessionMessageInput.model_validate({
        "content": "Explain.", "useTools": True, "attachedFolderIds": ["f"],
        "enabledMcpServerIds": ["s"],
    })
    assert current.use_tools and current.attached_folder_ids == ["f"]
    assert current.enabled_mcp_server_ids == ["s"]
    citation = _citation("", 2, "run")
    citation.tool_name = "run_python"
    citation.epistemic_label = "Computed"
    wire = citation.model_dump(by_alias=True)
    assert (wire["kind"], wire["runId"], wire["toolName"], wire["epistemicLabel"]) == (
        "run", "run", "run_python", "Computed",
    )
    context = ConversationContextOut(
        tools_enabled=True, tool_runs=[{"id": "run"}], deliverables=[{"name": "figure.png"}],
        pending_approval={"id": "approval"},
    ).model_dump(by_alias=True)
    assert context["toolsEnabled"] and context["pendingApproval"]["id"] == "approval"
    assert context["toolRuns"][0]["id"] == "run"
    summary = SourceSummaryOut(
        id="a", kind="paper", title="A", entity_count=0, assertion_count=0, created_at="today",
    ).model_dump(by_alias=True)
    assert summary["origin"] is None and not summary["isDerived"] and not summary["upstreamStale"]
    assert ToolApprovalDecisionInput.model_validate({
        "decision": "approve", "expectedDigest": "a" * 64,
    }).expected_digest == "a" * 64


def test_derived_file_cannot_change_after_review_and_rollback_preserves_shared_blob(
    sessions, tmp_path,
):
    file = tmp_path / "result.csv"
    file.write_bytes(b"a,b\n1,2\n")
    with sessions.begin() as session:
        _library(session, sessions)
        saved = _save(session, file)
        asset = session.get(Asset, saved.asset_id)
    managed = tmp_path / "assets" / asset.relative_path
    with sessions() as session:
        _save(session, file, batch="another")
        session.rollback()
        assert managed.read_bytes() == file.read_bytes()
        file.write_bytes(b"a,b\n3,4\n")
        with pytest.raises(ValueError, match="approved file"):
            ActionsStore().save_derived_source(
                session, knowledge_base_id="base", title="Changed", file_path=file,
                media_type="text/csv", content_md="Data", origin=parse_source_origin(saved),
            )
        assert session.scalar(select(func.count()).select_from(Asset)) == 1
        _save(session, file, batch="abandoned")
        # Closing a session without a commit should also discard its staged copy.
    stored = (tmp_path / "assets").rglob("*")
    assert [path for path in stored if path.is_file()] == [managed]


def test_source_endpoints_expose_live_derivation_and_serve_the_managed_copy(tmp_path):
    from test_security import TOKEN, make_client

    headers = {"X-Gunther-Token": TOKEN}
    with make_client(tmp_path) as client:
        sessions = client.app.state.knowledge_service.sessions
        file = tmp_path / "figure.csv"
        file.write_bytes(b"column\n1\n")
        with sessions.begin() as session:
            _library(session, sessions)
            saved = _save(session, file)
        file.unlink()
        for endpoint in ("/api/sources", "/api/knowledge-bases/base/sources"):
            rows = client.get(endpoint, headers=headers).raise_for_status().json()
            entry = next(row for row in rows if row["id"] == saved.id)
            assert entry["isDerived"] and not entry["upstreamStale"]
            assert entry["origin"] == parse_source_origin(saved)
        with sessions.begin() as session:
            session.get(Source, "paper").trashed_at = utc_now()
        card = client.get(f"/api/sources/{saved.id}", headers=headers).raise_for_status().json()
        assert card["isDerived"] and card["upstreamStale"]
        assert client.get(card["asset"]["downloadUrl"], headers=headers).content == b"column\n1\n"


def test_staged_pdf_publication_keeps_the_pdf_limit_only_for_pdfs(sessions, tmp_path):
    from gunther.actions_store import _store_asset
    from gunther.asset_service import MAX_PDF_INPUT_BYTES
    from gunther.tools.staging import SNAPSHOT_BYTES

    file = tmp_path / "staged.pdf"
    with file.open("wb") as stream:
        stream.write(b"%PDF-1.7\n")
        stream.truncate(SNAPSHOT_BYTES + 1)
    with sessions.begin() as session:
        with pytest.raises(ValueError, match="byte limit"):
            _store_asset(session, file, "text/plain", None)
        expected = hashlib.sha256(file.read_bytes()).hexdigest()
        asset = _store_asset(session, file, "application/pdf", None, expected_hash=expected)
        assert asset.size_bytes == SNAPSHOT_BYTES + 1 and asset.content_hash == expected
        assert (tmp_path / "assets" / asset.relative_path).stat().st_size == asset.size_bytes
        with file.open("ab") as stream:
            stream.truncate(MAX_PDF_INPUT_BYTES + 1)
        with pytest.raises(ValueError, match="byte limit"):
            _store_asset(session, file, "application/pdf", None)
