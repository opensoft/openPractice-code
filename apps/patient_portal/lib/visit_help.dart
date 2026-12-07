import 'package:material_ui/material_ui.dart';

class VisitHelp extends StatefulWidget {
  const VisitHelp({
    super.key,
    required this.schedulingPhone,
    required this.billingPhone,
    required this.callPractice,
    this.download,
  });

  final String schedulingPhone;
  final String billingPhone;
  final ValueChanged<Uri> callPractice;
  final Future<void> Function()? download;

  @override
  State<VisitHelp> createState() => _VisitHelpState();
}

enum _DownloadState { ready, downloading, started, failed }

class _VisitHelpState extends State<VisitHelp> {
  var _state = _DownloadState.ready;

  Future<void> _download() async {
    final download = widget.download;
    if (download == null || _state == _DownloadState.downloading) return;
    setState(() => _state = _DownloadState.downloading);
    var result = _DownloadState.started;
    try {
      await download();
    } catch (_) {
      result = _DownloadState.failed;
    }
    if (mounted) setState(() => _state = result);
  }

  Widget _contact(String service, String number) {
    final dial = number.replaceAll(RegExp(r'[\s().-]'), '');
    if (!RegExp(r'^\+?[0-9]{3,15}$').hasMatch(dial)) {
      return Text('The $service phone number is unavailable.');
    }
    return Wrap(
      crossAxisAlignment: WrapCrossAlignment.center,
      spacing: 8,
      children: [
        TextButton(
          onPressed: () => widget.callPractice(Uri(scheme: 'tel', path: dial)),
          child: Text('Call $service'),
        ),
        Text(number.trim()),
      ],
    );
  }

  @override
  Widget build(BuildContext context) {
    final status = switch (_state) {
      _DownloadState.ready => '',
      _DownloadState.downloading => 'Preparing your calendar entry.',
      _DownloadState.started => 'Calendar download started.',
      _DownloadState.failed =>
        'Calendar download failed. Try again or call scheduling.',
    };
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        if (widget.download != null) ...[
          OutlinedButton(
            // Keep keyboard focus while the download is in progress.
            onPressed: _download,
            child: const Text('Download calendar entry'),
          ),
          Semantics(liveRegion: true, child: Text(status)),
          const SizedBox(height: 24),
        ],
        Semantics(
          header: true,
          child: Text(
            'Practice help',
            style: Theme.of(context).textTheme.titleLarge,
          ),
        ),
        _contact('scheduling', widget.schedulingPhone),
        _contact('billing', widget.billingPhone),
      ],
    );
  }
}
