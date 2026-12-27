"""Ask's offline action loop, approval boundaries and computed citations."""

import hashlib
import json
import re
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
from fake_models import FakeProvider, agent_replies, gateway, is_planning
from sqlalchemy import select
from test_agent import (
    SIDECAR,
    Pages,
    app_for,
    lib,
    method_check,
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
from gunther.agent import AskAgent
from gunther.answer_runs import AnswerRun, Stopped
from gunther.ask_research import Budget
from gunther.ask_turns import conversation_pool
from gunther.evidence import Evidence, Tool, Toolbox, ToolFailure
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


def test_malformed_planner_can_only_fall_back_to_library_search():
    calls = []
    tools = Toolbox((
        serial("run_python"), serial("web.fetch", "fetch"), serial("server.lookup", "mcp"),
        web(forbidden), lib(lambda q: calls.append(q) or []),
    ))
    fake = FakeProvider("broken", "still broken", agent_replies("Hello.", ANSWER))
    result = run(fake, tools, question="Locate the methods", budget=Budget(runs=2))
    assert calls == ["Locate the methods"]
    assert [step.tool for step in result.steps] == ["search_library"]
    fake = FakeProvider("broken", "still broken", agent_replies("Hello.", ANSWER))
    assert not run(fake, replace(tools, tools=tools.tools[:-1])).steps


def test_automatic_claim_lookup_never_sends_a_private_claim_to_an_external_tool():
    calls = []
    tools = Toolbox((
        serial("run_python"), serial("web.fetch", "fetch"),
        serial("library.save", "stage"), serial("command.convert"),
        serial("server.lookup", "mcp"), web(forbidden),
        Tool("other_search", "External search", forbidden, "outside"),
        lib(lambda q: calls.append(q) or []),
    ))
    chosen = gateway(FakeProvider(forbidden))
    claim = "The measured value was 37 [?]."
    receipt = Evidence("run", "Test", "The measured value was 37", ref=1, run_id="r1")
    checked = AskAgent(chosen).look_up(
        chosen.models[0], claim, tools, forbidden, [], [], lambda _: None, pool=[receipt],
    )
    assert checked == claim and calls == ["The measured value was 37"]


def test_clean_question_search_does_not_leak_history_or_private_passages(tmp_path):
    queries = []
    context = ToolContext(tmp_path, use_web=True)
    question = "Find recent results"
    hit = page("Latest report", URL, "New observations.")
    normal = agent_replies("Hello.", {"action": "search_web", "query": "private data"})

    def reply(request):
        if "Draft a public web search" in request["messages"][0]["content"]:
            assert request["messages"][-1]["content"] == question
            assert "private" not in request["messages"][-1]["content"]
            assert len(request["messages"]) == 2
            return json.dumps({"query": "public data"})
        return normal(request)

    fake = FakeProvider(reply)
    result = run(
        fake, Toolbox((web(lambda q: queries.append(q) or [hit]),)), question=question,
        pool=[passage("Secret", "private data", ref=1)], brief="private brief",
        tool_context=context,
    )
    assert not result.error
    assert queries == ["public data"]
    assert context.tainted_by_external and context.given_urls == {URL}
    assert all("search_web:" not in r["messages"][-1]["content"]
               for r in fake.requests if is_planning(r))


def test_python_is_a_separate_fenced_call_with_a_bounded_repair_budget(tmp_path):
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    (inputs / "index.json").write_text('[{"title": "Selected rows"}]')
    context = ToolContext(tmp_path)
    attempts = []

    def execute(args):
        attempts.append(args)
        assert args["code"] == f"print({len(attempts)})\n"
        return ToolResult(
            receipt={"run_id": f"r{len(attempts)}", "wall_ms": 1000, "canary_ok": True,
                     "stderr_excerpt": "Traceback from the guest"},
            error="Script failed",
        )

    normal = agent_replies(
        "Could not finish.",
        {"action": "run_python", "goal": "Normalize rows", "packages": ["numpy"],
         "args": {"code": "forbidden"}}, ANSWER,
        checked=method_check((True, True)),
    )

    def reply(request):
        if "one self-contained Python" in request["messages"][0]["content"]:
            prompt = request["messages"][-1]["content"]
            assert "Selected rows" in prompt and "Normalize rows" in prompt
            assert "Recompute totals" in request["messages"][0]["content"]
            assert ("Traceback from the guest" in prompt) == bool(attempts)
            return f"Example\n```python\nprint({len(attempts) + 1})\n```\nEnd"
        return normal(request)

    result = run(
        FakeProvider(reply), Toolbox((serial("run_python", call=execute),)),
        tool_context=context, skill=ask_skills()["analyze"],
    )
    assert [a["timeout_seconds"] for a in attempts] == [90, 89, 88]
    assert all(a["packages"] == ["numpy"] for a in attempts)
    assert len(result.tool_runs) == 3
    assert result.steps[0].out()["wall_ms"] == 1000
    assert result.steps[0].out()["status"] == "failed"


def test_two_structured_actions_in_one_plan_are_refused(tmp_path):
    fake = FakeProvider(agent_replies("Hello.", {"actions": [
        {"action": "run_python", "goal": "Compute"}, {"action": "server.lookup"},
    ]}))
    tools = Toolbox((serial("run_python"), serial("server.lookup", "mcp")))
    assert not run(fake, tools, tool_context=ToolContext(tmp_path)).steps


def test_repeated_python_goal_is_reported_to_the_planner_and_the_user(tmp_path):
    plan = {"action": "run_python", "goal": "Count rows"}
    normal = agent_replies("Done.", plan, {**plan, "goal": " count  ROWS "}, ANSWER)
    attempts = []

    def reply(request):
        if "one self-contained Python" in request["messages"][0]["content"]:
            attempts.append(request)
            return "```python\nprint(1)\n```"
        return normal(request)

    events = []
    fake = FakeProvider(reply)
    result = run(
        fake, Toolbox((serial("run_python", call=lambda args: ToolResult()),)),
        tool_context=ToolContext(tmp_path), events=events.append,
    )
    assert len(attempts) == 1
    assert result.steps[-1].status == "failed" and "already" in result.steps[-1].error
    assert any(event.get("status") == "failed" for event in events)
    final_plan = [request for request in fake.requests if is_planning(request)][-1]
    assert "refused" in final_plan["messages"][-1]["content"]


def test_sufficient_library_search_with_tools_does_not_force_another_plan(tmp_path):
    fake = FakeProvider(agent_replies(
        "A marker [1].", {"action": "search_library", "query": "marker"}, ANSWER,
        kept=lambda _: '{"keep":[1],"sufficient":true}',
    ))
    result = run(
        fake, Toolbox((lib(lambda _: [passage("Cells", "A marker.")]), serial("run_python"))),
        tool_context=ToolContext(tmp_path),
    )
    assert result.steps[0].found == 1
    assert sum(is_planning(request) for request in fake.requests) == 1


def test_failed_search_taints_even_a_previously_given_link(tmp_path):
    def failed(_query):
        raise ToolFailure("Diagnostic from the search provider")

    context = ToolContext(tmp_path, given_urls={URL})

    def fetch(_args):
        assert context.tainted_by_external
        return ToolResult(pending_approval={"title": "Fetch?", "runId": "run"})

    fake = FakeProvider(agent_replies(
        "Done.", {"action": "search_library", "query": "marker"},
        {"action": "web.fetch", "args": {"url": URL}},
    ))
    result = run(
        fake, Toolbox((lib(failed), serial("web.fetch", "fetch", fetch))),
        tool_context=context,
    )
    assert result.checkpoint.tainted and result.checkpoint.given_urls == [URL]


def test_run_citation_checks_consistency_and_preserves_its_identity():
    receipt = Evidence("run", "Analysis", "Total 37", run_id="r1", ref=1,
                       tool_name="run_python", epistemic_label="computed")
    assert receipt.key == ("run", "r1", hashlib.sha256(b"Total 37").hexdigest())
    assert replace(receipt, run_id="r2").key != receipt.key
    fake = FakeProvider(agent_replies(
        "The computed total was 37 [1].", ANSWER,
        checked={"sentences": [{"n": 1, "verdict": "supported"}]},
    ))
    result = run(fake, Toolbox(), pool=[receipt])
    assert result.checked and result.evidence == [receipt]
    assert result.coverage["claims"][0]["reason"] == "Matches output"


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
        [request] = [r for r in fake.requests if is_planning(r)]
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
        checked={"sentences": [{"n": 1, "verdict": "supported"}]},
    )

    def reply(request):
        if "Draft a public web search" in request["messages"][0]["content"]:
            return '{"query":""}'
        return normal(request)

    with web_app(tmp_path, FakeProvider(reply), pages) as client:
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

    def reply(request):
        if "Draft a public web search" in request["messages"][0]["content"]:
            return '{"query":""}'
        return normal(request)

    monkeypatch.setattr("gunther.tools.mcp_client.server_client", forbidden)
    with web_app(tmp_path, fake := FakeProvider(reply), pages) as client:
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
        assert context["steps"][-1]["status"] == "rejected"
        assert any("The user declined" in req["messages"][-1]["content"] for req in fake.requests)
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
            visible = response.json()["messages"][-1]["context"]
            assert not visible.get("pendingApproval") and not visible["deliverables"]
            assert not visible["toolRuns"] and private not in response.text
            assert "result.txt" not in response.text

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
    normal = agent_replies("Done.", {"action": "run_python", "goal": "Wait"}, ANSWER)

    def reply(request):
        if "one self-contained Python" in request["messages"][0]["content"]:
            return "```python\nimport time\ntime.sleep(5)\n```"
        return normal(request)

    with app_for(tmp_path, FakeProvider(reply)) as client, ThreadPoolExecutor(1) as pool:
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

    def search(self, query):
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


