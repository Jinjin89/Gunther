import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:gunther_mobile/core/theme/app_theme.dart';
import 'package:gunther_mobile/data/models/inbox_item.dart';
import 'package:gunther_mobile/data/models/knowledge_base.dart';
import 'package:gunther_mobile/features/inbox/presentation/inbox_view_model.dart';
import 'package:gunther_mobile/features/libraries/presentation/libraries_view.dart';
import 'package:gunther_mobile/shared/formatters/relative_time.dart';

class InboxView extends StatelessWidget {
  const InboxView({required this.viewModel, super.key});

  final InboxViewModel viewModel;

  Future<void> _chooseLibrary(BuildContext context, InboxItem item) async {
    if (viewModel.filingId != null) return;
    final libraries = viewModel.libraries;
    if (libraries.isEmpty) {
      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(
            viewModel.hasLibraries
                ? 'Create a library before filing this item.'
                : 'Libraries haven’t loaded yet. Pull down to refresh.',
          ),
        ),
      );
      return;
    }
    final chosen = await showModalBottomSheet<KnowledgeBaseSummary>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      showDragHandle: true,
      builder: (context) => _LibraryPicker(item: item, libraries: libraries),
    );
    if (chosen == null || !context.mounted) return;
    // The snapshot can refresh while a sheet is open.
    if (!viewModel.libraries.any((library) => library.id == chosen.id) ||
        !viewModel.allItems.any(
          (current) =>
              current.id == item.id &&
              current.sourceId == item.sourceId &&
              current.noteId == item.noteId &&
              current.canBeFiled,
        )) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text('The item or library is no longer available.'),
        ),
      );
      return;
    }
    final success = await viewModel.file(item, chosen.id);
    if (success && context.mounted) {
      ScaffoldMessenger.of(
        context,
      ).showSnackBar(SnackBar(content: Text('Added to ${chosen.title}.')));
    }
  }

  Future<void> _openDetail(BuildContext context, InboxItem item) async {
    final shouldFile = await showModalBottomSheet<bool>(
      context: context,
      isScrollControlled: true,
      useSafeArea: true,
      showDragHandle: true,
      builder: (context) => _InboxItemDetailSheet(item: item),
    );
    if (shouldFile == true && context.mounted) {
      await _chooseLibrary(context, item);
    }
  }

  @override
  Widget build(BuildContext context) {
    return WorkspaceTab(
      viewModel: viewModel,
      headerBuilder: (_) => SingleChildScrollView(
        scrollDirection: Axis.horizontal,
        padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 4),
        child: Row(
          children: [
            _FilterChip(
              label: 'All',
              count: viewModel.hasLoaded ? viewModel.allCount : null,
              selected: viewModel.filter == null,
              onTap: () => viewModel.setFilter(null),
            ),
            _FilterChip(
              label: 'Unfiled',
              count: viewModel.hasLoaded ? viewModel.unfiledCount : null,
              selected: viewModel.filter == 'unfiled',
              onTap: () => viewModel.setFilter('unfiled'),
            ),
            _FilterChip(
              label: 'Review',
              count: viewModel.hasLoaded ? viewModel.reviewCount : null,
              selected: viewModel.filter == 'needs_review',
              onTap: () => viewModel.setFilter('needs_review'),
            ),
          ],
        ),
      ),
      builder: (_) {
        final items = viewModel.items;
        if (items.isEmpty) return _EmptyInbox(viewModel: viewModel);
        return ListView.builder(
          key: const PageStorageKey('inbox-list'),
          physics: const AlwaysScrollableScrollPhysics(),
          padding: const EdgeInsets.fromLTRB(16, 8, 16, 112),
          itemCount: items.length,
          itemBuilder: (_, index) {
            final item = items[index];
            return Padding(
              key: ValueKey(item.id),
              padding: const EdgeInsets.only(bottom: 10),
              child: _InboxCard(
                item: item,
                filing: viewModel.filingId == item.id,
                onTap: () => _openDetail(context, item),
                onFile: viewModel.filingId == null
                    ? () => _chooseLibrary(context, item)
                    : null,
              ),
            );
          },
        );
      },
    );
  }
}

class _FilterChip extends StatelessWidget {
  const _FilterChip({
    required this.label,
    required this.count,
    required this.selected,
    required this.onTap,
  });

  final String label;
  final int? count;
  final bool selected;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.only(right: 8),
      child: ChoiceChip(
        label: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(label),
            if (count != null) ...[
              const SizedBox(width: 6),
              Text(
                '$count',
                style: Theme.of(
                  context,
                ).textTheme.labelSmall?.copyWith(color: AppTheme.muted),
              ),
            ],
          ],
        ),
        selected: selected,
        onSelected: (_) => onTap(),
      ),
    );
  }
}

class _InboxCard extends StatelessWidget {
  const _InboxCard({
    required this.item,
    required this.filing,
    required this.onTap,
    required this.onFile,
  });

