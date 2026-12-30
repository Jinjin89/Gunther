# ruff: noqa: E501
"""The Artifacts agent: the orchestrator's decisions, what code lets through, what each action
does to the workspace, and what a turn costs. The models are fakes with scripted decisions."""

import itertools
import json
import re
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import openai
import pytest
from fake_models import (
    FakeProvider,
    api_error,
    gateway,
    is_answering,
    is_orchestrating,
    is_sentence_checking,
    is_support_checking,
    orchestrator_replies,
    studio_task,
)
from pydantic import ValidationError
from sqlalchemy import select
from test_artifact_steps import library_tool, replacing
from test_output_skills import (
    SLIDES,
    SLIDES_APPROACH,
    SLIDES_OUTLINE,
    saved_skill_output,
)
from test_outputs import (
    app_for,
    approve_output,
    built,
    in_background,
    library,
    output_turn,
    read_events,
    route,
    saved_output,
    wait_for,
    workspace,
)
from test_outputs import (
    output_replies as staged_output_replies,
)

from gunther import trace
from gunther.answer_runs import AnswerRun, Stopped
from gunther.artifact_actions import ANSWERER, Act, Gate, Mapped, validate
from gunther.artifact_agent import ORCHESTRATOR, ArtifactAgent, TurnContext
from gunther.artifact_manifest import artifact_manifest_hash
from gunther.artifact_view import (
    AgentLimits,
    Numbering,
    View,
    build_view,
    build_view_fitted,
    ranges,
)
from gunther.artifact_workspace import (
    CONVERSATION_PENDING,
    ConversationBrief,
    Line,
    Pending,
    PlanRecord,
    Work,
    Workspace,
    WorkSpec,
    digest_part_inputs,
    dump_workspace,
    evidence_from_citation,
)
from gunther.checks import claim_text, finding, verdicts_of
from gunther.claim_checks import checker_inventory
from gunther.context import ContextLimits, budget_for_limits, tokens
from gunther.llm import ContextLengthError, ModelError
from gunther.models import (
    Artifact,
    ArtifactCheck,
    ArtifactConversation,
    ArtifactMessage,
    SourceIndexHead,
    SourceRevision,
)
from gunther.output_checks import support_inventory
from gunther.outputs import (
    BuiltOutput,
    FirstWrite,
    Notes,
    ParentWrite,
    Planned,
    Pool,
    check_heading_refs,
    section_hash,
    split_document,
)
from gunther.run_budget import BudgetedGateway, RunBudget
from gunther.schemas import ConversationCitationOut, PlanDraftOut, PlanPartOut, PreferenceLineOut
from gunther.service import KnowledgeService

_turns = itertools.count(1)


def conversations(base_id: str, tail: str = "") -> str:
    return f"/api/knowledge-bases/{base_id}/artifact-conversations{tail}"


# A conversation with a deck in it ----------------------------------------------------------------

REWRITTEN = (
    "## CD3D and CD19 set T and B cells apart\n\n- CD3D marks T cells [1]\n- CD19 marks B cells [2]"
)


def deck_replies(written: Any = SLIDES, **more: Any):
    return staged_output_replies(SLIDES_OUTLINE, written, **more)


def script(decisions: list[Any], inner=None, **more: Any):
    return orchestrator_replies(decisions, inner or deck_replies(), **more)


def a_deck(client, fake: FakeProvider, base_id: str, cid: str = "talk") -> str:
    """A saved Skills deck, which the conversation picks up as its work."""

    fake.replies[:] = [deck_replies()]
    version = saved_skill_output(
        client, base_id, kind="slides", conversationId=cid, conversationTitle="Markers talk",
    )
    client.get(conversations(base_id), headers=workspace(client))  # gives it its row and work
    return version["id"]


def turn(client, base_id: str, cid: str, text: str, kind: str = "message", **fields: Any):
    request = {
        "clientRequestId": f"turn_request_{next(_turns):04d}",
        "kind": kind,
        "text": text,
        **fields,
    }
    with client.stream(
        "POST",
        conversations(base_id, f"/{cid}/messages/stream"),
        headers=workspace(client),
        json=request,
    ) as response:
        assert response.status_code == 200, response.read()
        return read_events(response)


def done(events: list[tuple[str, dict]]) -> dict:
    assert events[-1][0] == "done", events[-1]
    return events[-1][1]


def kept(client, cid: str) -> tuple[Workspace, ConversationBrief]:
    with client.app.state.knowledge_service.sessions() as session:
        row = session.get(ArtifactConversation, cid)
        return KnowledgeService._load_workspace(row)


def versions_of(client) -> list[Artifact]:
    with client.app.state.knowledge_service.sessions() as session:
        return list(session.scalars(select(Artifact).order_by(Artifact.created_at)))


@pytest.mark.parametrize("stopped", [False, True], ids=["failed", "stopped"])
def test_rebuild_publishes_the_version_and_work_together(tmp_path, monkeypatch, stopped):
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        parent = a_deck(client, fake, base_id)
        state, _ = kept(client, "talk")
        before = state.works[0]
        action = {
            "clientRequestId": "rebuild_retry_1",
            "rebuild": {
                "artifactId": parent,
                "outline": [
                    {"id": item.id, "heading": item.heading, "goal": item.goal}
                    for item in before.outline
                ],
            },
        }
        service = client.app.state.knowledge_service
        with service.sessions.begin() as session:
            row = session.get(ArtifactConversation, "talk")
            state.pending = Pending(question="Who is the audience?", options=["Students"], message_id="question")
            state.asked_in_a_row = 2
            row.state_json = dump_workspace(state)
            original = row.state_json, row.brief_json, row.title
        with monkeypatch.context() as during_save:
            def fail_to_store(*args, **kwargs):
                reply = store_turn(*args, **kwargs)
                if kwargs.get("artifact") is not None:
                    if stopped:
                        raise Stopped
                    raise ValueError("The conversation could not be stored")
                return reply

            store_turn = service._commit_turn_reply
            during_save.setattr(service, "_commit_turn_reply", fail_to_store)
            failed = turn(client, base_id, "talk", "", "rebuild", **action)
        if stopped:
            assert failed[-1][0] == "stopped"
        else:
            assert failed[-1] == ("error", {"status": 400, "detail": "The conversation could not be stored"})
        assert [version.id for version in versions_of(client)] == [parent]
        with service.sessions() as session:
            row = session.get(ArtifactConversation, "talk")
            assert (row.state_json, row.brief_json, row.title) == original
            published = list(session.scalars(
                select(ArtifactMessage).where(ArtifactMessage.conversation_id == "talk")
                .where(ArtifactMessage.artifact_id.is_not(None))
            ))
            assert all(message.artifact_id == parent for message in published)
        retry = action | {"clientRequestId": "rebuild_after_rollback"}
        result = done(turn(client, base_id, "talk", "", "rebuild", **retry))
        assert result["artifact"]["versionNumber"] == 2
        rebuilt = kept(client, "talk")[0].works[0]
        assert rebuilt.version_id == result["artifact"]["id"]
        assert rebuilt.spec.design_version == before.spec.design_version
        assert rebuilt.spec.theme == before.spec.theme
        assert kept(client, "talk")[0].pending is None


@pytest.mark.parametrize("history", ["recorded", "interrupted", "unlinked"])
def test_published_turn_replay_leaves_the_conversation_unchanged(tmp_path, history):
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        parent = a_deck(client, fake, base_id, "interrupted")
        service = client.app.state.knowledge_service
        with service.sessions() as session:
            row = session.get(ArtifactConversation, "interrupted")
            old = row.state_json, row.brief_json, row.updated_at
        fake.replies[:] = [script([{"actions": [
            {"do": "make"},
            {"do": "save", "text": "Here is the deck."},
        ]}])]
        request = {"clientRequestId": "interrupted_turn_1"}
        result = done(turn(client, base_id, "interrupted", "Make the deck", "start", **request))
        version = result["artifact"]
        # Older writers committed the version before the conversation and its messages.
        if history != "recorded":
            with service.sessions.begin() as session:
                row = session.get(ArtifactConversation, "interrupted")
                row.state_json, row.brief_json, row.updated_at = old
                user = session.get(ArtifactMessage, result["message"]["payload"]["to"])
                reply = session.get(ArtifactMessage, result["message"]["id"])
                if history == "interrupted":
                    session.delete(user)
                    session.delete(reply)
                else:
                    user.kind = "message"
                    reply.payload_json = '{"imported":true}'
        calls = len(fake.requests)
        path = conversations(base_id, "/interrupted")
        detail = client.get(path, headers=workspace(client)).raise_for_status().json()
        if history != "recorded":
            assert [work["versionId"] for work in detail["works"]] == [parent]
            assert detail["active"] == detail["works"][0]["key"]
        reopened = client.get(route(base_id, version["id"]), headers=workspace(client))
        assert reopened.raise_for_status().json() == version
        replayed = done(turn(client, base_id, "interrupted", "Make the deck", "start", **request))
        assert replayed["artifact"] == version
        assert replayed["reply"] == result["reply"]
        assert replayed["message"] == (result["message"] if history == "recorded" else None)
        if history == "interrupted":
            conflict = turn(client, base_id, "interrupted", "Make a report", "start", **request)
            assert conflict[-1][0] == "error" and conflict[-1][1]["status"] == 409
        assert client.get(path, headers=workspace(client)).raise_for_status().json() == detail
        assert [row.id for row in versions_of(client)] == [parent, version["id"]]
        assert len(fake.requests) == calls


def test_typed_edit_keeps_the_existing_work_and_edited_length(tmp_path):
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        headers = workspace(client)
        parent = saved_skill_output(client, base_id, conversationId="report")
        client.get(conversations(base_id), headers=headers).raise_for_status()
        path = conversations(base_id, "/report")
        client.patch(f"{path}/brief", headers=headers, json={"spec": {"length": "2 pages"}}).raise_for_status()
        [before] = kept(client, "report")[0].works
        heading = "CD3D identifies T cells"
        content = parent["content"].replace(before.outline[1].heading, heading, 1)
        revision = client.post(
            route(base_id, parent["id"], "/edits"), headers=headers,
            json={"clientRequestId": "edit_before_turn_1", "content": content},
        ).raise_for_status().json()
        reopened = client.get(path, headers=headers).raise_for_status().json()["works"][0]
        assert reopened["versionId"] == parent["id"]
        assert reopened["spec"]["length"]["text"] == "2 pages"
        fake.replies[:] = [script([{"actions": [{"do": "reply", "text": "The report is ready."}]}])]
        assert done(turn(client, base_id, "report", "Continue here"))["outcome"] == "replied"
        [after] = kept(client, "report")[0].works
        assert after.version_id == revision["id"]
        assert after.spec == before.spec
        assert (after.outline[1].id, after.outline[1].heading) == (before.outline[1].id, heading)


def names(events: list[tuple[str, dict]], kind: str, state: str | None = None) -> list[str]:
    return [
        data["label"]
        for name, data in events
        if name == kind and (state is None or data.get("state") == state)
    ]


def requests_since(fake: FakeProvider, before: int) -> list[dict]:
    return fake.requests[before:]


def calls(fake: FakeProvider, before: int) -> int:
    return len(fake.requests) - before


def part_writes(fake: FakeProvider, before: int) -> list[str]:
    return [
        studio_task(request) for request in fake.requests[before:]
        if "working on one slide" in request["messages"][0]["content"]
    ]


def works_text(client, cid: str) -> list[str]:
    workspace_, _ = kept(client, cid)
    work = workspace_.works[0]
    return [work.parts[item.id].text for item in work.outline]


def seen_by_the_orchestrator(fake: FakeProvider, before: int = 0) -> list[str]:
    return [
        str(request["messages"][-1]["content"])
        for request in fake.requests[before:]
        if is_orchestrating(request)
    ]


@pytest.mark.parametrize("mode", ["selection", "library"])
@pytest.mark.parametrize("processing", ["ready", "partial"])
def test_selected_documents_reach_the_first_decision_before_evidence_is_loaded(
    tmp_path: Path, mode: str, processing: str
) -> None:
    selected = "Insulated rooms stayed cooler during the afternoon trial."
    fake = FakeProvider(script([{"actions": [{"do": "reply", "text": "Material is available."}]}]))
    with app_for(tmp_path, fake) as client:
        base_id, ids = library(client, title="Experiments", notes={
            "Thermal measurements": selected,
            "Unselected garden notes": "Watering changed the growth rate.",
        })
        with client.app.state.knowledge_service.sessions() as session:
            head = session.get(SourceIndexHead, ids["Thermal measurements"])
            session.get(SourceRevision, head.revision_id).state = processing
            session.commit()
        scope = {"mode": mode, "sourceIds": [ids["Thermal measurements"]]}
        created = client.post(
            conversations(base_id), headers=workspace(client),
            json={"id": "material-first", "scope": scope},
        )
        assert created.status_code == 201, created.text
        done(turn(client, base_id, "material-first", "Create slides from the selected material."))
        first = seen_by_the_orchestrator(fake)[0]
        assert "Material available in the chosen scope" in first
        assert "Thermal measurements" in first and selected in first
        assert "no evidence passages loaded yet; the material above is available" in first
        assert ("Unselected garden notes" in first) == (mode == "library")


