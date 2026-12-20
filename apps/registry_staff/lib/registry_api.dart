import 'dart:async';
import 'dart:convert';
import 'dart:math';

import 'package:http/http.dart' as http;

typedef Record = Map<String, dynamic>;

enum EhrOperation { correction, reassertBirthDate }

typedef EhrCommand = ({EhrOperation operation, Record request, String key});

String newRequestKey() {
  final random = Random.secure();
  return List.generate(24, (_) => random.nextInt(16).toRadixString(16)).join();
}

class RegistryFailure implements Exception {
  final String message;
  final bool accessLost;
  final String? code;
  final String? workId;
  final String? conflictFactId;

  const RegistryFailure(
    this.message, {
    this.accessLost = false,
    this.code,
    this.workId,
    this.conflictFactId,
  });
}

/// Same-origin registry access. Session credentials and results are held in memory.
class RegistryApi {
  final http.Client _client;
  final String _csrf;
  final Duration timeout;
  final Uri? _invitationRoute;
  bool get portalInvitations => _invitationRoute != null;

  // A fresh sign-in creates a new client. Once access is lost, even an
  // earlier request that succeeds must not restore this session's data.
  bool _ended = false;
  final _lateAccessLoss = Completer<RegistryFailure>();

  // A timed-out caller has stopped listening, but the server can still
  // revoke this session. Notify the workspace once if that happens.
  Future<RegistryFailure> get lateAccessLoss => _lateAccessLoss.future;

  static const _accessEnded = RegistryFailure(
    'Your session or registry access ended.',
    accessLost: true,
  );

  RegistryApi(
    this._client,
    this._csrf, {
    this.timeout = const Duration(seconds: 20),
    String portalInvitationMethod = const String.fromEnvironment(
      'OPENPRACTICE_PORTAL_INVITATION_METHOD',
    ),
  }) : _invitationRoute = _portalRoute(portalInvitationMethod);

  // Only a build-selected Frappe method on the current site can receive
  // invitation requests. The site still authorizes each action separately.
  static Uri? _portalRoute(String method) {
    final valid = RegExp(
      r'^open_practice\.(?:[a-z_][a-z0-9_]*\.)+invitation_v1$',
    );
    if (!valid.hasMatch(method)) return null;
    return Uri(path: '/api/method/$method');
  }

  // A response may arrive after the patient route has closed. Only this
  // signed-in client may resume the original request for that patient.
  final _decisions = <(String, String), EhrCommand>{};
  final _sending = <(String, String), Completer<void>>{};

  Future<void>? ehrDecisionInFlight(String practice, String patient) =>
      _sending[(practice, patient)]?.future;

  EhrCommand? pendingEhrDecision(String practice, String patient) {
    final scope = (practice, patient);
    return _sending.containsKey(scope) ? null : _decisions[scope];
  }

  Future<void> sendEhrDecision(EhrCommand command) async {
    if (_ended) throw _accessEnded;
    final request = command.request;
    final scope = (
      request['practice_id'] as String,
      request['patient_id'] as String,
    );
    final pending = _decisions[scope];
    if (_sending.containsKey(scope) ||
        (pending != null && pending != command)) {
      throw const RegistryFailure('Check the original decision.');
    }
    _sending[scope] = Completer<void>();
    _decisions[scope] = command;
    try {
      final reassert = command.operation == EhrOperation.reassertBirthDate;
      final result = await call(
        reassert ? 'reassert_ehr_birth_date' : 'decide_ehr_correction',
        request,
        idempotencyKey: command.key,
      );
      final confirmed = reassert
          ? result['status'] == 'queued'
          : result['outcome'] != null &&
                result['outcome'] == request['outcome'];
      if (!confirmed) {
        throw const RegistryFailure('Check the original decision.');
      }
      _decisions.remove(scope);
    } on RegistryFailure catch (failure) {
      if (!failure.accessLost &&
          (failure.code == null ||
              failure.code == 'outcome_indeterminate' ||
              failure.code == 'temporarily_unavailable')) {
        rethrow;
      }
      _decisions.remove(scope);
      rethrow;
    } finally {
      _sending.remove(scope)!.complete();
    }
  }

