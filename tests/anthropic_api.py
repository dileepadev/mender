"""A stand-in for the Anthropic API, underneath the real SDK.

Only the network is replaced. The SDK still builds the request, refuses the ones
it considers unsafe to send, and puts the streamed answer back together, so a
request it would reject fails a test instead of the first real repair.
"""

from __future__ import annotations

import json
from typing import Any

import anthropic
import httpx2
from pydantic import BaseModel

INPUT_TOKENS = 10_000
OUTPUT_TOKENS = 2_000


class FakeApi:
    """Answers every Messages request with one streamed reply, and keeps the request."""

    def __init__(
        self,
        answer: BaseModel | str = "",
        *,
        stop_reason: str = "end_turn",
        status: int = 200,
    ) -> None:
        self.text = answer if isinstance(answer, str) else answer.model_dump_json()
        self.stop_reason = stop_reason
        self.status = status
        self.requests: list[dict[str, Any]] = []

    @property
    def client(self) -> anthropic.Anthropic:
        """A real SDK client whose requests end up here."""
        return anthropic.Anthropic(
            api_key="not-a-key",
            max_retries=0,
            http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(self._reply)),
        )

    def _reply(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        if self.status != httpx2.codes.OK:
            error = {"type": "api_error", "message": "the service said no"}
            return httpx2.Response(self.status, json={"type": "error", "error": error})
        return httpx2.Response(
            self.status,
            headers={"content-type": "text/event-stream"},
            text="".join(
                f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in self._events()
            ),
        )

    def _events(self) -> list[dict[str, Any]]:
        message = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": self.requests[-1]["model"],
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": 1},
        }
        block: list[dict[str, Any]] = [
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": self.text},
            },
            {"type": "content_block_stop", "index": 0},
        ]
        return [
            {"type": "message_start", "message": message},
            *(block if self.text else []),
            {
                "type": "message_delta",
                "delta": {"stop_reason": self.stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": OUTPUT_TOKENS},
            },
            {"type": "message_stop"},
        ]
