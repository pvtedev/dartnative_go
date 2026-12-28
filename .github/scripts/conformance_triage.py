#!/usr/bin/env python3
"""Fast triage & diff helper for tool/dart_conformance/reports/baseline.json.

Subcommands:
  triage   Inspect baseline/results JSON in <1s, pick top remaining fixable
           failure clusters/categories, and emit a focused brief + --filter regex
           so OpenCode can iterate in 1-5s instead of running all 3,908 tests.
  compare  Compare before/after JSON reports, count improvements & regressions,
           and emit a Markdown delta summary for the PR body.
"""

from __future__ import annotations

import argparse
import collections
import json
import re
import sys
from pathlib import Path
from typing import Any

# Signatures known to be intentional non-goals (e.g., dart:async zones).
UNFIXABLE_PATTERNS = (
    "not bridged: zones intercept",
    "Undefined variable: runZoned",
)


def _is_unfixable(sig: str) -> bool:
    return any(p in sig for p in UNFIXABLE_PATTERNS)


def _slugify(text: str, max_len: int = 36) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return (slug[:max_len].rstrip("-")) or "conformance-fixes"


def _write_github_output(path: str | None, pairs: dict[str, str]) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for k, v in pairs.items():
            clean = str(v).replace("\n", " ").strip()
            fh.write(f"{k}={clean}\n")


