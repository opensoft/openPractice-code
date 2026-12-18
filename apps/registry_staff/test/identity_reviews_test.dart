import 'dart:async';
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
  FutureOr<http.Response> Function(String, Record) dispatch, {
  bool canReviewIdentity = true,
  bool canRetire = true,
  bool manager = false,
}) async {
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
            'can_review_identity': canReviewIdentity,
            'can_read_split_reviews': true,
            'can_retire_duplicates': canRetire,
            'can_manage_owners': manager,
          },
        ],
      });
    }
    if (operation == 'retire_duplicate') {
      expect(request.headers['idempotency-key'], matches(r'^[a-f0-9]{24}$'));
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
  for (final (operation, status) in [
    ('list_identity_reviews', 401),
    ('read_review', 403),
    ('decide_review', 401),
    ('list_active_identity_links', 403),
    ('open_review', 403),
    ('open_review', 200),
    ('open_review', 401),
  ]) {
    testWidgets(
      'HTTP $status from $operation respects the current review route',
      (tester) async {
        final pending = Completer<http.Response>();
        var waiting = false;
        var calls = 0;
        final nested =
            operation == 'list_active_identity_links' ||
            operation == 'open_review';
        const duplicate = {
          'kind': 'duplicate_retirement',
          'review_id': 'synthetic-disputed',
        };
        await openWorkspace(tester, (method, request) {
          calls++;
          if (method == operation && !waiting) {
            waiting = true;
            return pending.future;
          }
          return switch (method) {
            'list_identity_reviews' => reply({
              'items': [link],
            }),
            'list_duplicate_reviews' => reply({
              'items': [duplicate],
            }),
            'read_review' => reply({
              ...(nested ? duplicate : link),
              'review_revision': 'synthetic-revision',
              'parties': parties,
              'duplicate': {...parties.first, 'patient_id': 'duplicate-id'},
              'staying': {...parties.last, 'patient_id': 'staying-id'},
              'effective_on': '2026-01-04',
              'source_ref': 'synthetic-evidence',
              'comparison': 'synthetic-proof',
              'can_decide': true,
            }),
            'decide_review' => reply({...duplicate, 'status': 'rejected'}),
            'list_active_identity_links' => reply({
              'items': [
                {'edge_id': 'edge', 'edge_revision': 'v1', 'parties': parties},
              ],
            }),
            'list_duplicate_work' => reply({
              'items': [
                {
                  'work_id': 'replacement-work',
                  'reason_code': 'future_appointment',
                },
              ],
            }),
            _ => throw StateError(method),
          };
        });

        Future<void> begin(String label) async {
          final target = find.text(label).last;
          await tester.ensureVisible(target);
          await tester.tap(target);
          await tester.pump();
          await tester.pump(const Duration(seconds: 1));
        }

        await begin(
          nested ? 'Duplicate retirement reviews' : 'Identity reviews',
        );
        if (!waiting) await begin('Compare records');
        if (operation == 'decide_review') {
          await tap(tester, 'I verified the matching identity evidence');
          await begin('Approve link');
        }
        if (nested) {
          await tap(tester, 'Decline retirement');
          await begin('Review active links');
          if (operation == 'open_review') {
            await tap(tester, 'Propose ending');
            await tap(tester, 'Ending reason');
            await tap(tester, 'Link was mistaken');
            await tester.enterText(
              find.byType(TextField).last,
              'verified-distinct',
            );
            await tester.pumpAndSettle();
            await begin('Submit identity review');
          }
        }
        expect(waiting, isTrue);
        final nav = tester.state<NavigatorState>(find.byType(Navigator).first);
        if (status == 200) {
          await tester.binding.handlePopRoute();
          pending.complete(reply({'review_id': 'ending'}));
          await tester.pumpAndSettle();
          expect(tester.takeException(), isNull);
          expect(find.text('Propose ending'), findsOneWidget);
          return;
        }
        if (operation == 'open_review' && status == 401) {
          final before = calls;
          pending.complete(http.Response('private-response', status));
          await tester.pumpAndSettle();
          expect(calls, before);
          expect(nav.canPop(), isFalse);
          expect(find.text('Return home to sign in'), findsOneWidget);
          return;
        }
        for (var i = 0; i < 4 && nav.canPop(); i++) {
          await tester.binding.handlePopRoute();
          await tester.pumpAndSettle();
        }
        expect(nav.canPop(), isFalse);
        await tap(tester, 'Duplicate record work');
        expect(find.textContaining('replacement-work'), findsOneWidget);
        pending.complete(http.Response('private-response', status));
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);
        expect(find.text('Return home to sign in'), findsOneWidget);
        expect(find.textContaining('replacement-work'), findsNothing);
        expect(find.textContaining('private-response'), findsNothing);
        expect(nav.canPop(), isFalse);
      },
    );
  }

  testWidgets('duplicate work is read-only, scoped and paginated', (
    tester,
  ) async {
    final requests = <Record>[];
    await openWorkspace(tester, (operation, payload) {
      expect(operation, 'list_duplicate_work');
      requests.add(payload);
      final more = payload.containsKey('after');
      return reply({
        'items': [
          {
            'kind': more ? 'relationship_review' : 'retirement_hold',
            'reason_code': more ? 'relationship_review' : 'future_appointment',
            'work_id': more ? 'synthetic-work-two' : 'synthetic-work-one',
            'past_due': more,
            'due_at': '2026-01-12T17:00:00Z',
            'patient_name': 'Synthetic hidden name',
          },
        ],
        'next_cursor': more ? null : 'opaque-next',
      });
    }, canReviewIdentity: false);
    await tap(tester, 'Duplicate record work');
    expect(
      find.text('A future appointment blocked retirement'),
      findsOneWidget,
    );
    expect(
      find.textContaining('recorded when the work opened'),
      findsOneWidget,
    );
    expect(find.textContaining('Rebook or cancel'), findsNothing);
    expect(find.textContaining('synthetic-work-one'), findsOneWidget);
    expect(find.textContaining('2026-01-12T17:00:00Z'), findsOneWidget);
    await tap(tester, 'Load more');
    expect(requests, [
      {'practice_id': 'synthetic-practice'},
      {'practice_id': 'synthetic-practice', 'after': 'opaque-next'},
    ]);
    expect(find.textContaining('synthetic-work-two'), findsOneWidget);
    expect(find.textContaining('synthetic-work-one'), findsOneWidget);
    expect(find.textContaining('Overdue'), findsOneWidget);
    expect(find.textContaining('Synthetic hidden name'), findsNothing);
    expect(find.text('Compare records'), findsNothing);
    expect(find.text('Load more'), findsNothing);
    expect(find.byType(TextButton), findsNothing);
  });

  testWidgets('duplicate work clears earlier pages when access ends', (
    tester,
  ) async {
    await openWorkspace(tester, (operation, payload) {
      expect(operation, 'list_duplicate_work');
      if (payload.containsKey('after')) return http.Response('', 403);
      return reply({
        'items': [
          {
            'work_id': 'synthetic-work-identity',
            'reason_code': 'ehr_identity_conflict',
            'kind': 'ehr_identity_conflict',
          },
        ],
        'next_cursor': 'opaque-next',
      });
    }, canRetire: false);
    await tap(tester, 'Duplicate record work');
    expect(find.textContaining('synthetic-work-identity'), findsOneWidget);
    expect(find.textContaining('EHR identity review'), findsOneWidget);
    await tap(tester, 'Load more');
    expect(find.textContaining('synthetic-work-identity'), findsNothing);
    expect(find.text('Load more'), findsNothing);
    expect(find.textContaining('access ended'), findsOneWidget);
  });

  testWidgets(
    'expired work cursor discards earlier pages before a fresh read',
    (tester) async {
      final requests = <Record>[];
      await openWorkspace(tester, (operation, payload) {
        expect(operation, 'list_duplicate_work');
        requests.add(payload);
        if (requests.length == 1) {
          return reply({
            'items': [
              {
                'work_id': 'synthetic-obsolete-reference',
                'reason_code': 'future_appointment',
              },
            ],
            'next_cursor': 'previous-grant-cursor',
          });
        }
        if (requests.length == 2) {
          return http.Response(
            jsonEncode({
              'message': {'code': 'refresh_search'},
            }),
            409,
          );
        }
        return reply({'items': []});
      });
      await tap(tester, 'Duplicate record work');
      expect(
        find.textContaining('synthetic-obsolete-reference'),
        findsOneWidget,
      );
      await tap(tester, 'Load more');
      expect(find.textContaining('synthetic-obsolete-reference'), findsNothing);
      expect(find.text('Load more'), findsNothing);
      await tap(tester, 'Reload work');
      expect(requests, [
        {'practice_id': 'synthetic-practice'},
        {'practice_id': 'synthetic-practice', 'after': 'previous-grant-cursor'},
        {'practice_id': 'synthetic-practice'},
      ]);
      expect(find.text('No open duplicate work in scope.'), findsOneWidget);
    },
  );

  for (final manager in [false, true]) {
    testWidgets('duplicate work with only manager access $manager', (
      tester,
    ) async {
      await openWorkspace(
        tester,
        (operation, payload) {
          expect(operation, 'list_duplicate_work');
          return reply({'items': []});
        },
        canReviewIdentity: false,
        canRetire: false,
        manager: manager,
      );
      expect(find.text('Duplicate retirement reviews'), findsNothing);
      if (!manager) {
        expect(find.text('Duplicate record work'), findsNothing);
        return;
      }
      await tap(tester, 'Duplicate record work');
      expect(find.text('No open duplicate work in scope.'), findsOneWidget);
    });
  }

  for (final canLink in [false, true]) {
    testWidgets(
      'declining retirement keeps link correction separate, link grant $canLink',
      (tester) async {
        const review = {
          'kind': 'duplicate_retirement',
          'review_id': 'synthetic-disputed',
        };
        const people = [
          {
            'party_id': 'left',
            'legal_name': {'single': 'Synthetic Rowan'},
            'birth_date': '1974-02-05',
            'role_kinds': ['patient'],
          },
          {
            'party_id': 'right',
            'legal_name': {'single': 'Synthetic Arden'},
            'birth_date': '1991-10-12',
            'role_kinds': ['patient'],
          },
        ];
        final writes = <Record>[];
        await openWorkspace(tester, (operation, payload) {
          switch (operation) {
            case 'list_duplicate_reviews':
              return reply({
                'items': [if (writes.isEmpty) review],
              });
            case 'read_review':
              return reply({
                ...review,
                'review_revision': 'pending-version',
                'effective_on': '2026-01-04',
                'duplicate': {...people[0], 'patient_id': 'first'},
                'staying': {...people[1], 'patient_id': 'second'},
                'can_decide': true,
                'comparison': 'proof',
              });
            case 'decide_review':
              writes.add(payload);
              return reply({...review, 'status': 'rejected'});
            case 'list_active_identity_links':
              expect(canLink, isTrue);
              expect(payload['patient_id'], 'first');
              return reply({
                'items': [
                  {
                    'edge_id': 'edge',
                    'edge_revision': 'edge-v1',
                    'parties': people,
                  },
                ],
              });
            case 'open_review':
              writes.add(payload);
              return reply({'review_id': 'ending-review'});
            default:
              throw StateError(operation);
          }
        }, canReviewIdentity: canLink);
        await tap(tester, 'Duplicate retirement reviews');
        await tap(tester, 'Compare records');
        expect(find.text('Synthetic Rowan'), findsOneWidget);
        expect(find.text('Synthetic Arden'), findsOneWidget);
        expect(find.text('Birth date 1974-02-05'), findsOneWidget);
        expect(find.text('Birth date 1991-10-12'), findsOneWidget);
        await tap(tester, 'Decline retirement');
        expect(writes.single, {
          ...review,
          'practice_id': 'synthetic-practice',
          'review_revision': 'pending-version',
          'comparison': 'proof',
          'decision': 'reject',
        });
        expect(find.text('Approve retirement'), findsNothing);
        expect(find.text('Decline retirement'), findsNothing);
        expect(find.textContaining('Retirement declined.'), findsOneWidget);
        expect(find.textContaining('Retirement approved'), findsNothing);
        if (!canLink) {
          expect(find.text('Review active links'), findsNothing);
          return;
        }
        await tap(tester, 'Review active links');
        await tap(tester, 'Propose ending');
        await tap(tester, 'Ending reason');
        await tap(tester, 'Link was mistaken');
        await tester.enterText(
          find.byType(TextField).last,
          'verified-distinct',
        );
        await tester.pumpAndSettle();
        await tap(tester, 'Submit identity review');
        expect(writes, hasLength(2));
        expect(writes.last, {
          'kind': 'same_person_end',
          'practice_id': 'synthetic-practice',
          'proposed_action': {
            'edge_id': 'edge',
            'expected_revision': 'edge-v1',
            'reason_code': 'mistaken',
            'source_ref': 'verified-distinct',
          },
        });
        expect(find.text('Review ending-r submitted.'), findsOneWidget);
      },
    );
  }

  for (final reviewer in [false, true]) {
    testWidgets(
      'duplicate retirement uses current signing eligibility: $reviewer',
      (tester) async {
        final writes = <Record>[];
        var blocked = false;
        final comparison = {
          'review_id': 'synthetic-retirement',
          'kind': 'duplicate_retirement',
          'status': 'pending',
          'route': 'independent',
          'review_revision': 'review-version',
          'effective_on': '2026-01-04',
          'relationship_work_id': 'relationship-work',
          'duplicate': {
            ...parties[0],
            'patient_id': 'retiring-role',
            'revision': 'duplicate-version',
          },
          'staying': {
            ...parties[1],
            'patient_id': 'staying-role',
            'revision': 'staying-version',
          },
        };
        await openWorkspace(tester, (operation, payload) {
          switch (operation) {
            case 'list_duplicate_reviews':
              return reply({
                'items': [
                  {
                    'review_id': 'synthetic-retirement',
                    'kind': 'duplicate_retirement',
                  },
                ],
              });
            case 'read_review':
              expect(payload['kind'], 'duplicate_retirement');
              expect(payload['review_id'], 'synthetic-retirement');
              return reply({
                ...comparison,
                'can_decide': reviewer && !blocked,
                'stale_proposal': blocked,
                'blocker': blocked ? 'future_appointment' : null,
                'comparison': reviewer && !blocked ? 'current-proof' : null,
              });
            case 'retire_duplicate':
              writes.add(payload);
              blocked = true;
              return http.Response(
                jsonEncode({
                  'message': {
                    'code': 'future_appointment',
                    'work_id': 'competing-work',
                  },
                }),
                409,
              );
            default:
              throw StateError(operation);
          }
        });
        await tap(tester, 'Duplicate retirement reviews');
        await tap(tester, 'Compare records');
        expect(find.text('Record to retire'), findsOneWidget);
        expect(find.text('Record to keep'), findsOneWidget);
        expect(find.text('Synthetic Patient Identity'), findsOneWidget);
        expect(find.text('Synthetic Guarantor Identity'), findsOneWidget);
        expect(find.text('Effective date 2026-01-04'), findsOneWidget);
        if (!reviewer) {
          expect(find.text('Approve retirement'), findsNothing);
          expect(find.text('Decline retirement'), findsNothing);
          expect(writes, isEmpty);
          return;
        }
        final approve = find.widgetWithText(FilledButton, 'Approve retirement');
        expect(tester.widget<FilledButton>(approve).onPressed, isNull);
        await tap(
          tester,
          'I compared the records and confirmed which one stays',
        );
        await tap(tester, 'Approve retirement');
        expect(writes.single, {
          'practice_id': 'synthetic-practice',
          'review_id': 'synthetic-retirement',
          'review_revision': 'review-version',
          'duplicate_patient_id': 'retiring-role',
          'staying_patient_id': 'staying-role',
          'expected_duplicate_revision': 'duplicate-version',
          'expected_staying_revision': 'staying-version',
          'effective_on': '2026-01-04',
          'comparison': 'current-proof',
          'confirmed_comparison': true,
        });
        expect(find.textContaining('future appointment'), findsOneWidget);
        expect(find.textContaining('competing-work'), findsOneWidget);
        await tap(tester, 'Reload comparison');
        expect(find.text('Approve retirement'), findsNothing);
        expect(find.textContaining('future appointment'), findsOneWidget);
        expect(find.textContaining('Submit a new review'), findsNothing);
        expect(writes, hasLength(1));
      },
    );
  }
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

  for (final returnChargeWork in [false, true]) {
    testWidgets(
      'releases one verified pair with explicit charge handling: $returnChargeWork',
      (tester) async {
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
                'parties': [
                  parties.first,
                  {...parties.first, 'party_id': 'synthetic-party-b'},
                ],
                'review_revision': 'synthetic-split-revision',
                'comparison': 'synthetic-pair-proof',
                'charge_history_status': returnChargeWork
                    ? 'ready'
                    : 'unavailable',
                'can_decide': true,
                'affected_work': {
                  'contact_work': ['synthetic-contact-hold'],
                  'role_work': ['synthetic-role-hold'],
                  if (returnChargeWork)
                    'retirement_work': [
                      {
                        'review_id': 'synthetic-prior-retirement',
                        'retired_party_id': 'synthetic-party-b',
                        'effective_on': '2099-03-11',
                        'relationship_state': 'open',
                      },
                    ],
                  'charge_work': ['synthetic-charge-hold'],
                },
              });
            case 'decide_review':
              writes.add(payload);
              return reply({
                'status': 'resolved',
                'pair_state': 'released',
                'charge_state': returnChargeWork ? 'released' : 'held',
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
        expect(find.text('Charge reviews · 1'), findsOneWidget);
        if (returnChargeWork) {
          expect(
            find.textContaining('Charge history is available again'),
            findsOneWidget,
          );
          await tap(tester, 'Return the listed charge work to finalization');
          expect(find.text('Synthetic Patient Identity'), findsNWidgets(2));
          expect(find.text('Record 1'), findsOneWidget);
          expect(find.text('Record 2'), findsOneWidget);
          expect(
            find.textContaining('Record 2 · Retirement effective 2099-03-11'),
            findsOneWidget,
          );
          expect(find.textContaining('Patient record null'), findsNothing);
          for (final label in [
            'Release pair protections',
            'Keep pair protections',
          ]) {
            expect(
              tester
                  .widget<ButtonStyleButton>(
                    find.ancestor(
                      of: find.text(label),
                      matching: find.byWidgetPredicate(
                        (widget) => widget is ButtonStyleButton,
                      ),
                    ),
                  )
                  .onPressed,
              isNull,
            );
          }
          await tap(tester, 'Keep the retirement and recheck the relationship');
        } else {
          expect(
            find.textContaining('Charge history is unavailable'),
            findsOneWidget,
          );
          expect(
            find.text('Return the listed charge work to finalization'),
            findsNothing,
          );
        }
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
          if (returnChargeWork)
            'retirement_work': [
              {
                'review_id': 'synthetic-prior-retirement',
                'decision': 'preserve_and_recheck',
              },
            ],
          'charge_work': ['synthetic-charge-hold'],
          'charge_policy': returnChargeWork
              ? 'return_for_finalization'
              : 'retain',
        });
        expect(
          find.text(
            returnChargeWork
                ? 'Pair released. Listed charge work returned to finalization.'
                : 'Pair released. Charge protection remains held.',
          ),
          findsOneWidget,
        );
      },
    );
  }
}
