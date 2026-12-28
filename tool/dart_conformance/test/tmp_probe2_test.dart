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
    print(await runSnippet('allows', r'''
import "package:expect/expect.dart";
import "package:expect/variations.dart" as v;
dynamic dynamicNull = null;
bool allowsArgument(T Function<T>() fn) => true;
main() {
  print('checked=${v.checkedParameters}');
  try { allowsArgument(dynamicNull); print('NO THROW'); } catch (e) { print('THREW $e'); }
}
'''));
  });
}
