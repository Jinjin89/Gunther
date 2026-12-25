from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from threading import Thread
from unittest.mock import Mock, patch

import pytest
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from starlette.routing import Route, WebSocketRoute
from test_device_pairing import SIDECAR_HEADERS, create_pairing, exchange_pairing, settings_for

from gunther.database import create_database_engine
from gunther.main import create_app
from gunther.pairing_exchange_guard import PairingExchangeGuard
from gunther.service_settings import ServiceSettingsStore

_STORAGE_ONLY = "Storage settings are only on the desktop"
_ACTIVITY_ONLY = "Activity controls are only on the desktop"
_TRASH_ONLY = "Permanent and bulk trash actions are only on the desktop"
_PROCESSING_ONLY = "Processing administration is only on the desktop"
_HOME_ONLY = "Home is only on the desktop"

_KEY_RESULT_ORIGIN = "/api/knowledge-bases/{base_id}/key-results/origins/{origin_kind}/{origin_id}"
_ARTIFACT = "/api/knowledge-bases/{knowledge_base_id}/artifacts/{artifact_id}"
_ARTIFACT_CONVERSATION = (
    "/api/knowledge-bases/{knowledge_base_id}/artifact-conversations/{conversation_id}"
)


@dataclass(frozen=True)
class OwnerRoute:
    desktop_status: int | None = None
    denial_detail: str | None = None
    body: dict[str, object] | None = None
    path_params: dict[str, str] = field(default_factory=dict)
    query: dict[str, str] = field(default_factory=dict)


