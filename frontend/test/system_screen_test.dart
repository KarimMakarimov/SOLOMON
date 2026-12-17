import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:solomon_app/system_screen.dart';

const sample = <String, dynamic>{
  'status': 'warning',
  'checked_at': '2026-12-17T15:40:09+00:00',
  'components': [
    {
      'id': 'model',
      'title': 'Model',
      'state': 'ok',
      'summary': 'gpt-oss-20b-MXFP4 ready; idle',
      'details': {
        'expected_file': 'gpt-oss-20b-MXFP4.gguf',
        'queue': {'active': 0, 'waiting': 0},
      },
    },
    {
      'id': 'runtime',
      'title': 'Runtime Manager',
      'state': 'warning',
      'summary': 'headless: llama-server restarting',
      'details': {
        'services': {
          'llama-server': {
            'restarts': 1,
            'last_exit': {'code': -9},
          },
        },
        'pending_migrations': [],
      },
    },
    {'id': 'odd', 'state': 'strange'},
  ],
};

void main() {
  group('status parsing (roadmap 4.5)', () {
    test('reads components and normalises unknown states', () {
      final status = SystemStatus.fromJson(sample);

      expect(status.status, 'warning');
      expect(status.checkedAt, DateTime.utc(2026, 12, 17, 15, 40, 9));
      expect(status.components.map((c) => c.id), ['model', 'runtime', 'odd']);
      expect(status.components.last.state, 'unknown');
      expect(status.components.last.title, 'odd');
    });

    test('flattens nested details', () {
      final runtime = SystemStatus.fromJson(sample).components[1];

      expect(Map.fromEntries(flattenDetails(runtime.details)), {
        'services.llama-server.restarts': '1',
        'services.llama-server.last_exit.code': '-9',
        'pending_migrations': '—',
      });
    });

    test('a malformed body gives no components', () {
      final status = SystemStatus.fromJson({'components': 'nope'});
      expect(status.components, isEmpty);
      expect(status.status, 'unknown');
    });
  });

  testWidgets('shows every component and its summary', (tester) async {
    await tester.pumpWidget(
      MaterialApp(
        home: SystemScreen(
          fetch: () async => SystemStatus.fromJson(sample),
          refreshEvery: const Duration(hours: 1),
        ),
      ),
    );
    await tester.pumpAndSettle();

    expect(
      find.text('SOLOMON works, but some components need attention.'),
      findsOneWidget,
    );
    expect(find.text('Model'), findsOneWidget);
    expect(find.text('gpt-oss-20b-MXFP4 ready; idle'), findsOneWidget);
    expect(find.text('headless: llama-server restarting'), findsOneWidget);

    await tester.tap(find.text('Runtime Manager'));
    await tester.pumpAndSettle();
    expect(find.text('services.llama-server.last_exit.code'), findsOneWidget);
  });

  testWidgets('reports an unreachable API and refreshes periodically', (
    tester,
  ) async {
    var calls = 0;
    await tester.pumpWidget(
      MaterialApp(
        home: SystemScreen(
          fetch: () async {
            calls++;
            if (calls == 1) throw Exception('connection refused');
            return SystemStatus.fromJson(sample);
          },
          refreshEvery: const Duration(seconds: 5),
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.textContaining('The API is not reachable'), findsOneWidget);

    await tester.pump(const Duration(seconds: 5));
    await tester.pumpAndSettle();
    expect(calls, 2);
    expect(find.text('Model'), findsOneWidget);

    // Leaving the screen stops the timer.
    await tester.pumpWidget(const MaterialApp(home: SizedBox()));
    await tester.pump(const Duration(seconds: 20));
    expect(calls, 2);
  });
}
