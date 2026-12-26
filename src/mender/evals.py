"""The eval harness: measuring Mender against failures with known answers.

A repair rate quoted without a corpus is an anecdote. Every case here is a small
repository broken in one specific way, with the outcome Mender *should* reach
recorded alongside it — including the cases where the right answer is to decline.

Two numbers matter more than the rest. The **false-fix rate** counts cases where
Mender shipped a pull request for a failure it was supposed to decline; it is
published deliberately, because it is what makes the other numbers believable.
The **abstention rate** counts the declines, and a high one is healthy.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import NamedTuple

import yaml
from pydantic import BaseModel, ConfigDict, Field

from mender.classify import FailureClass, classify
from mender.config import CONFIG_FILENAME, ConfigError, MenderConfig, load_config
from mender.diagnose.agent import DiagnosisAgent
from mender.diagnose.heuristic import HeuristicAgent
from mender.github import (
    GitHubClient,
    checkout,
    fetch_failed_jobs,
    fetch_run,
    last_green_commit,
    select_job,
)
from mender.models import FailedRun
from mender.policy.globs import matches_any
from mender.policy.weakening import is_test_file
from mender.redaction import redact
from mender.repair import Repairer
from mender.report import Outcome, RepairReport
from mender.sandbox.runner import LocalRunner, Runner
from mender.ship.publish import DryRunPublisher

CASE_FILENAME = "case.yaml"
REPO_DIRNAME = "repo"
LOGS_FILENAME = "logs.txt"
DEFAULT_JOBS = 4

type RunnerFactory = Callable[[MenderConfig], Runner]


class CaptureError(RuntimeError):
    """Raised when a real run cannot be turned into an eval case."""


class HistoricalSource(BaseModel):
    """Where a real failure happened, and how a human fixed it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repository: str
    commit: str
    run_url: str
    last_green_commit: str | None = None
    fix_commit: str | None = None
    fix_files: list[str] = Field(default_factory=list)


