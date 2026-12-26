import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:gunther_mobile/data/models/connection_profile.dart';
import 'package:gunther_mobile/data/services/connection_profile_store.dart';
import 'package:gunther_mobile/data/services/workspace_connection_service.dart';
import 'package:gunther_mobile/features/connection/presentation/connection_controller.dart';
import 'package:gunther_mobile/features/connection/presentation/connection_settings_sheet.dart';

void main() {
  testWidgets(
    'Check connection shows the port and verification time and resumes sync only when online',
    (tester) async {
      final paired = await const _FakePairingService().exchange(
        baseUri: Uri.parse('https://knowledge.example:6100/api/'),
        pairingId: 'pair',
        pairingCode: 'code',
        deviceName: 'Phone',
        platform: 'ios',
      );
      final profile = paired.profile.copyWith(
        lastConnectedAt: DateTime.now().toUtc().subtract(
          const Duration(minutes: 5),
        ),
      );
      final store = _MemoryProfileStore()
        ..value = ConnectionProfileCatalog(
          profiles: [profile],
          activeProfileId: profile.id,
        );
      final secrets = MemoryConnectionSecretStore();
      await secrets.write(profile.id, paired.secrets);
      final probe = _PendingProbe();
      final controller = ConnectionController(
        profileStore: store,
        secretStore: secrets,
        probe: probe,
      );
      addTearDown(controller.dispose);
      await controller.loadSavedProfile();
      var changes = 0;
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: ConnectionSettingsSheet(
              controller: controller,
              onConnectionChanged: () async {
                changes++;
              },
            ),
          ),
        ),
      );
      expect(find.text('knowledge.example:6100'), findsOneWidget);
      expect(find.text('Last verified 5m ago'), findsOneWidget);
      final check = find.byKey(const Key('refresh-workspace-connection'));
      await tester.tap(check);
      await tester.pump();
      expect(controller.isChecking, isTrue);
      expect(tester.widget<OutlinedButton>(check).onPressed, isNull);
      expect(changes, 0);
      probe.result.complete(
        const ConnectionProbeResult(outcome: ConnectionProbeOutcome.offline),
      );
      await tester.pumpAndSettle();
      expect(controller.status, WorkspaceConnectionStatus.offline);
      expect(tester.widget<OutlinedButton>(check).onPressed, isNotNull);
      expect(changes, 0);

      probe.result = Completer<ConnectionProbeResult>();
      await tester.tap(check);
      await tester.pump();
      expect(changes, 0);
      probe.result.complete(
        await const _OnlineProbe().check(profile, paired.secrets),
      );
      await tester.pumpAndSettle();
      expect(controller.status, WorkspaceConnectionStatus.online);
      expect(find.text('Last verified Just now'), findsOneWidget);
      expect(changes, 1);
    },
  );

  testWidgets('pairs, reports online, and disconnects without exposing token', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(390, 844);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    final profileStore = _MemoryProfileStore();
    final secretStore = MemoryConnectionSecretStore();
    final controller = ConnectionController(
      profileStore: profileStore,
      secretStore: secretStore,
      probe: const _OnlineProbe(),
    );
    addTearDown(controller.dispose);
    await controller.initialize();
    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: ConnectionSettingsSheet(
            controller: controller,
            pairingService: const _FakePairingService(),
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();

    expect(find.text('Not connected'), findsWidgets);
    await tester.enterText(
      find.byKey(const Key('pairing-bundle')),
      '''Gunther device pairing
Connection address: https://knowledge.example/api/
Pairing ID: pair_0123456789abcdef01234567
Pairing code: abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQ''',
    );
    await tester.scrollUntilVisible(
      find.byKey(const Key('apply-pairing-bundle')),
      220,
      scrollable: find.byType(Scrollable).first,
    );
    await tester.tap(find.byKey(const Key('apply-pairing-bundle')));
    await tester.pump();
    expect(
      tester
          .widget<TextField>(find.byKey(const Key('workspace-address')))
          .controller
          ?.text,
      'https://knowledge.example/api/',
    );
    await tester.scrollUntilVisible(
      find.byKey(const Key('connection-feedback')),
      220,
      scrollable: find.byType(Scrollable).first,
    );
    expect(
      find.textContaining('Review the workspace address and device name'),
      findsOneWidget,
    );
    await tester.scrollUntilVisible(
      find.byKey(const Key('pair-workspace')),
      360,
      scrollable: find.byType(Scrollable).first,
    );
    await tester.tap(find.byKey(const Key('pair-workspace')));
    await tester.pumpAndSettle();

    expect(controller.status, WorkspaceConnectionStatus.online);
    expect(controller.activeProfile?.workspaceId, 'workspace-test');
    expect(controller.activeSecrets?.accessToken, 'paired-secret-token');
    expect(find.text('Test workspace'), findsOneWidget);
    expect(
      find.textContaining('Connected. Captures can now sync'),
      findsOneWidget,
    );
    expect(find.text('paired-secret-token'), findsNothing);

    await tester.scrollUntilVisible(
      find.byKey(const Key('disconnect-workspace')),
      -360,
      scrollable: find.byType(Scrollable).first,
    );
    await tester.tap(find.byKey(const Key('disconnect-workspace')));
    await tester.pumpAndSettle();

    expect(controller.status, WorkspaceConnectionStatus.unconfigured);
    expect(controller.activeProfile, isNull);
    expect(controller.activeSecrets, isNull);
    expect(await secretStore.read('workspace:workspace-test'), isNull);
  });

  testWidgets('connects directly when a pairing bundle is pasted', (
    tester,
  ) async {
    tester.view.physicalSize = const Size(390, 844);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    final profileStore = _MemoryProfileStore();
    final secretStore = MemoryConnectionSecretStore();
    final controller = ConnectionController(
      profileStore: profileStore,
      secretStore: secretStore,
      probe: const _OnlineProbe(),
    );
    addTearDown(controller.dispose);
    await controller.initialize();
    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: ConnectionSettingsSheet(
            controller: controller,
            pairingService: const _FakePairingService(),
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();

    await tester.enterText(
      find.byKey(const Key('pairing-bundle')),
      '''Gunther device pairing
Connection address: https://knowledge.example/api/
Pairing ID: pair_0123456789abcdef01234567
Pairing code: abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQ''',
    );
    await tester.pump();
    final sheetScrollable = find
        .descendant(
          of: find.byKey(const Key('connection-settings-sheet')),
          matching: find.byType(Scrollable),
        )
        .first;
    final position = tester.state<ScrollableState>(sheetScrollable).position;
    for (var i = 0; i < 5; i++) {
      if (find.byKey(const Key('pair-workspace')).evaluate().isNotEmpty) {
        break;
      }
      position.jumpTo(position.maxScrollExtent);
      await tester.pumpAndSettle();
    }
    await tester.ensureVisible(find.byKey(const Key('pair-workspace')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('pair-workspace')));
    await tester.pumpAndSettle();

    expect(controller.status, WorkspaceConnectionStatus.online);
    expect(controller.activeProfile?.workspaceId, 'workspace-test');
    expect(controller.activeSecrets?.accessToken, 'paired-secret-token');
  });
}

class _FakePairingService extends WorkspacePairingService {
  const _FakePairingService();

  @override
  Future<PairedWorkspace> exchange({
    required Uri baseUri,
    required String pairingId,
    required String pairingCode,
    required String deviceName,
    required String platform,
    ConnectionTrustMode trustMode = ConnectionTrustMode.system,
    String? caCertificatePem,
    String? caFingerprint,
  }) async {
    return PairedWorkspace(
      profile: ConnectionProfile(
        id: 'workspace:workspace-test',
        workspaceId: 'workspace-test',
        label: 'Test workspace',
        baseUri: baseUri,
        trustMode: ConnectionTrustMode.system,
        deviceId: 'device-test',
        protocolVersion: 1,
      ),
      secrets: ConnectionSecrets(accessToken: 'paired-secret-token'),
    );
  }
}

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

class _PendingProbe implements ConnectionProbe {
  var result = Completer<ConnectionProbeResult>();

  @override
  Future<ConnectionProbeResult> check(
    ConnectionProfile profile,
    ConnectionSecrets secrets,
  ) => result.future;
}
