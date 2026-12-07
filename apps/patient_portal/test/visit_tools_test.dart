import 'package:material_ui/material_ui.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:patient_portal/healthlinc.dart';
import 'package:patient_portal/visit_help.dart';

void main() {
  testWidgets('formatted practice contacts can be called without a visit', (
    tester,
  ) async {
    final calls = <Uri>[];
    await tester.pumpWidget(
      MaterialApp(
        home: VisitHelp(
          schedulingPhone: '+1 (303) 555-0120',
          billingPhone: '+13035550121',
          callPractice: calls.add,
        ),
      ),
    );

    expect(find.text('Download calendar entry'), findsNothing);
    await tester.tap(find.text('Call scheduling'));
    await tester.tap(find.text('Call billing'));
    expect(calls.map((uri) => uri.toString()), [
      'tel:+13035550120',
      'tel:+13035550121',
    ]);
  });

  testWidgets('calendar download is explicit and can be retried', (
    tester,
  ) async {
    var downloads = 0;
    await tester.pumpWidget(
      MaterialApp(
        home: VisitHelp(
          schedulingPhone: '+13035550120',
          billingPhone: '+13035550121',
          callPractice: (_) {},
          download: () async {
            if (++downloads == 1) {
              throw StateError('synthetic failure');
            }
          },
        ),
      ),
    );

    expect(downloads, 0);
    await tester.tap(find.text('Download calendar entry'));
    await tester.pumpAndSettle();
    expect(
      find.text('Calendar download failed. Try again or call scheduling.'),
      findsOneWidget,
    );
    await tester.tap(find.text('Download calendar entry'));
    await tester.pumpAndSettle();
    expect(find.text('Calendar download started.'), findsOneWidget);
    expect(downloads, 2);
  });

  testWidgets(
    'HealthLinc uses the exact configured destination after activation',
    (tester) async {
      final navigations = <Uri>[];
      const destination = 'https://healthlinc.example.test/app';
      await tester.pumpWidget(
        MaterialApp(
          home: HealthLincLink(
            destination: destination,
            navigate: navigations.add,
          ),
        ),
      );

      expect(navigations, isEmpty);
      await tester.tap(find.text('Open HealthLinc'));
      expect(navigations.single.toString(), destination);
    },
  );

  testWidgets('absent or unsafe HealthLinc destinations are unavailable', (
    tester,
  ) async {
    for (final destination in [
      null,
      'http://healthlinc.example.test/app',
      'https://healthlinc.example.test/app with spaces',
      'https://healthlinc.example.test/app\n',
      r'https://healthlinc.example.test\app',
      'https://person:secret@healthlinc.example.test/app',
      'https://healthlinc.example.test/app?patient=synthetic',
      'https://healthlinc.example.test/app#session',
    ]) {
      await tester.pumpWidget(
        MaterialApp(
          home: HealthLincLink(
            destination: destination,
            navigate: (_) => fail('unsafe destination opened'),
          ),
        ),
      );
      expect(find.text('Open HealthLinc'), findsNothing);
    }
  });
}
