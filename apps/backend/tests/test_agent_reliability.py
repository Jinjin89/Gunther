"""Coverage and resource limits must describe the work actually performed."""

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event, Lock, get_ident
from types import SimpleNamespace

import httpx
import openai
import pytest
from fake_models import FakeProvider, agent_replies, api_error, gateway, is_sentence_checking, model
from pydantic import BaseModel

from gunther import claim_checks, trace, usage
from gunther.agent import AskAgent
from gunther.answer_runs import Stopped, stopping_on
from gunther.ask_research import Budget
from gunther.brief import Brief, SettledItem, _enforce
from gunther.checks import coverage_of
from gunther.claim_checks import check_claims, check_evidence_hash
from gunther.evidence import Evidence, Tool, Toolbox
from gunther.llm import ContextLengthError, ModelError, ModelGateway, StepRequest, WireItem
from gunther.output_checks import check_part
from gunther.run_budget import BudgetedGateway, RunBudget


def accept_batch(request):
    prompt = str(request["messages"][-1]["content"])
    return {
        "sentences": [
            {"n": int(n), "verdict": "supported"} for n in re.findall(r"^\((\d+)\)", prompt, re.M)
        ]
    }


def test_trace_normalizes_values_before_snapshotting_under_lock():
    class LockedText(str):
        def __init__(self, text):
            self.lock = Lock()

    class Detail:
        def __str__(self):
            return "detail"

    value = LockedText("locked")
    recording = trace.Trace()
    with trace.tracing(recording), trace.step(value, value, data={value: (value, Detail())}) as row:
        trace.update(row, extra=[1, 1.25, True, None, value])
    snapshot = recording.out()
    [step] = snapshot["steps"]
    assert all(type(item) is str for item in (
        step["kind"], step["label"], *step["data"], *step["data"]["locked"], step["extra"][-1],
    ))
    assert step["data"]["locked"] == ["locked", "detail"]
    assert json.loads(json.dumps(snapshot)) == snapshot
    step["data"]["locked"].clear()
    assert recording.out()["steps"][0]["data"]["locked"] == ["locked", "detail"]


def test_fake_provider_reserves_replies_before_running_unlocked_callbacks():
    entered, release = Event(), Event()

    def rule(request):
        if request["id"] == 1:
            entered.set()
            assert release.wait(5)

    def second(request):
        release.set()
        return "two"

    fake = FakeProvider("one", second, rule=rule)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(fake.create, id=1)
        assert entered.wait(5)
        other = executor.submit(fake.create, id=2)
        replies = [next(f.result(timeout=5)).choices[0].delta.content for f in (first, other)]
    assert fake.requests == [{"id": 1}, {"id": 2}]
    assert replies == ["one", "two"]


def test_parallel_checks_inherit_trace_and_usage_and_merge_in_claim_order():
    barrier, second_finished = Barrier(2), Event()
    finishing = []
    recording = trace.Trace()

    def check(request):
        prompt = request["messages"][-1]["content"]
        first = "(1) First [1]." in prompt
        label = "first" if first else "second"
        assert usage.current()["ref"] == "answer"
        assert ("Whole answer:" in prompt) == first
        assert trace.current() is recording
        with trace.step("worker", label) as step:
            barrier.wait(timeout=5)
            if first:
                assert second_finished.wait(timeout=5)
            trace.note("nested", label)
            trace.update(step, batch=label)
        finishing.append(label)
        if not first:
            second_finished.set()
        return {
            "sentences": [{"n": 1, "verdict": "partly", "missing": label}],
            "checklist": [{"item": 1, "passed": first}],
        }

    fake = FakeProvider(agent_replies("unused", checked=check))
    models = gateway(fake)
    budget = RunBudget(0, 0, 4, 4)
    agent = AskAgent(BudgetedGateway(models, budget))
    with trace.tracing(recording), usage.job(ref="answer"), trace.step("answer", "Answer"):
        result = agent.check_claim_records(
            models.models[0], "Question", "First [1]. Second [1].",
            {1: Evidence("library", "Source", "Evidence.")},
            checklist=["Be clear."], parallel=True, limit=1,
        )
        trace.note("after", "Merged")
        snapshot = recording.out()
    assert finishing == ["second", "first"]
    assert budget.model_calls == 2
    assert [(v.n, v.missing) for v in result.sentences] == [(1, "first"), (2, "second")]
    assert [row.passed for row in result.checklist] == [True]
    assert result._coverage["status"] == "complete"
    assert "ms" not in snapshot["steps"][0]
    final = recording.out()
    assert final.keys() == {"version", "totalMs", "steps"} and final["version"] == 1
    [answer] = final["steps"]
    assert "ms" in answer and "atMs" in answer
    assert [step["kind"] for step in answer["children"]] == ["check", "check", "after"]
    for batch in answer["children"][:2]:
        [call] = batch["children"]
        assert call["kind"] == "model"
        [worker] = call["children"]
        label = batch["verdicts"][0]["missing"]
        assert worker["batch"] == worker["label"] == worker["children"][0]["label"] == label
        assert f"(1) {label.title()} [1]." in call["messages"][-1]["content"]


def test_parallel_failures_report_first_batch_even_if_it_finishes_last():
    barrier, second_failed = Barrier(2), Event()
    caller = get_ident()

    def reply(request):
        prompt = request["messages"][-1]["content"]
        if get_ident() == caller:
            assert second_failed.is_set()
            assert "(1) First." in prompt and "Whole answer:" not in prompt
            raise ModelError("first failure")
        barrier.wait(timeout=5)
        if "Whole answer:" in prompt:
            assert second_failed.wait(timeout=5)
            raise ContextLengthError("Checklist too long", model_ref="test")
        second_failed.set()
        raise ModelError("second failure")

    fake = FakeProvider(reply)
    models = gateway(fake)
    notes = []
    result = AskAgent(models).check_claim_records(
        models.models[0], "Question", "First. Second.", {}, checklist=["Clear"],
        notes=notes, parallel=True, limit=1,
    )
    assert result._incomplete and result._coverage["unchecked"] == 2
    assert notes == [
        "The method checklist exceeded the model's context window.",
        "Citations were not checked: first failure",
        "Verification is unavailable: 2 of 2 claims remain unchecked.",
    ]
    assert [r["reason"] for r in result._coverage["claims"]] == [
        "Check unavailable: first failure", "Check unavailable: second failure",
    ]
    assert len(fake.requests) == 3


