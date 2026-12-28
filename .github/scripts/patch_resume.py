#!/usr/bin/env python3
"""Export and restore `.patch` bundles so dn-release-bot runs can be fetched locally
or resumed (`resume_run_id`) without re-running SDK upgrades or bridge generation
from scratch.

Subcommands:
  - `export`: writes `dn-bot-changes.patch` (via `git format-patch` when commits
    exist ahead of `--base-sha`, otherwise `git diff --binary` of tracked +
    untracked repo files excluding scratch files) plus `resume_meta.json`.
  - `apply`: applies a downloaded `dn-bot-changes.patch` (handling both
    mailbox `git am` patches and plain unified diffs via `git apply`) and
    restores `resume_meta.json` outputs into `$GITHUB_OUTPUT`.

Stdlib only — requires no pip packages.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRATCH_PATHS = {
    ".opencode",
    ".opencode/opencode.json",
    "update_report.md",
    "update_report.json",
    "opencode.log",
    "opencode.events.jsonl",
    "opencode-repair.log",
    "opencode-repair.events.jsonl",
    "analyze.log",
    "test.log",
    ".dn_bot_pr_summary.md",
    ".dn_bot_prompt.txt",
    ".dn_bot_repair_prompt.txt",
}


def run_git(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=check,
    )


def run_git_bytes(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
    )


def cmd_export(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    patch_file = out_dir / "dn-bot-changes.patch"
    meta_file = out_dir / "resume_meta.json"

    base_sha = args.base_sha.strip()
    head_sha = run_git(["rev-parse", "HEAD"]).stdout.strip()

    # Check if there are commits ahead of base_sha
    commits_ahead = 0
    if base_sha:
        cnt = run_git(["rev-list", "--count", f"{base_sha}..HEAD"], check=False)
        if cnt.returncode == 0:
            commits_ahead = int(cnt.stdout.strip() or "0")

    patch_format = "none"
    patch_bytes = b""

    # Also check for uncommitted working tree changes (excluding scratch files)
    status = run_git(["status", "--porcelain"]).stdout.splitlines()
    dirty_paths = []
    for line in status:
        if len(line) < 4:
            continue
        p = line[3:].strip()
        if " -> " in p:
            p = p.split(" -> ", 1)[1].strip()
        if p in SCRATCH_PATHS or p.startswith(".opencode/"):
            continue
        dirty_paths.append(p)

    if dirty_paths:
        # Stage repo changes temporarily using a separate temporary index so we
        # never disturb the caller's git index, then diff base_sha..temp_index.
        tmp_index = out_dir / ".tmp_git_index"
        if tmp_index.exists():
            tmp_index.unlink()
        env = {**os.environ, "GIT_INDEX_FILE": str(tmp_index)}
        subprocess.run(["git", "read-tree", "HEAD"], env=env, check=True)
        for rel in dirty_paths:
            if Path(rel).exists():
                subprocess.run(["git", "add", "--", rel], env=env, check=False)
            else:
                subprocess.run(["git", "rm", "--cached", "--ignore-unmatch", "--", rel], env=env, check=False)
        ref_base = base_sha if base_sha else "HEAD"
        diff_proc = subprocess.run(
            ["git", "diff", "--cached", "--binary", ref_base],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        if tmp_index.exists():
            tmp_index.unlink()
        patch_bytes = diff_proc.stdout
        patch_format = "diff"
    elif commits_ahead > 0:
        fp = run_git_bytes(["format-patch", "--binary", "--stdout", f"{base_sha}..HEAD"])
        patch_bytes = fp.stdout
        patch_format = "format-patch"

    has_patch = bool(patch_bytes.strip())
    if has_patch:
        patch_file.write_bytes(patch_bytes)

    meta: dict[str, Any] = {
        "schema": "dn-bot-resume/v1",
        "source_run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "repo": os.environ.get("GITHUB_REPOSITORY", ""),
        "base_sha": base_sha,
        "head_sha": head_sha,
        "bot_branch": args.bot_branch or "",
        "summary_line": args.summary_line or "",
        "pr_title": args.pr_title or "",
        "dn_current": args.dn_current or "",
        "dn_latest": args.dn_latest or "",
        "verify_passed": bool(args.verify_passed),
        "patch_format": patch_format if has_patch else "none",
        "patch_bytes": len(patch_bytes),
        "has_patch": has_patch,
        "has_workflow_patch": (out_dir / "workflow_pin_patch.diff").exists(),
    }
    meta_file.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    if getattr(args, "github_output", None):
        gh_out = Path(args.github_output)
        with gh_out.open("a", encoding="utf-8") as fh:
            fh.write(f"has_patch={'true' if has_patch else 'false'}\n")
            fh.write(f"patch_bytes={len(patch_bytes)}\n")

    print(
        f"Exported patch bundle: has_patch={has_patch} format={meta['patch_format']} "
        f"bytes={len(patch_bytes)} verify_passed={meta['verify_passed']}"
    )
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    in_dir = Path(args.in_dir)
    patch_file = in_dir / "dn-bot-changes.patch"
    meta_file = in_dir / "resume_meta.json"

    meta: dict[str, Any] = {}
    if meta_file.exists():
        meta = json.loads(meta_file.read_text(encoding="utf-8"))

    if not patch_file.exists() or patch_file.stat().st_size == 0:
        print("::error::No non-empty dn-bot-changes.patch found in resume artifact.", file=sys.stderr)
        return 1

    # Optionally check out the original base SHA? Better: stay on current synced
    # branch and use 3-way apply so upstream updates are preserved, falling back
    # to --reject only if needed.
    raw_head = patch_file.read_bytes()[:200].decode("utf-8", errors="replace")
    is_mailbox = raw_head.startswith("From ") and "\nSubject: " in raw_head

    def try_apply_on_current_head() -> tuple[bool, str]:
        if is_mailbox:
            res = run_git(["apply", "--3way", "--index", str(patch_file)], check=False)
            if res.returncode == 0:
                run_git(["reset", "HEAD"], check=False)
                return True, ""
            run_git(["reset", "--hard", "HEAD"], check=False)
            am = run_git(["am", "--3way", str(patch_file)], check=False)
            if am.returncode == 0:
                run_git(["reset", "--soft", "HEAD~1"], check=False)
                run_git(["reset", "HEAD"], check=False)
                return True, ""
            run_git(["am", "--abort"], check=False)
            return False, f"{res.stderr.strip()}\n{am.stderr.strip()}"
        res = run_git(["apply", "--3way", str(patch_file)], check=False)
        if res.returncode == 0:
            return True, ""
        run_git(["reset", "--hard", "HEAD"], check=False)
        res2 = run_git(["apply", "--whitespace=nowarn", str(patch_file)], check=False)
        if res2.returncode == 0:
            return True, ""
        run_git(["reset", "--hard", "HEAD"], check=False)
        return False, f"{res.stderr.strip()}\n{res2.stderr.strip()}"

    applied, err_text = try_apply_on_current_head()
    used_base_sha = False
    base_sha = str(meta.get("base_sha") or "").strip()
    if not applied and base_sha:
        print(
            f"::warning::Patch did not apply cleanly onto current HEAD (upstream/main likely advanced). "
            f"Retrying on recorded base_sha {base_sha[:7]}..."
        )
        run_git(["fetch", "origin", base_sha], check=False)
        co = run_git(["checkout", "--force", base_sha], check=False)
        if co.returncode == 0:
            applied, err_text = try_apply_on_current_head()
            used_base_sha = applied

    if not applied:
        print(f"::error::Failed to apply patch: {err_text}", file=sys.stderr)
        return 1

    if used_base_sha:
        print(f"Applied patch cleanly onto original base_sha {base_sha[:7]}.")

    # Restore helpful context files into workspace root if present in the bundle
    for src_name, dst_name in [
        ("pr_summary.md", ".dn_bot_pr_summary.md"),
        ("update_report.md", "update_report.md"),
        ("update_report.json", "update_report.json"),
        ("analyze.log", "analyze.log"),
        ("test.log", "test.log"),
    ]:
        src = in_dir / src_name
        if src.exists() and not Path(dst_name).exists():
            Path(dst_name).write_bytes(src.read_bytes())

    if args.github_output:
        gh_out = Path(args.github_output)
        pairs = {
            "bot_branch": meta.get("bot_branch") or "",
            "summary_line": meta.get("summary_line") or "Resumed DartNative update",
            "dn_current": meta.get("dn_current") or "",
            "dn_latest": meta.get("dn_latest") or "",
            "verify_passed": "true" if meta.get("verify_passed") else "false",
            "source_run_id": str(meta.get("source_run_id") or ""),
        }
        with gh_out.open("a", encoding="utf-8") as fh:
            for k, v in pairs.items():
                fh.write(f"{k}={str(v).replace(chr(10), ' ').strip()}\n")

    print(
        f"Applied patch from run {meta.get('source_run_id', '?')} "
        f"(verify_passed={meta.get('verify_passed')}, branch={meta.get('bot_branch')})"
    )
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_exp = sub.add_parser("export", help="Export working-tree or committed changes as .patch + resume_meta.json")
    p_exp.add_argument("--out-dir", required=True)
    p_exp.add_argument("--base-sha", default="")
    p_exp.add_argument("--bot-branch", default="")
    p_exp.add_argument("--summary-line", default="")
    p_exp.add_argument("--pr-title", default="")
    p_exp.add_argument("--dn-current", default="")
    p_exp.add_argument("--dn-latest", default="")
    p_exp.add_argument("--verify-passed", action="store_true")
    p_exp.add_argument("--github-output", default=None)

    p_app = sub.add_parser("apply", help="Apply a saved .patch bundle into the working tree")
    p_app.add_argument("--in-dir", required=True)
    p_app.add_argument("--github-output", default=None)

    args = parser.parse_args(argv)
    if args.command == "export":
        return cmd_export(args)
    if args.command == "apply":
        return cmd_apply(args)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
