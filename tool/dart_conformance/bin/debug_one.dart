import 'dart:async';

import 'package:dart_conformance/src/ast_converter.dart';
import 'package:dart_conformance/src/shims/expect_bridge.dart';
import 'package:dart_conformance/src/shims/reload_test_bridge.dart';
import 'package:dart_conformance/src/test_discovery.dart';
import 'package:tom_d4rt_ast/runtime.dart';

Future<void> main(List<String> args) async {
  final filter = args.isEmpty ? 'hot_reload/' : args[0];
  final cases = discoverHotReloadTests('.sdk_cache', filter: filter);
  final bundler = ConformanceBundler(sdkCacheDir: '.sdk_cache');
  for (final tc in cases) {
    if (tc.isSkipped) {
      print('SKIP ${tc.id} ${tc.skipReason}');
      continue;
    }
    print('=== ${tc.id}');
    final registry = DeclarationRegistry();
    final asyncTracker = AsyncTestTracker();
    final runner = D4rtRunner(declarationRegistry: registry)
      ..grant(FilesystemPermission.any)
      ..grant(NetworkPermission.any)
      ..grant(ProcessRunPermission.any)
      ..grant(IsolatePermission.any)
      ..grant(DangerousPermission.any);
    final gens = <int, Map<String, String>>{};
    tc.generations.forEach((g, files) {
      gens[g] = files.map((path, src) {
        final lines = src.split('\n');
        final out = <String>[];
        for (var i = 0; i < lines.length; i++) {
          if (lines[i].contains('Expect.') ||
              lines[i].contains('await hotReload') ||
              lines[i].contains('return deleted') ||
              lines[i].contains('return changed') ||
              lines[i].contains('helperCompleter.complete')) {
            final esc = lines[i].replaceAll("'", '').trim();
            out.add("print('GEN$g:${i + 1} $esc');");
          }
          out.add(lines[i]);
        }
        return MapEntry(path, out.join('\n'));
      });
    });
    final session = HotReloadSession(
      runner: runner,
      bundler: bundler,
      generations: gens,
      expectedErrors: tc.expectedErrors,
      packageName: 'hot_reload_test',
    );
    registerExpectBridges(runner, asyncTracker: asyncTracker);
    registerReloadTestBridge(runner, session);
    runner.onUncaughtError = (e, st) {
      print('UNCAUGHT: $e\n$st');
    };
    try {
      final gen0 = bundler.compileVirtualProject(
        files: gens[0]!,
        packageName: 'hot_reload_test',
      );
      final raw = runner.executeBundle(
        gen0.bundle,
        entryPoint: gen0.bundle.entryPointUri,
        moduleFingerprints: gen0.fingerprints,
      );
      if (raw is Future) await raw.timeout(const Duration(seconds: 10));
      print('RESULT: PASS');
    } catch (e, st) {
      print('RESULT: FAIL $e\n$st');
    }
  }
}
