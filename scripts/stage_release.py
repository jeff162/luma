#!/usr/bin/env python3
"""Stage a built release in `release/`, check its files, and create the draft on GitHub.

Runs after the build that `start_release.py` started. Publishing stays a click on the Releases page, because
it is public at once and also publishes the container image.

Everything is taken from the tag and from that tag's own build: the notes, the compose file and the
downloads. What an earlier release left in `release/` is removed first, so it cannot be attached to this one.

    python scripts/stage_release.py 0.3.5
    python scripts/stage_release.py 0.3.5 --dry-run    # download and check, create nothing on GitHub
"""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import release_common as common  # noqa: E402  (needs scripts/ on the path first)

STAGING = ROOT / "release"

# The `slug` of each target in `.github/workflows/release.yml`. The Intel Mac kit is built and not published,
# since nobody has tested it on one.
PUBLISHED = ("linux-x64", "linux-arm64", "windows-x64", "macos-arm64")
UNPUBLISHED = ("macos-x64",)


def find_build(tag: str) -> int:
    """The id of the finished build of the commit the tag names. A moved tag has a build for each commit it
    named, so the newest is compared with the tag rather than trusted."""
    commit = common.read("git", "rev-parse", f"{tag}^{{commit}}").strip()
    runs = json.loads(common.read(
        "gh", "run", "list", "--workflow", "release.yml", "--branch", tag, "--event", "push", "--limit", "1",
        "--json", "databaseId,headSha,status,conclusion,url",
    ))
    if not runs:
        raise SystemExit(f"GitHub has no release build for {tag}.")
    build = runs[0]
    if build["headSha"] != commit:
        raise SystemExit(f"{tag} is {commit[:8]} here, but its newest build is of {build['headSha'][:8]}: {build['url']}")
    if build["status"] != "completed":
        raise SystemExit(f"The build has not finished: {build['url']}")
    if build["conclusion"] != "success":
        raise SystemExit(f"The build ended as {build['conclusion']}: {build['url']}")
    return build["databaseId"]


def existing_release(tag: str) -> dict | None:
    result = subprocess.run(
        ["gh", "release", "view", tag, "--json", "isDraft,url"], cwd=ROOT, capture_output=True, text=True
    )
    if result.returncode == 0:
        return json.loads(result.stdout)
    if "release not found" in result.stderr:
        return None
    raise SystemExit(f"Could not ask GitHub about a {tag} release:\n{result.stderr.strip()}")


def check_downloads(downloads: Path, version: str) -> list[Path]:
    """The files to attach, once each published platform has exactly its archive and a checksum that matches."""
    problems = []
    files = []
    found = {folder.name for folder in downloads.iterdir()}
    for name in sorted(found - {f"luma-{slug}" for slug in PUBLISHED + UNPUBLISHED}):
        problems.append(f"{name} is not a platform this script knows. Say whether it is published.")
    for slug in PUBLISHED:
        folder = downloads / f"luma-{slug}"
        if not folder.is_dir():
            problems.append(f"{folder.name} is missing.")
            continue
        names = sorted(path.name for path in folder.iterdir())
        archives = [name for name in names if not name.endswith(".sha256")]
        if (
            len(archives) != 1
            or not archives[0].startswith(f"luma-{version}-{slug}.")
            or names != [archives[0], f"{archives[0]}.sha256"]
        ):
            problems.append(f"{folder.name} should hold one {version} archive and its checksum, and holds: {names}")
            continue
        archive, checksum = (folder / name for name in names)
        with archive.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        if checksum.read_text(encoding="utf-8").split() != [digest, archive.name]:
            problems.append(f"{archive.name} does not match its checksum.")
            continue
        files += [archive, checksum]
    if problems:
        raise SystemExit("The downloads are not ready to publish:\n" + "\n".join(f"  {line}" for line in problems))
    return files


def stage(tag: str, version: str, build: int) -> tuple[Path, list[Path]]:
    """Fill `release/` and return the notes and the files to attach. Only what this script writes is
    removed first, so anything else kept there survives."""
    downloads = STAGING / "dl"
    notes = STAGING / "notes.md"
    compose = STAGING / "docker-compose.yml"
    if downloads.exists():
        shutil.rmtree(downloads)
    notes.unlink(missing_ok=True)
    compose.unlink(missing_ok=True)
    STAGING.mkdir(exist_ok=True)

    notes.write_text(common.release_notes(common.read("git", "show", f"{tag}:CHANGELOG.md"), version), encoding="utf-8")
    compose.write_text(common.read("git", "show", f"{tag}:docker-compose.yml"), encoding="utf-8")
    print("Downloading the build...")
    if not common.run("gh", "run", "download", str(build), "--pattern", "luma-*", "--dir", str(downloads)):
        raise SystemExit("The download failed.")
    return notes, [*check_downloads(downloads, version), compose]


def main() -> int:
    parser = argparse.ArgumentParser(description="Download and check a built release, then create its draft on GitHub.")
    parser.add_argument("version", help="The version that was tagged, such as 0.3.5.")
    parser.add_argument("--dry-run", action="store_true", help="Download and check, and create nothing on GitHub.")
    args = parser.parse_args()
    common.parse_version(args.version)
    tag = f"v{args.version}"

    build = find_build(tag)
    # Asked before the download, so that a published release or a token without access stops here.
    existing = None if args.dry_run else existing_release(tag)
    if existing and not existing["isDraft"]:
        raise SystemExit(f"{tag} is already published: {existing['url']}")

    notes, files = stage(tag, args.version, build)
    print(f"\n{notes.read_text(encoding='utf-8')}\nChecked and ready to attach:")
    for path in files:
        print(f"  {path.name} ({path.stat().st_size / (1024 * 1024):.1f} MB)")
    if args.dry_run:
        print(f"\nDry run: nothing was created on GitHub. The files are in {STAGING}.")
        return 0

    if existing:
        if not common.confirm(f"\n{tag} already has a draft, {existing['url']}. Delete it and create a new one?"):
            return 1
        if not common.run("gh", "release", "delete", tag, "--yes"):
            return 1
    elif not common.confirm(f"\nCreate the {tag} draft on GitHub?"):
        return 1
    if not common.run(
        "gh", "release", "create", tag, "--verify-tag", "--draft", "--title", f"Luma {args.version}",
        "--notes-file", str(notes), *map(str, files),
    ):
        print("The draft was not completed. Running this again replaces whatever was created.", file=sys.stderr)
        return 1
    print("\nLook the draft over and press Publish release. Then check that the Container image workflow finished.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
