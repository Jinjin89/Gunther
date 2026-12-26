import 'package:gunther_mobile/data/models/inbox_item.dart';
import 'package:gunther_mobile/data/models/knowledge_base.dart';
import 'package:gunther_mobile/features/home/presentation/home_view_model.dart';
import 'package:gunther_mobile/shared/widgets/app_error_view.dart';

class InboxViewModel extends WorkspaceViewModel {
  InboxViewModel(
    super.store, {
    super.isAwaitingConnection,
    super.isConnectionOffline,
    super.connectionErrorMessage,
    super.onRetryConnection,
  });

  String? filter;
  String? filingId;
  String? _actionError;

  List<InboxItem> get allItems => store.inboxItems;
  List<InboxItem> get items => filter == null
      ? allItems
      : allItems.where((item) => item.state == filter).toList(growable: false);
  List<KnowledgeBaseSummary> get libraries => store.knowledgeBases;
  bool get hasLibraries => store.hasKnowledgeBases;
  int get allCount => store.inboxAllCount;
  int get unfiledCount => store.inboxUnfiledCount;
  int get reviewCount => store.inboxReviewCount;

  @override
  bool get hasLoaded => store.hasInbox;
  @override
  String? get dataError =>
      _actionError ?? store.inboxError ?? store.knowledgeBasesError;
  @override
  bool get dataErrorIsTransient {
    if (_actionError != null) return false;
    if (store.inboxError != null) return store.inboxErrorIsTransient;
    return store.knowledgeBasesErrorIsTransient;
  }

  @override
  DateTime? get updatedAt {
    if (store.inboxError != null) return store.inboxUpdatedAt;
    if (store.knowledgeBasesError != null) {
      return store.knowledgeBasesUpdatedAt ??
          store.inboxUpdatedAt ??
          store.lastCompleteSyncAt;
    }
    return store.inboxUpdatedAt ?? store.lastCompleteSyncAt;
  }

  Future<void> setFilter(String? state) async {
    if (filter == state) return;
    filter = state;
    safeNotify();
  }

  @override
  Future<void> load() {
    if (_actionError != null) {
      _actionError = null;
      safeNotify();
    }
    return super.load();
  }

  Future<bool> file(InboxItem item, String knowledgeBaseId) async {
    if (filingId != null || !item.canBeFiled) return false;
    filingId = item.id;
    _actionError = null;
    safeNotify();
    try {
      await store.fileInboxItem(item, knowledgeBaseId);
      return true;
    } on Object catch (exception) {
      _actionError = friendlyErrorMessage(exception);
      return false;
    } finally {
      filingId = null;
      safeNotify();
    }
  }

  @override
  void clearDataErrors() {
    _actionError = null;
    store.clearInboxError();
    store.clearKnowledgeBasesError();
  }
}
