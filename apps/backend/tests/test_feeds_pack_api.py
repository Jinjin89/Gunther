"""API tests for portable Gunther Feeds Pack export, preview, import, and OPML parity."""

from __future__ import annotations

import json

from sqlalchemy import select
from test_feeds import (
    FEED,
    transport,
)
from test_feeds import (
    client as client,
)
from test_feeds import (
    sessions as sessions,
)

from gunther.feeds import _fingerprint
from gunther.models import FeedGroup, FeedSubscription

ROOT = "/api/feeds"
BRIDGE_URL = "http://127.0.0.1:1200/rsshub"
BRIDGE_KEY = "super-secret-bridge-key-9876"


def _seed_diverse_workspace(client, *, include_bridge: bool = True):
    if include_bridge:
        client.put(
            f"{ROOT}/bridge",
            json={"url": BRIDGE_URL, "accessKey": BRIDGE_KEY, "radarEnabled": False},
        ).raise_for_status()
    quant = client.post(
        f"{ROOT}/groups",
        json={"name": "量化", "focus": "Factor research, microstructure, macro liquidity"},
    ).raise_for_status().json()
    other = client.post(
        f"{ROOT}/groups",
        json={"name": "Biology", "focus": "Protein folding"},
    ).raise_for_status().json()

    subs = [
        FeedSubscription(
            id="feed_arxiv",
            adapter="arxiv",
            title="量化策略 · arXiv",
            category="papers",
            domain="research_ai",
            catalog_id="arxiv.qfin",
            group_id=quant["id"],
            reader_policy="manual",
            refresh_interval_minutes=1440,
            enabled=True,
            config_json=json.dumps({"categories": ["q-fin"], "query": ""}),
            config_fingerprint=_fingerprint("arxiv", {"categories": ["q-fin"], "query": ""}),
            etag='"secret-etag"',
            last_modified="Mon, 01 Jan 2024 00:00:00 GMT",
        ),
        FeedSubscription(
            id="feed_sec",
            adapter="sec_edgar",
            title="Apple Filings",
            category="releases",
            domain="finance_macro",
            group_id=quant["id"],
            reader_policy="manual",
            refresh_interval_minutes=360,
            enabled=False,
            config_json=json.dumps(
                {"cik": "0000320193", "forms": ["8-K", "10-K"], "max_results": 20}
            ),
            config_fingerprint=_fingerprint(
                "sec_edgar", {"cik": "0000320193", "forms": ["8-K", "10-K"], "max_results": 20}
            ),
        ),
        FeedSubscription(
            id="feed_trending",
            adapter="trending",
            title="HN Front",
            category="trending",
            group_id=quant["id"],
            reader_policy="manual",
            refresh_interval_minutes=60,
            enabled=True,
            config_json=json.dumps({"source": "hacker_news"}),
            config_fingerprint=_fingerprint("trending", {"source": "hacker_news"}),
        ),
        FeedSubscription(
            id="feed_rss",
            adapter="rss_atom",
            title="Quant Blog",
            category="articles",
            group_id=quant["id"],
            reader_policy="on_open",
            refresh_interval_minutes=120,
            enabled=True,
            config_json=json.dumps({
                "url": FEED,
                "_previous_final_url": "https://old.example.org/private?tok=XYZ",
            }),
            config_fingerprint=_fingerprint("rss_atom", {"url": FEED}),
            site_url="https://example.org",
            final_url="https://example.org/final.xml",
        ),
        FeedSubscription(
            id="feed_rsshub",
            adapter="rsshub",
            title="CLS Telegraph",
            category="news",
            group_id=quant["id"],
            reader_policy="manual",
            refresh_interval_minutes=30,
            enabled=True,
            config_json=json.dumps({"route": "cls/telegraph", "bridgeOrigin": BRIDGE_URL}),
            config_fingerprint=_fingerprint(
                "rsshub", {"route": "cls/telegraph", "bridgeOrigin": BRIDGE_URL}
            ),
        ),
        FeedSubscription(
            id="feed_web",
            adapter="web_watch",
            title="AI Chip Watch",
            category="news",
            group_id=None,
            reader_policy="manual",
            refresh_interval_minutes=240,
            enabled=True,
            config_json=json.dumps(
                {"query": "AI semiconductors", "topic": "news", "domains": ["example.com"]}
            ),
            config_fingerprint=_fingerprint(
                "web_watch",
                {"query": "AI semiconductors", "topic": "news", "domains": ["example.com"]},
            ),
        ),
        FeedSubscription(
            id="feed_bio",
            adapter="pubmed",
            title="PubMed Bio",
            category="papers",
            group_id=other["id"],
            reader_policy="manual",
            refresh_interval_minutes=1440,
            enabled=True,
            config_json=json.dumps({"query": "protein folding", "max_results": 20}),
            config_fingerprint=_fingerprint(
                "pubmed", {"query": "protein folding", "max_results": 20}
            ),
        ),
    ]
    with sessions(client).begin() as db:
        db.add_all(subs)
    return quant, other


