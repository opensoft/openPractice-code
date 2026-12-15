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
  final lines = const LineSplitter().convert(utf8.decode(bytes));
  final start = lines.indexOf('BEGIN:VEVENT');
  final end = lines.indexOf('END:VEVENT');
  if (start <= 0 ||
      end <= start ||
      lines.first != 'BEGIN:VCALENDAR' ||
      lines.last != 'END:VCALENDAR' ||
      lines.lastIndexOf('BEGIN:VEVENT') != start ||
      lines.lastIndexOf('END:VEVENT') != end) {
    throw const FormatException('Incomplete appointment calendar.');
  }
  final event = lines.getRange(start + 1, end);
  if (!event.contains('SUMMARY:Appointment') ||
      !event.any(RegExp(r'^DTSTART:[0-9]{8}T[0-9]{6}Z$').hasMatch)) {
    throw const FormatException('Incomplete appointment calendar.');
  }
  return bytes;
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
