# -*- coding: utf-8 -*-
"""Chinese EarGate, L0 reflex templates and Resolver generalization tests."""
from freefall.elements import ElementTable
from freefall.fastlane.ear import EarEvent, EarGate, chars_len_cn_aware, classify_control, is_revise_text
from freefall.fastlane.instant_zh import match_instant
from freefall.fastlane.reflex import try_reflex
from freefall.fastlane.resolver import match_unique


def _table():
    return ElementTable(
        table="t", frame_seq=1, width=1280, height=720,
        elements={
            1: {"role": "button", "title": "确定", "x": 10, "y": 10, "w": 40, "h": 20},
            2: {"role": "button", "title": "保存", "x": 60, "y": 10, "w": 40, "h": 20},
            3: {"role": "field", "title": "城市", "x": 10, "y": 50, "w": 100, "h": 20},
        },
    )


def test_eargate_chinese_no_space_and_strict_controls():
    assert chars_len_cn_aware("北京天气") == 4
    assert classify_control("把停靠点改一下") is None  # NOT pause
    assert classify_control("停靠港改名") is None
    assert classify_control("暂停") == "pause"
    assert classify_control("停一下") == "pause"
    assert classify_control("算了") == "cancel"
    assert classify_control("继续刚才的任务") == "resume"
    assert classify_control("继续") is None  # bare "继续" alone does not auto-resume cancelled work
    assert is_revise_text("不对改成北京") and not is_revise_text("北京天气不错")

    g = EarGate()
    assert g.accept(EarEvent("local_asr", "帮我查", "u1", False, 1))
    assert g.accept(EarEvent("local_asr", "帮我查天气", "u1", False, 2))
    assert not g.accept(EarEvent("local_asr", "旧残句", "u1", False, 1))  # out-of-order stale seq rejected


def test_instant_templates_generalization_and_negatives():
    # 10+ varied phrasings generalize to structured intents
    opens = ["打开记事本", "帮我启动计算器", "请打开 浏览器", "麻烦开启 VS Code", "启动notepad.exe"]
    for t in opens:
        r = match_instant(t)
        assert r is not None and r["kind"] == "open", f"failed on {t}: {r}"

    scrolls = ["往下滚", "向上滚动三格", "往下滚2页", "向左滚两格", "请帮我往下滚动"]
    for t in scrolls:
        r = match_instant(t)
        assert r is not None and r["kind"] == "scroll", f"failed scroll on {t}: {r}"
    assert match_instant("向上滚动三格")["direction"] == "上" and match_instant("向上滚动三格")["amount"] == 3

    clicks = ["点击确定", "帮我点一下保存按钮", "点确定", "按一下保存", "点击 保存 图标"]
    for t in clicks:
        r = match_instant(t)
        assert r is not None and r["kind"] == "click_named", f"failed click on {t}: {r}"

    types = ["输入你好世界", "帮我填写：北京市朝阳区", "输入 hello world 回车", "输入abc然后回车"]
    for t in types:
        r = match_instant(t)
        assert r is not None and r["kind"] == "type_text", f"failed type on {t}: {r}"
    assert match_instant("输入abc然后回车")["enter"] is True and match_instant("输入abc然后回车")["text"] == "abc"
    assert match_instant("输入hello 回车")["text"] == "hello"

    # Negatives & conversational sentences must NOT fire local instant actions
    negatives = [
        "不要打开记事本", "别打开微信", "不要点确定", "别点保存", "把停靠点改一下", "今天天气真不错",
        "我想输入法的皮肤", "说说你对打开文件的看法", "解释一下滚动的原理", "为什么刚才按了取消",
    ]
    for t in negatives:
        assert match_instant(t) is None, f"false positive on negative/non-command {t}: {match_instant(t)}"


def test_reflex_provisional_rules_and_resolver():
    t = _table()
    now = 100.0
    # Partial typing held
    r_type_partial = try_reflex(
        "输入北京", source="local_asr", is_final=False, table=t,
        last_change_t=now - 1.0, now=now,
    )
    assert not r_type_partial.matched and r_type_partial.note == "provisional_type_held"

    # Final typing passes and chunks -> Command objects (goes through SafetyGate in run_step_batch)
    r_type_final = try_reflex(
        "输入北京天气并回车", source="local_asr", is_final=True, table=t,
        last_change_t=now, now=now,
    )
    assert r_type_final.matched and [c.verb for c in r_type_final.commands] == ["type", "press"]
    assert r_type_final.commands[0].args["text"] == "北京天气"

    # Partial open before 120ms quiet waits; after 120ms quiet fires; repeated partial deduped
    seen: set[str] = set()
    early = try_reflex(
        "打开记事本", source="local_asr", is_final=False, table=t,
        last_change_t=now - 0.03, now=now, fp_seen=seen,
    )
    assert not early.matched and early.note == "waiting_word_stability"
    later = try_reflex(
        "打开记事本", source="local_asr", is_final=False, table=t,
        last_change_t=now - 0.2, now=now, fp_seen=seen,
    )
    assert later.matched and later.commands[0].verb == "open"
    dup = try_reflex(
        "打开记事本", source="local_asr", is_final=False, table=t,
        last_change_t=now - 0.3, now=now + 0.05, fp_seen=seen,
    )
    assert not dup.matched and dup.note == "duplicate_instant"

    # Click named unique works; ambiguous or non-existent falls back to L1 (None)
    c_named = try_reflex("点击确定", source="text", is_final=True, table=t, now=now)
    assert c_named.matched and c_named.commands[0].verb == "el_press" and c_named.commands[0].args["el"] == 1

    # Ambiguous -> Resolver returns None
    t_amb = ElementTable(table="t2", frame_seq=1, width=800, height=600, elements={
        1: {"role": "button", "title": "确定", "x": 10, "y": 10, "w": 20, "h": 20},
        2: {"role": "button", "title": "确定", "x": 50, "y": 10, "w": 20, "h": 20},
        3: {"role": "password", "x": 10, "y": 40, "w": 20, "h": 20},
    })
    assert match_unique("确定", t_amb) is None
    assert match_unique("密码", t_amb) is None  # password never locally clicked
    r_amb = try_reflex("点击确定", source="text", is_final=True, table=t_amb, now=now)
    assert not r_amb.matched and r_amb.note == "ambiguous_or_missing_target"
