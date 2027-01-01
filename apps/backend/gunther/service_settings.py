"""The outside services Gunther uses, and the settings people change for them in the app.

Each service is declared once here: its fields (which ``Settings`` values they
edit, how to show them, how to check them), how to tell whether it is ready,
and how to test a connection. The Settings page draws itself from these
declarations, so a new service is a new entry in ``SERVICES``, not new UI.

Values saved from the app live in one JSON file beside the database and win
over ``.env`` and the environment. Service secrets may show a last-four hint.
The separate relay settings show only whether a relay token is set.
"""

from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import tempfile
import threading
from collections.abc import Awaitable, Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import idna
from openai import OpenAI
from pydantic import TypeAdapter, ValidationError

from gunther import model_registry, speech_registry, tts_service
from gunther.config import Settings
from gunther.llm import (
    ModelError,
    ModelGateway,
    ModelInfo,
    StepRequest,
    ToolSpecWire,
    WireItem,
)
from gunther.mobile_gateway_pki import normalize_public_https_origin
from gunther.model_profiles import Effort, ResolvedWireApi, messages_endpoint, messages_headers
from gunther.model_registry import LEGACY_KEYS, clean_provider, clean_roles
from gunther.online_search import check_key as check_tavily_key
from gunther.provider_settings import provider_fingerprint
from gunther.schemas import FeedPreferencesOut
from gunther.web_capture import WebCaptureValidationError, _public_address, is_blocked_ipv6

logger = logging.getLogger(__name__)

FieldKind = Literal["text", "secret", "url", "select", "toggle", "number"]
StatusState = Literal["configured", "not_configured", "error", "off"]

CHECK_TIMEOUT_SECONDS = 8.0
# Explicit LAN, shared and unique-local ranges keep HTTP eligibility stable across Python versions.
_LOCAL_BRIDGE_NETWORKS = tuple(
    ipaddress.ip_network(prefix)
    for prefix in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")
)
DEFAULT_RELAY_REMOTE_PORT = 6100
_INVALID_RELAY_MESSAGE = (
    "Saved relay settings are invalid. Re-enter or clear them in Settings → Devices."
)
_UNREADABLE_SETTINGS_MESSAGE = (
    "Saved relay settings could not be read. "
    "Re-enter or clear relay settings in Settings → Devices."
)
# Keep recovery blocked across restarts even after another pane writes fresh settings.
_UNREADABLE_RELAY = {"settingsUnreadable": True}


@dataclass(frozen=True)
class Option:
    value: str
    label: str
    description: str = ""
    # Values other fields take when this option is picked, e.g. a provider's URL.
    presets: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ServiceField:
    key: str  # a Settings field
    label: str
    kind: FieldKind
    help: str = ""
    placeholder: str = ""
    options: tuple[Option, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None
    # Shown only while another field has one of these values.
    shown_when: tuple[str, tuple[str, ...]] | None = None
    required: bool = False
    pattern: str | None = None
    pattern_message: str = ""
    normalize_url: Callable[[str], str] | None = None
    # A secret may only be reused with the same normalized destination.
    bound_to: str | None = None
    binding_message: str = "Set a URL before saving this key."


@dataclass(frozen=True)
class Status:
    state: StatusState
    summary: str


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    message: str
    warning: str | None = None
    key_rejected: bool = False


@dataclass(frozen=True)
class Service:
    id: str
    title: str
    description: str
    fields: tuple[ServiceField, ...]
    # The settings in use, and the models (a ModelGateway, or None) for services that write.
    status: Callable[[Settings, Any], Status]
    check: Callable[[Settings], Awaitable[CheckResult]] | None = None
    # Settings of other services this one relies on (a check covers them too).
    depends_on: tuple[str, ...] = ()
    note: str = ""

    def keys(self) -> tuple[str, ...]:
        return tuple(item.key for item in self.fields)


# Checks ------------------------------------------------------------------------


def _host(url: str) -> str:
    return urlsplit(url).netloc or url


def normalize_feed_bridge_url(raw: str) -> str:
    """Allow HTTP only on explicit local addresses, without resolving DNS names."""
    if not isinstance(raw, str):
        raise ValueError("Enter a feed bridge URL.")
    value = raw.strip()
    if not value:
        return ""
    if "\\" in value or any(char.isspace() or not char.isprintable() for char in value):
        raise ValueError("Remove spaces, control characters and backslashes from the bridge URL.")
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("Use a valid bridge host and port.") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError("Use an http:// or https:// bridge URL with a host.")
    if parts.username is not None or parts.password is not None or "?" in value or "#" in value:
        raise ValueError("Remove credentials, query parameters and fragments from the bridge URL.")
    authority = parts.netloc.rsplit(":", 1)[0] if port is not None else parts.netloc
    if (
        port == 0
        or parts.netloc.endswith(":")
        or "%" in host
        or authority.lower() != (f"[{host}]" if ":" in host else host)
    ):
        raise ValueError("Use a valid bridge host and port.")

    host = host.rstrip(".")
    if not host:
        raise ValueError("Use a valid bridge hostname.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            host = idna.encode(host, uts46=True).decode("ascii").rstrip(".")
        except idna.IDNAError:
            raise ValueError("Use a valid bridge hostname.") from None
        # Reject numeric aliases such as shortened or octal IPv4 addresses.
        if all(label.isdecimal() for label in host.split(".")):
            raise ValueError("Use a valid bridge IP address.") from None
        with suppress(OSError):
            socket.inet_aton(host)
            raise ValueError("Use a standard IPv4 address for the bridge.") from None
        local = host == "localhost"
    else:
        if is_blocked_ipv6(address):
            raise ValueError("Use a native IPv6 bridge address outside the site-local range.")
        if isinstance(address, ipaddress.IPv6Address):
            host = f"[{address}]"
        local = address.is_loopback or any(address in net for net in _LOCAL_BRIDGE_NETWORKS)
        if not local:
            try:
                _public_address(str(address))
            except WebCaptureValidationError:
                raise ValueError("Use a local bridge or a public IP address over HTTPS.") from None
    if parts.scheme == "http" and not local:
        raise ValueError("Use HTTPS unless the bridge is on localhost or a private LAN IP.")
    if parts.path:
        # Check the mount with the same policy as redirects before binding a secret to it.
        from gunther.feed_adapters import _bridge_path

        _bridge_path(parts.path)
    suffix = f":{port}" if port is not None else ""
    return f"{parts.scheme}://{host}{suffix}{parts.path.rstrip('/')}"


async def list_models(
    base_url: str, api_key: str | None, service_name: str, *, key_optional: bool = False,
    wire_api: ResolvedWireApi = "chat",
) -> tuple[CheckResult, list[str]]:
    """Check the address and key using the configured provider's model directory."""

    if not api_key and not key_optional:
        return CheckResult(False, "Add an API key first."), []
    if wire_api == "messages":
        url = messages_endpoint(base_url, "models")
        headers = messages_headers(api_key)
    else:
        url = f"{base_url.rstrip('/')}/models"
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=CHECK_TIMEOUT_SECONDS) as client:
            response = await client.get(url, headers=headers)
    except httpx.TimeoutException:
        return CheckResult(False, f"{_host(base_url)} did not answer in time."), []
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, ImportError):
        return CheckResult(
            False, f"Could not reach {_host(base_url)}. Check your proxy and address settings."
        ), []
    if response.status_code in (401, 403):
        return CheckResult(
            False, f"{service_name} did not accept this API key.", key_rejected=True
        ), []
    if response.status_code == 404:
        return CheckResult(
            False, "No API answered at this address. Check the base URL (many end in /v1)."
        ), []
    if response.status_code >= 400:
        return CheckResult(
            False, f"{service_name} answered with an error ({response.status_code})."
        ), []
    try:
        listed = [str(item["id"]) for item in response.json().get("data", [])]
    except (ValueError, TypeError, KeyError, AttributeError):
        listed = []
    return CheckResult(True, "Connected, and the key works."), sorted(set(listed))


