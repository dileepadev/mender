"""Tests for finding out what failed in a run."""

from __future__ import annotations

from typing import Any

import pytest
from tests.helpers import FakeGitHub

from mender.classify import FailureClass
from mender.github import (
    GitHubError,
    fetch_failed_jobs,
    fetch_run,
    last_green_commit,
    select_job,
)
from mender.github.runs import find_failed_run
from mender.models import FailedRun

COMMIT, GREEN = "a" * 40, "b" * 40
RUN: dict[str, Any] = {
    "id": 9,
    "name": "CI",
    "status": "completed",
    "conclusion": "failure",
    "head_sha": COMMIT,
    "head_branch": "feat/x y",
    "html_url": "https://github.com/owner/repo/actions/runs/9",
    "workflow_id": 3,
    "created_at": "2026-01-01T10:00:00Z",
    "head_repository": {"full_name": "owner/repo"},
}
LINT = "src/a.py:1:8: F401 [*] `os` imported but unused\n"
ASSERTION = "E   AssertionError\nFAILED tests/test_a.py::test_a\n"


def failed_run(**overrides: Any) -> FailedRun:
    """A run as the webhook would have described it."""
    fields: dict[str, Any] = {
        "repository": "owner/repo",
        "commit": COMMIT,
        "run_id": 9,
        "workflow_id": 3,
        "branch": "feat/x y",
    }
    return FailedRun(**{**fields, **overrides})


def job(identifier: int, conclusion: str = "failure") -> dict[str, Any]:
    """One entry of a run's job list."""
    return {"id": identifier, "name": f"job {identifier}", "conclusion": conclusion, "steps": []}


def test_a_run_is_described_without_a_webhook() -> None:
    run = fetch_run(FakeGitHub({"actions/runs/9": RUN}), "owner/repo", 9)

    assert (run.commit, run.run_id, run.workflow_id) == (COMMIT, 9, 3)
    assert not run.is_from_fork


@pytest.mark.parametrize(
    ("change", "message"),
    [({"status": "in_progress"}, "has not finished"), ({"conclusion": "success"}, "did not fail")],
)
def test_a_run_that_is_not_red_is_refused(change: dict[str, str], message: str) -> None:
    with pytest.raises(GitHubError, match=message):
        fetch_run(FakeGitHub({"actions/runs/9": {**RUN, **change}}), "owner/repo", 9)


def test_a_response_of_the_wrong_shape_is_an_error() -> None:
    with pytest.raises(GitHubError, match="unexpected shape"):
        fetch_run(FakeGitHub({"actions/runs/9": ["surprise"]}), "owner/repo", 9)


def test_an_event_without_a_run_identifier_is_looked_up() -> None:
    client = FakeGitHub({f"actions/runs?head_sha={COMMIT}": {"workflow_runs": [RUN]}})

    assert find_failed_run(client, failed_run(run_id=None)).run_id == 9


def test_a_commit_with_no_failed_run_is_an_error() -> None:
    client = FakeGitHub({"actions/runs?": {"workflow_runs": []}})

    with pytest.raises(GitHubError, match="No failed GitHub Actions run"):
        find_failed_run(client, failed_run(run_id=None))


def test_only_the_jobs_that_failed_are_read() -> None:
    client = FakeGitHub(
        {
            "actions/runs/9/jobs": {"jobs": [job(1), job(2, "cancelled"), job(3, "success")]},
            "actions/jobs/1/logs": LINT,
        }
    )

    jobs = fetch_failed_jobs(client, failed_run())

    assert [found.name for found in jobs] == ["job 1"]
    assert jobs[0].classification.failure_class is FailureClass.LINT


def test_one_expired_log_does_not_hide_the_others() -> None:
    client = FakeGitHub(
        {"actions/runs/9/jobs": {"jobs": [job(1), job(2)]}, "actions/jobs/2/logs": LINT}
    )

    assert [found.name for found in fetch_failed_jobs(client, failed_run())] == ["job 2"]


def test_no_readable_log_is_an_error_and_not_an_unknown_failure() -> None:
    client = FakeGitHub({"actions/runs/9/jobs": {"jobs": [job(1)]}})

    with pytest.raises(GitHubError, match="No failed job has a readable log"):
        fetch_failed_jobs(client, failed_run())


def test_the_failure_mender_can_repair_goes_first() -> None:
    client = FakeGitHub(
        {
            "actions/runs/9/jobs": {"jobs": [job(1), job(2), job(3)]},
            "actions/jobs/1/logs": "something odd\n",
            "actions/jobs/2/logs": ASSERTION,
            "actions/jobs/3/logs": LINT,
        }
    )

    assert select_job(fetch_failed_jobs(client, failed_run())).name == "job 3"


def test_a_run_with_no_failed_job_is_an_error() -> None:
    with pytest.raises(GitHubError, match="no failed job"):
        select_job([])


# --- The last commit that passed ---------------------------------------------


def test_the_branch_is_asked_before_the_rest_of_the_repository() -> None:
    client = FakeGitHub(
        {
            "actions/runs/9": RUN,
            "actions/workflows/3/runs?": {"workflow_runs": [{"head_sha": GREEN}]},
        }
    )

    assert last_green_commit(client, failed_run()) == GREEN
    assert len(client.requests) == 2
    assert client.requests[1].endswith("&branch=feat%2Fx%20y")


def test_a_run_that_passed_since_is_not_the_last_green_one() -> None:
    """It has the fix in it, and the diff would read backwards."""
    client = FakeGitHub({"actions/runs/9": RUN, "actions/workflows/3/runs?": {"workflow_runs": []}})

    last_green_commit(client, failed_run())

    assert all("created=%3C2026-01-01T10%3A00%3A00Z" in path for path in client.requests[1:])


def test_a_branch_that_was_never_green_started_from_one_that_was() -> None:
    client = FakeGitHub(
        {
            "actions/workflows/3/runs?": {"workflow_runs": [{"head_sha": GREEN}]},
            "actions/workflows/3/runs?status=success&per_page=1&branch": {"workflow_runs": []},
        }
    )

    assert last_green_commit(client, failed_run(run_id=None)) == GREEN


def test_an_unknown_last_green_commit_is_not_an_error() -> None:
    assert last_green_commit(FakeGitHub(), failed_run()) is None
    assert last_green_commit(FakeGitHub(), failed_run(workflow_id=None)) is None
