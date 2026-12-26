import 'dart:convert';

import 'package:crypto/crypto.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:gunther_mobile/data/models/connection_profile.dart';
import 'package:gunther_mobile/data/services/connection_http_client.dart';

const _testCaPem = '''-----BEGIN CERTIFICATE-----
MIICsDCCAZgCCQDtnQ5zO1s4QjANBgkqhkiG9w0BAQsFADAaMRgwFgYDVQQDDA9H
dW50aGVyLVRlc3QtQ0EwHhcNMjYwODI5MjEyNzE4WhcNMzYwODI2MjEyNzE4WjAa
MRgwFgYDVQQDDA9HdW50aGVyLVRlc3QtQ0EwggEiMA0GCSqGSIb3DQEBAQUAA4IB
DwAwggEKAoIBAQDJwPM0GCeBycxlBeHsjiuj2xn1TqtgOWTeo78J8MWjdPqaksz3
x/Ck0G9ZYH3T1W8MTko7StTRJ31irttqhy43bObHytCQY3HmQ0z9iLwvlyxqtxg5
f2gnC3Sn0kkLF/k9pIcS0Mp1tZC0q/m7QGPxd82EGNPF2sHY196gkJLFKz7msdG7
vhI8zvEz4n75ALmUmxRSpxtYyRn6RpIuAOzTASP6zo8g0+lcfBkgAnq+Rz2Dpc1v
CphoNHecl6/fB5ra6sgu2znl3Bix6uGQqgj/pWcMOEvjfSVK6tafnttRc9AleRSs
7+Fk32WZyfpNb+Y0KhhJBS0yYCP6bx2SrZhZAgMBAAEwDQYJKoZIhvcNAQELBQAD
ggEBAKwopQQoIyTM40rdYLzXh9STcknP8F4wXjWzY+TQA277ZOSpCwDNnD16CPI3
K1yf0e5aN6ny7J4HphDn0R4vmu8RLZDk+DW0upnjfRsiWGw6f+Vr8Wo/pshFviVd
y4+EDjqF8Kuk04F+0PhW2IOJymOuRTwROhI032UADdaFHJDMOASPY/plqv4OhJGL
9x7KXRK4/xdCbFqOlxVfBkHdNUk8L4auMFFDq9ZCqVC/w2ZdcTb7VgRIBjVzKaXb
j4wkkcpapblwNlAEKhhKVc3YdKFsU6gvwhu2EnI3kjpQSzgF7yWliE/o+3xSP1LS
1m8ngQlYjsQb/kJWck+kTZJVxDw=
-----END CERTIFICATE-----''';
const _testCaSha256 =
    'e19ef71aa2305ccf5e6c41494bcceaaaad1d57cc07706025f2bd15f1a2196e27';

void main() {
  test('all HTTP clients use the same mobile pool limits', () {
    for (final client in [
      createDefaultHttpClient(),
      createTrustedHttpClient(trustMode: ConnectionTrustMode.system),
      createTrustedHttpClient(
        trustMode: ConnectionTrustMode.pinnedCertificate,
        caCertificatePem: _testCaPem,
        expectedSha256: _testCaSha256,
      ),
    ]) {
      addTearDown(() => client.close(force: true));
      expect(client.connectionTimeout, const Duration(seconds: 10));
      expect(client.idleTimeout, const Duration(seconds: 4));
      expect(client.maxConnectionsPerHost, 4);
    }
  });

  test('accepts exactly one certificate with the expected DER fingerprint', () {
    final der = List<int>.generate(64, (index) => index);
    final pem = _pem(der);

    expect(
      () => verifyPinnedCaFingerprint(
        certificatePem: pem,
        expectedSha256: sha256.convert(der).toString().toUpperCase(),
      ),
      returnsNormally,
    );
  });

  test('rejects a changed, malformed, or multi-certificate CA bundle', () {
    final der = List<int>.generate(32, (index) => index + 1);
    final pem = _pem(der);
    expect(
      () => verifyPinnedCaFingerprint(
        certificatePem: pem,
        expectedSha256: List<String>.filled(32, '00').join(),
      ),
      throwsFormatException,
    );
    expect(
      () => verifyPinnedCaFingerprint(
        certificatePem: '-----BEGIN CERTIFICATE-----\nnot-base64!\n',
        expectedSha256: sha256.convert(der).toString(),
      ),
      throwsFormatException,
    );
    expect(
      () => verifyPinnedCaFingerprint(
        certificatePem: '$pem\n$pem',
        expectedSha256: sha256.convert(der).toString(),
      ),
      throwsFormatException,
    );
    expect(
      () => verifyPinnedCaFingerprint(
        certificatePem: '$pem\nnot-a-certificate',
        expectedSha256: sha256.convert(der).toString(),
      ),
      throwsFormatException,
    );
  });

  test('normalizes whitespace-altered PEM before configuring TLS trust', () {
    final flattened = _testCaPem.replaceAll('\n', ' ');
    expect(
      () => createTrustedHttpClient(
        trustMode: ConnectionTrustMode.pinnedCertificate,
        caCertificatePem: flattened,
        expectedSha256: '00' * 32,
      ),
      throwsFormatException,
    );
    final client = createTrustedHttpClient(
      trustMode: ConnectionTrustMode.pinnedCertificate,
      caCertificatePem: flattened,
      expectedSha256: _testCaSha256,
    );
    client.close(force: true);
  });
}

String _pem(List<int> der) {
  return '-----BEGIN CERTIFICATE-----\n${base64Encode(der)}\n'
      '-----END CERTIFICATE-----';
}