def probe_provider_tools(model: ModelInfo, *, effort: Effort = "high") -> dict[str, Any]:
    """Verify call identity and replay without sending any library or conversation data."""
    tool = ToolSpecWire(
        "read_nonce", "Return a random verification token.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    )
    wire = model.resolved_capabilities.wire_api
    request = StepRequest(
        "Call read_nonce once with no arguments. After its result, reply only with the token.",
        (WireItem("user", "Start the tool verification."),), tools=(tool,),
        parallel_tool_calls=False, wire_api=wire,
        effort=effort if wire == "messages" else None,
    )
    result = {"ok": False, "modelId": model.model_id, "wireApi": request.wire_api}
    try:
        with ExitStack() as stack:
            transport = stack.enter_context(httpx.Client(timeout=CHECK_TIMEOUT_SECONDS))
            client: httpx.Client | OpenAI = transport
            if request.wire_api != "messages":
                client = stack.enter_context(OpenAI(
                    base_url=model.base_url, api_key=model.api_key or "not-needed",
                    timeout=CHECK_TIMEOUT_SECONDS, max_retries=0, http_client=transport,
                ))
            gateway = ModelGateway([model], client_factory=lambda _: client)
            first = gateway.step(model, request)
            if len(first.calls) != 1:
                return result
            call = first.calls[0]
            if call.name != tool.name or call.arguments:
                return result
            nonce = secrets.token_hex(16)
            output = WireItem("tool_result", nonce, call_id=call.call_id, tool_name=tool.name)
            follow_up = replace(request, items=(*request.items, first.item, output))
            final = gateway.step(model, follow_up)
            result["ok"] = not final.calls and final.text.strip() == nonce
    except (ModelError, httpx.HTTPError):
        return result
    return result


async def _check_web_search(settings: Settings) -> CheckResult:
    if not settings.tavily_api_key:
        return CheckResult(False, "Add a Tavily API key first.")
    ok, message = await check_tavily_key(settings.tavily_api_key)
    return CheckResult(ok, message)


# Status ------------------------------------------------------------------------


def _web_search_status(settings: Settings, _models: Any) -> Status:
    if not settings.tavily_api_key:
        return Status("not_configured", "No key yet. Ask cannot search the web.")
    return Status("configured", f"Tavily · {settings.web_search_depth} search")


def _summaries_status(settings: Settings, models: Any) -> Status:
    if settings.ai_summaries == "off":
        return Status("off", "Turned off. Captures are kept without a summary.")
    analysis = models.for_role("analysis") if models else None
    if analysis is None:
        return Status("not_configured", "Needs a model: set one up under Models.")
    summary = f"Written by {analysis[0].display}"
    photos = models.for_role("photos")
    if settings.ai_summary_images and photos and photos[0].vision and photos[0] != analysis[0]:
        summary += f"; photos by {photos[0].display}"
    return Status("configured", summary)


# The services ------------------------------------------------------------------

MODEL_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}"
MODEL_MESSAGE = "Use the model's id, without spaces."

SERVICES: tuple[Service, ...] = (
    Service(
        id="web_search",
        title="Web search",
        description="Lets Ask look things up online and cite the pages it read.",
        note=(
            "By Tavily (tavily.com), which has a free monthly allowance. Ask searches "
            "the web only when its Web toggle is on."
        ),
        fields=(
            ServiceField("tavily_api_key", "Tavily API key", "secret", placeholder="tvly-…"),
            ServiceField(
                "web_search_depth",
                "Depth",
                "select",
                help="Advanced reads pages more closely and costs more of your allowance.",
                options=(
                    Option("basic", "Basic", "Fast, one credit per search."),
                    Option("advanced", "Advanced", "Slower and more thorough, two credits."),
                ),
            ),
            ServiceField(
                "web_search_max_results",
                "Pages per search",
                "number",
                minimum=1,
                maximum=10,
                step=1,
            ),
        ),
        status=_web_search_status,
        check=_check_web_search,
    ),
    Service(
        id="summaries",
        title="Summaries",
        description="A summary of everything you capture, citing the passages it came from.",
        note="Written by the Analysis model; photos by the Photos model (see Models).",
        fields=(
            ServiceField(
                "ai_summaries",
                "Summaries",
                "select",
                options=(Option("auto", "On"), Option("off", "Off")),
            ),
            ServiceField(
                "ai_summary_images",
                "Show photos to the model",
                "toggle",
                help="Otherwise the model reads only the text found in them.",
                shown_when=("ai_summaries", ("auto",)),
            ),
        ),
        status=_summaries_status,
    ),
)

SERVICE_BY_ID = {service.id: service for service in SERVICES}
FIELD_BY_KEY = {item.key: item for service in SERVICES for item in service.fields}

