"""Auto-approve permission mode, clean approval summaries and step targets."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fake_models import agent_replies, model
from test_ask_v4_agent import (
    ANSWER,
    CLAIM,
    QUERIES,
    READING,
    SEARCH,
    session,
    turn,
)
from test_ask_v4_agent import client as client
from test_ask_v4_agent import fake as fake
from test_ask_v4_agent import searches as searches
from test_ask_v4_agent import service as service

from evals.sse import read_events
from gunther.agent import effective_profile_digest
from gunther.ask_turns import AskFailure
from gunther.evidence import Evidence, Toolbox
from gunther.models import KnowledgeSession, ToolApproval
from gunther.schemas import CreateSessionMessageInput
from gunther.tools import mcp_client, python_tool
from gunther.tools.registry import (
    Reach,
    ToolCall,
    ToolContext,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    build_tool_registry,
    decide_approval,
)

MATRIX = [
    # (kind, is_write, clean, mode, paired, expected)
    ("web_search", False, True, "ask", False, "allow"),
    ("web_search", False, False, "ask", False, "review"),
    ("web_search", False, False, "auto", False, "allow"),
    ("web_search", False, True, "auto", True, "allow"),
    ("web_search", False, False, "auto", True, "deny"),
    ("web_url", False, True, "ask", False, "allow"),
    ("web_url", False, False, "ask", False, "review"),
    ("web_url", False, False, "auto", False, "allow"),
    ("web_url", False, False, "auto", True, "deny"),
    ("mcp_call", False, True, "ask", False, "allow"),
    ("mcp_call", False, False, "ask", False, "review"),
    ("mcp_call", False, False, "auto", False, "allow"),
    ("mcp_call", False, False, "auto", True, "deny"),
    ("mcp_call", True, True, "ask", False, "review"),
    ("mcp_call", True, True, "auto", False, "review"),
    ("mcp_call", True, True, "auto", True, "deny"),
    ("packages_lookup", False, True, "ask", False, "allow"),
    ("packages_lookup", False, False, "ask", False, "review"),
    ("packages_lookup", False, False, "auto", False, "allow"),
    ("packages_lookup", False, False, "auto", True, "deny"),
    ("packages", False, True, "ask", False, "review"),
    ("packages", False, True, "auto", False, "review"),
    ("packages", False, True, "auto", True, "deny"),
    ("command", False, True, "ask", False, "review"),
    ("command", False, True, "auto", False, "review"),
    ("command", False, True, "auto", True, "deny"),
    ("export_folder", False, True, "ask", False, "review"),
    ("export_folder", False, True, "auto", False, "review"),
    ("export_folder", False, True, "auto", True, "deny"),
    ("save_library", False, True, "ask", False, "review"),
    ("save_library", False, True, "auto", False, "review"),
    ("save_library", False, True, "auto", True, "deny"),
    ("organize", False, True, "ask", False, "review"),
    ("organize", False, True, "auto", False, "review"),
    ("organize", False, True, "auto", True, "deny"),
    ("unknown_kind", False, True, "auto", False, "review"),
    ("unknown_kind", False, True, "auto", True, "deny"),
]


@pytest.mark.parametrize(
    ("kind", "is_write", "clean", "mode", "paired", "expected"), MATRIX,
)
def test_decide_approval_matrix(kind, is_write, clean, mode, paired, expected):
    assert decide_approval(
        kind, mode=mode, clean=clean, is_write=is_write, paired=paired,
    ) == expected


def test_auto_mode_allows_tainted_web_url_and_still_validates_public_url(tmp_path):
    called = []
    ctx = ToolContext(
        work_root=tmp_path,
        use_web=True,
        tainted_by_external=True,
        approval_mode="auto",
    )
    registry = ToolRegistry(ctx)
    registry.register(ToolSpec(
        "web.fetch",
        "Fetch URL",
        {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
        frozenset({Reach.WEB}),
        lambda _ctx, args: (called.append(args["url"]), ToolResult(note="ok"))[1],
        "fetch",
        given_urls_only=True,
    ))
    result = registry.call(ToolCall("web.fetch", {"url": "https://example.org/paper"}))
    assert result.error is None and result.pending_approval is None
    assert called == ["https://example.org/paper"]

    # Localhost / non-public URL validation is still enforced in auto mode.
    blocked = registry.call(ToolCall("web.fetch", {"url": "ftp://example.org/file"}))
    assert blocked.error is not None and len(called) == 1

    # Disabled web capability is never bypassed by auto mode.
    ctx.use_web = False
    disabled = registry.call(ToolCall("web.fetch", {"url": "https://example.org/other"}))
    assert disabled.error and "off" in disabled.error.lower()


def test_auto_mode_mcp_and_packages_gates(tmp_path, monkeypatch):
    executed = []
    paused = []

    class DummyContext:
        approval_mode = "auto"
        tainted_by_external = True
        is_paired_device = False

        def begin_run(self, *_args, **_kwargs):
            return "run-1"

        def update_run(self, _run_id, **kwargs):
            paused.append(kwargs.get("status"))

        def approval(self, kind, title, payload, run_id=None):
            return ToolResult(pending_approval={
                "kind": kind, "title": title, "payload": payload, "runId": run_id,
            })

    monkeypatch.setattr(mcp_client, "execute", lambda _ctx, rid, payload: (
        executed.append((rid, payload["name"])),
        ToolResult(note="done"),
    )[1])
    server = SimpleNamespace(
        id="srv1", name="LabMCP", transport="http", url="https://mcp.example.org",
        command_json="[]", env_keys_json="[]", enabled=True, auth_mode="none",
        pinned_schema_digest="digest", policy_json="{}",
    )
    ctx = DummyContext()
    read_result = mcp_client._propose(ctx, server, {"name": "search"}, False, {"q": "rna"})
    assert read_result.pending_approval is None and executed == [("run-1", "search")]

    write_result = mcp_client._propose(ctx, server, {"name": "delete"}, True, {"id": "1"})
    assert write_result.pending_approval and write_result.pending_approval["kind"] == "mcp_call"
    assert paused == ["paused"]

    # packages_lookup is auto-allowed when tainted in auto mode, while install still reviews.
    pkg_cards = []
    monkeypatch.setattr(python_tool, "snapshot_inputs", lambda *_a, **_k: ([], {}))
    monkeypatch.setattr(python_tool, "_producer_deps", lambda: [])
    monkeypatch.setattr(python_tool, "_approved_plan", lambda *_a, **_k: None)
    monkeypatch.setattr(python_tool, "_load_run", lambda *_a, **_k: SimpleNamespace(id="r1"))
    monkeypatch.setattr(
        python_tool, "_package_card",
        lambda _ctx, _run, *, lookup: (pkg_cards.append(lookup), ToolResult(note="card"))[1],
    )
    pctx = ToolContext(work_root=tmp_path, tainted_by_external=True, approval_mode="auto")
    monkeypatch.setattr(pctx, "begin_run", lambda *_a, **_k: "r1")
    monkeypatch.setattr(pctx, "update_run", lambda *_a, **_k: None)
    python_tool.run_python_step(pctx, "print(1)", packages=["example-extra-pkg"])
    assert pkg_cards == [False]  # lookup=False -> skips lookup card, goes straight to install card


def test_paired_device_auto_mode_returns_403(client, service, fake):
    sid, _ = session(client, READING)
    auth = client.app.state.device_auth
    pairing = auth.create_pairing_session(("api:access",), 60)
    device = auth.exchange_pairing_code(pairing.pairing_id, pairing.pairing_code, "Phone", "ios")
    client.headers.pop("X-Gunther-Token")
    client.headers["Authorization"] = f"Bearer {device.access_token}"

    response = client.post(
        f"/api/sessions/{sid}/messages/stream",
        json={"content": "Search the web", "web": True, "approvalMode": "auto"},
    )
    assert response.status_code == 403
    assert not fake.requests

    payload = CreateSessionMessageInput(content="Search", web=True, approval_mode="auto")
    with pytest.raises(PermissionError, match="desktop"):
        service.create_session_turn(sid, payload, is_paired_device=True)


def test_auto_mode_runs_multi_round_search_and_fetch_with_step_targets(
    client, service, fake, searches, monkeypatch,
):
    from gunther.tools import web_tool

    fetched = []

    def fake_fetch(_ctx, url):
        fetched.append(url)
        return ToolResult(
            evidence=[Evidence("web", "Fetched Page", READING, url=url)],
            receipt={"run_id": "fetch-1", "tool_name": "web.fetch", "status": "completed"},
        )

    monkeypatch.setattr(web_tool, "fetch_web", fake_fetch)
    orig_build = build_tool_registry

    def patched_build(ctx):
        reg = orig_build(ctx)
        if "web.fetch" in reg.specs:
            spec = reg.specs["web.fetch"]
            reg.specs["web.fetch"] = ToolSpec(
                spec.name, spec.description, spec.input_schema, spec.reach,
                lambda inner_ctx, args: fake_fetch(inner_ctx, **args),
                spec.kind, spec.serial, spec.given_urls_only,
            )
        return reg

    monkeypatch.setattr("gunther.ask_turns.build_tool_registry", patched_build)
    # Library chat starts with private_seen=True.
    sid, _ = session(client, READING)
    second_search = {"action": "search_web", "queries": ["follow up check"]}
    fetch_call = {"action": "web.fetch", "query": "https://example.org/timing/1"}
    fake.replies[:] = [agent_replies(CLAIM, SEARCH, second_search, fetch_call, ANSWER)]

    events, message = turn(client, sid, web=True, approvalMode="auto")
    assert message["context"]["pendingApproval"] is None
    assert message["context"]["approvalOnly"] is False
    assert message["context"]["webSearched"] is True
    assert searches == [*QUERIES, "follow up check"]
    assert fetched == ["https://example.org/timing/1"]
    step_events = [row for kind, row in events if kind == "step" and row["state"] == "done"]
    search_steps = [s for s in step_events if s["tool"] == "search_web"]
    fetch_steps = [s for s in step_events if s["tool"] == "web_fetch"]
    assert search_steps[0]["query"] == "\n".join(QUERIES)
    assert search_steps[1]["query"] == "follow up check"
    assert fetch_steps[0]["query"] == "https://example.org/timing/1"

    # Auto mode respects RunBudget: 5th search does not exceed default 4-search cap.
    assert len(searches) == 4


def test_ask_mode_paused_web_search_has_clean_summary_approval_only_and_frozen_mode(
    client, service, fake, searches,
):
    sid, _ = session(client, READING)
    fake.replies[:] = [agent_replies(CLAIM, SEARCH, ANSWER)]
    _, paused = turn(client, sid, web=True, approvalMode="ask")
    card = paused["context"]["pendingApproval"]
    assert card is not None
    assert card["summary"] == ""
    assert paused["context"]["approvalOnly"] is True
    assert paused["context"]["webSearched"] is False
    assert not searches

    with service.sessions() as db:
        row = db.get(ToolApproval, card["id"])
        assert row is not None and row.summary == ""
        msg = db.get(KnowledgeSession, sid).messages[-1]
        saved_ctx = json.loads(msg.context_json)
        assert saved_ctx["approval_only"] is True
        assert saved_ctx["web_searched"] is False
        assert saved_ctx["action_resume"]["checkpoint"]["approval_mode"] == "ask"

    edited = ["edited query one"]
    decided = client.post(f"/api/tools/approvals/{card['id']}/decision", json={
        "decision": "approve",
        "expectedDigest": card["payloadDigest"],
        "approvedQueries": edited,
    }).raise_for_status().json()
    assert decided["summary"] == ""

    events = read_events(client.post(
        f"/api/sessions/{sid}/approvals/{card['id']}/resume",
    ).raise_for_status())
    assert events[-1][0] == "done", events
    resumed = events[-1][1]["assistantMessage"]
    assert resumed["context"]["approvalOnly"] is False
    assert resumed["context"]["webSearched"] is True
    assert searches == edited


def test_approval_mode_excluded_from_profile_digest_and_failure_options(
    client, service, fake,
):
    info = model()
    base_digest = effective_profile_digest(info, "high", Toolbox())
    # approval_mode is not a parameter of effective_profile_digest; profile stays unchanged.
    assert base_digest == effective_profile_digest(info, "high", Toolbox())

    sid, _ = session(client, READING)
    payload = CreateSessionMessageInput(content="Failing turn", web=True, approval_mode="auto")
    service.record_interrupted_question(
        sid, payload, "failed",
        failure=AskFailure("offline"),
    )
    with service.sessions() as db:
        msg = db.get(KnowledgeSession, sid).messages[-1]
        ctx = json.loads(msg.context_json)
        opts = ctx["ask_failure"]["options"]
        assert "approvalMode" not in opts and "approval_mode" not in opts
        assert opts.get("web") is True


def test_web_searched_reflects_actual_dispatch_not_step_status(
    client, service, fake, searches, monkeypatch,
):
    # (a) Rejected paused search -> webSearched == False.
    sid, _ = session(client, READING)
    fake.replies[:] = [agent_replies(CLAIM, SEARCH, ANSWER)]
    _, paused = turn(client, sid, web=True, approvalMode="ask")
    card = paused["context"]["pendingApproval"]
    assert paused["context"]["webSearched"] is False
    client.post(f"/api/tools/approvals/{card['id']}/decision", json={
        "decision": "reject", "expectedDigest": card["payloadDigest"],
    }).raise_for_status()
    events = read_events(client.post(
        f"/api/sessions/{sid}/approvals/{card['id']}/resume",
    ).raise_for_status())
    assert events[-1][0] == "done"
    assert events[-1][1]["assistantMessage"]["context"]["webSearched"] is False
    assert not searches

    # (b) Real executed zero-hit search -> webSearched == True.
    zero_hits = []

    monkeypatch.setattr(service.web_search, "search", lambda query: (
        zero_hits.append(query),
        type("Out", (), {"sources": [], "answer": "", "query": query, "mode": "tavily"})(),
    )[1])
    fake.replies[:] = [agent_replies(CLAIM, {"action": "search_web", "queries": ["empty"]}, ANSWER)]
    _, msg2 = turn(client, sid, web=True, approvalMode="auto")
    assert zero_hits == ["empty"]
    assert msg2["context"]["webSearched"] is True

    # (c) Earlier executed search followed by a later pause -> webSearched == True.
    sid3, _ = session(client)
    second = {"action": "search_web", "queries": ["second round"]}
    fake.replies[:] = [agent_replies(CLAIM, SEARCH, second, ANSWER)]
    _, paused3 = turn(client, sid3, web=True, approvalMode="ask")
    card3 = paused3["context"]["pendingApproval"]
    assert card3 is not None
    assert paused3["context"]["webSearched"] is False
    # Approve first batch so it dispatches, then second round pauses -> webSearched == True.
    client.post(f"/api/tools/approvals/{card3['id']}/decision", json={
        "decision": "approve", "expectedDigest": card3["payloadDigest"],
    }).raise_for_status()
    events3 = read_events(client.post(
        f"/api/sessions/{sid3}/approvals/{card3['id']}/resume",
    ).raise_for_status())
    assert events3[-1][0] == "done"
    paused_after_first = events3[-1][1]["assistantMessage"]
    assert paused_after_first["context"]["pendingApproval"] is not None
    assert paused_after_first["context"]["webSearched"] is True
    assert zero_hits == ["empty", *QUERIES]


def test_query_length_limit_paused_steps_and_fragment_normalization(
    client, service, fake, searches, monkeypatch,
):
    from gunther.tools import web_tool

    # Overlong edited query (>400 chars) rejected visibly in _review_queries.
    sid, _ = session(client, READING)
    fake.replies[:] = [agent_replies(CLAIM, SEARCH, ANSWER)]
    events, paused = turn(client, sid, web=True, approvalMode="ask")
    card = paused["context"]["pendingApproval"]
    paused_steps = [
        row for kind, row in events
        if kind == "step" and row["state"] == "done" and row["tool"] == "search_web"
    ]
    assert paused_steps[-1]["status"] == "paused"
    assert paused_steps[-1]["query"] == ""

    overlong = client.post(f"/api/tools/approvals/{card['id']}/decision", json={
        "decision": "approve",
        "expectedDigest": card["payloadDigest"],
        "approvedQueries": ["x" * 401],
    })
    assert overlong.status_code == 409 and "400" in overlong.json()["detail"]

    edited = ["normalized edited query"]
    client.post(f"/api/tools/approvals/{card['id']}/decision", json={
        "decision": "approve",
        "expectedDigest": card["payloadDigest"],
        "approvedQueries": edited,
    }).raise_for_status()
    resumed_events = read_events(client.post(
        f"/api/sessions/{sid}/approvals/{card['id']}/resume",
    ).raise_for_status())
    running_search = [
        row for kind, row in resumed_events
        if kind == "step" and row["state"] == "running" and row["tool"] == "search_web"
    ]
    done_search = [
        row for kind, row in resumed_events
        if kind == "step" and row["state"] == "done" and row["tool"] == "search_web"
    ]
    assert running_search[0]["query"] == "normalized edited query"
    assert done_search[0]["query"] == "normalized edited query"

    # web_fetch strips #fragment in step.query.
    def fake_fetch(_ctx, url):
        return ToolResult(
            evidence=[Evidence("web", "Page", READING, url=url)],
            receipt={"run_id": "f1", "tool_name": "web.fetch", "status": "completed"},
        )

    monkeypatch.setattr(web_tool, "fetch_web", fake_fetch)
    orig_build = build_tool_registry

    def patched_build(ctx):
        reg = orig_build(ctx)
        if "web.fetch" in reg.specs:
            spec = reg.specs["web.fetch"]
            reg.specs["web.fetch"] = ToolSpec(
                spec.name, spec.description, spec.input_schema, spec.reach,
                lambda inner_ctx, args: fake_fetch(inner_ctx, **args),
                spec.kind, spec.serial, spec.given_urls_only,
            )
        return reg

    monkeypatch.setattr("gunther.ask_turns.build_tool_registry", patched_build)
    sid2, _ = session(client, READING)
    fetch_with_hash = {"action": "web.fetch", "query": "https://example.org/paper#section-2"}
    fake.replies[:] = [agent_replies(CLAIM, fetch_with_hash, ANSWER)]
    events2, _ = turn(client, sid2, web=True, approvalMode="auto")
    fetch_done = [
        row for kind, row in events2
        if kind == "step" and row["state"] == "done" and row["tool"] == "web_fetch"
    ]
    assert fetch_done[0]["query"] == "https://example.org/paper"


def test_overlong_model_search_query_rejected_before_approval(client, service, fake, searches):
    sid, _ = session(client, READING)
    too_long = {"action": "search_web", "queries": ["a" * 401]}
    fake.replies[:] = [agent_replies(CLAIM, too_long, ANSWER)]
    events, msg = turn(client, sid, web=True, approvalMode="ask")
    assert msg["context"]["pendingApproval"] is None
    assert not searches
    done = [
        row for kind, row in events
        if kind == "step" and row["state"] == "done" and row["tool"] == "search_web"
    ]
    assert done[0]["error"] and "400" in done[0]["error"]


def test_switch_to_auto_resumes_in_auto_without_re_pausing(
    client, service, fake, searches, monkeypatch,
):
    from gunther.tools import web_tool

    fetched = []

    def fake_fetch(_ctx, url):
        fetched.append(url)
        return ToolResult(
            evidence=[Evidence("web", "Page", READING, url=url)],
            receipt={"run_id": "f2", "tool_name": "web.fetch", "status": "completed"},
        )

    monkeypatch.setattr(web_tool, "fetch_web", fake_fetch)
    orig_build = build_tool_registry

    def patched_build(ctx):
        reg = orig_build(ctx)
        if "web.fetch" in reg.specs:
            spec = reg.specs["web.fetch"]
            reg.specs["web.fetch"] = ToolSpec(
                spec.name, spec.description, spec.input_schema, spec.reach,
                lambda inner_ctx, args: fake_fetch(inner_ctx, **args),
                spec.kind, spec.serial, spec.given_urls_only,
            )
        return reg

    monkeypatch.setattr("gunther.ask_turns.build_tool_registry", patched_build)
    sid, _ = session(client, READING)
    fetch_call = {"action": "web.fetch", "query": "https://example.org/timing/1"}
    fake.replies[:] = [agent_replies(CLAIM, SEARCH, fetch_call, ANSWER)]
    _, paused = turn(client, sid, web=True, approvalMode="ask")
    card = paused["context"]["pendingApproval"]

    client.post(f"/api/tools/approvals/{card['id']}/decision", json={
        "decision": "approve",
        "expectedDigest": card["payloadDigest"],
        "switchToAuto": True,
    }).raise_for_status()
    events = read_events(client.post(
        f"/api/sessions/{sid}/approvals/{card['id']}/resume",
    ).raise_for_status())
    assert events[-1][0] == "done"
    resumed = events[-1][1]["assistantMessage"]
    assert resumed["context"]["pendingApproval"] is None
    assert fetched == ["https://example.org/timing/1"]


def test_resume_single_mode_owner_ignores_opposing_tool_context(tmp_path):
    from fake_models import FakeProvider, gateway

    from gunther.agent import ActionCheckpoint, AskAgent
    from gunther.ask_transcript import StoredTranscriptRecord
    from gunther.llm import StepCall, WireItem

    ctx = ToolContext(
        work_root=tmp_path,
        use_web=True,
        tainted_by_external=True,
        approval_mode="auto",  # Opposes frozen checkpoint mode "ask"!
    )
    paused_cards = []
    ctx.begin_run = lambda *_a, **_k: "run-2"
    ctx.update_run = lambda *_a, **_k: None
    ctx.approval = lambda kind, title, payload, run_id=None: (
        paused_cards.append(kind),
        ToolResult(pending_approval={
            "id": "app-2", "kind": kind, "title": title, "payload": payload, "runId": run_id,
        }),
    )[1]
    registry = ToolRegistry(ctx)
    registry.register(ToolSpec(
        "web.fetch",
        "Fetch",
        {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
        frozenset({Reach.WEB}),
        lambda _c, _a: ToolResult(note="should-not-run"),
        "fetch",
        given_urls_only=True,
    ))
    call = StepCall("c1", "web_fetch", '{"url":"https://example.org/x"}', {
        "url": "https://example.org/x",
    })
    fetch_again = {"action": "web.fetch", "query": "https://example.org/y"}
    fake = FakeProvider(agent_replies(CLAIM, fetch_again, ANSWER))
    target = model()
    agent = AskAgent(gateway(fake, target))
    cp = ActionCheckpoint(
        approval_mode="ask",
        decision="rejected",
        pending_call_id="c1",
        pending_call_name="web_fetch",
        pending_call_args={"url": "https://example.org/x"},
        private_seen=True,
    )
    result = agent.run(
        "Question",
        [],
        Toolbox(registry.as_evidence_tools()),
        target,
        "low",
        tool_context=ctx,
        resume=cp,
        transcript_records=(StoredTranscriptRecord(WireItem("assistant", calls=(call,))),),
    )
    # Effective mode stayed "ask", so the second web_fetch paused instead of auto-running.
    assert ctx.approval_mode == "ask"
    assert result.pending_approval is not None
    assert result.pending_approval["kind"] == "web_url"


def test_budget_clamp_matches_step_query_and_same_profile_digest(client, service, fake, searches):
    from gunther.ask_transcript import AskTranscriptStore

    # 5 distinct queries with default budget 4 -> exact 4 dispatched and exact 4 in step.query.
    sid, _ = session(client, READING)
    five = [f"query number {i}" for i in range(1, 6)]
    fake.replies[:] = [agent_replies(CLAIM, {"action": "search_web", "queries": five}, ANSWER)]
    events, _ = turn(client, sid, web=True, approvalMode="auto")
    assert searches == five[:4]
    running = [
        row for kind, row in events
        if kind == "step" and row["state"] == "running" and row["tool"] == "search_web"
    ]
    done = [
        row for kind, row in events
        if kind == "step" and row["state"] == "done" and row["tool"] == "search_web"
    ]
    assert running[0]["query"] == "\n".join(five[:4])
    assert done[0]["query"] == "\n".join(five[:4])

    # Two turns in the same session with "ask" vs "auto" share identical profile_digest & epoch_id.
    sid2, _ = session(client)
    fake.replies[:] = [agent_replies("First.", ANSWER), agent_replies("Second.", ANSWER)]
    turn(client, sid2, content="Q1", approvalMode="ask")
    turn(client, sid2, content="Q2", approvalMode="auto")
    with service.sessions() as db:
        rows = AskTranscriptStore.load_epoch(db, sid2)
    assert len({row.profile_digest for row in rows}) == 1
    assert len({row.epoch_id for row in rows}) == 1


def test_switch_to_auto_allows_second_search_web_while_normal_approve_still_pauses(
    client, service, fake, searches,
):
    # (a) Approve query 1 with switchToAuto=True -> second search_web (query 2) runs automatically.
    sid, _ = session(client, READING)
    first = {"action": "search_web", "queries": ["first query"]}
    second = {"action": "search_web", "queries": ["second query"]}
    fake.replies[:] = [agent_replies(CLAIM, first, second, ANSWER)]
    _, paused = turn(client, sid, web=True, approvalMode="ask")
    card = paused["context"]["pendingApproval"]
    assert not searches

    client.post(f"/api/tools/approvals/{card['id']}/decision", json={
        "decision": "approve",
        "expectedDigest": card["payloadDigest"],
        "switchToAuto": True,
    }).raise_for_status()
    events = read_events(client.post(
        f"/api/sessions/{sid}/approvals/{card['id']}/resume",
    ).raise_for_status())
    assert events[-1][0] == "done", events
    resumed = events[-1][1]["assistantMessage"]
    assert resumed["context"]["pendingApproval"] is None
    assert resumed["context"]["webSearched"] is True
    assert searches == ["first query", "second query"]

    # (b) Approve query 1 WITHOUT switchToAuto -> second search_web (query 2) still pauses.
    searches.clear()
    sid2, _ = session(client, READING)
    fake.replies[:] = [agent_replies(CLAIM, first, second, ANSWER)]
    _, paused2 = turn(client, sid2, web=True, approvalMode="ask")
    card2 = paused2["context"]["pendingApproval"]

    client.post(f"/api/tools/approvals/{card2['id']}/decision", json={
        "decision": "approve",
        "expectedDigest": card2["payloadDigest"],
    }).raise_for_status()
    events2 = read_events(client.post(
        f"/api/sessions/{sid2}/approvals/{card2['id']}/resume",
    ).raise_for_status())
    assert events2[-1][0] == "done", events2
    resumed2 = events2[-1][1]["assistantMessage"]
    assert resumed2["context"]["pendingApproval"] is not None
    assert resumed2["context"]["pendingApproval"]["kind"] == "web_search"
    assert resumed2["context"]["pendingApproval"]["payload"]["queries"] == ["second query"]
    assert searches == ["first query"]


@pytest.mark.parametrize("web_first", [True, False])
def test_mixed_batch_search_web_and_search_library_clamps_steps_in_both_orders(web_first):
    from fake_models import FakeProvider, gateway

    from gunther.agent import AskAgent
    from gunther.ask_research import Budget
    from gunther.evidence import Tool

    four_queries = ["web alpha", "web beta", "web gamma", "web delta"]
    web_call = {"name": "search_web", "arguments": {"queries": four_queries}}
    lib_call = {"name": "search_library", "arguments": {"query": "local topic"}}
    calls = [web_call, lib_call] if web_first else [lib_call, web_call]

    step_index = {"n": 0}

    def reply(_request):
        step_index["n"] += 1
        if step_index["n"] == 1:
            return {"content": "", "calls": calls}
        return {"content": "Done [1]."}

    dispatched: list[str] = []
    emitted: list[dict] = []
    target = model()
    agent = AskAgent(gateway(FakeProvider(reply), target))
    toolbox = Toolbox((
        Tool(
            "search_library",
            "Search library",
            lambda _q: [Evidence("library", "Local Note", READING, ref=1)],
            "the library",
        ),
    ))
    result = agent.run(
        "Compare web and library",
        [],
        toolbox,
        target,
        "low",
        events=emitted.append,
        budget=Budget(searches=4, reads=2, calls=6),
        web_search_batch=lambda qs: (
            dispatched.extend(qs),
            [(q, [], None) for q in qs],
        )[1],
        web_search_provider={"provider": "tavily", "options": {}},
    )
    assert dispatched == four_queries[:3]
    running = [
        ev for ev in emitted
        if (
            ev.get("type") == "step"
            and ev.get("state") == "running"
            and ev.get("tool") == "search_web"
        )
    ]
    done = [step for step in result.steps if step.tool == "search_web"]
    assert running[-1]["query"] == "\n".join(four_queries[:3])
    assert done[-1].query == "\n".join(four_queries[:3])


def test_search_web_pre_dispatch_failures_leave_empty_step_query():
    from fake_models import FakeProvider, gateway

    from gunther.agent import AskAgent
    from gunther.ask_research import Budget

    # Case 1: 0 remaining budget.
    step_index = {"n": 0}

    def reply(_request):
        step_index["n"] += 1
        if step_index["n"] == 1:
            return {
                "content": "",
                "calls": [{"name": "search_web", "arguments": {"queries": ["blocked query"]}}],
            }
        return {"content": "Done."}

    emitted: list[dict] = []
    target = model()
    agent = AskAgent(gateway(FakeProvider(reply), target))
    result = agent.run(
        "Question",
        [],
        Toolbox(),
        target,
        "low",
        events=emitted.append,
        budget=Budget(searches=0, reads=0, calls=4),
        web_search_batch=lambda qs: [(q, [], None) for q in qs],
        web_search_provider={"provider": "tavily", "options": {}},
    )
    running = [
        ev for ev in emitted
        if (
            ev.get("type") == "step"
            and ev.get("state") == "running"
            and ev.get("tool") == "search_web"
        )
    ]
    done = [step for step in result.steps if step.tool == "search_web"]
    assert running[-1]["query"] == ""
    assert done[-1].query == ""
    assert done[-1].error

    # Case 2: all duplicate queries in second round.
    step_index2 = {"n": 0}

    def reply_dup(_request):
        step_index2["n"] += 1
        if step_index2["n"] == 1:
            return {
                "content": "",
                "calls": [{"name": "search_web", "arguments": {"queries": ["same query"]}}],
            }
        if step_index2["n"] == 2:
            return {
                "content": "",
                "calls": [{"name": "search_web", "arguments": {"queries": ["same query"]}}],
            }
        return {"content": "Done."}

    emitted2: list[dict] = []
    agent2 = AskAgent(gateway(FakeProvider(reply_dup), target))
    result2 = agent2.run(
        "Question",
        [],
        Toolbox(),
        target,
        "low",
        events=emitted2.append,
        budget=Budget(searches=4, reads=0, calls=4),
        approval_mode="auto",
        web_search_batch=lambda qs: [(q, [], None) for q in qs],
        web_search_provider={"provider": "tavily", "options": {}},
    )
    running2 = [
        ev for ev in emitted2
        if (
            ev.get("type") == "step"
            and ev.get("state") == "running"
            and ev.get("tool") == "search_web"
        )
    ]
    done2 = [step for step in result2.steps if step.tool == "search_web"]
    assert running2[-1]["query"] == ""
    assert done2[-1].query == ""
    assert done2[-1].error
