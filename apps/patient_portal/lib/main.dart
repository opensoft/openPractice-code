import 'dart:convert';
import 'dart:js_interop';

import 'package:material_ui/material_ui.dart';
import 'package:web/web.dart' as web;

import 'portal.dart';

Future<PortalPage> fetchPage(PortalCommand? command, List<String> refs) async {
  final headers = web.Headers()..set('Accept', 'application/json');
  final request = web.RequestInit(headers: headers, cache: 'no-store');
  if (command != null) {
    headers.set('Content-Type', 'application/x-www-form-urlencoded');
    request.method = 'POST';
    request.body = Uri(
      queryParameters: <String, dynamic>{
        'action': command.key,
        if (refs.isNotEmpty) 'ref': refs,
      },
    ).query.toJS;
  }
  final response = await web.window.fetch('/api/portal'.toJS, request).toDart;
  if (!response.ok)
    throw StateError('Reload the portal to get the current choices.');
  final text = (await response.text().toDart).toDart;
  return PortalPage.parse(jsonDecode(text) as Map<String, dynamic>);
}

void main() {
  WidgetsFlutterBinding.ensureInitialized().ensureSemantics();
  runApp(const PortalApp(transport: fetchPage));
}
