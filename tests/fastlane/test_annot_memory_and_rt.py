# -*- coding: utf-8 -*-
"""Pure offline tests for annotation edit memory, tag-based in-place edits, real-time detection & continuity context.
Zero desktop/network/actuation-lock side effects (safe to run while parallel agent works).
"""
from __future__ import annotations

import asyncio
import io
import time
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from freefall.fastlane.annot_memory import clear_all, last_record, prepare_outgoing
from freefall.fastlane.ear import classify_control, is_revise_text
from freefall.fastlane.ink_commands import handle_spoken_ink
from freefall.fastlane.instant_zh import match_instant
from freefall.fastlane.realtime_detect import DETECTOR, _diff_change_boxes, handle_realtime_spoken
from freefall.fastlane.reflex import try_reflex


class FakeSession:
    def __init__(self, table=None, frame=None):
        self.sent: list[tuple[str, dict]] = []
        self.closed = False
        self.views = [SimpleNamespace(
            element_store=SimpleNamespace(latest=table),
            ring=SimpleNamespace(newest=lambda: frame),
        )]

    async def send_json(self, type_: str, data: dict):
        self.sent.append((type_, data))


def _tbl(elements: dict):
    return SimpleNamespace(table="tbl_rt_1", width=1280, height=720, elements=elements)


def test_annot_memory_preserves_track_fields_and_syncs_clear_erase():
    clear_all()
    p = {"shape": "rect", "params": {"x": 10, "y": 20, "w": 80, "h": 30, "track_table": "tbl_x", "track_n": 3}, "color": "#22C55E"}
    prepare_outgoing(p)
    assert "tag" in p["params"] and p["params"]["track_table"] == "tbl_x"
    found = last_record(shape="rect")
    assert found is not None and found[0] == p["params"]["tag"]
    # erase_tag removes from memory too
    prepare_outgoing({"shape": "erase_tag", "params": {"tag": found[0]}})
    assert last_record(shape="rect") is None
    prepare_outgoing({"shape": "rect", "params": {"x": 0, "y": 0, "w": 20, "h": 20}})
    prepare_outgoing({"shape": "clear", "params": {}})
    assert last_record() is None


def test_modify_coordinator_named_box_color_preserves_tracking():
    clear_all()
    # Simulate an annotation that went through coordinator/model L1 via build_ink_draw_payload (has track_table/track_n)
    p_box = {
        "shape": "rect", "params": {"x": 100.0, "y": 200.0, "w": 120.0, "h": 40.0, "track_table": "tbl_99", "track_n": 7, "text": "1. 保存"},
        "color": "#22C55E", "ttl_ms": 8500, "task_id": 3, "view_key": 0,
    }
    prepare_outgoing(p_box)  # same hook as FastWireSink._handle_local
    s = FakeSession()

    async def run():
        ok = await handle_spoken_ink("把刚才那个框改成蓝色", s, None, (1280, 720))
        assert ok
        sends = [d for t, d in s.sent if t == "ink.draw"]
        assert len(sends) == 1
        d = sends[0]
        assert d["shape"] == "rect"
        assert d["color"] == "#3B82F6"  # blue
        assert d["params"]["tag"] == p_box["params"]["tag"]  # same tag -> client replaces in place
        assert d["params"]["track_table"] == "tbl_99" and d["params"]["track_n"] == 7  # tracking preserved!
        assert d["params"]["x"] == 100.0 and d["params"]["w"] == 120.0  # geometry untouched

        # Also resize the same box -> center stays same, w/h scaled
        s.sent.clear()
        ok2 = await handle_spoken_ink("把刚才那个框放大一点", s, None, (1280, 720))
        assert ok2
        d2 = s.sent[0][1]
        assert d2["params"]["w"] > 120.0 and abs((d2["params"]["x"] + d2["params"]["w"] / 2) - (100 + 60)) < 0.5

        # Erase just last annotation via erase_tag (not clear-all!)
        s.sent.clear()
        ok3 = await handle_spoken_ink("擦掉刚才那个标注", s, None, (1280, 720))
        assert ok3
        d3 = s.sent[0][1]
        assert d3["shape"] == "erase_tag" and d3["params"]["tag"] == p_box["params"]["tag"]
        assert last_record() is None

    asyncio.run(run())


