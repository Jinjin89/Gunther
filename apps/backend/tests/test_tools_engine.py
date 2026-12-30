"""Offline integration tests for reviewed and replayable Actions."""

import csv
import hashlib
import json
import os
import stat
import sys
import threading
import venv
from contextlib import contextmanager, nullcontext
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile, ZipInfo

import pytest
from fastapi import HTTPException
from PIL import Image, PngImagePlugin
from sqlalchemy import select
from test_web_capture import FakeResolver, ScriptedFetcher, html_response, make_client

from gunther import actions_runtime
from gunther.actions_api import check_server, decide, register_server, undo
from gunther.actions_runtime import (
    ResolvedPackagePlan,
    RunnerOutcome,
    RuntimeManager,
    RuntimeStatus,
)
from gunther.actions_store import ActionsStore, canonical_digest
from gunther.asset_service import AssetService
from gunther.database import Base, create_database_engine, create_session_factory, session_scope
from gunther.migrations import run_migrations
from gunther.models import (
    Asset,
    ContentBlock,
    KnowledgeBaseRecord,
    KnowledgeBaseSource,
    KnowledgeSession,
    ProcessingJob,
    RegisteredCommand,
    SessionMessage,
    Source,
    SourceIndexHead,
    SourceRevision,
    ToolApproval,
    ToolRun,
    TopicNode,
    TopicSourceLink,
)
from gunther.schemas import McpServerInput, ToolApprovalDecisionInput, ToolDeliverableOut
from gunther.service import KnowledgeService
from gunther.service_records import HOME_SCOPE
from gunther.tools import python_tool, staging
from gunther.tools.commands_tool import register_command
from gunther.tools.deliverables import FORMULA_NOTICE, inspect_deliverable
from gunther.tools.folders_tool import stage_folder_export, validate_authorized_folder
from gunther.tools.mcp_client import McpClient, reconcile_abandoned_intents
from gunther.tools.organize_tool import propose_organize
from gunther.tools.python_tool import (
    propose_save,
    rerun_tool_run,
    run_python_step,
    write_file,
)
from gunther.tools.registry import (
    Reach,
    ToolCall,
    ToolContext,
    approved_result,
    build_tool_registry,
    check_schema_limits,
)
from gunther.tools.staging import stage_folder_inputs, stage_library_inputs
from gunther.web_capture import (
    PublicWebUrlPolicy,
    WebCaptureValidationError,
    WebFetchResponse,
    publish_staged_web_page,
    stage_web_page,
)


@pytest.fixture
def ctx(tmp_path):
    engine = create_database_engine(f"sqlite+pysqlite:///{tmp_path / 'tools.db'}")
    run_migrations(engine, Base.metadata)
    sessions = create_session_factory(engine)
    assets = SimpleNamespace(assets_dir=tmp_path / "private" / "assets", sessions=sessions)
    yield ToolContext(
        work_root=tmp_path / "staged",
        sessions=sessions,
        knowledge_service=KnowledgeService(sessions),
        asset_service=assets,
        store=ActionsStore(),
        runtime=RuntimeManager(runtime_dir=tmp_path / "runtime"),
        policy=PublicWebUrlPolicy(FakeResolver()),
    )
    engine.dispose()


def _approve(ctx, card, *, decision="approve"):
    assert canonical_digest(card["payload"]) == card["payloadDigest"]
    return decide(
        ctx,
        card["id"],
        ToolApprovalDecisionInput(
            expected_digest=card["payloadDigest"],
            decision=decision,
        ),
    )


def _resume(ctx, card):
    decision = _approve(ctx, card)
    assert decision["status"] == "approved" and "receipt" not in decision
    with ctx.sessions() as db:
        assert db.get(ToolRun, card["runId"]).status == "paused"
    return approved_result(ctx, card)


@pytest.mark.parametrize("media", ["text/csv", "application/json", "text/tab-separated-values"])
def test_web_types(media):
    url = "https://example.org/data"
    fetcher = ScriptedFetcher({url: WebFetchResponse(200, {"Content-Type": media}, b'{"x":1}')})
    policy = PublicWebUrlPolicy(FakeResolver())
    assert stage_web_page(url, policy, fetcher).extracted_text == '{"x":1}'
    with pytest.raises(WebCaptureValidationError):
        stage_web_page(url, policy, fetcher, allow_data_types=False)


def test_publish_exact_staged_bytes_without_network(tmp_path):
    url, final = "https://example.org/start", "https://example.org/research"
    data = b"<html><head><title>Title</title></head><body>Read once.</body></html>"
    fetcher = ScriptedFetcher(
        {
            url: html_response(b"", status=302, headers={"Location": final}),
            final: html_response(data),
        }
    )
    page = stage_web_page(url, PublicWebUrlPolicy(FakeResolver()), fetcher)
    assert page.url_chain == (url, final)
    fetcher.script.clear()
    with make_client(tmp_path, fetcher, processing_worker_enabled=False) as client:
        service = client.app.state.knowledge_service
        assets = AssetService(service.sessions, client.app.state.settings.assets_dir, service)
        with session_scope(service.sessions) as session:
            out = publish_staged_web_page(
                session, service, assets, page, client_capture_id="receipt-123"
            )
        with session_scope(service.sessions) as session:
            again = publish_staged_web_page(
                session, service, assets, page, client_capture_id="receipt-123"
            )
        assert again.idempotent_replay and again.reused
        with session_scope(service.sessions) as session:
            assert session.scalar(select(ProcessingJob).where(
                ProcessingJob.source_id == out.import_result.source.id,
                ProcessingJob.kind == "extract_assertions",
            ))
        assert out.snapshot.content_hash == hashlib.sha256(data).hexdigest()
        assert assets.download(out.asset.id)[0].read_bytes() == data
    assert len(fetcher.calls) == 2


def test_registry_validates_and_pauses_synthesized_links(ctx):
    url, other = "https://example.org/allowed", "https://example.org/other"
    ctx.given_urls = {url}
    ctx.use_web = True
    ctx.fetcher = ScriptedFetcher(
        {url: html_response(b"<p>Given</p>"), other: html_response(b"<p>Approved</p>")}
    )
    registry = build_tool_registry(ctx)
    assert registry.call(ToolCall("web.fetch", {"url": url, "unknown": 1})).error
    result = registry.call(ToolCall("web.fetch", {"url": url}))
    assert result.evidence[0].kind == "web"
    assert ctx.tainted_by_external
    assert registry.call(ToolCall("web.fetch", {"url": url})).pending_approval
    assert (ctx.work_root / result.receipt["path"]).read_bytes() == b"<p>Given</p>"
    card = registry.call(ToolCall("web.fetch", {"url": other})).pending_approval
    assert card["kind"] == "web_url" and len(ctx.fetcher.calls) == 1
    assert card["resolved_at"] is card["resolvedAt"] is None
    with pytest.raises(ValueError, match="digest"):
        decide(
            ctx, card["id"], ToolApprovalDecisionInput(expected_digest="0" * 64, decision="approve")
        )
    resolved = _approve(ctx, card)
    assert len(ctx.fetcher.calls) == 1 and resolved["status"] == "approved"
    assert resolved["resolved_at"] == resolved["resolvedAt"]
    with ctx.sessions() as db:
        stored = db.get(ToolApproval, card["id"])
        assert datetime.fromisoformat(resolved["resolved_at"]) == stored.resolved_at
    assert approved_result(ctx, card).evidence[0].url == other
    assert approved_result(ctx, card).evidence[0].url == other
    with pytest.raises(ValueError, match="pending"):
        _approve(ctx, card)
    assert len(ctx.fetcher.calls) == 2


