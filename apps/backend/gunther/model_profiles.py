"""How each model thinks, and how one effort scale turns into its own parameters.

Gunther offers one scale everywhere: off, low, medium, high, max. Providers
spell thinking differently (DeepSeek: ``thinking`` + ``reasoning_effort``;
Qwen: ``enable_thinking`` + a token budget; GLM-5 and Kimi K3 always think;
Kimi K2.6 only switches it on or off). A *dialect* is one such spelling, and a
model's profile says which dialect it speaks and whether it can see images.

Built-in profiles are matched by provider and model name; a model added by
hand can be given a dialect in Settings. When a model cannot do the exact
level asked for, the nearest one it can do is used, and the answer says so.

Sources (September 2026): api-docs.deepseek.com (thinking mode, vision,
models), platform.kimi.ai (thinking models), docs.bigmodel.cn (GLM-5.3),
alibabacloud.com Model Studio (deep thinking).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit

Effort = Literal["off", "low", "medium", "high", "max"]
THINKING_EFFORTS: tuple[Effort, ...] = ("low", "medium", "high", "max")
EFFORTS: tuple[Effort, ...] = ("off", *THINKING_EFFORTS)
EFFORT_LABELS = {"off": "Off", "low": "Low", "medium": "Medium", "high": "High", "max": "Max"}

ProviderKind = Literal["deepseek", "kimi", "glm", "qwen", "openai", "anthropic", "compatible"]
WireApi = Literal["auto", "chat", "responses", "messages"]
ResolvedWireApi = Literal["chat", "responses", "messages"]
CapabilityTier = Literal["core", "extended"]
ReasoningReplay = Literal[
    "none", "turn_tools", "full_history", "responses_items", "anthropic_thinking",
]


@dataclass(frozen=True)
class ModelCapabilities:
    wire_api: ResolvedWireApi
    reasoning_replay: ReasoningReplay
    native_tools: bool = True
    parallel_tools: bool = True
    stream_tools: bool = True
    supports_note_param: bool = True
    tier: CapabilityTier = "extended"
    cache_min_tokens: int = 1024
    cache_ttl_seconds: int | None = None


# Only these provider-owned versioned roots support automatic native selection.
OFFICIAL_WIRE_APIS: dict[tuple[str, str], ResolvedWireApi] = {
    ("openai", "https://api.openai.com/v1"): "responses",
    ("anthropic", "https://api.anthropic.com/v1"): "messages",
}


def normalize_provider_base_url(url: str) -> str:
    """Canonical comparison key for an API root. Ambiguous origins cannot match."""
    if any(c in url for c in "?#@\\") or any(c.isspace() or not c.isprintable() for c in url):
        return ""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return ""
    if not host or parts.scheme not in ("https", "http") or parts.netloc.endswith(":"):
        return ""
    if ":" in host:
        host = f"[{host}]"
    default = 443 if parts.scheme == "https" else 80
    suffix = f":{port}" if port is not None and port != default else ""
    return f"{parts.scheme}://{host}{suffix}{parts.path.rstrip('/')}"


def provider_origin(base_url: str) -> tuple[str, str, int] | None:
    """Bind saved credentials to a scheme, a canonical host and an effective port."""
    normalized = normalize_provider_base_url(base_url)
    if not normalized:
        return None
    parts = urlsplit(normalized)
    assert parts.hostname is not None
    port = parts.port
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return parts.scheme, parts.hostname, port


def resolve_wire_api(
    kind: str, base_url: str, api: WireApi = "auto", probed_api: ResolvedWireApi | None = None,
) -> ResolvedWireApi:
    """Route by explicit choice or verified endpoint identity, never by a model label."""
    if api != "auto":
        return api
    official = OFFICIAL_WIRE_APIS.get((kind, normalize_provider_base_url(base_url)))
    if official:
        return official
    return probed_api if probed_api in ("responses", "messages", "chat") else "chat"


def messages_endpoint(base_url: str, resource: str) -> str:
    root = base_url.rstrip("/")
    if not root.endswith("/v1"):
        root += "/v1"
    return f"{root}/{resource}"


def messages_headers(api_key: str | None) -> dict[str, str]:
    headers = {"anthropic-version": "2023-06-01", "content-type": "application/json"}
    if api_key:
        headers["x-api-key"] = api_key
    return headers


# These Chat Completions endpoints can accept an explicit cache routing key.
# A compatible server may opt out on its first request for a particular model.
PROMPT_CACHE_KEY_PROVIDERS: frozenset[ProviderKind] = frozenset({"openai", "compatible"})


@dataclass(frozen=True)
class Params:
    """What goes into the request for one effort level."""

    body: dict[str, Any] = field(default_factory=dict)  # sent as extra_body
    reasoning_effort: str | None = None


@dataclass(frozen=True)
class Dialect:
    id: str
    label: str
    # The levels this dialect honours exactly, in scale order.
    levels: tuple[Effort, ...]
    params: dict[Effort, Params]
    # Earlier reasoning must go back with the conversation (Kimi K2.7 Code).
    keeps_reasoning: bool = False
    # Some thinking models truncate their answer below this many output tokens.
    min_max_tokens: int | None = None
    # How a level is named for this model, e.g. "On" where thinking only switches.
    names: dict[str, str] = field(default_factory=dict)

    def name(self, level: Effort) -> str:
        return self.names.get(level, EFFORT_LABELS[level])

    @property
    def can_disable(self) -> bool:
        return "off" in self.levels

    def resolve(self, effort: Effort) -> tuple[Effort | None, Params]:
        """The level used for ``effort``, and its parameters.

        ``None`` means the model has no effort setting at all: it is sent nothing.
        """

        if not self.levels:
            return None, Params()
        # Asking for any thinking never turns thinking off.
        candidates = (
            self.levels
            if effort == "off"
            else tuple(level for level in self.levels if level != "off")
        )
        applied = effort if effort in candidates else nearest(effort, candidates)
        return applied, self.params[applied]

    def thinking_budget(self, effort: Effort | None) -> int:
        if effort is None:
            return 0
        _, params = self.resolve(effort)
        body = params.body
        thinking = body.get("thinking")
        for value in (
            body.get("thinking_budget"),
            body.get("budget_tokens"),
            thinking.get("budget_tokens") if isinstance(thinking, dict) else None,
        ):
            if type(value) is int and value > 0:
                return value
        return 0

    def effective_max_tokens(self, max_tokens: int | None) -> int | None:
        if self.min_max_tokens and (max_tokens is None or max_tokens < self.min_max_tokens):
            return self.min_max_tokens
        return max_tokens

    def reserve_tokens(
        self, effort: Effort | None, max_tokens: int | None = None, *, default_reply: int = 4_096,
        window: int | None = None,
    ) -> int:
        """An explicit output allowance already includes the thinking budget."""
        if allowance := self.effective_max_tokens(max_tokens):
            return allowance
        # Leave most of a small window for input while allowing a short reply.
        if window is not None:
            default_reply = min(default_reply, max(512, window // 4))
        return self.thinking_budget(effort) + default_reply


def nearest(effort: Effort, levels: tuple[Effort, ...]) -> Effort:
    """The closest level on the scale; between two, the stronger one."""

    wanted = EFFORTS.index(effort)
    return min(
        levels, key=lambda level: (abs(EFFORTS.index(level) - wanted), -EFFORTS.index(level))
    )


def _thinking(kind: str, effort: str | None = None) -> Params:
    return Params(body={"thinking": {"type": kind}}, reasoning_effort=effort)


DIALECTS: dict[str, Dialect] = {
    dialect.id: dialect
    for dialect in (
        Dialect(
            "deepseek",
            "Thinking on/off, effort low/high/max (DeepSeek)",
            ("off", "low", "high", "max"),
            {
                "off": _thinking("disabled"),
                "low": _thinking("enabled", "low"),
                "high": _thinking("enabled", "high"),
                "max": _thinking("enabled", "max"),
            },
        ),
        Dialect(
            "effort_always_on",
            "Always thinks, effort low/high/max (Kimi K3, GLM-5)",
            ("low", "high", "max"),
            {level: Params(reasoning_effort=level) for level in ("low", "high", "max")},
        ),
        Dialect(
            "thinking_switch",
            "Thinking on or off (Kimi K2.6, GLM-4.x)",
            ("off", "high"),
            {"off": _thinking("disabled"), "high": _thinking("enabled")},
            min_max_tokens=16_000,
            names={"high": "On"},
        ),
        Dialect(
            "qwen_budget",
            "Thinking on/off with a token budget (Qwen)",
            ("off", "low", "medium", "high", "max"),
            {
                "off": Params(body={"enable_thinking": False}),
                "low": Params(body={"enable_thinking": True, "thinking_budget": 2_048}),
                "medium": Params(body={"enable_thinking": True, "thinking_budget": 8_192}),
                "high": Params(body={"enable_thinking": True, "thinking_budget": 16_384}),
                "max": Params(body={"enable_thinking": True, "thinking_budget": 32_768}),
            },
        ),
        Dialect(
            "reasoning_effort",
            "Effort low/medium/high (OpenAI and most self-hosted servers)",
            ("low", "medium", "high"),
            {level: Params(reasoning_effort=level) for level in ("low", "medium", "high")},
        ),
        Dialect(
            "always_thinks",
            "Always thinks, no setting (Kimi K2.7 Code, reasoner models)",
            (),
            {},
            keeps_reasoning=True,
            min_max_tokens=16_000,
        ),
        Dialect(
            "anthropic_adaptive",
            "Adaptive thinking with output effort (Claude)",
            THINKING_EFFORTS,
            {
                level: Params(body={
                    "thinking": {"type": "adaptive"}, "output_config": {"effort": level},
                })
                for level in THINKING_EFFORTS
            },
        ),
        Dialect(
            "anthropic_budget",
            "Thinking off or with a token budget (Claude)",
            ("off", "low", "medium", "high", "max"),
            {
                "off": Params(),
                "low": Params(body={"thinking": {"type": "enabled", "budget_tokens": 2_048}}),
                "medium": Params(body={"thinking": {"type": "enabled", "budget_tokens": 8_192}}),
                "high": Params(body={"thinking": {"type": "enabled", "budget_tokens": 16_384}}),
                "max": Params(body={"thinking": {"type": "enabled", "budget_tokens": 32_000}}),
            },
            # The answer needs room beyond the thinking budget.
            min_max_tokens=40_000,
        ),
        Dialect("none", "No thinking setting", (), {}),
    )
}


@dataclass(frozen=True)
class Rule:
    kind: ProviderKind
    pattern: str
    dialect: str
    vision: bool = False


# First match wins. Unknown models speak no dialect and are shown text only,
# until someone says otherwise in Settings.
RULES: tuple[Rule, ...] = (
    Rule("deepseek", r"deepseek-reasoner", "always_thinks"),
    Rule("deepseek", r"deepseek-chat", "none"),
    Rule("deepseek", r"flash", "deepseek", vision=True),
    Rule("deepseek", r"deepseek", "deepseek"),
    Rule("kimi", r"k2\.7-code|k2-thinking", "always_thinks"),
    Rule("kimi", r"kimi-k2\.[56]", "thinking_switch", vision=True),
    Rule("kimi", r"kimi-k3", "effort_always_on", vision=True),
    Rule("kimi", r"vision", "none", vision=True),
    Rule("glm", r"glm-5\.\d+-flash", "effort_always_on", vision=True),
    Rule("glm", r"glm-5", "effort_always_on"),
    Rule("glm", r"glm-4\.\d+v", "thinking_switch", vision=True),
    Rule("glm", r"glm-4\.[5-9]", "thinking_switch"),
    Rule("qwen", r"thinking|qwq", "always_thinks"),
    Rule("qwen", r"vl|omni", "qwen_budget", vision=True),
    Rule("qwen", r"qwen3|qwen-(plus|max|flash|turbo)", "qwen_budget"),
    Rule("openai", r"^(gpt-[56]|o\d)", "reasoning_effort", vision=True),
    Rule("openai", r"^gpt-4", "none", vision=True),
    # Claude 5 uses adaptive thinking instead of manual token budgets.
    Rule("anthropic", r"claude-(?:opus|sonnet|haiku)-5(?:[.-]|$)", "anthropic_adaptive", True),
    Rule("anthropic", r"claude", "anthropic_budget", vision=True),
)


@dataclass(frozen=True)
class ModelProfile:
    dialect: Dialect
    vision: bool


def profile_for(
    kind: str, model: str, *, dialect: str | None = None, vision: bool | None = None
) -> ModelProfile:
    """A model's profile: built in by name, with what Settings says on top."""

    rule = next(
        (
            rule
            for rule in RULES
            if rule.kind == kind and re.search(rule.pattern, model, re.IGNORECASE)
        ),
        None,
    )
    chosen = DIALECTS.get(dialect or "") or DIALECTS[rule.dialect if rule else "none"]
    return ModelProfile(chosen, vision if vision is not None else bool(rule and rule.vision))


