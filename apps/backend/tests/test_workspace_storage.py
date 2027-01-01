import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gunther.desktop_server import _acquire_instance_lock, _desktop_settings
from gunther.main import create_app
from gunther.service_settings import ServiceSettingsStore
from gunther.storage_api import _last_backup_at, _public_providers, _public_roles
from gunther.storage_budget import StorageSpaceUnavailableError
from gunther.workspace_storage import (
    WorkspaceStorageError,
    backup_workspace_database,
    database_identity,
    prepare_workspace_storage,
)


def layout(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    root = tmp_path / "home/Gunther"
    data = root / ".gunther"
    config = tmp_path / "home/.config/gunther"
    old = tmp_path / "Application Support"
    for path in (data, config, old):
        path.mkdir(parents=True)
    return root, data, config, old


def old_database(path: Path, workspace: str = "wsp_old") -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE workspace_identity(workspace_id TEXT)")
    connection.execute("INSERT INTO workspace_identity VALUES (?)", (workspace,))
    connection.execute("CREATE TABLE saved_work(kind TEXT, content TEXT)")
    connection.executemany(
        "INSERT INTO saved_work VALUES (?, ?)",
        [
            ("conversation", "Keep this answer"),
            ("report", "Keep this output"),
        ],
    )
    connection.commit()
    return connection


def test_migrates_committed_wal_and_files_preserving_identity_and_old_copy(tmp_path: Path) -> None:
    root, data, config, old = layout(tmp_path)
    (data / "root.json").write_text(json.dumps({"workspaceId": "wsp_old"}))
    connection = old_database(old / "gunther.sqlite")
    (old / "assets").mkdir()
    (old / "assets/document.pdf").write_bytes(b"original bytes")
    (old / "service-settings.json").write_text('{"model":"previous"}')
    try:
        prepare_workspace_storage(data, config, root, old)
        assert database_identity(data / "gunther.sqlite") == "wsp_old"
        with sqlite3.connect(data / "gunther.sqlite") as migrated:
            assert migrated.execute("SELECT * FROM saved_work").fetchall() == [
                ("conversation", "Keep this answer"),
                ("report", "Keep this output"),
            ]
        assert (data / "assets/document.pdf").read_bytes() == b"original bytes"
        assert (old / "assets/document.pdf").read_bytes() == b"original bytes"
        assert (old / "gunther.sqlite").exists()
        assert (config / "service-settings.json").read_text() == '{"model":"previous"}'
        (config / "service-settings.json").write_text('{"model":"new choice"}')
        prepare_workspace_storage(data, config, root, old)
        assert (config / "service-settings.json").read_text() == '{"model":"new choice"}'
    finally:
        connection.close()


def test_missing_database_recovers_only_a_matching_valid_backup(tmp_path: Path) -> None:
    root, data, config, old = layout(tmp_path)
    (data / "root.json").write_text(json.dumps({"workspaceId": "wsp_old"}))
    backups = data / "backups"
    backups.mkdir()
    old_database(backups / "20260101-v1.sqlite").close()
    old_database(backups / "20260102-v1.sqlite", "wsp_other").close()
    (backups / "20260103-v1.sqlite").write_bytes(b"broken database")
    prepare_workspace_storage(data, config, root, old)
    assert database_identity(data / "gunther.sqlite") == "wsp_old"


@pytest.mark.parametrize("migration_complete", [False, True])
def test_recovery_prefers_workspace_backups_over_the_retained_legacy_database(
    tmp_path: Path, migration_complete: bool
) -> None:
    root, data, config, old = layout(tmp_path)
    (data / "root.json").write_text('{"workspaceId":"wsp_old"}')
    old_database(old / "gunther.sqlite").close()
    if migration_complete:
        (data / "storage-migration.json").write_text("{}")
    backups = data / "backups"
    backups.mkdir()
    old_database(backups / "20260101-auto.sqlite").close()
    newest = old_database(backups / "20260102-auto.sqlite")
    newest.execute("INSERT INTO saved_work VALUES ('conversation', 'New work after migration')")
    newest.commit()
    newest.close()

    prepare_workspace_storage(data, config, root, old)

    with sqlite3.connect(data / "gunther.sqlite") as restored:
        assert restored.execute(
            "SELECT content FROM saved_work WHERE content = 'New work after migration'"
        ).fetchall() == [("New work after migration",)]
    with sqlite3.connect(old / "gunther.sqlite") as legacy:
        assert legacy.execute("SELECT COUNT(*) FROM saved_work").fetchone()[0] == 2


def test_completed_migration_cannot_restore_the_stale_legacy_database(tmp_path: Path) -> None:
    root, data, config, old = layout(tmp_path)
    (data / "root.json").write_text('{"workspaceId":"wsp_old"}')
    (data / "storage-migration.json").write_text("{}")
    old_database(old / "gunther.sqlite").close()

    with pytest.raises(WorkspaceStorageError, match="database is missing"):
        prepare_workspace_storage(data, config, root, old)

    assert not (data / "gunther.sqlite").exists()
    assert database_identity(old / "gunther.sqlite") == "wsp_old"


def test_lost_database_leaves_library_and_identity_untouched(tmp_path: Path) -> None:
    root, data, config, old = layout(tmp_path)
    identity = '{"workspaceId":"wsp_old"}'
    (data / "root.json").write_text(identity)
    (root / "Libraries").mkdir()
    (root / "Libraries/Keep.md").write_text("Old work")
    old_database(old / "gunther.sqlite", "wsp_other").close()
    with pytest.raises(WorkspaceStorageError, match="database is missing"):
        prepare_workspace_storage(data, config, root, old)
    assert not (data / "gunther.sqlite").exists()
    assert (data / "root.json").read_text() == identity
    assert (root / "Libraries/Keep.md").read_text() == "Old work"


def test_a_first_install_is_allowed_but_migration_from_a_running_app_is_refused(
    tmp_path: Path,
) -> None:
    root, data, config, old = layout(tmp_path)
    prepare_workspace_storage(data, config, root)
    assert not (data / "gunther.sqlite").exists()  # create_app owns initial creation.
    old_database(old / "gunther.sqlite").close()
    with _acquire_instance_lock(old), pytest.raises(RuntimeError, match="already"):
        prepare_workspace_storage(data, config, root, old)
    assert not (data / "gunther.sqlite").exists()


def test_native_settings_and_database_have_separate_locations(tmp_path: Path) -> None:
    root, data, config, _old = layout(tmp_path)
    settings = _desktop_settings(data, "token", config_dir=config, library_root=root)
    assert settings.database_url == f"sqlite+pysqlite:///{data / 'gunther.sqlite'}"
    assert settings.service_settings_file == config / "service-settings.json"
    assert settings.assets_dir == data / "assets"
    assert settings.recordings_dir == data / "recordings"
    assert settings.library_root == root


def test_storage_measures_only_managed_data_and_automatic_backups_on_demand(
    tmp_path: Path, monkeypatch,
) -> None:
    root, data, config, _old = layout(tmp_path)
    token = "local-sidecar-token-for-workspace-storage"
    headers = {"X-Gunther-Token": token}
    settings = _desktop_settings(data, token, config_dir=config, library_root=root)
    with TestClient(create_app(settings, background_tasks=False)) as client:
        budget = client.app.state.storage_budget
        initial = client.get("/api/storage?measure=1", headers=headers).raise_for_status().json()
        assert initial["lastBackupAt"] is None
        assert initial["usedBytes"] == budget.managed_bytes()
        assert initial["quotaBytes"] == settings.storage_quota_bytes
        assert initial["trashRetentionDays"] == settings.trash_retention_days
        backups = data / "backups"
        backups.mkdir(exist_ok=True)
        earlier = backups / "z-auto.sqlite"
        latest = backups / "a-auto.sqlite"
        earlier.write_bytes(b"earlier")
        latest.write_bytes(b"latest")
        os.utime(earlier, (500, 500))
        os.utime(latest, (1000, 1000))
        (backups / "migration.sqlite").write_bytes(b"newer snapshot")
        (data / "unrelated").write_bytes(b"outside quota")
        (root / "outside.txt").write_bytes(b"outside")
        settings.assets_dir.mkdir(exist_ok=True, parents=True)
        (settings.assets_dir / "document").write_bytes(b"managed original")
        for path in ("/api/storage", "/api/storage?measure=0"):
            with monkeypatch.context() as patch:
                patch.setattr(budget, "managed_bytes", lambda: pytest.fail("unexpected quota scan"))
                cheap = client.get(path, headers=headers).raise_for_status().json()
            assert cheap["usedBytes"] is None and cheap["lastBackupAt"] is None
            assert cheap["quotaBytes"] == initial["quotaBytes"]
        after = client.get("/api/storage?measure=1", headers=headers).raise_for_status().json()
        assert after["usedBytes"] == initial["usedBytes"] + len(b"managed original")
        assert after["usedBytes"] == budget.managed_bytes()
        assert datetime.fromisoformat(after["lastBackupAt"]) == datetime.fromtimestamp(1000, UTC)

        def unavailable():
            raise StorageSpaceUnavailableError("An inaccessible path")

        monkeypatch.setattr(budget, "managed_bytes", unavailable)
        partial = client.get("/api/storage?measure=1", headers=headers).raise_for_status().json()
        assert partial["usedBytes"] is None and partial["lastBackupAt"] == after["lastBackupAt"]


def test_backup_time_skips_links_and_tolerates_inaccessible_paths(tmp_path: Path) -> None:
    data = tmp_path / "data"
    assert _last_backup_at(data) is None
    data.mkdir()
    (data / "regular").write_bytes(b"data")
    (data / "backups").symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / "elsewhere-auto.sqlite").write_bytes(b"other workspace")
    assert _last_backup_at(data) is None


