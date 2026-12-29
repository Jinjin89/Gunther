"""Ask v4 through the desktop stream, provider wire, and committed SQLite transcript."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from unittest.mock import Mock

import pytest
from fake_models import FakeProvider, agent_replies, gateway, is_keeping_brief, model
from fastapi.testclient import TestClient
from test_models import KEY, SIDECAR, settings_for

from evals.sse import read_events
from gunther.ask_transcript import AskTranscriptStore
from gunther.brief import load
from gunther.context import ContextLimits
from gunther.main import create_app
from gunther.models import KnowledgeSession, SessionMessage, ToolApproval
from gunther.schemas import WebSearchOut, WebSearchSourceOut

ANSWER = {"action": "answer"}
READING = "The first interval lasted twelve minutes."
CLAIM = "The first interval lasted twelve minutes [1]."
QUERIES = ["public timetable", "regional observations", "historic crossings"]
SEARCH = {"action": "search_web", "queries": QUERIES}


@pytest.fixture
def fake():
    return FakeProvider(agent_replies(CLAIM, ANSWER))


@pytest.fixture
def client(tmp_path, fake):
    settings = settings_for(tmp_path, deepseek_api_key=KEY, tavily_api_key="tvly-test-000000000001")
    with TestClient(create_app(settings, model_client_factory=fake.factory)) as http:
        http.headers.update(SIDECAR)
        workspace = http.get("/api/workspace/bootstrap").raise_for_status().json()
        http.headers["X-Gunther-Workspace-Id"] = workspace["workspaceId"]
        yield http


@pytest.fixture
def service(client, monkeypatch):
    # Control brief scheduling in transcript tests. Exercise the real worker separately.
    backend = client.app.state.knowledge_service
    monkeypatch.setattr(backend, "_schedule_brief", Mock())
    return backend


def session(client, *notes):
    base = "@home"
    ids = []
    if notes:
        base = client.post("/api/knowledge-bases", json={
            "title": "Time log", "question": "How long?", "description": "Timings",
        }).raise_for_status().json()["id"]
        for index, note in enumerate(notes):
            source = client.post("/api/sources", json={
                "kind": "note", "knowledgeBaseId": base, "title": f"Interval {index + 1}",
                "content": note,
            }).raise_for_status().json()
            ids.append(source["source"]["id"])
    created = client.post(
        f"/api/knowledge-bases/{base}/sessions", json={"selectedSourceIds": ids},
    ).raise_for_status().json()
    return created["id"], ids


def turn(client, sid, content="How long was the first interval?", *, headers=None, **options):
    response = client.post(
        f"/api/sessions/{sid}/messages/stream", headers=headers,
        json={"content": content, **options},
    )
    events = read_events(response.raise_for_status())
    assert events[-1][0] == "done", events
    return events, events[-1][1]["assistantMessage"]


def records(service, sid):
    with service.sessions() as db:
        rows = AskTranscriptStore.load_epoch(db, sid)
    assert rows
    return rows


def ask_requests(fake):
    return [req["messages"] for req in fake.requests if req.get("tools")]


def test_one_wire_trajectory_expands_preview_reads_figure_and_marks_only_citations(
    client, service, fake, monkeypatch,
):
    sid, _ = session(client, READING)
    monkeypatch.setattr(service, "preload_scope_evidence", lambda *args, **kw: ([], ""))
    reader = Mock(return_value=(None, "Clock dial shows twelve ticks.", "Figure 2"))
    monkeypatch.setattr(service, "_ask_figure_reader", lambda scope: reader)
    fake.replies[:] = [agent_replies(
        CLAIM + " The clock was red [1].",
        {"action": "search_library", "query": "interval"},
        {"action": "outline", "ref": 1},
        {"action": "read_source", "ref": 1},
        {"action": "look_figure", "args": {"figure_id": "dial", "ref": 1}},
        ANSWER,
        checked={"sentences": [{"n": 2, "verdict": "not", "support": []}]},
    )]
    _, message = turn(client, sid)
    assert message["content"] == CLAIM + " The clock was red [?]."
    assert message["context"]["verificationStatus"] == "complete"
    assert message["context"]["checked"]
    reader.assert_called_once()
    opened, hits, outline, read, figure, audit = ask_requests(fake)
    for earlier, later in zip(
        [opened, hits, outline, read, figure], [hits, outline, read, figure, audit], strict=True,
    ):
        assert earlier == later[:len(earlier)]
    assert READING in hits[-1]["content"] and READING in read[-1]["content"]
    assert "Clock dial shows twelve ticks." in figure[-1]["content"]
    assert '"draftHash"' in audit[-1]["content"]
    assert audit[-2]["content"].endswith("The clock was red [1].")
    assert [c.name for row in records(service, sid) for c in row.item.calls] == [
        "search_library", "outline", "read_source", "look_figure",
    ]


def test_selected_notes_are_preloaded_once_and_audit_forks_are_private(client, service, fake):
    other = "The remaining interval lasted eight minutes."
    sid, _ = session(client, READING, other)
    _, first = turn(client, sid)
    _, second = turn(client, sid, "Repeat that duration.")
    assert first["context"]["checked"] and second["context"]["checked"]
    opened, audit, followup, _ = ask_requests(fake)
    assert "<selected_sources>" in opened[-1]["content"]
    for passage in (READING, other):
        assert opened[-1]["content"].count(passage) == 1
        assert sum(item["content"].count(passage) for item in followup) == 1
    assert followup[:len(opened)] == opened
    assert followup[len(opened)] == audit[-2]
    assert "draftHash" not in str(followup)
    assert [row.item.kind for row in records(service, sid)] == [
        "user", "assistant", "user", "assistant",
    ]


def test_source_preload_falls_back_to_the_map_when_the_encoded_step_is_too_large(
    client, service, fake, monkeypatch,
):
    sid, _ = session(client, READING)
    measure = service.models.measure_step
    staged = []

    def measure_staging(info, request):
        estimate = measure(info, request)
        if any("<selected_sources>" in item.content for item in request.items):
            staged.append(request.items[-1])
            return replace(estimate, input=100_000)
        return estimate

    monkeypatch.setattr(service.models, "context_limits", lambda _: ContextLimits(window=32_000))
    monkeypatch.setattr(service.models, "measure_step", measure_staging)
    fake.replies[:] = [agent_replies("Which observation?", ANSWER)]
    turn(client, sid)
    assert staged and READING in staged[0].content
    first = ask_requests(fake)[0][-1]["content"]
    assert READING not in first and "<selected_sources>" not in first
    opening = records(service, sid)[0]
    assert opening.deps.refs == frozenset()
    assert opening.deps.block_ids == frozenset()
    assert READING not in opening.item.content


def test_draft_plan_check_and_explicit_fix_reuse_the_unmodified_generation_prefix(
    client, service, fake,
):
    sid, _ = session(client, READING)
    plan = [{"id": "time", "text": "Check the interval", "state": "open", "refs": []}]
    provisional = "I will inspect the timings."
    fake.replies[:] = [
        {"content": provisional, "calls": [{"name": "plan", "arguments": {"items": plan}}]},
        agent_replies("It lasted an hour [1].", ANSWER, checked={
            "sentences": [{"n": 1, "support": [], "verdict": "not"}],
        }),
    ]
    events, first = turn(client, sid)
    [draft] = [data for name, data in events if name == "draft_to_step"]
    assert draft["text"] == provisional
    assert any(data.get("draftId") == draft["draftId"] for name, data in events if name == "text")
    assert [data["items"] for name, data in events if name == "plan_update"] == [plan]
    assert [data["state"] for name, data in events if name == "checking"] == [
        "running", "done",
    ]
    assert first["content"] == "It lasted an hour [?]."
    _, written, audit = ask_requests(fake)
    fake.replies[:] = [agent_replies(CLAIM, ANSWER)]
    _, repaired = turn(client, sid, "Fix them", fixMessageId=first["id"])
    assert repaired["content"] == CLAIM
    followup = ask_requests(fake)[3]
    assert followup[:len(written)] == written
    assert followup[-2] == audit[-2]
    repair = json.loads(followup[-1]["content"].splitlines()[1])["repair"]
    assert repair["message_id"] == first["id"]
    assert "It lasted an hour" in repair["claims"][0]["text"]
    assert repair["claims"][0]["n"] == 1
    assert "draftHash" not in str(followup)
    assert records(service, sid)[-1].item.content == CLAIM


@pytest.fixture
def searches(service, monkeypatch):
    sent = []

    def search(query):
        sent.append(query)
        return WebSearchOut(
            query=query, mode="tavily", answer="",
            sources=[WebSearchSourceOut(
                title=query, url=f"https://example.org/timing/{len(sent)}", snippet=READING,
            )],
        )

    monkeypatch.setattr(service.web_search, "search", search)
    return sent


def test_clean_home_dispatches_one_batch_without_an_approval(client, fake, service, searches):
    sid, _ = session(client)
    fake.replies[:] = [agent_replies(CLAIM, SEARCH, ANSWER)]
    events, answer = turn(client, sid, web=True, useTools=False)
    assert searches == QUERIES
    assert not any(name == "approval" for name, _ in events)
    assert not answer["context"].get("pendingApproval")
    assert answer["citations"][0]["kind"] == "web"
    assert [row.item.kind for row in records(service, sid)] == [
        "user", "assistant", "tool_result", "assistant",
    ]


def pause_for_search(client, sid, fake, service):
    fake.replies[:] = [agent_replies(CLAIM, SEARCH, ANSWER)]
    events, paused = turn(client, sid, web=True, useTools=False)
    [card] = [data["approval"] for name, data in events if name == "approval"]
    assert card == paused["context"]["pendingApproval"]
    assert card["kind"] == "web_search" and card["payload"]["queries"] == QUERIES
    [call] = records(service, sid)[-1].item.calls
    assert call.name == "search_web" and call.arguments["queries"] == QUERIES
    with service.sessions() as db:
        row = db.get(ToolApproval, card["id"])
        assert row.status == "pending" and row.payload_digest == card["payloadDigest"]
        saved = json.loads(db.get(SessionMessage, paused["id"]).context_json)
        assert saved["pending_approval"]["id"] == card["id"]
        assert saved["pending_approval"]["payloadDigest"] == card["payloadDigest"]
        assert saved["action_resume"]["checkpoint"]["pending_call_id"] == call.call_id
    return card


def test_private_batch_commits_one_card_and_resumes_only_reviewed_queries_once(
    client, service, fake, searches,
):
    sid, _ = session(client, READING)
    card = pause_for_search(client, sid, fake, service)
    checkpoint = records(service, sid)
    assert not searches
    approved = [QUERIES[0], "local timetable"]
    review = client.post(f"/api/tools/approvals/{card['id']}/decision", json={
        "decision": "approve", "expectedDigest": card["payloadDigest"], "approvedQueries": approved,
    }).raise_for_status().json()
    assert review["payload"]["queries"] == approved
    assert review["payloadDigest"] != card["payloadDigest"]
    url = f"/api/sessions/{sid}/approvals/{card['id']}/resume"
    events = read_events(client.post(url).raise_for_status())
    assert events[-1][0] == "done", events
    answer = events[-1][1]["assistantMessage"]
    assert not answer["context"]["toolsEnabled"]
    assert not answer["context"].get("pendingApproval")
    assert answer["content"] == CLAIM
    resumed = records(service, sid)
    assert resumed[:len(checkpoint)] == checkpoint
    result = resumed[len(checkpoint)].item
    assert result.kind == "tool_result" and result.call_id == checkpoint[-1].item.calls[0].call_id
    assert "local timetable" in result.content and QUERIES[1] not in result.content
    assert client.post(url).is_error
    assert searches == approved


def test_mobile_denial_closes_the_call_without_a_desktop_pause(client, fake, service, searches):
    sid, _ = session(client, READING)
    auth = client.app.state.device_auth
    pairing = auth.create_pairing_session(("api:access",), 60)
    device = auth.exchange_pairing_code(
        pairing.pairing_id, pairing.pairing_code, "Paired tablet", "ios",
    )
    client.headers.pop("X-Gunther-Token")
    mobile = {"Authorization": f"Bearer {device.access_token}"}
    fake.replies[:] = [agent_replies(CLAIM, SEARCH, ANSWER)]
    events, answer = turn(client, sid, web=True, headers=mobile)
    assert not searches and not answer["context"].get("pendingApproval")
    assert answer["content"] == CLAIM
    assert not {"approval", "checking", "draft_to_step", "plan_update"} & {n for n, _ in events}
    result = records(service, sid)[-2].item
    assert result.kind == "tool_result" and result.is_error
    assert "desktop" in result.content.lower()
    assert ask_requests(fake)[1][-1]["content"] == result.content


def test_narrowing_unseen_scope_keeps_the_same_durable_prefix(client, service, fake, monkeypatch):
    # Offer the map only. Neither source was staged, retrieved, nor read.
    monkeypatch.setattr(service, "preload_scope_evidence", lambda *args, **kw: ([], ""))
    sid, ids = session(client, READING, "The last interval lasted seven minutes.")
    fake.replies[:] = [agent_replies("Which chart?", ANSWER)]
    turn(client, sid, "Can you clarify?")
    before = records(service, sid)
    assert all(not row.deps.source_ids for row in before)
    _, message = turn(client, sid, "The timing chart.", selectedSourceIds=ids[:1])
    after = records(service, sid)
    assert after[:len(before)] == before
    assert not message["context"].get("rebuiltNotice")


def test_removing_exposed_content_cuts_the_epoch_and_expires_the_approval(
    client, service, fake, searches,
):
    excluded = "The sealed value is 457."
    sid, ids = session(client, READING, excluded)
    card = pause_for_search(client, sid, fake, service)
    old = records(service, sid)
    assert ids[1] in old[0].deps.source_ids and excluded in old[0].item.content
    _, answer = turn(client, sid, "Only discuss the remaining interval.", selectedSourceIds=ids[:1])
    new = records(service, sid)
    assert new[0].epoch_id != old[0].epoch_id
    assert answer["context"]["rebuiltNotice"]
    assert excluded not in str(ask_requests(fake)[1])
    assert all(ids[1] not in row.deps.source_ids for row in new)
    assert not searches
    with service.sessions() as db:
        assert db.get(ToolApproval, card["id"]).status == "expired"


def test_branch_replays_only_the_chosen_closed_turn_and_compacts_under_pressure(
    client, service, fake, monkeypatch,
):
    sid, _ = session(client, READING)
    _, answer = turn(client, sid)
    first = records(service, sid)
    turn(client, sid, "This sibling-only question must never reach the branch.")
    parent = records(service, sid)
    branch = client.post(
        f"/api/sessions/{sid}/messages/{answer['id']}/branch",
    ).raise_for_status().json()["id"]
    fork = records(service, branch)
    assert [row.item for row in fork] == [row.item for row in first]
    assert fork[0].epoch_id != first[0].epoch_id
    assert "sibling-only" not in str(fork)

    # An old, oversized observation is private. The published exchange easily fits.
    measure = service.models.measure_step

    def constrained(info, request):
        cost = measure(info, request)
        if any("<selected_sources>" in item.content for item in request.items):
            return replace(cost, input=100_000)
        return cost

    monkeypatch.setattr(service.models, "context_limits", lambda _: ContextLimits(window=32_000))
    monkeypatch.setattr(service.models, "measure_step", constrained)
    turn(client, branch, "What did we learn?")
    compacted = records(service, branch)
    snapshot = compacted[0]
    assert snapshot.epoch_id != fork[0].epoch_id
    assert snapshot.event_type == "compaction" and snapshot.item.kind == "user"
    data = json.loads(snapshot.item.content.split("\n", 1)[1])
    assert data["publishedTurns"] == [{
        "question": "How long was the first interval?", "answer": CLAIM,
    }]
    assert data["survivingRefs"] == [1]
    assert all(message["role"] != "assistant" for message in ask_requests(fake)[-2])
    assert records(service, sid) == parent


def test_brief_analysis_can_still_be_running_when_the_turn_is_published(
    client, fake, monkeypatch,
):
    service = client.app.state.knowledge_service
    started, release, finished = Event(), Event(), Event()
    ask = model()
    analysis = model("deepseek-pro")
    service.models = gateway(fake, ask, analysis, roles={
        "ask": (ask.ref, "high"), "analysis": (analysis.ref, "low"),
    })
    original = service.refresh_brief

    def observe(sid):
        try:
            return original(sid)
        finally:
            finished.set()

    def brief(request):
        started.set()
        assert release.wait(10)
        return {"goal": "Check timings"}

    monkeypatch.setattr(service, "refresh_brief", observe)
    fake.replies[:] = [agent_replies(CLAIM, ANSWER, brief=brief)]
    sid, _ = session(client, READING)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(turn, client, sid)
        try:
            assert started.wait(5)
            _, answer = pending.result(timeout=5)
            assert not finished.is_set()
            assert service.brief(sid).through_message_id is None
        finally:
            release.set()
        assert finished.wait(5)
    [keeper] = [request for request in fake.requests if is_keeping_brief(request)]
    assert keeper["model"] == analysis.model_id
    assert service.brief(sid).through_message_id == answer["id"]


def test_brief_retries_a_missing_analysis_role_and_excludes_computed_claims(
    client, service, fake,
):
    sid, _ = session(client, READING)
    ask = model()
    service.models = gateway(fake, ask, roles={"ask": (ask.ref, "high")})
    _, answer = turn(client, sid)
    gap = service.refresh_brief(sid)
    assert gap.error and "Analysis" in gap.error and gap.through_message_id is None
    assert not any(is_keeping_brief(request) for request in fake.requests)
    with service.sessions.begin() as db:
        saved = load(db.get(KnowledgeSession, sid).brief_json)
        assert answer["id"] in saved.gaps
        message = db.get(SessionMessage, answer["id"])
        context = json.loads(message.context_json)
        [claim] = context["coverage"]["claims"]
        assert claim["verdict"] == "supported"
        claim["computed"] = True
        message.context_json = json.dumps(context)
    service.models = gateway(fake)
    fake.replies[:] = [agent_replies(CLAIM, ANSWER, brief={
        "settled": [{"text": READING, "by": "sources", "refs": [1]}],
    })]
    refreshed = service.refresh_brief(sid)
    assert refreshed.error is None and refreshed.through_message_id == answer["id"]
    assert refreshed.settled == []
    with service.sessions() as db:
        assert answer["id"] not in load(db.get(KnowledgeSession, sid).brief_json).gaps


def test_mixed_library_and_web_approval_resume_preserves_hits_and_key_result_leads(
    client, service, fake, searches, monkeypatch,
):
    from gunther.artifact_workspace import evidence_from_citation
    from gunther.evidence import KeyResultMatch, Tool
    from gunther.models import SourceIndexHead
    from gunther.schemas import ConversationCitationOut

    sid, created_sources = session(client, READING)
    real_source = created_sources[0]
    with service.sessions() as db:
        real_rev = db.get(SourceIndexHead, real_source).revision_id
    monkeypatch.setattr(service, "preload_scope_evidence", lambda *a, **kw: ([], None))

    def lib_hit(n):
        return evidence_from_citation(ConversationCitationOut(
            id=f"p_{n}", source_id=real_source, source_title=f"Mix hit {n}",
            quote=f"Observation {n}", locator=f"Para {n}", status="provisional", confidence=1,
            block_id=f"b_{n}", source_revision_id=real_rev,
        ))

    first, second = lib_hit(1), lib_hit(2)
    lib_tool = Tool(
        "search_library", "Recorded passages", lambda _: [first, second], "library",
        key_results=lambda _: [
            KeyResultMatch("lead_1", "Saved key result sentence.", ((first,),)),
        ],
    )
    monkeypatch.setattr(service, "_library_tool", lambda *args, **kwargs: lib_tool)
    fake.replies[:] = [agent_replies(
        "Claim from passage [1] and web [3].",
        {"action": "search_library", "query": "mixed trial"},
        SEARCH,
        ANSWER,
    )]
    events, paused = turn(client, sid, web=True, useTools=False)
    [card] = [data["approval"] for name, data in events if name == "approval"]
    assert card["kind"] == "web_search"

    client.post(f"/api/tools/approvals/{card['id']}/decision", json={
        "decision": "approve", "expectedDigest": card["payloadDigest"],
        "approvedQueries": card["payload"]["queries"],
    }).raise_for_status()
    resumed = read_events(
        client.post(f"/api/sessions/{sid}/approvals/{card['id']}/resume").raise_for_status(),
    )
    assert resumed[-1][0] == "done", resumed
    answer = resumed[-1][1]["assistantMessage"]
    searched_titles = [h["title"] for h in answer["context"]["searched"]]
    assert "Mix hit 2" in searched_titles
    assert any(t in QUERIES for t in searched_titles)
    assert answer["context"]["keyResultsUsed"] == [
        {"id": "lead_1", "text": "Saved key result sentence.", "refs": [1]},
    ]
    reopened = client.get(f"/api/sessions/{sid}").raise_for_status().json()
    assert reopened["messages"][-1]["context"]["searched"] == answer["context"]["searched"]
    assert reopened["messages"][-1]["context"]["keyResultsUsed"] == (
        answer["context"]["keyResultsUsed"]
    )

