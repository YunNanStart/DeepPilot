"""Exercise local targeting through the same FastLane session as desktop clients."""
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from freefall.fastlane.ink_commands import handle_spoken_ink
from freefall.fastlane.protocol import make_envelope, validate_envelope
from freefall.fastlane.reflex import target_still_matches, try_reflex
from freefall.fastlane.task_brain import build_ink_draw_payload
from test_coordinator import _start_hub_with_coord, _table, run_win


def reflex(text, table, final=True):
    return try_reflex(text, table=table, source="ptt", is_final=final)


def test_directional_targets_do_not_guess():
    table = _table()
    table.elements[5] = dict(table.elements[1], title="保存(&S)", x=700)
    assert not reflex("点击保存", table).matched
    assert reflex("点击右边的保存按钮", table).commands[0].args["el"] == 5
    assert reflex("点击左边的保存", table).commands[0].args["el"] == 1
    assert not reflex("点击上面的保存", table).matched
    assert not reflex("点击保存草稿", table).matched
    table.truncated = True
    assert reflex("点击右边的保存", table).commands[0].args["el"] == 5


def test_field_entry_is_exact_and_waits_for_boundary():
    t = _table()
    assert not reflex("在城市输入框输入北", t, False).matched
    assert reflex("聚焦城市输入框", t).commands[0].raw == "focus #4"
    assert reflex("在城市输入框里输入人人", t).commands[0].raw == 'type #4 "人人"'
    t.elements[4]["title"] = "城市代码"
    assert not reflex("在城市输入框输入北京", t).matched
    for attrs in ({"enabled": False}, {"offscreen": True}, {"role": "password"}):
        t = _table()
        t.elements[4].update(attrs)
        assert not reflex("在城市输入框输入北京", t).matched


def test_voice_stutter_repair_keeps_dictation_and_names():
    from freefall.fastlane.ear import looks_like_asr_noise
    from freefall.fastlane.instant_zh import normalize_spoken_commands as clean

    assert looks_like_asr_noise("删除拍拍拍拍")
    assert looks_like_asr_noise("点击发送然后点击发送然后点击发送")
    assert not looks_like_asr_noise("往下滚两格然后再往下滚两格")

    assert clean("打开记记记事本然后输入人人") == "打开记事本然后输入人人"
    assert clean("往下滚两两隔然后网上滚滚亮亮格") == "往下滚两格然后往上滚两格"
    assert clean("往下滚11格") == "往下滚11格"
    assert clean("用绿色矿出保存") == "用绿色框出保存"
    assert clean("输入用绿色矿出保存") == "输入用绿色矿出保存"
    assert clean("先标记住保存然后再标注确定") == "标注保存然后标注确定"
    assert clean("鼠鼠标移到到人人按按钮然后移到确定按钮") == "鼠标移到人人按钮然后鼠标移到确定按钮"
    assert clean("打开记事本然后移到确定按钮") == "打开记事本然后移到确定按钮"
    for text in ("输入打开记记记事本", "在城市输入框输入人人", "标注住宅", "打开记记记记事本"):
        assert clean(text) == text


def test_partial_move_without_click_and_exact_target_only():
    t = _table()
    assert reflex("鼠标移到保存按钮", t).commands[0].raw == "move 130 112"
    assert not reflex("鼠标移到保", t).matched
    t.elements[5] = dict(t.elements[1], x=800)
    assert not reflex("鼠标移到保存按钮", t).matched
    assert reflex("鼠标移到右边的保存按钮", t).commands[0].raw == "move 830 112"

    async def run():
        _, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="drive")
        try:
            async def say(text, final):
                task, _ = await coord.submit_user_input(fs, text, source="local_asr",
                                                        utterance_id="hover", is_final=final)
                return task
            task = await say("鼠标移到保存按钮", False)
            async with asyncio.timeout(2):
                while not sim.commands:
                    await asyncio.sleep(0.01)
            assert not task.last_utterance_final
            await say("鼠标移到保存按钮上", True)
            await task.loop_task
            assert [c["line"] for c in sim.commands] == ["move 130 112"]
            assert not task.turns_run
        finally:
            await cleanup()
    run_win(run())


def test_mark_preview_before_final_reuses_tag(monkeypatch):
    async def run():
        _, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="background")
        marks = []
        send = fs.send_json

        async def capture(kind, data, env_id=None):
            if kind == "ink.draw":
                marks.append(data)
            await send(kind, data, env_id=env_id)
        monkeypatch.setattr(fs, "send_json", capture)
        try:
            for final in (False, False, True):
                task, _ = await coord.submit_user_input(fs, "标注住保存", source="local_asr",
                                                        utterance_id="mark", is_final=final)
                if not final:
                    assert len(marks) == 1 and not task.commit_log
            await task.loop_task
            assert len(marks) == 2 and marks[0]["ttl_ms"] < marks[1]["ttl_ms"]
            assert marks[0]["params"]["tag"] == marks[1]["params"]["tag"]
            assert marks[1]["params"]["track_n"] == 1
            assert task.counts_done == 1 and not sim.commands
        finally:
            await cleanup()
    run_win(run())