def test_settings_export_uses_only_public_configuration(tmp_path: Path) -> None:
    root, data, config, _old = layout(tmp_path)
    token = "workspace-sidecar-token-test-value"
    settings = _desktop_settings(data, token, config_dir=config, library_root=root)
    store = ServiceSettingsStore(settings.service_settings_file)
    store.update({
        "tavily_api_key": "private-search-key",
        "web_search_max_results": 4,
        "feed_bridge_url": "https://feeds.example.net/",
        "feed_bridge_access_key": "private-bridge-key",
    })
    store.save_relay(url="https://relay.example.net", token="private-relay-token")
    provider = {
        "id": "one", "kind": "compatible", "name": "Connection", "models": [],
        "baseUrl": "https://GW.example.net/private-path-token/v1",
        "apiKey": "private-provider-key",
    }
    store.save_models(providers=[provider], roles={})
    store.mutate_speech_providers(
        lambda entries: entries.append({
            **provider, "apiKey": "private-speech-key",
            "baseUrl": "https://owner:private-endpoint@[2001:db8::1]:8443/private-url?private-key",
        }),
        fallback_providers=[], fallback_roles={},
    )
    store.save_speech_roles(
        {"recording": {"model": None, "check_again": True}},
        fallback_providers=[], fallback_roles={}, vocabulary=["first term", "second term"],
    )
    store.save_tts({
        "providers": [{
            **provider, "kind": "qwen", "baseUrl": "https://voices.example.net",
            "apiKey": "private-tts-key", "api": {"apiKey": "private-nested-key"},
            "models": ["read-aloud"],
        }],
        "roles": {"answers": {
            "model": "one/read-aloud", "autoRead": True,
            "options": {"voice": "Kai", "apiKey": "private-legacy-key"},
        }},
    })
    saved = store.path.read_bytes()
    with TestClient(create_app(settings, service_settings=store, background_tasks=False)) as client:
        response = client.get("/api/storage/settings-export", headers={"X-Gunther-Token": token})
    assert response.status_code == 200
    assert token not in response.text
    for key in ("private-", "apiKey", "tavily_api_key", "feed_bridge_access_key"):
        assert key not in response.text
    body = response.json()
    assert body["version"] == store.VERSION
    assert datetime.fromisoformat(body["exportedAt"]).tzinfo == UTC
    public = body["settings"]
    assert public["values"]["web_search_max_results"] == 4
    assert public["relay"]["tokenSet"] is True and "token" not in public["relay"]
    assert public["speechVocabulary"] == ["first term", "second term"]
    assert public["providers"][0]["baseUrl"] == "https://gw.example.net"
    assert public["speechProviders"][0]["baseUrl"] == "https://[2001:db8::1]:8443"
    assert public["speechRoles"]["recording"]["check_again"] is True
    assert public["tts"]["roles"]["answers"]["autoRead"] is True
    assert public["tts"]["roles"]["answers"]["options"] == {"voice": "Kai"}
    assert public["tts"]["providers"][0]["baseUrl"] == "https://voices.example.net"
    for entries in (public["providers"], public["speechProviders"], public["tts"]["providers"]):
        assert entries[0]["keySet"] and entries[0]["id"] == provider["id"]
    assert store.path.read_bytes() == saved


