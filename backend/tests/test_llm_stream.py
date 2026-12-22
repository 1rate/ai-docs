import json
from decimal import Decimal

import httpx
import pytest
from app.core.config import settings
from app.services import llm
from app.services.llm import LlmCompletionError, StreamDone, StreamToken


class FakeStreamResponse:
    def __init__(self, *, lines, status_code=200, headers=None, body=b""):
        self._lines = lines
        self.status_code = status_code
        self.headers = httpx.Headers(headers or {})
        self._body = body

    async def aread(self) -> bytes:
        return self._body

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class FakeStreamContext:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *exc):
        return False


def _patch_http(monkeypatch, response, captured=None):
    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, method, url, *, headers=None, json=None):
            if captured is not None:
                captured["method"] = method
                captured["url"] = url
                captured["headers"] = headers
                captured["json"] = json
            return FakeStreamContext(response)

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(settings, "llm_api_key", "test-key")


def _sse(payload) -> str:
    if isinstance(payload, str):
        return f"data: {payload}"
    return f"data: {json.dumps(payload)}"


@pytest.mark.asyncio
async def test_stream_accumulates_tokens_usage_model_and_cost(monkeypatch) -> None:
    lines = [
        _sse({"choices": [{"delta": {"content": '{"answer": '}}], "model": "payload-model"}),
        _sse({"choices": [{"delta": {"content": '"ответ"'}}]}),
        _sse({"choices": [{"delta": {"content": "}"}}]}),
        "",
        _sse({"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2}}),
        _sse("[DONE]"),
    ]
    response = FakeStreamResponse(
        lines=lines,
        headers={
            "x-litellm-model-id": "deployment-7",
            "x-litellm-response-cost": "0.000123",
        },
    )
    captured: dict = {}
    _patch_http(monkeypatch, response, captured)

    items = [
        item async for item in llm.stream_legal_answer(system_prompt="sys", user_prompt="user")
    ]

    tokens = [item.content for item in items if isinstance(item, StreamToken)]
    assert "".join(tokens) == '{"answer": "ответ"}'
    (done,) = [item for item in items if isinstance(item, StreamDone)]
    assert done.usage == {"prompt_tokens": 7, "completion_tokens": 2}
    assert done.model_name == "deployment-7"
    assert done.cost == Decimal("0.000123")
    assert done.cost_currency == "USD"
    assert done.raw_request["stream"] is True
    assert done.raw_request["stream_options"] == {"include_usage": True}
    assert captured["json"]["stream"] is True
    assert captured["json"]["stream_options"] == {"include_usage": True}
    assert captured["url"].endswith("/chat/completions")


@pytest.mark.asyncio
async def test_stream_falls_back_to_payload_model_without_header(monkeypatch) -> None:
    lines = [
        _sse({"choices": [{"delta": {"content": '{"answer": "a"}'}}], "model": "payload-model"}),
        _sse("[DONE]"),
    ]
    _patch_http(monkeypatch, FakeStreamResponse(lines=lines))

    items = [
        item async for item in llm.stream_legal_answer(system_prompt="sys", user_prompt="user")
    ]

    (done,) = [item for item in items if isinstance(item, StreamDone)]
    assert done.model_name == "payload-model"
    assert done.cost is None and done.cost_currency is None


@pytest.mark.asyncio
async def test_stream_http_error_raises_completion_error(monkeypatch) -> None:
    response = FakeStreamResponse(lines=[], status_code=400, body=b'{"error": "bad request"}')
    _patch_http(monkeypatch, response)

    with pytest.raises(LlmCompletionError, match="HTTP 400"):
        [item async for item in llm.stream_legal_answer(system_prompt="sys", user_prompt="user")]


@pytest.mark.asyncio
async def test_stream_omits_stream_options_when_disabled(monkeypatch) -> None:
    monkeypatch.setattr(settings, "llm_stream_options_enabled", False)
    lines = [_sse({"choices": [{"delta": {"content": '{"answer": "a"}'}}]})]
    captured: dict = {}
    _patch_http(monkeypatch, FakeStreamResponse(lines=lines), captured)

    [item async for item in llm.stream_legal_answer(system_prompt="sys", user_prompt="user")]

    assert captured["json"]["stream"] is True
    assert "stream_options" not in captured["json"]


@pytest.mark.asyncio
async def test_stream_invalid_json_chunk_raises(monkeypatch) -> None:
    _patch_http(monkeypatch, FakeStreamResponse(lines=["data: not-json"]))

    with pytest.raises(LlmCompletionError):
        [item async for item in llm.stream_legal_answer(system_prompt="sys", user_prompt="user")]


@pytest.mark.asyncio
async def test_stream_non_object_json_chunk_raises_completion_error(monkeypatch) -> None:
    _patch_http(monkeypatch, FakeStreamResponse(lines=[_sse("[]")]))

    with pytest.raises(LlmCompletionError):
        [item async for item in llm.stream_legal_answer(system_prompt="sys", user_prompt="user")]


@pytest.mark.asyncio
async def test_stream_null_choice_raises_completion_error(monkeypatch) -> None:
    _patch_http(monkeypatch, FakeStreamResponse(lines=[_sse({"choices": [None]})]))

    with pytest.raises(LlmCompletionError):
        [item async for item in llm.stream_legal_answer(system_prompt="sys", user_prompt="user")]


@pytest.mark.asyncio
async def test_stream_non_dict_delta_is_ignored(monkeypatch) -> None:
    lines = [_sse({"choices": [{"delta": None}]}), _sse("[DONE]")]
    _patch_http(monkeypatch, FakeStreamResponse(lines=lines))

    items = [
        item async for item in llm.stream_legal_answer(system_prompt="sys", user_prompt="user")
    ]

    assert [item for item in items if isinstance(item, StreamToken)] == []
    assert len([item for item in items if isinstance(item, StreamDone)]) == 1
