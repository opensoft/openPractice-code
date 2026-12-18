import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:registry_staff/patients/record.dart';
import 'package:registry_staff/registry_api.dart';

void main() {
  testWidgets(
    'patient record shows coded EHR outcomes without rendering raw errors or contact data',
    (tester) async {
      final api = RegistryApi(
        MockClient((request) async {
          expect(request.url.path.endsWith('.read_patient'), isTrue);
          return http.Response(
            jsonEncode({
              'message': {
                'status': 'ok',
                'result': {
                  'patient_id': 'patient-1',
                  'facts_as_of': '2026-02-01',
                  'legal_name': {'single': 'Synthetic Patient'},
                  'birth_date': '1990-04-07',
                  'administrative_sex': 'female',
                  'contacts': {},
                  'staff_actions': [],
                  'active': true,
                  'ehr_delivery_alerts': [
                    for (final code in [
                      'identity_review',
                      'rejected',
                      'work',
                      'blocked',
                    ])
                      {
                        'result': code,
                        'reason': 'Private detail',
                        'version': 2,
                        'ehr_issuer': 'chart-test',
                        'owner': 'staff-1',
                      },
                  ],
                },
              },
            }),
            200,
          );
        }),
        'synthetic',
      );
      await tester.pumpWidget(
        MaterialApp(
          home: PatientRecord(
            api: api,
            practiceId: 'practice',
            patientId: 'patient-1',
            onAccessLost: () {},
            onPatientChanged: (_) {},
          ),
        ),
      );
      await tester.pumpAndSettle();
      for (final title in [
        'Identity review required',
        'EHR rejected an update',
        'EHR delivery needs follow-up',
        'Check the patient details',
      ]) {
        expect(find.text(title), findsOneWidget);
      }
      expect(find.textContaining('Private detail'), findsNothing);
      expect(find.textContaining('chart-test'), findsNWidgets(4));
    },
  );

  for (final action in [
    'read only',
    'stale',
    'queued',
    'interrupted',
    'new hold',
    'later rejection',
    'contact conflict',
  ]) {
    testWidgets('held date of birth follow-up · $action', (tester) async {
      final keys = <String?>[];
      final interrupted =
          action == 'interrupted' ||
          action == 'new hold' ||
          action == 'later rejection';
      var sends = 0;
      var reads = 0;
      final api = RegistryApi(
        MockClient((request) async {
          if (request.url.path.endsWith('.reassert_ehr_birth_date')) {
            sends++;
            keys.add(request.headers['idempotency-key']);
            final fresh = action == 'later rejection' && sends == 3;
            expect(jsonDecode(request.body)['request'], {
              'practice_id': 'practice',
              'patient_id': 'patient-1',
              'link_id': 'link',
              'review_id': fresh ? 'later' : 'review',
              'demographic_version': fresh ? 5 : 4,
            });
            if (action == 'contact conflict') {
              return http.Response('{"message":{"code":"action_held"}}', 409);
            }
            if (interrupted && sends == 1) {
              return http.Response(
                '{"message":{"status":"error","code":"outcome_indeterminate"}}',
                503,
              );
            }
            if (action == 'stale' ||
                action == 'new hold' ||
                (action == 'later rejection' && !fresh)) {
              return http.Response(
                '{"message":{"code":"stale_revision"}}',
                409,
              );
            }
            return http.Response(
              '{"message":{"status":"ok","result":{"status":"queued"}}}',
              200,
            );
          }
          expect(request.url.path.endsWith('.read_patient'), isTrue);
          reads++;
          return http.Response(
            jsonEncode({
              'message': {
                'status': 'ok',
                'result': {
                  'patient_id': 'patient-1',
                  'facts_as_of': '2026-02-01',
                  'legal_name': {'single': 'Synthetic Patient'},
                  'birth_date': '1990-04-08',
                  'administrative_sex': 'female',
                  'contacts': {},
                  'active': true,
                  'staff_actions': [
                    if (action != 'read only') 'ehr_reassert',
                    if (action == 'contact conflict') 'update',
                  ],
                  'ehr_delivery_alerts': [
                    if (action == 'new hold' && sends > 0)
                      {
                        'result': 'identity_review',
                        'version': 5,
                        'ehr_issuer': 'chart-test',
                      },
                    if (action == 'later rejection' && sends > 0 && sends < 3)
                      {
                        'result': 'hold_rejected',
                        'link_id': 'link',
                        'review_id': 'later',
                        'version': 5,
                        'ehr_issuer': 'chart-test',
                      },
                    if (sends == 0 || action == 'contact conflict')
                      {
                        'result': 'hold_rejected',
                        'link_id': 'link',
                        'review_id': 'review',
                        'version': 4,
                        'ehr_issuer': 'chart-test',
                      },
                  ],
                },
              },
            }),
            200,
          );
        }),
        'synthetic',
      );
      await tester.pumpWidget(
        MaterialApp(
          home: PatientRecord(
            api: api,
            practiceId: 'practice',
            patientId: 'patient-1',
            onAccessLost: () {},
            onPatientChanged: (_) {},
          ),
        ),
      );
      await tester.pumpAndSettle();
      expect(find.text('Date of birth needs review'), findsOneWidget);
      final review = find.text('Review date of birth');
      if (action == 'read only') {
        expect(review, findsNothing);
        expect(sends, 0);
        return;
      }
      await tester.ensureVisible(review);
      await tester.tap(review);
      await tester.pumpAndSettle();
      expect(
        find.descendant(
          of: find.byType(AlertDialog),
          matching: find.textContaining('1990-04-08'),
        ),
        findsOneWidget,
      );
      await tester.tap(find.text('Cancel'));
      await tester.pumpAndSettle();
      expect(sends, 0);
      await tester.tap(review);
      await tester.pumpAndSettle();
      await tester.tap(find.text('Send for review'));
      await tester.pumpAndSettle();
      expect(sends, 1);
      expect(keys.single, isNotEmpty);
      expect(review, findsNothing);
      if (action == 'contact conflict') {
        expect(find.textContaining('Check contact details'), findsOneWidget);
        expect(find.text('Retry original decision'), findsNothing);
        await tester.tap(find.text('Reload patient record'));
        await tester.pumpAndSettle();
        expect(find.text('Edit demographics'), findsOneWidget);
        expect(review, findsOneWidget);
        expect(sends, 1);
        return;
      }
      if (interrupted) {
        expect(find.text('Date of birth queued for EHR review.'), findsNothing);
        expect(find.text('Retry original decision'), findsOneWidget);
        await tester.tap(find.text('Reload patient record'));
        await tester.pumpAndSettle();
        expect(review, findsNothing);
        expect(sends, 1);
        await tester.tap(find.text('Retry original decision'));
        await tester.pumpAndSettle();
        expect(sends, 2);
        expect(keys.last, keys.first);
        expect(find.text('Retry original decision'), findsNothing);
      }
      if (action == 'later rejection') {
        expect(review, findsNothing);
        expect(find.textContaining('The record changed.'), findsOneWidget);
        await tester.tap(find.text('Reload patient record'));
        await tester.pumpAndSettle();
        await tester.ensureVisible(review);
        await tester.tap(review);
        await tester.pumpAndSettle();
        await tester.tap(find.text('Send for review'));
        await tester.pumpAndSettle();
        expect(sends, 3);
        expect(keys.last, isNotEmpty);
        expect(keys.last, isNot(keys.first));
        expect(
          find.text('Date of birth queued for EHR review.'),
          findsOneWidget,
        );
        return;
      }
      if (action == 'new hold') {
        expect(find.text('Identity review required'), findsOneWidget);
        expect(find.text('Date of birth queued for EHR review.'), findsNothing);
        expect(review, findsNothing);
      }
      if (action == 'stale' || action == 'new hold') {
        expect(find.textContaining('The record changed.'), findsOneWidget);
        expect(find.text('Reload patient record'), findsOneWidget);
        expect(reads, interrupted ? 2 : 1);
      } else {
        expect(
          find.text('Date of birth queued for EHR review.'),
          findsOneWidget,
        );
        expect(reads, interrupted ? 3 : 2);
      }
    });
  }
}
