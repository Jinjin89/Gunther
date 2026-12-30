"""A stand-in for OpenAI-style providers, for tests that talk to "a model".

It answers ``chat.completions.create`` the way DeepSeek, Kimi, GLM and Qwen do
(a stream of chunks, reasoning in ``reasoning_content``), records every
request, and can enforce a provider's rules, e.g. GLM refusing ``medium``.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import openai
from openai.types.chat import ChatCompletionChunk

from evals.sse import ask_turn
from gunther.extraction import CandidateAssertion, ExtractionPayload
from gunther.llm import ModelGateway, ModelInfo
from gunther.model_profiles import profile_for
from gunther.model_registry import PRESETS
from gunther.models import Source

Reply = str | dict[str, Any] | Exception | Callable[[dict[str, Any]], Any]


def assertion_payload(*claims: tuple[str, str, str, str]) -> ExtractionPayload:
    return ExtractionPayload(assertions=[
        CandidateAssertion(
            subject_label=subject, subject_type="Concept", predicate=predicate,
            object_label=object_, object_type="Concept", confidence=0.9,
            evidence_quote=quote, qualifiers=[],
        )
        for subject, predicate, object_, quote in claims
    ])


def store_saved_claims(client, source_id: str, *claims: tuple[str, str, str, str]) -> None:
    """Seed existing Analysis results for tests of readers and review routes."""
    service = client.app.state.knowledge_service
    with service.sessions.begin() as session:
        source = session.get(Source, source_id)
        assert source is not None
        service.store_source_extraction(session, source, assertion_payload(*claims))


def api_error(kind: type[openai.APIStatusError], status: int, message: str) -> Exception:
    response = httpx.Response(status, request=httpx.Request("POST", "https://model.test/v1"))
    return kind(message, response=response, body={"error": {"message": message}})


def _calls(reply: dict[str, Any], number: int) -> list[dict[str, Any]]:
    """Accept both the SDK shape and the shorter form used by scripted conversations."""
    calls = []
    for index, call in enumerate(reply.get("tool_calls") or reply.get("calls") or []):
        function = call.get("function", call)
        raw = function.get("arguments", function.get("args", {}))
        calls.append({
            "id": call.get("id") or call.get("call_id") or f"call_{number}_{index}",
            "name": function["name"],
            "arguments": raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False),
        })
    return calls


def _chunks(
    content: str, reasoning: str | None, finish: str,
    calls: list[dict[str, Any]] | None = None, usage: dict[str, Any] | None = None,
) -> Iterator[ChatCompletionChunk]:
    def chunk(delta: dict[str, Any], finish_reason: str | None = None) -> ChatCompletionChunk:
        return ChatCompletionChunk.model_validate(
            {
                "id": "chunk",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": "fake",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
                **({"usage": usage} if finish_reason and usage else {}),
            }
        )

    if reasoning:
        yield chunk({"role": "assistant", "reasoning_content": reasoning})
    for start in range(0, len(content), 7):
        yield chunk({"content": content[start : start + 7]})
    for index, call in enumerate(calls or []):
        yield chunk({"tool_calls": [{
            "index": index, "id": call["id"], "type": "function",
            "function": {"name": call["name"], "arguments": ""},
        }]})
        raw = call["arguments"]
        for start in range(0, len(raw), 7):
            yield chunk({"tool_calls": [{
                "index": index, "function": {"arguments": raw[start : start + 7]},
            }]})
    yield chunk({}, finish)


def _events(
    reply: dict[str, Any], calls: list[dict[str, Any]], number: int,
) -> Iterator[SimpleNamespace]:
    """Mirror the SDK's streamed Responses objects, with separate item and call IDs."""
    output: list[dict[str, Any]] = []
    if reply.get("reasoning"):
        output.append({"type": "reasoning", "encrypted_content": reply["reasoning"], "summary": []})
    if content := reply.get("content"):
        output.append({
            "type": "message", "role": "assistant", "phase": reply.get("phase", "final_answer"),
            "content": [{"type": "output_text", "text": content, "annotations": []}],
        })
    for call in calls:
        output.append({
            "type": "function_call", "name": call["name"], "call_id": call["id"],
            "arguments": call["arguments"],
        })
    for index, item in enumerate(output):
        item["id"] = f"item_{number}_{index}"
        item["status"] = "completed"
        fields = {"output_index": index, "item_id": item["id"]}
        initial = dict(item, status="in_progress")
        if item["type"] == "message":
            initial["content"] = []
        if item["type"] == "function_call":
            initial["arguments"] = ""
        yield SimpleNamespace(type="response.output_item.added", item=initial, **fields)
        if item["type"] in {"message", "function_call"}:
            if item["type"] == "message":
                event = "response.output_text.delta"
                value = item["content"][0]["text"]
                fields.update(phase=item["phase"], content_index=0)
            else:
                event = "response.function_call_arguments.delta"
                value = item["arguments"]
            for start in range(0, len(value), 7):
                yield SimpleNamespace(type=event, delta=value[start : start + 7], **fields)
        yield SimpleNamespace(type="response.output_item.done", item=item, **fields)
    incomplete = reply.get("finish") == "length"
    status = "incomplete" if incomplete else "completed"
    result = SimpleNamespace(
        id=f"resp_{number}", status=status, output=output, usage=reply.get("usage"),
    )
    yield SimpleNamespace(type="response." + status, response=result)


