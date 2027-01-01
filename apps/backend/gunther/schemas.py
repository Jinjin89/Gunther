import json
from datetime import datetime
from typing import Annotated, Any, ClassVar, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Discriminator,
    Field,
    RootModel,
    SerializeAsAny,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictInt,
    Tag,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from gunther.brief import BriefChange, SettledItem
from gunther.feed_language import FeedLanguage as FeedLanguage
from gunther.mobile_gateway_runtime import GatewayPhase
from gunther.model_profiles import Effort
from gunther.output_shapes import OutputExport
from gunther.output_types import (
    LEGACY_OUTPUT_STYLES,
    MAX_OUTPUT_PARTS,
    OUTPUT_TYPES,
    DeckUse,
    OutputLength,
    OutputOption,
    ShapeId,
    output_type_for,
)

SourceKind = Literal["note", "paper", "link", "file", "image", "table", "recording", "course"]
AssertionStatus = Literal["provisional", "verified", "disputed"]
MessageRole = Literal["user", "assistant"]
ProposalStatus = Literal["pending", "accepted", "held", "rejected"]
KnowledgeBaseColor = Literal["green", "blue", "clay"]
NotebookNoteStatus = Literal["inbox", "filed", "archived"]
RecordingStatus = Literal["capturing", "completed", "failed"]
RecordingContext = Literal["lecture", "meeting", "memo"]
InboxItemType = Literal["source", "quick_note"]
InboxItemState = Literal["unfiled", "needs_review"]
DeviceScope = Literal["api:access", "transcription:stream"]
# The first three are what the old builder made (versions from before agents keep them);
# new versions use their shape ID.
ArtifactFormat = Literal["field_guide", "teaching_path", "decision_brief"] | ShapeId
ArtifactAudience = Literal["scientist", "student", "collaborator"]
OutputKind = ShapeId
# How a version came about; "legacy" is a version from before agents wrote them.
OutputOrigin = Literal["legacy", "build", "rebuild", "edit", "revise"]


def _known_output_style(value: str) -> str:
    if value not in OUTPUT_TYPES and value not in LEGACY_OUTPUT_STYLES:
        raise ValueError("Choose a known output type or legacy style")
    return value


OutputStyle = Annotated[
    str,
    AfterValidator(_known_output_style),
    Field(json_schema_extra={"enum": [*OUTPUT_TYPES, *LEGACY_OUTPUT_STYLES]}),
]


def to_camel(value: str) -> str:
    first, *rest = value.split("_")
    return first + "".join(word.capitalize() for word in rest)


class ApiModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, from_attributes=True)


class CreateSourceInput(ApiModel):
    title: str = Field(min_length=1, max_length=160)
    kind: SourceKind
    content: str = Field(min_length=3, max_length=1_000_000)
    knowledge_base_id: str | None = Field(default=None, max_length=160)


class CreateNotebookNoteInput(ApiModel):
    title: str = Field(default="Untitled note", min_length=1, max_length=160)
    content: str = Field(default="", max_length=50_000)
    pinned: bool = False
    client_capture_id: str | None = Field(
        default=None,
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9_-]+$",
    )


class UpdateNotebookNoteInput(ApiModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    content: str | None = Field(default=None, max_length=50_000)
    pinned: bool | None = None
    status: NotebookNoteStatus | None = None


class RenameSourceInput(ApiModel):
    title: str = Field(min_length=1, max_length=160)
    expected_title: str | None = Field(default=None, min_length=1, max_length=160)

    @field_validator("title")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("A name cannot be blank")
        return value.strip()


class UpdateSourceContentInput(ApiModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    content: str = Field(min_length=3, max_length=1_000_000)
    expected_content_hash: str = Field(min_length=1, max_length=128)
    expected_title: str = Field(alias="expectedTitle", min_length=0, max_length=160)

    @field_validator("title", "content", mode="before")
    @classmethod
    def trim_capture(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class FileNotebookNoteInput(ApiModel):
    knowledge_base_id: str = Field(min_length=1, max_length=160)


class NotebookNoteOut(ApiModel):
    id: str
    title: str
    content: str
    status: NotebookNoteStatus
    pinned: bool
    knowledge_base_id: str | None
    promoted_source_id: str | None
    created_at: str
    updated_at: str
    # When the note was moved to Trash; unset while it is in use.
    trashed_at: str | None = None


class UpdateAssertionStatusInput(ApiModel):
    status: AssertionStatus
    reason: str | None = Field(default=None, max_length=500)


class AssetOut(ApiModel):
    id: str
    content_hash: str
    original_name: str
    media_type: str
    size_bytes: int
    download_url: str
    created_at: str


class SourceSummaryOut(ApiModel):
    id: str
    origin: dict[str, object] | None = None
    is_derived: bool = False
    upstream_stale: bool = False
    title: str
    kind: SourceKind
    created_at: str
    assertion_count: int
    entity_count: int
    asset: AssetOut | None = None
    processing: dict[str, object] = Field(default_factory=dict)
    recording_id: str | None = None
    recording_reference_at_end: bool = False
    recording_duration_seconds: int | None = None
    recording_duration_pending: bool = False


class EntityRefOut(ApiModel):
    id: str
    label: str
    type: str


class EvidenceOut(ApiModel):
    id: str
    stance: Literal["supports", "refutes", "mentions"]
    quote: str
    locator: str


class AssertionOut(ApiModel):
    id: str
    predicate: str
    confidence: float
    status: AssertionStatus
    qualifiers: dict[str, str]
    subject: EntityRefOut
    object: EntityRefOut
    source: dict[str, str]
    evidence: list[EvidenceOut]
    created_at: str


class WebCaptureInput(ApiModel):
    original_url: str | None = Field(default=None, min_length=1, max_length=4_096)
    url: str | None = Field(default=None, min_length=1, max_length=4_096)
    title: str | None = Field(default=None, min_length=1, max_length=160)
    notes: str = Field(default="", max_length=5_000)
    knowledge_base_id: str | None = Field(default=None, max_length=160)
    client_capture_id: str | None = Field(
        default=None,
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9_-]+$",
    )

    @model_validator(mode="after")
    def require_one_url(self) -> "WebCaptureInput":
        original = self.original_url.strip() if self.original_url else None
        alias = self.url.strip() if self.url else None
        if not original and not alias:
            raise ValueError("Provide originalUrl or url")
        if original and alias and original != alias:
            raise ValueError("originalUrl and url must match when both are provided")
        self.original_url = original
        self.url = alias
        return self

    @property
    def requested_url(self) -> str:
        return self.original_url or self.url or ""


class WebSnapshotOut(ApiModel):
    original_url: str
    final_url: str
    captured_at: str
    status: int
    content_type: str
    content_hash: str
    asset_id: str


class InboxKnowledgeBaseRefOut(ApiModel):
    id: str
    title: str


class SourceAnalysisOut(ApiModel):
    job_id: str
    state: Literal["queued", "running", "completed", "failed", "needs_model", "cancelled"]
    error: str | None


class SourceDetailOut(SourceSummaryOut):
    content: str
    content_hash: str
    can_edit_content: bool = False
    assertions: list[AssertionOut] = Field(default_factory=list)
    analysis: SourceAnalysisOut | None = None
    web_snapshot: WebSnapshotOut | None = None
    # Libraries this source is filed in; empty while it waits in Inbox.
    knowledge_bases: list[InboxKnowledgeBaseRefOut] = Field(default_factory=list)
    # When the source was moved to Trash; unset while it is in use.
    trashed_at: str | None = None


TrashItemKind = Literal["source", "note", "library", "output"]


class TrashItemOut(ApiModel):
    """One thing moved to Trash, with everything that went in alongside it."""

    kind: TrashItemKind
    id: str
    title: str
    trashed_at: str
    # Deleted for good at this moment unless restored first.
    expires_at: str
    source_kind: SourceKind | None = None
    color: KnowledgeBaseColor | None = None
    # Sources that went to Trash with a library.
    item_count: int = 0
    # Libraries a source or note was filed in when it was trashed.
    library_titles: list[str] = Field(default_factory=list)
    output_type: str | None = None
    version_count: int = 0
    open: "OutputActivityOpenOut | None" = Field(
        default=None, exclude_if=lambda value: value is None,
    )


class InboxItemOut(ApiModel):
    """A normalized item that still needs filing or a human decision."""

    id: str
    item_type: InboxItemType
    state: InboxItemState
    title: str
    preview: str
    source_kind: SourceKind | None = None
    knowledge_bases: list[InboxKnowledgeBaseRefOut] = Field(default_factory=list)
    source_id: str | None = None
    note_id: str | None = None
    assertion_count: int = 0
    created_at: str
    updated_at: str


class FileSourceInput(ApiModel):
    knowledge_base_id: str = Field(min_length=1, max_length=160)


class FileSourceOut(ApiModel):
    source: SourceSummaryOut
    knowledge_base: InboxKnowledgeBaseRefOut
    membership_created: bool


class OverviewCountsOut(ApiModel):
    sources: int
    entities: int
    assertions: int
    provisional: int


class OverviewOut(ApiModel):
    counts: OverviewCountsOut
    recent_sources: list[SourceSummaryOut]
    recent_assertions: list[AssertionOut]


class GraphNodeOut(ApiModel):
    id: str
    label: str
    type: str
    assertion_count: int


class GraphEdgeOut(ApiModel):
    id: str
    source: str
    target: str
    label: str
    status: AssertionStatus
    confidence: float


class KnowledgeGraphOut(ApiModel):
    nodes: list[GraphNodeOut]
    edges: list[GraphEdgeOut]


class ImportCountsOut(ApiModel):
    entities: int
    assertions: int


class ImportResultOut(ApiModel):
    source: SourceSummaryOut
    created: ImportCountsOut
    extraction_mode: Literal["local", "model"]
    duplicate: bool


class AssetCaptureOut(ApiModel):
    asset: AssetOut
    import_result: ImportResultOut


class WebCaptureOut(ApiModel):
    asset: AssetOut
    import_result: ImportResultOut
    snapshot: WebSnapshotOut
    idempotent_replay: bool = False
    note: str | None = Field(default=None, exclude_if=lambda value: value is None)


class FileNotebookNoteOut(ApiModel):
    note: NotebookNoteOut
    import_result: ImportResultOut


class HealthOut(ApiModel):
    status: Literal["ok"] = "ok"
    extraction_mode: Literal["local", "model"]
    web_search_mode: Literal["tavily", "not_configured"] = "not_configured"
    transcription_mode: Literal["sensevoice_local", "qwen", "compatible", "not_configured"] = (
        "not_configured"
    )
    transcription_provider: Literal["sensevoice", "qwen", "compatible", "none"] = "none"
    transcription_model: str = ""
    # The model that writes recording summaries ("DeepSeek · Flash"), or "off".
    summary_mode: str = "off"
    # The model that writes each capture's summary, or "off" (no model, or turned off).
    digest_mode: str = "off"
    # The models each job uses by default, e.g. "DeepSeek · Flash"; None when not set up.
    analysis_model: str | None = None
    ask_model: str | None = None
    digest_images: bool = False
    ocr_mode: Literal["local", "not_configured"] = "not_configured"
    ocr_provider: str = "none"


class CreateDevicePairingInput(ApiModel):
    scopes: list[DeviceScope] = Field(
        default_factory=lambda: ["api:access", "transcription:stream"],
        min_length=1,
        max_length=2,
    )
    expires_in_seconds: int = Field(default=120, ge=30, le=300)


class DevicePairingSessionOut(ApiModel):
    pairing_id: str
    pairing_code: str
    workspace_id: str
    workspace_name: str
    protocol_version: int
    scopes: list[DeviceScope]
    created_at: str
    expires_at: str


class ExchangeDevicePairingInput(ApiModel):
    pairing_id: str = Field(
        min_length=29,
        max_length=40,
        pattern=r"^pair_[a-f0-9]+$",
    )
    pairing_code: str = Field(
        min_length=43,
        max_length=128,
        pattern=r"^[A-Za-z0-9_-]+$",
    )
    device_name: str = Field(min_length=1, max_length=120)
    platform: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9._ -]+$")


class PairedDeviceOut(ApiModel):
    id: str
    workspace_id: str
    name: str
    platform: str
    scopes: list[DeviceScope]
    created_at: str
    last_used_at: str | None
    revoked_at: str | None


class DeviceCredentialOut(ApiModel):
    access_token: str
    token_type: Literal["Bearer"] = "Bearer"
    protocol_version: int
    workspace_id: str
    workspace_name: str
    device: PairedDeviceOut


class WorkspaceBootstrapOut(ApiModel):
    workspace_id: str
    workspace_name: str
    protocol_version: int
    minimum_protocol_version: int
    auth_kind: Literal["sidecar", "device", "development"]
    device_id: str | None = None
    scopes: list[DeviceScope] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)


