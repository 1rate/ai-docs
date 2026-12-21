import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import httpx

from app.core.config import settings
from app.schemas.message import LegalAnswer


class LlmCompletionError(ValueError):
    pass


@dataclass
class LlmCompletion:
    answer: LegalAnswer
    raw_request: dict[str, Any]
    raw_response: dict[str, Any]
    usage: Optional[dict[str, Any]]
    model_name: Optional[str]
    cost: Optional[Decimal]
    cost_currency: Optional[str]


@dataclass
class StreamToken:
    content: str


@dataclass
class StreamDone:
    raw_request: dict[str, Any]
    usage: Optional[dict[str, Any]]
    model_name: Optional[str]
    cost: Optional[Decimal]
    cost_currency: Optional[str]


# messages.cost is Numeric(12, 6)
MAX_COST = Decimal("999999.999999")


def _parse_cost(headers) -> tuple[Optional[Decimal], Optional[str]]:
    raw = headers.get("x-litellm-response-cost")
    if raw is None:
        return None, None
    try:
        cost = Decimal(raw)
    except InvalidOperation:
        return None, None
    if not cost.is_finite() or cost < 0 or cost > MAX_COST:
        return None, None
    return cost, "USD"


def _chat_request(
    *, system_prompt: str, user_prompt: str, stream: bool = False
) -> tuple[str, dict[str, str], dict[str, Any]]:
    if not settings.llm_api_key:
        raise LlmCompletionError("LLM_API_KEY is not configured")
    url = settings.llm_api_base.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.llm_api_key}",
        "Content-Type": "application/json",
    }
    request_body: dict[str, Any] = {
        "model": settings.llm_model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if stream:
        request_body["stream"] = True
        if settings.llm_stream_options_enabled:
            request_body["stream_options"] = {"include_usage": True}
    return url, headers, request_body


def _model_name(headers, payload: dict[str, Any]) -> Optional[str]:
    # LiteLLM restamps payload["model"] to the requested alias; the model id
    # header names the deployment that actually answered.
    return headers.get("x-litellm-model-id") or payload.get("model")


async def complete_legal_answer(*, system_prompt: str, user_prompt: str) -> LlmCompletion:
    url, headers, request_body = _chat_request(system_prompt=system_prompt, user_prompt=user_prompt)

    async with httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client:
        response = await client.post(url, headers=headers, json=request_body)

    if response.status_code >= 400:
        raise LlmCompletionError(
            f"LLM request failed: HTTP {response.status_code}: {response.text[:500]}"
        )

    payload = response.json()
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LlmCompletionError("Unexpected LLM response shape") from exc

    try:
        answer = LegalAnswer.model_validate_json(content)
    except Exception:
        try:
            answer = LegalAnswer.model_validate(json.loads(content))
        except Exception as exc:
            raise LlmCompletionError("LLM returned invalid LegalAnswer JSON") from exc

    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
    cost, cost_currency = _parse_cost(response.headers)
    return LlmCompletion(
        answer=answer,
        raw_request=request_body,
        raw_response=payload,
        usage=usage,
        model_name=_model_name(response.headers, payload),
        cost=cost,
        cost_currency=cost_currency,
    )


def _stream_delta(line: str) -> Optional[dict[str, Any]]:
    payload = line.removeprefix("data:").strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise LlmCompletionError("Unexpected LLM stream chunk") from exc


async def stream_legal_answer(
    *, system_prompt: str, user_prompt: str
) -> AsyncIterator[StreamToken | StreamDone]:
    url, headers, request_body = _chat_request(
        system_prompt=system_prompt, user_prompt=user_prompt, stream=True
    )

    usage: Optional[dict[str, Any]] = None
    payload_model: Optional[str] = None
    response_headers = httpx.Headers()
    async with (
        httpx.AsyncClient(timeout=settings.llm_timeout_seconds) as client,
        client.stream("POST", url, headers=headers, json=request_body) as response,
    ):
        response_headers = response.headers
        if response.status_code >= 400:
            body = (await response.aread()).decode("utf-8", "replace")
            raise LlmCompletionError(
                f"LLM request failed: HTTP {response.status_code}: {body[:500]}"
            )
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = _stream_delta(line)
            if payload is None:
                continue
            if isinstance(payload.get("usage"), dict):
                usage = payload["usage"]
            if payload.get("model"):
                payload_model = payload["model"]
            choices = payload.get("choices") or []
            if not choices:
                continue
            content = (choices[0].get("delta") or {}).get("content")
            if content:
                yield StreamToken(content=content)

    cost, cost_currency = _parse_cost(response_headers)
    yield StreamDone(
        raw_request=request_body,
        usage=usage,
        model_name=_model_name(response_headers, {"model": payload_model}),
        cost=cost,
        cost_currency=cost_currency,
    )
