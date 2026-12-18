import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:registry_staff/patients/record.dart';
import 'package:registry_staff/registry_api.dart';
import 'package:registry_staff/workspace.dart';

void main() {
  testWidgets('registry search excludes patient values from autofill', (
    tester,
  ) async {
    final api = RegistryApi(
      MockClient((request) async {
        expect(request.url.path.split('.').last, 'staff_contexts');
        return http.Response(
          jsonEncode({
            'message': {
              'status': 'ok',
              'result': {
                'contexts': [
                  {
                    'practice_id': 'synthetic-practice',
                    'office_id': 'synthetic-office',
                    'practice_label': 'Synthetic Practice',
                    'office_label': 'Synthetic Office',
                  },
                ],
              },
            },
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
    final fields = tester.widgetList<TextField>(find.byType(TextField));
    expect(fields, hasLength(3));
    for (final field in fields) {
      expect(field.autofillHints, isNull);
    }
  });

  testWidgets('office schedulers can open assisted living locations', (
    tester,
  ) async {
    const scope = {
      'practice_id': 'synthetic-practice',
      'office_id': 'synthetic-office',
    };
    final api = RegistryApi(
      MockClient((request) async {
        final operation = request.url.path.split('.').last;
        final Record result;
        switch (operation) {
          case 'staff_contexts':
            result = {
              'contexts': [
                {
                  ...scope,
                  'practice_label': 'Synthetic Practice',
                  'office_label': 'Synthetic Office',
                  'can_schedule': true,
                  'can_search': false,
                },
              ],
            };
          case 'list_alf_locations':
            expect(jsonDecode(request.body), {'request': scope});
            result = {'locations': []};
          default:
            throw StateError('Unexpected operation: $operation');
        }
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
    await tester.tap(find.text('Manage assisted living facilities'));
    await tester.pumpAndSettle();
    expect(find.text('Register ALF'), findsOneWidget);
  });

  Future<void> verifyBilling(
    WidgetTester tester, {
    required bool manual,
    bool signed = false,
    bool failRefresh = false,
  }) async {
    const patientId = 'synthetic-flu-patient';
    const visitId = 'synthetic-flu-visit';
    const caseId = 'OPC-000000001';
    var stage = 'ended';
    String? hold = 'unsigned';
    var denied = false;
    var refreshFailed = false;
    var wrapRequests = 0;
    var sessionReads = 0;
    String? savedCase;
    String? openedCase;
    final api = RegistryApi(
      MockClient((request) async {
        final operation = request.url.path.split('.').last;
        Map<String, dynamic> result;
        switch (operation) {
          case 'staff_contexts':
            result = {
              'contexts': [
                {
                  'practice_id': 'synthetic-practice',
                  'office_id': 'synthetic-office',
                  'office_label': 'Synthetic Office',
                  'practice_label': 'Synthetic Practice',
                  'can_schedule': true,
                },
              ],
            };
          case 'search_candidates':
            result = {
              'items': [
                {
                  'patient_id': patientId,
                  'legal_name': {'single': 'Synthetic Flu Patient'},
                  'active': true,
                },
              ],
              'guarantors': [],
            };
          case 'list_sessions':
            sessionReads++;
            if (denied && failRefresh && !refreshFailed) {
              refreshFailed = true;
              return http.Response('{}', 503);
            }
            result = {
              'locations': [
                {'location_id': 'synthetic-alf', 'label': 'Synthetic ALF'},
              ],
              'sessions': [
                {
                  'appointment_id': visitId,
                  'patient_id': patientId,
                  'location_id': 'synthetic-alf',
                  'stage': stage,
                  'mode': 'in-person',
                  'day': '2026-11-21',
                  'time': '09:10+00:00',
                  'can_prepare_mock_billing':
                      stage == 'wrapped' && hold == null,
                  if (stage == 'wrapped' && hold != null)
                    'documentation_hold': {
                      'status': hold,
                      'deadline_at': '2026-12-01T10:00:00Z',
                      'remaining_seconds': 62,
                    },
                  if (signed && hold == null && savedCase == null)
                    'filing_clock': {
                      'deadline_at': '2026-12-01T10:00:00Z',
                      'remaining_seconds': denied ? 37 : 62,
                    },
                  'manual_billing': manual && hold == null,
                  'billing_case_id': savedCase,
                },
                {
                  'appointment_id': 'synthetic-wrapped-telemedicine',
                  'patient_id': patientId,
                  'location_id': 'synthetic-alf',
                  'stage': 'wrapped',
                  'mode': 'telemedicine',
                  'day': '2026-11-21',
                  'time': '10:10',
                },
              ],
            };
          case 'advance_session':
            wrapRequests++;
            expect(jsonDecode(request.body), {
              'request': {
                'practice_id': 'synthetic-practice',
                'office_id': 'synthetic-office',
                'appointment_id': visitId,
                'stage': 'ended',
                'chart_complete': true,
              },
            });
            stage = 'wrapped';
            return http.Response(
              '{"message":{"status":"error","code":"session_conflict"}}',
              409,
            );
          case 'prepare_mock_billing':
            expect(jsonDecode(request.body), {
              'request': {
                'practice_id': 'synthetic-practice',
                'office_id': 'synthetic-office',
                'appointment_id': visitId,
              },
            });
            if (signed && !denied) {
              denied = true;
              return http.Response(
                '{"message":{"status":"error","code":"action_held"}}',
                409,
              );
            }
            savedCase = caseId;
            result = {'billing_case_id': caseId};
          default:
            throw StateError('Unexpected registry request.');
        }
        return http.Response(
          jsonEncode({
            'message': {'status': 'ok', 'result': result},
          }),
          200,
        );
      }),
      'synthetic-csrf',
    );
    tester.view.physicalSize = const Size(1200, 1600);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    await tester.pumpWidget(
      MaterialApp(
        home: RegistryWorkspace(
          api: api,
          goHome: () {},
          openBillingCase: (value) => openedCase = value,
        ),
      ),
    );
    await tester.pumpAndSettle();
    for (final (label, value) in [
      ('Legal first name', 'Synthetic-June'),
      ('Legal last name', 'Synthetic-Patient'),
      ('Birth date (YYYY-MM-DD)', '1990-12-12'),
    ]) {
      await tester.enterText(
        find.byWidgetPredicate(
          (widget) =>
              widget is TextField && widget.decoration?.labelText == label,
        ),
        value,
      );
    }
    await tester.tap(find.text('Search patients'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Synthetic Flu Patient'));
    await tester.pumpAndSettle();

    expect(
      find.textContaining('at 09:10 clinic time (saved offset +00:00)'),
      findsOneWidget,
    );
    expect(find.textContaining('at 10:10 '), findsOneWidget);
    final wrap = find.text('Wrap up session');
    expect(wrap, findsOneWidget);
    await tester.ensureVisible(wrap);
    await tester.tap(wrap);
    await tester.pumpAndSettle();
    await tester.tap(find.text('Confirm and wrap up'));
    await tester.pumpAndSettle();

    expect(wrapRequests, 1);
    expect(sessionReads, 2);
    expect(
      find.text('This session changed. Showing its current status.'),
      findsOneWidget,
    );
    expect(wrap, findsNothing);
    expect(find.text('Ready for billing'), findsOneWidget);
    expect(find.text('Waiting on clinical documentation'), findsOneWidget);
    expect(find.text('Prepare flu test claim'), findsNothing);
    expect(find.textContaining('2026-12-01 10:00:00 UTC'), findsOneWidget);
    expect(find.textContaining('1m 02s left'), findsOneWidget);
    await tester.pump(const Duration(seconds: 2));
    expect(find.textContaining('1m 00s left'), findsOneWidget);
    await tester.pump(const Duration(seconds: 60));
    expect(find.textContaining('Filing deadline reached'), findsOneWidget);
    expect(savedCase, isNull);
    expect(find.text('Prepare flu test claim'), findsNothing);
    final recheck = find.text('Check documentation');
    await tester.ensureVisible(recheck);
    await tester.tap(recheck);
    await tester.pumpAndSettle();
    expect(find.text('Waiting on clinical documentation'), findsOneWidget);
    hold = 'unsupported';
    await tester.tap(recheck);
    await tester.pumpAndSettle();
    expect(
      find.text('Linked chart does not supply billing details'),
      findsOneWidget,
    );
    expect(find.text('Prepare flu test claim'), findsNothing);
    expect(savedCase, isNull);
    hold = null;
    await tester.tap(recheck);
    await tester.pumpAndSettle();
    expect(find.text('Waiting on clinical documentation'), findsNothing);
    if (signed) {
      expect(find.text('Ready for billing'), findsOneWidget);
      expect(find.text('Waiting for chart verification'), findsOneWidget);
      expect(find.text('Check documentation'), findsNothing);
      expect(find.textContaining('1m 02s left'), findsOneWidget);
      await tester.pump(const Duration(seconds: 2));
      expect(find.textContaining('1m 00s left'), findsOneWidget);
      final check = find.text('Prepare flu test claim');
      await tester.ensureVisible(check);
      final readsBeforeCheck = sessionReads;
      await tester.tap(check);
      await tester.pumpAndSettle();
      expect(denied, isTrue);
      expect(sessionReads, readsBeforeCheck + 1);
      if (failRefresh) {
        expect(refreshFailed, isTrue);
        expect(check, findsNothing);
        expect(find.text('Waiting for chart verification'), findsOneWidget);
        final reload = find.text('Check documentation');
        await tester.ensureVisible(reload);
        await tester.tap(reload);
        await tester.pumpAndSettle();
        expect(sessionReads, readsBeforeCheck + 2);
      }
      expect(find.textContaining('0m 37s left'), findsOneWidget);
      await tester.pump(const Duration(seconds: 2));
      expect(find.textContaining('0m 35s left'), findsOneWidget);
      expect(savedCase, isNull);
      expect(find.text('Waiting for chart verification'), findsOneWidget);
      expect(find.text('Enter charges manually'), findsNothing);
      expect(find.text('Waiting on clinical documentation'), findsNothing);
    } else {
      expect(find.text('Ready for billing'), findsNWidgets(2));
    }

    final prepare = find.text(
      manual ? 'Enter charges manually' : 'Prepare flu test claim',
    );
    if (manual) expect(find.text('Prepare flu test claim'), findsNothing);
    expect(prepare, findsOneWidget);
    await tester.ensureVisible(prepare);
    await tester.tap(prepare);
    await tester.pumpAndSettle();

    expect(find.text('Waiting for chart verification'), findsNothing);
    expect(find.textContaining('File by'), findsNothing);
    final review = find.text('Review billing case');
    expect(review, findsOneWidget);
    expect(prepare, findsNothing);
    await tester.ensureVisible(review);
    await tester.tap(review);
    expect(openedCase, caseId);
  }

  testWidgets(
    'refreshes stale wrap-up and opens billing',
    (tester) => verifyBilling(tester, manual: false),
  );
  testWidgets(
    'a signed filing clock keeps the explicit billing check after a refusal',
    (tester) => verifyBilling(tester, manual: false, signed: true),
  );
  testWidgets(
    'a held preparation stays unavailable when the reload fails',
    (tester) =>
        verifyBilling(tester, manual: false, signed: true, failRefresh: true),
  );
  testWidgets(
    'opens a manual case only when offered by the server',
    (tester) => verifyBilling(tester, manual: true),
  );

  Future<void> verifyContactSave(
    WidgetTester tester, {
    int? denial,
    bool leaveEarly = true,
    bool reopen = false,
  }) async {
    final saving = Completer<void>();
    final respond = Completer<void>();
    final patient = {
      'party_id': 'synthetic-patient-party',
      'patient_id': 'synthetic-patient',
      'role_kind': 'patient',
      'legal_name': {'single': 'Synthetic Linked Patient'},
      'active': true,
    };
    final guarantor = {
      'party_id': 'synthetic-guarantor-party',
      'role_kind': 'guarantor',
      'legal_name': {'single': 'Synthetic Linked Guarantor'},
    };
    final group = {
      'group_id': 'synthetic-group',
      'members': [patient, guarantor],
    };
    final api = RegistryApi(
      MockClient((request) async {
        if (request.url.path.endsWith('.change_patient_fact')) {
          saving.complete();
          await respond.future;
          if (denial != null) return http.Response('denied', denial);
        }
        final result = switch (request.url.path.split('.').last) {
          'staff_contexts' => {
            'contexts': [
              {
                'practice_id': 'synthetic-practice',
                'office_id': 'synthetic-office',
                'office_label': 'Synthetic Office',
                'practice_label': 'Synthetic Practice',
                'can_read': true,
                'can_register': true,
                'can_verify_identity': true,
              },
            ],
          },
          'search_candidates' => {
            'items': [
              {...patient, 'identity_group': group},
            ],
            'guarantors': [
              {
                'party_id': guarantor['party_id'],
                'legal_name': guarantor['legal_name'],
                'role_kinds': ['guarantor'],
                'candidate_token': 'synthetic-guarantor',
                'birth_date': null,
                'identity_group': group,
              },
            ],
            'match_check': 'synthetic-match',
          },
          'read_patient' => {
            ...patient,
            'birth_date': '1990-12-12',
            'revision': 'synthetic-revision',
            'facts_as_of': '2026-12-10',
            'staff_actions': ['contact_update'],
            'administrative_sex': 'unknown',
            'guarantor': {'relationship': 'self'},
            'contacts': {
              'phones': [],
              'emails': [
                {
                  'fact_id': 'synthetic-email',
                  'fact_kind': 'email',
                  'active': true,
                  'effective_on': '2026-01-01',
                  'values': {'address': 'synthetic.previous@registry.test'},
                },
              ],
              'addresses': [],
            },
            'coverages': [
              {
                'effective_on': '2026-01-01',
                'values': {
                  'priority': 'primary',
                  'member_id': 'SyntheticMember23',
                  'subscriber': 'self',
                },
              },
            ],
          },
          'change_patient_fact' => {
            'patient_id': 'synthetic-patient',
            'revision': 'changed-contact',
          },
          _ => throw StateError('Unexpected request'),
        };
        return http.Response(
          jsonEncode({
            'message': {'status': 'ok', 'result': result},
          }),
          200,
        );
      }),
      'synthetic-csrf',
    );
    tester.view.physicalSize = const Size(1200, 1500);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    await tester.pumpWidget(
      MaterialApp(
        home: RegistryWorkspace(api: api, goHome: () {}),
      ),
    );
    await tester.pumpAndSettle();
    for (final (label, value) in [
      ('Legal first name', 'Synthetic-June'),
      ('Legal last name', 'Synthetic-Linked'),
      ('Birth date (YYYY-MM-DD)', '1990-12-12'),
    ]) {
      await tester.enterText(
        find.byWidgetPredicate(
          (widget) =>
              widget is TextField && widget.decoration?.labelText == label,
        ),
        value,
      );
    }
    await tester.tap(find.text('Search patients'));
    await tester.pumpAndSettle();
    expect(find.text('Linked records'), findsOneWidget);
    expect(find.text('Synthetic Linked Patient'), findsOneWidget);
    expect(find.text('Synthetic Linked Guarantor'), findsOneWidget);
    expect(find.text('Patient record'), findsOneWidget);
    expect(find.text('Verify identity'), findsOneWidget);
    expect(
      find.textContaining('Birth date on file unavailable'),
      findsOneWidget,
    );
    expect(find.text('Register a different patient'), findsOneWidget);
    await tester.tap(find.text('Synthetic Linked Patient'));
    await tester.pumpAndSettle();
    expect(find.text('Open patient record'), findsOneWidget);
    await tester.tap(find.text('Open patient record'));
    await tester.pumpAndSettle();
    expect(find.text('synthetic.previous@registry.test'), findsOneWidget);
    expect(find.text('Member ID: SyntheticMember23'), findsOneWidget);
    await tester.ensureVisible(find.text('Revise email'));
    await tester.tap(find.text('Revise email'));
    await tester.pumpAndSettle();
    for (final (label, value) in [
      ('Email address', 'synthetic.revised@registry.test'),
      ('Effective from (YYYY-MM-DD)', '2026-03-01'),
    ]) {
      final field = find.byWidgetPredicate(
        (widget) =>
            widget is TextField && widget.decoration?.labelText == label,
      );
      await tester.ensureVisible(field);
      await tester.enterText(field, value);
    }
    await tester.ensureVisible(find.text('Save contact'));
    await tester.tap(find.text('Save contact'));
    await tester.pump();
    expect(saving.isCompleted, isTrue);
    if (leaveEarly) {
      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(find.text('Register a different patient'), findsNothing);
    }
    if (reopen) {
      await tester.tap(find.text('Open patient record'));
      await tester.pumpAndSettle();
      expect(find.text('Member ID: SyntheticMember23'), findsOneWidget);
    }
    respond.complete();
    await tester.pumpAndSettle();
    if (denial != null) {
      if (!leaveEarly) {
        expect(
          find.text('Your session or registry access ended.'),
          findsOneWidget,
        );
        expect(find.text('Save contact'), findsNothing);
        expect(find.textContaining('@registry.test'), findsNothing);
        expect(find.textContaining('SyntheticMember23'), findsNothing);
        await tester.pageBack();
        await tester.pumpAndSettle();
      }
      expect(find.textContaining('SyntheticMember23'), findsNothing);
      expect(find.text('Synthetic Linked Patient'), findsNothing);
      expect(find.text('Return home to sign in'), findsOneWidget);
      expect(find.text('Open patient record'), findsNothing);
      expect(find.byType(TextField), findsNothing);
      return;
    }
    expect(find.text('Synthetic Linked Patient'), findsOneWidget);
    expect(find.text('Register a different patient'), findsNothing);
    expect(find.text('Register patient'), findsNothing);
    expect(find.text('Register this guarantor'), findsNothing);
    expect(find.text('Verify identity'), findsNothing);
  }

  testWidgets(
    'shows a linked identity once and clears matches when leaving during a save',
    (tester) => verifyContactSave(tester),
  );
  for (final status in [401, 403]) {
    testWidgets(
      'clears the open record and contact edit on HTTP $status',
      (tester) => verifyContactSave(tester, denial: status, leaveEarly: false),
    );
    testWidgets(
      'clears the workspace on HTTP $status after leaving during a save',
      (tester) => verifyContactSave(tester, denial: status),
    );
  }

  testWidgets(
    'closes a reopened record when the earlier save loses access',
    (tester) => verifyContactSave(tester, denial: 403, reopen: true),
  );

  testWidgets('revises a patient and shows the earlier dated email', (
    tester,
  ) async {
    String revision = 'initial-revision';
    String? preferredName;
    final commands = <Map<String, dynamic>>[];
    final keys = <String?>[];
    final api = RegistryApi(
      MockClient((request) async {
        final operation = request.url.path.split('.').last;
        final body =
            (jsonDecode(request.body) as Map)['request']
                as Map<String, dynamic>;
        expect(body['patient_id'], 'synthetic-patient');
        expect(body['practice_id'], 'synthetic-practice');
        Map<String, dynamic> result;
        switch (operation) {
          case 'read_patient':
            final asOf = body['as_of'] as String? ?? '2026-12-06';
            result = {
              'patient_id': 'synthetic-patient',
              'revision': revision,
              'legal_name': {
                'given': ['Synthetic-June'],
                'family': 'Synthetic-Patient',
              },
              'birth_date': '1990-12-12',
              'administrative_sex': 'unknown',
              'preferred_name': preferredName,
              'active': true,
              'facts_as_of': asOf,
              'staff_actions': ['update', 'contact_update'],
              'guarantor': {'relationship': 'self'},
              'contacts': {
                'phones': [],
                'emails': [
                  {
                    'fact_id': 'synthetic-email',
                    'fact_kind': 'email',
                    'active': true,
                    'effective_on': '2026-01-01',
                    'values': {
                      'address':
                          revision == 'contact-revision' && asOf != '2026-02-01'
                          ? 'synthetic.new@registry.test'
                          : 'synthetic.old@registry.test',
                    },
                  },
                ],
                if (body['include_history'] == true) 'history': [],
              },
              'coverages': [],
            };
          case 'update_patient':
            commands.add(body);
            keys.add(request.headers['idempotency-key']);
            expect(body['expected_revision'], 'initial-revision');
            final changes = body['changes'] as Map;
            expect(changes, {'preferred_name': 'Synthetic Preferred'});
            preferredName = changes['preferred_name'] as String;
            revision = 'demographic-revision';
            result = {'revision': revision};
          case 'change_patient_fact':
            commands.add(body);
            keys.add(request.headers['idempotency-key']);
            expect(body['expected_revision'], 'demographic-revision');
            expect(body['fact_id'], 'synthetic-email');
            expect(body['action'], 'revise');
            expect(body['effective_on'], '2026-03-01');
            expect(body['values'], {'address': 'synthetic.new@registry.test'});
            revision = 'contact-revision';
            result = {'revision': revision};
          default:
            throw StateError('Unexpected operation $operation');
        }
        return http.Response(
          jsonEncode({
            'message': {'status': 'ok', 'result': result},
          }),
          200,
        );
      }),
      'synthetic-csrf',
    );

    tester.view.physicalSize = const Size(1200, 1900);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);

    await tester.pumpWidget(
      MaterialApp(
        home: PatientRecord(
          api: api,
          practiceId: 'synthetic-practice',
          patientId: 'synthetic-patient',
          onAccessLost: () => fail('Unexpected access loss'),
          onPatientChanged: (_) {},
        ),
      ),
    );
    await tester.pumpAndSettle();

    Future<void> tap(String label) async {
      final target = find.text(label).last;
      await tester.ensureVisible(target);
      await tester.tap(target);
      await tester.pumpAndSettle();
    }

    Future<void> enter(String label, String value) async {
      final target = find.byWidgetPredicate(
        (widget) =>
            widget is TextField && widget.decoration?.labelText == label,
      );
      await tester.ensureVisible(target);
      await tester.enterText(target, value);
    }

    await tap('Edit demographics');
    await enter('Preferred name', 'Synthetic Preferred');
    await tap('Save demographics');
    expect(find.text('Synthetic Preferred'), findsOneWidget);

    await tap('Revise email');
    await enter('Email address', 'synthetic.new@registry.test');
    await enter('Effective from (YYYY-MM-DD)', '2026-03-01');
    await tap('Save contact');
    expect(find.text('synthetic.new@registry.test'), findsOneWidget);

    await enter('As-of date (YYYY-MM-DD)', '2026-02-01');
    await tap('View date');
    expect(find.text('synthetic.old@registry.test'), findsOneWidget);
    expect(find.text('synthetic.new@registry.test'), findsNothing);
    expect(find.text('Revise email'), findsNothing);
    expect(commands.length, 2);
    expect(keys.every((key) => key != null && key.isNotEmpty), isTrue);
    expect(keys.toSet(), hasLength(2));
  });

  testWidgets('reloads the saved revision after a stale edit is refused', (
    tester,
  ) async {
    var reads = 0;
    var writes = 0;
    final api = RegistryApi(
      MockClient((request) async {
        final body = (jsonDecode(request.body) as Map)['request'] as Map;
        if (request.url.path.endsWith('update_patient')) {
          writes++;
          expect(body['expected_revision'], 'original');
          return http.Response(
            '{"message":{"status":"error","code":"stale_revision"}}',
            409,
          );
        }
        reads++;
        final result = {
          'patient_id': 'synthetic-patient',
          'revision': reads == 1 ? 'original' : 'current',
          'legal_name': {'single': 'Synthetic'},
          'birth_date': '1990-12-12',
          'administrative_sex': 'unknown',
          'preferred_name': reads == 1 ? null : 'Saved by another registrar',
          'facts_as_of': '2026-12-06',
          'staff_actions': ['update'],
          'contacts': {'phones': [], 'emails': [], 'postal_addresses': []},
          'coverages': [],
        };
        return http.Response(
          jsonEncode({
            'message': {'status': 'ok', 'result': result},
          }),
          200,
        );
      }),
      'synthetic-csrf',
    );

    tester.view.physicalSize = const Size(1200, 1600);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    await tester.pumpWidget(
      MaterialApp(
        home: PatientRecord(
          api: api,
          practiceId: 'synthetic-practice',
          patientId: 'synthetic-patient',
          onAccessLost: () => fail('Unexpected access loss'),
          onPatientChanged: (_) =>
              fail('Rejected changes must not replace the selection'),
        ),
      ),
    );
    await tester.pumpAndSettle();

    await tester.tap(find.text('Edit demographics'));
    await tester.pumpAndSettle();
    final preferred = find.byWidgetPredicate(
      (widget) =>
          widget is TextField &&
          widget.decoration?.labelText == 'Preferred name',
    );
    await tester.ensureVisible(preferred);
    await tester.enterText(preferred, 'Stale draft');
    final save = find.text('Save demographics');
    await tester.ensureVisible(save);
    await tester.tap(save);
    await tester.pumpAndSettle();

    expect(
      find.text('The record changed. Reload it before editing again.'),
      findsOneWidget,
    );
    await tester.ensureVisible(save);
    await tester.tap(save, warnIfMissed: false);
    await tester.pumpAndSettle();
    expect(writes, 1);

    final reload = find.text('Reload patient record');
    await tester.ensureVisible(reload);
    await tester.tap(reload);
    await tester.pumpAndSettle();
    expect(reads, 2);
    expect(find.text('Saved by another registrar'), findsOneWidget);
    expect(find.text('Stale draft'), findsNothing);
  });

  for (final own in [false, true]) {
    testWidgets(
      'PR-07-L97 edits the scheduled coverage version, own review $own',
      (tester) async {
        tester.view.physicalSize = const Size(900, 2800);
        tester.view.devicePixelRatio = 1;
        addTearDown(tester.view.resetPhysicalSize);
        addTearDown(tester.view.resetDevicePixelRatio);

        const start = '2027-01-01';
        const end = '2027-12-31';
        Map<String, dynamic> version(String id, String from, String through) =>
            {
              'fact_id': 'one-policy',
              'version_id': id,
              'effective_on': from,
              'effective_through': through,
              'active': true,
              'values': {
                'priority': 'primary',
                'member_id': id,
                'payer_party_id': 'payer',
                'subscriber': 'self',
                'relationship': 'self',
              },
            };
        final current = version(
          'SYNTHETIC-CURRENT',
          '2026-01-01',
          '2026-12-31',
        );
        final writes = <Map>[];
        final api = RegistryApi(
          MockClient((request) async {
            final body = (jsonDecode(request.body) as Map)['request'] as Map;
            expect(body['practice_id'], 'synthetic-practice');
            if (!request.url.path.endsWith('.read_patient')) {
              expect(
                request.url.path,
                endsWith(own ? '.open_review' : '.change_patient_fact'),
              );
              if (own) {
                expect(body['kind'], 'own_record');
                expect(body['reason_code'], 'request_coverage_change');
              }
              writes.add(own ? body['proposed_action'] as Map : body);
              return http.Response(
                '{"message":{"status":"ok","result":{}}}',
                200,
              );
            }
            expect(body['patient_id'], 'synthetic-patient');
            return http.Response(
              jsonEncode({
                'message': {
                  'status': 'ok',
                  'result': {
                    'patient_id': 'synthetic-patient',
                    'revision': 'scheduled-revision',
                    'legal_name': {'single': 'Synthetic'},
                    'facts_as_of': '2026-12-06',
                    'staff_actions': [
                      own ? 'coverage_review_request' : 'coverage_update',
                    ],
                    'contacts': {
                      'phones': [],
                      'emails': [],
                      'postal_addresses': [],
                    },
                    'coverage_payers': [
                      {'id': 'payer', 'name': 'Synthetic Payer'},
                    ],
                    'coverages': [current],
                    if (body['include_history'] == true)
                      'coverage_history': [
                        current,
                        {
                          ...version('SYNTHETIC-OLD', start, end),
                          'superseded': true,
                        },
                        version('SYNTHETIC-SCHEDULED', start, end),
                      ],
                  },
                },
              }),
              200,
            );
          }),
          'synthetic-csrf',
        );
        await tester.pumpWidget(
          MaterialApp(
            home: PatientRecord(
              api: api,
              practiceId: 'synthetic-practice',
              patientId: 'synthetic-patient',
              onAccessLost: () => fail('Unexpected access loss'),
              onPatientChanged: (_) =>
                  fail('Coverage is not a demographic edit'),
            ),
          ),
        );
        await tester.pumpAndSettle();
        Future<void> press(String label) async {
          final button = find.text(label);
          expect(button, findsOneWidget);
          await tester.ensureVisible(button);
          await tester.pumpAndSettle();
          await tester.tap(button);
          await tester.pumpAndSettle();
        }

        await press('Show version history');
        expect(find.text('Member ID: SYNTHETIC-SCHEDULED'), findsOneWidget);
        await press(
          own
              ? 'Request scheduled coverage correction'
              : 'Revise scheduled coverage',
        );
        Finder field(String label) => find.byWidgetPredicate(
          (w) => w is TextField && w.decoration?.labelText == label,
        );
        expect(
          tester.widget<TextField>(field('Member ID')).controller?.text,
          'SYNTHETIC-SCHEDULED',
        );
        await tester.enterText(field('Member ID'), 'SYNTHETIC-REVISED');
        await press(own ? 'Submit coverage for review' : 'Save coverage');
        final change = writes.single;
        expect(change['patient_id'], 'synthetic-patient');
        expect(change['expected_revision'], 'scheduled-revision');
        expect(change['action'], 'revise');
        expect(change['fact_id'], 'one-policy');
        expect(change['effective_on'], start);
        expect(change['effective_through'], end);
        expect(change['values']['member_id'], 'SYNTHETIC-REVISED');
        expect(
          find.text(own ? 'Request coverage correction' : 'Revise coverage'),
          findsNothing,
        );
        expect(
          find.text(own ? 'Request coverage end' : 'End coverage'),
          findsNothing,
        );
      },
    );
  }

  for (final size in [const Size(1200, 1600), const Size(360, 740)]) {
    testWidgets(
      'submits scoped coverage and keeps the form on a priority overlap at $size',
      (tester) async {
        var conflicts = 0;
        var lookups = 0;
        final api = RegistryApi(
          MockClient((request) async {
            final body = (jsonDecode(request.body) as Map)['request'] as Map;
            expect(body['practice_id'], 'synthetic-practice');
            expect(body['patient_id'], 'synthetic-patient');
            if (request.url.path.endsWith('change_patient_fact')) {
              conflicts++;
              expect(request.headers['idempotency-key'], isNotEmpty);
              expect(body['expected_revision'], 'coverage-revision');
              expect(body['fact_kind'], 'coverage');
              expect(body['effective_on'], '2026-12-06');
              expect(body['action'], 'create');
              expect(body['values'], {
                'payer_party_id': 'fixture-payer',
                'priority': 'primary',
                'member_id': 'SYNTHETIC-NEW',
                'subscriber': 'self',
                'relationship': 'self',
              });
              return http.Response(
                '{"message":{"status":"error","code":"coverage_overlap","conflict_fact_id":"fixture-coverage"}}',
                409,
              );
            }
            if (body['include_history'] == true) {
              lookups++;
              expect(request.url.path, endsWith('.read_patient'));
              expect(body['include_staff_actions'], isTrue);
              expect(body.containsKey('conflict_fact_id'), isFalse);
            }
            return http.Response(
              jsonEncode({
                'message': {
                  'status': 'ok',
                  'result': {
                    'patient_id': 'synthetic-patient',
                    'revision': lookups == 3
                        ? 'new-revision'
                        : 'coverage-revision',
                    if (body['include_history'] == true) ...{
                      'coverage_payer_names': {
                        'match': 'Synthetic Matching Payer',
                        'other': 'Unrelated Payer',
                      },
                      'coverage_history': [
                        for (final variation in [
                          'unrelated',
                          'inactive',
                          'superseded',
                          'earlier',
                          'secondary',
                          if (lookups != 2) 'match',
                        ])
                          {
                            'fact_id': variation == 'unrelated'
                                ? 'other'
                                : 'fixture-coverage',
                            'active': variation != 'inactive',
                            'superseded': variation == 'superseded',
                            'effective_on': '2026-02-01',
                            'effective_through': variation == 'earlier'
                                ? '2026-12-05'
                                : '2026-12-06',
                            'values': {
                              'priority': variation == 'secondary'
                                  ? 'secondary'
                                  : 'primary',
                              'payer_party_id': variation == 'match'
                                  ? 'match'
                                  : 'other',
                              'member_id': 'NEVER-ECHO',
                            },
                          },
                      ],
                    },
                    'legal_name': {'single': 'Synthetic'},
                    'birth_date': '1990-12-12',
                    'administrative_sex': 'unknown',
                    'facts_as_of': '2026-12-06',
                    'staff_actions': ['coverage_update'],
                    'coverage_payers': [
                      {'id': 'fixture-payer', 'name': 'Synthetic Payer'},
                    ],
                    'contacts': {
                      'phones': [],
                      'emails': [],
                      'postal_addresses': [],
                    },
                    'coverages': [
                      {
                        'fact_id': 'fixture-coverage',
                        'effective_on': '2026-01-01',
                        'active': true,
                        'values': {
                          'payer_party_id': 'fixture-payer',
                          'priority': 'primary',
                          'member_id': 'SYNTHETIC-CURRENT',
                        },
                      },
                    ],
                  },
                },
              }),
              200,
            );
          }),
          'synthetic-csrf',
        );
        tester.view.physicalSize = size;
        tester.view.devicePixelRatio = 1;
        addTearDown(tester.view.resetPhysicalSize);
        addTearDown(tester.view.resetDevicePixelRatio);
        await tester.pumpWidget(
          MaterialApp(
            home: PatientRecord(
              api: api,
              practiceId: 'synthetic-practice',
              patientId: 'synthetic-patient',
              onAccessLost: () => fail('Unexpected access loss'),
              onPatientChanged: (_) =>
                  fail('Coverage is not a demographic edit'),
            ),
          ),
        );
        await tester.pumpAndSettle();

        final add = find.text('Add coverage');
        await tester.scrollUntilVisible(
          add,
          280,
          scrollable: find.byType(Scrollable).first,
        );
        await tester.pumpAndSettle();
        await tester.tap(add);
        await tester.pumpAndSettle();
        await tester.ensureVisible(
          find.widgetWithText(
            DropdownButtonFormField<String>,
            'Payer organization',
          ),
        );
        await tester.pumpAndSettle();
        await tester.tap(
          find.widgetWithText(
            DropdownButtonFormField<String>,
            'Payer organization',
          ),
        );
        await tester.pumpAndSettle();
        await tester.tap(find.text('Synthetic Payer').last);
        await tester.pumpAndSettle();
        await tester.enterText(
          find.byWidgetPredicate(
            (widget) =>
                widget is TextField &&
                widget.decoration?.labelText == 'Member ID',
          ),
          'SYNTHETIC-NEW',
        );
        await tester.ensureVisible(find.text('Save coverage'));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Save coverage'));
        await tester.pumpAndSettle();

        expect(conflicts, 1);
        expect(
          find.text(
            'Coverage with this priority already overlaps these dates.',
          ),
          findsOneWidget,
        );
        final editor = tester.widget<TextField>(
          find.byWidgetPredicate(
            (widget) =>
                widget is TextField &&
                widget.decoration?.labelText == 'Member ID',
          ),
        );
        expect(editor.controller?.text, 'SYNTHETIC-NEW');
        if (size.width >= 1200) {
          expect(find.text('Member ID: SYNTHETIC-CURRENT'), findsOneWidget);
        }
        expect(lookups, 0);
        const summary =
            'Conflicting primary coverage · Synthetic Matching Payer · '
            '2026-02-01 through 2026-12-06';
        for (var attempt = 1; attempt <= 3; attempt++) {
          if (attempt > 1) {
            await tester.ensureVisible(find.text('Save coverage'));
            await tester.pumpAndSettle();
            await tester.tap(find.text('Save coverage'));
            await tester.pumpAndSettle();
          }
          final show = find.text('Show conflicting coverage');
          expect(show.hitTestable(), findsOneWidget);
          expect(find.text(summary), findsNothing);
          await tester.tap(show);
          await tester.pumpAndSettle();
          expect(lookups, attempt);
          expect(conflicts, attempt);
          expect(find.textContaining('fixture-coverage'), findsNothing);
          expect(find.textContaining('NEVER-ECHO'), findsNothing);
          expect(find.textContaining('Unrelated Payer'), findsNothing);
          expect(editor.controller?.text, 'SYNTHETIC-NEW');
          if (attempt == 1) {
            expect(find.text(summary).hitTestable(), findsOneWidget);
          } else {
            expect(find.text(summary), findsNothing);
            if (attempt == 2) {
              expect(
                find.text('The conflicting coverage is unavailable.'),
                findsOneWidget,
              );
            } else {
              expect(find.text('Reload patient record'), findsOneWidget);
            }
          }
        }
      },
    );
  }

  for (final isGuarantor in [false, true]) {
    testWidgets(
      'requires a coded decision for a matching ${isGuarantor ? 'guarantor' : 'patient'}',
      (tester) async {
        var writes = 0;
        final api = RegistryApi(
          MockClient((request) async {
            final operation = request.url.path.split('.').last;
            final body = (jsonDecode(request.body) as Map)['request'] as Map;
            final result = switch (operation) {
              'staff_contexts' => {
                'contexts': [
                  {
                    'practice_id': 'practice',
                    'practice_label': 'Synthetic Practice',
                    'office_id': 'office',
                    'office_label': 'Synthetic Office',
                    'can_register': true,
                    'can_read': false,
                    'can_schedule': false,
                  },
                ],
              },
              'search_candidates' => {
                'items': [
                  if (!isGuarantor)
                    {
                      'patient_id': 'old-patient',
                      'active': false,
                      'legal_name': {
                        'given': ['Synthetic-June'],
                        'family': 'Synthetic-Patient',
                      },
                    },
                ],
                if (isGuarantor)
                  'guarantors': [
                    {
                      'legal_name': {
                        'given': ['Synthetic-June'],
                        'family': 'Synthetic-Patient',
                      },
                      'birth_date': '1990-12-12',
                      'role_kinds': ['guarantor'],
                      'candidate_token': 'synthetic-candidate',
                    },
                  ],
                'match_check': 'synthetic-match',
              },
              'register_patient' => {'patient_id': 'new-patient'},
              _ => throw StateError('Unexpected operation: $operation'),
            };
            if (operation == 'register_patient') {
              writes++;
              expect(body['match_check'], 'synthetic-match');
              expect(body['registration_mode'], 'new_party');
              expect(body.containsKey('candidate_token'), isFalse);
              expect(body.containsKey('evidence_ref'), isFalse);
              expect(body['distinct_reason_code'], 'verified_distinct');
              expect(request.headers['idempotency-key'], isNotEmpty);
            }
            return http.Response(
              jsonEncode({
                'message': {'status': 'ok', 'result': result},
              }),
              200,
            );
          }),
          'synthetic-csrf',
        );
        tester.view.physicalSize = const Size(1200, 1500);
        tester.view.devicePixelRatio = 1;
        addTearDown(tester.view.resetPhysicalSize);
        addTearDown(tester.view.resetDevicePixelRatio);
        await tester.pumpWidget(
          MaterialApp(
            home: RegistryWorkspace(api: api, goHome: () {}),
          ),
        );
        await tester.pumpAndSettle();
        for (final (label, value) in [
          ('Legal first name', 'Synthetic-June'),
          ('Legal last name', 'Synthetic-Patient'),
          ('Birth date (YYYY-MM-DD)', '1990-12-12'),
        ]) {
          await tester.enterText(
            find.byWidgetPredicate(
              (widget) =>
                  widget is TextField && widget.decoration?.labelText == label,
            ),
            value,
          );
        }
        await tester.tap(find.text('Search patients'));
        await tester.pumpAndSettle();
        expect(
          find.text(isGuarantor ? 'Register this guarantor' : 'Inactive'),
          findsOneWidget,
        );
        expect(find.text('Register a different patient'), findsOneWidget);
        expect(find.text('Register patient'), findsNothing);
        await tester.tap(find.text('Register a different patient'));
        await tester.pumpAndSettle();
        expect(writes, 0);
        await tester.tap(find.text('Cancel'));
        await tester.pumpAndSettle();
        expect(writes, 0);
        await tester.tap(find.text('Register a different patient'));
        await tester.pumpAndSettle();
        await tester.tap(find.byType(DropdownButtonFormField<String>));
        await tester.pumpAndSettle();
        await tester.tap(find.text('Verified as a different person').last);
        await tester.pumpAndSettle();
        await tester.tap(find.text('Confirm registration'));
        await tester.pumpAndSettle();
        expect(writes, 1);
        expect(find.text('Selected patient'), findsOneWidget);
      },
    );
  }
}
