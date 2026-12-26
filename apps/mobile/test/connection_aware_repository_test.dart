import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:gunther_mobile/data/models/capture.dart';
import 'package:gunther_mobile/data/models/connection_profile.dart';
import 'package:gunther_mobile/data/repositories/connection_aware_knowledge_repository.dart';
import 'package:gunther_mobile/data/services/connection_profile_store.dart';
import 'package:gunther_mobile/data/services/knowledge_api_service.dart';
import 'package:gunther_mobile/features/connection/presentation/connection_controller.dart';

void main() {
  test('requires pairing before reading or writing a workspace', () async {
    final controller = ConnectionController(
      profileStore: _MemoryProfileStore(),
      secretStore: MemoryConnectionSecretStore(),
      probe: const _OnlineProbe(),
    );
    addTearDown(controller.dispose);
    await controller.initialize();
    final repository = ConnectionAwareKnowledgeRepository(
      connections: controller,
    );
    addTearDown(repository.dispose);

    expect(repository.getOverview, throwsStateError);
    expect(repository.getKnowledgeBases, throwsStateError);
    expect(repository.getInbox, throwsStateError);
    expect(
      () => repository.createQuickNote(
        const QuickNoteDraft(
          title: 'Unpaired capture',
          content: 'Must stay local',
        ),
      ),
      throwsStateError,
    );
  });

  test('routes repository calls to the paired bearer workspace', () async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    final authorizations = <String?>[];
    final subscription = server.listen((request) async {
      expect(request.headers.value('X-Gunther-Workspace-Id'), 'workspace-test');
      authorizations.add(
        request.headers.value(HttpHeaders.authorizationHeader),
      );
      request.response.headers.contentType = ContentType.json;
      request.response.write(
        jsonEncode(<String, Object?>{
          'counts': {
            'sources': 2,
            'entities': 3,
            'assertions': 4,
            'provisional': 1,
          },
          'recentSources': <Object?>[],
          'recentAssertions': <Object?>[],
        }),
      );
      await request.response.close();
    });
    addTearDown(() async {
      await subscription.cancel();
      await server.close(force: true);
    });
    final controller = ConnectionController(
      profileStore: _MemoryProfileStore(),
      secretStore: MemoryConnectionSecretStore(),
      probe: const _OnlineProbe(),
    );
    addTearDown(controller.dispose);
    await controller.initialize();
    await controller.upsertAndSelect(
      _profile(server.port),
      ConnectionSecrets(accessToken: 'paired-token'),
    );
    final repository = ConnectionAwareKnowledgeRepository(
      connections: controller,
    );
    addTearDown(repository.dispose);

    final overview = await repository.getOverview();

    expect(overview.counts.sources, 2);
    expect(authorizations, ['Bearer paired-token']);
  });

  test('does not fall back to another server after trust fails', () async {
    final controller = ConnectionController(
      profileStore: _MemoryProfileStore(),
      secretStore: MemoryConnectionSecretStore(),
      probe: const _IncompatibleProbe(),
    );
    addTearDown(controller.dispose);
    await controller.initialize();
    await controller.upsertAndSelect(
      _profile(8788),
      ConnectionSecrets(accessToken: 'paired-token'),
    );
    final repository = ConnectionAwareKnowledgeRepository(
      connections: controller,
    );
    addTearDown(repository.dispose);

    expect(repository.getOverview, throwsStateError);
  });

  test(
    'capture lease stays on its bound profile after active profile changes',
    () async {
      final serverA = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      final serverB = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      final requestsA = <String>[];
      final requestsB = <String>[];
      final subscriptionA = serverA.listen((request) async {
        requestsA.add(
          '${request.method} ${request.uri.path} '
          '${request.headers.value(HttpHeaders.authorizationHeader)}',
        );
        await utf8.decoder.bind(request).join();
        request.response.headers.contentType = ContentType.json;
        expect(
          request.headers.value('X-Gunther-Workspace-Id'),
          'workspace-alpha',
        );
        request.response.write('{"id":"note_pinned_0001"}');
        await request.response.close();
      });
      final subscriptionB = serverB.listen((request) async {
        requestsB.add(
          '${request.method} ${request.uri.path} '
          '${request.headers.value(HttpHeaders.authorizationHeader)}',
        );
        await utf8.decoder.bind(request).join();
        request.response.headers.contentType = ContentType.json;
        request.response.write('{}');
        await request.response.close();
      });
      addTearDown(() async {
        await subscriptionA.cancel();
        await subscriptionB.cancel();
        await serverA.close(force: true);
        await serverB.close(force: true);
      });

      final controller = ConnectionController(
        profileStore: _MemoryProfileStore(),
        secretStore: MemoryConnectionSecretStore(),
        probe: const _OnlineProbe(),
      );
      addTearDown(controller.dispose);
      await controller.initialize();
      final profileA = _profile(
        serverA.port,
        id: 'profile-alpha',
        workspaceId: 'workspace-alpha',
      );
      final profileB = _profile(
        serverB.port,
        id: 'profile-beta',
        workspaceId: 'workspace-beta',
      );
      await controller.upsertAndSelect(
        profileA,
        ConnectionSecrets(accessToken: 'token-alpha'),
      );
      final repository = ConnectionAwareKnowledgeRepository(
        connections: controller,
      );
      addTearDown(repository.dispose);

      final pinned = controller.verifiedSession!;
      final lease = repository.pinCaptureTarget(
        workspaceId: profileA.workspaceId,
        profileId: profileA.id,
      );
      addTearDown(lease.close);
      await controller.upsertAndSelect(
        profileB,
        ConnectionSecrets(accessToken: 'token-beta'),
      );
      await lease.repository.createQuickNote(
        const QuickNoteDraft(
          title: 'Pinned capture',
          content: 'Must stay in workspace alpha.',
          clientCaptureId: 'capture_pinned_0001',
        ),
      );

      expect(requestsA, ['POST /api/notes Bearer token-alpha']);
      expect(requestsB, isEmpty);
      expect(controller.isSessionAuthorized(pinned), isTrue);
      await controller.remove(profileA.id);
      expect(controller.isSessionAuthorized(pinned), isFalse);
      expect(controller.canUseWorkspace, isTrue);
      await expectLater(lease.repository.getInbox(), throwsStateError);
      await controller.upsertAndSelect(
        profileA,
        ConnectionSecrets(accessToken: 'new'),
      );
      expect(controller.isSessionAuthorized(pinned), isFalse);
      expect(
        controller.isSessionAuthorized(controller.verifiedSession!),
        isTrue,
      );
    },
  );

  test(
    'loadSavedProfile makes credentials ready immediately and refresh preserves them while probing',
    () async {
      final profile = _profile(8788);
      final profiles = _MemoryProfileStore()
        ..value = ConnectionProfileCatalog(
          profiles: [profile],
          activeProfileId: profile.id,
        );
      final secrets = MemoryConnectionSecretStore();
      await secrets.write(profile.id, ConnectionSecrets(accessToken: 'tok-1'));
      final probeGate = Completer<ConnectionProbeResult>();
      final controller = ConnectionController(
        profileStore: profiles,
        secretStore: secrets,
        probe: _DeferredProbe(probeGate.future),
      );
      addTearDown(controller.dispose);

      await controller.loadSavedProfile();
      expect(controller.status, WorkspaceConnectionStatus.checking);
      expect(controller.currentSession!.verified, isFalse);
      expect(controller.canUseWorkspace, isFalse);
      expect(controller.activeSecrets?.accessToken, 'tok-1');
      expect(controller.isChecking, isFalse);
      final repository = ConnectionAwareKnowledgeRepository(
        connections: controller,
      );
      addTearDown(repository.dispose);
      expect(repository.getOverview, throwsStateError);
      expect(
        () => repository.pinCaptureTarget(
          workspaceId: profile.workspaceId,
          profileId: profile.id,
        ),
        throwsStateError,
      );
      final refreshing = controller.ensureVerified();
      expect(controller.refresh(), same(refreshing));
      expect(controller.isChecking, isTrue);
      expect(controller.canUseWorkspace, isFalse);
      expect(controller.activeSecrets?.accessToken, 'tok-1');

      probeGate.complete(
        ConnectionProbeResult(
          outcome: ConnectionProbeOutcome.online,
          workspaceId: profile.workspaceId,
          protocolVersion: profile.protocolVersion,
        ),
      );
      await refreshing;
      expect(controller.canUseWorkspace, isTrue);
      final silent = controller.refresh(silent: true);
      expect(controller.isChecking, isTrue);
      expect(controller.status, WorkspaceConnectionStatus.online);
      expect(controller.canUseWorkspace, isTrue);
      await silent;
      expect(controller.isChecking, isFalse);
      expect(controller.status, WorkspaceConnectionStatus.online);
    },
  );
  test(
    'a security denial defeats stale successes and an older probe',
    () async {
      final controller = ConnectionController(
        profileStore: _MemoryProfileStore(),
        secretStore: MemoryConnectionSecretStore(),
        probe: const _OnlineProbe(),
      );
      addTearDown(controller.dispose);
      await controller.upsertAndSelect(
        _profile(8788),
        ConnectionSecrets(accessToken: 'first'),
      );
      final epoch = controller.verifiedSession!.epoch;
      void report(ApiRequestOutcome outcome) =>
          controller.reportTransportOutcome(epoch: epoch, outcome: outcome);
      report(ApiRequestOutcome.transportFailure);
      expect(controller.status, WorkspaceConnectionStatus.offline);
      expect(controller.canUseWorkspace, isTrue);
      report(ApiRequestOutcome.success);
      expect(controller.status, WorkspaceConnectionStatus.online);
      report(ApiRequestOutcome.forbidden);
      expect(controller.isChecking, isTrue);
      final pending = controller.refresh();
      report(ApiRequestOutcome.unauthorized);
      await pending;
      report(ApiRequestOutcome.success);
      expect(controller.status, WorkspaceConnectionStatus.authExpired);
      expect(controller.canUseWorkspace, isFalse);
      await controller.ensureVerified();
      expect(controller.verifiedSession!.epoch, isNot(epoch));
      report(ApiRequestOutcome.certificateError);
      expect(controller.status, WorkspaceConnectionStatus.online);
      await controller.upsertAndSelect(
        _profile(8788),
        ConnectionSecrets(accessToken: 'second'),
      );
      expect(controller.verifiedSession!.secrets.accessToken, 'second');
    },
  );

  test(
    'revoking the active credential also blocks an already pinned lease',
    () async {
      final controller = ConnectionController(
        profileStore: _MemoryProfileStore(),
        secretStore: MemoryConnectionSecretStore(),
        probe: const _OnlineProbe(),
      );
      addTearDown(controller.dispose);
      final profile = _profile(8788);
      await controller.upsertAndSelect(
        profile,
        ConnectionSecrets(accessToken: 'first'),
      );
      final repository = ConnectionAwareKnowledgeRepository(
        connections: controller,
      );
      addTearDown(repository.dispose);
      final lease = repository.pinCaptureTarget(
        profileId: profile.id,
        workspaceId: profile.workspaceId,
      );
      addTearDown(lease.close);
      controller.reportTransportOutcome(
        epoch: controller.verifiedSession!.epoch,
        outcome: ApiRequestOutcome.workspaceMismatch,
      );
      expect(controller.status, WorkspaceConnectionStatus.incompatible);
      await expectLater(lease.repository.getInbox(), throwsStateError);
    },
  );
  test(
    'newer requests order reachability while a denial always revokes the grant',
    () async {
      final controller = ConnectionController(
        profileStore: _MemoryProfileStore(),
        secretStore: MemoryConnectionSecretStore(),
        probe: const _OnlineProbe(),
      );
      addTearDown(controller.dispose);
      await controller.upsertAndSelect(
        _profile(8788),
        ConnectionSecrets(accessToken: 'first'),
      );
      final session = controller.verifiedSession!;
      void report(int sequence, ApiRequestOutcome outcome) =>
          controller.reportTransportOutcome(
            epoch: session.epoch,
            sequence: sequence,
            outcome: outcome,
          );

      final old = controller.nextRequestSequence();
      report(
        controller.nextRequestSequence(),
        ApiRequestOutcome.transportFailure,
      );
      report(old, ApiRequestOutcome.success);
      expect(controller.status, WorkspaceConnectionStatus.offline);
      final silent = controller.refresh(silent: true);
      expect(controller.isChecking, isTrue);
      expect(controller.status, WorkspaceConnectionStatus.offline);
      report(
        controller.nextRequestSequence(),
        ApiRequestOutcome.transportFailure,
      );
      expect(controller.refresh(), same(silent));
      expect(controller.status, WorkspaceConnectionStatus.checking);
      await silent;
      expect(controller.isChecking, isFalse);
      expect(controller.status, WorkspaceConnectionStatus.offline);

      final delayedFailure = controller.nextRequestSequence();
      report(controller.nextRequestSequence(), ApiRequestOutcome.success);
      report(delayedFailure, ApiRequestOutcome.transportFailure);
      expect(controller.status, WorkspaceConnectionStatus.online);
      report(old, ApiRequestOutcome.unauthorized);
      expect(controller.isSessionAuthorized(session), isFalse);
      await controller.ensureVerified();
      expect(controller.isSessionAuthorized(session), isFalse);
      expect(
        controller.isSessionAuthorized(controller.verifiedSession!),
        isTrue,
      );
    },
  );

  test(
    'late active and pinned successes cannot clear a newer outage',
    () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => server.close(force: true));
      final received = Completer<void>();
      final release = Completer<void>();
      var count = 0;
      server.listen((request) async {
        if (++count == 2) received.complete();
        await release.future;
        request.response.write('[]');
        await request.response.close();
      });
      final controller = ConnectionController(
        profileStore: _MemoryProfileStore(),
        secretStore: MemoryConnectionSecretStore(),
        probe: const _OnlineProbe(),
      );
      addTearDown(controller.dispose);
      final profile = _profile(server.port);
      await controller.upsertAndSelect(
        profile,
        ConnectionSecrets(accessToken: 'first'),
      );
      final repository = ConnectionAwareKnowledgeRepository(
        connections: controller,
      );
      addTearDown(repository.dispose);
      final lease = repository.pinCaptureTarget(
        workspaceId: profile.workspaceId,
        profileId: profile.id,
      );
      addTearDown(lease.close);
      final reads = Future.wait([
        repository.getInbox(),
        lease.repository.getInbox(),
      ]);
      await received.future;
      controller.reportTransportOutcome(
        epoch: controller.verifiedSession!.epoch,
        sequence: controller.nextRequestSequence(),
        outcome: ApiRequestOutcome.transportFailure,
      );
      release.complete();
      await reads;
      expect(controller.status, WorkspaceConnectionStatus.offline);
      await repository.getInbox();
      expect(controller.status, WorkspaceConnectionStatus.online);
    },
  );
}

