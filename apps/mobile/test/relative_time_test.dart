import 'package:flutter_test/flutter_test.dart';
import 'package:gunther_mobile/shared/formatters/relative_time.dart';

void main() {
  final now = DateTime.utc(2026, 12, 25, 12);
  for (final entry in {
    const Duration(seconds: -1): 'Just now',
    Duration.zero: 'Just now',
    const Duration(seconds: 59, milliseconds: 999): 'Just now',
    const Duration(minutes: 1): '1m ago',
    const Duration(minutes: 59, seconds: 59): '59m ago',
    const Duration(hours: 1): '1h ago',
    const Duration(hours: 23, minutes: 59): '23h ago',
    const Duration(hours: 24): 'Yesterday',
    const Duration(hours: 47, minutes: 59): 'Yesterday',
    const Duration(hours: 48): 'Dec 23',
  }.entries) {
    test('age ${entry.key} displays ${entry.value}', () {
      expect(
        formatRelativeTime(now.subtract(entry.key), now: now),
        entry.value,
      );
    });
  }

  test('calendar labels use the clock zone and omit the current year', () {
    expect(
      formatRelativeTime(DateTime.utc(2026, 1, 2).toLocal(), now: now),
      'Jan 2',
    );
    expect(
      formatRelativeTime(DateTime.utc(2025, 12, 31), now: now),
      'Dec 31, 2025',
    );
    expect(
      formatRelativeTime(DateTime(2026, 2, 3).toUtc(), now: now.toLocal()),
      'Feb 3',
    );
    expect(
      formatRelativeTime(DateTime.utc(2025, 12, 31), now: DateTime.utc(2026)),
      'Yesterday',
    );
  });
}