# Schema-valid request fixtures reach the owner check before any route effects.
OWNER_ONLY_ROUTES = {
    ("GET", "/api/home/summary"): OwnerRoute(200, _HOME_ONLY),
    ("GET", "/api/home/search"): OwnerRoute(200, _HOME_ONLY, query={"q": "local"}),
    ("GET", "/api/storage"): OwnerRoute(200, _STORAGE_ONLY),
    ("POST", "/api/storage/reveal"): OwnerRoute(200, _STORAGE_ONLY),
    ("GET", "/api/activity"): OwnerRoute(200, _ACTIVITY_ONLY),
    ("POST", "/api/activity/{activity_id}/stop"): OwnerRoute(204, _ACTIVITY_ONLY),
    ("POST", "/api/activity/{activity_id}/dismiss"): (
        OwnerRoute(204, _ACTIVITY_ONLY, path_params={"activity_id": "finished"})
    ),
    ("POST", "/api/activity/clear"): OwnerRoute(204, _ACTIVITY_ONLY),
    ("POST", "/api/knowledge-bases/{library_id}/artifacts/{artifact_id}/trash"): (
        OwnerRoute(404, _TRASH_ONLY)
    ),
    ("POST", "/api/knowledge-bases/{library_id}/artifact-conversations/{conversation_id}/trash"): (
        OwnerRoute(404, _TRASH_ONLY)
    ),
    ("POST", "/api/knowledge-bases/{knowledge_base_id}/trash"): OwnerRoute(200, _TRASH_ONLY),
    ("DELETE", "/api/trash/{kind}/{item_id}"): OwnerRoute(200, _TRASH_ONLY),
    ("DELETE", "/api/trash"): OwnerRoute(200, _TRASH_ONLY),
    ("POST", "/api/sources/{source_id}/reprocess"): OwnerRoute(202, _PROCESSING_ONLY),
    ("POST", "/api/sources/{source_id}/processing/cancel"): OwnerRoute(200, _PROCESSING_ONLY),
    ("GET", "/api/retrieval/status"): OwnerRoute(200, _PROCESSING_ONLY),
    ("GET", "/api/mobile-gateway/status"): OwnerRoute(),
    ("POST", "/api/mobile-gateway/refresh"): OwnerRoute(),
    ("GET", "/api/mobile-gateway/relay"): OwnerRoute(),
    ("PUT", "/api/mobile-gateway/relay"): OwnerRoute(body={}),
    ("DELETE", "/api/mobile-gateway/relay"): OwnerRoute(),
    ("POST", "/api/pairing/sessions"): OwnerRoute(body={}),
    ("GET", "/api/devices"): OwnerRoute(),
    ("POST", "/api/devices/{device_id}/revoke"): OwnerRoute(),
    ("GET", "/api/settings/services"): OwnerRoute(),
    ("PUT", "/api/settings/services/{service_id}"): OwnerRoute(body={}),
    ("POST", "/api/settings/services/{service_id}/test"): OwnerRoute(body={}),
    ("GET", "/api/settings/models"): OwnerRoute(),
    ("POST", "/api/settings/providers"): OwnerRoute(body={}),
    ("PUT", "/api/settings/providers/{provider_id}"): OwnerRoute(body={}),
    ("DELETE", "/api/settings/providers/{provider_id}"): OwnerRoute(),
    ("PUT", "/api/settings/model-roles"): OwnerRoute(body={"roles": {}}),
    ("POST", "/api/settings/providers/test"): OwnerRoute(body={}),
    ("POST", "/api/settings/providers/{provider_id}/test"): OwnerRoute(body={}),
    ("GET", "/api/settings/speech"): OwnerRoute(),
    ("POST", "/api/settings/speech/providers"): OwnerRoute(body={}),
    ("PUT", "/api/settings/speech/providers/{provider_id}"): OwnerRoute(body={}),
    ("DELETE", "/api/settings/speech/providers/{provider_id}"): OwnerRoute(),
    ("PUT", "/api/settings/speech/roles"): OwnerRoute(body={"roles": {}}),
    ("POST", "/api/settings/speech/providers/{provider_id}/test"): OwnerRoute(body={}),
    ("GET", "/api/settings/tts"): OwnerRoute(),
    ("POST", "/api/settings/tts/providers"): OwnerRoute(body={}),
    ("PUT", "/api/settings/tts/providers/{provider_id}"): OwnerRoute(body={}),
    ("DELETE", "/api/settings/tts/providers/{provider_id}"): OwnerRoute(),
    ("PUT", "/api/settings/tts/roles"): OwnerRoute(body={"roles": {}}),
    ("POST", "/api/settings/tts/sample"): OwnerRoute(body={}),
    ("DELETE", "/api/settings/tts/cache"): OwnerRoute(),
    ("POST", "/api/sessions/{session_id}/messages/{message_id}/speech/begin"): OwnerRoute(),
    ("GET", "/api/speech/jobs/{job_id}/parts/{index}"): OwnerRoute(),
    ("GET", "/api/speech/jobs/{job_id}/script"): OwnerRoute(),
    ("GET", "/api/speech/clips/{clip_id}/audio"): OwnerRoute(),
    ("GET", "/api/speech/clips/{clip_id}/script"): OwnerRoute(),
    ("GET", "/api/settings/developer"): OwnerRoute(),
    ("PUT", "/api/settings/developer"): OwnerRoute(body={"traces": False}),
    ("GET", "/api/sessions/{session_id}/messages/{message_id}/trace"): OwnerRoute(),
    ("GET", "/api/developer/logs"): OwnerRoute(),
    ("GET", "/api/developer/jobs"): OwnerRoute(),
    ("GET", "/api/usage/summary"): OwnerRoute(),
    ("GET", "/api/usage/recent"): OwnerRoute(),
    ("DELETE", "/api/usage"): OwnerRoute(),
}

