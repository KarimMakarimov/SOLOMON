import 'dart:async';

import 'package:flutter_test/flutter_test.dart';
import 'package:solomon_app/approval_dialog.dart';
import 'package:material_ui/material_ui.dart';

const event = <String, dynamic>{
  'type': 'approval_required',
  'id': '6f1c4c1e-8d9a-4c55-9a51-2f7f4a1b2c3d',
  'call_id': 'call_area',
  'name': 'calculate_area',
  'risk': 'medium',
  'reason': 'risk:medium',
  'arguments': '{\n  "height": 3,\n  "width": 2\n}',
  'expires_in_s': 3,
  'round': 1,
};

/// Opens the dialog from a button and records what it returned.
Future<List<bool?>> openDialog(
  WidgetTester tester,
  ApprovalRequest request, {
  Future<void>? resolved,
}) async {
  final results = <bool?>[];
  await tester.pumpWidget(
    MaterialApp(
      home: Builder(
        builder: (context) => TextButton(
          onPressed: () async {
            results.add(
              await showApprovalDialog(context, request, resolved: resolved),
            );
          },
          child: const Text('open'),
        ),
      ),
    ),
  );
  await tester.tap(find.text('open'));
  await tester.pump();
  return results;
}

void main() {
  final request = ApprovalRequest.fromEvent(event)!;

  group('ApprovalRequest.fromEvent', () {
    test('parses the SSE event', () {
      expect(request.id, event['id']);
      expect(request.callId, 'call_area');
      expect(request.toolName, 'calculate_area');
      expect(request.risk, 'medium');
      expect(request.expiresInSeconds, 3);
      expect(request.reasonText, 'The tool is medium-risk.');
    });

    test('rejects events without id or name', () {
      expect(ApprovalRequest.fromEvent({...event, 'id': null}), isNull);
      expect(ApprovalRequest.fromEvent({...event, 'id': ''}), isNull);
      expect(ApprovalRequest.fromEvent({...event, 'name': 42}), isNull);
    });

    test('falls back to the default timeout', () {
      expect(
        ApprovalRequest.fromEvent({...event, 'expires_in_s': -5})!
            .expiresInSeconds,
        120,
      );
      expect(
        ApprovalRequest.fromEvent({...event, 'expires_in_s': 'soon'})!
            .expiresInSeconds,
        120,
      );
    });

    test('explains rule reasons', () {
      String reason(String value) =>
          ApprovalRequest.fromEvent({...event, 'reason': value})!.reasonText;
      expect(
        reason('tool:calculate_area'),
        'A rule requires approval for this tool.',
      );
      expect(
        reason('permission:fs.write'),
        'A rule requires approval for permission "fs.write".',
      );
      expect(reason('custom'), 'custom');
    });
  });

  testWidgets('shows tool, risk and arguments', (tester) async {
    await openDialog(tester, request);
    expect(find.text('Allow "calculate_area" to run?'), findsOneWidget);
    expect(find.text('Risk level: medium'), findsOneWidget);
    expect(find.textContaining('"width": 2'), findsOneWidget);
    expect(find.text('Denied automatically in 3 s.'), findsOneWidget);
  });

  testWidgets('Allow once returns true', (tester) async {
    final results = await openDialog(tester, request);
    await tester.tap(find.text('Allow once'));
    await tester.pumpAndSettle();
    expect(results, [true]);
    expect(find.byType(AlertDialog), findsNothing);
  });

  testWidgets('Deny returns false', (tester) async {
    final results = await openDialog(tester, request);
    await tester.tap(find.text('Deny'));
    await tester.pumpAndSettle();
    expect(results, [false]);
  });

  testWidgets('tapping outside does not close it', (tester) async {
    final results = await openDialog(tester, request);
    await tester.tapAt(const Offset(5, 5));
    await tester.pump();
    expect(find.byType(AlertDialog), findsOneWidget);
    expect(results, isEmpty);
    await tester.tap(find.text('Deny'));
    await tester.pumpAndSettle();
  });

  testWidgets('counts down and closes without a decision', (tester) async {
    final results = await openDialog(tester, request);
    await tester.pump(const Duration(seconds: 1));
    expect(find.text('Denied automatically in 2 s.'), findsOneWidget);
    await tester.pump(const Duration(seconds: 2));
    await tester.pumpAndSettle();
    expect(results, [null]);
    expect(find.byType(AlertDialog), findsNothing);
  });

  testWidgets('closes when resolved elsewhere', (tester) async {
    final resolved = Completer<void>();
    final results = await openDialog(
      tester,
      request,
      resolved: resolved.future,
    );
    resolved.complete();
    await tester.pumpAndSettle();
    expect(results, [null]);
  });
}
