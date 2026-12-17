import 'package:material_ui/material_ui.dart';

import '../patients/record.dart' show guarantorRelationships, patientName;
import '../registry_api.dart';

const reviewRoutes = {
  'independent': 'Independent review',
  'one_person': 'One-person review with outside-accountant notice',
  'awaiting_accountant': 'Waiting for an eligible outside accountant',
  'awaiting_independent_reviewer': 'Waiting for an independent reviewer',
};

class CoverageReviews extends StatefulWidget {
  const CoverageReviews({
    required this.api,
    required this.office,
    required this.onAccessLost,
    this.notices = false,
    this.practiceNotices = false,
    this.guarantor = false,
    super.key,
  });

  final RegistryApi api;
  final Record office;
  final ValueChanged<RegistryFailure> onAccessLost;
  final bool notices;
  final bool practiceNotices;
  final bool guarantor;

  @override
  State<CoverageReviews> createState() => _CoverageReviewsState();
}

class _CoverageReviewsState extends State<CoverageReviews> {
  List<Record> items = [];
  String? nextCursor;
  Record? selected;
  String? message;
  String? error;
  bool busy = true;
  bool accessLost = false;
  String get subject => widget.guarantor ? 'Guarantor' : 'Coverage';
  String get subjectLabel => subject.toLowerCase();

