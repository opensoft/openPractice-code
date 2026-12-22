import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:registry_staff/patients/ehr_link.dart';
import 'package:registry_staff/patients/record.dart';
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

Widget scoped(RegistryApi api, String office, {VoidCallback? onAccessLost}) =>
    MaterialApp(
      home: Scaffold(
        body: SingleChildScrollView(
          child: EhrLink(
            api: api,
            patientId: 'patient-1',
            scope: (practice: 'practice-1', office: office),
            onAccessLost: onAccessLost,
          ),
        ),
      ),
    );

void main() {
  testWidgets(
    'a stale confirmation checks the journal before allowing a new comparison',
    (tester) async {
      final requests = <String>[];
      final api = RegistryApi(
        MockClient((request) async {
          final op = request.url.path.split('.').last;
          requests.add(op);
          if (op == 'preview_ehr_link') return comparison;
          if (op == 'confirm_ehr_link')
            return http.Response('{"message":{"code":"refresh_search"}}', 409);
          expect(op, 'reconcile_ehr_link');
          expect(jsonDecode(request.body)['request'], {
            'patient_id': 'patient-1',
            'office_id': 'office-1',
            'practice_id': 'practice-1',
          });
          return http.Response(
            '{"message":{"status":"ok","result":{"status":"revision_rejected"}}}',
            200,
          );
        }),
        'synthetic',
      );
      await tester.pumpWidget(scoped(api, 'office-1'));
      await compare(tester);
      await tester.tap(find.byType(Checkbox));
      await tester.pumpAndSettle();
      await tester.tap(find.widgetWithText(FilledButton, 'Confirm link'));
      await tester.pumpAndSettle();
      expect(find.byType(TextField), findsNothing);
      expect(find.text('Create a new openChart patient'), findsNothing);
      await tester.tap(find.text('Check latest request'));
      await tester.pumpAndSettle();
      expect(find.byType(TextField), findsOneWidget);
      expect(find.textContaining('changed before linking'), findsOneWidget);
      expect(requests, [
        'preview_ehr_link',
        'confirm_ehr_link',
        'reconcile_ehr_link',
      ]);
    },
  );
  http.Response patientRecord({bool create = false}) {
    return http.Response(
      jsonEncode({
        'message': {
          'status': 'ok',
          'result': {
            'patient_id': 'patient-1',
            'practice_id': 'practice-1',
            'office_id': 'office-1',
            'facts_as_of': '2026-02-01',
            'legal_name': {'single': 'Synthetic Patient'},
            'birth_date': '1990-04-07',
            'administrative_sex': 'female',
            'contacts': {},
            'staff_actions': ['ehr_link', if (create) 'ehr_create'],
            'active': true,
          },
        },
      }),
      200,
    );
  }

  for (final path in ['history', 'date', 'confirmed before date']) {
    final dated = path != 'history';
    final confirmed = path == 'confirmed before date';
    testWidgets('scrolling and viewing $path preserve link state', (
      tester,
    ) async {
      final reply = Completer<http.Response>();
      final history = Completer<http.Response>();
      final calls = <String>[];
      final api = RegistryApi(
        MockClient((request) async {
          final method = request.url.path.split('.').last;
          calls.add(method);
          return switch (method) {
            'read_patient' =>
              calls.length == 1
                  ? patientRecord(create: confirmed)
                  : await history.future,
            'preview_ehr_link' => comparison,
            'confirm_ehr_link' => await reply.future,
            'reconcile_ehr_link' => http.Response(
              '{"message":{"status":"ok","result":{"status":"active"}}}',
              200,
            ),
            _ => throw StateError(method),
          };
        }),
        'synthetic',
      );
      await tester.binding.setSurfaceSize(const Size(650, 500));
      addTearDown(() => tester.binding.setSurfaceSize(null));
      await tester.pumpWidget(
        MaterialApp(
          home: PatientRecord(
            api: api,
            practiceId: 'practice-1',
            patientId: 'patient-1',
            onAccessLost: () => fail('unexpected denial'),
            onPatientChanged: (_) {},
          ),
        ),
      );
      await tester.pumpAndSettle();
      Future<void> tap(Finder f) async {
        await tester.pump(const Duration(milliseconds: 350));
        await Scrollable.ensureVisible(tester.element(f), alignment: 0.5);
        await tester.pump(const Duration(milliseconds: 350));
        await tester.tap(f);
        await tester.pump();
      }

      expect(
        find.text('Create a new openChart patient'),
        confirmed ? findsOneWidget : findsNothing,
      );
      await tester.enterText(
        find.widgetWithText(TextField, 'openChart patient ID'),
        'OC-1',
      );
      await tester.pumpAndSettle();
      await tap(find.widgetWithText(FilledButton, 'Compare records'));
      await tester.pumpAndSettle();
      await tap(find.byType(Checkbox));
      await tap(find.widgetWithText(FilledButton, 'Confirm link'));
      expect(calls.last, 'confirm_ehr_link');
      final scroll = tester.widget<ListView>(find.byType(ListView)).controller!;
      scroll.jumpTo(scroll.position.maxScrollExtent);
      await tester.pump();
      await tap(find.text(dated ? 'View date' : 'Show version history'));
      expect(calls.last, 'read_patient');
      if (confirmed) {
        reply.complete(
          http.Response(
            '{"message":{"status":"ok","result":{"status":"active"}}}',
            200,
          ),
        );
        await tester.pump();
      }
      if (dated) {
        history.complete(patientRecord(create: confirmed));
        await tester.pumpAndSettle();
        expect(find.byType(EhrLink), findsNothing);
      }
      if (!confirmed)
        reply.complete(
          http.Response('{"message":{"code":"outcome_indeterminate"}}', 503),
        );
      await tester.pump();
      if (dated) {
        scroll.jumpTo(scroll.position.maxScrollExtent);
        await tester.pumpAndSettle();
        await tap(find.text('View current record'));
      } else {
        history.complete(patientRecord(create: confirmed));
      }
      await tester.pumpAndSettle();
      scroll.jumpTo(0);
      await tester.pumpAndSettle();
      expect(find.text('Create a new openChart patient'), findsNothing);
      if (!confirmed) {
        expect(find.text('Check a link request'), findsOneWidget);
        await tap(find.text('Check latest request'));
        await tester.pumpAndSettle();
      }
      expect(find.text('Patient linked'), findsOneWidget);
      expect(calls, [
        'read_patient',
        'preview_ehr_link',
        'confirm_ehr_link',
        'read_patient',
        if (dated) 'read_patient',
        if (!confirmed) 'reconcile_ehr_link',
      ]);
    });
  }

  testWidgets('a denied link wipes the active patient record', (tester) async {
    var ended = 0;
    final api = RegistryApi(
      MockClient((request) async {
        if (request.url.path.endsWith('.read_patient')) {
          return patientRecord();
        }
        expect(request.url.path.endsWith('.preview_ehr_link'), isTrue);
        expect(jsonDecode(request.body)['request']['office_id'], 'office-1');
        return http.Response('{}', 403);
      }),
      'synthetic',
    );
    await tester.pumpWidget(
      MaterialApp(
        home: PatientRecord(
          api: api,
          practiceId: 'practice-1',
          patientId: 'patient-1',
          onAccessLost: () => ended++,
          onPatientChanged: (_) {},
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.textContaining('Synthetic Patient'), findsOneWidget);
    final input = find.widgetWithText(TextField, 'openChart patient ID');
    await tester.ensureVisible(input);
    await tester.enterText(input, 'OC-1');
    final button = find.widgetWithText(FilledButton, 'Compare records');
    await tester.ensureVisible(button);
    await tester.pumpAndSettle();
    await tester.tap(button);
    await tester.pumpAndSettle();
    expect(ended, 1);
    expect(find.byType(PatientRecord), findsOneWidget);
    expect(find.byType(EhrLink), findsNothing);
    expect(find.textContaining('Synthetic Patient'), findsNothing);
    expect(find.textContaining('1990-04-07'), findsNothing);
    expect(find.text('Reload patient record'), findsNothing);
    expect(find.text('Access ended. Sign in again.'), findsOneWidget);
  });
  testWidgets(
    'office-scoped link binds preview and confirmation and clears a previous comparison',
    (tester) async {
      final calls = <Record>[];
      final api = RegistryApi(
        MockClient((request) async {
          calls.add(jsonDecode(request.body)['request'] as Record);
          if (calls.length <= 2) return comparison;
          return http.Response('{"message":{"code":"refresh_search"}}', 409);
        }),
        'synthetic',
      );
      await tester.pumpWidget(scoped(api, 'office-1'));
      await compare(tester);
      expect(calls.single['office_id'], 'office-1');
      await tester.pumpWidget(scoped(api, 'office-2'));
      expect(find.text('Synthetic Patient'), findsNothing);
      expect(find.widgetWithText(FilledButton, 'Confirm link'), findsNothing);
      await compare(tester);
      expect(calls.last, {
        'practice_id': 'practice-1',
        'office_id': 'office-2',
        'patient_id': 'patient-1',
        'mode': 'link_existing',
        'ehr_patient_id': 'OC-1',
      });
      await tester.tap(find.byType(Checkbox));
      await tester.pumpAndSettle();
      await tester.tap(find.widgetWithText(FilledButton, 'Confirm link'));
      await tester.pumpAndSettle();
      expect(calls.last, {
        'practice_id': 'practice-1',
        'office_id': 'office-2',
        'comparison': 'opaque',
        'confirmed': true,
      });
    },
  );
  testWidgets(
    'access denial after leaving the link screen still ends the staff session',
    (tester) async {
      final pending = Completer<http.Response>();
      final api = RegistryApi(MockClient((_) => pending.future), 'synthetic');
      var ended = 0;
      await tester.pumpWidget(
        scoped(api, 'office-1', onAccessLost: () => ended++),
      );
      await tester.enterText(find.byType(TextField), 'OC-1');
      await tester.tap(find.widgetWithText(FilledButton, 'Compare records'));
      await tester.pump();
      await tester.pumpWidget(const SizedBox());
      pending.complete(http.Response('{}', 403));
      await tester.pumpAndSettle();
      expect(ended, 1);
    },
  );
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

  http.Response success(Record result) => http.Response(
    jsonEncode({
      'message': {'status': 'ok', 'result': result},
    }),
    200,
  );

  final recovered = {
    'practice': patient,
    'ehr': {...patient, 'name': 'Synthetic Chart'},
    'ehr_issuer': 'chart-test',
    'mode': 'comparison_required',
    'comparison': 'new-ticket',
  };

  testWidgets('recover the saved request without reusing the typed chart ID', (
    tester,
  ) async {
    final calls = <String>[];
    final bodies = <Record>[];
    final api = RegistryApi(
      MockClient((request) async {
        calls.add(request.url.path.split('.').last);
        bodies.add(jsonDecode(request.body)['request'] as Record);
        return switch (calls.length) {
          1 => success({'status': 'pending'}),
          2 => success({'status': 'comparison_required'}),
          3 => success(recovered),
          _ => success({'status': 'active'}),
        };
      }),
      'synthetic',
    );
    await tester.pumpWidget(widget(api, 'patient-1'));
    await tester.enterText(find.byType(TextField), 'UNRELATED-ID');
    final check = find.text('Check latest request');
    await tester.tap(check);
    await tester.pumpAndSettle();
    expect(find.textContaining('still pending'), findsOneWidget);
    expect(find.byType(TextField), findsNothing);
    expect(find.text('Create a new openChart patient'), findsNothing);
    await tester.tap(check);
    await tester.pumpAndSettle();
    expect(find.text('UNRELATED-ID'), findsNothing);
    expect(find.text('Synthetic Patient'), findsOneWidget);
    expect(find.text('Synthetic Chart'), findsOneWidget);
    final confirm = find.widgetWithText(FilledButton, 'Confirm link');
    expect(tester.widget<FilledButton>(confirm).onPressed, isNull);
    await tester.tap(find.byType(Checkbox));
    await tester.pumpAndSettle();
    await tester.ensureVisible(confirm);
    await tester.tap(confirm);
    await tester.pumpAndSettle();
    expect(find.text('Patient linked'), findsOneWidget);
    expect(find.text('Synthetic Chart'), findsNothing);
    expect(calls, [
      'reconcile_ehr_link',
      'reconcile_ehr_link',
      'compare_recovered_ehr_link',
      'confirm_recovered_ehr_link',
    ]);
    expect(bodies, [
      for (var i = 0; i < 3; ++i) {'patient_id': 'patient-1'},
      {'comparison': 'new-ticket', 'confirmed': true},
    ]);
  });

  testWidgets(
    'a stale recheck discards the ticket and needs another comparison',
    (tester) async {
      final api = RegistryApi(
        MockClient((request) async {
          return switch (request.url.path.split('.').last) {
            'reconcile_ehr_link' => success({'status': 'comparison_required'}),
            'compare_recovered_ehr_link' => success(recovered),
            'confirm_recovered_ehr_link' => http.Response(
              '{"message":{"code":"refresh_search"}}',
              409,
            ),
            _ => throw StateError('Unexpected operation'),
          };
        }),
        'synthetic',
      );
      await tester.pumpWidget(widget(api, 'patient-1'));
      final check = find.text('Check latest request');
      await tester.tap(check);
      await tester.pumpAndSettle();
      await tester.tap(find.byType(Checkbox));
      await tester.pumpAndSettle();
      final confirm = find.widgetWithText(FilledButton, 'Confirm link');
      await tester.ensureVisible(confirm);
      await tester.tap(confirm);
      await tester.pumpAndSettle();
      expect(find.text('Synthetic Chart'), findsNothing);
      expect(find.text('Create a new openChart patient'), findsNothing);
      await tester.tap(check);
      await tester.pumpAndSettle();
      expect(tester.widget<FilledButton>(confirm).onPressed, isNull);
      await tester.ensureVisible(find.text('Cancel'));
      await tester.tap(find.text('Cancel'));
      await tester.pumpAndSettle();
      expect(find.text('Synthetic Patient'), findsNothing);
      expect(find.byType(TextField), findsNothing);
      expect(check, findsOneWidget);
    },
  );

  testWidgets(
    'a patient switch while checking the receipt stops the next read',
    (tester) async {
      final pending = Completer<http.Response>();
      var calls = 0;
      final api = RegistryApi(
        MockClient((_) {
          calls++;
          return pending.future;
        }),
        'synthetic',
      );
      await tester.pumpWidget(widget(api, 'patient-1'));
      await tester.tap(find.text('Check latest request'));
      await tester.pump();
      await tester.pumpWidget(widget(api, 'patient-2'));
      pending.complete(success({'status': 'comparison_required'}));
      await tester.pumpAndSettle();
      expect(calls, 1);
      expect(find.textContaining('patient-2'), findsOneWidget);
    },
  );

  testWidgets('a late denial removes the recovered comparison', (tester) async {
    final late = Completer<http.Response>();
    final api = RegistryApi(
      MockClient((request) async {
        return switch (request.url.path.split('.').last) {
          'read_patient' => late.future,
          'reconcile_ehr_link' => success({'status': 'comparison_required'}),
          'compare_recovered_ehr_link' => success(recovered),
          _ => throw StateError('Unexpected operation'),
        };
      }),
      'synthetic',
      timeout: const Duration(seconds: 1),
    );
    await tester.pumpWidget(widget(api, 'patient-1'));
    final request = expectLater(
      api.call('read_patient', {'patient_id': 'patient-1'}),
      throwsA(isA<RegistryFailure>()),
    );
    await tester.pump(const Duration(seconds: 2));
    await request;
    await tester.tap(find.text('Check latest request'));
    await tester.pumpAndSettle();
    expect(find.text('Synthetic Chart'), findsOneWidget);
    late.complete(http.Response('', 403));
    await tester.pumpAndSettle();
    expect(find.text('Synthetic Chart'), findsNothing);
    expect(find.byType(Checkbox), findsNothing);
    expect(find.textContaining('access ended'), findsOneWidget);
  });

  for (final replaceSession in [false, true]) {
    testWidgets(
      'a previous patient denial applies only to its session (replace=$replaceSession)',
      (tester) async {
        final first = Completer<http.Response>();
        RegistryApi client() => RegistryApi(
          MockClient((request) async {
            final body = jsonDecode(request.body)['request'];
            if (body['patient_id'] == 'patient-1') return first.future;
            return switch (request.url.path.split('.').last) {
              'reconcile_ehr_link' => success({
                'status': 'comparison_required',
              }),
              'compare_recovered_ehr_link' => success(recovered),
              _ => throw StateError('Unexpected operation'),
            };
          }),
          'synthetic',
        );
        final api = client();
        await tester.pumpWidget(widget(api, 'patient-1'));
        await tester.tap(find.text('Check latest request'));
        await tester.pump();
        await tester.pumpWidget(
          widget(replaceSession ? client() : api, 'patient-2'),
        );
        await tester.tap(find.text('Check latest request'));
        await tester.pumpAndSettle();
        expect(find.text('Synthetic Chart'), findsOneWidget);
        first.complete(http.Response('', 403));
        await tester.pumpAndSettle();
        expect(
          find.text('Synthetic Chart'),
          replaceSession ? findsOneWidget : findsNothing,
        );
        expect(
          find.byType(Checkbox),
          replaceSession ? findsOneWidget : findsNothing,
        );
        expect(
          find.textContaining('access ended'),
          replaceSession ? findsNothing : findsOneWidget,
        );
      },
    );
  }
  testWidgets('a missing record cannot become a comparison', (tester) async {
    final api = RegistryApi(
      MockClient((request) async {
        return switch (request.url.path.split('.').last) {
          'reconcile_ehr_link' => success({'status': 'comparison_required'}),
          'compare_recovered_ehr_link' => success({
            ...recovered,
            'practice': {},
          }),
          _ => throw StateError('Unexpected operation'),
        };
      }),
      'synthetic',
    );
    await tester.pumpWidget(widget(api, 'patient-1'));
    await tester.tap(find.text('Check latest request'));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    expect(find.byType(Checkbox), findsNothing);
    expect(find.text('The current comparison is unavailable.'), findsOneWidget);
    expect(find.text('Check latest request'), findsOneWidget);
  });

  testWidgets(
    'a saved hold returned by confirm needs a fresh unchecked comparison',
    (tester) async {
      final calls = <String>[];
      final api = RegistryApi(
        MockClient((request) async {
          final op = request.url.path.split('.').last;
          calls.add(op);
          return switch (op) {
            'preview_ehr_link' => comparison,
            'confirm_ehr_link' => success({'status': 'comparison_required'}),
            'compare_recovered_ehr_link' => success(recovered),
            'confirm_recovered_ehr_link' => success({'status': 'active'}),
            _ => throw StateError('Unexpected operation'),
          };
        }),
        'synthetic',
      );
      await tester.pumpWidget(widget(api, 'patient-1'));
      await compare(tester);
      final confirm = find.widgetWithText(FilledButton, 'Confirm link');
      Future<void> sign() async {
        await tester.tap(find.byType(Checkbox));
        await tester.pumpAndSettle();
        await tester.ensureVisible(confirm);
        await tester.tap(confirm);
        await tester.pumpAndSettle();
      }

      await sign();
      expect(find.text('Synthetic Chart'), findsOneWidget);
      expect(tester.widget<FilledButton>(confirm).onPressed, isNull);
      await sign();
      expect(find.text('Patient linked'), findsOneWidget);
      expect(calls, [
        'preview_ehr_link',
        'confirm_ehr_link',
        'compare_recovered_ehr_link',
        'confirm_recovered_ehr_link',
      ]);
    },
  );
  testWidgets(
    'a confirmation lost before the registry can retry only the original ticket',
    (tester) async {
      final requests = <String>[];
      final api = RegistryApi(
        MockClient((request) async {
          final op = request.url.path.split('.').last;
          if (op == 'preview_ehr_link') return comparison;
          if (op == 'reconcile_ehr_link')
            return http.Response(
              '{"message":{"code":"outcome_indeterminate"}}',
              409,
            );
          expect(op, 'confirm_ehr_link');
          requests.add(request.body);
          if (requests.length == 1) throw http.ClientException('offline');
          return success({'status': 'active'});
        }),
        'synthetic',
      );
      await tester.pumpWidget(widget(api, 'patient-1'));
      await compare(tester);
      await tester.tap(find.byType(Checkbox));
      await tester.pumpAndSettle();
      await tester.tap(find.widgetWithText(FilledButton, 'Confirm link'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Check latest request'));
      await tester.pumpAndSettle();
      expect(find.byType(TextField), findsNothing);
      expect(requests, hasLength(1));
      await tester.tap(find.text('Retry original request'));
      await tester.pumpAndSettle();
      expect(requests, hasLength(2));
      expect(requests.first, requests.last);
      expect(find.text('Patient linked'), findsOneWidget);
    },
  );

  testWidgets(
    'an expired pending ticket requires a new comparison of that request',
    (tester) async {
      var confirms = 0;
      var checks = 0;
      final api = RegistryApi(
        MockClient((request) async {
          final body = jsonDecode(request.body)['request'];
          switch (request.url.path.split('.').last) {
            case 'preview_ehr_link':
              return comparison;
            case 'confirm_ehr_link':
              confirms++;
              expect(body, {
                'comparison': confirms == 3 ? 'refreshed' : 'opaque',
                'confirmed': true,
              });
              if (confirms == 1)
                return http.Response(
                  '{"message":{"code":"outcome_indeterminate"}}',
                  409,
                );
              if (confirms == 2)
                return http.Response(
                  '{"message":{"code":"refresh_search"}}',
                  409,
                );
              return success({'status': 'active'});
            case 'reconcile_ehr_link':
              return success(
                ++checks == 1
                    ? {}
                    : {'status': 'pending', 'link_id': 'original-link'},
              );
            case 'compare_pending_ehr_link':
              expect(body, {
                'patient_id': 'patient-1',
                'link_id': 'original-link',
              });
              return success({
                ...recovered,
                'comparison': 'refreshed',
                'mode': 'link_existing',
              });
            default:
              throw StateError('Unexpected operation');
          }
        }),
        'synthetic',
      );
      await tester.pumpWidget(widget(api, 'patient-1'));
      await compare(tester);
      final confirm = find.widgetWithText(FilledButton, 'Confirm link');
      Future<void> sign() async {
        await tester.tap(find.byType(Checkbox));
        await tester.pumpAndSettle();
        await tester.ensureVisible(confirm);
        await tester.tap(confirm);
        await tester.pumpAndSettle();
      }

      await sign();
      final check = find.text('Check latest request');
      await tester.tap(check);
      await tester.pumpAndSettle();
      expect(find.text('Retry original request'), findsNothing);
      expect(find.byType(TextField), findsNothing);
      await tester.tap(check);
      await tester.pumpAndSettle();
      await tester.tap(find.text('Retry original request'));
      await tester.pumpAndSettle();
      await tester.tap(check);
      await tester.pumpAndSettle();
      expect(find.text('Retry original request'), findsNothing);
      await tester.tap(find.text('Review original request'));
      await tester.pumpAndSettle();
      expect(tester.widget<FilledButton>(confirm).onPressed, isNull);
      await sign();
      expect(find.text('Patient linked'), findsOneWidget);
      expect(confirms, 3);
    },
  );
  testWidgets(
    'only an empty journal allows fresh selection after an offline expiry',
    (tester) async {
      var attempts = 0;
      final api = RegistryApi(
        MockClient((request) async {
          switch (request.url.path.split('.').last) {
            case 'preview_ehr_link':
              return comparison;
            case 'confirm_ehr_link':
              if (++attempts == 1) throw http.ClientException('offline');
              return http.Response(
                '{"message":{"code":"refresh_search"}}',
                409,
              );
            case 'reconcile_ehr_link':
              return success({'status': 'no_request'});
            default:
              throw StateError('Unexpected operation');
          }
        }),
        'synthetic',
      );
      await tester.pumpWidget(widget(api, 'patient-1'));
      await compare(tester);
      await tester.tap(find.byType(Checkbox));
      await tester.pumpAndSettle();
      await tester.tap(find.widgetWithText(FilledButton, 'Confirm link'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('Retry original request'));
      await tester.pumpAndSettle();
      expect(find.byType(TextField), findsNothing);
      await tester.tap(find.text('Check latest request'));
      await tester.pumpAndSettle();
      expect(find.textContaining('No saved request'), findsOneWidget);
      expect(find.byType(TextField), findsOneWidget);
      await compare(tester);
      expect(
        tester
            .widget<FilledButton>(
              find.widgetWithText(FilledButton, 'Confirm link'),
            )
            .onPressed,
        isNull,
      );
      expect(attempts, 2);
    },
  );
}