ConnectionProfile _profile(
  int port, {
  String id = 'workspace:workspace-test',
  String workspaceId = 'workspace-test',
}) => ConnectionProfile(
  id: id,
  workspaceId: workspaceId,
  label: 'Test workspace',
  baseUri: Uri.parse('http://127.0.0.1:$port/api/'),
  trustMode: ConnectionTrustMode.system,
  deviceId: 'device-$workspaceId',
  protocolVersion: 1,
);

class _MemoryProfileStore implements ConnectionProfileStore {
  ConnectionProfileCatalog value = const ConnectionProfileCatalog();

  @override
  Future<ConnectionProfileCatalog> load() async => value;

  @override
  Future<void> save(ConnectionProfileCatalog catalog) async {
    value = catalog;
  }
}

class _OnlineProbe implements ConnectionProbe {
  const _OnlineProbe();

  @override
  Future<ConnectionProbeResult> check(
    ConnectionProfile profile,
    ConnectionSecrets secrets,
  ) async => ConnectionProbeResult(
    outcome: ConnectionProbeOutcome.online,
    workspaceId: profile.workspaceId,
    protocolVersion: profile.protocolVersion,
  );
}

class _IncompatibleProbe implements ConnectionProbe {
  const _IncompatibleProbe();

  @override
  Future<ConnectionProbeResult> check(
    ConnectionProfile profile,
    ConnectionSecrets secrets,
  ) async =>
      const ConnectionProbeResult(outcome: ConnectionProbeOutcome.incompatible);
}

class _DeferredProbe implements ConnectionProbe {
  const _DeferredProbe(this._result);

  final Future<ConnectionProbeResult> _result;

  @override
  Future<ConnectionProbeResult> check(
    ConnectionProfile profile,
    ConnectionSecrets secrets,
  ) => _result;
}
