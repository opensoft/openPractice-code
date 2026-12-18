import 'package:material_ui/material_ui.dart';

import '../patients/identity_label.dart';
import '../registry_api.dart';

String? duplicateRetirementIssue(String? code, {String? workId}) {
  final message = switch (code) {
    'future_appointment' =>
      'This record has a future appointment. Rebook or cancel it before retirement.',
    'uncharged_visit' => 'A visit still needs to be charged or canceled.',
    'unbilled_charge' => 'A charge still needs to be billed or canceled.',
    'ehr_link_requires_staying_record' => 'The EHR-linked record must stay.',
    'pending_ehr_link_requires_withdrawal' =>
      'The pending EHR link requires a named withdrawal before retirement.',
    'ehr_identity_conflict' =>
      'The records point to different EHR records. EHR identity review is required.',
    'dependency_unavailable' =>
      'The registry could not verify the current EHR or activity status.',
    'relationship_review_required' =>
      'The review of coverage, guarantor and preferences is required.',
    'different_identity_groups' =>
      'These patient records are no longer linked in one group.',
    'staying_record_inactive' => 'The record to keep must be active.',
    'duplicate_record_inactive' =>
      'The duplicate record is already inactive or scheduled for retirement.',
    'stale_revision' =>
      'The records changed. Reopen the current patient records before proposing retirement.',
    _ => null,
  };
  return workId == null
      ? message
      : '${message ?? 'Retirement is held for review.'} Work reference $workId.';
}

Future<Record?> openDuplicateRetirementProposal(
  BuildContext context, {
  required RegistryApi api,
  required String practiceId,
  required Record duplicate,
  required List<Record> stayingOptions,
  required ValueChanged<RegistryFailure> onLateAccessLost,
}) async {
  final result = await showDialog<Object>(
    context: context,
    barrierDismissible: false,
    builder: (_) => _RetirementProposal(
      api: api,
      practiceId: practiceId,
      duplicate: duplicate,
      stayingOptions: stayingOptions,
      onLateAccessLost: onLateAccessLost,
    ),
  );
  if (result is RegistryFailure) throw result;
  return result as Record?;
}

class _RetirementProposal extends StatefulWidget {
  const _RetirementProposal({
    required this.api,
    required this.practiceId,
    required this.duplicate,
    required this.stayingOptions,
    required this.onLateAccessLost,
  });

  final RegistryApi api;
  final String practiceId;
  final Record duplicate;
  final List<Record> stayingOptions;
  final ValueChanged<RegistryFailure> onLateAccessLost;

  @override
  State<_RetirementProposal> createState() => _RetirementProposalState();
}

class _RetirementProposalState extends State<_RetirementProposal> {
  final date = TextEditingController();
  String? stayingId;
  String? error;
  String requestKey = newRequestKey();
  bool busy = false;

  @override
  void dispose() {
    date.dispose();
    super.dispose();
  }

  bool get _current => mounted && ModalRoute.of(context)?.isCurrent == true;

  Future<void> _submit() async {
    final notifyLateDenial = widget.onLateAccessLost;
    setState(() {
      busy = true;
      error = null;
    });
    try {
      final staying = await widget.api.call('read_patient', {
        'practice_id': widget.practiceId,
        'patient_id': stayingId,
      });
      // A dismissed dialog stays mounted during its exit animation.
      if (!_current) return;
      final review = await widget.api.call('open_review', {
        'practice_id': widget.practiceId,
        'kind': 'duplicate_retirement',
        'proposed_action': {
          'duplicate_patient_id': widget.duplicate['patient_id'],
          'staying_patient_id': staying['patient_id'],
          'expected_duplicate_revision': widget.duplicate['revision'],
          'expected_staying_revision': staying['revision'],
          'effective_on': date.text.trim(),
        },
      }, idempotencyKey: requestKey);
      if (_current) Navigator.of(context).pop(review);
    } on RegistryFailure catch (failure) {
      if (!_current) {
        if (failure.accessLost) notifyLateDenial(failure);
        return;
      }
      if (failure.accessLost) {
        Navigator.of(context).pop(failure);
        return;
      }
      setState(() {
        busy = false;
        error =
            duplicateRetirementIssue(failure.code, workId: failure.workId) ??
            failure.message;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final effectiveOn = date.text.trim();
    final validDate = RegExp(r'^\d{4}-\d{2}-\d{2}$').hasMatch(effectiveOn);
    return AlertDialog(
      title: const Text('Propose duplicate retirement'),
      content: SizedBox(
        width: 620,
        child: SingleChildScrollView(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Text('Record to retire · ${patientName(widget.duplicate)}'),
              Text('Patient record ${widget.duplicate['patient_id']}'),
              const SizedBox(height: 16),
              DropdownButtonFormField<String>(
                isExpanded: true,
                decoration: const InputDecoration(labelText: 'Record to keep'),
                items: [
                  for (final row in widget.stayingOptions)
                    DropdownMenuItem(
                      value: row['patient_id'] as String,
                      child: Text('${patientName(row)} · ${row['patient_id']}'),
                    ),
                ],
                onChanged: busy
                    ? null
                    : (value) => setState(() {
                        stayingId = value;
                        requestKey = newRequestKey();
                      }),
              ),
              TextField(
                autofillHints: null,
                controller: date,
                enabled: !busy,
                onChanged: (_) => setState(() => requestKey = newRequestKey()),
                decoration: const InputDecoration(
                  labelText: 'Effective date (YYYY-MM-DD)',
                ),
              ),
              if (error != null) Text(error!, semanticsLabel: 'Error: $error'),
            ],
          ),
        ),
      ),
      actions: [
        TextButton(
          onPressed: busy ? null : () => Navigator.of(context).pop(),
          child: const Text('Cancel'),
        ),
        FilledButton(
          onPressed: busy || stayingId == null || !validDate ? null : _submit,
          child: const Text('Submit retirement review'),
        ),
      ],
    );
  }
}
