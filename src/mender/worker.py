"""Working through the queue, one failed run at a time.

A run that Mender itself could not finish goes back in the queue and is given up
on after a few attempts. Everything else is final, including the declines: a
worker that kept revisiting its own refusals would eventually talk itself out of
one.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from mender.intake import Intake, NotForMender
from mender.models import FailedRun
from mender.report import Outcome
from mender.watch.queue import Queue, QueuedRun, Verdict

POLL_SECONDS = 5.0


class Worker:
    """Feeds queued runs to the intake and files what comes back."""

    def __init__(self, queue: Queue, intake: Intake, *, say: Callable[[str], None]) -> None:
        """Connect a queue to the repair loop.

        Args:
            queue: Where runs wait.
            intake: What processes them.
            say: Called with one line about each thing that happens.
        """
        self.queue = queue
        self.intake = intake
        self.say = say

    def drain(self) -> int:
        """Process every run that is waiting.

        Runs put back for another attempt are left for the next call, so that a
        problem with GitHub is not met with three requests in the same second.

        Returns:
            How many runs were taken from the queue.
        """
        taken: set[str] = set()
        while (claim := self.queue.claim()) is not None:
            path, queued = claim
            if path.name in taken:
                path.rename(self.queue.root / path.name)
                break
            taken.add(path.name)
            self._handle(path, queued)
        return len(taken)

    def run_forever(self, *, poll_seconds: float = POLL_SECONDS) -> None:
        """Process runs as they arrive, until interrupted."""
        while True:
            self.drain()
            time.sleep(poll_seconds)

    def _handle(self, path: Path, queued: QueuedRun) -> None:
        """Take one run through the loop and file the result."""
        run = FailedRun.model_validate(queued.model_dump(exclude={"attempts"}))
        where = f"{run.repository}@{run.short_commit}"
        try:
            report = self.intake.process(run)
        except NotForMender as decision:
            self.queue.finish(path, Verdict(run=run, outcome="skipped", reason=str(decision)))
            self.say(f"{where}: skipped. {decision}")
            return
        except Exception as exc:
            # One bad run must not stop the ones behind it. The reason is kept,
            # and a run that keeps failing ends up in `failed/`, not in a loop.
            self._retry(path, queued, where, f"{type(exc).__name__}: {exc}")
            return

        unpublished = report.url is None and report.outcome is not Outcome.HALTED
        if report.outcome is Outcome.ERROR or unpublished:
            self._retry(path, queued, where, report.trace[-1] if report.trace else report.reason)
            return
        self.queue.finish(
            path,
            Verdict(run=run, outcome=str(report.outcome), reason=report.reason, url=report.url),
        )
        self.say(f"{where}: {report.headline}" + (f" {report.url}" if report.url else ""))

    def _retry(self, path: Path, queued: QueuedRun, where: str, reason: str) -> None:
        """Put a run back, or give up on it, and say which."""
        again = self.queue.retry(path, queued, reason)
        self.say(f"{where}: {'will retry' if again else 'gave up'}. {reason}")
