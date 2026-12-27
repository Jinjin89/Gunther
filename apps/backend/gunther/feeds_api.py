"""Workspace-local feed reads and desktop-authorized feed actions."""

from collections.abc import Iterator
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from gunther.api_common import _service
from gunther.feed_adapters import FeedHttp, export_opml
from gunther.feeds import FeedConflict, FeedService
from gunther.schemas import (
    FeedItemImportInput,
    FeedItemImportOut,
    FeedItemsAskInput,
    FeedItemsAskOut,
    FeedItemsPageOut,
    FeedItemStateInput,
    FeedOpmlImportInput,
    FeedOpmlImportOut,
    FeedPreviewInput,
    FeedPreviewOut,
    FeedRefreshOut,
    FeedSubscriptionInput,
    FeedSubscriptionOut,
    FeedSubscriptionUpdateInput,
)
from gunther.source_api import _web_captures
from gunther.storage_budget import StorageBudgetError
from gunther.system_api import _principal, require_sidecar_principal
from gunther.web_capture import (
    WebCaptureConflictError,
    WebCaptureFetchError,
    WebCaptureTimeoutError,
    WebCaptureTooLargeError,
    WebCaptureValidationError,
)

router = APIRouter(prefix="/feeds")


def _feeds(request: Request) -> Iterator[FeedService]:
    captures = _web_captures(request)
    state = request.app.state
    http = FeedHttp(
        captures.policy, captures.fetcher, state.online_search,
        getattr(state.settings, "ncbi_api_key", None),
    )
    try:
        yield FeedService(_service(request), captures, http)
    except (FeedConflict, WebCaptureConflictError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except WebCaptureTooLargeError as exc:
        raise HTTPException(413, str(exc)) from exc
    except (ValueError, WebCaptureValidationError) as exc:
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
SubscriptionId = Annotated[str | None, Query(alias="subscriptionId", min_length=1, max_length=40)]


@router.get("")
def subscriptions(request: Request, feeds: Reader) -> list[FeedSubscriptionOut]:
    rows = feeds.list_subscriptions()
    if _principal(request).kind == "device":
        # Default titles can contain a saved query. Expose only the public host
        # or adapter name, never the polling address or raw provider errors.
        for row in rows:
            host = urlsplit(row.config.get("url") or "").hostname
            row.title = host or row.adapter.replace("_", " ").title()
            row.config = {}
            row.site_url = row.final_url = row.last_error = None
    return rows


@router.post("/preview")
def preview(payload: FeedPreviewInput, feeds: Desktop) -> FeedPreviewOut:
    return feeds.preview_subscription(payload)


@router.post("", status_code=201)
def subscribe(payload: FeedSubscriptionInput, feeds: Desktop) -> FeedSubscriptionOut:
    return feeds.create_subscription(payload)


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
def refresh(feeds: Desktop, subscription_id: SubscriptionId = None) -> FeedRefreshOut:
    return feeds.refresh_subscriptions(subscription_id)


@router.get("/items")
def items(
    request: Request,
    feeds: Reader,
    tab: Literal["unread", "saved", "all"] = "unread",
    subscription_id: SubscriptionId = None,
    knowledge_base_id: Annotated[str | None, Query(alias="knowledgeBaseId", max_length=160)] = None,
    q: Annotated[str | None, Query(max_length=500)] = None,
    cursor: Annotated[str | None, Query(max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 40,
) -> FeedItemsPageOut:
    page = feeds.list_items(
        tab=tab, subscription_id=subscription_id, knowledge_base_id=knowledge_base_id,
        q=q, cursor=cursor, limit=limit,
    )
    if _principal(request).kind == "device":
        for item in page.items:
            for source in item.sources:
                source.title = source.adapter.replace("_", " ").title()
    return page


@router.post("/items/state")
def update_state(payload: FeedItemStateInput, feeds: Desktop) -> dict[str, int]:
    return feeds.update_state(payload)


@router.post("/items/{item_id}/import")
async def import_item(
    item_id: str, payload: FeedItemImportInput, feeds: Desktop,
) -> FeedItemImportOut:
    return await feeds.import_item(item_id, payload)


@router.post("/items/ask")
def ask(payload: FeedItemsAskInput, feeds: Desktop) -> FeedItemsAskOut:
    return feeds.prepare_ask(payload)


@router.post("/opml/import")
def import_subscriptions(payload: FeedOpmlImportInput, feeds: Desktop) -> FeedOpmlImportOut:
    return feeds.import_opml(payload)


@router.get("/opml/export")
def export_subscriptions(feeds: Desktop) -> Response:
    return Response(export_opml(feeds.list_subscriptions()), media_type="application/xml")
