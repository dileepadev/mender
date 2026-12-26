"""Taking credentials out of text before anybody else gets to read it.

CI providers mask the secrets they know about. This is for the ones they do not:
a key a test generated, or one that was pasted into a fixture. A log Mender quotes
ends up in an issue that may be public, in a prompt, or in a trace, and by then
it is too late to take it back.

A pattern only recognises what it was written for. This lowers the odds of a leak.
It does not make a log safe to publish.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_SECRETS = re.compile(
    r"(?:gh[pousr]_|github_pat_)\w{20,}"
    r"|sk-(?:ant-|lf-|proj-)?[\w-]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)


def redact(value: Any) -> Any:  # noqa: ANN401 - traces carry arbitrary JSON
    """Replace anything shaped like a credential, at any depth.

    Args:
        value: Text, or JSON-like data holding text.

    Returns:
        The same shape, with each credential replaced.
    """
    if isinstance(value, str):
        return _SECRETS.sub("[REDACTED]", value)
    if isinstance(value, Mapping):
        return {key: redact(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [redact(item) for item in value]
    return value
