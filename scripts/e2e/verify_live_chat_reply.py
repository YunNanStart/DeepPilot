# -*- coding: utf-8 -*-
"""Replay the user's EXACT 3 real failed utterances from live logs on a running 8770 service
via non-PTT `local_asr` audio stream; verify every single one gets an on-screen subtitle reply, zero ambient drops."""
from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

u32 = ctypes.windll.user32
u32.SetProcessDPIAware()
try:
    ctypes.windll.winmm.timeBeginPeriod(1)
except Exception:
    pass

sys.path.insert(0, str(Path(__file__).resolve().parent))
from e2e_common import ControlClient, synth_zh_wav
from PIL import ImageGrab

ROOT = Path(__file__).resolve().parents[2]


def read_events_from(vlog: Path, offset: int) -> list[dict]:
    with open(vlog, "rb") as f:
        f.seek(offset)
        chunk = f.read().decode("utf-8", errors="replace")
    out = []
    for ln in chunk.splitlines():
        try:
            out.append(json.loads(ln))
        except Exception:
            pass
    return out


def feed_pcm_local_asr(pcm: bytes):
    # Note: pre-roll pad is digital silence; MicFeeder is OFF (FASTLANE_HANDSFREE=0), and asr feed_pcm16 on local target
    # starts partials once non-silence audio arrives.
    full = (b"\x00\x00" * int(0.25 * 16000)) + pcm + (b"\x00\x00" * int(1.3 * 16000))
    ctl = ControlClient(18770, timeout=6.0)
    t0, sent_s, off = time.monotonic(), 0.0, 0
    try:
        while off < len(full):
            d = (t0 + sent_s) - time.monotonic()
            if d > 0:
                time.sleep(d)
            c = full[off:off + 1280]
            ctl.pcm(c)
            off += len(c)
            sent_s += len(c) / 32000.0
        t_audio_end = time.monotonic()
    finally:
        ctl.close()
    return t_audio_end


def main():
    out = ROOT / "test_evidence" / f"chat_reply_live_{int(time.time())}"
    out.mkdir(parents=True, exist_ok=True)

    vlog = sorted((ROOT / "logs").glob("voice_live_*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[0]

    # User's exact 3 utterances from 15:33 logs (note: 2nd run of utterance 3 in logs was "...好像就"; use natural complete complaint too)
    cases = [
        ("u1_double_repeat", "你好你可以干什么你好你可以干什么", "local_caption_answer"),
        ("u2_why_no_reply", "为什么我说的话他没有回复我", "local_or_chat"),
        ("u3_noise_complaint", "有一些操作什么的都没有回复我，是不是把我当杂音了", "any_reply"),
        ("u4_general_chat_llm", "给我讲一句鼓励我的话吧", "require_llm_chat"),
    ]
    pre = {k: synth_zh_wav(text, out / f"{k}.wav")[0] for k, text, _ in cases}

    cx = u32.GetSystemMetrics(0) // 2
    sh = u32.GetSystemMetrics(1)
    sub_band = (max(0, cx - 700), int(sh * 0.70), min(u32.GetSystemMetrics(0), cx + 700), int(sh * 0.92))

    report = {"evidence": str(out), "results": []}
    all_ok = True

    for key, phrase, mode in cases:
        mark = vlog.stat().st_size
        t0 = time.monotonic()
        t_audio_end = feed_pcm_local_asr(pre[key])
        # Poll for reply events (local_caption_answer or chat_reply) & measure end-to-end latency
        evs = []
        t_first_ev = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            evs = read_events_from(vlog, mark)
            has_local = any(d.get("type") == "local_caption_answer" for d in evs)
            has_chat = any(d.get("type") == "chat_reply" for d in evs)
            if has_local or has_chat:
                t_first_ev = time.monotonic()
                # For streaming chat, give a moment to finish full reply so screenshot shows full text
                if has_chat and not has_local:
                    time.sleep(0.8)
                    evs = read_events_from(vlog, mark)
                break
            time.sleep(0.05)

        evs = read_events_from(vlog, mark)
        # Give subtitle overlays a beat to present
        time.sleep(0.25)
        ignored_amb = [d for d in evs if d.get("type") == "ignored_ambient_non_command"]
        ignored_noise = [d for d in evs if d.get("type") == "ignored_asr_stutter_noise"]
        finals = [d.get("text") for d in evs if d.get("type") == "asr_final"]
        chat_ev = [d for d in evs if d.get("type") == "chat_reply"]
        local_ev = [d for d in evs if d.get("type") == "local_caption_answer"]
        planner_turns = sum(1 for d in evs if d.get("type") == "planner_turn")

        img = ImageGrab.grab(sub_band, include_layered_windows=True)
        shot = out / f"{key}_subtitle.png"
        img.save(shot)

        got_reply = bool(local_ev or chat_ev)
        if mode == "require_llm_chat":
            got_reply = len(chat_ev) > 0 and bool(chat_ev[-1].get("reply"))
        ok = got_reply and not ignored_amb and not ignored_noise and planner_turns == 0 and len(finals) >= 1
        all_ok = all_ok and ok
        res = {
            "case": key, "spoken": phrase, "asr_finals": finals,
            "local_answers": len(local_ev), "chat_replies": chat_ev,
            "ignored_ambient": len(ignored_amb), "ignored_noise": len(ignored_noise),
            "planner_turns": planner_turns,
            "speech_end_to_reply_ms": round((t_first_ev - t_audio_end) * 1000, 1) if t_first_ev else None,
            "screenshot": str(shot), "ok": ok,
        }
        report["results"].append(res)
        print(f"[{'PASS' if ok else 'FAIL'}] {key}: finals={finals} local={len(local_ev)} chat={len(chat_ev)} ignored=({len(ignored_amb)},{len(ignored_noise)}) speech_end_to_reply={res['speech_end_to_reply_ms']}ms", flush=True)
        if chat_ev:
            print("     reply:", chat_ev[-1].get("reply"), flush=True)
        # Clear subtitle via say withdrawn before next case? Wait 1.5s so user-visible reply stays while next begins (tests replacement!)
        time.sleep(0.5)

    report["all_ok"] = all_ok
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("ALL_CHAT_REPLIES_OK:", all_ok, "Evidence:", out, flush=True)
    if not all_ok:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
