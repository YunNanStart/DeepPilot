# -*- coding: utf-8 -*-
"""Offline Chinese speech synthesis helper for real-audio ASR tests (SAPI, Windows only).

Generates real acoustic waveforms (never injects text directly into ASR), then
converts to 16 kHz mono PCM16LE using pure stdlib (no audioop).
"""
from __future__ import annotations

import struct
import wave
from pathlib import Path


def _linear_resample(samples: list[int], src_rate: int, dst_rate: int) -> list[int]:
    if src_rate == dst_rate or not samples:
        return samples
    out_len = max(1, int(len(samples) * dst_rate / src_rate))
    ratio = src_rate / dst_rate
    out = []
    last = len(samples) - 1
    for i in range(out_len):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        a = samples[min(idx, last)]
        b = samples[min(idx + 1, last)]
        out.append(int(round(a + (b - a) * frac)))
    return out


def synthesize_pcm16_16k(text: str, out_dir: str | Path, rate_of_speech: int = 0) -> bytes:
    """Synthesize `text` with Chinese SAPI voice, return 16kHz mono PCM16LE bytes."""
    import tempfile
    import win32com.client  # type: ignore

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    wav_path = out_dir / (f"tts_{abs(hash(text)) & 0xffffffff:x}_{rate_of_speech}.wav")

    speaker = win32com.client.Dispatch("SAPI.SpVoice")
    # Pick a Chinese voice if present
    for v in speaker.GetVoices():
        desc = v.GetDescription()
        if "Chinese" in desc or "Huihui" in desc or "Xiaoxiao" in desc or "Yunxi" in desc:
            speaker.Voice = v
            break
    speaker.Rate = rate_of_speech

    fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
    # SAFT16kHz16BitMono == 14 (8k=4..7, 11k=8..11, 12k? verified below by header check)
    try:
        fmt.Type = 14
        stream = win32com.client.Dispatch("SAPI.SpFileStream")
        stream.Format = fmt
        stream.Open(str(wav_path), 3, False)  # SSFMCreateForWrite = 3
        speaker.AudioOutputStream = stream
        speaker.Speak(text)
        stream.Close()
        speaker.AudioOutputStream = None
    except Exception:
        stream = win32com.client.Dispatch("SAPI.SpFileStream")
        stream.Open(str(wav_path), 3, False)
        speaker.AudioOutputStream = stream
        speaker.Speak(text)
        stream.Close()
        speaker.AudioOutputStream = None

    with wave.open(str(wav_path), "rb") as w:
        ch = w.getnchannels()
        sw = w.getsampwidth()
        sr = w.getframerate()
        n = w.getnframes()
        raw = w.readframes(n)
    if sw != 2:
        raise RuntimeError(f"unexpected SAPI sample width {sw}")
    count = len(raw) // 2
    vals = list(struct.unpack(f"<{count}h", raw[: count * 2]))
    if ch == 2:
        vals = [(vals[i] + vals[i + 1]) // 2 for i in range(0, len(vals) - 1, 2)]
    elif ch != 1:
        raise RuntimeError(f"unexpected SAPI channels {ch}")
    out_vals = _linear_resample(vals, sr, 16000)
    return struct.pack(f"<{len(out_vals)}h", *out_vals)
