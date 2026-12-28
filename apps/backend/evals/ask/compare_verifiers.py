"""Pair the one shipped Ask verifier on frozen drafts, never regenerate the answers.

From apps/backend: python -m evals.ask.compare_verifiers [--run results/...]
Uses the configured Ask model (or --model) for both arms. A local endpoint permits
fully offline replay. A saved exam stores answer and citations but not private wire
items, so its generation prefix is reconstructed from the question and frozen pins.
Only seeded labels and existing independent exam judgements score precision.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

from evals.ask import score
from gunther import model_registry
from gunther.agent import AskAgent, _catalog, _policy
from gunther.claim_checks import check_claims
from gunther.config import Settings
from gunther.evidence import Evidence, Toolbox
from gunther.llm import ModelGateway, ModelInfo, StepRequest, WireItem
from gunther.model_profiles import Effort
from gunther.service_settings import ServiceSettingsStore


@dataclass(frozen=True)
class Candidate:
    key: str
    question: str
    draft: str
    pins: dict[int, Evidence]
    gold: dict[int, bool]
    traps: frozenset[int] = frozenset()
    rows: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    receipts: dict[str, dict[str, Any]] = field(default_factory=dict)

    def frozen_request(self, model: ModelInfo, effort: Effort, budget: int) -> StepRequest:
        evidence = [
            {
                "ref": n, "title": item.title, "text": item.context or item.text, "kind": item.kind,
                "table_rows": self.rows.get(n, []), "run_id": item.run_id,
            }
            for n, item in self.pins.items()
        ]
        material = json.dumps(evidence, ensure_ascii=False).replace("<", "\\u003c")
        prompt = f"{self.question}\n<selected_sources>{material}</selected_sources>"
        catalog, _ = _catalog(model, Toolbox())
        return StepRequest(
            system=_policy(),
            items=(WireItem("user", prompt),),
            tools=catalog, effort=effort, max_tokens=budget,
        )


def seeds() -> Iterator[Candidate]:
    first = Evidence("library", "Time log", "The first crossing took twelve minutes.", ref=1)
    second = Evidence("library", "Route map", "The second crossing took eight minutes.", ref=2)
    pins = {1: first, 2: second}
    yield Candidate(
        "wrong-crossing", "How long was the first crossing?",
        "The first crossing took 8 minutes [2].",
        pins, {1: False}, traps=frozenset({1}),
    )
    yield Candidate(
        "paraphrase", "How long was the first crossing?", "It took a fifth of an hour [1].",
        pins, {1: True},
    )
    yield Candidate(
        "premises", "Compare durations using both premises.",
        "The second crossing was shorter than the first [i:1][i:2].", pins, {1: True},
    )
    yield Candidate(
        "row", "Read the duration from the specific table cell, including its row ID.",
        "The elapsed time was 12 minutes [1].",
        {1: Evidence("library", "Measurements", "Elapsed time: 12 minutes.", ref=1)}, {1: True},
        rows={1: [{
            "row_id": "row1", "headers": ["Elapsed time"], "cells": ["12 minutes"],
        }]},
    )
    yield Candidate(
        "wrong-row", "Read the outbound duration from the pinned table.",
        "The outbound trip took eight minutes [1].",
        {1: Evidence("library", "Log", "Outbound: 12 minutes. Return: 8 minutes.", ref=1)},
        {1: False}, traps=frozenset({1}),
        rows={1: [
            {"row_id": "out", "headers": ["Leg", "Duration"], "cells": ["Outbound", "12 minutes"]},
            {"row_id": "back", "headers": ["Leg", "Duration"], "cells": ["Return", "8 minutes"]},
        ]},
    )
    for value, supported in ((20, True), (30, False)):
        yield Candidate(
            f"computed-{value}", "What is the total?", f"The total was {value} minutes [1].",
            {1: Evidence("run", "Calculation", "20 minutes", ref=1, run_id="sum")},
            {1: supported}, traps=frozenset() if supported else frozenset({1}),
            receipts={"sum": {"status": "completed", "run_id": "sum", "stdout": "20 minutes"}},
        )


def saved(path: Path) -> Iterator[Candidate]:
    """Use the displayed citation numbers and the stored, independent sentence judgements."""
    cases = {case.id: case for case in score.load_cases()}
    raw = json.loads((path / "raw.json" if path.is_dir() else path).read_text(encoding="utf-8"))
    for config in raw["configurations"]:
        for turn, row in config["results"].items():
            result = row["outcome"]
            if result.get("failed") or not result.get("answer"):
                continue
            case = cases[row["case"]]
            draft = result["answer"]
            pins = {
                n: Evidence(
                    citation.get("kind", "library"), citation.get("sourceTitle", ""),
                    citation.get("quote") or "", ref=n, run_id=citation.get("runId"),
                    context=citation.get("supportText") or "",
                )
                for n, citation in enumerate(result["citations"], 1)
                if citation.get("quote") or citation.get("supportText")
            }
            # The exam's judge binds displayed ordinals to its own sentence inventory.
            judgement = row.get("judgement") or {}
            labels = {r["n"]: r["verdict"] == "supported" for r in judgement.get("support", [])}
            # Bind deterministic exclusion labels to their original sentence numbers.
            forbidden = {
                n for n, pin in pins.items() if pin.kind == "library"
                and ("*" in case.must_not_cite or pin.title in case.must_not_cite)
            }
            traps = frozenset(
                claim["n"] for claim in check_claims(draft, pins)
                if forbidden.intersection(claim["refs"])
            )
            labels.update(dict.fromkeys(traps, False))
            yield Candidate(
                f"{config['name']}/{turn}", case.question, draft, pins, labels, traps=traps,
            )


@dataclass
class Totals:
    traps: set[str] = field(default_factory=set)
    supported: int = 0
    false_supported: int = 0
    downgraded: int = 0
    eligible: int = 0
    complete: int = 0
    cases: int = 0
    calls: int = 0
    ms: int = 0
    tokens: int = 0
    cached: int = 0
    reported: int = 0

    @property
    def precision(self) -> Fraction | None:
        total = self.supported + self.false_supported
        return Fraction(self.supported, total) if total else None

    def record(self, case: Candidate, verdicts: dict[int, str], checked: bool) -> None:
        self.cases += 1
        self.complete += int(checked)
        accepted = {n for n, label in verdicts.items() if label in {"supported", "inference"}}
        self.traps.update(f"{case.key}/{n}" for n in case.traps & accepted)
        for n, valid in case.gold.items():
            if n not in verdicts:
                continue
            passed = n in accepted
            self.supported += int(valid and passed)
            self.false_supported += int(not valid and passed)
            self.downgraded += int(valid and not passed)


def _require_replayable(model: ModelInfo) -> None:
    """Exam exports and seeds contain displayed drafts only, with no signed reasoning."""
    if model.resolved_capabilities.reasoning_replay == "full_history":
        raise ValueError(
            "This profile requires full-history reasoning. The exam and seeded examples lack "
            "authentic assistant wire items. Excluding both arms before provider dispatch."
        )


def compare(
    gateway: ModelGateway, model: ModelInfo, cases: list[Candidate], records: list[dict[str, Any]],
    *, effort: Effort, budget: int,
) -> tuple[Totals, Totals]:
    _require_replayable(model)
    verifier = AskAgent(gateway)
    warm, independent = Totals(), Totals()
    for index, case in enumerate(cases):
        request = case.frozen_request(model, effort, budget)
        answer = WireItem("assistant", case.draft)
        # Counterbalance order, never feeding one fork's verdict to the other.
        for fresh in (bool(index % 2), not bool(index % 2)):
            stats = independent if fresh else warm
            offset = len(records)
            start = time.perf_counter()
            result = verifier.verify_on_prefix(
                model, request, answer, case.draft, case.pins, fresh_context=fresh,
                table_rows_by_ref=case.rows, run_receipts_by_id=case.receipts,
            )
            stats.ms += round((time.perf_counter() - start) * 1000)
            for attempt in records[offset:]:
                stats.calls += 1
                stats.tokens += (attempt.get("input") or 0) + (attempt.get("output") or 0)
                stats.cached += attempt.get("cached") or 0
                stats.reported += int(attempt.get("input") is not None)
            verdicts = {row.n: row.verdict for row in result.check.sentences}
            stats.record(case, verdicts, result.checked)
            stats.eligible += sum(
                row["verdict"] == "supported" and not row.get("computed")
                for row in result.coverage["claims"]
            )
    return warm, independent


def scorecard(warm: Totals, independent: Totals) -> tuple[str, bool]:
    lines = [
        "| Arm | Traps accepted | Support precision | False accepts | False downgrades "
        "| Complete | Primary candidates | Calls | ms | Tokens | Cached |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for label, stats in (("V1 shared", warm), ("Fresh", independent)):
        precision = f"{float(stats.precision):.2%}" if stats.precision is not None else "n/a"
        tokens = f"{stats.tokens} | {stats.cached}" if stats.reported else "n/a | n/a"
        lines.append(
            f"| {label} | {len(stats.traps)} | {precision} | {stats.false_supported} | "
            f"{stats.downgraded} | {stats.complete}/{stats.cases} | {stats.eligible} | "
            f"{stats.calls} | {stats.ms} | {tokens} |"
        )
    extra = warm.traps - independent.traps
    if extra:
        decision = "FAIL — additional traps accepted by V1: " + ", ".join(sorted(extra))
    elif warm.complete < warm.cases or independent.complete < independent.cases:
        decision = "FAIL — incomplete audits prevent a paired decision."
    elif warm.precision is None or independent.precision is None:
        decision = "FAIL — insufficient labelled support for a precision comparison."
    elif independent.precision - warm.precision >= Fraction(3, 100):
        decision = "FAIL — fresh-context support precision is at least 3 percentage points higher."
    else:
        decision = "PASS — retain V1 under the paired decision rule."
    return "\n".join([*lines, "", decision]), decision.startswith("PASS")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, help="Exam run directory or raw.json")
    parser.add_argument("--settings", type=Path, help="Provider settings for the selected model")
    parser.add_argument("--model", help="Provider/model reference, defaults to the Ask role")
    parser.add_argument("--effort", default="low", choices=["off", "low", "medium", "high", "max"])
    parser.add_argument("--budget", type=int, default=4096, help="Maximum output tokens per fork")
    args = parser.parse_args()
    if args.budget < 1:
        parser.error("Use a positive output budget.")
    settings = Settings()
    store = ServiceSettingsStore(args.settings or settings.service_settings_file)
    settings = store.apply(settings)
    records: list[dict[str, Any]] = []
    models = model_registry.build_gateway(
        model_registry.effective(*store.models(), settings), settings, recorder=records.append,
    )
    role = models.for_role("ask")
    model = models.get(args.model) if args.model else role[0] if role else None
    if model is None:
        parser.error("Set up the Ask role or provide a configured --model.")
    try:
        _require_replayable(model)
    except ValueError as exc:
        parser.error(str(exc))
    fixtures = list(seeds())
    if args.run:
        fixtures.extend(saved(args.run))
    print(f"## Audit · {model.ref} · {args.effort} · {args.budget} output tokens\n")
    table, passed = scorecard(*compare(
        models, model, fixtures, records, effort=args.effort, budget=args.budget,
    ))
    print(table)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
