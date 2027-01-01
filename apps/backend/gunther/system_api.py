"""Service health, workspace bootstrap, mobile gateway and device pairing routes."""

import asyncio
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import QueryParams
from starlette.requests import HTTPConnection

from gunther import relay_tunnel, speech_registry
from gunther.api_common import _service
from gunther.device_auth import (
    WORKSPACE_PROTOCOL_VERSION,
    AuthPrincipal,
    DeviceAuthError,
    PairedDeviceNotFoundError,
    PairedDeviceView,
    PairingAlreadyUsedError,
    PairingCodeInvalidError,
    PairingExpiredError,
    PairingNotFoundError,
    parse_bearer_authorization,
)
from gunther.mobile_gateway_pki import normalize_public_https_origin
from gunther.mobile_gateway_runtime import MobileGatewaySnapshot
from gunther.pairing_exchange_guard import PairingExchangeRejected
from gunther.schemas import (
    ApiModel,
    CreateDevicePairingInput,
    DeviceCredentialOut,
    DevicePairingSessionOut,
    ExchangeDevicePairingInput,
    HealthOut,
    MediaTicketOut,
    MobileGatewayStatusOut,
    MobileRelaySettingsOut,
    MobileRelayTestOut,
    PairedDeviceOut,
    SaveMobileRelayInput,
    WorkspaceBootstrapOut,
)
from gunther.service_settings import ServiceSettingsError
from gunther.transcription import sensevoice_health

router = APIRouter()


PAIRING_EXCHANGE_MAX_BYTES = 16 * 1024


PAIRING_EXCHANGE_READ_TIMEOUT_SECONDS = 5.0


async def _read_pairing_exchange_body(request: Request) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError as error:
            raise HTTPException(status_code=400, detail="Invalid Content-Length") from error
        if declared_size < 0:
            raise HTTPException(status_code=400, detail="Invalid Content-Length")
        if declared_size > PAIRING_EXCHANGE_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Pairing request is too large")

    body = bytearray()
    try:
        async with asyncio.timeout(PAIRING_EXCHANGE_READ_TIMEOUT_SECONDS):
            async for chunk in request.stream():
                if len(body) + len(chunk) > PAIRING_EXCHANGE_MAX_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail="Pairing request is too large",
                    )
                body.extend(chunk)
    except TimeoutError as error:
        raise HTTPException(status_code=408, detail="Pairing request timed out") from error
    return bytes(body)


def _iso_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    normalized = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return normalized.isoformat().replace("+00:00", "Z")


def _paired_device_out(device: PairedDeviceView) -> PairedDeviceOut:
    return PairedDeviceOut(
        id=device.id,
        workspace_id=device.workspace_id,
        name=device.name,
        platform=device.platform,
        scopes=list(device.scopes),
        created_at=_iso_datetime(device.created_at) or "",
        last_used_at=_iso_datetime(device.last_used_at),
        revoked_at=_iso_datetime(device.revoked_at),
    )


def _principal(request: Request) -> AuthPrincipal:
    principal = getattr(request.state, "auth_principal", None)
    if not isinstance(principal, AuthPrincipal):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return principal


def verified_workspace_id(connection: HTTPConnection, *, require_header: bool) -> str:
    try:
        actual = connection.app.state.device_auth.workspace().workspace_id
    except DeviceAuthError as error:
        raise HTTPException(status_code=503, detail="Workspace identity is unavailable") from error
    if not actual:
        raise HTTPException(status_code=503, detail="Workspace identity is unavailable")
    supplied = connection.headers.getlist("x-gunther-workspace-id")
    if (require_header or supplied) and (len(supplied) != 1 or not supplied[0]):
        raise HTTPException(status_code=400, detail="One X-Gunther-Workspace-Id required")
    if supplied and not secrets.compare_digest(supplied[0].encode(), actual.encode()):
        raise HTTPException(
            status_code=409, detail="Workspace identity changed",
            headers={"X-Gunther-Error-Code": "workspace_identity_mismatch"},
        )
    return actual


def require_sidecar_principal(
    request: Request, *, require_workspace_id: bool = True,
) -> AuthPrincipal:
    principal = _principal(request)
    state = request.app.state
    if not state.allow_sidecar_auth or not (
        principal.kind == "sidecar"
        or (principal.kind == "development" and not state.settings.auth_token)
    ):
        raise HTTPException(status_code=403, detail="Local desktop access required")
    if require_workspace_id or "x-gunther-workspace-id" in request.headers:
        verified_workspace_id(request, require_header=require_workspace_id)
    return principal


