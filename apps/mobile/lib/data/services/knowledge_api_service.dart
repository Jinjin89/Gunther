import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:gunther_mobile/data/services/connection_http_client.dart';

class ApiException implements Exception {
  const ApiException(this.message, this.statusCode, {this.errorCode});

  final String message;
  final int statusCode;
  final String? errorCode;

  @override
  String toString() => message;
}

enum ApiRequestOutcome {
  success,
  unauthorized,
  forbidden,
  workspaceMismatch,
  certificateError,
  incompatible,
  transportFailure,
  serverError,
}

typedef ApiOutcomeCallback = void Function(ApiRequestOutcome outcome);

class _ClientPool {
  _ClientPool(this.client);
  final HttpClient client;
  int inFlight = 0;
  bool retired = false;
}

class KnowledgeApiService {
  KnowledgeApiService({
    required String baseUrl,
    String apiToken = '',
    String bearerToken = '',
    String workspaceId = '',
    HttpClient Function()? clientFactory,
    HttpClient? client,
    ApiOutcomeCallback? onRequestOutcome,
    ApiOutcomeCallback Function()? beginRequest,
    Duration transferProgressTimeout = const Duration(seconds: 45),
    Duration requestTimeout = const Duration(seconds: 15),
    Duration transferTimeout = const Duration(minutes: 2),
  }) : _baseUrl = validateApiBaseUri(Uri.parse(baseUrl)),
       _apiToken = apiToken,
       _bearerToken = bearerToken,
       _workspaceId = workspaceId,
       _beginRequest =
           beginRequest ??
           (onRequestOutcome == null ? null : () => onRequestOutcome),
       _transferProgressTimeout = transferProgressTimeout,
       _requestTimeout = requestTimeout,
       _transferTimeout = transferTimeout,
       _clientFactory =
           clientFactory ?? (client == null ? createDefaultHttpClient : null),
       _currentPool = client == null ? null : _ClientPool(client) {
    if (apiToken.isNotEmpty && bearerToken.isNotEmpty) {
      throw ArgumentError(
        'Sidecar and device credentials cannot be used at the same time.',
      );
    }
  }

  final Uri _baseUrl;
  final String _apiToken;
  final String _bearerToken;
  final String _workspaceId;
  // Capture request-specific context exactly once, before the first attempt.
  final ApiOutcomeCallback Function()? _beginRequest;
  final Duration _transferProgressTimeout;
  final Duration _requestTimeout;
  final Duration _transferTimeout;
  final HttpClient Function()? _clientFactory;
  _ClientPool? _currentPool;
  final _retired = <_ClientPool>{};
  final Map<(int, String), Future<Object?>> _inFlightGets = {};
  int _readRevision = 0;
  bool _closed = false;

  Uri _endpoint(String path, Map<String, String> headers) {
    const reserved = {
      HttpHeaders.authorizationHeader,
      HttpHeaders.hostHeader,
      'x-gunther-token',
      'x-gunther-workspace-id',
    };
    if (headers.keys.any((key) => reserved.contains(key.toLowerCase()))) {
      throw ArgumentError('Cannot override workspace request headers.');
    }
    final relative = Uri.tryParse(path);
    if (relative == null ||
        relative.hasScheme ||
        relative.hasAuthority ||
        relative.hasAbsolutePath ||
        relative.hasFragment ||
        relative.pathSegments.any(
          (part) => part.contains('/') || part.contains('\\'),
        )) {
      throw ArgumentError('Expected a relative workspace path.');
    }
    final uri = _baseUrl.resolveUri(relative);
    if (uri.origin != _baseUrl.origin || !uri.path.startsWith(_baseUrl.path)) {
      throw ArgumentError('Path escapes the workspace API.');
    }
    return uri;
  }

  void _applyCommonHeaders(HttpClientRequest request) {
    request.headers.set(HttpHeaders.acceptHeader, 'application/json');
    if (_apiToken.isNotEmpty) {
      request.headers.set('X-Gunther-Token', _apiToken);
    }
    if (_bearerToken.isNotEmpty) {
      request.headers.set(
        HttpHeaders.authorizationHeader,
        'Bearer $_bearerToken',
      );
    }
    if (_workspaceId.isNotEmpty) {
      request.headers.set('X-Gunther-Workspace-Id', _workspaceId);
    }
  }

