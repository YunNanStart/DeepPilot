"""OpenAI-compatible HTTP SSE line planner (race / hedge / single) for local-relay Flash models."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import time
from typing import Any

import httpx

from freefall.commands import Command
from freefall.elements import ElementTable

from .budget import BudgetLedger
from .config import FastLaneConfig
from .line_rules import LineStream
from .prompts import SYSTEM_PROMPT_LINE
from .route import route

logger = logging.getLogger("freefall.fastlane.planner_http")


def _encode_jpeg_b64(jpeg: bytes, max_edge: int = 1024, quality: int = 70) -> str:
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(jpeg)).convert("RGB")
        w, h = im.size
        scale = min(1.0, max_edge / max(w, h, 1))
        if scale < 1.0:
            im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality, optimize=False)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return base64.b64encode(jpeg).decode("ascii")


class LinePlanner:
    def __init__(self, cfg: FastLaneConfig, budget: BudgetLedger | None = None, http_client: httpx.AsyncClient | None = None) -> None:
        self.cfg = cfg
        self.base_url = cfg.planner_base_url.rstrip("/")
        self.budget = budget or BudgetLedger(cfg)
        if http_client is not None:
            self.client = http_client
            self._owns_client = False
            self._auth_headers = {}
        else:
            self.client = httpx.AsyncClient(
                timeout=httpx.Timeout(cfg.planner_request_timeout_s, connect=3.0),
                limits=httpx.Limits(max_connections=16, max_keepalive_connections=8, keepalive_expiry=120.0),
                trust_env=False,  # never route loopback 127.0.0.1 through system proxy
            )
            self._auth_headers = {}  # resolved lazily so L0-only runs need no model key
            self._owns_client = True
        self.last_turn_stats: dict[str, Any] = {}
        self._keepalive_task: asyncio.Task | None = None
        self._closed = False

    async def aclose(self) -> None:
        self._closed = True
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await self._keepalive_task
            self._keepalive_task = None
        if self._owns_client:
            await self.client.aclose()

    def start_keepalive(self) -> None:
        if self._keepalive_task is None or self._keepalive_task.done():
            self._keepalive_task = asyncio.create_task(self._keepalive_loop())

    async def _keepalive_loop(self) -> None:
        url = f"{self.base_url}/models"
        while not self._closed:
            with contextlib.suppress(Exception):
                await self.client.get(url, headers=getattr(self, "_auth_headers", None), timeout=2.5)
            await asyncio.sleep(self.cfg.planner_keepalive_s)

    # ------------------------------------------------------------------ prompt construction
    def build_messages(
        self,
        task: Any,
        basis_frame: Any,
        basis_table: ElementTable | None,
        extra_images: list[Any] | None = None,
        extra_instruction: str = "",
    ) -> list[dict]:
        el_proc_meta: dict = {}
        try:
            vs_meta = task.session.views.get(task.view_key)
            t_meta = vs_meta.table_meta.get(basis_table.table, {}) if (vs_meta is not None and basis_table is not None) else {}
            el_proc_meta = t_meta.get("el_proc", {}) or {}
        except Exception:
            el_proc_meta = {}

        if basis_table is not None and len(basis_table) > 0:
            raw_lines = basis_table.lines(space="pixels", limit=64)
            ns_list = list(basis_table.elements.keys())[:64]
            formatted_lines = []
            for n_el, ln in zip(ns_list, raw_lines):
                pid_v = el_proc_meta.get(str(n_el))
                formatted_lines.append(f"{ln} [pid={pid_v}]" if pid_v is not None else ln)
            el_text = "\n".join(formatted_lines)
        else:
            el_text = "（当前元素表为空或不可用，请使用 click X Y 像素坐标操作）"

        base_ceiling = getattr(task.session, "mode_ceiling", "dry-run")
        order = {"guide": 0, "dry-run": 1, "background": 2, "drive": 3}
        override = getattr(task, "ceiling_override", None)
        mode_label = base_ceiling
        if override in order and order[override] < order.get(base_ceiling, 1):
            mode_label = override
        lines = [
            f"当前任务目标：{(task.planning_text() if hasattr(task, 'planning_text') else task.effective_text())}",
            f"目标视图 view_key={task.view_key}；客户端权限上限 mode={mode_label}。",
            f"所附主截图尺寸为 {basis_frame.width}x{basis_frame.height} 像素（左上角 0,0）；元素表中心坐标与 click/double/scroll 的 X Y 均使用这张截图的原始像素坐标。",
            "当前元素表（格式 #编号 角色 \"名称\" @中心X,中心Y [pid=所属进程]：坐标为所附 JPEG 像素；不同窗口若有同名控件，请按用户指定窗口的 pid 或 @X,Y 位置选择对应编号）：",
            el_text,
        ]
        recs = task.recent_summaries(8)
        # Cross-task continuity memory: pull recent completed sibling tasks on same session so follow-up turns know what just happened
        prior_lines: list[str] = []
        try:
            coord_ref = getattr(task.session, "coordinator", None)
            now_m = time.monotonic()
            if coord_ref is not None and hasattr(coord_ref, "tasks"):
                prevs = [
                    t for t in coord_ref.tasks.values()
                    if t.task_id != task.task_id and getattr(t, "target_id", None) == task.target_id
                    and not t.cancelled and t.state == "done" and (now_m - t.created_t) < 180.0
                    and (t.commit_log or t.user_text)
                ]
                prevs.sort(key=lambda x: x.created_t, reverse=True)
                for pt in prevs[:2]:
                    rs = pt.recent_summaries(5) if hasattr(pt, "recent_summaries") else []
                    body_txt = "；".join(rs) if rs else (pt.progress_text or "已完成")[:80]
                    prior_lines.append(f"- 刚完成的连续前序「{pt.user_text[:40]}」结果：{body_txt[:260]}")
        except Exception:
            prior_lines = []
        if prior_lines:
            lines.append("刚完成的连续前序任务上下文（供衔接当前指令，已完成的步骤不要重复执行）：")
            lines.extend(prior_lines)
        lines.append("当前任务最近已执行回执（这些是真实结果，已完成步骤不要无故重复）：")
        lines.extend(recs if recs else ["（暂无执行记录）"])
        if task.last_feedback:
            lines.append("上轮反馈/失败原因（请据此调整方法）：")
            for fb in task.last_feedback[-4:]:
                lines.append(f"- {fb[:200]}")
        if task.notes:
            lines.append("备注要点：" + "；".join(str(n)[:100] for n in task.notes[-6:]))
        if extra_instruction:
            lines.append(extra_instruction)
        lines.append("请根据最新截图和上述信息输出下一批动作行（或 done/say）。")
        ctx_text = "\n".join(lines)

        content: list[dict] = [{"type": "text", "text": ctx_text}]
        # Primary frame sent UNRESIZED so its pixel dimensions equal frame.width x frame.height,
        # element-table pixel coordinates AND the client's click Mapping.frame (one coordinate space).
        frame_b64 = base64.b64encode(basis_frame.jpeg).decode("ascii")
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{frame_b64}"},
        })
        imgs = list(extra_images or [])[-2:]
        for im in imgs:
            content.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{_encode_jpeg_b64(im.jpeg, max_edge=640, quality=72)}"},
            })
        return [
            {"role": "system", "content": SYSTEM_PROMPT_LINE},  # byte-stable cache prefix
            {"role": "user", "content": content},
        ]

    # ------------------------------------------------------------------ one lane SSE reader
    async def _run_lane(
        self,
        *,
        lane_id: str,
        model: str,
        effort: str,
        messages: list[dict],
        width: int,
        height: int,
        elements: Any,
        task_id: int,
        turn_cancel: asyncio.Event,
        task_cancel: asyncio.Event,
        lane_state: dict[str, Any],
        out_queue: asyncio.Queue,
        is_speculative: bool,
        max_type_chunk: int,
    ) -> None:
        url = f"{self.base_url}/chat/completions"
        headers = dict(getattr(self, "_auth_headers", {}))
        if not headers.get("Authorization") and self._owns_client:
            key = self.cfg.model_api_key()
            headers["Authorization"] = f"Bearer {key}"
        headers["Accept"] = "text/event-stream"
        payload_base = {
            "model": model,
            "messages": messages,
            "max_tokens": self.cfg.planner_max_tokens,
            "temperature": self.cfg.planner_temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
            "reasoning_effort": effort,
        }
        ls = LineStream(width=width, height=height, elements=elements, max_type_chunk=max_type_chunk)
        t0 = time.monotonic()
        lane_state["t0"] = t0
        logger.info(
            "PLANNER_HTTP_START task_id=%s lane=%s model=%s effort=%s spec=%s",
            task_id, lane_state.get("lane_id", "?"), model, effort, is_speculative,
        )
        lane_state["task"] = asyncio.current_task()
        emitted_any = False
        usage_recorded = False
        finished = False
        max_attempts = 4  # initial + up to 3 retries on 429/5xx (only before any command emitted)

        def _record_usage_once() -> None:
            nonlocal usage_recorded
            if usage_recorded:
                return
            usage_recorded = True
            u = lane_state.get("usage") or {}
            credit = u.get("credit") if isinstance(u, dict) else None
            with contextlib.suppress(Exception):
                self.budget.record_usage(task_id, credit, is_speculative=is_speculative)

        try:
            for attempt in range(max_attempts):
                if turn_cancel.is_set() or task_cancel.is_set() or lane_state.get("fenced"):
                    return
                got_slot = await self.budget.acquire_slot(timeout=5.0)
                if not got_slot:
                    lane_state["error"] = "budget_slot_timeout"
                    return
                try:
                    async with self.client.stream("POST", url, json=payload_base, headers=headers) as resp:
                        lane_state["response"] = resp
                        if resp.status_code != 200:
                            body_err = await resp.aread()
                            lane_state["status_code"] = resp.status_code
                            lane_state["err_detail"] = body_err.decode("utf-8", errors="replace")[:200]
                            if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1 and not emitted_any:
                                backoff_s = (2**attempt) * (1.0 + 0.15 * (attempt % 2))
                                slept = 0.0
                                while slept < backoff_s:
                                    if turn_cancel.is_set() or task_cancel.is_set() or lane_state.get("fenced"):
                                        return
                                    step = min(0.1, backoff_s - slept)
                                    await asyncio.sleep(step)
                                    slept += step
                                continue
                            lane_state["error"] = f"http_{resp.status_code}"
                            return

                        clean_end = False
                        abort_lane = False
                        async for raw_line in resp.aiter_lines():
                            if turn_cancel.is_set() or task_cancel.is_set() or lane_state.get("fenced"):
                                abort_lane = True
                                break
                            s = raw_line.strip()
                            if not s or s.startswith(":") or not s.startswith("data:"):
                                continue
                            data_s = s[5:].strip()
                            if data_s == "[DONE]":
                                clean_end = True
                                break
                            try:
                                ev = json.loads(data_s)
                            except Exception:
                                continue
                            if isinstance(ev.get("usage"), dict):
                                lane_state["usage"] = ev["usage"]
                            if ev.get("error"):
                                lane_state["error"] = "sse_error_event"
                                abort_lane = True
                                break
                            for ch in ev.get("choices") or []:
                                d = ch.get("delta") or {}
                                content = d.get("content")
                                if isinstance(content, str) and content:
                                    lane_state["raw_head"] = ((lane_state.get("raw_head") or "") + content)[:400]
                                    if lane_state.get("ttft_ms") is None:
                                        lane_state["ttft_ms"] = (time.monotonic() - t0) * 1000.0
                                    parsed = ls.feed(content)
                                    for p in parsed:
                                        if isinstance(p, Command):
                                            emitted_any = True
                                            lane_state["cmd_count"] = lane_state.get("cmd_count", 0) + 1
                                            if lane_state.get("tfcl_ms") is None:
                                                lane_state["tfcl_ms"] = (time.monotonic() - t0) * 1000.0
                                            out_queue.put_nowait((lane_id, "item", p))
                                        else:
                                            # Rejected line -> hand reason to coordinator and end this lane's stream
                                            out_queue.put_nowait((lane_id, "reject", str(getattr(p, "reason", "rejected"))))
                                            lane_state["error"] = "rejected_line"
                                            abort_lane = True
                                            break
                                    if abort_lane or ls.off_format or ls.rejected_terminal:
                                        if ls.off_format and lane_state.get("error") is None:
                                            lane_state["error"] = "off_format_prose"
                                            out_queue.put_nowait((lane_id, "reject", "off_format_prose"))
                                        abort_lane = True
                                        break
                            if abort_lane:
                                break

                        if abort_lane:
                            _record_usage_once()
                            return
                        # Clean completion ([DONE] or clean EOF): flush last line without newline if complete
                        tail = ls.finish(completed_cleanly=True)
                        for p in tail:
                            if isinstance(p, Command):
                                lane_state["cmd_count"] = lane_state.get("cmd_count", 0) + 1
                                if lane_state.get("tfcl_ms") is None:
                                    lane_state["tfcl_ms"] = (time.monotonic() - t0) * 1000.0
                                out_queue.put_nowait((lane_id, "item", p))
                            else:
                                out_queue.put_nowait((lane_id, "reject", str(getattr(p, "reason", "rejected"))))
                        lane_state["clean_done"] = True
                        _record_usage_once()
                        finished = True
                        return
                except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPError) as exc:
                    _record_usage_once()
                    if turn_cancel.is_set() or task_cancel.is_set() or lane_state.get("fenced"):
                        return
                    if attempt < max_attempts - 1 and not emitted_any:
                        slept = 0.0
                        backoff_s = (2**attempt) * 1.0
                        while slept < backoff_s:
                            if turn_cancel.is_set() or task_cancel.is_set() or lane_state.get("fenced"):
                                return
                            step = min(0.1, backoff_s - slept)
                            await asyncio.sleep(step)
                            slept += step
                        continue
                    lane_state["error"] = f"transport_{type(exc).__name__}"
                    return
                finally:
                    lane_state["response"] = None
                    self.budget.release_slot()
        except asyncio.CancelledError:
            raise
        finally:
            if not usage_recorded:
                _record_usage_once()
            # Always emit exactly one end marker per lane
            if not lane_state.get("end_sent"):
                lane_state["end_sent"] = True
                with contextlib.suppress(Exception):
                    out_queue.put_nowait((lane_id, "end", lane_state.get("error")))
                lane_state["end_sent"] = True


class _LaneProducerRunner:
    """Internal container per plan stream."""

    def __init__(self) -> None:
        pass


async def produce_planner_into_intake(
    planner: LinePlanner,
    intake: Any,
    *,
    task: Any,
    basis_frame: Any,
    basis_table: Any,
    extra_images: list[Any] | None = None,
    extra_instruction: str = "",
    is_speculative: bool = False,
) -> dict[str, Any]:
    """Async producer driving `intake.enqueue_command` for race/hedge/single lane strategies.

    Must run concurrently with `run_step_batch` consumer. Always calls `intake.finish()` at exit.
    """
    cfg = planner.cfg
    turn_cancel = asyncio.Event()
    task_cancel = task.cancel_event
    loop = asyncio.get_running_loop()

    messages = planner.build_messages(task, basis_frame, basis_table, extra_images, extra_instruction)
    out_queue: asyncio.Queue = asyncio.Queue(maxsize=256)
    lanes: dict[str, dict[str, Any]] = {}
    lane_tasks: dict[str, asyncio.Task] = {}
    launched_order: list[str] = []
    fence_ids = ("A", "B")

    def _fence_lane(lid: str) -> None:
        st = lanes.get(lid)
        if st is None:
            return
        st["fenced"] = True
        t = lane_tasks.get(lid)
        if t is not None and not t.done():
            t.cancel()
        resp = st.get("response")
        if resp is not None:
            # Close underlying HTTP response immediately in addition to task cancellation
            with contextlib.suppress(Exception):
                loop.create_task(resp.aclose())

    def _abort_turn() -> None:
        turn_cancel.set()
        for lid in fence_ids:
            _fence_lane(lid)

    task.active_aborts.add(_abort_turn)
    start_t = time.monotonic()
    winner_lane: str | None = None
    stop_streaming = False

    async def _start_lane(lid: str, model: str, effort: str) -> None:
        st: dict[str, Any] = {"lane_id": lid, "model": model, "effort": effort, "cmd_count": 0, "t0": time.monotonic(), "fenced": False}
        lanes[lid] = st
        launched_order.append(lid)
        vt = intake.basis_table
        w = int(basis_frame.width)
        h = int(basis_frame.height)
        t = asyncio.create_task(
            planner._run_lane(
                lane_id=lid,
                model=model,
                effort=effort,
                messages=messages,
                width=w,
                height=h,
                elements=vt,
                task_id=task.task_id,
                turn_cancel=turn_cancel,
                task_cancel=task_cancel,
                lane_state=st,
                out_queue=out_queue,
                is_speculative=is_speculative,
                max_type_chunk=cfg.max_type_chunk,
            )
        )
        lane_tasks[lid] = t

    def _candidate_ok(cmd: Command) -> bool:
        r = route(
            cmd,
            intake.basis_table,
            intake.view_state.table_meta,
            intake.mode_ceiling,
            target_id=task.target_id,
            view_pid=intake.view_state.default_pid,
            view_pid_start=intake.view_state.default_pid_start,
        )
        return not r.blocked

    strategy = cfg.planner_strategy
    try:
        await _start_lane("A", cfg.planner_model_primary, cfg.planner_effort_primary)
        hedge_task: asyncio.Task | None = None
        if strategy == "race":
            await _start_lane("B", cfg.planner_model_secondary, cfg.planner_effort_secondary)
        elif strategy == "hedge":
            async def _hedge_timer():
                deadline = time.monotonic() + cfg.planner_hedge_after_ms / 1000.0
                while time.monotonic() < deadline:
                    if turn_cancel.is_set() or winner_lane is not None or "B" in lanes:
                        return
                    await asyncio.sleep(min(0.05, max(0.005, deadline - time.monotonic())))
                if not turn_cancel.is_set() and winner_lane is None and "B" not in lanes and not intake.closed:
                    await _start_lane("B", cfg.planner_model_secondary, cfg.planner_effort_secondary)

            hedge_task = asyncio.create_task(_hedge_timer())

        ended_lanes: set[str] = set()

        while not stop_streaming:
            if turn_cancel.is_set() or task_cancel.is_set() or task.plan_round_id != intake.plan_round_id:
                stop_streaming = True
                break

            tmo = cfg.planner_first_line_timeout_s if winner_lane is None else cfg.planner_request_timeout_s
            get_task = asyncio.create_task(out_queue.get())
            cancel_wait = asyncio.create_task(turn_cancel.wait())
            task_cancel_wait = asyncio.create_task(task_cancel.wait())
            try:
                done, _ = await asyncio.wait({get_task, cancel_wait, task_cancel_wait}, timeout=tmo, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for w in (cancel_wait, task_cancel_wait):
                    if not w.done():
                        w.cancel()

            if cancel_wait.done() or task_cancel_wait.done():
                if not get_task.done():
                    get_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await get_task
                stop_streaming = True
                break

            if not get_task.done():
                get_task.cancel()
                for lid, st in lanes.items():
                    if lid not in ended_lanes and not st.get("end_sent"):
                        st["error"] = st.get("error") or "first_line_timeout"
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await get_task
                # Timeout waiting on stream
                if winner_lane is None:
                    if hedge_task is not None and not hedge_task.done():
                        hedge_task.cancel()
                    task.last_feedback.append(f"规划模型在 {cfg.planner_first_line_timeout_s}s 内未给出有效动作行")
                stop_streaming = True
                break

            lane_id, kind, payload = get_task.result()

            if winner_lane is not None and lane_id != winner_lane:
                # Already fenced lane messages are ignored with zero execution
                continue

            if kind == "item":
                cmd: Command = payload
                if winner_lane is None:
                    if _candidate_ok(cmd):
                        winner_lane = lane_id
                        for other_lid in list(lanes.keys()):
                            if other_lid != winner_lane:
                                _fence_lane(other_lid)
                        if hedge_task is not None and not hedge_task.done():
                            hedge_task.cancel()
                        status = await intake.enqueue_command(cmd, from_model=True)
                        if status == "rejected":
                            stop_streaming = True
                            break
                else:
                    status = await intake.enqueue_command(cmd, from_model=True)
                    if status == "rejected":
                        stop_streaming = True
                        break
            elif kind == "reject":
                if winner_lane == lane_id:
                    # Winner stream produced a bad line after valid steps: stop remaining blind steps
                    task.last_feedback.append(f"模型后续行未执行（格式/长度校验拒绝）：{str(payload)[:120]}")
                    stop_streaming = True
                    break
                if winner_lane is None:
                    # Lane A rejected before producing anything: do not crown it; give other lane chance
                    st = lanes.get(lane_id)
                    if st is not None and st.get("cmd_count", 0) == 0:
                        _fence_lane(lane_id)
                        ended_lanes.add(lane_id)
                        if strategy != "race" and "B" not in lanes and strategy == "single":
                            stop_streaming = True
                            break
                        if strategy == "hedge" and "B" not in lanes:
                            with contextlib.suppress(Exception):
                                await _start_lane("B", cfg.planner_model_secondary, cfg.planner_effort_secondary)
                        active_left = [k for k in lanes if k not in ended_lanes and lanes[k].get("end_sent") is not True]
                        if not active_left:
                            stop_streaming = True
                            break
            elif kind == "end":
                ended_lanes.add(lane_id)
                if hedge_task is not None and not hedge_task.done() and (winner_lane is not None or strategy != "hedge"):
                    if strategy != "hedge" or "B" in lanes or winner_lane is not None:
                        if winner_lane is not None or strategy == "single" or "B" in lanes:
                            hedge_task.cancel()
                if winner_lane == lane_id:
                    stop_streaming = True
                    break
                if winner_lane is None:
                    if strategy == "single":
                        stop_streaming = True
                        break
                    # Hedge: if A ended early with error before B started, launch B right away
                    if strategy == "hedge" and lane_id == "A" and "B" not in lanes:
                        with contextlib.suppress(Exception):
                            if hedge_task is not None and not hedge_task.done():
                                hedge_task.cancel()
                            await _start_lane("B", cfg.planner_model_secondary, cfg.planner_effort_secondary)
                    still_open = [k for k, st in lanes.items() if k not in ended_lanes and not st.get("end_sent")]
                    hedge_pending = (strategy == "hedge" and hedge_task is not None and not hedge_task.done() and "B" not in lanes)
                    if not still_open and not hedge_pending:
                        stop_streaming = True
                        break
    finally:
        turn_cancel.set()
        for lid in list(lanes.keys()):
            _fence_lane(lid)
        # Cancel hedge timer if present
        for t in list(lane_tasks.values()):
            if not t.done():
                t.cancel()
        if lane_tasks:
            with contextlib.suppress(Exception):
                await asyncio.gather(*lane_tasks.values(), return_exceptions=True)
        task.active_aborts.discard(_abort_turn)
        await intake.finish()
        # Gather stats (redacted, no keys)
        planner.last_turn_stats = {
            "strategy": strategy,
            "winner_lane": winner_lane,
            "total_ms": (time.monotonic() - start_t) * 1000.0,
            "commands_enqueued": intake.commands_enqueued,
            "lanes": {
                lid: {
                    "model": st.get("model"),
                    "ttft_ms": st.get("ttft_ms"),
                    "tfcl_ms": st.get("tfcl_ms"),
                    "cmd_count": st.get("cmd_count", 0),
                    "cache_hit_tokens": (st.get("usage") or {}).get("prompt_cache_hit_tokens") if isinstance(st.get("usage"), dict) else None,
                    "credit": (st.get("usage") or {}).get("credit") if isinstance(st.get("usage"), dict) else None,
                    "error": st.get("error"),
                    "err_detail": st.get("err_detail"),
                    "raw_head": st.get("raw_head"),
                    "ttft_ms": st.get("ttft_ms"),
                    "status_code": st.get("status_code"),
                }
                for lid, st in lanes.items()
            },
        }
    planner.last_turn_stats["task_id"] = task.task_id
    logger.info("PLANNER_TURN_STATS %s", json.dumps(planner.last_turn_stats, ensure_ascii=False))
    return planner.last_turn_stats
