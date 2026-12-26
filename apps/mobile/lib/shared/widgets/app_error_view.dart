import 'dart:async';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:gunther_mobile/core/theme/app_theme.dart';
import 'package:gunther_mobile/data/services/knowledge_api_service.dart';

bool isTransientTransportError(Object error) {
  if (error is TlsException || error is ApiException) return false;
  return error is TimeoutException ||
      error is HttpException ||
      error is SocketException;
}

/// Maps transport and API exceptions to concise, user-readable guidance without
/// leaking raw Dart exception types or internal endpoint URLs.
String friendlyErrorMessage(Object error) {
  if (error is ApiException) {
    if (error.errorCode == 'workspace_identity_mismatch') {
      return 'The connected workspace has changed. Check Connection settings.';
    }
    return switch (error.statusCode) {
      401 => 'Reconnect to the workspace in Connection settings.',
      403 => 'This device does not have permission for that action.',
      409 => 'The workspace has changed. Refresh and try again.',
      413 => 'This upload is too large.',
      426 => 'Update the app to connect to this workspace.',
      _ => 'The workspace could not complete the request. Please try again.',
    };
  }
  if (error is TlsException) {
    return 'Could not verify the workspace certificate. Check Connection settings.';
  }
  if (error is TimeoutException) {
    return 'The request timed out. Check your connection and try again.';
  }
  if (isTransientTransportError(error)) {
    return 'Connection interrupted. Tap Retry or pull down to refresh.';
  }
  if (error is FormatException) return 'The workspace returned invalid data.';
  return 'Could not load updates right now. Please try again.';
}

class AppErrorBanner extends StatelessWidget {
  const AppErrorBanner({
    required this.message,
    required this.onRetry,
    this.onDismiss,
    this.calm = false,
    super.key,
  });

  final String message;
  final VoidCallback onRetry;
  final VoidCallback? onDismiss;
  final bool calm;

  @override
  Widget build(BuildContext context) {
    final scheme = Theme.of(context).colorScheme;
    final foreground = calm ? AppTheme.ink : scheme.onErrorContainer;
    final iconColor = calm ? AppTheme.muted : scheme.onErrorContainer;
    return Padding(
      padding: const EdgeInsets.fromLTRB(16, 4, 16, 8),
      child: DecoratedBox(
        decoration: BoxDecoration(
          color: calm ? AppTheme.hover : scheme.errorContainer,
          border: calm ? Border.all(color: AppTheme.lineStrong) : null,
          borderRadius: BorderRadius.circular(12),
        ),
        child: Padding(
          padding: const EdgeInsets.fromLTRB(12, 8, 6, 8),
          child: Row(
            children: [
              Icon(Icons.cloud_off_outlined, size: 18, color: iconColor),
              const SizedBox(width: 10),
              Expanded(
                child: Text(
                  message,
                  style: Theme.of(
                    context,
                  ).textTheme.bodyMedium?.copyWith(color: foreground),
                ),
              ),
              TextButton(
                onPressed: onRetry,
                style: TextButton.styleFrom(
                  foregroundColor: foreground,
                  visualDensity: VisualDensity.compact,
                ),
                child: const Text('Retry'),
              ),
              if (onDismiss != null)
                IconButton(
                  tooltip: 'Dismiss',
                  onPressed: onDismiss,
                  icon: Icon(Icons.close, size: 18, color: iconColor),
                  visualDensity: VisualDensity.compact,
                ),
            ],
          ),
        ),
      ),
    );
  }
}

class AppErrorView extends StatelessWidget {
  const AppErrorView({required this.message, required this.onRetry, super.key});

  final String message;
  final VoidCallback onRetry;

  @override
  Widget build(BuildContext context) {
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(28),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            const Icon(Icons.cloud_off_outlined, size: 36),
            const SizedBox(height: 12),
            Text(message, textAlign: TextAlign.center),
            const SizedBox(height: 16),
            FilledButton.icon(
              onPressed: onRetry,
              icon: const Icon(Icons.refresh),
              label: const Text('Try again'),
            ),
          ],
        ),
      ),
    );
  }
}
