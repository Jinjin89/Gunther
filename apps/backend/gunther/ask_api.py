"""Ask sessions, briefs, skills and streaming answer routes."""

import shutil
import threading
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import Response, StreamingResponse

from gunther.actions_api import _context as action_context
from gunther.answer_runs import AnswerRun, Stopped, check_stop, stopping_on
from gunther.api_common import _answer_runs, _service, _sse, _sse_events
from gunther.ask_turns import (
    FEED_GROUPS_DESKTOP_ONLY,
    AskFailure,
    SessionConflict,
    check_session_owner,
)
from gunther.brief import BriefEditInput
from gunther.schemas import (
    AskSkillOut,
    BriefOut,
    ConversationContextOut,
    ConversationTurnOut,
    CreateKnowledgeSessionInput,
    CreateSessionMessageInput,
    FileSessionInput,
    KnowledgeSessionOut,
    KnowledgeSessionSummaryOut,
    SessionMessageOut,
    UpdateKnowledgeSessionInput,
)
from gunther.skillbook import ask_skills, load_workspace_skills
from gunther.system_api import _principal, require_sidecar_principal

router = APIRouter()


_DEVICE_STEP_FIELDS = ("id", "tool", "label", "found", "status")


def _device_step(step: dict[str, object], published: bool) -> dict[str, object]:
    public = {key: step[key] for key in _DEVICE_STEP_FIELDS if key in step}
    if not published:
        # Labels and extension tool names can contain model input or local filenames.
        tool = step.get("tool")
        if tool in ("search_web", "search_library", "search_feeds"):
            public["label"] = "Search"
        else:
            public.update(tool="tool", label="Tool")
    return public


def _device_message(message: SessionMessageOut) -> SessionMessageOut:
    """Keep the answer and published files, never desktop decisions or private receipts."""
    context = message.context
    published = (
        message.role == "assistant" and context.pending_approval is None
        and not context.interrupted and not context.ask_failure
    )
    public = context if published else ConversationContextOut(
        interrupted=context.interrupted, excluded_from_context=context.excluded_from_context,
    )
    visible = public.model_copy(update={
        "pending_approval": None,
        "key_results_used": context.key_results_used if published else [],
        "plan_items": None,
        "tool_runs": [],
        "deliverables": [
            file for file in public.deliverables if file.get("downloadUrl")
        ],
        # Structured steps can include command diagnostics and local paths.
        "steps": [_device_step(step, published) for step in context.steps],
        "reasoning": None if public.tools_enabled else public.reasoning,
    })
    return message.model_copy(update={
        "context": visible,
        **({"content": "Review the request on desktop."} if context.pending_approval else {}),
        "citations": message.citations if published else [],
        "key_results": message.key_results if published else None,
    })


def _session_for(request: Request, session: KnowledgeSessionOut) -> KnowledgeSessionOut:
    if _principal(request).kind != "device":
        return session
    return session.model_copy(update={"messages": [_device_message(m) for m in session.messages]})


def _answer_stream(request: Request, run: AnswerRun, *, resumed: bool = False):
    if _principal(request).kind != "device":
        return _sse(run, resumed=resumed)

    async def visible_events():
        # A phone may attach to a desktop run. Never mutate the shared replay buffer.
        async for name, data in run.follow(resumed=resumed):
            if name in {"approval", "plan_update", "draft_to_step", "checking"}:
                continue
            if name == "step" and any(
                key in data for key in ("tool", "status", "callId", "call_id", "note", "stepId")
            ):
                continue
            if name == "text" and data.get("phase") != "final_answer":
                continue
            if name == "done" and data is not None:
                turn = ConversationTurnOut.model_validate(data)
                turn.user_message = _device_message(turn.user_message)
                turn.assistant_message = _device_message(turn.assistant_message)
                data = turn.model_dump(mode="json", by_alias=True)
            yield name, data

    return _sse_events(visible_events())


