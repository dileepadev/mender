"""Tests for the Mender command-line interface."""

from __future__ import annotations

import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from tests.helpers import FakeGitHub
from typer.testing import CliRunner

from mender import __version__, cli
from mender.cli import app
from mender.evals import load_case
from mender.github import InstallationTokens
from mender.models import FailedRun
from mender.watch.queue import Queue

runner = CliRunner()
CORPUS = Path(__file__).resolve().parents[1] / "evals" / "corpus"


@pytest.fixture
def rename_case(tmp_path: Path) -> tuple[Path, Path]:
    """A copy of the incomplete-rename fixture, and its log file."""
    workspace = tmp_path / "repo"
    shutil.copytree(CORPUS / "incomplete-rename" / "repo", workspace)
    return workspace, CORPUS / "incomplete-rename" / "logs.txt"


# --- Being stopped -----------------------------------------------------------


def test_a_command_told_to_stop_leaves_through_its_teardown(tmp_path: Path) -> None:
    """Killed outright, it would leave its container running with nobody to stop it."""
    started = tmp_path / "started"
    (tmp_path / "slow.py").write_text(
        f"import pathlib, time\npathlib.Path({str(started)!r}).touch()\ntime.sleep(60)\n",
        encoding="utf-8",
    )
    (tmp_path / "mender.yaml").write_text(
        f"version: 1\ntest_command: {sys.executable} slow.py\n", encoding="utf-8"
    )
    logs = tmp_path / "logs.txt"
    logs.write_text("E   ImportError: cannot import name 'a' from 'b'\n", encoding="utf-8")
    process = subprocess.Popen(
        [
            *(sys.executable, "-m", "mender", "reproduce", str(logs), "--runner", "local"),
            *("--workspace", str(tmp_path), "--config", str(tmp_path / "mender.yaml")),
        ]
    )
    try:
        deadline = time.monotonic() + 30
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.exists()
        process.terminate()

        # A process that SIGTERM killed outright would report -SIGTERM instead.
        assert process.wait(timeout=30) == 128 + signal.SIGTERM
    finally:
        process.kill()


# --- version and validate -----------------------------------------------------


def test_version_reports_the_package_version() -> None:
    result = runner.invoke(app, ["version"])

    assert result.exit_code == 0
    assert __version__ in result.output


def test_no_arguments_shows_help() -> None:
    result = runner.invoke(app, [])

    assert result.exit_code != 0
    assert "Usage" in result.output


def test_validate_accepts_a_valid_config(tmp_path: Path) -> None:
    config = tmp_path / "mender.yaml"
    config.write_text("test_command: pytest\n", encoding="utf-8")

    result = runner.invoke(app, ["validate", "--config", str(config)])

    assert result.exit_code == 0
    assert "is valid" in result.output


def test_validate_rejects_an_invalid_config(tmp_path: Path) -> None:
    config = tmp_path / "mender.yaml"
    config.write_text("test_command: pytest\nbogus_key: 1\n", encoding="utf-8")

    result = runner.invoke(app, ["validate", "--config", str(config)])

    assert result.exit_code == 1


def test_validate_reports_a_missing_config(tmp_path: Path) -> None:
    result = runner.invoke(app, ["validate", "--config", str(tmp_path / "absent.yaml")])

    assert result.exit_code == 1


def test_repository_own_config_is_valid() -> None:
    repo_config = Path(__file__).resolve().parent.parent / "mender.yaml"

    result = runner.invoke(app, ["validate", "--config", str(repo_config)])

    assert result.exit_code == 0, result.output


# --- classify -----------------------------------------------------------------


def test_classify_explains_what_it_found(rename_case: tuple[Path, Path]) -> None:
    workspace, logs = rename_case

    result = runner.invoke(app, ["classify", str(logs), "--config", str(workspace / "mender.yaml")])

    assert result.exit_code == 0
    assert "import_error" in result.output
    assert "import-name-missing" in result.output


def test_classify_says_which_command_would_run(rename_case: tuple[Path, Path]) -> None:
    workspace, logs = rename_case

    result = runner.invoke(app, ["classify", str(logs), "--config", str(workspace / "mender.yaml")])

    assert "python -m pytest -q" in result.output


def test_classify_warns_when_confidence_is_below_the_threshold(tmp_path: Path) -> None:
    config = tmp_path / "mender.yaml"
    config.write_text(
        "test_command: pytest\ndiagnose:\n  confidence_threshold: 0.99\n", encoding="utf-8"
    )
    logs = tmp_path / "logs.txt"
    logs.write_text("E   AssertionError\n", encoding="utf-8")

    result = runner.invoke(app, ["classify", str(logs), "--config", str(config)])

    assert "Mender would stop here" in result.output


def test_classify_reports_an_unreadable_log(tmp_path: Path) -> None:
    config = tmp_path / "mender.yaml"
    config.write_text("test_command: pytest\n", encoding="utf-8")

    result = runner.invoke(app, ["classify", str(tmp_path / "absent.txt"), "--config", str(config)])

    assert result.exit_code == 1
    assert "Could not read" in result.output


