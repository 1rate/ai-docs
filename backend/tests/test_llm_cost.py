from decimal import Decimal

import httpx
from app.services import llm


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
