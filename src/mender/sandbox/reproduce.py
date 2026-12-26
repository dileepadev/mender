"""Step 3 of the loop: make the failure happen again, on purpose.

Everything downstream depends on this. You cannot prove you fixed something you
were never able to make happen deliberately, so a failure that will not
reproduce is never repaired — it is reported as flaky and left alone.

A command that fails is not enough. A sandbox with no test runner in it fails
too, and a repair measured against that would be measured against nothing. So the
failure has to carry the same signature CI reported before it counts.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from mender.classify import Classification, FailureClass, classify
from mender.config import MenderConfig
from mender.sandbox.runner import CommandResult, Runner


class Reproduction(BaseModel):
    """What happened when Mender tried to reproduce a failure."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    command: str
    reproduced: bool
    flaky: bool
    attempts: Annotated[int, Field(ge=1)]
    failures: Annotated[int, Field(ge=0)]
    runs: list[CommandResult] = Field(default_factory=list)
    mismatch: str = ""
    """How the failure differed from CI's, when the command failed another way."""

    @property
    def failure_rate(self) -> float:
        """The share of attempts that failed."""
        return round(self.failures / self.attempts, 3)

    @property
    def first_run(self) -> CommandResult:
        """The first attempt, whose output is the one worth diagnosing."""
        return self.runs[0]

    @property
    def summary(self) -> str:
        """A one-line description suitable for a PR or issue body."""
        if self.reproduced:
            return f"Reproduced on the first attempt in {self.first_run.duration_seconds}s."
        if self.mismatch:
            return (
                f"Did not reproduce. `{self.command}` failed in the sandbox, but not the way "
                f"CI did: {self.mismatch}"
            )
        if self.flaky:
            return (
                f"Did not reproduce. Failed {self.failures} of {self.attempts} attempts "
                f"({self.failure_rate:.0%}) — treated as flaky."
            )
        return f"Did not reproduce in {self.attempts} attempts. The failure appears resolved."


def reproduce(
    runner: Runner,
    config: MenderConfig,
    workspace: Path,
    *,
    command: str | None = None,
    expected: Classification | None = None,
) -> Reproduction:
    """Run the failing command in a sandbox and decide what kind of failure it is.

    A first run that fails the way CI did is a real, reproducible failure and
    the loop continues. One that fails some other way says something about the
    sandbox, not about the bug, and stops the loop. A first run that passes is
    re-run ``sandbox.flaky_reruns`` times to measure how often it actually
    fails, and the result is reported rather than repaired.

    Args:
        runner: The sandbox backend to execute in.
        config: The repository's validated configuration.
        workspace: The checked-out repository at the failing commit.
        command: Command to run. Defaults to the configured test command.
        expected: What the classifier made of the CI log. When given, a failure
            only counts as reproduced if its output says the same thing.

    Returns:
        The reproduction result, including every run's captured output.
    """
    target = command or config.test_command
    timeout = config.sandbox.timeout_seconds

    first = runner.run(target, workspace=workspace, timeout_seconds=timeout)
    if not first.ok:
        mismatch = signature_mismatch(expected, first) if expected is not None else ""
        return Reproduction(
            command=target,
            reproduced=not mismatch,
            flaky=False,
            attempts=1,
            failures=1,
            runs=[first],
            mismatch=mismatch,
        )

    runs = [first]
    for _ in range(config.sandbox.flaky_reruns):
        runs.append(runner.run(target, workspace=workspace, timeout_seconds=timeout))

    failures = sum(1 for run in runs if not run.ok)
    return Reproduction(
        command=target,
        reproduced=False,
        flaky=failures > 0,
        attempts=len(runs),
        failures=failures,
        runs=runs,
    )


def signature_mismatch(expected: Classification, run: CommandResult) -> str:
    """Explain how a sandbox failure differs from the one CI reported.

    Args:
        expected: The classification of the CI log.
        run: The failing sandbox run.

    Returns:
        A description of the difference, or an empty string when the two carry
        the same signature.
    """
    if run.timed_out:
        return f"it was killed after {run.duration_seconds}s."
    seen = classify(run.output)
    if seen.failure_class is not expected.failure_class:
        found = (
            "no failure signature Mender recognises"
            if seen.failure_class is FailureClass.UNKNOWN
            else str(seen.failure_class)
        )
        return (
            f"expected the class {expected.failure_class}, found {found} "
            f"(exit {run.exit_code}). The sandbox is probably missing something; "
            f"see `sandbox.setup_command`."
        )
    for key, value in expected.detail.items():
        if seen.detail.get(key) != value:
            return (
                f"expected {key} {value!r}, found {seen.detail.get(key, 'nothing')!r} "
                f"({seen.evidence})."
            )
    return ""
