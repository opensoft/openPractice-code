import 'package:material_ui/material_ui.dart';

typedef Json = Map<String, dynamic>;
typedef PortalTransport =
    Future<PortalPage> Function(PortalCommand?, List<String>);

class PortalCommand {
  final String label;
  final String key;
  PortalCommand.parse(Json data)
    : label = data['label'] as String,
      key = data['key'] as String;
}

class PatientChoice {
  final String ref;
  final String label;
  final bool checked;
  PatientChoice.parse(Json data)
    : ref = data['ref'] as String,
      label = data['label'] as String,
      checked = data['checked'] as bool;
}

List<T> _items<T>(Json data, String key, T Function(Json) read) =>
    (data[key] as List).cast<Json>().map(read).toList(growable: false);

class PortalSection {
  final String heading;
  final List<String> lines;
  final List<PatientChoice> choices;
  final List<PortalCommand> actions;
  PortalSection.parse(Json data)
    : heading = data['heading'] as String,
      lines = (data['lines'] as List).cast<String>(),
      actions = _items(data, 'actions', PortalCommand.parse),
      choices = _items(data, 'choices', PatientChoice.parse);
}

class PortalPage {
  final String heading;
  final String message;
  final List<PortalCommand> navigation;
  final List<PortalSection> sections;
  PortalPage.parse(Json data)
    : heading = data['heading'] as String,
      message = data['message'] as String,
      navigation = _items(data, 'navigation', PortalCommand.parse),
      sections = _items(data, 'sections', PortalSection.parse) {
    if (data['version'] != 1)
      throw const FormatException('Unsupported portal version.');
  }
}

class PortalApp extends StatelessWidget {
  final PortalTransport transport;
  const PortalApp({super.key, required this.transport});
  @override
  Widget build(BuildContext context) => MaterialApp(
    title: 'openPractice',
    debugShowCheckedModeBanner: false,
    theme: ThemeData(
      useMaterial3: true,
      colorScheme: ColorScheme.fromSeed(seedColor: const Color(0xff006b60)),
      scaffoldBackgroundColor: const Color(0xfff3f7f6),
    ),
    home: _Portal(transport: transport),
  );
}

class _Portal extends StatefulWidget {
  final PortalTransport transport;
  const _Portal({required this.transport});
  @override
  State<_Portal> createState() => _PortalState();
}

class _PortalState extends State<_Portal> {
  PortalPage? page;
  bool failed = false;
  bool busy = false;
  final scroll = ScrollController();

  @override
  void initState() {
    super.initState();
    load(null, const []);
  }

  @override
  void dispose() {
    scroll.dispose();
    super.dispose();
  }

  Future<void> load(PortalCommand? command, List<String> refs) async {
    if (busy) return;
    setState(() {
      busy = true;
      failed = false;
    });
    try {
      final next = await widget.transport(command, refs);
      if (!mounted) return;
      if (page?.heading != next.heading && scroll.hasClients) scroll.jumpTo(0);
      setState(() {
        page = next;
        busy = false;
      });
    } catch (_) {
      // A missing reply may follow a successful write. Reload without replaying it.
      if (mounted)
        setState(() {
          page = null;
          failed = true;
          busy = false;
        });
    }
  }

