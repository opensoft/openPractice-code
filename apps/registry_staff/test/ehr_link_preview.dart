// Test target only. The browser test intercepts every request locally.
import 'package:flutter/semantics.dart';
import 'package:http/browser_client.dart';
import 'package:material_ui/material_ui.dart';
import 'package:registry_staff/patients/ehr_link.dart';
import 'package:registry_staff/patients/record.dart';
import 'package:registry_staff/registry_api.dart';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  SemanticsBinding.instance.ensureSemantics();
  runApp(
    MaterialApp(
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(seedColor: const Color(0xff13403e)),
      ),
      home: Uri.base.queryParameters['scenario'] == 'delivery'
          ? PatientRecord(
              api: RegistryApi(BrowserClient(), 'synthetic-only'),
              practiceId: 'practice',
              patientId: 'patient-1',
              onAccessLost: () {},
              onPatientChanged: (_) {},
            )
          : Scaffold(
              appBar: AppBar(
                title: const Text('Patient Registry · Synthetic QA'),
              ),
              body: SingleChildScrollView(
                padding: const EdgeInsets.all(20),
                child: Center(
                  child: ConstrainedBox(
                    constraints: const BoxConstraints(maxWidth: 620),
                    child: EhrLink(
                      api: RegistryApi(BrowserClient(), 'synthetic-only'),
                      patientId: 'patient-1',
                    ),
                  ),
                ),
              ),
            ),
    ),
  );
}
