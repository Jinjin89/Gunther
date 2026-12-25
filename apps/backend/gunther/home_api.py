"""The desktop owner's local Home desk and workspace search."""

from typing import Annotated

from fastapi import APIRouter, Query, Request
from pydantic import StringConstraints

from gunther.api_common import _service
from gunther.home_service import home_search, home_summary
from gunther.schemas import HomeSearchKind, HomeSearchResponseOut, HomeSummaryOut
from gunther.settings_api_common import require_desktop_owner

router = APIRouter(prefix="/home")
LibraryId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


@router.get("/summary")
def summary(request: Request) -> HomeSummaryOut:
    require_desktop_owner(request, "Home is only on the desktop")
    return home_summary(_service(request), request.app.state.device_auth.workspace().workspace_id)


@router.get("/search")
def search(
    request: Request,
    q: Annotated[str, Query(min_length=1, max_length=500)],
    kind: HomeSearchKind = "all",
    limit: Annotated[int, Query(ge=1, le=60)] = 24,
    knowledge_base_ids: Annotated[
        list[LibraryId] | None, Query(alias="knowledgeBaseId", max_length=20)
    ] = None,
) -> HomeSearchResponseOut:
    require_desktop_owner(request, "Home is only on the desktop")
    return home_search(
        _service(request), q, kind=kind, limit=limit, knowledge_base_ids=knowledge_base_ids,
    )
