"""Workspace feed subscriptions, local triage and handoffs to the normal capture path."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from email.message import Message
from hashlib import sha256
from itertools import chain
from threading import Lock
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, get_args
from urllib.parse import urlsplit

from sqlalchemy import (
    Float,
    cast,
    delete,
    func,
    insert,
    literal,
    or_,
    select,
    true,
    tuple_,
    update,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, aliased, load_only

from gunther import feed_adapters, feed_pack, feed_search
from gunther.asset_service import _decode_text
from gunther.config import get_settings
from gunther.database import session_scope
from gunther.feed_adapters import (
    ADAPTERS,
    MAX_READER_BLOCKS,
    MAX_READER_CONTENT,
    MAX_SUMMARY,
    MAX_TITLE,
    EndpointMatcher,
    FeedBridgeConfig,
    FeedEntry,
    FeedHttp,
    FeedRateLimitError,
    FetchResult,
    arxiv_html_url,
    discover_and_preview,
    extract_html_lang,
    extract_jats_document,
    extract_structured_blocks_ex,
    filter_block_resources,
    infer_category,
    is_interstitial_url,
    pmc_fulltext_url,
    reader_capability_for,
    url_exposes_endpoint,
)
from gunther.feed_catalog import catalog_by_id, load_catalog
from gunther.feed_language import detect_language_with_origin, item_language
from gunther.feed_pack import (
    DEFAULT_PACK_REFRESH_MINUTES,
    MAX_PACK_SUBSCRIPTIONS,
    PackDraft,
    PackGroupDraft,
    decode_import_content,
    project_portable_config,
)
from gunther.feed_pack import (
    group_name_key as _group_name_key,
)
from gunther.feed_translate import (
    FeedTranslator,
    article_source_digest,
    card_source_digest,
    has_article_text,
)
from gunther.library_lookup import (
    ARXIV_NUMBER,
    FeedReference,
    arxiv_resolver_number,
    batch_library_matches,
    normalize_feed_identifiers,
)
from gunther.llm import ModelGateway
from gunther.models import (
    FeedBrief,
    FeedGroup,
    FeedItem,
    FeedItemKey,
    FeedItemTranslation,
    FeedSignalScore,
    FeedSubscription,
    KnowledgeBaseRecord,
    utc_now,
)
from gunther.models import FeedEntry as Entry
from gunther.schemas import (
    FeedArticleTranslationInput,
    FeedCardTranslationBatchOut,
    FeedCatalogOut,
    FeedCategory,
    FeedContentBlockOut,
    FeedDiscoveredLinkOut,
    FeedDomain,
    FeedGroupCreateInput,
    FeedGroupOut,
    FeedGroupUpdateInput,
    FeedImportCommitInput,
    FeedImportCommitOut,
    FeedImportGroupOut,
    FeedImportItemOut,
    FeedImportPreviewInput,
    FeedImportPreviewOut,
    FeedInlineLinkOut,
    FeedItemImportInput,
    FeedItemImportOut,
    FeedItemOut,
    FeedItemsAskInput,
    FeedItemsAskOut,
    FeedItemsPageOut,
    FeedItemStateInput,
    FeedLanguage,
    FeedOpmlImportInput,
    FeedOpmlImportOut,
    FeedPreferencesInput,
    FeedPreferencesOut,
    FeedPreviewEntryOut,
    FeedPreviewInput,
    FeedPreviewOut,
    FeedReaderOut,
    FeedReaderPolicy,
    FeedRefreshOut,
    FeedRefreshResultOut,
    FeedSubscriptionInput,
    FeedSubscriptionOut,
    FeedSubscriptionUpdateInput,
    FeedTargetLanguage,
    FeedTranslationOut,
    FeedTrendingOut,
    FileSourceInput,
    WebCaptureInput,
)
from gunther.service_records import HOME_SCOPE, _id
from gunther.service_settings import ServiceSettingsStore, normalize_feed_bridge_url
from gunther.web_capture import (
    PDF_FALLBACK_NOTE,
    WebCaptureError,
    WebCaptureFetchError,
    WebCaptureService,
    WebCaptureTimeoutError,
    WebCaptureValidationError,
    _checked_response_type,
    _HtmlMetadata,
    normalize_web_url,
)

if TYPE_CHECKING:
    from gunther.service import KnowledgeService

INITIAL_ENTRIES = 50
# Page and sitemap snapshots include historical links without publication dates.
INITIAL_LINKS = 10
MAX_ALIASES = 16
ABSENT_RETENTION = timedelta(days=14)
TOMBSTONE_AGE = timedelta(days=7)
_RICH_CONTENT_PATHS = ("$._reader", "$._blocks", "$._images", "$._media")
_POLL_ERROR = "Could not refresh this feed. Try again later."
_poll_lock = Lock()
_inflight_polls: dict[tuple[str, str], tuple[tuple, Future]] = {}
_translation_lock = Lock()
_inflight_translations: dict[tuple, Future[FeedTranslationOut]] = {}
_reader_lock = Lock()
_inflight_readers: dict[tuple, Future[FeedReaderOut]] = {}
_SHALLOW_DEPTHS = {"unknown", "link", "snippet", "summary"}


class FeedConflict(ValueError):
    """The subscription or item changed before the caller's action could be applied."""