def test_studio_understand_and_replan_refresh_the_approach_after_narrowing_scope(tmp_path: Path) -> None:
    def analyst(request):
        prompt = str(request["messages"][-1]["content"])
        assert "lead analyst" in prompt and "Goal: operating cost" in prompt
        (ref,) = re.findall(r"\[(\d+)\] \(Cost records", prompt)
        assert "The repairs cost 70 dollars" in prompt
        assert "Garden" not in prompt
        return json.dumps({
            "answer": "The repairs cost 70 dollars.",
            "insights": [{"claim": "Repair cost", "refs": [int(ref), 999]}],
        })

    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        settings = client.get("/api/settings/developer", headers=workspace(client)).json()
        assert settings == {"traces": False}
        base_id, ids = library(client, notes={
            "Estimates": "Estimates are collected separately.",
            "Cost records": "The repairs cost 70 dollars.", "Garden": "Grass seed grew.",
        })
        fake.replies[:] = [orchestrator_replies([{"actions": [
            {"do": "select", "artifact": "new:report"},
            {"do": "understand", "focus": "operating cost"},
            {"do": "reply", "text": "The approach is ready."},
        ]}], analyst)]
        client.post(conversations(base_id), headers=workspace(client), json={
            "id": "understand",
            "scope": {"mode": "selection", "sourceIds": [ids["Estimates"], ids["Cost records"]]},
        }).raise_for_status()
        result = done(turn(client, base_id, "understand", "Understand the operating cost first."))
        assert result["outcome"] == "replied" and result["artifact"] is None
        workspace_, _ = kept(client, "understand")
        (work,) = workspace_.works
        assert work.approach["method"] == "studio" and work.approach["storyline"] is None
        assert work.outline == [] and work.parts == {} and versions_of(client) == []
        [citation] = [item for item in workspace_.pool if item["source_id"] == ids["Cost records"]]
        assert work.cards[0].refs == [citation["ref"]]
        assert work.approach["memo"]["insights"][0]["refs"] == [citation["ref"]]

        narrowed = {"mode": "selection", "sourceIds": [ids["Estimates"]]}
        client.patch(conversations(base_id, "/understand"), headers=workspace(client), json={
            "scope": narrowed,
        }).raise_for_status()
        tasks = []

        def replan(request):
            prompt = str(request["messages"][-1]["content"])
            assert "The repairs cost 70 dollars" not in prompt and "Cost records" not in prompt
            if "lead analyst" in prompt:
                tasks.append("understand")
                (ref,) = re.findall(r"\[(\d+)\] \(Estimates", prompt)
                return json.dumps({
                    "answer": "Estimates are collected separately.",
                    "insights": [{"claim": "Separate estimates", "refs": [int(ref)]}],
                })
            if "planning a written report" in prompt:
                tasks.append("plan")
                assert "Answer: Estimates are collected separately." in prompt
                return json.dumps({
                    "title": "Estimates", "summary_heading": "How estimates are collected",
                    "sections": [],
                })
            assert "Review this storyline before any slide is written." in prompt
            return '{"verdict":"ready"}'

        fake.replies[:] = [orchestrator_replies([{"actions": [
            {"do": "plan", "change": "whole"},
            {"do": "reply", "text": "The outline is ready."},
        ]}], replan)]
        result = done(turn(client, base_id, "understand", "Plan from the remaining source."))
        assert result["outcome"] == "planned" and result["artifact"] is None
        assert tasks == ["understand", "plan"]
        after, _ = kept(client, "understand")
        (work,) = after.works
        assert work.studio_progress["memo"]["answer"] == "Estimates are collected separately."
        selected = set(work.studio_progress["pool_refs"])
        assert {item["source_id"] for item in after.pool if item["ref"] in selected} == {
            ids["Estimates"],
        }
        assert result["plan"]["outline"][0]["heading"] == "How estimates are collected"


def test_studio_replan_migrates_a_saved_plan_within_its_constraints(tmp_path: Path) -> None:
    headings = [row["heading"] for row in SLIDES_OUTLINE["sections"]]
    goals = ["Set the topic", "Compare the measurements", "Draw the conclusion"]
    plan = {**SLIDES_OUTLINE, "sections": [
        {**row, "goal": goal, "id": f"saved-{n}"}
        for n, (row, goal) in enumerate(zip(SLIDES_OUTLINE["sections"], goals, strict=True))
    ]}
    instruction = "Retitle the comparison and replace the last slide with limits under its old title"
    counts = "请做3页幻灯片，用2张图，演讲8分钟。"
    retitled = "What the measurements tell us"
    valid = False

    def planner(request):
        prompt = str(request["messages"][-1]["content"])
        if "Review this storyline before any slide is written." in prompt:
            return '{"verdict": "ready"}'
        assert "Plan the storyline of a" in prompt and "lead analyst" not in prompt
        assert counts in prompt and "Avoid jargon" in prompt
        assert "requested_count" in prompt and "requested_minutes" in prompt
        assert instruction in prompt and "Garden" not in prompt
        submitted = json.loads(next(line for line in prompt.splitlines()
                                    if line.startswith('[{"id": "saved-0"')))
        assert [(row["id"], row["heading"], row["goal"]) for row in submitted] == [
            (f"saved-{n}", title, goal)
            for n, (title, goal) in enumerate(zip(headings, goals, strict=True))
        ]
        assert "Old planner message" not in prompt and "introduces the distinction" not in prompt
        (ref,) = re.findall(r"\[(\d+)\] \(Receptors", prompt)
        slides = [
            {"title": headings[0], "job": goals[0], "layout": "title", "id": "saved-0"},
            {"title": retitled, "job": goals[1], "layout": "points", "refs": [int(ref)], "id": "saved-1"},
            {"title": headings[2], "job": "Explain the limits", "id": None, "refs": [999]},
        ]
        return json.dumps({
            "title": "Proposed title", "slides": slides if valid else slides[:2],
            "requested_count": 3, "requested_minutes": 8,
        })

    def decisions():
        return orchestrator_replies([{"actions": [
            {"do": "plan", "change": "whole", "instruction": instruction},
            {"do": "reply", "text": "The outline is ready."},
        ]}], planner)

    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        service = client.app.state.knowledge_service
        base_id, ids = library(client, notes={
            "Cells": "CD3D marks T cells.", "Receptors": "CD19 marks B cells.",
            "Garden": "Grass seed grew.",
        })
        headers = workspace(client)
        scope = {"mode": "selection", "sourceIds": [ids["Cells"], ids["Receptors"]]}
        first = saved_output(client, base_id, plan, SLIDES, kind="slides", scope=scope,
                             approach=SLIDES_APPROACH, conversationId="replan")
        with service.sessions() as session:
            row = session.get(Artifact, first["id"])
            outline = json.loads(row.outline_json)
            outline[1].update(message="Old planner message", layout_locked=True, design_locked=True)
            row.outline_json = json.dumps(outline)
            row.manifest_hash = artifact_manifest_hash(row.__getattribute__)
            session.commit()
        client.get(conversations(base_id), headers=headers).raise_for_status()
        url = conversations(base_id, "/replan")
        client.patch(url + "/brief", headers=headers, json={
            "constraints": [counts, "Avoid jargon"],
        }).raise_for_status()
        fake.replies[:] = [script([{"actions": [
            {"do": "understand"}, {"do": "reply", "text": "I applied the updated constraints."},
        ]}])]
        assert done(turn(client, base_id, "replan", "Read with the new constraints."))[
            "outcome"
        ] == "replied"
        before, _ = kept(client, "replan")
        fake.replies[:] = [decisions()]
        failed = turn(client, base_id, "replan", instruction)
        assert any("The brief asks for 3" in note for note in failures(failed)), failures(failed)
        assert not any(event == "outline" for event, _ in failed)
        assert kept(client, "replan")[0].works == before.works

        valid = True
        fake.replies[:] = [decisions()]
        completed = done(turn(client, base_id, "replan", instruction))
        assert completed["outcome"] == "replied" and completed["artifact"] is None
        after, _ = kept(client, "replan")
        (work,) = after.works
        assert (work.key, work.title, work.version_id) == (
            first["lineageId"], first["title"], first["id"],
        )
        assert work.approach["method"] == "studio" and work.version_map == before.works[0].version_map
        assert [(item.heading, item.goal) for item in work.outline] == list(zip(
            [headings[0], retitled, headings[2]], [*goals[:2], "Explain the limits"], strict=True,
        ))
        story = work.approach["storyline"]
        assert (story["requested_count"], story["requested_minutes"]) == (3, 8)
        assert [item.id for item in work.outline[:2]] == ["saved-0", "saved-1"]
        assert work.outline[2].id != "saved-2"
        for item in work.outline[:2]:
            assert work.parts[item.id].text == before.works[0].parts[item.id].text
            assert work.parts[item.id].checked == before.works[0].parts[item.id].checked
            assert not (item.layout_locked or item.design_locked or item.design or item.message or item.link)
        assert not work.outline[2].refs and work.outline[2].id not in work.parts
        assert work.outline[1].refs and all(row["source_id"] != ids["Garden"] for row in after.pool)
        assert [v.id for v in versions_of(client)] == [first["id"]]
        detail = client.get(url, headers=headers).json()
        assert detail["scope"]["sourceIds"] == scope["sourceIds"]
        assert [part["state"] for part in detail["works"][0]["parts"]] == [
            "out_of_date", "out_of_date", "not_written",
        ]


@pytest.mark.parametrize("use_settings", [False, True], ids=["answer", "use-settings"])
def test_a_clarifying_answer_plans_the_deck_until_explicit_approval(
    tmp_path: Path, use_settings: bool,
) -> None:
    question = "Focus on the measurements or the proposed next steps?"
    fake = FakeProvider(script([
        {"actions": [{"do": "search_library", "query": "CD3D marker"}]},
        {"actions": [{"do": "ask", "question": question, "options": ["Measurements", "Next steps"]}]},
    ]))
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        cid, plan_id = "lab-meeting", "draft_lab_meeting"
        initial = output_turn(client, base_id, cid, {
            "kind": "plan", "clientRequestId": "ask_for_focus", "planId": plan_id,
            "setup": {"type": "slides", "focus": "For my lab meeting", "scope": {"mode": "library"}},
        })
        asked = done(initial)
        assert asked["outcome"] == "asked" and asked["artifact"] is None
        assert asked["question"] == {"text": question, "options": ["Measurements", "Next steps"]}
        pending = asked["plan"]["pending"]
        assert pending["messageId"] == asked["message"]["id"]
        assert versions_of(client) == []

        before = len(fake.requests)
        for kind, text in [
            ("message", "Where are my sources?"), ("answer", "Measurements"), ("start", ""),
        ]:
            [(name, error)] = turn(client, base_id, cid, text, kind=kind, targetLineageId=plan_id)
            assert name == "error" and error["code"] == "question_changed"
        assert len(fake.requests) == before
        detail = client.get(conversations(base_id, f"/{cid}"), headers=workspace(client))
        still_waiting = detail.raise_for_status().json()["works"][0]["plan"]
        assert still_waiting["planStatus"] == "needs_answer"
        assert still_waiting["pending"] == pending
        assert still_waiting["planRevision"] == asked["plan"]["planRevision"]

        updates = [] if use_settings else [
            {"field": "emphasize", "text": "Measurements", "quote": "Measurements"},
        ]
        answer = {"type": "use_settings"} if use_settings else {"type": "choice", "index": 0}
        fake.replies[:] = [script([{
            "brief": updates, "actions": [{"do": "plan", "change": "whole"}],
        }])]
        before = len(fake.requests)
        feedback = output_turn(client, base_id, cid, {
            "kind": "answer", "clientRequestId": "choose_focus", "planId": plan_id,
            "planRevision": asked["plan"]["planRevision"], "questionMessageId": pending["messageId"],
            "answer": answer,
        })
        result = done(feedback)
        assert result["outcome"] == "planned" and result["artifact"] is None
        assert result["plan"]["pending"] is None
        emphasis = result["plan"]["preferences"]["emphasize"]
        assert [(line["text"], line["mark"]) for line in emphasis] == (
            [] if use_settings else [("Measurements", "you")]
        )
        assert versions_of(client) == []
        assert all("Write the full deck below" not in studio_task(r) for r in fake.requests[before:])

        approved = built(approve_output(client, base_id, cid, plan_id, "approve_lab_deck", result))
        saved = approved["artifact"]
        assert approved["outcome"] == "saved" and saved["versionNumber"] == 1
        assert saved["provenance"]["creationPlan"]["revision"] == result["plan"]["planRevision"]
        assert len(split_document(saved["content"], "slides")[1]) == 3


def test_planning_feedback_cannot_change_the_catalog_type(tmp_path: Path) -> None:
    inner = staged_output_replies(
        {"title": "Markers", "sections": [{"heading": "Evidence"}]}, [],
    )
    fake = FakeProvider(script(
        [{"actions": [{"do": "plan", "change": "whole"}]}],
        inner,
    ))
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        cid, plan_id = "marker-plan", "draft_marker_plan"
        initial = done(output_turn(client, base_id, cid, {
            "kind": "plan", "clientRequestId": "plan_markers", "planId": plan_id,
            "setup": {
                "type": "report", "focus": "Compare the markers", "scope": {"mode": "library"},
            },
        }))
        assert initial["plan"]["options"]["type"] == "report"
        fake.replies[:] = [script([{
            "brief": [{"field": "output_type", "text": "faq", "quote": "the figures"}],
            "actions": [{"do": "plan", "change": "whole"}],
        }], inner)]
        start = len(fake.requests)
        revised = done(output_turn(client, base_id, cid, {
            "kind": "plan", "clientRequestId": "expand_figures", "planId": plan_id,
            "planRevision": initial["plan"]["planRevision"], "text": "Expand the figures.",
        }))
        assert revised["outcome"] == "planned"
        assert revised["plan"]["options"]["type"] == "report"
        [view] = seen_by_the_orchestrator(fake, start)
        assert "The plan's catalog type is fixed. Start a separate plan to change it." in view
        assert versions_of(client) == []


@pytest.mark.parametrize("stop", [False, True], ids=["same-turn", "stop-and-resume"])
def test_understand_and_plan_share_the_checkpointed_preparation(
    tmp_path: Path, monkeypatch, stop: bool,
) -> None:
    fake = FakeProvider(script([{"actions": [
        {"do": "understand"},
        {"do": "plan", "change": "whole"},
    ]}]))
    cid, plan_id = "prepare-markers", "draft_prepare_markers"
    understood, proceed = threading.Event(), threading.Event()
    original = AnswerRun.publish

    def pause_after_understand(run, name, data, **kwargs):
        original(run, name, data, **kwargs)
        if (
            run.session_id == f"output-conv:{cid}" and name == "action"
            and data["state"] == "done" and data["label"] == "Wrote the approach"
        ):
            understood.set()
            assert proceed.wait(10)

    monkeypatch.setattr(AnswerRun, "publish", pause_after_understand)
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        headers = workspace(client)
        thread, result = in_background(lambda: output_turn(client, base_id, cid, {
            "kind": "plan", "clientRequestId": "understand_then_plan", "planId": plan_id,
            "setup": {
                "type": "slides", "focus": "Summarize the marker evidence",
                "scope": {"mode": "library"},
            },
        }, headers))
        path = conversations(base_id, f"/{cid}")
        try:
            assert understood.wait(10)
            [work] = kept(client, cid)[0].works
            checkpoint = work.studio_progress
            assert checkpoint is not None
            assert checkpoint["memo"]["answer"] == SLIDES_OUTLINE["title"]
            assert "storyline" not in checkpoint and "plan_draft" not in checkpoint
            if stop:
                client.post(path + "/stop", headers=headers).raise_for_status()
        finally:
            proceed.set()
            thread.join(10)
        assert not thread.is_alive() and result
        [events] = result
        if stop:
            assert events[-1][0] == "stopped"
            assert kept(client, cid)[0].works[0].studio_progress == checkpoint
            detail = client.get(path, headers=headers).raise_for_status().json()
            saved = detail["works"][0]["plan"]
            assert saved["attempt"]["state"] == "stopped"
            fake.replies[:] = [script([{"actions": [{"do": "plan", "change": "whole"}]}])]
            events = output_turn(client, base_id, cid, {
                "kind": "plan", "clientRequestId": "resume_prepare", "planId": plan_id,
                "planRevision": saved["planRevision"],
            }, headers)
        assert done(events)["plan"]["planStatus"] == "ready"
        tasks = [studio_task(request) for request in fake.requests]
        assert sum("lead analyst" in task for task in tasks) == 1
        assert sum("Plan the storyline of a" in task for task in tasks) == 1
        assert versions_of(client) == []


# Changes to a deck that exists ---------------------------------------------------------------------

SHORT_TWO = (
    "## CD3D and CD19 set T and B cells apart\n\n| | T | B |\n| --- | --- | --- |\n"
    "| Marker | CD3D [1] | CD19 [2] |"
)
SHORT_THREE = "## Use both in every panel\n\n- CD3D for T cells [1]"