class FakeProvider:
    def __init__(
        self,
        *replies: Reply,
        rule: Callable[[dict[str, Any]], None] | None = None,
        write_lock_path: Path | None = None,
    ):
        self._lock = Lock()
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        # Raises for a request this provider would refuse.
        self.rule = rule
        self.write_lock_path = write_lock_path
        self.write_lock_failures: list[str] = []

    # Looks like an OpenAI client: client.chat.completions.create(...)
    @property
    def chat(self) -> FakeProvider:
        return self

    @property
    def completions(self) -> FakeProvider:
        return self

    @property
    def responses(self) -> FakeProvider:
        return self

    def factory(self, _model: ModelInfo) -> FakeProvider:
        return self

    def create(self, **request: Any) -> Iterator[ChatCompletionChunk | SimpleNamespace]:
        # Reserve the reply in request order. Rules and replies can wait on other calls.
        with self._lock:
            self.requests.append(request)
            number = len(self.requests)
            reply: Any = (
                self.replies.pop(0) if len(self.replies) > 1 else (self.replies or ["OK"])[0]
            )
        if self.write_lock_path is not None:
            database = self.write_lock_path.resolve().as_uri() + "?mode=rw"
            try:
                with closing(sqlite3.connect(database, uri=True, timeout=0)) as connection:
                    connection.execute("PRAGMA busy_timeout=0")
                    connection.execute("BEGIN IMMEDIATE")
                    connection.rollback()
            except sqlite3.OperationalError as error:
                with self._lock:
                    self.write_lock_failures.append(str(error))
        if self.rule:
            self.rule(request)
        if callable(reply) and not isinstance(reply, Exception):
            reply = reply(request)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, str):
            reply = {"content": reply}
        calls = _calls(reply, number)
        if "input" in request:
            return _events(reply, calls, number)
        return _chunks(
            reply.get("content", ""), reply.get("reasoning"),
            reply.get("finish", "tool_calls" if calls else "stop"), calls, reply.get("usage"),
        )


def model(
    model_id: str = "deepseek-flash",
    *,
    kind: str = "deepseek",
    provider_id: str | None = None,
    name: str | None = None,
    label: str | None = None,
    **profile: Any,
) -> ModelInfo:
    return ModelInfo(
        provider_id=provider_id or kind,
        provider_name=name or PRESETS[kind].name,
        provider_kind=kind,
        model_id=model_id,
        label=label or model_id,
        base_url="https://model.test/v1",
        api_key="sk-test",
        profile=profile_for(kind, model_id, **profile),
    )


