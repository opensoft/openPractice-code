import 'dart:async';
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
  FutureOr<Object> Function(String, Record) dispatch,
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
          : await dispatch(operation, payload);
      if (result is http.Response) return result;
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

  for (final scenario in ['held read', 'held decision', 'failed refresh']) {
    testWidgets('retry only reloads the queue after a $scenario', (
      tester,
    ) async {
      final held = scenario != 'failed refresh';
      final readHeld = scenario == 'held read';
      var loads = 0;
      var decisions = 0;
      await openOffice(tester, {'can_review_coverage': true}, (
        operation,
        payload,
      ) {
        switch (operation) {
          case 'list_coverage_reviews':
            expect(payload, {
              'practice_id': 'synthetic-practice',
              'office_id': 'synthetic-office',
            });
            loads++;
            if (!held && loads == 2) return http.Response('', 503);
            if (!held && loads > 2) return {'items': []};
            return {
              'items': [
                {
                  'review_id': 'synthetic-review',
                  'route': 'independent',
                  'can_decide': loads == 1,
                },
              ],
              if (loads == 1) 'next_cursor': 'old-page',
            };
          case 'read_review':
            if (readHeld) {
              return http.Response('{"message":{"code":"action_held"}}', 409);
            }
            return {
              'review_id': 'synthetic-review',
              'review_revision': 'synthetic-revision',
              'route': 'independent',
              'can_decide': true,
              'proposed_action': {
                'action': 'revise',
                'effective_on': '2026-06-01',
                'values': {'member_id_suffix': '0199'},
              },
            };
          case 'decide_review':
            decisions++;
            if (held) {
              return http.Response('{"message":{"code":"action_held"}}', 409);
            }
            return {'status': 'approved'};
          default:
            throw StateError('Unexpected operation: $operation');
        }
      });
      for (final label in [
        'Coverage reviews',
        'View coverage review',
        if (!readHeld) 'Approve coverage change',
      ]) {
        await tester.tap(find.text(label));
        await tester.pumpAndSettle();
      }
      expect(find.text('Member ID ending in 0199'), findsNothing);
      expect(find.text('Approve coverage change'), findsNothing);
      expect(find.text('Reject coverage change'), findsNothing);
      expect(find.text('View coverage review'), findsNothing);
      expect(find.text('Load more'), findsNothing);
      expect(
        find.text(
          held
              ? 'The registry held this action for review.'
              : 'The registry is unavailable. Try again.',
        ),
        findsOneWidget,
      );
      await tester.tap(find.text('Retry'));
      await tester.pumpAndSettle();
      expect(loads, held ? 2 : 3);
      expect(decisions, readHeld ? 0 : 1);
      expect(
        find.text('View coverage review'),
        held ? findsOneWidget : findsNothing,
      );
      expect(
        find.text('No open coverage reviews.'),
        held ? findsNothing : findsOneWidget,
      );
      expect(find.text('Approve coverage change'), findsNothing);
      expect(find.text('Retry'), findsNothing);
    });
  }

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

  testWidgets('practice manager records an owner under the practice scope', (
    tester,
  ) async {
    var saved = false;
    await openOffice(tester, {'can_manage_owners': true}, (operation, payload) {
      expect(payload['practice_id'], 'synthetic-practice');
      expect(payload.containsKey('office_id'), isFalse);
      switch (operation) {
        case 'list_owner_links':
          return {
            'items': saved
                ? [
                    {
                      'owner_link_id': 'synthetic-owner-link',
                      'owner_party_id': 'synthetic-owner-party',
                      'effective_on': '2025-01-10',
                      'revision': 'synthetic-owner-link',
                      'first_record': true,
                    },
                  ]
                : [],
          };
        case 'change_owner_link':
          expect(payload['action'], 'record');
          expect(payload['owner_party_id'], 'synthetic-owner-party');
          expect(payload['effective_on'], '2025-01-10');
          expect(payload['source_ref'], 'synthetic-owner-proof');
          saved = true;
          return {};
        default:
          throw StateError('Unexpected operation: $operation');
      }
    });
    await tester.tap(find.text('Practice owners'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Record owner'));
    await tester.pumpAndSettle();
    final fields = find.byType(TextField);
    await tester.enterText(fields.at(0), 'synthetic-owner-party');
    await tester.enterText(fields.at(1), '2025-01-10');
    await tester.enterText(fields.at(2), 'synthetic-owner-proof');
    await tester.tap(find.text('Save owner record'));
    await tester.pumpAndSettle();
    expect(saved, isTrue);
    expect(find.textContaining('2025-01-10'), findsOneWidget);
  });

  for (final owner in [true, false]) {
    for (final leave in [true, false]) {
      final action = owner ? 'owner decision' : 'notice acknowledgement';
      final event = leave ? 'Back' : 'refresh failure';
      testWidgets('completed $action survives $event', (tester) async {
        var reads = 0;
        var writes = 0;
        final pending = Completer<Record>();
        const proposal = {
          'review_id': 'synthetic-owner-review',
          'route': 'independent',
        };
        await openOffice(
          tester,
          {
            if (owner)
              'can_review_owners': true
            else
              'can_acknowledge_review': true,
          },
          (operation, payload) {
            switch (operation) {
              case 'list_owner_link_reviews':
              case 'list_review_notices':
                reads++;
                if (reads == 2) return http.Response('{}', 503);
                return {
                  'items': [
                    if (reads == 1)
                      if (owner)
                        proposal
                      else
                        {'notice_id': 'synthetic-notice', 'roster': []},
                  ],
                };
              case 'read_owner_link_review':
                return {
                  ...proposal,
                  'review_revision': 'synthetic-owner-revision',
                  'can_decide': true,
                  'proposal': {
                    'action': 'change',
                    'effective_on': '2025-02-01',
                  },
                };
              case 'decide_owner_link_review':
              case 'acknowledge_review_notice':
                writes++;
                return pending.future;
              default:
                throw StateError('Unexpected operation: $operation');
            }
          },
        );
        await tester.tap(
          find.text(owner ? 'Owner reviews' : 'Accountant notices'),
        );
        await tester.pumpAndSettle();
        if (owner) {
          await tester.tap(find.text('View owner review'));
          await tester.pumpAndSettle();
        }
        final button = find.text(
          owner ? 'Approve owner review' : 'Acknowledge notice',
        );
        await tester.tap(button);
        await tester.pump();
        expect(writes, 1);
        if (leave) {
          await tester.pageBack();
          await tester.pumpAndSettle();
        }
        pending.complete({'status': owner ? 'approved' : 'acknowledged'});
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);
        expect(button, findsNothing);
        expect(find.text('Reject owner review'), findsNothing);
        expect(reads, leave ? 1 : 2);
        if (!leave) {
          expect(
            find.text(
              owner ? 'Owner change approved.' : 'Notice acknowledged.',
            ),
            findsOneWidget,
          );
          await tester.tap(find.text(owner ? 'Refresh' : 'Retry'));
          await tester.pumpAndSettle();
          expect(reads, 3);
          expect(writes, 1);
        }
      });
    }
  }

  for (final subject in ['coverage', 'guarantor']) {
    testWidgets('completed $subject decision survives Back', (tester) async {
      var reads = 0;
      final pending = Completer<Record>();
      await openOffice(tester, {'can_review_$subject': true}, (
        operation,
        payload,
      ) {
        switch (operation) {
          case 'list_coverage_reviews':
          case 'list_guarantor_reviews':
            reads++;
            return {
              'items': [
                {'review_id': 'synthetic-review', 'route': 'independent'},
              ],
            };
          case 'read_review':
            return {
              'review_id': 'synthetic-review',
              'review_revision': 'synthetic-revision',
              'can_decide': true,
              'proposed_action': {
                'action': 'revise',
                'effective_on': '2026-06-01',
              },
            };
          case 'decide_review':
            expect(payload['decision'], 'approve');
            return pending.future;
          default:
            throw StateError('Unexpected operation: $operation');
        }
      });
      await tester.tap(
        find.text(
          subject == 'coverage' ? 'Coverage reviews' : 'Guarantor reviews',
        ),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.text('View $subject review'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Approve $subject change'));
      await tester.pump();
      await tester.pageBack();
      await tester.pumpAndSettle();
      pending.complete({'status': 'approved'});
      await tester.pumpAndSettle();
      expect(tester.takeException(), isNull);
      expect(reads, 1);
    });
  }

  for (final canDecide in [false, true]) {
    testWidgets('owner review uses current decision eligibility: $canDecide', (
      tester,
    ) async {
      var decided = false;
      await openOffice(tester, {'can_review_owners': true}, (
        operation,
        payload,
      ) {
        expect(payload['practice_id'], 'synthetic-practice');
        expect(payload.containsKey('office_id'), isFalse);
        switch (operation) {
          case 'list_owner_link_reviews':
            return {
              'items': decided
                  ? []
                  : [
                      {
                        'review_id': 'synthetic-owner-review',
                        'route': 'independent',
                      },
                    ],
            };
          case 'read_owner_link_review':
            return {
              'review_id': 'synthetic-owner-review',
              'review_revision': 'synthetic-owner-revision',
              'route': 'independent',
              'can_decide': canDecide,
              'proposal': {'action': 'change', 'effective_on': '2025-02-01'},
            };
          case 'decide_owner_link_review':
            expect(payload['decision'], 'approve');
            expect(payload['review_revision'], 'synthetic-owner-revision');
            decided = true;
            return {'status': 'approved'};
          default:
            throw StateError('Unexpected operation: $operation');
        }
      });
      expect(find.text('Practice owners'), findsNothing);
      await tester.tap(find.text('Owner reviews'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('View owner review'));
      await tester.pumpAndSettle();
      final approve = find.text('Approve owner review');
      if (canDecide) {
        await tester.tap(approve);
        await tester.pumpAndSettle();
        expect(decided, isTrue);
        expect(find.text('No open owner reviews.'), findsOneWidget);
      } else {
        expect(approve, findsNothing);
        expect(find.text('Reject owner review'), findsNothing);
      }
    });
  }

  testWidgets(
    'outside accountant sees the undelivered status without contact data',
    (tester) async {
      await openOffice(tester, {'can_read_owner_notice_work': true}, (
        operation,
        payload,
      ) {
        expect(operation, 'list_owner_notice_work');
        expect(payload, {'practice_id': 'synthetic-practice'});
        return {
          'items': [
            {
              'work_id': 'synthetic-work',
              'review_id': 'synthetic-review',
              'status': 'delivery_indeterminate',
              'destination': 'synthetic-protected-destination',
            },
          ],
        };
      });
      expect(find.text('Practice owners'), findsNothing);
      expect(find.text('Owner reviews'), findsNothing);
      await tester.tap(find.text('Owner notice work'));
      await tester.pumpAndSettle();
      expect(find.text('Delivery needs confirmation'), findsOneWidget);
      expect(
        find.textContaining('synthetic-protected-destination'),
        findsNothing,
      );
    },
  );

  testWidgets('overdue owner work is read-only and hides contact values', (
    tester,
  ) async {
    await openOffice(tester, {'can_read_owner_escalations': true}, (
      operation,
      payload,
    ) {
      expect(operation, 'list_owner_escalations');
      expect(payload, {'practice_id': 'synthetic-practice'});
      return {
        'items': [
          {
            'kind': 'owner_review',
            'work_id': 'synthetic-review',
            'owner_roster': 'synthetic-assigned-reviewer',
            'status': 'pending',
            'due_at': '2025-01-01T12:00:00Z',
          },
          {
            'kind': 'owner_delivery',
            'work_id': 'synthetic-owner-work',
            'owner_roster': 'synthetic-decider',
            'status': 'delivery_indeterminate',
            'due_at': '2025-01-02T12:00:00Z',
            'destination': 'synthetic-restricted-details',
          },
        ],
      };
    });
    expect(find.text('Owner reviews'), findsNothing);
    await tester.tap(find.text('Overdue owner work'));
    await tester.pumpAndSettle();
    expect(find.text('Owner review'), findsOneWidget);
    expect(find.text('Delivery needs confirmation'), findsOneWidget);
    expect(
      find.textContaining('Assigned to synthetic-assigned-reviewer'),
      findsOneWidget,
    );
    expect(find.textContaining('synthetic-restricted-details'), findsNothing);
    expect(find.text('Approve owner review'), findsNothing);
    expect(find.text('Reject owner review'), findsNothing);
  });
}