def _dump(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def _utc(value):
    return value.replace(tzinfo=UTC) if value is not None else None


def _validate_target(session, target):
    if target is not None:
        library = session.get(KnowledgeBaseRecord, target)
        if target == HOME_SCOPE or not library or library.trashed_at is not None:
            raise LookupError("Choose an available library.")


def _validate_group(session, group_id: str | None) -> FeedGroup | None:
    if group_id is None:
        return None
    group = session.get(FeedGroup, group_id)
    if not group:
        raise LookupError("Choose an available group.")
    return group


def _groups(session, group_id: str | None = None) -> list[FeedGroupOut]:
    sub_counts = (
        select(
            FeedSubscription.group_id,
            func.count(FeedSubscription.id).label("subscription_count"),
            func.count(FeedSubscription.id).filter(
                FeedSubscription.last_status == "error",
            ).label("error_count"),
        )
        .where(FeedSubscription.group_id.is_not(None))
        .group_by(FeedSubscription.group_id)
    )
    unread_counts = (
        select(
            FeedSubscription.group_id,
            func.count(Entry.item_id.distinct()).label("unread_count"),
        )
        .select_from(FeedSubscription)
        .join(Entry, Entry.subscription_id == FeedSubscription.id)
        .join(FeedItem, FeedItem.id == Entry.item_id)
        .where(FeedSubscription.group_id.is_not(None), FeedItem.state == "unread")
        .group_by(FeedSubscription.group_id)
    )
    if group_id is not None:
        sub_counts = sub_counts.where(FeedSubscription.group_id == group_id)
        unread_counts = unread_counts.where(FeedSubscription.group_id == group_id)
    subs_sq = sub_counts.subquery()
    unread_sq = unread_counts.subquery()
    query = (
        select(
            FeedGroup, KnowledgeBaseRecord.title,
            subs_sq.c.subscription_count, subs_sq.c.error_count, unread_sq.c.unread_count,
        )
        .select_from(FeedGroup)
        .outerjoin(KnowledgeBaseRecord, KnowledgeBaseRecord.id == FeedGroup.knowledge_base_id)
        .outerjoin(subs_sq, subs_sq.c.group_id == FeedGroup.id)
        .outerjoin(unread_sq, unread_sq.c.group_id == FeedGroup.id)
        .order_by(FeedGroup.position, FeedGroup.id)
    )
    if group_id is not None:
        query = query.where(FeedGroup.id == group_id)
    return [
        FeedGroupOut(
            id=group.id, name=group.name, position=group.position,
            knowledge_base_id=group.knowledge_base_id, library_title=library_title,
            focus=group.focus, subscription_count=sub_count or 0,
            unread_count=unread or 0, error_count=err_count or 0,
            created_at=_utc(group.created_at),
        )
        for group, library_title, sub_count, err_count, unread in session.execute(query)
    ]


def feeds_home_counts(session: Session) -> tuple[int, int]:
    unread = session.scalar(select(func.count()).where(FeedItem.state == "unread"))
    subscribed = session.scalar(select(func.count()).select_from(FeedSubscription))
    return unread, subscribed


def _stored_config(raw: str) -> tuple[dict, bool]:
    """Keep recoverable settings for repair, tracking whether all endpoints are known."""
    try:
        config = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {}, False
    if not isinstance(config, dict):
        return {}, False
    complete = True
    for key in ("url", "_previous_final_url", "bridgeOrigin"):
        if key in config and not isinstance(config[key], str):
            del config[key]
            complete = False
    return config, complete


def _subscription_config(row, *, for_repair=False):
    config, complete = _stored_config(row.config_json)
    if not complete and not for_repair:
        raise ValueError("Repair the invalid feed configuration before using this subscription.")
    config.pop("_previous_final_url", None)
    return config


def _subscriptions(session, subscription_id=None):
    frequencies = (
        select(Entry.subscription_id, FeedItem.language)
        .join(FeedItem, FeedItem.id == Entry.item_id)
        .where(FeedItem.language.is_not(None))
        .group_by(Entry.subscription_id, FeedItem.language)
        .order_by(func.count(Entry.item_id.distinct()).desc(), FeedItem.language)
    )
    if subscription_id:
        frequencies = frequencies.where(Entry.subscription_id == subscription_id)
    languages = {}
    for key, language in session.execute(frequencies):
        languages.setdefault(key, language)
    unread = (
        select(Entry.subscription_id, func.count(Entry.item_id.distinct()).label("unread"))
        .join(FeedItem, FeedItem.id == Entry.item_id)
        .where(FeedItem.state == "unread")
        .group_by(Entry.subscription_id)
    )
    if subscription_id:
        unread = unread.where(Entry.subscription_id == subscription_id)
    totals = unread.subquery()
    query = (
        select(FeedSubscription, KnowledgeBaseRecord.title, FeedGroup.name, totals.c.unread)
        .select_from(FeedSubscription)
        .outerjoin(KnowledgeBaseRecord)
        .outerjoin(FeedGroup, FeedGroup.id == FeedSubscription.group_id)
        .outerjoin(totals, totals.c.subscription_id == FeedSubscription.id)
        .order_by(FeedSubscription.position, FeedSubscription.created_at, FeedSubscription.id)
    )
    if subscription_id:
        query = query.where(FeedSubscription.id == subscription_id)
    return [
        FeedSubscriptionOut(
            id=row.id, adapter=row.adapter, category=row.category, title=row.title,
            catalog_id=row.catalog_id, domain=row.domain,
            group_id=row.group_id, group_name=group_name,
            language=languages.get(row.id),
            reader_policy=row.reader_policy,
            config=_subscription_config(row, for_repair=True), retry_after=_utc(row.retry_after),
            retry_kind=row.retry_kind, edit_version=row.edit_version,
            site_url=row.site_url, final_url=row.final_url, knowledge_base_id=row.knowledge_base_id,
            library_title=title, refresh_interval_minutes=row.refresh_interval_minutes,
            last_fetched_at=_utc(row.last_fetched_at), last_status=row.last_status,
            last_error=row.last_error, skipped_entries_count=row.skipped_entries_count,
            unread_count=count or 0, enabled=row.enabled,
            created_at=_utc(row.created_at), updated_at=_utc(row.updated_at),
        )
        for row, title, group_name, count in session.execute(query)
    ]


def _bridge_origin(bridge: FeedBridgeConfig | None, config: dict, *, preview=False) -> str:
    # Include the mount path. Separate instances can share a host.
    origin = normalize_feed_bridge_url(bridge.url) if bridge else ""
    if config.get("bridgeOrigin", origin) != origin:
        if preview:
            raise FeedConflict("The RSSHub bridge address changed. Run Find updates again.")
        raise FeedConflict(
            "Bridge URL changed since subscribing. Re-preview or update this stream before polling."
        )
    if not origin:
        raise ValueError("Configure your RSSHub bridge in Settings → Feeds first.")
    return origin


def _fingerprint(adapter, config):
    return _digest(_dump([adapter, config]))


def _poll_revision(row: FeedSubscription) -> tuple:
    # Display edits do not change the request or supersede a returned backoff.
    return (
        row.adapter, row.config_fingerprint, row.config_generation, row.final_url,
        row.etag, row.last_modified, row.enabled, row.last_fetched_at,
        row.retry_after, row.retry_kind,
    )


def _config_for_adapter(adapter: str, raw_config: dict, bridge: FeedBridgeConfig | None = None):
    if any(isinstance(key, str) and key.startswith("_") for key in raw_config):
        raise ValueError("Feed config cannot include reserved internal keys.")
    config = ADAPTERS[adapter].normalize(raw_config)
    if adapter == "rsshub":
        config["bridgeOrigin"] = _bridge_origin(bridge, raw_config)
    return config, _fingerprint(adapter, config)


def _config(payload, bridge: FeedBridgeConfig | None = None):
    return _config_for_adapter(payload.adapter, payload.config, bridge)


def _matches_catalog_preset(catalog_id: str | None, adapter: str, config: dict) -> bool:
    if catalog_id is None:
        return False
    preset = catalog_by_id(catalog_id)
    if not preset or preset.adapter != adapter:
        return False
    expected = ADAPTERS[adapter].normalize(preset.config)
    actual = {k: v for k, v in config.items() if k != "bridgeOrigin"}
    return expected == actual


def _manual_retry_blocked(row: FeedSubscription, now: datetime) -> bool:
    """Allow early manual retry/replace only when the prior failure was automatic."""
    return bool(row.retry_after and row.retry_after > now and row.retry_kind != "automatic")


def _utf16_len(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def _new_subscription(payload, config, fingerprint, title, category=None):
    preset = catalog_by_id(payload.catalog_id) if payload.catalog_id is not None else None
    return FeedSubscription(
        id=_id("feed"), adapter=payload.adapter, title=(payload.title or "").strip() or title,
        catalog_id=payload.catalog_id, domain=payload.domain or (preset.domain if preset else None),
        group_id=payload.group_id,
        reader_policy=payload.reader_policy,
        category=payload.category or category or infer_category(
            payload.adapter, url=config.get("url", ""), route=config.get("route", ""),
        ),
        config_json=_dump(config), config_fingerprint=fingerprint,
        knowledge_base_id=payload.knowledge_base_id,
        refresh_interval_minutes=payload.refresh_interval_minutes,
    )


def _bridge_revision(
    bridge: FeedBridgeConfig | None, bridge_rev: int | None = None,
) -> str | None:
    if not bridge or not bridge.url:
        return None
    normalized = normalize_feed_bridge_url(bridge.url)
    if not normalized:
        return None
    key_digest = _digest(bridge.access_key) if bridge.access_key else ""
    return _digest(_dump([normalized, bool(bridge.access_key), key_digest, bridge_rev]))


def _candidate_fingerprints(
    adapter: str | None, config: dict, fingerprint: str,
) -> set[str]:
    fps = {fingerprint}
    is_rsshub = adapter == "rsshub" or (adapter is None and "bridgeOrigin" in config)
    if is_rsshub and "route" in config:
        fps.add(_fingerprint("rsshub", {"route": config["route"]}))
    is_epmc = adapter == "europe_pmc" or (adapter is None and "scope" in config)
    if is_epmc and config.get("scope") == "exclude_preprints":
        fps.add(_fingerprint("europe_pmc", {**config, "scope": "peer_reviewed"}))
    elif is_epmc and config.get("scope") == "peer_reviewed":
        fps.add(_fingerprint("europe_pmc", {**config, "scope": "exclude_preprints"}))
    return fps


def _has_selected_valid_rsshub(
    draft: PackDraft, selected_indices: list[int] | None,
) -> bool:
    selected_set = set(selected_indices) if selected_indices is not None else None
    for entry in draft.entries:
        if selected_set is not None and entry.index not in selected_set:
            continue
        if entry.parse_error or entry.adapter != "rsshub":
            continue
        with suppress(ValueError, TypeError):
            project_portable_config("rsshub", entry.config)
            return True
    return False


def _validate_selected_indices(
    selected_indices: list[int] | None, entry_count: int,
) -> set[int] | None:
    if selected_indices is None:
        return None
    if len(selected_indices) > MAX_PACK_SUBSCRIPTIONS:
        raise ValueError(f"Select at most {MAX_PACK_SUBSCRIPTIONS} subscriptions at a time.")
    seen: set[int] = set()
    for idx in selected_indices:
        if type(idx) is not int or not (0 <= idx < entry_count):
            raise ValueError("Selected entry indices are out of range.")
        if idx in seen:
            raise ValueError("Selected entry indices must be unique.")
        seen.add(idx)
    return seen


def _fallback_import_title(adapter: str, config: dict) -> str:
    if config.get("url"):
        title = urlsplit(config["url"]).hostname or adapter
    elif config.get("route"):
        title = f"RSSHub · {config['route']}"
    elif config.get("query"):
        title = f"{adapter.replace('_', ' ')} · {config['query']}"
    else:
        title = adapter.replace("_", " ").title()
    return title[:MAX_TITLE]


@dataclass
class _PlannedImportItem:
    out: FeedImportItemOut
    fingerprint: str | None = None
    canonical_config: dict[str, Any] | None = None
    group_key: str | None = None
    group_name: str | None = None
    group_focus: str | None = None
    is_rsshub: bool = False


@dataclass
class _ImportPlan:
    format: Literal["gunther.feeds.pack", "opml"]
    groups: list[FeedImportGroupOut]
    planned: list[_PlannedImportItem]
    warnings: list[str]
    rsshub_configured: bool
    bridge_revision: str | None


def _export_selection(
    session: Session, group_id: str | None,
) -> tuple[list[SimpleNamespace], list[SimpleNamespace], list[str]]:
    _, historical_origins, _ = _workspace_endpoints(session)
    if group_id is not None:
        group = session.get(FeedGroup, group_id)
        if group is None:
            raise LookupError("Group not found.")
        group_rows = [group]
        sub_query = (
            select(FeedSubscription)
            .where(FeedSubscription.group_id == group_id)
            .order_by(
                FeedSubscription.position, FeedSubscription.created_at, FeedSubscription.id,
            )
        )
    else:
        group_rows = list(
            session.scalars(select(FeedGroup).order_by(FeedGroup.position, FeedGroup.id))
        )
        sub_query = select(FeedSubscription).order_by(
            FeedSubscription.position, FeedSubscription.created_at, FeedSubscription.id,
        )
    sub_rows = list(session.scalars(sub_query))
    group_by_id = {g.id: g for g in group_rows}
    projected_subs: list[SimpleNamespace] = []
    used_group_ids: set[str] = set()
    for row in sub_rows:
        config = _subscription_config(row)
        catalog_id = row.catalog_id
        if catalog_id is not None and not _matches_catalog_preset(
            catalog_id, row.adapter, config,
        ):
            catalog_id = None
        g = group_by_id.get(row.group_id) if row.group_id else None
        if g is not None:
            used_group_ids.add(g.id)
        projected_subs.append(SimpleNamespace(
            adapter=row.adapter,
            title=row.title,
            group_id=row.group_id,
            group_name=g.name if g is not None else None,
            category=row.category,
            domain=row.domain,
            catalog_id=catalog_id,
            reader_policy=row.reader_policy,
            refresh_interval_minutes=row.refresh_interval_minutes,
            enabled=row.enabled,
            config=config,
        ))
    projected_groups = [
        SimpleNamespace(id=g.id, name=g.name, focus=g.focus)
        for g in group_rows
        if group_id is not None or g.id in used_group_ids
    ]
    return projected_subs, projected_groups, historical_origins


def _check_duplicate(
    session, fingerprint, config, *, exclude_id: str | None = None, adapter: str | None = None,
):
    fingerprints = list(_candidate_fingerprints(adapter, config, fingerprint))
    query = select(FeedSubscription.id).where(
        FeedSubscription.config_fingerprint.in_(fingerprints)
    )
    if exclude_id is not None:
        query = query.where(FeedSubscription.id != exclude_id)
    if session.scalar(query):
        raise FeedConflict("You already subscribe to this feed.")


def _identity(entry: FeedEntry) -> tuple[str, ...]:
    """Index the landing link and structured work IDs. An enclosure is not an identity."""
    keys = {"url:" + entry.url: None}
    enclosure_only = set()
    if entry.pdf_url:
        enclosure_only = set(normalize_feed_identifiers([entry.pdf_url], ())).difference(
            normalize_feed_identifiers([entry.url], ()),
        )
    for key in entry.identifiers:
        if key not in enclosure_only and key.startswith(("doi:", "arxiv:", "pmid:", "pmcid:")):
            keys[key] = None
        if len(keys) == MAX_ALIASES:
            break
    return tuple(keys)


def _compatible(known, incoming):
    """Two observations must agree in every strong namespace they have in common."""
    for prefix in ("doi:", "arxiv:", "pmid:", "pmcid:"):
        left = {key for key in known if key.startswith(prefix)}
        right = {key for key in incoming if key.startswith(prefix)}
        if left and right and left != right:
            return False
    return True


def _publisher_extra(extra: dict) -> dict:
    # Give optional publisher tags at most one summary's worth of storage.
    public = {k: v for k, v in extra.items() if not k.startswith("_")}
    return public if len(_dump(public)) <= MAX_SUMMARY else {}


def _safe_http_url(raw: object, polling_urls: set[str]) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    parts = urlsplit(cleaned)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    if url_exposes_endpoint(cleaned, polling_urls):
        return None
    return cleaned


def _extract_trending(
    raw: object, polling_urls: set[str], *, max_links: int = 4,
) -> FeedTrendingOut | None:
    if not isinstance(raw, dict):
        return None
    discussion = _safe_http_url(raw.get("discussion_url") or raw.get("discussionUrl"), polling_urls)
    raw_links = raw.get("related_links") or raw.get("relatedLinks") or []
    links: list[FeedInlineLinkOut] = []
    if isinstance(raw_links, list):
        for link in raw_links:
            if not isinstance(link, dict):
                continue
            url = _safe_http_url(link.get("url"), polling_urls)
            text = _redact_endpoints(str(link.get("text") or ""), polling_urls).strip()[:160]
            if url and text:
                links.append(FeedInlineLinkOut(text=text, url=url))
            if len(links) >= max_links:
                break
    rank = raw.get("rank")
    if isinstance(rank, bool) or not isinstance(rank, int) or rank < 1:
        rank = None
    heat_value = raw.get("heat_value", raw.get("heatValue"))
    if isinstance(heat_value, bool) or not isinstance(heat_value, (int, float)):
        heat_value = None
    heat_label = raw.get("heat_label", raw.get("heatLabel"))
    heat_label = (
        str(heat_label).strip()[:80]
        if isinstance(heat_label, str) and heat_label.strip()
        else None
    )
    heat_kind = raw.get("heat_kind", raw.get("heatKind"))
    if heat_kind not in {"points", "comments", "replies", "upvotes", "searches", "views"}:
        heat_kind = None
    try:
        trending = FeedTrendingOut(
            rank=rank, heat_label=heat_label, heat_value=heat_value,
            heat_kind=heat_kind, discussion_url=discussion, related_links=links[:4],
        )
    except ValueError:
        return None
    if not any((
        trending.rank is not None, trending.heat_label, trending.heat_value is not None,
        trending.heat_kind, trending.discussion_url, trending.related_links,
    )):
        return None
    return trending


def _trending_json(extra: dict, polling_urls: set[str]) -> str | None:
    trending = _extract_trending(extra.get("_trending"), polling_urls)
    return _dump(trending.model_dump(mode="json")) if trending is not None else None


def _parse_trending_json(raw: str | None, polling_urls: set[str]) -> FeedTrendingOut | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return _extract_trending(data, polling_urls)


def _polling_urls(*urls: str | None) -> set[str]:
    endpoints = {base for url in urls if isinstance(url, str) and (base := url.partition("#")[0])}
    for url in tuple(endpoints):
        with suppress(WebCaptureValidationError):
            endpoints.add(normalize_web_url(url).url)
    return endpoints


def _workspace_endpoints(session) -> tuple[set[str], list[str], bool]:
    """Read every subscription, including disabled ones, without SQL JSON extraction."""
    endpoints = set()
    origins = []
    complete = True
    for raw, final, adapter in session.execute(select(
        FeedSubscription.config_json, FeedSubscription.final_url, FeedSubscription.adapter,
    )):
        config, valid = _stored_config(raw)
        complete &= valid
        endpoints.update(_polling_urls(config.get("url"), final, config.get("_previous_final_url")))
        if adapter == "rsshub" and (origin := config.get("bridgeOrigin", "").strip()):
            origins.append(origin)
    return endpoints, origins, complete


def _workspace_polling_urls(session) -> set[str]:
    endpoints, _, complete = _workspace_endpoints(session)
    if not complete:
        raise FeedConflict("Repair the invalid feed configuration before using feed content.")
    return endpoints


def _retiring_bridges(session, row, config, replacement=None) -> tuple[str, ...]:
    """Retire a mount only when the last subscription using it lets go."""
    origin = config.get("bridgeOrigin")
    if row.adapter != "rsshub" or not origin:
        return ()
    mount = feed_pack._canonical_endpoint(origin)
    if not mount or (
        replacement and feed_pack._canonical_endpoint(replacement.get("bridgeOrigin", "")) == mount
    ):
        return ()
    others = select(FeedSubscription.config_json).where(
        FeedSubscription.adapter == "rsshub", FeedSubscription.id != row.id,
    )
    for raw in session.scalars(others):
        other, _ = _stored_config(raw)
        if feed_pack._canonical_endpoint(other.get("bridgeOrigin", "")) == mount:
            return ()
    return (origin,)


@dataclass(frozen=True, repr=False)
class _FeedPrivacy:
    polling: set[str]
    keys: tuple[str, ...]
    endpoints: EndpointMatcher
    complete: bool

    def blocked(self, value) -> bool:
        return not self.complete or feed_pack.contains_blocked_secret(value, blocked_keys=self.keys)

    def text(self, value) -> str:
        if not isinstance(value, str) or not value or self.blocked(value):
            return ""
        return self.endpoints.redact(value, public_only=True).strip()

    def url(self, value) -> str | None:
        public = feed_adapters._url(value)
        if not public or self.blocked(value) or self.endpoints.exposes(value):
            return None
        return public

    def source(self, item):
        if not self.complete:
            return None
        urls = [self.url(u) for u in dict.fromkeys((item.canonical_url, item.url)) if u]
        if None in urls:
            return None
        url = next(iter(urls), None)
        publisher = self.text(item.venue) or (urlsplit(url).hostname if url else "")
        date = (item.published_at or item.first_seen_at).date().isoformat()
        if not item.published_at:
            date = f"Seen {date}"
        return url, publisher, f"{publisher} · {date}" if publisher else date


def _workspace_endpoint_urls(session) -> _FeedPrivacy:
    """Include disabled and out-of-scope streams when checking reflected credentials."""
    polling, origins, complete = _workspace_endpoints(session)
    if provider := session.info.get("feed_search_secrets"):
        keys, bridges = provider(origins)
    else:
        settings = session.info.get("feed_settings", get_settings)()
        keys = (
            settings.feed_bridge_access_key, settings.tavily_api_key,
            feed_adapters.effective_ncbi_api_key(),
        )
        bridges = (*origins, settings.feed_bridge_url)
    return _FeedPrivacy(
        polling, tuple(filter(None, keys)), EndpointMatcher(polling, bridges=bridges), complete,
    )


_TYPED_URL_KEYS = frozenset({
    "url", "canonicalUrl", "canonical_url", "pdfUrl", "pdf_url",
    "discussionUrl", "discussion_url", "href",
})


def _redact_endpoints(data, endpoints):
    """Scrub free text while leaving typed URLs to the resource filters."""
    if not endpoints:
        return data
    matcher = endpoints if isinstance(endpoints, EndpointMatcher) else EndpointMatcher(endpoints)

    def scrub(value, key=None):
        if isinstance(value, str):
            if key in _TYPED_URL_KEYS:
                return "" if matcher.exposes(value) else value
            return matcher.redact(value)
        if isinstance(value, dict):
            return feed_adapters.clear_withheld_runs({
                name: scrub(field, name) for name, field in value.items()
            })
        if isinstance(value, (list, tuple)):
            return [scrub(field) for field in value]
        return value

    return scrub(data)


def _strip_polling_urls(extra: dict, polling_urls: set[str] | EndpointMatcher) -> None:
    """Filter stored resource targets with url_exposes_endpoint, preserving visible labels."""
    if not polling_urls:
        return

    def allowed(resource):
        return not url_exposes_endpoint(resource.get("url"), polling_urls)

    if "_blocks" in extra:
        extra["_blocks"] = list(filter_block_resources(extra["_blocks"], allowed))
    for key in ("_images", "_media"):
        if key in extra:
            extra[key] = list(filter(allowed, extra[key]))
    if isinstance(reader := extra.get("_reader"), dict):
        if "blocks" in reader and isinstance(reader["blocks"], list):
            reader["blocks"] = list(filter_block_resources(reader["blocks"], allowed))
        for key in ("images", "media"):
            if key in reader and isinstance(reader[key], list):
                reader[key] = list(filter(allowed, reader[key]))
        for url_key in ("url", "canonical_url", "canonicalUrl"):
            val = reader.get(url_key)
            if isinstance(val, str) and url_exposes_endpoint(val, polling_urls):
                reader[url_key] = ""


def _url_hash(url: str | None) -> str | None:
    if not url:
        return None
    base = url.partition("#")[0]
    if not base:
        return None
    with suppress(WebCaptureValidationError, ValueError):
        base = normalize_web_url(base).url
    return _digest(base)


def _suppressed_endpoints(extra: dict) -> EndpointMatcher:
    return EndpointMatcher(suppressed=extra.get("_suppressed_endpoint_hashes", ()))


_PERSISTENT_EXTRA_KEYS = frozenset({
    "_captures", "_cache_gen", "_url_owner", "_redacted_url_hashes", "_suppressed_endpoint_hashes",
})
_LOCAL_EXTRA_KEYS = _PERSISTENT_EXTRA_KEYS | {"_reader", "_compacted", "_redacted_url"}


def _publisher_version_digest(fields: dict) -> str:
    """Hash publisher-owned fields only, excluding local reader and cache metadata."""
    raw_extra_json = fields.get("extra_json") or "{}"
    try:
        raw_extra = json.loads(raw_extra_json)
    except (TypeError, ValueError):
        raw_extra = {}
    publisher_extra = (
        {key: value for key, value in raw_extra.items() if key not in _LOCAL_EXTRA_KEYS}
        if isinstance(raw_extra, dict)
        else {}
    )
    date = fields.get("published_at")
    return _digest(_dump({
        "url": fields["url"],
        "canonical_url": fields["canonical_url"],
        "title": fields["title"],
        "language": fields["language"],
        "depth": fields["depth"],
        "pdf_url": fields["pdf_url"],
        "summary": fields["summary"],
        "venue": fields["venue"],
        "authors_json": fields["authors_json"],
        "identifiers_json": fields["identifiers_json"],
        "published_text": fields["published_text"],
        "published_at": date.isoformat() if date else None,
        "extra_json": _dump(publisher_extra),
    }))


def _scrub_json_list(raw_json: str | None, endpoints: set[str]) -> str:
    raw = raw_json or "[]"
    try:
        values = json.loads(raw)
    except (TypeError, ValueError):
        return _redact_endpoints(raw, endpoints)
    scrubbed = _redact_endpoints(values, endpoints)
    return raw if scrubbed == values else _dump(scrubbed)


def _scrub_retired_endpoints(session, _item_ids, endpoints: set[str], *, bridges=()) -> None:
    """Scrub retired polling URLs across ALL surviving workspace items, trending rows & caches."""
    endpoints = EndpointMatcher(endpoints, bridges=bridges)
    if not endpoints:
        return
    fingerprints = endpoints.fingerprints()
    # A translation can independently reflect an endpoint even if its source
    # card does not. Invalidate in-flight writes with the same cache generation.
    cached = select(FeedItemTranslation.item_id, FeedItemTranslation.body_json).union_all(
        select(FeedSignalScore.item_id, FeedSignalScore.reason),
        select(Entry.item_id, Entry.trending_json).where(Entry.trending_json.is_not(None)),
    )
    affected = {
        item_id for item_id, body in session.execute(cached)
        if url_exposes_endpoint(body, endpoints)
    }
    changed_item_ids: list[str] = []
    for item in session.scalars(select(FeedItem)):
        dirty = item.id in affected
        url_redacted = False
        try:
            extra = json.loads(item.extra_json or "{}")
        except (TypeError, ValueError):
            extra = {}
        if not isinstance(extra, dict):
            extra = {}
        before_extra = _dump(extra)
        redacted_hashes = {
            h for h in (extra.get("_redacted_url_hashes") or ())
            if isinstance(h, str) and h
        }
        for url_attr in ("url", "canonical_url"):
            current_url = getattr(item, url_attr)
            if current_url and url_exposes_endpoint(current_url, endpoints):
                if h := _url_hash(current_url):
                    redacted_hashes.add(h)
                setattr(item, url_attr, "")
                dirty = True
                url_redacted = True
        for attr in ("title", "summary", "venue", "published_text"):
            current = getattr(item, attr)
            if current is None:
                continue
            scrubbed = _redact_endpoints(current, endpoints)
            if scrubbed != current:
                setattr(item, attr, scrubbed)
                dirty = True
        if item.pdf_url is not None and url_exposes_endpoint(item.pdf_url, endpoints):
            if h := _url_hash(item.pdf_url):
                redacted_hashes.add(h)
            item.pdf_url = None
            dirty = True
        for attr in ("authors_json", "identifiers_json"):
            current_json = getattr(item, attr)
            scrubbed_json = _scrub_json_list(current_json, endpoints)
            if scrubbed_json != current_json:
                setattr(item, attr, scrubbed_json)
                dirty = True
        if isinstance(captures := extra.get("_captures"), dict):
            extra["_captures"] = {
                key: url for key, url in captures.items()
                if isinstance(url, str) and not url_exposes_endpoint(url, endpoints)
            }
        preserved = {key: extra[key] for key in _PERSISTENT_EXTRA_KEYS if key in extra}
        _strip_polling_urls(extra, endpoints)
        extra = _redact_endpoints(extra, endpoints)
        extra.update(preserved)
        if url_redacted:
            extra["_redacted_url"] = True
        if redacted_hashes:
            extra["_redacted_url_hashes"] = sorted(redacted_hashes)
        if _dump(extra) != before_extra:
            dirty = True
        if dirty:
            # A modified document cannot retain a digest-bound reader cache.
            extra.pop("_reader", None)
            extra["_suppressed_endpoint_hashes"] = sorted(
                fingerprints.union(extra.get("_suppressed_endpoint_hashes", ()))
            )
            extra["_cache_gen"] = int(extra.get("_cache_gen", 0)) + 1
            item.extra_json = _dump(extra)
            if url_redacted:
                for key_row in session.scalars(select(FeedItemKey).where(
                    FeedItemKey.item_id == item.id,
                )):
                    raw_key = key_row.key.removeprefix("url:")
                    if url_exposes_endpoint(raw_key, endpoints):
                        session.delete(key_row)
            item.version_digest = _publisher_version_digest({
                "url": item.url,
                "canonical_url": item.canonical_url,
                "title": item.title,
                "language": item.language,
                "depth": item.depth,
                "pdf_url": item.pdf_url,
                "summary": item.summary,
                "venue": item.venue,
                "authors_json": item.authors_json,
                "identifiers_json": item.identifiers_json,
                "published_text": item.published_text,
                "published_at": item.published_at,
                "extra_json": item.extra_json,
            })
            changed_item_ids.append(item.id)
    for entry in session.scalars(select(Entry).where(Entry.trending_json.is_not(None))):
        parsed = _parse_trending_json(entry.trending_json, endpoints)
        new_raw = (
            _dump(_redact_endpoints(parsed.model_dump(mode="json"), endpoints))
            if parsed is not None else None
        )
        if new_raw != entry.trending_json:
            entry.trending_json = new_raw
    if changed_item_ids:
        changed_values = _json_values(changed_item_ids)
        session.execute(delete(FeedItemTranslation).where(
            FeedItemTranslation.item_id.in_(changed_values),
        ).execution_options(synchronize_session=False))
        session.execute(delete(FeedSignalScore).where(
            FeedSignalScore.item_id.in_(changed_values),
        ).execution_options(synchronize_session=False))
        feed_search.replace_cards(session, changed_item_ids)
    # Remove cached briefs referencing modified items or containing any retired endpoint.
    changed_set = set(changed_item_ids)
    briefs_to_delete: list[str] = []
    for brief in session.scalars(select(FeedBrief)):
        payload = brief.payload_json or ""
        if url_exposes_endpoint(payload, endpoints):
            briefs_to_delete.append(brief.id)
            continue
        if changed_set:
            try:
                parsed_brief = json.loads(payload)
            except (TypeError, ValueError):
                continue
            cited = {
                c.get("id") for c in parsed_brief.get("citations", ())
                if isinstance(c, dict)
            }
            if cited & changed_set:
                briefs_to_delete.append(brief.id)
    if briefs_to_delete:
        session.execute(delete(FeedBrief).where(
            FeedBrief.id.in_(_json_values(briefs_to_delete)),
        ).execution_options(synchronize_session=False))


_LANGUAGE_EXPLICIT_VERSION = 2
def _has_confirmed_language(extra: dict[str, Any]) -> bool:
    """Only accept item-level explicit language declarations written at v2+ provenance."""
    return (
        bool(extra.get("_language_explicit"))
        and extra.get("_language_explicit_v", 0) >= _LANGUAGE_EXPLICIT_VERSION
    )


def _reconcile_legacy_guids(session, subscription_id: str, entries) -> None:
    """Reconcile unique, unclaimed explicit ``_legacy_guid`` aliases in place."""
    claims: dict[str, list[str]] = defaultdict(list)
    for entry in entries:
        legacy = (entry.extra or {}).get("_legacy_guid")
        if isinstance(legacy, str) and legacy and legacy != entry.guid:
            claims[legacy].append(entry.guid)
    # Only reconcile aliases claimed unambiguously by a single incoming entry.
    pairs = {legacy: targets[0] for legacy, targets in claims.items() if len(targets) == 1}
    if not pairs:
        return
    existing = set(session.scalars(
        select(Entry.guid).where(
            Entry.subscription_id == subscription_id,
            Entry.guid.in_(_json_values(list(pairs.keys()) + list(pairs.values()))),
        )
    ).all())
    for legacy_guid, new_guid in pairs.items():
        if legacy_guid in existing and new_guid not in existing:
            session.execute(
                update(Entry)
                .where(Entry.subscription_id == subscription_id, Entry.guid == legacy_guid)
                .values(guid=new_guid)
                .execution_options(synchronize_session=False)
            )
            existing.add(new_guid)


def _apply_fields(
    entry: FeedEntry, item: FeedItem, identifiers, polling_urls, subscription_id, previous, retired,
):
    extra = _publisher_extra(entry.extra or previous)
    for name in ("blocks", "images", "media", "reading_minutes"):
        if value := getattr(entry, name):
            extra["_" + name] = value
    _strip_polling_urls(extra, polling_urls)
    if retired:
        _strip_polling_urls(extra, retired)
        extra = _redact_endpoints(extra, retired)
    pdf_url = entry.pdf_url
    if pdf_url and (
        _url_hash(pdf_url) in previous.get("_redacted_url_hashes", ())
        or url_exposes_endpoint(pdf_url, polling_urls) or url_exposes_endpoint(pdf_url, retired)
    ):
        pdf_url = None
    title = _redact_endpoints(entry.title, retired)
    summary = _redact_endpoints(entry.summary or item.summary or "", retired)
    language, explicit = detect_language_with_origin(
        title, summary, extra.get("_blocks", ()), explicit=entry.language,
    )
    extra["_language_explicit"] = explicit
    if explicit:
        extra["_language_explicit_v"] = _LANGUAGE_EXPLICIT_VERSION
    else:
        extra.pop("_language_explicit_v", None)
    fields = {
        "url": entry.url, "canonical_url": entry.url, "title": title,
        "language": language,
        "depth": entry.depth or "unknown",
        "pdf_url": pdf_url, "summary": summary,
        "venue": _redact_endpoints(entry.venue or item.venue, retired),
        "authors_json": (
            _dump(_redact_endpoints(entry.authors, retired))
            if entry.authors else item.authors_json or "[]"
        ),
        "identifiers_json": _dump(_redact_endpoints(identifiers, retired)),
        "published_text": _redact_endpoints(entry.published_text or item.published_text, retired),
        "published_at": entry.published_at or item.published_at,
        "extra_json": _dump(extra),
    }
    fields["version_digest"] = _publisher_version_digest(fields)
    # Compaction removes publisher content without changing its version. Restore
    # it on the next eligible observation, retaining local capture receipts.
    if fields["version_digest"] == item.version_digest and not previous.get("_compacted"):
        return False
    for key in _PERSISTENT_EXTRA_KEYS:
        if key in previous:
            extra[key] = previous[key]
    if not item.version_digest or item.url != entry.url:
        extra["_url_owner"] = subscription_id
    fields["extra_json"] = _dump(extra)
    for name, value in fields.items():
        setattr(item, name, value)
    return True


def _json_values(values):
    """Bind one array for bulk operations that can exceed SQLite's variable limit."""
    rows = func.json_each(_dump(list(dict.fromkeys(values)))).table_valued("value")
    return select(rows.c.value)


def _invalidate_cache(extra):
    generation = func.coalesce(func.json_extract(FeedItem.extra_json, "$._cache_gen"), 0)
    return func.json_set(extra, "$._cache_gen", generation + 1)


def _drop_orphans(session, candidates, *, clear_reader=False):
    ids = _json_values(candidates)
    removed = session.scalars(delete(FeedItem).where(
        FeedItem.id.in_(ids), ~FeedItem.bookmarked,
        ~select(Entry.item_id).where(Entry.item_id == FeedItem.id).exists(),
    ).returning(FeedItem.id).execution_options(synchronize_session=False))
    feed_search.delete_cards(session, removed)
    if clear_reader:
        session.execute(delete(FeedItemTranslation).where(
            FeedItemTranslation.item_id.in_(ids), FeedItemTranslation.scope == "article",
        ).execution_options(synchronize_session=False))
        # A retained article may still be linked from another subscription.
        retained = session.scalars(update(FeedItem).where(
            FeedItem.id.in_(ids),
        ).values(
            extra_json=_invalidate_cache(func.json_remove(FeedItem.extra_json, "$._reader")),
        ).returning(FeedItem.id).execution_options(synchronize_session=False))
        feed_search.replace_cards(session, retained)


def _compact_dismissed(session, subscription_id, now):
    members = select(Entry.item_id).where(Entry.subscription_id == subscription_id)
    eligible = (
        FeedItem.id.in_(members), FeedItem.state == "dismissed", ~FeedItem.bookmarked,
        FeedItem.first_seen_at <= now - TOMBSTONE_AGE,
    )
    session.execute(delete(FeedItemTranslation).where(
        FeedItemTranslation.item_id.in_(select(FeedItem.id).where(*eligible)),
    ).execution_options(synchronize_session=False))
    compacted = session.scalars(update(FeedItem).where(
        *eligible,
        func.json_type(FeedItem.extra_json, "$._compacted").is_(None),
    ).values(
        summary="", extra_json=_invalidate_cache(func.json_set(
            func.json_remove(FeedItem.extra_json, *_RICH_CONTENT_PATHS),
            "$._compacted", func.json("true"),
        )),
    ).returning(FeedItem.id).execution_options(synchronize_session=False))
    feed_search.delete_cards(session, compacted)


def _needs_rehydration(session, subscription_id):
    return session.scalar(
        select(Entry.item_id).join(FeedItem).where(
            Entry.subscription_id == subscription_id, Entry.absent_since.is_(None),
            or_(FeedItem.state != "dismissed", FeedItem.bookmarked),
            func.json_type(FeedItem.extra_json, "$._compacted") == "true",
        ).limit(1)
    ) is not None


def _retain(
    session, subscription_id, now, *, observed=None, observed_guids=None,
    incomplete=False, is_trending: bool = False,
):
    stream = Entry.subscription_id == subscription_id
    _compact_dismissed(session, subscription_id, now)
    if incomplete:
        # The unseen tail could contain any previously absent article. A later
        # 304 confirms this same snapshot, so no absence clock can survive it.
        session.execute(update(Entry).where(
            stream, Entry.absent_since.is_not(None),
        ).values(absent_since=None).execution_options(synchronize_session=False))
        return
    # A full response establishes presence for every GUID of each observed
    # article in this stream. A 304 only advances already recorded absences.
    if observed is not None:
        present = Entry.item_id.in_(_json_values(observed))
        if is_trending:
            other_sub = aliased(FeedSubscription)
            other_entry = aliased(Entry)
            other_live_holder = (
                select(other_entry.item_id)
                .join(other_sub, other_sub.id == other_entry.subscription_id)
                .where(
                    other_entry.item_id == FeedItem.id,
                    other_entry.subscription_id != subscription_id,
                    other_sub.enabled.is_(True),
                    or_(
                        (other_sub.category != "trending") & (other_sub.adapter != "trending"),
                        other_entry.absent_since.is_(None),
                    ),
                )
                .exists()
            )
            # Only transition entries that were present before this full poll.
            transitioning = select(Entry.item_id).where(
                stream, ~present, Entry.absent_since.is_(None),
            )
            session.execute(update(FeedItem).where(
                FeedItem.id.in_(transitioning),
                FeedItem.state == "unread",
                ~FeedItem.bookmarked,
                ~other_live_holder,
            ).values(state="read").execution_options(synchronize_session=False))
            stale_clause = (
                ~Entry.guid.in_(_json_values(observed_guids))
                if observed_guids is not None
                else ~present
            )
            session.execute(update(Entry).where(
                stream, stale_clause, Entry.trending_json.is_not(None),
            ).values(trending_json=None).execution_options(synchronize_session=False))
        session.execute(update(Entry).where(
            stream, present, Entry.absent_since.is_not(None),
        ).values(absent_since=None).execution_options(synchronize_session=False))
        session.execute(update(Entry).where(
            stream, ~present, Entry.absent_since.is_(None),
        ).values(absent_since=now).execution_options(synchronize_session=False))
    eligible = select(FeedItem.id).where(
        FeedItem.id == Entry.item_id, FeedItem.state.in_(("read", "dismissed")),
        ~FeedItem.bookmarked,
    ).exists()
    removed = session.scalars(
        delete(Entry).where(
            stream, Entry.absent_since <= now - ABSENT_RETENTION, eligible,
        ).returning(Entry.item_id).execution_options(synchronize_session=False)
    ).all()
    if removed:
        _drop_orphans(session, removed, clear_reader=True)


def _load_candidates(session, subscription_id, observations):
    """Read narrow ownership pairs before loading each matching article exactly once."""
    aliases = _json_values(key for _, identity in observations for key in identity)
    guids = _json_values(entry.guid for entry, _ in observations)
    lookups = select(
        FeedItemKey.key, FeedItemKey.item_id, literal(False),
    ).where(FeedItemKey.key.in_(aliases)).union_all(
        select(Entry.guid, Entry.item_id, literal(True)).where(
            Entry.subscription_id == subscription_id, Entry.guid.in_(guids),
        )
    )
    keys, links = {}, {}
    for key, item_id, is_guid in session.execute(lookups):
        (links if is_guid else keys)[key] = item_id

    ids = _json_values(chain(keys.values(), links.values()))
    # Earliest surviving subscription owns the display metadata. A later feed
    # identifying the same work can contribute a link but cannot rewrite it.
    publisher = (
        select(Entry.subscription_id).where(Entry.item_id == FeedItem.id)
        .order_by(Entry.first_seen_at, Entry.subscription_id).limit(1).scalar_subquery()
    )
    items, publishers = {}, {}
    for item, owner in session.execute(select(FeedItem, publisher).where(FeedItem.id.in_(ids))):
        items[item.id] = item
        publishers[item.id] = owner or subscription_id

    indexed = defaultdict(set)
    for key, item_id in session.execute(
        select(FeedItemKey.key, FeedItemKey.item_id).where(FeedItemKey.item_id.in_(ids))
    ):
        indexed[item_id].add(key)
    # Older rows may have indexed the attachment or exceeded today's alias
    # budget. Trim them on contact, keeping the landing URL and paper IDs first.
    stale = set()
    for item_id, aliases in indexed.items():
        item = items[item_id]
        if item.pdf_url and item.url != item.pdf_url:
            stale.update(aliases & {"url:" + item.pdf_url})
        if len(aliases) > MAX_ALIASES:
            ranked = sorted(aliases - stale, key=lambda key: (
                key != "url:" + item.url, key.startswith("url:"), key,
            ))
            stale.update(ranked[MAX_ALIASES:])
    if stale:
        session.execute(delete(FeedItemKey).where(
            FeedItemKey.key.in_(_json_values(stale)),
        ).execution_options(synchronize_session=False))
        for key in stale:
            keys.pop(key, None)
        for aliases in indexed.values():
            aliases.difference_update(stale)
    return items, publishers, indexed, keys, links


def _ingest(
    session, subscription_id, entries, now, *, polling_urls, initial, initial_limit, incomplete,
    is_trending: bool = False,
):
    # A malformed feed can repeat a GUID. The first listing in feed order wins.
    unique = {}
    for entry in entries:
        unique.setdefault(entry.guid, entry)
    observations = [(entry, _identity(entry)) for entry in unique.values()]
    _reconcile_legacy_guids(session, subscription_id, unique.values())
    trending_by_guid = {}
    items, publishers, indexed, keys, links = _load_candidates(
        session, subscription_id, observations,
    )
    known_keys, known_links = set(keys), links.copy()
    versions = {key: item.version_digest for key, item in items.items()}
    identifiers = {
        key: json.loads(item.identifiers_json)[:MAX_ALIASES - 1] for key, item in items.items()
    }
    changed_ids = set()
    for index, (entry, identity) in enumerate(observations):
        # Prefer the local GUID, then a work identifier, then the landing link.
        # A new claim spanning multiple existing works never fuses their states.
        candidates = [
            links.get(entry.guid), *(keys.get(k) for k in identity[1:]), keys.get(identity[0]),
        ]
        item_id = next((
            key for key in candidates
            if key and _compatible(indexed[key].union(identifiers[key]), identity)
        ), None)
        if item_id is None:
            item_id = _id("fi")
            items[item_id] = FeedItem(
                id=item_id, first_seen_at=now - timedelta(microseconds=index),
                state="read" if initial and index >= initial_limit else "unread",
                bookmarked=False,
            )
            publishers[item_id] = subscription_id
            identifiers[item_id] = []
        item = items[item_id]
        previous = json.loads(item.extra_json or "{}")
        retired = _suppressed_endpoints(previous)
        suppressed = previous.get("_redacted_url_hashes", ())
        trending = _trending_json(entry.extra or {}, polling_urls)
        if trending and retired:
            parsed = _parse_trending_json(trending, retired)
            trending = _dump(_redact_endpoints(parsed.model_dump(), retired)) if parsed else None
        trending_by_guid[entry.guid] = trending
        # A re-observation must not restore a retired target or its identity key.
        blocked = _url_hash(entry.url) in suppressed or url_exposes_endpoint(entry.url, retired)
        for key in identity:
            if len(indexed[item_id]) >= MAX_ALIASES:
                break
            if blocked and key.startswith("url:"):
                continue
            if key not in keys:
                keys[key] = item_id
                indexed[item_id].add(key)
        if not blocked and publishers[item_id] == subscription_id and not (
            item.state == "dismissed" and not item.bookmarked
            and (not item.summary or item.first_seen_at <= now - TOMBSTONE_AGE)
        ):
            identifiers[item_id] = list(dict.fromkeys(
                [*identity[1:], *identifiers[item_id]]
            ))[:MAX_ALIASES - 1]
            if _apply_fields(
                entry, item, identifiers[item_id], polling_urls, subscription_id, previous, retired,
            ):
                changed_ids.add(item_id)
        item.last_seen_at = now
        links[entry.guid] = item_id

    new = items.keys() - versions.keys()
    session.add_all(items[key] for key in new)
    session.flush()
    _prune_translations(session, {
        key: items[key] for key, version in versions.items() if items[key].version_digest != version
    })
    if changed_ids:
        feed_search.replace_cards(session, changed_ids)
    if additions := [
        {"key": key, "item_id": item_id} for key, item_id in keys.items() if key not in known_keys
    ]:
        session.execute(insert(FeedItemKey), additions)
    if arrivals := [
        {"subscription_id": subscription_id, "guid": guid, "item_id": item_id,
         "first_seen_at": now, "trending_json": trending_by_guid.get(guid)}
        for guid, item_id in links.items() if guid not in known_links
    ]:
        session.execute(insert(Entry), arrivals)
    # Refresh per-stream trending metadata and re-point any reused contradictory GUID.
    existing_updates = []
    changed_items = set()
    for guid, old in known_links.items():
        if links[guid] != old:
            changed_items.add(old)
            existing_updates.append({
                "subscription_id": subscription_id, "guid": guid,
                "item_id": links[guid], "trending_json": trending_by_guid.get(guid),
            })
        elif guid in trending_by_guid:
            existing_updates.append({
                "subscription_id": subscription_id, "guid": guid,
                "trending_json": trending_by_guid[guid],
            })
    if existing_updates:
        session.execute(update(Entry), existing_updates)
    if changed_items:
        _drop_orphans(session, changed_items)
    _retain(
        session, subscription_id, now, observed=links.values(), observed_guids=unique.keys(),
        incomplete=incomplete, is_trending=is_trending,
    )
    new_unread = {key for key in new if items[key].state == "unread"}
    updated = sum(versions[k] != items[k].version_digest for k in versions)
    return len(new), updated, new_unread


def _publish(session, row, result: FetchResult, *, extra_polling_urls: set[str] | None = None):
    if result.discovered_feeds:
        raise ValueError("Choose a declared feed from the website preview.")
    now = utc_now()
    if result.not_modified:
        session.execute(update(FeedSubscription).where(FeedSubscription.id == row.id).values(
            last_fetched_at=now, last_status="ok", last_error=None, updated_at=row.updated_at,
            retry_after=None, retry_kind=None,
        ))
        _retain(session, row.id, now)
        return 0, 0, set()
    entries = result.entries
    initial = row.last_fetched_at is None
    if initial:
        # Record the whole bounded baseline so an identical 200 cannot turn
        # overflow into new arrivals. Existing shared articles keep their state.
        entries = sorted(entries, key=lambda e: e.published_at or datetime.min, reverse=True)
    row.last_fetched_at, row.last_status, row.last_error = now, "ok", None
    row.retry_after = None
    row.retry_kind = None
    config, complete = _stored_config(row.config_json)
    if not complete:
        raise FeedConflict("Repair the invalid feed configuration before refreshing.")
    rotated_urls: set[str] = set()
    if row.final_url and row.final_url != result.final_url:
        rotated_urls = _polling_urls(config.get("_previous_final_url"), row.final_url)
        config["_previous_final_url"] = row.final_url
        row.config_json = _dump(config)
    polling_urls = _polling_urls(
        config.get("url"), config.get("_previous_final_url"), result.final_url,
    )
    if extra_polling_urls:
        polling_urls = polling_urls | extra_polling_urls
    row.site_url, row.final_url = result.site_url, result.final_url
    row.etag, row.last_modified = result.etag, result.last_modified
    row.skipped_entries_count = result.skipped_count
    session.flush()
    limit = INITIAL_LINKS if row.adapter in {"page_links", "sitemap"} else INITIAL_ENTRIES
    is_trending = row.category == "trending" or row.adapter == "trending"
    outcome = _ingest(
        session, row.id, entries, now, polling_urls=polling_urls,
        initial=initial, initial_limit=limit, incomplete=result.incomplete,
        is_trending=is_trending,
    )
    if rotated_urls:
        linked_ids = session.scalars(select(Entry.item_id).where(
            Entry.subscription_id == row.id,
        )).all()
        _scrub_retired_endpoints(session, linked_ids, rotated_urls)
    return outcome


def _page_filters(
    subscription_id, knowledge_base_id, category, q, language=None, domain=None, group_id=None,
):
    if language:
        yield FeedItem.language == language
    if subscription_id or knowledge_base_id or category or domain or group_id:
        members = select(Entry.item_id)
        if subscription_id:
            members = members.where(Entry.subscription_id == subscription_id)
        if knowledge_base_id or category or domain or group_id:
            members = members.join(FeedSubscription)
        if group_id:
            members = members.where(FeedSubscription.group_id == group_id)
        if domain:
            members = members.where(FeedSubscription.domain == domain)
        if knowledge_base_id:
            members = members.where(FeedSubscription.knowledge_base_id == knowledge_base_id)
        if category:
            members = members.where(FeedSubscription.category == category)
        yield FeedItem.id.in_(members)
    if q and (query := q.strip()):
        yield or_(*(
            column.icontains(query, autoescape=True) for column in (
                FeedItem.title, FeedItem.summary, FeedItem.authors_json, FeedItem.venue,
                FeedItem.url, FeedItem.identifiers_json,
            )
        ))


_TABS = {
    "unread": FeedItem.state == "unread",
    "saved": FeedItem.bookmarked.is_(True),
    "all": FeedItem.state != "dismissed",
}


def _sort_columns(item):
    return func.coalesce(item.published_at, item.first_seen_at), item.first_seen_at, item.id


def _page(session, tab, filters, cursor, limit, polling_urls, *, group_id: str | None = None):
    visibility = []
    if polling_urls:
        endpoints = _json_values(polling_urls)
        for field in (FeedItem.url, FeedItem.canonical_url):
            # Older rows may still include a fragment. Filter before counting or seeking.
            without_fragment = func.substr(field, 1, func.instr(field + "#", "#") - 1)
            visibility.append(without_fragment.not_in(endpoints))
    filters = [*visibility, *filters]
    # Category navigation shows workspace totals, scoped to the active group when selected.
    # Tab counts follow the current filters. Both come back with the page, including an empty page.
    grouped_clauses = [_TABS["unread"], *visibility]
    if group_id is not None:
        grouped_clauses.append(FeedSubscription.group_id == group_id)
    grouped = (
        select(FeedSubscription.category, func.count(FeedItem.id.distinct()).label("unread"))
        .select_from(FeedSubscription)
        .join(Entry, Entry.subscription_id == FeedSubscription.id)
        .join(FeedItem, FeedItem.id == Entry.item_id)
        .where(*grouped_clauses)
        .group_by(FeedSubscription.category)
        .subquery()
    )
    by_category = select(func.json_group_object(grouped.c.category, grouped.c.unread))
    counts = select(
        *(func.count().filter(test).label(name) for name, test in _TABS.items()),
        by_category.scalar_subquery().label("by_category"),
    ).select_from(FeedItem).where(*filters).subquery()
    query = select(FeedItem).where(*filters, _TABS[tab])
    if cursor:
        try:
            date, seen, key = cursor.split("|", 2)
            sort_at, first_seen = datetime.fromisoformat(date), datetime.fromisoformat(seen)
            if not key or sort_at.tzinfo or first_seen.tzinfo:
                raise ValueError
        except ValueError as exc:
            raise ValueError("Invalid feed cursor.") from exc
        query = query.where(tuple_(*_sort_columns(FeedItem)) < (sort_at, first_seen, key))
    page = aliased(FeedItem, query.order_by(
        *(col.desc() for col in _sort_columns(FeedItem)),
    ).limit(limit + 1).subquery())
    # Counts survive a filter or a cursor yielding an empty page.
    rows = session.execute(
        select(page, counts).select_from(counts).outerjoin(page, true())
        .order_by(*(col.desc() for col in _sort_columns(page)))
    ).all()
    totals = dict(zip(_TABS, rows[0][1:-1], strict=True))
    totals["by_category"] = dict.fromkeys(get_args(FeedCategory), 0) | json.loads(rows[0][-1])
    items = [row[0] for row in rows[:limit] if row[0] is not None]
    next_cursor = None
    if len(rows) > limit:
        last = items[-1]
        sort_at = last.published_at or last.first_seen_at
        next_cursor = f"{sort_at.isoformat()}|{last.first_seen_at.isoformat()}|{last.id}"
    return items, next_cursor, totals


def _auto_reader_owner(item, extra, capability):
    if item.depth in _SHALLOW_DEPTHS and capability != "none":
        return extra.get("_url_owner")
    return None


def _enrich(
    session, items, *, polling_urls, target_language=None, active_subscription_id=None,
):
    ids = [item.id for item in items]
    if not ids:
        return []
    sources = defaultdict(list)
    seen_sources: set[tuple[str, str]] = set()
    automatic = set()
    trending_candidates: dict[str, list[tuple[bool, datetime, str, str]]] = defaultdict(list)
    rows = select(
        Entry.item_id, FeedSubscription.id, FeedSubscription.title, FeedSubscription.adapter,
        FeedSubscription.knowledge_base_id, FeedSubscription.category, FeedSubscription.enabled,
        FeedSubscription.reader_policy, Entry.trending_json, Entry.first_seen_at,
        Entry.absent_since,
    ).join(FeedSubscription).where(Entry.item_id.in_(ids))
    for (
        item_id, sub_id, title, adapter, target, category, enabled, policy, raw_trending, seen_at,
        absent_since,
    ) in session.execute(rows):
        if (item_id, sub_id) not in seen_sources:
            seen_sources.add((item_id, sub_id))
            if enabled and policy == "on_open":
                automatic.add((item_id, sub_id))
            sources[item_id].append({
                "subscription_id": sub_id, "title": title, "adapter": adapter,
                "knowledge_base_id": target, "category": category,
            })
        if raw_trending and absent_since is None:
            trending_candidates[item_id].append((
                sub_id != active_subscription_id if active_subscription_id is not None else False,
                seen_at, sub_id, raw_trending,
            ))
    trending_by_item: dict[str, FeedTrendingOut] = {}
    for item_id, candidates in trending_candidates.items():
        for _not_active, _seen_at, _sub_id, raw_trending in sorted(candidates, key=lambda c: c[:3]):
            parsed = _parse_trending_json(raw_trending, polling_urls)
            if parsed is not None:
                trending_by_item[item_id] = parsed
                break
    extras = {item.id: json.loads(item.extra_json) for item in items}
    matches = _matches(session, items)
    translations = {}
    if target_language:
        translations = _cached_translations(
            session, [_TranslationSource.card(item, extras[item.id]) for item in items],
            "card", target_language,
        )
    results = []
    for item in items:
        refs = sorted(sources[item.id], key=lambda s: (s["title"], s["subscription_id"]))
        extra = extras[item.id]
        _strip_polling_urls(extra, polling_urls)
        identifiers = json.loads(item.identifiers_json)
        url_redacted = (
            bool(extra.get("_redacted_url"))
            or url_exposes_endpoint(item.url, polling_urls)
            or url_exposes_endpoint(item.canonical_url, polling_urls)
        )
        safe_url = "" if url_redacted else item.url
        safe_canonical = "" if url_redacted else item.canonical_url
        capability = "none" if url_redacted else reader_capability_for(safe_url, identifiers, extra)
        owner = _auto_reader_owner(item, extra, capability)
        eligible = not url_redacted and (item.id, owner) in automatic
        pdf_url = item.pdf_url
        if pdf_url and url_exposes_endpoint(pdf_url, polling_urls):
            pdf_url = None
        results.append(FeedItemOut(
            id=item.id, url=safe_url, canonical_url=safe_canonical,
            host="" if url_redacted else (urlsplit(safe_url).hostname or ""),
            pdf_url=pdf_url, title=item.title,
            summary=item.summary, authors=json.loads(item.authors_json), venue=item.venue,
            identifiers=identifiers, published_at=_utc(item.published_at),
            language=item.language,
            confirmed_language=item.language if _has_confirmed_language(extra) else None,
            depth=item.depth,
            reader_capability=capability, auto_reader_eligible=eligible,
            auto_reader_subscription_id=owner if eligible else None,
            translation=translations.get(item.id),
            trending=trending_by_item.get(item.id),
            published_text=item.published_text, first_seen_at=_utc(item.first_seen_at),
            state=item.state, bookmarked=item.bookmarked, version_digest=item.version_digest,
            subscription_ids=[ref["subscription_id"] for ref in refs], sources=refs,
            categories=sorted({ref["category"] for ref in refs}),
            blocks=extra.get("_blocks", []), images=extra.get("_images", []),
            media=extra.get("_media", []), reading_minutes=extra.get("_reading_minutes"),
            has_reader_cache="_reader" in extra,
            library_matches=matches.get(item.id, []), extra=_publisher_extra(extra),
        ))
    if polling_urls:
        data = _redact_endpoints([item.model_dump() for item in results], polling_urls)
        return [FeedItemOut.model_validate(item) for item in data]
    return results


def _matches(session, items):
    return batch_library_matches(session, {
        item.id: FeedReference(item.id, item.version_digest) for item in items
    })


def _reader_digest(title, blocks):
    """Bind reader output to the whole stored document, including non-text blocks."""
    return _digest(_dump({"title": title, "blocks": blocks}))


@dataclass(frozen=True)
class _TranslationSource:
    item_id: str
    version: str
    digest: str
    language: FeedLanguage | None
    title: str
    generation: int
    explicit: bool
    summary: str = ""
    blocks: tuple[dict, ...] = ()
    truncated: bool = False
    summary_only: bool = False

    def already_in(self, target):
        return self.explicit and self.language == target

    @classmethod
    def card(cls, item: FeedItem, extra=None):
        if extra is None:
            extra = json.loads(item.extra_json)
        return cls(
            item.id, item.version_digest, card_source_digest(item.title, item.summary),
            item.language, item.title, extra.get("_cache_gen", 0),
            _has_confirmed_language(extra), summary=item.summary,
        )

    @classmethod
    def article(cls, item: FeedItem, source, extra=None):
        if extra is None:
            extra = json.loads(item.extra_json)
        summary_only = False
        if source == "reader":
            reader = extra.get("_reader")
            if not reader:
                raise LookupError("Reader preview is not cached yet.")
            title = reader.get("title") or item.title
            blocks = reader.get("blocks", [])
            digest = _reader_digest(title, blocks)
            language = reader.get("language") or item_language(title, "", blocks)
            explicit = reader.get("_language_explicit", False)
            truncated = reader.get("truncated", False)
        else:
            title = item.title
            blocks = extra.get("_blocks", [])
            if not has_article_text(blocks) and item.summary.strip():
                summary_only = True
                blocks = [{"kind": "paragraph", "text": item.summary}]
            digest = article_source_digest(blocks, title=title)
            language = item.language
            explicit = _has_confirmed_language(extra)
            truncated = extra.get("truncated", False)
        return cls(
            item.id, item.version_digest, digest,
            language, title, extra.get("_cache_gen", 0), explicit, blocks=tuple(blocks),
            truncated=truncated, summary_only=summary_only,
        )


def _prune_translations(session, items):
    if not items:
        return
    live = {}
    rows = select(FeedItemTranslation).options(load_only(
        FeedItemTranslation.item_id, FeedItemTranslation.scope, FeedItemTranslation.source_digest,
    )).where(
        FeedItemTranslation.item_id.in_(_json_values(items)),
    )
    for row in session.scalars(rows):
        if row.item_id not in live:
            item = items[row.item_id]
            extra = json.loads(item.extra_json)
            articles = {_TranslationSource.article(item, "feed", extra).digest}
            if extra.get("_reader"):
                articles.add(_TranslationSource.article(item, "reader", extra).digest)
            live[item.id] = {
                "card": {_TranslationSource.card(item, extra).digest}, "article": articles,
            }
        if row.source_digest not in live[row.item_id][row.scope]:
            session.delete(row)


def _translation_output(row: FeedItemTranslation, *, cached: bool) -> FeedTranslationOut:
    return FeedTranslationOut(
        item_id=row.item_id, scope=row.scope, target_language=row.target_language,
        source_digest=row.source_digest,
        source_language=row.source_language, cached=cached, model=row.model,
        created_at=_utc(row.created_at), truncated=row.truncated, **json.loads(row.body_json),
    )


def _cached_translations(session, sources, scope, target_language):
    if not sources:
        return {}
    keys = [(source.item_id, source.digest) for source in sources]
    rows = session.scalars(select(FeedItemTranslation).where(
        FeedItemTranslation.scope == scope, FeedItemTranslation.target_language == target_language,
        tuple_(FeedItemTranslation.item_id, FeedItemTranslation.source_digest).in_(keys),
    ))
    return {row.item_id: _translation_output(row, cached=True) for row in rows}


@contextmanager
def _claim_translations(session_id, sources, scope, target_language):
    """Reserve a batch atomically. Each caller finishes its own work before waiting for peers."""
    pending, claimed = {}, {}
    with _translation_lock:
        for source in sources:
            key = (
                session_id, source.item_id, source.version, source.generation,
                source.digest, scope, target_language,
            )
            if key not in _inflight_translations:
                _inflight_translations[key] = Future()
                claimed[key] = source
            pending[source.item_id] = _inflight_translations[key]
    try:
        yield pending, list(claimed.values())
    except BaseException as exc:
        for source in claimed.values():
            future = pending[source.item_id]
            if not future.done():
                future.set_exception(exc)
        raise
    finally:
        with _translation_lock:
            for key in claimed:
                del _inflight_translations[key]


class _ReaderMetadata(_HtmlMetadata):
    byline: str | None = None

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "meta" and not self.byline:
            attributes = dict(attrs)
            if (attributes.get("name") or "").casefold() == "author":
                self.byline = " ".join((attributes.get("content") or "").split())[:MAX_TITLE]


def _read_html(http: FeedHttp, url: str):
    unreadable = "This link is not a readable web page. Open the original or keep it in a library."
    response, final_url = http.get(url, accept="text/html, application/xhtml+xml")
    if response is None:
        raise ValueError(unreadable)
    content_type, media_type = _checked_response_type(response)
    if media_type not in {"text/html", "application/xhtml+xml"}:
        raise ValueError(unreadable)
    headers = Message()
    headers["Content-Type"] = content_type
    html, _ = _decode_text(response.body, declared_encoding=headers.get_content_charset())
    if "\x00" in html:
        raise ValueError(unreadable)
    reading = extract_structured_blocks_ex(
        html, final_url, max_chars=MAX_READER_CONTENT, max_blocks=MAX_READER_BLOCKS,
    )
    if not reading[2].strip():
        raise ValueError(unreadable)
    metadata = _ReaderMetadata()
    # Match the adapter's bounded markup allowance even on very large pages.
    markup_limit = MAX_READER_CONTENT * 8
    with suppress(AssertionError, ValueError):
        metadata.feed(html[:markup_limit])
        metadata.close()
    return (
        final_url, reading, metadata.title()[:MAX_TITLE], metadata.byline, extract_html_lang(html),
    )


def _verify_arxiv_html(requested: str, final_url: str):
    final = urlsplit(final_url)
    expected, actual = arxiv_resolver_number(requested), arxiv_resolver_number(final_url)
    if (
        final.scheme != "https" or final.hostname != "arxiv.org" or final.port not in (None, 443)
        or not final.path.startswith("/html/") or not expected or not actual
    ):
        raise ValueError("The redirect did not resolve to an arXiv HTML article.")
    work = ARXIV_NUMBER.fullmatch(expected)["work"]
    if (
        work.casefold() != ARXIV_NUMBER.fullmatch(actual)["work"].casefold()
        or (expected != work and expected.casefold() != actual.casefold())
    ):
        raise ValueError("The returned paper or version differs from the requested article.")


def _fetch_reader(http: FeedHttp, item: FeedItem) -> tuple[FeedReaderOut, bool]:
    ids, extra = json.loads(item.identifiers_json), json.loads(item.extra_json)
    kind = reader_capability_for(item.url, ids, extra)
    if kind == "none":
        raise ValueError("This entry has no readable public link.")
    if kind == "pmc_jats":
        xml_url = pmc_fulltext_url(ids, extra)
        try:
            response, final_url = http.get(xml_url, accept="application/xml, text/xml")
        except (FeedRateLimitError, WebCaptureTimeoutError):
            raise
        except WebCaptureFetchError as exc:
            if exc.status not in {204, 404, 410}:
                raise
            response = None
        if response is None:
            kind = "web"
        else:
            try:
                document = extract_jats_document(
                    response.body, final_url,
                    max_chars=MAX_READER_CONTENT, max_blocks=MAX_READER_BLOCKS,
                )
            except ValueError:
                kind = "web"
            else:
                if document.pmcid != urlsplit(xml_url).path.split("/")[-2]:
                    raise ValueError("The full text does not identify the requested PMC article.")
                if not document.has_body:
                    kind = "web"
                else:
                    blocks, images, text = document.blocks, document.images, document.text
                    minutes, truncated = document.reading_minutes, document.truncated
                    title, declared = document.title, document.language
                    byline = ", ".join(document.authors)[:MAX_TITLE]
    if kind == "web" and is_interstitial_url(item.url):
        raise ValueError("This entry has no readable public link.")
    if kind != "pmc_jats":
        url = arxiv_html_url(ids, extra) if kind == "arxiv_html" else item.url
        try:
            final_url, reading, title, byline, declared = _read_html(http, url)
            if kind == "arxiv_html":
                _verify_arxiv_html(url, final_url)
        except (FeedRateLimitError, WebCaptureTimeoutError, WebCaptureValidationError):
            raise
        except WebCaptureFetchError as exc:
            if kind == "arxiv_html" and exc.status in {404, 410}:
                raise ValueError(
                    "HTML version is unavailable for this arXiv paper. "
                    "Open the PDF or keep it in a library."
                ) from exc
            raise
        except ValueError as exc:
            if kind != "arxiv_html":
                raise
            raise ValueError(
                "HTML version is unavailable for this arXiv paper. "
                "Open the PDF or keep it in a library."
            ) from exc
        blocks, images, text, minutes, truncated = reading
    title = title or item.title
    language, explicit = detect_language_with_origin(title, "", blocks, explicit=declared)
    reader = FeedReaderOut(
        item_id=item.id, url=item.url, final_url=final_url, host=urlsplit(final_url).hostname or "",
        title=title, source_kind=kind, language=language,
        confirmed_language=language if explicit else None,
        byline=byline or ", ".join(json.loads(item.authors_json))[:MAX_TITLE] or None,
        blocks=list(blocks), images=list(images), word_count=len(text.split()),
        reading_minutes=minutes or 1, truncated=truncated,
    )
    return reader, explicit


def _reader_output(item, data, *, cached):
    fields = {key: value for key, value in data.items() if not key.startswith("_")}
    fields["confirmed_language"] = (
        fields.get("language") if data.get("_language_explicit") else None
    )
    retired = _suppressed_endpoints(json.loads(item.extra_json))
    if retired:
        if any(retired.exposes(fields.get(key)) for key in ("url", "final_url")):
            raise FeedConflict("The reader address is private.")
        _strip_polling_urls({"_reader": fields}, retired)
        fields = _redact_endpoints(fields, retired)
        fields["title"] = fields.get("title") or item.title
    reader = FeedReaderOut.model_validate({**fields, "cached": cached})
    # Redaction can turn text into a default field that the stored payload omits.
    stored = reader.model_dump(mode="json", exclude_defaults=True, include={"blocks"})
    reader.content_digest = _reader_digest(reader.title, stored.get("blocks", []))
    return reader


def _cached_article_blocks(item, extra, privacy: _FeedPrivacy):
    """Check cache ownership and integrity before using either local representation."""
    reader = extra.get("_reader")
    if not isinstance(reader, dict):
        reader = {}
    for data, blocks in ((reader, reader.get("blocks")), (extra, extra.get("_blocks"))):
        if not isinstance(blocks, list):
            continue
        if data is reader:
            if reader.get("item_id") != item.id or any(
                reader.get(k) and not privacy.url(reader[k]) for k in ("url", "final_url")
            ):
                continue
            digest = _reader_digest(reader.get("title") or item.title, blocks)
            if reader.get("content_digest") != digest:
                continue
        valid = []
        for block in blocks:
            with suppress(ValueError):
                valid.append(FeedContentBlockOut.model_validate(block).model_dump())
        if valid:
            if data is extra:
                digest = article_source_digest(valid, title=item.title)
            # The native block format also represents abstracts and descriptions.
            full_text = data is reader or item.depth == "body"
            yield valid, full_text, bool(data.get("truncated")), digest


@contextmanager
def _claim_reader(key):
    with _reader_lock:
        pending = _inflight_readers.get(key)
        owned = pending is None
        if owned:
            pending = _inflight_readers[key] = Future()
    try:
        yield pending, owned
    except BaseException as exc:
        if owned:
            pending.set_exception(exc)
        raise
    finally:
        if owned:
            with _reader_lock:
                del _inflight_readers[key]


class FeedService:
    def __init__(
        self, knowledge: KnowledgeService, captures: WebCaptureService, http: FeedHttp,
        *, workspace_root: str | None = None,
        bridge_provider: Callable[[], FeedBridgeConfig | None] | None = None,
        models: ModelGateway | None = None, settings_store: ServiceSettingsStore | None = None,
    ):
        self.knowledge = knowledge
        self.sessions = knowledge.sessions
        self.workspace_root = str(workspace_root or id(self.sessions))
        self.captures = captures
        self.http = http
        self.translator = FeedTranslator(models)
        self.settings_store = settings_store
        self._bridge_provider = bridge_provider or (lambda: self.http.bridge)
        self._poll_due_only = False

    def _snapshot_bridge(self) -> tuple[FeedBridgeConfig | None, int]:
        return feed_adapters.snapshot_bridge(self._bridge_provider)

    def _current_http(self, *, bridge_snapshot=None, **validators) -> FeedHttp:
        bridge, bridge_rev = (
            self._snapshot_bridge() if bridge_snapshot is None else bridge_snapshot
        )
        return replace(self.http, bridge=bridge, bridge_rev=bridge_rev, **validators)

    @contextmanager
    def _write(self):
        # Serialize the key lookup with publication, including concurrent polls
        # of different subscriptions that discovered the same paper.
        with session_scope(self.sessions) as session:
            session.info["feed_search_secrets"] = self._export_secrets
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            yield session

    def get_catalog(self) -> FeedCatalogOut:
        bridge = self._bridge_provider()
        return FeedCatalogOut(
            entries=list(load_catalog()), bridge_configured=bool(bridge and bridge.url),
        )

    def get_preferences(self) -> FeedPreferencesOut:
        if self.settings_store is None:
            return FeedPreferencesOut()
        return FeedPreferencesOut(**self.settings_store.feeds_preferences())

    def save_preferences(self, payload: FeedPreferencesInput) -> FeedPreferencesOut:
        if self.settings_store is None:
            raise ValueError("Feed preferences are unavailable in this workspace.")
        return FeedPreferencesOut(**self.settings_store.save_feeds_preferences(
            **payload.model_dump(exclude_none=True),
        ))

    def list_subscriptions(self) -> list[FeedSubscriptionOut]:
        with self.sessions() as session:
            return _subscriptions(session)

    def list_groups(self) -> list[FeedGroupOut]:
        with self.sessions() as session:
            return _groups(session)

    def create_group(self, payload: FeedGroupCreateInput) -> FeedGroupOut:
        name_key = _group_name_key(payload.name)
        with self._write() as session:
            _validate_target(session, payload.knowledge_base_id)
            if session.scalar(select(FeedGroup.id).where(FeedGroup.name_key == name_key)):
                raise FeedConflict("A group with this name already exists.")
            max_pos = session.scalar(select(func.max(FeedGroup.position)))
            group = FeedGroup(
                id=_id("fgrp"),
                name=payload.name,
                name_key=name_key,
                position=0 if max_pos is None else max_pos + 1,
                knowledge_base_id=payload.knowledge_base_id,
                focus=payload.focus,
            )
            session.add(group)
            session.flush()
            return _groups(session, group.id)[0]

    def update_group(self, group_id: str, payload: FeedGroupUpdateInput) -> FeedGroupOut:
        with self._write() as session:
            group = session.get(FeedGroup, group_id)
            if not group:
                raise LookupError("Group not found.")
            if payload.name is not None:
                name_key = _group_name_key(payload.name)
                duplicate = session.scalar(select(FeedGroup.id).where(
                    FeedGroup.name_key == name_key, FeedGroup.id != group_id,
                ))
                if duplicate:
                    raise FeedConflict("A group with this name already exists.")
                group.name = payload.name
                group.name_key = name_key
            if payload.position is not None:
                group.position = payload.position
            if payload.clear_knowledge_base:
                group.knowledge_base_id = None
            elif payload.knowledge_base_id is not None:
                _validate_target(session, payload.knowledge_base_id)
                group.knowledge_base_id = payload.knowledge_base_id
            if payload.clear_focus:
                group.focus = None
            elif payload.focus is not None:
                group.focus = payload.focus
            session.flush()
            return _groups(session, group_id)[0]

    def delete_group(self, group_id: str) -> None:
        with self._write() as session:
            group = session.get(FeedGroup, group_id)
            if not group:
                raise LookupError("Group not found.")
            session.delete(group)

    def preview_subscription(self, payload: FeedPreviewInput) -> FeedPreviewOut:
        http = self._current_http()
        if "bridgeOrigin" in payload.config:
            _bridge_origin(http.bridge, payload.config, preview=True)
        if payload.adapter in {"auto", "rss_atom"}:
            config = ADAPTERS["auto"].normalize(payload.config)
            result = discover_and_preview(
                config["url"], http, include_common_paths=payload.include_common_paths,
                allow_bridge_radar=payload.allow_bridge_radar,
            )
        else:
            adapter = ADAPTERS[payload.adapter]
            config = adapter.normalize(payload.config)
            result = adapter.fetch(config, http, discover=True)
        resolved = result.resolved_config or config
        if result.adapter == "rsshub":
            resolved = {**resolved, "bridgeOrigin": _bridge_origin(http.bridge, payload.config)}
        preview_polling = _polling_urls(resolved.get("url"), result.final_url)
        entries_out = []
        for entry in result.entries[:5]:
            entry_out = FeedPreviewEntryOut.model_validate(replace(
                entry, published_at=_utc(entry.published_at),
                language=item_language(
                    entry.title, entry.summary, entry.blocks, explicit=entry.language,
                ),
            ))
            entry_out.trending = _extract_trending(
                (entry.extra or {}).get("_trending"), preview_polling,
            )
            entries_out.append(entry_out)
        return FeedPreviewOut(
            adapter=result.adapter or payload.adapter, suggested_title=result.title,
            site_url=result.site_url, final_url=result.final_url,
            suggested_category=result.suggested_category,
            discovery_method=result.discovery_method, warning=result.warning,
            resolved_config=resolved,
            discovered_feeds=[
                FeedDiscoveredLinkOut.model_validate(link) for link in result.discovered_feeds
            ],
            skipped_count=result.skipped_count,
            entries=entries_out,
        )

    def create_subscription(self, payload: FeedSubscriptionInput) -> FeedSubscriptionOut:
        create_group = getattr(payload, "create_group", None)
        if create_group is not None and payload.group_id is not None:
            raise ValueError("Choose an existing group or create a new one.")
        bridge_snapshot = self._snapshot_bridge()
        config, fingerprint = _config(payload, bridge_snapshot[0])
        if payload.catalog_id is not None and not _matches_catalog_preset(
            payload.catalog_id, payload.adapter, config,
        ):
            payload = payload.model_copy(update={"catalog_id": None})
        with self.sessions() as session:
            _validate_target(session, payload.knowledge_base_id)
            if create_group is not None:
                _validate_target(session, create_group.knowledge_base_id)
                new_group_key = _group_name_key(create_group.name)
                if session.scalar(select(FeedGroup.id).where(FeedGroup.name_key == new_group_key)):
                    raise FeedConflict("A group with this name already exists.")
            else:
                _validate_group(session, payload.group_id)
            _check_duplicate(session, fingerprint, config)
        http = self._current_http(bridge_snapshot=bridge_snapshot)
        if payload.adapter == "rsshub":
            _bridge_origin(http.bridge, config)
        result = ADAPTERS[payload.adapter].fetch(config, http, discover=False)
        row = _new_subscription(
            payload, config, fingerprint, result.title, result.suggested_category,
        )
        with self._write() as session:
            if payload.adapter == "rsshub":
                current_bridge, current_bridge_rev = self._snapshot_bridge()
                if (
                    current_bridge_rev != bridge_snapshot[1]
                    or current_bridge != bridge_snapshot[0]
                ):
                    raise FeedConflict(
                        "The RSSHub bridge settings changed. Reload and try again."
                    )
                _bridge_origin(current_bridge, config)
            _validate_target(session, payload.knowledge_base_id)
            if create_group is not None:
                _validate_target(session, create_group.knowledge_base_id)
                new_group_key = _group_name_key(create_group.name)
                if session.scalar(select(FeedGroup.id).where(FeedGroup.name_key == new_group_key)):
                    raise FeedConflict("A group with this name already exists.")
                max_pos = session.scalar(select(func.max(FeedGroup.position)))
                new_group = FeedGroup(
                    id=_id("fgrp"),
                    name=create_group.name,
                    name_key=new_group_key,
                    position=0 if max_pos is None else max_pos + 1,
                    knowledge_base_id=create_group.knowledge_base_id,
                    focus=create_group.focus,
                )
                session.add(new_group)
                session.flush()
                row.group_id = new_group.id
            else:
                _validate_group(session, payload.group_id)
            _check_duplicate(session, fingerprint, config)
            session.add(row)
            _publish(session, row, result)
            return _subscriptions(session, row.id)[0]

    @staticmethod
    def _apply_subscription_metadata(
        session, row: FeedSubscription, payload: FeedSubscriptionUpdateInput,
    ) -> None:
        if payload.title is not None:
            if not payload.title.strip():
                raise ValueError("Enter a subscription title.")
            row.title = payload.title.strip()
        if payload.category is not None:
            row.category = payload.category
        if payload.reader_policy is not None:
            row.reader_policy = payload.reader_policy
        if payload.clear_group:
            row.group_id = None
        elif payload.group_id is not None:
            _validate_group(session, payload.group_id)
            row.group_id = payload.group_id
        if payload.clear_knowledge_base:
            row.knowledge_base_id = None
        elif payload.knowledge_base_id is not None:
            _validate_target(session, payload.knowledge_base_id)
            row.knowledge_base_id = payload.knowledge_base_id
        if payload.refresh_interval_minutes is not None:
            row.refresh_interval_minutes = payload.refresh_interval_minutes
        if payload.enabled is not None:
            row.enabled = payload.enabled

    @staticmethod
    def _validate_subscription_update(payload: FeedSubscriptionUpdateInput) -> None:
        if payload.clear_group and payload.group_id is not None:
            raise ValueError("Choose a group or clear it.")
        if payload.clear_knowledge_base and payload.knowledge_base_id is not None:
            raise ValueError("Choose a library or clear it.")
        if payload.title is not None and not payload.title.strip():
            raise ValueError("Enter a subscription title.")

    def update_subscription(
        self, subscription_id: str, payload: FeedSubscriptionUpdateInput,
    ) -> FeedSubscriptionOut:
        self._validate_subscription_update(payload)
        if payload.config is None:
            with self._write() as session:
                row = session.get(FeedSubscription, subscription_id)
                if not row:
                    raise LookupError("Feed not found.")
                if payload.expected_revision is not None and (
                    payload.expected_revision != row.edit_version
                ):
                    raise FeedConflict(
                        "This subscription changed. Reload it before saving your edits."
                    )
                self._apply_subscription_metadata(session, row, payload)
                row.edit_version += 1
                session.flush()
                return _subscriptions(session, subscription_id)[0]

        with self.sessions() as session:
            before = session.get(FeedSubscription, subscription_id)
            if not before:
                raise LookupError("Feed not found.")
            if payload.expected_revision is not None and (
                payload.expected_revision != before.edit_version
            ):
                raise FeedConflict(
                    "This subscription changed. Reload it before saving your edits."
                )
            _validate_target(session, payload.knowledge_base_id)
            _validate_group(session, payload.group_id)
            adapter = before.adapter
            before_poll_rev = _poll_revision(before)
            before_fingerprint = before.config_fingerprint
            before_edit_version = before.edit_version
            before_generation = before.config_generation
            before_retry_after = before.retry_after
            old_config, complete = _stored_config(before.config_json)
            old_final_url = before.final_url
            before_bridge, before_bridge_rev = self._snapshot_bridge()
            config, fingerprint = _config_for_adapter(adapter, payload.config, before_bridge)
            _check_duplicate(session, fingerprint, config, exclude_id=subscription_id)

        if complete and fingerprint == before_fingerprint:
            with self._write() as session:
                row = session.get(FeedSubscription, subscription_id)
                if not row:
                    raise LookupError("Feed not found.")
                if (
                    row.edit_version != before_edit_version
                    or row.config_generation != before_generation
                    or row.config_fingerprint != before_fingerprint
                    or (
                        payload.expected_revision is not None
                        and payload.expected_revision != row.edit_version
                    )
                ):
                    raise FeedConflict(
                        "This subscription changed. Reload it before saving your edits."
                    )
                _check_duplicate(session, fingerprint, config, exclude_id=subscription_id)
                self._apply_subscription_metadata(session, row, payload)
                row.edit_version += 1
                session.flush()
                return _subscriptions(session, subscription_id)[0]

        if payload.expected_revision is None:
            raise FeedConflict(
                "Provide the current expectedRevision before replacing this stream."
            )
        if not payload.confirm_replace:
            raise FeedConflict(
                "Changing the source replaces this stream's unstarred history. "
                "Confirm to verify and replace."
            )
        now = utc_now()
        if _manual_retry_blocked(before, now):
            wait_seconds = max(1, int((before_retry_after - now).total_seconds()))
            raise FeedRateLimitError(
                "This publisher asked us to wait before retrying.", wait_seconds,
            )

        http = replace(self.http, bridge=before_bridge, bridge_rev=before_bridge_rev)
        if adapter == "rsshub":
            _bridge_origin(http.bridge, config)
        result = ADAPTERS[adapter].fetch(config, http, discover=False)
        if result.discovered_feeds:
            raise ValueError("Choose a declared feed from the website preview.")
        old_polling_urls = _polling_urls(
            old_config.get("url"), old_config.get("_previous_final_url"), old_final_url,
        )

        with self._write() as session:
            row = session.get(FeedSubscription, subscription_id)
            if not row:
                raise LookupError("Feed not found.")
            current_bridge, current_bridge_rev = self._snapshot_bridge()
            bridge_changed = (
                adapter == "rsshub"
                and (current_bridge_rev != before_bridge_rev or current_bridge != before_bridge)
            )
            if (
                row.edit_version != before_edit_version
                or row.config_generation != before_generation
                or _poll_revision(row) != before_poll_rev
                or payload.expected_revision != row.edit_version
                or bridge_changed
            ):
                raise FeedConflict(
                    "This subscription changed. Reload it before saving your edits."
                )
            if adapter == "rsshub":
                _bridge_origin(before_bridge, config)
            _check_duplicate(session, fingerprint, config, exclude_id=subscription_id)
            row_old_config, _ = _stored_config(row.config_json)
            bridges = _retiring_bridges(session, row, row_old_config, config)
            old_polling_urls = old_polling_urls | _polling_urls(
                row_old_config.get("url"), row_old_config.get("_previous_final_url"),
                row.final_url,
            )
            self._apply_subscription_metadata(session, row, payload)
            # Clear catalog preset binding (and preset-inherited domain) on any config divergence.
            if row.catalog_id is not None and not _matches_catalog_preset(
                row.catalog_id, adapter, config,
            ):
                preset = catalog_by_id(row.catalog_id)
                if preset and row.domain == preset.domain:
                    row.domain = None
                row.catalog_id = None
            detached_ids = session.scalars(delete(Entry).where(
                Entry.subscription_id == row.id,
            ).returning(Entry.item_id)).all()
            row.config_json = _dump(config)
            row.config_fingerprint = fingerprint
            row.site_url = None
            row.final_url = None
            row.etag = None
            row.last_modified = None
            row.last_error = None
            row.retry_after = None
            row.retry_kind = None
            row.skipped_entries_count = 0
            row.last_fetched_at = None
            row.edit_version += 1
            row.config_generation += 1
            session.flush()
            _publish(session, row, result, extra_polling_urls=old_polling_urls)
            if detached_ids:
                _drop_orphans(session, detached_ids)
            _scrub_retired_endpoints(session, detached_ids, old_polling_urls, bridges=bridges)
            return _subscriptions(session, subscription_id)[0]

    def delete_subscription(self, subscription_id: str):
        with self._write() as session:
            row = session.get(FeedSubscription, subscription_id)
            if not row:
                raise LookupError("Feed not found.")
            old_config, _ = _stored_config(row.config_json)
            bridges = _retiring_bridges(session, row, old_config)
            retired_urls = _polling_urls(
                old_config.get("url"), old_config.get("_previous_final_url"), row.final_url,
            )
            removed = session.scalars(delete(Entry).where(
                Entry.subscription_id == subscription_id,
            ).returning(Entry.item_id)).all()
            session.delete(row)
            if removed:
                _drop_orphans(session, removed)
            _scrub_retired_endpoints(session, removed, retired_urls, bridges=bridges)

    def _schedule_poll(
        self, pool: ThreadPoolExecutor, before: FeedSubscription, eligible,
        previous_initial: Future | None,
    ) -> Future | None:
        key = (self.workspace_root, before.id)

        def poll():
            try:
                publish_after = previous_initial if before.last_fetched_at is None else None
                return self._refresh(before, publish_after)
            finally:
                with _poll_lock:
                    del _inflight_polls[key]

        while before is not None:
            revision = _poll_revision(before)
            with _poll_lock:
                running = _inflight_polls.get(key)
                if running is None:
                    future = pool.submit(poll)
                    _inflight_polls[key] = revision, future
                    return future
                active, future = running
                if active == revision:
                    return future
            # Wait without holding the registry lock or a database connection.
            # A prior poll may have satisfied the due filter or set a backoff.
            wait((future,))
            with self.sessions() as session:
                before = session.scalar(eligible.where(FeedSubscription.id == before.id))
        return None

    def _refresh(self, before, publish_after: Future | None = None):
        revision = _poll_revision(before)
        title = before.title
        due_only = self._poll_due_only

        def current(session):
            nonlocal title
            row = session.get(FeedSubscription, before.id)
            if row and row.enabled and _poll_revision(row) == revision:
                title = row.title
                return row
            return None

        def outcome(
            status, added=0, updated=0, new_unread=None, *,
            error=None, retry_after=None, retry_kind=None,
        ):
            ids = new_unread or set()
            return FeedRefreshResultOut(
                subscription_id=before.id, title=title, status=status, added=added,
                new_unread=len(ids), error=error, retry_after=_utc(retry_after),
                retry_kind=retry_kind,
            ), updated, ids

        try:
            try:
                # Recheck queued work at dispatch. Release the connection before HTTP.
                with self.sessions() as session:
                    row = current(session)
                    if not row:
                        return outcome("unchanged")
                    now = utc_now()
                    if (
                        row.retry_after and row.retry_after > now
                        and (due_only or _manual_retry_blocked(row, now))
                    ):
                        return outcome(
                            "waiting", retry_after=row.retry_after, retry_kind=row.retry_kind,
                        )
                    etag, last_modified = row.etag, row.last_modified
                    if (etag or last_modified) and _needs_rehydration(session, row.id):
                        # Keep the saved validators intact until a full response succeeds.
                        etag = last_modified = None
                config = _subscription_config(before)
                http = self._current_http(
                    final_url=before.final_url, etag=etag, last_modified=last_modified,
                )
                origin = _bridge_origin(http.bridge, config) if before.adapter == "rsshub" else None
                result = ADAPTERS[before.adapter].fetch(config, http, discover=False)
            finally:
                # First publication determines shared items' unread state. Even a
                # skipped or failed poll must keep later publications in order.
                if publish_after is not None:
                    wait((publish_after,))
            with self._write() as session:
                row = current(session)
                if not row:
                    return outcome("unchanged")
                if row.adapter == "rsshub":
                    current_bridge, current_bridge_rev = self._snapshot_bridge()
                    if current_bridge_rev != http.bridge_rev or current_bridge != http.bridge:
                        return outcome("unchanged")
                if origin and "bridgeOrigin" not in config:
                    config["bridgeOrigin"] = origin
                    row.config_json = _dump(config)
                    row.config_fingerprint = _fingerprint(row.adapter, config)
                status = "unchanged" if result.not_modified else "ok"
                return outcome(status, *_publish(session, row, result))
        except (WebCaptureError, ValueError, OSError, SQLAlchemyError) as exc:
            message = (
                str(exc)[:400] if isinstance(exc, (WebCaptureError, ValueError)) else _POLL_ERROR
            )
            retry_kind = "publisher" if isinstance(exc, FeedRateLimitError) else "automatic"
            try:
                with self._write() as session:
                    row = current(session)
                    if not row:
                        return outcome("unchanged")
                    row.last_status = "error"
                    row.last_error = message
                    if isinstance(exc, FeedRateLimitError):
                        delay = min(86_400, max(60, exc.retry_after_seconds))
                    else:
                        # Retry after at least five minutes and at most an hour.
                        delay = min(max(300, row.refresh_interval_minutes * 60), 3600)
                    retry_after = utc_now() + timedelta(seconds=delay)
                    row.retry_after = retry_after
                    row.retry_kind = retry_kind
            except SQLAlchemyError:
                return outcome("error", error=_POLL_ERROR, retry_kind=retry_kind)
            return outcome("error", error=message, retry_after=retry_after, retry_kind=retry_kind)

    def refresh_subscriptions(
        self, subscription_id: str | None = None, *, due_only: bool = False,
        category: str | None = None, group_id: str | None = None,
    ) -> FeedRefreshOut:
        with self.sessions() as session:
            if group_id is not None:
                _validate_group(session, group_id)
            query = select(FeedSubscription).where(FeedSubscription.enabled)
            if subscription_id is not None:
                query = query.where(FeedSubscription.id == subscription_id)
            if category is not None:
                query = query.where(FeedSubscription.category == category)
            if group_id is not None:
                query = query.where(FeedSubscription.group_id == group_id)
            if due_only:
                now = utc_now()
                interval = FeedSubscription.refresh_interval_minutes
                interval_days = cast(interval, Float) / 1440.0
                last = FeedSubscription.last_fetched_at
                retry = FeedSubscription.retry_after
                query = query.where(
                    interval > 0, or_(retry.is_(None), retry <= now),
                    or_(
                        last.is_(None), func.julianday(last) + interval_days <= func.julianday(now),
                    ),
                )
            rows = session.scalars(query.order_by(
                FeedSubscription.created_at, FeedSubscription.id,
            )).all()
            if subscription_id is not None and not rows and not session.get(
                FeedSubscription, subscription_id,
            ):
                raise LookupError("Feed not found.")
        previous_due_only = self._poll_due_only
        self._poll_due_only = due_only
        try:
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="feeds") as pool:
                polls = []
                previous_initial = None
                for row in rows:
                    poll = self._schedule_poll(pool, row, query, previous_initial)
                    if poll is not None:
                        polls.append(poll)
                        if row.last_fetched_at is None:
                            previous_initial = poll
                outcomes = [poll.result() for poll in polls]
        finally:
            self._poll_due_only = previous_due_only
        results = [row for row, _, _ in outcomes]
        new_unread = {key for _, _, ids in outcomes for key in ids}
        return FeedRefreshOut(
            refreshed=sum(row.status in {"ok", "unchanged"} for row in results),
            added=sum(row.added for row in results),
            updated=sum(updated for _, updated, _ in outcomes), new_unread=len(new_unread),
            unchanged=sum(row.status == "unchanged" for row in results),
            failed=sum(row.status == "error" for row in results), results=results,
        )

    def list_items(
        self, *, tab="unread", subscription_id=None, knowledge_base_id=None, q=None,
        category: str | None = None, group_id: str | None = None, cursor=None, limit=40,
        paired_device: bool = False,
        language: FeedLanguage | None = None, domain: FeedDomain | None = None,
        target_language: FeedTargetLanguage | None = None,
    ) -> FeedItemsPageOut:
        if tab not in _TABS or not 1 <= limit <= 100:
            raise ValueError("Invalid feed tab or page size.")
        with self.sessions() as session:
            session.connection().exec_driver_sql("BEGIN")
            filters = list(_page_filters(
                subscription_id, knowledge_base_id, category, q, language, domain,
                group_id=group_id,
            ))
            endpoints = _workspace_polling_urls(session) if paired_device else set()
            items, next_cursor, counts = _page(
                session, tab, filters, cursor, limit, endpoints, group_id=group_id,
            )
            return FeedItemsPageOut(
                items=_enrich(
                    session, items, polling_urls=endpoints, target_language=target_language,
                    active_subscription_id=subscription_id,
                ),
                next_cursor=next_cursor, counts=counts, has_model=self.translator.has_model,
            )

    def _store_translations(self, sources, scope, target_language, bodies, model, source):
        """Recheck eligibility and publish all translated fields in one short transaction."""
        with self._write() as session:
            items = {item.id: item for item in session.scalars(select(FeedItem).where(
                FeedItem.id.in_([s.item_id for s in sources]),
            ))}
            rows = []
            for original in sources:
                item = items.get(original.item_id)
                if not item:
                    raise FeedConflict("This entry was removed during translation.")
                extra = json.loads(item.extra_json)
                if extra.get("_cache_gen", 0) != original.generation:
                    raise FeedConflict("This entry's cache was cleared during translation.")
                if scope == "card":
                    valid = card_source_digest(item.title, item.summary) == original.digest
                else:
                    if source == "reader" and not extra.get("_reader"):
                        raise FeedConflict("The reader preview expired during translation.")
                    current = _TranslationSource.article(item, source, extra)
                    valid = (
                        current.version == original.version and current.digest == original.digest
                    )
                if not valid or (
                    item.state == "dismissed" and not item.bookmarked
                    and item.first_seen_at <= utc_now() - TOMBSTONE_AGE
                ):
                    raise FeedConflict("This entry changed. Review it again before translating.")
                body = _redact_endpoints(bodies[item.id], _suppressed_endpoints(extra))
                rows.append(FeedItemTranslation(
                    item_id=item.id, scope=scope, source_digest=original.digest,
                    target_language=target_language, source_language=original.language,
                    body_json=_dump(body), model=model, truncated=original.truncated,
                    created_at=utc_now(),
                ))
            _prune_translations(session, items)
            # BEGIN IMMEDIATE protects the final cache check from other workspace processes.
            saved = _cached_translations(session, sources, scope, target_language)
            for row in rows:
                if row.item_id not in saved:
                    session.add(row)
                    saved[row.item_id] = _translation_output(row, cached=False)
            if scope == "card":
                feed_search.replace_cards(session, (
                    r.item_id for r in saved.values() if not r.cached
                ))
        return saved

    def _translate(self, sources, scope, target_language, *, source="feed"):
        with _claim_translations(
            id(self.sessions), sources, scope, target_language,
        ) as (pending, claimed):
            # Check after reserving so a just-finished batch also satisfies late arrivals.
            with self.sessions() as session:
                cached = _cached_translations(session, claimed, scope, target_language)
                missing = [s for s in claimed if s.item_id not in cached]
                endpoints = _workspace_polling_urls(session) if missing else set()
            for key, result in cached.items():
                pending[key].set_result(result)
            if missing:
                if scope == "card":
                    cards, model = self.translator.translate_cards(
                        _redact_endpoints(
                            [(s.item_id, s.title, s.summary) for s in missing], endpoints,
                        ), target_language,
                    )
                    bodies = {
                        key: {"title": title, "summary": summary}
                        for key, (title, summary) in cards.items()
                    }
                else:
                    article, = missing
                    safe_title, safe_blocks = _redact_endpoints(
                        (article.title, article.blocks), endpoints,
                    )
                    title, blocks, model = self.translator.translate_article(
                        safe_blocks, target_language, title=safe_title, ref=article.item_id,
                    )
                    body = {"title": title, "blocks": blocks}
                    if article.summary_only:
                        body["summary"] = "\n".join(block["text"] for block in blocks)
                    bodies = {article.item_id: body}
                saved = self._store_translations(
                    missing, scope, target_language, bodies, model, source,
                )
                for key, result in saved.items():
                    pending[key].set_result(result)
            return [future.result() for future in pending.values()]

    def translate_cards(
        self, item_ids: list[str], target_language: FeedTargetLanguage,
        expected_digests: dict[str, str] | None = None,
    ) -> FeedCardTranslationBatchOut:
        ids = list(dict.fromkeys(item_ids))
        with self.sessions() as session:
            session.connection().exec_driver_sql("BEGIN")
            items = {item.id: item for item in session.scalars(
                select(FeedItem).where(FeedItem.id.in_(_json_values(ids))),
            )}
            endpoints = _workspace_polling_urls(session)
            skipped = []
            sources = []
            for key in ids:
                item = items.get(key)
                source = _TranslationSource.card(item) if item else None
                if (
                    not source or source.already_in(target_language)
                    or (expected_digests and expected_digests.get(key) != source.digest)
                    or not (source.title.strip() or source.summary.strip())
                ):
                    skipped.append(key)
                else:
                    sources.append(replace(
                        source,
                        title=_redact_endpoints(source.title, endpoints),
                        summary=_redact_endpoints(source.summary, endpoints),
                    ))
        return FeedCardTranslationBatchOut(
            translations=self._translate(sources, "card", target_language), skipped_ids=skipped,
        )

    async def translate_article(
        self, item_id: str, payload: FeedArticleTranslationInput,
    ) -> FeedTranslationOut:
        if payload.source == "reader" and payload.expected_content_digest is None:
            await self.load_reader(item_id, payload.expected_version)

        def translate():
            with self.sessions() as session:
                session.connection().exec_driver_sql("BEGIN")
                item = session.get(FeedItem, item_id)
                if not item:
                    raise LookupError("Feed item not found.")
                if payload.expected_version is not None and (
                    item.version_digest != payload.expected_version
                ):
                    raise FeedConflict("This entry changed. Review it again before translating.")
                extra = json.loads(item.extra_json)
                if payload.source == "reader" and not extra.get("_reader"):
                    raise FeedConflict("This preview expired. Open the reader again.")
                article = _TranslationSource.article(item, payload.source, extra)
                if payload.expected_content_digest is not None and (
                    article.digest != payload.expected_content_digest
                ):
                    raise FeedConflict("This text changed. Review it again before translating.")
                endpoints = _workspace_polling_urls(session)
                article = replace(
                    article,
                    title=_redact_endpoints(article.title, endpoints),
                    blocks=tuple(_redact_endpoints(article.blocks, endpoints)),
                )
            if article.already_in(payload.target_language):
                raise ValueError("This entry is already in the selected language.")
            translated, = self._translate(
                [article], "article", payload.target_language, source=payload.source,
            )
            return translated

        return await asyncio.to_thread(translate)

    def get_cached_translation(
        self, item_id: str, *, scope: Literal["card", "article"],
        target_language: FeedTargetLanguage, source: Literal["feed", "reader"] = "feed",
        paired_device: bool = False,
    ) -> FeedTranslationOut:
        with self.sessions() as session:
            session.connection().exec_driver_sql("BEGIN")
            item = session.get(FeedItem, item_id)
            if not item:
                raise LookupError("Feed item not found.")
            if scope == "card":
                original = _TranslationSource.card(item)
            else:
                original = _TranslationSource.article(item, source)
            hit = _cached_translations(session, [original], scope, target_language).get(item_id)
            if not hit:
                raise LookupError("Translation is not cached yet.")
            if paired_device:
                return FeedTranslationOut.model_validate(
                    _redact_endpoints(hit.model_dump(), _workspace_polling_urls(session)),
                )
            return hit

    def update_state(self, payload: FeedItemStateInput) -> dict[str, int]:
        fields = payload.model_dump(exclude={"item_ids"}, exclude_none=True)
        if not fields:
            raise ValueError("Choose a reading state or bookmark setting.")
        with self._write() as session:
            changed = session.execute(update(FeedItem).where(
                FeedItem.id.in_(_json_values(payload.item_ids)),
            ).values(**fields).execution_options(synchronize_session=False))
            if payload.bookmarked is False:
                _drop_orphans(session, payload.item_ids)
            return {"updated": changed.rowcount}

    async def load_reader(
        self, item_id: str, expected_version: str | None = None, *,
        mode: Literal["manual", "cache_only", "on_open"] = "manual",
        subscription_id: str | None = None,
    ) -> FeedReaderOut:
        conflict = "This item changed. Review it again before reading."

        def read_item():
            with self.sessions() as session:
                item = session.get(FeedItem, item_id)
                if not item:
                    raise LookupError("Feed item not found.")
                if expected_version is not None and expected_version != item.version_digest:
                    raise FeedConflict(conflict)
                extra = json.loads(item.extra_json)
                cached = extra.get("_reader")
                if not cached and mode == "cache_only":
                    raise LookupError("Reader preview is not cached yet.")
                capability = reader_capability_for(
                    item.url, json.loads(item.identifiers_json), extra,
                )
                if mode == "on_open":
                    permitted = select(Entry.item_id).join(FeedSubscription).where(
                        Entry.item_id == item_id, Entry.subscription_id == subscription_id,
                        FeedSubscription.reader_policy == "on_open", FeedSubscription.enabled,
                    ).limit(1)
                    if (
                        not subscription_id
                        or subscription_id != _auto_reader_owner(item, extra, capability)
                        or not session.scalar(permitted)
                    ):
                        raise LookupError("Automatic reading is unavailable for this entry.")
                key = (
                    id(self.sessions), item_id, item.version_digest, capability,
                    extra.get("_cache_gen", 0),
                )
                return item, cached, key

        def fetch_and_store(item, generation):
            reader, explicit = _fetch_reader(self.http, item)
            reader = _reader_output(
                item, reader.model_dump(mode="json", exclude_defaults=True), cached=False,
            )
            with self._write() as session:
                current = session.get(FeedItem, item_id)
                if not current:
                    return reader
                extra = json.loads(current.extra_json)
                if (
                    current.version_digest != item.version_digest
                    or generation != extra.get("_cache_gen", 0)
                ):
                    raise FeedConflict(conflict)
                if cached := extra.get("_reader"):
                    return _reader_output(current, cached, cached=True)
                if (
                    current.state == "dismissed" and not current.bookmarked
                    and current.first_seen_at <= utc_now() - TOMBSTONE_AGE
                ):
                    return reader
                extra["_reader"] = {
                    **reader.model_dump(mode="json", exclude_defaults=True),
                    "_language_explicit": explicit,
                }
                current.extra_json = _dump(extra)
                _prune_translations(session, {current.id: current})
            return reader

        def load():
            item, cached, key = read_item()
            if cached:
                return _reader_output(item, cached, cached=True)
            with _claim_reader(key) as (pending, owned):
                if not owned:
                    return pending.result()
                # A previous owner may have published between the cold read and reservation.
                current, cached, revision = read_item()
                if key != revision:
                    raise FeedConflict(conflict)
                result = (
                    _reader_output(current, cached, cached=True) if cached
                    else fetch_and_store(current, key[-1])
                )
                pending.set_result(result)
                return result

        return await asyncio.to_thread(load)

    def load_image(self, item_id: str, url: str) -> tuple[bytes, str]:
        with self.sessions() as session:
            raw = session.scalar(select(FeedItem.extra_json).where(FeedItem.id == item_id))
        if raw is None:
            raise LookupError("Feed item not found.")
        extra = json.loads(raw)
        reader = extra.get("_reader", {})
        images = chain(
            extra.get("_images", ()), reader.get("images", ()),
            (block for block in chain(extra.get("_blocks", ()), reader.get("blocks", ()))
             if block.get("kind") == "image"),
        )
        if not any(image.get("url") == url for image in images):
            raise LookupError("Image not found in this feed item.")
        return feed_adapters.fetch_public_image(url, self.http)

    async def import_item(
        self, item_id: str, payload: FeedItemImportInput,
    ) -> FeedItemImportOut:
        target = payload.knowledge_base_id

        def read_item():
            with self.sessions() as session:
                _validate_target(session, target)
                item = session.get(FeedItem, item_id)
                if not item:
                    raise LookupError("Feed item not found.")
                expected = payload.expected_version
                if expected is not None and expected != item.version_digest:
                    raise FeedConflict("This item changed. Review it again before importing.")
                return item, _matches(session, [item]).get(item_id, [])

        item, matches = await asyncio.to_thread(read_item)
        existing = next((m for m in matches if m["knowledge_base_id"] == target), None)
        inbox = next((m for m in matches if m["in_inbox"]), None)
        note = None
        captured = None
        if existing:
            source_id, status = existing["source_id"], "existing"
        elif target and inbox:
            filed = await asyncio.to_thread(
                self.knowledge.file_source, inbox["source_id"],
                FileSourceInput(knowledge_base_id=target),
            )
            source_id = filed.source.id
            status = "filed" if filed.membership_created else "existing"
        else:
            capture_id = "feed:" + _digest(f"{item.id}:{target}")[:48]

            async def capture(url):
                return await self.captures.capture(
                    WebCaptureInput(url=url, title=item.title[:160], knowledge_base_id=target),
                    internal_capture_id=capture_id,
                )

            if item.pdf_url and item.pdf_url != item.url:
                try:
                    captured = await capture(item.pdf_url)
                except (WebCaptureValidationError, WebCaptureFetchError, WebCaptureTimeoutError):
                    note = PDF_FALLBACK_NOTE
            if captured is None:
                captured = await capture(item.url)
            source_id = captured.import_result.source.id
            reused = captured.idempotent_replay or captured.import_result.duplicate
            status = "existing" if reused else "imported"
            note = captured.note or note

        def record_import():
            with self._write() as session:
                if captured and captured.idempotent_replay:
                    placements = batch_library_matches(session, {
                        item_id: FeedReference(None, None, (captured.snapshot.original_url,)),
                    }).get(item_id, [])
                    if not any(
                        m["source_id"] == source_id and m["knowledge_base_id"] == target
                        for m in placements
                    ):
                        raise FeedConflict("The original capture was moved or is in Trash.")
                current = session.get(FeedItem, item_id)
                if not current or (current.canonical_url, current.pdf_url) != (
                    item.canonical_url, item.pdf_url,
                ):
                    return
                # A revised title still describes the same capture. Only an
                # unchanged unread version can be marked read automatically.
                if (
                    current.version_digest == item.version_digest
                    and current.state == item.state == "unread"
                ):
                    current.state = "read"
                if captured and captured.snapshot.original_url != item.url:
                    extra = json.loads(current.extra_json)
                    receipts = extra.setdefault("_captures", {})
                    receipts[source_id] = captured.snapshot.original_url
                    current.extra_json = _dump(extra)

        await asyncio.to_thread(record_import)
        return FeedItemImportOut(
            item_id=item_id, source_id=source_id, knowledge_base_id=target,
            status=status, note=note,
        )

    def prepare_ask(self, payload: FeedItemsAskInput) -> FeedItemsAskOut:
        ids = list(dict.fromkeys(payload.item_ids))
        if not 1 <= len(ids) <= 10:
            raise ValueError("Choose one to ten items.")
        explicit_target = payload.knowledge_base_id
        with self.sessions() as session:
            session.connection().exec_driver_sql("BEGIN")
            _validate_target(session, explicit_target)
            group = _validate_group(session, payload.group_id)
            active_sub = None
            if payload.subscription_id is not None:
                active_sub = session.get(FeedSubscription, payload.subscription_id)
                if not active_sub:
                    raise LookupError("Feed not found.")
                if payload.group_id is not None and active_sub.group_id != payload.group_id:
                    raise ValueError("The selected stream does not belong to that group.")
            items = {i.id: i for i in session.scalars(select(FeedItem).where(FeedItem.id.in_(ids)))}
            if len(items) != len(ids):
                raise LookupError("A selected feed item is no longer available.")
            if payload.expected_versions:
                for key in ids:
                    if payload.expected_versions.get(key) != items[key].version_digest:
                        raise FeedConflict(
                            "A selected feed item changed. Review it again before asking."
                        )
            matches = _matches(session, items.values())
            polling_urls = _workspace_polling_urls(session)
            from_brief = bool(getattr(payload, "from_brief", False))
            scope_clauses = [Entry.item_id.in_(ids)]
            if payload.subscription_id is not None:
                scope_clauses.append(Entry.subscription_id == payload.subscription_id)
            if payload.group_id is not None:
                scope_clauses.append(FeedSubscription.group_id == payload.group_id)
            live_clauses = [
                *scope_clauses,
                FeedSubscription.enabled.is_(True),
                or_(Entry.absent_since.is_(None), FeedSubscription.adapter != "trending"),
            ]
            if from_brief:
                if any(
                    items[key].state == "dismissed" and not items[key].bookmarked
                    for key in ids
                ):
                    raise FeedConflict(
                        "One or more brief citations were dismissed. Refresh the brief first."
                    )
                if any(
                    url_exposes_endpoint(items[key].url, polling_urls)
                    or url_exposes_endpoint(items[key].canonical_url, polling_urls)
                    for key in ids
                ):
                    raise FeedConflict(
                        "One or more brief citations are no longer eligible."
                    )
                eligible_ids = set(session.scalars(
                    select(Entry.item_id)
                    .join(FeedSubscription, FeedSubscription.id == Entry.subscription_id)
                    .where(*live_clauses)
                ))
                if not set(ids).issubset(eligible_ids):
                    raise FeedConflict(
                        "One or more selected items are no longer eligible in the selected scope."
                    )
            elif payload.subscription_id is not None or payload.group_id is not None:
                # Ordinary Ask (e.g. Starred) allows absent trending items in enabled streams.
                in_scope_ids = set(session.scalars(
                    select(Entry.item_id)
                    .join(FeedSubscription, FeedSubscription.id == Entry.subscription_id)
                    .where(*scope_clauses, FeedSubscription.enabled.is_(True))
                ))
                if not set(ids).issubset(in_scope_ids):
                    raise FeedConflict(
                        "One or more selected items are no longer in the selected group or stream."
                    )
            stream_targets = set(session.scalars(
                select(FeedSubscription.knowledge_base_id)
                .join(Entry, Entry.subscription_id == FeedSubscription.id)
                .where(
                    *live_clauses,
                    FeedSubscription.knowledge_base_id.is_not(None),
                )
            ))
            related_by_item: dict[str, list[dict[str, str]]] = defaultdict(list)
            seen_related: dict[str, set[str]] = defaultdict(set)
            if not from_brief:
                for item_id, raw_trending in session.execute(
                    select(Entry.item_id, Entry.trending_json)
                    .join(FeedSubscription, FeedSubscription.id == Entry.subscription_id)
                    .where(
                        *live_clauses,
                        Entry.absent_since.is_(None),
                        Entry.trending_json.is_not(None),
                    )
                    .order_by(Entry.first_seen_at, Entry.subscription_id)
                ):
                    if len(related_by_item[item_id]) >= 5:
                        continue
                    try:
                        data = json.loads(raw_trending)
                    except (TypeError, ValueError):
                        continue
                    raw_links = data.get("related_links") if isinstance(data, dict) else None
                    if not isinstance(raw_links, list):
                        continue
                    for link in raw_links:
                        if not isinstance(link, dict):
                            continue
                        url = _safe_http_url(link.get("url"), polling_urls)
                        text = _redact_endpoints(
                            str(link.get("text") or ""), polling_urls,
                        ).strip()[:160]
                        if url and text and url not in seen_related[item_id]:
                            seen_related[item_id].add(url)
                            related_by_item[item_id].append({"text": text, "url": url})
                            if len(related_by_item[item_id]) >= 5:
                                break
            target = explicit_target
            if target is None and len(stream_targets) == 1:
                candidate = next(iter(stream_targets))
                library = session.get(KnowledgeBaseRecord, candidate)
                if candidate != HOME_SCOPE and library and library.trashed_at is None:
                    target = candidate
            if target is None and group is not None and group.knowledge_base_id is not None:
                library = session.get(KnowledgeBaseRecord, group.knowledge_base_id)
                if library and library.trashed_at is None:
                    target = group.knowledge_base_id

        sources = {}
        for key in ids:
            placement = next((
                m for m in matches.get(key, []) if not target or m["knowledge_base_id"] == target
            ), None)
            if placement:
                sources[placement["source_id"]] = None
        if (payload.prompt or "").strip():
            prompt = payload.prompt.strip()
        elif payload.mode == "investigate":
            prompt = (
                "Investigate this item against my library and primary sources."
                if len(ids) == 1
                else "Investigate these items against my library and primary sources."
            )
        else:
            prompt = (
                "Summarize this article and highlight its key findings."
                if len(ids) == 1
                else "Summarize these articles and compare their main findings."
            )
        urls: list[str] = []
        max_context = 16_000
        records = []
        for key in ids:
            item = items[key]
            try:
                item_extra = json.loads(item.extra_json or "{}")
            except (TypeError, ValueError):
                item_extra = {}
            url_redacted = (
                bool(isinstance(item_extra, dict) and item_extra.get("_redacted_url"))
                or url_exposes_endpoint(item.url, polling_urls)
                or url_exposes_endpoint(item.canonical_url, polling_urls)
            )
            if not url_redacted and item.canonical_url:
                urls.append(item.canonical_url)
            published = _utc(item.published_at)
            raw_title = _redact_endpoints(item.title, polling_urls)
            raw_publisher = _redact_endpoints(
                item.venue or ("" if url_redacted else (urlsplit(item.url).hostname or "")),
                polling_urls,
            )
            raw_canonical = "" if url_redacted else item.canonical_url
            raw_summary = _redact_endpoints(item.summary.strip(), polling_urls) if (
                item.summary and item.summary.strip()
            ) else ""
            raw_pub_text = (
                _redact_endpoints(item.published_text, polling_urls).strip()[:80]
                if item.published_text
                else None
            )
            record: dict[str, object] = {
                "title": raw_title[:300],
                "publisher": raw_publisher[:160],
                "publishedAt": published.isoformat() if published else raw_pub_text,
                "canonicalUrl": raw_canonical,
            }
            if raw_summary:
                record["summary"] = raw_summary[:800]
            if related_by_item[key]:
                record["relatedLinks"] = _redact_endpoints(related_by_item[key][:5], polling_urls)
            records.append(record)

        def encode_context(items_data) -> str:
            return _dump(items_data).replace("://", "∶//")

        feed_context = encode_context(records)
        if _utf16_len(feed_context) > max_context:
            # First trim summaries evenly, then drop summaries entirely.
            for cap in (400, 160, 0):
                for record in records:
                    if "summary" in record:
                        if cap == 0:
                            record.pop("summary", None)
                        else:
                            record["summary"] = str(record["summary"])[:cap]
                feed_context = encode_context(records)
                if _utf16_len(feed_context) <= max_context:
                    break
        if _utf16_len(feed_context) > max_context:
            for record in records:
                record.pop("relatedLinks", None)
            feed_context = encode_context(records)
        if _utf16_len(feed_context) > max_context:
            for title_cap, pub_cap in ((120, 60), (60, 0)):
                for record in records:
                    record["title"] = str(record["title"])[:title_cap]
                    if pub_cap == 0:
                        record.pop("publisher", None)
                    elif "publisher" in record:
                        record["publisher"] = str(record["publisher"])[:pub_cap]
                feed_context = encode_context(records)
                if _utf16_len(feed_context) <= max_context:
                    break
        if _utf16_len(feed_context) > max_context:
            for url_cap in (600, 300, 150, 80):
                for record in records:
                    record["canonicalUrl"] = str(record["canonicalUrl"])[:url_cap]
                feed_context = encode_context(records)
                if _utf16_len(feed_context) <= max_context:
                    break
        return FeedItemsAskOut(
            knowledge_base_id=target, prompt=prompt, source_ids=list(sources),
            urls=urls, feed_context=feed_context,
        )

    def _export_secrets(
        self, historical_bridge_origins: list[str] = (),
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        bridge, _ = self._snapshot_bridge()
        keys: list[str] = []
        bridge_urls: list[str] = list(historical_bridge_origins)
        if bridge:
            if bridge.access_key:
                keys.append(bridge.access_key)
            if bridge.url:
                bridge_urls.append(bridge.url)
        ncbi_key = feed_adapters.effective_ncbi_api_key(self.http)
        if ncbi_key:
            keys.append(ncbi_key)
        search_key = getattr(self.http.search, "api_key", None)
        if isinstance(search_key, str) and search_key:
            keys.append(search_key)
        if self.settings_store is not None:
            values = self.settings_store.values()
            for key_name in ("feed_bridge_access_key", "tavily_api_key"):
                val = values.get(key_name)
                if isinstance(val, str) and val:
                    keys.append(val)
            saved_bridge = values.get("feed_bridge_url")
            if isinstance(saved_bridge, str) and saved_bridge:
                bridge_urls.append(saved_bridge)
        return (
            tuple(dict.fromkeys(k for k in keys if k)),
            tuple(dict.fromkeys(u for u in bridge_urls if u)),
        )

    def _export_snapshot(self, group_id: str | None):
        with self.sessions() as session:
            if session.get_bind().dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN")
            subs, groups, historical_origins = _export_selection(session, group_id)
        blocked_keys, blocked_bridge_urls = self._export_secrets(historical_origins)
        return subs, groups, blocked_keys, blocked_bridge_urls

    def export_pack_result(self, group_id: str | None = None):
        subs, groups, blocked_keys, blocked_bridge_urls = self._export_snapshot(group_id)
        return feed_pack.build_pack_export(
            subs, groups,
            blocked_keys=blocked_keys, blocked_bridge_urls=blocked_bridge_urls,
        )

    def export_pack(self, group_id: str | None = None) -> dict[str, Any]:
        return self.export_pack_result(group_id).payload

    def export_opml_result(self, group_id: str | None = None):
        subs, groups, blocked_keys, blocked_bridge_urls = self._export_snapshot(group_id)
        return feed_pack.build_opml_export(
            subs, groups,
            blocked_keys=blocked_keys, blocked_bridge_urls=blocked_bridge_urls,
        )

    def export_opml(self, group_id: str | None = None) -> str:
        return self.export_opml_result(group_id).xml

    def _plan_import_draft(
        self,
        session: Session,
        draft: PackDraft,
        *,
        selected_indices: list[int] | None = None,
        bridge: FeedBridgeConfig | None = None,
        bridge_rev: int | None = None,
        knowledge_base_id: str | None = None,
    ) -> _ImportPlan:
        _validate_target(session, knowledge_base_id)
        selected_set = _validate_selected_indices(selected_indices, len(draft.entries))

        # Canonicalize declared + implicit group spellings across the FULL draft
        # BEFORE applying selected_indices so preview and subset commits agree.
        declared_groups: dict[str, PackGroupDraft] = {
            _group_name_key(g.name): g for g in draft.groups
        }
        canonical_groups: dict[str, tuple[str, str | None]] = {
            key: (group.name, group.focus) for key, group in declared_groups.items()
        }
        for full_entry in draft.entries:
            raw_full_group = full_entry.group.strip() if isinstance(full_entry.group, str) else ""
            if raw_full_group:
                full_key = _group_name_key(raw_full_group)
                canonical_groups.setdefault(full_key, (raw_full_group, None))
        bridge_ready = bool(bridge and bridge.url)
        bridge_rev_token = _bridge_revision(bridge, bridge_rev)

        existing_fingerprints: set[str] = set()
        for row_adapter, row_fp, row_config_json in session.execute(select(
            FeedSubscription.adapter,
            FeedSubscription.config_fingerprint,
            FeedSubscription.config_json,
        )):
            existing_fingerprints.add(row_fp)
            if row_adapter == "europe_pmc":
                with suppress(ValueError, TypeError):
                    stored = json.loads(row_config_json)
                    if isinstance(stored, dict) and stored.get("scope") == "peer_reviewed":
                        normalized = ADAPTERS["europe_pmc"].normalize(stored)
                        existing_fingerprints.add(_fingerprint("europe_pmc", normalized))

        valid_policies = set(get_args(FeedReaderPolicy))
        batch_winner_index: dict[str, int] = {}
        planned: list[_PlannedImportItem] = []
        referenced_groups: dict[str, tuple[str, str | None]] = {}
        warnings: list[str] = []
        saw_needs_bridge = False
        saw_web_watch = False

        for entry in draft.entries:
            if selected_set is not None and entry.index not in selected_set:
                continue

            raw_group = entry.group.strip() if isinstance(entry.group, str) else ""
            gkey = _group_name_key(raw_group) if raw_group else None
            if gkey is not None and gkey not in referenced_groups:
                referenced_groups[gkey] = canonical_groups[gkey]
            group_name, group_focus = (
                referenced_groups[gkey] if gkey is not None else (None, None)
            )

            refresh_minutes = (
                DEFAULT_PACK_REFRESH_MINUTES
                if entry.refresh_interval_minutes is None
                else entry.refresh_interval_minutes
            )
            reader_policy: FeedReaderPolicy = (
                entry.reader_policy if entry.reader_policy in valid_policies else "manual"
            )
            base_title = (entry.title or "").strip()[:MAX_TITLE]
            if entry.parse_error:
                planned.append(_PlannedImportItem(out=FeedImportItemOut(
                    index=entry.index, adapter=entry.adapter, title=base_title,
                    group=group_name, category=entry.category, domain=entry.domain,
                    catalog_id=entry.catalog_id, reader_policy=reader_policy,
                    refresh_interval_minutes=(
                        refresh_minutes if type(refresh_minutes) is int and refresh_minutes >= 0
                        else DEFAULT_PACK_REFRESH_MINUTES
                    ),
                    enabled=entry.enabled if type(entry.enabled) is bool else True,
                    config={}, status="invalid", reason=entry.parse_error,
                )))
                continue

            is_rsshub = entry.adapter == "rsshub"
            if is_rsshub and not bridge_ready:
                saw_needs_bridge = True
                display_cfg = {}
                with suppress(ValueError, TypeError):
                    display_cfg = project_portable_config("rsshub", entry.config)
                planned.append(_PlannedImportItem(
                    out=FeedImportItemOut(
                        index=entry.index, adapter=entry.adapter,
                        title=base_title or _fallback_import_title("rsshub", display_cfg),
                        group=group_name, category=entry.category, domain=entry.domain,
                        catalog_id=None, reader_policy=reader_policy,
                        refresh_interval_minutes=refresh_minutes, enabled=entry.enabled,
                        config=display_cfg, status="invalid", needs_bridge=True,
                        reason="Configure your RSSHub bridge in Settings → Feeds first.",
                    ),
                    is_rsshub=True,
                ))
                continue

            try:
                canonical, fp = _config_for_adapter(entry.adapter, entry.config, bridge)
            except (ValueError, TypeError) as exc:
                planned.append(_PlannedImportItem(out=FeedImportItemOut(
                    index=entry.index, adapter=entry.adapter, title=base_title,
                    group=group_name, reader_policy=reader_policy,
                    refresh_interval_minutes=refresh_minutes, enabled=entry.enabled,
                    config={}, status="invalid",
                    reason=str(exc) or "Invalid adapter configuration.",
                )))
                continue

            if entry.adapter == "web_watch":
                saw_web_watch = True

            catalog_id: str | None = None
            domain: str | None = entry.domain
            notice: str | None = None
            if entry.catalog_id is not None:
                if _matches_catalog_preset(entry.catalog_id, entry.adapter, canonical):
                    catalog_id = entry.catalog_id
                    preset = catalog_by_id(entry.catalog_id)
                    domain = preset.domain if preset else entry.domain
                else:
                    catalog_id = None
                    notice = "Imported as a custom source (preset no longer matches)."

            title = base_title or _fallback_import_title(entry.adapter, canonical)
            display_config = {k: v for k, v in canonical.items() if k != "bridgeOrigin"}
            candidates = _candidate_fingerprints(entry.adapter, canonical, fp)
            duplicate_of_index: int | None = None
            if candidates & existing_fingerprints:
                status: Literal["add", "existing"] = "existing"
                reason: str | None = "Already subscribed"
            elif matched_fp := next((c for c in candidates if c in batch_winner_index), None):
                status = "existing"
                reason = "Duplicate entry in this file"
                duplicate_of_index = batch_winner_index[matched_fp]
            else:
                status = "add"
                reason = None
                for c in candidates:
                    batch_winner_index[c] = entry.index

            planned.append(_PlannedImportItem(
                out=FeedImportItemOut(
                    index=entry.index, adapter=entry.adapter, title=title,
                    group=group_name, category=entry.category, domain=domain,
                    catalog_id=catalog_id, reader_policy=reader_policy,
                    refresh_interval_minutes=refresh_minutes, enabled=entry.enabled,
                    config=display_config, status=status, reason=reason, notice=notice,
                    duplicate_of_index=duplicate_of_index,
                ),
                fingerprint=fp,
                canonical_config=canonical,
                group_key=gkey,
                group_name=group_name,
                group_focus=group_focus,
                is_rsshub=is_rsshub,
            ))

        ordered_group_keys = [
            _group_name_key(g.name) for g in draft.groups
            if _group_name_key(g.name) in referenced_groups
        ]
        for gkey in referenced_groups:
            if gkey not in ordered_group_keys:
                ordered_group_keys.append(gkey)

        local_groups: dict[str, FeedGroup] = {}
        if ordered_group_keys:
            for row in session.scalars(select(FeedGroup).where(
                FeedGroup.name_key.in_(ordered_group_keys),
            )):
                local_groups[row.name_key] = row

        groups_out: list[FeedImportGroupOut] = []
        for gkey in ordered_group_keys:
            name, focus = referenced_groups[gkey]
            local = local_groups.get(gkey)
            existing_focus = (local.focus or "").strip() if local is not None else ""
            groups_out.append(FeedImportGroupOut(
                name=name, focus=focus,
                status="existing" if local is not None else "new",
                existing_has_focus=bool(existing_focus),
                existing_focus=local.focus if existing_focus else None,
            ))

        if saw_needs_bridge:
            warnings.append(
                "RSSHub entries require a locally configured RSSHub bridge in Settings → Feeds."
            )
        search = self.http.search
        if saw_web_watch and not bool(search is not None and getattr(search, "available", False)):
            warnings.append(
                "Web Search Watch entries can be imported, but need Tavily Web Search to poll."
            )

        return _ImportPlan(
            format=draft.format,
            groups=groups_out,
            planned=planned,
            warnings=warnings,
            rsshub_configured=bridge_ready,
            bridge_revision=bridge_rev_token,
        )

    @staticmethod
    def _commit_planned_import(
        session: Session, plan: _ImportPlan, *, knowledge_base_id: str | None = None,
    ) -> tuple[int, int, int, int]:
        to_add = [p for p in plan.planned if p.out.status == "add"]
        groups_created = 0
        if to_add:
            needed_keys = list(dict.fromkeys(p.group_key for p in to_add if p.group_key))
            groups_by_key: dict[str, FeedGroup] = {}
            next_pos = 0
            if needed_keys:
                for group in session.scalars(select(FeedGroup).where(
                    FeedGroup.name_key.in_(needed_keys),
                )):
                    groups_by_key[group.name_key] = group
                max_pos = session.scalar(select(func.max(FeedGroup.position)))
                next_pos = 0 if max_pos is None else max_pos + 1

            new_subs: list[FeedSubscription] = []
            for item in to_add:
                group_id: str | None = None
                if item.group_key and item.group_name:
                    group = groups_by_key.get(item.group_key)
                    if group is None:
                        # Do not bind knowledge_base_id onto newly created groups;
                        # apply target libraries strictly to imported subscriptions.
                        group = FeedGroup(
                            id=_id("fgrp"),
                            name=item.group_name,
                            name_key=item.group_key,
                            position=next_pos,
                            focus=item.group_focus,
                        )
                        next_pos += 1
                        session.add(group)
                        groups_by_key[item.group_key] = group
                        groups_created += 1
                    elif not (group.focus or "").strip() and item.group_focus:
                        # Fill blank local focus once; never overwrite an existing focus note.
                        group.focus = item.group_focus
                    group_id = group.id

                sub_input = FeedSubscriptionInput(
                    adapter=item.out.adapter,  # type: ignore[arg-type]
                    title=item.out.title,
                    catalog_id=item.out.catalog_id,
                    domain=item.out.domain,  # type: ignore[arg-type]
                    group_id=group_id,
                    reader_policy=item.out.reader_policy,
                    category=item.out.category,  # type: ignore[arg-type]
                    knowledge_base_id=knowledge_base_id,
                    refresh_interval_minutes=item.out.refresh_interval_minutes,
                    config=item.canonical_config or {},
                )
                row = _new_subscription(
                    sub_input, item.canonical_config, item.fingerprint,
                    item.out.title, item.out.category,
                )
                row.enabled = item.out.enabled
                new_subs.append(row)
                item.out.status = "added"
            session.flush()
            session.add_all(new_subs)

        added = sum(1 for p in plan.planned if p.out.status == "added")
        existing = sum(1 for p in plan.planned if p.out.status == "existing")
        skipped = sum(1 for p in plan.planned if p.out.status == "invalid")
        return added, existing, skipped, groups_created

    def preview_import(self, payload: FeedImportPreviewInput) -> FeedImportPreviewOut:
        draft = decode_import_content(payload.content)
        bridge, bridge_rev = self._snapshot_bridge()
        with self.sessions() as session:
            plan = self._plan_import_draft(
                session, draft,
                bridge=bridge, bridge_rev=bridge_rev,
                knowledge_base_id=payload.knowledge_base_id,
            )
        items = [p.out for p in plan.planned]
        return FeedImportPreviewOut(
            format=plan.format,
            groups=plan.groups,
            items=items,
            add_count=sum(1 for item in items if item.status == "add"),
            existing_count=sum(1 for item in items if item.status == "existing"),
            invalid_count=sum(1 for item in items if item.status == "invalid"),
            rsshub_configured=plan.rsshub_configured,
            bridge_revision=plan.bridge_revision,
            warnings=plan.warnings,
        )

    def import_pack(self, payload: FeedImportCommitInput) -> FeedImportCommitOut:
        draft = decode_import_content(payload.content)
        _validate_selected_indices(payload.selected_indices, len(draft.entries))
        # Consistent lock order: DB write lock (_write) FIRST, then bridge_lock()
        # held through session.commit() so bridge changes cannot race publication.
        with self._write() as session, feed_adapters.bridge_lock():
            bridge, bridge_rev = self._snapshot_bridge()
            current_rev = _bridge_revision(bridge, bridge_rev)
            if (
                payload.bridge_revision is not None
                and _has_selected_valid_rsshub(draft, payload.selected_indices)
                and payload.bridge_revision != current_rev
            ):
                raise FeedConflict(
                    "Your RSSHub bridge changed after preview. Preview the import again."
                )
            plan = self._plan_import_draft(
                session, draft,
                selected_indices=payload.selected_indices,
                bridge=bridge,
                bridge_rev=bridge_rev,
                knowledge_base_id=payload.knowledge_base_id,
            )
            added, existing, skipped, groups_created = self._commit_planned_import(
                session, plan, knowledge_base_id=payload.knowledge_base_id,
            )
            session.commit()
        return FeedImportCommitOut(
            format=plan.format,
            added=added,
            existing=existing,
            skipped=skipped,
            groups_created=groups_created,
            items=[p.out for p in plan.planned],
            warnings=plan.warnings,
        )

    def import_opml(self, payload: FeedOpmlImportInput) -> FeedOpmlImportOut:
        # Import the list locally through the unified decoder/planner.
        draft = decode_import_content(
            payload.xml,
            force_format="opml",
            default_refresh_minutes=payload.refresh_interval_minutes,
        )
        with self._write() as session:
            plan = self._plan_import_draft(
                session, draft, selected_indices=None, bridge=None,
                knowledge_base_id=payload.knowledge_base_id,
            )
            added, existing, skipped, _groups_created = self._commit_planned_import(
                session, plan, knowledge_base_id=payload.knowledge_base_id,
            )
        errors = [
            f"Entry {p.out.index + 1}. {p.out.reason}"
            for p in plan.planned
            if p.out.status == "invalid"
        ]
        return FeedOpmlImportOut(
            added=added, existing=existing, skipped=skipped, errors=errors,
        )
