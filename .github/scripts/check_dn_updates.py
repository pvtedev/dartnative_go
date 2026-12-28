#!/usr/bin/env python3
"""Fast pre-check for new DartNative (`dn`) SDK releases and tracked plugin updates.

Reads the repository's lockfiles and version pins, runs `dn releases` and
`dn pub outdated --json`, and writes structured JSON/Markdown reports plus
optional GitHub Actions outputs.

Stdlib only — requires no pip packages.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SEMVER_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?$"
)
DN_LOCK_HEADER_RE = re.compile(r"Built with DartNative\s+(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)")
WORKFLOW_DN_RELEASE_RE = re.compile(r'^\s*DN_RELEASE:\s*["\']?([0-9A-Za-z._-]+)["\']?')
VERSION_DART_RE = re.compile(r"kDartNativeVersion\s*=\s*'([^']+)'")

CORE_PACKAGES = {"dartnative", "dartnative_android", "dartnative_ios", "dartnative_skia"}
VENDORED_SKIP = {"riverpod", "tom_d4rt", "tom_d4rt_ast", "tom_d4rt_generator"}
DEFAULT_COMMUNITY_PLUGINS = [
    "app_links_kit",
    "crypto",
    "dio",
    "local_auth_kit",
    "native_bottomsheet",
    "quick_actions_kit",
    "riverpod_kit",
]
EXTRA_ROOT_PLUGINS = [
    "dartnative_live_activities",
    "dartnative_onnxruntime",
    "quick_actions_kit",
    "local_auth_kit",
]


def parse_semver(version: str) -> tuple[int, int, int, int, str] | None:
    """Return a sortable semver tuple where stable sorts above prerelease."""
    m = SEMVER_RE.match(version.strip())
    if not m:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre = m.group(4) or ""
    is_stable = 1 if not pre else 0
    return (major, minor, patch, is_stable, pre)


def is_newer(candidate: str, current: str | None) -> bool:
    if not candidate:
        return False
    if not current:
        return True
    c_key = parse_semver(candidate)
    cur_key = parse_semver(current)
    if c_key is None or cur_key is None:
        return candidate != current
    return c_key > cur_key


def is_prerelease(version: str) -> bool:
    parsed = parse_semver(version)
    return parsed is not None and parsed[3] == 0


def read_dn_plugins_lock(repo: Path) -> tuple[str | None, dict[str, str]]:
    path = repo / "dn_plugins.lock"
    if not path.exists():
        return None, {}
    text = path.read_text(encoding="utf-8")
    dn_ver: str | None = None
    plugins: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            m = DN_LOCK_HEADER_RE.search(line)
            if m:
                dn_ver = m.group(1)
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            plugins[k.strip()] = v.strip()
    return dn_ver, plugins


def read_version_json(repo: Path) -> str | None:
    path = repo / "version.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        val = data.get("dartnative_version")
        return str(val) if val else None
    except Exception:
        return None


def read_version_dart(repo: Path) -> str | None:
    path = repo / "pkgs" / "dngo_api" / "lib" / "version.dart"
    if not path.exists():
        return None
    m = VERSION_DART_RE.search(path.read_text(encoding="utf-8"))
    return m.group(1) if m else None


def read_workflow_pins(repo: Path) -> dict[str, str]:
    wf_dir = repo / ".github" / "workflows"
    pins: dict[str, str] = {}
    if not wf_dir.is_dir():
        return pins
    for path in sorted(wf_dir.glob("*.yml")):
        for line in path.read_text(encoding="utf-8").splitlines():
            m = WORKFLOW_DN_RELEASE_RE.match(line)
            if m:
                pins[path.name] = m.group(1)
                break
    return pins


def read_pubspec_lock(repo: Path) -> dict[str, dict[str, str]]:
    """Lightweight parser for pubspec.lock package version, source, and host URL."""
    path = repo / "pubspec.lock"
    if not path.exists():
        return {}
    packages: dict[str, dict[str, str]] = {}
    in_packages = False
    current_pkg: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        if raw.startswith("packages:"):
            in_packages = True
            continue
        if not in_packages:
            continue
        if raw and not raw.startswith(" "):
            break
        if re.match(r"^  [a-zA-Z0-9_]+:\s*$", raw):
            current_pkg = raw.strip().rstrip(":")
            packages[current_pkg] = {}
            continue
        if current_pkg is None:
            continue
        stripped = raw.strip()
        for field in ("version", "source", "url"):
            if stripped.startswith(f"{field}:"):
                val = stripped.split(":", 1)[1].strip().strip('"').strip("'")
                packages[current_pkg][field] = val
                break
    return packages


def read_supported_plugins_from_pubspec(repo: Path) -> set[str]:
    """Collect supported plugin names declared in root pubspec.yaml."""
    path = repo / "pubspec.yaml"
    if not path.exists():
        return set()
    names: set[str] = set()
    in_block = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if "Supported plugins starts" in stripped:
            in_block = True
            continue
        if "Supported plugins ends" in stripped:
            in_block = False
            continue
        if in_block and re.match(r"^  ([a-zA-Z0-9_]+):", raw):
            name = raw.strip().split(":", 1)[0].strip()
            if name and not name.startswith("#"):
                names.add(name)
    for extra in EXTRA_ROOT_PLUGINS + DEFAULT_COMMUNITY_PLUGINS:
        names.add(extra)
    return names - VENDORED_SKIP


def run_cmd(cmd: list[str], cwd: Path, timeout: int = 120) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out: {' '.join(cmd)}"


def query_dn_releases(repo: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "available": [],
        "in_use": None,
        "installed_version": None,
        "latest_stable": None,
        "error": None,
    }
    if not shutil.which("dn"):
        info["error"] = "dn binary not found on PATH"
        return info

    rc_v, out_v, err_v = run_cmd(["dn", "--version"], repo, timeout=30)
    if rc_v == 0:
        m = re.search(r"DartNative\s+(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)", out_v + "\n" + err_v)
        if m:
            info["installed_version"] = m.group(1)

    rc, out, err = run_cmd(["dn", "releases"], repo, timeout=60)
    if rc != 0:
        info["error"] = (err or out or f"dn releases exited {rc}").strip()
        return info

    versions: list[str] = []
    for line in out.splitlines():
        m = re.match(r"^\s*\*?\s*v?(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\b(.*)$", line)
        if not m:
            continue
        ver = m.group(1)
        rest = m.group(2).lower()
        if ver not in versions:
            versions.append(ver)
        if "in use" in rest or line.lstrip().startswith("*"):
            info["in_use"] = ver

    versions.sort(key=lambda v: parse_semver(v) or (0, 0, 0, 0, v), reverse=True)
    info["available"] = versions
    stable = [v for v in versions if not is_prerelease(v)]
    info["latest_stable"] = stable[0] if stable else (versions[0] if versions else info["installed_version"])
    return info


def query_dn_pub_outdated(repo: Path) -> tuple[dict[str, dict[str, str]], str | None]:
    if not shutil.which("dn"):
        return {}, "dn binary not found on PATH"
    rc, out, err = run_cmd(["dn", "pub", "outdated", "--json"], repo, timeout=180)
    if rc != 0:
        return {}, (err or out or f"dn pub outdated exited {rc}").strip()
    start = out.find("{")
    if start < 0:
        return {}, "dn pub outdated --json did not return JSON"
    try:
        data = json.loads(out[start:])
    except json.JSONDecodeError as exc:
        return {}, f"failed to parse dn pub outdated JSON: {exc}"

    results: dict[str, dict[str, str]] = {}
    for pkg in data.get("packages", []):
        name = pkg.get("package")
        if not name or name in VENDORED_SKIP:
            continue
        entry: dict[str, str] = {}
        for key in ("current", "upgradable", "resolvable", "latest"):
            sub = pkg.get(key)
            if isinstance(sub, dict) and sub.get("version"):
                entry[key] = str(sub["version"])
        if entry:
            results[name] = entry
    return results, None


def build_report(
    repo: Path,
    target_dn_release: str | None,
    offline: bool,
    skip_dn: bool,
) -> dict[str, Any]:
    warnings: list[str] = []

    dn_lock_ver, dn_plugins = read_dn_plugins_lock(repo)
    version_json_ver = read_version_json(repo)
    version_dart_ver = read_version_dart(repo)
    workflow_pins = read_workflow_pins(repo)
    pubspec_lock = read_pubspec_lock(repo)
    tracked_plugins = read_supported_plugins_from_pubspec(repo) | set(dn_plugins.keys())

    # 1. Check DartNative SDK release
    dn_info = {"available": [], "in_use": None, "installed_version": None, "latest_stable": None, "error": None}
    if not skip_dn:
        dn_info = query_dn_releases(repo)
        if dn_info.get("error"):
            warnings.append(f"dn releases: {dn_info['error']}")

    dn_current = dn_lock_ver or version_json_ver or version_dart_ver
    dn_latest = target_dn_release or dn_info.get("latest_stable") or dn_current

    dn_changed = bool(dn_latest and dn_current and is_newer(dn_latest, dn_current))
    if target_dn_release and dn_current and target_dn_release != dn_current:
        dn_changed = True

    pin_sources: dict[str, str | None] = {
        "dn_plugins.lock": dn_lock_ver,
        "version.json": version_json_ver,
        "pkgs/dngo_api/lib/version.dart": version_dart_ver,
        **{f".github/workflows/{k}": v for k, v in workflow_pins.items()},
    }
    expected_dn = dn_latest or dn_current
    drifted_pins = {
        src: ver
        for src, ver in pin_sources.items()
        if ver is not None and expected_dn is not None and ver != expected_dn
    }
    dn_pin_drift = bool(drifted_pins)

    # 2. Check tracked plugins via `dn pub outdated --json` (fast, single call)
    outdated_map: dict[str, dict[str, str]] = {}
    if not skip_dn and not offline:
        outdated_map, outdated_err = query_dn_pub_outdated(repo)
        if outdated_err:
            warnings.append(f"dn pub outdated: {outdated_err}")

    plugin_updates: list[dict[str, Any]] = []
    for name in sorted(tracked_plugins):
        if name in CORE_PACKAGES or name in VENDORED_SKIP:
            continue

        out_entry = outdated_map.get(name)
        if not out_entry:
            continue

        is_first_party = name in dn_plugins or name.startswith("dartnative_")
        lock_entry = pubspec_lock.get(name, {})
        current_ver = dn_plugins.get(name) or lock_entry.get("version") or out_entry.get("current")

        candidates: list[tuple[str, str]] = []
        for field in ("latest", "resolvable", "upgradable"):
            v = out_entry.get(field)
            if v and not is_prerelease(v):
                candidates.append((v, f"dn pub outdated ({field})"))
        if not candidates:
            continue

        candidates.sort(key=lambda pair: parse_semver(pair[0]) or (0, 0, 0, 0, pair[0]), reverse=True)
        best_ver, best_src = candidates[0]

        if is_newer(best_ver, current_ver):
            upgradable_ver = out_entry.get("upgradable")
            constraint_bump = bool(upgradable_ver and is_newer(best_ver, upgradable_ver))
            plugin_updates.append(
                {
                    "name": name,
                    "category": "first_party" if is_first_party else "community",
                    "current": current_ver or "unknown",
                    "latest": best_ver,
                    "upgradable_within_constraint": upgradable_ver,
                    "constraint_bump_needed": constraint_bump,
                    "source": best_src,
                }
            )

    code_pin_drift = any(not src.startswith(".github/workflows/") for src in drifted_pins)
    has_updates = bool(dn_changed or code_pin_drift or plugin_updates)

    today = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    if dn_changed and dn_latest:
        branch_suffix = f"dn-{dn_latest}"
    elif code_pin_drift and expected_dn and not plugin_updates:
        branch_suffix = f"dn-sync-{expected_dn}"
    else:
        branch_suffix = f"plugins-{today}"

    summary_parts: list[str] = []
    if dn_changed:
        summary_parts.append(f"DartNative {dn_current} -> {dn_latest}")
    elif code_pin_drift:
        summary_parts.append(f"sync DartNative pin -> {expected_dn}")
    if plugin_updates:
        summary_parts.append(f"{len(plugin_updates)} plugin update(s)")
    summary_line = ", ".join(summary_parts) if summary_parts else "No updates found"

    return {
        "checked_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "has_updates": has_updates,
        "summary_line": summary_line,
        "branch_suffix": branch_suffix,
        "dn": {
            "current": dn_current,
            "latest": dn_latest,
            "changed": dn_changed,
            "pin_drift": dn_pin_drift,
            "drifted_pins": drifted_pins,
            "pins": pin_sources,
            "cli_in_use": dn_info.get("in_use"),
            "cli_installed": dn_info.get("installed_version"),
            "available_releases": dn_info.get("available", [])[:15],
        },
        "plugin_updates": plugin_updates,
        "warnings": warnings,
    }


def render_markdown(report: dict[str, Any]) -> str:
    dn = report["dn"]
    lines: list[str] = [
        "# DartNative Release & Plugin Update Report",
        "",
        f"- **Checked (UTC):** `{report['checked_at_utc']}`",
        f"- **Updates Detected:** `{'yes' if report['has_updates'] else 'no'}`",
        f"- **Summary:** {report['summary_line']}",
        "",
        "## DartNative SDK (`dn`)",
        "",
        f"- **Current (`dn_plugins.lock`):** `{dn['current'] or 'unknown'}`",
        f"- **Latest Stable:** `{dn['latest'] or 'unknown'}`",
        f"- **SDK Upgrade Available:** `{'yes' if dn['changed'] else 'no'}`",
        f"- **CLI Installed / In Use:** `{dn['cli_installed'] or 'n/a'}` / `{dn['cli_in_use'] or 'n/a'}`",
        "",
    ]

    if dn["drifted_pins"]:
        lines.extend(
            [
                "### Pin Drift Across Repository Files",
                "",
                "| File | Pinned Version | Target |",
                "| :--- | :--- | :--- |",
            ]
        )
        for src, ver in sorted(dn["drifted_pins"].items()):
            lines.append(f"| `{src}` | `{ver}` | `{dn['latest']}` |")
        lines.append("")

    lines.append("## Outdated Tracked Plugins")
    lines.append("")
    if report["plugin_updates"]:
        lines.extend(
            [
                "| Plugin | Category | Current | Latest | Constraint Bump? | Source |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for p in report["plugin_updates"]:
            bump = "yes" if p["constraint_bump_needed"] else "no"
            lines.append(
                f"| `{p['name']}` | {p['category']} | `{p['current']}` | `{p['latest']}` | {bump} | {p['source']} |"
            )
    else:
        lines.append("_No outdated tracked plugins detected._")
    lines.append("")

    if report["warnings"]:
        lines.append("## Warnings")
        lines.append("")
        for w in report["warnings"]:
            lines.append(f"- {w}")
        lines.append("")

    return "\n".join(lines)


def write_github_output(path: Path, report: dict[str, Any]) -> None:
    dn = report["dn"]
    pairs = {
        "has_updates": "true" if report["has_updates"] else "false",
        "dn_current": dn["current"] or "",
        "dn_latest": dn["latest"] or "",
        "dn_changed": "true" if dn["changed"] else "false",
        "dn_pin_drift": "true" if dn["pin_drift"] else "false",
        "plugin_updates_count": str(len(report["plugin_updates"])),
        "branch_suffix": report["branch_suffix"],
        "summary_line": report["summary_line"],
    }
    with path.open("a", encoding="utf-8") as fh:
        for k, v in pairs.items():
            clean = str(v).replace("\n", " ").strip()
            fh.write(f"{k}={clean}\n")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="Path to repository root")
    parser.add_argument(
        "--target-dn-release",
        default=None,
        help="Optional explicit DartNative SDK version to target instead of latest",
    )
    parser.add_argument("--offline", action="store_true", help="Skip `dn pub outdated`")
    parser.add_argument("--skip-dn", action="store_true", help="Skip invoking the `dn` CLI")
    parser.add_argument("--json-out", default=None, help="Write JSON report to this file")
    parser.add_argument("--markdown-out", default=None, help="Write Markdown report to this file")
    parser.add_argument(
        "--github-output",
        default=None,
        help="Append GitHub Actions outputs to this file (usually $GITHUB_OUTPUT)",
    )
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    target = args.target_dn_release.strip() if args.target_dn_release else None
    report = build_report(
        repo=repo,
        target_dn_release=target or None,
        offline=args.offline,
        skip_dn=args.skip_dn,
    )

    md = render_markdown(report)
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.markdown_out:
        Path(args.markdown_out).write_text(md, encoding="utf-8")
    if args.github_output:
        write_github_output(Path(args.github_output), report)

    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
