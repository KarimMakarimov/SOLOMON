// ignore_for_file: deprecated_member_use

import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart' as legacy;
import 'package:material_ui/material_ui.dart';
import 'package:flutter_markdown_plus/flutter_markdown_plus.dart';
import 'package:markdown_code_blocks/markdown_code_blocks.dart';
import 'package:http/http.dart' as http;
import 'package:file_picker/file_picker.dart';

import 'api_auth.dart';
import 'approval_dialog.dart';
import 'documents_api.dart';
import 'documents_screen.dart';
import 'model_error.dart';
import 'system_screen.dart';

// ============================================================
// API CLIENT
// ============================================================

class SolomonApi {
  static const String baseUrl = 'http://127.0.0.1:8001';

  static const Map<String, String> headers = {
    'Content-Type': 'application/json',
  };

  static String errorMessage(http.Response response) {
    if (response.statusCode == 401) {
      return ApiAuth.instance.missingTokenHint();
    }
    try {
      final body = jsonDecode(response.body);
      return body['detail']?.toString() ?? response.body;
    } catch (_) {
      return response.body;
    }
  }

  static Future<List<dynamic>> getChats() async {
    final response = await ApiAuth.instance
        .send((auth) => http.get(Uri.parse('$baseUrl/chats'), headers: auth))
        .timeout(const Duration(seconds: 15));

    if (response.statusCode != 200) {
      throw Exception(errorMessage(response));
    }

    return jsonDecode(response.body) as List<dynamic>;
  }

  /// Ask the backend to stop a running task (roadmap 5.5). It stops at its
  /// next model turn or tool call; the stream then ends with TASK_CANCELLED.
  /// A task that already ended answers 409, which is not an error here.
  static Future<void> cancelTask(String taskId) async {
    final response = await ApiAuth.instance
        .send(
          (auth) => http.post(
            Uri.parse('$baseUrl/tasks/${Uri.encodeComponent(taskId)}/cancel'),
            headers: {...headers, ...auth},
          ),
        )
        .timeout(const Duration(seconds: 15));

    if (response.statusCode != 200 && response.statusCode != 409) {
      throw Exception(errorMessage(response));
    }
  }

  static Future<int> createChat() async {
    final response = await ApiAuth.instance
        .send(
          (auth) => http.post(
            Uri.parse('$baseUrl/chats'),
            headers: {...headers, ...auth},
          ),
        )
        .timeout(const Duration(seconds: 15));

    if (response.statusCode != 200) {
      throw Exception(errorMessage(response));
    }

    final data = jsonDecode(response.body);
    return data['id'] as int;
  }

  static Future<List<dynamic>> getMessages(int chatId) async {
    final response = await ApiAuth.instance
        .send(
          (auth) => http.get(
            Uri.parse('$baseUrl/chats/$chatId/messages'),
            headers: auth,
          ),
        )
        .timeout(const Duration(seconds: 15));

    if (response.statusCode != 200) {
      throw Exception(errorMessage(response));
    }

    return jsonDecode(response.body) as List<dynamic>;
  }

  static Future<void> renameChat(int chatId, String title) async {
    final response = await ApiAuth.instance
        .send(
          (auth) => http.patch(
            Uri.parse('$baseUrl/chats/$chatId'),
            headers: {...headers, ...auth},
            body: jsonEncode({'title': title}),
          ),
        )
        .timeout(const Duration(seconds: 15));

    if (response.statusCode != 200) {
      throw Exception(errorMessage(response));
    }
  }

  static Future<void> deleteChat(int chatId) async {
    final response = await ApiAuth.instance
        .send(
          (auth) =>
              http.delete(Uri.parse('$baseUrl/chats/$chatId'), headers: auth),
        )
        .timeout(const Duration(seconds: 15));

    if (response.statusCode != 200) {
      throw Exception(errorMessage(response));
    }
  }

  // ----------------------------------------------------------
  // APPROVALS
  // ----------------------------------------------------------

  /// Approves or denies a pending tool call (SSE `approval_required`).
  static Future<void> decideApproval(
    String approvalId, {
    required bool approve,
  }) async {
    final response = await ApiAuth.instance
        .send(
          (auth) => http.post(
            Uri.parse('$baseUrl/approvals/${Uri.encodeComponent(approvalId)}'),
            headers: {...headers, ...auth},
            body: jsonEncode({'decision': approve ? 'approve' : 'deny'}),
          ),
        )
        .timeout(const Duration(seconds: 10));

    if (response.statusCode != 200) {
      throw Exception(errorMessage(response));
    }
  }

  // ----------------------------------------------------------
  // SSE STREAM READER
  // ----------------------------------------------------------

  static Future<String> _readStream(
    http.Request Function(Map<String, String> auth) buildRequest, {
    required void Function(String token) onToken,
    void Function(Map<String, dynamic> event)? onEvent,
  }) async {
    final httpClient = http.Client();

    try {
      final response = await ApiAuth.instance
          .send((auth) => httpClient.send(buildRequest(auth)))
          .timeout(const Duration(seconds: 30));

      if (response.statusCode == 401) {
        throw Exception(ApiAuth.instance.missingTokenHint());
      }
      if (response.statusCode != 200) {
        final body = await response.stream.bytesToString();
        throw ModelError.fromBody(body) ??
            Exception('HTTP ${response.statusCode}: $body');
      }

      final answer = StringBuffer();
      bool completed = false;

      // Decode incoming bytes and split them into SSE lines.
      await for (final line
          in response.stream
              .transform(utf8.decoder)
              .transform(const LineSplitter())
              .timeout(const Duration(minutes: 5))) {
        if (!line.startsWith('data:')) {
          continue;
        }

        final payload = line.substring(5).trim();

        if (payload.isEmpty) {
          continue;
        }

        final event = jsonDecode(payload) as Map<String, dynamic>;
        onEvent?.call(event);

        // Append the next generated token.
        final token = event['token'];

        if (token is String && token.isNotEmpty) {
          answer.write(token);
          onToken(token);
        }

        // Handle critical backend errors.
        if (event['type'] == 'error') {
          throw ModelError.fromEvent(event);
        }

        // The model and database operation are complete.
        if (event['done'] == true) {
          completed = true;
          break;
        }
      }

      if (!completed) {
        throw Exception('Streaming connection ended before completion.');
      }

      return answer.toString();
    } finally {
      httpClient.close();
    }
  }

  // ----------------------------------------------------------
  // PERSISTENT STREAMING
  // ----------------------------------------------------------

  static Future<String> streamPersistentMessage(
    int chatId,
    String content, {
    List<String> documentIds = const [],
    required void Function(String token) onToken,
    void Function(Map<String, dynamic> event)? onEvent,
  }) async {
    http.Request build(Map<String, String> auth) {
      return http.Request(
          'POST',
          Uri.parse('$baseUrl/chats/$chatId/messages/stream'),
        )
        ..headers.addAll({...headers, ...auth})
        ..body = jsonEncode({'content': content, 'document_ids': documentIds});
    }

    return _readStream(build, onToken: onToken, onEvent: onEvent);
  }

  // ----------------------------------------------------------
  // TEMPORARY STREAMING
  // ----------------------------------------------------------

  static Future<String> streamTemporaryMessage(
    String content,
    List<Map<String, String>> history, {
    List<String> documentIds = const [],
    required void Function(String token) onToken,
    void Function(Map<String, dynamic> event)? onEvent,
  }) async {
    http.Request build(Map<String, String> auth) {
      return http.Request('POST', Uri.parse('$baseUrl/temporary-chat/stream'))
        ..headers.addAll({...headers, ...auth})
        ..body = jsonEncode({
          'content': content,
          'history': history,
          'document_ids': documentIds,
        });
    }

    return _readStream(build, onToken: onToken, onEvent: onEvent);
  }
}

// ============================================================
// DATA MODELS
// ============================================================

class ChatItem {
  final int id;
  final String title;

  ChatItem({required this.id, required this.title});

  factory ChatItem.fromJson(Map<String, dynamic> json) {
    return ChatItem(id: json['id'] as int, title: json['title'] as String);
  }
}

