import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../registry_api.dart';

/// Isolated comparison surface until the live registry and EHR routes are approved.
class EhrLink extends StatefulWidget {
  const EhrLink({super.key, required this.api, required this.patientId});

  final RegistryApi api;
  final String patientId;

  @override
  State<EhrLink> createState() => _EhrLinkState();
}

class _EhrLinkState extends State<EhrLink> {
  final target = TextEditingController();
  Record? view;
  String? error;
  String? outcome;
  int generation = 0;
  bool checked = false;
  bool busy = false;

  bool recovering = false;
  String? originalTicket;
  bool canRetry = false;
  late StreamSubscription<RegistryFailure> access;

  @override
  void initState() {
    super.initState();
    _watchAccess();
  }

  void _watchAccess() {
    access = widget.api.lateAccessLoss.asStream().listen(_endSession);
  }

  void _endSession(RegistryFailure failure) {
    if (!mounted) return;
    setState(() {
      reset();
      target.clear();
      outcome = failure.message;
    });
  }

  @override
  void didUpdateWidget(EhrLink oldWidget) {
    super.didUpdateWidget(oldWidget);
    final changed = !identical(widget.api, oldWidget.api);
    if (changed) {
      access.cancel();
      _watchAccess();
    }
    if (changed || widget.patientId != oldWidget.patientId) {
      reset();
      target.clear();
    }
  }

  @override
  void dispose() {
    access.cancel();
    reset();
    target.clear();
    target.dispose();
    super.dispose();
  }

  void reset({bool recovery = false}) {
    generation++;
    view = null;
    originalTicket = null;
    error = null;
    outcome = null;
    checked = false;
    busy = false;
    canRetry = false;
    recovering = recovery;
  }

  void _showReceipt(Record result) {
    target.clear();
    if (result['status'] == 'pending') {
      recovering = true;
      canRetry = originalTicket != null;
      error = 'The request is still pending. Check again later.';
      return;
    }
    reset();
    outcome = switch (result['status']) {
      'active' => 'Patient linked',
      'identity_review' => 'Identity review required',
      'refused' => 'Link refused',
      'revoked' || 'superseded' => 'This link is no longer active',
      _ => 'The link status is unavailable',
    };
  }

  void _showComparison(Record result, String mode) {
    bool text(Object? value) => value is String && value.trim().isNotEmpty;
    bool valid(Object? record, {bool chart = false}) =>
        record is Record &&
        text(record['name']) &&
        ['birth_date', 'administrative_sex'].every(
          (key) =>
              text(record[key]) ||
              chart && record.containsKey(key) && record[key] == null,
        );
    if (result['mode'] != mode ||
        !text(result['comparison']) ||
        !text(result['ehr_issuer']) ||
        !valid(result['practice']) ||
        !(mode == 'create_new'
            ? result['ehr'] == null
            : valid(result['ehr'], chart: true))) {
      error = 'The current comparison is unavailable.';
      return;
    }
    view = result;
  }

  void _failure(RegistryFailure failure) {
    final stale =
        failure.code == 'refresh_search' || failure.code == 'not_found';
    if (stale || failure.code == 'action_held') {
      reset(recovery: recovering || failure.code == 'action_held');
    } else if (originalTicket != null) {
      // Ambiguous initial delivery. Only a pending receipt can enable a retry.
      recovering = true;
      target.clear();
    }
    if (stale) {
      error = recovering
          ? 'The records changed. Check the latest request and compare again.'
          : 'The comparison is no longer available. Check the ID and compare again.';
    } else {
      error = failure.message;
    }
  }

  Future<void> _request(
    String operation,
    Record body,
    void Function(Record) receive,
  ) async {
    final api = widget.api;
    final attempt = ++generation;
    setState(() {
      busy = true;
      checked = false;
      canRetry = false;
      view = null;
      error = null;
    });
    try {
      final result = await api.call(operation, body);
      if (!mounted || generation != attempt) return;
      setState(() {
        busy = false;
        receive(result);
      });
    } on RegistryFailure catch (failure) {
      if (!mounted || !identical(widget.api, api)) return;
      // A denied session also ends access after switching to another patient.
      if (failure.accessLost) {
        _endSession(failure);
      } else if (generation == attempt) {
        setState(() {
          busy = false;
          _failure(failure);
        });
      }
    }
  }

  void checkLatest() {
    if (busy || outcome != null) return;
    target.clear();
    final patient = {'patient_id': widget.patientId};
    _request('reconcile_ehr_link', patient, (receipt) {
      if (receipt['status'] != 'comparison_required') {
        _showReceipt(receipt);
        return;
      }
      // The journal selects the original chart. A typed ID cannot override it.
      recovering = true;
      originalTicket = null;
      _request(
        'compare_recovered_ehr_link',
        patient,
        (result) => _showComparison(result, 'comparison_required'),
      );
    });
  }

  void preview({bool create = false}) {
    if (busy || recovering || outcome != null) return;
    final id = target.text.trim();
    if (!create && id.isEmpty) {
      setState(() => error = 'Enter the patient ID from openChart.');
      return;
    }
    final mode = create ? 'create_new' : 'link_existing';
    _request('preview_ehr_link', {
      'mode': mode,
      'patient_id': widget.patientId,
      if (!create) 'ehr_patient_id': id,
    }, (result) => _showComparison(result, mode));
  }

