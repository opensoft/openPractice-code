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

  @override
  void didUpdateWidget(EhrLink oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.patientId != oldWidget.patientId ||
        widget.api != oldWidget.api) {
      reset();
      target.clear();
    }
  }

  @override
  void dispose() {
    target.dispose();
    super.dispose();
  }

  void reset() {
    generation++;
    view = null;
    error = null;
    outcome = null;
    checked = false;
    busy = false;
  }

  Future<void> submit({bool create = false}) async {
    if (busy || outcome != null) return;
    final comparison = view;
    final confirming = comparison != null;
    if (confirming && !checked) return;
    final id = target.text.trim();
    if (!confirming && !create && id.isEmpty) {
      setState(() => error = 'Enter the patient ID from openChart.');
      return;
    }
    final attempt = ++generation;
    setState(() {
      busy = true;
      error = null;
    });
    try {
      final result = await widget.api.call(
        confirming ? 'confirm_ehr_link' : 'preview_ehr_link',
        confirming
            ? {'comparison': comparison['comparison'], 'confirmed': true}
            : {
                'mode': create ? 'create_new' : 'link_existing',
                'patient_id': widget.patientId,
                if (!create) 'ehr_patient_id': id,
              },
      );
      if (!mounted || generation != attempt) return;
      setState(() {
        reset();
        if (confirming) {
          target.clear();
          outcome = switch (result['status']) {
            'active' => 'Patient linked',
            'identity_review' => 'Identity review required',
            'refused' => 'Link refused',
            _ => 'Check the link status before retrying',
          };
        } else {
          view = result;
        }
      });
    } on RegistryFailure catch (failure) {
      if (!mounted || generation != attempt) return;
      setState(() {
        busy = false;
        if (failure.accessLost) {
          reset();
          target.clear();
          outcome = failure.message;
        } else if (failure.code == 'refresh_search' ||
            failure.code == 'not_found') {
          reset();
          error =
              'The comparison is no longer available. Check the ID and compare again.';
        } else {
          // Keep the same ticket on an ambiguous delivery. A retry must never
          // mint a second link or create a second clinical patient.
          error = failure.message;
        }
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final comparison = view;
    final existing = comparison?['mode'] == 'link_existing';
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Text(
          outcome ??
              (comparison == null
                  ? 'Link a patient'
                  : existing
                  ? 'Compare records'
                  : 'Create a clinical record'),
          style: theme.textTheme.headlineSmall?.copyWith(
            fontWeight: FontWeight.w700,
          ),
        ),
        const SizedBox(height: 12),
        if (outcome == null && comparison == null) ...[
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
            onSubmitted: (_) => submit(),
          ),
          const SizedBox(height: 20),
          FilledButton(
            onPressed: busy ? null : () => submit(),
            child: const Text('Compare records'),
          ),
          TextButton(
            onPressed: busy ? null : () => submit(create: true),
            child: const Text('Create a new openChart patient'),
          ),
        ] else if (comparison != null) ...[
          Text(
            existing
                ? 'Check the name, date of birth and administrative sex before linking.'
                : 'This will create a separate patient record in openChart.',
          ),
          const SizedBox(height: 16),
          _Records(
            comparison,
            widget.patientId,
            existing ? target.text.trim() : null,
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
                onPressed: checked && !busy ? () => submit() : null,
                child: Text(existing ? 'Confirm link' : 'Create and link'),
              ),
              TextButton(
                onPressed: busy ? null : () => setState(reset),
                child: const Text('Cancel'),
              ),
            ],
          ),
        ],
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
