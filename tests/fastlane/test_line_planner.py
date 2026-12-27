# -*- coding: utf-8 -*-
"""LineStream fuzz + LinePlanner real HTTP SSE fake-server tests (byte-cut chunks, race/hedge/cancel)."""
import asyncio
import json
import random
import time

import pytest

from freefall.commands import Command, parse_line, quote
from freefall.elements import ElementTable
from freefall.fastlane.budget import BudgetLedger
from freefall.fastlane.config import FastLaneConfig
from freefall.fastlane.line_rules import LineStream, normalize_line_prefix, split_type_chunks
from freefall.fastlane.planner_http import LinePlanner, produce_planner_into_intake
from freefall.fastlane.prompts import SYSTEM_PROMPT_LINE
from freefall.fastlane.route import route


def _table():
    return ElementTable(
        table="t1", frame_seq=1, width=1280, height=720,
        elements={
            1: {"role": "button", "title": "OK", "x": 10, "y": 10, "w": 40, "h": 20},
            2: {"role": "button", "title": "Next", "x": 60, "y": 10, "w": 40, "h": 20},
            3: {"role": "field", "title": "Input", "x": 10, "y": 60, "w": 120, "h": 20},
        },
    )


class FakeViewState:
    def __init__(self, t):
        self.table_meta = {}
        self.default_pid = 100
        self.default_pid_start = 999


class FakeTaskSession:
    mode_ceiling = "drive"


class FakeTask:
    def __init__(self):
        self.task_id = 42
        self.view_key = 0
        self.target_id = "local"
        self.session = FakeTaskSession()
        self.plan_round_id = "pr_test"
        self.cancel_event = asyncio.Event()
        self.last_feedback = []
        self.notes = []
        self.active_aborts = set()
        self.user_text = "do things"
        self.extra_text_inputs = []

    def effective_text(self):
        return self.user_text

    def recent_summaries(self, n=8):
        return []


class FakeIntake:
    def __init__(self, t, table):
        self.basis_table = table
        self.view_state = FakeViewState(table)
        self.mode_ceiling = "drive"
        self.plan_round_id = t.plan_round_id
        self.commands = []
        self.closed = False
        self.commands_enqueued = 0

    async def enqueue_command(self, cmd, from_model=True):
        if self.closed or self.plan_round_id != "pr_test":
            return "dropped"
        r = route(cmd, self.basis_table, {}, self.mode_ceiling, target_id="local", view_pid=100, view_pid_start=999)
        if r.blocked or cmd.verb in ("type", "el_type") and len(cmd.args.get("text", "")) > 100:
            return "rejected"
        self.commands.append(cmd)
        self.commands_enqueued += 1
        return "queued"

    async def finish(self):
        self.closed = True


def test_line_stream_aliases_and_types():
    assert normalize_line_prefix('t #3 "hello"') == 'type #3 "hello"'
    assert normalize_line_prefix("c 10 20") == "click 10 20"
    assert normalize_line_prefix("p Return") == "press Return"
    assert normalize_line_prefix('type "c 1 2"') == 'type "c 1 2"'  # inside quotes untouched

    t = _table()
    ls = LineStream(width=1280, height=720, elements=t)
    out = ls.feed('p #1\nt #3 "你好世界"\n')
    assert len(out) == 2 and all(isinstance(x, Command) for x in out)
    assert out[0].verb == "el_press" and out[1].verb == "el_type"

    # Prose after commands terminates stream
    out2 = ls.feed("Now let me explain what I did in detail because...\n")
    assert ls.off_format is True
    assert out2 == [] or all(isinstance(x, Command) for x in out2)
    out3 = ls.feed("press #2\n")
    assert out3 == []  # nothing after off_format executes

    # Disallowed verb hold rejected
    ls2 = LineStream(width=1280, height=720, elements=t)
    out_h = ls2.feed("hold ctrl\n")
    assert ls2.rejected_terminal and any(not isinstance(x, Command) for x in out_h)

    # Abrupt cut drops tail without newline; clean finish preserves complete last line
    ls3 = LineStream(width=1280, height=720, elements=t)
    ls3.feed("press #1\npress #2")
    assert ls3.finish(completed_cleanly=False) == []  # truncated tail dropped
    ls4 = LineStream(width=1280, height=720, elements=t)
    ls4.feed("press #1\npress #2")
    tail = ls4.finish(completed_cleanly=True)
    assert len(tail) == 1 and tail[0].raw.startswith("press #2")

    # Unterminated quote on clean finish -> Rejected, never executed Command
    ls5 = LineStream(width=1280, height=720, elements=t)
    ls5.feed('type "hello')
    res5 = ls5.finish(completed_cleanly=True)
    assert all(not isinstance(x, Command) for x in res5)


