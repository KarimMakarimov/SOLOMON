import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:solomon_app/api_auth.dart';

void main() {
  group('token file path', () {
    test('explicit setting wins', () {
      expect(
        ApiAuth.tokenFilePathFor({
          'SOLOMON_API_TOKEN_FILE': '/tmp/t',
          'XDG_RUNTIME_DIR': '/run/user/1000',
        }),
        '/tmp/t',
      );
    });

    test('runtime directory', () {
      expect(
        ApiAuth.tokenFilePathFor({
          'XDG_RUNTIME_DIR': '/run/user/1000',
          'HOME': '/home/u',
        }),
        '/run/user/1000/solomon/api-token',
      );
    });

    test('falls back to the home state directory', () {
      expect(
        ApiAuth.tokenFilePathFor({'HOME': '/home/u'}),
        '/home/u/.local/state/solomon/api-token',
      );
      expect(
        ApiAuth.tokenFilePathFor({'XDG_RUNTIME_DIR': 'relative', 'HOME': '/h'}),
        '/h/.local/state/solomon/api-token',
      );
    });
  });

  group('token and headers', () {
    test('reads, trims and caches the token', () {
      var reads = 0;
      final auth = ApiAuth(
        environment: {'SOLOMON_API_TOKEN_FILE': '/t'},
        readFile: (path) {
          reads++;
          expect(path, '/t');
          return 'abc\n';
        },
      );
      expect(auth.token(), 'abc');
      expect(auth.headers({'Content-Type': 'application/json'}), {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer abc',
      });
      expect(reads, 1);
    });

    test('no header and a clear hint when the file is missing', () {
      final auth = ApiAuth(
        environment: {'SOLOMON_API_TOKEN_FILE': '/missing'},
        readFile: (_) => null,
      );
      expect(auth.token(), isNull);
      expect(auth.headers(), isEmpty);
      expect(auth.missingTokenHint(), contains('/missing'));
    });

    test('empty file counts as missing', () {
      final auth = ApiAuth(environment: {}, readFile: (_) => '  \n');
      expect(auth.token(), isNull);
    });
  });

  group('send', () {
    test('retries once with a new token after 401', () async {
      var fileContent = 'old';
      final auth = ApiAuth(environment: {}, readFile: (_) => fileContent);
      final seen = <String?>[];
      auth.token();
      fileContent = 'new'; // backend restarted
      final response = await auth.send((headers) async {
        seen.add(headers['Authorization']);
        return http.Response('', seen.length == 1 ? 401 : 200);
      });
      expect(response.statusCode, 200);
      expect(seen, ['Bearer old', 'Bearer new']);
    });

    test('does not retry when the token did not change', () async {
      final auth = ApiAuth(environment: {}, readFile: (_) => 'same');
      var calls = 0;
      final response = await auth.send((headers) async {
        calls++;
        return http.Response('', 401);
      });
      expect(response.statusCode, 401);
      expect(calls, 1);
    });

    test('does not retry other errors', () async {
      final auth = ApiAuth(environment: {}, readFile: (_) => 't');
      var calls = 0;
      final response = await auth.send((headers) async {
        calls++;
        return http.Response('', 500);
      });
      expect(response.statusCode, 500);
      expect(calls, 1);
    });

    test('picks up a token written after start', () async {
      String? fileContent;
      final auth = ApiAuth(environment: {}, readFile: (_) => fileContent);
      final seen = <String?>[];
      expect(auth.token(), isNull);
      fileContent = 'fresh';
      await auth.send((headers) async {
        seen.add(headers['Authorization']);
        return http.Response('', seen.length == 1 ? 401 : 200);
      });
      expect(seen, [null, 'Bearer fresh']);
    });
  });
}
