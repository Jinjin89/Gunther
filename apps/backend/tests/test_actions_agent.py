"""Ask's offline action loop, approval boundaries and computed citations."""

import hashlib
import json
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event

import PIL
import pytest
from fake_models import FakeProvider, agent_replies
from sqlalchemy import select
from test_agent import (
    SIDECAR,
    Pages,
    app_for,
    lib,
    page,
    passage,
    ready_session,
    run,
    web,
    web_app,
)
from test_skillbook import GOOD, GOOD_TEXT, ask_folder

from evals.sse import read_events
from gunther.actions_runtime import ResolvedPackagePlan, RunnerOutcome, RuntimeManager
from gunther.actions_store import ActionsStore, canonical_digest
from gunther.answer_runs import AnswerRun, Stopped
from gunther.ask_research import Budget
from gunther.ask_turns import conversation_pool
from gunther.evidence import Evidence, Tool, Toolbox
from gunther.models import KnowledgeSession, Source, ToolApproval, ToolRun, WebSnapshot
from gunther.outputs import Pool
from gunther.schemas import OutputScope, WebSearchOut, WebSearchSourceOut
from gunther.skillbook import ask_skills, load_workspace_skills
from gunther.tools.registry import ToolContext, ToolResult

ANSWER = {"action": "answer"}
URL = "https://example.org/report"


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("GUNTHER_RUNTIME_DIR", str(tmp_path / "runtime"))


def forbidden(*_args):
    pytest.fail("Only an authorized structured action may invoke this tool")


def serial(name, kind="run", call=forbidden):
    return Tool(name, "structured action", forbidden, "workbench", kind=kind,
                serial=True, run_call=call)


def observations(result):
    return [
        json.loads(record.item.content) for record in result.new_transcript_records
        if record.item.kind == "tool_result"
    ]


def test_malformed_native_action_cannot_run_or_trigger_an_implicit_search(tmp_path):
    tools = Toolbox((serial("run_python"), web(forbidden), lib(forbidden)))
    fake = FakeProvider(agent_replies(
        "I need valid inputs.", {"action": "run_python", "args": {"code": None}}, ANSWER,
    ))
    result = run(fake, tools, tool_context=ToolContext(tmp_path))
    [error] = observations(result)
    assert error["code"] == "invalid_call"
    assert result.steps[0].error == error["error"]
    user, call, reply, draft = [row.item for row in result.new_transcript_records]
    assert user.kind == "user" and draft.content == result.content
    assert reply.is_error and reply.call_id == call.calls[0].call_id


@pytest.mark.parametrize("call", [
    {"name": "search_library", "arguments": {"query": "private result"}},
    {"name": "run_python", "arguments": {"code": "print(37)"}},
    {"name": "library_save", "arguments": {}},
    {"name": "search_web", "arguments": {"queries": ["private result"]}},
])
def test_private_verification_cannot_dispatch_actions_or_lookups(tmp_path, call):
    tools = Toolbox((
        serial("run_python"), serial("library.save", "stage"), web(forbidden), lib(forbidden),
    ))
    draft = "The measured value was 37 [?]."
    fake = FakeProvider(draft, {"calls": [call]})
    result = run(
        fake, tools, web_search_batch=forbidden, tool_context=ToolContext(tmp_path, use_web=True),
    )
    assert result.content == draft and result.verification_status == "unchecked"
    assert len(fake.requests) == 2 and not result.steps
    assert not result.pending_approval and not result.pending_web_search
    assert [r.item.kind for r in result.new_transcript_records] == ["user", "assistant"]


def test_web_batch_needs_review_after_private_context_but_runs_directly_when_clean(tmp_path):
    queries = ["recent results", "published observations"]
    sent = []

    def batch(requested):
        sent.append(requested)
        return [(q, [page("Latest report", URL, "New observations.")], None) for q in requested]

    def search(**kwargs):
        fake = FakeProvider(agent_replies(
            "A report is available.", {"action": "search_web", "queries": queries}, ANSWER,
        ))
        return run(
            fake, Toolbox((web(forbidden),)), question="Find recent results",
            tool_context=ToolContext(tmp_path, use_web=True), web_search_batch=batch, **kwargs,
        )

    paused = search(preload_evidence=[passage("Confidential", "private data")], brief="private")
    assert paused.checkpoint.private_seen and not sent
    assert paused.pending_web_search["payload"]["queries"] == queries
    assert paused.checkpoint.pending_call_args == {"queries": queries}
    clean = search()
    assert not clean.pending_web_search and sent == [queries]
    assert [row["query"] for row in observations(clean)[0]["queries"]] == queries


def test_native_python_returns_diagnostics_and_enforces_shared_run_and_time_limits(tmp_path):
    attempts = []

    def execute(args):
        attempts.append(args)
        return ToolResult(
            receipt={"run_id": f"r{len(attempts)}", "wall_ms": 1000, "canary_ok": True,
                     "stderr_excerpt": "Traceback from the guest", "status": "failed"},
            error="Script failed",
        )

    requests = [
        {"action": "run_python", "goal": "Normalize rows", "code": f"print({n})",
         "packages": ["numpy"]}
        for n in range(1, 5)
    ]
    fake = FakeProvider(agent_replies("Could not finish.", *requests, ANSWER))
    result = run(
        fake, Toolbox((serial("run_python", call=execute),)),
        tool_context=ToolContext(tmp_path), budget=Budget(runs=3, run_seconds=90),
    )
    assert [a["timeout_seconds"] for a in attempts] == [90, 89, 88]
    assert [a["code"] for a in attempts] == ["print(1)", "print(2)", "print(3)"]
    assert all(a["packages"] == ["numpy"] for a in attempts)
    assert len(result.tool_runs) == 3
    replies = observations(result)
    assert [row["receipt"] for row in replies[:-1]] == result.tool_runs
    assert all(row["stderr"] == "Traceback from the guest" for row in replies[:-1])
    assert replies[-1]["code"] == "budget" and result.steps[-1].error
    assert "Traceback from the guest" in fake.requests[1]["messages"][-1]["content"]