class MediaTicketInput(ApiModel):
    path: str


@dataclass(frozen=True)
class _MediaResource:
    method: str
    path: str
    query: tuple[tuple[str, str], ...]
    workspace_id: str


@dataclass(frozen=True)
class _MediaGrant:
    resource: _MediaResource
    principal: AuthPrincipal
    expires: float


def _media_query(params: QueryParams) -> tuple[tuple[str, str], ...]:
    # Keep duplicate keys and blank values visible when comparing a presented URL.
    return tuple(sorted((k, v) for k, v in params.multi_items() if k != "ticket"))


class MediaTicketStore:
    """Per-service, exact-resource grants. Only playback needs repeated range requests."""

    ttl_seconds = 60

    def __init__(self, api_prefix: str = "/api") -> None:
        self._prefix = api_prefix.rstrip("/") + "/"
        self._grants: dict[str, _MediaGrant] = {}
        self._lock = Lock()

    def _prune(self, now: float) -> None:
        # Constant TTL, issued in order under the same lock.
        while self._grants:
            oldest = next(iter(self._grants))
            if self._grants[oldest].expires > now:
                break
            del self._grants[oldest]

    def issue(self, target: str, principal: AuthPrincipal, request: Request) -> MediaTicketOut:
        # Compare the same decoded path that Starlette uses to select a route.
        path, _, query_string = target.partition("?")
        query = QueryParams(query_string)
        parts = path.removeprefix(self._prefix).split("/")
        if (
            not path.startswith(self._prefix) or not target.isprintable() or "#" in target
            or any(c in path for c in "\\%") or any(p in ("", ".", "..") for p in parts)
        ):
            raise ValueError("Invalid media path")
        method = "GET"
        require_header = False
        allowed: set[str] = set()
        match parts:
            case ["recordings", "live"]:
                method = "WEBSOCKET"
                allowed = {
                    "purpose", "context", "recording_id", "protocol", "stream",
                    "sample_rate", "offset_ms",
                }
            case ["knowledge-bases", _, "artifacts", _, "renders", _, _]:
                allowed = {"workspace_id"}
            case ["tools", "runs", _, "files", _]:
                require_header = True
            case ["assets", _] | ["recordings", _]:
                pass
            case _:
                raise ValueError("A media resource path is required")
        if len(query.multi_items()) != len(query) or not allowed.issuperset(query):
            raise ValueError("Invalid media query")
        scope = "transcription:stream" if method == "WEBSOCKET" else "api:access"
        if principal.kind == "development" or not principal.has_scope(scope):
            raise HTTPException(status_code=403, detail="Forbidden")
        workspace_id = verified_workspace_id(request, require_header=require_header)
        if "workspace_id" in allowed and query.get("workspace_id") != workspace_id:
            raise ValueError("Render workspace must match the active workspace")
        resource = _MediaResource(method, path, _media_query(query), workspace_id)
        with self._lock:
            now = time.monotonic()
            self._prune(now)
            ticket = secrets.token_urlsafe(32)
            self._grants[ticket] = _MediaGrant(resource, principal, now + self.ttl_seconds)
            return MediaTicketOut(
                ticket=ticket, expires_at=datetime.now(UTC) + timedelta(seconds=self.ttl_seconds),
            )

    def redeem(self, ticket: str, connection: HTTPConnection) -> AuthPrincipal | None:
        try:
            workspace_id = verified_workspace_id(connection, require_header=False)
        except HTTPException:
            return None
        scope = connection.scope
        method = "WEBSOCKET" if scope["type"] == "websocket" else scope["method"]
        resource = _MediaResource(
            method, scope["path"], _media_query(connection.query_params), workspace_id,
        )
        with self._lock:
            self._prune(time.monotonic())
            grant = self._grants.get(ticket)
            if grant is None or grant.resource != resource:
                return None
            if method == "WEBSOCKET":
                del self._grants[ticket]
            return grant.principal