def _xlsx(path, *, macro=False, external=False, formula="SUM(A1:A1)", year=2020):
    with ZipFile(path, "w") as file:
        file.writestr(
            "xl/workbook.xml", '<workbook><sheets><sheet name="Data"/></sheets></workbook>'
        )
        file.writestr(
            ZipInfo("xl/worksheets/sheet1.xml", (year, 1, 1, 0, 0, 0)),
            f'<worksheet><sheetData><row r="1"><c r="A1"><v>23</v></c>'
            f'<c r="B1"><f>{formula}</f><v>23</v></c></row></sheetData></worksheet>',
        )
        if macro:
            file.writestr("xl/vbaProject.bin", b"macro")
        if external:
            file.writestr(
                "xl/_rels/worksheet.rels",
                '<Relationships><Relationship TargetMode="External"/></Relationships>',
            )


def _inspect(path, folder="clean"):
    return inspect_deliverable(path, export_dir=path.parent / folder, run_id="run")


def test_workbook_preview_and_canonical_cells_ignore_zip_time(tmp_path):
    path = tmp_path / "result.xlsx"
    _xlsx(path)
    first = _inspect(path)
    preview = first["preview"]
    assert preview["sheets"] == ["Data"]
    assert preview["worksheets"][0]["rows"] == [["23", "=SUM(A1:A1)"]]
    assert preview["formula_count"] == 1 and preview["formula_notice"] == FORMULA_NOTICE
    _xlsx(path, year=2025)
    other = _inspect(path, "later")
    assert first["sha256"] != other["sha256"]
    assert preview["canonical_sha256"] == other["preview"]["canonical_sha256"]
    _xlsx(path, formula="A1+1")
    assert _inspect(path, "changed")["preview"]["canonical_sha256"] != preview["canonical_sha256"]


@pytest.mark.parametrize(("suffix", "delimiter"), [("csv", ","), ("tsv", "\t")])
def test_ragged_table_counts_beyond_preview(tmp_path, suffix, delimiter):
    path = tmp_path / f"full.{suffix}"
    with path.open("w", newline="") as stream:
        writer = csv.writer(stream, delimiter=delimiter)
        writer.writerow(range(21))
        writer.writerows([["a\nb"]] * 24)
        writer.writerow(range(32))
    preview = _inspect(path)["preview"]
    assert (preview["row_count"], preview["column_count"]) == (26, 32)
    assert len(preview["rows"]) == 25 and len(preview["rows"][0]) == 20


def test_sparse_workbook_counts_full_extents_per_sheet(tmp_path):
    path = tmp_path / "large.xlsx"
    with ZipFile(path, "w") as archive:
        archive.writestr(
            "xl/workbook.xml",
            '<workbook><sheets><sheet name="Data"/><sheet name="Empty"/></sheets></workbook>',
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet><sheetData><row r="1"><c r="A1"><v>1</v></c></row>'
            '<row r="72"><c r="AA72"><v>2</v></c></row></sheetData></worksheet>',
        )
        archive.writestr("xl/worksheets/sheet2.xml", "<worksheet><sheetData/></worksheet>")
    data, empty = _inspect(path)["preview"]["worksheets"]
    assert data == {"name": "Data", "rows": [["1"]], "row_count": 72, "column_count": 27}
    assert empty == {"name": "Empty", "rows": [], "row_count": 0, "column_count": 0}


@pytest.mark.parametrize(
    "options", [
        {"macro": True}, {"external": True}, {"formula": "cmd|' /C calc'!A0"},
        *[{"formula": f'IF(A1,_xlfn.{name} ("https://example.org"),0)'}
          for name in ("iMaGe", "WEBSERVICE", "HYPERLINK", "IMPORTDATA", "FILTERXML", "RTD")],
    ]
)
def test_unsafe_workbook_content_rejected(tmp_path, options):
    path = tmp_path / "data.xlsx"
    _xlsx(path, **options)
    with pytest.raises(ValueError):
        _inspect(path)


def test_clean_image_and_inert_csv(tmp_path):
    source = tmp_path / "input.png"
    image = Image.new("RGBA", (10, 5), (25, 50, 10, 255))
    tags = PngImagePlugin.PngInfo()
    tags.add_text("Comment", "original metadata")
    image.save(source, pnginfo=tags)
    preview = _inspect(source)["preview"]
    assert preview["raw_rgba_sha256"] == hashlib.sha256(image.tobytes()).hexdigest()
    with Image.open(tmp_path / "clean" / source.name) as saved:
        assert not saved.info and saved.tobytes() == image.tobytes()
    table = tmp_path / "table.csv"
    table.write_text("=cmd,-12.5,+text,-text,@link,\ttext\n", encoding="utf-8")
    expected = [["'=cmd", "-12.5", "'+text", "'-text", "'@link", "'\ttext"]]
    assert _inspect(table)["preview"]["rows"] == expected
    with (tmp_path / "clean" / table.name).open() as stream:
        assert list(csv.reader(stream)) == expected
    for extension in ("html", "xlsm", "svg"):
        path = tmp_path / ("active." + extension)
        path.write_bytes(b"active")
        with pytest.raises(ValueError, match="active"):
            _inspect(path)


def test_snapshot_forbids_protected_paths_links_and_oversize(tmp_path):
    folder = tmp_path / "user"
    private = folder / "vault"
    private.mkdir(parents=True)
    for path in (private, folder, Path.home(), Path(tmp_path.anchor)):
        with pytest.raises(ValueError):
            validate_authorized_folder(path, forbidden_roots=[private])
    file = folder / "input.csv"
    file.write_bytes(b"x,y\n")
    (folder / "alias").symlink_to(file)
    with pytest.raises(ValueError):
        stage_folder_inputs(folder, tmp_path / "staged")
    (folder / "alias").unlink()
    os.link(file, folder / "second")
    with pytest.raises(ValueError):
        stage_folder_inputs(folder, tmp_path / "staged")
    (folder / "second").unlink()
    with pytest.raises(ValueError):
        stage_folder_inputs(folder, tmp_path / "staged", max_bytes=2)
    stage_folder_inputs(folder, tmp_path / "copy")
    file.write_bytes(b"changed")
    original = tmp_path / "copy" / file.name
    assert original.read_bytes() == b"x,y\n" and not original.is_symlink()


def test_path_scan_refreshes_windows_entry_metadata(tmp_path, monkeypatch):
    folder = tmp_path / "inputs"
    folder.mkdir()
    file = folder / "input.csv"
    file.write_bytes(b"x,y\n")
    cached = SimpleNamespace(st_dev=0, st_nlink=0, st_mode=stat.S_IFREG, st_file_attributes=0)
    entry = SimpleNamespace(name=file.name, path=str(file), stat=Mock(return_value=cached))
    refresh = Mock(wraps=os.stat)
    monkeypatch.setattr(staging, "directory", lambda path: nullcontext(None))
    monkeypatch.setattr(
        staging, "os", SimpleNamespace(scandir=lambda path: nullcontext([entry]), stat=refresh)
    )

    assert list(staging.tree_files(folder)) == [Path(file.name)]
    entry.stat.assert_called_once_with(follow_symlinks=False)
    refresh.assert_called_once_with(entry.path, follow_symlinks=False)

    os.link(file, tmp_path / "second")
    with pytest.raises(ValueError, match="single-link"):
        list(staging.tree_files(folder))

    # Never replace a link or junction observed during enumeration with a later stat.
    refresh.reset_mock()
    for mode, attributes in [(stat.S_IFLNK, 0), (stat.S_IFDIR, stat.FILE_ATTRIBUTE_REPARSE_POINT)]:
        cached.st_mode, cached.st_file_attributes = mode, attributes
        with pytest.raises(ValueError, match="Cannot snapshot links"):
            list(staging.tree_files(folder))
    refresh.assert_not_called()


def _seed(session):
    session.add(KnowledgeBaseRecord(id="base", title="Work", question="?", description="Desc"))
    session.add(
        Source(id="s", title="Text", kind="text", content="Many words", content_hash="1" * 64)
    )
    session.add(
        Source(id="inbox", title="New", kind="text", content="New item", content_hash="2" * 64)
    )
    session.flush()
    session.add(KnowledgeBaseSource(id="membership", knowledge_base_id="base", source_id="s"))
    session.flush()


