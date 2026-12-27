# -*- coding: utf-8 -*-
"""Tests for true act-while-speaking streaming voice, general sketch/annotation dispatch, zero-offset geometry."""
from __future__ import annotations

import asyncio
import math
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from freefall.commands import parse_line
from freefall.fastlane import cat_geom as cg
from freefall.fastlane import ink_commands as ic
from freefall.fastlane.budget import BudgetLedger
from freefall.fastlane.config import FastLaneConfig
from freefall.fastlane.sketch import parse_stroke_complete, polyline_is_closed
from freefall.fastlane.reflex import try_reflex
from test_coordinator import _start_hub_with_coord, _table, run_win  # noqa: E402


async def _wait_until(pred, timeout_s: float = 4.0, step_s: float = 0.03) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(step_s)
    return bool(pred())


def test_reflex_partial_search_held_and_enter_type_allowed():
    t = _table()
    now = 200.0
    r_search = try_reflex("打开浏览器搜索火锅", source="local_asr", is_final=False, table=t, last_change_t=now - 1.0, now=now)
    assert not r_search.matched and r_search.note == "search_partial_wait_boundary"

    # Closed/final search fires immediately with exact query
    r_search_f = try_reflex("打开浏览器搜索火锅", source="local_asr", is_final=True, table=t, last_change_t=now, now=now)
    assert r_search_f.matched and r_search_f.commands[0].verb == "open" and "bing.com/search" in r_search_f.commands[0].args["text"]

    r_type_no_enter = try_reflex("输入你好", source="local_asr", is_final=False, table=t, last_change_t=now - 1.0, now=now)
    assert not r_type_no_enter.matched and r_type_no_enter.note == "provisional_type_held"

    r_type_enter_early = try_reflex("输入你好回车", source="local_asr", is_final=False, table=t, last_change_t=now - 0.02, now=now)
    assert not r_type_enter_early.matched and r_type_enter_early.note == "waiting_word_stability"

    r_type_enter_ok = try_reflex("输入你好回车", source="local_asr", is_final=False, table=t, last_change_t=now - 0.3, now=now)
    assert r_type_enter_ok.matched and [c.verb for c in r_type_enter_ok.commands] == ["type", "press"]


def test_budget_speculative_allowed_on_first_request():
    cfg = FastLaneConfig()
    b = BudgetLedger(cfg)
    assert b.can_start_speculative(12345)  # previously blocked by main_n == 0!
    for _ in range(4):
        b.note_speculative_launch(12345)
    assert not b.can_start_speculative(12345)  # capped at 4 per minute


def test_multi_clause_voice_acts_mid_speech_keeps_tail_no_repeat(monkeypatch):
    calls = {"llm": 0}

    async def fake_produce(*args, **kwargs):
        calls["llm"] += 1

    monkeypatch.setattr("freefall.fastlane.coordinator.produce_planner_into_intake", fake_produce)

    async def run():
        hub, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="drive")
        try:
            now = time.monotonic()
            # 1) Partial "打开记事本" fires L0 immediately BEFORE user finishes whole sentence
            t1, _ = await coord.submit_user_input(
                fs, "打开记事本", source="local_asr", utterance_id="u_stream_1", is_final=False, last_change_t=now - 0.3,
            )
            assert t1 is not None
            ok = await _wait_until(lambda: any("open" in c["line"] and "notepad" in c["line"] for c in sim.commands), timeout_s=4.0)
            assert ok, f"expected mid-speech open notepad, sim cmds={[c['line'] for c in sim.commands]}"
            # Acted while utterance was still NOT final!
            assert not t1.last_utterance_final
            opens_after_1 = sum(1 for c in sim.commands if "notepad" in c["line"])
            assert opens_after_1 == 1

            # 2) Continuation partial grows -> same utterance does NOT re-open notepad and does NOT type half text
            await coord.submit_user_input(
                fs, "打开记事本然后输入", source="local_asr", utterance_id="u_stream_1", is_final=False,
                last_change_t=time.monotonic(),
            )
            await asyncio.sleep(0.35)
            assert sum(1 for c in sim.commands if "notepad" in c["line"]) == 1
            assert not any(c["line"].startswith("type") for c in sim.commands), [c["line"] for c in sim.commands]

            # 3) Longer partial still doesn't type body before final
            t3, m3 = await coord.submit_user_input(
                fs, "打开记事本然后输入你好世界", source="local_asr", utterance_id="u_stream_1", is_final=False,
                last_change_t=time.monotonic(),
            )
            assert t3 is t1 and m3 and t3.user_text == "打开记事本然后输入你好世界"
            await asyncio.sleep(0.3)
            assert not any(c["line"].startswith("type") for c in sim.commands)

            # 4) Final -> tail "输入你好世界" executes type, notepad still opened only ONCE, LLM never called
            tf, _ = await coord.submit_user_input(
                fs, "打开记事本然后输入你好世界", source="local_asr", utterance_id="u_stream_1", is_final=True,
                last_change_t=time.monotonic(),
            )
            assert tf is t1
            ok_type = await _wait_until(lambda: any(c["line"].startswith("type") and "你好世界" in c["line"] for c in sim.commands), timeout_s=5.0)
            assert ok_type, f"tail type missing! cmds={[c['line'] for c in sim.commands]}"
            assert sum(1 for c in sim.commands if "notepad" in c["line"]) == 1
            assert sum(1 for c in sim.commands if c["line"].startswith("type")) == 1
            assert calls["llm"] == 0, f"L0 multi-clause must not call LLM, got {calls['llm']}"
            await coord._cancel_task(tf)
        finally:
            await cleanup()

    run_win(run())