def test_two_serial_actions_in_one_native_batch_are_both_refused(tmp_path):
    fake = FakeProvider(agent_replies("Done.", {"calls": [
        {"name": "run_python", "arguments": {"code": "print(1)"}},
        {"name": "server_lookup", "arguments": {}},
    ]}, ANSWER))
    tools = Toolbox((serial("run_python"), serial("server.lookup", "mcp")))
    result = run(fake, tools, tool_context=ToolContext(tmp_path))
    assert [row["code"] for row in observations(result)] == ["invalid_call", "invalid_call"]
    assert all("by itself" in step.error for step in result.steps)
    assert [step.call_id for step in result.steps] == [
        call.call_id for call in result.new_transcript_records[1].item.calls
    ]


def test_repeated_python_call_is_reported_on_the_wire_and_in_progress(tmp_path):
    action = {"action": "run_python", "code": "print(1)", "goal": "Count rows"}
    attempts = []

    def execute(args):
        attempts.append(args)
        return ToolResult(note="Counted rows.")

    events = []
    fake = FakeProvider(agent_replies("Done.", action, action, ANSWER))
    result = run(
        fake, Toolbox((serial("run_python", call=execute),)),
        tool_context=ToolContext(tmp_path), events=events.append,
    )
    assert len(attempts) == 1
    duplicate = result.steps[-1]
    assert "Repeated call" in duplicate.error
    assert any(event.get("error") == duplicate.error for event in events)
    observation = json.loads(fake.requests[2]["messages"][-1]["content"])
    assert observation["code"] == "invalid_call" and observation["error"] == duplicate.error


def test_one_library_search_feeds_the_draft_and_private_audit(tmp_path):
    fake = FakeProvider(agent_replies(
        "A marker [1].", {"action": "search_library", "query": "marker"}, ANSWER,
    ))
    result = run(
        fake, Toolbox((lib(lambda _: [passage("Cells", "A marker.")]), serial("run_python"))),
        tool_context=ToolContext(tmp_path),
    )
    assert result.steps[0].found == 1 and result.checked
    opened, draft, audit = fake.requests
    assert "A marker." in draft["messages"][-1]["content"]
    assert draft["messages"][:len(opened["messages"])] == opened["messages"]
    assert audit["messages"][:-2] == draft["messages"]


def test_timed_out_public_search_taints_even_a_previously_given_link(tmp_path):
    def failed(queries):
        assert queries == ["marker"]
        raise TimeoutError("Search provider timed out")

    context = ToolContext(tmp_path, given_urls={URL}, use_web=True)

    def fetch(_args):
        assert context.tainted_by_external
        return ToolResult(pending_approval={"title": "Fetch?", "runId": "run"})

    fake = FakeProvider(agent_replies(
        "Done.", {"action": "search_web", "query": "marker"},
        {"action": "web.fetch", "args": {"url": URL}},
    ))
    result = run(
        fake, Toolbox((web(forbidden), serial("web.fetch", "fetch", fetch))),
        tool_context=context, web_search_batch=failed,
    )
    assert "timed out" in observations(result)[0]["queries"][0]["error"]
    assert result.checkpoint.tainted and result.checkpoint.given_urls == [URL]


@pytest.mark.parametrize("run_id", ["r1", "r2"])
def test_run_citation_requires_the_matching_completed_receipt(run_id):
    receipt = Evidence("run", "Analysis", "Total 37", run_id="r1", ref=1,
                       tool_name="run_python", epistemic_label="computed")
    assert receipt.key == ("run", "r1", hashlib.sha256(b"Total 37").hexdigest())
    assert replace(receipt, run_id="r2").key != receipt.key
    proof = {"ref": 1, "kind": "computed", "run_id": "r1", "quote": "Total 37"}
    fake = FakeProvider(agent_replies(
        "The computed total was 37 [1].", ANSWER,
        checked={"sentences": [{"n": 1, "verdict": "supported", "support": [proof]}]},
    ))
    runs = {run_id: {"run_id": run_id, "status": "completed", "stdout": "Total 37"}}
    result = run(fake, Toolbox(), pool=[receipt], run_receipts=runs)
    [claim] = result.coverage["claims"]
    assert result.checked
    if run_id == "r1":
        assert result.content == "The computed total was 37 [1]."
        assert result.evidence == [receipt]
        assert claim["computed"] and claim["verdict"] == "supported"
    else:
        assert not result.evidence and claim["verdict"] == "unsourced"
        assert result.content == "The computed total was 37 [?]."


