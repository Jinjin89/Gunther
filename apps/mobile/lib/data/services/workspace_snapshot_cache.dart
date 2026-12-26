import 'dart:convert';
import 'dart:io';

import 'package:crypto/crypto.dart';
import 'package:gunther_mobile/data/models/inbox_item.dart';
import 'package:gunther_mobile/data/models/knowledge_base.dart';
import 'package:gunther_mobile/data/models/overview.dart';
import 'package:path_provider/path_provider.dart';

class WorkspaceCacheScope {
  const WorkspaceCacheScope({
    required this.profileId,
    required this.workspaceId,
  });

  final String profileId;
  final String workspaceId;

  @override
  bool operator ==(Object other) =>
      other is WorkspaceCacheScope &&
      profileId == other.profileId &&
      workspaceId == other.workspaceId;

  @override
  int get hashCode => Object.hash(profileId, workspaceId);
}

class WorkspaceSnapshotData {
  const WorkspaceSnapshotData({
    this.overview,
    this.overviewUpdatedAt,
    this.knowledgeBases,
    this.knowledgeBasesUpdatedAt,
    this.inboxItems,
    this.inboxUpdatedAt,
    this.lastCompleteSyncAt,
  });

  final Overview? overview;
  final DateTime? overviewUpdatedAt;
  final List<KnowledgeBaseSummary>? knowledgeBases;
  final DateTime? knowledgeBasesUpdatedAt;
  final List<InboxItem>? inboxItems;
  final DateTime? inboxUpdatedAt;
  final DateTime? lastCompleteSyncAt;

  bool get hasAnyData =>
      overview != null || knowledgeBases != null || inboxItems != null;

  WorkspaceSnapshotData copyWith({
    Overview? overview,
    DateTime? overviewUpdatedAt,
    List<KnowledgeBaseSummary>? knowledgeBases,
    DateTime? knowledgeBasesUpdatedAt,
    List<InboxItem>? inboxItems,
    DateTime? inboxUpdatedAt,
    DateTime? lastCompleteSyncAt,
  }) => WorkspaceSnapshotData(
    overview: overview ?? this.overview,
    overviewUpdatedAt: overviewUpdatedAt ?? this.overviewUpdatedAt,
    knowledgeBases: knowledgeBases ?? this.knowledgeBases,
    knowledgeBasesUpdatedAt:
        knowledgeBasesUpdatedAt ?? this.knowledgeBasesUpdatedAt,
    inboxItems: inboxItems ?? this.inboxItems,
    inboxUpdatedAt: inboxUpdatedAt ?? this.inboxUpdatedAt,
    lastCompleteSyncAt: lastCompleteSyncAt ?? this.lastCompleteSyncAt,
  );

  Map<String, Object?> toJson(WorkspaceCacheScope scope) {
    Map<String, Object?>? section(Object? data, DateTime? updatedAt) =>
        data == null
        ? null
        : {'updatedAt': updatedAt?.toUtc().toIso8601String(), 'data': data};

    return {
      'version': 1,
      'profileId': scope.profileId,
      'workspaceId': scope.workspaceId,
      'lastCompleteSyncAt': lastCompleteSyncAt?.toUtc().toIso8601String(),
      'sections': {
        'overview': section(overview?.toJson(), overviewUpdatedAt),
        'knowledgeBases': section(
          knowledgeBases?.map((base) => base.toJson()).toList(),
          knowledgeBasesUpdatedAt,
        ),
        'inbox': section(
          inboxItems?.map((item) => item.toJson()).toList(),
          inboxUpdatedAt,
        ),
      },
    };
  }

  factory WorkspaceSnapshotData.fromJson(
    Map<String, Object?> json, {
    required WorkspaceCacheScope expectedScope,
  }) {
    if (json['version'] is! int ||
        json['version'] != 1 ||
        json['profileId'] != expectedScope.profileId ||
        json['workspaceId'] != expectedScope.workspaceId ||
        !json.containsKey('lastCompleteSyncAt')) {
      throw const FormatException('Invalid workspace snapshot header.');
    }
    try {
      final sections = json['sections'] as Map<String, Object?>;
      (T?, DateTime?) section<T>(String name, T Function(Object) decode) {
        if (!sections.containsKey(name)) {
          throw const FormatException('Missing snapshot section.');
        }
        final section = sections[name] as Map<String, Object?>?;
        if (section == null) return (null, null);
        return (decode(section['data']!), _timestamp(section['updatedAt']));
      }

      List<T> models<T>(Object data, T Function(Map<String, Object?>) decode) =>
          List<T>.unmodifiable(
            (data as List<Object?>).map(
              (model) => decode(model as Map<String, Object?>),
            ),
          );
      final (overview, overviewAt) = section(
        'overview',
        (data) => Overview.fromJson(data as Map<String, Object?>),
      );
      final (bases, basesAt) = section(
        'knowledgeBases',
        (data) => models(data, KnowledgeBaseSummary.fromJson),
      );
      final (inbox, inboxAt) = section(
        'inbox',
        (data) => models(data, InboxItem.fromJson),
      );
      final complete = json['lastCompleteSyncAt'];
      return WorkspaceSnapshotData(
        overview: overview,
        overviewUpdatedAt: overviewAt,
        knowledgeBases: bases,
        knowledgeBasesUpdatedAt: basesAt,
        inboxItems: inbox,
        inboxUpdatedAt: inboxAt,
        lastCompleteSyncAt: complete == null ? null : _timestamp(complete),
      );
    } on TypeError {
      throw const FormatException('Invalid workspace snapshot data.');
    }
  }

  // Check the civil time before applying the offset. DateTime.parse alone
  // normalizes out-of-range days into the next month.
  static final _isoTimestamp = RegExp(
    r'^([+-]?\d{4,6}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):?[0-5]\d)$',
  );

