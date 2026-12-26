import 'dart:convert';
import 'dart:io';

import 'package:crypto/crypto.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:gunther_mobile/data/models/inbox_item.dart';
import 'package:gunther_mobile/data/services/workspace_snapshot_cache.dart';

const _scope = WorkspaceCacheScope(profileId: 'p/1', workspaceId: 'w:1');
const _other = WorkspaceCacheScope(profileId: 'p/2', workspaceId: 'w:1');
const _another = WorkspaceCacheScope(profileId: 'p/1', workspaceId: 'w:2');
const _created = '2026-01-01T01:02:03.004Z';
const _updated = '2026-01-02T01:02:03.456789Z';
const _title = '  Original / 标题\n';
const _preview = ' \nPreview, exactly as supplied.  ';
const _reference = {'id': 'kb', 'title': _title};
const _inbox = {
  'id': 'item',
  'itemType': 'source',
  'state': 'needs_review',
  'title': _title,
  'preview': _preview,
  'sourceKind': 'text',
  'knowledgeBases': [_reference],
  'sourceId': 'src',
  'noteId': null,
  'proposalId': 'proposal',
  'proposalStatus': 'pending',
  'assertionCount': 2,
  'createdAt': _created,
  'updatedAt': _updated,
};
const _overview = {
  'counts': {'sources': 1, 'entities': 2, 'assertions': 3, 'provisional': 4},
  'recentSources': [
    {
      'id': 'src',
      'title': _title,
      'kind': 'text',
      'createdAt': _created,
      'assertionCount': 2,
      'entityCount': 1,
    },
  ],
  'recentAssertions': [
    {
      'id': 'assertion',
      'predicate': 'relates',
      'confidence': 0.75,
      'status': 'provisional',
      'subject': {'id': 'subject', 'label': 'S', 'type': 'concept'},
      'object': {'id': 'object', 'label': 'O', 'type': 'concept'},
      'source': {'title': _title},
      'evidence': [
        {'id': 'e', 'quote': _preview, 'locator': 'p. 1'},
      ],
    },
  ],
};
const _base = {
  ..._reference,
  'eyebrow': 'Topic',
  'subtitle': 'Subtitle',
  'question': 'Why?',
  'description': 'Description',
  'color': 'blue',
  'status': 'active',
  'sourceCount': 1,
  'sessionCount': 2,
  'pendingProposalCount': 3,
  'createdAt': _created,
  'updatedAt': _updated,
};

Map<String, Object?> _payload() => {
  'version': 1,
  'profileId': _scope.profileId,
  'workspaceId': _scope.workspaceId,
  'lastCompleteSyncAt': _updated,
  'sections': <String, Object?>{
    'overview': {'updatedAt': _created, 'data': _overview},
    'knowledgeBases': {
      'updatedAt': _updated,
      'data': [_base],
    },
    'inbox': {
      'updatedAt': _updated,
      'data': [_inbox],
    },
  },
};

WorkspaceSnapshotData _decode(Map<String, Object?> json) =>
    WorkspaceSnapshotData.fromJson(json, expectedScope: _scope);