def test_export_all_and_single_group_are_portable_and_strict(client):
    quant, _other = _seed_diverse_workspace(client)

    exported_all = client.get(f"{ROOT}/pack/export")
    assert exported_all.status_code == 200
    assert exported_all.headers["cache-control"] == "no-store"
    assert exported_all.headers["x-content-type-options"] == "nosniff"
    raw_all = exported_all.text
    for forbidden in (
        "bridgeOrigin",
        "_previous_final_url",
        BRIDGE_URL,
        BRIDGE_KEY,
        "secret-etag",
        "knowledgeBaseId",
        "exportedAt",
        "feed_arxiv",
        "old.example.org",
    ):
        assert forbidden not in raw_all

    pack = exported_all.json()
    assert pack["format"] == "gunther.feeds.pack"
    assert pack["schemaVersion"] == 1
    assert {g["name"] for g in pack["groups"]} == {"量化", "Biology"}
    assert len(pack["subscriptions"]) == 7
    rsshub = next(s for s in pack["subscriptions"] if s["adapter"] == "rsshub")
    assert rsshub["config"] == {"route": "cls/telegraph"}
    sec = next(s for s in pack["subscriptions"] if s["adapter"] == "sec_edgar")
    assert sec["enabled"] is False
    assert sec["refreshIntervalMinutes"] == 360

    # Single-group export contains ONLY that group and its subscriptions.
    exported_group = client.get(f"{ROOT}/pack/export", params={"groupId": quant["id"]})
    assert exported_group.status_code == 200
    group_pack = exported_group.json()
    assert group_pack["groups"] == [
        {"name": "量化", "focus": "Factor research, microstructure, macro liquidity"}
    ]
    assert len(group_pack["subscriptions"]) == 5
    assert all(s["group"] == "量化" for s in group_pack["subscriptions"])

    # OPML single-group export scopes strictly and carries no secrets.
    opml = client.get(f"{ROOT}/opml/export", params={"groupId": quant["id"]})
    assert opml.status_code == 200
    assert opml.headers["cache-control"] == "no-store"
    assert opml.headers["x-content-type-options"] == "nosniff"
    assert BRIDGE_KEY not in opml.text
    assert "Quant Blog" in opml.text and "PubMed Bio" not in opml.text

    # Strict query parameter handling.
    assert client.get(f"{ROOT}/pack/export?groupId=missing").status_code == 404
    assert client.get(f"{ROOT}/opml/export?groupId=missing").status_code == 404
    assert client.get(f"{ROOT}/pack/export?groupId=").status_code == 422
    assert client.get(f"{ROOT}/pack/export?groupId=a&groupId=b").status_code == 422
    assert client.get(f"{ROOT}/pack/export?group_id=a").status_code == 422


