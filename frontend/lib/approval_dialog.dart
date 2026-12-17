// Approval dialog for tool calls that need the user's consent (roadmap 3.4).
//
// The backend pauses the agent and sends an SSE `approval_required` event;
// the user approves or denies here and the app posts the decision to
// `POST /approvals/{id}`. The dialog closes itself when the request expires
// or when the backend reports the request as resolved.

import 'dart:async';

import 'package:material_ui/material_ui.dart';

class ApprovalRequest {
  final String id;
  final String callId;
  final String toolName;
  final String risk;
  final String reason;
  final String arguments;
  final int expiresInSeconds;

  const ApprovalRequest({
    required this.id,
    required this.callId,
    required this.toolName,
    required this.risk,
    required this.reason,
    required this.arguments,
    required this.expiresInSeconds,
  });

  /// Parses an `approval_required` event; returns null if it is malformed.
  static ApprovalRequest? fromEvent(Map<String, dynamic> event) {
    final id = event['id'];
    final name = event['name'];
    if (id is! String || id.isEmpty || name is! String || name.isEmpty) {
      return null;
    }
    final expires = event['expires_in_s'];
    return ApprovalRequest(
      id: id,
      callId: event['call_id']?.toString() ?? '',
      toolName: name,
      risk: event['risk']?.toString() ?? 'unknown',
      reason: event['reason']?.toString() ?? '',
      arguments: event['arguments']?.toString() ?? '',
      expiresInSeconds: expires is int && expires > 0 ? expires : 120,
    );
  }

  /// Human-readable reason for the policy rule ("risk:medium", "tool:x", ...).
  String get reasonText {
    final separator = reason.indexOf(':');
    if (separator < 0) return reason;
    final kind = reason.substring(0, separator);
    final value = reason.substring(separator + 1);
    return switch (kind) {
      'risk' => 'The tool is $value-risk.',
      'tool' => 'A rule requires approval for this tool.',
      'permission' => 'A rule requires approval for permission "$value".',
      'action' => value == 'delete_document'
          ? 'Deleting a document removes it and all its files permanently.'
          : 'This action needs your approval.',
      _ => reason,
    };
  }
}

/// Shows the dialog. Returns true (approve), false (deny) or null when it
/// closed without a decision (timeout or resolved elsewhere).
Future<bool?> showApprovalDialog(
  BuildContext context,
  ApprovalRequest request, {
  Future<void>? resolved,
}) {
  return showDialog<bool>(
    context: context,
    barrierDismissible: false,
    builder: (_) => ApprovalDialog(request: request, resolved: resolved),
  );
}

class ApprovalDialog extends StatefulWidget {
  final ApprovalRequest request;
  final Future<void>? resolved;

  const ApprovalDialog({super.key, required this.request, this.resolved});

  @override
  State<ApprovalDialog> createState() => _ApprovalDialogState();
}

class _ApprovalDialogState extends State<ApprovalDialog> {
  late int _secondsLeft = widget.request.expiresInSeconds;
  Timer? _timer;
  bool _closed = false;

  @override
  void initState() {
    super.initState();
    _timer = Timer.periodic(const Duration(seconds: 1), (_) {
      if (_secondsLeft <= 1) {
        _close(null);
      } else {
        setState(() => _secondsLeft -= 1);
      }
    });
    widget.resolved?.then((_) => _close(null));
  }

  void _close(bool? decision) {
    if (_closed || !mounted) return;
    _closed = true;
    _timer?.cancel();
    Navigator.of(context).pop(decision);
  }

  @override
  void dispose() {
    _timer?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final request = widget.request;
    return AlertDialog(
      title: Text('Allow "${request.toolName}" to run?'),
      content: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 520, maxHeight: 360),
        child: SingleChildScrollView(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text('SOLOMON wants to run this tool. ${request.reasonText}'),
              const SizedBox(height: 4),
              Text('Risk level: ${request.risk}'),
              const SizedBox(height: 12),
              const Text('Arguments'),
              const SizedBox(height: 4),
              Container(
                width: double.infinity,
                padding: const EdgeInsets.all(10),
                decoration: BoxDecoration(
                  color: const Color(0xFF121A22),
                  borderRadius: BorderRadius.circular(8),
                ),
                child: SelectableText(
                  request.arguments,
                  style: const TextStyle(
                    fontFamily: 'monospace',
                    fontSize: 12,
                    color: Color(0xFFE1E8F2),
                  ),
                ),
              ),
              const SizedBox(height: 12),
              Text(
                'Denied automatically in $_secondsLeft s.',
                key: const Key('approval-countdown'),
              ),
            ],
          ),
        ),
      ),
      actions: [
        TextButton(onPressed: () => _close(false), child: const Text('Deny')),
        FilledButton(
          onPressed: () => _close(true),
          child: const Text('Allow once'),
        ),
      ],
    );
  }
}