  Future<Object?> get(String path, {Duration? timeout}) {
    final key = (_readRevision, path);
    return _inFlightGets.putIfAbsent(
      key,
      () => _request('GET', path, timeout: timeout).whenComplete(() {
        _inFlightGets.remove(key);
      }),
    );
  }

  void invalidateReadCache() => _readRevision++;

  /// Credentials stay in the paired client's headers, even for binary files.
  Future<Uint8List> downloadToolDeliverable(String runId, String fileName) async {
    for (final part in [runId, fileName]) {
      if (part.isEmpty || part == '.' || part == '..') {
        throw ArgumentError('Expected a run ID and a file name.');
      }
    }
    return _sendBytes(
      'tools/runs/${Uri.encodeComponent(runId)}/files/'
      '${Uri.encodeComponent(fileName)}',
    );
  }

  Future<Uint8List> _sendBytes(String path) async {
    final bytes = await _request(
      'GET',
      path,
      headers: const {HttpHeaders.acceptHeader: '*/*'},
      download: true,
    );
    return bytes! as Uint8List;
  }

  Future<Object?> post(
    String path,
    Map<String, Object?> body, {
    Duration? timeout,
  }) => _request('POST', path, body: body, timeout: timeout);

  Future<Object?> patch(String path, Map<String, Object?> body) =>
      _request('PATCH', path, body: body);

  Future<Object?> postEmpty(
    String path, {
    Map<String, String> headers = const {},
  }) => _request('POST', path, headers: headers);

  Future<Object?> putBytes(
    String path,
    Uint8List bytes, {
    Map<String, String> headers = const {},
  }) => _request('PUT', path, bytes: bytes, headers: headers);

  Future<Object?> uploadFile(
    String path,
    File file, {
    required String contentType,
  }) => _request(
    'POST',
    path,
    file: file,
    headers: {HttpHeaders.contentTypeHeader: contentType},
  );

  Future<Object?> _request(
    String method,
    String path, {
    Map<String, Object?>? body,
    Duration? timeout,
    Map<String, String> headers = const {},
    Uint8List? bytes,
    File? file,
    bool download = false,
  }) async {
    if (_closed) throw StateError('Workspace client is closed.');
    final upload = file != null || bytes != null;
    final transfer = upload || download;
    final deadline = HttpDeadline(
      transfer ? _transferTimeout : timeout ?? _requestTimeout,
      progressTimeout: transfer ? _transferProgressTimeout : null,
    );
    final safeHeaders = Map<String, String>.of(headers);
    final uri = _endpoint(path, safeHeaders);
    final observer = _beginRequest?.call();
    final size = file == null
        ? bytes?.length
        : await file.length().timeout(
            deadline.stepTimeout,
            onTimeout: _localReadTimeout,
          );
    if (size != null) deadline.allowTransfer(size);
    try {
      for (var attempt = 0; ; attempt++) {
        if (_closed) throw StateError('Workspace client is closed.');
        final pool = _currentPool ??= _ClientPool(_clientFactory!());
        pool.inFlight++;
        HttpClientRequest? request;
        HttpClientResponse? response;
        try {
          request = await deadline.open(pool.client, method, uri);
          if (_closed) throw StateError('Workspace client is closed.');
          _applyCommonHeaders(request);
          safeHeaders.forEach(request.headers.set);
          if (size != null) request.contentLength = size;
          if (upload) {
            await _sendTransfer(
              request,
              file == null ? _byteChunks(bytes!) : _fileChunks(file),
              deadline,
            );
          } else if (body != null) {
            request.headers.contentType = ContentType.json;
            request.write(jsonEncode(body));
          }
          response = await request.close().timeout(deadline.stepTimeout);
          final result = await _readResponse(
            response,
            deadline,
            pool,
            download: download,
          );
          if (_closed) throw StateError('Workspace client is closed.');
          if (method != 'GET') invalidateReadCache();
          _report(observer, ApiRequestOutcome.success);
          return result;
        } on Object catch (error) {
          if (request != null && response == null) abortHttpRequest(request);
          final interrupted = isHttpInterruption(error);
          if (!_closed &&
              identical(pool, _currentPool) &&
              (interrupted || error is TimeoutException)) {
            rotateIdleConnections();
          }
          if (_closed ||
              method != 'GET' ||
              attempt != 0 ||
              request == null ||
              !interrupted ||
              deadline.expired)
            rethrow;
        } finally {
          pool.inFlight--;
          _drain(pool);
        }
      }
    } on Object catch (error) {
      _report(observer, switch (error) {
        ApiException(statusCode: 401) => ApiRequestOutcome.unauthorized,
        ApiException(statusCode: 403) => ApiRequestOutcome.forbidden,
        ApiException(
          statusCode: 409,
          errorCode: 'workspace_identity_mismatch',
        ) =>
          ApiRequestOutcome.workspaceMismatch,
        ApiException(statusCode: 426) => ApiRequestOutcome.incompatible,
        ApiException(statusCode: >= 500 && < 600) =>
          ApiRequestOutcome.serverError,
        TlsException() => ApiRequestOutcome.certificateError,
        HttpException() ||
        SocketException() ||
        TimeoutException() => ApiRequestOutcome.transportFailure,
        _ => null,
      });
      rethrow;
    }
  }

