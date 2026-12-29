"""Workspace-local feed reads and desktop-authorized feed actions."""

import time
from collections.abc import Iterator
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

from gunther import feed_adapters
from gunther.api_common import _service
from gunther.feed_adapters import (
    BridgeHttp,
    FeedBridgeConfig,
    FeedHttp,
    FeedRateLimitError,
    _json,
)
from gunther.feed_pack import PackFormatError, PackTooLargeError
from gunther.feeds import FeedConflict, FeedService
from gunther.llm import AnalysisNeedsModel, ModelError
from gunther.schemas import (
    FeedArticleTranslationInput,
    FeedBridgeSettingsInput,
    FeedBridgeSettingsOut,
    FeedBridgeTestOut,
    FeedCardTranslationBatchInput,
    FeedCardTranslationBatchOut,
    FeedCatalogOut,
    FeedCategory,
    FeedDomain,
    FeedGroupBriefInput,
    FeedGroupBriefOut,
    FeedGroupCreateInput,
    FeedGroupOut,
    FeedGroupTriageInput,
    FeedGroupTriageOut,
    FeedGroupUpdateInput,
    FeedImportCommitInput,
    FeedImportCommitOut,
    FeedImportPreviewInput,
    FeedImportPreviewOut,
    FeedItemImportInput,
    FeedItemImportOut,
    FeedItemsAskInput,
    FeedItemsAskOut,
    FeedItemsPageOut,
    FeedItemStateInput,
    FeedLanguage,
    FeedOpmlImportInput,
    FeedOpmlImportOut,
    FeedPreferencesInput,
    FeedPreferencesOut,
    FeedPreviewInput,
    FeedPreviewOut,
    FeedReaderInput,
    FeedReaderOut,
    FeedRefreshOut,
    FeedSetupPlanInput,
    FeedSetupPlanOut,
    FeedSubscriptionInput,
    FeedSubscriptionOut,
    FeedSubscriptionUpdateInput,
    FeedTargetLanguage,
    FeedTranslationOut,
)
from gunther.service_settings import normalize_feed_bridge_url, secret_hint
from gunther.settings_api_common import service_settings
from gunther.source_api import _web_captures
from gunther.storage_budget import StorageBudgetError
from gunther.system_api import _principal, require_sidecar_principal
from gunther.web_capture import (
    MAX_WEB_URL_LENGTH,
    TOTAL_TIMEOUT_SECONDS,
    WebCaptureConflictError,
    WebCaptureError,
    WebCaptureFetchError,
    WebCaptureTimeoutError,
    WebCaptureTooLargeError,
    WebCaptureValidationError,
)

router = APIRouter(prefix="/feeds")


def _active_bridge(settings) -> FeedBridgeConfig | None:
    if not settings.feed_bridge_url:
        return None
    return FeedBridgeConfig(
        url=settings.feed_bridge_url, access_key=settings.feed_bridge_access_key,
        radar_enabled=settings.feed_bridge_radar_enabled,
    )


