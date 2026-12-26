"""Calling GitHub through the ``gh`` CLI.

``gh`` already knows how to authenticate, page, and follow redirects, and it is
what the publisher uses. Going through it means one way to hold a credential: in
the environment of the commands that need it, never in a file, never in a git
config, and never anywhere a sandbox can see.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any, NamedTuple, Protocol

TIMEOUT_SECONDS = 120
ALLOW_ESCAPES = "--allow-escape-sequences"

_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class GitHubError(RuntimeError):
    """Raised when GitHub could not be asked, or said no."""


class BotIdentity(NamedTuple):
    """The name Mender's commits are signed off with."""

    name: str = "Mender"
    # `.invalid` is reserved and resolves to nobody. A plausible noreply address
    # could belong to a real account, and would credit it with Mender's work.
    email: str = "mender@bot.invalid"


class TokenSource(Protocol):
    """Hands out a token for one repository at a time."""

    def token(self, repository: str) -> str | None:
        """Return a token, or ``None`` to use whatever ``gh`` is signed in as."""
        ...

    def identity(self, repository: str) -> BotIdentity:
        """Return who commits made with that token are by."""
        ...


class StaticToken:
    """One token for everything, or none at all."""

    def __init__(self, value: str | None = None, *, bot: BotIdentity | None = None) -> None:
        """Store a token. Omit it to use the account ``gh`` is signed in as."""
        self._value = value
        self._bot = bot or BotIdentity()

    def token(self, repository: str) -> str | None:
        """Return the same token whatever the repository."""
        del repository
        return self._value

    def identity(self, repository: str) -> BotIdentity:
        """Return the same identity whatever the repository."""
        del repository
        return self._bot


def valid_repository(repository: str) -> str:
    """Return ``owner/name`` unchanged, or refuse it.

    Raises:
        GitHubError: If the name could be read as anything but a repository.
    """
    if not _REPOSITORY.fullmatch(repository) or repository.endswith(("/.", "/..")):
        raise GitHubError(f"{repository!r} is not an owner/name repository.")
    return repository


def valid_commit(commit: str) -> str:
    """Return a full commit SHA unchanged, or refuse it.

    Both object formats are accepted: 40 characters for SHA-1, 64 for SHA-256.
    Anything else — a branch, an abbreviation, something starting with a dash —
    is not a name for exactly one commit.

    Raises:
        GitHubError: If the value is not a full SHA.
    """
    if not _COMMIT.fullmatch(commit):
        raise GitHubError(f"{commit!r} is not a full commit SHA.")
    return commit


class GitHubClient:
    """Reads from the GitHub API, and lends its credentials to git."""

    def __init__(self, tokens: TokenSource | None = None, *, gh_binary: str = "gh") -> None:
        """Configure how requests are authenticated.

        Args:
            tokens: Where tokens come from. Defaults to the account ``gh`` is
                signed in as.
            gh_binary: GitHub CLI executable.
        """
        self.tokens: TokenSource = tokens or StaticToken()
        self.gh_binary = gh_binary

    def environment(self, repository: str) -> dict[str, str]:
        """Build the environment for a ``gh`` or ``git`` command.

        Git is pointed at ``gh`` for credentials through environment variables
        rather than ``git config``, so nothing is written into a checkout that a
        sandbox is about to be given.

        Args:
            repository: The repository the command concerns.

        Returns:
            A complete environment.
        """
        environment = {
            **os.environ,
            "GH_PROMPT_DISABLED": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
            "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
            "GIT_CONFIG_VALUE_1": f"!{self.gh_binary} auth git-credential",
        }
        token = self.tokens.token(valid_repository(repository))
        if token is not None:
            environment["GH_TOKEN"] = token
            environment.pop("GITHUB_TOKEN", None)
        return environment

    def text(self, repository: str, path: str, *, accept: str | None = None) -> str:
        """Fetch ``repos/{repository}/{path}`` as text.

        Args:
            repository: The repository, as ``owner/name``.
            path: The rest of the API path, including any query string.
            accept: Media type to ask for.

        Returns:
            The response body.

        Raises:
            GitHubError: If the request failed for any reason.
        """
        args = [self.gh_binary, "api", f"repos/{valid_repository(repository)}/{path}"]
        if accept is not None:
            args += ["--header", f"Accept: {accept}"]
        completed = self._run(args, repository)
        if completed.returncode != 0 and ALLOW_ESCAPES.encode() in completed.stderr:
            # Newer versions of gh will not print a response with colour codes in
            # it unless told to, and nearly every CI log has some. Older versions
            # do not know the flag, so it is only sent when asked for. The codes
            # never reach a terminal: `clean_log` removes them.
            completed = self._run([*args, ALLOW_ESCAPES], repository)
        if completed.returncode != 0:
            detail = completed.stderr.decode("utf-8", errors="replace").strip()
            raise GitHubError(f"GitHub refused {repository}/{path}: {detail}")
        return completed.stdout.decode("utf-8", errors="replace")

    def _run(self, args: list[str], repository: str) -> subprocess.CompletedProcess[bytes]:
        """Run one ``gh`` command with this repository's credentials."""
        try:
            return subprocess.run(  # noqa: S603 - argument list, never a shell
                args,
                capture_output=True,
                timeout=TIMEOUT_SECONDS,
                check=False,
                env=self.environment(repository),
            )
        except FileNotFoundError as exc:
            raise GitHubError(f"{self.gh_binary!r} is not installed or not on PATH.") from exc
        except subprocess.SubprocessError as exc:
            raise GitHubError(f"{' '.join(args[:3])} failed: {exc}") from exc

    def json(self, repository: str, path: str) -> Any:  # noqa: ANN401 - decoded JSON
        """Fetch ``repos/{repository}/{path}`` and decode it.

        Raises:
            GitHubError: If the request failed or the body was not JSON.
        """
        body = self.text(repository, path)
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise GitHubError(f"GitHub sent something other than JSON for {path!r}.") from exc

    def file(self, repository: str, path: str) -> str | None:
        """Read a file from a repository's default branch.

        Returns:
            Its contents, or ``None`` when the repository has no such file.

        Raises:
            GitHubError: If the request failed for any other reason.
        """
        try:
            return self.text(
                repository, f"contents/{path}", accept="application/vnd.github.raw+json"
            )
        except GitHubError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise
