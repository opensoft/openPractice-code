import 'package:material_ui/material_ui.dart';

import '../patients/record.dart' show patientName;
import '../registry_api.dart';
import 'coverage_reviews.dart' show reviewRoutes;
import 'duplicate_retirement.dart' show duplicateRetirementIssue;

const _link = 'same_person_link';
const _end = 'same_person_end';
const _split = 'split_scope';
const _retirement = 'duplicate_retirement';
const _endReasons = {
  'mistaken': 'Link was mistaken',
  'evidence_retracted': 'Evidence was retracted',
};
final _reference = RegExp(r'^[A-Za-z0-9_.:-]{1,140}$');

List<Record> _rows(Record? value, String key) =>
    (value?[key] as List? ?? const []).cast<Record>();

String _shortRef(String value) =>
    value.length > 8 ? value.substring(0, 8) : value;

String identityReviewReceipt(Record value) =>
    'Review ${_shortRef(value['review_id'] as String)} submitted.';

enum IdentityPage {
  reviews('Identity reviews', 'list_identity_reviews'),
  separated('Separated-record reviews', 'list_split_reviews'),
  retirements('Duplicate retirement reviews', 'list_duplicate_reviews'),
  duplicateWork('Duplicate record work', 'list_duplicate_work'),
  links('Active identity links', 'list_active_identity_links');

  const IdentityPage(this.title, this.operation);
  final String title;
  final String operation;
}

class IdentityReviews extends StatefulWidget {
  const IdentityReviews({
    required this.api,
    required this.practiceId,
    required this.page,
    required this.onAccessLost,
    this.patientId,
    required this.onIdentityChanged,
    this.canComparePairs = true,
    super.key,
  });

  final RegistryApi api;
  final String practiceId;
  final IdentityPage page;
  final ValueChanged<RegistryFailure> onAccessLost;
  final String? patientId;
  final VoidCallback onIdentityChanged;
  final bool canComparePairs;

  @override
  State<IdentityReviews> createState() => _IdentityReviewsState();
}

