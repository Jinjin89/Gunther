import 'dart:async';
import 'dart:collection';
import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;
import 'dart:typed_data';

import 'package:flutter/foundation.dart' show Listenable;
import 'package:gunther_mobile/data/services/connection_http_client.dart';

const int liveTranscriptionSampleRate = 24000;
const int liveTranscriptionBytesPerSample = 2;
const int _bytesPerMs =
    liveTranscriptionSampleRate * liveTranscriptionBytesPerSample ~/ 1000;
const int liveTranscriptionBufferSeconds = 30;
const int defaultLiveTranscriptionBufferBytes =
    liveTranscriptionSampleRate *
    liveTranscriptionBytesPerSample *
    liveTranscriptionBufferSeconds;

enum LiveTranscriptionConnectionState {
  idle,
  connecting,
  connected,
  ready,
  reconnecting,
  offline,
  stopped,
}

sealed class LiveTranscriptionEvent {
  const LiveTranscriptionEvent();
}

class LiveTranscriptionStatusEvent extends LiveTranscriptionEvent {
  const LiveTranscriptionStatusEvent({
    required this.state,
    required this.bufferedBytes,
    this.reconnectAttempt = 0,
    this.retryAfter,
  });

  final LiveTranscriptionConnectionState state;
  final int bufferedBytes;
  final int reconnectAttempt;
  final Duration? retryAfter;
}

class LiveTranscriptionReadyEvent extends LiveTranscriptionEvent {
  const LiveTranscriptionReadyEvent({
    required this.provider,
    required this.model,
    required this.local,
    required this.diarize,
  });

  final String provider;
  final String model;
  final bool local;
  final bool diarize;
}

class LiveTranscriptionPieceEvent extends LiveTranscriptionEvent {
  const LiveTranscriptionPieceEvent({
    required this.id,
    required this.text,
    required this.startMs,
    required this.endMs,
    required this.isFinal,
  });

  final String id;
  final String text;
  final int startMs;
  final int? endMs;
  final bool isFinal;
}

class LiveTranscriptionGapEvent extends LiveTranscriptionEvent {
  const LiveTranscriptionGapEvent(this.startMs, this.endMs);

  final int startMs;
  final int endMs;
}

class LiveTranscriptionFlushedEvent extends LiveTranscriptionEvent {
  const LiveTranscriptionFlushedEvent(this.untilMs);

  final int untilMs;
}

class LiveTranscriptionErrorEvent extends LiveTranscriptionEvent {
  const LiveTranscriptionErrorEvent({
    required this.code,
    required this.message,
    required this.recoverable,
  });

  final String code;
  final String message;
  final bool recoverable;
}

abstract interface class LiveTranscriptionSocket {
  Stream<Object?> get messages;
  int? get closeCode;

  void send(String message);

  Future<void> close([int? code, String? reason]);
}

typedef LiveTranscriptionSocketConnector =
    Future<LiveTranscriptionSocket> Function(
      Uri uri,
      Map<String, Object> headers,
    );
typedef LiveTranscriptionReconnectDelay = Duration Function(int attempt);

abstract interface class LiveTranscriptionSession {
  Stream<LiveTranscriptionEvent> get events;
  LiveTranscriptionConnectionState get state;
  int get bufferedBytes;
  int get droppedBytes;
  Future<void> connect();
  void appendPcm(Uint8List pcm);
  Future<bool> commit();
  Future<void> stop();
  Future<void> dispose();
}

typedef LiveTranscriptionSessionFactory =
    LiveTranscriptionSession? Function(String context);

