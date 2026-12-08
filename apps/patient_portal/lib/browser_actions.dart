import 'dart:async';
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