def test_skill_requests_are_validated_and_do_not_shadow_builtins(tmp_path):
    skills = tmp_path / "Skills"
    ask_folder(skills, GOOD + 'reach = ["workbench"]\ntools = ["run_python"]\n',
               GOOD_TEXT + "\n## code\nInspect inputs.", "valid")
    ask_folder(skills, GOOD.replace('"mine"', '"analyze"'), GOOD_TEXT, "collision")
    ask_folder(skills, GOOD + 'tools = "run_python"\n', GOOD_TEXT, "invalid")
    (skills / "link").symlink_to(skills / "valid", target_is_directory=True)
    custom, errors = load_workspace_skills(tmp_path)
    assert list(custom) == ["mine"] and custom["mine"].source == "workspace"
    assert custom["mine"].reach == ("workbench",) and custom["mine"].budget().runs == 0
    assert custom["mine"].tools == ("run_python",)
    assert {item["name"] for item in errors if item["error"]} == {"collision", "invalid", "link"}
    assert ask_skills()["analyze"].source == "builtin"
    assert {name: ask_skills()[name].budget().runs
            for name in ("analyze", "ingest", "extract", "organize")} == {
        "analyze": 6, "ingest": 4, "extract": 6, "organize": 2,
    }
    with app_for(tmp_path, FakeProvider(agent_replies("Done.", ANSWER)),
                 library_root=tmp_path) as client:
        offered = client.get("/api/ask/skills", headers=SIDECAR).json()
        assert {row["command"] for row in offered} == {*ask_skills(), "mine"}
        settings = client.get("/api/tools/skills", headers=desktop(client)).json()
        assert {row["command"] for row in settings if row["error"]} == {
            "collision", "invalid", "link",
        }
        events = stream(client, ready_session(client), desktop(client), skill="mine",
                        useTools=False)
        answer = events[-1][1]["assistantMessage"]["context"]
        assert answer["skill"]["name"] == "mine" and not answer["toolsEnabled"]


def test_studio_binds_derived_metadata_to_the_selected_revision(tmp_path):
    with app_for(tmp_path, FakeProvider("OK")) as client:
        session_id = ready_session(client)
        service = client.app.state.knowledge_service
        with service.sessions.begin() as db:
            library = db.get(KnowledgeSession, session_id).knowledge_base_id
            source = db.scalars(select(Source)).one()
            origin = {"kind": "tool_run", "run_id": "r1", "inputs": []}
            source.origin_json = json.dumps(origin)
            db.flush()
            scope = OutputScope(mode="selection", source_ids=[source.id])
            material = service._output_material(db, library, scope)
            record = material.inputs["sources"][0]
            assert record["derived"] and record["origin"] == origin
            assert "Computed deliverable" in material.notes.sources[0][1]
            pool = Pool(10)
            assert not service._studio_reading(db, material.source_revisions, pool)
            citation = pool.items[0].citation
            assert citation.source_revision_id == record["revisionId"]
            assert citation.source_metadata["derived"]
            assert citation.source_metadata["origin"] == origin
            assert citation.epistemic_label == "computed"


def desktop(client):
    workspace = client.get("/api/workspace/bootstrap", headers=SIDECAR).json()["workspaceId"]
    return {**SIDECAR, "X-Gunther-Workspace-Id": workspace}


def stream(client, session_id, headers, **message):
    response = client.post(
        f"/api/sessions/{session_id}/messages/stream", headers=headers,
        json={"content": "Review the data", "useTools": True, **message},
    )
    response.raise_for_status()
    events = read_events(response)
    assert events[-1][0] == "done", events
    return events


def decide(client, card, headers, decision="approve"):
    request = {"decision": decision, "expectedDigest": card["payloadDigest"]}
    response = client.post(
        f"/api/tools/approvals/{card['id']}/decision", headers=headers, json=request,
    )
    assert response.is_success, response.text
    return response.json()


def resume(client, session_id, card, headers):
    response = client.post(
        f"/api/sessions/{session_id}/approvals/{card['id']}/resume", headers=headers,
    )
    response.raise_for_status()
    events = read_events(response)
    assert events[-1][0] == "done", events
    return events


def home_session(client, headers):
    response = client.post("/api/knowledge-bases/@home/sessions", headers=headers, json={})
    response.raise_for_status()
    return response.json()["id"]


def test_tools_require_the_desktop_workspace_even_without_a_skill(tmp_path):
    fake = FakeProvider(forbidden)
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        response = client.post(
            f"/api/sessions/{session_id}/messages/stream",
            headers=SIDECAR, json={"content": "Compute this", "useTools": True},
        )
        assert response.status_code == 400 and "Workspace" in response.text
        assert not fake.requests


def test_missing_runner_disables_tools_before_planning(tmp_path, monkeypatch):
    monkeypatch.setenv("GUNTHER_RUNNER_PATH", str(tmp_path / "absent"))
    fake = FakeProvider(forbidden)
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        response = client.post(
            f"/api/sessions/{session_id}/messages/stream",
            headers=desktop(client), json={"content": "Analyze", "useTools": True},
        )
        name, error = read_events(response)[-1]
        assert name == "error" and "runner" in error["detail"].casefold()
        assert not fake.requests


