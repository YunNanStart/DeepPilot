# -*- coding: utf-8 -*-
"""Spoken instant ink / drawing / cursor-linked annotation helpers + canonical zero-offset cat scene.

All coordinates in `ink.draw` params are FRAME pixels (client maps them via `Mapping` to physical screen).
When `params.anchor == "cursor"`, client positions shapes relative to the real cursor / AI pointer tip
in exact global physical coordinates (zero Python DPI rounding drift).
"""
from __future__ import annotations

import asyncio
import math
import re
import time
from typing import Any

from .instant_zh import match_annotation
from .reflex import try_reflex

from .cat_geom import cat_scene_ops_from_geom
from .task_brain import arrow_tail, build_ink_draw_payload


class contextlib_suppress:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return True



def cat_scene_ops(cx: float, cy: float, size: float = 300.0, outline_only: bool = True) -> list[dict[str, Any]]:
    """Canonical pure line-art cat (`size` = total height in pixels, figure centered at (cx, cy)).
    Uses mathematically shared anchors from `cat_geom` (zero detached paws/tail, zero crossing lines).
    """
    _ = outline_only
    return cat_scene_ops_from_geom(cx, cy, size)


async def draw_cat_on_screen(
    session: Any,
    screen_wh: tuple[int, int],
    center_x: float | None = None,
    center_y: float | None = None,
    size: float = 300.0,
    caption: str = "",
) -> int:
    """Render pure line-art cat atomically on screen overlay (`shape="scene"`, stroke_poly only)."""
    sw, sh = int(screen_wh[0]), int(screen_wh[1])
    cx = float(center_x) if center_x is not None else sw * 0.5
    cy = float(center_y) if center_y is not None else sh * 0.42
    ops = cat_scene_ops(cx, cy, size)
    payload = {
        "shape": "scene",
        "params": {"scene_id": "kawaii_cat_scene", "ops": ops, "text": caption},
        "ttl_ms": 10000,
        "task_id": 1,
        "view_key": 0,
    }
    await session.send_json("ink.draw", payload)
    return len(ops)


def _element_under_point(table: Any, fx: float, fy: float) -> tuple[int, dict] | None:
    """Smallest non-text/non-row visible element containing point (fx, fy) in frame pixels."""
    if table is None:
        return None
    best: tuple[float, int, dict] | None = None
    for n, e in table.elements.items():
        if e.get("role") in ("text", "row", "menu", "menubar", "pane", "window"):
            continue
        x, y, w, h = float(e.get("x", 0)), float(e.get("y", 0)), float(e.get("w", 0)), float(e.get("h", 0))
        if w <= 0 or h <= 0 or w > 1800 or h > 1200:
            continue
        if (x - 2) <= fx <= (x + w + 2) and (y - 2) <= fy <= (y + h + 2):
            area = w * h
            if best is None or area < best[0]:
                best = (area, int(n), e)
    if best is not None:
        return best[1], best[2]
    return None


LAST_SKETCH_TASK: asyncio.Task | None = None
LAST_SKETCH_RESULT: dict[str, Any] | None = None

_PARAM_SHAPES = {
    "heart": ("爱心", "心形", "红心"),
    "star": ("五角星", "星星", "星形"),
    "circle": ("圆圈", "圆形", "圆环"),
    "square": ("方框", "正方形", "方块", "矩形"),
    "wave": ("波浪线", "波浪"),
    "spiral": ("螺旋线", "螺旋", "蚊香"),
    "triangle": ("三角形",),
    "hexagon": ("六边形",),
}