def cmd_triage(args: argparse.Namespace) -> int:
    data = json.loads(Path(args.results).read_text(encoding="utf-8"))
    summary = data.get("summary") or {}
    results: list[dict[str, Any]] = data.get("results") or []

    suite_opt = args.suite or "all"
    user_filter = (args.filter or "").strip()
    filter_re = re.compile(user_filter) if user_filter else None
    max_clusters = max(1, int(args.max_clusters or 2))

    failures: list[dict[str, Any]] = []
    for r in results:
        status = str(r.get("status") or "")
        if not status.startswith("fail"):
            continue
        suite = str(r.get("suite") or "")
        if suite_opt != "all" and suite != suite_opt:
            continue
        tid = str(r.get("id") or "")
        if filter_re and not filter_re.search(tid):
            continue
        sig = str(r.get("errorSignature") or r.get("errorDetail") or status)
        if not user_filter and _is_unfixable(sig):
            continue
        failures.append(r)

    by_category: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    by_signature: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for r in failures:
        cat = str(r.get("category") or r.get("suite") or "misc")
        sig = str(r.get("errorSignature") or r.get("errorDetail") or r.get("status") or "unknown")
        by_category[cat].append(r)
        by_signature[sig].append(r)

    ranked_cats = sorted(by_category.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ranked_sigs = sorted(by_signature.items(), key=lambda kv: (-len(kv[1]), kv[0]))

    # Choose target filter regex if user didn't specify one.
    if user_filter:
        target_filter = user_filter
        target_cats = [c for c, _ in ranked_cats[:max_clusters]]
        target_slug = _slugify(user_filter)
    elif ranked_cats:
        selected = ranked_cats[:max_clusters]
        target_cats = [c for c, _ in selected]
        if suite_opt == "hot_reload":
            target_filter = "^hot_reload/"
            target_slug = "hot-reload"
        else:
            escaped = [re.escape(c) for c in target_cats]
            if len(escaped) == 1:
                cat = target_cats[0]
                prefix = "hot_reload" if cat == "hot_reload" else f"language/{escaped[0]}"
                target_filter = f"^{prefix}/"
            else:
                non_hr = [re.escape(c) for c in target_cats if c != "hot_reload"]
                parts = []
                if non_hr:
                    parts.append(f"language/({'|'.join(non_hr)})/")
                if "hot_reload" in target_cats:
                    parts.append("hot_reload/")
                target_filter = "^(" + "|".join(parts) + ")"
            target_slug = _slugify("-".join(target_cats))
    else:
        target_filter = ""
        target_cats = []
        target_slug = "all-green"

    # Build concise Markdown brief for OpenCode.
    lines: list[str] = [
        "# Dart SDK Conformance Triage Brief",
        "",
        f"- **Baseline:** `{summary.get('pass', 0)}/{summary.get('executed', 0)}` passing "
        f"(`{summary.get('passRatePercent', 0)}%`), `{summary.get('failed', 0)}` failing",
        f"- **Suite scope:** `{suite_opt}`",
        f"- **Target filter:** `{target_filter or '(none)'}`",
        f"- **Matching fixable failures:** `{len(failures)}`",
        "",
    ]

    if not failures:
        lines.append("No matching fixable failures remain in this scope!")
    else:
        lines.extend([
            "## Top Remaining Categories in Scope",
            "",
            "| Category | Failing | Sample Test IDs |",
            "| :--- | ---: | :--- |",
        ])
        for cat, items in ranked_cats[:8]:
            samples = ", ".join(f"`{it['id']}`" for it in items[:3])
            lines.append(f"| `{cat}` | {len(items)} | {samples} |")

        lines.extend([
            "",
            "## Target Failure Details (Focus Here)",
            "",
        ])
        focus_items: list[dict[str, Any]] = []
        if user_filter:
            focus_items = failures
        else:
            for cat in target_cats:
                focus_items.extend(by_category[cat])

        focus_sigs: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for it in focus_items:
            sig = str(it.get("errorSignature") or it.get("errorDetail") or it.get("status"))
            focus_sigs[sig].append(it)

        for idx, (sig, items) in enumerate(
            sorted(focus_sigs.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:12],
            start=1,
        ):
            short_sig = sig if len(sig) <= 180 else sig[:177] + "..."
            lines.append(f"### {idx}. ({len(items)} tests) `{short_sig}`")
            for it in items[:6]:
                rel = it.get("relativePath") or ""
                lines.append(f"- `{it['id']}` (`{it.get('status')}`) — `.sdk_cache/{rel}`")
            if len(items) > 6:
                lines.append(f"- _...and {len(items) - 6} more_")
            lines.append("")

        lines.extend([
            "## Fast Iteration Commands (run inside `tool/dart_conformance/`)",
            "",
            "```bash",
            f'dart run bin/run_conformance.dart --suite {suite_opt} --filter "{target_filter}" -v',
            f'# Cross-check failures against host Dart VM:',
            f'dart run bin/run_conformance.dart --suite {suite_opt} --filter "{target_filter}" --diff failures -v',
            "# Fast harness self-test (~2s):",
            "dart test test/conformance_harness_test.dart",
            "```",
            "",
        ])

    md = "\n".join(lines)
    if args.markdown_out:
        Path(args.markdown_out).write_text(md, encoding="utf-8")
    else:
        print(md)

    _write_github_output(
        args.github_output,
        {
            "has_failures": "true" if failures else "false",
            "matching_failures": str(len(failures)),
            "total_executed": str(summary.get("executed", 0)),
            "total_pass": str(summary.get("pass", 0)),
            "total_failed": str(summary.get("failed", 0)),
            "pass_rate": str(summary.get("passRatePercent", 0)),
            "target_filter": target_filter,
            "target_slug": target_slug,
            "target_categories": ",".join(target_cats),
        },
    )
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    before = json.loads(Path(args.before).read_text(encoding="utf-8"))
    after = json.loads(Path(args.after).read_text(encoding="utf-8"))

    b_sum = before.get("summary") or {}
    a_sum = after.get("summary") or {}

    b_map = {r["id"]: r.get("status") for r in before.get("results") or []}
    a_map = {r["id"]: r.get("status") for r in after.get("results") or []}

    improvements: list[str] = []
    regressions: list[str] = []
    for tid, a_status in a_map.items():
        b_status = b_map.get(tid)
        if b_status == "pass" and a_status != "pass":
            regressions.append(tid)
        elif b_status and b_status != "pass" and a_status == "pass":
            improvements.append(tid)

    improvements.sort()
    regressions.sort()

    pass_before = int(b_sum.get("pass", 0))
    pass_after = int(a_sum.get("pass", 0))
    exec_after = int(a_sum.get("executed", 0))
    net_delta = pass_after - pass_before

    md_lines = [
        "### Conformance Suite Delta",
        "",
        "| Metric | Before | After | Delta |",
        "| :--- | ---: | ---: | ---: |",
        f"| **Passing** | {pass_before} / {b_sum.get('executed', 0)} ({b_sum.get('passRatePercent', 0)}%) "
        f"| {pass_after} / {exec_after} ({a_sum.get('passRatePercent', 0)}%) | **{net_delta:+d}** |",
        f"| **Improvements (fail → pass)** | — | {len(improvements)} | **+{len(improvements)}** |",
        f"| **Regressions (pass → fail)** | — | {len(regressions)} | **{len(regressions)}** |",
        "",
    ]

    if improvements:
        md_lines.append("<details><summary>Newly passing tests (" + str(len(improvements)) + ")</summary>")
        md_lines.append("")
        for tid in improvements[:80]:
            md_lines.append(f"- `{tid}`")
        if len(improvements) > 80:
            md_lines.append(f"- _...and {len(improvements) - 80} more_")
        md_lines.append("")
        md_lines.append("</details>")
        md_lines.append("")

    if regressions:
        md_lines.append("#### Regressions (must be fixed before merge)")
        md_lines.append("")
        for tid in regressions[:40]:
            md_lines.append(f"- `{tid}`")
        md_lines.append("")

    md = "\n".join(md_lines)
    if args.markdown_out:
        Path(args.markdown_out).write_text(md, encoding="utf-8")
    else:
        print(md)

    _write_github_output(
        args.github_output,
        {
            "pass_before": str(pass_before),
            "pass_after": str(pass_after),
            "executed_after": str(exec_after),
            "pass_rate_after": str(a_sum.get("passRatePercent", 0)),
            "net_delta": str(net_delta),
            "improvements_count": str(len(improvements)),
            "regressions_count": str(len(regressions)),
        },
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Dart SDK conformance triage & diff helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_triage = sub.add_parser("triage")
    p_triage.add_argument("--results", default="tool/dart_conformance/reports/baseline.json")
    p_triage.add_argument("--suite", default="all", choices=["all", "language", "hot_reload"])
    p_triage.add_argument("--filter", default="")
    p_triage.add_argument("--max-clusters", type=int, default=2)
    p_triage.add_argument("--markdown-out", default="")
    p_triage.add_argument("--github-output", default="")

    p_cmp = sub.add_parser("compare")
    p_cmp.add_argument("--before", required=True)
    p_cmp.add_argument("--after", required=True)
    p_cmp.add_argument("--markdown-out", default="")
    p_cmp.add_argument("--github-output", default="")

    args = parser.parse_args()
    if args.cmd == "triage":
        return cmd_triage(args)
    if args.cmd == "compare":
        return cmd_compare(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
