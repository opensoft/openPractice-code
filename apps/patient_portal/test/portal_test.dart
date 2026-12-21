import 'package:flutter_test/flutter_test.dart';
import 'package:patient_portal/portal.dart';

PortalPage fixture() => PortalPage.parse({
  'version': 1,
  'heading': 'Schedule family',
  'message': '',
  'navigation': [],
  'sections': [
    {
      'heading': 'Your family',
      'lines': ['One day, one provider'],
      'actions': [
        {'key': 'server-token', 'label': 'Find appointments'},
      ],
      'choices': [
        {'ref': 'maya', 'label': 'Maya', 'checked': true},
        {'ref': 'nia', 'label': 'Nia', 'checked': true},
      ],
    },
  ],
});

void main() {
  testWidgets(
    'a child-only search sends the issued action and selected member',
    (tester) async {
      final calls = <String>[];
      await tester.pumpWidget(
        PortalApp(
          transport: (command, refs) async {
            if (command != null) calls.add([command.key, ...refs].join('/'));
            return fixture();
          },
        ),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.text('Maya'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Find appointments'));
      await tester.pumpAndSettle();
      expect(calls, ['server-token/nia']);
    },
  );

  testWidgets(
    'a failed submission requires a fresh read and never retries the command',
    (tester) async {
      final history = <String>[];
      await tester.pumpWidget(
        PortalApp(
          transport: (command, refs) async {
            history.add(command?.key ?? 'load');
            if (command != null) throw StateError('lost response');
            return fixture();
          },
        ),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.text('Find appointments'));
      await tester.pumpAndSettle();
      expect(find.text('Find appointments'), findsNothing);
      await tester.tap(find.text('Reload portal'));
      await tester.pumpAndSettle();
      expect(history, ['load', 'server-token', 'load']);
    },
  );
}
