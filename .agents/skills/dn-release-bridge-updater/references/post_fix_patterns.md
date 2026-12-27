# Bridge Post-Fix (`DN-PATCH`) Patterns & Troubleshooting Reference

When `dart run tool/d4rtgen_ast.dart` regenerates `lib/src/interpreter/ast/*.b.dart`, every workaround MUST live in `_applyAstBridgePostFixes()` inside `tool/d4rtgen_ast.dart` so future regenerations never regress.

## Rules for Writing a Good `DN-PATCH`

1. **Be alias-agnostic.**
   `tom_d4rt_generator` assigns numbered import aliases (`$dartnative_12`, `$riverpod_8`, etc.) that shift whenever a package adds, removes, or reorders library files.
   - Always match aliases with a regex such as `(\$dartnative_\d+)` or discover the alias from the `import 'package:...' as (\$pkg_\d+);` header (see `_patchRiverpodGeneratorSkew` in `tool/d4rtgen_ast.dart`).
2. **Be idempotent.**
   Running `_applyAstBridgePostFixes()` twice on the same file must produce byte-identical output. Guard insertions (imports, helper functions, map keys) with `if (!content.contains(...))`.
3. **Preserve formatting.**
   `tool/d4rtgen_ast.dart` runs `dart format` after `_applyAstBridgePostFixes()`, so regenerated files always stay canonically formatted.
4. **Add a `// DN-PATCH:` comment explaining *why*.**
   Include the exact package/API name and what upstream/generator behavior caused the error so the patch can be retired once fixed upstream.
5. **Respect selective runs (`want(path)`).**
   Gate per-file helpers with `if (want('lib/src/interpreter/ast/<mod>_bridges.b.dart')) { ... }` inside `_applyAstBridgePostFixes({Set<String>? only})`.

---

## Common Failure Modes & Recipes

### 1. Shifted Import Alias (`Undefined name '$pkg_N'` or mismatched patch)

**Symptom:** An existing post-fix stopped matching after an upgrade (e.g., `$riverpod_8` became `$riverpod_9`), or a new error appears in a patched bridge.

**Fix:** Replace hardcoded alias numbers with a dynamic header lookup:

```dart
final alias = RegExp(
  r"import 'package:my_pkg/src/foo\.dart' as (\$my_pkg_\d+);",
).firstMatch(content)?.group(1);
if (alias != null) {
  content = content.replaceAll(
    RegExp(r'\$aux_my_pkg_\d+\.SomeType'),
    '$alias.SomeType',
  );
}
```

### 2. Private Default Constant (`D4.getRequiredArgTodoDefault`)

**Symptom:** Generator emits:
```dart
// TODO: Non-wrappable default: _someDefault
final x = D4.getRequiredArgTodoDefault<String>(positional, 3, 'x', 'Foo', '_someDefault');
```
This compiles or throws at runtime when callers omit the optional argument.

**Fix:** Follow `_patchDioBridges` in `tool/d4rtgen_ast.dart`: inspect the package's source in `.pub-cache` (via `.dart_tool/package_config.json`) to find the literal value of `_someDefault`, then replace the generated call with `D4.getOptionalArgWithDefault<T>(...)` or `D4.getNamedArgWithDefault<T>(...)`.

### 3. Legacy Double-Nullable Syntax (`Type??>`)

**Symptom:** Analyzer parse error on `??>` in generated generic type arguments (e.g., `sqflite` / `dartnative_sqlite`).

**Fix:** Follow `_patchSqliteBridges`:
```dart
content = content.replaceAll('??>', '?>');
```

### 4. `@experimental` Member Warnings (`experimental_member_use`)

**Symptom:** `dn analyze` reports `experimental_member_use` on a generated bridge file.

**Fix:** Add the bridge filename to `_experimentalMemberModules` in `tool/d4rtgen_ast.dart`:
```dart
const _experimentalMemberModules = {
  'dartnative_hive_bridges.b.dart',
  '<new_module>_bridges.b.dart',
};
```

### 5. `tom_d4rt_ast` `registerFunctionTypedef` Arity Mismatch

**Symptom:** `The named parameter 'requiredPositional' isn't defined` in a newly generated bridge.

**Cause:** `_stripAstFunctionTypedefArity` already handles every `*.b.dart` file in `lib/src/interpreter/ast/`, but if `tom_d4rt_generator` changes its emitted formatting, the regex in `_stripAstFunctionTypedefArity` may miss.

**Fix:** Update the regex in `_stripAstFunctionTypedefArity` in `tool/d4rtgen_ast.dart` to match the new multi-line or single-line emission.

### 6. Const Empty List / Type Inference Error (`const []`)

**Symptom:** Analyzer error: `The argument type 'List<dynamic>' can't be assigned to the parameter type 'List<int>'` (e.g., `showActionSheet` default `const []`).

**Fix:** Match with an alias-agnostic regex and specialize the literal (`const <int>[]`), as done in `_applyAstBridgePostFixes` for `dartnative_bridges.b.dart`.

### 7. Callback Returning Interpreted `Widget` or Subclass

**Symptom:** Runtime `ArgumentError` or `TypeError` (`expected Widget, got InterpretedInstance`) when a plugin accepts a builder callback returning a `Widget` or custom subclass.

**Fix:** Wrap the callback return value with `D4.extractBridgedArg<$flutter_widgets.Widget>(..., visitor)` (see `_patchNativeBottomsheetBridges` and `_patchRiverpodBridges` in `tool/d4rtgen_ast.dart`).

### 8. Removed or Renamed SDK Member in Host Proxy / Fast-Ctor Code

**Symptom:** Analyzer errors outside `*.b.dart`, such as:
- `lib/src/interpreter/ast/ast_widget_proxies.dart`
- `lib/src/interpreter/ast/ast_fast_widget_ctors.dart`
- `lib/src/interpreter/ast/ast_dartnative_sub_barrels.dart`
- `lib/src/interpreter/dartnative_sub_barrels.dart`

**Fix:** Inspect the updated DartNative SDK package source under `~/zero/bin/cache/pkg/dartnative/` (find exact root from `.dart_tool/package_config.json`) and update the host code directly to match the new constructor/method signatures.

### 9. New Sub-Barrel Imported by Guest Code

**Symptom:** Bundler or runner tests fail with `Cannot resolve import 'package:<pkg>/<sub_barrel>.dart'`.

**Fix:**
1. Add `'package:<pkg>/<sub_barrel>.dart'` to `kAstBridgedLibraries` in `lib/src/cli/packaging/ast_builder.dart`.
2. If the sub-barrel exports symbols not re-exported by the main barrel, add it to `barrelFiles` under that module in `buildkit.yaml` (see `dartnative_media_picker` for an example) and regenerate.

### 10. `SUPPORTED_PLUGINS.md` Drift Test Failure

**Symptom:** `test/unit/supported_plugins_doc_test.dart` fails after `dn pub upgrade` or `dn use`.

**Fix:**
- Update every changed row in `SUPPORTED_PLUGINS.md`:
  - `## DartNative` versions come from `dn_plugins.lock` (plus `dartnative`, `dartnative_android`, `dartnative_ios`, and `dartnative_skia` from `ios/Podfile.lock`).
  - `## Community` versions come from `pubspec.lock`.
- Re-run `dn test test/unit/supported_plugins_doc_test.dart` until green.