def gateway(
    fake: FakeProvider,
    *models: ModelInfo,
    roles: dict[str, tuple[str, str]] | None = None,
) -> ModelGateway:
    models = models or (model(),)
    first = models[0].ref
    return ModelGateway(
        models,
        roles
        if roles is not None
        else {"analysis": (first, "low"), "ask": (first, "high"), "photos": (first, "low")},
        client_factory=fake.factory,
    )


PLANNER_MARK = "You are the planning step"


def is_planning(request: dict[str, Any]) -> bool:
    if PLANNER_MARK in str(request["messages"][0]["content"]):
        return True
    tail = str(request["messages"][-1]["content"])
    return PLANNER_MARK in tail and '"title": "Plan"' in tail


GRADER_MARK = "You are the relevance step"


def is_grading(request: dict[str, Any]) -> bool:
    return GRADER_MARK in str(request["messages"][0]["content"])


CHECKER_MARK = "You are the checking step"


def is_checking(request: dict[str, Any]) -> bool:
    return CHECKER_MARK in str(request["messages"][0]["content"])


AUDITOR_MARK = "You are the audit step"


def is_auditing(request: dict[str, Any]) -> bool:
    return AUDITOR_MARK in str(request["messages"][0]["content"])


GRADE_NOTES_MARK = "You are the grading step"


def is_grading_notes(request: dict[str, Any]) -> bool:
    return GRADE_NOTES_MARK in str(request["messages"][0]["content"])


BRIEF_KEEPER_MARK = "You are the memory step"


def is_keeping_brief(request: dict[str, Any]) -> bool:
    return BRIEF_KEEPER_MARK in str(request["messages"][0]["content"])


SENTENCE_CHECKER_MARK = "You are the sentence-checking step"


def is_sentence_checking(request: dict[str, Any]) -> bool:
    return SENTENCE_CHECKER_MARK in (
        str(request["messages"][0]["content"]) + studio_task(request)
    )


def _quiet_sentence_check(request: dict[str, Any]) -> dict[str, Any]:
    prompt = str(request["messages"][-1]["content"])
    return {
        "sentences": [
            {"n": int(n), "verdict": "supported" if re.search(r"\[\d", text) else "nonfactual"}
            for n, text in re.findall(r"^\((\d+)\) (.+)$", prompt, re.M)
        ]
    }


REVISER_MARK = "This answer did not pass the checks below."


def is_revising(request: dict[str, Any]) -> bool:
    return str(request["messages"][-1]["content"]).startswith(REVISER_MARK)


LOOKUP_MARK = "You are the look-up step"


def is_looking_up(request: dict[str, Any]) -> bool:
    return LOOKUP_MARK in str(request["messages"][0]["content"])


FRAMER_MARK = "You are the framing step"


def is_framing(request: dict[str, Any]) -> bool:
    if FRAMER_MARK in str(request["messages"][0]["content"]):
        return True
    tail = str(request["messages"][-1]["content"])
    return FRAMER_MARK in tail and '"title": "Frame"' in tail


def _body(value: Any) -> str:
    if isinstance(value, list):
        return "\n".join(str(part.get("text", "")) for part in value if isinstance(part, dict))
    return str(value or "")


def _messages(request: dict[str, Any]) -> list[dict[str, Any]]:
    """A read-only role/content view of the two SDK wire formats."""
    if "messages" in request:
        return request["messages"]
    messages = []
    for item in request.get("input", []):
        if item.get("type") == "function_call_output":
            messages.append({"role": "tool", "content": _body(item["output"])})
        elif item.get("role"):
            messages.append({**item, "content": _body(item.get("content"))})
    return messages


def _json_dicts(body: str) -> Iterator[dict[str, Any]]:
    """Tools and user data may wrap one or more JSON records in text."""
    decoder = json.JSONDecoder()
    offset = 0
    while (start := body.find("{", offset)) >= 0:
        try:
            obj, offset = decoder.raw_decode(body, start)
        except ValueError:
            offset = start + 1
        else:
            if isinstance(obj, dict):
                yield obj