def test_settings_export_excludes_private_values_from_malformed_saved_providers(tmp_path: Path):
    root, data, config, _old = layout(tmp_path)
    token = "workspace-sidecar-token-test-value"
    settings = _desktop_settings(data, token, config_dir=config, library_root=root)

    def providers(area: str):
        # Each malformed field must reach its own validator even if the other is rejected.
        provider = {"kind": "qwen", "name": "Public", "models": [{"id": "public-model"}]}
        return [
            {**provider, "id": "bad-name", "name": {"apiKey": f"leaked-marker-1-{area}"}},
            {**provider, "id": f"valid-{area}"},
            {**provider, "id": "bad-model", "models": [{"id": [f"leaked-marker-2-{area}"]}]},
        ]

    path = config / "service-settings.json"
    path.write_text(json.dumps({
        "version": ServiceSettingsStore.VERSION,
        "providers": providers("models"),
        "speechProviders": providers("speech"),
        "tts": {"providers": providers("tts"), "roles": {}},
    }), encoding="utf-8")
    store = ServiceSettingsStore(path)
    app = create_app(settings, service_settings=store, background_tasks=False)
    with TestClient(app) as client:
        response = client.get("/api/storage/settings-export", headers={"X-Gunther-Token": token})
    assert response.status_code == 200
    assert "leaked-marker-" not in response.text
    public = response.json()["settings"]
    for area, entries in (
        ("models", public["providers"]),
        ("speech", public["speechProviders"]),
        ("tts", public["tts"]["providers"]),
    ):
        [entry] = entries
        assert entry["id"] == f"valid-{area}" and entry["models"] == ["public-model"]