# Only the workspace-bound Feeds endpoints may configure and probe the bridge.
_FEED_VIEW_MODES = ("magazine", "split")
_FEED_BRIDGE_FIELDS = (
    ServiceField("feed_bridge_url", "Bridge URL", "url", normalize_url=normalize_feed_bridge_url),
    ServiceField(
        "feed_bridge_access_key", "Access key", "secret",
        bound_to="feed_bridge_url",
        binding_message="Set a bridge URL before saving an access key.",
    ),
    ServiceField("feed_bridge_radar_enabled", "Allow RSSHub Radar discovery", "toggle"),
)
FIELD_BY_KEY.update({item.key: item for item in _FEED_BRIDGE_FIELDS})
_FEED_BRIDGE_KEYS = frozenset(item.key for item in _FEED_BRIDGE_FIELDS)


# Values ------------------------------------------------------------------------


class ServiceSettingsError(ValueError):
    """A value someone entered cannot be used. ``field`` names it."""

    def __init__(self, key: str, message: str) -> None:
        spec = FIELD_BY_KEY.get(key)
        super().__init__(f"{spec.label}: {message}" if spec is not None else message)
        self.field = key
        self.reason = message


def _checked_relay(
    url: str | None,
    token: str | None,
    public_url: str | None,
    previous: dict[str, str | None] | None = None,
) -> dict[str, str | None] | None:
    if url is None or (isinstance(url, str) and not url.strip()):
        return None
    try:
        normalized_url = normalize_public_https_origin(url, "Relay server address")
    except ValueError as error:
        raise ServiceSettingsError("url", str(error)) from None
    if isinstance(public_url, str) and not public_url.strip():
        public_url = None
    if public_url is not None:
        try:
            public_url = normalize_public_https_origin(public_url, "Public gateway address")
        except ValueError as error:
            raise ServiceSettingsError("publicUrl", str(error)) from None
        if public_url == normalized_url:
            raise ServiceSettingsError(
                "publicUrl", "Public phone URL must differ from the relay server address"
            )
    elif urlsplit(normalized_url).port == DEFAULT_RELAY_REMOTE_PORT:
        raise ServiceSettingsError(
            "url",
            f"Relay control URL cannot use the default phone port {DEFAULT_RELAY_REMOTE_PORT} "
            "without a separate public phone URL",
        )
    if token in (None, ""):
        if previous is None or previous["url"] != normalized_url:
            raise ServiceSettingsError("token", "Enter the relay token for this server address")
        token = previous["token"]
    if (
        not isinstance(token, str)
        or not 16 <= len(token) <= 512
        or "\0" in token  # The gateway passes the token in a child environment variable.
        or any(char.isspace() for char in token)
    ):
        raise ServiceSettingsError(
            "token", "Use a relay token of 16 to 512 characters without spaces"
        )
    return {"url": normalized_url, "token": token, "publicUrl": public_url}


def validate_value(key: str, value: Any) -> Any:
    """The value as Settings holds it, or ServiceSettingsError saying what is wrong."""

    spec = FIELD_BY_KEY[key]
    if isinstance(value, str):
        value = value.strip()
    if spec.kind == "secret":
        if value in (None, ""):
            return None
        if not isinstance(value, str) or len(value) > 500 or re.search(r"\s", value):
            raise ServiceSettingsError(key, "Paste the key on its own, without spaces.")
        return value
    if spec.required and value in (None, ""):
        raise ServiceSettingsError(key, "This cannot be empty.")
    if spec.kind == "url":
        if value in (None, ""):
            return ""
        if spec.normalize_url is not None:
            try:
                return spec.normalize_url(value)
            except ValueError as error:
                raise ServiceSettingsError(key, str(error)) from None
        parts = urlsplit(str(value))
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ServiceSettingsError(key, "Use a full address starting with http:// or https://.")
        return str(value).rstrip("/")
    if spec.kind == "select" and value not in {option.value for option in spec.options}:
        raise ServiceSettingsError(key, "Choose one of the options.")
    if spec.pattern and not re.fullmatch(spec.pattern, str(value)):
        raise ServiceSettingsError(key, spec.pattern_message)
    if spec.kind == "number":
        if isinstance(value, bool):
            raise ServiceSettingsError(key, "Enter a number.")
        try:
            number = float(value)
        except (TypeError, ValueError) as error:
            raise ServiceSettingsError(key, "Enter a number.") from error
        if (spec.minimum is not None and number < spec.minimum) or (
            spec.maximum is not None and number > spec.maximum
        ):
            raise ServiceSettingsError(
                key, f"Use a number from {spec.minimum:g} to {spec.maximum:g}."
            )
        value = number
    if spec.kind == "toggle" and not isinstance(value, bool):
        raise ServiceSettingsError(key, "Turn it on or off.")
    try:
        return TypeAdapter(Settings.model_fields[key].annotation).validate_python(value)
    except ValidationError as error:
        raise ServiceSettingsError(key, "This value is not supported.") from error


def secret_hint(value: str | None) -> str | None:
    return value[-4:] if value and len(value) >= 12 else None


def _updated_values(
    saved: dict[str, Any],
    changes: dict[str, Any],
    *,
    loading: bool = False,
    base: Settings | None = None,
) -> dict[str, Any]:
    """Validate the whole overlay before resolving secrets against their destinations."""
    values = saved.copy()
    for key, value in changes.items():
        # A saved null suppresses an environment key. A submitted null resets the field.
        if value is None and not loading:
            values.pop(key, None)
            continue
        try:
            values[key] = validate_value(key, value)
        except ServiceSettingsError:
            if not loading:
                raise
            logger.warning("Ignoring a saved setting that is no longer valid: %s", key)

    for spec in FIELD_BY_KEY.values():
        target = spec.bound_to
        if target is None:
            continue
        destination = values.get(target)
        # Only credentials are bound to a destination. An explicit clear survives a move.
        if values.get(spec.key):
            if spec.key not in changes and destination != saved.get(target):
                values.pop(spec.key)
            elif not destination:
                if not loading:
                    raise ValueError(spec.binding_message)
                values.pop(spec.key)
        # An environment key belongs only to the environment's destination.
        if base is not None and target in values and destination != getattr(base, target):
            values.setdefault(spec.key, None)
    return values


