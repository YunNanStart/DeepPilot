# -*- coding: utf-8 -*-
"""Tests for visual locate-and-mark & uninterrupted listening fixes."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from freefall.fastlane.instant_zh import match_annotation
from freefall.fastlane.visual_locate import (
    direction_zh,
    extract_locate_target,
    find_local_target_matches,
    is_locate_question,
    parse_vision_bbox_json,
)


class FakeSession:
    def __init__(self, table):
        self.sent = []
        self.closed = False
        fr = SimpleNamespace(width=1280, height=720, jpeg=b"\xff\xd8fake")
        self.views = [SimpleNamespace(ring=SimpleNamespace(newest=lambda: fr), element_store=SimpleNamespace(latest=table))]
        self.table_meta = {}
        self.foreground = None

    async def send_json(self, kind, data):
        self.sent.append((kind, data))


def test_match_annotation_strips_yixia_and_excludes_where_questions():
    # "标注一下保存" -> target must be "保存", NOT "一下保存"
    m1 = match_annotation("帮我标注一下保存")
    assert m1 is not None and m1["names"] == ["保存"], m1
    # "帮我标注一下输入框在哪里" must NOT go into local L0 annotate (would say 没有找到唯一目标)!
    m2 = match_annotation("帮我标注一下输入框在哪里")
    assert m2 is None, m2
    m3 = match_annotation("标注一下孙悟空在哪里")
    assert m3 is None, m3
    # Plain normal L0 annotations still work
    m4 = match_annotation("用蓝色框出保存和确定")
    assert m4 is not None and m4["names"] == ["保存", "确定"], m4


def test_target_extraction_and_locate_question():
    assert extract_locate_target("帮我标注一下孙悟空在哪里") == "孙悟空"
    assert extract_locate_target("帮我标注一下输入框在哪里") == "输入框"
    assert extract_locate_target("孙悟空在哪里") == "孙悟空"
    assert is_locate_question("帮我标注一下输入框在哪里") is True
    assert is_locate_question("打开记事本") is False


def test_local_uia_finds_input_by_role_even_without_title():
    t = SimpleNamespace(table="t_v", width=1280, height=720, elements={
        1: {"role": "button", "title": "保存", "x": 300, "y": 300, "w": 80, "h": 32},
        2: {"role": "edit", "title": "", "x": 400, "y": 220, "w": 220, "h": 30},  # title empty, role edit!
    })
    hits = find_local_target_matches(t, "输入框")
    assert hits and hits[0][0] == 2


def test_parse_vision_bbox_json_robust():
    d1 = parse_vision_bbox_json('{"found": true, "x": 400, "y": 300, "w": 100, "h": 120, "desc": "中间"}')
    assert d1 and d1["found"] and d1["x"] == 400
    d2 = parse_vision_bbox_json('好的：```json\n{"found": true, "x": 500, "y": 400, "w": 120, "h": 120}\n```')
    assert d2 and d2["found"]
    d3 = parse_vision_bbox_json('{"found": false}')
    assert d3 == {"found": False}
    assert parse_vision_bbox_json("no json here") is None


def test_handle_locate_local_role_draws_without_vlm():
    from freefall.fastlane.visual_locate import handle_locate_spoken

    t = SimpleNamespace(table="t_v2", width=1280, height=720, elements={
        2: {"role": "edit", "title": "城市", "x": 300, "y": 250, "w": 200, "h": 30},
    })
    s = FakeSession(t)

    async def run():
        ok = await handle_locate_spoken("帮我标注一下输入框在哪里", s, t, SimpleNamespace())
        assert ok
        kinds = [k for k, _ in s.sent]
        assert "say" in kinds
        shapes = [d["shape"] for k, d in s.sent if k == "ink.draw"]
        assert "rect" in shapes and "arrow" in shapes
        says = [d["text"] for k, d in s.sent if k == "say"]
        assert "没有找到唯一目标" not in says[0] and "输入框" in says[0]

    asyncio.run(run())


def test_chat_payload_max_tokens_avoids_mid_sentence_cut():
    # Verify chat_reply module uses generous token budget (>=200) so hidden reasoning can't truncate visible text
    import inspect
    import freefall.fastlane.chat_reply as cr
    src = inspect.getsource(cr.stream_chat_reply)
    import re
    m = re.search(r'"max_tokens":\s*(\d+)', src)
    assert m and int(m.group(1)) >= 200, src[:400]
