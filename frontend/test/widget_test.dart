
import 'package:flutter_test/flutter_test.dart';
import 'package:jarvis_app/main.dart';

void main() {
  testWidgets('JARVIS application starts', (tester) async {
    await tester.pumpWidget(
      const JarvisApp(
        initializeBackend: false,
      ),
    );

    expect(find.byType(JarvisHome), findsOneWidget);
    expect(find.text('JARVIS'), findsOneWidget);
    expect(find.text('Hello, Karim.'), findsOneWidget);
    expect(find.text('New Chat'), findsNWidgets(2));
    expect(find.text('Temporary Chat'), findsOneWidget);
  });
}