  @override
  Widget build(BuildContext context) {
    final current = page;
    final theme = Theme.of(context);
    return Scaffold(
      body: SafeArea(
        child: Align(
          alignment: Alignment.topCenter,
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 1000),
            child: SingleChildScrollView(
              controller: scroll,
              padding: const EdgeInsets.all(18),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Wrap(
                    spacing: 16,
                    crossAxisAlignment: WrapCrossAlignment.center,
                    children: [
                      Text(
                        'openPractice',
                        style: theme.textTheme.titleLarge?.copyWith(
                          color: theme.colorScheme.primary,
                          fontWeight: FontWeight.w700,
                        ),
                      ),
                      if (current != null)
                        for (final action in current.navigation)
                          TextButton(
                            onPressed: busy
                                ? null
                                : () => load(action, const []),
                            child: Text(action.label),
                          ),
                    ],
                  ),
                  const SizedBox(height: 16),
                  const Text(
                    'Cedar Grove  ·  v0.3.0  ·  Synthetic data only  ·  Changes are saved',
                  ),
                  const SizedBox(height: 18),
                  if (busy) const LinearProgressIndicator(),
                  if (failed) ...[
                    const Text(
                      'This page expired or the connection was interrupted. Check your saved changes before trying again.',
                    ),
                    FilledButton(
                      onPressed: () => load(null, const []),
                      child: const Text('Reload portal'),
                    ),
                  ],
                  if (current != null) ...[
                    Semantics(
                      header: true,
                      container: true,
                      child: Text(
                        current.heading,
                        style: theme.textTheme.headlineMedium,
                      ),
                    ),
                    if (current.message.isNotEmpty)
                      Semantics(
                        liveRegion: true,
                        child: Padding(
                          padding: const EdgeInsets.symmetric(vertical: 12),
                          child: Text(
                            current.message,
                            style: theme.textTheme.titleMedium,
                          ),
                        ),
                      ),
                    const SizedBox(height: 16),
                    LayoutBuilder(
                      builder: (context, limits) {
                        final width = limits.maxWidth;
                        return Wrap(
                          spacing: 16,
                          runSpacing: 16,
                          children: [
                            for (final section in current.sections)
                              SizedBox(
                                width:
                                    width < 750 || current.sections.length == 1
                                    ? width
                                    : (width - 16) / 2,
                                child: _Card(
                                  key: ObjectKey(section),
                                  section: section,
                                  busy: busy,
                                  submit: load,
                                ),
                              ),
                          ],
                        );
                      },
                    ),
                  ],
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}

class _Card extends StatefulWidget {
  final PortalSection section;
  final bool busy;
  final void Function(PortalCommand, List<String>) submit;
  const _Card({
    super.key,
    required this.section,
    required this.busy,
    required this.submit,
  });

  @override
  State<_Card> createState() => _CardState();
}

class _CardState extends State<_Card> {
  late final selected = {
    for (final item in widget.section.choices)
      if (item.checked) item.ref,
  };

  @override
  Widget build(BuildContext context) {
    final section = widget.section;
    final disabled =
        widget.busy || (section.choices.isNotEmpty && selected.isEmpty);
    return Card(
      semanticContainer: false,
      color: Colors.white,
      margin: EdgeInsets.zero,
      elevation: 0,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(18),
        side: const BorderSide(color: Color(0xffdbe6e2)),
      ),
      child: Padding(
        padding: const EdgeInsets.all(20),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Semantics(
              header: true,
              container: true,
              child: Text(
                section.heading,
                style: Theme.of(context).textTheme.titleLarge,
              ),
            ),
            for (final line in section.lines)
              Padding(
                padding: const EdgeInsets.only(top: 8),
                child: Text(line),
              ),
            for (final choice in section.choices)
              CheckboxListTile(
                controlAffinity: ListTileControlAffinity.leading,
                contentPadding: EdgeInsets.zero,
                title: Text(choice.label),
                value: selected.contains(choice.ref),
                onChanged: widget.busy
                    ? null
                    : (value) => setState(() {
                        if (value == true) {
                          selected.add(choice.ref);
                        } else {
                          selected.remove(choice.ref);
                        }
                      }),
              ),
            if (section.actions.isNotEmpty) const SizedBox(height: 14),
            Wrap(
              spacing: 8,
              runSpacing: 6,
              children: [
                for (final action in section.actions)
                  FilledButton(
                    onPressed: disabled
                        ? null
                        : () => widget.submit(action, selected.toList()),
                    child: Text(action.label),
                  ),
              ],
            ),
          ],
        ),
      ),
    );
  }
}