def test_speculative_l1_runs_and_holds_done_until_speech_final(monkeypatch):
    started_for: list[str] = []
    release_first = asyncio.Event()

    async def fake_produce(planner, intake, *, task, **kwargs):
        started_for.append(task.planning_text())
        c = parse_line("press #1", width=1280, height=720, elements=intake.basis_table)
        await intake.enqueue_command(c, from_model=True)
        # Simulate model also emitting `done` even though user hasn't finished speaking
        d = parse_line('done "已完成"', width=1280, height=720, elements=intake.basis_table)
        await intake.enqueue_command(d, from_model=True)
        await intake.finish()

    monkeypatch.setattr("freefall.fastlane.coordinator.produce_planner_into_intake", fake_produce)

    async def run():
        hub, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="background")
        try:
            t, _ = await coord.submit_user_input(
                fs, "帮我把这个表格里的数据重新整理一下", source="local_asr", utterance_id="u_spec_1", is_final=False,
                last_change_t=time.monotonic() - 0.2,
            )
            assert t is not None
            # Speculative L1 must have started WHILE user is still speaking and executed press #1
            ok = await _wait_until(lambda: len(started_for) >= 1 and any(c["channel"] == "uia" for c in sim.commands), timeout_s=4.0)
            assert ok, f"speculative L1 never executed while speaking! started={started_for} cmds={sim.commands}"
            await asyncio.sleep(0.2)
            # Task must NOT be terminal `done` while user is still speaking
            assert t.last_utterance_final is False
            assert not t.is_terminal(), f"task finished prematurely on partial speech: state={t.state}"

            # Now user finishes speaking -> final reaches done cleanly
            await coord.submit_user_input(
                fs, "帮我把这个表格里的数据重新整理一下", source="local_asr", utterance_id="u_spec_1", is_final=True,
                last_change_t=time.monotonic(),
            )
            ok_done = await _wait_until(lambda: t.state == "done", timeout_s=5.0)
            assert ok_done, f"final speech did not converge to done: state={t.state}"
            assert len(started_for) >= 1
            await coord._cancel_task(t)
        finally:
            await cleanup()

    run_win(run())


def _sdist(p, a, b):
    vx, vy = b[0] - a[0], b[1] - a[1]
    l2 = vx * vx + vy * vy or 1e-12
    t = max(0.0, min(1.0, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / l2))
    return math.hypot(p[0] - (a[0] + t * vx), p[1] - (a[1] + t * vy))


def _poly_dist(p, pts, closed=False):
    n = len(pts)
    m = n if closed else n - 1
    return min(_sdist(p, pts[i], pts[(i + 1) % n]) for i in range(m))


def _ccw(a, b, c):
    return (c[1] - a[1]) * (b[0] - a[0]) - (b[1] - a[1]) * (c[0] - a[0])


def _inter(a, b, c, d):
    return _ccw(a, b, c) * _ccw(a, b, d) < -1e-9 and _ccw(c, d, a) * _ccw(c, d, b) < -1e-9


