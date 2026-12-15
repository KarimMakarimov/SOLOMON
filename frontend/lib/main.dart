// ignore_for_file: deprecated_member_use

import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart' as legacy;
import 'package:material_ui/material_ui.dart';
import 'package:flutter_markdown_plus/flutter_markdown_plus.dart';
import 'package:markdown_code_blocks/markdown_code_blocks.dart';
import 'package:http/http.dart' as http;

// ============================================================
// API CLIENT
// ============================================================

class JarvisApi {
  static const String baseUrl = 'http://127.0.0.1:8000';

  static const Map<String, String> headers = {
    'Content-Type': 'application/json',
  };

  static String errorMessage(http.Response response) {
    try {
      final body = jsonDecode(response.body);
      return body['detail']?.toString() ?? response.body;
    } catch (_) {
      return response.body;
    }
  }

  static Future<List<dynamic>> getChats() async {
    final response = await http
        .get(Uri.parse('$baseUrl/chats'))
        .timeout(const Duration(seconds: 15));

    if (response.statusCode != 200) {
      throw Exception(errorMessage(response));
    }

    return jsonDecode(response.body) as List<dynamic>;
  }

  static Future<int> createChat() async {
    final response = await http
        .post(
          Uri.parse('$baseUrl/chats'),
          headers: headers,
        )
        .timeout(const Duration(seconds: 15));

    if (response.statusCode != 200) {
      throw Exception(errorMessage(response));
    }

    final data = jsonDecode(response.body);
    return data['id'] as int;
  }

  static Future<List<dynamic>> getMessages(int chatId) async {
    final response = await http
        .get(Uri.parse('$baseUrl/chats/$chatId/messages'))
        .timeout(const Duration(seconds: 15));

    if (response.statusCode != 200) {
      throw Exception(errorMessage(response));
    }

    return jsonDecode(response.body) as List<dynamic>;
  }

  static Future<void> renameChat(
    int chatId,
    String title,
  ) async {
    final response = await http
        .patch(
          Uri.parse('$baseUrl/chats/$chatId'),
          headers: headers,
          body: jsonEncode({'title': title}),
        )
        .timeout(const Duration(seconds: 15));

    if (response.statusCode != 200) {
      throw Exception(errorMessage(response));
    }
  }

  static Future<void> deleteChat(int chatId) async {
    final response = await http
        .delete(Uri.parse('$baseUrl/chats/$chatId'))
        .timeout(const Duration(seconds: 15));

    if (response.statusCode != 200) {
      throw Exception(errorMessage(response));
    }
  }

  // ----------------------------------------------------------
  // SSE STREAM READER
  // ----------------------------------------------------------

  static Future<String> _readStream(
    http.Request request, {
    required void Function(String token) onToken,
  }) async {
    final httpClient = http.Client();

    try {
      final response = await httpClient
          .send(request)
          .timeout(const Duration(seconds: 30));

      if (response.statusCode != 200) {
        final body = await response.stream.bytesToString();
        throw Exception(
          'HTTP ${response.statusCode}: $body',
        );
      }

      final answer = StringBuffer();
      bool completed = false;

      // Decode incoming bytes and split them into SSE lines.
      await for (final line in response.stream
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

        // Append the next generated token.
        final token = event['token'];

        if (token is String && token.isNotEmpty) {
          answer.write(token);
          onToken(token);
        }

        // Handle backend errors.
        if (event['error'] != null) {
          throw Exception(event['error'].toString());
        }

        // The model and database operation are complete.
        if (event['done'] == true) {
          completed = true;
          break;
        }
      }

      if (!completed) {
        throw Exception(
          'Streaming connection ended before completion.',
        );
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
    required void Function(String token) onToken,
  }) async {
    final request = http.Request(
      'POST',
      Uri.parse('$baseUrl/chats/$chatId/messages/stream'),
    );

    request.headers.addAll(headers);
    request.body = jsonEncode({
      'content': content,
    });

    return _readStream(
      request,
      onToken: onToken,
    );
  }

  // ----------------------------------------------------------
  // TEMPORARY STREAMING
  // ----------------------------------------------------------

  static Future<String> streamTemporaryMessage(
    String content,
    List<Map<String, String>> history, {
    required void Function(String token) onToken,
  }) async {
    final request = http.Request(
      'POST',
      Uri.parse('$baseUrl/temporary-chat/stream'),
    );

    request.headers.addAll(headers);
    request.body = jsonEncode({
      'content': content,
      'history': history,
    });

    return _readStream(
      request,
      onToken: onToken,
    );
  }
}

// ============================================================
// DATA MODELS
// ============================================================

class ChatItem {
  final int id;
  final String title;