class _IdentityReviewsState extends State<IdentityReviews> {
  List<Record> items = [];
  String? next;
  String? error;
  String? notice;
  bool busy = true;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load({String? after}) async {
    final notifyAccessLost = widget.onAccessLost;
    setState(() {
      busy = true;
      error = null;
    });
    try {
      final result = await widget.api.call(widget.page.operation, {
        'practice_id': widget.practiceId,
        if (widget.patientId != null) 'patient_id': widget.patientId,
        if (after != null) 'after': after,
      });
      if (!mounted) return;
      setState(() {
        items = [if (after != null) ...items, ..._rows(result, 'items')];
        next = result['next_cursor'] as String?;
      });
    } on RegistryFailure catch (failure) {
      if (failure.accessLost) return notifyAccessLost(failure);
      if (!mounted) return;
      setState(() {
        // A cursor can expire or lose its scope while the user still has access.
        if (failure.code == 'refresh_search') {
          items = [];
          next = null;
          error = 'This list changed or expired. Reload it to continue.';
        } else {
          error = failure.message;
        }
      });
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  Future<void> _open(Record item) async {
    if (widget.page == IdentityPage.links) {
      final saved = await openIdentityProposal(
        context,
        api: widget.api,
        practiceId: widget.practiceId,
        picks: _rows(item, 'parties'),
        edge: item,
        onAccessLost: widget.onAccessLost,
      );
      if (mounted && saved != null)
        setState(() => notice = identityReviewReceipt(saved));
    } else {
      await Navigator.of(context).push<void>(
        MaterialPageRoute(
          builder: (_) => _IdentityComparison(
            api: widget.api,
            practiceId: widget.practiceId,
            kind: widget.page == IdentityPage.separated
                ? _split
                : item['kind'] as String,
            reviewId: item['review_id'] as String,
            canReviewLinks: widget.canComparePairs,
            onAccessLost: widget.onAccessLost,
            onIdentityChanged: widget.onIdentityChanged,
          ),
        ),
      );
    }
    if (mounted && ModalRoute.of(context)?.isCurrent == true) await _load();
  }

  String _title(Record item) => switch (widget.page) {
    IdentityPage.reviews =>
      item['kind'] == _end
          ? 'End a same-person link'
          : 'Link records for one person',
    IdentityPage.links => _rows(item, 'parties').map(patientName).join(' · '),
    IdentityPage.separated => 'Separated pairs: ${item['pair_count']}',
    IdentityPage.retirements => 'Duplicate retirement',
    IdentityPage.duplicateWork => switch (item['reason_code']) {
      'relationship_review' => 'Review coverage, guarantor and preferences',
      'future_appointment' => 'A future appointment blocked retirement',
      'uncharged_visit' => 'A visit had not been charged',
      'unbilled_charge' => 'A charge had not been billed',
      'ehr_identity_conflict' =>
        'Conflicting links required EHR identity review',
      'ehr_link_requires_staying_record' =>
        'The selected record had an EHR link',
      'pending_ehr_link_requires_withdrawal' => 'An EHR link was pending',
      'dependency_unavailable' => 'EHR or activity status was unavailable',
      'relationship_review_required' => 'A relationship review was missing',
      'different_identity_groups' => 'The records were in separate groups',
      'staying_record_inactive' =>
        'The record to keep was inactive or scheduled for retirement',
      'duplicate_record_inactive' =>
        'The duplicate was inactive or scheduled for retirement',
      'stale_revision' => 'The records changed during review',
      _ => 'Duplicate record review',
    },
  };

  String? get _actionLabel => switch (widget.page) {
    IdentityPage.reviews || IdentityPage.retirements => 'Compare records',
    IdentityPage.separated =>
      widget.canComparePairs ? 'View separated pairs' : null,
    IdentityPage.links => 'Propose ending',
    IdentityPage.duplicateWork => null,
  };

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(title: Text(widget.page.title)),
    body: Center(
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 860),
        child: ListView(
          padding: const EdgeInsets.all(24),
          children: [
            if (busy) const LinearProgressIndicator(),
            if (error != null) Text(error!, semanticsLabel: 'Error: $error'),
            if (notice != null) Text(notice!),
            if (widget.page == IdentityPage.duplicateWork && items.isNotEmpty)
              const Text(
                'These reasons were recorded when the work opened. Check the current records before acting.',
              ),
            if (!busy && error == null && items.isEmpty)
              Text(switch (widget.page) {
                IdentityPage.links => 'No active links in scope.',
                IdentityPage.duplicateWork =>
                  'No open duplicate work in scope.',
                _ => 'No pending reviews in scope.',
              }),
            for (final item in items)
              Semantics(
                container: true,
                explicitChildNodes: true,
                label: item['review_id'] is String
                    ? 'Review ${_shortRef(item['review_id'] as String)}'
                    : null,
                child: Card(
                  semanticContainer: false,
                  child: Padding(
                    padding: const EdgeInsets.all(16),
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(
                          _title(item),
                          style: Theme.of(context).textTheme.titleMedium,
                        ),
                        if (widget.page == IdentityPage.duplicateWork)
                          Text('Work reference ${item['work_id']}')
                        else if (item['review_id'] case final String review)
                          Text('Review ${_shortRef(review)}'),
                        if (item['route'] case final String route
                            when widget.page != IdentityPage.duplicateWork)
                          Text(reviewRoutes[route] ?? route),
                        if (item['due_at'] case final String due)
                          Text(
                            item['past_due'] == true
                                ? 'Overdue · $due'
                                : 'Due · $due',
                          ),
                        if (_actionLabel case final String action)
                          TextButton(
                            onPressed: busy ? null : () => _open(item),
                            child: Text(action),
                          ),
                      ],
                    ),
                  ),
                ),
              ),
            if (error != null)
              TextButton(
                onPressed: busy ? null : _load,
                child: Text(
                  widget.page == IdentityPage.duplicateWork
                      ? 'Reload work'
                      : 'Reload reviews',
                ),
              ),
            if (next != null)
              TextButton(
                onPressed: busy ? null : () => _load(after: next),
                child: const Text('Load more'),
              ),
          ],
        ),
      ),
    ),
  );
}

