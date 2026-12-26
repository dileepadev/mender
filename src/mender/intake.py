"""From a failed run on GitHub to the repair loop, and back with the result.

This is where Mender decides whether a failure is its business at all. Four
questions are asked before any code is checked out, and a "no" to any of them
ends it quietly: nothing is run, and nothing is published to a repository that
did not ask for it.
"""

from __future__ import annotations

from collections.abc import Callable

from mender.config import CONFIG_FILENAME, ConfigError, MenderConfig, parse_config
from mender.diagnose.agent import DiagnosisAgent
from mender.github.checkout import checkout
from mender.github.client import GitHubClient, GitHubError
from mender.github.runs import (
    fetch_failed_jobs,
    find_failed_run,
    last_green_commit,
    select_job,
)
from mender.models import FailedRun
from mender.repair import Repairer
from mender.report import RepairReport
from mender.sandbox.runner import Runner
from mender.ship.publish import BRANCH_NAMESPACE, Publisher
from mender.tracing import NullTracer, Tracer

HALT_LABEL = "mender:halt"
"""Put this label on any open issue or pull request to switch Mender off."""


class NotForMender(Exception):  # noqa: N818 - a decision, not an error
    """Raised when a failure is one Mender should leave alone."""


class Intake:
    """Takes failed GitHub Actions runs through the repair loop."""

    def __init__(
        self,
        client: GitHubClient,
        *,
        runner: Callable[[MenderConfig], Runner],
        agent: DiagnosisAgent,
        publisher: Publisher,
        tracer: Tracer | None = None,
        config: MenderConfig | None = None,
    ) -> None:
        """Assemble the intake.

        Args:
            client: The GitHub client.
            runner: Builds the sandbox a repository's configuration asks for.
            agent: The diagnosis agent.
            publisher: Where evidence packages go.
            tracer: Records each stage. Defaults to recording nothing.
            config: Used instead of the repository's own configuration, for
                trying Mender on a repository that has not opted in. Only
                sensible with a publisher that does not reach the repository.
        """
        self.client = client
        self.config = config
        self.runner = runner
        self.agent = agent
        self.publisher = publisher
        self.tracer: Tracer = tracer or NullTracer()

    def process(self, run: FailedRun) -> RepairReport:
        """Fetch everything a failed run needs, then repair it or decline to.

        Args:
            run: The run as the webhook described it.

        Returns:
            The report.

        Raises:
            NotForMender: If the failure is not one Mender should touch.
            GitHubError: If GitHub could not be asked.
        """
        config = self.admit(run)
        run = find_failed_run(self.client, run)
        job = select_job(fetch_failed_jobs(self.client, run))
        run = run.model_copy(
            update={
                "job": job.name,
                "logs": job.logs,
                "last_green_commit": last_green_commit(self.client, run),
            }
        )
        with checkout(self.client, run) as tree:
            repairer = Repairer(
                config,
                runner=self.runner(config),
                agent=self.agent,
                publisher=self.publisher,
                halted=lambda: self.halted(run.repository),
                tracer=self.tracer,
            )
            return repairer.repair(run, tree.workspace, source=tree.source)

    def admit(self, run: FailedRun) -> MenderConfig:
        """Decide whether a failure is Mender's business.

        Args:
            run: The failed run.

        Returns:
            The repository's configuration, read from its **default branch**. A
            branch cannot opt a repository in, raise its own blast radius, or
            choose the command that runs with the network on.

        Raises:
            NotForMender: With the reason, when the answer is no.
        """
        if self.config is not None:
            return self.config
        if run.is_from_fork:
            raise NotForMender(
                f"The commit comes from a fork ({run.head_repository}). Mender only pushes "
                f"to branches of the repository itself."
            )
        if run.branch is not None and run.branch.startswith(BRANCH_NAMESPACE):
            raise NotForMender("The branch is Mender's own. It does not repair its own repairs.")

        raw = self.client.file(run.repository, CONFIG_FILENAME)
        if raw is None:
            raise NotForMender(
                f"{run.repository} has no {CONFIG_FILENAME} on its default branch, so it "
                f"has not opted in."
            )
        try:
            config = parse_config(raw, source=f"{run.repository}/{CONFIG_FILENAME}")
        except ConfigError as exc:
            raise NotForMender(str(exc)) from exc
        halt = "`enabled: false` in mender.yaml." if not config.enabled else None
        halt = halt or self.halted(run.repository)
        if halt is not None:
            raise NotForMender(f"Mender is switched off here: {halt}")
        return config

    def halted(self, repository: str) -> str | None:
        """Ask a repository whether its kill switch is on.

        Both halves are read from GitHub every time, so throwing the switch
        takes effect on work already in progress. Not being able to ask counts
        as on: the switch exists for the day something is going wrong.
        """
        if self.config is not None:
            return None
        try:
            raw = self.client.file(repository, CONFIG_FILENAME)
            if raw is None or not parse_config(raw).enabled:
                return "`enabled: false` in mender.yaml, or the file is gone."
            labelled = self.client.json(
                repository, f"issues?state=open&per_page=1&labels={HALT_LABEL}"
            )
        except (GitHubError, ConfigError) as exc:
            return f"the kill switch could not be checked ({exc})"
        if labelled:
            return f"an open issue carries the `{HALT_LABEL}` label."
        return None