def test_preview_and_import_offline_selection_duplicates_and_group_focus_merge(client):
    pack = {
        "format": "gunther.feeds.pack",
        "schemaVersion": 1,
        "groups": [
            {"name": "Existing With Focus", "focus": "Pack focus should not overwrite"},
            {"name": "Existing Blank Focus", "focus": "Filled from pack"},
            {"name": "Unused Group", "focus": "Should never be created"},
            {"name": "New Quant", "focus": "Macro liquidity"},
        ],
        "subscriptions": [
            {
                "adapter": "rss_atom",
                "title": "First Copy",
                "group": "Existing With Focus",
                "refreshIntervalMinutes": 60,
                "enabled": False,
                "config": {"url": FEED},
            },
            {
                "adapter": "rss_atom",
                "title": "Second Copy",
                "group": "Existing Blank Focus",
                "refreshIntervalMinutes": 90,
                "enabled": True,
                "config": {"url": FEED},
            },
            {
                "adapter": "arxiv",
                "title": "Spoofed Preset",
                "group": "New Quant",
                "catalogId": "arxiv.qfin",
                "refreshIntervalMinutes": 1440,
                "enabled": True,
                "config": {"categories": ["cs.AI"], "query": ""},
            },
            {
                "adapter": "rss_atom",
                "title": "Deselected Source",
                "group": "Unused Group",
                "refreshIntervalMinutes": 60,
                "enabled": True,
                "config": {"url": "https://unused.example.org/feed.xml"},
            },
        ],
    }
    client.post(
        f"{ROOT}/groups",
        json={"name": "Existing With Focus", "focus": "Local focus stays"},
    ).raise_for_status()
    client.post(
        f"{ROOT}/groups",
        json={"name": "Existing Blank Focus"},
    ).raise_for_status()

    content = json.dumps(pack, ensure_ascii=False)
    preview = client.post(
        f"{ROOT}/import/preview", json={"content": content},
    ).raise_for_status().json()
    assert preview["format"] == "gunther.feeds.pack"
    assert preview["addCount"] == 3
    assert preview["existingCount"] == 1
    assert preview["invalidCount"] == 0
    assert preview["items"][0]["status"] == "add"
    assert preview["items"][1]["status"] == "existing"
    assert preview["items"][2]["catalogId"] is None
    assert "custom source" in (preview["items"][2]["notice"] or "")
    assert not transport(client).calls

    # Selection validation.
    assert client.post(
        f"{ROOT}/import", json={"content": content, "selectedIndices": [0, 0]},
    ).status_code == 422
    assert client.post(
        f"{ROOT}/import", json={"content": content, "selectedIndices": [99]},
    ).status_code == 422

    # Empty selection is a no-op.
    noop = client.post(
        f"{ROOT}/import", json={"content": content, "selectedIndices": []},
    ).raise_for_status().json()
    assert (noop["added"], noop["groupsCreated"]) == (0, 0)

    # Deselect copy #1 (index 0) and unused source (index 3): copy #2 (index 1) wins!
    committed = client.post(
        f"{ROOT}/import", json={"content": content, "selectedIndices": [1, 2]},
    ).raise_for_status().json()
    assert committed["added"] == 2
    assert committed["existing"] == 0
    assert committed["skipped"] == 0
    assert committed["groupsCreated"] == 1
    assert not transport(client).calls

    with sessions(client)() as db:
        groups = {g.name: g for g in db.scalars(select(FeedGroup))}
        assert set(groups) == {"Existing With Focus", "Existing Blank Focus", "New Quant"}
        assert groups["Existing With Focus"].focus == "Local focus stays"
        assert groups["Existing Blank Focus"].focus == "Filled from pack"
        assert groups["New Quant"].focus == "Macro liquidity"
        subs = {s.title: s for s in db.scalars(select(FeedSubscription))}
        assert set(subs) == {"Second Copy", "Spoofed Preset"}
        assert subs["Second Copy"].enabled is True
        assert subs["Spoofed Preset"].catalog_id is None


