import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:crypto/crypto.dart';
import 'package:gunther_mobile/data/models/connection_profile.dart';
import 'package:gunther_mobile/data/services/connection_profile_store.dart';

HttpClient createConnectionHttpClient(
  ConnectionProfile profile,
  ConnectionSecrets secrets,
) {
  return createTrustedHttpClient(
    trustMode: profile.trustMode,
    caCertificatePem: secrets.caCertificatePem,
    expectedSha256: profile.caFingerprint,
  );
}

/// Creates the same bounded TLS client before a pairing exchange has returned
/// a workspace or device identity. Pairing never weakens certificate checks:
/// private workspaces must provide one CA certificate whose DER fingerprint
/// exactly matches the value the user approved out of band.
HttpClient createTrustedHttpClient({
  required ConnectionTrustMode trustMode,
  String? caCertificatePem,
  String? expectedSha256,
}) {
  final HttpClient client;
  if (trustMode == ConnectionTrustMode.pinnedCertificate) {
    final certificate = _verifiedPinnedCertificate(
      caCertificatePem: caCertificatePem,
      expectedSha256: expectedSha256,
    );
    final context = SecurityContext(withTrustedRoots: false);
    context.setTrustedCertificatesBytes(certificate);
    client = HttpClient(context: context);
  } else {
    client = HttpClient();
  }
  return _configureClient(client);
}

HttpClient createDefaultHttpClient() => _configureClient(HttpClient());

HttpClient _configureClient(HttpClient client) {
  client.connectionTimeout = const Duration(seconds: 10);
  // Keep pooled sockets strictly shorter than Uvicorn's 5-second default
  // keep-alive timeout so the phone closes idle connections first instead of
  // racing server FINs across a relay (even against older desktop builds).
  client.idleTimeout = const Duration(seconds: 4);
  client.maxConnectionsPerHost = 4;
  return client;
}

/// Verifies the one-certificate private CA bundle before it reaches the TLS
/// trust store. Exposed for deterministic policy testing without network I/O.
void verifyPinnedCaFingerprint({
  required String certificatePem,
  required String expectedSha256,
}) {
  _verifiedPinnedCaDer(
    certificatePem: certificatePem,
    expectedSha256: expectedSha256,
  );
}

Uint8List _verifiedPinnedCertificate({
  required String? caCertificatePem,
  required String? expectedSha256,
}) {
  final certificate = caCertificatePem;
  final fingerprint = expectedSha256;
  if (certificate == null || fingerprint == null) {
    throw const FormatException(
      'The pinned workspace is missing its CA certificate.',
    );
  }
  final der = _verifiedPinnedCaDer(
    certificatePem: certificate,
    expectedSha256: fingerprint,
  );
  // Fingerprint the DER, then feed the TLS loader a canonical PEM bundle.
  return utf8.encode(_encodePemCertificate(der));
}

Uint8List _verifiedPinnedCaDer({
  required String certificatePem,
  required String expectedSha256,
}) {
  final certificates = _pemCertificates(certificatePem);
  if (certificates.length != 1) {
    throw const FormatException(
      'A pinned workspace must provide exactly one CA certificate.',
    );
  }
  final der = certificates.single;
  final actual = sha256.convert(der).toString();
  if (actual != expectedSha256.replaceAll(':', '').toLowerCase()) {
    throw const FormatException(
      'The workspace CA certificate does not match its saved fingerprint.',
    );
  }
  return der;
}

String _encodePemCertificate(Uint8List der) {
  final encoded = base64Encode(der);
  final lines = <String>['-----BEGIN CERTIFICATE-----'];
  for (var offset = 0; offset < encoded.length; offset += 64) {
    final end = offset + 64 < encoded.length ? offset + 64 : encoded.length;
    lines.add(encoded.substring(offset, end));
  }
  lines.add('-----END CERTIFICATE-----');
  return '${lines.join('\n')}\n';
}

