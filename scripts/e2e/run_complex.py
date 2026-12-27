# -*- coding: utf-8 -*-
"""ULTRA-COMPLEX real E2E suite: multi-window multi-app pipelines, multiple mid-flight voice/text changes,
calculator cross-app arithmetic with voice operand change, and concurrent background multi-PID execution.
Strictly measures speed at every layer and checks stale-epoch execution invariants on real client logs.
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import random
import re
import string
import sys
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "fastlane"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sherpa_onnx  # noqa: E402
from voice_util import synthesize_pcm16_16k  # noqa: E402

from e2e_common import (  # noqa: E402
    ControlClient, FixtureApp, ProcessLog, WINLIVE_EXE, desktop_unlocked, dialog_button_click,
    find_confirm_dialog, find_top_windows, free_port, get_edit_text, uia_dump_powershell, uia_field_map, u32,
)

import freefall.fastlane.coordinator as coord_mod  # noqa: E402
from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.ear import EarEvent  # noqa: E402
from freefall.fastlane.protocol import cmd_sha256  # noqa: E402
from freefall.fastlane.server import run_server  # noqa: E402

try:
    u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    pass


def rand_tok(n: int = 9) -> str:
    return "".join(random.SystemRandom().choices(string.ascii_letters + string.digits, k=n))


def cn_num(n: int) -> str:
    d = "零一二三四五六七八九"
    if n < 10:
        return d[n]
    if n < 20:
        return "十" + (d[n % 10] if n % 10 else "")
    return d[n // 10] + "十" + (d[n % 10] if n % 10 else "")


def offline_asr_check(pcm_list: list[tuple[str, bytes]], manifest_cfg: FastLaneConfig) -> dict[str, str]:
    mpath = manifest_cfg.resolve_manifest_path()
    data = json.loads(mpath.read_text(encoding="utf-8"))
    root = Path(data["dir"])
    rec = sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(data["tokens"]),
        encoder=str(root / "encoder-epoch-99-avg-1.int8.onnx"),
        decoder=str(root / "decoder-epoch-99-avg-1.int8.onnx"),
        joiner=str(root / "joiner-epoch-99-avg-1.int8.onnx"),
        num_threads=2, sample_rate=16000, feature_dim=80, decoding_method="greedy_search",
        enable_endpoint_detection=False, provider="cpu",
    )
    import array
    out = {}
    for key, pcm in pcm_list:
        st = rec.create_stream()
        a = array.array("h")
        a.frombytes(pcm[: len(pcm) // 2 * 2])
        st.accept_waveform(16000, [x / 32768.0 for x in a])
        st.input_finished()
        while rec.is_ready(st):
            rec.decode_stream(st)
        r = rec.get_result(st)
        out[key] = (r if isinstance(r, str) else r.text) or ""
    return out


async def stream_pcm_rt(ctl: ControlClient, pcm: bytes, frame_ms: int = 40) -> tuple[float, float]:
    bpf = int(16000 * 2 * frame_ms / 1000)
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


def parse_winlive_timeline(log: ProcessLog) -> dict:
    begins: dict[str, tuple[float, str, int, str, int]] = {}
    intervals: list[dict] = []
    res_rows: list[dict] = []
    for t, line in log.snapshot():
        if "[winlive begin]" in line:
            m = re.search(r"cmd=(\S+)\s+task=(\d+)\s+ch=(\S+).*?ep=(\d+).*?line=(.*)$", line)
            if m:
                cid = m.group(1)
                begins[cid] = (t, m.group(3), int(m.group(4)), m.group(5), int(m.group(2)))
        elif "[winlive res]" in line or "[winlive refuse]" in line:
            m = re.search(r"cmd=(\S+)\s+task=(\d+).*?ep=(\d+)\s+outcome=(\S+)", line)
            if m:
                cid, tid_r, epv, outcome = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)
            else:
                m2 = re.search(r"cmd=(\S+)", line)
                cid = m2.group(1) if m2 else ""
                outcome = "refused" if "[winlive refuse]" in line else "unknown"
                tid_r, epv = 0, 0
            b = begins.get(cid)
            rec = {
                "cmd_id": cid, "task_id": tid_r or (b[4] if b else 0),
                "t_end": t, "t_begin": b[0] if b else t,
                "ch": b[1] if b else "?", "ep": epv or (b[2] if b else 0),
                "outcome": outcome,
                "dur_ms": round((t - b[0]) * 1000, 2) if b else None,
                "line": b[3] if b else "",
            }
            res_rows.append(rec)
            if b and cid:
                intervals.append(rec)
    return {"res": res_rows, "intervals": intervals}


def count_post_fence_executions(res_rows: list[dict], cancels: list[tuple[float, int, int]], since_t: float) -> int:
    """Count commands that EXECUTED (`executed`) below their OWN task's epoch floor before command BEGIN."""
    # Map task_id -> list of (t_cancel, min_valid_epoch)
    floors_by_task: dict[int, list[tuple[float, int]]] = {}
    for (tc, tid_c, mve) in cancels:
        if tid_c and mve > 0:
            floors_by_task.setdefault(tid_c, []).append((tc, mve))
    bad = 0
    for r in res_rows:
        if r["t_begin"] < since_t or r["outcome"] != "executed":
            continue
        tid_r = r.get("task_id", 0)
        if not tid_r:
            continue
        fl = 0
        for (tc, mve) in floors_by_task.get(tid_r, []):
            # Same WS stream order: cancel messages sent before commands reach client before those commands.
            if tc <= r["t_begin"] - 0.001 and mve > fl:
                fl = mve
        if fl and r["ep"] < fl:
            bad += 1
    return bad


