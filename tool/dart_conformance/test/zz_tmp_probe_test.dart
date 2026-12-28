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
    print(await runSnippet('33392', r'''
import 'dart:async';
import 'package:expect/expect.dart';
class B extends A<B> {}
class A<T> {
  int x(FutureOr<T> v) => 42;
}
void main() {
  Expect.equals(new B().x(new B()), 42);
}
'''));
    print(await runSnippet('45529', r'''
import "package:expect/expect.dart";
void main() {
  final baz = Foo<Null>().baz;
  Expect.equals(Baz<Bar<Null>?>, baz.runtimeType);
  baz.v = baz.v;
}
class Bar<T> {}
class Foo<T> extends Quux<Bar<T>> {}
class Baz<T> { Baz(this.v); T v; }
class Quux<T> { final baz = Baz<T?>(null); }
'''));
    print(await runSnippet('futureOr_norm', r'''
import 'dart:async';
import 'package:expect/expect.dart';
Type extractType<T>() => T;
class Embed<T> {}
Type extractFutureOrType<T>() => Embed<FutureOr<T>>().runtimeType;
void main() {
  print('a=' + extractType<FutureOr>().toString() + ' b=' + extractType<dynamic>().toString());
  Expect.equals(extractType<FutureOr>(), extractType<dynamic>());
  Expect.equals(extractType<FutureOr<Object>>(), extractType<Object>());
  Expect.equals(extractType<Embed<dynamic>>(), extractFutureOrType());
}
'''));
    print(await runSnippet('future_or_never', r'''
import 'dart:async';
import 'package:expect/expect.dart';
bool typeTest<T>(dynamic val) => val is T;
bool futureOrTypeTest<T>(dynamic val) => val is FutureOr<T>;
Type typeOf<T>() => T;
void main() {
  print('1=' + typeTest<FutureOr<Never?>>(null).toString());
  print('2=' + futureOrTypeTest<Never?>(null).toString());
  print('3=' + typeTest<FutureOr<Never>>(null).toString());
  print('4=' + futureOrTypeTest<Never>(null).toString());
  print('5=' + typeTest<FutureOr<Never>?>(null).toString());
  final nullable = typeOf<FutureOr<Never>?>();
  final expected = typeOf<Future<Never>?>();
  print('n=$nullable e=$expected eq=${nullable == expected}');
  final values = <FutureOr<Never>?>[null];
  print('isListFutureNever=${values is List<Future<Never>>}');
}
'''));
  });
}
