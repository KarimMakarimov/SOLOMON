
import 'package:flutter_test/flutter_test.dart';
import 'package:solomon_app/main.dart';

void main() {
  testWidgets('SOLOMON application starts', (tester) async {
    await tester.pumpWidget(
      const SolomonApp(
        initializeBackend: false,
      ),
    );

    expect(find.byType(SolomonHome), findsOneWidget);
    expect(find.text('SOLOMON'), findsOneWidget);
    expect(find.text('Hello, Karim.'), findsOneWidget);
    expect(find.text('New Chat'), findsNWidgets(2));
    expect(find.text('Temporary Chat'), findsOneWidget);
  });

  group('modelNameFromHealth', () {
    test('reads the loaded model', () {
      expect(
        modelNameFromHealth('{"status":"ok","model":"gpt-oss-20b-MXFP4"}'),
        'gpt-oss-20b-MXFP4',
      );
    });

    test('is null when the model server is down or the field is missing', () {
      expect(modelNameFromHealth('{"status":"ok","model":null}'), isNull);
      expect(modelNameFromHealth('{"status":"ok"}'), isNull);
      expect(modelNameFromHealth('{"model":"  "}'), isNull);
    });

    test('is null for a malformed body', () {
      expect(modelNameFromHealth('not json'), isNull);
      expect(modelNameFromHealth('[1, 2]'), isNull);
    });
  });
}