def python_model(*plans):
    normal = agent_replies("Done.", *plans, ANSWER)

    def reply(request):
        if "one self-contained Python" in request["messages"][0]["content"]:
            return "```python\nprint('ok')\n```"
        return normal(request)

    return FakeProvider(reply)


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
    fake = python_model({"action": "run_python", "goal": "Summarize", "packages": ["extra"]})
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
            manifest = json.loads(db.get(ToolRun, lookup["runId"]).input_manifest_json)
        assert not state["selected"] and state["checkpoint"]["tainted"]
        assert {row["source_id"] for row in manifest} == set(library["selectedSourceIds"])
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


def test_mixed_read_then_python_extends_the_initial_library_snapshot(tmp_path, monkeypatch):
    # Exercise an input outside the automatic window with two small readings.
    monkeypatch.setattr("gunther.ask_turns.IMPLICIT_INPUT_LIMIT", 1)
    fake = python_model(
        {"action": "search_library", "query": "CD3D marker"},
        {"actions": [
            {"action": "read_source", "query": "1"},
            {"action": "run_python", "goal": "Compare", "inputs": [1], "packages": ["extra"]},
        ]},
    )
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
        assert {row["title"] for row in manifest} == {"Markers", "Gene note"}
        inputs = tmp_path / "runs" / card["runId"] / "inputs"
        assert json.loads((inputs / "index.json").read_text()) == manifest
        assert all((inputs / row["passage"]).is_file() for row in manifest)
        [prompt] = [r["messages"][-1]["content"] for r in fake.requests
                    if "one self-contained Python" in r["messages"][0]["content"]]
        assert all(row["passage"] in prompt for row in manifest)