  final InboxItem item;
  final bool filing;
  final VoidCallback onTap;
  final VoidCallback? onFile;

  @override
  Widget build(BuildContext context) {
    return Card(
      child: InkWell(
        onTap: onTap,
        child: Padding(
          padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              _ItemHeader(item: item),
              if (item.preview.isNotEmpty) ...[
                const SizedBox(height: 8),
                Text(
                  item.preview,
                  maxLines: 3,
                  overflow: TextOverflow.ellipsis,
                  style: Theme.of(
                    context,
                  ).textTheme.bodyMedium?.copyWith(color: AppTheme.muted),
                ),
              ],
              if (item.canBeFiled ||
                  item.knowledgeBases.isNotEmpty ||
                  item.assertionCount > 0) ...[
                const SizedBox(height: 8),
                Align(
                  alignment: Alignment.centerLeft,
                  child: Wrap(
                    spacing: 10,
                    runSpacing: 4,
                    crossAxisAlignment: WrapCrossAlignment.center,
                    children: [
                      if (item.canBeFiled)
                        FilledButton.tonalIcon(
                          style: FilledButton.styleFrom(
                            visualDensity: VisualDensity.compact,
                          ),
                          onPressed: onFile,
                          icon: const Icon(Icons.drive_file_move_outline),
                          label: Text(filing ? 'Filing…' : 'Add to library'),
                        ),
                      ..._itemDetails(context, item),
                    ],
                  ),
                ),
              ],
            ],
          ),
        ),
      ),
    );
  }
}

class _ItemHeader extends StatelessWidget {
  const _ItemHeader({required this.item, this.expanded = false});

  final InboxItem item;
  final bool expanded;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context).textTheme;
    return Row(
      children: [
        InboxTypeIcon(item: item),
        const SizedBox(width: 12),
        Expanded(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                item.title,
                style: expanded ? theme.titleLarge : theme.titleMedium,
                maxLines: expanded ? null : 2,
                overflow: expanded
                    ? TextOverflow.visible
                    : TextOverflow.ellipsis,
              ),
              const SizedBox(height: 2),
              Text(
                '${_stateLabel(item.state)} · ${formatRelativeTime(item.updatedAt)}',
                style: theme.labelMedium?.copyWith(color: AppTheme.muted),
              ),
            ],
          ),
        ),
      ],
    );
  }
}

List<Widget> _itemDetails(BuildContext context, InboxItem item) {
  final style = Theme.of(context).textTheme.labelMedium;
  return [
    if (item.knowledgeBases.isNotEmpty)
      Text(
        item.knowledgeBases.map((library) => library.title).join(' · '),
        style: style,
      ),
    if (item.assertionCount > 0)
      Text('${item.assertionCount} claims need review', style: style),
  ];
}

class _InboxItemDetailSheet extends StatelessWidget {
  const _InboxItemDetailSheet({required this.item});

  final InboxItem item;

  @override
  Widget build(BuildContext context) {
    final text = item.preview.isNotEmpty ? item.preview : item.title;
    final details = _itemDetails(context, item);
    return DraggableScrollableSheet(
      expand: false,
      initialChildSize: 0.55,
      minChildSize: 0.35,
      maxChildSize: 0.9,
      builder: (context, scrollController) => Padding(
        padding: const EdgeInsets.fromLTRB(20, 4, 20, 20),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Expanded(
              child: ListView(
                controller: scrollController,
                children: [
                  _ItemHeader(item: item, expanded: true),
                  if (details.isNotEmpty) ...[
                    const SizedBox(height: 10),
                    Wrap(spacing: 10, runSpacing: 4, children: details),
                  ],
                  const SizedBox(height: 14),
                  SelectableText(
                    item.preview.isNotEmpty ? item.preview : 'No preview text.',
                    style: Theme.of(context).textTheme.bodyLarge,
                  ),
                ],
              ),
            ),
            const SizedBox(height: 14),
            Wrap(
              spacing: 10,
              children: [
                OutlinedButton.icon(
                  onPressed: () async {
                    await Clipboard.setData(ClipboardData(text: text));
                    if (!context.mounted) return;
                    ScaffoldMessenger.of(context).showSnackBar(
                      const SnackBar(content: Text('Copied to clipboard.')),
                    );
                  },
                  icon: const Icon(Icons.content_copy, size: 18),
                  label: const Text('Copy'),
                ),
                if (item.canBeFiled)
                  FilledButton.icon(
                    onPressed: () => Navigator.of(context).pop(true),
                    icon: const Icon(Icons.drive_file_move_outline),
                    label: const Text('Add to library'),
                  ),
              ],
            ),
          ],
        ),
      ),
    );
  }
}

class InboxTypeIcon extends StatelessWidget {
  const InboxTypeIcon({required this.item, super.key});

  final InboxItem item;

