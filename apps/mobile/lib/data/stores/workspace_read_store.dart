import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:gunther_mobile/data/models/inbox_item.dart';
import 'package:gunther_mobile/data/models/knowledge_base.dart';
import 'package:gunther_mobile/data/models/overview.dart';
import 'package:gunther_mobile/data/repositories/knowledge_repository.dart';
import 'package:gunther_mobile/data/services/workspace_snapshot_cache.dart';
import 'package:gunther_mobile/shared/widgets/app_error_view.dart';

class WorkspaceReadScope {
  const WorkspaceReadScope({
    required this.profileId,
    required this.workspaceId,
    this.sessionEpoch = 0,
    this.persistCache = true,
  });

  final String profileId;
  final String workspaceId;
  final int sessionEpoch;
  final bool persistCache;

  WorkspaceCacheScope get _cacheScope =>
      WorkspaceCacheScope(profileId: profileId, workspaceId: workspaceId);

  @override
  bool operator ==(Object other) =>
      other is WorkspaceReadScope &&
      profileId == other.profileId &&
      workspaceId == other.workspaceId &&
      sessionEpoch == other.sessionEpoch &&
      persistCache == other.persistCache;

  @override
  int get hashCode =>
      Object.hash(profileId, workspaceId, sessionEpoch, persistCache);
}

class _Section {
  int revision = 0;
  bool dirty = false;
  String? error;
  bool transient = false;

  void invalidate() {
    revision++;
    dirty = true;
  }

  void clearError() {
    error = null;
    transient = false;
  }
}

class WorkspaceReadStore extends ChangeNotifier {
  WorkspaceReadStore({
    required KnowledgeRepository repository,
    WorkspaceSnapshotCache? cache,
    // Suppress rapid picker/sheet resumes after a healthy full refresh.
    this.resumeCooldown = const Duration(seconds: 30),
    DateTime Function()? clock,
    int Function()? monotonicMs,
  }) : _repository = repository,
       _cache = cache,
       _clock = clock ?? DateTime.now,
       _monotonicMs = monotonicMs ?? (() => _uptime.elapsedMilliseconds);

  static final _uptime = Stopwatch()..start();
  final KnowledgeRepository _repository;
  final WorkspaceSnapshotCache? _cache;
  final Duration resumeCooldown;
  final DateTime Function() _clock;
  final int Function() _monotonicMs;

  WorkspaceReadScope? _scope;
  bool _canFetch = false;
  bool _disposed = false;
  int _generation = 0;
  Future<void>? _inFlight;
  bool _hydrating = false;
  bool _persistAfterHydration = false;
  Future<void> _writes = Future.value();
  int? _lastCompleteMonotonicMs;
  WorkspaceSnapshotData _snapshot = const WorkspaceSnapshotData();
  _Section _overview = _Section();
  _Section _bases = _Section();
  _Section _inbox = _Section();

  List<_Section> get _sections => [_overview, _bases, _inbox];
  (int, int, int) get _revisions =>
      (_overview.revision, _bases.revision, _inbox.revision);
  bool _current(int generation) => !_disposed && generation == _generation;
  DateTime _now() => _clock().toUtc();

  Overview? get overview => _snapshot.overview;
  List<KnowledgeBaseSummary> get knowledgeBases =>
      _snapshot.knowledgeBases ?? const [];
  List<InboxItem> get inboxItems => _snapshot.inboxItems ?? const [];
  bool get hasOverview => overview != null;
  bool get hasKnowledgeBases => _snapshot.knowledgeBases != null;
  bool get hasInbox => _snapshot.inboxItems != null;
  bool get hasSnapshot => _snapshot.hasAnyData;
  bool get hasCompleteSnapshot => hasOverview && hasKnowledgeBases && hasInbox;
  bool get isInitialLoading =>
      _canFetch && !hasSnapshot && (isRefreshing || _hydrating);
  bool get isRefreshing => _inFlight != null;
  DateTime? get lastCompleteSyncAt => _snapshot.lastCompleteSyncAt;
  DateTime? get overviewUpdatedAt => _snapshot.overviewUpdatedAt;
  DateTime? get knowledgeBasesUpdatedAt => _snapshot.knowledgeBasesUpdatedAt;
  DateTime? get inboxUpdatedAt => _snapshot.inboxUpdatedAt;
  String? get overviewError => _overview.error;
  String? get knowledgeBasesError => _bases.error;
  String? get inboxError => _inbox.error;
  String? get homeError => overviewError ?? knowledgeBasesError ?? inboxError;
  bool get overviewErrorIsTransient => _overview.transient;
  bool get knowledgeBasesErrorIsTransient => _bases.transient;
  bool get inboxErrorIsTransient => _inbox.transient;
  int get inboxAllCount => inboxItems.length;
  int get inboxUnfiledCount =>
      inboxItems.where((item) => item.state == 'unfiled').length;
  int get inboxReviewCount =>
      inboxItems.where((item) => item.state == 'needs_review').length;

