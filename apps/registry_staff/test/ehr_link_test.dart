import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:registry_staff/patients/ehr_link.dart';
import 'package:registry_staff/registry_api.dart';

const patient = {
  'name': 'Synthetic Patient',
  'birth_date': '1990-04-07',
  'administrative_sex': 'female',
};
final comparison = http.Response(
  jsonEncode({
    'message': {
      'status': 'ok',
      'result': {
        'practice': patient,
        'ehr': patient,
        'ehr_issuer': 'chart-test',
        'mode': 'link_existing',
        'comparison': 'opaque',
      },
    },
  }),
  200,
);
Widget widget(RegistryApi api, String id) => MaterialApp(
  home: Scaffold(
    body: SingleChildScrollView(
      child: EhrLink(api: api, patientId: id),
    ),
  ),
);

Future<void> compare(WidgetTester tester) async {
  await tester.enterText(find.byType(TextField), 'OC-1');
  await tester.tap(find.widgetWithText(FilledButton, 'Compare records'));
  await tester.pumpAndSettle();
}

void main() {
  testWidgets(
    'only explicit confirmation sends the opaque ticket and stale comparisons clear',
    (tester) async {
      final calls = <Record>[];
      final api = RegistryApi(
        MockClient((request) async {
          calls.add(jsonDecode(request.body)['request'] as Record);
          if (calls.length == 1) return comparison;
          return http.Response('{"message":{"code":"refresh_search"}}', 409);
        }),
        'synthetic',
      );
      await tester.pumpWidget(widget(api, 'patient-1'));
      await compare(tester);
      expect(calls.single, {
        'patient_id': 'patient-1',
        'mode': 'link_existing',
        'ehr_patient_id': 'OC-1',
      });
      expect(find.text('Synthetic Patient'), findsNWidgets(2));
      final confirm = find.widgetWithText(FilledButton, 'Confirm link');
      expect(tester.widget<FilledButton>(confirm).onPressed, isNull);
      await tester.tap(find.byType(Checkbox));
      await tester.pumpAndSettle();
      await tester.tap(confirm);
      await tester.pumpAndSettle();
      expect(calls.length, 2);
      expect(calls.last, {'comparison': 'opaque', 'confirmed': true});
      expect(find.text('Synthetic Patient'), findsNothing);
      expect(find.textContaining('compare again'), findsOneWidget);
    },
  );

  testWidgets('switching patients drops an outstanding comparison', (
    tester,
  ) async {
    final pending = Completer<http.Response>();
    final api = RegistryApi(MockClient((_) => pending.future), 'synthetic');
    await tester.pumpWidget(widget(api, 'patient-1'));
    await tester.enterText(find.byType(TextField), 'OC-1');
    await tester.tap(find.widgetWithText(FilledButton, 'Compare records'));
    await tester.pump();
    await tester.pumpWidget(widget(api, 'patient-2'));
    pending.complete(comparison);
    await tester.pumpAndSettle();
    expect(find.text('Synthetic Patient'), findsNothing);
    expect(find.text('OC-1'), findsNothing);
    expect(find.textContaining('patient-2'), findsOneWidget);
  });
}
