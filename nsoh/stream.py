"""Pull the readable answer out of the agent's streamed JSON reply.

The model is decoded against a schema, so its raw tokens are JSON. Only the text of ``action.args.answer``
of a ``final`` action is meant for a person; this reads it incrementally, across arbitrary chunk boundaries."""
from __future__ import annotations

_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


class AnswerStream:
    def __init__(self):
        self.reset()

    def reset(self):
        self.stack: list[list] = []      # [kind, current key, expecting a key]
        self.in_string = self.is_key = self.live = False
        self.escape, self.buf, self.high, self.tool = None, [], None, ""

    def feed(self, chunk: str) -> str:
        """Consume the next piece of the reply; return the newly readable answer text (often empty)."""
        out: list[str] = []
        for ch in chunk:
            if self.in_string:
                self._string_char(ch, out)
            elif ch in "{[":
                self.stack.append([ch, None, ch == "{"])
            elif not self.stack:
                continue                 # prose or a code fence before the object
            elif ch in "}]":
                self.stack.pop()
            elif ch == ",":
                self.stack[-1][2] = self.stack[-1][0] == "{"
            elif ch == ":":
                self.stack[-1][2] = False
            elif ch == '"':
                self.in_string, self.is_key, self.buf = True, self.stack[-1][2], []
                self.live = not self.is_key and self.tool == "final" and self._path() == ["action", "args", "answer"]
        return "".join(out)

    def _path(self) -> list:
        return [frame[1] for frame in self.stack]

    def _string_char(self, ch: str, out: list):
        if self.escape is not None:
            self.escape += ch
            if self.escape[0] != "u":
                self._emit(_ESCAPES.get(ch, ch), out)
                self.escape = None
            elif len(self.escape) == 5:
                try:
                    self._unicode(int(self.escape[1:], 16), out)
                except ValueError:
                    pass
                self.escape = None
        elif ch == "\\":
            self.escape = ""
        elif ch == '"':
            self.in_string = False
            text = "".join(self.buf)
            if self.is_key:
                self.stack[-1][1] = text
            elif self._path() == ["action", "tool"]:
                self.tool = text
        else:
            self._emit(ch, out)

    def _unicode(self, code: int, out: list):
        if 0xD800 <= code < 0xDC00:      # first half of a surrogate pair: wait for the second
            self.high = code
            return
        if 0xDC00 <= code < 0xE000:
            if self.high is None:
                return
            code = 0x10000 + ((self.high - 0xD800) << 10) + (code - 0xDC00)
        self.high = None
        self._emit(chr(code), out)

    def _emit(self, ch: str, out: list):
        if self.live:
            out.append(ch)
        else:
            self.buf.append(ch)