def authenticate_local_request(connection: HTTPConnection) -> AuthPrincipal | None:
    """HTTP and WebSocket requests may present exactly one credential."""
    state = connection.app.state
    headers = connection.headers
    query = connection.query_params
    bearer = headers.getlist("authorization")
    sidecar = headers.getlist("x-gunther-token")
    tickets = query.getlist("ticket")
    if "token" in query or len(bearer) + len(sidecar) + len(tickets) > 1:
        return None
    if tickets:
        websocket = connection.scope["type"] == "websocket"
        if not websocket and connection.scope["method"] != "GET":
            return None
        principal = state.media_tickets.redeem(tickets[0], connection)
        if principal and principal.kind == "device":
            # A ticket must not extend the life or scope of a revoked credential.
            device = next((
                d for d in state.device_auth.list_devices() if d.id == principal.device_id
            ), None)
            if device is None or device.revoked_at is not None:
                return None
            return AuthPrincipal(kind="device", device_id=device.id, scopes=device.scopes)
        if principal and state.allow_sidecar_auth:
            return principal
        return None
    if bearer:
        token = parse_bearer_authorization(bearer[0])
        try:
            return state.device_auth.authenticate_device(token) if token else None
        except DeviceAuthError:
            return None
    if not state.allow_sidecar_auth:
        return None
    expected = state.settings.auth_token
    if expected and sidecar and secrets.compare_digest(sidecar[0].encode(), expected.encode()):
        return AuthPrincipal(kind="sidecar")
    if not expected and not sidecar:
        return AuthPrincipal(kind="development")
    return None


@router.post("/auth/media-ticket", response_model=MediaTicketOut)
def issue_media_ticket(
    payload: MediaTicketInput, request: Request, response: Response,
) -> MediaTicketOut:
    principal = _principal(request)
    if principal.kind == "development":
        raise HTTPException(status_code=401, detail="Header authentication required")
    response.headers["Cache-Control"] = "no-store"
    try:
        return request.app.state.media_tickets.issue(payload.path, principal, request)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


def _require_sidecar_admin(request: Request) -> None:
    if _principal(request).kind != "sidecar":
        raise HTTPException(status_code=403, detail="Sidecar administrator required")


def _gateway_status_out(snapshot: MobileGatewaySnapshot) -> MobileGatewayStatusOut:
    return MobileGatewayStatusOut(
        enabled=snapshot.enabled,
        running=snapshot.running,
        address=snapshot.address,
        ca_fingerprint=snapshot.ca_fingerprint,
        ca_certificate_pem=snapshot.ca_certificate_pem,
        protocol_version=snapshot.protocol_version,
        error=snapshot.error,
        mode=snapshot.mode,
        phase=snapshot.phase,
        attempt=snapshot.attempt,
        next_retry_at=snapshot.next_retry_at,
        proxy_route=snapshot.proxy_route,
    )


@router.get("/mobile-gateway/status", response_model=MobileGatewayStatusOut)
def mobile_gateway_status(request: Request) -> MobileGatewayStatusOut:
    _require_sidecar_admin(request)
    return _gateway_status_out(request.app.state.mobile_gateway.snapshot())


@router.post("/mobile-gateway/refresh", response_model=MobileGatewayStatusOut)
async def refresh_mobile_gateway(request: Request) -> MobileGatewayStatusOut:
    _require_sidecar_admin(request)
    snapshot = await run_in_threadpool(request.app.state.mobile_gateway.refresh)
    return _gateway_status_out(snapshot)


async def _save_relay_and_refresh(
    request: Request, **changes: str | None
) -> MobileRelaySettingsOut:
    state = request.app.state
    guard = state.pairing_exchange_guard
    store = state.service_settings

    def commit_relay_change():
        with guard.window_transaction():
            # Another relay save may have changed the token binding since preflight.
            store.validate_relay(**changes)
            try:
                state.device_auth.invalidate_active_pairing_sessions()
            except (OSError, SQLAlchemyError):
                raise HTTPException(
                    status_code=503, detail="Existing pairing sessions could not be invalidated"
                ) from None
            guard.close_all_windows()
            return store.save_relay(**changes)

    try:
        await run_in_threadpool(store.validate_relay, **changes)
        settings = await run_in_threadpool(commit_relay_change)
    except ServiceSettingsError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    except OSError:
        raise HTTPException(status_code=503, detail="Relay settings could not be saved") from None

    try:
        await run_in_threadpool(state.mobile_gateway.refresh)
    except OSError:
        raise HTTPException(
            status_code=503,
            detail="Relay settings were saved, but the mobile gateway could not refresh",
        ) from None
    return MobileRelaySettingsOut.model_validate(settings)


@router.get("/mobile-gateway/relay", response_model=MobileRelaySettingsOut)
def mobile_relay_settings(request: Request) -> MobileRelaySettingsOut:
    _require_sidecar_admin(request)
    return MobileRelaySettingsOut.model_validate(request.app.state.service_settings.relay_public())


