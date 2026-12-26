import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:gunther_mobile/data/models/connection_profile.dart';
import 'package:gunther_mobile/data/services/connection_http_client.dart';
import 'package:gunther_mobile/data/services/connection_profile_store.dart';
import 'package:gunther_mobile/features/connection/presentation/connection_controller.dart';

const int supportedWorkspaceProtocolVersion = 1;

enum PairingFailure {
  invalidDetails,
  rejected,
  expired,
  alreadyUsed,
  certificateChanged,
  incompatible,
  unavailable,
}

class PairingException implements Exception {
  const PairingException(this.failure, this.message);

  final PairingFailure failure;
  final String message;

  @override
  String toString() => message;
}

class PairedWorkspace {
  const PairedWorkspace({required this.profile, required this.secrets});

  final ConnectionProfile profile;
  final ConnectionSecrets secrets;
}

class WorkspacePairingService {
  const WorkspacePairingService({
    this.requestTimeout = const Duration(seconds: 15),
  });
  final Duration requestTimeout;

  Future<PairedWorkspace> exchange({
    required Uri baseUri,
    required String pairingId,
    required String pairingCode,
    required String deviceName,
    required String platform,
    ConnectionTrustMode trustMode = ConnectionTrustMode.system,
    String? caCertificatePem,
    String? caFingerprint,
  }) async {
    final Uri normalizedBaseUri;
    try {
      normalizedBaseUri = validateApiBaseUri(baseUri);
    } on ArgumentError {
      throw const PairingException(
        PairingFailure.invalidDetails,
        'The workspace URL is invalid or insecure.',
      );
    }
    final normalizedPairingId = pairingId.trim();
    final normalizedPairingCode = pairingCode.trim();
    final normalizedDeviceName = deviceName.trim();
    final normalizedPlatform = platform.trim();
    if (!RegExp(r'^pair_[a-f0-9]{24,35}$').hasMatch(normalizedPairingId) ||
        !RegExp(r'^[A-Za-z0-9_-]{43,128}$').hasMatch(normalizedPairingCode) ||
        normalizedDeviceName.isEmpty ||
        normalizedDeviceName.length > 120 ||
        !RegExp(r'^[A-Za-z0-9._ -]{1,40}$').hasMatch(normalizedPlatform)) {
      throw const PairingException(
        PairingFailure.invalidDetails,
        'The pairing details are incomplete or invalid.',
      );
    }

    try {
      final (status, payload) = await _exchange(
        deadline: HttpDeadline(requestTimeout),
        url: normalizedBaseUri.resolve('pairing/exchange'),
        createClient: () => createTrustedHttpClient(
          trustMode: trustMode,
          caCertificatePem: caCertificatePem,
          expectedSha256: caFingerprint,
        ),
        body: {
          'pairingId': normalizedPairingId,
          'pairingCode': normalizedPairingCode,
          'deviceName': normalizedDeviceName,
          'platform': normalizedPlatform,
        },
      );
      switch (status) {
        case HttpStatus.created:
          return _decodeCredential(
            payload,
            normalizedBaseUri,
            trustMode,
            caCertificatePem,
            caFingerprint,
          );
        case HttpStatus.unauthorized:
        case HttpStatus.forbidden:
        case HttpStatus.notFound:
          throw const PairingException(
            PairingFailure.rejected,
            'The pairing code was not accepted.',
          );
        case HttpStatus.gone:
          throw const PairingException(
            PairingFailure.expired,
            'The pairing code has expired. Create a new code on the desktop.',
          );
        case HttpStatus.conflict:
          throw const PairingException(
            PairingFailure.alreadyUsed,
            'This pairing code was already used. Create a new code.',
          );
        case HttpStatus.upgradeRequired:
          throw const PairingException(
            PairingFailure.incompatible,
            'This workspace requires a newer version of Gunther.',
          );
        default:
          throw const PairingException(
            PairingFailure.unavailable,
            'The workspace could not complete pairing right now.',
          );
      }
    } on PairingException {
      rethrow;
    } on TlsException {
      throw const PairingException(
        PairingFailure.certificateChanged,
        'The workspace certificate could not be verified.',
      );
    } on FormatException catch (error) {
      throw PairingException(PairingFailure.invalidDetails, error.message);
    } on TimeoutException {
      throw const PairingException(
        PairingFailure.unavailable,
        'The workspace did not respond in time.',
      );
    } on SocketException {
      throw const PairingException(
        PairingFailure.unavailable,
        'The workspace is not reachable from this device.',
      );
    } on ResponseSizeLimitExceeded {
      throw const PairingException(
        PairingFailure.invalidDetails,
        'The pairing response is too large.',
      );
    } on HttpException {
      throw const PairingException(
        PairingFailure.unavailable,
        'The workspace returned an invalid response.',
      );
    }
  }