def test_offline_comparison_save_resume_and_reproduce(tmp_path, offline_python):
    pages = Pages(body=b"<html><title>Latest count</title><p>New observation 6</p></html>")
    normal = agent_replies(
        "The computed total was 20 [3].", ANSWER,
        checked=method_check((True, True), [{"n": 1, "verdict": "supported"}]),
    )
    stages = []

    def reply(request):
        system = request["messages"][0]["content"]
        prompt = request["messages"][-1]["content"]
        if "Draft a public web search" in system:
            assert "Paper 2" not in prompt
            return '{"query": "published counts"}'
        if "one self-contained Python" in system:
            assert "inputs/web/" in prompt and "data.csv" in prompt and "Paper 2" in prompt
            return f"```python\n{SCRIPT}\n```"
        if is_planning(request):
            runs = dict(re.findall(r"^- (web\.fetch|run_python) (\w+):", prompt, re.M))
            if not stages:
                assert URL in prompt
                plan = {"action": "web.fetch", "args": {"url": URL}}
            elif len(stages) == 1:
                plan = {"action": "run_python", "goal": "Compare counts", "inputs": [2]}
            else:
                assert "results.xlsx" in prompt and "plot.png" in prompt, prompt
                plan = {"action": "library.save", "args": {"files": [
                    {"run_id": runs["web.fetch"], "name": "web"},
                    {"run_id": runs["run_python"], "name": "results.xlsx"},
                ]}}
            stages.append(plan["action"])
            return json.dumps(plan)
        return normal(request)

    fake = FakeProvider(reply, write_lock_path=tmp_path / "gunther.sqlite")
    with web_app(tmp_path, fake, pages) as client:
        headers = desktop(client)
        service = client.app.state.knowledge_service
        service.web_search = PublicSearch()
        session_id = selected_material(client, headers)
        events = stream(
            client, session_id, headers, skill="analyze", web=True,
            content="Compare counts with the latest report and save the report and workbook.",
        )
        web_card = events[-1][1]["assistantMessage"]["context"]["pendingApproval"]
        assert web_card["kind"] == "web_url" and web_card["payload"]["url"] == URL
        assert stages == ["web.fetch"] and not pages.fetched
        decide(client, web_card, headers)
        assert not pages.fetched
        events = resume(client, session_id, web_card, headers)
        assert stages == ["web.fetch", "run_python", "library.save"]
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
        [citation] = [item for item in final["citations"] if item["kind"] == "run"]
        assert citation["kind"] == "run" and citation["runId"] == python_id
        assert citation["epistemicLabel"].casefold() == "computed"
        assert pages.fetched == [URL] and not fake.write_lock_failures
        with service.sessions() as db:
            messages = db.get(KnowledgeSession, session_id).messages
            assert len(messages) == 2
            assert "action_resume" not in json.loads(messages[-1].context_json)
            assert any(item.run_id == python_id for item in conversation_pool(messages))
            assert db.scalars(select(WebSnapshot)).one().original_url == URL
            origins = [json.loads(s.origin_json) for s in db.scalars(
                select(Source).where(Source.origin_json.is_not(None))
            )]
            [derived] = [origin for origin in origins if origin["kind"] == "tool_run"]
            assert derived["runId"] == python_id
            assert len([row for row in derived["inputs"] if "sourceId" in row]) == 4
        replay = client.post(f"/api/tools/runs/{python_id}/rerun", headers=headers)
        assert replay.is_success, replay.text
        assert not scratch.exists()
        assert replay.json()["status"] == "reproduced"
        assert replay.json()["newRunId"] != python_id and pages.fetched == [URL]
