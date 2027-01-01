"""Settings → Developer: how answers are made, recent log lines, and background jobs.

Only the desktop owner sees these; a paired phone does not.
"""

import sys
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy import delete, func, select, update

from gunther.database import session_scope
from gunther.log_buffer import RecentLog
from gunther.models import KnowledgeBaseRecord, MessageTrace, ProcessingJob, Source, utc_now
from gunther.schemas import ApiModel
from gunther.service import KnowledgeService
from gunther.settings_api_common import require_desktop_owner, service_settings
from gunther.storage_api import workspace_directory

OWNER_REQUIRED = "Developer settings are only on the desktop"
router = APIRouter()


class DeveloperIn(ApiModel):
    traces: bool


def _service(request: Request) -> KnowledgeService:
    return request.app.state.knowledge_service


@router.get("/settings/developer")
def get_developer(request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    with session_scope(_service(request).sessions) as session:
        count = session.scalar(select(func.count()).select_from(MessageTrace))
    return {**service_settings(request).developer(), "traceCount": count}


@router.put("/settings/developer")
def save_developer(payload: DeveloperIn, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    try:
        service_settings(request).save_developer(traces=payload.traces)
    except OSError as error:
        raise HTTPException(503, "The settings could not be saved to disk") from error
    return get_developer(request)


@router.delete("/developer/traces")
def clear_traces(request: Request) -> dict[str, int]:
    require_desktop_owner(request, OWNER_REQUIRED)
    with session_scope(_service(request).sessions) as session:
        result = session.execute(delete(MessageTrace))
        return {"deleted": result.rowcount, "traceCount": 0}


@router.get("/sessions/{session_id}/messages/{message_id}/trace")
def message_trace(session_id: str, message_id: str, request: Request) -> dict[str, Any]:
    """How an answer was made, step by step; 404 when it was not kept."""

    require_desktop_owner(request, OWNER_REQUIRED)
    found = _service(request).message_trace(session_id, message_id)
    if found is None:
        raise HTTPException(
            404,
            "No trace was kept for this answer. Turn on “Keep how answers are made” in "
            "Settings → Developer, then ask again.",
        )
    return found


@router.get("/developer/logs")
def recent_logs(
    request: Request,
    level: str = Query("info", pattern="^(info|warning|error)$"),
    limit: int = Query(200, ge=1, le=400),
) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    recent: RecentLog = request.app.state.recent_log
    return {"lines": recent.lines(limit=limit, level=level)}


@router.get("/developer/diagnostics")
def diagnostics(request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    state = request.app.state
    service = _service(request)
    with session_scope(service.sessions) as session:
        failed = session.scalar(
            select(func.count(ProcessingJob.id)).where(ProcessingJob.state == "failed")
        )
    root = workspace_directory(state.settings)
    config = service_settings(request).path
    gateway = state.mobile_gateway.snapshot()
    # Log messages can contain entire exceptions, prompts and user-supplied URLs.
    warnings = []
    for line in state.recent_log.lines(limit=30, level="warning"):
        name = line["logger"]
        warnings.append({
            "at": line["at"],
            "level": line["level"],
            "logger": name if name.startswith("gunther.") and name in sys.modules else "gunther",
            "message": "Details redacted.",
        })
    return {
        "generatedAt": datetime.now(UTC).isoformat(),
        "platform": sys.platform,
        "storageRoot": str(root) if root else None,
        "configRoot": str(config.absolute().parent) if config else None,
        "semanticMode": "on" if service.index.embedder is not None else "off",
        "ocrProvider": state.settings.ocr_provider,
        "gatewayPhase": gateway.phase,
        "proxyRoute": gateway.proxy_route,
        "failedJobs": failed,
        "recentWarnings": warnings,
    }


_JOBS = (
    select(ProcessingJob, Source.title, KnowledgeBaseRecord.title)
    .outerjoin(Source, Source.id == ProcessingJob.source_id)
    .outerjoin(KnowledgeBaseRecord, KnowledgeBaseRecord.id == ProcessingJob.knowledge_base_id)
)


def _job_out(
    job: ProcessingJob, source_title: str | None, library_title: str | None
) -> dict[str, Any]:
    return {
        "id": job.id,
        "kind": job.kind,
        "state": job.state,
        "attempts": job.attempts,
        "error": job.error,
        "sourceId": job.source_id,
        "sourceTitle": source_title,
        "knowledgeBaseId": job.knowledge_base_id,
        "knowledgeBaseTitle": library_title,
        "createdAt": job.created_at.isoformat(),
        "updatedAt": job.updated_at.isoformat(),
    }


@router.get("/developer/jobs")
def recent_jobs(
    request: Request,
    limit: int = Query(50, ge=1, le=200),
    state: str | None = Query(None, pattern="^(queued|running|done|failed)$"),
) -> dict[str, Any]:
    """Background work for sources and libraries, newest first."""

    require_desktop_owner(request, OWNER_REQUIRED)
    with session_scope(_service(request).sessions) as session:
        grouped = dict(session.execute(
            select(ProcessingJob.state, func.count()).group_by(ProcessingJob.state)
        ).all())
        # The worker persists successful jobs as "completed". The Developer
        # filter calls that bucket "done", while individual rows retain their state.
        completed = ("done", "completed")
        counts = {
            "all": sum(grouped.values()),
            "queued": grouped.get("queued", 0),
            "running": grouped.get("running", 0),
            "done": sum(grouped.get(value, 0) for value in completed),
            "failed": grouped.get("failed", 0),
        }
        jobs = _JOBS
        if state == "done":
            jobs = jobs.where(ProcessingJob.state.in_(completed))
        elif state:
            jobs = jobs.where(ProcessingJob.state == state)
        jobs = jobs.order_by(ProcessingJob.updated_at.desc(), ProcessingJob.id.desc())
        rows = session.execute(jobs.limit(limit))
        return {"jobs": [_job_out(*row) for row in rows], "counts": counts}


@router.post("/developer/jobs/{job_id}/retry")
def retry_job(job_id: str, request: Request) -> dict[str, Any]:
    require_desktop_owner(request, OWNER_REQUIRED)
    with session_scope(_service(request).sessions) as session:
        # The worker polls for available jobs below its attempt limit. Make the
        # transition conditional so simultaneous retries cannot both requeue it.
        now = utc_now()
        retried = session.scalar(
            update(ProcessingJob)
            .where(ProcessingJob.id == job_id, ProcessingJob.state == "failed")
            .values(
                state="queued", attempts=0, error=None, available_at=now, updated_at=now,
                lease_token=None, lease_until=None,
            )
            .returning(ProcessingJob.id)
        )
        if retried is None:
            if session.get(ProcessingJob, job_id) is None:
                raise HTTPException(404, "Job was not found")
            raise HTTPException(409, "Only failed jobs can be retried.")
        return _job_out(*session.execute(_JOBS.where(ProcessingJob.id == job_id)).one())
