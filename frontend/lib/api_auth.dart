// Bearer token for the local SOLOMON API (roadmap 3.6).
//
// The backend writes a new random token at every start to a private file;
// this class reads it and adds `Authorization: Bearer <token>` to requests.
// After a 401 it re-reads the file once and retries, so restarting the
// backend does not break a running app.
//
// Path rule (same as backend `settings.default_api_token_file`):
//   $SOLOMON_API_TOKEN_FILE, else $XDG_RUNTIME_DIR/solomon/api-token,
//   else $HOME/.local/state/solomon/api-token.

import 'dart:async';
import 'dart:io';

import 'package:http/http.dart' as http;

class ApiAuth {
  ApiAuth({
    Map<String, String>? environment,
    String? Function(String)? readFile,
  }) : _environment = environment ?? Platform.environment,
       _readFile = readFile ?? _readFileOrNull;

  /// Shared instance used by the API clients.
  static ApiAuth instance = ApiAuth();

  final Map<String, String> _environment;
  final String? Function(String path) _readFile;
  String? _token;
  bool _loaded = false;

  static String tokenFilePathFor(Map<String, String> environment) {
    final explicit = environment['SOLOMON_API_TOKEN_FILE']?.trim() ?? '';
    if (explicit.isNotEmpty) return explicit;
    final runtime = environment['XDG_RUNTIME_DIR']?.trim() ?? '';
    if (runtime.startsWith('/')) return '$runtime/solomon/api-token';
    final home = environment['HOME']?.trim() ?? '';
    return '$home/.local/state/solomon/api-token';
  }

  String get tokenFilePath => tokenFilePathFor(_environment);

  static String? _readFileOrNull(String path) {
    try {
      return File(path).readAsStringSync();
    } on FileSystemException {
      return null;
    }
  }

  /// The current token, or null when the backend has not written one.
  String? token({bool reload = false}) {
    if (!_loaded || reload) {
      final text = _readFile(tokenFilePath)?.trim();
      _token = (text == null || text.isEmpty) ? null : text;
      _loaded = true;
    }
    return _token;
  }

  /// `Authorization` header (empty when no token is available) plus [extra].
  Map<String, String> headers([Map<String, String> extra = const {}]) {
    final current = token();
    return {...extra, if (current != null) 'Authorization': 'Bearer $current'};
  }

  /// Sends a request built by [request] with the auth headers; on 401 reads
  /// the token file again and, if the token changed, sends it once more.
  Future<T> send<T extends http.BaseResponse>(
    Future<T> Function(Map<String, String> auth) request,
  ) async {
    final before = token();
    final first = await request(headers());
    if (first.statusCode != 401) return first;
    final after = token(reload: true);
    if (after == null || after == before) return first;
    if (first is http.StreamedResponse) {
      unawaited(first.stream.listen(null).cancel());
    }
    return request(headers());
  }

  /// Human-readable hint for a 401 response.
  String missingTokenHint() {
    return token() == null
        ? 'SOLOMON API token not found at $tokenFilePath. Is the backend running?'
        : 'The backend rejected the API token.';
  }
}
