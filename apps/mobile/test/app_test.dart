import 'dart:async';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:gunther_mobile/app.dart';
import 'package:gunther_mobile/data/models/capture.dart';
import 'package:gunther_mobile/data/models/capture_outbox.dart';
import 'package:gunther_mobile/data/models/connection_profile.dart';
import 'package:gunther_mobile/data/models/inbox_item.dart';
import 'package:gunther_mobile/data/models/knowledge_base.dart';
import 'package:gunther_mobile/data/models/overview.dart';
import 'package:gunther_mobile/data/models/source.dart';
import 'package:gunther_mobile/data/models/web_search.dart';
import 'package:gunther_mobile/data/repositories/connection_aware_knowledge_repository.dart';
import 'package:gunther_mobile/data/repositories/knowledge_repository.dart';
import 'package:gunther_mobile/data/services/capture_device_service.dart';
import 'package:gunther_mobile/data/services/capture_outbox_service.dart';
import 'package:gunther_mobile/data/services/connection_profile_store.dart';
import 'package:gunther_mobile/data/services/knowledge_api_service.dart';
import 'package:gunther_mobile/data/services/workspace_connection_service.dart';
import 'package:gunther_mobile/data/services/workspace_snapshot_cache.dart';
import 'package:gunther_mobile/data/services/live_transcription_service.dart';
import 'package:gunther_mobile/data/services/recording_draft_store.dart';
import 'package:gunther_mobile/data/services/system_share_ingress_service.dart';
import 'package:gunther_mobile/features/capture/presentation/capture_view_model.dart';
import 'package:gunther_mobile/features/connection/presentation/connection_controller.dart';
import 'package:gunther_mobile/shared/widgets/app_error_view.dart';

