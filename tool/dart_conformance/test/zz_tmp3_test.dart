import 'dart:io';
import 'package:dart_conformance/dart_conformance.dart';
import 'package:path/path.dart' as p;
import 'package:test/test.dart';
Future<String> runSnippet(String name, String source) async {
  final sdkCache = p.normalize(p.absolute('.sdk_cache'));
  final bundler = ConformanceBundler(sdkCacheDir: sdkCache);
  final tmp = Directory.systemTemp.createTempSync('dn_probe_');
  try {
    final file = File(p.join(tmp.path, 'sample_test.dart'));
    file.writeAsStringSync(source);
    final res = await runLanguageTestOnInterpreter(
      LanguageTestCase(id: 'language/sample/sample_test', category: 'sample', filePath: file.path, relativePath: 'sample_test.dart', source: source),
      bundler: bundler,
    );
    return '$name => ${res.status.wireName} | ${res.errorDetail ?? ''}';
  } finally {
    tmp.deleteSync(recursive: true);
  }
}
void main() {
  test('probe', () async {
    for (final entry in {
      'f1raw': r'''
import 'dart:async';
class Embed<T> {}
Type extractFutureOrType<T>() => Embed<FutureOr<T>>().runtimeType;
main() { throw extractFutureOrType().toString(); }
''',
      'f1dyn': r'''
import 'dart:async';
class Embed<T> {}
Type extractFutureOrType<T>() => Embed<FutureOr<T>>().runtimeType;
main() { throw extractFutureOrType<dynamic>().toString(); }
''',
      'f2raw': r'''
import 'dart:async';
Type extractFutureOrType<T>() => FutureOr<T>;
main() { throw extractFutureOrType().toString(); }
''',
      'f2dyn': r'''
import 'dart:async';
Type extractFutureOrType<T>() => FutureOr<T>;
main() { throw extractFutureOrType<dynamic>().toString(); }
''',
    }.entries) {
      print(await runSnippet(entry.key, entry.value));
    }
  });
}