  Record get scope => {
    'practice_id': widget.office['practice_id'],
    if (!widget.practiceNotices) 'office_id': widget.office['office_id'],
  };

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
    });
    try {
      await action();
    } on RegistryFailure catch (failure) {
      if (failure.accessLost) notifyAccessLost(failure);
      if (!mounted) return;
      setState(() {
        error = failure.message;
        // Authority can change before opening or deciding a review. A decision
        // can also succeed before a failed refresh. Retry only reads the queue.
        if (failure.accessLost) accessLost = true;
        if (accessLost || selected != null || failure.code == 'action_held') {
          selected = null;
          items = [];
          nextCursor = null;
          message = null;
        }
      });
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  Future<void> _load([String? after]) async {
    final loaded = await widget.api.call(
      widget.notices
          ? 'list_review_notices'
          : widget.guarantor
          ? 'list_guarantor_reviews'
          : 'list_coverage_reviews',
      {...scope, if (after != null) 'after': after},
    );
    if (!mounted) return;
    setState(() {
      if (after == null) selected = null;
      items = [
        if (after != null) ...items,
        ...(loaded['items'] as List).cast<Record>(),
      ];
      nextCursor = loaded['next_cursor'] as String?;
    });
  }

  void _view(Record item) => _run(() async {
    final result = await widget.api.call('read_review', {
      'practice_id': scope['practice_id'],
      if (widget.guarantor) 'kind': 'guarantor_change',
      'review_id': item['review_id'],
    });
    if (mounted) setState(() => selected = result);
  });

  void _decide(Record review, String decision) => _run(() async {
    final reviewSubject = subject;
    await widget.api.call('decide_review', {
      'practice_id': scope['practice_id'],
      if (widget.guarantor) 'kind': 'guarantor_change',
      'review_id': review['review_id'],
      'review_revision': review['review_revision'],
      'decision': decision,
    });
    await _afterWrite(
      decision == 'approve'
          ? '$reviewSubject change approved.'
          : '$reviewSubject change rejected.',
    );
  });

  void _acknowledge(Record notice) => _run(() async {
    await widget.api.call('acknowledge_review_notice', {
      ...scope,
      'notice_id': notice['notice_id'],
    });
    await _afterWrite('Notice acknowledged.');
  });

  Future<void> _afterWrite(String outcome) async {
    if (!mounted) return;
    setState(() {
      selected = null;
      items = [];
      nextCursor = null;
      message = outcome;
    });
    await _load();
  }

  String _dueLabel(Record item) {
    final due = DateTime.tryParse(item['due_at'] as String? ?? '')?.toLocal();
    if (due == null) return '';
    final localizations = MaterialLocalizations.of(context);
    final day = localizations.formatMediumDate(due);
    final time = localizations.formatTimeOfDay(TimeOfDay.fromDateTime(due));
    return item['past_due'] == true
        ? 'Overdue since $day $time'
        : 'Due $day $time';
  }

  List<Widget> _detail(Record review) {
    final proposal = review['proposed_action'] as Record;
    final values = proposal['values'] as Record? ?? {};
    final action = widget.guarantor
        ? 'Change guarantor'
        : switch (proposal['action']) {
            'create' => 'Add coverage',
            'revise' => 'Revise coverage',
            'deactivate' => 'End coverage',
            'reactivate' => 'Reactivate coverage',
            _ => 'Coverage change',
          };
    return [
      Text(action, style: Theme.of(context).textTheme.titleLarge),
      if (review['patient_legal_name'] is Record)
        Text(patientName({'legal_name': review['patient_legal_name']})),
      Text(reviewRoutes[review['route']] ?? '$subject review'),
      Text('Effective ${proposal['effective_on']}'),
      if (proposal['effective_through'] case final String end)
        Text('Through $end'),
      if (values['payer_name'] case final String payer) Text(payer),
      if (values['priority'] case final String priority)
        Text('Priority: $priority'),
      if (values['member_id_suffix'] case final String suffix)
        Text('Member ID ending in $suffix'),
      if (widget.guarantor &&
          guarantorRelationships[values['relationship']] != null)
        Text('Relationship: ${guarantorRelationships[values['relationship']]}'),
      if (values['guarantor_name'] case final Record name)
        Text(patientName({'legal_name': name})),
      if (review['stale_proposal'] == true)
        const Text('The patient record changed. Submit a new proposal.'),
      Wrap(
        spacing: 12,
        children: [
          if (review['can_decide'] == true)
            FilledButton(
              onPressed: busy ? null : () => _decide(review, 'approve'),
              child: Text('Approve $subjectLabel change'),
            ),
          if (review['can_decide'] == true || review['can_reject'] == true)
            TextButton(
              onPressed: busy ? null : () => _decide(review, 'reject'),
              child: Text('Reject $subjectLabel change'),
            ),
          TextButton(
            onPressed: busy ? null : () => setState(() => selected = null),
            child: Text('Back to $subjectLabel reviews'),
          ),
        ],
      ),
    ];
  }

  Widget _item(Record item) {
    if (!widget.notices) {
      final reference = item['review_id'] as String;
      final shortReference = reference.length > 8
          ? reference.substring(reference.length - 8)
          : reference;
      return ListTile(
        title: Text(reviewRoutes[item['route']] ?? '$subject review'),
        subtitle: Text(
          [
            'Reference $shortReference',
            if (_dueLabel(item).isNotEmpty) _dueLabel(item),
          ].join(' Â· '),
        ),
        trailing: TextButton(
          onPressed: busy ? null : () => _view(item),
          child: Text('View $subjectLabel review'),
        ),
      );
    }
    final roster = (item['roster'] as List).cast<Record>();
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              widget.practiceNotices
                  ? 'One-person owner review'
                  : item['kind'] == 'guarantor_change'
                  ? 'One-person guarantor review'
                  : 'One-person coverage review',
              style: Theme.of(context).textTheme.titleMedium,
            ),
            Text(_dueLabel(item)),
            for (final member in roster)
              Text(
                '${member['roster_id']} Â· ${(member['roles'] as List).join(', ')}',
              ),
            TextButton(
              onPressed: busy ? null : () => _acknowledge(item),
              child: const Text('Acknowledge notice'),
            ),
          ],
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(
      title: Text(
        widget.practiceNotices
            ? 'Owner accountant notices'
            : widget.notices
            ? 'Accountant notices'
            : '$subject reviews',
      ),
    ),
    body: Center(
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 800),
        child: ListView(
          padding: const EdgeInsets.all(24),
          children: [
            if (busy) const LinearProgressIndicator(semanticsLabel: 'Working'),
            if (message != null)
              Semantics(liveRegion: true, child: Text(message!)),
            if (error != null) Semantics(liveRegion: true, child: Text(error!)),
            if (!accessLost)
              if (selected case final Record review)
                ..._detail(review)
              else ...[
                if (!busy && items.isEmpty && error == null)
                  Text(
                    widget.notices
                        ? 'No open accountant notices.'
                        : 'No open $subjectLabel reviews.',
                  ),
                for (final item in items) _item(item),
                if (nextCursor case final String after)
                  TextButton(
                    onPressed: busy ? null : () => _run(() => _load(after)),
                    child: const Text('Load more'),
                  ),
                if (error != null && items.isEmpty)
                  TextButton(
                    onPressed: busy ? null : () => _run(_load),
                    child: const Text('Retry'),
                  ),
              ],
          ],
        ),
      ),
    ),
  );
}