void main() {
  testWidgets(
    'partial native acknowledgement uploads accepted siblings and preserves the remaining share ID',
    (tester) async {
      final ingress = _PartialShare();
      final repository = FakeKnowledgeRepository();
      final outbox = MemoryCaptureOutboxStore();
      await _pumpApp(
        tester,
        repository,
        captureOutboxStore: outbox,
        systemShareIngress: ingress,
      );
      expect(repository.savedNotes.single.content, 'First');
      final waiting = outbox.entries.single;
      expect(waiting.payload['systemShareId'], 'second-share');
      expect(waiting.attemptCount, 0);
      ingress.fail = false;
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pumpAndSettle();
      expect(repository.savedNotes, hasLength(2));
      expect(repository.savedNotes.last.clientCaptureId, waiting.id);
      expect(outbox.entries, isEmpty);
    },
  );

  testWidgets(
    'disconnect revokes a minimized recording lease and stops live transcription',
    (tester) async {
      final controller = await _savedController(
        _BootstrapProbe()..ready.complete(),
      );
      await controller.ensureVerified();
      final session = controller.verifiedSession!;
      final transport = ConnectionAwareKnowledgeRepository(
        connections: controller,
      );
      addTearDown(transport.dispose);
      final repository = _RecordingTransport(transport);
      final device = FakeLivePcmCaptureDevice();
      final socket = _RecordingSocket();
      final live = LiveTranscriptionService(
        baseUri: session.profile.baseUri,
        workspaceId: session.profile.workspaceId,
        authorizationListenable: controller,
        isAuthorized: () => controller.isSessionAuthorized(session),
        connector: (_, _) async => socket,
      );
      await _pumpApp(
        tester,
        repository,
        connectionController: controller,
        workspaceSnapshotCache: MemoryWorkspaceSnapshotCache(),
        captureDevice: device,
        liveTranscriptionFactory: (_) => live,
      );
      await _openCaptureLauncher(tester);
      await tester.tap(find.byKey(const Key('capture-recording')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('start-recording')));
      await tester.pump();
      await tester.ensureVisible(find.byKey(const Key('minimize-recording')));
      await tester.tap(find.byKey(const Key('minimize-recording')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('mini-recording-bar')), findsOneWidget);
      expect(live.state, LiveTranscriptionConnectionState.connected);
      expect(controller.isSessionAuthorized(session), isTrue);
      await tester.tap(find.byKey(const Key('workspace-connection-button')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('disconnect-workspace')));
      await tester.pumpAndSettle();
      expect(controller.isSessionAuthorized(session), isFalse);
      expect(live.state, LiveTranscriptionConnectionState.stopped);
      expect(socket.closed, isTrue);
      await expectLater(
        repository.lease.repository.getInbox(),
        throwsStateError,
      );
      expect(device.stops, 0);
      await tester.pumpWidget(const SizedBox.shrink());
    },
  );

  testWidgets(
    'verification reconciles the saved recording once before retrying the upload',
    (tester) async {
      final controller = await _savedController(
        _BootstrapProbe()..ready.complete(),
      );
      final repository = _RecoveredRecordingRepository();
      final drafts = _recoveredDrafts();
      await _pumpApp(
        tester,
        repository,
        connectionController: controller,
        workspaceSnapshotCache: MemoryWorkspaceSnapshotCache(),
        recordingDraftStore: drafts,
        settle: false,
      );
      await tester.pump();
      expect(repository.metadataReads, 0);
      expect(drafts.draft!.transcript, 'Local version');
      await controller.ensureVerified();
      await tester.pumpAndSettle();
      expect(repository.metadataReads, 1);
      expect(drafts.draft!.transcript, 'Server version');
      expect(drafts.draft!.checkpointRevision, 5);
      expect(drafts.draft!.context, 'lecture');
      expect(drafts.draft!.moments.single.label, 'Server marker');
      expect(drafts.draft!.knowledgeBaseId, 'kb-1');
      final mini = find.byKey(const Key('mini-recording-bar'));
      await tester.tapAt(tester.getTopLeft(mini) + const Offset(24, 20));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('retry-recording-upload')));
      await tester.pumpAndSettle();
      expect(repository.recordingUploads, 1);
      expect(repository.metadataReads, 1);
      expect(
        repository.recordingCheckpoints.first.transcript,
        'Server version',
      );
      expect(repository.recordingCheckpoints.first.knowledgeBaseId, 'kb-1');
    },
  );

  test(
    'a checkpoint joins pending metadata reconciliation and keeps edits made after restore',
    () async {
      var verified = false;
      final repository = _RecoveredRecordingRepository()
        ..metadataGate = Completer<void>();
      final model = CaptureViewModel(
        repository,
        FakeCaptureDevice(),
        recordingDraftStore: _recoveredDrafts(),
        captureOutboxStore: MemoryCaptureOutboxStore(),
        canSync: () => verified,
      );
      addTearDown(model.dispose);
      await model.restoreRecordingDraft();
      expect(repository.metadataReads, 0);
      verified = true;
      final reconciling = model.reconcileRecoveredRecording();
      model.updateTranscript('Edited after restore');
      model.updateRecordingContext('meeting');
      await Future<void>.delayed(Duration.zero);
      expect(repository.metadataReads, 1);
      expect(repository.recordingCheckpoints, isEmpty);
      repository.metadataGate!.complete();
      await reconciling;
      await Future<void>.delayed(Duration.zero);
      expect(
        repository.recordingCheckpoints.single.transcript,
        'Edited after restore',
      );
      expect(
        repository.recordingCheckpoints.single.recordingContext,
        'meeting',
      );
      expect(repository.metadataReads, 1);
      expect(model.recordingSession!.checkpointRevision, 6);
    },
  );

  test(
    'unpaired audio becomes durably bound before its first upload attempt',
    () async {
      CaptureTarget? target;
      late final MemoryCaptureOutboxStore outbox;
      CaptureOutboxEntry? atStart;
      outbox = MemoryCaptureOutboxStore(
        copyAssets: true,
        beforeMarkAttemptStarted: (id) async {
          atStart = await outbox.loadEntry(id);
        },
      );
      final model = CaptureViewModel(
        FakeKnowledgeRepository(),
        FakeCaptureDevice(),
        recordingDraftStore: MemoryRecordingDraftStore(),
        captureOutboxStore: outbox,
        captureTargetProvider: () => target,
        canSync: () => target != null,
      );
      addTearDown(model.dispose);
      await model.importAudio();
      final entry = outbox.entries.single;
      expect(entry.isTargetAssigned, isFalse);
      expect(entry.attemptCount, 0);
      target = (workspaceId: _scope.workspaceId, profileId: _scope.profileId);
      expect(await model.retryCapture(entry.id), isTrue);
      expect(atStart!.attemptCount, 0);
      expect(atStart!.targetWorkspaceId, _scope.workspaceId);
      expect(atStart!.connectionProfileId, _scope.profileId);
      expect(
        outbox.entries.single.state,
        CaptureOutboxState.awaitingConfirmation,
      );
      expect(outbox.entries.single.isTargetAssigned, isTrue);
    },
  );

  testWidgets(
    'cached tabs wait silently, show offline calmly and report expired authorization',
    (tester) async {
      final probe = _BootstrapProbe()..outcome = ConnectionProbeOutcome.offline;
      final controller = await _savedController(probe);
      final verifying = controller.ensureVerified(silent: true);
      final cache = MemoryWorkspaceSnapshotCache();
      final repository = _ControlledRepository();
      await cache.save(
        _scope,
        WorkspaceSnapshotData(
          overview: await FakeKnowledgeRepository().getOverview(),
          knowledgeBases: const [],
          inboxItems: [_fieldNote()],
        ),
      );
      await _pumpApp(
        tester,
        repository,
        connectionController: controller,
        workspaceSnapshotCache: cache,
      );
      expect(find.byType(AppErrorBanner), findsNothing);
      expect(find.text('Recent in Inbox'), findsOneWidget);
      probe.ready.complete();
      await verifying;
      await tester.pumpAndSettle();
      for (final tab in ['nav-home', 'nav-libraries', 'nav-inbox']) {
        await tester.tap(find.byKey(Key(tab)));
        await tester.pumpAndSettle();
        expect(
          find.textContaining('Offline · Showing saved data'),
          findsOneWidget,
        );
        expect(
          tester.widget<AppErrorBanner>(find.byType(AppErrorBanner)).calm,
          isTrue,
        );
      }
      probe.outcome = ConnectionProbeOutcome.authExpired;
      await controller.refresh();
      await tester.pumpAndSettle();
      expect(controller.status, WorkspaceConnectionStatus.authExpired);
      expect(find.text(controller.statusMessage!), findsOneWidget);
      expect(
        tester.widget<AppErrorBanner>(find.byType(AppErrorBanner)).calm,
        isFalse,
      );
      expect(find.text('Field observation'), findsOneWidget);
      expect(repository.reads, 0);
    },
  );

  testWidgets(
    'dismissing a partial Home failure leaves unloaded Libraries retryable',
    (tester) async {
      final repository = _FlakyInboxKnowledgeRepository()
        ..failNextKnowledgeBases = true;
      await _pumpApp(tester, repository);
      await tester.tap(find.byTooltip('Dismiss'));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('nav-libraries')));
      await tester.pumpAndSettle();
      expect(find.byType(AppErrorView), findsOneWidget);
      expect(find.byKey(const PageStorageKey('libraries-list')), findsNothing);
      await tester.tap(find.text('Try again'));
      await tester.pumpAndSettle();
      expect(find.text('Bioinformatics'), findsOneWidget);
    },
  );

  testWidgets(
    'a successful pull while verified offline flushes the pending capture',
    (tester) async {
      final controller = await _savedController(
        _BootstrapProbe()..ready.complete(),
      );
      await controller.ensureVerified();
      final epoch = controller.verifiedSession!.epoch;
      final repository = _ControlledRepository();
      final outbox = MemoryCaptureOutboxStore();
      await _pumpApp(
        tester,
        repository,
        connectionController: controller,
        workspaceSnapshotCache: MemoryWorkspaceSnapshotCache(),
        captureOutboxStore: outbox,
      );
      controller.reportTransportOutcome(
        epoch: epoch,
        outcome: ApiRequestOutcome.transportFailure,
      );
      await tester.pumpAndSettle();
      expect(controller.canUseWorkspace, isTrue);
      expect(
        find.textContaining('Offline · Showing saved data'),
        findsOneWidget,
      );
      final note = await outbox.enqueuePayload(
        kind: CaptureOutboxKind.quickNote,
        payload: const {'title': 'Saved', 'content': 'Offline'},
      );
      repository.onOverview = () => controller.reportTransportOutcome(
        epoch: epoch,
        outcome: ApiRequestOutcome.success,
      );
      await tester.fling(
        find.byKey(const PageStorageKey('home-list')),
        const Offset(0, 300),
        1000,
      );
      await tester.pumpAndSettle();
      expect(controller.status, WorkspaceConnectionStatus.online);
      expect(find.byType(AppErrorBanner), findsNothing);
      expect(repository.savedNotes.single.clientCaptureId, note.id);
      expect(outbox.confirmedIds, [note.id]);
    },
  );

  testWidgets(
    'Settings Check refreshes a healthy workspace inside the cooldown',
    (tester) async {
      final controller = await _savedController(
        _BootstrapProbe()..ready.complete(),
      );
      await controller.ensureVerified();
      final repository = _ControlledRepository();
      await _pumpApp(
        tester,
        repository,
        connectionController: controller,
        workspaceSnapshotCache: MemoryWorkspaceSnapshotCache(),
        monotonicMs: () => 0,
      );
      expect(repository.reads, 3);
      await tester.tap(find.byKey(const Key('workspace-connection-button')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('refresh-workspace-connection')));
      await tester.pumpAndSettle();
      expect(repository.reads, 6);
    },
  );

  testWidgets(
    'Knowledge health selects Review and recent items reset Inbox to All',
    (tester) async {
      final repository = _ControlledRepository(inboxItems: [_fieldNote()])
        ..overview = const Overview(
          counts: OverviewCounts(
            sources: 1,
            entities: 0,
            assertions: 1,
            provisional: 1,
          ),
          recentSources: [],
          recentAssertions: [],
        );
      await _pumpApp(tester, repository);
      await tester.tap(find.byKey(const Key('nav-inbox')));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Unfiled'));
      await tester.pumpAndSettle();
      Future<void> openFromHome(String text) async {
        await tester.tap(find.byKey(const Key('nav-home')));
        await tester.pumpAndSettle();
        await tester.ensureVisible(find.text(text));
        await tester.pumpAndSettle();
        await tester.tap(find.text(text));
        await tester.pumpAndSettle();
      }

      bool selected(String label) => tester
          .widget<ChoiceChip>(find.widgetWithText(ChoiceChip, label))
          .selected;
      expect(selected('Unfiled'), isTrue);
      await openFromHome('Knowledge health');
      expect(selected('Review'), isTrue);
      expect(find.text('Nothing needs review'), findsOneWidget);
      await openFromHome('Field observation');
      expect(selected('All'), isTrue);
      expect(find.text('Field observation'), findsOneWidget);
      expect(repository.reads, 3);
    },
  );

  testWidgets(
    'startup and resume reconcile native acknowledgement before deleting a staged share',
    (tester) async {
      final ingress = _PendingShare();
      final outbox = MemoryCaptureOutboxStore();
      final note = await outbox.enqueuePayload(
        kind: CaptureOutboxKind.quickNote,
        payload: const {
          'title': 'Saved',
          'content': 'Saved locally',
          'systemShareId': 'shared-note',
        },
      );
      final repository = _ControlledRepository();
      final controller = await _savedController(
        _BootstrapProbe()..ready.complete(),
      );
      await _pumpApp(
        tester,
        repository,
        systemShareIngress: ingress,
        captureOutboxStore: outbox,
        connectionController: controller,
        workspaceSnapshotCache: MemoryWorkspaceSnapshotCache(),
        settle: false,
      );
      await controller.ensureVerified();
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pumpAndSettle();
      expect(repository.reads, 3);
      expect(outbox.entries.single.attemptCount, 0);
      expect(repository.attemptedNotes, isEmpty);
      ingress.acknowledgement.complete();
      await tester.pumpAndSettle();
      expect(ingress.acknowledged, isTrue);
      expect(outbox.confirmedIds, [note.id]);
      expect(repository.savedNotes.single.clientCaptureId, note.id);
    },
  );

  test(
    'an early flush and startup restore share recovery before marking an upload',
    () async {
      final outbox = MemoryCaptureOutboxStore()
        ..recoveryGate = Completer<void>();
      final note = await outbox.enqueuePayload(
        kind: CaptureOutboxKind.quickNote,
        payload: const {'title': 'Saved', 'content': 'Saved locally'},
      );
      final repository = _ControlledRepository()
        ..uploadGate = Completer<void>();
      final model = CaptureViewModel(
        repository,
        FakeCaptureDevice(),
        captureOutboxStore: outbox,
        recordingDraftStore: MemoryRecordingDraftStore(),
      );
      addTearDown(model.dispose);
      final early = model.flushCaptureOutbox();
      await Future<void>.delayed(Duration.zero);
      expect(outbox.recoveries, 1);
      expect(outbox.entries.single.attemptCount, 0);
      final restore = model.restoreCaptureOutbox();
      outbox.recoveryGate!.complete();
      await Future<void>.delayed(Duration.zero);
      expect(outbox.recoveries, 1);
      expect(outbox.entries.single.state, CaptureOutboxState.uploading);
      expect(outbox.entries.single.attemptCount, 1);
      repository.uploadGate!.complete();
      expect(await early, 1);
      await restore;
      expect(outbox.confirmedIds, [note.id]);
      expect(repository.attemptedNotes, hasLength(1));
    },
  );

  testWidgets(
    'cached tabs and pending captures wait for verification before sync',
    (tester) async {
      final probe = _BootstrapProbe();
      final controller = await _savedController(probe);
      final verifying = controller.ensureVerified(silent: true);
      final cache = MemoryWorkspaceSnapshotCache();
      final data = FakeKnowledgeRepository();
      await cache.save(
        _scope,
        WorkspaceSnapshotData(
          overview: await data.getOverview(),
          knowledgeBases: await data.getKnowledgeBases(),
          inboxItems: [_fieldNote()],
        ),
      );
      final repository = _ControlledRepository()
        ..readsGate = Completer<void>()
        ..uploadGate = Completer<void>();
      final outbox = MemoryCaptureOutboxStore();
      final entry = await outbox.enqueuePayload(
        kind: CaptureOutboxKind.quickNote,
        payload: const {'title': 'Pending note', 'content': 'Saved locally'},
        targetWorkspaceId: _scope.workspaceId,
        connectionProfileId: _scope.profileId,
      );
      await _pumpApp(
        tester,
        repository,
        connectionController: controller,
        workspaceSnapshotCache: cache,
        captureOutboxStore: outbox,
      );

      expect(find.text('Recent in Inbox'), findsOneWidget);
      await tester.tap(find.byKey(const Key('nav-libraries')));
      await tester.pumpAndSettle();
      expect(find.text('Bioinformatics'), findsOneWidget);
      await tester.tap(find.byKey(const Key('nav-inbox')));
      await tester.pumpAndSettle();
      expect(find.text('Field observation'), findsOneWidget);
      expect(controller.isChecking, isTrue);
      expect(repository.reads, 0);
      expect(outbox.entries.single.attemptCount, 0);
      expect(outbox.entries.single.lastError, isNull);
      expect(outbox.entries.single.state, CaptureOutboxState.pending);

      probe.ready.complete();
      await verifying;
      await tester.pump();
      expect(repository.reads, 3);
      expect(outbox.entries.single.state, CaptureOutboxState.uploading);
      expect(find.text('Field observation'), findsOneWidget);
      repository.readsGate!.complete();
      await tester.pump();
      await tester.pump();
      expect(find.text('Field observation'), findsNothing);
      repository.uploadGate!.complete();
      await tester.pumpAndSettle();
      expect(outbox.confirmedIds, [entry.id]);
      expect(repository.savedNotes.single.clientCaptureId, entry.id);
      expect(repository.reads, 6);
    },
  );

  testWidgets(
    'profile removal clears only that profile and restores the prior hook on disposal',
    (tester) async {
      final controller = await _savedController(_BootstrapProbe());
      final removed = <String>[];
      Future<void> previousHook(String id) async => removed.add(id);
      controller.onProfileRemoved = previousHook;
      final cache = MemoryWorkspaceSnapshotCache();
      const other = WorkspaceCacheScope(
        profileId: 'other-profile',
        workspaceId: 'workspace-test',
      );
      final snapshot = WorkspaceSnapshotData(inboxItems: [_fieldNote()]);
      await cache.save(_scope, snapshot);
      await cache.save(other, snapshot);
      await _pumpApp(
        tester,
        _ControlledRepository(),
        connectionController: controller,
        workspaceSnapshotCache: cache,
        settle: false,
      );
      await tester.pump();
      expect(find.text('Recent in Inbox'), findsOneWidget);
      await controller.remove(_scope.profileId);
      await tester.pumpAndSettle();
      expect(find.text('Connect your computer'), findsOneWidget);
      expect(await cache.load(_scope), isNull);
      expect(await cache.load(other), same(snapshot));
      expect(removed, [_scope.profileId]);
      await tester.pumpWidget(const SizedBox.shrink());
      expect(controller.onProfileRemoved, previousHook);
    },
  );

  testWidgets(
    'Quick Note pops once after local save while upload and workspace reads are blocked',
    (tester) async {
      final outbox = MemoryCaptureOutboxStore()
        ..enqueueGate = Completer<void>();
      final repository = _ControlledRepository();
      await _pumpApp(tester, repository, captureOutboxStore: outbox);
      repository.uploadGate = Completer<void>();
      repository.readsGate = Completer<void>();
      await _openCaptureLauncher(tester);
      await tester.tap(find.byKey(const Key('capture-quickNote')));
      await tester.pumpAndSettle();
      await tester.enterText(
        find.byKey(const Key('quick-note-content')),
        'A single note',
      );
      final save = find.byKey(const Key('save-quick-note'));
      await tester.tap(save);
      await tester.tap(save);
      await tester.pump();
      expect(save, findsOneWidget);
      expect(outbox.entries, isEmpty);
      outbox.enqueueGate!.complete();
      await tester.pump();
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 500));
      await tester.pump();
      expect(save, findsNothing);
      expect(find.byKey(const Key('global-capture-button')), findsOneWidget);
      expect(outbox.entries, hasLength(1));
      final id = outbox.entries.single.id;
      expect(outbox.entries.single.state, CaptureOutboxState.uploading);
      expect(repository.reads, 3);

      repository.uploadGate!.complete();
      await tester.pumpAndSettle();
      expect(outbox.confirmedIds, [id]);
      expect(repository.savedNotes.single.clientCaptureId, id);
      expect(repository.reads, 6);
      expect(find.byKey(const Key('pending-captures-button')), findsNothing);
      repository.readsGate!.complete();
      await tester.pumpAndSettle();
      expect(repository.reads, 6);
    },
  );

  testWidgets(
    'resume respects healthy cooldown and rotates after a real pause during a read',
    (tester) async {
      var now = 0;
      final repository = _ControlledRepository();
      await _pumpApp(tester, repository, monotonicMs: () => now);
      final lifecycle = tester.binding.handleAppLifecycleStateChanged;
      expect(repository.reads, 3);
      lifecycle(AppLifecycleState.inactive);
      now = 5000;
      lifecycle(AppLifecycleState.resumed);
      await tester.pumpAndSettle();
      expect(repository.rotations, 0);
      lifecycle(AppLifecycleState.paused);
      now += 3999;
      lifecycle(AppLifecycleState.resumed);
      await tester.pumpAndSettle();
      expect(repository.rotations, 0);
      expect(repository.reads, 3);

      repository.readsGate = Completer<void>();
      repository.inboxItems.add(_fieldNote());
      lifecycle(AppLifecycleState.inactive);
      now = 30000;
      lifecycle(AppLifecycleState.resumed);
      await tester.pump();
      expect(repository.reads, 6);
      lifecycle(AppLifecycleState.hidden);
      now += 1000;
      lifecycle(AppLifecycleState.paused);
      now += 3000;
      lifecycle(AppLifecycleState.resumed);
      await tester.pump();
      expect(repository.rotations, 1);
      expect(repository.disposed, isFalse);
      expect(repository.reads, 6);
      repository.readsGate!.complete();
      await tester.pumpAndSettle();
      expect(find.text('Recent in Inbox'), findsOneWidget);
      expect(repository.reads, 6);
    },
  );

  testWidgets(
    'resume probes offline sessions and leaves blocked credentials for explicit retry',
    (tester) async {
      final probe = _BootstrapProbe()..ready.complete();
      final controller = await _savedController(probe);
      await controller.ensureVerified();
      final repository = _ControlledRepository();
      await _pumpApp(
        tester,
        repository,
        connectionController: controller,
        workspaceSnapshotCache: MemoryWorkspaceSnapshotCache(),
      );
      final lifecycle = tester.binding.handleAppLifecycleStateChanged;
      void resumeAfter(ApiRequestOutcome outcome) {
        controller.reportTransportOutcome(
          epoch: controller.currentSession!.epoch,
          outcome: outcome,
        );
        lifecycle(AppLifecycleState.paused);
        lifecycle(AppLifecycleState.resumed);
      }

      resumeAfter(ApiRequestOutcome.transportFailure);
      await tester.pumpAndSettle();
      expect(probe.checks, 2);
      expect(controller.status, WorkspaceConnectionStatus.online);
      resumeAfter(ApiRequestOutcome.unauthorized);
      await tester.pumpAndSettle();
      expect(controller.status, WorkspaceConnectionStatus.authExpired);
      expect(probe.checks, 2);
      expect(repository.reads, 3);
    },
  );

  testWidgets(
    'an unpaired phone offers pairing and saves captures without network reads',
    (tester) async {
      final controller = (await tester.runAsync<ConnectionController>(() async {
        final temporary = await Directory.systemTemp.createTemp(
          'gunther-unpaired-',
        );
        addTearDown(() => temporary.delete(recursive: true));
        final controller = ConnectionController(
          profileStore: FileConnectionProfileStore(
            directoryProvider: () async =>
                Directory('${temporary.path}/connections'),
          ),
          secretStore: MemoryConnectionSecretStore(),
          probe: const WorkspaceConnectionProbe(),
        );
        await controller.initialize();
        return controller;
      }))!;
      addTearDown(controller.dispose);
      final repository = _ControlledRepository();
      final outbox = MemoryCaptureOutboxStore();
      await _pumpApp(
        tester,
        repository,
        connectionController: controller,
        captureOutboxStore: outbox,
      );

      for (final destination in ['nav-home', 'nav-libraries', 'nav-inbox']) {
        await tester.tap(find.byKey(Key(destination)));
        await tester.pumpAndSettle();
        expect(find.text('Connect your computer'), findsOneWidget);
      }
      expect(repository.reads, 0);
      await tester.tap(find.byKey(const Key('connect-workspace-button')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('pairing-bundle')), findsOneWidget);
      Navigator.of(
        tester.element(find.byKey(const Key('connection-settings-sheet'))),
      ).pop();
      await tester.pumpAndSettle();

      await _openCaptureLauncher(tester);
      await tester.tap(find.byKey(const Key('capture-quickNote')));
      await tester.pumpAndSettle();
      await tester.enterText(
        find.byKey(const Key('quick-note-content')),
        'Keep this before pairing.',
      );
      await tester.tap(find.byKey(const Key('save-quick-note')));
      await tester.pumpAndSettle();
      expect(outbox.entries, hasLength(1));
      expect(outbox.entries.single.targetWorkspaceId, isNull);
      expect(outbox.entries.single.connectionProfileId, isNull);
      expect(repository.attemptedNotes, isEmpty);
      expect(repository.reads, 0);
    },
  );

  testWidgets(
    'uses Home, Libraries, and Inbox as the only primary destinations',
    (tester) async {
      await _pumpApp(tester, FakeKnowledgeRepository());

      expect(find.byKey(const Key('nav-home')), findsOneWidget);
      expect(find.byKey(const Key('nav-libraries')), findsOneWidget);
      expect(find.byKey(const Key('nav-inbox')), findsOneWidget);
      expect(find.byType(NavigationDestination), findsNWidgets(3));
      expect(find.byKey(const Key('global-capture-button')), findsOneWidget);
      expect(
        find.text('Everything you capture, ready when you are.'),
        findsOneWidget,
      );
    },
  );

  test(
    'Stop saves audio promptly when the live commit is interrupted',
    () async {
      final repository = FakeKnowledgeRepository();
      final transcription = FakeLiveTranscriptionSession();
      final device = FakeLivePcmCaptureDevice();
      final viewModel = CaptureViewModel(
        repository,
        device,
        recordingDraftStore: MemoryRecordingDraftStore(),
        captureOutboxStore: MemoryCaptureOutboxStore(),
        liveTranscriptionFactory: (_) => transcription,
      );
      addTearDown(viewModel.dispose);
      await viewModel.startRecording('Interrupted live session');
      device.emitPcm(List<int>.filled(4800, 1));
      final stopping = viewModel.stopRecording();
      await transcription.firstCommit.future;
      await transcription.stop();
      await stopping.timeout(const Duration(seconds: 1));

      expect(repository.recordingUploads, 1);
      expect(
        viewModel.recordingTranscriptionStatus,
        contains('interrupted before the final flush'),
      );
    },
  );

  test(
    'a saved WAV still shows the failed segment after Stop flushes',
    () async {
      final repository = FakeKnowledgeRepository();
      final transcription = FakeLiveTranscriptionSession();
      final device = FakeLivePcmCaptureDevice();
      final viewModel = CaptureViewModel(
        repository,
        device,
        recordingDraftStore: MemoryRecordingDraftStore(),
        captureOutboxStore: MemoryCaptureOutboxStore(),
        liveTranscriptionFactory: (_) => transcription,
      );
      addTearDown(viewModel.dispose);
      await viewModel.startRecording('Recording with a failed segment');
      device.emitPcm(List<int>.filled(4800, 1));
      final stopping = viewModel.stopRecording();
      await transcription.firstCommit.future;
      transcription.emit(
        const LiveTranscriptionErrorEvent(
          code: 'segment_failed',
          message: 'One segment was missed.',
          recoverable: true,
        ),
      );
      transcription.emit(const LiveTranscriptionFlushedEvent(100));
      await stopping;

      expect(repository.recordingUploads, 1);
      expect(
        viewModel.recordingTranscriptionStatus,
        contains('Some audio is missing from live transcription'),
      );
    },
  );

  testWidgets(
    'live recording replaces drafts and saves final text after the stop flush',
    (tester) async {
      final repository = FakeKnowledgeRepository();
      final device = FakeLivePcmCaptureDevice();
      final draftStore = MemoryRecordingDraftStore();
      final transcription = FakeLiveTranscriptionSession();
      await _pumpApp(
        tester,
        repository,
        captureDevice: device,
        recordingDraftStore: draftStore,
        liveTranscriptionFactory: (_) => transcription,
      );

      await _openCaptureLauncher(tester);
      await tester.tap(find.byKey(const Key('capture-recording')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('start-recording')));
      await tester.pumpAndSettle();

      expect(transcription.connectCalls, 1);
      expect(
        find.byKey(const Key('recording-transcription-status')),
        findsOneWidget,
      );
      final pcm = List<int>.filled(4800, 1);
      device.emitPcm(pcm);
      await tester.pump();
      expect(transcription.pcmBytes, pcm);

      for (final text in ['Draft', 'Rewritten draft']) {
        transcription.emit(
          LiveTranscriptionPieceEvent(
            id: 'piece-1',
            text: text,
            startMs: 0,
            endMs: null,
            isFinal: false,
          ),
        );
        await tester.pumpAndSettle();
        expect(find.text('Listening: $text'), findsOneWidget);
      }
      const finalPiece = LiveTranscriptionPieceEvent(
        id: 'piece-1',
        text: 'First final',
        startMs: 0,
        endMs: 100,
        isFinal: true,
      );
      transcription.emit(finalPiece);
      transcription.emit(finalPiece);
      transcription.emit(const LiveTranscriptionGapEvent(70, 80));
      await tester.pumpAndSettle();
      final transcriptField = tester.widget<TextField>(
        find.byKey(const Key('recording-transcript')),
      );
      expect(transcriptField.controller?.text, 'First final');
      expect(find.byKey(const Key('recording-live-preview')), findsNothing);
      expect(
        find.textContaining('Some audio is missing from live transcription'),
        findsOneWidget,
      );

      await tester.ensureVisible(find.byKey(const Key('pause-recording')));
      await tester.tap(find.byKey(const Key('pause-recording')));
      await tester.pumpAndSettle();
      expect(transcription.commitCalls, 1);
      await tester.ensureVisible(find.byKey(const Key('resume-recording')));
      await tester.tap(find.byKey(const Key('resume-recording')));
      await tester.pumpAndSettle();
      device.emitPcm(pcm);
      await tester.pump();
      expect(transcription.pcmBytes.length, 2 * pcm.length);

      await tester.ensureVisible(find.byKey(const Key('stop-recording')));
      await tester.tap(find.byKey(const Key('stop-recording')));
      await tester.pumpAndSettle();

      expect(transcription.commitCalls, 2);
      transcription.emit(const LiveTranscriptionFlushedEvent(100));
      await tester.pumpAndSettle();
      expect(repository.recordingUploads, 0);
      expect(transcription.state, LiveTranscriptionConnectionState.ready);
      transcription.emit(
        const LiveTranscriptionPieceEvent(
          id: 'piece-2',
          text: 'Last final',
          startMs: 100,
          endMs: 199,
          isFinal: true,
        ),
      );
      transcription.emit(const LiveTranscriptionFlushedEvent(200));
      await tester.pumpAndSettle();
      expect(repository.recordingUploads, 1);
      expect(draftStore.draft?.transcript, 'First final\nLast final');
      expect(
        repository.recordingCheckpoints.last.transcript,
        'First final\nLast final',
      );
      expect(
        draftStore.draft?.encoding,
        RecordingDraft.guntherPcm16WavEncoding,
      );
      expect(draftStore.draft?.sampleRate, 24000);
      expect(draftStore.draft?.channels, 1);
      expect(draftStore.draft?.mediaType, 'audio/wav');
    },
  );

  testWidgets(
    'global Capture launcher gives six source types equal placement',
    (tester) async {
      await _pumpApp(tester, FakeKnowledgeRepository());

      await _openCaptureLauncher(tester);

      expect(find.byKey(const Key('capture-quickNote')), findsOneWidget);
      expect(find.byKey(const Key('capture-document')), findsOneWidget);
      expect(find.byKey(const Key('capture-photo')), findsOneWidget);
      expect(find.byKey(const Key('capture-link')), findsOneWidget);
      expect(find.byKey(const Key('capture-recording')), findsOneWidget);
      expect(find.byKey(const Key('capture-web')), findsOneWidget);
      expect(find.text('Destination: Inbox · Organize later'), findsOneWidget);
    },
  );

  testWidgets(
    'capture recovery sheet explains failures and exports redacted diagnostics',
    (tester) async {
      final now = DateTime.utc(2026, 8, 30);
      final outbox = MaintenanceMemoryCaptureOutboxStore(
        entries: [
          CaptureOutboxEntry(
            id: 'diagnostic_entry_01',
            kind: CaptureOutboxKind.quickNote,
            payload: const {
              'title': 'PRIVATE TITLE',
              'content': 'TOP SECRET BODY',
            },
            state: CaptureOutboxState.retryable,
            attemptCount: 2,
            createdAt: now,
            updatedAt: now,
            lastError: 'Backend offline at https://private.example',
            targetWorkspaceId: 'private-workspace-id',
            connectionProfileId: 'private-profile-id',
          ),
        ],
        maintenance: const CaptureOutboxMaintenanceSnapshot(
          manifestHealthy: true,
          confirmedFilesReadyForCleanup: 1,
          quarantinedManifestCount: 0,
        ),
      );
      await _pumpApp(
        tester,
        FakeKnowledgeRepository(failQuickNotes: true),
        captureOutboxStore: outbox,
      );

      await tester.tap(find.byKey(const Key('pending-captures-button')));
      await tester.pumpAndSettle();
      expect(find.textContaining('Failed ·'), findsOneWidget);
      expect(find.byKey(const Key('clean-confirmed-files')), findsOneWidget);

      String? copied;
      tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
        SystemChannels.platform,
        (call) async {
          if (call.method == 'Clipboard.setData') {
            copied =
                (call.arguments as Map<Object?, Object?>)['text'] as String?;
          }
          return null;
        },
      );
      addTearDown(
        () => tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
          SystemChannels.platform,
          null,
        ),
      );
      await tester.tap(find.byKey(const Key('copy-capture-diagnostics')));
      await tester.pumpAndSettle();

      expect(copied, contains('gunther-capture-diagnostics-v1'));
      expect(copied, isNot(contains('PRIVATE TITLE')));
      expect(copied, isNot(contains('TOP SECRET BODY')));
      expect(copied, isNot(contains('private-workspace-id')));
      expect(copied, isNot(contains('private-profile-id')));
      expect(copied, isNot(contains('private.example')));
    },
  );

  testWidgets(
    'partial system share failure is visible without losing siblings',
    (tester) async {
      await _pumpApp(
        tester,
        FakeKnowledgeRepository(),
        systemShareIngress: _StatusShareIngress('partial_failure'),
      );
      await tester.pump(const Duration(milliseconds: 100));

      await tester.tap(find.byKey(const Key('pending-captures-button')));
      await tester.pumpAndSettle();

      expect(
        find.byKey(const Key('system-share-partial-failure')),
        findsOneWidget,
      );
      expect(
        find.textContaining('Some shared items were saved'),
        findsOneWidget,
      );
    },
  );

  testWidgets('document and camera capture upload original assets', (
    tester,
  ) async {
    final repository = FakeKnowledgeRepository();
    final device = FakeCaptureDevice();
    await _pumpApp(tester, repository, captureDevice: device);

    await _openCaptureLauncher(tester);
    await tester.tap(find.byKey(const Key('capture-document')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('choose-document')));
    await tester.pumpAndSettle();

    expect(device.documentPicks, 1);
    expect(repository.uploadedAssets.single.kind, 'file');
    expect(repository.uploadedAssets.single.asset.fileName, 'paper.pdf');

    await _openCaptureLauncher(tester);
    await tester.tap(find.byKey(const Key('capture-photo')));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('take-photo')));
    await tester.pumpAndSettle();

    expect(device.photoSources, [PhotoCaptureSource.camera]);
    expect(repository.uploadedAssets.last.kind, 'image');
    expect(repository.uploadedAssets.last.asset.fileName, 'whiteboard.jpg');
  });

  testWidgets(
    'recording can pause, minimize, finish upload, and become an Inbox source',
    (tester) async {
      final repository = FakeKnowledgeRepository();
      final device = FakeCaptureDevice();
      final draftStore = MemoryRecordingDraftStore();
      await _pumpApp(
        tester,
        repository,
        captureDevice: device,
        recordingDraftStore: draftStore,
      );

      await _openCaptureLauncher(tester);
      await tester.tap(find.byKey(const Key('capture-recording')));
      await tester.pumpAndSettle();

      expect(find.byKey(const Key('recording-workspace')), findsOneWidget);
      expect(
        find.textContaining('full audio stays independent'),
        findsOneWidget,
      );
      expect(find.byKey(const Key('start-recording')), findsOneWidget);

      await tester.enterText(
        find.byKey(const Key('recording-title')),
        'Algorithms lecture',
      );
      await tester.tap(find.byKey(const Key('start-recording')));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 50));

      expect(device.starts, 1);
      expect(find.byKey(const Key('pause-recording')), findsOneWidget);
      await tester.tap(find.byKey(const Key('mark-recording-moment')));
      await tester.tap(find.byKey(const Key('pause-recording')));
      await tester.pump();
      expect(device.pauses, 1);
      await tester.tap(find.byKey(const Key('resume-recording')));
      await tester.pump();
      expect(device.resumes, 1);

      await tester.ensureVisible(find.byKey(const Key('minimize-recording')));
      await tester.tap(find.byKey(const Key('minimize-recording')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('mini-recording-bar')), findsOneWidget);
      expect(find.byKey(const Key('global-capture-button')), findsNothing);

      final miniBar = find.byKey(const Key('mini-recording-bar'));
      await tester.tapAt(tester.getTopLeft(miniBar) + const Offset(24, 20));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('recording-workspace')), findsOneWidget);

      final transcript = List.filled(
        60,
        'Needleman–Wunsch aligns complete sequences.',
      ).join(' ');
      await tester.ensureVisible(find.byKey(const Key('recording-transcript')));
      await tester.enterText(
        find.byKey(const Key('recording-transcript')),
        transcript,
      );
      await tester.ensureVisible(find.byKey(const Key('stop-recording')));
      await tester.tap(find.byKey(const Key('stop-recording')));
      await tester.pumpAndSettle();

      expect(device.stops, 1);
      expect(repository.recordingUploads, 1);
      expect(repository.recordingCompletes, 1);
      expect(find.byKey(const Key('save-recording-inbox')), findsOneWidget);
      expect(draftStore.draft?.localPath, '/tmp/lecture.m4a');
      expect(draftStore.draft?.serverRecordingId, 'recording-1');
      final newRecording = tester.widget<OutlinedButton>(
        find.byKey(const Key('new-recording')),
      );
      expect(newRecording.onPressed, isNull);
      expect(
        find.text('Keep in Inbox before starting another'),
        findsOneWidget,
      );
      expect(draftStore.draft, isNotNull);

      final saveRecording = find.byKey(const Key('save-recording-inbox'));
      await tester.ensureVisible(saveRecording);
      await tester.pumpAndSettle();
      await tester.tap(saveRecording);
      await tester.pumpAndSettle();

      expect(repository.importedSources, hasLength(1));
      expect(repository.importedSources.single.kind, 'recording');
      final parts = repository.importedSources.single.content.split(
        '\n\n## Transcript\n\n',
      );
      expect(parts, hasLength(2));
      expect(parts.first, startsWith('# Algorithms lecture\n\nDuration: '));
      expect(parts.first, contains(' · Captured: '));
      expect(parts.first, endsWith(' · Local recording: recording-1'));
      expect(parts.last, transcript);
      expect(repository.recordingCheckpoints, isNotEmpty);
      expect(draftStore.draft, isNull);
      expect(draftStore.clearCount, 1);
    },
  );

  testWidgets(
    'restores a local-only recording and retries its verified upload',
    (tester) async {
      final draftStore = MemoryRecordingDraftStore(
        RecordingDraft(
          title: 'Recovered lecture',
          context: 'lecture',
          transcript: 'Local transcript survives.',
          durationSeconds: 42,
          moments: const [RecordingMoment(seconds: 12, label: 'Key point')],
          localPath: '/recovery/recovered.m4a',
          fileName: 'recovered.m4a',
          mediaType: 'audio/mp4',
          sizeBytes: 128,
          phase: 'recording',
          checkpointRevision: 3,
          updatedAt: DateTime.utc(2026, 8, 30),
        ),
      );
      final repository = FakeKnowledgeRepository();

      await _pumpApp(
        tester,
        repository,
        captureDevice: FakeCaptureDevice(),
        recordingDraftStore: draftStore,
        settle: false,
      );
      await tester.pump();
      await tester.pump();

      expect(find.byKey(const Key('mini-recording-bar')), findsOneWidget);
      expect(find.text('On device · Tap to retry'), findsOneWidget);
      expect(draftStore.draft?.sizeBytes, 128);
      expect(draftStore.draft?.checkpointRevision, 3);

      final recoveredMiniBar = find.byKey(const Key('mini-recording-bar'));
      await tester.tapAt(
        tester.getTopLeft(recoveredMiniBar) + const Offset(24, 20),
      );
      await tester.pumpAndSettle();
      expect(find.text('ON DEVICE'), findsOneWidget);
      await tester.tap(find.byKey(const Key('retry-recording-upload')));
      await tester.pumpAndSettle();

      expect(repository.recordingUploads, 1);
      expect(repository.recordingCompletes, 1);
      expect(find.byKey(const Key('save-recording-inbox')), findsOneWidget);
      expect(draftStore.draft?.phase, 'completed');
      expect(draftStore.draft?.checkpointRevision, greaterThan(0));

      final saveRecoveredRecording = find.byKey(
        const Key('save-recording-inbox'),
      );
      await tester.ensureVisible(saveRecoveredRecording);
      await tester.pumpAndSettle();
      await tester.tap(saveRecoveredRecording);
      await tester.pumpAndSettle();

      expect(repository.importedSources.single.title, 'Recovered lecture');
      expect(draftStore.draft, isNull);
      expect(draftStore.clearCount, 1);
      expect(draftStore.deletedOriginalPaths, isEmpty);
    },
  );

  testWidgets('quick notes are preserved through the repository', (
    tester,
  ) async {
    final repository = FakeKnowledgeRepository();
    await _pumpApp(tester, repository);

    await _openCaptureLauncher(tester);
    await tester.tap(find.byKey(const Key('capture-quickNote')));
    await tester.pumpAndSettle();
    await tester.enterText(
      find.byKey(const Key('quick-note-content')),
      'Follow up on the bioinformatics lecture.',
    );
    await tester.ensureVisible(find.byKey(const Key('save-quick-note')));
    await tester.tap(find.byKey(const Key('save-quick-note')));
    await tester.pumpAndSettle();

    expect(repository.savedNotes, hasLength(1));
    expect(repository.savedNotes.single.content, contains('bioinformatics'));
  });

  testWidgets(
    'offline quick note remains pending and retries with a stable capture id',
    (tester) async {
      final repository = FakeKnowledgeRepository(failQuickNotes: true);
      final outbox = MemoryCaptureOutboxStore();
      await _pumpApp(tester, repository, captureOutboxStore: outbox);

      await _openCaptureLauncher(tester);
      await tester.tap(find.byKey(const Key('capture-quickNote')));
      await tester.pumpAndSettle();
      await tester.enterText(
        find.byKey(const Key('quick-note-content')),
        'Keep this even while offline.',
      );
      await tester.tap(find.byKey(const Key('save-quick-note')));
      await tester.pumpAndSettle();

      expect(repository.savedNotes, isEmpty);
      expect(repository.attemptedNotes, hasLength(1));
      expect(outbox.entries, hasLength(1));
      final pending = outbox.entries.single;
      expect(pending.state, CaptureOutboxState.retryable);
      expect(repository.attemptedNotes.single.clientCaptureId, pending.id);
      expect(find.byKey(const Key('pending-captures-button')), findsOneWidget);

      repository.failQuickNotes = false;
      await tester.tap(find.byKey(const Key('pending-captures-button')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('pending-captures-sheet')), findsOneWidget);
      await tester.tap(find.byKey(Key('retry-capture-${pending.id}')));
      await tester.pumpAndSettle();

      expect(repository.savedNotes, hasLength(1));
      expect(repository.savedNotes.single.clientCaptureId, pending.id);
      expect(outbox.entries, isEmpty);
      expect(outbox.confirmedIds, [pending.id]);
    },
  );

  testWidgets('link capture rejects non-http URLs before durable enqueue', (
    tester,
  ) async {
    final repository = FakeKnowledgeRepository();
    final outbox = MemoryCaptureOutboxStore();
    await _pumpApp(tester, repository, captureOutboxStore: outbox);

    await _openCaptureLauncher(tester);
    await tester.tap(find.byKey(const Key('capture-link')));
    await tester.pumpAndSettle();
    await tester.enterText(
      find.byKey(const Key('web-snapshot-url')),
      'ftp://example.com/private',
    );
    await tester.tap(find.byKey(const Key('save-web-snapshot')));
    await tester.pumpAndSettle();

    expect(find.text('Enter a complete http or https URL.'), findsOneWidget);
    expect(repository.attemptedWebSnapshots, isEmpty);
    expect(outbox.entries, isEmpty);
    expect(find.byKey(const Key('web-snapshot-url')), findsOneWidget);
  });

  testWidgets(
    'offline webpage snapshot retries with one stable id and clears only on success',
    (tester) async {
      final repository = FakeKnowledgeRepository(
        failWebSnapshots: true,
        webReplayOnSuccess: true,
      );
      final outbox = MemoryCaptureOutboxStore();
      await _pumpApp(tester, repository, captureOutboxStore: outbox);

      await _openCaptureLauncher(tester);
      await tester.tap(find.byKey(const Key('capture-link')));
      await tester.pumpAndSettle();
      await tester.enterText(
        find.byKey(const Key('web-snapshot-url')),
        '  https://example.com/research?q=alignment  ',
      );
      await tester.enterText(
        find.byKey(const Key('web-snapshot-title')),
        'Alignment reference',
      );
      await tester.enterText(
        find.byKey(const Key('web-snapshot-notes')),
        'Use this in the methods chapter.',
      );
      await tester.tap(find.byKey(const Key('save-web-snapshot')));
      await tester.pumpAndSettle();

      expect(repository.savedWebSnapshots, isEmpty);
      expect(repository.attemptedWebSnapshots, hasLength(1));
      expect(outbox.entries, hasLength(1));
      final pending = outbox.entries.single;
      expect(pending.kind, CaptureOutboxKind.link);
      expect(pending.state, CaptureOutboxState.retryable);
      expect(pending.payload, {
        'url': 'https://example.com/research?q=alignment',
        'title': 'Alignment reference',
        'notes': 'Use this in the methods chapter.',
      });
      expect(pending.payload, isNot(contains('content')));
      expect(pending.payload, isNot(contains('clientCaptureId')));
      expect(
        repository.attemptedWebSnapshots.single.clientCaptureId,
        pending.id,
      );

      repository.failWebSnapshots = false;
      await tester.tap(find.byKey(const Key('pending-captures-button')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(Key('retry-capture-${pending.id}')));
      await tester.pumpAndSettle();

      expect(repository.attemptedWebSnapshots, hasLength(2));
      expect(
        repository.attemptedWebSnapshots
            .map((draft) => draft.clientCaptureId)
            .toSet(),
        {pending.id},
      );
      expect(repository.savedWebSnapshots.single.clientCaptureId, pending.id);
      expect(repository.lastWebSnapshotReceipt?.idempotentReplay, isTrue);
      expect(outbox.entries, isEmpty);
      expect(outbox.confirmedIds, [pending.id]);
    },
  );

  testWidgets(
    'audio import uses an app-owned copy until its Source is confirmed',
    (tester) async {
      final repository = FakeKnowledgeRepository();
      final outbox = MemoryCaptureOutboxStore(copyAssets: true);
      final draftStore = MemoryRecordingDraftStore();
      await _pumpApp(
        tester,
        repository,
        captureDevice: FakeCaptureDevice(),
        recordingDraftStore: draftStore,
        captureOutboxStore: outbox,
      );

      await _openCaptureLauncher(tester);
      await tester.tap(find.byKey(const Key('capture-recording')));
      await tester.pumpAndSettle();
      final importAudio = find.byKey(const Key('import-audio'));
      await tester.drag(
        find.descendant(
          of: find.byKey(const Key('recording-workspace')),
          matching: find.byType(ListView),
        ),
        const Offset(0, -650),
      );
      await tester.pumpAndSettle();
      await tester.tap(importAudio);
      await tester.pumpAndSettle();

      expect(outbox.stagedInputs.single.path, '/tmp/import.m4a');
      expect(draftStore.draft?.localPath, startsWith('/app-support/'));
      expect(outbox.entries.single.kind, CaptureOutboxKind.audio);
      expect(
        outbox.entries.single.state,
        CaptureOutboxState.awaitingConfirmation,
      );
      expect(repository.recordingCompletes, 1);

      final save = find.byKey(const Key('save-recording-inbox'));
      await tester.ensureVisible(save);
      await tester.tap(save);
      await tester.pumpAndSettle();

      expect(repository.importedSources.single.kind, 'recording');
      expect(
        repository.importedSources.single.content,
        endsWith(' · Local recording: recording-1\n\n## Transcript\n\n'),
      );
      expect(draftStore.draft, isNull);
      expect(outbox.entries, isEmpty);
      expect(outbox.confirmedIds, hasLength(1));
    },
  );

  testWidgets('startup surfaces staged imported audio in the recording bar', (
    tester,
  ) async {
    const id = 'imported_audio_0001';
    const staged = CapturedAsset(
      path: '/app-support/capture-outbox/files/$id.m4a',
      fileName: 'seminar.m4a',
      mediaType: 'audio/mp4',
      sizeBytes: 4096,
    );
    final createdAt = DateTime.utc(2026, 8, 30);
    final outbox = MemoryCaptureOutboxStore(
      entries: [
        CaptureOutboxEntry(
          id: id,
          kind: CaptureOutboxKind.audio,
          payload: const {
            'workflow': 'recordingImport',
            'title': 'Seminar',
            'serverKind': 'recording',
          },
          stagedFile: const CaptureOutboxFile(
            relativePath: 'files/imported_audio_0001.m4a',
            fileName: 'seminar.m4a',
            mediaType: 'audio/mp4',
            sizeBytes: 4096,
            sha256:
                '0000000000000000000000000000000000000000000000000000000000000000',
          ),
          state: CaptureOutboxState.retryable,
          attemptCount: 1,
          createdAt: createdAt,
          updatedAt: createdAt,
          lastError: 'Previous upload stopped.',
        ),
      ],
      assets: {id: staged},
    );

    await _pumpApp(
      tester,
      FakeKnowledgeRepository(),
      captureDevice: FakeCaptureDevice(),
      captureOutboxStore: outbox,
    );

    expect(find.byKey(const Key('mini-recording-bar')), findsOneWidget);
    expect(find.text('Seminar'), findsOneWidget);
    expect(find.text('On device · Tap to retry'), findsOneWidget);
    expect(find.byKey(const Key('pending-captures-button')), findsOneWidget);
  });

  testWidgets('an unfiled source can be moved from Inbox into a library', (
    tester,
  ) async {
    final repository = FakeKnowledgeRepository(
      inboxItems: [
        InboxItem(
          id: 'source-1',
          itemType: 'source',
          state: 'unfiled',
          title: 'Lecture transcript',
          preview: 'Sequence alignment and scoring.',
          sourceKind: 'recording',
          knowledgeBases: const [],
          sourceId: 'source-1',
          assertionCount: 2,
          createdAt: FakeKnowledgeRepository.now,
          updatedAt: FakeKnowledgeRepository.now,
        ),
      ],
    );
    await _pumpApp(tester, repository);

    await tester.tap(find.byKey(const Key('nav-inbox')));
    await tester.pumpAndSettle();
    expect(find.text('Lecture transcript'), findsOneWidget);
    await tester.tap(find.text('Add to library'));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const Key('file-to-kb-1')));
    await tester.pumpAndSettle();

    expect(repository.filedSources, ['source-1:kb-1']);
    expect(find.text('Lecture transcript'), findsNothing);
  });

  testWidgets(
    'Inbox shows a friendly dismissible retry banner on network errors, lets cards open details, and places Capture at endFloat',
    (tester) async {
      final repository = _FlakyInboxKnowledgeRepository(
        inboxItems: [_fieldNote()],
      );
      await _pumpApp(tester, repository);

      final scaffold = tester.widget<Scaffold>(find.byType(Scaffold).first);
      expect(
        scaffold.floatingActionButtonLocation,
        FloatingActionButtonLocation.endFloat,
      );

      await tester.tap(find.byKey(const Key('nav-inbox')));
      await tester.pumpAndSettle();
      expect(find.text('Field observation'), findsOneWidget);

      // Tapping an Inbox card opens a detail sheet with its full text.
      await tester.tap(find.text('Field observation'));
      await tester.pumpAndSettle();
      expect(find.text('Copy'), findsOneWidget);
      expect(
        find.descendant(
          of: find.byType(BottomSheet),
          matching: find.text('Add to library'),
        ),
        findsOneWidget,
      );
      Navigator.of(tester.element(find.text('Copy'))).pop();
      await tester.pumpAndSettle();

      // A refresh transport error shows friendly guidance instead of raw URI text.
      repository.failNextKnowledgeBases = true;
      await tester.fling(
        find.byKey(const PageStorageKey('inbox-list')),
        const Offset(0, 300),
        1000,
      );
      await tester.pumpAndSettle();
      expect(find.textContaining('HttpException'), findsNothing);
      expect(find.textContaining('https://'), findsNothing);
      expect(find.text('Retry'), findsOneWidget);
      expect(
        tester.widget<AppErrorBanner>(find.byType(AppErrorBanner)).calm,
        isTrue,
      );
      expect(
        find.textContaining('Offline · Showing saved data'),
        findsOneWidget,
      );
      const filters = ['Unfiled', 'Review', 'All'];
      final reads = repository.reads;
      for (final filter in filters) {
        await tester.tap(find.text(filter));
        await tester.pumpAndSettle();
        for (final label in filters) {
          expect(find.text(label), findsOneWidget);
        }
        expect(
          find.text('Field observation'),
          filter == 'Review' ? findsNothing : findsOneWidget,
        );
        if (filter == 'Review') {
          expect(find.text('Nothing needs review'), findsOneWidget);
        }
        expect(repository.reads, reads);
      }
      await tester.tap(find.text('Retry'));
      await tester.pumpAndSettle();
      expect(find.text('Retry'), findsNothing);
      expect(repository.reads, reads + 3);
      expect(find.text('Field observation'), findsOneWidget);
    },
  );

  test(
    'a revoked recording lease skips identity conflict replay and renews on idle retry',
    () async {
      final repository = _RevokedRecordingRepository();
      final outbox = MemoryCaptureOutboxStore(copyAssets: true);
      final model = CaptureViewModel(
        repository,
        FakeCaptureDevice(),
        recordingDraftStore: MemoryRecordingDraftStore(),
        captureOutboxStore: outbox,
        captureTargetProvider: () =>
            (workspaceId: _scope.workspaceId, profileId: _scope.profileId),
      );
      addTearDown(model.dispose);
      await model.importAudio();
      expect(model.recordingPhase, RecordingCapturePhase.localOnly);
      expect(repository.checkpoints, 1);
      expect(repository.metadataReads, 0);
      expect(outbox.entries.single.lastError, 'authorization_required');
      expect(model.error, contains('Reconnect'));
      expect(
        model.outboxUserStatus(outbox.entries.single),
        contains('authorization'),
      );
      final diagnostics = await model.sanitizedOutboxDiagnostics();
      expect(diagnostics, contains('authorization_required'));
      expect(diagnostics, isNot(contains('private.example')));

      repository.renewed = FakeKnowledgeRepository();
      await model.retryRecordingUpload();
      expect(repository.renewed!.recordingUploads, 1);
      expect(model.recordingPhase, RecordingCapturePhase.completed);
      expect(
        outbox.entries.single.state,
        CaptureOutboxState.awaitingConfirmation,
      );
      expect(await model.saveRecordingToInbox(), isTrue);
      expect(outbox.entries, isEmpty);
    },
  );

  test('outbox captures stay bound to their original workspace', () async {
    final repository = FakeKnowledgeRepository(failQuickNotes: true);
    final outbox = MemoryCaptureOutboxStore();
    CaptureTarget? activeTarget = (
      workspaceId: 'workspace-alpha',
      profileId: 'profile-alpha',
    );
    final viewModel = CaptureViewModel(
      repository,
      FakeCaptureDevice(),
      recordingDraftStore: MemoryRecordingDraftStore(),
      captureOutboxStore: outbox,
      captureTargetProvider: () => activeTarget,
    );
    addTearDown(viewModel.dispose);

    expect(
      await viewModel.saveQuickNote(
        const QuickNoteDraft(title: 'Bound note', content: 'Evidence'),
      ),
      isTrue,
    );
    await viewModel.flushCaptureOutbox();
    expect(outbox.entries.single.targetWorkspaceId, 'workspace-alpha');
    expect(outbox.entries.single.connectionProfileId, 'profile-alpha');
    expect(outbox.entries.single.state, CaptureOutboxState.retryable);
    final attempts = repository.attemptedNotes.length;

    activeTarget = (workspaceId: 'workspace-beta', profileId: 'profile-beta');
    repository.failQuickNotes = false;
    expect(await viewModel.retryCapture(outbox.entries.single.id), isFalse);
    expect(repository.attemptedNotes, hasLength(attempts));
    expect(outbox.entries.single.targetWorkspaceId, 'workspace-alpha');
    expect(viewModel.outboxError, contains('another workspace'));
  });

  test(
    'web snapshot retry never moves to the newly active workspace',
    () async {
      final repository = FakeKnowledgeRepository(failWebSnapshots: true);
      final outbox = MemoryCaptureOutboxStore();
      CaptureTarget? activeTarget = (
        workspaceId: 'workspace-web-alpha',
        profileId: 'profile-web-alpha',
      );
      final viewModel = CaptureViewModel(
        repository,
        FakeCaptureDevice(),
        recordingDraftStore: MemoryRecordingDraftStore(),
        captureOutboxStore: outbox,
        captureTargetProvider: () => activeTarget,
      );
      addTearDown(viewModel.dispose);

      expect(
        await viewModel.saveWebSnapshot(
          WebSnapshotDraft(
            url: 'https://example.com/bound',
            title: 'Bound snapshot',
            knowledgeBaseId: 'kb-bound',
          ),
        ),
        isTrue,
      );
      await viewModel.flushCaptureOutbox();
      final pending = outbox.entries.single;
      expect(pending.targetWorkspaceId, 'workspace-web-alpha');
      expect(pending.connectionProfileId, 'profile-web-alpha');
      expect(
        repository.attemptedWebSnapshots.map((draft) => draft.knowledgeBaseId),
        everyElement('kb-bound'),
      );
      expect(
        repository.attemptedWebSnapshots
            .map((draft) => draft.clientCaptureId)
            .toSet(),
        {pending.id},
      );
      final attempts = repository.attemptedWebSnapshots.length;

      activeTarget = (
        workspaceId: 'workspace-web-beta',
        profileId: 'profile-web-beta',
      );
      repository.failWebSnapshots = false;
      expect(await viewModel.retryCapture(pending.id), isFalse);
      expect(repository.attemptedWebSnapshots, hasLength(attempts));
      expect(outbox.entries.single.targetWorkspaceId, 'workspace-web-alpha');
      expect(viewModel.outboxError, contains('another workspace'));
    },
  );

  test(
    'note, file, and link uploads keep their pinned target during a profile switch',
    () async {
      final scenarios =
          <
            ({
              String label,
              CaptureOutboxKind kind,
              Map<String, Object?> payload,
              CapturedAsset? asset,
            })
          >[
            (
              label: 'note',
              kind: CaptureOutboxKind.quickNote,
              payload: const {'title': 'Bound note', 'content': 'Evidence'},
              asset: null,
            ),
            (
              label: 'file',
              kind: CaptureOutboxKind.document,
              payload: const {'title': 'Bound paper', 'serverKind': 'file'},
              asset: const CapturedAsset(
                path: '/app-support/capture-outbox/files/bound-paper.pdf',
                fileName: 'bound-paper.pdf',
                mediaType: 'application/pdf',
                sizeBytes: 32,
              ),
            ),
            (
              label: 'link',
              kind: CaptureOutboxKind.link,
              payload: const {
                'url': 'https://example.com/bound',
                'title': 'Bound snapshot',
              },
              asset: null,
            ),
          ];

      for (final scenario in scenarios) {
        CaptureTarget? activeTarget = (
          workspaceId: 'workspace-alpha',
          profileId: 'profile-alpha',
        );
        final attemptStarted = Completer<void>();
        final continueAttempt = Completer<void>();
        final entryId = 'race_${scenario.label}_0001';
        final asset = scenario.asset;
        final originalTarget = activeTarget;
        final entry = CaptureOutboxEntry(
          id: entryId,
          kind: scenario.kind,
          payload: scenario.payload,
          stagedFile: asset == null
              ? null
              : CaptureOutboxFile(
                  relativePath: 'files/$entryId.asset',
                  fileName: asset.fileName,
                  mediaType: asset.mediaType,
                  sizeBytes: asset.sizeBytes,
                  sha256:
                      '0000000000000000000000000000000000000000000000000000000000000000',
                ),
          state: CaptureOutboxState.pending,
          attemptCount: 0,
          createdAt: DateTime.utc(2026, 8, 30),
          updatedAt: DateTime.utc(2026, 8, 30),
          targetWorkspaceId: originalTarget.workspaceId,
          connectionProfileId: originalTarget.profileId,
        );
        final outbox = MemoryCaptureOutboxStore(
          entries: [entry],
          assets: asset == null ? const {} : {entryId: asset},
          beforeMarkAttemptStarted: (_) async {
            if (!attemptStarted.isCompleted) attemptStarted.complete();
            await continueAttempt.future;
          },
        );
        final repository = _SwitchingCaptureRepository(
          activeTarget: () => activeTarget,
        );
        final viewModel = CaptureViewModel(
          repository,
          FakeCaptureDevice(),
          recordingDraftStore: MemoryRecordingDraftStore(),
          captureOutboxStore: outbox,
          captureTargetProvider: () => activeTarget,
        );

        final flushing = viewModel.flushCaptureOutbox();
        await attemptStarted.future;
        activeTarget = (
          workspaceId: 'workspace-beta',
          profileId: 'profile-beta',
        );
        continueAttempt.complete();

        expect(await flushing, 1, reason: scenario.label);
        expect(repository.deliveries, [
          '${scenario.label}:workspace-alpha:profile-alpha',
        ], reason: scenario.label);
        expect(outbox.entries, isEmpty, reason: scenario.label);
        viewModel.dispose();
      }
    },
  );

  test(
    'recording upload, checkpoints, and Source keep one pinned target during a profile switch',
    () async {
      CaptureTarget? activeTarget = (
        workspaceId: 'workspace-recording-alpha',
        profileId: 'profile-recording-alpha',
      );
      final attemptStarted = Completer<void>();
      final continueAttempt = Completer<void>();
      final outbox = MemoryCaptureOutboxStore(
        copyAssets: true,
        beforeMarkAttemptStarted: (_) async {
          if (!attemptStarted.isCompleted) attemptStarted.complete();
          await continueAttempt.future;
        },
      );
      final repository = _SwitchingCaptureRepository(
        activeTarget: () => activeTarget,
      );
      final viewModel = CaptureViewModel(
        repository,
        FakeCaptureDevice(),
        recordingDraftStore: MemoryRecordingDraftStore(),
        captureOutboxStore: outbox,
        captureTargetProvider: () => activeTarget,
      );
      addTearDown(viewModel.dispose);

      final importing = viewModel.importAudio();
      await attemptStarted.future;
      activeTarget = (
        workspaceId: 'workspace-recording-beta',
        profileId: 'profile-recording-beta',
      );
      continueAttempt.complete();
      await importing;

      expect(viewModel.recordingPhase, RecordingCapturePhase.completed);
      expect(await viewModel.saveRecordingToInbox(), isTrue);
      expect(repository.deliveries, isNotEmpty);
      expect(
        repository.deliveries,
        everyElement(
          endsWith(':workspace-recording-alpha:profile-recording-alpha'),
        ),
      );
      expect(repository.deliveries, contains(startsWith('recording-start:')));
      expect(repository.deliveries, contains(startsWith('recording-upload:')));
      expect(
        repository.deliveries,
        contains(startsWith('recording-complete:')),
      );
      expect(
        repository.deliveries,
        contains(startsWith('recording-checkpoint:')),
      );
      expect(repository.deliveries, contains(startsWith('recording-source:')));
      expect(outbox.entries, isEmpty);
    },
  );

  test(
    'live recording pins its server before microphone startup yields',
    () async {
      CaptureTarget? activeTarget = (
        workspaceId: 'workspace-live-alpha',
        profileId: 'profile-live-alpha',
      );
      final repository = _SwitchingCaptureRepository(
        activeTarget: () => activeTarget,
      );
      final device = _BlockingRecordingCaptureDevice();
      final transcription = FakeLiveTranscriptionSession();
      final transcriptionTargets = <CaptureTarget>[];
      final viewModel = CaptureViewModel(
        repository,
        device,
        recordingDraftStore: MemoryRecordingDraftStore(),
        captureOutboxStore: MemoryCaptureOutboxStore(),
        captureTargetProvider: () => activeTarget,
        liveTranscriptionFactory: (_) {
          transcriptionTargets.add(activeTarget!);
          return transcription;
        },
      );
      addTearDown(viewModel.dispose);

      final starting = viewModel.startRecording('Pinned lecture');
      await device.startRequested.future;
      activeTarget = (
        workspaceId: 'workspace-live-beta',
        profileId: 'profile-live-beta',
      );
      device.continueStart.complete('/tmp/pinned-lecture.m4a');
      await starting;

      expect(repository.deliveries, contains(startsWith('recording-start:')));
      expect(
        repository.deliveries,
        contains(startsWith('recording-checkpoint:')),
      );
      expect(
        repository.deliveries,
        everyElement(endsWith(':workspace-live-alpha:profile-live-alpha')),
      );
      expect(transcriptionTargets, [
        (workspaceId: 'workspace-live-alpha', profileId: 'profile-live-alpha'),
      ]);
      expect(transcription.connectCalls, 1);
    },
  );

  test('legacy saved-link payload upgrades to the snapshot endpoint', () async {
    const id = 'legacy_link_0001';
    final createdAt = DateTime.utc(2026, 8, 29);
    final outbox = MemoryCaptureOutboxStore(
      entries: [
        CaptureOutboxEntry(
          id: id,
          kind: CaptureOutboxKind.link,
          payload: const {
            'title': 'Legacy saved link',
            'kind': 'link',
            'content': 'https://example.com/legacy',
          },
          state: CaptureOutboxState.retryable,
          attemptCount: 1,
          createdAt: createdAt,
          updatedAt: createdAt,
          lastError: 'Upgrade interrupted',
        ),
      ],
    );
    final repository = FakeKnowledgeRepository();
    final viewModel = CaptureViewModel(
      repository,
      FakeCaptureDevice(),
      recordingDraftStore: MemoryRecordingDraftStore(),
      captureOutboxStore: outbox,
    );
    addTearDown(viewModel.dispose);

    await viewModel.restoreCaptureOutbox();

    expect(repository.importedSources, isEmpty);
    expect(repository.attemptedWebSnapshots, hasLength(1));
    expect(
      repository.attemptedWebSnapshots.single.url,
      'https://example.com/legacy',
    );
    expect(repository.attemptedWebSnapshots.single.clientCaptureId, id);
    expect(outbox.entries, isEmpty);
    expect(outbox.confirmedIds, [id]);
  });
}

