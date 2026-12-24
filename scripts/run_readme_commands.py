#!/usr/bin/env python3
"""Run the shell commands of README.md exactly as printed.

Every ```sh block is run, in order, in one bash session in an empty directory.
A block preceded by a ``<!-- not run: reason -->`` comment is listed and
skipped. With ``--source`` the ``git clone`` line clones that local repository
(its committed state) instead of the published one.
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

BLOCK = re.compile(r"(?:<!-- not run: (?P<reason>[^>]*?) -->\s*)?^```sh\n(?P<body>.*?)^```",
                   re.MULTILINE | re.DOTALL)
#: Commands whose documented answer can be "no": (exit codes that are fine).
ANSWERS = {"asmg admit": (0, 1), "governed-run": (0, 75)}


def commands(readme: str) -> list[tuple[str, str]]:
    """Return (command, reason-not-to-run) pairs."""
    found = []
    for match in BLOCK.finditer(readme):
        body = match.group("body").replace("\\\n", " ")
        for line in body.splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                found.append((line.strip(), match.group("reason") or ""))
    return found


def script(items: list[tuple[str, str]], source: str) -> str:
    lines = ["unset PYTHONPATH"]
    for command, reason in items:
        if reason:
            lines.append(f"echo {shlex.quote(f'-- not run ({reason}): {command}')}")
            continue
        allowed = next((codes for prefix, codes in ANSWERS.items() if command.startswith(prefix)), (0,))
        actual = command
        if source and command.startswith("git clone "):
            url = command.split()[2]
            actual = f"git clone --quiet {shlex.quote(source)} {shlex.quote(url.rstrip('/').split('/')[-1])}"
        lines += [f"echo {shlex.quote('$ ' + command)}", actual, "code=$?",
                  f"case ' {' '.join(map(str, allowed))} ' in *\" $code \"*) echo \"-- exit $code\" ;; "
                  "*) echo \"-- FAILED with exit $code\"; exit 1 ;; esac"]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--readme", default=str(Path(__file__).resolve().parents[1] / "README.md"))
    parser.add_argument("--source", default="", help="local repository to clone instead of the URL")
    parser.add_argument("--python", default="", help="interpreter to use as python3")
    args = parser.parse_args()
    items = commands(Path(args.readme).read_text(encoding="utf-8"))
    if not any(not reason for _, reason in items):
        print("no commands found", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory(prefix="asmg-readme-") as directory:
        home = Path(directory) / "home"
        work = Path(directory) / "work"
        tools = Path(directory) / "tools"
        for path in (home, work, tools):
            path.mkdir()
        env = {**os.environ, "ASMG_STATE_DIR": str(home / "state")}
        if args.python:
            (tools / "python3").symlink_to(Path(args.python).absolute())
            env["PATH"] = f"{tools}{os.pathsep}{env['PATH']}"
        source = str(Path(args.source).resolve()) if args.source else ""
        sys.stdout.flush()
        done = subprocess.run(["bash", "-c", script(items, source)], cwd=work, env=env,
                              stdin=subprocess.DEVNULL, timeout=900, check=False)
    ran = sum(not reason for _, reason in items)
    if done.returncode == 0:
        print(f"ok: {ran} commands run, {len(items) - ran} listed but not run")
    else:
        print("FAILED: stopped at the command above")
    return done.returncode


if __name__ == "__main__":
    raise SystemExit(main())
