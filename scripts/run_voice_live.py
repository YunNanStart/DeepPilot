# -*- coding: utf-8 -*-
"""FastLane LIVE user-controlled voice session (real microphone on this Windows machine).

How to use:
  - 免提模式（默认开启）：直接开口说指令，停顿约 0.5 秒自动识别并执行（partial 阶段也会提前准备/触发本地反射）。
  - F8 按键说话：按住键盘 F8 说话，松开立即结束识别并执行（嘈杂环境更准）。
  - 紧急停止：连按两下 Esc（或按 Esc 松手接管前台键鼠）。
  - 重要确认：只有发送/执行/支付/永久删除等动作会在鼠标旁弹出 5 秒倒计时小圆圈：
      Enter（或 Ctrl+Enter）= 允许；Esc = 取消；5 秒不操作 = 自动取消。

Audio never leaves this machine (local sherpa-onnx INT8 ASR in-process).
"""
from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import asyncio  # noqa: E402

from freefall.fastlane.config import FastLaneConfig  # noqa: E402
from freefall.fastlane.server import run_server  # noqa: E402

WINLIVE_CANDIDATES = [
    Path(r"D:\ft-target\release\freefall-winlive.exe"),
    ROOT / "target" / "release" / "freefall-winlive.exe",
]

# ---------------------------------------------------------------------------
# Win32 winmm waveIn capture (zero third-party deps, 16kHz mono PCM16, 20ms frames)
# ---------------------------------------------------------------------------
winmm = ctypes.windll.winmm
user32 = ctypes.windll.user32
try:
    user32.SetProcessDPIAware()  # physical pixel coordinates for cursor-anchored annotations
except Exception:
    pass

MMSYSERR_NOERROR = 0
WAVE_MAPPER = -1
CALLBACK_NULL = 0x00000000
WHDR_DONE = 0x00000001


class WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p),
        ("dwBufferLength", ctypes.c_ulong),
        ("dwBytesRecorded", ctypes.c_ulong),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", ctypes.c_ulong),
        ("dwLoops", ctypes.c_ulong),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", ctypes.c_ushort),
        ("nChannels", ctypes.c_ushort),
        ("nSamplesPerSec", ctypes.c_ulong),
        ("nAvgBytesPerSec", ctypes.c_ulong),
        ("nBlockAlign", ctypes.c_ushort),
        ("wBitsPerSample", ctypes.c_ushort),
        ("cbSize", ctypes.c_ushort),
    ]


class WAVEINCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", ctypes.c_ushort),
        ("wPid", ctypes.c_ushort),
        ("vDriverVersion", ctypes.c_uint),
        ("szPname", ctypes.c_wchar * 32),
        ("dwFormats", ctypes.c_ulong),
        ("wChannels", ctypes.c_ushort),
        ("wReserved1", ctypes.c_ushort),
    ]


winmm.waveInOpen.argtypes = [
    ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint, ctypes.POINTER(WAVEFORMATEX),
    ctypes.c_size_t, ctypes.c_size_t, ctypes.c_ulong,
]
winmm.waveInOpen.restype = ctypes.c_uint
winmm.waveInPrepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), ctypes.c_uint]
winmm.waveInPrepareHeader.restype = ctypes.c_uint
winmm.waveInUnprepareHeader.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), ctypes.c_uint]
winmm.waveInAddBuffer.argtypes = [ctypes.c_void_p, ctypes.POINTER(WAVEHDR), ctypes.c_uint]
winmm.waveInAddBuffer.restype = ctypes.c_uint
winmm.waveInStart.argtypes = [ctypes.c_void_p]
winmm.waveInStop.argtypes = [ctypes.c_void_p]
winmm.waveInClose.argtypes = [ctypes.c_void_p]
winmm.waveInGetDevCapsW.argtypes = [ctypes.c_uint, ctypes.POINTER(WAVEINCAPSW), ctypes.c_uint]
winmm.waveInGetDevCapsW.restype = ctypes.c_uint


def default_mic_name() -> str:
    caps = WAVEINCAPSW()
    if winmm.waveInGetDevCapsW(WAVE_MAPPER, ctypes.byref(caps), ctypes.sizeof(caps)) == MMSYSERR_NOERROR:
        return caps.szPname
    return "default"