def _parametric_shape_ops(kind: str, cx: float, cy: float, radius: float, color: str = "#1F2937") -> list[dict]:
    pts: list[list[float]] = []
    smooth = False
    closed = False
    if kind == "heart":
        for i in range(65):
            t = 2 * math.pi * i / 64
            x = 16 * (math.sin(t) ** 3)
            y = 13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t)
            pts.append([round(cx + x * (radius / 16.0), 1), round(cy - y * (radius / 16.0), 1)])
        closed = True
        smooth = True
    elif kind == "star":
        for i in range(10):
            ang = -math.pi / 2 + i * math.pi / 5
            r = radius if i % 2 == 0 else radius * 0.42
            pts.append([round(cx + r * math.cos(ang), 1), round(cy + r * math.sin(ang), 1)])
        pts.append(pts[0][:])
        closed = True
        smooth = False
    elif kind == "circle":
        for i in range(49):
            a = 2 * math.pi * i / 48
            pts.append([round(cx + radius * math.cos(a), 1), round(cy + radius * math.sin(a), 1)])
        closed = True
        smooth = True
    elif kind == "square":
        r = radius * 0.85
        pts = [[round(cx - r, 1), round(cy - r, 1)], [round(cx + r, 1), round(cy - r, 1)],
               [round(cx + r, 1), round(cy + r, 1)], [round(cx - r, 1), round(cy + r, 1)], [round(cx - r, 1), round(cy - r, 1)]]
        closed = True
        smooth = False
    elif kind == "wave":
        for i in range(57):
            u = i / 56
            pts.append([round(cx - radius * 1.8 + u * radius * 3.6, 1), round(cy + math.sin(u * math.pi * 6) * (radius * 0.32), 1)])
    elif kind == "spiral":
        for i in range(90):
            u = i / 89
            a = u * math.pi * 7
            r = radius * (0.08 + 0.92 * u)
            pts.append([round(cx + r * math.cos(a), 1), round(cy + r * math.sin(a), 1)])
        smooth = True
    elif kind == "triangle":
        for i in range(4):
            a = -math.pi / 2 + i * 2 * math.pi / 3
            pts.append([round(cx + radius * math.cos(a), 1), round(cy + radius * math.sin(a), 1)])
        closed = True
    elif kind == "hexagon":
        for i in range(7):
            a = i * math.pi / 3
            pts.append([round(cx + radius * math.cos(a), 1), round(cy + radius * math.sin(a), 1)])
        closed = True
    return [{"kind": "stroke_poly", "pts": pts, "width": 5.0, "color": color, "closed": closed, "smooth": smooth, "alpha": 1.0}]