/// A best-effort live transcription companion for an independently durable
/// recording path.
///
/// PCM bytes are never the recording source of truth here. Any network,
/// protocol, or transcription failure is converted into an event and absorbed,
/// so callers can continue writing their original audio without catching this
/// service's transport errors.
class LiveTranscriptionService implements LiveTranscriptionSession {
  LiveTranscriptionService({
    required Uri baseUri,
    String apiToken = '',
    String bearerToken = '',
    String context = '',
    this.workspaceId = '',
    this.authorizationListenable,
    this.isAuthorized,
    this.connectTimeout = const Duration(seconds: 15),
    this.readyTimeout = const Duration(seconds: 15),
    LiveTranscriptionSocketConnector? connector,
    HttpClient? httpClient,
    LiveTranscriptionReconnectDelay? reconnectDelay,
    this.maxBufferedBytes = defaultLiveTranscriptionBufferBytes,
  }) : _apiToken = apiToken,
       _bearerToken = bearerToken,
       _httpClient = httpClient,
       _webSocketUri = _liveTranscriptionUri(baseUri, context),
       _connector = connector,
       _reconnectDelay = reconnectDelay ?? _defaultReconnectDelay {
    if (apiToken.isNotEmpty && bearerToken.isNotEmpty) {
      throw ArgumentError(
        'Sidecar and device credentials cannot be used at the same time.',
      );
    }
    if (maxBufferedBytes <= 0 || maxBufferedBytes.isOdd) {
      throw ArgumentError.value(
        maxBufferedBytes,
        'maxBufferedBytes',
        'must be a positive, even PCM16 byte count',
      );
    }
    authorizationListenable?.addListener(_authorizationChanged);
    _authorizationChanged();
  }

  final Listenable? authorizationListenable;
  final bool Function()? isAuthorized;
  bool _revoked = false;

  void _authorizationChanged() {
    if (!_revoked && isAuthorized?.call() == false) {
      _revoked = true;
      unawaited(stop());
    }
  }

  final String _apiToken;
  final String _bearerToken;
  final String workspaceId;
  final Duration connectTimeout;
  final Duration readyTimeout;
  HttpClient? _httpClient;
  _UpgradeClient? _upgrade;
  final Uri _webSocketUri;
  final LiveTranscriptionSocketConnector? _connector;
  final LiveTranscriptionReconnectDelay _reconnectDelay;
  final int maxBufferedBytes;
  final ListQueue<({int offset, Uint8List pcm})> _retainedPcm = ListQueue();
  final ListQueue<_LiveCommit> _commits = ListQueue<_LiveCommit>();
  final StreamController<LiveTranscriptionEvent> _events =
      StreamController<LiveTranscriptionEvent>.broadcast();

  LiveTranscriptionSocket? _socket;
  StreamSubscription<Object?>? _socketSubscription;
  Completer<void>? _connectionAttempt;
  int _generation = 0;
  Timer? _deadline;
  Timer? _reconnectTimer;
  LiveTranscriptionConnectionState _state =
      LiveTranscriptionConnectionState.idle;
  int _droppedBytes = 0;
  int _offeredBytes = 0;
  int _nextSend = 0;
  int _heardThrough = 0;
  int _reportedLostThrough = 0;
  int _socketStartMs = 0;
  int? _firstSentByte;
  int _reconnectAttempt = 0;
  bool _active = false;
  bool _ready = false;
  bool _disposed = false;

  int get _retainedStart => _retainedPcm.firstOrNull?.offset ?? _offeredBytes;

  Uri get webSocketUri => _webSocketUri.replace(
    queryParameters: {
      ..._webSocketUri.queryParameters,
      'offset_ms': '${_nextSend ~/ _bytesPerMs}',
    },
  );
  @override
  Stream<LiveTranscriptionEvent> get events => _events.stream;

  @override
  LiveTranscriptionConnectionState get state => _state;

  @override
  int get bufferedBytes => _offeredBytes - _nextSend;

  @override
  int get droppedBytes => _droppedBytes;

  /// Starts or resumes the best-effort connection. Transport failures complete
  /// normally and are reported through [events].
  @override
  Future<void> connect() async {
    if (_disposed || _revoked) return;
    _active = true;
    await _ensureConnected();
  }

