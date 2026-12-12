import 'package:material_ui/material_ui.dart';

import '../registry_api.dart';
import 'identity_label.dart';

const _reasons = {
  'source_value_verified': 'Current value verified',
  'insufficient_evidence': 'Insufficient evidence',
  'not_an_administrative_field': 'Outside registry scope',
  'superseded_by_later_change': 'Record already corrected',
};

String _age(int seconds) {
  if (seconds < 60) return 'Received just now';
  if (seconds < 3600) return 'Received ${seconds ~/ 60} min ago';
  return 'Received ${seconds ~/ 3600} h ago';
}

String _value(Record values, String field) {
  if (!values.containsKey(field)) return 'No value provided';
  return field == 'legal_name' ? patientName(values) : values[field] as String;
}

class EhrCorrection extends StatelessWidget {
  final Record item;
  final bool enabled;
  final ValueChanged<Record> onDecide;

  const EhrCorrection({
    super.key,
    required this.item,
    required this.enabled,
    required this.onDecide,
  });

  Future<void> _review(BuildContext context, bool accept) async {
    String? reason;
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => StatefulBuilder(
        builder: (context, update) => AlertDialog(
          scrollable: true,
          title: Text(
            accept ? 'Apply this correction?' : 'Decline this correction?',
          ),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              if (accept) ...[
                const Text(
                  'This updates the patient record and queues the changes for linked EHRs.',
                ),
                const SizedBox(height: 12),
                ..._comparison(context),
              ] else ...[
                const Text(
                  'The record will stay unchanged. The EHR will receive your reason.',
                ),
                const SizedBox(height: 16),
                DropdownButtonFormField<String>(
                  isExpanded: true,
                  initialValue: reason,
                  decoration: const InputDecoration(
                    labelText: 'Reason for declining',
                  ),
                  items: [
                    for (final entry in _reasons.entries)
                      DropdownMenuItem(
                        value: entry.key,
                        child: Text(
                          entry.value,
                          overflow: TextOverflow.ellipsis,
                        ),
                      ),
                  ],
                  onChanged: (value) => update(() => reason = value),
                ),
              ],
            ],
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(context, false),
              child: const Text('Cancel'),
            ),
            FilledButton(
              onPressed: accept || reason != null
                  ? () => Navigator.pop(context, true)
                  : null,
              child: Text(accept ? 'Confirm update' : 'Confirm decline'),
            ),
          ],
        ),
      ),
    );
    if (confirmed != true || !context.mounted) return;
    onDecide({
      'work_id': item['work_id'],
      'comparison': item['comparison'],
      'outcome': accept ? 'applied' : 'declined',
      if (!accept) 'decline_reason': reason,
    });
  }

  List<Widget> _comparison(BuildContext context) {
    final theme = Theme.of(context);
    return [
      for (final field in (item['fields'] as List).cast<String>()) ...[
        Text(
          field == 'legal_name' ? 'Legal name' : 'Date of birth',
          style: theme.textTheme.labelLarge,
        ),
        const SizedBox(height: 4),
        Text('Current · ${_value(item['current'] as Record, field)}'),
        Text(
          'Requested · ${_value(item['proposed'] as Record, field)}',
          style: TextStyle(
            color: theme.colorScheme.primary,
            fontWeight: FontWeight.w600,
          ),
        ),
        const SizedBox(height: 12),
      ],
    ];
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final source = item['source'] == 'intake_submission'
        ? 'Patient intake'
        : 'EHR staff';
    final age = _age(item['age_seconds'] as int);
    final active =
        item['link_state'] == 'active' && item['comparison'] is String;
    return Card.outlined(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text('Correction request', style: theme.textTheme.titleMedium),
            Text("$source · ${item['ehr_issuer']}"),
            Text(
              item['overdue'] == true ? 'Overdue · $age' : age,
              style: TextStyle(
                color: item['overdue'] == true
                    ? theme.colorScheme.error
                    : theme.colorScheme.onSurfaceVariant,
              ),
            ),
            const Divider(height: 24),
            if (!active)
              const Text(
                'Waiting for identity review. You can decide after the link is confirmed.',
              )
            else ...[
              ..._comparison(context),
              Wrap(
                spacing: 8,
                runSpacing: 8,
                children: [
                  if (item['can_apply'] == true)
                    FilledButton(
                      onPressed: enabled ? () => _review(context, true) : null,
                      child: const Text('Apply correction'),
                    ),
                  TextButton(
                    onPressed: enabled ? () => _review(context, false) : null,
                    child: const Text('Decline'),
                  ),
                ],
              ),
            ],
          ],
        ),
      ),
    );
  }
}
