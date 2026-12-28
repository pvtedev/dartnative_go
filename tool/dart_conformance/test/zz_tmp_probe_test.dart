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
      LanguageTestCase(
        id: 'language/sample/sample_test',
        category: 'sample',
        filePath: file.path,
        relativePath: 'sample_test.dart',
        source: source,
      ),
      bundler: bundler,
    );
    return '$name => ${res.status.wireName} | ${res.errorDetail ?? ''}';
  } finally {
    tmp.deleteSync(recursive: true);
  }
}

void main() {
  test('probe', () async {
    print(await runSnippet('45313', r'''
void testme<TT extends T Function<T>(T)>() {}
main() {
  throw 'RT=' + testme.runtimeType.toString();
}
'''));
    print(await runSnippet('46816', r'''
class A<X extends num> {
  void f<Y extends X>(Y y) {}
}
typedef Func = void Function<Y extends int>(Y);
main() {
  A<num> a = new A<int>();
  dynamic f = (a as A<int>).f;
  throw 'RT=' + f.runtimeType.toString() + ' IS=' + (f is Func).toString();
}
'''));
    print(await runSnippet('45313b', r'''
typedef TEST_TYPEDEF<TT extends T Function<T>(T)> =
    void Function<TTT extends TT>();
void testme<TT extends T Function<T>(T)>() {}
main() {
  throw 'RT=' + testme.runtimeType.toString();
}
'''));
  });
}