const _scope = WorkspaceCacheScope(
  profileId: 'profile-test',
  workspaceId: 'workspace-test',
);

Future<ConnectionController> _savedController(ConnectionProbe probe) async {
  final profile = ConnectionProfile(
    id: _scope.profileId,
    workspaceId: _scope.workspaceId,
    label: 'Test workspace',
    baseUri: Uri.parse('https://workspace.example/api/'),
    trustMode: ConnectionTrustMode.system,
    deviceId: 'device-test',
    protocolVersion: 1,
  );
  final secrets = MemoryConnectionSecretStore();
  await secrets.write(
    profile.id,
    ConnectionSecrets(accessToken: 'test-credential'),
  );
  final controller = ConnectionController(
    profileStore: _ProfileStore(
      ConnectionProfileCatalog(
        profiles: [profile],
        activeProfileId: profile.id,
      ),
    ),
    secretStore: secrets,
    probe: probe,
  );
  addTearDown(controller.dispose);
  await controller.loadSavedProfile();
  return controller;
}

class _ProfileStore implements ConnectionProfileStore {
  _ProfileStore(this.catalog);
  ConnectionProfileCatalog catalog;

  @override
  Future<ConnectionProfileCatalog> load() async => catalog;
  @override
  Future<void> save(ConnectionProfileCatalog value) async => catalog = value;
}