  /// Offers mono, 24 kHz PCM16 bytes to live transcription without ever
  /// throwing a transport failure back into the recording path.
  @override
  void appendPcm(Uint8List pcm) {
    if (_disposed || _revoked || pcm.length < liveTranscriptionBytesPerSample)
      return;
    final alignedLength = pcm.length - (pcm.length % 2);
    final aligned = Uint8List.fromList(pcm.sublist(0, alignedLength));
    final offset = _offeredBytes;
    _offeredBytes += alignedLength;
    _retainedPcm.addLast((offset: offset, pcm: aligned));
    _flushPending();
    _discardBefore(_offeredBytes - maxBufferedBytes);
    if (_nextSend < _retainedStart) _nextSend = _retainedStart;
    if (!_ready) {
      _reportLostAudio();
      _emitStatus();
    }
  }

  /// Returns true when the offered audio is flushed, or false if interrupted.
  @override
  Future<bool> commit() {
    if (_disposed || !_active) return Future<bool>.value(false);
    final commit = _LiveCommit(
      _offeredBytes,
      math.max(_heardThrough, _reportedLostThrough),
    );
    _commits.addLast(commit);
    if (!_ready) _reportLostAudio();
    _flushPending();
    return commit.done.future;
  }

  @override
  Future<void> stop() async {
    if (_disposed && _state == LiveTranscriptionConnectionState.stopped) {
      return;
    }
    _active = false;
    _detach(abandon: true);
    _setState(LiveTranscriptionConnectionState.stopped);
  }

  @override
  Future<void> dispose() async {
    if (_disposed) return;
    _disposed = true;
    authorizationListenable?.removeListener(_authorizationChanged);
    await stop();
    _httpClient?.close(force: true);
    await _events.close();
  }

  Future<void> _ensureConnected() {
    _authorizationChanged();
    if (!_active || _disposed || _socket != null) return Future<void>.value();
    final existing = _connectionAttempt;
    if (existing != null) return existing.future;
    final pending = _connectionAttempt = Completer<void>();
    final generation = ++_generation;
    _reconnectTimer?.cancel();
    _reconnectTimer = null;
    _setState(
      _reconnectAttempt == 0
          ? LiveTranscriptionConnectionState.connecting
          : LiveTranscriptionConnectionState.reconnecting,
    );
    _deadline = Timer(connectTimeout, () => _fail(TimeoutException('upgrade')));
    unawaited(_openConnection(generation));
    return pending.future;
  }

  Future<void> _openConnection(int generation) async {
    try {
      final headers = <String, Object>{
        if (_apiToken.isNotEmpty) 'X-Gunther-Token': _apiToken,
        if (_bearerToken.isNotEmpty)
          HttpHeaders.authorizationHeader: 'Bearer $_bearerToken',
        if (workspaceId.isNotEmpty) 'X-Gunther-Workspace-Id': workspaceId,
      };
      final startMs = _nextSend ~/ _bytesPerMs;
      final connector = _connector;
      final socket = connector != null
          ? await connector(webSocketUri, headers)
          : await _connectDartIoWebSocket(
              webSocketUri,
              headers,
              _upgrade = _UpgradeClient(
                _httpClient ??= createDefaultHttpClient(),
              ),
            );
      if (_generation == generation) _authorizationChanged();
      if (_generation != generation) {
        _closeSocket(socket);
        return;
      }
      _upgrade = null;
      _deadline?.cancel();
      _deadline = Timer(readyTimeout, () => _fail(TimeoutException('ready')));
      _socket = socket;
      _socketStartMs = startMs;
      _firstSentByte = null;
      _ready = false;
      _setState(LiveTranscriptionConnectionState.connected);
      _socketSubscription = socket.messages.listen(
        (message) {
          if (_generation == generation) _handleMessage(socket, message);
        },
        onError: (Object error) {
          if (_generation == generation) _fail(error);
        },
        onDone: () {
          if (_generation == generation) _fail(null);
        },
      );
      _connectionAttempt?.complete();
      _connectionAttempt = null;
    } on Object catch (error) {
      if (_generation == generation) _fail(error);
    }
  }