def shortening(index: int, prompt: str) -> str:
    return {1: SHORT_TWO, 2: SHORT_THREE}[index]


def by_passage(content: str, citations: list[dict], kind: str = "slides") -> list[str]:
    """The parts of a version with each source number replaced by what the source quotes, which
    is what a part is when saving has renumbered the sources."""

    quote = {c["ref"]: c["quote"] for c in citations}
    return [
        re.sub(r"\[(\d+)\]", lambda m: f"[{quote.get(int(m.group(1)), m.group(1))}]", part)
        for part in split_document(content, kind)[1]
    ]


def head_of(client, base_id: str, artifact_id: str) -> dict:
    return client.get(
        f"/api/knowledge-bases/{base_id}/artifacts/{artifact_id}", headers=workspace(client)
    ).json()


def test_a_slide_that_is_too_long_is_rewritten_alone_and_saved(tmp_path: Path) -> None:
    """§2.9 example 4: one write with an instruction, then save. The other slides are the same,
    byte for byte in the workspace and by passage in the version, and it costs few calls."""

    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        first = a_deck(client, fake, base_id)
        before_parts = works_text(client, "talk")
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "write", "parts": [2], "instruction": "shorter"}]},
                    {"actions": [{"do": "save", "text": "Shortened slide 2."}]},
                ],
                deck_replies(rewrite=shortening),
            )
        ]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "Slide 2 is too long")
        end = done(events)
        used = calls(fake, start)
        assert end["outcome"] == "saved" and end["artifact"]["versionNumber"] == 2
        assert end["artifact"]["origin"] == "revise"
        assert end["artifact"]["supersedesArtifactId"] == first
        assert used <= 8, used
        assert [(c["position"], c["was"], c["what"]) for c in end["changes"]] == [
            (2, 2, "rewritten")
        ]
        assert end["changes"][0]["note"] == "shorter"
        assert names(events, "action", "done") == ["Rewrote slide 2", "Saved a version"]
        # Only the writer of slide 2 was asked, and the model's decisions were two.
        writing = part_writes(fake, start)
        assert len(writing) == 1 and "Rewrite slide 2 as instructed" in writing[0]
        assert len(seen_by_the_orchestrator(fake, start)) == 2
        after_parts = works_text(client, "talk")
        assert after_parts[0] == before_parts[0] and after_parts[2] == before_parts[2]
        assert after_parts[1] != before_parts[1] and "| Marker |" in after_parts[1]
        old, new = head_of(client, base_id, first), end["artifact"]
        old_parts, new_parts = (
            by_passage(old["content"], old["citations"]),
            by_passage(new["content"], new["citations"]),
        )
        assert new_parts[0] == old_parts[0] and new_parts[2] == old_parts[2]
        assert new_parts[1] != old_parts[1]
        # The step lines are kept with the answer, and the change log with the workspace.
        stored, _ = kept(client, "talk")
        assert stored.log[-1] == "v2: Shortened slide 2. · changed 2"
        assert [s["label"] for s in end["message"]["payload"]["steps"]] == names(
            events, "action", "done"
        )


@pytest.mark.parametrize("result", ["rewritten", "unchanged", "foreign_figure"])
def test_imported_parts_use_only_the_selected_evidence_for_writes(tmp_path: Path, result: str):
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base, _ = library(client)
        first = a_deck(client, fake, base)
        before = kept(client, "talk")[0].works[0]
        original = head_of(client, base, first)
        selected, excluded = original["citations"]
        pool_ref, excluded_ref = before.version_map
        assert not before.approach.get("method")
        client.patch(conversations(base, "/talk"), headers=workspace(client), json={
            "targetLineageId": original["lineageId"],
            "scope": {"mode": "selection", "sourceIds": [selected["sourceId"]]},
        }).raise_for_status()

        def rewrite(index: int, prompt: str) -> str:
            assert index == 1
            material = prompt.split("The material:\n\n", 1)[1].split("\n\nThe whole ", 1)[0]
            assert selected["sourceTitle"] in material and excluded["sourceTitle"] not in material
            if result == "unchanged":
                return "UNCHANGED"
            if result == "foreign_figure":
                return "## Evidence\n\n![Another figure](gunther-asset:outside)"
            return f"## Evidence\n\nThe selected marker is recorded [{pool_ref}][{excluded_ref}]."

        terminal = {"do": "save" if result == "rewritten" else "reply", "text": "Finished."}
        fake.replies[:] = [script([{"actions": [
            {"do": "write", "parts": [2], "instruction": "Use the selected evidence"},
            terminal,
        ]}], deck_replies(rewrite=rewrite))]
        events = turn(client, base, "talk", "Rewrite slide 2 with the selected source.")
        after = kept(client, "talk")[0].works[0]
        if result == "rewritten":
            assert done(events)["outcome"] == "saved"
            assert after.outline[1].refs == [pool_ref]
            assert f"[{excluded_ref}]" not in after.parts[before.outline[1].id].text
            for item in (before.outline[0], before.outline[2]):
                assert after.parts[item.id] == before.parts[item.id]
        else:
            assert done(events)["outcome"] == "replied"
            assert after.parts == before.parts and after.version_id == first
            if result == "foreign_figure":
                assert any("outside the chosen material" in note for note in failures(events))
            else:
                assert failures(events) == []


def test_a_failed_review_leaves_the_imported_parts_and_checks_in_place(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base, _ = library(client)
        first = a_deck(client, fake, base)
        original = kept(client, "talk")[0].works[0]

        def review(request):
            assert "senior partner reading a finished" in request["messages"][0]["content"]
            raise ModelError("Reviewer unavailable")

        fake.replies[:] = [script([{"actions": [
            {"do": "review", "parts": [2]},
            {"do": "reply", "text": "The reviewer was unavailable."},
        ]}], review)]
        events = turn(client, base, "talk", "Review slide 2.")
        assert done(events)["outcome"] == "replied"
        assert failures(events) == ["Reviewer unavailable"]
        after = kept(client, "talk")[0].works[0]
        assert after.parts == original.parts and after.version_id == first
        assert after.skipped[-1]["label"] == "Review unavailable"


def test_the_one_before_it_is_found_from_the_changes_so_far(tmp_path: Path) -> None:
    """§2.9 example 5: the change log says the last version changed slide 3, so "the one before
    it" is slide 2."""

    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "write", "parts": [3], "instruction": "shorter"}]},
                    {"actions": [{"do": "save", "text": "Shortened slide 3."}]},
                ],
                deck_replies(rewrite=shortening),
            )
        ]
        assert done(turn(client, base_id, "talk", "Shorten slide 3"))["outcome"] == "saved"

        def second(request: dict) -> dict:
            view = str(request["messages"][-1]["content"])
            assert "- v2: Shortened slide 3. · changed 3" in view
            assert "You: Shorten slide 3\nGunther: Shortened slide 3." in view
            return {"actions": [{"do": "write", "parts": [2], "instruction": "shorter"}]}

        fake.replies[:] = [
            script(
                [second, {"actions": [{"do": "save", "text": "Shortened slide 2 instead."}]}],
                deck_replies(rewrite=shortening),
            )
        ]
        end = done(turn(client, base_id, "talk", "No, the one before it"))
        assert end["artifact"]["versionNumber"] == 3
        assert [(c["position"], c["what"]) for c in end["changes"]] == [(2, "rewritten")]


def test_a_changed_goal_makes_only_what_depends_on_it_out_of_date(tmp_path: Path) -> None:
    """§2.9 example 3: the goal changes, the approach is out of date, and only the slides whose
    plans changed are written again."""

    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        first = a_deck(client, fake, base_id)
        before_parts = works_text(client, "talk")
        outline = kept(client, "talk")[0].works[0].outline

        def costing(index: int, prompt: str) -> str:
            return SLIDES[index].replace("Marker |", "Cost |").replace("T cells", "T-cell cost")

        writer = deck_replies(written=costing)

        def inner(request):
            task = studio_task(request)
            if "lead analyst" in task:
                return '{"answer":"Compare coating and labour costs."}'
            if "Plan the storyline of a" in task:
                return json.dumps({"title": "Markers", "slides": [
                    {"id": item.id, "title": item.heading, "layout": layout,
                     "job": item.goal if i == 0 else "Explain the cost"}
                    for i, (item, layout) in enumerate(zip(
                        outline, ("title", "compare", "points"), strict=True,
                    ))
                ]})
            return writer(request)
        fake.replies[:] = [
            script(
                [
                    {
                        "brief": [
                            {"field": "goal", "text": "Cost", "quote": "cost instead"},
                        ],
                        "actions": [
                            {"do": "search_library", "query": "CD3D markers"},
                            {"do": "understand", "focus": "cost"},
                            {"do": "plan", "change": "whole"},
                        ],
                    },
                    {"actions": [{"do": "write", "parts": [2, 3]}]},
                    {"actions": [{"do": "save", "text": "Refocused on cost."}]},
                ],
                inner,
            )
        ]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "Focus on cost instead")
        end = done(events)
        assert end["outcome"] == "saved", (
            end["reply"] + "\n" + "\n".join(str(d) for n, d in events if n == "action")
        )
        assert [c["position"] for c in end["changes"]] == [2, 3]
        views = seen_by_the_orchestrator(fake, start)
        assert "- goal: Cost (you said)" in views[1] and "Approach: up to date." in views[1]
        # After the plan, slides 2 and 3 are out of date and the title slide is not.
        assert "2 [compare] CD3D and CD19 set T and B cells apart · out of date" in views[1]
        assert "1 [title] Markers · ok" in views[1]
        assert len(part_writes(fake, start)) == 2
        assert not any("Write slide 1." in text for text in part_writes(fake, start))
        assert works_text(client, "talk")[0] == before_parts[0]
        assert head_of(client, base_id, first)["versionNumber"] == 1


def test_a_question_about_the_deck_is_answered_and_saves_nothing(tmp_path: Path) -> None:
    """§2.9 example 6: the answer names the source by the number the user sees, a number that
    is not one of the sources is dropped, and no version is made."""

    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [{"actions": [{"do": "answer", "about": "which source says CD3D marks T cells"}]}],
                answer="Markers says CD3D marks T cells [1][9].",
            )
        ]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "Which source says CD3D marks T cells?")
        end = done(events)
        assert end["outcome"] == "answered" and end["artifact"] is None
        assert end["reply"] == "Markers says CD3D marks T cells [1]."
        assert end["message"]["kind"] == "answer" and end["changes"] == []
        assert len(versions_of(client)) == 1
        assert calls(fake, start) <= 3
        [asked] = [r for r in fake.requests[start:] if is_answering(r)]
        prompt = str(asked["messages"][-1]["content"])
        assert "[1] (library) Markers: CD3D is a marker of T cells." in prompt
        assert "The question: Which source says CD3D marks T cells?" in prompt
        assert [name for name, _ in events].count("reply") >= 1
        assert names(events, "action", "done") == ["Answered"]
        stored, _ = kept(client, "talk")
        assert stored.log == [log for log in stored.log if not log.startswith("v2")]


# The guards: what code lets through ---------------------------------------------------------------


def failures(events: list[tuple[str, dict]]) -> list[str]:
    return [data["note"] for name, data in events if name == "action" and data["state"] == "failed"]


def states(events: list[tuple[str, dict]]) -> list[str]:
    return [
        data["state"] for name, data in events if name == "action" and data["state"] != "running"
    ]


def test_a_third_question_in_a_row_is_refused(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    ask = {"do": "ask", "question": "Which one?", "options": ["A", "B"]}
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        counts = []
        for round_ in range(3):
            fake.replies[:] = [
                script(
                    [
                        {"actions": [ask]},
                        {"actions": [{"do": "reply", "text": "Going on with my best reading."}]},
                    ]
                )
            ]
            start = len(fake.requests)
            events = turn(client, base_id, "talk", f"Change the costs slide {round_}")
            counts.append((done(events)["outcome"], failures(events)))
            stored, _ = kept(client, "talk")
            if round_ < 2:
                assert stored.asked_in_a_row == round_ + 1 and stored.pending is not None
        assert counts[0] == ("asked", []) and counts[1] == ("asked", [])
        outcome, refused = counts[2]
        assert outcome == "replied" and "2 questions in a row is enough" in refused[0]
        # The refusal is in the next view as "Not done", and the counter starts again.
        assert (
            "Not done:\n- Asking you a question: 2 questions in a row"
            in (seen_by_the_orchestrator(fake, start)[1])
        )
        stored, _ = kept(client, "talk")
        assert stored.asked_in_a_row == 0 and stored.pending is None


def test_just_start_turns_off_asking_for_that_message(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "ask", "question": "Which focus?", "options": ["A"]}]},
                    {"actions": [{"do": "reply", "text": "Starting with my best reading."}]},
                ]
            )
        ]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "", kind="start")
        end = done(events)
        assert end["outcome"] == "replied"
        assert "use current settings" in failures(events)[0]
        views = seen_by_the_orchestrator(fake, start)
        assert "Latest message (use current settings):\nJust start\nBudget left:" in views[0]
        assert "Not done:\n- Asking you a question: The user chose" in views[1]
        stored, _ = kept(client, "talk")
        assert stored.pending is None


def test_saving_is_refused_while_a_part_is_out_of_date(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [
                    {
                        "brief": [
                            {
                                "field": "audience",
                                "text": "first-year students",
                                "quote": "first-year students",
                            }
                        ],
                        "actions": [{"do": "save", "text": "Made it for students."}],
                    },
                    {"actions": [{"do": "reply", "text": "It needs rewriting first."}]},
                ]
            )
        ]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "Make it for first-year students")
        end = done(events)
        assert end["outcome"] == "replied" and end["artifact"] is None
        [refused] = failures(events)
        assert refused.startswith("It can't be saved yet:") and "is out of date" in refused
        view = seen_by_the_orchestrator(fake, start)[1]
        assert "- audience: first-year students (you said)" in view
        assert "out of date: the audience changed" in view
        assert len(versions_of(client)) == 1
        stored, brief = kept(client, "talk")
        assert brief.audience == Line(text="first-year students", mark="you")


def test_nothing_is_saved_when_nothing_changed(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "save", "text": "Saved."}]},
                    {"actions": [{"do": "reply", "text": "Nothing needed to change."}]},
                ]
            )
        ]
        events = turn(client, base_id, "talk", "Is it fine?")
        assert done(events)["outcome"] == "replied"
        assert failures(events) == ["Nothing has changed since the saved version; reply instead."]
        assert len(versions_of(client)) == 1


def test_a_repeated_action_is_skipped(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    search = {"do": "search_library", "query": "CD3D marker"}
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [
                    {"actions": [search, search]},
                    {"actions": [search, {"do": "reply", "text": "Looked."}]},
                ]
            )
        ]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "Look for CD3D")
        assert states(events) == ["done", "skipped", "skipped", "done"]
        assert done(events)["outcome"] == "replied"
        # One search was run, so one grading call was made.
        graded = [r for r in fake.requests[start:] if "relevance step" in str(r["messages"][0])]
        assert len(graded) == 1


