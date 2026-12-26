import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:gunther_mobile/data/models/connection_profile.dart';
import 'package:gunther_mobile/data/services/connection_profile_store.dart';
import 'package:gunther_mobile/data/services/knowledge_api_service.dart';

enum WorkspaceConnectionStatus {
  unconfigured,
  checking,
  online,
  offline,
  authExpired,
  certificateChanged,
  incompatible,
}

enum ConnectionProbeOutcome {
  online,
  offline,
  authExpired,
  certificateChanged,
  incompatible,
}

class ConnectionProbeResult {
  const ConnectionProbeResult({
    required this.outcome,
    this.workspaceId,
    this.protocolVersion,
    this.message,
  });

  final ConnectionProbeOutcome outcome;
  final String? workspaceId;
  final int? protocolVersion;
  final String? message;
}

abstract interface class ConnectionProbe {
  Future<ConnectionProbeResult> check(
    ConnectionProfile profile,
    ConnectionSecrets secrets,
  );
}

class WorkspaceSession {
  const WorkspaceSession({
    required this.epoch,
    required this.profile,
    required this.secrets,
    required this.verified,
  });

  final int epoch;
  final ConnectionProfile profile;
  final ConnectionSecrets secrets;
  final bool verified;
}

class ConnectionController extends ChangeNotifier {
  ConnectionController({
    required ConnectionProfileStore profileStore,
    required ConnectionSecretStore secretStore,
    required ConnectionProbe probe,
    this.onProfileRemoved,
  }) : _profileStore = profileStore,
       _secretStore = secretStore,
       _probe = probe;

  final ConnectionProfileStore _profileStore;
  final ConnectionSecretStore _secretStore;
  final ConnectionProbe _probe;
  // The shell may attach the same cache instance that owns pending saves.
  Future<void> Function(String profileId)? onProfileRemoved;

  ConnectionProfileCatalog catalog = const ConnectionProfileCatalog();
  WorkspaceConnectionStatus status = WorkspaceConnectionStatus.unconfigured;
  String? statusMessage;
  WorkspaceSession? _session;
  int _epoch = 0;
  int _requestSequence = 0;
  (int, WorkspaceConnectionStatus)? _lastReachability;
  // One grant per paired profile, shared through normal selection changes.
  // Weak keys avoid retaining old sessions or their credentials. A revoked
  // grant is never reused, even after verifying the same credentials again.
  final _grants = <String, Object>{};
  final _sessionGrants = Expando<Object>();
  Future<void>? _checking;
  Future<void> _mutationChain = Future.value();
  bool _disposed = false;

  ConnectionProfile? get activeProfile => catalog.activeProfile;
  ConnectionSecrets? get activeSecrets => _session?.secrets;
  WorkspaceSession? get currentSession => _session;
  WorkspaceSession? get verifiedSession =>
      _session?.verified == true && _isStatusUsable(status) ? _session : null;
  bool get canUseWorkspace => verifiedSession != null;
  bool get isChecking => _checking != null;

  bool isSessionAuthorized(WorkspaceSession session) {
    if (_disposed || !session.verified) return false;
    final grant = _grants[session.profile.id];
    return grant != null && identical(grant, _sessionGrants[session]);
  }

  int nextRequestSequence() => ++_requestSequence;

  bool _isStatusUsable(WorkspaceConnectionStatus status) => switch (status) {
    WorkspaceConnectionStatus.checking ||
    WorkspaceConnectionStatus.online ||
    WorkspaceConnectionStatus.offline => true,
    _ => false,
  };

  // Only local transactions run on this chain. A failed commit is visible to
  // its caller but does not poison later saves or hold up another selection.
  Future<void> _mutate(Future<void> Function() action) {
    final next = _mutationChain.then((_) async {
      if (!_disposed) await action();
    });
    _mutationChain = next.catchError((Object _) {});
    return next;
  }