  PairedWorkspace _decodeCredential(
    Map<String, Object?> payload,
    Uri baseUri,
    ConnectionTrustMode trustMode,
    String? caCertificatePem,
    String? caFingerprint,
  ) {
    final token = _requiredString(payload, 'accessToken');
    if (payload['tokenType'] != 'Bearer' ||
        !RegExp(r'^gdt_[A-Za-z0-9_-]{43}$').hasMatch(token)) {
      throw const FormatException(
        'The workspace returned an invalid credential.',
      );
    }
    final protocolVersion = _requiredInt(payload, 'protocolVersion');
    if (protocolVersion != supportedWorkspaceProtocolVersion) {
      throw const PairingException(
        PairingFailure.incompatible,
        'This workspace uses an unsupported connection protocol.',
      );
    }
    final workspaceId = _requiredString(payload, 'workspaceId');
    final workspaceName = _requiredString(payload, 'workspaceName').trim();
    final rawDevice = payload['device'];
    if (rawDevice is! Map<String, Object?>) {
      throw const FormatException('The workspace returned an invalid device.');
    }
    final deviceId = _requiredString(rawDevice, 'id');
    if (_requiredString(rawDevice, 'workspaceId') != workspaceId) {
      throw const FormatException(
        'The paired device belongs to another workspace.',
      );
    }
    final rawScopes = rawDevice['scopes'];
    if (rawScopes is! List<Object?> || !rawScopes.contains('api:access')) {
      throw const FormatException(
        'The paired device cannot access this workspace.',
      );
    }
    if (workspaceName.isEmpty || workspaceName.length > 120) {
      throw const FormatException('The workspace returned an invalid name.');
    }

    final profile = ConnectionProfile(
      // Stable per workspace so revoking/re-pairing a phone rotates the device
      // credential without orphaning captures already bound to this home.
      id: 'workspace:$workspaceId',
      workspaceId: workspaceId,
      label: workspaceName,
      baseUri: baseUri,
      trustMode: trustMode,
      caFingerprint: trustMode == ConnectionTrustMode.pinnedCertificate
          ? caFingerprint?.toLowerCase()
          : null,
      deviceId: deviceId,
      protocolVersion: protocolVersion,
    );
    return PairedWorkspace(
      profile: profile,
      secrets: ConnectionSecrets(
        accessToken: token,
        caCertificatePem: trustMode == ConnectionTrustMode.pinnedCertificate
            ? caCertificatePem
            : null,
      ),
    );
  }
}

class WorkspaceConnectionProbe implements ConnectionProbe {
  const WorkspaceConnectionProbe({
    this.requestTimeout = const Duration(seconds: 15),
  });
  final Duration requestTimeout;