async def _relay_input(request: Request) -> SaveMobileRelayInput:
    _require_sidecar_admin(request)
    # FastAPI's default validation response includes the rejected input.
    try:
        return SaveMobileRelayInput.model_validate_json(await request.body())
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid relay settings") from None


@router.post("/mobile-gateway/relay/test", response_model=MobileRelayTestOut)
async def test_mobile_relay(request: Request) -> MobileRelayTestOut:
    payload = await _relay_input(request)
    if not payload.url or not payload.url.strip():
        raise HTTPException(422, "Enter a relay URL to test.")
    store = request.app.state.service_settings
    try:
        store.validate_relay(url=payload.url, token=payload.token, public_url=payload.public_url)
    except ServiceSettingsError as error:
        raise HTTPException(422, str(error)) from None

    token = payload.token
    if not token:
        # Validation is read-only. Recheck the binding in case of a concurrent save.
        saved = store.relay()
        origin = normalize_public_https_origin(payload.url)
        if not saved or saved["url"] != origin or not saved["token"]:
            raise HTTPException(422, "Enter the relay token for this server address")
        token = saved["token"]
    public_url = payload.public_url if payload.public_url and payload.public_url.strip() else None

    def probe() -> tuple[bool, str, str]:
        endpoint = relay_tunnel.derive_relay_endpoint(payload.url, public_url, "")
        # The worker owns the reservation through tunnel cleanup, even if the
        # requesting client goes away before the worker returns.
        with request.app.state.mobile_gateway.reserve_relay_probe(endpoint, token) as result:
            if result is not None:
                return result
            return relay_tunnel.test_relay_connection(payload.url, token, public_url)

    ok, message, route = await run_in_threadpool(probe)
    return MobileRelayTestOut(ok=ok, message=message, proxy_route=route)


@router.put("/mobile-gateway/relay", response_model=MobileRelaySettingsOut)
async def save_mobile_relay_settings(request: Request) -> MobileRelaySettingsOut:
    payload = await _relay_input(request)
    return await _save_relay_and_refresh(
        request, url=payload.url, token=payload.token, public_url=payload.public_url
    )


@router.delete("/mobile-gateway/relay", response_model=MobileRelaySettingsOut)
async def clear_mobile_relay_settings(request: Request) -> MobileRelaySettingsOut:
    _require_sidecar_admin(request)
    return await _save_relay_and_refresh(request, url=None)


@router.post(
    "/pairing/sessions",
    response_model=DevicePairingSessionOut,
    status_code=status.HTTP_201_CREATED,
)
def create_device_pairing_session(
    payload: CreateDevicePairingInput,
    request: Request,
) -> DevicePairingSessionOut:
    _require_sidecar_admin(request)
    state = request.app.state
    guard = state.pairing_exchange_guard
    with guard.window_transaction():
        pairing = state.device_auth.create_pairing_session(
            tuple(payload.scopes), payload.expires_in_seconds
        )
        guard.open_window(pairing.pairing_id, pairing.expires_at)
    return DevicePairingSessionOut(
        pairing_id=pairing.pairing_id,
        pairing_code=pairing.pairing_code,
        workspace_id=pairing.workspace.workspace_id,
        workspace_name=pairing.workspace.display_name,
        protocol_version=WORKSPACE_PROTOCOL_VERSION,
        scopes=list(pairing.scopes),
        created_at=_iso_datetime(pairing.created_at) or "",
        expires_at=_iso_datetime(pairing.expires_at) or "",
    )