  @override
  Widget build(BuildContext context) {
    final icon = switch (item.sourceKind) {
      'recording' => Icons.graphic_eq,
      'link' => Icons.link,
      'paper' || 'file' => Icons.description_outlined,
      'image' => Icons.image_outlined,
      _ =>
        item.itemType == 'knowledge_suggestion'
            ? Icons.auto_awesome_outlined
            : Icons.notes_outlined,
    };
    return CircleAvatar(
      radius: 18,
      backgroundColor: Theme.of(context).colorScheme.primaryContainer,
      child: Icon(icon, size: 20),
    );
  }
}

class _LibraryPicker extends StatefulWidget {
  const _LibraryPicker({required this.item, required this.libraries});

  final InboxItem item;
  final List<KnowledgeBaseSummary> libraries;

  @override
  State<_LibraryPicker> createState() => _LibraryPickerState();
}

class _LibraryPickerState extends State<_LibraryPicker> {
  late final _libraries = [...widget.libraries]
    ..sort((a, b) => b.updatedAt.compareTo(a.updatedAt));
  String _query = '';

  @override
  Widget build(BuildContext context) {
    final matches = _query.isEmpty
        ? _libraries
        : _libraries
              .where(
                (library) =>
                    library.title.toLowerCase().contains(_query) ||
                    library.subtitle.toLowerCase().contains(_query),
              )
              .toList(growable: false);
    final keyboard = MediaQuery.viewInsetsOf(context).bottom;
    return Padding(
      padding: EdgeInsets.only(bottom: keyboard),
      child: DraggableScrollableSheet(
        expand: false,
        initialChildSize: keyboard > 0 ? 0.9 : 0.55,
        minChildSize: 0.35,
        maxChildSize: 0.9,
        builder: (context, scrollController) => CustomScrollView(
          controller: scrollController,
          keyboardDismissBehavior: ScrollViewKeyboardDismissBehavior.onDrag,
          slivers: [
            SliverToBoxAdapter(
              child: Padding(
                padding: const EdgeInsets.fromLTRB(16, 4, 16, 8),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      'Add to library',
                      style: Theme.of(context).textTheme.titleLarge,
                    ),
                    const SizedBox(height: 4),
                    Text(
                      widget.item.title,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                    ),
                    // Longer lists extend past the first few visible picker rows.
                    if (_libraries.length >= 6) ...[
                      const SizedBox(height: 12),
                      TextField(
                        decoration: const InputDecoration(
                          isDense: true,
                          hintText: 'Search libraries',
                          prefixIcon: Icon(Icons.search),
                        ),
                        textInputAction: TextInputAction.search,
                        onChanged: (value) =>
                            setState(() => _query = value.trim().toLowerCase()),
                      ),
                    ],
                    if (matches.isEmpty)
                      const Padding(
                        padding: EdgeInsets.only(top: 16),
                        child: Text('No matching libraries'),
                      ),
                  ],
                ),
              ),
            ),
            SliverSafeArea(
              top: false,
              sliver: SliverList.builder(
                itemCount: matches.length,
                itemBuilder: (context, index) {
                  final library = matches[index];
                  return ListTile(
                    key: Key('file-to-${library.id}'),
                    leading: const Icon(Icons.menu_book_outlined),
                    title: Text(library.title),
                    subtitle: Text('${library.sourceCount} sources'),
                    onTap: () => Navigator.of(context).pop(library),
                  );
                },
              ),
            ),
          ],
        ),
      ),
    );
  }
}

class _EmptyInbox extends StatelessWidget {
  const _EmptyInbox({required this.viewModel});

  final InboxViewModel viewModel;

  @override
  Widget build(BuildContext context) {
    final (title, body) = switch (viewModel.filter) {
      'needs_review' => (
        'Nothing needs review',
        'Provisional claims from your sources will appear here when they need a check.',
      ),
      'unfiled' when viewModel.allItems.isNotEmpty => (
        'No unfiled captures',
        null,
      ),
      _ => (
        'Nothing waiting here',
        'New captures appear here when you choose Organize later.',
      ),
    };
    return ListView(
      key: const PageStorageKey('inbox-list'),
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(24, 60, 24, 112),
      children: [
        const Icon(Icons.inbox_outlined, size: 44),
        const SizedBox(height: 12),
        Text(title, textAlign: TextAlign.center),
        const SizedBox(height: 4),
        if (body != null)
          Text(body, textAlign: TextAlign.center)
        else
          Center(
            child: TextButton(
              style: TextButton.styleFrom(visualDensity: VisualDensity.compact),
              onPressed: () => viewModel.setFilter(null),
              child: const Text('Show all items'),
            ),
          ),
      ],
    );
  }
}

String _stateLabel(String state) => switch (state) {
  'unfiled' => 'Ready to organize',
  'needs_review' => 'Needs review',
  'held' => 'Held for later',
  _ => state,
};
