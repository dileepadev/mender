"""Everything Mender asks GitHub for.

The webhook says a run failed and nothing more. This package fetches the rest —
the logs, the last commit that passed, the repository's own ``mender.yaml``, the
code at the failing commit — and holds the credentials it takes to do so.
"""

from mender.github.auth import AppCredentials, InstallationTokens
from mender.github.checkout import Checkout, checkout
from mender.github.client import (
    BotIdentity,
    GitHubClient,
    GitHubError,
    StaticToken,
    TokenSource,
)
from mender.github.logs import clean_log, select_steps
from mender.github.runs import (
    FailedJob,
    fetch_failed_jobs,
    fetch_run,
    last_green_commit,
    select_job,
)

__all__ = [
    "AppCredentials",
    "BotIdentity",
    "Checkout",
    "FailedJob",
    "GitHubClient",
    "GitHubError",
    "InstallationTokens",
    "StaticToken",
    "TokenSource",
    "checkout",
    "clean_log",
    "fetch_failed_jobs",
    "fetch_run",
    "last_green_commit",
    "select_job",
    "select_steps",
]
