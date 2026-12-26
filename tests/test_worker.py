"""Tests for the worker: what is final, what is retried, and what is said."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from mender.github import GitHubError
from mender.intake import Intake, NotForMender
from mender.models import FailedRun
from mender.report import Outcome, RepairReport, Stage
from mender.watch.queue import MAX_ATTEMPTS, Queue
from mender.worker import Worker


def report(outcome: Outcome, *, url: str | None = "https://example/1") -> RepairReport:
    """A finished repair."""
    return RepairReport(
        run=FailedRun(repository="owner/repo", commit="a" * 40),
        outcome=outcome,
        stopped_at=Stage.SHIP,
        reason="because",
        url=url,
        trace=["ship: failed — no route to host"] if url is None else [],
    )


class ScriptedIntake(Intake):
    """Answers with whatever the test decides, without touching GitHub."""

    def __init__(self, answer: Callable[[FailedRun], RepairReport]) -> None:
        self.answer = answer
        self.seen: list[int | None] = []

    def process(self, run: FailedRun) -> RepairReport:
        """Record the run and answer."""
        self.seen.append(run.run_id)
        return self.answer(run)


def worker_for(
    root: Path, answer: Callable[[FailedRun], RepairReport], *run_ids: int
) -> tuple[Worker, ScriptedIntake, list[str]]:
    """A worker over a queue holding some runs."""
    queue = Queue(root / "inbox")
    for run_id in run_ids:
        queue.add(FailedRun(repository="owner/repo", commit="a" * 40, run_id=run_id))
    intake, said = ScriptedIntake(answer), list[str]()
    return Worker(queue, intake, say=said.append), intake, said


@pytest.mark.parametrize(
    "outcome", [Outcome.SHIPPED, Outcome.ABSTAINED, Outcome.REJECTED, Outcome.REPORTED]
)
def test_a_published_outcome_is_final(tmp_path: Path, outcome: Outcome) -> None:
    worker, intake, said = worker_for(tmp_path, lambda _: report(outcome), 1)

    assert worker.drain() == 1
    assert worker.drain() == 0

    assert intake.seen == [1]
    assert json.loads(next(worker.queue.done.iterdir()).read_text())["outcome"] == str(outcome)
    assert "https://example/1" in said[0]


def test_a_run_that_is_not_for_mender_is_filed_and_not_retried(tmp_path: Path) -> None:
    def decline(_: FailedRun) -> RepairReport:
        raise NotForMender("It has not opted in.")

    worker, intake, said = worker_for(tmp_path, decline, 1)
    worker.drain()
    worker.drain()

    assert intake.seen == [1]
    assert "skipped" in said[0]


def test_one_bad_run_does_not_stop_the_ones_behind_it(tmp_path: Path) -> None:
    def answer(run: FailedRun) -> RepairReport:
        if run.run_id == 1:
            raise ValueError("unexpected")
        return report(Outcome.SHIPPED)

    worker, intake, _ = worker_for(tmp_path, answer, 1, 2)
    worker.drain()

    assert 2 in intake.seen
    assert len(list(worker.queue.done.iterdir())) == 1


def test_a_failed_attempt_waits_for_the_next_round(tmp_path: Path) -> None:
    def fail(_: FailedRun) -> RepairReport:
        raise GitHubError("HTTP 502")

    worker, intake, said = worker_for(tmp_path, fail, 1)

    for expected in range(1, MAX_ATTEMPTS + 1):
        worker.drain()
        assert len(intake.seen) == expected
    worker.drain()

    assert len(intake.seen) == MAX_ATTEMPTS
    assert "gave up" in said[-1]
    assert len(list(worker.queue.failed.iterdir())) == 1


def test_a_result_nobody_could_see_is_tried_again(tmp_path: Path) -> None:
    """A diagnosis that failed to publish is the same as no diagnosis."""
    answers = iter([report(Outcome.SHIPPED, url=None), report(Outcome.SHIPPED)])
    worker, _, said = worker_for(tmp_path, lambda _: next(answers), 1)

    worker.drain()
    worker.drain()

    assert "no route to host" in said[0]
    assert len(list(worker.queue.done.iterdir())) == 1


def test_being_halted_is_final_even_though_nothing_was_published(tmp_path: Path) -> None:
    worker, intake, _ = worker_for(tmp_path, lambda _: report(Outcome.HALTED, url=None), 1)

    worker.drain()
    worker.drain()

    assert intake.seen == [1]
