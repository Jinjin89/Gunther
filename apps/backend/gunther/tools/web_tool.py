"""Fetch once, then keep a verifiable copy for both analysis and publication."""

from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from gunther.asset_service import MAX_PDF_INPUT_BYTES
from gunther.evidence import Evidence
from gunther.tools.registry import ToolResult
from gunther.tools.staging import put, put_json, safe_name, verified_bytes
from gunther.web_capture import (
    DATA_TYPES,
    PinnedHttpFetcher,
    PublicWebUrlPolicy,
    StagedWebPage,
    SystemWebResolver,
    stage_web_page,
)


def fetch_web(ctx, url, *, run_id=None):
    run_id = run_id or ctx.begin_run("web.fetch", "web", args={"url": url})
    try:
        if ctx.stop_event and ctx.stop_event.is_set():
            raise InterruptedError("Web request stopped")
        page = stage_web_page(
            url,
            ctx.policy or PublicWebUrlPolicy(SystemWebResolver()),
            ctx.fetcher or PinnedHttpFetcher(),
            stop_event=ctx.stop_event,
        )
        ctx.tainted_by_external = True
        meta = asdict(page)
        del meta["raw_bytes"]
        meta["captured_at"] = page.captured_at.isoformat()
        suffix = DATA_TYPES.get(
            page.media_kind,
            {
                "application/pdf": ".pdf",
                "text/plain": ".txt",
            }.get(page.media_kind, ".html"),
        )
        name = run_id + suffix
        put(ctx.runs_dir / run_id / "page", page.raw_bytes)
        dest = ctx.work_root / "inputs" / "web"
        put(dest / name, page.raw_bytes)
        put_json(dest / (run_id + ".meta.json"), meta)
        if page.extracted_text:
            put(dest / (run_id + ".reading.txt"), page.extracted_text.encode())
        receipt = {
            "run_id": run_id,
            "tool_name": "web.fetch",
            "name": "web",
            "path": f"inputs/web/{name}",
            "url_chain": list(page.url_chain),
            "captured_at": meta["captured_at"],
            "sha256": page.content_hash,
            "title": page.title,
            "url": page.final_url,
            "warnings": list(page.warnings),
        }
        ctx.update_run(run_id, status="completed", receipt=receipt, args={"page": meta})
        return web_result(receipt, page)
    except Exception as exc:
        status = "stopped" if ctx.stop_event and ctx.stop_event.is_set() else "failed"
        receipt = {"run_id": run_id, "status": status, "tool_name": "web.fetch"}
        ctx.update_run(run_id, status=status, receipt=receipt, stderr_excerpt=str(exc)[:1000])
        return ToolResult(error=str(exc)[:600] or "Web request failed", receipt=receipt)


def web_result(receipt, page):
    return ToolResult(
        evidence=[
            Evidence(
                kind="web",
                title=page.title,
                url=page.final_url,
                text=page.extracted_text[:8000] or " ".join(page.warnings),
                context=page.extracted_text,
                run_id=receipt["run_id"],
                tool_name="web.fetch",
                epistemic_label="Fetched",
            )
        ],
        receipt=receipt,
        note=f"Fetched {receipt['path']}. Save with run_id={receipt['run_id']} and name=web.",
    )


def load_page(runs_dir: Path, run):
    import json

    if run.origin_kind != "web" or run.status != "completed":
        raise ValueError("The staged page is unavailable")
    meta = json.loads(run.args_json)["page"]
    data = verified_bytes(
        runs_dir / safe_name(run.id) / "page",
        expected=meta["content_hash"],
        limit=MAX_PDF_INPUT_BYTES,
    )
    meta["captured_at"] = datetime.fromisoformat(meta["captured_at"])
    return StagedWebPage(raw_bytes=data, **meta)