class _BootstrapProbe implements ConnectionProbe {
  final ready = Completer<void>();
  ConnectionProbeOutcome outcome = ConnectionProbeOutcome.online;
  int checks = 0;

  @override
  Future<ConnectionProbeResult> check(
    ConnectionProfile profile,
    ConnectionSecrets secrets,
  ) async {
    checks++;
    await ready.future;
    return ConnectionProbeResult(
      outcome: outcome,
      workspaceId: profile.workspaceId,
      protocolVersion: profile.protocolVersion,
    );
  }
}

InboxItem _fieldNote() => InboxItem(
  id: 'note-1',
  itemType: 'quick_note',
  state: 'unfiled',
  title: 'Field observation',
  preview: 'Full capture text that should be readable in detail.',
  sourceKind: 'note',
  knowledgeBases: const [],
  noteId: 'note-1',
  assertionCount: 0,
  createdAt: FakeKnowledgeRepository.now,
  updatedAt: FakeKnowledgeRepository.now,
);

Future<void> _openCaptureLauncher(WidgetTester tester) async {
  await tester.tap(find.byKey(const Key('global-capture-button')));
  await tester.pumpAndSettle();
}

Future<void> _pumpApp(
  WidgetTester tester,
  KnowledgeRepository repository, {
  CaptureDevice? captureDevice,
  RecordingDraftStore? recordingDraftStore,
  CaptureOutboxStore? captureOutboxStore,
  LiveTranscriptionSessionFactory? liveTranscriptionFactory,
  SystemShareIngress? systemShareIngress,
  ConnectionController? connectionController,
  WorkspaceSnapshotCache? workspaceSnapshotCache,
  int Function()? monotonicMs,
  bool settle = true,
}) async {
  tester.view.physicalSize = const Size(390, 844);
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.resetPhysicalSize);
  addTearDown(tester.view.resetDevicePixelRatio);
  await tester.pumpWidget(
    GuntherApp(
      repository: repository,
      captureDevice: captureDevice,
      recordingDraftStore: recordingDraftStore ?? MemoryRecordingDraftStore(),
      captureOutboxStore: captureOutboxStore ?? MemoryCaptureOutboxStore(),
      liveTranscriptionFactory: liveTranscriptionFactory,
      systemShareIngress: systemShareIngress ?? _StatusShareIngress('idle'),
      lostPhotoIngress: _StatusShareIngress('idle'),
      connectionController: connectionController,
      workspaceSnapshotCache: workspaceSnapshotCache,
      monotonicMs: monotonicMs,
    ),
  );
  if (settle) {
    await tester.pumpAndSettle();
  } else {
    await tester.pump();
  }
}