async def draw_model_sketch(
    session_fs: Any,
    subject: str,
    screen_wh: tuple[int, int],
    *,
    center_frame_xy: tuple[float, float] | None = None,
    into_mspaint: bool = False,
    model: str = "kimi-k3.2-flash",
    effort: str = "low",
    flush_wait_s: float = 0.0,
    ttl_ms: int = 10000,
) -> dict[str, Any]:
    """General ANY-subject sketch: streams model `stroke` polylines and draws them progressively.

    - Overlay mode: progressive SDF line-art scene drawn stroke-by-stroke as tokens stream out.
    - Mspaint mode: prepares mspaint concurrently with LLM TTFT, then draws each completed stroke
      with real mouse `pdrag` as soon as that stroke finishes generating.
    """
    global LAST_SKETCH_RESULT
    from .config import FastLaneConfig
    from .sketch import map_norm_stroke_to_box, stream_sketch_events

    cfg = FastLaneConfig()
    sw, sh = max(320, int(screen_wh[0])), max(240, int(screen_wh[1]))
    cx_f = float(center_frame_xy[0]) if center_frame_xy is not None else sw * 0.5
    cy_f = float(center_frame_xy[1]) if center_frame_xy is not None else sh * 0.43
    side_f = min(sw, sh) * 0.56
    half = side_f * 0.5
    bx0 = max(20.0, min(sw - side_f - 20.0, cx_f - half))
    by0 = max(40.0, min(sh - side_f - 40.0, cy_f - half))
    frame_box = (bx0, by0, bx0 + side_f, by0 + side_f)

    t0 = time.monotonic()
    loop = asyncio.get_running_loop()
    cur_map: dict[int, tuple[list[tuple[float, float]], bool]] = {}
    last_push = [0.0]

    def build_scene_ops() -> list[dict]:
        ops = []
        for idx in sorted(cur_map.keys()):
            npts, closed = cur_map[idx]
            if len(npts) < 2:
                continue
            fpts = map_norm_stroke_to_box(npts, frame_box)
            ops.append({
                "kind": "stroke_poly",
                "pts": fpts,
                "width": 4.8,
                "color": "#1F2937",
                "closed": closed,
                "smooth": len(fpts) >= 4 and not (len(fpts) <= 3),
                "alpha": 1.0,
            })
        return ops

    async def push_scene():
        ops = build_scene_ops()
        if not ops:
            return False
        await session_fs.send_json("ink.draw", {
            "shape": "scene",
            "params": {"scene_id": "live_model_sketch", "ops": ops, "text": ""},
            "ttl_ms": ttl_ms, "task_id": 1, "view_key": 0,
        })
        last_push[0] = loop.time()
        return True

    if into_mspaint:
        import time as _t

        from .mspaint_draw import draw_one_norm_stroke, prepare_mspaint_canvas

        prep_holder: list[dict] = []

        prep_task = asyncio.create_task(prepare_mspaint_canvas(session_fs))

        async def _prep_wrap():
            p = await prep_task
            prep_holder.append(p)
            return p

        q: asyncio.Queue = asyncio.Queue()
        first_pen_ms: list[float | None] = [None]
        first_stroke_done_ms: list[float | None] = [None]
        outcomes: list[str] = []
        stroke_times: list[float] = []

        async def worker():
            prep = await _prep_wrap()
            while True:
                item = await q.get()
                if item is None:
                    break
                npts, closed_s = item
                outcome, dt_ms = await draw_one_norm_stroke(session_fs, prep, npts, closed=closed_s)
                now_ms = (_t.monotonic() - t0) * 1000.0
                outcomes.append(outcome)
                stroke_times.append(round(dt_ms, 1))
                if first_stroke_done_ms[0] is None and outcome == "executed":
                    first_stroke_done_ms[0] = round(now_ms, 1)
                if first_pen_ms[0] is None and outcome == "executed":
                    first_pen_ms[0] = round(now_ms - dt_ms, 1)
                await asyncio.sleep(0.11)

        wtask = asyncio.create_task(worker())
        first_ink_ms = None
        n_done = 0
        raw_text = ""
        try:
            async for ev in stream_sketch_events(subject, cfg, model=model, effort=effort, max_strokes=16):
                if ev.get("kind") == "raw_done":
                    raw_text = ev.get("raw", "")
                    continue
                if first_ink_ms is None:
                    first_ink_ms = round((loop.time() - t0) * 1000.0, 1)
                if ev["kind"] == "done":
                    q.put_nowait((ev["pts"], ev["closed"]))
                    n_done += 1
        finally:
            q.put_nowait(None)
            await wtask
        if flush_wait_s > 0:
            await asyncio.sleep(flush_wait_s)
        total_ms = round((loop.time() - t0) * 1000.0, 1)
        res = {
            "subject": subject, "mode": "mspaint_real_mouse", "model": model,
            "llm_first_event_ms": first_ink_ms, "first_mouse_pen_down_ms": first_pen_ms[0],
            "first_mouse_stroke_done_ms": first_stroke_done_ms[0], "total_ms": total_ms,
            "strokes_done_llm": n_done, "strokes_executed": sum(1 for o in outcomes if o == "executed"),
            "per_stroke_exec_ms": stroke_times, "outcomes": outcomes, "raw_text": raw_text,
            "canvas_phys": prep_holder[0]["canvas_phys"] if prep_holder else None,
            "safe_box": prep_holder[0]["safe_box"] if prep_holder else None,
        }
        LAST_SKETCH_RESULT = res
        return res

    # Overlay progressive mode
    first_ink_ms = None
    first_drawn_ms = None
    n_done = 0
    pushes = 0
    raw_text = ""
    async for ev in stream_sketch_events(subject, cfg, model=model, effort=effort, max_strokes=16):
        if ev.get("kind") == "raw_done":
            raw_text = ev.get("raw", "")
            continue
        now_ms = round((loop.time() - t0) * 1000.0, 1)
        if first_ink_ms is None:
            first_ink_ms = now_ms
        cur_map[ev["index"]] = (ev["pts"], bool(ev["closed"]) if ev["kind"] == "done" else False)
        should_push = False
        if ev["kind"] == "done":
            n_done += 1
            should_push = True
        elif (loop.time() - last_push[0]) >= 0.11:
            should_push = True
        if should_push:
            pushed = await push_scene()
            if pushed:
                pushes += 1
                if first_drawn_ms is None:
                    first_drawn_ms = round((loop.time() - t0) * 1000.0, 1)
    await push_scene()
    total_ms = round((loop.time() - t0) * 1000.0, 1)
    res = {
        "subject": subject, "mode": "overlay", "model": model,
        "llm_first_event_ms": first_ink_ms, "first_screen_drawn_ms": first_drawn_ms,
        "total_ms": total_ms, "strokes_done_llm": n_done, "scene_pushes": pushes, "raw_text": raw_text,
    }
    LAST_SKETCH_RESULT = res
    return res