class MobileGatewayStatusOut(ApiModel):
    enabled: bool
    running: bool
    address: str | None
    ca_fingerprint: str | None
    ca_certificate_pem: str | None
    protocol_version: int
    error: str | None
    mode: Literal["lan", "relay"] = "lan"
    phase: GatewayPhase
    attempt: int
    next_retry_at: str | None
    proxy_route: str


class MobileRelayTestOut(ApiModel):
    ok: bool
    message: str
    proxy_route: str


class MobileRelaySettingsOut(ApiModel):
    enabled: bool
    url: str | None = None
    public_url: str | None = None
    token_set: bool = False
    error: str | None = None


class SaveMobileRelayInput(ApiModel):
    url: str | None = None
    token: str | None = Field(default=None, repr=False)
    public_url: str | None = None


class WebSearchSourceOut(ApiModel):
    title: str
    url: str
    snippet: str | None = None


class WebSearchOut(ApiModel):
    query: str
    answer: str
    sources: list[WebSearchSourceOut] = Field(default_factory=list)
    mode: Literal["tavily", "not_configured", "failed"]
    message: str | None = None


class CreateLectureSummaryInput(ApiModel):
    title: str = Field(min_length=1, max_length=160)
    transcript: str = Field(min_length=3, max_length=1_000_000)
    duration_seconds: int = Field(default=0, ge=0, le=86_400)


class LectureSummaryOut(ApiModel):
    overview: str
    key_points: list[str] = Field(default_factory=list)
    action_items: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    terms: list[str] = Field(default_factory=list)
    # The model that wrote it, e.g. "DeepSeek · Flash".
    engine: str


class RecordingAssetOut(ApiModel):
    id: str
    file_name: str
    content_type: str
    size_bytes: int
    stored_at: str


class RecordingMoment(ApiModel):
    seconds: int = Field(ge=0, le=604_800)
    label: str = Field(min_length=1, max_length=160)


