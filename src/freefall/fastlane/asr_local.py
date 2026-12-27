"""Local streaming ASR on CPU with a quantized encoder and full-precision decoder."""
from __future__ import annotations

import array
import asyncio
import contextlib
import hashlib
import json
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .config import FastLaneConfig
from .ear import EarEvent


class ASRModelError(RuntimeError):
    pass


def verify_manifest(manifest_path: str | Path) -> dict:
    """Verify all model file sizes and SHA256 digests listed in manifest before loading."""
    p = Path(manifest_path)
    if not p.exists():
        raise ASRModelError(f"ASR model manifest not found: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    files = data.get("files") or {}
    for name, meta in files.items():
        fp = Path(meta["path"])
        if not fp.exists():
            raise ASRModelError(f"ASR model file missing: {fp}")
        if fp.stat().st_size != int(meta["size"]):
            raise ASRModelError(f"ASR model size mismatch: {name}")
        if not name.endswith((".onnx", ".txt")):
            continue
        h = hashlib.sha256()
        with open(fp, "rb") as f:
            while True:
                b = f.read(1024 * 1024)
                if not b:
                    break
                h.update(b)
        if h.hexdigest() != meta["sha256"]:
            raise ASRModelError(f"ASR model SHA256 mismatch: {name}")
    for k in ("tokens", "encoder", "decoder", "joiner"):
        if not Path(data[k]).exists():
            raise ASRModelError(f"missing {k} in manifest")
    return data


def _streaming_paths(manifest: dict) -> dict[str, str]:
    """Use only the verified bundle. Preserve custom bundles and INT8-only installs."""
    paths = {part: str(manifest[part]) for part in ("encoder", "decoder", "joiner", "tokens")}
    decoder = Path(paths["decoder"])
    # The small INT8 prediction network in this bilingual release frequently
    # repeats Mandarin syllables. The large encoder and joiner stay quantized.
    if decoder.name == "decoder-epoch-99-avg-1.int8.onnx":
        fp32 = decoder.with_name("decoder-epoch-99-avg-1.onnx")
        meta = manifest.get("files", {}).get(fp32.name)
        if meta and Path(meta["path"]).resolve() == fp32.resolve():
            paths["decoder"] = str(fp32)
    return paths


class LocalASR:
    """Streaming recognizer thread consuming PCM16LE 16kHz bytes and emitting EarEvents."""

    def __init__(
        self,
        cfg: FastLaneConfig | None = None,
        on_event: Callable[[EarEvent], Any] | None = None,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
        manifest_path: str | None = None,
        silence_s: float | None = None,
        auto_start_thread: bool = True,
    ) -> None:
        self.cfg = cfg or FastLaneConfig()
        self.on_event = on_event
        self.loop = loop
        self.silence_s = float(silence_s if silence_s is not None else self.cfg.asr_silence_s)
        self.num_threads = int(self.cfg.asr_num_threads)
        self._q: queue.Queue = queue.Queue(maxsize=2048)  # 40s audio buffer: never drop speech under CPU load
        self._stop = threading.Event()
        self._paused_targets: set[str] = set()
        self._lock = threading.Lock()
        self.heard_seq = 0
        self.metrics = {"chunks": 0, "partials": 0, "finals": 0, "compute_s": 0.0, "audio_s": 0.0, "last_ptt_flush_ms": None, "ptt_qdepth_at_end": 0}

        mpath = Path(manifest_path) if manifest_path else self.cfg.resolve_manifest_path()
        self.manifest = verify_manifest(mpath)
        self.paths = _streaming_paths(self.manifest)
        self._init_recognizer()
        self._thread: threading.Thread | None = None
        if auto_start_thread:
            self.start()

    def _init_recognizer(self) -> None:
        import sherpa_onnx  # type: ignore

        self.recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=self.paths["tokens"],
            encoder=self.paths["encoder"],
            decoder=self.paths["decoder"],
            joiner=self.paths["joiner"],
            num_threads=self.num_threads,
            sample_rate=16000,
            feature_dim=80,
            decoding_method="greedy_search",
            enable_endpoint_detection=False,  # own deterministic fast silence + PTT endpointing
            provider="cpu",
        )

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._worker_loop, name="fastlane-asr", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with contextlib.suppress(queue.Full):
            self._q.put_nowait(None)
        if self._thread is not None:
            self._thread.join(timeout=5.0)

    def pause_target(self, target_id: str, paused: bool = True) -> None:
        with self._lock:
            if paused:
                self._paused_targets.add(target_id)
            else:
                self._paused_targets.discard(target_id)

    def feed_pcm16(self, target_id: str, pcm: bytes, view_key: int = 0) -> None:
        """Non-blocking from asyncio loop; bounded queue drops oldest under backlog."""
        with self._lock:
            if target_id in self._paused_targets or self._stop.is_set():
                return
        item = ("pcm", target_id, pcm)
        try:
            self._q.put_nowait(item)
        except queue.Full:
            with contextlib.suppress(queue.Empty):
                self._q.get_nowait()
            with contextlib.suppress(queue.Full):
                self._q.put_nowait(item)

    def begin_ptt(self, target_id: str, utterance_id: str = "") -> None:
        with contextlib.suppress(queue.Full):
            self._q.put_nowait(("ptt_start", target_id, utterance_id))

    def flush_ptt(self, target_id: str, utterance_hint: str = "") -> None:
        with contextlib.suppress(queue.Full):
            self._q.put_nowait(("ptt_end", target_id, utterance_hint))

    # ------------------------------------------------------------------ worker thread
    def _emit(self, ev: EarEvent) -> None:
        self.heard_seq += 1
        ev.heard_seq = self.heard_seq
        cb = self.on_event
        if cb is None:
            return
        if self.loop is not None and self.loop.is_running():
            self.loop.call_soon_threadsafe(cb, ev)
        else:
            res = cb(ev)
            if asyncio.iscoroutine(res):
                try:
                    asyncio.run(res)
                except RuntimeError:
                    pass

    def _worker_loop(self) -> None:
        streams: dict[str, dict[str, Any]] = {}
        utt_counter = 0

        def new_state(tid: str, is_ptt: bool = False, utt_hint: str = "") -> dict:
            nonlocal utt_counter
            utt_counter += 1
            return {
                "stream": self.recognizer.create_stream(),
                "utterance_id": utt_hint or (f"ptt_{int(time.time())}_{utt_counter}" if is_ptt else f"u_{int(time.time() * 1000)}_{utt_counter}"),
                "text": "",
                "last_change_t": time.monotonic(),
                "last_emit_t": 0.0,
                "last_sent_text": "",
                "silence_run_s": 0.0,
                "active_speech_s": 0.0,
                "speech_level": 0.0,
                "started": False,
                "is_ptt": is_ptt,
                "target_id": tid,
            }

        def _decode(st: dict) -> str:
            t_c0 = time.monotonic()
            while self.recognizer.is_ready(st["stream"]):
                self.recognizer.decode_stream(st["stream"])
            res = self.recognizer.get_result(st["stream"])
            self.metrics["compute_s"] += time.monotonic() - t_c0
            return (res if isinstance(res, str) else getattr(res, "text", "")).strip()

        def finalize(st: dict, force: bool = False) -> None:
            st["stream"].input_finished()
            txt = _decode(st) or st["text"]
            self.metrics["audio_s"] += st["active_speech_s"] + st["silence_run_s"]
            if txt and (st["active_speech_s"] >= 0.12 or force):  # keep short spoken tails! Never silently drop recognized words
                self.metrics["finals"] += 1
                self._emit(EarEvent(
                    source="ptt" if st["is_ptt"] else "local_asr",
                    text=txt,
                    target_id=st["target_id"],
                    utterance_id=st["utterance_id"],
                    is_final=True,
                    heard_seq=0,
                    force_addressed=bool(st["is_ptt"]),
                ))

        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.1)
            except queue.Empty:
                continue
            if item is None:
                break
            kind = item[0]
            tid = item[1]

            if kind == "ptt_start":
                prev = streams.get(tid)
                # Preserve an ongoing non-PTT utterance partial if any (it gets replaced by PTT intent in coordinator)
                st = new_state(tid, is_ptt=True, utt_hint=item[2])
                streams[tid] = st
                continue

            if kind == "ptt_end":
                t_deq = time.monotonic()
                qdepth = self._q.qsize()
                st = streams.pop(tid, None)
                if st is not None and st["is_ptt"]:
                    finalize(st, force=True)
                    self.metrics["last_ptt_flush_ms"] = (time.monotonic() - t_deq) * 1000.0
                    self.metrics["ptt_qdepth_at_end"] = qdepth
                streams[tid] = new_state(tid, is_ptt=False)
                continue

            pcm = item[2]
            st = streams.get(tid)
            if st is None:
                st = new_state(tid)
                streams[tid] = st

            samples = array.array("h")
            samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
            n = len(samples)
            if n == 0:
                continue
            dur = n / 16000.0
            mean_abs = sum(abs(x) for x in samples) / n
            # Noise-floor-relative silence gate: speech fricatives/soft tails sit around mean_abs 60-150 while room
            # tone sits <30, so threshold ~52 keeps soft consonants & quiet tails as speech and never eats word tails.
            is_silence = mean_abs < 52.0

            floats = [x / 32768.0 for x in samples]
            st["stream"].accept_waveform(16000, floats)
            txt = _decode(st)
            self.metrics["chunks"] += 1

            if not is_silence:
                st["active_speech_s"] += dur
                st["silence_run_s"] = 0.0
                st["started"] = True
            else:
                st["silence_run_s"] += dur

            now = time.monotonic()
            changed = txt != st["text"]
            if changed:
                st["text"] = txt
                st["last_change_t"] = now

            if txt and changed:
                st["last_emit_t"] = now
                self.metrics["partials"] += 1
                prev_sent = st.get("last_sent_text", "")
                delta = txt[len(prev_sent):] if txt.startswith(prev_sent) else ""
                st["last_sent_text"] = txt
                self._emit(EarEvent(
                    source="ptt" if st["is_ptt"] else "local_asr",
                    text=txt,
                    target_id=st["target_id"],
                    delta=delta,
                    utterance_id=st["utterance_id"],
                    is_final=False,
                    heard_seq=0,
                    force_addressed=bool(st["is_ptt"]),
                    last_change_t=st["last_change_t"],
                ))

            # PTT streams finalize on explicit ptt_end only (user controls boundary)
            if not st["is_ptt"]:
                if st["started"] and txt and st["silence_run_s"] >= self.silence_s:
                    finalize(st, force=False)
                    streams[tid] = new_state(tid)
                elif st["silence_run_s"] > 2.5 and not txt:
                    streams[tid] = new_state(tid)