def test_strict_checker_fails_before_running_or_mutating_later_supplied_rows():
    caller = get_ident()

    def reply(request):
        assert get_ident() == caller
        assert "(1) First." in request["messages"][-1]["content"]
        raise ModelError("first failure")

    fake = FakeProvider(reply)
    models = gateway(fake)
    text = "First. Second. Third."
    claims = check_claims(text, {})
    for claim in claims:
        claim.pop("reason")
    before = [row.copy() for row in claims]
    with pytest.raises(ModelError, match="first failure"):
        AskAgent(models).check_claim_records(
            models.models[0], "Question", text, {}, claims=claims,
            parallel=True, limit=1, raise_model_error=True,
        )
    assert len(fake.requests) == 1 and claims == before


@pytest.mark.parametrize(("remaining", "empty_first"), [(3, False), (4, False), (4, True)])
@pytest.mark.parametrize("fast", ["First", "Second"])
def test_json_repairs_have_deterministic_budget_admission(remaining, empty_first, fast):
    barrier, fast_finished = Barrier(2), Event()
    initial, retries = [], []

    def reply(request):
        messages = request["messages"]
        name = "First" if "(1) First [1]." in messages[1]["content"] else "Second"
        if name not in initial:
            barrier.wait(timeout=5)
            if name != fast:
                assert fast_finished.wait(timeout=5)
            initial.append(name)
            fast_finished.set()
            return "" if empty_first else "broken json"
        repair = len(messages) > 2
        retries.append((name, repair))
        if not repair:
            return "broken json"
        return json.dumps({"sentences": [{"n": 1, "verdict": "supported"}]})

    fake = FakeProvider(reply)
    models = gateway(fake)
    budget = RunBudget(0, 0, remaining, remaining)
    result = AskAgent(BudgetedGateway(models, budget)).check_claim_records(
        models.models[0], "Question", "First [1]. Second [1].",
        {1: Evidence("library", "Paper", "Both results.")}, limit=1, parallel=True,
    )
    assert initial[0] == fast
    assert len(fake.requests) == budget.model_calls == remaining
    both_fit = remaining == 4 and not empty_first
    expected = [("First", False)] if empty_first else []
    expected.append(("First", True))
    if both_fit:
        expected.append(("Second", True))
    assert retries == expected
    assert [r["verdict"] for r in result._coverage["claims"]] == [
        "supported", "supported" if both_fit else "unchecked",
    ]


def test_early_retries_cannot_spend_queued_batches_first_sends():
    def reply(request):
        messages = request["messages"]
        if "(1) Entry 0 [1]." in messages[1]["content"]:
            return "" if len(messages) == 2 else "invalid"
        return json.dumps(accept_batch(request))

    fake = FakeProvider(reply)
    models = gateway(fake)
    budget = RunBudget(0, 0, 6, 6)
    result = AskAgent(BudgetedGateway(models, budget)).check_claim_records(
        models.models[0], "Question", " ".join(f"Entry {n} [1]." for n in range(6)),
        {1: Evidence("library", "Paper", "Entries.")}, limit=1, parallel=True,
    )
    assert len(fake.requests) == budget.model_calls == 6
    assert [v.n for v in result.sentences] == [2, 3, 4, 5, 6]


def test_later_batch_releases_cold_probe_before_waiting_to_retry(monkeypatch):
    second_started, abort = Event(), Event()
    order = []

    def reply(request):
        name = "first" if "First [1]." in request["messages"][1]["content"] else "second"
        order.append(name)
        if not second_started.is_set():
            second_started.set()
            raise httpx.ConnectError("connection closed before the first chunk")
        return json.dumps(accept_batch(request))

    target = model("custom", kind="compatible")
    models = gateway(FakeProvider(reply), target)
    send = models.complete_json

    def start_second_first(*args, **kwargs):
        if "First [1]." in kwargs["prompt"]:
            assert second_started.wait(5)
        return send(*args, **kwargs)

    monkeypatch.setattr(models, "complete_json", start_second_first)
    budget = RunBudget(0, 0, 3, 3)

    def run():
        with stopping_on(abort):
            return AskAgent(BudgetedGateway(models, budget)).check_claim_records(
                target, "Question", "First [1]. Second [1].",
                {1: Evidence("library", "Paper", "Both results.")},
                parallel=True, limit=1, cache_key="cold",
            )

    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            result = executor.submit(run).result(timeout=10)
        finally:
            abort.set()
    assert order == ["second", "first", "second"]
    assert result._coverage["status"] == "complete" and budget.model_calls == 3
    assert not models._cache_key_probes


@pytest.mark.parametrize(("parallel", "count", "remaining"), [
    (True, 3, 2), (True, 1, 2), (False, 3, 3),
])
def test_scarce_single_and_direct_checks_are_inline_in_source_order(parallel, count, remaining):
    caller = get_ident()
    sent = []

    def check(request):
        assert get_ident() == caller
        sent.append(request["messages"][-1]["content"].split("(1) ")[1])
        return accept_batch(request)

    models = gateway(FakeProvider(agent_replies("unused", checked=check)))
    budget = RunBudget(0, 0, remaining, remaining)
    claims = [f"Entry {n} [1]." for n in range(count)]
    result = AskAgent(BudgetedGateway(models, budget)).check_claim_records(
        models.models[0], "Question", " ".join(claims),
        {1: Evidence("library", "Source", "Entries.")}, parallel=parallel, limit=1,
    )
    assert sent == claims[:remaining] and budget.model_calls == len(sent)
    assert result._coverage["unchecked"] == count - len(sent)


