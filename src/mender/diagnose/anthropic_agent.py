"""A diagnosis agent backed by the Anthropic Messages API.

The SDK is an optional dependency and is imported lazily, so Mender's own test
suite — and every deterministic path through the repair loop — runs without it
installed and without an API key present.

Install it with ``uv sync --extra agent``, and set ``ANTHROPIC_API_KEY`` or sign
in with ``ant auth login``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, Field, ValidationError

from mender.diagnose.agent import (
    AgentError,
    Diagnosis,
    DiagnosisRequest,
    ProposedEdit,
    RegressionTest,
)
from mender.diagnose.prompt import SYSTEM_PROMPT, build_user_message
from mender.tracing import NullTracer, Tracer

if TYPE_CHECKING:  # pragma: no cover - import only for type checking
    from anthropic import Anthropic

type Effort = Literal["low", "medium", "high", "xhigh", "max"]

DEFAULT_MODEL = "claude-opus-5"
DEFAULT_MAX_TOKENS = 32_000
DEFAULT_EFFORT: Effort = "high"

PRICE_PER_INPUT_TOKEN = 5.00 / 1_000_000
PRICE_PER_OUTPUT_TOKEN = 25.00 / 1_000_000
"""Claude Opus 5 list pricing, in US dollars per token.

Used to report what a repair cost in the evidence package. Override both when
pointing the agent at a different model.
"""


class _Edit(BaseModel):
    """One file the model wants to write, in full."""

    path: str
    content: str


class _RegressionTest(BaseModel):
    """The test the model wrote to prove its fix."""

    path: str
    content: str
    test_id: str
    rationale: str


class _Response(BaseModel):
    """The structured answer the model is required to return."""

    root_cause: str
    confidence: Annotated[float, Field(ge=0.0, le=1.0)]
    edits: list[_Edit] = Field(default_factory=list)
    regression_test: _RegressionTest | None = None
    notes: str = ""


_UNPARSEABLE = "The model returned no parseable diagnosis."
_UNUSABLE = {
    "refusal": (
        "The model declined to answer. This most often means the log contents "
        "tripped a safety classifier; a human should read the run directly."
    ),
    "max_tokens": (
        "The model ran out of room before it finished its answer. A partial patch "
        "is not a patch, so nothing it wrote was used."
    ),
    "model_context_window_exceeded": (
        "The failure and the code around it were too long for the model to read "
        "and still answer, so nothing it wrote was used."
    ),
    "schema_enforcement_failed": (
        "The model's answer did not have the required structure, so nothing it wrote was used."
    ),
}
"""What to say about an answer that ended any way but normally."""


class AnthropicAgent:
    """Diagnoses a reproduced failure using a Claude model."""

    name = "anthropic"

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        effort: Effort = DEFAULT_EFFORT,
        client: Anthropic | None = None,
        input_price: float = PRICE_PER_INPUT_TOKEN,
        output_price: float = PRICE_PER_OUTPUT_TOKEN,
        tracer: Tracer | None = None,
    ) -> None:
        """Configure the model and, optionally, an existing client.

        Args:
            model: The Claude model ID to diagnose with.
            max_tokens: Output cap. Whole files come back here, so this is
                generous by default. The answer is streamed, because the SDK
                refuses to wait for one this long in a single response.
            effort: Thinking depth — ``low`` through ``max``.
            client: A pre-built ``anthropic.Anthropic``. Constructed on first
                use when omitted, which is what defers the import and the
                credential lookup.
            input_price: Dollars per input token, for cost reporting.
            output_price: Dollars per output token, for cost reporting.
            tracer: Records the prompt, the answer, and what it cost.
        """
        self.model = model
        self.max_tokens = max_tokens
        self.effort = effort
        self.input_price = input_price
        self.output_price = output_price
        self.tracer: Tracer = tracer or NullTracer()
        self._client = client

    def diagnose(self, request: DiagnosisRequest) -> Diagnosis:
        """Ask the model for a root cause and a minimal patch.

        Args:
            request: The assembled diagnosis packet.

        Returns:
            The model's diagnosis. A refusal, an answer that was cut off, or one
            the schema rejects comes back as a zero-edit diagnosis rather than an
            exception: an unusable answer is an abstention, which the loop
            already handles. It still carries what the call cost.

        Raises:
            AgentError: If the SDK is missing, nobody is signed in, or the API
                call itself fails.
        """
        client = self._ensure_client()
        anthropic = _import_sdk()

        message = build_user_message(request)
        with self.tracer.span(
            "propose-fix",
            kind="generation",
            model=self.model,
            input=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": message},
            ],
            metadata={"effort": self.effort, "max_tokens": self.max_tokens},
        ) as generation:
            try:
                with client.messages.stream(
                    model=self.model,
                    max_tokens=self.max_tokens,
                    system=SYSTEM_PROMPT,
                    output_config={
                        "effort": self.effort,
                        "format": {
                            "type": "json_schema",
                            "schema": anthropic.transform_schema(_Response),
                        },
                    },
                    messages=[{"role": "user", "content": message}],
                ) as stream:
                    response = stream.get_final_message()
            except anthropic.APIError as exc:
                raise AgentError(f"The Anthropic API call failed: {exc}") from exc
            except TypeError as exc:
                # What the SDK raises, before sending anything, when it finds no
                # credentials. Any other TypeError is a bug and stays one.
                if "authentication" not in str(exc):
                    raise
                raise AgentError(
                    "No Anthropic credentials were found. Run `ant auth login`, or set "
                    "ANTHROPIC_API_KEY."
                ) from exc
            cost = self._cost(response)
            stop_reason = str(response.stop_reason)
            parsed = _parse(response) if stop_reason == "end_turn" else None
            generation.update(
                output=_answer(response, parsed),
                usage=_usage(response),
                cost_usd=cost,
                metadata={"stop_reason": stop_reason},
            )

        if parsed is None:
            return Diagnosis(
                root_cause=_UNUSABLE.get(stop_reason, _UNPARSEABLE),
                confidence=0.0,
                agent=self.name,
                cost_usd=cost,
            )

        return Diagnosis(
            root_cause=parsed.root_cause,
            confidence=parsed.confidence,
            edits=[ProposedEdit(path=e.path, content=e.content) for e in parsed.edits],
            regression_test=(
                RegressionTest(
                    path=parsed.regression_test.path,
                    content=parsed.regression_test.content,
                    test_id=parsed.regression_test.test_id,
                    rationale=parsed.regression_test.rationale,
                )
                if parsed.regression_test is not None
                else None
            ),
            agent=self.name,
            cost_usd=cost,
            notes=parsed.notes,
        )

    def _ensure_client(self) -> Anthropic:
        """Return the client, building one on first use."""
        if self._client is None:
            self._client = _import_sdk().Anthropic()
        return self._client

    def _cost(self, response: Any) -> float:  # noqa: ANN401
        """Price one exchange from its reported token usage."""
        usage = _usage(response)
        return round(usage["input"] * self.input_price + usage["output"] * self.output_price, 6)


def _usage(response: Any) -> dict[str, int]:  # noqa: ANN401 - optional SDK
    """Read the token counts off a response."""
    usage = getattr(response, "usage", None)
    return {
        "input": getattr(usage, "input_tokens", 0) or 0,
        "output": getattr(usage, "output_tokens", 0) or 0,
    }


def _parse(response: Any) -> _Response | None:  # noqa: ANN401 - optional SDK
    """Read the structured answer, which is the last text the model wrote.

    The SDK can do this while it streams, but it raises on a cut-off answer and
    takes the token counts down with it. What a failed call cost still counts
    towards the budget.
    """
    texts = [block.text for block in response.content if block.type == "text"]
    if not texts:
        return None
    try:
        return _Response.model_validate_json(texts[-1])
    except ValidationError:
        return None


def _answer(response: Any, parsed: _Response | None) -> dict[str, Any]:  # noqa: ANN401
    """Collect what the model said, including any thinking it returned."""
    thinking = [
        block.thinking
        for block in getattr(response, "content", None) or []
        if getattr(block, "type", "") == "thinking" and getattr(block, "thinking", "")
    ]
    answer: dict[str, Any] = {
        "role": "assistant",
        "content": parsed.model_dump(mode="json") if parsed is not None else None,
    }
    if thinking:
        answer["thinking"] = "\n\n".join(thinking)
    return answer


def _import_sdk() -> Any:  # noqa: ANN401
    """Import the Anthropic SDK, with an actionable message when it is absent."""
    try:
        import anthropic
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise AgentError(
            "The Anthropic SDK is not installed. Run `uv sync --extra agent`, or "
            "use the heuristic agent with --agent heuristic."
        ) from exc
    return anthropic
