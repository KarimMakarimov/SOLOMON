import 'dart:convert';
import 'dart:typed_data';

import 'package:file_picker/file_picker.dart';
import 'package:http/http.dart' as http;

import 'api_auth.dart';
import 'approval_dialog.dart';


class DocumentItem {
  final String documentId;
  final String originalFilename;
  final String fileType;
  final int sizeBytes;
  final int pageCount;
  final int unitCount;
  final String processingStatus;
  final String? parserVersion;
  final Map<String, dynamic> metadata;
  final List<dynamic> warnings;
  final DateTime? createdAt;

  const DocumentItem({
    required this.documentId,
    required this.originalFilename,
    required this.fileType,
    required this.sizeBytes,
    required this.pageCount,
    required this.unitCount,
    required this.processingStatus,
    this.parserVersion,
    this.metadata = const {},
    this.warnings = const [],
    this.createdAt,
  });

  factory DocumentItem.fromJson(Map<String, dynamic> json) {
    final metadataValue = json['document_metadata'];
    final warningsValue = json['warnings'];

    return DocumentItem(
      documentId: json['document_id']?.toString() ?? '',
      originalFilename:
          json['original_filename']?.toString() ?? 'Unknown document',
      fileType: json['file_type']?.toString() ?? '',
      sizeBytes: (json['size_bytes'] as num?)?.toInt() ?? 0,
      pageCount: (json['page_count'] as num?)?.toInt() ?? 0,
      unitCount: (json['unit_count'] as num?)?.toInt() ?? 0,
      processingStatus:
          json['processing_status']?.toString() ?? 'unknown',
      parserVersion: json['parser_version']?.toString(),
      metadata: metadataValue is Map
          ? Map<String, dynamic>.from(metadataValue)
          : const {},
      warnings: warningsValue is List ? warningsValue : const [],
      createdAt: DateTime.tryParse(
        json['created_at']?.toString() ?? '',
      ),
    );
  }
}


class DocumentUploadResult {
  final String status;
  final DocumentItem document;

  const DocumentUploadResult({
    required this.status,
    required this.document,
  });
}


class DocumentsApi {
  static const String baseUrl = 'http://127.0.0.1:8001';

  static String _errorMessage(http.Response response) {
    if (response.statusCode == 401) {
      return ApiAuth.instance.missingTokenHint();
    }
    try {
      final body = jsonDecode(response.body);

      if (body is Map) {
        return body['detail']?.toString() ?? response.body;
      }
    } catch (_) {
      // Keep the original response body when it is not JSON.
    }

    return response.body.isEmpty
        ? 'HTTP ${response.statusCode}'
        : response.body;
  }

  static Map<String, dynamic> _decodeObject(String body) {
    final decoded = jsonDecode(body);

    if (decoded is! Map) {
      throw const FormatException('Unexpected API response.');
    }

    return Map<String, dynamic>.from(decoded);
  }

  static Future<List<DocumentItem>> getDocuments({
    int limit = 100,
    int offset = 0,
  }) async {
    final uri = Uri.parse('$baseUrl/documents').replace(
      queryParameters: {
        'limit': limit.toString(),
        'offset': offset.toString(),
      },
    );

    final response = await ApiAuth.instance
        .send((auth) => http.get(uri, headers: auth))
        .timeout(const Duration(seconds: 30));

    if (response.statusCode != 200) {
      throw Exception(_errorMessage(response));
    }

    final body = _decodeObject(response.body);
    final items = body['items'];

    if (items is! List) {
      throw const FormatException(
        'Invalid document library response.',
      );
    }

    return items.map((item) {
      return DocumentItem.fromJson(
        Map<String, dynamic>.from(item as Map),
      );
    }).toList();
  }

