"""Line-syntax streaming wrapper (upstream LineParser) + short aliases and type chunking."""
from __future__ import annotations

import re
from typing import Any

from freefall import draw as _draw_mod
from freefall.commands import Command, LineParser, Rejected

SHORT_ALIASES = {
    "c": "click",
    "d": "double",
    "t": "type",
    "p": "press",
    "s": "scroll",
    "o": "open",
}

MAX_TYPE_CHUNK = 100
ALLOWED_STREAM_VERBS = {
    "press", "click", "double", "move", "drag", "scroll", "type", "open",
    "say", "note", "done", "inspect", "wait", "release",
    "el_press", "el_type", "el_focus",
} | _draw_mod.ALL_DRAW_VERBS


def _expand_sketch_lines(tail: str) -> list[str] | None:
    """Expand `sketch x1 y1 x2 y2 ...` into hold+move continuous pen stroke commands (human-like drawing)."""
    nums = re.findall(r"-?\d+(?:\.\d+)?", tail)
    if len(nums) < 4 or len(nums) % 2 != 0 or len(nums) > 200:
        return None
    pts = [(float(nums[i]), float(nums[i + 1])) for i in range(0, len(nums), 2)]
    # Linear-densify segments to <=16px steps so continuous curve is smooth in real apps (cap ~44 moves)
    dense: list[tuple[float, float]] = [pts[0]]
    for i in range(1, len(pts)):
        x0, y0 = dense[-1]
        x1, y1 = pts[i]
        dist = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
        steps = max(1, min(12, int(dist // 16) + 1))
        for s in range(1, steps + 1):
            u = s / steps
            dense.append((x0 + (x1 - x0) * u, y0 + (y1 - y0) * u))
            if len(dense) >= 44:
                break
        if len(dense) >= 44:
            break
    out_lines = [f"move {dense[0][0]:.0f} {dense[0][1]:.0f}", "hold mouse"]
    for (mx, my) in dense[1:]:
        out_lines.append(f"move {mx:.0f} {my:.0f}")
    out_lines.append("release all")
    return out_lines


def normalize_line_prefix(line: str) -> str:
    """Rewrite a leading short verb alias to its Freefall verb; never touch quoted text."""
    s = line.strip()
    if not s or s.startswith("#") or s.startswith("//") or s.startswith("```"):
        return line
    parts = s.split(None, 1)
    head = parts[0]
    if head in SHORT_ALIASES:
        rest = parts[1] if len(parts) > 1 else ""
        return f"{SHORT_ALIASES[head]} {rest}".rstrip()
    return line


def split_type_chunks(text: str, limit: int = MAX_TYPE_CHUNK) -> list[str]:
    """Split text into <=limit-codepoint pieces; NEVER break \\r\\n pairs or drop characters.

    Concatenating the returned pieces reproduces `text` byte-for-byte.
    """
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if not text:
        return []
    tokens = re.findall(r"\r\n|[\s\S]", text)
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for tok in tokens:
        if cur_len + len(tok) > limit and cur:
            chunks.append("".join(cur))
            cur = []
            cur_len = 0
        cur.append(tok)
        cur_len += len(tok)
    if cur:
        chunks.append("".join(cur))
    return chunks


class LineStream:
    """Incremental line parser fed SSE text deltas.

    - Un-emitted trailing partial line without newline is NOT emitted until finish().
    - On abrupt disconnect (finish(completed_cleanly=False)) the partial tail is dropped.
    - Over-100-char `type`/`el_type` lines and disallowed verbs become `Rejected` and end the stream.
    - Prose tolerance: at most 2 short preface prose lines before any Command; prose after commands
      sets `off_format` and stops the stream (already emitted commands are unaffected).
    """

    def __init__(
        self,
        *,
        width: int,
        height: int,
        elements: Any = None,
        max_type_chunk: int = MAX_TYPE_CHUNK,
        space: str = "pixels",
    ) -> None:
        self.parser = LineParser(width=width, height=height, space=space, elements=elements)
        self.max_type_chunk = max_type_chunk
        self._buf = ""
        self._seen_prose = 0
        self.prose_count = 0
        self.commands_yielded = 0
        self.off_format = False
        self.rejected_terminal = False

    def _emit_parsed(self, parsed_list: list[Any], out: list[Command | Rejected]) -> bool:
        """Append commands; stop and return False when stream should terminate. True -> continue."""
        for p in parsed_list:
            if isinstance(p, Rejected):
                out.append(p)
                self.rejected_terminal = True
                return False
            if isinstance(p, Command):
                mouse_hold_only = (p.verb == "hold" and p.args.get("key") == "mouse") or (
                    p.verb == "release" and p.args.get("key") in ("all", "mouse")
                )
                if p.verb not in ALLOWED_STREAM_VERBS and not mouse_hold_only:
                    out.append(Rejected(raw=p.raw, reason=f"verb {p.verb!r} not allowed in FastLane", index=p.index))
                    self.rejected_terminal = True
                    return False
                if p.verb in ("type", "el_type") and len(p.args.get("text", "")) > self.max_type_chunk:
                    out.append(Rejected(
                        raw=p.raw,
                        reason=f"type line has {len(p.args['text'])} chars (max {self.max_type_chunk}); split shorter",
                        index=p.index,
                    ))
                    self.rejected_terminal = True
                    return False
                self.commands_yielded += 1
                out.append(p)
        return True

    def _check_prose(self) -> bool:
        """Returns True to continue, False if prose policy terminated stream."""
        n_prose = len(self.parser.prose)
        if n_prose > self._seen_prose:
            delta = self.parser.prose[self._seen_prose :]
            self._seen_prose = n_prose
            for text in delta:
                self.prose_count += 1
                if self.commands_yielded == 0 and self.prose_count <= 2 and len(text) <= 120:
                    continue
                self.off_format = True
                return False
        return True

    def feed(self, chunk: str) -> list[Command | Rejected]:
        out: list[Command | Rejected] = []
        if self.off_format or self.rejected_terminal:
            return out
        self._buf += chunk
        if len(self._buf) > 16384:
            self.off_format = True
            out.append(Rejected(raw="<oversize>", reason="line buffer exceeded 16KiB", index=self.parser.count))
            return out
        while "\n" in self._buf and not (self.off_format or self.rejected_terminal):
            line, self._buf = self._buf.split("\n", 1)
            if line.endswith("\r"):
                line = line[:-1]
            # `fill #N "text"` (short `f`) = exact overwrite value on element N (sets value rather than appending).
            # Converted to canonical `type #N` before upstream LineParser so grammar & gate stay 100% upstream.
            overwrite_el = False
            norm_src = line
            m_fill = re.match(r"^\s*(?:fill|f)\s+(#\d+\s+.*)$", line, flags=re.IGNORECASE)
            if m_fill:
                overwrite_el = True
                norm_src = "type " + m_fill.group(1)
            sk_m = re.match(r"^\s*(?:sketch|sk)\s+(.+)$", line, flags=re.IGNORECASE)
            if sk_m:
                sub_lines = _expand_sketch_lines(sk_m.group(1))
                if sub_lines:
                    for sub_l in sub_lines:
                        sub_parsed = self.parser.feed(sub_l + "\n")
                        if not self._emit_parsed(sub_parsed, out):
                            break
                    if not self._check_prose():
                        break
                    continue
            norm = normalize_line_prefix(norm_src)
            parsed = self.parser.feed(norm + "\n")
            if overwrite_el:
                for p in parsed:
                    if isinstance(p, Command):
                        p.args["overwrite"] = True
            if not self._emit_parsed(parsed, out):
                break
            if not self._check_prose():
                break
        return out

    def finish(self, *, completed_cleanly: bool = True) -> list[Command | Rejected]:
        """Call when SSE stream ended. On abrupt disconnect drop un-terminated tail."""
        out: list[Command | Rejected] = []
        if self.off_format or self.rejected_terminal:
            self._buf = ""
            return out
        if not completed_cleanly:
            self._buf = ""
            self.parser.buffer = ""
            return out
        tail = self._buf
        self._buf = ""
        if tail.strip():
            if tail.endswith("\r"):
                tail = tail[:-1]
            norm = normalize_line_prefix(tail)
            parsed = self.parser.feed(norm + "\n")
            self._emit_parsed(parsed, out)
            self._check_prose()
        # Also drain any text left in parser's own buffer (normally none since we feed complete lines)
        if self.parser.buffer.strip():
            parsed2 = self.parser.feed("\n")
            self._emit_parsed(parsed2, out)
        return out
