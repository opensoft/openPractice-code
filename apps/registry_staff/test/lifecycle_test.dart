import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:registry_staff/patients/record.dart';
import 'package:registry_staff/registry_api.dart';
import 'package:registry_staff/workspace.dart';

const practice = 'synthetic-practice';
const office = 'synthetic-office';
const patient = 'synthetic-patient';

RegistryApi testApi(
  FutureOr<http.Response> Function(String, Record, String?) respond,
) {
  return RegistryApi(
    MockClient((request) async {
      final payload = (jsonDecode(request.body) as Record)['request'] as Record;
      return respond(
        request.url.path.split('.').last,
        payload,
        request.headers['idempotency-key'],
      );
    }),
    'synthetic-csrf',
  );
}

http.Response ok(Record result) => http.Response(
  jsonEncode({
    'message': {'status': 'ok', 'result': result},
  }),
  200,
);

http.Response refused(String code, {int status = 409}) => http.Response(
  jsonEncode({
    'message': {'status': 'error', 'code': code},
  }),
  status,
);

Future<void> openPatient(
  WidgetTester tester,
  RegistryApi api, {
  bool settle = true,
}) async {
  await tester.pumpWidget(
    MaterialApp(
      home: PatientRecord(
        api: api,
        practiceId: practice,
        patientId: patient,
        onAccessLost: () {},
        onPatientChanged: (_) {},
      ),
    ),
  );
  if (settle) await tester.pumpAndSettle();
}

Future<void> openReviews(WidgetTester tester, RegistryApi api) async {
  await tester.pumpWidget(
    MaterialApp(
      home: RegistryWorkspace(api: api, goHome: () {}),
    ),
  );
  await tester.pumpAndSettle();
  await tap(tester, 'Patient lifecycle reviews');
  await tap(tester, 'Review removal');
}

Future<void> tap(WidgetTester tester, String label) async {
  final finder = find.text(label);
  expect(finder, findsOneWidget);
  await tester.ensureVisible(finder);
  await tester.tap(finder);
  await tester.pumpAndSettle();
}

Finder dateField(String label) => find.byWidgetPredicate(
  (widget) => widget is TextField && widget.decoration?.labelText == label,
);

Record patientRecord(bool active, List<String> actions) => {
  'patient_id': patient,
  'revision': active ? 'active-revision' : 'inactive-revision',
  'legal_name': {'single': 'Synthetic Lifecycle Patient'},
  'birth_date': '1990-01-01',
  'administrative_sex': 'unknown',
  'facts_as_of': '2025-02-17',
  'active': active,
  if (!active) 'deactivated_on': '2025-02-16',
  if (!active) 'deactivation_reason': 'no_longer_a_patient',
  'staff_actions': actions,
  'contacts': <String, dynamic>{},
  'coverages': [],
};

Record correctionRecord() => {
  ...patientRecord(true, ['ehr_correction']),
  'ehr_corrections': [
    {
      'work_id': 'item',
      'link_state': 'active',
      'comparison': 'ticket',
      'fields': ['birth_date'],
      'tier': 2,
      'source': 'intake_submission',
      'ehr_issuer': 'chart-test',
      'can_apply': true,
      'age_seconds': 120,
      'current': {'birth_date': '1990-01-01'},
      'proposed': {'birth_date': '1990-01-02'},
    },
  ],
};

const removalScope = {
  'removed': ['patient_role', 'patient_audit_values'],
  'retained': [
    {
      'category': 'shared_identity',
      'reason': 'retained_party_roles',
      'roles': ['guarantor'],
    },
    {
      'category': 'guarantor_account_and_contact',
      'reason': 'independent_guarantor_role',
    },
  ],
};

Record comparison(int version, {bool mayConfirm = true}) => {
  'review_id': 'review',
  'review_revision': 'review-revision',
  'status': 'pending',
  'route': 'independent',
  'patient_id': patient,
  'patient_revision': 'patient-revision',
  'reason_code': 'recorded_in_error',
  'eligible': true,
  'can_confirm_eligibility': mayConfirm,
  if (mayConfirm) 'comparison': 'comparison-$version',
  if (mayConfirm) 'removal_scope': removalScope,
};

http.Response queueResponse(String method) => switch (method) {
  'staff_contexts' => ok({
    'contexts': [
      {
        'practice_id': practice,
        'practice_label': 'Synthetic Practice',
        'office_id': office,
        'office_label': 'Synthetic Office',
        'can_search': false,
        'can_review_patient_lifecycle': true,
      },
    ],
  }),
  'list_patient_lifecycle_reviews' => ok({
    'items': [
      {
        'kind': 'hard_delete',
        'review_id': 'review',
        'status': 'pending',
        'route': 'independent',
      },
    ],
  }),
  _ => throw StateError('Unexpected request $method'),
};

http.Response patientSearch(
  String method, {
  bool scheduling = false,
  String? extraPermission,
}) {
  switch (method) {
    case 'staff_contexts':
      return ok({
        'contexts': [
          {
            'practice_id': practice,
            'practice_label': 'Synthetic Practice',
            'office_id': office,
            'office_label': 'Synthetic Office',
            'can_schedule': scheduling,
            if (extraPermission != null) extraPermission: true,
            'can_retire_duplicates': true,
            'can_read': true,
            'can_register': true,
            'can_review_identity': true,
            'can_review_patient_lifecycle': true,
          },
        ],
      });
    case 'search_candidates':
      return ok({
        'items': [
          {
            'patient_id': patient,
            'legal_name': {'single': 'Synthetic Patient'},
            'identity_selection_key': 'picked',
            'identity_selection': 'proof',
          },
        ],
        'match_check': 'stale-if-applied',
      });
    default:
      return queueResponse(method);
  }
}

Future<void> searchAndPick(WidgetTester tester, RegistryApi api) async {
  tester.view.physicalSize = const Size(1280, 1850);
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.resetPhysicalSize);
  addTearDown(tester.view.resetDevicePixelRatio);
  await tester.pumpWidget(
    MaterialApp(
      home: RegistryWorkspace(api: api, goHome: () {}),
    ),
  );
  await tester.pumpAndSettle();
  await tester.enterText(dateField('Legal first name'), 'Synthetic');
  await tester.enterText(dateField('Legal last name'), 'Patient');
  await tester.enterText(dateField('Birth date (YYYY-MM-DD)'), '1990-01-01');
  await tap(tester, 'Search patients');
  await tap(tester, 'Select patient');
}

Record savedVisit(Record payload) => {
  ...payload,
  'appointment_id': 'synthetic-visit',
  'visit_type': payload['visit_type'] ?? 'standard',
};