class _ControlledRepository extends FakeKnowledgeRepository
    implements ConnectionAwareKnowledgeRepository {
  _ControlledRepository({super.inboxItems});

  int reads = 0;
  int rotations = 0;
  bool disposed = false;
  VoidCallback? onOverview;
  Overview? overview;
  Completer<void>? readsGate;
  Completer<void>? uploadGate;

  @override
  void rotateIdleConnections() => rotations++;

  @override
  void dispose() => disposed = true;

  @override
  Future<void> createQuickNote(QuickNoteDraft draft) async {
    await uploadGate?.future;
    return super.createQuickNote(draft);
  }

  @override
  Future<Overview> getOverview() async {
    reads++;
    await readsGate?.future;
    onOverview?.call();
    return overview ?? await super.getOverview();
  }

  @override
  Future<List<KnowledgeBaseSummary>> getKnowledgeBases() async {
    reads++;
    await readsGate?.future;
    return super.getKnowledgeBases();
  }

  @override
  Future<List<InboxItem>> getInbox({String? state}) async {
    reads++;
    await readsGate?.future;
    return super.getInbox(state: state);
  }
}

class _PartialShare extends _StatusShareIngress {
  _PartialShare() : super('idle');
  bool fail = true;
  final items = [
    const SystemShareItem(
      id: 'first-share',
      kind: SystemShareKind.text,
      text: 'First',
    ),
    const SystemShareItem(
      id: 'second-share',
      kind: SystemShareKind.text,
      text: 'Second',
    ),
  ];