def read_calc_result_text() -> list[str]:
    out = []
    seen_pid = set()
    for (_h, pid, t) in find_top_windows(title_sub="计算器"):
        if pid in seen_pid:
            continue
        seen_pid.add(pid)
        for d in uia_dump_powershell(pid):
            if d.get("id") == "CalculatorResults" or (isinstance(d.get("name"), str) and d["name"].startswith("显示为")):
                out.append(d.get("name") or "")
    return out


async def main() -> int:
    ev_dir = ROOT / "test_evidence" / f"complex_{int(time.time())}"
    ev_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []

    def record(name: str, ok: bool, detail: dict):
        row = {"name": name, "ok": bool(ok), "t_wall": time.time(), **detail}
        results.append(row)
        (ev_dir / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[{'PASS' if ok else 'FAIL'}] {name}\n  {json.dumps(detail, ensure_ascii=False)[:1800]}", flush=True)

    if not desktop_unlocked():
        record("preflight_unlocked", False, {})
        return 2

    # Pre-verify clean voice city strings via REAL offline ASR on synthesized PCM (select TTS utterances, never inject text!)
    cfg0 = FastLaneConfig()
    candidate_cities = ["北京", "杭州", "成都", "西安", "青岛", "大连"]
    c_pcm = [(c, synthesize_pcm16_16k(f"城市改成{c}", ev_dir / "presynth", rate_of_speech=1)) for c in candidate_cities]
    c_asr = offline_asr_check(c_pcm, cfg0)
    clean_cities = [c for c in candidate_cities if c in c_asr[c] and "城市" in c_asr[c]]
    print("Clean voice cities:", clean_cities, c_asr, flush=True)

    # Pre-verify math operand pairs (two-digit random pairs -> CN numerals)
    math_cands = []
    for a, b in [(37, 18), (24, 15), (46, 12), (28, 17), (53, 14), (39, 16), (62, 13), (44, 21), (35, 19), (48, 17)]:
        ph = f"不对改成计算{cn_num(a)}乘以{cn_num(b)}"
        math_cands.append(((a, b), ph, synthesize_pcm16_16k(ph, ev_dir / "presynth", rate_of_speech=1)))
    m_asr = offline_asr_check([(f"{ab[0]}x{ab[1]}", pcm) for ab, _, pcm in math_cands], cfg0)
    clean_math = []
    for ab, ph, pcm in math_cands:
        k = f"{ab[0]}x{ab[1]}"
        txt = m_asr[k]
        if (cn_num(ab[0]) in txt or str(ab[0]) in txt) and (cn_num(ab[1]) in txt or str(ab[1]) in txt):
            clean_math.append((ab[0], ab[1], ph))
    print("Clean voice math pairs:", clean_math, flush=True)

    turn_stats: list[dict] = []
    lane_calls: list[tuple[float, int, str]] = []

    # ---------------------------------------------------------------- Brain #1 (drive)
    cfg = FastLaneConfig(planner_strategy="race", asr_enabled=True)
    srv1, hub1, url1 = await run_server(port=0, cfg=cfg, owner_only=False, enable_voice=True)
    coord = hub1.coordinator
    orig_produce = coord_mod.produce_planner_into_intake

    async def wrapped_produce(*args, **kwargs):
        t0 = time.monotonic()
        st = await orig_produce(*args, **kwargs)
        turn_stats.append({"t_end": time.monotonic(), "t_start": t0, "stats": st})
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

    def spy_ear(ev: EarEvent):
        ear_events.append({
            "t": time.monotonic(), "text": ev.text, "is_final": ev.is_final,
            "source": ev.source, "uid": ev.utterance_id,
        })
        if coord.asr is not None and hasattr(coord, "_orig_ear_thread"):
            pass

    # Bind spy so ASR thread -> loop callback goes through spy then original handling
    orig_handle_ear = coord.handle_ear_event

    async def spy_handle_ear(ev: EarEvent):
        ear_events.append({
            "t": time.monotonic(), "text": ev.text, "is_final": ev.is_final,
            "source": ev.source, "uid": ev.utterance_id,
        })
        return await orig_handle_ear(ev)

    coord.handle_ear_event = spy_handle_ear  # type: ignore

    cancel_ws_log: list[tuple[float, int, int]] = []  # (t_monotonic, task_id, min_valid_epoch)

    # Fixture apps A & B
    sw = u32.GetSystemMetrics(0)  # physical width
    sh_px = u32.GetSystemMetrics(1)
    print(f"Physical screen: {sw}x{sh_px}", flush=True)
    fx_a = FixtureApp("订单处理台甲", 40, 110, ev_dir, "CX_A")
    fx_b = FixtureApp("订单处理台乙", max(700, sw - 520), 110, ev_dir, "CX_B")

    ctl_port = free_port()
    wl = ProcessLog([WINLIVE_EXE, "--brain", url1, "--mode", "drive", "--control-port", str(ctl_port)], ev_dir / "winlive_cx.log")

    auto_confirm = {"enabled": True, "log": []}

    async def confirm_sim():
        from freefall.fastlane.session import FastSession as _FS
        orig_send = None
        seen = set()
        while True:
            try:
                if auto_confirm["enabled"]:
                    for cid in list(hub1.confirm_broker.user_pending.keys()):
                        if cid in seen:
                            continue
                        seen.add(cid)
                        e = hub1.confirm_broker.user_pending.get(cid)
                        if e is None:
                            continue
                        cl = e.cmd_line
                        await asyncio.sleep(0.55)
                        if cid in hub1.confirm_broker.user_pending:
                            dlg = find_confirm_dialog()
                            okc = dialog_button_click(dlg[0], "允许执行") if dlg else False
                            auto_confirm["log"].append({"cid": cid, "cmd": cl, "clicked_ok": okc})
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(0.08)

    ct = asyncio.create_task(confirm_sim())

    try:
        t_w = time.monotonic()
        fs = None
        while time.monotonic() - t_w < 15:
            fs = hub1.by_target.get("local")
            if fs is not None and not fs.closed and fs.views[0].ring.newest() is not None and coord.asr is not None:
                break
            await asyncio.sleep(0.1)
        ctl = ControlClient(ctl_port)
        # Hook send_json to log cancel fences timestamps
        orig_fs_send = fs.send_json

        async def spy_fs_send(kind, data, env_id=None):
            if kind == "computer.input.cancel":
                cancel_ws_log.append((time.monotonic(), int(data.get("task_id") or 0), int(data.get("min_valid_epoch") or 0)))
            return await orig_fs_send(kind, data, env_id)

        fs.send_json = spy_fs_send  # type: ignore

        coord.asr.pause_target("local", False)
        fx_a.bring_front()
        await asyncio.sleep(1.0)
        table0 = fs.views[0].element_store.latest
        pids_in_table = sorted(set(int(x) for x in fs.views[0].table_meta.get(table0.table, {}).get("el_proc", {}).values())) if table0 else []
        record("C0_complex_preflight_merged_table_and_voice", len(clean_cities) >= 2 and fs is not None, {
            "clean_voice_cities": clean_cities, "clean_math_pairs_count": len(clean_math),
            "merged_table_size": len(table0) if table0 else 0, "pids_in_merged_table": pids_in_table,
            "includes_fixture_A_and_B_pids": bool(pids_in_table and fx_a.pid in pids_in_table and fx_b.pid in pids_in_table),
        })

        # ================================================================= C1 complex multi-window + 2 mid-flight changes
        tok_init1 = rand_tok(9)
        tok_init2 = rand_tok(9)
        tok_rev2 = rand_tok(10)
        city_pick = random.SystemRandom().choice(clean_cities) if clean_cities else "北京"

        fx_a.reset_fields()
        fx_b.reset_fields()
        fx_a.bring_front()
        await asyncio.sleep(0.5)
        pa0 = fx_a.press_events(0)
        pb0 = fx_b.press_events(0)
        st0_turns = len(turn_stats)
        tl0 = len(turn_stats)  # marker

        t0 = time.monotonic()
        init_text = (
            f"复杂协同任务，请连续分步完成："
            f"1) 在左侧窗口“订单处理台甲”（pid={fx_a.pid}）的“城市”输入框填入编码 {tok_init1}，并在它的“备注”框填入 {tok_init2}；"
            f"2) 然后在右侧窗口“订单处理台乙”（pid={fx_b.pid}）的“备注”框填入 {tok_init2}。"
            f"注意：严格不要点击任何“保存”、“发送”或“提交”按钮，只输入文字，全部填好后告诉我。"
        )
        ctl.task(init_text)
        task_main = None
        for _ in range(60):
            cands = [t for t in coord.tasks.values() if tok_init1 in t.user_text and t.created_t >= t0 - 1]
            if cands:
                task_main = max(cands, key=lambda x: x.created_t)
                break
            await asyncio.sleep(0.05)
        assert task_main is not None, "main task not created"

        t_first_gui = None
        for _ in range(120):
            if len(parse_winlive_timeline(wl)["res"]) > 0 and any(r["t_begin"] >= t0 for r in parse_winlive_timeline(wl)["res"]):
                t_first_gui = time.monotonic()
                break
            await asyncio.sleep(0.05)
        tl_after_first_gui = time.monotonic()

        # ---- Mid-flight voice change #1 (non-PTT continuous real-time PCM stream)
        await asyncio.sleep(1.5)  # deeper into planning / first steps
        voice_phrase = f"城市改成{city_pick}"
        pcm_v1 = synthesize_pcm16_16k(voice_phrase, ev_dir / "presynth", rate_of_speech=1)
        t_v1_audio_start = time.monotonic()
        ear_n0 = len(ear_events)
        ep_before_v1 = task_main.epoch
        await stream_pcm_rt(ctl, pcm_v1)
        t_v1_audio_stream_end = time.monotonic()
        # Trailing real-time silence (0.45s) so continuous ASR natural endpoint fires
        sil = b"\x00\x00" * 640
        for _ in range(12):
            ctl.pcm(sil)
            await asyncio.sleep(0.04)
        # Wait for ASR final of this utterance and epoch bump on task_main
        t_wait = time.monotonic()
        v1_final_ev = None
        while time.monotonic() - t_wait < 5.0:
            fins = [e for e in ear_events[ear_n0:] if e["is_final"] and e["t"] >= t_v1_audio_start]
            if fins:
                v1_final_ev = fins[-1]
                if task_main.epoch > ep_before_v1:
                    break
            await asyncio.sleep(0.01)
        t_after_v1_final = time.monotonic()
        t_v1_epoch_changed = task_main.epoch > ep_before_v1
        # Measure exact epoch bump event timestamp from coord.event_log
        rev_evs = [e for e in coord.event_log if e.get("type") == "revise" and e.get("task_id") == task_main.task_id]
        rev1_t = rev_evs[-1]["t"] if rev_evs else t_after_v1_final

        # ---- Mid-flight text change #2 (priority switch to B window备注 = tok_rev2) ~3.5s after voice change #1
        await asyncio.sleep(3.5)
        ep_before_v2 = task_main.epoch
        t_rev2 = time.monotonic()
        rev2_text = f"不对，再改一下：甲窗口备注先不要管了，把字符串 {tok_rev2} 填到乙窗口的“备注”框里，城市框保持 {city_pick}，仍然不要点保存或发送"
        ctl.task(rev2_text)
        t_rev2_done_submit = time.monotonic()
        for _ in range(60):
            if task_main.epoch > ep_before_v2 or task_main.cancelled or any(t.user_text == rev2_text for t in coord.tasks.values()):
                break
            await asyncio.sleep(0.03)
        # Check if revise #2 revised task_main or created task; track both
        task2_cands = [t for t in coord.tasks.values() if tok_rev2 in t.user_text]
        task_rev2_target = task_main if task_main.epoch > ep_before_v2 else (max(task2_cands, key=lambda x: x.created_t) if task2_cands else task_main)
        ep2_after = task_rev2_target.epoch

        # Wait for settle up to 70s
        settle_end = time.monotonic() + 70
        target_fields_ok = False
        while time.monotonic() < settle_end:
            fa_vals = await asyncio.to_thread(uia_field_map, fx_a.pid)
            fb_vals = await asyncio.to_thread(uia_field_map, fx_b.pid)
            if tok_rev2 in (fb_vals.get("备注") or "") and (fa_vals.get("城市") or "") == city_pick:
                target_fields_ok = True
                break
            await asyncio.sleep(0.2)

        fa_final = await asyncio.to_thread(uia_field_map, fx_a.pid)
        fb_final = await asyncio.to_thread(uia_field_map, fx_b.pid)
        presses_a = fx_a.press_events(t0)
        presses_b = fx_b.press_events(t0)
        bad_buttons = [l for _, l in presses_a + presses_b if ("label=保存" in l or "label=发送" in l or "label=提交" in l)]

        wl_tl = parse_winlive_timeline(wl)
        stale_execs = count_post_fence_executions(wl_tl["res"], cancel_ws_log, t0)
        t1_end = time.monotonic()

        # Timing metrics for C1
        turns_c1 = [x["stats"] for x in turn_stats if x["t_start"] >= t0]
        v1_partials = [e for e in ear_events[ear_n0:] if not e["is_final"] and e["t"] >= t_v1_audio_start]
        t_v1_first_partial_ms = round((v1_partials[0]["t"] - t_v1_audio_start) * 1000, 1) if v1_partials else None
        fence_to_rev2_ms = round((t_rev2_done_submit - t_rev2) * 1000, 2)

        record(
            "C1_multiwindow_two_midflight_changes_speed",
            stale_execs == 0
            and target_fields_ok
            and tok_rev2 in (fb_final.get("备注") or "")
            and (tok_init2 not in (fb_final.get("备注") or ""))
            and fa_final.get("城市") == city_pick
            and len(bad_buttons) == 0
            and (task_main.epoch > ep_before_v1),
            {
                "params": {"tok_init1": tok_init1, "tok_init2": tok_init2, "tok_rev2": tok_rev2, "city_pick": city_pick, "voice_phrase_v1": voice_phrase},
                "final_fields": {"A_城市": fa_final.get("城市"), "A_备注": fa_final.get("备注"), "B_备注": fb_final.get("备注")},
                "forbidden_save_or_send_presses": bad_buttons,
                "all_presses_on_AB": [l for _, l in (presses_a + presses_b)],
                "stale_epoch_executions": stale_execs,
                "task_main_epoch_before_v1": ep_before_v1,
                "task_main_epoch_after_v1": task_main.epoch,
                "rev2_target_epoch": ep2_after,
                "speed_ms": {
                    "submit_to_first_gui_action": round((tl_after_first_gui - t0) * 1000, 1),
                    "total_wall_s": round(t1_end - t0, 2),
                    "v1_audio_stream_s": round((t_v1_audio_stream_end - t_v1_audio_start), 2),
                    "v1_first_partial_ms": t_v1_first_partial_ms,
                    "v1_asr_final_to_epoch_bump_ms": round((rev1_t - v1_final_ev["t"]) * 1000, 1) if v1_final_ev and t_v1_epoch_changed else None,
                    "v1_asr_final_text": v1_final_ev["text"] if v1_final_ev else None,
                    "v1_partials_sample": [e["text"] for e in v1_partials][:8],
                    "rev2_submit_local_return_ms": fence_to_rev2_ms,
                    "model_turns_count": len(turns_c1),
                    "model_tfcl_ms_list": sorted([round(v["tfcl_ms"], 1) for s in turns_c1 for v in s.get("lanes", {}).values() if v.get("tfcl_ms")])[:20],
                    "client_cmd_exec_dur_ms_p50": sorted([r["dur_ms"] for r in wl_tl["res"] if r["dur_ms"] and r["t_begin"] >= t0])[: max(1, len([1 for r in wl_tl['res'] if r['dur_ms'] and r['t_begin']>=t0]) // 2)][:1] or None,
                    "confirm_dialogs_auto_clicked": auto_confirm["log"][-5:],
                },
                "task_states_now": [(t.task_id, t.state, t.user_text[:40]) for t in coord.tasks.values() if t.created_t >= t0 - 1],
            },
        )

        # Clean tasks before C2
        for t in list(coord.tasks.values()):
            if not t.cancelled and not t.is_terminal():
                await coord._cancel_task(t)
        await asyncio.sleep(0.5)

        # ================================================================= C2 Calculator + voice operand change
        a1, b1 = random.SystemRandom().randint(12, 35), random.SystemRandom().randint(11, 24)
        if not clean_math:
            clean_math.append((37, 18, "不对改成计算三十七乘以十八"))
        a2, b2, rev_math_phrase = random.SystemRandom().choice(clean_math)

        # Ensure calculator open via real L0 voice/text `open` ("打开计算器")
        ctl.task("打开计算器")
        calc_pid_seen = None
        t_calc_open = time.monotonic()
        while time.monotonic() - t_calc_open < 10.0:
            wins = find_top_windows(title_sub="计算器")
            if wins:
                calc_pid_seen = wins[0][1]
                break
            await asyncio.sleep(0.1)
        open_ms = (time.monotonic() - t_calc_open) * 1000.0

        fx_a.reset_fields()
        fx_a.bring_front()
        await asyncio.sleep(0.4)

        ctl.task(
            f"请操作计算器（如果不在前台请打开或点击计算器）计算 {a1} 乘以 {b1}，"
            f"算出正确结果后，把结果数字写入左侧窗口“订单处理台甲”（pid={fx_a.pid}）的“备注”框里，只写结果数字本身。"
        )
        await asyncio.sleep(4.0)  # mid-calculation / planning

        # Voice mid-flight math revise via PTT real PCM stream
        uid_m = f"ptt_math_{int(time.time())}"
        ctl.ptt_start(uid_m)
        t_m_audio_start = time.monotonic()
        pcm_m = synthesize_pcm16_16k(rev_math_phrase, ev_dir / "presynth", rate_of_speech=1)
        ear_m0 = len(ear_events)
        ep_m_before = None
        m_tasks_before = [t for t in coord.tasks.values() if "乘以" in t.user_text and not t.cancelled and not t.is_terminal()]
        if m_tasks_before:
            ep_m_before = max(m_tasks_before, key=lambda x: x.created_t).epoch
        await stream_pcm_rt(ctl, pcm_m)
        ctl.ptt_end(uid_m)
        t_m_end_sent = time.monotonic()

        # Wait up to 85s for final result on Calculator or A备注 == a2*b2
        expected_prod = a2 * b2
        prod_str = str(expected_prod)
        t_m_wait = time.monotonic()
        calc_txt_seen = ""
        note_seen = ""
        a_m_final_ev = None
        while time.monotonic() - t_m_wait < 85.0:
            if a_m_final_ev is None:
                fins = [e for e in ear_events[ear_m0:] if e["is_final"] and e["source"] == "ptt"]
                if fins:
                    a_m_final_ev = fins[0]
            calc_txt_seen = " | ".join(await asyncio.to_thread(read_calc_result_text))
            note_seen = (await asyncio.to_thread(uia_field_map, fx_a.pid)).get("备注") or ""
            # Strip thousands separators in calculator result
            digits_calc = re.sub(r"[^0-9]", "", calc_txt_seen.split("显示为")[-1]) if "显示为" in calc_txt_seen else ""
            if digits_calc == prod_str or note_seen.strip().replace(",", "") == prod_str:
                # Let a brief settle to ensure no later override
                await asyncio.sleep(0.8)
                calc_txt_seen = " | ".join(await asyncio.to_thread(read_calc_result_text))
                note_seen = (await asyncio.to_thread(uia_field_map, fx_a.pid)).get("备注") or ""
                break
            await asyncio.sleep(0.7)

        wl_tl_c2 = parse_winlive_timeline(wl)
        stale_c2 = count_post_fence_executions(wl_tl_c2["res"], cancel_ws_log, t_m_audio_start - 10)
        ptt_flush_ms_worker = coord.asr.metrics.get("last_ptt_flush_ms")
        ptt_flush_ms_e2e = round((a_m_final_ev["t"] - t_m_end_sent) * 1000, 1) if a_m_final_ev else None
        digits_calc_final = re.sub(r"[^0-9]", "", calc_txt_seen.split("显示为")[-1]) if "显示为" in calc_txt_seen else ""
        hit_prod = (digits_calc_final == prod_str or note_seen.strip().replace(",", "") == prod_str)

        record(
            "C2_calculator_cross_app_voice_operand_change",
            hit_prod and a_m_final_ev is not None,
            {
                "init_operands": [a1, b1], "revised_operands": [a2, b2], "expected_product": expected_prod,
                "voice_revise_phrase": rev_math_phrase,
                "asr_ptt_final_text": a_m_final_ev["text"] if a_m_final_ev else None,
                "asr_ptt_partials": [e["text"] for e in ear_events[ear_m0:] if not e["is_final"] and e["t"] >= t_m_audio_start][:10],
                "calc_open_detected_ms": round(open_ms, 1), "calc_pid": calc_pid_seen,
                "speed_ms": {
                    "ptt_flush_worker_thread_ms": round(ptt_flush_ms_worker, 2) if isinstance(ptt_flush_ms_worker, (int, float)) else None,
                    "ptt_end_to_coordinator_final_receipt_ms": ptt_flush_ms_e2e,
                    "ptt_qdepth_at_end": coord.asr.metrics.get("ptt_qdepth_at_end"),
                    "voice_end_to_expected_product_visible_ms": round((time.monotonic() - t_m_end_sent) * 1000, 1) if hit_prod else None,
                },
                "calc_display_seen": calc_txt_seen,
                "A_备注_seen": note_seen,
                "stale_epoch_executions_in_window": stale_c2,
                "confirm_dialogs_log_tail": auto_confirm["log"][-4:],
            },
        )

        # Stop drive winlive cleanly before background session test
        ctl.close()
        wl.stop()
        for t in list(coord.tasks.values()):
            if not t.cancelled and not t.is_terminal():
                await coord._cancel_task(t)
        await asyncio.sleep(0.4)
        srv1.close()
        await srv1.wait_closed()
        await coord.stop()
        coord_mod.produce_planner_into_intake = orig_produce

        # ================================================================= C3 Background multi-PID concurrency & foreground peace
        cfg_b = FastLaneConfig(planner_strategy="race", asr_enabled=False)
        srv_b, hub_b, url_b = await run_server(port=0, cfg=cfg_b, owner_only=False, enable_voice=False)
        coord_b = hub_b.coordinator

        fx_c = FixtureApp("并发测试窗C", 40, 90, ev_dir, "CC_C")
        fx_d = FixtureApp("并发测试窗D", max(600, sw - 520), 90, ev_dir, "CC_D")
        u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        u32.SetWindowPos(fx_c.hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # HWND_TOP, NOACTIVATE
        u32.SetWindowPos(fx_d.hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        fx_d.bring_front()
        await asyncio.sleep(0.3)
        fg_before = u32.GetForegroundWindow()

        ctl_port_b = free_port()
        wl_b = ProcessLog([WINLIVE_EXE, "--brain", url_b, "--mode", "background", "--control-port", str(ctl_port_b)], ev_dir / "winlive_bg.log")
        ctl_b = None
        try:
            t_w = time.monotonic()
            fsb = None
            while time.monotonic() - t_w < 12:
                fsb = hub_b.by_target.get("local")
                if fsb is not None and not fsb.closed and fsb.views[0].element_store.latest is not None:
                    break
                await asyncio.sleep(0.1)
            await asyncio.sleep(1.2)
            ctl_b = ControlClient(ctl_port_b)

            latest_t = fsb.views[0].element_store.latest
            t_id = latest_t.table
            meta = fsb.views[0].table_meta.get(t_id, {})
            el_proc = meta.get("el_proc", {})
            procs_map = meta.get("procs", {})

            def find_field_n(target_pid: int, field_title: str):
                for n, el in latest_t.elements.items():
                    if el_proc.get(str(n)) == target_pid and el.get("role") == "field" and el.get("title") == field_title:
                        return int(n)
                return None

            n_note_c = find_field_n(fx_c.pid, "备注")
            n_note_d = find_field_n(fx_d.pid, "备注")

            async def send_uia_type_locked(n_el: int, text: str) -> dict:
                import uuid as _uuid

                pid_v = int(el_proc[str(n_el)])
                st_v = int(procs_map[str(pid_v)])
                cid = "c_" + _uuid.uuid4().hex[:20]
                wire = {
                    "cmd_id": cid, "op_id": "op_" + _uuid.uuid4().hex[:24],
                    "task_id": abs(hash(cid)) % 1000000 + 10, "epoch": 1, "revision": 1,
                    "lease_id": "", "confirm_id": "",
                    "channel": "uia", "line": f'type #{n_el} "{text}"', "mode": "background",
                    "view_key": 0, "frame_seq": latest_t.frame_seq, "captured_after_t": 0.0,
                    "element": {"table": t_id, "n": n_el},
                    "pid": pid_v, "pid_start": st_v, "ax_only": True, "confirmed": False,
                    "payload_sha256": "", "timeout_ms": 1500, "settle_hint": "fast",
                }
                async with coord_b.locks.hold([("proc", "local", pid_v, st_v)], timeout=10.0):
                    r = await fsb.request_pend(cid, "computer.commands", 10.0, {"cmds": [wire]})
                    return r or {"ok": False, "outcome": "timeout"}

            if n_note_c is None or n_note_d is None:
                record("C3a_locked_background_cross_pid_overlap_same_pid_serial", False, {
                    "reason": "target field not in merged table",
                    "pids_in_table": sorted({int(v) for v in el_proc.values()}),
                    "expected_pids": [fx_c.pid, fx_d.pid],
                    "elements_sample": [(n, e.get("role"), e.get("title"), el_proc.get(str(n))) for n, e in list(latest_t.elements.items())[:30]],
                })
            else:
                toks_c = [rand_tok(6) for _ in range(4)]
                toks_d = [rand_tok(6) for _ in range(4)]
                t_c3a0 = time.monotonic()
                coros = [send_uia_type_locked(n_note_c, tk) for tk in toks_c] + [send_uia_type_locked(n_note_d, tk) for tk in toks_d]
                results_c3a = await asyncio.gather(*coros)
                t_c3a_ms = round((time.monotonic() - t_c3a0) * 1000, 1)
                await asyncio.sleep(0.4)

                wl_b_tl = parse_winlive_timeline(wl_b)
                ivs = []
                for r in wl_b_tl["intervals"]:
                    m = re.search(r"type #(\d+)", r["line"])
                    if not m or r["dur_ms"] is None:
                        continue
                    n_v = int(m.group(1))
                    pv = int(el_proc.get(str(n_v), 0))
                    ivs.append((r["t_begin"], r["t_end"], pv, r["cmd_id"], r["outcome"]))
                cross_overlap = 0
                same_overlap = 0
                for i in range(len(ivs)):
                    for j in range(i + 1, len(ivs)):
                        a, b = ivs[i], ivs[j]
                        if max(a[0], b[0]) < min(a[1], b[1]):
                            if a[2] != b[2]:
                                cross_overlap += 1
                            else:
                                same_overlap += 1
                note_c_after = uia_field_map(fx_c.pid).get("备注") or ""
                note_d_after = uia_field_map(fx_d.pid).get("备注") or ""
                fg_unchanged_after_a = (u32.GetForegroundWindow() == fg_before)
                # Separate true non-activating focus check using button Invoke (press #) on C/D "取消" buttons:
                # Windows UIA SetValue on Edit controls is known to focus them, whereas Invoke does not target focus.
                n_btn_c = next((int(n) for n, e in latest_t.elements.items() if el_proc.get(str(n)) == fx_c.pid and e.get("title") == "取消" and e.get("role") == "button"), None)
                fg_for_btn_test_before = u32.GetForegroundWindow()

                async def invoke_btn(n_b: int):
                    pid_b = int(el_proc[str(n_b)])
                    st_b = int(procs_map[str(pid_b)])
                    import uuid as _uuid
                    cid_b = "c_" + _uuid.uuid4().hex[:20]
                    w_b = {
                        "cmd_id": cid_b, "op_id": "op_" + _uuid.uuid4().hex[:24], "task_id": 880011, "epoch": 1, "revision": 1,
                        "lease_id": "", "confirm_id": "", "channel": "uia", "line": f"press #{n_b}", "mode": "background",
                        "view_key": 0, "frame_seq": latest_t.frame_seq, "captured_after_t": 0.0,
                        "element": {"table": t_id, "n": n_b}, "pid": pid_b, "pid_start": st_b, "ax_only": True,
                        "confirmed": False, "payload_sha256": "", "timeout_ms": 1500, "settle_hint": "none",
                    }
                    async with coord_b.locks.hold([("proc", "local", pid_b, st_b)], timeout=8.0):
                        return await fsb.request_pend(cid_b, "computer.commands", 8.0, {"cmds": [w_b]})

                btn_ok_res = False
                fg_unchanged_btn = False
                if n_btn_c is not None:
                    rb = await invoke_btn(n_btn_c)
                    btn_ok_res = bool(rb and rb.get("ok"))
                    fg_unchanged_btn = (u32.GetForegroundWindow() == fg_for_btn_test_before)

                ok_c3a = (
                    cross_overlap >= 1 and same_overlap == 0
                    and all(tk in note_c_after for tk in toks_c) and all(tk in note_d_after for tk in toks_d)
                    and btn_ok_res and fg_unchanged_btn
                )
                record("C3a_locked_background_cross_pid_overlap_same_pid_serial", ok_c3a, {
                    "wall_ms_8_commands": t_c3a_ms,
                    "cross_pid_overlap_pairs": cross_overlap, "same_pid_overlap_pairs": same_overlap,
                    "all_ok_results": sum(1 for r in results_c3a if r.get("ok")),
                    "C_备注_final": note_c_after, "D_备注_final": note_d_after,
                    "C_toks_all_present_no_lost_write": all(tk in note_c_after for tk in toks_c),
                    "D_toks_all_present_no_lost_write": all(tk in note_d_after for tk in toks_d),
                    "foreground_unchanged_after_SetValue(info)": fg_unchanged_after_a,
                    "button_invoke_ok": btn_ok_res,
                    "foreground_window_unchanged_on_button_invoke": fg_unchanged_btn,
                    "command_durations_ms": [round((b - a) * 1000, 1) for (a, b, *_r) in ivs],
                    "intervals_detail": [(round(a - t_c3a0, 4), round(b - t_c3a0, 4), pv, oc) for (a, b, pv, _cid, oc) in ivs],
                    "wl_b_tail": wl_b.tail(6),
                })

            t_bg_task0 = time.monotonic()
            task_bg, _ = await coord_b.submit_user_input(
                fsb, f"请在窗口“并发测试窗C”（pid={fx_c.pid}）里用 p #编号 点击它的“取消”按钮，不要动其他窗口，也不要切换前台焦点",
                source="text", utterance_id=f"bg_task_{rand_tok(6)}", is_final=True, view_key=0,
            )
            t_bg_done_ms = None
            c_cancel_hit = None
            while time.monotonic() - t_bg_task0 < 50:
                evs = [l for t_ev, l in fx_c.press_events(t_bg_task0) if "label=取消" in l]
                if c_cancel_hit is None and evs:
                    c_cancel_hit = evs[0]
                    t_bg_done_ms = round((c_cancel_hit[0] - t_bg_task0) * 1000, 1)
                if c_cancel_hit is not None and task_bg is not None and task_bg.state in ("done", "waiting_user", "paused"):
                    break
                await asyncio.sleep(0.1)
            fg_unchanged_after_b = (u32.GetForegroundWindow() == fg_before)
            record("C3b_model_driven_background_button_on_pid_no_focus_steal", bool(c_cancel_hit and fg_unchanged_after_b), {
                "C_button_cancel_pressed": c_cancel_hit[1] if c_cancel_hit else None,
                "time_to_button_press_ms": t_bg_done_ms,
                "task_state": task_bg.state if task_bg else None,
                "wall_ms": round((time.monotonic() - t_bg_task0) * 1000, 1),
                "foreground_window_unchanged": fg_unchanged_after_b,
                "fg_hwnd_before": fg_before, "fg_hwnd_now": u32.GetForegroundWindow(),
                "task_feedback": task_bg.last_feedback[-3:] if task_bg else None,
            })
        finally:
            if ctl_b is not None:
                ctl_b.close()
            wl_b.stop()
            fx_c.stop()
            fx_d.stop()
            srv_b.close()
            await srv_b.wait_closed()
            await coord_b.stop()

    except Exception as e:
        import traceback

        traceback.print_exc()
        record("complex_suite_exception", False, {"error": f"{type(e).__name__}: {e}", "wl_tail": wl.tail(40)})
    finally:
        ct.cancel()
        try:
            ctl.close()
        except Exception:
            pass
        wl.stop()
        fx_a.stop()
        fx_b.stop()
        srv1.close()
        try:
            await srv1.wait_closed()
            await coord.stop()
        except Exception:
            pass
        import subprocess as _sp

        _sp.run(["powershell", "-NoProfile", "-Command",
                 "Get-Process CalculatorApp -ErrorAction SilentlyContinue | Where-Object {$_.StartTime -gt (Get-Date).AddHours(-2)} | Stop-Process -Force"],
                capture_output=True, timeout=10)

    passed = sum(1 for r in results if r["ok"])
    print(f"SUITE_COMPLEX_SUMMARY {passed}/{len(results)} passed -> {ev_dir / 'results.json'}", flush=True)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
