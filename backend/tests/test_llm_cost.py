import json
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.core.config import settings
from app.services import llm


class FakeResponse:
    def __init__(self, *, headers: dict[str, str] | None = None, model: str = "gpt-test"):
        self.status_code = 200
        self.headers = httpx.Headers(headers or {})
        self.text = ""
        self._payload: dict[str, Any] = {
            "model": model,
            "choices": [{"message": {"content": json.dumps({"answer": "ответ", "citations": []})}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }

    def json(self) -> dict[str, Any]:
        return self._payload


def _patch_http(monkeypatch, response: FakeResponse, captured: dict[str, Any] | None = None):
    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, *, headers=None, json=None):
            if captured is not None:
                captured["url"] = url
                captured["headers"] = headers
                captured["json"] = json
            return response

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(settings, "llm_api_key", "test-key")


@pytest.mark.asyncio
async def test_complete_legal_answer_parses_cost_and_model(monkeypatch) -> None:
    response = FakeResponse(
        headers={
            "x-litellm-response-cost": "0.000214",
            "x-litellm-model-id": "deployment-42",
        },
        model="deepseek/deepseek-v4.1-flash-1214-free",
    )
    _patch_http(monkeypatch, response)

    completion = await llm.complete_legal_answer(system_prompt="sys", user_prompt="user")

    assert completion.cost == Decimal("0.000214")
    assert completion.cost_currency == "USD"
    # The deployment id header wins over the payload alias LiteLLM restamps.
    assert completion.model_name == "deployment-42"
    assert completion.answer.answer == "ответ"
    assert completion.usage == {"prompt_tokens": 4, "completion_tokens": 2}
    assert completion.raw_request["model"] == settings.llm_model
    assert completion.raw_response["model"] == "deepseek/deepseek-v4.1-flash-1214-free"


@pytest.mark.asyncio
async def test_complete_legal_answer_falls_back_to_payload_model(monkeypatch) -> None:
    response = FakeResponse(model="deepseek/deepseek-v4.1-flash-1214-free")
    _patch_http(monkeypatch, response)

    completion = await llm.complete_legal_answer(system_prompt="sys", user_prompt="user")

    assert completion.model_name == "deepseek/deepseek-v4.1-flash-1214-free"
    assert completion.model_name != settings.llm_model


@pytest.mark.asyncio
async def test_complete_legal_answer_missing_cost_header(monkeypatch) -> None:
    _patch_http(monkeypatch, FakeResponse())

    completion = await llm.complete_legal_answer(system_prompt="sys", user_prompt="user")

    assert completion.cost is None
    assert completion.cost_currency is None


@pytest.mark.asyncio
async def test_complete_legal_answer_invalid_cost_header(monkeypatch) -> None:
    _patch_http(monkeypatch, FakeResponse(headers={"x-litellm-response-cost": "not-a-number"}))

    completion = await llm.complete_legal_answer(system_prompt="sys", user_prompt="user")

    assert completion.cost is None
    assert completion.cost_currency is None


def test_parse_cost_headers() -> None:
    assert llm._parse_cost(httpx.Headers({"x-litellm-response-cost": "0.5"})) == (
        Decimal("0.5"),
        "USD",
    )
    assert llm._parse_cost(httpx.Headers({})) == (None, None)
    assert llm._parse_cost(httpx.Headers({"x-litellm-response-cost": "bad"})) == (
        None,
        None,
    )
    for bad in ("NaN", "Infinity", "1e999", "-0.01"):
        assert llm._parse_cost(httpx.Headers({"x-litellm-response-cost": bad})) == (
            None,
            None,
        )
