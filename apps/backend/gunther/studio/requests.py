"""Shared material prompts and model workers that warm the prompt cache."""

from __future__ import annotations

import contextvars
from collections.abc import Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from itertools import islice
from threading import Lock, local
from typing import TYPE_CHECKING, Literal

from gunther import usage
from gunther.answer_runs import check_stop
from gunther.context import tokens
from gunther.llm import ContextLengthError
from gunther.outputs import Spec
from gunther.studio import prompts as P

if TYPE_CHECKING:
    from gunther.studio.material import Material

WORKERS = 12
_worker = local()


def _mark_worker() -> None:
    _worker.in_pool = True


_pool = ThreadPoolExecutor(WORKERS, thread_name_prefix="studio", initializer=_mark_worker)


def _in_context(function):
    """Run ``function`` in a copy of this thread's context (traces, budgets) on a worker."""

    context = contextvars.copy_context()
    return lambda *args: context.copy().run(function, *args)


def studio_cache_key(conversation_id: str | None = None) -> str | None:
    """Artifact turns bind the conversation ID to the outputs job, including planning."""

    if not conversation_id:
        job = usage.current()
        if job["job"] == "outputs":
            conversation_id = job["ref"]
    return f"studio:{conversation_id}" if conversation_id else None


MATERIAL_PREFIX = "The material:\n\n"


def text_limit(max_tokens: int) -> int:
    # Text calls leave room for thinking even on a short reply.
    return max(max_tokens, 16_000)


@contextmanager
def material_send(prompt: str):
    """Identify the failed wire request even when a worker propagates the error."""
    try:
        yield
    except ContextLengthError as error:
        error.studio_material = prompt.startswith(MATERIAL_PREFIX)
        raise


def material_request(
    material: Material | str | None, task: str, spec: Spec | None = None, *,
    system: str = P.STUDIO_BASE, room: int = 0,
    view: Literal["read", "check", "list"] = "read", cited: Sequence[int] = (),
    extra_suffix: str = "", followup: str = "",
    gateway=None, model=None, effort=None, max_tokens=None, schema=None,
) -> tuple[str, str]:
    """One opening for every step reading the same build's material."""

    if spec is not None:
        task = P.with_preferences(task, spec)
    task += followup
    suffix = extra_suffix + P.TASK_BOUNDARY + task
    if material is None:
        return system, suffix
    if not isinstance(material, str):
        beside = 0
        if material.form == "notes" and material.limits.effective_window is not None:
            fixed = MATERIAL_PREFIX + suffix
            if gateway is not None and model is not None:
                cost = gateway.measure(
                    model, system=system, messages=fixed, effort=effort,
                    max_tokens=max_tokens, schema=schema, schema_at="end",
                )
                beside, room = cost.input, cost.reserve
            else:
                beside = tokens(system) + tokens(fixed)
                if model is not None:
                    room = model.profile.dialect.reserve_tokens(
                        effort, max_tokens, window=material.limits.window,
                    )
        material = material.text(beside=beside, view=view, cited=cited, room=room)
    return system, MATERIAL_PREFIX + material + suffix


def request_map(function, items, workers: int):
    """Return results in input order, with a per-call limit on pending Studio requests."""

    def call(item):
        check_stop()
        return function(item)

    if getattr(_worker, "in_pool", False):
        # An outer request can hold the last worker while waiting for these results.
        return [call(item) for item in items]

    call_in_context = _in_context(call)
    remaining = iter(items)
    results = []
    pending = {}

    def submit(item):
        pending[_pool.submit(call_in_context, item)] = len(results)
        results.append(None)

    try:
        for item in islice(remaining, workers):
            submit(item)
        while pending:
            completed, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in completed:
                results[pending.pop(future)] = future.result()
            for item in islice(remaining, len(completed)):
                submit(item)
    finally:
        wait(future for future in pending if not future.cancel())
    return results


def warm_map(function, items, workers: int, progress=None):
    """Finish the first item before submitting the rest, preserving context and order.
    ``progress(done, total)`` hears each finished item, one at a time."""

    items = list(items)
    if not items:
        return []
    lock, finished = Lock(), [0]

    def counted(item):
        out = function(item)
        if progress is not None:
            with lock:
                finished[0] += 1
                progress(finished[0], len(items))
        return out

    first = request_map(counted, items[:1], 1)
    return first + request_map(counted, items[1:], workers)