  @override
  Future<ConnectionProbeResult> check(
    ConnectionProfile profile,
    ConnectionSecrets secrets,
  ) async {
    try {
      final (status, payload) = await _exchange(
        deadline: HttpDeadline(requestTimeout),
        url: validateApiBaseUri(profile.baseUri).resolve('workspace/bootstrap'),
        workspaceId: profile.workspaceId,
        createClient: () => createConnectionHttpClient(profile, secrets),
        bearer: secrets.accessToken,
      );
      if (status == HttpStatus.unauthorized || status == HttpStatus.forbidden) {
        return const ConnectionProbeResult(
          outcome: ConnectionProbeOutcome.authExpired,
        );
      }
      if (status == HttpStatus.upgradeRequired ||
          status == HttpStatus.conflict) {
        return const ConnectionProbeResult(
          outcome: ConnectionProbeOutcome.incompatible,
        );
      }
      if (status != HttpStatus.ok) {
        return const ConnectionProbeResult(
          outcome: ConnectionProbeOutcome.offline,
        );
      }

      final workspaceId = _requiredString(payload, 'workspaceId');
      final protocolVersion = _requiredInt(payload, 'protocolVersion');
      final minimumProtocolVersion = _requiredInt(
        payload,
        'minimumProtocolVersion',
      );
      final authKind = _requiredString(payload, 'authKind');
      final deviceId = payload['deviceId'];
      final scopes = payload['scopes'];
      if (authKind != 'device' ||
          deviceId != profile.deviceId ||
          scopes is! List ||
          !scopes.contains('api:access')) {
        return const ConnectionProbeResult(
          outcome: ConnectionProbeOutcome.authExpired,
        );
      }
      if (minimumProtocolVersion > supportedWorkspaceProtocolVersion ||
          protocolVersion != supportedWorkspaceProtocolVersion) {
        return ConnectionProbeResult(
          outcome: ConnectionProbeOutcome.incompatible,
          workspaceId: workspaceId,
          protocolVersion: protocolVersion,
        );
      }
      return ConnectionProbeResult(
        outcome: ConnectionProbeOutcome.online,
        workspaceId: workspaceId,
        protocolVersion: protocolVersion,
      );
    } on TlsException {
      return const ConnectionProbeResult(
        outcome: ConnectionProbeOutcome.certificateChanged,
      );
    } on ArgumentError {
      return const ConnectionProbeResult(
        outcome: ConnectionProbeOutcome.incompatible,
      );
    } on ResponseSizeLimitExceeded {
      return const ConnectionProbeResult(
        outcome: ConnectionProbeOutcome.incompatible,
      );
    } on FormatException {
      return const ConnectionProbeResult(
        outcome: ConnectionProbeOutcome.incompatible,
      );
    } on TimeoutException {
      return const ConnectionProbeResult(
        outcome: ConnectionProbeOutcome.offline,
      );
    } on SocketException {
      return const ConnectionProbeResult(
        outcome: ConnectionProbeOutcome.offline,
      );
    } on HttpException {
      return const ConnectionProbeResult(
        outcome: ConnectionProbeOutcome.offline,
      );
    }
  }
}

/// Both endpoints own short-lived clients. An error status is authoritative,
/// so close immediately without waiting for an optional error page.
Future<(int, Map<String, Object?>)> _exchange({
  required HttpDeadline deadline,
  required Uri url,
  required HttpClient Function() createClient,
  String? bearer,
  String? workspaceId,
  Map<String, String>? body,
}) async {
  final bootstrap = body == null;
  for (var attempt = 0; ; attempt++) {
    final HttpClient client;
    try {
      client = createClient();
    } on FormatException {
      throw const TlsException('Workspace certificate verification failed.');
    }
    try {
      final request = await deadline.open(
        client,
        bootstrap ? 'GET' : 'POST',
        url,
      );
      final HttpClientResponse response;
      try {
        if (bearer != null) {
          request.headers.set(
            HttpHeaders.authorizationHeader,
            'Bearer $bearer',
          );
        }
        if (workspaceId != null) {
          request.headers.set('X-Gunther-Workspace-Id', workspaceId);
        }
        if (body != null) {
          request.headers.contentType = ContentType.json;
          request.write(jsonEncode(body));
        }
        response = await request.close().timeout(deadline.remaining);
      } on Object catch (error) {
        abortHttpRequest(request);
        if (bootstrap &&
            attempt == 0 &&
            isHttpInterruption(error) &&
            !deadline.expired)
          continue;
        rethrow;
      }
      final status = response.statusCode;
      if (status != (bootstrap ? HttpStatus.ok : HttpStatus.created)) {
        return (status, const <String, Object?>{});
      }
      final bytes = await deadline.read(
        response,
        limit: workspaceControlBodyLimit,
      );
      final decoded = jsonDecode(utf8.decode(bytes));
      if (decoded is! Map<String, Object?>) {
        throw const FormatException('Workspace response must be an object.');
      }
      return (status, decoded);
    } finally {
      client.close(force: true);
    }
  }
}

String _requiredString(Map<String, Object?> payload, String key) {
  final value = payload[key];
  if (value is! String || value.isEmpty) {
    throw FormatException('Workspace field "$key" is invalid.');
  }
  return value;
}

int _requiredInt(Map<String, Object?> payload, String key) {
  final value = payload[key];
  if (value is! int || value < 1) {
    throw FormatException('Workspace field "$key" is invalid.');
  }
  return value;
}
