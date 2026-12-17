import 'package:flutter_test/flutter_test.dart';
import 'package:solomon_app/model_error.dart';

void main() {
  group('typed backend errors (roadmap 4.4)', () {
    test('reads an SSE error event', () {
      final error = ModelError.fromEvent({
        'type': 'error',
        'error': 'The model is busy with another request. Try again shortly.',
        'code': 'MODEL_BUSY',
        'message': 'The model is busy with another request. Try again shortly.',
        'retryable': true,
      });

      expect(error.code, 'MODEL_BUSY');
      expect(error.retryable, isTrue);
      expect(error.toString(), 'The model is busy with another request. Try again shortly.');
    });

    test('older events without a code are not retryable', () {
      final error = ModelError.fromEvent({'type': 'error', 'error': 'Model generation failed.'});

      expect(error.code, 'INTERNAL_ERROR');
      expect(error.retryable, isFalse);
      expect(error.message, 'Model generation failed.');
    });

    test('falls back to a message per code', () {
      final error = ModelError.fromEvent({'code': 'CONTEXT_OVERFLOW', 'retryable': false});

      expect(error.message, startsWith('The conversation and selected documents are too long'));
    });

    test('reads an HTTP error body', () {
      final error = ModelError.fromBody(
        '{"detail": "x", "error": {"code": "MODEL_UNAVAILABLE", "message": "Not available.", "retryable": true}}',
      );

      expect(error, isNotNull);
      expect(error!.code, 'MODEL_UNAVAILABLE');
      expect(error.retryable, isTrue);
      expect(ModelError.fromBody('{"detail": "Not found"}'), isNull);
      expect(ModelError.fromBody('plain text'), isNull);
    });
  });
}