  void activateScope(WorkspaceReadScope? scope, {required bool canFetch}) {
    if (_disposed) return;
    if (scope != null && scope == _scope) {
      if (_canFetch == canFetch) return;
      _canFetch = canFetch;
    } else {
      _generation++;
      _scope = scope;
      _canFetch = scope != null && canFetch;
      _snapshot = const WorkspaceSnapshotData();
      _overview = _Section();
      _bases = _Section();
      _inbox = _Section();
      _lastCompleteMonotonicMs = null;
      _inFlight = null;
      _persistAfterHydration = false;
      _hydrating = scope != null && scope.persistCache && _cache != null;
      if (_hydrating) unawaited(_hydrate(scope!._cacheScope, _generation));
    }
    if (_canFetch && !isRefreshing) {
      unawaited(refresh());
    } else {
      notifyListeners();
    }
  }

  Future<void> _hydrate(WorkspaceCacheScope scope, int generation) async {
    try {
      final cached = await _cache!.load(scope);
      if (!_current(generation) || cached == null || hasCompleteSnapshot) {
        return;
      }
      // Disk can finish after a fast network section. Only fill missing data.
      _snapshot = cached.copyWith(
        overview: overview,
        overviewUpdatedAt: overviewUpdatedAt,
        knowledgeBases: _snapshot.knowledgeBases,
        knowledgeBasesUpdatedAt: knowledgeBasesUpdatedAt,
        inboxItems: _snapshot.inboxItems,
        inboxUpdatedAt: inboxUpdatedAt,
        lastCompleteSyncAt: lastCompleteSyncAt,
      );
    } on Object {
      // A cache miss must not affect the independent network reads.
    } finally {
      if (_current(generation)) {
        _hydrating = false;
        if (_persistAfterHydration) _persist();
        notifyListeners();
      }
    }
  }

  // A forced caller joins the active wave but invalidates its outstanding
  // results. The revision check schedules one fresh wave for all such callers.
  Future<void> refresh({bool force = false}) {
    if (!_canFetch || _disposed) return Future.value();
    final active = _inFlight;
    if (active != null) {
      if (force) _invalidate(_sections);
      return active;
    }
    final done = Completer<void>();
    _inFlight = done.future;
    done.complete(_refreshWave(_generation));
    notifyListeners();
    return done.future;
  }

  Future<void> _refreshWave(int generation) async {
    final start = _revisions;
    final results = await Future.wait([
      _read(
        generation,
        _overview,
        _repository.getOverview,
        (data, at) => _snapshot.copyWith(overview: data, overviewUpdatedAt: at),
      ),
      _read(
        generation,
        _bases,
        _repository.getKnowledgeBases,
        (data, at) => _snapshot.copyWith(
          knowledgeBases: List.unmodifiable(data),
          knowledgeBasesUpdatedAt: at,
        ),
      ),
      _read(
        generation,
        _inbox,
        () => _repository.getInbox(),
        (data, at) => _snapshot.copyWith(
          inboxItems: List.unmodifiable(data),
          inboxUpdatedAt: at,
        ),
      ),
    ]);
    if (!_current(generation)) return;
    final invalidated = start != _revisions;
    if (!invalidated && results.every((ok) => ok)) {
      _snapshot = _snapshot.copyWith(lastCompleteSyncAt: _now());
      _lastCompleteMonotonicMs = _monotonicMs();
    } else {
      _lastCompleteMonotonicMs = null;
    }
    _persist();
    _inFlight = null;
    if (invalidated && _canFetch) {
      unawaited(refresh(force: true));
    } else {
      notifyListeners();
    }
  }

  Future<bool> _read<T>(
    int generation,
    _Section section,
    Future<T> Function() fetch,
    WorkspaceSnapshotData Function(T, DateTime) publish,
  ) async {
    final revision = section.revision;
    bool accepts() => _current(generation) && revision == section.revision;
    try {
      final data = await fetch();
      if (!accepts()) return false;
      _snapshot = publish(data, _now());
      section.clearError();
      section.dirty = false;
    } on Object catch (error) {
      if (!accepts()) return false;
      section.error = friendlyErrorMessage(error);
      section.transient = isTransientTransportError(error);
      notifyListeners();
      return false;
    }
    notifyListeners();
    return true;
  }

  Future<void> refreshIfStale() {
    if (!_canFetch || _disposed) return Future.value();
    final last = _lastCompleteMonotonicMs;
    if (!hasCompleteSnapshot ||
        homeError != null ||
        _sections.any((s) => s.dirty) ||
        last == null ||
        _monotonicMs() - last >= resumeCooldown.inMilliseconds) {
      return refresh();
    }
    return _inFlight ?? Future.value();
  }