class ToolActivity {
  final String id;
  final String name;
  final Map<String, dynamic> arguments;
  final String status;
  final Map<String, dynamic>? result;
  final String? error;

  const ToolActivity({
    required this.id,
    required this.name,
    required this.arguments,
    this.status = 'running',
    this.result,
    this.error,
  });

  ToolActivity copyWith({
    String? status,
    Map<String, dynamic>? result,
    String? error,
  }) {
    return ToolActivity(
      id: id,
      name: name,
      arguments: arguments,
      status: status ?? this.status,
      result: result ?? this.result,
      error: error,
    );
  }
}

class ChatMessage {
  final String role;
  final String content;
  final List<ToolActivity> activities;
  final List<DocumentItem> attachments;
  final String? status;

  ChatMessage({
    required this.role,
    required this.content,
    this.activities = const [],
    this.attachments = const [],
    this.status,
  });
}

// ============================================================
// APPLICATION
// ============================================================

/// Model name from a `GET /health` body, or null if absent or malformed.
String? modelNameFromHealth(String body) {
  try {
    final decoded = jsonDecode(body);
    if (decoded is Map && decoded['model'] is String) {
      final name = (decoded['model'] as String).trim();
      return name.isEmpty ? null : name;
    }
  } catch (_) {
    // Older backends or malformed bodies: no model name.
  }
  return null;
}

void main() {
  runApp(const SolomonApp());
}

class SolomonApp extends StatelessWidget {
  const SolomonApp({super.key, this.initializeBackend = true});

  final bool initializeBackend;

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'SOLOMON',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        useMaterial3: true,
        brightness: Brightness.dark,
        scaffoldBackgroundColor: const Color(0xFF0B0F15),
        colorScheme: ColorScheme.fromSeed(
          seedColor: const Color(0xFF8999EF),
          brightness: Brightness.dark,
        ),
      ),
      builder: (context, child) {
        return MaterialUiCompatibilityBridge(child: child!);
      },
      home: SolomonHome(initializeBackend: initializeBackend),
    );
  }
}

// ============================================================
// HOME SCREEN
// ============================================================

class SolomonHome extends StatefulWidget {
  const SolomonHome({super.key, this.initializeBackend = true});

  final bool initializeBackend;

  @override
  State<SolomonHome> createState() => _SolomonHomeState();
}

class _SolomonHomeState extends State<SolomonHome> {
  final TextEditingController _controller = TextEditingController();
  final ScrollController _scrollController = ScrollController();

  List<ChatItem> _chats = [];
  List<ChatMessage> _messages = [];
  List<DocumentItem> _selectedDocuments = [];
  final Set<String> _downloadingWorkbookIds = {};
  // Completed when the backend reports an approval as resolved; closes its dialog.
  final Map<String, Completer<void>> _approvalResolvers = {};

  int? _activeChatId;

  bool _temporaryChat = false;
  bool _loading = true;
  bool _sending = false;
  // The running task's id, from the stream's plan event (5.5): lets the user stop it.
  String? _activeTaskId;
  bool _stopping = false;
  bool _backendAvailable = false;
  // Model reported by GET /health (llama-server's loaded model file).
  String? _modelName;
  bool _showDocuments = false;
  bool _showSystem = false;
  // Refreshes the header badge (roadmap 4.5); the start-up check runs once.
  Timer? _healthTimer;

  String? _connectionError;

  // ============================================================
  // INITIALIZATION
  // ============================================================

  @override
  void initState() {
    super.initState();

    if (widget.initializeBackend) {
      _initialize();
      _healthTimer = Timer.periodic(
        const Duration(seconds: 15),
        (_) => _refreshHealth(),
      );
    } else {
      _loading = false;
    }
  }

  @override
  void dispose() {
    _healthTimer?.cancel();
    _controller.dispose();
    _scrollController.dispose();
    super.dispose();
  }

  Future<void> _initialize() async {
    try {
      final response = await http
          .get(Uri.parse('${SolomonApi.baseUrl}/health'))
          .timeout(const Duration(seconds: 10));

      if (response.statusCode != 200) {
        throw Exception('Backend health check failed.');
      }
      final model = modelNameFromHealth(response.body);

      final chats = await SolomonApi.getChats();

      if (!mounted) return;

      setState(() {
        _chats = chats.map((item) => ChatItem.fromJson(item)).toList();
        _modelName = model;

        _backendAvailable = true;
        _loading = false;
        _connectionError = null;
      });
    } catch (error) {
      if (!mounted) return;

      setState(() {
        _backendAvailable = false;
        _loading = false;
        _connectionError = error.toString();
      });
    }
  }

  Future<void> _refreshChats() async {
    final result = await SolomonApi.getChats();

    if (!mounted) return;

    setState(() {
      _chats = result.map((item) => ChatItem.fromJson(item)).toList();
    });
  }

  // ============================================================
  // CHAT MANAGEMENT
  // ============================================================

  void _newChat() {
    if (_sending) return;

    setState(() {
      _showDocuments = false;
      _showSystem = false;
      _activeChatId = null;
      _messages.clear();
      _selectedDocuments.clear();
      _temporaryChat = false;
      _controller.clear();
    });
  }

  Future<void> _selectChat(ChatItem chat) async {
    if (_loading || _sending) return;

    setState(() {
      _showDocuments = false;
      _showSystem = false;
      _loading = true;
      _temporaryChat = false;
      _activeChatId = chat.id;
      _messages.clear();
      _selectedDocuments.clear();
    });

    try {
      final result = await SolomonApi.getMessages(chat.id);

      if (!mounted) return;

      setState(() {
        _messages = result.map((item) {
          return ChatMessage(
            role: item['role'] as String,
            content: item['content'] as String,
          );
        }).toList();

        _loading = false;
      });

      _scrollToBottom();
    } catch (error) {
      if (!mounted) return;

      setState(() {
        _loading = false;
      });

      _showError(error);
    }
  }

  void _toggleTemporary(bool value) {
    if (_sending) return;

    setState(() {
      _showDocuments = false;
      _showSystem = false;
      _temporaryChat = value;
      _activeChatId = null;
      _messages.clear();
      _selectedDocuments.clear();
      _controller.clear();
    });
  }

  void _openDocuments() {
    if (_sending) return;

    setState(() {
      _showDocuments = true;
      _showSystem = false;
    });
  }

  void _openSystem() {
    if (_sending) return;

    setState(() {
      _showDocuments = false;
      _showSystem = true;
    });
  }

  /// Keeps the header badge current: model loaded, restarting or down.
  Future<void> _refreshHealth() async {
    if (!mounted || _loading) return;
    if (!_backendAvailable) {
      // The API came back: load the chats as at start-up.
      await _initialize();
      return;
    }
    try {
      final response = await http
          .get(Uri.parse('${SolomonApi.baseUrl}/health'))
          .timeout(const Duration(seconds: 10));
      if (!mounted) return;
      setState(() {
        _backendAvailable = response.statusCode == 200;
        _modelName = _backendAvailable ? modelNameFromHealth(response.body) : null;
      });
    } catch (_) {
      if (!mounted) return;
      setState(() {
        _backendAvailable = false;
        _modelName = null;
      });
    }
  }

  // ============================================================
  // DOCUMENT ATTACHMENTS
  // ============================================================

