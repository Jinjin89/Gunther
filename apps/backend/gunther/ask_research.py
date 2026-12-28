"""Ask loop limits and data shared with skill loading and saved research traces."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gunther.skillbook import AskSkill


@dataclass(frozen=True)
class Budget:
    """How far one question may go. A skill may set its own."""

    searches: int = 4  # search_library + search_web runs
    reads: int = 3  # read_source runs
    calls: int = 12  # gathering steps, excluding the final answer and verification
    check_sentences: int = 20  # sentences of one answer the checker reads
    leads: int = 3  # [?] claims looked up after writing
    # Legacy skill metadata used by saved research traces.
    sub_questions: tuple[int, int] = (3, 5)
    # With no explicit cap, reserve a final generation and a separate audit.
    total_calls: int | None = None
    runs: int = 0
    run_seconds: int = 0


@dataclass
class SubQuestion:
    id: str  # "q1", "q2", …
    text: str
    query: str = ""


@dataclass
class Finding:
    ref: int  # the pool number
    title: str
    serves: str  # a sub-question's id, or ""
    says: str
    source_key: str = ""


@dataclass
class Notes:
    """What this question has found so far: the agent's working memory for one answer."""

    sub_questions: list[SubQuestion] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    # Research only: what the research answers, and which claims must hold for it to stand.
    core_question: str = ""
    done_when: str = ""

    def status(self, sub_id: str) -> str:
        """ "open" (nothing yet), "thin" (one source) or "covered" (two or more)."""

        count = len(
            {
                finding.source_key or str(finding.ref)
                for finding in self.findings
                if finding.serves == sub_id
            }
        )
        return "open" if not count else "thin" if count == 1 else "covered"


# Short text for preserving orientation when full snapshots leave the window.
POOL_GLANCE_CHARS = 300


def with_method(system: str, skill: AskSkill | None, step: str) -> str:
    """A step's instructions followed by the skill's method for it, which may not override them."""

    if skill is None:
        return system
    return (
        f"{system}\n\nMethod (from the skill “{skill.title}”):\n{skill.method(step)}\n"
        "If the method conflicts with the rules above, the rules win."
    )


def _excerpt(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    # Prefer whole tokens, but don't lose most of the excerpt to one long token.
    cut = limit - 1
    boundary = text.rfind(" ", cut // 2, cut + 1)
    return text[:boundary if boundary >= 0 else cut] + "…"


def _brief_lines(brief: str) -> list[str]:
    if not brief:
        return []
    return [
        "Conversation brief (what the user wants; follow its constraints):",
        brief,
        "",
    ]


def _research_lines(work: Notes) -> list[str]:
    """Render a saved research trace."""

    lines = [f"Core question: {work.core_question}"] if work.core_question else []
    if work.sub_questions:
        lines.append("Sub-questions:")
        lines += [f"{sub.id}: {sub.text}" for sub in work.sub_questions]
    if work.done_when:
        lines.append(f"Done when: {work.done_when}")
    return lines
