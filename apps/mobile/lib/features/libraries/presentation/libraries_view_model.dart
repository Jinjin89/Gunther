import 'package:gunther_mobile/data/models/knowledge_base.dart';
import 'package:gunther_mobile/features/home/presentation/home_view_model.dart';
import 'package:gunther_mobile/shared/widgets/app_error_view.dart';

class LibrariesViewModel extends WorkspaceViewModel {
  LibrariesViewModel(
    super.store, {
    super.isAwaitingConnection,
    super.isConnectionOffline,
    super.connectionErrorMessage,
    super.onRetryConnection,
  });

  bool creating = false;
  String? createError;

  List<KnowledgeBaseSummary> get libraries => store.knowledgeBases;

  @override
  bool get hasLoaded => store.hasKnowledgeBases;
  @override
  String? get dataError => store.knowledgeBasesError;
  @override
  bool get dataErrorIsTransient => store.knowledgeBasesErrorIsTransient;
  @override
  DateTime? get updatedAt =>
      store.knowledgeBasesUpdatedAt ?? store.lastCompleteSyncAt;

  Future<bool> create(KnowledgeBaseDraft draft) async {
    if (creating) return false;
    creating = true;
    createError = null;
    safeNotify();
    try {
      await store.createKnowledgeBase(draft);
      return true;
    } on Object catch (exception) {
      createError = friendlyErrorMessage(exception);
      return false;
    } finally {
      creating = false;
      safeNotify();
    }
  }

  @override
  void clearDataErrors() => store.clearKnowledgeBasesError();

  void clearCreateError() {
    if (createError == null) return;
    createError = null;
    safeNotify();
  }
}