# Review the audience of each registration when adding or moving a route.
ROUTE_AUDIENCES = {
    "public": (("POST", "/api/pairing/exchange"),),
    "paired_device": (
        ("GET", "/api/ask/skills"),
        ("GET", "/api/assertions"),
        ("PATCH", "/api/assertions/{assertion_id}/status"),
        ("GET", "/api/assets/{asset_id}"),
        ("POST", "/api/captures/assets"),
        ("POST", "/api/captures/web"),
        ("GET", "/api/graph"),
        ("GET", "/api/health"),
        ("GET", "/api/inbox"),
        ("GET", "/api/knowledge-bases"),
        ("POST", "/api/knowledge-bases"),
        ("GET", "/api/knowledge-bases/{base_id}/contents"),
        ("POST", "/api/knowledge-bases/{base_id}/contents/move"),
        ("PUT", "/api/knowledge-bases/{base_id}/contents/order"),
        ("GET", "/api/knowledge-bases/{base_id}/key-results"),
        ("POST", "/api/knowledge-bases/{base_id}/key-results"),
        ("POST", "/api/knowledge-bases/{base_id}/key-results/{result_id}/remove"),
        ("POST", "/api/knowledge-bases/{base_id}/key-results/{result_id}/restore"),
        ("POST", "/api/knowledge-bases/{base_id}/key-results/jobs/{job_id}/retry"),
        ("GET", _KEY_RESULT_ORIGIN),
        ("POST", f"{_KEY_RESULT_ORIGIN}/undo"),
        ("GET", "/api/knowledge-bases/{base_id}/key-results/pending-saved-answers"),
        ("GET", "/api/knowledge-bases/{base_id}/topic-suggestions"),
        ("GET", "/api/knowledge-bases/{base_id}/topics"),
        ("POST", "/api/knowledge-bases/{base_id}/topics"),
        ("DELETE", "/api/knowledge-bases/{base_id}/topics/{topic_id}"),
        ("PATCH", "/api/knowledge-bases/{base_id}/topics/{topic_id}"),
        ("POST", "/api/knowledge-bases/{base_id}/topics/{topic_id}/evidence"),
        ("GET", "/api/knowledge-bases/{base_id}/topics/{topic_id}/overview"),
        ("POST", "/api/knowledge-bases/{base_id}/topics/{topic_id}/overview"),
        ("POST", "/api/knowledge-bases/{base_id}/topics/{topic_id}/sources"),
        ("DELETE", "/api/knowledge-bases/{base_id}/topics/{topic_id}/sources/{source_id}"),
        ("PATCH", "/api/knowledge-bases/{knowledge_base_id}"),
        ("GET", "/api/knowledge-bases/{knowledge_base_id}/artifact-conversations"),
        ("POST", "/api/knowledge-bases/{knowledge_base_id}/artifact-conversations"),
        ("GET", _ARTIFACT_CONVERSATION),
        ("PATCH", _ARTIFACT_CONVERSATION),
        ("PATCH", f"{_ARTIFACT_CONVERSATION}/brief"),
        ("POST", f"{_ARTIFACT_CONVERSATION}/messages/stream"),
        ("POST", f"{_ARTIFACT_CONVERSATION}/stop"),
        ("GET", f"{_ARTIFACT_CONVERSATION}/stream"),
        ("PATCH", f"{_ARTIFACT_CONVERSATION}/works/{{work_key}}"),
        ("POST", "/api/knowledge-bases/{knowledge_base_id}/artifact-conversations/import"),
        ("GET", "/api/knowledge-bases/{knowledge_base_id}/artifacts"),
        ("GET", _ARTIFACT),
        ("POST", f"{_ARTIFACT}/audio/stream"),
        ("POST", f"{_ARTIFACT}/check"),
        ("POST", f"{_ARTIFACT}/edits"),
        ("GET", f"{_ARTIFACT}/renders/{{snapshot_id}}/{{name}}"),
        ("POST", f"{_ARTIFACT}/restyle/stream"),
        ("POST", f"{_ARTIFACT}/visual-review/stream"),
        ("POST", "/api/knowledge-bases/{knowledge_base_id}/outputs/build/stream"),
        ("POST", "/api/knowledge-bases/{knowledge_base_id}/overview"),
        ("GET", "/api/knowledge-bases/{knowledge_base_id}/proposals"),
        ("GET", "/api/knowledge-bases/{knowledge_base_id}/sessions"),
        ("POST", "/api/knowledge-bases/{knowledge_base_id}/sessions"),
        ("GET", "/api/knowledge-bases/{knowledge_base_id}/sources"),
        ("GET", "/api/knowledge-bases/{knowledge_base_id}/units"),
        ("POST", "/api/lectures/summarize"),
        ("GET", "/api/models"),
        ("GET", "/api/notes"),
        ("POST", "/api/notes"),
        ("PATCH", "/api/notes/{note_id}"),
        ("POST", "/api/notes/{note_id}/file"),
        ("POST", "/api/notes/{note_id}/trash"),
        ("GET", "/api/output-types"),
        ("GET", "/api/overview"),
        ("PATCH", "/api/proposals/{proposal_id}"),
        ("GET", "/api/recordings"),
        ("GET", "/api/recordings/{recording_id}"),
        ("PATCH", "/api/recordings/{recording_id}/checkpoint"),
        ("PUT", "/api/recordings/{recording_id}/chunks"),
        ("POST", "/api/recordings/{recording_id}/complete"),
        ("GET", "/api/recordings/{recording_id}/metadata"),
        ("POST", "/api/recordings/{recording_id}/paragraphs"),
        ("POST", "/api/recordings/{recording_id}/relisten"),
        ("GET", "/api/recordings/{recording_id}/transcribe-again"),
        ("POST", "/api/recordings/{recording_id}/transcribe-again"),
        ("WEBSOCKET", "/api/recordings/live"),
        ("POST", "/api/recordings/sessions"),
        ("GET", "/api/search"),
        ("GET", "/api/search/web"),
        ("GET", "/api/sessions/{session_id}"),
        ("PATCH", "/api/sessions/{session_id}"),
        ("POST", "/api/sessions/{session_id}/answer/stop"),
        ("GET", "/api/sessions/{session_id}/answer/stream"),
        ("PATCH", "/api/sessions/{session_id}/brief"),
        ("POST", "/api/sessions/{session_id}/brief/refresh"),
        ("POST", "/api/sessions/{session_id}/file"),
        ("POST", "/api/sessions/{session_id}/messages/{message_id}/branch"),
        ("POST", "/api/sessions/{session_id}/messages/{message_id}/proposal"),
        ("POST", "/api/sessions/{session_id}/messages/stream"),
        ("GET", "/api/sources"),
        ("POST", "/api/sources"),
        ("GET", "/api/sources/{source_id}"),
        ("PATCH", "/api/sources/{source_id}"),
        ("POST", "/api/sources/{source_id}/analysis/retry"),
        ("PATCH", "/api/sources/{source_id}/assertions/status"),
        ("GET", "/api/sources/{source_id}/digest"),
        ("POST", "/api/sources/{source_id}/digest"),
        ("GET", "/api/sources/{source_id}/document"),
        ("POST", "/api/sources/{source_id}/file"),
        ("GET", "/api/sources/{source_id}/paper"),
        ("GET", "/api/sources/{source_id}/processing"),
        ("GET", "/api/sources/{source_id}/structure"),
        ("POST", "/api/sources/{source_id}/trash"),
        ("GET", "/api/trash"),
        ("POST", "/api/trash/{kind}/{item_id}/restore"),
        ("GET", "/api/workspace/bootstrap"),
    ),
    "desktop_owner_only": tuple(OWNER_ONLY_ROUTES),
}