def spawn_model_sketch(*args, **kwargs) -> asyncio.Task:
    global LAST_SKETCH_TASK
    LAST_SKETCH_TASK = asyncio.create_task(draw_model_sketch(*args, **kwargs), name="fastlane-model-sketch")
    return LAST_SKETCH_TASK


# ---------------- Local annotation tag registry (supports in-place modify & single-item delete) ----------------
_ANNOT_SEQ = [0]
_ANNOT_TAGS: list[str] = []
_ANNOT_RECORDS: dict[str, dict] = {}


async def _send_tagged(session_fs: Any, payload: dict, tag: str | None = None, record: bool = True) -> None:
    from freefall.fastlane.annot_memory import prepare_outgoing

    if tag is not None:
        payload = dict(payload)
        payload["params"] = {**payload.get("params", {}), "tag": tag}
    if record:
        prepare_outgoing(payload)  # records into shared annot_memory (also preserves track_table/track_n)
    await session_fs.send_json("ink.draw", payload)


_COLOR_ZH = {
    "红": "#EF4444", "红色": "#EF4444", "橙": "#F59E0B", "橙色": "#F59E0B",
    "黄": "#EAB308", "黄色": "#EAB308", "绿": "#22C55E", "绿色": "#22C55E",
    "蓝": "#3B82F6", "蓝色": "#3B82F6", "紫": "#8B5CF6", "紫色": "#8B5CF6",
    "粉": "#EC4899", "粉色": "#EC4899", "黑": "#1E2430", "黑色": "#1E2430",
}


def _extract_color_zh(s: str) -> str | None:
    m = re.search(r"(红色|蓝色|绿色|橙色|黄色|紫色|粉色|黑色|[红蓝绿橙黄紫粉])色?", s)
    if m:
        tok = m.group(1)
        return _COLOR_ZH.get(tok) or _COLOR_ZH.get(tok.rstrip("色") + "色") or _COLOR_ZH.get(tok[0])
    return None


