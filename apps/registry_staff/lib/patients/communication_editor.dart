import '../registry_api.dart';
import 'record_editor.dart';

const instructionRestrictions = {
  'no_home_mail': 'No home mail',
  'no_voicemail': 'No voicemail',
  'no_text_messages': 'No text messages',
  'no_email': 'No email',
  'alternate_channel_only': 'Use only authorized alternate channels',
};

const deliveryChannels = {
  'postal_mail': 'Postal mail',
  'voice_call': 'Voice call',
  'voicemail': 'Voicemail',
  'text_message': 'Text message',
  'email': 'Email',
};

const deliveryRoles = {'patient': 'Patient', 'guarantor': 'Guarantor'};

const communicationFields = [
  FieldSpec('effective_on', 'Instruction effective date (YYYY-MM-DD)'),
  FieldSpec('effective_through', 'Instruction end date (optional YYYY-MM-DD)'),
  FieldSpec('source_ref', 'Instruction source reference'),
  FieldSpec('no_home_mail', 'No home mail', toggle: true),
  FieldSpec('no_voicemail', 'No voicemail', toggle: true),
  FieldSpec('no_text_messages', 'No text messages', toggle: true),
  FieldSpec('no_email', 'No email', toggle: true),
  FieldSpec(
    'alternate_channel_only',
    'Use only authorized alternate channels',
    toggle: true,
  ),
  FieldSpec('email', 'Authorized alternate email (optional)'),
  FieldSpec('phone', 'Authorized alternate phone (optional)'),
  FieldSpec(
    'lines',
    'Authorized alternate mailing address (one line per row)',
    multiline: true,
  ),
  FieldSpec('city', 'Alternate mailing city'),
  FieldSpec('region', 'Alternate mailing region (optional)'),
  FieldSpec('postal_code', 'Alternate mailing postal code (optional)'),
  FieldSpec('country', 'Alternate mailing country (two letters)'),
  FieldSpec(
    'except_role',
    'Role with an authorized exception',
    options: {'none': 'None', ...deliveryRoles},
  ),
  FieldSpec('except_from', 'Exception starts (YYYY-MM-DD)'),
  FieldSpec('except_through', 'Exception ends (YYYY-MM-DD)'),
];

bool showCommunicationField(FieldSpec field, Record input) {
  if (field.key == 'except_from' || field.key == 'except_through') {
    return deliveryRoles.containsKey(input['except_role']);
  }
  return true;
}

Record communicationDraft(Record? fact, String day) {
  final values = fact?['values'] as Record? ?? {};
  final alternates = values['alternate_channels'] as Record? ?? {};
  final postal = alternates['postal_address'] as Record? ?? {};
  final exception = values['role_exception'] as Record? ?? {};
  final selected = (values['restrictions'] as List?) ?? [];
  return {
    'effective_on': day,
    'effective_through': fact?['effective_through'],
    'source_ref': values['source_ref'],
    for (final restriction in instructionRestrictions.keys)
      restriction: selected.contains(restriction),
    'email': (alternates['email'] as Record?)?['address'],
    'phone': (alternates['phone'] as Record?)?['number'],
    'lines': (postal['lines'] as List?)?.join('\n'),
    'city': postal['city'],
    'country': postal['country'],
    'region': postal['region'],
    'postal_code': postal['postal_code'],
    'except_role': exception['role'] ?? 'none',
    'except_from': exception['effective_on'],
    'except_through': exception['effective_through'],
  };
}

String? invalidCommunication(Record input) {
  final start = input['effective_on'];
  final end = input['effective_through'];
  if (!validRecordDate(start) ||
      (end != null &&
          (!validRecordDate(end) ||
              (end as String).compareTo(start as String) < 0))) {
    return 'Enter a valid instruction period.';
  }
  if (input['source_ref'] == null)
    return 'Enter the person’s instruction reference.';
  if (!instructionRestrictions.keys.any((key) => input[key] == true)) {
    return 'Select at least one restriction.';
  }
  const postal = ['lines', 'city', 'country', 'region', 'postal_code'];
  if (postal.any((key) => input[key] != null) &&
      (input['lines'] == null ||
          input['city'] == null ||
          !RegExp(
            r'^[A-Za-z]{2}$',
          ).hasMatch((input['country'] as String?) ?? ''))) {
    return 'Enter the alternate mailing address, city and two-letter country.';
  }
  if (deliveryRoles.containsKey(input['except_role'])) {
    final from = input['except_from'];
    final through = input['except_through'];
    if (!validRecordDate(from) ||
        !validRecordDate(through) ||
        (through as String).compareTo(from as String) < 0) {
      return 'Enter the start and end dates of the authorized role exception.';
    }
  }
  return null;
}

Record communicationValues(Record input) => {
  'restrictions': [
    for (final key in instructionRestrictions.keys)
      if (input[key] == true) key,
  ],
  'source_ref': input['source_ref'],
  'alternate_channels': {
    if (input['email'] != null) 'email': {'address': input['email']},
    if (input['phone'] != null)
      'phone': {'use': 'other', 'number': input['phone'], 'preferred': false},
    if (input['lines'] case final String lines)
      'postal_address': {
        'use': 'mailing',
        'lines': lines
            .split('\n')
            .map((line) => line.trim())
            .where((line) => line.isNotEmpty)
            .toList(),
        'city': input['city'],
        'country': (input['country'] as String).toUpperCase(),
        'preferred': false,
        for (final key in ['region', 'postal_code'])
          if (input[key] != null) key: input[key],
      },
  },
  if (deliveryRoles.containsKey(input['except_role']))
    'role_exception': {
      'role': input['except_role'],
      'effective_on': input['except_from'],
      'effective_through': input['except_through'],
    },
};
