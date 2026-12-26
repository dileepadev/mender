"""Finding out what actually failed in a GitHub Actions run."""

from __future__ import annotations

from typing import Any, NamedTuple
from urllib.parse import quote, urlencode

from mender.classify import Classification, Support, classify
from mender.github.client import GitHubClient, GitHubError
from mender.github.logs import StepWindow, clean_log, parse_time, select_steps
from mender.models import FailedRun

FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
MAX_JOBS_READ = 10

_SUPPORT_ORDER = (Support.TARGET, Support.LATER, Support.REPORT_ONLY, Support.UNSUPPORTED)


class FailedJob(NamedTuple):
    """One red job, its log, and what the classifier made of it."""

    name: str
    logs: str
    classification: Classification


def fetch_run(client: GitHubClient, repository: str, run_id: int) -> FailedRun:
    """Describe a run GitHub already knows about, without a webhook.

    Args:
        client: The GitHub client.
        repository: The repository, as ``owner/name``.
        run_id: The workflow run's identifier.

    Returns:
        The run, without its logs.

    Raises:
        GitHubError: If the run does not exist, has not finished, or passed.
    """
    data = _mapping(client.json(repository, f"actions/runs/{int(run_id)}"))
    if data.get("status") != "completed":
        raise GitHubError(f"Run {run_id} has not finished (status {data.get('status')!r}).")
    if data.get("conclusion") not in FAILED_CONCLUSIONS:
        raise GitHubError(f"Run {run_id} did not fail (conclusion {data.get('conclusion')!r}).")
    return _run_from(repository, data)


def find_failed_run(client: GitHubClient, run: FailedRun) -> FailedRun:
    """Fill in the run identifier a ``check_suite`` event does not carry.

    Raises:
        GitHubError: If no failed run exists for the commit.
    """
    if run.run_id is not None:
        return run
    query = urlencode({"head_sha": run.commit, "status": "failure", "per_page": 1})
    runs = _mapping(client.json(run.repository, f"actions/runs?{query}")).get("workflow_runs")
    if not isinstance(runs, list) or not runs:
        raise GitHubError(f"No failed GitHub Actions run exists for {run.short_commit}.")
    return _run_from(run.repository, _mapping(runs[0]))


def fetch_failed_jobs(client: GitHubClient, run: FailedRun) -> list[FailedJob]:
    """Fetch and classify the log of every job that failed in a run.

    Args:
        client: The GitHub client.
        run: The run, which must have an identifier.

    Returns:
        The failed jobs in the order GitHub lists them. A job cancelled because
        another one failed is not one of them.

    Raises:
        GitHubError: If the jobs could not be listed.
    """
    if run.run_id is None:
        raise GitHubError("Logs can only be fetched for a run with an identifier.")
    listing = _mapping(
        client.json(run.repository, f"actions/runs/{run.run_id}/jobs?filter=latest&per_page=100")
    )
    jobs = [
        job
        for job in listing.get("jobs", [])
        if isinstance(job, dict) and job.get("conclusion") in FAILED_CONCLUSIONS
    ]
    fetched: list[FailedJob] = []
    unreadable: list[str] = []
    for job in jobs[:MAX_JOBS_READ]:
        try:
            raw = client.text(run.repository, f"actions/jobs/{int(job['id'])}/logs")
        except GitHubError as exc:
            # Logs expire, and a job that never started has none. The others may
            # still say what went wrong.
            unreadable.append(str(exc))
            continue
        logs = clean_log(select_steps(raw, _failed_steps(job)))
        fetched.append(FailedJob(str(job.get("name") or "unknown"), logs, classify(logs)))
    if unreadable and not fetched:
        raise GitHubError(f"No failed job has a readable log. {unreadable[0]}")
    return fetched


def select_job(jobs: list[FailedJob]) -> FailedJob:
    """Choose which of a run's failures to work on.

    One run becomes one repair. The most tractable failure goes first: a class
    Mender repairs beats one it only reports, and a clear signature beats a
    muddled one.

    Raises:
        GitHubError: If there are no jobs to choose from.
    """
    if not jobs:
        raise GitHubError("The run failed, but GitHub lists no failed job in it.")
    return min(
        jobs,
        key=lambda job: (
            _SUPPORT_ORDER.index(job.classification.support),
            -job.classification.confidence,
        ),
    )


def last_green_commit(client: GitHubClient, run: FailedRun) -> str | None:
    """Find the last commit this workflow passed on before a run failed.

    Before is the important word. A queue can be hours behind, and a run that
    passed since then has the fix in it, which would make the diff read backwards.

    Looks on the run's own branch, then across every branch, since a feature
    branch that has never been green still started from one that was. Returns
    ``None`` rather than failing: the diff it enables is a help, not a
    requirement.
    """
    if run.workflow_id is None:
        return None
    query: dict[str, str | int] = {"status": "success", "per_page": 1}
    try:
        if run.run_id is not None:
            failed = _mapping(client.json(run.repository, f"actions/runs/{run.run_id}"))
            query["created"] = f"<{failed['created_at']}"
    except (GitHubError, KeyError):
        return None
    for search in ([{**query, "branch": run.branch}] if run.branch else []) + [query]:
        path = f"actions/workflows/{run.workflow_id}/runs?{urlencode(search, quote_via=quote)}"
        try:
            runs = _mapping(client.json(run.repository, path)).get("workflow_runs")
        except GitHubError:
            return None
        if isinstance(runs, list) and runs:
            commit = _mapping(runs[0]).get("head_sha")
            if isinstance(commit, str) and commit != run.commit:
                return commit
    return None


def _run_from(repository: str, data: dict[str, Any]) -> FailedRun:
    """Build a run record from GitHub's description of it."""
    head = data.get("head_repository")
    return FailedRun(
        repository=repository,
        commit=str(data["head_sha"]),
        job=str(data.get("name") or "unknown"),
        branch=data.get("head_branch"),
        run_url=data.get("html_url"),
        run_id=int(data["id"]),
        workflow_id=data.get("workflow_id"),
        head_repository=head.get("full_name") if isinstance(head, dict) else None,
    )


def _failed_steps(job: dict[str, Any]) -> list[StepWindow]:
    """Collect when each failed step of a job ran."""
    return [
        StepWindow(
            str(step.get("name", "")),
            parse_time(step["started_at"]),
            parse_time(step["completed_at"]),
        )
        for step in job.get("steps") or []
        if step.get("conclusion") in FAILED_CONCLUSIONS
        and step.get("started_at")
        and step.get("completed_at")
    ]


def _mapping(value: Any) -> dict[str, Any]:  # noqa: ANN401 - decoded JSON
    """Require a JSON object."""
    if not isinstance(value, dict):
        raise GitHubError("GitHub sent a response of an unexpected shape.")
    return value