class RecordingCheckpointInput(ApiModel):
    expected_revision: int = Field(ge=0)
    transcript: str = Field(default="", max_length=1_000_000)
    # The desktop's TranscriptState (sentences, check windows, paragraphs), kept as sent.
    transcript_segments: dict[str, Any] | None = None
    duration_seconds: int = Field(default=0, ge=0, le=604_800)
    moments: list[RecordingMoment] = Field(default_factory=list, max_length=500)
    recording_context: RecordingContext = "lecture"
    knowledge_base_id: str | None = Field(default=None, min_length=1, max_length=160)

    @field_validator("transcript_segments")
    @classmethod
    def _segments_fit(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None and len(json.dumps(value, ensure_ascii=False)) > 2_000_000:
            raise ValueError("The transcript segments are limited to 2 MB.")
        return value


class RecordingRecoveryOut(ApiModel):
    can_resume: bool
    audio_available: bool
    next_expected_sequence: int
    checkpoint_revision: int
    checkpointed_at: str | None = None


class RecordingSessionOut(RecordingAssetOut):
    title: str
    status: RecordingStatus
    next_expected_sequence: int
    transcript: str
    transcript_segments: dict[str, Any] | None = None
    duration_seconds: int
    moments: list[RecordingMoment] = Field(default_factory=list)
    recording_context: RecordingContext
    knowledge_base_id: str | None = None
    checkpoint_revision: int
    checkpointed_at: str | None = None
    recovery: RecordingRecoveryOut
    created_at: str
    updated_at: str
    completed_at: str | None = None


class CreateKnowledgeBaseInput(ApiModel):
    title: str = Field(min_length=1, max_length=160)
    eyebrow: str = Field(default="Personal knowledge", min_length=1, max_length=80)
    subtitle: str = Field(default="A field worth shaping", min_length=1, max_length=240)
    question: str = Field(min_length=3, max_length=1_000)
    description: str = Field(min_length=3, max_length=2_000)
    color: KnowledgeBaseColor = "green"


class UpdateKnowledgeBaseInput(ApiModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    eyebrow: str | None = Field(default=None, min_length=1, max_length=80)
    subtitle: str | None = Field(default=None, min_length=1, max_length=240)
    question: str | None = Field(default=None, min_length=3, max_length=1_000)
    description: str | None = Field(default=None, min_length=3, max_length=2_000)
    color: KnowledgeBaseColor | None = None


class KnowledgeBaseOut(ApiModel):
    id: str
    title: str
    eyebrow: str
    subtitle: str
    question: str
    description: str
    color: KnowledgeBaseColor
    status: Literal["Living", "Growing", "Outline"]
    source_count: int
    session_count: int
    created_at: str
    updated_at: str


class CreateKnowledgeSessionInput(ApiModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    focus_chapter_id: str | None = Field(default=None, max_length=160)
    selected_source_ids: list[str] = Field(default_factory=list, max_length=200)


class UpdateKnowledgeSessionInput(ApiModel):
    knowledge_base_ids: list[str] | None = Field(default=None, max_length=20)
    title: str | None = Field(default=None, min_length=1, max_length=160)
    focus_chapter_id: str | None = Field(default=None, max_length=160)
    selected_source_ids: list[str] | None = Field(default=None, max_length=200)
    pinned: bool | None = None
    archived: bool | None = None


class ConversationCitationOut(ApiModel):
    id: str
    # "web": a page found online (no source; ``source_id`` is empty and ``url`` is set).
    kind: Literal["library", "web", "feed", "run"] = "library"
    feed_item_id: str | None = None
    published_at: datetime | None = None
    run_id: str | None = None
    tool_name: str | None = None
    epistemic_label: str | None = None
    url: str | None = None
    source_id: str
    source_title: str
    assertion_id: str | None = None
    quote: str
    locator: str
    status: AssertionStatus
    confidence: float
    source_revision_id: str | None = None
    block_id: str | None = None
    anchor: dict[str, object] = Field(default_factory=dict)
    support_text: str | None = None
    support_spans: list[dict[str, object]] = Field(default_factory=list)
    source_origin: Literal["selected", "library_supplement", "web_supplement"] | None = None
    work_identifier: str | None = None
    figures: list[dict[str, object]] = Field(default_factory=list)
    extraction_warnings: list[dict[str, object]] = Field(default_factory=list)
    # Bibliographic fields retained from the selected source; absent fields stay absent.
    source_metadata: dict[str, object] = Field(default_factory=dict)
    # Its number in the conversation's source pool: `[ref]` in an answer, the same in
    # every answer of the conversation. Older answers have none and count from 1.
    ref: int | None = None
    library_source_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class SearchedHitOut(ApiModel):
    kind: Literal["library", "web", "feed"]
    title: str
    url: str | None
    source_id: str | None
    feed_item_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    feed_version: str | None = Field(default=None, exclude_if=lambda value: value is None)
    locator: str
    snippet: str
    query: str
    kept: bool
    library_source_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class UsedKeyResultOut(ApiModel):
    id: str
    text: str
    refs: list[int]


class AskPlanItemOut(ApiModel):
    id: str
    text: str
    state: Literal["open", "supported", "contested", "gap"]
    refs: list[int]


class ChecklistFailureOut(ApiModel):
    item: str
    why: str


class AgentStep(ApiModel):
    tool: str
    label: str
    query: str = ""
    found: int = 0
    error: str | None = None
    call_id: str | None = None
    note: str | None = None


class AskTextEvent(ApiModel):
    type: Literal["text"]
    text: str
    draft_id: str | None = None
    seq: int | None = None
    phase: Literal["commentary", "final_answer", "unknown"] | None = None


class AskStepEvent(AgentStep):
    type: Literal["step"]
    state: Literal["running", "done"]
    step_id: str | None = None


class DraftToStepEvent(ApiModel):
    type: Literal["draft_to_step"]
    draft_id: str
    step_id: str
    call_id: str | None = None
    text: str | None = None


class PlanUpdateEvent(ApiModel):
    type: Literal["plan_update"]
    items: list[AskPlanItemOut]


class CheckingEvent(ApiModel):
    type: Literal["checking"]
    state: Literal["running", "done"]


AnswerEvent = AskTextEvent | AskStepEvent | DraftToStepEvent | PlanUpdateEvent | CheckingEvent


class ConversationContextOut(ApiModel):
    checklist_failures: list[ChecklistFailureOut] | None = None
    plan_items: list[AskPlanItemOut] | None = None
    rebuilt_notice: str | None = None
    excluded_from_context: bool = Field(default=False, alias="excludedFromContext")
    verification_status: Literal["complete", "partial", "unchecked", "skipped"] | None = None
    tools_enabled: bool = False
    tool_runs: list[dict[str, object]] = Field(default_factory=list)
    deliverables: list[dict[str, object]] = Field(default_factory=list)
    pending_approval: dict[str, object] | None = None
    approval_only: bool = False
    knowledge_base_ids: list[str] | None = None
    sources_considered: int = 0
    assertions_considered: int = 0
    verified_assertions: int = 0
    retrieval_mode: Literal["selected", "all"] = "all"
    # "local" and "deepseek" also occur on historical messages.
    responder_mode: Literal["local", "model", "deepseek"] = "local"
    # The model asked (a ref like "deepseek/deepseek-flash") and its name, even when
    # it failed and the quotes stand in; the effort asked for and the one it used.
    model: str | None = None
    model_label: str | None = None
    effort: Effort | None = None
    effort_label: str | None = None
    notes: list[str] = Field(default_factory=list)
    reasoning: str | None = None
    model_error: str | None = None
    # What the agent did to answer. `intent` is only on answers from before the source pool.
    style: str | None = None
    intent: Literal["chat", "followup", "library", "web", "both", "clarify"] | None = None
    steps: list[dict[str, object]] = Field(default_factory=list)
    web_searched: bool = False
    searched: list[SearchedHitOut] = Field(default_factory=list)
    key_results_used: list[UsedKeyResultOut] = Field(default_factory=list)
    # The checker ran on this answer; one note per [p:n] in the text, in order, on what
    # that source does not cover.
    checked: bool = False
    support_notes: list[str] = Field(default_factory=list)
    coverage: dict[str, object] | None = None
    budget_usage: dict[str, object] | None = None
    # What this question found, for the context panel: {"subQuestions": [{id, text, query}],
    # "findings": [{ref | title, serves, says}]}. `ref` is the number in the answer's text.
    work: dict[str, object] | None = None
    # The skill the answer followed: {"name", "version", "title", "auto"}.
    # Older answers may have auto=True from automatic selection.
    skill: dict[str, object] | None = None
    # Deep research: {"state": "asking" | "done" | "stopped_early", "budget", "used": {"searches",
    # "reads"}, "limits": {"searches", "reads"}, "coreQuestion", "doneWhen"}. "asking": the answer
    # is questions for the user, and nothing was searched.
    research: dict[str, object] | None = None
    rework: bool = False
    # On a question that got no answer: "stopped" by the reader, or "failed".
    interrupted: Literal["stopped", "failed"] | None = None
    ask_failure: dict[str, object] | None = None


ApprovalMode = Literal["ask", "auto"]
KeyResultOriginKind = Literal["answer", "output", "saved_answer"]


class KeyResultJobOut(ApiModel):
    id: str
    origin_kind: KeyResultOriginKind
    origin_id: str
    state: Literal["queued", "running", "done", "needs_model", "failed"]
    error: str | None
    kept_count: int
    kept_ids: list[str]


class KeyResultOriginOut(ApiModel):
    kind: KeyResultOriginKind
    id: str
    title: str | None = None
    session_id: str | None = None
    created_at: str


class KeyResultEvidenceOut(ApiModel):
    id: str
    source_id: str
    revision_id: str
    block_id: str
    region_ids: list[str]
    source_title: str | None
    locator: str | None
    quote: str


class KeyResultOut(ApiModel):
    id: str
    text: str
    origin: KeyResultOriginOut
    evidence: list[KeyResultEvidenceOut]


class SessionMessageOut(ApiModel):
    id: str
    session_id: str
    role: MessageRole
    content: str
    citations: list[ConversationCitationOut] = Field(default_factory=list)
    context: ConversationContextOut = Field(default_factory=ConversationContextOut)
    created_at: str
    key_results: KeyResultJobOut | None = None


class KnowledgeSessionSummaryOut(ApiModel):
    id: str
    knowledge_base_id: str
    title: str
    summary: str
    focus_chapter_id: str | None
    selected_source_ids: list[str]
    knowledge_base_ids: list[str] | None = None
    pinned: bool
    archived: bool
    parent_session_id: str | None = None
    branched_from_message_id: str | None = None
    message_count: int
    created_at: str
    updated_at: str


class BriefOut(ApiModel):
    """What the conversation is for: see brief.py. `edited` lines were written by the
    user; `error` is why the last update failed, when it did."""

    goal: str = ""
    constraints: list[str] = Field(default_factory=list)
    settled: list[SettledItem] = Field(default_factory=list)
    open: list[str] = Field(default_factory=list)
    edited: list[str] = Field(default_factory=list)
    error: str | None = None
    through_message_id: str | None = None
    last_change: BriefChange | None = None


class KnowledgeSessionOut(KnowledgeSessionSummaryOut):
    messages: list[SessionMessageOut]
    brief: BriefOut = Field(default_factory=BriefOut)


class CreateSessionMessageInput(ApiModel):
    fix_message_id: str | None = None
    use_tools: bool = False
    attached_folder_ids: list[str] = Field(default_factory=list)
    enabled_mcp_server_ids: list[str] = Field(default_factory=list)
    content: str = Field(min_length=1, max_length=20_000)
    # Bind a turn to the conversation owner the client opened, including @home.
    expected_knowledge_base_id: str | None = Field(default=None, min_length=1, max_length=160)
    # The model and effort for this answer; the Ask job's defaults when left out.
    model: str | None = Field(default=None, max_length=300)
    effort: Effort | None = None
    selected_source_ids: list[str] | None = Field(default=None, max_length=200)
    focus_chapter_id: str | None = Field(default=None, max_length=160)
    # Let the agent search the web for this question (needs a Tavily key).
    web: bool = False
    # Permission mode for gated actions; auto is desktop-only and never enables capabilities.
    approval_mode: ApprovalMode = "ask"
    feeds: StrictBool = False
    feed_group_ids: list[str] | None = Field(default=None, max_length=20)
    # How the answer is worded: a preset name; the default when left out or unknown.
    style: str | None = Field(default=None, max_length=40)
    # Home only: read just these libraries (the ones picked with @); none means all.
    knowledge_base_ids: list[str] | None = Field(default=None, max_length=20)
    # A skill's command, e.g. "compare" (what follows "/" in the composer).
    skill: str | None = Field(default=None, max_length=40)
    # Which of the skill's budgets to use; its first when left out.
    budget: Literal["standard", "deep"] | None = None
    # Server-built untrusted feed excerpts and related links (never enters given_urls).
    feed_context: str | None = Field(default=None, max_length=16_000)

    @model_validator(mode="after")
    def validate_feed_scope(self) -> "CreateSessionMessageInput":
        if self.feed_group_ids is None:
            return self
        if not self.feeds:
            raise ValueError("feedGroupIds requires feeds=true")
        ids = [value.strip() for value in self.feed_group_ids]
        if not ids or any(not value or len(value) > 40 for value in ids):
            raise ValueError("Select nonblank feed group IDs of at most 40 characters")
        if len(set(ids)) != len(ids):
            raise ValueError("Feed group IDs must be distinct")
        self.feed_group_ids = ids
        return self


class AskSkillOut(ApiModel):
    command: str
    title: str
    description: str
    budgets: list[str] = Field(default_factory=list)


class FileSessionInput(ApiModel):
    knowledge_base_id: str = Field(min_length=1, max_length=160)


class ConversationTurnOut(ApiModel):
    session: KnowledgeSessionSummaryOut
    user_message: SessionMessageOut
    assistant_message: SessionMessageOut


class CreateKnowledgeProposalInput(ApiModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    target_chapter_id: str | None = Field(default=None, max_length=160)


class UpdateKnowledgeProposalInput(ApiModel):
    status: ProposalStatus
    reason: str | None = Field(default=None, max_length=500)


class KnowledgeProposalOut(ApiModel):
    id: str
    knowledge_base_id: str
    session_id: str
    message_id: str
    target_chapter_id: str | None
    kind: Literal["knowledge_unit"]
    title: str
    content: str
    status: ProposalStatus
    decision_reason: str | None
    knowledge_unit_id: str | None = None
    source_session_title: str
    created_at: str
    updated_at: str


class KnowledgeUnitOut(ApiModel):
    id: str
    knowledge_base_id: str
    title: str
    kind: Literal["knowledge_unit"]
    status: Literal["provisional", "trusted", "deprecated"]
    content: str
    revision_count: int
    source_proposal_id: str
    source_session_id: str
    source_message_id: str
    target_chapter_id: str | None
    evidence_count: int
    created_at: str
    updated_at: str


class ArtifactUnitSnapshotOut(ApiModel):
    unit_id: str
    revision_id: str
    revision_number: int
    title: str
    content: str
    content_hash: str
    source_proposal_id: str
    source_session_id: str
    source_message_id: str
    evidence_count: int


class ArtifactProvenanceOut(ApiModel):
    schema_version: int
    generator: str
    workspace_id: str
    knowledge_base_id: str
    knowledge_base_question: str
    accepted_only: bool
    accepted_unit_ids: list[str]
    revision_ids: list[str]
    searched: list[SearchedHitOut] = Field(default_factory=list)
    key_results_used: list[UsedKeyResultOut] = Field(default_factory=list)


class OutputModelOut(ApiModel):
    ref: str
    label: str
    effort: str | None = None


class OutputSupplementOut(ApiModel):
    """A web result a skill added to the chosen material, and what for."""

    title: str
    url: str = ""
    role: str = "background"  # background | comparison | update | third_party
    why: str = ""
    source_id: str | None = None
    origin: Literal["library_supplement", "web_supplement"] = "web_supplement"


class OutputApproachOut(ApiModel):
    """What a skill decided before planning: shown above the outline, and editable."""

    question: str = ""
    answer: str = ""
    purpose: str = ""
    structure: str = ""
    structure_reason: str = ""
    pages: int | None = None
    supplements: list[OutputSupplementOut] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    # The studio method also keeps what it understood and planned (see studio/pipeline.py).
    method: str | None = None
    use: str | None = None
    memo: dict[str, Any] | None = None
    storyline: dict[str, Any] | None = None
    reviews: list[dict[str, Any]] | None = None
    # The memo's source numbers (the pool's) -> the numbers this version's text cites.
    ref_map: dict[str, int] | None = None
    # A deck made to explain a study: why that purpose, the study's argument, what the
    # figures were read to show, what could not be checked, and the scientific review's
    # outcome ("ready", "open_problems" or "unavailable").
    purpose_reason: str | None = None
    study_map: dict[str, Any] | None = None
    figure_readings: list[dict[str, Any]] | None = None
    limitations: list[str] | None = None
    review_status: str | None = None

    @model_serializer(mode="wrap")
    def _without_absent_studio(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        for field, alias in (
            ("method", "method"),
            ("use", "use"),
            ("memo", "memo"),
            ("storyline", "storyline"),
            ("reviews", "reviews"),
            ("ref_map", "refMap"),
            ("purpose_reason", "purposeReason"),
            ("study_map", "studyMap"),
            ("figure_readings", "figureReadings"),
            ("limitations", "limitations"),
            ("review_status", "reviewStatus"),
        ):
            if getattr(self, field) is None:
                data.pop(field, None)
                data.pop(alias, None)
        return data


class SkippedStepOut(ApiModel):
    step: str
    label: str = ""
    reason: str = ""


class SkillRunOut(ApiModel):
    """The skill a version was made by, and the steps that failed and were skipped."""

    name: str
    version: int
    skipped: list[SkippedStepOut] = Field(default_factory=list)
    outline_review: dict[str, Any] | None = None
    render_check: dict[str, Any] | None = None
    visual_review: dict[str, Any] | None = None
    trail: list[dict[str, Any]] | None = None

    @model_serializer(mode="wrap")
    def _without_absent_review(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        if self.outline_review is None:
            data.pop("outline_review", None)
            data.pop("outlineReview", None)
        for field, alias in (
            ("render_check", "renderCheck"),
            ("visual_review", "visualReview"),
            ("trail", "trail"),
        ):
            if getattr(self, field) is None:
                data.pop(field, None)
                data.pop(alias, None)
        return data


class OutputProvenanceOut(ArtifactProvenanceOut):
    """Version 2: what the agents were asked, and which model wrote it."""

    kind: OutputKind
    style: str | None = None
    audience: ArtifactAudience
    brief: str = ""
    origin: OutputOrigin
    model: OutputModelOut | None = None
    # Made by a skill (see skillbook): which, the approach it followed, and a deck's use.
    skill: SkillRunOut | None = None
    approach: OutputApproachOut | None = None
    use: DeckUse | None = None
    length: OutputLength | None = None
    language: str | None = None
    # The option can still appear in earlier sealed versions.
    library_supplements: bool = False
    conversation_id: str | None = None
    conversation_title: str | None = None
    request: str | None = None
    # Made by the Artifacts agent: what it told the user, the parts this version changed, and
    # the artifact's work as it was made (kept sealed, never sent to the screen).
    reply: str | None = None
    changes: list[dict[str, Any]] | None = None
    work: dict[str, Any] | None = Field(default=None, exclude=True)
    creation_plan: "ApprovedCreationPlanOut | None" = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    creation_version_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    preferences: "PlanPreferencesOut | None" = Field(
        default=None, exclude_if=lambda value: value is None,
    )


class OutputScope(ApiModel):
    """What an output is built from: the whole library, or a hand-picked mix."""

    mode: Literal["library", "selection"] = "library"
    source_ids: list[str] = Field(default_factory=list, max_length=500)
    unit_ids: list[str] = Field(default_factory=list, max_length=200)
    session_ids: list[str] = Field(default_factory=list, max_length=100)
    _allow_empty_selection: ClassVar[bool] = False

    @model_validator(mode="after")
    def tidy_ids(self) -> "OutputScope":
        for name in ("source_ids", "unit_ids", "session_ids"):
            ids = [item.strip() for item in getattr(self, name)]
            if any(not item or len(item) > 80 for item in ids):
                raise ValueError("Ids must be short and not blank")
            setattr(self, name, list(dict.fromkeys(ids)))
        if self.mode == "library":
            # The whole library has nothing to pick.
            self.source_ids, self.unit_ids, self.session_ids = [], [], []
        elif not self._allow_empty_selection and not (
            self.source_ids or self.unit_ids or self.session_ids
        ):
            raise ValueError("Choose at least one source, saved answer or discussion")
        return self


class SlideDesignInput(ApiModel):
    intent: str = Field(default="", max_length=400)
    visual: str = Field(default="", max_length=600)
    composition: Literal["standard", "split", "spotlight"] = "standard"
    emphasis: str = Field(default="", max_length=400)
    notes: str = Field(default="", max_length=400)
    layout: str | None = Field(default=None, max_length=40)


_OUTLINE_ID_PATTERN = r"[A-Za-z][A-Za-z0-9_-]*"


class OutlineItem(ApiModel):
    heading: str = Field(min_length=1, max_length=160)
    goal: str = Field(default="", max_length=400)
    id: str = Field(default="", max_length=64, pattern=rf"^(?:{_OUTLINE_ID_PATTERN})?$")
    message: str = Field(default="", max_length=600)
    question: str = Field(default="", max_length=400)
    requires: list[str] = Field(default_factory=list, max_length=14)
    # The slide layout stored with the outline.
    layout: str | None = Field(default=None, max_length=40)
    link: str = Field(default="", max_length=200)
    design: SlideDesignInput | None = None
    layout_locked: bool = False
    design_locked: bool = False
    design_attempted: bool = False
    notes: str = Field(default="", max_length=400, exclude_if=lambda value: not value)

    @model_serializer(mode="wrap")
    def _without_empty_layout(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # An outline planned without a skill reads as it always did.
        data = handler(self)
        for key in ("id", "message", "question", "requires"):
            if not data.get(key):
                data.pop(key, None)
        if data.get("layout") is None:
            data.pop("layout", None)
        if not data.get("link"):
            data.pop("link", None)
        if not data.get("design_attempted"):
            data.pop("design_attempted", None)
            data.pop("designAttempted", None)
        if not data.get("layout_locked", data.get("layoutLocked", False)):
            data.pop("layout_locked", None)
            data.pop("layoutLocked", None)
        if not data.get("design_locked", data.get("designLocked", False)):
            data.pop("design_locked", None)
            data.pop("designLocked", None)
        if data.get("design") is None:
            data.pop("design", None)
        else:
            design = data["design"]
            if isinstance(design, BaseModel):
                design_data = design.model_dump(exclude_defaults=True)
                if design_data:
                    data["design"] = design_data
                else:
                    data.pop("design", None)
        return data


class ApproachInput(ApiModel):
    """The approach as the person edited it; a rebuild keeps these words as they are."""

    question: str = Field(default="", max_length=600)
    answer: str = Field(default="", max_length=600)
    purpose: str = Field(default="", max_length=600)


class OutputIssueOut(ApiModel):
    claim: str
    verdict: Literal["unsupported", "unverified", "unsourced", "contradicted", "unchecked"]
    note: str = ""


class OutputSectionOut(ApiModel):
    index: int
    heading: str
    # A check exists for the section's current text.
    checked: bool
    issues: list[OutputIssueOut] = Field(default_factory=list)
    coverage: dict[str, object] | None = None


class OutputInputsOut(ApiModel):
    sources: int = 0
    units: int = 0
    sessions: int = 0


REQUEST_ID = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class OutputCapabilitiesOut(ApiModel):
    unit_label: str
    outline: bool
    design: bool
    exports: tuple[OutputExport, ...]


VoiceId = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^\S(?:.*\S)?$")]
VoicePair = tuple[VoiceId, VoiceId]


class VoiceChoiceOut(ApiModel):
    value: str
    label: str


class OutputVoicesOut(ApiModel):
    choices: list[VoiceChoiceOut]
    defaults: VoicePair | None
    allow_custom: bool = False


class OutputTypeOut(ApiModel):
    id: str
    label: str
    shape: ShapeId
    description: str
    icon: str
    options: tuple[OutputOption, ...]
    part_limit: int
    legacy_styles: tuple[str, ...]
    capabilities: OutputCapabilitiesOut
    voices: OutputVoicesOut | None = Field(default=None, exclude_if=lambda value: value is None)
    outline_layouts: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    min_parts: int = 1
    first_part_role: str | None = None


class OutputActivityOpenOut(ApiModel):
    view: Literal["library"] = "library"
    library_id: str
    tab: Literal["outputs"] = "outputs"
    conversation_id: str | None = None
    type_id: str | None = None
    lineage_id: str | None = None
    artifact_id: str | None = None
    plan_id: str | None = None


class OutputRequestInput(ApiModel):
    model: str | None = Field(default=None, min_length=1, max_length=200)
    effort: Effort | None = None
    conversation_id: str | None = Field(default=None, min_length=1, max_length=100)
    conversation_title: str | None = Field(default=None, min_length=1, max_length=160)

    @model_validator(mode="after")
    def tidy_output_context(self) -> "OutputRequestInput":
        for name in ("model", "conversation_id", "conversation_title"):
            value = getattr(self, name)
            if value is not None:
                value = value.strip()
                if not value:
                    raise ValueError(f"{name} must not be blank")
                setattr(self, name, value)
        if self.conversation_title and not self.conversation_id:
            raise ValueError("A conversation title needs a conversation id")
        return self


DeckThemeInput = Literal["classic", "briefing", "editorial", "keynote", "paper", "ink", "brand"]


class BuildTurnScope(OutputScope):
    # Studio checks for eligible material and reports an empty selection with the same error.
    _allow_empty_selection = True


class BuildTurnInput(ApiModel):
    type: str = Field(json_schema_extra={"enum": list(OUTPUT_TYPES)})
    focus: str = Field(default="", max_length=2_000)
    audience: ArtifactAudience = "scientist"
    length: OutputLength | None = None
    language: str | None = Field(default=None, max_length=100)
    voices: VoicePair | None = Field(default=None, exclude_if=lambda value: value is None)
    use: DeckUse | None = None
    theme: DeckThemeInput | None = None
    web: bool = False
    title: str | None = Field(default=None, max_length=160)
    scope: BuildTurnScope = Field(default_factory=BuildTurnScope)
    # The compatibility build route can carry an approved outline and an older deck format.
    outline: list[OutlineItem] | None = Field(
        default=None, min_length=1, max_length=MAX_OUTPUT_PARTS,
    )
    design_version: Literal[0, 1] | None = None

    @model_validator(mode="after")
    def tidy(self) -> "BuildTurnInput":
        item = OUTPUT_TYPES.get(self.type)
        if item is None:
            raise ValueError("Choose a known output type")
        if self.use is not None and "use" not in item.options:
            raise ValueError(f"{item.label} has no slide use option")
        if self.voices is not None and "voices" not in item.options:
            raise ValueError(f"{item.label} has no voices option")
        if item.shape != "slides" and (self.theme is not None or self.design_version is not None):
            raise ValueError("Only slides have a deck theme or design version")
        if error := item.part_limit_error(len(self.outline or ())):
            raise ValueError(error)
        self.focus = self.focus.strip()
        for name in ("language", "title"):
            value = getattr(self, name)
            if value is not None:
                if not (value := value.strip()):
                    raise ValueError(f"{name} must not be blank")
                setattr(self, name, value)
        return self


class PlanMutation(ApiModel):
    model_config = ConfigDict(extra="forbid")


PLAN_LINE_LIMIT = 8
PLAN_LINE_LENGTH = 300
ArtifactMark = Literal["you", "guessed", "edited"]
PlanPartField = Literal["heading", "goal", "layout", "notes"]
PlanStatus = Literal["planning", "needs_answer", "ready", "generating", "failed", "saved"]
PlanBasis = Literal["assistant", "user_edited"]
PlanRowId = Annotated[str, Field(max_length=64, pattern=rf"^{_OUTLINE_ID_PATTERN}$")]


def _strip_text(value: Any) -> Any:
    return value.strip() if isinstance(value, str) else value


def _single_heading(value: Any) -> Any:
    if isinstance(value, str) and value and value.splitlines() != [value]:
        raise ValueError("Use a single line for the heading")
    return _strip_text(value)


PlanLineText = Annotated[str, Field(min_length=1, max_length=PLAN_LINE_LENGTH),
                         BeforeValidator(_strip_text)]
PlanHeading = Annotated[str, Field(min_length=1, max_length=160), BeforeValidator(_single_heading)]
PlanWriterText = Annotated[str, Field(max_length=400), BeforeValidator(_strip_text)]
PlanLayout = Annotated[str, Field(min_length=1, max_length=40)]


class PlanLineInput(PlanMutation):
    id: PlanRowId
    text: PlanLineText


class PreferenceLineOut(PlanLineInput):
    mark: ArtifactMark


def _unique_row_ids(rows: list) -> list:
    seen: set[str] = set()
    for row in rows:
        if row.id in seen:
            raise ValueError(f"Duplicate row ID: {row.id}")
        seen.add(row.id)
    return rows


def _unique_preference_ids(emphasize: list, avoid: list) -> None:
    _unique_row_ids([*emphasize, *avoid])


PlanLines = Annotated[
    list[PlanLineInput], Field(max_length=PLAN_LINE_LIMIT), AfterValidator(_unique_row_ids),
]
PreferenceLines = Annotated[
    list[PreferenceLineOut], Field(max_length=PLAN_LINE_LIMIT), AfterValidator(_unique_row_ids),
]


class PlanPreferencesOut(ApiModel):
    emphasize: PreferenceLines = Field(default_factory=list)
    avoid: PreferenceLines = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_preferences(self) -> "PlanPreferencesOut":
        _unique_preference_ids(self.emphasize, self.avoid)
        return self


class PlanPartEditInput(PlanMutation):
    id: PlanRowId
    heading: PlanHeading
    goal: PlanWriterText
    layout: PlanLayout | None
    notes: PlanWriterText


class PlanPartOut(OutlineItem):
    id: PlanRowId
    heading: PlanHeading
    goal: PlanWriterText = ""
    layout: PlanLayout | None = None
    notes: PlanWriterText = ""
    edited_fields: list[PlanPartField] = Field(default_factory=list)
    refs: list[int] = Field(default_factory=list)
    required_refs: list[int] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _without_empty_layout(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = super()._without_empty_layout(handler)
        data["layout"] = self.layout
        return data


PlanOutlineInput = Annotated[
    list[PlanPartEditInput], Field(min_length=1, max_length=MAX_OUTPUT_PARTS),
    AfterValidator(_unique_row_ids),
]
PlanCountMode = Literal["auto", "target", "exact"]


class PlanCountEditInput(PlanMutation):
    mode: PlanCountMode
    value: StrictInt | None = Field(default=None, ge=1, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def required_value(self) -> "PlanCountEditInput":
        if self.mode == "auto" and "value" in self.model_fields_set:
            raise ValueError("Automatic count has no value")
        if self.mode != "auto" and self.value is None:
            raise ValueError("Set a count for Target or Exact")
        return self


class PlanCountOut(ApiModel):
    mode: PlanCountMode
    value: StrictInt = Field(ge=1)


class PlanScopeInput(OutputScope):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def tidy_ids(self) -> "PlanScopeInput":
        for name in ("source_ids", "unit_ids", "session_ids"):
            ids = [item.strip() for item in getattr(self, name)]
            if len(ids) != len(set(ids)):
                raise ValueError(f"Duplicate IDs in {to_camel(name)}")
            if self.mode == "library" and ids:
                raise ValueError(f"{to_camel(name)} require selection scope")
        return super().tidy_ids()


class PlanOptionFields(PlanMutation):
    focus: Annotated[str, Field(max_length=2_000), BeforeValidator(_strip_text)] = ""
    title: Annotated[
        str, Field(min_length=1, max_length=160), BeforeValidator(_strip_text),
    ] | None = None
    audience: ArtifactAudience = "scientist"
    length: OutputLength | None = None
    language: Annotated[
        str, Field(min_length=1, max_length=100), BeforeValidator(_strip_text),
    ] | None = None
    use: DeckUse | None = None
    theme: DeckThemeInput | None = None
    design_version: Literal[0, 1] | None = None
    voices: VoicePair | None = None
    web: StrictBool = False
    model: Annotated[
        str, Field(min_length=1, max_length=200), BeforeValidator(_strip_text),
    ] | None = None
    effort: Effort | None = None

    @field_validator("design_version", mode="before")
    @classmethod
    def strict_version(cls, value: Any) -> Any:
        if value is not None and type(value) is not int:
            raise ValueError("Expected an integer design version")
        return value


class PlanOptionsOut(PlanOptionFields):
    type: str = Field(json_schema_extra={"enum": list(OUTPUT_TYPES)})
    scope: OutputScope

    @model_validator(mode="after")
    def supports_options(self) -> "PlanOptionsOut":
        item = OUTPUT_TYPES.get(self.type)
        if item is None:
            raise ValueError("Choose a known output type")
        for name in ("use", "voices"):
            if name not in item.options and getattr(self, name) is not None:
                raise ValueError(f"{item.label} has no {name} option")
        if not item.capabilities.design and (
            self.theme is not None or self.design_version is not None
        ):
            raise ValueError("Only slides have a deck theme or design version")
        return self


class PlanSetupInput(PlanOptionsOut):
    scope: PlanScopeInput
    emphasize: PlanLines = Field(default_factory=list)
    avoid: PlanLines = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_preferences(self) -> "PlanSetupInput":
        _unique_preference_ids(self.emphasize, self.avoid)
        return self


class PlanProposalOut(ApiModel):
    title: str
    summary: str
    angle: str
    coverage: PlanLines
    count: PlanCountOut
    target_minutes: float | None = None


class PlanDraftOut(ApiModel):
    proposal: PlanProposalOut
    outline: Annotated[list[PlanPartOut], AfterValidator(_unique_row_ids)] | None


class ApprovedCreationPlanOut(PlanDraftOut):
    plan_id: str
    revision: str
    approval_message_id: str
    approved_at: str
    material_key: str
    options: PlanOptionsOut
    preferences: PlanPreferencesOut


class PlanOptionsPatchInput(PlanOptionFields):
    scope: PlanScopeInput = Field(default_factory=PlanScopeInput)


class WorkPlanPatchInput(PlanMutation):
    base_edit_version: StrictInt = Field(ge=0)
    options: PlanOptionsPatchInput = Field(default_factory=PlanOptionsPatchInput)
    emphasize: PlanLines = Field(default_factory=list)
    avoid: PlanLines = Field(default_factory=list)
    outline: PlanOutlineInput = Field(default_factory=list)
    coverage: PlanLines = Field(default_factory=list)
    count: PlanCountEditInput = Field(default_factory=lambda: PlanCountEditInput(mode="auto"))

    @model_validator(mode="after")
    def unique_preferences(self) -> "WorkPlanPatchInput":
        _unique_preference_ids(self.emphasize, self.avoid)
        return self


class _PlanChoiceAnswer(PlanMutation):
    type: Literal["choice"]
    index: StrictInt = Field(ge=0)


class _PlanTextAnswer(PlanMutation):
    type: Literal["text"]
    text: str = Field(max_length=20_000)

    @field_validator("text")
    @classmethod
    def needs_words(cls, text: str) -> str:
        if not (text := text.strip()):
            raise ValueError("Write an answer")
        return text


class _PlanSettingsAnswer(PlanMutation):
    type: Literal["use_settings"]


PlanAnswerInput = Annotated[
    _PlanChoiceAnswer | _PlanTextAnswer | _PlanSettingsAnswer, Field(discriminator="type"),
]


class BuildOutputInput(OutputRequestInput):
    client_request_id: str = REQUEST_ID
    kind: OutputKind
    # The type ID. Earlier clients can send a legacy style.
    style: OutputStyle | None = "auto"
    # Slides only: a visual theme, separate from a report's structural style.
    theme: DeckThemeInput | None = None
    design_version: Literal[0, 1] | None = None
    audience: ArtifactAudience
    brief: str = Field(default="", max_length=2_000)
    length: OutputLength | None = None
    language: str | None = Field(default=None, max_length=100)
    title: str | None = Field(default=None, min_length=1, max_length=160)
    scope: OutputScope = Field(default_factory=OutputScope)
    # A rebuild with the outline as the person edited it.
    outline: list[OutlineItem] | None = Field(
        default=None, min_length=1, max_length=MAX_OUTPUT_PARTS
    )
    supersedes_artifact_id: str | None = Field(default=None, min_length=1, max_length=80)
    # Retained for replay of requests made by earlier clients.
    approach: ApproachInput | None = None
    # Earlier clients sent "auto" when they left the use unset.
    use: Literal["auto"] | DeckUse = "auto"
    # Whether the web may be searched to add to the chosen material (when it is set up).
    web: bool = False
    # Accepted for compatibility with earlier clients and saved request fingerprints.
    library_supplements: SkipJsonSchema[bool] = False

    @model_validator(mode="after")
    def tidy(self) -> "BuildOutputInput":
        if self.style in OUTPUT_TYPES and OUTPUT_TYPES[self.style].shape != self.kind:
            raise ValueError(f"{self.style} is incompatible with the {self.kind} shape")
        if self.kind == "slides" and self.style != "slides":
            self.style = None  # keep earlier request fingerprints
        if self.kind == "report":
            if self.style is None:
                self.style = "auto"
            self.use = "auto"
            self.theme = None
        self.brief = self.brief.strip()
        if self.language is not None:
            self.language = self.language.strip()
            if not self.language:
                raise ValueError("language must not be blank")
        if self.title is not None:
            self.title = self.title.strip()
            if not self.title:
                raise ValueError("title must not be blank")
        inherits = self.supersedes_artifact_id and "style" not in self.model_fields_set
        if self.outline is not None and (self.kind == "slides" or not inherits):
            output_type = output_type_for(self.kind, self.style)
            if error := output_type.part_limit_error(len(self.outline)):
                raise ValueError(error)
        return self


class EditOutputInput(ApiModel):
    client_request_id: str = REQUEST_ID
    content: str = Field(min_length=1, max_length=2_500_000)


class ReviewSlidesInput(OutputRequestInput):
    client_request_id: str = REQUEST_ID


class RestyleSlidesInput(OutputRequestInput):
    """Draw every slide of a deck again in another style (the words stay as they are)."""

    client_request_id: str = REQUEST_ID
    style: Literal["light", "dark", "bold"]


class ArtifactSummaryOut(ApiModel):
    id: str
    workspace_id: str
    knowledge_base_id: str
    lineage_id: str
    version_number: int
    supersedes_artifact_id: str | None
    format: ArtifactFormat
    audience: ArtifactAudience
    title: str
    content_hash: str
    manifest_hash: str
    accepted_unit_ids: list[str]
    unit_count: int
    created_at: str
    kind: OutputKind = "report"
    style: str | None = None
    output_type: str
    origin: OutputOrigin = "legacy"
    conversation_id: str | None = None
    conversation_title: str | None = None
    client_request_id: str | None = None
    request: str | None = None


class AudioTimingOut(ApiModel):
    line: int
    speaker: Literal["A", "B"]
    start: float
    end: float


class ArtifactAudioOut(ApiModel):
    status: Literal["pending", "needs_tts", "error", "ready"]
    content_hash: str
    audio_asset_id: str | None = None
    voices: VoicePair | None = None
    timings: list[AudioTimingOut] = Field(default_factory=list)
    error: str | None = None


class RetryAudioInput(ApiModel):
    voices: VoicePair | None = None


class ArtifactOut(ArtifactSummaryOut):
    content: str
    unit_snapshots: list[ArtifactUnitSnapshotOut]
    provenance: SerializeAsAny[ArtifactProvenanceOut]
    brief: str = ""
    outline: list[OutlineItem] = Field(default_factory=list)
    # The sources the text cites, numbered 1, 2, 3 in the order it first cites them.
    citations: list[ConversationCitationOut] = Field(default_factory=list)
    # What it was built from, as asked; none for a version from the old builder.
    scope: OutputScope | None = None
    inputs: OutputInputsOut = Field(default_factory=OutputInputsOut)
    model_label: str | None = None
    sections: list[OutputSectionOut] = Field(default_factory=list)
    key_results: KeyResultJobOut | None = None
    audio: ArtifactAudioOut | None = Field(default=None, exclude_if=lambda value: value is None)


# The Artifacts agent's conversations, kept on the backend (see artifact_workspace) ------------

# Where a part stands (see artifact_workspace.status), and the approach or the outline.
ArtifactPartState = Literal["ok", "not_written", "out_of_date", "not_checked"]
ArtifactStepState = Literal["ok", "not_written", "out_of_date"]


class ArtifactLineOut(ApiModel):
    """One line of the brief, and whose it is: the user's words, typed by them, or a guess."""

    text: str
    mark: ArtifactMark


class ArtifactBriefOut(PlanPreferencesOut):
    """What the conversation is for."""

    goal: ArtifactLineOut | None = None
    audience: ArtifactLineOut | None = None
    constraints: list[ArtifactLineOut] = Field(default_factory=list)
    open: list[ArtifactLineOut] = Field(default_factory=list)


class ArtifactSpecOut(ApiModel):
    """What the brief says about one artifact."""

    kind: OutputKind
    use: ArtifactLineOut | None = None
    length: ArtifactLineOut | None = None
    output_type: ArtifactLineOut | None = None


class ArtifactBriefStateOut(ApiModel):
    """The brief, and the spec of the artifact being worked on (none before there is one)."""

    brief: ArtifactBriefOut
    spec: ArtifactSpecOut | None = None


class ArtifactPartOut(ApiModel):
    """One slide or section of a work: where it stands. ``position`` counts from 1."""

    position: int
    item_id: str
    heading: str
    layout: str
    state: ArtifactPartState
    why: str = ""


class ArtifactStepOut(ApiModel):
    state: ArtifactStepState
    why: str = ""


class ArtifactWorkOut(ApiModel):
    """One artifact of a conversation: its version, spec, and what is out of date in it."""

    key: str
    kind: OutputKind
    title: str
    version_id: str | None = None
    spec: ArtifactSpecOut
    approach: ArtifactStepOut
    outline: ArtifactStepOut
    parts: list[ArtifactPartOut]
    pending: "ArtifactPendingOut | None" = None
    options: PlanOptionsOut | None = None
    plan: "WorkPlanOut | None" = None


class ArtifactMessageOut(ApiModel):
    """A message of the conversation. ``payload``: the user's focus; the agent's options,
    changes, steps or error."""

    id: str
    role: MessageRole
    kind: str
    text: str
    payload: dict[str, object] = Field(default_factory=dict)
    artifact_id: str | None = None
    client_request_id: str | None = None
    created_at: str


class ArtifactPendingOut(ApiModel):
    """A question the agent asked and is waiting on."""

    question: str
    options: list[str]
    message_id: str


class PlanQuestionOut(ArtifactPendingOut):
    plan_id: str
    plan_revision: str


class PlanAttemptOut(ApiModel):
    request_id: str
    phase: Literal["plan", "generate"]
    state: Literal["running", "stopped", "failed", "interrupted"]
    detail: str | None = None


class WorkPlanOut(ApiModel):
    plan_id: str
    plan_revision: str
    plan_status: PlanStatus
    basis: PlanBasis
    blocker: str | None
    options: PlanOptionsOut
    preferences: PlanPreferencesOut
    proposal: PlanProposalOut | None
    outline: list[PlanPartOut] | None
    pending: PlanQuestionOut | None
    attempt: PlanAttemptOut | None
    approved_revision: str | None


class StudioWorkSummaryOut(ApiModel):
    work_key: str
    plan_id: str | None
    plan_revision: str | None
    type: str
    title: str
    status: PlanStatus
    basis: PlanBasis
    version_id: str | None
    lineage_id: str | None
    updated_at: str
    attempt: PlanAttemptOut | None


class ArtifactLastTurnOut(ApiModel):
    kind: str
    error: str | None = None
    build: BuildTurnInput | None = None
    created_at: str


class ArtifactConversationSummaryOut(ApiModel):
    id: str
    title: str
    updated_at: str
    artifact_count: int
    # The agent asked a question and has not had its answer.
    waiting: bool
    output_type: str | None = None
    shape: ShapeId | None = None
    lineage_id: str | None = None
    last_turn: ArtifactLastTurnOut | None = None
    studio_works: list[StudioWorkSummaryOut] = Field(default_factory=list)


class ArtifactConversationOut(ArtifactConversationSummaryOut):
    scope: OutputScope
    refinement_scopes: dict[str, OutputScope] = Field(default_factory=dict)
    brief: ArtifactBriefOut
    messages: list[ArtifactMessageOut]
    works: list[ArtifactWorkOut]
    active: str | None = None
    pending: ArtifactPendingOut | None = None
    archived: bool = False
    created_at: str
    edit_version: int = 0


class CreateArtifactConversationInput(ApiModel):
    # The device's conversations keep their ids, so what they made stays linked to them.
    id: str | None = Field(default=None, min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_-]+$")
    title: str | None = Field(default=None, min_length=1, max_length=160)
    scope: OutputScope | None = None


class UpdateArtifactConversationInput(ApiModel):
    title: str | None = Field(default=None, min_length=1, max_length=160)
    scope: OutputScope | None = None
    target_lineage_id: str | None = Field(default=None, min_length=1, max_length=80)
    archived: bool | None = None


class ArtifactSpecInput(ApiModel):
    use: str | None = Field(default=None, max_length=300)
    length: str | None = Field(default=None, max_length=300)
    output_type: str | None = Field(default=None, max_length=300)


class EditArtifactBriefInput(ApiModel):
    """What the user typed in the Brief panel. Left out leaves a field alone, empty text clears
    it, and a list is the whole new list. What they set is marked as theirs."""

    goal: str | None = Field(default=None, max_length=300)
    audience: str | None = Field(default=None, max_length=300)
    constraints: list[str] | None = Field(default=None, max_length=8)
    open: list[str] | None = Field(default=None, max_length=8)
    spec: ArtifactSpecInput | None = None
    emphasize: PlanLines = Field(default_factory=list)
    avoid: PlanLines = Field(default_factory=list)

    @field_validator("constraints", "open")
    @classmethod
    def short_lines(cls, lines: list[str] | None) -> list[str] | None:
        if lines is not None and any(len(line) > 300 for line in lines):
            raise ValueError("A line is at most 300 characters")
        return lines

    @model_validator(mode="after")
    def unique_preferences(self) -> "EditArtifactBriefInput":
        _unique_preference_ids(self.emphasize, self.avoid)
        return self


class ArtifactFocusInput(ApiModel):
    """What the user points at: a part (counted from 1, as the map shows it), selected text in
    it, or only the part that is on screen (``selected`` false)."""

    section: int | None = Field(default=None, ge=1, le=1000)
    quote: str = Field(default="", max_length=4000)
    selected: bool = True


class OutlineRebuildInput(ApiModel):
    artifact_id: str = Field(min_length=1, max_length=80)
    outline: list[OutlineItem] = Field(min_length=1, max_length=MAX_OUTPUT_PARTS)


ARTIFACT_TURN_FIELDS = {"build", "rebuild", "model", "effort", "web", "targetLineageId"}


class SavedArtifactTurnInput(ApiModel):
    """One message of the user to the agent. ``answer`` replies to its question, ``start`` is
    "just start" (no more questions), ``continue`` picks up a paused turn."""

    client_request_id: str = Field(min_length=8, max_length=128)
    kind: Literal["message", "answer", "start", "continue", "rebuild", "build"] = "message"
    text: str = Field(default="", max_length=20_000)
    focus: ArtifactFocusInput | None = None
    model: str | None = Field(default=None, max_length=200)
    effort: Effort | None = None
    web: bool = False
    rebuild: OutlineRebuildInput | None = None
    build: BuildTurnInput | None = None
    target_lineage_id: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def needs_words(self) -> "SavedArtifactTurnInput":
        self.text = self.text.strip()
        if (self.kind == "rebuild") != (self.rebuild is not None):
            raise ValueError("An outline rebuild needs the current artifact and its outline")
        if (self.kind == "build") != (self.build is not None):
            raise ValueError("A build turn needs an output type and build options")
        if self.build is not None:
            label = OUTPUT_TYPES[self.build.type].label
            self.text = self.text or self.build.focus or f"Build {label}"
        if self.rebuild is not None:
            self.text = self.text or "Rebuild with the updated outline"
        if not self.text:
            if self.kind in ("message", "answer"):
                raise ValueError("Write a message")
            self.text = "Just start" if self.kind == "start" else "Continue"
        return self

    def request_fields(self) -> dict:
        fields = {}
        operation = "build" if self.build is not None else "rebuild" if self.rebuild else None
        if operation:
            fields = self.model_dump(
                mode="json", by_alias=True, include={operation, "model", "effort", "web"},
            )
        if self.target_lineage_id:
            fields["targetLineageId"] = self.target_lineage_id
        return fields


class _CreationTurnInput(PlanMutation):
    client_request_id: str = Field(min_length=8, max_length=128)
    plan_id: PlanRowId

    def request_fields(self) -> dict:
        return self.model_dump(
            mode="json", by_alias=True, exclude_unset=True,
            exclude={"kind", "client_request_id", "text"},
        )


PlanRevision = Annotated[str, Field(pattern=r"^p[0-9]+-[a-f0-9]{64}$")]


class InitialPlanTurnInput(_CreationTurnInput):
    kind: Literal["plan"]
    setup: PlanSetupInput
    initial_outline: PlanOutlineInput = Field(default_factory=list)

    @model_validator(mode="after")
    def check_outline(self) -> "InitialPlanTurnInput":
        if "initial_outline" not in self.model_fields_set:
            return self
        item = OUTPUT_TYPES[self.setup.type]
        if not item.capabilities.outline:
            raise ValueError(f"{item.label} uses coverage topics")
        if error := item.part_count_error(len(self.initial_outline)):
            raise ValueError(error)
        for position, row in enumerate(self.initial_outline):
            if error := item.capabilities.outline_layout_error(row.layout, position):
                raise ValueError(f"{row.id} layout: {error}")
        return self


class RevisePlanTurnInput(_CreationTurnInput):
    kind: Literal["plan"]
    plan_revision: PlanRevision
    text: Annotated[str, Field(max_length=20_000), AfterValidator(str.strip)] = ""


class AnswerPlanTurnInput(_CreationTurnInput):
    kind: Literal["answer"]
    plan_revision: PlanRevision
    question_message_id: PlanRowId
    answer: PlanAnswerInput


class ApprovePlanTurnInput(_CreationTurnInput):
    kind: Literal["approve"]
    plan_revision: PlanRevision


_CREATION_TURN_MARKERS = {
    "planId", "plan_id", "planRevision", "plan_revision", "setup", "answer",
    "questionMessageId", "question_message_id", "initialOutline", "initial_outline",
}


def _artifact_turn_branch(value: Any) -> str | None:
    if isinstance(value, dict):
        kind = value.get("kind", "message")
        if kind == "plan":
            return "setup" if "setup" in value else "plan"
        if kind == "approve":
            return "approve"
        if _CREATION_TURN_MARKERS.intersection(value):
            return "answer" if kind == "answer" else None
        return "saved"
    if isinstance(value, InitialPlanTurnInput):
        return "setup"
    if isinstance(value, _CreationTurnInput):
        return value.kind
    if isinstance(value, SavedArtifactTurnInput):
        return "saved"
    return None


ArtifactTurnBranch = Annotated[
    Annotated[SavedArtifactTurnInput, Tag("saved")]
    | Annotated[InitialPlanTurnInput, Tag("setup")]
    | Annotated[RevisePlanTurnInput, Tag("plan")]
    | Annotated[AnswerPlanTurnInput, Tag("answer")]
    | Annotated[ApprovePlanTurnInput, Tag("approve")],
    Discriminator(_artifact_turn_branch),
]


class ArtifactTurnInput(RootModel[ArtifactTurnBranch]):
    """One request envelope. Use ``root`` to dispatch the validated operation."""

    def __getattr__(self, name: str) -> Any:
        # Saved-work routes and their compatibility build adapter still access the old fields.
        branch = self.__dict__.get("root")
        if branch is not None and name in type(branch).model_fields:
            return getattr(branch, name)
        return super().__getattr__(name)

    def request_fields(self) -> dict:
        return self.root.request_fields()


class ArtifactChangeOut(ApiModel):
    """One thing a saved version changed. ``position`` is in the new version (none for a part
    that was removed), ``was`` in the one before (none for a new part)."""

    position: int | None = None
    was: int | None = None
    heading: str
    what: Literal["added", "rewritten", "edited", "deleted", "moved"]
    note: str = ""


class ArtifactQuestionOut(ApiModel):
    text: str
    options: list[str] = Field(default_factory=list)


class ArtifactTurnOut(ApiModel):
    """How a turn ended: it asked, answered, saved a version, replied, or paused."""

    outcome: Literal["asked", "answered", "saved", "replied", "paused", "planned"]
    reply: str
    question: ArtifactQuestionOut | None = None
    artifact: ArtifactOut | None = None
    changes: list[ArtifactChangeOut] = Field(default_factory=list)
    message: ArtifactMessageOut | None
    plan: WorkPlanOut | None = Field(default=None, exclude_if=lambda value: value is None)
    edit_version: int | None = Field(default=None, exclude_if=lambda value: value is None)


class ImportedArtifactTurn(ApiModel):
    """One turn of a conversation the device kept: what was asked and how it ended."""

    id: str | None = Field(default=None, min_length=1, max_length=120)
    # Generous: a turn that failed for being too long is still a turn to keep.
    instruction: str = Field(max_length=20_000)
    status: Literal["running", "saved", "failed", "stopped", "interrupted"]
    artifact_id: str | None = Field(default=None, max_length=80)
    created_at: str | None = Field(default=None, max_length=40)
    error: str | None = Field(default=None, max_length=20_000)


class ImportedArtifactConversation(ApiModel):
    id: str = Field(min_length=1, max_length=80)
    title: str | None = Field(default=None, max_length=160)
    # Read leniently: a selection that no longer holds together becomes the whole library.
    scope: dict[str, object] | None = None
    created_at: str | None = Field(default=None, max_length=40)
    turns: list[ImportedArtifactTurn] = Field(default_factory=list, max_length=500)


class ImportArtifactConversationsInput(ApiModel):
    conversations: list[ImportedArtifactConversation] = Field(max_length=500)


class KnowledgeSearchResultOut(ApiModel):
    id: str
    knowledge_base_id: str | None
    kind: Literal["knowledge_unit", "source", "session", "note"]
    title: str
    snippet: str
    meta: str
    updated_at: str
    source_session_id: str | None = None
    source_message_id: str | None = None


HomeRowKind = Literal["chat", "output", "capture", "key_result", "library", "saved_answer"]
HomeFacet = Literal["library", "source", "note", "chat", "output", "key_result", "saved_answer"]
HomeSearchKind = Literal["all", HomeFacet]


class HomeLibraryRefOut(ApiModel):
    id: str
    title: str


class HomeChatTargetOut(ApiModel):
    kind: Literal["home_chat"] = "home_chat"
    session_id: str
    message_id: str | None = None


class HomeLibraryChatTargetOut(ApiModel):
    kind: Literal["library_chat"] = "library_chat"
    library_id: str
    session_id: str
    answer_id: str | None = None


class HomeOutputTargetOut(ApiModel):
    kind: Literal["output"] = "output"
    library_id: str
    conversation_id: str | None = None
    type_id: str | None = None
    lineage_id: str | None = None
    artifact_id: str | None = None
    plan_id: str | None = None


class HomeItemTargetOut(ApiModel):
    kind: Literal["item"] = "item"
    item_type: Literal["source", "note"]
    id: str


class HomeKeyResultTargetOut(ApiModel):
    kind: Literal["key_result"] = "key_result"
    library_id: str
    result_id: str


class HomeLibraryTargetOut(ApiModel):
    kind: Literal["library"] = "library"
    library_id: str


class HomeSavedAnswerTargetOut(ApiModel):
    kind: Literal["saved_answer"] = "saved_answer"
    library_id: str
    unit_id: str
    session_id: str | None = None
    answer_id: str | None = None


HomeTargetOut = Annotated[
    HomeChatTargetOut | HomeLibraryChatTargetOut | HomeOutputTargetOut | HomeItemTargetOut
    | HomeKeyResultTargetOut | HomeLibraryTargetOut | HomeSavedAnswerTargetOut,
    Field(discriminator="kind"),
]


class HomeRowOut(ApiModel):
    kind: HomeRowKind
    id: str
    title: str
    preview: str
    preview_kind: Literal["summary", "excerpt", "status"]
    at: str
    libraries: list[HomeLibraryRefOut]
    detail: str
    state: str | None = None
    source_kind: SourceKind | None = None
    meta: str | None = None
    target: HomeTargetOut


class HomeInboxSummaryOut(ApiModel):
    unfiled: int = 0
    needs_review: int = 0
    total: int = 0
    latest_title: str | None = None


class HomeSectionIssueOut(ApiModel):
    section: Literal["chats", "outputs", "captures", "key_results", "inbox", "feeds"]
    message: str


class HomeSummaryOut(ApiModel):
    workspace_id: str
    as_of: str
    chats: list[HomeRowOut]
    outputs: list[HomeRowOut]
    captures: list[HomeRowOut]
    key_results: list[HomeRowOut]
    inbox: HomeInboxSummaryOut
    issues: list[HomeSectionIssueOut]
    feeds_unread: int = 0
    feeds_subscribed: int = 0


class HomeMatchSegmentOut(ApiModel):
    text: str
    match: bool


class HomeSearchMatchOut(ApiModel):
    field: Literal["title", "body", "passage", "summary", "plan", "sentence"]
    method: Literal["exact", "keyword", "semantic", "hybrid"]
    locator: str | None
    segments: list[HomeMatchSegmentOut]


class HomeSearchHitOut(ApiModel):
    row: HomeRowOut
    match: HomeSearchMatchOut


class HomeSearchResponseOut(ApiModel):
    query: str
    items: list[HomeSearchHitOut]
    has_more: bool
    index_state: Literal["ready", "indexing", "lexical_only"]
    counts_by_kind: dict[HomeFacet, int]


FeedAdapterKind = Literal[
    "rss_atom", "page_links", "sitemap", "rsshub", "arxiv", "pubmed", "web_watch",
    "europe_pmc", "openalex", "sec_edgar", "google_news", "trending",
]
FeedPreviewAdapterKind = Literal["auto", FeedAdapterKind]
FeedCategory = Literal["articles", "news", "papers", "trending", "media", "discussions", "releases"]
FeedItemState = Literal["unread", "read", "dismissed"]
FeedTargetLanguage = Literal["zh", "en"]
FeedDisplayMode = Literal["original", "bilingual", "translated"]
FeedViewMode = Literal["magazine", "split"]
FeedRetryKind = Literal["publisher", "automatic"]
FeedHeatKind = Literal["points", "comments", "replies", "upvotes", "searches", "views"]
FeedDepth = Literal["unknown", "link", "snippet", "summary", "abstract", "body", "record"]
FeedReaderCapability = Literal["none", "web", "arxiv_html", "pmc_jats"]
FeedReaderPolicy = Literal["manual", "on_open"]
FeedDomain = Literal["medicine", "research_ai", "finance_macro", "chinese_finance_tech", "trending"]
FeedAuthority = Literal["primary", "journal", "index", "newsroom"]
FeedRunMark = Literal["strong", "em", "code", "sub", "sup"]


class FeedInlineLinkOut(ApiModel):
    text: str
    url: str


class FeedInlineRunOut(ApiModel):
    """Half-open Unicode code point offsets in the containing text or list item."""

    start: int = Field(ge=0)
    end: int = Field(ge=0)
    marks: list[FeedRunMark] = Field(default_factory=list)
    href: str | None = None


class FeedContentBlockOut(ApiModel):
    kind: Literal["heading", "paragraph", "quote", "list", "code", "image", "table"]
    text: str = ""
    level: int | None = None
    items: list[str] = Field(default_factory=list)
    ordered: bool = False
    runs: list[FeedInlineRunOut] = Field(default_factory=list)
    item_runs: list[list[FeedInlineRunOut]] = Field(default_factory=list)
    caption: str | None = None
    headers: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)
    url: str | None = None
    alt: str | None = None
    links: list[FeedInlineLinkOut] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_run_offsets(self) -> "FeedContentBlockOut":
        if len(self.item_runs) > len(self.items):
            raise ValueError("Inline runs must refer to an existing list item")
        for value, runs in [(self.text, self.runs), *zip(self.items, self.item_runs, strict=False)]:
            previous_end = 0
            for run in runs:
                if not previous_end <= run.start < run.end <= len(value):
                    raise ValueError("Inline runs must be ordered, disjoint and within their text")
                previous_end = run.end
        return self


class FeedTranslatedBlockOut(ApiModel):
    index: int = Field(ge=0)
    text: str | None = None
    items: list[str] | None = None
    caption: str | None = None
    headers: list[str] | None = None
    rows: list[list[str]] | None = None


class FeedTranslationOut(ApiModel):
    item_id: str
    source_digest: str | None = None
    scope: Literal["card", "article"]
    target_language: FeedTargetLanguage
    source_language: FeedLanguage | None = None
    title: str | None = None
    summary: str | None = None
    blocks: list[FeedTranslatedBlockOut] = Field(default_factory=list)
    model: str
    truncated: bool = False
    cached: bool = False
    created_at: datetime


class FeedCardTranslationBatchInput(ApiModel):
    item_ids: list[str] = Field(min_length=1, max_length=40)
    target_language: FeedTargetLanguage
    expected_digests: dict[str, str] = Field(default_factory=dict)


class FeedCardTranslationBatchOut(ApiModel):
    translations: list[FeedTranslationOut] = Field(default_factory=list)
    skipped_ids: list[str] = Field(default_factory=list)


class FeedArticleTranslationInput(ApiModel):
    source: Literal["feed", "reader"] = "feed"
    target_language: FeedTargetLanguage
    expected_version: str | None = None
    expected_content_digest: str | None = None


class FeedPreferencesOut(ApiModel):
    reading_language: FeedTargetLanguage | None = None
    display_mode: FeedDisplayMode = "original"
    view_mode: FeedViewMode = "magazine"


class FeedPreferencesInput(ApiModel):
    reading_language: FeedTargetLanguage | None = None
    display_mode: FeedDisplayMode | None = None
    view_mode: FeedViewMode | None = None
    clear_reading_language: bool = False


class FeedGroupOut(ApiModel):
    id: str
    name: str
    position: int = 0
    knowledge_base_id: str | None = None
    library_title: str | None = None
    focus: str | None = None
    subscription_count: int = 0
    unread_count: int = 0
    error_count: int = 0
    created_at: datetime


class FeedGroupCreateInput(ApiModel):
    name: str
    knowledge_base_id: str | None = Field(default=None, max_length=160)
    focus: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def check_name(self) -> "FeedGroupCreateInput":
        trimmed = self.name.strip()
        if not 1 <= len(trimmed) <= 80:
            raise ValueError("Enter a group name between 1 and 80 characters.")
        self.name = trimmed
        if self.focus is not None:
            self.focus = self.focus.strip() or None
        return self


class FeedGroupUpdateInput(ApiModel):
    name: str | None = None
    position: int | None = Field(default=None, ge=0)
    knowledge_base_id: str | None = Field(default=None, max_length=160)
    clear_knowledge_base: bool = False
    focus: str | None = Field(default=None, max_length=500)
    clear_focus: bool = False

    @model_validator(mode="after")
    def check_fields(self) -> "FeedGroupUpdateInput":
        if self.name is not None:
            trimmed = self.name.strip()
            if not 1 <= len(trimmed) <= 80:
                raise ValueError("Enter a group name between 1 and 80 characters.")
            self.name = trimmed
        if self.clear_knowledge_base and self.knowledge_base_id is not None:
            raise ValueError("Choose a library or clear it.")
        if self.clear_focus and self.focus is not None:
            raise ValueError("Enter a focus note or clear it.")
        if self.focus is not None:
            self.focus = self.focus.strip() or None
        return self


class FeedTrendingOut(ApiModel):
    rank: int | None = None
    heat_label: str | None = None
    heat_value: int | float | None = None
    heat_kind: FeedHeatKind | None = None
    discussion_url: str | None = None
    related_links: list[FeedInlineLinkOut] = Field(default_factory=list, max_length=4)


class FeedCatalogEntryOut(ApiModel):
    id: str
    domain: FeedDomain
    authority: FeedAuthority
    category: FeedCategory
    language: FeedLanguage
    title: str
    title_zh: str
    publisher: str
    description: str
    description_zh: str
    reason: str
    expected_depth: FeedDepth = "summary"
    adapter: FeedAdapterKind
    config: dict[str, Any]
    requires_bridge: bool = False
    verified_at: str | None = None
    refresh_interval_minutes: int = 240


class FeedCatalogOut(ApiModel):
    entries: list[FeedCatalogEntryOut] = Field(default_factory=list)
    bridge_configured: bool = False


class FeedMediaOut(ApiModel):
    kind: Literal["audio", "video"]
    url: str
    mime_type: str | None = None
    duration_seconds: int | None = None
    title: str | None = None


class FeedLibraryMatchOut(ApiModel):
    source_id: str
    knowledge_base_id: str | None = None
    library_title: str | None = None
    in_inbox: bool


class FeedPreviewInput(ApiModel):
    adapter: FeedPreviewAdapterKind = "auto"
    config: dict[str, Any]
    include_common_paths: bool = True
    allow_bridge_radar: bool = False


class FeedSubscriptionInput(ApiModel):
    adapter: FeedAdapterKind
    config: dict[str, Any]
    catalog_id: str | None = Field(default=None, max_length=120)
    domain: FeedDomain | None = None
    group_id: str | None = Field(default=None, max_length=40)
    create_group: FeedGroupCreateInput | None = None
    reader_policy: FeedReaderPolicy = "manual"
    title: str | None = None
    category: FeedCategory | None = None
    knowledge_base_id: str | None = Field(default=None, max_length=160)
    refresh_interval_minutes: int = Field(default=240, ge=0)

    @model_validator(mode="after")
    def check_group(self) -> "FeedSubscriptionInput":
        if self.group_id is not None and self.create_group is not None:
            raise ValueError("Choose either an existing group or a new group, not both.")
        return self


class FeedSubscriptionUpdateInput(ApiModel):
    title: str | None = None
    reader_policy: FeedReaderPolicy | None = None
    category: FeedCategory | None = None
    group_id: str | None = Field(default=None, max_length=40)
    clear_group: bool = False
    knowledge_base_id: str | None = Field(default=None, max_length=160)
    clear_knowledge_base: bool = False
    config: dict[str, Any] | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    confirm_replace: bool = False
    refresh_interval_minutes: int | None = Field(default=None, ge=0)
    enabled: bool | None = None


class FeedSubscriptionOut(ApiModel):
    id: str
    adapter: FeedAdapterKind
    category: FeedCategory = "articles"
    catalog_id: str | None = None
    domain: FeedDomain | None = None
    group_id: str | None = None
    group_name: str | None = None
    language: FeedLanguage | None = None
    reader_policy: FeedReaderPolicy = "manual"
    title: str
    config: dict[str, Any]
    site_url: str | None = None
    final_url: str | None = None
    knowledge_base_id: str | None = None
    library_title: str | None = None
    refresh_interval_minutes: int
    last_fetched_at: datetime | None = None
    retry_after: datetime | None = None
    retry_kind: FeedRetryKind | None = None
    edit_version: int = 0
    last_status: Literal["idle", "ok", "error"]
    last_error: str | None = None
    skipped_entries_count: int = 0
    unread_count: int = 0
    enabled: bool
    created_at: datetime
    updated_at: datetime


class FeedDiscoveredLinkOut(ApiModel):
    title: str
    url: str
    media_type: str
    adapter: FeedAdapterKind = "rss_atom"
    category: FeedCategory | None = None
    method: str | None = None
    note: str | None = None
    bridge_origin: str | None = None


class FeedPreviewEntryOut(ApiModel):
    title: str
    url: str
    language: FeedLanguage | None = None
    depth: FeedDepth = "unknown"
    authors: list[str] = Field(default_factory=list)
    venue: str | None = None
    summary: str
    published_at: datetime | None = None
    published_text: str | None = None
    identifiers: list[str] = Field(default_factory=list)
    media: list[FeedMediaOut] = Field(default_factory=list)
    reading_minutes: int | None = None
    trending: FeedTrendingOut | None = None


class FeedPreviewOut(ApiModel):
    adapter: FeedAdapterKind
    suggested_title: str
    suggested_category: FeedCategory = "articles"
    discovery_method: str | None = None
    warning: str | None = None
    site_url: str | None = None
    final_url: str | None = None
    resolved_config: dict[str, Any]
    discovered_feeds: list[FeedDiscoveredLinkOut] = Field(default_factory=list)
    entries: list[FeedPreviewEntryOut] = Field(default_factory=list)
    skipped_count: int = 0


class FeedItemSourceOut(ApiModel):
    subscription_id: str
    title: str
    adapter: FeedAdapterKind
    category: FeedCategory = "articles"
    knowledge_base_id: str | None = None


class FeedItemOut(FeedPreviewEntryOut):
    id: str
    canonical_url: str
    host: str
    pdf_url: str | None = None
    first_seen_at: datetime
    state: FeedItemState
    bookmarked: bool
    version_digest: str
    subscription_ids: list[str]
    sources: list[FeedItemSourceOut]
    categories: list[FeedCategory] = Field(default_factory=list)
    blocks: list[FeedContentBlockOut] = Field(default_factory=list)
    images: list[FeedContentBlockOut] = Field(default_factory=list)
    has_reader_cache: bool = False
    reader_capability: FeedReaderCapability = "none"
    auto_reader_eligible: bool = False
    auto_reader_subscription_id: str | None = None
    translation: FeedTranslationOut | None = None
    library_matches: list[FeedLibraryMatchOut] = Field(default_factory=list)
    confirmed_language: FeedLanguage | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class FeedCountsOut(ApiModel):
    unread: int
    saved: int
    all: int
    by_category: dict[FeedCategory, int] = Field(default_factory=dict)


class FeedItemsPageOut(ApiModel):
    items: list[FeedItemOut]
    next_cursor: str | None = None
    counts: FeedCountsOut
    has_model: bool = False


class FeedRefreshResultOut(ApiModel):
    subscription_id: str
    title: str
    status: Literal["ok", "unchanged", "waiting", "error"]
    added: int
    new_unread: int = 0
    error: str | None = None
    retry_after: datetime | None = None
    retry_kind: FeedRetryKind | None = None


class FeedRefreshOut(ApiModel):
    refreshed: int
    added: int
    new_unread: int = 0
    updated: int
    unchanged: int
    failed: int
    results: list[FeedRefreshResultOut]


class FeedReaderInput(ApiModel):
    expected_version: str | None = None
    mode: Literal["manual", "cache_only", "on_open"] = "manual"
    subscription_id: str | None = None


class FeedReaderOut(ApiModel):
    item_id: str
    content_digest: str | None = None
    source_kind: Literal["web", "arxiv_html", "pmc_jats"] = "web"
    language: FeedLanguage | None = None
    confirmed_language: FeedLanguage | None = None
    url: str
    final_url: str
    host: str
    title: str
    byline: str | None = None
    blocks: list[FeedContentBlockOut] = Field(default_factory=list)
    images: list[FeedContentBlockOut] = Field(default_factory=list)
    truncated: bool = False
    cached: bool = False
    word_count: int = 0
    reading_minutes: int = 1


class FeedItemStateInput(ApiModel):
    item_ids: list[str] = Field(min_length=1)
    state: FeedItemState | None = None
    bookmarked: bool | None = None


class FeedItemImportInput(ApiModel):
    knowledge_base_id: str | None = Field(default=None, max_length=160)
    expected_version: str | None = None


class FeedItemImportOut(ApiModel):
    item_id: str
    source_id: str
    knowledge_base_id: str | None = None
    status: Literal["imported", "filed", "existing"]
    note: str | None = None


class FeedItemsAskInput(ApiModel):
    item_ids: list[str] = Field(min_length=1, max_length=10)
    knowledge_base_id: str | None = Field(default=None, max_length=160)
    subscription_id: str | None = Field(default=None, max_length=40)
    group_id: str | None = Field(default=None, max_length=40)
    mode: Literal["summarize", "investigate"] = "summarize"
    prompt: str | None = None
    expected_versions: dict[str, str] | None = None
    from_brief: bool = False


class FeedItemsAskOut(ApiModel):
    knowledge_base_id: str | None = None
    prompt: str
    source_ids: list[str]
    urls: list[str]
    feed_context: str | None = None


class FeedOpmlImportInput(ApiModel):
    xml: str
    knowledge_base_id: str | None = Field(default=None, max_length=160)
    refresh_interval_minutes: StrictInt = Field(default=0, ge=0, le=(1 << 53) - 1)


class FeedOpmlImportOut(ApiModel):
    added: int
    existing: int
    skipped: int
    errors: list[str]


FeedImportFormat = Literal["gunther.feeds.pack", "opml"]


class FeedImportPreviewInput(ApiModel):
    content: str
    knowledge_base_id: str | None = Field(default=None, max_length=160)


class FeedImportCommitInput(ApiModel):
    content: str
    selected_indices: list[StrictInt] | None = Field(default=None, max_length=200)
    knowledge_base_id: str | None = Field(default=None, max_length=160)
    bridge_revision: str | None = Field(default=None, max_length=128)


class FeedImportGroupOut(ApiModel):
    name: str
    focus: str | None = None
    status: Literal["new", "existing"]
    existing_has_focus: bool = False
    existing_focus: str | None = None


class FeedImportItemOut(ApiModel):
    index: int
    adapter: str
    title: str
    group: str | None = None
    category: str | None = None
    domain: str | None = None
    catalog_id: str | None = None
    reader_policy: FeedReaderPolicy = "manual"
    refresh_interval_minutes: int = 240
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)
    status: Literal["add", "added", "existing", "invalid"]
    reason: str | None = None
    notice: str | None = None
    needs_bridge: bool = False
    duplicate_of_index: int | None = None


class FeedImportPreviewOut(ApiModel):
    format: FeedImportFormat
    groups: list[FeedImportGroupOut] = Field(default_factory=list)
    items: list[FeedImportItemOut] = Field(default_factory=list)
    add_count: int = 0
    existing_count: int = 0
    invalid_count: int = 0
    rsshub_configured: bool = False
    bridge_revision: str | None = None
    warnings: list[str] = Field(default_factory=list)


class FeedImportCommitOut(ApiModel):
    format: FeedImportFormat
    added: int = 0
    existing: int = 0
    skipped: int = 0
    groups_created: int = 0
    items: list[FeedImportItemOut] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class FeedBridgeSettingsOut(ApiModel):
    url: str = ""
    has_access_key: bool = False
    access_key_hint: str | None = None
    radar_enabled: bool = False


class FeedBridgeSettingsInput(ApiModel):
    url: str = ""
    access_key: str | None = None
    clear_access_key: bool = False
    radar_enabled: bool = False


class FeedBridgeTestOut(ApiModel):
    ok: bool
    message: str
    radar_available: bool = False


FeedSignalLevel = Literal["high", "normal", "low"]


class FeedGroupBriefInput(ApiModel):
    language: FeedTargetLanguage = "en"
    force: bool = False


class FeedBriefClusterOut(ApiModel):
    id: str
    headline: str = Field(max_length=160)
    summary: str = Field(max_length=600)
    why_it_matters: str = Field(max_length=300)
    item_ids: list[str] = Field(min_length=1, max_length=6)


class FeedBriefCitationOut(ApiModel):
    id: str
    title: str
    publisher: str | None = None
    url: str
    published_at: datetime | None = None
    version_digest: str | None = None


class FeedGroupBriefOut(ApiModel):
    group_id: str
    generated_at: datetime
    from_cache: bool = False
    model: str
    language: FeedTargetLanguage
    item_count: int = Field(ge=0)
    overview: str = Field(max_length=400)
    clusters: list[FeedBriefClusterOut] = Field(default_factory=list, max_length=5)
    citations: list[FeedBriefCitationOut] = Field(default_factory=list)


class FeedSetupPlanInput(ApiModel):
    goal: str = Field(min_length=3, max_length=1000)
    language: FeedTargetLanguage = "en"


class FeedSetupPlanItemOut(ApiModel):
    kind: Literal["catalog", "watch"]
    catalog_id: str | None = None
    adapter: FeedAdapterKind
    config: dict[str, Any]
    title: str
    category: FeedCategory
    reason: str = Field(max_length=220)
    already_followed: bool = False


class FeedSetupPlanOut(ApiModel):
    model: str
    group_name: str = Field(min_length=1, max_length=80)
    group_focus: str | None = Field(default=None, max_length=500)
    items: list[FeedSetupPlanItemOut] = Field(default_factory=list, max_length=10)


class FeedGroupTriageInput(ApiModel):
    item_ids: list[str] = Field(min_length=1, max_length=25)
    language: FeedTargetLanguage = "en"
    cached_only: bool = False


class FeedItemSignalOut(ApiModel):
    item_id: str
    signal: FeedSignalLevel
    reason: str = Field(default="", max_length=140)
    from_cache: bool = False


class FeedGroupTriageOut(ApiModel):
    group_id: str
    model: str | None = None
    scored_at: datetime | None = None
    scores: list[FeedItemSignalOut] = Field(default_factory=list)


class ToolRuntimeStatusOut(ApiModel):
    available: bool
    runner_path: str | None = None
    runner_available: bool
    uv_path: str | None = None
    python_path: str | None = None
    runtime_dir: str
    starter_ready: bool
    starter_packages: list[str]
    containment_mode: str
    containment_ok: bool
    detail: str = ""
    disk_bytes: int = 0


class ToolDeliverableOut(ApiModel):
    artifact_id: str | None = None
    run_id: str
    name: str
    media_type: str
    size_bytes: int
    sha256: str
    download_url: str
    preview: dict[str, object] | None = None


class ToolRunOut(ApiModel):
    id: str
    session_id: str | None = None
    message_id: str | None = None
    knowledge_base_id: str | None = None
    tool_name: str
    origin_kind: Literal["python", "web", "folder", "command", "mcp", "organize", "save"]
    status: Literal["running", "paused", "completed", "failed", "stopped", "uncertain"]
    input_manifest: list[dict[str, object]] = Field(default_factory=list)
    code_text: str | None = None
    code_hash: str | None = None
    lock_hash: str | None = None
    args: dict[str, object] = Field(default_factory=dict)
    receipt: dict[str, object] = Field(default_factory=dict)
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    output_manifest: list[dict[str, object]] = Field(default_factory=list)
    wall_ms: int = 0
    parent_run_id: str | None = None
    created_at: datetime
    finished_at: datetime | None = None


ToolApprovalKind = Literal[
    "packages", "packages_lookup", "save_library", "export_folder", "web_url", "web_search",
    "command", "mcp_call", "organize",
]


class ToolApprovalOut(ApiModel):
    id: str
    session_id: str | None = None
    knowledge_base_id: str | None = None
    run_id: str | None = None
    kind: ToolApprovalKind
    status: Literal["pending", "approved", "rejected", "expired", "consumed"]
    title: str
    summary: str
    payload: dict[str, object]
    payload_digest: str
    batch_id: str | None = None
    created_at: datetime
    resolved_at: datetime | None = None


class ToolApprovalDecisionInput(ApiModel):
    decision: Literal["approve", "reject"]
    approved_queries: list[str] | None = None
    expected_digest: str = Field(min_length=64, max_length=64)
    switch_to_auto: bool = False


class ReproduceResultOut(ApiModel):
    status: Literal["reproduced", "differs"]
    diffs: list[dict[str, object]] = Field(default_factory=list)
    new_run_id: str


class AuthorizedFolderInput(ApiModel):
    alias: str = Field(min_length=1, max_length=160)
    root_path: str = Field(min_length=1)
    read_only: bool = True


class AuthorizedFolderOut(AuthorizedFolderInput):
    id: str
    created_at: datetime


class RegisteredCommandInput(ApiModel):
    name: str = Field(min_length=1, max_length=160)
    description: str = ""
    executable_path: str = Field(min_length=1)
    argv_template: list[dict[str, object]] = Field(default_factory=list)
    allow_write_export: bool = False


class RegisteredCommandOut(RegisteredCommandInput):
    id: str
    executable_sha256: str
    created_at: datetime


class McpServerInput(ApiModel):
    id: str | None = None
    name: str = Field(min_length=1, max_length=160)
    transport: Literal["stdio", "http"]
    command: list[str] = Field(default_factory=list)
    url: str | None = None
    env_keys: list[str] = Field(default_factory=list)
    auth_mode: str = "none"
    enabled: bool = False
    policy: dict[str, object] = Field(default_factory=dict)


class McpServerOut(McpServerInput):
    id: str
    pinned_schema_digest: str | None = None
    last_checked_at: datetime | None = None
    created_at: datetime


class McpTestOut(ApiModel):
    ok: bool
    tools: list[dict[str, object]] = Field(default_factory=list)
    schema_digest: str | None = None
    schema_drifted: bool = False
    detail: str = ""


class CustomSkillOut(ApiModel):
    command: str
    title: str
    description: str
    budgets: list[str] = Field(default_factory=list)
    reach: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    custom: bool = False
    error: str | None = None


class MediaTicketOut(ApiModel):
    ticket: str
    expires_at: datetime
