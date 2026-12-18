import 'dart:convert';

/// A typed error from the backend (roadmap 4.4): SSE `{"type": "error", ...}`
/// events and HTTP bodies `{"detail": ..., "error": {code, message, retryable}}`.
class ModelError implements Exception {
  final String code;
  final String message;
  final bool retryable;

  const ModelError(this.code, this.message, {this.retryable = false});

  /// Messages per code for backends that send only a code.
  static const fallbackMessages = {
    'MODEL_UNAVAILABLE':
        'The local model is not available right now; it may be starting or restarting. Try again in a minute.',
    'MODEL_BUSY': 'The model is busy with another request. Try again shortly.',
    'MODEL_TIMEOUT': 'The model took too long to answer.',
    'CONTEXT_OVERFLOW':
        'The conversation and selected documents are too long for the model. Start a new chat or select fewer documents.',
    'CONTEXT_CHECKPOINT_FAILED':
        "SOLOMON could not save the task's progress, so it stopped the task instead of continuing without it. Completed steps are kept.",
    'CONTEXT_RESTORE_FAILED':
        "SOLOMON could not restore the task's progress after compacting the context, so it stopped the task. Completed steps are kept.",
    'MODEL_ERROR': 'The model could not produce an answer.',
    'INTERNAL_ERROR': 'Something went wrong while preparing the answer.',
  };

  /// From an SSE error event; older backends send only `error`.
  factory ModelError.fromEvent(Map<String, dynamic> event) {
    final code = event['code'] is String ? event['code'] as String : 'INTERNAL_ERROR';
    final text = event['message'] ?? event['error'];
    return ModelError(
      code,
      text is String && text.isNotEmpty
          ? text
          : fallbackMessages[code] ?? 'Unknown backend error.',
      retryable: event['retryable'] == true,
    );
  }

  /// From an HTTP error body, or null if it carries no typed error.
  static ModelError? fromBody(String body) {
    try {
      final decoded = jsonDecode(body);
      if (decoded is Map && decoded['error'] is Map) {
        return ModelError.fromEvent(
          Map<String, dynamic>.from(decoded['error'] as Map),
        );
      }
    } catch (_) {
      // Not JSON: no typed error.
    }
    return null;
  }

  @override
  String toString() => message;
}