def fingerprint(service: Service, settings: Settings) -> str:
    """Identifies the values a check ran against, so a later change retires it."""

    values = {key: getattr(settings, key) for key in (*service.keys(), *service.depends_on)}
    encoded = json.dumps(values, sort_keys=True, default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _model_refs(providers: list[dict[str, Any]]) -> set[str]:
    return {speech_registry.model_ref(p, m) for p in providers for m in p["models"]}


def _clear_missing_models(
    providers: list[dict[str, Any]] | None, roles: dict[str, dict[str, Any]] | None,
) -> None:
    # An absent list uses environment providers later. An explicit empty list has no models.
    if providers is None or not roles:
        return
    refs = _model_refs(providers)
    for choice in roles.values():
        if choice.get("model") is not None and choice["model"] not in refs:
            choice["model"] = None


def _publish_settings_file(path: Path, content: bytes, *, exclusive: bool = False) -> None:
    """Stage a private, synced file before exposing it at its final name."""

    descriptor, temporary = tempfile.mkstemp(
        prefix=".service-settings.", suffix=".json", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            os.chmod(temporary, 0o600)
        if exclusive:
            # Never replace an earlier recovery copy, even in the same second.
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _preserve_unreadable(path: Path) -> None:
    """Keep the exact bytes once, including when a second app opens the same workspace."""

    original = path.read_bytes()
    prefix = f"{path.stem}.corrupt-"
    for previous in path.parent.glob(f"{prefix}*{path.suffix}"):
        if previous.is_file() and not previous.is_symlink() and previous.read_bytes() == original:
            return
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{prefix}{stamp}{path.suffix}")
    try:
        _publish_settings_file(backup, original, exclusive=True)
    except FileExistsError:
        if backup.is_symlink() or backup.read_bytes() != original:
            raise


def _role_provider_ids(raw_roles: Any) -> set[str]:
    """Reserve the connection part of saved references before allocating any new ids."""
    if not isinstance(raw_roles, dict):
        return set()
    return {
        choice["model"].strip().split("/", 1)[0].strip()
        for choice in raw_roles.values()
        if isinstance(choice, dict)
        and isinstance(choice.get("model"), str)
        and "/" in choice["model"]
    }


def _saved_providers(
    raw: Any, area: str, validate: Callable[[dict[str, Any], set[str]], dict[str, Any]],
    *, reserved_ids: set[str],
) -> list[dict[str, Any]] | None:
    """Keep the order and stable ids of usable connections. Never log provider data."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        logger.warning("Ignoring saved %s providers: expected a list", area)
        return None

    def explicit_id(item: Any) -> str:
        value = item.get("id") if isinstance(item, dict) else None
        return value.strip() if isinstance(value, str) else ""

    # A job can be the only surviving evidence of an id. Only an explicit row may reclaim it.
    reserved = reserved_ids | {saved_id for item in raw if (saved_id := explicit_id(item))}
    providers = []
    taken: set[str] = set()
    for position, item in enumerate(raw, start=1):
        try:
            provider = validate(item, taken if explicit_id(item) else reserved | taken)
        except (ValueError, TypeError, AttributeError):
            logger.warning("Skipping invalid saved %s provider at position %d", area, position)
            continue
        if provider["id"] in taken:
            logger.warning("Skipping duplicate saved %s provider at position %d", area, position)
            continue
        taken.add(provider["id"])
        providers.append(provider)
    return providers


def _saved_roles(
    raw: Any, area: str, validate: Callable[[dict[str, Any]], dict[str, dict[str, Any]]],
) -> dict[str, dict[str, Any]] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        logger.warning("Ignoring saved %s jobs: expected an object", area)
        return None
    roles = {}
    for position, (role_id, choice) in enumerate(raw.items(), start=1):
        try:
            roles.update(validate({role_id: choice}))
        except (ValueError, TypeError, AttributeError):
            logger.warning("Skipping invalid saved %s job at position %d", area, position)
    return roles


def _saved_tts(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        config = tts_service.upgrade_config(raw)
    except (ValueError, TypeError, AttributeError):
        logger.warning("Saved read-aloud settings could not be read")
        return None
    providers = _saved_providers(
        config["providers"], "read-aloud", tts_service.clean_provider,
        reserved_ids=_role_provider_ids(config["roles"]),
    )
    # An assignment to a skipped connection must not invalidate the remaining voices.
    roles = _saved_roles(
        config["roles"], "read-aloud",
        lambda choices: tts_service.clean_roles(choices, providers or []),
    )
    return {"providers": providers, "roles": roles or {}}


class ServiceSettingsStore:
    """Values saved from the app, and the result of the last check of each service.

    Every app serving this workspace (the desktop's and the phone gateway's)
    shares one store and hears about each change, so a save applies everywhere
    at once, without a restart.
    """

    # 2: language models moved from one set of llm_* values to providers and roles.
    # 3: transcription moved from one service to providers and jobs.
    VERSION = 3

    def __init__(self, path: Path | None) -> None:
        self.path = path
        # A check can read a settings snapshot while comparing it under the same lock.
        self._lock = threading.RLock()
        self._values: dict[str, Any] = {}
        # Draft results stay in memory and never displace a different saved connection.
        # A missing provider id denotes a tool test run before provider creation.
        self._draft_checks: dict[tuple[str, str | None, str], dict[str, Any]] = {}
        self._checks: dict[str, dict[str, Any]] = {}
        # None until someone saves them: the environment's model is used meanwhile.
        self._providers: list[dict[str, Any]] | None = None
        self._roles: dict[str, dict[str, Any]] | None = None
        # Transcription providers and jobs, the same way.
        self._speech_providers: list[dict[str, Any]] | None = None
        self._speech_roles: dict[str, dict[str, Any]] | None = None
        self._speech_vocabulary: list[str] | None = None
        # Read-aloud settings (see tts_service); None until someone saves them.
        self._tts: dict[str, Any] | None = None
        self._developer = {"traces": False}
        self._feeds = {
            "reading_language": None,
            "display_mode": "original",
            "view_mode": "magazine",
            **FeedPreferencesOut().model_dump(),
        }
        self._relay: dict[str, str | None] | None = None
        self._relay_error: str | None = None
        self._invalid_relay: object = None
        self._backup_pending = False
        self._listeners: list[Callable[[], None]] = []
        self._model_listeners: list[Callable[[], None]] = []
        self._load()

    @property
    def persisted(self) -> bool:
        return self.path is not None

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            if not self.path.exists():
                return
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError
            raw_values = payload.get("values")
            if raw_values is not None and not isinstance(raw_values, dict):
                raise ValueError
            raw_checks = payload.get("checks")
            if raw_checks is not None and not isinstance(raw_checks, dict):
                raise ValueError
        except (OSError, ValueError):
            self._relay = None
            self._relay_error = _UNREADABLE_SETTINGS_MESSAGE
            self._invalid_relay = _UNREADABLE_RELAY
            try:
                _preserve_unreadable(self.path)
            except OSError:
                self._backup_pending = True
                logger.warning("Could not preserve the unreadable service settings")
            logger.warning("Saved service settings could not be read")
            return
        stored = {}
        for key, value in (raw_values or {}).items():
            if key in FIELD_BY_KEY:
                stored[key] = value
            elif key in LEGACY_KEYS or key in speech_registry.LEGACY_KEYS:
                # A language model saved by version 1, or the one transcription service
                # before providers: each stands in until providers are saved (see
                # model_registry and speech_registry, providers_from_environment).
                try:
                    annotation = Settings.model_fields[key].annotation
                    self._values[key] = TypeAdapter(annotation).validate_python(value)
                except ValidationError:
                    logger.warning("Ignoring a saved setting that is no longer valid: %s", key)
        self._values = _updated_values(self._values, stored, loading=True)
        developer = payload.get("developer")
        if isinstance(developer, dict) and isinstance(developer.get("traces"), bool):
            self._developer["traces"] = developer["traces"]
        feeds = payload.get("feeds")
        if isinstance(feeds, dict):
            # A retired preference must not discard the other saved fields.
            for key in self._feeds.keys() & feeds.keys():
                if key == "view_mode":
                    if feeds[key] in _FEED_VIEW_MODES:
                        self._feeds["view_mode"] = feeds[key]
                    continue
                with suppress(ValidationError):
                    saved = FeedPreferencesOut.model_validate({key: feeds[key]}, strict=True)
                    self._feeds.update(saved.model_dump(exclude_unset=True))
        relay = payload.get("relay")
        if relay == _UNREADABLE_RELAY:
            self._invalid_relay = _UNREADABLE_RELAY
            self._relay_error = _UNREADABLE_SETTINGS_MESSAGE
        elif relay is not None:
            if isinstance(relay, dict):
                with suppress(ServiceSettingsError):
                    self._relay = _checked_relay(
                        relay.get("url"), relay.get("token"), relay.get("publicUrl")
                    )
            if self._relay is None:
                # Keep the relay blocked across unrelated saves and restarts.
                self._invalid_relay = relay
                self._relay_error = _INVALID_RELAY_MESSAGE
                logger.warning("Saved relay settings could not be used")
        self._checks = {
            key: dict(value) for key, value in (raw_checks or {}).items() if isinstance(value, dict)
        }
        self._providers = _saved_providers(
            payload.get("providers"), "model", clean_provider,
            reserved_ids=_role_provider_ids(payload.get("roles")),
        )
        self._roles = _saved_roles(payload.get("roles"), "model", clean_roles)
        _clear_missing_models(self._providers, self._roles)
        self._speech_providers = _saved_providers(
            payload.get("speechProviders"), "transcription", speech_registry.clean_provider,
            reserved_ids=_role_provider_ids(payload.get("speechRoles")),
        )
        self._speech_roles = _saved_roles(
            payload.get("speechRoles"), "transcription", speech_registry.clean_roles,
        )
        _clear_missing_models(self._speech_providers, self._speech_roles)
        self._tts = _saved_tts(payload.get("tts"))
        try:
            if payload.get("speechVocabulary") is not None:
                self._speech_vocabulary = speech_registry.clean_vocabulary(
                    payload["speechVocabulary"]
                )
        except (speech_registry.SpeechError, TypeError):
            logger.warning("Saved transcription vocabulary could not be read; using none")

    def _write(self, changes: dict[str, Any] | None = None) -> None:
        if self.path is None:
            return
        changes = changes or {}
        if self._backup_pending:
            # Retry transient backup errors before replacing the only copy of the original.
            try:
                _preserve_unreadable(self.path)
            except OSError:
                raise OSError("The original settings could not be backed up.") from None
            self._backup_pending = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.VERSION,
            "values": changes.get("_values", self._values),
            "checks": changes.get("_checks", self._checks),
            "providers": changes.get("_providers", self._providers),
            "roles": changes.get("_roles", self._roles),
            "speechProviders": changes.get("_speech_providers", self._speech_providers),
            "speechRoles": changes.get("_speech_roles", self._speech_roles),
            "speechVocabulary": changes.get("_speech_vocabulary", self._speech_vocabulary),
            "tts": changes.get("_tts", self._tts),
            "developer": changes.get("_developer", self._developer),
            "feeds": changes.get("_feeds", self._feeds),
            "relay": changes.get(
                "_relay", self._invalid_relay if self._relay_error is not None else self._relay
            ),
        }
        content = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        _publish_settings_file(self.path, content)

    def _commit_settings(
        self, changes: dict[str, Any], *, reconnect_models: bool = True,
    ) -> list[Callable[[], None]]:
        """Persist before installing the candidate. The caller holds the store lock."""
        self._write(changes)
        for name, value in changes.items():
            setattr(self, name, value)
        # Publish to every app before any model listener can block on SQLite or fail.
        listeners = list(self._listeners)
        if reconnect_models:
            listeners.extend(self._model_listeners)
        return listeners

    def values(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._values)

    def apply(self, base: Settings, *, draft: dict[str, Any] | None = None) -> Settings:
        """The base settings with saved values and any unsaved draft on top."""
        with self._lock:
            values = _updated_values(self._values, draft or {}, base=base)
        return base.model_copy(update=values)

    def update(self, changes: dict[str, Any]) -> None:
        """Save changes: a value to keep, or ``None`` to go back to the default."""

        with self._lock:
            values = _updated_values(self._values, changes)
            listeners = self._commit_settings(
                {"_values": values}, reconnect_models=bool(changes.keys() - _FEED_BRIDGE_KEYS),
            )
        for listener in listeners:
            listener()

    def models(self) -> tuple[list[dict[str, Any]] | None, dict[str, dict[str, Any]] | None]:
        """Saved providers and roles, or None for each not saved yet."""

        with self._lock:
            providers = copy.deepcopy(self._providers)
            for provider in providers or ():
                check = self._checks.get(f"provider:{provider['id']}", {})
                probe = check.get("toolProbe")
                if (
                    isinstance(probe, dict) and (probe.get("ok") or probe.get("models"))
                    and probe.get("wireApi") in ("chat", "responses", "messages")
                    and check.get("fingerprint") == provider_fingerprint(
                        provider, provider.get("apiKey"),
                    )
                ):
                    provider["_toolProbe"] = copy.deepcopy(probe)
            return providers, copy.deepcopy(self._roles)

    def _commit_provider_edits(
        self, changes: dict[str, Any], shared: speech_registry.SharedKeys | None = None
    ) -> list[Callable[[], None]]:
        """Promote draft evidence together with the matching provider, after a successful write."""

        pending = []
        checks = self._checks.copy()
        if self._draft_checks:
            for namespace, field in (("provider", "_providers"), ("speech", "_speech_providers")):
                previous = {p["id"] for p in getattr(self, field) or ()}
                for provider in changes.get(field) or ():
                    key = (
                        speech_registry.key_for(provider, shared)[0]
                        if namespace == "speech" else provider.get("apiKey")
                    )
                    fingerprint = provider_fingerprint(provider, key)
                    provider_id = provider["id"]
                    identity = (namespace, provider_id, fingerprint)
                    if (
                        namespace == "provider" and provider_id not in previous
                        and identity not in self._draft_checks
                    ):
                        identity = (namespace, None, fingerprint)
                    if saved := self._draft_checks.get(identity):
                        checks[f"{namespace}:{provider_id}"] = saved
                        pending.append(identity)
        if pending:
            changes["_checks"] = checks
        listeners = self._commit_settings(changes)
        for identity in pending:
            self._draft_checks.pop(identity)
        return listeners

    def _save_provider_settings(
        self, stage: Callable[[], dict[str, Any]], legacy_keys: tuple[str, ...] = (),
    ) -> None:
        with self._lock:
            # Draft against the current settings, then publish the whole change once.
            changes = {
                key: copy.deepcopy(value) for key, value in stage().items() if value is not None
            }
            for provider in changes.get("_providers") or ():
                # Runtime capability evidence lives solely in the fingerprinted check.
                provider.pop("_toolProbe", None)
            if legacy_keys:
                changes["_values"] = {
                    key: value for key, value in self._values.items() if key not in legacy_keys
                }
            listeners = self._commit_provider_edits(changes)
        for listener in listeners:
            listener()

    def save_models(
        self,
        providers: list[dict[str, Any]] | None = None,
        roles: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Save providers and/or roles, already checked (see model_registry)."""

        self._save_provider_settings(
            lambda: {"_providers": providers, "_roles": roles},
            LEGACY_KEYS if providers is not None else (),
        )

    def mutate_model_providers(
        self,
        mutate: Callable[[list[dict[str, Any]], dict[str, dict[str, Any]]], None],
        *,
        fallback_providers: list[dict[str, Any]],
        fallback_roles: dict[str, dict[str, Any]],
    ) -> None:
        """Apply the requested edit to the latest model providers and explicit jobs."""

        def stage() -> dict[str, Any]:
            providers = copy.deepcopy(
                fallback_providers if self._providers is None else self._providers
            )
            defaults = (
                fallback_roles if self._providers is None
                else model_registry.default_roles(providers)
            )
            saved = self._roles or {}
            # A following job stays implicit until someone explicitly selects it.
            roles = {
                role.id: dict(saved.get(role.id, defaults[role.id]))
                for role in model_registry.ROLES
                if not role.follows or role.id in saved
            }
            mutate(providers, roles)
            return {"_providers": providers, "_roles": roles}

        self._save_provider_settings(stage, LEGACY_KEYS)

    def speech(self) -> tuple[list[dict[str, Any]] | None, dict[str, dict[str, Any]] | None]:
        """Saved transcription providers and jobs, or None for each not saved yet."""

        with self._lock:
            return copy.deepcopy(self._speech_providers), copy.deepcopy(self._speech_roles)

    def speech_vocabulary(self) -> list[str] | None:
        """Saved transcription vocabulary terms, or None when never saved."""

        with self._lock:
            return copy.deepcopy(self._speech_vocabulary)

    def speech_snapshot(
        self,
    ) -> tuple[
        list[dict[str, Any]] | None,
        dict[str, dict[str, Any]] | None,
        list[str] | None,
    ]:
        """Atomically read saved providers, roles and vocabulary under one lock."""

        with self._lock:
            return (
                copy.deepcopy(self._speech_providers),
                copy.deepcopy(self._speech_roles),
                copy.deepcopy(self._speech_vocabulary),
            )

    def _commit_speech(
        self,
        providers: list[dict[str, Any]],
        roles: dict[str, dict[str, Any]],
        vocabulary: list[str] | None = None,
        *,
        shared: speech_registry.SharedKeys | None = None,
    ) -> list[Callable[[], None]]:
        """Persist a complete provider and job snapshot while holding the settings lock."""

        updates: dict[str, Any] = {"_speech_providers": providers, "_speech_roles": roles}
        if vocabulary is not None:
            updates["_speech_vocabulary"] = copy.deepcopy(vocabulary)
        updates["_values"] = {
            key: value for key, value in self._values.items()
            if key not in speech_registry.LEGACY_KEYS
        }
        return self._commit_provider_edits(updates, shared)

    def _speech_draft(
        self,
        fallback_providers: list[dict[str, Any]],
        fallback_roles: dict[str, dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        """Stage the latest snapshot under lock, including an explicitly empty provider list."""

        return (
            copy.deepcopy(
                fallback_providers if self._speech_providers is None else self._speech_providers
            ),
            copy.deepcopy(fallback_roles if self._speech_roles is None else self._speech_roles),
        )

    def mutate_speech_providers(
        self,
        mutate: Callable[[list[dict[str, Any]]], None],
        *,
        fallback_providers: list[dict[str, Any]],
        fallback_roles: dict[str, dict[str, Any]],
        shared: speech_registry.SharedKeys | None = None,
    ) -> None:
        """Apply one edit to the latest providers and prune removed model references atomically."""

        with self._lock:
            providers, roles = self._speech_draft(fallback_providers, fallback_roles)
            mutate(providers)
            _clear_missing_models(providers, roles)
            listeners = self._commit_speech(providers, roles, shared=shared)
        for listener in listeners:
            listener()

    def save_speech_roles(
        self,
        changes: dict[str, dict[str, Any]],
        *,
        fallback_providers: list[dict[str, Any]],
        fallback_roles: dict[str, dict[str, Any]],
        vocabulary: list[str] | None = None,
    ) -> None:
        """Atomically validate and merge role (+ optional vocabulary) changes under lock.

        Prevents a stale pre-lock registry snapshot from resurrecting a concurrently
        deleted provider.
        """

        if not changes:
            # Saving vocabulary alone keeps environment providers and credentials out of the file.
            if vocabulary is not None:
                self._save_provider_settings(lambda: {"_speech_vocabulary": vocabulary})
            return
        with self._lock:
            current_providers, current_roles = self._speech_draft(
                fallback_providers, fallback_roles
            )
            refs = _model_refs(current_providers)
            merged_changes: dict[str, dict[str, Any]] = {}
            for role_id, choice in changes.items():
                if choice["model"] is not None and choice["model"] not in refs:
                    label = speech_registry.ROLE_BY_ID[role_id].label
                    raise speech_registry.SpeechError(f"{label}: that model is not set up.")
                updated = dict(choice)
                previous = (current_roles.get(role_id) or {}).get("check_again")
                if (
                    role_id == "recording"
                    and "check_again" not in updated
                    and previous is not None
                ):
                    updated["check_again"] = previous
                merged_changes[role_id] = updated
            merged_roles = {**current_roles, **merged_changes}
            listeners = self._commit_speech(current_providers, merged_roles, vocabulary)
        for listener in listeners:
            listener()

    def tts(self) -> dict[str, Any] | None:
        """Saved read-aloud settings, or None when never saved."""

        with self._lock:
            return copy.deepcopy(self._tts)

    def save_tts(self, config: dict[str, Any]) -> None:
        """Save read-aloud settings, already checked (see tts_service)."""

        self._save_provider_settings(lambda: {"_tts": config})

    def mutate_tts_providers(
        self, mutate: Callable[[dict[str, Any] | None], dict[str, Any]]
    ) -> None:
        """Stage a read-aloud edit on the current providers and jobs under the store lock."""

        self._save_provider_settings(lambda: {"_tts": mutate(copy.deepcopy(self._tts))})

    def relay(self) -> dict[str, str | None] | None:
        """The relay settings for the local gateway controller."""
        with self._lock:
            return self._relay.copy() if self._relay is not None else None

    def relay_error(self) -> str | None:
        with self._lock:
            return self._relay_error

    def relay_public(self) -> dict[str, Any]:
        """The public projection of the relay settings."""
        with self._lock:
            relay = self._relay
            return {
                "enabled": relay is not None,
                "url": relay["url"] if relay is not None else None,
                "publicUrl": relay["publicUrl"] if relay is not None else None,
                "tokenSet": bool(relay and relay["token"]),
                "error": self._relay_error,
            }

    def validate_relay(
        self, *, url: str | None, token: str | None = None, public_url: str | None = None
    ) -> None:
        """Check a prospective relay change against the stored token binding."""
        with self._lock:
            _checked_relay(url, token, public_url, previous=self._relay)

    def save_relay(
        self, *, url: str | None, token: str | None = None, public_url: str | None = None
    ) -> dict[str, Any]:
        """Save the relay settings atomically, with the token bound to the normalized origin."""
        with self._lock:
            candidate = _checked_relay(url, token, public_url, self._relay)
            listeners = self._commit_settings(
                {
                    "_relay": candidate,
                    "_relay_error": None,
                    "_invalid_relay": None,
                }
            )
        for listener in listeners:
            listener()
        return self.relay_public()

    def developer(self) -> dict[str, Any]:
        """Settings → Developer: whether each answer keeps how it was made."""

        with self._lock:
            return dict(self._developer)

    def save_developer(self, *, traces: bool) -> None:
        with self._lock:
            listeners = self._commit_settings({"_developer": {"traces": bool(traces)}})
        for listener in listeners:
            listener()

    def feeds_preferences(self) -> dict[str, str | None]:
        with self._lock:
            return self._feeds.copy()

    def save_feeds_preferences(
        self, *, reading_language: str | None = None, display_mode: str | None = None,
        view_mode: str | None = None, clear_reading_language: bool = False,
    ) -> dict[str, str | None]:
        """Apply a partial update. Only an explicit clear resets the reading language."""
        if not isinstance(clear_reading_language, bool):
            raise ServiceSettingsError("clear_reading_language", "Expected a boolean.")
        if clear_reading_language and reading_language is not None:
            raise ServiceSettingsError("reading_language", "Choose a language or clear it.")
        if view_mode is not None and view_mode not in _FEED_VIEW_MODES:
            raise ServiceSettingsError("view_mode", "Choose a supported option.")
        with self._lock:
            candidate = self._feeds.copy()
            if reading_language is not None or clear_reading_language:
                candidate["reading_language"] = reading_language
            if display_mode is not None:
                candidate["display_mode"] = display_mode
            if view_mode is not None:
                candidate["view_mode"] = view_mode
            try:
                FeedPreferencesOut.model_validate(candidate, strict=True)
            except ValidationError as error:
                field = error.errors()[0]["loc"][0]
                raise ServiceSettingsError(str(field), "Choose a supported option.") from None
            listeners = self._commit_settings({"_feeds": candidate}, reconnect_models=False)
        for listener in listeners:
            listener()
        return candidate.copy()

    def remember_model_probe(self, result: dict[str, Any]) -> None:
        """Bind a check made before provider creation to the next matching new provider."""
        with self._lock:
            self._remember_draft(("provider", None, result["fingerprint"]), result)

    def _remember_draft(self, identity: tuple[str, str | None, str], entry: dict[str, Any]) -> None:
        # Bound abandoned tests independently of how many drafts a client tries.
        self._draft_checks.pop(identity, None)
        self._draft_checks[identity] = {**copy.deepcopy(entry), "checkedAt": _now()}
        if len(self._draft_checks) > 128:
            del self._draft_checks[next(iter(self._draft_checks))]

    def _save_check(
        self, key: str, entry: dict[str, Any], check: str = "connection test",
    ) -> bool:
        """Publish a single check under the lock before making it visible to readers."""
        checks = self._checks.copy()
        checks[key] = entry
        try:
            self._write({"_checks": checks})
        except OSError:
            logger.warning("The result of a %s could not be saved", check, exc_info=True)
            return False
        self._checks = checks
        return True

    def record_provider_check(
        self,
        namespace: Literal["provider", "speech", "tts"],
        provider_id: str,
        entry: dict[str, Any],
        *,
        current: Callable[[], str | None] | None = None,
    ) -> None:
        """Recheck the current connection and publish its evidence in one critical section."""
        with self._lock:
            fingerprint = entry["fingerprint"]
            key = f"{namespace}:{provider_id}"
            identity = (namespace, provider_id, fingerprint)
            matches = current is None or current() == fingerprint
            if namespace == "tts" and not matches:
                return
            previous = self._checks.get(key, {})
            if previous.get("fingerprint") != fingerprint:
                previous = self._draft_checks.get(identity, {})
            if namespace == "provider" and "toolProbe" not in entry and "toolProbe" in previous:
                entry = {**entry, "toolProbe": previous["toolProbe"]}
            if not matches:
                self._remember_draft(identity, entry)
                return
            check = "voice sample" if namespace == "tts" else "connection test"
            if not self._save_check(key, {**entry, "checkedAt": _now()}, check):
                return
            self._draft_checks.pop(identity, None)
            refresh = (
                namespace == "provider" and previous.get("toolProbe") != entry.get("toolProbe")
            )
            listeners = list(self._model_listeners) if refresh else []
        for listener in listeners:
            listener()

    def provider_check(
        self, namespace: Literal["provider", "speech", "tts"], provider_id: str, fingerprint: str
    ) -> dict[str, Any] | None:
        """Return the public result of a check made with the current settings."""

        with self._lock:
            entry = self._checks.get(f"{namespace}:{provider_id}")
            if entry and entry.get("fingerprint") == fingerprint:
                result = {key: entry[key] for key in ("ok", "message", "warning", "checkedAt")}
                if namespace == "speech" and isinstance(entry.get("models"), list):
                    result["models"] = copy.deepcopy(entry["models"])
                if namespace == "provider" and isinstance(entry.get("toolProbe"), dict):
                    result["toolProbe"] = copy.deepcopy(entry["toolProbe"])
                return result
        return None

    def subscribe(
        self, listener: Callable[[], None], *, reconnect_models: Callable[[], None] | None = None,
    ) -> Callable[[], None]:
        """Publish snapshots first, then refresh models outside the store lock.

        A new save can publish while an earlier model refresh is still running.
        """
        with self._lock:
            self._listeners.append(listener)
            if reconnect_models is not None:
                self._model_listeners.append(reconnect_models)

        def unsubscribe() -> None:
            with self._lock, suppress(ValueError):
                self._listeners.remove(listener)
                if reconnect_models is not None:
                    self._model_listeners.remove(reconnect_models)

        return unsubscribe

    def record_check(
        self, service: Service, settings: Settings, result: CheckResult, *,
        base: Settings | None = None,
    ) -> dict[str, Any]:
        entry = {
            "ok": result.ok,
            "message": result.message,
            "warning": result.warning,
            "checkedAt": _now(),
            "fingerprint": fingerprint(service, settings),
        }
        with self._lock:
            # A draft or a late result belongs only to the request that tested it.
            if base is not None and entry["fingerprint"] != fingerprint(service, self.apply(base)):
                return entry
            self._save_check(service.id, entry)
        return entry

    def last_check(self, service: Service, settings: Settings) -> dict[str, Any] | None:
        """The last check, if it ran against the values in use now."""

        with self._lock:
            entry = self._checks.get(service.id)
        if entry and entry.get("fingerprint") == fingerprint(service, settings):
            return entry
        return None


# What the app sees -------------------------------------------------------------


def value_source(key: str, store: ServiceSettingsStore, base: Settings) -> str:
    if key in store.values():
        return "saved"
    # Set in the environment, to something other than the default (an empty
    # DEEPSEEK_API_KEY= in .env changes nothing).
    if key in base.model_fields_set and getattr(base, key) != Settings.model_fields[key].default:
        return "environment"
    return "default"


def describe(
    service: Service, store: ServiceSettingsStore, base: Settings, models: Any = None
) -> dict[str, Any]:
    """A service as the Settings page draws it. Secrets are never included."""

    settings = store.apply(base)
    status = service.status(settings, models)
    check = store.last_check(service, settings) if service.check else None
    state: StatusState = status.state
    summary = status.summary
    if check and not check["ok"] and state == "configured":
        state, summary = "error", check["message"]
    fields = []
    for item in service.fields:
        value = getattr(settings, item.key)
        default = Settings.model_fields[item.key].default
        fields.append(
            {
                "key": item.key,
                "label": item.label,
                "kind": item.kind,
                "help": item.help,
                "placeholder": item.placeholder,
                "options": [
                    {
                        "value": option.value,
                        "label": option.label,
                        "description": option.description,
                        "presets": option.presets,
                    }
                    for option in item.options
                ],
                "min": item.minimum,
                "max": item.maximum,
                "step": item.step,
                "required": item.required,
                "pattern": item.pattern,
                "patternMessage": item.pattern_message,
                "shownWhen": (
                    {"key": item.shown_when[0], "values": list(item.shown_when[1])}
                    if item.shown_when
                    else None
                ),
                "value": None if item.kind == "secret" else value,
                "default": None if item.kind == "secret" else default,
                "isSet": bool(value),
                "hint": secret_hint(value) if item.kind == "secret" else None,
                "source": value_source(item.key, store, base),
                "envVar": item.key.upper(),
            }
        )
    return {
        "id": service.id,
        "title": service.title,
        "description": service.description,
        "note": service.note,
        "fields": fields,
        "canTest": service.check is not None,
        "status": {
            "state": state,
            "summary": summary,
            "checkedAt": check["checkedAt"] if check else None,
            "check": (
                {"ok": check["ok"], "message": check["message"], "warning": check["warning"]}
                if check
                else None
            ),
        },
    }


def draft_settings(
    service: Service, store: ServiceSettingsStore, base: Settings, draft: dict[str, Any]
) -> Settings:
    """Settings in use now, with a service's unsaved values on top (for a test)."""

    for key in draft:
        if key not in service.keys():  # noqa: SIM118 (a tuple)
            raise KeyError(key)
    return store.apply(base, draft=draft)