def test_annotation_echo_repair_requires_one_literal_visible_target():
    t = _table()
    assert reflex("标注注册确定", t).commands[0].args["el"] == 2
    assert not reflex("点击注册确定", t).matched
    assert not reflex("标注注册确", t).matched
    t.elements[7] = dict(t.elements[2], title="注册")
    assert not reflex("标注注册确定", t).matched
    t.elements[8] = dict(t.elements[2], title="注册确定")
    assert reflex("标注注册确定", t).commands[0].args["el"] == 8


def test_queued_target_rechecked_on_table_change():
    original, fresh = _table(), _table()
    fresh.table = "new_table"
    def queued():
        return reflex("点击保存", original).commands[0]

    cmd = queued()
    assert target_still_matches(cmd, fresh, {})
    assert cmd.args["table"] == fresh.table
    meta = {original.table: {"el_proc": {"1": 123}}, fresh.table: {"el_proc": {"1": 456}}}
    assert not target_still_matches(queued(), fresh, meta)
    fresh.elements[5] = dict(fresh.elements[1], x=500)
    assert not target_still_matches(queued(), fresh, {})
    fresh.elements.pop(5)
    fresh.elements[1]["title"] = "发送"
    assert not target_still_matches(queued(), fresh, {})


def test_annotation_group_resolves_before_drawing():
    t = _table()
    t.elements[6] = dict(t.elements[4], role="text")
    assert reflex("框出城市输入框", t).commands[0].args["el"] == 4
    assert reflex("框出城市", t).commands[0].args["el"] == 4
    text = "用蓝色圈出保存和确定"
    assert not reflex(text, t, False).matched
    cmds = reflex(text, t).commands
    payloads = [build_ink_draw_payload(c, 1) for c in cmds]
    assert [p["params"]["text"] for p in payloads] == ["1. 保存", "2. 确定"]
    for p in payloads:
        assert p["shape"] == "ellipse" and p["color"] == "#3B82F6"
        validate_envelope(make_envelope("ink.draw", p, None))
    t.elements[5] = dict(t.elements[2], x=700)
    assert not reflex(text, t).matched
    assert not reflex("标注保存和保存", t).matched
    t.elements[1].update(x=1215, y=0)
    arrow = build_ink_draw_payload(reflex("用红色箭头指向保存", t).commands[0], 1)
    assert arrow["params"]["x2"] == 1245 and arrow["params"]["y2"] == 12
    assert 0 < arrow["params"]["x"] < 1245 and 12 < arrow["params"]["y"] < t.height


def test_voice_ink_leaves_task_controls_to_coordinator():
    class Session:
        closed = False

    for text in ("取消", "显示桌面"):
        assert not asyncio.run(handle_spoken_ink(text, Session()))


def test_named_commands_over_loopback(monkeypatch):
    async def run():
        _, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="background")
        marks = []
        send = fs.send_json

        async def capture(kind, data):
            if kind == "ink.draw":
                marks.append(data)
            await send(kind, data)

        monkeypatch.setattr(fs, "send_json", capture)
        try:
            async def submit(text, uid):
                task, _ = await coord.submit_user_input(fs, text, source="local_asr", utterance_id=uid)
                async with asyncio.timeout(3):
                    while task.state not in ("done", "waiting_user", "failed"):
                        await asyncio.sleep(0.01)
                assert task.turns_run == 0
                return task

            task = await submit("编号标注保存和确定", "marks")
            assert task.counts_done == 2, task.commit_log
            assert [m["params"]["text"] for m in marks] == ["1. 保存", "2. 确定"]
            assert not sim.commands
            task = await submit("在城市输入框里输入北京", "city")
            assert task.counts_done == 1, task.commit_log
            assert [(c["channel"], c["line"]) for c in sim.commands] == [("uia", 'type #4 "北京"')]
            fs.views[0].element_store.latest.elements[5] = dict(_table().elements[1], x=700)
            meta = fs.views[0].table_meta["t_coord"]
            meta["el_proc"]["5"] = 4242
            meta["el_act"]["5"] = ["invoke"]
            task = await submit("点击保存", "ambiguous")
            assert task.state == "waiting_user" and len(sim.commands) == 1
            resumed = await submit("点击右边的保存", "clarified")
            assert resumed is task and sim.commands[-1]["line"] == "press #5"
            task = await submit("标注确定和保存", "missing")
            assert task.state == "waiting_user" and len(marks) == 2
        finally:
            await cleanup()

    run_win(run())


