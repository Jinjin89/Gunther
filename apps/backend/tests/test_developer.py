import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fake_models import FakeProvider, agent_replies
from test_agent import SIDECAR, app_for, ready_session

from evals.sse import ask_turn
from gunther import trace
from gunther.database import session_scope
from gunther.models import ProcessingJob, utc_now


def ask(client, session_id: str, question: str = "What marks T cells?") -> dict:
    return ask_turn(client, session_id, {"content": question}, headers=SIDECAR)["assistantMessage"]


def kinds(steps: list[dict]) -> list[str]:
    return [step["kind"] for step in steps]


def test_answers_keep_how_they_were_made_only_while_asked(tmp_path: Path) -> None:
    fake = FakeProvider(
        agent_replies(
            "CD3D marks T cells [1].",
            {"action": "search_library", "query": "CD3D"},
            {"action": "answer"},
        )
    )
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        settings = "/api/settings/developer"
        assert client.get(settings, headers=SIDECAR).json() == {"traces": False, "traceCount": 0}
        turned_on = client.put("/api/settings/developer", headers=SIDECAR, json={"traces": True})
        assert turned_on.json() == {"traces": True, "traceCount": 0}
        first = ask(client, session_id)
        found = client.get(
            f"/api/sessions/{session_id}/messages/{first['id']}/trace", headers=SIDECAR
        )
        # Another conversation cannot read it.
        other = client.get(f"/api/sessions/elsewhere/messages/{first['id']}/trace", headers=SIDECAR)

        assert client.get(settings, headers=SIDECAR).json()["traceCount"] == 1
        turned_off = client.put(settings, headers=SIDECAR, json={"traces": False})
        assert turned_off.json() == {"traces": False, "traceCount": 1}
        second = ask(client, session_id, "And CD4?")
        missing = client.get(
            f"/api/sessions/{session_id}/messages/{second['id']}/trace", headers=SIDECAR
        )
        assert client.delete("/api/developer/traces", headers=SIDECAR).json() == {
            "deleted": 1, "traceCount": 0,
        }
        assert client.get(settings, headers=SIDECAR).json()["traceCount"] == 0
        assert client.delete("/api/developer/traces", headers=SIDECAR).json()["deleted"] == 0
        assert client.get(
            f"/api/sessions/{session_id}/messages/{first['id']}/trace", headers=SIDECAR
        ).status_code == 404
    assert found.status_code == 200 and other.status_code == 404
    assert missing.status_code == 404 and "Settings → Developer" in missing.json()["detail"]
    kept = found.json()
    steps = kept["steps"]
    assert kept["version"] == 1 and kept["totalMs"] >= 0
    assert kinds(steps) == ["model", "model", "model"]
    search, draft, audit = steps
    assert [step["toolCalls"] for step in steps] == [1, 0, 1]
    assert all(step["wireApi"] == "chat" and step["ms"] >= 0 for step in steps)
    assert search["tools"] == draft["tools"] == audit["tools"]
    assert {"report_checks", "search_library"} <= set(search["tools"])
    [lookup] = first["context"]["steps"]
    assert (lookup["tool"], lookup["query"], lookup["found"]) == ("search_library", "CD3D", 1)
    assert first["context"]["checked"] and first["citations"][0]["sourceTitle"] == "Markers"
    assert first["content"] == "CD3D marks T cells [1]."


def test_job_filter_precedes_limit_and_counts_the_whole_queue(tmp_path: Path) -> None:
    with app_for(tmp_path, FakeProvider("unused")) as client:
        library = client.post(
            "/api/knowledge-bases", headers=SIDECAR,
            json={"title": "Cells", "question": "How do cells divide?", "description": "Division"},
        ).raise_for_status().json()["id"]
        now = utc_now()
        with session_scope(client.app.state.knowledge_service.sessions) as session:
            for index in range(56):
                job_id = f"job-{index:02d}"
                session.add(ProcessingJob(
                    id=job_id, dedupe_key=job_id, knowledge_base_id=library,
                    kind="library_overview", state="failed" if index == 0 else "done",
                    updated_at=now - timedelta(days=1) if index == 0 else now,
                ))
        path = "/api/developer/jobs"
        counts = {"all": 56, "queued": 0, "running": 0, "failed": 1, "done": 55}
        page = client.get(path, headers=SIDECAR).raise_for_status().json()
        assert page["counts"] == counts and len(page["jobs"]) == 50
        assert [row["id"] for row in page["jobs"]] == [f"job-{i:02d}" for i in range(55, 5, -1)]
        failed = client.get(f"{path}?state=failed", headers=SIDECAR).raise_for_status().json()
        assert failed["counts"] == counts
        assert [row["id"] for row in failed["jobs"]] == ["job-00"]
        done = client.get(f"{path}?state=done&limit=2", headers=SIDECAR).json()
        assert done["counts"] == counts and done["jobs"] == page["jobs"][:2]
        assert client.get(f"{path}?state=running", headers=SIDECAR).json()["jobs"] == []
        assert client.get(f"{path}?state=unrecognized", headers=SIDECAR).status_code == 422
        # Workers also write "completed", preserved on the row for older clients.
        with session_scope(client.app.state.knowledge_service.sessions) as session:
            session.get(ProcessingJob, "job-55").state = "completed"
        done = client.get(f"{path}?state=done&limit=1", headers=SIDECAR).json()
        assert done["counts"] == counts and done["jobs"][0]["state"] == "completed"