def test_reused_verdicts_reapply_markers_support_notes_and_lookup_offsets():
    text = "Measured [1]. Suggests [1]. Partial [1]. Wrong [1]. Memory [?]. Question?"
    evidence = {1: Evidence("library", "Paper", "Measured.")}
    labels = ("supported", "inference", "partly", "not", "unsourced", "nonfactual")
    response = {"sentences": [
        {"n": n, "verdict": label, "missing": "Extent unknown" if n == 3 else ""}
        for n, label in enumerate(labels, 1)
    ]}
    fake = FakeProvider(agent_replies("unused", checked=response))
    models = gateway(fake)
    target = models.models[0]
    agent = AskAgent(models)
    marked, draft, support, leads = agent.check_sentences(target, "Question", text, evidence)
    assert marked == "Measured [1]. Suggests [i:1]. Partial [p:1]. Wrong [?]. Memory [?]. Question?"
    assert support == ["Extent unknown"] and len(leads) == 2
    again, checked, notes, eligible = agent.check_sentences(
        target, "Question", text, evidence, prior=draft,
    )
    assert (again, notes, eligible) == (marked, support, leads)
    assert len(fake.requests) == 1 and not checked._incomplete
    assert checked._coverage == draft._coverage and checked._coverage["unchecked"] == 0
    assert checked._coverage["status"] == "complete" and checked.sentences == draft.sentences


def checked_draft(text, evidence, *, claims=None):
    models = gateway(FakeProvider(agent_replies("unused", checked=accept_batch)))
    return AskAgent(models).check_claim_records(
        models.models[0], "Question", text, evidence, claims=claims, record_reuse=True,
    )


def test_reuse_work_is_opt_in_and_prefix_storage_is_bounded(monkeypatch):
    text = "A measured value [1]. " * 2400
    assert len(text) == 52_800
    calls = []
    build = claim_checks._claim_contexts

    def record(text, claims, marked):
        calls.append(len(claims))
        return build(text, claims, marked)

    monkeypatch.setattr(claim_checks, "_claim_contexts", record)
    models = gateway(FakeProvider(agent_replies("unused", checked=accept_batch)))
    agent = AskAgent(models)
    target = models.models[0]
    direct = agent.check_claim_records(target, "Question", text, {})
    assert not calls and not direct._reuse_meta
    _, draft, _, _ = agent.check_sentences(target, "Question", text, {})
    assert calls == [600] and len(draft._reuse_meta) == 600
    assert len(draft._coverage["claims"]) == 2400
    assert draft._coverage["claims"][600]["reason"] == "Claim limit exceeded"
    assert all(len(meta.block_prefix) == hashlib.sha256().digest_size for meta in draft._reuse_meta)
    assert len({meta.block_prefix for meta in draft._reuse_meta}) == 600
    assert draft._reuse_meta[0].previous is None
    for context, row in zip(draft._reuse_meta[1:], draft._coverage["claims"][:599], strict=True):
        assert context.previous == (row["start"], row["end"])


@pytest.mark.parametrize("markers", [("-", "-"), ("1)", "2)")])
def test_list_introduction_invalidates_every_item_but_not_the_next_list(markers):
    first, second = markers
    text = (
        f"Drug A:\n{first} It decreased beta [1].\n{second} It reduced pain [1]."
        "\n\nOther results:\n- It stayed stable [1]."
    )
    evidence = {1: Evidence("library", "Study", "Drug A decreased beta and reduced pain.")}
    draft = checked_draft(text, evidence)
    revised = text.replace("Drug A:", "Drug B:")
    fake = FakeProvider(agent_replies("unused", checked={"sentences": [
        {"n": 1, "verdict": "nonfactual"},
        {"n": 2, "verdict": "not"},
        {"n": 3, "verdict": "not"},
    ]}))
    models = gateway(fake)
    result = AskAgent(models).check_claim_records(
        models.models[0], "Question", revised, evidence, prior=draft,
    )
    [sent] = fake.requests
    assert sent["messages"][-1]["content"].split("Answer, by sentence:\n")[1] == (
        "(1) Drug B:\n"
        "Context (for reference only, do not return a verdict): Drug B:\n"
        f"(2) {first} It decreased beta [1].\n(3) {second} It reduced pain [1]."
    )
    assert [row.verdict for row in result.sentences[1:3]] == ["not", "not"]
    assert result.sentences[-1].verdict == "supported"


@pytest.mark.parametrize("subject", [
    "## Drug A\n",
    "# Drug A\n\n### Results\n",
    "Drug A was tested. ",
    "- Drug A was tested. ",
    "- Drug A was tested.\n  ",
    "> Drug A was tested.\n>\n> ",
])
def test_changed_heading_or_preceding_prose_rechecks_the_subject_of_a_claim(subject):
    evidence = {1: Evidence("library", "Study", "Only drug A decreased beta.")}
    text = subject + "It decreased beta [1]."
    draft = checked_draft(text, evidence)
    revised = text.replace("Drug A", "Drug B")

    def judge(request):
        prompt = request["messages"][-1]["content"]
        assert "Drug B" in prompt and "It decreased beta [1]." in prompt
        return {"sentences": [
            {"n": int(n), "verdict": "not" if "It decreased" in line else "nonfactual"}
            for n, line in re.findall(r"^\((\d+)\) (.+)$", prompt, re.M)
        ]}

    fake = FakeProvider(agent_replies("unused", checked=judge))
    models = gateway(fake)
    marked, result, _, _ = AskAgent(models).check_sentences(
        models.models[0], "Question", revised, evidence, prior=draft,
    )
    assert len(fake.requests) == 1
    assert marked.endswith("It decreased beta [?].") and result.sentences[-1].verdict == "not"


def test_recheck_ignores_later_sentences_other_paragraphs_and_headings_inside_code():
    evidence = {1: Evidence("library", "Study", "A decrease.")}
    text = "## Results\n\nOther [1].\n\n~~~\n## Example\n~~~\n\nDrug A [1]. It decreased beta [1]."
    draft = checked_draft(text, evidence)
    revised = text.replace("Other", "Changed").replace("Example", "Code") + " Added [1]."
    fake = FakeProvider(agent_replies("unused", checked=accept_batch))
    models = gateway(fake)
    result = AskAgent(models).check_claim_records(
        models.models[0], "Question", revised, evidence, prior=draft,
    )
    [sent] = fake.requests
    assert sent["messages"][-1]["content"].endswith(
        "Answer, by sentence:\n"
        "Context (for reference only, do not return a verdict): ## Results\n"
        "(1) Changed [1].\n"
        "Context (for reference only, do not return a verdict): It decreased beta [1].\n"
        "(2) Added [1]."
    )
    assert result._coverage["status"] == "complete"
    assert not any("has_unsourced" in row for row in result._coverage["claims"])