  void _handleMessage(LiveTranscriptionSocket socket, Object? rawMessage) {
    if (!identical(_socket, socket)) return;
    if (rawMessage is! String) {
      _emitError(
        code: 'invalid_event',
        message: 'Live transcription returned an unreadable event.',
        recoverable: true,
      );
      return;
    }

    Map<String, Object?> payload;
    try {
      final decoded = jsonDecode(rawMessage);
      if (decoded is! Map<String, Object?>) {
        throw const FormatException('event must be an object');
      }
      payload = decoded;
    } on Object {
      _emitError(
        code: 'invalid_event',
        message: 'Live transcription returned an unreadable event.',
        recoverable: true,
      );
      return;
    }

    switch (payload) {
      case {'type': 'service.ready'}:
        _deadline?.cancel();
        _deadline = null;
        _ready = true;
        _reconnectAttempt = 0;
        _emit(
          LiveTranscriptionReadyEvent(
            provider: _string(payload['provider']) ?? 'unknown',
            model: _string(payload['model']) ?? 'unknown',
            local: payload['local'] == true,
            diarize: payload['diarize'] == true,
          ),
        );
        _setState(LiveTranscriptionConnectionState.ready);
        _flushPending();
        _emitStatus();
      case {
        'type': 'transcript.piece',
        'id': String id,
        'text': String text,
        'start_ms': int startMs,
        'end_ms': int? endMs,
        'final': bool isFinal,
      }:
        if (isFinal && endMs != null) _confirmThrough(endMs * _bytesPerMs);
        _emit(
          LiveTranscriptionPieceEvent(
            id: id,
            text: text,
            startMs: startMs,
            endMs: endMs,
            isFinal: isFinal,
          ),
        );
      case {
            'type': 'transcript.gap',
            'start_ms': int startMs,
            'end_ms': int endMs,
          }
          when endMs > startMs:
        _emit(LiveTranscriptionGapEvent(startMs, endMs));
      case {'type': 'transcript.flushed', 'until_ms': int untilMs}:
        _acknowledgeFlush(untilMs);
        _emit(LiveTranscriptionFlushedEvent(untilMs));
      case {'type': 'service.error'}:
        final code = _string(payload['code']) ?? 'transcription_error';
        if (code == 'not_configured') {
          _fail(null, notConfigured: true);
          return;
        }
        _emitError(
          code: code,
          message: 'Live transcription failed. The recording remains local.',
          recoverable: true,
        );
    }
  }

  void _fail(Object? error, {bool notConfigured = false}) {
    final terminal =
        notConfigured ||
        error is TlsException ||
        (error is WebSocketException &&
            const {401, 403, 409}.contains(error.httpStatusCode)) ||
        _socket?.closeCode == WebSocketStatus.policyViolation;
    _emitError(
      code: notConfigured
          ? 'not_configured'
          : (_socket == null ? 'connection_failed' : 'connection_interrupted'),
      message: 'Live transcription is offline. The recording remains local.',
      recoverable: !terminal,
    );
    if (terminal) _active = false;
    _detach(abandon: terminal || error is TimeoutException);
    _setState(LiveTranscriptionConnectionState.offline);
    if (!terminal) _scheduleReconnect();
  }

  void _closeSocket(LiveTranscriptionSocket socket) {
    Future<void>.sync(
      () => socket.close(WebSocketStatus.normalClosure, 'stopped'),
    ).ignore();
  }

