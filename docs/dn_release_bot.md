# Automated DartNative Release & Plugin Bot (Fork Setup)

[`.github/workflows/dn-release-bot.yml`](../.github/workflows/dn-release-bot.yml) runs every **3 days** (`0 6 */3 * *` UTC) — or on manual `workflow_dispatch` — in a **forked repository** to keep `dartnative_go` up to date with new DartNative (`dn`) SDK releases, plugin updates, newly published plugins, and regenerated AST bridges.

It uses **OpenCode CLI** guided by the [`dn-release-bridge-updater`](../.agents/skills/dn-release-bridge-updater/SKILL.md) skill and opens pull requests **strictly against the fork's own base branch** — never against upstream (`crazidev/dartnative_go`). Merging tested PRs back into upstream is always manual.

---

## How It Works

1. **Pull from upstream `main`**: Syncs the fork base branch from `crazidev/dartnative_go@main` (with `upstream` push URL locked to `no_push`).
2. **Cached Environment Setup ([`setup_dn_env.sh`](../.github/scripts/setup_dn_env.sh))**: Restores `~/zero` (`dn` SDK), `~/.dngo` (`dngo` CLI), and `~/.pub-cache` from GitHub Actions cache, installs any missing binary, and runs `dn pub get`. Skips `dn precache --linux` completely until host tests actually need to run (and skips it altogether if already cached for the active `dn` version).
3. **Fast Update Check (`check_dn_updates.py`)**: Checks:
   - New stable `dn` SDK releases (`dn releases`)
   - Non-workflow pin drift across `dn_plugins.lock`, `version.json`, and `pkgs/dngo_api/lib/version.dart`
   - Outdated tracked plugins (`dn pub outdated --json`)
   - If nothing changed (and `force_run` is `false`), exits early.
4. **Deterministic Upgrade & Bridge Regen (bash — no LLM tokens)**: Runs `dn use`, `dn pub upgrade && dn pub get` (root + `playground/`), `tool/sync_versions.dart`, `version.json` / workflow pin / `SUPPORTED_PLUGINS.md` sync, `dart run tool/d4rtgen_ast.dart`, `dn analyze`, and (only if analyzer passes) `ensure-precache` + `run_dn_host_tests.py test/`.
   - **Fast path**: If `dn analyze` (0 errors) and all host tests pass, **skips OpenCode completely** (0 tokens, ~4–6 min total) and goes straight to `.patch` export + fork PR!
