#!/usr/bin/env python3
"""Checks changelog fragments against the rules in changelog.d/README.md.

towncrier renders whatever a fragment says, so a fragment that breaks the
changelog's style would only be noticed at release time. This checks, for each
fragment:

* it sits directly in ``changelog.d/`` and is named ``<PR>.<type>.md`` after
  its pull request (rendered as ``(#<PR>)``), or ``+<name>.<type>.md`` when
  there is none, optionally with a counter (``.1``) before ``.md``;
* its type is known and the name has no whitespace;
* its text is one bullet: no bullet or type prefix of its own on any line, no
  PR reference of its own at the end (it comes from the name), and no trailing
  period.

Usage:
  python .github/check_changelog_fragments.py            # all fragments
  python .github/check_changelog_fragments.py FILE ...   # just these
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FRAGMENT_DIR = "changelog.d"
# Same order as [[tool.towncrier.type]] in pyproject.toml; `sec` renders as
# SECURITY, the others as their uppercase name.
TYPES = (
    "api", "enh", "bug", "perf", "sec", "dep", "build", "maint", "upstream", "tst",
    "doc", "ci",
)  # fmt: skip
PREFIXES = {t: t.upper() for t in TYPES} | {"sec": "SECURITY"}
# Not fragments: the docs and the template. By path: a README.md anywhere else
# is a misplaced fragment.
IGNORED = {f"{FRAGMENT_DIR}/README.md", f"{FRAGMENT_DIR}/template.md.j2"}

NAME = re.compile(r"^(?:\d+|\+[^.\s/]+)\.(?P<type>[a-z]+)(?:\.\d+)?\.md$")
PREFIX = re.compile(
    r"^(-\s|\*\s|(" + "|".join(sorted(set(PREFIXES.values()))) + r"|SEC):)"
)
TRAILING_REFERENCE = re.compile(r"\(#\d+(?:,\s*#\d+)*\)$")


def problems(path: Path) -> list[str]:
    rel = path.relative_to(ROOT).as_posix()
    parts = rel.split("/")
    if len(parts) != 2 or parts[0] != FRAGMENT_DIR:
        return [f"{rel}: fragments go directly in {FRAGMENT_DIR}/"]
    match = NAME.match(parts[1])
    if not match or match["type"] not in TYPES:
        return [
            f"{rel}: name it <PR>.<type>.md (or +<name>.<type>.md without a PR), "
            f"without spaces, with <type> one of {', '.join(TYPES)}"
        ]

    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return [f"{rel}: is empty"]
    found = []
    if any(PREFIX.match(line.strip()) for line in text.splitlines()):
        found.append(
            f"{rel}: no bullet or type prefix; one fragment is one bullet, and "
            "its prefix comes from the file name"
        )
    if TRAILING_REFERENCE.search(text):
        found.append(
            f"{rel}: leave out the trailing (#...); name the file after the PR "
            "and the reference is added"
        )
    if text.endswith("."):
        found.append(f"{rel}: no trailing period")
    return found


def main(argv: list[str]) -> int:
    if argv:
        paths = [(ROOT / a).resolve() for a in argv]
    else:
        paths = sorted(p for p in (ROOT / FRAGMENT_DIR).rglob("*") if p.is_file())
    paths = [p for p in paths if p.relative_to(ROOT).as_posix() not in IGNORED]

    errors = [e for p in paths for e in problems(p)]
    for e in errors:
        print(e, file=sys.stderr)
    if errors:
        return 1
    print(f"{len(paths)} changelog fragment(s) valid.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
