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
}