  Future<void> _pickDocuments() async {
    if (_sending || !_backendAvailable) return;

    try {
      final documents = await DocumentsApi.getDocuments(limit: 100);
      if (!mounted) return;

      final draft = List<DocumentItem>.from(_selectedDocuments);
      final selected = await showDialog<List<DocumentItem>>(
        context: context,
        builder: (dialogContext) {
          return StatefulBuilder(
            builder: (context, setDialogState) {
              return AlertDialog(
                backgroundColor: const Color(0xFF191F29),
                title: Row(
                  children: [
                    const Expanded(child: Text('Attach documents')),
                    Text(
                      '${draft.length}/5',
                      style: const TextStyle(
                        color: Color(0xFF9AA9FF),
                        fontSize: 13,
                      ),
                    ),
                  ],
                ),
                content: SizedBox(
                  width: 520,
                  height: 420,
                  child: documents.isEmpty
                      ? const Center(
                          child: Text(
                            'Your document library is empty.\nUpload a document in Documents first.',
                            textAlign: TextAlign.center,
                            style: TextStyle(
                              color: Colors.white60,
                              height: 1.5,
                            ),
                          ),
                        )
                      : ListView.separated(
                          itemCount: documents.length,
                          separatorBuilder: (_, __) => const Divider(
                            height: 1,
                            color: Color(0xFF303846),
                          ),
                          itemBuilder: (context, index) {
                            final document = documents[index];
                            final ready =
                                document.processingStatus.toLowerCase() ==
                                'completed';
                            final isSelected = draft.any(
                              (item) => item.documentId == document.documentId,
                            );

                            return CheckboxListTile(
                              value: isSelected,
                              onChanged: !ready
                                  ? null
                                  : (checked) {
                                      setDialogState(() {
                                        if (checked == true) {
                                          if (draft.length >= 5) {
                                            ScaffoldMessenger.of(this.context)
                                                .showSnackBar(
                                                  const SnackBar(
                                                    content: Text(
                                                      'You can attach up to 5 documents per message.',
                                                    ),
                                                  ),
                                                );
                                            return;
                                          }
                                          if (!isSelected) draft.add(document);
                                        } else {
                                          draft.removeWhere(
                                            (item) =>
                                                item.documentId ==
                                                document.documentId,
                                          );
                                        }
                                      });
                                    },
                              controlAffinity: ListTileControlAffinity.leading,
                              activeColor: const Color(0xFF9AA9FF),
                              secondary: Icon(
                                _documentIcon(document.fileType),
                                color: ready
                                    ? const Color(0xFF9AA9FF)
                                    : Colors.white30,
                              ),
                              title: Text(
                                document.originalFilename,
                                maxLines: 1,
                                overflow: TextOverflow.ellipsis,
                                style: TextStyle(
                                  color: ready ? Colors.white : Colors.white38,
                                  fontSize: 13,
                                ),
                              ),
                              subtitle: Text(
                                ready
                                    ? _documentDetails(document)
                                    : 'Not ready · ${document.processingStatus}',
                                style: const TextStyle(
                                  color: Colors.white54,
                                  fontSize: 11,
                                ),
                              ),
                            );
                          },
                        ),
                ),
                actions: [
                  TextButton(
                    onPressed: () => Navigator.pop(dialogContext),
                    child: const Text('Cancel'),
                  ),
                  FilledButton(
                    onPressed: () => Navigator.pop(
                      dialogContext,
                      List<DocumentItem>.from(draft),
                    ),
                    child: Text('Attach (${draft.length})'),
                  ),
                ],
              );
            },
          );
        },
      );

      if (selected != null && mounted) {
        setState(() => _selectedDocuments = selected);
      }
    } catch (error) {
      _showError('Could not load document library: $error');
    }
  }

  IconData _documentIcon(String fileType) {
    return switch (fileType.toLowerCase()) {
      'pdf' => Icons.picture_as_pdf_outlined,
      'docx' => Icons.description_outlined,
      'pptx' => Icons.slideshow_outlined,
      'xlsx' => Icons.table_chart_outlined,
      _ => Icons.insert_drive_file_outlined,
    };
  }

  String _documentDetails(DocumentItem document) {
    final type = document.fileType.toUpperCase();
    if (document.pageCount > 0) {
      return '$type · ${document.pageCount} pages';
    }
    if (document.unitCount > 0) {
      return '$type · ${document.unitCount} content units';
    }
    return '$type · Ready';
  }