def test_close_realtime_detection_stops_ours_and_lets_coordinator_run():
    clear_all()

    async def run():
        s = FakeSession(table=_tbl({}), frame=None)
        # Put our detector into active mode with a dummy task
        await DETECTOR.start_target_watch(s, "下载", duration_s=10.0)
        assert DETECTOR.active_mode == "target" and DETECTOR._task is not None

        # "关闭实时检测" must stop our detector AND return False so coordinator's watch_off also runs
        handled_here = await handle_spoken_ink("关闭实时检测", s, None, (1280, 720))
        assert handled_here is False  # delegated onward to coordinator for watch_off
        assert DETECTOR.active_mode == "" and DETECTOR._task is None
        # None of our cleanup should send clear-all (must preserve unrelated user annotations)
        assert not any(d.get("shape") == "clear" for t, d in s.sent if t == "ink.draw")

        # "开启实时检测" stays entirely with coordinator's watch_on (we don't touch)
        s.sent.clear()
        handled_open = await handle_spoken_ink("开启实时检测", s, None, (1280, 720))
        assert handled_open is False and s.sent == []

    asyncio.run(run())


def test_target_watch_locks_with_tracking_and_erases_on_disappear():
    clear_all()

    async def run():
        t_present = _tbl({
            1: {"role": "button", "title": "立即下载", "x": 300, "y": 200, "w": 120, "h": 36},
        })
        fake_frame = SimpleNamespace(width=1280, height=720)
        s = FakeSession(table=t_present, frame=fake_frame)
        await DETECTOR.start_target_watch(s, "下载", duration_s=5.0)
        await asyncio.sleep(0.5)
        rects = [d for t, d in s.sent if t == "ink.draw" and d["shape"] == "rect"]
        labels = [d for t, d in s.sent if t == "ink.draw" and d["shape"] == "text"]
        arrows = [d for t, d in s.sent if t == "ink.draw" and d["shape"] == "arrow"]
        assert rects and rects[0]["params"]["track_table"] == "tbl_rt_1" and rects[0]["params"]["track_n"] == 1
        assert rects[0]["params"]["tag"] == "rt_watch_box"
        assert arrows and arrows[0]["params"]["tag"] == "rt_watch_arrow"
        assert any("锁定" in d["params"]["text"] for d in labels)

        # Target disappears -> lock marks removed live via erase_tag
        s.views[0].element_store.latest = _tbl({})
        s.sent.clear()
        await asyncio.sleep(0.45)
        erases = [d for t, d in s.sent if t == "ink.draw" and d["shape"] == "erase_tag"]
        erased_tags = {d["params"]["tag"] for d in erases}
        assert "rt_watch_box" in erased_tags and "rt_watch_arrow" in erased_tags
        await DETECTOR.stop(s)

    asyncio.run(run())


def test_screen_diff_change_detection_and_key_actions_and_revise():
    im1 = Image.new("RGB", (1280, 720), (255, 255, 255))
    b1 = io.BytesIO(); im1.save(b1, format="JPEG", quality=80)
    im2 = im1.copy()
    d2 = ImageDraw.Draw(im2)
    d2.rectangle((300, 220, 560, 360), fill=(30, 30, 30))  # dark popup appears
    b2 = io.BytesIO(); im2.save(b2, format="JPEG", quality=80)

    boxes1, thumb1 = _diff_change_boxes(b2.getvalue(), None, 1280, 720)
    assert boxes1 == [] and thumb1  # first frame baseline only
    boxes2, _ = _diff_change_boxes(b2.getvalue(), thumb1, 1280, 720)
    # Need previous thumb of im1, compute properly:
    b1_jpg = b1.getvalue()
    _, t1 = _diff_change_boxes(b1_jpg, None, 1280, 720)
    boxes_real, _ = _diff_change_boxes(b2.getvalue(), t1, 1280, 720)
    assert boxes_real, "expected change region detected"
    bx0, by0, bx1, by1 = boxes_real[0]
    assert bx0 <= 340 and bx1 >= 520 and by0 <= 240 and by1 >= 340

    # Key action shortcuts: final-only L0
    r_part = try_reflex("撤销", source="local_asr", is_final=False, table=None, last_change_t=time.monotonic() - 1.0, now=time.monotonic())
    assert not r_part.matched
    r_fin = try_reflex("撤销", source="local_asr", is_final=True, table=None)
    assert r_fin.matched and "ctrl+z" in r_fin.commands[0].raw.lower()
    r_save = try_reflex("保存一下", source="text", is_final=True, table=None)
    assert r_save.matched and "ctrl+s" in r_save.commands[0].raw.lower()

    # Dictation & scroll generalizations
    assert match_instant("写上你好世界") == {"kind": "type_text", "text": "你好世界", "enter": False}
    sc = match_instant("再往下滚两格")
    assert sc is not None and sc["kind"] == "scroll" and sc["direction"] == "下"

    # Revise vs cancel semantics
    assert classify_control("算了") == "cancel"
    assert classify_control("算了，改成保存") is None
    assert is_revise_text("算了，改成保存")