  static Future<DocumentUploadResult> uploadDocument(
    PlatformFile file,
  ) async {
    final extension = file.extension?.toLowerCase();

    const supportedExtensions = {
      'pdf',
      'docx',
      'pptx',
      'xlsx',
    };

    if (extension == null ||
        !supportedExtensions.contains(extension)) {
      throw Exception('Unsupported file format: ${file.name}');
    }

    final length = file.lengthSync() ?? await file.length();

    if (length == null || length <= 0) {
      throw Exception('Cannot read file: ${file.name}');
    }

    // A new request (and file stream) per attempt: ApiAuth may retry once.
    http.MultipartRequest build(Map<String, String> auth) {
      return http.MultipartRequest(
          'POST',
          Uri.parse('$baseUrl/documents/upload'),
        )
        ..headers.addAll(auth)
        ..files.add(
          http.MultipartFile(
            'file',
            file.readAsByteStream(),
            length,
            filename: file.name,
          ),
        );
    }

    final client = http.Client();

    try {
      final streamedResponse = await ApiAuth.instance
          .send((auth) => client.send(build(auth)))
          .timeout(const Duration(minutes: 5));

      final response = await http.Response.fromStream(
        streamedResponse,
      ).timeout(const Duration(minutes: 1));

      if (response.statusCode != 200) {
        throw Exception(_errorMessage(response));
      }

      final body = _decodeObject(response.body);
      final documentJson = body['document'];

      if (documentJson is! Map) {
        throw const FormatException(
          'Upload response does not contain a document.',
        );
      }

      return DocumentUploadResult(
        status: body['status']?.toString() ?? 'unknown',
        document: DocumentItem.fromJson(
          Map<String, dynamic>.from(documentJson),
        ),
      );
    } finally {
      client.close();
    }
  }

  // ------------------------------------------------------------
  // DELETE (roadmap 3.9): two steps, the server requires an approval
  // ------------------------------------------------------------

  /// Approval request from the 202 body of `DELETE /documents/{id}`.
  static ApprovalRequest parseDeleteApproval(String body) {
    final decoded = _decodeObject(body);
    final approval = decoded['approval'];
    final request = approval is Map
        ? ApprovalRequest.fromEvent(Map<String, dynamic>.from(approval))
        : null;
    if (decoded['status'] != 'approval_required' || request == null) {
      throw const FormatException('Unexpected delete response.');
    }
    return request;
  }

  /// Step 1: asks the server to delete; returns the approval to show.
  static Future<ApprovalRequest> requestDelete(String documentId) async {
    final response = await ApiAuth.instance
        .send(
          (auth) => http.delete(
            Uri.parse('$baseUrl/documents/${Uri.encodeComponent(documentId)}'),
            headers: auth,
          ),
        )
        .timeout(const Duration(seconds: 15));

    if (response.statusCode != 202) {
      throw Exception(_errorMessage(response));
    }
    return parseDeleteApproval(response.body);
  }

  static Future<void> decideApproval(
    String approvalId, {
    required bool approve,
  }) async {
    final response = await ApiAuth.instance
        .send(
          (auth) => http.post(
            Uri.parse('$baseUrl/approvals/${Uri.encodeComponent(approvalId)}'),
            headers: {'Content-Type': 'application/json', ...auth},
            body: jsonEncode({'decision': approve ? 'approve' : 'deny'}),
          ),
        )
        .timeout(const Duration(seconds: 10));

    if (response.statusCode != 200) {
      throw Exception(_errorMessage(response));
    }
  }

  /// Step 2: deletes with the approved request; valid once.
  static Future<void> confirmDelete(String documentId, String approvalId) async {
    final uri = Uri.parse(
      '$baseUrl/documents/${Uri.encodeComponent(documentId)}',
    ).replace(queryParameters: {'approval_id': approvalId});
    final response = await ApiAuth.instance
        .send((auth) => http.delete(uri, headers: auth))
        .timeout(const Duration(seconds: 30));

    if (response.statusCode != 200) {
      throw Exception(_errorMessage(response));
    }
  }

  static Future<String> getMarkdown(String documentId) async {
    final response = await ApiAuth.instance
        .send(
          (auth) => http.get(
            Uri.parse('$baseUrl/documents/$documentId/markdown'),
            headers: auth,
          ),
        )
        .timeout(const Duration(minutes: 2));

    if (response.statusCode != 200) {
      throw Exception(_errorMessage(response));
    }

    return response.body;
  }

  static Future<Uint8List> getOriginal(String documentId) async {
    final response = await ApiAuth.instance
        .send(
          (auth) => http.get(
            Uri.parse('$baseUrl/documents/$documentId/original'),
            headers: auth,
          ),
        )
        .timeout(const Duration(minutes: 2));

    if (response.statusCode != 200) {
      throw Exception(_errorMessage(response));
    }

    return response.bodyBytes;
  }
}