class MicFeeder:
    """Reads default microphone via waveIn and feeds LocalASR.feed_pcm16 directly (thread-safe)."""

    NBUF = 20
    FRAME_BYTES = 640  # 20ms @ 16kHz mono PCM16

    def __init__(self, asr_getter, target_id: str = "local", silence_trailing_s: float = 1.3, log=print):
        self.asr_getter = asr_getter
        self.target_id = target_id
        self.silence_trailing_s = silence_trailing_s
        self.log = log
        self.stop_ev = threading.Event()
        self.thread = None
        self.frames_captured = 0
        self.frames_fed = 0
        self.peak_mean_abs = 0.0
        self.meter = (0.0, 0)
        # Hands-free voice by default (user speaks directly without pressing keys); F8 also works anytime.
        self.handsfree = os.environ.get("FASTLANE_HANDSFREE", "1").strip().lower() not in ("0", "false", "no")
        self.noise_floor = 3.0
        self._speech_active = False
        self._last_voice_t = 0.0
        import collections
        self._preroll = collections.deque(maxlen=14)  # 280ms pre-roll keeps soft consonant onset intact

    def start(self):
        self.thread = threading.Thread(target=self._run, name="winmm-mic-capture", daemon=True)
        self.thread.start()

    def _run(self):
        h_wave = ctypes.c_void_p()
        wf = WAVEFORMATEX(1, 1, 16000, 32000, 2, 16, 0)
        rc = winmm.waveInOpen(ctypes.byref(h_wave), WAVE_MAPPER, ctypes.byref(wf), 0, 0, CALLBACK_NULL)
        if rc != MMSYSERR_NOERROR:
            self.log(f"[麦克风] 打开默认录音设备失败 MMRESULT={rc}（可检查系统默认麦克风或插耳机后重启）")
            return

        bufs = []
        hdrs = []
        ptrs = []
        for _ in range(self.NBUF):
            b = (ctypes.c_char * self.FRAME_BYTES)()
            h = WAVEHDR()
            h.lpData = ctypes.addressof(b)
            h.dwBufferLength = self.FRAME_BYTES
            bufs.append(b)
            hdrs.append(h)
            ptrs.append(ctypes.pointer(h))
            winmm.waveInPrepareHeader(h_wave, ptrs[-1], ctypes.sizeof(WAVEHDR))
            winmm.waveInAddBuffer(h_wave, ptrs[-1], ctypes.sizeof(WAVEHDR))

        winmm.waveInStart(h_wave)
        self.log(f"[麦克风] 已开始采集：{default_mic_name()}（16kHz 单声道 PCM16，仅本机识别）")

        last_voice_t = 0.0
        try:
            while not self.stop_ev.is_set():
                progressed = False
                for i, hp in enumerate(ptrs):
                    h = hp.contents
                    if h.dwFlags & WHDR_DONE:
                        progressed = True
                        n = h.dwBytesRecorded
                        raw = ctypes.string_at(h.lpData, n) if n else b""
                        # Re-queue buffer immediately so capture never drops
                        h.dwBytesRecorded = 0
                        winmm.waveInAddBuffer(h_wave, hp, ctypes.sizeof(WAVEHDR))
                        if not raw:
                            continue

                        self.frames_captured += 1
                        import array
                        arr = array.array("h")
                        arr.frombytes(raw[: len(raw) - (len(raw) % 2)])
                        arr = array.array("h", (max(-32768, min(32767, int(x * 3.0))) for x in arr))
                        raw_g = arr.tobytes()
                        mean_abs = (sum(abs(x) for x in arr) / len(arr)) if arr else 0.0
                        if mean_abs > self.peak_mean_abs:
                            self.peak_mean_abs = mean_abs

                        now = time.monotonic()
                        f8_now = bool(user32.GetAsyncKeyState(0x77) < 0)  # VK_F8 optional push-to-talk override
                        asr = self.asr_getter()
                        if asr is None:
                            continue

                        thresh = max(95.0, min(380.0, self.noise_floor * 3.5))
                        loud_now = mean_abs >= thresh
                        # Consecutive loud-frame streak for sustained speech onset (rejects isolated keyboard/mouse clicks)
                        self._loud_streak = getattr(self, "_loud_streak", 0) + 1 if loud_now else 0
                        audible = f8_now or (self.handsfree and (self._speech_active or self._loud_streak >= 2))
                        level = min(100, round(max(0.0, mean_abs - thresh * 0.6) ** 0.5 * 1.65))
                        self.meter = (now, level if audible else 0)

                        if f8_now:
                            # Explicit PTT hold always feeds real mic audio
                            if not getattr(self, "_prev_f8", False):
                                self.log("[F8 按下：听你说话，松开立即执行]")
                            asr.feed_pcm16(self.target_id, raw_g)
                            self.frames_fed += 1
                            self._last_f8_t = now
                        elif now - getattr(self, "_last_f8_t", 0) < 0.18:
                            # tiny tail after F8 release (FIFO ensures ptt_end flushes after it)
                            asr.feed_pcm16(self.target_id, raw_g)
                            self.frames_fed += 1
                        elif self.handsfree:
                            if self._speech_active:
                                # Always feed REAL microphone audio during an active utterance (NEVER substitute zeros
                                # for soft tails!). ASR's own adaptive endpointing decides sentence boundary cleanly;
                                # MicFeeder only stops active capture after a full 1.5s of quiet so cross-sentence
                                # audio is never dropped and pre-roll overlaps seamlessly.
                                sustain = mean_abs >= (thresh * 0.78)
                                if sustain:
                                    self._last_voice_t = now
                                asr.feed_pcm16(self.target_id, raw_g)
                                self.frames_fed += 1
                                if now - self._last_voice_t >= 1.5:
                                    self._speech_active = False
                            elif self._loud_streak >= 2:
                                # Two frames (40ms) plus pre-roll retain the onset.
                                self._speech_active = True
                                self._last_voice_t = now
                                while self._preroll:
                                    pre = self._preroll.popleft()
                                    asr.feed_pcm16(self.target_id, pre)
                                asr.feed_pcm16(self.target_id, raw_g)
                                self.frames_fed += 1
                            else:
                                self.noise_floor = max(0.5, 0.9925 * self.noise_floor + 0.0075 * min(mean_abs, 90.0))
                                self._preroll.append(raw_g)

                        self._prev_f8 = f8_now
                if not progressed:
                    time.sleep(0.004)
        finally:
            try:
                winmm.waveInStop(h_wave)
                for hp in ptrs:
                    winmm.waveInUnprepareHeader(h_wave, hp, ctypes.sizeof(WAVEHDR))
                winmm.waveInClose(h_wave)
            except Exception:
                pass

    def stop(self):
        self.stop_ev.set()
        if self.thread is not None:
            self.thread.join(timeout=3.0)