def test_only_failed_jobs_are_retried_and_diagnostics_hide_private_data(tmp_path: Path) -> None:
    with app_for(tmp_path, FakeProvider("unused")) as client:
        ready_session(client)
        jobs = "/api/developer/jobs"
        job = client.get(jobs, headers=SIDECAR).json()["jobs"][0]
        retry = f"{jobs}/{job['id']}/retry"
        assert client.post(f"{jobs}/missing/retry", headers=SIDECAR).status_code == 404
        assert client.post(retry, headers=SIDECAR).status_code == 409
        private = "private-source-text-and-credentials"
        sessions = client.app.state.knowledge_service.sessions
        with session_scope(sessions) as session:
            row = session.get(ProcessingJob, job["id"])
            row.state = "failed"
            row.error = private
            row.attempts = 3
            row.available_at = row.lease_until = utc_now() + timedelta(days=1)
            row.lease_token = private
        logger = logging.getLogger("gunther.processing")
        for index in range(31):
            logger.warning("%d %s", index, private)
        logging.getLogger(f"gunther.{private}").error("Bearer %s", private)
        details = client.get("/api/developer/diagnostics", headers=SIDECAR).raise_for_status()
        assert private not in details.text and job["sourceTitle"] not in details.text
        snapshot = details.json()
        assert snapshot["failedJobs"] == 1
        assert datetime.fromisoformat(snapshot["generatedAt"]).tzinfo == UTC
        assert snapshot["storageRoot"] == str(tmp_path) == snapshot["configRoot"]
        assert snapshot["gatewayPhase"] == "disabled" and snapshot["proxyRoute"] == "direct"
        assert len(snapshot["recentWarnings"]) == 30
        assert snapshot["recentWarnings"][0]["level"] == "error"
        result = client.post(retry, headers=SIDECAR).raise_for_status().json()
        assert result == client.get(jobs, headers=SIDECAR).json()["jobs"][0]
        assert result["state"] == "queued" and result["attempts"] == 0 and result["error"] is None
        assert result["updatedAt"] > job["updatedAt"]
        assert client.post(retry, headers=SIDECAR).status_code == 409
        with session_scope(sessions) as session:
            retried = session.get(ProcessingJob, job["id"])
            assert retried.lease_token is None and retried.lease_until is None
            assert retried.available_at <= utc_now()
        assert client.get("/api/developer/diagnostics", headers=SIDECAR).json()["failedJobs"] == 0


def test_trace_text_is_clipped_and_nothing_is_kept_without_a_trace() -> None:
    assert trace.note("plan", "nothing is kept") is None
    with trace.step("plan", "no trace") as entry:
        trace.update(entry, action="answer")
    assert entry == {}
    kept = trace.Trace()
    with trace.tracing(kept), trace.step("write", "long") as entry:
        trace.update(entry, reply="x" * (trace.MAX_TEXT + 10))
    [step] = kept.out()["steps"]
    assert step["reply"].endswith("10 more characters not kept")
    assert trace.current() is None


def test_recent_log_lines_and_background_jobs_are_shown(tmp_path: Path) -> None:
    fake = FakeProvider("unused")
    with app_for(tmp_path, fake) as client:
        session_id = ready_session(client)
        base_id = client.get(
            f"/api/sessions/{session_id}", headers=SIDECAR,
        ).raise_for_status().json()["knowledgeBaseId"]
        overview = client.post(
            f"/api/knowledge-bases/{base_id}/overview", headers=SIDECAR,
        ).raise_for_status().json()
        assert overview["state"] == "writing"
        logging.getLogger("gunther.agent").info("The model call failed during the example")
        logging.getLogger("gunther.processing").warning("Knowledge job failed (RuntimeError)")
        everything = client.get("/api/developer/logs", headers=SIDECAR).json()["lines"]
        warnings = client.get("/api/developer/logs?level=warning", headers=SIDECAR).json()["lines"]
        jobs = client.get("/api/developer/jobs", headers=SIDECAR).json()["jobs"]
        phone = client.get("/api/developer/logs")
    messages = [line["message"] for line in everything]
    # Info lines were dropped before: nothing configured logging.
    assert "The model call failed during the example" in messages
    assert [line["message"] for line in warnings][0] == "Knowledge job failed (RuntimeError)"
    assert all(line["level"] in ("warning", "error") for line in warnings)
    source_job = next(job for job in jobs if job["sourceId"])
    assert source_job["sourceTitle"] == "Markers"
    assert source_job["state"] in ("queued", "completed")
    assert source_job["knowledgeBaseId"] is None and source_job["knowledgeBaseTitle"] is None
    [library_job] = [job for job in jobs if job["kind"] == "library_overview"]
    assert library_job["sourceId"] is None and library_job["sourceTitle"] is None
    assert (library_job["knowledgeBaseId"], library_job["knowledgeBaseTitle"]) == (base_id, "Cells")
    assert phone.status_code in (401, 403)
    json.dumps(jobs)
