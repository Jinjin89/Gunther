import hashlib
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import gunther.desktop_server as desktop_server
from gunther.config import Settings
from gunther.desktop_server import (
    READY_TOKEN_DIR_NAME,
    DesktopInstanceAlreadyRunningError,
    _acquire_instance_lock,
    _bind_loopback_socket,
    _ready_token_path,
    _secure_data_tree,
    _write_launch_token,
)
from gunther.device_auth import DeviceAuthError
from gunther.main import create_app, require_sidecar_principal
from gunther.models import Asset

TOKEN = "test-token-with-at-least-256-bits-of-placeholder-entropy-000000000000"
ALLOWED_ORIGIN = "http://tauri.localhost"
EVIL_ORIGIN = "https://evil.example"


def make_client(tmp_path: Path, auth_token: str | None = TOKEN) -> TestClient:
    settings = Settings(
        database_url=f"sqlite+pysqlite:///{tmp_path / 'gunther.sqlite'}",
        assets_dir=tmp_path / "assets",
        recordings_dir=tmp_path / "recordings",
        deepseek_api_key=None,
        stt_provider="compatible",
        auth_token=auth_token,
        cors_origins=[ALLOWED_ORIGIN],
    )
    return TestClient(create_app(settings))


def test_desktop_helper_rotates_a_private_256_bit_launch_token(tmp_path: Path) -> None:
    first_nonce = "a" * 64
    second_nonce = "b" * 64
    first = _write_launch_token(tmp_path, first_nonce)
    token_path = _ready_token_path(tmp_path, first_nonce)
    assert token_path.read_text(encoding="utf-8") == f"{first_nonce}\n{first}\n"
    assert len(first) >= 43
    assert token_path.stat().st_mode & 0o777 == 0o600

    second = _write_launch_token(tmp_path, second_nonce)
    assert second != first
    second_path = _ready_token_path(tmp_path, second_nonce)
    assert second_path.read_text(encoding="utf-8") == f"{second_nonce}\n{second}\n"
    assert token_path.read_text(encoding="utf-8") == f"{first_nonce}\n{first}\n"
    assert second_path.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / READY_TOKEN_DIR_NAME).stat().st_mode & 0o777 == 0o700


def test_launch_token_never_overwrites_the_same_nonce_or_follows_a_symlink(
    tmp_path: Path,
) -> None:
    nonce = "c" * 64
    _write_launch_token(tmp_path, nonce, "A" * 43)
    with pytest.raises(FileExistsError):
        _write_launch_token(tmp_path, nonce, "B" * 43)
    assert _ready_token_path(tmp_path, nonce).read_text(encoding="utf-8") == (
        f"{nonce}\n{'A' * 43}\n"
    )

    symlink_nonce = "d" * 64
    target = tmp_path / "outside-token"
    target.write_text("untouched", encoding="utf-8")
    _ready_token_path(tmp_path, symlink_nonce).symlink_to(target)
    with pytest.raises(OSError):
        _write_launch_token(tmp_path, symlink_nonce, "C" * 43)
    assert target.read_text(encoding="utf-8") == "untouched"


def test_instance_lock_and_prebound_socket_fail_closed_without_touching_owner(
    tmp_path: Path,
) -> None:
    first_lock = _acquire_instance_lock(tmp_path)
    listener = _bind_loopback_socket(0)
    try:
        with pytest.raises(DesktopInstanceAlreadyRunningError):
            _acquire_instance_lock(tmp_path)
        port = listener.getsockname()[1]
        with pytest.raises(OSError):
            _bind_loopback_socket(port)
        assert listener.getsockname() == ("127.0.0.1", port)
    finally:
        listener.close()
        first_lock.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission contract")