def test_cat_geometry_fixture_invariants_and_general_sketch_dispatch(monkeypatch):
    # Cat geometry is used as deterministic precision benchmark fixture; invariants must hold.
    st = cg.build_norm_strokes()
    assert len(st) >= 18
    by = {s.role: s for s in st}
    nt = by["nose"].pts[-1]
    assert by["philtrum"].pts[0] == nt and by["philtrum"].pts[-1] == by["mouth_l"].pts[0] == by["mouth_r"].pts[0]
    head = by["head_outline"].pts
    for p in (by["body"].pts[0], by["body"].pts[-1]):
        assert abs(math.hypot(p[0], p[1]) - 1.0) < 1e-6 and _poly_dist(p, head, True) < 0.002
    assert any(p == by["tail"].pts[0] for p in by["body"].pts)
    for lk in ("leg_l", "leg_r"):
        bx, byv = by[lk].pts[-1]
        lo, hi = 0.0, 1.0
        for _ in range(50):
            m = (lo + hi) / 2
            if cg.belly_pt(m)[0] < bx:
                lo = m
            else:
                hi = m
        assert abs(by[lk].pts[-1][1] - cg.belly_pt((lo + hi) / 2)[1]) < 1e-6
    face_lines = [by["nose"].pts, by["mouth_l"].pts, by["mouth_r"].pts]
    for s in st:
        if s.role.startswith("whisker_"):
            for a, b in zip(s.pts, s.pts[1:]):
                for fp in face_lines:
                    for c, d in zip(fp, fp[1:]):
                        assert not _inter(a, b, c, d)

    # Product behavior: cat and dog use IDENTICAL general model sketch path (no canned cat template!)
    captured = []

    class FakeSession:
        closed = False

        def __init__(self):
            self.sent = []

        async def send_json(self, t, d):
            self.sent.append((t, d))

    monkeypatch.setattr("freefall.fastlane.mspaint_draw.is_mspaint_foreground", lambda: False)

    def fake_spawn(session_fs, subject, screen_wh, **kw):
        captured.append((subject, kw.get("into_mspaint")))
        return object()

    monkeypatch.setattr(ic, "spawn_model_sketch", fake_spawn)

    async def run():
        s1 = FakeSession()
        assert await ic.handle_spoken_ink("画一只小猫", s1, None, (1920, 1280)) is True
        assert await ic.handle_spoken_ink("画一只小狗", s1, None, (1920, 1280)) is True
        assert [c[0] for c in captured] == ["小猫", "小狗"] and all(c[1] is False for c in captured)

        # Parametric heart drawn instantly locally (no model call)
        s2 = FakeSession()
        assert await ic.handle_spoken_ink("画一个爱心", s2, None, (1920, 1280)) is True
        assert any(t == "ink.draw" and d["shape"] == "scene" for t, d in s2.sent)

        # Cursor-anchored element circle under cursor_phys -> exact element bounds
        t = _table()  # element 1 保存 at x=100,y=100,w=60,h=24 in frame 1280x720
        s3 = FakeSession()
        # physical point corresponding to frame (120, 110) on 2160x1440 physical screen
        px_phys = 120 * (2160 / 1280)
        py_phys = 110 * (1440 / 720)
        assert await ic.handle_spoken_ink("圈一下这里", s3, t, (1280, 720), cursor_phys=(px_phys, py_phys), phys_wh=(2160, 1440)) is True
        ell = [d for typ, d in s3.sent if typ == "ink.draw" and d["shape"] == "ellipse"]
        assert ell and abs(ell[0]["params"]["x"] - (100 - 3.0)) < 1e-6 and abs(ell[0]["params"]["y"] - (100 - 4.0)) < 1e-6

        # Cursor caption follows mouse via anchor="cursor"
        s4 = FakeSession()
        assert await ic.handle_spoken_ink("在这里写 你好世界", s4, None, (1280, 720)) is True
        txts = [d for typ, d in s4.sent if typ == "ink.draw" and d["shape"] == "text"]
        assert txts and txts[0]["params"]["anchor"] == "cursor" and txts[0]["params"]["text"] == "你好世界"

    import asyncio as _a
    _a.run(run())


def test_sketch_stream_parser_and_schema_payloads():
    assert parse_stroke_complete("stroke 100 200 300 400") == [(100.0, 200.0), (300.0, 400.0)]
    assert parse_stroke_complete("解释一下：") is None
    assert parse_stroke_complete("```") is None
    assert polyline_is_closed([(10, 10), (200, 10), (200, 200), (12, 12)])

    # build_ink_draw_payload line -> poly (no arrowhead), label center anchored without half-width shift
    from freefall.fastlane.task_brain import build_ink_draw_payload
    from freefall.fastlane.protocol import make_envelope, validate_envelope

    c_line = parse_line("line 10 20 300 200", width=1280, height=720, elements=None)
    p_line = build_ink_draw_payload(c_line, task_id=1, view_key=0)
    assert p_line["shape"] == "poly" and len(p_line["params"]["pts"]) == 2
    validate_envelope(make_envelope("ink.draw", p_line, None))

    c_lbl = parse_line('label 500 300 "重要提示"', width=1280, height=720, elements=None)
    p_lbl = build_ink_draw_payload(c_lbl, task_id=1, view_key=0)
    assert p_lbl["params"]["x"] == 500 and p_lbl["params"]["y"] == 300 and p_lbl["params"]["text"] == "重要提示"
    validate_envelope(make_envelope("ink.draw", p_lbl, None))

    # ink.draw anchor="cursor" passes schema
    validate_envelope(make_envelope("ink.draw", {
        "shape": "ellipse", "params": {"anchor": "cursor", "w": 140, "h": 90}, "color": "#F59E0B", "ttl_ms": 8000, "task_id": 1, "view_key": 0,
    }, None))
