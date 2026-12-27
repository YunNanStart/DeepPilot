# -*- coding: utf-8 -*-
"""Real-time screen detection -> live screen annotation (zero LLM, local UIA & frame-diff sensing).

Complements hover-watch (watch_cursor) with three capabilities:
1) Target keyword watch: monitors UIA element stream every 180ms for a keyword; as soon as it appears,
   locks it with a tracked box + red arrow + transparent label (`track_table`/`track_n` auto-follows movement!),
   and removes the lock marks live when target disappears.
2) Screen-change watch: samples latest frame every 280ms and computes fast thumbnail block diff on worker thread;
   boxes regions that just changed (popup, new message, progress complete) in real time with short-lived labels.
3) Instant "what is under my mouse?" detection: resolves smallest UIA element at cursor and marks it with name.

All annotations use dedicated `rt_*` tags so stopping or clearing detector NEVER removes user's other annotations.
"""
from __future__ import annotations

import asyncio
import io
import time
from typing import Any

_TARGET_WATCH_TAGS = ("rt_watch_box", "rt_watch_arrow", "rt_watch_label", "rt_watch_caption")
_CHANGE_TAGS = ("rt_chg_0", "rt_chg_1", "rt_chg_2", "rt_chg_lbl_0", "rt_chg_lbl_1", "rt_chg_lbl_2")
_HERE_TAGS = ("rt_here_box", "rt_here_arrow", "rt_here_label")


def _find_target_element(table: Any, keyword: str) -> tuple[int, dict] | None:
    if table is None:
        return None
    kw = keyword.strip().strip("“”\"' ")
    if not kw:
        return None
    best: tuple[int, float, int, dict] | None = None
    for n, e in table.elements.items():
        if e.get("role") == "password" or e.get("enabled") is False or e.get("offscreen"):
            continue
        title = str(e.get("title") or e.get("label") or "").strip()
        if not title:
            continue
        if title.startswith("已实时锁定") or title.startswith("实时变化"):
            continue
        w, h = float(e.get("w", 0)), float(e.get("h", 0))
        if w < 8 or h < 8:
            continue
        pos = title.lower().find(kw.lower())
        if pos < 0:
            continue
        exact_rank = 0 if title == kw else (1 if pos == 0 else 2)
        area = w * h
        key = (exact_rank, area, int(n), e)
        if best is None or (key[0], key[1]) < (best[0], best[1]):
            best = key
    return (best[2], best[3]) if best is not None else None


def _element_at_point(
    table: Any,
    fx: float,
    fy: float,
    *,
    el_proc: dict | None = None,
    top_pid: int | None = None,
) -> tuple[int, dict] | None:
    """Smallest actionable element containing (fx, fy) IN FRAME PIXELS.

    Occlusion-aware: when el_proc (str(n)->pid map) and top_pid (actual topmost window PID at the screen
    pixel from WindowFromPoint) are given, candidates belonging to that window win over smaller elements
    belonging to occluded background windows. Offscreen/disabled/password elements are never matched.
    """
    if table is None:
        return None
    best_pid: tuple[float, int, dict] | None = None
    best_any: tuple[float, int, dict] | None = None
    for n, e in table.elements.items():
        role = e.get("role")
        if role in ("text", "row", "pane", "window", "password") or e.get("offscreen") or e.get("enabled") is False:
            continue
        x, y, w, h = float(e.get("x", 0)), float(e.get("y", 0)), float(e.get("w", 0)), float(e.get("h", 0))
        if w <= 0 or h <= 0 or w > 1800 or h > 1100:
            continue
        if (x - 2) <= fx <= (x + w + 2) and (y - 2) <= fy <= (y + h + 2):
            area = w * h
            item = (area, int(n), e)
            if best_any is None or area < best_any[0]:
                best_any = item
            if el_proc and top_pid:
                ep = el_proc.get(str(n), el_proc.get(n))
                if ep is not None and int(ep) == int(top_pid):
                    if best_pid is None or area < best_pid[0]:
                        best_pid = item
    chosen = best_pid if best_pid is not None else best_any
    return (chosen[1], chosen[2]) if chosen is not None else None