def _passages(
    request: dict[str, Any], *, latest_search: bool = False,
) -> dict[int, list[str]]:
    found: dict[int, list[str]] = {}

    def collect(value: Any) -> None:
        if isinstance(value, list):
            for entry in value:
                collect(entry)
        elif isinstance(value, dict):
            ref = value.get("ref")
            if isinstance(ref, int):
                for key in ("text", "excerpt", "preview", "snippet", "context", "passage"):
                    part = value.get(key)
                    if isinstance(part, str) and part.strip():
                        found.setdefault(ref, []).append(part.strip())
            for entry in value.values():
                collect(entry)

    if latest_search:
        collect(library_search_result(request, allow_disabled=True).get("results", []))
        return found

    for message in _messages(request):
        if message["role"] not in {"tool", "user"}:
            continue
        body = _body(message.get("content"))
        if message["role"] == "user":
            if "<selected_sources>" in body:
                body = body.partition("<selected_sources>")[2].partition("</selected_sources>")[0]
            elif body.startswith("Quoted conversation data"):
                body = body[body.find("{"):] if "{" in body else ""
            else:
                body = ""
        for obj in _json_dicts(body):
            collect(obj)
        for number, passage in re.findall(r"^\[(\d+)\]\s+(.+)$", body, re.M):
            found.setdefault(int(number), []).append(passage)
    return found


def _audit_report(
    request: dict[str, Any], audit: dict[str, Any], checked: dict[str, Any] | None,
) -> dict[str, Any]:
    """Supply proofs from the disclosed snapshots without modifying explicit fake verdicts."""
    excerpts = _passages(request)
    for key, passages in audit["pinnedExcerpts"].items():
        excerpts.setdefault(int(key), []).extend(passages)
    overrides = {row["n"]: row for row in (checked or {}).get("sentences", [])}
    rows = []
    for claim in audit["claims"]:
        n, refs = claim["n"], claim["refs"]
        row = overrides.get(n, {})
        proof = []
        for ref in refs:
            spans = [part for part in excerpts.get(ref, []) if part.strip()]
            if spans:
                # Complete pinned text is a valid quote even for a paraphrased claim.
                # For sections containing Markdown tables, quote a prose paragraph rather
                # than spanning across a table block.
                quote = max(
                    enumerate(spans),
                    key=lambda pair: (pair[1] in claim["text"], pair[0]),
                )[1]
                if "\n\n" in quote and "|" in quote:
                    prose = [
                        part.strip() for part in quote.split("\n\n")
                        if part.strip() and "|" not in part
                    ]
                    if prose:
                        quote = max(prose, key=len)
                proof.append({"ref": ref, "kind": "quote", "quote": quote})
        fallback = "supported" if refs else "nonfactual"
        rows.append({"n": n, "support": proof, "verdict": fallback, **row})
    checks = (checked or {}).get("checklist")
    if checks is None:
        checks = [{"item": task["item"], "passed": True} for task in audit["checklist"]]
    return {"sentences": rows, "checklist": checks}


def _plan_call(plan: dict[str, Any]) -> dict[str, Any]:
    """Express legacy test inputs as one native call, without changing the fixture."""
    if "calls" in plan or "tool_calls" in plan:
        return plan
    action = plan.get("action", plan.get("name", ""))
    args = dict(plan.get("args") or plan.get("arguments") or {})
    query = plan.get("query", "")
    if action == "search_library":
        args["query"] = query or args.get("query") or "the question"
    elif action == "search_web":
        args["queries"] = plan.get("queries") or args.get("queries") or [query]
    elif action in {"read_source", "outline"}:
        number, _, at = query.partition(" ")
        args["ref"] = plan.get("ref") or args.get("ref") or int(number.strip("[]") or 1)
        if action == "read_source" and at:
            args["at"] = at
    elif action == "run_python":
        for key in ("goal", "code", "inputs", "packages", "artifact_ids"):
            if key in plan:
                args[key] = plan[key]
    elif action == "web.fetch" and query:
        args.setdefault("url", query)
    if plan.get("note"):
        args["note"] = plan["note"]
    call = {"name": action.replace(".", "_"), "arguments": args}
    return {"calls": [call]}