def test_a_position_that_does_not_exist_becomes_a_note_and_a_new_decision(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "write", "parts": [9], "instruction": "shorter"}]},
                    {"actions": [{"do": "reply", "text": "There is no slide 9."}]},
                ]
            )
        ]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "Shorten slide 9")
        assert failures(events) == ["There is no slide 9; there are 3."]
        assert done(events)["outcome"] == "replied"
        views = seen_by_the_orchestrator(fake, start)
        assert (
            len(views) == 2
            and "Not done:\n- Writing slide 9: There is no slide 9; there are 3." in views[1]
        )
        assert "Not done:" not in views[0]
        assert len(versions_of(client)) == 1


def test_a_decision_with_no_action_is_asked_again_once_and_then_fails(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script([{"actions": []}, {"actions": [{"do": "reply", "text": "Done."}]}])
        ]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "Hello")
        assert done(events)["outcome"] == "replied"
        views = seen_by_the_orchestrator(fake, start)
        assert len(views) == 2 and views[1].count("Choose at least one action") == 1
        # Twice in a row fails the turn, saying so, and keeps the message.
        fake.replies[:] = [script([{"actions": []}])]
        events = turn(client, base_id, "talk", "Hello again")
        assert events[-1][0] == "error" and events[-1][1]["status"] == 502
        assert "chose no action" in events[-1][1]["detail"]
        with client.app.state.knowledge_service.sessions() as session:
            last = session.scalars(
                select(ArtifactMessage).order_by(ArtifactMessage.created_at.desc()).limit(2)
            ).all()
        assert {m.kind for m in last} == {"message", "failed"}
        user = next(message for message in last if message.role == "user")
        reply = next(message for message in last if message.role == "assistant")
        assert user.client_request_id and json.loads(reply.payload_json)["to"] == user.id
        assert reply.client_request_id is None


def test_stop_keeps_what_was_found_and_saves_no_version(tmp_path: Path) -> None:
    gate = threading.Event()

    def waiting(request: dict) -> dict:
        assert gate.wait(10)
        return {"actions": [{"do": "reply", "text": "Never said."}]}

    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script([{"actions": [{"do": "search_library", "query": "CD3D markers"}]}, waiting])
        ]
        headers = workspace(client)
        runs = client.app.state.answer_runs
        key = "output-conv:talk"
        first, box = in_background(lambda: turn(client, base_id, "talk", "Look for CD3D"))
        wait_for(
            lambda: (
                runs.get(key) is not None
                and any(n == "action" and d["state"] == "done" for n, d in runs.get(key).events)
            )
        )
        stopped = client.post(conversations(base_id, "/talk/stop"), headers=headers)
        assert stopped.status_code == 204
        gate.set()
        first.join(10)
        assert box[0][-1][0] == "stopped"
        assert len(versions_of(client)) == 1
        stored, _ = kept(client, "talk")
        assert len(stored.pool) >= 1  # what was found stays
        detail = client.get(conversations(base_id, "/talk"), headers=headers).json()
        assert [m["kind"] for m in detail["messages"]][-2:] == ["message", "stopped"]
        assert detail["messages"][-2]["clientRequestId"]
        assert detail["messages"][-1]["payload"]["to"] == detail["messages"][-2]["id"]


def test_follow_gets_the_new_done_payload(tmp_path: Path) -> None:
    gate = threading.Event()

    def waiting(request: dict) -> dict:
        assert gate.wait(10)
        return {"actions": [{"do": "reply", "text": "All good."}]}

    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [script([waiting])]
        headers = workspace(client)
        runs = client.app.state.answer_runs
        key = "output-conv:talk"
        first, first_box = in_background(lambda: turn(client, base_id, "talk", "How is it?"))
        wait_for(lambda: runs.get(key) is not None and runs.get(key).events)

        busy = client.post(
            conversations(base_id, "/talk/messages/stream"),
            headers=headers,
            json={"clientRequestId": "turn_request_busy1", "text": "Again"},
        )
        assert busy.status_code == 409

        def follow() -> list:
            with client.stream(
                "GET", conversations(base_id, "/talk/stream"), headers=headers
            ) as response:
                return read_events(response)

        again, again_box = in_background(follow)
        wait_for(lambda: len(runs.get(key)._watchers) == 2)
        gate.set()
        first.join(10)
        again.join(10)
    [followed] = again_box
    assert followed[0][0] == "resumed" and followed[-1][0] == "done"
    end = followed[-1][1]
    assert end["outcome"] == "replied" and end["reply"] == "All good."
    assert end == first_box[0][-1][1] and "message" in end


def test_the_same_request_id_returns_the_first_result_and_runs_nothing(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [script([{"actions": [{"do": "reply", "text": "All good."}]}])]
        request = {"clientRequestId": "turn_request_same1", "text": "How is it?"}
        url = conversations(base_id, "/talk/messages/stream")

        def send(**fields: Any) -> list:
            with client.stream(
                "POST", url, headers=workspace(client), json={**request, **fields}
            ) as response:
                return read_events(response)

        first = done(send())
        start = len(fake.requests)
        again = done(send())
        assert again == first and len(fake.requests) == start
        with client.app.state.knowledge_service.sessions() as session:
            asked = session.scalars(
                select(ArtifactMessage).where(ArtifactMessage.role == "user")
            ).all()
        assert len(asked) == 1
        different = send(text="Something else")
        assert different[-1][0] == "error" and different[-1][1]["status"] == 409


def test_a_saved_turn_repeated_returns_the_version(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "write", "parts": [2], "instruction": "shorter"}]},
                    {"actions": [{"do": "save", "text": "Shortened slide 2."}]},
                ],
                deck_replies(rewrite=shortening),
            )
        ]
        request = {"clientRequestId": "turn_request_save1", "text": "Shorten 2"}
        url = conversations(base_id, "/talk/messages/stream")
        with client.stream("POST", url, headers=workspace(client), json=request) as response:
            first = done(read_events(response))
        with client.stream("POST", url, headers=workspace(client), json=request) as response:
            again = done(read_events(response))
        assert first["artifact"]["id"] == again["artifact"]["id"]
        assert again["outcome"] == "saved" and again["changes"] == first["changes"]
        assert len(versions_of(client)) == 2


# The view ---------------------------------------------------------------------------------------------


def a_view(**more: Any) -> View:
    from test_artifact_steps import passage
    from test_artifact_workspace import made

    brief, work = made("slides")
    pool = Pool(160)
    for title, quote in (("Brandt 2022", "Peak heat fell."), ("Harlow 2024", "Labour is 60%.")):
        pool.adopt(passage(title, quote))
    # The version's first source is the pool's second: the user sees pool source 2 as [1].
    work.version_map = [2, 1]
    note = "Note: " + " ".join(["word"] * 40)
    work.parts["p2"].text = f"<!-- layout: big_number -->\n## Heat fell\n\n**3 °C** [1]\n\n{note}"
    work.parts["p3"].inputs = "stale"
    workspace_ = Workspace(
        works=[work],
        active=work.key,
        log=[
            "v1 (deck): First version. · added 1–3",
            "v2 (deck): Heat on a big number. · changed 2",
        ],
    )
    fields: dict[str, Any] = {
        "library": "Cells",
        "web": False,
        "workspace": workspace_,
        "brief": brief,
        "pool": pool,
        "versions": {work.key: 2},
        "history": [("Shorten 2", "Shortened slide 2.")],
        "notes": ["Wrote slide 3"],
        "not_done": ["Writing slide 9: There is no slide 9; there are 3."],
        "left": (9, 150, 6),
        "kind": "message",
        "text": "No, the one before it",
        "focus": {"section": 2, "quote": "Heat", "selected": True},
        "revising": True,
    }
    return View(**{**fields, **more})


def test_the_view_has_its_headings_in_order_and_the_numbers_the_user_sees() -> None:
    words = " ".join(["word"] * 40)
    cut = f"Note: {words}"[:149].rstrip() + "…"
    expected = f"""\
Library: Cells. Web: off.
Mode: revise the active verified version.
slides in Studio: understand → plan → write → review. Layouts: title, section, summary, stat, stats, chart, table, compare, process, timeline, quote, figure, figure_detail, statement, points, actions. Uses: talk, read
Brief (you said = the user's words; edited = the user typed it; guessed = yours):
- goal: Explain the Velmora trial (you said)
- audience: lab members (you said)
- constraint: at most 3 bullets (you said)
Pool:
  [1] Harlow 2024 (library)
  [2] Brandt 2022 (library)
The active deck "The trial": use talk (guessed) · length 10 minutes (guessed)
Parts:
  1 [title] The trial · ok
      ## The trial
      It is so [2].
  2 [big_number] Heat fell · not re-checked · sources 2 · cards C1
      ## Heat fell
      **3 °C** [2]
      {cut}
  3 [bar_chart] Labour costs most · out of date: what it was made from changed · sources 1 · cards C2
      ## Labour costs most
      It is so [1].
Conversation:
You: Shorten 2
Gunther: Shortened slide 2.
Artifacts: [1] deck "The trial" version 2 (active)
Approach: up to date.
  Question: What did the trial find? / Answer: A 3 degree drop (2 sources found since it was written)
Changes so far:
- v1 (deck): First version. · added 1–3
- v2 (deck): Heat on a big number. · changed 2
This turn so far:
- Wrote slide 3
Not done:
- Writing slide 9: There is no slide 9; there are 3.
Pointed at (selected): part 2, in full; selected text: “Heat”
      ## Heat fell

      **3 °C** [2]

      Note: {words}
Latest message (message):
No, the one before it
Budget left: 9 decisions · 150 model calls · 6 searches"""
    # The sources a part cites are the version's numbers: pool 1 is [2], pool 2 is [1].
    assert build_view(a_view()) == expected
    assert build_view_fitted(a_view(), window=100_000, system=ORCHESTRATOR) == (expected, 0)