def test_projected_marker_is_private_and_decides_support_and_reuse():
    text = "Measured [1]."
    evidence = {1: Evidence("library", "Paper", "Measured.")}
    [row] = check_claims(text, evidence)
    assert "has_unsourced" not in row
    prior = checked_draft(text, evidence, claims=[{**row, "has_unsourced": True}])
    assert prior.sentences[0].verdict == "unsourced"
    assert "has_unsourced" not in prior._coverage["claims"][0]
    fake = FakeProvider(agent_replies("unused", checked=accept_batch))
    models = gateway(fake)
    result = AskAgent(models).check_claim_records(
        models.models[0], "Question", text, evidence, prior=prior,
    )
    assert len(fake.requests) == 1 and result.sentences[0].verdict == "supported"


def test_recheck_consumes_matches_once_and_keeps_fresh_positions_for_duplicates():
    evidence = {1: Evidence("library", "Paper", "Measured.")}
    text = "Measured [1]."
    prior = checked_draft(text, evidence)
    [original] = prior._coverage["claims"]
    original.update(verdict="inference", reason="", start=500, end=600, n=12)
    fake = FakeProvider(agent_replies("unused", checked=accept_batch))
    models = gateway(fake)
    revised = "New [1].\n\nMeasured [1].\n\nMeasured [1]."
    marked, check, _, _ = AskAgent(models).check_sentences(
        models.models[0], "Question", revised, evidence, prior=prior,
    )
    assert marked == "New [1].\n\nMeasured [i:1].\n\nMeasured [1]."
    [sent] = fake.requests
    assert sent["messages"][-1]["content"].endswith("(1) New [1].\n(2) Measured [1].")
    assert [(v.n, v.verdict) for v in check.sentences] == [
        (1, "supported"), (2, "inference"), (3, "supported"),
    ]
    claims = check._coverage["claims"]
    assert len(claims) == 3 and claims[1]["start"] < claims[2]["start"] < len(revised)
    assert claims[1]["id"] != original["id"] and original["n"] == 12


@pytest.mark.parametrize("change", [
    {"verdict": "not"}, {"reason": "Other reason"}, {"verdict": "unchecked"},
])
def test_recheck_does_not_reuse_disagreeing_draft_occurrences(change):
    evidence = {1: Evidence("library", "Paper", "Measured.")}
    text = "Measured [1].\n\nMeasured [1]."
    prior = checked_draft(text, evidence)
    for row in prior._coverage["claims"]:
        row.update(verdict="partly", reason="Unknown")
    prior._coverage["claims"][-1].update(change)
    fake = FakeProvider(agent_replies("unused", checked=accept_batch))
    models = gateway(fake)
    result = AskAgent(models).check_claim_records(
        models.models[0], "Question", text, evidence, prior=prior,
    )
    [sent] = fake.requests
    assert sent["messages"][-1]["content"].count("Measured [1].") == 2
    assert [v.verdict for v in result.sentences] == ["supported", "supported"]


@pytest.mark.parametrize("change", [
    {"evidenceHash": None}, {"evidenceHash": "different"}, {"refs": [2]},
    {"tableRow": [1, 1]}, {"tableHeader": "| Column |"},
    {"verdict": "unchecked"}, {"verdict": "unavailable"},
])
def test_prior_requires_complete_matching_checker_inputs(change):
    text = "Measured [1]."
    evidence = {1: Evidence("library", "Source", "Measured.")}
    prior = checked_draft(text, evidence)
    [original] = prior._coverage["claims"]
    original.update(verdict="inference", reason="")
    original.update(change)
    fake = FakeProvider(agent_replies("unused", checked=accept_batch))
    models = gateway(fake)
    result = AskAgent(models).check_claim_records(
        models.models[0], "Question", text, evidence, prior=prior,
    )
    assert len(fake.requests) == 1 and result.sentences[0].verdict == "supported"


def test_recheck_matches_completed_claims_in_a_partial_draft_without_trusting_invalid_refs():
    evidence = {1: Evidence("library", "Paper", "Measured.")}
    text = "Measured [1]. Missing [2]. Pending [1]."
    prior = checked_draft(text, evidence)
    for row in prior._coverage["claims"][:2]:
        row.update(verdict="supported", reason="")
    prior._coverage["claims"][-1].update(verdict="unchecked", reason="No verdict returned")
    fake = FakeProvider(agent_replies("unused", checked=accept_batch))
    models = gateway(fake)
    result = AskAgent(models).check_claim_records(
        models.models[0], "Question", text, evidence, prior=prior,
    )
    [sent] = fake.requests
    assert sent["messages"][-1]["content"].endswith(
        "Answer, by sentence:\n"
        "Context (for reference only, do not return a verdict): Missing [2].\n"
        "(1) Pending [1]."
    )
    assert result._coverage["status"] == "partial"
    assert [c["verdict"] for c in result._coverage["claims"]] == [
        "supported", "unchecked", "supported",
    ]


def test_all_75_claims_are_checked_in_batches_including_the_last_sentence():
    fake = FakeProvider(agent_replies("unused", checked=accept_batch))
    chosen = gateway(fake)
    agent = AskAgent(chosen)
    text = "\n".join(f"Observed result number {n} was measured [1]." for n in range(75))
    evidence = Evidence("library", "Trial", "All numbered results were measured.", ref=1)
    _, check, _, _ = agent.check_sentences(
        chosen.models[0], "Results?", text, {1: evidence}, limit=20
    )
    assert check._coverage["status"] == "complete"
    assert check._coverage["checked"] == 75
    assert len(fake.requests) == 4
    assert check._coverage["claims"][-1]["verdict"] == "supported"


def test_adjacent_tables_use_their_own_headers_in_the_checker():
    fake = FakeProvider(agent_replies("unused", checked=accept_batch))
    chosen = gateway(fake)
    text = (
        "| Measure | Savings (%) |\n| --- | --- |\n| Raw | 18 [1] |\n\n"
        "| Measure | Duration (days) |\n| --- | --- |\n| Median | 7 [1] |"
    )
    AskAgent(chosen).check_sentences(
        chosen.models[0], "Results?", text,
        {1: Evidence("library", "Trial", "Raw savings were 18%, median duration 7 days.")},
        limit=1,
    )
    prompts = "\n".join(request["messages"][-1]["content"] for request in fake.requests)
    assert "| Raw | 18 [1] | (Table header | Measure | Savings (%) |)" in prompts
    assert "| Median | 7 [1] | (Table header | Measure | Duration (days) |)" in prompts


