import '../registry_api.dart';

String patientName(Record patient) {
  final name = patient['legal_name'] as Record;
  return name['single'] as String? ??
      [
        ...(name['given'] as List),
        name['family'],
        if (name['suffix'] != null) name['suffix'],
      ].join(' ');
}