class _IdentityComparison extends StatefulWidget {
  const _IdentityComparison({
    required this.api,
    required this.practiceId,
    required this.kind,
    required this.reviewId,
    required this.onAccessLost,
    this.pairId,
    required this.onIdentityChanged,
    this.canReviewLinks = false,
  });

  final RegistryApi api;
  final String practiceId;
  final String kind;
  final String reviewId;
  final String? pairId;
  final bool canReviewLinks;
  final ValueChanged<RegistryFailure> onAccessLost;
  final VoidCallback onIdentityChanged;

  @override
  State<_IdentityComparison> createState() => _IdentityComparisonState();
}

class _IdentityComparisonState extends State<_IdentityComparison> {
  Record? details;
  Record? receipt;
  String? error;
  bool busy = true;
  bool confirmed = false;
  bool returnChargeWork = false;
  final reviewedRetirements = <String>{};
  final evidence = TextEditingController();
  var retirementKey = newRequestKey();

  bool get split => widget.kind == _split;
  bool get ending => widget.kind == _end;
  bool get retirement => widget.kind == _retirement;
  bool get pairList => split && widget.pairId == null;

  Record get target => {
    'practice_id': widget.practiceId,
    'kind': widget.kind,
    'review_id': widget.reviewId,
    if (widget.pairId != null) 'pair_id': widget.pairId,
  };

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void dispose() {
    evidence.dispose();
    super.dispose();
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
      if (failure.accessLost) return notifyAccessLost(failure);
      if (!mounted) return;
      setState(() {
        details = null;
        confirmed = false;
        returnChargeWork = false;
        reviewedRetirements.clear();
        evidence.clear();
        error = switch (failure.code) {
          'stale_revision' || 'refresh_search' || 'incomplete_disposition' =>
            'The review changed. Reload the comparison before deciding.',
          _ =>
            retirement
                ? duplicateRetirementIssue(
                        failure.code,
                        workId: failure.workId,
                      ) ??
                      failure.message
                : failure.message,
        };
      });
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  Future<void> _load() => _run(() async {
    final row = await widget.api.call('read_review', target);
    if (!mounted) return;
    setState(() {
      details = row;
      reviewedRetirements.clear();
      if (retirement) retirementKey = newRequestKey();
      confirmed = false;
      returnChargeWork = false;
      evidence.clear();
    });
  });

  Future<void> _decide(String decision) => _run(() async {
    final reviewed = details!;
    // The reviewed roles or links can change even if the caller goes Back.
    if (decision == 'approve' || decision == 'release')
      widget.onIdentityChanged();
    final result = retirement && decision == 'approve'
        ? await _approveRetirement(reviewed)
        : await _decideIdentity(reviewed, decision);
    if (!mounted) return;
    setState(() {
      receipt = result;
      confirmed = false;
      returnChargeWork = false;
      evidence.clear();
    });
  });

  Future<Record> _approveRetirement(Record reviewed) {
    final duplicate = reviewed['duplicate'] as Record;
    final staying = reviewed['staying'] as Record;
    return widget.api.call('retire_duplicate', {
      'practice_id': widget.practiceId,
      'review_id': widget.reviewId,
      'review_revision': reviewed['review_revision'],
      'duplicate_patient_id': duplicate['patient_id'],
      'staying_patient_id': staying['patient_id'],
      'expected_duplicate_revision': duplicate['revision'],
      'expected_staying_revision': staying['revision'],
      'effective_on': reviewed['effective_on'],
      'comparison': reviewed['comparison'],
      'confirmed_comparison': true,
    }, idempotencyKey: retirementKey);
  }

  Future<Record> _decideIdentity(Record reviewed, String decision) {
    final work = reviewed['affected_work'] as Record?;
    final release = decision == 'release';
    final chargeWork = work?['charge_work'] as List? ?? const [];
    return widget.api.call('decide_review', {
      ...target,
      'review_revision': reviewed['review_revision'],
      'comparison': reviewed['comparison'],
      'decision': decision,
      if (!split && decision == 'approve') 'confirmed_evidence': true,
      if (split) ...{
        'reason_code': release ? 'verified_distinct' : 'retain_protection',
        if (release) 'evidence_ref': evidence.text.trim(),
        if (release) 'confirmed_distinct': true,
        'dispositions': {
          'contact_work': work!['contact_work'],
          'role_work': work['role_work'],
          'restriction_policy': release ? 'apply_remaining' : 'retain',
          'contact_policy': 'keep_for_recheck',
          'role_policy': 'recheck_registration',
          if (reviewedRetirements.isNotEmpty)
            'retirement_work': [
              for (final id in reviewedRetirements)
                {'review_id': id, 'decision': 'preserve_and_recheck'},
            ],
          if (chargeWork.isNotEmpty) 'charge_work': chargeWork,
          'charge_policy': release && returnChargeWork
              ? 'return_for_finalization'
              : 'retain',
        },
      },
    });
  }

  void _reviewLinks(Record row) {
    Navigator.of(context).push<void>(
      MaterialPageRoute(
        builder: (_) => IdentityReviews(
          api: widget.api,
          practiceId: widget.practiceId,
          page: IdentityPage.links,
          patientId: (row['duplicate'] as Record)['patient_id'] as String,
          onAccessLost: widget.onAccessLost,
          onIdentityChanged: widget.onIdentityChanged,
        ),
      ),
    );
  }

  Future<void> _openPair(Record pair) async {
    await Navigator.of(context).push<void>(
      MaterialPageRoute(
        builder: (_) => _IdentityComparison(
          api: widget.api,
          practiceId: widget.practiceId,
          kind: _split,
          reviewId: widget.reviewId,
          pairId: pair['pair_id'] as String,
          onAccessLost: widget.onAccessLost,
          onIdentityChanged: widget.onIdentityChanged,
        ),
      ),
    );
    if (mounted && ModalRoute.of(context)?.isCurrent == true) await _load();
  }

  List<Widget> _pairItems(Record row) => [
    for (final (index, pair) in _rows(row, 'pairs').indexed)
      ListTile(
        title: Text('Pair ${index + 1} · ${pair['state']}'),
        trailing: TextButton(
          onPressed: busy ? null : () => _openPair(pair),
          child: const Text('Compare pair'),
        ),
      ),
  ];

  String _receiptMessage(Record value) {
    if (split) {
      final outcome = value['pair_state'] == 'released'
          ? 'Pair released.'
          : 'Pair protections retained.';
      return value['charge_state'] == 'held'
          ? '$outcome Charge protection remains held.'
          : '$outcome Listed charge work returned to finalization.';
    }
    if (retirement && value['status'] == 'rejected') {
      return 'Retirement declined. This decision keeps both records and their identity link unchanged.';
    }
    if (retirement) return 'Retirement approved for ${value['effective_on']}.';
    if (value['status'] == 'rejected') return 'Review declined.';
    if (!ending) return 'Same-person link approved.';
    return value['split_review_id'] != null
        ? 'Link ended. Separated-record review opened.'
        : 'Link ended. An active path still connects these records.';
  }

  Widget _retirementDecision(
    Record action,
    List<Record> parties,
    bool enabled,
  ) {
    final id = action['review_id'] as String;
    final (index, _) = parties.indexed.singleWhere(
      (entry) => entry.$2['party_id'] == action['retired_party_id'],
    );
    final state = action['relationship_state'] == 'open' ? 'open' : 'resolved';
    return CheckboxListTile(
      value: reviewedRetirements.contains(id),
      title: const Text('Keep the retirement and recheck the relationship'),
      subtitle: Text(
        'Record ${index + 1} · Retirement effective ${action['effective_on']} '
        '(review ${_shortRef(id)}). Relationship review is $state. '
        'This decision leaves both patient records unchanged.',
      ),
      onChanged: !enabled || busy
          ? null
          : (value) => setState(() {
              if (value == true) {
                reviewedRetirements.add(id);
              } else {
                reviewedRetirements.remove(id);
              }
            }),
    );
  }

  List<Widget> _comparison(Record row) {
    final canDecide =
        row['can_decide'] == true &&
        row['comparison'] is String &&
        receipt == null;
    final affected = row['affected_work'] as Record?;
    final chargeWork = affected?['charge_work'] as List? ?? const [];
    final retirements = _rows(affected, 'retirement_work');
    final retirementPending = retirements.any(
      (entry) => !reviewedRetirements.contains(entry['review_id']),
    );
    final history = row['charge_history_status'];
    final canReturnCharges = history == null || history == 'ready';
    return [
      if (row['route'] case final String route)
        Text(reviewRoutes[route] ?? route),
      if (row['source_ref'] case final String source)
        Text('Evidence reference $source'),
      if (row['reason_code'] case final String reason)
        Text(_endReasons[reason] ?? reason),
      _IdentitySides(
        parties: retirement
            ? [row['duplicate'] as Record, row['staying'] as Record]
            : _rows(row, 'parties'),
        labels: retirement
            ? const ['Record to retire', 'Record to keep']
            : null,
        numberRecords: retirements.isNotEmpty,
        restrictions: row['restriction_codes'] as Record?,
      ),
      if (retirement) ...[
        Text('Effective date ${row['effective_on']}'),
        if (row['relationship_work_id'] case final String workId)
          Text(
            'Coverage, guarantor and preferences review ${_shortRef(workId)}',
          ),
        if (duplicateRetirementIssue(row['blocker'] as String?)
            case final String issue)
          Text(issue),
      ],
      if (row['stale_proposal'] == true &&
          !(retirement && row['blocker'] != null))
        Text(
          retirement
              ? 'The retirement basis changed. Submit a new review from the current records.'
              : 'Identity details changed. Submit a new review from current records.',
        ),
      if (split && affected != null) ...[
        Text(
          'Contact work kept for recheck · ${(affected['contact_work'] as List).length}',
        ),
        Text(
          'Registration holds kept for recheck · ${(affected['role_work'] as List).length}',
        ),
        for (final action in retirements)
          _retirementDecision(action, _rows(row, 'parties'), canDecide),
        if (row['charge_state'] == 'held') const Text('Charge protection held'),
        if (chargeWork.isNotEmpty)
          Text('Charge reviews · ${chargeWork.length}'),
        if (history == 'ready')
          const Text(
            'Charge history is available again. Review before release.',
          )
        else if (history == 'inactive')
          const Text('An inactive record needs separate charge review.')
        else if (!canReturnCharges)
          const Text(
            'Charge history is unavailable. Reopen this comparison once it returns.',
          ),
      ],
      if (canDecide) ...[
        if (split)
          TextField(
            autofillHints: null,
            controller: evidence,
            enabled: !busy,
            onChanged: (_) => setState(() {}),
            decoration: const InputDecoration(
              labelText: 'Distinct identity evidence reference',
            ),
          ),
        CheckboxListTile(
          value: confirmed,
          onChanged: busy
              ? null
              : (value) => setState(() => confirmed = value == true),
          title: Text(
            split
                ? 'I verified that these are different people'
                : retirement
                ? 'I compared the records and confirmed which one stays'
                : ending
                ? 'I verified the evidence for ending this link'
                : 'I verified the matching identity evidence',
          ),
        ),
        if (split && chargeWork.isNotEmpty && canReturnCharges)
          CheckboxListTile(
            value: returnChargeWork,
            onChanged: busy
                ? null
                : (value) => setState(() => returnChargeWork = value == true),
            title: const Text('Return the listed charge work to finalization'),
          ),
        Wrap(
          spacing: 12,
          children: [
            FilledButton(
              onPressed:
                  busy ||
                      !confirmed ||
                      retirementPending ||
                      (split && !_reference.hasMatch(evidence.text.trim()))
                  ? null
                  : () => _decide(split ? 'release' : 'approve'),
              child: Text(
                split
                    ? 'Release pair protections'
                    : retirement
                    ? 'Approve retirement'
                    : ending
                    ? 'Approve ending'
                    : 'Approve link',
              ),
            ),
            OutlinedButton(
              onPressed: busy || retirementPending
                  ? null
                  : () => _decide(split ? 'retain' : 'reject'),
              child: Text(
                split
                    ? 'Keep pair protections'
                    : retirement
                    ? 'Decline retirement'
                    : 'Decline review',
              ),
            ),
          ],
        ),
      ],
    ];
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(
      title: Text(
        pairList
            ? 'Separated pairs'
            : retirement
            ? 'Compare patient records'
            : 'Compare identities',
      ),
    ),
    body: Center(
      child: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 860),
        child: ListView(
          padding: const EdgeInsets.all(24),
          children: [
            if (busy) const LinearProgressIndicator(),
            if (error != null) Text(error!, semanticsLabel: 'Error: $error'),
            if (error != null)
              TextButton(
                onPressed: busy ? null : _load,
                child: const Text('Reload comparison'),
              ),
            if (details case final row?)
              ...(pairList ? _pairItems(row) : _comparison(row)),
            if (receipt case final saved?)
              Text(
                _receiptMessage(saved),
                style: Theme.of(context).textTheme.titleMedium,
              ),
            if (retirement &&
                details != null &&
                (receipt ?? details)?['status'] == 'rejected') ...[
              if (receipt == null) Text(_receiptMessage(details!)),
              if (widget.canReviewLinks)
                TextButton(
                  onPressed: busy ? null : () => _reviewLinks(details!),
                  child: const Text('Review active links'),
                )
              else
                const Text(
                  'Ask an identity reviewer to check any mistaken link.',
                ),
            ],
          ],
        ),
      ),
    ),
  );
}

