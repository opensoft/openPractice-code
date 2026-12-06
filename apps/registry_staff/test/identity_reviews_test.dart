import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:registry_staff/registry_api.dart';
import 'package:registry_staff/workspace.dart';

const link = {
  'review_id': 'synthetic-link',
  'kind': 'same_person_link',
  'status': 'pending',
  'route': 'independent',
};
const parties = [
  {
    'party_id': 'synthetic-party-a',
    'legal_name': {'single': 'Synthetic Patient Identity'},
    'birth_date': '1990-01-15',
    'role_kinds': ['patient'],
  },
  {
    'party_id': 'synthetic-party-b',
    'legal_name': {'single': 'Synthetic Guarantor Identity'},
    'birth_date': '1990-01-15',
    'role_kinds': ['guarantor'],
  },
];

http.Response reply(Record result) => http.Response(
  jsonEncode({
    'message': {'status': 'ok', 'result': result},
  }),
  200,
);

Future<void> openWorkspace(
  WidgetTester tester,
  http.Response Function(String, Record) dispatch,
) async {
  tester.view.physicalSize = const Size(1200, 1400);
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.resetPhysicalSize);
  addTearDown(tester.view.resetDevicePixelRatio);
  final client = MockClient((request) async {
    final operation = request.url.path.split('.').last;
    final payload = (jsonDecode(request.body) as Record)['request'] as Record;
    if (operation == 'staff_contexts') {
      return reply({
        'contexts': [
          {
            'practice_id': 'synthetic-practice',
            'practice_label': 'Synthetic Practice',
            'office_id': 'synthetic-office',
            'office_label': 'Synthetic Office',
            'can_search': false,
            'can_review_identity': true,
            'can_read_split_reviews': true,
          },
        ],
      });
    }
    expect(payload['practice_id'], 'synthetic-practice');
    return dispatch(operation, payload);
  });
  await tester.pumpWidget(
    MaterialApp(
      home: RegistryWorkspace(
        api: RegistryApi(client, 'synthetic-csrf'),
        goHome: () {},
      ),
    ),
  );
  await tester.pumpAndSettle();
}

Future<void> tap(WidgetTester tester, String text) async {
  final target = find.text(text).last;
  await tester.ensureVisible(target);
  await tester.tap(target);
  await tester.pumpAndSettle();
}

void main() {
  for (final reviewer in [false, true]) {
    testWidgets('link comparison uses current signing eligibility: $reviewer', (
      tester,
    ) async {
      var stale = false;
      final writes = <Record>[];
      await openWorkspace(tester, (operation, payload) {
        switch (operation) {
          case 'list_identity_reviews':
            return reply({
              'items': [link],
            });
          case 'read_review':
            expect(payload['kind'], 'same_person_link');
            expect(payload['review_id'], 'synthetic-link');
            return reply({
              ...link,
              'review_revision': 'synthetic-revision',
              'parties': parties,
              'source_ref': 'synthetic-evidence',
              'can_decide': reviewer && !stale,
              'stale_proposal': stale,
              'comparison': reviewer && !stale ? 'synthetic-proof' : null,
            });
          case 'decide_review':
            writes.add(payload);
            stale = true;
            return http.Response(
              jsonEncode({
                'message': {'code': 'stale_revision'},
              }),
              409,
            );
          default:
            throw StateError(operation);
        }
      });
      await tap(tester, 'Identity reviews');
      await tap(tester, 'Compare records');
      expect(find.text('Synthetic Patient Identity'), findsOneWidget);
      expect(find.text('Synthetic Guarantor Identity'), findsOneWidget);
      if (!reviewer) {
        expect(find.text('Approve link'), findsNothing);
        expect(writes, isEmpty);
        return;
      }
      var approve = find.widgetWithText(FilledButton, 'Approve link');
      expect(tester.widget<FilledButton>(approve).onPressed, isNull);
      await tap(tester, 'I verified the matching identity evidence');
      await tap(tester, 'Approve link');
      expect(writes.single, {
        'practice_id': 'synthetic-practice',
        'kind': 'same_person_link',
        'review_id': 'synthetic-link',
        'review_revision': 'synthetic-revision',
        'comparison': 'synthetic-proof',
        'decision': 'approve',
        'confirmed_evidence': true,
      });
      expect(
        find.text('The review changed. Reload the comparison before deciding.'),
        findsOneWidget,
      );
      await tap(tester, 'Reload comparison');
      expect(find.text('Approve link'), findsNothing);
      expect(writes, hasLength(1));
    });
  }

  testWidgets('releases one verified pair and keeps the recorded charge hold', (
    tester,
  ) async {
    final writes = <Record>[];
    const pair = {
      'pair_id': 'synthetic-pair',
      'state': 'open',
      'charge_state': 'held',
    };
    await openWorkspace(tester, (operation, payload) {
      switch (operation) {
        case 'list_split_reviews':
          return reply({
            'items': [
              {
                'review_id': 'synthetic-split',
                'status': 'pending',
                'pair_count': 1,
              },
            ],
          });
        case 'read_review':
          expect(payload['kind'], 'split_scope');
          if (!payload.containsKey('pair_id')) {
            return reply({
              'status': 'pending',
              'pairs': [pair],
            });
          }
          return reply({
            ...pair,
            'status': 'pending',
            'parties': parties,
            'review_revision': 'synthetic-split-revision',
            'comparison': 'synthetic-pair-proof',
            'can_decide': true,
            'affected_work': {
              'contact_work': ['synthetic-contact-hold'],
              'role_work': ['synthetic-role-hold'],
            },
          });
        case 'decide_review':
          writes.add(payload);
          return reply({
            'status': 'resolved',
            'pair_state': 'released',
            'charge_state': 'held',
          });
        default:
          throw StateError(operation);
      }
    });
    await tap(tester, 'Separated-record reviews');
    await tap(tester, 'View separated pairs');
    await tap(tester, 'Compare pair');
    final evidence = find.byWidgetPredicate(
      (widget) =>
          widget is TextField &&
          widget.decoration?.labelText ==
              'Distinct identity evidence reference',
    );
    await tester.enterText(evidence, 'synthetic-distinct-evidence');
    await tap(tester, 'I verified that these are different people');
    await tap(tester, 'Release pair protections');
    expect(writes.single['pair_id'], 'synthetic-pair');
    expect(writes.single['comparison'], 'synthetic-pair-proof');
    expect(writes.single['evidence_ref'], 'synthetic-distinct-evidence');
    expect(writes.single['confirmed_distinct'], true);
    expect(writes.single['dispositions'], {
      'contact_work': ['synthetic-contact-hold'],
      'role_work': ['synthetic-role-hold'],
      'restriction_policy': 'apply_remaining',
      'contact_policy': 'keep_for_recheck',
      'role_policy': 'recheck_registration',
      'charge_policy': 'retain',
    });
    expect(
      find.text('Pair released. Charge protection remains held.'),
      findsOneWidget,
    );
  });
}
