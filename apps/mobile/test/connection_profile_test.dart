import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:gunther_mobile/data/models/connection_profile.dart';
import 'package:gunther_mobile/data/services/connection_profile_store.dart';
import 'package:gunther_mobile/features/connection/presentation/connection_controller.dart';

void main() {
  test('normalizes secure and loopback URLs and rejects unsafe endpoints', () {
    final secure = _profile(
      id: 'secure',
      workspaceId: 'workspace-secure',
      baseUri: Uri.parse('HTTPS://Knowledge.Example//api'),
    );
    final loopback = _profile(
      id: 'local',
      workspaceId: 'workspace-local',
      baseUri: Uri.parse('http://127.0.0.1:8787/api'),
    );

    expect(secure.baseUri.toString(), 'https://knowledge.example/api/');
    expect(loopback.baseUri.toString(), 'http://127.0.0.1:8787/api/');
    for (final value in <String>[
      'http://192.168.1.50:8787/api/',
      'https://user:secret@knowledge.example/api/',
      'https://knowledge.example/api/?token=secret',
      'https://knowledge.example/api/#secret',
      'ftp://knowledge.example/api/',
    ]) {
      expect(
        () => _profile(
          id: 'unsafe',
          workspaceId: 'workspace-unsafe',
          baseUri: Uri.parse(value),
        ),
        throwsFormatException,
        reason: value,
      );
    }
  });

  test('requires a valid SHA-256 fingerprint only for pinned trust', () {
    final fingerprint = List<String>.filled(32, 'ab').join();
    expect(
      () => _profile(
        id: 'pinned',
        workspaceId: 'workspace-pinned',
        baseUri: Uri.parse('https://knowledge.example/api/'),
        trustMode: ConnectionTrustMode.pinnedCertificate,
      ),
      throwsFormatException,
    );
    final pinned = _profile(
      id: 'pinned',
      workspaceId: 'workspace-pinned',
      baseUri: Uri.parse('https://knowledge.example/api/'),
      trustMode: ConnectionTrustMode.pinnedCertificate,
      caFingerprint: fingerprint.toUpperCase(),
    );
    expect(pinned.caFingerprint, fingerprint);
    expect(
      () => _profile(
        id: 'system',
        workspaceId: 'workspace-system',
        baseUri: Uri.parse('https://knowledge.example/api/'),
        caFingerprint: fingerprint,
      ),
      throwsFormatException,
    );
  });

  test('file store atomically round-trips profiles without secrets', () async {
    final root = await Directory.systemTemp.createTemp('gunther-connections-');
    addTearDown(() => root.delete(recursive: true));
    final store = FileConnectionProfileStore(
      directoryProvider: () async => root,
    );
    final profile = _profile(
      id: 'primary',
      workspaceId: 'workspace-1',
      baseUri: Uri.parse('https://knowledge.example/api/'),
    );
    final catalog = ConnectionProfileCatalog(
      profiles: [profile],
      activeProfileId: profile.id,
    );

    await Future.wait(List.generate(8, (_) => store.save(catalog)));
    expect(await root.list().length, 1);

    final file = File('${root.path}/profiles.json');
    final text = await file.readAsString();
    expect(text, isNot(contains('device-access-token')));
    expect(await File('${file.path}.tmp').exists(), isFalse);
    final json = jsonDecode(text) as Map<String, Object?>;
    expect(json['version'], 1);
    final restored = await store.load();
    expect(restored.activeProfile?.workspaceId, 'workspace-1');
    expect(restored.activeProfile?.baseUri, profile.baseUri);
  });

  test(
    'controller ignores a stale probe after selecting a newer profile',
    () async {
      final store = _MemoryProfileStore();
      final secrets = MemoryConnectionSecretStore();
      final probe = _ControlledProbe();
      final controller = ConnectionController(
        profileStore: store,
        secretStore: secrets,
        probe: probe,
      );
      addTearDown(controller.dispose);

      final snapshots = <({String? profileId, ConnectionSecrets? secrets})>[];
      controller.addListener(() {
        snapshots.add((
          profileId: controller.activeProfile?.id,
          secrets: controller.activeSecrets,
        ));
      });
      await controller.initialize();
      expect(controller.status, WorkspaceConnectionStatus.unconfigured);
      final first = _profile(
        id: 'first',
        workspaceId: 'workspace-first',
        baseUri: Uri.parse('https://first.example/api/'),
      );
      final second = _profile(
        id: 'second',
        workspaceId: 'workspace-second',
        baseUri: Uri.parse('https://second.example/api/'),
      );
      final firstUpdate = controller.upsertAndSelect(
        first,
        ConnectionSecrets(accessToken: 'first-token'),
      );
      await _waitUntil(() => probe.requests.containsKey('first'));
      final secondUpdate = controller.upsertAndSelect(
        second,
        ConnectionSecrets(accessToken: 'second-token'),
      );
      await _waitUntil(() => probe.requests.containsKey('second'));
      probe.requests['second']!.complete(
        const ConnectionProbeResult(
          outcome: ConnectionProbeOutcome.online,
          workspaceId: 'workspace-second',
          protocolVersion: 1,
        ),
      );
      await secondUpdate;
      probe.requests['first']!.complete(
        const ConnectionProbeResult(
          outcome: ConnectionProbeOutcome.authExpired,
        ),
      );
      await firstUpdate;

      expect(controller.activeProfile?.id, 'second');
      expect(controller.status, WorkspaceConnectionStatus.online);
      for (final snapshot in snapshots) {
        if (snapshot.secrets == null) continue;
        expect(snapshot.secrets, same(await secrets.read(snapshot.profileId!)));
      }
    },
  );

  test(
    'controller fails closed when the server workspace identity changes',
    () async {
      final profile = _profile(
        id: 'primary',
        workspaceId: 'expected-workspace',
        baseUri: Uri.parse('https://knowledge.example/api/'),
      );
      final store = _MemoryProfileStore(
        ConnectionProfileCatalog(
          profiles: [profile],
          activeProfileId: profile.id,
        ),
      );
      final secrets = MemoryConnectionSecretStore();
      await secrets.write(
        profile.id,
        ConnectionSecrets(accessToken: 'device-token'),
      );
      final controller = ConnectionController(
        profileStore: store,
        secretStore: secrets,
        probe: const _ImmediateProbe(
          ConnectionProbeResult(
            outcome: ConnectionProbeOutcome.online,
            workspaceId: 'different-workspace',
            protocolVersion: 1,
          ),
        ),
      );
      addTearDown(controller.dispose);

      await controller.initialize();

      expect(controller.status, WorkspaceConnectionStatus.incompatible);
      expect(controller.statusMessage, contains('does not match'));
    },
  );
  test('a keychain error blocks sync until a later successful check', () async {
    final profile = _profile(
      id: 'primary',
      workspaceId: 'home',
      baseUri: Uri.parse('https://home.example/api/'),
    );
    final store = _MemoryProfileStore(
      ConnectionProfileCatalog(
        profiles: [profile],
        activeProfileId: profile.id,
      ),
    );
    final secrets = _LockedSecretStore();
    await secrets.write(profile.id, ConnectionSecrets(accessToken: 'a'));
    final removed = <String>[];
    final controller = ConnectionController(
      profileStore: store,
      secretStore: secrets,
      probe: const _ImmediateProbe(
        ConnectionProbeResult(
          outcome: ConnectionProbeOutcome.online,
          workspaceId: 'home',
          protocolVersion: 1,
        ),
      ),
      onProfileRemoved: (id) async {
        removed.add(id);
        throw StateError('Cache unavailable');
      },
    );
    addTearDown(controller.dispose);
    await controller.initialize();
    expect(controller.currentSession, isNull);
    expect(
      controller.statusMessage,
      isNot(contains('private keychain failure')),
    );
    expect(controller.isChecking, isFalse);
    secrets.locked = false;
    await controller.refresh();
    expect(controller.canUseWorkspace, isTrue);
    secrets.locked = true;
    await controller.refresh();
    expect(controller.canUseWorkspace, isTrue);
    await controller.remove(profile.id);
    expect(removed, [profile.id]);
    expect(controller.currentSession, isNull);
    expect(store.value.activeProfile, isNull);
  });

  test(
    'a queued removal wins over a delayed connection timestamp save',
    () async {
      final profile = _profile(
        id: 'primary',
        workspaceId: 'home',
        baseUri: Uri.parse('https://home.example/api/'),
      );
      final store = _DelayedTimestampStore();
      final controller = ConnectionController(
        profileStore: store,
        secretStore: MemoryConnectionSecretStore(),
        probe: const _ImmediateProbe(
          ConnectionProbeResult(
            outcome: ConnectionProbeOutcome.online,
            workspaceId: 'home',
            protocolVersion: 1,
          ),
        ),
      );
      addTearDown(controller.dispose);
      final first = controller.upsertAndSelect(
        profile,
        ConnectionSecrets(accessToken: 'a'),
      );
      await store.started.future;
      final removal = controller.remove(profile.id);
      await Future<void>.delayed(Duration.zero);
      expect(store.value.activeProfile, isNotNull);
      store.release.complete();
      await Future.wait([first, removal]);
      expect(controller.currentSession, isNull);
      expect(store.value.profiles, isEmpty);
    },
  );
}

