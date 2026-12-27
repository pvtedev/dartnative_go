#!/usr/bin/env python3
"""Live listener for dn-release-bot.yml runs.

Polls the fork's `bot/dn-status` branch (`status.json`) and GitHub Actions run
status, streaming every new step, progress percentage, and OpenCode tool action
to stdout in real time until the workflow completes.

Usage:
  FORK_GH_TOKEN=... python3 .github/scripts/watch_bot_run.py \
      --repo pvtedev/dartnative_go [--run-id 12345] [--after-run-id 12344]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any


def make_opener_headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "dn-bot-listener/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def api_json(repo: str, path: str, token: str | None, *, raw_content: bool = False) -> Any | None:
    headers = make_opener_headers(token)
    if raw_content:
        headers["Accept"] = "application/vnd.github.raw+json"
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}{path}", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 422):
            return None
        raise
    except Exception:
        return None


def find_run(
    repo: str,
    token: str | None,
    workflow: str,
    run_id: int | None,
    after_run_id: int | None,
) -> dict[str, Any]:
    if run_id is not None:
        run = api_json(repo, f"/actions/runs/{run_id}", token)
        if not run:
            raise SystemExit(f"Run {run_id} not found in {repo}")
        return run

    for _ in range(30):
        data = api_json(repo, f"/actions/workflows/{workflow}/runs?per_page=5", token)
        runs = (data or {}).get("workflow_runs", [])
        for r in runs:
            if after_run_id is None or int(r["id"]) > after_run_id:
                return r
        time.sleep(3)
    raise SystemExit(f"Timed out waiting for a new {workflow} run to appear.")


def format_event(ev: dict[str, Any]) -> str:
    ts = str(ev.get("ts") or "")[11:19] or "--:--:--"
    pct = int(ev.get("pct", 0))
    if ev.get("kind") == "step":
        return f"[{ts}] [{pct:3d}%] STEP {ev.get('step')} ({ev.get('status')}): {ev.get('msg')}"
    tool = ev.get("tool", "action")
    summary = ev.get("summary", "")
    suffix = ""
    if "ok" in ev:
        suffix = " (ok)" if ev["ok"] else " (FAILED)"
    return f"[{ts}] [{pct:3d}%]   -> [{tool}] {summary}{suffix}"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="Fork repository in owner/repo format")
    parser.add_argument("--workflow", default="dn-release-bot.yml", help="Workflow filename to watch")
    parser.add_argument("--run-id", type=int, default=None, help="Specific workflow run ID to watch")
    parser.add_argument("--after-run-id", type=int, default=None, help="Watch the first run newer than this ID")
    parser.add_argument("--status-branch", default="bot/dn-status", help="Status branch name")
    parser.add_argument("--interval", type=float, default=10.0, help="Poll interval in seconds")
    parser.add_argument("--max-minutes", type=float, default=60.0, help="Maximum watch duration in minutes")
    parser.add_argument("--since-seq", type=int, default=0, help="Only print events with seq > this value")
    parser.add_argument("--token-env", default="FORK_GH_TOKEN", help="Environment variable holding GitHub token")
    args = parser.parse_args(argv)

    token = os.environ.get(args.token_env) or os.environ.get("GITHUB_TOKEN") or None
    run = find_run(args.repo, token, args.workflow, args.run_id, args.after_run_id)
    run_id = int(run["id"])
    print(f"Watching {args.repo} Run #{run['run_number']} (id={run_id}) {run['html_url']}", flush=True)

    last_seq = args.since_seq
    seen_model = ""
    seen_branch = ""
    deadline = time.monotonic() + (args.max_minutes * 60.0)

    while True:
        status_doc = api_json(
            args.repo,
            f"/contents/status.json?ref={args.status_branch}",
            token,
            raw_content=True,
        )
        if isinstance(status_doc, dict) and str(status_doc.get("run_id")) == str(run_id):
            model = str(status_doc.get("model") or "")
            branch = str(status_doc.get("branch") or "")
            if branch and branch != seen_branch:
                seen_branch = branch
                print(f"[INFO] Branch: {branch}", flush=True)
            if model and model != seen_model:
                seen_model = model
                print(f"[INFO] Model:  {model}", flush=True)
            for ev in status_doc.get("events", []):
                seq = int(ev.get("seq", 0))
                if seq > last_seq:
                    last_seq = seq
                    print(format_event(ev), flush=True)

        run = api_json(args.repo, f"/actions/runs/{run_id}", token) or run
        if run.get("status") == "completed":
            # One final read of status.json to flush trailing events
            final_doc = api_json(
                args.repo,
                f"/contents/status.json?ref={args.status_branch}",
                token,
                raw_content=True,
            )
            if isinstance(final_doc, dict) and str(final_doc.get("run_id")) == str(run_id):
                for ev in final_doc.get("events", []):
                    seq = int(ev.get("seq", 0))
                    if seq > last_seq:
                        last_seq = seq
                        print(format_event(ev), flush=True)
                if final_doc.get("pr_url"):
                    print(f"[RESULT] Fork PR: {final_doc['pr_url']}", flush=True)
            print(
                f"[COMPLETED] conclusion={run.get('conclusion')} url={run.get('html_url')}",
                flush=True,
            )
            return 0 if run.get("conclusion") == "success" else 1

        if time.monotonic() >= deadline:
            print(f"[WATCH_TIMEOUT] Run {run_id} still {run.get('status')} after {args.max_minutes}m", flush=True)
            return 2

        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
