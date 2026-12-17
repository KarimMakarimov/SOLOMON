import 'package:flutter_test/flutter_test.dart';
import 'package:solomon_app/approval_dialog.dart';
import 'package:solomon_app/documents_api.dart';

void main() {
  group('delete approval (roadmap 3.9)', () {
    test('parses the 202 body of DELETE /documents/{id}', () {
      final request = DocumentsApi.parseDeleteApproval(
        '{"status":"approval_required","approval":{"type":"approval_required",'
        '"id":"a1","call_id":"http-delete_document-d1","name":"delete_document",'
        '"risk":"high","reason":"action:delete_document",'
        '"arguments":"{\\"document_id\\": \\"d1\\"}","expires_in_s":120}}',
      );

      expect(request.id, 'a1');
      expect(request.toolName, 'delete_document');
      expect(request.risk, 'high');
      expect(request.expiresInSeconds, 120);
      expect(
        request.reasonText,
        'Deleting a document removes it and all its files permanently.',
      );
    });

    test('rejects other bodies', () {
      expect(
        () => DocumentsApi.parseDeleteApproval('{"status":"deleted"}'),
        throwsFormatException,
      );
      expect(
        () => DocumentsApi.parseDeleteApproval(
          '{"status":"approval_required","approval":{"name":"x"}}',
        ),
        throwsFormatException,
      );
    });

    test('other actions get a generic reason', () {
      final request = ApprovalRequest.fromEvent({
        'id': 'a2',
        'name': 'something',
        'reason': 'action:other',
      })!;
      expect(request.reasonText, 'This action needs your approval.');
    });
  });
}
