import 'package:material_ui/material_ui.dart';

class HealthLincLink extends StatelessWidget {
  const HealthLincLink({super.key, this.destination, required this.navigate});

  final String? destination;
  final ValueChanged<Uri> navigate;

  @override
  Widget build(BuildContext context) {
    final value = destination;
    if (value == null || value.contains(RegExp(r'[\x00-\x20\x7f\\]'))) {
      return const SizedBox.shrink();
    }
    final uri = Uri.tryParse(value);
    if (uri == null ||
        uri.scheme != 'https' ||
        uri.host.isEmpty ||
        uri.userInfo.isNotEmpty ||
        uri.hasQuery ||
        uri.hasFragment) {
      return const SizedBox.shrink();
    }
    return TextButton(
      onPressed: () => navigate(uri),
      child: const Text('Open HealthLinc'),
    );
  }
}