  // Retain only unresolved commands for this signed-in client. No browser storage.
  final _bookings =
      <(String, String, String), ({Record request, String key})>{};
  final _bookingSends = <(String, String, String)>{};

  Record? pendingBooking(String practice, String office, String patient) =>
      _bookings[(practice, office, patient)]?.request;

  bool _matchesBooking(Record saved, Record request) {
    final appointment = saved['appointment_id'];
    final time = saved['time'];
    if (appointment is! String || appointment.isEmpty || time is! String)
      return false;
    // A legacy appointment can retain its offset. Compare its clinic minute.
    final minute = time.replaceFirst(
      RegExp(r'[+-]\d{2}:\d{2}(:\d{2}(\.\d{6})?)?$'),
      '',
    );
    return minute == request['time'] &&
        saved['visit_type'] == (request['visit_type'] ?? 'standard') &&
        const [
          'patient_id',
          'provider_id',
          'location_id',
          'day',
          'mode',
        ].every((field) => saved[field] == request[field]);
  }

  Future<void> bookSession(Record request) async {
    if (_ended) throw _accessEnded;
    final scope = (
      request['practice_id'] as String,
      request['office_id'] as String,
      request['patient_id'] as String,
    );
    final pending = _bookings[scope];
    if (pending != null && !identical(request, pending.request)) {
      throw const RegistryFailure(
        'Check the original booking before starting another.',
      );
    }
    if (!_bookingSends.add(scope)) {
      throw const RegistryFailure('Booking already in progress.');
    }
    try {
      final command = _bookings[scope] ??= (
        request: Map<String, dynamic>.unmodifiable(request),
        key: newRequestKey(),
      );
      final saved = await call(
        'book_session',
        command.request,
        idempotencyKey: command.key,
      );
      if (!_matchesBooking(saved, command.request)) {
        throw const RegistryFailure(
          'The booking response was incomplete. Check the original visit.',
        );
      }
      _bookings.remove(scope);
    } on RegistryFailure catch (failure) {
      if (failure.accessLost ||
          (failure.code != null &&
              failure.code != 'outcome_indeterminate' &&
              failure.code != 'temporarily_unavailable')) {
        _bookings.remove(scope);
      }
      rethrow;
    } finally {
      _bookingSends.remove(scope);
    }
  }

  // A record route can close while a write is still running. A replacement
  // view must read after that write, without delaying unrelated patients.
  final _invitationWrites = <(String, String, String), Completer<void>>{};

  Future<Record> invitation(Record request) async {
    final scope = (
      request['practice_id'] as String,
      request['office_id'] as String,
      request['patient_id'] as String,
    );
    while (_invitationWrites.containsKey(scope)) {
      if (_ended) throw _accessEnded;
      await _invitationWrites[scope]!.future.timeout(
        timeout,
        onTimeout: () => throw const RegistryFailure(
          'The invitation is still pending. Refresh its status again.',
        ),
      );
    }
    if (request['action'] == 'status') {
      return call('portal_invitation', request);
    }
    final done = Completer<void>();
    _invitationWrites[scope] = done;
    unawaited(
      done.future.then<void>((_) {
        _invitationWrites.remove(scope);
      }),
    );
    try {
      return await _call('portal_invitation', request, invitationWrite: done);
    } finally {
      // Validation or a synchronous client failure can precede the POST.
      if (!done.isCompleted) done.complete();
    }
  }

  Future<Map<String, dynamic>> call(
    String operation,
    Map<String, dynamic> request, {
    String? idempotencyKey,
  }) => _call(operation, request, idempotencyKey: idempotencyKey);