def test_checker_shares_system_and_sources_across_drafts_and_checklists():
    fake = FakeProvider(agent_replies("unused", checked=accept_batch))
    target = model("custom", kind="compatible")
    agent = AskAgent(gateway(fake, target))
    evidence = {
        2: Evidence("library", "Later", "The second reading was seven."),
        1: Evidence("library", "Earlier", "The first reading was four."),
    }
    draft = "Seven followed four [2][1]."
    item = "Report both measurements."
    agent.check_sentences(
        target, "Compare.", draft, evidence, checklist=[item], cache_key="ask-1",
    )
    agent.check_sentences(
        target, "What changed?", "Four rose to seven [1][2].", evidence, cache_key="ask-1",
    )
    first, second = fake.requests
    assert all(is_sentence_checking(request) for request in fake.requests)
    assert all(request["prompt_cache_key"] == "ask-1" for request in fake.requests)
    assert first["messages"][0] == second["messages"][0]
    system = first["messages"][0]["content"]
    assert draft not in system and item not in system
    before, after = (request["messages"][-1]["content"] for request in fake.requests)
    prefix, task = before.split("\n\nQuestion:", 1)
    assert prefix.startswith("Sources:\n[1]") and "[2] (library · Later)" in prefix
    assert after.startswith(prefix + "\n\nQuestion:")
    assert item in task and f"Whole answer:\n{draft}" in task
    assert item not in after and "Whole answer:" not in after


def test_automatic_lookup_checks_local_library_only_never_web():
    local = [
        Evidence("library", f"Record {n}", f"Archive register entry {n}.", ref=n)
        for n in range(1, 9)
    ]
    local[0] = replace(local[0], text="The archive opened in 1990.")
    extra = Evidence("library", "Notice", "The observatory closed in 2001.")
    fake = FakeProvider(
        '{"claims":[{"claim":1,"supports":[1]},{"claim":2,"supports":[1]}]}',
    )
    target = model("custom", kind="compatible")
    agent = AskAgent(gateway(fake, target))
    adopted = []
    lib_queries = []
    web_queries = []

    def adopt(item):
        adopted.append(item)
        return item if item.ref else replace(item, ref=9)

    def search_library(query):
        lib_queries.append(query)
        return [extra]

    def search_web(query):
        web_queries.append(query)
        return [
            Evidence(
                "web", "Web Notice", "The observatory closed in 2001.", url="https://example.test",
            )
        ]

    claims = ["The archive opened in 1990", "The observatory closed in 2001"]
    draft = f"{claims[0]} [?]. {claims[1]} [?]."
    coverage = {"claims": check_claims(draft, {})}
    text = agent.look_up(
        target, draft,
        Toolbox((
            Tool("search_library", "Search", search_library, "the library"),
            Tool("search_web", "Search", search_web, "the web"),
        )),
        adopt, [], [], lambda _: None, pool=local, coverage=coverage, cache_key="ask-2",
    )
    assert text == f"{claims[0]} [1]. {claims[1]} [9]."
    assert lib_queries == [claims[1]] and web_queries == [] and adopted == [local[0], extra]
    assert [claim["refs"] for claim in coverage["claims"]] == [[1], [9]]
    assert coverage["claims"][1]["evidence"] == [list(extra.key)]
    assert coverage["claims"][1]["evidenceHash"] == check_evidence_hash([9], {9: extra})
    prompt = fake.requests[0]["messages"][-1]["content"]
    assert "Claim 1: " + claims[0] in prompt and "[8] Record 8" in prompt
    assert "Claim 2: " + claims[1] in prompt and "[1] Notice" in prompt
    assert all(req["prompt_cache_key"] == "ask-2" for req in fake.requests)


def test_lookup_uses_the_eligible_occurrence_after_earlier_markers_change_length():
    fake = FakeProvider(agent_replies(
        "unused",
        checked={"sentences": [
            {"n": 1, "verdict": "inference"},
            {"n": 2, "verdict": "nonfactual"},
            {"n": 3, "verdict": "unsourced"},
        ]},
        lookups={"claims": [{"claim": 1, "supports": [1]}]},
    ))
    models = gateway(fake)
    agent = AskAgent(models)
    target = models.models[0]
    checked, check, _, eligible = agent.check_sentences(
        target, "Results?", "An inference [8]. Same observation [?]. Same observation [?].",
        {8: Evidence("library", "Earlier", "A measurement.", ref=8)},
    )
    hit = Evidence("library", "Later", "Same observation.", ref=9)
    tool = Tool("search_library", "Search", lambda _: [hit], "the library")
    text = agent.look_up(
        target, checked, Toolbox((tool,)), lambda item: item, [], [], lambda _: None,
        only=eligible, admit_search=RunBudget(1, 0, 0, 0).admit_search, coverage=check._coverage,
    )
    assert text == "An inference [i:8]. Same observation [?]. Same observation [9]."
    _, untouched, resolved = check._coverage["claims"]
    assert untouched["verdict"] == "nonfactual" and untouched["refs"] == []
    assert resolved["verdict"] == "supported" and resolved["refs"] == [9]
    assert "Claim 2:" not in fake.requests[-1]["messages"][-1]["content"]


@pytest.mark.parametrize("tool_name", ["search_library"])
def test_repeated_claims_share_one_search_but_get_independent_verdicts(tool_name):
    fake = FakeProvider(agent_replies(
        "unused",
        checked={"sentences": [{"n": 1, "verdict": "unsourced"}, {"n": 2, "verdict": "unsourced"}]},
        lookups={"claims": [{"claim": 1, "supports": [1]}, {"claim": 2, "supports": [2]}]},
    ))
    models = gateway(fake)
    agent = AskAgent(models)
    target = models.models[0]
    checked, check, _, eligible = agent.check_sentences(
        target, "Verify.", "The count rose [?]. The count rose [?].", {},
    )
    queries = []
    kind = "web" if tool_name == "search_web" else "library"
    first = Evidence(kind, "First", "The count rose.", ref=5)
    second = Evidence(kind, "Second", "An independent count rose.", ref=6)

    def search(query):
        queries.append(query)
        return [first] * 8 + [second]

    steps = []
    budget = RunBudget(1, 0, 0, 0)
    text = agent.look_up(
        target, checked, Toolbox((Tool(tool_name, "Search", search, kind),)),
        lambda item: item, steps, [], lambda _: None,
        only=eligible, admit_search=budget.admit_search, coverage=check._coverage,
    )
    assert text == "The count rose [5]. The count rose [6]."
    assert queries == ["The count rose"] and len(steps) == budget.searches == 1
    assert [claim["refs"] for claim in check._coverage["claims"]] == [[5], [6]]
    prompt = fake.requests[-1]["messages"][-1]["content"]
    assert prompt.count("[1] First:") == prompt.count("[2] Second:") == 2
    assert "[3]" not in prompt