void main() {
  test('booking retry is scoped, immutable, and cleared at sign-out', () async {
    var sends = 0;
    final api = testApi((method, payload, key) {
      if (method == 'list_sessions')
        return refused('session_required', status: 401);
      sends++;
      throw http.ClientException('Lost response');
    });
    final request = <String, dynamic>{
      'practice_id': practice,
      'office_id': office,
      'patient_id': patient,
      'mode': 'in-person',
      'day': '2026-12-14',
      'time': '09:10',
      'location_id': 'room',
      'provider_id': 'p1',
    };
    await expectLater(
      api.bookSession(request),
      throwsA(isA<RegistryFailure>()),
    );
    request['time'] = '09:11';
    final held = api.pendingBooking(practice, office, patient)!;
    expect(held['time'], '09:10');
    expect(() => held['time'] = '09:12', throwsUnsupportedError);
    expect(api.pendingBooking('other', office, patient), isNull);
    expect(api.pendingBooking(practice, 'other', patient), isNull);
    expect(api.pendingBooking(practice, office, 'other'), isNull);
    await expectLater(
      api.bookSession(request),
      throwsA(isA<RegistryFailure>()),
    );
    expect(sends, 1);
    await expectLater(
      api.call('list_sessions', {}),
      throwsA(isA<RegistryFailure>()),
    );
    expect(api.pendingBooking(practice, office, patient), isNull);
    await expectLater(api.bookSession(held), throwsA(isA<RegistryFailure>()));
    expect(sends, 1);
  });

  test(
    'booking retry rejects a second submission in flight and releases a definitive refusal',
    () async {
      final result = Completer<http.Response>();
      final keys = <String?>[];
      final api = testApi((method, payload, key) {
        keys.add(key);
        if (keys.length == 1) return result.future;
        return ok(savedVisit(payload));
      });
      final request = <String, dynamic>{
        'practice_id': practice,
        'office_id': office,
        'patient_id': patient,
        'mode': 'in-person',
        'day': '2026-12-14',
        'time': '09:10',
        'location_id': 'room',
        'provider_id': 'p1',
      };
      final first = api.bookSession(request);
      final held = api.pendingBooking(practice, office, patient)!;
      await expectLater(api.bookSession(held), throwsA(isA<RegistryFailure>()));
      result.complete(refused('session_conflict'));
      await expectLater(first, throwsA(isA<RegistryFailure>()));
      expect(api.pendingBooking(practice, office, patient), isNull);
      await api.bookSession(request);
      expect(keys.length, 2);
      expect(keys[0], isNot(keys[1]));
    },
  );

  for (final (permission, label, operation, status, leaveEarly) in const [
    (
      'can_review_coverage',
      'Coverage reviews',
      'list_coverage_reviews',
      401,
      false,
    ),
    (
      'can_review_guarantor',
      'Guarantor reviews',
      'list_guarantor_reviews',
      403,
      false,
    ),
    (
      'can_acknowledge_review',
      'Accountant notices',
      'list_review_notices',
      401,
      true,
    ),
    (
      'can_acknowledge_owner_review',
      'Owner accountant notices',
      'list_review_notices',
      403,
      true,
    ),
    ('can_manage_owners', 'Practice owners', 'list_owner_links', 403, true),
    (
      'can_schedule',
      'Manage assisted living facilities',
      'list_alf_locations',
      401,
      true,
    ),
  ]) {
    testWidgets('HTTP $status clears the selected patient on $label', (
      tester,
    ) async {
      final response = Completer<http.Response>();
      var requests = 0;
      final api = testApi((method, _, _) {
        if (method == operation) {
          requests++;
          return response.future;
        }
        if (method == 'list_sessions')
          return ok({'locations': [], 'sessions': []});
        return patientSearch(
          method,
          scheduling: permission == 'can_schedule',
          extraPermission: permission == 'can_schedule' ? null : permission,
        );
      });
      await searchAndPick(tester, api);
      expect(find.text('Selected patient'), findsOneWidget);
      expect(find.text('Synthetic Patient'), findsWidgets);
      if (!leaveEarly) response.complete(http.Response('', status));
      await tester.tap(find.text(label));
      await tester.pump();
      expect(requests, 1);
      if (leaveEarly) {
        await tester.pump(const Duration(seconds: 1));
        await tester.pageBack();
        await tester.pumpAndSettle();
        await tap(tester, 'Patient lifecycle reviews');
        response.complete(http.Response('', status));
      }
      await tester.pumpAndSettle();
      expect(find.text('Return home to sign in'), findsOneWidget);
      expect(find.textContaining('access ended'), findsOneWidget);
      expect(find.text('Synthetic Patient'), findsNothing);
      expect(find.text('Open patient record'), findsNothing);
      expect(find.byType(TextField), findsNothing);
      expect(find.text(label), findsNothing);
      expect(find.text('Review removal'), findsNothing);
    });
  }

  testWidgets(
    'a wrapped telemedicine visit explains the flu hold after reload',
    (tester) async {
      final api = testApi((method, payload, _) {
        if (method != 'list_sessions')
          return patientSearch(method, scheduling: true);
        return ok({
          'locations': [
            {'location_id': 'room', 'label': 'Main office'},
          ],
          'providers': [
            {'provider_id': 'p1', 'label': 'Alex Example'},
          ],
          'sessions': [
            {
              'appointment_id': 'tele-visit',
              'patient_id': patient,
              'provider_id': 'p1',
              'location_id': 'room',
              'day': payload['day'],
              'time': '09:15',
              'mode': 'telemedicine',
              'stage': 'wrapped',
              'ready_for_billing': false,
              'billing_check_required': true,
              'billing_hold': 'flu_in_person_required',
            },
          ],
        });
      });
      await searchAndPick(tester, api);
      for (var attempt = 0; attempt < 2; attempt++) {
        if (attempt > 0) await tap(tester, 'Load sessions');
        expect(find.text('Wrapped up · Billing on hold'), findsOneWidget);
        expect(
          find.textContaining(
            RegExp(
              r'Flu test claims require an in-person visit.*09:15.*Alex Example',
              dotAll: true,
            ),
          ),
          findsOneWidget,
        );
        expect(find.text('Ready for billing'), findsNothing);
        expect(find.text('Prepare flu test claim'), findsNothing);
        expect(find.text('Review billing case'), findsNothing);
      }
    },
  );
  testWidgets(
    'unverified billing shows a neutral reason until review is available',
    (tester) async {
      var canReview = false;
      final api = testApi((method, payload, _) {
        if (method != 'list_sessions') {
          return patientSearch(method, scheduling: true);
        }
        return ok({
          'locations': [
            {'location_id': 'room', 'label': 'Main office'},
          ],
          'providers': [
            {'provider_id': 'p1', 'label': 'Alex Example'},
          ],
          'sessions': [
            {
              'appointment_id': 'held-visit',
              'patient_id': patient,
              'provider_id': 'p1',
              'location_id': 'room',
              'day': payload['day'],
              'time': '09:15',
              'mode': 'in-person',
              'stage': 'wrapped',
              'ready_for_billing': false,
              'billing_check_required': true,
              if (canReview) ...{
                'can_prepare_mock_billing': true,
                'billing_case_id': 'case-1',
              },
            },
          ],
        });
      });
      await searchAndPick(tester, api);
      final reason = find.textContaining(
        'Billing eligibility is unverified. Ask a billing reviewer to check this visit.',
      );
      for (var attempt = 0; attempt < 2; attempt++) {
        if (attempt > 0) await tap(tester, 'Load sessions');
        expect(find.text('Wrapped up · Billing on hold'), findsOneWidget);
        expect(reason, findsOneWidget);
        expect(find.text('Ready for billing'), findsNothing);
        expect(find.text('Prepare flu test claim'), findsNothing);
        expect(find.text('Review billing case'), findsNothing);
        expect(find.textContaining('Flu test claims'), findsNothing);
      }
      canReview = true;
      await tap(tester, 'Load sessions');
      expect(reason, findsNothing);
      expect(find.text('Review billing case'), findsOneWidget);
    },
  );
  for (final failure in [
    'lost',
    'outcome_indeterminate',
    'temporarily_unavailable',
    'unreadable',
    'empty',
    'wrong clinician',
  ]) {
    testWidgets(
      'booking retry preserves the original minute and key after $failure',
      (tester) async {
        final sends = <(Record, String?)>[];
        final api = testApi((method, payload, key) {
          if (method == 'list_sessions') {
            return ok({
              'locations': [
                {'location_id': 'room', 'label': 'Main office'},
              ],
              'providers': [
                {'provider_id': 'p1', 'label': 'Synthetic clinician'},
              ],
              'sessions': [],
            });
          }
          if (method != 'book_session')
            return patientSearch(method, scheduling: true);
          sends.add((payload, key));
          if (sends.length == 1) {
            if (failure == 'empty') return ok({});
            if (failure == 'wrong clinician')
              return ok({...savedVisit(payload), 'provider_id': 'p2'});
            if (failure == 'lost')
              throw http.ClientException('Synthetic lost reply');
            if (failure == 'unreadable')
              return http.Response('incomplete', 200);
            return refused(failure, status: 503);
          }
          return ok({
            ...savedVisit(payload),
            'time': '${payload["time"]}-07:00',
          });
        });
        await searchAndPick(tester, api);
        await tester.enterText(dateField('Start time (HH:MM)'), '09:10');
        await tap(tester, 'Book session');
        expect(sends.single.$2, matches(RegExp(r'^[0-9a-f]{24}$')));
        expect(find.text('Retry original booking'), findsOneWidget);
        expect(find.text('Book session'), findsNothing);
        await tester.enterText(dateField('Start time (HH:MM)'), '09:11');
        await tap(tester, 'Retry original booking');
        expect(sends.length, 2);
        expect(sends.last.$1, sends.first.$1);
        expect(sends.last.$1['time'], '09:10');
        expect(sends.last.$2, sends.first.$2);
        expect(find.text('Retry original booking'), findsNothing);
        await tester.enterText(dateField('Start time (HH:MM)'), '09:11');
        await tap(tester, 'Book session');
        expect(sends.length, 3);
        expect(sends.last.$1['time'], '09:11');
        expect(sends.last.$2, isNotNull);
        expect(sends.last.$2, isNot(sends.first.$2));
      },
    );
  }

  testWidgets('same-name clinicians retain the booked roster ID on retry', (
    tester,
  ) async {
    String? booked;
    final attempts = <String>[];
    final api = testApi((method, payload, _) {
      switch (method) {
        case 'list_sessions':
          return ok({
            'locations': [
              {'location_id': 'room', 'label': 'Main office'},
            ],
            'providers': [
              for (final id in ['p1', 'p2'])
                {'provider_id': id, 'label': 'Synthetic Clinician ($id)'},
            ],
            'sessions': [
              if (booked != null)
                {
                  'provider_id': booked,
                  'appointment_id': 'synthetic-visit',
                  'location_id': 'room',
                  'patient_id': patient,
                  'day': payload['day'],
                  'time': '09:10',
                  'mode': 'in-person',
                  'stage': 'scheduled',
                },
            ],
          });
        case 'book_session':
          expect(payload['practice_id'], practice);
          expect(payload['office_id'], office);
          expect(payload['time'], '09:10');
          final id = payload['provider_id'] as String;
          attempts.add(id);
          booked ??= id;
          return booked == id
              ? ok(savedVisit(payload))
              : refused('session_conflict');
        default:
          return patientSearch(method, scheduling: true);
      }
    });
    await searchAndPick(tester, api);
    await tester.enterText(dateField('Start time (HH:MM)'), '09:10');
    for (final id in ['p2', 'p2', 'p1']) {
      await tap(tester, 'Rendering provider');
      for (final choice in ['p1', 'p2']) {
        expect(find.text('Synthetic Clinician ($choice)'), findsWidgets);
      }
      await tester.tap(find.text('Synthetic Clinician ($id)').last);
      await tester.pumpAndSettle();
      await tap(tester, 'Book session');
      if (id == 'p1') {
        expect(find.textContaining('Review matching sessions'), findsOneWidget);
      }
      await tap(tester, 'Load sessions');
      expect(
        find.textContaining(
          RegExp(r'09:10.*Synthetic Clinician \(p2\)', dotAll: true),
        ),
        findsOneWidget,
      );
    }
    expect(attempts, ['p2', 'p2', 'p1']);
  });

  testWidgets('booking requires a current clinician and preserves old visits', (
    tester,
  ) async {
    var available = false;
    var departed = false;
    final submitted = <String>[];
    final api = testApi((method, payload, _) {
      switch (method) {
        case 'list_sessions':
          return ok({
            'locations': [
              {'location_id': 'room', 'label': 'Main office'},
            ],
            'providers': [
              if (available) ...[
                {'provider_id': 'p1', 'label': 'Alex Example'},
                if (!departed) {'provider_id': 'p2', 'label': 'Bri Example'},
              ],
            ],
            'sessions': [
              {
                if (submitted.isNotEmpty) 'provider_id': submitted.single,
                'appointment_id': 'old',
                'location_id': 'room',
                'patient_id': patient,
                'day': payload['day'],
                'time': '08:00',
                'mode': 'in-person',
                'stage': 'scheduled',
              },
            ],
          });
        case 'book_session':
          if (departed) return refused('not_found', status: 404);
          submitted.add(payload['provider_id'] as String);
          return ok(savedVisit(payload));
        default:
          return patientSearch(method, scheduling: true);
      }
    });
    await searchAndPick(tester, api);
    bool enabled() =>
        tester
            .widget<FilledButton>(
              find.widgetWithText(FilledButton, 'Book session'),
            )
            .onPressed !=
        null;
    expect(enabled(), isFalse);
    expect(find.textContaining('No active clinicians'), findsOneWidget);
    expect(find.textContaining('Provider not recorded'), findsOneWidget);
    available = true;
    await tap(tester, 'Load sessions');
    expect(enabled(), isFalse);
    await tap(tester, 'Rendering provider');
    await tester.tap(find.text('Bri Example').last);
    await tester.pumpAndSettle();
    expect(enabled(), isTrue);
    await tester.enterText(dateField('Start time (HH:MM)'), '12:00');
    await tap(tester, 'Book session');
    expect(submitted, ['p2']);
    expect(
      find.textContaining(RegExp(r'08:00.*Bri Example', dotAll: true)),
      findsOneWidget,
    );
    departed = true;
    await tap(tester, 'Book session');
    expect(enabled(), isFalse);
    expect(find.textContaining('Booking unavailable.'), findsOneWidget);
    expect(submitted, ['p2']);
    for (var attempt = 0; attempt < 2; attempt++) {
      await tap(tester, 'Load sessions');
      expect(enabled(), isFalse);
      expect(
        find.textContaining('Previously assigned clinician (p2)'),
        findsOneWidget,
      );
    }
    await tap(tester, 'Rendering provider');
    await tester.tap(find.text('Alex Example').last);
    await tester.pumpAndSettle();
    expect(enabled(), isTrue);
    expect(
      find.textContaining('Previously assigned clinician (p2)'),
      findsOneWidget,
    );
    available = false;
    await tap(tester, 'Load sessions');
    expect(enabled(), isFalse);
    expect(find.text('Bri Example'), findsNothing);
    expect(
      find.textContaining('Previously assigned clinician (p2)'),
      findsOneWidget,
    );
  });

  testWidgets('unreadable demand can be refreshed without stale counts', (
    tester,
  ) async {
    final replies = <Record>[
      {},
      {
        'locations': [
          {
            'label': 'Office',
            'demand': [{}],
            'half_hour_demand': [],
          },
        ],
      },
      {'locations': []},
    ];
    final api = testApi((method, payload, _) {
      if (method == 'session_demand') return ok(replies.removeAt(0));
      return patientSearch(method, scheduling: true);
    });
    await tester.pumpWidget(
      MaterialApp(
        home: RegistryWorkspace(api: api, goHome: () {}),
      ),
    );
    await tester.pumpAndSettle();
    await tap(tester, 'Staffing demand');
    for (var attempt = 0; attempt < 2; attempt++) {
      expect(
        find.textContaining('Could not read staffing demand'),
        findsOneWidget,
      );
      expect(tester.takeException(), isNull);
      await tap(tester, 'Refresh demand');
    }
    expect(
      find.text('No staffing requirements for this date.'),
      findsOneWidget,
    );
  });

  testWidgets('a demand denial after Back still closes the workspace', (
    tester,
  ) async {
    final pending = Completer<http.Response>();
    final api = testApi((method, payload, _) {
      if (method == 'session_demand') return pending.future;
      if (method == 'list_sessions')
        return ok({'locations': [], 'sessions': []});
      return patientSearch(method, scheduling: true);
    });
    await searchAndPick(tester, api);
    await tester.tap(find.text('Staffing demand'));
    await tester.pump();
    await tester.pump(const Duration(seconds: 1));
    await tester.pageBack();
    await tester.pumpAndSettle();
    expect(find.text('Open patient record'), findsOneWidget);
    pending.complete(refused('permission_denied', status: 403));
    await tester.pumpAndSettle();
    expect(find.text('Return home to sign in'), findsOneWidget);
    expect(find.text('Open patient record'), findsNothing);
    expect(tester.takeException(), isNull);
  });

  testWidgets('a delayed coverage check keeps the selected location in view', (
    tester,
  ) async {
    const requirement = {
      'role': 'RN',
      'qualification': 'procedure-qualified',
      'headcount': 1,
      'starts_at': '2026-12-14T09:10-07:00',
      'ends_at': '2026-12-14T09:20-07:00',
      'staff_minutes': 10,
    };
    final response = {
      'locations': [
        for (final id in ['Clinic', 'Residence'])
          {
            'label': id,
            'location': id,
            'demand': [requirement],
            'half_hour_demand': [
              {...requirement, 'peak_headcount': 1},
            ],
          },
      ],
    };
    final delayed = Completer<http.Response>();
    final api = testApi((method, payload, _) {
      if (method != 'session_demand')
        return patientSearch(method, scheduling: true);
      if (payload['coverage_location'] == null) return ok(response);
      if (payload['coverage_location'] == 'Residence') return delayed.future;
      expect(payload['coverage_location'], 'Clinic');
      return ok({
        'locations': [
          {
            'location': 'Residence',
            'label': 'Residence',
            'demand': [requirement],
            'half_hour_demand': [],
            'coverage': {
              'published': [],
              'revised': [],
              'approved': [],
              'unresolved_attendance_exceptions': 0,
            },
          },
        ],
      });
    });
    await tester.pumpWidget(
      MaterialApp(
        home: RegistryWorkspace(api: api, goHome: () {}),
      ),
    );
    await tester.pumpAndSettle();
    await tap(tester, 'Staffing demand');
    final check = find.text('Check openHR coverage').last;
    await tester.ensureVisible(check);
    await tester.pumpAndSettle();
    await tester.tap(check);
    await tester.pump();
    expect(find.text('Residence').hitTestable(), findsOneWidget);
    expect(find.textContaining('1 needed'), findsNWidgets(2));
    expect(find.text('Checking openHR…'), findsOneWidget);
    delayed.complete(ok(response));
    await tester.pumpAndSettle();
    expect(find.text('Residence').hitTestable(), findsOneWidget);
    expect(find.textContaining('Coverage unknown'), findsOneWidget);
    final clinic = find.text('Check openHR coverage').first;
    await tester.ensureVisible(clinic);
    await tester.pumpAndSettle();
    await tester.tap(clinic);
    await tester.pumpAndSettle();
    expect(find.textContaining('Coverage unknown'), findsNothing);
    expect(find.text('No shortfall.'), findsNothing);
    expect(
      find.textContaining('Could not read staffing demand'),
      findsOneWidget,
    );
    await tester.drag(find.byType(ListView).last, const Offset(0, 550));
    await tester.pumpAndSettle();
    await tap(tester, 'Refresh demand');
    expect(find.textContaining('Could not read staffing demand'), findsNothing);
  });

  testWidgets('coverage reflects only the selected site and clears on outage', (
    tester,
  ) async {
    const requirement = {
      'role': 'RN',
      'qualification': 'procedure-qualified',
      'headcount': 2,
      'starts_at': '2026-12-14T09:10-07:00',
      'ends_at': '2026-12-14T09:20-07:00',
      'staff_minutes': 20,
    };
    final gap = {
      ...requirement,
      'headcount': 1,
      'staff_minutes': 10,
      'affected_visits': 2,
      'affected_appointments': [
        for (final ref in ['AAAA-1234-5678-EEEE', 'BBBB-1234-5678-FFFF'])
          {'visit_ref': ref, 'day': '2026-12-14', 'time': '09:10'},
      ],
    };
    final late = {
      ...gap,
      'staff_minutes': 2,
      'ends_at': '2026-12-14T09:12-07:00',
    };
    final pending = {
      'published': [],
      'revised': [gap],
      'approved': null,
      'unresolved_attendance_exceptions': null,
    };
    final responses = [
      null,
      pending,
      {
        ...pending,
        'revised': [],
        'approved': [late],
        'unresolved_attendance_exceptions': 1,
      },
      null,
      {...pending, 'revised': null},
      {
        ...pending,
        'revised': [Map.of(gap)..remove('affected_appointments')],
      },
      {
        ...pending,
        'revised': [
          {...gap, 'affected_visits': 1},
        ],
      },
    ];
    final api = testApi((method, payload, _) {
      if (method == 'staff_contexts') {
        return ok({
          'contexts': [
            {
              'practice_id': practice,
              'practice_label': 'Synthetic Practice',
              'office_id': office,
              'office_label': 'Synthetic Office',
              'can_search': false,
              'can_schedule': true,
            },
          ],
        });
      }
      expect(method, 'session_demand');
      expect(
        payload['coverage_location'],
        responses.length == 7 ? null : 'clinic',
      );
      return ok({
        'locations': [
          {
            'label': 'Main office',
            'location': 'clinic',
            'demand': [requirement],
            'half_hour_demand': [
              {...requirement, 'peak_headcount': 2},
            ],
            'coverage': responses.removeAt(0),
          },
        ],
      });
    });
    await tester.pumpWidget(
      MaterialApp(
        home: RegistryWorkspace(api: api, goHome: () {}),
      ),
    );
    await tester.pumpAndSettle();
    await tap(tester, 'Staffing demand');
    expect(find.text('No shortfall.'), findsNothing);
    await tap(tester, 'Check openHR coverage');
    expect(find.textContaining('09:10–09:20 · 1 short'), findsOneWidget);
    for (final ref in ['AAAA-1234-5678-EEEE', 'BBBB-1234-5678-FFFF']) {
      expect(find.text('Visit $ref · 2026-12-14 at 09:10'), findsOneWidget);
    }
    expect(find.textContaining('Awaiting approved attendance'), findsOneWidget);
    await tap(tester, 'Check openHR coverage');
    expect(find.textContaining('09:10–09:12 · 1 short'), findsOneWidget);
    expect(
      find.textContaining('2 staff-min · 2 visits affected'),
      findsOneWidget,
    );
    expect(
      find.textContaining(
        'Unresolved attendance exceptions: 1 across the full rosters checked',
      ),
      findsOneWidget,
    );
    expect(find.text('No shortfall.'), findsNWidgets(2));
    expect(find.textContaining('Visit AAAA-1234-5678-EEEE'), findsOneWidget);
    await tap(tester, 'Check openHR coverage');
    expect(find.textContaining('Visit AAAA-1234-5678-EEEE'), findsNothing);
    expect(find.textContaining('Coverage unknown'), findsOneWidget);
    expect(find.textContaining('2 needed'), findsOneWidget);
    expect(find.text('No shortfall.'), findsNothing);
    await tap(tester, 'Check openHR coverage');
    expect(
      find.textContaining('Could not read staffing demand'),
      findsOneWidget,
    );
    expect(find.text('No shortfall.'), findsNothing);
    await tap(tester, 'Check openHR coverage');
    expect(find.text('Visit references unavailable.'), findsOneWidget);
    expect(find.textContaining('2 visits affected'), findsOneWidget);
    await tap(tester, 'Check openHR coverage');
    expect(
      find.textContaining('Could not read staffing demand'),
      findsOneWidget,
    );
    expect(find.textContaining('Visit AAAA-1234-5678-EEEE'), findsNothing);
    expect(tester.takeException(), isNull);
  });

  testWidgets('scoped procedure booking and office staffing demand', (
    tester,
  ) async {
    var booked = false;
    final api = testApi((method, payload, _) {
      switch (method) {
        case 'list_sessions':
          return ok({
            'providers': [
              {'provider_id': 'clinician-a', 'label': 'Alex Example'},
            ],
            'locations': [
              {'location_id': 'room', 'label': 'Main office'},
            ],
            'sessions': [
              if (booked)
                {
                  'location_id': 'room',
                  'provider_id': 'clinician-a',
                  'patient_id': patient,
                  'day': payload['day'],
                  'time': '09:10',
                  'mode': 'in-person',
                  'stage': 'scheduled',
                  'visit_type': 'procedure-rn-10',
                  'visit_ref': 'AAAA-1234-5678-EEEE',
                },
            ],
          });
        case 'book_session':
          expect(payload['provider_id'], 'clinician-a');
          expect(payload['visit_type'], 'procedure-rn-10');
          expect(payload['time'], '09:10');
          expect(payload['patient_id'], patient);
          booked = true;
          return ok(savedVisit(payload));
        case 'session_demand':
          expect(payload, {
            'office_id': office,
            'practice_id': practice,
            'day': '2026-12-14',
          });
          const requirement = {
            'role': 'RN',
            'qualification': 'procedure-qualified',
            'staff_minutes': 20.0,
          };
          return ok({
            'locations': [
              {
                'label': 'Main office',
                'demand': [
                  {
                    ...requirement,
                    'headcount': 2,
                    'starts_at': '2026-12-14T09:10-07:00',
                    'ends_at': '2026-12-14T09:20-07:00',
                  },
                ],
                'half_hour_demand': [
                  {
                    ...requirement,
                    'peak_headcount': 2,
                    'starts_at': '2026-12-14T09:00-07:00',
                    'ends_at': '2026-12-14T09:30-07:00',
                  },
                ],
              },
            ],
          });
        default:
          return patientSearch(method, scheduling: true);
      }
    });
    await searchAndPick(tester, api);
    await tester.enterText(
      dateField('Session date (YYYY-MM-DD)'),
      '2026-12-14',
    );
    await tap(tester, 'Load sessions');
    await tap(tester, 'Procedure with a qualified RN (10 minutes)');
    await tester.enterText(dateField('Start time (HH:MM)'), '09:10');
    await tap(tester, 'Book session');
    expect(booked, isTrue);
    expect(find.textContaining('RN procedure'), findsOneWidget);
    expect(find.textContaining('Visit AAAA-1234-5678-EEEE'), findsOneWidget);
    await tap(tester, 'Staffing demand');
    expect(
      find.text(
        '09:10–09:20 · 2 needed · RN (procedure-qualified) · 20 staff-min',
      ),
      findsOneWidget,
    );
    expect(find.textContaining('09:00–09:30 · Peak 2'), findsOneWidget);
    await tester.enterText(
      dateField('Staffing date (YYYY-MM-DD)'),
      '2026-12-15',
    );
    await tester.pumpAndSettle();
    expect(find.textContaining('20 staff-min'), findsNothing);
  });

  for (final duringRead in [true, false]) {
    testWidgets(
      'retirement dialog handles Back during ${duringRead ? "read" : "submit"}',
      (tester) async {
        final pending = Completer<http.Response>();
        var reads = 0;
        var writes = 0;
        final api = testApi((method, _, _) {
          if (method == 'read_patient') {
            if (++reads > 1)
              return duringRead
                  ? pending.future
                  : ok({'patient_id': 'keep', 'revision': 'v2'});
            return ok({
              ...patientRecord(true, ['propose_duplicate_retirement']),
              'identity_group': {
                'members': [
                  {
                    'role_kind': 'patient',
                    'active': true,
                    'patient_id': 'keep',
                    'legal_name': {'single': 'Synthetic Kept'},
                  },
                ],
              },
            });
          }
          if (method == 'open_review') {
            writes++;
            return pending.future;
          }
          return patientSearch(method);
        });
        await searchAndPick(tester, api);
        await tap(tester, 'Open patient record');
        // The record's progress indicator keeps animating under the dialog.
        Future<void> advanceDialog() async {
          await tester.pump();
          await tester.pump(const Duration(seconds: 1));
        }

        await tester.tap(find.text('Propose duplicate retirement'));
        await advanceDialog();
        await tester.tap(find.text('Record to keep'));
        await advanceDialog();
        await tester.tap(find.textContaining('Synthetic Kept').last);
        await advanceDialog();
        await tester.enterText(
          dateField('Effective date (YYYY-MM-DD)'),
          '2026-01-03',
        );
        await advanceDialog();
        await tester.tap(find.text('Submit retirement review'));
        await tester.pump();
        expect(reads, 2);
        await tester.binding.handlePopRoute();
        if (duringRead) {
          pending.complete(ok({'patient_id': 'keep', 'revision': 'v2'}));
        } else {
          await tester.pumpAndSettle();
          await tester.pageBack();
          await tester.pumpAndSettle();
          await tap(tester, 'Patient lifecycle reviews');
          pending.complete(refused('permission_denied', status: 403));
        }
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);
        expect(writes, duringRead ? 0 : 1);
        if (duringRead) {
          expect(find.text('Propose duplicate retirement'), findsOneWidget);
          expect(find.text('Submit retirement review'), findsNothing);
        } else {
          expect(find.text('Return home to sign in'), findsOneWidget);
          expect(find.text('Review removal'), findsNothing);
        }
      },
    );
  }

  testWidgets(
    'late review denial during booking does not reload a cleared office',
    (tester) async {
      final review = Completer<http.Response>();
      final booking = Completer<http.Response>();
      var loads = 0;
      var bookings = 0;
      final api = testApi((method, _, _) {
        switch (method) {
          case 'list_identity_reviews':
            return review.future;
          case 'list_sessions':
            loads++;
            return ok({
              'providers': [
                {'provider_id': 'clinician-a', 'label': 'Alex Example'},
              ],
              'locations': [
                {'location_id': 'room', 'label': 'Synthetic Room'},
              ],
              'sessions': [],
            });
          case 'book_session':
            bookings++;
            return booking.future;
          default:
            return patientSearch(method, scheduling: true);
        }
      });
      await searchAndPick(tester, api);
      await tester.tap(find.text('Identity reviews'));
      await tester.pump();
      await tester.pump(const Duration(seconds: 1));
      await tester.pageBack();
      await tester.pumpAndSettle();
      await tester.enterText(dateField('Start time (HH:MM)'), '09:10');
      await tester.tap(find.text('Book session'));
      await tester.pump();
      expect(bookings, 1);
      review.complete(refused('permission_denied', status: 403));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 100));
      expect(find.textContaining('timed out'), findsNothing);
      expect(find.text('Return home to sign in'), findsOneWidget);
      booking.complete(ok({}));
      await tester.pumpAndSettle();
      expect(tester.takeException(), isNull);
      expect(find.text('Return home to sign in'), findsOneWidget);
      expect(find.text('Open patient record'), findsNothing);
      expect(loads, 1);
    },
  );

  for (final removing in [true, false]) {
    testWidgets(
      'pending ${removing ? "removal" : "lifecycle approval"} clears the patient before Back',
      (tester) async {
        final pending = Completer<http.Response>();
        var writes = 0;
        final api = testApi((method, _, _) {
          if (method == (removing ? 'hard_delete_patient' : 'decide_review')) {
            writes++;
            return pending.future;
          }
          if (method == 'list_patient_lifecycle_reviews' && !removing) {
            return ok({
              'items': [
                {
                  'kind': 'patient_lifecycle',
                  'review_id': 'review',
                  'status': 'pending',
                  'route': 'independent',
                },
              ],
            });
          }
          if (method == 'read_review')
            return ok({
              ...comparison(1),
              'can_decide': true,
              'proposed_action': {
                'operation': 'deactivate_patient',
                'effective_on': '2026-01-01',
                'reason_code': 'left_practice',
              },
            });
          return patientSearch(method);
        });
        await searchAndPick(tester, api);
        await tap(tester, 'Patient lifecycle reviews');
        await tap(
          tester,
          removing ? 'Review removal' : 'Review lifecycle change',
        );
        if (removing)
          await tap(tester, 'I reviewed the removal and retained records');
        final commit = find.text(
          removing ? 'Remove patient role' : 'Approve lifecycle change',
        );
        await tester.ensureVisible(commit);
        await tester.tap(commit);
        await tester.pump();
        expect(writes, 1);
        await tester.pageBack();
        await tester.pumpAndSettle();
        expect(find.text('Open patient record'), findsNothing);
        expect(find.text('Register a different patient'), findsNothing);
        pending.complete(ok({}));
        await tester.pumpAndSettle();
        expect(find.text('Synthetic Patient'), findsNothing);
      },
    );
  }

  testWidgets(
    'approving retirement retires the selected duplicate before Back',
    (tester) async {
      final pending = Completer<http.Response>();
      var writes = 0;
      const item = {'kind': 'duplicate_retirement', 'review_id': 'review'};
      final api = testApi((method, request, _) {
        switch (method) {
          case 'list_sessions':
            return ok({
              'providers': [
                {'provider_id': 'clinician-a', 'label': 'Alex Example'},
              ],
              'locations': [
                {'location_id': 'room', 'label': 'Synthetic Room'},
              ],
              'sessions': [],
            });
          case 'list_duplicate_reviews':
            return ok({
              'items': [item],
            });
          case 'read_review':
            return ok({
              ...item,
              'can_decide': true,
              'comparison': 'compare',
              'review_revision': 'r1',
              'effective_on': DateTime.now().toIso8601String().split('T').first,
              'duplicate': {
                'patient_id': patient,
                'revision': 'p1',
                'legal_name': {'single': 'Synthetic Patient'},
              },
              'staying': {
                'patient_id': 'keep',
                'revision': 'p2',
                'legal_name': {'single': 'Synthetic Kept'},
              },
            });
          case 'retire_duplicate':
            expect(request['duplicate_patient_id'], patient);
            writes++;
            return pending.future;
          default:
            return patientSearch(method, scheduling: true);
        }
      });
      await searchAndPick(tester, api);
      await tap(tester, 'Select patient for review');
      expect(find.text('Book session'), findsOneWidget);
      expect(find.text('Register a different patient'), findsOneWidget);
      await tap(tester, 'Duplicate retirement reviews');
      await tap(tester, 'Compare records');
      await tap(tester, 'I compared the records and confirmed which one stays');
      await tester.tap(find.text('Approve retirement'));
      await tester.pump();
      expect(writes, 1);
      for (var i = 0; i < 2; i++) {
        await tester.pageBack();
        await tester.pumpAndSettle();
      }
      void checkCleared() {
        expect(find.text('Book session'), findsNothing);
        expect(find.text('Register a different patient'), findsNothing);
        expect(find.text('Remove selection'), findsNothing);
        expect(find.text('Open patient record'), findsNothing);
      }

      checkCleared();
      pending.complete(ok({'status': 'approved'}));
      await tester.pumpAndSettle();
      checkCleared();
    },
  );

  testWidgets('a denial during the exit animation closes the replacement', (
    tester,
  ) async {
    final pending = Completer<http.Response>();
    final api = testApi((method, _, _) {
      if (method == 'read_patient') return pending.future;
      return patientSearch(method);
    });
    await searchAndPick(tester, api);
    await tester.tap(find.text('Open patient record'));
    await tester.pump();
    await tester.pump(const Duration(seconds: 1));
    await tester.binding.handlePopRoute();
    final navigator = tester.state<NavigatorState>(
      find.byType(Navigator).first,
    );
    navigator.push(
      MaterialPageRoute<void>(
        builder: (_) => const Scaffold(body: Text('Synthetic replacement')),
      ),
    );
    await tester.pump();
    pending.complete(refused('permission_denied', status: 403));
    await tester.pumpAndSettle();
    expect(find.text('Synthetic replacement'), findsNothing);
    expect(find.text('Return home to sign in'), findsOneWidget);
  });

  for (final expired in [false, true]) {
    testWidgets(
      'lifecycle queue denial closes its replacement after timeout $expired',
      (tester) async {
        final pending = Completer<http.Response>();
        var loads = 0;
        final api = testApi((method, _, _) {
          if (method == 'list_patient_lifecycle_reviews' && ++loads == 1)
            return pending.future;
          return queueResponse(method);
        });
        await tester.pumpWidget(
          MaterialApp(
            home: RegistryWorkspace(api: api, goHome: () {}),
          ),
        );
        await tester.pumpAndSettle();
        await tester.tap(find.text('Patient lifecycle reviews'));
        await tester.pump();
        await tester.pump(const Duration(seconds: 1));
        expect(loads, 1);
        if (expired) {
          await tester.pump(const Duration(seconds: 21));
          await tester.pumpAndSettle();
          expect(find.textContaining('timed out'), findsOneWidget);
        }
        await tester.pageBack();
        await tester.pumpAndSettle();
        await tap(tester, 'Patient lifecycle reviews');
        expect(find.text('Review removal'), findsOneWidget);
        pending.complete(refused('permission_denied', status: 401));
        await tester.pumpAndSettle();
        expect(find.text('Return home to sign in'), findsOneWidget);
        expect(find.text('Review removal'), findsNothing);
        await expectLater(
          api.call('list_patient_lifecycle_reviews', {}),
          throwsA(
            isA<RegistryFailure>().having(
              (failure) => failure.accessLost,
              'access lost',
              true,
            ),
          ),
        );
        expect(loads, 2);
      },
    );
  }

  for (final apply in [true, false]) {
    final decision = apply ? 'applied' : 'declined';
    testWidgets('retry the $decision correction after a lost checkpoint', (
      tester,
    ) async {
      final keys = <String?>[];
      final requests = <Record>[];
      final api = testApi((method, payload, key) {
        if (method == 'read_patient') {
          // The committed decision has already left the pending queue.
          return ok(
            requests.isEmpty ? correctionRecord() : patientRecord(true, []),
          );
        }
        expect(method, 'decide_ehr_correction');
        keys.add(key);
        requests.add(payload);
        if (requests.length == 1) {
          return refused('outcome_indeterminate', status: 503);
        }
        return ok({'outcome': decision});
      });
      await openPatient(tester, api);
      if (apply) {
        await tap(tester, 'Apply correction');
      } else {
        await tap(tester, 'Decline');
        await tap(tester, 'Reason for declining');
        await tester.tap(find.text('Insufficient evidence').last);
        await tester.pumpAndSettle();
      }
      await tap(tester, apply ? 'Confirm update' : 'Confirm decline');
      expect(find.textContaining('pending verification'), findsOneWidget);
      expect(find.text('Decline'), findsNothing);
      expect(find.text('Apply correction'), findsNothing);
      await tap(tester, 'Reload patient record');
      expect(keys, hasLength(1));
      await tester.tap(find.text('Retry original decision'));
      await tester.pumpAndSettle();
      expect(requests, hasLength(2));
      expect(keys.first, isNotNull);
      expect(keys.first, isNotEmpty);
      expect(keys.last, keys.first);
      expect(requests.first['outcome'], decision);
      expect(requests.last, requests.first);
      expect(find.text('Retry original decision'), findsNothing);
      expect(find.textContaining('Correction $decision.'), findsOneWidget);
    });
  }

  for (final reply in ['early failure', 'late failure', 'late success']) {
    testWidgets('correction survives Back with $reply', (tester) async {
      final pending = Completer<http.Response>();
      final writes = <Record>[];
      final keys = <String?>[];
      final api = testApi((method, payload, key) {
        if (method == 'read_patient') {
          return ok(
            !pending.isCompleted
                ? correctionRecord()
                : patientRecord(true, ['deactivate']),
          );
        }
        expect(method, 'decide_ehr_correction');
        writes.add(payload);
        keys.add(key);
        if (writes.length == 1) return pending.future;
        return ok({'outcome': 'declined'});
      });
      await openPatient(tester, api);
      await tap(tester, 'Decline');
      await tap(tester, 'Reason for declining');
      await tester.tap(find.text('Insufficient evidence').last);
      await tester.pumpAndSettle();
      await tester.tap(find.text('Confirm decline'));
      await tester.pump();
      await tester.pump(const Duration(seconds: 1));
      expect(keys, hasLength(1));
      await tester.pumpWidget(const SizedBox.shrink());
      final failure = refused('outcome_indeterminate', status: 503);
      if (reply == 'early failure') {
        pending.complete(failure);
        await tester.pumpAndSettle();
        await openPatient(tester, api);
      } else {
        await openPatient(tester, api, settle: false);
        await tester.pump(const Duration(milliseconds: 100));
        expect(find.text('Retry original decision'), findsNothing);
        expect(find.text('Decline'), findsNothing);
        expect(find.byType(LinearProgressIndicator), findsOneWidget);
        pending.complete(
          reply == 'late success' ? ok({'outcome': 'declined'}) : failure,
        );
        await tester.pumpAndSettle();
        if (reply == 'late success') {
          expect(writes, hasLength(1));
          expect(find.text('Retry original decision'), findsNothing);
          await tap(tester, 'Deactivate patient');
          expect(find.text('Confirm deactivation'), findsOneWidget);
          return;
        }
      }
      await tester.tap(find.text('Retry original decision'));
      await tester.pumpAndSettle();
      expect(writes, hasLength(2));
      expect(keys.first, isNotEmpty);
      expect(keys.last, keys.first);
      expect(writes.last, writes.first);
      expect(find.textContaining('Correction declined.'), findsOneWidget);
      expect(find.text('Retry original decision'), findsNothing);
    });
  }

  test(
    'a correction retry is scoped to the patient and ends on access loss',
    () async {
      final api = testApi((method, payload, _) {
        return method == 'decide_ehr_correction'
            ? refused('outcome_indeterminate', status: 503)
            : refused('permission_denied', status: 403);
      });
      final command = (
        operation: EhrOperation.correction,
        request: <String, dynamic>{
          'practice_id': practice,
          'patient_id': patient,
          'work_id': 'item',
          'comparison': 'ticket',
          'outcome': 'applied',
        },
        key: newRequestKey(),
      );
      await expectLater(
        api.sendEhrDecision(command),
        throwsA(isA<RegistryFailure>()),
      );
      expect(api.pendingEhrDecision(practice, patient), command);
      expect(api.pendingEhrDecision('another', patient), isNull);
      expect(api.pendingEhrDecision(practice, 'another'), isNull);
      await expectLater(
        api.call('read_patient', {}),
        throwsA(isA<RegistryFailure>()),
      );
      expect(api.pendingEhrDecision(practice, patient), isNull);
    },
  );

  for (final route in ['patient', 'lifecycle', 'decline']) {
    testWidgets(
      'correction via $route handles the previous match before Back',
      (tester) async {
        final pending = Completer<http.Response>();
        final applying = route != 'decline';
        final fromReview = route == 'lifecycle';
        var writes = 0;
        final api = testApi((method, payload, _) {
          switch (method) {
            case 'read_review':
              return ok({...comparison(1), 'blocker': 'linked_activity'});
            case 'read_patient':
              return ok(correctionRecord());
            case 'decide_ehr_correction':
              expect(payload['outcome'], applying ? 'applied' : 'declined');
              writes++;
              return pending.future;
            default:
              return patientSearch(method);
          }
        });
        await searchAndPick(tester, api);
        expect(find.text('Register a different patient'), findsOneWidget);
        await tap(tester, 'Select patient for review');
        if (fromReview) {
          await tap(tester, 'Patient lifecycle reviews');
          await tap(tester, 'Review removal');
        }
        await tap(tester, 'Open patient record');
        if (applying) {
          await tap(tester, 'Apply correction');
        } else {
          await tap(tester, 'Decline');
          await tap(tester, 'Reason for declining');
          await tester.tap(find.text('Insufficient evidence').last);
          await tester.pumpAndSettle();
        }
        await tester.tap(
          find.text(applying ? 'Confirm update' : 'Confirm decline'),
        );
        await tester.pump();
        await tester.pump(const Duration(seconds: 1));
        expect(writes, 1);
        await tester.pageBack();
        await tester.pumpAndSettle();
        if (fromReview) {
          await tester.pageBack();
          await tester.pumpAndSettle();
        }
        void checkMatch() {
          final visible = applying ? findsNothing : findsOneWidget;
          expect(find.text('Register a different patient'), visible);
          expect(find.text('Remove selection'), visible);
          expect(find.text('Open patient record'), visible);
          if (applying) expect(find.text('Synthetic Patient'), findsNothing);
        }

        checkMatch();
        pending.complete(ok({'outcome': applying ? 'applied' : 'declined'}));
        await tester.pumpAndSettle();
        checkMatch();
      },
    );
  }

  testWidgets(
    'late record denial reaches the workspace after leaving reviews',
    (tester) async {
      final read = Completer<http.Response>();
      final api = RegistryApi(
        MockClient((request) async {
          final method = request.url.path.split('.').last;
          if (method == 'read_patient') return read.future;
          if (method == 'read_review') {
            return ok({...comparison(1), 'blocker': 'linked_activity'});
          }
          return queueResponse(method);
        }),
        'synthetic-csrf',
      );
      await openReviews(tester, api);
      await tester.ensureVisible(find.text('Open patient record'));
      await tester.tap(find.text('Open patient record'));
      await tester.pump();
      await tester.pump(const Duration(seconds: 1));
      expect(find.text('Patient record'), findsOneWidget);
      await tester.pageBack();
      await tester.pumpAndSettle();
      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(find.text('Patient lifecycle reviews'), findsOneWidget);
      read.complete(refused('permission_denied', status: 403));
      await tester.pumpAndSettle();
      expect(find.text('Return home to sign in'), findsOneWidget);
      expect(find.text('Patient lifecycle reviews'), findsNothing);
    },
  );

  testWidgets('deactivates and reactivates the role on explicit dates', (
    tester,
  ) async {
    var active = true;
    final api = testApi((method, body, key) {
      if (method == 'read_patient') {
        return ok(
          patientRecord(active, [if (active) 'deactivate' else 'reactivate']),
        );
      }
      expect(key, isNotEmpty);
      expect(body, {
        'practice_id': practice,
        'patient_id': patient,
        'expected_revision': active ? 'active-revision' : 'inactive-revision',
        'effective_on': active ? '2025-02-16' : '2025-02-18',
        if (active) 'reason_code': 'no_longer_a_patient',
      });
      expect(method, active ? 'deactivate_patient' : 'reactivate_patient');
      active = !active;
      return ok({'active': active, 'review_work_ids': []});
    });
    await openPatient(tester, api);
    await tap(tester, 'Deactivate patient');
    await tester.enterText(
      dateField('Effective date (YYYY-MM-DD)'),
      '2025-02-16',
    );
    await tap(tester, 'Deactivation reason');
    await tap(tester, 'No longer a patient');
    await tap(tester, 'Confirm deactivation');
    expect(active, isFalse);
    expect(find.text('Inactive patient'), findsOneWidget);
    await tap(tester, 'Reactivate patient');
    await tester.enterText(
      dateField('Effective date (YYYY-MM-DD)'),
      '2025-02-18',
    );
    await tap(tester, 'Confirm reactivation');
    expect(active, isTrue);
    expect(find.text('Inactive patient'), findsNothing);
  });

  testWidgets('a linked-activity refusal offers dated deactivation', (
    tester,
  ) async {
    final api = testApi((method, body, key) {
      if (method == 'read_patient') {
        return ok(patientRecord(true, ['deactivate', 'propose_hard_delete']));
      }
      expect(method, 'open_review');
      expect(key, isNotEmpty);
      expect(body, {
        'practice_id': practice,
        'kind': 'hard_delete',
        'proposed_action': {
          'patient_id': patient,
          'expected_revision': 'active-revision',
          'reason_code': 'recorded_in_error',
        },
      });
      return refused('linked_activity');
    });
    await openPatient(tester, api);
    await tap(tester, 'Request hard-delete review');
    await tap(tester, 'Check removal eligibility');
    expect(
      find.text('Linked activity prevents hard deletion.'),
      findsOneWidget,
    );
    await tap(tester, 'Deactivate patient');
    expect(dateField('Effective date (YYYY-MM-DD)'), findsOneWidget);
  });

  testWidgets('a fresh scope must be seen and confirmed after a stale review', (
    tester,
  ) async {
    var reads = 0;
    var submissions = 0;
    String? retryKey;
    final api = testApi((method, body, key) {
      if (method == 'read_review') {
        return ok(comparison(++reads));
      }
      if (method == 'hard_delete_patient') {
        expect(key, isNotEmpty);
        expect(body, {
          'practice_id': practice,
          'review_id': 'review',
          'review_revision': 'review-revision',
          'patient_id': patient,
          'expected_revision': 'patient-revision',
          'reason_code': 'recorded_in_error',
          'comparison': 'comparison-$reads',
          'confirmed_scope': true,
        });
        if (++submissions == 1) return refused('stale_revision');
        if (submissions == 2) {
          retryKey = key;
          return refused('outcome_indeterminate', status: 503);
        }
        expect(key, retryKey);
        return ok({
          'patient_id': patient,
          'tombstone_id': 'audit-tombstone',
          'removal_scope': removalScope,
          'backup_copies': 'age_out_on_backup_schedule',
        });
      }
      return queueResponse(method);
    });
    await openReviews(tester, api);
    expect(find.text('Patient audit values'), findsOneWidget);
    expect(find.text('Guarantor account and contact'), findsOneWidget);
    final remove = find.widgetWithText(FilledButton, 'Remove patient role');
    expect(tester.widget<FilledButton>(remove).onPressed, isNull);
    await tap(tester, 'I reviewed the removal and retained records');
    await tap(tester, 'Remove patient role');
    expect(submissions, 1);
    expect(
      find.text('Removal scope changed. Review it again.'),
      findsOneWidget,
    );
    await tap(tester, 'Review removal');
    expect(reads, 2);
    expect(tester.widget<FilledButton>(remove).onPressed, isNull);
    await tap(tester, 'I reviewed the removal and retained records');
    await tap(tester, 'Remove patient role');
    expect(submissions, 2);
    expect(find.text('Patient role removed'), findsNothing);
    await tap(tester, 'Check removal result');
    expect(submissions, 3);
    expect(find.text('Patient role removed'), findsOneWidget);
    expect(find.text('Tombstone reference: audit-tombstone'), findsOneWidget);
    expect(find.text('Removed from live records and audit'), findsOneWidget);
    expect(find.text('Patient role'), findsOneWidget);
    expect(find.text('Patient audit values'), findsOneWidget);
    expect(find.text('Retained'), findsOneWidget);
    expect(find.text('Shared identity'), findsOneWidget);
    expect(find.text('Used by these roles: guarantor'), findsOneWidget);
    expect(find.text('Guarantor account and contact'), findsOneWidget);
    expect(
      find.text('Used by an independent guarantor relationship.'),
      findsOneWidget,
    );
    expect(
      find.text('Backup copies age out on the backup retention schedule.'),
      findsOneWidget,
    );
  });

  testWidgets('an eligible proposer cannot confirm someone else’s review', (
    tester,
  ) async {
    final api = testApi((method, body, key) {
      if (method == 'read_review') return ok(comparison(1, mayConfirm: false));
      return queueResponse(method);
    });
    await openReviews(tester, api);
    expect(find.text('Waiting for the assigned reviewer.'), findsOneWidget);
    expect(find.text('Remove patient role'), findsNothing);
    expect(find.text('Patient audit values'), findsNothing);
  });
}