def test_private_data_tree_hardens_existing_history_and_rejects_symlinks(
    tmp_path: Path,
) -> None:
    assets = tmp_path / "assets" / "originals"
    recordings = tmp_path / "recordings"
    assets.mkdir(parents=True)
    recordings.mkdir()
    database = tmp_path / "gunther.sqlite"
    original = assets / "paper.pdf"
    recording = recordings / "lecture.wav"
    log = tmp_path / "backend.log"
    for path in (database, original, recording, log):
        path.write_bytes(b"private")
        path.chmod(0o666)
    assets.chmod(0o755)

    _secure_data_tree(tmp_path)

    for directory in (tmp_path, tmp_path / "assets", assets, recordings):
        assert directory.stat().st_mode & 0o777 == 0o700
    for path in (database, original, recording, log):
        assert path.stat().st_mode & 0o777 == 0o600

    outside = tmp_path / "outside"
    outside.write_text("outside", encoding="utf-8")
    link = tmp_path / "linked"
    link.symlink_to(outside)
    with pytest.raises(RuntimeError, match="symlink"):
        _secure_data_tree(tmp_path)
    assert outside.read_text(encoding="utf-8") == "outside"


def test_main_does_not_publish_a_token_when_loopback_prebind_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "gunther-backend",
            "--data-dir",
            str(tmp_path),
            "--port",
            "0",
            "--launch-nonce",
            "e" * 64,
            "--disable-mobile-gateway",
        ],
    )
    monkeypatch.setattr(
        desktop_server,
        "_bind_loopback_socket",
        lambda _port: (_ for _ in ()).throw(OSError("occupied")),
    )
    # Logging stays as pytest set it up: no log folder, no process-wide hooks.
    monkeypatch.setattr(desktop_server.app_log, "configure", lambda _folder: None)
    previous_umask = os.umask(0o077)
    os.umask(previous_umask)
    try:
        with (
            caplog.at_level(logging.CRITICAL, logger="gunther.desktop_server"),
            pytest.raises(SystemExit) as stopped,
        ):
            desktop_server.main()
    finally:
        os.umask(previous_umask)
    assert stopped.value.code == 1
    # The line the app reads to say why the service stopped.
    assert "knowledge service stopped: OSError: occupied" in caplog.text
    assert not (tmp_path / READY_TOKEN_DIR_NAME).exists()


