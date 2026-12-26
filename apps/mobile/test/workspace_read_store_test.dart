import 'dart:async';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:gunther_mobile/core/theme/app_theme.dart';
import 'package:gunther_mobile/data/models/inbox_item.dart';
import 'package:gunther_mobile/data/models/knowledge_base.dart';
import 'package:gunther_mobile/data/models/overview.dart';
import 'package:gunther_mobile/data/repositories/knowledge_repository.dart';
import 'package:gunther_mobile/data/services/knowledge_api_service.dart';
import 'package:gunther_mobile/data/services/workspace_snapshot_cache.dart';
import 'package:gunther_mobile/data/stores/workspace_read_store.dart';
import 'package:gunther_mobile/shared/widgets/app_error_view.dart';

const _scope = WorkspaceReadScope(profileId: 'p', workspaceId: 'w');
const _key = WorkspaceCacheScope(profileId: 'p', workspaceId: 'w');
final _old = DateTime.utc(2026, 1, 1);
final _now = DateTime.utc(2026, 1, 2);
const _draft = KnowledgeBaseDraft(title: 'New', question: '', description: '');

Overview _overview(int count) => Overview(
  counts: OverviewCounts(
    sources: count,
    entities: 0,
    assertions: 0,
    provisional: 0,
  ),
  recentSources: const [],
  recentAssertions: const [],
);

KnowledgeBaseSummary _base(String id) => KnowledgeBaseSummary(
  id: id,
  title: id,
  eyebrow: '',
  subtitle: '',
  question: '',
  description: '',
  color: 'green',
  status: 'active',
  sourceCount: 0,
  sessionCount: 0,
  pendingProposalCount: 0,
  createdAt: _old,
  updatedAt: _old,
);

InboxItem _item(
  String id, {
  bool note = false,
  String state = 'unfiled',
  int assertionCount = 0,
}) => InboxItem(
  id: id,
  itemType: note ? 'note' : 'source',
  state: state,
  title: id,
  preview: '',
  knowledgeBases: const [],
  assertionCount: assertionCount,
  createdAt: _old,
  updatedAt: _old,
  sourceId: note ? null : 'source-$id',
  noteId: note ? 'note-$id' : null,
);

final _cached = WorkspaceSnapshotData(
  overview: _overview(1),
  overviewUpdatedAt: _old,
  knowledgeBases: [_base('old')],
  knowledgeBasesUpdatedAt: _old,
  inboxItems: [
    _item('a'),
    _item('b', note: true),
    _item('c', state: 'needs_review'),
  ],
  inboxUpdatedAt: _old,
  lastCompleteSyncAt: _old,
);

class _Repository extends Fake implements KnowledgeRepository {
  final overviews = <Completer<Overview>>[];
  final bases = <Completer<List<KnowledgeBaseSummary>>>[];
  final inboxes = <Completer<List<InboxItem>>>[];
  final filters = <String?>[];
  final filed = <(String, String)>[];
  final creation = Completer<KnowledgeBaseSummary>();

  @override
  Future<Overview> getOverview() {
    overviews.add(Completer());
    return overviews.last.future;
  }

  @override
  Future<List<KnowledgeBaseSummary>> getKnowledgeBases() {
    bases.add(Completer());
    return bases.last.future;
  }

  @override
  Future<List<InboxItem>> getInbox({String? state}) {
    filters.add(state);
    inboxes.add(Completer());
    return inboxes.last.future;
  }

  @override
  Future<KnowledgeBaseSummary> createKnowledgeBase(KnowledgeBaseDraft draft) =>
      creation.future;

  @override
  Future<void> fileSource(String sourceId, String knowledgeBaseId) async {
    filed.add((sourceId, knowledgeBaseId));
  }

  @override
  Future<void> fileQuickNote(String noteId, String knowledgeBaseId) async {
    filed.add((noteId, knowledgeBaseId));
  }

  void expectWaves(int count) {
    expect(overviews, hasLength(count));
    expect(bases, hasLength(count));
    expect(inboxes, hasLength(count));
    expect(filters, everyElement(isNull));
  }

  void finish(int index) {
    overviews[index].complete(_overview(index + 10));
    bases[index].complete([_base('base-$index')]);
    inboxes[index].complete([_item('item-$index')]);
  }
}

