import 'dart:convert';

import 'package:material_ui/material_ui.dart';

import '../registry_api.dart';
import 'coverage_reviews.dart' show reviewRoutes;

enum OwnerPage {
  links('Practice owners', 'list_owner_links', 'No owner links recorded.'),
  reviews('Owner reviews', 'list_owner_link_reviews', 'No open owner reviews.'),
  notices('Owner notices', 'list_owner_link_notices', 'No owner notices.'),
  work(
    'Owner notice work',
    'list_owner_notice_work',
    'No open owner notice work.',
  ),
  escalations(
    'Overdue owner work',
    'list_owner_escalations',
    'No overdue owner work.',
  );

  const OwnerPage(this.title, this.operation, this.empty);

  final String title;
  final String operation;
  final String empty;
}

const ownerEndReasons = {
  'ownership_ended': 'Ownership ended',
  'deceased': 'Deceased',
  'recorded_in_error': 'Recorded in error',
};

String _shortReference(Object? value) {
  final ref = value as String? ?? '';
  return ref.length > 8 ? ref.substring(ref.length - 8) : ref;
}

List<Record> _items(Record response) =>
    (response['items'] as List).cast<Record>();

class OwnerWorkspace extends StatefulWidget {
  const OwnerWorkspace({
    required this.api,
    required this.office,
    required this.page,
    required this.onAccessLost,
    super.key,
  });

  final RegistryApi api;
  final Record office;
  final OwnerPage page;
  final ValueChanged<RegistryFailure> onAccessLost;

  @override
  State<OwnerWorkspace> createState() => _OwnerWorkspaceState();
}

class _OwnerWorkspaceState extends State<OwnerWorkspace> {
  final requestKeys = <String, String>{};
  List<Record> items = [];
  Object? nextCursor;
  Record? review;
  Record? history;
  String? message;
  String? error;
  bool busy = true;
  bool accessLost = false;

  Record get scope => {'practice_id': widget.office['practice_id']};

  @override
  void initState() {
    super.initState();
    _run(_load);
  }