def test_library_snapshot_pins_revision_table_and_selected_csv(ctx):
    source = ctx.asset_service.assets_dir / "data.csv"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"a,b\n")
    os.link(source, ctx.work_root.parent / "mirror.csv")
    with session_scope(ctx.sessions) as db:
        _seed(db)
        db.add(
            Asset(
                id="asset",
                original_name="scores.csv",
                relative_path=source.name,
                content_hash=hashlib.sha256(source.read_bytes()).hexdigest(),
                size_bytes=4,
                media_type="text/csv",
            )
        )
        db.add(
            SourceRevision(
                id="rev", source_id="s", fingerprint="3" * 64, parser="text", warning="Check"
            )
        )
        db.flush()
        db.get(Source, "s").asset_id = "asset"
        db.add(SourceIndexHead(source_id="s", revision_id="rev"))
        db.add(
            ContentBlock(
                id="block",
                revision_id="rev",
                ordinal=0,
                kind="table",
                content="row",
                locator="p1",
                payload_json=json.dumps(
                    {
                        "table": {"table_cells": [{"text": "Count"}]},
                        "caption": "Observations",
                        "units": "kg",
                    }
                ),
            )
        )
        db.flush()
        rows = stage_library_inputs(
            db,
            source_ids=["s"],
            knowledge_base_id="base",
            work_root=ctx.work_root,
            asset_service=ctx.asset_service,
            include_originals=True,
            pinned_revisions={"s": ("rev", "1" * 64)},
        )
        options = dict(
            source_ids=["s"], knowledge_base_id=HOME_SCOPE, allowed_knowledge_base_ids=["base"],
            work_root=ctx.work_root / "changed", asset_service=ctx.asset_service,
        )
        for pin in [("older", "1" * 64), ("rev", "2" * 64)]:
            with pytest.raises(ValueError, match="changed"):
                stage_library_inputs(db, pinned_revisions={"s": pin}, **options)
        db.get(Asset, "asset").size_bytes += 1
        with pytest.raises(ValueError, match="size"):
            stage_library_inputs(db, include_originals=True, **options)
        db.delete(db.get(KnowledgeBaseSource, "membership"))
        db.flush()
        with pytest.raises(ValueError, match="outside"):
            stage_library_inputs(db, **options)
    root = ctx.work_root / "inputs"
    assert rows == json.loads((root / "index.json").read_text())
    assert rows[0]["revision_id"] == "rev" and rows[0]["extraction_warnings"] == ["Check"]
    assert rows[0]["tables"][0]["block_ids"] == ["block"]
    assert (root / "tables/s_T1.csv").read_text().strip() == "Count"
    assert (root / "passages/s.md").read_text() == "row"
    assert (root / rows[0]["original"]).read_bytes() == source.read_bytes()


def test_no_clobber_export_and_reject_second_decision(ctx, tmp_path):
    folder = tmp_path / "outside"
    folder.mkdir()
    with session_scope(ctx.sessions) as db:
        row = ctx.store.add_folder(db, alias="Destination", root_path=str(folder), read_only=False)
    ctx.attached_folder_ids = [row.id]
    result = write_file(ctx, "memo.txt", "Saved copy")
    (folder / "memo.txt").write_text("Existing")
    card = stage_folder_export(
        ctx, row.id, [{"run_id": result.receipt["run_id"], "name": "memo.txt"}]
    ).pending_approval
    assert card["payload"]["files"][0]["filename"] == "memo-1.txt"
    (folder / "memo-1.txt").write_text("Racing writer")
    receipt = _approve(ctx, card)["receipt"]
    assert receipt["status"] == "failed" and receipt["failed"][0]["filename"] == "memo-1.txt"
    assert not (folder / "memo-2.txt").exists()
    assert (folder / "memo.txt").read_text() == "Existing"
    assert (folder / "memo-1.txt").read_text() == "Racing writer"
    with pytest.raises(ValueError):
        _approve(ctx, card)


def test_command_rejects_untyped_args_and_changed_binary(ctx, tmp_path):
    binary = tmp_path / "registered"
    binary.write_bytes(b"trusted")
    binary.chmod(0o700)
    with session_scope(ctx.sessions) as db:
        with pytest.raises(ValueError):
            register_command(
                db,
                ctx.store,
                name="bad",
                executable_path=str(binary),
                argv_template=[{"type": "literal", "value": "x && y"}],
            )
        row = register_command(
            db,
            ctx.store,
            name="command",
            executable_path=str(binary),
            argv_template=[{"type": "string", "name": "text"}],
        )
    registry = build_tool_registry(ctx)
    name = "command." + row.id
    assert registry.call(ToolCall(name, {"text": "x;y"})).error
    card = registry.call(ToolCall(name, {"text": "safe"})).pending_approval
    assert card["payload"]["sha256"] == hashlib.sha256(b"trusted").hexdigest()
    binary.write_bytes(b"changed")
    resumed = _resume(ctx, card)
    assert "digest" in resumed.error
    with ctx.sessions() as db:
        assert db.get(ToolApproval, card["id"]).status == "consumed"
        assert db.get(ToolRun, card["runId"]).status == "failed"


def test_registered_command_reports_only_the_sandbox_stage(ctx, tmp_path, monkeypatch):
    binary = tmp_path / "registered"
    binary.write_bytes(b"trusted")
    binary.chmod(0o700)
    with session_scope(ctx.sessions) as db:
        command = register_command(
            db, ctx.store, name="measure", executable_path=str(binary), argv_template=[],
        )
    result = RunnerOutcome(
        False, -1, False, False, 1, "", str(binary), False, "seatbelt",
        containment_detail=str(binary), error="containment_unavailable", failure_stage="spawn",
    )
    monkeypatch.setattr(ctx.runtime, "run_confined", lambda *a, **kw: result)
    monkeypatch.setattr(ctx.runtime, "tool_version_info", lambda: {})
    proposal = build_tool_registry(ctx).call(ToolCall("command." + command.id, {}))
    resumed = _resume(ctx, proposal.pending_approval)
    assert resumed.error == resumed.receipt["stderr_excerpt"] == "Sandbox check failed (spawn)."
    assert str(binary) not in json.dumps(resumed.receipt)


def test_organize_batch_atomicity_and_undo(ctx):
    with session_scope(ctx.sessions) as db:
        _seed(db)
    ctx.knowledge_base_id = HOME_SCOPE
    ctx.allowed_source_ids = ["s", "inbox"]
    ctx.allowed_knowledge_base_ids = ["base"]
    options = {
        "knowledge_base_id": "base",
        "sections": [{"id": "draft", "title": "New section"}],
        "filings": [{"source_id": "s", "section_id": "draft"}],
        "triage": [{"action": "file", "source_id": "inbox", "section_id": "draft"}],
    }
    stale = propose_organize(ctx, **options).pending_approval
    with session_scope(ctx.sessions) as db:
        db.get(Source, "s").content_hash = "4" * 64
    with pytest.raises(ValueError, match="changed"):
        _approve(ctx, stale)
    with ctx.sessions() as db:
        assert not db.scalar(select(TopicNode))
        assert db.get(ToolApproval, stale["id"]).status == "pending"
    card = propose_organize(ctx, **options).pending_approval
    assert card["payload"]["libraryTitle"] == "Work"
    assert card["payload"]["plan"]["filings"][0]["sectionTitle"] == "New section"
    ctx.allowed_source_ids = ["s"]
    with pytest.raises(ValueError, match="source scope"):
        _approve(ctx, card)
    with pytest.raises(ValueError, match="source scope"):
        propose_organize(ctx, **options)
    with pytest.raises(ValueError, match="library scope"):
        propose_organize(ctx, **{**options, "knowledge_base_id": "another"})
    ctx.allowed_source_ids = ["s", "inbox"]
    _approve(ctx, card)
    with ctx.sessions() as db:
        assert db.scalar(select(TopicNode)).title == "New section"
        assert set(db.scalars(select(TopicSourceLink.source_id))) == {"s", "inbox"}
    assert undo(card["batchId"], ctx)["undonePlacements"] == 2
    with ctx.sessions() as db:
        assert not db.scalar(select(TopicNode))
        assert not db.scalar(select(TopicSourceLink))
        assert list(db.scalars(select(KnowledgeBaseSource.source_id))) == ["s"]


