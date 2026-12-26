import 'package:gunther_mobile/data/models/capture.dart';
import 'package:gunther_mobile/data/models/inbox_item.dart';
import 'package:gunther_mobile/data/models/knowledge_base.dart';
import 'package:gunther_mobile/data/models/overview.dart';
import 'package:gunther_mobile/data/models/source.dart';
import 'package:gunther_mobile/data/models/web_search.dart';
import 'package:gunther_mobile/data/repositories/knowledge_repository.dart';
import 'package:gunther_mobile/data/services/connection_http_client.dart';
import 'package:gunther_mobile/data/services/knowledge_api_service.dart';
import 'package:gunther_mobile/features/connection/presentation/connection_controller.dart';

/// Routes every operation to the currently paired workspace. Credentials remain
/// in the platform secret store/controller, outside capture payloads.
class ConnectionAwareKnowledgeRepository
    implements KnowledgeRepository, CaptureTargetRepository {
  ConnectionAwareKnowledgeRepository({
    required ConnectionController connections,
  }) : _connections = connections {
    connections.addListener(_sessionChanged);
  }

  final ConnectionController _connections;
  int? _activeEpoch;
  KnowledgeApiService? _activeApi;
  RemoteKnowledgeRepository? _activeRepository;
  bool _disposed = false;

  KnowledgeRepository get _delegate {
    final session = _connections.verifiedSession;
    if (_disposed || session == null) {
      throw StateError('Verify a knowledge workspace before syncing.');
    }
    if (_activeEpoch != session.epoch) {
      final api = _createApi(session);
      final repository = RemoteKnowledgeRepository(apiService: api);
      final outgoing = _activeApi;
      _activeEpoch = session.epoch;
      _activeApi = api;
      _activeRepository = repository;
      outgoing?.close();
    }
    return _activeRepository!;
  }

  KnowledgeApiService _createApi(
    WorkspaceSession session, {
    bool pinned = false,
  }) {
    late final KnowledgeApiService api;
    api = KnowledgeApiService(
      baseUrl: session.profile.baseUri.toString(),
      bearerToken: session.secrets.accessToken,
      workspaceId: session.profile.workspaceId,
      clientFactory: () =>
          createConnectionHttpClient(session.profile, session.secrets),
      beginRequest: () {
        final sequence = _connections.nextRequestSequence();
        return (outcome) {
          if (pinned) {
            if (outcome == ApiRequestOutcome.success &&
                _activeEpoch == session.epoch) {
              _activeApi?.invalidateReadCache();
            }
            if (outcome == ApiRequestOutcome.unauthorized ||
                outcome == ApiRequestOutcome.certificateError ||
                outcome == ApiRequestOutcome.workspaceMismatch ||
                outcome == ApiRequestOutcome.incompatible) {
              api.close();
            }
          }
          _connections.reportTransportOutcome(
            epoch: session.epoch,
            sequence: sequence,
            outcome: outcome,
          );
        };
      },
    );
    return api;
  }

  void _sessionChanged() {
    if (_connections.verifiedSession?.epoch != _activeEpoch) _closeActive();
  }

  void _closeActive() {
    _activeApi?.close();
    _activeApi = null;
    _activeRepository = null;
    _activeEpoch = null;
  }

  void rotateIdleConnections() => _activeApi?.rotateIdleConnections();

  void dispose() {
    _disposed = true;
    _connections.removeListener(_sessionChanged);
    _closeActive();
  }

  @override
  CaptureTargetLease pinCaptureTarget({
    required String workspaceId,
    required String profileId,
  }) {
    final session = _connections.verifiedSession;
    if (_disposed ||
        session == null ||
        session.profile.id != profileId ||
        session.profile.workspaceId != workspaceId) {
      throw StateError(
        'The saved capture target is not the verified workspace.',
      );
    }
    // A selection change cannot redirect or cancel an existing upload.
    final api = _createApi(session, pinned: true);
    return _PinnedCaptureTargetLease(
      api,
      RemoteKnowledgeRepository(apiService: api),
      _connections,
      session,
    );
  }

  @override
  Future<Overview> getOverview() => _delegate.getOverview();

  @override
  Future<List<KnowledgeBaseSummary>> getKnowledgeBases() =>
      _delegate.getKnowledgeBases();

  @override
  Future<KnowledgeBaseSummary> createKnowledgeBase(KnowledgeBaseDraft draft) =>
      _delegate.createKnowledgeBase(draft);

  @override
  Future<List<InboxItem>> getInbox({String? state}) =>
      _delegate.getInbox(state: state);

  @override
  Future<void> importSource(SourceDraft draft) => _delegate.importSource(draft);

  @override
  Future<void> createQuickNote(QuickNoteDraft draft) =>
      _delegate.createQuickNote(draft);

  @override
  Future<WebSnapshotReceipt> captureWebSnapshot(WebSnapshotDraft draft) =>
      _delegate.captureWebSnapshot(draft);

  @override
  Future<void> uploadAsset(
    CapturedAsset asset, {
    required String title,
    required String kind,
    String? knowledgeBaseId,
    String notes = '',
  }) => _delegate.uploadAsset(
    asset,
    title: title,
    kind: kind,
    knowledgeBaseId: knowledgeBaseId,
    notes: notes,
  );

  @override
  Future<RecordingSession> startRecordingSession(
    String title,
    String contentType,
  ) => _delegate.startRecordingSession(title, contentType);

  @override
  Future<RecordingSession> getRecordingMetadata(String recordingId) =>
      _delegate.getRecordingMetadata(recordingId);

  @override
  Future<RecordingSession> uploadRecordingFile(
    RecordingSession session,
    CapturedAsset asset, {
    void Function(int sentBytes, int totalBytes)? onProgress,
  }) => _delegate.uploadRecordingFile(session, asset, onProgress: onProgress);

  @override
  Future<RecordingSession> completeRecordingSession(String recordingId) =>
      _delegate.completeRecordingSession(recordingId);

  @override
  Future<RecordingSession> checkpointRecording(
    RecordingSession session,
    RecordingCheckpointDraft checkpoint,
  ) => _delegate.checkpointRecording(session, checkpoint);

  @override
  Future<void> fileSource(String sourceId, String knowledgeBaseId) =>
      _delegate.fileSource(sourceId, knowledgeBaseId);

  @override
  Future<void> fileQuickNote(String noteId, String knowledgeBaseId) =>
      _delegate.fileQuickNote(noteId, knowledgeBaseId);

  @override
  Future<WebSearchResult> searchWeb(String query) => _delegate.searchWeb(query);
}

class _PinnedCaptureTargetLease implements CaptureTargetLease {
  _PinnedCaptureTargetLease(
    this._api,
    this.repository,
    this._connections,
    this._session,
  ) {
    _connections.addListener(_checkTrust);
  }

  final KnowledgeApiService _api;
  final ConnectionController _connections;
  final WorkspaceSession _session;

  void _checkTrust() {
    if (!_connections.isSessionAuthorized(_session)) close();
  }

  @override
  final KnowledgeRepository repository;

  bool _closed = false;

  @override
  void close() {
    if (_closed) return;
    _closed = true;
    _connections.removeListener(_checkTrust);
    _api.close();
  }
}
