"""Draw annotations (screen boxes / arrows / circles / labels) schema & LineStream tests."""
from __future__ import annotations

from freefall.commands import parse_line
from freefall.elements import ElementTable
from freefall.fastlane.line_rules import LineStream
from freefall.fastlane.protocol import make_envelope, validate_envelope
from freefall.fastlane.task_brain import build_ink_draw_payload


def _table():
    return ElementTable(
        table="t_ann", frame_seq=3, width=1600, height=1000,
        elements={1: {"role": "link", "title": "官网入口", "x": 200, "y": 300, "w": 140, "h": 30}},
    )


def test_line_stream_allows_draw_verbs_and_element_refs():
    t = _table()
    ls = LineStream(width=1600, height=1000, elements=t)
    out = ls.feed('box #1 "官网入口"\narrow #1 "点这里"\ncircle 800 500 40\nlabel 300 200 "提示文字"\nclear\n') + ls.finish()
    assert not ls.off_format and not ls.rejected_terminal
    verbs = [c.verb for c in out]
    assert verbs == ["el_box", "el_arrow", "circle", "label", "clear"], verbs


def test_build_ink_draw_payloads_all_pass_schema():
    t = _table()
    cases = [
        'box #1 "官网入口"',
        'box 100 200 300 80 "标题"',
        'arrow #1 "点这里"',
        'arrow 900 300 370 315 "看这里"',
        'circle #1',
        'circle 800 500 45',
        'ellipse 100 100 200 90',
        'label #1 "标签"',
        'label 200 100 "你好"',
        'text 200 100 "显示文字"',
        'step 1 #1 "第一步"',
        'box #1 "红框" color=red keep',
        'clear',
    ]
    for line in cases:
        c = parse_line(line, width=1600, height=1000, elements=t)
        assert not hasattr(c, "reason") or c.__class__.__name__ == "Command", (line, c)
        payload = build_ink_draw_payload(c, task_id=12345, view_key=0)
        assert payload is not None, line
        # Must pass FastLane wire schema (same validator used by session.send_json)
        validate_envelope(make_envelope("ink.draw", payload, None))

    # Specific geometry checks
    c_box = parse_line('box #1 "官网"', width=1600, height=1000, elements=t)
    p_box = build_ink_draw_payload(c_box, 1, 0)
    assert p_box["shape"] == "rect" and p_box["params"]["x"] == 200 and p_box["params"]["w"] == 140

    c_ar = parse_line('arrow #1 "点"', width=1600, height=1000, elements=t)
    p_ar = build_ink_draw_payload(c_ar, 1, 0)
    assert p_ar["shape"] == "arrow" and p_ar["params"]["x2"] == 270 and p_ar["params"]["y2"] == 315


def test_poly_stroke_pen_payloads_and_cat_curves_pass_schema():
    t = _table()
    for line in [
        "stroke 100 200 160 180 230 230 300 190",
        "pen 100 200 10 5 15 8 20 -3 10 12",
        "marker 200 300 40 0 30 5",
    ]:
        c = parse_line(line, width=1600, height=1000, elements=t)
        p = build_ink_draw_payload(c, task_id=7, view_key=0)
        assert p is not None and p["shape"] == "poly", (line, p)
        assert len(p["params"]["pts"]) >= 2 and p["params"]["width"] > 0
        validate_envelope(make_envelope("ink.draw", p, None))

    # Kawaii cat atomic scene ops + caption payloads all schema-valid
    from freefall.fastlane.ink_commands import cat_scene_ops

    ops = cat_scene_ops(800.0, 450.0, 300.0)
    assert len(ops) >= 18  # pure line-art cat (ears, head contour, eyes, nose, mouth, whiskers, body, paws, tail outline, collar+bell)
    kinds = {o["kind"] for o in ops}
    assert kinds == {"stroke_poly"}  # pure lines only, NO fixed fill blobs!
    scene_pl = {"shape": "scene", "params": {"scene_id": "kawaii_cat_scene", "ops": ops, "text": "AI 画的小猫"}, "ttl_ms": 10000, "task_id": 1, "view_key": 0}
    validate_envelope(make_envelope("ink.draw", scene_pl, None))


def test_sketch_expands_to_smooth_mouse_stroke():
    ls = LineStream(width=1600, height=1000)
    out = ls.feed("sketch 100 100 300 200 500 120\n") + ls.finish()
    verbs = [c.verb for c in out]
    assert not ls.rejected_terminal and not ls.off_format
    assert verbs[0] == "move" and verbs[1] == "hold" and verbs[-1] == "release"
    assert out[1].args.get("key") == "mouse" and out[-1].args.get("key") == "all"
    assert verbs.count("move") >= 10