ConnectionProfile _profile({
  required String id,
  required String workspaceId,
  required Uri baseUri,
  ConnectionTrustMode trustMode = ConnectionTrustMode.system,
  String? caFingerprint,
}) {
  return ConnectionProfile(
    id: id,
    workspaceId: workspaceId,
    label: id,
    baseUri: baseUri,
    trustMode: trustMode,
    caFingerprint: caFingerprint,
    deviceId: 'device-1',
    protocolVersion: 1,
  );
}

class _MemoryProfileStore implements ConnectionProfileStore {
  _MemoryProfileStore([this.value = const ConnectionProfileCatalog()]);

  ConnectionProfileCatalog value;

  @override
  Future<ConnectionProfileCatalog> load() async => value;

  @override
  Future<void> save(ConnectionProfileCatalog catalog) async {
    value = catalog;
  }
}

class _ControlledProbe implements ConnectionProbe {
  final Map<String, Completer<ConnectionProbeResult>> requests = {};

  @override
  Future<ConnectionProbeResult> check(
    ConnectionProfile profile,
    ConnectionSecrets secrets,
  ) {
    final completer = Completer<ConnectionProbeResult>();
    requests[profile.id] = completer;
    return completer.future;
  }
}

class _ImmediateProbe implements ConnectionProbe {
  const _ImmediateProbe(this.result);

  final ConnectionProbeResult result;

  @override
  Future<ConnectionProbeResult> check(
    ConnectionProfile profile,
    ConnectionSecrets secrets,
  ) async => result;
}

Future<void> _waitUntil(bool Function() condition) async {
  final deadline = DateTime.now().add(const Duration(seconds: 2));
  while (!condition()) {
    if (DateTime.now().isAfter(deadline)) {
      throw TimeoutException('Condition was not reached before timeout.');
    }
    await Future<void>.delayed(Duration.zero);
  }
}

class _LockedSecretStore extends MemoryConnectionSecretStore {
  bool locked = true;

  @override
  Future<ConnectionSecrets?> read(String profileId) async {
    if (locked) throw StateError('private keychain failure');
    return super.read(profileId);
  }
}

class _DelayedTimestampStore extends _MemoryProfileStore {
  final started = Completer<void>();
  final release = Completer<void>();

  @override
  Future<void> save(ConnectionProfileCatalog catalog) async {
    if (catalog.activeProfile?.lastConnectedAt != null) {
      started.complete();
      await release.future;
    }
    await super.save(catalog);
  }
}