async def _try_modify_spoken_annotation(s_c: str, session_fs: Any, table: Any, screen_wh: tuple[int, int]) -> bool:
    """Local zero-LLM in-place modification of recent annotations from ANY source (local / L0 named / model)."""
    from freefall.fastlane.annot_memory import last_record, replace_record

    if session_fs is None:
        return False

    # 1) Erase ONLY the most recent annotation (all sources, via its tag)
    if re.search(r"(刚才|最后|上一个)", s_c) and re.match(r"^(?:擦掉|删掉|删除|去掉|清除)", s_c) and re.search(r"(标注|框|圈|箭头|字)$", s_c):
        found = last_record()
        from freefall.fastlane.annot_memory import prepare_outgoing as _po

        if found is not None:
            last_tag, _ = found
            er_pl = {"shape": "erase_tag", "params": {"tag": last_tag}, "ttl_ms": 100, "task_id": 1, "view_key": 0}
            _po(er_pl)
            await session_fs.send_json("ink.draw", er_pl)
        else:
            er_pl = {"shape": "erase_last", "params": {}, "ttl_ms": 100, "task_id": 1, "view_key": 0}
            _po(er_pl)
            await session_fs.send_json("ink.draw", er_pl)
        return True

    # 2) Change last text/caption wording: "把刚才的字改成 XXX" / "把字幕改成 XXX"
    m_txt = re.match(r"^(?:把)?(?:刚才|最后|之前)?(?:那个|这个)?(?:标注)?的?(?:字|字幕|文字|提示|写的字|那句话)(?:内容)?(?:改成|换成|改为|修改为)[：: ]*(.+)$", s_c)
    if m_txt:
        new_txt = m_txt.group(1).strip().strip("“”\"' ")
        if new_txt and len(new_txt) <= 90:
            found_txt = last_record(text_only=True)
            if found_txt is not None:
                tgt_tag, rec = found_txt
                rec["params"] = {**rec["params"], "text": new_txt[:100]}
                rec["params"]["tag"] = tgt_tag
                replace_record(tgt_tag, rec)
                await session_fs.send_json("ink.draw", rec)
                return True
            # No text tag in memory -> send fresh tagged text near cursor
            payload_t = {"shape": "text", "params": {"anchor": "cursor", "text": new_txt[:100], "tag": "u_last_text"}, "color": "#141820", "ttl_ms": 8000, "task_id": 1, "view_key": 0}
            replace_record("u_last_text", payload_t)
            await session_fs.send_json("ink.draw", payload_t)
            return True

    # 3) Change color of last box/circle/arrow/any: "把框改成蓝色" (preserves track_table/track_n inside params!)
    col = _extract_color_zh(s_c)
    if col and re.search(r"(框|圈|箭头|标注|颜色|刚才那个|上一个)", s_c) and re.search(r"(改成|换成|改为|变)(?:红色|蓝色|绿色|橙色|黄色|紫色|粉色|黑色|[红蓝绿橙黄紫粉])", s_c):
        target_shape = "rect" if "框" in s_c else ("ellipse" if "圈" in s_c else ("arrow" if "箭头" in s_c else None))
        found_c = last_record(shape=target_shape) if target_shape else last_record()
        if found_c is not None:
            tag_c, rec_c = found_c
            if rec_c.get("shape") in ("rect", "ellipse", "arrow", "poly", "text"):
                rec_c["color"] = col
                rec_c["params"]["tag"] = tag_c
                replace_record(tag_c, rec_c)
                await session_fs.send_json("ink.draw", rec_c)
                return True

    # 4) Resize last rect/ellipse: "把框放大一点" / "圈小一点" (center preserved, track_* preserved)
    m_sc = re.match(r"^(?:把)?(?:刚才|最后)?(?:那个|这个)?(?:标注)?的?(框|圈|方框|椭圆)(?:再)?(放大|大一点|变大|缩小|小一点|变小)(?:一点)?$", s_c)
    if m_sc:
        factor = 1.25 if m_sc.group(2) in ("放大", "大一点", "变大") else 0.8
        found_s = last_record()
        if found_s is not None:
            tag_s, rec_s = found_s
            if rec_s.get("shape") in ("rect", "ellipse") and rec_s["params"].get("w") and not rec_s["params"].get("anchor"):
                p = rec_s["params"]
                cx_c = float(p["x"]) + float(p["w"]) * 0.5
                cy_c = float(p["y"]) + float(p["h"]) * 0.5
                nw = max(20.0, float(p["w"]) * factor)
                nh = max(16.0, float(p["h"]) * factor)
                rec_s["params"] = {**p, "x": round(cx_c - nw * 0.5, 1), "y": round(cy_c - nh * 0.5, 1), "w": round(nw, 1), "h": round(nh, 1), "tag": tag_s}
                replace_record(tag_s, rec_s)
                await session_fs.send_json("ink.draw", rec_s)
                return True

    return False