  Future<void> loadSavedProfile() => _mutate(() async {
    ConnectionProfileCatalog loaded;
    try {
      loaded = await _profileStore.load();
    } on Object {
      _activate(const ConnectionProfileCatalog(), null, storageFailure: true);
      return;
    }
    await _loadCredentials(loaded, select: false);
  });

  Future<void> initialize() async {
    await loadSavedProfile();
    await ensureVerified();
  }

  Future<void> _loadCredentials(
    ConnectionProfileCatalog loaded, {
    required bool select,
  }) async {
    final profile = loaded.activeProfile;
    ConnectionSecrets? secrets;
    var storageFailure = false;
    try {
      if (profile != null) secrets = await _secretStore.read(profile.id);
    } on Object {
      storageFailure = true;
    }
    if (select) await _profileStore.save(loaded);
    _activate(loaded, secrets, storageFailure: storageFailure);
  }

  void _activate(
    ConnectionProfileCatalog updated,
    ConnectionSecrets? secrets, {
    bool storageFailure = false,
  }) {
    if (_disposed) return;
    _epoch++;
    _lastReachability = null;
    _checking = null;
    catalog = updated;
    final ids = catalog.profiles.map((p) => p.id).toSet();
    _grants.removeWhere((id, _) => !ids.contains(id));
    _session = null;
    final profile = activeProfile;
    if (storageFailure) {
      _publish(WorkspaceConnectionStatus.offline, _storageError);
    } else if (profile == null) {
      _publish(WorkspaceConnectionStatus.unconfigured);
    } else if (secrets == null) {
      _publish(WorkspaceConnectionStatus.authExpired);
    } else {
      _setSession(secrets, verified: false);
      _publish(WorkspaceConnectionStatus.checking);
    }
  }

  static const _storageError =
      'Saved connection settings could not be read. Unlock this device and try again.';

  void _setSession(ConnectionSecrets secrets, {required bool verified}) {
    _session = WorkspaceSession(
      epoch: _epoch,
      profile: activeProfile!,
      secrets: secrets,
      verified: verified,
    );
    if (verified) {
      _sessionGrants[_session!] = _grants.putIfAbsent(
        activeProfile!.id,
        Object.new,
      );
    }
  }

  Future<void> upsertAndSelect(
    ConnectionProfile profile,
    ConnectionSecrets secrets,
  ) async {
    int? selected;
    await _mutate(() async {
      final previous = await _secretStore.read(profile.id);
      final updated = ConnectionProfileCatalog(
        profiles: List.unmodifiable([
          for (final existing in catalog.profiles)
            if (existing.id != profile.id) existing,
          profile,
        ]),
        activeProfileId: profile.id,
      );
      await _secretStore.write(profile.id, secrets);
      try {
        await _profileStore.save(updated);
      } on Object {
        if (previous == null) {
          await _secretStore.delete(profile.id);
        } else {
          await _secretStore.write(profile.id, previous);
        }
        rethrow;
      }
      _activate(updated, secrets);
      selected = _epoch;
    });
    if (selected == _epoch) await ensureVerified();
  }

  Future<void> select(String profileId) async {
    int? selected;
    await _mutate(() async {
      final updated = ConnectionProfileCatalog(
        profiles: catalog.profiles,
        activeProfileId: profileId,
      );
      if (updated.activeProfile == null) {
        throw const FormatException(
          'The selected connection profile is missing.',
        );
      }
      await _loadCredentials(updated, select: true);
      selected = _epoch;
    });
    if (selected == _epoch && _session != null) await ensureVerified();
  }

  Future<void> remove(String profileId) => _mutate(() async {
    final active = catalog.activeProfileId == profileId;
    final updated = ConnectionProfileCatalog(
      profiles: List.unmodifiable(
        catalog.profiles.where((p) => p.id != profileId),
      ),
      activeProfileId: active ? null : catalog.activeProfileId,
    );
    await _profileStore.save(updated);
    _grants.remove(profileId);
    if (active) {
      _activate(updated, null);
    } else if (!_disposed) {
      catalog = updated;
      notifyListeners();
    }
    try {
      await _secretStore.delete(profileId);
    } finally {
      try {
        await onProfileRemoved?.call(profileId);
      } on Object {
        // Cache cleanup cannot roll back a committed removal.
      }
    }
  });

