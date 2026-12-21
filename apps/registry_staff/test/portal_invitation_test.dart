import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:material_ui/material_ui.dart';
import 'package:registry_staff/patients/portal_invitation.dart';
import 'package:registry_staff/registry_api.dart';
import 'package:registry_staff/workspace.dart';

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

const _testMethod = 'open_practice.patient_portal.staff.invitation_v1';

void main() {
  Future<void> search(
    WidgetTester tester,
    List<String> lookups, {
    bool canRead = true,
    bool lifecycle = false,
    Completer<http.Response>? preview,
    Completer<http.Response>? revoke,
    Completer<http.Response>? sessions,
    Completer<void>? history,
  }) async {
    Record patient(String id) => {
      'patient_id': id,
      'legal_name': {'single': 'Test $id'},
      'active': true,
    };

    final api = RegistryApi(
      MockClient((request) async {
        final body = jsonDecode(request.body)['request'];
        switch (request.url.path.split('.').last) {
          case 'staff_contexts':
            return reply({
              'contexts': [
                {
                  'practice_id': 'practice',
                  'office_id': 'office',
                  'practice_label': 'Synthetic Practice',
                  'office_label': 'Synthetic Office',
                  'can_search': true,
                  'can_read': canRead,
                  'can_review_patient_lifecycle': lifecycle,
                  'can_schedule': sessions != null,
                },
              ],
            });
          case 'search_candidates':
            return reply({
              'items': [
                patient('first'),
                {
                  ...patient('second'),
                  'identity_group': {
                    'group_id': 'linked',
                    'members': [
                      {...patient('second'), 'role_kind': 'patient'},
                    ],
                  },
                },
              ],
            });
          case 'list_patient_lifecycle_reviews':
            return reply({
              'items': [
                {'kind': 'hard_delete', 'review_id': 'removal1'},
              ],
            });
          case 'read_review':
            return reply({
              'review_id': 'removal1',
              'patient_id': 'first',
              'blocker': 'linked_activity',
            });
          case 'read_patient':
            if (body['include_history'] == true) await history?.future;
            return reply({
              ...patient(body['patient_id'] as String),
              'office_id': 'office',
              'facts_as_of': '2026-12-01',
              'birth_date': '1990-01-01',
              'administrative_sex': 'unknown',
              'contacts': {'phones': [], 'emails': [], 'addresses': []},
              'coverages': [],
            });
          case 'list_sessions':
            return sessions!.future;
          case 'invitation_v1':
            expect(request.url.path, '/api/method/$_testMethod');
            if ((sessions != null || history != null) &&
                body['patient_id'] == 'first') {
              if (body['action'] == 'preview') {
                return reply({
                  'available': true,
                  'state': 'preview',
                  'masked': 'a***@example.invalid',
                  'revision': 'preview',
                });
              }
              if (body['action'] == 'confirm') {
                return reply({
                  'available': true,
                  'state': 'confirmed',
                  'confirmed': true,
                  'revision': 'confirmed',
                });
              }
            }
            if (body['action'] == 'preview') return preview!.future;
            if (body['action'] == 'revoke') return revoke!.future;
            expect(body['action'], 'status');
            lookups.add(body['patient_id'] as String);
            if (!canRead) return http.Response('', 403);
            if (revoke != null && body['patient_id'] == 'first') {
              return reply({
                'available': true,
                'revision': 'r',
                'state': revoke.isCompleted ? 'stopped' : 'sent',
                'revoke': !revoke.isCompleted,
              });
            }
            return reply({'available': true, 'revision': 'r', 'state': 'none'});
          default:
            throw StateError('Unexpected registry request');
        }
      }),
      'csrf',
      portalInvitationMethod: _testMethod,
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
    final fields = find.byType(TextField);
    await tester.enterText(fields.at(0), 'Test');
    await tester.enterText(fields.at(1), 'First');
    await tester.enterText(fields.at(2), '1990-01-01');
    await tester.tap(find.text('Search patients'));
    await tester.pumpAndSettle();
  }

  Future<void> openRecord(WidgetTester tester, String id) async {
    await tester.tap(find.text('Test $id'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Open patient record'));
    await tester.pumpAndSettle();
    expect(find.text('Contact and coverage'), findsOneWidget);
  }

  testWidgets('search-only staff never request invitation status', (
    tester,
  ) async {
    final lookups = <String>[];
    await search(tester, lookups, canRead: false);
    expect(lookups, isEmpty);
    expect(find.text('Test first'), findsOneWidget);
    expect(find.text('Test second'), findsOneWidget);
    expect(find.byType(PortalInvitation), findsNothing);
  });

  testWidgets('Back refreshes only the visited invitation in search', (
    tester,
  ) async {
    final lookups = <String>[];
    await search(tester, lookups);
    expect(lookups, unorderedEquals(['first', 'second']));
    for (final id in ['first', 'second', 'first']) {
      await openRecord(tester, id);
      lookups.clear();
      await tester.pageBack();
      await tester.pumpAndSettle();
      expect(lookups, [id]);
      expect(find.byType(PortalInvitation), findsNWidgets(2));
    }
  });

  testWidgets('selecting a second patient retains the confirmed invitation', (
    tester,
  ) async {
    final sessions = Completer<http.Response>();
    final lookups = <String>[];
    await search(tester, lookups, sessions: sessions);
    await tester.tap(find.text('Invite to portal').first);
    await tester.pumpAndSettle();
    await tester.tap(find.text('Confirm invitation'));
    await tester.pumpAndSettle();
    expect(find.text('Dispatch invitation'), findsOneWidget);
    lookups.clear();
    await tester.tap(find.text('Test second'));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 50));
    expect(find.byType(LinearProgressIndicator), findsOneWidget);
    sessions.complete(
      reply({'locations': [], 'providers': [], 'sessions': []}),
    );
    await tester.pumpAndSettle();
    expect(lookups, isEmpty);
    expect(find.text('Dispatch invitation'), findsOneWidget);
  });

  testWidgets('record history preserves a confirmed invitation', (
    tester,
  ) async {
    final history = Completer<void>();
    final lookups = <String>[];
    await search(tester, lookups, history: history);
    await openRecord(tester, 'first');
    await tester.tap(find.text('Invite to portal'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Confirm invitation'));
    await tester.pumpAndSettle();
    expect(find.text('Dispatch invitation'), findsOneWidget);
    lookups.clear();
    final show = find.text('Show version history');
    await tester.ensureVisible(show);
    await tester.tap(show);
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 50));
    expect(find.byType(LinearProgressIndicator), findsOneWidget);
    history.complete();
    await tester.pumpAndSettle();
    expect(lookups, isEmpty);
    expect(find.text('Dispatch invitation'), findsOneWidget);
    expect(find.text('Hide version history'), findsOneWidget);
  });

  testWidgets('lifecycle record revoke refreshes the matching search row', (
    tester,
  ) async {
    final revoke = Completer<http.Response>();
    final lookups = <String>[];
    await search(tester, lookups, lifecycle: true, revoke: revoke);
    expect(find.text('Invitation · sent'), findsOneWidget);
    for (final label in [
      'Patient lifecycle reviews',
      'Review removal',
      'Open patient record',
      'Revoke invitation',
    ]) {
      await tester.ensureVisible(find.text(label));
      await tester.tap(find.text(label));
      await tester.pumpAndSettle();
    }
    revoke.complete(
      reply({'available': true, 'revision': 'new', 'state': 'stopped'}),
    );
    await tester.pumpAndSettle();
    expect(find.text('Invitation · stopped'), findsOneWidget);
    lookups.clear();
    await tester.pageBack();
    await tester.pumpAndSettle();
    await tester.pageBack();
    await tester.pumpAndSettle();
    expect(find.text('Invitation · stopped'), findsOneWidget);
    expect(find.text('Invitation · sent'), findsNothing);
    expect(find.text('Revoke invitation'), findsNothing);
    expect(lookups, ['first']);
  });

  testWidgets('Back waits for a pending revoke before refreshing search', (
    tester,
  ) async {
    final revoke = Completer<http.Response>();
    final lookups = <String>[];
    await search(tester, lookups, revoke: revoke);
    await openRecord(tester, 'first');
    await tester.tap(find.text('Revoke invitation'));
    await tester.pumpAndSettle();
    lookups.clear();
    await tester.pageBack();
    await tester.pumpAndSettle();
    expect(lookups, isEmpty);
    revoke.complete(
      reply({'available': true, 'revision': 'new', 'state': 'stopped'}),
    );
    await tester.pumpAndSettle();
    expect(lookups, ['first']);
    expect(find.text('Invitation · stopped'), findsOneWidget);
    expect(find.text('Revoke invitation'), findsNothing);
    expect(find.text('Invitation · sent'), findsNothing);
  });

  testWidgets('Back waits past the UI timeout for a late successful revoke', (
    tester,
  ) async {
    final revoke = Completer<http.Response>();
    final lookups = <String>[];
    await search(tester, lookups, revoke: revoke);
    await openRecord(tester, 'first');
    await tester.tap(find.text('Revoke invitation'));
    await tester.pump();
    // Return halfway through the 20-second request deadline. The write
    // times out before the search row's own bounded wait expires.
    await tester.pump(const Duration(seconds: 10));
    lookups.clear();
    await tester.pageBack();
    await tester.pumpAndSettle();
    await tester.pump(const Duration(seconds: 10));
    await tester.pumpAndSettle();
    expect(lookups, isEmpty);
    expect(find.text('Invitation · sent'), findsNothing);
    revoke.complete(
      reply({'available': true, 'revision': 'new', 'state': 'stopped'}),
    );
    await tester.pumpAndSettle();
    expect(lookups, ['first']);
    expect(find.text('Invitation · stopped'), findsOneWidget);
    expect(find.text('Revoke invitation'), findsNothing);
  });

  testWidgets('a pending invitation bounds refresh and frees on client error', (
    tester,
  ) async {
    final revoke = Completer<http.Response>();
    final lookups = <String>[];
    await search(tester, lookups, revoke: revoke);
    await tester.tap(find.text('Revoke invitation'));
    await tester.pump();
    await tester.pump(const Duration(seconds: 21));
    await tester.pumpAndSettle();
    lookups.clear();
    await tester.tap(find.text('Refresh invitation status'));
    await tester.pump();
    await tester.pump(const Duration(seconds: 21));
    await tester.pumpAndSettle();
    expect(lookups, isEmpty);
    expect(find.text('Refresh invitation status'), findsOneWidget);
    await openRecord(tester, 'second');
    expect(lookups, ['second']);
    await tester.pageBack();
    await tester.pumpAndSettle();
    lookups.clear();
    revoke.completeError(http.ClientException('connection interrupted'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Refresh invitation status'));
    await tester.pumpAndSettle();
    expect(lookups, ['first']);
    expect(find.text('Invitation · stopped'), findsOneWidget);
  });

  testWidgets('a timed-out invitation denial still clears the workspace', (
    tester,
  ) async {
    final revoke = Completer<http.Response>();
    await search(tester, [], revoke: revoke);
    await tester.tap(find.text('Revoke invitation'));
    await tester.pump();
    await tester.pump(const Duration(seconds: 21));
    await tester.pumpAndSettle();
    expect(find.text('Refresh invitation status'), findsOneWidget);
    revoke.complete(http.Response('', 403));
    await tester.pumpAndSettle();
    expect(find.text('Return home to sign in'), findsOneWidget);
    expect(find.byType(PortalInvitation), findsNothing);
  });

  for (final assisted in [false, true]) {
    final channel = assisted ? 'assisted' : 'email';
    testWidgets('scrolling preserves the $channel invitation until sent', (
      tester,
    ) async {
      final scroll = ScrollController();
      addTearDown(scroll.dispose);
      final requests = <String>[];
      final preview = Completer<void>();
      var state = 'none';
      final api = RegistryApi(
        MockClient((request) async {
          final body = jsonDecode(request.body)['request'];
          final action = body['action'] as String;
          requests.add(action);
          if (action == 'preview') await preview.future;
          if (action != 'status') expect(body['revision'], state);
          state = switch (action) {
            'status' => state,
            'preview' => assisted ? 'stopped' : 'preview',
            'assist' => 'preview',
            'confirm' => 'confirmed',
            'dispatch' => 'sent',
            _ => throw StateError(action),
          };
          // The installed registry returns action controls only on writes.
          return reply({
            'available': true,
            'revision': state,
            'state': state,
            if (action != 'status' && state == 'preview')
              'masked': assisted ? 'In person' : 'a***@example.invalid',
            if (action == 'confirm') 'confirmed': true,
            if (action == 'preview' && assisted) ...{
              'assist': true,
              'held': true,
            },
          });
        }),
        'csrf',
        portalInvitationMethod: _testMethod,
      );
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: ListView(
              controller: scroll,
              children: [
                PortalInvitation(
                  api: api,
                  practice: 'practice',
                  office: 'office',
                  patient: 'first',
                  name: 'Test first',
                  enabled: true,
                  onAccessLost: (_) => fail('Unexpected loss of access'),
                ),
                const SizedBox(height: 3000),
              ],
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();
      for (final label in [
        'Invite to portal',
        if (assisted) 'Assist in person',
        'Confirm invitation',
        'Dispatch invitation',
      ]) {
        await tester.tap(find.text(label));
        await tester.pump();
        scroll.jumpTo(1600);
        await tester.pump();
        if (!preview.isCompleted) preview.complete();
        await tester.pumpAndSettle();
        scroll.jumpTo(0);
        await tester.pumpAndSettle();
      }
      expect(requests, [
        'status',
        'preview',
        if (assisted) 'assist',
        'confirm',
        'dispatch',
        'status',
      ]);
    });
  }

  testWidgets('a stopped assisted handoff gives channel-neutral guidance', (
    tester,
  ) async {
    final api = RegistryApi(
      MockClient((request) async {
        final action = jsonDecode(request.body)['request']['action'];
        return reply({
          'available': true,
          'revision': 'r',
          'state': action == 'assist' ? 'preview' : 'stopped',
          'assist': true,
          'held': action == 'confirm',
          if (action == 'assist') 'masked': 'In person',
        });
      }),
      'csrf',
      portalInvitationMethod: _testMethod,
    );
    await tester.pumpWidget(view(api));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Assist in person'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Confirm invitation'));
    await tester.pumpAndSettle();
    expect(
      find.text('Invitation stopped. No invitation sent.'),
      findsOneWidget,
    );
    expect(find.textContaining('Email unavailable'), findsNothing);
  });

  testWidgets('a denial after Back clears the replacement patient record', (
    tester,
  ) async {
    final preview = Completer<http.Response>();
    await search(tester, [], preview: preview);
    await openRecord(tester, 'first');
    await tester.tap(find.text('Invite to portal'));
    await tester.pumpAndSettle();
    await tester.pageBack();
    await tester.pumpAndSettle();
    await openRecord(tester, 'second');
    preview.complete(http.Response('', 403));
    await tester.pumpAndSettle();
    expect(find.text('Return home to sign in'), findsOneWidget);
    expect(find.text('Test first'), findsNothing);
    expect(find.text('Test second'), findsNothing);
    expect(find.text('Contact and coverage'), findsNothing);
  });

  test('no invitation method means no requests on either API path', () async {
    var calls = 0;
    final api = RegistryApi(
      MockClient((request) async {
        calls++;
        return reply({'available': true});
      }),
      'csrf',
    );
    final request = {
      'practice_id': 'practice',
      'office_id': 'office',
      'patient_id': 'first',
      'action': 'status',
    };
    expect(api.portalInvitations, isFalse);
    await expectLater(api.invitation(request), throwsA(isA<RegistryFailure>()));
    await expectLater(
      api.call('portal_invitation', request),
      throwsA(isA<RegistryFailure>()),
    );
    expect(calls, 0);
  });

  test('a site method applies only to portal invitations', () async {
    final calls = <Uri>[];
    final api = RegistryApi(
      MockClient((request) async {
        expect(request.method, 'POST');
        expect(request.headers['x-frappe-csrf-token'], 'csrf');
        calls.add(request.url);
        return reply({'available': true});
      }),
      'csrf',
      portalInvitationMethod: 'open_practice.test_site.portal.invitation_v1',
    );
    expect(api.portalInvitations, isTrue);
    await api.invitation({
      'practice_id': 'practice',
      'office_id': 'office',
      'patient_id': 'first',
      'action': 'status',
    });
    await api.call('read_patient', {'practice_id': 'practice'});
    expect(calls.map((uri) => uri.toString()), [
      '/api/method/open_practice.test_site.portal.invitation_v1',
      '/api/method/open_practice.registry.api.v1.read_patient',
    ]);
  });

  test('an invalid invitation method keeps the registry usable', () async {
    for (final method in [
      'https://example.test/invitation_v1',
      '/api/method/open_practice.portal.invitation_v1',
      'open_practice..invitation_v1',
      'another_app.portal.invitation_v1',
      'open_practice.site.invitation_v1?mode=test',
      'open_practice.site.invitation_v1#other',
      'open_practice.site.other',
      'open_practice.site.invitation_v1\n',
    ]) {
      final calls = <String>[];
      final api = RegistryApi(
        MockClient((request) async {
          calls.add(request.url.path);
          return reply({'available': true});
        }),
        'csrf',
        portalInvitationMethod: method,
      );
      expect(api.portalInvitations, isFalse);
      await expectLater(
        api.call('portal_invitation', {}),
        throwsA(isA<RegistryFailure>()),
      );
      await api.call('staff_contexts', {});
      expect(calls, [
        '/api/method/open_practice.registry.api.v1.staff_contexts',
      ]);
    }
  });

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
            '/api/method/open_practice.patient_portal.staff.invitation_v1',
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
        portalInvitationMethod: _testMethod,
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
        portalInvitationMethod: _testMethod,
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
        portalInvitationMethod: _testMethod,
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
