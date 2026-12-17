// ignore_for_file: deprecated_member_use
import 'package:flutter/material.dart' as legacy;
import 'package:file_picker/file_picker.dart';
import 'package:material_ui/material_ui.dart';
import 'package:flutter_markdown_plus/flutter_markdown_plus.dart';

import 'approval_dialog.dart';
import 'documents_api.dart';


class DocumentsScreen extends StatefulWidget {
  const DocumentsScreen({super.key});

  @override
  State<DocumentsScreen> createState() => _DocumentsScreenState();
}


class _DocumentsScreenState extends State<DocumentsScreen> {
  List<DocumentItem> _documents = [];

  bool _loading = true;
  bool _uploading = false;

  String? _error;

  @override
  void initState() {
    super.initState();
    _loadDocuments();
  }

  // ============================================================
  // DOCUMENT LOADING
  // ============================================================

  Future<void> _loadDocuments() async {
    if (mounted) {
      setState(() {
        _loading = true;
        _error = null;
      });
    }

    try {
      final documents = await DocumentsApi.getDocuments();

      if (!mounted) return;

      setState(() {
        _documents = documents;
        _loading = false;
      });
    } catch (error) {
      if (!mounted) return;

      setState(() {
        _loading = false;
        _error = error.toString();
      });
    }
  }

  // ============================================================
  // FILE UPLOAD
  // ============================================================

