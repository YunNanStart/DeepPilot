# -*- coding: utf-8 -*-
"""REAL-WORLD browser E2E: open real Edge on Bing, search for restaurants near real places,
change the search mid-flight via real Chinese voice waveform stream, compare real restaurants on the page.

NO self-hosted fake pages. Page content is unknown before running. Ground truth:
- Real Bing results page's live UIA text/hyperlink names (independently read from browser by harness)
- Browser window title (contains new search query after voice revise)
- Model's written comparison field values must cite names actually present on that live page!
All blocking subprocess/UIA calls run via asyncio.to_thread so they never starve the ASR event loop.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "fastlane"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sherpa_onnx  # noqa: E402
from voice_util import synthesize_pcm16_16k  # noqa: E402

from e2e_common import (  # noqa: E402
    ControlClient, FixtureApp, ProcessLog, WINLIVE_EXE, desktop_unlocked, find_top_windows,
    free_port, get_edit_text, uia_dump_powershell, uia_field_map, u32,
)

import freefall.fastlane.coordinator as coord_mod  # noqa: E402
from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.ear import EarEvent  # noqa: E402
from freefall.fastlane.server import run_server  # noqa: E402

EDGE_EXE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


def offline_asr_batch(pcm_items: list[tuple[str, bytes]], cfg: FastLaneConfig) -> dict[str, str]:
    import array

    mpath = cfg.resolve_manifest_path()
    data = json.loads(mpath.read_text(encoding="utf-8"))
    mdir = Path(data["dir"])
    rec = sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(data["tokens"]),
        encoder=str(mdir / "encoder-epoch-99-avg-1.int8.onnx"),
        decoder=str(mdir / "decoder-epoch-99-avg-1.int8.onnx"),
        joiner=str(mdir / "joiner-epoch-99-avg-1.int8.onnx"),
        num_threads=2, sample_rate=16000, feature_dim=80, decoding_method="greedy_search",
        enable_endpoint_detection=False, provider="cpu",
    )
    out = {}
    for k, pcm in pcm_items:
        st = rec.create_stream()
        a = array.array("h")
        a.frombytes(pcm[: len(pcm) // 2 * 2])
        st.accept_waveform(16000, [x / 32768.0 for x in a])
        st.input_finished()
        while rec.is_ready(st):
            rec.decode_stream(st)
        r = rec.get_result(st)
        out[k] = (r if isinstance(r, str) else r.text) or ""
    return out


async def stream_pcm_rt(ctl: ControlClient, pcm: bytes) -> tuple[float, float]:
    bpf = 1280  # 40ms
    t0 = time.monotonic()
    sent_s = 0.0
    off = 0
    while off < len(pcm):
        due = t0 + sent_s
        d = due - time.monotonic()
        if d > 0:
            await asyncio.sleep(d)
        c = pcm[off : off + bpf]
        if not c:
            break
        ctl.pcm(c)
        off += len(c)
        sent_s += len(c) / 32000.0
    return t0, time.monotonic()


def browser_process_pids_for_profile(profile_tag: str) -> list[int]:
    code = (
        "Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
        f"Where-Object {{ $_.CommandLine -like '*{profile_tag}*' }} | "
        "Select-Object -ExpandProperty ProcessId"
    )
    r = subprocess.run(["powershell", "-NoProfile", "-Command", code], capture_output=True, text=True, timeout=15)
    pids = []
    for tok in (r.stdout or "").split():
        if tok.strip().isdigit():
            pids.append(int(tok.strip()))
    return pids


def find_browser_main_hwnd(pids: list[int]) -> tuple[int, int, str]:
    for pid in pids:
        for (h, p, t) in find_top_windows(pid=pid):
            if t and "Edge" in t or (t and "bing" in t.lower()) or (t and "搜索" in t):
                return h, pid, t
    # fallback any visible window on those pids with non-empty title
    for pid in pids:
        for (h, p, t) in find_top_windows(pid=pid):
            if t:
                return h, pid, t
    return 0, 0, ""


def browser_uia_text_blob(pid: int) -> tuple[str, list[str]]:
    """Read live browser page UIA text/hyperlink names independently (off-thread caller)."""
    items = uia_dump_powershell(pid)
    names = []
    for d in items:
        ct = str(d.get("ct") or "")
        nm = str(d.get("name") or "").strip()
        if nm and ct in ("ControlType.Text", "ControlType.Hyperlink", "ControlType.Button", "ControlType.Edit", "ControlType.TabItem", "ControlType.ListItem", "ControlType.Document"):
            names.append(nm)
    return "\n".join(names), names


def segment_cited_names_in_page(field_text: str, page_blob: str) -> list[str]:
    """Check candidate restaurant/shop phrases the model wrote are actually present on the real page."""
    # Split comparison text on separators and spaces, keep segments with Chinese name chunks (>=3 Chinese chars)
    segs = re.split(r"[;；,，、\n/|\s（(]+", field_text)
    hits = []
    for s in segs:
        s = s.strip()
        # Extract leading Chinese shop-name run before digits/colon/dash
        m = re.findall(r"[一-龥A-Za-z0-9·•]{3,18}", s)
        for tok in m:
            # Skip generic non-name words
            if tok in ("人均消费", "评分最高", "附近饭店", "搜索结果", "火锅店", "日料店", "咖啡馆", "左右", "块钱"):
                continue
            if tok in page_blob:
                hits.append(tok)
    # Deduplicate preserving order
    seen = set()
    uniq = []
    for h in hits:
        if h not in seen:
            seen.add(h)
            uniq.append(h)
    return uniq[:12]


async def main() -> int:
    ev_dir = ROOT / "test_evidence" / f"browser_real_{int(time.time())}"
    ev_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []

    def record(name: str, ok: bool, detail: dict):
        results.append({"name": name, "ok": bool(ok), **detail})
        (ev_dir / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[{'PASS' if ok else 'FAIL'}] {name}\n  {json.dumps(detail, ensure_ascii=False)[:2200]}", flush=True)

    if not desktop_unlocked():
        record("browser_preflight_unlocked", False, {})
        return 2
    if not Path(EDGE_EXE).exists():
        record("browser_preflight_edge_exists", False, {"expected": EDGE_EXE})
        return 2

    # Pre-verify clean voice search-change utterances (landmark + cuisine combos)
    cfg = FastLaneConfig(planner_strategy="race", asr_enabled=True)
    landmarks = ["北京国贸", "上海陆家嘴", "广州天河"]
    cuisines = ["火锅店", "咖啡馆"]
    cands = []
    for lm in landmarks:
        for cs in cuisines:
            ph = f"改搜{lm}的{cs}"
            cands.append(((lm, cs, ph), synthesize_pcm16_16k(ph, ev_dir / "presynth", rate_of_speech=1)))
    pcm_for_check = [(f"{lm}|{cs}", pcm) for (lm, cs, _), pcm in cands]
    asr_map = offline_asr_check_cands = None
    asr_map = offline_asr_batch(pcm_for_check, cfg)
    clean_choices = []
    for (lm, cs, ph), _ in cands:
        txt = asr_map[f"{lm}|{cs}"]
        # Require landmark's key tail (last 2 chars e.g. 国贸/陆家? use last 2 chars '国贸' / '嘴'? safer check 2-char landmark core)
        lm_key = lm[-2:] if lm != "上海陆家嘴" else "陆家嘴"
        cs_key = cs[:2]  # 火锅 / 咖啡
        if (lm in txt or lm_key in txt) and cs_key in txt:
            clean_choices.append((lm, cs, ph))
    print("Clean voice browser-change phrases:", clean_choices, asr_map, flush=True)
    if not clean_choices:
        clean_choices = [("北京国贸", "火锅店", "改搜北京国贸的火锅店")]

    lm0 = "北京三里屯"
    cuisine0 = "饭店"

    turn_stats = []
    lane_calls = []
    srv, hub, url = await run_server(port=0, cfg=cfg, owner_only=False, enable_voice=True)
    coord = hub.coordinator

    orig_produce = coord_mod.produce_planner_into_intake

    async def wrapped_produce(*args, **kwargs):
        t0 = time.monotonic()
        st = await orig_produce(*args, **kwargs)
        turn_stats.append({"t_start": t0, "t_end": time.monotonic(), "stats": st})
        return st

    coord_mod.produce_planner_into_intake = wrapped_produce
    orig_lane = coord.planner._run_lane

    async def wrapped_lane(*args, **kwargs):
        tid = args[7] if len(args) > 7 else 0
        mdl = args[1] if len(args) > 1 else "?"
        lane_calls.append((time.monotonic(), int(tid or 0), str(mdl)))
        return await orig_lane(*args, **kwargs)

    coord.planner._run_lane = wrapped_lane

    ear_events: list[dict] = []
    orig_handle_ear = coord.handle_ear_event

    async def spy_handle_ear(ev: EarEvent):
        ear_events.append({"t": time.monotonic(), "text": ev.text, "is_final": ev.is_final, "source": ev.source, "uid": ev.utterance_id})
        return await orig_handle_ear(ev)

    coord.handle_ear_event = spy_handle_ear  # type: ignore

    # Fixture A on bottom-left for model to write comparison into; Edge placed above it
    fx_a = FixtureApp("饭店对比汇总", 30, 560, ev_dir, "BR_A")

    profile_dir = tempfile.mkdtemp(prefix="fastlane_edge_prof_")
    profile_tag = Path(profile_dir).name  # unique GUID-ish dir name to identify ONLY our browser
    bing_home = "https://www.bing.com/"
    edge_proc = subprocess.Popen([
        EDGE_EXE,
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=msEdgeSidebarV2",
        "--force-renderer-accessibility",
        f"--window-position=20,20",
        f"--window-size=1500,720",
        bing_home,
    ])

    ctl_port = free_port()
    wl = ProcessLog([WINLIVE_EXE, "--brain", url, "--mode", "drive", "--control-port", str(ctl_port)], ev_dir / "winlive_browser.log")
    ctl = None

    auto_confirm = {"enabled": True, "log": []}

    async def confirm_ring_auto():
        """Approve benign confirm rings automatically via Ctrl+Enter after 0.6s when a ring shows up (not manual-specific tests)."""
        from e2e_common import inject_user_ctrl_enter, find_confirm_dialog

        seen = set()
        while True:
            try:
                if auto_confirm["enabled"]:
                    for cid in list(hub.confirm_broker.user_pending.keys()):
                        if cid in seen:
                            continue
                        seen.add(cid)
                        e = hub.confirm_broker.user_pending.get(cid)
                        if e is None:
                            continue
                        cl = e.cmd_line
                        await asyncio.sleep(0.62)
                        if cid in hub.confirm_broker.user_pending and find_confirm_dialog():
                            t_in = inject_user_ctrl_enter()
                            auto_confirm["log"].append({"cid": cid, "cmd": cl, "via": "Ctrl+Enter ring", "t": t_in})
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(0.1)

    ct = asyncio.create_task(confirm_ring_auto())

    try:
        # Wait brain + client session + browser window ready
        t_w = time.monotonic()
        fs = None
        h_browser = 0
        b_pid = 0
        while time.monotonic() - t_w < 20:
            fs = hub.by_target.get("local")
            pids = await asyncio.to_thread(browser_process_pids_for_profile, profile_tag)
            h_browser, b_pid, _t = await asyncio.to_thread(find_browser_main_hwnd, pids) if pids else (0, 0, "")
            if fs is not None and not fs.closed and h_browser and fs.views[0].ring.newest() is not None and coord.asr is not None:
                break
            await asyncio.sleep(0.2)
        if not fs or not h_browser:
            record("browser_session_setup", False, {"fs": bool(fs), "h_browser": h_browser, "wl_tail": wl.tail(20)})
            return 2
        ctl = ControlClient(ctl_port)
        coord.asr.pause_target("local", False)

        # Arrange Z-order non-overlapping: Edge at top, Fixture A below visible; make browser foreground initially
        import ctypes as C
        from ctypes import wintypes as W
        u32.MoveWindow.argtypes = [W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.BOOL]
        u32.MoveWindow.restype = W.BOOL
        u32.SetWindowPos.argtypes = [W.HWND, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.UINT]
        u32.SetWindowPos.restype = W.BOOL
        u32.MoveWindow(h_browser, 20, 20, 1560, 740, True)
        u32.SetWindowPos(fx_a.hwnd, W.HWND(0), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        u32.SetForegroundWindow(h_browser)
        await asyncio.sleep(1.2)
        record("browser_setup_real_edge_bing", True, {
            "h_browser": h_browser, "edge_window_pid": b_pid, "profile_tag": profile_tag,
            "fx_a_pid": fx_a.pid, "merged_pids_in_ax": sorted({int(v) for v in fs.views[0].table_meta.get(fs.views[0].element_store.latest.table, {}).get("el_proc", {}).values()}) if fs.views[0].element_store.latest else [],
        })
        try:
            from PIL import ImageGrab

            ImageGrab.grab(bbox=(0, 0, 1700, 1020)).save(str(ev_dir / "01_bing_home_initial.png"))
        except Exception:
            pass

        # ================================================================= Browser complex task: search restaurants -> voice change query -> comparison
        st_t0 = len(turn_stats)
        t0 = time.monotonic()
        initial_q = f"{lm0}附近的{cuisine0}"
        task_text = (
            f"在浏览器里用必应搜索“{initial_q}”（可以点击搜索框输入关键词并回车，或用搜索按钮），"
            f"等真实搜索结果出来后，从结果里挑出 3 家真实饭店的名字，写到窗口“饭店对比汇总”（pid={fx_a.pid}）的“备注”框里，"
            f"格式为：店名1 对比 店名2 对比 店名3（用中文分号隔开各店对比要点也可以），不要关闭浏览器。"
        )
        ctl.task(task_text)
        # Wait ~6.5s into task (model starts searching initial query), then REAL VOICE change
        await asyncio.sleep(6.5)
        lm2, cs2, rev_phrase = random.SystemRandom().choice(clean_choices)
        uid_v = f"ptt_browser_{int(time.time())}"
        ctl.ptt_start(uid_v)
        pcm_v = synthesize_pcm16_16k(rev_phrase, ev_dir / "presynth", rate_of_speech=1)
        ear_v0 = len(ear_events)
        t_v_start = time.monotonic()
        await stream_pcm_rt(ctl, pcm_v)
        ctl.ptt_end(uid_v)
        t_v_end = time.monotonic()
        t_v_end_sent_offset_s = t_v_end - t_v_start

        # Wait for task chain to search new query and write grounded comparison (up to 120s)
        deadline = time.monotonic() + 120
        note_val = ""
        ptt_final_ev = None
        page_blob = ""
        page_names: list[str] = []
        b_hwnd_now = h_browser
        cited_hits: list[str] = []
        win_title_now = ""
        t_grounded_found = None

        while time.monotonic() < deadline:
            if ptt_final_ev is None:
                fins = [e for e in ear_events[ear_v0:] if e["is_final"] and e["source"] == "ptt"]
                if fins:
                    ptt_final_ev = fins[-1]
            note_map = await asyncio.to_thread(uia_field_map, fx_a.pid)
            note_val = note_map.get("备注") or ""
            # Read browser window title & live UIA text independently (off-thread)
            pids_now = await asyncio.to_thread(browser_process_pids_for_profile, profile_tag)
            hb_now, bp_now, wt_now = await asyncio.to_thread(find_browser_main_hwnd, pids_now) if pids_now else (0, 0, "")
            if hb_now:
                b_hwnd_now = hb_now
            win_title_now = wt_now
            blob, nms = await asyncio.to_thread(browser_uia_text_blob, bp_now or b_pid) if (bp_now or b_pid) else ("", [])
            page_blob = blob
            page_names = nms

            if note_val.strip() and ptt_final_ev is not None:
                hits = segment_cited_names_in_page(note_val, page_blob)
                # Also require title/page reflect NEW cuisine/search context
                new_cuisine_key = cs2[:2]
                ctx_ok = (new_cuisine_key in page_blob) or (new_cuisine_key in win_title_now) or (lm2[-2:] in win_title_now)
                if len(hits) >= 2 and ctx_ok:
                    cited_hits = hits
                    t_grounded_found = time.monotonic()
                    break
            await asyncio.sleep(1.2)

        # Save final screenshot of browser + comparison window side by side
        try:
            from PIL import ImageGrab

            ImageGrab.grab(bbox=(0, 0, 1700, 1080)).save(str(ev_dir / "02_final_real_browser_comparison.png"))
        except Exception as e:
            print("screenshot failed:", e)

        elapsed_total_s = (t_grounded_found - t0) if t_grounded_found else (time.monotonic() - t0)
        turns_b = [x["stats"] for x in turn_stats if x["t_start"] >= t0]
        tfcls = sorted([round(v["tfcl_ms"], 1) for s in turns_b for v in s.get("lanes", {}).values() if v.get("tfcl_ms")])
        part_v = [e["text"] for e in ear_events[ear_v0:] if not e["is_final"] and e["t"] >= t_v_start]
        first_partial_ms = round((next(e["t"] for e in ear_events[ear_v0:] if not e["is_final"] and e["t"] >= t_v_start) - t_v_start) * 1000, 1) if part_v else None

        new_cuisine_key = cs2[:2]
        ctx_ok_final = (new_cuisine_key in page_blob) or (new_cuisine_key in win_title_now) or (lm2[-2:] in win_title_now)

        record(
            "BR_real_browser_restaurant_search_voice_change_and_compare",
            ptt_final_ev is not None and len(cited_hits) >= 2 and ctx_ok_final,
            {
                "initial_search_query": initial_q,
                "voice_change_phrase_spoken": rev_phrase,
                "expected_new_landmark_cuisine": [lm2, cs2],
                "asr_ptt_final_text": ptt_final_ev["text"] if ptt_final_ev else None,
                "asr_partials_sample": part_v[:8],
                "model_comparison_in_备注": note_val,
                "model_cited_names_verified_in_live_page_uia": cited_hits,
                "browser_window_title_at_end": win_title_now,
                "page_context_matches_new_query": ctx_ok_final,
                "page_uia_text_sample": [s for s in page_names if 4 <= len(s) <= 40][:25],
                "speed_ms_and_s": {
                    "total_task_start_to_grounded_comparison_s": round(elapsed_total_s, 2),
                    "voice_first_partial_ms": first_partial_ms,
                    "voice_ptt_flush_worker_ms": round(coord.asr.metrics.get("last_ptt_flush_ms") or 0, 2),
                    "voice_ptt_end_to_coordinator_final_ms": round((ptt_final_ev["t"] - t_v_end) * 1000, 1) if ptt_final_ev else None,
                    "model_turns": len(turns_b),
                    "model_tfcl_ms_sorted": tfcls[:20],
                    "models_raced": sorted({c[2] for c in lane_calls if c[0] >= t0}),
                },
                "screenshots": ["01_bing_home_initial.png", "02_final_real_browser_comparison.png"],
                "auto_confirms_via_ring": auto_confirm["log"][-5:],
            },
        )

    except Exception as e:
        import traceback

        traceback.print_exc()
        record("browser_suite_exception", False, {"error": f"{type(e).__name__}: {e}", "wl_tail": wl.tail(40)})
    finally:
        ct.cancel()
        if ctl is not None:
            ctl.close()
        wl.stop()
        fx_a.stop()
        srv.close()
        try:
            await srv.wait_closed()
            await coord.stop()
        except Exception:
            pass
        # Kill ONLY our isolated browser profile processes (matched by unique profile dir tag)
        try:
            subprocess.run([
                "powershell", "-NoProfile", "-Command",
                f"Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | Where-Object {{ $_.CommandLine -like '*{profile_tag}*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}",
            ], capture_output=True, timeout=15)
        except Exception:
            pass

    passed = sum(1 for r in results if r["ok"])
    print(f"SUITE_BROWSER_REAL_SUMMARY {passed}/{len(results)} passed -> {ev_dir / 'results.json'}", flush=True)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