def test_organize_has_the_unplaced_ids_for_one_reviewed_batch(tmp_path):
    with app_for(tmp_path, fake := FakeProvider()) as client:
        session_id = ready_session(client)
        with client.app.state.knowledge_service.sessions() as db:
            source = db.scalars(select(Source)).one()
            source_id = source.id
        plan = {"action": "library.organize", "args": {
            "sections": [{"id": "new", "title": "Observations"}],
            "filings": [{"source_id": source_id, "section_id": "new"}],
        }}
        fake.replies = [agent_replies("Filed.", plan, ANSWER)]
        events = stream(client, session_id, desktop(client), skill="organize")
        [request] = [r for r in fake.requests if r.get("tools")]
        assert source_id in request["messages"][-1]["content"]
        card = events[-1][1]["assistantMessage"]["context"]["pendingApproval"]
        assert card["kind"] == "organize"
        assert card["payload"]["plan"]["filings"] == [
            {**plan["args"]["filings"][0], "sectionTitle": "Observations"}
        ]


def test_new_link_after_fetch_requires_a_bound_single_use_decision(tmp_path, monkeypatch):
    pages = Pages()
    second = "https://example.org/generated"
    normal = agent_replies(
        "Fetched the page [2].", {"action": "web.fetch", "args": {"url": URL}},
        {"action": "web.fetch", "args": {"url": second}}, ANSWER,
    )

    with web_app(tmp_path, FakeProvider(normal), pages) as client:
        headers = desktop(client)
        session_id = home_session(client, headers)
        events = stream(client, session_id, headers, content=f"Read {URL}", web=True)
        [(name, event)] = [event for event in events if event[0] == "approval"]
        card = event["approval"]
        assert name == "approval" and card["kind"] == "web_url"
        assert card["payload"] == {"url": second} and pages.fetched == [URL]
        url = f"/api/sessions/{session_id}/approvals/{card['id']}/resume"
        assert client.post(url, headers=headers).status_code == 409
        assert decide(client, card, headers)["status"] == "approved"
        assert pages.fetched == [URL]
        service = client.app.state.knowledge_service
        with service.sessions.begin() as db:
            row = db.get(ToolApproval, card["id"])
            assert db.get(ToolRun, row.run_id).status == "paused"
            original = row.payload_json
            row.payload_json = "{}"
        assert client.post(url, headers=headers).status_code == 409
        with service.sessions.begin() as db:
            db.get(ToolApproval, card["id"]).payload_json = original
            db.get(KnowledgeSession, session_id).focus_chapter_id = "changed"
        assert client.post(url, headers=headers).status_code == 409
        with service.sessions.begin() as db:
            db.get(KnowledgeSession, session_id).focus_chapter_id = None
        assert pages.fetched == [URL]
        answer = service._answer

        def stop_after_dispatch(*args, **kwargs):
            answer(*args, **kwargs)
            raise Stopped

        with monkeypatch.context() as patch:
            patch.setattr(service, "_answer", stop_after_dispatch)
            assert read_events(client.post(url, headers=headers))[-1][0] == "stopped"
        assert pages.fetched == [URL, second]
        with service.sessions() as db:
            assert db.get(ToolApproval, card["id"]).status == "consumed"
        resumed = resume(client, session_id, card, headers)
        context = resumed[-1][1]["assistantMessage"]["context"]
        assert context["pendingApproval"] is None and len(context["toolRuns"]) == 2
        assert pages.fetched == [URL, second]
        assert client.post(url, headers=headers).status_code == 409


