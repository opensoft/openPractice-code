import 'dart:async';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:registry_staff/registry_api.dart';

void main() {
  test(
    'a denied API session drops pending results and prevents more requests',
    () async {
      final pending = Completer<http.Response>();
      final started = Completer<void>();
      var calls = 0;
      final api = RegistryApi(
        MockClient((request) async {
          calls++;
          if (calls == 1) {
            started.complete();
            return pending.future;
          }
          return http.Response('private-response', 401);
        }),
        'synthetic-csrf',
      );
      final denied = throwsA(
        isA<RegistryFailure>().having((e) => e.accessLost, 'access lost', true),
      );
      final search = api.call('search_candidates', {});
      await started.future;
      await expectLater(api.call('list_identity_reviews', {}), denied);
      pending.complete(
        http.Response('{"message":{"status":"ok","result":{"items":[]}}}', 200),
      );
      await expectLater(search, denied);
      await expectLater(api.call('list_sessions', {}), denied);
      expect(calls, 2);
    },
  );
  test(
    'uses a same-origin POST body with CSRF and keeps identifiers out of URLs',
    () async {
      final api = RegistryApi(
        MockClient((request) async {
          expect(request.method, 'POST');
          expect(
            request.url.toString(),
            '/api/method/open_practice.registry.api.v1.search_candidates',
          );
          expect(request.url.hasQuery, isFalse);
          expect(request.headers['x-frappe-csrf-token'], 'synthetic-csrf');
          expect(request.headers['cache-control'], 'no-store');
          expect(
            request.body,
            '{"request":{"practice_id":"synthetic-practice"}}',
          );
          return http.Response(
            '{"message":{"status":"ok","result":{"items":[]}}}',
            200,
          );
        }),
        'synthetic-csrf',
      );
      expect(
        await api.call('search_candidates', {
          'practice_id': 'synthetic-practice',
        }),
        {'items': []},
      );
    },
  );

  test(
    'reports denied or expired sessions without showing response data',
    () async {
      for (final status in [401, 403]) {
        final api = RegistryApi(
          MockClient(
            (_) async => http.Response('private server error', status),
          ),
          'csrf',
        );
        await expectLater(
          api.call('staff_contexts', {}),
          throwsA(
            isA<RegistryFailure>()
                .having((failure) => failure.accessLost, 'access lost', isTrue)
                .having(
                  (failure) => failure.message,
                  'safe message',
                  isNot(contains('private')),
                ),
          ),
        );
      }
    },
  );

  test('explains why booking and arrival were refused', () async {
    final api = RegistryApi(
      MockClient(
        (_) async => http.Response(
          '{"message":{"status":"error","code":"patient_inactive"}}',
          409,
        ),
      ),
      'csrf',
    );
    for (final operation in ['book_session', 'advance_session']) {
      await expectLater(
        api.call(operation, {}),
        throwsA(
          isA<RegistryFailure>()
              .having((failure) => failure.code, 'code', 'patient_inactive')
              .having((failure) => failure.accessLost, 'access lost', isFalse)
              .having(
                (failure) => failure.message,
                'message',
                'The patient record was inactive on the session date.',
              ),
        ),
      );
    }
  });

  test('distinguishes a booking conflict from a stale session', () async {
    final api = RegistryApi(
      MockClient(
        (_) async => http.Response(
          '{"message":{"status":"error","code":"session_conflict"}}',
          409,
        ),
      ),
      'csrf',
    );
    for (final (operation, hint) in [
      ('book_session', 'Review matching sessions before booking again.'),
      ('advance_session', 'This session has moved on.'),
    ]) {
      await expectLater(
        api.call(operation, {}),
        throwsA(
          isA<RegistryFailure>()
              .having((failure) => failure.code, 'code', 'session_conflict')
              .having((failure) => failure.message, 'message', contains(hint)),
        ),
      );
    }
  });

  test('rejects an absolute or unexpected API operation', () async {
    final api = RegistryApi(
      MockClient((_) async => throw StateError('unexpected request')),
      'csrf',
    );
    await expectLater(
      api.call('https://example.com/collect', {}),
      throwsArgumentError,
    );
  });

  test('handles a transport timeout without leaking an exception', () async {
    final api = RegistryApi(
      MockClient(
        (_) => Future.delayed(
          const Duration(seconds: 1),
          () => http.Response('', 500),
        ),
      ),
      'csrf',
      timeout: const Duration(milliseconds: 1),
    );
    await expectLater(
      api.call('staff_contexts', {}),
      throwsA(isA<RegistryFailure>()),
    );
  });
}