@pytest.fixture
def desktop_and_gateway(tmp_path: Path) -> Iterator[tuple[TestClient, TestClient]]:
    settings = settings_for(tmp_path).model_copy(update={"library_root": tmp_path / "library"})
    guard = PairingExchangeGuard()
    desktop = create_app(settings, background_tasks=False, pairing_exchange_guard=guard)
    gateway = create_app(
        settings,
        allow_sidecar_auth=False,
        background_tasks=False,
        pairing_exchange_guard=guard,
    )
    with TestClient(desktop) as owner, TestClient(gateway) as mobile:
        yield owner, mobile


def test_gateway_route_audiences_match_mounted_routes(tmp_path: Path) -> None:
    gateway = create_app(settings_for(tmp_path), allow_sidecar_auth=False)
    try:
        registered = []
        for context in iter_route_contexts(gateway.routes):
            original = context.original_route
            assert isinstance(original, (Route, WebSocketRoute)), original
            # The context supplies the include prefixes. FastAPI stores included
            # Starlette routes, including WebSockets, on its effective route.
            route = getattr(context, "starlette_route", None) or context
            assert route.path
            if isinstance(original, WebSocketRoute):
                registered.append(("websocket", None, route.path))
            else:
                assert route.methods
                registered.extend(("http", method, route.path) for method in route.methods)
    finally:
        gateway.state.dispose_resources()

    classified = [
        ("websocket", None, path) if method == "WEBSOCKET" else ("http", method, path)
        for routes in ROUTE_AUDIENCES.values()
        for method, path in routes
    ]
    assert len(classified) == len(set(classified)), "Each route must have one audience"
    assert Counter(registered) == Counter(classified)


def test_gateway_hides_the_schema_from_a_paired_device(desktop_and_gateway) -> None:
    desktop, gateway = desktop_and_gateway
    credential = exchange_pairing(gateway, create_pairing(desktop))
    bearer = {"Authorization": f"Bearer {credential['accessToken']}"}

    for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
        assert gateway.get(path, headers=bearer, follow_redirects=False).status_code == 404, path
        assert desktop.get(path, headers=SIDECAR_HEADERS).status_code == 200, path


