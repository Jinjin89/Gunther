"""The transcription providers someone has set up, their models, and which model does which job.

A *provider* is one transcription connection: a name, an address, a key, and the
models chosen from it. A *job* picks one model, and whether it works live:

- recording: writes the words while a lecture is being recorded, in segments;
- dictation: writes the words when you speak into Ask.

Live suits a recording; a whole take sent at once reads better in Ask, so
dictation starts with live off.

This lives in the service settings file beside the language models (see
model_registry). Until someone saves providers, they are made from the older
``STT_*``, ``SENSEVOICE_*`` and ``QWEN_STT_*`` settings, so an existing setup
keeps working unchanged.
"""

from __future__ import annotations

import re
import secrets
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from gunther.config import Settings
from gunther.config_validation import clean_api_key, clean_http_url, clean_text, model_list
from gunther.model_profiles import provider_origin

# Leave room for padding and WAV headers under the providers' time and file limits.
# The default covers a two-minute window with a short tail and a 25 MiB upload.
DEFAULT_MAX_CLIP_MS = 150_000
DEFAULT_MAX_UPLOAD_BYTES = 25 * 1024 * 1024
DEEPSEEK_MAX_CLIP_MS = 115_000  # under 120 seconds
DEEPSEEK_MAX_UPLOAD_BYTES = 8 * 1024 * 1024
GLM_MAX_CLIP_MS = 28_000  # under 30 seconds


# The saved recording copy and live recognition stream are both mono 16 kHz PCM.
SPEECH_RATE = 16_000
HintMode = Literal["none", "prompt", "context", "hotwords"]


@dataclass(frozen=True)
class SpeechCapabilities:
    wire_format: str
    live_id: str | None
    upload_id: str | None
    live_protocol: str | None
    hint_mode: HintMode
    accepts_language: bool
    max_clip_ms: int
    max_upload_bytes: int

    required_sample_rate: int = SPEECH_RATE
    max_sentence_silence_ms: int | None = None
    multi_threshold_mode_enabled: bool = False
    allows_empty_400_silence: bool = False
    default_languages: tuple[str, ...] = ()

    @property
    def accepts_hints(self) -> bool:
        return self.hint_mode != "none"

    @property
    def audio_problem(self) -> str | None:
        if self.required_sample_rate == SPEECH_RATE:
            return None
        return (
            f"This model requires {self.required_sample_rate // 1000} kHz audio; "
            f"Gunther streams {SPEECH_RATE // 1000} kHz audio. "
            "Use paraformer-realtime-v2 instead."
        )

    @property
    def supports_live(self) -> bool:
        return self.live_id is not None

    @property
    def supports_upload(self) -> bool:
        return self.upload_id is not None

    @property
    def supports_recheck(self) -> bool:
        return self.supports_upload and self.accepts_hints


@dataclass(frozen=True)
class Preset:
    name: str
    base_url: str
    models: tuple[str, ...] = ()
    key_optional: bool = False
    note: str = ""
    wire_format: str = "openai_multipart"
    model_labels: dict[str, str] = field(default_factory=dict)
    shared_key_kind: str | None = None
    probe_missing_models: bool = False
    fixed_model: str | None = None
    hint_mode: HintMode = "prompt"
    accepts_language: bool = True
    max_clip_ms: int = DEFAULT_MAX_CLIP_MS
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES

    @property
    def accepts_api_key(self) -> bool:
        return self.wire_format != "sensevoice"


