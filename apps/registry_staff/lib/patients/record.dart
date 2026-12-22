import 'dart:convert';

import 'package:material_ui/material_ui.dart';

import '../registry_api.dart';
import '../reviews/duplicate_retirement.dart';
import 'identity_label.dart';
import 'ehr_corrections.dart';
import 'ehr_link.dart';
import 'lifecycle.dart';
import 'portal_invitation.dart';
import 'communication_editor.dart';
import 'record_editor.dart';

export 'identity_label.dart' show patientName;

String identityRoleLabel(Record member) => switch (member['role_kind']) {
  'guarantor' => 'Guarantor record',
  'patient' when member['active'] == false => 'Inactive patient record',
  _ => 'Patient record',
};

const subscriberFields = [
  FieldSpec(
    'subscriber_name_format',
    'Subscriber name format',
    options: {
      'structured': 'Given and family names',
      'single': 'Single legal name',
    },
  ),
  FieldSpec(
    'subscriber_given',
    'Subscriber legal given names (one per line)',
    multiline: true,
  ),
  FieldSpec('subscriber_family', 'Subscriber legal family name'),
  FieldSpec('subscriber_suffix', 'Subscriber legal suffix (optional)'),
  FieldSpec('subscriber_single', 'Subscriber single legal name'),
  FieldSpec('subscriber_birth_date', 'Subscriber birth date (YYYY-MM-DD)'),
  FieldSpec(
    'subscriber_sex',
    'Subscriber administrative sex',
    options: {
      'female': 'Female',
      'male': 'Male',
      'other': 'Other',
      'unknown': 'Unknown',
    },
  ),
  FieldSpec(
    'subscriber_relationship',
    'Patient’s relationship to subscriber',
    options: {'spouse': 'Spouse', 'child': 'Child', 'other': 'Other'},
  ),
  FieldSpec('subscriber_party', 'Existing party reference (optional)'),
];

const guarantorRelationships = {
  'self': 'Patient (self)',
  'parent': 'Parent',
  'guardian': 'Guardian',
  'spouse': 'Spouse',
  'partner': 'Partner',
  'adult_child': 'Adult child',
  'other': 'Other',
};

const guarantorIdentityFields = [
  FieldSpec(
    'name_format',
    'Guarantor name format',
    options: {
      'structured': 'Given and family names',
      'single': 'Single legal name',
    },
  ),
  FieldSpec(
    'given',
    'Guarantor legal given names (one per line)',
    multiline: true,
  ),
  FieldSpec('family', 'Guarantor legal family name'),
  FieldSpec('single', 'Guarantor single legal name'),
  FieldSpec('birth_date', 'Guarantor birth date (optional YYYY-MM-DD)'),
];

const guarantorContactFields = [
  FieldSpec(
    'contact_kind',
    'Guarantor contact method',
    options: {'email': 'Email', 'phone': 'Phone'},
  ),
  FieldSpec('contact', 'Guarantor email or phone'),
];

/// A denial arriving after Back also invalidates any replacement screen.
void closeRoutesAfterLateDenial(BuildContext owner, BuildContext source) {
  if (!owner.mounted) return;
  if (source.mounted && ModalRoute.of(source)?.isActive == true) return;
  final parent = ModalRoute.of(owner);
  if (parent != null && parent.isActive) {
    Navigator.of(owner).popUntil((route) => route == parent);
  }
}

class PatientRecord extends StatefulWidget {
  const PatientRecord({
    required this.api,
    required this.practiceId,
    required this.patientId,
    required this.onAccessLost,
    required this.onPatientChanged,
    this.onRecordWriteStarted,
    super.key,
  });

  final RegistryApi api;
  final String practiceId;
  final String patientId;
  final VoidCallback onAccessLost;
  final ValueChanged<Record> onPatientChanged;
  final void Function({required bool affectsIdentity})? onRecordWriteStarted;

  @override
  State<PatientRecord> createState() => _PatientRecordState();
}

class _PatientRecordState extends State<PatientRecord> {
  final date = TextEditingController();
  final recordScroll = ScrollController();
  Record? record;
  Record? guarantorDetails;
  List<Record>? guarantorInstructions;
  Record? heldContacts;
  Widget? editor;
  String? asOf;
  String? error;
  VoidCallback? showConflict;
  String? conflictSummary;
  String? savedMessage;
  String? pendingIntent;
  String? subscriberEvidence;
  String? guarantorEvidence;
  String? pendingKey;
  EhrCommand? get _pendingEhrDecision =>
      widget.api.pendingEhrDecision(widget.practiceId, widget.patientId);
  bool includeVersions = false;
  bool showPatientCommunication = false;
  bool busy = true;
  bool stale = false;
  bool accessLost = false;
  bool offerLifecycleReview = false;

  Record get _subject => {
    'practice_id': widget.practiceId,
    'patient_id': widget.patientId,
  };

  @override
  void initState() {
    super.initState();
    _operate(() => _load(null, false));
  }

  @override
  void dispose() {
    date.dispose();
    recordScroll.dispose();
    super.dispose();
  }

  void _clearAccess() {
    accessLost = true;
    subscriberEvidence = null;
    guarantorEvidence = null;
    record = null;
    guarantorDetails = null;
    guarantorInstructions = null;
    showPatientCommunication = false;
    heldContacts = null;
    editor = null;
    pendingIntent = null;
    pendingKey = null;
    savedMessage = null;
    date.clear();
  }