  Widget _documentChip(
    DocumentItem document, {
    bool removable = false,
    VoidCallback? onRemove,
    bool compact = false,
  }) {
    return Container(
      constraints: BoxConstraints(maxWidth: compact ? 260 : 320),
      padding: EdgeInsets.symmetric(
        horizontal: compact ? 9 : 11,
        vertical: compact ? 6 : 8,
      ),
      decoration: BoxDecoration(
        color: const Color(0xFF192432),
        border: Border.all(color: const Color(0xFF35465D)),
        borderRadius: BorderRadius.circular(12),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Icon(
            _documentIcon(document.fileType),
            size: 16,
            color: const Color(0xFF9AA9FF),
          ),
          const SizedBox(width: 7),
          Flexible(
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  document.originalFilename,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    color: const Color(0xFFE2E9F5),
                    fontSize: compact ? 11 : 12,
                    fontWeight: FontWeight.w600,
                  ),
                ),
                if (!compact)
                  Text(
                    _documentDetails(document),
                    style: const TextStyle(color: Colors.white54, fontSize: 10),
                  ),
              ],
            ),
          ),
          if (removable) ...[
            const SizedBox(width: 5),
            InkWell(
              onTap: onRemove,
              borderRadius: BorderRadius.circular(20),
              child: const Padding(
                padding: EdgeInsets.all(2),
                child: Icon(Icons.close, size: 15, color: Colors.white60),
              ),
            ),
          ],
        ],
      ),
    );
  }

  Widget _buildSelectedDocumentChips() {
    if (_selectedDocuments.isEmpty) return const SizedBox.shrink();

    return Padding(
      padding: const EdgeInsets.only(bottom: 10),
      child: Align(
        alignment: Alignment.centerLeft,
        child: Wrap(
          spacing: 8,
          runSpacing: 8,
          children: _selectedDocuments.map((document) {
            return _documentChip(
              document,
              removable: true,
              compact: true,
              onRemove: () {
                setState(() {
                  _selectedDocuments.removeWhere(
                    (item) => item.documentId == document.documentId,
                  );
                });
              },
            );
          }).toList(),
        ),
      ),
    );
  }

  // ============================================================
  // RENAME CHAT
  // ============================================================

  Future<void> _renameChat(ChatItem chat) async {
    final controller = TextEditingController(text: chat.title);

    final newTitle = await showDialog<String>(
      context: context,
      builder: (dialogContext) {
        return AlertDialog(
          title: const Text('Rename conversation'),
          content: TextField(
            controller: controller,
            autofocus: true,
            maxLength: 80,
            decoration: const InputDecoration(
              hintText: 'Enter conversation name',
            ),
            onSubmitted: (_) {
              Navigator.pop(dialogContext, controller.text);
            },
          ),
          actions: [
            TextButton(
              onPressed: () {
                Navigator.pop(dialogContext);
              },
              child: const Text('Cancel'),
            ),
            FilledButton(
              onPressed: () {
                Navigator.pop(dialogContext, controller.text);
              },
              child: const Text('Save'),
            ),
          ],
        );
      },
    );

    controller.dispose();

    final title = newTitle?.trim();

    if (title == null || title.isEmpty || !mounted) {
      return;
    }

    try {
      await SolomonApi.renameChat(chat.id, title);
      await _refreshChats();
    } catch (error) {
      _showError(error);
    }
  }

  // ============================================================
  // DELETE CHAT
  // ============================================================

  Future<void> _deleteChat(ChatItem chat) async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (dialogContext) {
        return AlertDialog(
          title: const Text('Delete conversation?'),
          content: Text(
            'Are you sure you want to delete '
            '"${chat.title}"? This action cannot be undone.',
          ),
          actions: [
            TextButton(
              onPressed: () {
                Navigator.pop(dialogContext, false);
              },
              child: const Text('Cancel'),
            ),
            FilledButton(
              style: FilledButton.styleFrom(
                backgroundColor: Colors.red.shade700,
              ),
              onPressed: () {
                Navigator.pop(dialogContext, true);
              },
              child: const Text('Delete'),
            ),
          ],
        );
      },
    );

    if (confirmed != true || !mounted) return;

    try {
      await SolomonApi.deleteChat(chat.id);

      if (!mounted) return;

      if (_activeChatId == chat.id) {
        setState(() {
          _activeChatId = null;
          _messages.clear();
          _selectedDocuments.clear();
          _temporaryChat = false;
        });
      }

      await _refreshChats();
    } catch (error) {
      _showError(error);
    }
  }

  // ============================================================
  // STREAMING MESSAGE HANDLING
  // ============================================================

  Future<void> _stopTask() async {
    final taskId = _activeTaskId;
    if (taskId == null) return;
    setState(() => _stopping = true);
    try {
      await SolomonApi.cancelTask(taskId);
    } catch (error) {
      _showError(error);
    } finally {
      if (mounted) setState(() => _stopping = false);
    }
  }

  Future<void> _sendMessage() async {
    final text = _controller.text.trim();

    if (text.isEmpty || _sending || !_backendAvailable) {
      return;
    }

    final temporaryHistory = _messages.map((message) {
      return {'role': message.role, 'content': message.content};
    }).toList();

    final wasTemporary = _temporaryChat;
    final sentDocuments = List<DocumentItem>.from(_selectedDocuments);
    final documentIds = sentDocuments.map((item) => item.documentId).toList();
    int assistantIndex = -1;

    setState(() {
      _sending = true;
      _controller.clear();
      _selectedDocuments.clear();
      _messages.add(
        ChatMessage(role: 'user', content: text, attachments: sentDocuments),
      );
      _messages.add(
        ChatMessage(
          role: 'assistant',
          content: '',
          status: 'Preparing request',
        ),
      );
      assistantIndex = _messages.length - 1;
    });

    _scrollToBottom();

    void updateAssistant(ChatMessage Function(ChatMessage current) update) {
      if (!mounted ||
          assistantIndex < 0 ||
          assistantIndex >= _messages.length) {
        return;
      }
      setState(() {
        _messages[assistantIndex] = update(_messages[assistantIndex]);
      });
      _scrollToBottom();
    }

    void onToken(String token) {
      updateAssistant(
        (current) => ChatMessage(
          role: 'assistant',
          content: current.content + token,
          activities: current.activities,
          status: current.status,
        ),
      );
    }

    Map<String, dynamic> asStringMap(dynamic value) {
      if (value is Map<String, dynamic>) return value;
      if (value is Map) {
        return value.map((key, item) => MapEntry(key.toString(), item));
      }
      if (value is String && value.trim().isNotEmpty) {
        try {
          final decoded = jsonDecode(value);
          if (decoded is Map<String, dynamic>) return decoded;
          if (decoded is Map) {
            return decoded.map((key, item) => MapEntry(key.toString(), item));
          }
        } catch (_) {
          // Some tools may return plain text instead of JSON.
        }
      }
      return <String, dynamic>{};
    }

    List<ToolActivity> withActivityStatus(
      List<ToolActivity> activities,
      String? callId,
      String status,
    ) {
      return activities.map((activity) {
        if (activity.id != callId) return activity;
        return activity.copyWith(status: status);
      }).toList();
    }

    void onEvent(Map<String, dynamic> event) {
      final type = event['type'];
      if (type == null) return;

      if (type == 'approval_required') {
        final request = ApprovalRequest.fromEvent(event);
        if (request == null) return;
        updateAssistant(
          (current) => ChatMessage(
            role: 'assistant',
            content: current.content,
            activities: withActivityStatus(
              current.activities,
              request.callId,
              'awaiting_approval',
            ),
            status: 'Waiting for your approval',
          ),
        );
        unawaited(_askApproval(request));
        return;
      }

      if (type == 'approval_result') {
        _approvalResolvers.remove(event['id']?.toString())?.complete();
        final approved = event['status'] == 'approved';
        updateAssistant(
          (current) => ChatMessage(
            role: 'assistant',
            content: current.content,
            activities: approved
                ? withActivityStatus(
                    current.activities,
                    event['call_id']?.toString(),
                    'running',
                  )
                : current.activities,
            status: approved ? 'Running tool' : 'Checking result',
          ),
        );
        return;
      }

      if (type == 'plan') {
        final taskId = event['task_id']?.toString();
        if (taskId != null && taskId.isNotEmpty && mounted) {
          setState(() => _activeTaskId = taskId);
        }
        final steps = event['steps'];
        if (event['mode'] != 'plan' || steps is! List || steps.isEmpty) return;
        final titles = steps
            .whereType<Map>()
            .map((step) => step['title']?.toString() ?? '')
            .where((title) => title.isNotEmpty)
            .join(' → ');
        updateAssistant(
          (current) => ChatMessage(
            role: 'assistant',
            content: current.content,
            activities: current.activities,
            status: 'Plan (${steps.length} steps): $titles',
          ),
        );
        return;
      }

      if (type == 'agent_status') {
        updateAssistant(
          (current) => ChatMessage(
            role: 'assistant',
            content: current.content,
            activities: current.activities,
            status: event['status'] == 'complete'
                ? null
                : event['message']?.toString(),
          ),
        );
        return;
      }

      if (type == 'tool_start') {
        final activity = ToolActivity(
          id:
              event['id']?.toString() ??
              'tool-${DateTime.now().microsecondsSinceEpoch}',
          name: event['name']?.toString() ?? 'unknown_tool',
          arguments: asStringMap(event['arguments']),
          status: 'running',
        );
        updateAssistant(
          (current) => ChatMessage(
            role: 'assistant',
            content: current.content,
            activities: [...current.activities, activity],
            status: 'Running tool',
          ),
        );
        return;
      }

      if (type == 'tool_result') {
        final id = event['id']?.toString();
        updateAssistant(
          (current) => ChatMessage(
            role: 'assistant',
            content: current.content,
            activities: current.activities.map((activity) {
              if (activity.id != id) return activity;
              return activity.copyWith(
                status: event['ok'] == true ? 'success' : 'error',
                result: asStringMap(event['result']),
                error: event['error']?.toString(),
              );
            }).toList(),
            status: 'Checking result',
          ),
        );
      }
    }

    try {
      if (wasTemporary) {
        await SolomonApi.streamTemporaryMessage(
          text,
          temporaryHistory,
          documentIds: documentIds,
          onToken: onToken,
          onEvent: onEvent,
        );
      } else {
        _activeChatId ??= await SolomonApi.createChat();
        await SolomonApi.streamPersistentMessage(
          _activeChatId!,
          text,
          documentIds: documentIds,
          onToken: onToken,
          onEvent: onEvent,
        );
      }

      _closeApprovalDialogs();
      if (!mounted) return;
      updateAssistant(
        (current) => ChatMessage(
          role: 'assistant',
          content: current.content,
          activities: current.activities,
          status: null,
        ),
      );
      setState(() {
        _sending = false;
        _activeTaskId = null;
      });

      if (!wasTemporary) {
        try {
          await _refreshChats();
        } catch (error) {
          _showError(error);
        }
      }
    } catch (error) {
      _closeApprovalDialogs();
      if (!mounted) return;
      setState(() {
        if (assistantIndex >= 1 && assistantIndex < _messages.length) {
          _messages.removeRange(assistantIndex - 1, assistantIndex + 1);
        }
        _controller.text = text;
        _selectedDocuments = List<DocumentItem>.from(sentDocuments);
        _sending = false;
        _activeTaskId = null;
      });
      // The message and documents are back in the input; Retry sends them again.
      if (error is ModelError && error.retryable) {
        _showError(error, onRetry: _sendMessage);
      } else {
        _showError(error);
      }
    }
  }

  Future<void> _askApproval(ApprovalRequest request) async {
    if (!mounted) return;
    final resolved = Completer<void>();
    _approvalResolvers[request.id] = resolved;
    final approve = await showApprovalDialog(
      context,
      request,
      resolved: resolved.future,
    );
    _approvalResolvers.remove(request.id);
    // null: the dialog timed out or the request was resolved elsewhere.
    if (approve == null || !mounted) return;
    try {
      await SolomonApi.decideApproval(request.id, approve: approve);
    } catch (error) {
      _showError(error);
    }
  }

  void _closeApprovalDialogs() {
    for (final resolver in _approvalResolvers.values) {
      if (!resolver.isCompleted) resolver.complete();
    }
    _approvalResolvers.clear();
  }

  void _setPrompt(String prompt) {
    setState(() {
      _controller.text = prompt;
    });
  }

  // ============================================================
  // UTILITIES
  // ============================================================

  void _scrollToBottom() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!_scrollController.hasClients) return;

      _scrollController.animateTo(
        _scrollController.position.maxScrollExtent,
        duration: const Duration(milliseconds: 120),
        curve: Curves.easeOut,
      );
    });
  }

  void _showError(Object error, {VoidCallback? onRetry}) {
    if (!mounted) return;

    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text(
          error is ModelError ? error.message : 'SOLOMON error: $error',
        ),
        backgroundColor: Colors.red.shade900,
        duration: Duration(seconds: onRetry == null ? 4 : 10),
        action: onRetry == null
            ? null
            : SnackBarAction(
                label: 'Retry',
                textColor: Colors.white,
                onPressed: onRetry,
              ),
      ),
    );
  }

  // ============================================================
  // GENERATED EXCEL DOWNLOAD
  // ============================================================

  Future<void> _downloadExcelWorkbook(ToolActivity activity) async {
    final result = activity.result ?? <String, dynamic>{};
    final workbookId = result['workbook_id']?.toString().trim();

    if (workbookId == null || workbookId.isEmpty) {
      _showError('The workbook ID is missing from the tool result.');
      return;
    }

    final rawFileName = result['file_name']?.toString().trim();
    final fileName = (rawFileName == null || rawFileName.isEmpty)
        ? 'SOLOMON_workbook.xlsx'
        : rawFileName;

    setState(() => _downloadingWorkbookIds.add(workbookId));

    try {
      // Build the URL from our trusted local backend address and the workbook ID.
      // Do not download arbitrary URLs returned by a model/tool.
      final downloadUri = Uri.parse(
        '${SolomonApi.baseUrl}/generated-files/excel/${Uri.encodeComponent(workbookId)}',
      );

      final response = await ApiAuth.instance
          .send((auth) => http.get(downloadUri, headers: auth))
          .timeout(const Duration(seconds: 90));

      if (response.statusCode != 200) {
        throw Exception(
          'The backend could not provide the workbook '
          '(HTTP ${response.statusCode}): ${SolomonApi.errorMessage(response)}',
        );
      }

      // file_picker 13.x opens the native save dialog and writes these bytes
      // to the selected destination itself. The returned value is a Uri.
      final savedUri = await FilePicker.saveFile(
        dialogTitle: 'Save generated Excel workbook',
        fileName: fileName.toLowerCase().endsWith('.xlsx')
            ? fileName
            : '$fileName.xlsx',
        bytes: response.bodyBytes,
        mimeType:
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        allowedExtensions: const ['xlsx'],
      );

      if (savedUri == null) return;

      if (!mounted) return;
      final savedLocation = savedUri.scheme == 'file'
          ? savedUri.toFilePath()
          : savedUri.toString();
      ScaffoldMessenger.of(context)
          .showSnackBar(SnackBar(content: Text('Saved: $savedLocation')));
    } catch (error) {
      _showError('Could not download Excel workbook: $error');
    } finally {
      if (mounted) {
        setState(() => _downloadingWorkbookIds.remove(workbookId));
      }
    }
  }

  // ============================================================
  // MAIN LAYOUT
  // ============================================================

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      body: Row(
        children: [
          _buildSidebar(),
          Expanded(
            child: _showDocuments
                ? const DocumentsScreen()
                : _showSystem
                ? const SystemScreen()
                : Column(
                    children: [
                      _buildHeader(),
                      Expanded(child: _buildMainContent()),
                      _buildComposer(),
                    ],
                  ),
          ),
        ],
      ),
    );
  }

  // ============================================================
  // SIDEBAR
  // ============================================================

  Widget _buildSidebar() {
    const sidebarColor = Color(0xFF191B21);

    return Container(
      width: 260,
      padding: const EdgeInsets.all(16),
      decoration: const BoxDecoration(
        color: sidebarColor,
        border: Border(right: BorderSide(color: Color(0xFF292C34))),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Row(
            children: [
              Icon(Icons.auto_awesome, size: 27),
              SizedBox(width: 10),
              Text(
                'SOLOMON',
                style: TextStyle(
                  fontSize: 20,
                  fontWeight: FontWeight.bold,
                  letterSpacing: 2,
                ),
              ),
            ],
          ),

          const SizedBox(height: 30),

          SizedBox(
            width: double.infinity,
            child: FilledButton.tonalIcon(
              onPressed: _sending ? null : _newChat,
              icon: const Icon(Icons.add),
              label: const Text('New Chat'),
            ),
          ),

          const SizedBox(height: 16),

          Material(
            color: sidebarColor,
            child: SwitchListTile(
              contentPadding: EdgeInsets.zero,
              title: const Text(
                'Temporary Chat',
                style: TextStyle(fontSize: 13),
              ),
              value: _temporaryChat,
              onChanged: _toggleTemporary,
            ),
          ),

          Material(
            color: sidebarColor,
            child: ListTile(
              contentPadding: EdgeInsets.zero,
              selected: _showDocuments,
              leading: const Icon(Icons.folder_open_outlined),
              title: const Text('Documents'),
              subtitle: const Text(
                'Your document library',
                style: TextStyle(fontSize: 10),
              ),
              onTap: _sending ? null : _openDocuments,
            ),
          ),

          Material(
            color: sidebarColor,
            child: ListTile(
              contentPadding: EdgeInsets.zero,
              selected: _showSystem,
              leading: const Icon(Icons.monitor_heart_outlined),
              title: const Text('System'),
              subtitle: const Text(
                'Status of all components',
                style: TextStyle(fontSize: 10),
              ),
              onTap: _sending ? null : _openSystem,
            ),
          ),

          const SizedBox(height: 20),

          const Text(
            'YOUR CHATS',
            style: TextStyle(
              color: Colors.white54,
              fontSize: 11,
              letterSpacing: 1.2,
            ),
          ),

          const SizedBox(height: 10),

          Expanded(
            child: _loading
                ? const Center(child: CircularProgressIndicator())
                : _chats.isEmpty
                ? const Text(
                    'No saved chats yet',
                    style: TextStyle(color: Colors.white38, fontSize: 13),
                  )
                : ListView.builder(
                    itemCount: _chats.length,
                    itemBuilder: (context, index) {
                      final chat = _chats[index];

                      return Material(
                        color: sidebarColor,
                        child: ListTile(
                          dense: true,
                          selected: _activeChatId == chat.id,

                          leading: const Icon(
                            Icons.chat_bubble_outline,
                            size: 17,
                          ),

                          title: Text(
                            chat.title,
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                          ),

                          onTap: _sending ? null : () => _selectChat(chat),

                          trailing: PopupMenuButton<String>(
                            enabled: !_sending,
                            icon: const Icon(
                              Icons.more_horiz,
                              color: Colors.white54,
                              size: 20,
                            ),
                            onSelected: (value) {
                              if (value == 'rename') {
                                _renameChat(chat);
                              } else if (value == 'delete') {
                                _deleteChat(chat);
                              }
                            },
                            itemBuilder: (context) => [
                              const PopupMenuItem(
                                value: 'rename',
                                child: Row(
                                  children: [
                                    Icon(Icons.edit_outlined, size: 18),
                                    SizedBox(width: 10),
                                    Text('Rename'),
                                  ],
                                ),
                              ),
                              const PopupMenuItem(
                                value: 'delete',
                                child: Row(
                                  children: [
                                    Icon(
                                      Icons.delete_outline,
                                      size: 18,
                                      color: Colors.redAccent,
                                    ),
                                    SizedBox(width: 10),
                                    Text(
                                      'Delete',
                                      style: TextStyle(color: Colors.redAccent),
                                    ),
                                  ],
                                ),
                              ),
                            ],
                          ),
                        ),
                      );
                    },
                  ),
          ),

          if (!_backendAvailable)
            Padding(
              padding: const EdgeInsets.only(bottom: 12),
              child: Text(
                'Backend unavailable',
                style: TextStyle(color: Colors.red.shade300),
              ),
            ),

          const Divider(color: Color(0xFF30333B)),

          Material(
            color: sidebarColor,
            child: ListTile(
              contentPadding: EdgeInsets.zero,
              leading: const Icon(Icons.settings_outlined),
              title: const Text('Settings'),
              onTap: () {
                _showError('Settings will be added later.');
              },
            ),
          ),

          const Row(
            children: [
              CircleAvatar(radius: 17, child: Text('K')),
              SizedBox(width: 10),
              Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text('Karim'),
                  Text(
                    'Local Account',
                    style: TextStyle(fontSize: 11, color: Colors.white54),
                  ),
                ],
              ),
            ],
          ),
        ],
      ),
    );
  }

  // ============================================================
  // HEADER
  // ============================================================

  Widget _buildHeader() {
    String title = 'New Chat';

    if (_temporaryChat) {
      title = 'Temporary Chat';
    } else if (_activeChatId != null) {
      final matchingChats = _chats.where((chat) => chat.id == _activeChatId);
      if (matchingChats.isNotEmpty) title = matchingChats.first.title;
    }

    return Container(
      height: 72,
      padding: const EdgeInsets.symmetric(horizontal: 30),
      decoration: const BoxDecoration(
        color: Color(0xFF0D1118),
        border: Border(bottom: BorderSide(color: Color(0xFF252B36))),
      ),
      child: Row(
        children: [
          Expanded(
            child: Column(
              mainAxisAlignment: MainAxisAlignment.center,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  title,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(
                    fontSize: 15,
                    fontWeight: FontWeight.w600,
                  ),
                ),
                const SizedBox(height: 3),
                const Text(
                  'LOCAL AGENT WORKSPACE',
                  style: TextStyle(
                    fontSize: 9,
                    letterSpacing: 1.5,
                    color: Color(0xFF788397),
                  ),
                ),
              ],
            ),
          ),
          _headerPill(
            icon: Icons.auto_awesome,
            label: 'AGENT MODE',
            color: const Color(0xFF9AA9FF),
          ),
          const SizedBox(width: 10),
          Tooltip(
            message: 'Open system status',
            child: InkWell(
              borderRadius: BorderRadius.circular(30),
              onTap: _openSystem,
              child: _headerPill(
                icon: _backendAvailable && _modelName != null
                    ? Icons.circle
                    : Icons.warning_amber_rounded,
                label: _backendAvailable
                    ? '${_modelName ?? 'Model unavailable'} · Local'
                    : 'Offline',
                color: _backendAvailable && _modelName != null
                    ? const Color(0xFF66D9AE)
                    : Colors.orangeAccent,
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _headerPill({
    required IconData icon,
    required String label,
    required Color color,
  }) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
      decoration: BoxDecoration(
        color: const Color(0xFF171D27),
        border: Border.all(color: const Color(0xFF293241)),
        borderRadius: BorderRadius.circular(30),
      ),
      child: Row(
        mainAxisSize: MainAxisSize.min,
        children: [
          Icon(icon, size: 11, color: color),
          const SizedBox(width: 7),
          Text(
            label,
            style: TextStyle(
              color: color,
              fontSize: 11,
              fontWeight: FontWeight.w600,
            ),
          ),
        ],
      ),
    );
  }

  // ============================================================
  // MAIN CONTENT
  // ============================================================

  Widget _buildMainContent() {
    if (_connectionError != null) {
      return Center(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const Icon(Icons.cloud_off, color: Colors.orangeAccent, size: 40),

              const SizedBox(height: 15),

              const Text('Cannot connect to SOLOMON Backend'),

              const SizedBox(height: 10),

              Text(
                _connectionError!,
                textAlign: TextAlign.center,
                style: const TextStyle(color: Colors.white54),
              ),

              const SizedBox(height: 20),

              FilledButton(
                onPressed: () {
                  setState(() {
                    _loading = true;
                    _connectionError = null;
                  });

                  _initialize();
                },
                child: const Text('Retry'),
              ),
            ],
          ),
        ),
      );
    }

    if (_loading) {
      return const Center(child: CircularProgressIndicator());
    }

    if (_messages.isEmpty) {
      return _buildWelcome();
    }

    return _buildMessages();
  }

  // ============================================================
  // WELCOME SCREEN
  // ============================================================

  Widget _buildWelcome() {
    return LayoutBuilder(
      builder: (context, constraints) {
        return SingleChildScrollView(
          child: ConstrainedBox(
            constraints: BoxConstraints(minHeight: constraints.maxHeight),
            child: Padding(
              padding: const EdgeInsets.all(24),
              child: Center(
                child: ConstrainedBox(
                  constraints: const BoxConstraints(maxWidth: 760),
                  child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      const Icon(
                        Icons.auto_awesome,
                        size: 44,
                        color: Color(0xFF9AA9FF),
                      ),

                      const SizedBox(height: 24),

                      const Text(
                        'Hello, Karim.',
                        style: TextStyle(
                          fontSize: 32,
                          fontWeight: FontWeight.bold,
                        ),
                      ),

                      const SizedBox(height: 10),

                      const Text(
                        'What would you like to work on today?',
                        style: TextStyle(color: Colors.white60),
                      ),

                      const SizedBox(height: 35),

                      Row(
                        children: [
                          Expanded(
                            child: _suggestion(
                              Icons.code,
                              'Programming',
                              'Help me understand C++',
                            ),
                          ),
                          const SizedBox(width: 12),
                          Expanded(
                            child: _suggestion(
                              Icons.lightbulb_outline,
                              'Learn something',
                              'Explain a new technical concept',
                            ),
                          ),
                        ],
                      ),

                      const SizedBox(height: 12),

                      Row(
                        children: [
                          Expanded(
                            child: _suggestion(
                              Icons.folder_open,
                              'Work with files',
                              'Help me organize my project files',
                            ),
                          ),
                          const SizedBox(width: 12),
                          Expanded(
                            child: _suggestion(
                              Icons.task_alt,
                              'Plan a project',
                              'Help me create a project plan',
                            ),
                          ),
                        ],
                      ),
                    ],
                  ),
                ),
              ),
            ),
          ),
        );
      },
    );
  }

  Widget _suggestion(IconData icon, String title, String prompt) {
    return Card(
      color: const Color(0xFF1B1E26),
      child: InkWell(
        borderRadius: BorderRadius.circular(12),
        onTap: () => _setPrompt(prompt),
        child: Padding(
          padding: const EdgeInsets.all(18),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Icon(icon, color: const Color(0xFF9AA9FF)),

              const SizedBox(height: 14),

              Text(title, style: const TextStyle(fontWeight: FontWeight.w600)),

              const SizedBox(height: 5),

              Text(
                prompt,
                style: const TextStyle(color: Colors.white54, fontSize: 12),
              ),
            ],
          ),
        ),
      ),
    );
  }

  // ============================================================
  // MARKDOWN MESSAGE RENDERING
  // ============================================================

  Widget _buildMessages() {
    return ListView.builder(
      controller: _scrollController,
      padding: const EdgeInsets.symmetric(horizontal: 32, vertical: 30),
      itemCount: _messages.length,
      itemBuilder: (context, index) {
        final message = _messages[index];
        final isUser = message.role == 'user';

        return Center(
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 1120),
            child: Padding(
              padding: const EdgeInsets.only(bottom: 28),
              child: isUser
                  ? Align(
                      alignment: Alignment.centerRight,
                      child: Container(
                        constraints: const BoxConstraints(maxWidth: 820),
                        padding: const EdgeInsets.symmetric(
                          horizontal: 20,
                          vertical: 15,
                        ),
                        decoration: BoxDecoration(
                          color: const Color(0xFF273449),
                          border: Border.all(color: const Color(0xFF34445F)),
                          borderRadius: BorderRadius.circular(20)
                              .copyWith(bottomRight: const Radius.circular(6)),
                        ),
                        child: Column(
                          mainAxisSize: MainAxisSize.min,
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            if (message.attachments.isNotEmpty) ...[
                              Wrap(
                                spacing: 8,
                                runSpacing: 8,
                                children: message.attachments.map((document) {
                                  return _documentChip(document, compact: true);
                                }).toList(),
                              ),
                              const SizedBox(height: 10),
                            ],
                            SelectableText(
                              message.content,
                              style: const TextStyle(
                                fontSize: 15,
                                height: 1.55,
                                color: Color(0xFFE8EDF7),
                              ),
                            ),
                          ],
                        ),
                      ),
                    )
                  : Row(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Container(
                          width: 34,
                          height: 34,
                          margin: const EdgeInsets.only(top: 2, right: 14),
                          decoration: BoxDecoration(
                            gradient: const LinearGradient(
                              colors: [Color(0xFF7C8FFF), Color(0xFF53CBB6)],
                              begin: Alignment.topLeft,
                              end: Alignment.bottomRight,
                            ),
                            borderRadius: BorderRadius.circular(12),
                          ),
                          child: const Icon(
                            Icons.auto_awesome,
                            size: 18,
                            color: Color(0xFF0C1119),
                          ),
                        ),
                        Expanded(
                          child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Padding(
                                padding: const EdgeInsets.only(bottom: 10),
                                child: Row(
                                  children: [
                                    const Text(
                                      'SOLOMON',
                                      style: TextStyle(
                                        color: Color(0xFFE5EAF4),
                                        fontSize: 12,
                                        fontWeight: FontWeight.w700,
                                        letterSpacing: 1.1,
                                      ),
                                    ),
                                    const SizedBox(width: 10),
                                    if (message.status != null)
                                      _statusLabel(message.status!),
                                    if (message.activities.isNotEmpty &&
                                        message.status == null)
                                      _statusLabel(
                                        '${message.activities.length} tools used',
                                      ),
                                  ],
                                ),
                              ),
                              if (message.activities.isNotEmpty ||
                                  message.status != null)
                                _buildAgentActivity(message),
                              for (final activity in message.activities)
                                if (activity.name == 'create_excel_workbook' &&
                                    activity.status == 'success' &&
                                    activity.result?['workbook_id'] != null)
                                  _buildGeneratedExcelCard(activity),
                              if (message.content.isEmpty &&
                                  message.activities.isEmpty)
                                const Padding(
                                  padding: EdgeInsets.symmetric(vertical: 8),
                                  child: SizedBox(
                                    width: 90,
                                    child: LinearProgressIndicator(
                                      minHeight: 3,
                                    ),
                                  ),
                                )
                              else if (message.content.isNotEmpty)
                                MarkdownBody(
                                  data: message.content,
                                  selectable: true,
                                  builders: MarkdownCodeBlocks.builders(
                                    const CodeBlockConfig(
                                      showLineNumbers: true,
                                      showCopyButton: true,
                                      showLanguageLabel: true,
                                      theme: CodeBlockThemes.githubDark,
                                    ),
                                  ),
                                  styleSheet:
                                      MarkdownStyleSheet.fromTheme(
                                        legacy.Theme.of(context),
                                      ).copyWith(
                                        p: const TextStyle(
                                          color: Color(0xFFE3E8F1),
                                          fontSize: 16,
                                          height: 1.75,
                                        ),
                                        h1: const TextStyle(
                                          color: Colors.white,
                                          fontSize: 27,
                                          fontWeight: FontWeight.w700,
                                          height: 1.3,
                                        ),
                                        h2: const TextStyle(
                                          color: Color(0xFFF0F3FA),
                                          fontSize: 22,
                                          fontWeight: FontWeight.w700,
                                          height: 1.35,
                                        ),
                                        h3: const TextStyle(
                                          color: Color(0xFFE8EDF7),
                                          fontSize: 18,
                                          fontWeight: FontWeight.w600,
                                        ),
                                        code: const TextStyle(
                                          color: Color(0xFFAFC0FF),
                                          fontFamily: 'monospace',
                                          fontSize: 14,
                                        ),
                                        codeblockDecoration: BoxDecoration(
                                          color: const Color(0xFF111821),
                                          borderRadius: BorderRadius.circular(
                                            14,
                                          ),
                                          border: Border.all(
                                            color: const Color(0xFF2B3544),
                                          ),
                                        ),
                                        blockquotePadding: const EdgeInsets.all(
                                          14,
                                        ),
                                      ),
                                ),
                            ],
                          ),
                        ),
                      ],
                    ),
            ),
          ),
        );
      },
    );
  }

  Widget _statusLabel(String label) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 9, vertical: 5),
      decoration: BoxDecoration(
        color: const Color(0xFF1A2630),
        borderRadius: BorderRadius.circular(30),
        border: Border.all(color: const Color(0xFF2E4850)),
      ),
      child: Text(
        label,
        style: const TextStyle(
          color: Color(0xFF91D9C9),
          fontSize: 10,
          fontWeight: FontWeight.w600,
        ),
      ),
    );
  }

  Widget _buildAgentActivity(ChatMessage message) {
    final runningCount = message.activities
        .where((item) => item.status == 'running')
        .length;
    return Container(
      margin: const EdgeInsets.only(bottom: 16),
      decoration: BoxDecoration(
        color: const Color(0xFF121A22),
        border: Border.all(color: const Color(0xFF293847)),
        borderRadius: BorderRadius.circular(15),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(14, 12, 14, 10),
            child: Row(
              children: [
                Icon(
                  runningCount > 0 ? Icons.sync : Icons.account_tree_outlined,
                  size: 16,
                  color: const Color(0xFF82CFC0),
                ),
                const SizedBox(width: 9),
                const Expanded(
                  child: Text(
                    'AGENT ACTIVITY',
                    style: TextStyle(
                      color: Color(0xFF9EADC0),
                      fontSize: 10,
                      fontWeight: FontWeight.w700,
                      letterSpacing: 1.2,
                    ),
                  ),
                ),
                Text(
                  runningCount > 0
                      ? '$runningCount running'
                      : '${message.activities.length} completed',
                  style: const TextStyle(
                    color: Color(0xFF8D9AAE),
                    fontSize: 10,
                  ),
                ),
              ],
            ),
          ),
          for (final activity in message.activities)
            _toolActivityTile(activity),
          if (message.status != null)
            Padding(
              padding: const EdgeInsets.fromLTRB(14, 8, 14, 12),
              child: Row(
                children: [
                  const SizedBox(
                    width: 12,
                    height: 12,
                    child: CircularProgressIndicator(strokeWidth: 1.7),
                  ),
                  const SizedBox(width: 9),
                  Text(
                    message.status!,
                    style: const TextStyle(
                      color: Color(0xFFABB7C8),
                      fontSize: 12,
                    ),
                  ),
                ],
              ),
            ),
        ],
      ),
    );
  }

  String _prettyJson(Object? value) {
    return const JsonEncoder.withIndent('  ').convert(value);
  }

  Widget _toolActivityTile(ToolActivity activity) {
    final success = activity.status == 'success';
    final failed = activity.status == 'error';
    final awaiting = activity.status == 'awaiting_approval';
    final label = switch (activity.name) {
      'calculate_area' => 'Calculate area',
      'calculate_average' => 'Calculate average',
      'celsius_to_fahrenheit' => 'Celsius → Fahrenheit',
      'create_excel_workbook' => 'Create Excel workbook',
      'read_excel_workbook' => 'Read Excel workbook',
      'validate_excel_workbook' => 'Validate Excel workbook',
      _ => activity.name,
    };
    final icon = switch (activity.name) {
      'calculate_area' => Icons.square_foot,
      'calculate_average' => Icons.functions,
      'celsius_to_fahrenheit' => Icons.thermostat,
      'create_excel_workbook' => Icons.table_chart_outlined,
      'read_excel_workbook' => Icons.table_view,
      'validate_excel_workbook' => Icons.fact_check_outlined,
      _ => Icons.build_outlined,
    };
    final stateText = success
        ? 'COMPLETED'
        : failed
        ? 'FAILED'
        : awaiting
        ? 'NEEDS APPROVAL'
        : 'RUNNING';
    final stateColor = success
        ? const Color(0xFF70D6AE)
        : failed
        ? const Color(0xFFFF8989)
        : awaiting
        ? const Color(0xFF9EACFF)
        : const Color(0xFFFFC66D);

    return Theme(
      data: Theme.of(context).copyWith(dividerColor: Colors.transparent),
      child: ExpansionTile(
        key: PageStorageKey<String>('tool-${activity.id}'),
        initiallyExpanded: activity.status == 'running' || awaiting,
        tilePadding: const EdgeInsets.symmetric(horizontal: 14),
        childrenPadding: const EdgeInsets.fromLTRB(14, 0, 14, 14),
        leading: Icon(icon, size: 18, color: const Color(0xFF9EACFF)),
        title: Text(
          label,
          style: const TextStyle(
            color: Color(0xFFE1E8F2),
            fontSize: 12,
            fontWeight: FontWeight.w600,
          ),
        ),
        subtitle: Text(
          'Args: ${jsonEncode(activity.arguments)}',
          maxLines: 1,
          overflow: TextOverflow.ellipsis,
          style: const TextStyle(color: Color(0xFF8290A3), fontSize: 10),
        ),
        trailing: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Text(
              stateText,
              style: TextStyle(
                color: stateColor,
                fontSize: 9,
                fontWeight: FontWeight.w700,
              ),
            ),
            const SizedBox(width: 5),
            Icon(
              success
                  ? Icons.check_circle
                  : failed
                  ? Icons.error
                  : awaiting
                  ? Icons.front_hand_outlined
                  : Icons.more_horiz,
              size: 15,
              color: stateColor,
            ),
            const SizedBox(width: 4),
            const Icon(Icons.expand_more, size: 16, color: Color(0xFF718096)),
          ],
        ),
        children: [
          Align(
            alignment: Alignment.centerLeft,
            child: Text(
              'Arguments\n${_prettyJson(activity.arguments)}',
              style: const TextStyle(
                color: Color(0xFF9DAABD),
                fontSize: 11,
                height: 1.5,
                fontFamily: 'monospace',
              ),
            ),
          ),
          if (activity.result != null) ...[
            const SizedBox(height: 10),
            Align(
              alignment: Alignment.centerLeft,
              child: Text(
                'Result\n${_prettyJson(activity.result)}',
                style: const TextStyle(
                  color: Color(0xFF87D8BD),
                  fontSize: 11,
                  height: 1.5,
                  fontFamily: 'monospace',
                ),
              ),
            ),
          ],
          if (activity.error != null)
            Align(
              alignment: Alignment.centerLeft,
              child: Text(
                'Error: ${activity.error}',
                style: const TextStyle(color: Color(0xFFFF8989), fontSize: 11),
              ),
            ),
        ],
      ),
    );
  }

  Widget _buildGeneratedExcelCard(ToolActivity activity) {
    final result = activity.result ?? <String, dynamic>{};
    final workbookId = result['workbook_id']?.toString() ?? '';
    final rawName = result['file_name']?.toString().trim();
    final fileName = (rawName == null || rawName.isEmpty)
        ? 'SOLOMON_workbook.xlsx'
        : rawName;
    final sizeValue = result['size_bytes'];
    final sizeBytes = sizeValue is num
        ? sizeValue.toInt()
        : int.tryParse(sizeValue?.toString() ?? '');
    final sizeLabel = sizeBytes == null
        ? 'Excel workbook'
        : _formatFileSize(sizeBytes);
    final isDownloading = _downloadingWorkbookIds.contains(workbookId);

    return Container(
      margin: const EdgeInsets.only(bottom: 14),
      padding: const EdgeInsets.all(14),
      decoration: BoxDecoration(
        color: const Color(0xFF17251F),
        border: Border.all(color: const Color(0xFF315C4B)),
        borderRadius: BorderRadius.circular(14),
      ),
      child: Row(
        children: [
          Container(
            width: 42,
            height: 42,
            decoration: BoxDecoration(
              color: const Color(0xFF234B3B),
              borderRadius: BorderRadius.circular(10),
            ),
            child: const Icon(
              Icons.table_chart_outlined,
              color: Color(0xFF8FE0B8),
            ),
          ),
          const SizedBox(width: 12),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  fileName,
                  maxLines: 2,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(
                    color: Color(0xFFE6F4EC),
                    fontSize: 13,
                    fontWeight: FontWeight.w600,
                  ),
                ),
                const SizedBox(height: 4),
                Text(
                  '$sizeLabel · XLSX',
                  style: const TextStyle(
                    color: Color(0xFF9ABBAA),
                    fontSize: 11,
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(width: 12),
          FilledButton.icon(
            onPressed: isDownloading || workbookId.isEmpty
                ? null
                : () => _downloadExcelWorkbook(activity),
            icon: isDownloading
                ? const SizedBox(
                    width: 15,
                    height: 15,
                    child: CircularProgressIndicator(strokeWidth: 2),
                  )
                : const Icon(Icons.download, size: 17),
            label: Text(isDownloading ? 'Saving…' : 'Download'),
            style: FilledButton.styleFrom(
              backgroundColor: const Color(0xFF2C7657),
              foregroundColor: Colors.white,
            ),
          ),
        ],
      ),
    );
  }

  String _formatFileSize(int bytes) {
    if (bytes < 1024) return '$bytes B';
    if (bytes < 1024 * 1024) return '${(bytes / 1024).toStringAsFixed(1)} KB';
    return '${(bytes / (1024 * 1024)).toStringAsFixed(1)} MB';
  }

  // ============================================================
  // MESSAGE INPUT
  // ============================================================

  Widget _buildComposer() {
    return Padding(
      padding: const EdgeInsets.fromLTRB(32, 12, 32, 24),
      child: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 920),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              _buildSelectedDocumentChips(),
              Container(
                decoration: BoxDecoration(
                  color: const Color(0xFF20232B),
                  borderRadius: BorderRadius.circular(18),
                  border: Border.all(color: const Color(0xFF383C48)),
                ),
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.end,
                  children: [
                    Padding(
                      padding: const EdgeInsets.only(left: 8, bottom: 8),
                      child: IconButton(
                        tooltip: 'Attach documents',
                        onPressed: _sending || !_backendAvailable
                            ? null
                            : _pickDocuments,
                        icon: const Icon(Icons.attach_file),
                        color: const Color(0xFF9AA9FF),
                      ),
                    ),
                    Expanded(
                      child: Padding(
                        padding: const EdgeInsets.symmetric(
                          horizontal: 10,
                          vertical: 8,
                        ),
                        child: TextField(
                          controller: _controller,
                          minLines: 1,
                          maxLines: 5,
                          enabled: !_sending && _backendAvailable,
                          onSubmitted: (_) => _sendMessage(),
                          decoration: const InputDecoration(
                            hintText: 'Ask SOLOMON anything...',
                            border: InputBorder.none,
                          ),
                        ),
                      ),
                    ),

                    if (_sending && _activeTaskId != null)
                      Padding(
                        padding: const EdgeInsets.only(left: 8),
                        child: IconButton.outlined(
                          tooltip: 'Stop the task (completed steps are kept)',
                          onPressed: _stopping ? null : _stopTask,
                          icon: const Icon(Icons.stop),
                        ),
                      ),
                    Padding(
                      padding: const EdgeInsets.all(8),
                      child: IconButton.filled(
                        onPressed: _sending || !_backendAvailable
                            ? null
                            : _sendMessage,
                        icon: _sending
                            ? const SizedBox(
                                width: 18,
                                height: 18,
                                child: CircularProgressIndicator(
                                  strokeWidth: 2,
                                ),
                              )
                            : const Icon(Icons.arrow_upward),
                      ),
                    ),
                  ],
                ),
              ),

              const SizedBox(height: 10),

              const Text(
                'LOCAL MODEL  ·  PRIVATE BY DEFAULT  ·  TOOL-ENABLED',
                style: TextStyle(color: Colors.white38, fontSize: 11),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
