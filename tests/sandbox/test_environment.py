"""Tests for installing dependencies, and for the formatter's round trip."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.helpers import FakeRunner, result

from mender.config import MenderConfig, SandboxConfig
from mender.patch.workspace import WorkspaceError
from mender.sandbox import DockerRunner, Environment
from mender.sandbox.rewrite import capture_rewrites, python_files
from mender.sandbox.runner import CommandResult


def config(setup: str | None) -> MenderConfig:
    """A configuration with a setup command."""
    return MenderConfig(test_command="pytest", sandbox=SandboxConfig(setup_command=setup))


# --- Setup -------------------------------------------------------------------


def test_nothing_is_installed_unless_the_repository_says_how(tmp_path: Path) -> None:
    runner = FakeRunner(lambda command, _: result(command))

    assert Environment(runner, config(None)).prepare(tmp_path) is None
    assert runner.calls == []


def test_a_runner_without_a_network_boundary_installs_directly(tmp_path: Path) -> None:
    runner = FakeRunner(lambda command, _: result(command))

    Environment(runner, config("pip install -r r.txt")).prepare(tmp_path)

    assert runner.calls == ["pip install -r r.txt"]


def test_only_the_setup_container_gets_a_network(tmp_path: Path) -> None:
    runner = DockerRunner(SandboxConfig())
    setup = Environment(runner, config("pip install x")).setup_runner
    assert isinstance(setup, DockerRunner)

    installing = setup._container_args("a", "pip install x", tmp_path, None)
    testing = runner._container_args("b", "pytest", tmp_path, None)

    assert installing[installing.index("--network") + 1] == "bridge"
    assert testing[testing.index("--network") + 1] == "none"
    for limit in ("--cap-drop", "--security-opt", "--memory", "--pids-limit", "--user"):
        assert limit in installing


def test_what_was_installed_is_there_for_the_tests(tmp_path: Path) -> None:
    runner = DockerRunner(SandboxConfig())
    setup = runner.for_setup()

    assert runner.home is not None
    assert setup.home == runner.home
    assert runner.for_setup().home == runner.home, "a second install adds to the first"
    args = runner._container_args("a", "pytest", tmp_path, None)
    assert f"{runner.home.resolve()}:/home/mender" in args
    assert args[-1].splitlines()[-1] == "pytest"


def test_installed_packages_are_deleted_with_the_runner() -> None:
    runner = DockerRunner(SandboxConfig())
    home = runner.for_setup().home
    assert home is not None
    assert home.is_dir()

    del runner

    assert not home.exists()


# --- Borrowing the repository's formatter ------------------------------------


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Two source files and an environment that is none of Mender's business."""
    root = tmp_path / "repo"
    (root / ".venv").mkdir(parents=True)
    for name in ("a.py", "b.py", ".venv/c.py"):
        (root / name).write_text("x=1\n", encoding="utf-8")
    return root


def test_only_the_repositorys_own_python_files_are_listed(repo: Path) -> None:
    (repo / "link.py").symlink_to("/etc/hostname")

    assert python_files(repo) == ["a.py", "b.py"]


def test_what_the_formatter_wrote_is_returned_and_undone(repo: Path) -> None:
    def rewrite(command: str, workspace: Path) -> CommandResult:
        (workspace / "a.py").write_text("x = 1\n", encoding="utf-8")
        return result(command)

    rewritten, outcome = capture_rewrites(FakeRunner(rewrite), "fmt", repo, timeout_seconds=1)

    assert outcome.ok
    assert rewritten == {"a.py": "x = 1\n"}
    assert (repo / "a.py").read_text() == "x=1\n"


def test_a_formatter_that_crashes_leaves_nothing_behind(repo: Path) -> None:
    def crash(_: str, workspace: Path) -> CommandResult:
        (workspace / "a.py").unlink()
        (workspace / "b.py").write_text("half", encoding="utf-8")
        raise RuntimeError("killed")

    with pytest.raises(RuntimeError):
        capture_rewrites(FakeRunner(crash), "fmt", repo, timeout_seconds=1)

    assert (repo / "a.py").read_text() == "x=1\n"
    assert (repo / "b.py").read_text() == "x=1\n"


def test_a_symlink_left_by_the_sandbox_is_never_followed_out(repo: Path, tmp_path: Path) -> None:
    """The command runs repository code, which may answer with a link to a key."""
    secret = tmp_path / "id_rsa"
    secret.write_text("private", encoding="utf-8")

    def swap(command: str, workspace: Path) -> CommandResult:
        (workspace / "a.py").unlink()
        (workspace / "a.py").symlink_to(secret)
        return result(command)

    with pytest.raises(WorkspaceError):
        capture_rewrites(FakeRunner(swap), "fmt", repo, timeout_seconds=1)

    assert secret.read_text() == "private"
