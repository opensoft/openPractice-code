import 'dart:async';
import 'dart:typed_data';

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
    final saved = <Uint8List>[];
    await tester.pumpWidget(
      MaterialApp(
        home: VisitHelp(
          schedulingPhone: '+13035550120',
          billingPhone: '+13035550121',
          callPractice: (_) {},
          download: (
            load: () async {
              if (++downloads == 1) {
                throw StateError('synthetic failure');
              }
              return Uint8List.fromList([1]);
            },
            save: saved.add,
          ),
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
    expect(saved.single, [1]);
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

  testWidgets(
    'removing and restoring the visit discards a pending attachment',
    (tester) async {
      final pending = Completer<Uint8List>();
      final current = Completer<Uint8List>();
      final saved = <Uint8List>[];
      var requests = 0;
      final download = (
        load: () => ++requests == 1 ? pending.future : current.future,
        save: saved.add,
      );

      Widget portal(CalendarDownload? action) => MaterialApp(
        home: VisitHelp(
          schedulingPhone: '+13035550120',
          billingPhone: '+13035550121',
          callPractice: (_) {},
          download: action,
        ),
      );

      await tester.pumpWidget(portal(download));
      await tester.tap(find.text('Download calendar entry'));
      await tester.pump();
      await tester.pumpWidget(portal(null));
      expect(find.text('Download calendar entry'), findsNothing);
      expect(find.text('Call scheduling'), findsOneWidget);
      await tester.pumpWidget(portal(download));
      await tester.tap(find.text('Download calendar entry'));
      await tester.pump();
      pending.complete(Uint8List.fromList([1]));
      await tester.pumpAndSettle();
      expect(saved, isEmpty);
      expect(find.text('Preparing your calendar entry.'), findsOneWidget);
      current.complete(Uint8List.fromList([2]));
      await tester.pumpAndSettle();
      expect(saved.single, [2]);
      expect(find.text('Calendar download started.'), findsOneWidget);
    },
  );

  testWidgets('calendar retry works without a scheduling phone number', (
    tester,
  ) async {
    var requests = 0;
    final saved = <Uint8List>[];
    await tester.pumpWidget(
      MaterialApp(
        home: VisitHelp(
          schedulingPhone: '',
          billingPhone: '+13035550121',
          callPractice: (_) {},
          download: (
            load: () async {
              if (++requests == 1) throw StateError('synthetic outage');
              return Uint8List.fromList([1]);
            },
            save: saved.add,
          ),
        ),
      ),
    );

    await tester.tap(find.text('Download calendar entry'));
    await tester.pumpAndSettle();
    expect(find.text('Calendar download failed. Try again.'), findsOneWidget);
    expect(find.text('Call scheduling'), findsNothing);
    expect(
      find.text('The scheduling phone number is unavailable.'),
      findsOneWidget,
    );
    expect(find.text('Call billing'), findsOneWidget);

    await tester.tap(find.text('Download calendar entry'));
    await tester.pumpAndSettle();
    expect(find.text('Calendar download started.'), findsOneWidget);
    expect(saved.single, [1]);
  });

  testWidgets('fast repeated results update the calendar live region', (
    tester,
  ) async {
    var calls = 0;
    final saved = <Uint8List>[];
    await tester.pumpWidget(
      MaterialApp(
        home: VisitHelp(
          schedulingPhone: '',
          billingPhone: '+13035550121',
          callPractice: (_) {},
          download: (
            load: () async {
              if (++calls <= 2) throw StateError('synthetic outage');
              return Uint8List.fromList([calls]);
            },
            save: saved.add,
          ),
        ),
      ),
    );

    for (final message in [
      'Calendar download failed. Try again.',
      'Calendar download failed. Try again.',
      'Calendar download started.',
      'Calendar download started.',
    ]) {
      await tester.tap(find.text('Download calendar entry'));
      await tester.pump();
      expect(find.text('Preparing your calendar entry.'), findsOneWidget);
      // A second press while the pending frame is visible is not a new request.
      await tester.tap(find.text('Download calendar entry'));
      await tester.pumpAndSettle();
      expect(find.text(message), findsOneWidget);
    }
    expect(calls, 4);
    expect(saved.map((bytes) => bytes.single), [3, 4]);
  });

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
