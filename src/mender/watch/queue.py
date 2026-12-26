"""The queue between the webhook receiver and the repair loop.

A directory of JSON files, because the receiver and the worker are separate
processes and a directory is the least machinery that lets one hand work to the
other and survive a restart. A run moves through it by being renamed, which the
filesystem does atomically::

    inbox/              waiting
    inbox/processing/   claimed by the worker
    inbox/done/         finished, whatever the outcome
    inbox/failed/       Mender itself could not finish it

One failure enters once. GitHub redelivers webhooks, and announces the same
failure as a ``workflow_run``, a ``check_suite``, and a ``check_run`` per job, so
the filename is derived from the failure rather than from the delivery.
"""

from __future__ import annotations

import fcntl
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from mender.models import FailedRun

MAX_ATTEMPTS = 3


class QueueError(RuntimeError):
    """Raised when the queue cannot be used."""


class QueuedRun(FailedRun):
    """A failed run waiting its turn."""

    attempts: int = 0


class Verdict(BaseModel):
    """What became of a queued run."""

    model_config = ConfigDict(extra="forbid")

    run: FailedRun
    outcome: str
    reason: str
    url: str | None = None


class Queue:
    """Failed runs waiting for the repair loop, and what happened to them."""

    def __init__(self, root: Path) -> None:
        """Open a queue. Its directories are created when first written to."""
        self.root = root
        self.processing = root / "processing"
        self.done = root / "done"
        self.failed = root / "failed"

    @staticmethod
    def key(run: FailedRun) -> str:
        """Name a failure, so that two announcements of it collide."""
        subject = str(run.run_id) if run.run_id is not None else run.commit
        text = f"{run.repository}-{subject}".replace("/", "__")
        return "".join(char if char.isalnum() or char in "._-" else "-" for char in text)

    def add(self, run: FailedRun) -> Path | None:
        """Queue a failed run, unless this failure has been seen before.

        Args:
            run: The run to queue.

        Returns:
            Where it was recorded, or ``None`` for a duplicate.
        """
        name = f"{self.key(run)}.json"
        self.root.mkdir(parents=True, exist_ok=True)
        # In the order a run travels, so one that moves between two of these
        # checks is still seen by the second.
        if any((place / name).exists() for place in self._places()):
            return None
        queued = QueuedRun.model_validate(run.model_dump())
        return self._write_new(self.root / name, queued.model_dump_json(indent=2))

    def claim(self) -> tuple[Path, QueuedRun] | None:
        """Take the oldest waiting run, or ``None`` when nothing is waiting.

        A file that does not hold a run is moved to ``failed/`` and skipped.
        """
        for path in self._waiting():
            self.processing.mkdir(parents=True, exist_ok=True)
            claimed = self.processing / path.name
            try:
                path.rename(claimed)
            except FileNotFoundError:
                continue
            try:
                return claimed, QueuedRun.model_validate_json(claimed.read_text(encoding="utf-8"))
            except (ValidationError, UnicodeDecodeError):
                self.failed.mkdir(parents=True, exist_ok=True)
                claimed.rename(self.failed / claimed.name)
        return None

    def finish(self, claimed: Path, verdict: Verdict) -> None:
        """Record the outcome of a claimed run and take it out of the queue."""
        self._settle(claimed, self.done, verdict)

    def retry(self, claimed: Path, run: QueuedRun, reason: str) -> bool:
        """Put a run back after Mender itself failed, up to a limit.

        Args:
            claimed: The claimed file.
            run: The run it holds.
            reason: What went wrong.

        Returns:
            Whether it was requeued. ``False`` means it was given up on.
        """
        attempted = run.model_copy(update={"attempts": run.attempts + 1})
        if attempted.attempts >= MAX_ATTEMPTS:
            self._settle(
                claimed,
                self.failed,
                Verdict(
                    run=FailedRun.model_validate(run.model_dump(exclude={"attempts"})),
                    outcome="error",
                    reason=f"Gave up after {attempted.attempts} attempts. {reason}",
                ),
            )
            return False
        claimed.write_text(attempted.model_dump_json(indent=2), encoding="utf-8")
        claimed.rename(self.root / claimed.name)
        return True

    @contextmanager
    def worker(self) -> Iterator[None]:
        """Hold the queue as its only worker.

        Whatever is still in ``processing/`` when the lock is taken belongs to a
        worker that died, and goes back in the queue. That is only safe to
        assume because there can be no other worker, which is what the lock is
        for.

        Raises:
            QueueError: If another worker holds the queue.
        """
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise QueueError(f"Another worker is already processing {self.root}.") from exc
            for abandoned in sorted(self.processing.glob("*.json")):
                try:
                    run = QueuedRun.model_validate_json(abandoned.read_text(encoding="utf-8"))
                except (ValidationError, UnicodeDecodeError):
                    self.failed.mkdir(parents=True, exist_ok=True)
                    abandoned.rename(self.failed / abandoned.name)
                    continue
                self.retry(abandoned, run, "The worker stopped partway through.")
            yield

    def _places(self) -> tuple[Path, ...]:
        """Every directory a run can be in, in the order it visits them."""
        return (self.root, self.processing, self.done, self.failed)

    def _waiting(self) -> list[Path]:
        """Waiting files, oldest first."""
        if not self.root.is_dir():
            return []
        aged: list[tuple[int, str, Path]] = []
        for path in self.root.glob("*.json"):
            try:
                aged.append((path.stat().st_mtime_ns, path.name, path))
            except FileNotFoundError:
                continue
        return [path for _, _, path in sorted(aged)]

    def _settle(self, claimed: Path, destination: Path, verdict: Verdict) -> None:
        """Write a verdict in place of the run, then file it."""
        destination.mkdir(parents=True, exist_ok=True)
        claimed.write_text(verdict.model_dump_json(indent=2), encoding="utf-8")
        claimed.rename(destination / claimed.name)

    def _write_new(self, target: Path, text: str) -> Path | None:
        """Create a complete file, or nothing if one is already there.

        The worker may be watching, so the file is written elsewhere and linked
        into place whole. Linking fails when the name is taken, which settles a
        race between two deliveries of the same failure.
        """
        descriptor, name = tempfile.mkstemp(dir=self.root, prefix=".", suffix=".tmp")
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(text)
            try:
                target.hardlink_to(temporary)
            except FileExistsError:
                return None
            return target
        finally:
            temporary.unlink(missing_ok=True)
