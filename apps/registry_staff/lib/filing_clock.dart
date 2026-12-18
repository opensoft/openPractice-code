import 'dart:async';

import 'package:material_ui/material_ui.dart';

/// The server measures the filing window. The device only measures elapsed time.
class FilingClock extends StatefulWidget {
  const FilingClock({
    required this.deadline,
    required this.seconds,
    required this.elapsed,
    super.key,
  });

  final String? deadline;
  final int? seconds;
  final Stopwatch elapsed;

  @override
  State<FilingClock> createState() => _FilingClockState();
}

class _FilingClockState extends State<FilingClock> {
  Timer? timer;
  late int left;

  @override
  void initState() {
    super.initState();
    final seconds = widget.seconds ?? 0;
    final start = seconds - widget.elapsed.elapsed.inSeconds;
    left = start;
    if (start > 0 && widget.deadline != null) {
      timer = Timer.periodic(const Duration(seconds: 1), (tick) {
        final measured = seconds - widget.elapsed.elapsed.inSeconds;
        final counted = start - tick.tick;
        setState(() => left = measured < counted ? measured : counted);
        if (left <= 0) tick.cancel();
      });
    }
  }

  @override
  void dispose() {
    timer?.cancel();
    super.dispose();
  }

  String _remaining() {
    if (left <= 0) return 'Filing deadline reached';
    final time = Duration(seconds: left);
    final parts = [
      if (time.inDays > 0) '${time.inDays}d',
      if (time.inHours > 0) '${time.inHours % 24}h',
      '${time.inMinutes % 60}m',
      '${(left % 60).toString().padLeft(2, '0')}s left',
    ];
    return parts.join(' ');
  }

  @override
  Widget build(BuildContext context) {
    final deadline = widget.deadline;
    if (deadline == null || widget.seconds == null) {
      return const Text(
        'Filing deadline unavailable. Check the payer agreement.',
      );
    }
    final utc = deadline.replaceFirst('T', ' ').replaceFirst('Z', ' UTC');
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text('File by $utc'),
        Text(
          _remaining(),
          style: TextStyle(
            fontWeight: FontWeight.w600,
            color: left <= 0 ? Theme.of(context).colorScheme.error : null,
          ),
        ),
      ],
    );
  }
}
