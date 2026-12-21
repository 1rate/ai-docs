import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import httpx

from app.core.config import settings
from app.schemas.message import LegalAnswer


class LlmCompletionError(RuntimeError):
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


async def complete_legal_answer(*, system_prompt: str, user_prompt: str) -> LlmCompletion:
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
    # LiteLLM restamps payload["model"] to the requested alias; the model id
    # header names the deployment that actually answered.
    model_name = response.headers.get("x-litellm-model-id") or payload.get("model")
    return LlmCompletion(
        answer=answer,
        raw_request=request_body,
        raw_response=payload,
        usage=usage,
        model_name=model_name,
        cost=cost,
        cost_currency=cost_currency,
    )
