"""One accounting path for an Ask run, including final checks and JSON repairs."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from threading import Lock
from typing import Any

from gunther.answer_runs import check_stop
from gunther.context import ContextLimits, Cost
from gunther.llm import (
    REQUEST_ADMISSION,
    REQUEST_CHARGE,
    ModelError,
    ModelGateway,
    ModelInfo,
    StepEvent,
    StepRequest,
    StepResult,
)


class RunBudget:
    """Share admission and accounting across all workers of one run."""

    def __init__(
        self,
        searches_limit: int,
        reads_limit: int,
        gathering_limit: int,
        total_limit: int,
        searches: int = 0,
        reads: int = 0,
        model_calls: int = 0,
        gathering_calls: int = 0,
        phase: str = "gather",
        seen: set[tuple[str, str]] | None = None,
        exhausted: list[str] | None = None,
        *,
        steps_limit: int | None = None,
        tool_calls_limit: int | None = None,
        steps: int = 0,
        tool_calls: int = 0,
    ) -> None:
        self._lock = Lock()
        self.searches_limit = searches_limit
        self.reads_limit = reads_limit
        self.gathering_limit = gathering_limit
        self.total_limit = total_limit
        self.steps_limit = steps_limit if steps_limit is not None else total_limit
        self.tool_calls_limit = (
            tool_calls_limit if tool_calls_limit is not None else searches_limit + reads_limit
        )
        self._steps = steps
        self._tool_calls = tool_calls
        self._searches = searches
        self._reads = reads
        self._model_calls = model_calls
        self._gathering_calls = gathering_calls
        self._phase = phase
        self._seen = set(seen or ())
        self._exhausted = list(exhausted or ())

    @property
    def phase(self) -> str:
        with self._lock:
            return self._phase

    @phase.setter
    def phase(self, value: str) -> None:
        with self._lock:
            self._phase = value

    @property
    def searches(self) -> int:
        with self._lock:
            return self._searches

    @property
    def reads(self) -> int:
        with self._lock:
            return self._reads

    @property
    def model_calls(self) -> int:
        with self._lock:
            return self._model_calls

    @property
    def gathering_calls(self) -> int:
        with self._lock:
            return self._gathering_calls

    @property
    def seen(self) -> set[tuple[str, str]]:
        with self._lock:
            return self._seen.copy()

    @property
    def exhausted(self) -> list[str]:
        with self._lock:
            return self._exhausted.copy()

    def _mark_exhausted(self, resource: str) -> None:
        # Called under the same lock as the limit check.
        if resource not in self._exhausted:
            self._exhausted.append(resource)

    @property
    def steps(self) -> int:
        with self._lock:
            return self._steps

    @property
    def tool_calls(self) -> int:
        with self._lock:
            return self._tool_calls

    def admit_tool(self) -> bool:
        """Charge every attempted dispatch, including invalid or unauthorized calls."""
        with self._lock:
            if self._tool_calls >= self.tool_calls_limit:
                self._mark_exhausted("toolCalls")
                return False
            self._tool_calls += 1
            return True

    def admit_search(self, tool: str, query: str) -> bool:
        marker = (tool, " ".join(query.casefold().split()))
        with self._lock:
            if marker in self._seen:
                return False
            if self._searches >= self.searches_limit:
                self._mark_exhausted("searches")
                return False
            self._seen.add(marker)
            self._searches += 1
            return True

    def admit_read(self) -> bool:
        with self._lock:
            if self._reads >= self.reads_limit:
                self._mark_exhausted("reads")
                return False
            self._reads += 1
            return True

    def _remaining_model_calls(self) -> int:
        remaining = self.total_limit - self._model_calls
        if self._phase == "gather":
            remaining = min(remaining, self.gathering_limit - self._gathering_calls)
        return max(0, remaining)

    def remaining_model_calls(self) -> int:
        with self._lock:
            return self._remaining_model_calls()

    def admit_model(self) -> None:
        _admit_models([self])

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "used": {
                    "searches": self._searches,
                    "reads": self._reads,
                    "steps": self._steps,
                    "toolCalls": self._tool_calls,
                    "modelCalls": self._model_calls,
                    "gatheringCalls": self._gathering_calls,
                },
                "limits": {
                    "searches": self.searches_limit,
                    "reads": self.reads_limit,
                    "steps": self.steps_limit,
                    "toolCalls": self.tool_calls_limit,
                    "modelCalls": self.total_limit,
                    "gatheringCalls": self.gathering_limit,
                },
                "exhausted": self._exhausted.copy(),
            }


def _admit_models(budgets: list[RunBudget], *, step: bool = False) -> None:
    """Admit one model request across all nested budgets without partial charges."""
    unique: list[RunBudget] = []
    seen: set[int] = set()
    for budget in budgets:
        if id(budget) not in seen:
            seen.add(id(budget))
            unique.append(budget)
    with ExitStack() as stack:
        for budget in sorted(unique, key=id):
            stack.enter_context(budget._lock)
        check_stop()
        steps = [budget for budget in unique if step and budget._phase != "check"]
        full = [budget for budget in steps if budget._steps >= budget.steps_limit]
        if full:
            for budget in full:
                budget._mark_exhausted("steps")
            raise ModelError("The step budget is exhausted.")
        exhausted = [budget for budget in unique if not budget._remaining_model_calls()]
        if exhausted:
            for budget in exhausted:
                budget._mark_exhausted("modelCalls")
            raise ModelError("The run's model-call budget is exhausted.")
        for budget in steps:
            budget._steps += 1
        for budget in unique:
            budget._model_calls += 1
            if budget._phase == "gather":
                budget._gathering_calls += 1


class BudgetedGateway:
    """Admits stand-in gateways too; the real gateway also meters its repair request."""

    def __init__(self, gateway: Any, budget: RunBudget):
        self.gateway, self.budget = gateway, budget

    def _unwrap(self) -> tuple[Any, list[RunBudget]]:
        budgets = [self.budget]
        target = self.gateway
        while type(target) is BudgetedGateway:
            budgets.append(target.budget)
            target = target.gateway
        return target, budgets

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        check_stop()
        target, budgets = self._unwrap()
        send = getattr(target, method)
        parent = REQUEST_CHARGE.get()

        def charge() -> None:
            if parent is not None:
                parent()
            _admit_models(budgets, step=method == "step")

        if not isinstance(target, ModelGateway):
            # A stand-in has no lower-level send hook. Its call is the request.
            if (admit := REQUEST_ADMISSION.get()) is not None:
                admit()
            charge()
            return send(*args, **kwargs)

        # The provider gateway charges at dispatch, after any retry or cache-probe wait.
        token = REQUEST_CHARGE.set(charge)
        try:
            return send(*args, **kwargs)
        finally:
            REQUEST_CHARGE.reset(token)

    def step(
        self, model: ModelInfo, request: StepRequest, *,
        on_event: Callable[[StepEvent], None] | None = None,
    ) -> StepResult:
        return self._call("step", model, request, on_event=on_event)

    def measure_step(self, model: ModelInfo, request: StepRequest) -> Cost:
        return self.gateway.measure_step(model, request)

    def complete(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("complete", *args, **kwargs)

    def complete_json(self, *args: Any, **kwargs: Any) -> Any:
        return self._call("complete_json", *args, **kwargs)

    def measure(self, model: ModelInfo, **kwargs: Any) -> Cost:
        return self.gateway.measure(model, **kwargs)

    def context_limits(self, model: ModelInfo) -> ContextLimits:
        return self.gateway.context_limits(model)

    def context_window(self, model: ModelInfo) -> int | None:
        return self.gateway.context_window(model)

    def for_role(self, role: str) -> Any:
        finder = getattr(self.gateway, "for_role", None)
        return finder(role) if finder else None
