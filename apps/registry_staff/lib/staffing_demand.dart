import 'package:material_ui/material_ui.dart';

import 'registry_api.dart';

final _referencePattern = RegExp(r'^[0-9A-F]{4}(-[0-9A-F]{4}){3}$');

String? visitReference(Object? value) =>
    value is String && _referencePattern.hasMatch(value) ? value : null;

/// Office demand is available even when no patient is selected or HR is offline.
class StaffingDemand extends StatefulWidget {
  const StaffingDemand({
    required this.api,
    required this.scope,
    required this.officeLabel,
    required this.initialDay,
    required this.onAccessLost,
    super.key,
  });

  final RegistryApi api;
  final Record scope;
  final String officeLabel;
  final String initialDay;
  final ValueChanged<RegistryFailure> onAccessLost;

  @override
  State<StaffingDemand> createState() => _StaffingDemandState();
}

class _StaffingDemandState extends State<StaffingDemand> {
  late final _day = TextEditingController(text: widget.initialDay);
  List<Record>? _locations;
  bool _busy = false;
  String? _error;
  String? _checked;

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void dispose() {
    _day.dispose();
    super.dispose();
  }

  static const _invalid = RegistryFailure(
    'Could not read staffing demand. Please refresh.',
  );

  void _validateAffected(Record gap) {
    final count = gap['affected_visits'];
    if (count is! int || count < 1) throw _invalid;
    final visits = gap['affected_appointments'];
    // Older servers and collisions provide only the count.
    if (visits == null) return;
    if (visits is! List || visits.length != count) throw _invalid;
    final seen = <String>{};
    for (final visit in visits) {
      if (visit is! Record) throw _invalid;
      final ref = visitReference(visit['visit_ref']);
      final day = visit['day'];
      final time = visit['time'];
      if (ref == null ||
          !seen.add(ref) ||
          day is! String ||
          DateTime.tryParse(day)?.toIso8601String().split('T').first != day ||
          time is! String ||
          !RegExp(r'^(?:[01][0-9]|2[0-3]):[0-5][0-9]$').hasMatch(time)) {
        throw _invalid;
      }
    }
  }

  void _validateRows(dynamic rows, String count, {bool gaps = false}) {
    if (rows is! List) throw _invalid;
    for (final row in rows) {
      if (row is! Record ||
          row[count] is! int ||
          (row[count] as int) < 1 ||
          row['staff_minutes'] is! num ||
          (row['staff_minutes'] as num) <= 0 ||
          row['role'] is! String ||
          row['qualification'] is! String ||
          row['starts_at'] is! String ||
          row['ends_at'] is! String) {
        throw _invalid;
      }
      if (gaps) _validateAffected(row);
    }
  }

  void _validateCoverage(dynamic coverage) {
    if (coverage == null) return;
    if (coverage is! Record ||
        !coverage.containsKey('approved') ||
        !coverage.containsKey('unresolved_attendance_exceptions'))
      throw _invalid;
    _validateRows(coverage['published'], 'headcount', gaps: true);
    _validateRows(coverage['revised'], 'headcount', gaps: true);
    final exceptions = coverage['unresolved_attendance_exceptions'];
    if (coverage['approved'] == null) {
      if (exceptions != null) throw _invalid;
    } else {
      if (exceptions is! int || exceptions < 0) throw _invalid;
      _validateRows(coverage['approved'], 'headcount', gaps: true);
    }
  }

  List<Record> _locationsFrom(Record reply, String? selected) {
    final sites = reply['locations'];
    if (sites is! List) throw _invalid;
    for (final site in sites) {
      if (site is! Record || site['label'] is! String) throw _invalid;
      _validateRows(site['demand'], 'headcount');
      _validateRows(site['half_hour_demand'], 'peak_headcount');
      if (site['coverage'] != null) {
        if (selected == null || site['location'] != selected) throw _invalid;
        _validateCoverage(site['coverage']);
      }
    }
    return sites.cast<Record>();
  }