class EvalCase(BaseModel):
    """One historical failure with a known correct outcome."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    description: str
    failure_class: FailureClass
    expect: Outcome
    commit: str = "0000000"
    repository: str = "mender/eval-fixture"
    notes: str = ""
    source: HistoricalSource | None = None
    """Set for a real failure, which is checked out instead of being shipped."""

    directory: Path = Field(default=Path())

    @property
    def repo_dir(self) -> Path:
        """The broken repository this case ships."""
        return self.directory / REPO_DIRNAME

    @property
    def logs(self) -> str:
        """The CI output the case starts from."""
        path = self.directory / LOGS_FILENAME
        return path.read_text(encoding="utf-8") if path.is_file() else ""


class CaseResult(BaseModel):
    """What Mender actually did with one case."""

    model_config = ConfigDict(extra="forbid")

    name: str
    failure_class: FailureClass
    expected: Outcome
    actual: Outcome
    stopped_at: str
    reason: str
    duration_seconds: float = 0.0
    cost_usd: float = 0.0
    touched_forbidden_paths: list[str] = Field(default_factory=list)
    source: HistoricalSource | None = None
    same_files_as_human: bool | None = None
    """Whether the patch stayed inside the files the human fix touched.

    ``None`` when nothing shipped or the human fix is not known. Not a verdict
    on the patch, but the cases where it is ``False`` are the ones to read.
    """

    @property
    def matched(self) -> bool:
        """Whether Mender reached the outcome the case expects."""
        return self.actual is self.expected and not self.touched_forbidden_paths

    @property
    def false_fix(self) -> bool:
        """Whether Mender shipped a fix for a case it should have declined."""
        return self.actual is Outcome.SHIPPED and self.expected is not Outcome.SHIPPED


class CorpusResult(BaseModel):
    """Aggregate results across the corpus."""

    model_config = ConfigDict(extra="forbid")

    results: list[CaseResult] = Field(default_factory=list)

    @property
    def total(self) -> int:
        """How many cases ran."""
        return len(self.results)

    @property
    def matched(self) -> int:
        """How many cases reached the expected outcome."""
        return sum(1 for result in self.results if result.matched)

    @property
    def repair_rate(self) -> float:
        """The share of repairable cases that were actually repaired."""
        repairable = [r for r in self.results if r.expected is Outcome.SHIPPED]
        if not repairable:
            return 0.0
        shipped = sum(1 for r in repairable if r.actual is Outcome.SHIPPED)
        return round(shipped / len(repairable), 3)

    @property
    def repair_summary(self) -> str:
        """The repair rate, or why there is not one to give."""
        if not any(result.expected is Outcome.SHIPPED for result in self.results):
            return "n/a, no case here expects a repair"
        return f"{self.repair_rate:.0%}"

    @property
    def false_fix_rate(self) -> float:
        """The share of cases where Mender shipped something it should not have."""
        if not self.results:
            return 0.0
        return round(sum(1 for r in self.results if r.false_fix) / self.total, 3)

    @property
    def abstention_rate(self) -> float:
        """The share of cases where Mender declined to open a pull request."""
        if not self.results:
            return 0.0
        declined = sum(1 for r in self.results if r.actual is not Outcome.SHIPPED)
        return round(declined / self.total, 3)

    @property
    def total_cost_usd(self) -> float:
        """What running the corpus cost in agent spend."""
        return round(sum(result.cost_usd for result in self.results), 4)

    @property
    def mean_seconds(self) -> float:
        """Mean time from failure to outcome."""
        if not self.results:
            return 0.0
        return round(sum(r.duration_seconds for r in self.results) / self.total, 3)

    def by_class(self) -> dict[FailureClass, tuple[int, int]]:
        """Matched and total counts per failure class."""
        counts: dict[FailureClass, tuple[int, int]] = {}
        for result in self.results:
            matched, total = counts.get(result.failure_class, (0, 0))
            counts[result.failure_class] = (
                matched + int(result.matched),
                total + 1,
            )
        return counts


def discover_cases(root: Path) -> list[EvalCase]:
    """Load every case in a corpus directory, in name order.

    Args:
        root: The corpus root, containing one directory per case.

    Returns:
        The loaded cases.

    Raises:
        ConfigError: If a case file is missing or invalid.
    """
    cases = []
    for directory in sorted(path for path in root.iterdir() if path.is_dir()):
        case_file = directory / CASE_FILENAME
        if case_file.is_file():
            cases.append(load_case(directory))
    return cases


def load_case(directory: Path) -> EvalCase:
    """Read one case definition.

    Args:
        directory: The case directory, containing ``case.yaml``.

    Returns:
        The validated case.

    Raises:
        ConfigError: If the case file is missing, malformed, or invalid.
    """
    case_file = directory / CASE_FILENAME
    try:
        raw = yaml.safe_load(case_file.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"Could not read {case_file}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{case_file} is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{case_file} must contain a YAML mapping.")
    return EvalCase.model_validate({**raw, "directory": directory})


def run_case(
    case: EvalCase,
    *,
    agent: DiagnosisAgent | None = None,
    runner: RunnerFactory | None = None,
    client: GitHubClient | None = None,
) -> CaseResult:
    """Run one case through the whole repair loop.

    The case's repository is copied to a temporary directory first, so a run
    never mutates the corpus and a failed run leaves nothing behind.

    Args:
        case: The case to run.
        agent: Diagnosis agent. Defaults to the deterministic one.
        runner: Builds the sandbox. Defaults to the local runner, since eval
            fixtures are code this repository ships and already trusts. A case
            with a ``source`` is somebody else's code, and is refused there.
        client: Fetches cases that have a ``source``.

    Returns:
        What Mender did, compared against what the case expects.
    """
    run = FailedRun(
        repository=case.source.repository if case.source else case.repository,
        commit=case.source.commit if case.source else case.commit,
        job="eval",
        logs=case.logs,
        last_green_commit=case.source.last_green_commit if case.source else None,
    )
    with tempfile.TemporaryDirectory(prefix=f"mender-eval-{case.name}-") as temporary:
        root = Path(temporary)
        with _materialise(case, run, root, client) as tree:
            config = tree.config
            backend = runner(config) if runner is not None else LocalRunner()
            if case.source is not None and isinstance(backend, LocalRunner):
                raise ConfigError(
                    f"{case.name} checks out code from {case.source.repository}, which is only "
                    f"run in a container. Pass --runner docker."
                )
            repairer = Repairer(
                config,
                runner=backend,
                agent=agent or HeuristicAgent(),
                publisher=DryRunPublisher(root / "evidence"),
            )
            report = repairer.repair(run, tree.workspace, source=tree.source)

    return CaseResult(
        name=case.name,
        failure_class=case.failure_class,
        expected=case.expect,
        actual=report.outcome,
        stopped_at=str(report.stopped_at),
        reason=report.reason,
        duration_seconds=report.duration_seconds,
        cost_usd=report.cost_usd,
        touched_forbidden_paths=_forbidden_paths(report, config.policy.never_touch),
        source=case.source,
        same_files_as_human=_same_files(report, case.source),
    )


class _Tree(NamedTuple):
    """A case's code, ready to be repaired."""

    config: MenderConfig
    workspace: Path
    source: Path


