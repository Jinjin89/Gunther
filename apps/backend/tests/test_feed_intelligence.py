"""Tests for Feeds v4 Wave 2 intelligence service and Turn 2 feed_context persistence."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
from fake_models import FakeProvider, gateway
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from gunther.ask_transcript import AskTranscriptStore, TranscriptDeps, compaction_payload
from gunther.ask_turns import (
    _feed_context_note,
    _neutralize_feed_context,
    _prepare_replay,
    _saved_feed_contexts,
)
from gunther.database import Base, session_scope
from gunther.feed_adapters import FeedBridgeConfig
from gunther.feed_intelligence import FeedIntelligenceService
from gunther.feeds import _fingerprint
from gunther.llm import AnalysisNeedsModel, ModelError, WireItem
from gunther.models import (
    FeedBrief,
    FeedEntry,
    FeedGroup,
    FeedItem,
    FeedSignalScore,
    FeedSubscription,
    KnowledgeSession,
    SessionMessage,
    utc_now,
)
from gunther.schemas import ConversationContextOut


@pytest.fixture
def sessions(tmp_path: Path):
    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'intel.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    yield factory
    engine.dispose()


def _seed_group_with_items(sessions, *, focus: str | None = "Battery supply chain"):
    now = utc_now()
    with session_scope(sessions) as db:
        group = FeedGroup(id="grp_1", name="Energy", name_key="energy", focus=focus)
        sub = FeedSubscription(
            id="sub_1",
            adapter="rss_atom",
            title="Energy Feed",
            category="news",
            config_json=json.dumps({"url": "https://secret.example.org/rss?token=SECRET123"}),
            config_fingerprint=_fingerprint(
                "rss_atom", {"url": "https://secret.example.org/rss?token=SECRET123"},
            ),
            final_url="https://secret.example.org/rss?token=SECRET123",
            group_id=group.id,
            enabled=True,
        )
        items = [
            FeedItem(
                id="item_1",
                url="https://news.example.org/battery-1",
                canonical_url="https://news.example.org/battery-1",
                title="Lithium refining expands",
                summary="Details at https://secret.example.org/rss?token=SECRET123",
                venue="Grid Daily",
                published_at=now - timedelta(hours=2),
                first_seen_at=now - timedelta(hours=1),
                state="read",
                version_digest="digest_1",
            ),
            FeedItem(
                id="item_2",
                url="https://news.example.org/battery-2",
                canonical_url="https://news.example.org/battery-2",
                title="Solid-state cell trial",
                summary="Pilot line hits 400 Wh/kg target.",
                venue="Tech Wire",
                published_at=now - timedelta(hours=5),
                first_seen_at=now - timedelta(hours=4),
                state="unread",
                version_digest="digest_2",
            ),
        ]
        db.add_all([group, sub, *items])
        db.flush()
        for item in items:
            db.add(FeedEntry(
                subscription_id=sub.id,
                item_id=item.id,
                guid=item.id,
                first_seen_at=item.first_seen_at,
            ))
    return group.id, [i.id for i in items]


def test_group_brief_grounds_clusters_caches_and_redacts_polling_url(sessions) -> None:
    group_id, _ = _seed_group_with_items(sessions)
    payload = json.dumps({
        "overview": "Two major battery updates this week.",
        "clusters": [
            {
                "headline": "Battery capacity & chemistry",
                "summary": "Refining and solid-state cells both progressed.",
                "why_it_matters": "Affects EV cost trajectories.",
                "item_ids": ["item_1", "item_2"],
            },
            {
                "headline": "Partially invented cluster",
                "summary": "Contains an unknown ID.",
                "why_it_matters": "Should be rejected.",
                "item_ids": ["item_1", "invented_id"],
            },
            {
                "headline": "   ",
                "summary": "Blank headline.",
                "why_it_matters": "Should be rejected.",
                "item_ids": ["item_2"],
            },
            {
                "headline": "Hallucinated cluster",
                "summary": "No real items cited.",
                "why_it_matters": "Should be dropped.",
                "item_ids": ["nonexistent"],
            },
        ],
    })
    fake = FakeProvider(payload)
    svc = FeedIntelligenceService(sessions, gateway(fake))

    # GET cached brief makes zero model calls when empty.
    assert svc.get_cached_brief(group_id, "en") is None
    assert len(fake.requests) == 0

    brief = svc.generate_brief(group_id, "en")
    assert brief.from_cache is False
    assert brief.item_count == 2
    assert brief.overview == ""  # Invalid clusters dropped -> unverified overview cleared.
    assert len(brief.clusters) == 1
    assert brief.clusters[0].id == "c1"
    assert brief.clusters[0].item_ids == ["item_1", "item_2"]
    assert all(c.version_digest for c in brief.citations)
    assert {c.url for c in brief.citations} == {
        "https://news.example.org/battery-1",
        "https://news.example.org/battery-2",
    }
    sent_text = json.dumps(fake.requests[0])
    assert "SECRET123" not in sent_text
    # Group name/focus must NOT be interpolated into the invariant system prompt.
    system_msg = fake.requests[0]["messages"][0]["content"]
    assert "Energy" not in system_msg
    assert "Battery supply chain" not in system_msg
    assert len(fake.requests) == 1

    # Second call hits cache with zero additional model calls.
    cached = svc.generate_brief(group_id, "en")
    assert cached.from_cache is True
    assert cached.clusters == brief.clusters
    assert len(fake.requests) == 1

    # get_cached_brief returns the persisted brief with zero model calls.
    fetched = svc.get_cached_brief(group_id, "en")
    assert fetched is not None and fetched.from_cache is True
    assert len(fake.requests) == 1

    # Editing group focus immediately invalidates the cached brief.
    with session_scope(sessions) as db:
        db.get(FeedGroup, group_id).focus = "New focus"
    assert svc.get_cached_brief(group_id, "en") is None
    with session_scope(sessions) as db:
        db.get(FeedGroup, group_id).focus = "Battery supply chain"
    assert svc.get_cached_brief(group_id, "en") is not None

    # "all" scope works too.
    all_brief = svc.generate_brief("all", "en")
    assert all_brief.group_id == "all" and all_brief.item_count == 2


def test_group_brief_empty_group_unconfigured_model_and_ungrounded_rejection(sessions) -> None:
    with session_scope(sessions) as db:
        db.add(FeedGroup(id="grp_empty", name="Empty", name_key="empty"))

    fake = FakeProvider("{}")
    svc = FeedIntelligenceService(sessions, gateway(fake))
    # Clearing stale brief when 0 eligible items remain.
    with session_scope(sessions) as db:
        db.add(FeedBrief(
            id="fdb_stale",
            cache_key="stale_key",
            group_id="grp_empty",
            scope_key="grp_empty",
            language="en",
            model_label="old",
            payload_json=json.dumps({
                "item_count": 1, "overview": "Old", "clusters": [], "citations": [],
            }),
        ))
    empty = svc.generate_brief("grp_empty", "en")
    assert empty.item_count == 0 and empty.clusters == [] and empty.model == ""
    assert svc.get_cached_brief("grp_empty", "en") is None
    assert len(fake.requests) == 0

    group_id, _ = _seed_group_with_items(sessions)
    no_model_svc = FeedIntelligenceService(sessions, None)
    with pytest.raises(AnalysisNeedsModel):
        no_model_svc.generate_brief(group_id, "en")

    ungrounded = FakeProvider(json.dumps({
        "overview": "Overview.",
        "clusters": [{
            "headline": "Bad",
            "summary": "Bad.",
            "why_it_matters": "Bad.",
            "item_ids": ["ghost_1"],
        }],
    }))
    bad_svc = FeedIntelligenceService(sessions, gateway(ungrounded))
    with pytest.raises(ModelError, match="grounded"):
        bad_svc.generate_brief(group_id, "en")
    with session_scope(sessions) as db:
        assert db.scalars(select(FeedBrief)).all() == []


def test_setup_plan_enforces_allowlist_bridge_filter_and_already_followed(sessions) -> None:
    # Seed an existing subscription matching catalog entry "trending.hacker_news".
    existing_cfg = {"source": "hacker_news"}
    with session_scope(sessions) as db:
        db.add(FeedSubscription(
            id="sub_hn",
            adapter="trending",
            title="Hacker News",
            category="trending",
            config_json=json.dumps(existing_cfg),
            config_fingerprint=_fingerprint("trending", existing_cfg),
            enabled=True,
        ))

    reply = json.dumps({
        "group_name": "AI & Markets",
        "group_focus": "Track model releases and macro news.",
        "items": [
            {
                "kind": "catalog",
                "catalog_id": "trending.hacker_news",
                "reason": "Core tech discussion.",
            },
            {
                "kind": "catalog",
                "catalog_id": "rsshub.zhihu.hot",
                "reason": "Should be dropped when bridge is unconfigured.",
            },
            {
                "kind": "watch",
                "adapter": "google_news",
                "config": {"mode": "search", "query": "AI semiconductors", "edition": "en-US"},
                "title": "Chip news",
                "reason": "Tracks semiconductor headlines.",
            },
            {
                "kind": "watch",
                "adapter": "rss_atom",
                "config": {"url": "https://evil.example.org/rss"},
                "title": "Rejected",
                "reason": "Not allowed.",
            },
            {
                "kind": "watch",
                "adapter": "web_watch",
                "config": {"query": "battery news", "topic": "news"},
                "title": "Web watch",
                "reason": "Should be dropped when web search is unavailable.",
            },
        ],
    })
    fake = FakeProvider(reply)
    svc = FeedIntelligenceService(
        sessions,
        gateway(fake),
        bridge_provider=lambda: None,
        web_search_available=False,
    )
    plan = svc.draft_setup_plan("Follow AI chips and macro trends", "en")
    assert plan.group_name == "AI & Markets"
    assert [i.adapter for i in plan.items] == ["trending", "google_news"]
    assert plan.items[0].already_followed is True
    assert plan.items[1].already_followed is False
    assert "rsshub.zhihu.hot" not in json.dumps(fake.requests[0])

    # With bridge + web search enabled, both bridge catalog and web_watch pass.
    # Also verify bridge-bound RSSHub fingerprint sets already_followed=True.
    from gunther.feeds import _bridge_origin

    bound_bridge = FeedBridgeConfig(url="http://127.0.0.1:1200")
    zhihu_cfg = {"route": "zhihu/hot"}
    zhihu_origin = _bridge_origin(bound_bridge, zhihu_cfg)
    with session_scope(sessions) as db:
        db.add(FeedSubscription(
            id="sub_zhihu",
            adapter="rsshub",
            title="Zhihu Hot",
            category="trending",
            config_json=json.dumps({**zhihu_cfg, "bridgeOrigin": zhihu_origin}),
            config_fingerprint=_fingerprint("rsshub", {**zhihu_cfg, "bridgeOrigin": zhihu_origin}),
            enabled=True,
        ))
    fake2 = FakeProvider(reply)
    svc2 = FeedIntelligenceService(
        sessions,
        gateway(fake2),
        bridge_provider=lambda: bound_bridge,
        web_search_available=True,
    )
    plan2 = svc2.draft_setup_plan("Follow AI chips and macro trends", "en")
    assert [i.adapter for i in plan2.items] == ["trending", "rsshub", "google_news", "web_watch"]
    assert plan2.items[1].already_followed is True


def test_group_triage_caches_invalidates_on_focus_and_rejects_partial(sessions) -> None:
    group_id, item_ids = _seed_group_with_items(sessions, focus="Battery refining")
    triage_reply = json.dumps({
        "scores": [
            {"item_id": "item_1", "signal": "high", "reason": "Direct refining update."},
            {"item_id": "item_2", "signal": "normal", "reason": "Related cell chemistry news."},
        ],
    })
    fake = FakeProvider(triage_reply)
    svc = FeedIntelligenceService(sessions, gateway(fake))

    # cached_only before scoring returns empty with zero model calls.
    empty = svc.triage_items(group_id, item_ids, "en", cached_only=True)
    assert empty.scores == [] and len(fake.requests) == 0

    first = svc.triage_items(group_id, item_ids, "en")
    assert [s.signal for s in first.scores] == ["high", "normal"]
    assert all(not s.from_cache for s in first.scores)
    assert len(fake.requests) == 1

    # cached_only returns cached scores with zero model calls.
    cached = svc.triage_items(group_id, item_ids, "en", cached_only=True)
    assert [s.signal for s in cached.scores] == ["high", "normal"]
    assert all(s.from_cache for s in cached.scores)
    assert len(fake.requests) == 1

    # cached_only without a configured Analysis model still surfaces matching cached scores.
    no_model_svc = FeedIntelligenceService(sessions, None)
    unconfigured_cached = no_model_svc.triage_items(group_id, item_ids, "en", cached_only=True)
    assert [s.signal for s in unconfigured_cached.scores] == ["high", "normal"]
    assert all(s.from_cache for s in unconfigured_cached.scores)

    # Without a model, changing language or focus must NOT return stale scores!
    assert no_model_svc.triage_items(group_id, item_ids, "zh", cached_only=True).scores == []
    with session_scope(sessions) as db:
        db.get(FeedGroup, group_id).focus = "Grid storage policy"
    assert no_model_svc.triage_items(group_id, item_ids, "en", cached_only=True).scores == []

    # Editing group focus also invalidates the cache when model is configured.
    after_edit = svc.triage_items(group_id, item_ids, "en", cached_only=True)
    assert after_edit.scores == []

    # Incomplete model response is rejected without caching partial rows.
    with session_scope(sessions) as db:
        count_before = len(db.scalars(select(FeedSignalScore)).all())
    partial_fake = FakeProvider(json.dumps({
        "scores": [{"item_id": "item_1", "signal": "low", "reason": "Only one."}],
    }))
    partial_svc = FeedIntelligenceService(sessions, gateway(partial_fake))
    with pytest.raises(ModelError, match="every requested item"):
        partial_svc.triage_items(group_id, item_ids, "en")
    with session_scope(sessions) as db:
        assert len(db.scalars(select(FeedSignalScore)).all()) == count_before

    # Missing focus raises ValueError when not cached_only.
    with session_scope(sessions) as db:
        db.get(FeedGroup, group_id).focus = ""
    with pytest.raises(ValueError, match="Focus note"):
        svc.triage_items(group_id, item_ids, "en")


def test_ask_turns_persists_feed_context_across_epoch_cut_and_stopped_turn(sessions) -> None:
    fake = FakeProvider("ok")
    gw = gateway(fake)
    model_a, _ = gw.for_role("analysis")
    binding_a = json.dumps({"model": model_a.ref, "v": 1})
    binding_b = json.dumps({"model": model_a.ref, "v": 2})  # triggers epoch rebuild
    wire = model_a.resolved_capabilities.wire_api
    raw_ctx = '[{"title":"Story","canonicalUrl":"https://example.org/story"}]'
    neutralized = _neutralize_feed_context(raw_ctx)

    # 1. Epoch cut (model/binding switch) recovers persisted feed_context & external_seen.
    with session_scope(sessions) as db:
        ks = KnowledgeSession(id="ses_1", knowledge_base_id="@home", title="Feed ask")
        u1 = SessionMessage(
            id="msg_u1",
            session_id=ks.id,
            role="user",
            content="Summarize this.",
            context_json=json.dumps({"feed_context": neutralized}),
        )
        a1 = SessionMessage(
            id="msg_a1",
            session_id=ks.id,
            role="assistant",
            content="Here is a summary.",
            context_json="{}",
        )
        db.add_all([ks, u1, a1])
        db.flush()
        AskTranscriptStore.append_records(
            db,
            ks.id,
            "ep_1",
            [
                (WireItem("user", "Summarize this."), TranscriptDeps(external_seen=True)),
                (WireItem("assistant", "Here is a summary."), TranscriptDeps(external_seen=True)),
            ],
            wire_api=wire,
            profile_digest=binding_a,
            turn_message_id=a1.id,
        )
        replay = _prepare_replay(
            db, ks.id, [u1, a1], model_a, binding_b, {}, None, resuming=False,
        )
        assert replay.copy_prefix is True
        assert replay.records
        assert replay.records[0].deps.external_seen is True
        assert compaction_payload(replay.records[0].item)["brief"] == _feed_context_note(
            neutralized,
        )
        assert _saved_feed_contexts([u1, a1]) == [neutralized]

    # 2. Stopped interrupted turn retains feed_context & external_seen on next turn.
    with session_scope(sessions) as db:
        ks2 = KnowledgeSession(id="ses_2", knowledge_base_id="@home", title="Stopped feed ask")
        stopped_ctx = ConversationContextOut(interrupted="stopped").model_dump(mode="json")
        stopped_ctx["feed_context"] = neutralized
        u_stopped = SessionMessage(
            id="msg_us",
            session_id=ks2.id,
            role="user",
            content="Investigate this.",
            context_json=json.dumps(stopped_ctx),
        )
        db.add_all([ks2, u_stopped])
        db.flush()
        replay2 = _prepare_replay(
            db, ks2.id, [u_stopped], model_a, binding_a, {}, None, resuming=False,
        )
        assert replay2.records
        assert replay2.records[0].deps.external_seen is True
        assert neutralized in compaction_payload(replay2.records[0].item)["brief"]

    # 3. Stopped Turn 2+ with an existing eligible epoch keeps its feed_context & external_seen.
    with session_scope(sessions) as db:
        ks3 = KnowledgeSession(id="ses_3", knowledge_base_id="@home", title="Stopped turn 2")
        u1_clean = SessionMessage(
            id="msg_u31", session_id=ks3.id, role="user", content="Hi", context_json="{}",
        )
        a1_clean = SessionMessage(
            id="msg_a31", session_id=ks3.id, role="assistant", content="Hello", context_json="{}",
        )
        stopped_t2 = ConversationContextOut(interrupted="stopped").model_dump(mode="json")
        stopped_t2["feed_context"] = neutralized
        u2_stopped = SessionMessage(
            id="msg_u32",
            session_id=ks3.id,
            role="user",
            content="Check this feed item.",
            context_json=json.dumps(stopped_t2),
        )
        db.add_all([ks3, u1_clean, a1_clean, u2_stopped])
        db.flush()
        AskTranscriptStore.append_records(
            db,
            ks3.id,
            "ep_3",
            [
                (WireItem("user", "Hi"), TranscriptDeps()),
                (WireItem("assistant", "Hello"), TranscriptDeps()),
            ],
            wire_api=wire,
            profile_digest=binding_a,
            turn_message_id=a1_clean.id,
        )
        replay3 = _prepare_replay(
            db, ks3.id, [u1_clean, a1_clean, u2_stopped], model_a, binding_a, {}, None,
            resuming=False,
        )
        assert any(r.deps.external_seen for r in replay3.records)
        assert any(neutralized in (r.item.content or "") for r in replay3.records)

        # Publish a follow-up answer on the same epoch; recovered stopped context must persist
        # into ask_transcript_entries so a 2nd reload still has it and external_seen=True!
        from types import SimpleNamespace

        from gunther.ask_transcript import StoredTranscriptRecord

        a2 = SessionMessage(
            id="msg_a32", session_id=ks3.id, role="assistant", content="Follow-up.",
            context_json="{}",
        )
        db.add(a2)
        db.flush()
        dummy_answer = SimpleNamespace(
            epoch_id="ep_3",
            wire_api=wire,
            profile_digest=binding_a,
            new_transcript_records=(
                StoredTranscriptRecord(
                    WireItem("user", "Follow-up"), TranscriptDeps(),
                    epoch_id="ep_3", wire_api=wire, profile_digest=binding_a,
                    turn_message_id=a2.id,
                ),
                StoredTranscriptRecord(
                    WireItem("assistant", "Follow-up."), TranscriptDeps(),
                    epoch_id="ep_3", wire_api=wire, profile_digest=binding_a,
                    turn_message_id=a2.id,
                ),
            ),
            evidence=(),
            pending_approval=None,
        )
        replay3.publish(
            db, ks3.id, a2.id, dummy_answer, wire_api=wire, profile_digest=binding_a,
        )
        replay4 = _prepare_replay(
            db, ks3.id, [u1_clean, a1_clean, u2_stopped, a2], model_a, binding_a, {}, None,
            resuming=False,
        )
        assert any(r.deps.external_seen for r in replay4.records)
        assert any(neutralized in (r.item.content or "") for r in replay4.records)


def test_brief_rejects_excess_ids_and_stale_publish_and_triage_rechecks_cache(sessions) -> None:
    from gunther.llm import StructuredOutputError

    group_id, item_ids = _seed_group_with_items(sessions, focus="Battery refining")
    # Excess (>6) IDs cluster is rejected at the aligned draft schema boundary.
    seven_ids = [*item_ids, "e1", "e2", "e3", "e4", "e5"]
    excess_reply = json.dumps({
        "overview": "Unverified excess claim.",
        "clusters": [
            {
                "headline": "Valid cluster",
                "summary": "Grounded summary.",
                "why_it_matters": "Matters.",
                "item_ids": item_ids,
            },
            {
                "headline": "Too many IDs",
                "summary": "Should be rejected.",
                "why_it_matters": "No.",
                "item_ids": seven_ids,
            },
        ],
    })
    svc = FeedIntelligenceService(sessions, gateway(FakeProvider(excess_reply)))
    with pytest.raises(StructuredOutputError):
        svc.generate_brief(group_id, "en")

    # Focus changed mid-brief raises ValueError without overwriting newer brief.
    class FocusMutatingGateway:
        def for_role(self, role):
            return gateway(FakeProvider("{}")).for_role(role)

        def complete_json(self, *args, **kwargs):
            with session_scope(sessions) as db:
                db.get(FeedGroup, group_id).focus = "Changed focus"
            return gateway(FakeProvider(json.dumps({
                "overview": "Old focus overview.",
                "clusters": [{
                    "headline": "H", "summary": "S", "why_it_matters": "W",
                    "item_ids": item_ids,
                }],
            }))).complete_json(*args, **kwargs)

    stale_svc = FeedIntelligenceService(sessions, FocusMutatingGateway())
    with pytest.raises(ValueError, match="changed"):
        stale_svc.generate_brief(group_id, "en", force=True)

    # Triage always rechecks cache after owning keys (even with no waiters).
    with session_scope(sessions) as db:
        db.get(FeedGroup, group_id).focus = "Battery refining"
    base_fake = FakeProvider(json.dumps({
        "scores": [
            {"item_id": "item_1", "signal": "high", "reason": "Direct."},
            {"item_id": "item_2", "signal": "low", "reason": "Noise."},
        ],
    }))
    gw = gateway(base_fake)
    triage_svc = FeedIntelligenceService(sessions, gw)
    first = triage_svc.triage_items(group_id, item_ids, "en")
    assert len(base_fake.requests) == 1
    second = triage_svc.triage_items(group_id, item_ids, "en")
    assert len(base_fake.requests) == 1
    assert [s.from_cache for s in second.scores] == [True, True]
    assert [s.signal for s in first.scores] == [s.signal for s in second.scores]


def test_desk_brief_invalidated_when_cited_stream_disabled(sessions) -> None:
    _group_id, item_ids = _seed_group_with_items(sessions, focus="Battery supply chain")
    payload = json.dumps({
        "overview": "Grounded overview.",
        "clusters": [{
            "headline": "Battery news",
            "summary": "Summary.",
            "why_it_matters": "Matters.",
            "item_ids": item_ids,
        }],
    })
    svc = FeedIntelligenceService(sessions, gateway(FakeProvider(payload)))
    brief = svc.generate_brief("all", "en")
    assert brief.item_count == 2
    assert svc.get_cached_brief("all", "en") is not None

    with session_scope(sessions) as db:
        sub = db.get(FeedSubscription, "sub_1")
        sub.enabled = False
    assert svc.get_cached_brief("all", "en") is None


def test_brief_clears_overview_on_empty_or_sixth_invalid_cluster(sessions) -> None:
    group_id, item_ids = _seed_group_with_items(sessions, focus="Battery supply chain")

    # (a) 1 valid cluster + 1 empty-ID cluster -> overview cleared.
    empty_id_reply = json.dumps({
        "overview": "Claim from empty cluster.",
        "clusters": [
            {
                "headline": "Valid cluster",
                "summary": "Grounded.",
                "why_it_matters": "Matters.",
                "item_ids": item_ids,
            },
            {
                "headline": "Empty IDs",
                "summary": "Unverified.",
                "why_it_matters": "No.",
                "item_ids": [],
            },
        ],
    })
    svc_a = FeedIntelligenceService(sessions, gateway(FakeProvider(empty_id_reply)))
    brief_a = svc_a.generate_brief(group_id, "en", force=True)
    assert len(brief_a.clusters) == 1
    assert brief_a.overview == ""

    # (b) 5 valid clusters + 6th cluster is rejected at the aligned draft schema boundary.
    from gunther.llm import StructuredOutputError

    valid_cluster = {
        "headline": "Valid",
        "summary": "Grounded.",
        "why_it_matters": "Matters.",
        "item_ids": [item_ids[0]],
    }
    sixth_bad_reply = json.dumps({
        "overview": "Claim from 6th invented cluster.",
        "clusters": [
            *[{**valid_cluster, "headline": f"Valid {i}"} for i in range(5)],
            {
                "headline": "Invented 6th",
                "summary": "Bad.",
                "why_it_matters": "No.",
                "item_ids": ["ghost_6"],
            },
        ],
    })
    svc_b = FeedIntelligenceService(sessions, gateway(FakeProvider(sixth_bad_reply)))
    with pytest.raises(StructuredOutputError):
        svc_b.generate_brief(group_id, "en", force=True)


def test_late_triage_revision_a_does_not_delete_newer_revision_b(sessions) -> None:
    group_id, item_ids = _seed_group_with_items(sessions, focus="Battery refining")
    single = [item_ids[0]]

    class RacingGatewayA:
        def for_role(self, role):
            return gateway(FakeProvider("{}")).for_role(role)

        def complete_json(self, *args, **kwargs):
            # Update item summary to revision B and score B to completion before A returns!
            with session_scope(sessions) as db:
                db.get(FeedItem, single[0]).summary = "Revision B major refining breakthrough."
            gw_b = gateway(FakeProvider(json.dumps({
                "scores": [{"item_id": single[0], "signal": "high", "reason": "Rev B score."}],
            })))
            svc_b = FeedIntelligenceService(sessions, gw_b)
            res_b = svc_b.triage_items(group_id, single, "en")
            assert res_b.scores[0].signal == "high"
            assert res_b.scores[0].reason == "Rev B score."
            # Now A returns its stale "low" score.
            return gateway(FakeProvider(json.dumps({
                "scores": [{"item_id": single[0], "signal": "low", "reason": "Stale rev A."}],
            }))).complete_json(*args, **kwargs)

    svc_a = FeedIntelligenceService(sessions, RacingGatewayA())
    res_a = svc_a.triage_items(group_id, single, "en")
    # Superseded revision A score is not returned as fresh and must not delete/overwrite B.
    assert res_a.scores == []
    with session_scope(sessions) as db:
        stored = db.scalars(select(FeedSignalScore).where(
            FeedSignalScore.group_id == group_id,
            FeedSignalScore.item_id == single[0],
        )).all()
        assert len(stored) == 1
        assert stored[0].signal == "high"
        assert stored[0].reason == "Rev B score."


def test_setup_plan_returns_bound_bridge_origin_for_rsshub_proposal(sessions) -> None:
    from gunther.feed_adapters import FeedBridgeConfig

    bridge = FeedBridgeConfig(url="https://bridge.example.org/rsshub/", access_key="k")
    reply = json.dumps({
        "group_name": "Chinese Tech",
        "group_focus": "Track discussions.",
        "items": [{
            "kind": "catalog",
            "catalog_id": "rsshub.zhihu.hot",
            "reason": "Hot discussions.",
        }],
    })
    svc = FeedIntelligenceService(
        sessions,
        gateway(FakeProvider(reply)),
        bridge_provider=lambda: bridge,
    )
    plan = svc.draft_setup_plan("Follow Chinese tech discussions", "en")
    assert len(plan.items) == 1
    assert plan.items[0].adapter == "rsshub"
    assert plan.items[0].config["bridgeOrigin"] == "https://bridge.example.org/rsshub"


def test_brief_clears_overview_on_valid_sixth_cluster_overflow(sessions) -> None:
    from gunther.llm import StructuredOutputError

    group_id, item_ids = _seed_group_with_items(sessions, focus="Battery supply chain")
    item_a, item_b = item_ids
    overflow_reply = json.dumps({
        "overview": "Solid-state pilot line reached 400 Wh/kg target.",
        "clusters": [
            *[
                {
                    "headline": f"Refining cluster {i}",
                    "summary": "Lithium refining expands.",
                    "why_it_matters": "Supply grows.",
                    "item_ids": [item_a],
                }
                for i in range(5)
            ],
            {
                "headline": "Solid-state trial",
                "summary": "Pilot line hits 400 Wh/kg target.",
                "why_it_matters": "Higher energy density.",
                "item_ids": [item_b],
            },
        ],
    })
    svc = FeedIntelligenceService(sessions, gateway(FakeProvider(overflow_reply)))
    with pytest.raises(StructuredOutputError):
        svc.generate_brief(group_id, "en")


def test_brief_excludes_redacted_and_url_exposes_endpoint_items(sessions, monkeypatch) -> None:
    from gunther import feed_adapters

    now = utc_now()
    with session_scope(sessions) as db:
        group = FeedGroup(id="grp_ep", name="Archive Watch", name_key="archive watch")
        sub = FeedSubscription(
            id="sub_ep",
            adapter="page_links",
            title="Archive",
            category="articles",
            config_json=json.dumps({"url": "https://pub.example.org/archive/"}),
            config_fingerprint=_fingerprint("page_links", {"url": "https://pub.example.org/archive/"}),
            final_url="https://pub.example.org/archive/",
            group_id=group.id,
            enabled=True,
        )
        items = [
            FeedItem(
                id="item_child",
                url="https://pub.example.org/archive/dispatch",
                canonical_url="https://pub.example.org/archive/dispatch",
                title="Ordinary archive dispatch",
                summary="Safe child article under monitored root.",
                published_at=now - timedelta(hours=1),
                first_seen_at=now - timedelta(hours=1),
                state="unread",
                version_digest="d_child",
            ),
            FeedItem(
                id="item_exact",
                url="https://pub.example.org/archive/",
                canonical_url="https://pub.example.org/archive/",
                title="Polling endpoint itself",
                summary="Should be excluded.",
                published_at=now - timedelta(hours=2),
                first_seen_at=now - timedelta(hours=2),
                state="unread",
                version_digest="d_exact",
            ),
            FeedItem(
                id="item_redacted",
                url="https://other.example.org/post",
                canonical_url="https://other.example.org/post",
                title="Previously redacted URL",
                summary="Should be excluded.",
                extra_json=json.dumps({"_redacted_url": True}),
                published_at=now - timedelta(hours=3),
                first_seen_at=now - timedelta(hours=3),
                state="unread",
                version_digest="d_redacted",
            ),
            FeedItem(
                id="item_custom",
                url="https://pub.example.org/redirect?target=secret",
                canonical_url="https://pub.example.org/redirect?target=secret",
                title="Wrapped endpoint",
                summary="Excluded when url_exposes_endpoint flags it.",
                published_at=now - timedelta(hours=4),
                first_seen_at=now - timedelta(hours=4),
                state="unread",
                version_digest="d_custom",
            ),
        ]
        db.add_all([group, sub, *items])
        db.flush()
        for item in items:
            db.add(FeedEntry(
                subscription_id=sub.id,
                item_id=item.id,
                guid=item.id,
                first_seen_at=item.first_seen_at,
            ))

    reply = json.dumps({
        "overview": "Archive dispatch summary.",
        "clusters": [{
            "headline": "Dispatch",
            "summary": "Safe child article.",
            "why_it_matters": "Matters.",
            "item_ids": ["item_child"],
        }],
    })
    # With url_exposes_endpoint provided, it governs endpoint matching while keeping child paths.
    monkeypatch.setattr(
        feed_adapters,
        "url_exposes_endpoint",
        lambda url, endpoints: bool(url) and (url in endpoints or "target=secret" in url),
        raising=False,
    )
    svc = FeedIntelligenceService(sessions, gateway(FakeProvider(reply)))
    brief = svc.generate_brief("grp_ep", "en")
    assert brief.item_count == 1
    assert [c.id for c in brief.citations] == ["item_child"]
    assert svc.get_cached_brief("grp_ep", "en") is not None

    # Marking the cited item permanently redacted invalidates the cached brief.
    with session_scope(sessions) as db:
        db.get(FeedItem, "item_child").extra_json = json.dumps({"_redacted_url": True})
    assert svc.get_cached_brief("grp_ep", "en") is None

    # Fallback path (without url_exposes_endpoint) still keeps child path and drops exact endpoint.
    monkeypatch.delattr(feed_adapters, "url_exposes_endpoint", raising=False)
    with session_scope(sessions) as db:
        db.get(FeedItem, "item_child").extra_json = "{}"
    brief2 = svc.generate_brief("grp_ep", "en", force=True)
    assert brief2.item_count == 2
    assert [c.id for c in brief2.citations] == ["item_child"]


def test_subscription_input_rejects_group_id_with_create_group() -> None:
    from pydantic import ValidationError

    from gunther.schemas import FeedGroupCreateInput, FeedSubscriptionInput

    base = {"adapter": "trending", "config": {"source": "hacker_news"}}
    assert FeedSubscriptionInput(**base).create_group is None
    assert FeedSubscriptionInput(**base, group_id="grp_1").group_id == "grp_1"
    created = FeedSubscriptionInput(**base, create_group=FeedGroupCreateInput(name="Tech"))
    assert created.create_group is not None and created.create_group.name == "Tech"

    with pytest.raises(
        ValidationError,
        match="Choose either an existing group or a new group, not both.",
    ):
        FeedSubscriptionInput(
            **base,
            group_id="grp_1",
            create_group=FeedGroupCreateInput(name="Tech"),
        )


def test_brief_draft_bounds_match_output_and_setup_schema_avoids_real_cik() -> None:
    from pydantic import ValidationError

    from gunther import feed_intelligence as fi

    assert fi._BriefDraft.model_fields["clusters"].metadata
    with pytest.raises(ValidationError):
        fi._BriefDraft(
            overview="ok",
            clusters=[
                fi._BriefClusterDraft(
                    headline="h", summary="s", why_it_matters="w", item_ids=["1"],
                )
                for _ in range(fi.BRIEF_MAX_CLUSTERS + 1)
            ],
        )
    with pytest.raises(ValidationError):
        fi._BriefClusterDraft(
            headline="h",
            summary="s",
            why_it_matters="w",
            item_ids=[str(i) for i in range(fi.BRIEF_MAX_CLUSTER_IDS + 1)],
        )

    setup_prompt = fi.FeedIntelligenceService._setup_system(
        manifest=[], allowed_watch=fi.ALLOWED_WATCH_ADAPTERS, language="en",
    )
    assert "0000320193" not in setup_prompt
    assert "cs.AI" not in setup_prompt

    # Wire headroom prevents a slightly over-length triage reason from failing schema validation.
    over = fi._TriageItemDraft(
        item_id="i1", signal="high", reason="r" * (fi.TRIAGE_MAX_REASON_CHARS + 1),
    )
    assert len(over.reason) == fi.TRIAGE_MAX_REASON_CHARS + 1

