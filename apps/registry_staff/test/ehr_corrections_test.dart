import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:registry_staff/patients/ehr_corrections.dart';
import 'package:registry_staff/registry_api.dart';

void main() {
  const proposal = {
    'work_id': 'item',
    'link_state': 'active',
    'comparison': 'ticket',
    'fields': ['legal_name', 'birth_date'],
    'tier': 2,
    'source': 'intake_submission',
    'ehr_issuer': 'chart-test',
    'can_apply': true,
    'overdue': true,
    'age_seconds': 90001,
    'current': {
      'legal_name': {'single': 'Synthetic-Example'},
      'birth_date': '1990-04-07',
    },
    'proposed': {
      'legal_name': {'single': 'Synthetic-Corrected'},
      'birth_date': '1990-04-08',
    },
  };
  final decisions = <Record>[];
  Future<void> render(
    WidgetTester tester, {
    Record item = proposal,
    bool enabled = true,
  }) async {
    decisions.clear();
    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: SingleChildScrollView(
            child: EhrCorrection(
              item: item,
              enabled: enabled,
              onDecide: decisions.add,
            ),
          ),
        ),
      ),
    );
    await tester.pumpAndSettle();
  }

  testWidgets(
    'identity review shows age but never values or decision controls',
    (tester) async {
      await render(
        tester,
        item: {...proposal, 'link_state': 'identity_review'},
      );
      expect(
        find.textContaining('Waiting for identity review'),
        findsOneWidget,
      );
      expect(
        find.textContaining('Overdue · Received 25 h ago'),
        findsOneWidget,
      );
      expect(find.textContaining('Corrected'), findsNothing);
      expect(find.textContaining('1990-04-08'), findsNothing);
      expect(find.text('Apply correction'), findsNothing);
      expect(find.text('Decline'), findsNothing);
    },
  );

  testWidgets(
    'confirm and cancel are explicit and the decision contains only references',
    (tester) async {
      await render(tester);
      expect(find.text('Current · Synthetic-Example'), findsOneWidget);
      expect(find.text('Requested · Synthetic-Corrected'), findsOneWidget);
      await tester.tap(find.text('Apply correction'));
      await tester.pumpAndSettle();
      expect(find.textContaining('Requested · 1990-04-08'), findsNWidgets(2));
      await tester.tap(find.text('Cancel'));
      await tester.pumpAndSettle();
      expect(decisions, isEmpty);
      await tester.tap(find.text('Apply correction'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Confirm update'));
      await tester.pumpAndSettle();
      expect(decisions.single, {
        'work_id': 'item',
        'comparison': 'ticket',
        'outcome': 'applied',
      });
    },
  );

  testWidgets('decline needs one coded reason', (tester) async {
    await render(tester);
    await tester.tap(find.text('Decline'));
    await tester.pumpAndSettle();
    expect(
      tester
          .widget<FilledButton>(
            find.widgetWithText(FilledButton, 'Confirm decline'),
          )
          .onPressed,
      isNull,
    );
    await tester.tap(find.byType(DropdownButtonFormField<String>));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Insufficient evidence').last);
    await tester.pumpAndSettle();
    await tester.tap(find.text('Confirm decline'));
    await tester.pumpAndSettle();
    expect(decisions.single, {
      'work_id': 'item',
      'comparison': 'ticket',
      'outcome': 'declined',
      'decline_reason': 'insufficient_evidence',
    });
  });

  testWidgets('no suggested value cannot be approved', (tester) async {
    await render(
      tester,
      item: {...proposal, 'can_apply': false, 'proposed': <String, dynamic>{}},
    );
    expect(find.text('Apply correction'), findsNothing);
    expect(find.textContaining('No value provided'), findsNWidgets(2));
    expect(find.text('Decline'), findsOneWidget);
  });
}