  void _detach({required bool abandon}) {
    _generation++;
    _deadline?.cancel();
    _deadline = null;
    _reconnectTimer?.cancel();
    _reconnectTimer = null;
    _upgrade?.cancel();
    _upgrade = null;
    _connectionAttempt?.complete();
    _connectionAttempt = null;
    final subscription = _socketSubscription;
    _socketSubscription = null;
    final socket = _socket;
    _socket = null;
    _ready = false;
    if (subscription != null) Future<void>.sync(subscription.cancel).ignore();
    if (socket != null) _closeSocket(socket);
    _nextSend = _retainedStart;
    for (final commit in _commits) {
      commit.flushMs = null;
      if (abandon && !commit.done.isCompleted) commit.done.complete(false);
    }
    if (abandon) _commits.clear();
    _reportLostAudio();
  }

  void _scheduleReconnect() {
    if (!_active || _disposed || _reconnectTimer != null) return;
    _reconnectAttempt += 1;
    final retryAfter = _reconnectDelay(_reconnectAttempt);
    _setState(
      LiveTranscriptionConnectionState.reconnecting,
      reconnectAttempt: _reconnectAttempt,
      retryAfter: retryAfter,
    );
    _reconnectTimer = Timer(retryAfter, () {
      _reconnectTimer = null;
      if (_active && !_disposed) unawaited(_ensureConnected());
    });
  }

  void _flushPending() {
    if (!_ready) return;
    for (final frame in _retainedPcm) {
      final end = frame.offset + frame.pcm.length;
      if (end <= _nextSend) continue;
      if (!_sendCommits() || !_sendAppend(frame.pcm, frame.offset)) return;
      _firstSentByte ??= frame.offset;
      _nextSend = end;
    }
    _sendCommits();
  }

  bool _sendCommits() {
    for (final commit in _commits) {
      if (commit.offset > _nextSend) break;
      if (commit.flushMs != null) continue;
      if (!_sendJson({'type': 'input_audio_buffer.commit'})) return false;
      final first = _firstSentByte;
      commit.flushMs = first == null
          ? _socketStartMs
          : first ~/ _bytesPerMs + (_nextSend - first) ~/ _bytesPerMs;
    }
    return true;
  }

  void _acknowledgeFlush(int untilMs) {
    final commit = _commits.firstOrNull;
    if (commit != null && commit.flushMs == untilMs) {
      _commits.removeFirst();
      _confirmThrough(commit.offset);
      if (!commit.done.isCompleted) commit.done.complete(true);
    } else {
      _confirmThrough(untilMs * _bytesPerMs);
    }
  }

  void _confirmThrough(int offset) {
    _heardThrough = math.max(_heardThrough, math.min(offset, _nextSend));
    _discardBefore(_heardThrough);
  }

  void _reportLostAudio() {
    final start = _retainedStart;
    if (start <= _heardThrough) return;
    _droppedBytes += math.max(
      0,
      start - math.max(_heardThrough, _reportedLostThrough),
    );
    _reportedLostThrough = start;
    for (final commit in _commits) {
      final neededFrom = math.max(_heardThrough, commit.replayFrom);
      if (commit.flushMs == null &&
          start > neededFrom &&
          commit.offset > neededFrom &&
          !commit.done.isCompleted) {
        commit.done.complete(false);
      }
    }
    _commits.removeWhere(
      (commit) =>
          commit.flushMs == null &&
          commit.done.isCompleted &&
          commit.offset <= start,
    );
  }

  bool _sendAppend(Uint8List pcm, int offset) => _sendJson(<String, Object>{
    'type': 'input_audio_buffer.append',
    'audio': base64Encode(pcm),
    'offset_ms': offset ~/ _bytesPerMs,
  });

  bool _sendJson(Map<String, Object> payload) {
    _authorizationChanged();
    final socket = _socket;
    if (!_ready || socket == null) return false;
    try {
      socket.send(jsonEncode(payload));
      return true;
    } on Object catch (error) {
      _fail(error);
      return false;
    }
  }

