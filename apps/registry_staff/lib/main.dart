import 'package:flutter/semantics.dart';
import 'package:material_ui/material_ui.dart';
import 'package:http/browser_client.dart';
import 'package:web/web.dart' as web;

import 'registry_api.dart';
import 'workspace.dart';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  SemanticsBinding.instance.ensureSemantics();
  final csrf =
      web.document
          .querySelector('meta[name="registry-csrf"]')
          ?.getAttribute('content') ??
      '';
  final api = RegistryApi(BrowserClient(), csrf);
  runApp(
    MaterialApp(
      title: 'Patient Registry',
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(seedColor: const Color(0xff13403e)),
      ),
      home: RegistryWorkspace(
        api: api,
        goHome: () => web.window.location.assign('/'),
        openBillingCase: (caseId) => web.window.location.assign(
          '/app/openpractice-billing-case/${Uri.encodeComponent(caseId)}',
        ),
      ),
    ),
  );
}
