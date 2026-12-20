import 'package:material_ui/material_ui.dart';

import '../registry_api.dart';

/// The isolated registry test build uses the same invitation owner on both screens.
class PortalInvitation extends StatefulWidget {
  final RegistryApi api;
  final String practice;
  final String office;
  final String patient;
  final String name;
  final bool enabled;
  final ValueChanged<RegistryFailure> onAccessLost;

  const PortalInvitation({
    super.key,
    required this.api,
    required this.practice,
    required this.office,
    required this.patient,
    required this.name,
    required this.enabled,
    required this.onAccessLost,
  });

  @override
  State<PortalInvitation> createState() => _PortalInvitationState();
}

class _PortalInvitationState extends State<PortalInvitation>
    with AutomaticKeepAliveClientMixin<PortalInvitation> {
  Record? result;
  bool waiting = false;
  bool retry = false;
  int sequence = 0;

  // Status cannot restore an issuer's masked preview or next action. Keep
  // those controls through list eviction, never across a new patient or key.
  @override
  bool get wantKeepAlive =>
      (waiting && result != null) ||
      result?['masked'] is String ||
      result?['confirmed'] == true ||
      result?['assist'] == true;

  @override
  void initState() {
    super.initState();
    _send('status');
  }

  @override
  void didUpdateWidget(PortalInvitation oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.api != oldWidget.api ||
        widget.patient != oldWidget.patient ||
        widget.practice != oldWidget.practice ||
        widget.office != oldWidget.office ||
        widget.name != oldWidget.name) {
      result = null;
      _send('status');
    }
  }

  Future<void> _send(String action) async {
    final request = ++sequence;
    final api = widget.api;
    if (!api.portalInvitations) return;
    // The workspace still owns the session after Back or list disposal.
    final notifyAccessLost = widget.onAccessLost;
    setState(() {
      waiting = true;
      retry = false;
    });
    updateKeepAlive();
    try {
      final response = await api.invitation({
        'practice_id': widget.practice,
        'office_id': widget.office,
        'patient_id': widget.patient,
        'action': action,
        if (action != 'status') 'revision': result!['revision'],
      });
      if (!mounted || request != sequence) return;
      setState(() {
        waiting = false;
        result = response['available'] == true && response['revision'] is String
            ? response
            : null;
      });
      updateKeepAlive();
    } on RegistryFailure catch (failure) {
      if (failure.accessLost) {
        if (!mounted || widget.api == api) notifyAccessLost(failure);
        return;
      }
      if (!mounted || request != sequence) return;
      setState(() {
        result = null;
        waiting = false;
        retry = failure.code != 'not_found';
      });
      updateKeepAlive();
    }
  }

  Widget action(String label, String operation) => TextButton(
    onPressed: waiting || !widget.enabled ? null : () => _send(operation),
    child: Text(label),
  );

  @override
  Widget build(BuildContext context) {
    super.build(context);
    final data = result;
    if (retry) return action('Refresh invitation status', 'status');
    if (data == null) return const SizedBox.shrink();
    final destination = data['masked'];
    final state = data['state'];
    return Semantics(
      container: true,
      explicitChildNodes: true,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Semantics(liveRegion: true, child: Text('Invitation · $state')),
          if (state == 'preview' && destination is String)
            Text('Confirm ${widget.name} · $destination'),
          if (data['held'] == true)
            const Text('Invitation stopped. No invitation sent.'),
          if (data['replace'] == true)
            const Text('A new invitation replaces the current one.'),
          Wrap(
            spacing: 8,
            children: [
              if (state == 'preview' && destination is String)
                action('Confirm invitation', 'confirm')
              else if (data['confirmed'] == true)
                action('Dispatch invitation', 'dispatch')
              else
                action('Invite to portal', 'preview'),
              if (data['revoke'] == true) action('Revoke invitation', 'revoke'),
              if (data['assist'] == true) action('Assist in person', 'assist'),
            ],
          ),
        ],
      ),
    );
  }
}
