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

RegistryApi testApi(http.Response Function(String, Record, String?) respond) {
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

Future<void> openPatient(WidgetTester tester, RegistryApi api) async {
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
  await tester.pumpAndSettle();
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

void main() {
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
