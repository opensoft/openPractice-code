import 'dart:typed_data';

import 'package:material_ui/material_ui.dart';

typedef CalendarDownload = ({
  Future<Uint8List> Function() load,
  ValueChanged<Uint8List> save,
});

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
  final CalendarDownload? download;

  @override
  State<VisitHelp> createState() => _VisitHelpState();
}

enum _DownloadState { ready, downloading, started, failed }

class _VisitHelpState extends State<VisitHelp> {
  var _state = _DownloadState.ready;
  var _downloadGeneration = 0;

  @override
  void didUpdateWidget(VisitHelp oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.download != widget.download) {
      _downloadGeneration++;
      _state = _DownloadState.ready;
    }
  }

  Future<void> _download() async {
    final download = widget.download;
    if (download == null || _state == _DownloadState.downloading) return;
    final generation = _downloadGeneration;
    setState(() => _state = _DownloadState.downloading);
    // A fast repeat can finish in the same frame. Let the live region
    // show the pending state before publishing the same outcome again.
    final preparing = WidgetsBinding.instance.endOfFrame;
    var result = _DownloadState.started;
    try {
      final attachment = await download.load();
      if (!mounted || generation != _downloadGeneration) return;
      download.save(attachment);
    } catch (_) {
      result = _DownloadState.failed;
    }
    await preparing;
    if (mounted && generation == _downloadGeneration) {
      setState(() => _state = result);
    }
  }

  Uri? _phone(String number) {
    final dial = number.replaceAll(RegExp(r'[\s().-]'), '');
    if (!RegExp(r'^\+?[0-9]{3,15}$').hasMatch(dial)) return null;
    return Uri(scheme: 'tel', path: dial);
  }

  Widget _contact(String service, String number, Uri? destination) {
    if (destination == null) {
      return Text('The $service phone number is unavailable.');
    }
    return Wrap(
      crossAxisAlignment: WrapCrossAlignment.center,
      spacing: 8,
      children: [
        TextButton(
          onPressed: () => widget.callPractice(destination),
          child: Text('Call $service'),
        ),
        Text(number.trim()),
      ],
    );
  }

  @override
  Widget build(BuildContext context) {
    final scheduling = _phone(widget.schedulingPhone);
    final status = switch (_state) {
      _DownloadState.ready => '',
      _DownloadState.downloading => 'Preparing your calendar entry.',
      _DownloadState.started => 'Calendar download started.',
      _DownloadState.failed =>
        scheduling == null
            ? 'Calendar download failed. Try again.'
            : 'Calendar download failed. Try again or call scheduling.',
    };
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        if (widget.download != null) ...[
          OutlinedButton(
            // Keep keyboard focus while the download is in progress.
            // Keep the visible pending button inert until the result paints.
            onPressed: _state == _DownloadState.downloading ? () {} : _download,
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
        _contact('scheduling', widget.schedulingPhone, scheduling),
        _contact('billing', widget.billingPhone, _phone(widget.billingPhone)),
      ],
    );
  }
}