  Future<Record> _call(
    String operation,
    Record request, {
    String? idempotencyKey,
    Completer<void>? invitationWrite,
  }) async {
    if (!RegExp(r'^[a-z_]+$').hasMatch(operation)) {
      throw ArgumentError('Invalid registry operation.');
    }
    if (_ended) throw _accessEnded;
    if (_csrf.isEmpty) {
      throw const RegistryFailure(
        'Sign in to open the Patient Registry.',
        accessLost: true,
      );
    }
    final route = operation == 'portal_invitation'
        ? _invitationRoute
        : Uri(path: '/api/method/open_practice.registry.api.v1.$operation');
    if (route == null) {
      throw const RegistryFailure('Portal invitations are unavailable.');
    }
    final http.Response response;
    var timedOut = false;
    try {
      final pending = _client
          .post(
            route,
            headers: {
              'content-type': 'application/json',
              'x-frappe-csrf-token': _csrf,
              'cache-control': 'no-store',
              if (idempotencyKey != null) 'idempotency-key': idempotencyKey,
            },
            body: jsonEncode({'request': request}),
          )
          .then((reply) {
            if (reply.statusCode == 401 || reply.statusCode == 403) {
              _ended = true;
              _decisions.clear();
              _bookings.clear();
              if (timedOut && !_lateAccessLoss.isCompleted) {
                _lateAccessLoss.complete(_accessEnded);
              }
            }
            return reply;
          });
      // A UI timeout does not cancel the POST. Keep this patient's next
      // read behind the transport, including a late denial or client error.
      // The caller handles the error. Waiters need only the settlement.
      invitationWrite?.complete(
        pending.then<void>((_) {}, onError: (Object _) {}),
      );
      response = await pending.timeout(timeout);
    } on TimeoutException {
      timedOut = true;
      if (_ended) throw _accessEnded;
      throw const RegistryFailure(
        'The request timed out. Check the saved result before retrying.',
      );
    } on http.ClientException {
      if (_ended) throw _accessEnded;
      throw const RegistryFailure(
        'The registry is unavailable. Check the saved result before retrying.',
      );
    }
    if (_ended) throw _accessEnded;
    Object? decoded;
    try {
      decoded = jsonDecode(utf8.decode(response.bodyBytes));
    } on FormatException {
      throw const RegistryFailure('The registry is unavailable. Try again.');
    }
    final message = decoded is Map ? decoded['message'] : null;
    final result = message is Map ? message['result'] : null;
    if (response.statusCode == 200 &&
        message is Map &&
        message['status'] == 'ok' &&
        result is Map<String, dynamic>) {
      return result;
    }
    final rawCode = message is Map ? message['code'] : null;
    final code = rawCode is String ? rawCode : null;
    final workId = message is Map ? message['work_id'] : null;
    final conflict = message is Map ? message['conflict_fact_id'] : null;
    throw RegistryFailure(
      switch (code) {
        'invalid_request' => 'Check the required fields and try again.',
        'refresh_search' =>
          'Patient matches changed. Search again before registering.',
        'not_found' => 'The selected record is unavailable in this office.',
        'location_exists' =>
          'This facility is already registered. Edit its agreement below.',
        'idempotency_conflict' when operation == 'book_session' =>
          'This booking request changed. Load the original day and check the saved visit.',
        'session_conflict' when operation == 'book_session' =>
          'Load sessions for this date. Review matching sessions before booking again.',
        'session_conflict' =>
          'This session has moved on. Load sessions to see its current status.',
        'patient_inactive' =>
          'The patient record was inactive on the session date.',
        'chart_confirmation_required' =>
          'Confirm chart completion before wrapping up.',
        'stale_revision' =>
          'The record changed. Reload it before editing again.',
        'coverage_overlap' =>
          'Coverage with this priority already overlaps these dates.',
        'action_held' => 'The registry held this action for review.',
        'linked_patient_role' =>
          'A linked party already has a patient role. The registry opened work to review the link.',
        'outcome_indeterminate' =>
          'The result is pending verification. Check the saved result before retrying.',
        _ => 'The registry could not complete this request. Try again.',
      },
      code: code,
      workId: workId is String ? workId : null,
      conflictFactId:
          response.statusCode == 409 &&
              code == 'coverage_overlap' &&
              conflict is String &&
              conflict.isNotEmpty
          ? conflict
          : null,
    );
  }
}