def _diff_change_boxes(jpeg: bytes, prev_thumb: bytes | None, fw: int, fh: int, thr: int = 30) -> tuple[list[tuple[int, int, int, int]], bytes]:
    """Compute changed macro-blocks on a 96x64 thumbnail in 16x8 grid (runs in worker thread)."""
    from PIL import Image

    im = Image.open(io.BytesIO(jpeg)).convert("L").resize((96, 64), Image.Resampling.BILINEAR)
    cur = im.tobytes()
    if prev_thumb is None or len(prev_thumb) != len(cur):
        return [], cur
    # 16 cols x 8 rows of 6x8 pixels each
    grid = [[False] * 16 for _ in range(8)]
    for gy in range(8):
        # Skip very top row (HUD area) and very bottom row (taskbar)
        if gy == 0 or gy == 7:
            continue
        for gx in range(16):
            # Skip top-center HUD strip (columns 5..10 in top two rows)
            if gy == 1 and 4 <= gx <= 11:
                continue
            changed = 0
            for dy in range(8):
                row_off = (gy * 8 + dy) * 96 + gx * 6
                for dx in range(6):
                    d = cur[row_off + dx] - prev_thumb[row_off + dx]
                    if d < 0:
                        d = -d
                    if d > thr:
                        changed += 1
            if changed >= 6:  # >= ~12% of block pixels changed noticeably
                grid[gy][gx] = True

    # Connected components (4-neighbor) of active macro-cells
    seen = [[False] * 16 for _ in range(8)]
    comps: list[tuple[int, tuple[int, int, int, int]]] = []
    for gy in range(8):
        for gx in range(16):
            if grid[gy][gx] and not seen[gy][gx]:
                stack = [(gx, gy)]
                seen[gy][gx] = True
                cells: list[tuple[int, int]] = []
                while stack:
                    cx, cy = stack.pop()
                    cells.append((cx, cy))
                    for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                        if 0 <= nx < 16 and 1 <= ny < 7 and not seen[ny][nx] and grid[ny][nx]:
                            seen[ny][nx] = True
                            stack.append((nx, ny))
                xs = [c[0] for c in cells]
                ys = [c[1] for c in cells]
                bx0, bx1 = min(xs) * (fw // 16), (max(xs) + 1) * (fw // 16)
                by0, by1 = min(ys) * (fh // 8), (max(ys) + 1) * (fh // 8)
                area_cells = len(cells)
                if area_cells >= 1 and (bx1 - bx0) >= 45 and (by1 - by0) >= 24:
                    comps.append((area_cells, (int(bx0), int(by0), int(bx1), int(by1))))
    comps.sort(key=lambda t: -t[0])
    return [c[1] for c in comps[:3]], cur


class RealtimeDetector:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._mode: str = ""
        self._keyword: str = ""
        self._lock: asyncio.Lock = asyncio.Lock()

    @property
    def active_mode(self) -> str:
        return self._mode

    async def _erase_tags(self, session_fs: Any, tags: tuple[str, ...]) -> None:
        for tg in tags:
            try:
                await session_fs.send_json("ink.draw", {
                    "shape": "erase_tag", "params": {"tag": tg}, "ttl_ms": 100, "task_id": 1, "view_key": 0,
                })
            except Exception:
                pass

    async def stop_quiet(self) -> None:
        """Cancel local background detection task without sending any extra ink.draw messages
        (respects coordinator's strict watch_off / ink_clear message contract)."""
        async with self._lock:
            t = self._task
            self._task = None
            self._mode = ""
            self._keyword = ""
        if t is not None and not t.done():
            t.cancel()
            try:
                await t
            except BaseException:
                pass

    async def stop(self, session_fs: Any) -> None:
        async with self._lock:
            t = self._task
            self._task = None
            self._mode = ""
            self._keyword = ""
        if t is not None and not t.done():
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        await self._erase_tags(session_fs, _TARGET_WATCH_TAGS + _CHANGE_TAGS + _HERE_TAGS)
        # Also turn off hover-watch so "停止实时检测" cleanly stops both modes
        try:
            await session_fs.send_json("ink.draw", {"shape": "watch", "params": {"enabled": False}, "ttl_ms": 100, "task_id": 1, "view_key": 0})
        except Exception:
            pass

    async def start_target_watch(self, session_fs: Any, keyword: str, duration_s: float = 90.0) -> None:
        await self.stop(session_fs)

        async def _loop():
            vs = session_fs.views[0]
            end_t = time.monotonic() + max(5.0, min(duration_s, 600.0))
            locked_sig: tuple | None = None
            last_push_t = 0.0
            while time.monotonic() < end_t:
                if session_fs.closed:
                    break
                table = vs.element_store.latest
                hit = _find_target_element(table, keyword)
                now = time.monotonic()
                if hit is not None and table is not None:
                    n, e = hit
                    ex, ey, ew, eh = float(e["x"]), float(e["y"]), float(e["w"]), float(e["h"])
                    title = str(e.get("title") or keyword)[:18]
                    sig = (table.table, n, int(ex), int(ey), int(ew), int(eh))
                    if sig != locked_sig or (now - last_push_t) > 2.2:
                        bx = ex - 5.0
                        by = ey - 6.0
                        bw = max(10.0, ew + 10.0)
                        bh = max(10.0, eh + 12.0)
                        base_trk = {"track_table": table.table, "track_n": int(n)}
                        # Tracked box + tracked arrow (client follows element automatically!)
                        await session_fs.send_json("ink.draw", {
                            "shape": "rect",
                            "params": {"x": round(bx, 1), "y": round(by, 1), "w": round(bw, 1), "h": round(bh, 1), **base_trk, "tag": "rt_watch_box"},
                            "color": "#22C55E", "ttl_ms": 8000, "task_id": 1, "view_key": 0,
                        })
                        cx_c, cy_c = ex + ew * 0.5, ey + eh * 0.5
                        ax, ay = (cx_c + 240.0 if (vs.ring.newest().width if vs.ring.newest() is not None else 1920) - cx_c > cx_c else cx_c - 240.0), max(30.0, cy_c - 120.0)
                        await session_fs.send_json("ink.draw", {
                            "shape": "arrow",
                            "params": {"x": round(ax, 1), "y": round(ay, 1), "x2": round(cx_c, 1), "y2": round(cy_c, 1), **base_trk, "tag": "rt_watch_arrow"},
                            "color": "#EF4444", "ttl_ms": 8000, "task_id": 1, "view_key": 0,
                        })
                        lbl_y = max(10.0, by - 58.0)
                        lbl_x = cx_c
                        await session_fs.send_json("ink.draw", {
                            "shape": "text",
                            "params": {"x": round(lbl_x, 1), "y": round(lbl_y, 1), "text": f"锁定: {title}", **base_trk, "tag": "rt_watch_label"},
                            "color": "#16A34A", "ttl_ms": 8000, "task_id": 1, "view_key": 0,
                        })
                        locked_sig = sig
                        last_push_t = now
                else:
                    if locked_sig is not None:
                        # Target disappeared -> remove lock marks live
                        await self._erase_tags(session_fs, _TARGET_WATCH_TAGS)
                        locked_sig = None
                await asyncio.sleep(0.18)

        self._mode = "target"
        self._keyword = keyword
        self._task = asyncio.create_task(_loop(), name="rt-target-watch")

    async def start_screen_watch(self, session_fs: Any, duration_s: float = 60.0) -> None:
        await self.stop(session_fs)

        async def _loop():
            vs = session_fs.views[0]
            end_t = time.monotonic() + max(5.0, min(duration_s, 600.0))
            prev_thumb: bytes | None = None
            cooldowns: dict[tuple[int, int], float] = {}
            last_active_t = 0.0
            while time.monotonic() < end_t:
                if session_fs.closed:
                    break
                frame = vs.ring.newest()
                if frame is not None and frame.jpeg:
                    try:
                        boxes, prev_thumb = await asyncio.to_thread(_diff_change_boxes, frame.jpeg, prev_thumb, int(frame.width), int(frame.height))
                    except Exception:
                        boxes = []
                    now = time.monotonic()
                    sent = 0
                    for i, (bx0, by0, bx1, by1) in enumerate(boxes):
                        ckey = ((bx0 + bx1) // 160, (by0 + by1) // 160)
                        if now - cooldowns.get(ckey, 0.0) < 2.4:
                            continue
                        cooldowns[ckey] = now
                        if sent < 3:
                            await session_fs.send_json("ink.draw", {
                                "shape": "rect",
                                "params": {"x": float(bx0), "y": float(by0), "w": float(bx1 - bx0), "h": float(by1 - by0), "tag": f"rt_chg_{sent}"},
                                "color": "#F59E0B", "ttl_ms": 2200, "task_id": 1, "view_key": 0,
                            })
                            await session_fs.send_json("ink.draw", {
                                "shape": "text",
                                "params": {"x": round((bx0 + bx1) * 0.5, 1), "y": float(max(20, by0 - 40)), "text": "实时变化", "tag": f"rt_chg_lbl_{sent}"},
                                "color": "#D97706", "ttl_ms": 2200, "task_id": 1, "view_key": 0,
                            })
                            sent += 1
                    if sent > 0:
                        last_active_t = now
                    elif now - last_active_t > 1.8 and now > (end_t - max(5.0, min(duration_s, 600.0)) + 2.0):
                        # Quiet again -> clear expired change tags (ttl auto-expires anyway, explicit cleanup immediate)
                        if any(now - t0 < 2.4 and now - t0 > 2.2 for t0 in list(cooldowns.values())):
                            await self._erase_tags(session_fs, _CHANGE_TAGS)
                await asyncio.sleep(0.28)

        self._mode = "screen"
        self._keyword = ""
        self._task = asyncio.create_task(_loop(), name="rt-screen-watch")

    async def detect_here_now(self, session_fs: Any, cursor_phys: tuple[float, float], phys_wh: tuple[int, int]) -> bool:
        vs = session_fs.views[0]
        table = vs.element_store.latest
        if table is None or phys_wh[0] <= 0 or phys_wh[1] <= 0:
            return False
        fx = cursor_phys[0] * (table.width / phys_wh[0])
        fy = cursor_phys[1] * (table.height / phys_wh[1])
        # Resolve the ACTUAL topmost window PID at this physical pixel (overlay/HUD are WS_EX_TRANSPARENT so skipped)
        top_pid: int | None = None
        try:
            import ctypes
            from ctypes import wintypes as W

            u32 = ctypes.windll.user32
            hwnd_top = u32.WindowFromPoint(W.POINT(int(round(cursor_phys[0])), int(round(cursor_phys[1]))))
            if hwnd_top:
                pid_out = W.DWORD()
                u32.GetWindowThreadProcessId(hwnd_top, ctypes.byref(pid_out))
                if pid_out.value:
                    top_pid = int(pid_out.value)
        except Exception:
            top_pid = None
        if top_pid is None:
            fg = getattr(session_fs, "foreground", None) or {}
            top_pid = fg.get("pid")
        el_proc: dict = {}
        tmeta = getattr(vs, "table_meta", None)
        if isinstance(tmeta, dict) and isinstance(tmeta.get(table.table), dict):
            el_proc = tmeta[table.table].get("el_proc") or {}
        hit = _element_at_point(table, fx, fy, el_proc=el_proc, top_pid=top_pid)
        if hit is not None:
            n, e = hit
            ex, ey, ew, eh = float(e["x"]), float(e["y"]), float(e["w"]), float(e["h"])
            title = str(e.get("title") or e.get("role") or "目标")[:24]
            trk = {"track_table": table.table, "track_n": int(n)}
            cx_c, cy_c = ex + ew * 0.5, ey + eh * 0.5
            await session_fs.send_json("ink.draw", {
                "shape": "rect",
                "params": {"x": ex - 3.0, "y": ey - 4.0, "w": ew + 6.0, "h": eh + 8.0, **trk, "tag": "rt_here_box"},
                "color": "#22C55E", "ttl_ms": 8000, "task_id": 1, "view_key": 0,
            })
            await session_fs.send_json("ink.draw", {
                "shape": "arrow",
                "params": {"x": cx_c + 210.0, "y": max(30.0, cy_c - 110.0), "x2": cx_c, "y2": cy_c, **trk, "tag": "rt_here_arrow"},
                "color": "#EF4444", "ttl_ms": 8000, "task_id": 1, "view_key": 0,
            })
            await session_fs.send_json("ink.draw", {
                "shape": "text",
                "params": {"x": round(cx_c, 1), "y": round(max(12.0, ey - 50.0), 1), "text": f"这是: {title}", "tag": "rt_here_label"},
                "color": "#1E293B", "ttl_ms": 8000, "task_id": 1, "view_key": 0,
            })
            return True
        return False


DETECTOR = RealtimeDetector()


async def handle_realtime_spoken(
    text: str,
    session_fs: Any,
    table: Any = None,
    screen_wh: tuple[int, int] = (1920, 1280),
    *,
    cursor_phys: tuple[float, float] | None = None,
    phys_wh: tuple[int, int] | None = None,
) -> bool:
    """Spoken real-time detection commands -> local instant detection + live annotation (no LLM)."""
    import re

    s = re.sub(r"^(?:请|帮我|麻烦|给我)\s*", "", (text or "").strip()).strip("。！! ")
    s_c = s.rstrip("，, ")
    if not s_c or session_fs is None or session_fs.closed:
        return False

    # Hover-watch ON phrases belong solely to coordinator's watch_on branch
    if s_c in ("开启实时检测", "打开实时检测", "开始实时检测", "开启实时标注"):
        return False
    # Close/clear phrases: stop OUR target/change detector first, THEN return False so coordinator ALSO runs
    # watch_off (hover-watch off) or ink_clear (clear all) -> one phrase cleanly stops BOTH detectors!
    if s_c in ("关闭实时检测", "结束实时检测", "关闭实时标注"):
        await DETECTOR.stop(session_fs)
        return False
    if s_c in ("清除标注", "清空标注", "清除所有标注"):
        from freefall.fastlane.annot_memory import clear_all

        await DETECTOR.stop(session_fs)
        clear_all()
        return False

    # Stop detection (ours + hover-watch)
    if s_c in ("停止检测", "停止实时检测", "停止监测", "结束检测", "别检测了", "关掉检测"):
        await DETECTOR.stop(session_fs)
        return True

    # Instant "what is under my mouse?"
    if re.search(r"检测.*(?:鼠标|这里|这儿)|鼠标这里是什么|看看鼠标.*是什么|这是什么.*元素", s_c):
        if cursor_phys is None or phys_wh is None:
            try:
                import ctypes
                from ctypes import wintypes as W

                class _P(ctypes.Structure):
                    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

                u32 = ctypes.windll.user32
                u32.SetProcessDPIAware()
                p = _P()
                u32.GetCursorPos(ctypes.byref(p))
                cursor_phys = (float(p.x), float(p.y))
                phys_wh = (int(u32.GetSystemMetrics(0)), int(u32.GetSystemMetrics(1)))
            except Exception:
                return False
        return await DETECTOR.detect_here_now(session_fs, cursor_phys, phys_wh)

    # Screen change watch
    if re.search(r"(?:屏幕|画面).*(?:变化|变动|动态).*(?:检测|监测|盯着|实时)|实时检测屏幕变化|检测屏幕变化|盯着屏幕变化|监测屏幕变化", s_c):
        await DETECTOR.start_screen_watch(session_fs, duration_s=90.0)
        return True

    # Bare "实时检测" (not "开启实时检测") -> screen change detection
    if s_c in ("实时检测", "开始监测屏幕", "开启屏幕监测"):
        await DETECTOR.start_screen_watch(session_fs, duration_s=60.0)
        return True

    # Target keyword watch: "实时检测一下下载按钮" / "监测保存按钮" / "盯着下载完成" / "实时检测 xxx 一出现就..."
    m = re.match(
        r"^(?:开启|打开|开始)?(?:实时)?(?:检测|监测)(?:一下|屏幕上的|屏幕里|桌面上的)?\s*(.+)$",
        s_c,
    ) or re.match(r"^(?:帮我)?(?:盯着|实时盯着)(?:一下)?(?:屏幕上的)?\s*(.+)$", s_c)
    if m:
        raw = m.group(1).strip(" ：:，,。\"'“”")
        # Cut condition clause ("一出现就告诉我" / "出现时提醒我") and leading location words
        kw = re.split(r"[，,。]|一出现|出现时|如果出现|一有", raw)[0].strip(" 的：:")
        kw = re.sub(r"^(?:屏幕上的|屏幕里|桌面上的|窗口里的|上面的|那个|这个)+", "", kw).strip(" 的：:")
        kw = re.sub(r"(?:按钮|图标)$", "", kw).strip() if len(kw) > 3 else kw
        if kw and 1 <= len(kw) <= 30 and kw not in ("一下", "这个", "那个"):
            await DETECTOR.start_target_watch(session_fs, kw, duration_s=120.0)
            return True

    return False