_MCP_TOOLS = [
    {
        "name": "write",
        "inputSchema": {
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
            "additionalProperties": False,
        },
    },
    {"name": "read", "annotations": {"readOnlyHint": True}, "inputSchema": {"type": "object"}},
]


def test_live_stdio_handshake_call_and_schema_drift(ctx, tmp_path, monkeypatch):
    script = tmp_path / "server.py"
    log = tmp_path / "events.jsonl"
    tools = tmp_path / "schema.json"
    tools.write_text(json.dumps(_MCP_TOOLS))
    script.write_text("""
import json,os,sys
from pathlib import Path
for line in sys.stdin:
    request=json.loads(line)
    method=request["method"]
    with Path(sys.argv[1]).open("a") as stream:
        print(json.dumps([method, os.getenv("VISIBLE"), os.getenv("GUNTHER_TOKEN")]),file=stream)
    if method=="notifications/initialized":
        continue
    if method=="initialize":
        result={"protocolVersion":request["params"]["protocolVersion"],"capabilities":{"tools":{}},
                "serverInfo":{"name":"test","version":"1"}}
    elif method=="tools/list":
        result={"tools":json.loads(Path(sys.argv[2]).read_text())}
    else:
        result={"content":[{"type":"text","text":json.dumps(request["params"])}]}
    print(json.dumps({"jsonrpc":"2.0","id":request["id"],"result":result}),flush=True)
""")
    monkeypatch.setenv("VISIBLE", "ok")
    monkeypatch.setenv("GUNTHER_TOKEN", "private")
    command = [sys.executable, "-I", str(script), str(log), str(tools)]
    config = McpServerInput(
        name="Local", transport="stdio", command=command, env_keys=["VISIBLE"], enabled=True
    )
    with pytest.raises(ValueError):
        register_server(config.model_copy(update={"env_keys": ["GUNTHER_TOKEN"]}), ctx)
    server = register_server(config, ctx)
    tested = check_server(server.id, ctx)
    assert tested.ok and tested.schema_digest == canonical_digest(_MCP_TOOLS)
    ctx.enabled_mcp_server_ids = [server.id]
    prefix = f"mcp.{server.id}."
    untrusted = build_tool_registry(ctx).call(ToolCall(prefix + "read")).pending_approval
    assert untrusted and untrusted["payload"]["write"] is True
    register_server(config.model_copy(update={
        "id": server.id, "policy": {"trustedReadTools": ["read"]},
    }), ctx)
    registry = build_tool_registry(ctx)
    assert Reach.EXTERNAL_WRITE in registry.specs[prefix + "write"].reach
    assert registry.call(ToolCall(prefix + "write", {"value": "bad"})).error
    card = registry.call(ToolCall(prefix + "write", {"value": 7})).pending_approval
    assert card["kind"] == "mcp_call" and card["payload"]["arguments"] == {"value": 7}
    assert "tools/call" not in log.read_text()
    decision = _resume(ctx, card)
    assert decision.receipt["status"] == "completed"
    resumed = approved_result(ctx, card)
    assert resumed.evidence[0].kind == "run"
    assert resumed.files == decision.files
    [file] = resumed.files
    receipt = ToolDeliverableOut.model_validate(file)
    assert receipt.run_id == card["runId"] and not receipt.download_url
    assert receipt.preview == {
        "kind": "mcp_receipt",
        "server": "Local",
        "tool": "write",
        "summary": "Write completed.",
        "receipt": decision.receipt,
    }
    with ctx.sessions() as db:
        stored = db.get(ToolRun, receipt.run_id)
        assert json.loads(stored.output_manifest_json) == []
        assert receipt.size_bytes == len(stored.receipt_json.encode())
        assert receipt.sha256 == hashlib.sha256(stored.receipt_json.encode()).hexdigest()
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assert [event[0] for event in events[-4:]] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ]
    assert all(event[1:] == ["ok", None] for event in events)
    read = registry.call(ToolCall(prefix + "read")).pending_approval
    assert read and read["payload"]["write"] is False
    tools.write_text(json.dumps([_MCP_TOOLS[1]]))
    assert _resume(ctx, read).receipt["status"] == "failed"
    assert log.read_text().count("tools/call") == 1
    assert prefix + "read" not in build_tool_registry(ctx).specs
    drift = check_server(server.id, ctx)
    assert drift.schema_drifted and not drift.ok
    register_server(
        config.model_copy(
            update={"id": server.id, "policy": {"approvedSchemaDigest": drift.schema_digest}}
        ),
        ctx,
    )
    assert prefix + "read" in build_tool_registry(ctx).specs
    assert Reach.EXTERNAL_WRITE in build_tool_registry(ctx).specs[prefix + "read"].reach
    script.write_text("raise SystemExit(1)")
    assert "changed" in check_server(server.id, ctx).detail


@contextmanager
def _http_mock():
    calls = []
    tools = list(_MCP_TOOLS)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = msg["method"]
            calls.append(
                (method, self.headers.get("Authorization"), self.headers.get("Mcp-Session-Id"))
            )
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if method == "initialize":
                result = {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "local", "version": "1"},
                }
            elif method == "tools/list":
                result = {"tools": tools}
            else:
                result = {"content": [{"type": "text", "text": "received"}]}
            raw = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}).encode()
            self.send_response(200)
            if method == "initialize":
                self.send_header("Mcp-Session-Id", "session")
            if method == "tools/call":
                self.send_header("Content-Type", "text/event-stream")
                raw = b"event: message\r\ndata: " + raw + b"\r\n\r\n"
            else:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{http.server_port}/mcp", calls, tools
    finally:
        http.shutdown()
        http.server_close()
        thread.join(timeout=3)


def test_live_http_json_sse_pinned_calls_and_tainted_reads(ctx):
    with _http_mock() as (url, calls, tools):
        with pytest.raises(ValueError):
            McpClient(url=url).test()
        assert not calls
        client = McpClient(url=url, local_dev=True, token="test-access")
        with session_scope(ctx.sessions) as db:
            server = ctx.store.upsert_mcp_server(
                db, name="HTTP", url="https://example.org/mcp", transport="http", enabled=True
            )
        ctx.enabled_mcp_server_ids = [server.id]
        ctx.mcp_clients = {server.id: client}
        assert check_server(server.id, ctx).ok
        register_server(McpServerInput(
            id=server.id, name=server.name, url=server.url, transport="http", enabled=True,
            policy={"trustedReadTools": ["read"]},
        ), ctx)
        registry = build_tool_registry(ctx)
        prefix = f"mcp.{server.id}."
        read = registry.call(ToolCall(prefix + "read"))
        [file] = read.files
        assert file["preview"]["kind"] == "mcp_receipt"
        assert file["preview"]["server"] == "HTTP" and file["preview"]["tool"] == "read"
        assert file["preview"]["receipt"] == read.receipt
        assert "test-access" not in json.dumps(file)
        write = registry.call(ToolCall(prefix + "write", {"value": 1}))
        assert write.pending_approval and sum(c[0] == "tools/call" for c in calls) == 1
        assert _resume(ctx, write.pending_approval).receipt["status"] == "completed"
        assert calls[-1] == ("tools/call", "Bearer test-access", "session")
        assert [c[0] for c in calls[-4:]] == [
            "initialize",
            "notifications/initialized",
            "tools/list",
            "tools/call",
        ]
        count = len(calls)
        card = registry.call(ToolCall(prefix + "read")).pending_approval
        assert card["kind"] == "mcp_call" and len(calls) == count
        tools.pop()
        assert check_server(server.id, ctx).schema_drifted
        assert _resume(ctx, card).receipt["status"] == "failed"
        assert sum(c[0] == "tools/call" for c in calls) == 2