5. **Focused OpenCode AI Bridge Repair (with `dartnative_mcp`, only when needed)**: If analyzer or tests report errors, installs OpenCode CLI v2 + [`dartnative_mcp`](https://github.com/crazidev/dartnative_mcp) (cached in `~/.pub-cache`, wired into `.opencode/opencode.json`) so OpenCode can use fast incremental `analyze_files`, `hover`, `dart_fix`, and `dn` MCP tools to fix ONLY the failing bridge/test issues with durable `DN-PATCH` rules in `tool/d4rtgen_ast.dart`, followed by independent verification (+ 1 repair pass).
6. **Recovery `.patch` & Fork-only PR**: Always exports `dn-release-bot-patch-<run_id>`, commits to `bot/dn-update-<suffix>`, pushes strictly to `origin` (the fork), and creates/updates a fork-only PR.

---

## One-Time Setup on the Forked Repository

### 1. Enable GitHub Actions PR creation permissions

In your forked repo:
**Settings → Actions → General → Workflow permissions**:
- Select **Read and write permissions**
- Check **Allow GitHub Actions to create and approve pull requests**

### 2. Configure Secrets (All Optional)

By default, the bot uses **OpenCode's free built-in models** (`opencode/deepseek-v4.1-flash-free`, automatically falling back to Muse and Big Pickle) — **no LLM API key secret is required**.

Under **Settings → Secrets and variables → Actions → Secrets**, you can optionally add:

| Secret | Required | Purpose |
| :--- | :--- | :--- |
| `DN_LICENSE_KEY` | Recommended | DartNative `dnk_…` license key (falls back to free demo token if omitted) |
| `ANTHROPIC_API_KEY` | Optional | Use Anthropic Claude models instead of OpenCode free models |
| `OPENAI_API_KEY` | Optional | Use OpenAI models instead of OpenCode free models |
| `GEMINI_API_KEY` (or `GOOGLE_GENERATIVE_AI_API_KEY`) | Optional | Use Google Gemini models instead of OpenCode free models |
| `OPENROUTER_API_KEY` | Optional | Use OpenRouter models instead of OpenCode free models |
| `OPENCODE_API_KEY` | Optional | OpenCode Console key for paid OpenCode models |
| `BOT_GITHUB_TOKEN` | Optional | Fine-grained PAT with `contents: write`, `pull_requests: write`, and `workflows: write` on the **fork only**. Without it, the bot still pushes all SDK, plugin, bridge, and `DN-PATCH` updates using `GITHUB_TOKEN` and attaches the `.github/workflows/*.yml` `DN_RELEASE` diff inside the PR body for one-step manual apply. |

### 3. Configure Variables (Optional)

Under **Settings → Secrets and variables → Actions → Variables**:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `OPENCODE_MODEL` | `opencode/deepseek-v4.1-flash-free` (auto-discovered free DeepSeek, or inferred if a paid API key is set) | Override OpenCode model in `provider/model` format (e.g. `opencode/deepseek-v4.1-flash-free`, `opencode/muse-ember-1.1-free`, `opencode/big-pickle`, `anthropic/claude-sonnet-4-5`) |
| `UPSTREAM_REPO` | `crazidev/dartnative_go` | Upstream repository to sync `main` from |
| `UPSTREAM_BRANCH` | `main` | Upstream branch to sync from |
| `FORK_BASE_BRANCH` | Fork's default branch (`main`) | Target base branch for bot PRs inside the fork |

---

## Manual Run & Testing

Trigger a dry run (updates, regenerates, and runs tests without pushing or opening a PR):

```sh
gh workflow run dn-release-bot.yml \
  --repo <fork-owner>/<fork-repo> \
  -f dry_run=true \
  -f force_run=true
```

Target a specific DartNative SDK release:

```sh
gh workflow run dn-release-bot.yml \
  --repo <fork-owner>/<fork-repo> \
  -f target_dn_release=1.17.0
```

---

## Live Progress Streaming

While the bot is running, [`.github/scripts/bot_progress.py`](../.github/scripts/bot_progress.py):
- Parses OpenCode's `--format json` NDJSON stream (`tool_use`, `text`, `step_finish`, `error`) and explicit `[DN_BOT] STEP=... STATUS=... PCT=... MSG=...` markers emitted by the `@dn-release-bridge-updater` skill.
- Emits structured `[DN_BOT_EVENT] {...}` lines to stdout.
- Publishes live snapshots (`status.json` + human-readable `status.md`) to a single-commit orphan branch **`bot/dn-status`** on the fork (never touching `main` or PR branches).

Stream every step, percentage, and OpenCode tool action live from your terminal:

```sh
python3 .github/scripts/watch_bot_run.py --repo <fork-owner>/<fork-repo>
```

---

## Recovery `.patch` & Resuming Without Starting From Scratch

Every run exports a **`dn-release-bot-patch-<run_id>`** artifact (retained 30 days) containing:
- `dn-bot-changes.patch` — complete binary-safe patch of all SDK, plugin, bridge, and `DN-PATCH` edits
- `resume_meta.json` — branch name, summary, target SDK version, and whether verification already passed
- `pr_summary.md`, `update_report.md`, `analyze.log`, `test.log`, and `workflow_pin_patch.diff` (if any)

### Resume directly in GitHub Actions (no full re-run)

- **Auto mode** (skips OpenCode/tests and jumps straight to commit → push → fork PR if verification already passed; otherwise runs a targeted repair pass + verification + PR):
  ```sh
  gh workflow run dn-release-bot.yml \
    --repo <fork-owner>/<fork-repo> \
    -f resume_run_id=<run_id> \
    -f resume_mode=auto
  ```
- **Publish only (~25 seconds)** — retry commit/push/fork PR after fixing permissions or branch settings:
  ```sh
  gh workflow run dn-release-bot.yml \
    --repo <fork-owner>/<fork-repo> \
    -f resume_run_id=<run_id> \
    -f resume_mode=publish_only
  ```
- **Repair and publish** — apply the saved `.patch` and run OpenCode only to fix remaining analyzer/test failures (optionally switching `--model`), then verify and open the fork PR:
  ```sh
  gh workflow run dn-release-bot.yml \
    --repo <fork-owner>/<fork-repo> \
    -f resume_run_id=<run_id> \
    -f resume_mode=repair_and_publish
  ```

### Or fetch and commit the `.patch` locally

```sh
gh run download <run_id> \
  --repo <fork-owner>/<fork-repo> \
  -n dn-release-bot-patch-<run_id> \
  -D /tmp/dn-patch
git checkout -b bot/dn-update-manual
git apply --3way /tmp/dn-patch/dn-bot-changes.patch
git add -A && git commit -m "chore(deps): apply dn-release-bot patch"
git push -u origin bot/dn-update-manual
```

---

## OpenCode AI Task Runner (`opencode-task.yml`)

Use [`.github/workflows/opencode-task.yml`](../.github/workflows/opencode-task.yml) to dispatch any ad-hoc coding job against **any branch**:

- **Inputs**:
  - `task` *(required)* — prompt describing the job
  - `base_branch` — branch to check out and target for PR (defaults to dispatched ref / `main`)
  - `output_mode` — `pr` (open PR against `base_branch`), `branch_only` (commit & push to new branch only), or `dry_run` (`.patch` artifact only)
  - `model` / `custom_model` — choose from free/paid presets (`auto` = free DeepSeek) or enter any `provider/model`
  - `timeout_minutes` — job timeout in minutes (automatically reserves 5m for final commit, `.patch` export, and PR)
  - `snapshot_interval_minutes` — automatically commit & push `wip(snapshot #N)` checkpoints every N minutes while running (`0` to disable)
  - `setup_dn_sdk` — install DartNative SDK (`dn`) before starting (optional)
  - `verify_command` — optional verification command after OpenCode finishes
- **Branch & Snapshot Lifecycle**:
  1. Model auto-generates a concise kebab-case branch name (`bot/<slug>`).
  2. Branch is created and pushed to `origin` **before** running the task.
  3. Periodic snapshots are committed & pushed while OpenCode works.
  4. On completion or timeout, all remaining changes are committed & pushed, a recovery `.patch` artifact is uploaded, and either a PR (Draft `[WIP]` if partial) is opened or the branch is left ready.

Example:

```sh
gh workflow run opencode-task.yml \
  --repo <fork-owner>/<fork-repo> \
  -f base_branch=main \
  -f output_mode=pr \
  -f model=opencode/deepseek-v4.1-flash-free \
  -f timeout_minutes=30 \
  -f snapshot_interval_minutes=10 \
  -f task="Add unit tests for check_dn_updates.py semver parsing"

# Stream concise live summaries:
python3 .github/scripts/watch_bot_run.py \
  --repo <fork-owner>/<fork-repo> \
  --workflow opencode-task.yml
```

---

## Merging Back to Upstream (Manual)

1. Review the bot's PR on your fork (`<fork-owner>/<fork-repo>`), verify the `DN-PATCH` post-fixes in `tool/d4rtgen_ast.dart`, and merge it into the fork's `main`.
2. When ready to contribute the tested changes upstream to `crazidev/dartnative_go`, open a PR manually from `<fork-owner>/<fork-repo>:main` (or the tested branch) to `crazidev/dartnative_go:main`.
