#!/usr/bin/env python3
"""Live structured progress emitter and OpenCode JSON-stream runner for dn-release-bot.

Provides two subcommands:
  - `emit`: record a workflow step/action transition and publish to the live
    `bot/dn-status` orphan branch (`status.json` + `status.md`) via GitHub API.
  - `run-opencode`: execute `opencode run --standalone --auto --archived --format json`,
    parse NDJSON events + `[DN_BOT] ...` step markers in real time, stream readable
    progress to stdout/logs, publish throttled live updates to `bot/dn-status`,
    and fall back across free models if a model fails or stalls.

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
MAX_EVENTS = 120

STEP_CATALOG: list[tuple[str, str, int]] = [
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
STEP_INDEX = {sid: idx for idx, (sid, _, _) in enumerate(STEP_CATALOG)}
STEP_DEFAULTS = {sid: (label, pct) for sid, label, pct in STEP_CATALOG}

DN_BOT_MARKER_RE = re.compile(
    r"\[DN_BOT\]\s+"
    r"(?=.*STEP=([a-z0-9_]+))"
    r"(?=.*STATUS=([a-z0-9_]+))"
    r"(?:(?=.*PCT=(\d{1,3})))?"
    r".*?MSG=(.+)$",
    re.IGNORECASE,
)


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def default_state() -> dict[str, Any]:
    run_id = os.environ.get("GITHUB_RUN_ID", "local")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    run_url = f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id != "local" else ""
    now = utc_now()
    return {
        "schema": "dn-bot-progress/v1",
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
        "steps": [
            {"id": sid, "label": label, "status": "pending", "pct": pct, "msg": "", "updated_at": ""}
            for sid, label, pct in STEP_CATALOG
        ],
        "events": [],
    }


def load_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("run_id") == os.environ.get("GITHUB_RUN_ID", data.get("run_id")):
                return data
        except Exception:
            pass
    return default_state()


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
) -> dict[str, Any]:
    if branch:
        state["branch"] = branch
    if model:
        state["model"] = model
    if pr_url:
        state["pr_url"] = pr_url
    if run_status:
        state["status"] = run_status

    now = utc_now()
    step_obj = None
    for s in state["steps"]:
        if s["id"] == step_id:
            step_obj = s
            break
    if step_obj is None:
        label = step_id.replace("_", " ").capitalize()
        step_obj = {"id": step_id, "label": label, "status": status, "pct": pct or state["progress_pct"], "msg": msg, "updated_at": now}
        state["steps"].append(step_obj)
    else:
        step_obj["status"] = status
        if msg:
            step_obj["msg"] = msg
        step_obj["updated_at"] = now

    if pct is not None:
        computed_pct = max(0, min(100, int(pct)))
    elif step_id in STEP_DEFAULTS:
        default_pct = STEP_DEFAULTS[step_id][1]
        if status == "done":
            computed_pct = max(int(state["progress_pct"]), default_pct)
        elif status == "started":
            idx = STEP_INDEX.get(step_id, 0)
            prev_pct = STEP_CATALOG[idx - 1][2] if idx > 0 else 0
            computed_pct = max(int(state["progress_pct"]), prev_pct)
        else:
            computed_pct = int(state["progress_pct"])
    else:
        computed_pct = int(state["progress_pct"])

    state["progress_pct"] = computed_pct
    state["current_step"] = step_id
    if msg:
        state["current_msg"] = msg
    if status in ("started", "progress"):
        state["current_action"] = msg or step_obj["label"]

    return append_event(
        state,
        {
            "kind": "step",
            "step": step_id,
            "status": status,
            "pct": computed_pct,
            "msg": msg or step_obj["label"],
        },
    )


def record_action(
    state: dict[str, Any],
    tool: str,
    summary: str,
    *,
    ok: bool | None = None,
    detail: str = "",
) -> dict[str, Any]:
    clean_summary = " ".join(summary.split())[:180]
    state["current_action"] = f"{tool}: {clean_summary}" if clean_summary else tool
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
        ev["detail"] = detail[:200]
    return append_event(state, ev)


def render_status_md(state: dict[str, Any]) -> str:
    pct = int(state.get("progress_pct", 0))
    filled = round(pct / 5)
    bar = "#" * filled + "-" * (20 - filled)
    icons = {"done": "x", "started": "~", "progress": "~", "failed": "!", "skipped": "-", "pending": " "}
    lines = [
        "# DartNative Release Bot — Live Status",
        "",
        f"- **Status:** `{state.get('status', 'running')}` (`[{bar}] {pct}%`)",
        f"- **Run:** {state.get('run_url') or state.get('run_id')}",
        f"- **Branch:** `{state.get('branch') or 'pending'}`",
        f"- **Model:** `{state.get('model') or 'pending'}`",
        f"- **Current Step:** `{state.get('current_step') or 'starting'}` — {state.get('current_msg') or ''}",
        f"- **Last Action:** `{state.get('current_action') or 'idle'}`",
        f"- **Updated (UTC):** `{state.get('updated_at')}`",
    ]
    if state.get("pr_url"):
        lines.append(f"- **Fork PR:** {state['pr_url']}")
    lines.extend(["", "## Steps", ""])
    for s in state.get("steps", []):
        mark = icons.get(s.get("status", "pending"), " ")
        msg = f" — {s['msg']}" if s.get("msg") else ""
        lines.append(f"- `[{mark}]` **{s['label']}** (`{s['id']}`: `{s['status']}`){msg}")
    lines.extend(["", "## Recent Actions", ""])
    recent = state.get("events", [])[-20:]
    for ev in recent:
        ts = ev.get("ts", "")[11:19]
        if ev.get("kind") == "step":
            lines.append(f"- `{ts}` **[{ev.get('pct', 0):3d}%] {ev.get('step')} ({ev.get('status')})**: {ev.get('msg')}")
        else:
            status_tag = ""
            if "ok" in ev:
                status_tag = " (ok)" if ev["ok"] else " (failed)"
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
    tool = str(part.get("tool") or part.get("name") or "tool")
    state = part.get("state") if isinstance(part.get("state"), dict) else {}
    inp = state.get("input") if isinstance(state.get("input"), dict) else {}
    if not inp and isinstance(part.get("input"), dict):
        inp = part["input"]

    title = str(state.get("title") or "")
    status = str(state.get("status") or "")
    metadata = state.get("metadata") if isinstance(state.get("metadata"), dict) else {}
    exit_code = metadata.get("exit")
    ok: bool | None = None
    if status == "error":
        ok = False
    elif status == "completed":
        ok = (exit_code == 0) if isinstance(exit_code, int) else True

    if tool in ("bash", "shell"):
        cmd = str(inp.get("command") or title or "")
        summary = cmd.splitlines()[0].strip() if cmd else "shell command"
    elif tool in ("read", "edit", "write", "multiedit"):
        path = str(inp.get("filePath") or inp.get("file_path") or inp.get("path") or title or "")
        summary = path or tool
    elif tool in ("grep", "glob"):
        pat = str(inp.get("pattern") or title or "")
        summary = pat or tool
    elif tool == "skill":
        sid = str(inp.get("id") or inp.get("name") or title or "")
        summary = sid or "load skill"
    else:
        summary = title or str(inp)[:120] or tool

    return tool, summary[:180], ok


def infer_step_from_command(state: dict[str, Any], tool: str, summary: str) -> None:
    """Heuristically advance step state if the model didn't emit an explicit [DN_BOT] marker."""
    if tool not in ("bash", "shell", "edit", "write"):
        return
    low = summary.lower()
    cur = state.get("current_step") or ""
    cur_idx = STEP_INDEX.get(cur, -1)

    def advance(step_id: str, msg: str) -> None:
        if STEP_INDEX.get(step_id, -1) >= cur_idx:
            update_step(state, step_id, "progress", msg)

    # Ignore read-only shell inspection commands (cat/grep/sed/head/tail/git diff).
    if tool in ("bash", "shell") and re.search(
        r"(?:^|&&\s*|;\s*)(?:cat|grep|rg|sed|head|tail|ls|find|wc|git\s+(?:status|diff|log|show))\b",
        low,
    ):
        return

    if tool in ("bash", "shell") and ("dn use " in low or "dn precache" in low):
        advance("upgrade_sdk", f"Running {summary[:90]}")
    elif tool in ("bash", "shell") and ("dn pub upgrade" in low or "dn pub get" in low):
        advance("upgrade_plugins", f"Running {summary[:90]}")
    elif "sync_versions.dart" in low or (
        tool in ("edit", "write")
        and any(k in low for k in ("supported_plugins.md", "version.json", ".github/workflows/"))
    ):
        advance("sync_metadata", f"Updating {summary[:90]}")
    elif "d4rtgen_ast.dart" in low:
        if tool in ("edit", "write"):
            advance("fix_and_postfix", "Updating DN-PATCH post-fixes in tool/d4rtgen_ast.dart")
        elif "dart run tool/d4rtgen_ast.dart" in low:
            advance("regen_bridges", f"Running {summary[:90]}")
    elif tool in ("bash", "shell") and (
        "dn analyze" in low or "run_dn_host_tests.py" in low or "dn test " in low
    ):
        advance("fix_and_postfix", f"Running verification: {summary[:80]}")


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
        update_step(state, step_id, status, msg, pct)
        matched_any = True
    return matched_any


