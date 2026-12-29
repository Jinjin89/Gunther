"""Tests for the portable Gunther Feeds Pack (v1) and OPML codec."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from gunther import feed_adapters, feed_pack
from gunther.feed_pack import (
    CONCRETE_ADAPTERS,
    MAX_PACK_BYTES,
    MAX_PACK_GROUPS,
    MAX_PACK_SUBSCRIPTIONS,
    PACK_FORMAT,
    PACK_SCHEMA_VERSION,
    VALID_CATEGORIES,
    VALID_DOMAINS,
    VALID_READER_POLICIES,
    PackFormatError,
    PackTooLargeError,
    build_opml_export,
    build_pack_export,
    build_pack_payload,
    contains_blocked_secret,
    decode_import_content,
    export_opml,
    parse_opml,
    project_portable_config,
)

ALL_12_SAMPLES = [
    ("rss_atom", {"url": "https://example.com/feed.xml"}),
    ("page_links", {"url": "https://example.com/posts"}),
    ("sitemap", {"url": "https://example.com/sitemap.xml", "prefix": "/blog"}),
    ("rsshub", {"route": "/github/trending/daily"}),
    ("arxiv", {"categories": ["q-fin", "cs.AI"], "query": ""}),
    ("pubmed", {"query": "randomized trial", "max_results": 10}),
    ("web_watch", {"query": "factor investing", "topic": "news", "domains": ["example.com"]}),
    ("europe_pmc", {"query": "cardiology", "open_access_only": True, "max_results": 10}),
    (
        "openalex",
        {"query": "transformers", "open_access_only": False, "max_results": 10, "sort_by": "date"},
    ),
    ("sec_edgar", {"cik": "0000320193", "forms": ["10-K"], "max_results": 10}),
    ("google_news", {"mode": "search", "query": "central bank", "edition": "en-US"}),
    ("trending", {"source": "hacker_news"}),
]


def _make_sub(
    adapter: str,
    config: dict,
    *,
    title: str = "Sample",
    group_id: str | None = "g1",
    group_name: str | None = None,
    category: str | None = "articles",
    domain: str | None = None,
    catalog_id: str | None = None,
    reader_policy: str = "manual",
    refresh_interval_minutes: int = 240,
    enabled: bool = True,
):
    return SimpleNamespace(
        id="sub_internal_id",
        adapter=adapter,
        title=title,
        group_id=group_id,
        group_name=group_name,
        knowledge_base_id="kb_private",
        config_fingerprint="fp_internal",
        category=category,
        domain=domain,
        catalog_id=catalog_id,
        reader_policy=reader_policy,
        refresh_interval_minutes=refresh_interval_minutes,
        enabled=enabled,
        config=config,
        etag="etag-secret",
        last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
        last_error="boom",
        last_status="error",
        site_url="https://example.com",
        final_url="https://example.com/final",
        unread_count=42,
    )


def test_concrete_adapters_match_registry_minus_auto() -> None:
    from typing import get_args

    from gunther.schemas import FeedCategory, FeedDomain, FeedReaderPolicy

    assert set(feed_adapters.ADAPTERS) - {"auto"} == CONCRETE_ADAPTERS
    assert {adapter for adapter, _ in ALL_12_SAMPLES} == CONCRETE_ADAPTERS
    assert not hasattr(feed_adapters, "parse_opml")
    assert not hasattr(feed_adapters, "export_opml")
    assert frozenset(get_args(FeedCategory)) == VALID_CATEGORIES
    assert frozenset(get_args(FeedDomain)) == VALID_DOMAINS
    assert frozenset(get_args(FeedReaderPolicy)) == VALID_READER_POLICIES


@pytest.mark.parametrize(("adapter", "raw_config"), ALL_12_SAMPLES)
def test_all_12_adapters_round_trip_cleanly(adapter: str, raw_config: dict) -> None:
    group = SimpleNamespace(id="g1", name="Research", focus="Deep reading")
    noisy_config = {
        **raw_config,
        "_previous_final_url": "https://old.example.com/private",
        "_custom_internal": "drop-me",
        "bridgeOrigin": "https://bridge.internal.example/rsshub",
    }
    sub = _make_sub(adapter, noisy_config, title=f"{adapter} feed")
    payload = build_pack_payload([sub], [group])
    assert payload["format"] == PACK_FORMAT
    assert payload["schemaVersion"] == PACK_SCHEMA_VERSION
    assert "exportedAt" not in payload
    assert payload["groups"] == [{"name": "Research", "focus": "Deep reading"}]
    (exported,) = payload["subscriptions"]
    assert set(exported) == {
        "adapter",
        "title",
        "group",
        "category",
        "domain",
        "catalogId",
        "readerPolicy",
        "refreshIntervalMinutes",
        "enabled",
        "config",
    }
    assert "_previous_final_url" not in exported["config"]
    assert "_custom_internal" not in exported["config"]
    assert "bridgeOrigin" not in exported["config"]
    if adapter == "rsshub":
        assert list(exported["config"]) == ["route"]

    draft = decode_import_content(json.dumps(payload, ensure_ascii=False))
    assert draft.format == PACK_FORMAT
    assert len(draft.groups) == 1 and draft.groups[0].name == "Research"
    assert len(draft.entries) == 1
    entry = draft.entries[0]
    assert entry.parse_error is None
    assert entry.adapter == adapter
    assert entry.config == exported["config"]


def test_rsshub_rejects_url_fallback_and_strips_bridge_origin() -> None:
    with pytest.raises(ValueError, match="relative 'route'"):
        project_portable_config("rsshub", {"url": "https://bridge.example/rsshub/a/b"})
    projected = project_portable_config(
        "rsshub",
        {
            "route": "/github/trending/daily",
            "bridgeOrigin": "https://bridge.example/rsshub",
            "_previous_final_url": "https://old.example",
        },
    )
    assert projected == {"route": "github/trending/daily"}


def test_auto_adapter_and_conflicting_aliases_rejected() -> None:
    with pytest.raises(ValueError):
        project_portable_config("auto", {"url": "https://example.com"})
    with pytest.raises(ValueError, match="Conflicting config fields"):
        project_portable_config("pubmed", {"query": "ai", "maxResults": 5, "max_results": 10})


def test_blocked_secret_key_and_bridge_url_never_leak_in_pack_or_opml() -> None:
    secret_key = "super-secret-bridge-key-999"
    bridge_url = "https://my-bridge.example.com/rsshub"
    assert contains_blocked_secret(
        f"https://example.com/?k={secret_key}", blocked_keys=[secret_key]
    )
    assert contains_blocked_secret(
        "https://my-bridge.example.com/rsshub/github/trending",
        blocked_bridge_url=bridge_url,
    )
    assert not contains_blocked_secret(
        "https://my-bridge.example.com/rsshub2/public",
        blocked_bridge_url=bridge_url,
    )

    group_ok = SimpleNamespace(id="g1", name="Public", focus=f"Contains {secret_key}")
    sub_ok = _make_sub("rss_atom", {"url": "https://example.com/clean.xml"}, title="Clean")
    sub_secret = _make_sub(
        "rss_atom",
        {"url": f"https://example.com/feed.xml?key={secret_key}"},
        title="Leaky key",
    )
    sub_bridge = _make_sub(
        "rss_atom",
        {"url": "https://my-bridge.example.com/rsshub/secret/route"},
        title="Leaky bridge",
    )

    warnings: list[str] = []
    pack = build_pack_payload(
        [sub_ok, sub_secret, sub_bridge],
        [group_ok],
        blocked_keys=[secret_key],
        blocked_bridge_url=bridge_url,
        warnings=warnings,
    )
    text = json.dumps(pack)
    assert secret_key not in text
    assert bridge_url not in text
    assert [s["title"] for s in pack["subscriptions"]] == ["Clean"]
    assert pack["groups"] == [{"name": "Public", "focus": None}]
    assert all(secret_key not in w and bridge_url not in w for w in warnings)

    opml = export_opml(
        [sub_ok, sub_secret, sub_bridge],
        [group_ok],
        blocked_keys=[secret_key],
        blocked_bridge_url=bridge_url,
    )
    assert secret_key not in opml
    assert bridge_url not in opml
    parsed = parse_opml(opml)
    assert parsed == [
        {"title": "Clean", "url": "https://example.com/clean.xml", "group_name": "Public"}
    ]


def test_format_detection_bom_and_broken_json_never_falls_back_to_xml() -> None:
    pack = build_pack_payload(
        [_make_sub("rss_atom", {"url": "https://example.com/a.xml"}, group_id=None)],
        [],
    )
    draft = decode_import_content("\ufeff  " + json.dumps(pack))
    assert draft.format == PACK_FORMAT and len(draft.entries) == 1

    with pytest.raises(PackFormatError):
        decode_import_content("{broken json")

    opml = export_opml(
        [_make_sub("rss_atom", {"url": "https://example.com/a.xml"}, title="A", group_id=None)]
    )
    opml_draft = decode_import_content("\ufeff" + opml)
    assert opml_draft.format == "opml"
    assert opml_draft.entries[0].refresh_interval_minutes == 0


def test_strict_json_guards_and_limits() -> None:
    # Duplicate object keys
    with pytest.raises(PackFormatError, match="duplicate"):
        decode_import_content(
            '{"format":"gunther.feeds.pack","format":"gunther.feeds.pack","schemaVersion":1,"subscriptions":[]}'
        )
    # NaN / non-finite
    with pytest.raises(PackFormatError, match="non-finite"):
        decode_import_content(
            '{"format":"gunther.feeds.pack","schemaVersion":1,"subscriptions":[],"extra":NaN}'
        )
    # Bool schemaVersion rejected
    with pytest.raises(PackFormatError, match="schemaVersion"):
        decode_import_content(
            '{"format":"gunther.feeds.pack","schemaVersion":true,"subscriptions":[]}'
        )
    # Oversize > 2 MiB -> PackTooLargeError
    with pytest.raises(PackTooLargeError):
        decode_import_content(" " * (MAX_PACK_BYTES + 1))
    # Too many groups
    groups = [{"name": f"G{i}"} for i in range(MAX_PACK_GROUPS + 1)]
    with pytest.raises(PackFormatError, match="groups"):
        decode_import_content(
            json.dumps(
                {"format": PACK_FORMAT, "schemaVersion": 1, "groups": groups, "subscriptions": []}
            )
        )
    # Too many subscriptions
    subs = [
        {"adapter": "rss_atom", "title": f"S{i}", "config": {"url": f"https://example.com/{i}.xml"}}
        for i in range(MAX_PACK_SUBSCRIPTIONS + 1)
    ]
    with pytest.raises(PackFormatError, match="subscriptions"):
        decode_import_content(
            json.dumps({"format": PACK_FORMAT, "schemaVersion": 1, "subscriptions": subs})
        )


def test_per_row_error_isolation_and_group_focus_coalescing() -> None:
    doc = {
        "format": PACK_FORMAT,
        "schemaVersion": 1,
        "groups": [
            {"name": "Alpha", "focus": "Markets"},
            {"name": "ａｌｐｈａ", "focus": "Markets"},
        ],
        "subscriptions": [
            {
                "adapter": "rss_atom",
                "title": "Valid",
                "group": "Alpha",
                "config": {"url": "https://example.com/ok.xml"},
            },
            {"adapter": "auto", "title": "Bad auto", "config": {"url": "https://example.com"}},
            {
                "adapter": "rss_atom",
                "title": "Bad interval",
                "config": {"url": "https://example.com/b.xml"},
                "refreshIntervalMinutes": True,
            },
            {
                "adapter": "rss_atom",
                "title": "Bad enabled",
                "config": {"url": "https://example.com/c.xml"},
                "enabled": "yes",
            },
            {
                "adapter": "arxiv",
                "title": "Second valid",
                "config": {"categories": ["cs.AI"], "query": ""},
                "readerPolicy": "on_open",
                "refreshIntervalMinutes": 60,
                "enabled": False,
            },
        ],
    }
    draft = decode_import_content(json.dumps(doc))
    assert len(draft.groups) == 1
    assert [e.index for e in draft.entries] == [0, 1, 2, 3, 4]
    assert draft.entries[0].parse_error is None
    assert draft.entries[1].parse_error is not None
    assert draft.entries[2].parse_error is not None
    assert draft.entries[3].parse_error is not None
    assert draft.entries[4].parse_error is None
    assert draft.entries[4].enabled is False
    assert draft.entries[4].refresh_interval_minutes == 60
    assert draft.entries[4].reader_policy == "on_open"

    # Conflicting non-empty focus for same normalized group key -> PackFormatError
    conflict = {
        "format": PACK_FORMAT,
        "schemaVersion": 1,
        "groups": [
            {"name": "Alpha", "focus": "One"},
            {"name": "ａｌｐｈａ", "focus": "Two"},
        ],
        "subscriptions": [],
    }
    with pytest.raises(PackFormatError, match="Conflicting focus"):
        decode_import_content(json.dumps(conflict))


def test_feed_pack_import_does_not_hit_circular_import() -> None:
    assert feed_pack.PACK_FORMAT == "gunther.feeds.pack"


def test_mixed_case_bridge_ports_punctuation_and_sibling_mount() -> None:
    bridges = ["https://Bridge.Example.com:443/RssHub", "http://local-bridge.test:80/feed"]
    assert contains_blocked_secret(
        "Check https://bridge.example.com/RssHub/github/trending。",
        blocked_bridge_urls=bridges,
    )
    assert contains_blocked_secret(
        "Mirror: https://bridge.example.com:443/RssHub.",
        blocked_bridge_urls=bridges,
    )
    assert contains_blocked_secret(
        "http://local-bridge.test/feed/a/b",
        blocked_bridge_urls=bridges,
    )
    # Sibling mount and different case/port must NOT match.
    assert not contains_blocked_secret(
        "https://bridge.example.com/RssHub2/public",
        blocked_bridge_urls=bridges,
    )
    assert not contains_blocked_secret(
        "https://bridge.example.com/rsshub/public",
        blocked_bridge_urls=bridges,
    )
    assert not contains_blocked_secret(
        "http://local-bridge.test:8080/feed/a",
        blocked_bridge_urls=bridges,
    )


def test_implicit_group_cap_and_explicit_null_field_rejection() -> None:
    # 101 implicit groups with empty declared groups -> PackFormatError
    subs = [
        {
            "adapter": "rss_atom",
            "title": f"S{i}",
            "group": f"Group {i}",
            "config": {"url": f"https://example.com/{i}.xml"},
        }
        for i in range(MAX_PACK_GROUPS + 1)
    ]
    with pytest.raises(PackFormatError, match="groups"):
        decode_import_content(
            json.dumps(
                {"format": PACK_FORMAT, "schemaVersion": 1, "groups": [], "subscriptions": subs}
            )
        )

    # Explicit null on refreshIntervalMinutes or enabled must be invalid per row.
    doc = {
        "format": PACK_FORMAT,
        "schemaVersion": 1,
        "subscriptions": [
            {
                "adapter": "rss_atom",
                "title": "Null interval",
                "config": {"url": "https://example.com/1.xml"},
                "refreshIntervalMinutes": None,
            },
            {
                "adapter": "rss_atom",
                "title": "Null enabled",
                "config": {"url": "https://example.com/2.xml"},
                "enabled": None,
            },
            {
                "adapter": "rss_atom",
                "title": "Omitted defaults ok",
                "config": {"url": "https://example.com/3.xml"},
            },
        ],
    }
    draft = decode_import_content(json.dumps(doc))
    assert draft.entries[0].parse_error is not None
    assert draft.entries[1].parse_error is not None
    assert draft.entries[2].parse_error is None
    assert draft.entries[2].refresh_interval_minutes == 240
    assert draft.entries[2].enabled is True


def test_export_counts_xml_sanitization_and_structural_limits() -> None:
    # Out-of-bounds refresh interval is omitted (never rewritten to 240).
    bad_refresh = _make_sub(
        "rss_atom",
        {"url": "https://example.com/bad.xml"},
        title="Bad cadence",
        group_id=None,
        refresh_interval_minutes=-5,
    )
    good = _make_sub(
        "rss_atom",
        {"url": "https://example.com/good.xml"},
        title="Good\x00Title",
        group_id=None,
    )
    pack_result = build_pack_export([bad_refresh, good], [])
    assert pack_result.omitted_count == 1
    assert pack_result.redacted_count == 0
    assert len(pack_result.payload["subscriptions"]) == 1

    opml_result = build_opml_export([good], [])
    assert opml_result.redacted_count >= 1
    assert "\x00" not in opml_result.xml
    assert "Good\ufffdTitle" in opml_result.xml

    # 201 OPML feeds -> PackTooLargeError
    too_many = [
        _make_sub(
            "rss_atom",
            {"url": f"https://example.com/{i}.xml"},
            title=f"S{i}",
            group_id=None,
        )
        for i in range(MAX_PACK_SUBSCRIPTIONS + 1)
    ]
    with pytest.raises(PackTooLargeError):
        build_opml_export(too_many, [])

    # > 2 MiB OPML input -> PackTooLargeError
    with pytest.raises(PackTooLargeError):
        parse_opml(" " * (MAX_PACK_BYTES + 1))

    # > 50_000 members on pack export -> PackTooLargeError
    big_sub = _make_sub(
        "arxiv",
        {"categories": ["cs.AI"], "query": ""},
        title="Huge",
        group_id=None,
    )
    # Build a pack whose serialized JSON has > 50_000 members via monkeypatched normalize.
    orig_normalize = feed_adapters.ADAPTERS["arxiv"].normalize
    try:
        feed_adapters.ADAPTERS["arxiv"].normalize = lambda _cfg: {  # type: ignore[method-assign]
            "categories": ["cs.AI"] * 50_001,
            "query": "",
        }
        with pytest.raises(PackTooLargeError, match="members"):
            build_pack_export([big_sub], [])
    finally:
        feed_adapters.ADAPTERS["arxiv"].normalize = orig_normalize  # type: ignore[method-assign]


def test_nested_query_urls_bare_ipv6_and_unclipped_secret_labels() -> None:
    bridge = "http://127.0.0.1:1200/RssHub"
    ipv6_bridge = "http://[::1]"
    secret_key = "k" * 32

    # Literal nested URL inside RSS query parameter blocked in BOTH pack and OPML.
    nested_literal = _make_sub(
        "rss_atom",
        {"url": "https://feeds.example.org/rss?target=http://127.0.0.1:1200/RssHub/topic"},
        title="Nested literal",
        group_id=None,
    )
    # Percent-encoded nested URL blocked in BOTH pack and OPML.
    nested_encoded = _make_sub(
        "rss_atom",
        {
            "url": (
                "https://feeds.example.org/rss?target="
                "http%3A%2F%2F127.0.0.1%3A1200%2FRssHub%2Ftopic"
            )
        },
        title="Nested encoded",
        group_id=None,
    )
    # Bare IPv6 bridge in title blocked cleanly (authority brackets preserved).
    ipv6_title = _make_sub(
        "rss_atom",
        {"url": "https://example.com/clean.xml"},
        title="Mirror http://[::1]",
        group_id=None,
    )
    # 501-char title with 32-char secret spanning the 500-char clip boundary.
    boundary_title = ("a" * 480) + secret_key
    assert len(boundary_title) > 500
    clipped_leak = _make_sub(
        "rss_atom",
        {"url": "https://example.com/other.xml"},
        title=boundary_title,
        group_id=None,
    )

    pack_res = build_pack_export(
        [nested_literal, nested_encoded, ipv6_title, clipped_leak],
        [],
        blocked_keys=[secret_key],
        blocked_bridge_urls=[bridge, ipv6_bridge],
    )
    assert pack_res.omitted_count == 4
    assert pack_res.payload["subscriptions"] == []

    opml_res = build_opml_export(
        [nested_literal, nested_encoded, ipv6_title, clipped_leak],
        [],
        blocked_keys=[secret_key],
        blocked_bridge_urls=[bridge, ipv6_bridge],
    )
    assert opml_res.omitted_count == 4
    assert parse_opml(opml_res.xml) == []

    # Specifically verify single 501-char boundary title reports omitted_count == 1.
    single_res = build_pack_export([clipped_leak], [], blocked_keys=[secret_key])
    assert single_res.omitted_count == 1
    assert single_res.payload["subscriptions"] == []

    # Verify effective_ncbi_api_key helper.
    http = SimpleNamespace(ncbi_api_key="  explicit-key  ")
    assert feed_adapters.effective_ncbi_api_key(http) == "explicit-key"  # type: ignore[arg-type]