def test_line_stream_chunk_fuzz_1000_and_type_chunks():
    rng = random.Random(12345)
    t = _table()
    for _ in range(1000):
        prefix = rng.choice(["press", "p"])
        lines = [f"{prefix} #1", f't #3 {quote("值\"\\字符\n换行😀")}', f"c {rng.randint(10, 500)} {rng.randint(10, 500)}"]
        expected = [parse_line(normalize_line_prefix(l), width=1280, height=720, elements=t) for l in lines]
        blob = "\n".join(lines) + "\n"
        # Random 1-7 char slicing
        pos = 0
        ls = LineStream(width=1280, height=720, elements=t)
        got = []
        while pos < len(blob):
            step = rng.randint(1, 7)
            piece = blob[pos : pos + step]
            pos += step
            got.extend(ls.feed(piece))
        got.extend(ls.finish(completed_cleanly=True))
        got_cmds = [x for x in got if isinstance(x, Command)]
        assert len(got_cmds) == len(expected)
        for a, b in zip(got_cmds, expected):
            assert a.verb == b.verb and a.args == b.args

    for _ in range(500):
        alphabet = ["a", "中", "😀", "\r", "\n", "\r\n", " ", '"', "\\", "，", "\t"]
        s = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 350)))
        pieces = split_type_chunks(s, 100)
        assert all(len(p) <= 100 for p in pieces)
        assert "".join(pieces) == s
        for a, b in zip(pieces, pieces[1:]):
            assert not (a.endswith("\r") and b.startswith("\n"))  # never splits \r\n pair!