# --- reproduce ----------------------------------------------------------------


def test_reproduce_confirms_a_real_failure(rename_case: tuple[Path, Path]) -> None:
    workspace, logs = rename_case

    result = runner.invoke(
        app,
        [
            "reproduce",
            str(logs),
            "--workspace",
            str(workspace),
            "--config",
            str(workspace / "mender.yaml"),
            "--runner",
            "local",
        ],
    )

    assert result.exit_code == 0
    assert "Reproduced" in result.output


def test_reproduce_exits_non_zero_when_the_failure_will_not_happen_again(
    rename_case: tuple[Path, Path],
) -> None:
    workspace, logs = rename_case
    (workspace / "app" / "checkout.py").write_text(
        "from app.utils import format_currency\n\n\ndef checkout(total):\n"
        "    return format_currency(total)\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "reproduce",
            str(logs),
            "--workspace",
            str(workspace),
            "--config",
            str(workspace / "mender.yaml"),
            "--runner",
            "local",
        ],
    )

    assert result.exit_code == 2
    assert "Did not reproduce" in result.output


def test_the_local_runner_warns_about_what_it_gives_up(rename_case: tuple[Path, Path]) -> None:
    workspace, logs = rename_case

    result = runner.invoke(
        app,
        [
            "reproduce",
            str(logs),
            "--workspace",
            str(workspace),
            "--config",
            str(workspace / "mender.yaml"),
            "--runner",
            "local",
        ],
    )

    assert "no container, no network isolation" in result.output


# --- repair -------------------------------------------------------------------


def test_repair_runs_the_whole_loop_and_writes_the_evidence(
    rename_case: tuple[Path, Path], tmp_path: Path
) -> None:
    workspace, logs = rename_case
    output = tmp_path / "out"

    result = runner.invoke(
        app,
        [
            "repair",
            str(logs),
            "--workspace",
            str(workspace),
            "--config",
            str(workspace / "mender.yaml"),
            "--runner",
            "local",
            "--commit",
            "a1b2c3d",
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "shipped at ship" in result.output
    assert (output / "pull-request-a1b2c3d.md").is_file()


def test_repair_reports_an_abstention_without_failing(
    rename_case: tuple[Path, Path], tmp_path: Path
) -> None:
    workspace, _ = rename_case
    assertion_logs = tmp_path / "assertion.txt"
    assertion_logs.write_text("E   AssertionError\n", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "repair",
            str(assertion_logs),
            "--workspace",
            str(workspace),
            "--config",
            str(workspace / "mender.yaml"),
            "--runner",
            "local",
            "--output",
            str(tmp_path / "out"),
        ],
    )

    assert result.exit_code == 0
    assert "reported at classify" in result.output


# --- eval ---------------------------------------------------------------------


def test_eval_runs_the_corpus_and_publishes_the_numbers() -> None:
    result = runner.invoke(app, ["eval", "--corpus", str(CORPUS)])

    assert result.exit_code == 0, result.output
    assert "false-fix rate   0%" in result.output
    assert "abstention rate" in result.output


def test_eval_reports_a_missing_corpus(tmp_path: Path) -> None:
    result = runner.invoke(app, ["eval", "--corpus", str(tmp_path / "absent")])

    assert result.exit_code == 1
    assert "No corpus" in result.output


def test_eval_writes_the_results_it_is_asked_to_publish(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    shutil.copytree(CORPUS / "unknown-signature", corpus / "unknown-signature")

    result = runner.invoke(
        app, ["eval", "--corpus", str(corpus), "--report", str(tmp_path / "results.md")]
    )

    assert result.exit_code == 0, result.output
    written = (tmp_path / "results.md").read_text()
    assert "| **False-fix rate** | **0%** |" in written
    assert "`unknown-signature`" in written


# --- run and work -------------------------------------------------------------

RUN_URL = "https://github.com/owner/repo/actions/runs/9"


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """GitHub as a repository that has not opted in, and no Docker needed."""
    client = FakeGitHub(
        {
            "actions/runs/9": {
                "id": 9,
                "status": "completed",
                "conclusion": "failure",
                "head_sha": "a" * 40,
                "head_repository": {"full_name": "owner/repo"},
            }
        }
    )
    monkeypatch.setattr(cli, "_build_client", lambda: client)
    monkeypatch.setattr(cli, "available", lambda: True)
    return client


def test_a_repository_that_did_not_opt_in_is_left_alone(offline: FakeGitHub) -> None:
    result = runner.invoke(app, ["run", RUN_URL])

    assert result.exit_code == 0
    assert "has not opted in" in result.output


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/owner/repo",
        "https://evil.example/owner/repo/actions/runs/9",
        "https://github.com.evil.example/owner/repo/actions/runs/9",
        "https://github.com/owner/repo/actions/runs/latest",
        "9",
    ],
)
def test_only_a_run_on_github_is_accepted(offline: FakeGitHub, url: str) -> None:
    result = runner.invoke(app, ["run", url])

    assert result.exit_code == 1
    assert "is not a GitHub Actions run" in result.output
    assert offline.requests == []