PRESETS: dict[str, Preset] = {
    "sensevoice": Preset(
        "SenseVoice",
        "http://127.0.0.1:8765",
        ("sensevoice-small",),
        key_optional=True,
        wire_format="sensevoice",
        hint_mode="none",
        accepts_language=False,
        note="Private: audio stays on this computer or your network.",
    ),
    "deepseek": Preset(
        "DeepSeek",
        "https://api.deepseek.com",
        ("deepseek-asr",),
        wire_format="deepseek_asr",
        fixed_model="deepseek-asr",  # This route takes only a file, without a model field.
        model_labels={"deepseek-asr": "DeepSeek ASR"},
        shared_key_kind="deepseek",
        hint_mode="none",
        accepts_language=False,
        max_clip_ms=DEEPSEEK_MAX_CLIP_MS,
        max_upload_bytes=DEEPSEEK_MAX_UPLOAD_BYTES,
        note="Transcribes short clips with automatic language detection.",
    ),
    "qwen": Preset(
        "Qwen",
        "https://maas.qianwenaiapi.com",
        ("paraformer-realtime-v2", "qwen-audio-3.1-asr-flash", "fun-asr-realtime"),
        wire_format="dashscope",
        hint_mode="context",
        model_labels={
            "paraformer-realtime-v2": "Paraformer v2",
            "qwen-audio-3.1-asr-flash": "Qwen-Audio 3.1 Flash",
            "fun-asr-realtime": "Fun-ASR",
        },
        shared_key_kind="qwen",
        accepts_language=False,
        note=(
            "Paraformer and Fun-ASR transcribe live. Choose Qwen-Audio to also listen "
            "again or transcribe a saved recording."
        ),
    ),
    "glm": Preset(
        "GLM",
        "https://open.bigmodel.cn/api/paas/v4",
        ("glm-asr-2512",),
        model_labels={"glm-asr-2512": "GLM-ASR 2512"},
        shared_key_kind="glm",
        hint_mode="hotwords",
        probe_missing_models=True,  # The chat model directory can omit speech models.
        accepts_language=False,
        max_clip_ms=GLM_MAX_CLIP_MS,
        note="Uses vocabulary hints and detects the language in clips of up to 28 seconds.",
    ),
    "openai": Preset(
        "OpenAI",
        "https://api.openai.com/v1",
        ("whisper-1", "gpt-4o-mini-transcribe"),
        shared_key_kind="openai",
    ),
    "compatible": Preset(
        "Other server",
        "http://127.0.0.1:8000/v1",
        key_optional=True,
        note="Groq, a Whisper you host, or any server with /audio/transcriptions.",
    ),
}


@dataclass(frozen=True)
class Role:
    id: str
    label: str
    description: str
    stream: bool


ROLES: tuple[Role, ...] = (
    Role(
        "recording",
        "Recording",
        "Long recordings kept on this computer."
        " Supports re-transcribing saved audio when using an upload model.",
        True,
    ),
    Role(
        "dictation",
        "Dictation & voice input",
        "Short spoken input for Ask, Search, and the global voice-input window.",
        False,
    ),
)
ROLE_BY_ID = {role.id: role for role in ROLES}
# Settings of the single transcription service that came before providers.
LEGACY_KEYS = (
    "stt_provider",
    "stt_base_url",
    "stt_api_key",
    "stt_model",
    "stt_language",
    "sensevoice_url",
    "sensevoice_segment_seconds",
    "qwen_stt_base_url",
    "qwen_stt_api_key",
    "qwen_stt_model",
)


class SpeechError(ValueError):
    """A provider or job that cannot be saved; the message says why."""


# DashScope's realtime families take language hints but no chat context or upload.
# The narrow-band Paraformer endpoint requires a different PCM rate.
_DASHSCOPE_LIVE_ONLY = {
    "paraformer-realtime-8k": ("paraformer", 8_000, ("zh", "en")),
    "paraformer-realtime": ("paraformer", SPEECH_RATE, ("zh", "en")),
    "fun-asr-realtime": ("fun_asr", SPEECH_RATE, ()),
}
LIVE_SUFFIX = "-streaming"
# Qwen-Audio documents 500 ms endpointing. Only v3 documents multi-threshold mode.
QWEN_MAX_SENTENCE_SILENCE_MS = 500
# The legacy 3.0 upload protocol represents silence with an empty HTTP 400 object.
_QWEN_AUDIO_VERSIONS = {
    "qwen-audio-3.0-": {"multi_threshold_mode_enabled": True, "allows_empty_400_silence": True},
    "qwen-audio-3.": {"multi_threshold_mode_enabled": True},
    "qwen-audio-": {},
}


