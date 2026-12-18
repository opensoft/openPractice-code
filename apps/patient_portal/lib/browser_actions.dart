import 'dart:async';
import 'dart:convert';
import 'dart:js_interop';
import 'dart:typed_data';

import 'package:web/web.dart' as web;

void callPractice(Uri destination) =>
    web.window.location.assign(destination.toString());

void openHealthLincWebLink(Uri destination) {
  web.HTMLAnchorElement()
    ..href = destination.toString()
    ..target = '_blank'
    ..rel = 'noopener noreferrer'
    ..click();
}

/// Accept only a complete appointment response before offering a download.
/// The portal renderer owns the event fields and their authorization.
Future<Uint8List> readCalendarAttachment(web.Response response) async {
  final type = response.headers
      .get('content-type')
      ?.split(';')
      .first
      .trim()
      .toLowerCase();
  if (response.status != 200 || type != 'text/calendar') {
    throw StateError('Calendar download unavailable.');
  }
  final buffer = await response.arrayBuffer().toDart;
  final bytes = buffer.toDart.asUint8List();
  _checkAppointment(utf8.decode(bytes));
  return bytes;
}

// This accepts only the portal renderer’s single, neutral appointment format.
// The scheduler and server retain responsibility for scope and local time.
void _checkAppointment(String text) {
  // Validate the physical lines before unfolding continuation lines.
  if (!text.endsWith('\r\n') ||
      text.replaceAll('\r\n', '').contains(RegExp(r'[\r\n]'))) {
    throw const FormatException('Truncated appointment calendar.');
  }
  final lines = text.replaceAll('\r\n ', '').split('\r\n')..removeLast();
  if (lines.length < 11 ||
      lines[0] != 'BEGIN:VCALENDAR' ||
      lines[1] != 'VERSION:2.0' ||
      lines[2] != 'PRODID:-//openPractice//Patient Portal//EN' ||
      lines[3] != 'BEGIN:VEVENT' ||
      lines[lines.length - 2] != 'END:VEVENT' ||
      lines.last != 'END:VCALENDAR') {
    throw const FormatException('Incomplete appointment calendar.');
  }

  final fields = <String, String>{};
  const allowed = {
    'UID',
    'DTSTAMP',
    'DTSTART',
    'DTEND',
    'SUMMARY',
    'DESCRIPTION',
    'LOCATION',
  };
  for (final line in lines.getRange(4, lines.length - 2)) {
    final colon = line.indexOf(':');
    final key = colon < 0 ? '' : line.substring(0, colon);
    if (!allowed.contains(key) || fields.containsKey(key)) {
      throw const FormatException('Unexpected appointment field.');
    }
    fields[key] = line.substring(colon + 1);
  }

  final uid = RegExp(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',
  );
  final description = RegExp(
    r'^Appointment time (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) '
    r'\(([a-zA-Z_][a-zA-Z0-9_+-]*(?:/[a-zA-Z0-9_+-]+)*)\)$',
  ).firstMatch(fields['DESCRIPTION'] ?? '');
  if (fields['SUMMARY'] != 'Appointment' ||
      !uid.hasMatch(fields['UID'] ?? '') ||
      description == null) {
    throw const FormatException('Incomplete appointment details.');
  }
  final start = _calendarTime(fields['DTSTART']);
  if (_displayTime(start, description[2]!) != description[1]) {
    throw const FormatException('Inconsistent appointment time.');
  }
  final location = fields['LOCATION'];
  if (location != null) _checkLocation(location);

  _calendarTime(fields['DTSTAMP']);
  if (fields.containsKey('DTEND') &&
      !_calendarTime(fields['DTEND']).isAfter(start)) {
    throw const FormatException('Invalid appointment end.');
  }
}

@JS('Intl.DateTimeFormat')
extension type _Clock._(JSObject _) implements JSObject {
  external _Clock(String locale, JSObject options);
  external JSArray<_Part> formatToParts(double milliseconds);
}

extension type _Part._(JSObject _) implements JSObject {
  external String get type;
  external String get value;
}

// Start from the UTC instant so either occurrence of a repeated local time
// works. The browser rejects unknown time zones instead of using device time.
String _displayTime(DateTime start, String zone) {
  final clock = _Clock(
    'en-US',
    <String, String>{
          'timeZone': zone,
          'year': 'numeric',
          'month': '2-digit',
          'day': '2-digit',
          'hour': '2-digit',
          'minute': '2-digit',
          'hourCycle': 'h23',
        }.jsify()
        as JSObject,
  );
  final parts = clock.formatToParts(start.millisecondsSinceEpoch.toDouble());
  final p = {for (final part in parts.toDart) part.type: part.value};
  return '${p['year']}-${p['month']}-${p['day']} ${p['hour']}:${p['minute']}';
}

void _checkLocation(String encoded) {
  // Unescape only punctuation emitted by the renderer. A calendar line break
  // is never part of a public site label.
  if (!RegExp(r'^(?:[^\\;,]|\\[\\;,])+$').hasMatch(encoded)) {
    throw const FormatException('Invalid calendar text.');
  }
  final location = encoded.replaceAllMapped(
    RegExp(r'\\([\\;,])'),
    (match) => match[1]!,
  );
  final linkOrControl = RegExp(
    r'[\x00-\x1f\x7f@]|://|www\.|^\s*(?:[/\\?]|\.{1,2}[/\\]|[a-z][a-z0-9+.-]*:\S)',
    caseSensitive: false,
  );
  if (location.trim().isEmpty || linkOrControl.hasMatch(location)) {
    throw const FormatException('Invalid appointment location.');
  }
}

DateTime _calendarTime(String? value) {
  if (value == null || !RegExp(r'^\d{8}T\d{6}Z$').hasMatch(value)) {
    throw const FormatException('Missing calendar timestamp.');
  }
  final time = DateTime.parse(value);
  // DateTime.parse normalizes out-of-range components such as February 30.
  final canonical = time.toIso8601String().replaceAll(RegExp('[-:]'), '');
  if (canonical != '${value.substring(0, 15)}.000Z') {
    throw const FormatException('Invalid calendar timestamp.');
  }
  return time;
}

void saveCalendarAttachment(Uint8List content) {
  final file = web.Blob(
    <JSAny>[content.toJS].toJS,
    web.BlobPropertyBag(type: 'text/calendar;charset=utf-8'),
  );
  final url = web.URL.createObjectURL(file);
  web.HTMLAnchorElement()
    ..href = url
    ..download = 'appointment.ics'
    ..click();
  Timer(const Duration(seconds: 1), () => web.URL.revokeObjectURL(url));
}