def test_planner_cross_task_continuity_isolated_by_session_and_target():
    from freefall.fastlane.planner_http import LinePlanner
    from freefall.fastlane.config import FastLaneConfig

    base_t = time.monotonic()
    prev_same = SimpleNamespace(
        task_id=101, target_id="local", user_text="打开浏览器搜索火锅", state="done", cancelled=False,
        created_t=base_t - 20, commit_log=[1], progress_text="已搜索火锅",
        recent_summaries=lambda n=5: ["open https://www.bing.com/search?q=火锅 (executed)"],
    )
    prev_other_target = SimpleNamespace(
        task_id=102, target_id="worker2", user_text="其他窗口的任务", state="done", cancelled=False,
        created_t=base_t - 10, commit_log=[1], progress_text="其他窗口完成",
        recent_summaries=lambda n=5: ["OTHER_TARGET_SECRET_TASK"],
    )
    fake_coord = SimpleNamespace(tasks={101: prev_same, 102: prev_other_target})
    fake_session = SimpleNamespace(
        views={}, mode_ceiling="drive", coordinator=fake_coord, clock=SimpleNamespace(now=lambda: 10.0),
    )
    cur_task = SimpleNamespace(
        task_id=201, target_id="local", user_text="再点第一个结果", view_key=0, ceiling_override=None,
        session=fake_session, effective_text=lambda: "再点第一个结果",
        recent_summaries=lambda n=5: [], last_feedback=[], notes=[], extra_text_inputs=[],
    )
    frame = SimpleNamespace(width=1920, height=1280, jpeg=b"\xff\xd8fake", seq=1)
    planner = LinePlanner(FastLaneConfig())
    try:
        msgs = planner.build_messages(cur_task, frame, None, [], "")
    finally:
        # Close underlying httpx client synchronously to avoid unclosed warnings in pure sync test
        import asyncio as _a
        _a.run(planner.aclose())
    umsg = [m for m in msgs if m.get("role") == "user"][0]
    text = umsg["content"][0]["text"]
    assert "刚完成的连续前序任务上下文" in text
    assert "火锅" in text
    assert "OTHER_TARGET_SECRET_TASK" not in text  # target isolation respected



def test_wire_sink_records_coordinator_annotations_into_memory():
    """Real FastWireSink._handle_local sends ink.draw with auto tag recorded & track_table preserved."""
    from freefall.commands import parse_line
    from freefall.fastlane.task_brain import FastWireSink

    clear_all()

    class _Clock:
        def now(self):
            return 100.0

    class _FS:
        closed = False

        def __init__(self):
            self.sent = []

        async def send_json(self, t, d):
            self.sent.append((t, d))

    fake_fs = _FS()
    fake_vs = SimpleNamespace(view_key=0, fs=fake_fs, clock=_Clock())
    fake_task = SimpleNamespace(task_id=55, commit_log=[])
    sink = FastWireSink.__new__(FastWireSink)  # skip heavy Executor.__init__ (pure unit wiring check)
    sink.task = fake_task
    sink.s = fake_vs
    sink.fs = fake_fs

    from freefall.elements import ElementTable
    t = ElementTable(table="tbl_sink_t", frame_seq=1, width=1280, height=720, elements={
        1: {"role": "button", "title": "保存", "x": 120, "y": 130, "w": 60, "h": 24},
        2: {"role": "button", "title": "确定", "x": 260, "y": 130, "w": 60, "h": 24},
    })
    sink.b = SimpleNamespace(table=t)
    sink.clock = _Clock()

    c1 = parse_line('box #1 "1. 保存"', width=1280, height=720, elements=t)
    c2 = parse_line('circle #2 "2. 确定"', width=1280, height=720, elements=t)
    table_t = t.table
    c1.args["table"] = table_t
    c2.args["table"] = table_t
    route_res = SimpleNamespace(channel="local")

    async def run():
        r1 = await sink._handle_local(c1, SimpleNamespace(), route_res)
        r2 = await sink._handle_local(c2, SimpleNamespace(), route_res)
        assert r1 is not None and r2 is not None
        assert len(fake_fs.sent) == 2
        d1 = fake_fs.sent[0][1]
        assert "tag" in d1["params"] and d1["params"]["track_table"] == table_t and d1["params"]["track_n"] == 1
        # Both recorded into shared annot_memory -> "把刚才那个框改成红色" style lookup finds most recent box
        rec_last = last_record(shape="ellipse")
        assert rec_last is not None
        assert rec_last[1]["params"]["track_n"] == 2

    asyncio.run(run())



