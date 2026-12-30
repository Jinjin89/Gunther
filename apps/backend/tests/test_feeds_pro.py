"""Offline Feeds Pro regressions using the feed API's pinned transport and a local JSON model."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Event
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from test_feeds import (
    ATOM,
    FEED,
    PAPER,
    article,
    edit,
    page,
    pair_reader,
    refresh,
    request,
    response,
    rss,
    sessions,
    subscribe,
    transport,
)
from test_feeds import client as client
from test_web_capture import html_response

from gunther import feeds, usage
from gunther.feed_adapters import MAX_READER_BLOCKS, pmc_fulltext_url
from gunther.feed_translate import (
    ARTICLE_CALL_CHARS,
    ARTICLE_CALL_SEGMENTS,
    CARD_CALL_ITEMS,
    FeedTranslator,
    article_source_digest,
    card_source_digest,
)
from gunther.llm import ModelError
from gunther.models import FeedItem, FeedItemTranslation, utc_now
from gunther.web_capture import WebFetchResponse

ROOT = "/api/feeds"
CARDS = ROOT + "/items/translations"
ENGLISH = "Publisher research reports on the development of scientific methods"
CHINESE = "这是一篇关于金融市场与技术发展趋势的中文研究报告"
TARGET = {"targetLanguage": "zh"}


class Gateway:
    """Return validated replies with visible position markers and no external I/O."""

    def __init__(self):
        self.calls = []
        self.prompts = []
        self.on_call = None

    def for_role(self, role):
        assert role == "analysis"
        return SimpleNamespace(method="offline:translator"), "low"

    def complete_json(self, model, schema, *, system, prompt, effort):
        assert model.method == "offline:translator" and effort == "low"
        assert usage.current()["job"] == "analysis" and usage.current()["detail"] == "translation"
        self.prompts.append(prompt)
        request_data = json.loads(prompt)
        self.calls.append(request_data)
        if "items" in request_data:
            for row in request_data["items"]:
                for key in ("title", "summary"):
                    if row[key]:
                        row[key] = "译 " + row[key]
        else:
            for segment in request_data["segments"]:
                segment["text"] = "译 " + segment["text"]
        if self.on_call:
            self.on_call(request_data)
        return schema.model_validate(request_data), None


@pytest.fixture
def model(client, monkeypatch):
    gateway = Gateway()
    monkeypatch.setattr(client.app.state, "models", gateway)
    return gateway


def listed(client, *, title=ENGLISH, policy="manual", language=None):
    declaration = f"<dc:language>{language}</dc:language>" if language else ""
    transport(client).responses[FEED] = response(
        rss(article(title=title, extra=declaration)), ETag='"initial"',
    )
    sub = subscribe(client, {**request(), "readerPolicy": policy})
    item, = page(client)["items"]
    return sub, item


def translate(client, key, **payload):
    return client.post(f"{ROOT}/items/{key}/translation", json={**TARGET, **payload})


def cached(client, key, scope="article", **params):
    return client.get(
        f"{ROOT}/items/{key}/translation", params={"scope": scope, **TARGET, **params},
    )


def test_bundled_catalog_and_preferences_persist_without_network(client):
    catalog = client.get(ROOT + "/catalog").raise_for_status().json()
    assert catalog["entries"] and not catalog["bridgeConfigured"]
    bridge = ROOT + "/bridge"
    client.put(bridge, json={"url": "http://127.0.0.1:1200"}).raise_for_status()
    assert client.get(ROOT + "/catalog").json()["bridgeConfigured"]
    prefs = ROOT + "/preferences"
    assert client.get(prefs).json() == {
        "readingLanguage": None, "displayMode": "original", "viewMode": "magazine",
    }
    chosen = {"readingLanguage": "zh", "displayMode": "bilingual"}
    expected = {**chosen, "viewMode": "magazine"}
    assert client.put(prefs, json=chosen).raise_for_status().json() == expected
    assert client.get(prefs).json() == expected
    assert client.put(prefs, json={"displayMode": "translated"}).json()["readingLanguage"] == "zh"
    assert client.put(prefs, json={"clearReadingLanguage": True}).json() == {
        "readingLanguage": None, "displayMode": "translated", "viewMode": "magazine",
    }
    assert not transport(client).calls


def test_provenance_language_and_domain_limit_the_stream_before_counting(client):
    catalog = client.get(ROOT + "/catalog").raise_for_status().json()["entries"]
    seed = next(e for e in catalog if e["adapter"] == "rss_atom")
    other = next(e for e in catalog if e["domain"] != seed["domain"])
    endpoint = seed["config"]["url"]
    http = transport(client)
    http.responses[endpoint.partition("?")[0]] = response(rss(
        article("one", title=ENGLISH), article("two", url=PAPER + "/two", title=ENGLISH),
        article("three", url=PAPER + "/three", title=CHINESE),
    ))
    sub = subscribe(client, {
        **request(endpoint), "catalogId": seed["id"], "readerPolicy": "on_open",
    })
    assert sub["catalogId"] == seed["id"] and sub["domain"] == seed["domain"]
    assert sub["language"] == "en" and sub["readerPolicy"] == "on_open"
    http.responses[FEED] = response(rss(
        article("other", url=PAPER + "/other", title=ENGLISH),
    ))
    subscribe(client, {**request(), "domain": other["domain"]})
    first = page(client, language="en", domain=seed["domain"], limit=1)
    assert first["counts"]["all"] == first["counts"]["unread"] == 2
    assert first["nextCursor"] and first["items"][0]["language"] == "en"
    second = page(client, language="en", domain=seed["domain"], limit=1, cursor=first["nextCursor"])
    assert second["counts"] == first["counts"] and not second["nextCursor"]
    assert second["items"][0]["id"] != first["items"][0]["id"]
    translated, = page(client, language="zh", domain=seed["domain"])["items"]
    assert translated["title"] == CHINESE and translated["depth"] == "summary"
    assert not page(client, language="zh", domain=other["domain"])["items"]


@pytest.mark.parametrize("preset", ["unknown", "different_url", "different_adapter"])
def test_custom_source_cannot_claim_preset_provenance(client, preset):
    entries = client.get(ROOT + "/catalog").json()["entries"]
    if preset == "unknown":
        claimed = "removed-catalog-entry"
    else:
        claimed = next(
            row["id"] for row in entries
            if (row["adapter"] == "rss_atom") == (preset == "different_url")
        )
    transport(client).responses[FEED] = response(rss())
    sub = subscribe(client, {**request(), "catalogId": claimed})
    assert sub["catalogId"] is None


def test_card_misses_batch_deduplicate_hydrate_and_invalidate(client, model):
    http = transport(client)
    http.responses[FEED] = response(rss(
        article(title=ENGLISH), article("next", title=ENGLISH, url=PAPER + "/next"),
        article(
            "native", title=CHINESE, url=PAPER + "/native",
            extra="<dc:language>zh</dc:language>",
        ),
    ))
    subscribe(client)
    listing = page(client)
    assert listing["hasModel"] and all(item["translation"] is None for item in listing["items"])
    first, second, native = [item["id"] for item in listing["items"]]
    body = {"itemIds": [first, second, native, first], **TARGET}
    result = client.post(CARDS, json=body).raise_for_status().json()
    assert result["skippedIds"] == [native]
    assert [card["itemId"] for card in result["translations"]] == [first, second]
    assert len(model.calls) == 1 and len(model.calls[0]["items"]) == 2
    assert all(not card["cached"] for card in result["translations"])
    repeat = client.post(CARDS, json=body).raise_for_status().json()
    assert all(card["cached"] for card in repeat["translations"])
    hydrated = page(client, **TARGET)["items"]
    assert [row["translation"] for row in hydrated[:2]] == repeat["translations"]
    assert hydrated[2]["translation"] is None and hydrated[0]["title"] == ENGLISH
    assert cached(client, first, "card").json() == hydrated[0]["translation"]
    assert len(model.calls) == 1
    http.responses[FEED] = response(rss(article(title="Changed publisher title")))
    assert refresh(client)["updated"] == 1
    with sessions(client)() as db:
        assert db.scalar(select(func.count()).select_from(FeedItemTranslation)) == 1
    assert cached(client, first, "card").status_code == 404
    assert page(client, **TARGET)["items"][0]["translation"] is None
    client.post(CARDS, json=body).raise_for_status()
    assert len(model.calls) == 2 and len(model.calls[-1]["items"]) == 1


def test_card_revision_mismatches_are_skipped_before_analysis(client, model):
    _, item = listed(client)
    key = item["id"]
    body = {"itemIds": [key], "expectedDigests": {key: "0" * 64}, **TARGET}
    stale = client.post(CARDS, json=body).raise_for_status().json()
    assert stale == {"skippedIds": [key], "translations": []} and not model.calls
    digest = card_source_digest(item["title"], item["summary"])
    body["expectedDigests"][key] = digest
    card, = client.post(CARDS, json=body).raise_for_status().json()["translations"]
    assert card["sourceDigest"] == digest == cached(client, key, "card").json()["sourceDigest"]


def test_cards_reject_duplicate_output_and_keep_failed_batches_atomic(client, model):
    transport(client).responses[FEED] = response(rss(*(
        article(str(i), url=f"{PAPER}/{i}", title=ENGLISH) for i in range(CARD_CALL_ITEMS + 2)
    )))
    subscribe(client)
    ids = [item["id"] for item in page(client)["items"]]

    def repeat_last(payload):
        if len(model.calls) == 2:
            payload["items"][1] = payload["items"][0]

    model.on_call = repeat_last
    assert client.post(CARDS, json={"itemIds": ids, **TARGET}).status_code == 502
    assert len(model.calls) == 2
    with sessions(client)() as db:
        assert db.scalar(select(func.count()).select_from(FeedItemTranslation)) == 0
    assert not feeds._inflight_translations


def rich_article(client):
    _, original = listed(client, language="en")
    blocks = [
        {"kind": "heading", "text": "Introduction"},
        {"kind": "paragraph", "text": "The total is 5."},
        {"kind": "code", "text": "private_code()"},
        {"kind": "quote", "text": "Published estimate."},
        {"kind": "image", "url": PAPER + "/private", "alt": "Illustration"},
        {"kind": "list", "items": ["Alpha", "", "Beta"]},
        {"kind": "table", "caption": "Comparison", "headers": ["Label", "Time"],
         "rows": [["Count", "5"], ["", "9"]]},
    ]
    with sessions(client).begin() as db:
        item = db.get(FeedItem, original["id"])
        item.extra_json = json.dumps({**json.loads(item.extra_json), "_blocks": blocks})
    return original, blocks


def test_article_alignment_version_and_provenance(client, model):
    item, blocks = rich_article(client)
    key = item["id"]
    assert translate(client, key, expectedVersion="old").status_code == 409
    assert cached(client, key).status_code == 404 and not model.calls
    result = translate(client, key, expectedVersion=item["versionDigest"]).raise_for_status().json()
    assert result["model"] == "offline:translator" and not result["cached"]
    rows = {block["index"]: block for block in result["blocks"]}
    assert list(rows) == [0, 1, 3, 5, 6]
    assert rows[0]["text"] == "译 Introduction" and rows[1]["text"] == "译 The total is 5."
    assert rows[3]["text"] == "译 Published estimate."
    assert rows[5]["items"] == ["译 Alpha", "", "译 Beta"]
    assert rows[6]["caption"] == "译 Comparison" and rows[6]["headers"] == ["译 Label", "译 Time"]
    assert rows[6]["rows"] == [["译 Count", "5"], ["", "9"]]
    assert "private_code" not in json.dumps(model.calls)
    assert "/private" not in json.dumps(model.calls)
    assert cached(client, key).json() == {**result, "cached": True}
    with sessions(client)() as db:
        stored = db.get(FeedItem, key)
        assert stored.title == ENGLISH and json.loads(stored.extra_json)["_blocks"] == blocks
        assert stored.summary == item["summary"] and stored.version_digest == item["versionDigest"]
    assert translate(client, key, targetLanguage="en").status_code == 422
    assert len(model.calls) == 1


def test_digest_and_multichunk_translation_reject_invalid_positions():
    gateway = Gateway()
    translator = FeedTranslator(gateway)
    blocks = [
        {"kind": "paragraph", "text": "x" * ARTICLE_CALL_CHARS},
        {"kind": "paragraph", "text": "Next"},
    ]
    assert article_source_digest(blocks) != article_source_digest(blocks[::-1])
    assert card_source_digest("a", "bc") != card_source_digest("ab", "c")
    assert article_source_digest(blocks) == article_source_digest([
        *blocks, {"kind": "code", "text": "private"},
    ])

    def corrupt_second(payload):
        if len(gateway.calls) == 2:
            payload["segments"][0]["id"] = "missing"

    gateway.on_call = corrupt_second
    with pytest.raises(ModelError):
        translator.translate_article(blocks, "zh")
    assert len(gateway.calls) == 2


def test_table_values_and_identifiers_round_trip_across_bounded_requests():
    gateway = Gateway()
    translator = FeedTranslator(gateway)
    values = ["($1,234.50)", "12.75%", "2025-06-30", "10-K", "CIK123456", "1234-56-789"]
    text = "Sales grew 4.25% to €9,876.00. See 10.1234/abc.12, arXiv:2401.01234v2 and PMID 45678."
    rows = [[label, *values] for label in ["Result"] * (ARTICLE_CALL_SEGMENTS + 1)]
    blocks = [
        {"kind": "paragraph", "text": text},
        {"kind": "table", "rows": rows},
        {"kind": "paragraph", "text": '"\\' * ARTICLE_CALL_CHARS},
    ]
    _, translated, _ = translator.translate_article(blocks, "zh")
    assert translated[0]["text"].endswith(text)
    assert all(row[1:] == values for row in translated[1]["rows"])
    assert len(gateway.prompts) > 2
    for prompt in gateway.prompts:
        payload = json.loads(prompt)
        assert len(payload["segments"]) <= ARTICLE_CALL_SEGMENTS
        assert len(json.dumps(payload, ensure_ascii=False)) <= ARTICLE_CALL_CHARS
        assert not any(value in prompt for value in [*values, "4.25%", "9,876.00", "2401.01234v2"])


@pytest.mark.parametrize("scope", ["card", "article"])
def test_changed_or_duplicated_numeric_placeholders_never_reach_cache(client, model, scope):
    _, item = listed(client, title="Reported growth of 17.38%")
    key = item["id"]

    def corrupt(data):
        if scope == "card":
            data["items"][0]["title"] = "Unverified result"
        else:
            data["segments"][0]["text"] *= 2

    model.on_call = corrupt
    result = (
        client.post(CARDS, json={"itemIds": [key], **TARGET}) if scope == "card"
        else translate(client, key)
    )
    assert result.status_code == 502
    assert "17.38%" not in model.prompts[0] and cached(client, key, scope).status_code == 404


def test_image_only_article_translates_summary_and_preserves_original(client, model):
    _, item = listed(client)
    with sessions(client).begin() as db:
        stored = db.get(FeedItem, item["id"])
        extra = json.loads(stored.extra_json)
        extra["_blocks"] = [{"kind": "image", "url": PAPER + "/cover"}]
        stored.extra_json = json.dumps(extra)
    data = translate(client, item["id"]).raise_for_status().json()
    assert data["summary"] == data["blocks"][0]["text"] == "译 " + item["summary"]
    assert page(client)["items"][0]["summary"] == item["summary"]


def test_heuristic_latin_allows_english_and_explicit_english_skips(client, model):
    _, item = listed(client, title="Les résultats de cette étude sont disponibles")
    key = item["id"]
    assert item["language"] == "en"
    result = client.post(CARDS, json={"itemIds": [key], "targetLanguage": "en"})
    assert result.raise_for_status().json()["translations"][0]["itemId"] == key
    translate(client, key, targetLanguage="en").raise_for_status()
    transport(client).responses[PAPER] = html_response(
        b'<html lang="fr"><main><p>Les auteurs donnent leurs conclusions.</p></main></html>'
    )
    reader = client.post(f"{ROOT}/items/{key}/reader", json={}).raise_for_status().json()
    assert reader["language"] == "other"
    translate(client, key, source="reader", targetLanguage="en").raise_for_status()


def test_extra_subscription_cannot_authorize_fetch_of_another_publishers_link(client):
    owner, item = listed(client)
    http = transport(client)
    other = FEED + "-other"
    http.responses[other] = response(rss(article(title=ENGLISH)))
    alias = subscribe(client, {**request(other), "readerPolicy": "on_open"})
    http.calls.clear()
    shared, = page(client, subscriptionId=alias["id"])["items"]
    assert shared["id"] == item["id"] and not shared["autoReaderEligible"]
    assert shared["autoReaderSubscriptionId"] is None
    client.patch(f"{ROOT}/{owner['id']}", json={"readerPolicy": "on_open"}).raise_for_status()
    shared, = page(client, subscriptionId=alias["id"])["items"]
    assert shared["autoReaderEligible"] and shared["autoReaderSubscriptionId"] == owner["id"]
    path = f"{ROOT}/items/{item['id']}/reader"
    automatic = {"mode": "on_open", "subscriptionId": alias["id"]}
    assert client.post(path, json=automatic).status_code == 404
    with sessions(client).begin() as db:
        stored = db.get(FeedItem, item["id"])
        extra = json.loads(stored.extra_json)
        extra.pop("_url_owner")
        stored.extra_json = json.dumps(extra)
    assert client.post(path, json=automatic).status_code == 404 and not http.calls


def test_concurrent_reader_cold_misses_share_one_download_and_bind_translation(
    client, model, monkeypatch,
):
    _, item = listed(client, policy="on_open")
    assert item["autoReaderEligible"]
    http = transport(client)
    key = item["id"]
    path = f"{ROOT}/items/{key}/reader"
    entered, joined = Event(), Event()
    claim = feeds._claim_reader

    @contextmanager
    def observe(*args):
        assert args[0][0] == id(sessions(client))
        with claim(*args) as (future, owned):
            if not owned:
                joined.set()
            yield future, owned

    def download(*args, **kwargs):
        entered.set()
        assert joined.wait(5)
        return html_response(b'<html lang="en"><main><p>New results in detail.</p></main></html>')

    monkeypatch.setattr(feeds, "_claim_reader", observe)
    monkeypatch.setattr(http, "fetch", download)
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(client.post, path, json={})
        assert entered.wait(5)
        reader = client.post(path, json={}).raise_for_status().json()
        assert active.result().raise_for_status().json() == reader
    assert not feeds._inflight_readers
    digest = reader["contentDigest"]
    assert len(digest) == 64
    assert client.post(path, json={"mode": "cache_only"}).json()["contentDigest"] == digest
    assert translate(client, key, source="reader", targetLanguage="en").status_code == 422
    result = translate(client, key, source="reader", expectedContentDigest=digest)
    assert result.raise_for_status().json()["sourceDigest"] == digest
    with sessions(client).begin() as db:
        stored = db.get(FeedItem, key)
        extra = json.loads(stored.extra_json)
        extra["_reader"]["title"] += " (updated)"
        stored.extra_json = json.dumps(extra)
    stale = translate(client, key, source="reader", expectedContentDigest=digest)
    assert stale.status_code == 409 and len(model.calls) == 1


def test_article_requires_analysis_and_checks_for_a_concurrent_edit(client, model, monkeypatch):
    _, item = listed(client)
    key = item["id"]
    monkeypatch.setattr(client.app.state, "models", None)
    assert not page(client)["hasModel"]
    assert translate(client, key).status_code == 409
    assert client.post(CARDS, json={"itemIds": [key], **TARGET}).status_code == 409
    monkeypatch.setattr(client.app.state, "models", model)

    def revise(_):
        with sessions(client).begin() as db:
            current = db.get(FeedItem, key)
            current.version_digest = "revised"
            current.title = "An updated report on the original analysis."

    model.on_call = revise
    assert translate(client, key).status_code == 409
    assert cached(client, key).status_code == 404
    assert not feeds._inflight_translations


def test_concurrent_article_translations_share_one_call(client, model, monkeypatch):
    _, item = listed(client)
    entered, joined = Event(), Event()
    claim = feeds._claim_translations

    def wait_for_peer(_):
        entered.set()
        assert joined.wait(5)

    @contextmanager
    def observe(*args):
        assert args[0] == id(sessions(client))
        with claim(*args) as (pending, owned):
            if not owned:
                joined.set()
            yield pending, owned

    model.on_call = wait_for_peer
    monkeypatch.setattr(feeds, "_claim_translations", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(translate, client, item["id"])
        assert entered.wait(5)
        concurrent = translate(client, item["id"]).raise_for_status().json()
        assert active.result().raise_for_status().json() == concurrent
    assert len(model.calls) == 1 and not feeds._inflight_translations


def test_cleanup_clears_translation_cache_with_content(client, model):
    sub, item = listed(client)
    key = item["id"]
    client.post(CARDS, json={"itemIds": [key], **TARGET}).raise_for_status()
    translate(client, key).raise_for_status()
    edit(client, [key], bookmarked=True)
    client.delete(ROOT + "/" + sub["id"]).raise_for_status()
    with sessions(client)() as db:
        assert db.scalar(select(func.count()).select_from(FeedItemTranslation)) == 2
    edit(client, [key], bookmarked=False)
    with sessions(client)() as db:
        assert db.scalar(select(func.count()).select_from(FeedItemTranslation)) == 0


def test_dismissal_compacts_translations_on_unchanged_poll(client, model):
    sub, item = listed(client)
    key = item["id"]
    client.post(CARDS, json={"itemIds": [key], **TARGET}).raise_for_status()
    translate(client, key).raise_for_status()
    edit(client, [key], state="dismissed")
    with sessions(client).begin() as db:
        db.get(FeedItem, key).first_seen_at = utc_now() - timedelta(days=8)
    transport(client).responses[FEED] = WebFetchResponse(304, {}, b"")
    assert refresh(client, subscriptionId=sub["id"])["unchanged"] == 1
    with sessions(client)() as db:
        assert db.scalar(select(func.count()).select_from(FeedItemTranslation)) == 0
    assert cached(client, key, "card").status_code == 404

    edit(client, [key], bookmarked=True)
    http = transport(client)
    http.responses[FEED] = response(rss(article()))
    refresh(client, subscriptionId=sub["id"])
    assert "If-None-Match" not in http.calls[-1][2]
    with sessions(client)() as db:
        restored = db.get(FeedItem, key)
        assert restored.summary == item["summary"] and restored.bookmarked
        assert "_compacted" not in json.loads(restored.extra_json)


def test_cache_clear_rejects_late_reader_and_translation_even_for_identical_content(
    client, model, monkeypatch,
):
    _, item = listed(client)
    key = item["id"]
    path = f"{ROOT}/items/{key}/reader"

    def clear_cache():
        with sessions(client).begin() as db:
            feeds._drop_orphans(db, [key], clear_reader=True)

    def fetch(*args, **kwargs):
        clear_cache()
        return html_response(b"<html><main><p>Previously requested text.</p></main></html>")

    monkeypatch.setattr(transport(client), "fetch", fetch)
    assert client.post(path, json={}).status_code == 409
    assert client.post(path, json={"mode": "cache_only"}).status_code == 404
    model.on_call = lambda _: clear_cache()
    assert translate(client, key).status_code == 409
    assert client.post(CARDS, json={"itemIds": [key], **TARGET}).status_code == 409
    with sessions(client)() as db:
        current = db.get(FeedItem, key)
        assert current.version_digest == item["versionDigest"]
        assert json.loads(current.extra_json)["_cache_gen"] == 3
        assert db.scalar(select(func.count()).select_from(FeedItemTranslation)) == 0
    assert not feeds._inflight_readers and not feeds._inflight_translations


def test_expiry_clears_article_cache_but_keeps_shared_card(client, model):
    sub, item = listed(client)
    other = FEED + "-shared"
    http = transport(client)
    http.responses[other] = response(rss(article(title=ENGLISH)))
    subscribe(client, request(other))
    key = item["id"]
    client.post(CARDS, json={"itemIds": [key], **TARGET}).raise_for_status()
    translate(client, key).raise_for_status()
    edit(client, [key], state="read")
    with sessions(client).begin() as db:
        for entry in db.scalars(select(feeds.Entry).where(
            feeds.Entry.subscription_id == sub["id"],
        )):
            entry.absent_since = utc_now() - feeds.ABSENT_RETENTION
    http.responses[FEED] = WebFetchResponse(304, {}, b"")
    assert refresh(client, subscriptionId=sub["id"])["unchanged"] == 1
    assert cached(client, key, "card").json()["cached"]
    assert cached(client, key).status_code == 404
    assert len(model.calls) == 2


def test_inline_only_images_are_opt_in_and_scoped_to_the_item(client, monkeypatch):
    _, item = listed(client)
    key = item["id"]
    inline = PAPER + "/illustration"
    with sessions(client).begin() as db:
        stored = db.get(FeedItem, key)
        extra = json.loads(stored.extra_json)
        extra["_blocks"] = [{"kind": "image", "url": inline}]
        stored.extra_json = json.dumps(extra)
    retrievals = []

    def fetch(url, http):
        retrievals.append(url)
        return b"image", "image/png"

    monkeypatch.setattr(feeds.feed_adapters, "fetch_public_image", fetch)
    assert page(client)["items"][0]["blocks"][0]["url"] == inline
    path = f"{ROOT}/items/{key}/image"
    assert client.post(path, json={"url": PAPER + "/elsewhere"}).status_code == 404
    assert not retrievals
    assert client.post(path, json={"url": inline}).content == b"image"
    assert retrievals == [inline]


def test_reader_honors_subscription_policy_cache_and_version(client):
    http = transport(client)
    sub, item = listed(client)
    path = f"{ROOT}/items/{item['id']}/reader"
    http.calls.clear()
    assert client.post(path, json={"mode": "cache_only"}).status_code == 404
    auto = {"mode": "on_open", "subscriptionId": sub["id"]}
    assert client.post(path, json=auto).status_code == 404
    client.patch(f"{ROOT}/{sub['id']}", json={"readerPolicy": "on_open"}).raise_for_status()
    assert client.post(path, json={**auto, "subscriptionId": "different"}).status_code == 404
    assert client.post(path, json={"mode": "on_open"}).status_code == 404
    with sessions(client).begin() as db:
        db.get(FeedItem, item["id"]).depth = "abstract"
    assert client.post(path, json=auto).status_code == 404
    assert not http.calls
    with sessions(client).begin() as db:
        db.get(FeedItem, item["id"]).depth = "summary"
    paragraphs = b"<p>Article paragraph with enough letters to identify its language.</p>"
    http.responses[PAPER] = html_response(
        b"<html><main>" + paragraphs * (MAX_READER_BLOCKS + 1) + b"</main></html>"
    )
    data = client.post(path, json=auto).raise_for_status().json()
    assert data["sourceKind"] == "web" and data["language"] == "en"
    assert len(data["blocks"]) == MAX_READER_BLOCKS and data["truncated"]
    assert client.post(path, json={"mode": "cache_only"}).json()["cached"]
    assert [c[0] for c in http.calls] == [PAPER]


def test_arxiv_versioned_reader_and_unavailable_html(client, model):
    http = transport(client)
    http.responses[FEED] = response(ATOM)
    subscribe(client)
    item = next(row for row in page(client)["items"] if row["title"] == "First")
    assert item["readerCapability"] == "arxiv_html"
    url = "https://arxiv.org/html/2401.01234v2"
    http.responses[url] = WebFetchResponse(404, {}, b"")
    path = f"{ROOT}/items/{item['id']}"
    failed = client.post(path + "/reader", json={})
    assert failed.status_code == 422 and "PDF" in failed.json()["detail"]
    http.responses[url] = html_response(
        b"<html><main><h1>Methods</h1><p>We estimated the effect of the intervention.</p>"
        b"</main></html>"
    )
    assert cached(client, item["id"], source="reader").status_code == 404
    assert len(http.calls) == 2
    result = translate(client, item["id"], source="reader").raise_for_status().json()
    assert result["blocks"][0]["text"] == "译 Methods"
    assert cached(client, item["id"], source="reader").json()["cached"]
    assert cached(client, item["id"], source="feed").status_code == 404
    reader = client.post(path + "/reader", json={"mode": "cache_only"}).json()
    assert reader["sourceKind"] == "arxiv_html" and reader["finalUrl"] == url
    assert len(http.calls) == 3


@pytest.mark.parametrize("route", [
    "/abs/2401.01234v2", "/html/2401.01235v2", "/html/2401.01234v3",
])
def test_arxiv_rejects_wrong_route_work_and_version(client, route):
    http = transport(client)
    http.responses[FEED] = response(ATOM)
    subscribe(client)
    entry = next(row for row in page(client)["items"] if row["title"] == "First")
    requested = "https://arxiv.org/html/2401.01234v2"
    redirect = "https://arxiv.org" + route
    http.responses[requested] = WebFetchResponse(302, {"Location": redirect}, b"")
    http.responses[redirect] = html_response(
        b"<html><main><p>Readable text from an unexpected destination.</p></main></html>"
    )
    path = f"{ROOT}/items/{entry['id']}/reader"
    assert client.post(path, json={}).status_code == 422
    assert client.post(path, json={"mode": "cache_only"}).status_code == 404


@pytest.mark.parametrize("failure,status", [
    ("wrong_id", 422), ("missing_id", 422), ("abstract_only", 200), (429, 429), (500, 502),
])
def test_pmc_rejects_unverified_xml_and_propagates_temporary_failures(client, failure, status):
    http = transport(client)
    _, item = listed(client)
    with sessions(client).begin() as db:
        db.get(FeedItem, item["id"]).identifiers_json = '["pmcid:PMC42"]'
    xml = pmc_fulltext_url(["pmcid:PMC42"], {})
    if isinstance(failure, int):
        http.responses[xml] = WebFetchResponse(failure, {}, b"")
    else:
        number = "43" if failure == "wrong_id" else "42"
        identity = f'<article-id pub-id-type="pmc">{number}</article-id>'
        if failure == "missing_id":
            identity = ""
        body = "" if failure == "abstract_only" else "<body><p>Results in detail.</p></body>"
        http.responses[xml] = response(
            f"<article><front><article-meta>{identity}<abstract><p>Abstract.</p></abstract>"
            f"</article-meta></front>{body}</article>"
        )
        if failure == "abstract_only":
            http.responses[PAPER] = html_response(
                b"<html><main><p>Landing page fallback.</p></main></html>"
            )
    path = f"{ROOT}/items/{item['id']}/reader"
    reply = client.post(path, json={})
    assert reply.status_code == status
    if failure == "abstract_only":
        assert reply.json()["sourceKind"] == "web"
        assert [call[0] for call in http.calls] == [FEED, xml, PAPER]
    else:
        assert client.post(path, json={"mode": "cache_only"}).status_code == 404
        assert [call[0] for call in http.calls] == [FEED, xml]


@pytest.mark.parametrize("available", [True, False])
def test_pmc_reader_prefers_jats_and_falls_back_to_the_landing_page(client, available):
    http = transport(client)
    _, item = listed(client)
    with sessions(client).begin() as db:
        db.get(FeedItem, item["id"]).identifiers_json = '["pmcid:PMC42"]'
    xml = pmc_fulltext_url(["pmcid:PMC42"], {})
    http.responses[xml] = response("""<article xml:lang="fr"><front><article-meta>
        <article-id pub-id-type="pmc">42</article-id>
        <title-group><article-title>Full report</article-title></title-group>
        <contrib-group><contrib><name><surname>Li</surname></name></contrib></contrib-group>
        </article-meta></front><body><p>Detailed study results.</p></body></article>""")
    if not available:
        http.responses[xml] = WebFetchResponse(404, {}, b"")
        http.responses[PAPER] = html_response(b"<html><main><p>Landing page.</p></main></html>")
    assert page(client)["items"][0]["readerCapability"] == "pmc_jats"
    data = client.post(f"{ROOT}/items/{item['id']}/reader", json={}).raise_for_status().json()
    assert data["sourceKind"] == ("pmc_jats" if available else "web")
    if available:
        assert data["title"] == "Full report" and data["byline"] == "Li"
        assert data["language"] == "other"
    assert [call[0] for call in http.calls] == [FEED, xml] + ([] if available else [PAPER])


def test_cross_stream_polling_urls_are_filtered_before_paging_and_analysis(client, model):
    http = transport(client)
    requested = FEED + "-private?token=original"
    prior = FEED + "-earlier?token=previous"
    final = FEED + "-current?token=current"
    http.responses[FEED] = response(rss(
        article(title=ENGLISH),
        article("landing", url=PAPER + "/landing", title="Hidden link"),
        article("canonical", url=PAPER + "/canonical", title="Hidden canonical"),
    ))
    public = subscribe(client)
    http.responses[FEED + "-private"] = WebFetchResponse(302, {"Location": prior}, b"")
    http.responses[FEED + "-earlier"] = response(rss(article("own", url=PAPER + "/own")))
    private = subscribe(client, request(requested))
    http.responses[FEED + "-earlier"] = WebFetchResponse(302, {"Location": final}, b"")
    http.responses[FEED + "-current"] = response(rss(article("own", url=PAPER + "/own")))
    refresh(client, subscriptionId=private["id"])
    assert page(client, subscriptionId=public["id"])["counts"]["all"] == 3
    with sessions(client).begin() as db:
        articles = {row.url: row for row in db.scalars(select(FeedItem))}
        articles[PAPER + "/landing"].url = final + "#entry"
        articles[PAPER + "/canonical"].canonical_url = requested
        stored = articles[PAPER]
        key = stored.id
        stored.pdf_url = prior + "#pdf"
        stored.summary = f"See {requested} and {final}"
        extra = json.loads(stored.extra_json)
        extra["_blocks"] = [
            {"kind": "paragraph", "text": "Read " + prior,
             "links": [{"text": "Read", "url": final}],
             "runs": [{"start": 0, "end": 4, "href": requested}]},
            {"kind": "image", "url": prior},
        ]
        extra["_images"] = [{"kind": "image", "url": final}]
        extra["_media"] = [{"kind": "audio", "url": requested}]
        stored.extra_json = json.dumps(extra)
    client.post(CARDS, json={"itemIds": [key], **TARGET}).raise_for_status()
    translate(client, key).raise_for_status()
    assert "token=" not in "".join(model.prompts)
    with sessions(client).begin() as db:
        assert prior in db.get(FeedItem, key).extra_json
        assert requested in db.get(FeedItem, key).summary
        for record in db.scalars(select(FeedItemTranslation)):
            record.body_json = json.dumps({**json.loads(record.body_json), "title": final})
    assert final in cached(client, key, "card").text
    pair_reader(client)
    visible = page(client, subscriptionId=public["id"], limit=1, **TARGET)
    assert visible["counts"]["all"] == 1 and not visible["nextCursor"]
    assert not page(client, q="Hidden")["items"]
    assert "token=" not in json.dumps(visible)
    safe, = visible["items"]
    assert safe["id"] == key and safe["pdfUrl"] is None
    assert safe["images"] == safe["media"] == []
    block, = safe["blocks"]
    assert not block["links"] and not block["runs"]
    assert safe["translation"]["cached"]
    for scope in ("card", "article"):
        assert "token=" not in cached(client, key, scope).raise_for_status().text


def test_paired_device_can_read_cached_translation_but_cannot_request_one(client, model):
    _, item = listed(client)
    key = item["id"]
    client.post(CARDS, json={"itemIds": [key], **TARGET}).raise_for_status()
    calls = len(model.calls)
    pair_reader(client)
    assert client.get(ROOT + "/catalog").status_code == 403
    assert client.get(ROOT + "/preferences").status_code == 200
    assert client.put(ROOT + "/preferences", json={"readingLanguage": "en"}).status_code == 403
    assert client.post(CARDS, json={"itemIds": [key], **TARGET}).status_code == 403
    assert translate(client, key).status_code == 403
    assert cached(client, key, "card").json()["cached"]
    assert cached(client, key, "article", source="reader").status_code == 404
    listing, = page(client, **TARGET)["items"]
    assert listing["translation"]["cached"] and listing["sources"][0]["title"] == "Rss Atom"
    assert len(model.calls) == calls and len(transport(client).calls) == 1


def test_han_script_hint_does_not_suppress_translation_without_explicit_language():
    hinted = feeds._TranslationSource(
        item_id="i1", version="v1", digest="d1",
        language="zh", title="中文", generation=0, explicit=False,
    )
    confirmed = feeds._TranslationSource(
        item_id="i2", version="v1", digest="d2",
        language="zh", title="中文", generation=0, explicit=True,
    )
    assert hinted.already_in("zh") is False
    assert confirmed.already_in("zh") is True


def test_protected_spans_share_scanner_and_preserve_chinese_and_currency():
    from gunther import feed_translate as ft

    protected, values = ft._protect("详见 https://example.com/a，花费 ₹500 与 `foo_bar`。")
    assert values == ["https://example.com/a", "₹500", "`foo_bar`"]
    assert protected == "详见 ⟦N0⟧，花费 ⟦N1⟧ 与 ⟦N2⟧。"

    for value_cell in ("₹500", "$1,234.56M", "(−3.2%)", "PMID:12345", "2025-01-01"):
        cell_protected, _ = ft._protect(value_cell)
        assert not ft._has_translatable_text(cell_protected), value_cell
    for text_cell in ("Revenue ($M)", "营收", "See `x`"):
        cell_protected, _ = ft._protect(text_cell)
        assert ft._has_translatable_text(cell_protected), text_cell

    prompt = ft._system("zh")
    for banned in ("financial", "LaTeX", "ticker"):
        assert banned.lower() not in prompt.lower()

    # Unicode path, IDN host, balanced parens, and adjacent Chinese punctuation.
    uni_protected, uni_values = ft._protect(
        "参考 https://example.org/研究报告，结论；见 https://例え.jp/パス_(a)。"
    )
    assert uni_values == ["https://example.org/研究报告", "https://例え.jp/パス_(a)"]
    assert uni_protected == "参考 ⟦N0⟧，结论；见 ⟦N1⟧。"
    assert "研究报告" not in ft.strip_bounded_urls("参考 https://example.org/研究报告，结论")
    assert "结论" in ft.strip_bounded_urls("参考 https://example.org/研究报告，结论")


def test_confirmed_language_is_exposed_only_for_explicit_declarations(client):
    _, inferred = listed(client, title=ENGLISH, language=None)
    assert inferred["language"] == "en"
    assert inferred["confirmedLanguage"] is None

    explicit_feed = PAPER + "/explicit.xml"
    http = transport(client)
    http.responses[explicit_feed] = response(rss(
        article(
            "explicit", url=PAPER + "/explicit", title=ENGLISH,
            extra="<dc:language>en</dc:language>",
        ),
    ))
    subscribe(client, {**request(explicit_feed)})
    items = page(client)["items"]
    explicit = next(i for i in items if i["url"] == PAPER + "/explicit")
    assert explicit["language"] == "en"
    assert explicit["confirmedLanguage"] == "en"

    # Legacy item with _language_explicit=True but no _language_explicit_v >= 2 is unconfirmed.
    with sessions(client).begin() as db:
        legacy = db.scalar(select(FeedItem).where(FeedItem.url == PAPER + "/explicit"))
        extra = json.loads(legacy.extra_json)
        extra.pop("_language_explicit_v", None)
        extra["_language_explicit"] = True
        legacy.extra_json = json.dumps(extra)
        assert feeds._TranslationSource.card(legacy, extra).already_in("en") is False
    items_after = page(client)["items"]
    legacy_out = next(i for i in items_after if i["url"] == PAPER + "/explicit")
    assert legacy_out["confirmedLanguage"] is None


def test_single_pass_unicode_url_scanner_handles_cjk_marks_parens_and_ipv6():
    from gunther import feed_translate as ft

    cases = [
        (
            "https://example.org/佐々木，结论",
            ["https://example.org/佐々木"],
            "⟦N0⟧，结论",
        ),
        (
            "(https://example.org/研究)结论",
            ["https://example.org/研究"],
            "(⟦N0⟧)结论",
        ),
        (
            "See https://[::1]:8080/path and https://en.wikipedia.org/wiki/Foo_(bar).",
            ["https://[::1]:8080/path", "https://en.wikipedia.org/wiki/Foo_(bar)"],
            "See ⟦N0⟧ and ⟦N1⟧.",
        ),
        (
            "见 https://例え.jp/パス。",
            ["https://例え.jp/パス"],
            "见 ⟦N0⟧。",
        ),
        (
            "Run `curl https://example.org/研究 --output report` now.",
            ["`curl https://example.org/研究 --output report`"],
            "Run ⟦N0⟧ now.",
        ),
        (
            "见 https://example.org/📊/研究，结论。",
            ["https://example.org/📊/研究"],
            "见 ⟦N0⟧，结论。",
        ),
    ]
    for source, expected_urls, expected_protected in cases:
        protected, values = ft._protect(source)
        assert values == expected_urls, source
        assert protected == expected_protected, source
        if not expected_urls[0].startswith("`"):
            stripped = ft.strip_bounded_urls(source)
            for url in expected_urls:
                assert url not in stripped
    assert "结论" in ft.strip_bounded_urls("(https://example.org/研究)结论")
    assert "结论" in ft.strip_bounded_urls("见 https://example.org/📊/研究，结论。")
    assert "📊" not in ft.strip_bounded_urls("见 https://example.org/📊/研究，结论。")
    assert "佐々木" not in ft.strip_bounded_urls("https://example.org/佐々木，结论")