@pytest.mark.parametrize("reverse", [True, False])
def test_conflicting_duplicate_lookup_verdicts_always_leave_the_marker(reverse):
    votes = [{"claim": 1, "supports": [1]}, {"claim": 1, "contradicts": [2]}]
    fake = FakeProvider(agent_replies(
        "unused", lookups={"claims": votes[::-1] if reverse else votes},
    ))
    models = gateway(fake)
    draft = "The count rose [?]."
    adopted = []
    notes = []
    evidence = [
        Evidence("library", "A", "The count rose.", ref=4),
        Evidence("library", "B", "The count fell.", ref=5),
    ]
    coverage = {"claims": check_claims(draft, {})}
    text = AskAgent(models).look_up(
        models.models[0], draft, Toolbox(), lambda item: adopted.append(item) or item,
        [], notes, lambda _: None, pool=evidence, coverage=coverage,
    )
    assert text == draft and not adopted and not notes
    assert coverage["claims"][0]["verdict"] == "unchecked"


def test_checker_lookup_and_hash_use_the_selected_passage_instead_of_the_original_card():
    fake = FakeProvider(agent_replies(
        "unused", checked=accept_batch, lookups={"claims": [{"claim": 1, "supports": [1]}]},
    ))
    models = gateway(fake)
    target = models.models[0]
    agent = AskAgent(models)
    snapshot = "Earlier measurements.\n" * 50 + "The reservoir filled in April."
    item = Evidence("library", "Report", "Original approach.", context=snapshot, ref=4)
    _, check, _, _ = agent.check_sentences(
        target, "When?", "The reservoir filled in April [4].", {4: item},
    )
    draft = "The reservoir filled in April [?]."
    coverage = {"claims": check_claims(draft, {})}
    answer = agent.look_up(
        target, draft, Toolbox(), lambda hit: hit, [], [], lambda _: None,
        pool=[item], coverage=coverage,
    )
    assert answer == "The reservoir filled in April [4]."
    assert len(fake.requests) == 2
    for request in fake.requests:
        prompt = request["messages"][-1]["content"]
        assert snapshot in prompt and item.text not in prompt
    expected = check_evidence_hash([4], {4: item})
    assert coverage["claims"][0]["evidenceHash"] == check._coverage["claims"][0]["evidenceHash"]
    assert coverage["claims"][0]["evidenceHash"] == expected
    assert expected != check_evidence_hash([4], {4: replace(item, context="")})


def test_missing_verdict_is_unchecked_even_when_the_provider_returns_valid_json():
    fake = FakeProvider(
        agent_replies("unused", checked={"sentences": [{"n": 1, "verdict": "supported"}]})
    )
    chosen = gateway(fake)
    _, check, _, _ = AskAgent(chosen).check_sentences(
        chosen.models[0],
        "Results?",
        "First result [1]. Second result [1].",
        {1: Evidence("library", "Trial", "Both results.")},
    )
    assert check._coverage["status"] == "partial"
    assert check._coverage["checked"] == 1 and check._coverage["unchecked"] == 1
    assert check._coverage["claims"][1]["verdict"] == "unchecked"


def test_retry_rechecks_a_claim_when_the_passage_context_changes():
    fake = FakeProvider(agent_replies("unused", checked=accept_batch))
    chosen = gateway(fake)
    agent = AskAgent(chosen)
    text = "First result [1]. Second result [2]."
    evidence = {
        1: Evidence("library", "Trial", "The first result."),
        2: Evidence("library", "Trial", "The second result."),
    }
    first = check_part(
        agent, chosen.models[0], "Results?", text, evidence, limit=20,
    )
    evidence[2] = Evidence(
        "library", "Trial", "The second result.", context="The earlier result was corrected."
    )
    retried = check_part(
        agent, chosen.models[0], "Results?", text, evidence, limit=20, prior=first,
    )
    prompt = fake.requests[-1]["messages"][-1]["content"]
    assert "First result" not in prompt and "Second result" in prompt
    assert [row["verdict"] for row in retried.values()] == ["supported", "supported"]
    assert len(fake.requests) == 2


@pytest.mark.parametrize("status", ["partial", "unavailable"])
def test_ask_and_artifacts_derive_coverage_from_the_same_verdicts(status):
    reply = (
        '{"sentences":[{"n":1,"verdict":"supported"}]}'
        if status == "partial" else ModelError("The Checker is unavailable")
    )
    chosen = gateway(FakeProvider(reply))
    agent = AskAgent(chosen)
    text = "First result [1]. Second result [1]."
    evidence = {1: Evidence("library", "Trial", "Both results.")}

    _, answer, _, _ = agent.check_sentences(chosen.models[0], "Results?", text, evidence)
    state = check_part(agent, chosen.models[0], "Results?", text, evidence, limit=20)
    coverage = coverage_of(state, "section")
    assert coverage == {**answer._coverage, "answerHash": "section"}
    assert coverage["status"] == status
    assert {row["stage"] for row in state.values()} == {"checker"}


def test_source_budget_splits_batches_and_never_silently_drops_a_claim():
    fake = FakeProvider(agent_replies("unused", checked=accept_batch))
    chosen = gateway(fake)
    evidence = {
        n: Evidence("library", str(n), "Quote", context="Evidence. " * 600) for n in range(1, 11)
    }
    text = "\n".join(f"Result {n} is supported [{n}]." for n in range(1, 11))
    _, check, _, _ = AskAgent(chosen).check_sentences(
        chosen.models[0], "Results?", text, evidence, limit=40
    )
    assert check._coverage["status"] == "complete" and len(fake.requests) >= 3
    oversized = "One comparison [1][2][3][4][5]."
    before = len(fake.requests)
    _, check, _, _ = AskAgent(chosen).check_sentences(
        chosen.models[0], "Results?", oversized, evidence
    )
    assert check._coverage["unchecked"] == 1 and len(fake.requests) == before
    assert "context budget" in check._coverage["claims"][0]["reason"]