class _IdentitySides extends StatelessWidget {
  const _IdentitySides({
    required this.parties,
    this.restrictions,
    this.labels,
    this.numberRecords = false,
  });

  final bool numberRecords;

  final List<Record> parties;
  final Record? restrictions;
  final List<String>? labels;

  @override
  Widget build(BuildContext context) => LayoutBuilder(
    builder: (context, size) {
      final stacked = size.maxWidth < 560;
      final width = stacked ? size.maxWidth : (size.maxWidth - 12) / 2;
      return Wrap(
        spacing: 12,
        runSpacing: 12,
        children: [
          for (final (index, party) in parties.indexed)
            SizedBox(
              width: width,
              child: Card(
                semanticContainer: false,
                child: Padding(
                  padding: const EdgeInsets.all(16),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      if (numberRecords) Text('Record ${index + 1}'),
                      if (labels case final headings?) Text(headings[index]),
                      Text(
                        patientName(party),
                        style: Theme.of(context).textTheme.titleMedium,
                      ),
                      Text(
                        'Birth date ${party['birth_date'] ?? 'unavailable'}',
                      ),
                      if (labels != null)
                        Text('Patient record ${party['patient_id']}'),
                      if (party['role_kinds'] case final List roles
                          when roles.isNotEmpty)
                        Text(roles.join(' · ')),
                      if (restrictions?[party['party_id']] case final List codes
                          when codes.isNotEmpty)
                        Text('Restrictions ${codes.join(', ')}'),
                    ],
                  ),
                ),
              ),
            ),
        ],
      );
    },
  );
}

