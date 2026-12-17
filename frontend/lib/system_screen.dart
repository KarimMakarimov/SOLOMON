// System screen: health of every SOLOMON component (roadmap 4.5).
//
// Reads `GET /system/status` every 5 s while the screen is open. Each
// component has the same shape: id, title, state (ok / warning / error /
// unknown), a one-line summary and details.

import 'dart:async';
import 'dart:convert';

import 'package:http/http.dart' as http;
import 'package:material_ui/material_ui.dart';

import 'api_auth.dart';

class ComponentStatus {
  final String id;
  final String title;
  final String state;
  final String summary;
  final Map<String, dynamic> details;

  const ComponentStatus({
    required this.id,
    required this.title,
    required this.state,
    required this.summary,
    this.details = const {},
  });

  factory ComponentStatus.fromJson(Map<String, dynamic> json) {
    final details = json['details'];
    return ComponentStatus(
      id: json['id']?.toString() ?? '',
      title: json['title']?.toString() ?? json['id']?.toString() ?? '?',
      state: _knownState(json['state']),
      summary: json['summary']?.toString() ?? '',
      details: details is Map ? Map<String, dynamic>.from(details) : const {},
    );
  }
}

class SystemStatus {
  final String status;
  final DateTime? checkedAt;
  final List<ComponentStatus> components;

  const SystemStatus({
    required this.status,
    required this.checkedAt,
    required this.components,
  });

  factory SystemStatus.fromJson(Map<String, dynamic> json) {
    final components = json['components'];
    return SystemStatus(
      status: _knownState(json['status']),
      checkedAt: DateTime.tryParse(json['checked_at']?.toString() ?? ''),
      components: components is List
          ? components
                .whereType<Map>()
                .map(
                  (item) =>
                      ComponentStatus.fromJson(Map<String, dynamic>.from(item)),
                )
                .toList()
          : const [],
    );
  }
}

String _knownState(Object? value) {
  const states = {'ok', 'warning', 'error', 'unknown'};
  final text = value?.toString() ?? '';
  return states.contains(text) ? text : 'unknown';
}

/// Details as `name: value` lines; nested maps become `outer.inner`.
List<MapEntry<String, String>> flattenDetails(
  Map<String, dynamic> details, [
  String prefix = '',
]) {
  final lines = <MapEntry<String, String>>[];
  for (final entry in details.entries) {
    final name = prefix.isEmpty ? entry.key : '$prefix.${entry.key}';
    final value = entry.value;
    if (value is Map && value.isNotEmpty) {
      lines.addAll(flattenDetails(Map<String, dynamic>.from(value), name));
    } else if (value is List) {
      lines.add(MapEntry(name, value.isEmpty ? '—' : value.join(', ')));
    } else {
      lines.add(
        MapEntry(
          name,
          value == null || (value is Map) ? '—' : value.toString(),
        ),
      );
    }
  }
  return lines;
}

Color stateColor(String state) => switch (state) {
  'ok' => const Color(0xFF66D9AE),
  'warning' => const Color(0xFFFFB86C),
  'error' => const Color(0xFFFF6B6B),
  _ => const Color(0xFF8D9AAE),
};

IconData stateIcon(String state) => switch (state) {
  'ok' => Icons.check_circle,
  'warning' => Icons.warning_amber_rounded,
  'error' => Icons.error,
  _ => Icons.help_outline,
};

class SystemStatusApi {
  static const String baseUrl = 'http://127.0.0.1:8001';

  static Future<SystemStatus> fetch() async {
    final response = await ApiAuth.instance
        .send(
          (auth) =>
              http.get(Uri.parse('$baseUrl/system/status'), headers: auth),
        )
        .timeout(const Duration(seconds: 15));
    if (response.statusCode == 401) {
      throw Exception(ApiAuth.instance.missingTokenHint());
    }
    if (response.statusCode != 200) {
      throw Exception('HTTP ${response.statusCode}');
    }
    final decoded = jsonDecode(response.body);
    if (decoded is! Map) {
      throw const FormatException('Unexpected status response.');
    }
    return SystemStatus.fromJson(Map<String, dynamic>.from(decoded));
  }
}

class SystemScreen extends StatefulWidget {
  final Future<SystemStatus> Function() fetch;
  final Duration refreshEvery;

  const SystemScreen({
    super.key,
    this.fetch = SystemStatusApi.fetch,
    this.refreshEvery = const Duration(seconds: 5),
  });

  @override
  State<SystemScreen> createState() => _SystemScreenState();
}