  static DateTime _timestamp(Object? value) {
    final civil = _isoTimestamp.firstMatch(value as String)?.group(1);
    if (civil == null ||
        !DateTime.parse('${civil}Z').toIso8601String().startsWith(civil)) {
      throw const FormatException('Invalid workspace snapshot timestamp.');
    }
    return DateTime.parse(value).toUtc();
  }
}

abstract interface class WorkspaceSnapshotCache {
  Future<WorkspaceSnapshotData?> load(WorkspaceCacheScope scope);
  Future<void> save(WorkspaceCacheScope scope, WorkspaceSnapshotData snapshot);
  Future<void> deleteProfile(String profileId);
}

class FileWorkspaceSnapshotCache implements WorkspaceSnapshotCache {
  FileWorkspaceSnapshotCache({Future<Directory> Function()? directoryProvider})
    : _directoryProvider = directoryProvider ?? _defaultDirectory;

  // Bound startup decoding of summaries and previews. Never truncate the
  // unfiltered Inbox, since doing so would change the offline filter counts.
  static const int maximumBytes = 8 * 1024 * 1024;
  final Future<Directory> Function() _directoryProvider;
  Future<void> _writes = Future.value();
  static int _sequence = 0;

  static Future<Directory> _defaultDirectory() async {
    final support = await getApplicationSupportDirectory();
    return Directory('${support.path}/workspace_cache');
  }

  static String _digest(String id) =>
      sha256.convert(utf8.encode(id)).toString();

  Future<Directory> _profileDirectory(String profileId) async {
    final root = await _directoryProvider();
    final profile = Directory('${root.path}/${_digest(profileId)}');
    // Listing with followLinks: false only protects entries inside the
    // directory. Reject links at the cache and profile boundaries as well.
    for (final directory in [root, profile]) {
      final type = await FileSystemEntity.type(
        directory.path,
        followLinks: false,
      );
      if (type != FileSystemEntityType.directory &&
          type != FileSystemEntityType.notFound) {
        throw const FileSystemException('Invalid workspace cache directory.');
      }
    }
    return profile;
  }

  Future<File> _file(WorkspaceCacheScope scope) async {
    final directory = await _profileDirectory(scope.profileId);
    return File('${directory.path}/${_digest(scope.workspaceId)}.json');
  }

  static Future<Map<String, Object?>?> _read(File file) async {
    if (await FileSystemEntity.type(file.path, followLinks: false) !=
            FileSystemEntityType.file ||
        await file.length() > maximumBytes) {
      return null;
    }
    final bytes = await file.readAsBytes();
    if (bytes.length > maximumBytes) return null;
    return jsonDecode(utf8.decode(bytes)) as Map<String, Object?>;
  }

  @override
  Future<WorkspaceSnapshotData?> load(WorkspaceCacheScope scope) async {
    try {
      final json = await _read(await _file(scope));
      if (json == null) return null;
      return WorkspaceSnapshotData.fromJson(json, expectedScope: scope);
    } on Object {
      // A corrupt or unavailable cache is a miss, never a startup error.
      return null;
    }
  }

  Future<void> _enqueue(Future<void> Function() action) {
    final result = _writes.then((_) => action());
    // Report failures to the writer without poisoning subsequent operations.
    _writes = result.catchError((Object _) {});
    return result;
  }

  @override
  Future<void> save(
    WorkspaceCacheScope scope,
    WorkspaceSnapshotData snapshot, {
    bool Function()? isCurrent,
  }) => _enqueue(() async {
    if (isCurrent?.call() == false) return;
    final payload = jsonEncode(snapshot.toJson(scope));
    final bytes = utf8.encode(payload);
    if (bytes.length > maximumBytes) {
      throw const FormatException('Workspace snapshot is too large.');
    }
    WorkspaceSnapshotData.fromJson(
      jsonDecode(payload) as Map<String, Object?>,
      expectedScope: scope,
    );
    final file = await _file(scope);
    await file.parent.create(recursive: true);
    final micros = DateTime.now().microsecondsSinceEpoch;
    final temp = File('${file.path}.$micros.${_sequence++}.tmp');
    await temp.create(exclusive: true);
    var published = false;
    try {
      await temp.writeAsBytes(bytes, flush: true);
      if (isCurrent?.call() == false) return;
      await temp.rename(file.path);
      published = true;
    } finally {
      if (!published) {
        try {
          await temp.delete();
        } on FileSystemException {
          // Preserve the original failure if cleanup also fails.
        }
      }
    }
  });

  @override
  Future<void> deleteProfile(String profileId) => _enqueue(() async {
    try {
      final directory = await _profileDirectory(profileId);
      await for (final entry in directory.list(followLinks: false)) {
        if (entry is! File) continue;
        try {
          if (await FileSystemEntity.type(entry.path, followLinks: false) ==
              FileSystemEntityType.file) {
            await entry.delete();
          }
        } on FileSystemException {
          // Keep cleaning other files, including interrupted staging writes.
        }
      }
      await directory.delete();
    } on Object {
      // Profile removal also works without access to the cache directory.
    }
  });
}

class MemoryWorkspaceSnapshotCache implements WorkspaceSnapshotCache {
  final _snapshots = <WorkspaceCacheScope, WorkspaceSnapshotData>{};

  @override
  Future<WorkspaceSnapshotData?> load(WorkspaceCacheScope scope) async =>
      _snapshots[scope];

  @override
  Future<void> save(
    WorkspaceCacheScope scope,
    WorkspaceSnapshotData snapshot,
  ) async {
    _snapshots[scope] = snapshot;
  }

  @override
  Future<void> deleteProfile(String profileId) async {
    _snapshots.removeWhere((scope, _) => scope.profileId == profileId);
  }
}
