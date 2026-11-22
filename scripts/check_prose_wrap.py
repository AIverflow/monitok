#!/usr/bin/env python3
"""Find hard-wrapped Markdown prose: a paragraph or bullet split over several lines.

    python3 scripts/check_prose_wrap.py README.md docs

Rule (AGENTS.md, Conventions): one line per paragraph or bullet. Code blocks, tables,
headings and HTML lines are skipped. A line is a continuation when the previous line is
prose and it does not start a bullet, a number, a heading, a table row, a fence or HTML.
Exit 1 and print ``file:line`` for each continuation line found. Stdlib only.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_START = re.compile(r"^\s*(?:[-*+]\s|\d+[.)]\s|#|\||<|```|~~~)")


def wrapped_lines(text: str) -> list[int]:
    """Return the 1-based numbers of lines that continue the previous prose line."""
    found: list[int] = []
    in_code = False
    prev_prose = False
    for n, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_code = not in_code
            prev_prose = False
            continue
        if in_code or not stripped:
            prev_prose = False
            continue
        if _START.match(line):
            prev_prose = not stripped.startswith(("|", "<", "#"))
            continue
        if prev_prose:
            found.append(n)
        prev_prose = True
    return found


def main(argv: list[str]) -> int:
    paths: list[Path] = []
    for arg in argv or ["README.md", "docs"]:
        p = Path(arg)
        paths.extend(sorted(p.rglob("*.md")) if p.is_dir() else [p])
    bad = 0
    for path in paths:
        for n in wrapped_lines(path.read_text(encoding="utf-8")):
            print(f"{path}:{n}")
            bad += 1
    if bad:
        print(f"{bad} wrapped line(s)", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