Future<Record?> openIdentityProposal(
  BuildContext context, {
  required RegistryApi api,
  required String practiceId,
  required List<Record> picks,
  required ValueChanged<RegistryFailure> onAccessLost,
  Record? edge,
}) => showDialog<Record>(
  context: context,
  barrierDismissible: false,
  builder: (_) => _IdentityProposal(
    api: api,
    practiceId: practiceId,
    picks: picks,
    edge: edge,
    onAccessLost: onAccessLost,
  ),
);

class _IdentityProposal extends StatefulWidget {
  const _IdentityProposal({
    required this.api,
    required this.practiceId,
    required this.picks,
    required this.edge,
    required this.onAccessLost,
  });

  final RegistryApi api;
  final String practiceId;
  final List<Record> picks;
  final Record? edge;
  final ValueChanged<RegistryFailure> onAccessLost;

  @override
  State<_IdentityProposal> createState() => _IdentityProposalState();
}

class _IdentityProposalState extends State<_IdentityProposal> {
  final evidence = TextEditingController();
  String? reason;
  String? error;
  var requestKey = newRequestKey();
  bool busy = false;

  @override
  void dispose() {
    evidence.dispose();
    super.dispose();
  }

  Future<void> _submit() async {
    final notifyAccessLost = widget.onAccessLost;
    setState(() {
      busy = true;
      error = null;
    });
    try {
      final edge = widget.edge;
      final result = await widget.api.call('open_review', {
        'practice_id': widget.practiceId,
        'kind': edge == null ? _link : _end,
        'proposed_action': {
          if (edge == null)
            'selections': widget.picks
                .map((row) => row['identity_selection'])
                .toList()
          else ...{
            'edge_id': edge['edge_id'],
            'expected_revision': edge['edge_revision'],
            'reason_code': reason,
          },
          'source_ref': evidence.text.trim(),
        },
      }, idempotencyKey: requestKey);
      if (mounted && ModalRoute.of(context)?.isCurrent == true) {
        Navigator.of(context).pop(result);
      }
    } on RegistryFailure catch (failure) {
      if (failure.accessLost) return notifyAccessLost(failure);
      if (!mounted) return;
      setState(() {
        busy = false;
        error = switch (failure.code) {
          'refresh_search' =>
            'The selection changed or expired. Search again and select both records.',
          'link_already_active' => 'These records already have an active link.',
          _ => failure.message,
        };
      });
    }
  }

