#!/usr/bin/env python3
"""Run `dn test` on Linux with targeted retries for `flutter_tester` SIGSEGVs.

DartNative 1.16.0+'s Linux `flutter_tester` occasionally terminates a random
test subprocess with SIGSEGV (`TestDeviceException(Shell subprocess crashed
with segmentation fault.)`) even when every test passes. Re-runs ONLY the
crashed file(s) with `-j 1` when every `[E]` line belongs to a SIGSEGV'd
subprocess, while failing immediately on any real test or compile failure.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

LOG_PATH = Path("test.log")
SEGFAULT_MARKER = "TestDeviceException(Shell subprocess crashed with segmentation fault.)"
TEST_RESULT_RE = re.compile(r"^\d+:\d+ \+\d+(?: ~\d+)?(?: -\d+)?: (.*)$")


def run_dn_test(targets: list[str], *, append: bool = False) -> tuple[int, str]:
    cmd = ["dn", "test", *targets, "--reporter", "expanded"]
    if append:
        cmd.insert(2, "-j")
        cmd.insert(3, "1")
    lines: list[str] = []
    mode = "a" if append else "w"
    with LOG_PATH.open(mode, encoding="utf-8") as log_file:
        if append:
            banner = f"\n=== Retrying SIGSEGV-crashed test(s): {' '.join(targets)} ===\n"
            sys.stdout.write(banner)
            log_file.write(banner)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            log_file.write(line)
            lines.append(line.rstrip("\r\n"))
        return proc.wait(), "\n".join(lines)


def segfault_only_targets(output: str, targets: list[str]) -> list[str] | None:
    lines = output.splitlines()
    crashed: list[str] = []
    for i, line in enumerate(lines):
        if line.strip() == SEGFAULT_MARKER and i >= 2:
            if lines[i - 2].strip() == "unhandled error during finalization of test:":
                path = lines[i - 1].strip()
                if path and path not in crashed:
                    crashed.append(path)
    if not crashed:
        return None
    crashed_set = set(crashed)
    single_file = (
        len(targets) == 1
        and targets[0].endswith(".dart")
        and crashed_set == {os.path.abspath(targets[0])}
    )
    saw_error_line = False
    for line in lines:
        m = TEST_RESULT_RE.match(line)
        if not m:
            continue
        body = m.group(1)
        if not body.endswith("[E]"):
            continue
        saw_error_line = True
        if body.endswith(" - did not complete [E]"):
            matched = single_file or any(
                body.startswith(f"{p}: ") for p in crashed_set
            )
        elif body.startswith("loading "):
            path = body[len("loading ") : -len(" [E]")].strip()
            matched = path in crashed_set
        else:
            matched = False
        if not matched:
            return None
    if not saw_error_line:
        return None
    return crashed


def main(argv: list[str]) -> int:
    targets = argv or ["test/"]
    max_retries = 3
    for attempt in range(max_retries + 1):
        rc, out = run_dn_test(targets, append=attempt > 0)
        if rc == 0:
            return 0
        retry_targets = segfault_only_targets(out, targets)
        if not retry_targets:
            print(
                "::error::Host tests failed with real test/compilation errors "
                "(not a flutter_tester SIGSEGV)."
            )
            return rc
        if attempt == max_retries:
            print(
                f"::error::flutter_tester still segfaulted after {max_retries} "
                f"retries: {', '.join(retry_targets)}"
            )
            return rc
        rel = [os.path.relpath(p) if os.path.isabs(p) else p for p in retry_targets]
        print(
            f"::warning::Retrying {len(rel)} test file(s) after Linux "
            f"flutter_tester SIGSEGV (attempt {attempt + 1}/{max_retries}): "
            f"{', '.join(rel)}"
        )
        targets = rel
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
