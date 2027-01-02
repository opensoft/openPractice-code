import 'dart:convert';
import 'dart:js_interop';

import 'package:material_ui/material_ui.dart';
import 'package:web/web.dart' as web;

import 'portal.dart';

const installed = bool.fromEnvironment('OPENPRACTICE_FRAPPE');
String? csrf;

Future<PortalPage> fetchPage(PortalCommand? command, List<String> refs) async {
  final headers = web.Headers()..set('Accept', 'application/json');
  final request = web.RequestInit(
    headers: headers,
    cache: 'no-store',
    credentials: 'same-origin',
  );
  if (installed && (command?.key == 'login' || command?.key == 'register')) {
    final fragment = command!.key == 'register' ? '#signup' : '';
    web.window.location.assign('/login?redirect-to=%2Fflutter%2F$fragment');
    return Future<PortalPage>.delayed(
      const Duration(seconds: 10),
      () => throw StateError('Login unavailable.'),
    );
  }
  if (command != null) {
    request.method = 'POST';
    if (installed) {
      if (csrf == null || csrf!.isEmpty) throw StateError('Sign in again.');
      headers.set('X-Frappe-CSRF-Token', csrf!);
      headers.set('Idempotency-Key', command.key);
      headers.set('Content-Type', 'application/json');
      request.body = jsonEncode({'action': command.key, 'refs': refs}).toJS;
    } else {
      headers.set('Content-Type', 'application/x-www-form-urlencoded');
      request.body = Uri(
        queryParameters: <String, dynamic>{
          'action': command.key,
          if (refs.isNotEmpty) 'ref': refs,
        },
      ).query.toJS;
    }
  }
  final response = await web.window.fetch('/api/portal'.toJS, request).toDart;
  if (!response.ok) {
    throw StateError('Reload the portal to get the current choices.');
  }
  final text = (await response.text().toDart).toDart;
  final envelope = jsonDecode(text) as Json;
  final page = installed ? envelope['message'] as Json : envelope;
  if (installed) csrf = page['csrf'] as String?;
  return PortalPage.parse(page);
}

void main() {
  WidgetsFlutterBinding.ensureInitialized().ensureSemantics();
  runApp(const PortalApp(transport: fetchPage));
}