  Future<void> _pickAndUpload() async {
    if (_uploading) return;

    try {
      final file = await FilePicker.pickFile(
        type: FileType.custom,
        allowedExtensions: [
          'pdf',
          'docx',
          'pptx',
          'xlsx',
        ],
      );

      if (file == null || !mounted) return;

      setState(() {
        _uploading = true;
      });

      final result = await DocumentsApi.uploadDocument(file);

      await _loadDocuments();

      if (!mounted) return;

      final message = result.status == 'duplicate'
          ? '${result.document.originalFilename} is already in your library.'
          : '${result.document.originalFilename} uploaded successfully.';

      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text(message),
          behavior: SnackBarBehavior.floating,
        ),
      );
    } catch (error) {
      if (!mounted) return;

      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text('Upload failed: $error'),
          backgroundColor: Colors.red.shade900,
          behavior: SnackBarBehavior.floating,
        ),
      );
    } finally {
      if (mounted) {
        setState(() {
          _uploading = false;
        });
      }
    }
  }

  // ============================================================
  // DOWNLOAD ORIGINAL
  // ============================================================

  Future<void> _saveOriginal(DocumentItem document) async {
    try {
      final bytes = await DocumentsApi.getOriginal(
        document.documentId,
      );

      final savedUri = await FilePicker.saveFile(
        dialogTitle: 'Save original document',
        fileName: document.originalFilename,
        bytes: bytes,
      );

      if (!mounted || savedUri == null) return;

      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text('Original document saved successfully.'),
          behavior: SnackBarBehavior.floating,
        ),
      );
    } catch (error) {
      if (!mounted) return;

      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text('Download failed: $error'),
          backgroundColor: Colors.red.shade900,
        ),
      );
    }
  }

  // ============================================================
  // DELETE (the server requires the user's approval)
  // ============================================================

  Future<void> _deleteDocument(DocumentItem document) async {
    try {
      final request = await DocumentsApi.requestDelete(document.documentId);
      if (!mounted) return;

      final approve = await showApprovalDialog(context, request);
      if (approve == null) return; // expired without a decision

      await DocumentsApi.decideApproval(request.id, approve: approve);
      if (!approve) return;

      await DocumentsApi.confirmDelete(document.documentId, request.id);
      if (!mounted) return;

      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text('${document.originalFilename} deleted.'),
          behavior: SnackBarBehavior.floating,
        ),
      );
      await _loadDocuments();
    } catch (error) {
      if (!mounted) return;

      ScaffoldMessenger.of(context).showSnackBar(
        SnackBar(
          content: Text('Delete failed: $error'),
          backgroundColor: Colors.red.shade900,
        ),
      );
    }
  }

  // ============================================================
  // MARKDOWN PREVIEW
  // ============================================================

  Future<void> _showPreview(DocumentItem document) async {
    final markdownFuture = DocumentsApi.getMarkdown(
      document.documentId,
    );

    await showDialog<void>(
      context: context,
      builder: (dialogContext) {
        final screenSize = MediaQuery.sizeOf(dialogContext);

        return Dialog(
          backgroundColor: const Color(0xFF141B25),
          insetPadding: const EdgeInsets.all(24),
          child: SizedBox(
            width: screenSize.width * 0.75 > 1000
                ? 1000
                : screenSize.width * 0.75,
            height: screenSize.height * 0.82,
            child: Column(
              children: [
                Padding(
                  padding: const EdgeInsets.fromLTRB(
                    22, 18, 14, 18,
                  ),
                  child: Row(
                    children: [
                      const Icon(
                        Icons.description_outlined,
                        color: Color(0xFF9AA9FF),
                      ),
                      const SizedBox(width: 12),
                      Expanded(
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.start,
                          children: [
                            Text(
                              document.originalFilename,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: const TextStyle(
                                fontWeight: FontWeight.w600,
                                fontSize: 15,
                              ),
                            ),
                            const SizedBox(height: 4),
                            const Text(
                              'MARKDOWN PREVIEW',
                              style: TextStyle(
                                color: Colors.white54,
                                fontSize: 10,
                                letterSpacing: 1.2,
                              ),
                            ),
                          ],
                        ),
                      ),
                      IconButton(
                        tooltip: 'Save original',
                        onPressed: () {
                          _saveOriginal(document);
                        },
                        icon: const Icon(
                          Icons.download_outlined,
                        ),
                      ),
                      IconButton(
                        tooltip: 'Close',
                        onPressed: () {
                          Navigator.pop(dialogContext);
                        },
                        icon: const Icon(Icons.close),
                      ),
                    ],
                  ),
                ),
                const Divider(
                  height: 1,
                  color: Color(0xFF303A48),
                ),
                Expanded(
                  child: FutureBuilder<String>(
                    future: markdownFuture,
                    builder: (context, snapshot) {
                      if (snapshot.connectionState ==
                          ConnectionState.waiting) {
                        return const Center(
                          child: CircularProgressIndicator(),
                        );
                      }

                      if (snapshot.hasError) {
                        return Center(
                          child: Padding(
                            padding: const EdgeInsets.all(24),
                            child: Text(
                              'Could not load document:\n${snapshot.error}',
                              textAlign: TextAlign.center,
                            ),
                          ),
                        );
                      }

                      return Markdown(
                        data: snapshot.data ?? '',
                        selectable: true,
                        padding: const EdgeInsets.fromLTRB(
                          28, 22, 28, 40,
                        ),
                        styleSheet: MarkdownStyleSheet.fromTheme(
                          legacy.Theme.of(context),
                        ).copyWith(
                          p: const TextStyle(
                            color: Color(0xFFE3E8F1),
                            fontSize: 14,
                            height: 1.7,
                          ),
                          h1: const TextStyle(
                            color: Colors.white,
                            fontSize: 25,
                            fontWeight: FontWeight.bold,
                          ),
                          h2: const TextStyle(
                            color: Color(0xFFE8EDF7),
                            fontSize: 20,
                            fontWeight: FontWeight.w600,
                          ),
                          h3: const TextStyle(
                            color: Color(0xFFE8EDF7),
                            fontSize: 17,
                            fontWeight: FontWeight.w600,
                          ),
                          code: const TextStyle(
                            color: Color(0xFFAFC0FF),
                            fontFamily: 'monospace',
                          ),
                          tableBorder: TableBorder.all(
                            color: const Color(0xFF394455),
                            borderRadius: BorderRadius.circular(6),
                          ),
                        ),
                      );
                    },
                  ),
                ),
              ],
            ),
          ),
        );
      },
    );
  }

  // ============================================================
  // FORMATTING
  // ============================================================

  String _formatSize(int bytes) {
    if (bytes < 1024) {
      return '$bytes B';
    }

    if (bytes < 1024 * 1024) {
      return '${(bytes / 1024).toStringAsFixed(1)} KB';
    }

    return '${(bytes / (1024 * 1024)).toStringAsFixed(1)} MB';
  }

  IconData _documentIcon(String type) {
    return switch (type.toLowerCase()) {
      'pdf' => Icons.picture_as_pdf_outlined,
      'docx' => Icons.description_outlined,
      'pptx' => Icons.slideshow_outlined,
      'xlsx' => Icons.table_chart_outlined,
      _ => Icons.insert_drive_file_outlined,
    };
  }

  Color _documentColor(String type) {
    return switch (type.toLowerCase()) {
      'pdf' => const Color(0xFFFF8585),
      'docx' => const Color(0xFF78A9FF),
      'pptx' => const Color(0xFFFFB86C),
      'xlsx' => const Color(0xFF70D6AE),
      _ => const Color(0xFF9AA9FF),
    };
  }

  String _documentDescription(DocumentItem document) {
    final parts = <String>[
      document.fileType.toUpperCase(),
      _formatSize(document.sizeBytes),
    ];

    if (document.pageCount > 0) {
      parts.add('${document.pageCount} pages');
    } else {
      parts.add('${document.unitCount} content units');
    }

    return parts.join('  ·  ');
  }

  // ============================================================
  // DOCUMENT CARD
  // ============================================================

  Widget _documentCard(DocumentItem document) {
    final color = _documentColor(document.fileType);

    return Container(
      margin: const EdgeInsets.only(bottom: 12),
      decoration: BoxDecoration(
        color: const Color(0xFF171F2B),
        border: Border.all(
          color: const Color(0xFF2B3544),
        ),
        borderRadius: BorderRadius.circular(15),
      ),
      child: InkWell(
        onTap: () => _showPreview(document),
        borderRadius: BorderRadius.circular(15),
        child: Padding(
          padding: const EdgeInsets.all(17),
          child: Row(
            children: [
              Container(
                width: 52,
                height: 58,
                decoration: BoxDecoration(
                  color: color.withValues(alpha: 0.12),
                  borderRadius: BorderRadius.circular(12),
                ),
                child: Icon(
                  _documentIcon(document.fileType),
                  color: color,
                  size: 27,
                ),
              ),
              const SizedBox(width: 16),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      document.originalFilename,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                        fontSize: 14,
                        fontWeight: FontWeight.w600,
                        color: Color(0xFFE8EDF7),
                      ),
                    ),
                    const SizedBox(height: 7),
                    Text(
                      _documentDescription(document),
                      style: const TextStyle(
                        fontSize: 11,
                        color: Color(0xFF8D9AAE),
                      ),
                    ),
                    const SizedBox(height: 9),
                    Row(
                      children: [
                        const Icon(
                          Icons.check_circle,
                          color: Color(0xFF70D6AE),
                          size: 13,
                        ),
                        const SizedBox(width: 6),
                        Text(
                          document.processingStatus.toUpperCase(),
                          style: const TextStyle(
                            color: Color(0xFF70D6AE),
                            fontSize: 9,
                            fontWeight: FontWeight.w700,
                            letterSpacing: 0.7,
                          ),
                        ),
                      ],
                    ),
                    if (document.warnings.isNotEmpty)
                      Padding(
                        padding: const EdgeInsets.only(top: 7),
                        child: Text(
                          '${document.warnings.length} processing warning(s)',
                          style: const TextStyle(
                            color: Colors.orangeAccent,
                            fontSize: 10,
                          ),
                        ),
                      ),
                  ],
                ),
              ),
              IconButton(
                tooltip: 'Save original',
                onPressed: () => _saveOriginal(document),
                icon: const Icon(
                  Icons.download_outlined,
                  color: Color(0xFF9EADC0),
                ),
              ),
              IconButton(
                tooltip: 'Delete document',
                onPressed: () => _deleteDocument(document),
                icon: const Icon(
                  Icons.delete_outline,
                  color: Color(0xFF9EADC0),
                ),
              ),
              const Icon(
                Icons.chevron_right,
                color: Color(0xFF718096),
              ),
            ],
          ),
        ),
      ),
    );
  }

  // ============================================================
  // MAIN BUILD
  // ============================================================

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFF0B0F15),
      appBar: AppBar(
        backgroundColor: const Color(0xFF0D1118),
        foregroundColor: Colors.white,
        title: const Row(
          children: [
            Icon(
              Icons.folder_open,
              color: Color(0xFF9AA9FF),
            ),
            SizedBox(width: 12),
            Text('Document Library'),
          ],
        ),
        actions: [
          IconButton(
            tooltip: 'Refresh',
            onPressed: _loading ? null : _loadDocuments,
            icon: const Icon(Icons.refresh),
          ),
          const SizedBox(width: 8),
        ],
      ),
      body: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 1100),
          child: Padding(
            padding: const EdgeInsets.all(26),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                _buildUploadPanel(),
                const SizedBox(height: 30),
                _buildLibraryHeader(),
                const SizedBox(height: 14),
                Expanded(
                  child: _buildDocumentList(),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }

  // ============================================================
  // UPLOAD PANEL
  // ============================================================

  Widget _buildUploadPanel() {
    return Container(
      padding: const EdgeInsets.all(22),
      decoration: BoxDecoration(
        color: const Color(0xFF151C28),
        borderRadius: BorderRadius.circular(17),
        border: Border.all(
          color: const Color(0xFF303C50),
        ),
      ),
      child: Row(
        children: [
          Container(
            width: 56,
            height: 56,
            decoration: BoxDecoration(
              color: const Color(0xFF8298FF).withValues(alpha: 0.12),
              borderRadius: BorderRadius.circular(14),
            ),
            child: const Icon(
              Icons.cloud_upload_outlined,
              color: Color(0xFF9AA9FF),
              size: 29,
            ),
          ),
          const SizedBox(width: 17),
          const Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  'Add documents to SOLOMON',
                  style: TextStyle(
                    color: Color(0xFFE8EDF7),
                    fontSize: 15,
                    fontWeight: FontWeight.w600,
                  ),
                ),
                SizedBox(height: 6),
                Text(
                  'PDF, DOCX, PPTX and XLSX · Maximum 100 MB',
                  style: TextStyle(
                    color: Color(0xFF8D9AAE),
                    fontSize: 11,
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(width: 12),
          FilledButton.icon(
            onPressed: _uploading ? null : _pickAndUpload,
            icon: _uploading
                ? const SizedBox(
                    width: 16,
                    height: 16,
                    child: CircularProgressIndicator(
                      strokeWidth: 2,
                    ),
                  )
                : const Icon(Icons.add),
            label: Text(
              _uploading ? 'Processing...' : 'Upload',
            ),
          ),
        ],
      ),
    );
  }

  // ============================================================
  // LIBRARY HEADER
  // ============================================================

  Widget _buildLibraryHeader() {
    return Row(
      children: [
        const Expanded(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                'YOUR DOCUMENTS',
                style: TextStyle(
                  color: Color(0xFFE8EDF7),
                  fontSize: 12,
                  fontWeight: FontWeight.w700,
                  letterSpacing: 1.1,
                ),
              ),
              SizedBox(height: 5),
              Text(
                'Locally stored and ready for analysis',
                style: TextStyle(
                  color: Color(0xFF7F8B9F),
                  fontSize: 11,
                ),
              ),
            ],
          ),
        ),
        Container(
          padding: const EdgeInsets.symmetric(
            horizontal: 11,
            vertical: 7,
          ),
          decoration: BoxDecoration(
            color: const Color(0xFF1A2432),
            borderRadius: BorderRadius.circular(30),
            border: Border.all(
              color: const Color(0xFF34445A),
            ),
          ),
          child: Text(
            '${_documents.length} files',
            style: const TextStyle(
              color: Color(0xFFB5C2D7),
              fontSize: 11,
              fontWeight: FontWeight.w600,
            ),
          ),
        ),
      ],
    );
  }

  // ============================================================
  // DOCUMENT LIST
  // ============================================================

  Widget _buildDocumentList() {
    if (_loading) {
      return const Center(
        child: CircularProgressIndicator(),
      );
    }

    if (_error != null) {
      return Center(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            const Icon(
              Icons.cloud_off_outlined,
              size: 38,
              color: Colors.orangeAccent,
            ),
            const SizedBox(height: 12),
            const Text('Cannot load document library'),
            const SizedBox(height: 8),
            Text(
              _error!,
              textAlign: TextAlign.center,
              style: const TextStyle(
                color: Colors.white54,
                fontSize: 12,
              ),
            ),
            const SizedBox(height: 16),
            FilledButton.tonalIcon(
              onPressed: _loadDocuments,
              icon: const Icon(Icons.refresh),
              label: const Text('Retry'),
            ),
          ],
        ),
      );
    }

    if (_documents.isEmpty) {
      return Center(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            const Icon(
              Icons.folder_open_outlined,
              size: 55,
              color: Color(0xFF58667A),
            ),
            const SizedBox(height: 16),
            const Text(
              'Your library is empty',
              style: TextStyle(
                color: Color(0xFFE0E6F0),
                fontSize: 16,
                fontWeight: FontWeight.w600,
              ),
            ),
            const SizedBox(height: 7),
            const Text(
              'Upload a document to get started.',
              style: TextStyle(
                color: Color(0xFF7F8B9F),
                fontSize: 12,
              ),
            ),
          ],
        ),
      );
    }

    return ListView.builder(
      itemCount: _documents.length,
      itemBuilder: (context, index) {
        return _documentCard(_documents[index]);
      },
    );
  }
}
