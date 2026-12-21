import 'package:material_ui/material_ui.dart';

import '../patients/lifecycle.dart';
import '../patients/record.dart';
import '../registry_api.dart';
import 'coverage_reviews.dart' show reviewRoutes;

const _backupNotice = 'Backup copies age out on the backup retention schedule.';
const _categoryLabels = {
  'patient_role': 'Patient role',
  'patient_contacts': 'Patient contacts',
  'patient_coverage': 'Patient coverage',
  'patient_guarantor_assignment': 'Guarantor assignment for this patient',
  'patient_audit_values': 'Patient audit values',
  'unshared_identity': 'Identity used only by this patient role',
  'unshared_communication_instructions':
      'Communication instructions used only by this patient role',
  'shared_identity': 'Shared identity',
  'party_communication_instructions': 'Shared communication instructions',
  'guarantor_account_and_contact': 'Guarantor account and contact',
};

class PatientLifecycleReviews extends StatefulWidget {
  const PatientLifecycleReviews({
    required this.api,
    required this.office,
    required this.onAccessLost,
    required this.onPatientChanged,
    this.onRecordClosed,
    super.key,
  });

  final RegistryApi api;
  final Record office;
  final VoidCallback onAccessLost;
  final VoidCallback onPatientChanged;
  final ValueChanged<String>? onRecordClosed;

  @override
  State<PatientLifecycleReviews> createState() =>
      _PatientLifecycleReviewsState();
}

class _PatientLifecycleReviewsState extends State<PatientLifecycleReviews> {
  List<Record> items = [];
  Record? selected;
  Record? receipt;
  String? nextCursor;
  String? error;
  String? message;
  String? removalKey;
  bool busy = false;
  bool confirmed = false;
  bool accessLost = false;
  bool uncertain = false;

  String get _practice => widget.office['practice_id'] as String;

  @override
  void initState() {
    super.initState();
    _run(_load);
  }

