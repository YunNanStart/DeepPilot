# -*- coding: utf-8 -*-
"""Smart on-screen target locate + mark ("帮我标注一下输入框在哪里" / "标注一下孙悟空在哪里").

Two stages:
1) Local UIA instant match (<5ms, zero LLM): understands control TYPE words like 输入框 (role edit) as well as titles.
   Draws tracked green box + arrow immediately.
2) Visual VLM fallback (local 18888 kimi vision): screenshots current screen, asks model for normalized bounding box
   of non-UIA visual targets (characters in games/images like 孙悟空, icons, graphics), draws box + arrow on screen
   and replies with a short spoken subtitle describing location.

NEVER emits the canned robot phrase "没有找到唯一目标，请说出完整名称…".
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from typing import Any

import httpx

_SHARED_VISION_CLIENT: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _SHARED_VISION_CLIENT
    if _SHARED_VISION_CLIENT is None or _SHARED_VISION_CLIENT.is_closed:
        _SHARED_VISION_CLIENT = httpx.AsyncClient(timeout=httpx.Timeout(18.0, connect=2.5))
    return _SHARED_VISION_CLIENT


async def close_vision_client() -> None:
    global _SHARED_VISION_CLIENT
    if _SHARED_VISION_CLIENT is not None and not _SHARED_VISION_CLIENT.is_closed:
        await _SHARED_VISION_CLIENT.aclose()
    _SHARED_VISION_CLIENT = None


def is_locate_question(text: str) -> bool:
    """Matches 'X在哪里 / X在哪儿 / 帮我标注一下X在哪里 / 找一下屏幕上的X' style requests."""
    s = re.sub(r"^(?:请|帮我|麻烦|给我)\s*", "", (text or "").strip().strip("。！!？? "))
    if not s or len(s) > 50:
        return False
    if re.search(r"(?:在哪里|在哪儿|在哪|在哪个位置|在什么地方)$", s):
        # Exclude pure meta chat about assistant itself (e.g. "你刚才在哪里..." rarely, still visual check ok)
        return True
    # Explicit visual find phrasing: "帮我找一下屏幕上的X" / "标注一下图里的X" / "找出橙色笑脸并标注一下"
    if re.search(r"(?:标注|框出|圈出|找出)(?:一下)?(?:屏幕|画面|图|图片)里(?:的)?", s):
        return True
    if re.search(r"^(?:帮我|请)?(?:找出|找出来|定位到?)(.+?)(?:并标注一下|并标出来|并框出来|标出来)?$", s):
        return True
    if re.search(r"^.+?(?:并标注一下|并标出来|并框出来)$", s):
        return True
    return False


def extract_locate_target(text: str) -> str:
    s = (text or "").strip().strip("。！!？? ")
    s = re.sub(r"^(?:请|麻烦)?(?:帮我|给我)?", "", s).strip()
    # Peel verbs one or more times ("标注一下框出" unlikely, just peel clean prefix)
    s = re.sub(r"^(?:标注|框出|圈出|圈住|标出|找出|找一下|找找|找|看一下|看下|看看|说一下|说下|说一下|告诉一下)\s*", "", s)
    s = re.sub(r"^(?:一下)\s*", "", s).strip()
    # Cut at where-is question suffix
    s = re.split(r"(?:在哪里|在哪儿|在哪|在哪个位置|在什么地方)", s)[0].strip(" 的，,")
    # Strip explicit trailing mark requests like "并标注一下" / "并标出来" / "并框出来"
    s = re.sub(r"(?:并)?(?:标注一下|标出来|框出来|框一下|标注)$", "", s).strip(" 的，,")
    # Strip trailing politeness particles
    s = re.sub(r"(?:呢|吗|呀|吧)+$", "", s).strip(" 的")
    s = re.sub(r"^(?:屏幕上的|屏幕里|画面里的|画面中的|图里的|图里的|图片里的|图上的|这个|那个|那个叫)\s*", "", s).strip(" 的")
    return s[:24]


def find_local_target_matches(table: Any, target: str, fg_pid: int | None = None) -> list[tuple[int, dict]]:
    """Match target in UIA table by control ROLE type (输入框/按钮/下拉框) OR title substring."""
    if table is None or not target:
        return []
    t = target.strip()
    t_clean = re.sub(r"(?:按钮|图标|控件)$", "", t).strip() or t

    def _fg_ok(n: int) -> bool:
        if not fg_pid:
            return True
        # caller passes pre-filtered table or we prefer fg_pid via score below
        return True

    is_input_type = any(k in t for k in ("输入框", "文本框", "编辑框")) and len(t) <= 6
    is_button_type = ("按钮" in t) and len(t) <= 6
    is_combo_type = ("下拉" in t)

    role_hits: list[tuple[float, int, dict]] = []
    title_hits: list[tuple[float, int, dict]] = []

    for n, e in table.elements.items():
        if e.get("offscreen") or e.get("enabled") is False or e.get("role") == "password":
            continue
        x, y, w, h = (float(e.get(k, 0)) for k in ("x", "y", "w", "h"))
        if w < 12 or h < 8:
            continue
        role = str(e.get("role") or "")
        title = str(e.get("title") or "").strip()
        area = w * h

        if is_input_type and role in ("edit", "field", "document", "combo"):
            if role == "document" and h < 40:
                pass
            role_hits.append((area, int(n), e))
            continue
        if is_button_type and role == "button":
            role_hits.append((area, int(n), e))
            continue
        if is_combo_type and role == "combo":
            role_hits.append((area, int(n), e))
            continue

        if title and t_clean and t_clean.lower() in title.lower():
            pos = title.lower().find(t_clean.lower())
            # Prefer exact title, smaller area, role interactive (not pane/text label)
            role_pen = 0.0 if role in ("button", "edit", "menuitem", "tabitem", "check", "radio", "link", "combo") else 1.0e9
            exact_bonus = 0.0 if title == t_clean else area * 0.05
            key = (role_pen + pos * 1000.0 + exact_bonus + area * 0.0005, int(n), e)
            title_hits.append(key)

    chosen = role_hits if role_hits else title_hits
    chosen.sort(key=lambda item: item[0])
    # Dedup nested duplicates (same bounds within 4px)
    out: list[tuple[int, dict]] = []
    seen_bounds: list[tuple[float, float]] = []
    for _, n, e in chosen:
        b = (round(float(e["x"]) / 6), round(float(e["y"]) / 6))
        if b in seen_bounds:
            continue
        seen_bounds.append(b)
        out.append((n, e))
        if len(out) >= 3:
            break
    return out


def parse_vision_bbox_json(raw_text: str) -> dict | None:
    """Robustly parse model JSON response even wrapped in ```json fences or extra prose."""
    s = (raw_text or "").strip()
    if not s:
        return None
    m = re.search(r"\{[^{}]*\}", s, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    try:
        found = bool(d.get("found"))
        if not found:
            return {"found": False}
        x = float(d["x"])
        y = float(d["y"])
        w = float(d.get("w", 120))
        h = float(d.get("h", 100))
    except Exception:
        return None
    # Normalize tolerantly: if model gave pixel coords on 1920x1280 instead of 0..1000, convert
    if max(x, y) > 1050.0:
        x = x / 1920.0 * 1000.0
        y = y / 1280.0 * 1000.0
        w = w / 1920.0 * 1000.0
        h = h / 1280.0 * 1000.0
    x = max(0.0, min(1000.0, x))
    y = max(0.0, min(1000.0, y))
    w = max(15.0, min(1000.0 - x, w))
    h = max(15.0, min(1000.0 - y, h))
    desc = str(d.get("desc") or "").strip()[:40]
    return {"found": True, "x": x, "y": y, "w": w, "h": h, "desc": desc}


def direction_zh(cx_frame: float, cy_frame: float, fw: float, fh: float) -> str:
    horiz = "左边" if cx_frame < fw * 0.33 else ("右边" if cx_frame > fw * 0.67 else "中间")
    vert = "上方" if cy_frame < fh * 0.33 else ("下方" if cy_frame > fh * 0.67 else "区域")
    if horiz == "中间" and vert == "区域":
        return "屏幕正中间"
    return f"屏幕{horiz}{vert if horiz != '中间' else ''}".replace("中间区域", "中间")


async def _draw_target_marks(session_fs: Any, items: list[tuple[int, dict]], table: Any, tag_prefix: str, frame_wh: tuple[int, int]) -> None:
    """Draw tracked (when n/table given) or free green boxes + red arrows around found items."""
    fw, fh = frame_wh
    # Clear previous tags from same prefix cleanly (only our locate marks, never user annotations)
    for tg in (f"{tag_prefix}_box0", f"{tag_prefix}_box1", f"{tag_prefix}_box2", f"{tag_prefix}_arr", f"{tag_prefix}_lbl"):
        try:
            await session_fs.send_json("ink.draw", {
                "shape": "erase_tag", "params": {"tag": tg}, "ttl_ms": 100, "task_id": 1, "view_key": 0,
            })
        except Exception:
            pass

    for i, (n, e) in enumerate(items[:3]):
        ex, ey, ew, eh = (float(e["x"]), float(e["y"]), float(e["w"]), float(e["h"])) if "x" in e else (
            float(e["nx"]), float(e["ny"]), float(e["nw"]), float(e["nh"])
        )
        bx, by = ex - 4.0, ey - 5.0
        bw, bh = max(14.0, ew + 8.0), max(14.0, eh + 10.0)
        trk: dict[str, Any] = {}
        if n and table is not None and getattr(table, "table", None):
            trk = {"track_table": table.table, "track_n": int(n)}
        await session_fs.send_json("ink.draw", {
            "shape": "rect",
            "params": {"x": round(bx, 1), "y": round(by, 1), "w": round(bw, 1), "h": round(bh, 1), **trk, "tag": f"{tag_prefix}_box{i}"},
            "color": "#22C55E", "ttl_ms": 10000, "task_id": 1, "view_key": 0,
        })
        if i == 0:
            # Arrow pointing to first target from free side
            cx, cy = ex + ew * 0.5, ey + eh * 0.5
            if cx < fw * 0.55:
                ax, ay = min(fw - 20, cx + 280), max(40, cy - 150)
            else:
                ax, ay = max(20, cx - 280), max(40, cy - 150)
            await session_fs.send_json("ink.draw", {
                "shape": "arrow",
                "params": {"x": round(ax, 1), "y": round(ay, 1), "x2": round(cx, 1), "y2": round(cy, 1), **trk, "tag": f"{tag_prefix}_arr"},
                "color": "#EF4444", "ttl_ms": 10000, "task_id": 1, "view_key": 0,
            })


async def handle_locate_spoken(
    text: str,
    session_fs: Any,
    table: Any,
    cfg: Any,
    *,
    cursor_phys: tuple[float, float] | None = None,
    force_visual: bool = False,
) -> bool:
    """Handle '帮我标注一下X在哪里' / 'X在哪里' / visual find+mark requests. Returns True if handled."""
    if session_fs is None or getattr(session_fs, "closed", False):
        return False

    s_strip = text.strip().strip("。！!？? ")
    m_vis_find = re.match(r"^(?:帮我|请)?(?:在)?(?:屏幕|画面|图|图片)(?:上|里)?(?:找|标注|框出)(?:一下)?(.+)$", s_strip)
    if not force_visual and not is_locate_question(s_strip) and not m_vis_find:
        return False

    target = extract_locate_target(s_strip)
    if not target or len(target) < 1:
        return False

    vs = session_fs.views[0]
    fw, fh = 1920, 1280
    fr = vs.ring.newest() if getattr(vs, "ring", None) is not None else None
    if fr is not None and getattr(fr, "width", 0):
        fw, fh = int(fr.width), int(fr.height)
    elif table is not None and getattr(table, "width", 0):
        fw, fh = int(table.width), int(table.height)

    # Stage 1: local UIA instant match (for 输入框 role, titles etc.)
    fg_pid = None
    try:
        fg = getattr(session_fs, "foreground", None) or {}
        fg_pid = fg.get("pid")
    except Exception:
        pass

    local_hits = find_local_target_matches(table, target)
    # Prefer foreground-window hits if several windows have matches and fg_pid known
    if fg_pid and local_hits and hasattr(vs, "table_meta"):
        meta = (getattr(vs, "table_meta", {}) or {}).get(getattr(table, "table", ""), {}) if table is not None else {}
        el_proc = meta.get("el_proc") or {}
        fg_hits = [(n, e) for n, e in local_hits if int(el_proc.get(str(n), -1) or -1) == int(fg_pid)]
        if fg_hits:
            local_hits = fg_hits

    if local_hits:
        await _draw_target_marks(session_fs, local_hits, table, "loc_find", (fw, fh))
        n0, e0 = local_hits[0]
        cx = float(e0["x"]) + float(e0["w"]) * 0.5
        cy = float(e0["y"]) + float(e0["h"]) * 0.5
        pos_zh = direction_zh(cx, cy, fw, fh)
        extra = f"（共标出{len(local_hits)}处）" if len(local_hits) > 1 else ""
        await session_fs.send_json("say", {"text": f"已用绿框标出{target}，在{pos_zh}{extra}。"})
        return True

    # Stage 2: Visual VLM fallback on current screen screenshot (for characters like 孙悟空, icons, graphics)
    jpeg: bytes | None = None
    if fr is not None and getattr(fr, "jpeg", None):
        jpeg = fr.jpeg
    if jpeg is None:
        try:
            import io
            from PIL import ImageGrab
            im = ImageGrab.grab(include_layered_windows=True)
            im = im.resize((fw, fh))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=80)
            jpeg = buf.getvalue()
        except Exception:
            jpeg = None
    if jpeg is None:
        await session_fs.send_json("say", {"text": f"暂时拿不到屏幕画面来定位{target}，你可以稍后再试一次。"})
        return True

    headers = {"Content-Type": "application/json"}
    try:
        k = cfg.model_api_key()
        if k:
            headers["Authorization"] = f"Bearer {k}"
    except Exception:
        pass

    b64 = base64.b64encode(jpeg).decode("ascii")
    prompt = (
        f"请在这张电脑屏幕截图中找到用户说的目标：「{target}」。"
        "目标可能是画面/图片/游戏里的人物图案、图标或某个控件。请仔细看整张图。\n"
        "只返回一行JSON，格式：{\"found\": true或false, \"x\": 目标框左上角x(0到1000整数), \"y\": 目标框左上角y(0到1000整数), "
        "\"w\": 框宽(0到1000), \"h\": 框高(0到1000), \"desc\": \"简短一句中文位置描述(如：屏幕右侧偏下的位置)\"}。"
        "x、y、w、h 均按图片宽高归一化为0-1000，框要紧贴目标本体不要过大。找不到就 found=false。不要返回任何其他文字。"
    )
    payload = {
        "model": cfg.planner_model_primary,
        "messages": [
            {"role": "system", "content": "你是精准的屏幕目标视觉定位器，只输出要求的JSON。"},
            {"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ]},
        ],
        "max_tokens": 900,
        "temperature": 0.0,
        "reasoning_effort": "low",
        "stream": False,
    }
    bbox = None
    try:
        r = await _client().post(cfg.planner_base_url.rstrip("/") + "/chat/completions", json=payload, headers=headers)
        if r.status_code == 200:
            raw_c = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            bbox = parse_vision_bbox_json(raw_c)
    except Exception:
        bbox = None

    if bbox and bbox.get("found"):
        nx, ny, nw, nh = bbox["x"], bbox["y"], bbox["w"], bbox["h"]
        e_rect = {"x": nx / 1000.0 * fw, "y": ny / 1000.0 * fh, "w": nw / 1000.0 * fw, "h": nh / 1000.0 * fh}
        await _draw_target_marks(session_fs, [(0, e_rect)], None, "loc_find", (fw, fh))
        cx = e_rect["x"] + e_rect["w"] * 0.5
        cy = e_rect["y"] + e_rect["h"] * 0.5
        desc = bbox.get("desc") or direction_zh(cx, cy, fw, fh)
        await session_fs.send_json("say", {"text": f"找到了，{target}已经框出来了，在{desc}。"})
    else:
        await session_fs.send_json("say", {"text": f"我仔细看了一遍当前屏幕，暂时没看到「{target}」。如果它在别的窗口里，可以先打开那个窗口再叫我标。"})
    return True