def test_rsshub_requires_bridge_and_detects_stale_bridge_revision(client):
    pack = json.dumps({
        "format": "gunther.feeds.pack",
        "schemaVersion": 1,
        "groups": [{"name": "China News", "focus": None}],
        "subscriptions": [
            {
                "adapter": "rsshub",
                "title": "CLS Telegraph",
                "group": "China News",
                "refreshIntervalMinutes": 30,
                "enabled": True,
                "config": {"route": "cls/telegraph", "bridgeOrigin": "https://sender.example"},
            },
            {
                "adapter": "trending",
                "title": "HN Front",
                "group": "China News",
                "refreshIntervalMinutes": 60,
                "enabled": True,
                "config": {"source": "hacker_news"},
            },
        ],
    })

    # Without a local bridge, rsshub is marked invalid + needsBridge; sibling imports cleanly.
    preview_no_bridge = client.post(
        f"{ROOT}/import/preview", json={"content": pack},
    ).raise_for_status().json()
    assert preview_no_bridge["rsshubConfigured"] is False
    assert preview_no_bridge["bridgeRevision"] is None
    assert preview_no_bridge["items"][0]["status"] == "invalid"
    assert preview_no_bridge["items"][0]["needsBridge"] is True
    assert preview_no_bridge["items"][1]["status"] == "add"

    # Configure local bridge, preview, then change bridge before commit -> 409 conflict.
    client.put(f"{ROOT}/bridge", json={"url": BRIDGE_URL}).raise_for_status()
    preview_with_bridge = client.post(
        f"{ROOT}/import/preview", json={"content": pack},
    ).raise_for_status().json()
    assert preview_with_bridge["rsshubConfigured"] is True
    rev_a = preview_with_bridge["bridgeRevision"]
    assert rev_a and BRIDGE_URL not in rev_a
    assert "bridgeOrigin" not in json.dumps(preview_with_bridge)

    client.put(f"{ROOT}/bridge", json={"url": "http://127.0.0.1:1201/rsshub"}).raise_for_status()
    conflict = client.post(
        f"{ROOT}/import",
        json={"content": pack, "selectedIndices": [0, 1], "bridgeRevision": rev_a},
    )
    assert conflict.status_code == 409

    # Fresh preview with new bridge succeeds and binds to the recipient's local bridge.
    fresh = client.post(
        f"{ROOT}/import/preview", json={"content": pack},
    ).raise_for_status().json()
    rev_b = fresh["bridgeRevision"]
    assert rev_b != rev_a
    done = client.post(
        f"{ROOT}/import",
        json={"content": pack, "selectedIndices": [0, 1], "bridgeRevision": rev_b},
    ).raise_for_status().json()
    assert done["added"] == 2
    assert not transport(client).calls

    with sessions(client)() as db:
        rsshub = db.scalar(select(FeedSubscription).where(FeedSubscription.adapter == "rsshub"))
        assert json.loads(rsshub.config_json) == {
            "route": "cls/telegraph",
            "bridgeOrigin": "http://127.0.0.1:1201/rsshub",
        }


def test_opml_preview_import_and_legacy_europe_pmc_duplicate_detection(client):
    # Legacy europe_pmc row with pre-rename scope="peer_reviewed" matches "exclude_preprints".
    legacy_cfg = {
        "query": "crispr",
        "open_access_only": True,
        "max_results": 20,
        "scope": "peer_reviewed",
    }
    with sessions(client).begin() as db:
        db.add(FeedSubscription(
            id="feed_epmc_old",
            adapter="europe_pmc",
            title="CRISPR Old",
            category="papers",
            config_json=json.dumps(legacy_cfg),
            config_fingerprint=_fingerprint("europe_pmc", legacy_cfg),
            enabled=False,
        ))

    pack = json.dumps({
        "format": "gunther.feeds.pack",
        "schemaVersion": 1,
        "groups": [],
        "subscriptions": [{
            "adapter": "europe_pmc",
            "title": "CRISPR New",
            "refreshIntervalMinutes": 360,
            "enabled": True,
            "config": {
                "query": "crispr",
                "open_access_only": True,
                "max_results": 20,
                "scope": "exclude_preprints",
            },
        }],
    })
    prev_pack = client.post(
        f"{ROOT}/import/preview", json={"content": pack},
    ).raise_for_status().json()
    assert prev_pack["items"][0]["status"] == "existing"
    assert prev_pack["existingCount"] == 1

    # OPML auto-detected through unified /import/preview and /import (zero network calls).
    opml = (
        f'<opml version="2.0"><body><outline text="News">'
        f'<outline text="Example Feed" type="rss" xmlUrl="{FEED}"/>'
        f'<outline text="Bad" type="rss" xmlUrl="file:///etc/passwd"/>'
        f"</outline></body></opml>"
    )
    prev_opml = client.post(
        f"{ROOT}/import/preview", json={"content": opml},
    ).raise_for_status().json()
    assert prev_opml["format"] == "opml"
    assert (prev_opml["addCount"], prev_opml["invalidCount"]) == (1, 1)
    assert prev_opml["items"][0]["refreshIntervalMinutes"] == 0
    done_opml = client.post(
        f"{ROOT}/import", json={"content": opml},
    ).raise_for_status().json()
    assert (done_opml["added"], done_opml["skipped"], done_opml["groupsCreated"]) == (1, 1, 1)
    assert not transport(client).calls


