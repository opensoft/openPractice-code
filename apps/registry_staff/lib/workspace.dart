import 'package:material_ui/material_ui.dart';

import 'filing_clock.dart';
import 'patients/portal_invitation.dart';
import 'patients/record.dart';
import 'registry_api.dart';
import 'reviews/coverage_reviews.dart';
import 'reviews/identity_reviews.dart';
import 'reviews/owner_workspace.dart';
import 'reviews/patient_lifecycle_reviews.dart';
import 'session_locations.dart';
import 'staffing_demand.dart';

List<Record> rows(Record response, String field) =>
    (response[field] as List).cast<Record>();

String _sessionTime(String time) {
  final saved = RegExp(r'^(\d{2}:\d{2})([+-].+)$').firstMatch(time);
  if (saved == null) return time;
  return '${saved[1]} clinic time (saved offset ${saved[2]})';
}

const stages = <String, (String, String)>{
  'scheduled': ('Scheduled', 'Mark available'),
  'available': ('Available', 'Mark patient ready'),
  'ready': ('Patient ready', 'Start session'),
  'started': ('In session', 'End session'),
  'ended': ('Session ended', 'Wrap up session'),
  'wrapped': ('Ready for billing', ''),
};

class RegistryWorkspace extends StatefulWidget {
  const RegistryWorkspace({
    required this.api,
    required this.goHome,
    this.openBillingCase,
    super.key,
  });

  final RegistryApi api;
  final VoidCallback goHome;
  final ValueChanged<String>? openBillingCase;

  @override
  State<RegistryWorkspace> createState() => _RegistryWorkspaceState();
}

class _RegistryWorkspaceState extends State<RegistryWorkspace> {
  final given = TextEditingController();
  final family = TextEditingController();
  final birth = TextEditingController();
  final day = TextEditingController(
    text: DateTime.now().toIso8601String().split('T').first,
  );
  final time = TextEditingController(text: '09:00');
  List<Record> contexts = [];
  List<Record> matches = [];
  final _invitationRefresh = <String, int>{};
  List<Record> guarantors = [];
  List<Record> identityPicks = [];
  String? identityNotice;
  List<Record> locations = [];
  List<Record> clinicians = [];
  String? provider;
  List<Record> sessions = [];
  final sessionAge = Stopwatch();
  Record? scope;
  Record? query;
  Record? selected;
  String? matchCheck;
  String? nextCursor;
  String? registerKey;
  (String?, String?, String?)? registrationIntent;
  (String, String)? verificationIntent;
  String? verificationKey;
  String? issuedEvidence;
  String? location;
  String mode = 'in-person';
  bool procedure = false;
  String? loadedDay;
  bool singleName = false;
  bool busy = true;
  bool accessLost = false;
  String? error;

  @override
  void initState() {
    super.initState();
    final api = widget.api;
    api.lateAccessLoss.then((failure) {
      if (mounted && identical(widget.api, api)) _endSession(failure);
    });
    _startup();
  }

  Future<void> _startup() async {
    await _operate(() async {
      final result = await widget.api.call('staff_contexts', {});
      if (!mounted) return;
      setState(() {
        contexts = rows(result, 'contexts');
        scope = contexts.isEmpty ? null : contexts.first;
      });
    });
  }

  @override
  void dispose() {
    for (final controller in [given, family, birth, day, time]) {
      controller.dispose();
    }
    super.dispose();
  }

  void _clearSearch() {
    _invitationRefresh.clear();
    matches = [];
    guarantors = [];
    issuedEvidence = null;
    verificationIntent = null;
    verificationKey = null;
    query = null;
    matchCheck = null;
    nextCursor = null;
    registerKey = null;
    registrationIntent = null;
  }

  void _resetPatient() {
    _clearSearch();
    selected = null;
    procedure = false;
    sessions = [];
    locations = [];
    clinicians = [];
    provider = null;
    location = null;
    loadedDay = null;
  }

  void _changeScope(Record? value) {
    setState(() {
      scope = value;
      identityPicks = [];
      identityNotice = null;
      _resetPatient();
      given.clear();
      family.clear();
      birth.clear();
      error = null;
    });
  }

  Future<void> _operate(Future<void> Function() action) async {
    setState(() {
      busy = true;
      error = null;
    });
    try {
      await action();
    } on RegistryFailure catch (failure) {
      if (!mounted) return;
      setState(() {
        error = failure.message;
        if (failure.accessLost) _clearSession();
      });
    } on FormatException {
      if (mounted)
        setState(
          () => error =
              'The registry returned an unreadable response. Try again.',
        );
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  void _clearSession() {
    accessLost = true;
    _resetPatient();
    contexts = [];
    identityPicks = [];
    identityNotice = null;
    scope = null;
    given.clear();
    family.clear();
    birth.clear();
  }

  void _openReviews({required bool notices, bool guarantor = false}) {
    final office = scope!;
    Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (_) => CoverageReviews(
          api: widget.api,
          office: office,
          onAccessLost: _endSession,
          notices: notices,
          guarantor: guarantor,
        ),
      ),
    );
  }