  @override
  Future<List<SystemShareItem>> pendingItems() async => List.of(items);

  @override
  Future<void> acknowledge(List<String> ids) async {
    if (fail && ids.contains('second-share')) throw StateError('Interrupted');
    items.removeWhere((item) => ids.contains(item.id));
  }
}

class _PendingShare extends _StatusShareIngress {
  _PendingShare() : super('idle');

  final acknowledgement = Completer<void>();
  bool acknowledged = false;

  @override
  Future<List<SystemShareItem>> pendingItems() async => acknowledged
      ? []
      : const [
          SystemShareItem(
            id: 'shared-note',
            kind: SystemShareKind.text,
            text: 'Saved locally',
          ),
        ];

  @override
  Future<void> acknowledge(List<String> ids) async {
    await acknowledgement.future;
    acknowledged = true;
  }
}

class _StatusShareIngress
    implements SystemShareIngress, SystemShareIngressStatusSource {
  _StatusShareIngress(this.state);

  final String state;

  @override
  Future<void> acknowledge(List<String> ids) async {}

  @override
  Future<String> currentStagingState() async => state;

  @override
  Future<List<SystemShareItem>> pendingItems() async => const [];

  @override
  void setItemsAvailableHandler(Future<void> Function()? handler) {}

  @override
  void setStagingStateHandler(void Function(String state)? handler) {
    if (handler != null) scheduleMicrotask(() => handler(state));
  }
}

class MemoryCaptureOutboxStore implements CaptureOutboxStore {
  MemoryCaptureOutboxStore({
    List<CaptureOutboxEntry> entries = const [],
    Map<String, CapturedAsset> assets = const {},
    this.copyAssets = false,
    this.beforeMarkAttemptStarted,
  }) : entries = [...entries],
       assets = {...assets};

  final List<CaptureOutboxEntry> entries;
  final Map<String, CapturedAsset> assets;
  final bool copyAssets;
  final Future<void> Function(String id)? beforeMarkAttemptStarted;
  final List<CapturedAsset> stagedInputs = [];
  final List<String> confirmedIds = [];
  Completer<void>? recoveryGate;
  int recoveries = 0;
  Completer<void>? enqueueGate;
  int _nextId = 0;

  @override
  Future<void> confirmServerSuccess(String id) async {
    final index = entries.indexWhere((entry) => entry.id == id);
    if (index < 0) throw CaptureOutboxEntryNotFoundException(id);
    entries.removeAt(index);
    assets.remove(id);
    confirmedIds.add(id);
  }

  @override
  Future<CaptureOutboxEntry> enqueueAsset({
    required CaptureOutboxKind kind,
    required CapturedAsset asset,
    Map<String, Object?> payload = const <String, Object?>{},
    String? targetWorkspaceId,
    String? connectionProfileId,
  }) async {
    final id = _id();
    final now = DateTime.utc(2026, 8, 30);
    stagedInputs.add(asset);
    final stagedAsset = copyAssets
        ? CapturedAsset(
            path: '/app-support/capture-outbox/files/$id.asset',
            fileName: asset.fileName,
            mediaType: asset.mediaType,
            sizeBytes: asset.sizeBytes,
          )
        : asset;
    final entry = CaptureOutboxEntry(
      id: id,
      kind: kind,
      payload: Map<String, Object?>.unmodifiable(payload),
      stagedFile: CaptureOutboxFile(
        relativePath: 'files/$id.asset',
        fileName: asset.fileName,
        mediaType: asset.mediaType,
        sizeBytes: asset.sizeBytes,
        sha256:
            '0000000000000000000000000000000000000000000000000000000000000000',
      ),
      state: CaptureOutboxState.pending,
      attemptCount: 0,
      createdAt: now,
      updatedAt: now,
      targetWorkspaceId: targetWorkspaceId,
      connectionProfileId: connectionProfileId,
    );
    entries.add(entry);
    assets[id] = stagedAsset;
    return entry;
  }