def test_export_blocks_historical_bridge_origin_and_ncbi_key_with_headers(client, monkeypatch):
    from gunther import feeds_api

    old_bridge = "http://10.0.0.42:1200/old-rsshub"
    current_bridge = "http://127.0.0.1:1200/new-rsshub"
    client.put(f"{ROOT}/bridge", json={"url": current_bridge}).raise_for_status()
    real_feed_http = feeds_api.FeedHttp
    monkeypatch.setattr(
        feeds_api,
        "FeedHttp",
        lambda policy, fetcher, search, _ncbi, **kw: real_feed_http(
            policy, fetcher, search, "ncbi-secret-4321", **kw,
        ),
    )

    with sessions(client).begin() as db:
        group = FeedGroup(
            id="grp_priv", name="Privacy", name_key="privacy", focus=f"See {old_bridge}",
        )
        db.add_all([
            group,
            FeedSubscription(
                id="feed_old_rh",
                adapter="rsshub",
                title="Old Bridge Sub",
                category="news",
                group_id=group.id,
                refresh_interval_minutes=60,
                enabled=True,
                config_json=json.dumps({"route": "cls/telegraph", "bridgeOrigin": old_bridge}),
                config_fingerprint=_fingerprint(
                    "rsshub", {"route": "cls/telegraph", "bridgeOrigin": old_bridge}
                ),
            ),
            FeedSubscription(
                id="feed_leak_ncbi",
                adapter="rss_atom",
                title="Leaks ncbi-secret-4321",
                category="articles",
                group_id=group.id,
                refresh_interval_minutes=60,
                enabled=True,
                config_json=json.dumps({"url": FEED}),
                config_fingerprint=_fingerprint("rss_atom", {"url": FEED}),
            ),
            FeedSubscription(
                id="feed_leak_old_bridge",
                adapter="rss_atom",
                title=f"Mentions {old_bridge}/item",
                category="articles",
                group_id=group.id,
                refresh_interval_minutes=60,
                enabled=True,
                config_json=json.dumps({"url": "https://safe.example.org/rss.xml"}),
                config_fingerprint=_fingerprint(
                    "rss_atom", {"url": "https://safe.example.org/rss.xml"}
                ),
            ),
        ])

    exported = client.get(f"{ROOT}/pack/export")
    assert exported.status_code == 200
    assert old_bridge not in exported.text
    assert "ncbi-secret-4321" not in exported.text
    assert int(exported.headers["x-gunther-export-omitted"]) == 2
    assert int(exported.headers["x-gunther-export-redacted"]) >= 1
    assert len(exported.json()["subscriptions"]) == 1

    opml = client.get(f"{ROOT}/opml/export")
    assert opml.status_code == 200
    assert old_bridge not in opml.text
    assert "ncbi-secret-4321" not in opml.text
    assert int(opml.headers["x-gunther-export-omitted"]) == 2


def test_strict_indices_legacy_opml_limits_and_group_kb_isolation(client):
    pack = json.dumps({
        "format": "gunther.feeds.pack",
        "schemaVersion": 1,
        "groups": [],
        "subscriptions": [
            {
                "adapter": "rss_atom",
                "title": "A",
                "refreshIntervalMinutes": 60,
                "enabled": True,
                "config": {"url": FEED},
            },
            {
                "adapter": "rss_atom",
                "title": "B",
                "refreshIntervalMinutes": 60,
                "enabled": True,
                "config": {"url": "https://b.example.org/feed.xml"},
            },
        ],
    })
    for bad_sel in ([True], ["1"], [1.0]):
        assert client.post(
            f"{ROOT}/import", json={"content": pack, "selectedIndices": bad_sel},
        ).status_code == 422

    # Legacy OPML rejects bool refreshIntervalMinutes (422) and >2 MiB body (413).
    assert client.post(
        f"{ROOT}/opml/import",
        json={"xml": "<opml><body></body></opml>", "refreshIntervalMinutes": True},
    ).status_code == 422
    huge = "<opml><body>" + ("x" * (2 * 1024 * 1024 + 100)) + "</body></opml>"
    assert client.post(f"{ROOT}/opml/import", json={"xml": huge}).status_code == 413

    # Legacy OPML knowledgeBaseId applies to imported subscriptions ONLY, not the new group.
    from test_search_meaning import library

    kb = library(client, "Imported Target")
    opml = (
        f'<opml version="2.0"><body><outline text="Scoped Folder">'
        f'<outline text="Sub A" type="rss" xmlUrl="{FEED}"/>'
        f"</outline></body></opml>"
    )
    res = client.post(
        f"{ROOT}/opml/import",
        json={"xml": opml, "knowledgeBaseId": kb},
    ).raise_for_status().json()
    assert res["added"] == 1
    with sessions(client)() as db:
        group = db.scalar(select(FeedGroup).where(FeedGroup.name == "Scoped Folder"))
        sub = db.scalar(select(FeedSubscription))
        assert group.knowledge_base_id is None
        assert sub.knowledge_base_id == kb