  void _discardBefore(int offset) {
    while (_retainedPcm.isNotEmpty && _retainedPcm.first.offset < offset) {
      final frame = _retainedPcm.removeFirst();
      final dropped = offset - frame.offset;
      if (dropped < frame.pcm.length) {
        _retainedPcm.addFirst((
          offset: offset,
          pcm: Uint8List.fromList(Uint8List.sublistView(frame.pcm, dropped)),
        ));
        break;
      }
    }
  }

  void _setState(
    LiveTranscriptionConnectionState state, {
    int reconnectAttempt = 0,
    Duration? retryAfter,
  }) {
    _state = state;
    _emit(
      LiveTranscriptionStatusEvent(
        state: state,
        bufferedBytes: bufferedBytes,
        reconnectAttempt: reconnectAttempt,
        retryAfter: retryAfter,
      ),
    );
  }

  void _emitStatus() => _setState(_state);

  void _emitError({
    required String code,
    required String message,
    required bool recoverable,
  }) => _emit(
    LiveTranscriptionErrorEvent(
      code: code,
      message: message,
      recoverable: recoverable,
    ),
  );

  void _emit(LiveTranscriptionEvent event) {
    if (!_events.isClosed) _events.add(event);
  }
}

class _LiveCommit {
  _LiveCommit(this.offset, this.replayFrom);

  final int offset;
  final int replayFrom;
  final done = Completer<bool>();
  int? flushMs;
}

class _DartIoLiveTranscriptionSocket implements LiveTranscriptionSocket {
  const _DartIoLiveTranscriptionSocket(this._socket);

  final WebSocket _socket;

  @override
  int? get closeCode => _socket.closeCode;

  @override
  Stream<Object?> get messages => _socket;

  @override
  void send(String message) => _socket.add(message);

  @override
  Future<void> close([int? code, String? reason]) async {
    await _socket.close(code, reason);
  }
}

/// WebSocket.connect opens its own GET. Restrict that single operation and
/// retain the request so a cancelled handshake cannot send credentials later.
class _UpgradeClient implements HttpClient {
  _UpgradeClient(this._client);
  final HttpClient _client;
  HttpClientRequest? _request;
  bool _cancelled = false;

  @override
  Future<HttpClientRequest> openUrl(String method, Uri url) async {
    final request = await _client.openUrl(method, url);
    if (_cancelled) {
      abortHttpRequest(request);
      throw StateError('Upgrade cancelled.');
    }
    _request = request;
    request.followRedirects = false;
    return request;
  }

  void cancel() {
    _cancelled = true;
    final request = _request;
    if (request != null) abortHttpRequest(request);
  }

  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}

Future<LiveTranscriptionSocket> _connectDartIoWebSocket(
  Uri uri,
  Map<String, Object> headers,
  HttpClient? httpClient,
) async {
  final socket = await WebSocket.connect(
    uri.toString(),
    headers: headers,
    customClient: httpClient,
  );
  socket.pingInterval = const Duration(seconds: 20);
  return _DartIoLiveTranscriptionSocket(socket);
}

Duration _defaultReconnectDelay(int attempt) =>
    liveTranscriptionReconnectDelay(attempt);

Duration liveTranscriptionReconnectDelay(int attempt) {
  final exponent = math.min(math.max(attempt - 1, 0), 4);
  return Duration(milliseconds: math.min(8000, 500 * (1 << exponent)));
}

Uri _liveTranscriptionUri(Uri baseUri, String context) {
  final base = validateApiBaseUri(baseUri);
  final endpoint = base
      .replace(scheme: base.scheme == 'https' ? 'wss' : 'ws')
      .resolve('recordings/live');
  final normalizedContext = context.trim();
  return endpoint.replace(
    queryParameters: {
      if (normalizedContext.isNotEmpty) 'context': normalizedContext,
      'protocol': '2',
      'sample_rate': '$liveTranscriptionSampleRate',
    },
  );
}

String? _string(Object? value) => value is String ? value : null;
