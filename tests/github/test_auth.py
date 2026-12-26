"""Tests for GitHub App authentication, with a real key and a fake GitHub."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from mender.github import AppCredentials, GitHubError, InstallationTokens
from mender.github.auth import PERMISSIONS

NOW = 1_800_000_000


@pytest.fixture(scope="module")
def private_key(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A throwaway RSA key."""
    path = tmp_path_factory.mktemp("key") / "app.pem"
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "RSA", "-out", str(path)],
        check=True,
        capture_output=True,
    )
    return path


class FakeApi:
    """Answers the four requests an App makes, and remembers them."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, dict[str, Any] | None]] = []

    def __call__(self, method: str, path: str, bearer: str, body: dict[str, Any] | None) -> Any:
        """Return what GitHub would."""
        self.calls.append((method, path, bearer, body))
        if path.endswith("/installation"):
            return {"id": 42}
        if path.endswith("/access_tokens"):
            return {"token": f"token-{len(self.minted)}"}
        if path == "/app":
            return {"slug": "mender-bot"}
        return {"id": 7}

    @property
    def minted(self) -> list[dict[str, Any] | None]:
        """The body of every token request."""
        return [body for _, path, _, body in self.calls if path.endswith("/access_tokens")]


def decode(segment: str) -> bytes:
    """Decode one unpadded base64url segment."""
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def test_the_assertion_is_one_github_can_verify(private_key: Path, tmp_path: Path) -> None:
    tokens = InstallationTokens(AppCredentials("123", private_key), clock=lambda: NOW)

    header, claims, signature = tokens.assertion().split(".")

    assert json.loads(decode(header)) == {"alg": "RS256", "typ": "JWT"}
    assert json.loads(decode(claims)) == {"iat": NOW - 60, "exp": NOW + 540, "iss": "123"}
    public, signed = tmp_path / "public.pem", tmp_path / "signature"
    subprocess.run(
        ["openssl", "pkey", "-in", str(private_key), "-pubout", "-out", str(public)],
        check=True,
        capture_output=True,
    )
    signed.write_bytes(decode(signature))
    verified = subprocess.run(
        ["openssl", "dgst", "-sha256", "-verify", str(public), "-signature", str(signed)],
        input=f"{header}.{claims}".encode(),
        capture_output=True,
        check=False,
    )
    assert verified.returncode == 0, verified.stderr


def test_a_token_is_scoped_to_one_repository_and_what_a_repair_needs(private_key: Path) -> None:
    api = FakeApi()

    InstallationTokens(AppCredentials("1", private_key), transport=api).token("owner/repo")

    assert api.minted == [{"repositories": ["repo"], "permissions": PERMISSIONS}]


def test_mender_never_asks_to_edit_workflows_or_settings() -> None:
    """GitHub enforces this one even if every check in Mender failed."""
    assert set(PERMISSIONS) == {"actions", "contents", "issues", "metadata", "pull_requests"}
    assert PERMISSIONS["actions"] == "read"


def test_a_token_is_reused_until_shortly_before_it_expires(private_key: Path) -> None:
    api, now = FakeApi(), [float(NOW)]
    tokens = InstallationTokens(
        AppCredentials("1", private_key), transport=api, clock=lambda: now[0]
    )

    assert tokens.token("owner/repo") == tokens.token("owner/repo") == "token-1"
    now[0] += 3400
    assert tokens.token("owner/repo") == "token-2"


def test_two_repositories_never_share_a_token(private_key: Path) -> None:
    tokens = InstallationTokens(AppCredentials("1", private_key), transport=FakeApi())

    assert tokens.token("owner/one") != tokens.token("owner/two")


def test_commits_are_attributed_to_the_app(private_key: Path) -> None:
    api = FakeApi()
    tokens = InstallationTokens(AppCredentials("1", private_key), transport=api)

    bot = tokens.identity("owner/repo")

    assert bot.name == "mender-bot[bot]"
    assert bot.email == "7+mender-bot[bot]@users.noreply.github.com"
    assert tokens.identity("owner/repo") is bot


def test_a_key_that_cannot_sign_is_an_actionable_error(tmp_path: Path) -> None:
    key = tmp_path / "not-a-key.pem"
    key.write_text("hello", encoding="utf-8")

    with pytest.raises(GitHubError, match="must be the PEM"):
        InstallationTokens(AppCredentials("1", key)).assertion()


def test_a_missing_openssl_is_an_actionable_error(private_key: Path) -> None:
    tokens = InstallationTokens(
        AppCredentials("1", private_key), openssl_binary="definitely-not-installed"
    )

    with pytest.raises(GitHubError, match="definitely-not-installed"):
        tokens.assertion()
