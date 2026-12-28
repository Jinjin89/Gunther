"""Library note edits retain exact Markdown and the readings used by saved citations."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_device_pairing import SIDECAR_HEADERS, SIDECAR_TOKEN, create_pairing, exchange_pairing
from test_digests import add, client_for
from test_library_folders import create_base, folder_of

from gunther import digest
from gunther.database import session_scope
from gunther.extraction import CandidateAssertion, ExtractionPayload, analysis_job_key
from gunther.key_result_origins import Claim, read_passages
from gunther.models import (
    Assertion,
    Asset,
    NotebookNote,
    ProcessingJob,
    Revision,
    Source,
    SourceDigest,
    SourceIndexHead,
    SourcePaper,
    SourceRevision,
    SourceTextSnapshot,
    TopicEvidenceLink,
    WebSnapshot,
    utc_now,
)
from gunther.recording_metadata import with_recording_header
from gunther.schemas import (
    ConversationCitationOut,
    OutputScope,
    UpdateAssertionStatusInput,
    UpdateSourceContentInput,
)
from gunther.source_identity import source_fingerprint
from gunther.topics import topic_block_ids

ORIGINAL = "# Observations\r\n\r\n\r\nFirst line.  \r\nSecond line.\r\n\r\n- [ ] Follow up"
RECORDING = with_recording_header("Original", "rec_" + "a" * 24, "1:40", "2026-02-01").strip()


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    with client_for(tmp_path) as http:
        yield http


def capture(
    client: TestClient, content: str = ORIGINAL, *, title: str = "Observations", kind: str = "note",
) -> dict:
    source_id = add(client, title, content, kind)
    return client.get(f"/api/sources/{source_id}").raise_for_status().json()


def write(client: TestClient, base: dict, **changes: str):
    return client.patch(f"/api/sources/{base['id']}/content", json={
        "expectedTitle": base["title"], "expectedContentHash": base["contentHash"],
        "content": base["content"], **changes,
    })


def test_body_edit_snapshots_exact_text_and_keeps_pinned_evidence(client: TestClient) -> None:
    note = capture(client)
    assert note["canEditContent"] and note["content"] == ORIGINAL
    assert note["contentHash"] == source_fingerprint(note["title"], "note", ORIGINAL)
    source_id = note["id"]
    url = f"/api/sources/{source_id}"
    old = client.get(f"{url}/structure").raise_for_status().json()
    block = next(block for block in old["blocks"] if "First line." in block["content"])
    service = client.app.state.knowledge_service
    with session_scope(service.sessions) as session:
        session.add(NotebookNote(
            id="filed", title=note["title"], content=ORIGINAL, status="filed",
            promoted_source_id=source_id,
        ))

    body = "# Observations\n\nUpdated evidence.\n\n- [x] Follow up"
    response = write(client, note, title="  Reviewed  ", content=f"  {body}\n")
    updated = response.raise_for_status().json()
    assert updated == client.get(url).json()
    assert updated["canEditContent"] and updated["id"] == source_id
    assert updated["title"] == "Reviewed" and updated["content"] == body
    assert updated["contentHash"] == source_fingerprint("Reviewed", "note", body)
    assert updated["analysis"]["state"] == "needs_model"
    head = updated["processing"]["revisionId"]
    assert head != old["revisionId"]
    current = client.get(f"{url}/structure").json()
    assert current["revisionId"] == head
    assert any("Updated evidence." in row["content"] for row in current["blocks"])
    pinned = client.get(f"{url}/structure", params={
        "revision_id": old["revisionId"], "block_id": block["id"],
    }).raise_for_status().json()
    assert pinned["blocks"] == [block]

    with session_scope(service.sessions) as session:
        [snapshot] = session.scalars(select(SourceTextSnapshot)).all()
        assert snapshot.source_id == source_id
        assert snapshot.previous_title == note["title"]
        assert snapshot.previous_content == ORIGINAL
        assert snapshot.previous_content_hash == note["contentHash"]
        assert snapshot.previous_head_revision_id == old["revisionId"]
        assert snapshot.new_head_revision_id == head
        audit = session.get(Revision, snapshot.revision_id)
        assert (audit.target_type, audit.target_id) == ("source", source_id)
        assert (audit.action, audit.actor) == ("edited", "user")
        assert audit.reason is None
        archived = session.get(NotebookNote, "filed")
        assert (archived.title, archived.content) == (note["title"], ORIGINAL)
        assert archived.promoted_source_id == source_id


def test_noop_and_rename_preserve_capture_identity_and_jobs(client: TestClient) -> None:
    note = capture(client)
    assert write(client, note, content=f"  {ORIGINAL}\n").raise_for_status().json() == note
    sessions = client.app.state.knowledge_service.sessions
    with session_scope(sessions) as session:
        jobs = set(session.scalars(select(ProcessingJob.id)))
        assert session.scalar(select(Revision.id).where(Revision.target_id == note["id"])) is None

    renamed = write(client, note, title="  Better  ").raise_for_status().json()
    assert renamed["title"] == "Better"
    for key in ("content", "contentHash", "processing", "analysis"):
        assert renamed[key] == note[key]
    with session_scope(sessions) as session:
        assert set(session.scalars(select(ProcessingJob.id))) == jobs
        assert session.scalar(select(SourceTextSnapshot.id)) is None
        [reading] = session.scalars(select(SourceRevision.id))
        assert reading == note["processing"]["revisionId"]
        [event] = session.scalars(select(Revision).where(Revision.target_id == note["id"]))
        assert (event.action, event.actor) == ("renamed", "user")


def test_edit_checks_both_preconditions_and_rejects_conflicts(client: TestClient) -> None:
    note = capture(client)
    url = f"/api/sources/{note['id']}"
    renamed = client.patch(url, json={"title": "New name"}).raise_for_status().json()
    assert renamed["title"] == "New name" and "content" not in renamed
    assert write(client, note, content="Lost update").status_code == 409
    note = client.get(url).json()
    assert note["content"] == ORIGINAL
    saved = write(client, note, content="First editor").raise_for_status().json()
    assert write(client, note, content="Second editor").status_code == 409
    assert client.patch(url, json={
        "title": "Late rename", "expectedTitle": "Observations",
    }).status_code == 409
    assert client.get(url).json() == saved


def test_duplicate_hash_including_trash_is_a_conflict(client: TestClient) -> None:
    note = capture(client)
    other = capture(client, "Other text", title="Another")
    for trashed in (False, True):
        if trashed:
            with session_scope(client.app.state.knowledge_service.sessions) as session:
                session.get(Source, other["id"]).trashed_at = utc_now()
        result = write(client, note, title=other["title"], content=other["content"])
        assert result.status_code == 409
        assert "another source" in result.json()["detail"].lower()
    assert client.get(f"/api/sources/{note['id']}").json() == note


@pytest.mark.parametrize("reason", ["kind", "asset", "origin", "web", "recording", "trash"])
def test_eligibility_is_shared_by_get_and_patch(client: TestClient, reason: str) -> None:
    note = capture(
        client, RECORDING if reason == "recording" else ORIGINAL,
        kind="paper" if reason == "kind" else "note",
    )
    with session_scope(client.app.state.knowledge_service.sessions) as session:
        source = session.get(Source, note["id"])
        if reason in {"asset", "web"}:
            asset = Asset(
                id="asset", original_name="capture.txt", media_type="text/plain",
                content_hash="a" * 64, size_bytes=25, relative_path="capture.txt",
            )
            session.add(asset)
            session.flush()
            if reason == "asset":
                source.asset_id = asset.id
            else:
                session.add(WebSnapshot(
                    id="web", source_id=source.id, asset_id=asset.id, captured_at=utc_now(),
                    original_url="https://example.org/", final_url="https://example.org/",
                    status=200, content_type="text/html", content_hash=asset.content_hash,
                ))
        elif reason == "origin":
            source.origin_json = "{}"
        elif reason == "trash":
            source.trashed_at = utc_now()

    url = f"/api/sources/{note['id']}"
    assert client.get(url).raise_for_status().json()["canEditContent"] is False
    result = write(client, note, content="Body change")
    assert result.status_code == (404 if reason == "trash" else 409)
    assert client.get(url).json()["content"] == note["content"]


def test_editor_validates_trimmed_input_and_requires_version(client: TestClient) -> None:
    note = capture(client)
    for invalid in (
        {"content": " a "}, {"content": "x" * 1_000_001}, {"title": "   "}, {"title": "x" * 161},
        {"expectedContentHash": ""}, {"content": RECORDING},
    ):
        assert write(client, note, **invalid).status_code == 422
    url = f"/api/sources/{note['id']}"
    assert write(client, note, expectedTitle="").status_code == 409
    assert client.patch(f"{url}/content", json={"content": "New body"}).status_code == 422
    assert client.get(url).json() == note
    assert client.patch("/api/sources/missing/content", json={
        "content": "New body", "expectedTitle": "Missing", "expectedContentHash": "a",
    }).status_code == 404


def test_paired_device_cannot_edit_library_notes(tmp_path: Path) -> None:
    with client_for(tmp_path, auth_token=SIDECAR_TOKEN) as http:
        credential = exchange_pairing(http, create_pairing(http, scopes=["api:access"]))
        http.headers.update(SIDECAR_HEADERS)
        note = capture(http)
        for header in SIDECAR_HEADERS:
            del http.headers[header]
        http.headers["Authorization"] = f"Bearer {credential['accessToken']}"
        assert http.get(f"/api/sources/{note['id']}").status_code == 200
        assert write(http, note, content="Device edit").status_code == 403


def test_late_error_rolls_back_text_index_and_jobs(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = capture(client)
    service = client.app.state.knowledge_service
    original = service.index.add_source

    def fail_after_reading(session, source):
        original(session, source)
        raise RuntimeError("Reading interrupted")

    monkeypatch.setattr(service.index, "add_source", fail_after_reading)
    payload = UpdateSourceContentInput(
        content="Uncommitted text", expected_title=note["title"],
        expected_content_hash=note["contentHash"],
    )
    with pytest.raises(RuntimeError, match="Reading interrupted"):
        service.update_source_content(note["id"], payload)
    assert client.get(f"/api/sources/{note['id']}").json() == note
    with session_scope(service.sessions) as session:
        assert session.scalar(select(SourceTextSnapshot.id)) is None
        [reading] = session.scalars(select(SourceRevision.id))
        assert reading == note["processing"]["revisionId"]
        jobs = session.scalars(select(ProcessingJob)).all()
        assert all(job.revision_id in {None, note["processing"]["revisionId"]} for job in jobs)


@pytest.mark.parametrize("model_available", [False, True])
def test_revert_restarts_terminal_analysis_paper_and_digest_jobs(
    client: TestClient, model_available: bool,
) -> None:
    service = client.app.state.knowledge_service
    service.index.digest_method = "offline:writer"
    if model_available:
        service.extractor = Mock()
    original = capture(client, "An initial observation. " * digest.MIN_TEXT_CHARS)
    source_id = original["id"]
    revision_id = original["processing"]["revisionId"]
    with session_scope(service.sessions) as session:
        initial = session.scalars(select(ProcessingJob).where(
            ProcessingJob.source_id == source_id,
            ProcessingJob.kind.in_(("extract_assertions", "digest", "summarize")),
        )).all()
        by_kind = {job.kind: job.id for job in initial}
        assert set(by_kind) == {"extract_assertions", "digest", "summarize"}
        for job in initial:
            job.state = {
                "extract_assertions": "completed", "digest": "failed", "summarize": "cancelled",
            }[job.kind]
            job.attempts = 3
            job.error = "Old failure"
            job.lease_token = "expired"
            job.lease_until = job.available_at = utc_now() + timedelta(days=1)

    middle = write(client, original, content="Another reading.").raise_for_status().json()
    assert middle["analysis"]["jobId"] != original["analysis"]["jobId"]
    restored = write(client, middle, content=original["content"]).raise_for_status().json()
    assert restored["contentHash"] == original["contentHash"]
    assert restored["processing"]["revisionId"] == revision_id
    assert restored["analysis"]["jobId"] == original["analysis"]["jobId"]
    with session_scope(service.sessions) as session:
        assert len(session.scalars(select(SourceTextSnapshot)).all()) == 2
        for kind, job_id in by_kind.items():
            job = session.get(ProcessingJob, job_id)
            if kind == "extract_assertions":
                assert job.dedupe_key == analysis_job_key(source_id, original["contentHash"])
            else:
                assert job.revision_id == revision_id
            if kind == "extract_assertions" and not model_available:
                assert job.state == "needs_model" and job.error
            else:
                assert job.state == "queued" and job.error is None
            assert job.attempts == 0 and job.available_at <= utc_now()
            assert job.lease_token is None and job.lease_until is None


def test_stale_digest_before_dispatch_and_during_writing(client: TestClient) -> None:
    service = client.app.state.knowledge_service
    worker = client.app.state.processing_worker
    service.index.digest_method = "offline:writer"
    note = capture(client, "A short original passage.", title="Untitled note")
    source_id = note["id"]
    url = f"/api/sources/{source_id}/digest"
    old_head = note["processing"]["revisionId"]
    with session_scope(service.sessions) as session:
        source = session.get(Source, source_id)
        previous = digest.prepare(session, source, old_head)
        digest.publish(session, source, previous, digest.DigestResult("local", "First overview"))

    assert client.post(url).raise_for_status().json()["state"] == "writing"
    worker.digest_writer = Mock()
    updated = {}

    def write_while_editing(request: digest.DigestRequest) -> digest.DigestResult:
        # A user saves after the model reads the old revision, before publication.
        assert request.revision_id == old_head
        edited = write(client, note, content="Revised passage.").raise_for_status().json()
        updated.update(edited)
        state = client.get(url).raise_for_status().json()
        assert state["stale"] and state["state"] == "ready" and state["error"] is None
        assert state["digest"]["overview"] == "First overview"
        assert client.post(url).raise_for_status().json()["state"] == "writing"
        with session_scope(service.sessions) as session:
            head = session.get(SourceIndexHead, source_id)
            assert head.revision_id == edited["processing"]["revisionId"]
            jobs = session.scalars(select(ProcessingJob).where(ProcessingJob.kind == "digest"))
            assert {job.revision_id for job in jobs} == {old_head, head.revision_id}
            source = session.get(Source, source_id)
            current = digest.prepare(session, source, head.revision_id)
            result = digest.DigestResult("local", "Current overview")
            digest.publish(session, source, current, result)
        return digest.DigestResult("local", "Late overview", title="Late model title")

    worker.digest_writer.write.side_effect = write_while_editing
    assert worker.run_once(ai=True)
    with session_scope(service.sessions) as session:
        job = session.scalar(select(ProcessingJob).where(
            ProcessingJob.kind == "digest", ProcessingJob.revision_id == old_head,
        ))
        assert job.state == "cancelled"
        assert session.get(Source, source_id).title == note["title"]
        stored = session.get(SourceDigest, source_id)
        assert stored.overview == "Current overview"
        assert stored.revision_id == updated["processing"]["revisionId"]
        assert digest.publish(
            session, session.get(Source, source_id), previous,
            digest.DigestResult("local", "Late retry", title="Late title"),
        ) is None
    assert not client.get(url).json()["stale"]

    # Supersede the new queued job before dispatch. Even a manual job must check its head.
    newest = write(client, updated, content="Third short passage.").raise_for_status().json()
    assert client.get(url).json()["state"] == "ready"
    assert worker.run_once(ai=True)
    worker.digest_writer.write.assert_called_once()
    assert client.get(url).json()["stale"]
    assert client.get(f"/api/sources/{source_id}").json()["title"] == newest["title"]


@pytest.mark.parametrize("body_change", [True, False])
def test_digest_respects_even_a_user_chosen_placeholder_title(
    client: TestClient, body_change: bool,
) -> None:
    note = capture(client, "Small original note")
    body = "New thought" if body_change else note["content"]
    saved = write(client, note, title="Untitled note", content=body).raise_for_status().json()
    with session_scope(client.app.state.knowledge_service.sessions) as session:
        source = session.get(Source, note["id"])
        request = digest.prepare(session, source, saved["processing"]["revisionId"])
        row = digest.publish(
            session, source, request, digest.DigestResult("local", "Overview", title="Suggested"),
        )
        assert row is not None and row.overview == "Overview"
        assert source.title == "Untitled note"


def test_authored_import_heading_stays_readable_after_an_edit(client: TestClient) -> None:
    note = capture(client)
    body = "# Original file\n\nThese are my notes."
    updated = write(client, note, content=body).raise_for_status().json()
    structure = client.get(f"/api/sources/{note['id']}/structure").raise_for_status().json()
    assert updated["content"] == body
    assert [block["content"] for block in structure["blocks"]] == [
        "Original file", "These are my notes.",
    ]


def test_a_legacy_empty_title_can_be_repaired_with_exact_preconditions(client: TestClient) -> None:
    note = capture(client)
    with session_scope(client.app.state.knowledge_service.sessions) as db:
        db.get(Source, note["id"]).title = ""
    old = client.get(f"/api/sources/{note['id']}").raise_for_status().json()
    assert old["title"] == ""
    assert write(client, old, title="   ").status_code == 422
    saved = write(client, old, title="Recovered note").raise_for_status().json()
    assert saved["title"] == "Recovered note"
    assert saved["contentHash"] == old["contentHash"]
    assert write(client, old, title="Late rename").status_code == 409


def test_old_topic_links_remain_inspectable_but_never_expand_search(client: TestClient) -> None:
    service = client.app.state.knowledge_service
    base = create_base(client, "Minerals")
    note = capture(client, "Sandstone specimens came from the valley.")
    sid = note["id"]
    client.post(
        f"/api/sources/{sid}/file", json={"knowledgeBaseId": base},
    ).raise_for_status()
    endpoint = f"/api/sources/{sid}/structure"
    [old] = client.get(endpoint).raise_for_status().json()["blocks"]
    topic = client.post(
        f"/api/knowledge-bases/{base}/topics", json={"title": "Field evidence"},
    ).raise_for_status().json()["id"]
    client.post(
        f"/api/knowledge-bases/{base}/topics/{topic}/evidence", json={"blockId": old["id"]},
    ).raise_for_status()
    with service.sessions() as db:
        assert topic_block_ids(db, base, topic) == [old["id"]]
        assert service.index.retrieve(db, [sid], "sandstone", block_ids=[old["id"]])

    write(client, note, content="Granite specimens came from the coast.").raise_for_status()
    [new] = client.get(endpoint).raise_for_status().json()["blocks"]
    with service.sessions() as db:
        assert db.scalar(select(TopicEvidenceLink.block_id).where(
            TopicEvidenceLink.topic_id == topic,
        )) == old["id"]
        blocks = topic_block_ids(db, base, topic)
        assert blocks == []
        assert not service.index.retrieve(db, [sid], "granite", block_ids=blocks)
        assert not service.index.retrieve(db, [sid], "sandstone", block_ids=[old["id"]])
        hits = service.index.retrieve(db, [sid], "specimens", block_ids=[old["id"], new["id"]])
        assert [item.block.id for item in hits] == [new["id"]]

        citation = ConversationCitationOut(
            id="old", source_id=sid, source_title=note["title"], block_id=old["id"],
            quote=old["content"], locator="Note", status="verified", confidence=1,
        )
        claims = [Claim("Finding", "", (citation,))]
        assert not read_passages(db, base, claims).get("old")
        current = citation.model_copy(update={
            "id": "live", "block_id": new["id"], "quote": new["content"],
        })
        [passage] = read_passages(db, base, [Claim("Finding", "", (current,))])["live"]
        assert passage.block_id == new["id"]
    saved = client.get(endpoint, params={"revision_id": note["processing"]["revisionId"]})
    assert saved.raise_for_status().json()["blocks"] == [old]


def test_edit_retires_only_unsupported_drafts_and_flags_reviewed_claims(client: TestClient) -> None:
    service = client.app.state.knowledge_service
    quotes = ["The ferry runs at noon.", "The boat holds six.", "The gate opens in May."]
    note = capture(client, "\n".join(quotes))
    payload = ExtractionPayload(assertions=[
        CandidateAssertion(
            subject_label="Harbor", subject_type="Place", predicate="records",
            object_label=label, object_type="Observation", confidence=0.9,
            evidence_quote=quote, qualifiers=[],
        )
        for label, quote in zip(["Schedule", "Capacity", "Opening"], quotes, strict=True)
    ])
    with session_scope(service.sessions) as db:
        service.store_source_extraction(db, db.get(Source, note["id"]), payload)
        db.flush()
        claims = {
            row.object.label: row.id for row in db.scalars(
                select(Assertion).where(Assertion.source_id == note["id"])
            )
        }
    service.update_assertion_status(
        claims["Capacity"], UpdateAssertionStatusInput(status="verified"),
    )
    updated = write(client, note, content="The gate  opens\nin May.").raise_for_status().json()
    statuses = {item["id"]: item["status"] for item in updated["assertions"]}
    assert statuses == {claims["Capacity"]: "disputed", claims["Opening"]: "provisional"}
    with service.sessions() as db:
        assert db.scalar(select(Revision).where(
            Revision.target_id == claims["Capacity"], Revision.actor == "system",
            Revision.action == "marked_disputed",
        ))
        scope = service._library_scope(db, [note["id"]])
    matches = service._library_tool(scope, "Harbor").run("capacity")
    assert all("boat holds six" not in hit.text for hit in matches)


def test_live_exports_drop_the_old_reading_but_the_digest_reader_labels_it(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Library"
    with client_for(tmp_path, library_root=root) as client:
        service = client.app.state.knowledge_service
        base = create_base(client, "Materials")
        note = capture(client, "Previous observations of the valley.")
        sid = note["id"]
        client.post(
            f"/api/sources/{sid}/file", json={"knowledgeBaseId": base},
        ).raise_for_status()
        url = f"/api/sources/{sid}"
        with session_scope(service.sessions) as db:
            source = db.get(Source, sid)
            head = db.get(SourceIndexHead, sid)
            request = digest.prepare(db, source, head.revision_id)
            digest.publish(db, source, request, digest.DigestResult("local", "Old overview"))
            db.add(SourcePaper(
                source_id=sid, revision_id=head.revision_id, title="Prior reading",
                abstract="Prior abstract", summary_md="# Prior paper\n", doi="10.1000/example",
            ))
        renamed = write(client, note, title="Field log").raise_for_status().json()
        assert client.get(f"{url}/paper").raise_for_status().json()["abstract"] == "Prior abstract"
        folders = client.app.state.library_folders
        folders.sync()
        folder = folder_of(root / "Libraries" / "Materials", sid)
        assert (folder / "summary.md").read_text().startswith("# Field log\n\nOld overview")
        with service.sessions() as db:
            before = service._output_material(db, base, OutputScope())
            assert before.notes.sources == (("Field log", "Old overview"),)

        body = "A replacement observation about migrating birds."
        write(client, renamed, content=body).raise_for_status()
        saved = client.get(f"{url}/digest").raise_for_status().json()
        assert saved["stale"] and saved["digest"]["overview"] == "Old overview"
        assert client.get(f"{url}/paper").status_code == 404
        with service.sessions() as db:
            live = service._output_material(db, base, OutputScope())
            assert live.notes.sources == (("Field log", body),)
            scope = service._library_scope(db, [sid])
        hits = service._library_tool(scope, "Field recordings").run("migrating birds")
        assert hits and all(hit.payload[0].work_identifier is None for hit in hits)
        folders.sync()
        assert (folder / "content.md").read_text().strip() == body
        assert not (folder / "summary.md").exists()


def test_reverting_uses_the_active_manual_digest_instead_of_reviving_a_second_job(
    client: TestClient,
) -> None:
    service = client.app.state.knowledge_service
    service.index.digest_method = "local:writer"
    original = capture(client, "A longer survey. " * digest.MIN_TEXT_CHARS)
    sid = original["id"]
    revision = original["processing"]["revisionId"]
    with session_scope(service.sessions) as db:
        automatic = db.scalar(select(ProcessingJob).where(
            ProcessingJob.revision_id == revision, ProcessingJob.kind == "digest",
        ))
        automatic.state = "completed"
        db.flush()
        manual = service.index.request_digest(db, sid)
        db.flush()
        assert manual.id != automatic.id
    changed = write(client, original, content="Other reading.").raise_for_status().json()
    write(client, changed, content=original["content"]).raise_for_status()
    with service.sessions() as db:
        live = db.scalars(select(ProcessingJob.id).where(
            ProcessingJob.revision_id == revision, ProcessingJob.kind == "digest",
            ProcessingJob.state.in_(("running", "queued")),
        )).all()
        assert live == [manual.id]
        assert db.get(ProcessingJob, automatic.id).state == "completed"


@pytest.mark.parametrize("kind", ["extract_assertions", "digest"])
def test_a_revert_between_skip_and_publication_returns_the_lease_to_the_queue(
    client: TestClient, monkeypatch, kind: str,
) -> None:
    service = client.app.state.knowledge_service
    worker = client.app.state.processing_worker
    service.index.digest_method = "local:writer"
    service.extractor = Mock()
    original = capture(client, "A longer observation. " * digest.MIN_TEXT_CHARS)
    with session_scope(service.sessions) as db:
        job = db.scalar(select(ProcessingJob).where(
            ProcessingJob.kind == kind, ProcessingJob.source_id == original["id"],
        ))
        job_id = job.id
        for other in db.scalars(select(ProcessingJob)):
            if other.id != job_id:
                other.state = "completed"
    claimed, token = worker.claim(ai=True)
    assert claimed == job_id
    changed = write(client, original, content="An intervening version.").raise_for_status().json()
    acquire = worker._publication_job

    def revert_before_lock(session, key, lease):
        write(client, changed, content=original["content"]).raise_for_status()
        return acquire(session, key, lease)

    monkeypatch.setattr(worker, "_publication_job", revert_before_lock)
    worker.process(job_id, token)
    with service.sessions() as db:
        job = db.get(ProcessingJob, job_id)
        assert job.state == "queued" and job.attempts == 0
        assert job.lease_token is None and job.lease_until is None
        assert job.available_at <= utc_now()
    service.extractor.extract.assert_not_called()
