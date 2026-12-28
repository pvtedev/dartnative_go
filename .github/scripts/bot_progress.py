#!/usr/bin/env python3
"""Live structured progress emitter and OpenCode JSON-stream runner.

Provides two subcommands:
  - `emit`: record a workflow milestone transition and publish to the live
    `bot/dn-status` orphan branch (`status.json` + `status.md`) via GitHub API.
  - `run-opencode`: execute `opencode run --standalone --auto --archived --format json`,
    filter out noisy read-only tool calls so only valuable summaries and phase
    milestones are emitted, publish throttled live updates to `bot/dn-status`,
    optionally commit & push periodic git snapshots while running, enforce both
    idle and wall-clock timeouts, and fall back across free models if needed.

Stdlib only — requires no pip packages.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

STATE_PATH = Path(os.environ.get("DN_BOT_STATE_FILE", "/tmp/dn-bot-progress.json"))
STATUS_BRANCH = os.environ.get("DN_BOT_STATUS_BRANCH", "bot/dn-status")
MAX_EVENTS = 60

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
    "opencode.json",
}

RELEASE_STEP_CATALOG: list[tuple[str, str, int]] = [
    ("sync_upstream", "Sync upstream main", 5),
    ("setup_sdk", "Install latest DartNative SDK", 15),
    ("discover_updates", "Check DN releases & plugins", 20),
    ("setup_opencode", "Configure branch & OpenCode CLI", 25),
    ("upgrade_sdk", "Switch DartNative SDK release", 35),
    ("upgrade_plugins", "Upgrade & resolve plugins", 45),
    ("sync_metadata", "Sync version pins & SUPPORTED_PLUGINS.md", 52),
    ("regen_bridges", "Regenerate AST bridges", 68),
    ("fix_and_postfix", "Fix issues & write DN-PATCH post-fixes", 80),
    ("verify_suite", "Verify dn analyze & host tests", 92),
    ("publish_pr", "Commit & open fork-only PR", 100),
]

TASK_STEP_CATALOG: list[tuple[str, str, int]] = [
    ("setup_env", "Prepare repo, SDK & OpenCode CLI", 10),
    ("create_branch", "Auto-generate & push task branch", 20),
    ("run_task", "Execute AI task (with snapshots)", 75),
    ("verify_task", "Run optional verification command", 88),
    ("finalize_commit", "Commit remaining changes & push", 95),
    ("publish_pr", "Open PR or finalize branch", 100),
]

STEP_CATALOGS = {
    "release": RELEASE_STEP_CATALOG,
    "task": TASK_STEP_CATALOG,
}

DN_BOT_MARKER_RE = re.compile(
    r"\[DN_BOT\]\s+"
    r"(?=.*STEP=([a-z0-9_]+))"
    r"(?=.*STATUS=([a-z0-9_]+))"
    r"(?:(?=.*PCT=(\d{1,3})))?"
    r".*?MSG=(.+)$",
    re.IGNORECASE,
)

NOISY_TOOLS = {
    "read",
    "glob",
    "grep",
    "list",
    "ls",
    "todoread",
    "todowrite",
    "websearch",
    "webfetch",
}

VALUABLE_SHELL_RE = re.compile(
    r"(?:^|&&\s*|;\s*)(?:"
    r"dn\s+(?:use|pub|precache|analyze|test|build|create|upgrade|install)"
    r"|dart\s+(?:run|test|analyze|format|pub|compile)"
    r"|flutter\s+"
    r"|python3\s+\.github/scripts/"
    r"|npm\s+|pnpm\s+|yarn\s+|bun\s+|cargo\s+|go\s+|make\b|pytest\b"
    r"|git\s+(?:commit|push|checkout|merge|rebase|apply|am)\b"
    r"|gh\s+"
    r")",
    re.IGNORECASE,
)

CD_PREFIX_RE = re.compile(r"^cd\s+\S+\s*&&\s*")


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def get_catalog(workflow_type: str) -> list[tuple[str, str, int]]:
    return STEP_CATALOGS.get(workflow_type, RELEASE_STEP_CATALOG)


def default_state(workflow_type: str = "release") -> dict[str, Any]:
    run_id = os.environ.get("GITHUB_RUN_ID", "local")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    run_url = f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id != "local" else ""
    now = utc_now()
    catalog = get_catalog(workflow_type)
    return {
        "schema": "dn-bot-progress/v1",
        "workflow_type": workflow_type,
        "run_id": run_id,
        "run_number": os.environ.get("GITHUB_RUN_NUMBER", ""),
        "run_url": run_url,
        "repo": repo,
        "branch": "",
        "model": "",
        "status": "running",
        "progress_pct": 0,
        "current_step": "",
        "current_msg": "",
        "current_action": "",
        "started_at": now,
        "updated_at": now,
        "seq": 0,
        "pr_url": "",
        "snapshots": 0,
        "stats": {"edits": 0, "commands": 0, "reads": 0},
        "steps": [
            {"id": sid, "label": label, "status": "pending", "pct": pct, "msg": "", "updated_at": ""}
            for sid, label, pct in catalog
        ],
        "events": [],
    }


def load_state(workflow_type: str = "release") -> dict[str, Any]:
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("run_id") == os.environ.get("GITHUB_RUN_ID", data.get("run_id")):
                return data
        except Exception:
            pass
    return default_state(workflow_type)


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def append_event(state: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    state["seq"] = int(state.get("seq", 0)) + 1
    ev = {"seq": state["seq"], "ts": utc_now(), **event}
    events = state.setdefault("events", [])
    events.append(ev)
    if len(events) > MAX_EVENTS:
        del events[:-MAX_EVENTS]
    state["updated_at"] = ev["ts"]
    print(f"[DN_BOT_EVENT] {json.dumps(ev, ensure_ascii=False)}", flush=True)
    return ev


def update_step(
    state: dict[str, Any],
    step_id: str,
    status: str,
    msg: str = "",
    pct: int | None = None,
    *,
    run_status: str | None = None,
    branch: str | None = None,
    model: str | None = None,
    pr_url: str | None = None,
) -> dict[str, Any] | None:
    if branch:
        state["branch"] = branch
    if model:
        state["model"] = model
    if pr_url:
        state["pr_url"] = pr_url
    if run_status:
        state["status"] = run_status

    catalog = get_catalog(state.get("workflow_type", "release"))
    step_index = {sid: idx for idx, (sid, _, _) in enumerate(catalog)}
    step_defaults = {sid: (label, p) for sid, label, p in catalog}

    now = utc_now()
    step_obj = None
    for s in state["steps"]:
        if s["id"] == step_id:
            step_obj = s
            break
    if step_obj is None:
        label = step_id.replace("_", " ").capitalize()
        step_obj = {
            "id": step_id,
            "label": label,
            "status": status,
            "pct": pct or state["progress_pct"],
            "msg": msg,
            "updated_at": now,
        }
        state["steps"].append(step_obj)
    else:
        step_obj["status"] = status
        if msg:
            step_obj["msg"] = msg
        step_obj["updated_at"] = now

    if pct is not None:
        computed_pct = max(int(state["progress_pct"]), max(0, min(100, int(pct))))
    elif step_id in step_defaults:
        default_pct = step_defaults[step_id][1]
        if status == "done":
            computed_pct = max(int(state["progress_pct"]), default_pct)
        elif status == "started":
            idx = step_index.get(step_id, 0)
            prev_pct = catalog[idx - 1][2] if idx > 0 else 0
            computed_pct = max(int(state["progress_pct"]), prev_pct)
        else:
            computed_pct = int(state["progress_pct"])
    else:
        computed_pct = int(state["progress_pct"])

    # Deduplicate back-to-back identical step messages
    final_msg = (msg or step_obj["label"]).strip()[:140]
    events = state.get("events", [])
    if events:
        last = events[-1]
        if (
            last.get("kind") == "step"
            and last.get("step") == step_id
            and last.get("status") == status
            and last.get("msg") == final_msg
        ):
            state["progress_pct"] = computed_pct
            return None

    state["progress_pct"] = computed_pct
    state["current_step"] = step_id
    if final_msg:
        state["current_msg"] = final_msg
    if status in ("started", "progress"):
        state["current_action"] = final_msg

    return append_event(
        state,
        {
            "kind": "step",
            "step": step_id,
            "status": status,
            "pct": computed_pct,
            "msg": final_msg,
        },
    )


def record_action(
    state: dict[str, Any],
    tool: str,
    summary: str,
    *,
    ok: bool | None = None,
    detail: str = "",
) -> dict[str, Any] | None:
    clean_summary = " ".join(summary.split())[:140]
    state["current_action"] = f"{tool}: {clean_summary}" if clean_summary else tool

    # Deduplicate consecutive identical action summaries
    events = state.get("events", [])
    if events:
        last = events[-1]
        if (
            last.get("kind") == "action"
            and last.get("tool") == tool
            and last.get("summary") == clean_summary
            and last.get("ok") == ok
        ):
            return None

    ev: dict[str, Any] = {
        "kind": "action",
        "step": state.get("current_step") or "",
        "pct": state.get("progress_pct", 0),
        "tool": tool,
        "summary": clean_summary,
    }
    if ok is not None:
        ev["ok"] = ok
    if detail:
        ev["detail"] = detail[:180]
    return append_event(state, ev)


def render_status_md(state: dict[str, Any]) -> str:
    pct = int(state.get("progress_pct", 0))
    filled = round(pct / 5)
    bar = "#" * filled + "-" * (20 - filled)
    icons = {"done": "x", "started": "~", "progress": "~", "failed": "!", "skipped": "-", "pending": " "}
    stats = state.get("stats") or {}
    lines = [
        "# OpenCode Bot — Live Status",
        "",
        f"- **Status:** `{state.get('status', 'running')}` (`[{bar}] {pct}%`)",
        f"- **Run:** {state.get('run_url') or state.get('run_id')}",
        f"- **Branch:** `{state.get('branch') or 'pending'}`",
        f"- **Model:** `{state.get('model') or 'pending'}`",
        f"- **Current Step:** `{state.get('current_step') or 'starting'}` — {state.get('current_msg') or ''}",
        f"- **Last Action:** `{state.get('current_action') or 'idle'}`",
        f"- **Activity:** edits={stats.get('edits', 0)}, commands={stats.get('commands', 0)}, snapshots={state.get('snapshots', 0)}",
        f"- **Updated (UTC):** `{state.get('updated_at')}`",
    ]
    if state.get("pr_url"):
        lines.append(f"- **Fork PR:** {state['pr_url']}")
    lines.extend(["", "## Steps", ""])
    for s in state.get("steps", []):
        mark = icons.get(s.get("status", "pending"), " ")
        msg = f" — {s['msg']}" if s.get("msg") else ""
        lines.append(f"- `[{mark}]` **{s['label']}** (`{s['id']}`: `{s['status']}`){msg}")
    lines.extend(["", "## Key Summary Events", ""])
    for ev in state.get("events", [])[-25:]:
        ts = ev.get("ts", "")[11:19]
        if ev.get("kind") == "step":
            lines.append(f"- `{ts}` **[{ev.get('pct', 0):3d}%] {ev.get('step')} ({ev.get('status')})**: {ev.get('msg')}")
        else:
            status_tag = ""
            if "ok" in ev:
                status_tag = " (ok)" if ev["ok"] else " (FAILED)"
            lines.append(f"- `{ts}` `[{ev.get('tool')}]` {ev.get('summary')}{status_tag}")
    lines.append("")
    return "\n".join(lines)


def publish_status_branch(state: dict[str, Any]) -> bool:
    """Publish state to single-commit orphan branch `bot/dn-status` via GitHub API."""
    token = os.environ.get("DN_BOT_STATUS_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    repo = os.environ.get("GITHUB_REPOSITORY") or state.get("repo") or ""
    if not token or not repo:
        return False

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "dn-bot-progress/1.0",
    }

    def api(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            return exc.code, raw
        except Exception as exc:
            return 0, str(exc)

    status_json_bytes = (json.dumps(state, indent=2) + "\n").encode("utf-8")
    status_md_bytes = render_status_md(state).encode("utf-8")

    code_j, blob_j = api(
        "POST",
        "/git/blobs",
        {"content": base64.b64encode(status_json_bytes).decode("ascii"), "encoding": "base64"},
    )
    if code_j not in (200, 201):
        print(f"::warning::bot_progress publish blob failed ({code_j}): {str(blob_j)[:200]}", file=sys.stderr)
        return False

    code_m, blob_m = api(
        "POST",
        "/git/blobs",
        {"content": base64.b64encode(status_md_bytes).decode("ascii"), "encoding": "base64"},
    )
    if code_m not in (200, 201):
        return False

    code_t, tree = api(
        "POST",
        "/git/trees",
        {
            "tree": [
                {"path": "status.json", "mode": "100644", "type": "blob", "sha": blob_j["sha"]},
                {"path": "status.md", "mode": "100644", "type": "blob", "sha": blob_m["sha"]},
            ]
        },
    )
    if code_t not in (200, 201):
        return False

    msg = f"bot-status: [{state.get('progress_pct', 0)}%] {state.get('current_step') or 'init'} ({state.get('status')})"
    code_c, commit = api(
        "POST",
        "/git/commits",
        {"message": msg, "tree": tree["sha"], "parents": []},
    )
    if code_c not in (200, 201):
        return False

    ref_name = f"heads/{STATUS_BRANCH}"
    code_p, _ = api(
        "PATCH",
        f"/git/refs/{ref_name}",
        {"sha": commit["sha"], "force": True},
    )
    if code_p == 200:
        return True
    if code_p in (404, 422):
        code_cr, _ = api(
            "POST",
            "/git/refs",
            {"ref": f"refs/{ref_name}", "sha": commit["sha"]},
        )
        return code_cr in (200, 201)
    return False


def summarize_tool_use(part: dict[str, Any]) -> tuple[str, str, bool | None]:
    tool = str(part.get("tool") or part.get("name") or "tool").lower()
    st = part.get("state") if isinstance(part.get("state"), dict) else {}
    inp = st.get("input") if isinstance(st.get("input"), dict) else {}
    if not inp and isinstance(part.get("input"), dict):
        inp = part["input"]

    title = str(st.get("title") or "")
    status = str(st.get("status") or "")
    metadata = st.get("metadata") if isinstance(st.get("metadata"), dict) else {}
    exit_code = metadata.get("exit")
    ok: bool | None = None
    if status == "error":
        ok = False
    elif status == "completed":
        ok = (exit_code == 0) if isinstance(exit_code, int) else True

    cwd_prefix = os.getcwd().rstrip("/") + "/"
    if tool in ("bash", "shell"):
        cmd = str(inp.get("command") or title or "")
        first = cmd.splitlines()[0].strip() if cmd else "shell command"
        summary = CD_PREFIX_RE.sub("", first)
    elif tool in ("read", "edit", "write", "multiedit", "patch"):
        path = str(inp.get("filePath") or inp.get("file_path") or inp.get("path") or title or "")
        if path.startswith(cwd_prefix):
            path = path[len(cwd_prefix) :]
        summary = path or tool
    elif tool in ("grep", "glob"):
        summary = str(inp.get("pattern") or title or tool)
    elif tool == "skill":
        summary = str(inp.get("id") or inp.get("name") or title or "load skill")
    else:
        summary = title or str(inp)[:100] or tool

    return tool, summary[:140], ok


def is_valuable_action(tool: str, summary: str, ok: bool | None) -> bool:
    """Filter out noisy read-only inspection calls; keep only meaningful progress."""
    if ok is False:
        return True
    if tool in NOISY_TOOLS:
        return False
    if tool in ("skill", "edit", "write", "multiedit", "patch", "task", "snapshot"):
        return True
    if tool in ("bash", "shell"):
        return bool(VALUABLE_SHELL_RE.search(summary))
    return True


def parse_markers_in_text(state: dict[str, Any], text: str) -> bool:
    """Extract explicit `[DN_BOT] STEP=... STATUS=... PCT=... MSG=...` markers."""
    matched_any = False
    for line in text.splitlines():
        m = DN_BOT_MARKER_RE.search(line.strip())
        if not m:
            continue
        step_id = m.group(1).lower()
        status = m.group(2).lower()
        pct = int(m.group(3)) if m.group(3) else None
        msg = m.group(4).strip()
        if update_step(state, step_id, status, msg, pct) is not None:
            matched_any = True
    return matched_any


def commit_and_push_snapshot(
    state: dict[str, Any],
    snapshot_branch: str,
    push_enabled: bool,
) -> bool:
    """Commit & push a checkpoint snapshot of non-scratch changes while OpenCode runs."""
    st = subprocess.run(
        ["git", "status", "--porcelain"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if st.returncode != 0 or not st.stdout.strip():
        return False

    paths: list[str] = []
    for line in st.stdout.splitlines():
        if len(line) < 4:
            continue
        rel = line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        if rel in SCRATCH_PATHS or rel.startswith(".opencode/") or rel.startswith(".github/workflows/"):
            continue
        paths.append(rel)

    if not paths:
        return False

    for rel in paths:
        if Path(rel).exists():
            subprocess.run(["git", "add", "--", rel], check=False)
        else:
            subprocess.run(["git", "rm", "--cached", "--ignore-unmatch", "--", rel], check=False)

    diff_check = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False)
    if diff_check.returncode == 0:
        return False

    snap_num = int(state.get("snapshots", 0)) + 1
    step = state.get("current_step") or "task"
    pct = int(state.get("progress_pct", 0))
    commit_msg = f"wip(snapshot #{snap_num}): {step} ({pct}%)"
    cm = subprocess.run(
        ["git", "commit", "-m", commit_msg],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if cm.returncode != 0:
        return False

    pushed_note = ""
    if push_enabled and snapshot_branch:
        pr = subprocess.run(
            ["git", "push", "origin", f"HEAD:{snapshot_branch}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        pushed_note = f" -> origin/{snapshot_branch}" if pr.returncode == 0 else " (local commit only; push failed)"

    state["snapshots"] = snap_num
    record_action(
        state,
        "snapshot",
        f"Checkpoint #{snap_num}: {len(paths)} file(s) committed{pushed_note}",
        ok=True,
    )
    save_state(state)
    publish_status_branch(state)
    return True


def run_single_model(
    state: dict[str, Any],
    model: str,
    prompt: str,
    log_path: Path,
    events_log_path: Path,
    idle_timeout: int,
    max_runtime: int,
    publish_interval: float,
    snapshot_interval: int,
    snapshot_branch: str,
    snapshot_push: bool,
) -> int:
    state["model"] = model
    record_action(state, "opencode", f"Session started ({model})")
    save_state(state)
    publish_status_branch(state)

    cmd = [
        "opencode",
        "run",
        "--standalone",
        "--auto",
        "--archived",
        "--format",
        "json",
        "--model",
        model,
        prompt,
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    assert proc.stdout is not None

    started_at = time.monotonic()
    last_activity = started_at
    last_publish = started_at
    last_snapshot = started_at
    dirty = False
    saw_error = False
    stats = state.setdefault("stats", {"edits": 0, "commands": 0, "reads": 0})

    def terminate_proc() -> None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            time.sleep(3)
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass

    with (
        log_path.open("a", encoding="utf-8") as human_log,
        events_log_path.open("a", encoding="utf-8") as raw_log,
    ):
        human_log.write(f"\n=== Running OpenCode with model: {model} ===\n")
        human_log.flush()

        fd = proc.stdout.fileno()
        while True:
            ready, _, _ = select.select([fd], [], [], 5.0)
            now = time.monotonic()

            # Periodic snapshot checkpoint (if enabled)
            if snapshot_interval > 0 and (now - last_snapshot) >= snapshot_interval:
                last_snapshot = now
                if commit_and_push_snapshot(state, snapshot_branch, snapshot_push):
                    last_publish = now
                    dirty = False

            # Wall-clock timeout (leaves buffer for workflow final commit & PR)
            if max_runtime > 0 and (now - started_at) >= max_runtime:
                msg = f"Reached wall-clock budget ({max_runtime}s) on {model}; saving remaining changes"
                print(f"::warning::{msg}", flush=True)
                human_log.write(f"[WALL_TIMEOUT] {msg}\n")
                human_log.flush()
                record_action(state, "timeout", msg, ok=False)
                save_state(state)
                publish_status_branch(state)
                terminate_proc()
                return 124

            if ready:
                line = proc.stdout.readline()
                if not line:
                    break
                last_activity = now
                raw_log.write(line)
                raw_log.flush()
                stripped = line.strip()
                if not stripped:
                    continue

                major_change = False
                try:
                    ev = json.loads(stripped)
                except json.JSONDecodeError:
                    human_log.write(line)
                    human_log.flush()
                    if parse_markers_in_text(state, stripped):
                        major_change = True
                        dirty = True
                    continue

                if not isinstance(ev, dict):
                    continue

                ev_type = str(ev.get("type") or "")
                part = ev.get("part") if isinstance(ev.get("part"), dict) else {}

                if ev_type == "tool_use":
                    tool, summary, ok = summarize_tool_use(part)
                    if tool in ("edit", "write", "multiedit", "patch"):
                        stats["edits"] = int(stats.get("edits", 0)) + 1
                    elif tool in ("bash", "shell"):
                        stats["commands"] = int(stats.get("commands", 0)) + 1
                    elif tool in NOISY_TOOLS:
                        stats["reads"] = int(stats.get("reads", 0)) + 1

                    human_log.write(f"[{utc_now()[11:19]}] [{tool}] {summary} (ok={ok})\n")
                    human_log.flush()

                    if is_valuable_action(tool, summary, ok):
                        if record_action(state, tool, summary, ok=ok) is not None:
                            dirty = True
                elif ev_type == "text":
                    text = str(part.get("text") or ev.get("text") or "")
                    if text:
                        human_log.write(text + ("\n" if not text.endswith("\n") else ""))
                        human_log.flush()
                        if parse_markers_in_text(state, text):
                            major_change = True
                            dirty = True
                elif ev_type == "step_start":
                    sid = ev.get("sessionID") or part.get("sessionID")
                    if sid and not state.get("opencode_session_id"):
                        state["opencode_session_id"] = str(sid)
                elif ev_type == "step_finish":
                    reason = str(part.get("reason") or "")
                    if reason:
                        human_log.write(f"[{utc_now()[11:19]}] step_finish reason={reason}\n")
                        human_log.flush()
                elif ev_type == "error":
                    err_obj = ev.get("error") or {}
                    err_msg = str(
                        (err_obj.get("data", {}) if isinstance(err_obj, dict) else {}).get("message")
                        or (err_obj.get("message") if isinstance(err_obj, dict) else err_obj)
                        or ev
                    )
                    saw_error = True
                    record_action(state, "error", err_msg[:140], ok=False)
                    human_log.write(f"[ERROR] {err_msg}\n")
                    human_log.flush()
                    major_change = True
                    dirty = True

                if (major_change and (now - last_publish) >= 10.0) or (
                    dirty and (now - last_publish) >= publish_interval
                ):
                    save_state(state)
                    publish_status_branch(state)
                    last_publish = now
                    dirty = False
            else:
                if proc.poll() is not None:
                    break
                if dirty and (now - last_publish) >= publish_interval:
                    save_state(state)
                    publish_status_branch(state)
                    last_publish = now
                    dirty = False
                if idle_timeout > 0 and (now - last_activity) >= idle_timeout:
                    msg = f"OpenCode idle for {idle_timeout}s on {model}; terminating stalled session"
                    print(f"::warning::{msg}", flush=True)
                    human_log.write(f"[IDLE_TIMEOUT] {msg}\n")
                    human_log.flush()
                    record_action(state, "timeout", msg, ok=False)
                    save_state(state)
                    publish_status_branch(state)
                    terminate_proc()
                    return 124

    rc = proc.wait()
    if dirty:
        save_state(state)
        publish_status_branch(state)
    if rc == 0 and saw_error:
        return 1
    return rc


def cmd_emit(args: argparse.Namespace) -> int:
    if os.environ.get("DN_BOT_DISABLE_STATUS", "").lower() in ("1", "true", "yes"):
        return 0
    state = default_state(args.workflow_type) if args.reset else load_state(args.workflow_type)
    if args.action:
        record_action(state, args.tool or "workflow", args.action, ok=args.ok)
    if args.step:
        update_step(
            state,
            args.step,
            args.status or "progress",
            args.msg or "",
            args.pct,
            run_status=args.run_status,
            branch=args.branch,
            model=args.model,
            pr_url=args.pr_url,
        )
    elif args.run_status or args.pr_url or args.branch or args.model:
        if args.run_status:
            state["status"] = args.run_status
        if args.pr_url:
            state["pr_url"] = args.pr_url
        if args.branch:
            state["branch"] = args.branch
        if args.model:
            state["model"] = args.model
        state["updated_at"] = utc_now()

    save_state(state)
    if not args.no_publish:
        publish_status_branch(state)
    return 0


def cmd_run_opencode(args: argparse.Namespace) -> int:
    state = load_state(args.workflow_type)
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    candidates = [args.model]
    if args.fallbacks:
        candidates.extend([m.strip() for m in args.fallbacks.split(",") if m.strip()])

    log_path = Path(args.log)
    events_log_path = Path(args.events_log)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    events_log_path.parent.mkdir(parents=True, exist_ok=True)

    rc = 1
    for m in candidates:
        rc = run_single_model(
            state=state,
            model=m,
            prompt=prompt,
            log_path=log_path,
            events_log_path=events_log_path,
            idle_timeout=args.idle_timeout,
            max_runtime=args.max_runtime,
            publish_interval=args.publish_interval,
            snapshot_interval=args.snapshot_interval,
            snapshot_branch=args.snapshot_branch,
            snapshot_push=args.snapshot_push,
        )
        if rc == 0:
            return 0
        # If we hit wall-clock budget, stop immediately so workflow can commit remaining edits
        if rc == 124 and args.max_runtime > 0:
            return 124
        print(f"::warning::OpenCode exited {rc} with model {m}; trying next fallback if available.", flush=True)
    return rc


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_emit = sub.add_parser("emit", help="Emit a step or action update and publish live status")
    p_emit.add_argument("--reset", action="store_true", help="Initialize a fresh run state")
    p_emit.add_argument("--workflow-type", choices=("release", "task"), default="release")
    p_emit.add_argument("--step", default=None)
    p_emit.add_argument("--status", default=None)
    p_emit.add_argument("--pct", type=int, default=None)
    p_emit.add_argument("--msg", default="")
    p_emit.add_argument("--action", default=None)
    p_emit.add_argument("--tool", default="workflow")
    p_emit.add_argument("--ok", type=lambda s: s.lower() == "true", default=None)
    p_emit.add_argument("--run-status", default=None)
    p_emit.add_argument("--branch", default=None)
    p_emit.add_argument("--model", default=None)
    p_emit.add_argument("--pr-url", default=None)
    p_emit.add_argument("--no-publish", action="store_true")

    p_run = sub.add_parser("run-opencode", help="Run OpenCode with filtered live progress & snapshots")
    p_run.add_argument("--workflow-type", choices=("release", "task"), default="release")
    p_run.add_argument("--model", required=True)
    p_run.add_argument("--fallbacks", default="")
    p_run.add_argument("--prompt-file", required=True)
    p_run.add_argument("--log", default="opencode.log")
    p_run.add_argument("--events-log", default="opencode.events.jsonl")
    p_run.add_argument("--idle-timeout", type=int, default=900)
    p_run.add_argument("--max-runtime", type=int, default=0)
    p_run.add_argument("--publish-interval", type=float, default=45.0)
    p_run.add_argument("--snapshot-interval", type=int, default=0)
    p_run.add_argument("--snapshot-branch", default="")
    p_run.add_argument("--snapshot-push", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "emit":
        return cmd_emit(args)
    if args.command == "run-opencode":
        return cmd_run_opencode(args)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