@router.post(
    "/pairing/exchange",
    response_model=DeviceCredentialOut,
    status_code=status.HTTP_201_CREATED,
)
async def exchange_device_pairing(request: Request) -> DeviceCredentialOut:
    guard = request.app.state.pairing_exchange_guard
    if not guard.has_open_window():
        raise HTTPException(
            status_code=410, detail="No active pairing code. Create a new code on the desktop."
        )
    source = request.client.host if request.client is not None else "unknown"
    try:
        with guard.acquire(source):
            body = await _read_pairing_exchange_body(request)
            try:
                payload = ExchangeDevicePairingInput.model_validate_json(body)
            except ValidationError as error:
                raise HTTPException(status_code=422, detail="Invalid pairing request") from error
            try:
                credential = await run_in_threadpool(
                    request.app.state.device_auth.exchange_pairing_code,
                    payload.pairing_id,
                    payload.pairing_code,
                    payload.device_name,
                    payload.platform,
                )
            except PairingNotFoundError as error:
                raise HTTPException(status_code=404, detail="Pairing session not found") from error
            except PairingCodeInvalidError as error:
                raise HTTPException(status_code=401, detail="Pairing code is invalid") from error
            except PairingExpiredError as error:
                raise HTTPException(status_code=410, detail="Pairing code has expired") from error
            except PairingAlreadyUsedError as error:
                raise HTTPException(
                    status_code=409,
                    detail="Pairing code was already used",
                ) from error
            guard.close_window(payload.pairing_id)
    except PairingExchangeRejected as error:
        raise HTTPException(
            status_code=429,
            detail=error.detail,
            headers={"Retry-After": str(error.retry_after_seconds)},
        ) from error

    return DeviceCredentialOut(
        access_token=credential.access_token,
        protocol_version=WORKSPACE_PROTOCOL_VERSION,
        workspace_id=credential.workspace.workspace_id,
        workspace_name=credential.workspace.display_name,
        device=_paired_device_out(credential.device),
    )


@router.get("/devices", response_model=list[PairedDeviceOut])
def paired_devices(request: Request) -> list[PairedDeviceOut]:
    _require_sidecar_admin(request)
    return [_paired_device_out(device) for device in request.app.state.device_auth.list_devices()]


@router.post("/devices/{device_id}/revoke", response_model=PairedDeviceOut)
def revoke_paired_device(device_id: str, request: Request) -> PairedDeviceOut:
    _require_sidecar_admin(request)
    try:
        device = request.app.state.device_auth.revoke_device(device_id)
    except PairedDeviceNotFoundError as error:
        raise HTTPException(status_code=404, detail="Paired device not found") from error
    return _paired_device_out(device)


@router.get("/workspace/bootstrap", response_model=WorkspaceBootstrapOut)
def workspace_bootstrap(request: Request) -> WorkspaceBootstrapOut:
    principal = _principal(request)
    workspace = request.app.state.device_auth.workspace()
    return WorkspaceBootstrapOut(
        workspace_id=workspace.workspace_id,
        workspace_name=workspace.display_name,
        protocol_version=WORKSPACE_PROTOCOL_VERSION,
        minimum_protocol_version=WORKSPACE_PROTOCOL_VERSION,
        auth_kind=principal.kind,
        device_id=principal.device_id,
        scopes=list(principal.scopes),
        capabilities=[
            "capture",
            "recording-upload",
            "live-transcription",
        ],
    )


@router.get("/health", response_model=HealthOut)
async def health(request: Request) -> HealthOut:
    service = _service(request)
    recording, _ = speech_registry.resolve(request.app.state.speech_registry, "recording")
    transcription_mode = "not_configured"
    transcription_provider = "none"
    transcription_model = ""
    if recording is not None:
        transcription_model = recording.model
        if recording.kind == "sensevoice":
            running = await sensevoice_health(recording.base_url)
            transcription_mode = "sensevoice_local" if running else "not_configured"
            transcription_provider = "sensevoice" if running else "none"
            if running:
                transcription_model = str(running.get("model", recording.model))
        elif recording.kind == "qwen":
            transcription_mode, transcription_provider = "qwen", "qwen"
        else:
            transcription_mode, transcription_provider = "compatible", "compatible"
    ocr = request.app.state.ocr_provider
    ocr_provider_name = getattr(ocr, "active_name", None) or ocr.name
    analysis = request.app.state.models.for_role("analysis")
    ask = request.app.state.models.for_role("ask")
    return HealthOut(
        extraction_mode=service.extraction_mode,
        web_search_mode=request.app.state.online_search.mode,
        transcription_mode=transcription_mode,
        transcription_provider=transcription_provider,
        transcription_model=transcription_model,
        summary_mode=(
            request.app.state.lecture_summarizer.model.display
            if request.app.state.lecture_summarizer
            else "off"
        ),
        digest_mode=(
            analysis[0].display
            if analysis and request.app.state.knowledge_service.index.digest_method
            else "off"
        ),
        analysis_model=analysis[0].display if analysis else None,
        ask_model=ask[0].display if ask else None,
        digest_images=request.app.state.knowledge_service.index.digest_vision,
        ocr_mode="local" if ocr.available else "not_configured",
        ocr_provider=ocr_provider_name if ocr.available else "none",
    )