async def amain() -> int:
    log_dir = ROOT / "logs"
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / f"voice_live_{time.strftime('%Y%m%d_%H%M%S')}.jsonl"

    def log_line(obj: dict, also_console: str | None = None):
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps({**obj, "wall": time.time()}, ensure_ascii=False) + "\n")
        if also_console:
            print(also_console, flush=True)

    strategy = os.environ.get("FASTLANE_STRATEGY", "single")
    wl_mode = os.environ.get("WINLIVE_MODE", "drive")
    cfg = FastLaneConfig(
        planner_strategy=strategy, asr_enabled=True, asr_silence_s=float(os.environ.get("FASTLANE_ASR_SILENCE_S", "1.4")),
        speculative_quiet_ms=150, max_concurrent_vlm=2,
    )
    port = int(os.environ.get("FASTLANE_PORT", "8770"))
    srv, hub, url = await run_server(host="127.0.0.1", port=port, cfg=cfg, owner_only=False, enable_voice=True)
    coord = hub.coordinator
    if coord.asr is not None:
        coord.asr.pause_target("local", False)

    exe = next((p for p in WINLIVE_CANDIDATES if p.exists()), None)
    if exe is None:
        raise RuntimeError("freefall-winlive.exe release binary not found")

    wl_log_path = log_dir / f"winlive_live_{time.strftime('%Y%m%d_%H%M%S')}.log"
    wl_out = open(wl_log_path, "w", encoding="utf-8", errors="replace")
    wl_proc = subprocess.Popen(
        [str(exe), "--brain", url, "--mode", wl_mode],
        cwd=str(ROOT), stdout=wl_out, stderr=subprocess.STDOUT,
    )

    print("=" * 72, flush=True)
    print(" FastLane 实时语音操控已启动（本机免费模型 race 极速规划 + 本地离线 ASR）", flush=True)
    print(f" 大脑: {url}    客户端: {exe.name} (drive 模式)", flush=True)
    print(" - 【默认】直接开口说话即可操控电脑，无需按键（边说边做：本地指令中途即执行，复杂指令说话途中同步规划）", flush=True)
    print(" - 短命令（打开浏览器/记事本/显示桌面/点击XX/往下滚）边说边在 partial 阶段毫秒级执行", flush=True)
    print(" - 悬浮窗在屏幕顶部正中央（浅色圆角胶囊）：实时显示识别文字与执行状态；要停止说话不触发可直接关掉窗口或按 Esc 接管", flush=True)
    print(" - 说话中可随时改口（“不对，改成……”），或说“取消 / 算了”立即停止", flush=True)
    print(" - 鼠标旁 5 秒小圆圈只在发送/执行/支付等重要动作出现：Enter 允许 / Esc 取消 / 5 秒超时取消", flush=True)
    print(" - 连按两下 Esc 紧急停止全部输入；关闭本窗口即退出", flush=True)
    print("=" * 72, flush=True)

    log_line({"type": "started", "url": url, "mic": default_mic_name()})

    # Log recognized partials (throttled) & finals + model speed stats
    last_part_print: dict[str, tuple[str, float]] = {}
    orig_handle_ear = coord.handle_ear_event

    from freefall.fastlane.ear import looks_like_asr_noise as _looks_like_asr_noise

    IMPERATIVE_START_RE = __import__("re").compile(
        r"^(?:请|帮我|麻烦|给我|能不能|可以)?(?:帮我)?"
        r"(?:(?:在)?当前窗口|打开|启动|开启|点击|点一下|点|按下|按|输入|填入|填写|写一下|写一个|把|帮|搜一下|搜索|搜|"
        r"查一下|查询|查|找一下|找|删除|删掉|关掉|关闭|最小化|最大化|切换|运行|执行|保存|另存为|另存|新建|"
        r"往下|往上|向左|向右|往下滚|往上滚|滚动|滚|截图|播放|调大|调小|复制|粘贴|鼠标移|标注|框出|圈出|高亮|"
        r"输入框|文本框|撤销|重做|剪切|全选|清空|清除)"
    )

    def _clean_spoken_cmd_head(s: str) -> str:
        t = (s or "").strip()
        t = __import__("re").sub(r"^(?:(?:然后|接着|随后|紧接着|那么|好的)[，,、\s]*)", "", t)
        t = __import__("re").sub(r"^(?:嗯+|呃+|那个|诶+|啊+|哦+)[，,、\s]*", "", t)
        # Strip a single leading stutter char if followed by repeated word ("打打打开" -> "打开")
        dd = []
        for ch in t:
            if not dd or dd[-1] != ch:
                dd.append(ch)
        return "".join(dd)

    def _should_accept_handsfree(ev) -> bool:
        """Hands-free (non-PTT) acceptance: L0 / imperative instructions / active follow-ups / controls pass;
        background TV/conversation declarative fragments with no active task are ignored as ambient."""
        from freefall.fastlane.ear import classify_control, is_revise_text
        from freefall.fastlane.instant_zh import match_instant

        txt = (ev.text or "").strip()
        if not txt or _looks_like_asr_noise(txt):
            return False
        if classify_control(txt):
            return True
        from freefall.fastlane.subtitle import is_ai_question
        if getattr(ev, "is_final", True) and is_ai_question(txt):
            return True
        if match_instant(txt) is not None:
            return True
        clean = _clean_spoken_cmd_head(txt)
        if match_instant(clean) is not None:
            return True
        from freefall.fastlane.spoken_repair import should_forward_partial_to_coordinator
        has_waiting = any(t.target_id == ev.target_id and t.state == "waiting_user" and not t.cancelled for t in coord.tasks.values())
        if not getattr(ev, "is_final", True) and not should_forward_partial_to_coordinator(txt, has_waiting_user=has_waiting):
            return False
        if is_revise_text(txt) or clean.startswith(("补充", "再加上", "继续")):
            if not ev.is_final and re.search(r"(?:改成|换成|改为)[：: ]*$", txt):
                return False
            return True
        # Follow-up / answer while a task is waiting for user clarification (never random ambient fragments)
        active_wait = [t for t in coord.tasks.values() if t.target_id == ev.target_id and t.state == "waiting_user" and not t.cancelled and not t.is_terminal()]
        if active_wait:
            return True
        # New standalone utterance without active task: must look like an imperative instruction
        if IMPERATIVE_START_RE.match(clean):
            return True
        return False

    async def _cancel_partial_tasks_for_uid(uid: str, target_id: str) -> None:
        """Cancel non-terminal tasks created by partial speculation for this exact utterance."""
        try:
            from freefall.fastlane.ear import classify_control as _cc
            mapped_id = coord.utterance_map.get(uid)
            doomed = []
            for t in list(coord.tasks.values()):
                if t.cancelled or t.is_terminal():
                    continue
                if t.utterance_id == uid or (mapped_id is not None and mapped_id != -1 and t.task_id == mapped_id):
                    doomed.append(t)
            for t in doomed:
                await coord._cancel_task(t)
            if _cc is not None and uid in coord.utterance_map:
                coord.utterance_map[uid] = -1
            # Cancel pending stream-spec / debounce timers keyed by uid if present
            for attr in ("_stream_spec_tasks", "_debounce_tasks"):
                d = getattr(coord, attr, None)
                if isinstance(d, dict) and uid in d:
                    tm = d.pop(uid, None)
                    if tm is not None and hasattr(tm, "cancel"):
                        tm.cancel()
        except Exception as e:
            print(f"[cancel partial tasks warn] {e}", flush=True)

    _bare_type_until = [0.0]  # monotonic deadline waiting for body text after bare "输入"
    _chat_epoch = [0]
    _chat_tasks: set = set()
    _chat_active = [False]

    async def logged_handle_ear(ev):
        from freefall.fastlane.instant_zh import normalize_spoken_commands, match_instant
        from freefall.fastlane.ear import classify_control
        if ev.source in ("local_asr", "ptt"):
            from freefall.fastlane.spoken_repair import collapse_exact_repeat
            ev.text = collapse_exact_repeat(normalize_spoken_commands(ev.text))
        # Bump chat epoch on new speech so previous chat replies never interrupt the user's next words
        if ev.is_final or (_chat_active[0] and len((ev.text or "").strip()) >= 2):
            _chat_epoch[0] += 1
            if _chat_active[0]:
                _chat_active[0] = False
                try:
                    session_cc = hub.by_target.get(ev.target_id) or next((s for s in hub.sessions if not s.closed), None)
                    if session_cc is not None and not session_cc.closed:
                        await session_cc.send_json("say", {"text": " ", "withdrawn": True})
                except Exception:
                    pass
        # Drop ASR stutter/burst hallucinations from ambient speech/media BEFORE they can trigger HUD updates,
        # local drawing, L0 reflex or speculative L1 planner tasks (only clean speech proceeds).
        if ev.source == "local_asr" and ev.text and _looks_like_asr_noise(ev.text):
            if ev.is_final:
                try:
                    log_line({"type": "ignored_asr_stutter_noise", "text": ev.text, "is_final": True})
                except Exception:
                    pass
            return
        if ev.source in ("local_asr", "ptt") and ev.text:
            from freefall.fastlane.spoken_repair import repair_local_spoken_grammar
            ev.text = repair_local_spoken_grammar(ev.text)
        if ev.is_final:
            log_line({"type": "asr_final", "text": ev.text, "source": ev.source, "uid": ev.utterance_id})
        # Avoid 1-char noise partial shells on continuous hands-free mic (L0 retries on every larger partial)
        if ev.source == "local_asr" and not ev.is_final and len((ev.text or "").strip()) < 2:
            return
        if not ev.is_final:
            # Keep partial handling native to coordinator's continuous voice stream (dedup, multi-clause L0,
            # epoch-guarded speculation). Only drop tiny noise blips, bare fragments, and locate-questions
            # (locate is handled in one shot on final by local role match or VLM, never partial L1 speculation!).
            t_part = (ev.text or "").strip()
            from freefall.fastlane.visual_locate import is_locate_question as _is_lq
            if _is_lq(t_part) or re.search(r"(?:标注|框出|圈出|找出)", t_part) and ("在哪" in t_part or t_part.endswith("标注一下")):
                return
            if len(t_part) < 3 and not match_instant(t_part) and not classify_control(t_part):
                return
            if _looks_like_asr_noise(t_part):
                return
        # Fast local Q&A + bare-"输入" continuation buffer (runs BEFORE ambient filtering so follow-up spoken
        # content is NEVER mistaken for ambient chatter!).
        if ev.is_final and ev.text:
            from freefall.fastlane.spoken_repair import is_bare_type_prompt, bare_type_followup_body
            from freefall.fastlane.subtitle import capability_answer, show_subtitle, clear_subtitles
            from freefall.fastlane.ear import classify_control as _cc_ctrl

            session_q = hub.by_target.get(ev.target_id) or next((s for s in hub.sessions if not s.closed), None)
            txt_q = (ev.text or "").strip()

            # (a) In follow-up body window after user said bare "输入": type next utterance literally (L0, zero LLM)
            if time.monotonic() < _bare_type_until[0] and _cc_ctrl(txt_q) not in ("cancel", "pause", "resume"):
                body_q = bare_type_followup_body(txt_q)
                if body_q is not None and session_q is not None:
                    _bare_type_until[0] = 0.0
                    await _cancel_partial_tasks_for_uid(ev.utterance_id, ev.target_id)
                    await clear_subtitles(session_q)
                    log_line({"type": "bare_type_followup_typed", "body_len": len(body_q)})
                    print(f"[光杆输入续接正文已本地输入] {body_q[:40]}...", flush=True)
                    await coord.submit_user_input(
                        session_q, f"输入{body_q}", source="text",
                        utterance_id=f"bare_follow_{int(time.time() * 1000)}", is_final=True,
                    )
                    return
            # (b) Bare "输入" with no body yet -> hold 12s and prompt via subtitle, NEVER launch L1 click storm!
            if is_bare_type_prompt(txt_q) and session_q is not None:
                _bare_type_until[0] = time.monotonic() + 12.0
                await _cancel_partial_tasks_for_uid(ev.utterance_id, ev.target_id)
                await show_subtitle(session_q, "请直接说你想输入的内容，我正在听…", duration_ms=6000)
                log_line({"type": "bare_type_waiting_body", "text": txt_q})
                print(f"[等待输入正文] {txt_q}（12秒内直接说出要输入的话）", flush=True)
                return
            # (c) Instant capability question -> show answer subtitle locally in milliseconds, zero LLM!
            from freefall.fastlane.subtitle import capability_answer as _cap_ans
            ans_q = _cap_ans(txt_q)
            if ans_q is not None and session_q is not None:
                await _cancel_partial_tasks_for_uid(ev.utterance_id, ev.target_id)
                await show_subtitle(session_q, ans_q, duration_ms=10000)
                log_line({"type": "local_caption_answer", "text": txt_q, "reply": ans_q[:120]})
                print(f"[本地字幕回答] {txt_q}", flush=True)
                return

        # Smart locate-and-mark ("帮我标注一下输入框在哪里" / "标注一下孙悟空") -> local role match or VLM visual locate
        if ev.is_final and ev.text:
            from freefall.fastlane.visual_locate import (
                handle_locate_spoken, is_locate_question, find_local_target_matches,
            )
            from freefall.fastlane.instant_zh import match_annotation as _ma_loc

            need_loc = is_locate_question(ev.text)
            ma_l = _ma_loc(ev.text)
            session_l = hub.by_target.get(ev.target_id) or next((s for s in hub.sessions if not s.closed), None)
            tb_l = session_l.views[0].element_store.latest if (session_l and session_l.views) else None
            if not need_loc and ma_l and tb_l is not None:
                # Named mark whose target isn't any UIA control title (e.g. 孙悟空 in an image): use visual locate, never "没有找到唯一目标"
                if not any(find_local_target_matches(tb_l, nm) for nm in ma_l.get("names", [])):
                    need_loc = True
            if need_loc and session_l is not None:
                if await handle_locate_spoken(ev.text, session_l, tb_l, cfg, force_visual=True):
                    await _cancel_partial_tasks_for_uid(ev.utterance_id, ev.target_id)
                    try:
                        if hasattr(coord, "finish_local_voice"):
                            await coord.finish_local_voice(session_l, ev.utterance_id)
                    except Exception:
                        pass
                    log_line({"type": "visual_locate", "text": ev.text})
                    print(f"[智能定位标注完成] {ev.text}", flush=True)
                    return

        # Zero-LLM direct spoken screen drawing / writing / circling (e.g. "画个爱心", "在屏幕上写...") -> instant!
        try:
            from freefall.fastlane.instant_zh import match_annotation

            # Named marks belong to the same task as their partials.
            if ev.is_final and ev.source in ("local_asr", "ptt") and not match_annotation(ev.text):
                from freefall.fastlane.ink_commands import handle_spoken_ink

                session_i = hub.by_target.get(ev.target_id) or next((s for s in hub.sessions if not s.closed), None)
                latest_t = session_i.views[0].element_store.latest if (session_i and session_i.views) else None
                f_wh = (int(latest_t.width), int(latest_t.height)) if latest_t is not None else (1440, 960)
                pt_cur = user32.GetCursorPos
                class _Pt(ctypes.Structure):
                    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
                _cp = _Pt()
                pt_cur(ctypes.byref(_cp))
                cursor_phys = (float(_cp.x), float(_cp.y))
                phys_wh = (int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1)))
                if session_i is not None and await handle_spoken_ink(
                    ev.text, session_i, latest_t, f_wh,
                    cursor_phys=cursor_phys, phys_wh=phys_wh, background_mspaint=True,
                ):
                    await coord.finish_local_voice(session_i, ev.utterance_id)
                    # Cancel any partial-spawned speculative L1 task for this SAME utterance so it never
                    # keeps calling the model or dispatching stale partial guesses after local completion.
                    await _cancel_partial_tasks_for_uid(ev.utterance_id, ev.target_id)
                    print(f"[本地秒画/标注完成] {ev.text}", flush=True)
                    log_line({"type": "local_ink_draw", "text": ev.text})
                    return
        except Exception as e:
            print(f"[local ink draw err] {e}", flush=True)

        # Unified visual brain handles everything else (both desktop actions AND questions about screen/user):
        # no blind text-only chat detour, never silently dropped.
        t0 = time.monotonic()
        uid = ev.utterance_id
        try:
            if ev.is_final:
                print(f"[识别完成] {ev.text}  (来源={ev.source})", flush=True)
                last_part_print.pop(uid, None)
            else:
                ptxt, pt = last_part_print.get(uid, ("", 0.0))
                now = time.monotonic()
                if ev.text != ptxt and (len(ev.text) - len(ptxt) >= 4 or now - pt > 0.6):
                    last_part_print[uid] = (ev.text, now)
                    print(f"  [实时识别…] {ev.text}", flush=True)
        except Exception:
            pass  # Logging must NEVER block or drop voice events
        # The HUD already receives audio levels. Don't serialize the transcript
        # or contend for the websocket send lock ahead of the actual action.
        if ev.is_final:
            from freefall.fastlane.ear import classify_control as _classify_ctrl
            if _classify_ctrl(ev.text or "") in ("watch_off", "ink_clear", "cancel"):
                await _cancel_partial_tasks_for_uid(uid, ev.target_id)
        res = await orig_handle_ear(ev)
        try:
            log_line({"type": "ear_handled", "uid": uid, "is_final": ev.is_final, "handle_ms": round((time.monotonic() - t0) * 1000, 2)})
        except Exception:
            pass
        return res

    coord.handle_ear_event = logged_handle_ear  # type: ignore

    # Log planner turn times for real speed measurement
    import freefall.fastlane.coordinator as _coord_mod
    orig_produce = _coord_mod.produce_planner_into_intake

    async def timed_produce(*args, **kwargs):
        ts0 = time.monotonic()
        st = await orig_produce(*args, **kwargs)
        dt_ms = (time.monotonic() - ts0) * 1000.0
        log_line({"type": "planner_turn", "wall_ms": round(dt_ms, 1), "stats": st})
        tfcls = {k: v.get("tfcl_ms") for k, v in (st.get("lanes") or {}).items() if isinstance(v, dict)}
        print(f"  [规划速度] 本轮总 {round(dt_ms)}ms | 各模型首命令延迟 tfcl_ms={tfcls}", flush=True)
        return st

    _coord_mod.produce_planner_into_intake = timed_produce

    # Announce 5s confirm rings when they appear (never auto-approve!)
    stop_mon = asyncio.Event()
    seen_cids = set()

    async def watch_confirm_rings():
        while not stop_mon.is_set():
            try:
                for cid, e in list(hub.confirm_broker.user_pending.items()):
                    if cid not in seen_cids:
                        seen_cids.add(cid)
                        log_line({"type": "ring_open", "cid": cid, "cmd": e.cmd_line})
                        print(f"\n【5秒圆环确认】动作: {e.cmd_line}\n  鼠标旁小圆圈倒计时中 -> 按 Enter 允许 / Esc 取消（超时自动取消）\n", flush=True)
            except Exception:
                pass
            await asyncio.sleep(0.15)

    mon_task = asyncio.create_task(watch_confirm_rings())
    # Background KV-cache warmup for general sketch prompt (so first user "画..." hits warm prefix cache)
    async def _warm_sketch():
        try:
            from freefall.fastlane.sketch import warm_sketch_cache
            await asyncio.sleep(1.5)
            ms = await warm_sketch_cache(cfg)
            log_line({"type": "sketch_cache_warmed", "warm_ms": ms}, f"[速写缓存预热完成] {ms}ms")
        except Exception:
            pass
    asyncio.create_task(_warm_sketch())

    async def _warm_chat():
        try:
            from freefall.fastlane.chat_reply import warm_chat_cache
            await asyncio.sleep(2.5)
            wm = await warm_chat_cache(cfg)
            log_line({"type": "chat_cache_warmed", "warm_ms": round(wm, 1)})
        except Exception:
            pass
    asyncio.create_task(_warm_chat())
    mic = MicFeeder(lambda: coord.asr, target_id="local", log=lambda s: print(s, flush=True))
    mic.start()

    async def publish_meter():
        # Latest value only. The capture thread never waits on the socket.
        last = 0
        while not stop_mon.is_set():
            await asyncio.sleep(0.03)
            stamp, level = mic.meter
            if time.monotonic() - stamp > 0.10:
                level = 0
            fs = hub.by_target.get("local")
            if (level or last) and fs is not None and not fs.closed:
                try:
                    await fs.send_json("fl.mic.level", {"level": level})
                except ConnectionError:
                    pass
            last = level

    meter_task = asyncio.create_task(publish_meter())

    stop_fut = asyncio.get_running_loop().create_future()

    def _on_sig(*_):
        if not stop_fut.done():
            stop_fut.get_loop().call_soon_threadsafe(stop_fut.set_result, 0)

    try:
        signal.signal(signal.SIGINT, _on_sig)
        signal.signal(signal.SIGBREAK, _on_sig)
    except Exception:
        pass

    try:
        while wl_proc.poll() is None and not stop_fut.done():
            try:
                await asyncio.wait_for(asyncio.shield(stop_fut), timeout=1.0)
                break
            except asyncio.TimeoutError:
                continue
    finally:
        stop_mon.set()
        mon_task.cancel()
        meter_task.cancel()
        await asyncio.gather(meter_task, return_exceptions=True)
        mic.stop()
        try:
            wl_proc.terminate()
        except Exception:
            pass
        try:
            wl_out.close()
        except Exception:
            pass
        try:
            try:
                from freefall.fastlane.chat_reply import close_chat_client
                await close_chat_client()
            except Exception:
                pass
            await coord.stop()
            srv.close()
            await srv.wait_closed()
        except Exception:
            pass
        log_line({"type": "stopped", "mic_frames": mic.frames_captured, "fed_frames": mic.frames_fed, "peak_mean_abs": round(mic.peak_mean_abs, 1)})
    return 0


class _TeeStream:
    def __init__(self, raw, fp):
        self._raw = raw
        self._fp = fp

    def write(self, s):
        try:
            self._raw.write(s)
        except Exception:
            pass
        try:
            self._fp.write(s)
            self._fp.flush()
        except Exception:
            pass

    def flush(self):
        try:
            self._raw.flush()
        except Exception:
            pass


def main() -> int:
    tee_dir = ROOT / "logs"
    tee_dir.mkdir(exist_ok=True)
    fp = open(tee_dir / "voice_console_live.log", "a", encoding="utf-8", buffering=1)
    fp.write(f"\n================ NEW RUN {time.strftime('%Y-%m-%d %H:%M:%S')} ================\n")
    sys.stdout = _TeeStream(sys.stdout, fp)
    sys.stderr = _TeeStream(sys.stderr, fp)
    return asyncio.run(amain())


if __name__ == "__main__":
    sys.exit(main())
