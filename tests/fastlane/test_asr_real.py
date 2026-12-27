# -*- coding: utf-8 -*-
"""Real INT8 sherpa-onnx ASR on SAPI-generated Chinese waveforms (real-time 40ms pacing)."""
import asyncio
import copy
import json
import time
from pathlib import Path

import pytest

from freefall.fastlane.asr_local import ASRModelError, LocalASR, verify_manifest
from freefall.fastlane.config import FastLaneConfig

from voice_util import synthesize_pcm16_16k


def test_mixed_precision_requires_matching_manifest_entry(tmp_path):
    from freefall.fastlane.asr_local import _streaming_paths

    decoder = tmp_path / "decoder-epoch-99-avg-1.int8.onnx"
    fp32 = tmp_path / "decoder-epoch-99-avg-1.onnx"
    manifest = dict(decoder=str(decoder), encoder="encoder.int8", joiner="joiner.int8", tokens="tokens")
    assert _streaming_paths(manifest) == manifest
    manifest["files"] = {fp32.name: {"path": str(tmp_path / "another" / fp32.name)}}
    assert _streaming_paths(manifest)["decoder"] == str(decoder)
    manifest["files"][fp32.name]["path"] = str(fp32)
    paths = _streaming_paths(manifest)
    assert paths["decoder"] == str(fp32)
    assert paths["encoder"] == manifest["encoder"] and paths["joiner"] == manifest["joiner"]


def test_manifest_sha256_verification_and_tamper_detection(tmp_path):
    cfg = FastLaneConfig()
    manifest_path = cfg.resolve_manifest_path()
    data = verify_manifest(manifest_path)  # must succeed on downloaded model
    assert Path(data["dir"]).exists()

    # Tamper with a copy of manifest (fake sha256) -> must refuse to load
    bad = copy.deepcopy(data)
    some_onnx = next(k for k in bad["files"] if k.endswith(".onnx"))
    bad["files"][some_onnx]["sha256"] = "0" * 64
    bad_path = tmp_path / "bad_manifest.json"
    bad_path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ASRModelError):
        verify_manifest(bad_path)


def test_real_streaming_asr_partial_final_and_ptt():
    async def run():
        events = []
        loop = asyncio.get_running_loop()

        def cb(ev):
            events.append(ev)

        t0_init = time.monotonic()
        asr = LocalASR(FastLaneConfig(asr_num_threads=2, asr_silence_s=0.38), cb, loop=loop)
        init_s = time.monotonic() - t0_init
        try:
            cases = [
                ("打开记事本", ["记事本"]),
                ("帮我在记事本输入北京明天的天气", ["北京"]),
            ]
            all_finals = []
            for idx, (sentence, expect_keywords) in enumerate(cases):
                pcm = synthesize_pcm16_16k(sentence, Path(".cache") / "voice_cases")
                # 40ms chunks = 640 samples * 2 bytes = 1280 bytes
                chunk_bytes = 1280
                start_t = time.monotonic()
                first_partial_offset_s = None
                # Feed real-time paced audio
                n_chunks = len(pcm) // chunk_bytes
                for i in range(n_chunks):
                    chunk = pcm[i * chunk_bytes : (i + 1) * chunk_bytes]
                    asr.feed_pcm16("local", chunk)
                    # Check if partial arrived while still speaking (stream check via poll of events)
                    if first_partial_offset_s is None:
                        for ev in events:
                            if not ev.is_final and ev.source == "local_asr":
                                first_partial_offset_s = (time.monotonic() - start_t) - (i * 0.04)
                    target_elapsed = (i + 1) * 0.04
                    now_elapsed = time.monotonic() - start_t
                    if target_elapsed > now_elapsed:
                        await asyncio.sleep(target_elapsed - now_elapsed)
                # Append trailing silence 1.0s (25 chunks) so natural endpoint triggers
                silence = b"\x00\x00" * 640
                for i in range(25):
                    asr.feed_pcm16("local", silence)
                    await asyncio.sleep(0.04)
                await asyncio.sleep(0.2)

                case_finals = [ev for ev in events if ev.is_final and ev.source == "local_asr"]
                assert case_finals, f"no final ASR result for sentence {idx}: {sentence}; partials={[e.text for e in events]}"
                latest = case_finals[-1]
                print(f"\n[ASR REAL] sentence={sentence!r} -> final={latest.text!r} | partials={sum(1 for e in events if not e.is_final and e.source=='local_asr')}")
                assert any(kw in latest.text for kw in expect_keywords), f"expected {expect_keywords} in {latest.text!r}"
                all_finals.append(latest.text)
                events.clear()

            # PTT flush test: start PTT, stream speech, immediately send flush_ptt WITHOUT trailing silence -> fast final
            pcm_ptt = synthesize_pcm16_16k("打开计算器", Path(".cache") / "voice_cases")
            asr.begin_ptt("local", "ptt_real_1")
            await asyncio.sleep(0.05)
            for i in range(len(pcm_ptt) // 1280):
                asr.feed_pcm16("local", pcm_ptt[i * 1280 : (i + 1) * 1280])
                await asyncio.sleep(0.04)
            t_flush = time.monotonic()
            asr.flush_ptt("local", "ptt_real_1")
            # Wait for final with source="ptt"
            deadline = time.monotonic() + 3.0
            ptt_final = None
            while time.monotonic() < deadline:
                pt = [e for e in events if e.is_final and e.source == "ptt"]
                if pt:
                    ptt_final = pt[-1]
                    break
                await asyncio.sleep(0.03)
            flush_delay = time.monotonic() - t_flush
            assert ptt_final is not None, f"no PTT final produced: {[e.text for e in events]}"
            assert ptt_final.force_addressed is True
            print(f"[ASR PTT] text={ptt_final.text!r} flush->final={flush_delay*1000:.1f}ms")
            assert flush_delay < 1.5  # PTT flush must not wait for natural silence timer
            print(f"[ASR METRICS] init={init_s:.2f}s metrics={asr.metrics} compute/audio ratio={asr.metrics['compute_s']/max(1e-6, asr.metrics['audio_s']):.3f}")
        finally:
            asr.stop()

    asyncio.run(run())