  @override
  Widget build(BuildContext context) => AlertDialog(
    title: Text(
      widget.edge == null
          ? 'Propose a same-person link'
          : 'Propose ending the link',
    ),
    content: SizedBox(
      width: 640,
      child: SingleChildScrollView(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            _IdentitySides(parties: widget.picks),
            if (widget.edge != null)
              DropdownButtonFormField<String>(
                initialValue: reason,
                decoration: const InputDecoration(labelText: 'Ending reason'),
                items: [
                  for (final item in _endReasons.entries)
                    DropdownMenuItem(value: item.key, child: Text(item.value)),
                ],
                onChanged: busy
                    ? null
                    : (value) => setState(() {
                        reason = value;
                        requestKey = newRequestKey();
                      }),
              ),
            TextField(
              autofillHints: null,
              controller: evidence,
              enabled: !busy,
              onChanged: (_) => setState(() => requestKey = newRequestKey()),
              decoration: const InputDecoration(
                labelText: 'Evidence reference',
              ),
            ),
            if (error != null) Text(error!, semanticsLabel: 'Error: $error'),
          ],
        ),
      ),
    ),
    actions: [
      TextButton(
        onPressed: busy ? null : () => Navigator.of(context).pop(),
        child: const Text('Cancel'),
      ),
      FilledButton(
        onPressed:
            busy ||
                !_reference.hasMatch(evidence.text.trim()) ||
                (widget.edge != null && reason == null)
            ? null
            : _submit,
        child: const Text('Submit identity review'),
      ),
    ],
  );
}