@pytest.mark.parametrize("question", [
    "Shorten this paragraph:\nA long supplied\n   paragraph.",
    "Compare “the trial results” and ‘the’ in this statement.",
    "Compare 「数字银行」 with “one two”.",
    "Check the statement: Measured twice.",
])
def test_quoting_the_question_cannot_bypass_the_private_audit(question):
    draft = "Measured twice [?]."
    fake = FakeProvider(agent_replies(
        draft, {"action": "answer"},
        checked={"sentences": [{"n": 1, "support": [], "verdict": "unsourced"}]},
    ))
    chosen = gateway(fake)
    result = AskAgent(chosen).run(question, [], Toolbox(), chosen.models[0], "off")
    generation, audit = fake.requests
    assert audit["tools"] == generation["tools"]
    assert audit["messages"][:-2] == generation["messages"]
    assert audit["messages"][-2]["content"] == result.content == draft
    assert '"draftHash"' in audit["messages"][-1]["content"]
    assert result.checked and result.coverage["status"] == "complete"
    assert result.coverage["claims"][0]["verdict"] == "unsourced"
    assert result.budget_usage["used"]["searches"] == 0


def test_quoted_passage_does_not_cancel_an_explicit_search_or_authorize_a_false_quote():
    searches = []
    fake = FakeProvider(agent_replies(
        "Measured twice [1].",
        {"action": "search_library", "query": "trial"},
        {"action": "answer"},
        checked={"sentences": [{
            "n": 1, "support": [{"ref": 1, "kind": "quote", "quote": "Measured twice."}],
            "verdict": "supported",
        }]},
    ))
    chosen = gateway(fake)

    def find(query):
        searches.append(query)
        return [Evidence("library", "Trial", "Measured once.")]

    tool = Tool("search_library", "Library", find, "library")
    result = AskAgent(chosen).run(
        "Check the statement: “Measured twice.”", [], Toolbox((tool,)), chosen.models[0], "off",
    )
    opened, answer, audit = fake.requests
    assert searches == ["trial"]
    assert answer["messages"][-1]["role"] == "tool"
    assert "Measured once." in answer["messages"][-1]["content"]
    assert audit["messages"][:-2] == answer["messages"]
    assert opened["tools"] == answer["tools"] == audit["tools"]
    assert audit["messages"][-2]["content"] == "Measured twice [1]."
    assert result.checked and result.coverage["checked"] == 1
    assert result.content == "Measured twice [?]."
    assert result.coverage["claims"][0]["verdict"] == "unsourced"


class StructuredReply(BaseModel):
    value: int


@pytest.mark.parametrize("stop_before_send", [True, False])
def test_stopped_initial_request_or_json_repair_is_not_charged(stop_before_send):
    stopped = Event()

    def reply(request):
        stopped.set()
        return "malformed"

    fake = FakeProvider(reply)
    models = gateway(fake)
    budget = RunBudget(0, 0, 2, 2)
    if stop_before_send:
        stopped.set()
    with stopping_on(stopped), pytest.raises(Stopped):
        BudgetedGateway(models, budget).complete_json(
            models.models[0], StructuredReply, system="", prompt="Three",
        )
    assert budget.model_calls == len(fake.requests) == (0 if stop_before_send else 1)


def test_stop_during_client_setup_prevents_both_charge_and_send():
    stopped = Event()
    fake = FakeProvider("unused")
    target = model()

    def client(_):
        stopped.set()
        return fake

    budget = RunBudget(0, 0, 1, 1)
    models = BudgetedGateway(ModelGateway([target], client_factory=client), budget)
    with stopping_on(stopped), pytest.raises(Stopped):
        models.complete(target, system="", messages="Question")
    assert budget.model_calls == len(fake.requests) == 0


def test_twelve_workers_share_one_budget_across_phase_changes():
    workers = 12
    gate = Barrier(workers, timeout=10)
    # Four gathering steps, three final steps, then two reserved private checks.
    budget = RunBudget(
        searches_limit=7, reads_limit=5, gathering_limit=4, total_limit=9,
        steps_limit=7, tool_calls_limit=workers,
    )
    fake = FakeProvider("Done.")
    models = gateway(fake)
    sender = BudgetedGateway(models, budget)
    request = StepRequest(system="Rules", items=(WireItem("user", "Review."),))

    def call():
        try:
            sender.step(models.models[0], request)
        except ModelError as exc:
            assert "budget" in str(exc)
            return False
        return True

    def phase(name):
        if gate.wait() == 0:
            budget.phase = name
        gate.wait()

    def work(number):
        gate.wait()
        query = "Example   search" if number % 2 else " example SEARCH "
        shared = budget.admit_search("library", query)
        gate.wait()
        distinct = budget.admit_search("library", f"query {number}")
        read = budget.admit_read()
        tool = budget.admit_tool()
        gathering = call()
        snapshot = budget.snapshot()
        phase("finalize")
        final = call()
        retry = budget.admit_tool()
        phase("check")
        return shared, distinct, read, tool, gathering, final, retry, call(), snapshot

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(work, range(workers)))
    columns = zip(*results, strict=True)
    shared, distinct, reads, tools, gathering, final, retries, checks, snapshots = columns
    assert (sum(shared), sum(distinct), sum(reads)) == (1, 6, 5)
    assert (sum(tools), sum(retries)) == (workers, 0)
    assert (sum(gathering), sum(final), sum(checks)) == (4, 3, 2)
    for snapshot in snapshots:
        used = snapshot["used"]
        assert used["modelCalls"] == used["gatheringCalls"] == used["steps"] <= 4
        assert used["searches"] <= 7 and used["reads"] <= 5 and used["toolCalls"] <= workers
    summary = budget.snapshot()
    assert summary["used"] == summary["limits"] == {
        "searches": 7, "reads": 5, "steps": 7, "toolCalls": workers,
        "modelCalls": 9, "gatheringCalls": 4,
    }
    assert len(fake.requests) == budget.model_calls == 9
    assert sorted(summary["exhausted"]) == ["modelCalls", "reads", "searches", "steps", "toolCalls"]
    summary["exhausted"].clear()
    assert len(budget.exhausted) == 5 and len(budget.seen) == 7