def _window_for(room: int, system: str = ORCHESTRATOR, reserve: int = 2_000) -> int:
    """Leave exactly this many tokens for the view after the shared safety margin."""
    available = ((room + tokens(system)) * 8 + 6) // 7
    # A quarter of a small window for the reply is a third of its remaining input.
    output = min(reserve, max(512, available // 3))
    window = available + output
    assert budget_for_limits(ContextLimits(window=window), system, output=output) == room
    return window


def test_view_cuts_the_growing_tail_before_the_prefix_and_recent_readings_last() -> None:
    from test_artifact_steps import passage

    view = a_view(
        material=Notes(
            sources=(("Study", "D" * 500), ("Appendix", "A" * 500)),
            knowledge=(("Result", "R" * 500),), discussions=(("Discussion", "S" * 500),),
        ),
        asked=Pending(question="Which trial?", options=["A", "B"], message_id="prev"),
        history=[(f"Question {i} " + "Q" * 700, f"Reply {i} " + "R" * 700) for i in range(4)],
        notes=[f"Action {i} " + "N" * 400 for i in range(9)],
        opening_pool_top=2,
    )
    view.workspace.log = [f"Change {i} " + "L" * 120 for i in range(12)]
    work = view.workspace.works[0]
    work.outline[0].notes = "Keep the title."
    cover = work.parts["p1"]
    cover.inputs = digest_part_inputs(view.brief, work, work.outline[0])
    cover.text = "## The trial\n\nPreview " + "P" * 400 + " [1]"
    cover.checked = section_hash(cover.text)
    work.parts["p2"].text = "## Results\n\n" + "B" * 900 + "\n\nHeat fell [1].\n\n" + "E" * 900
    for i in range(10):
        source = passage(f"Trial {i}", f"Source text {i}")
        view.pool.adopt(replace(source, context=f"Stored {i} " + "X" * 600))
    # Read in reverse display order, so the highest number is the oldest reading.
    for item in reversed(view.pool.items[-5:]):
        view.reads[item.key] = f"Reading {item.ref} " + "Y" * 600

    full = build_view(view)
    assert build_view_fitted(view, window=_window_for(tokens(full)), system=ORCHESTRATOR) == (full, 0)
    assert full.count("Passages from the pool:") == 1
    assert full.index("Reading 8 ") < full.index("Reading 12 ") < full.index("Stored 0 ")
    levels, expected, stages = {}, {}, {}
    text = full
    # Ask for one token less than the last rendering at each step. Each version here
    # saves enough to cover the notice itself, so exactly one level should advance.
    for section, count in (
        ("turn notes", 3), ("change log", 2), ("restored", 2), ("material", 3),
        ("part previews", 1), ("history", 5), ("pointed text", 1), ("readings", 2),
    ):
        for level in range(1, count + 1):
            room = tokens(text) - 1
            text, overflow = build_view_fitted(
                view, window=_window_for(room), system=ORCHESTRATOR, levels=levels,
            )
            assert overflow == 0 and tokens(text) <= room
            expected[section] = level
            assert {k: n for k, n in levels.items() if n} == expected
            assert text.splitlines()[-1].startswith(
                "Budget left: 9 decisions · 150 model calls · 6 searches · view cut to fit this model: "
            )
            stages[section, level] = text
    assert "Action 2 " not in stages["turn notes", 1] and "Action 3 " in stages["turn notes", 1]
    assert "Action 5 " not in stages["turn notes", 2] and "Action 6 " in stages["turn notes", 2]
    assert "N" * 120 not in stages["turn notes", 3]
    assert "Change 7 " not in stages["change log", 1] and "Change 8 " in stages["change log", 1]
    assert "Changes so far:" not in stages["change log", 2]
    assert "Stored 3 " in stages["restored", 1] and "Stored 4 " not in stages["restored", 1]
    tail_cut = stages["restored", 2]
    assert tail_cut.startswith(full.split("Conversation:")[0])
    assert "Stored 0 " not in tail_cut and "Passages from the pool:\n  [8] Reading 8 " in tail_cut
    assert "D" * 99 + "…" in stages["material", 1]
    assert "- Document: Study\n" in stages["material", 2]
    assert "Material available: 2 documents, 1 saved answer, 1 discussion" in stages["material", 3]
    assert "Preview " not in text and "1 [title] The trial · ok · sources 2" in text
    assert "Writer notes: Keep the title." in text and "## Labour costs most" in text
    for level in range(1, 6):
        history = stages["history", level]
        assert "Q" * 200 not in history
        assert [i for i in range(4) if f"Question {i} " in history] == list(range(level - 1, 4))
    assert "(earlier exchanges omitted to fit this model)" in text
    assert "B" * 900 in stages["history", 5].split("Pointed at")[1]
    assert "B" * 900 not in text.split("Pointed at")[1]
    assert "Reading 12 " not in stages["readings", 1] and "Y" * 500 in stages["readings", 1]
    assert "Y" * 250 not in text and all(f"[{n}] Reading {n} " in text for n in range(8, 12))
    assert "4 exchanges omitted" in text and "5 earlier passages omitted" in text
    for required in (
        "- goal: Explain the Velmora trial (you said)", "[1] Harlow 2024 (library)",
        'You asked: "Which trial?" Options: A | B (pending)', "Added to the pool this turn:",
        "Artifacts: [1] deck", "Approach: up to date.", "Not done:\n- " + view.not_done[0],
        "Pointed at (selected): part 2, in full; selected text: “Heat”\n      Heat fell [2].",
        "Latest message (message):\n" + view.text,
    ):
        assert required in text
    assert build_view(view, levels=levels) == text


def test_view_omits_the_passage_heading_with_the_last_restored_passage() -> None:
    from test_artifact_steps import passage

    view = a_view(focus={"section": 2}, text="")
    view.pool.adopt(replace(passage("Restored", "Source"), context="Earlier reading"))
    view.workspace.works[0].parts["p2"].text = "## Results\n\n" + "X" * 2000
    full = build_view(view)
    assert "Passages from the pool:\n  [3] Earlier reading" in full
    assert "Latest message (message):\n\nBudget left:" in full
    reduced, overflow = build_view_fitted(view, window=1)
    assert "Passages from the pool:" not in reduced and "[3] Restored (library)" in reduced
    assert reduced.split("Pointed at")[1].count("X") == 1500 - len("## Results\n\n")
    assert overflow == tokens(reduced)


def test_the_view_bounds_restored_excerpts_and_keeps_the_current_read() -> None:
    from test_artifact_steps import passage

    from gunther.evidence import CONTEXT_CHARS

    view = a_view()
    for index in range(20):
        card = passage(f"Source {index}", f"Card {index}")
        view.pool.adopt(replace(card, context=f"Stored passage {index}. " + "x" * 1000))
    current = view.pool.items[-1]
    view.reads[current.key] = "Just read this passage. " + "y" * 1000
    text = build_view(view)
    excerpts = text.split("Passages from the pool:\n", 1)[1].split("\nArtifacts:", 1)[0]
    assert excerpts.startswith(f"  [{current.ref}] Just read this passage.")
    assert "Stored passage 0." in excerpts and "Stored passage 19." not in excerpts
    passages = [row.split("] ", 1)[1] for row in excerpts.splitlines()]
    assert all(len(p) <= 600 for p in passages)
    assert sum(map(len, passages)) <= CONTEXT_CHARS


def test_a_reports_view_numbers_its_paragraphs_and_a_question_is_shown_with_its_answer() -> None:
    from test_artifact_workspace import made

    brief, work = made("report")
    work.parts["p2"].text = "## Heat fell\n\nFirst paragraph [1].\n\nSecond one [2]. " + "x" * 300
    pending = Pending(question="Which focus?", options=["Trial", "Debate"], message_id="acm_1")
    workspace_ = Workspace(works=[work], active=work.key, pending=pending)
    text = build_view(
        View(
            "Cells",
            True,
            workspace_,
            brief,
            Pool(160),
            {},
            [],
            [],
            [],
            (12, 200, 8),
            "answer",
            "Trial",
            None,
            asked=pending,
            revising=True,
        )  # fmt: skip
    )
    assert "Web: on." in text.splitlines()[0]
    assert text.splitlines()[2].startswith("report in Studio:") and "Types: report (Report)," in text
    assert 'Artifacts: [1] report "The trial" not saved yet (active)' in text
    assert (
        "  2 Heat fell · not re-checked · sources 1, 2 · cards C1\n      ¶1 First paragraph [1].\n      ¶2 Second one"
        in text
    )
    assert "…" in text.split("¶2 ")[1].splitlines()[0]
    assert 'You asked: "Which focus?" Options: Trial | Debate (this message answers it)' in text
    assert "Latest message (answer to your question):\nTrial" in text
    # With no active artifact, both output kinds are available.
    empty = build_view(
        View("Cells", False, Workspace(), ConversationBrief(), Pool(160), {}, [], [], [], (12, 200, 8), "message", "Hi")
    )  # fmt: skip
    assert "Artifacts: none yet." in empty and "- (nothing yet)" in empty
    assert empty.count(" in Studio: understand") == 2 and "Pointed at" not in empty


def test_numbers_are_the_versions_and_sources_it_does_not_cite_follow() -> None:
    numbering = Numbering([7, 3], [1, 3, 7, 9, 12])
    assert numbering.order == [7, 3, 1, 9, 12]
    assert (numbering.view(7), numbering.view(3), numbering.view(12)) == (1, 2, 5)
    assert numbering.pool(1) == 7 and numbering.pool(5) == 12 and numbering.pool(6) is None
    assert numbering.text("A [3][7], B [3, 9] and [p:12] but [99] [?].") == (
        "A [2][1], B [2][4] and [p:5] but [99] [?]."
    )
    assert ranges([14, 15, 16, 17, 18, 19]) == "14–19"
    assert ranges([5, 3, 4, 9, 1]) == "1, 3–5, 9" and ranges([2, 3]) == "2, 3" and ranges([]) == ""


# What is checked before an action runs ---------------------------------------------------------------


def a_gate(**more: Any) -> Gate:
    from test_artifact_workspace import made

    brief, work = made("slides")
    work.version_id = "art_saved"
    fields: dict[str, Any] = {
        "workspace": Workspace(works=[work], active=work.key),
        "brief": brief,
        "view_ids": [item.id for item in work.outline],
        "kind": "message",
        "web_ok": False,
        "web_reason": "web search is not set up",
        "numbers": 4,
        "limits": AgentLimits(),
        "authority": ParentWrite("ws", "kb", "conv", work.key, work.version_id),
    }
    return Gate(**{**fields, **more})


CHECKS = [
    ({"do": "ask", "question": "Which?", "options": ["A", "B"]}, None),
    ({"do": "ask"}, "A question needs words."),
    ({"do": "answer"}, "Say what to answer"),
    ({"do": "answer", "about": "the 62%"}, None),
    ({"do": "search_library"}, "A search needs a query."),
    ({"do": "search_web", "query": "cost"}, "The web is not available: web search is not set up"),
    ({"do": "read_source", "source": 9}, "There is no source 9"),
    ({"do": "read_source", "source": 3}, None),
    ({"do": "read_source", "query": "3"}, None),
    ({"do": "read_source", "query": "[3]"}, None),
    ({"do": "read_source", "query": "Read the 3rd source from 2024"}, "Choose a source"),
    ({"do": "read_source"}, "Choose a source"),
    ({"do": "reply"}, "A reply needs words."),
    ({"do": "select", "artifact": "new:poster"}, "Choose an artifact by its number"),
    ({"do": "select", "artifact": "1"}, None),
    ({"do": "select", "artifact": "new:report"}, "Start a separate plan"),
    ({"do": "understand"}, None),
    ({"do": "plan"}, "plan needs a change"),
    ({"do": "plan", "change": "whole"}, None),
    ({"do": "plan", "change": "insert", "after": 4, "heading": "X", "layout": "text"}, "no place after 4"),
    ({"do": "plan", "change": "insert", "after": 1, "layout": "text"}, "needs a heading"),
    ({"do": "plan", "change": "insert", "after": 1, "heading": "X"}, None),
    ({"do": "plan", "change": "insert", "after": 1, "heading": "X", "layout": "title"}, "one title slide"),
    ({"do": "plan", "change": "insert", "after": 1, "heading": "X", "layout": "points"}, None),
    ({"do": "plan", "change": "delete", "item": 1}, "The title slide stays first."),
    ({"do": "plan", "change": "delete", "item": 4}, "There is no slide 4; there are 3."),
    ({"do": "plan", "change": "delete", "item": 2}, None),
    ({"do": "plan", "change": "move", "item": 2}, "no place after None"),
    ({"do": "plan", "change": "move", "item": 2, "after": 3}, None),
    ({"do": "plan", "change": "move", "item": 1, "after": 3}, "The title slide stays first."),
    ({"do": "plan", "change": "item", "item": 2}, "Say what to change"),
    ({"do": "plan", "change": "item", "item": 2, "layout": "pie"}, "is not one of the deck's layouts"),
    ({"do": "plan", "change": "item", "item": 2, "layout": "process"}, None),
    ({"do": "plan", "change": "item", "item": 2, "accent": "blue"}, "Only a deck's title slide"),
    ({"do": "plan", "change": "item", "item": 1, "accent": "pink"}, "is not an accent"),
    ({"do": "plan", "change": "item", "item": 1, "accent": "blue"}, None),
    ({"do": "plan", "change": "title"}, "Say the new title"),
    ({"do": "plan", "change": "title", "heading": "Cool roofs"}, None),
    ({"do": "write"}, "Name the slides"),
    ({"do": "write", "parts": [0]}, "There is no slide 0; there are 3."),
    ({"do": "write", "parts": [2, 3], "instruction": "shorter"}, None),
    ({"do": "check", "parts": [1, 2]}, None),
    ({"do": "edit", "item": 2, "passage": "It is so", "instruction": ""}, "Say what to change"),
    ({"do": "edit", "item": 2, "passage": "Nothing like it", "instruction": "x"}, "Couldn't find that passage in part 2."),
    ({"do": "edit", "item": 2, "passage": "It is so", "instruction": "Say more"}, None),
    ({"do": "review"}, None),
    ({"do": "review", "parts": [7]}, "There is no slide 7"),
    ({"do": "save"}, "Say in one sentence what changed"),
    ({"do": "save", "text": "Done."}, None),
]  # fmt: skip


@pytest.mark.parametrize(("action", "problem"), CHECKS)
def test_each_action_is_checked_against_the_workspace(action: dict, problem: str | None) -> None:
    found = validate(Act(**action), a_gate())
    if problem is None:
        assert found is None, found
    else:
        assert found is not None and problem in found


def test_actions_that_need_an_artifact_are_refused_without_one() -> None:
    empty = a_gate(workspace=Workspace(), authority=None)
    assert "There is no artifact yet" in (validate(Act(do="understand"), empty) or "")
    for action in (Act(do="write", parts=[1]), Act(do="save", text="x")):
        assert "verified current version" in (validate(action, empty) or "")
    assert validate(Act(do="search_library", query="x"), empty) is None
    assert validate(Act(do="select", artifact="new:slides"), empty) is None
    assert validate(Act(do="select", artifact="1"), empty) is not None


@pytest.mark.parametrize("source", ["3", True, 3.5])
def test_a_structured_source_reference_is_an_integer(source) -> None:
    with pytest.raises(ValidationError, match="valid integer"):
        Act.model_validate({"do": "read_source", "source": source})


def planning_agent(gate: Gate, fake: FakeProvider, **overrides: Any) -> ArtifactAgent:
    def forbidden(*_args, **_kwargs):
        pytest.fail("The turn reached an unauthorized writer")

    models = gateway(fake)
    context = TurnContext(
        workspace=gate.workspace, brief=gate.brief,
        gateway=models, budget=RunBudget(8, 8, 200, 200, phase="test"),
        model=models.models[0], effort=None, make_studio_agents=forbidden,
        studio_reading=forbidden, notes=Notes(),
        library_tool=library_tool(), web_tool=None, web_reason="", reader=None,
        library="Cells", kind=gate.kind, text="Go ahead", focus=None, history=[],
        reply_id="message_1", limits=gate.limits, authority=gate.authority,
    )
    return ArtifactAgent(replace(context, **overrides))


def _refusal(limit: int) -> Exception:
    return api_error(openai.BadRequestError, 400, f"The maximum context length is {limit} tokens.")


def test_input_only_cap_leaves_the_full_input_budget_for_decision_and_answer(monkeypatch) -> None:
    fake = FakeProvider('{"actions":[{"do":"answer","about":"The title"}]}', "The trial.")
    agent = planning_agent(a_gate(), fake, text="What is the title?")
    limits = ContextLimits(input=4096)
    monkeypatch.setattr(agent.ctx.gateway, "context_limits", lambda _model: limits)
    # This note fits the input cap but would be cut if a quarter were reserved for output.
    agent.notes.append("Background " + "A" * 2000)
    original = agent._view()
    assert agent._view(limits=limits) == original
    assert agent.run().reply == "The trial."
    decision, answer = fake.requests
    assert decision["messages"][-1]["content"] == original
    assert is_answering(answer) and "## The trial" in answer["messages"][-1]["content"]


@pytest.mark.parametrize("refusal", [
    "maximum input tokens is 4096",
    "Input length (9000) exceeds maximum input tokens (8192)",
], ids=["lower-input-cap", "higher-density"])
def test_answer_retries_when_the_input_budget_shrinks_without_a_window(refusal: str) -> None:
    gate = a_gate()
    gate.work.parts["p2"].text = "## Heat fell\n\nLong preview " + "P" * 17000
    fake = FakeProvider(
        api_error(openai.BadRequestError, 400, "maximum input tokens is 8192"),
        api_error(openai.BadRequestError, 400, refusal),
        "The trial.",
    )
    agent = planning_agent(gate, fake, text="What is the title?")
    c = agent.ctx
    with pytest.raises(ContextLengthError):
        c.gateway.complete(c.model, system="", messages="文" * 9000)
    assert c.gateway.context_limits(c.model) == ContextLimits(input=8192)
    result = agent._do_answer(Mapped(Act(do="answer", about="The title"), []))
    assert result.result.reply == "The trial."
    first, second = [r["messages"][-1]["content"] for r in fake.requests if is_answering(r)]
    assert "Long preview" in first and "Long preview" not in second
    assert "The question: What is the title?" in second and "[big_number] Heat fell" in second
    learned = c.gateway.context_limits(c.model)
    assert learned.window is None and (learned.input == 4096 or learned.density > 1)


def test_decision_learns_the_window_once_and_keeps_the_cut_prefix_for_the_turn() -> None:
    fake = FakeProvider()
    gate = a_gate()
    budget = RunBudget(8, 8, 200, 200, phase="turn")
    agent = planning_agent(
        gate, fake, budget=budget, gateway=BudgetedGateway(gateway(fake), budget),
        notes=Notes(sources=tuple((f"Document {n}", "A" * 400) for n in range(60))),
    )
    original = agent._view()
    limit = _window_for(tokens(original) // 2)
    reply = '{"actions":[{"do":"reply","text":"Ready."}]}'
    fake.replies[:] = [_refusal(limit), reply]
    recorded = trace.Trace()
    with trace.tracing(recorded):
        assert agent._decide().actions[0].text == "Ready."
    assert agent.ctx.gateway.context_limits(agent.ctx.model).window == limit
    assert agent.decisions == 1 and budget.model_calls == 2
    assert not agent.not_done and agent.view_levels["material"] > 0
    [retry] = [step for step in recorded.steps if step["kind"] == "compaction"]
    assert retry["before"] > retry["after"]
    before = agent.view_levels.copy()
    agent.notes.append("A new result.")
    assert agent._decide().actions[0].text == "Ready."
    assert agent.decisions == 2 and budget.model_calls == len(fake.requests) == 3
    assert all(agent.view_levels[key] >= level for key, level in before.items())
    first, second, third = seen_by_the_orchestrator(fake)
    assert first == original and "A" * 400 in first and "A" * 400 not in second
    assert "Choose at least one action" not in second and "A new result." in third
    prefix = second.split("Conversation:")[0]
    assert third.startswith(prefix) and agent._view(window=100_000).startswith(prefix)
    assert all(request["messages"][0] == fake.requests[0]["messages"][0] for request in fake.requests)
    assert planning_agent(gate, fake, notes=agent.ctx.notes)._view() == original


def test_decision_never_sends_a_required_message_larger_than_the_window(monkeypatch) -> None:
    fake = FakeProvider()
    agent = planning_agent(a_gate(), fake, text="文" * 6000)
    limit = _window_for(1000)
    monkeypatch.setattr(agent.ctx.gateway, "context_limits", lambda _model: ContextLimits(window=limit))
    with pytest.raises(ContextLengthError) as raised:
        agent._decide()
    assert not fake.requests and agent.decisions == 0
    assert raised.value.limit == limit and raised.value.requested_input >= 6000
    assert str(limit) in str(raised.value) and str(raised.value.requested_input) in str(raised.value)


def test_decision_does_not_retry_just_because_the_call_count_lost_a_digit() -> None:
    fake = FakeProvider(_refusal(100_000))
    budget = RunBudget(8, 8, 200, 200, model_calls=190, phase="turn")
    agent = planning_agent(a_gate(), fake, budget=budget, gateway=BudgetedGateway(gateway(fake), budget))
    # Put the view just over a four-character token boundary before 10 calls becomes 9.
    agent.ctx.text += "x" * ((1 - len(agent._view())) % 4)
    original = agent._view()
    with pytest.raises(ContextLengthError):
        agent._decide()
    assert tokens(agent._view()) < tokens(original)
    assert len(fake.requests) == 1


@pytest.mark.parametrize("case", ["same", "still too long", "second refusal", "repair"])
def test_decision_propagates_a_refusal_without_repeating_unusable_context(case: str) -> None:
    fake = FakeProvider()
    agent = planning_agent(a_gate(), fake)
    agent.notes = ["N" * 8000]
    limit = _window_for(tokens(agent._view()) // 2)
    if case == "second refusal":
        fake.replies[:] = [_refusal(limit), _refusal(limit - 1)]
    elif case == "repair":
        fake.replies[:] = ["invalid JSON", _refusal(limit)]
    else:
        fake.replies[:] = [_refusal(100_000 if case == "same" else 100)]
    with pytest.raises(ContextLengthError) as raised:
        agent._decide()
    assert raised.value.repair == (case == "repair")
    assert len(fake.requests) == (2 if case in ("repair", "second refusal") else 1)
    assert not agent.not_done and agent.decisions == 0


@pytest.mark.parametrize("window", [None, 100_000])
def test_answer_preserves_the_original_prompt_when_it_fits(window, monkeypatch) -> None:
    from test_artifact_steps import passage

    fake = FakeProvider("Confirmed [2].")
    gate = a_gate()
    gate.work.version_map = [2, 1]
    agent = planning_agent(
        gate, fake, text="Which source?", focus={"section": 2},
        seeds=[passage("Heat", "Cooler."), passage("Cost", "Higher.")],
    )
    monkeypatch.setattr(agent.ctx.gateway, "context_limits", lambda _model: ContextLimits(window=window))
    result = agent._do_answer(Mapped(Act(do="answer", about="Temperature"), []))
    assert result.result.reply == "Confirmed [2]."
    [request] = fake.requests
    assert request["messages"][-1]["content"] == """\
The question: Which source?
What to answer: Temperature

The deck:
  1 [title] The trial · ok
      ## The trial
      It is so [2].
  2 [big_number] Heat fell · ok
      ## Heat fell
      It is so [2].
  3 [bar_chart] Labour costs most · ok
      ## Labour costs most
      It is so [1].

What the Checker found:
- (nothing)

The sources:
[2] (library) Heat: Cooler.
[1] (library) Cost: Higher."""


def test_answer_can_shorten_parts_named_by_the_model_without_a_user_selection(monkeypatch) -> None:
    gate = a_gate()
    gate.work.parts["p2"].text = "## Heat fell\n\nLong preview " + "P" * 5000
    fake = FakeProvider("Done.")
    agent = planning_agent(gate, fake, text="Summarize the headings.")
    limit = _window_for(400, ANSWERER.format(what="their work", kind="deck"), 4096)
    monkeypatch.setattr(agent.ctx.gateway, "context_limits", lambda _model: ContextLimits(window=limit))
    agent._do_answer(Mapped(Act(do="answer", about="Headings"), gate.view_ids))
    [request] = fake.requests
    prompt = request["messages"][-1]["content"]
    assert "[big_number] Heat fell" in prompt and "Long preview" not in prompt
    assert tokens(prompt) <= 400


def test_answer_retries_with_the_selected_part_findings_and_source_numbers_intact() -> None:
    from test_artifact_steps import passage

    gate = a_gate()
    work = gate.work
    work.version_map = [2, 1]
    work.parts["p1"].text = "## The trial\n\nOther preview " + "P" * 5000 + " [2]"
    for item_id in ("p1", "p2", "p3"):
        work.parts[item_id].verdicts = verdicts_of(*(
            finding({"claim": f"Finding {item_id} {i}", "verdict": "unsupported", "note": "Check."})
            for i in range(1 if item_id == "p2" else 12)
        ))
    limit = _window_for(500, ANSWERER.format(what="their work", kind="deck"), 4096)
    fake = FakeProvider(_refusal(limit), "Cited [2][1].")
    events = []
    agent = planning_agent(
        gate, fake, text="What changed?", focus={"section": 2}, emit=events.append,
        seeds=[passage("Heat", "A" * 800), passage("Cost", "B" * 800)],
    )
    recorded = trace.Trace()
    with trace.tracing(recorded):
        answer = agent._do_answer(Mapped(Act(do="answer", about="Compare findings"), gate.view_ids))
    first, second = [r["messages"][-1]["content"] for r in fake.requests]
    assert "Other preview" in first and "Finding p1 11" in first and "B" * 699 in first
    assert "Other preview" not in second and "Finding p1" not in second and "(library) Cost" not in second
    assert tokens(second) <= 500 and "24 findings omitted" in second and "1 source omitted" in second
    assert any(step.get("omittedSources") == [1] for step in recorded.steps)
    for required in (
        "The question: What changed?\nWhat to answer: Compare findings",
        "## Heat fell\n      It is so [2].", "Finding p2 0", "[2] (library) Heat: " + "A" * 199,
    ):
        assert required in first and required in second
    assert answer.result.reply == "Cited [2]."
    assert "".join(event["text"] for event in events if event["type"] == "reply") == "Cited [2][1]."


def test_answer_refusal_after_a_streamed_piece_ends_the_turn_without_replaying() -> None:
    from test_artifact_steps import passage

    class Interrupted(FakeProvider):
        def create(self, **request):
            yield from super().create(**request)
            if is_answering(request):
                raise _refusal(5_000)

    fake = Interrupted('{"actions":[{"do":"answer","about":"Sources"}]}', "Partial")
    events = []
    agent = planning_agent(
        a_gate(), fake, emit=events.append,
        seeds=[passage("First", "A" * 800), passage("Second", "B" * 800)],
    )
    with pytest.raises(ContextLengthError) as raised:
        agent.run()
    assert raised.value.emitted and len(fake.requests) == 2
    assert [event["text"] for event in events if event["type"] == "reply"] == ["Partial"]


@pytest.mark.parametrize("kind", ["message", "answer", "start"])
def test_unbound_agent_turn_cannot_replace_or_resolve_a_plan_question(kind: str) -> None:
    gate = a_gate(kind=kind, authority=None)
    assert (work := gate.work) is not None
    work.version_id = None
    work.plan = PlanRecord(id="draft_question")
    pending = Pending(question="Which scope?", options=["Full", "Short"], message_id="acm_1")
    gate.workspace.pending_by_target = {work.plan.id: pending}
    gate.workspace.asked_in_a_row = 1
    fake = FakeProvider(script([{"actions": [
        {"do": "ask", "question": "A different question?", "options": ["A", "B"]},
        {"do": "reply", "text": "The sources are in the Library."},
    ]}]))
    agent = planning_agent(gate, fake)

    result = agent.run()

    assert result.outcome == "replied"
    assert result.steps[0]["state"] == "failed" and "pending planning question" in (
        result.steps[0]["note"]
    )
    assert gate.workspace.pending_by_target == {work.plan.id: pending}
    assert gate.workspace.asked_in_a_row == 1


def test_a_legacy_reply_can_clear_an_unattached_question() -> None:
    pending = Pending(question="Which scope?", options=["Full", "Short"], message_id="acm_1")
    legacy = Workspace(pending_by_target={CONVERSATION_PENDING: pending}, asked_in_a_row=1)
    gate = a_gate(workspace=legacy, authority=None)
    fake = FakeProvider(script([{"actions": [{"do": "reply", "text": "Thanks."}]}]))

    assert planning_agent(gate, fake).run().outcome == "replied"
    assert legacy.pending_by_target == {} and legacy.asked_in_a_row == 0


@pytest.mark.parametrize("kind", ["message", "start", "continue"])
def test_a_planning_turn_cannot_dispatch_writes_or_budget_save_old_parts(kind: str) -> None:
    gate = a_gate(kind=kind, authority=None, limits=AgentLimits(decisions=1))
    draft = gate.work
    assert draft is not None
    sibling = draft.model_copy(update={"key": "arl_sibling"}, deep=True)
    draft.key, draft.version_id = "draft_current", None
    gate.workspace.works.insert(0, sibling)
    gate.workspace.active = draft.key
    actions = [
        Act(do="select", artifact="1"),
        Act(do="make"),
        Act(do="write", parts=[2]),
        Act(do="edit", item=2, passage="It is so", instruction="Change it"),
        Act(do="redesign", parts=[2], instruction="Use a chart"),
        Act(do="check", parts=[2]),
        Act(do="review"),
        Act(do="save", text="Publish it"),
    ]
    before = draft.model_copy(deep=True)
    fake = FakeProvider(script([{"actions": [a.model_dump() for a in actions]}]))
    agent = planning_agent(gate, fake)
    for action in actions:
        assert validate(action, gate)
        with pytest.raises(ValueError):
            agent._run(Mapped(action, []))

    result = agent.run()

    assert result.outcome == "paused" and result.save is None and result.draft is None
    assert all(step["state"] == "failed" for step in result.steps)
    assert len(result.steps) == len(actions)
    assert gate.workspace.active == draft.key and draft == before
    assert len(fake.requests) == 1


def test_a_parent_permit_cannot_be_used_on_another_target_or_for_an_accent_in_planning():
    gate = a_gate()
    assert isinstance(gate.authority, ParentWrite) and gate.work is not None
    gate.work.version_id = "new_head"
    assert validate(Act(do="make"), gate)
    assert validate(Act(do="select", artifact="1"), gate)
    assert validate(Act(do="save", text="staged"), gate)
    gate.authority = None
    gate.work.version_id = None
    assert validate(Act(do="plan", change="item", item=1, accent="blue"), gate)


def test_plan_passes_user_feedback_and_marked_preferences_to_the_proposer():
    gate = a_gate(authority=None, kind="plan")
    assert (work := gate.work) is not None
    work.version_id = None
    gate.brief.emphasize = [PreferenceLineOut(id="keep", text="Main estimate", mark="edited")]
    decisions = [{"brief": [
        {"field": "emphasize", "text": "Main estimate", "quote": "Main estimate"},
        {"field": "emphasize", "text": "Uncertainty", "quote": "uncertainty"},
        {"field": "avoid", "text": "Abbreviations", "quote": "Do not use abbreviations"},
    ], "actions": [{"do": "plan", "change": "whole"}, {"do": "save", "text": "Save it"}]}]
    fake = FakeProvider(script(decisions))
    draft = PlanDraftOut(
        outline=[PlanPartOut(id="p1", heading="Opening", layout="title")],
        proposal={"title": "Cells", "angle": "Finding", "summary": "Review the proposal.",
                  "coverage": [], "count": {"mode": "exact", "value": 1}},
    )

    def propose(target, _pool, feedback):
        assert target is work and feedback == "Main estimate and its uncertainty."
        assert [(line.text, line.mark) for line in gate.brief.emphasize] == [
            ("Main estimate", "edited"), ("Uncertainty", "you"),
        ]
        assert [(line.text, line.mark) for line in gate.brief.avoid] == [
            ("Abbreviations", "guessed"),
        ]
        work.studio_progress = {"material_key": "reviewed"}
        return draft

    result = planning_agent(gate, fake, propose_plan=propose).plan(
        work, feedback="Main estimate and its uncertainty.",
    )
    assert result.outcome == "planned" and result.draft == draft and result.save is None
    assert result.steps[-1]["state"] == "skipped"
    assert work.studio_progress == {"material_key": "reviewed"}
    view, = seen_by_the_orchestrator(fake)
    assert "- emphasize: Main estimate (edited)" in view and "Mode: plan for approval." in view


def test_generate_requires_explicit_authority_and_a_writer():
    gate = a_gate(authority=None)
    work = gate.work
    assert work is not None
    work.version_id = None
    draft = PlanDraftOut(
        outline=[PlanPartOut(id="p1", heading="Opening", layout="title")],
        proposal={"title": "Cells", "angle": "Finding", "summary": "Plan",
                  "coverage": [], "count": {"mode": "exact", "value": 1}},
    )
    permit = FirstWrite("ws", "kb", "conv", work.key, "rev", "request", "boot", "attempt")
    fake = FakeProvider()
    with pytest.raises(ValueError, match="authority"):
        planning_agent(gate, fake).generate(work, plan=draft, authority=None)
    with pytest.raises(ValueError, match="unavailable"):
        planning_agent(gate, fake).generate(work, plan=draft, authority=permit)

    def write(target, _pool, submitted, authority):
        assert target is not work and submitted is draft and authority is permit
        return BuiltOutput("Opening", "# Opening", [{"heading": "Opening", "id": "p1"}],
                           [], [], gateway(fake).models[0], None)

    result = planning_agent(gate, fake, write_plan=write).generate(work, plan=draft, authority=permit)
    assert result.save is not None and result.outcome == "saved"
    assert result.save.work is not work and len(result.save.work.outline) == 1


def test_rebuild_preserves_submitted_row_ids_layout_and_notes():
    work = Work(key="arl_deck", version_id="art_head", spec=WorkSpec(kind="slides"))
    gate = a_gate(
        authority=ParentWrite("ws", "kb", "conv", work.key, work.version_id),
        workspace=Workspace(works=[work], active=work.key),
    )
    fake = FakeProvider()
    rows = [
        Planned("Opening", layout="title", id="slide_a", notes="State the question"),
        Planned("Finding", "Show the result", layout="points", id="slide_b", notes="Name limits"),
    ]

    def write(_work, _pool, plan, authority):
        assert authority == gate.authority
        assert [(row.id, row.heading, row.goal, row.layout, row.notes) for row in plan.outline] == [
            (row.id, row.heading, row.goal, row.layout, row.notes) for row in rows
        ]
        return BuiltOutput(
            plan.proposal.title, "# Opening\n\n---\n\n## Finding",
            [row.model_dump() for row in plan.outline], [], [], gateway(fake).models[0], None,
        )

    result = planning_agent(gate, fake, write_plan=write).rebuild(work, rows)
    assert result.save is not None
    assert [row.notes for row in result.save.work.outline] == ["State the question", "Name limits"]
    assert work.outline == []
    with pytest.raises(ValueError, match="verified current version"):
        planning_agent(gate, fake, authority=None, write_plan=write).rebuild(work, rows)


def test_checks_that_depend_on_the_state_of_the_work() -> None:
    gate = a_gate(web_ok=True)
    assert validate(Act(do="search_web", query="cost"), gate) is None
    # Planning from an approach that is out of date wastes a call; understand comes first.
    gate.brief.audience = Line(text="first-year students", mark="you")
    assert "The approach is out of date" in (validate(Act(do="plan", change="whole"), gate) or "")
    assert "can't be saved yet" in (validate(Act(do="save", text="x"), gate) or "")
    # A third question is refused, and "just start" refuses any.
    gate.workspace.asked_in_a_row = 2
    assert "2 questions in a row" in (validate(Act(do="ask", question="Q"), gate) or "")
    gate.workspace.asked_in_a_row = 0
    assert validate(Act(do="ask", question="Q"), a_gate(kind="start")) is not None
    # A part that is not written cannot be edited, checked or reviewed.
    work = gate.work
    assert work is not None
    del work.parts["p3"]
    assert "Slide 3 is not written yet" in (validate(Act(do="check", parts=[3]), gate) or "")
    assert "Slide 3 is not written yet" in (
        validate(Act(do="edit", item=3, passage="x", instruction="y"), gate) or ""
    )
    assert "Slide 3 is not written yet; write it first" in (validate(Act(do="review"), gate) or "")
    # A report has no layouts.
    from test_artifact_workspace import made

    brief, report = made("report")
    report.version_id = "art_saved"
    for item in report.outline:
        item.layout = ""
    report_gate = a_gate(
        workspace=Workspace(works=[report], active=report.key),
        brief=brief,
        view_ids=[i.id for i in report.outline],
    )
    wanted = Act(do="plan", change="item", item=2, layout="text")
    assert "no layout" in (validate(wanted, report_gate) or "")
    assert validate(Act(do="plan", change="delete", item=1), report_gate) is None


# What each action does to the workspace ----------------------------------------------------------------

NEW_TITLE = "# Telling T and B cells apart\n\nTwo markers tell the cells apart"


def retitling(index: int, prompt: str) -> str:
    return NEW_TITLE if index == 0 else SLIDES[index]


def test_a_slide_is_added_and_the_other_slides_are_not_touched(tmp_path: Path) -> None:
    inserted = (
        "## The 2024 trial\n\n- CD3D was counted in 412 cells [1]\n\nNote: See the trial [1]."
    )

    def written(index: int, prompt: str) -> str:
        return inserted if "Write slide 2. Its title: The 2024 trial." in prompt else SLIDES[index]

    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        first = a_deck(client, fake, base_id)
        before = works_text(client, "talk")
        fake.replies[:] = [
            script(
                [
                    {
                        "actions": [
                            {
                                "do": "plan",
                                "change": "insert",
                                "after": 1,
                                "heading": "The 2024 trial",
                                "goal": "The newest result",
                            },
                            # After the insert, slide 2 is the new one.
                            {"do": "write", "parts": [2]},
                        ]
                    },
                    {"actions": [{"do": "save", "text": "Added a slide on the 2024 trial."}]},
                ],
                deck_replies(written=written),
            )
        ]
        events = turn(client, base_id, "talk", "Add a slide on the 2024 trial after the title")
        end = done(events)
        assert failures(events) == []
        assert end["outcome"] == "saved", end["reply"]
        assert [(c["position"], c["was"], c["what"]) for c in end["changes"]] == [
            (2, None, "added")
        ]
        assert end["changes"][0]["heading"] == "The 2024 trial"
        after = works_text(client, "talk")
        assert [after[0], after[2], after[3]] == [before[0], before[1], before[2]]
        assert end["artifact"]["supersedesArtifactId"] == first
        assert len(split_document(end["artifact"]["content"], "slides")[1]) == 4
        assert "added 2" in kept(client, "talk")[0].log[-1]


def test_a_title_and_an_accent_are_set_by_code_and_a_slide_can_be_moved_and_removed(
    tmp_path: Path,
) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        before = works_text(client, "talk")
        fake.replies[:] = [
            script(
                [
                    {
                        "actions": [
                            {"do": "plan", "change": "item", "item": 1, "accent": "blue"},
                            {
                                "do": "plan",
                                "change": "title",
                                "heading": "Telling T and B cells apart",
                            },
                        ]
                    },
                    {"actions": [{"do": "write", "parts": [1]}]},
                    {"actions": [{"do": "plan", "change": "move", "item": 3, "after": 1}]},
                    {
                        "actions": [
                            {"do": "save", "text": "Renamed the deck and moved the closing slide."}
                        ]
                    },
                ],
                deck_replies(written=retitling),
            )
        ]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "Make it blue, call it Telling T and B cells apart")
        end = done(events)
        assert end["outcome"] == "saved", end["reply"]
        # The accent is code only: no model was asked for it. The title slide had to be
        # written again for its new heading, and it kept the accent.
        slides = split_document(end["artifact"]["content"], "slides")[1]
        assert slides[0].startswith("<!-- layout: title; accent: blue; design: v1 -->\n# Telling T and B cells")
        assert end["artifact"]["title"] == "Telling T and B cells apart"
        stored, _ = kept(client, "talk")
        assert stored.works[0].title == "Telling T and B cells apart"
        # Part 3 moved up behind the title (the closing slide keeps its place only in the plan's
        # rules; the person asked for it to move).
        assert {(c["what"], c["was"]) for c in end["changes"]} >= {("rewritten", 1), ("moved", 3)}
        assert works_text(client, "talk")[1] == before[2]
        writer_prompts = part_writes(fake, start)
        assert len(writer_prompts) == 1
        assert "Write slide 1. Its title: Telling T and B cells apart." in writer_prompts[0]


def test_a_slide_is_removed_by_code_alone(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "plan", "change": "delete", "item": 2}]},
                    {"actions": [{"do": "save", "text": "Removed the table slide."}]},
                ]
            )
        ]
        start = len(fake.requests)
        end = done(turn(client, base_id, "talk", "Drop slide 2"))
        assert calls(fake, start) == 2  # the two decisions, nothing else
        assert [(c["position"], c["was"], c["what"]) for c in end["changes"]] == [
            (None, 2, "deleted")
        ]
        assert len(split_document(end["artifact"]["content"], "slides")[1]) == 2
        assert kept(client, "talk")[0].log[-1].endswith("removed 2")