def _feeds(request: Request) -> Iterator[FeedService]:
    captures = _web_captures(request)
    state = request.app.state
    settings = state.settings
    workspace_root = str(settings.library_root or settings.assets_dir.parent)
    bridge, bridge_rev = feed_adapters.snapshot_bridge(lambda: _active_bridge(state.settings))
    http = FeedHttp(
        captures.policy, captures.fetcher, state.online_search,
        getattr(settings, "ncbi_api_key", None),
        bridge=bridge, workspace_key=workspace_root, bridge_rev=bridge_rev,
    )
    try:
        yield FeedService(
            _service(request), captures, http, workspace_root=workspace_root,
            bridge_provider=lambda: _active_bridge(state.settings),
            models=getattr(state, "models", None), settings_store=service_settings(request),
        )
    except (AnalysisNeedsModel, FeedConflict, WebCaptureConflictError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except ModelError as exc:
        raise HTTPException(502, str(exc)) from exc
    except (PackTooLargeError, WebCaptureTooLargeError) as exc:
        raise HTTPException(413, str(exc)) from exc
    except FeedRateLimitError as exc:
        delay = str(max(1, int(exc.retry_after_seconds)))
        raise HTTPException(429, str(exc), headers={"Retry-After": delay}) from exc
    except (PackFormatError, ValueError, WebCaptureValidationError) as exc:
        raise HTTPException(422, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except WebCaptureTimeoutError as exc:
        raise HTTPException(504, str(exc)) from exc
    except WebCaptureFetchError as exc:
        raise HTTPException(502, str(exc)) from exc
    except StorageBudgetError as exc:
        raise HTTPException(507, str(exc)) from exc


Reader = Annotated[FeedService, Depends(_feeds)]


def _desktop(request: Request, feeds: Reader) -> FeedService:
    require_sidecar_principal(request)
    return feeds


Desktop = Annotated[FeedService, Depends(_desktop)]


def _intelligence(request: Request) -> Iterator[Any]:
    require_sidecar_principal(request)
    from gunther.feed_intelligence import FeedIntelligenceService

    state = request.app.state
    search = getattr(state, "online_search", None)
    search_enabled = bool(search is not None and search.available)
    try:
        yield FeedIntelligenceService(
            _service(request).sessions,
            getattr(state, "models", None),
            bridge_provider=lambda: _active_bridge(state.settings),
            web_search_available=search_enabled,
        )
    except (AnalysisNeedsModel, FeedConflict, WebCaptureConflictError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except ModelError as exc:
        raise HTTPException(502, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc


Intelligence = Annotated[Any, Depends(_intelligence)]
SubscriptionId = Annotated[str | None, Query(alias="subscriptionId", min_length=1, max_length=40)]
GroupId = Annotated[str | None, Query(alias="groupId", min_length=1, max_length=40)]
TargetLanguage = Annotated[FeedTargetLanguage, Query(alias="targetLanguage")]


@router.get("/catalog")
def catalog(feeds: Desktop) -> FeedCatalogOut:
    return feeds.get_catalog()


@router.get("/preferences")
def preferences(feeds: Reader) -> FeedPreferencesOut:
    return feeds.get_preferences()


@router.put("/preferences")
def save_preferences(payload: FeedPreferencesInput, feeds: Desktop) -> FeedPreferencesOut:
    return feeds.save_preferences(payload)


@router.get("/groups")
def groups(feeds: Desktop) -> list[FeedGroupOut]:
    return feeds.list_groups()


@router.post("/groups", status_code=201)
def create_group(payload: FeedGroupCreateInput, feeds: Desktop) -> FeedGroupOut:
    return feeds.create_group(payload)


@router.patch("/groups/{group_id}")
def update_group(
    group_id: str, payload: FeedGroupUpdateInput, feeds: Desktop,
) -> FeedGroupOut:
    return feeds.update_group(group_id, payload)


@router.delete("/groups/{group_id}", status_code=204)
def delete_group(group_id: str, feeds: Desktop) -> Response:
    feeds.delete_group(group_id)
    return Response(status_code=204)


@router.get("/groups/{group_id}/brief")
def get_group_brief(
    group_id: str, intelligence: Intelligence, response: Response,
    language: FeedTargetLanguage = "en",
) -> FeedGroupBriefOut | None:
    response.headers["Cache-Control"] = "no-store"
    return intelligence.get_cached_brief(group_id, language)


@router.post("/groups/{group_id}/brief")
def generate_group_brief(
    group_id: str, payload: FeedGroupBriefInput, intelligence: Intelligence, response: Response,
) -> FeedGroupBriefOut:
    response.headers["Cache-Control"] = "no-store"
    return intelligence.generate_brief(group_id, payload.language, force=payload.force)


@router.post("/setup-plan")
def draft_setup_plan(
    payload: FeedSetupPlanInput, intelligence: Intelligence, response: Response,
) -> FeedSetupPlanOut:
    response.headers["Cache-Control"] = "no-store"
    return intelligence.draft_setup_plan(payload.goal, payload.language)


@router.post("/groups/{group_id}/triage")
def triage_group_items(
    group_id: str, payload: FeedGroupTriageInput, intelligence: Intelligence, response: Response,
) -> FeedGroupTriageOut:
    response.headers["Cache-Control"] = "no-store"
    return intelligence.triage_items(
        group_id, payload.item_ids, payload.language, cached_only=payload.cached_only,
    )


@router.get("")
def subscriptions(request: Request, feeds: Reader) -> list[FeedSubscriptionOut]:
    rows = feeds.list_subscriptions()
    if _principal(request).kind == "device":
        # Default titles can contain a saved query. Expose only the public host
        # or adapter name, never the polling address, group labels or raw provider errors.
        for row in rows:
            host = urlsplit(row.config.get("url") or "").hostname
            row.title = host or row.adapter.replace("_", " ").title()
            row.config = {}
            row.site_url = row.final_url = row.last_error = None
            row.group_id = row.group_name = None
    return rows


@router.post("/preview")
def preview(payload: FeedPreviewInput, feeds: Desktop) -> FeedPreviewOut:
    return feeds.preview_subscription(payload)


@router.post("", status_code=201)
def subscribe(payload: FeedSubscriptionInput, feeds: Desktop) -> FeedSubscriptionOut:
    return feeds.create_subscription(payload)


def _bridge_changes(payload: FeedBridgeSettingsInput) -> dict:
    url = normalize_feed_bridge_url(payload.url)
    changes = {
        "feed_bridge_url": url,
        "feed_bridge_radar_enabled": bool(url and payload.radar_enabled),
    }
    # Omit unchanged keys. The settings store binds them to their original URL
    # for both drafts and saves, and an empty value explicitly clears the key.
    if not url or payload.clear_access_key:
        changes["feed_bridge_access_key"] = ""
    elif payload.access_key:
        changes["feed_bridge_access_key"] = payload.access_key
    return changes


def _bridge_output(config: FeedBridgeConfig | None) -> FeedBridgeSettingsOut:
    if not config:
        return FeedBridgeSettingsOut()
    key = config.access_key
    return FeedBridgeSettingsOut(
        url=normalize_feed_bridge_url(config.url), has_access_key=bool(key),
        access_key_hint=secret_hint(key),
        radar_enabled=config.radar_enabled,
    )


@router.get("/bridge")
def bridge_settings(feeds: Desktop) -> FeedBridgeSettingsOut:
    return _bridge_output(feeds.http.bridge)


@router.put("/bridge", dependencies=[Depends(_desktop)])
def save_bridge(
    request: Request, payload: FeedBridgeSettingsInput,
) -> FeedBridgeSettingsOut:
    if (payload.access_key or "").strip() and not payload.url.strip():
        raise HTTPException(422, "Set a bridge URL before saving an access key.")
    with feed_adapters.bridge_lock():
        previous = _active_bridge(request.app.state.settings)
        try:
            # The settings store refreshes the live Settings via its app listener.
            service_settings(request).update(_bridge_changes(payload))
        except OSError as exc:
            raise HTTPException(503, "The feed bridge settings could not be saved.") from exc
        current = _active_bridge(request.app.state.settings)
        if current is None or previous != current:
            feed_adapters.bump_bridge_revision()
            feed_adapters.clear_radar_cache()
    return _bridge_output(current)


@router.post("/bridge/test")
def check_bridge(
    request: Request, feeds: Desktop, payload: FeedBridgeSettingsInput | None = None,
) -> FeedBridgeTestOut:
    if payload and payload.model_fields_set:
        def read_draft():
            settings = service_settings(request).apply(
                request.app.state.base_settings, draft=_bridge_changes(payload),
            )
            return _active_bridge(settings)

        config, bridge_rev = feed_adapters.snapshot_bridge(read_draft)
    else:
        config, bridge_rev = feeds.http.bridge, feeds.http.bridge_rev
    if not config or not config.url:
        return FeedBridgeTestOut(ok=False, message="Enter a feed bridge URL first.")
    bridge = BridgeHttp(
        config, policy=feeds.http.policy, fetcher=feeds.http.fetcher, bridge_rev=bridge_rev,
    )
    deadline = time.monotonic() + TOTAL_TIMEOUT_SECONDS
    for path in ("healthz", "api/namespace"):
        try:
            bridge.get(path, deadline=deadline)
        except (FeedRateLimitError, WebCaptureError, OSError):
            break
        except ValueError:
            continue
        try:
            rules = bridge.get("api/radar/rules", deadline=deadline)
            _json(rules.body, allow_array=True)
        except (ValueError, WebCaptureError, OSError):
            return FeedBridgeTestOut(ok=True, message="Connected. Radar rules are unavailable.")
        return FeedBridgeTestOut(
            ok=True, message="Connected. Radar is available.", radar_available=True,
        )
    return FeedBridgeTestOut(
        ok=False, message="Could not reach RSSHub. Check the URL and access key.",
    )


@router.patch("/{subscription_id}")
def edit(
    subscription_id: str, payload: FeedSubscriptionUpdateInput, feeds: Desktop,
) -> FeedSubscriptionOut:
    return feeds.update_subscription(subscription_id, payload)


@router.delete("/{subscription_id}", status_code=204)
def unsubscribe(subscription_id: str, feeds: Desktop) -> Response:
    feeds.delete_subscription(subscription_id)
    return Response(status_code=204)


@router.post("/refresh")
def refresh(
    feeds: Desktop, subscription_id: SubscriptionId = None,
    group_id: GroupId = None,
    due_only: Annotated[bool, Query(alias="dueOnly")] = False,
    category: FeedCategory | None = None,
) -> FeedRefreshOut:
    return feeds.refresh_subscriptions(
        subscription_id, due_only=due_only, category=category, group_id=group_id,
    )


@router.get("/items")
def items(
    request: Request,
    feeds: Reader,
    tab: Literal["unread", "saved", "all"] = "unread",
    subscription_id: SubscriptionId = None,
    group_id: GroupId = None,
    category: FeedCategory | None = None,
    language: FeedLanguage | None = None,
    domain: FeedDomain | None = None,
    target_language: Annotated[FeedTargetLanguage | None, Query(alias="targetLanguage")] = None,
    knowledge_base_id: Annotated[str | None, Query(alias="knowledgeBaseId", max_length=160)] = None,
    q: Annotated[str | None, Query(max_length=500)] = None,
    cursor: Annotated[str | None, Query(max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 40,
) -> FeedItemsPageOut:
    paired_device = _principal(request).kind == "device"
    if paired_device and group_id is not None:
        raise HTTPException(403, "Feed groups are available on the desktop only.")
    page = feeds.list_items(
        tab=tab, subscription_id=subscription_id, group_id=group_id,
        knowledge_base_id=knowledge_base_id,
        category=category, q=q, cursor=cursor, limit=limit, paired_device=paired_device,
        language=language, domain=domain, target_language=target_language,
    )
    if paired_device:
        for item in page.items:
            for source in item.sources:
                source.title = source.adapter.replace("_", " ").title()
    return page


@router.post("/items/state")
def update_state(payload: FeedItemStateInput, feeds: Desktop) -> dict[str, int]:
    return feeds.update_state(payload)


@router.post("/items/translations")
def translate_cards(
    payload: FeedCardTranslationBatchInput, feeds: Desktop, response: Response,
) -> FeedCardTranslationBatchOut:
    response.headers["Cache-Control"] = "no-store"
    return feeds.translate_cards(
        payload.item_ids, payload.target_language, expected_digests=payload.expected_digests,
    )


@router.post("/items/{item_id}/translation")
async def translate_article(
    item_id: str, payload: FeedArticleTranslationInput, feeds: Desktop, response: Response,
) -> FeedTranslationOut:
    response.headers["Cache-Control"] = "no-store"
    return await feeds.translate_article(item_id, payload)


@router.get("/items/{item_id}/translation")
def cached_translation(
    item_id: str, request: Request, feeds: Reader, response: Response,
    scope: Literal["card", "article"], target_language: TargetLanguage,
    source: Literal["feed", "reader"] = "feed",
) -> FeedTranslationOut:
    response.headers["Cache-Control"] = "no-store"
    return feeds.get_cached_translation(
        item_id, scope=scope, target_language=target_language, source=source,
        paired_device=_principal(request).kind == "device",
    )


@router.post("/items/{item_id}/reader")
async def read_item(
    item_id: str, feeds: Desktop, response: Response, payload: FeedReaderInput | None = None,
) -> FeedReaderOut:
    response.headers["Cache-Control"] = "no-store"
    payload = payload or FeedReaderInput()
    return await feeds.load_reader(
        item_id, payload.expected_version, mode=payload.mode,
        subscription_id=payload.subscription_id,
    )


@router.post("/items/{item_id}/image")
def load_image(
    item_id: str, feeds: Desktop,
    url: Annotated[str, Body(embed=True, min_length=1, max_length=MAX_WEB_URL_LENGTH)],
) -> Response:
    data, content_type = feeds.load_image(item_id, url)
    return Response(
        data, media_type=content_type,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.post("/items/{item_id}/import")
async def import_item(
    item_id: str, payload: FeedItemImportInput, feeds: Desktop,
) -> FeedItemImportOut:
    return await feeds.import_item(item_id, payload)


@router.post("/items/ask")
def ask(payload: FeedItemsAskInput, feeds: Desktop) -> FeedItemsAskOut:
    return feeds.prepare_ask(payload)


def _export_headers(omitted_count: int, redacted_count: int) -> dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Gunther-Export-Omitted": str(omitted_count),
        "X-Gunther-Export-Redacted": str(redacted_count),
    }


def _strict_group_id(request: Request) -> str | None:
    if set(request.query_params.keys()) - {"groupId"}:
        raise HTTPException(422, "Only the groupId query parameter is supported.")
    values = request.query_params.getlist("groupId")
    if not values:
        return None
    if len(values) > 1:
        raise HTTPException(422, "Provide at most one groupId query parameter.")
    group_id = values[0].strip()
    if not group_id or len(group_id) > 40:
        raise HTTPException(422, "Provide a valid groupId.")
    return group_id


@router.get("/pack/export")
def export_pack(request: Request, feeds: Desktop) -> JSONResponse:
    group_id = _strict_group_id(request)
    result = feeds.export_pack_result(group_id)
    return JSONResponse(
        result.payload,
        headers=_export_headers(result.omitted_count, result.redacted_count),
    )


@router.post("/import/preview")
def preview_import(payload: FeedImportPreviewInput, feeds: Desktop) -> FeedImportPreviewOut:
    return feeds.preview_import(payload)


@router.post("/import")
def commit_import(payload: FeedImportCommitInput, feeds: Desktop) -> FeedImportCommitOut:
    return feeds.import_pack(payload)


@router.post("/opml/import")
def import_subscriptions(payload: FeedOpmlImportInput, feeds: Desktop) -> FeedOpmlImportOut:
    return feeds.import_opml(payload)


@router.get("/opml/export")
def export_subscriptions(request: Request, feeds: Desktop) -> Response:
    group_id = _strict_group_id(request)
    result = feeds.export_opml_result(group_id)
    return Response(
        result.xml,
        media_type="application/xml",
        headers=_export_headers(result.omitted_count, result.redacted_count),
    )
