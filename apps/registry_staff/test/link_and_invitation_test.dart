import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:registry_staff/patients/ehr_link.dart';
import 'package:registry_staff/patients/portal_invitation.dart';
import 'package:registry_staff/patients/record.dart';
import 'package:registry_staff/registry_api.dart';

const _method = 'open_practice.patient_portal.staff.invitation_v1';
const _site = {'practice_id': 'practice-1', 'office_id': 'office-1'};
const _scope = {..._site, 'patient_id': 'patient-1'};
const _match = {
  'name': 'Synthetic Patient',
  'birth_date': '1990-04-07',
  'administrative_sex': 'female',
};

http.Response _reply(Record value) => http.Response.bytes(
  utf8.encode(
    jsonEncode({
      'message': {'status': 'ok', 'result': value},
    }),
  ),
  200,
);

void main() {
  Future<void> open(
    WidgetTester tester,
    List<String> calls, {
    bool active = true,
    bool portal = true,
    bool chart = true,
  }) async {
    final api = RegistryApi(
      MockClient((request) async {
        final method = request.url.path.split('.').last;
        final body = jsonDecode(request.body)['request'] as Record;
        calls.add(
          method == 'invitation_v1' ? 'invite-${body['action']}' : method,
        );
        switch (method) {
          case 'read_patient':
            expect(body['patient_id'], _scope['patient_id']);
            expect(body['practice_id'], _site['practice_id']);
            return _reply({
              ..._scope,
              'active': active,
              'facts_as_of': '2026-12-01',
              'legal_name': {'single': _match['name']},
              'birth_date': _match['birth_date'],
              'administrative_sex': 'female',
              'contacts': {},
              'staff_actions': [if (chart) 'ehr_link'],
            });
          case 'invitation_v1':
            expect(request.url.path, '/api/method/$_method');
            final action = body['action'];
            expect(body, {
              ..._scope,
              'action': action,
              if (action == 'preview') 'revision': 'portal-1',
              if (action == 'confirm') 'revision': 'portal-2',
            });
            return switch (action) {
              'status' => _reply({
                'available': true,
                'revision': 'portal-1',
                'state': 'none',
              }),
              'preview' => _reply({
                'available': true,
                'revision': 'portal-2',
                'state': 'preview',
                'masked': 'p***@example.invalid',
              }),
              'confirm' => _reply({
                'available': true,
                'revision': 'portal-3',
                'state': 'confirmed',
                'confirmed': true,
              }),
              _ => throw StateError('Unexpected portal action'),
            };
          case 'preview_ehr_link':
            expect(body, {
              ..._scope,
              'mode': 'link_existing',
              'ehr_patient_id': 'OC-1',
            });
            return _reply({
              'practice': _match,
              'ehr': _match,
              'ehr_issuer': 'chart-test',
              'mode': 'link_existing',
              'comparison': 'chart-1',
            });
          case 'confirm_ehr_link':
            expect(body, {
              ..._site,
              'comparison': 'chart-1',
              'confirmed': true,
            });
            return _reply({'status': 'active'});
          default:
            throw StateError('Unexpected staff request');
        }
      }),
      'synthetic',
      portalInvitationMethod: portal ? _method : '',
    );
    await tester.binding.setSurfaceSize(const Size(1000, 1700));
    addTearDown(() => tester.binding.setSurfaceSize(null));
    await tester.pumpWidget(
      MaterialApp(
        home: PatientRecord(
          api: api,
          practiceId: 'practice-1',
          patientId: 'patient-1',
          onAccessLost: () => fail('Unexpected end of staff access'),
          onPatientChanged: (_) {},
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.text('Synthetic Patient'), findsWidgets);
  }

  for (final setting in [
    (active: true, portal: false, chart: true),
    (active: true, portal: true, chart: false),
    (active: false, portal: true, chart: true),
  ]) {
    testWidgets('Patient record respects staff capabilities $setting', (
      tester,
    ) async {
      final calls = <String>[];
      await open(
        tester,
        calls,
        active: setting.active,
        portal: setting.portal,
        chart: setting.chart,
      );
      final showInvite = setting.active && setting.portal;
      final showChart = setting.active && setting.chart;
      expect(
        find.byType(PortalInvitation),
        showInvite ? findsOneWidget : findsNothing,
      );
      expect(find.byType(EhrLink), showChart ? findsOneWidget : findsNothing);
      expect(calls, ['read_patient', if (showInvite) 'invite-status']);
    });
  }

  testWidgets(
    'The patient record keeps chart and invitation confirmations separate',
    (tester) async {
      final calls = <String>[];
      await open(tester, calls);
      Future<void> tap(Finder finder) async {
        await tester.ensureVisible(finder);
        await tester.pumpAndSettle();
        await tester.tap(finder);
        await tester.pumpAndSettle();
      }

      await tap(find.text('Invite to portal'));
      await tester.enterText(
        find.widgetWithText(TextField, 'openChart patient ID'),
        'OC-1',
      );
      await tap(find.text('Compare records'));
      expect(find.text('Confirm invitation'), findsOneWidget);
      await tap(find.byType(Checkbox));
      await tap(find.text('Confirm link'));
      expect(find.text('Patient linked'), findsOneWidget);
      expect(find.text('Confirm invitation'), findsOneWidget);
      expect(find.text('Dispatch invitation'), findsNothing);
      await tap(find.text('Confirm invitation'));
      expect(find.text('Patient linked'), findsOneWidget);
      expect(find.text('Dispatch invitation'), findsOneWidget);
      expect(calls, [
        'read_patient',
        'invite-status',
        'invite-preview',
        'preview_ehr_link',
        'confirm_ehr_link',
        'invite-confirm',
      ]);
    },
  );
}
