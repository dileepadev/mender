"""Tests for the queue: one failure in, one repair out, whatever goes wrong."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mender.models import FailedRun
from mender.watch.queue import MAX_ATTEMPTS, Queue, QueueError, Verdict


def run(run_id: int | None = 1, commit: str = "a" * 40) -> FailedRun:
    """A failed run."""
    return FailedRun(repository="owner/repo", commit=commit, run_id=run_id)


@pytest.fixture
def queue(tmp_path: Path) -> Queue:
    """An empty queue."""
    return Queue(tmp_path / "inbox")


def test_a_failure_goes_in_once_however_often_it_is_announced(queue: Queue) -> None:
    assert queue.add(run()) is not None
    assert queue.add(run()) is None
    assert queue.add(run(2)) is not None


def test_a_finished_failure_does_not_come_back(queue: Queue) -> None:
    queue.add(run())
    claim = queue.claim()
    assert claim is not None
    assert queue.add(run()) is None, "while it is being worked on"

    queue.finish(claim[0], Verdict(run=run(), outcome="shipped", reason="done", url="https://x"))

    assert queue.add(run()) is None, "after it was finished"
    assert queue.claim() is None
    recorded = json.loads(next(queue.done.iterdir()).read_text())
    assert (recorded["outcome"], recorded["url"]) == ("shipped", "https://x")


def test_simultaneous_deliveries_of_one_failure_are_one_failure(queue: Queue) -> None:
    with ThreadPoolExecutor(8) as pool:
        added = list(pool.map(lambda _: queue.add(run()), range(40)))

    assert sum(path is not None for path in added) == 1
    assert [path.name for path in queue.root.iterdir()] == ["owner__repo-1.json"]


def test_runs_come_out_in_the_order_they_went_in(queue: Queue) -> None:
    for position, run_id in enumerate((30, 10, 20)):
        path = queue.add(run(run_id))
        assert path is not None
        os.utime(path, ns=(position, position))

    claimed = [claim[1].run_id for _ in range(3) if (claim := queue.claim())]

    assert claimed == [30, 10, 20]


def test_a_hostile_repository_name_stays_inside_the_queue(queue: Queue) -> None:
    path = queue.add(FailedRun(repository="../../etc", commit="../passwd"))

    assert path is not None
    assert path.parent == queue.root
    assert "/" not in path.name


def test_a_file_that_is_not_a_run_is_set_aside(queue: Queue) -> None:
    queue.root.mkdir()
    (queue.root / "junk.json").write_text("not json", encoding="utf-8")
    queue.add(run())

    claim = queue.claim()

    assert claim is not None
    assert claim[1].run_id == 1
    assert [path.name for path in queue.failed.iterdir()] == ["junk.json"]


def test_a_run_is_given_up_on_after_a_few_attempts(queue: Queue) -> None:
    queue.add(run())
    requeued = []
    while (claim := queue.claim()) is not None:
        requeued.append(queue.retry(*claim, "GitHub is down"))

    assert requeued == [True] * (MAX_ATTEMPTS - 1) + [False]
    recorded = json.loads(next(queue.failed.iterdir()).read_text())
    assert "GitHub is down" in recorded["reason"]
    assert queue.add(run()) is None


def test_only_one_worker_can_hold_the_queue(queue: Queue) -> None:
    with (
        queue.worker(),
        pytest.raises(QueueError, match="Another worker"),
        Queue(queue.root).worker(),
    ):
        pass


def test_work_a_dead_worker_left_behind_is_picked_up(queue: Queue) -> None:
    queue.add(run())
    queue.claim()

    with queue.worker():
        claim = queue.claim()

    assert claim is not None
    assert claim[1].attempts == 1, "so a run that kills the worker is not retried forever"
