import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:registry_staff/registry_api.dart';
import 'package:registry_staff/workspace.dart';

const scope = {
  'practice_id': 'synthetic-practice',
  'practice_label': 'Synthetic Practice',
  'office_id': 'synthetic-office',
  'office_label': 'Synthetic Office',
  'can_search': false,
};

Future<void> openOffice(
  WidgetTester tester,
  Record flags,
  Record Function(String, Record) dispatch,
) async {
  final api = RegistryApi(
    MockClient((request) async {
      final operation = request.url.path.split('.').last;
      final payload = (jsonDecode(request.body) as Record)['request'] as Record;
      final result = operation == 'staff_contexts'
          ? {
              'contexts': [
                {...scope, ...flags},
              ],
            }
          : dispatch(operation, payload);
      return http.Response(
        jsonEncode({
          'message': {'status': 'ok', 'result': result},
        }),
        200,
      );
    }),
    'synthetic-csrf',
  );
  await tester.pumpWidget(
    MaterialApp(
      home: RegistryWorkspace(api: api, goHome: () {}),
    ),
  );
  await tester.pumpAndSettle();
  expect(find.text('Find a patient'), findsNothing);
}

void main() {
  testWidgets(
    'opens masked coverage evidence and signs only the selected review',
    (tester) async {
      var signed = false;
      await openOffice(tester, {'can_review_coverage': true}, (
        operation,
        payload,
      ) {
        expect(payload['practice_id'], 'synthetic-practice');
        switch (operation) {
          case 'list_coverage_reviews':
            expect(payload['office_id'], 'synthetic-office');
            return {
              'items': signed
                  ? []
                  : [
                      {
                        'review_id': 'synthetic-review',
                        'route': 'independent',
                        'can_decide': true,
                      },
                    ],
            };
          case 'read_review':
            expect(payload['review_id'], 'synthetic-review');
            return {
              'review_id': 'synthetic-review',
              'review_revision': 'synthetic-revision',
              'status': 'pending',
              'route': 'independent',
              'can_decide': true,
              'proposed_action': {
                'action': 'revise',
                'effective_on': '2026-06-01',
                'values': {'priority': 'primary', 'member_id_suffix': '0199'},
              },
            };
          case 'decide_review':
            expect(payload, {
              'practice_id': 'synthetic-practice',
              'review_id': 'synthetic-review',
              'review_revision': 'synthetic-revision',
              'decision': 'approve',
            });
            signed = true;
            return {'status': 'approved'};
          default:
            throw StateError('Unexpected operation: $operation');
        }
      });
      await tester.tap(find.text('Coverage reviews'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('View coverage review'));
      await tester.pumpAndSettle();
      expect(find.text('Member ID ending in 0199'), findsOneWidget);
      await tester.tap(find.text('Approve coverage change'));
      await tester.pumpAndSettle();
      expect(signed, isTrue);
      expect(find.text('No open coverage reviews.'), findsOneWidget);
    },
  );

  testWidgets(
    'the proposer can view the case while the independent decision stays unavailable',
    (tester) async {
      await openOffice(tester, {'can_review_coverage': true}, (
        operation,
        payload,
      ) {
        switch (operation) {
          case 'list_coverage_reviews':
            return {
              'items': [
                {
                  'review_id': 'synthetic-own-case',
                  'route': 'independent',
                  'can_decide': false,
                },
              ],
            };
          case 'read_review':
            return {
              'review_id': 'synthetic-own-case',
              'status': 'pending',
              'route': 'independent',
              'can_decide': false,
              'proposed_action': {
                'action': 'revise',
                'effective_on': '2026-06-01',
              },
            };
          default:
            throw StateError('Unexpected operation: $operation');
        }
      });
      await tester.tap(find.text('Coverage reviews'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('View coverage review'));
      await tester.pumpAndSettle();
      expect(find.text('Independent review'), findsOneWidget);
      expect(find.text('Approve coverage change'), findsNothing);
      expect(find.text('Reject coverage change'), findsNothing);
    },
  );

  testWidgets(
    'outside accountant can acknowledge a notice without patient search or coverage access',
    (tester) async {
      var acknowledged = false;
      await openOffice(tester, {'can_acknowledge_review': true}, (
        operation,
        payload,
      ) {
        expect(payload['practice_id'], 'synthetic-practice');
        expect(payload['office_id'], 'synthetic-office');
        switch (operation) {
          case 'list_review_notices':
            return {
              'items': acknowledged
                  ? []
                  : [
                      {
                        'notice_id': 'synthetic-notice',
                        'roster': [
                          {
                            'roster_id': 'synthetic-roster',
                            'roles': ['front_desk'],
                          },
                        ],
                      },
                    ],
            };
          case 'acknowledge_review_notice':
            expect(payload['notice_id'], 'synthetic-notice');
            acknowledged = true;
            return {'status': 'acknowledged'};
          default:
            throw StateError('Unexpected operation: $operation');
        }
      });
      expect(find.text('Coverage reviews'), findsNothing);
      await tester.tap(find.text('Accountant notices'));
      await tester.pumpAndSettle();
      expect(find.textContaining('front_desk'), findsOneWidget);
      await tester.tap(find.text('Acknowledge notice'));
      await tester.pumpAndSettle();
      expect(acknowledged, isTrue);
      expect(find.text('No open accountant notices.'), findsOneWidget);
    },
  );
}
