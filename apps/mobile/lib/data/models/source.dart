class SourceSummary {
  const SourceSummary({
    required this.id,
    required this.title,
    required this.kind,
    required this.createdAt,
    required this.assertionCount,
    required this.entityCount,
    this.isDerived = false,
    this.upstreamStale = false,
    this.origin,
  });

  factory SourceSummary.fromJson(Map<String, Object?> json) {
    return SourceSummary(
      id: json['id']! as String,
      title: json['title']! as String,
      kind: json['kind']! as String,
      createdAt: DateTime.parse(json['createdAt']! as String),
      assertionCount: json['assertionCount']! as int,
      entityCount: json['entityCount']! as int,
      isDerived: json['isDerived'] as bool? ?? false,
      upstreamStale: json['upstreamStale'] as bool? ?? false,
      origin: json['origin'] as Map<String, Object?>?,
    );
  }

  final String id;
  final String title;
  final String kind;
  final DateTime createdAt;
  final int assertionCount;
  final int entityCount;
  final bool isDerived;
  final bool upstreamStale;
  final Map<String, Object?>? origin;

  Map<String, Object?> toJson() => {
    'id': id,
    'title': title,
    'kind': kind,
    'createdAt': createdAt.toUtc().toIso8601String(),
    'assertionCount': assertionCount,
    'entityCount': entityCount,
    if (isDerived) 'isDerived': true,
    if (upstreamStale) 'upstreamStale': true,
    if (origin != null) 'origin': origin,
  };
}

class SourceDraft {
  const SourceDraft({
    required this.title,
    required this.kind,
    required this.content,
    this.knowledgeBaseId,
  });

  final String title;
  final String kind;
  final String content;
  final String? knowledgeBaseId;

  Map<String, Object?> toJson() => {
    'title': title,
    'kind': kind,
    'content': content,
    if (knowledgeBaseId != null) 'knowledgeBaseId': knowledgeBaseId,
  };
}