def test_text_the_user_typed_is_checked_again_without_being_rewritten(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        first = a_deck(client, fake, base_id)
        old = head_of(client, base_id, first)
        typed = old["content"].replace("Use both in every panel", "Use both in each panel")
        edited = client.post(
            f"/api/knowledge-bases/{base_id}/artifacts/{first}/edits",
            headers=workspace(client),
            json={"clientRequestId": "typed_by_hand_01", "content": typed},
        )
        assert edited.status_code == 201
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "check", "parts": [3]}]},
                    {"actions": [{"do": "reply", "text": "I checked slide 3 again."}]},
                ]
            )
        ]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "Check slide 3 again")
        assert done(events)["outcome"] == "replied"
        # The hand edit was brought in before the turn, and not-rechecked text is what was checked.
        view = seen_by_the_orchestrator(fake, start)[0]
        assert "Use both in each panel · not re-checked" in view
        assert names(events, "action", "done")[0] == "Checked slide 3"
        stored, brief = kept(client, "talk")
        work = stored.works[0]
        part = work.parts[work.outline[2].id]
        assert "each panel" in part.text and part.issues is not None
        assert part.checked == section_hash(part.text)
        assert len(versions_of(client)) == 2  # the hand edit; the turn saved nothing
        assert 3 <= calls(fake, start) <= 8