@router.get(
    "/knowledge-bases/{knowledge_base_id}/sessions",
    response_model=list[KnowledgeSessionSummaryOut],
)
def knowledge_sessions(
    knowledge_base_id: str,
    request: Request,
    include_archived: Annotated[bool, Query(alias="includeArchived")] = False,
) -> list[KnowledgeSessionSummaryOut]:
    return _service(request).list_knowledge_sessions(
        knowledge_base_id, include_archived=include_archived
    )


@router.post(
    "/knowledge-bases/{knowledge_base_id}/sessions",
    response_model=KnowledgeSessionOut,
    status_code=status.HTTP_201_CREATED,
)
def create_knowledge_session(
    knowledge_base_id: str,
    payload: CreateKnowledgeSessionInput,
    request: Request,
) -> KnowledgeSessionOut:
    try:
        return _service(request).create_knowledge_session(knowledge_base_id, payload)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/sessions/{session_id}", response_model=KnowledgeSessionOut)
def knowledge_session(session_id: str, request: Request) -> KnowledgeSessionOut:
    try:
        return _session_for(request, _service(request).get_knowledge_session(session_id))
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post(
    "/sessions/{session_id}/messages/{message_id}/branch",
    response_model=KnowledgeSessionOut,
    status_code=status.HTTP_201_CREATED,
)
def branch_knowledge_session(
    session_id: str, message_id: str, request: Request
) -> KnowledgeSessionOut:
    try:
        session = _service(request).branch_knowledge_session(session_id, message_id)
        return _session_for(request, session)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.patch("/sessions/{session_id}", response_model=KnowledgeSessionSummaryOut)
def update_knowledge_session(
    session_id: str,
    payload: UpdateKnowledgeSessionInput,
    request: Request,
) -> KnowledgeSessionSummaryOut:
    try:
        return _service(request).update_knowledge_session(session_id, payload)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/ask/skills", response_model=list[AskSkillOut])
def list_ask_skills(request: Request) -> list[AskSkillOut]:
    """The skills the composer's / menu offers."""

    workspace, _ = load_workspace_skills(request.app.state.settings.library_root)
    return [
        AskSkillOut(
            command=skill.command,
            title=skill.title,
            description=skill.description,
            budgets=list(skill.budgets),
        )
        for skill in (*ask_skills().values(), *workspace.values())
    ]


