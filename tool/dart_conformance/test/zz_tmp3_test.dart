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
    print(await runSnippet('simple', r'''
import 'dart:async';
class SimpleBoundTests<T> {
  T g1<S extends FutureOr<T>?>() => throw "Unused";
  T g2<R extends Future<T>?>() => throw "Unused";
}
void main() {
  final a = SimpleBoundTests<Null>();
  throw 'g1=${a.g1.runtimeType} || g2=${a.g2.runtimeType}';
}
'''));
  });
}