def test_budgeted_gateway_forwards_cache_keys_and_charges_each_json_attempt():
    fake = FakeProvider("Hi", "invalid", '{"value":3}')
    target = model("custom", kind="openai")
    budget = RunBudget(0, 0, 3, 3)
    models = BudgetedGateway(gateway(fake, target), budget)
    models.complete(target, system="", messages="Hello", cache_key="ask-1")
    result, _ = models.complete_json(
        target, StructuredReply, system="", prompt="Three", cache_key="ask-2",
    )
    assert result.value == 3 and budget.model_calls == 3
    assert [req["prompt_cache_key"] for req in fake.requests] == ["ask-1", "ask-2", "ask-2"]


def test_json_repair_cannot_escape_total_model_budget():
    fake = FakeProvider("malformed", '{"value": 3}')
    chosen = gateway(fake)
    budget = RunBudget(1, 1, 1, 1)
    with pytest.raises(ModelError, match="budget"):
        BudgetedGateway(chosen, budget).complete_json(
            chosen.models[0], StructuredReply, system="Return JSON.", prompt="Three.", effort="off"
        )
    assert len(fake.requests) == 1 and budget.model_calls == 1


def test_provider_setting_retry_counts_as_an_actual_request():
    fake = FakeProvider(api_error(openai.BadRequestError, 400, "Unknown effort setting"), "Answer")
    chosen = gateway(fake)
    budget = RunBudget(1, 1, 2, 2)
    answer = BudgetedGateway(chosen, budget).complete(
        chosen.models[0], system="Answer.", messages="Hi", effort="high"
    )
    assert answer.text == "Answer"
    assert budget.model_calls == len(fake.requests) == 2


def test_searches_are_metered_during_generation_and_never_retried_after_publication():
    searches = []
    fake = FakeProvider(agent_replies(
        "The trial lasted ten days [?].",
        {"action": "search_library", "query": "duration"},
        {"action": "answer"},
        checked={"sentences": [{"n": 1, "verdict": "unsourced", "support": []}]},
    ))
    chosen = gateway(fake)
    tool = Tool("search_library", "Library", lambda q: searches.append(q) or [], "library")
    result = AskAgent(chosen).run(
        "Check the duration", [], Toolbox((tool,)), chosen.models[0], "off",
        budget=Budget(searches=2),
    )
    used = result.budget_usage["used"]
    assert result.content == "The trial lasted ten days [?]."
    assert result.checked and searches == ["duration"]
    assert used["searches"] == used["toolCalls"] == 1
    assert (used["steps"], used["modelCalls"]) == (2, 3)
    assert "searches" not in result.budget_usage["exhausted"]
    assert len(fake.requests) == 3


def test_an_extra_requested_search_cannot_spend_the_reserved_final_and_audit_calls():
    searches = []
    fake = FakeProvider(agent_replies(
        "The trial lasted ten days [?].",
        {"action": "search_library", "query": "duration"},
        {"action": "search_library", "query": "length"},
        {"action": "answer"},
    ))
    chosen = gateway(fake)
    tool = Tool("search_library", "Library", lambda q: searches.append(q) or [], "library")
    result = AskAgent(chosen).run(
        "Verify the duration", [], Toolbox((tool,)), chosen.models[0], "off",
        budget=Budget(searches=1),
    )
    assert searches == ["duration"] and result.checked
    assert result.budget_usage["used"]["searches"] == 1
    assert result.budget_usage["used"]["toolCalls"] == 2
    assert "searches" in result.budget_usage["exhausted"]
    assert len(fake.requests) == 4


def test_identity_uses_full_quotes_or_revision_blocks_and_counts_copies_once():
    common = "Repeated opening " * 20
    one = Evidence("library", "Same title", common + "First ending.")
    two = Evidence("library", "Same title", common + "Different ending.")
    assert one.key != two.key
    cite = SimpleNamespace(
        source_id="copy-a",
        source_revision_id="revision-a",
        block_id="block-a",
        work_identifier="doi:10.1234/work",
    )
    original = Evidence("library", "Paper", "Quote", payload=(cite, None))
    other = Evidence(
        "library",
        "Download",
        "Other paragraph",
        payload=(
            SimpleNamespace(
                source_id="copy-b",
                source_revision_id="revision-b",
                block_id="block-b",
                work_identifier=cite.work_identifier,
            ),
            None,
        ),
    )
    assert original.key != other.key and original.source_key == other.source_key


def test_a_valid_reference_does_not_settle_an_unchecked_or_reworded_new_fact():
    brief = Brief(
        settled=[
            SettledItem(text="The drug cures everyone.", refs=[1], by="sources"),
            SettledItem(text="The trial measured response.", refs=[1], by="sources"),
        ]
    )
    safe = _enforce(brief, {1}, supported_claims=["The trial measured response [1]."])
    assert [item.text for item in safe.settled] == ["The trial measured response."]
    assert "The drug cures everyone." in safe.open


def test_a_broken_connection_is_sent_once_more_then_is_a_model_error():
    broke = httpx.RemoteProtocolError("peer closed connection")
    fake = FakeProvider(broke, "Answer")
    chosen = gateway(fake)
    answer = chosen.complete(chosen.models[0], system="Answer.", messages="Hi", effort="off")
    assert answer.text == "Answer" and len(fake.requests) == 2

    fake = FakeProvider(broke, broke)
    chosen = gateway(fake)
    with pytest.raises(ModelError, match="connection .* broke"):
        chosen.complete(chosen.models[0], system="Answer.", messages="Hi", effort="off")
    # A streamed answer someone may have read part of is not sent again.
    fake = FakeProvider(broke, "Answer")
    chosen = gateway(fake)
    with pytest.raises(ModelError):
        chosen.complete(
            chosen.models[0], system="Answer.", messages="Hi", effort="off", on_text=lambda _: None
        )


def test_an_empty_answer_is_asked_for_once_more():
    fake = FakeProvider("", "Answer")
    chosen = gateway(fake)
    answer = chosen.complete(chosen.models[0], system="Answer.", messages="Hi", effort="off")
    assert answer.text == "Answer" and len(fake.requests) == 2
    fake = FakeProvider("", "")
    chosen = gateway(fake)
    with pytest.raises(ModelError, match="empty answer"):
        chosen.complete(chosen.models[0], system="Answer.", messages="Hi", effort="off")