def run_single_model(
    state: dict[str, Any],
    model: str,
    prompt: str,
    log_path: Path,
    events_log_path: Path,
    idle_timeout: int,
    publish_interval: float,
) -> int:
    state["model"] = model
    record_action(state, "opencode", f"Starting session with model {model}")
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

    last_activity = time.monotonic()
    last_publish = time.monotonic()
    dirty = False
    saw_error = False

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

                step_changed = False
                try:
                    ev = json.loads(stripped)
                except json.JSONDecodeError:
                    human_log.write(line)
                    human_log.flush()
                    if parse_markers_in_text(state, stripped):
                        step_changed = True
                        dirty = True
                    continue

                if not isinstance(ev, dict):
                    continue

                ev_type = str(ev.get("type") or "")
                part = ev.get("part") if isinstance(ev.get("part"), dict) else {}

                if ev_type == "tool_use":
                    tool, summary, ok = summarize_tool_use(part)
                    record_action(state, tool, summary, ok=ok)
                    infer_step_from_command(state, tool, summary)
                    human_log.write(f"[{utc_now()[11:19]}] [{tool}] {summary} (ok={ok})\n")
                    human_log.flush()
                    dirty = True
                elif ev_type == "text":
                    text = str(part.get("text") or ev.get("text") or "")
                    if text:
                        human_log.write(text + ("\n" if not text.endswith("\n") else ""))
                        human_log.flush()
                        if parse_markers_in_text(state, text):
                            step_changed = True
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
                    record_action(state, "error", err_msg[:180], ok=False)
                    human_log.write(f"[ERROR] {err_msg}\n")
                    human_log.flush()
                    step_changed = True
                    dirty = True

                if step_changed or (dirty and (now - last_publish) >= publish_interval):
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
                    human_log.write(f"[TIMEOUT] {msg}\n")
                    human_log.flush()
                    record_action(state, "timeout", msg, ok=False)
                    save_state(state)
                    publish_status_branch(state)
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                        time.sleep(3)
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    return 124

    rc = proc.wait()
    if dirty:
        save_state(state)
        publish_status_branch(state)
    if rc == 0 and saw_error:
        return 1
    return rc


def cmd_emit(args: argparse.Namespace) -> int:
    state = default_state() if args.reset else load_state()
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
    state = load_state()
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
            publish_interval=args.publish_interval,
        )
        if rc == 0:
            return 0
        print(f"::warning::OpenCode exited {rc} with model {m}; trying next fallback if available.", flush=True)
    return rc


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_emit = sub.add_parser("emit", help="Emit a step or action update and publish live status")
    p_emit.add_argument("--reset", action="store_true", help="Initialize a fresh run state")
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

    p_run = sub.add_parser("run-opencode", help="Run OpenCode with JSON streaming & live progress")
    p_run.add_argument("--model", required=True)
    p_run.add_argument("--fallbacks", default="")
    p_run.add_argument("--prompt-file", required=True)
    p_run.add_argument("--log", default="opencode.log")
    p_run.add_argument("--events-log", default="opencode.events.jsonl")
    p_run.add_argument("--idle-timeout", type=int, default=900)
    p_run.add_argument("--publish-interval", type=float, default=10.0)

    args = parser.parse_args(argv)
    if args.command == "emit":
        return cmd_emit(args)
    if args.command == "run-opencode":
        return cmd_run_opencode(args)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