void main() {
  late Directory directory;
  late FileWorkspaceSnapshotCache cache;
  late WorkspaceSnapshotData snapshot;

  setUp(() async {
    directory = await Directory.systemTemp.createTemp('workspace_snapshot_');
    addTearDown(() => directory.delete(recursive: true));
    cache = FileWorkspaceSnapshotCache(
      directoryProvider: () async => directory,
    );
    snapshot = _decode(_payload());
  });

  Future<File> seed() async {
    await cache.save(_scope, snapshot);
    final profile = await directory.list().single as Directory;
    expect(
      profile.path,
      '${directory.path}/${sha256.convert(utf8.encode(_scope.profileId))}',
    );
    final file = await profile.list().single as File;
    expect(
      file.path,
      '${profile.path}/${sha256.convert(utf8.encode(_scope.workspaceId))}.json',
    );
    return file;
  }

  test('round trips all nested models, exact wording and UTC times', () async {
    expect(await cache.load(_scope), isNull);
    final file = await seed();
    expect(jsonDecode(await file.readAsString()), _payload());
    final loaded = (await cache.load(_scope))!;
    expect(loaded.toJson(_scope), _payload());
    expect(loaded.inboxItems!.single.preview, _preview);
    expect(loaded.overview!.recentAssertions.single.sourceTitle, _title);
    expect(loaded.knowledgeBases!.single.updatedAt.isUtc, isTrue);
    expect(loaded.inboxItems!.clear, throwsUnsupportedError);
    expect(
      loaded
          .copyWith(inboxUpdatedAt: DateTime.parse(_updated).toLocal())
          .toJson(_scope),
      _payload(),
    );
  });

  test('ISO timestamps normalize offsets and fractional precision to UTC', () {
    for (final value in [
      '2026-01-01T00:00:00Z',
      '2026-01-01T08:00:00.0+08:00',
    ]) {
      final loaded = _decode({..._payload(), 'lastCompleteSyncAt': value});
      expect(loaded.lastCompleteSyncAt, DateTime.utc(2026));
    }
  });

  test(
    'missing sections stay distinct from successfully loaded empty lists',
    () async {
      const empty = WorkspaceSnapshotData();
      expect(_decode(empty.toJson(_scope)).hasAnyData, isFalse);
      final partial = empty.copyWith(
        inboxItems: const [],
        inboxUpdatedAt: DateTime.parse(_created),
      );
      await cache.save(_scope, partial);
      final loaded = (await cache.load(_scope))!;
      expect(loaded.hasAnyData, isTrue);
      expect(loaded.inboxItems, isEmpty);
      expect(loaded.knowledgeBases, isNull);
      expect(loaded.overview, isNull);
      expect(loaded.lastCompleteSyncAt, isNull);
    },
  );

  for (final memory in [false, true]) {
    test(
      'exact scope isolation and profile removal (memory: $memory)',
      () async {
        final WorkspaceSnapshotCache store = memory
            ? MemoryWorkspaceSnapshotCache()
            : cache;
        await store.save(_scope, snapshot);
        expect(await store.load(_other), isNull);
        expect(await store.load(_another), isNull);
        await store.save(_other, snapshot.copyWith(inboxItems: const []));
        await store.save(_another, snapshot);
        expect((await store.load(_scope))!.inboxItems, hasLength(1));
        await store.deleteProfile(_scope.profileId);
        expect(await store.load(_scope), isNull);
        expect(await store.load(_another), isNull);
        expect((await store.load(_other))!.inboxItems, isEmpty);
      },
    );
  }

  test(
    'invalid headers, sections, timestamps and models reject the whole file',
    () async {
      final file = await seed();
      final sections = _payload()['sections']! as Map<String, Object?>;
      for (final invalid in [
        {..._payload(), 'version': 2},
        {..._payload(), 'profileId': _other.profileId},
        {..._payload(), 'workspaceId': _another.workspaceId},
        {..._payload(), 'lastCompleteSyncAt': 'invalid'},
        {..._payload(), 'sections': <String, Object?>{}},
        for (final badInbox in [
          'invalid',
          {'updatedAt': null, 'data': <Object?>[]},
          {'updatedAt': '2026-02-31T00:00:00.000Z', 'data': <Object?>[]},
          {
            'updatedAt': _updated,
            'data': [null],
          },
          {
            'updatedAt': _updated,
            'data': [
              {..._inbox, 'createdAt': 'invalid'},
            ],
          },
          {
            'updatedAt': _updated,
            'data': [
              {..._inbox, 'id': 3},
            ],
          },
        ])
          {
            ..._payload(),
            'sections': {...sections, 'inbox': badInbox},
          },
      ]) {
        expect(() => _decode(invalid), throwsFormatException);
        await file.writeAsString(jsonEncode(invalid));
        expect(await cache.load(_scope), isNull);
        expect(await file.exists(), isTrue);
      }
      for (final text in ['{', '[]', 'null']) {
        await file.writeAsString(text);
        expect(await cache.load(_scope), isNull);
        expect(await file.readAsString(), text);
      }
    },
  );

  test(
    'load ignores links, directories and oversized files while removal deletes only regular files',
    () async {
      final file = await seed();
      final original = await file.rename('${directory.path}/original');
      final link = await Link(file.path).create(original.path);
      expect(await cache.load(_scope), isNull);
      await cache.deleteProfile(_scope.profileId);
      expect(await link.exists(), isTrue);
      await link.delete();
      final folder = await Directory(file.path).create();
      expect(await cache.load(_scope), isNull);
      await cache.deleteProfile(_scope.profileId);
      expect(await folder.exists(), isTrue);
      await folder.delete();
      await file.writeAsString(
        '${jsonEncode(_payload())}${' ' * FileWorkspaceSnapshotCache.maximumBytes}',
      );
      expect(await cache.load(_scope), isNull);
      await cache.deleteProfile(_scope.profileId);
      expect(await file.exists(), isFalse);
      expect(await file.parent.exists(), isFalse);
      expect(await original.exists(), isTrue);
    },
  );

  test(
    'profile cleanup removes abandoned staging files and corrupt snapshots in that profile only',
    () async {
      final file = await seed();
      await cache.save(_other, snapshot);
      final neighbor =
          await directory.list().where((e) => e.path != file.parent.path).single
              as Directory;
      final otherTemp = await File(
        '${neighbor.path}/unfinished.tmp',
      ).writeAsString('partial');
      await File('${file.path}.123.0.tmp').writeAsString('{');
      await File('${file.parent.path}/broken.json').writeAsString('{');
      await cache.deleteProfile(_scope.profileId);
      expect(await file.parent.exists(), isFalse);
      expect(await otherTemp.readAsString(), 'partial');
      expect((await cache.load(_other))!.toJson(_scope), _payload());
      await cache.deleteProfile(_scope.profileId);
      expect(await neighbor.exists(), isTrue);
    },
  );

  test(
    'profile directory links cannot redirect reads, writes or cleanup',
    () async {
      final file = await seed();
      final profile = file.parent;
      final target = await profile.rename('${directory.path}/target');
      final link = await Link(profile.path).create(target.path);
      final original = await target.list().single as File;
      expect(await cache.load(_scope), isNull);
      await expectLater(
        cache.save(_scope, snapshot.copyWith(inboxItems: const [])),
        throwsA(isA<FileSystemException>()),
      );
      await cache.deleteProfile(_scope.profileId);
      expect(await link.exists(), isTrue);
      expect(jsonDecode(await original.readAsString()), _payload());
    },
  );

  test(
    'failed validation and UTF-8 budget rejection preserve the prior file',
    () async {
      final file = await seed();
      final huge = InboxItem.fromJson({
        ..._inbox,
        'preview': '界' * (FileWorkspaceSnapshotCache.maximumBytes ~/ 3),
      });
      // Missing updatedAt would fail model validation if decoding ran first.
      await expectLater(
        cache.save(_scope, WorkspaceSnapshotData(inboxItems: [huge])),
        throwsA(
          isA<FormatException>().having(
            (error) => error.message,
            'message',
            'Workspace snapshot is too large.',
          ),
        ),
      );
      for (final invalid in [
        const WorkspaceSnapshotData(inboxItems: []),
        snapshot.copyWith(inboxItems: [huge]),
      ]) {
        await expectLater(cache.save(_scope, invalid), throwsFormatException);
        expect(jsonDecode(await file.readAsString()), _payload());
      }
      await cache.save(_scope, snapshot.copyWith(inboxItems: const []));
      expect((await cache.load(_scope))!.inboxItems, isEmpty);
    },
  );

  test('cancelled publication removes only its own staged sibling', () async {
    final file = await seed();
    final unrelated = await File('${file.path}.other.tmp').create();
    var checks = 0;
    await cache.save(
      _scope,
      snapshot.copyWith(inboxItems: const []),
      isCurrent: () => ++checks == 1,
    );
    expect(checks, 2);
    expect(jsonDecode(await file.readAsString()), _payload());
    expect(
      await file.parent.list().map((e) => e.path).toList(),
      unorderedEquals([file.path, unrelated.path]),
    );
  });

  test(
    'queued saves and cleanup follow submission order even with corrupt neighbors',
    () async {
      await File('${directory.path}/invalid.json').writeAsString('{');
      await Future.wait([
        cache.save(_scope, snapshot),
        cache.save(_other, snapshot),
        cache.deleteProfile(_scope.profileId),
        cache.save(_other, snapshot.copyWith(inboxItems: const [])),
      ]);
      expect(await cache.load(_scope), isNull);
      expect((await cache.load(_other))!.inboxItems, isEmpty);
      final unavailable = FileWorkspaceSnapshotCache(
        directoryProvider: () => throw const FileSystemException(),
      );
      expect(await unavailable.load(_scope), isNull);
      await unavailable.deleteProfile(_scope.profileId);
    },
  );
}
