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
    print(await runSnippet('fsub2', r'''
import 'package:expect/expect.dart';
typedef void T1(int? a, int? b);
class C<T, S, U> {
  get m1 => (T? a, S? b) {};
}
main() {
  var c2 = new C<int, double, int>();
  var f = c2.m1;
  Expect.equals('rt?', f.runtimeType.toString());
  Expect.equals('isT1?', (f is T1).toString());
  Expect.equals('mk?', (f is void Function(int?, double?)).toString());
  Expect.equals('dyn?', (f is void Function(int?, int?)).toString());
}
'''));
    print(await runSnippet('fsub0', r'''
import 'package:expect/expect.dart';
typedef void t_int_();
void void_() {}
void main() {
  int int_() => 0;
  Expect.equals('r1', 'v=${void_} rf=${void_.runtimeType} ii=${int_ is t_int_} vi=${void_ is t_int_} iv=${int_ is void Function()} vv=${void_ is void Function()} vk=${void_ is int Function()} ik=${int_ is int Function()}');
}
'''));
  });
}
