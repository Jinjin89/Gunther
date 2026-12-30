"""Ask feed search, local reads, provenance and approval boundaries."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from fake_models import FakeProvider, agent_replies, gateway, model
from pydantic import ValidationError
from sqlalchemy import select, text
from test_agent import acts, call, lib, passage, run
from test_ask_v4_agent import (
    ANSWER,
    CLAIM,
    QUERIES,
    READING,
    pause_for_search,
    records,
    session,
    turn,
)
from test_ask_v4_agent import client as client
from test_ask_v4_agent import fake as fake
from test_ask_v4_agent import searches as searches
from test_ask_v4_agent import service as service
from test_models import settings_for
from test_outputs import body, build, built, output_replies, route
from test_search_and_build import saved_web_snapshot

from evals.sse import read_events
from gunther import agent, feed_search
from gunther.agent import _catalog, _compact_history, _Ledger, _policy, effective_profile_digest
from gunther.artifact_workspace import evidence_from_citation
from gunther.ask_api import _device_step
from gunther.ask_transcript import AskTranscriptStore, compaction_payload, compute_provenance
from gunther.ask_turns import _prepare_replay
from gunther.claim_checks import validate_typed_support
from gunther.database import Base, create_database_engine, create_session_factory
from gunther.evidence import (
    CONTEXT_CHARS,
    EVIDENCE_CHARS,
    Tool,
    Toolbox,
    ToolFailure,
    evidence_provenance,
)
from gunther.feed_translate import card_source_digest
from gunther.library_lookup import MAX_SEARCHED, SearchHit, annotate_library_sources, pack_searched
from gunther.main import create_app
from gunther.migrations import MIGRATIONS, run_migrations
from gunther.models import (
    FeedEntry,
    FeedGroup,
    FeedItem,
    FeedItemTranslation,
    FeedSubscription,
    KnowledgeSession,
    SessionMessage,
    Source,
    SourceIndexHead,
    SourcePaper,
    utc_now,
)
from gunther.schemas import ConversationCitationOut, CreateSessionMessageInput
from gunther.service_settings import ServiceSettingsStore
from gunther.skillbook import SkillBudget
from gunther.tools.registry import ToolContext

FEED = call("search_feeds", query="")
READ = call("read_source", ref=1)
WEB = call("search_web", queries=["published measurements"])
ORIGINAL = "The ridge rose by twelve metres."
TRANSLATION = "山脊上升了十二米。"
GROUP = "private-group-id"
ENDPOINT = "https://feeds.example.org/private/poll"


def feed_card(item_id="first"):
    return evidence_from_citation(ConversationCitationOut(
        id="citation", kind="feed", feed_item_id=item_id, source_id="", source_title="Report",
        quote=ORIGINAL, locator="Press · Seen 2026-01-01", status="provisional", confidence=0,
        url="https://example.org/story", work_identifier="shared",
    ))


def feeds(search):
    return Tool("search_feeds", "reports", pytest.fail, "feeds", run_call=search,
                evidence_kind="feed")


def observations(rows):
    return [json.loads(row.item.content) for row in rows if row.item.kind == "tool_result"]


def opening(row):
    return json.loads(row.item.content.splitlines()[1])


def test_provenance_and_identity_use_item_and_original_excerpt():
    assert evidence_provenance("library") == "private"
    assert evidence_provenance("run") == "derived"
    for kind in ("web", "feed", None, "unrecognized"):
        assert evidence_provenance(kind) == "external"
    first, second = feed_card(), feed_card("second")
    assert first.key == ("feed", "first", hashlib.sha256(ORIGINAL.encode()).hexdigest())
    assert first.key != second.key != replace(second, text="A revision").key
    assert (first.source_key, second.source_key) == ("first", "second")
    assert feed_card(None).source_key == "shared"
    assert feed_card(None).key[1] == first.url
    for version in ("", None, 2):
        legacy = first.citation.model_copy(update={"source_metadata": {"feedVersion": version}})
        assert evidence_from_citation(legacy).key == first.key


def test_searched_feeds_keep_uncited_items_and_deduplicate_by_id_even_without_urls():
    cited = feed_card()
    other = evidence_from_citation(feed_card("second").citation.model_copy(update={
        "url": None, "source_id": "ignored", "source_metadata": {"feedVersion": "v2"},
    }))
    [hit] = pack_searched([
        SearchHit(replace(cited, url=None, text="Different passage"), "ridge"),
        SearchHit(replace(other, text="Whole reading"), "", True),
        SearchHit(other, "ridge", False),
    ], [cited])
    assert (hit.kind, hit.feed_item_id, hit.feed_version) == ("feed", "second", "v2")
    assert hit.source_id is hit.url is None
    assert (hit.snippet, hit.query, hit.kept) == (ORIGINAL, "ridge", False)
    assert hit.model_dump(by_alias=True)["feedVersion"] == "v2"

    invalid = evidence_from_citation(feed_card(None).citation.model_copy(update={
        "url": "file:///private", "source_metadata": {"feedVersion": 2},
    }))
    hits = pack_searched(
        [SearchHit(invalid, ""), *(SearchHit(feed_card(str(i)), "") for i in range(MAX_SEARCHED))],
        [],
    )
    assert len(hits) == MAX_SEARCHED and hits[0].url is None
    assert {"feedItemId", "feedVersion"}.isdisjoint(hits[0].model_dump(by_alias=True))


def test_startup_backfill_filters_credentials_saved_in_the_app(tmp_path):
    settings = settings_for(tmp_path, tavily_api_key=None, feed_bridge_access_key=None)
    secret, bridge_key = "savedcredentialforsearch", "savedcredentialforbridge"
    ServiceSettingsStore(settings.service_settings_file).update({
        "tavily_api_key": secret, "feed_bridge_url": "https://bridge.example.org",
        "feed_bridge_access_key": bridge_key,
    })
    engine = create_database_engine(settings.database_url)
    try:
        run_migrations(engine, Base.metadata, MIGRATIONS[:46])
        with create_session_factory(engine).begin() as db:
            db.add(FeedItem(
                id="before", title="Elevation", summary=f"Reflected {secret}",
                url="https://example.org/report", canonical_url="https://example.org/report",
                venue=f"Reflected {bridge_key}", version_digest="v1",
            ))
    finally:
        engine.dispose()

    app = create_app(settings, background_tasks=False)
    try:
        with app.state.knowledge_service.sessions() as db:
            row = db.execute(text("SELECT title, body FROM feed_search_fts")).one()
            assert row == ("elevation", "")
            assert db.get(FeedItem, "before").summary == f"Reflected {secret}"
    finally:
        app.state.dispose_resources()


@pytest.mark.parametrize("options", [
    {"feeds": 1}, {"feeds": "true"}, {"feedGroupIds": ["one"]},
    {"feeds": False, "feedGroupIds": []},
    *({"feeds": True, "feedGroupIds": ids} for ids in (
        [], ["a", "a"], ["a", " a "], [" "], ["x" * 41], [1], [str(n) for n in range(21)],
    )),
])
def test_invalid_feed_scope_is_rejected(options):
    with pytest.raises(ValidationError):
        CreateSessionMessageInput(content="Question", **options)


def test_clock_and_tool_availability_vary_without_changing_model_profile():
    now = datetime(2026, 3, 1, 0, 15, 26, tzinfo=timezone(timedelta(hours=8)))
    on = Toolbox((feeds(pytest.fail),))
    off = Toolbox()
    info = model()
    assert effective_profile_digest(info, toolbox=on) == effective_profile_digest(info, toolbox=off)
    specs, _ = _catalog(info, off)
    schema = next(spec.parameters for spec in specs if spec.name == "search_feeds")
    assert schema["required"] == ["query"] and not schema["additionalProperties"]
    assert set(schema["properties"]) - {"note"} == {"query", "days", "limit"}
    for tools in (on, off):
        result = run(FakeProvider(agent_replies("Hello", ANSWER)), tools, now=now)
        data = opening(result.new_transcript_records[0])
        assert ("search_feeds" in data["available"]) == (tools is on)
        assert data["clock"] == {
            "today": "2026-03-01", "now": "2026-03-01T00:15:26+08:00",
            "utcNow": "2026-02-28T16:15:26Z",
        }
        assert all(value not in _policy() for value in data["clock"].values())


@pytest.mark.parametrize("private", [False, True])
def test_just_offering_feeds_does_not_taint_a_library_turn(tmp_path, private):
    context = ToolContext(tmp_path)
    search = Mock()
    library = lib(lambda _: [passage("Reading", "Measurements")] if private else [])
    provider = FakeProvider(agent_replies("Done.", call("search_library", query="measurements")))
    result = run(provider, Toolbox((library, feeds(search))), tool_context=context)
    search.assert_not_called()
    assert compute_provenance(result.new_transcript_records) == (private, False)
    assert context.tainted_by_external is private


@pytest.mark.parametrize("first", [FEED, acts(FEED, WEB), acts(WEB, FEED)])
def test_feed_exposure_requires_review_even_when_web_is_in_the_same_batch(tmp_path, first):
    context = ToolContext(tmp_path, use_web=True)
    search = Mock(return_value=({}, [feed_card()]))
    send = Mock()
    result = run(
        FakeProvider(agent_replies("Done.", first, WEB)), Toolbox((feeds(search),)),
        tool_context=context, web_search_batch=send,
    )
    search.assert_called_once_with({"query": "", "days": 7, "limit": 6})
    send.assert_not_called()
    assert result.pending_web_search["payload"]["queries"] == WEB["arguments"]["queries"]
    assert result.checkpoint.external_seen and not result.checkpoint.private_seen
    assert context.tainted_by_external
    assert result.checkpoint.used["searches"] == 1 and not result.checkpoint.used["reads"]
    observed = observations(result.new_transcript_records)
    assert next(row for row in observed if "results" in row)["results"][0]["ref"] == 1
    if "calls" in first:
        [blocked] = [row for row in observed if row["status"] == "error"]
        assert blocked["error"] == "Send an approval or state-changing action by itself."


def test_empty_search_does_not_taint_and_batch_guard_allows_a_clean_retry(tmp_path):
    send = Mock(return_value=[("published measurements", [], None)])
    result = run(
        FakeProvider(agent_replies("Done.", acts(FEED, WEB), WEB)),
        Toolbox((feeds(lambda args: ({"emptyNote": "No matches"}, [])),)),
        tool_context=ToolContext(tmp_path, use_web=True), web_search_batch=send,
    )
    assert not result.pending_web_search
    assert not result.new_transcript_records[2].deps.external_seen
    send.assert_called_once_with(WEB["arguments"]["queries"])


def test_poll_time_requires_admitted_evidence():
    search = feeds(lambda args: ({"lastSuccessfulPollAt": "private", "truncated": False},
                                 [feed_card()]))
    provider = gateway(FakeProvider(agent_replies("No reports.", FEED)))
    result = agent.AskAgent(provider, limits=agent.Limits(evidence=0)).run(
        "News?", [], Toolbox((search,)), provider.models[0], "high",
    )
    [observed] = observations(result.new_transcript_records)
    assert observed["truncated"] and "results" not in observed
    assert "lastSuccessfulPollAt" not in observed
    assert compute_provenance(result.new_transcript_records) == (False, False)


def test_search_validation_and_deduplication_share_the_search_budget_only():
    search = Mock(return_value=({}, []))
    invalid = [
        {"query": "  "}, {"query": "x" * 501}, {"group": "outside"},
        {"limit": False}, {"days": True}, {"days": 1.0}, {"limit": 0}, {"days": 366},
    ]
    calls = [call("search_feeds", **{"query": "", **args}) for args in invalid]
    calls.extend((
        FEED, call("search_feeds", query="", days=None, limit=6),
        call("search_feeds", query="", days=365, limit=12),
        call("search_feeds", query="new"),
    ))
    result = run(
        FakeProvider(agent_replies("Done.", acts(*calls))), Toolbox((feeds(search),)),
        budget=SkillBudget(searches=2, reads=0, tool_calls=len(calls)),
    )
    assert sorted((entry.args[0] for entry in search.call_args_list), key=lambda d: d["days"]) == [
        {"query": "", "days": 7, "limit": 6}, {"query": "", "days": 365, "limit": 12},
    ]
    assert [step.error is None for step in result.steps] == (
        [False] * len(invalid) + [True, False, True, False]
    )
    assert result.budget_usage["used"]["searches"] == 2
    assert result.budget_usage["used"]["reads"] == 0


def test_compaction_and_legacy_rebuild_keep_feed_provenance(client, service):
    ledger = _Ledger()
    item = ledger.add(feed_card())
    cut = _compact_history([], "", ledger, lambda _: True)
    [row] = compaction_payload(cut)["observations"]
    assert row["deps"]["externalSeen"] and not row["deps"]["privateSeen"]
    sid, _ = session(client)
    history = [
        SessionMessage(id="q", session_id=sid, role="user", content="News?"),
        SessionMessage(id="a", session_id=sid, role="assistant", content="A report [1].",
                       citations_json=json.dumps([item.citation.model_dump(mode="json")])),
    ]
    with service.sessions() as db:
        replay = _prepare_replay(db, sid, history, model(), "new", {}, None, resuming=False)
    assert compute_provenance(replay.records) == (False, True)


@pytest.fixture
def subscribed(service, monkeypatch):
    """Two groups, one translated card with a date and one undated report."""
    monkeypatch.setattr(service, "page_reader", pytest.fail)
    monkeypatch.setattr(service.web_search, "search", pytest.fail)
    seen = utc_now().replace(microsecond=0) - timedelta(hours=1)
    published = seen - timedelta(hours=1)
    with service.sessions.begin() as db:
        for i, group in enumerate((GROUP, "other-group")):
            db.add(FeedGroup(id=group, name=f"Private folder {i}", name_key=group))
            db.flush()
            endpoint = ENDPOINT + str(i)
            db.add(FeedSubscription(
                id=f"sub{i}", group_id=group, title=f"Private subscription {i}",
                adapter="rss_atom", config_json=json.dumps({"url": endpoint}),
                config_fingerprint=str(i), last_fetched_at=seen,
            ))
            url = f"https://example.org/reports/{i}"
            item = FeedItem(
                id=f"item{i}", title=f"Elevation report {i}", venue="Gazette",
                url=url, canonical_url=url, first_seen_at=seen, version_digest=str(i) * 64,
                published_at=published if not i else None,
                published_text=published.isoformat() if not i else None,
                summary=ORIGINAL if not i else f"Second survey. {endpoint}",
            )
            db.add(item)
            db.flush()
            db.add(FeedEntry(item_id=item.id, guid=item.id, subscription_id=f"sub{i}"))
            if not i:
                db.add(FeedItemTranslation(
                    item_id=item.id, source_digest=card_source_digest(item.title, item.summary),
                    scope="card", target_language="zh", model="offline",
                    body_json=json.dumps({"title": "海拔", "summary": TRANSLATION}),
                ))
        feed_search.replace_cards(db, ["item0", "item1"])
    return seen, published


def test_reopen_matches_redacted_feed_citations_and_searches_by_live_identifiers(
    client, fake, service, subscribed,
):
    sid, (paper, preprint) = session(client, "Published observations", "Preliminary results")
    with service.sessions.begin() as db:
        for item_id in ("item0", "item1"):
            item = db.get(FeedItem, item_id)
            item.url = item.canonical_url = ""
    # The two selected notes precede the search results in the evidence pool.
    fake.replies[:] = [agent_replies("Second survey [3].", FEED)]
    _, message = turn(client, sid, feeds=True)
    assert message["citations"][0]["feedItemId"] == "item1"
    [hit] = message["context"]["searched"]
    assert (hit["kind"], hit["feedItemId"], hit["feedVersion"]) == ("feed", "item0", "0" * 64)
    assert hit["url"] is message["citations"][0]["url"] is None
    assert "librarySourceId" not in hit and "librarySourceId" not in message["citations"][0]

    doi, arxiv = "10.12345/observations", "2501.01234"
    with service.sessions.begin() as db:
        db.get(FeedItem, "item1").identifiers_json = json.dumps([f"doi:{doi.upper()}"])
        db.get(FeedItem, "item0").identifiers_json = json.dumps([f"arxiv:{arxiv}v2"])
        for source, fields in ((paper, {"doi": doi}), (preprint, {"arxiv_id": arxiv})):
            db.add(SourcePaper(
                source_id=source, revision_id=db.get(SourceIndexHead, source).revision_id,
                title="Survey", **fields,
            ))
    reopened = client.get(f"/api/sessions/{sid}").raise_for_status().json()["messages"][-1]
    [citation] = reopened["citations"]
    [hit] = reopened["context"]["searched"]
    assert (citation["librarySourceId"], hit["librarySourceId"]) == (paper, preprint)
    assert citation["url"] is hit["url"] is None


def test_feed_matches_use_saved_metadata_and_both_live_urls(client, service, subscribed):
    sid, (captured, paper) = session(client, "Captured page", "Survey metadata")
    doi, arxiv = "10.12345/observations", "2501.01234"
    with service.sessions.begin() as db:
        base = db.get(KnowledgeSession, sid).knowledge_base_id
        first, second = db.get(FeedItem, "item0"), db.get(FeedItem, "item1")
        first.canonical_url = second.url = "https://example.org/landing"
        first.identifiers_json = "invalid"
        saved_web_snapshot(db, captured, first.canonical_url, "https://example.org/final")
        db.add(SourcePaper(
            source_id=paper, revision_id=db.get(SourceIndexHead, paper).revision_id,
            title="Survey", doi=doi, arxiv_id=arxiv,
        ))
    redacted = feed_card("gone").citation.model_copy(update={"url": None, "work_identifier": None})
    items = [
        redacted.model_copy(update={"feed_item_id": item_id}) for item_id in ("item0", "item1")
    ]
    items.extend(redacted.model_copy(update={"source_metadata": metadata}) for metadata in (
        {"work_identifier": f"doi:{doi}"}, {"doi": doi}, {"arxiv_id": arxiv}, {"arxivId": arxiv},
    ))
    with service.sessions() as db:
        annotate_library_sources(db, base, iter(items))
        assert [item.library_source_id for item in items] == [captured, captured] + [paper] * 4
        assert all(item.url is None for item in items)
        annotate_library_sources(db, "@home", items)
        assert all(item.library_source_id is None for item in items)


def test_empty_library_can_search_and_read_cached_originals_and_reopen(
    client, fake, service, subscribed,
):
    seen, published = subscribed
    sid, _ = session(client)
    fake.replies[:] = [agent_replies("The ridge rose [1].", FEED, READ)]
    _, message = turn(client, sid, feeds=True, feedGroupIds=[GROUP], web=False, useTools=False)
    rows = records(service, sid)
    settings = opening(rows[0])
    assert "search_feeds" in settings["available"] and "read_source" in settings["available"]
    assert {"search_library", "search_web", "run_python"}.isdisjoint(settings["available"])
    assert GROUP not in str(fake.requests)
    assert compute_provenance(rows) == (False, True)
    search, read = observations(rows)
    as_of = datetime.fromisoformat(search["asOfUtc"])
    assert as_of.replace(microsecond=0) == datetime.fromisoformat(settings["clock"]["utcNow"])
    assert as_of - datetime.fromisoformat(search["windowStartUtc"]) == timedelta(days=7)
    assert datetime.fromisoformat(search["lastSuccessfulPollAt"]) == seen.replace(tzinfo=UTC)
    assert not search["truncated"] and "emptyNote" not in search
    [result] = search["results"]
    assert result["ref"] == read["ref"] == 1
    assert result["text"] == read["text"] == ORIGINAL
    assert read["contentDepth"] == "summary_only" and not read["truncated"]
    assert TRANSLATION in read["translationNote"]
    [citation] = message["citations"]
    assert citation["kind"] == "feed" and citation["feedItemId"] == "item0"
    assert citation["sourceId"] == "" and citation["sourceTitle"] == "Elevation report 0"
    assert citation["quote"] == citation["supportText"] == ORIGINAL
    assert citation["status"] == "provisional" and citation["confidence"] == 0
    assert citation["locator"] == f"Gazette · {published.date()}"
    assert datetime.fromisoformat(citation["publishedAt"]) == published.replace(tzinfo=UTC)
    assert citation["url"] == "https://example.org/reports/0"
    metadata = citation["sourceMetadata"]
    assert set(metadata) == {"firstSeenAt", "publishedText", "feedVersion"}
    assert datetime.fromisoformat(metadata["firstSeenAt"]) == seen.replace(tzinfo=UTC)
    assert metadata["publishedText"] == published.isoformat()
    assert metadata["feedVersion"] == "0" * 64
    assert client.get(f"/api/sessions/{sid}").json()["messages"][-1]["citations"] == [citation]
    assert message["context"]["steps"][0]["label"] == "Searching feeds"
    assert message["context"]["checked"]
    with service.sessions() as db:
        assert db.scalar(select(Source.id)) is None
        assert db.get(FeedItem, "item0").state == "unread"

    # Replay must retain the original citation while applying the new live reader scope.
    for options in ({"feeds": True, "feedGroupIds": ["other-group"]}, {"feeds": False}):
        fake.replies[:] = [agent_replies("Unavailable.", READ)]
        _, followup = turn(client, sid, "Read [1] again.", **options)
        assert not followup["context"].get("rebuiltNotice")
        after = records(service, sid)
        assert after[:len(rows)] == rows
        assert observations(after)[-1]["status"] == "error"
    ledger = _Ledger()
    ledger.replay(after)
    proof = {"ref": 1, "kind": "quote", "quote": ORIGINAL}
    assert validate_typed_support(proof, ledger.by_ref)[0]
    assert not validate_typed_support({**proof, "quote": TRANSLATION}, ledger.by_ref)[0]


def test_no_match_never_widens_or_taints(client, fake, service, subscribed):
    sid, _ = session(client)
    fake.replies[:] = [agent_replies("No reports.", call("search_feeds", query="unmatched"))]
    _, message = turn(client, sid, feeds=True)
    rows = records(service, sid)
    [result] = observations(rows)
    assert result["emptyNote"] and not result.get("results")
    assert "lastSuccessfulPollAt" not in result
    assert result["asOfUtc"] and result["windowStartUtc"] and not result["truncated"]
    assert not message["citations"] and compute_provenance(rows) == (False, False)


def test_refresh_rejects_stale_read_and_numbers_new_version_of_same_excerpt(
    client, fake, service, subscribed,
):
    _, published = subscribed
    sid, _ = session(client)
    fake.replies[:] = [agent_replies("The ridge rose [1].", FEED)]
    turn(client, sid, feeds=True, feedGroupIds=[GROUP])
    with service.sessions.begin() as db:
        item = db.get(FeedItem, "item0")
        item.version_digest = "b" * 64
        item.title = "Revised elevation report"
        item.published_at = published - timedelta(days=1)
    fake.replies[:] = [agent_replies(
        "The ridge rose [2].", READ, FEED, call("read_source", ref=2),
    )]
    _, message = turn(client, sid, "Read the update.", feeds=True, feedGroupIds=[GROUP])
    rows = records(service, sid)
    first, stale, refreshed, read = observations(rows)
    assert stale["status"] == "error" and "text" not in stale
    [old], [new] = first["results"], refreshed["results"]
    assert old["text"] == new["text"] == read["text"] == ORIGINAL
    assert old["ref"] == 1 and new["ref"] == read["ref"] == 2
    assert old["locator"] != new["locator"]
    [citation] = message["citations"]
    assert citation["sourceTitle"] == new["title"] == "Revised elevation report"
    assert citation["sourceMetadata"]["feedVersion"] == "b" * 64
    ledger = _Ledger()
    ledger.replay(rows)
    digest = hashlib.sha256(ORIGINAL.encode()).hexdigest()
    assert ledger.by_ref[1].key == ("feed", "item0", f"{'0' * 64}:{digest}")
    assert ledger.by_ref[2].key == ("feed", "item0", f"{'b' * 64}:{digest}")


def test_repeated_reads_replace_cached_body_and_keep_clipping_out_of_quotes(
    client, fake, service, subscribed,
):
    sid, _ = session(client)
    bodies = ["An earlier cached reading.", "A replacement cached reading."]
    for index, prose in enumerate(bodies):
        with service.sessions.begin() as db:
            item = db.get(FeedItem, "item0")
            item.depth = "body"
            item.extra_json = json.dumps({
                "_blocks": [{"kind": "paragraph", "text": prose}], "truncated": True,
            })
        calls = [FEED, READ] if not index else [READ]
        fake.replies[:] = [agent_replies("The ridge rose [1].", *calls)]
        _, message = turn(client, sid, "Read the report.", feeds=True, feedGroupIds=[GROUP])
        [citation] = message["citations"]
        assert citation["supportText"] == prose
    rows = records(service, sid)
    _, first, last = observations(rows)
    assert [first["text"], last["text"]] == bodies
    assert last["truncated"] and last["contentDepth"] == "cached_article"
    ledger = _Ledger()
    ledger.replay(rows)
    assert ledger.by_ref[1].citation.support_text == ledger.by_ref[1].context == bodies[1]


def test_ask_commits_one_time_feed_search_repair(service, subscribed, monkeypatch):
    with service.sessions.begin() as db:
        db.execute(text("DELETE FROM feed_search_state WHERE key='schema_version'"))
        db.execute(text("DELETE FROM feed_search_fts"))
    tool = service._feed_tool([GROUP], datetime.now(UTC), False)
    repair = feed_search.backfill_feed_search

    def interrupted(db):
        repair(db)
        raise RuntimeError("Interrupted repair")

    monkeypatch.setattr(feed_search, "backfill_feed_search", interrupted)
    with pytest.raises(RuntimeError, match="Interrupted repair"):
        tool.run("ridge")
    with service.sessions() as db:
        assert not db.scalar(text("SELECT count(*) FROM feed_search_fts"))

    backfill = Mock(wraps=repair)
    monkeypatch.setattr(feed_search, "backfill_feed_search", backfill)
    for _ in range(2):
        [item] = tool.run("ridge")
        assert item.citation.feed_item_id == "item0"
    backfill.assert_called_once()


def test_studio_saves_and_reviews_a_deck_with_a_dated_feed_citation(
    client, fake, service, subscribed, monkeypatch,
):
    monkeypatch.setattr(service, "slide_renderer", None)
    sid, _ = session(client, "Background reading")
    with service.sessions() as db:
        base_id = db.get(KnowledgeSession, sid).knowledge_base_id
    fake.replies[:] = [agent_replies("The ridge rose [2].", FEED)]
    _, answer = turn(client, sid, feeds=True, feedGroupIds=[GROUP])
    [citation] = answer["citations"]
    assert citation["kind"] == "feed" and citation["publishedAt"]
    outline = {"title": "Elevation survey", "sections": [
        {"heading": "Elevation survey", "goal": "", "queries": []},
        {"heading": "Ridge", "goal": "Measure the rise", "queries": ["ridge"]},
        {"heading": "Takeaways", "goal": "", "queries": []},
    ]}
    fake.replies[:] = [output_replies(outline, [
        "# Elevation survey\n\nChanges in height",
        "## Ridge\n\n- The ridge rose by twelve metres [1]\n\nNote: A measured rise [1].",
        "## Takeaways\n\n- The ridge rose [1]\n\nNote: It rose twelve metres [1].",
    ])]
    deck = built(build(client, base_id, body(
        kind="slides", scope={"mode": "selection", "sessionIds": [sid]},
    )))
    monkeypatch.setattr("gunther.slide_review.review_deck", lambda deck, *args, **kwargs: deck)
    review = client.post(route(base_id, deck["id"], "/visual-review/stream"), json={
        "clientRequestId": "review_feed_deck",
    }).raise_for_status()
    revised = built(read_events(review))
    assert revised["versionNumber"] == 2
    for version in (deck, revised):
        [stored] = version["citations"]
        assert stored["feedItemId"] == citation["feedItemId"]
        assert stored["publishedAt"] == citation["publishedAt"]


def test_web_approval_resume_preserves_feed_scope_clock_and_citations(
    client, fake, service, subscribed,
):
    sid, _ = session(client)
    fake.replies[:] = [agent_replies(
        "The ridge rose [1].", FEED, WEB, call("search_feeds", query="report"), READ,
    )]
    _, paused = turn(client, sid, feeds=True, feedGroupIds=[GROUP], web=True)
    card = paused["context"]["pendingApproval"]
    assert card["kind"] == "web_search" and not paused["citations"]
    client.post(f"/api/tools/approvals/{card['id']}/decision", json={
        "decision": "reject", "expectedDigest": card["payloadDigest"],
    }).raise_for_status()
    events = read_events(client.post(
        f"/api/sessions/{sid}/approvals/{card['id']}/resume",
    ).raise_for_status())
    assert events[-1][0] == "done", events
    [citation] = events[-1][1]["assistantMessage"]["citations"]
    assert citation["feedItemId"] == "item0" and citation["publishedAt"]
    first, denied, next_search, read = observations(records(service, sid))
    assert denied["code"] == "denied"
    assert first["asOfUtc"] == next_search["asOfUtc"]
    assert [item["ref"] for item in next_search["results"]] == [read["ref"]] == [1]
    assert read["text"] == ORIGINAL


@pytest.mark.parametrize("change", [None, "different policy", "feeds enabled", "pending call"])
def test_pre_feeds_approval_upgrades_only_the_exact_paused_profile(
    client, fake, service, searches, monkeypatch, change,
):
    sid, _ = session(client, READING)
    # Pause through the normal API with the previous policy and schema. This produces a
    # complete, internally consistent transcript chain even for the unrelated profile.
    old_policy = agent._policy(agent._INTRO + agent._INSTRUCTIONS, fmt=agent._PREVIOUS_FORMAT)
    if change == "different policy":
        old_policy += "\nA different model contract."
    with monkeypatch.context() as old:
        old.delitem(agent._CORE, "search_feeds")
        old.setattr(agent, "_policy", lambda: old_policy)
        card = pause_for_search(client, sid, fake, service)
    prefix = records(service, sid)
    reviewed = QUERIES[:2]
    client.post(f"/api/tools/approvals/{card['id']}/decision", json={
        "decision": "approve", "expectedDigest": card["payloadDigest"],
        "approvedQueries": reviewed,
    }).raise_for_status()
    with service.sessions.begin() as db:
        paused = db.get(KnowledgeSession, sid).messages[-1]
        saved = json.loads(paused.context_json)
        state = saved["action_resume"]
        state.pop("turn_now")
        if change == "feeds enabled":
            state["request"]["feeds"] = True
        if change == "pending call":
            state["checkpoint"]["pending_call_name"] = "other"
        # A previous dispatch already completed before the interruption.
        operations = state["checkpoint"]["operation_ids"]
        saved["search_operations"] = {operations[0]: {"status": "completed", "citations": []}}
        paused.context_json = json.dumps(saved)

    url = f"/api/sessions/{sid}/approvals/{card['id']}/resume"
    events = read_events(client.post(url).raise_for_status())
    if change:
        assert events[-1][0] == "error" and events[-1][1]["status"] == 409, events
        assert not searches and records(service, sid) == prefix
        return
    assert events[-1][0] == "done", events
    answer = events[-1][1]["assistantMessage"]
    assert answer["content"] == CLAIM and answer["citations"][0]["quote"] == READING
    resumed = records(service, sid)
    assert resumed[0].epoch_id != prefix[0].epoch_id
    assert resumed[0].profile_digest != prefix[0].profile_digest
    assert [row.item for row in resumed[:len(prefix)]] == [row.item for row in prefix]
    assert [row.deps for row in resumed[:len(prefix)]] == [row.deps for row in prefix]
    receipt = resumed[len(prefix)].item
    assert receipt.kind == "tool_result" and receipt.call_id == prefix[-1].item.calls[0].call_id
    assert [row["operation_id"] for row in json.loads(receipt.content)["queries"]] == operations
    assert searches == reviewed[1:] and client.post(url).is_error
    with service.sessions() as db:
        assert AskTranscriptStore.load_epoch(db, sid, epoch_id=prefix[0].epoch_id) == prefix
    _, followup = turn(client, sid, "Repeat that duration.")
    assert not followup["context"].get("rebuiltNotice")
    assert records(service, sid)[:len(resumed)] == resumed


def test_stale_or_invalid_group_selection_fails_before_answering(client, fake, service, subscribed):
    sid, _ = session(client)
    path = f"/api/sessions/{sid}/messages/stream"
    payload = {"content": "News?", "feedGroupIds": [GROUP, "missing"]}
    assert client.post(path, json=payload).status_code == 422
    events = read_events(client.post(path, json={**payload, "feeds": True}).raise_for_status())
    assert events[-1][0] == "error"
    assert events[-1][1]["detail"] == "One or more selected feed groups no longer exist."
    assert not fake.requests and not service.get_knowledge_session(sid).messages


def test_paired_all_feeds_uses_safe_projection_and_no_group_access(
    client, fake, service, subscribed,
):
    seen, _ = subscribed
    sid, _ = session(client)
    # The active workspace credential differs from the process environment. A publisher
    # reflected it in both listing metadata and a cached paragraph.
    private_key = client.app.state.settings.tavily_api_key
    assert private_key
    with service.sessions.begin() as db:
        item = db.get(FeedItem, "item1")
        item.published_text = private_key
        item.extra_json = json.dumps({"_blocks": [
            {"kind": "paragraph", "text": "Second survey at the ridge."},
            {"kind": "paragraph", "text": f"Reflected {private_key}"},
        ]})
    auth = client.app.state.device_auth
    pairing = auth.create_pairing_session(("api:access",), 60)
    device = auth.exchange_pairing_code(pairing.pairing_id, pairing.pairing_code, "Tablet", "ios")
    client.headers.pop("X-Gunther-Token")
    client.headers["Authorization"] = f"Bearer {device.access_token}"
    request = CreateSessionMessageInput(content="News?", feeds=True, feed_group_ids=[GROUP])
    with pytest.raises(PermissionError, match="desktop only"):
        service.create_session_turn(sid, request, is_paired_device=True)
    response = client.post(f"/api/sessions/{sid}/messages/stream", json=request.model_dump())
    assert response.status_code == 403
    assert response.json()["detail"] == "Feed groups are available on the desktop only."
    assert not fake.requests

    fake.replies[:] = [agent_replies("Second survey [1].", FEED, READ)]
    events, message = turn(client, sid, feeds=True)
    [citation] = message["citations"]
    assert citation["kind"] == "feed" and citation["feedItemId"] == "item1"
    assert citation["publishedAt"] is None and "publishedText" not in citation["sourceMetadata"]
    assert citation["locator"] == f"Gazette · Seen {seen.date()}"
    assert "Second survey" in citation["quote"]
    search, read = observations(records(service, sid))
    assert len(search["results"]) == 2 and read["status"] == "ok"
    assert read["text"] == "Second survey at the ridge."
    public = str((events, fake.requests, client.get(f"/api/sessions/{sid}").json()))
    for private in (GROUP, "Private subscription", "Private folder", ENDPOINT, private_key):
        assert private not in public
    assert _device_step({
        "tool": "search_feeds", "label": "Private excerpt", "query": "Private query",
    }, published=False) == {"tool": "search_feeds", "label": "Search"}


def test_feed_read_is_bounded_and_unavailable_items_fail_closed(service, monkeypatch):
    reader = service._ask_reader(False, feed_group_ids=[GROUP])
    with pytest.raises(ToolFailure, match="unavailable"):
        reader(feed_card(None))
    with pytest.raises(ToolFailure, match="unavailable"):
        reader(feed_card("gone"))
    cached = feed_search.FeedReadResult(
        ORIGINAL * CONTEXT_CHARS, "Press", "cached_article",
        translation_note=TRANSLATION * CONTEXT_CHARS,
    )
    read = Mock(return_value=cached)
    monkeypatch.setattr(feed_search, "read_feed_item", read)
    result = reader(feed_card())
    assert result.text == cached.text[:CONTEXT_CHARS]
    assert result.guidance == {
        "contentDepth": "cached_article", "truncated": True,
        "translationNote": cached.translation_note[:EVIDENCE_CHARS],
    }
    assert read.call_args.kwargs == {
        "group_ids": [GROUP], "paired_device": False, "max_chars": CONTEXT_CHARS,
        "expected_version": None,
    }
