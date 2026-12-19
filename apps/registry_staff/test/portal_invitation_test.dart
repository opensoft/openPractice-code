import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:registry_staff/patients/portal_invitation.dart';
import 'package:registry_staff/registry_api.dart';

http.Response reply(Record data) => http.Response.bytes(
  utf8.encode(
    jsonEncode({
      'message': {'status': 'ok', 'result': data},
    }),
  ),
  200,
);

Widget view(
  RegistryApi api, {
  String patient = 'first',
  ValueChanged<RegistryFailure>? lost,
}) => MaterialApp(
  home: Scaffold(
    body: PortalInvitation(
      api: api,
      practice: 'practice',
      office: 'office',
      patient: patient,
      name: 'Test $patient',
      enabled: true,
      onAccessLost: lost ?? (_) => fail('Unexpected loss of access'),
    ),
  ),
);

void main() {
  testWidgets('standard registry build does not call the synthetic owner', (
    tester,
  ) async {
    final api = RegistryApi(
      MockClient((request) => throw StateError('unexpected call')),
      'csrf',
    );
    await tester.pumpWidget(view(api));
    await tester.pumpAndSettle();
    expect(find.byType(TextButton), findsNothing);
  });

  testWidgets(
    'invite requires a masked preview and a separate confirmation before dispatch',
    (tester) async {
      final steps = ['status', 'preview', 'confirm', 'dispatch', 'revoke'];
      final states = ['none', 'preview', 'confirmed', 'sent', 'stopped'];
      var count = 0;
      final api = RegistryApi(
        MockClient((request) async {
          expect(request.method, 'POST');
          expect(
            request.url.path,
            '/api/method/open_practice._t026.invitation_v1',
          );
          expect(request.headers['x-frappe-csrf-token'], 'csrf');
          final action = steps[count];
          expect(jsonDecode(request.body)['request'], {
            'practice_id': 'practice',
            'office_id': 'office',
            'patient_id': 'first',
            'action': action,
            if (count > 0) 'revision': 'r$count',
          });
          return reply({
            'available': true,
            'state': states[count++],
            'revision': 'r$count',
            if (action == 'preview') 'masked': 'a***@example.invalid',
            if (action == 'confirm') 'confirmed': true,
            if (action == 'dispatch') 'revoke': true,
          });
        }),
        'csrf',
        portalInvitations: true,
      );
      await tester.pumpWidget(view(api));
      await tester.pumpAndSettle();
      for (final label in [
        'Invite to portal',
        'Confirm invitation',
        'Dispatch invitation',
        'Revoke invitation',
      ]) {
        if (count == 2) {
          expect(
            find.text('Confirm Test first · a***@example.invalid'),
            findsOneWidget,
          );
          expect(find.text('Dispatch invitation'), findsNothing);
        }
        await tester.tap(find.text(label));
        await tester.pumpAndSettle();
      }
      expect(count, 5);
      expect(find.text('Invitation · stopped'), findsOneWidget);
    },
  );

  testWidgets(
    'a late masked destination cannot follow a switch to an ineligible patient',
    (tester) async {
      final first = Completer<http.Response>();
      final api = RegistryApi(
        MockClient((request) async {
          final body = jsonDecode(request.body)['request'];
          if (body['patient_id'] == 'second')
            return reply({'available': false});
          if (body['action'] == 'preview') return first.future;
          return reply({'available': true, 'revision': 'r', 'state': 'none'});
        }),
        'csrf',
        portalInvitations: true,
      );
      await tester.pumpWidget(view(api));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Invite to portal'));
      await tester.pump();
      await tester.pumpWidget(view(api, patient: 'second'));
      await tester.pumpAndSettle();
      first.complete(
        reply({
          'available': true,
          'revision': 'r2',
          'state': 'preview',
          'masked': 'a***@example.invalid',
        }),
      );
      await tester.pumpAndSettle();
      expect(find.byType(TextButton), findsNothing);
      expect(find.textContaining('example.invalid'), findsNothing);
    },
  );

  testWidgets(
    'a held email offers assistance and access loss ends the session',
    (tester) async {
      var ended = false;
      final api = RegistryApi(
        MockClient((request) async {
          final action = jsonDecode(request.body)['request']['action'];
          if (action == 'assist') return http.Response('', 403);
          return reply({
            'available': true,
            'revision': 'r',
            'state': 'stopped',
            'held': true,
            'assist': true,
          });
        }),
        'csrf',
        portalInvitations: true,
      );
      await tester.pumpWidget(
        view(api, lost: (failure) => ended = failure.accessLost),
      );
      await tester.pumpAndSettle();
      expect(find.text('Dispatch invitation'), findsNothing);
      await tester.tap(find.text('Assist in person'));
      await tester.pumpAndSettle();
      expect(ended, isTrue);
    },
  );
}