def test_bridge_revision_catches_key_rotation_and_a_b_a_and_clearing(client):
    pack = json.dumps({
        "format": "gunther.feeds.pack",
        "schemaVersion": 1,
        "groups": [],
        "subscriptions": [{
            "adapter": "rsshub",
            "title": "CLS",
            "refreshIntervalMinutes": 30,
            "enabled": True,
            "config": {"route": "cls/telegraph"},
        }],
    })
    url_a = "http://127.0.0.1:1200/a"
    url_b = "http://127.0.0.1:1200/b"
    client.put(f"{ROOT}/bridge", json={"url": url_a, "accessKey": "key-one"}).raise_for_status()
    rev_a1 = client.post(f"{ROOT}/import/preview", json={"content": pack}).json()["bridgeRevision"]

    # Access key rotation must invalidate bridgeRevision -> 409 with zero writes.
    client.put(f"{ROOT}/bridge", json={"url": url_a, "accessKey": "key-two"}).raise_for_status()
    assert client.post(
        f"{ROOT}/import", json={"content": pack, "bridgeRevision": rev_a1},
    ).status_code == 409
    rev_a2 = client.post(f"{ROOT}/import/preview", json={"content": pack}).json()["bridgeRevision"]
    assert rev_a2 != rev_a1

    # A -> B -> A must NOT revert to rev_a2.
    client.put(f"{ROOT}/bridge", json={"url": url_b, "accessKey": "key-two"}).raise_for_status()
    client.put(f"{ROOT}/bridge", json={"url": url_a, "accessKey": "key-two"}).raise_for_status()
    assert client.post(
        f"{ROOT}/import", json={"content": pack, "bridgeRevision": rev_a2},
    ).status_code == 409

    # Clearing bridge also returns 409 (not silent invalid) when stale bridgeRevision was supplied.
    rev_a3 = client.post(f"{ROOT}/import/preview", json={"content": pack}).json()["bridgeRevision"]
    client.put(f"{ROOT}/bridge", json={"url": ""}).raise_for_status()
    assert client.post(
        f"{ROOT}/import", json={"content": pack, "bridgeRevision": rev_a3},
    ).status_code == 409
    with sessions(client)() as db:
        assert db.scalars(select(FeedSubscription)).all() == []


def test_canonical_group_names_duplicate_of_index_and_bounded_fallback_title(client):
    long_query = "q" * 600
    pack = json.dumps({
        "format": "gunther.feeds.pack",
        "schemaVersion": 1,
        "groups": [{"name": "Straße", "focus": None}],
        "subscriptions": [
            {
                "adapter": "rss_atom",
                "title": "Copy 1",
                "group": "Straße",
                "refreshIntervalMinutes": 60,
                "enabled": True,
                "config": {"url": FEED},
            },
            {
                "adapter": "rss_atom",
                "title": "Copy 2",
                "group": "STRASSE",
                "refreshIntervalMinutes": 60,
                "enabled": True,
                "config": {"url": FEED},
            },
            {
                "adapter": "pubmed",
                "title": "",
                "group": "STRASSE",
                "refreshIntervalMinutes": 1440,
                "enabled": True,
                "config": {"query": long_query, "max_results": 10},
            },
        ],
    })
    prev = client.post(f"{ROOT}/import/preview", json={"content": pack}).raise_for_status().json()
    assert prev["items"][0]["group"] == "Straße"
    assert prev["items"][1]["group"] == "Straße"
    assert prev["items"][1]["status"] == "existing"
    assert prev["items"][1]["duplicateOfIndex"] == 0
    assert prev["items"][2]["group"] == "Straße"
    assert len(prev["items"][2]["title"]) <= 500
    assert prev["items"][2]["config"]["query"] == long_query