def test_devices_cannot_run_desktop_administration(desktop_and_gateway, monkeypatch) -> None:
    desktop, gateway = desktop_and_gateway
    credential = exchange_pairing(gateway, create_pairing(desktop))
    workspace = {"X-Gunther-Workspace-Id": str(credential["workspaceId"])}
    bearer = {**workspace, "Authorization": f"Bearer {credential['accessToken']}"}
    owner = {**workspace, **SIDECAR_HEADERS}
    open_folder = Mock()
    monkeypatch.setattr("gunther.storage_api.open_folder", open_folder)

    library = desktop.post(
        "/api/knowledge-bases",
        headers=owner,
        json={"title": "Notes", "question": "What is here?", "description": "Saved notes."},
    )
    assert library.status_code == 201
    library_id = library.json()["id"]
    created = desktop.post(
        "/api/sources", headers=owner,
        json={"title": "A note", "kind": "note", "content": "A source for the processing check."},
    )
    assert created.status_code == 201
    source_id = created.json()["source"]["id"]

    stop = Mock()
    for client in (desktop, gateway):
        activity = client.app.state.activity
        activity.track("running", "answer", "Running", "", open=None, stop=stop)
        activity.track("finished", "answer", "Finished", "", open=None, stop=None).done("Finished")

    path_params = {
        "activity_id": "running",
        "artifact_id": "missing",
        "clip_id": "missing",
        "conversation_id": "missing",
        "device_id": "missing",
        "index": "0",
        "item_id": library_id,
        "job_id": "missing",
        "kind": "library",
        "knowledge_base_id": library_id,
        "library_id": library_id,
        "message_id": "missing",
        "provider_id": "missing",
        "service_id": "missing",
        "session_id": "missing",
        "source_id": source_id,
    }
    source_path = f"/api/sources/{source_id}"
    routes = [
        (method, template.format_map(path_params | case.path_params), case)
        for (method, template), case in OWNER_ONLY_ROUTES.items()
    ]

    for client in (gateway, desktop):
        for method, path, case in routes:
            response = client.request(
                method, path, headers=bearer, params=case.query, json=case.body,
                follow_redirects=False,
            )
            assert response.status_code == 403, (method, path)
            if case.denial_detail is not None:
                assert response.json() == {"detail": case.denial_detail}
        assert client.get(f"{source_path}/processing", headers=bearer).status_code == 200
    open_folder.assert_not_called()
    stop.assert_not_called()

    for method, path, case in routes:
        if case.desktop_status is not None:
            response = desktop.request(
                method, path, headers=owner, params=case.query, json=case.body,
            )
            assert response.status_code == case.desktop_status, (method, path)
    open_folder.assert_called_once_with(desktop.app.state.library_folders.root)
    stop.assert_called_once_with()


def test_pairing_window_is_shared_between_desktop_and_gateway(desktop_and_gateway) -> None:
    desktop, gateway = desktop_and_gateway
    guard = desktop.app.state.pairing_exchange_guard
    assert gateway.app.state.pairing_exchange_guard is guard

    exchange_path = "/api/pairing/exchange"
    with patch.object(guard, "acquire", wraps=guard.acquire) as acquire:
        assert gateway.post(exchange_path, json={}).status_code == 410
        acquire.assert_not_called()

    first = create_pairing(desktop)
    second = create_pairing(desktop)
    exchange_pairing(gateway, first)
    replay = {
        "pairingId": first["pairingId"],
        "pairingCode": first["pairingCode"],
        "deviceName": "Paired phone",
        "platform": "android",
    }
    assert gateway.post(exchange_path, json=replay).status_code == 409

    exchange_pairing(gateway, second)
    assert gateway.post(exchange_path, json=replay).status_code == 410
    assert not guard.has_open_window()


def test_pairing_guard_prunes_expiry_and_keeps_other_windows() -> None:
    guard = PairingExchangeGuard()
    now = datetime(2030, 1, 1, tzinfo=UTC)
    assert not guard.has_open_window(now)

    expiry = now + timedelta(seconds=30)
    guard.open_window("short", expiry.replace(tzinfo=None))
    offset = timezone(timedelta(hours=3))
    guard.open_window("long", (expiry + timedelta(minutes=1)).astimezone(offset))
    assert guard.has_open_window(now.replace(tzinfo=None))
    assert guard.has_open_window(expiry)

    guard.close_window("long")
    assert not guard.has_open_window(now)
    guard.open_window("short", expiry)
    assert not guard.has_open_window(expiry.replace(tzinfo=None))