def resolve_capabilities(kind: str, model: str) -> SpeechCapabilities:
    """Resolve saved ids, including either half of a Qwen-Audio upload/live pair."""

    preset = PRESETS[kind]
    caps = SpeechCapabilities(
        wire_format=preset.wire_format,
        live_id=None,
        upload_id=model,
        live_protocol=None,
        hint_mode=preset.hint_mode,
        accepts_language=preset.accepts_language,
        max_clip_ms=preset.max_clip_ms,
        max_upload_bytes=preset.max_upload_bytes,
    )
    if preset.wire_format != "dashscope":
        return caps
    for family, (protocol, rate, languages) in _DASHSCOPE_LIVE_ONLY.items():
        if model.startswith(family):
            return replace(
                caps,
                live_id=model,
                upload_id=None,
                live_protocol=protocol,
                hint_mode="none",
                accepts_language=True,
                required_sample_rate=rate,
                default_languages=languages,
            )
    base = model.removesuffix(LIVE_SUFFIX)
    pair = replace(caps, live_id=f"{base}{LIVE_SUFFIX}", upload_id=base)
    for family, options in _QWEN_AUDIO_VERSIONS.items():
        if base.startswith(family):
            return replace(
                pair,
                live_protocol="qwen_audio",
                max_sentence_silence_ms=QWEN_MAX_SENTENCE_SILENCE_MS,
                **options,
            )
    # Custom paired ids can be tested without assuming Qwen-Audio controls.
    return replace(pair, live_protocol="dashscope", hint_mode="none")


def is_duplex_stream(kind: str, model: str) -> bool:
    """Whether this exact id is one that only works over Qwen's live (duplex) socket."""

    return kind in PRESETS and resolve_capabilities(kind, model).live_id == model


def qwen_live_id(model: str) -> str:
    """The live id of a paired or live-only recogniser."""

    return resolve_capabilities("qwen", model).live_id or model


def qwen_upload_id(model: str) -> str:
    """Keep live-only ids intact so older callers can still recognise them as duplex."""

    return resolve_capabilities("qwen", model).upload_id or model


# Checking what is saved ---------------------------------------------------------


def clean_key(value: Any) -> str | None:
    return clean_api_key(value, SpeechError)


def model_problem(kind: str, model_id: str) -> str | None:
    preset = PRESETS[kind]
    if preset.fixed_model and model_id != preset.fixed_model:
        return f"{preset.name} only offers {preset.fixed_model}. You can change the display name."
    return resolve_capabilities(kind, model_id).audio_problem


def clean_model(
    item: Any, kind: str | None = None, *, restoring: bool = False
) -> dict[str, Any]:
    if isinstance(item, str):
        item = {"id": item}
    if not isinstance(item, dict):
        raise SpeechError("Each model needs an id.")
    model_id = clean_text(item.get("id"), SpeechError, "Model: enter an id.")
    if not model_id or len(model_id) > 200 or re.search(r"\s", model_id):
        raise SpeechError("Model: use the model's id, without spaces.")
    if kind and not restoring and (problem := model_problem(kind, model_id)):
        raise SpeechError(problem)
    label = clean_text(item.get("label"), SpeechError, "Model label: enter text.")[:60]
    if not label and kind:
        label = PRESETS[kind].model_labels.get(model_id, model_id)
    return {"id": model_id, "label": label or model_id}


def new_provider_id(kind: str, taken: set[str]) -> str:
    if kind not in taken:
        return kind
    while True:
        candidate = f"{kind}-{secrets.token_hex(2)}"
        if candidate not in taken:
            return candidate