  Future<void> refresh({bool silent = false}) =>
      ensureVerified(force: true, silent: silent);

  Future<void> ensureVerified({bool force = false, bool silent = false}) {
    final existing = _checking;
    if (existing != null) {
      if (!silent && status != WorkspaceConnectionStatus.checking) {
        _publish(WorkspaceConnectionStatus.checking);
      }
      return existing;
    }
    final profile = activeProfile;
    if (_disposed || profile == null || (!force && canUseWorkspace)) {
      return Future.value();
    }
    final epoch = _epoch;
    final probeSeq = nextRequestSequence();
    final pending = Completer<void>();
    _checking = pending.future;
    if (silent &&
        (status == WorkspaceConnectionStatus.online ||
            status == WorkspaceConnectionStatus.offline)) {
      notifyListeners();
    } else {
      _publish(WorkspaceConnectionStatus.checking);
    }
    pending.complete(
      _verify(epoch, profile, probeSeq).whenComplete(() {
        if (_checking == pending.future) {
          _checking = null;
          notifyListeners();
        }
      }),
    );
    return pending.future;
  }

  Future<void> _verify(
    int epoch,
    ConnectionProfile profile,
    int sequence,
  ) async {
    if (_session == null) {
      await _mutate(() async {
        if (!_current(epoch)) return;
        final ConnectionSecrets? secrets;
        try {
          secrets = await _secretStore.read(profile.id);
        } on Object {
          if (_current(epoch))
            _publish(WorkspaceConnectionStatus.offline, _storageError);
          return;
        }
        if (!_current(epoch)) return;
        if (secrets == null) {
          _publish(WorkspaceConnectionStatus.authExpired);
          return;
        }
        _setSession(secrets, verified: false);
        notifyListeners();
      });
    }
    if (!_current(epoch) || _session == null) return;
    ConnectionProbeResult result;
    try {
      result = await _probe.check(profile, _session!.secrets);
    } on Object {
      result = const ConnectionProbeResult(
        outcome: ConnectionProbeOutcome.offline,
      );
    }
    if (!_current(epoch)) return;
    final next = _statusFor(result.outcome);
    if (next == WorkspaceConnectionStatus.online) {
      if (result.workspaceId != profile.workspaceId ||
          result.protocolVersion != profile.protocolVersion) {
        _block(
          WorkspaceConnectionStatus.incompatible,
          'The server identity or protocol does not match this saved workspace.',
        );
        return;
      }
      _setSession(_session!.secrets, verified: true);
    } else if (next != WorkspaceConnectionStatus.offline) {
      _block(next, result.message);
      return;
    }
    _checking = null;
    _reachability(sequence, next, message: result.message, probe: true);
    if (status == WorkspaceConnectionStatus.online) await _saveConnected(epoch);
  }

  // A single high-water mark orders both directions. Record confirmations
  // even when they leave the icon unchanged, so older failures cannot win.
  void _reachability(
    int sequence,
    WorkspaceConnectionStatus next, {
    String? message,
    bool probe = false,
  }) {
    final last = _lastReachability;
    if (last != null && sequence <= last.$1) {
      // An explicit check may have joined a silent probe after the newer
      // observation. Restore that observation when checking ends.
      if (probe) _publish(last.$2);
      return;
    }
    _lastReachability = (sequence, next);
    if (!probe &&
        status == WorkspaceConnectionStatus.checking &&
        next == WorkspaceConnectionStatus.online)
      return;
    if (probe || status != next) _publish(next, message);
  }