def agent_replies(
    answer: Reply,
    *plans: dict[str, Any],
    relevant: list[int] | None = None,
    verdict: dict[str, list[int]] | None = None,
    unmarked: list[str] | None = None,
    checked: dict[str, Any] | Callable[[dict[str, Any]], Any] | None = None,
    lookups: dict[str, Any] | Callable[[dict[str, Any]], Any] | None = None,
    kept: list[dict[str, Any] | int] | Callable[[dict[str, Any]], Any] | None = None,
    brief: dict[str, Any] | Callable[[dict[str, Any]], Any] | None = None,
    revised: Reply | None = None,
    framed: dict[str, Any] | Callable[[dict[str, Any]], Any] | None = None,
) -> Callable[[dict[str, Any]], Any]:
    """Replies for Ask: each planning call gets the next plan, every other call the answer.

    With no plans the agent is told to search the library with the question, then to
    answer, and a relevance check keeps ``relevant`` (all results by default).
    ``answer`` is a reply as FakeProvider takes them (text or a callable). The sentence
    checker finds nothing to change unless ``checked`` (a Check as a dict, or a function
    of the request) says so, and the look-up judges nothing unless ``lookups`` does.
    The grader accepts kept numbers or research notes, or a function of the request.
    Without explicit selections it keeps the relevant results or all results by default.
    The memory step returns an empty brief unless ``brief`` (a Brief as a dict, or a
    function of the request, returning a dict or text) says otherwise.
    """

    queue = list(plans) or [
        {"action": "search_library", "query": ""},
        {"action": "answer"},
    ]

    def reply(request: dict[str, Any]) -> Any:
        if any(tool.get("function", tool).get("name") == "report_checks"
               for tool in request.get("tools", [])):
            messages = _messages(request)
            last = messages[-1]
            if last["role"] == "user":
                for data in _json_dicts(_body(last.get("content"))):
                    if "draftHash" in data and "claims" in data:
                        found = checked(request) if callable(checked) else checked
                        args = _audit_report(request, data, found)
                        return {"calls": [{"name": "report_checks", "arguments": args}]}
            plan = queue.pop(0) if queue else {"action": "answer"}
            if plan.get("action") != "answer":
                return _plan_call(plan)
            return answer(request) if callable(answer) else answer
        if is_planning(request):
            plan = queue.pop(0) if len(queue) > 1 else queue[0]
            return json.dumps(plan)
        if is_grading(request):
            # By default the grader keeps everything the search found.
            return json.dumps(
                {"relevant": relevant if relevant is not None else list(range(1, 25))}
            )
        if is_grading_notes(request):
            if callable(kept):
                return kept(request)
            rows = kept if kept is not None else relevant
            if rows is None:
                rows = list(range(1, 25))
            if '"serves"' in request["messages"][0]["content"]:
                return json.dumps({"keep": [r if isinstance(r, dict) else {"n": r} for r in rows]})
            return json.dumps({"keep": [r["n"] if isinstance(r, dict) else r for r in rows]})
        if is_auditing(request):
            return json.dumps({"claims": unmarked or []})
        if is_checking(request):
            return json.dumps(verdict or {"supports": [], "contradicts": []})
        if is_keeping_brief(request):
            held = brief(request) if callable(brief) else brief
            return json.dumps(held or {})
        if is_sentence_checking(request):
            found = checked(request) if callable(checked) else checked
            return json.dumps(found or {"sentences": []})
        if is_looking_up(request):
            found = lookups(request) if callable(lookups) else lookups
            return json.dumps(found or {"claims": []})
        if is_framing(request):
            return framed(request) if callable(framed) else json.dumps(framed or {})
        if is_revising(request) and revised is not None:
            return revised(request) if callable(revised) else revised
        return answer(request) if callable(answer) else answer

    return reply


def library_search_result(
    request: dict[str, Any], *, allow_disabled: bool = False,
) -> dict[str, Any]:
    """Read the library observation shared by the answer and its private audit."""
    tool = next(message for message in reversed(_messages(request)) if message["role"] == "tool")
    result = json.loads(_body(tool["content"]))
    if allow_disabled and result.get("code") == "disabled":
        return {"results": []}
    assert result["status"] == "ok", result
    return result


