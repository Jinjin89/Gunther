"""Review, restyle, edit and check saved outputs."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable

from sqlalchemy.orm import Session

from gunther import key_result_origins, usage
from gunther.agent import AskAgent
from gunther.artifact_plans import project_saved_outline
from gunther.artifact_read import artifact_detail, latest_check_records
from gunther.artifact_versions import (
    MAX_OUTPUT_BYTES,
    commit_version,
    earlier_output,
    output_library,
    output_version,
)
from gunther.artifact_workspace import evidence_from_citation, load_brief
from gunther.checks import complete, merge_verdicts
from gunther.database import session_scope
from gunther.llm import ModelError, ModelInfo
from gunther.model_profiles import Effort
from gunther.models import ArtifactCheck, ArtifactConversation
from gunther.output_checks import check_projected_parts, check_saved_part
from gunther.output_types import SHAPES, output_type_for
from gunther.outputs import (
    OutputLimits,
    Spec,
    _marked,
    document_units,
    join_document,
    section_hash,
    split_document,
    title_of,
)
from gunther.schemas import (
    ArtifactOut,
    ArtifactUnitSnapshotOut,
    ConversationCitationOut,
    EditOutputInput,
    OutputModelOut,
    OutputRequestInput,
    PlanPreferencesOut,
    RestyleSlidesInput,
)
from gunther.service_records import _id
from gunther.studio import design as slide_design
from gunther.studio import format as slide_format

OUTPUTS_NEED_A_MODEL = "Outputs need a model. Set one up under Settings → Models."


def _canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def slide_cover_settings(cover: str) -> tuple[str | None, int]:
    """Read the theme and design version from either saved deck format."""

    marker = _marked(cover)
    theme = slide_format.parse_slide(cover).attrs.get("theme")
    return theme if theme in slide_format.THEMES else marker.theme, marker.design_version


def _slide_spec(
    session: Session, artifact: ArtifactOut, slides: list[str],
) -> tuple[Spec, PlanPreferencesOut | None]:
    provenance = artifact.provenance
    preferences = getattr(provenance, "preferences", None)
    if preferences is None and (plan := getattr(provenance, "creation_plan", None)) is not None:
        preferences = plan.preferences
    owner = artifact.conversation_id
    row = session.get(ArtifactConversation, owner) if owner else None
    if row is not None and row.trashed_at is None and (
        row.workspace_id, row.knowledge_base_id
    ) == (artifact.workspace_id, artifact.knowledge_base_id):
        brief = load_brief(row.brief_json)
        preferences = PlanPreferencesOut(emphasize=brief.emphasize, avoid=brief.avoid)
    theme, design_version = slide_cover_settings(slides[0] if slides else "")
    return Spec(
        kind=artifact.kind,
        audience=artifact.audience,
        output_type=output_type_for(artifact.kind, artifact.style).id,
        brief=artifact.brief,
        title=artifact.title,
        theme=theme,
        design_version=design_version,
        deck_style=slide_design.deck_style(slides),
        length=getattr(provenance, "length", None),
        language=getattr(provenance, "language", None),
        emphasize=tuple(line.text for line in preferences.emphasize) if preferences else (),
        avoid=tuple(line.text for line in preferences.avoid) if preferences else (),
    ), preferences


class OutputCommands:
    # Outputs built by agents (see outputs) --------------------------------------------------

    def _output_model(
        self, model_ref: str | None = None, effort: Effort | None = None
    ) -> tuple[ModelInfo, Effort]:
        """The model that writes outputs: the Outputs job's, else Ask's."""

        chosen = None
        if self.models is not None:
            if model_ref:
                model = self.models.get(model_ref)
                if model is None:
                    raise ValueError(
                        "The selected model is not available. Choose a configured model."
                    )
                return model, effort or "high"
            chosen = self.models.for_role("outputs") or self.models.for_role("ask")
        if chosen is None:
            raise ValueError(OUTPUTS_NEED_A_MODEL)
        return chosen[0], effort or chosen[1]

    @staticmethod
    def _output_request_fields(payload: OutputRequestInput) -> dict:
        fields = payload.model_dump(mode="json", exclude={"client_request_id"})
        # Requests made before the conversation UI retain their original fingerprint.
        for name in ("model", "effort", "conversation_id", "conversation_title", "theme"):
            if fields.get(name) is None:
                fields.pop(name, None)
        for name in ("length", "language"):
            if name not in payload.model_fields_set:
                fields.pop(name, None)
        return fields

    @staticmethod
    def _output_fingerprint(
        workspace_id: str, base_id: str, operation: str, request: dict[str, object]
    ) -> str:
        return hashlib.sha256(
            _canonical(
                {
                    "workspaceId": workspace_id,
                    "knowledgeBaseId": base_id,
                    "operation": operation,
                    "request": request,
                }
            )
        ).hexdigest()

    def review_slides(
        self, base_id, workspace_id, artifact_id, payload, events=None,
    ) -> ArtifactOut:
        """Review the current renders without running the writer. Seal a new version."""
        from gunther.outputs import BuiltOutput
        from gunther.slide_review import review_deck

        fingerprint = self._output_fingerprint(workspace_id, base_id, "visual-review",
            {"artifactId": artifact_id, **self._output_request_fields(payload)})
        earlier = earlier_output(
            self.sessions, workspace_id, payload.client_request_id, fingerprint,
        )
        if earlier is not None:
            return earlier
        with session_scope(self.sessions) as session:
            output_library(session, workspace_id, base_id)
            parent = output_version(session, workspace_id, base_id, artifact_id, latest=True)
            self._require_agent_output(parent)
            if parent.kind != "slides":
                raise ValueError("Rendered-slide review is only available for decks.")
            records = latest_check_records(session, parent)
            shown = artifact_detail(session, parent, check_records=records)
            _, slides = split_document(shown.content, "slides")
            spec, preferences = _slide_spec(session, shown, slides)
            model, effort = self._output_model(payload.model, payload.effort)
            made_by = self._made_by(parent) or {}
            saved_skill = getattr(shown.provenance, "skill", None)
            previous_skill = (
                saved_skill.model_dump(mode="json", by_alias=True) if saved_skill else {}
            )
            use = getattr(shown.provenance, "use", None) or "talk"
            built = BuiltOutput(parent.title, parent.content, json.loads(parent.outline_json),
                [ConversationCitationOut.model_validate(c)
                 for c in json.loads(parent.citations_json)],
                list(records.values()), model, effort,
                skill={"name": "slides", "version": 11, **previous_skill})
            fields = {
                "kind": parent.kind, "style": parent.style, "audience": parent.audience,
                "brief": parent.brief, "scope": json.loads(parent.scope_json),
                "inputs": json.loads(parent.inputs_json),
                "snapshots": [ArtifactUnitSnapshotOut.model_validate(s)
                              for s in json.loads(parent.revision_snapshot_json)],
            }
        with usage.job("outputs", "slides", ref=artifact_id):
            built = review_deck(built, self.slide_renderer, self.models, model, "medium",
                                brief=spec.brief, use=use, emit=events or (lambda _: None),
                                spec=spec)
        _, reviewed = split_document(built.content, "slides")
        theme, _ = slide_cover_settings(reviewed[0] if reviewed else "")
        if theme != spec.theme:
            raise ModelError("The rendered-slide review changed the saved cover theme.")
        if events:
            events({"type": "saving"})
        return commit_version(self.sessions, workspace_id=workspace_id, base_id=base_id,
            client_request_id=payload.client_request_id, fingerprint=fingerprint,
            parent_id=artifact_id, title=built.title, origin="revise", content=built.content,
            outline=built.outline, citations=[c.model_dump(mode="json") for c in built.citations],
            model=OutputModelOut(ref=model.ref, label=model.display, effort="medium"),
            checks=built.checks, made_by={
                **made_by, "skill": built.skill, "use": use, "effective_preferences": preferences,
            }, **fields)

    def restyle_output(
        self,
        base_id: str,
        workspace_id: str,
        artifact_id: str,
        payload: RestyleSlidesInput,
        events: Callable[[dict], None] | None = None,
    ) -> ArtifactOut:
        """Draw every slide of the latest version of a deck again in another style: the next
        version. The words, numbers, citations and notes are kept exactly (the checks carry
        over to the redrawn slides); a slide whose design fails the fact guard twice is left
        plain. The citation numbers are the version's own: the designer and the guard see the
        stored slides as they are."""

        from gunther.studio.pipeline import StudioAgents
        from gunther.studio.requests import WORKERS

        fingerprint = self._output_fingerprint(
            workspace_id,
            base_id,
            "restyle",
            {
                "artifactId": artifact_id,
                "style": payload.style,
                **self._output_request_fields(payload),
            },
        )
        earlier = earlier_output(
            self.sessions, workspace_id, payload.client_request_id, fingerprint,
        )
        if earlier is not None:
            return earlier
        with session_scope(self.sessions) as session:
            output_library(session, workspace_id, base_id)
            parent = output_version(session, workspace_id, base_id, artifact_id, latest=True)
            self._require_agent_output(parent)
            if parent.kind != "slides":
                raise ValueError("Only a deck has a style.")
            records = latest_check_records(session, parent)
            shown = artifact_detail(session, parent, check_records=records)
            owner = shown.conversation_id
            if owner and payload.conversation_id not in (None, owner):
                raise LookupError("This artifact was not found in this conversation.")
            preamble, slides = split_document(shown.content, "slides")
            if not slides:
                raise ValueError("The deck has no slides.")
            spec, preferences = _slide_spec(session, shown, slides)
            made_by = self._made_by(parent) or {}
            fields = {
                "kind": parent.kind,
                "style": parent.style,
                "audience": parent.audience,
                "brief": parent.brief,
                "scope": json.loads(parent.scope_json),
                "outline": json.loads(parent.outline_json),
                "inputs": json.loads(parent.inputs_json),
                "snapshots": [
                    ArtifactUnitSnapshotOut.model_validate(item)
                    for item in json.loads(parent.revision_snapshot_json)
                ],
                "title": parent.title,
            }
            citations = json.loads(parent.citations_json)
        model, effort = self._output_model(payload.model, payload.effort)
        agents = StudioAgents(self.models, OutputLimits(), design=True)
        label = "Designing the slides"
        agents._stage(events or (lambda _event: None), "design", label, "running")
        with usage.job("outputs", "slides", ref=artifact_id):
            designed, count, notes = slide_design.restyle(
                agents, model, slides, payload.style, workers=WORKERS, spec=spec,
            )
        plain = len(slides) - count
        agents._stage(
            events or (lambda _event: None),
            "design",
            label,
            "done",
            f"{count} slides designed" + (f", {plain} drawn plainly" if plain else ""),
        )
        # The checks belong to the words, which did not change: they follow each slide to its
        # new text (a check is found by the hash of the section it checked).
        checks = []
        for old, new in zip(slides, designed, strict=True):
            record = records.get(section_hash(old))
            if record is None:
                continue
            checks.append({**record, "hash": section_hash(new)})
        skill = dict(made_by.get("skill") or {})
        skill["skipped"] = [
            *[item for item in skill.get("skipped", []) if item.get("step") != "design"],
            *notes,
        ]
        skill.pop("renderCheck", None)
        made_by = {
            **made_by,
            "skill": skill,
            "effective_preferences": preferences,
            "conversation_id": payload.conversation_id,
            "conversation_title": payload.conversation_title,
            "request": f"Restyle: {payload.style}",
        }
        if events:
            events({"type": "saving"})
        return commit_version(
            self.sessions,
            workspace_id=workspace_id,
            base_id=base_id,
            client_request_id=payload.client_request_id,
            fingerprint=fingerprint,
            parent_id=artifact_id,
            origin="revise",
            content=join_document(preamble, designed, "slides"),
            citations=citations,
            model=OutputModelOut(ref=model.ref, label=model.display, effort=effort),
            checks=checks,
            made_by=made_by,
            **fields,
        )

    def edit_output(
        self,
        base_id: str,
        workspace_id: str,
        artifact_id: str,
        payload: EditOutputInput,
    ) -> ArtifactOut:
        """Save text the person typed as the next version, exactly as typed.

        Nothing is renumbered or rewritten, and no model runs. The Checker's findings
        stay with the sections whose text did not change; the others are not re-checked.
        """

        fingerprint = self._output_fingerprint(
            workspace_id,
            base_id,
            "edit",
            {
                "artifactId": artifact_id,
                "contentHash": hashlib.sha256(payload.content.encode("utf-8")).hexdigest(),
            },
        )
        earlier = earlier_output(
            self.sessions, workspace_id, payload.client_request_id, fingerprint,
        )
        if earlier is not None:
            return earlier
        if len(payload.content.encode("utf-8")) > MAX_OUTPUT_BYTES:
            raise ValueError(f"The output is larger than the {MAX_OUTPUT_BYTES:,}-byte limit")
        with session_scope(self.sessions) as session:
            output_library(session, workspace_id, base_id)
            parent = output_version(session, workspace_id, base_id, artifact_id, latest=True)
            self._require_agent_output(parent)
            records = latest_check_records(session, parent)
            shown = artifact_detail(session, parent, check_records=records)
            if SHAPES[parent.kind].pipeline == "direct":
                item = output_type_for(parent.kind, parent.style)
                problems = item.direct_problems(payload.content)
                if problems:
                    raise ValueError("\n".join(problems))
            hashes = dict.fromkeys(
                section_hash(unit) for unit in document_units(payload.content, parent.kind)
            )
            checks = [records[digest] for digest in hashes if digest in records]
            outline = json.loads(parent.outline_json)
            if SHAPES[parent.kind].outline:
                outline = [
                    row.model_dump(mode="json")
                    for row in project_saved_outline(
                        parent.kind, parent.id, payload.content, shown.outline,
                        previous=shown.content,
                    )
                ]
            fields = {
                "kind": parent.kind,
                "style": parent.style,
                "audience": parent.audience,
                "brief": parent.brief,
                "scope": json.loads(parent.scope_json),
                "inputs": json.loads(parent.inputs_json),
                "outline": outline,
                "citations": json.loads(parent.citations_json),
                "snapshots": [
                    ArtifactUnitSnapshotOut.model_validate(item)
                    for item in json.loads(parent.revision_snapshot_json)
                ],
                "title": title_of(payload.content) or parent.title,
                "made_by": self._made_by(parent),
            }
        return commit_version(
            self.sessions,
            workspace_id=workspace_id,
            base_id=base_id,
            client_request_id=payload.client_request_id,
            fingerprint=fingerprint,
            parent_id=artifact_id,
            origin="edit",
            content=payload.content,
            model=None,
            checks=checks,
            **fields,
        )

    def check_output(self, base_id: str, workspace_id: str, artifact_id: str) -> ArtifactOut:
        """Have the Checker look at the sections it has not looked at as they read now.

        The version is not changed: the findings are stored beside it.
        """

        with session_scope(self.sessions) as session:
            output_library(session, workspace_id, base_id)
            artifact = output_version(
                session, workspace_id, base_id, artifact_id, latest=False
            )
            self._require_agent_output(artifact)
            records = latest_check_records(session, artifact)
            artifact_detail(session, artifact, check_records=records)
            known = {key: row["verdicts"] for key, row in records.items()}
            artifact_kind = artifact.kind
            sections = document_units(artifact.content, artifact.kind)
            if all(
                (key := section_hash(text)) in known and complete(known[key]) for text in sections
            ):
                key_result_origins.enqueue_output(session, artifact, records, checked_edit=True)
                return artifact_detail(session, artifact, check_records=records)
            by_ref = {
                citation.ref: evidence_from_citation(citation)
                for citation in (
                    ConversationCitationOut.model_validate(item)
                    for item in json.loads(artifact.citations_json)
                )
                if citation.ref is not None
            }
        model, _ = self._output_model()
        with usage.job("outputs", artifact_kind, ref=artifact_id):
            checker = AskAgent(self.models)
            limit = OutputLimits().sentences
            batched = {}
            if SHAPES[artifact_kind].batch_checks:
                pending = [unit for unit in sections if (digest := section_hash(unit)) not in known
                           or not complete(known[digest])]
                checked = check_projected_parts(
                    checker, model, artifact_kind, pending, by_ref, limit=limit,
                )
                batched = dict(zip(map(section_hash, pending), checked, strict=True))
            checks = []
            for text in sections:
                digest = section_hash(text)
                state = known.get(digest)
                if digest in batched:
                    state = batched[digest]
                elif state is None or not complete(state):
                    state = check_saved_part(
                        checker, model, text, by_ref, state, limit=limit, kind=artifact_kind,
                    )
                checks.append({"hash": digest, "verdicts": state})
        with session_scope(self.sessions) as session:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            output_library(session, workspace_id, base_id)
            artifact = output_version(
                session, workspace_id, base_id, artifact_id, latest=False
            )
            latest = latest_check_records(session, artifact)
            for check in checks:
                saved = latest.get(check["hash"], {}).get("verdicts", {})
                found = check["verdicts"]
                check["verdicts"] = merge_verdicts(found, saved)
            session.add(
                ArtifactCheck(
                    id=_id("chk"),
                    artifact_id=artifact.id,
                    content_hash=artifact.content_hash,
                    checks_json=json.dumps({"sections": checks}, ensure_ascii=False),
                )
            )
            session.flush()
            records = {check["hash"]: check for check in checks}
            key_result_origins.enqueue_output(session, artifact, records, checked_edit=True)
            return artifact_detail(session, artifact, check_records=records)