List<Uint8List> _pemCertificates(String bundle) {
  final matches = RegExp(
    r'-----BEGIN CERTIFICATE-----\s*([A-Za-z0-9+/=\s]+?)\s*-----END CERTIFICATE-----',
    multiLine: true,
  ).allMatches(bundle);
  final certificates = <Uint8List>[];
  var consumed = 0;
  for (final match in matches) {
    if (bundle.substring(consumed, match.start).trim().isNotEmpty) {
      throw const FormatException(
        'The workspace CA certificate contains unexpected data.',
      );
    }
    final encoded = match.group(1)!.replaceAll(RegExp(r'\s'), '');
    try {
      final der = base64Decode(encoded);
      if (der.isEmpty) throw const FormatException('empty certificate');
      certificates.add(der);
    } on FormatException {
      throw const FormatException('The workspace CA certificate is invalid.');
    }
    consumed = match.end;
  }
  if (bundle.substring(consumed).trim().isNotEmpty) {
    throw const FormatException(
      'The workspace CA certificate contains unexpected data.',
    );
  }
  return certificates;
}

Uri validateApiBaseUri(Uri uri) {
  const loopback = {'127.0.0.1', 'localhost', '::1'};
  if (uri.scheme == 'http' && !loopback.contains(uri.host)) {
    throw ArgumentError('Cleartext connections require a loopback host.');
  }
  try {
    return ConnectionProfile.normalizeBaseUri(uri);
  } on FormatException catch (error) {
    throw ArgumentError(error.message);
  }
}

bool isHttpInterruption(Object error) =>
    error is! TlsException &&
    (error is HttpException || error is SocketException);

const workspaceControlBodyLimit = 512 * 1024;
// Bound decompressed bytes before JSON decoding. Allow twice the 8 MiB
// workspace snapshot budget for a single foreground response.
const workspaceResponseBodyLimit = 16 * 1024 * 1024;

class ResponseSizeLimitExceeded implements Exception {}

/// One clock across queueing, connection, transfer and any eligible retry.
class HttpDeadline {
  HttpDeadline(this._budget, {this.progressTimeout});

  final Duration? progressTimeout;
  Duration get stepTimeout {
    final left = remaining;
    final stall = progressTimeout;
    return stall != null && stall < left ? stall : left;
  }

  Duration _budget;
  final _elapsed = Stopwatch()..start();
  Duration get remaining => _budget - _elapsed.elapsed;
  bool get expired => remaining <= Duration.zero;

  void allowTransfer(int bytes) {
    // Allow one extra second per 128 KiB (roughly 1 Mbit/s mobile uplink)
    // beyond the fixed budget for connection and server processing.
    _budget += Duration(seconds: bytes ~/ (128 * 1024));
  }

  Future<HttpClientRequest> open(HttpClient client, String method, Uri url) {
    if (expired) throw TimeoutException('Request deadline exceeded');
    var expiredOpen = false;
    return client
        .openUrl(method, url)
        .then((request) {
          if (expiredOpen || expired) {
            abortHttpRequest(request);
            throw TimeoutException('Request deadline exceeded');
          }
          request.followRedirects = false;
          return request;
        })
        .timeout(
          stepTimeout,
          onTimeout: () {
            expiredOpen = true;
            throw TimeoutException('Request deadline exceeded');
          },
        );
  }

  Future<Uint8List> read(
    HttpClientResponse response, {
    int limit = workspaceResponseBodyLimit,
  }) async {
    final bytes = BytesBuilder(copy: false);
    final chunks = StreamIterator(response);
    try {
      while (await chunks.moveNext().timeout(stepTimeout)) {
        final chunk = chunks.current;
        if (bytes.length + chunk.length > limit) {
          throw ResponseSizeLimitExceeded();
        }
        bytes.add(chunk);
        if (expired) throw TimeoutException('Request deadline exceeded');
      }
      return bytes.takeBytes();
    } finally {
      chunks.cancel().ignore();
    }
  }
}

void abortHttpRequest(HttpClientRequest request) {
  // An abort before close completes the response future with an error.
  request.done.ignore();
  request.abort();
}