def cite_search_pool(request: dict[str, Any]) -> str:
    """Cite only this search, even when earlier turns disclosed other passages."""
    refs = _passages(request, latest_search=True)
    if not refs:
        return "No evidence found."
    return "Retrieved evidence " + "".join(f"[{ref}]" for ref in refs) + "."


def ask_from_search(client, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Exercise retrieval with the route's question, independently of small-scope preloading."""
    service = client.app.state.knowledge_service
    fake = FakeProvider(agent_replies(
        cite_search_pool,
        {"action": "search_library", "query": payload["content"]},
        {"action": "answer"},
    ))
    with (
        patch.object(service, "models", gateway(fake)),
        patch.object(service, "preload_scope_evidence", return_value=([], "")),
        patch.object(service, "_brief_background", False, create=True),
    ):
        return ask_turn(client, session_id, payload)


def studio_task(request: dict[str, Any]) -> str:
    from gunther.studio.prompts import TASK_BOUNDARY

    return str(request["messages"][-1]["content"]).partition(TASK_BOUNDARY)[2]


def is_outlining(request: dict[str, Any]) -> bool:
    task = studio_task(request)
    return "planning a written report" in task or "Plan the storyline of a" in task


WRITER_MARK = "as instructed, changing only what the instruction needs:"


def is_writing(request: dict[str, Any]) -> bool:
    return WRITER_MARK in studio_task(request)


SUPPORT_MARK = "You are the support-check step"


def is_support_checking(request: dict[str, Any]) -> bool:
    return SUPPORT_MARK in str(request["messages"][0]["content"])


REPLACER_MARK = "changing one passage of"


def is_replacing(request: dict[str, Any]) -> bool:
    """A request to change one passage of a part (see artifact_steps.REPLACER)."""

    return REPLACER_MARK in str(request["messages"][0]["content"])


def output_replies(
    outline: dict[str, Any],
    written: Any,
    *,
    relevant: list[int] | None = None,
    unmarked: list[str] | None = None,
    verdict: dict[str, list[int]] | None = None,
    unsupported: Any = None,
    rewrite: Any = None,
    replacer: Reply | None = None,
) -> Callable[[dict[str, Any]], Any]:
    """Replies for a Studio build and for checking or revising saved versions.

    ``written`` is the sections' texts in order, or a function of (section index, prompt)
    that returns a reply (an exception is raised, as ``FakeProvider`` does).
    ``unsupported`` is a list of sentence numbers, or a function of the request.
    """

    import json
    import re

    def reply(request: dict[str, Any]) -> Any:
        system = str(request["messages"][0]["content"])
        prompt = str(request["messages"][-1]["content"])
        task = studio_task(request)
        if replacer is not None and is_replacing(request):
            if isinstance(replacer, Exception):
                raise replacer
            return replacer(request) if callable(replacer) else replacer
        title = outline["title"]
        rows = outline["sections"]
        if "You own the presentation purpose decision" in system + task:
            return '{"purpose":"general","reason":"A general deck"}'
        if "lead analyst" in task:
            return json.dumps({"answer": title})
        if is_outlining(request):
            if "Plan the storyline of a" in task:
                return json.dumps({"title": title, "slides": [
                    {"title": row["heading"],
                     "layout": "title" if not i else row.get("layout", "points")}
                    for i, row in enumerate(rows)
                ]})
            return json.dumps({"title": title, "sections": rows})
        if "Review this storyline before any slide is written." in task:
            return '{"verdict":"ready"}'
        if "\n\nYour report:\n\n" in task:
            return task.rsplit("\n\nYour report:\n\n", 1)[1]
        if "Write the full deck below" in task or "Write the report" in task:
            deck = "Write the full deck below" in task
            approved = re.findall(r"^\d+\. (.+?) — goal: ", task, re.M)
            headings = approved or [row["heading"] for row in rows]
            parts = [
                written(i, f"Write section {i + 1} of {len(headings)}: {heading}\n{task}")
                if callable(written) else written[i]
                for i, heading in enumerate(headings)
            ]
            for part in parts:
                if isinstance(part, Exception):
                    raise part
            if deck:
                return "\n\n---\n\n".join(
                    part if not i or part.startswith("<!--") else "<!-- layout: points -->\n" + part
                    for i, part in enumerate(parts)
                )
            return f"# {title}\n\n" + "\n\n".join(parts)
        if fixed := re.search(
            r"Slide \d+ as written:\n(.*?)\n\nRewrite it now", system + "\n\n" + prompt, re.S
        ):
            return fixed[1]
        if "A fact-checker compared" in task:
            return task.split("Part 1:\n", 1)[1].split("\n\nUnsupported in part", 1)[0]
        if "Choose the visual style" in system + task:
            return '{"style":"light","why":"A quiet style"}'
        if "core message" in task:
            return re.search(r"^Subtitle: (.*)$", task, re.M)[1]
        if is_grading(request):
            return json.dumps(
                {"relevant": relevant if relevant is not None else list(range(1, 41))}
            )
        if is_auditing(request):
            return json.dumps({"claims": unmarked or []})
        if is_sentence_checking(request):
            quiet = _quiet_sentence_check(request)
            if task and unsupported:
                flagged = unsupported(request) if callable(unsupported) else unsupported
                for sentence in quiet["sentences"]:
                    if sentence["n"] in flagged:
                        sentence["verdict"] = "not"
            return json.dumps(quiet)
        if is_checking(request):
            return json.dumps(verdict or {"supports": [], "contradicts": []})
        if is_support_checking(request):
            flagged = unsupported(request) if callable(unsupported) else unsupported
            prompt = str(request["messages"][-1]["content"])
            numbers = [int(n) for n in re.findall(r"^\[(\d+)\]", prompt, re.M)]
            return json.dumps(
                {
                    "unsupported": flagged or [],
                    "supported": [n for n in numbers if n not in (flagged or [])],
                }
            )
        asked = re.search(
            r"^(Write|Rewrite) (?:section|slide) (\d+)(?:\.| as instructed)", task, re.M,
        )
        if asked is None:
            # Anything else a model is asked while a library is set up (reading a source).
            return "{}"
        index = int(asked.group(2)) - 1
        answer = rewrite if asked.group(1) == "Rewrite" and rewrite is not None else written
        return answer(index, system + "\n" + prompt) if callable(answer) else answer[index]

    return reply


ORCHESTRATOR_MARK = "You are the orchestrator of Gunther's Artifacts"
ANSWERER_MARK = "You are Gunther, answering a question about"


def is_orchestrating(request: dict[str, Any]) -> bool:
    """A request for the Artifacts agent's next decision (see artifact_agent.ORCHESTRATOR)."""

    return str(request["messages"][0]["content"]).startswith(ORCHESTRATOR_MARK)


def is_answering(request: dict[str, Any]) -> bool:
    """A request to answer a question about an artifact (see artifact_agent.ANSWERER)."""

    return str(request["messages"][0]["content"]).startswith(ANSWERER_MARK)


def orchestrator_replies(
    decisions: list[Any],
    inner: Callable[[dict[str, Any]], Any],
    *,
    answer: Reply = "It says so.",
) -> Callable[[dict[str, Any]], Any]:
    """Replies for a turn of the Artifacts agent: each decision call gets the next of
    ``decisions`` (a dict, or a function of the request that returns one), then the last
    again; the answerer gets ``answer``; every other request is ``inner``'s (the skill's)."""

    import json

    queue = list(decisions)

    def reply(request: dict[str, Any]) -> Any:
        if is_orchestrating(request):
            chosen = queue.pop(0) if len(queue) > 1 else queue[0]
            if callable(chosen):
                chosen = chosen(request)
            return chosen if isinstance(chosen, str) else json.dumps(chosen)
        if is_answering(request):
            return answer(request) if callable(answer) else answer
        return inner(request)

    return reply