class _Cache extends MemoryWorkspaceSnapshotCache {
  final loads = <WorkspaceCacheScope>[];
  final writes = <(WorkspaceCacheScope, WorkspaceSnapshotData)>[];
  Completer<WorkspaceSnapshotData?>? blockedLoad;
  Completer<void>? blockedSave;
  bool fail = false;

  @override
  Future<WorkspaceSnapshotData?> load(WorkspaceCacheScope scope) {
    loads.add(scope);
    if (fail) throw const FileSystemException();
    return blockedLoad?.future ?? super.load(scope);
  }

  @override
  Future<void> save(
    WorkspaceCacheScope scope,
    WorkspaceSnapshotData snapshot,
  ) async {
    writes.add((scope, snapshot));
    if (fail) throw const FileSystemException();
    if (blockedSave != null) await blockedSave!.future;
    await super.save(scope, snapshot);
  }

  Future<void> seed() => super.save(_key, _cached);
}

Future<void> _settle() => Future<void>.delayed(Duration.zero);

void main() {
  late _Repository repo;
  late _Cache cache;
  late WorkspaceReadStore store;
  late int elapsed;
  late DateTime wall;

  setUp(() {
    repo = _Repository();
    cache = _Cache();
    elapsed = 0;
    wall = _now.toLocal();
    store = WorkspaceReadStore(
      repository: repo,
      cache: cache,
      clock: () => wall,
      monotonicMs: () => elapsed,
    );
  });

  test(
    'unpaired and unverified scopes never authorize workspace calls',
    () async {
      store.activateScope(null, canFetch: true);
      await store.refresh(force: true);
      store.invalidateAndRefresh();
      await store.refreshIfStale();
      expect(cache.loads, isEmpty);
      expect(store.isInitialLoading, isFalse);
      await cache.seed();
      store.activateScope(_scope, canFetch: false);
      await _settle();
      expect(store.hasCompleteSnapshot, isTrue);
      expect(store.isRefreshing, isFalse);
      await store.refresh();
      await store.refreshIfStale();
      await expectLater(store.createKnowledgeBase(_draft), throwsStateError);
      await expectLater(
        store.fileInboxItem(_item('a'), 'kb'),
        throwsStateError,
      );
      repo.expectWaves(0);
      store.activateScope(_scope, canFetch: true);
      expect(store.hasSnapshot, isTrue);
      expect(cache.loads, [_key]);
      repo.expectWaves(1);
      repo.finish(0);
      await store.refresh();
    },
  );

  test(
    'cold launch hydrates, coalesces triggers, then publishes sections immediately',
    () async {
      await cache.seed();
      store.activateScope(_scope, canFetch: true);
      expect(store.isInitialLoading, isTrue);
      final refresh = store.refresh();
      expect(store.refresh(), same(refresh));
      expect(store.refreshIfStale(), same(refresh));
      store.activateScope(_scope, canFetch: true);
      await _settle();
      repo.expectWaves(1);
      expect(store.isInitialLoading, isFalse);
      expect(store.isRefreshing, isTrue);
      expect(store.lastCompleteSyncAt, _old);
      expect(store.inboxAllCount, 3);
      expect(store.inboxUnfiledCount, 2);
      expect(store.inboxReviewCount, 1);
      repo.overviews.single.complete(_overview(7));
      await _settle();
      expect(store.overview!.counts.sources, 7);
      expect(store.overviewUpdatedAt, _now);
      expect(store.knowledgeBasesUpdatedAt, _old);
      expect(store.lastCompleteSyncAt, _old);
      expect(cache.writes, isEmpty);
      repo.bases.single.complete([]);
      repo.inboxes.single.complete([]);
      await refresh;
      await _settle();
      expect(store.hasCompleteSnapshot, isTrue);
      expect(store.isRefreshing, isFalse);
      expect(store.inboxItems, isEmpty);
      expect(store.inboxUpdatedAt!.isUtc, isTrue);
      expect(store.knowledgeBases.clear, throwsUnsupportedError);
      expect(store.lastCompleteSyncAt, _now);
      expect(cache.writes.single.$2.lastCompleteSyncAt, _now);
      repo.expectWaves(1);
    },
  );

  test(
    'forced retries join an active wave and schedule exactly one fresh wave',
    () async {
      store.activateScope(_scope, canFetch: true);
      final first = store.refresh();
      expect(store.refresh(force: true), same(first));
      expect(store.refresh(force: true), same(first));
      repo.expectWaves(1);
      repo.finish(0);
      await first;
      expect(store.isRefreshing, isTrue);
      expect(store.hasSnapshot, isFalse);
      expect(store.lastCompleteSyncAt, isNull);
      expect(cache.writes, isEmpty);
      repo.expectWaves(2);
      final followUp = store.refresh();
      repo.finish(1);
      await followUp;
      repo.expectWaves(2);
      expect(store.overview!.counts.sources, 11);
      expect(store.knowledgeBases.single.id, 'base-1');
      expect(store.inboxItems.single.id, 'item-1');
      expect(store.lastCompleteSyncAt, _now);
      expect(store.isRefreshing, isFalse);
    },
  );

  test(
    'dismissal preserves every unloaded error until successful retry',
    () async {
      store.activateScope(_scope, canFetch: true);
      repo.overviews.single.completeError(TimeoutException('offline'));
      repo.bases.single.completeError(const SocketException('offline'));
      repo.inboxes.single.completeError(const HttpException('offline'));
      await store.refresh();
      var notifications = 0;
      store.addListener(() => notifications++);
      store.clearOverviewError();
      store.clearKnowledgeBasesError();
      store.clearInboxError();
      store.clearErrors();
      expect(notifications, 0);
      expect(store.overviewError, isNotNull);
      expect(store.knowledgeBasesError, isNotNull);
      expect(store.inboxError, isNotNull);
      expect(store.overviewErrorIsTransient, isTrue);
      expect(store.knowledgeBasesErrorIsTransient, isTrue);
      expect(store.inboxErrorIsTransient, isTrue);
      final retry = store.refresh();
      repo.finish(1);
      await retry;
      expect(store.homeError, isNull);
    },
  );

  test(
    'dismiss all clears errors only for loaded sections, including empty lists',
    () async {
      await cache.save(
        _key,
        WorkspaceSnapshotData(
          overview: _overview(0),
          overviewUpdatedAt: _old,
          inboxItems: const [],
          inboxUpdatedAt: _old,
        ),
      );
      store.activateScope(_scope, canFetch: true);
      repo.overviews.single.completeError(TimeoutException('offline'));
      repo.bases.single.completeError(const SocketException('offline'));
      repo.inboxes.single.completeError(const HttpException('offline'));
      await store.refresh();
      expect(store.overviewError, isNotNull);
      expect(store.inboxError, isNotNull);
      store.clearErrors();
      expect(store.overviewError, isNull);
      expect(store.inboxError, isNull);
      expect(store.knowledgeBasesError, isNotNull);
      expect(store.homeError, store.knowledgeBasesError);
    },
  );

  test(
    'partial failure retains cache, records typed errors and retries after dismissal',
    () async {
      await cache.seed();
      store.activateScope(_scope, canFetch: true);
      repo.overviews.single.complete(_overview(2));
      repo.bases.single.completeError(const HttpException('interrupted'));
      repo.inboxes.single.completeError(const ApiException('denied', 401));
      await store.refresh();
      await _settle();
      expect(store.overview!.counts.sources, 2);
      expect(store.knowledgeBases.single.id, 'old');
      expect(store.knowledgeBasesUpdatedAt, _old);
      expect(store.inboxAllCount, 3);
      expect(store.inboxError, isNotNull);
      expect(store.homeError, store.knowledgeBasesError);
      expect(store.knowledgeBasesErrorIsTransient, isTrue);
      expect(store.inboxErrorIsTransient, isFalse);
      expect(store.lastCompleteSyncAt, _old);
      expect(cache.writes.single.$2.inboxUpdatedAt, _old);
      store.clearKnowledgeBasesError();
      expect(store.knowledgeBasesErrorIsTransient, isFalse);
      expect(store.homeError, store.inboxError);
      store.clearInboxError();
      expect(store.homeError, isNull);
      final retry = store.refreshIfStale();
      repo.expectWaves(2);
      repo.finish(1);
      await retry;
      expect(store.lastCompleteSyncAt, _now);
      expect(store.knowledgeBases.single.id, 'base-1');
    },
  );

  test(
    'late disk data fills only missing sections after partial network success',
    () async {
      cache.blockedLoad = Completer();
      store.activateScope(_scope, canFetch: true);
      repo.overviews.single.complete(_overview(8));
      repo.bases.single.completeError(TimeoutException('request'));
      repo.inboxes.single.complete([]);
      await store.refresh();
      expect(store.hasKnowledgeBases, isFalse);
      expect(cache.writes, isEmpty);
      cache.blockedLoad!.complete(_cached);
      await _settle();
      expect(store.overview!.counts.sources, 8);
      expect(store.inboxItems, isEmpty);
      expect(store.knowledgeBases.single.id, 'old');
      expect(store.knowledgeBasesErrorIsTransient, isTrue);
      expect(cache.writes.single.$2.overviewUpdatedAt, _now);
      expect(cache.writes.single.$2.lastCompleteSyncAt, _old);
    },
  );

  for (final next in const <WorkspaceReadScope?>[
    WorkspaceReadScope(profileId: 'other', workspaceId: 'w'),
    WorkspaceReadScope(profileId: 'p', workspaceId: 'other'),
    WorkspaceReadScope(profileId: 'p', workspaceId: 'w', sessionEpoch: 1),
    WorkspaceReadScope(profileId: 'p', workspaceId: 'w', persistCache: false),
    null,
  ]) {
    test(
      'scope change rejects late reads and mutation for ${next?.profileId}/${next?.workspaceId}/${next?.sessionEpoch}/${next?.persistCache}',
      () async {
        await cache.seed();
        store.activateScope(_scope, canFetch: true);
        final old = store.refresh();
        final creation = store.createKnowledgeBase(_draft);
        await _settle();
        expect(store.hasSnapshot, isTrue);
        store.activateScope(next, canFetch: next != null);
        expect(store.hasSnapshot, isFalse);
        repo.creation.complete(_base('created'));
        repo.finish(0);
        await old;
        await creation;
        expect(cache.writes, isEmpty);
        if (next == null) {
          expect(store.hasSnapshot, isFalse);
          expect(store.isRefreshing, isFalse);
          repo.expectWaves(1);
        } else {
          expect(store.isRefreshing, isTrue);
          repo.expectWaves(2);
          repo.finish(1);
          await store.refresh();
          await _settle();
          expect(store.overview!.counts.sources, 11);
          if (next.persistCache) {
            expect(
              cache.writes.single.$1,
              WorkspaceCacheScope(
                profileId: next.profileId,
                workspaceId: next.workspaceId,
              ),
            );
          } else {
            expect(cache.loads, [_key]);
            expect(cache.writes, isEmpty);
          }
        }
      },
    );
  }

  test('disconnect ignores late hydration and skips queued writes', () async {
    cache.blockedLoad = Completer();
    store.activateScope(_scope, canFetch: false);
    store.activateScope(null, canFetch: false);
    cache.blockedLoad!.complete(_cached);
    await _settle();
    expect(store.hasSnapshot, isFalse);
    cache.blockedSave = Completer();
    store.activateScope(_scope, canFetch: true);
    repo.finish(0);
    await store.refresh();
    await _settle();
    expect(cache.writes, hasLength(1));
    final second = store.refresh();
    repo.finish(1);
    await second;
    store.activateScope(null, canFetch: false);
    cache.blockedSave!.complete();
    await _settle();
    expect(cache.writes, hasLength(1));
  });

  test(
    'create deduplicates, protects already published sections and reconciles once',
    () async {
      await cache.seed();
      store.activateScope(_scope, canFetch: true);
      final first = store.refresh();
      repo.overviews.single.complete(_overview(5));
      await _settle();
      final created = _base('old');
      repo.creation.complete(created);
      expect(await store.createKnowledgeBase(_draft), same(created));
      expect(store.knowledgeBases.single, same(created));
      await _settle();
      expect(cache.writes.single.$2.knowledgeBases!.single, same(created));
      repo.bases.single.complete([_base('stale')]);
      repo.inboxes.single.complete([]);
      await first;
      expect(store.knowledgeBases.single, same(created));
      expect(store.inboxItems, isEmpty);
      expect(store.lastCompleteSyncAt, _old);
      repo.expectWaves(2);
      repo.finish(1);
      await store.refresh();
      expect(store.lastCompleteSyncAt, _now);
      repo.expectWaves(2);
    },
  );

  test(
    'filing and invalidation during a wave reject stale results and coalesce follow-up',
    () async {
      await cache.seed();
      store.activateScope(_scope, canFetch: true);
      await _settle();
      final first = store.refresh();
      await store.fileInboxItem(store.inboxItems.first, 'kb');
      expect(store.inboxUnfiledCount, 1);
      await store.fileInboxItem(store.inboxItems.first, 'kb');
      expect(repo.filed, [('source-a', 'kb'), ('note-b', 'kb')]);
      expect(store.inboxUnfiledCount, 0);
      await expectLater(
        store.fileInboxItem(store.inboxItems.single, 'kb'),
        throwsStateError,
      );
      store.invalidateAndRefresh();
      store.invalidateAndRefresh();
      repo.expectWaves(1);
      repo.overviews.single.completeError(TimeoutException('stale'));
      repo.bases.single.complete([]);
      repo.inboxes.single.complete(_cached.inboxItems);
      await first;
      expect(store.homeError, isNull);
      expect(store.inboxItems.single.id, 'c');
      expect(store.knowledgeBases.single.id, 'old');
      expect(cache.writes.last.$2.inboxItems!.single.id, 'c');
      repo.expectWaves(2);
      repo.finish(1);
      await store.refreshIfStale();
      repo.expectWaves(2);
    },
  );

  test(
    'monotonic cooldown ignores wall clock, retries manual, failed and dirty reads',
    () async {
      store.activateScope(_scope, canFetch: true);
      repo.finish(0);
      await store.refresh();
      wall = wall.add(const Duration(days: 5));
      elapsed = 29999;
      await store.refreshIfStale();
      repo.expectWaves(1);
      elapsed++;
      final stale = store.refreshIfStale();
      repo.expectWaves(2);
      repo.finish(1);
      await stale;
      final manual = store.refresh(force: true);
      repo.overviews.last.completeError(const SocketException('offline'));
      repo.bases.last.complete([]);
      repo.inboxes.last.complete([]);
      await manual;
      expect(store.overviewErrorIsTransient, isTrue);
      expect(store.overview!.counts.sources, 11);
      final retry = store.refreshIfStale();
      repo.expectWaves(4);
      repo.finish(3);
      await retry;
      expect(store.homeError, isNull);
      expect(store.overviewErrorIsTransient, isFalse);
      store.invalidateAndRefresh();
      final dirty = store.refreshIfStale();
      repo.expectWaves(5);
      repo.finish(4);
      await dirty;
      await store.refreshIfStale();
      repo.expectWaves(5);
    },
  );

  test(
    'idle creation publishes immediately and skips superseded queued snapshots',
    () async {
      cache.blockedSave = Completer();
      store.activateScope(_scope, canFetch: true);
      repo.finish(0);
      await store.refresh();
      await _settle();
      expect(cache.writes, hasLength(1));

      repo.creation.complete(_base('created'));
      await store.createKnowledgeBase(_draft);
      expect(store.knowledgeBases.map((base) => base.id), [
        'created',
        'base-0',
      ]);
      repo.expectWaves(2);
      repo.finish(1);
      await store.refresh();
      cache.blockedSave!.complete();
      await _settle();
      expect(cache.writes, hasLength(2));
      expect(cache.writes.last.$2.knowledgeBases!.single.id, 'base-1');
    },
  );

  test(
    'filing keeps a reviewable source in position and cached after a failed reconciliation',
    () async {
      store.activateScope(_scope, canFetch: true);
      final source = InboxItem.fromJson({
        ..._item('source', assertionCount: 2).toJson(),
        'title': '  Original title  ',
        'preview': '  Text\n',
        'proposalId': 'proposal',
        'knowledgeBases': [
          {'id': 'prior', 'title': 'Prior'},
        ],
      });
      repo.overviews.single.complete(_overview(3));
      repo.bases.single.complete([_base('selected')]);
      repo.inboxes.single.complete([_item('first'), source, _item('last')]);
      await store.refresh();
      await store.fileInboxItem(source, 'selected');
      expect(store.inboxItems.map((item) => item.id), [
        'first',
        'source',
        'last',
      ]);
      final updated = store.inboxItems[1];
      expect(updated.toJson(), {
        ...source.toJson(),
        'state': 'needs_review',
        'knowledgeBases': [
          {'id': 'prior', 'title': 'Prior'},
          {'id': 'selected', 'title': 'selected'},
        ],
      });
      expect(store.inboxReviewCount, 1);
      expect(store.inboxUnfiledCount, 2);
      expect(updated.canBeFiled, isFalse);
      final followUp = store.refresh();
      repo.overviews.last.complete(_overview(3));
      repo.bases.last.complete([]);
      repo.inboxes.last.completeError(const SocketException('offline'));
      await followUp;
      await _settle();
      expect(store.inboxErrorIsTransient, isTrue);
      expect(store.inboxItems[1], same(updated));
      expect(
        (await cache.load(_key))!.inboxItems![1].toJson(),
        updated.toJson(),
      );
    },
  );

  test(
    'filing with unavailable library metadata keeps reviewable sources only',
    () async {
      store.activateScope(_scope, canFetch: true);
      final source = _item('a', assertionCount: 1);
      final note = _item('b', note: true, assertionCount: 1);
      final plain = _item('c');
      repo.overviews.single.complete(_overview(3));
      repo.bases.single.complete([]);
      repo.inboxes.single.complete([source, note, plain]);
      await store.refresh();
      for (final item in [source, note, plain]) {
        await store.fileInboxItem(item, 'unknown');
      }
      expect(store.inboxItems.single.id, 'a');
      expect(store.inboxItems.single.knowledgeBases, isEmpty);
      expect(store.inboxReviewCount, 1);
      expect(store.inboxUnfiledCount, 0);
      repo.finish(1);
      await store.refresh();
      repo.finish(2);
      await store.refresh();
    },
  );

  test('cache failures never change successful network results', () async {
    cache.fail = true;
    store.activateScope(_scope, canFetch: true);
    repo.finish(0);
    await store.refresh();
    await _settle();
    expect(store.hasCompleteSnapshot, isTrue);
    expect(store.homeError, isNull);
    expect(store.lastCompleteSyncAt, _now);
  });

  test(
    'dispose suppresses late notifications, saves and further reads',
    () async {
      cache.blockedLoad = Completer();
      store.activateScope(_scope, canFetch: true);
      final pending = store.refresh();
      var notifications = 0;
      store.addListener(() => notifications++);
      store.dispose();
      repo.finish(0);
      cache.blockedLoad!.complete(_cached);
      await pending;
      await store.refresh();
      await _settle();
      expect(notifications, 0);
      expect(cache.writes, isEmpty);
      repo.expectWaves(1);
    },
  );

  test(
    'typed transport errors and safe messages never expose exception details',
    () {
      const detail = 'HttpException https://internal.invalid/';
      for (final error in [
        TimeoutException(detail),
        const HttpException(detail),
        const SocketException(detail),
      ]) {
        expect(isTransientTransportError(error), isTrue);
        expect(friendlyErrorMessage(error), isNot(contains(detail)));
      }
      for (final error in [
        const TlsException(detail),
        const ApiException(detail, 403),
        const FormatException(detail),
        StateError(detail),
        Exception(detail),
      ]) {
        expect(isTransientTransportError(error), isFalse);
        expect(friendlyErrorMessage(error), isNot(contains(detail)));
      }
    },
  );

  testWidgets('calm and error banners keep retry and dismiss controls', (
    tester,
  ) async {
    var retries = 0;
    var dismissals = 0;
    for (final calm in [true, false]) {
      await tester.pumpWidget(
        MaterialApp(
          theme: AppTheme.light,
          home: Scaffold(
            body: AppErrorBanner(
              message: 'Offline',
              calm: calm,
              onRetry: () => retries++,
              onDismiss: () => dismissals++,
            ),
          ),
        ),
      );
      final box = tester.widget<DecoratedBox>(
        find
            .descendant(
              of: find.byType(AppErrorBanner),
              matching: find.byType(DecoratedBox),
            )
            .first,
      );
      final style = box.decoration as BoxDecoration;
      expect(
        style.color,
        calm ? AppTheme.hover : AppTheme.light.colorScheme.errorContainer,
      );
      expect(
        style.border,
        calm ? Border.all(color: AppTheme.lineStrong) : null,
      );
      await tester.tap(find.text('Retry'));
      await tester.tap(find.byTooltip('Dismiss'));
    }
    expect(retries, 2);
    expect(dismissals, 2);
  });
}
