#!/usr/bin/env python3
"""Start a release: name it in the changelog, set the version, then commit, tag and push.

Pushing the tag starts the Release workflow, which tests and builds every platform. `stage_release.py`
takes over when that finishes. The steps around both are in `docs/releasing.md`, *Release checklist*.

What the release is stays a person's decision. The script shows the changelog beside the commits and asks,
then shows the whole diff and asks again. Until the commit exists, stopping for any reason puts every file
back. The branch and the tag are pushed together, so GitHub has both or neither.

    python scripts/start_release.py 0.3.5
    python scripts/start_release.py 0.3.5 --dry-run    # everything up to the commit, then put back
"""

import argparse
import re
import shlex
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import release_common as common  # noqa: E402  (needs scripts/ on the path first)
from backend import version_sources  # noqa: E402  (needs the root on the path first)

CHANGELOG = ROOT / "CHANGELOG.md"
RELEASING = ROOT / "docs" / "releasing.md"
EDITED = [
    CHANGELOG,
    version_sources.RUNTIME_CONFIG,
    version_sources.PYPROJECT,
    version_sources.PACKAGE_JSON,
    version_sources.PACKAGE_LOCK,
]


def last_release() -> str:
    tags = [tag[1:] for tag in common.read("git", "tag", "--list", "v*").split()]
    releases = [tag for tag in tags if re.fullmatch(r"\d+\.\d+\.\d+", tag)]
    if not releases:
        raise SystemExit("There is no earlier release tag. Fetch the tags with `git fetch --tags`.")
    return max(releases, key=common.parse_version)


def check_repository(version: str) -> str:
    """Refuse anything that would make the release something other than what is on GitHub's main now.
    Returns the previous release."""
    wanted = common.parse_version(version)
    if common.read("git", "branch", "--show-current").strip() != "main":
        raise SystemExit("Releases are cut from main, and another branch is checked out.")
    changes = common.read("git", "status", "--porcelain").rstrip()
    if changes:
        raise SystemExit(f"Commit or remove these changes first:\n{changes}")

    common.read("git", "fetch", "--tags", "origin", "main")
    if common.read("git", "rev-parse", "HEAD") != common.read("git", "rev-parse", "origin/main"):
        raise SystemExit("main and origin/main differ. Push or pull first, so that CI has seen what is released.")

    previous = last_release()
    if wanted <= common.parse_version(previous):
        raise SystemExit(f"{version} is not newer than the last release, {previous}.")
    if version_sources.disagreements():
        raise SystemExit("The version declarations disagree. See `release.py --check`.")
    return previous


def crypto_review_due(releasing: str, today: date) -> str | None:
    """The date of the last cryptography review when it is over a year old, otherwise None."""
    reviewed = re.search(r"^Last reviewed (\d{4}-\d{2}-\d{2})", releasing, re.MULTILINE)
    if not reviewed:
        raise SystemExit("docs/releasing.md no longer says when the vault's cryptography was last reviewed.")
    return reviewed[1] if today - date.fromisoformat(reviewed[1]) > timedelta(days=365) else None


def confirm_manual_checks(previous: str) -> None:
    if common.confirm("Run ui:smoke now? Answer no if it has already passed on this code."):
        if not common.run("npm", "run", "ui:smoke", cwd=ROOT / "frontend"):
            raise SystemExit("ui:smoke failed.")
    elif not common.confirm("Has ui:smoke passed on this code?"):
        raise SystemExit("Run `npm run ui:smoke` in frontend/ first.")

    if not common.confirm("Are the pictures in docs/images still a fair likeness of the app?"):
        raise SystemExit("Run `npm run screenshots` in frontend/, then review and commit the images.")
    if not common.confirm(f"Has ui:stress been run since {previous}, and compared with scale-and-limits.md?"):
        raise SystemExit("Run `npm run ui:stress` in frontend/ first.")
    reviewed = crypto_review_due(RELEASING.read_text(encoding="utf-8"), date.today())
    if reviewed:
        raise SystemExit(
            f"The vault's cryptography was last reviewed {reviewed}, over a year ago. Review it and update the "
            "date (docs/releasing.md, Reviewing the vault's cryptography)."
        )


def confirm_changelog(changelog: str, previous: str) -> None:
    entries = common.section(changelog, "Unreleased")
    commits = common.read("git", "log", "--format=  %h %s", f"v{previous}..HEAD").rstrip()
    print(f"\nCommits since {previous}:\n\n{commits}\n\nChangelog entries for this release:\n\n{entries}\n")
    if not common.confirm("Is the changelog up to date?"):
        raise SystemExit("Update the [Unreleased] section of CHANGELOG.md, then commit and push it.")


def commit_release(version: str, *, dry_run: bool) -> bool:
    """Make the release commit. Every file is put back unless the commit is made."""
    originals = {path: path.read_bytes() for path in EDITED}
    committed = False
    try:
        changelog = common.name_release(CHANGELOG.read_text(encoding="utf-8"), version, date.today())
        CHANGELOG.write_text(changelog, encoding="utf-8")
        version_sources.set_version(version)
        common.run("git", "--no-pager", "diff")
        if dry_run:
            print("\nDry run: nothing was committed, and the files are as they were.")
        elif common.confirm(f"Commit this, tag it v{version} and push both? This starts the release build."):
            paths = [str(path.relative_to(ROOT)) for path in EDITED]
            committed = common.run("git", "commit", "-m", f"Release v{version}", "--", *paths)
            if not committed:
                print("The commit failed. The files are as they were.", file=sys.stderr)
        else:
            print("Stopped. The files are as they were.")
    finally:
        if not committed:
            for path, content in originals.items():
                path.write_bytes(content)
    return committed


def push_release(version: str) -> bool:
    """Tag and push. The commit already exists, so running the script again is no way to recover: a failure
    prints the commands that are left."""
    tag = f"v{version}"
    steps = [("git", "tag", tag), ("git", "push", "--atomic", "origin", "main", tag)]
    for index, step in enumerate(steps):
        if not common.run(*step):
            left = "\n".join(f"  {shlex.join(command)}" for command in steps[index:])
            print(f"\nThe release is committed but not pushed. To finish:\n{left}", file=sys.stderr)
            return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Name, commit, tag and push a release, which starts its build.")
    parser.add_argument("version", help="The version to release, such as 0.3.5.")
    parser.add_argument("--dry-run", action="store_true", help="Show the changes, then put the files back.")
    args = parser.parse_args()

    previous = check_repository(args.version)
    changelog = CHANGELOG.read_text(encoding="utf-8")
    # Built once before any question, so a changelog that cannot be renamed is reported first.
    common.name_release(changelog, args.version, date.today())
    if not args.dry_run:
        confirm_manual_checks(previous)
        confirm_changelog(changelog, previous)
    if not commit_release(args.version, dry_run=args.dry_run):
        return 0 if args.dry_run else 1
    if not push_release(args.version):
        return 1

    tag = f"v{args.version}"
    print(
        f"\nThe build is starting: {common.repository_url(changelog)}/actions/workflows/release.yml\n"
        f"When it has finished: python scripts/stage_release.py {args.version}\n\n"
        "If it fails and needs a fix, commit and push the fix, then move the tag to it:\n"
        f"  git tag -d {tag}\n  git push origin :refs/tags/{tag}\n  git tag {tag}\n  git push origin {tag}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
