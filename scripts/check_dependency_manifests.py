#!/usr/bin/env python3
"""Refuse a commit whose backend dependency manifests disagree.

`backend/pyproject.toml` is what Python packaging reads; the `backend/requirements*.txt` files are what
the setup scripts, CI and the release build install from. They are kept by hand, so an edit to one alone leaves the other stale, and nothing malfunctions until an
install made from the other file is missing the package or carries a different version.

The comparison is defined once, here: `backend/tests/test_dependency_manifests.py` runs it against the
working tree, and the pre-commit hook runs it against the staged versions (`git show :path`), so a
half-staged edit is judged by what would actually be committed.
"""

import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PYPROJECT = "backend/pyproject.toml"
# Each mirror file, and the path through pyproject.toml to the list it must equal.
MIRRORS = {
    "backend/requirements.txt": ("dependencies",),
    "backend/requirements-test.txt": ("optional-dependencies", "test"),
    "backend/requirements-dev.txt": ("optional-dependencies", "dev"),
}


def requirement_lines(text: str) -> set[str]:
    """The requirements in a requirements file, ignoring comments and blanks. Whole specifier strings are
    kept rather than package names: a version that drifts is as broken as a package that is missing."""
    return {
        stripped
        for line in text.splitlines()
        if (stripped := line.strip()) and not stripped.startswith("#")
    }


def mismatches(read: Callable[[str], str]) -> list[str]:
    """One line per requirement that appears in only one side of a mirrored pair. `read` returns a
    repository-relative file's text, which is what lets the same comparison judge either the working
    tree or the index."""
    project = tomllib.loads(read(PYPROJECT))["project"]
    problems = []
    for mirror, keys in MIRRORS.items():
        listed = project
        for key in keys:
            listed = listed[key]
        declared = set(listed)
        mirrored = requirement_lines(read(mirror))
        problems += [f"  {mirror}: {req}  (not in {PYPROJECT})" for req in sorted(mirrored - declared)]
        problems += [f"  {PYPROJECT}: {req}  (not in {mirror})" for req in sorted(declared - mirrored)]
    return problems


def read_working_tree(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def read_staged(path: str) -> str:
    return subprocess.run(
        ["git", "show", f":{path}"], cwd=ROOT, capture_output=True, check=True, encoding="utf-8"
    ).stdout


def main(argv: list[str]) -> int:
    read = read_working_tree if "--working-tree" in argv else read_staged
    problems = mismatches(read)
    if not problems:
        return 0
    print("Backend dependency manifests disagree:\n", file=sys.stderr)
    for problem in problems:
        print(problem, file=sys.stderr)
    print(
        "\nMake the same addition, removal or version change in both files"
        " (backend/tests/test_dependency_manifests.py checks the same thing).",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
