"""Installing a repository's dependencies before anything is reproduced.

The sandbox runs with the network off, and an image with nothing installed in it
cannot run a test suite. Those two facts pull in opposite directions, and the
answer is to split the work: one command runs with the network on and installs
what the repository needs, and every command after it runs sealed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from mender.config import MenderConfig
from mender.sandbox.runner import CommandResult, Runner


@runtime_checkable
class SetupCapable(Protocol):
    """A runner that can hand out a variant allowed to install dependencies."""

    def for_setup(self) -> Runner:
        """Return a runner whose installs are visible to this one."""
        ...


class Environment:
    """The dependencies a repository's commands need, installed on demand."""

    def __init__(self, runner: Runner, config: MenderConfig) -> None:
        """Pair a sandbox with the repository's setup command.

        Args:
            runner: The sandbox backend everything else runs in.
            config: The repository's validated configuration.
        """
        self.runner = runner
        self.config = config
        self._setup_runner: Runner | None = None

    @property
    def setup_command(self) -> str | None:
        """The configured install command, if the repository has one."""
        return self.config.sandbox.setup_command

    @property
    def setup_runner(self) -> Runner:
        """The runner the setup command uses, which may reach the network."""
        if self._setup_runner is None:
            self._setup_runner = (
                self.runner.for_setup() if isinstance(self.runner, SetupCapable) else self.runner
            )
        return self._setup_runner

    def prepare(self, workspace: Path) -> CommandResult | None:
        """Install the repository's dependencies.

        Args:
            workspace: The checked-out repository.

        Returns:
            The install's result, or ``None`` when no setup is configured.
        """
        if self.setup_command is None:
            return None
        return self.setup_runner.run(
            self.setup_command,
            workspace=workspace,
            timeout_seconds=self.config.sandbox.timeout_seconds,
        )