  ChatItem({
    required this.id,
    required this.title,
  });

  factory ChatItem.fromJson(Map<String, dynamic> json) {
    return ChatItem(
      id: json['id'] as int,
      title: json['title'] as String,
    );
  }
}

class ChatMessage {
  final String role;
  final String content;

  ChatMessage({
    required this.role,
    required this.content,
  });
}

// ============================================================
// APPLICATION
// ============================================================

void main() {
  runApp(const JarvisApp());
}

class JarvisApp extends StatelessWidget {
  const JarvisApp({
    super.key,
    this.initializeBackend = true,
  });

  final bool initializeBackend;

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'JARVIS',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        useMaterial3: true,
        brightness: Brightness.dark,
        scaffoldBackgroundColor: const Color(0xFF111318),
        colorScheme: ColorScheme.fromSeed(
          seedColor: const Color(0xFF8999EF),
          brightness: Brightness.dark,
        ),
      ),
      builder: (context, child) {
        return MaterialUiCompatibilityBridge(
          child: child!,
        );
      },
      home: JarvisHome(
        initializeBackend: initializeBackend,
      ),
    );
  }
}

// ============================================================
// HOME SCREEN
// ============================================================

class JarvisHome extends StatefulWidget {
  const JarvisHome({
    super.key,
    this.initializeBackend = true,
  });

  final bool initializeBackend;

  @override
  State<JarvisHome> createState() => _JarvisHomeState();
}

class _JarvisHomeState extends State<JarvisHome> {
  final TextEditingController _controller = TextEditingController();
  final ScrollController _scrollController = ScrollController();

  List<ChatItem> _chats = [];
  List<ChatMessage> _messages = [];

  int? _activeChatId;

  bool _temporaryChat = false;
  bool _loading = true;
  bool _sending = false;
  bool _backendAvailable = false;

  String? _connectionError;

  // ============================================================
  // INITIALIZATION
  // ============================================================

  @override
  void initState() {
    super.initState();

    if (widget.initializeBackend) {
      _initialize();
    } else {
      _loading = false;
    }
  }

  @override
  void dispose() {
    _controller.dispose();
    _scrollController.dispose();
    super.dispose();
  }

