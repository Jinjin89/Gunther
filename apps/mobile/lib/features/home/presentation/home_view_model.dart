import 'package:flutter/foundation.dart';
import 'package:gunther_mobile/data/models/inbox_item.dart';
import 'package:gunther_mobile/data/models/knowledge_base.dart';
import 'package:gunther_mobile/data/models/overview.dart';
import 'package:gunther_mobile/data/stores/workspace_read_store.dart';
import 'package:gunther_mobile/shared/formatters/relative_time.dart';

/// Shared subscription and manual retry for the three workspace tabs.
/// The shell owns the store and decides when a connection needs verification.
abstract class WorkspaceViewModel extends ChangeNotifier {
  WorkspaceViewModel(
    this.store, {
    bool Function()? isAwaitingConnection,
    bool Function()? isConnectionOffline,
    String? Function()? connectionErrorMessage,
    Future<void> Function()? onRetryConnection,
  }) : _isAwaitingConnection = isAwaitingConnection,
       _isConnectionOffline = isConnectionOffline,
       _connectionErrorMessage = connectionErrorMessage,
       _onRetryConnection = onRetryConnection {
    store.addListener(_onStoreChanged);
  }

  @protected
  final WorkspaceReadStore store;
  final bool Function()? _isAwaitingConnection;
  final bool Function()? _isConnectionOffline;
  final String? Function()? _connectionErrorMessage;
  final Future<void> Function()? _onRetryConnection;
  String? _dismissedConnectionError;
  bool _disposed = false;

  bool get hasLoaded;
  DateTime? get updatedAt;
  @protected
  String? get dataError;
  @protected
  bool get dataErrorIsTransient;
  @protected
  void clearDataErrors();

  @protected
  bool get awaitingConnection => _isAwaitingConnection?.call() ?? false;

  String? get connectionError {
    final message = _connectionErrorMessage?.call();
    if (message == _dismissedConnectionError) return null;
    _dismissedConnectionError = null;
    return message;
  }

  String? get error {
    // Observe recovery even while a higher-priority error is visible.
    final connection = connectionError;
    return dataError ?? connection;
  }

  bool get errorIsCalm {
    if (!hasLoaded) return false;
    if (dataError != null) return dataErrorIsTransient;
    return connectionError != null && (_isConnectionOffline?.call() ?? false);
  }

  void clearError() {
    if (hasLoaded) _dismissedConnectionError = _connectionErrorMessage?.call();
    clearDataErrors();
    safeNotify();
  }

  bool get loading =>
      !hasLoaded &&
      (store.isInitialLoading || store.isRefreshing || awaitingConnection);

  String? get bannerMessage {
    if (!errorIsCalm) return error;
    final timestamp = updatedAt;
    const offline = 'Offline · Showing saved data';
    return timestamp == null
        ? offline
        : '$offline from ${formatRelativeTime(timestamp)}';
  }

  Future<void> load() async {
    if (_disposed) return;
    if (_dismissedConnectionError != null) {
      _dismissedConnectionError = null;
      safeNotify();
    }
    if (_onRetryConnection != null) await _onRetryConnection();
    if (!_disposed) await store.refresh(force: true);
  }

  void _onStoreChanged() => safeNotify();

  @protected
  void safeNotify() {
    if (!_disposed) notifyListeners();
  }

  @override
  void dispose() {
    _disposed = true;
    store.removeListener(_onStoreChanged);
    super.dispose();
  }
}

class HomeViewModel extends WorkspaceViewModel {
  HomeViewModel(
    super.store, {
    super.isAwaitingConnection,
    super.isConnectionOffline,
    super.connectionErrorMessage,
    super.onRetryConnection,
  });

  Overview? get overview => store.overview;
  List<KnowledgeBaseSummary> get knowledgeBases => store.knowledgeBases;
  List<InboxItem> get inboxItems => store.inboxItems;
  bool get hasData => store.hasSnapshot;
  bool get hasLibraries => store.hasKnowledgeBases;
  bool get hasInbox => store.hasInbox;

  // The store keeps the Inbox in newest-first order. Retain that order
  // within each group without sorting or copying the entire list.
  Iterable<InboxItem> get recentInbox => inboxItems
      .where((item) => item.state == 'unfiled')
      .followedBy(inboxItems.where((item) => item.state != 'unfiled'))
      .take(3);

  @override
  bool get hasLoaded => hasData;
  @override
  bool get loading =>
      store.isInitialLoading || (!hasData && awaitingConnection);
  @override
  String? get dataError => store.homeError;
  @override
  bool get dataErrorIsTransient {
    if (store.overviewError != null) return store.overviewErrorIsTransient;
    if (store.knowledgeBasesError != null) {
      return store.knowledgeBasesErrorIsTransient;
    }
    return store.inboxErrorIsTransient;
  }

  @override
  DateTime? get updatedAt {
    final synced = store.lastCompleteSyncAt;
    if (store.overviewError != null) return store.overviewUpdatedAt ?? synced;
    if (store.knowledgeBasesError != null) {
      return store.knowledgeBasesUpdatedAt ?? synced;
    }
    if (store.inboxError != null) return store.inboxUpdatedAt ?? synced;
    return synced ??
        store.overviewUpdatedAt ??
        store.knowledgeBasesUpdatedAt ??
        store.inboxUpdatedAt;
  }

  @override
  void clearDataErrors() => store.clearErrors();
}
