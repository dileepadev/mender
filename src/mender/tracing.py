"""Recording every decision, prompt, and cost so it can be read back later.

The loop talks to :class:`Tracer` and never to an observability vendor, for the
same reason it talks to ``DiagnosisAgent`` and never to a model vendor. The
default records nothing. The Langfuse one is an optional extra, and has to be
asked for: what it sends includes source code and CI output, and that is not a
thing to start doing because a package happened to be installed.

Install it with ``uv sync --extra tracing``, set ``LANGFUSE_PUBLIC_KEY``,
``LANGFUSE_SECRET_KEY``, and ``LANGFUSE_BASE_URL``, and pass ``--trace langfuse``.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from typing import Any, Literal, Protocol, runtime_checkable

from mender.redaction import redact

type SpanKind = Literal["span", "agent", "tool", "generation", "guardrail", "evaluator"]


class TracingError(RuntimeError):
    """Raised when tracing was asked for and cannot be set up."""


class Span(Protocol):
    """One recorded step."""

    def update(
        self,
        *,
        output: Any = None,  # noqa: ANN401
        metadata: Mapping[str, Any] | None = None,
        usage: Mapping[str, int] | None = None,
        cost_usd: float | None = None,
    ) -> None:
        """Attach what the step produced."""
        ...


@runtime_checkable
class Tracer(Protocol):
    """Records the steps of a repair as a tree."""

    name: str

    def span(
        self,
        name: str,
        *,
        kind: SpanKind = "span",
        input: Any = None,  # noqa: A002, ANN401
        metadata: Mapping[str, Any] | None = None,
        model: str | None = None,
    ) -> AbstractContextManager[Span]:
        """Open a step. Steps opened inside it become its children."""
        ...

    def flush(self) -> None:
        """Deliver everything recorded so far."""
        ...


class _NullSpan:
    """Accepts updates and forgets them."""

    def update(
        self,
        *,
        output: Any = None,  # noqa: ANN401
        metadata: Mapping[str, Any] | None = None,
        usage: Mapping[str, int] | None = None,
        cost_usd: float | None = None,
    ) -> None:
        """Do nothing."""


class NullTracer:
    """Records nothing. The default."""

    name = "none"

    @contextmanager
    def span(
        self,
        name: str,
        *,
        kind: SpanKind = "span",
        input: Any = None,  # noqa: A002, ANN401
        metadata: Mapping[str, Any] | None = None,
        model: str | None = None,
    ) -> Iterator[Span]:
        """Yield a step that goes nowhere."""
        del name, kind, input, metadata, model
        yield _NullSpan()

    def flush(self) -> None:
        """Do nothing."""


class _LangfuseSpan:
    """Adapts a Langfuse observation to :class:`Span`."""

    def __init__(self, observation: Any) -> None:  # noqa: ANN401 - optional SDK
        self._observation = observation

    def update(
        self,
        *,
        output: Any = None,  # noqa: ANN401
        metadata: Mapping[str, Any] | None = None,
        usage: Mapping[str, int] | None = None,
        cost_usd: float | None = None,
    ) -> None:
        """Attach what the step produced, with credentials removed."""
        fields: dict[str, Any] = {}
        if output is not None:
            fields["output"] = redact(output)
        if metadata is not None:
            fields["metadata"] = redact(metadata)
        if usage is not None:
            fields["usage_details"] = dict(usage)
        if cost_usd is not None:
            fields["cost_details"] = {"total": cost_usd}
        self._observation.update(**fields)


class LangfuseTracer:
    """Sends each repair to Langfuse as one trace.

    The root is the repair. Classification, reproduction, each diagnosis, the
    policy check, and the proof are its children, and a model call is a
    ``generation`` inside the diagnosis that made it, with its tokens and cost.
    """

    name = "langfuse"

    def __init__(self, client: Any = None) -> None:  # noqa: ANN401 - optional SDK
        """Use an existing Langfuse client, or build one from the environment.

        Raises:
            TracingError: If the SDK is missing or its credentials are not set.
        """
        self._client = client if client is not None else _build_client()

    @contextmanager
    def span(
        self,
        name: str,
        *,
        kind: SpanKind = "span",
        input: Any = None,  # noqa: A002, ANN401
        metadata: Mapping[str, Any] | None = None,
        model: str | None = None,
    ) -> Iterator[Span]:
        """Open a Langfuse observation and make it the current one."""
        fields: dict[str, Any] = {"name": name, "as_type": kind}
        if input is not None:
            fields["input"] = redact(input)
        if metadata is not None:
            fields["metadata"] = redact(metadata)
        if model is not None:
            fields["model"] = model
        with self._client.start_as_current_observation(**fields) as observation:
            yield _LangfuseSpan(observation)

    def flush(self) -> None:
        """Deliver everything recorded so far."""
        self._client.flush()


def _build_client() -> Any:  # noqa: ANN401 - optional SDK
    """Build a Langfuse client from the environment, or say what is missing."""
    import os

    missing = [
        name for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY") if not os.environ.get(name)
    ]
    if missing:
        raise TracingError(f"Tracing to Langfuse needs {' and '.join(missing)} to be set.")
    try:
        from langfuse import Langfuse
    except ImportError as exc:
        raise TracingError(
            "The Langfuse SDK is not installed. Run `uv sync --extra tracing`."
        ) from exc
    return Langfuse()