def clean_provider(
    raw: dict[str, Any], existing_ids: set[str] | None = None, *, for_test: bool = False
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SpeechError("Each provider needs its own settings.")
    kind = clean_text(raw.get("kind"), SpeechError, "Choose a kind of provider.")
    if kind not in PRESETS:
        raise SpeechError("Choose a kind of provider.")
    preset = PRESETS[kind]
    # The settings reader supplies persisted ids and the collection being restored.
    # Preserve old selections for display and let resolve reject unusable audio formats.
    saved_id = clean_text(raw.get("id"), SpeechError, "Provider id: enter text.")
    from_disk = bool(saved_id and existing_ids is not None)
    provider_id = saved_id or new_provider_id(kind, existing_ids or set())
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", provider_id):
        raise SpeechError("A provider's id must be short, lowercase letters and digits.")
    models = [
        clean_model(item, kind, restoring=from_disk or for_test)
        for item in model_list(raw.get("models"), SpeechError)
    ]
    if preset.fixed_model and (not models or from_disk):
        # Older files could attach an arbitrary id to a file-only endpoint. Keep its label.
        label = models[0]["label"] if models else None
        models = [clean_model({"id": preset.fixed_model, "label": label}, kind)]
    ids = [model["id"] for model in models]
    if len(set(ids)) != len(ids):
        raise SpeechError("A model is listed twice.")
    if len(models) > 100:
        raise SpeechError("Choose at most 100 models per provider.")
    name = clean_text(raw.get("name"), SpeechError, "Provider name: enter text.")[:60]
    address = raw.get("baseUrl")
    if address in (None, ""):
        address = preset.base_url
    return {
        "id": provider_id,
        "name": name or preset.name,
        "kind": kind,
        "baseUrl": clean_http_url(address, "Address", SpeechError),
        "apiKey": clean_key(raw.get("apiKey")),
        "models": models,
    }


# User-owned vocabulary limits (mirrors relisten's 60-term ceiling).
MAX_VOCABULARY_TERMS = 60
MAX_TERM_CHARS = 80


def clean_vocabulary(raw: Any) -> list[str]:
    """Normalize, deduplicate and bound user-owned transcription vocabulary terms."""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[,，;；\n]+", raw)
    elif isinstance(raw, list):
        if any(not isinstance(item, str) for item in raw):
            raise SpeechError("Vocabulary: each term must be text.")
        parts = raw
    else:
        raise SpeechError("Vocabulary: enter a list of terms or text.")
    cleaned: list[str] = []
    seen: set[str] = set()
    for part in parts:
        term = unicodedata.normalize("NFC", part).strip()
        if not term:
            continue
        if len(term) > MAX_TERM_CHARS:
            raise SpeechError(
                f"Vocabulary: each term must be at most {MAX_TERM_CHARS} characters."
            )
        if term not in seen:
            seen.add(term)
            cleaned.append(term)
    if len(cleaned) > MAX_VOCABULARY_TERMS:
        raise SpeechError(f"Vocabulary: enter at most {MAX_VOCABULARY_TERMS} terms.")
    return cleaned


def clean_language(value: Any, label: str) -> str:
    text = clean_text(value, SpeechError, f"{label}: enter a language code.")
    if text and not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?", text):
        raise SpeechError(f"{label}: use a language code like en or zh, or leave it empty.")
    return text


def clean_roles(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    roles: dict[str, dict[str, Any]] = {}
    for role_id, choice in raw.items():
        role = ROLE_BY_ID.get(role_id)
        if role is None:
            raise SpeechError(f"Unknown job: {role_id}")
        if not isinstance(choice, dict):
            raise SpeechError(f"{role.label}: choose a model.")
        model = choice.get("model")
        if model is not None and (not isinstance(model, str) or "/" not in model):
            raise SpeechError(f"{role.label}: choose a model.")
        stream = choice.get("stream", role.stream)
        if not isinstance(stream, bool):
            raise SpeechError(f"{role.label}: live must be on or off.")
        disabled = choice.get("disabled", False)
        if not isinstance(disabled, bool):
            raise SpeechError(f"{role.label}: disabled must be true or false.")
        roles[role_id] = {
            "model": model,
            "disabled": disabled and model is None,
            "stream": stream,
            "language": clean_language(choice.get("language"), role.label),
        }
        if "check_again" in choice:
            if role_id != "recording" or not isinstance(choice["check_again"], bool):
                raise SpeechError(f"{role.label}: checking again must be on or off.")
            roles[role_id]["check_again"] = choice["check_again"]
    return roles


# What is in use ----------------------------------------------------------------


@dataclass(frozen=True)
class SharedKey:
    """A key saved under Models or Read aloud, bound to its provider's origin."""

    api_key: str = field(repr=False)
    # Where that key was set up; DashScope keys belong to one region's address.
    base_url: str | None = None
    area: str = "models"
    provider_id: str = ""
    provider_name: str = ""
    from_environment: bool = False

    @classmethod
    def from_provider(
        cls, provider: dict[str, Any], area: str, *, from_environment: bool = False
    ) -> SharedKey:
        return cls(
            provider["apiKey"], provider.get("baseUrl"), area,
            provider.get("id") or provider["kind"], provider.get("name") or provider["kind"],
            from_environment,
        )

    def source(self) -> dict[str, str]:
        return {
            "area": self.area,
            "providerId": self.provider_id,
            "providerName": self.provider_name,
        }


SharedKeys = Mapping[str, SharedKey | Sequence[SharedKey]]


def _candidates(saved: SharedKey | Sequence[SharedKey] | None) -> tuple[SharedKey, ...]:
    """Upgrade a single stored key to an ordered set of origin-bound candidates."""

    if isinstance(saved, SharedKey):
        return (saved,)
    return tuple(saved or ())


def matching_key(
    address: str, default_url: str, candidates: Sequence[SharedKey]
) -> SharedKey | None:
    origin = provider_origin(address)
    if origin is None:
        return None
    for candidate in candidates:
        if candidate.api_key and provider_origin(candidate.base_url or default_url) == origin:
            return candidate
    return None


def providers_from_environment(
    settings: Settings, shared: SharedKeys | None = None
) -> list[dict[str, Any]]:
    """Offer matching shared keys alongside legacy services without changing the active jobs."""

    shared = shared or {}
    providers = [
        {
            "id": "sensevoice",
            "name": PRESETS["sensevoice"].name,
            "kind": "sensevoice",
            "baseUrl": settings.sensevoice_url.rstrip("/"),
            "apiKey": None,
            "models": [clean_model("sensevoice-small")],
        }
    ]
    for kind, preset in PRESETS.items():
        if not preset.shared_key_kind:
            continue
        base_url, models, key = preset.base_url, preset.models, None
        if preset.wire_format == "dashscope":
            # Keep the legacy selection and follow a shared key's DashScope region.
            key = settings.qwen_stt_api_key
            candidates = _candidates(shared.get(preset.shared_key_kind))
            base_url = settings.qwen_stt_base_url
            if not key and candidates:
                source = matching_key(base_url, preset.base_url, candidates) or candidates[0]
                base_url = source.base_url or preset.base_url
            # Offer the socket models alongside the original selection on a shared key.
            models = (settings.qwen_stt_model,)
            if not key and candidates:
                models = tuple(dict.fromkeys((*models, *preset.models)))
        provider = {
            "id": kind,
            "name": preset.name,
            "kind": kind,
            "baseUrl": base_url.rstrip("/"),
            "apiKey": key,
            # A legacy selection with incompatible audio should still open in Settings.
            "models": [clean_model(model, kind, restoring=True) for model in models],
        }
        if key_for(provider, shared)[0]:
            providers.append(provider)
    if settings.stt_base_url:
        providers.append(
            {
                "id": "compatible",
                "name": PRESETS["compatible"].name,
                "kind": "compatible",
                "baseUrl": settings.stt_base_url.rstrip("/"),
                "apiKey": settings.stt_api_key,
                "models": [clean_model(settings.stt_model)],
            }
        )
    return providers


def default_roles(providers: list[dict[str, Any]], settings: Settings) -> dict[str, dict[str, Any]]:
    """Both jobs on the provider the older setting chose; recording live, dictation whole."""

    by_kind = {provider["kind"]: provider for provider in providers if provider["models"]}
    wanted = settings.stt_provider
    if wanted == "auto":
        wanted = "compatible" if "compatible" in by_kind else "sensevoice"
    provider = by_kind.get(wanted)
    ref = f"{provider['id']}/{provider['models'][0]['id']}" if provider else None
    return {
        role.id: {"model": ref, "stream": role.stream, "language": settings.stt_language}
        for role in ROLES
    }


@dataclass(frozen=True)
class Registry:
    providers: list[dict[str, Any]]
    roles: dict[str, dict[str, Any]]
    # Providers come from STT_* settings, not yet from the app.
    from_environment: bool
    # By kind: keys saved elsewhere that a provider without its own key uses.
    shared: SharedKeys = field(default_factory=dict)
    # User-owned words and names shared across transcription requests.
    vocabulary: tuple[str, ...] = ()


def effective(
    saved_providers: list | None,
    saved_roles: dict | None,
    settings: Settings,
    shared: SharedKeys | None = None,
    saved_vocabulary: list[str] | None = None,
) -> Registry:
    """What is in use: saved providers, or the environment's; saved jobs over defaults."""

    shared = {kind: _candidates(keys) for kind, keys in (shared or {}).items()}
    from_environment = saved_providers is None
    providers = (
        providers_from_environment(settings, shared) if from_environment else saved_providers
    )
    roles = default_roles(providers, settings)
    for role_id, choice in (saved_roles or {}).items():
        if role_id in roles:
            roles[role_id] = dict(choice)
    vocabulary = tuple(clean_vocabulary(saved_vocabulary))
    return Registry(providers, roles, from_environment, shared, vocabulary)


@dataclass(frozen=True)
class Choice:
    """The model a job uses now, and everything needed to call it."""

    kind: str
    provider: str
    base_url: str
    api_key: str | None
    model: str
    label: str
    stream: bool
    language: str
    capabilities: SpeechCapabilities | None = None

    @property
    def caps(self) -> SpeechCapabilities:
        return self.capabilities or resolve_capabilities(self.kind, self.model)

    @property
    def live_only_message(self) -> str:
        return f"{self.label} only transcribes live streaming audio."


RECORDING_UPLOAD_HINT = (
    "Choose a Recording model that accepts uploads in Settings → Models & Voice."
)


def model_ref(provider: dict[str, Any], model: dict[str, Any]) -> str:
    return f"{provider['id']}/{model['id']}"


def key_details(
    provider: dict[str, Any], shared: SharedKeys | None = None, *, from_environment: bool = False
) -> tuple[str | None, str, dict[str, str] | None]:
    """Return the effective credential, its storage location and its public source."""

    if provider.get("apiKey"):
        return provider["apiKey"], "environment" if from_environment else "saved", None
    preset = PRESETS[provider["kind"]]
    if preset.shared_key_kind:
        candidates = _candidates((shared or {}).get(preset.shared_key_kind))
        found = matching_key(provider["baseUrl"], preset.base_url, candidates)
        if found:
            source = "environment" if found.from_environment else "saved"
            return found.api_key, source, found.source()
    return None, "none", None


def key_for(
    provider: dict[str, Any], shared: SharedKeys | None = None
) -> tuple[str | None, bool]:
    key, _, source = key_details(provider, shared)
    return key, source is not None


def problem_with(
    provider: dict[str, Any], shared: SharedKeys | None = None
) -> str | None:
    if key_for(provider, shared)[0] or PRESETS[provider["kind"]].key_optional:
        return None
    return f"{provider['name']} needs an API key."


def check_again(registry: Registry) -> bool:
    """The "Check each minute again" switch under the Recording job; off unless turned on."""

    return (registry.roles.get("recording") or {}).get("check_again") is True


def resolve(registry: Registry, role_id: str) -> tuple[Choice | None, str | None]:
    """The model a job uses, or why there is none."""

    choice = registry.roles.get(role_id) or {}
    ref = choice.get("model")
    if not ref:
        if choice.get("disabled") is True:
            label = ROLE_BY_ID[role_id].label
            return None, f"{label} is turned off. Choose a model in Settings → Models & Voice."
        return None, "Choose a model."
    for provider in registry.providers:
        for model in provider["models"]:
            if model_ref(provider, model) != ref:
                continue
            problem = model_problem(provider["kind"], model["id"]) or problem_with(
                provider, registry.shared
            )
            if problem:
                return None, problem
            return (
                Choice(
                    kind=provider["kind"],
                    provider=provider["name"],
                    base_url=provider["baseUrl"],
                    api_key=key_for(provider, registry.shared)[0],
                    model=model["id"],
                    label=model["label"],
                    stream=bool(choice.get("stream", ROLE_BY_ID[role_id].stream)),
                    language=choice.get("language") or "",
                ),
                None,
            )
    return None, "Its model was removed. Choose another."