  void _report(ApiOutcomeCallback? observer, ApiRequestOutcome? outcome) {
    if (outcome == null || _closed) return;
    try {
      observer?.call(outcome);
    } on Object {
      // Observation must not change a committed write or hide its failure.
    }
  }

  Never _localReadTimeout() =>
      throw const FileSystemException('Reading the local upload timed out.');

  Stream<List<int>> _fileChunks(File file) async* {
    try {
      yield* file.openRead();
    } on TimeoutException {
      _localReadTimeout();
    }
  }

  // Match File.openRead's chunk size so a PUT can also show progress
  // without copying or waiting for the entire recording chunk to flush.
  Stream<List<int>> _byteChunks(Uint8List bytes) async* {
    const block = 64 * 1024;
    for (var offset = 0; offset < bytes.length; offset += block) {
      final end = offset + block;
      yield Uint8List.sublistView(
        bytes,
        offset,
        end < bytes.length ? end : bytes.length,
      );
    }
  }

  Future<void> _sendTransfer(
    HttpClientRequest request,
    Stream<List<int>> source,
    HttpDeadline deadline,
  ) async {
    final chunks = StreamIterator(source);
    try {
      while (await chunks.moveNext().timeout(
        deadline.stepTimeout,
        onTimeout: _localReadTimeout,
      )) {
        request.add(chunks.current);
        await request.flush().timeout(deadline.stepTimeout);
      }
    } finally {
      chunks.cancel().ignore();
    }
  }

  Future<Object?> _readResponse(
    HttpClientResponse response,
    HttpDeadline deadline,
    _ClientPool pool, {
    required bool download,
  }) async {
    final status = response.statusCode;
    if (status < 200 || status >= 300) {
      final code = response.headers['X-Gunther-Error-Code']?.firstOrNull;
      if (status == HttpStatus.unauthorized ||
          status == HttpStatus.upgradeRequired ||
          (status == HttpStatus.conflict &&
              code == 'workspace_identity_mismatch')) {
        // A peer must not delay credential revocation by stalling its body.
        response.listen((_) {}).cancel().ignore();
        if (identical(pool, _currentPool)) rotateIdleConnections();
        throw ApiException('Request failed', status, errorCode: code);
      }
      var message = 'Request failed';
      try {
        final bytes = await deadline.read(
          response,
          limit: workspaceControlBodyLimit,
        );
        final decoded = jsonDecode(utf8.decode(bytes));
        if (decoded case {'detail': final String detail}) message = detail;
      } on Object {
        // Even a truncated, malformed or stalled error page has a valid status.
      }
      throw ApiException(message, status, errorCode: code);
    }
    if (download) {
      // A published file cannot exceed the backend's 64 MiB output budget.
      return deadline.read(response, limit: 64 * 1024 * 1024);
    }
    final bytes = await deadline.read(response);
    return bytes.isEmpty ? null : jsonDecode(utf8.decode(bytes));
  }

  void rotateIdleConnections() {
    final pool = _currentPool;
    if (_clientFactory == null || pool == null || _closed) return;
    _currentPool = null;
    pool.retired = true;
    _retired.add(pool);
    _drain(pool);
  }

  void _drain(_ClientPool pool) {
    // Even graceful HttpClient.close cancels pending opens.
    if (pool.retired && pool.inFlight == 0 && _retired.remove(pool)) {
      pool.client.close(force: false);
    }
  }

  void close() {
    if (_closed) return;
    _closed = true;
    _inFlightGets.clear();
    _currentPool?.client.close(force: true);
    _currentPool = null;
    for (final pool in _retired) {
      pool.client.close(force: true);
    }
    _retired.clear();
  }
}
