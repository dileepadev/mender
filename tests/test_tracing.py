"""Tests for tracing, through the real Langfuse SDK with its network cut off."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from langfuse import Langfuse
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from tests.diagnose.test_agents import StubClient, StubResponse, agent_with, request_for
from tests.helpers import FakeRunner, result

from mender.config import MenderConfig
from mender.diagnose.anthropic_agent import _Edit, _Response
from mender.models import FailedRun
from mender.redaction import redact
from mender.repair import Repairer
from mender.report import Outcome
from mender.ship.publish import DryRunPublisher
from mender.tracing import LangfuseTracer, NullTracer, Tracer, TracingError

LINT = "src/pkg/money.py:1:8: F401 [*] `os` imported but unused\n"
TOKEN = "ghp_" + "a1B2" * 9


class Recorder:
    """A tracer, and what it sent."""

    def __init__(self) -> None:
        self.exporter = InMemorySpanExporter()
        self.client = Langfuse(
            public_key="pk-lf-test",
            secret_key="sk-lf-test",  # noqa: S106 - not a real key
            base_url="http://127.0.0.1:9",
            span_exporter=self.exporter,
        )
        self.tracer = LangfuseTracer(self.client)

    def spans(self) -> dict[str, ReadableSpan]:
        """Everything recorded so far, by name."""
        self.tracer.flush()
        return {span.name: span for span in self.exporter.get_finished_spans()}


@pytest.fixture(scope="module")
def shared_recorder() -> Iterator[Recorder]:
    """One client for the module: the SDK keeps one per public key."""
    recorder = Recorder()
    yield recorder
    recorder.client.shutdown()


@pytest.fixture
def recorder(shared_recorder: Recorder) -> Recorder:
    """A Langfuse client that exports to memory, with nothing in it yet."""
    shared_recorder.exporter.clear()
    return shared_recorder


def attributes(span: ReadableSpan) -> dict[str, Any]:
    """A span's attributes."""
    return dict(span.attributes or {})


def parent(span: ReadableSpan, spans: dict[str, ReadableSpan]) -> str | None:
    """The name of a span's parent."""
    if span.parent is None:
        return None
    return next(
        name
        for name, other in spans.items()
        if other.context is not None and other.context.span_id == span.parent.span_id
    )


def test_one_repair_is_one_trace_with_the_cost_inside_it(
    recorder: Recorder, workspace: Path, config: MenderConfig, tmp_path: Path
) -> None:
    source = workspace / "src" / "pkg" / "money.py"
    fixed = source.read_text()
    source.write_text(f"import os\n{fixed}", encoding="utf-8")

    def handle(command: str, _: Path) -> Any:
        failing = command == "run-lint" and "import os" in source.read_text()
        return result(command, exit_code=int(failing), stdout=LINT if failing else "")

    answer = _Response(
        root_cause="An unused import.",
        confidence=0.95,
        edits=[_Edit(path="src/pkg/money.py", content=fixed)],
    )
    report = Repairer(
        config,
        runner=FakeRunner(handle),
        agent=agent_with(StubClient(StubResponse(answer)), tracer=recorder.tracer),
        publisher=DryRunPublisher(tmp_path / "out"),
        tracer=recorder.tracer,
    ).repair(FailedRun(repository="owner/repo", commit="a1b2c3d", logs=LINT), workspace)

    assert report.outcome is Outcome.SHIPPED, report.reason
    spans = recorder.spans()
    assert {name: parent(span, spans) for name, span in spans.items()} == {
        "repair-failed-run": None,
        "classify-failure": "repair-failed-run",
        "reproduce-failure": "repair-failed-run",
        "diagnose-failure": "repair-failed-run",
        "propose-fix": "diagnose-failure",
        "check-policy": "repair-failed-run",
        "prove-fix": "repair-failed-run",
    }

    generation = attributes(spans["propose-fix"])
    assert generation["langfuse.observation.type"] == "generation"
    assert generation["langfuse.observation.model.name"].startswith("claude-")
    assert json.loads(generation["langfuse.observation.usage_details"]) == {
        "input": 10_000,
        "output": 2_000,
    }
    assert json.loads(generation["langfuse.observation.cost_details"]) == {"total": report.cost_usd}
    assert "imported but unused" in generation["langfuse.observation.input"]
    assert "An unused import." in generation["langfuse.observation.output"]

    root = attributes(spans["repair-failed-run"])
    assert json.loads(root["langfuse.observation.metadata.outcome"]) == "shipped"


def test_credentials_in_a_log_do_not_leave_the_machine(recorder: Recorder) -> None:
    with recorder.tracer.span(
        "step", input={"logs": f"token={TOKEN}"}, metadata={"list": [TOKEN]}
    ) as span:
        span.update(output=f"Bearer {TOKEN}", metadata={"nested": {"key": TOKEN}})

    sent = json.dumps(attributes(recorder.spans()["step"]))

    assert TOKEN not in sent
    assert "[REDACTED]" in sent


@pytest.mark.parametrize(
    "secret",
    [
        TOKEN,
        "github_pat_" + "a1B2" * 10,
        "sk-ant-api03-" + "a1B2" * 10,
        "AKIA" + "ABCD" * 4,
        "eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiIxMjM0NSJ9.c2lnbmF0dXJlLWhlcmU",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE\nabc\n-----END RSA PRIVATE KEY-----",
        "-----BEGIN PRIVATE KEY-----\nMIIE the log was cut off here",
    ],
)
def test_anything_shaped_like_a_credential_is_redacted(secret: str) -> None:
    assert redact(f"before {secret}") == "before [REDACTED]"


def test_ordinary_text_is_left_alone() -> None:
    text = "ImportError: cannot import name 'sk' from 'ghp' at commit " + "a" * 40

    assert redact({"a": [text, 1, None]}) == {"a": [text, 1, None]}


def test_a_model_call_that_raises_is_still_recorded(recorder: Recorder, tmp_path: Path) -> None:
    class Failing(StubClient):
        def parse(self, **kwargs: Any) -> StubResponse:
            raise RuntimeError("connection lost")

    agent = agent_with(Failing(StubResponse(None)), tracer=recorder.tracer)

    with pytest.raises(RuntimeError):
        agent.diagnose(request_for(tmp_path))

    assert "propose-fix" in recorder.spans()


def test_nothing_is_recorded_unless_asked_for() -> None:
    tracer = NullTracer()

    with tracer.span("step", input="secret") as span:
        span.update(output="secret")
    tracer.flush()

    assert isinstance(tracer, Tracer)


def test_missing_credentials_are_named(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")

    with pytest.raises(TracingError, match="LANGFUSE_PUBLIC_KEY to be set"):
        LangfuseTracer()