  void _openOwnerPage(OwnerPage page) {
    final office = scope!;
    Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (_) => OwnerWorkspace(
          api: widget.api,
          office: office,
          page: page,
          onAccessLost: _endSession,
        ),
      ),
    );
  }

  // The workspace outlives comparisons and dialogs. A delayed denial also
  // invalidates a replacement screen opened after the user went Back.
  void _endSession(RegistryFailure failure) {
    if (!mounted) return;
    setState(() {
      _clearSession();
      error = failure.message;
    });
    final home = ModalRoute.of(context);
    if (home != null && home.isActive) {
      Navigator.of(context).popUntil((route) => route == home);
    }
  }

  void _openIdentityPage(IdentityPage page, {String? patientId}) {
    final office = scope!;
    Navigator.of(context).push<void>(
      MaterialPageRoute(
        builder: (_) => IdentityReviews(
          api: widget.api,
          practiceId: office['practice_id'] as String,
          page: page,
          patientId: patientId,
          canComparePairs: office['can_review_identity'] == true,
          onAccessLost: _endSession,
          onIdentityChanged: _invalidatePatient,
        ),
      ),
    );
  }

  void _pickIdentity(Record candidate, String role) {
    final key = candidate['identity_selection_key'];
    if (busy ||
        key is! String ||
        identityPicks.length >= 2 ||
        identityPicks.any((row) => row['identity_selection_key'] == key))
      return;
    setState(() {
      identityNotice = null;
      identityPicks = [
        ...identityPicks,
        {
          ...candidate,
          'role_kinds': [role],
        },
      ];
    });
  }

  Future<void> _proposeIdentity() async {
    final saved = await openIdentityProposal(
      context,
      api: widget.api,
      practiceId: scope!['practice_id'] as String,
      picks: identityPicks,
      onAccessLost: _endSession,
    );
    if (!mounted || saved == null) return;
    setState(() {
      identityPicks = [];
      identityNotice = identityReviewReceipt(saved);
    });
  }

  void _openOwnerAccountantNotices() {
    final office = scope!;
    Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (_) => CoverageReviews(
          api: widget.api,
          office: office,
          onAccessLost: _endSession,
          notices: true,
          practiceNotices: true,
        ),
      ),
    );
  }

  void _recordAccessLost(BuildContext source) {
    if (!mounted) return;
    setState(_clearSession);
    closeRoutesAfterLateDenial(context, source);
  }

  void _invalidatePatient() {
    if (!mounted) return;
    setState(() {
      _resetPatient();
      identityPicks = [];
      identityNotice = null;
    });
  }

  void _openLifecycleReviews() {
    final office = scope!;
    Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (source) => PatientLifecycleReviews(
          api: widget.api,
          office: office,
          onPatientChanged: _invalidatePatient,
          onRecordClosed: (patientId) => _refreshInvitation(office, patientId),
          onAccessLost: () => _recordAccessLost(source),
        ),
      ),
    );
  }

  Future<void> _openPatientRecord() async {
    final office = scope!;
    final practiceId = office['practice_id'] as String;
    final patientId = selected!['patient_id'] as String;
    await Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (source) => PatientRecord(
          api: widget.api,
          practiceId: practiceId,
          patientId: patientId,
          onAccessLost: () => _recordAccessLost(source),
          onRecordWriteStarted: ({required affectsIdentity}) {
            if (!mounted || !identical(scope, office)) return;
            setState(() {
              if (affectsIdentity) {
                _resetPatient();
              } else {
                _clearSearch();
              }
              identityPicks = [];
              identityNotice = null;
            });
          },
          onPatientChanged: (record) {
            if (!mounted ||
                !identical(scope, office) ||
                !source.mounted ||
                ModalRoute.of(source)?.isCurrent != true)
              return;
            setState(() {
              selected = {
                'patient_id': patientId,
                'legal_name': record['legal_name'],
                'birth_date': record['birth_date'],
                if (record.containsKey('active')) 'active': record['active'],
              };
            });
          },
        ),
      ),
    );
    _refreshInvitation(office, patientId);
  }

  void _refreshInvitation(Record office, String patientId) {
    if (mounted &&
        widget.api.portalInvitations &&
        identical(scope, office) &&
        _hasCandidates) {
      setState(() {
        _invitationRefresh.update(patientId, (n) => n + 1, ifAbsent: () => 1);
      });
    }
  }

  Record get _scopeArgs => {
    'practice_id': scope!['practice_id'],
    'office_id': scope!['office_id'],
  };

  void _identityChanged(String _) {
    if (query != null || selected != null) setState(_resetPatient);
  }

  void _search() {
    final first = given.text.trim();
    final last = family.text.trim();
    final dateOfBirth = birth.text.trim();
    if (first.isEmpty || (!singleName && last.isEmpty) || !_date(dateOfBirth)) {
      setState(
        () =>
            error = 'Enter the legal name and birth date in YYYY-MM-DD format.',
      );
      return;
    }
    final request = <String, dynamic>{
      'practice_id': scope!['practice_id'],
      'legal_name': singleName
          ? {'single': first}
          : {
              'given': [first],
              'family': last,
            },
      'birth_date': dateOfBirth,
    };
    _operate(() async {
      setState(_resetPatient);
      final result = await widget.api.call('search_candidates', {
        ...request,
        'include_identity_group': true,
        if (scope?['can_review_identity'] == true)
          'include_identity_selection': true,
      });
      if (!mounted) return;
      setState(() {
        query = request;
        matches = rows(result, 'items');
        guarantors = (result['guarantors'] as List? ?? const []).cast<Record>();
        nextCursor = result['next_cursor'] as String?;
        matchCheck = result['match_check'] as String?;
        registerKey = matchCheck == null ? null : newRequestKey();
      });
    });
  }

  void _loadMoreMatches() {
    _operate(() async {
      final result = await widget.api.call('search_candidates', {
        'practice_id': scope!['practice_id'],
        'cursor': nextCursor,
      });
      if (!mounted) return;
      setState(() {
        matches = [...matches, ...rows(result, 'items')];
        guarantors = [
          ...guarantors,
          ...(result['guarantors'] as List? ?? const []).cast<Record>(),
        ];
        nextCursor = result['next_cursor'] as String?;
        matchCheck = result['match_check'] as String?;
        registerKey = matchCheck == null ? null : newRequestKey();
      });
    });
  }

  bool get _hasCandidates => matches.isNotEmpty || guarantors.isNotEmpty;

  Future<void> _registerDistinct() async {
    String? reason = registrationIntent?.$1;
    final decision = await showDialog<String>(
      context: context,
      builder: (context) => StatefulBuilder(
        builder: (context, setSelection) => AlertDialog(
          title: const Text('Register a different patient'),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Text(
                'Review the matching records. Choose a reason to register '
                'a separate patient without changing the existing records.',
              ),
              const SizedBox(height: 16),
              DropdownButtonFormField<String>(
                initialValue: reason,
                isExpanded: true,
                decoration: const InputDecoration(
                  labelText: 'Reason for separate registration',
                ),
                items: const [
                  DropdownMenuItem(
                    value: 'verified_distinct',
                    child: Text('Verified as a different person'),
                  ),
                  DropdownMenuItem(
                    value: 'identity_unconfirmed',
                    child: Text('Identity could not be confirmed'),
                  ),
                ],
                onChanged: (value) => setSelection(() => reason = value),
              ),
            ],
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(context),
              child: const Text('Cancel'),
            ),
            FilledButton(
              onPressed: reason == null
                  ? null
                  : () => Navigator.pop(context, reason),
              child: const Text('Confirm registration'),
            ),
          ],
        ),
      ),
    );
    if (mounted && decision != null) _register(reason: decision);
  }

  Future<String?> _evidencePrompt({required bool verifying}) async {
    String reference = '';
    return showDialog<String>(
      context: context,
      builder: (context) => StatefulBuilder(
        builder: (context, update) => AlertDialog(
          title: Text(
            verifying
                ? 'Verify guarantor identity'
                : 'Register existing guarantor',
          ),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                verifying
                    ? 'Compare the identity document with the prior verified record. Enter the reference to the evidence you reviewed.'
                    : 'Enter the reference issued by the staff member who verified this identity.',
              ),
              const SizedBox(height: 12),
              TextField(
                autofillHints: null,
                autofocus: true,
                autocorrect: false,
                enableSuggestions: false,
                enableIMEPersonalizedLearning: false,
                onChanged: (value) => update(() => reference = value.trim()),
                decoration: InputDecoration(
                  labelText: verifying
                      ? 'Source evidence reference'
                      : 'Verification reference',
                ),
              ),
            ],
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(context),
              child: const Text('Cancel'),
            ),
            FilledButton(
              onPressed: RegExp(r'^[A-Za-z0-9_.:-]{1,140}$').hasMatch(reference)
                  ? () => Navigator.pop(context, reference)
                  : null,
              child: Text(
                verifying ? 'Confirm verification' : 'Add patient role',
              ),
            ),
          ],
        ),
      ),
    );
  }

  Future<void> _verifyGuarantor(Record candidate) async {
    final source = await _evidencePrompt(verifying: true);
    if (!mounted || source == null) return;
    final token = candidate['candidate_token'] as String;
    final intent = (token, source);
    if (intent != verificationIntent) {
      verificationIntent = intent;
      verificationKey = newRequestKey();
    }
    await _operate(() async {
      final response = await widget.api.call('verify_guarantor_match', {
        ..._scopeArgs,
        'candidate_token': token,
        'method': 'identity_document_and_prior_record',
        'source_ref': source,
      }, idempotencyKey: verificationKey);
      if (mounted)
        setState(() => issuedEvidence = response['evidence_ref'] as String);
    });
  }

  Future<void> _reuseGuarantor(Record candidate) async {
    final reference = await _evidencePrompt(verifying: false);
    if (mounted && reference != null) {
      _register(candidate: candidate, evidence: reference);
    }
  }

  void _register({String? reason, Record? candidate, String? evidence}) {
    if (busy || query == null || matchCheck == null || registerKey == null)
      return;
    final intent = (reason, candidate?['candidate_token'] as String?, evidence);
    if (intent != registrationIntent) {
      registrationIntent = intent;
      registerKey = newRequestKey();
    }
    final request = {
      ...query!,
      ..._scopeArgs,
      'match_check': matchCheck,
      'registration_mode': candidate == null ? 'new_party' : 'reuse_party',
      if (candidate != null) 'candidate_token': candidate['candidate_token'],
      if (evidence != null) 'evidence_ref': evidence,
      'administrative_sex': 'unknown',
      if (reason != null) 'distinct_reason_code': reason,
    };
    _operate(() async {
      final patient = await widget.api.call(
        'register_patient',
        request,
        idempotencyKey: registerKey,
      );
      if (!mounted) return;
      final registered = <String, dynamic>{
        'patient_id': patient['patient_id'],
        'legal_name':
            patient['legal_name'] ??
            candidate?['legal_name'] ??
            query!['legal_name'],
        'active': true,
      };
      setState(() {
        matches = [registered];
        matchCheck = null;
        registerKey = null;
        registrationIntent = null;
        guarantors = [];
        issuedEvidence = null;
      });
      await _select(registered);
    });
  }

  Future<void> _select(Record patient) async {
    setState(() {
      selected = patient;
      clinicians = [];
      provider = null;
      procedure = false;
      sessions = [];
      loadedDay = null;
    });
    if (_canSchedule && patient['active'] != false) {
      await _loadSessions(initial: true);
    }
  }

  bool get _canSchedule => scope?['can_schedule'] == true;

  void _openDemand() {
    final office = scope!;
    final args = _scopeArgs;
    Navigator.of(context).push<void>(
      MaterialPageRoute(
        builder: (_) => StaffingDemand(
          api: widget.api,
          scope: args,
          officeLabel: office['office_label'] as String,
          initialDay: day.text.trim(),
          onAccessLost: _endSession,
        ),
      ),
    );
  }

  Future<void> _openLocations() async {
    final office = scope!;
    final scopeArgs = _scopeArgs;
    await Navigator.of(context).push<void>(
      MaterialPageRoute(
        builder: (_) => SessionLocations(
          api: widget.api,
          scope: scopeArgs,
          officeLabel: office['office_label'] as String,
          onAccessLost: _endSession,
        ),
      ),
    );
    if (mounted &&
        identical(office, scope) &&
        selected != null &&
        loadedDay != null) {
      await _operate(_loadSessions);
    }
  }

  Future<void> _loadSessions({bool initial = false}) async {
    if (!mounted || accessLost || scope == null || selected == null) return;
    final value = day.text.trim();
    if (!_date(value)) {
      setState(() => error = 'Enter the session date in YYYY-MM-DD format.');
      return;
    }
    final result = await widget.api.call('list_sessions', {
      ..._scopeArgs,
      'day': value,
    });
    if (!mounted) return;
    setState(() {
      sessionAge
        ..reset()
        ..start();
      loadedDay = value;
      locations = rows(result, 'locations');
      clinicians = result['providers'] == null ? [] : rows(result, 'providers');
      if (!clinicians.any((row) => row['provider_id'] == provider)) {
        provider = initial && clinicians.length == 1
            ? clinicians.single['provider_id'] as String
            : null;
      }
      sessions = rows(
        result,
        'sessions',
      ).where((row) => row['patient_id'] == selected?['patient_id']).toList();
      if (!locations.any((row) => row['location_id'] == location)) {
        location = locations.isEmpty
            ? null
            : locations.first['location_id'] as String;
      }
    });
  }

  void _book() {
    final value = day.text.trim();
    final start = time.text.trim();
    if (provider == null ||
        !clinicians.any((row) => row['provider_id'] == provider)) {
      setState(() => error = 'Choose a rendering provider for this visit.');
      return;
    }
    if (!_date(value) ||
        !RegExp(r'^([01]\d|2[0-3]):[0-5]\d$').hasMatch(start)) {
      setState(
        () =>
            error = 'Enter a session date and a time in 24-hour HH:MM format.',
      );
      return;
    }
    _saveBooking({
      ..._scopeArgs,
      'patient_id': selected!['patient_id'],
      'location_id': location,
      'provider_id': provider,
      'mode': mode,
      if (procedure) 'visit_type': 'procedure-rn-10',
      'day': value,
      'time': start,
    });
  }

  Record? get _pendingBooking => widget.api.pendingBooking(
    scope!['practice_id'] as String,
    scope!['office_id'] as String,
    selected!['patient_id'] as String,
  );

  void _saveBooking(Record original) {
    if (busy) return;
    _operate(() async {
      try {
        await widget.api.bookSession(original);
      } on RegistryFailure catch (failure) {
        if (failure.code != 'not_found' || failure.accessLost) rethrow;
        if (!mounted) return;
        setState(() => provider = null);
        await _loadSessions();
        if (mounted) {
          setState(
            () => error =
                'Booking unavailable. Check the location and choose a current provider.',
          );
        }
        return;
      }
      if (!mounted || accessLost) return;
      day.text = original['day'] as String;
      time.text = original['time'] as String;
      await _loadSessions();
    });
  }

  Future<void> _advance(Record visit) async {
    final stage = visit['stage'] as String;
    if (stage == 'ended') {
      final confirmed = await showDialog<bool>(
        context: context,
        builder: (context) => AlertDialog(
          title: const Text('Confirm chart completion'),
          content: const Text(
            'Has the clinician finished their chart work for this session?',
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(context, false),
              child: const Text('Cancel'),
            ),
            FilledButton(
              onPressed: () => Navigator.pop(context, true),
              child: const Text('Confirm and wrap up'),
            ),
          ],
        ),
      );
      if (confirmed != true || !mounted) return;
    }
    await _operate(() async {
      var changedElsewhere = false;
      try {
        await widget.api.call('advance_session', {
          ..._scopeArgs,
          'appointment_id': visit['appointment_id'],
          'stage': stage,
          if (stage == 'ended') 'chart_complete': true,
        });
      } on RegistryFailure catch (failure) {
        if (failure.code != 'session_conflict' || failure.accessLost) rethrow;
        changedElsewhere = true;
      }
      if (!mounted) return;
      await _loadSessions();
      if (mounted && changedElsewhere) {
        setState(
          () => error = 'This session changed. Showing its current status.',
        );
      }
    });
  }

  Future<void> _prepareMockBilling(Record visit) async {
    await _operate(() async {
      try {
        await widget.api.call('prepare_mock_billing', {
          ..._scopeArgs,
          'appointment_id': visit['appointment_id'],
        });
      } on RegistryFailure catch (failure) {
        if (failure.code != 'action_held' || failure.accessLost) rethrow;
        if (!mounted) return;
        // Retire the stale action even if the immediate status refresh fails.
        setState(() {
          sessions = [
            for (final row in sessions)
              if (identical(row, visit))
                {
                  ...row,
                  'can_prepare_mock_billing': false,
                  'ready_for_billing': false,
                  'billing_check_required': true,
                }
              else
                row,
          ];
        });
        await _loadSessions();
        if (!sessions.any(
          (row) =>
              row['appointment_id'] == visit['appointment_id'] &&
              row['documentation_hold'] != null,
        )) {
          rethrow;
        }
        return;
      }
      if (mounted) await _loadSessions();
    });
  }

  Widget _sessionCard(Record visit) {
    final locationName = locations
        .where((row) => row['location_id'] == visit['location_id'])
        .firstOrNull?['label'];
    final assigned = visit['provider_id'];
    final clinician = clinicians
        .where((row) => row['provider_id'] == assigned)
        .firstOrNull;
    final providerLabel = assigned == null
        ? 'Provider not recorded'
        : clinician?['label'] ?? 'Previously assigned clinician ($assigned)';
    final reference = visitReference(visit['visit_ref']);
    final procedureLabel = visit['visit_type'] == 'procedure-rn-10'
        ? ' · RN procedure'
        : '';
    final visitLabel = reference == null ? '' : '\nVisit $reference';
    final details =
        "${visit['day']} at ${_sessionTime(visit['time'])} · ${visit['mode']}"
        " · ${locationName ?? 'Saved location'}$procedureLabel$visitLabel\n$providerLabel";
    final hold = visit['documentation_hold'] as Record?;
    final clock = visit['filing_clock'] as Record?;
    final fluHold = visit['billing_hold'] == 'flu_in_person_required';
    // A scheduler may see a hold without knowing which records are linked.
    final needsReview =
        visit['stage'] == 'wrapped' &&
        visit['billing_check_required'] == true &&
        visit['can_prepare_mock_billing'] != true &&
        hold == null &&
        clock == null;
    if (fluHold || needsReview) {
      final reason = fluHold
          ? 'Flu test claims require an in-person visit.'
          : 'Billing eligibility is unverified. Ask a billing reviewer to check this visit.';
      return Card(
        child: ListTile(
          title: const Text('Wrapped up · Billing on hold'),
          subtitle: Text('$reason\n$details'),
        ),
      );
    }
    if (hold == null && clock == null) {
      final title = visit['billing_check_required'] == true
          ? 'Wrapped up'
          : stages[visit['stage']]?.$1 ?? 'Unknown stage';
      return Card(
        child: ListTile(
          title: Text(title),
          subtitle: Text(details),
          trailing: _sessionAction(visit),
        ),
      );
    }
    final timing = hold ?? clock!;
    final action = hold == null ? _sessionAction(visit) : null;
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(switch (hold?['status']) {
              null when hold == null => 'Waiting for chart verification',
              'unsigned' => 'Waiting on clinical documentation',
              'unsupported' => 'Linked chart does not supply billing details',
              _ => 'Chart verification unavailable',
            }, style: Theme.of(context).textTheme.titleMedium),
            Text(details),
            const SizedBox(height: 8),
            FilingClock(
              key: ObjectKey(timing),
              deadline: timing['deadline_at'] as String?,
              seconds: timing['remaining_seconds'] as int?,
              elapsed: sessionAge,
            ),
            const SizedBox(height: 12),
            if (hold != null || action == null)
              OutlinedButton(
                onPressed: busy ? null : () => _operate(_loadSessions),
                child: const Text('Check documentation'),
              )
            else
              action,
          ],
        ),
      ),
    );
  }

  Widget? _sessionAction(Record visit) {
    final stageAction = stages[visit['stage']]?.$2 ?? '';
    if (stageAction.isNotEmpty) {
      return OutlinedButton(
        onPressed: busy ? null : () => _advance(visit),
        child: Text(stageAction),
      );
    }
    if (visit['can_prepare_mock_billing'] != true) return null;

    final caseId = visit['billing_case_id'] as String?;
    if (caseId != null) {
      return OutlinedButton(
        onPressed: busy || widget.openBillingCase == null
            ? null
            : () => widget.openBillingCase!(caseId),
        child: const Text('Review billing case'),
      );
    }
    return OutlinedButton(
      onPressed: busy ? null : () => _prepareMockBilling(visit),
      child: Text(
        visit['manual_billing'] == true
            ? 'Enter charges manually'
            : 'Prepare flu test claim',
      ),
    );
  }

  static bool _date(String value) {
    final parsed = DateTime.tryParse(value);
    return parsed != null && value == parsed.toIso8601String().split('T').first;
  }

  Widget _field(
    String label,
    TextEditingController controller, {
    ValueChanged<String>? changed,
  }) => TextField(
    autofillHints: null,
    controller: controller,
    enabled: !busy,
    onChanged: changed,
    decoration: InputDecoration(
      labelText: label,
      border: const OutlineInputBorder(),
    ),
  );

  Widget _heading(String label) => Semantics(
    header: true,
    child: Text(label, style: Theme.of(context).textTheme.titleLarge),
  );

  @override
  Widget build(BuildContext context) {
    final active = selected?['active'] != false;
    return Scaffold(
      appBar: AppBar(
        title: const Text('Patient Registry'),
        actions: [
          TextButton(onPressed: widget.goHome, child: const Text('Home')),
        ],
      ),
      body: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 920),
          child: ListView(
            padding: const EdgeInsets.all(24),
            children: [
              if (error != null)
                Semantics(
                  liveRegion: true,
                  child: Text(
                    error!,
                    style: TextStyle(
                      color: Theme.of(context).colorScheme.error,
                    ),
                  ),
                ),
              if (busy)
                const LinearProgressIndicator(semanticsLabel: 'Working')
              else
                const SizedBox.shrink(),
              if (accessLost)
                TextButton(
                  onPressed: widget.goHome,
                  child: const Text('Return home to sign in'),
                )
              else if (scope != null) ...[
                DropdownButtonFormField<Record>(
                  initialValue: scope,
                  isExpanded: true,
                  decoration: const InputDecoration(
                    labelText: 'Practice and office',
                    border: OutlineInputBorder(),
                  ),
                  items: contexts
                      .map(
                        (row) => DropdownMenuItem(
                          value: row,
                          child: Text(
                            "${row['practice_label']} Â· ${row['office_label']}",
                            overflow: TextOverflow.ellipsis,
                          ),
                        ),
                      )
                      .toList(),
                  onChanged: busy ? null : _changeScope,
                ),
                if (_canSchedule)
                  Wrap(
                    spacing: 12,
                    children: [
                      TextButton(
                        onPressed: busy ? null : _openLocations,
                        child: const Text('Manage assisted living facilities'),
                      ),
                      TextButton(
                        onPressed: busy ? null : _openDemand,
                        child: const Text('Staffing demand'),
                      ),
                    ],
                  ),
                if (scope?['can_review_coverage'] == true ||
                    scope?['can_review_guarantor'] == true ||
                    scope?['can_acknowledge_review'] == true)
                  Wrap(
                    spacing: 12,
                    children: [
                      if (scope?['can_review_coverage'] == true)
                        TextButton(
                          onPressed: busy
                              ? null
                              : () => _openReviews(notices: false),
                          child: const Text('Coverage reviews'),
                        ),
                      if (scope?['can_review_guarantor'] == true)
                        TextButton(
                          onPressed: busy
                              ? null
                              : () => _openReviews(
                                  notices: false,
                                  guarantor: true,
                                ),
                          child: const Text('Guarantor reviews'),
                        ),
                      if (scope?['can_acknowledge_review'] == true)
                        TextButton(
                          onPressed: busy
                              ? null
                              : () => _openReviews(notices: true),
                          child: const Text('Accountant notices'),
                        ),
                    ],
                  ),
                Wrap(
                  spacing: 12,
                  children: [
                    for (final item in const [
                      ('can_manage_owners', OwnerPage.links),
                      ('can_review_owners', OwnerPage.reviews),
                      ('can_read_owner_notices', OwnerPage.notices),
                      ('can_read_owner_notice_work', OwnerPage.work),
                      ('can_read_owner_escalations', OwnerPage.escalations),
                    ])
                      if (scope?[item.$1] == true)
                        TextButton(
                          onPressed: busy
                              ? null
                              : () => _openOwnerPage(item.$2),
                          child: Text(item.$2.title),
                        ),
                    if (scope?['can_acknowledge_owner_review'] == true)
                      TextButton(
                        onPressed: busy ? null : _openOwnerAccountantNotices,
                        child: const Text('Owner accountant notices'),
                      ),
                    if (scope?['can_review_identity'] == true)
                      TextButton(
                        onPressed: busy
                            ? null
                            : () => _openIdentityPage(IdentityPage.reviews),
                        child: const Text('Identity reviews'),
                      ),
                    if (scope?['can_review_patient_lifecycle'] == true)
                      TextButton(
                        onPressed: busy ? null : _openLifecycleReviews,
                        child: const Text('Patient lifecycle reviews'),
                      ),
                    if (scope?['can_retire_duplicates'] == true)
                      TextButton(
                        onPressed: busy
                            ? null
                            : () => _openIdentityPage(IdentityPage.retirements),
                        child: Text(IdentityPage.retirements.title),
                      ),
                    if (scope?['can_retire_duplicates'] == true ||
                        scope?['can_review_identity'] == true ||
                        scope?['can_manage_owners'] == true)
                      TextButton(
                        onPressed: busy
                            ? null
                            : () =>
                                  _openIdentityPage(IdentityPage.duplicateWork),
                        child: Text(IdentityPage.duplicateWork.title),
                      ),
                    if (scope?['can_read_split_reviews'] == true)
                      TextButton(
                        onPressed: busy
                            ? null
                            : () => _openIdentityPage(IdentityPage.separated),
                        child: const Text('Separated-record reviews'),
                      ),
                  ],
                ),
                if (scope?['can_search'] != false)
                  ..._searchAndSchedule(active),
              ] else if (!busy && error == null)
                const Text(
                  'No patient registry access is assigned to this account.',
                ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _patientMatch(Record patient, {bool linked = false}) {
    final tile = ListTile(
      contentPadding: EdgeInsets.zero,
      title: Text(patientName(patient)),
      subtitle: Text(
        linked
            ? identityRoleLabel(patient)
            : patient['active'] == false
            ? 'Inactive'
            : 'Select patient',
      ),
      onTap: busy ? null : () => _operate(() => _select(patient)),
      trailing: patient['identity_selection'] is String
          ? _identityPickButton(patient, 'patient')
          : null,
    );
    if (!widget.api.portalInvitations ||
        scope?['can_read'] != true ||
        patient['active'] == false ||
        patient['patient_id'] is! String ||
        scope?['office_id'] is! String)
      return tile;
    return Column(
      key: ValueKey((
        scope!['practice_id'],
        scope!['office_id'],
        patient['patient_id'],
      )),
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Semantics(container: true, child: tile),
        PortalInvitation(
          key: ValueKey(_invitationRefresh[patient['patient_id']] ?? 0),
          api: widget.api,
          practice: scope!['practice_id'] as String,
          office: scope!['office_id'] as String,
          patient: patient['patient_id'] as String,
          name: patientName(patient),
          enabled: !busy,
          onAccessLost: _endSession,
        ),
      ],
    );
  }

  Widget _identityPickButton(Record candidate, String role) {
    final selected = identityPicks.any(
      (row) =>
          row['identity_selection_key'] == candidate['identity_selection_key'],
    );
    return TextButton(
      onPressed: busy || selected || identityPicks.length >= 2
          ? null
          : () => _pickIdentity(candidate, role),
      child: Text(selected ? 'Selected for review' : 'Select $role for review'),
    );
  }

  Widget _guarantorMatch(Record candidate) => Column(
    crossAxisAlignment: CrossAxisAlignment.start,
    children: [
      Text(patientName(candidate)),
      Text(
        candidate['birth_date'] == null
            ? 'Guarantor · Birth date on file unavailable'
            : 'Guarantor · Birth date ${candidate['birth_date']}',
      ),
      Wrap(
        spacing: 12,
        children: [
          if (candidate['identity_selection'] is String)
            _identityPickButton(candidate, 'guarantor'),
          if (scope!['can_verify_identity'] == true)
            TextButton(
              onPressed: busy ? null : () => _verifyGuarantor(candidate),
              child: const Text('Verify identity'),
            ),
          if (registerKey != null && scope!['can_register'] == true)
            TextButton(
              onPressed: busy ? null : () => _reuseGuarantor(candidate),
              child: const Text('Register this guarantor'),
            ),
        ],
      ),
    ],
  );

  Widget _matchCard(Widget child, {bool semanticContainer = true}) => Card(
    semanticContainer: semanticContainer,
    child: Padding(padding: const EdgeInsets.all(12), child: child),
  );

  Iterable<Widget> _searchResults() sync* {
    final rendered = <Object?>{};
    final patientMatches = {
      for (final patient in matches) patient['patient_id']: patient,
    };
    final guarantorMatches = {
      for (final candidate in guarantors) candidate['party_id']: candidate,
    };
    for (final candidate in [...matches, ...guarantors]) {
      final group = candidate['identity_group'] as Record?;
      if (group == null) {
        yield candidate.containsKey('patient_id')
            ? _patientMatch(candidate)
            : _matchCard(_guarantorMatch(candidate));
      } else if (rendered.add(group['group_id'])) {
        yield _matchCard(
          Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              _heading('Linked records'),
              for (final member in rows(group, 'members'))
                if (member['role_kind'] == 'patient')
                  _patientMatch({
                    ...member,
                    ...?patientMatches[member['patient_id']],
                    'role_kind': 'patient',
                  }, linked: true)
                else if (guarantorMatches[member['party_id']] case final match?)
                  _guarantorMatch(match)
                else
                  ListTile(
                    contentPadding: EdgeInsets.zero,
                    title: Text(patientName(member)),
                    subtitle: Text(identityRoleLabel(member)),
                  ),
            ],
          ),
          semanticContainer: false,
        );
      }
    }
  }

  List<Widget> _searchAndSchedule(bool active) => [
    const SizedBox(height: 24),
    _heading('Find a patient'),
    CheckboxListTile(
      title: const Text('Patient uses one legal name'),
      value: singleName,
      contentPadding: EdgeInsets.zero,
      onChanged: busy
          ? null
          : (value) => setState(() {
              singleName = value == true;
              _resetPatient();
            }),
      controlAffinity: ListTileControlAffinity.leading,
    ),
    _field(
      singleName ? 'Legal name' : 'Legal first name',
      given,
      changed: _identityChanged,
    ),
    if (!singleName) ...[
      const SizedBox(height: 12),
      _field('Legal last name', family, changed: _identityChanged),
    ],
    const SizedBox(height: 12),
    _field('Birth date (YYYY-MM-DD)', birth, changed: _identityChanged),
    const SizedBox(height: 12),
    Align(
      alignment: Alignment.centerLeft,
      child: FilledButton(
        onPressed: busy ? null : _search,
        child: const Text('Search patients'),
      ),
    ),
    if (query != null &&
        matches.isEmpty &&
        guarantors.isEmpty &&
        nextCursor == null)
      const Text('No exact match.'),
    ..._searchResults(),
    if (identityNotice != null) Text(identityNotice!),
    if (identityPicks.isNotEmpty) ...[
      _heading('Selected identities'),
      for (final pick in identityPicks)
        ListTile(
          title: Text(patientName(pick)),
          subtitle: Text((pick['role_kinds'] as List).single as String),
          trailing: TextButton(
            onPressed: busy
                ? null
                : () => setState(() => identityPicks.remove(pick)),
            child: const Text('Remove selection'),
          ),
        ),
      TextButton(
        onPressed: busy || identityPicks.length != 2 ? null : _proposeIdentity,
        child: const Text('Propose same-person link'),
      ),
    ],
    if (issuedEvidence != null) ...[
      const Text('Verification reference'),
      SelectableText(issuedEvidence!),
    ],
    if (nextCursor != null)
      Align(
        alignment: Alignment.centerLeft,
        child: TextButton(
          onPressed: busy ? null : _loadMoreMatches,
          child: const Text('Load more matches'),
        ),
      ),
    if (registerKey != null && scope!['can_register'] == true)
      Align(
        alignment: Alignment.centerLeft,
        child: OutlinedButton(
          onPressed: busy
              ? null
              : _hasCandidates
              ? _registerDistinct
              : () => _register(),
          child: Text(
            _hasCandidates
                ? 'Register a different patient'
                : 'Register patient',
          ),
        ),
      ),
    if (selected != null) ...[
      const Divider(height: 38),
      _heading('Selected patient'),
      Text(patientName(selected!)),
      if (scope?['can_read'] == true)
        Wrap(
          spacing: 16,
          runSpacing: 12,
          children: [
            TextButton(
              onPressed: busy ? null : _openPatientRecord,
              child: const Text('Open patient record'),
            ),
            if (scope?['can_review_identity'] == true)
              TextButton(
                onPressed: busy
                    ? null
                    : () => _openIdentityPage(
                        IdentityPage.links,
                        patientId: selected!['patient_id'] as String,
                      ),
                child: const Text('Active identity links'),
              ),
          ],
        ),
      if (_canSchedule && active) ..._scheduleFields(),
    ],
  ];

  List<Widget> _scheduleFields() => [
    const SizedBox(height: 18),
    _heading('Sessions'),
    _field(
      'Session date (YYYY-MM-DD)',
      day,
      changed: (_) => setState(() {
        loadedDay = null;
        sessions = [];
      }),
    ),
    Align(
      alignment: Alignment.centerLeft,
      child: TextButton(
        onPressed: busy ? null : () => _operate(_loadSessions),
        child: const Text('Load sessions'),
      ),
    ),
    if (locations.isNotEmpty) ...[
      if (clinicians.isEmpty && loadedDay != null)
        const Text(
          'No active clinicians on this practice roster. Ask the practice administrator to add one.',
        )
      else if (clinicians.isNotEmpty)
        DropdownButtonFormField<String>(
          key: ValueKey(('provider', provider)),
          initialValue: provider,
          itemHeight: null,
          isExpanded: true,
          decoration: const InputDecoration(
            labelText: 'Rendering provider',
            border: OutlineInputBorder(),
          ),
          items: clinicians
              .map(
                (row) => DropdownMenuItem(
                  value: row['provider_id'] as String,
                  child: Text(row['label'] as String),
                ),
              )
              .toList(),
          onChanged: busy ? null : (value) => setState(() => provider = value),
        ),
      const SizedBox(height: 12),
      DropdownButtonFormField<String>(
        key: ValueKey(location),
        isExpanded: true,
        itemHeight: null,
        initialValue: location,
        decoration: const InputDecoration(
          labelText: 'Location',
          border: OutlineInputBorder(),
        ),
        items: locations
            .map(
              (row) => DropdownMenuItem(
                value: row['location_id'] as String,
                child: Text(row['label'] as String),
              ),
            )
            .toList(),
        onChanged: busy ? null : (value) => setState(() => location = value),
      ),
      const SizedBox(height: 12),
      DropdownButtonFormField<String>(
        initialValue: mode,
        decoration: const InputDecoration(
          labelText: 'Visit mode',
          border: OutlineInputBorder(),
        ),
        items: const [
          DropdownMenuItem(value: 'in-person', child: Text('In person')),
          DropdownMenuItem(value: 'telemedicine', child: Text('Telemedicine')),
        ],
        onChanged: busy ? null : (value) => setState(() => mode = value!),
      ),
      const SizedBox(height: 12),
      CheckboxListTile(
        contentPadding: EdgeInsets.zero,
        title: const Text('Procedure with a qualified RN (10 minutes)'),
        value: procedure,
        onChanged: busy ? null : (value) => setState(() => procedure = value!),
      ),
      _field('Start time (HH:MM)', time),
      const SizedBox(height: 12),
      if (_pendingBooking case final original?) ...[
        Text(
          'Booking unconfirmed for ${original["day"]} at ${original["time"]}. '
          'Retry sends the original details, including the original clinician.',
        ),
        Align(
          alignment: Alignment.centerLeft,
          child: FilledButton(
            onPressed: busy ? null : () => _saveBooking(original),
            child: const Text('Retry original booking'),
          ),
        ),
      ] else
        Align(
          alignment: Alignment.centerLeft,
          child: FilledButton(
            onPressed:
                busy ||
                    location == null ||
                    provider == null ||
                    loadedDay != day.text.trim()
                ? null
                : _book,
            child: const Text('Book session'),
          ),
        ),
    ] else if (loadedDay != null)
      const Text('No locations are registered for this office.'),
    for (final visit in sessions) _sessionCard(visit),
  ];
}
