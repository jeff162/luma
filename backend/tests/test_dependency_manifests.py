"""The dependency manifests that have to say the same thing.

`pyproject.toml` is what Python packaging reads; `requirements.txt` is what the setup scripts and the
documented `pip install -r` path read, and `requirements-test.txt` and `requirements-dev.txt` likewise
mirror the `test` and `dev` extras.
They had already drifted once before this existed: two runtime dependencies were installed by every
real install while being absent from the packaging metadata.

The failure is quiet, which is why it is worth a test. Nothing malfunctions for the developer whose venv
was built from requirements.txt; it surfaces later, somewhere else, as a package that installs and then
cannot import — the same shape as the version-literal drift `test_app_version.py` guards against.

The comparison itself lives in `scripts/check_dependency_manifests.py`, which the pre-commit hook also
runs against the staged files, so the hook and this test cannot disagree about what "in sync" means.
"""

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

spec = importlib.util.spec_from_file_location(
    "check_dependency_manifests_under_test", REPO_ROOT / "scripts" / "check_dependency_manifests.py"
)
manifests = importlib.util.module_from_spec(spec)
spec.loader.exec_module(manifests)


def test_requirements_files_mirror_pyproject():
    assert manifests.mismatches(manifests.read_working_tree) == []


def test_a_one_sided_pin_is_reported_from_the_side_that_has_it():
    files = {
        "backend/pyproject.toml": (
            '[project]\ndependencies = ["fastapi==1.0"]\n'
            '[project.optional-dependencies]\ntest = ["pytest==9.0"]\ndev = ["ruff==1.0"]\n'
        ),
        "backend/requirements.txt": "fastapi==1.0\n# a comment\nextra-pkg==2.0\n",
        "backend/requirements-test.txt": "pytest==9.1\n",
        "backend/requirements-dev.txt": "ruff==1.0\n",
    }
    problems = manifests.mismatches(files.__getitem__)
    assert problems == [
        "  backend/requirements.txt: extra-pkg==2.0  (not in backend/pyproject.toml)",
        "  backend/requirements-test.txt: pytest==9.1  (not in backend/pyproject.toml)",
        "  backend/pyproject.toml: pytest==9.0  (not in backend/requirements-test.txt)",
    ]