  @override
  Future<CaptureOutboxEntry> enqueuePayload({
    required CaptureOutboxKind kind,
    required Map<String, Object?> payload,
    String? targetWorkspaceId,
    String? connectionProfileId,
  }) async {
    if (enqueueGate != null) await enqueueGate!.future;
    final now = DateTime.utc(2026, 8, 30);
    final entry = CaptureOutboxEntry(
      id: _id(),
      kind: kind,
      payload: Map<String, Object?>.unmodifiable(payload),
      state: CaptureOutboxState.pending,
      attemptCount: 0,
      createdAt: now,
      updatedAt: now,
      targetWorkspaceId: targetWorkspaceId,
      connectionProfileId: connectionProfileId,
    );
    entries.add(entry);
    return entry;
  }

  @override
  Future<CaptureOutboxEntry> bindUnassignedEntry(
    String id, {
    required String workspaceId,
    required String profileId,
  }) async {
    return _update(
      id,
      (entry) => entry.copyWith(
        targetWorkspaceId: workspaceId,
        connectionProfileId: profileId,
      ),
    );
  }

  @override
  Future<List<CaptureOutboxEntry>> listEntries() async =>
      List<CaptureOutboxEntry>.unmodifiable(entries);

  @override
  Future<CaptureOutboxEntry?> loadEntry(String id) async {
    final index = entries.indexWhere((entry) => entry.id == id);
    return index < 0 ? null : entries[index];
  }

  @override
  Future<CaptureOutboxEntry> markAttemptFailed(
    String id, {
    required String error,
  }) async {
    return _update(
      id,
      (entry) => entry.copyWith(
        state: CaptureOutboxState.retryable,
        updatedAt: DateTime.utc(2026, 8, 30, 0, 1),
        lastError: error,
      ),
    );
  }

  @override
  Future<CaptureOutboxEntry> markAttemptStarted(String id) async {
    await beforeMarkAttemptStarted?.call(id);
    return _update(
      id,
      (entry) => entry.copyWith(
        state: CaptureOutboxState.uploading,
        attemptCount: entry.attemptCount + 1,
        updatedAt: DateTime.utc(2026, 8, 30, 0, 1),
        lastAttemptAt: DateTime.utc(2026, 8, 30, 0, 1),
        clearLastError: true,
      ),
    );
  }

  @override
  Future<CaptureOutboxEntry> markAwaitingConfirmation(String id) async {
    return _update(
      id,
      (entry) => entry.copyWith(
        state: CaptureOutboxState.awaitingConfirmation,
        updatedAt: DateTime.utc(2026, 8, 30, 0, 2),
        clearLastError: true,
      ),
    );
  }

  @override
  Future<List<CaptureOutboxEntry>> recoverInterruptedAttempts() async {
    recoveries++;
    if (recoveryGate != null) await recoveryGate!.future;
    for (var index = 0; index < entries.length; index += 1) {
      final entry = entries[index];
      if (entry.state == CaptureOutboxState.uploading) {
        entries[index] = entry.copyWith(
          state: CaptureOutboxState.retryable,
          updatedAt: DateTime.utc(2026, 8, 30, 0, 2),
          lastError: 'Interrupted upload',
        );
      }
    }
    return listEntries();
  }

  @override
  Future<CapturedAsset> resolveStagedAsset(String id) async {
    final asset = assets[id];
    if (asset == null) {
      throw CaptureOutboxException('Test staged asset "$id" is missing.');
    }
    return asset;
  }

  CaptureOutboxEntry _update(
    String id,
    CaptureOutboxEntry Function(CaptureOutboxEntry entry) update,
  ) {
    final index = entries.indexWhere((entry) => entry.id == id);
    if (index < 0) throw CaptureOutboxEntryNotFoundException(id);
    final updated = update(entries[index]);
    entries[index] = updated;
    return updated;
  }

  String _id() {
    _nextId += 1;
    return 'test_capture_${_nextId.toString().padLeft(8, '0')}';
  }
}

class MaintenanceMemoryCaptureOutboxStore extends MemoryCaptureOutboxStore
    implements CaptureOutboxMaintenanceStore {
  MaintenanceMemoryCaptureOutboxStore({
    super.entries,
    required this.maintenance,
  });

  CaptureOutboxMaintenanceSnapshot maintenance;

  @override
  Future<int> cleanConfirmedFiles() async {
    final count = maintenance.confirmedFilesReadyForCleanup;
    maintenance = CaptureOutboxMaintenanceSnapshot(
      manifestHealthy: maintenance.manifestHealthy,
      confirmedFilesReadyForCleanup: 0,
      quarantinedManifestCount: maintenance.quarantinedManifestCount,
      issueCode: maintenance.issueCode,
    );
    return count;
  }

  @override
  Future<CaptureOutboxMaintenanceSnapshot> inspectMaintenance() async =>
      maintenance;

  @override
  Future<String> quarantineDamagedManifest({
    required bool userConfirmed,
  }) async {
    if (!userConfirmed) throw StateError('confirmation required');
    maintenance = CaptureOutboxMaintenanceSnapshot(
      manifestHealthy: true,
      confirmedFilesReadyForCleanup: 0,
      quarantinedManifestCount: maintenance.quarantinedManifestCount + 1,
    );
    entries.clear();
    return '/quarantine/manifest.json';
  }

  @override
  Future<String> quarantineDamagedCleanupJournal({
    required bool userConfirmed,
  }) async {
    if (!userConfirmed) throw StateError('confirmation required');
    maintenance = CaptureOutboxMaintenanceSnapshot(
      manifestHealthy: maintenance.manifestHealthy,
      confirmedFilesReadyForCleanup: 0,
      quarantinedManifestCount: maintenance.quarantinedManifestCount + 1,
    );
    return '/quarantine/confirmed-cleanup.json';
  }
}

class MemoryRecordingDraftStore implements RecordingDraftStore {
  MemoryRecordingDraftStore([this.draft]);

  RecordingDraft? draft;
  int saveCount = 0;
  int clearCount = 0;
  final List<String> deletedOriginalPaths = [];

  @override
  Future<RecordingDraft?> load() async => draft;

  @override
  Future<CapturedAsset?> resolveLocalAsset(RecordingDraft value) async {
    return CapturedAsset(
      path: value.localPath,
      fileName: value.fileName,
      mediaType: value.mediaType,
      sizeBytes: value.sizeBytes,
    );
  }

  @override
  Future<void> save(RecordingDraft value) async {
    saveCount += 1;
    draft = value;
  }

  @override
  Future<void> clear() async {
    clearCount += 1;
    draft = null;
  }
}

class FakeCaptureDevice implements CaptureDevice {
  int documentPicks = 0;
  int audioPicks = 0;
  int starts = 0;
  int pauses = 0;
  int resumes = 0;
  int stops = 0;
  final List<PhotoCaptureSource> photoSources = [];

  @override
  Future<CapturedAsset?> pickDocument() async {
    documentPicks += 1;
    return const CapturedAsset(
      path: '/tmp/paper.pdf',
      fileName: 'paper.pdf',
      mediaType: 'application/pdf',
      sizeBytes: 128,
    );
  }

  @override
  Future<CapturedAsset?> pickAudio() async {
    audioPicks += 1;
    return const CapturedAsset(
      path: '/tmp/import.m4a',
      fileName: 'import.m4a',
      mediaType: 'audio/mp4',
      sizeBytes: 512,
    );
  }

  @override
  Future<CapturedAsset?> pickPhoto(PhotoCaptureSource source) async {
    photoSources.add(source);
    return const CapturedAsset(
      path: '/tmp/whiteboard.jpg',
      fileName: 'whiteboard.jpg',
      mediaType: 'image/jpeg',
      sizeBytes: 256,
    );
  }

  @override
  Future<String> startRecording(String title) async {
    starts += 1;
    return '/tmp/lecture.m4a';
  }

  @override
  Future<void> pauseRecording() async {
    pauses += 1;
  }

  @override
  Future<void> resumeRecording() async {
    resumes += 1;
  }

  @override
  Future<CapturedAsset> stopRecording() async {
    stops += 1;
    return const CapturedAsset(
      path: '/tmp/lecture.m4a',
      fileName: 'lecture.m4a',
      mediaType: 'audio/mp4',
      sizeBytes: 1024,
    );
  }

  @override
  Future<void> dispose() async {}
}

class FakeLivePcmCaptureDevice extends FakeCaptureDevice
    implements LivePcmCaptureDevice {
  final StreamController<Uint8List> _pcm =
      StreamController<Uint8List>.broadcast();

  void emitPcm(List<int> bytes) => _pcm.add(Uint8List.fromList(bytes));

  @override
  Stream<Uint8List>? get livePcmStream => _pcm.stream;

  @override
  int get livePcmSampleRate => 24000;

  @override
  int get livePcmChannels => 1;

  @override
  String get liveRecordingMediaType => 'audio/wav';

  @override
  Future<String> startRecording(String title) async {
    starts += 1;
    return '/tmp/live.wav';
  }

  @override
  Future<CapturedAsset> stopRecording() async {
    stops += 1;
    if (!_pcm.isClosed) await _pcm.close();
    return const CapturedAsset(
      path: '/tmp/live.wav',
      fileName: 'live.wav',
      mediaType: 'audio/wav',
      sizeBytes: 48,
    );
  }

  @override
  Future<void> dispose() async {
    if (!_pcm.isClosed) await _pcm.close();
  }
}

class _BlockingRecordingCaptureDevice extends FakeCaptureDevice
    implements LivePcmCaptureDevice {
  final Completer<void> startRequested = Completer<void>();
  final Completer<String> continueStart = Completer<String>();
  final StreamController<Uint8List> _pcm =
      StreamController<Uint8List>.broadcast();

  @override
  Stream<Uint8List>? get livePcmStream => _pcm.stream;

  @override
  int get livePcmSampleRate => liveTranscriptionSampleRate;

  @override
  int get livePcmChannels => 1;

  @override
  String get liveRecordingMediaType => 'audio/wav';

  @override
  Future<String> startRecording(String title) {
    starts += 1;
    if (!startRequested.isCompleted) startRequested.complete();
    return continueStart.future;
  }

  @override
  Future<void> dispose() async {
    if (!_pcm.isClosed) await _pcm.close();
  }
}

class FakeLiveTranscriptionSession implements LiveTranscriptionSession {
  final StreamController<LiveTranscriptionEvent> _events =
      StreamController<LiveTranscriptionEvent>.broadcast();
  final List<int> pcmBytes = [];
  final firstCommit = Completer<void>();
  final _commits = <({int untilMs, Completer<bool> done})>[];
  int connectCalls = 0;
  int commitCalls = 0;
  LiveTranscriptionConnectionState _state =
      LiveTranscriptionConnectionState.idle;

  void emit(LiveTranscriptionEvent event) {
    if (event is LiveTranscriptionFlushedEvent &&
        _commits.isNotEmpty &&
        event.untilMs == _commits.first.untilMs) {
      _commits.removeAt(0).done.complete(true);
    }
    _events.add(event);
  }

  @override
  Stream<LiveTranscriptionEvent> get events => _events.stream;

  @override
  LiveTranscriptionConnectionState get state => _state;

  @override
  int get bufferedBytes => 0;

  @override
  int get droppedBytes => 0;

  @override
  Future<void> connect() async {
    connectCalls += 1;
    _state = LiveTranscriptionConnectionState.ready;
    emit(
      const LiveTranscriptionReadyEvent(
        provider: 'sensevoice',
        model: 'sensevoice-small',
        local: true,
        diarize: false,
      ),
    );
  }

  @override
  void appendPcm(Uint8List pcm) => pcmBytes.addAll(pcm);

  @override
  Future<bool> commit() {
    commitCalls += 1;
    final untilMs =
        pcmBytes.length *
        1000 ~/
        (liveTranscriptionSampleRate * liveTranscriptionBytesPerSample);
    final done = Completer<bool>();
    _commits.add((untilMs: untilMs, done: done));
    if (!firstCommit.isCompleted) firstCommit.complete();
    return done.future;
  }

  @override
  Future<void> stop() async {
    _state = LiveTranscriptionConnectionState.stopped;
    for (final commit in _commits) {
      commit.done.complete(false);
    }
    _commits.clear();
  }

  @override
  Future<void> dispose() async {
    await stop();
    if (!_events.isClosed) await _events.close();
  }
}