def test_rare_confirmation_uses_context_for_message_and_enter():
    from types import SimpleNamespace as NS
    from freefall.commands import parse_line
    from freefall.fastlane.safety import should_show_ring

    table = _table()
    table.elements[1]["title"] = "发送消息"
    v = NS(action="confirm", reason="button", force=False)
    view = NS(element_store=NS(latest=table), table_meta={table.table: {"el_proc": {"1": 42}}})
    session = NS(fs=NS(foreground={"pid": 42}, views={0: view}, state={}))
    click = parse_line("press #1", elements=table)
    assert not should_show_ring(click, v, session)
    session.fs.state["window_title"] = "微信"
    assert should_show_ring(click, v, session)
    assert should_show_ring(parse_line("press Return"), v, session)
    assert not should_show_ring(parse_line("press shift+Return"), v, session)
    assert not should_show_ring(parse_line('type "发送消息"'), v, session)
    table.elements[1]["title"] = "以管理员身份运行"
    assert should_show_ring(parse_line("press #1", elements=table), v)
    table.elements[1]["title"] = "执行"
    assert not should_show_ring(parse_line("press #1", elements=table), v, session)


def test_stable_partial_fires_once_and_identical_next_clause_runs_again():
    async def run():
        _, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="drive")
        try:
            async def send(text, final=False):
                task, _ = await coord.submit_user_input(
                    fs, text, source="local_asr", utterance_id="repeat",
                    is_final=final, last_change_t=time.monotonic(),
                )
                return task

            task = await send("往下滚两格")
            assert not sim.commands
            async with asyncio.timeout(2):
                while not sim.commands:
                    await asyncio.sleep(0.01)
            assert not task.last_utterance_final
            await send("往下滚两格然后往下滚两格", True)
            await task.loop_task
            assert len(sim.commands) == 2 and sim.commands[0]["line"] == sim.commands[1]["line"]
            assert task.turns_run == 0
        finally:
            await cleanup()

    run_win(run())


def test_self_correction_cancels_stability_timer_and_commits_only_new_intent():
    async def run():
        _, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="drive")
        try:
            async def send(text, final=False):
                task, _ = await coord.submit_user_input(
                    fs, text, source="local_asr", utterance_id="change", is_final=final,
                )
                return task

            task = await send("打开记事本")
            await send("不对改成")
            await asyncio.sleep(0.2)
            assert not sim.commands and not task.resumable
            assert await send("不对改成打开计算器", True) is task
            await task.loop_task
            assert len(sim.commands) == 1 and "calc.exe" in sim.commands[0]["line"]
            assert task.turns_run == 0 and task.state == "done"
            assert sim.cancels and task.epoch == sim.commands[0]["epoch"]
        finally:
            await cleanup()

    run_win(run())


def test_cursor_watch_control_is_local_and_final_only(monkeypatch):
    async def run():
        _, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="background")
        sent = []
        orig = fs.send_json

        async def capture(kind, data):
            sent.append(data)
            await orig(kind, data)

        monkeypatch.setattr(fs, "send_json", capture)
        try:
            for i, text in enumerate(("开启实时检测", "关闭实时检测", "清除标注")):
                for final in (False, True):
                    await coord.submit_user_input(fs, text, source="local_asr", utterance_id=str(i), is_final=final)
            assert [(p["shape"], p["params"].get("enabled")) for p in sent] == [
                ("watch", True), ("watch", False), ("clear", None),
            ]
            assert not sim.commands and not coord.tasks
        finally:
            await cleanup()

    run_win(run())


def test_spoken_edit_does_not_leave_replanning_partial(monkeypatch):
    async def run():
        _, fs, coord, sim, cleanup = await _start_hub_with_coord(mode="background")
        calls = []
        async def empty(planner, intake, **kw):
            calls.append(kw["task"].planning_text())
            await intake.finish()
            return {}
        monkeypatch.setattr("freefall.fastlane.coordinator.produce_planner_into_intake", empty)
        try:
            for s in ("把刚才那个", "把刚才那个框", "把刚才那个框改成蓝色", "框改成蓝色", "清除所有", "关闭实时检"):
                await coord.submit_user_input(fs, s, source="ptt", utterance_id="edit", is_final=False)
            assert not coord.tasks
            t, _ = await coord.submit_user_input(fs, "帮我看看这个页面", source="ptt",
                                                utterance_id="local", is_final=False)
            await asyncio.sleep(0.95)
            assert len(calls) == 1
            await coord.finish_local_voice(fs, "local")
            await t.loop_task
            assert t.cancelled and not sim.commands
        finally:
            await cleanup()
    run_win(run())
