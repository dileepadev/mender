"""Tests for the agent interface and the Anthropic implementation.

The Anthropic agent runs through the real SDK, with only the network replaced.
No API key is required. Two things matter: that the SDK accepts the request the
agent makes, and that every way a call can end becomes the right ``Diagnosis``,
including the ones where there is no usable answer.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from tests.anthropic_api import FakeApi

from mender.classify import classify
from mender.diagnose.agent import (
    AgentError,
    Diagnosis,
    DiagnosisAgent,
    DiagnosisRequest,
    ProposedEdit,
    RegressionTest,
)
from mender.diagnose.anthropic_agent import (
    AnthropicAgent,
    _Edit,
    _RegressionTest,
    _Response,
)
from mender.models import PathError


def request_for(workspace: Path) -> DiagnosisRequest:
    """A minimal diagnosis request."""
    return DiagnosisRequest(
        classification=classify("E   ImportError: cannot import name 'x' from 'y'\n"),
        failing_output="boom\n",
        workspace=workspace,
        test_command="pytest",
    )


def agent_with(api: FakeApi, **options: Any) -> AnthropicAgent:
    """Build an agent whose requests go to a stand-in for the API."""
    return AnthropicAgent(client=api.client, **options)


ANSWER = _Response(
    root_cause="An incomplete rename.",
    confidence=0.9,
    edits=[_Edit(path="src/a.py", content="fixed\n")],
    regression_test=_RegressionTest(
        path="tests/test_a.py",
        content="def test_a(): pass\n",
        test_id="tests/test_a.py::test_a",
        rationale="fails before",
    ),
    notes="",
)


def test_the_anthropic_agent_satisfies_the_protocol() -> None:
    assert isinstance(AnthropicAgent(), DiagnosisAgent)


def test_a_model_answer_becomes_a_diagnosis(tmp_path: Path) -> None:
    # With the default settings on purpose. The SDK refuses to wait for an answer
    # as long as the default allows unless the request is streamed.
    diagnosis = agent_with(FakeApi(ANSWER)).diagnose(request_for(tmp_path))

    assert diagnosis.root_cause == "An incomplete rename."
    assert diagnosis.edits[0].path == "src/a.py"
    assert diagnosis.regression_test is not None
    assert diagnosis.regression_test.test_id == "tests/test_a.py::test_a"
    assert diagnosis.agent == "anthropic"


def test_the_request_uses_the_configured_model_and_effort(tmp_path: Path) -> None:
    api = FakeApi(ANSWER)

    agent_with(api, model="claude-opus-5", effort="max").diagnose(request_for(tmp_path))

    (request,) = api.requests
    assert request["model"] == "claude-opus-5"
    assert request["stream"] is True
    assert request["output_config"]["effort"] == "max"


def test_the_request_requires_a_structured_answer(tmp_path: Path) -> None:
    api = FakeApi(ANSWER)

    agent_with(api).diagnose(request_for(tmp_path))

    answer_format = api.requests[0]["output_config"]["format"]
    assert answer_format["type"] == "json_schema"
    assert answer_format["schema"]["additionalProperties"] is False
    assert {"root_cause", "confidence"} <= set(answer_format["schema"]["required"])


def test_cost_is_reported_from_token_usage(tmp_path: Path) -> None:
    diagnosis = agent_with(FakeApi(ANSWER)).diagnose(request_for(tmp_path))

    assert diagnosis.cost_usd == pytest.approx(10_000 * 5e-6 + 2_000 * 25e-6)


@pytest.mark.parametrize(
    ("stop_reason", "says"),
    [
        ("refusal", "declined"),
        ("max_tokens", "ran out of room"),
        ("model_context_window_exceeded", "too long"),
        ("schema_enforcement_failed", "required structure"),
        ("something_new", "no parseable diagnosis"),
    ],
)
def test_an_answer_that_ended_badly_is_an_abstention(
    tmp_path: Path, stop_reason: str, says: str
) -> None:
    # The answer itself is complete here, and still must not be used.
    diagnosis = agent_with(FakeApi(ANSWER, stop_reason=stop_reason)).diagnose(request_for(tmp_path))

    assert not diagnosis.has_fix
    assert diagnosis.confidence == 0.0
    assert says in diagnosis.root_cause


@pytest.mark.parametrize(
    ("text", "stop_reason"),
    [
        (ANSWER.model_dump_json()[:80], "max_tokens"),
        (ANSWER.model_dump_json()[:80], "end_turn"),
        ('{"root_cause": "x", "confidence": 7}', "end_turn"),
        ("", "end_turn"),
    ],
)
def test_an_unreadable_answer_still_counts_towards_the_budget(
    tmp_path: Path, text: str, stop_reason: str
) -> None:
    diagnosis = agent_with(FakeApi(text, stop_reason=stop_reason)).diagnose(request_for(tmp_path))

    assert not diagnosis.has_fix
    assert diagnosis.cost_usd > 0


@pytest.mark.parametrize("status", [400, 401, 429, 529])
def test_a_failed_call_is_an_agent_error(tmp_path: Path, status: int) -> None:
    with pytest.raises(AgentError, match="API call failed"):
        agent_with(FakeApi(status=status)).diagnose(request_for(tmp_path))


def test_no_credentials_is_an_agent_error_that_says_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in [name for name in os.environ if name.startswith("ANTHROPIC_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")

    with pytest.raises(AgentError, match="ant auth login"):
        AnthropicAgent().diagnose(request_for(tmp_path))


# --- Turning a proposal into a patch -----------------------------------------


def test_a_proposal_becomes_a_patch_against_the_workspace(workspace: Path) -> None:
    diagnosis = Diagnosis(
        root_cause="x",
        confidence=0.9,
        edits=[ProposedEdit(path="src/pkg/money.py", content="changed\n")],
    )

    patch = diagnosis.to_patch(workspace)

    assert patch.edits[0].before is not None
    assert patch.edits[0].after == "changed\n"


def test_a_regression_test_is_part_of_the_patch(workspace: Path) -> None:
    diagnosis = Diagnosis(
        root_cause="x",
        confidence=0.9,
        edits=[ProposedEdit(path="src/pkg/money.py", content="changed\n")],
        regression_test=RegressionTest(
            path="tests/test_new.py",
            content="def test_new(): pass\n",
            test_id="tests/test_new.py::test_new",
        ),
    )

    assert set(diagnosis.to_patch(workspace).paths) == {
        "src/pkg/money.py",
        "tests/test_new.py",
    }


def test_a_proposal_that_escapes_the_repository_is_refused(workspace: Path) -> None:
    diagnosis = Diagnosis(
        root_cause="x",
        confidence=0.9,
        edits=[ProposedEdit(path="../../.ssh/authorized_keys", content="key\n")],
    )

    with pytest.raises(PathError):
        diagnosis.to_patch(workspace)
