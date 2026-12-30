"""What `start_release.py` and `stage_release.py` share: running commands, asking, and reading CHANGELOG.md.

Nothing here is used by a build. `release.py` packages one platform on that platform's machine; the two
scripts above run once, on the machine of the person cutting the release.
"""

import re
import subprocess
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_VERSION = re.compile(r"\d+\.\d+\.\d+")
_UNRELEASED_LINK = re.compile(r"^\[Unreleased\]: (\S+)/compare/v(\d+\.\d+\.\d+)\.\.\.HEAD$", re.MULTILINE)
_HEADING = "## [Unreleased]\n"


def read(*command: str) -> str:
    """A command's output. Stops the script with the command's own message when it fails."""
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise SystemExit(f"`{' '.join(command)}` failed:\n{result.stderr.strip()}")
    return result.stdout


def run(*command: str, cwd: Path = ROOT) -> bool:
    """Run a command with its output on screen, and say whether it succeeded."""
    return subprocess.run(command, cwd=cwd).returncode == 0


def confirm(question: str) -> bool:
    """Only a typed yes counts, so a stray Enter never pushes or publishes anything."""
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def parse_version(text: str) -> tuple[int, ...]:
    if not _VERSION.fullmatch(text):
        raise SystemExit(f"{text!r} is not a version like 0.3.5.")
    return tuple(int(part) for part in text.split("."))


def section(changelog: str, name: str) -> str:
    """The text under `## [name]`, up to the next release or the links at the foot of the file."""
    found = re.search(
        rf"^## \[{re.escape(name)}\][^\n]*\n(.*?)(?=^## \[|^\[[^\]\n]+\]: |\Z)", changelog, re.MULTILINE | re.DOTALL
    )
    if not found:
        raise SystemExit(f"CHANGELOG.md has no [{name}] section.")
    return found[1].strip("\n")


def repository_url(changelog: str) -> str:
    return _unreleased_link(changelog)[1]


def _unreleased_link(changelog: str) -> re.Match:
    link = _UNRELEASED_LINK.search(changelog)
    if not link:
        raise SystemExit("CHANGELOG.md has no `[Unreleased]: .../compare/vX.Y.Z...HEAD` link at its foot.")
    return link


def name_release(changelog: str, version: str, released: date) -> str:
    """Give the Unreleased entries their version and date, and open an empty Unreleased section above them."""
    if not section(changelog, "Unreleased").strip():
        raise SystemExit("The [Unreleased] section of CHANGELOG.md is empty.")
    link = _unreleased_link(changelog)
    url, previous = link.groups()
    links = f"[Unreleased]: {url}/compare/v{version}...HEAD\n[{version}]: {url}/compare/v{previous}...v{version}"
    changelog = changelog[: link.start()] + links + changelog[link.end() :]
    return changelog.replace(_HEADING, f"{_HEADING}\n## [{version}] - {released.isoformat()}\n", 1)


def release_notes(changelog: str, version: str) -> str:
    """A release's section with each entry on one line, because the Releases page shows a line break
    wherever the file wraps."""
    lines: list[str] = []
    for line in section(changelog, version).splitlines():
        continues = re.match(r" +[^ -]", line)
        if continues and lines and lines[-1]:
            lines[-1] += " " + line.strip()
        else:
            lines.append(line)
    return "\n".join(lines) + "\n"
