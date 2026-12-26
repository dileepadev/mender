"""Tests for dependency repairs: which version, and when not to choose one.

The installer output is copied from pip 26 and uv 0.9.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mender.classify import classify
from mender.config import PolicyConfig
from mender.diagnose.agent import Diagnosis, DiagnosisRequest
from mender.diagnose.heuristic import HeuristicAgent
from mender.policy.engine import PolicyEngine

NONEXISTENT = """\
ERROR: Could not find a version that satisfies the requirement packaging==24.1.9 \
(from versions: 23.2, 24.0, 24.1, 24.2, 25.0, 26.0rc1)
ERROR: No matching distribution found for packaging==24.1.9
"""
CONFLICT = """\
ERROR: Cannot install -r requirements.txt (line 1) and idna==1.0 because these package \
versions have conflicting dependencies.

The conflict is caused by:
    The user requested idna==1.0
    requests 2.31.0 depends on idna<4 and >=2.5

ERROR: ResolutionImpossible: for help visit https://pip.pypa.io/
"""
UV_NONEXISTENT = """\
error: No solution found when resolving dependencies
  cause: Because there is no version of packaging==24.1.9 and you require packaging==24.1.9, \
we can conclude that your requirements are unsatisfiable.
"""
REMOVED_NAME = (
    "E   ImportError: cannot import name 'Legacy' from 'packaging.version' "
    "(/usr/lib/python3.12/site-packages/packaging/version.py)\n"
)
LOCK = '[[package]]\nname = "packaging"\nversion = "24.0"\n'
MANIFESTS = ["requirements.txt", "pyproject.toml"]


def diagnose(
    root: Path, output: str, *, diff: str = "", allow: list[str] | None = None
) -> Diagnosis:
    """Ask the deterministic agent about some installer output."""
    return HeuristicAgent().diagnose(
        DiagnosisRequest(
            classification=classify(output),
            failing_output=output,
            workspace=root,
            test_command="pytest",
            diff_since_last_green=diff,
            allow_paths=MANIFESTS if allow is None else allow,
        )
    )


def requirements(root: Path, text: str, *, lock: str | None = None) -> Path:
    """Write a requirements file, and a lockfile when one is given."""
    (root / "requirements.txt").write_text(text, encoding="utf-8")
    if lock is not None:
        (root / "uv.lock").write_text(lock, encoding="utf-8")
    return root


# --- A version that does not exist -------------------------------------------


def test_a_pin_on_a_missing_release_moves_to_its_nearest_neighbour(tmp_path: Path) -> None:
    root = requirements(tmp_path, "# tools\nPackaging == 24.1.9  # parsing\nidna==3.7\n")

    diagnosis = diagnose(root, NONEXISTENT)

    assert diagnosis.confidence >= 0.8
    assert diagnosis.edits[0].content == "# tools\nPackaging==24.1  # parsing\nidna==3.7\n"


def test_the_lockfile_decides_when_there_is_one(tmp_path: Path) -> None:
    root = requirements(tmp_path, "packaging==24.1.9\n", lock=LOCK)

    diagnosis = diagnose(root, NONEXISTENT)

    assert diagnosis.edits[0].content == "packaging==24.0\n"
    assert "lockfile records" in diagnosis.notes


def test_uv_lists_no_alternatives_so_only_a_lockfile_can_answer(tmp_path: Path) -> None:
    root = requirements(tmp_path, "packaging==24.1.9\n")
    assert not diagnose(root, UV_NONEXISTENT).has_fix

    requirements(root, "packaging==24.1.9\n", lock=LOCK)
    assert diagnose(root, UV_NONEXISTENT).edits[0].content == "packaging==24.0\n"


def test_pyproject_is_changed_in_place(tmp_path: Path) -> None:
    before = '[project]\nname = "x"\ndependencies = [\n    "packaging==24.1.9",  # why\n]\n'
    (tmp_path / "pyproject.toml").write_text(before, encoding="utf-8")

    diagnosis = diagnose(tmp_path, NONEXISTENT)

    assert diagnosis.edits[0].content == before.replace("24.1.9", "24.1")


@pytest.mark.parametrize(
    ("declared", "versions"),
    [
        ("packaging==24.1.9", "none"),
        ("packaging==24.1.9", "23.2, 25.0"),
        ("packaging==24.1.9", "24.1rc1, 25.0"),
        ("packaging>=99", "23.2, 24.0"),
        ("packaging==24.*", "23.2, 25.0"),
    ],
    ids=["no-such-package", "other-series-only", "prereleases-only", "a-range", "a-wildcard"],
)
def test_a_version_is_never_guessed(tmp_path: Path, declared: str, versions: str) -> None:
    root = requirements(tmp_path, f"{declared}\n")

    diagnosis = diagnose(
        root,
        f"ERROR: Could not find a version that satisfies the requirement {declared} "
        f"(from versions: {versions})\nERROR: No matching distribution found for {declared}\n",
    )

    assert not diagnosis.has_fix


# --- What Mender will not do to a manifest -----------------------------------


def test_a_package_that_is_not_declared_is_never_added(tmp_path: Path) -> None:
    """The name in the log may be one an attacker registered this morning."""
    root = requirements(tmp_path, "idna==3.7\n")

    diagnosis = diagnose(root, NONEXISTENT.replace("packaging", "packagings"))

    assert not diagnosis.has_fix
    assert "not a dependency this repository declares" in diagnosis.root_cause


def test_a_transitive_pin_is_left_to_whoever_wrote_it(tmp_path: Path) -> None:
    root = requirements(tmp_path, "packaging>=24\n")

    assert not diagnose(root, NONEXISTENT).has_fix


def test_a_package_declared_twice_is_left_alone(tmp_path: Path) -> None:
    root = requirements(tmp_path, "packaging==24.1.9\n")
    (root / "requirements-dev.txt").write_text("packaging==24.1.9\n", encoding="utf-8")

    diagnosis = diagnose(root, NONEXISTENT, allow=["*.txt"])

    assert not diagnosis.has_fix
    assert "more than once" in diagnosis.root_cause


def test_a_manifest_the_repository_did_not_open_is_not_edited(tmp_path: Path) -> None:
    root = requirements(tmp_path, "packaging==24.1.9\n")

    diagnosis = diagnose(root, NONEXISTENT, allow=["src/**", "tests/**"])

    assert not diagnosis.has_fix
    assert "outside the paths" in diagnosis.root_cause


def test_every_repair_is_one_policy_accepts(tmp_path: Path) -> None:
    root = requirements(tmp_path, "packaging[extra]==24.1.9; python_version >= '3.12'\n", lock=LOCK)

    patch = diagnose(root, NONEXISTENT).to_patch(root)

    assert patch.files_changed == 1
    assert PolicyEngine(PolicyConfig(allow_paths=MANIFESTS)).evaluate(patch).approved


# --- Conflicts ---------------------------------------------------------------


def test_the_constraint_left_behind_is_the_one_that_moves(tmp_path: Path) -> None:
    root = requirements(tmp_path, "requests==2.31.0\nidna==1.0\n")

    diagnosis = diagnose(root, CONFLICT, diff="-requests==2.0.0\n+requests==2.31.0\n idna==1.0\n")

    assert diagnosis.confidence >= 0.8
    assert diagnosis.edits[0].content == "requests==2.31.0\nidna>=2.5,<4\n"


@pytest.mark.parametrize(
    "diff",
    [
        "",
        "-idna==3.7\n+idna==1.0\n",
        "+requests==2.31.0\n+idna==1.0\n",
        "+requests-mock==1.0\n",
        "+++ requests\n",
    ],
    ids=["no-history", "the-pin-moved", "both-moved", "another-package", "a-diff-header"],
)
def test_a_conflict_the_history_does_not_explain_is_not_acted_on(tmp_path: Path, diff: str) -> None:
    root = requirements(tmp_path, "requests==2.31.0\nidna==1.0\n")

    assert diagnose(root, CONFLICT, diff=diff).confidence < 0.8


def test_a_three_way_conflict_is_a_decision_not_a_repair(tmp_path: Path) -> None:
    root = requirements(tmp_path, "requests==2.31.0\nidna==1.0\n")
    output = CONFLICT.replace(
        "    requests 2.31.0", "    yarl 1.9 depends on idna>=2.0\n    requests 2.31.0"
    )

    assert not diagnose(root, output).has_fix


# --- An update that removed something ----------------------------------------


def test_a_package_that_updated_itself_is_pinned_to_what_worked(tmp_path: Path) -> None:
    root = requirements(tmp_path, "packaging>=20\n", lock=LOCK)

    diagnosis = diagnose(root, REMOVED_NAME)

    assert diagnosis.edits[0].content == "packaging==24.0\n"


def test_a_removed_submodule_is_the_same_failure(tmp_path: Path) -> None:
    root = requirements(tmp_path, "packaging>=20\n", lock=LOCK)

    diagnosis = diagnose(root, "E   ModuleNotFoundError: No module named 'packaging.legacy'\n")

    assert diagnosis.edits[0].content == "packaging==24.0\n"


@pytest.mark.parametrize(
    ("declared", "lock"),
    [("packaging>=20", None), ("packaging==24.0", LOCK), ("idna==3.7", LOCK)],
    ids=["no-lockfile", "already-pinned-there", "not-declared"],
)
def test_without_a_recorded_version_there_is_nothing_to_pin(
    tmp_path: Path, declared: str, lock: str | None
) -> None:
    root = requirements(tmp_path, f"{declared}\n", lock=lock)

    assert not diagnose(root, REMOVED_NAME).has_fix