def test_export_drops_malformed_provider_metadata_and_unknown_model_objects():
    nested = {"apiKey": "private-nested-value"}
    assert _public_providers([
        None,
        {"id": "one", "api": nested, "models": None, "name": nested, "apiKey": "private-key"},
        {"kind": "compatible", "models": ["a", {"id": "b"}, nested, {"id": nested}, None]},
    ]) == [
        {"id": "one", "keySet": True, "models": []},
        {"kind": "compatible", "keySet": False, "models": ["a", "b"]},
    ]
    assert _public_roles({
        "recording": {"model": nested, "check_again": False, "options": {"key": "private"}},
        "ignored": [nested],
    }) == {"recording": {"check_again": False}}
    [entry] = _public_providers([{
        "baseUrl": "https://user:private@Gateway.Example.net:9443/private-v1?key=secret#fragment",
        "models": [{"id": ["private"]}], "api": nested,
    }])
    assert entry == {"baseUrl": "https://gateway.example.net:9443", "keySet": False, "models": []}


@pytest.mark.parametrize("invalid", [
    None, {"name": {"apiKey": "private-nested-name"}}, {"id": ["private-nested-id"]},
    {"models": [{"id": ["private-nested-model"]}]},
])
def test_settings_export_recovers_a_corrupt_read_aloud_configuration(
    tmp_path: Path, invalid
) -> None:
    root, data, config, _old = layout(tmp_path)
    token = "workspace-sidecar-token-test-value"
    settings = _desktop_settings(data, token, config_dir=config, library_root=root)
    store = ServiceSettingsStore(settings.service_settings_file)
    with TestClient(create_app(settings, service_settings=store, background_tasks=False)) as client:
        store.save_tts({
            "providers": [{
                "id": "one", "kind": "qwen", "models": None,
                "api": {"token": "private-nested-token"}, **invalid,
            } if invalid is not None else None],
            "roles": {},
        })
        response = client.get("/api/storage/settings-export", headers={"X-Gunther-Token": token})
        assert response.status_code == 200
        assert "private-nested-" not in response.text
        assert response.json()["settings"]["tts"] == {"providers": [], "roles": {}}


def test_export_accepts_legacy_read_aloud_settings_without_a_model(tmp_path: Path) -> None:
    root, data, config, _old = layout(tmp_path)
    token = "workspace-sidecar-token-test-value"
    settings = _desktop_settings(data, token, config_dir=config, library_root=root)
    store = ServiceSettingsStore(settings.service_settings_file)
    store.save_tts({"active": "qwen", "providers": {"qwen": {}}})
    saved = store.path.read_bytes()
    with TestClient(create_app(settings, service_settings=store, background_tasks=False)) as client:
        response = client.get("/api/storage/settings-export", headers={"X-Gunther-Token": token})
        assert response.status_code == 200
        tts = response.json()["settings"]["tts"]
        assert isinstance(tts["providers"], list) and isinstance(tts["roles"], dict)
    assert store.path.read_bytes() == saved


def test_automatic_snapshots_are_bounded_and_survive_settings_loss(tmp_path: Path) -> None:
    root, data, config, _old = layout(tmp_path)
    old_database(data / "gunther.sqlite").close()
    (data / "root.json").write_text('{"workspaceId":"wsp_old"}')
    backup_workspace_database(data)
    backup_workspace_database(data)
    assert len(list((data / "backups").glob("*-auto.sqlite"))) == 1
    for _index in range(13):
        backup_workspace_database(data, interval_seconds=0)
    assert len(list((data / "backups").glob("*-auto.sqlite"))) == 12
    (data / "gunther.sqlite").unlink()
    config.rmdir()
    config.mkdir()
    prepare_workspace_storage(data, config, root)
    assert database_identity(data / "gunther.sqlite") == "wsp_old"
