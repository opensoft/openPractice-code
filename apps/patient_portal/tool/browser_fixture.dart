import 'dart:js_interop';
import 'dart:typed_data';

import 'package:material_ui/material_ui.dart';
import 'package:patient_portal/browser_actions.dart';
import 'package:patient_portal/healthlinc.dart';
import 'package:patient_portal/visit_help.dart';
import 'package:web/web.dart' as web;

Future<Uint8List> _loadFixtureCalendar() async {
  final headers = web.Headers()..set('X-Portal-Fixture', 'confirmed');
  final request = web.RequestInit(
    method: 'POST',
    headers: headers,
    cache: 'no-store',
  );
  final response = await web.window.fetch('/calendar'.toJS, request).toDart;
  if (!response.ok)
    throw StateError('Synthetic calendar could not be downloaded.');
  final bytes = await response.arrayBuffer().toDart;
  return bytes.toDart.asUint8List();
}

void main() {
  WidgetsFlutterBinding.ensureInitialized().ensureSemantics();
  final parameters = Uri.base.queryParameters;
  final available = parameters['visit'] != 'unavailable';
  final healthlinc = parameters['healthlinc'] == 'unavailable'
      ? null
      : 'https://healthlinc.example.test/app';
  runApp(
    MaterialApp(
      title: 'Patient portal fixture',
      home: Scaffold(
        appBar: AppBar(title: const Text('Your visit')),
        body: SingleChildScrollView(
          padding: const EdgeInsets.all(24),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              VisitHelp(
                schedulingPhone: parameters['scheduling'] == 'unavailable'
                    ? ''
                    : '+13035550120',
                billingPhone: '+13035550121',
                callPractice: callPractice,
                download: available
                    ? (load: _loadFixtureCalendar, save: saveCalendarAttachment)
                    : null,
              ),
              const SizedBox(height: 24),
              HealthLincLink(
                destination: healthlinc,
                navigate: openHealthLincWebLink,
              ),
            ],
          ),
        ),
      ),
    ),
  );
}
