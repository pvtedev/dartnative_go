#!/usr/bin/env bash
# Shared OpenCode 2 CI helper:
#   install      Install OpenCode v2 (curl /v2/install with @opencode/cli fallback).
#   pair-remote  Start OpenCode 2 background service, run `opencode pair --remote --yes`,
#                print pairing code/QR & remote login URL to terminal and GITHUB_STEP_SUMMARY.
#   run-direct   Run `opencode run` streaming live directly to the GitHub Actions terminal
#                (used on manual workflow_dispatch runs without bot_progress.py JSON wrapper),
#                with model fallbacks, hard timeout, and optional background snapshot commits.
set -euo pipefail

cmd="${1:-}"
shift || true

export PATH="$HOME/.opencode/bin:$HOME/.local/bin:$PATH"

cmd_install() {
  echo "Installing OpenCode 2..."
  if ! curl -fsSL --retry 3 --retry-all-errors https://opencode.ai/v2/install | bash; then
    echo "::warning::OpenCode v2 curl installer failed; falling back to npm @opencode/cli."
    npm install --global @opencode/cli
  fi

  for bin_dir in "$HOME/.opencode/bin" "$HOME/.local/bin"; do
    if [ -d "$bin_dir" ]; then
      export PATH="$bin_dir:$PATH"
      if [ -n "${GITHUB_PATH:-}" ]; then
        echo "$bin_dir" >> "$GITHUB_PATH"
      fi
    fi
  done

  opencode --version
}

cmd_pair_remote() {
  echo "============================================================"
  echo "Starting OpenCode 2 service & generating remote pairing code"
  echo "============================================================"

  # Pairing requires the OpenCode 2 shared background service.
  opencode service start >/tmp/opencode_service.log 2>&1 || true
  sleep 2

  local pair_out="/tmp/opencode_pair.txt"
  : > "$pair_out"

  if ! timeout 45 opencode pair --remote --yes 2>&1 | tee "$pair_out"; then
    echo "::warning::opencode pair --remote --yes exited non-zero; trying without --yes..."
    if ! timeout 30 bash -c 'yes | opencode pair --remote' 2>&1 | tee "$pair_out"; then
      echo "::warning::Remote pairing did not complete (non-fatal; continuing run)."
      return 0
    fi
  fi

  # Extract any remote login / pairing URLs (strip ANSI escapes first).
  local urls
  urls="$(sed 's/\x1b\[[0-9;]*[a-zA-Z]//g' "$pair_out" | grep -oE 'https?://[^[:space:]"'"'"')>]+' | awk '!seen[$0]++' || true)"

  echo ""
  echo "============================================================"
  if [ -n "$urls" ]; then
    echo "OpenCode Remote Login URL(s) (one-time, valid ~5 min):"
    while IFS= read -r u; do
      [ -n "$u" ] && echo "  -> $u"
    done <<< "$urls"
  else
    echo "OpenCode pair output printed above (no https:// URL detected)."
  fi
  echo "============================================================"

  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    {
      echo "### OpenCode Remote Pairing"
      echo ""
      if [ -n "$urls" ]; then
        echo "Open the link below in your browser or OpenCode Mobile app (one-time link, expires in ~5 minutes):"
        echo ""
        while IFS= read -r u; do
          [ -n "$u" ] && echo "- **Remote Login URL:** $u"
        done <<< "$urls"
        echo ""
      fi
      echo "<details><summary>Full pairing output / QR</summary>"
      echo ""
      echo '```text'
      sed 's/\x1b\[[0-9;]*[a-zA-Z]//g' "$pair_out"
      echo '```'
      echo "</details>"
      echo ""
    } >> "$GITHUB_STEP_SUMMARY"
  fi
}

_snapshot_loop() {
  local interval="$1"
  local branch="$2"
  local idx=0
  while sleep "$interval"; do
    if [ -n "$(git status --porcelain 2>/dev/null || true)" ]; then
      idx=$((idx + 1))
      git add -A >/dev/null 2>&1 || true
      git reset -- .opencode opencode*.log opencode*.jsonl analyze*.log verify.log \
        conformance_brief.md .dn_bot_* tool/dart_conformance/reports/CI_REPORT.md \
        tool/dart_conformance/reports/ci_results.json >/dev/null 2>&1 || true
      if ! git diff --cached --quiet 2>/dev/null; then
        git commit -m "chore(bot): snapshot #${idx} on ${branch}" >/dev/null 2>&1 || true
        git push -u origin "$branch" >/dev/null 2>&1 || true
        echo "[snapshot] Committed & pushed snapshot #${idx} to ${branch}"
      fi
    fi
  done
}

