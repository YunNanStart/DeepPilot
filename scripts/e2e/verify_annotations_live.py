# -*- coding: utf-8 -*-
"""Clean end-to-end visual proof on two large side-by-side native windows:
- Green rounded boxes on real UIA buttons/links via production `box #N` payload path
- Long diagonal RED arrows pointing at targets (coordinate arrow + `arrow #N` path)
- ORANGE circle around icon button (`circle #N` -> el_circle path)
- White Chinese TEXT tags (`label X Y ...`)
- Top-center Listening pill (already always visible)
- Black rounded cursor with white glow (via real computer.commands move through post_events_fast)
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import sys
import time
import uuid
from pathlib import Path

ctypes.windll.user32.SetProcessDPIAware()

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_common import FixtureApp, ProcessLog, WINLIVE_EXE, uia_field_map  # noqa: E402
from freefall.commands import parse_line  # noqa: E402
from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.server import run_server  # noqa: E402
from freefall.fastlane.task_brain import build_ink_draw_payload  # noqa: E402
from PIL import ImageGrab  # noqa: E402

u32 = ctypes.windll.user32
u32.MoveWindow.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_bool]


async def send_fg(fs, line: str, pid: int, pid_start: int, frame_seq: int, tid: int) -> dict:
    rid = "lr_" + uuid.uuid4().hex[:10]
    lr = await fs.request_pend("lease:" + rid, "fl.lease.request", 1.5, {
        "req_id": rid, "view_key": 0, "timeout_ms": 2000, "task_id": tid, "epoch": 1, "revision": 1,
    })
    lease_id = (lr or {}).get("lease_id") or ""
    cid = "c_" + uuid.uuid4().hex[:20]
    w = {
        "cmd_id": cid, "op_id": "op_" + uuid.uuid4().hex[:24], "task_id": tid, "epoch": 1, "revision": 1,
        "lease_id": lease_id, "confirm_id": "", "channel": "foreground", "line": line, "mode": "drive",
        "view_key": 0, "frame_seq": frame_seq, "captured_after_t": 0.0,
        "pid": pid, "pid_start": pid_start, "ax_only": False, "confirmed": False,
        "payload_sha256": "", "timeout_ms": 1500, "settle_hint": "fast",
    }
    return await fs.request_pend(cid, "computer.commands", 5.0, {"cmds": [w]}) or {"error": "no_reply"}


async def main() -> int:
    ev_dir = ROOT / "test_evidence" / f"annot_clean_{int(time.time())}"
    ev_dir.mkdir(parents=True, exist_ok=True)
    cfg = FastLaneConfig(planner_strategy="race", asr_enabled=False)
    srv, hub, url = await run_server(port=0, cfg=cfg, owner_only=False, enable_voice=False)

    # Physical screen size (DPI aware in Python -> physical)
    sw = u32.GetSystemMetrics(0)
    sh = u32.GetSystemMetrics(1)
    fx_a = FixtureApp("服务平台窗口A", 60, 200, ev_dir, "AN_A")
    fx_b = FixtureApp("服务平台窗口B", 1020, 200, ev_dir, "AN_B")
    # Place in PHYSICAL pixels (SetWindowPos expects physical for DPI-aware caller)
    u32.MoveWindow(fx_a.hwnd, 70, 240, 940, 620, True)
    u32.MoveWindow(fx_b.hwnd, 1080, 240, 940, 620, True)
    u32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    # Temporarily HWND_TOPMOST (-1) so neither window is occluded by background apps during screenshot
    u32.SetWindowPos(fx_a.hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
    u32.SetWindowPos(fx_b.hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
    fx_a.bring_front()

    # Minimize OpenCode main window(s) during screenshot so OpenCode's own image-preview modal never covers desktop
    u32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    oc_hwnds = []
    for pid_try in ():
        pass
    import subprocess as _sp
    out = _sp.run(["powershell", "-NoProfile", "-Command", "Get-Process | Where-Object { $_.MainWindowTitle -ne '' } | Select-Object Id,MainWindowTitle | ConvertTo-Json -Compress"], capture_output=True, text=True).stdout
    # Enumerate visible top-level windows whose title is our OpenCode session title or process name is OpenCode
    WNDENUM = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_longlong)
    def _enum_oc(h, l):
        buf = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(h, buf, 256)
        cls = ctypes.create_unicode_buffer(128)
        u32.GetClassNameW(h, cls, 128)
        if u32.IsWindowVisible(h) and ("OpenCode" in cls.value or cls.value.startswith("Chrome_WidgetWin_")):
            # check process image name via pid
            pid_v = ctypes.c_ulong(0)
            u32.GetWindowThreadProcessId(h, ctypes.byref(pid_v))
            try:
                import psutil  # type: ignore
                pname = psutil.Process(pid_v.value).name().lower()
            except Exception:
                r = _sp.run(["powershell", "-NoProfile", "-Command", f"(Get-Process -Id {pid_v.value}).ProcessName"], capture_output=True, text=True, timeout=5)
                pname = (r.stdout or "").strip().lower()
            if "opencode" in pname and "opencode" in buf.value.lower() or "opencode" in pname and "xm" in buf.value:
                oc_hwnds.append(int(h))
                u32.ShowWindow(h, 6)  # SW_MINIMIZE
        return True
    u32.EnumWindows(WNDENUM(_enum_oc), 0)
    wl = ProcessLog([WINLIVE_EXE, "--brain", url, "--mode", "drive"], ev_dir / "winlive.log")
    wl_oc_hwnds = oc_hwnds

    try:
        t_w = time.monotonic()
        fs = None
        while time.monotonic() - t_w < 12:
            fs = hub.by_target.get("local")
            if fs is not None and not fs.closed and fs.views[0].element_store.latest is not None:
                break
            await asyncio.sleep(0.1)
        assert fs is not None
        await asyncio.sleep(2.0)

        # Refresh table once by requesting ax.query or waiting next capture table push
        for _ in range(20):
            t = fs.views[0].element_store.latest
            ep = fs.views[0].table_meta.get(t.table, {}).get("el_proc", {})
            pids_in = {int(v) for v in ep.values()}
            if fx_a.pid in pids_in and fx_b.pid in pids_in:
                break
            await asyncio.sleep(0.3)
        t = fs.views[0].element_store.latest
        meta = fs.views[0].table_meta.get(t.table, {})
        ep = meta.get("el_proc", {})
        pr = meta.get("procs", {})
        print("TABLE_WH=", t.width, t.height, "FRAME_SEQ=", t.frame_seq, "PIDS_IN_TABLE=", sorted({int(v) for v in ep.values()}), "FIX_PIDS=", (fx_a.pid, fx_b.pid), flush=True)

        def find_el(pid: int, role: str, title: str) -> int | None:
            for n, e in t.elements.items():
                if int(ep.get(str(n), 0)) == pid and e.get("role") == role and (e.get("title") or "") == title:
                    return int(n)
            return None

        n_a_save = find_el(fx_a.pid, "button", "保存")
        n_a_sub = find_el(fx_a.pid, "button", "提交")
        n_b_cancel = find_el(fx_b.pid, "button", "取消")
        n_b_save = find_el(fx_b.pid, "button", "保存")
        print("ELEMENT_NS=", {"a_save": n_a_save, "a_sub": n_a_sub, "b_cancel": n_b_cancel, "b_save": n_b_save}, flush=True)
        for n in (n_a_save, n_a_sub, n_b_cancel, n_b_save):
            if n is not None:
                print("  EL", n, t.elements[n], "pid=", ep.get(str(n)), flush=True)

        sent = []

        async def send_draw(cmd_line: str, ttl=10000):
            c = parse_line(cmd_line, width=t.width, height=t.height, elements=t)
            p = build_ink_draw_payload(c, task_id=990001, view_key=0)
            p["ttl_ms"] = ttl
            await fs.send_json("ink.draw", p)
            sent.append((cmd_line, p))

        # 1) Green box on A 保存 button with label
        if n_a_save:
            await send_draw(f'box #{n_a_save} "① 先确认信息并点这里保存"')
        # 2) Long diagonal red arrow from right side pointing at A 保存 (like reference screenshot red arrows)
        if n_a_save:
            e = t.elements[n_a_save]
            # Use el_arrow via coordinate arrow from computed frame coords: place start ~420px right & ~240px above target center
            # Note element x,y in t.elements are frame coords; compute center
            cx_f = float(e["x"]) + float(e["w"]) / 2
            cy_f = float(e["y"]) + float(e["h"]) / 2
            sx_f = max(60, min(t.width - 60, cx_f + 520))
            sy_f = max(80, cy_f - 220)
            await send_draw(f'arrow {int(sx_f)} {int(sy_f)} {int(cx_f)} {int(cy_f)} "点这里进入平台"')
        # 3) Green box on B 保存 via el_arrow red arrow pointing to B target
        if n_b_save:
            await send_draw(f'arrow #{n_b_save} "② 这个入口也可以"')
        # 4) Orange circle on A or B 取消 button
        n_cir = n_b_cancel or n_a_sub
        if n_cir:
            await send_draw(f'circle #{n_cir}')
        # 5) Extra white Chinese text tags spaced out cleanly
        if n_a_sub:
            e_sub = t.elements[n_a_sub]
            lx = int(float(e_sub["x"]))
            ly = int(float(e_sub["y"]) + float(e_sub["h"])) + 30
            await send_draw(f'label {lx} {ly} "白底标签：支持任意中文提示文字显示"')
        if n_b_save:
            await send_draw(f'label 1080 860 "底部文字标注：几秒后自动消退，不挡鼠标"')

        # 6) Trigger AI cursor (black arrow + white glow) at visible point near center-right between windows
        move_res = {}
        if n_b_save is not None:
            cid_u = "c_" + uuid.uuid4().hex[:20]
            wu = {
                "cmd_id": cid_u, "op_id": "op_" + uuid.uuid4().hex[:24], "task_id": 990101, "epoch": 1, "revision": 1,
                "lease_id": "", "confirm_id": "", "channel": "uia", "line": f"press #{n_b_save}", "mode": "background",
                "view_key": 0, "frame_seq": int(t.frame_seq), "captured_after_t": 0.0,
                "element": {"table": t.table, "n": n_b_save},
                "pid": fx_b.pid, "pid_start": int(pr.get(str(fx_b.pid), 0) or 0), "ax_only": True, "confirmed": False,
                "payload_sha256": "", "timeout_ms": 1500, "settle_hint": "fast",
            }
            move_res = await fs.request_pend(cid_u, "computer.commands", 5.0, {"cmds": [wu]}) or {}
        print("MOVE_RES_FULL=", json.dumps(move_res, ensure_ascii=False)[:500], flush=True)

        await asyncio.sleep(0.30)
        ImageGrab.grab().save(str(ev_dir / "full_annotations_clean.png"))
        ImageGrab.grab().resize((sw // 2, sh // 2)).save(str(ev_dir / "preview_half.png"))

        # Count visible ink overlay windows & verify click-through style
        ann_vis = []
        WNDENUM = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_longlong)

        def cb(h, l):
            buf = ctypes.create_unicode_buffer(128)
            u32.GetClassNameW(h, buf, 128)
            if buf.value == "WinliveInkOverlayClass" and u32.IsWindowVisible(h):
                ann_vis.append(int(h))
            return True

        u32.EnumWindows(WNDENUM(cb), 0)
        print("VISIBLE_ANNOTATION_WINDOWS=", len(ann_vis), "EV_DIR=", str(ev_dir), flush=True)
        (ev_dir / "summary.json").write_text(json.dumps({"visible_windows": len(ann_vis), "sent": sent, "move": move_res}, ensure_ascii=False, indent=2), encoding="utf-8")
        # Hold 5s on desktop so user can also see it live if watching
        await asyncio.sleep(5.0)
        return 0
    except Exception as e:
        import traceback

        traceback.print_exc()
        print("ERR:", e, flush=True)
        return 1
    finally:
        for _h in wl_oc_hwnds:
            u32.ShowWindow(_h, 9)  # SW_RESTORE
        wl.stop()
        fx_a.stop()
        fx_b.stop()
        srv.close()
        try:
            await srv.wait_closed()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