def test_real_helper_isolated_launch_does_not_disturb_first_instance(tmp_path: Path) -> None:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    probe.listen()
    port = probe.getsockname()[1]
    occupied_dir = tmp_path / "occupied"
    occupied_nonce = "0" * 64
    occupied = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "gunther.desktop_server",
            "--data-dir",
            str(occupied_dir),
            "--port",
            str(port),
            "--disable-mobile-gateway",
            "--launch-nonce",
            occupied_nonce,
        ],
        cwd=Path(desktop_server.__file__).resolve().parents[1],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert occupied.wait(timeout=5) != 0
    assert not _ready_token_path(occupied_dir, occupied_nonce).exists()
    probe.settimeout(0.1)
    with pytest.raises(TimeoutError):
        probe.accept()
    probe.close()
    data_dir = tmp_path / "first"
    first_nonce = "1" * 64
    second_nonce = "2" * 64
    arguments = [
        sys.executable,
        "-m",
        "gunther.desktop_server",
        "--data-dir",
        str(data_dir),
        "--port",
        str(port),
        "--disable-mobile-gateway",
    ]
    first = subprocess.Popen(
        [*arguments, "--launch-nonce", first_nonce],
        cwd=Path(desktop_server.__file__).resolve().parents[1],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    first_token_path = _ready_token_path(data_dir, first_nonce)
    try:
        deadline = time.monotonic() + 10
        while not first_token_path.exists() and time.monotonic() < deadline:
            assert first.poll() is None
            time.sleep(0.05)
        lines = first_token_path.read_text(encoding="utf-8").splitlines()
        assert lines[0] == first_nonce
        token = lines[1]

        second = subprocess.Popen(
            [*arguments, "--launch-nonce", second_nonce],
            cwd=Path(desktop_server.__file__).resolve().parents[1],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert second.wait(timeout=5) != 0
        finally:
            if second.poll() is None:
                second.terminate()
                second.wait(timeout=5)

        assert not _ready_token_path(data_dir, second_nonce).exists()
        assert first_token_path.read_text(encoding="utf-8").splitlines()[1] == token
        response = httpx.get(
            f"http://127.0.0.1:{port}/api/health",
            headers={"X-Gunther-Token": token},
            timeout=3,
        )
        assert response.status_code == 200
        assert first.poll() is None
    finally:
        first.terminate()
        first.wait(timeout=10)


def test_helper_stops_when_the_desktop_shell_goes_away(tmp_path: Path) -> None:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    nonce = "3" * 64
    helper = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "gunther.desktop_server",
            "--data-dir",
            str(tmp_path),
            "--port",
            str(port),
            "--disable-mobile-gateway",
            "--exit-when-stdin-closes",
            "--launch-nonce",
            nonce,
        ],
        cwd=Path(desktop_server.__file__).resolve().parents[1],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    token_path = _ready_token_path(tmp_path, nonce)
    try:
        deadline = time.monotonic() + 10
        while not token_path.exists() and time.monotonic() < deadline:
            assert helper.poll() is None
            time.sleep(0.05)
        assert token_path.exists()
        assert helper.stdin is not None
        helper.stdin.close()
        assert helper.wait(timeout=10) == 0
        assert not token_path.exists()
    finally:
        if helper.poll() is None:
            helper.kill()
            helper.wait(timeout=5)


@pytest.mark.skipif(
    not os.environ.get("GUNTHER_FROZEN_HELPER"),
    reason="set GUNTHER_FROZEN_HELPER to validate a release helper",
)
def test_frozen_helper_publishes_private_nonce_bound_readiness(tmp_path: Path) -> None:
    executable = Path(os.environ["GUNTHER_FROZEN_HELPER"])
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    nonce = "f" * 64
    process = subprocess.Popen(
        [
            str(executable),
            "--data-dir",
            str(tmp_path),
            "--port",
            str(port),
            "--disable-mobile-gateway",
            "--launch-nonce",
            nonce,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    token_path = _ready_token_path(tmp_path, nonce)
    try:
        deadline = time.monotonic() + 15
        while not token_path.exists() and time.monotonic() < deadline:
            assert process.poll() is None
            time.sleep(0.05)
        token = token_path.read_text(encoding="utf-8").splitlines()[1]
        response = httpx.get(
            f"http://127.0.0.1:{port}/api/health",
            headers={"X-Gunther-Token": token},
            timeout=3,
        )
        assert response.status_code == 200
        if os.name != "nt":
            for root, directory_names, file_names in os.walk(tmp_path):
                root_path = Path(root)
                assert root_path.stat().st_mode & 0o777 == 0o700
                for name in directory_names:
                    assert (root_path / name).stat().st_mode & 0o777 == 0o700
                for name in file_names:
                    assert (root_path / name).stat().st_mode & 0o777 == 0o600
    finally:
        if os.name == "nt":
            process.terminate()
        else:
            process.send_signal(signal.SIGINT)
        process.wait(timeout=10)
    assert not token_path.exists()


def test_configured_token_requires_constant_boundary_on_http(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        assert client.get("/api/health").status_code == 401
        assert client.get("/api/health", headers={"X-Gunther-Token": "wrong"}).status_code == 401
        assert client.get("/api/health?token=wrong").status_code == 401

        response = client.get("/api/health", headers={"X-Gunther-Token": TOKEN})
        assert response.status_code == 200
        assert response.json()["status"] == "ok"
        assert "token" not in response.text.lower()

        assert client.get(f"/api/health?token={TOKEN}").status_code == 401
        assert client.get(
            f"/api/health?token={TOKEN}", headers={"X-Gunther-Token": TOKEN},
        ).status_code == 401


def test_tokenless_service_rejects_an_unexpected_token(tmp_path: Path) -> None:
    with make_client(tmp_path, auth_token=None) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/health", headers={"X-Gunther-Token": TOKEN}).status_code == 401
        assert client.get(f"/api/health?token={TOKEN}").status_code == 401


def test_origin_is_enforced_before_a_browser_can_write(tmp_path: Path) -> None:
    payload = {
        "title": "Must not be created",
        "question": "Can an untrusted web page write here?",
        "description": "Origin protection test",
    }
    with make_client(tmp_path) as client:
        rejected = client.post(
            "/api/knowledge-bases",
            json=payload,
            headers={"X-Gunther-Token": TOKEN, "Origin": EVIL_ORIGIN},
        )
        assert rejected.status_code == 403

        listed = client.get(
            "/api/knowledge-bases",
            headers={"X-Gunther-Token": TOKEN},
        )
        assert listed.status_code == 200
        assert listed.json() == []

        accepted = client.post(
            "/api/knowledge-bases",
            json={**payload, "title": "Allowed capture"},
            headers={"X-Gunther-Token": TOKEN, "Origin": ALLOWED_ORIGIN},
        )
        assert accepted.status_code == 201

        preflight = client.options(
            "/api/knowledge-bases",
            headers={
                "Origin": ALLOWED_ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "X-Gunther-Token, Content-Type",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers["access-control-allow-origin"] == ALLOWED_ORIGIN

        evil_preflight = client.options(
            "/api/knowledge-bases",
            headers={"Origin": EVIL_ORIGIN, "Access-Control-Request-Method": "POST"},
        )
        assert evil_preflight.status_code == 403


@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/api/recordings/live", {"Origin": ALLOWED_ORIGIN}),
        ("/api/recordings/live?token=wrong", {"Origin": ALLOWED_ORIGIN}),
        (f"/api/recordings/live?token={TOKEN}", {"Origin": ALLOWED_ORIGIN}),
        (f"/api/recordings/live?token={TOKEN}", {"Origin": EVIL_ORIGIN}),
    ],
)
def test_websocket_rejects_missing_or_wrong_token_and_origin(
    tmp_path: Path,
    path: str,
    headers: dict[str, str],
) -> None:
    with (
        make_client(tmp_path) as client,
        pytest.raises(WebSocketDisconnect) as rejected,
        client.websocket_connect(path, headers=headers),
    ):
        pass
    assert rejected.value.code == 1008


def test_websocket_ticket_is_scoped_to_live_and_single_use(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        path = "/api/recordings/live"
        headers = {"Origin": ALLOWED_ORIGIN}
        ticket = _ticket(client, path)
        assert client.get(f"{path}?ticket={ticket}").status_code == 401
        url = f"{path}?ticket={ticket}"
        with pytest.raises(WebSocketDisconnect) as rejected, client.websocket_connect(
            url, headers={"Origin": EVIL_ORIGIN},
        ):
            pass
        assert rejected.value.code == 1008
        with client.websocket_connect(url, headers=headers) as websocket:
            event = websocket.receive_json()
            assert event["type"] == "service.error"
            assert event["code"] == "not_configured"
        with pytest.raises(WebSocketDisconnect) as replay, client.websocket_connect(url):
            pass
        assert replay.value.code == 1008
        with client.websocket_connect(path, headers={"X-Gunther-Token": TOKEN}) as websocket:
            assert websocket.receive_json()["code"] == "not_configured"


def test_tokenless_websocket_rejects_an_unexpected_token(tmp_path: Path) -> None:
    with (
        make_client(tmp_path, auth_token=None) as client,
        pytest.raises(WebSocketDisconnect) as rejected,
        client.websocket_connect(f"/api/recordings/live?token={TOKEN}"),
    ):
        pass
    assert rejected.value.code == 1008


@pytest.mark.skipif(os.name == "nt", reason="TIME_WAIT reuse is a POSIX rule")
def test_the_port_is_free_again_right_after_the_last_service_quit() -> None:
    # A service that served a request and quit leaves that connection in TIME_WAIT.
    first = _bind_loopback_socket(0)
    port = first.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port))
    served, _ = first.accept()
    served.close()  # the service closes first, so the waiting is on its side
    client.recv(1)
    client.close()
    first.close()

    reopened = _bind_loopback_socket(port)
    try:
        # Another program listening there is still refused.
        with pytest.raises(OSError):
            _bind_loopback_socket(port)
    finally:
        reopened.close()


def test_the_ready_file_names_the_port(tmp_path: Path) -> None:
    nonce = "f" * 64
    token = _write_launch_token(tmp_path, nonce, port=41234)
    assert _ready_token_path(tmp_path, nonce).read_text(encoding="utf-8") == (
        f"{nonce}\n{token}\n41234\n"
    )


def test_another_program_on_the_port_is_left_alone() -> None:
    other = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    other.bind(("127.0.0.1", 0))
    other.listen()
    taken = other.getsockname()[1]
    try:
        listener = desktop_server._bind_loopback_socket_or_any(taken)
        try:
            assert listener.getsockname()[1] not in {0, taken}
        finally:
            listener.close()
        # The other program still has its port.
        assert other.getsockname()[1] == taken
    finally:
        other.close()


def test_the_service_stops_when_its_app_is_gone_even_if_busy() -> None:
    class Server:
        should_exit = False

    server = Server()
    exited = threading.Event()
    desktop_server._stop_when_app_is_gone(
        server,  # type: ignore[arg-type]
        parent_pid=-1,  # never our parent: the app is gone
        stdin_fd=None,
        poll_seconds=0.05,
        forced_after=0.2,
        exit_now=lambda _code: exited.set(),
    )
    deadline = time.monotonic() + 5
    while not server.should_exit and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.should_exit
    # Work still running after the grace period is cut off.
    assert exited.wait(5)


def test_a_launched_service_names_its_process_and_stops_when_the_app_closes(
    tmp_path: Path,
) -> None:
    nonce = "3" * 64
    helper = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "gunther.desktop_server",
            "--data-dir",
            str(tmp_path),
            "--port",
            "0",
            "--disable-mobile-gateway",
            "--launch-nonce",
            nonce,
            "--exit-when-stdin-closes",
        ],
        cwd=Path(desktop_server.__file__).resolve().parents[1],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        ready = _ready_token_path(tmp_path, nonce)
        deadline = time.monotonic() + 60
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert ready.exists()
        owner = json.loads((tmp_path / desktop_server.OWNER_FILE_NAME).read_text("utf-8"))
        assert owner == {"pid": helper.pid}
        assert helper.stdin is not None
        helper.stdin.close()  # what the OS does when the app quits or is force-quit
        assert helper.wait(timeout=desktop_server.FORCED_STOP_SECONDS + 5) == 0
        assert not (tmp_path / desktop_server.OWNER_FILE_NAME).exists()
    finally:
        if helper.poll() is None:
            helper.kill()


def _ticket(client: TestClient, path: str, headers: dict[str, str] | None = None) -> str:
    response = client.post(
        "/api/auth/media-ticket", headers=headers or {"X-Gunther-Token": TOKEN},
        json={"path": path},
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["expiresAt"] and TOKEN not in response.text
    return response.json()["ticket"]


def _asset_path(client: TestClient, relative: str = "original.txt") -> str:
    root = client.app.state.settings.assets_dir
    stored = root / relative
    stored.parent.mkdir(parents=True, exist_ok=True)
    data = b"verified file"
    stored.write_bytes(data)
    asset_id = "ast_" + "a" * 32
    with client.app.state.knowledge_service.sessions.begin() as session:
        session.add(Asset(
            id=asset_id, content_hash=hashlib.sha256(data).hexdigest(),
            relative_path=relative, size_bytes=len(data), media_type="text/plain",
            original_name=stored.name,
        ))
    return f"/api/assets/{asset_id}"


def test_media_tickets_are_exact_get_only_and_expire(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    now = 1000
    monkeypatch.setattr("gunther.system_api.time", SimpleNamespace(monotonic=lambda: now))
    with make_client(tmp_path) as client:
        path = _asset_path(client)
        headers = {"X-Gunther-Token": TOKEN}
        assert client.get(path, headers=headers).content == b"verified file"
        assert client.get(f"{path}?token={TOKEN}").status_code == 401
        assert client.post("/api/auth/media-ticket", json={"path": path}).status_code == 401
        ticket = _ticket(client, path)
        url = f"{path}?ticket={ticket}"
        assert client.get(url).content == b"verified file"
        assert client.get(url, headers={"Range": "bytes=0-2"}).content == b"ver"
        assert client.post(url).status_code == 401
        assert client.get(f"{path}b?ticket={ticket}").status_code == 401
        assert client.get(f"/api/health?ticket={ticket}").status_code == 401
        assert client.get(url, headers=headers).status_code == 401
        assert client.get(f"{url}&ticket={ticket}").status_code == 401
        assert client.get(f"{url}&token={TOKEN}").status_code == 401
        now += 59
        assert client.get(url).status_code == 200
        now += 1
        assert client.get(url).status_code == 401


def test_live_ticket_binds_all_recording_parameters_before_consumption(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        path = "/api/recordings/live"
        query = "purpose=dictation&context=two%20words&recording_id=rec_a&stream=true"
        ticket = _ticket(client, f"{path}?{query}")
        headers = {"Origin": ALLOWED_ORIGIN}
        for changed in (
            query.replace("dictation", "recording"),
            query.replace("two", "three"),
            query.replace("rec_a", "rec_b"),
            query + "&purpose=recording",
            query + "&offset_ms=1",
            "",
        ):
            with pytest.raises(WebSocketDisconnect) as rejected, client.websocket_connect(
                f"{path}?ticket={ticket}&{changed}", headers=headers,
            ):
                pass
            assert rejected.value.code == 1008
        reordered = "stream=true&recording_id=rec_a&context=two+words&purpose=dictation"
        with client.websocket_connect(f"{path}?{reordered}&ticket={ticket}", headers=headers) as ws:
            assert ws.receive_json()["code"] == "not_configured"


def test_media_ticket_allowlist_and_credential_boundary(tmp_path: Path) -> None:
    endpoint = "/api/auth/media-ticket"
    with make_client(tmp_path) as client:
        for path in (
            "/api/health", "/api/assets/", "/api/assets/../health",
            "/api/recordings/one/metadata", "/api/tools/runs/one",
            "/api/recordings/live?context=a&context=b", "/api/tools/runs/one/files/..",
            "/api/recordings/live?ticket=other", "/api/recordings/live?token=other",
            "/api/knowledge-bases/k/artifacts/a/renders/r", "https://example.org/api/assets/a",
        ):
            assert client.post(
                endpoint, headers={"X-Gunther-Token": TOKEN}, json={"path": path},
            ).status_code == 422
        workspace_id = client.app.state.device_auth.workspace().workspace_id
        run = "/api/tools/runs/run/files/data.csv"
        render = "/api/knowledge-bases/k/artifacts/a/renders/snapshot/page.png"
        headers = {"X-Gunther-Token": TOKEN}
        assert client.post(endpoint, headers=headers, json={"path": run}).status_code == 400
        assert client.post(
            endpoint, headers=headers, json={"path": f"{render}?workspace_id=wrong"},
        ).status_code == 422
        headers["X-Gunther-Workspace-Id"] = workspace_id
        for path, query in (
            ("/api/recordings/r", ""), (run, ""), (render, f"?workspace_id={workspace_id}"),
        ):
            ticket = _ticket(client, path + query, headers)
            suffix = f"{query}&ticket={ticket}" if query else f"?ticket={ticket}"
            assert client.get(f"{path}2{suffix}").status_code == 401
            assert client.get(f"{path}{suffix}&workspace_id=wrong").status_code == 401
            if query:
                assert client.get(f"{path}?ticket={ticket}").status_code == 401
                assert client.get(f"{path}?workspace_id=wrong&ticket={ticket}").status_code == 401
            with pytest.raises(WebSocketDisconnect) as wrong_path, client.websocket_connect(
                f"/api/recordings/live?ticket={ticket}",
            ):
                pass
            assert wrong_path.value.code == 1008
    with make_client(tmp_path, auth_token=None) as client:
        assert client.post(endpoint, json={"path": "/api/assets/a"}).status_code == 401


def test_run_file_outside_assets_is_never_downloadable(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        path = _asset_path(client, "../.gunther/runs/run/work/file.txt")
        assert client.get(path, headers={"X-Gunther-Token": TOKEN}).status_code == 404
        assert client.get(f"{path}?ticket={_ticket(client, path)}").status_code == 404


def test_media_ticket_cannot_cross_workspaces(tmp_path: Path, monkeypatch) -> None:
    with make_client(tmp_path) as client:
        auth = client.app.state.device_auth
        path = _asset_path(client)
        ticket = _ticket(client, path)
        other = replace(auth.workspace(), workspace_id="another-workspace")
        monkeypatch.setattr(auth, "workspace", lambda: other)
        assert client.get(f"{path}?ticket={ticket}").status_code == 401


@pytest.mark.parametrize("token", [TOKEN, None])
def test_local_access_requires_one_verified_workspace(tmp_path: Path, monkeypatch, token) -> None:
    with make_client(tmp_path, auth_token=token) as client:
        @client.app.get("/api/guarded")
        def guarded(request: Request):
            return require_sidecar_principal(request).kind

        auth = client.app.state.device_auth
        credential = [("X-Gunther-Token", token)] if token else []
        workspace = [("X-Gunther-Workspace-Id", auth.workspace().workspace_id)]
        path = "/api/guarded"
        assert client.get(path, headers=credential).status_code == 400
        assert client.get(path, headers=credential + workspace * 2).status_code == 400
        assert client.get(
            path, headers=credential + [("X-Gunther-Workspace-Id", "stale")],
        ).status_code == 409
        assert client.get(path, headers=credential + workspace).json() == (
            "sidecar" if token else "development"
        )

        def unavailable():
            raise DeviceAuthError("Workspace identity is missing")

        monkeypatch.setattr(auth, "workspace", unavailable)
        assert client.get(path, headers=credential).status_code == 503
        assert client.get(path, headers=credential + workspace).status_code == 503
        client.app.state.allow_sidecar_auth = False
        assert client.get(path, headers=credential + workspace).status_code == 401


def test_workspace_guard_and_revocable_device_media_tickets(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        @client.app.get("/api/local-only")
        def local_only(request: Request):
            return require_sidecar_principal(request).kind

        auth = client.app.state.device_auth
        workspace = {"X-Gunther-Workspace-Id": auth.workspace().workspace_id}
        headers = {"X-Gunther-Token": TOKEN}
        assert client.get("/api/local-only", headers=headers).status_code == 400
        assert client.get("/api/local-only", headers=headers | workspace).json() == "sidecar"
        assert client.get(
            "/api/local-only", headers=headers | {"X-Gunther-Workspace-Id": "stale"},
        ).status_code == 409
        flow = auth.create_pairing_session(("api:access",), ttl_seconds=60)
        device = auth.exchange_pairing_code(flow.pairing_id, flow.pairing_code, "Tablet", "ios")
        bearer = {"Authorization": f"Bearer {device.access_token}"}
        assert client.get("/api/local-only", headers=bearer | workspace).status_code == 403
        assert client.post(
            "/api/auth/media-ticket", headers=bearer, json={"path": "/api/recordings/live"},
        ).status_code == 403
        path = _asset_path(client)
        url = f"{path}?ticket={_ticket(client, path, bearer)}"
        assert client.get(url).status_code == 200
        auth.revoke_device(device.device.id)
        assert client.get(url).status_code == 401