cmd_run_direct() {
  local model="" fallbacks="" prompt_file="" max_runtime="1800"
  local snapshot_interval="0" snapshot_branch=""

  while [ $# -gt 0 ]; do
    case "$1" in
      --model) model="$2"; shift 2 ;;
      --fallbacks) fallbacks="$2"; shift 2 ;;
      --prompt-file) prompt_file="$2"; shift 2 ;;
      --max-runtime) max_runtime="$2"; shift 2 ;;
      --snapshot-interval) snapshot_interval="$2"; shift 2 ;;
      --snapshot-branch) snapshot_branch="$2"; shift 2 ;;
      *) echo "Unknown arg: $1" >&2; exit 2 ;;
    esac
  done

  if [ -z "$prompt_file" ] || [ ! -f "$prompt_file" ]; then
    echo "Prompt file missing: $prompt_file" >&2
    exit 2
  fi

  local prompt_text
  prompt_text="$(cat "$prompt_file")"

  # Build candidate model list: primary + comma-separated fallbacks
  local models=()
  [ -n "$model" ] && models+=("$model")
  if [ -n "$fallbacks" ]; then
    IFS=',' read -ra fb_arr <<< "$fallbacks"
    for fb in "${fb_arr[@]}"; do
      fb="$(echo "$fb" | xargs)"
      [ -n "$fb" ] && [ "$fb" != "$model" ] && models+=("$fb")
    done
  fi
  [ ${#models[@]} -eq 0 ] && models+=("opencode/deepseek-v4.1-flash-free")

  local snap_pid=""
  if [ "${snapshot_interval:-0}" -gt 0 ] && [ -n "$snapshot_branch" ]; then
    _snapshot_loop "$snapshot_interval" "$snapshot_branch" &
    snap_pid=$!
    trap 'if [ -n "${snap_pid:-}" ]; then kill "$snap_pid" 2>/dev/null || true; fi' EXIT
  fi

  rm -f /tmp/opencode_stop_reason /tmp/opencode_direct.log
  local rc=1
  local all_rate_limited="true"
  for m in "${models[@]}"; do
    echo ""
    echo ">>> Running OpenCode 2 directly in terminal (model: ${m}, timeout: ${max_runtime}s) <<<"
    : > /tmp/opencode_direct.log
    set +e
    timeout --signal=TERM --kill-after=30 "$max_runtime" \
      opencode run --model "$m" "$prompt_text" 2>&1 | tee /tmp/opencode_direct.log
    rc=${PIPESTATUS[0]}
    set -e

    if [ "$rc" -eq 0 ]; then
      all_rate_limited="false"
      break
    elif [ "$rc" -eq 124 ]; then
      all_rate_limited="false"
      echo "timeout" > /tmp/opencode_stop_reason
      echo "::warning::OpenCode timed out after ${max_runtime}s on model ${m}."
      break
    else
      if ! grep -qiE "free usage limit reached|usage limit|rate.?limit|quota exceeded|too many requests" /tmp/opencode_direct.log; then
        all_rate_limited="false"
      fi
      echo "::warning::OpenCode exited with code ${rc} on model ${m}; trying next fallback if available."
    fi
  done

  if [ "$rc" -ne 0 ] && [ "$all_rate_limited" = "true" ]; then
    echo "usage_limit" > /tmp/opencode_stop_reason
    echo "::warning::All OpenCode models hit usage/rate limits; recorded usage_limit for PR continuation handoff."
  fi

  if [ -n "$snap_pid" ]; then
    kill "$snap_pid" 2>/dev/null || true
    trap - EXIT
  fi

  return "$rc"
}

case "$cmd" in
  install)     cmd_install "$@" ;;
  pair-remote) cmd_pair_remote "$@" ;;
  run-direct)  cmd_run_direct "$@" ;;
  *)
    echo "Usage: $0 {install|pair-remote|run-direct}" >&2
    exit 2
    ;;
esac
