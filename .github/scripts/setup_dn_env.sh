#!/usr/bin/env bash
# Shared CI environment setup for DartNative (`dn`), DartNative Go (`dngo`),
# smart Linux tester precaching, and `dartnative_mcp` for OpenCode.
#
# Subcommands:
#   install-dn       Restore cached ~/zero/bin/dn or install if missing; configure license.
#   install-dngo     Restore cached ~/.dngo/bin/dngo or install via ./install.sh if missing.
#   pub-get          Run `dn pub get` (fast when ~/.pub-cache is restored).
#   ensure-precache  Run `dn precache --linux` ONLY if not already cached for the active dn version.
#   setup-mcp        Activate `dartnative_mcp` (cached in ~/.pub-cache) and create .dart_tool/dartnative_mcp.
set -euo pipefail

cmd="${1:-}"
shift || true

export PATH="$HOME/zero/bin:$HOME/.dngo/bin:$HOME/.pub-cache/bin:$PATH"

dn_version_line() {
  dn --version 2>&1 | grep -m1 '^DartNative ' || dn --version 2>&1 | tail -n1 || true
}

cmd_install_dn() {
  if [ -x "$HOME/zero/bin/dn" ]; then
    echo "Using cached DartNative SDK at $HOME/zero/bin/dn"
  else
    echo "Installing DartNative SDK..."
    curl -fsSL --retry 3 --retry-all-errors https://cdn.dartnative.com/install.sh | sh
  fi

  if [ -n "${GITHUB_PATH:-}" ]; then
    echo "$HOME/zero/bin" >> "$GITHUB_PATH"
  fi

  if [ -n "${DN_LICENSE_KEY:-}" ]; then
    dn config --license-key "$DN_LICENSE_KEY"
  else
    echo "::warning::DN_LICENSE_KEY is not set; running with the free demo token."
  fi

  dn_version_line
}

cmd_install_dngo() {
  if [ -x "$HOME/.dngo/bin/dngo" ]; then
    echo "Using cached dngo CLI at $HOME/.dngo/bin/dngo"
  elif [ -f "./install.sh" ]; then
    echo "Installing dngo CLI via ./install.sh..."
    if ! sh ./install.sh; then
      echo "::warning::dngo install.sh failed (non-fatal; continuing with dart run bin/dngo.dart)."
    fi
  else
    echo "Installing dngo CLI from crazidev/dartnative_go..."
    if ! curl -fsSL --retry 3 --retry-all-errors https://raw.githubusercontent.com/crazidev/dartnative_go/main/install.sh | sh; then
      echo "::warning::dngo install failed (non-fatal)."
    fi
  fi

  if [ -d "$HOME/.dngo/bin" ] && [ -n "${GITHUB_PATH:-}" ]; then
    echo "$HOME/.dngo/bin" >> "$GITHUB_PATH"
  fi

  if [ -x "$HOME/.dngo/bin/dngo" ]; then
    "$HOME/.dngo/bin/dngo" --version || true
  fi
}

cmd_pub_get() {
  echo "Running dn pub get (using restored ~/.pub-cache)..."
  dn pub get
}

cmd_ensure_precache() {
  local cur_ver stamp
  cur_ver="$(dn_version_line)"
  stamp="$HOME/zero/.dn_precached_linux"

  if [ -n "$cur_ver" ] && [ -f "$stamp" ] && [ "$(cat "$stamp")" = "$cur_ver" ]; then
    echo "Skipping dn precache --linux (already cached for: $cur_ver)"
    return 0
  fi

  echo "Precaching Linux tester engine for: ${cur_ver:-unknown}"
  dn precache --linux
  if [ -n "$cur_ver" ]; then
    mkdir -p "$HOME/zero"
    printf '%s\n' "$cur_ver" > "$stamp"
  fi
}

cmd_setup_mcp() {
  local mcp_repo="${DARTNATIVE_MCP_REPO:-https://github.com/crazidev/dartnative_mcp}"
  local launcher_path="${PWD}/.dart_tool/dartnative_mcp"

  if ! command -v dart >/dev/null 2>&1; then
    echo "::warning::dart binary not found on PATH; cannot set up dartnative_mcp."
    return 1
  fi

  if [ -d "$HOME/.pub-cache/global_packages/dartnative_mcp" ]; then
    echo "Using cached dartnative_mcp global package from ~/.pub-cache"
  else
    echo "Installing dartnative_mcp from ${mcp_repo}..."
    dart pub global activate --source git "$mcp_repo"
  fi

  mkdir -p .dart_tool
  cat > "$launcher_path" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
export PATH="$HOME/zero/bin:$HOME/.pub-cache/bin:$PATH"
exec dart pub global run dartnative_mcp --dn-sdk "$HOME/zero" --enable cli "$@"
EOF
  chmod +x "$launcher_path"
  echo "Configured dartnative_mcp launcher at $launcher_path"
}

case "$cmd" in
  install-dn)      cmd_install_dn "$@" ;;
  install-dngo)    cmd_install_dngo "$@" ;;
  pub-get)         cmd_pub_get "$@" ;;
  ensure-precache) cmd_ensure_precache "$@" ;;
  setup-mcp)       cmd_setup_mcp "$@" ;;
  *)
    echo "Usage: $0 {install-dn|install-dngo|pub-get|ensure-precache|setup-mcp}" >&2
    exit 2
    ;;
esac