class FakeKnowledgeRepository
    implements KnowledgeRepository, CaptureTargetRepository {
  static final now = DateTime(2026, 8, 30);

  FakeKnowledgeRepository({
    List<InboxItem> inboxItems = const [],
    this.failQuickNotes = false,
    this.failWebSnapshots = false,
    this.webReplayOnSuccess = false,
  }) : inboxItems = [...inboxItems],
       _recording = _recordingSession(status: 'recording');

  final List<QuickNoteDraft> savedNotes = [];
  final List<QuickNoteDraft> attemptedNotes = [];
  final List<WebSnapshotDraft> savedWebSnapshots = [];
  final List<WebSnapshotDraft> attemptedWebSnapshots = [];
  final List<SourceDraft> importedSources = [];
  final List<String> filedSources = [];
  final List<InboxItem> inboxItems;
  final List<_UploadedAsset> uploadedAssets = [];
  final List<RecordingCheckpointDraft> recordingCheckpoints = [];
  int recordingUploads = 0;
  int recordingCompletes = 0;
  bool failQuickNotes;
  bool failWebSnapshots;
  final bool webReplayOnSuccess;
  WebSnapshotReceipt? lastWebSnapshotReceipt;
  RecordingSession _recording;

  @override
  CaptureTargetLease pinCaptureTarget({
    required String workspaceId,
    required String profileId,
  }) => _BorrowedCaptureTargetLease(this);

  @override
  Future<Overview> getOverview() async => const Overview(
    counts: OverviewCounts(
      sources: 1,
      entities: 2,
      assertions: 1,
      provisional: 0,
    ),
    recentSources: [],
    recentAssertions: [],
  );

  @override
  Future<List<KnowledgeBaseSummary>> getKnowledgeBases() async => [
    KnowledgeBaseSummary(
      id: 'kb-1',
      title: 'Bioinformatics',
      eyebrow: 'Course',
      subtitle: 'Methods, papers, and lectures',
      question: 'How do computational methods explain biological data?',
      description: 'A durable home for the subject.',
      color: 'green',
      status: 'Living',
      sourceCount: 1,
      sessionCount: 0,
      pendingProposalCount: 0,
      createdAt: now,
      updatedAt: now,
    ),
  ];

  @override
  Future<KnowledgeBaseSummary> createKnowledgeBase(
    KnowledgeBaseDraft draft,
  ) async {
    return KnowledgeBaseSummary(
      id: 'kb-created',
      title: draft.title,
      eyebrow: draft.eyebrow,
      subtitle: draft.subtitle,
      question: draft.question,
      description: draft.description,
      color: draft.color,
      status: 'Outline',
      sourceCount: 0,
      sessionCount: 0,
      pendingProposalCount: 0,
      createdAt: now,
      updatedAt: now,
    );
  }

  @override
  Future<List<InboxItem>> getInbox({String? state}) async => state == null
      ? List.unmodifiable(inboxItems)
      : inboxItems.where((item) => item.state == state).toList(growable: false);

  @override
  Future<void> importSource(SourceDraft draft) async {
    importedSources.add(draft);
  }

  @override
  Future<void> createQuickNote(QuickNoteDraft draft) async {
    attemptedNotes.add(draft);
    if (failQuickNotes) throw Exception('Backend offline');
    savedNotes.add(draft);
  }

  @override
  Future<WebSnapshotReceipt> captureWebSnapshot(WebSnapshotDraft draft) async {
    attemptedWebSnapshots.add(draft);
    if (failWebSnapshots) throw Exception('Backend offline');
    savedWebSnapshots.add(draft);
    final receipt = WebSnapshotReceipt(
      sourceId: 'src-web-snapshot',
      idempotentReplay: webReplayOnSuccess,
    );
    lastWebSnapshotReceipt = receipt;
    return receipt;
  }

  @override
  Future<void> uploadAsset(
    CapturedAsset asset, {
    required String title,
    required String kind,
    String? knowledgeBaseId,
    String notes = '',
  }) async {
    uploadedAssets.add(_UploadedAsset(asset: asset, title: title, kind: kind));
  }

  @override
  Future<RecordingSession> startRecordingSession(
    String title,
    String contentType,
  ) async {
    _recording = _recordingSession(
      title: title,
      contentType: contentType,
      status: 'recording',
    );
    return _recording;
  }

  @override
  Future<RecordingSession> getRecordingMetadata(String recordingId) async =>
      _recording;

  @override
  Future<RecordingSession> uploadRecordingFile(
    RecordingSession session,
    CapturedAsset asset, {
    void Function(int sentBytes, int totalBytes)? onProgress,
  }) async {
    recordingUploads += 1;
    onProgress?.call(0, asset.sizeBytes);
    onProgress?.call(asset.sizeBytes, asset.sizeBytes);
    _recording = _recordingSession(
      title: session.title,
      contentType: asset.mediaType,
      status: 'uploading',
      sizeBytes: asset.sizeBytes,
      checkpointRevision: session.checkpointRevision,
      transcript: session.transcript,
    );
    return _recording;
  }

  @override
  Future<RecordingSession> completeRecordingSession(String recordingId) async {
    recordingCompletes += 1;
    _recording = _recordingSession(
      title: _recording.title,
      contentType: _recording.contentType,
      status: 'completed',
      sizeBytes: _recording.sizeBytes,
      checkpointRevision: _recording.checkpointRevision,
      transcript: _recording.transcript,
    );
    return _recording;
  }

  @override
  Future<RecordingSession> checkpointRecording(
    RecordingSession session,
    RecordingCheckpointDraft checkpoint,
  ) async {
    recordingCheckpoints.add(checkpoint);
    _recording = _recordingSession(
      title: session.title,
      contentType: session.contentType,
      status: session.status,
      sizeBytes: session.sizeBytes,
      checkpointRevision: session.checkpointRevision + 1,
      transcript: checkpoint.transcript,
      durationSeconds: checkpoint.durationSeconds,
      moments: checkpoint.moments,
      recordingContext: checkpoint.recordingContext,
    );
    return _recording;
  }

  @override
  Future<void> fileSource(String sourceId, String knowledgeBaseId) async {
    filedSources.add('$sourceId:$knowledgeBaseId');
    inboxItems.removeWhere((item) => item.sourceId == sourceId);
  }

  @override
  Future<void> fileQuickNote(String noteId, String knowledgeBaseId) async {}

  @override
  Future<WebSearchResult> searchWeb(String query) async => WebSearchResult(
    query: query,
    answer: 'Answer',
    sources: const [],
    mode: 'openai',
  );
}

class _RecordingTransport extends FakeKnowledgeRepository {
  _RecordingTransport(this.transport);
  final ConnectionAwareKnowledgeRepository transport;
  late CaptureTargetLease lease;

  @override
  CaptureTargetLease pinCaptureTarget({
    required String workspaceId,
    required String profileId,
  }) => lease = transport.pinCaptureTarget(
    workspaceId: workspaceId,
    profileId: profileId,
  );
}

class _RecordingSocket implements LiveTranscriptionSocket {
  final _messages = StreamController<Object?>();
  bool closed = false;
  @override
  int? get closeCode => null;
  @override
  Stream<Object?> get messages => _messages.stream;
  @override
  void send(String message) {}
  @override
  Future<void> close([int? code, String? reason]) async {
    closed = true;
    await _messages.close();
  }
}

MemoryRecordingDraftStore _recoveredDrafts() => MemoryRecordingDraftStore(
  RecordingDraft(
    title: 'Recovered audio',
    context: 'memo',
    transcript: 'Local version',
    durationSeconds: 12,
    moments: const [],
    localPath: '/recovery/voice.m4a',
    fileName: 'voice.m4a',
    mediaType: 'audio/mp4',
    sizeBytes: 128,
    phase: 'localOnly',
    checkpointRevision: 2,
    serverRecordingId: 'recording-1',
    targetWorkspaceId: _scope.workspaceId,
    connectionProfileId: _scope.profileId,
    updatedAt: FakeKnowledgeRepository.now.toUtc(),
  ),
);

class _RecoveredRecordingRepository extends FakeKnowledgeRepository {
  int metadataReads = 0;
  Completer<void>? metadataGate;
  @override
  Future<RecordingSession> getRecordingMetadata(String recordingId) async {
    metadataReads++;
    await metadataGate?.future;
    return _recordingSession(
      checkpointRevision: 5,
      transcript: 'Server version',
      durationSeconds: 16,
      recordingContext: 'lecture',
      knowledgeBaseId: 'kb-1',
      moments: const [RecordingMoment(seconds: 10, label: 'Server marker')],
    );
  }
}

class _RevokedRecordingRepository extends FakeKnowledgeRepository {
  int checkpoints = 0;
  int metadataReads = 0;
  FakeKnowledgeRepository? renewed;

  @override
  CaptureTargetLease pinCaptureTarget({
    required String workspaceId,
    required String profileId,
  }) {
    expect(workspaceId, _scope.workspaceId);
    expect(profileId, _scope.profileId);
    return _BorrowedCaptureTargetLease(renewed ?? this);
  }

  @override
  Future<RecordingSession> getRecordingMetadata(String recordingId) async {
    metadataReads++;
    return super.getRecordingMetadata(recordingId);
  }

  @override
  Future<RecordingSession> checkpointRecording(
    RecordingSession session,
    RecordingCheckpointDraft checkpoint,
  ) async {
    checkpoints++;
    throw const ApiException(
      'Conflict',
      409,
      errorCode: 'workspace_identity_mismatch',
    );
  }

  @override
  Future<RecordingSession> uploadRecordingFile(
    RecordingSession session,
    CapturedAsset asset, {
    void Function(int sentBytes, int totalBytes)? onProgress,
  }) async {
    throw const ApiException('Denied at https://private.example', 401);
  }
}

class _SwitchingCaptureRepository extends FakeKnowledgeRepository {
  _SwitchingCaptureRepository({required this.activeTarget});

  final CaptureTargetProvider activeTarget;
  final List<String> deliveries = [];

  @override
  CaptureTargetLease pinCaptureTarget({
    required String workspaceId,
    required String profileId,
  }) {
    final active = activeTarget();
    if (active == null ||
        active.workspaceId != workspaceId ||
        active.profileId != profileId) {
      throw StateError('Capture target changed before it could be pinned.');
    }
    return _BorrowedCaptureTargetLease(
      _PinnedCaptureRepository(this, workspaceId, profileId),
    );
  }
}

class _PinnedCaptureRepository extends FakeKnowledgeRepository {
  _PinnedCaptureRepository(this.owner, this.workspaceId, this.profileId);

  final _SwitchingCaptureRepository owner;
  final String workspaceId;
  final String profileId;

  void _record(String kind) {
    owner.deliveries.add('$kind:$workspaceId:$profileId');
  }

  @override
  Future<void> createQuickNote(QuickNoteDraft draft) async {
    _record('note');
  }

  @override
  Future<void> uploadAsset(
    CapturedAsset asset, {
    required String title,
    required String kind,
    String? knowledgeBaseId,
    String notes = '',
  }) async {
    _record('file');
  }

  @override
  Future<WebSnapshotReceipt> captureWebSnapshot(WebSnapshotDraft draft) async {
    _record('link');
    return const WebSnapshotReceipt(
      sourceId: 'src-pinned-snapshot',
      idempotentReplay: false,
    );
  }

  @override
  Future<void> importSource(SourceDraft draft) async {
    if (draft.kind == 'recording') _record('recording-source');
    owner.importedSources.add(draft);
  }

  @override
  Future<RecordingSession> startRecordingSession(
    String title,
    String contentType,
  ) async {
    _record('recording-start');
    return super.startRecordingSession(title, contentType);
  }

  @override
  Future<RecordingSession> getRecordingMetadata(String recordingId) async {
    _record('recording-metadata');
    return super.getRecordingMetadata(recordingId);
  }

  @override
  Future<RecordingSession> uploadRecordingFile(
    RecordingSession session,
    CapturedAsset asset, {
    void Function(int sentBytes, int totalBytes)? onProgress,
  }) async {
    _record('recording-upload');
    return super.uploadRecordingFile(session, asset, onProgress: onProgress);
  }

  @override
  Future<RecordingSession> completeRecordingSession(String recordingId) async {
    _record('recording-complete');
    return super.completeRecordingSession(recordingId);
  }

  @override
  Future<RecordingSession> checkpointRecording(
    RecordingSession session,
    RecordingCheckpointDraft checkpoint,
  ) async {
    _record('recording-checkpoint');
    return super.checkpointRecording(session, checkpoint);
  }
}

class _BorrowedCaptureTargetLease implements CaptureTargetLease {
  const _BorrowedCaptureTargetLease(this.repository);

  @override
  final KnowledgeRepository repository;

  @override
  void close() {}
}

class _UploadedAsset {
  const _UploadedAsset({
    required this.asset,
    required this.title,
    required this.kind,
  });

  final CapturedAsset asset;
  final String title;
  final String kind;
}

RecordingSession _recordingSession({
  String title = 'Voice memo',
  String contentType = 'audio/mp4',
  String status = 'recording',
  int sizeBytes = 0,
  int checkpointRevision = 0,
  String transcript = '',
  int durationSeconds = 0,
  List<RecordingMoment> moments = const [],
  String recordingContext = 'memo',
  String? knowledgeBaseId,
}) {
  return RecordingSession(
    id: 'recording-1',
    title: title,
    status: status,
    fileName: 'recording-1.m4a',
    contentType: contentType,
    sizeBytes: sizeBytes,
    nextExpectedSequence: sizeBytes == 0 ? 0 : 1,
    transcript: transcript,
    durationSeconds: durationSeconds,
    moments: moments,
    recordingContext: recordingContext,
    knowledgeBaseId: knowledgeBaseId,
    checkpointRevision: checkpointRevision,
    recovery: RecordingRecovery(
      canResume: status != 'completed',
      audioAvailable: sizeBytes > 0,
      nextExpectedSequence: sizeBytes == 0 ? 0 : 1,
      checkpointRevision: checkpointRevision,
    ),
    createdAt: FakeKnowledgeRepository.now,
    updatedAt: FakeKnowledgeRepository.now,
    storedAt: FakeKnowledgeRepository.now,
    completedAt: status == 'completed' ? FakeKnowledgeRepository.now : null,
  );
}

class _FlakyInboxKnowledgeRepository extends _ControlledRepository {
  _FlakyInboxKnowledgeRepository({super.inboxItems});

  bool failNextKnowledgeBases = false;

  @override
  Future<List<KnowledgeBaseSummary>> getKnowledgeBases() async {
    if (failNextKnowledgeBases) {
      reads++;
      failNextKnowledgeBases = false;
      throw HttpException(
        'Connection closed before full header was received',
        uri: Uri.parse('https://relay.example.net:6100/api/knowledge-bases'),
      );
    }
    return super.getKnowledgeBases();
  }
}