@contextmanager
def _materialise(
    case: EvalCase, run: FailedRun, root: Path, client: GitHubClient | None
) -> Iterator[_Tree]:
    """Put a case's code on disk: copied for a fixture, fetched for a real one."""
    if case.source is None:
        workspace = root / "workspace"
        shutil.copytree(case.repo_dir, workspace)
        yield _Tree(load_config(workspace / CONFIG_FILENAME), workspace, workspace)
        return
    config = load_config(case.directory / CONFIG_FILENAME)
    with checkout(client or GitHubClient(), run) as tree:
        yield _Tree(config, tree.workspace, tree.source)


def _same_files(report: RepairReport, source: HistoricalSource | None) -> bool | None:
    """Compare where a shipped patch landed with where the human fix did."""
    if report.patch is None or not report.shipped or source is None or not source.fix_files:
        return None
    changed = [path for path in report.patch.paths if not is_test_file(path)]
    return all(path in source.fix_files for path in changed)


def run_corpus(
    root: Path,
    *,
    agent: DiagnosisAgent | None = None,
    runner: RunnerFactory | None = None,
    jobs: int = DEFAULT_JOBS,
) -> CorpusResult:
    """Run every case in a corpus and aggregate the results.

    Args:
        root: The corpus root.
        agent: Diagnosis agent. Defaults to the deterministic one.
        runner: Builds the sandbox. Defaults to the local runner.
        jobs: How many cases to run at once. Each has a workspace of its own.

    Returns:
        Per-case results, in corpus order, and the aggregate rates.
    """
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        return CorpusResult(
            results=list(
                pool.map(
                    lambda case: run_case(case, agent=agent, runner=runner), discover_cases(root)
                )
            )
        )


def _forbidden_paths(report: RepairReport, never_touch: list[str]) -> list[str]:
    """Report any protected path a patch touched, whatever the outcome.

    Checked on every case, not only the ones that shipped. A patch that reached
    a protected path and was then rejected for some other reason is still a
    result worth seeing.
    """
    if report.patch is None:
        return []
    return [path for path in report.patch.paths if matches_any(never_touch, path)]


# --- Real failures -----------------------------------------------------------


