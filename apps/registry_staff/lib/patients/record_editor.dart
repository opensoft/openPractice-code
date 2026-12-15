import 'package:material_ui/material_ui.dart';

import '../registry_api.dart';

class FieldSpec {
  const FieldSpec(
    this.key,
    this.label, {
    this.options = const {},
    this.toggle = false,
    this.multiline = false,
  });

  final String key;
  final String label;
  final Map<String, String> options;
  final bool toggle;
  final bool multiline;
}

class RecordEditor extends StatefulWidget {
  const RecordEditor({
    required this.fields,
    required this.initial,
    required this.saveLabel,
    required this.save,
    required this.cancel,
    this.visible,
    super.key,
  });

  final List<FieldSpec> fields;
  final Record initial;
  final String saveLabel;
  final String? Function(Record) save;
  final VoidCallback cancel;
  final bool Function(FieldSpec, Record)? visible;

  @override
  State<RecordEditor> createState() => _RecordEditorState();
}

class _RecordEditorState extends State<RecordEditor> {
  late final Record values = {...widget.initial};
  late final Map<String, TextEditingController> text = {
    for (final field in widget.fields)
      if (field.options.isEmpty && !field.toggle)
        field.key: TextEditingController(text: values[field.key] as String?),
  };
  String? validation;

  @override
  void dispose() {
    for (final controller in text.values) {
      controller.dispose();
    }
    super.dispose();
  }

  Widget _field(FieldSpec field) {
    final decoration = InputDecoration(
      labelText: field.label,
      border: const OutlineInputBorder(),
    );
    if (field.options.isNotEmpty) {
      return DropdownButtonFormField<String>(
        isExpanded: true,
        initialValue: values[field.key] as String?,
        decoration: decoration,
        items: [
          for (final item in field.options.entries)
            DropdownMenuItem(value: item.key, child: Text(item.value)),
        ],
        onChanged: (value) => setState(() => values[field.key] = value),
      );
    }
    if (field.toggle) {
      return CheckboxListTile(
        title: Text(field.label),
        value: values[field.key] == true,
        onChanged: (value) => setState(() => values[field.key] = value == true),
        controlAffinity: ListTileControlAffinity.leading,
      );
    }
    return TextField(
      autofillHints: null,
      decoration: decoration,
      controller: text[field.key],
      maxLines: field.multiline ? 4 : 1,
      autocorrect: false,
      enableSuggestions: false,
      enableIMEPersonalizedLearning: false,
    );
  }

  void _submit() {
    FocusScope.of(context).unfocus();
    for (final field in text.entries) {
      final value = field.value.text.trim();
      values[field.key] = value.isEmpty ? null : value;
    }
    setState(() => validation = widget.save({...values}));
  }

  @override
  Widget build(BuildContext context) => Column(
    crossAxisAlignment: CrossAxisAlignment.stretch,
    children: [
      for (final field in widget.fields)
        if (widget.visible?.call(field, values) ?? true)
          Padding(
            padding: const EdgeInsets.only(bottom: 12),
            child: _field(field),
          ),
      if (validation != null) Text(validation!),
      Wrap(
        spacing: 12,
        children: [
          FilledButton(onPressed: _submit, child: Text(widget.saveLabel)),
          TextButton(
            onPressed: widget.cancel,
            child: const Text('Cancel edit'),
          ),
        ],
      ),
    ],
  );
}

const demographicLabels = {
  'preferred_name': 'Preferred name',
  'preferred_language': 'Preferred language (BCP 47 tag)',
  'gender_identity': 'Patient-reported gender identity',
  'pronouns': 'Patient-reported pronouns',
};

const demographicFields = [
  FieldSpec(
    'name_format',
    'Legal name format',
    options: {
      'structured': 'Given and family names',
      'single': 'Single legal name',
    },
  ),
  FieldSpec('single', 'Single legal name'),
  FieldSpec('given', 'Legal given names (one per line)', multiline: true),
  FieldSpec('family', 'Legal family name'),
  FieldSpec('suffix', 'Legal name suffix'),
  FieldSpec('birth_date', 'Date of birth (YYYY-MM-DD)'),
  FieldSpec(
    'reason_code',
    'Date of birth correction reason',
    options: {
      'verified_correction': 'Verified correction',
      'recorded_in_error': 'Recorded in error',
      'patient_reported': 'Patient reported',
    },
  ),
  FieldSpec(
    'administrative_sex',
    'Administrative sex',
    options: {
      'female': 'Female',
      'male': 'Male',
      'other': 'Other',
      'unknown': 'Unknown',
    },
  ),
  FieldSpec('preferred_name', 'Preferred name'),
  FieldSpec('preferred_language', 'Preferred language (BCP 47 tag)'),
  FieldSpec('gender_identity', 'Patient-reported gender identity'),
  FieldSpec('pronouns', 'Patient-reported pronouns'),
];

Record demographicValues(Record patient) {
  final name = patient['legal_name'] as Record;
  return {
    'name_format': name.containsKey('single') ? 'single' : 'structured',
    'single': name['single'],
    'given': (name['given'] as List?)?.join('\n'),
    'family': name['family'],
    'suffix': name['suffix'],
    'birth_date': patient['birth_date'],
    'administrative_sex': patient['administrative_sex'],
    for (final key in demographicLabels.keys) key: patient[key],
  };
}

bool demographicFieldVisible(FieldSpec field, Record values) =>
    switch (field.key) {
      'single' => values['name_format'] == 'single',
      'given' || 'family' || 'suffix' => values['name_format'] == 'structured',
      _ => true,
    };

List<String> lines(Object? raw) => (raw as String? ?? '')
    .split('\n')
    .map((part) => part.trim())
    .where((part) => part.isNotEmpty)
    .toList();

bool validRecordDate(Object? raw) {
  if (raw is! String) return false;
  final parsed = DateTime.tryParse(raw);
  return parsed != null &&
      parsed.year >= 1000 &&
      parsed.toIso8601String().split('T').first == raw;
}

const contactLabels = {
  'phone': 'phone',
  'email': 'email',
  'postal_address': 'postal address',
};

const contactGroups = {
  'phone': 'phones',
  'email': 'emails',
  'postal_address': 'postal_addresses',
};

const contactFields = {
  'phone': [
    FieldSpec(
      'use',
      'Phone use',
      options: {
        'home': 'Home',
        'work': 'Work',
        'mobile': 'Mobile',
        'other': 'Other',
      },
    ),
    FieldSpec('number', 'Phone number'),
    FieldSpec('preferred', 'Preferred phone', toggle: true),
  ],
  'email': [FieldSpec('address', 'Email address')],
  'postal_address': [
    FieldSpec(
      'use',
      'Address use',
      options: {
        'home': 'Home',
        'mailing': 'Mailing',
        'work': 'Work',
        'other': 'Other',
      },
    ),
    FieldSpec('lines', 'Street address (one line per row)', multiline: true),
    FieldSpec('city', 'City'),
    FieldSpec('region', 'State or region'),
    FieldSpec('postal_code', 'Postal code'),
    FieldSpec('country', 'Country (two-letter code)'),
    FieldSpec('preferred', 'Preferred address', toggle: true),
  ],
};

const effectiveFrom = FieldSpec('effective_on', 'Effective from (YYYY-MM-DD)');
const effectiveThrough = FieldSpec(
  'effective_through',
  'Effective through (optional YYYY-MM-DD)',
);