  void invalidateAndRefresh() {
    if (_disposed || _scope == null) return;
    _invalidate(_sections);
    if (_canFetch) unawaited(refresh());
  }

  void _invalidate(List<_Section> sections) {
    for (final section in sections) {
      section.invalidate();
    }
    _lastCompleteMonotonicMs = null;
  }

  int _mutationGeneration() {
    if (_disposed || !_canFetch) throw StateError('Workspace is unavailable.');
    return _generation;
  }

  Future<KnowledgeBaseSummary> createKnowledgeBase(
    KnowledgeBaseDraft draft,
  ) async {
    final generation = _mutationGeneration();
    final created = await _repository.createKnowledgeBase(draft);
    if (_current(generation)) {
      _snapshot = _snapshot.copyWith(
        knowledgeBases: List.unmodifiable([
          created,
          ...knowledgeBases.where((base) => base.id != created.id),
        ]),
        knowledgeBasesUpdatedAt: _now(),
      );
      _reconcile([_overview, _bases]);
    }
    return created;
  }

  Future<void> fileInboxItem(InboxItem item, String knowledgeBaseId) async {
    final generation = _mutationGeneration();
    if (!item.canBeFiled) throw StateError('This item cannot be filed.');
    if (item.sourceId != null) {
      await _repository.fileSource(item.sourceId!, knowledgeBaseId);
    } else {
      await _repository.fileQuickNote(item.noteId!, knowledgeBaseId);
    }
    if (!_current(generation)) return;
    _snapshot = _snapshot.copyWith(
      inboxItems: List.unmodifiable([
        for (final entry in inboxItems)
          if (entry.id != item.id)
            entry
          else if (item.sourceId != null && item.assertionCount > 0)
            _filedForReview(entry, knowledgeBaseId),
      ]),
      inboxUpdatedAt: _now(),
    );
    _reconcile(_sections);
  }

  InboxItem _filedForReview(InboxItem item, String knowledgeBaseId) {
    final base = knowledgeBases
        .where((b) => b.id == knowledgeBaseId)
        .firstOrNull;
    return InboxItem(
      id: item.id,
      itemType: item.itemType,
      state: 'needs_review',
      title: item.title,
      preview: item.preview,
      sourceKind: item.sourceKind,
      knowledgeBases: List.unmodifiable([
        ...item.knowledgeBases,
        if (base != null &&
            !item.knowledgeBases.any((ref) => ref.id == base.id))
          InboxKnowledgeBaseRef(id: base.id, title: base.title),
      ]),
      sourceId: item.sourceId,
      noteId: item.noteId,
      proposalId: item.proposalId,
      proposalStatus: item.proposalStatus,
      assertionCount: item.assertionCount,
      createdAt: item.createdAt,
      updatedAt: item.updatedAt,
    );
  }

  void _reconcile(List<_Section> sections) {
    _invalidate(sections);
    _persist();
    if (_canFetch && !isRefreshing) {
      unawaited(refresh(force: true));
    } else {
      notifyListeners();
    }
  }

  void _persist() {
    final scope = _scope;
    final cache = _cache;
    if (scope == null || !scope.persistCache || cache == null || !hasSnapshot) {
      return;
    }
    // Before replacing disk, let it supply any sections a partial wave missed.
    _persistAfterHydration = _hydrating && !hasCompleteSnapshot;
    if (_persistAfterHydration) return;
    final generation = _generation;
    final revisions = _revisions;
    final candidate = _snapshot;
    bool isCurrent() =>
        _current(generation) &&
        revisions == _revisions &&
        identical(candidate, _snapshot);
    _writes = _writes.then((_) async {
      if (!isCurrent()) return;
      try {
        if (cache is FileWorkspaceSnapshotCache) {
          await cache.save(scope._cacheScope, candidate, isCurrent: isCurrent);
        } else {
          await cache.save(scope._cacheScope, candidate);
        }
      } on Object {
        // A failed cache write cannot undo a successful read or mutation.
      }
    });
  }

  void clearErrors() => _clear();
  void clearOverviewError() => _clear(_overview);
  void clearKnowledgeBasesError() => _clear(_bases);
  void clearInboxError() => _clear(_inbox);

  void _clear([_Section? target]) {
    if (_disposed) return;
    var changed = false;
    for (final section in [
      if (hasOverview) _overview,
      if (hasKnowledgeBases) _bases,
      if (hasInbox) _inbox,
    ]) {
      if (section.error == null || (target != null && section != target))
        continue;
      section.clearError();
      changed = true;
    }
    if (changed) notifyListeners();
  }

  @override
  void dispose() {
    _disposed = true;
    super.dispose();
  }
}
