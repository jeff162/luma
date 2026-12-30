"""The release scripts, whose real run is a push and a public page and so cannot be rehearsed.

Every command they run is replaced here. What is held is that stopping leaves the tree as it was, that a
failure after the commit says how to finish, and that only a complete, matching set of files is attached.
"""

import hashlib
import importlib.util
import sys
from datetime import date
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


common = _load("release_common")
start_release = _load("start_release")
stage_release = _load("stage_release")

CHANGELOG = """# Changelog

## [Unreleased]

### Added

- **Widgets** wrap onto
  a second line.
  - A nested entry
    that wraps too.
- Gadgets.

## [0.1.0] - 2026-01-01

- First.

[Unreleased]: https://example.com/app/compare/v0.1.0...HEAD
[0.1.0]: https://example.com/app/releases/tag/v0.1.0
"""


def test_naming_a_release_dates_its_entries_and_moves_the_links():
    named = common.name_release(CHANGELOG, "0.2.0", date(2026, 2, 3))

    assert "## [Unreleased]\n\n## [0.2.0] - 2026-02-03\n\n### Added\n" in named
    assert named.endswith(
        "[Unreleased]: https://example.com/app/compare/v0.2.0...HEAD\n"
        "[0.2.0]: https://example.com/app/compare/v0.1.0...v0.2.0\n"
        "[0.1.0]: https://example.com/app/releases/tag/v0.1.0\n"
    )
    assert common.section(named, "0.2.0") == common.section(CHANGELOG, "Unreleased")
    with pytest.raises(SystemExit, match="empty"):
        common.name_release(named, "0.3.0", date(2026, 2, 4))


def test_the_notes_put_each_entry_on_one_line():
    named = common.name_release(CHANGELOG, "0.2.0", date(2026, 2, 3))

    assert common.release_notes(named, "0.2.0") == (
        "### Added\n\n- **Widgets** wrap onto a second line.\n  - A nested entry that wraps too.\n- Gadgets.\n"
    )
    assert common.release_notes(named, "0.1.0") == "- First.\n"


def test_the_cryptography_review_falls_due_after_a_year():
    text = "Intro.\n\nLast reviewed 2026-01-10, when it changed.\n"

    assert start_release.crypto_review_due(text, date(2027, 1, 10)) is None
    assert start_release.crypto_review_due(text, date(2027, 1, 11)) == "2026-01-10"
    # The real file has to keep the sentence this reads.
    start_release.crypto_review_due(start_release.RELEASING.read_text(encoding="utf-8"), date.today())


@pytest.fixture
def release_tree(tmp_path, monkeypatch):
    """A changelog and one version file to edit, with every command recorded instead of run."""
    changelog = tmp_path / "CHANGELOG.md"
    manifest = tmp_path / "manifest"
    changelog.write_text(CHANGELOG, encoding="utf-8")
    manifest.write_text("0.1.0")
    commands = []
    failing = set()

    def run(*command, **_):
        commands.append(command)
        return command[1] not in failing

    monkeypatch.setattr(start_release, "ROOT", tmp_path)
    monkeypatch.setattr(start_release, "CHANGELOG", changelog)
    monkeypatch.setattr(start_release, "EDITED", [changelog, manifest])
    monkeypatch.setattr(start_release.version_sources, "set_version", manifest.write_text)
    monkeypatch.setattr(start_release.common, "run", run)
    monkeypatch.setattr(start_release.common, "confirm", lambda _question: True)

    def unchanged():
        return changelog.read_text(encoding="utf-8") == CHANGELOG and manifest.read_text() == "0.1.0"

    return commands, failing, unchanged


@pytest.mark.parametrize("reason", ["dry run", "answered no", "commit refused"])
def test_stopping_before_the_commit_puts_every_file_back(release_tree, monkeypatch, reason):
    commands, failing, unchanged = release_tree
    if reason == "answered no":
        monkeypatch.setattr(start_release.common, "confirm", lambda _question: False)
    if reason == "commit refused":
        failing.add("commit")

    assert not start_release.commit_release("0.2.0", dry_run=reason == "dry run")
    assert unchanged()
    assert any("commit" in command for command in commands) == (reason == "commit refused")


def test_an_interrupted_question_puts_every_file_back(release_tree, monkeypatch):
    _, _, unchanged = release_tree

    def interrupt(_question):
        raise KeyboardInterrupt

    monkeypatch.setattr(start_release.common, "confirm", interrupt)
    with pytest.raises(KeyboardInterrupt):
        start_release.commit_release("0.2.0", dry_run=False)
    assert unchanged()


def test_a_failed_push_prints_what_is_left_to_run(release_tree, capsys):
    commands, failing, unchanged = release_tree
    failing.add("push")

    assert start_release.commit_release("0.2.0", dry_run=False)
    assert not unchanged()
    assert not start_release.push_release("0.2.0")
    message = capsys.readouterr().err
    assert "git push --atomic origin main v0.2.0" in message
    assert "git tag v0.2.0" not in message


@pytest.fixture
def downloads(tmp_path):
    for slug in stage_release.PUBLISHED + stage_release.UNPUBLISHED:
        folder = tmp_path / f"luma-{slug}"
        folder.mkdir()
        archive = folder / f"luma-0.2.0-{slug}.zip"
        archive.write_bytes(slug.encode())
        digest = hashlib.sha256(slug.encode()).hexdigest()
        (folder / f"{archive.name}.sha256").write_text(f"{digest}  {archive.name}\n")
    return tmp_path


def test_every_published_platform_is_attached_with_its_checksum(downloads):
    names = [path.name for path in stage_release.check_downloads(downloads, "0.2.0")]

    assert names == [
        name for slug in stage_release.PUBLISHED
        for name in (f"luma-0.2.0-{slug}.zip", f"luma-0.2.0-{slug}.zip.sha256")
    ]


def test_an_incomplete_or_altered_set_is_refused_whole(downloads):
    (downloads / "luma-linux-x64" / "luma-0.2.0-linux-x64.zip").write_bytes(b"altered")
    (downloads / "luma-linux-arm64" / "luma-0.2.0-linux-arm64.zip.sha256").unlink()
    (downloads / "luma-windows-x64").rename(downloads / "luma-windows-arm64")

    with pytest.raises(SystemExit) as refused:
        stage_release.check_downloads(downloads, "0.2.0")
    message = str(refused.value)
    assert "linux-x64.zip does not match its checksum" in message
    assert "luma-linux-arm64 should hold one 0.2.0 archive" in message
    assert "luma-windows-x64 is missing" in message
    assert "luma-windows-arm64 is not a platform" in message


def test_files_from_another_version_are_refused(downloads):
    with pytest.raises(SystemExit, match="should hold one 0.3.0 archive"):
        stage_release.check_downloads(downloads, "0.3.0")


def test_a_build_of_another_commit_is_refused(monkeypatch):
    run = '[{"databaseId": 7, "headSha": "%s", "status": "completed", "conclusion": "success", "url": "u"}]'

    def answer(sha):
        monkeypatch.setattr(
            stage_release.common, "read", lambda *command: "aaaa1111\n" if command[0] == "git" else run % sha
        )

    answer("aaaa1111")
    assert stage_release.find_build("v0.2.0") == 7
    answer("bbbb2222")
    with pytest.raises(SystemExit, match="newest build is of bbbb2222"):
        stage_release.find_build("v0.2.0")