  Future<void> _run(
    Future<void> Function() action, {
    bool removal = false,
  }) async {
    if (busy || accessLost) return;
    final notifyAccessLost = widget.onAccessLost;
    setState(() {
      busy = true;
      error = null;
    });
    try {
      await action();
    } on RegistryFailure catch (failure) {
      if (failure.accessLost) notifyAccessLost();
      if (!mounted) return;
      setState(() {
        error = failure.message;
        if (failure.accessLost) {
          _clearAccess();
        } else if (removal) {
          _removalFailure(failure);
        } else if (failure.code == 'stale_revision') {
          selected = null;
        }
      });
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  void _removalFailure(RegistryFailure failure) {
    uncertain =
        failure.code == null ||
        failure.code == 'outcome_indeterminate' ||
        failure.code == 'temporarily_unavailable';
    if (uncertain) return;
    confirmed = false;
    removalKey = null;
    if (failure.code == 'stale_revision' || failure.code == 'refresh_search') {
      selected = null;
      error = removalRefusal('stale_revision');
    } else if (selected case final Record review) {
      selected = {
        ...review,
        'blocker': failure.code,
        'can_confirm_eligibility': false,
        'comparison': null,
        'removal_scope': null,
      };
      error = null;
    }
  }

  void _clearAccess() {
    accessLost = true;
    items = [];
    selected = null;
    receipt = null;
    nextCursor = null;
    message = null;
    removalKey = null;
    confirmed = false;
    uncertain = false;
  }

  Future<void> _load([String? after]) async {
    final result = await widget.api.call('list_patient_lifecycle_reviews', {
      'practice_id': _practice,
      'office_id': widget.office['office_id'],
      if (after != null) 'after': after,
    });
    if (!mounted) return;
    setState(() {
      if (after == null) selected = null;
      items = [
        if (after != null) ...items,
        ...(result['items'] as List).cast<Record>(),
      ];
      nextCursor = result['next_cursor'] as String?;
    });
  }

  Record _target(Record review) => {
    'practice_id': _practice,
    'kind': review['kind'],
    'review_id': review['review_id'],
  };

  void _view(Record item) => _run(() async {
    setState(() {
      selected = null;
      receipt = null;
      message = null;
      confirmed = false;
      removalKey = null;
    });
    final review = await widget.api.call('read_review', _target(item));
    if (mounted) setState(() => selected = {...review, 'kind': item['kind']});
  });

  void _remove(Record review) {
    if (busy ||
        !confirmed ||
        review['can_confirm_eligibility'] != true ||
        review['comparison'] is! String ||
        review['removal_scope'] is! Record) {
      return;
    }
    final key = removalKey ??= newRequestKey();
    _run(() async {
      widget.onPatientChanged();
      final result = await widget.api.call('hard_delete_patient', {
        'practice_id': _practice,
        'review_id': review['review_id'],
        'review_revision': review['review_revision'],
        'patient_id': review['patient_id'],
        'expected_revision': review['patient_revision'],
        'reason_code': review['reason_code'],
        'comparison': review['comparison'],
        'confirmed_scope': true,
      }, idempotencyKey: key);
      if (!mounted) return;
      setState(() {
        items.removeWhere((item) => item['review_id'] == review['review_id']);
        selected = null;
        receipt = result;
        removalKey = null;
        confirmed = false;
        uncertain = false;
      });
    }, removal: true);
  }

  void _decide(Record review, String decision) => _run(() async {
    if (decision == 'approve') widget.onPatientChanged();
    final result = await widget.api.call('decide_review', {
      ..._target(review),
      'review_revision': review['review_revision'],
      'decision': decision,
    });
    if (!mounted) return;
    setState(() {
      items.removeWhere((item) => item['review_id'] == review['review_id']);
      selected = null;
      final work = result['review_work_ids'];
      message = decision == 'reject'
          ? 'Lifecycle change rejected.'
          : work is List && work.isNotEmpty
          ? 'Lifecycle change approved. Related roles were sent for review.'
          : 'Lifecycle change approved.';
    });
  });

  Future<void> _openPatient(String patientId) async {
    final notifyAccessLost = widget.onAccessLost;
    final onRecordClosed = widget.onRecordClosed;
    await Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (source) => PatientRecord(
          api: widget.api,
          practiceId: _practice,
          patientId: patientId,
          onAccessLost: () {
            notifyAccessLost();
            if (!mounted) return;
            setState(_clearAccess);
            closeRoutesAfterLateDenial(context, source);
          },
          onRecordWriteStarted: ({required affectsIdentity}) {
            if (!mounted) return;
            setState(() => selected = null);
            widget.onPatientChanged();
          },
          onPatientChanged: (_) {},
        ),
      ),
    );
    onRecordClosed?.call(patientId);
  }

  List<Widget> _scope(Record scope) => [
    const Text('Removed from live records and audit'),
    for (final category in (scope['removed'] as List).cast<String>())
      Text(_categoryLabels[category] ?? category),
    const SizedBox(height: 12),
    const Text('Retained'),
    if ((scope['retained'] as List).isEmpty)
      const Text('No records retained for another role.'),
    for (final row in (scope['retained'] as List).cast<Record>()) ...[
      Text(_categoryLabels[row['category']] ?? row['category'] as String),
      if (row['roles'] case final List roles)
        Text('Used by these roles: ${roles.join(', ')}')
      else if (row['reason'] == 'independent_guarantor_role')
        const Text('Used by an independent guarantor relationship.'),
    ],
  ];

  List<Widget> _removal(Record review) => [
    const Text('Reason: Recorded in error'),
    if (review['blocker'] case final String blocker) ...[
      Text(removalRefusal(blocker)),
      if (blocker == 'linked_activity' && review['patient_id'] is String) ...[
        const Text('Consider dated deactivation for this patient role.'),
        TextButton(
          onPressed: busy
              ? null
              : () => _openPatient(review['patient_id'] as String),
          child: const Text('Open patient record'),
        ),
      ],
    ] else if (review['can_confirm_eligibility'] == true &&
        review['removal_scope'] is Record &&
        review['comparison'] is String) ...[
      ..._scope(review['removal_scope'] as Record),
      const SizedBox(height: 12),
      const Text(_backupNotice),
      CheckboxListTile(
        contentPadding: EdgeInsets.zero,
        controlAffinity: ListTileControlAffinity.leading,
        value: confirmed,
        onChanged: busy || uncertain
            ? null
            : (value) => setState(() => confirmed = value == true),
        title: const Text('I reviewed the removal and retained records'),
      ),
      FilledButton(
        onPressed: busy || !confirmed ? null : () => _remove(review),
        child: Text(uncertain ? 'Check removal result' : 'Remove patient role'),
      ),
    ] else
      const Text('Waiting for the assigned reviewer.'),
  ];

