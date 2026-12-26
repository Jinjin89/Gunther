import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:crypto/crypto.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:gunther_mobile/data/services/connection_http_client.dart';
import 'package:gunther_mobile/data/services/knowledge_api_service.dart';

void main() {
  test('applies the configured token to every request transport', () async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    final temporary = await Directory.systemTemp.createTemp(
      'gunther-mobile-api-test-',
    );
    final upload = File('${temporary.path}/sample.bin');
    await upload.writeAsBytes([7, 8, 9], flush: true);
    final requests = <({String method, Uri uri, String? token})>[];
    final customHeaders = <String?>[];
    final bodies = <List<int>>[];
    final subscription = server.listen((request) async {
      requests.add((
        method: request.method,
        uri: request.uri,
        token: request.headers.value('X-Gunther-Token'),
      ));
      customHeaders.add(request.headers.value('X-Chunk-Sha256'));
      bodies.add(
        await request.fold<List<int>>(
          <int>[],
          (buffer, chunk) => buffer..addAll(chunk),
        ),
      );
      request.response.headers.contentType = ContentType.json;
      request.response.write('{}');
      await request.response.close();
    });
    final service = KnowledgeApiService(
      baseUrl: 'http://127.0.0.1:${server.port}/api/',
      apiToken: 'test-token-123',
    );

    try {
      await service.get('health');
      await service.post('notes', const {'title': 'Captured'});
      await service.patch('notes/note-1', const {'status': 'filed'});
      await service.postEmpty('recordings/recording-1/complete');
      final chunk = Uint8List.fromList([1, 2, 3]);
      await service.putBytes(
        'recordings/recording-1/chunks?sequence=0',
        chunk,
        headers: {'X-Chunk-Sha256': sha256.convert(chunk).toString()},
      );
      await service.uploadFile(
        'captures/assets?title=Sample',
        upload,
        contentType: 'application/octet-stream',
      );

      expect(requests, hasLength(6));
      expect(requests.map((request) => request.token).toSet(), {
        'test-token-123',
      });
      expect(requests.map((request) => request.method), [
        'GET',
        'POST',
        'PATCH',
        'POST',
        'PUT',
        'POST',
      ]);
      expect(requests.map((request) => request.uri.path), [
        '/api/health',
        '/api/notes',
        '/api/notes/note-1',
        '/api/recordings/recording-1/complete',
        '/api/recordings/recording-1/chunks',
        '/api/captures/assets',
      ]);
      expect(requests[4].uri.queryParameters, {'sequence': '0'});
      expect(customHeaders[4], sha256.convert(bodies[4]).toString());
      expect(utf8.decode(bodies[1]), jsonEncode({'title': 'Captured'}));
      expect(bodies[4], [1, 2, 3]);
      expect(bodies[5], [7, 8, 9]);
    } finally {
      service.close();
      await subscription.cancel();
      await server.close(force: true);
      await temporary.delete(recursive: true);
    }
  });

  test('sends device credentials only in the Authorization header', () async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    final requestSeen = Completer<HttpRequest>();
    final subscription = server.listen((request) async {
      if (!requestSeen.isCompleted) requestSeen.complete(request);
      request.response.headers.contentType = ContentType.json;
      request.response.write('{}');
      await request.response.close();
    });
    final service = KnowledgeApiService(
      baseUrl: 'http://127.0.0.1:${server.port}/api/',
      bearerToken: 'paired-device-token',
    );

    try {
      await service.get('health');
      final request = await requestSeen.future;
      expect(
        request.headers.value(HttpHeaders.authorizationHeader),
        'Bearer paired-device-token',
      );
      expect(request.headers.value('X-Gunther-Token'), isNull);
      expect(request.uri.queryParameters, isNot(contains('token')));
    } finally {
      service.close();
      await subscription.cancel();
      await server.close(force: true);
    }
  });

  test('rejects mixed sidecar and device credentials', () {
    expect(
      () => KnowledgeApiService(
        baseUrl: 'https://knowledge.example/api/',
        apiToken: 'sidecar',
        bearerToken: 'device',
      ),
      throwsArgumentError,
    );
  });

  test(
    'retries idempotent GET once when a stale socket closes before headers',
    () async {
      final server = await ServerSocket.bind(InternetAddress.loopbackIPv4, 0);
      var attempts = 0;
      var sequences = 0;
      var pools = 0;
      final outcomes = <ApiRequestOutcome>[];
      final subscription = server.listen((socket) async {
        attempts += 1;
        if (attempts == 1) {
          await socket.first;
          socket.destroy();
          return;
        }
        await socket.first;
        const body = '{"ok":true}';
        socket.write(
          'HTTP/1.1 200 OK\r\n'
          'Content-Type: application/json\r\n'
          'Content-Length: ${body.length}\r\n'
          'Connection: close\r\n\r\n'
          '$body',
        );
        await socket.flush();
        await socket.close();
      });
      final service = KnowledgeApiService(
        baseUrl: 'http://127.0.0.1:${server.port}/api/',
        clientFactory: () {
          pools++;
          return HttpClient();
        },
        beginRequest: () {
          sequences++;
          return outcomes.add;
        },
      );
      try {
        final decoded = await service.get('knowledge-bases');
        expect(decoded, {'ok': true});
        expect(attempts, 2);
        expect(pools, 2);
        expect(sequences, 1);
        expect(outcomes, [ApiRequestOutcome.success]);
      } finally {
        service.close();
        await subscription.cancel();
        await server.close();
      }
    },
  );

  test(
    'does not retry non-idempotent POST when the socket drops before headers',
    () async {
      final server = await ServerSocket.bind(InternetAddress.loopbackIPv4, 0);
      var attempts = 0;
      final subscription = server.listen((socket) {
        attempts += 1;
        socket.destroy();
      });
      final service = KnowledgeApiService(
        baseUrl: 'http://127.0.0.1:${server.port}/api/',
        bearerToken: 'token',
      );
      try {
        await expectLater(
          service.post('notes', const {'title': 'Drop'}),
          throwsA(anyOf(isA<HttpException>(), isA<SocketException>())),
        );
        expect(attempts, 1);
      } finally {
        service.close();
        await subscription.cancel();
        await server.close();
      }
    },
  );

  test(
    'coalesces concurrent identical GET requests into one HTTP call',
    () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      var hits = 0;
      final release = Completer<void>();
      final subscription = server.listen((request) async {
        hits += 1;
        await release.future;
        request.response.headers.contentType = ContentType.json;
        request.response.write('[{"id":"kb-1"}]');
        await request.response.close();
      });
      final service = KnowledgeApiService(
        baseUrl: 'http://127.0.0.1:${server.port}/api/',
        bearerToken: 'token',
      );
      try {
        final calls = [
          service.get('knowledge-bases'),
          service.get('knowledge-bases'),
          service.get('knowledge-bases'),
        ];
        release.complete();
        expect(calls[0], same(calls[1]));
        final results = await Future.wait(calls);
        expect(hits, 1);
        expect(results, [
          [
            {'id': 'kb-1'},
          ],
          [
            {'id': 'kb-1'},
          ],
          [
            {'id': 'kb-1'},
          ],
        ]);
      } finally {
        service.close();
        await subscription.cancel();
        await server.close(force: true);
      }
    },
  );

  test('times out stalled responses instead of hanging indefinitely', () async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    final pending = <HttpRequest>[];
    final subscription = server.listen((request) {
      pending.add(request);
    });
    final service = KnowledgeApiService(
      baseUrl: 'http://127.0.0.1:${server.port}/api/',
      bearerToken: 'token',
      requestTimeout: const Duration(milliseconds: 120),
    );
    try {
      await expectLater(
        service.get('overview'),
        throwsA(isA<TimeoutException>()),
      );
    } finally {
      service.close();
      for (final request in pending) {
        await request.response.close();
      }
      await subscription.cancel();
      await server.close(force: true);
    }
  });

  test(
    'rejects unsafe bases, paths and reserved headers before opening',
    () async {
      for (final base in [
        'http://192.168.0.1/',
        'http://127.0.0.2/',
        'https://user@host/',
        'ftp://host/',
      ]) {
        expect(() => KnowledgeApiService(baseUrl: base), throwsArgumentError);
      }
      final service = KnowledgeApiService(
        baseUrl: 'https://workspace.example/api/',
        clientFactory: () => throw StateError('Unexpected network access'),
      );
      addTearDown(service.close);
      for (final path in [
        '../outside',
        '%2e%2e/outside',
        '/api/inside',
        '//other/path',
        'https://other/',
        'x%2f..%2f..%2foutside',
      ]) {
        await expectLater(service.get(path), throwsArgumentError, reason: path);
      }
      for (final name in [
        'AUTHORIZATION',
        'hOst',
        'x-gunther-token',
        'X-Gunther-Workspace-ID',
      ]) {
        await expectLater(
          service.postEmpty('notes', headers: {name: 'other'}),
          throwsArgumentError,
        );
      }
    },
  );

  test(
    'malformed errors keep typed outcomes and redirects never forward credentials',
    () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => server.close(force: true));
      final hits = <String>[];
      server.listen((request) async {
        final path = request.uri.pathSegments.last;
        hits.add(path);
        request.response.statusCode = int.tryParse(path) ?? 200;
        if (path == '302')
          request.response.headers.set('Location', '/elsewhere');
        if (path == '409')
          request.response.headers.set(
            'X-Gunther-Error-Code',
            'workspace_identity_mismatch',
          );
        if (path == '403') {
          request.response.add(Uint8List(512 * 1024 + 1));
        } else {
          request.response.add([255]);
        }
        await request.response.close();
      });
      final outcomes = <ApiRequestOutcome>[];
      final service = KnowledgeApiService(
        baseUrl: 'http://127.0.0.1:${server.port}/api/',
        bearerToken: 'private',
        onRequestOutcome: (outcome) {
          outcomes.add(outcome);
          throw StateError('Observer error');
        },
      );
      addTearDown(service.close);
      for (final code in [401, 403, 409, 426, 503, 302]) {
        final request = service.get('$code');
        expect(service.get('$code'), same(request));
        await expectLater(
          request,
          throwsA(
            isA<ApiException>()
                .having((e) => e.statusCode, 'status', code)
                .having(
                  (e) => e.errorCode,
                  'code',
                  code == 409 ? 'workspace_identity_mismatch' : null,
                ),
          ),
        );
      }
      expect(hits, ['401', '403', '409', '426', '503', '302']);
      expect(outcomes, [
        ApiRequestOutcome.unauthorized,
        ApiRequestOutcome.forbidden,
        ApiRequestOutcome.workspaceMismatch,
        ApiRequestOutcome.incompatible,
        ApiRequestOutcome.serverError,
      ]);
    },
  );

  test(
    'rotation drains pending writes and a mutation separates overlapping GETs',
    () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => server.close(force: true));
      final read = Completer<void>();
      final write = Completer<void>();
      final releaseRead = Completer<void>();
      final releaseWrite = Completer<void>();
      server.listen((request) async {
        await request.drain<void>();
        if (request.method == 'POST') {
          write.complete();
          await releaseWrite.future;
          request.response.write('true');
        } else if (!read.isCompleted) {
          read.complete();
          await releaseRead.future;
          request.response.write('1');
        } else {
          request.response.write('2');
        }
        await request.response.close();
      });
      var pools = 0;
      final service = KnowledgeApiService(
        baseUrl: 'http://127.0.0.1:${server.port}/api/',
        clientFactory: () {
          pools++;
          return HttpClient();
        },
      );
      addTearDown(service.close);
      final old = service.get('inbox');
      await read.future;
      final pending = service.post('notes', {});
      await write.future;
      service.rotateIdleConnections();
      releaseWrite.complete();
      expect(await pending, true);
      expect(await service.get('inbox'), 2);
      expect(pools, 2);
      releaseRead.complete();
      expect(await old, 1);
      service.close();
      await expectLater(service.get('inbox'), throwsStateError);
    },
  );

  test('timeouts release slots even on a single injected client', () async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    addTearDown(() => server.close(force: true));
    var hits = 0;
    server.listen((request) async {
      hits++;
      if (request.uri.path.endsWith('ready')) {
        request.response.write('true');
        await request.response.close();
      } else if (hits.isEven) {
        request.response.write('{');
        await request.response.flush();
      }
    });
    final service = KnowledgeApiService(
      baseUrl: 'http://127.0.0.1:${server.port}/api/',
      client: HttpClient()..maxConnectionsPerHost = 1,
      requestTimeout: const Duration(milliseconds: 150),
    );
    addTearDown(service.close);
    for (var i = 0; i < 5; i++) {
      await expectLater(service.get('stall'), throwsA(isA<TimeoutException>()));
    }
    expect(await service.get('ready'), isTrue);
    expect(hits, 6);
  });

  test(
    'decisive security headers retire the pool without waiting for a body',
    () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => server.close(force: true));
      var pools = 0;
      final outcomes = <ApiRequestOutcome>[];
      final api = KnowledgeApiService(
        baseUrl: 'http://127.0.0.1:${server.port}/api/',
        clientFactory: () {
          pools++;
          return HttpClient();
        },
        onRequestOutcome: outcomes.add,
      );
      addTearDown(api.close);
      server.listen((request) async {
        final code = int.parse(request.uri.pathSegments.last);
        request.response.statusCode = code;
        if (code == 409) {
          request.response.headers.set(
            'X-Gunther-Error-Code',
            'workspace_identity_mismatch',
          );
        }
        request.response.write('{');
        await request.response.flush();
      });
      for (final code in [401, 409, 426]) {
        await expectLater(
          api.get('$code').timeout(const Duration(seconds: 2)),
          throwsA(
            isA<ApiException>().having((e) => e.statusCode, 'status', code),
          ),
        );
      }
      expect(pools, 3);
      expect(outcomes, [
        ApiRequestOutcome.unauthorized,
        ApiRequestOutcome.workspaceMismatch,
        ApiRequestOutcome.incompatible,
      ]);
    },
  );

  test('oversized decompressed success is cancelled without retry', () async {
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    addTearDown(() => server.close(force: true));
    var hits = 0;
    server.listen((request) async {
      hits++;
      request.response.headers.set(HttpHeaders.contentEncodingHeader, 'gzip');
      request.response.add(
        gzip.encode(Uint8List(workspaceResponseBodyLimit + 1)),
      );
      await request.response.close();
    });
    final api = KnowledgeApiService(
      baseUrl: 'http://127.0.0.1:${server.port}/api/',
    );
    addTearDown(api.close);
    await expectLater(
      api.get('inbox'),
      throwsA(isA<ResponseSizeLimitExceeded>()),
    );
    expect(hits, 1);
  });

  test(
    'transfer watchdog bounds header and body stalls without reporting missing files as outages',
    () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => server.close(force: true));
      final directory = await Directory.systemTemp.createTemp();
      addTearDown(() => directory.delete(recursive: true));
      final outcomes = <ApiRequestOutcome>[];
      final api = KnowledgeApiService(
        baseUrl: 'http://127.0.0.1:${server.port}/api/',
        transferProgressTimeout: const Duration(milliseconds: 200),
        onRequestOutcome: outcomes.add,
      );
      addTearDown(api.close);
      final file = File('${directory.path}/upload');
      await expectLater(
        api.uploadFile('files', file, contentType: 'application/octet-stream'),
        throwsA(isA<FileSystemException>()),
      );
      expect(outcomes, isEmpty);
      final received = <int>[];
      server.listen((request) async {
        received.add(
          await request.fold<int>(0, (n, bytes) => n + bytes.length),
        );
        if (request.method == 'POST') {
          request.response.write('{');
          await request.response.flush();
        }
      });
      final data = Uint8List(256 * 1024);
      await file.writeAsBytes(data);
      await expectLater(
        api.putBytes('chunk', data).timeout(const Duration(seconds: 2)),
        throwsA(isA<TimeoutException>()),
      );
      await expectLater(
        api
            .uploadFile('files', file, contentType: 'application/octet-stream')
            .timeout(const Duration(seconds: 2)),
        throwsA(isA<TimeoutException>()),
      );
      expect(received, [data.length, data.length]);
      expect(outcomes, [
        ApiRequestOutcome.transportFailure,
        ApiRequestOutcome.transportFailure,
      ]);
    },
  );

  test(
    'a stalled local file stream is not reported as a transport outage',
    () async {
      final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      addTearDown(() => server.close(force: true));
      final outcomes = <ApiRequestOutcome>[];
      final api = KnowledgeApiService(
        baseUrl: 'http://127.0.0.1:${server.port}/api/',
        transferProgressTimeout: const Duration(milliseconds: 200),
        onRequestOutcome: outcomes.add,
      );
      addTearDown(api.close);
      final stream = StreamController<List<int>>();
      addTearDown(stream.close);
      await expectLater(
        api.uploadFile(
          'upload',
          _PendingFile(stream.stream),
          contentType: 'application/octet-stream',
        ),
        throwsA(isA<FileSystemException>()),
      );
      expect(outcomes, isEmpty);
      expect(stream.hasListener, isFalse);
    },
  );
}

class _PendingFile extends Fake implements File {
  _PendingFile(this.bytes);
  final Stream<List<int>> bytes;

  @override
  Future<int> length() async => 1;

  @override
  Stream<List<int>> openRead([int? start, int? end]) => bytes;
}
