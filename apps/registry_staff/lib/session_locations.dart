import 'package:material_ui/material_ui.dart';

import 'registry_api.dart';

const _agreements = {
  'unknown': 'Unknown',
  'no_contract': 'No agreement',
  'contracted': 'Agreement in place',
};

class SessionLocations extends StatefulWidget {
  const SessionLocations({
    required this.api,
    required this.scope,
    required this.officeLabel,
    required this.onAccessLost,
    super.key,
  });

  final RegistryApi api;
  final Record scope;
  final String officeLabel;
  final ValueChanged<RegistryFailure> onAccessLost;

  @override
  State<SessionLocations> createState() => _SessionLocationsState();
}

class _SessionLocationsState extends State<SessionLocations> {
  final _label = TextEditingController();
  final _address = TextEditingController();
  final _scroll = ScrollController();
  final _form = GlobalKey<FormState>();
  List<Record> _locations = [];
  Record? _editing;
  int _formVersion = 0;
  String _agreement = 'unknown';
  String? _error;
  bool _busy = false;
  bool _accessLost = false;

  @override
  void initState() {
    super.initState();
    _operate(_load);
  }

  @override
  void dispose() {
    _label.dispose();
    _address.dispose();
    _scroll.dispose();
    super.dispose();
  }

  Future<void> _operate(Future<void> Function() action) async {
    final notifyAccessLost = widget.onAccessLost;
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      await action();
    } on RegistryFailure catch (failure) {
      if (failure.accessLost) notifyAccessLost(failure);
      if (!mounted) return;
      setState(() {
        _error = failure.message;
        if (failure.accessLost) {
          _accessLost = true;
          _locations = [];
          _edit(null);
        }
      });
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _load() async {
    final response = await widget.api.call('list_alf_locations', widget.scope);
    if (mounted) {
      setState(() {
        _locations = (response['locations'] as List).cast<Record>();
        _edit(null);
      });
    }
  }

  void _edit(Record? location) {
    _formVersion++;
    _editing = location;
    _label.text = location?['label'] as String? ?? '';
    _address.text = location?['address'] as String? ?? '';
    _agreement = location?['contract_status'] as String? ?? 'unknown';
  }

  void _save() {
    if (!_form.currentState!.validate()) return;
    final editing = _editing;
    _operate(() async {
      if (editing == null) {
        await widget.api.call('register_alf_location', {
          ...widget.scope,
          'label': _label.text.trim(),
          'address': _address.text.trim(),
          'contract_status': _agreement,
        });
      } else {
        await widget.api.call('set_alf_agreement', {
          ...widget.scope,
          'location_id': editing['location_id'],
          'expected_revision': editing['revision'],
          'contract_status': _agreement,
        });
      }
      if (mounted) await _load();
    });
  }

  Widget _field(String label, TextEditingController controller) =>
      TextFormField(
        controller: controller,
        enabled: !_busy,
        maxLength: 140,
        decoration: InputDecoration(
          labelText: label,
          border: const OutlineInputBorder(),
        ),
        validator: (value) =>
            value == null || value.trim().isEmpty ? 'Required' : null,
      );

  @override
  Widget build(BuildContext context) {
    final editing = _editing;
    return Scaffold(
      appBar: AppBar(
        leading: BackButton(onPressed: () => Navigator.of(context).pop()),
        title: const Text('Assisted living facilities'),
      ),
      body: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 680),
          child: ListView(
            controller: _scroll,
            padding: const EdgeInsets.all(24),
            children: [
              if (_busy)
                const LinearProgressIndicator(semanticsLabel: 'Working'),
              if (_error != null)
                Semantics(
                  liveRegion: true,
                  child: Text(
                    _error!,
                    style: TextStyle(
                      color: Theme.of(context).colorScheme.error,
                    ),
                  ),
                ),
              if (!_accessLost) ...[
                Text(widget.officeLabel),
                const SizedBox(height: 16),
                Form(
                  key: _form,
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      if (editing == null) ...[
                        _field('Facility name', _label),
                        const SizedBox(height: 8),
                        _field('Facility address', _address),
                      ] else
                        ListTile(
                          contentPadding: EdgeInsets.zero,
                          title: Text(editing['label'] as String),
                          subtitle: Text(editing['address'] as String),
                        ),
                      DropdownButtonFormField<String>(
                        key: ValueKey(_formVersion),
                        initialValue: _agreement,
                        decoration: const InputDecoration(
                          labelText: 'Practice agreement',
                          border: OutlineInputBorder(),
                        ),
                        items: [
                          for (final item in _agreements.entries)
                            DropdownMenuItem(
                              value: item.key,
                              child: Text(item.value),
                            ),
                        ],
                        onChanged: _busy
                            ? null
                            : (value) => setState(() => _agreement = value!),
                      ),
                      const SizedBox(height: 12),
                      Wrap(
                        spacing: 12,
                        children: [
                          FilledButton(
                            onPressed: _busy ? null : _save,
                            child: Text(
                              editing == null
                                  ? 'Register ALF'
                                  : 'Save agreement',
                            ),
                          ),
                          if (editing != null)
                            TextButton(
                              onPressed: _busy
                                  ? null
                                  : () => setState(() => _edit(null)),
                              child: const Text('Cancel edit'),
                            ),
                          TextButton(
                            onPressed: _busy ? null : () => _operate(_load),
                            child: const Text('Refresh locations'),
                          ),
                        ],
                      ),
                    ],
                  ),
                ),
                const SizedBox(height: 16),
                for (final row in _locations)
                  ListTile(
                    title: Text(row['label'] as String),
                    subtitle: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          "${row['address']} · ${_agreements[row['contract_status']]}",
                        ),
                        TextButton(
                          onPressed: _busy
                              ? null
                              : () {
                                  setState(() => _edit(row));
                                  _scroll.jumpTo(0);
                                },
                          child: Text("Edit agreement for ${row['label']}"),
                        ),
                      ],
                    ),
                  ),
              ],
            ],
          ),
        ),
      ),
    );
  }
}
