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
    print(await runSnippet('nullable', r'''
import 'package:expect/expect.dart';
main() {
  var x1 = <int?>[null];
  final r = <String>[];
  void ck(String n, bool b) { r.add('$n=$b'); }
  try { Expect.type<List<int?>>(x1); r.add('typeIntQ=ok'); } catch (e) { r.add('typeIntQ=$e'); }
  try { Expect.notType<List<int>>(x1); r.add('notTypeInt=ok'); } catch (e) { r.add('notTypeInt=$e'); }
  throw r.join(' || ') + ' rt=' + x1.runtimeType.toString();
}
'''));;;
  });
}
