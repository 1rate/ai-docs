import json

import pytest
from app.schemas.message import LegalAnswer
from app.services.stream_json import extract_answer_deltas
from pydantic import ValidationError


def _feed(text: str, chunk_size: int) -> str:
    state: dict = {}
    out: list[str] = []
    for start in range(0, len(text), chunk_size):
        buffer = text[: start + chunk_size]
        out.extend(extract_answer_deltas(buffer, state))
    return "".join(out)


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 7, 50])
def test_extracts_answer_across_arbitrary_chunk_boundaries(chunk_size: int) -> None:
    raw = json.dumps({"answer": "Статья 12: оплата труда", "citations": []}, ensure_ascii=False)

    assert _feed(raw, chunk_size) == "Статья 12: оплата труда"


def test_extracts_escaped_quotes_newlines_and_unicode_escapes() -> None:
    raw = json.dumps(
        {
            "answer": 'Он сказал "да"\n\tи \\u0022символ\\u0022 \u00a0конец',
            "citations": [],
        },
        ensure_ascii=True,
    )

    assert _feed(raw, 4) == 'Он сказал "да"\n\tи \\u0022символ\\u0022 \u00a0конец'


def test_unicode_escape_sequence_produces_decoded_char() -> None:
    raw = '{"answer": "\\u041f\\u0440\\u0438\\u0432\\u0435\\u0442"}'

    assert _feed(raw, 3) == "Привет"


def test_answer_key_not_first_and_garbage_after_string() -> None:
    raw = '{"citations": [], "answer": "ответ", "extra": "мусор"'

    assert _feed(raw, 5) == "ответ"


def test_empty_answer_emits_nothing() -> None:
    raw = '{"answer": "", "citations": []}'

    assert _feed(raw, 2) == ""


def test_invalid_json_is_caught_by_final_validation() -> None:
    raw = '{"answer": "начало", "citations": [ }'
    state: dict = {}
    deltas = extract_answer_deltas(raw, state)
    assert "".join(deltas) == "начало"
    with pytest.raises(ValidationError):
        LegalAnswer.model_validate_json(raw)


def test_incomplete_escape_is_not_emitted_until_complete() -> None:
    state: dict = {}
    assert extract_answer_deltas('{"answer": "abc\\', state) == list("abc")
    assert extract_answer_deltas('{"answer": "abc\\u00', state) == []
    assert extract_answer_deltas('{"answer": "abc\\u0410', state) == ["А"]


def test_surrogate_pair_emoji_decodes_across_chunk_boundaries() -> None:
    raw = json.dumps({"answer": "Привет 😀!", "citations": []}, ensure_ascii=True)
    assert "\\ud83d" in raw
    for chunk_size in range(1, 13):
        assert _feed(raw, chunk_size) == "Привет 😀!"


def test_nested_and_duplicate_answer_keys_use_top_level_last_value() -> None:
    raw = json.dumps(
        {
            "citations": [{"answer": "вложенный", "chunk_id": "x"}],
            "answer": "реальный",
        },
        ensure_ascii=False,
    )
    assert _feed(raw, 3) == "реальный"