  void confirm() {
    if (busy || outcome != null) return;
    if (!canRetry && !checked) return;
    final ticket = canRetry ? originalTicket : view?['comparison'];
    if (ticket == null) return;
    final recheck = recovering && !canRetry;
    if (!recheck) originalTicket = ticket;
    _request(recheck ? 'confirm_recovered_ehr_link' : 'confirm_ehr_link', {
      'comparison': ticket,
      'confirmed': true,
    }, _showReceipt);
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final comparison = view;
    final existing = recovering || comparison?['mode'] == 'link_existing';
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Text(
          outcome ??
              (comparison == null
                  ? recovering
                        ? 'Check a link request'
                        : 'Link a patient'
                  : existing
                  ? 'Compare records'
                  : 'Create a clinical record'),
          style: theme.textTheme.headlineSmall?.copyWith(
            fontWeight: FontWeight.w700,
          ),
        ),
        const SizedBox(height: 12),
        if (outcome == null && comparison == null && !recovering) ...[
          Text('Select the openChart record for patient ${widget.patientId}.'),
          const SizedBox(height: 20),
          TextField(
            autofillHints: null,
            controller: target,
            enabled: !busy,
            autocorrect: false,
            enableSuggestions: false,
            decoration: const InputDecoration(
              labelText: 'openChart patient ID',
              border: OutlineInputBorder(),
            ),
            onSubmitted: (_) => preview(),
          ),
          const SizedBox(height: 20),
          FilledButton(
            onPressed: busy ? null : () => preview(),
            child: const Text('Compare records'),
          ),
          TextButton(
            onPressed: busy ? null : () => preview(create: true),
            child: const Text('Create a new openChart patient'),
          ),
        ] else if (comparison != null) ...[
          Text(
            recovering
                ? 'The records changed after your request. Compare them again to confirm the original link.'
                : existing
                ? 'Check the name, date of birth and administrative sex before linking.'
                : 'This will create a separate patient record in openChart.',
          ),
          const SizedBox(height: 16),
          _Records(
            comparison,
            widget.patientId,
            recovering
                ? 'Original chart'
                : existing
                ? target.text.trim()
                : null,
          ),
          const SizedBox(height: 12),
          CheckboxListTile(
            contentPadding: EdgeInsets.zero,
            controlAffinity: ListTileControlAffinity.leading,
            value: checked,
            onChanged: busy
                ? null
                : (value) => setState(() => checked = value == true),
            title: Text(
              existing
                  ? 'I compared both records and confirm the same patient.'
                  : 'I verified that a new record is needed.',
            ),
          ),
          const SizedBox(height: 12),
          Wrap(
            spacing: 12,
            children: [
              FilledButton(
                onPressed: checked && !busy ? confirm : null,
                child: Text(existing ? 'Confirm link' : 'Create and link'),
              ),
              TextButton(
                onPressed: busy
                    ? null
                    : () => setState(() => reset(recovery: recovering)),
                child: const Text('Cancel'),
              ),
            ],
          ),
        ],
        if (outcome == null && (comparison == null || error != null))
          TextButton(
            onPressed: busy ? null : checkLatest,
            child: const Text('Check latest request'),
          ),
        if (canRetry)
          OutlinedButton(
            onPressed: busy ? null : confirm,
            child: const Text('Retry original request'),
          ),
        if (busy) const LinearProgressIndicator(),
        if (error != null)
          Padding(
            padding: const EdgeInsets.only(top: 12),
            child: Semantics(
              liveRegion: true,
              child: Text(
                error!,
                style: TextStyle(color: theme.colorScheme.error),
              ),
            ),
          ),
      ],
    );
  }
}

class _Records extends StatelessWidget {
  const _Records(this.view, this.patient, this.target);
  final Record view;
  final String patient;
  final String? target;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final practice = view['practice'] as Record;
    final chart = view['ehr'] as Record?;
    Widget pair(String first, String? second, {bool bold = false}) {
      final style = bold
          ? theme.textTheme.titleSmall?.copyWith(fontWeight: FontWeight.bold)
          : theme.textTheme.bodyMedium;
      return Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Expanded(child: Text(first, style: style)),
          if (chart != null) ...[
            const SizedBox(width: 12),
            Expanded(child: Text(second ?? 'Missing', style: style)),
          ],
        ],
      );
    }

    return DecoratedBox(
      decoration: BoxDecoration(
        color: theme.colorScheme.surfaceContainerLow,
        borderRadius: BorderRadius.circular(12),
        border: Border.all(color: theme.colorScheme.outlineVariant),
      ),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            pair('openPractice', 'openChart', bold: true),
            pair(patient, target),
            const Divider(height: 24),
            for (final field in const {
              'name': 'Legal name',
              'birth_date': 'Date of birth',
              'administrative_sex': 'Administrative sex',
            }.entries) ...[
              Text(
                field.value,
                style: theme.textTheme.labelMedium?.copyWith(
                  color: theme.colorScheme.primary,
                ),
              ),
              pair(practice[field.key], chart?[field.key]),
              const SizedBox(height: 10),
            ],
            Text(
              'openChart site · ${view['ehr_issuer']}',
              style: theme.textTheme.bodySmall,
            ),
          ],
        ),
      ),
    );
  }
}