  Future<void> _load([String? selected]) async {
    if (_busy) return;
    final onAccessLost = widget.onAccessLost;
    final day = _day.text.trim();
    setState(() {
      _checked = selected;
      _locations = selected == null
          ? null
          : _locations
                ?.map<Record>((site) => {...site, 'coverage': null})
                .toList();
      _error = null;
      _busy = true;
    });
    try {
      if (DateTime.tryParse(day)?.toIso8601String().split('T').first != day) {
        setState(() => _error = 'Enter a date in YYYY-MM-DD format.');
        return;
      }
      final reply = await widget.api.call('session_demand', {
        ...widget.scope,
        'day': day,
        if (selected != null) 'coverage_location': selected,
      });
      if (!mounted) return;
      final locations = _locationsFrom(reply, selected);
      setState(() {
        _checked = selected;
        _locations = locations;
      });
    } on RegistryFailure catch (failure) {
      if (failure.accessLost) {
        onAccessLost(failure);
      } else if (mounted) {
        setState(() {
          _error = failure.message;
        });
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final locations = _locations;
    return Scaffold(
      appBar: AppBar(title: const Text('Staffing demand')),
      body: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 760),
          child: ListView(
            padding: const EdgeInsets.all(20),
            children: [
              Text(
                widget.officeLabel,
                style: Theme.of(context).textTheme.titleLarge,
              ),
              const SizedBox(height: 8),
              const Text(
                'Staff needed in Mountain Time. Check one location at a time for roster and attendance gaps.',
              ),
              const SizedBox(height: 20),
              TextField(
                controller: _day,
                autofillHints: null,
                enabled: !_busy,
                onChanged: (_) => setState(() {
                  _locations = null;
                  _error = null;
                }),
                onSubmitted: (_) => _load(),
                decoration: const InputDecoration(
                  labelText: 'Staffing date (YYYY-MM-DD)',
                  border: OutlineInputBorder(),
                ),
              ),
              Align(
                alignment: Alignment.centerLeft,
                child: TextButton(
                  onPressed: _busy ? null : _load,
                  child: const Text('Refresh demand'),
                ),
              ),
              if (_busy) const LinearProgressIndicator(),
              if (_error != null && _checked == null)
                Semantics(liveRegion: true, child: Text(_error!)),
              if (locations != null && locations.isEmpty)
                Semantics(
                  liveRegion: true,
                  child: const Text('No staffing requirements for this date.'),
                ),
              if (locations != null)
                for (final site in locations) _site(context, site),
            ],
          ),
        ),
      ),
    );
  }

  Widget _site(BuildContext context, Record site) {
    final style = Theme.of(context).textTheme;
    final offset = site['clock_change'] == true;
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(site['label'] as String, style: style.titleMedium),
            const SizedBox(height: 8),
            for (final interval in (site['demand'] as List).cast<Record>())
              _line(interval, offset, peak: false),
            const Divider(),
            Text('Half-hour totals', style: style.labelLarge),
            for (final bucket
                in (site['half_hour_demand'] as List).cast<Record>())
              _line(bucket, offset, peak: true),
            if (site['location'] is String) _coverage(site, offset),
          ],
        ),
      ),
    );
  }

  Widget _coverage(Record site, bool offset) {
    final coverage = site['coverage'] as Record?;
    final location = site['location'] as String;
    final exceptions = coverage?['unresolved_attendance_exceptions'] as int?;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        const Divider(),
        OutlinedButton(
          onPressed: _busy ? null : () => _load(location),
          child: const Text('Check openHR coverage'),
        ),
        const SizedBox(height: 8),
        if (coverage != null) ...[
          for (final (key, label) in const [
            ('published', 'Published roster'),
            ('revised', 'Confirmed roster'),
            ('approved', 'Approved attendance'),
          ]) ...[
            Text(label, style: Theme.of(context).textTheme.labelLarge),
            if (coverage[key] == null)
              const Text('Awaiting approved attendance.')
            else if ((coverage[key] as List).isEmpty)
              const Text('No shortfall.')
            else
              for (final gap in (coverage[key] as List).cast<Record>())
                _gap(gap, offset),
            const SizedBox(height: 8),
          ],
          if (exceptions != null && exceptions > 0)
            Text(
              'Unresolved attendance exceptions: $exceptions across the full rosters checked, including any prior work date.',
            ),
        ] else if (_checked == location && _busy)
          const Text('Checking openHR…')
        else if (_checked == location && _error != null)
          Semantics(liveRegion: true, child: Text(_error!))
        else if (_checked == location)
          const Text(
            'Coverage unknown. No usable openHR report for this location and date.',
          ),
      ],
    );
  }

  Widget _gap(Record gap, bool offset) {
    final visits = (gap['affected_appointments'] as List?)?.cast<Record>();
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        _line(gap, offset, peak: false, gap: true),
        if (visits == null)
          const Text('Visit references unavailable.')
        else
          for (final visit in visits)
            Padding(
              padding: const EdgeInsets.only(left: 12, bottom: 4),
              child: Text(
                "Visit ${visit['visit_ref']} · ${visit['day']} at ${visit['time']}",
                style: Theme.of(context).textTheme.bodySmall,
              ),
            ),
      ],
    );
  }

  Widget _line(
    Record row,
    bool offset, {
    required bool peak,
    bool gap = false,
  }) {
    String clock(String value) {
      final local = value.split('T').last;
      return offset ? local : local.split(RegExp(r'[+-]')).first;
    }

    final minutes = (row['staff_minutes'] as num).toString().replaceFirst(
      RegExp(r'\.0$'),
      '',
    );
    final visits = row['affected_visits'];
    final suffix = gap
        ? " · $visits ${visits == 1 ? 'visit' : 'visits'} affected"
        : '';
    final count = peak
        ? "Peak ${row['peak_headcount']}"
        : "${row['headcount']} ${gap ? 'short' : 'needed'}";
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 4),
      child: Text(
        "${clock(row['starts_at'])}–${clock(row['ends_at'])} · $count"
        " · ${row['role']} (${row['qualification']}) · $minutes staff-min$suffix",
      ),
    );
  }
}