  Future<void> _run(Future<void> Function() action) async {
    final notifyAccessLost = widget.onAccessLost;
    setState(() {
      busy = true;
      error = null;
      message = null;
    });
    try {
      await action();
    } on RegistryFailure catch (failure) {
      if (failure.accessLost) notifyAccessLost(failure);
      if (!mounted) return;
      setState(() {
        error = failure.message;
        if (failure.accessLost) {
          accessLost = true;
          message = null;
          items = [];
          review = null;
          history = null;
          nextCursor = null;
          requestKeys.clear();
        } else if (failure.code == 'stale_revision' && review != null) {
          review = {...review!, 'can_decide': false, 'stale_proposal': true};
        }
      });
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  Future<void> _load([Object? after]) async {
    final result = await widget.api.call(widget.page.operation, {
      ...scope,
      if (after != null) 'after': after,
    });
    if (!mounted) return;
    setState(() {
      review = null;
      history = null;
      items = [if (after != null) ...items, ..._items(result)];
      nextCursor = result['next_cursor'];
    });
  }

  Future<void> _edit(String action, [Record? link]) async {
    final input = await showDialog<Record>(
      context: context,
      builder: (_) => _OwnerForm(action: action, link: link),
    );
    if (!mounted || input == null) return;

    final command = {
      ...scope,
      'action': action,
      if (link != null) ...{
        'owner_link_id': link['owner_link_id'],
        'expected_revision': link['revision'],
      },
      ...input,
    };
    final needsReview =
        action != 'record' &&
        (link?['requires_own_review'] == true ||
            input['reason_code'] == 'recorded_in_error');
    final operation = needsReview
        ? 'open_owner_link_review'
        : 'change_owner_link';
    final intent = jsonEncode([operation, command]);
    await _run(() async {
      await widget.api.call(
        operation,
        command,
        idempotencyKey: requestKeys.putIfAbsent(intent, newRequestKey),
      );
      requestKeys.remove(intent);
      await _afterWrite(
        needsReview ? 'Submitted for review.' : 'Owner record saved.',
      );
    });
  }

  void _viewReview(Record item) => _run(() async {
    final result = await widget.api.call('read_owner_link_review', {
      ...scope,
      'review_id': item['review_id'],
    });
    if (mounted) setState(() => review = result);
  });

  void _decide(Record item, String decision) => _run(() async {
    await widget.api.call('decide_owner_link_review', {
      ...scope,
      'review_id': item['review_id'],
      'review_revision': item['review_revision'],
      'decision': decision,
    });
    await _afterWrite(
      decision == 'approve'
          ? 'Owner change approved.'
          : 'Owner change rejected.',
    );
  });

  Future<void> _afterWrite(String outcome) async {
    if (!mounted) return;
    setState(() {
      review = null;
      items = [];
      nextCursor = null;
      message = outcome;
    });
    await _load();
  }

  void _loadHistory(Record link, [int? after]) => _run(() async {
    final result = await widget.api.call('list_owner_link_changes', {
      ...scope,
      'owner_link_id': link['owner_link_id'],
      if (after != null) 'after_sequence': after,
    });
    if (!mounted) return;
    setState(() {
      history = {
        ...result,
        'link': link,
        'items': [
          if (after != null && history != null) ..._items(history!),
          ..._items(result),
        ],
      };
    });
  });

  String _due(Record item, {bool overdue = false}) {
    final due = DateTime.tryParse(item['due_at'] as String? ?? '')?.toLocal();
    if (due == null) return '';
    final labels = MaterialLocalizations.of(context);
    final date = labels.formatMediumDate(due);
    final time = labels.formatTimeOfDay(TimeOfDay.fromDateTime(due));
    return overdue || item['past_due'] == true
        ? 'Overdue since $date $time'
        : 'Due $date $time';
  }

  Widget _ownerCard(Record item) {
    final own = item['requires_own_review'] == true;
    final owner = _shortReference(item['owner_party_id']);
    final reference = _shortReference(item['owner_link_id']);
    return Semantics(
      container: true,
      explicitChildNodes: true,
      label: 'Ownership record $reference',
      child: Card(
        child: Padding(
          padding: const EdgeInsets.all(16),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                own ? 'Your ownership record' : 'Owner $owner',
                style: Theme.of(context).textTheme.titleMedium,
              ),
              Text('Effective ${item['effective_on']}'),
              if (item['effective_through'] case final String last)
                Text(
                  'Through $last · ${ownerEndReasons[item['end_reason']] ?? 'Ended'}',
                ),
              Wrap(
                spacing: 12,
                children: [
                  TextButton(
                    onPressed: busy ? null : () => _edit('change', item),
                    child: const Text('Correct start date'),
                  ),
                  if (item['effective_through'] == null)
                    TextButton(
                      onPressed: busy ? null : () => _edit('end', item),
                      child: const Text('End ownership'),
                    ),
                  TextButton(
                    onPressed: busy ? null : () => _loadHistory(item),
                    child: const Text('View owner history'),
                  ),
                ],
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _item(Record item) => switch (widget.page) {
    OwnerPage.links => _ownerCard(item),
    OwnerPage.reviews => ListTile(
      title: Text(reviewRoutes[item['route']] ?? 'Owner review'),
      subtitle: Text(
        [
          'Reference ${_shortReference(item['review_id'])}',
          if (_due(item).isNotEmpty) _due(item),
        ].join(' · '),
      ),
      trailing: TextButton(
        onPressed: busy ? null : () => _viewReview(item),
        child: const Text('View owner review'),
      ),
    ),
    OwnerPage.notices => ListTile(
      title: Text(switch (item['event']) {
        'owner_link_recorded' => 'Owner recorded',
        'owner_link_changed' => 'Owner date corrected',
        'owner_link_ended' => 'Ownership ended',
        _ => 'Owner notice',
      }),
      subtitle: Text(
        'Effective ${item['effective_on']} · Link ${_shortReference(item['owner_link_id'])}',
      ),
    ),
    OwnerPage.work => _workItem(item),
    OwnerPage.escalations => _escalationItem(item),
  };

  String _deliveryStatus(Record item) => switch (item['status']) {
    'delivery_indeterminate' => 'Delivery needs confirmation',
    'delivery_pending' => 'Delivery pending',
    'ready_for_delivery' => 'Waiting for delivery',
    _ => 'Notice undelivered',
  };

  Widget _workItem(Record item) {
    final status = _deliveryStatus(item);
    final work = _shortReference(item['work_id']);
    final review = _shortReference(item['review_id']);
    return Semantics(
      container: true,
      explicitChildNodes: true,
      label: 'Notice work $work',
      child: ListTile(
        title: Text(status),
        subtitle: Text('Work $work · Review $review'),
      ),
    );
  }

  Widget _escalationItem(Record item) {
    final status = switch (item['kind']) {
      'owner_review' => 'Owner review',
      'owner_acknowledgement' => 'Owner accountant acknowledgement',
      'owner_delivery' => _deliveryStatus(item),
      _ => 'Owner work',
    };
    final reference = _shortReference(item['work_id']);
    return Semantics(
      container: true,
      explicitChildNodes: true,
      label: 'Overdue work $reference',
      child: ListTile(
        title: Text(status),
        subtitle: Text(
          [
            'Work $reference',
            'Assigned to ${item['owner_roster']}',
            if (_due(item, overdue: true).isNotEmpty) _due(item, overdue: true),
          ].join(' · '),
        ),
      ),
    );
  }

  List<Widget> _reviewDetail(Record item) {
    final proposal = item['proposal'] as Record;
    final action = proposal['action'] == 'change'
        ? 'Correct ownership start date'
        : 'End ownership';
    return [
      Text(action, style: Theme.of(context).textTheme.titleLarge),
      Text(reviewRoutes[item['route']] ?? 'Owner review'),
      Text('Effective ${proposal['effective_on']}'),
      if (ownerEndReasons[proposal['reason_code']] case final String reason)
        Text(reason),
      if (proposal['source_ref'] case final String source)
        Text('Evidence reference: $source'),
      if (proposal['mistake_description'] case final String description)
        Text(description),
      if (item['stale_proposal'] == true)
        const Text('The owner record changed. Submit a new proposal.'),
      Wrap(
        spacing: 12,
        children: [
          if (item['can_decide'] == true) ...[
            FilledButton(
              onPressed: busy ? null : () => _decide(item, 'approve'),
              child: const Text('Approve owner review'),
            ),
            TextButton(
              onPressed: busy ? null : () => _decide(item, 'reject'),
              child: const Text('Reject owner review'),
            ),
          ],
          TextButton(
            onPressed: busy ? null : () => setState(() => review = null),
            child: const Text('Back to owner reviews'),
          ),
        ],
      ),
    ];
  }

  List<Widget> _historyDetail(Record result) {
    final original = result['original'] as Record;
    return [
      Text('Owner history', style: Theme.of(context).textTheme.titleLarge),
      ListTile(
        title: Text('Originally effective ${original['effective_on']}'),
        subtitle: Text('Evidence reference: ${original['source_ref']}'),
      ),
      for (final item in _items(result))
        ListTile(
          title: Text('Corrected to ${item['effective_on']}'),
          subtitle: Text('Evidence reference: ${item['source_ref']}'),
        ),
      if (result['next_cursor'] case final int after)
        TextButton(
          onPressed: busy
              ? null
              : () => _loadHistory(result['link'] as Record, after),
          child: const Text('Load more history'),
        ),
      TextButton(
        onPressed: busy ? null : () => setState(() => history = null),
        child: const Text('Back to practice owners'),
      ),
    ];
  }

  Widget _list() => Column(
    crossAxisAlignment: CrossAxisAlignment.stretch,
    children: [
      if (widget.page == OwnerPage.links)
        Align(
          alignment: Alignment.centerLeft,
          child: FilledButton(
            onPressed: busy ? null : () => _edit('record'),
            child: const Text('Record owner'),
          ),
        ),
      if (!busy && items.isEmpty && error == null && nextCursor == null)
        Padding(
          padding: const EdgeInsets.symmetric(vertical: 16),
          child: Text(widget.page.empty),
        ),
      for (final item in items) _item(item),
      Align(
        alignment: Alignment.centerLeft,
        child: Wrap(
          spacing: 12,
          children: [
            if (nextCursor != null)
              TextButton(
                onPressed: busy ? null : () => _run(() => _load(nextCursor)),
                child: const Text('Load more'),
              ),
            TextButton(
              onPressed: busy ? null : () => _run(_load),
              child: const Text('Refresh'),
            ),
          ],
        ),
      ),
    ],
  );

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(title: Text(widget.page.title)),
    body: Center(
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 800),
        child: ListView(
          padding: const EdgeInsets.all(24),
          children: [
            if (busy) const LinearProgressIndicator(semanticsLabel: 'Working'),
            if (error != null) Semantics(liveRegion: true, child: Text(error!)),
            if (message != null)
              Semantics(liveRegion: true, child: Text(message!)),
            if (!accessLost)
              if (review case final Record item)
                ..._reviewDetail(item)
              else if (history case final Record result)
                ..._historyDetail(result)
              else ...[
                if (widget.office['practice_label'] case final String practice)
                  Padding(
                    padding: const EdgeInsets.only(bottom: 16),
                    child: Text(
                      practice,
                      style: Theme.of(context).textTheme.titleMedium,
                    ),
                  ),
                _list(),
              ],
          ],
        ),
      ),
    ),
  );
}

class _OwnerForm extends StatefulWidget {
  const _OwnerForm({required this.action, required this.link});

  final String action;
  final Record? link;

  @override
  State<_OwnerForm> createState() => _OwnerFormState();
}

class _OwnerFormState extends State<_OwnerForm> {
  final form = GlobalKey<FormState>();
  final party = TextEditingController();
  final day = TextEditingController();
  final source = TextEditingController();
  final explanation = TextEditingController();
  String reason = 'ownership_ended';

  bool get recording => widget.action == 'record';
  bool get ending => widget.action == 'end';
  bool get mistake => ending && reason == 'recorded_in_error';
  bool get requiresReview =>
      widget.link?['requires_own_review'] == true || mistake;

  @override
  void dispose() {
    for (final controller in [party, day, source, explanation]) {
      controller.dispose();
    }
    super.dispose();
  }

  void _submit() {
    if (form.currentState?.validate() != true) return;
    Navigator.of(context).pop({
      if (recording) 'owner_party_id': party.text.trim(),
      'effective_on': day.text.trim(),
      'source_ref': source.text.trim(),
      if (ending) 'reason_code': reason,
      if (mistake) 'mistake_description': explanation.text.trim(),
    });
  }

  String? _reference(String? value) =>
      RegExp(r'^[A-Za-z0-9_.:-]{1,140}$').hasMatch(value?.trim() ?? '')
      ? null
      : 'Enter a valid reference.';

  @override
  Widget build(BuildContext context) => AlertDialog(
    title: Text(
      recording
          ? 'Record owner'
          : ending
          ? 'End ownership'
          : 'Correct start date',
    ),
    content: SizedBox(
      width: 440,
      child: Form(
        key: form,
        child: SingleChildScrollView(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            mainAxisSize: MainAxisSize.min,
            children: [
              if (recording)
                TextFormField(
                  controller: party,
                  decoration: const InputDecoration(
                    labelText: 'Owner party reference',
                  ),
                  validator: _reference,
                ),
              TextFormField(
                controller: day,
                decoration: InputDecoration(
                  labelText: ending
                      ? 'First inactive date (YYYY-MM-DD)'
                      : 'First active date (YYYY-MM-DD)',
                ),
                validator: (input) {
                  final value = input?.trim() ?? '';
                  final parsed = DateTime.tryParse(value);
                  return parsed != null &&
                          parsed.toIso8601String().split('T').first == value
                      ? null
                      : 'Enter a date in YYYY-MM-DD format.';
                },
              ),
              TextFormField(
                controller: source,
                decoration: const InputDecoration(
                  labelText: 'Evidence reference',
                ),
                validator: _reference,
              ),
              if (ending)
                DropdownButtonFormField<String>(
                  initialValue: reason,
                  decoration: const InputDecoration(labelText: 'Ending reason'),
                  items: [
                    for (final entry in ownerEndReasons.entries)
                      DropdownMenuItem(
                        value: entry.key,
                        child: Text(entry.value),
                      ),
                  ],
                  onChanged: (value) => setState(() => reason = value!),
                ),
              if (mistake)
                TextFormField(
                  controller: explanation,
                  decoration: const InputDecoration(
                    labelText: 'Describe the ownership error',
                  ),
                  maxLength: 500,
                  validator: (value) => (value?.trim().isEmpty ?? true)
                      ? 'Enter the reason for the correction.'
                      : null,
                ),
            ],
          ),
        ),
      ),
    ),
    actions: [
      TextButton(
        onPressed: () => Navigator.of(context).pop(),
        child: const Text('Cancel'),
      ),
      FilledButton(
        onPressed: _submit,
        child: Text(requiresReview ? 'Submit for review' : 'Save owner record'),
      ),
    ],
  );
}