def test_a_url_copied_from_a_job_page_works(offline: FakeGitHub) -> None:
    result = runner.invoke(app, ["run", f"{RUN_URL}/job/5?pr=1"])

    assert "has not opted in" in result.output


def test_a_borrowed_configuration_can_never_publish(offline: FakeGitHub, tmp_path: Path) -> None:
    """The repository's own file is how it opts in. Nobody else's will do."""
    config = tmp_path / "mender.yaml"
    config.write_text("test_command: pytest\n", encoding="utf-8")

    result = runner.invoke(app, ["run", RUN_URL, "--config", str(config), "--publish", "github"])

    assert result.exit_code == 1
    assert "how it opts in" in result.output
    assert offline.requests == []


@pytest.mark.parametrize("command", [["run", RUN_URL], ["work", "--once"]])
def test_fetched_code_never_falls_back_to_running_unsandboxed(
    offline: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: list[str]
) -> None:
    monkeypatch.setattr(cli, "available", lambda: False)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, command)

    assert result.exit_code == 1
    assert "No Docker daemon found" in result.output
    assert offline.requests == []


def test_a_github_failure_is_an_error(offline: FakeGitHub) -> None:
    offline.responses.clear()

    result = runner.invoke(app, ["run", RUN_URL])

    assert result.exit_code == 1
    assert "HTTP 404" in result.output


def test_work_empties_the_queue_and_says_what_it_did(offline: FakeGitHub, tmp_path: Path) -> None:
    queue = Queue(tmp_path / "inbox")
    queue.add(FailedRun(repository="owner/repo", commit="a" * 40, run_id=9))

    result = runner.invoke(app, ["work", "--once", "--inbox", str(queue.root)])

    assert result.exit_code == 0, result.output
    assert "skipped" in result.output
    assert "Processed 1 run(s)." in result.output
    assert len(list(queue.done.iterdir())) == 1


def test_a_second_worker_is_refused(offline: FakeGitHub, tmp_path: Path) -> None:
    queue = Queue(tmp_path / "inbox")

    with queue.worker():
        result = runner.invoke(app, ["work", "--once", "--inbox", str(queue.root)])

    assert result.exit_code == 1
    assert "Another worker" in result.output


# --- Credentials --------------------------------------------------------------


def test_half_of_an_app_s_credentials_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENDER_APP_ID", "1")
    monkeypatch.delenv("MENDER_APP_PRIVATE_KEY_FILE", raising=False)

    result = runner.invoke(app, ["run", RUN_URL])

    assert result.exit_code == 1
    assert "or neither" in result.output


def test_both_halves_authenticate_as_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENDER_APP_ID", "1")
    monkeypatch.setenv("MENDER_APP_PRIVATE_KEY_FILE", "/key.pem")

    assert isinstance(cli._build_client().tokens, InstallationTokens)


def test_tracing_without_credentials_stops_before_any_work(
    offline: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)

    result = runner.invoke(app, ["run", RUN_URL, "--trace", "langfuse"])

    assert result.exit_code == 1
    assert "LANGFUSE_PUBLIC_KEY" in result.output
    assert offline.requests == []


# --- capture ------------------------------------------------------------------


def test_a_real_run_becomes_a_case(offline: FakeGitHub, tmp_path: Path) -> None:
    token = "ghp_" + "a1B2" * 9
    offline.responses |= {
        "actions/runs/9/jobs": {
            "jobs": [{"id": 5, "name": "test", "conclusion": "failure", "steps": []}]
        },
        "actions/jobs/5/logs": f"E   AssertionError\ntoken {token}\n",
        "commits/": {"files": [{"filename": "src/a.py"}]},
    }
    config = tmp_path / "mender.yaml"
    config.write_text("test_command: pytest\n", encoding="utf-8")
    command = ["capture", RUN_URL, "--name", "real", "--expect", "reported"]
    command += ["--config", str(config), "--fix", "b" * 40, "--into", str(tmp_path / "cases")]

    result = runner.invoke(app, command)

    assert result.exit_code == 0, result.output
    case = load_case(tmp_path / "cases" / "real")
    assert case.source is not None
    assert (case.source.commit, case.source.fix_files) == ("a" * 40, ["src/a.py"])
    assert token not in case.logs
    assert "[REDACTED]" in case.logs

    again = runner.invoke(app, command)
    assert again.exit_code == 1
    assert "already exists" in again.output


@pytest.mark.parametrize("name", ["../escape", "a/b", ".hidden", "/abs"])
def test_a_case_is_only_ever_written_into_the_corpus(
    offline: FakeGitHub, tmp_path: Path, name: str
) -> None:
    config = tmp_path / "mender.yaml"
    config.write_text("test_command: pytest\n", encoding="utf-8")
    command = ["capture", RUN_URL, "--name", name, "--expect", "reported"]

    result = runner.invoke(
        app, [*command, "--config", str(config), "--into", str(tmp_path / "cases")]
    )

    assert result.exit_code == 1
    assert "not a usable directory name" in result.output
