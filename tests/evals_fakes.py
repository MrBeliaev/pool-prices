"""Fakes for the judge: its judgement and a Messages API without streaming."""

import json
from typing import Any

import httpx2
from anthropic import AsyncAnthropic

from evals.judge import CRITERIA, Judged, Judgement
from tests.assistant_fakes import KEY


def judgement_json(**verdicts: str) -> str:
    """Every criterion is "yes" unless given."""
    marks = {
        name: {"reason": f"because of {name}", "verdict": verdicts.get(name, "yes")}
        for name in CRITERIA
    }
    return json.dumps(marks)


def judged(**verdicts: str) -> Judged:
    return Judged(judgement=Judgement.model_validate_json(judgement_json(**verdicts)))


class FakeJudgeApi:
    """Plays messages in order. A number is an HTTP error with this status."""

    def __init__(self, *script: dict[str, Any] | int) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        step = self.script.pop(0)
        if isinstance(step, int):
            error = {"type": "api_error", "message": "broken"}
            return httpx2.Response(step, json={"type": "error", "error": error})
        return httpx2.Response(200, json=step)

    def client(self) -> AsyncAnthropic:
        transport = httpx2.MockTransport(self)
        return AsyncAnthropic(
            api_key=KEY, http_client=httpx2.AsyncClient(transport=transport), max_retries=0
        )
