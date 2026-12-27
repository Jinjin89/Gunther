"""Desktop Home projections, live visibility and compatibility with the mobile search surface."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import Mock

import pytest
from fake_models import FakeProvider, agent_replies, gateway, store_saved_claims
from fastapi.testclient import TestClient
from legacy_artifacts import insert_legacy_version
from sqlalchemy import event, select, text
from test_search_meaning import SIDECAR, library, make_client

from evals.sse import ask_turn, read_events
from gunther import artifact_workspace as studio
from gunther import home_service, key_result_index, key_result_origins, vector_index
from gunther.content import search_tokens
from gunther.database import Base, create_database_engine, create_session_factory
from gunther.home_search_index import SYNC_PER_SEARCH, build_match_segments, sync_dirty
from gunther.home_service import home_summary
from gunther.migrations import (
    MIGRATIONS,
    home_search_purge_sql,
    home_search_schema_complete,
    run_migrations,
)
from gunther.models import (
    Artifact,
    ArtifactConversation,
    ArtifactMessage,
    ContentBlock,
    KeyResult,
    KeyResultEvidence,
    KeyResultJob,
    KnowledgeProposal,
    KnowledgeSession,
    KnowledgeUnit,
    KnowledgeUnitRevision,
    NotebookNote,
    ProcessingJob,
    SessionMessage,
    Source,
    SourceDigest,
    SourceIndexHead,
    SourcePaper,
    SourceRevision,
    utc_now,
)


@pytest.fixture
def client(tmp_path):
    with make_client(tmp_path) as client:
        client.headers.update(SIDECAR)
        yield client


def service(client):
    return client.app.state.knowledge_service


def workspace(client):
    return client.app.state.device_auth.workspace().workspace_id


def summary(client):
    return client.get("/api/home/summary").raise_for_status().json()


def search(client, query, **options):
    return client.get("/api/home/search", params={"q": query, **options}).raise_for_status().json()


def legacy(client, query, **options):
    return client.get("/api/search", params={"q": query, **options}).raise_for_status().json()


def source(client: TestClient, title, content, base=None):
    return client.post("/api/sources", json={
        "title": title, "content": content, "kind": "note", "knowledgeBaseId": base,
    }).raise_for_status().json()["source"]["id"]


def note(client, title, content):
    return client.post("/api/notes", json={
        "title": title, "content": content,
    }).raise_for_status().json()["id"]


def chat(client, base, key, *, interrupted=False):
    now = utc_now()
    with service(client).sessions.begin() as session:
        session.add(KnowledgeSession(
            id=key, knowledge_base_id=base, title=f"Chat {key}", summary="Retrospective",
            messages=[
                SessionMessage(
                    id=key+"-u", role="user", content="Ancient sundial",
                    created_at=now - timedelta(days=1),
                ),
                SessionMessage(
                    id=key+"-a", role="assistant", content="The obelisk pointed north.",
                    context_json=json.dumps({"reasoning": "hiddenrationale"}),
                    created_at=now - timedelta(hours=1),
                ),
                SessionMessage(
                    id=key+"-last", role="user" if interrupted else "assistant",
                    content="Latest question" if interrupted else "Latest answer",
                    context_json='{"interrupted":"failed"}' if interrupted else "{}",
                    created_at=now,
                ),
            ],
        ))


def checked_result(client, base, source_id):
    with service(client).sessions.begin() as session:
        saved = session.get(Source, source_id)
        head = session.get(SourceIndexHead, source_id)
        block = session.scalar(select(ContentBlock).where(
            ContentBlock.revision_id == head.revision_id,
        ).order_by(ContentBlock.ordinal))
        sentence = "Evaporation increases with heat."
        session.add(KeyResult(
            id="result", knowledge_base_id=base, text=sentence,
            created_origin_kind="answer", created_origin_id="original",
        ))
        session.flush()
        session.add(KeyResultEvidence(
            id="proof", key_result_id="result", source_id=source_id,
            revision_id=head.revision_id, block_id=block.id, quote=block.content,
            source_content_hash=saved.content_hash, origin_kind="answer", origin_id="original",
        ))
        key_result_index.write_fts(session, "result", sentence)
        return head.revision_id, block.id


def studio_outputs(client, base):
    sessions = service(client).sessions
    ws = workspace(client)
    with sessions.begin() as session:
        session.add(KnowledgeProposal(
            id="proposal", knowledge_base_id=base, session_id="filed", message_id="filed-a",
            title="Saved", content="Limestone report body", status="accepted",
        ))
        session.add(KnowledgeUnit(
            id="unit", knowledge_base_id=base, title="Saved", head_revision_id="rev",
        ))
        session.flush()
        session.add(KnowledgeUnitRevision(
            id="rev", unit_id="unit", revision_number=1, content="Limestone report body",
            source_proposal_id="proposal",
        ))
        state = studio.Workspace(works=[studio.Work(
            key="draft", title="Planetarium", spec=studio.WorkSpec(kind="slides"),
            plan=studio.PlanRecord(id="plan"),
        )])
        session.add(ArtifactConversation(
            id="conversation", title="Astronomy", workspace_id=ws, knowledge_base_id=base,
            state_json=studio.dump_workspace(state),
            brief_json=studio.dump_brief(studio.ConversationBrief(
                goal=studio.Line(text="Explain solstices"),
            )),
        ))
        session.flush()
        session.add(ArtifactMessage(
            id="request", conversation_id="conversation", role="user", kind="message",
            text="Discuss parallax", payload_json='{"debug": "privatestep"}',
        ))
    args = dict(workspace_id=ws, base_id=base, unit_id="unit")
    first = insert_legacy_version(sessions, **args, request_id="old", title="Obsolete")
    last = insert_legacy_version(
        sessions, **args, request_id="new", supersedes=first, title="Geology",
    )
    return first, last


def test_empty_desk_validation_and_workspace_identity(client):
    data = summary(client)
    assert data["workspaceId"] == workspace(client) and data["asOf"].endswith("Z")
    for section in ("chats", "outputs", "captures", "keyResults", "issues"):
        assert data[section] == []
    assert data["inbox"] == {"total": 0, "needsReview": 0, "unfiled": 0, "latestTitle": None}
    assert search(client, "empty") == {
        "query": "empty", "items": [], "countsByKind": {}, "hasMore": False,
        "indexState": "lexical_only",
    }
    for invalid in (
        {"q": ""}, {"q": "x"*501}, {"kind": "unknown"}, {"limit": 0}, {"limit": 61},
        {"knowledgeBaseId": ["x"]*21}, {"knowledgeBaseId": "x"*161},
    ):
        assert client.get("/api/home/search", params={"q": "ok", **invalid}).status_code == 422
    with pytest.raises(LookupError):
        home_summary(service(client), "other")


def test_populated_summary_is_read_only_and_uses_the_inbox_queue(client):
    first, second = library(client, "Field"), library(client, "Laboratory")
    chat(client, first, "filed")
    chat(client, "@home", "home", interrupted=True)
    _, last = studio_outputs(client, first)
    source_id = source(client, "Heat", "Heat accelerates evaporation.", first)
    store_saved_claims(client, source_id, (
        "Heat", "accelerates", "evaporation", "Heat accelerates evaporation.",
    ))
    revision, _ = checked_result(client, first, source_id)
    other = source(client, "Pages", "First eligible passage.", second)
    loose = source(client, "Unsorted", "Captured recently.")
    standalone = note(client, "Newest", "From the notebook.")
    sessions = service(client).sessions
    with sessions.begin() as session:
        session.add(SourceDigest(source_id=source_id, revision_id=revision, overview="Overview"))
        session.add(SourcePaper(
            source_id=source_id, revision_id=revision, title="Paper", abstract="Abstract",
        ))
        session.add(KnowledgeSession(id="empty", knowledge_base_id=first))
        session.add(NotebookNote(
            id="promoted", title="Linked", content="copy", status="filed",
            knowledge_base_id=first, promoted_source_id=source_id,
        ))
    engine = sessions.kw["bind"]
    statements = []

    def log(_connection, _cursor, statement, *_args):
        statements.append(statement.lstrip().split()[0].upper())

    event.listen(engine, "before_cursor_execute", log)
    try:
        data = summary(client)
    finally:
        event.remove(engine, "before_cursor_execute", log)
    assert not {"INSERT", "UPDATE", "DELETE", "REPLACE"} & set(statements)
    assert data["issues"] == []
    home, filed = data["chats"]
    assert home["libraries"] == [] and home["target"]["kind"] == "home_chat"
    assert home["state"] == "interrupted" and home["meta"] == "Needs retry"
    assert home["preview"] == "Latest question"
    assert filed["preview"] == "Latest answer" and filed["target"]["answerId"] == "filed-last"
    assert filed["libraries"] == [{"id": first, "title": "Field"}]
    assert {item["target"]["artifactId"] for item in data["outputs"]} == {last, None}
    plan = next(item for item in data["outputs"] if item["target"]["planId"])
    assert plan["target"] == {
        "kind": "output", "libraryId": first, "typeId": "slides", "planId": "plan",
        "conversationId": "conversation", "artifactId": None, "lineageId": None,
    }
    captures = {item["id"]: item for item in data["captures"]}
    assert set(captures) == {source_id, other, loose, standalone}
    assert captures[source_id]["previewKind"] == "summary"
    assert captures[source_id]["preview"] == "Overview"
    assert captures[other]["preview"] == "First eligible passage."
    assert captures[other]["previewKind"] == "excerpt"
    assert captures[loose]["libraries"] == []
    assert captures[standalone]["target"]["itemType"] == "note"
    result, = data["keyResults"]
    assert result["target"]["resultId"] == "result" and result["meta"] == "1 supporting passage"
    inbox = client.get("/api/inbox").raise_for_status().json()
    assert data["inbox"] == {
        "unfiled": 2, "needsReview": 1, "total": len(inbox), "latestTitle": inbox[0]["title"],
    }
    with sessions.begin() as session:
        session.get(SourceDigest, source_id).overview = ""
    assert {r["id"]: r["preview"] for r in summary(client)["captures"]}[source_id] == "Abstract"


def test_summary_uses_turn_recency_limits_and_isolates_corrupt_sections(client):
    base = library(client, "Seasons")
    chat(client, base, "filed")
    sessions = service(client).sessions
    with sessions.begin() as session:
        for n in range(8):
            session.add(KnowledgeSession(
                id=f"chat-{n}", knowledge_base_id=base,
                updated_at=utc_now() - timedelta(days=n),
                messages=[SessionMessage(
                    id=f"msg-{n}", role="user", content=f"Turn {n}",
                    created_at=utc_now() + timedelta(days=n+1),
                )],
            ))
        session.add(Source(
            id="pending", title="Upload", content="", kind="file", content_hash="new",
        ))
    data = summary(client)
    assert [row["id"] for row in data["chats"]] == [f"chat-{n}" for n in range(7, 1, -1)]
    assert data["captures"][0]["previewKind"] == "status"
    with sessions.begin() as session:
        session.get(SessionMessage, "msg-7").context_json = "{"
    data = summary(client)
    assert data["chats"][0]["id"] == "chat-7" and data["chats"][0]["state"] is None
    assert len(data["chats"]) == 6 and data["captures"] and not data["issues"]


def test_titles_phrases_cjk_scope_and_facet_counts_before_page_size(client):
    first, second = library(client, "Cells"), library(client, "Cells archive")
    shared = source(client, "CD3D", "A marker of T cells in frozen material.", first)
    source(client, "CD3D overview", "An overview of markers.", first)
    note_id = note(client, "Q4", "记录细胞分裂。 A CD3D observation.")
    note(client, "C++", "Programming language")
    client.post(f"/api/sources/{shared}/file", json={"knowledgeBaseId": second}).raise_for_status()
    assert search(client, "cd3d", limit=1)["items"][0]["row"]["id"] == shared
    assert search(client, "Q4")["items"][0]["row"]["id"] == note_id
    assert search(client, "C++")["items"][0]["row"]["title"] == "C++"
    assert search(client, "%_")["items"] == []
    found = search(client, "CD3D", kind="source", limit=1)
    assert found["indexState"] == "lexical_only"
    assert found["countsByKind"] == {"source": 2, "note": 1} and found["hasMore"]
    item, = found["items"]
    assert item["match"] == {
        "field": "title", "method": "exact", "locator": None,
        "segments": [{"text": "CD3D", "match": True}],
    }
    assert {b["id"] for b in item["row"]["libraries"]} == {first, second}
    scoped = search(client, "CD3D", knowledgeBaseId=second)
    assert scoped["countsByKind"] == {"source": 1} and not scoped["hasMore"]
    assert scoped["items"][0]["row"]["libraries"] == [{"id": second, "title": "Cells archive"}]
    assert search(client, "CD3D", knowledgeBaseId="missing")["items"] == []
    assert search(client, "CD3D", knowledgeBaseId=[first, second])["countsByKind"] == {"source": 2}
    query = "Which marker identifies T cells?"
    hit, = search(client, query, kind="source", knowledgeBaseId=second)["items"]
    assert hit["row"]["id"] == shared
    assert hit["match"]["method"] == "keyword" and hit["match"]["field"] == "passage"
    assert hit["match"]["locator"]
    assert [s["text"] for s in hit["match"]["segments"] if s["match"]] == ["marker", "cells"]
    mobile, = legacy(client, query, knowledgeBaseId=second)
    assert mobile["id"] == shared and mobile["knowledgeBaseId"] == second
    cjk, = search(client, "细胞分裂")["items"]
    assert cjk["row"]["id"] == note_id
    assert {"text": "细胞分裂", "match": True} in cjk["match"]["segments"]
    assert search(client, "Cells", kind="library")["countsByKind"]["library"] == 2


def test_chat_body_scope_and_safe_legacy_projection(client):
    base = library(client, "Observatory")
    chat(client, "@home", "home")
    chat(client, base, "filed")
    data = search(client, "obelisk")
    assert data["countsByKind"] == {"chat": 2}
    assert {item["row"]["target"]["kind"] for item in data["items"]} == {
        "home_chat", "library_chat",
    }
    scoped, = search(client, "obelisk", knowledgeBaseId=base)["items"]
    assert scoped["match"]["field"] == "body" and scoped["row"]["target"]["answerId"] == "filed-a"
    assert legacy(client, "obelisk") == [] and legacy(client, "sundial") == []
    assert search(client, "hiddenrationale")["items"] == []
    session, = legacy(client, "Retrospective")
    assert session["kind"] == "session" and session["id"] == "filed"
    assert session["snippet"] == "Retrospective"
    with service(client).sessions.begin() as db:
        db.get(SessionMessage, "home-u").content = "Pendulum"
        db.get(SessionMessage, "home-a").content = "Another pendulum"
        db.get(KnowledgeSession, "filed").archived = True
    assert search(client, "sundial")["items"] == []
    assert search(client, "pendulum")["countsByKind"] == {"chat": 1}
    client.post("/api/sessions/home/file", json={"knowledgeBaseId": base}).raise_for_status()
    moved, = search(client, "pendulum", knowledgeBaseId=base)["items"]
    assert moved["row"]["target"]["kind"] == "library_chat"
    assert legacy(client, "pendulum") == []


def test_search_refreshes_after_rename_file_trash_restore_delete_and_membership_changes(client):
    base = library(client, "Lab")
    loose = source(client, "Unfiled", "An indelible sentence.")
    loose_note = note(client, "Unfiled", "Temporary note")
    assert search(client, "unfiled")["countsByKind"] == {"source": 1, "note": 1}
    assert not search(client, "unfiled", knowledgeBaseId=base)["items"]
    client.patch(f"/api/notes/{loose_note}", json={"content": "Corrected"}).raise_for_status()
    assert not search(client, "temporary")["items"]
    assert search(client, "corrected")["items"]
    client.patch(f"/api/sources/{loose}", json={"title": "Spectrometer"}).raise_for_status()
    assert search(client, "unfiled")["countsByKind"] == {"note": 1}
    client.post(f"/api/sources/{loose}/file", json={"knowledgeBaseId": base}).raise_for_status()
    assert search(client, "spectrometer", knowledgeBaseId=base)["items"]
    client.post(f"/api/sources/{loose}/trash").raise_for_status()
    assert not search(client, "spectrometer indelible")["items"]
    assert [r["id"] for r in summary(client)["captures"]] == [loose_note]
    client.post(f"/api/trash/source/{loose}/restore").raise_for_status()
    assert search(client, "spectrometer indelible")["items"]
    with service(client).sessions.begin() as db:
        db.delete(db.get(NotebookNote, loose_note))
    assert search(client, "corrected")["items"] == []
    chat(client, base, "filed")
    studio_outputs(client, base)
    client.post(f"/api/knowledge-bases/{base}/trash").raise_for_status()
    query = "lab spectrometer indelible planetarium geology limestone chat"
    assert not search(client, query)["items"]
    data = summary(client)
    assert data["chats"] == data["captures"] == data["outputs"] == []
    client.post(f"/api/trash/library/{base}/restore").raise_for_status()
    assert search(client, "planetarium")["items"]
    assert search(client, "spectrometer")["items"]


def test_current_checked_evidence_and_passages_are_required_before_clipping(client):
    base = library(client, "Temperature")
    origin = source(client, "Heat", "Water vapor pressure changes.", base)
    revision, block = checked_result(client, base, origin)
    result, = search(client, "evaporation", kind="key_result")["items"]
    assert result["match"]["field"] == "sentence"
    assert result["row"]["target"]["resultId"] == "result"
    assert not legacy(client, "evaporation")
    assert search(client, "vapor")["items"]
    sessions = service(client).sessions
    with sessions.begin() as session:
        session.get(ContentBlock, block).payload_json = '{"reference": true}'
    assert search(client, "vapor evaporation")["items"] == []
    assert not summary(client)["keyResults"]
    with sessions.begin() as session:
        session.get(ContentBlock, block).payload_json = "{}"
        session.add(SourceRevision(
            id="replacement", source_id=origin, fingerprint="changed", parser="new",
        ))
        session.flush()
        session.get(SourceIndexHead, origin).revision_id = "replacement"
        session.add(SourceDigest(source_id=origin, revision_id=revision, overview="Old digest"))
        session.get(KeyResultEvidence, "proof").source_content_hash = "different"
    assert not search(client, "vapor evaporation")["items"]
    assert summary(client)["captures"][0]["preview"] != "Old digest"
    with sessions.begin() as session:
        session.get(KeyResultEvidence, "proof").source_content_hash = session.get(
            Source, origin,
        ).content_hash
        session.get(KeyResult, "result").status = "removed"
    assert not search(client, "evaporation")["items"]


def test_studio_heads_plans_conversation_and_verification(client):
    base = library(client, "Output collection")
    chat(client, base, "filed")
    first, latest = studio_outputs(client, base)
    assert search(client, "obsolete")["items"] == []
    found = search(client, "limestone")
    assert found["countsByKind"] == {"output": 1, "saved_answer": 1}
    version, = search(client, "limestone", kind="output")["items"]
    assert version["match"]["field"] == "body"
    target = version["row"]["target"]
    assert target["lineageId"] and target["artifactId"] == latest and target["typeId"] == "report"
    plan, = search(client, "solstices")["items"]
    assert plan["match"]["field"] == "plan" and plan["row"]["target"]["planId"] == "plan"
    discussion, = search(client, "parallax")["items"]
    assert discussion["row"]["target"]["conversationId"] == "conversation"
    assert not search(client, "privatestep")["items"]
    assert not legacy(client, "planetarium solstices astronomy parallax geology")
    unit, = legacy(client, "limestone")
    assert unit["kind"] == "knowledge_unit" and unit["sourceMessageId"] == "filed-a"
    sessions = service(client).sessions
    with sessions.begin() as session:
        conversation = session.get(ArtifactConversation, "conversation")
        workspace = studio.load_workspace(conversation.state_json)
        workspace.works[0].version_id = latest
        workspace.works[0].key = target["lineageId"]
        conversation.state_json = studio.dump_workspace(workspace)
        session.get(ArtifactMessage, "request").text = "Discuss eclipses"
        session.get(Artifact, latest).trashed_at = utc_now()
    assert not search(client, "geology solstices parallax")["items"]
    assert search(client, "eclipses")["items"]
    previous, = summary(client)["outputs"]
    assert previous["target"]["artifactId"] == first
    assert search(client, "obsolete")["items"]
    with sessions.begin() as session:
        session.get(Artifact, latest).trashed_at = None
        session.get(Artifact, latest).content = "tampered"
        session.get(ArtifactConversation, "conversation").archived = True
    assert not search(client, "eclipses geology obsolete tampered")["items"]
    data = summary(client)
    assert not data["outputs"] and data["chats"]
    assert data["issues"][0]["section"] == "outputs"


def test_saved_answer_head_and_migration_visibility(client):
    base = library(client, "Previous")
    chat(client, base, "filed")
    studio_outputs(client, base)
    sessions = service(client).sessions
    with sessions.begin() as session:
        session.add(KnowledgeProposal(
            id="revised", knowledge_base_id=base, session_id="filed", message_id="filed-last",
            title="Revised", content="Basalt", status="accepted",
        ))
        session.flush()
        session.add(KnowledgeUnitRevision(
            id="second", revision_number=2, unit_id="unit", source_proposal_id="revised",
            content="Basalt",
        ))
    assert not search(client, "basalt")["items"]
    with sessions.begin() as session:
        session.get(KnowledgeUnit, "unit").head_revision_id = "second"
    answer, = search(client, "basalt")["items"]
    assert answer["row"]["target"] == {
        "kind": "saved_answer", "libraryId": base, "unitId": "unit",
        "sessionId": "filed", "answerId": "filed-last",
    }
    assert not search(client, "limestone", kind="saved_answer")["items"]
    with sessions.begin() as session:
        session.get(KnowledgeUnitRevision, "second").content = "Granite"
    assert not search(client, "basalt")["items"]
    assert search(client, "granite")["items"]
    with sessions.begin() as session:
        session.add(KeyResultJob(
            id="converted", knowledge_base_id=base, origin_id="unit",
            origin_kind="saved_answer", state="done",
        ))
    assert not search(client, "granite")["items"]
    with sessions.begin() as session:
        session.delete(session.get(KeyResultJob, "converted"))
    assert search(client, "granite")["items"]
    with sessions.begin() as session:
        session.get(KnowledgeUnit, "unit").status = "deprecated"
    assert not search(client, "granite")["items"]


def test_one_embedding_for_passages_and_checked_results_with_honest_highlights(client):
    base = library(client, "Climate")
    origin = source(client, "Convection", "Heat is transported through moving fluid.", base)
    revision, block = checked_result(client, base, origin)
    sessions = service(client).sessions
    embedder = Mock(model_id="model", min_similarity=0.8)
    embedder.encode.return_value = [[1.0, 0.0]]
    service(client).index.embedder = embedder
    with sessions.begin() as session:
        vector_index.store(
            session, source_id=origin, revision_id=revision, model="model",
            vectors=[(block, [1.0, 0.0])],
        )
        vector_index.store_key_results(session, model="model", vectors=[("result", [1.0, 0.0])])
    data = search(client, "warming", knowledgeBaseId=base)
    assert data["indexState"] == "ready"
    assert data["countsByKind"] == {"source": 1, "key_result": 1}
    embedder.encode.assert_called_once_with(["warming"], query=True)
    for item in data["items"]:
        assert item["match"]["method"] == "semantic"
        assert not any(s["match"] for s in item["match"]["segments"])
    for item in search(client, "heat", knowledgeBaseId=base)["items"]:
        assert item["match"]["method"] == "hybrid"
        assert any(s["match"] for s in item["match"]["segments"])
    embedder.encode.return_value = [[0.0, 1.0]]
    assert search(client, "warming")["items"] == []
    with sessions.begin() as session:
        session.add(ProcessingJob(
            id="pending", kind="embed", source_id=origin, revision_id=revision,
            model_id="model", state="queued", dedupe_key="embed",
        ))
    assert search(client, "heat")["indexState"] == "indexing"
    embedder.encode.side_effect = RuntimeError("Model not installed")
    fallback = search(client, "heat")
    assert fallback["indexState"] == "lexical_only" and fallback["items"]


def test_segments_window_real_casing_hyphens_and_semantic_excerpts():
    value = "Cats " + "x " * 100 + "Cats beside Cell–Type markers."
    query = "cell-type cats"
    segments = build_match_segments(
        value, query, search_tokens(query), semantic_only=False, max_chars=40,
    )
    assert [s.text for s in segments if s.match] == ["Cats", "Cell–Type"]
    assert "".join(s.text for s in segments).startswith("…")
    assert sum(len(s.text) for s in segments) <= 40
    phrase = build_match_segments(
        "甲乙丙丁 电话", "乙丙", ["乙丙"], semantic_only=False,
    )
    assert [s.text for s in phrase] == ["甲", "乙丙", "丁 电话"]
    assert not any(s.match for s in build_match_segments(
        value, "Cats", ["cats"], semantic_only=True,
    ))


def test_home_turn_scope_persists_when_reopened(client):
    bases = [library(client, "North"), library(client, "South")]
    service(client).models = gateway(FakeProvider(agent_replies("A short answer.")))
    for base_id in ("@home", bases[0]):
        session_id = client.post(
            f"/api/knowledge-bases/{base_id}/sessions", json={},
        ).raise_for_status().json()["id"]
        ask_turn(
            client, session_id, {"content": "Look here", "knowledgeBaseIds": bases},
            headers=SIDECAR,
        )
        loaded = client.get(f"/api/sessions/{session_id}").raise_for_status().json()
        expected = bases if base_id == "@home" else None
        assert loaded["messages"][-1]["context"]["knowledgeBaseIds"] == expected


@pytest.mark.parametrize("migrate", [True, False])
def test_upgrade_and_bare_metadata_sync_are_incremental_and_atomic(migrate):
    engine = create_database_engine("sqlite+pysqlite:///:memory:")
    sessions = create_session_factory(engine)
    try:
        if migrate:
            run_migrations(engine, Base.metadata, MIGRATIONS[:34])
        else:
            Base.metadata.create_all(engine)
        with sessions.begin() as session:
            session.add_all([
                NotebookNote(id="one", title="Legacy", content="An older draft"),
                NotebookNote(id="two", title="Another", content="Unindexed content"),
            ])
        if migrate:
            history = run_migrations(engine, Base.metadata)
            assert (35, "home_search_index") in [(r.version, r.name) for r in history]
        with sessions.begin() as session:
            assert sync_dirty(session, max_entities=1) == 1
            assert session.scalar(text("SELECT count(*) FROM home_search_dirty")) == 1
            assert sync_dirty(session) == 1
            assert sync_dirty(session) == 0
        with sessions.begin() as session:
            session.get(NotebookNote, "one").title = "Revised"
        with sessions() as session:
            assert sync_dirty(session) == 1
            session.rollback()
        with sessions.begin() as session:
            assert session.scalar(text(
                "SELECT count(*) FROM home_search_fts WHERE home_search_fts MATCH 'legacy'"
            )) == 1
            assert sync_dirty(session) == 1
            assert session.scalar(text(
                "SELECT count(*) FROM home_search_fts WHERE home_search_fts MATCH 'revised'"
            )) == 1
            assert session.scalar(text(
                "SELECT count(*) FROM home_search_fts WHERE home_search_fts MATCH 'legacy'"
            )) == 0
    finally:
        engine.dispose()


def test_semantic_counts_include_sources_beyond_duplicate_passages(client):
    base = library(client, "Archive")
    long_source = source(client, "Long", "A large study.", base)
    other = source(client, "Short", "An independent record.", base)
    embedder = Mock(model_id="local", min_similarity=0.8)
    embedder.encode.return_value = [[1.0, 0.0]]
    service(client).index.embedder = embedder
    with service(client).sessions.begin() as session:
        for source_id, vector in ((long_source, [1.0, 0.0]), (other, [0.9, 0.1])):
            revision_id = session.get(SourceIndexHead, source_id).revision_id
            if source_id == long_source:
                for n in range(1, key_result_index.RANK_DEPTH + 1):
                    session.add(ContentBlock(
                        id=f"extra-{n}", revision_id=revision_id, ordinal=n, kind="paragraph",
                        content=f"Section {n}", locator=f"Page {n}",
                    ))
                session.flush()
            vector_index.store(
                session, source_id=source_id, revision_id=revision_id, model=embedder.model_id,
                vectors=[(key, vector) for key in session.scalars(select(ContentBlock.id).where(
                    ContentBlock.revision_id == revision_id,
                ))],
            )
    data = search(client, "similar", kind="source", limit=1)
    assert data["countsByKind"] == {"source": 2} and data["hasMore"]
    assert data["items"][0]["row"]["id"] == long_source
    embedder.encode.assert_called_once_with(["similar"], query=True)


def test_plan_ids_are_local_to_conversations(client):
    base = library(client, "Drafts")
    ws = workspace(client)
    with service(client).sessions.begin() as session:
        for conversation in ("morning", "evening"):
            state = studio.Workspace(works=[studio.Work(
                key="draft", title="Forecast", spec=studio.WorkSpec(kind="report"),
                plan=studio.PlanRecord(id="draft"),
            )])
            session.add(ArtifactConversation(
                id=conversation, title=conversation, workspace_id=ws, knowledge_base_id=base,
                state_json=studio.dump_workspace(state),
            ))
    results = search(client, "Forecast")["items"]
    assert len({item["row"]["id"] for item in results}) == 2
    assert {item["row"]["target"]["conversationId"] for item in results} == {"morning", "evening"}
    assert {row["id"] for row in summary(client)["outputs"]} == {r["row"]["id"] for r in results}


@pytest.mark.parametrize("stop", [False, True], ids=["save", "interrupt"])
@pytest.mark.parametrize("external_move", [False, True], ids=["file", "other-writer"])
def test_home_turn_ownership_during_save(client, monkeypatch, stop, external_move):
    scope = library(client, "Sources")
    destination = library(client, "Destination")
    session_id = client.post(
        "/api/knowledge-bases/@home/sessions", json={},
    ).raise_for_status().json()["id"]
    url = f"/api/sessions/{session_id}"
    question = {"content": "Look here", "knowledgeBaseIds": [scope]}
    filing = {"knowledgeBaseId": destination}
    knowledge = service(client)
    knowledge.models = gateway(FakeProvider(agent_replies("A short answer.")))
    create_turn = knowledge.create_session_turn
    saving, resume = Event(), Event()

    def pause_before_commit(key, payload, hear):
        def listen(event):
            if event["type"] == "saving":
                saving.set()
                assert resume.wait(15)
            hear(event)

        return create_turn(key, payload, listen)

    monkeypatch.setattr(knowledge, "create_session_turn", pause_before_commit)
    enqueue = Mock()
    monkeypatch.setattr(key_result_origins, "enqueue_answer", enqueue)
    with ThreadPoolExecutor(max_workers=1) as pool:
        response = pool.submit(client.post, url + "/messages/stream", json=question)
        try:
            assert saving.wait(15)
            if external_move:
                # A separate writer would not share this process's active answer registry.
                with knowledge.sessions.begin() as session:
                    session.get(KnowledgeSession, session_id).knowledge_base_id = destination
            else:
                rejected = client.post(url + "/file", json=filing)
                assert rejected.status_code == 409
                assert rejected.json()["detail"] == (
                    "Wait for the current answer to finish before filing this conversation."
                )
            if stop:
                client.post(url + "/answer/stop").raise_for_status()
        finally:
            resume.set()
        event, payload = read_events(response.result(timeout=15).raise_for_status())[-1]

    enqueue.assert_not_called()
    saved = client.get(url).raise_for_status().json()
    if external_move:
        assert event == "error" and payload["status"] == 409
        assert saved["knowledgeBaseId"] == destination and not saved["messages"]
    else:
        assert event == ("stopped" if stop else "done")
        assert saved["knowledgeBaseId"] == "@home"
        assert len(saved["messages"]) == (1 if stop else 2)
        assert saved["messages"][-1]["context"]["knowledgeBaseIds"] == [scope]
        client.post(url + "/file", json=filing).raise_for_status()
    stale = client.post(url + "/messages/stream", json={
        **question, "expectedKnowledgeBaseId": "@home",
    })
    assert stale.status_code == 409


def test_delete_forever_purges_tokens_without_another_search(client):
    key = note(client, "Private", "confidentialword")
    assert search(client, "confidentialword")["items"]
    trash = client.app.state.trash_service
    trash.trash_note(key)
    trash.delete_forever("note", key)
    with service(client).sessions() as session:
        assert not session.execute(text(
            "SELECT * FROM home_search_fts WHERE home_search_fts MATCH 'confidentialword'"
        )).all()
        assert not session.scalar(text(
            "SELECT 1 FROM home_search_rows WHERE kind = 'note' AND entity_id = :id"
        ), {"id": key})


def test_child_delete_purges_immediately_and_rebuilds_survivors(client):
    base = library(client, "Collection")
    chat(client, base, "filed")
    previous, latest = studio_outputs(client, base)
    assert search(client, "geology sundial")["countsByKind"] == {"chat": 1, "output": 1}
    matches = text(
        "SELECT count(DISTINCT entity_id) FROM home_search_fts "
        "WHERE home_search_fts MATCH 'geology OR sundial'"
    )
    sessions = service(client).sessions
    with sessions() as session:
        session.delete(session.get(SessionMessage, "filed-u"))
        session.delete(session.get(Artifact, latest))
        session.flush()
        assert session.scalar(matches) == 0
        session.rollback()
    with sessions.begin() as session:
        assert session.scalar(matches) == 2
        session.delete(session.get(SessionMessage, "filed-u"))
        session.delete(session.get(Artifact, latest))
    with sessions() as session:
        assert session.scalar(matches) == 0
    version, = search(client, "obsolete")["items"]
    assert version["row"]["target"]["artifactId"] == previous
    assert search(client, "obelisk")["countsByKind"] == {"chat": 1}
    assert not search(client, "geology sundial")["items"]


def test_search_limits_backlog_excludes_stale_matches_and_uses_owner_index(client):
    key = note(client, "Edited", "beforechange")
    assert search(client, "beforechange")["items"]
    sessions = service(client).sessions
    with sessions.begin() as session:
        session.add_all([
            NotebookNote(id=f"new-{i}", title="Imported", content="Many notes")
            for i in range(SYNC_PER_SEARCH + 1)
        ])
        session.flush()
        session.get(NotebookNote, key).content = "afterchange"
    first = search(client, "beforechange")
    assert first["indexState"] == "indexing" and not first["items"]
    with sessions() as session:
        assert session.scalar(text("SELECT count(*) FROM home_search_dirty")) == 2
        assert session.scalar(text(
            "SELECT 1 FROM home_search_fts WHERE home_search_fts MATCH 'beforechange'"
        ))
        purge, _ = home_search_purge_sql("kind='note' AND entity_id=:key")
        plan = session.execute(text("EXPLAIN QUERY PLAN " + purge), {"key": key})
        assert any("idx_home_search_rows_owner" in row.detail for row in plan)
    second = search(client, "afterchange")
    assert second["indexState"] == "lexical_only" and second["items"][0]["row"]["id"] == key
    with sessions() as session:
        assert not session.scalar(text(
            "SELECT 1 FROM home_search_fts WHERE home_search_fts MATCH 'beforechange'"
        ))
        assert session.scalar(text(
            "SELECT count(*) FROM home_search_rows r JOIN home_search_fts f "
            "ON f.rowid=r.fts_rowid AND f.kind=r.kind AND f.entity_id=r.entity_id "
            "AND f.sub_id=r.sub_id AND f.field=r.field"
        )) == session.scalar(text("SELECT count(*) FROM home_search_fts"))


def test_bad_chat_metadata_does_not_break_other_facets(client, monkeypatch):
    base = library(client, "Records")
    chat(client, base, "filed")
    source_id = source(client, "Guide", "The obelisk is tall.", base)
    with service(client).sessions.begin() as session:
        message = session.get(SessionMessage, "filed-a")
        message.context_json = "{"
        message.citations_json = "null"
    annotate = Mock(wraps=home_service._annotate_chat)
    monkeypatch.setattr(home_service, "_annotate_chat", annotate)
    sources = search(client, "obelisk", kind="source")
    assert sources["countsByKind"] == {"chat": 1, "source": 1}
    assert [hit["row"]["id"] for hit in sources["items"]] == [source_id]
    annotate.assert_not_called()
    hits = search(client, "obelisk", kind="all")["items"]
    by_kind = {hit["row"]["kind"]: hit["row"] for hit in hits}
    assert by_kind["capture"]["id"] == source_id
    assert by_kind["chat"]["meta"] is None and by_kind["chat"]["state"] is None
    assert by_kind["chat"]["target"]["answerId"] == "filed-a"
    annotate.assert_called_once()


def test_studio_conversation_cannot_vote_for_another_library_lineage(client):
    first, second = library(client, "Reports"), library(client, "Discussions")
    chat(client, first, "filed")
    old, current = studio_outputs(client, first)
    sessions = service(client).sessions
    with sessions.begin() as session:
        artifact = session.get(Artifact, current)
        lineage = artifact.lineage_id
        session.add(ArtifactConversation(
            id=lineage, workspace_id=artifact.workspace_id, knowledge_base_id=second,
            title="Geology specimens",
        ))
    assert not search(client, "specimens", knowledgeBaseId=first)["items"]
    discussion, = search(client, "specimens")["items"]
    assert discussion["row"]["target"]["conversationId"] == lineage
    hits = search(client, "geology")["items"]
    assert len(hits) == len({hit["row"]["id"] for hit in hits}) == 2
    assert {hit["row"]["target"]["libraryId"] for hit in hits} == {first, second}
    assert search(client, "limestone", kind="output")["items"]
    # A stale version's body hit cannot be attached to the eligible current head.
    with sessions.begin() as session:
        session.execute(text(
            "UPDATE home_search_fts SET sub_id=:old "
            "WHERE kind='output' AND field='body' AND sub_id=:current"
        ), {"old": old, "current": current})
    assert not search(client, "limestone", kind="output")["items"]


def test_first_sync_rollback_and_partial_trigger_installation_are_recoverable():
    engine = create_database_engine("sqlite+pysqlite:///:memory:")
    sessions = create_session_factory(engine)
    try:
        Base.metadata.create_all(engine)
        with sessions.begin() as session:
            session.add(NotebookNote(id="first", title="Initial", content="First entry"))
        with sessions() as session:
            assert sync_dirty(session) == 1
            assert home_search_schema_complete(session.connection())
            session.rollback()
        with sessions.begin() as session:
            assert sync_dirty(session) == 1
            assert home_search_schema_complete(session.connection())
            session.get(NotebookNote, "first").content = "Changed"
        with sessions.begin() as session:
            assert sync_dirty(session) == 1
            assert session.scalar(text(
                "SELECT 1 FROM home_search_fts WHERE home_search_fts MATCH 'changed'"
            ))
            session.execute(text("DROP TRIGGER home_search_notebook_notes_insert"))
            session.add(NotebookNote(id="second", title="Another", content="Overlooked"))
        with sessions.begin() as session:
            assert not home_search_schema_complete(session.connection())
            assert sync_dirty(session) == 2
            assert home_search_schema_complete(session.connection())
            assert session.scalar(text(
                "SELECT count(*) FROM home_search_fts WHERE home_search_fts MATCH 'overlooked'"
            )) == 1
            assert sync_dirty(session) == 0
    finally:
        engine.dispose()


def test_archived_origin_keeps_only_the_saved_unit_target(client):
    base = library(client, "Archive")
    chat(client, base, "filed")
    studio_outputs(client, base)
    answer, = search(client, "limestone", kind="saved_answer")["items"]
    assert answer["row"]["target"]["answerId"] == "filed-a"
    with service(client).sessions.begin() as session:
        session.get(KnowledgeSession, "filed").archived = True
    answer, = search(client, "limestone", kind="saved_answer")["items"]
    assert answer["row"]["target"] == {
        "kind": "saved_answer", "libraryId": base, "unitId": "unit",
        "sessionId": None, "answerId": None,
    }
    mobile, = legacy(client, "limestone")
    assert mobile["sourceSessionId"] is None and mobile["sourceMessageId"] is None


def test_unicode_title_prefix_and_body_highlights_preserve_original_offsets(client):
    key = note(client, "Économie", "Earlier text. " * 50 + "Straße café cafe\u0301")
    for query in ("éco", "eco"):
        hit, = search(client, query)["items"]
        assert hit["row"]["id"] == key and hit["match"]["field"] == "title"
        assert hit["match"]["segments"][0] == {"text": "Éco", "match": True}
    hit, = search(client, "cafe")["items"]
    segments = hit["match"]["segments"]
    assert segments[0]["text"].startswith("…")
    assert [s["text"] for s in segments if s["match"]] == ["café", "cafe\u0301"]
    hit, = search(client, "strasse cafe")["items"]
    assert {"text": "Straße café", "match": True} in hit["match"]["segments"]