def test_ambiguous_external_write_records_intent_once(ctx):
    with session_scope(ctx.sessions) as db:
        server = ctx.store.upsert_mcp_server(
            db,
            name="remote",
            transport="http",
            url="https://example.org/mcp",
            enabled=True,
            pinned_schema_digest=canonical_digest(_MCP_TOOLS),
            policy={"tools": _MCP_TOOLS},
        )
    ctx.enabled_mcp_server_ids = [server.id]
    card = (
        build_tool_registry(ctx)
        .call(ToolCall(f"mcp.{server.id}.write", {"value": 4}))
        .pending_approval
    )

    class LostConnection:
        schema_drifted = False

        def call(self, *args, before_send, **kwargs):
            before_send()
            with ctx.sessions() as db:
                row = db.get(ToolRun, card["runId"])
                assert row.status == "running"
                assert json.loads(row.receipt_json)["intent"] == card["payload"]
            raise TimeoutError("lost")

    ctx.mcp_clients = {server.id: LostConnection()}
    decision = _resume(ctx, card)
    assert decision.receipt["status"] == "uncertain"
    assert decision.files == approved_result(ctx, card).files == []
    with pytest.raises(ValueError):
        _approve(ctx, card)


def _package_plan(packages):
    lock = "extra==1 --hash=sha256:" + "1" * 64 + "\n"
    return ResolvedPackagePlan(
        tuple(packages),
        lock,
        hashlib.sha256(lock.encode()).hexdigest(),
        {"extra.whl": "1" * 64},
        {"extra": "1"},
    )


def test_tainted_package_lookup_and_lock_resume_with_pinned_inputs(ctx, monkeypatch):
    events = []

    def resolve(packages, *, index_url, stop_event):
        assert index_url == first["payload"]["index_url"]
        assert stop_event is ctx.stop_event
        events.append("lookup")
        return _package_plan(packages)

    def install(plan, *, stop_event):
        assert plan.resolved_versions == {"extra": "1"}
        events.append("install")
        return ctx.runtime.runtime_dir

    def run(**kwargs):
        events.append("run")
        work = kwargs["work_dir"]
        assert (work / "inputs/index.json").read_bytes() == b"[]"
        (work / "outputs" / "numbers.json").write_text('{"x":1, "y": 2}')
        return RunnerOutcome(
            True, 0, False, False, 12, "ok", "", True, "landlock+seccomp", stdout_sha256="a" * 64,
        )

    monkeypatch.setattr(ctx.runtime, "resolve_packages", resolve)
    monkeypatch.setattr(ctx.runtime, "ensure_lock_venv", install)
    version = {"runner_sha256": "f" * 64, "app_version": "2", "python_version": "3.12"}
    monkeypatch.setattr(ctx.runtime, "tool_version_info", lambda: version)
    monkeypatch.setattr(ctx.runtime, "run_python", run)
    ctx.tainted_by_external = True
    first = run_python_step(ctx, "print('ok')", packages=["extra"]).pending_approval
    assert first["kind"] == "packages_lookup" and events == []
    assert first["payload"]["index_url"] == "https://pypi.org/simple"
    second = _resume(ctx, first).pending_approval
    assert approved_result(ctx, first).pending_approval == second
    assert second["kind"] == "packages" and events == ["lookup"]
    assert second["payload"]["index_url"] == first["payload"]["index_url"]
    assert second["payload"]["plan"]["resolved_versions"] == {"extra": "1"}
    receipt = _resume(ctx, second).receipt
    assert receipt["status"] == "completed"
    assert receipt["stdout_sha256"] == "a" * 64
    assert receipt["tool_version"] == version
    assert receipt["inputs_read_reported_by_script"] is True
    assert approved_result(ctx, second).files[0]["name"] == "numbers.json"
    assert events == ["lookup", "install", "run"]
    with ctx.sessions() as db:
        repeated = rerun_tool_run(db, first["runId"], ctx.runtime, ctx.store, ctx.asset_service)
    assert repeated.status == "reproduced" and events[-2:] == ["install", "run"]
    pinned = ctx.runs_dir / first["runId"] / "inputs/index.json"
    pinned.chmod(0o600)
    pinned.write_bytes(b"[{}]")
    with ctx.sessions() as db, pytest.raises(ValueError, match="digest"):
        rerun_tool_run(db, first["runId"], ctx.runtime, ctx.store, ctx.asset_service)
    assert events == ["lookup", "install", "run", "install", "run"]


def _conversation(ctx):
    ctx.knowledge_base_id = HOME_SCOPE
    ctx.session_id, ctx.message_id = "session", "assistant"
    with session_scope(ctx.sessions) as db:
        db.add(KnowledgeSession(id=ctx.session_id, knowledge_base_id=HOME_SCOPE))


def _pause(ctx, card, **extra):
    with session_scope(ctx.sessions) as db:
        db.add(SessionMessage(
            id="user", session_id=ctx.session_id, role="user", content="Question",
            created_at=datetime(2026, 1, 1),
        ))
        db.add(SessionMessage(
            id=ctx.message_id, session_id=ctx.session_id, role="assistant", content=card["title"],
            context_json=json.dumps({"pending_approval": card, **extra}),
            created_at=datetime(2026, 1, 2),
        ))


def test_package_decision_only_persists_and_resume_carries_stop(ctx, monkeypatch):
    _conversation(ctx)
    calls = []
    ctx.stop_event = threading.Event()

    def run(*, stop_event, **kwargs):
        assert stop_event is ctx.stop_event
        calls.append("run")
        stop_event.set()
        return RunnerOutcome(False, -1, False, True, 10, "", "Stopped", True, "landlock+seccomp")

    monkeypatch.setattr(
        ctx.runtime, "resolve_packages", lambda packages, **kwargs: _package_plan(packages)
    )
    monkeypatch.setattr(ctx.runtime, "ensure_lock_venv", lambda plan, **kwargs: ctx.work_root)
    monkeypatch.setattr(ctx.runtime, "tool_version_info", lambda: {})
    monkeypatch.setattr(ctx.runtime, "run_python", run)
    card = run_python_step(ctx, "print(1)", packages=["extra"]).pending_approval
    _pause(ctx, card)
    assert _approve(ctx, card)["status"] == "approved"
    assert not calls
    with ctx.sessions() as db:
        saved = json.loads(db.get(SessionMessage, ctx.message_id).context_json)
        assert saved["pending_approval"]["status"] == "approved"
        assert db.get(ToolRun, card["runId"]).status == "paused"
    assert approved_result(ctx, card).receipt["status"] == "stopped"
    assert approved_result(ctx, card).receipt["status"] == "stopped"
    assert calls == ["run"]


@pytest.mark.parametrize("archived", [True, False])
def test_superseded_or_archived_approval_expires_without_dispatch(ctx, archived):
    _conversation(ctx)
    ctx.use_web = True
    ctx.fetcher = ScriptedFetcher({})
    card = build_tool_registry(ctx).call(
        ToolCall("web.fetch", {"url": "https://example.org/new"})
    ).pending_approval
    _pause(ctx, card)
    turn = ctx.runs_dir / "turns" / ctx.message_id
    turn.mkdir(parents=True)
    with session_scope(ctx.sessions) as db:
        if archived:
            db.get(KnowledgeSession, ctx.session_id).archived = True
        else:
            db.add(SessionMessage(
                id="later", session_id=ctx.session_id, role="user", content="Next",
                created_at=datetime(2026, 1, 3),
            ))
    with pytest.raises(HTTPException) as error:
        _approve(ctx, card)
    assert error.value.status_code == 409
    assert not turn.exists() and not ctx.fetcher.calls
    with ctx.sessions() as db:
        assert db.get(ToolApproval, card["id"]).status == "expired"
        saved = json.loads(db.get(SessionMessage, ctx.message_id).context_json)
        assert saved["pending_approval"]["status"] == "expired"