def test_one_passage_is_changed_and_checked(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    row = "| Marker | CD3D [1] | CD19 [2] |"
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        before = works_text(client, "talk")
        fake.replies[:] = [
            script(
                [
                    {
                        "actions": [
                            {
                                "do": "edit",
                                "item": 2,
                                "passage": "| Marker | CD3D | CD19 |",
                                "instruction": "say gene",
                            }
                        ]
                    },
                    {"actions": [{"do": "save", "text": "Named the row."}]},
                ],
                deck_replies(replacer=replacing({row: "| Gene | CD3D [1] | CD19 [2] |"})),
            )
        ]
        start = len(fake.requests)
        end = done(turn(client, base_id, "talk", "Call the row Gene"))
        assert end["outcome"] == "saved", end["reply"]
        assert [(c["position"], c["what"], c["note"]) for c in end["changes"]] == [
            (2, "edited", "say gene")
        ]
        after = works_text(client, "talk")
        assert after[1] == before[1].replace(row, "| Gene | CD3D [1] | CD19 [2] |")
        assert after[0] == before[0] and after[2] == before[2]
        assert calls(fake, start) <= 8


def test_studio_report_edit_checks_only_the_changed_paragraph(tmp_path: Path) -> None:
    first = "The initial estimate has uncertain support [1]."
    second = "Use the estimate as a planning input [1]."
    revised = "Use the estimate as guidance for planning [1]."
    text = f"## Use the estimates\n\n{first}\n\n{second}"
    issue = {"claim": first, "verdict": "unsupported", "note": "The source does not state it."}
    fake = FakeProvider(script([{"actions": [
        {"do": "edit", "item": 1, "passage": second, "instruction": "Rephrase for clarity"},
        {"do": "save", "text": "Edited the second paragraph."},
    ]}], deck_replies(replacer=replacing({second: revised}))))
    with app_for(tmp_path, fake) as client:
        service = client.app.state.knowledge_service
        base, _ = library(client, notes={"Planning": "The estimate guides planning."})
        saved = saved_output(client, base, {"title": "Plan", "sections": [
            {"heading": "Use the estimates"},
        ]}, [text], conversationId="paragraph-edit")
        with service.sessions() as session:
            row = session.scalar(select(ArtifactCheck).where(ArtifactCheck.artifact_id == saved["id"]))
            checks = json.loads(row.checks_json)
            checks["sections"][0].pop("verdicts")
            checks["sections"][0]["issues"] = [issue]
            row.checks_json = json.dumps(checks)
            session.commit()
        client.get(conversations(base), headers=workspace(client)).raise_for_status()

        result = done(turn(client, base, "paragraph-edit", "Rephrase the second paragraph."))
        assert result["outcome"] == "saved"
        assert split_document(result["artifact"]["content"], "report")[1] == [
            text.replace(second, revised)
        ]
        assert result["artifact"]["sections"][0]["issues"] == [issue]
        prompts = [request["messages"][-1]["content"] for request in fake.requests
                   if is_sentence_checking(request)]
        assert len(prompts) == 1 and revised in prompts[0] and first not in prompts[0]


@pytest.mark.parametrize("repeat", [False, True], ids=["different-paragraphs", "same-claim-other-evidence"])
def test_studio_edit_keeps_whole_section_coverage_and_retries_untouched_unchecked_claim(
    tmp_path, repeat,
):
    ref = 2 if repeat else 1
    first = "The original estimate used three readings [1]."
    second = f"Use the estimate as a planning input [{ref}]."
    revised = first.replace("[1]", "[2]") if repeat else "Use the estimate for planning [1]."
    heading = "Use the estimates"
    text = f"## {heading}\n\n{first}\n\n{second}"
    fake = FakeProvider(script([{"actions": [
        {"do": "edit", "item": 1, "passage": second, "instruction": "Rephrase for clarity"},
        {"do": "save", "text": "Edited the second paragraph."},
    ]}], deck_replies(replacer=replacing({second: revised}))))
    with app_for(tmp_path, fake) as client:
        base, _ = library(client, notes={
            "Planning": "The estimate guides planning.",
            "Measurements": "The original estimate used three readings.",
        })
        headers = workspace(client)
        saved = saved_output(client, base, {"title": "Plan", "sections": [{"heading": heading}]},
                             [text], conversationId="paragraph-edit")
        evidence = [evidence_from_citation(ConversationCitationOut.model_validate(c))
                    for c in saved["citations"]]
        by_ref = {item.ref: item for item in evidence}
        checker = checker_inventory(check_heading_refs(text, text.split("\n")), by_ref)
        support = support_inventory(text, by_ref)
        issue = {"claim": claim_text(first), "verdict": "unsupported",
                 "note": "The sources it cites do not state this."}
        for row in checker.values():
            if row["text"] != first:
                row["verdict"] = "supported"
        for row in support.values():
            if row["text"] == first:
                row.update(verdict="unsupported", issue=issue)
            else:
                row["verdict"] = "supported"
        with client.app.state.knowledge_service.sessions() as session:
            row = session.scalar(select(ArtifactCheck).where(ArtifactCheck.artifact_id == saved["id"]))
            checks = json.loads(row.checks_json)
            checks["sections"][0]["verdicts"] = checker | support
            row.checks_json = json.dumps(checks)
            session.commit()
        client.get(conversations(base), headers=headers).raise_for_status()

        result = done(turn(client, base, "paragraph-edit", "Rephrase the second paragraph."))
        assert result["outcome"] == "saved"
        version = result["artifact"]
        [section] = version["sections"]
        coverage = section["coverage"]
        assert not section["checked"] and coverage["status"] == "partial"
        assert section["issues"] == [issue]
        assert [(c["text"], c["verdict"]) for c in coverage["claims"] if not c["text"].startswith("##")] == [
            (first, "unchecked"), (revised, "supported"),
        ]
        assert (coverage["considered"], coverage["checked"], coverage["unchecked"]) == (3, 2, 1)
        assert coverage["answerHash"] == section_hash(text.replace(second, revised))
        [edit_prompt] = [r["messages"][-1]["content"] for r in fake.requests if is_sentence_checking(r)]
        assert re.findall(r"^\(\d+\) (.*)$", edit_prompt, re.M) == [revised]

        fake.replies[:] = [deck_replies()]
        start = len(fake.requests)
        retried = client.post(route(base, version["id"], "/check"), headers=headers).raise_for_status().json()
        calls = fake.requests[start:]
        [retry_prompt] = [r["messages"][-1]["content"] for r in calls if is_sentence_checking(r)]
        assert re.findall(r"^\(\d+\) (.*)$", retry_prompt, re.M) == [first]
        [support_prompt] = [r["messages"][-1]["content"] for r in calls if is_support_checking(r)]
        assert re.findall(r"^\[\d+\] (.*)$", support_prompt, re.M) == [claim_text(revised)]
        assert f"cites {ref}:" in support_prompt
        [checked] = retried["sections"]
        assert checked["checked"] and checked["coverage"]["checked"] == 3
        assert checked["issues"] == [issue]
        assert retried["content"] == version["content"]


@pytest.mark.parametrize(
    "operation, verdict, multi_series",
    [
        ("edit", "supported", False), ("edit", "unchecked", False), ("edit", "not", False),
        ("write", "supported", False), ("write", "not", False), ("write", "supported", True),
    ],
    ids=["verified-notes", "unchecked-row", "unsupported-edit", "studio-marker",
         "unsupported-write", "two-series"],
)
def test_a_legacy_chart_revision_keeps_the_renderer_format(
    tmp_path: Path, operation: str, verdict: str, multi_series: bool,
) -> None:
    table = (
        "## Rates vary by time of day\n\n| Time | Rate (%) |\n| --- | --- |\n"
        "| Morning | 62 [1] |\n| Afternoon | 41 [1] |"
    )
    revised_table = (
        "## Rates vary by time of day\n\n| Time | Rate (%) | Adjusted rate (%) |\n| --- | --- | --- |\n"
        "| Morning | 62 [1] | 54 [1] |\n| Afternoon | 41 [1] | 35 [1] |"
    ) if multi_series else table
    before, after = "Note: Read the table.", "Note: Compare both rows."
    span, replacement = before, after
    if verdict in {"not", "unchecked"}:
        span, replacement = "| Afternoon | 41 [1] |", "| Afternoon | 70 [1] |"
        revised_table = revised_table.replace(span, replacement)
    revised_notes = before if operation == "edit" and verdict != "supported" else after
    revised = f"<!-- layout: chart; chart: bar -->\n{revised_table}\n\n{revised_notes}"
    reply = deck_replies(replacer=replacing({span: replacement}), rewrite=lambda _i, _p: revised)

    def inner(request):
        answer = reply(request)
        if verdict != "supported" and is_sentence_checking(request):
            prompt = request["messages"][-1]["content"]
            row_number = int(re.search(r"^\((\d+)\) \| Afternoon", prompt, re.M)[1])
            results = [row for row in json.loads(answer)["sentences"] if row["n"] != row_number]
            if verdict == "not":
                results.append({"n": row_number, "verdict": "not"})
            return json.dumps({"sentences": results})
        return answer

    action = ({"do": "edit", "item": 2, "passage": span} if operation == "edit"
              else {"do": "write", "parts": [2]})
    fake = FakeProvider(script([{"actions": [
        {**action, "instruction": "Clarify the notes"},
        {"do": "save", "text": "Edited the speaker notes."},
    ]}], inner))
    with app_for(tmp_path, fake) as client:
        base, _ = library(client, notes={"Rates": (
            "Morning rate was 62%, adjusted rate 54%. Afternoon rate was 41%, adjusted rate 35%."
        )})
        outline = {**SLIDES_OUTLINE, "sections": [
            SLIDES_OUTLINE["sections"][0], {"heading": "Rates vary by time of day", "layout": "bar_chart"},
            SLIDES_OUTLINE["sections"][2],
        ]}
        saved = saved_output(client, base, outline, [SLIDES[0], f"{table}\n\n{before}", SLIDES[2]],
                             approach=SLIDES_APPROACH, kind="slides", conversationId="chart-edit")
        client.get(conversations(base), headers=workspace(client)).raise_for_status()

        result = done(turn(client, base, "chart-edit", "Clarify the notes of slide 2."))
        assert result["outcome"] == "saved", result
        cover, chart, close = split_document(result["artifact"]["content"], "slides")[1]
        old_cover, _, old_close = split_document(saved["content"], "slides")[1]
        assert cover == old_cover and "design: v1" in cover and close == old_close
        layout = "bar_chart" if verdict == "supported" and not multi_series else "compare"
        assert chart == f"<!-- layout: {layout} -->\n{revised_table}\n\n{revised_notes}"
        claim_rows = result["artifact"]["sections"][1]["coverage"]["claims"]
        assert {tuple(claim["tableRow"]): claim["verdict"]
                for claim in claim_rows if "tableRow" in claim} == {
            (0, 2): "supported", (0, 3): verdict,
        }
        if verdict != "supported":
            assert any("drawn as a table" in note["label"]
                       for note in result["artifact"]["provenance"]["skill"]["skipped"])


def test_the_budget_pauses_a_turn_and_continue_picks_it_up(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        service = client.app.state.knowledge_service
        service.artifact_limits = AgentLimits(decisions=2)
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "search_library", "query": "CD3D markers"}]},
                    {"actions": [{"do": "search_library", "query": "CD19 markers"}]},
                ]
            )
        ]
        events = turn(client, base_id, "talk", "Find out everything")
        end = done(events)
        assert end["outcome"] == "paused" and end["artifact"] is None
        assert "used all 2 decisions" in end["reply"] and "continue" in end["reply"]
        assert end["message"]["kind"] == "paused"
        stored, _ = kept(client, "talk")
        assert stored.pending is None
        # "Continue" goes on from the workspace, with a fresh budget.
        service.artifact_limits = AgentLimits()
        fake.replies[:] = [script([{"actions": [{"do": "reply", "text": "That is all I found."}]}])]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "", kind="continue")
        assert done(events)["outcome"] == "replied"
        assert 'Latest message ("continue"):\nContinue' in seen_by_the_orchestrator(fake, start)[0]