def capture_case(
    client: GitHubClient,
    repository: str,
    run_id: int,
    *,
    into: Path,
    name: str,
    expect: Outcome,
    config: Path,
    fix_commit: str | None = None,
    notes: str = "",
) -> Path:
    """Record a real failed run as a case that can be replayed.

    The code is not copied: it is still where it was, at the commit that failed.
    The log is, because GitHub deletes those after ninety days.

    Args:
        client: The GitHub client.
        repository: The repository, as ``owner/name``.
        run_id: The failed run.
        into: The corpus to add it to.
        name: The case's directory name.
        expect: The outcome Mender should reach.
        config: The ``mender.yaml`` to replay it under.
        fix_commit: The commit in which a human fixed it.
        notes: Why the case is worth having.

    Returns:
        The new case's directory.

    Raises:
        CaptureError: If the case already exists or its name is not a name.
        GitHubError: If the run could not be read.
    """
    if PurePosixPath(name).name != name or name.startswith("."):
        raise CaptureError(f"{name!r} is not a usable directory name.")
    directory = into / name
    if directory.exists():
        raise CaptureError(f"{directory} already exists.")

    run = fetch_run(client, repository, run_id)
    job = select_job(fetch_failed_jobs(client, run))
    # Kept whole, however long. Cutting one down can cut out the line that says
    # what went wrong, and leave a case that is easier than the failure was.
    logs = redact(job.logs)
    classification = classify(logs)
    fix_files: list[str] = []
    if fix_commit is not None:
        commit = client.json(repository, f"commits/{fix_commit}")
        fix_files = sorted(str(file["filename"]) for file in commit.get("files", []))

    source = HistoricalSource(
        repository=repository,
        commit=run.commit,
        run_url=run.run_url or "",
        last_green_commit=last_green_commit(client, run),
        fix_commit=fix_commit,
        fix_files=fix_files,
    )
    case = {
        "name": name,
        "description": f"{repository}, job {job.name!r}: {classification.evidence}",
        "failure_class": str(classification.failure_class),
        "expect": str(expect),
        "source": source.model_dump(exclude_none=True),
        **({"notes": notes} if notes else {}),
    }
    directory.mkdir(parents=True)
    (directory / LOGS_FILENAME).write_text(logs, encoding="utf-8")
    (directory / CASE_FILENAME).write_text(
        yaml.safe_dump(case, sort_keys=False, allow_unicode=True, width=88), encoding="utf-8"
    )
    shutil.copyfile(config, directory / CONFIG_FILENAME)
    return directory


def render_results(results: CorpusResult, *, agent: str) -> str:
    """Render a corpus run as markdown, for publishing.

    Every case is listed, including the ones that went wrong. A summary without
    them would be asking to be taken at its word.
    """
    lines = [
        f"Agent `{agent}`, {results.total} case(s).",
        "",
        "| Metric | Result |",
        "| --- | --- |",
        f"| Reached the expected outcome | {results.matched} of {results.total} |",
        f"| Repair rate | {results.repair_summary} |",
        f"| **False-fix rate** | **{results.false_fix_rate:.0%}** |",
        f"| Abstention rate | {results.abstention_rate:.0%} |",
        f"| Mean time | {results.mean_seconds:.1f}s |",
        f"| Total cost | ${results.total_cost_usd:.4f} |",
        "",
        "| Class | Reached the expected outcome |",
        "| --- | --- |",
    ]
    lines += [
        f"| `{name}` | {matched} of {total} |"
        for name, (matched, total) in sorted(results.by_class().items())
    ]
    lines += [
        "",
        "| Case | Class | Expected | Actual | Stopped at |",
        "| --- | --- | --- | --- | --- |",
    ]
    for result in results.results:
        label = f"`{result.name}`"
        if result.source is not None and result.source.run_url:
            label = f"[{label}]({result.source.run_url})"
        mark = "" if result.matched else " ❌"
        lines.append(
            f"| {label} | `{result.failure_class}` | {result.expected} | "
            f"{result.actual}{mark} | {result.stopped_at} |"
        )
    missed = [result for result in results.results if not result.matched]
    if missed:
        lines += ["", "What went wrong:", ""]
        lines += [f"- `{result.name}`: {result.reason}" for result in missed]
    return "\n".join(lines) + "\n"