def test_pairing_guard_can_close_all_windows_and_accept_new_ones() -> None:
    guard = PairingExchangeGuard()
    now = datetime(2030, 1, 1, tzinfo=UTC)
    expiry = now + timedelta(minutes=2)
    guard.open_window("first", expiry)
    guard.open_window("second", expiry)
    assert guard.has_open_window(now)

    guard.close_all_windows()
    assert not guard.has_open_window(now)
    guard.close_all_windows()
    guard.open_window("next", expiry)
    assert guard.has_open_window(now)


def test_pairing_window_transaction_allows_nested_guard_updates() -> None:
    guard = PairingExchangeGuard()
    now = datetime(2030, 1, 1, tzinfo=UTC)
    states: list[bool] = []

    def update_windows() -> None:
        with guard.window_transaction():
            guard.open_window("pairing", now + timedelta(minutes=1))
            states.append(guard.has_open_window(now))
            guard.close_all_windows()
            states.append(guard.has_open_window(now))

    # Bound the wait so a non-reentrant lock regression fails instead of hanging the suite.
    worker = Thread(target=update_windows, daemon=True)
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive(), "Nested pairing updates did not release the guard"
    assert states == [True, False]


@pytest.mark.parametrize(
    ("failure_path", "error_type"),
    [
        pytest.param(
            "gunther.main.DeviceAuthService.active_pairing_windows", RuntimeError,
            id="pairing-window-read",
        ),
        pytest.param("gunther.main._connect_models", KeyboardInterrupt, id="model-refresh"),
    ],
)
def test_create_app_disposes_after_construction_failure(
    tmp_path: Path, failure_path: str, error_type: type[BaseException],
) -> None:
    settings = settings_for(tmp_path)
    engine = create_database_engine(settings.database_url)
    store = ServiceSettingsStore(None)
    existing_listener = Mock()
    store.subscribe(existing_listener)

    with (
        patch("gunther.main.create_database_engine", return_value=engine),
        patch.object(engine, "dispose", wraps=engine.dispose) as dispose,
        patch(failure_path, side_effect=error_type("construction interrupted")),
        pytest.raises(error_type, match="construction interrupted"),
    ):
        create_app(settings, allow_sidecar_auth=False, service_settings=store)

    dispose.assert_called_once_with()
    assert store._listeners == [existing_listener]


def test_dispose_resources_releases_unstarted_gateways(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    store = ServiceSettingsStore(None)
    desktop = create_app(settings, background_tasks=False, service_settings=store)
    with TestClient(desktop):
        assert len(store._listeners) == 1
        for _ in range(3):
            gateway = create_app(settings, allow_sidecar_auth=False, service_settings=store)
            assert len(store._listeners) == 2
            listener = store._listeners[-1]
            engine = gateway.state.knowledge_service.sessions.kw["bind"]

            with patch.object(engine, "dispose", wraps=engine.dispose) as dispose:
                gateway.state.dispose_resources()
                gateway.state.dispose_resources()
                dispose.assert_called_once_with()
            assert len(store._listeners) == 1

            # A settings write can already have captured the callback at disposal time.
            with patch("gunther.main._connect_models") as connect:
                listener()
                connect.assert_not_called()

    assert not store._listeners


def test_startup_restores_only_unexpired_unused_pairing_windows(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    with TestClient(create_app(settings, background_tasks=False)) as desktop:
        active = create_pairing(desktop)
        exchange_pairing(desktop, create_pairing(desktop))
        desktop.app.state.device_auth.create_pairing_session(("api:access",), ttl_seconds=0)

    guard = PairingExchangeGuard()
    guard.open_window("stale", datetime.now(UTC) + timedelta(minutes=1))
    restarted = create_app(
        settings, allow_sidecar_auth=False, background_tasks=False, pairing_exchange_guard=guard,
    )
    with TestClient(restarted) as gateway:
        assert restarted.state.pairing_exchange_guard is guard
        assert guard.has_open_window()
        windows = restarted.state.device_auth.active_pairing_windows()
        assert [pairing_id for pairing_id, _ in windows] == [active["pairingId"]]
        exchange_pairing(gateway, active)
        assert not guard.has_open_window()