def add_catalog(client):
    tools = [{"name": "read", "annotations": {"readOnlyHint": True},
              "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}}}]
    digest = canonical_digest(tools)
    with client.app.state.knowledge_service.sessions.begin() as db:
        ActionsStore().upsert_mcp_server(
            db, id="catalog", name="Catalog", transport="http", enabled=True,
            url="https://example.org/mcp", pinned_schema_digest=digest,
            policy={"tools": tools, "trustedReadTools": ["read"],
                    "trustedReadSchemaDigest": digest},
        )


def test_mcp_schema_taints_a_given_link_and_rejected_resume_finishes_the_answer(
    tmp_path, monkeypatch,
):
    pages = Pages()
    normal = agent_replies(
        "No request sent.", {"action": "web.fetch", "args": {"url": URL}},
        {"action": "mcp.catalog.read", "args": {"q": "from page"}}, ANSWER,
    )

    monkeypatch.setattr("gunther.tools.mcp_client.server_client", forbidden)
    with web_app(tmp_path, fake := FakeProvider(normal), pages) as client:
        headers = desktop(client)
        session_id = home_session(client, headers)
        service = client.app.state.knowledge_service
        add_catalog(client)
        events = stream(client, session_id, headers, web=True,
                        content=f"Read {URL}", enabledMcpServerIds=["catalog"])
        paused = events[-1][1]["assistantMessage"]
        scratch = tmp_path / "runs" / "turns" / paused["id"]
        first = paused["context"]["pendingApproval"]
        assert first["kind"] == "web_url" and first["payload"]["url"] == URL
        decide(client, first, headers)
        assert not pages.fetched and scratch.is_dir()
        events = resume(client, session_id, first, headers)
        assert pages.fetched == [URL]
        card = events[-1][1]["assistantMessage"]["context"]["pendingApproval"]
        assert card["kind"] == "mcp_call"
        assert card["payload"]["write"] is False
        assert card["payload"]["arguments"] == {"q": "from page"}
        decide(client, card, headers, "reject")
        resumed = resume(client, session_id, card, headers)
        final = resumed[-1][1]["assistantMessage"]
        assert final["id"] == paused["id"] and final["content"] == "No request sent."
        context = final["context"]
        assert context["pendingApproval"] is None
        resumed_call = next(
            req for req in fake.requests if req["messages"][-1]["role"] == "tool"
            and req["messages"][-2]["tool_calls"][0]["function"]["name"] == "mcp_catalog_read"
        )
        declined = json.loads(resumed_call["messages"][-1]["content"])
        assert declined["code"] == "denied"
        assert context["steps"][-1]["error"] == declined["error"]
        assert context["steps"][-1]["tool"] == "mcp_catalog_read"
        assert not scratch.exists()
        with service.sessions() as db:
            messages = db.get(KnowledgeSession, session_id).messages
            assert len(messages) == 2
            assert "action_resume" not in json.loads(messages[-1].context_json)
            assert db.get(ToolRun, card["runId"]).status == "stopped"


def test_paired_device_session_branch_and_stream_hide_desktop_approval(tmp_path, monkeypatch):
    private = "unsent-catalog-argument"
    fake = FakeProvider(agent_replies(
        "The file is ready.",
        {"action": "write_file", "args": {"name": "result.txt", "content": "A result"}},
        {"action": "mcp.catalog.read", "args": {"q": private}}, ANSWER,
    ))
    with app_for(tmp_path, fake) as client:
        state = client.app.state
        headers = desktop(client)
        session_id = home_session(client, headers)
        add_catalog(client)
        events = stream(client, session_id, headers, enabledMcpServerIds=["catalog"])
        message = events[-1][1]["assistantMessage"]
        context = message["context"]
        card = context["pendingApproval"]
        assert card["payload"]["arguments"] == {"q": private}
        assert context["deliverables"] and context["toolRuns"]
        pairing = state.device_auth.create_pairing_session(("api:access",), 60)
        device = state.device_auth.exchange_pairing_code(
            pairing.pairing_id, pairing.pairing_code, "Test device", "ios",
        )
        mobile = {"Authorization": f"Bearer {device.access_token}"}
        path = f"/api/sessions/{session_id}"
        branch = f"{path}/messages/{message['id']}/branch"
        for response in (client.get(path, headers=mobile), client.post(branch, headers=mobile)):
            response.raise_for_status()
            assert private not in response.text and "result.txt" not in response.text
            if messages := response.json()["messages"]:
                visible = messages[-1]["context"]
                assert not visible.get("pendingApproval") and not visible["deliverables"]
                assert not visible["toolRuns"]

        # Replay the same events to both clients, with no timing dependence on the worker.
        replay = AnswerRun(session_id, "Review the data", events=events)
        with monkeypatch.context() as patch:
            patch.setattr(state.answer_runs, "get", lambda _: replay)
            response = client.get(f"{path}/answer/stream", headers=mobile)
            followed = read_events(response)
            assert private not in response.text and all(name != "approval" for name, _ in followed)
            assert "result.txt" not in response.text
            visible = followed[-1][1]["assistantMessage"]["context"]
            assert not visible.get("pendingApproval") and not visible["deliverables"]
            assert not visible["toolRuns"]
            assert private in client.get(f"{path}/answer/stream", headers=headers).text

        decide(client, card, headers, "reject")
        resume(client, session_id, card, headers)
        published = client.get(path, headers=mobile).json()["messages"][-1]["context"]
        assert published["deliverables"] == context["deliverables"]
        assert not published["toolRuns"]


@pytest.fixture
def offline_python(tmp_path, monkeypatch):
    # Use the installed CPython 3.12 test environment (including Pillow) as the
    # offline package set. The native helper, self-test and process are real.
    manager = RuntimeManager()
    env = tmp_path / "runtime" / "offline"
    subprocess.run(
        [manager.uv_path, "venv", "--offline", "--python", sys.executable, str(env)],
        check=True,
    )
    site = next(env.glob("**/site-packages"))
    packages = Path(PIL.__file__).parent.parent
    for folder in ("PIL", "pillow.libs"):
        if (packages / folder).is_dir():
            shutil.copytree(packages / folder, site / folder)
    (env / "requirements.txt").write_text(f"Pillow=={PIL.__version__}\n")
    monkeypatch.setattr(RuntimeManager, "_starter", lambda _self: env)
    check = manager.selftest()
    assert check.ok and check.canary_ok, check


def test_stop_reaches_the_running_guest(tmp_path, monkeypatch, offline_python):
    started = Event()
    actual = RuntimeManager.run_python

    def observe(self, **kwargs):
        assert kwargs["stop_event"] is not None
        started.set()
        return actual(self, **kwargs)

    monkeypatch.setattr(RuntimeManager, "run_python", observe)
    fake = FakeProvider(agent_replies(
        "Done.", {"action": "run_python", "code": "import time\ntime.sleep(5)"}, ANSWER,
    ))
    with app_for(tmp_path, fake) as client, ThreadPoolExecutor(1) as pool:
        session_id = ready_session(client)
        headers = desktop(client)
        endpoint = f"/api/sessions/{session_id}"
        answer = pool.submit(
            client.post, f"{endpoint}/messages/stream", headers=headers,
            json={"content": "Run the task", "useTools": True},
        )
        assert started.wait(10)
        time.sleep(0.1)
        stopped = time.monotonic()
        assert client.post(f"{endpoint}/answer/stop", headers=headers).status_code == 204
        assert read_events(answer.result(timeout=1))[-1][0] == "stopped"
        assert time.monotonic() - stopped < 1
        with client.app.state.knowledge_service.sessions() as db:
            assert db.scalars(select(ToolRun)).one().status == "stopped"


# A small OOXML workbook keeps this offline exercise independent of wheel downloads.
# The guest reads all five inputs, writes the formula and computes its cached value.
SCRIPT = '''
import csv, json
from pathlib import Path
from zipfile import ZipFile
from PIL import Image, ImageDraw

root = Path("inputs")
index = json.loads((root / "index.json").read_text())
values = sorted(int((root / r["passage"]).read_text().split()[-1])
                for r in index if r["kind"] == "paper")
assert len(values) == 3
csv_file = next(root / row["original"] for row in index if "original" in row)
with csv_file.open() as table:
    values.append(int(next(csv.DictReader(table))["count"]))
reading = next((root / "web").glob("*.reading.txt")).read_text()
values.append(int(reading.split()[-1]))
print("Total:", sum(values))
rows = "".join(f'<row r="{i}"><c r="A{i}"><v>{v}</v></c></row>' for i,v in enumerate(values,1))
rows += f'<row r="6"><c r="A6"><f>SUM(A1:A5)</f><v>{sum(values)}</v></c></row>'
ns = "http://schemas.openxmlformats.org"
ss = ns + "/spreadsheetml/2006/main"
rels = ns + "/officeDocument/2006/relationships"
pkg = ns + "/package/2006"
mime = "application/vnd.openxmlformats-officedocument.spreadsheetml"
def relationship(kind, target):
    return (f'<Relationships xmlns="{pkg}/relationships"><Relationship Id="rId1" '
            f'Type="{rels}/{kind}" Target="{target}"/></Relationships>')
with ZipFile("outputs/results.xlsx","w") as z:
    z.writestr("[Content_Types].xml", f'<Types xmlns="{pkg}/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-'
        'package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{mime}.sheet.main+xml"/>'
        f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{mime}.worksheet+xml"/>'
        '</Types>')
    z.writestr("_rels/.rels", relationship("officeDocument", "xl/workbook.xml"))
    z.writestr("xl/_rels/workbook.xml.rels", relationship("worksheet", "worksheets/sheet1.xml"))
    z.writestr("xl/workbook.xml", f'<workbook xmlns="{ss}" xmlns:r="{rels}"><sheets>'
        '<sheet name="Counts" sheetId="1" r:id="rId1"/></sheets></workbook>')
    z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{ss}"><sheetData>{rows}'
        '</sheetData></worksheet>')
image = Image.new("RGB", (100, 80), "white")
for i, v in enumerate(values):
    ImageDraw.Draw(image).rectangle((20*i, 79-v, 20*i+14, 79), fill="navy")
image.save("outputs/plot.png")
'''


class PublicSearch:
    available = True

    def __init__(self):
        self.sent = []

    def search(self, query):
        self.sent.append(query)
        assert query == "published counts"
        return WebSearchOut(
            mode="tavily", query=query, answer="",
            sources=[WebSearchSourceOut(title="New counts", url=URL, snippet="Web observations.")],
        )


def selected_material(client, headers):
    base = client.post("/api/knowledge-bases", headers=headers, json={
        "title": "Counts", "question": "How many?", "description": "Offline comparison.",
    }).json()["id"]
    sources = [
        client.post("/api/sources", headers=headers, json={
            "knowledgeBaseId": base, "title": f"Paper {number}", "kind": "paper",
            "content": f"The study reported a count of {number}",
        }).json()["source"]["id"]
        for number in (2, 3, 4)
    ]
    csv = client.post(
        "/api/captures/assets", headers={**headers, "Content-Type": "text/csv"},
        params={"knowledgeBaseId": base, "title": "Table", "fileName": "data.csv"},
        content=b"count\n5\n",
    )
    assert csv.is_success, csv.text
    while client.app.state.processing_worker.run_once(ai=False):
        pass
    sources.append(csv.json()["importResult"]["source"]["id"])
    response = client.post(f"/api/knowledge-bases/{base}/sessions", headers=headers,
                           json={"selectedSourceIds": sources})
    return response.json()["id"]


def test_home_tools_stage_mentioned_readings_and_resume_both_package_decisions(
    tmp_path, monkeypatch,
):
    calls = []

    def resolve(_manager, packages, *, index_url, stop_event):
        assert stop_event is not None and not stop_event.is_set()
        calls.append("resolve")
        lock = "extra==1 --hash=sha256:" + "1" * 64 + "\n"
        return ResolvedPackagePlan(
            tuple(packages), lock, hashlib.sha256(lock.encode()).hexdigest(),
            {"extra.whl": "1" * 64}, {"extra": "1"},
        )

    def install(_manager, plan, *, stop_event):
        assert stop_event is not None and not stop_event.is_set()
        calls.append("install")
        return tmp_path

    def execute(_manager, *, stop_event, **kwargs):
        assert stop_event is not None and not stop_event.is_set()
        calls.append("execute")
        return RunnerOutcome(True, 0, False, False, 10, "ok", "", True, "landlock+seccomp")

    monkeypatch.setattr(RuntimeManager, "resolve_packages", resolve)
    monkeypatch.setattr(RuntimeManager, "ensure_lock_venv", install)
    monkeypatch.setattr(RuntimeManager, "run_python", execute)
    fake = FakeProvider(agent_replies(
        "Done.", {"action": "run_python", "code": "print('ok')", "packages": ["extra"]}, ANSWER,
    ))
    with app_for(tmp_path, fake) as client:
        headers = desktop(client)
        selected = selected_material(client, headers)
        library = client.get(f"/api/sessions/{selected}", headers=headers).json()
        ready_session(client)  # Another library outside the Home mention.
        session_id = home_session(client, headers)
        events = stream(client, session_id, headers, knowledgeBaseIds=[library["knowledgeBaseId"]])
        paused = events[-1][1]["assistantMessage"]
        lookup = paused["context"]["pendingApproval"]
        assert lookup["kind"] == "packages_lookup" and not calls
        service = client.app.state.knowledge_service
        with service.sessions() as db:
            raw = db.get(KnowledgeSession, session_id).messages[-1].context_json
            state = json.loads(raw)["action_resume"]
            run = db.get(ToolRun, lookup["runId"])
            manifest = json.loads(run.input_manifest_json)
            producer = json.loads(run.args_json)["producer_deps"]
        assert not state["selected"] and state["checkpoint"]["private_seen"]
        assert state["checkpoint"]["pending_call_name"] == "run_python"
        assert {row["source_id"] for row in manifest} == set(library["selectedSourceIds"])
        assert producer["sourceIds"] and set(producer["sourceIds"]) <= set(state["pins"])
        assert "producer_deps" not in lookup["payload"]
        assert state["pins"] == {
            row["source_id"]: [row["revision_id"], row["content_hash"]] for row in manifest
        }
        assert all(row["passage"] in row["files"] and "original" not in row for row in manifest)
        decide(client, lookup, headers)
        assert not calls
        second = resume(client, session_id, lookup, headers)[-1][1]["assistantMessage"]
        lock = second["context"]["pendingApproval"]
        assert second["id"] == paused["id"] and lock["kind"] == "packages"
        assert lock["runId"] == lookup["runId"] and calls == ["resolve"]
        decide(client, lock, headers)
        assert calls == ["resolve"]
        final = resume(client, session_id, lock, headers)[-1][1]["assistantMessage"]
        assert calls == ["resolve", "install", "execute"]
        assert final["id"] == paused["id"] and final["context"]["pendingApproval"] is None
        [receipt] = final["context"]["toolRuns"]
        assert receipt["status"] == "completed" and receipt["ungrounded_script"]


def test_python_stages_the_reading_identified_by_the_previous_tool_result(tmp_path, monkeypatch):
    # Exercise an input outside the automatic window with two small readings.
    monkeypatch.setattr("gunther.ask_turns.IMPLICIT_INPUT_LIMIT", 1)

    def use_result(request):
        observation = json.loads(request["messages"][-1]["content"])
        if "results" in observation:
            # The implicit window holds one note. Read the other, regardless of library order.
            [index] = (tmp_path / "runs" / "turns").glob("*/inputs/index.json")
            [staged] = json.loads(index.read_text())
            [extra] = [hit for hit in observation["results"] if hit["title"] != staged["title"]]
            return {"calls": [{"name": "read_source", "arguments": {"ref": extra["ref"]}}]}
        assert observation["status"] == "ok"
        assert "CD3D is a marker" in observation["text"]
        return {"calls": [{"name": "run_python", "arguments": {
            "code": "print('ok')", "inputs": [observation["ref"]], "packages": ["extra"],
        }}]}

    fake = FakeProvider(agent_replies(
        use_result, {"action": "search_library", "query": "CD3D marker"}, ANSWER,
    ))
    with app_for(tmp_path, fake) as client:
        headers = desktop(client)
        session_id = ready_session(client)
        library = client.get(f"/api/sessions/{session_id}", headers=headers).json()
        client.post("/api/sources", headers=headers, json={
            "knowledgeBaseId": library["knowledgeBaseId"], "title": "Gene note",
            "kind": "note", "content": "CD3D is a marker gene on chromosome 11.",
        }).raise_for_status()
        events = stream(client, session_id, headers)
        context = events[-1][1]["assistantMessage"]["context"]
        assert [s["tool"] for s in context["steps"]] == [
            "search_library", "read_source", "run_python",
        ]
        assert context["steps"][1]["found"] == 1
        assert any("first 1" in note for note in context["notes"])
        card = context["pendingApproval"]
        with client.app.state.knowledge_service.sessions() as db:
            manifest = json.loads(db.get(ToolRun, card["runId"]).input_manifest_json)
        assert len(manifest) == 2
        assert {row["title"] for row in manifest} == {"Markers", "Gene note"}
        inputs = tmp_path / "runs" / card["runId"] / "inputs"
        assert json.loads((inputs / "index.json").read_text()) == manifest
        assert all((inputs / row["passage"]).is_file() for row in manifest)
        assert context["steps"][-1]["run_id"] == card["runId"]
        assert context["steps"][-1]["status"] == "paused"


def test_offline_comparison_save_resume_and_reproduce(tmp_path, offline_python):
    pages = Pages(body=b"<html><title>Latest count</title><p>New observation 6</p></html>")
    queries = ["published counts"]

    def continue_from_results(request):
        search, *completed = [
            json.loads(msg["content"]) for msg in request["messages"] if msg["role"] == "tool"
        ]
        assert search["queries"][0]["results"][0]["url"] == URL
        if not completed:
            return {"calls": [{"name": "web_fetch", "arguments": {"url": URL}}]}
        web_result = completed[0]
        assert web_result["receipt"]["path"].startswith("inputs/web/")
        if len(completed) == 1:
            return {"calls": [{"name": "run_python", "arguments": {
                "code": SCRIPT, "goal": "Compare counts",
            }}]}
        [_, computed] = completed
        assert {"results.xlsx", "plot.png"} <= {file["name"] for file in computed["files"]}
        return {"calls": [{"name": "library_save", "arguments": {"files": [
            {"run_id": web_result["run_id"], "name": "web"},
            {"run_id": computed["run_id"], "name": "results.xlsx"},
        ]}}]}

    fake = FakeProvider(
        agent_replies(continue_from_results, {"action": "search_web", "queries": queries}, ANSWER),
        write_lock_path=tmp_path / "gunther.sqlite",
    )
    with web_app(tmp_path, fake, pages) as client:
        headers = desktop(client)
        service = client.app.state.knowledge_service
        service.web_search = PublicSearch()
        session_id = selected_material(client, headers)
        events = stream(
            client, session_id, headers, skill="analyze", web=True,
            content="Compare counts with the latest report and save the report and workbook.",
        )
        search_card = events[-1][1]["assistantMessage"]["context"]["pendingApproval"]
        assert search_card["kind"] == "web_search"
        assert search_card["payload"]["queries"] == queries
        assert not service.web_search.sent and not pages.fetched
        decide(client, search_card, headers)
        assert not service.web_search.sent
        events = resume(client, session_id, search_card, headers)
        web_card = events[-1][1]["assistantMessage"]["context"]["pendingApproval"]
        assert service.web_search.sent == queries
        assert web_card["kind"] == "web_url" and web_card["payload"]["url"] == URL
        decide(client, web_card, headers)
        assert not pages.fetched
        events = resume(client, session_id, web_card, headers)
        assert [name for name, _ in events[-2:]] == ["approval", "done"], events
        card = events[-2][1]["approval"]
        paused = events[-1][1]["assistantMessage"]
        scratch = tmp_path / "runs" / "turns" / paused["id"]
        assert (scratch / "inputs" / "index.json").is_file()
        context = paused["context"]
        assert context["toolsEnabled"] and context["pendingApproval"] == card
        assert card["kind"] == "save_library"
        assert len(card["payload"]["files"]) == 2
        assert pages.fetched == [URL]
        follow = client.get(f"/api/sessions/{session_id}/answer/stream", headers=headers)
        assert follow.status_code == 204
        outputs = {item["name"]: item for item in context["deliverables"]}
        assert outputs["results.xlsx"]["preview"]["formula_count"] == 1
        assert outputs["plot.png"]["preview"]["raw_rgba_sha256"]
        python_id = outputs["results.xlsx"]["runId"]
        assert outputs["plot.png"]["runId"] == python_id
        assert paused["citations"] == []
        with service.sessions() as db:
            assert not list(db.scalars(select(Source).where(Source.origin_json.is_not(None))))
            recipe = db.get(ToolRun, python_id)
            assert "Total: 20" in recipe.stdout_excerpt
            receipt = json.loads(recipe.receipt_json)
            assert receipt["canary_ok"] and not receipt["ungrounded_script"]
        decision = decide(client, card, headers)
        assert decision["status"] == "consumed"
        url = f"/api/sessions/{session_id}/approvals/{card['id']}/resume"
        assert client.post(url, headers=headers).status_code == 409
        final = client.get(f"/api/sessions/{session_id}", headers=headers).json()["messages"][-1]
        assert final["id"] == paused["id"]
        assert final["context"]["pendingApproval"] == decision
        assert final["context"]["deliverables"] == context["deliverables"]
        assert [step["tool"] for step in final["context"]["steps"]] == [
            "search_web", "web_fetch", "run_python", "library_save",
        ]
        assert final["citations"] == []
        saved = decision["receipt"]
        assert saved["status"] == "completed" and saved["run_id"] == decision["runId"]
        assert len(saved["sourceIds"]) == 2 and not saved["reusedSourceIds"]
        assert service.web_search.sent == queries
        assert pages.fetched == [URL] and not fake.write_lock_failures
        with service.sessions() as db:
            messages = db.get(KnowledgeSession, session_id).messages
            assert len(messages) == 2
            assert "action_resume" not in json.loads(messages[-1].context_json)
            assert json.loads(messages[-1].citations_json) == []
            assert not conversation_pool(messages)
            snapshot = db.scalars(select(WebSnapshot)).one()
            assert snapshot.original_url == URL
            origins = {
                source.id: json.loads(source.origin_json)
                for source in db.scalars(select(Source).where(Source.origin_json.is_not(None)))
            }
            assert set(origins) == set(saved["sourceIds"])
            web = origins[snapshot.source_id]
            assert web["kind"] == "web" and web["runId"] == web_card["runId"]
            [derived] = [origin for origin in origins.values() if origin["kind"] == "tool_run"]
            assert derived["runId"] == python_id and derived["name"] == "results.xlsx"
            assert derived["sha256"] == outputs["results.xlsx"]["sha256"]
            assert len([row for row in derived["inputs"] if "sourceId" in row]) == 4
        replay = client.post(f"/api/tools/runs/{python_id}/rerun", headers=headers)
        assert replay.is_success, replay.text
        assert not scratch.exists()
        assert replay.json()["status"] == "reproduced"
        assert replay.json()["newRunId"] != python_id and pages.fetched == [URL]