  void reportTransportOutcome({
    required int epoch,
    int? sequence,
    required ApiRequestOutcome outcome,
  }) {
    if (_session?.epoch != epoch) return;
    if (sequence != null && sequence > _requestSequence)
      _requestSequence = sequence;
    switch (outcome) {
      case ApiRequestOutcome.unauthorized:
        _block(WorkspaceConnectionStatus.authExpired);
      case ApiRequestOutcome.workspaceMismatch:
      case ApiRequestOutcome.incompatible:
        _block(WorkspaceConnectionStatus.incompatible);
      case ApiRequestOutcome.certificateError:
        _block(WorkspaceConnectionStatus.certificateChanged);
      case ApiRequestOutcome.forbidden:
        unawaited(ensureVerified(force: true, silent: true));
      case ApiRequestOutcome.transportFailure:
      case ApiRequestOutcome.success:
        if (!canUseWorkspace) return;
        final wasOffline = status == WorkspaceConnectionStatus.offline;
        _reachability(
          sequence ?? nextRequestSequence(),
          outcome == ApiRequestOutcome.success
              ? WorkspaceConnectionStatus.online
              : WorkspaceConnectionStatus.offline,
        );
        if (wasOffline && status == WorkspaceConnectionStatus.online) {
          unawaited(_saveConnected(epoch));
        }
      case ApiRequestOutcome.serverError:
        break;
    }
  }

  void _block(WorkspaceConnectionStatus reason, [String? message]) {
    _grants.remove(_session!.profile.id);
    // Invalidate older probes and in-flight observations, including successes.
    _epoch++;
    _lastReachability = null;
    _checking = null;
    _setSession(_session!.secrets, verified: false);
    _publish(reason, message);
  }

  Future<void> _saveConnected(int epoch) => _mutate(() async {
    if (!_current(epoch) || !canUseWorkspace) return;
    final now = DateTime.now().toUtc();
    final last = activeProfile!.lastConnectedAt;
    if (last != null && now.difference(last) < const Duration(seconds: 60))
      return;
    final connected = activeProfile!.copyWith(lastConnectedAt: now);
    final updated = ConnectionProfileCatalog(
      profiles: List.unmodifiable([
        for (final profile in catalog.profiles)
          if (profile.id == connected.id) connected else profile,
      ]),
      activeProfileId: connected.id,
    );
    try {
      await _profileStore.save(updated);
    } on Object {
      // A failed timestamp write does not revoke authenticated access.
      return;
    }
    if (!_current(epoch)) return;
    catalog = updated;
    _setSession(_session!.secrets, verified: true);
    notifyListeners();
  });

  bool _current(int epoch) => !_disposed && epoch == _epoch;

  void _publish(WorkspaceConnectionStatus next, [String? message]) {
    status = next;
    statusMessage =
        message ?? _defaultMessage(next, activeProfile?.label ?? '');
    notifyListeners();
  }

  @override
  void dispose() {
    _disposed = true;
    _grants.clear();
    _checking = null;
    _session = null;
    super.dispose();
  }
}

WorkspaceConnectionStatus _statusFor(ConnectionProbeOutcome outcome) {
  return switch (outcome) {
    ConnectionProbeOutcome.online => WorkspaceConnectionStatus.online,
    ConnectionProbeOutcome.offline => WorkspaceConnectionStatus.offline,
    ConnectionProbeOutcome.authExpired => WorkspaceConnectionStatus.authExpired,
    ConnectionProbeOutcome.certificateChanged =>
      WorkspaceConnectionStatus.certificateChanged,
    ConnectionProbeOutcome.incompatible =>
      WorkspaceConnectionStatus.incompatible,
  };
}

String _defaultMessage(WorkspaceConnectionStatus status, String label) {
  return switch (status) {
    WorkspaceConnectionStatus.unconfigured =>
      'No knowledge workspace is connected.',
    WorkspaceConnectionStatus.checking => 'Checking $label…',
    WorkspaceConnectionStatus.online => '$label is connected.',
    WorkspaceConnectionStatus.offline =>
      '$label is offline. Captures must stay on this device.',
    WorkspaceConnectionStatus.authExpired => '$label needs to be paired again.',
    WorkspaceConnectionStatus.certificateChanged =>
      'Certificate verification failed for $label. Connection was stopped.',
    WorkspaceConnectionStatus.incompatible =>
      '$label is not compatible with this version of Gunther.',
  };
}