  List<Widget> _lifecycle(Record review) {
    final change = review['proposed_action'] as Record;
    final deactivate = change['operation'] == 'deactivate_patient';
    final reason = (deactivate
        ? deactivationReasons
        : reactivationReasons)[change['reason_code']];
    return [
      Text(deactivate ? 'Deactivate patient' : 'Reactivate patient'),
      Text('Effective date: ${change['effective_on']}'),
      if (reason != null) Text('Reason: $reason'),
      if (review['stale_proposal'] == true)
        const Text('The patient record changed. Submit a new proposal.')
      else if (review['can_decide'] == true)
        Wrap(
          spacing: 12,
          children: [
            FilledButton(
              onPressed: busy ? null : () => _decide(review, 'approve'),
              child: const Text('Approve lifecycle change'),
            ),
            TextButton(
              onPressed: busy ? null : () => _decide(review, 'reject'),
              child: const Text('Reject lifecycle change'),
            ),
          ],
        )
      else
        const Text('Waiting for the assigned reviewer.'),
    ];
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(title: const Text('Patient lifecycle reviews')),
    body: Center(
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 800),
        child: ListView(
          padding: const EdgeInsets.all(24),
          children: [
            if (busy) const LinearProgressIndicator(semanticsLabel: 'Working'),
            if (error != null) Semantics(liveRegion: true, child: Text(error!)),
            if (message != null)
              Semantics(liveRegion: true, child: Text(message!)),
            if (!accessLost) ...[
              if (receipt case final Record result) ...[
                Semantics(
                  liveRegion: true,
                  child: Text(
                    'Patient role removed',
                    style: Theme.of(context).textTheme.titleLarge,
                  ),
                ),
                Text('Tombstone reference: ${result['tombstone_id']}'),
                ..._scope(result['removal_scope'] as Record),
                const SizedBox(height: 12),
                const Text(_backupNotice),
                const Divider(),
              ],
              if (selected == null) ...[
                for (final item in items)
                  Semantics(
                    container: true,
                    explicitChildNodes: true,
                    label:
                        "Review ${(item['review_id'] as String).split('').take(8).join()}",
                    child: ListTile(
                      title: Text(
                        item['kind'] == 'hard_delete'
                            ? 'Hard-delete request'
                            : 'Dated lifecycle change',
                      ),
                      subtitle: Text(
                        "Reference ${(item['review_id'] as String).split('').take(8).join()} · "
                        "${reviewRoutes[item['route']] ?? 'Pending review'}",
                      ),
                      trailing: TextButton(
                        onPressed: busy || uncertain ? null : () => _view(item),
                        child: Text(
                          item['kind'] == 'hard_delete'
                              ? 'Review removal'
                              : 'Review lifecycle change',
                        ),
                      ),
                    ),
                  ),
                if (items.isEmpty && !busy && error == null)
                  const Text('No open patient lifecycle reviews.'),
                if (nextCursor case final String cursor)
                  TextButton(
                    onPressed: busy || uncertain
                        ? null
                        : () => _run(() => _load(cursor)),
                    child: const Text('Load more reviews'),
                  ),
                TextButton(
                  onPressed: busy || uncertain ? null : () => _run(_load),
                  child: const Text('Refresh reviews'),
                ),
              ] else if (selected case final Record detail) ...[
                if (detail['patient_legal_name'] is Record)
                  Text(
                    patientName({'legal_name': detail['patient_legal_name']}),
                  ),
                if (detail['patient_birth_date'] case final String date)
                  Text('Date of birth: $date'),
                if (detail['kind'] == 'hard_delete')
                  ..._removal(detail)
                else
                  ..._lifecycle(detail),
                TextButton(
                  onPressed: busy || uncertain
                      ? null
                      : () => setState(() {
                          selected = null;
                          confirmed = false;
                          removalKey = null;
                        }),
                  child: const Text('Back to reviews'),
                ),
              ],
            ],
          ],
        ),
      ),
    ),
  );
}
