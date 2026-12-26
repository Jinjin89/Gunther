import 'package:flutter/material.dart';
import 'package:gunther_mobile/features/home/presentation/home_view_model.dart';
import 'package:gunther_mobile/features/inbox/presentation/inbox_view.dart';
import 'package:gunther_mobile/features/libraries/presentation/libraries_view.dart';
import 'package:gunther_mobile/shared/formatters/relative_time.dart';

class HomeView extends StatelessWidget {
  const HomeView({
    required this.viewModel,
    required this.onOpenLibraries,
    required this.onOpenInbox,
    this.onOpenInboxWithFilter,
    super.key,
  });

  final HomeViewModel viewModel;
  final VoidCallback onOpenLibraries;
  final VoidCallback onOpenInbox;
  final ValueChanged<String?>? onOpenInboxWithFilter;

  void _openInbox(String? filter) {
    final openWithFilter = onOpenInboxWithFilter;
    if (openWithFilter == null) {
      onOpenInbox();
    } else {
      openWithFilter(filter);
    }
  }

  @override
  Widget build(BuildContext context) {
    return WorkspaceTab(
      viewModel: viewModel,
      builder: (context) {
        final overview = viewModel.overview;
        final needsReview = (overview?.counts.provisional ?? 0) > 0;
        return ListView(
          key: const PageStorageKey('home-list'),
          physics: const AlwaysScrollableScrollPhysics(),
          padding: const EdgeInsets.fromLTRB(16, 8, 16, 112),
          children: [
            Text(
              'Everything you capture, ready when you are.',
              style: Theme.of(
                context,
              ).textTheme.headlineSmall?.copyWith(fontWeight: FontWeight.w700),
            ),
            const SizedBox(height: 4),
            Text(
              'Capture first. Organize when the right library is clear.',
              style: Theme.of(context).textTheme.bodyLarge?.copyWith(
                color: Theme.of(context).colorScheme.onSurfaceVariant,
              ),
            ),
            const SizedBox(height: 16),
            Row(
              children: [
                Expanded(
                  child: _SummaryCard(
                    label: 'Libraries',
                    value: viewModel.hasLibraries
                        ? viewModel.knowledgeBases.length
                        : null,
                    icon: Icons.collections_bookmark_outlined,
                    onTap: onOpenLibraries,
                  ),
                ),
                const SizedBox(width: 12),
                Expanded(
                  child: _SummaryCard(
                    label: 'Inbox',
                    value: viewModel.hasInbox
                        ? viewModel.inboxItems.length
                        : null,
                    icon: Icons.inbox_outlined,
                    onTap: onOpenInbox,
                  ),
                ),
              ],
            ),
            if (viewModel.hasLibraries) ...[
              _SectionHeader(
                title: 'Your libraries',
                onSeeAll: onOpenLibraries,
              ),
              if (viewModel.knowledgeBases.isEmpty)
                const _HomeEmptyCard(
                  icon: Icons.auto_stories_outlined,
                  title: 'No libraries yet',
                  body:
                      'Captured items can wait safely in Inbox until you create one.',
                )
              else
                for (final library in viewModel.knowledgeBases.take(3))
                  Padding(
                    padding: const EdgeInsets.only(bottom: 8),
                    child: Card(
                      child: ListTile(
                        leading: const Icon(Icons.menu_book_outlined),
                        title: Text(library.title),
                        subtitle: Text(
                          '${library.sourceCount} sources · ${library.status}',
                        ),
                        trailing: const Icon(Icons.chevron_right),
                        onTap: () => Navigator.of(context).push<void>(
                          MaterialPageRoute(
                            builder: (context) =>
                                LibraryDetailPage(library: library),
                          ),
                        ),
                      ),
                    ),
                  ),
            ],
            if (viewModel.inboxItems.isNotEmpty) ...[
              _SectionHeader(
                title: 'Recent in Inbox',
                onSeeAll: () => _openInbox(null),
              ),
              Card(
                child: Column(
                  children: [
                    for (final (index, item)
                        in viewModel.recentInbox.indexed) ...[
                      if (index > 0) const Divider(height: 1),
                      ListTile(
                        dense: true,
                        leading: InboxTypeIcon(item: item),
                        title: Text(
                          item.title,
                          maxLines: 2,
                          overflow: TextOverflow.ellipsis,
                        ),
                        subtitle: Text(formatRelativeTime(item.updatedAt)),
                        onTap: () => _openInbox(null),
                      ),
                    ],
                  ],
                ),
              ),
            ],
            if (overview != null) ...[
              const SizedBox(height: 16),
              Card(
                child: ListTile(
                  leading: const Icon(Icons.verified_outlined),
                  title: Text(
                    'Knowledge health',
                    style: Theme.of(context).textTheme.titleMedium,
                  ),
                  subtitle: Text(
                    '${overview.counts.assertions} traceable claims · ${overview.counts.provisional} still need review',
                  ),
                  trailing: needsReview
                      ? const Icon(Icons.chevron_right)
                      : null,
                  onTap: needsReview ? () => _openInbox('needs_review') : null,
                ),
              ),
            ],
          ],
        );
      },
    );
  }
}

class _SectionHeader extends StatelessWidget {
  const _SectionHeader({required this.title, required this.onSeeAll});

  final String title;
  final VoidCallback onSeeAll;

  @override
  Widget build(BuildContext context) {
    return Padding(
      padding: const EdgeInsets.only(top: 12),
      child: Row(
        children: [
          Expanded(
            child: Text(title, style: Theme.of(context).textTheme.titleLarge),
          ),
          TextButton(onPressed: onSeeAll, child: const Text('See all')),
        ],
      ),
    );
  }
}

class _SummaryCard extends StatelessWidget {
  const _SummaryCard({
    required this.label,
    required this.value,
    required this.icon,
    required this.onTap,
  });

  final String label;
  final int? value;
  final IconData icon;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    return Card(
      child: InkWell(
        onTap: onTap,
        child: Padding(
          padding: const EdgeInsets.all(12),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Icon(icon, color: Theme.of(context).colorScheme.primary),
              const SizedBox(height: 8),
              Text(
                value?.toString() ?? '—',
                style: Theme.of(context).textTheme.headlineMedium,
              ),
              Text(label, style: Theme.of(context).textTheme.labelLarge),
            ],
          ),
        ),
      ),
    );
  }
}

class _HomeEmptyCard extends StatelessWidget {
  const _HomeEmptyCard({
    required this.icon,
    required this.title,
    required this.body,
  });

  final IconData icon;
  final String title;
  final String body;

  @override
  Widget build(BuildContext context) {
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(20),
        child: Row(
          children: [
            Icon(icon, size: 30),
            const SizedBox(width: 14),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(title, style: Theme.of(context).textTheme.titleMedium),
                  const SizedBox(height: 4),
                  Text(body),
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }
}
