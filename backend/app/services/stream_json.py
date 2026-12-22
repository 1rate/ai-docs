"""Incremental extraction of the JSON string value of the top-level "answer" key.

Feeds on the raw LLM text and returns only newly completed characters, so
tokens can be sent to the client while the JSON is still incomplete.
Malformed fragments are not emitted: the final `LegalAnswer` validation reports
the error once the whole text arrived.
Duplicate top-level "answer" keys are not supported: streamed tokens follow
the first one, final JSON validation follows the last one.
"""

_ANSWER_KEY = '"answer"'
_WHITESPACE = set(" \t\r\n")
_SIMPLE_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "b": "\b",
    "f": "\f",
}


def _match_answer_key(text: str, start: int) -> tuple[int, int]:
    """Match `"answer"\\s*:\\s*"` at `start`.

    Returns (1, consumed length) on a full match, (0, 0) when more characters
    are needed, and (-1, 0) when the text at `start` is not an answer key.
    """
    pos = start
    length = len(text)
    for expected in _ANSWER_KEY:
        if pos >= length:
            return 0, 0
        if text[pos] != expected:
            return -1, 0
        pos += 1
    while pos < length and text[pos] in _WHITESPACE:
        pos += 1
    if pos >= length:
        return 0, 0
    if text[pos] != ":":
        return -1, 0
    pos += 1
    while pos < length and text[pos] in _WHITESPACE:
        pos += 1
    if pos >= length:
        return 0, 0
    if text[pos] != '"':
        return -1, 0
    return 1, pos + 1 - start


class AnswerDeltaExtractor:
    """Stateful, single-pass extractor over a streamed JSON document.

    The raw text is kept as chunks and joined only when `raw_text` is read, and
    every incoming character is scanned once.
    """

    def __init__(self) -> None:
        self._raw_chunks: list[str] = []
        self._pending = ""
        self._seen = 0
        self._depth = 0
        self._in_string = False
        self._escaped = False
        self._started = False
        self._finished = False
        self._malformed = False

    @property
    def raw_text(self) -> str:
        return "".join(self._raw_chunks)

    def feed(self, text: str) -> list[str]:
        """Consume the next appended chunk of raw JSON text."""
        if not text:
            return []
        self._raw_chunks.append(text)
        self._seen += len(text)
        if self._finished or self._malformed:
            return []
        self._pending += text
        if not self._started and not self._find_answer_start():
            return []
        return self._decode_answer()

    def feed_buffer(self, buffer: str) -> list[str]:
        """Consume a growing full-buffer view (`extract_answer_deltas` contract).

        The common prefix already seen is skipped; only the new suffix is fed.
        If the caller rewrote the unfinished tail, the pending fragment is taken
        from the buffer again so the final text still decodes.
        """
        pending_start = self._seen - len(self._pending)
        if (
            len(buffer) >= self._seen
            and buffer[pending_start : pending_start + len(self._pending)] == self._pending
        ):
            new_text = buffer[self._seen :]
        else:
            self._pending = buffer[pending_start:] if pending_start <= len(buffer) else ""
            self._seen = len(buffer)
            if self._finished or self._malformed:
                return []
            if not self._started and not self._find_answer_start():
                return []
            return self._decode_answer()
        return self.feed(new_text)

    def _find_answer_start(self) -> bool:
        pending = self._pending
        i = 0
        length = len(pending)
        while i < length:
            char = pending[i]
            if self._in_string:
                if self._escaped:
                    self._escaped = False
                elif char == "\\":
                    self._escaped = True
                elif char == '"':
                    self._in_string = False
                i += 1
                continue
            if char == '"':
                if self._depth == 1:
                    verdict, consumed = _match_answer_key(pending, i)
                    if verdict == 0:
                        self._pending = pending[i:]
                        return False
                    if verdict == 1:
                        self._pending = pending[i + consumed :]
                        self._started = True
                        return True
                self._in_string = True
                i += 1
                continue
            if char == "{":
                self._depth += 1
            elif char == "}":
                self._depth -= 1
            i += 1
        self._pending = ""
        return False

    def _decode_answer(self) -> list[str]:
        deltas: list[str] = []
        text = self._pending
        i = 0
        length = len(text)
        while i < length:
            char = text[i]
            if char == '"':
                self._finished = True
                self._pending = ""
                return deltas
            if char != "\\":
                deltas.append(char)
                i += 1
                continue
            if i + 1 >= length:
                break
            escape = text[i + 1]
            simple = _SIMPLE_ESCAPES.get(escape)
            if simple is not None:
                deltas.append(simple)
                i += 2
                continue
            if escape != "u":
                self._malformed = True
                break
            if i + 6 > length:
                break
            try:
                code = int(text[i + 2 : i + 6], 16)
            except ValueError:
                self._malformed = True
                break
            if 0xD800 <= code <= 0xDBFF:
                # High surrogate: only a complete pair is a valid character.
                if i + 12 > length:
                    break
                if text[i + 6 : i + 8] != "\\u":
                    self._malformed = True
                    break
                try:
                    low = int(text[i + 8 : i + 12], 16)
                except ValueError:
                    self._malformed = True
                    break
                if not 0xDC00 <= low <= 0xDFFF:
                    self._malformed = True
                    break
                deltas.append(chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)))
                i += 12
                continue
            if 0xDC00 <= code <= 0xDFFF:
                # Lone low surrogate: leave it to final validation.
                self._malformed = True
                break
            deltas.append(chr(code))
            i += 6
        self._pending = text[i:]
        return deltas


def extract_answer_deltas(buffer: str, state: dict) -> list[str]:
    """Return newly decoded characters of the top-level "answer" string value.

    `buffer` is the growing raw JSON text; only the new suffix is fed to the
    extractor, so repeated calls stay linear in the total length.
    """
    extractor = state.get("_extractor")
    if not isinstance(extractor, AnswerDeltaExtractor):
        extractor = AnswerDeltaExtractor()
        state["_extractor"] = extractor
    return extractor.feed_buffer(buffer)
