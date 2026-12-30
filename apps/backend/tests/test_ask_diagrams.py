"""Static Ask drawing guidance and v4 approvals paused before it shipped."""

import hashlib
import json
import re

import pytest
from fake_models import agent_replies, model
from test_ask_v4_agent import ANSWER, CLAIM, QUERIES, READING, SEARCH, records, session, turn
from test_ask_v4_agent import client as client
from test_ask_v4_agent import fake as fake
from test_ask_v4_agent import searches as searches
from test_ask_v4_agent import service as service

from evals.sse import read_events
from gunther import agent
from gunther.ask_transcript import AskTranscriptStore
from gunther.ask_turns import SessionConflict
from gunther.context import tokens
from gunther.evidence import Toolbox
from gunther.models import KnowledgeSession


def test_diagram_guidance_is_compact_and_keeps_citations_in_prose():
    fmt = agent.FORMAT
    assert len(fmt) < 1600
    assert tokens(fmt) - tokens(agent._PREVIOUS_FORMAT) <= 160
    assert agent._policy().count(fmt) == 1
    previous = agent._PREVIOUS_FORMAT.splitlines()
    assert fmt.splitlines()[:2] == previous[:2]
    assert fmt.splitlines()[-3:] == previous[-3:]
    for instruction in (
        "At most one diagram", "if asked", "simple facts", "definitions", "short lists",
        "Markdown tables", "exact comparisons", "takeaway", "No new claims",
        "Prefer ```mermaid", "flowchart LR", "shallow TD", "sequenceDiagram", "stateDiagram-v2",
        "3–7", "CJK", 'A("Input") --> B("Review")', "classDef", "%%{init}%%",
        "Only for spatial", "self-contained ```svg", 'viewBox="0 0 680 H"', "180–400",
        "system sans-serif", "Margin", "No foreignObject", "[n]/[?]",
        "before or after a block, never inside code, math or a drawing",
    ):
        assert instruction in fmt
    assert set(re.findall(r"--d-[a-z-]+", fmt)) == {
        "--d-bg", "--d-card", "--d-surface", "--d-line", "--d-ink", "--d-muted", "--d-edge",
        "--d-accent", "--d-accent-soft", "--d-blue", "--d-blue-soft", "--d-green", "--d-green-soft",
    }


def test_compatible_digests_match_shipped_profiles():
    # Captured with each revision's effective_profile_digest(model(), "high", Toolbox()).
    # Keep these independent of today's policy builder and the checkout's git history.
    pre_feeds = "4afea7bdf72c0f6ddd93bfe533ee81aa63abee75337f3f167631d26f8991ca24"  # a7b8d03
    pre_diagrams = "cefcf663c2c3f4b9b96efd3556f3c9a49868b65554c8f51e99c8127c60c05de6"  # 40a48e7
    assert hashlib.sha256(agent._PREVIOUS_FORMAT.encode()).hexdigest() == (
        "b7440ce02f3730246f8b1eb4a385c753a30c2142e5014dce8bda92e3e42b0731"
    )
    info, tools = model(), Toolbox()
    assert agent.pre_feeds_profile_digest(info, "high", tools) == pre_feeds
    assert agent.compatible_profile_digests(info, "high", tools, feeds_enabled=False) == (
        frozenset({pre_feeds, pre_diagrams})
    )
    assert agent.compatible_profile_digests(info, "high", tools, feeds_enabled=True) == (
        frozenset({pre_diagrams})
    )
    assert agent.effective_profile_digest(info, "high", tools) not in {pre_feeds, pre_diagrams}


@pytest.mark.parametrize(("build", "feeds", "accepted"), [
    ("a7b8d03", False, True),
    ("a7b8d03", True, False),
    ("40a48e7", False, True),
    ("40a48e7", True, True),
    ("unrelated", False, False),
])
def test_paused_web_approval_binds_only_a_compatible_epoch(
    client, service, fake, searches, monkeypatch, build, feeds, accepted,
):
    sid, _ = session(client, READING)
    fake.replies[:] = [agent_replies(CLAIM, SEARCH, ANSWER)]
    pre_feeds = build == "a7b8d03"
    # Pause under a consistent historical policy, schema and transcript chain.
    core = agent._INTRO + agent._INSTRUCTIONS if pre_feeds else agent.CORE_SYSTEM
    policy = agent._policy(core, fmt=agent._PREVIOUS_FORMAT)
    if build == "unrelated":
        policy += "\nUnrelated instructions."
    with monkeypatch.context() as old:
        if pre_feeds:
            old.delitem(agent._CORE, "search_feeds")
        old.setattr(agent, "_policy", lambda: policy)
        _, paused = turn(client, sid, web=True, useTools=False, feeds=feeds and not pre_feeds)
    card = paused["context"]["pendingApproval"]
    approval_id = card["id"]
    prefix = records(service, sid)
    assert not searches
    client.post(f"/api/tools/approvals/{approval_id}/decision", json={
        "decision": "approve", "expectedDigest": card["payloadDigest"],
        "approvedQueries": QUERIES,
    }).raise_for_status()
    with service.sessions.begin() as db:
        message = db.get(KnowledgeSession, sid).messages[-1]
        context = json.loads(message.context_json)
        state = context["action_resume"]
        if pre_feeds:
            # Enabling feeds after an old pause must invalidate that approval.
            state["request"]["feeds"] = feeds
        operations = state["checkpoint"]["operation_ids"]
        context["search_operations"] = {operations[0]: {"status": "completed", "citations": []}}
        message.context_json = json.dumps(context)

    payload = service.approved_message(sid, approval_id)
    assert payload.feeds == feeds
    if not accepted:
        with pytest.raises(SessionConflict):
            service.create_session_turn(sid, payload, approval_id=approval_id)
        events = read_events(client.post(
            f"/api/sessions/{sid}/approvals/{approval_id}/resume",
        ).raise_for_status())
        assert events[-1][0] == "error" and events[-1][1]["status"] == 409, events
        assert not searches and records(service, sid) == prefix
        return

    result = service.create_session_turn(sid, payload, approval_id=approval_id)
    assert result.assistant_message.content == CLAIM
    resumed = records(service, sid)
    info, effort = service._ask_model(payload.model, payload.effort)
    digest = agent.effective_profile_digest(info, effort)
    assert prefix[0].profile_digest != digest
    assert {row.profile_digest for row in resumed} == {digest}
    assert resumed[0].epoch_id != prefix[0].epoch_id
    assert [r.item for r in resumed[:len(prefix)]] == [r.item for r in prefix]
    receipt = resumed[len(prefix)].item
    assert receipt.kind == "tool_result" and receipt.call_id == prefix[-1].item.calls[0].call_id
    assert [row["operation_id"] for row in json.loads(receipt.content)["queries"]] == operations
    with service.sessions() as db:
        assert AskTranscriptStore.load_epoch(db, sid, epoch_id=prefix[0].epoch_id) == prefix
    with pytest.raises(SessionConflict):
        service.create_session_turn(sid, payload, approval_id=approval_id)
    assert searches == QUERIES[1:]