@router.get("/sessions/{session_id}/brief", response_model=BriefOut)
def get_session_brief(session_id: str, request: Request) -> BriefOut:
    """Read the published brief without waiting for a model request."""
    try:
        return _service(request).brief(session_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/sessions/{session_id}/brief/refresh", response_model=BriefOut)
def refresh_session_brief(session_id: str, request: Request) -> BriefOut:
    """Bring the conversation's brief up to date with its last answer."""

    try:
        return _service(request).refresh_brief(session_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.patch("/sessions/{session_id}/brief", response_model=BriefOut)
def edit_session_brief(session_id: str, payload: BriefEditInput, request: Request) -> BriefOut:
    try:
        return _service(request).edit_brief(session_id, payload)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/sessions/{session_id}/file", response_model=KnowledgeSessionSummaryOut)
def file_home_session(
    session_id: str, payload: FileSessionInput, request: Request
) -> KnowledgeSessionSummaryOut:
    try:
        return _service(request).file_home_session(session_id, payload.knowledge_base_id)
    except SessionConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/sessions/{session_id}/messages/stream")
async def stream_session_message(
    session_id: str,
    payload: CreateSessionMessageInput,
    request: Request,
) -> StreamingResponse:
    """Answer a posted message and send events as the work progresses.

    ``step`` and ``text`` events report the agent at work; ``done`` carries
    the saved turn, ``error`` says why there is none, and ``stopped`` follows
    a stop. Closing the connection only stops listening: the answer is still
    written and saved, and ``GET .../answer/stream`` follows it again. Only
    ``POST .../answer/stop`` ends it early, keeping the question marked stopped.
    """

    if _principal(request).kind == "device" and payload.feed_group_ids is not None:
        raise HTTPException(403, FEED_GROUPS_DESKTOP_ONLY)
    if payload.use_tools or payload.feed_context or payload.approval_mode == "auto":
        require_sidecar_principal(request)
    return _stream_turn(session_id, payload, request)


@router.post("/sessions/{session_id}/approvals/{approval_id}/resume")
def resume_after_approval(
    session_id: str, approval_id: str, request: Request,
) -> StreamingResponse:
    """Continue the saved question using only its recorded options and decision."""
    require_sidecar_principal(request)
    try:
        payload = _service(request).approved_message(session_id, approval_id)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (ValueError, SessionConflict) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return _stream_turn(session_id, payload, request, approval_id=approval_id)


def _stream_turn(
    session_id: str, payload: CreateSessionMessageInput, request: Request,
    *, approval_id: str | None = None,
) -> StreamingResponse:
    service = _service(request)
    paired = _principal(request).kind == "device"
    researching = (payload.skill or "").strip().lstrip("/") == "research"
    activity = request.app.state.activity
    runs = _answer_runs(request)
    library_id = service.session_library(session_id)
    if library_id is not None:
        try:
            check_session_owner(library_id, payload.expected_knowledge_base_id)
        except SessionConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        # Carry the observed owner across registration, preparation and interruption.
        payload = payload.model_copy(update={"expected_knowledge_base_id": library_id})
    question = payload.content.strip()
    if len(question) > 80:
        question = question[:80] + "…"
    where = (
        {"view": "home", "sessionId": session_id}
        if library_id == "@home"
        else {"view": "library", "libraryId": library_id, "tab": "ask", "sessionId": session_id}
    )

    abort = threading.Event()
    tool_stop = threading.Event()
    phase_lock = threading.Lock()
    writing = False
    provisional = False
    sealed = False

    def on_stop(run: AnswerRun) -> None:
        # Research can consume a gathering Stop. Workers inherit only permanent cancellation.
        with phase_lock:
            if run.stop_requested.is_set():
                tool_stop.set()
            if run.stop_requested.is_set() and (writing or not researching):
                abort.set()

    def work(run: AnswerRun) -> None:
        on_stop(run)
        # A conversation that isn't there is answered 404 below, with nothing to show.
        tracked = None
        if library_id:
            tracked = run.track_activity(
                activity.track(
                    f"answer:{session_id}",
                    "answer",
                    "Writing an answer",
                    question,
                    open=where,
                    stop=lambda: runs.stop(session_id),
                    detail="Thinking",
                ),
                done="Answer ready",
                failed="Couldn't write the answer",
            )

        def fail(status: int, detail: str, question_id: str | None = None) -> None:
            data: dict[str, int | str] = {"status": status, "detail": detail}
            if question_id is not None:
                data["questionId"] = question_id
            run.publish("error", data)

        def interrupt(failure: AskFailure | None = None) -> None:
            if approval_id:
                # The original question and checkpoint are already durable.
                if failure:
                    fail(failure.status, str(failure))
                else:
                    run.publish("stopped", {"type": "stopped"})
                return
            try:
                question_id = service.record_interrupted_question(
                    session_id, payload, "failed" if failure else "stopped", failure,
                )
            except SessionConflict as error:
                fail(409, str(error))
                return
            if failure:
                fail(failure.status, str(failure), question_id)
            else:
                run.publish("stopped", {"type": "stopped"})

        def hear(event: dict) -> None:
            nonlocal writing, provisional, sealed
            if event["type"] == "approval":
                # The paused turn has already committed. A late Stop must not
                # append a second, interrupted question.
                run.publish("approval", event)
                return
            with phase_lock:
                if event["type"] == "checking":
                    if event["state"] == "running":
                        # A Stop on the last streaming delta still belongs to writing.
                        sealed = not abort.is_set()
                    elif event["state"] == "done" and not abort.is_set():
                        # A clean audit returns cancellation to the save phase.
                        sealed = False
                if event["type"] == "draft_to_step":
                    if provisional and researching:
                        # The provider resolved this draft into a call. Leave the pending
                        # request for stopping() to consume as a gathering stop.
                        abort.clear()
                    writing = provisional = False
                starting_answer = not writing and (
                    event["type"] == "checking"
                    or (event["type"] == "text" and event.get("phase") in {
                        "unknown", "final_answer",
                    })
                )
                if starting_answer:
                    if researching:
                        # A gathering Stop that arrived after the last poll is used up here.
                        run.stop_requested.clear()
                    writing = True
                    provisional = event.get("phase") == "unknown"
                if run.stop_requested.is_set() and (writing or not researching):
                    abort.set()
            # Once the draft is complete, cancellation belongs to the private audit.
            # The model still sees the stop token. Publication must be able to finish.
            if not sealed:
                check_stop()
            if tracked is not None:
                label = event.get("label")
                if event["type"] == "step" and event.get("state") == "running" and label:
                    tracked.update(detail=label)
                elif starting_answer:
                    tracked.update(detail="Checking" if event["type"] == "checking" else "Writing")
            if event["type"] != "saving":
                run.publish(event["type"], event)

        def stopping() -> bool:
            """Research: the first Stop ends gathering. It is used up, so a second Stop,
            while the answer is being written, drops the answer as for any other."""
            with phase_lock:
                if writing or not run.stop_requested.is_set():
                    return False
                run.stop_requested.clear()
                return True

        context = None
        keep_inputs = approval_id is not None
        try:
            with stopping_on(abort):
                check_stop()
                options: dict[str, object] = {}
                if paired:
                    options["is_paired_device"] = True
                state = request.app.state
                if payload.feeds:
                    options["feed_settings"] = lambda: state.settings
                if researching:
                    options["stopping"] = stopping
                if payload.skill and payload.skill not in ask_skills():
                    options["library_root"] = state.settings.library_root
                if approval_id:
                    options["approval_id"] = approval_id
                if payload.use_tools or (payload.web and not paired):
                    context = action_context(request)
                    context.stop_event = tool_stop
                    options["tool_context"] = context
                turn = service.create_session_turn(session_id, payload, hear, **options)
                if context:
                    keep_inputs = turn.assistant_message.context.pending_approval is not None
            run.publish("done", turn.model_dump(mode="json", by_alias=True))
        except Stopped:
            interrupt()
        except AskFailure as error:
            interrupt(error)
        except SessionConflict as error:
            fail(409, str(error))
        except LookupError as error:
            fail(404, str(error))
        except ValueError as error:
            fail(400, str(error))
        except Exception:
            from gunther.api import logger

            logger.exception("Answering a question failed")
            interrupt(AskFailure("The answer could not be written.", 500))
        finally:
            # Runs keep their own pinned inputs. Only the in-progress turn needs
            # its working copies across a pause or a failed resume attempt.
            if (
                context and context.message_id and not keep_inputs
                and context.work_root.parent == context.runs_dir / "turns"
                and context.work_root.name == context.message_id
            ):
                shutil.rmtree(context.work_root, ignore_errors=True)

    run = runs.start(session_id, payload.content, work, on_stop=on_stop)
    if run is None:
        raise HTTPException(
            status_code=409,
            detail="Gunther is still answering the last question here. Wait, or stop it first.",
        )
    return _answer_stream(request, run)


@router.get("/sessions/{session_id}/answer/stream", response_model=None)
async def follow_session_answer(session_id: str, request: Request) -> Response:
    """Follow an answer still being written: what it did so far, then live. 204 when none is."""

    run = _answer_runs(request).get(session_id)
    if run is None or run.finished:
        return Response(status_code=204)
    return _answer_stream(request, run, resumed=True)


@router.post("/sessions/{session_id}/answer/stop", status_code=204)
def stop_session_answer(session_id: str, request: Request) -> Response:
    """Stop the answer being written; the question stays in the conversation, marked."""

    _answer_runs(request).stop(session_id)
    return Response(status_code=204)
