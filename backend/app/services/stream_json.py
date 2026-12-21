"""Incremental extraction of the JSON string value of the top-level \"answer\" key.

Feeds on the growing raw LLM text and returns only newly completed characters,
so tokens can be sent to the client while the JSON is still incomplete.
Malformed fragments are not emitted: the final `LegalAnswer` validation reports
the error once the whole text arrived.
Duplicate top-level \"answer\" keys are not supported: streamed tokens follow
the first one, final JSON validation follows the last one.
"""

import re

_ANSWER_KEY = re.compile(r'"answer"\s*:\s*"')
_WHITESPACE = set(" \t\r\n")


def _skip_to_answer_value(buffer: str, pos: int) -> int | None:
    """Scan for a top-level \"answer\" key and return the index after its opening quote.

    Tracks JSON nesting so a nested or duplicate key never hijacks the stream.
    Returns None if the key is not complete yet in `buffer`.
    """
    depth = 0
    in_string = False
    escaped = False
    i = pos
    length = len(buffer)
    while i < length:
        char = buffer[i]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            i += 1
            continue
        if char == '"':
            if depth == 1:
                match = _ANSWER_KEY.match(buffer, i)
                if match is not None and not escaped:
                    return match.end()
                # A partial key at the end of the buffer: wait for more data.
                rest = buffer[i:]
                if _ANSWER_KEY.match(rest + "x") is not None:
                    return None
            in_string = True
            i += 1
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        i += 1
    return None


def extract_answer_deltas(buffer: str, state: dict) -> list[str]:
    """Return newly decoded characters of the top-level \"answer\" string value."""
    deltas: list[str] = []
    pos = state.get("pos", 0)
    if not state.get("started"):
        start = _skip_to_answer_value(buffer, pos)
        if start is None:
            return deltas
        state["started"] = True
        pos = start
    state["pos"] = pos

    while pos < len(buffer):
        char = buffer[pos]
        if char == '"':
            # End of the answer string: nothing more to extract.
            state["finished"] = True
            state["pos"] = pos
            return deltas
        if char != "\\":
            deltas.append(char)
            pos += 1
            state["pos"] = pos
            continue

        # Escape sequence: wait for the full sequence before emitting anything.
        if pos + 1 >= len(buffer):
            state["pos"] = pos
            return deltas
        escape = buffer[pos + 1]
        if escape == '"':
            deltas.append('"')
            pos += 2
            state["pos"] = pos
            continue
        if escape == "\\":
            deltas.append("\\")
            pos += 2
            state["pos"] = pos
            continue
        if escape == "/":
            deltas.append("/")
            pos += 2
            state["pos"] = pos
            continue
        if escape == "n":
            deltas.append("\n")
            pos += 2
            state["pos"] = pos
            continue
        if escape == "r":
            deltas.append("\r")
            pos += 2
            state["pos"] = pos
            continue
        if escape == "t":
            deltas.append("\t")
            pos += 2
            state["pos"] = pos
            continue
        if escape == "b":
            deltas.append("\b")
            pos += 2
            state["pos"] = pos
            continue
        if escape == "f":
            deltas.append("\f")
            pos += 2
            state["pos"] = pos
            continue
        if escape == "u":
            if pos + 6 > len(buffer):
                state["pos"] = pos
                return deltas
            try:
                code = int(buffer[pos + 2 : pos + 6], 16)
            except ValueError:
                return deltas
            if 0xD800 <= code <= 0xDBFF:
                # High surrogate: only a complete pair is a valid character.
                if pos + 12 > len(buffer):
                    state["pos"] = pos
                    return deltas
                if buffer[pos + 6 : pos + 8] != "\\u":
                    return deltas
                try:
                    low = int(buffer[pos + 8 : pos + 12], 16)
                except ValueError:
                    return deltas
                if not 0xDC00 <= low <= 0xDFFF:
                    return deltas
                deltas.append(chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)))
                pos += 12
                state["pos"] = pos
                continue
            if 0xDC00 <= code <= 0xDFFF:
                # Lone low surrogate: leave it to final validation.
                return deltas
            deltas.append(chr(code))
            pos += 6
            state["pos"] = pos
            continue
        # Unknown escape: leave it for the final JSON validation to report.
        return deltas
    return deltas