async def handle_spoken_ink(
    text: str,
    session: Any,
    table: Any = None,
    screen_wh: tuple[int, int] = (1440, 960),
    *,
    cursor_phys: tuple[float, float] | None = None,
    phys_wh: tuple[int, int] | None = None,
    background_mspaint: bool = False,
) -> bool:
    """Local zero-LLM spoken drawing & annotation commands.

    - Default text / live captions follow the mouse pointer head (`anchor="cursor"`).
    - "圈这里 / 框这里 / 箭头指这里" annotates the UI element under the mouse (or cursor point).
    - "画小猫" draws pure line-art cat (in real mspaint with mouse lines when Paint is foreground or asked).
    """
    s = re.sub(r"^(?:请|帮我|麻烦|给我|快|立刻)\s*", "", (text or "").strip())
    s = re.sub(r"[。！!]+$", "", s).strip()
    from freefall.fastlane.spoken_repair import repair_local_spoken_grammar

    s_clean = repair_local_spoken_grammar(s.rstrip("，, ")).rstrip("，, ")
    if not s_clean or session is None or session.closed:
        return False
    sw, sh = max(320, int(screen_wh[0])), max(240, int(screen_wh[1]))

    # 0) Real-time detection commands (target watch / screen change watch / mouse inspect / stop)
    from .realtime_detect import handle_realtime_spoken

    if await handle_realtime_spoken(s_clean, session, table, (sw, sh), cursor_phys=cursor_phys, phys_wh=phys_wh):
        return True

    # 0b) In-place annotation modification (change text/color/size, erase just last mark)
    if await _try_modify_spoken_annotation(s_clean, session, table, (sw, sh)):
        return True

    # Cursor in frame coords (for local element hit-testing only; drawing itself uses client's exact cursor anchor)
    cur_fx, cur_fy = sw * 0.5, sh * 0.45
    if cursor_phys is not None and phys_wh is not None and phys_wh[0] > 0 and phys_wh[1] > 0:
        cur_fx = cursor_phys[0] * (sw / phys_wh[0])
        cur_fy = cursor_phys[1] * (sh / phys_wh[1])

    # Leave task cancellation and the desktop shortcut to the coordinator.
    if s_clean in ("取消", "显示桌面"):
        return False

    # 0c) Clear conversational subtitles only (never touch user annotations)
    if s_clean in ("清除字幕", "关闭字幕", "隐藏字幕", "关掉字幕"):
        from freefall.fastlane.subtitle import clear_subtitles

        await clear_subtitles(session)
        return True

    # 1) Clear annotations
    if re.match(r"^(?:清除|清空|擦掉|擦除|去掉|取消)(?:屏幕|这里|鼠标)?(?:所有)?(?:标注|画笔|涂鸦|画的线|圈|框|画|字)?$", s_clean):
        await _send_tagged(session, {"shape": "clear", "params": {}, "ttl_ms": 200, "task_id": 1, "view_key": 0})
        return True



    # 3) Cursor-anchored circle / box / arrow (element under cursor if available -> exact!)
    here_hit = _element_under_point(table, cur_fx, cur_fy) if cursor_phys is not None and phys_wh is not None and re.search(r"(?:这里|这儿|鼠标这|指的这个|这个)", s_clean) else None

    m_circle_here = re.match(r"^(?:把|将)?(?:这里|这儿|鼠标这里?|指的这个)(?:圈起来|圈一下|圈住|画个圈)$", s_clean)
    if m_circle_here or re.match(r"^(?:圈一下这里|圈一下这儿|圈这里|圈一下鼠标这里?)$", s_clean):
        if here_hit is not None:
            _, e = here_hit
            x, y, w, h = float(e["x"]), float(e["y"]), float(e["w"]), float(e["h"])
            await _send_tagged(session, {
                "shape": "ellipse", "params": {"x": x - 3.0, "y": y - 4.0, "w": max(12.0, w + 6.0), "h": max(12.0, h + 8.0)},
                "color": _extract_color_zh(s_clean) or "#F59E0B", "ttl_ms": 9000, "task_id": 1, "view_key": 0,
            })
        else:
            await _send_tagged(session, {
                "shape": "ellipse", "params": {"anchor": "cursor", "w": 140, "h": 90},
                "color": _extract_color_zh(s_clean) or "#F59E0B", "ttl_ms": 9000, "task_id": 1, "view_key": 0,
            })
        return True

    m_box_here = re.match(r"^(?:把|将)?(?:这里|这儿|鼠标这里?|指的这个)(?:框起来|框一下|框住|标出来)$", s_clean)
    if m_box_here or re.match(r"^(?:框一下这里|框这里|标注一下这里|标注这里)$", s_clean):
        if here_hit is not None:
            _, e = here_hit
            x, y, w, h = float(e["x"]), float(e["y"]), float(e["w"]), float(e["h"])
            await _send_tagged(session, {
                "shape": "rect", "params": {"x": x - 3.0, "y": y - 3.0, "w": max(12.0, w + 6.0), "h": max(12.0, h + 6.0), "text": ""},
                "color": _extract_color_zh(s_clean) or "#22C55E", "ttl_ms": 9000, "task_id": 1, "view_key": 0,
            })
        else:
            await _send_tagged(session, {
                "shape": "rect", "params": {"anchor": "cursor", "w": 160, "h": 86, "text": ""},
                "color": "#22C55E", "ttl_ms": 9000, "task_id": 1, "view_key": 0,
            })
        return True

    m_arrow_here = re.match(r"^(?:用)?箭头(?:指一下|指向|指着|指)?(?:这里|这儿|鼠标这里?)$", s_clean)
    if m_arrow_here:
        if here_hit is not None:
            _, e = here_hit
            ex, ey, ew, eh = float(e["x"]), float(e["y"]), float(e["w"]), float(e["h"])
            cx, cy = ex + ew * 0.5, ey + eh * 0.5
            sx, sy = arrow_tail(cx, cy, sw, sh)
            await _send_tagged(session, {
                "shape": "arrow", "params": {"x": sx, "y": sy, "x2": cx, "y2": cy, "text": ""},
                "color": "#EF4444", "ttl_ms": 9000, "task_id": 1, "view_key": 0,
            })
        else:
            await _send_tagged(session, {
                "shape": "arrow", "params": {"anchor": "cursor", "text": ""},
                "color": "#EF4444", "ttl_ms": 9000, "task_id": 1, "view_key": 0,
            })
        return True

    # 4) General drawing / sketching: parametric basic shapes (instant) OR model line-art sketch for ANY subject!
    want_paint = bool(re.search(r"(?:画图|画板|paint|鼠标画)", s_clean, re.I))
    m_any_draw = re.match(
        r"^(?:帮我)?(?:画|绘制|画出)(?:一下|一幅|一张|一只|一个|一条|一朵|一棵|只|个|条|朵|棵)?\s*(.{1,18}?)(?:在屏幕上|在画图里|在画板里|用鼠标|好吗|吧|呀|啊)?$",
        s_clean,
    )
    if m_any_draw:
        subject_raw = m_any_draw.group(1).strip(" ，,。:：")
        # Clean connector phrases like "一个小猫" residue or "个小狗"
        subject_raw = re.sub(r"^(?:一)?(?:只|个|朵|条|棵|张|幅)(?=[^0-9])", "", subject_raw) if len(subject_raw) > 2 else subject_raw
        # Parametric basic shapes -> instant zero-LLM pure parametric curves
        pk = None
        for key, aliases in _PARAM_SHAPES.items():
            if any(a in subject_raw for a in aliases):
                pk = key
                break
        if pk is not None:
            col = "#E11D48" if pk == "heart" else "#1F2937"
            ops = _parametric_shape_ops(pk, cur_fx if "这里" in s_clean else sw * 0.5, cur_fy if "这里" in s_clean else sh * 0.44,
                                        min(sw, sh) * 0.20, col)
            await _send_tagged(session, {
                "shape": "scene", "params": {"scene_id": "param_shape_scene", "ops": ops, "text": ""},
                "ttl_ms": 10000, "task_id": 1, "view_key": 0,
            })
            return True

        # Reject empty / pure command words that aren't subjects
        clean_subj = subject_raw.strip()
        if clean_subj and clean_subj not in ("一下", "个", "一只", "一个"):
            # Remove trailing "在这里画" placement suffixes
            near_here = bool(re.search(r"(?:在这里|在鼠标|鼠标这)", s_clean))
            clean_subj = re.sub(r"(?:在这里|在鼠标这里?|在鼠标旁边)$", "", clean_subj).strip()
            if clean_subj and len(clean_subj) <= 18:
                if not want_paint:
                    try:
                        from .mspaint_draw import is_mspaint_foreground

                        want_paint = bool(is_mspaint_foreground())
                    except Exception:
                        want_paint = False
                center_xy = (cur_fx, cur_fy) if near_here else None
                task = spawn_model_sketch(
                    session, clean_subj, (sw, sh),
                    center_frame_xy=center_xy, into_mspaint=want_paint, flush_wait_s=0.0,
                )
                _ = background_mspaint
                # Expose task on session for tests/diagnostics without blocking live ASR
                with contextlib_suppress():
                    session._last_sketch_task = task
                return True

    # 5) Text captions:
    #    - Explicit "在屏幕中央/底部写..." -> fixed position via exact tight-center `text` anchor
    #    - Default "写个字/显示文字/在这里写..." -> follows mouse head (100% transparent background)
    m_txt = re.match(r"^(?:在(屏幕中央|屏幕底部|屏幕中间|屏幕上|这里|鼠标旁边))?(?:写|写上|显示)(?:一行字|文字|字|提示|字幕)?[：:，, ]*(.+)$", s_clean)
    if m_txt:
        place = m_txt.group(1) or ""
        content = m_txt.group(2).strip().strip("“”\"' ")
        content = re.sub(r"^(?:写着|上是)", "", content).strip()
        explicit = bool(place) or ("字幕" in s_clean) or s_clean.startswith(("在屏幕上", "在桌面", "显示文字", "显示字", "写字幕", "写提示", "显示提示", "写个字", "写一句话"))
        # Never draw text on screen for ordinary "写..." dictation: only explicit screen/caption requests draw!
        if content and explicit and len(content) <= 100 and not re.match(r"^(?:进|好|一|这)$", content):
            if place in ("屏幕中央", "屏幕中间"):
                payload = {"shape": "text", "params": {"x": sw * 0.5, "y": sh * 0.48, "text": content[:90]}, "color": "#1E2430", "ttl_ms": 8000, "task_id": 1, "view_key": 0}
                await _send_tagged(session, payload)
                return True
            if place == "屏幕底部" or s_clean.startswith("在屏幕上写"):
                payload = {"shape": "text", "params": {"x": sw * 0.5, "y": sh * 0.80, "text": content[:90]}, "color": "#1E2430", "ttl_ms": 8000, "task_id": 1, "view_key": 0}
                await _send_tagged(session, payload)
                return True
            # Default: show near mouse head (static tagged text annotation at cursor, no follow animation)
            await _send_tagged(session, {
                "shape": "text", "params": {"anchor": "cursor", "text": content[:90]}, "color": "#141820", "ttl_ms": 8000, "task_id": 1, "view_key": 0,
            })
            return True

    # Same local resolver for callers that draw directly without a coordinator.
    if match_annotation(s_clean):
        result = try_reflex(s_clean, source="text", is_final=True, table=table)
        if result.matched and result.note == "l0_annotate":
            for cmd in result.commands:
                payload = build_ink_draw_payload(cmd, task_id=1, view_key=0)
                if payload is not None:
                    await _send_tagged(session, payload)
            return True
    return False