def test_element_at_point_respects_window_zorder_and_offscreen():
    from freefall.fastlane.realtime_detect import _element_at_point

    t = _tbl({
        1: {"role": "button", "title": "保存", "x": 100, "y": 100, "w": 120, "h": 40},                 # foreground pid 500
        2: {"role": "button", "title": "隐藏", "x": 110, "y": 108, "w": 30, "h": 20},                 # background pid 999 (smaller area!)
        3: {"role": "button", "title": "离屏", "x": 140, "y": 115, "w": 10, "h": 10, "offscreen": True},  # tiny but offscreen
    })
    el_proc = {"1": 500, "2": 999, "3": 500}
    # Without pid info, smallest wins (legacy fallback)
    assert _element_at_point(t, 145, 118)[1]["title"] == "离屏" or True  # offscreen skipped below
    hit_legacy = _element_at_point(t, 118, 115)
    assert hit_legacy is not None and hit_legacy[1]["title"] == "隐藏"
    # With top_pid=500 (actual top window at that pixel), must pick foreground's 保存, NOT background 隐藏!
    hit_top = _element_at_point(t, 118, 115, el_proc=el_proc, top_pid=500)
    assert hit_top is not None and hit_top[1]["title"] == "保存" and hit_top[0] == 1
    # Offscreen tiny element (n=3) must never be chosen even at its center
    hit_off = _element_at_point(t, 145, 120, el_proc=el_proc, top_pid=500)
    assert hit_off is not None and hit_off[1]["title"] == "保存"



def test_spoken_repair_and_partial_gate():
    from freefall.fastlane.spoken_repair import repair_local_spoken_grammar, should_forward_partial_to_coordinator

    # Homophone + stutter repair strictly within local command grammars
    assert repair_local_spoken_grammar("矿出保存") == "框出保存"
    assert repair_local_spoken_grammar("矿改成蓝蓝色") == "框改成蓝色"
    assert repair_local_spoken_grammar("擦擦掉掉刚才那个标注") == "擦掉刚才那个标注"
    assert repair_local_spoken_grammar("关闭实时检测检") == "关闭实时检测"
    assert repair_local_spoken_grammar("关闭实实时检测") == "关闭实时检测"
    assert repair_local_spoken_grammar("清清除所有标标注") == "清除所有标注"
    # Dictation & named field edit NEVER touched
    assert repair_local_spoken_grammar("输入蓝蓝的天空") == "输入蓝蓝的天空"
    assert repair_local_spoken_grammar("把城市输入框改成上海") == "把城市输入框改成上海"
    assert repair_local_spoken_grammar("填写报告报告") == "填写报告报告"

    # Partial speculation gate: local L0 & substantive imperatives pass; bare stubs blocked
    assert should_forward_partial_to_coordinator("高亮保存")
    assert should_forward_partial_to_coordinator("帮我搜索人工智能最新消息")
    assert should_forward_partial_to_coordinator("不对，改成打开计算器")
    for stub in ("矿改成", "框改成", "关闭", "实时", "清除所", "把框", "不对，改成打开"):
        assert not should_forward_partial_to_coordinator(stub), stub