class _SystemScreenState extends State<SystemScreen> {
  SystemStatus? _status;
  String? _error;
  bool _loading = false;
  Timer? _timer;

  @override
  void initState() {
    super.initState();
    _refresh();
    _timer = Timer.periodic(widget.refreshEvery, (_) => _refresh());
  }

  @override
  void dispose() {
    _timer?.cancel();
    super.dispose();
  }

  Future<void> _refresh() async {
    if (_loading) return;
    setState(() => _loading = true);
    try {
      final status = await widget.fetch();
      if (!mounted) return;
      setState(() {
        _status = status;
        _error = null;
      });
    } catch (error) {
      if (!mounted) return;
      setState(() => _error = error.toString());
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFF0B0F15),
      appBar: AppBar(
        backgroundColor: const Color(0xFF0D1118),
        foregroundColor: Colors.white,
        title: const Row(
          children: [
            Icon(Icons.monitor_heart_outlined, color: Color(0xFF9AA9FF)),
            SizedBox(width: 12),
            Text('System Status'),
          ],
        ),
        actions: [
          IconButton(
            tooltip: 'Refresh',
            onPressed: _loading ? null : _refresh,
            icon: const Icon(Icons.refresh),
          ),
          const SizedBox(width: 8),
        ],
      ),
      body: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 1100),
          child: ListView(
            padding: const EdgeInsets.all(26),
            children: [
              _buildOverview(),
              const SizedBox(height: 18),
              if (_status != null)
                for (final component in _status!.components)
                  _buildComponent(component),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildOverview() {
    final status = _status;
    final String state;
    final String text;
    if (_error != null) {
      state = 'error';
      text = 'The API is not reachable: $_error';
    } else if (status == null) {
      state = 'unknown';
      text = 'Checking…';
    } else {
      state = status.status;
      text = switch (state) {
        'ok' => 'All components are working.',
        'warning' => 'SOLOMON works, but some components need attention.',
        _ => 'Some components are not working.',
      };
    }
    final checked = status?.checkedAt?.toLocal();
    return Container(
      padding: const EdgeInsets.all(18),
      decoration: BoxDecoration(
        color: const Color(0xFF151C28),
        borderRadius: BorderRadius.circular(16),
        border: Border.all(color: stateColor(state).withValues(alpha: 0.5)),
      ),
      child: Row(
        children: [
          Icon(stateIcon(state), color: stateColor(state), size: 30),
          const SizedBox(width: 14),
          Expanded(
            child: Text(
              text,
              style: const TextStyle(
                color: Color(0xFFE8EDF7),
                fontSize: 16,
                fontWeight: FontWeight.w600,
              ),
            ),
          ),
          if (checked != null)
            Text(
              'Checked ${_twoDigits(checked.hour)}:${_twoDigits(checked.minute)}:${_twoDigits(checked.second)}'
              '${_error != null ? ' (last good)' : ''}',
              style: const TextStyle(color: Color(0xFF8D9AAE), fontSize: 12),
            ),
        ],
      ),
    );
  }

  Widget _buildComponent(ComponentStatus component) {
    final details = flattenDetails(component.details);
    return Padding(
      padding: const EdgeInsets.only(bottom: 12),
      child: Material(
        color: const Color(0xFF171F2B),
        clipBehavior: Clip.antiAlias,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(14),
          side: const BorderSide(color: Color(0xFF2B3544)),
        ),
        child: ExpansionTile(
          key: PageStorageKey('status-${component.id}'),
          leading: Icon(
            stateIcon(component.state),
            color: stateColor(component.state),
          ),
          title: Text(
            component.title,
            style: const TextStyle(
              color: Color(0xFFE8EDF7),
              fontWeight: FontWeight.w600,
            ),
          ),
          subtitle: Text(
            component.summary,
            style: const TextStyle(color: Color(0xFF9EADC0), fontSize: 12),
          ),
          childrenPadding: const EdgeInsets.fromLTRB(56, 0, 18, 14),
          children: [
            for (final line in details)
              Padding(
                padding: const EdgeInsets.symmetric(vertical: 2),
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    SizedBox(
                      width: 260,
                      child: Text(
                        line.key,
                        style: const TextStyle(
                          color: Color(0xFF7F8B9F),
                          fontSize: 12,
                        ),
                      ),
                    ),
                    Expanded(
                      child: Text(
                        line.value,
                        style: const TextStyle(
                          color: Color(0xFFD5DCE8),
                          fontSize: 12,
                        ),
                      ),
                    ),
                  ],
                ),
              ),
          ],
        ),
      ),
    );
  }
}

String _twoDigits(int value) => value.toString().padLeft(2, '0');
