import 'dart:async';

import 'package:flutter/material.dart';
import 'package:gunther_mobile/app.dart';
import 'package:gunther_mobile/data/repositories/connection_aware_knowledge_repository.dart';
import 'package:gunther_mobile/data/services/connection_http_client.dart';
import 'package:gunther_mobile/data/services/connection_profile_store.dart';
import 'package:gunther_mobile/data/services/live_transcription_service.dart';
import 'package:gunther_mobile/data/services/platform_connection_secret_store.dart';
import 'package:gunther_mobile/data/services/workspace_connection_service.dart';
import 'package:gunther_mobile/features/connection/presentation/connection_controller.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  final profileStore = FileConnectionProfileStore();
  final secretStore = PlatformConnectionSecretStore();
  final connectionController = ConnectionController(
    profileStore: profileStore,
    secretStore: secretStore,
    probe: const WorkspaceConnectionProbe(),
  );
  // Load saved local credentials before the first frame, then probe the
  // network in the background so launch never blocks on a slow mobile link.
  await connectionController.loadSavedProfile();

  final repository = ConnectionAwareKnowledgeRepository(
    connections: connectionController,
  );
  runApp(
    GuntherApp(
      repository: repository,
      connectionController: connectionController,
      liveTranscriptionFactory: (context) {
        try {
          final session = connectionController.verifiedSession;
          if (session == null) return null;
          return LiveTranscriptionService(
            baseUri: session.profile.baseUri,
            bearerToken: session.secrets.accessToken,
            workspaceId: session.profile.workspaceId,
            authorizationListenable: connectionController,
            isAuthorized: () =>
                connectionController.isSessionAuthorized(session),
            httpClient: createConnectionHttpClient(
              session.profile,
              session.secrets,
            ),
            context: context,
          );
        } on ArgumentError {
          // Local recording remains available when the profile cannot start STT.
          return null;
        } on FormatException {
          return null;
        }
      },
    ),
  );
  unawaited(connectionController.ensureVerified(silent: true));
}