def test_a_finished_change_is_saved_when_the_budget_runs_out(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        client.app.state.knowledge_service.artifact_limits = AgentLimits(decisions=2)
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "write", "parts": [2], "instruction": "shorter"}]},
                    {"actions": [{"do": "search_library", "query": "CD3D markers"}]},
                ],
                deck_replies(rewrite=shortening),
            )
        ]
        end = done(turn(client, base_id, "talk", "Shorten 2 and look around"))
        assert end["outcome"] == "saved" and end["artifact"]["versionNumber"] == 2
        assert end["reply"] == "Rewrote 2."
        assert kept(client, "talk")[0].log[-1] == "v2: Rewrote 2. · changed 2"


def test_an_action_that_needs_more_calls_than_are_left_is_not_started(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        client.app.state.knowledge_service.artifact_limits = AgentLimits(calls=4)
        fake.replies[:] = [
            script([{"actions": [{"do": "write", "parts": [2, 3], "instruction": "shorter"}]}])
        ]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "Shorten them")
        end = done(events)
        assert end["outcome"] == "paused"
        assert failures(events) == ["Not enough model calls are left in this turn for that."]
        assert calls(fake, start) == 1


def test_what_the_user_typed_in_the_panel_during_a_turn_is_kept(tmp_path: Path) -> None:
    from gunther.schemas import EditArtifactBriefInput

    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        service = client.app.state.knowledge_service
        workspace_id = workspace(client)["X-Gunther-Workspace-Id"]

        def typing(request: dict) -> dict:
            service.edit_artifact_brief(
                base_id,
                workspace_id,
                "talk",
                EditArtifactBriefInput(goal="The goal I typed", spec={"length": "5 slides"}),
            )
            return {"actions": [{"do": "reply", "text": "Noted."}]}

        fake.replies[:] = [
            script(
                [
                    {
                        "brief": [
                            {"field": "goal", "text": "Cost", "quote": "cost"},
                            {"field": "constraint", "text": "no jargon", "quote": "no jargon"},
                        ],
                        "actions": [{"do": "search_library", "query": "CD3D markers"}],
                    },
                    typing,
                ]
            )
        ]
        events = turn(client, base_id, "talk", "Focus on cost, no jargon")
        assert done(events)["outcome"] == "replied"
        stored, brief = kept(client, "talk")
        assert brief.goal == Line(text="The goal I typed", mark="edited")
        assert [line.text for line in brief.constraints] == ["no jargon"]
        assert stored.works[0].spec.length == Line(text="5 slides", mark="edited")


def test_a_saved_turn_cannot_switch_to_a_new_work(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        parent = a_deck(client, fake, base_id)
        fake.replies[:] = [script([
            {"actions": [{"do": "select", "artifact": "new:report"}]},
            {"actions": [{"do": "reply", "text": "Open a report plan in Studio."}]},
        ])]
        events = turn(client, base_id, "talk", "Make a report from this deck.")
        assert done(events)["outcome"] == "replied"
        assert failures(events) == ["Start a separate plan from Studio."]
        stored, _ = kept(client, "talk")
        assert [work.version_id for work in stored.works] == [parent]
        assert [version.id for version in versions_of(client)] == [parent]


def test_the_web_is_refused_when_it_is_not_set_up_and_works_when_it_is(tmp_path: Path) -> None:
    from gunther.schemas import WebSearchOut, WebSearchSourceOut

    class Web:
        mode = "tavily"
        available = True

        def search(self, query: str, **_: Any) -> WebSearchOut:
            return WebSearchOut(
                query=query,
                answer="",
                mode="tavily",
                message=None,
                sources=[
                    WebSearchSourceOut(
                        title="Cool roofs", url="https://example.org/roofs", snippet="Roofs cool."
                    )
                ],
            )

    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "search_web", "query": "cool roofs"}]},
                    {"actions": [{"do": "reply", "text": "No web."}]},
                ]
            )
        ]
        refused = turn(client, base_id, "talk", "Search the web", web=True)
        assert failures(refused) == [
            "The web is not available: web search is not set up (Settings → Web search)."
        ]
        client.app.state.knowledge_service.web_search = Web()
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "search_web", "query": "cool roofs"}]},
                    {"actions": [{"do": "reply", "text": "Found one."}]},
                ]
            )
        ]
        off = turn(client, base_id, "talk", "Search the web", web=False)
        assert "the Web toggle is off for this message" in failures(off)[0]
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "search_web", "query": "cool roofs"}]},
                    {"actions": [{"do": "reply", "text": "Found one."}]},
                ]
            )
        ]
        events = turn(client, base_id, "talk", "Search the web", web=True)
        assert failures(events) == [] and done(events)["outcome"] == "replied"
        assert "Searched the web for “cool roofs” · 1 found" in names(events, "action", "done")[0]
        stored, _ = kept(client, "talk")
        assert any(item["url"] == "https://example.org/roofs" for item in stored.pool)


def test_more_of_a_source_is_read_and_actions_after_the_end_of_a_turn_are_dropped(
    tmp_path: Path,
) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [
                    {"actions": [{"do": "read_source", "source": 1, "query": "Page 9"}]},
                    {
                        "actions": [
                            {"do": "reply", "text": "Read it."},
                            {"do": "search_library", "query": "never run"},
                        ]
                    },
                ]
            )
        ]
        events = turn(client, base_id, "talk", "Read more of source 1")
        assert done(events)["outcome"] == "replied" and failures(events) == []
        assert names(events, "action", "done")[0].startswith("Read around source 1") or (
            names(events, "action", "done")[0].startswith("Read more around source 1")
        )
        assert states(events)[-1] == "skipped"
        assert not [r for r in fake.requests if "never run" in str(r)]


def test_a_turn_that_cannot_start_says_why(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        missing = turn(client, base_id, "no-such", "Hello")
        assert missing[-1][0] == "error" and missing[-1][1]["status"] == 404
        bad = client.post(
            conversations(base_id, "/no-such/messages/stream"),
            headers=workspace(client),
            json={"clientRequestId": "turn_request_bad1", "text": "   "},
        )
        assert bad.status_code == 422
        empty_id, _ = library(client, "Empty", notes={})
        client.post(conversations(empty_id), headers=workspace(client), json={"id": "none"})
        nothing = turn(client, empty_id, "none", "Make slides")
        assert nothing[-1][0] == "error" and nothing[-1][1]["status"] == 400
        assert "nothing to build from" in nothing[-1][1]["detail"].lower()


def test_a_reply_after_a_change_is_refused_until_it_is_saved(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    row = "| Marker | CD3D [1] | CD19 [2] |"
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [
                    {
                        "actions": [
                            {"do": "edit", "item": 2, "passage": row, "instruction": "say gene"},
                            {"do": "reply", "text": "I named the row."},
                        ]
                    },
                    {"actions": [{"do": "save", "text": "Named the row."}]},
                ],
                deck_replies(replacer=replacing({row: "| Gene | CD3D [1] | CD19 [2] |"})),
            )
        ]
        start = len(fake.requests)
        events = turn(client, base_id, "talk", "Call the row Gene")
        end = done(events)
        assert end["outcome"] == "saved" and end["reply"] == "Named the row."
        assert "save it instead" in seen_by_the_orchestrator(fake, start)[1]


def test_a_passage_may_be_a_paragraph_number_or_an_opening_cut_short() -> None:
    from gunther.artifact_view import resolve_passage

    report = "## Heat\n\nFirst paragraph [1].\n\nSecond paragraph, which is long [2].\n\nThird."
    assert resolve_passage("¶2", report, False) == "Second paragraph, which is long [2]."
    assert resolve_passage("¶9", report, False) == "¶9"
    assert (
        resolve_passage("¶2 Second paragraph, which…", report, False)
        == "Second paragraph, which is long [2]."
    )
    slide = "## Heat\n\n- One [1]\n\nNote: Say this first.\n\nThen say that."
    assert (
        resolve_passage("Note: Say this…", slide, True) == "Note: Say this first.\n\nThen say that."
    )
    assert resolve_passage("- One [1]", slide, True) == "- One [1]"


def test_a_request_about_one_part_leaves_the_whole_works_brief_alone(tmp_path: Path) -> None:
    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        base_id, _ = library(client)
        a_deck(client, fake, base_id)
        fake.replies[:] = [
            script(
                [
                    {
                        "brief": [
                            {"field": "audience", "text": "first-year students", "quote": ""}
                        ],
                        "actions": [
                            {"do": "edit", "item": 2, "passage": ROW, "instruction": "simpler"}
                        ],
                    },
                    {"actions": [{"do": "save", "text": "Made slide 2 simpler."}]},
                ],
                deck_replies(replacer=replacing({ROW: "| Gene | CD3D [1] | CD19 [2] |"})),
            )
        ]
        start = len(fake.requests)
        end = done(turn(client, base_id, "talk", "Make this one simpler for students"))
        assert end["outcome"] == "saved", end["reply"]
        _, brief = kept(client, "talk")
        assert brief.audience is None or "first-year" not in brief.audience.text
        assert "not the whole work" in seen_by_the_orchestrator(fake, start)[1]


ROW = "| Marker | CD3D [1] | CD19 [2] |"


def test_a_search_passage_without_its_block_is_found_in_the_block_it_starts_in(
    tmp_path: Path,
) -> None:
    from gunther.evidence_reader import passage_block
    from gunther.models import ContentBlock, SourceRevision
    from gunther.schemas import ConversationCitationOut

    fake = FakeProvider(deck_replies())
    with app_for(tmp_path, fake) as client:
        library(client)
        service = client.app.state.knowledge_service
        with service.sessions() as session:
            block = max(session.scalars(select(ContentBlock)), key=lambda b: len(b.content))
            source_id = session.get(SourceRevision, block.revision_id).source_id
            words = " ".join(block.content.split())
            piece = ConversationCitationOut.model_construct(
                source_id=source_id, source_revision_id=None, block_id=None, quote=words[3:]
            )
            found = passage_block(session, piece)
            assert found is not None and found.id == block.id
            short = ConversationCitationOut.model_construct(
                source_id=source_id, source_revision_id=None, block_id=None, quote="too short"
            )
            assert passage_block(session, short) is None