def test_cors_exposes_export_headers_and_env_ncbi_key_is_blocked(client, monkeypatch):
    env_key = "env-ncbi-secret-9876"
    monkeypatch.setenv("NCBI_API_KEY", env_key)
    with sessions(client).begin() as db:
        db.add_all([
            FeedSubscription(
                id="feed_safe_rss",
                adapter="rss_atom",
                title="Safe Feed",
                category="articles",
                refresh_interval_minutes=60,
                enabled=True,
                config_json=json.dumps({"url": FEED}),
                config_fingerprint=_fingerprint("rss_atom", {"url": FEED}),
            ),
            FeedSubscription(
                id="feed_env_ncbi_rss",
                adapter="rss_atom",
                title="Private Key Feed",
                category="articles",
                refresh_interval_minutes=60,
                enabled=True,
                config_json=json.dumps({"url": f"https://priv.example.org/rss?key={env_key}"}),
                config_fingerprint=_fingerprint(
                    "rss_atom", {"url": f"https://priv.example.org/rss?key={env_key}"}
                ),
            ),
        ])

    headers = {"Origin": "http://tauri.localhost"}
    pack_res = client.get(f"{ROOT}/pack/export", headers=headers)
    assert pack_res.status_code == 200
    exposed = pack_res.headers.get("access-control-expose-headers", "").lower()
    assert "x-gunther-export-omitted" in exposed
    assert "x-gunther-export-redacted" in exposed
    assert env_key not in pack_res.text
    assert int(pack_res.headers["x-gunther-export-omitted"]) == 1
    assert len(pack_res.json()["subscriptions"]) == 1

    opml_res = client.get(f"{ROOT}/opml/export", headers=headers)
    assert opml_res.status_code == 200
    opml_exposed = opml_res.headers.get("access-control-expose-headers", "").lower()
    assert "x-gunther-export-omitted" in opml_exposed
    assert "x-gunther-export-redacted" in opml_exposed
    assert env_key not in opml_res.text
    assert int(opml_res.headers["x-gunther-export-omitted"]) == 1


def test_subset_commit_uses_full_draft_canonical_group_and_opml_leading_ws(client):
    pack = json.dumps({
        "format": "gunther.feeds.pack",
        "schemaVersion": 1,
        "groups": [],
        "subscriptions": [
            {
                "adapter": "rss_atom",
                "title": "First",
                "group": "Straße",
                "refreshIntervalMinutes": 60,
                "enabled": True,
                "config": {"url": FEED},
            },
            {
                "adapter": "rss_atom",
                "title": "Second",
                "group": "STRASSE",
                "refreshIntervalMinutes": 60,
                "enabled": True,
                "config": {"url": "https://second.example.org/feed.xml"},
            },
        ],
    })
    prev = client.post(f"{ROOT}/import/preview", json={"content": pack}).raise_for_status().json()
    assert [item["group"] for item in prev["items"]] == ["Straße", "Straße"]

    # Committing ONLY index 1 ("STRASSE") must still create the previewed "Straße" group.
    done = client.post(
        f"{ROOT}/import", json={"content": pack, "selectedIndices": [1]},
    ).raise_for_status().json()
    assert done["added"] == 1
    assert done["items"][0]["group"] == "Straße"
    with sessions(client)() as db:
        groups = db.scalars(select(FeedGroup)).all()
        assert [g.name for g in groups] == ["Straße"]

    # Legacy OPML accepts leading whitespace before <?xml declaration.
    ws_opml = (
        '  \n\t<?xml version="1.0" encoding="utf-8"?>'
        '<opml version="2.0"><body>'
        '<outline text="WS Feed" type="rss" xmlUrl="https://ws.example.org/rss.xml"/>'
        "</body></opml>"
    )
    imported = client.post(
        f"{ROOT}/opml/import", json={"xml": ws_opml},
    ).raise_for_status().json()
    assert imported["added"] == 1
