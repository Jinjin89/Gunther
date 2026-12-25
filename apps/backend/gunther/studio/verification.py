"""Studio claim checking, surgical repairs and chart fallback."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from copy import copy
from dataclasses import replace
from itertools import accumulate
from typing import Any

from gunther.checks import Verdicts, finding, verdicts_of
from gunther.citations import (
    check_citations,
    citation_numbers,
    collapse_citations,
    markdown_tables,
    strip_citations,
)
from gunther.evidence import Evidence
from gunther.llm import ModelError
from gunther.llm import unfence as _unfence
from gunther.markup import markdown_lines
from gunther.output_checks import check_part, check_projected_parts, output_claim_inventory
from gunther.output_shapes import OutputUnit, cited_value_lines, lend_refs, prose_numbers
from gunther.output_types import SHAPES
from gunther.outputs import Draft, Events, Issue, Pool, Spec, _marked, layout_of, split_document
from gunther.skill_checks import CHARTS
from gunther.studio import design as D
from gunther.studio import format as fmt
from gunther.studio import prompts as P
from gunther.studio import science as S
from gunther.studio.drafting import report_exhibit_counts, source_images_kept
from gunther.studio.material import Material, model_limits, snapshot, tighter_limits
from gunther.studio.requests import WORKERS, material_request, material_send, text_limit, warm_map
from gunther.studio.state import Run, _keeps_heading, _matches_plan, _no_events

logger = logging.getLogger("gunther.studio.pipeline")

STUDIO_CHECK = (
    "Check this slide or report section. Its title states the conclusion the cited evidence "
    "supports: judge the title against the sources cited in it. Only factual statements can be "
    "'not' or 'partly': numbers, names, dates, events, and what a source says or found — "
    "use 'not' when the cited source does not state it or states otherwise. Recommendations, "
    "decisions, priorities, interpretations and transitions are the author's judgement: mark "
    "them 'inference' or 'nonfactual', never 'not', even when the sources do not say them. "
    "For a chart row, support requires the source to state each value for that row label "
    "and series, including its unit. Use the citations in each value cell, or the row "
    "label's citations if the value cell has none. A value for a different label or series "
    "does not support the row."
)

# What the claim fix works on: a cited fact its passage does not state, and a number with no
# source (the fixer cites the passage that states it, or drops the number).
FIXABLE = ("unsupported", "contradicted", "unsourced")


class _MaterialCheckerGateway:
    """Adapt only the studio's sentence checks, keeping Ask's checking logic intact."""

    def __init__(
        self, agents, material: Material | str, *, cited: Sequence[int] = (), extra_suffix="",
    ) -> None:
        self.agents, self.material = agents, material
        self.cited, self.extra_suffix = cited, extra_suffix
        self.budget = getattr(agents.gateway, "budget", None)

    def for_refs(self, refs: Sequence[int]) -> _MaterialCheckerGateway:
        return _MaterialCheckerGateway(
            self.agents, self.material, cited=tuple(refs), extra_suffix=self.extra_suffix,
        )

    def _request(self, model, system: str, prompt: str, schema, effort) -> tuple[str, str]:
        material = self.material
        if isinstance(material, Material):
            # A refusal of the parent batch may have taught us a smaller ceiling.
            limits = self.context_limits(model)
            if limits != material.limits:
                if material.form == "whole":
                    material = Material.of(material.items, limits, notes=material.notes)
                else:
                    material = replace(material, limits=limits)
        return material_request(
            material, system + "\n\n" + prompt, view="check", cited=self.cited,
            extra_suffix=self.extra_suffix, gateway=self.agents.gateway,
            model=model, schema=schema, effort=effort,
        )

    def context_limits(self, model):
        limits = model_limits(self.agents.gateway, model)
        if isinstance(self.material, Material):
            return tighter_limits(self.material.limits, limits)
        return limits

    def context_window(self, model):
        return self.context_limits(model).effective_window

    def measure(self, model, *, system, messages, **kwargs):
        text = messages if isinstance(messages, str) else messages[-1].content
        system, prompt = self._request(
            model, system, text, kwargs.get("schema"), kwargs.get("effort"),
        )
        messages = prompt if isinstance(messages, str) else [
            *messages[:-1], replace(messages[-1], content=prompt),
        ]
        kwargs["schema_at"] = "end"
        return self.agents.gateway.measure(model, system=system, messages=messages, **kwargs)

    def complete_json(self, model, schema, *, system, prompt, **kwargs):
        system, prompt = self._request(model, system, prompt, schema, kwargs.get("effort"))
        kwargs["schema_at"] = "end"
        if kwargs.get("cache_key") is None:
            kwargs["cache_key"] = self.agents._effective_cache_key()
        self.agents._count_model_call()
        with material_send(prompt):
            return self.agents.gateway.complete_json(
                model, schema, system=system, prompt=prompt, **kwargs,
            )


def _chart_rows_supported(
    tables: list[tuple[int, re.Match[str]]], coverage: Mapping[str, Any] | None
) -> bool:
    if len(tables) != 1:
        return False
    index, table = tables[0]
    rows: list[tuple[int, list[str]]] = []
    saw_separator = False
    for row_index, line in enumerate(collapse_citations(table[0]).split("\n")):
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = fmt.table_cells(stripped)
        if len(rows) == 1 and not saw_separator and fmt.is_table_separator(cells):
            saw_separator = True
            continue
        rows.append((row_index, cells))
    if len(rows) < 3 or not 2 <= len(rows[0][1]) <= 4:
        return False
    (_, head), *data = rows
    supported = {
        tuple(claim["tableRow"]) for claim in (coverage or {}).get("claims", [])
        if claim.get("tableRow") and claim["verdict"] == "supported"
    }
    for row_index, (label, *cells) in data:
        if (index, row_index) not in supported:
            return False
        if len(cells) != len(head) - 1 or not strip_citations(label, bare_only=True).strip(" *_`"):
            return False
        if not all(
            fmt.number_cell(cell)
            and (citation_numbers(cell, bare_only=True) or citation_numbers(label, bare_only=True))
            for cell in cells
        ):
            return False

    return True


def _stating(issues, by_ref: dict[int, Evidence], most: int = 6) -> set[int]:
    """Passages that state the figures of claims flagged as having no source, so the fix can
    cite them. Small whole numbers match too much to tell; a sign is a direction a passage may
    state in words ("down 9.5%")."""

    wanted = {
        n.lstrip("-")
        for issue in issues
        if issue.verdict == "unsourced"
        for n in fmt.numbers_in(issue.claim)
        if "." in n or len(re.sub(r"\D", "", n)) >= 3
    }
    found: list[int] = []
    for ref, item in by_ref.items():
        stated = {n.lstrip("-") for n in fmt.numbers_in(item.context or item.text)}
        if ref is not None and wanted & stated:
            found.append(ref)
    return set(found[:most])


def _exhibit_source_lines(body: str, evidence: list[Evidence]) -> set[int]:
    """Locate exhibit source fields that name material in the current evidence pool."""

    names = {item.title for item in evidence}
    names.update(" · ".join(filter(None, S.cover_metadata([item]))) for item in evidence)
    return {
        exhibit.attribution[0] for exhibit in fmt.report_exhibits(body)
        if exhibit.attribution is not None and exhibit.attribution[1] in names
    }


class StudioVerification:
    # 5. Verifying -------------------------------------------------------------------------

    def verify(
        self,
        model,
        run: Run,
        parts: list[str],
        pool: Pool,
        emit: Events,
        material: Material | str | None = None,
    ) -> list[Draft]:
        """Warm with the first part, then check and repair the remaining parts in parallel."""

        label = "Checking every claim against its source"
        shape = SHAPES[run.output_type.shape]
        unit = shape.unit_label
        units = unit if len(parts) == 1 else f"{unit}s"
        self._stage(emit, "verify", label, "running", f"{len(parts)} {units}")
        by_ref = pool.by_ref()
        evidence = run.material or material
        valid = set(by_ref)
        if shape.batch_checks:
            texts = [check_citations(shape.markup(text), valid)[0] for text in parts]
            cited = sorted({n for text in texts for n in citation_numbers(text) if n in by_ref})
            checked = check_projected_parts(
                self._checker(model, by_ref, evidence, cited=cited),
                model, shape.id, shape.units(texts), by_ref,
                limit=self.limits.sentences, snapshot=snapshot,
            )
            drafts = [Draft(text, state) for text, state in zip(texts, checked, strict=True)]
            self._verification_done(emit, label, drafts, f"{len(parts)} {units} checked")
            return drafts

        rest = "\n".join(parts[1:])
        exhibit_counts = report_exhibit_counts(run)

        def check(unit: OutputUnit) -> Draft:
            text = unit.text
            if run.spec.kind == "report":
                text = fmt.cite_exhibit_rows(fmt.cite_captions(fmt.table_separators(text)))
            text, _ = check_citations(shape.markup(text), valid)
            claim = replace(unit, text=text) if unit.ancestors else text
            return Draft(text, self._claims(
                model, claim, by_ref, rest if _marked(text).layout == "title" else "",
                material=evidence, kind=shape.id,
            ))

        def check_and_fix(section: tuple[int, OutputUnit]) -> Draft:
            number, unit = section
            text = unit.text
            draft = check(unit)
            if not any(issue.verdict in FIXABLE for issue in draft.issues or []):
                return draft
            title = fmt.MARK.match(text) and fmt.parse_slide(text).layout == "title"
            fixed = self._fix_claims(
                model, [draft], by_ref, rest if title else "", material=evidence, spec=run.spec,
            )
            if not fixed:
                return draft
            if run.plan or run.spec.kind == "report" or shape.pipeline == "direct":
                preamble, repaired = split_document(fixed[0], run.spec.kind)
                if preamble or len(repaired) != 1 or not _keeps_heading(run, text, repaired):
                    return draft
                if shape.unit_problem and shape.unit_problem(repaired[0]):
                    return draft
                if run.reviewed and run.spec.kind == "slides" and (
                    layout_of(text)[0] != layout_of(repaired[0])[0]
                ):
                    return draft
                if shape.node:
                    if shape.node(repaired[0]) is None:
                        return draft
                    fixed = shape.at_depth(text, repaired)
                if number <= len(exhibit_counts) and (problem := fmt.planned_exhibit_problem(
                    fmt.report_exhibits(repaired[0]), exhibit_counts[number - 1], number,
                )):
                    self.skipped.append({
                        "step": "verify", "label": f"Section {number} claim repair rejected",
                        "reason": problem,
                    })
                    return draft
            return check(replace(unit, text=fixed[0]))

        original = shape.units(parts)
        drafts = warm_map(
            check_and_fix,
            enumerate(original, 1),
            WORKERS,
            lambda done, total: self._progress(
                emit, "verify", label, f"{done} of {total} {units} checked"
            ),
        )
        if shape.node:
            # An ancestor repaired above can change the claim made by an unchanged child.
            final = shape.units([draft.text for draft in drafts])
            for at, unit in enumerate(final):
                if unit.ancestors != original[at].ancestors:
                    drafts[at] = check(unit)
        left = sum(
            1
            for d in drafts
            for i in d.issues or []
            if i.verdict in ("unsupported", "contradicted")
        )
        detail = f"{left} claim(s) still flagged" if left else "all claims supported"
        self._verification_done(emit, label, drafts, detail)
        return drafts

    def _verification_done(self, emit, label, drafts, detail):
        unchecked = [
            row for draft in drafts for row in (draft.verdicts or {}).values()
            if row["verdict"] == "unchecked"
        ]
        if unchecked:
            detail = f"{len(unchecked)} claim(s) unchecked"
            reason = next((row["reason"] for row in unchecked if row.get("reason")), "")
            self.skipped.append({
                "step": "verify", "label": "Some claims could not be checked",
                "reason": f"{detail}. {reason}".strip(),
            })
        self._stage(emit, "verify", label, "done", detail)

    def _claims(
        self,
        model,
        text: str | OutputUnit,
        by_ref: dict[int, Evidence],
        rest: str = "",
        *,
        material: Material | str | None = None,
        prior: Verdicts | None = None,
        inventory: Verdicts | None = None,
        kind: str = "report",
    ) -> Verdicts:
        """One claim check per part. A title is checked against the passages its own slide or
        section cites (it states their conclusion). The title slide states the whole deck's
        conclusion, so a figure on it is checked against the passages the other slides (``rest``)
        cite for that same figure, not only its own. Interpretation and recommendation that
        follow from cited facts are the author's judgement, not findings; what is flagged is a
        cited claim its passages do not state, and a specific fact (a number) with no source."""

        raw = text.text if isinstance(text, OutputUnit) else text
        cited = sorted((set(citation_numbers(raw)) | set(citation_numbers(rest))) & by_ref.keys())
        marked = _marked(raw)
        body = marked.body
        projected, active = output_claim_inventory(
            kind, text, by_ref, prior, rest=rest, scientific=bool(self.scientific_context),
            snapshot=snapshot,
        )
        direct = SHAPES[kind].pipeline == "direct"
        checked = check_part(
            self._checker(model, by_ref, material, cited=cited), model,
            STUDIO_CHECK + ("\n" + P.SCIENCE_TRUTH if self.scientific_context else ""),
            projected,
            by_ref, limit=self.limits.sentences, prior=prior or {},
            inventory=active if inventory is None else inventory, snapshot=snapshot,
        )
        for claim in checked.values():
            label = claim.get("label", claim["verdict"])
            plain = strip_citations(claim["text"], bare_only=True, trim_space=True).strip()
            # An image reference is provenance, so its id and crop coordinates are not facts.
            said = re.sub(r"!\[([^\]]*)\]\(gunther-asset:[^)]*\)", r"\1", plain)
            if label in {"not", "partly"}:
                claim["issue"] = Issue(plain[:300], "unsupported", claim.get("reason") or "").out()
            elif label == "unsourced" and (direct or re.search(r"\d", said)):
                issue = Issue(plain[:300], "unsourced", "A specific fact with no source.")
                claim["issue"] = issue.out()
        # Syntax findings come from the current section independently of its model verdicts.
        held = {row["issue"]["claim"][:80] for row in checked.values() if "issue" in row}
        findings = []
        evidence = list(by_ref.values())
        source_lines = _exhibit_source_lines(body, evidence) if kind == "report" else set()
        if marked.layout == "title":
            metadata = " · ".join(filter(None, S.cover_metadata(evidence)[1:]))
            if metadata and body.rstrip().endswith("\n" + metadata):
                source_lines.add(body.rstrip().count("\n"))
        lines = [line for index, (line, protected) in enumerate(
            markdown_lines(projected if direct else body),
        ) if not protected and not line.startswith(":::") and index not in source_lines]
        for line in fmt.uncited_lines(lines):
            plain = strip_citations(line, bare_only=True, trim_space=True).strip()
            if plain[:80] not in held:
                issue = Issue(plain[:300], "unsourced", "A number with no citation.")
                findings.append(finding(issue.out()))
        return checked | verdicts_of(*findings)

    def _checker(
        self, model, by_ref: dict[int, Evidence], material: Material | str | None, *, cited=(),
    ):
        if material is None:
            material = Material.of(list(by_ref.values()), limits=model_limits(self.gateway, model))
        suffix = ""
        if self.scientific_context:
            suffix = (
                "\nActual image readings (linked asset IDs identify the source figures above):\n"
                + json.dumps(self.scientific_context.get("figure_readings", []), ensure_ascii=False)
            )
        checker = copy(self.ask)
        checker.gateway = _MaterialCheckerGateway(self, material, cited=cited, extra_suffix=suffix)
        return checker

    def _cover(
        self, model, drafts: list[Draft], pool: Pool, material: Material | str | None = None, *,
        spec: Spec | None = None,
    ) -> list[Draft]:
        """The subtitle is the deck's core message: after the slides are final, it is made to
        state what their titles say (claim fixes can move a title away from it), then the
        title slide is checked against its sources again."""

        if not drafts or fmt.parse_slide(drafts[0].text).layout != "title":
            return drafts
        cover = fmt.parse_slide(drafts[0].text)
        body = [line for line in cover.body if line.strip()]
        if not cover.title or not body:
            return drafts
        titles = [fmt.parse_slide(d.text).title for d in drafts[1:]]
        titles = [t for t in titles if t]
        rest = "\n".join(d.text for d in drafts[1:])
        title_numbers = {number for title in titles for number in prose_numbers(title)}
        cited = [
            line for line, numbers, _ in cited_value_lines(rest) if numbers & title_numbers
        ][:30]
        system = P.COVER.format(
            title=cover.title,
            subtitle=body[0],
            titles="\n".join(f"{n}. {t}" for n, t in enumerate(titles, 2)),
            cited="\n".join(cited) or "(none)",
        )
        if material is None:
            material = Material.of(pool.items, limits=model_limits(self.gateway, model))
        system, prompt = material_request(
            material, P.with_preferences(system + "\n\nReply now.", spec), view="list",
            gateway=getattr(self, "gateway", None), model=model, effort="low",
            max_tokens=text_limit(2_000),
        )
        try:
            line = _unfence(self._text(model, system, prompt, "low", 2000)).strip()
        except ModelError as error:
            if self._can_reread(model, None, error):
                raise
            logger.info("Aligning the subtitle failed: %s", error)
            self.skipped.append(
                {"step": "verify", "label": "Subtitle alignment unavailable", "reason": str(error)}
            )
            return drafts
        line = line.splitlines()[0].strip() if line else ""
        line = re.sub(r"^(Subtitle|副标题)\s*[:：]\s*", "", line)
        if not line or line == body[0] or line.startswith("#"):
            return drafts
        text = drafts[0].text.replace(body[0], line, 1)
        by_ref = pool.by_ref()
        text, _ = check_citations(text, set(by_ref))
        draft = Draft(text, self._claims(model, text, by_ref, rest, material=material))
        if any(i.verdict in ("unsupported", "contradicted") for i in draft.issues or []):
            logger.info("The aligned subtitle is not supported; keeping the old one")
            return drafts
        return [draft, *drafts[1:]]

    def _refit(
        self,
        model,
        effort,
        run: Run,
        drafts: list[Draft],
        pool: Pool,
        material: Material | str | None = None,
    ) -> list[Draft]:
        """Claim fixes can lengthen a slide past its budget: the format is checked again, and a
        slide that changed is checked against its sources once more."""

        joined = "\n\n---\n\n".join(d.text for d in drafts)
        if not fmt.check_deck(
            joined, read=run.use == "read", notes_required=False, scientific=bool(run.study)
        ):
            return drafts
        prior_errors = run.format_repair_errors
        fitted = fmt.split_slides(self.fix_format(model, effort, run, joined, _no_events))
        if len(fitted) != len(drafts):
            run.format_repair_errors = prior_errors
            return drafts
        changed = [i for i, (d, t) in enumerate(zip(drafts, fitted, strict=True)) if d.text != t]
        by_ref = pool.by_ref()

        rest = "\n".join(fitted[1:])

        def check(text: str) -> Draft:
            return Draft(text, self._claims(
                model, text, by_ref, rest if _marked(text).layout == "title" else "",
                material=run.material or material,
            ))

        again = warm_map(check, [fitted[i] for i in changed], WORKERS)
        for index, draft in zip(changed, again, strict=True):
            drafts[index] = draft
        return drafts

    def _chart_fallback(self, draft: Draft, index: int) -> Draft:
        """Keep the reader's data and citations when the Checker cannot license a chart."""
        layout = fmt.parse_slide(draft.text).layout
        is_chart = layout in ("chart", *CHARTS)
        source = D.visible_content(draft.text) if is_chart else draft.text
        tables = list(enumerate(markdown_tables(source)))

        if is_chart:
            if _chart_rows_supported(tables, draft.coverage):
                return draft
            fallback = "compare" if layout in CHARTS else "table"
            text = fmt.with_marker(fmt.without_design(draft.text), fallback)
        else:
            parsed = markdown_lines(draft.text, keepends=True)
            lines = [line for line, _ in parsed]
            offsets = list(accumulate(map(len, lines), initial=0))
            for exhibit in fmt.report_exhibits(parsed):
                attrs = exhibit.attrs
                if not fmt.EXHIBIT_CHART.search(attrs):
                    continue
                inside = [
                    (i, table) for i, table in tables
                    if offsets[exhibit.start + 1] <= table.start() < offsets[exhibit.end]
                ]
                if not _chart_rows_supported(inside, draft.coverage):
                    lines[exhibit.start] = lines[exhibit.start].replace(
                        attrs, fmt.EXHIBIT_CHART.sub("", attrs).rstrip(), 1,
                    )
            text = "".join(lines)
        if text == draft.text:
            return draft
        self.skipped.append({
            "step": "verify",
            "label": f"Part {index + 1} drawn as a table",
            "reason": "The Checker did not support every chart row against its citations.",
        })
        return replace(draft, text=text)

    def _fix_claims(
        self,
        model,
        drafts: list[Draft],
        by_ref,
        rest: str = "",
        *,
        material: Material | str | None = None,
        spec: Spec | None = None,
    ) -> list[str] | None:
        parts = []
        refs: set[int] = set()
        for number, draft in enumerate(drafts, 1):
            flagged = [i for i in draft.issues or [] if i.verdict in FIXABLE]
            parts.append(
                f"Part {number}:\n{draft.text}\n\nUnsupported in part {number}:\n"
                + "\n".join(f'- "{i.claim}" ({i.note})' for i in flagged)
            )
            cited = lend_refs(draft.text, rest) if rest else draft.text
            refs.update(citation_numbers(cited, bare_only=True))
            refs |= _stating(flagged, by_ref)
        passages = "\n\n".join(self._passage(by_ref[r], 3000) for r in sorted(refs) if r in by_ref)
        system = P.FIX_CLAIMS.format(parts="\n\n=====\n\n".join(parts), passages=passages)
        if self.scientific_context:
            system = (
                "Repair only the unsupported scientific statements listed below. Correct them "
                "from clean evidence or omit them. Do not preserve unwarranted confidence, "
                "causal claims or interpretations; retain images, essential explanations "
                "and format.\n"
                + P.SCIENCE_TRUTH
                + "\n"
                + "\n\n=====\n\n".join(parts)
                + "\nPassages:\n"
                + passages
            )
        if material is None:
            material = Material.of(list(by_ref.values()), limits=model_limits(self.gateway, model))
        system, prompt = material_request(
            material, P.with_preferences(system + "\n\nRewrite them now.", spec),
            view="list", gateway=self.gateway, model=model, effort="low",
            max_tokens=text_limit(16_000),
        )
        try:
            # Repairing listed sentences from given passages is constrained work: on DeepSeek
            # "medium" rounds up to high thinking, which this does not need.
            text = _unfence(self._text(model, system, prompt, "low", 16_000))
        except ModelError as error:
            if self._can_reread(model, None, error):
                raise
            logger.info("Fixing unsupported claims failed: %s", error)
            self.skipped.append(
                {"step": "verify", "label": "Claim repair unavailable", "reason": str(error)}
            )
            return None
        pieces = [p.strip() for p in re.split(r"\n-{3,}\n", "\n" + text + "\n") if p.strip()]
        if len(pieces) != len(drafts):
            logger.info("Claim fix returned %d parts for %d", len(pieces), len(drafts))
            if len(drafts) == 1:
                self.skipped.append({
                    "step": "verify", "label": "Claim repair unavailable",
                    "reason": "The repair did not return a single revised part.",
                })
                return None

            # Asked again one part at a time; a part whose fix fails keeps its text.
            def single(draft: Draft) -> str:
                one = self._fix_claims(model, [draft], by_ref, rest, material=material, spec=spec)
                return one[0] if one else draft.text

            return warm_map(single, drafts, WORKERS)
        out = []
        for draft, piece in zip(drafts, pieces, strict=True):
            piece = re.sub(r"\A\s*Part \d+:\s*\n", "", piece)
            # A slide keeps its marker even when the fixer dropped it.
            marker = fmt.MARK.match(draft.text)
            if marker and not fmt.MARK.match(piece):
                piece = marker.group(0).strip() + "\n" + piece
            out.append(piece if source_images_kept(draft.text, piece) else draft.text)
        return out

    def _fit_checked(
        self, model, effort, run: Run, drafts: list[Draft], pool: Pool, material: Material | str,
    ) -> list[Draft]:
        """Refit verified slides and record any remaining scientific problems."""

        if not run.study:
            # The subtitle restates what the action titles claim; a scientific deck's
            # titles may name topics, so its subtitle stays as written and reviewed.
            aligned = self._cover(
                model, drafts, pool, run.material or material, spec=run.spec,
            )
            if _matches_plan(run, [d.text for d in aligned]):
                drafts = aligned
        drafts = self._refit(model, effort, run, drafts, pool, material)
        if not run.study:
            return drafts
        healed = []
        for draft in drafts:
            fixed, repaired = S.heal_images(draft.text, run.figure_readings or [], pool.items)
            for note in repaired:
                self._science_limit(run, note)
            healed.append(replace(draft, text=fixed) if repaired else draft)
        deck = "\n\n---\n\n".join(d.text for d in healed)
        # Claim repairs may reword a slide that named a panel: that is delivered as an open
        # problem, never a lost build.
        known = set(run.limitations or [])
        for problem in self._science_code(run, deck, pool):
            if problem not in known:
                self._science_limit(run, problem)
                if run.review_status == "ready":
                    run.review_status = "open_problems"
        return healed