  Future<void> _operate(
    Future<void> Function() action, {
    String? Function(RegistryFailure)? explain,
  }) async {
    // Back can dispose this record before the server revokes our access.
    final notifyAccessLost = widget.onAccessLost;
    setState(() {
      busy = true;
      error = null;
      showConflict = null;
      conflictSummary = null;
    });
    try {
      await action();
    } on RegistryFailure catch (failure) {
      if (failure.accessLost) notifyAccessLost();
      if (!mounted) return;
      setState(() {
        error = explain?.call(failure) ?? failure.message;
        stale = failure.code == 'stale_revision' || stale;
        if (failure.accessLost) _clearAccess();
      });
      if (showConflict != null && recordScroll.hasClients) {
        recordScroll.jumpTo(0);
      }
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  Future<void> _load(
    String? day,
    bool versions, {
    bool? includeCommunication,
  }) async {
    // A previous route may still be sending a decision. Read the current
    // record only after its reply, timeout, or access failure.
    final sending = widget.api.ehrDecisionInFlight(
      widget.practiceId,
      widget.patientId,
    );
    if (sending != null) {
      await sending;
      if (!mounted) return;
    }
    final result = await widget.api.call('read_patient', {
      ..._subject,
      'include_staff_actions': true,
      'include_identity_group': true,
      if (versions) 'include_history': true,
      if (includeCommunication ?? showPatientCommunication)
        'include_communication': true,
      if (day != null) 'as_of': day,
    });
    if (!mounted) return;
    setState(() {
      record = result;
      guarantorDetails = null;
      guarantorInstructions = null;
      showPatientCommunication = result.containsKey(
        'communication_instructions',
      );
      heldContacts = null;
      asOf = day;
      includeVersions = versions;
      // Refresh can remove a committed decision from the queue before its reply arrives.
      stale = _pendingEhrDecision != null;
      offerLifecycleReview = false;
      editor = null;
      date.text = day ?? result['facts_as_of'] as String;
    });
  }

  void _view(String? day, bool versions) {
    if (day != null && !validRecordDate(day)) {
      setState(() => error = 'Enter an as-of date in YYYY-MM-DD format.');
      return;
    }
    if (_pendingEhrDecision != null && recordScroll.hasClients) {
      recordScroll.jumpTo(0);
    }
    _operate(() => _load(day, versions));
  }

  void _edit(Widget form) => setState(() {
    editor = form;
    error = null;
    savedMessage = null;
  });

  void _cancel() => setState(() {
    editor = null;
    showConflict = null;
    conflictSummary = null;
    error = null;
  });

  bool _hasAction(String action) =>
      (record?['staff_actions'] as List?)?.contains(action) ?? false;

  bool _can(String action) => asOf == null && !stale && _hasAction(action);

  void _save(String method, Record args, {String? reviewKind}) {
    if (busy || stale || record == null) return;
    final payload = {
      ..._subject,
      'expected_revision': record!['revision'],
      ...args,
    };
    final coverageReview =
        method == 'change_patient_fact' &&
        args['fact_kind'] == 'coverage' &&
        _can('coverage_review_request');
    final guarantorReview =
        method == 'change_patient_fact' &&
        args['fact_kind'] == 'guarantor_assignment' &&
        _can('guarantor_review_request');
    final kind = coverageReview || guarantorReview ? 'own_record' : reviewKind;
    final request = kind == null
        ? payload
        : <String, dynamic>{
            'practice_id': widget.practiceId,
            'kind': kind,
            if (coverageReview) 'reason_code': 'request_coverage_change',
            if (guarantorReview) 'reason_code': 'request_guarantor_change',
            'proposed_action': {
              ...payload,
              if (kind == 'patient_lifecycle') 'operation': method,
            }..remove('practice_id'),
          };
    final intent = jsonEncode(request);
    if (intent != pendingIntent) {
      pendingIntent = intent;
      pendingKey = newRequestKey();
    }
    final key = pendingKey;
    final lifecycleChange =
        method == 'deactivate_patient' || method == 'reactivate_patient';
    _operate(
      () async {
        // Back navigation can dispose this route before the write returns.
        // Retire the search proof even if the outcome remains unknown.
        if (kind == null) {
          widget.onRecordWriteStarted?.call(
            affectsIdentity: lifecycleChange || method == 'update_patient',
          );
        }
        final result = await widget.api.call(
          kind == null ? method : 'open_review',
          request,
          idempotencyKey: key,
        );
        if (!mounted) return;
        setState(() {
          editor = null;
          record = null;
          pendingIntent = null;
          pendingKey = null;
          savedMessage = switch ((kind, method, args['fact_kind'])) {
            ('hard_delete', _, _) => 'Hard-delete review requested.',
            ('patient_lifecycle', _, _) =>
              'Patient lifecycle review requested.',
            ('own_record', _, 'coverage') => 'Coverage change sent for review.',
            ('own_record', _, 'guarantor_assignment') =>
              'Guarantor change sent for review.',
            (_, 'deactivate_patient', _) =>
              'Deactivation recorded for ${args['effective_on']}.',
            (_, 'reactivate_patient', _) =>
              'Reactivation recorded for ${args['effective_on']}.',
            (_, _, 'coverage') => 'Coverage saved.',
            (_, _, 'guarantor_assignment') => 'Guarantor saved.',
            (_, _, 'communication_instruction') =>
              'Communication instruction saved.',
            (_, _, null) => 'Demographics saved.',
            _ => 'Contact saved.',
          };
          final id = result['review_id'];
          if (kind != null && kind != 'own_record' && id is String) {
            savedMessage =
                "$savedMessage Review reference: ${id.split('').take(8).join()}.";
          }
          final work = result['review_work_ids'];
          if (work is List && work.isNotEmpty) {
            savedMessage = '$savedMessage Related roles were sent for review.';
          }
        });
        if (method == 'update_patient' && result.containsKey('legal_name')) {
          widget.onPatientChanged(result);
        }
        await _load(null, includeVersions);
        if (!mounted) return;
        if ((method == 'update_patient' && !result.containsKey('legal_name')) ||
            (lifecycleChange && kind == null)) {
          widget.onPatientChanged(record!);
        }
      },
      explain: (failure) {
        final conflict = failure.conflictFactId;
        if (conflict != null &&
            method == 'change_patient_fact' &&
            args['fact_kind'] == 'coverage') {
          showConflict = () => _showConflict(conflict, args);
        }
        if (kind == 'hard_delete' &&
            [
              'linked_activity',
              'dependency_unavailable',
              'scope_unavailable',
            ].contains(failure.code)) {
          editor = null;
          return removalRefusal(failure.code);
        }
        if (lifecycleChange && kind == null && failure.code == 'action_held') {
          offerLifecycleReview = true;
        }
        return null;
      },
    );
  }

  void _editLifecycle({required bool deactivate, bool requestReview = false}) {
    final review = requestReview || _hasAction('lifecycle_review_request');
    _edit(
      RecordEditor(
        fields: [
          const FieldSpec('effective_on', 'Effective date (YYYY-MM-DD)'),
          FieldSpec(
            'reason_code',
            deactivate
                ? 'Deactivation reason'
                : 'Reactivation reason (optional)',
            options: deactivate ? deactivationReasons : reactivationReasons,
          ),
        ],
        initial: {'effective_on': record!['facts_as_of']},
        saveLabel: review
            ? 'Submit lifecycle review'
            : (deactivate ? 'Confirm deactivation' : 'Confirm reactivation'),
        cancel: _cancel,
        save: (values) {
          if (!validRecordDate(values['effective_on'])) {
            return 'Enter an effective date in YYYY-MM-DD format.';
          }
          if (deactivate && values['reason_code'] == null) {
            return 'Choose a deactivation reason.';
          }
          _save(deactivate ? 'deactivate_patient' : 'reactivate_patient', {
            'effective_on': values['effective_on'],
            if (values['reason_code'] != null)
              'reason_code': values['reason_code'],
          }, reviewKind: review ? 'patient_lifecycle' : null);
          return null;
        },
      ),
    );
  }

  void _requestHardDelete() => _edit(
    RecordEditor(
      fields: const [],
      initial: const {},
      saveLabel: 'Check removal eligibility',
      cancel: _cancel,
      save: (_) {
        _save('hard_delete_patient', {
          'reason_code': 'recorded_in_error',
        }, reviewKind: 'hard_delete');
        return null;
      },
    ),
  );

  void _editDemographics() {
    final before = record!;
    _edit(
      RecordEditor(
        fields: demographicFields,
        initial: demographicValues(before),
        visible: demographicFieldVisible,
        saveLabel: 'Save demographics',
        cancel: _cancel,
        save: (values) {
          final single = values['name_format'] == 'single';
          final givenParts = lines(values['given']);
          if (single
              ? values['single'] == null
              : givenParts.isEmpty || values['family'] == null) {
            return 'Enter the complete legal name.';
          }
          if (!validRecordDate(values['birth_date'])) {
            return 'Enter the date of birth in YYYY-MM-DD format.';
          }
          final name = single
              ? {'single': values['single']}
              : {
                  'given': givenParts,
                  'family': values['family'],
                  if (values['suffix'] != null) 'suffix': values['suffix'],
                };
          final changes = {
            for (final key in [
              'birth_date',
              'administrative_sex',
              ...demographicLabels.keys,
            ])
              if (values[key] != before[key]) key: values[key],
            if (name.entries.any(
                  (entry) =>
                      jsonEncode(entry.value) !=
                      jsonEncode((before['legal_name'] as Record)[entry.key]),
                ) ||
                name.length != (before['legal_name'] as Record).length)
              'legal_name': name,
          };
          if (changes.isEmpty)
            return 'There are no demographic changes to save.';
          if (changes.containsKey('birth_date') &&
              values['reason_code'] == null) {
            return 'Choose a reason for the date of birth correction.';
          }
          _save('update_patient', {
            'changes': changes,
            if (changes.containsKey('birth_date'))
              'reason_code': values['reason_code'],
          });
          return null;
        },
      ),
    );
  }

  void _editContact(String kind, String action, [Record? fact]) {
    final hasValues = action == 'create' || action == 'revise';
    final fields = contactFields[kind]!;
    final previous = fact?['values'] as Record? ?? {};
    _edit(
      RecordEditor(
        fields: [
          if (hasValues) ...fields,
          effectiveFrom,
          if (action != 'deactivate') effectiveThrough,
        ],
        initial: {
          'use': kind == 'phone' ? 'mobile' : 'home',
          ...previous,
          if (previous['lines'] is List)
            'lines': (previous['lines'] as List).join('\n'),
          'effective_on': record!['facts_as_of'],
          if (action == 'revise')
            'effective_through': fact?['effective_through'],
        },
        saveLabel: 'Save contact',
        cancel: _cancel,
        save: (input) {
          final start = input['effective_on'];
          final end = input['effective_through'];
          if (!validRecordDate(start) ||
              (end != null &&
                  (!validRecordDate(end) ||
                      (end as String).compareTo(start as String) < 0))) {
            return 'Enter a valid effective date range.';
          }
          final values = {
            for (final field in fields)
              if (field.toggle || input[field.key] != null)
                field.key: field.toggle
                    ? input[field.key] == true
                    : input[field.key],
          };
          if (hasValues && kind == 'postal_address') {
            values['lines'] = lines(input['lines']);
            values['country'] = (input['country'] as String?)?.toUpperCase();
          }
          _save('change_patient_fact', {
            'fact_kind': kind,
            'action': action,
            'effective_on': start,
            if (end != null) 'effective_through': end,
            if (fact != null) 'fact_id': fact['fact_id'],
            if (hasValues) 'values': values,
          });
          return null;
        },
      ),
    );
  }

  Map<String, String> get _payerChoices => {
    for (final payer in _rows(record!, 'coverage_payers'))
      payer['id'] as String: payer['name'] as String,
  };

  Record? _subscriberDetails(Record values) {
    final single = values['subscriber_name_format'] == 'single';
    final given = lines(values['subscriber_given']);
    final birth = values['subscriber_birth_date'];
    if (!validRecordDate(birth) ||
        (single
            ? values['subscriber_single'] == null
            : given.isEmpty || values['subscriber_family'] == null)) {
      return null;
    }
    return {
      'legal_name': single
          ? {'single': values['subscriber_single']}
          : {
              'given': given,
              'family': values['subscriber_family'],
              if (values['subscriber_suffix'] != null)
                'suffix': values['subscriber_suffix'],
            },
      'birth_date': birth,
      'administrative_sex': values['subscriber_sex'],
      if (values['subscriber_party'] != null)
        'party_id': values['subscriber_party'],
    };
  }

  void _verifySubscriber() {
    _edit(
      RecordEditor(
        fields: const [
          ...subscriberFields,
          FieldSpec('source_ref', 'Verified evidence source reference'),
        ],
        initial: const {
          'subscriber_name_format': 'structured',
          'subscriber_sex': 'unknown',
          'subscriber_relationship': 'child',
        },
        visible: _subscriberFieldVisible,
        saveLabel: 'Confirm subscriber verification',
        cancel: _cancel,
        save: (input) {
          final details = _subscriberDetails(input);
          if (details == null || input['source_ref'] == null) {
            return 'Enter the verified subscriber name, birth date, and evidence reference.';
          }
          final payload = {
            ..._subject,
            'expected_revision': record!['revision'],
            'subscriber': details,
            'relationship': input['subscriber_relationship'],
            'source_ref': input['source_ref'],
          };
          _verifyRelationship('verify_coverage_subscriber', payload);
          return null;
        },
      ),
    );
  }

  bool _subscriberFieldVisible(FieldSpec field, Record input) =>
      switch (field.key) {
        'subscriber_single' => input['subscriber_name_format'] == 'single',
        'subscriber_given' ||
        'subscriber_family' ||
        'subscriber_suffix' => input['subscriber_name_format'] != 'single',
        _ => true,
      };

  void _editSubscriberRestoration(Record row) {
    final coverage = row['values'] as Record;
    final subscriber = coverage['subscriber'] as Record;
    final name = subscriber['legal_name'] as Record;
    _edit(
      RecordEditor(
        fields: const [
          ...subscriberFields,
          FieldSpec('subscriber_evidence', 'Subscriber verification reference'),
          effectiveFrom,
          effectiveThrough,
        ],
        initial: {
          'subscriber_party': coverage['subscriber_party_id'],
          'subscriber_name_format': name['single'] == null
              ? 'structured'
              : 'single',
          'subscriber_single': name['single'],
          'subscriber_given': (name['given'] as List?)?.join('\n'),
          'subscriber_family': name['family'],
          'subscriber_suffix': name['suffix'],
          'subscriber_birth_date': subscriber['birth_date'],
          'subscriber_sex': subscriber['administrative_sex'],
          'effective_on': record!['facts_as_of'],
        },
        visible: (field, input) =>
            field.key != 'subscriber_party' &&
            field.key != 'subscriber_relationship' &&
            _subscriberFieldVisible(field, input),
        saveLabel: 'Save coverage',
        cancel: _cancel,
        save: (input) {
          final start = input['effective_on'];
          final end = input['effective_through'];
          if (!validRecordDate(start) ||
              (end != null &&
                  (!validRecordDate(end) ||
                      (end as String).compareTo(start as String) < 0))) {
            return 'Enter a valid effective date range.';
          }
          final details = _subscriberDetails(input);
          if (details == null || input['subscriber_evidence'] == null) {
            return 'Enter the verified subscriber details and a fresh verification reference.';
          }
          _save('change_patient_fact', {
            'fact_kind': 'coverage',
            'action': 'reactivate',
            'effective_on': start,
            if (end != null) 'effective_through': end,
            'fact_id': row['fact_id'],
            'values': {
              'subscriber': {
                ...details,
                'evidence_ref': input['subscriber_evidence'],
              },
            },
          });
          return null;
        },
      ),
    );
    if (recordScroll.hasClients) recordScroll.jumpTo(0);
  }

  // The error identifies a lineage, not a particular version. Read authorized
  // history on demand without replacing the record or discarding the draft.
  Future<void> _showConflict(String factId, Record draft) => _operate(() async {
    final result = await widget.api.call('read_patient', {
      ..._subject,
      'include_staff_actions': true,
      'include_history': true,
    });
    if (!mounted) return;
    if (result['patient_id'] != widget.patientId ||
        result['revision'] != record?['revision']) {
      throw const RegistryFailure(
        'The patient record changed. Reload it before continuing.',
        code: 'stale_revision',
      );
    }
    final history = _rows(result, 'coverage_history');
    final priority =
        draft['values']?['priority'] ??
        history.reversed
            .where((item) => item['fact_id'] == draft['fact_id'])
            .firstOrNull?['values']['priority'];
    final from = draft['effective_on'] as String;
    final through = draft['effective_through'] as String?;
    for (final row in history) {
      if (row['fact_id'] != factId ||
          row['active'] != true ||
          row['superseded'] == true ||
          row['values']['priority'] != priority) {
        continue;
      }
      final start = row['effective_on'] as String;
      final end = row['effective_through'] as String?;
      if ((end != null && end.compareTo(from) < 0) ||
          (through != null && start.compareTo(through) > 0)) {
        continue;
      }
      final payer =
          result['coverage_payer_names']?[row['values']['payer_party_id']];
      conflictSummary = [
        'Conflicting $priority coverage',
        if (payer is String) payer,
        end == null ? 'From $start' : '$start through $end',
      ].join(' · ');
      return;
    }
    throw const RegistryFailure('The conflicting coverage is unavailable.');
  });

  void _editCoverage(String action, [Record? row]) {
    final reviewed = _can('coverage_review_request');
    final hasValues = action == 'create' || action == 'revise';
    final choices = _payerChoices;
    final old = row?['values'] as Record? ?? {};
    final canRetainSubscriber =
        action == 'revise' && old['subscriber'] is Record;
    final day = record!['facts_as_of'] as String;
    final previousEnd = row?['effective_through'] as String?;
    final start = row?['effective_on'] as String?;
    final useExistingStart =
        action == 'revise' &&
        start != null &&
        (day.compareTo(start) < 0 ||
            (previousEnd != null && day.compareTo(previousEnd) > 0));
    _edit(
      RecordEditor(
        fields: [
          if (hasValues) ...[
            FieldSpec('payer_party_id', 'Payer organization', options: choices),
            const FieldSpec(
              'priority',
              'Coverage priority',
              options: {
                'primary': 'Primary',
                'secondary': 'Secondary',
                'tertiary': 'Tertiary',
              },
            ),
            const FieldSpec('member_id', 'Member ID'),
            const FieldSpec('group_number', 'Group number (optional)'),
            if (!reviewed) ...[
              FieldSpec(
                'subscriber_mode',
                'Coverage subscriber',
                options: {
                  'self': 'Patient (self)',
                  if (canRetainSubscriber) 'retain': 'Keep verified subscriber',
                  'verified': 'Use a new verification',
                },
              ),
              ...subscriberFields,
              const FieldSpec(
                'subscriber_evidence',
                'Subscriber verification reference',
              ),
            ],
          ],
          effectiveFrom,
          if (action != 'deactivate') effectiveThrough,
        ],
        initial: {
          ...old,
          'payer_party_id': choices.containsKey(old['payer_party_id'])
              ? old['payer_party_id']
              : null,
          'priority': old['priority'] ?? 'primary',
          'subscriber_mode': canRetainSubscriber ? 'retain' : 'self',
          'subscriber_name_format': 'structured',
          'subscriber_sex': 'unknown',
          'subscriber_relationship': 'child',
          'effective_on': useExistingStart ? start : day,
          if (action == 'revise') 'effective_through': previousEnd,
        },
        visible: (field, input) {
          if (!field.key.startsWith('subscriber_') ||
              field.key == 'subscriber_mode')
            return true;
          return input['subscriber_mode'] == 'verified' &&
              _subscriberFieldVisible(field, input);
        },
        saveLabel: reviewed ? 'Submit coverage for review' : 'Save coverage',
        cancel: _cancel,
        save: (input) {
          final effectiveOn = input['effective_on'];
          final through = input['effective_through'];
          if (!validRecordDate(effectiveOn) ||
              (through != null &&
                  (!validRecordDate(through) ||
                      (through as String).compareTo(effectiveOn as String) <
                          0))) {
            return 'Enter a valid effective date range.';
          }
          if (hasValues &&
              (!choices.containsKey(input['payer_party_id']) ||
                  input['member_id'] == null)) {
            return 'Choose a payer organization and enter the member ID.';
          }
          Object subscriber = 'self';
          Object? relationship = 'self';
          if (hasValues && input['subscriber_mode'] == 'retain') {
            subscriber = {'retain': true};
            relationship = old['relationship'];
          }
          if (hasValues && input['subscriber_mode'] == 'verified') {
            final details = _subscriberDetails(input);
            if (details == null || input['subscriber_evidence'] == null) {
              return 'Enter the verified subscriber details and reference.';
            }
            subscriber = {
              ...details,
              'evidence_ref': input['subscriber_evidence'],
            };
            relationship = input['subscriber_relationship'];
          }
          _save('change_patient_fact', {
            'fact_kind': 'coverage',
            'action': action,
            'effective_on': effectiveOn,
            if (through != null) 'effective_through': through,
            if (row != null) 'fact_id': row['fact_id'],
            if (hasValues)
              'values': {
                'payer_party_id': input['payer_party_id'],
                'member_id': input['member_id'],
                if (input['group_number'] != null)
                  'group_number': input['group_number'],
                'priority': input['priority'],
                'subscriber': subscriber,
                'relationship': relationship,
              },
          });
          return null;
        },
      ),
    );
  }

  bool _guarantorFieldVisible(FieldSpec field, Record input) =>
      switch (field.key) {
        'single' => input['name_format'] == 'single',
        'given' || 'family' => input['name_format'] != 'single',
        _ => true,
      };

  Record? _guarantorName(Record input) {
    if (input['name_format'] == 'single') {
      return input['single'] == null ? null : {'single': input['single']};
    }
    final given = lines(input['given']);
    return given.isEmpty || input['family'] == null
        ? null
        : {'given': given, 'family': input['family']};
  }

  Record? _guarantorContact(Record input) {
    final contact = input['contact'];
    if (contact == null) return null;
    final kind = input['contact_kind'];
    return {
      'kind': kind,
      if (kind == 'email') 'address': contact else 'number': contact,
    };
  }

  void _verifyRelationship(String method, Record payload) {
    final intent = jsonEncode(payload);
    if (intent != pendingIntent) {
      pendingIntent = intent;
      pendingKey = newRequestKey();
    }
    _operate(() async {
      final result = await widget.api.call(
        method,
        payload,
        idempotencyKey: pendingKey,
      );
      if (!mounted) return;
      setState(() {
        final evidence = result['evidence_ref'] as String;
        if (method == 'verify_guarantor_assignment') {
          guarantorEvidence = evidence;
        } else {
          subscriberEvidence = evidence;
        }
        editor = null;
        pendingIntent = null;
        pendingKey = null;
      });
    });
  }

  void _verifyGuarantor() {
    _edit(
      RecordEditor(
        fields: [
          const FieldSpec('party_ref', 'Existing guarantor party reference'),
          ...guarantorIdentityFields,
          FieldSpec(
            'relationship',
            'Guarantor relationship',
            options: Map.of(guarantorRelationships)..remove('self'),
          ),
          effectiveFrom,
          const FieldSpec('source_ref', 'Guarantor evidence source reference'),
          ...guarantorContactFields,
        ],
        initial: {
          'name_format': 'structured',
          'relationship': 'parent',
          'effective_on': record!['facts_as_of'],
          'contact_kind': 'email',
        },
        visible: _guarantorFieldVisible,
        saveLabel: 'Confirm guarantor verification',
        cancel: _cancel,
        save: (input) {
          final name = _guarantorName(input);
          final start = input['effective_on'];
          final birth = input['birth_date'];
          if (name == null ||
              input['party_ref'] == null ||
              input['source_ref'] == null ||
              !validRecordDate(start)) {
            return 'Enter the party reference, legal name, evidence source, and effective date.';
          }
          if (birth != null && !validRecordDate(birth))
            return 'Enter a valid birth date or leave it empty.';
          _verifyRelationship('verify_guarantor_assignment', {
            ..._subject,
            'expected_revision': record!['revision'],
            'party_id': input['party_ref'],
            'legal_name': name,
            'relationship': input['relationship'],
            'effective_on': start,
            'source_ref': input['source_ref'],
            if (birth != null) 'birth_date': birth,
            if (_guarantorContact(input) case final Record contact)
              'contact': contact,
          });
          return null;
        },
      ),
    );
  }

  void _editGuarantor() {
    final reviewed = _can('guarantor_review_request');
    final previous = record!['guarantor_edit'] as Record?;
    final today = record!['facts_as_of'] as String;
    final lastDay = previous?['effective_on'] as String?;
    final nextDay = lastDay != null && today.compareTo(lastDay) <= 0
        ? DateTime.parse(
            lastDay,
          ).add(const Duration(days: 1)).toIso8601String().split('T').first
        : today;
    _edit(
      RecordEditor(
        fields: const [
          FieldSpec(
            'relationship',
            'Guarantor relationship',
            options: guarantorRelationships,
          ),
          FieldSpec(
            'selection',
            'Guarantor record',
            options: {
              'new': 'New person',
              'existing': 'Verified existing person',
            },
          ),
          FieldSpec('party_ref', 'Existing guarantor party reference'),
          FieldSpec('evidence_ref', 'Guarantor verification reference'),
          ...guarantorIdentityFields,
          ...guarantorContactFields,
          effectiveFrom,
        ],
        initial: {
          'relationship': 'self',
          'selection': 'new',
          'name_format': 'structured',
          'contact_kind': 'email',
          'effective_on': nextDay,
        },
        visible: (field, input) {
          if (field.key == 'relationship' || field.key == 'effective_on')
            return true;
          if (input['relationship'] == 'self') return false;
          final existing = input['selection'] == 'existing';
          return switch (field.key) {
            'party_ref' || 'evidence_ref' => existing,
            'selection' || 'contact' || 'contact_kind' => true,
            _ => !existing && _guarantorFieldVisible(field, input),
          };
        },
        saveLabel: reviewed
            ? 'Submit guarantor change for review'
            : 'Save guarantor',
        cancel: _cancel,
        save: (input) {
          final start = input['effective_on'];
          if (!validRecordDate(start) ||
              (lastDay != null && (start as String).compareTo(lastDay) <= 0)) {
            return lastDay == null
                ? 'Enter an effective date in YYYY-MM-DD format.'
                : 'Choose an effective date after $lastDay.';
          }
          final relationship = input['relationship'];
          final values = <String, dynamic>{'relationship': relationship};
          if (relationship != 'self' && input['selection'] == 'existing') {
            if (input['party_ref'] == null || input['evidence_ref'] == null) {
              return 'Enter the existing party and verification references.';
            }
            values['existing_guarantor'] = {
              'party_id': input['party_ref'],
              'evidence_ref': input['evidence_ref'],
              if (_guarantorContact(input) case final Record contact)
                'contact': contact,
            };
          } else if (relationship != 'self') {
            final name = _guarantorName(input);
            if (name == null) {
              return 'Enter the guarantor’s full legal name.';
            }
            final birth = input['birth_date'];
            if (birth != null && !validRecordDate(birth))
              return 'Enter a valid birth date or leave it empty.';
            final contact = _guarantorContact(input);
            if (contact == null)
              return 'Enter an email address or a phone number.';
            values['new_guarantor'] = {
              'legal_name': name,
              if (birth != null) 'birth_date': birth,
              'contact': contact,
            };
          }
          _save('change_patient_fact', {
            'fact_kind': 'guarantor_assignment',
            'action': previous == null ? 'create' : 'revise',
            'effective_on': start,
            if (previous != null) 'fact_id': previous['version_id'],
            'values': values,
          });
          return null;
        },
      ),
    );
  }

  void _viewGuarantor(String partyId, String relationshipId) {
    _operate(() async {
      final result = await widget.api.call('read_role_party', {
        'practice_id': widget.practiceId,
        'role_kind': 'guarantor',
        'party_id': partyId,
        'relationship_id': relationshipId,
      });
      if (mounted) setState(() => guarantorDetails = result);
    });
  }

  void _viewGuarantorCommunication(String relationshipId) {
    _operate(() async {
      final result = await widget.api.call('read_guarantor_communication', {
        ..._subject,
        'relationship_id': relationshipId,
      });
      if (mounted) {
        setState(() {
          guarantorInstructions = _rows(result, 'communication_instructions');
        });
      }
    });
  }

  void _editCommunication(
    String? relationshipId, [
    Record? previous,
    bool end = false,
  ]) {
    _edit(
      RecordEditor(
        key: ValueKey(
          previous?['version_id'] ?? 'new-communication-instruction',
        ),
        fields: end
            ? const [
                FieldSpec('effective_on', 'First inactive date (YYYY-MM-DD)'),
              ]
            : communicationFields,
        initial: communicationDraft(previous, record!['facts_as_of'] as String),
        visible: showCommunicationField,
        saveLabel: end
            ? 'End communication instruction'
            : 'Save communication instruction',
        cancel: _cancel,
        save: (input) {
          final validation = end
              ? (validRecordDate(input['effective_on'])
                    ? null
                    : 'Enter a valid inactive date.')
              : invalidCommunication(input);
          if (validation != null) return validation;
          _save('change_patient_fact', {
            'fact_kind': 'communication_instruction',
            if (relationshipId != null) 'relationship_id': relationshipId,
            'action': end
                ? 'deactivate'
                : previous == null
                ? 'create'
                : 'revise',
            'effective_on': input['effective_on'],
            if (!end && input['effective_through'] != null)
              'effective_through': input['effective_through'],
            if (previous != null) ...{
              'fact_id': previous['fact_id'],
              'expected_version_id': previous['version_id'],
            },
            if (!end) 'values': communicationValues(input),
          });
          return null;
        },
      ),
    );
    if (recordScroll.hasClients) recordScroll.jumpTo(0);
  }

  Future<void> _loadHeldContacts([String? after]) async {
    final result = await widget.api.call('list_contact_holds', {
      ..._subject,
      if (after != null) 'after': after,
    });
    if (!mounted) return;
    setState(() {
      heldContacts = {
        ...result,
        'items': [
          if (after != null) ..._rows(heldContacts ?? {}, 'items'),
          ..._rows(result, 'items'),
        ],
      };
    });
  }

  void _reviewHeldContact(Record work) {
    _edit(
      RecordEditor(
        key: ValueKey(work['work_id']),
        fields: const [
          FieldSpec(
            'channel',
            'Approved contact channel',
            options: deliveryChannels,
          ),
        ],
        initial: const {},
        saveLabel: 'Approve contact channel',
        cancel: _cancel,
        save: (input) {
          final channel = input['channel'];
          if (!deliveryChannels.containsKey(channel)) {
            return 'Choose the channel the person has authorized.';
          }
          _operate(() async {
            await widget.api.call('review_contact_hold', {
              ..._subject,
              'work_id': work['work_id'],
              'channel': channel,
            });
            await _loadHeldContacts();
            if (mounted) {
              setState(() {
                editor = null;
                savedMessage = 'Contact channel reviewed.';
              });
            }
          });
          return null;
        },
      ),
    );
    if (recordScroll.hasClients) recordScroll.jumpTo(0);
  }

  List<Widget> _instructionDetails(Record fact) {
    final values = fact['values'] as Record;
    final restrictions = values['restrictions'] as List;
    final alternates = values['alternate_channels'] as Record? ?? {};
    return [
      Text(
        restrictions
            .map((code) => instructionRestrictions[code] ?? code)
            .join(', '),
      ),
      _period(fact),
      for (final entry in alternates.entries)
        Text(_contactLabel({'fact_kind': entry.key, 'values': entry.value})),
      if (values['role_exception'] case final Record exception)
        Text(
          '${deliveryRoles[exception['role']]} exception from '
          '${exception['effective_on']} through ${exception['effective_through']}',
        ),
    ];
  }

  List<Widget> _communicationSettings({
    required List<Record>? instructions,
    required bool available,
    required bool editable,
    String? relationshipId,
  }) {
    final role = relationshipId == null ? 'patient' : 'guarantor';
    if (instructions == null) {
      return [
        TextButton(
          onPressed: !available
              ? null
              : relationshipId == null
              ? () => _operate(
                  () =>
                      _load(asOf, includeVersions, includeCommunication: true),
                )
              : () => _viewGuarantorCommunication(relationshipId),
          child: Text('View $role communication instructions'),
        ),
      ];
    }
    return [
      _heading(
        relationshipId == null
            ? 'Patient communication instructions'
            : 'Guarantor communication instructions',
      ),
      if (instructions.isEmpty)
        Text(
          relationshipId == null
              ? (asOf == null
                    ? 'No current patient instructions.'
                    : 'No instructions on this date.')
              : 'No current instructions.',
        ),
      for (final fact in instructions) ...[
        ..._instructionDetails(fact),
        if (editable)
          Wrap(
            children: [
              TextButton(
                onPressed: () => _editCommunication(relationshipId, fact),
                child: Text(
                  relationshipId == null
                      ? 'Revise patient instruction'
                      : 'Revise instruction',
                ),
              ),
              TextButton(
                onPressed: () => _editCommunication(relationshipId, fact, true),
                child: Text(
                  relationshipId == null
                      ? 'End patient instruction'
                      : 'End instruction',
                ),
              ),
            ],
          ),
      ],
      if (editable)
        TextButton(
          onPressed: () => _editCommunication(relationshipId),
          child: Text('Record $role instruction'),
        ),
    ];
  }

  List<Widget> _heldContactWork(bool editable) => [
    const Divider(),
    _heading('Held contacts'),
    if (heldContacts == null)
      TextButton(
        onPressed: editable ? () => _operate(_loadHeldContacts) : null,
        child: const Text('View held contacts'),
      )
    else ...[
      if (_rows(heldContacts!, 'items').isEmpty)
        const Text('No open contact holds.'),
      for (final work in _rows(heldContacts!, 'items'))
        ListTile(
          title: Text(
            '${deliveryChannels[work['channel']]} · ${deliveryRoles[work['role']]}',
          ),
          subtitle: Text('Held since ${work['opened_on']}'),
          trailing: TextButton(
            onPressed: editable ? () => _reviewHeldContact(work) : null,
            child: const Text('Review held contact'),
          ),
        ),
      if (heldContacts!['next_cursor'] case final String next)
        TextButton(
          onPressed: editable
              ? () => _operate(() => _loadHeldContacts(next))
              : null,
          child: const Text('Load more held contacts'),
        ),
    ],
  ];

  String _guarantorLabel(Record row, Record patient) {
    final relationship =
        guarantorRelationships[row['relationship']] ?? 'Guarantor';
    final identity =
        (patient['guarantor_names'] as Record?)?[row['party_id']] as Record?;
    return identity == null
        ? relationship
        : '${patientName({'legal_name': identity})} ($relationship)';
  }

  Widget _heading(String label) => Semantics(
    header: true,
    child: Text(label, style: Theme.of(context).textTheme.titleLarge),
  );

  String _contactLabel(Record row) {
    final values = row['values'] as Record;
    return switch (row['fact_kind']) {
      'email' => values['address'] as String,
      'phone' => values['number'] as String,
      _ => [
        ...(values['lines'] as List),
        values['city'],
        values['region'],
        values['postal_code'],
        values['country'],
      ].whereType<String>().join(', '),
    };
  }

  Widget _period(Record row) {
    final start = row['effective_on'];
    final end = row['effective_through'];
    final state = row['superseded'] == true
        ? 'Superseded'
        : row['active'] == false
        ? 'Inactive'
        : 'Active';
    return Text(
      end == null ? '$start · $state' : '$start through $end · $state',
    );
  }

  List<Record> _rows(Record values, String key) =>
      ((values[key] as List?) ?? const []).cast<Record>();

  Future<void> _proposeDuplicate(
    Record duplicate,
    List<Record> stayingOptions,
  ) => _operate(() async {
    final notifyAccessLost = widget.onAccessLost;
    final saved = await openDuplicateRetirementProposal(
      context,
      api: widget.api,
      practiceId: widget.practiceId,
      duplicate: duplicate,
      stayingOptions: stayingOptions,
      onLateAccessLost: (failure) {
        notifyAccessLost();
        if (!mounted) return;
        setState(() {
          _clearAccess();
          error = failure.message;
        });
        final route = ModalRoute.of(context);
        if (route != null && route.isActive) {
          Navigator.of(context).popUntil((entry) => entry == route);
        }
      },
    );
    if (mounted && saved != null) {
      final id = saved['review_id'] as String;
      setState(
        () => savedMessage =
            'Duplicate retirement review ${id.substring(0, id.length < 8 ? id.length : 8)} submitted.',
      );
    }
  });

  Future<void> _decideCorrection(Record decision) async {
    if (busy || editor != null || !_can('ehr_correction')) return;
    await _sendEhrDecision((
      operation: EhrOperation.correction,
      request: Map<String, dynamic>.unmodifiable({..._subject, ...decision}),
      key: newRequestKey(),
    ));
  }

  Future<void> _sendEhrDecision(EhrCommand command) async {
    if (busy || accessLost) return;
    if (recordScroll.hasClients) recordScroll.jumpTo(0);
    await _operate(
      () async {
        setState(() => savedMessage = null);
        final outcome = command.request['outcome'];
        if (outcome == 'applied') {
          widget.onRecordWriteStarted?.call(affectsIdentity: true);
        }
        try {
          await widget.api.sendEhrDecision(command);
        } on RegistryFailure {
          if (mounted) stale = true;
          rethrow;
        }
        if (!mounted) return;
        setState(() {
          savedMessage = switch (command.operation) {
            EhrOperation.reassertBirthDate =>
              'Date of birth queued for EHR review.',
            EhrOperation.correction =>
              outcome == 'applied'
                  ? 'Correction applied. EHR update queued.'
                  : 'Correction declined. Patient details unchanged.',
          };
          stale = true;
        });
        await _load(null, includeVersions);
        if (mounted && outcome == 'applied') {
          widget.onPatientChanged(record!);
        }
      },
      explain: (failure) {
        if (command.operation == EhrOperation.reassertBirthDate &&
            failure.code == 'action_held') {
          return 'Check contact details and privacy instructions before requesting another review.';
        }
        return failure.message;
      },
    );
  }

  Future<void> _reviewBirthDate(Record notice) async {
    final current = record;
    if (current == null || busy || !_can('ehr_reassert')) return;
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Request another review?'),
        content: Text(
          "Confirm that ${patientName(current)}’s date of birth is "
          "${current['birth_date']} and send the current demographics to "
          "${notice['ehr_issuer']} for review?",
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(context, false),
            child: const Text('Cancel'),
          ),
          FilledButton(
            onPressed: () => Navigator.pop(context, true),
            child: const Text('Send for review'),
          ),
        ],
      ),
    );
    if (!mounted ||
        confirmed != true ||
        record != current ||
        busy ||
        !_can('ehr_reassert'))
      return;
    await _sendEhrDecision((
      operation: EhrOperation.reassertBirthDate,
      request: Map<String, dynamic>.unmodifiable({
        ..._subject,
        'link_id': notice['link_id'],
        'review_id': notice['review_id'],
        'demographic_version': notice['version'],
      }),
      key: newRequestKey(),
    ));
  }

  Widget _deliveryAlert(Record notice) {
    final (title, detail) = switch (notice['result']) {
      'identity_review' => (
        'Identity review required',
        'The EHR paused patient updates.',
      ),
      'hold_rejected' => (
        'Date of birth needs review',
        'The EHR could not confirm this date of birth. Check the date before correcting it or requesting another review.',
      ),
      'rejected' => (
        'EHR rejected an update',
        'Review the link before sending another update.',
      ),
      'blocked' => (
        'Check the patient details',
        'This update could not be sent in the EHR format.',
      ),
      _ => (
        'EHR delivery needs follow-up',
        'The assigned staff member can check delivery.',
      ),
    };
    final colors = Theme.of(context).colorScheme;
    return Card(
      color: colors.secondaryContainer,
      child: ListTile(
        leading: const Icon(Icons.info_outline),
        title: Text(title),
        subtitle: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              "${notice['ehr_issuer']} · Version ${notice['version']}\n$detail",
            ),
            if (notice['result'] == 'hold_rejected' &&
                _can('ehr_reassert') &&
                notice['link_id'] is String &&
                notice['review_id'] is String &&
                notice['version'] is int)
              TextButton(
                onPressed: busy || editor != null
                    ? null
                    : () => _reviewBirthDate(notice),
                child: const Text('Review date of birth'),
              ),
          ],
        ),
      ),
    );
  }

  List<Widget> _recordContents(Record patient) {
    final notify = widget.onAccessLost;
    void endLinkSession() {
      if (mounted) {
        setState(() {
          _clearAccess();
          error = 'Access ended. Sign in again.';
        });
        final recordRoute = ModalRoute.of(context);
        if (recordRoute != null &&
            recordRoute.isActive &&
            !recordRoute.isCurrent) {
          Navigator.of(context).popUntil((route) => route == recordRoute);
        }
      }
      notify();
    }

    final contacts = patient['contacts'] as Record;
    final editable = !busy && !stale && editor == null;
    final versions = _rows(contacts, 'history');
    final coverages = _rows(patient, 'coverages');
    final coverageHistory = _rows(patient, 'coverage_history');
    final latestCoverage = <Object?, Record>{
      for (final row in coverageHistory) row['fact_id']: row,
    };
    final currentVersions = coverages.map((row) => row['version_id']).toSet();
    bool scheduled(Record row) =>
        (row['effective_on'] as String).compareTo(
          patient['facts_as_of'] as String,
        ) >
        0;
    final ownCoverage = _can('coverage_review_request');
    final canEditCoverage =
        (_can('coverage_update') || ownCoverage) && editable;
    final canSelectPayer = canEditCoverage && _payerChoices.isNotEmpty;
    final latest = <Object?, Record>{
      for (final row in versions) row['fact_id']: row,
    };
    final identityGroup = patient['identity_group'] as Record?;
    final stayingOptions = [
      if (identityGroup != null &&
          editable &&
          asOf == null &&
          _can('propose_duplicate_retirement'))
        for (final member in _rows(identityGroup, 'members'))
          if (member['role_kind'] == 'patient' &&
              member['active'] == true &&
              member['patient_id'] != patient['patient_id'])
            member,
    ];
    return [
      _heading(patientName(patient)),
      // Keep unresolved confirmations mounted but inaccessible in dated views.
      if ((asOf != null && patient['office_id'] is String) ||
          (_can('ehr_link') && patient['active'] == true))
        Visibility(
          key: const ValueKey('patient-ehr-link'),
          visible: editable && asOf == null,
          maintainState: true,
          child: EhrLink(
            api: widget.api,
            allowCreate: _can('ehr_create'),
            patientId: widget.patientId,
            scope: (
              practice: widget.practiceId,
              office: patient['office_id'] as String,
            ),
            onAccessLost: endLinkSession,
          ),
        ),
      if (widget.api.portalInvitations &&
          asOf == null &&
          patient['active'] == true)
        PortalInvitation(
          key: ValueKey((widget.practiceId, widget.patientId)),
          api: widget.api,
          practice: widget.practiceId,
          office: patient['office_id'] as String,
          patient: widget.patientId,
          name: patientName(patient),
          enabled: editable,
          onAccessLost: (_) => endLinkSession(),
        ),
      if (_can('ehr_correction'))
        for (final item in _rows(patient, 'ehr_corrections'))
          EhrCorrection(
            key: ValueKey(item['work_id']),
            item: item,
            enabled: editable,
            onDecide: _decideCorrection,
          ),
      if (asOf == null)
        for (final alert in _rows(patient, 'ehr_delivery_alerts'))
          _deliveryAlert(alert),
      Text('Date of birth: ${patient['birth_date']}'),
      Text('Administrative sex: ${patient['administrative_sex']}'),
      if (patient['active'] == false) const Text('Inactive patient'),
      if (patient['deactivated_on'] case final String day)
        Text('Inactive from $day'),
      if (patient['lifecycle_history'] case final List history)
        for (final row in history.cast<Record>())
          Text(
            "${row['operation'] == 'deactivate_patient' ? 'Deactivation' : 'Reactivation'} effective ${row['effective_on']}",
          ),
      if (editable &&
          asOf == null &&
          ['deactivate', 'reactivate', 'propose_hard_delete'].any(_can))
        Wrap(
          spacing: 12,
          children: [
            if (_can('deactivate'))
              TextButton(
                onPressed: () => _editLifecycle(deactivate: true),
                child: const Text('Deactivate patient'),
              ),
            if (_can('reactivate'))
              TextButton(
                onPressed: () => _editLifecycle(deactivate: false),
                child: const Text('Reactivate patient'),
              ),
            if (offerLifecycleReview &&
                (_can('deactivate') || _can('reactivate')))
              TextButton(
                onPressed: () => _editLifecycle(
                  deactivate: _can('deactivate'),
                  requestReview: true,
                ),
                child: const Text('Request lifecycle review'),
              ),
            if (_can('propose_hard_delete'))
              TextButton(
                onPressed: _requestHardDelete,
                child: const Text('Request hard-delete review'),
              ),
          ],
        ),
      for (final key in demographicLabels.keys)
        if (patient[key] != null)
          Text(
            patient[key] as String,
            semanticsLabel: '${demographicLabels[key]}: ${patient[key]}',
          ),
      if (_can('update') && editable)
        TextButton(
          onPressed: _editDemographics,
          child: const Text('Edit demographics'),
        ),
      if (editor != null)
        IgnorePointer(
          key: const ValueKey('patient-record-editor'),
          ignoring: busy || stale,
          child: editor!,
        ),
      if (identityGroup != null) ...[
        const Divider(height: 36),
        _heading('Linked records'),
        for (final member in _rows(identityGroup, 'members'))
          Semantics(
            container: true,
            child: ListTile(
              contentPadding: EdgeInsets.zero,
              title: Text(patientName(member)),
              subtitle: Text(identityRoleLabel(member)),
            ),
          ),
        if (stayingOptions.isNotEmpty)
          TextButton(
            onPressed: () => _proposeDuplicate(patient, stayingOptions),
            child: const Text('Propose duplicate retirement'),
          ),
      ],
      const Divider(height: 36),
      _heading('Contact and coverage'),
      Text('As of ${patient['facts_as_of']}'),
      const SizedBox(height: 10),
      TextField(
        autofillHints: null,
        controller: date,
        enabled: editable,
        decoration: const InputDecoration(
          labelText: 'As-of date (YYYY-MM-DD)',
          border: OutlineInputBorder(),
        ),
      ),
      Wrap(
        spacing: 12,
        children: [
          TextButton(
            onPressed: editable
                ? () => _view(date.text.trim(), includeVersions)
                : null,
            child: const Text('View date'),
          ),
          if (asOf != null)
            TextButton(
              onPressed: editable ? () => _view(null, includeVersions) : null,
              child: const Text('View current record'),
            ),
          TextButton(
            onPressed: editable ? () => _view(asOf, !includeVersions) : null,
            child: Text(
              includeVersions ? 'Hide version history' : 'Show version history',
            ),
          ),
        ],
      ),
      if (patient['guarantor'] case final Record selectedGuarantor) ...[
        const Divider(),
        _heading('Guarantor'),
        if (guarantorDetails case final Record details) ...[
          Text(
            "${patientName(details)} (${guarantorRelationships[details['relationship']] ?? 'Guarantor'})",
          ),
          Text("Guarantor effective from ${details['effective_on']}"),
        ] else
          Text(_guarantorLabel(selectedGuarantor, patient)),
        if (editable &&
            _can('guarantor_read') &&
            guarantorDetails == null &&
            patient['guarantor_relationship_id'] is String)
          TextButton(
            onPressed: () => _viewGuarantor(
              selectedGuarantor['party_id'] as String,
              patient['guarantor_relationship_id'] as String,
            ),
            child: const Text('View guarantor details'),
          ),
        if (_can('verify_guarantor_assignment') || _can('guarantor_update'))
          SelectionArea(
            child: Text(
              'Guarantor party reference ${selectedGuarantor['party_id']}',
            ),
          ),
        if (_can('verify_guarantor_assignment') && editable)
          TextButton(
            onPressed: _verifyGuarantor,
            child: const Text('Verify guarantor assignment'),
          ),
        if (guarantorEvidence != null) ...[
          const Text('Guarantor verification reference'),
          SelectionArea(child: Text(guarantorEvidence!)),
        ],
        if (_can('guarantor_communication') &&
            patient['guarantor_relationship_id'] is String)
          ..._communicationSettings(
            instructions: guarantorInstructions,
            relationshipId: patient['guarantor_relationship_id'] as String,
            editable: editable,
            available: editable,
          ),
        if ((_can('guarantor_update') || _can('guarantor_review_request')) &&
            editable)
          TextButton(
            onPressed: _editGuarantor,
            child: Text(
              _can('guarantor_review_request')
                  ? 'Request guarantor change'
                  : 'Change guarantor',
            ),
          ),
        if (includeVersions) ...[
          _heading('Guarantor history'),
          if (_rows(patient, 'guarantor_history').isEmpty)
            const Text('No recorded guarantor changes.'),
          for (final row in _rows(patient, 'guarantor_history')) ...[
            Text(_guarantorLabel(row, patient)),
            if (_can('verify_guarantor_assignment') || _can('guarantor_update'))
              SelectionArea(
                child: Text('Guarantor party reference ${row['party_id']}'),
              ),
            Text(
              row['effective_through'] == null
                  ? 'From ${row['effective_on']}'
                  : '${row['effective_on']} through ${row['effective_through']}',
            ),
          ],
        ],
      ],
      if (_hasAction('patient_communication_read')) ...[
        const Divider(),
        ..._communicationSettings(
          instructions: showPatientCommunication
              ? _rows(patient, 'communication_instructions')
              : null,
          available: editable,
          editable: editable && _can('patient_communication_update'),
        ),
        if (showPatientCommunication && includeVersions) ...[
          _heading('Patient communication history'),
          if (_rows(patient, 'communication_instruction_history').isEmpty)
            const Text('No recorded instruction versions.'),
          for (final fact in _rows(
            patient,
            'communication_instruction_history',
          ))
            ..._instructionDetails(fact),
        ],
      ],
      if (_can('contact_holds')) ..._heldContactWork(editable),
      for (final group in contactGroups.entries) ...[
        const Divider(),
        _heading(switch (group.key) {
          'phone' => 'Phone numbers',
          'email' => 'Email addresses',
          _ => 'Postal addresses',
        }),
        for (final row in _rows(contacts, group.value)) ...[
          Text(_contactLabel(row)),
          _period(row),
          if (row['values']['use'] != null)
            Text(row['values']['use'] as String),
          if (row['values']['preferred'] == true) const Text('Preferred'),
          if (_can('contact_update') && editable)
            Wrap(
              spacing: 12,
              children: [
                TextButton(
                  onPressed: () => _editContact(group.key, 'revise', row),
                  child: Text('Revise ${contactLabels[group.key]}'),
                ),
                TextButton(
                  onPressed: () => _editContact(group.key, 'deactivate', row),
                  child: Text('End ${contactLabels[group.key]}'),
                ),
              ],
            ),
        ],
        if (_can('contact_update') && editable)
          TextButton(
            onPressed: () => _editContact(group.key, 'create'),
            child: Text('Add ${contactLabels[group.key]}'),
          ),
      ],
      const Divider(),
      _heading('Coverage'),
      if (_can('verify_subscriber') && editable)
        TextButton(
          onPressed: _verifySubscriber,
          child: const Text('Verify subscriber'),
        ),
      if (subscriberEvidence != null) ...[
        const Text('Subscriber verification reference'),
        SelectionArea(child: Text(subscriberEvidence!)),
      ],
      if (coverages.isEmpty) const Text('No coverage on this date.'),
      for (final row in coverages) ...[
        ..._coverage(row),
        if (canEditCoverage &&
            (!ownCoverage || row['values']['subscriber'] == 'self'))
          // A finite end may be the day before a scheduled replacement.
          // Only the latest version of a policy can accept a change.
          if (!includeVersions && row['effective_through'] != null)
            TextButton(
              onPressed: () => _view(null, true),
              child: const Text('Show history to edit coverage'),
            )
          else if (includeVersions &&
              latestCoverage[row['fact_id']]?['version_id'] !=
                  row['version_id'])
            const Text(
              'A later version is scheduled. See Coverage version history.',
            )
          else
            Wrap(
              spacing: 12,
              children: [
                if (canSelectPayer)
                  TextButton(
                    onPressed: () => _editCoverage('revise', row),
                    child: Text(
                      ownCoverage
                          ? 'Request coverage correction'
                          : 'Revise coverage',
                    ),
                  ),
                TextButton(
                  onPressed: () => _editCoverage('deactivate', row),
                  child: Text(
                    ownCoverage ? 'Request coverage end' : 'End coverage',
                  ),
                ),
              ],
            ),
      ],
      if (canSelectPayer)
        TextButton(
          onPressed: () => _editCoverage('create'),
          child: Text(ownCoverage ? 'Request new coverage' : 'Add coverage'),
        ),
      if (canEditCoverage && !canSelectPayer)
        const Text('No payer organizations are registered for this practice.'),
      if (includeVersions) ...[
        const Divider(),
        _heading('Contact version history'),
        if (versions.isEmpty) const Text('No contact versions.'),
        for (final row in versions) ...[
          Text(_contactLabel(row)),
          _period(row),
          if (_can('contact_update') &&
              editable &&
              row['active'] == false &&
              identical(latest[row['fact_id']], row))
            TextButton(
              onPressed: () =>
                  _editContact(row['fact_kind'] as String, 'reactivate', row),
              child: Text('Reactivate ${contactLabels[row['fact_kind']]}'),
            ),
        ],
        _heading('Coverage version history'),
        if (coverageHistory.isEmpty) const Text('No coverage versions.'),
        for (final row in coverageHistory) ...[
          ..._coverage(row),
          if (canEditCoverage &&
              (!ownCoverage || row['values']['subscriber'] == 'self') &&
              identical(latestCoverage[row['fact_id']], row) &&
              !currentVersions.contains(row['version_id'])) ...[
            if (row['active'] == true && canSelectPayer)
              TextButton(
                onPressed: () => _editCoverage('revise', row),
                child: Text(switch ((scheduled(row), ownCoverage)) {
                  (true, true) => 'Request scheduled coverage correction',
                  (true, false) => 'Revise scheduled coverage',
                  (false, true) => 'Request coverage correction',
                  (false, false) => 'Revise coverage',
                }),
              ),
            if (!scheduled(row))
              TextButton(
                onPressed: () {
                  if (row['values']['subscriber'] == 'self') {
                    _editCoverage('reactivate', row);
                  } else {
                    _editSubscriberRestoration(row);
                  }
                },
                child: Text(
                  ownCoverage
                      ? 'Request coverage reactivation'
                      : 'Reactivate coverage',
                ),
              ),
          ],
        ],
      ],
    ];
  }

  List<Widget> _coverage(Record row) {
    final values = row['values'] as Record;
    final names = record?['coverage_payer_names'] as Record?;
    final payer = names?[values['payer_party_id']];
    final subscriber = values['subscriber'];
    return [
      Text('${values['priority']} coverage'),
      if (payer is String) Text('Payer: $payer'),
      Text('Member ID: ${values['member_id']}'),
      if (subscriber is Record) ...[
        Text('Subscriber: ${patientName(subscriber)}'),
        if (_can('verify_subscriber') || _can('coverage_update'))
          SelectionArea(
            child: Text(
              'Subscriber party reference ${values['subscriber_party_id']}',
            ),
          ),
        Text('Subscriber birth date: ${subscriber['birth_date']}'),
        Text(
          'Subscriber administrative sex: ${subscriber['administrative_sex']}',
        ),
        Text('Patient relationship: ${values['relationship']}'),
      ],
      if (values['group_number'] != null)
        Text('Group: ${values['group_number']}'),
      if (row.containsKey('recorded_effective_through') &&
          row['recorded_effective_through'] != row['effective_through'])
        Text(
          'Recorded through: ${row['recorded_effective_through'] ?? 'Open-ended'}',
        ),
      _period(row),
    ];
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(title: const Text('Patient record')),
    body: Center(
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 800),
        child: ListView(
          controller: recordScroll,
          padding: const EdgeInsets.all(24),
          children: [
            if (busy) const LinearProgressIndicator(semanticsLabel: 'Working'),
            if (savedMessage != null)
              Semantics(liveRegion: true, child: Text(savedMessage!)),
            if (error != null)
              Semantics(
                liveRegion: true,
                child: Text(
                  error!,
                  style: TextStyle(color: Theme.of(context).colorScheme.error),
                ),
              ),
            if (showConflict != null)
              TextButton(
                onPressed: showConflict,
                child: const Text('Show conflicting coverage'),
              ),
            if (conflictSummary != null)
              Semantics(liveRegion: true, child: Text(conflictSummary!)),
            if (_pendingEhrDecision case final command?
                when record != null) ...[
              Text(switch (command.operation) {
                EhrOperation.reassertBirthDate =>
                  'The review request is unconfirmed. Retry to recover the result.',
                EhrOperation.correction =>
                  command.request['outcome'] == 'applied'
                      ? 'The update is unconfirmed. Retry to recover the result.'
                      : 'The decline is unconfirmed. Retry to recover the result.',
              }),
              FilledButton(
                onPressed: busy
                    ? null
                    : () {
                        if (_pendingEhrDecision == command)
                          _sendEhrDecision(command);
                      },
                child: const Text('Retry original decision'),
              ),
            ],
            if (!accessLost && !busy && (record == null || stale))
              TextButton(
                onPressed: () => _view(asOf, includeVersions),
                child: const Text('Reload patient record'),
              ),
            if (record != null) ..._recordContents(record!),
          ],
        ),
      ),
    ),
  );
}