class FakeSSEServer:
    """Real local TCP HTTP SSE server serving scripted responses per model/request order."""

    def __init__(self, script: dict):
        # script maps model -> list of response dicts (each used once per matching request, last repeats)
        self.script = script
        self.requests: list[dict] = []
        self.server = None
        self.port = 0
        self.aborted_connections = 0

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    def _next_resp(self, model: str):
        lst = self.script.get(model) or self.script.get("*") or []
        if not lst:
            return {"status": 200, "lines": [], "delay_s": 0.01}
        if len(lst) > 1:
            return lst.pop(0)
        return lst[0]

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = await reader.read(1024)
                if not chunk:
                    return
                head += chunk
            hdr_part, body_part = head.split(b"\r\n\r\n", 1)
            content_length = 0
            for l in hdr_part.decode("latin1").split("\r\n"):
                if l.lower().startswith("content-length:"):
                    content_length = int(l.split(":")[1].strip())
            while len(body_part) < content_length:
                b = await reader.read(content_length - len(body_part))
                if not b:
                    return
                body_part += b
            req = json.loads(body_part.decode("utf-8"))
            model = req.get("model", "?")
            self.requests.append(req)
            spec = self._next_resp(model)

            status = spec.get("status", 200)
            if status != 200:
                body = json.dumps({"error": {"message": spec.get("msg", "rate limit")}}).encode("utf-8")
                writer.write(
                    f"HTTP/1.1 {status} Error\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
                writer.close()
                return

            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nConnection: keep-alive\r\nTransfer-Encoding: chunked\r\n\r\n")
            await writer.drain()

            rng = random.Random(spec.get("seed", 99))
            for step in spec.get("steps", []):
                # step: {"wait": seconds, "delta": str, "reasoning": str, "no_done": bool}
                w = step.get("wait", 0.0)
                if w > 0:
                    # sleep in small slices so we can notice client disconnect
                    end = time.monotonic() + w
                    while time.monotonic() < end:
                        await asyncio.sleep(min(0.02, max(0.0, end - time.monotonic())))
                ev = {"model": model, "choices": [{"index": 0, "delta": {}}]}
                if step.get("reasoning"):
                    ev["choices"][0]["delta"]["reasoning_content"] = step["reasoning"]
                if "delta" in step:
                    ev["choices"][0]["delta"]["content"] = step["delta"]
                if "raw_sse" in step:
                    payload_s = step["raw_sse"]
                else:
                    payload_s = "data: " + json.dumps(ev, ensure_ascii=False)
                data = payload_s.encode("utf-8") + b"\n\n"
                if spec.get("byte_cut"):
                    # Random 1-7 BYTE chunking at TCP transport (chunked HTTP framing!)
                    pos = 0
                    while pos < len(data):
                        n = min(len(data) - pos, rng.randint(1, 7))
                        sub = data[pos : pos + n]
                        chunk = f"{len(sub):x}\r\n".encode() + sub + b"\r\n"
                        writer.write(chunk)
                        await writer.drain()
                        pos += n
                        if spec.get("chunk_pause"):
                            await asyncio.sleep(spec["chunk_pause"])
                else:
                    writer.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                    await writer.drain()

            if not spec.get("no_done"):
                term = b"data: [DONE]\n\n"
                writer.write(f"{len(term):x}\r\n".encode() + term + b"\r\n")
                await writer.drain()
            if spec.get("close_after"):
                writer.close()
                return
            # Keep connection briefly open to detect client cancel (closing reader)
            try:
                while True:
                    b = await asyncio.wait_for(reader.read(256), timeout=spec.get("linger_s", 0.5))
                    if not b:
                        self.aborted_connections += 1
                        break
            except Exception:
                pass
            writer.close()
        except Exception:
            try:
                writer.close()
            except Exception:
                pass


def _planner_for(port: int, **cfg_over) -> LinePlanner:
    cfg = FastLaneConfig(
        planner_base_url=f"http://127.0.0.1:{port}/v1",
        planner_api_key="sk-fake-test-key-not-real",
        planner_strategy=cfg_over.pop("planner_strategy", "single"),
        planner_keepalive_s=999.0,
        **cfg_over,
    )
    return LinePlanner(cfg, BudgetLedger(cfg))


def _task_and_intake():
    t = FakeTask()
    t_in = _table()
    intake = FakeIntake(t, t_in)
    frame = type("F", (), {"jpeg": b"\xff\xd8\xff\xe0fake", "width": 1280, "height": 720})()
    return t, intake, frame, t_in


def test_planner_single_sse_prompt_and_reasoning_ignored():
    async def run():
        srv = FakeSSEServer({
            "kimi-k3.2-flash": [{
                "steps": [
                    {"reasoning": "thinking secret thoughts"},
                    {"delta": "t #1 \"北京"},
                    {"delta": "天气\"\n"},
                    {"delta": "\np #1\n"},
                ],
            }]
        })
        await srv.start()
        p = _planner_for(srv.port, planner_strategy="single")
        try:
            task, intake, frame, table = _task_and_intake()
            st = await produce_planner_into_intake(p, intake, task=task, basis_frame=frame, basis_table=table)
            assert intake.closed and len(intake.commands) == 2
            assert intake.commands[0].verb == "el_type" and intake.commands[0].args["text"] == "北京天气"
            assert intake.commands[1].verb == "el_press"

            req = srv.requests[0]
            assert "tools" not in req and req["stream"] is True
            assert req["reasoning_effort"] == "low" and req["model"] == "kimi-k3.2-flash"
            assert req["messages"][0]["content"] == SYSTEM_PROMPT_LINE
            # Image is last content item in user message
            ucontent = req["messages"][1]["content"]
            assert ucontent[-1]["type"] == "image_url"
            # reasoning_content never parsed into action
            assert len(intake.commands) == 2
            # Key never leaked in stats
            assert "sk-fake-test-key-not-real" not in json.dumps(st)
        finally:
            await p.aclose()
            await srv.stop()

    asyncio.run(run())


def test_planner_race_first_winner_fences_loser_and_byte_cut():
    async def run():
        # A slow (0.35s before first token), B fast (0.03s) and byte_cut=True at 1-7 bytes TCP!
        srv = FakeSSEServer({
            "kimi-k3.2-flash": [{
                "steps": [{"wait": 0.35, "delta": "p #3\n"}, {"wait": 0.05, "delta": "p #3\n"}],
                "linger_s": 1.5,
            }],
            "deepseek-v4.1-flash": [{
                "byte_cut": True,
                "steps": [{"wait": 0.03, "delta": "p #2\n"}, {"wait": 0.08, "delta": "p #2\n"}],
                "linger_s": 0.5,
            }],
        })
        await srv.start()
        p = _planner_for(srv.port, planner_strategy="race")
        try:
            task, intake, frame, table = _task_and_intake()
            st = await produce_planner_into_intake(p, intake, task=task, basis_frame=frame, basis_table=table)
            assert st["winner_lane"] == "B", f"expected B to win race, got {st}"
            assert len(intake.commands) >= 1
            # Every executed/enqueued command must come from B (press #2), ZERO from A (#3)!
            assert all(c.args.get("el") == 2 for c in intake.commands), f"loser leaked commands: {intake.commands}"
            assert st["commands_enqueued"] == len(intake.commands)
        finally:
            await p.aclose()
            await srv.stop()

    asyncio.run(run())


def test_planner_hedge_and_partial_cut_and_429():
    async def run():
        # 1) Hedge: A slow 0.5s, hedge_after_ms=120 -> B fires and wins; A fast 0.01s -> B never sent
        srv = FakeSSEServer({
            "kimi-k3.2-flash": [
                {"steps": [{"wait": 0.5, "delta": "p #1\n"}], "linger_s": 0.4},
                {"steps": [{"wait": 0.01, "delta": "p #1\n"}], "linger_s": 0.4},
            ],
            "deepseek-v4.1-flash": [
                {"steps": [{"wait": 0.02, "delta": "p #2\n"}], "linger_s": 0.4},
            ],
        })
        await srv.start()
        p = _planner_for(srv.port, planner_strategy="hedge", planner_hedge_after_ms=120)
        try:
            task, intake, frame, table = _task_and_intake()
            st = await produce_planner_into_intake(p, intake, task=task, basis_frame=frame, basis_table=table)
            assert st["winner_lane"] == "B"
            # A + B both got requests on this turn
            assert len(srv.requests) == 2

            # Second turn: A fast -> B not launched
            srv.requests.clear()
            srv2_used = p
            task2, intake2, frame2, table2 = _task_and_intake()
            st2 = await produce_planner_into_intake(srv2_used, intake2, task=task2, basis_frame=frame2, basis_table=table2)
            assert st2["winner_lane"] == "A"
            await asyncio.sleep(0.25)
            assert len(srv.requests) == 1, f"hedge fired unnecessarily: {len(srv.requests)}"
        finally:
            await p.aclose()
            await srv.stop()

        # 2) Abrupt cut mid-line -> partial tail NEVER executed
        srv_b = FakeSSEServer({
            "kimi-k3.2-flash": [{
                "steps": [{"delta": 'p #1\nt "hel'}, {"delta": "lo world"}],  # second never sent cleanly
                "no_done": True,
                "close_after": True,
            }]
        })
        # Make body drop last complete line? Simulate connection close right after first chunk without newline on tail:
        srv_b.script["kimi-k3.2-flash"][0]["steps"] = [{"delta": 'p #1\nt #3 "hel'}]
        srv_b.script["kimi-k3.2-flash"][0]["no_done"] = True
        srv_b.script["kimi-k3.2-flash"][0]["close_after"] = True
        await srv_b.start()
        p_b = _planner_for(srv_b.port, planner_strategy="single")
        try:
            task, intake, frame, table = _task_and_intake()
            await produce_planner_into_intake(p_b, intake, task=task, basis_frame=frame, basis_table=table)
            # p #1 executed, partial un-terminated `t #3 "hel` NEVER executed!
            assert len(intake.commands) == 1 and intake.commands[0].verb == "el_press"
        finally:
            await p_b.aclose()
            await srv_b.stop()

        # 3) 429 twice then 200 -> backoff retry succeeds; cancelled task does NOT retry
        srv_c = FakeSSEServer({
            "kimi-k3.2-flash": [
                {"status": 429},
                {"status": 429},
                {"steps": [{"delta": "p #1\n"}], "linger_s": 0.1},
            ]
        })
        await srv_c.start()
        p_c = _planner_for(srv_c.port, planner_strategy="single")
        try:
            t0 = time.monotonic()
            task, intake, frame, table = _task_and_intake()
            await produce_planner_into_intake(p_c, intake, task=task, basis_frame=frame, basis_table=table)
            dt = time.monotonic() - t0
            assert len(intake.commands) == 1 and len(srv_c.requests) == 3
            assert dt >= 2.5  # 1s + 2s backoff honored
        finally:
            await p_c.aclose()
            await srv_c.stop()


def test_planner_cancel_during_stream_stops_execution():
    async def run():
        srv = FakeSSEServer({
            "kimi-k3.2-flash": [{
                "steps": [{"delta": "p #1\n"}, {"wait": 1.0, "delta": "p #2\n"}],
                "linger_s": 1.0,
            }]
        })
        await srv.start()
        p = _planner_for(srv.port, planner_strategy="single")
        try:
            task, intake, frame, table = _task_and_intake()

            async def cancel_soon():
                await asyncio.sleep(0.15)
                for cb in list(task.active_aborts):
                    cb()
                task.cancel_event.set()

            t_c = asyncio.create_task(cancel_soon())
            await produce_planner_into_intake(p, intake, task=task, basis_frame=frame, basis_table=table)
            await t_c
            assert intake.closed
            assert all(c.args.get("el") == 1 for c in intake.commands)  # second delayed step never delivered
        finally:
            await p.aclose()
            await srv.stop()

    asyncio.run(run())

def test_fill_overwrite_syntax_and_plain_type():
    from freefall.fastlane.line_rules import LineStream

    ls = LineStream(width=800, height=600, elements=None)
    # Need element table for # refs; build a tiny ElementTable
    from freefall.elements import ElementTable
    t = ElementTable(table="t", frame_seq=1, width=800, height=600, elements={3: {"role": "field", "title": "备注", "x": 10, "y": 10, "w": 100, "h": 20}})
    ls = LineStream(width=800, height=600, elements=t)
    out = ls.feed('fill #3 "hello 世界"\nf #3 "X9"\ntype #3 "appendMe"\n') + ls.finish()
    assert [getattr(p, "verb", None) for p in out] == ["el_type", "el_type", "el_type"], out
    assert out[0].args.get("overwrite") is True and out[0].args["text"] == "hello 世界"
    assert out[1].args.get("overwrite") is True and out[1].args["text"] == "X9"
    assert out[2].args.get("overwrite") is None or out[2].args.get("overwrite") is False