def capabilities_for(
    kind: str,
    model_id: str,
    base_url: str,
    api: WireApi = "auto",
    *,
    dialect: str | None = None,
    probed: ResolvedWireApi | None = None,
) -> ModelCapabilities:
    """Freeze one replay policy and the provider's documented cache granularity."""
    wire = resolve_wire_api(kind, base_url, api, probed)
    if wire == "responses":
        return ModelCapabilities(wire, "responses_items", cache_ttl_seconds=1800)
    if wire == "messages":
        return ModelCapabilities(wire, "anthropic_thinking", cache_ttl_seconds=300)
    if kind == "compatible" and api == "auto" and probed is None:
        return ModelCapabilities(
            wire, "none", native_tools=False, parallel_tools=False, tier="core",
        )
    chosen = profile_for(kind, model_id, dialect=dialect).dialect
    if (
        chosen.keeps_reasoning
        or (kind == "deepseek" and chosen.id != "none")
        or (kind == "kimi" and chosen.id == "effort_always_on")
    ):
        return ModelCapabilities(
            wire, "full_history",
            cache_min_tokens=64 if kind == "deepseek" else 1024,
        )
    if chosen.id != "none" and kind in ("kimi", "glm", "qwen"):
        return ModelCapabilities(wire, "turn_tools")
    return ModelCapabilities(wire, "none")
