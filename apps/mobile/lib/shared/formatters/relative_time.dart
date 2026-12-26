const _months = [
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
];

String formatRelativeTime(DateTime timestamp, {DateTime? now}) {
  final current = now ?? DateTime.now();
  final age = current.difference(timestamp);
  if (age.inMinutes < 1) return 'Just now';
  if (age.inHours < 1) return '${age.inMinutes}m ago';
  if (age.inHours < 24) return '${age.inHours}h ago';

  // Compare civil dates in the clock's zone, even across a daylight saving change.
  final date = current.isUtc ? timestamp.toUtc() : timestamp.toLocal();
  final yesterday = DateTime.utc(current.year, current.month, current.day - 1);
  if (age.inHours < 48 ||
      DateTime.utc(date.year, date.month, date.day) == yesterday) {
    return 'Yesterday';
  }
  final label = '${_months[date.month - 1]} ${date.day}';
  return date.year == current.year ? label : '$label, ${date.year}';
}