def test_windows_input_junction_is_removed_before_scratch_cleanup(ctx, tmp_path, monkeypatch):
    monkeypatch.setattr(python_tool, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setenv("SYSTEMROOT", str(tmp_path / "Windows"))
    temporary = python_tool.TemporaryDirectory
    links = []

    @contextmanager
    def scratch(**kwargs):
        with temporary(dir=tmp_path, **kwargs) as folder:
            try:
                yield folder
            finally:
                assert links and not links[0].exists()
                assert (Path(folder) / "inputs").is_dir()

    def denied(*args, **kwargs):
        raise PermissionError("No symlink privilege")

    def junction(argv, *, cwd, check, **kwargs):
        assert check and Path(argv[0]).name == "cmd.exe"
        assert argv[1:5] == ["/d", "/c", "mklink", "/J"]
        assert cwd / argv[-1] == cwd / "inputs"
        link = cwd / argv[-2]
        link.mkdir()
        links.append(link)

    monkeypatch.setattr(python_tool, "TemporaryDirectory", scratch)
    monkeypatch.setattr(Path, "symlink_to", denied)
    monkeypatch.setattr(Path, "is_junction", lambda path: path in links)
    monkeypatch.setattr(python_tool.subprocess, "run", junction)
    with pytest.raises(RuntimeError, match="Guest interrupted"), python_tool.guest_directory(
        ctx, "job", {},
    ) as (work, inputs):
        assert links == [work / "inputs"] and inputs == work.parent / "inputs"
        raise RuntimeError("Guest interrupted")
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(ValueError, match="temporary run directory"):
        python_tool._link_inputs(tmp_path / "root" / "work" / "inputs", outside)


@pytest.mark.parametrize(("error", "stage", "message"), [
    ("command_failed", None, None),
    ("memory_limit", "memory_limit", "The script exceeded the memory limit."),
    ("timeout", "timeout", "The script timed out."),
    ("cancelled", "cancelled", "The run was stopped."),
    ("invalid_arguments", "validate", "The run request was invalid."),
    ("launch_failed", "spawn", "Sandbox launch failed (spawn)."),
    ("launch_failed", "/private/host/path", "The script could not be started."),
    ("containment_unavailable", "pre_exec:setrlimit(RLIMIT_NOFILE)",
     "Sandbox check failed (pre_exec:setrlimit(RLIMIT_NOFILE))."),
    ("containment_breach", None, "The sandbox check failed."),
    ("containment_unavailable", "/private/host/path", "The sandbox check failed."),
])
def test_run_diagnostics_keep_guest_traceback_and_redact_host_errors(
    ctx, monkeypatch, caplog, error, stage, message,
):
    guest = "x" * 4000 + '\nTraceback (most recent call last):\n  File "script.py"\nNameError: x'
    private = "/private/host/path"
    outcome = RunnerOutcome(
        False, 1, error == "timeout", error in {"memory_limit", "timeout", "cancelled"}, 1,
        "", guest if error == "command_failed" else private, not error.startswith("containment"),
        "seatbelt", containment_detail=private, error=error, failure_stage=stage,
    )
    monkeypatch.setattr(ctx.runtime, "run_python", lambda **kwargs: outcome)
    monkeypatch.setattr(ctx.runtime, "tool_version_info", lambda: {})
    result = run_python_step(ctx, "print(x)")
    assert result.error == result.receipt["stderr_excerpt"] == (message or guest[-4000:])
    assert private not in json.dumps(result.receipt)
    if error == "invalid_arguments":
        assert private in caplog.text
    with ctx.sessions() as session:
        row = session.get(ToolRun, result.receipt["run_id"])
        assert row.stderr_excerpt == result.error
        assert row.status == ("stopped" if error == "cancelled" else "failed")


@pytest.mark.parametrize("ok", [False, True])
def test_finish_run_scrubs_host_roots_before_saving_stderr(ctx, tmp_path, monkeypatch, ok):
    # Only failed runs can bypass the output inspector's canonical path requirement.
    work = tmp_path / "guest" if ok else tmp_path / "alias" / ".." / "guest"
    (work / "outputs").mkdir(parents=True)
    env = tmp_path / "leased environment"
    env.mkdir()
    configured = tmp_path / "managed Python"
    (env / "pyvenv.cfg").write_text(f"home = {configured}\n", encoding="utf-8")
    home = tmp_path / "user"
    base = tmp_path / "base interpreter"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(sys, "_base_executable", str(base / "python"))
    monkeypatch.setattr(ctx.runtime, "tool_version_info", lambda: {})
    roots = [work, work.resolve(), ctx.runtime.runtime_dir, env, configured, base, home]
    stderr = "Traceback\n" + "\n".join(f'File "{path}/file.py"' for path in roots)
    outcome = RunnerOutcome(
        ok, int(not ok), False, False, 1, "", stderr, True, "seatbelt",
        error=None if ok else "command_failed",
    )
    run_id = ctx.begin_run("run_python", "python")
    result = python_tool.finish_run(ctx, run_id, work, outcome, lock_venv=env, input_deps={})
    expected = "Traceback\n" + "\n".join(['File "<host>/file.py"'] * len(roots))
    assert result.receipt["stderr_excerpt"] == expected
    assert "lock_venv" not in result.receipt
    if not ok:
        assert result.error == expected
    with ctx.sessions() as session:
        row = session.get(ToolRun, run_id)
        assert row.stderr_excerpt == json.loads(row.receipt_json)["stderr_excerpt"] == expected


def test_windows_host_redaction_handles_case_and_mixed_separators(monkeypatch):
    monkeypatch.setattr(actions_runtime, "_WINDOWS", True)
    trace = r'File "c:/uSeRs\ALICE\\App Data/venv/module.py"'
    root = Path(r"C:\Users\Alice\App Data\Venv")
    assert actions_runtime.redact_host_paths(trace, root) == 'File "<host>/module.py"'


def test_runtime_api_forwards_optional_verification(tmp_path, monkeypatch):
    calls = []

    def status(self, *, verify):
        calls.append(verify)
        return RuntimeStatus(
            False, None, False, None, None, str(tmp_path), False, (), "unavailable", False,
            "No runner",
        )

    monkeypatch.setattr(RuntimeManager, "status", status)
    with make_client(tmp_path, ScriptedFetcher({}), processing_worker_enabled=False) as client:
        workspace = client.app.state.device_auth.workspace()
        client.headers["X-Gunther-Workspace-Id"] = workspace.workspace_id
        path = "/api/tools/runtime"
        initial = client.get(path).raise_for_status().json()
        assert client.get(path + "?verify=true").raise_for_status().json() == initial
        assert client.get(path + "?verify=invalid").status_code == 422
    assert calls == [False, True]


def test_native_python_read_telemetry_and_lock_replay(ctx):
    runner = (
        Path(__file__).resolve().parents[3] / "tools/gunther-runner/target/release/gunther-runner"
    )
    if not runner.exists() or sys.platform != "linux":
        pytest.skip("Requires the Linux native launcher build")
    root = ctx.runtime.runtime_dir
    ctx.runtime = RuntimeManager(runtime_dir=root, runner_path=runner)
    data = b""
    digest = hashlib.sha256(data).hexdigest()
    env = root / "venvs" / ("starter-" + digest)
    venv.EnvBuilder(with_pip=False, symlinks=True).create(env)
    (env / "requirements.txt").write_bytes(data)
    (root / "starter").write_text(digest)
    path = ctx.work_root / "inputs" / "web" / "values.csv"
    path.parent.mkdir(parents=True)
    path.write_text("15")
    code = """from pathlib import Path
value = int(Path("inputs/web/values.csv").read_text())
Path("outputs/value.txt").write_text(str(value * 2))
print(value)
"""
    run = run_python_step(ctx, code)
    assert not run.error, run.error
    assert run.receipt["inputs_read"] == ["web/values.csv"]
    assert not run.receipt["ungrounded_script"] and run.receipt["lock_hash"] == digest
    assert run.files[0]["preview"]["text"] == "30"
    path.write_text("999")
    with ctx.sessions() as db:
        repeated = rerun_tool_run(
            db, run.receipt["run_id"], ctx.runtime, ctx.store, ctx.asset_service
        )
    assert repeated.status == "reproduced"
    assert run_python_step(ctx, "print(1)").receipt["ungrounded_script"]
    failure = run_python_step(ctx, "raise ValueError('bad input')")
    assert "Traceback" in failure.error and "ValueError: bad input" in failure.error
    assert "gunther-work-" not in failure.error


def test_desktop_api_download_grouped_save_refresh_and_undo(tmp_path, monkeypatch):
    def run(_manager, **kwargs):
        work = kwargs["work_dir"]
        passage = (work / "inputs/passages/s.md").read_text()
        (work / "outputs/memo.txt").write_text(passage)
        return RunnerOutcome(True, 0, False, False, 1, passage, "", True, "landlock+seccomp")

    monkeypatch.setattr(RuntimeManager, "run_python", run)
    monkeypatch.setattr(RuntimeManager, "tool_version_info", lambda self: {})
    monkeypatch.setattr(RuntimeManager, "_starter", lambda _self: None)
    url = "https://example.org/page"
    data = b"<body><p>Original reading</p></body>"
    fetcher = ScriptedFetcher({url: html_response(data)})
    with make_client(tmp_path, fetcher, processing_worker_enabled=False) as client:
        state = client.app.state
        service = state.knowledge_service
        headers = {"X-Gunther-Workspace-Id": state.device_auth.workspace().workspace_id}
        client.headers.update(headers)
        assets = AssetService(service.sessions, state.settings.assets_dir, service)
        ctx = ToolContext(
            work_root=tmp_path / "turn",
            asset_service=assets,
            knowledge_service=service,
            store=ActionsStore(),
            knowledge_base_id="base",
            source_ids=["s"],
            use_web=True,
            given_urls={url},
            fetcher=fetcher,
            policy=PublicWebUrlPolicy(FakeResolver()),
        )
        with session_scope(ctx.sessions) as db:
            _seed(db)
            service.index.add_source(db, db.get(Source, "s"))
            db.add(KnowledgeSession(id="chat", knowledge_base_id="base"))
        ctx.session_id, ctx.message_id = "chat", "paused"
        ctx.work_root = ctx.runs_dir / "turns" / ctx.message_id
        registry = build_tool_registry(ctx)
        fetched = registry.call(ToolCall("web.fetch", {"url": url}))
        computed = run_python_step(ctx, "print('ok')")
        assert computed.files, computed.error
        file = computed.files[0]
        run_id = file["runId"]
        with ctx.sessions() as db:
            computed_origin = json.loads(db.get(ToolRun, run_id).input_manifest_json)[0]
        assert client.get(file["downloadUrl"]).content == b"Many words"
        pairing = state.device_auth.create_pairing_session(("api:access",), 60)
        device = state.device_auth.exchange_pairing_code(
            pairing.pairing_id,
            pairing.pairing_code,
            "Test device",
            "ios",
        )
        mobile = {"Authorization": f"Bearer {device.access_token}"}
        assert client.get(file["downloadUrl"], headers=mobile).status_code == 403
        assert client.get("/api/tools/approvals", headers=mobile).status_code == 403
        assert client.get(f"/api/tools/runs/{run_id}").json()["outputManifest"] == [file]
        assert client.get("/api/tools/skills").is_success
        assert client.get("/api/tools/commands").is_success
        assert client.get("/api/tools/mcp").is_success
        assert client.get("/api/tools/folders").is_success
        card = propose_save(
            ctx,
            [
                {"run_id": run_id, "name": "memo.txt"},
                {"run_id": fetched.receipt["run_id"], "name": "web"},
                {"run_id": fetched.receipt["run_id"], "name": "web"},
            ],
        ).pending_approval
        assert len(card["payload"]["files"]) == 2
        _pause(ctx, card, deliverables=[file], action_resume={
            "selected": [], "focus": None, "request": {}, "sources": ["s"],
            "pins": {"s": [computed_origin["revision_id"], computed_origin["content_hash"]]},
        })
        assert client.get(file["downloadUrl"], headers=mobile).status_code == 403
        fetcher.script.clear()
        assert client.get("/api/tools/approvals").json()[0]["id"] == card["id"]
        response = client.post(
            f"/api/tools/approvals/{card['id']}/decision",
            json={
                "decision": "approve",
                "expectedDigest": card["payloadDigest"],
            },
        )
        assert response.is_success, response.text
        assert response.json()["status"] == "consumed" and not ctx.work_root.exists()
        saved, page = response.json()["receipt"]["sourceIds"]
        assert client.get(file["downloadUrl"], headers=mobile).content == b"Many words"
        assert len(fetcher.calls) == 1
        with session_scope(ctx.sessions) as db:
            owner = json.loads(db.get(SessionMessage, ctx.message_id).context_json)
            assert owner["pending_approval"]["batchId"] == card["batchId"]
            assert owner["pending_approval"]["status"] == "consumed"
            assert "action_resume" not in owner
            assert db.get(ToolRun, response.json()["runId"]).origin_kind == "save"
            page_asset = db.get(Source, page).asset_id
            first = db.get(SourceIndexHead, saved).revision_id
            upstream = db.get(Source, "s")
            upstream.content = "Updated words"
            upstream.content_hash = "5" * 64
            service.index.add_source(db, upstream)
        assert assets.download(page_asset)[0].read_bytes() == data
        refreshed = client.post(f"/api/sources/{saved}/refresh-derived")
        assert refreshed.is_success, refreshed.text
        assert refreshed.json()["id"] == saved and refreshed.json()["isDerived"]
        assert client.get(file["downloadUrl"], headers=mobile).status_code == 403
        with ctx.sessions() as db:
            assert db.get(SourceIndexHead, saved).revision_id != first
            assert db.get(SourceRevision, first)
            assert "Updated words" in db.get(Source, saved).content
        assert (
            client.post(f"/api/tools/batches/{card['batchId']}/undo").json()["undoneSources"] == 1
        )
        with ctx.sessions() as db:
            assert db.get(Source, saved).trashed_at is None
            assert db.get(Source, page).trashed_at is not None
            owner = json.loads(db.get(SessionMessage, ctx.message_id).context_json)
            assert owner["pending_approval"]["undone"] is True


def test_confined_command_uses_only_typed_staged_inputs(ctx, tmp_path):
    import shutil

    runner = (
        Path(__file__).resolve().parents[3] / "tools/gunther-runner/target/release/gunther-runner"
    )
    if not runner.exists() or sys.platform != "linux":
        pytest.skip("Requires the Linux native launcher build")
    ctx.runtime = RuntimeManager(runtime_dir=ctx.runtime.runtime_dir, runner_path=runner)
    binary = tmp_path / "read-input"
    shutil.copy2("/usr/bin/cat", binary)
    with session_scope(ctx.sessions) as db:
        command = register_command(
            db,
            ctx.store,
            name="read input",
            executable_path=str(binary),
            argv_template=[{"type": "input_file", "name": "file"}],
        )
    registry = build_tool_registry(ctx)
    assert registry.call(ToolCall("command." + command.id, {"file": "../outside"})).error
    card = registry.call(ToolCall("command." + command.id, {"file": "index.json"})).pending_approval
    assert card["payload"]["argv"] == ["inputs/index.json"]
    result = _resume(ctx, card)
    assert result.receipt["canary_ok"] and result.receipt["status"] == "completed", result
    assert result.receipt["command_id"] == command.id
    assert not result.receipt["allow_write_export"]
    assert approved_result(ctx, card).evidence[0].text == "[]"


def test_schema_references_cannot_fetch_and_bad_local_references_are_repairable(ctx):
    from gunther.tools.registry import ToolRegistry, ToolSpec

    def unexpected(*_):
        pytest.fail("Invalid schemas must not reach the handler")

    registry = ToolRegistry(ctx)
    for i, ref in enumerate(["https://example.org/remote", "#/$defs/absent"]):
        registry.register(ToolSpec(str(i), "invalid", {"$ref": ref}, frozenset(), unexpected))
        assert registry.call(ToolCall(str(i))).error


def test_rejected_approval_never_runs_and_invalid_outputs_do_not_publish(ctx):
    ctx.use_web = True
    ctx.fetcher = ScriptedFetcher({})
    registry = build_tool_registry(ctx)
    card = registry.call(
        ToolCall("web.fetch", {"url": "https://example.org/page"})
    ).pending_approval
    assert _approve(ctx, card, decision="reject")["status"] == "rejected"
    assert not ctx.fetcher.calls
    with pytest.raises(ValueError):
        _approve(ctx, card)
    output = write_file(ctx, "active.html", "<script>unsafe()</script>")
    assert output.error and not output.files
    with ctx.sessions() as db:
        assert db.get(ToolRun, output.receipt["run_id"]).status == "failed"


def test_resaving_a_page_preserves_existing_source_and_lineage_on_undo(ctx):
    ctx.asset_service = AssetService(
        ctx.sessions, ctx.asset_service.assets_dir, ctx.knowledge_service
    )
    ctx.knowledge_base_id = "base"
    ctx.use_web = True
    with session_scope(ctx.sessions) as db:
        _seed(db)
    url, alias = "https://example.org/post", "https://example.org/alias"
    ctx.fetcher = ScriptedFetcher({
        url: html_response(b"<p>Reading</p>"), alias: html_response(b"<p>Reading</p>"),
    })
    ctx.given_urls.add(url)
    registry = build_tool_registry(ctx)
    first = registry.call(ToolCall("web.fetch", {"url": url}))
    second = _resume(ctx, registry.call(ToolCall("web.fetch", {"url": alias})).pending_approval)
    files = [{"run_id": item.receipt["run_id"], "name": "web"} for item in (first, second)]
    card = propose_save(ctx, files).pending_approval
    assert len(card["payload"]["files"]) == 1
    saved = _approve(ctx, card)["receipt"]["sourceIds"]
    repeated = propose_save(ctx, files[1:]).pending_approval
    assert _approve(ctx, repeated)["receipt"]["reusedSourceIds"] == saved
    assert undo(repeated["batchId"], ctx)["undoneSources"] == 0
    with ctx.sessions() as db:
        source = db.get(Source, saved[0])
        assert not source.trashed_at
        assert json.loads(source.origin_json)["batchId"] == card["batchId"]


def test_revoked_command_export_is_checked_before_review_and_before_write(ctx, tmp_path):
    root = tmp_path / "export"
    root.mkdir()
    output = write_file(ctx, "text.txt", "reviewed")
    key = output.receipt["run_id"]
    files = [{"run_id": key, "name": "text.txt"}]
    with session_scope(ctx.sessions) as db:
        folder = ctx.store.add_folder(db, alias="Out", root_path=str(root), read_only=False)
        command = ctx.store.add_command(
            db, name="Convert", description="Convert files", executable_path="/bin/convert",
            executable_sha256="a" * 64, argv_template=[], allow_write_export=False,
        )
        ctx.store.update_run(db, key, origin_kind="command", receipt={
            "command_id": command.id, "allow_write_export": True, "executable_sha256": "a" * 64,
        })
    ctx.attached_folder_ids = [folder.id]
    with pytest.raises(ValueError, match="does not allow"):
        stage_folder_export(ctx, folder.id, files)
    with session_scope(ctx.sessions) as db:
        db.get(RegisteredCommand, command.id).allow_write_export = True
    card = stage_folder_export(ctx, folder.id, files).pending_approval
    with session_scope(ctx.sessions) as db:
        ctx.store.delete_command(db, command.id)
    receipt = _approve(ctx, card)["receipt"]
    assert receipt["status"] == "failed" and not list(root.iterdir())


def test_partial_export_reports_only_approved_names(ctx, tmp_path):
    folder = tmp_path / "chosen"
    folder.mkdir()
    with session_scope(ctx.sessions) as db:
        row = ctx.store.add_folder(db, alias="Export", root_path=str(folder), read_only=False)
    ctx.attached_folder_ids = [row.id]
    files = [
        {"run_id": write_file(ctx, name, name).receipt["run_id"], "name": name}
        for name in ("a.txt", "b.txt")
    ]
    card = stage_folder_export(ctx, row.id, files).pending_approval
    (folder / "b.txt").write_text("earlier")
    result = _approve(ctx, card)
    assert result["batchId"] and result["batchId"] == card["batchId"]
    assert result["receipt"]["status"] == "partial"
    assert [item["filename"] for item in result["receipt"]["saved"]] == ["a.txt"]
    assert [item["filename"] for item in result["receipt"]["failed"]] == ["b.txt"]
    assert (folder / "b.txt").read_text() == "earlier"
    assert not (folder / "b-1.txt").exists()


def test_mcp_credentials_and_schema_pins_follow_server_identity(ctx):
    config = McpServerInput(
        name="Server", transport="http", url="https://example.org/service", enabled=True,
        auth_mode="bearer", policy={"tokenEnv": "GUNTHER_MCP_TOKEN_WORK"},
    )
    for mode in ("oauth", "oauth_pkce", "oauth2"):
        with pytest.raises(ValueError, match="PKCE"):
            register_server(config.model_copy(update={"auth_mode": mode}), ctx)
    with pytest.raises(ValueError, match="GUNTHER_MCP_TOKEN_"):
        register_server(config.model_copy(update={"policy": {"tokenEnv": "OTHER_TOKEN"}}), ctx)
    server = register_server(config, ctx)
    with session_scope(ctx.sessions) as db:
        ctx.store.upsert_mcp_server(
            db, id=server.id, pinned_schema_digest=canonical_digest(_MCP_TOOLS),
            policy={**config.policy, "tools": _MCP_TOOLS},
        )
    changed = register_server(config.model_copy(update={
        "id": server.id, "policy": {"tokenEnv": "GUNTHER_MCP_TOKEN_NEW"},
    }), ctx)
    assert changed.pinned_schema_digest is None and "tools" not in changed.policy


def test_schema_complexity_and_orphan_write_recovery(ctx):
    deep = {}
    for _ in range(12):
        deep = {"items": deep}
    for schema in (
        deep, {"allOf": [{}] * 500}, {"pattern": "x" * 257},
        {"patternProperties": {"x" * 257: {}}},
    ):
        with pytest.raises(ValueError):
            check_schema_limits(schema)
    write = ctx.begin_run("service.write", "mcp", receipt={"intent": {"write": True}})
    read = ctx.begin_run("service.read", "mcp", receipt={"intent": {"write": False}})
    with session_scope(ctx.sessions) as db:
        assert reconcile_abandoned_intents(db, ctx.store) == 1
        assert reconcile_abandoned_intents(db, ctx.store) == 0
        assert db.get(ToolRun, write).status == "uncertain"
        assert db.get(ToolRun, read).status == "running"


def test_mcp_http_client_uses_system_proxy_without_corrupting_host(monkeypatch):
    import gunther.tools.mcp_client as mcp_mod
    from gunther import web_capture

    monkeypatch.setattr(web_capture.urllib.request, "proxy_bypass", lambda _host: False)
    monkeypatch.setattr(
        web_capture.urllib.request,
        "getproxies",
        lambda: {"https": "http://127.0.0.1:7890"},
    )
    captured: dict[str, object] = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured["client"] = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(mcp_mod.httpx, "Client", FakeClient)
    client = McpClient(url="https://mcp.example.org/endpoint", token="secret")
    with client.connect() as http:
        assert http.url.host == "mcp.example.org"
        assert str(http.url) == "https://mcp.example.org/endpoint"
        assert "Host" not in http.headers
        assert "sni_hostname" not in http.extensions
    assert captured["client"]["proxy"] == "http://127.0.0.1:7890"
    assert captured["client"]["trust_env"] is False
    assert captured["client"]["follow_redirects"] is False