  Future<void> _initialize() async {
    try {
      final response = await http
          .get(Uri.parse('${JarvisApi.baseUrl}/health'))
          .timeout(const Duration(seconds: 10));

      if (response.statusCode != 200) {
        throw Exception('Backend health check failed.');
      }

      final chats = await JarvisApi.getChats();

      if (!mounted) return;

      setState(() {
        _chats = chats
            .map((item) => ChatItem.fromJson(item))
            .toList();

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
    final result = await JarvisApi.getChats();

    if (!mounted) return;

    setState(() {
      _chats = result
          .map((item) => ChatItem.fromJson(item))
          .toList();
    });
  }

  // ============================================================
  // CHAT MANAGEMENT
  // ============================================================

  void _newChat() {
    if (_sending) return;

    setState(() {
      _activeChatId = null;
      _messages.clear();
      _temporaryChat = false;
      _controller.clear();
    });
  }

  Future<void> _selectChat(ChatItem chat) async {
    if (_loading || _sending) return;

    setState(() {
      _loading = true;
      _temporaryChat = false;
      _activeChatId = chat.id;
      _messages.clear();
    });

    try {
      final result = await JarvisApi.getMessages(chat.id);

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
      _temporaryChat = value;
      _activeChatId = null;
      _messages.clear();
      _controller.clear();
    });
  }

  // ============================================================
  // RENAME CHAT
  // ============================================================

  Future<void> _renameChat(ChatItem chat) async {
    final controller = TextEditingController(
      text: chat.title,
    );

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
      await JarvisApi.renameChat(chat.id, title);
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
      await JarvisApi.deleteChat(chat.id);

      if (!mounted) return;

      if (_activeChatId == chat.id) {
        setState(() {
          _activeChatId = null;
          _messages.clear();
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

  Future<void> _sendMessage() async {
    final text = _controller.text.trim();

    if (text.isEmpty || _sending || !_backendAvailable) {
      return;
    }

    // Save the previous temporary conversation context.
    // It must not include the current user message.
    final temporaryHistory = _messages.map((message) {
      return {
        'role': message.role,
        'content': message.content,
      };
    }).toList();

    final wasTemporary = _temporaryChat;

    int assistantIndex = -1;

    // Add the user message and an empty assistant message.
    setState(() {
      _sending = true;
      _controller.clear();

      _messages.add(
        ChatMessage(
          role: 'user',
          content: text,
        ),
      );

      _messages.add(
        ChatMessage(
          role: 'assistant',
          content: '',
        ),
      );

      assistantIndex = _messages.length - 1;
    });

    _scrollToBottom();

    // Each incoming token updates the existing assistant message.
    void onToken(String token) {
      if (!mounted) return;

      setState(() {
        if (assistantIndex >= 0 &&
            assistantIndex < _messages.length) {
          final current = _messages[assistantIndex].content;

          _messages[assistantIndex] = ChatMessage(
            role: 'assistant',
            content: current + token,
          );
        }
      });

      _scrollToBottom();
    }

    try {
      if (wasTemporary) {
        // Temporary messages are never stored in PostgreSQL.
        await JarvisApi.streamTemporaryMessage(
          text,
          temporaryHistory,
          onToken: onToken,
        );
      } else {
        // Create a saved conversation when the first
        // persistent message is sent.
        _activeChatId ??= await JarvisApi.createChat();

        await JarvisApi.streamPersistentMessage(
          _activeChatId!,
          text,
          onToken: onToken,
        );
      }

      if (!mounted) return;

      setState(() {
        _sending = false;
      });

      // Refresh the saved chat list after successful completion.
      if (!wasTemporary) {
        try {
          await _refreshChats();
        } catch (error) {
          _showError(error);
        }
      }
    } catch (error) {
      if (!mounted) return;

      setState(() {
        // Remove the unsuccessful exchange.
        if (assistantIndex >= 1 &&
            assistantIndex < _messages.length) {
          _messages.removeRange(
            assistantIndex - 1,
            assistantIndex + 1,
          );
        }

        _controller.text = text;
        _sending = false;
      });

      _showError(error);
    }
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

  void _showError(Object error) {
    if (!mounted) return;

    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text('JARVIS error: $error'),
        backgroundColor: Colors.red.shade900,
      ),
    );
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
            child: Column(
              children: [
                _buildHeader(),
                Expanded(
                  child: _buildMainContent(),
                ),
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
        border: Border(
          right: BorderSide(
            color: Color(0xFF292C34),
          ),
        ),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Row(
            children: [
              Icon(Icons.auto_awesome, size: 27),
              SizedBox(width: 10),
              Text(
                'JARVIS',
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
                ? const Center(
                    child: CircularProgressIndicator(),
                  )
                : _chats.isEmpty
                    ? const Text(
                        'No saved chats yet',
                        style: TextStyle(
                          color: Colors.white38,
                          fontSize: 13,
                        ),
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

                              onTap: _sending
                                  ? null
                                  : () => _selectChat(chat),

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
                                        Icon(
                                          Icons.edit_outlined,
                                          size: 18,
                                        ),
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
                                          style: TextStyle(
                                            color: Colors.redAccent,
                                          ),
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
                style: TextStyle(
                  color: Colors.red.shade300,
                ),
              ),
            ),

          const Divider(
            color: Color(0xFF30333B),
          ),

          Material(
            color: sidebarColor,
            child: ListTile(
              contentPadding: EdgeInsets.zero,
              leading: const Icon(
                Icons.settings_outlined,
              ),
              title: const Text('Settings'),
              onTap: () {
                _showError('Settings will be added later.');
              },
            ),
          ),

          const Row(
            children: [
              CircleAvatar(
                radius: 17,
                child: Text('K'),
              ),
              SizedBox(width: 10),
              Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text('Karim'),
                  Text(
                    'Local Account',
                    style: TextStyle(
                      fontSize: 11,
                      color: Colors.white54,
                    ),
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
      final matchingChats = _chats.where(
        (chat) => chat.id == _activeChatId,
      );

      if (matchingChats.isNotEmpty) {
        title = matchingChats.first.title;
      }
    }

    return Container(
      height: 65,
      padding: const EdgeInsets.symmetric(horizontal: 25),
      decoration: const BoxDecoration(
        border: Border(
          bottom: BorderSide(
            color: Color(0xFF292C34),
          ),
        ),
      ),
      child: Row(
        children: [
          Expanded(
            child: Text(
              title,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
            ),
          ),

          Icon(
            _backendAvailable
                ? Icons.circle
                : Icons.warning_amber_rounded,
            color: _backendAvailable
                ? Colors.greenAccent
                : Colors.orangeAccent,
            size: 10,
          ),

          const SizedBox(width: 10),

          const Text(
            'Qwen3-8B · Local',
            style: TextStyle(
              color: Colors.white70,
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
              const Icon(
                Icons.cloud_off,
                color: Colors.orangeAccent,
                size: 40,
              ),

              const SizedBox(height: 15),

              const Text(
                'Cannot connect to JARVIS Backend',
              ),

              const SizedBox(height: 10),

              Text(
                _connectionError!,
                textAlign: TextAlign.center,
                style: const TextStyle(
                  color: Colors.white54,
                ),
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
      return const Center(
        child: CircularProgressIndicator(),
      );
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
            constraints: BoxConstraints(
              minHeight: constraints.maxHeight,
            ),
            child: Padding(
              padding: const EdgeInsets.all(24),
              child: Center(
                child: ConstrainedBox(
                  constraints: const BoxConstraints(
                    maxWidth: 760,
                  ),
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
                        style: TextStyle(
                          color: Colors.white60,
                        ),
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

  Widget _suggestion(
    IconData icon,
    String title,
    String prompt,
  ) {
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
              Icon(
                icon,
                color: const Color(0xFF9AA9FF),
              ),

              const SizedBox(height: 14),

              Text(
                title,
                style: const TextStyle(
                  fontWeight: FontWeight.w600,
                ),
              ),

              const SizedBox(height: 5),

              Text(
                prompt,
                style: const TextStyle(
                  color: Colors.white54,
                  fontSize: 12,
                ),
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
      padding: const EdgeInsets.symmetric(
        horizontal: 24,
        vertical: 25,
      ),
      itemCount: _messages.length,
      itemBuilder: (context, index) {
        final message = _messages[index];
        final isUser = message.role == 'user';

        return Align(
          alignment: isUser
              ? Alignment.centerRight
              : Alignment.centerLeft,
          child: Container(
            constraints: const BoxConstraints(
              maxWidth: 760,
            ),
            margin: const EdgeInsets.only(bottom: 16),
            padding: const EdgeInsets.all(16),
            decoration: BoxDecoration(
              color: isUser
                  ? const Color(0xFF34394A)
                  : const Color(0xFF1D2028),
              borderRadius: BorderRadius.circular(16),
            ),
            child: isUser
                ? SelectableText(message.content)
                : message.content.isEmpty
                    ? const SizedBox(
                        width: 35,
                        height: 22,
                        child: LinearProgressIndicator(),
                      )
                    : MarkdownBody(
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
                        styleSheet: MarkdownStyleSheet
                            .fromTheme(
                              legacy.Theme.of(context),
                            )
                            .copyWith(
                          p: const TextStyle(
                            color: Color(0xFFE1E4EA),
                            fontSize: 15,
                            height: 1.6,
                          ),
                          h1: const TextStyle(
                            color: Colors.white,
                            fontSize: 25,
                            fontWeight: FontWeight.bold,
                          ),
                          h2: const TextStyle(
                            color: Colors.white,
                            fontSize: 21,
                            fontWeight: FontWeight.bold,
                          ),
                          h3: const TextStyle(
                            color: Colors.white,
                            fontSize: 18,
                            fontWeight: FontWeight.w600,
                          ),
                          code: const TextStyle(
                            color: Color(0xFFB8C5FF),
                            fontFamily: 'monospace',
                          ),
                          codeblockDecoration: const BoxDecoration(),
                          blockquotePadding: const EdgeInsets.all(12),
                        ),
                      ),
          ),
        );
      },
    );
  }

  // ============================================================
  // MESSAGE INPUT
  // ============================================================

  Widget _buildComposer() {
    return Padding(
      padding: const EdgeInsets.fromLTRB(24, 10, 24, 24),
      child: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(
            maxWidth: 760,
          ),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Container(
                decoration: BoxDecoration(
                  color: const Color(0xFF20232B),
                  borderRadius: BorderRadius.circular(18),
                  border: Border.all(
                    color: const Color(0xFF383C48),
                  ),
                ),
                child: Row(
                  crossAxisAlignment: CrossAxisAlignment.end,
                  children: [
                    Expanded(
                      child: Padding(
                        padding: const EdgeInsets.symmetric(
                          horizontal: 18,
                          vertical: 8,
                        ),
                        child: TextField(
                          controller: _controller,
                          minLines: 1,
                          maxLines: 5,
                          enabled: !_sending && _backendAvailable,
                          onSubmitted: (_) => _sendMessage(),
                          decoration: const InputDecoration(
                            hintText: 'Message JARVIS...',
                            border: InputBorder.none,
                          ),
                        ),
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
                'JARVIS runs locally on your computer.',
                style: TextStyle(
                  color: Colors.white38,
                  fontSize: 11,
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
