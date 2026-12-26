"""Authenticating as a GitHub App, with no more access than a repair needs.

An App signs a short-lived assertion with its private key and exchanges it for a
token. The exchange is where least privilege happens: each token is asked for
one repository and five permissions, whatever the installation was granted. None
of them can edit a workflow file — GitHub requires a separate permission for
that, and Mender never asks for it.

Signing is delegated to the ``openssl`` binary, so the private key is read by one
well-known tool and there is no cryptography package to install.
"""

from __future__ import annotations

import base64
import json
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from mender.github.client import BotIdentity, GitHubError, valid_repository

API_URL = "https://api.github.com"
TIMEOUT_SECONDS = 30
ASSERTION_LIFETIME_SECONDS = 540
EXPIRY_MARGIN_SECONDS = 300
TOKEN_LIFETIME_SECONDS = 3600

PERMISSIONS: dict[str, str] = {
    "actions": "read",
    "contents": "write",
    "issues": "write",
    "metadata": "read",
    "pull_requests": "write",
}
"""What each token may do. ``workflows`` is absent, and must stay absent."""

type Transport = Callable[[str, str, str, dict[str, Any] | None], Any]
"""Sends ``(method, path, bearer, body)`` and returns decoded JSON."""


class AppCredentials(NamedTuple):
    """A GitHub App's identifier and the file holding its private key."""

    app_id: str
    private_key: Path


class _Issued(NamedTuple):
    """A token and when to stop using it."""

    value: str
    stale_at: float


class InstallationTokens:
    """Mints one token per repository, and replaces each before it expires."""

    def __init__(
        self,
        credentials: AppCredentials,
        *,
        transport: Transport | None = None,
        clock: Callable[[], float] = time.time,
        openssl_binary: str = "openssl",
    ) -> None:
        """Store the App's credentials.

        Args:
            credentials: The App's identifier and private key file.
            transport: Sends API requests. Overridable for testing.
            clock: The current time, in seconds since the epoch.
            openssl_binary: OpenSSL executable.
        """
        self.credentials = credentials
        self._transport = transport or _send
        self._clock = clock
        self._openssl = openssl_binary
        self._issued: dict[str, _Issued] = {}
        self._bot: BotIdentity | None = None

    def token(self, repository: str) -> str:
        """Return a token good for this repository and nothing else.

        Raises:
            GitHubError: If the App is not installed there, or the key is bad.
        """
        name = valid_repository(repository)
        issued = self._issued.get(name)
        if issued is None or issued.stale_at <= self._clock():
            assertion = self.assertion()
            installation = self._transport("GET", f"/repos/{name}/installation", assertion, None)
            granted = self._transport(
                "POST",
                f"/app/installations/{int(installation['id'])}/access_tokens",
                assertion,
                {"repositories": [name.split("/", 1)[1]], "permissions": PERMISSIONS},
            )
            issued = _Issued(
                str(granted["token"]),
                self._clock() + TOKEN_LIFETIME_SECONDS - EXPIRY_MARGIN_SECONDS,
            )
            self._issued[name] = issued
        return issued.value

    def identity(self, repository: str) -> BotIdentity:
        """Return the App's own bot account, as GitHub attributes commits to it."""
        if self._bot is None:
            slug = str(self._transport("GET", "/app", self.assertion(), None)["slug"])
            login = f"{slug}[bot]"
            account = self._transport(
                "GET", f"/users/{slug}%5Bbot%5D", self.token(repository), None
            )
            self._bot = BotIdentity(login, f"{int(account['id'])}+{login}@users.noreply.github.com")
        return self._bot

    def assertion(self) -> str:
        """Sign the short-lived JWT that proves this process holds the key.

        Raises:
            GitHubError: If the key cannot be read or OpenSSL cannot sign with it.
        """
        now = int(self._clock())
        claims = {
            # Backdated a minute: GitHub rejects an assertion from the future,
            # and clocks drift.
            "iat": now - 60,
            "exp": now + ASSERTION_LIFETIME_SECONDS,
            "iss": self.credentials.app_id,
        }
        signed = f"{_encode({'alg': 'RS256', 'typ': 'JWT'})}.{_encode(claims)}"
        try:
            completed = subprocess.run(  # noqa: S603 - argument list, never a shell
                [self._openssl, "dgst", "-sha256", "-sign", str(self.credentials.private_key)],
                input=signed.encode("ascii"),
                capture_output=True,
                timeout=TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitHubError(f"Could not run {self._openssl!r} to sign: {exc}") from exc
        if completed.returncode != 0:
            raise GitHubError(
                f"Could not sign with {self.credentials.private_key}. It must be the PEM "
                f"private key downloaded from the GitHub App's settings."
            )
        return f"{signed}.{_base64url(completed.stdout)}"


def _base64url(raw: bytes) -> str:
    """Encode bytes the way a JWT wants them: URL-safe and unpadded."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _encode(data: dict[str, Any]) -> str:
    """Encode one JSON segment of a JWT."""
    return _base64url(json.dumps(data, separators=(",", ":")).encode("utf-8"))


def _send(method: str, path: str, bearer: str, body: dict[str, Any] | None) -> Any:  # noqa: ANN401
    """Send one request to the GitHub API."""
    request = urllib.request.Request(  # noqa: S310 - API_URL is a constant https URL
        f"{API_URL}{path}",
        method=method,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
            "User-Agent": "mender",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        with exc:
            raise GitHubError(f"GitHub refused {method} {path}: HTTP {exc.code}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise GitHubError(f"{method} {path} failed: {exc}") from exc
