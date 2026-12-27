"""General Chinese regex templates for zero-LLM instant commands (parameterized, no canned answers)."""
from __future__ import annotations

import re

CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

NON_TARGET_WORDS = {
    "一下", "这个", "那个", "什么", "哪个", "这里", "那里", "东西", "按钮",
}


def cn_to_int(raw: str | None, default: int = 3) -> int:
    if not raw:
        return default
    s = raw.strip()
    if s.isdigit():
        return max(1, min(20, int(s)))
    if s == "十":
        return 10
    if "十" in s:
        parts = s.split("十", 1)
        left = CN_DIGITS.get(parts[0], 1) if parts[0] else 1
        right = CN_DIGITS.get(parts[1], 0) if parts[1] else 0
        return max(1, min(20, left * 10 + right))
    if len(s) == 1 and s in CN_DIGITS:
        return max(1, min(20, CN_DIGITS[s]))
    return default


def _clean_outer(text: str) -> str:
    s = text.strip()
    s = re.sub(r"[。！!，,]+$", "", s).strip()
    return s


def _dedup_adj_chars(s: str) -> str:
    out: list[str] = []
    for ch in s:
        if not out or out[-1] != ch:
            out.append(ch)
    return "".join(out)


_VOICE_BOUNDARY = re.compile(r"(然后|接着|随后|并且|紧接着|接下来|[，,；;])")
_SCROLL_SPEECH = re.compile(
    r"((?:请|麻烦)?(?:帮我)?(?:再|继续)?)(?:网|往|向)([上下左右])"
    r"(滚动?|滑动?)([两亮一二三四五六七八九十\d]+)?(格|隔|个|哥|页|次|屏)?"
)
_MOUSE_PREFIX = re.compile(
    r"^(?:(?:请|麻烦)?(?:帮我)?(?:先|再)?(?:把)?)(?:鼠{1,3}标{1,3}[彪标]?|光标|指针)"
)
_MOVE_PREFIX = re.compile(r"^(?:一?移{1,3}(?:动{1,3}|一)?到{1,3}|放到|指向|悬停在)")
_SPOKEN_APPS = ("记事本", "画图", "计算器", "资源管理器", "文件资源管理器", "浏览器", "谷歌浏览器")


def normalize_spoken_commands(text: str) -> str:
    """Repair ASR stutters only inside known command grammars, never dictation."""
    parts = _VOICE_BOUNDARY.split(text)
    was_move = False
    for i in range(0, len(parts), 2):
        seg = parts[i].strip()
        if re.match(r"^(?:请|麻烦)?(?:帮我)?(?:输入|填写|填入|写|搜索|搜一下|在.+?输入|(?:把|将).+?改)", seg):
            break
        if re.search(r"(.)\1{3}", seg):
            was_move = False
            continue
        # The ASR can't use visual context for the homophones 框 / 矿 / 况.
        # Limit substitutions to explicit overlay verbs; never rewrite target names.
        seg = re.sub(r"^((?:请|帮我)?(?:用)?(?:[红橙黄绿蓝紫粉黑]色)?)[矿况](出|住)(?=.)",
                     r"\1框\2", seg)
        parts[i] = seg
        mouse = _MOUSE_PREFIX.match(seg)
        tail = seg[mouse.end():] if mouse else seg.removeprefix("再")
        motion = _MOVE_PREFIX.match(tail) if mouse or was_move else None
        was_move = bool(motion)
        if motion:
            # Only normalize the verb and the generic control suffix. Names
            # such as 人人, QQ and numeric identifiers must survive verbatim.
            target = re.sub(r"按{1,3}钮{1,3}(?:[nN])?$", "按钮", tail[motion.end():])
            parts[i] = "鼠标移到" + target
            continue
        if mouse and tail in ("", "一", "移", "一移", "移动"):
            parts[i] = "鼠标" + ("移" if "移" in tail else "")
            continue
        mark = re.match(r"^(?:先|再)?(?:标记住|标记|标注|圈出|框住|框出|圈住|高亮)", seg)
        if mark:
            verb = mark[0].lstrip("先再")
            parts[i] = ("标注" if verb.startswith("标记") else verb) + seg[mark.end():]
            continue
        clean = _dedup_adj_chars(seg)
        app = re.fullmatch(r"((?:请|麻烦)?(?:帮我)?(?:打开|启动|开启)(?:一下)?)(.+)", clean)
        scroll = _SCROLL_SPEECH.fullmatch(clean)
        if app and app[2] in _SPOKEN_APPS:
            parts[i] = clean
        elif scroll and (scroll[4] or scroll[5] or not clean.startswith("网")):
            amount = (scroll[4] or "").replace("亮", "两")
            if any(c.isdigit() for c in amount):
                amount = re.search(r"\d+", seg)[0]
            unit = "格" if scroll[5] in ("隔", "个", "哥") else scroll[5] or ""
            parts[i] = f"{scroll[1]}往{scroll[2]}{scroll[3]}{amount}{unit}"
    return "".join(parts)


_COLORS = dict(zip("红橙黄绿蓝紫粉黑", ("red", "orange", "yellow", "green", "blue", "purple", "pink", "black")))
_INK_HEAD = re.compile(
    r"^(?:请|麻烦)?(?:帮我|给我)?(?:用)?([红橙黄绿蓝紫粉黑])?色?"
    r"(依次标注|编号标注|分别标注|标注|框出|框住|圈出|圈住|高亮|箭头指向|箭头指着)\s*(.+)$"
)


def match_annotation(text: str) -> dict | None:
    s = _clean_outer(text)
    m = _INK_HEAD.fullmatch(s)
    if m:
        color, action, targets = m.groups()
    else:
        m = re.fullmatch(r"(?:请|麻烦)?(?:帮我)?(?:把|将)?(?:那个|这个)?(.+?)(圈起来|圈一下|框起来|框一下|标出来)", s)
        if not m:
            return None
        color, targets, action = None, m[1], m[2]
    targets = re.sub(r"^(?:一下|一哈)\s*", "", targets.strip()).strip()
    # Questions like "X在哪里" are locate/vision queries, NOT L0 UI-name annotations (never say 没有找到唯一目标)
    if re.search(r"(?:在哪里|在哪儿|在哪|哪个位置|什么地方)", targets):
        return None
    if targets in ("这里", "这儿", "鼠标这里", "指的这个", "一下这里"):
        return None
    names = [re.sub(r"(?:按钮|图标|链接)$", "", n.strip()).strip() for n in re.split(r"、|以及|和", targets)]
    if not 1 <= len(names) <= 8 or not all(0 < len(n) <= 30 for n in names):
        return None
    shape = "circle" if action.startswith("圈") else "arrow" if action.startswith("箭头") else "box"
    return {"kind": "annotate", "names": names, "shape": shape, "color": _COLORS.get(color)}


def match_instant(text: str) -> dict | None:
    """Match general instant templates. Returns dict intent or None (caller uses L1 LLM)."""
    s = _clean_outer(text)
    # Strip discourse leading conjunctions for COMMAND matching only ("然后帮我在输入框里输入X" -> match command;
    # typed body comes strictly after the verb and is NEVER touched).
    s = re.sub(r"^(?:然后|接着|随后|紧接着|那么)[，,、\s]*", "", s)
    if not s:
        return None
    # Explicit negation prevents action misfire
    if any(neg in s for neg in ("不要打开", "别打开", "不要点", "别点", "不要输入", "别输入", "不要滚", "别滚")):
        return None
    move = re.fullmatch(
        r"(?:请|麻烦)?(?:帮我)?(?:把)?(?:鼠标|光标|指针)(?:移到|移动到|放到|指向|悬停在)"
        r"(.{1,28}?)(?:按钮|链接|图标|选项)?(?:上面|上)?", s,
    )
    if move:
        return {"kind": "move_named", "name": move[1]}
    # Never normalize the payload of a named field, including repeated characters.
    replace = re.fullmatch(
        r"(?:请|麻烦)?(?:帮我)?(?:把|将)(.{1,24}?)(?:输入框|文本框|栏)(?:的内容)?(?:改成|改为|换成)[：: ]?(.+)", s
    )
    field = re.fullmatch(
        r"(?:请|麻烦)?(?:帮我)?在(.{1,24}?)(?:输入框|文本框|栏)(?:里|里面|中)?(?:输入|填入|填写)[：: ]?(.+)", s
    )
    field = replace or field
    if field:
        body = field[2].strip().strip('"“”')
        if body and len(body) <= 100 and not re.search(r"然后|接着|并且|回车|[\r\n\t]", body):
            return {"kind": "type_named", "name": field[1].strip(), "text": body, "overwrite": bool(replace)}
        return None
    # Unnamed / active input box ("在输入框里输入X", "帮我再输入框里面输入X") -> type into current focus (L0 zero LLM!)
    active_box = re.fullmatch(
        r"(?:请|麻烦)?(?:帮我|给我)?(?:再)?在?(?:当前|这个)?(?:输入框|文本框)(?:里|里面|中)?(?:输入|填入|填写|写)[：: ]?(.+)", s
    )
    if active_box:
        body = active_box.group(1).strip().strip('"“”')
        enter = False
        me = re.search(r"(?:，|,|\s|并)?(?:然后)?(?:回车|按回车|敲回车|发送回车)$", body)
        if me:
            enter = True
            body = body[: me.start()].strip()
        if body.endswith("并回车"):
            body = body[:-3].strip()
            enter = True
        if body and len(body) <= 2000:
            return {"kind": "type_text", "text": body, "enter": enter}
        return None
    focus = re.fullmatch(r"(?:请|麻烦)?(?:帮我)?(?:聚焦到?|定位到|点击)(.{1,24}?)(?:输入框|文本框|栏)", s)
    if focus:
        return {"kind": "focus_named", "name": focus[1].strip()}
    if annotation := match_annotation(s):
        return annotation
    # ASR streaming sometimes duplicates adjacent Chinese syllables on onset ("打开" -> "打打开").
    # Use deduped variant for action-command templates (NEVER for typed body text).
    variants = [s]
    s_dd = _dedup_adj_chars(s)
    if s_dd != s and len(s_dd) >= 2:
        variants.append(s_dd)

    for sv in variants:
        r = _match_action_core(sv)
        if r is not None:
            return r
    # High-frequency continuity keyboard shortcuts (zero-LLM L0; final-only gate in reflex.py)
    ka_map = {
        "撤销": "ctrl+z", "撤回": "ctrl+z", "撤销刚才": "ctrl+z", "撤销上一步": "ctrl+z",
        "重做": "ctrl+y", "恢复刚才": "ctrl+y",
        "保存": "ctrl+s", "保存一下": "ctrl+s", "保存文件": "ctrl+s",
        "全选": "ctrl+a", "复制": "ctrl+c", "粘贴": "ctrl+v", "剪切": "ctrl+x",
        "回车": "Return", "按回车": "Return", "敲回车": "Return",
        "切换窗口": "alt+tab", "切窗口": "alt+tab", "换个窗口": "alt+tab",
    }
    s_key = re.sub(r"^(?:请|麻烦|帮我|麻烦你)\s*", "", s)
    if s_key in ka_map:
        return {"kind": "key_action", "combo": ka_map[s_key]}
    # type_text runs on original text only (never deduplicate what the user wants typed!)
    m = re.match(r"^(?:请|麻烦)?(?:帮我)?(?:输入|填写|填入|填上|写上|写下|接着写|继续写|打)(?:内容|文字)?[：:，, ]?(.+)$", s)
    if m:
        body = m.group(1).strip()
        enter = False
        me = re.search(r"(?:，|,|\s|并)?(?:然后)?(?:回车|按回车|敲回车|发送回车)$", body)
        if me:
            enter = True
            body = body[: me.start()].strip()
        body = body.strip("\"'“”")
        if body.endswith("并回车"):
            body = body[:-3].strip()
            enter = True
        if body and len(body) <= 2000:
            return {"kind": "type_text", "text": body, "enter": enter}
    return None


def _match_action_core(s: str) -> dict | None:
    """Action templates on a clean command string (no typed-body content)."""
    s = _clean_outer(s)

    # 0) Explicit show desktop ("显示桌面" -> Win+D, zero LLM)
    if re.match(r"^(?:请|帮我|麻烦)?(?:显示桌面|回到桌面|返回桌面|一键回桌面)$", s):
        return {"kind": "show_desktop"}

    # 0b) Explicit browser/web search ("打开浏览器搜索xxx" / "用浏览器搜xxx") -> open search URL directly
    mw = re.match(
        r"^(?:请|帮我|麻烦)?(?:用浏览器|在浏览器|打开浏览器|上网|网上|用必应|在浏览器里)(?:搜索一下|搜一下|搜索|搜|查找一下|查找)(.+)$",
        s,
    )
    if mw:
        q = mw.group(1).strip().strip("\"'“”")
        q = re.sub(r"(?:吧|呀|呢)$", "", q).strip()
        if 1 <= len(q) <= 80:
            return {"kind": "web_search", "query": q}

    # 1) Open target: "打开记事本" / "帮我启动一下计算器" / "请打开 https://..."
    m = re.match(r"^(?:请|帮我|麻烦|给我|立刻)?(?:打开|启动|开启)(?:一下)?\s*(.+)$", s)
    if m:
        target = m.group(1).strip().strip("\"'“”")
        target = re.sub(r"(?:吧|呀|呢)$", "", target).strip()
        if 1 <= len(target) <= 40 and not any(bad in target for bad in ("关掉", "关闭", "不要")):
            return {"kind": "open", "target": target}

    # 2) Scroll: "往下滚三格" / "向上滚动" / "往下滚两页" (only clean whole-sentence commands)
    m = re.match(
        r"^(?:请|麻烦)?(?:帮我)?(?:再)?(?:继续)?(?:往|向)?(上|下|左|右)?(?:面)?(?:滚动|滚|滑动|滑)(?:动)?(?:一下)?([一二三四五六七八九十百两\d]+)?(?:格|下|屏|次|页)?$",
        s,
    )
    if m:
        direction = m.group(1) or "下"
        amount = cn_to_int(m.group(2), default=3)
        return {"kind": "scroll", "direction": direction, "amount": amount}

    # 3) Click named element: "点击确定" / "点一下保存按钮" / "帮我按提交"
    m = re.match(
        r"^(?:请|麻烦)?(?:帮我)?(?:点击|点一下|按一下|点|按)(?:一下)?(?:那个|这个)?([一-龥A-Za-z0-9 ]{1,20}?)(?:按钮|按键|选项|图标|链接|标签)?$",
        s,
    )
    if m:
        name = m.group(1).strip()
        name = re.sub(r"(?:一下|吧|啊|呢|呀)$", "", name).strip()
        if name and name not in NON_TARGET_WORDS:
            # Require length >= 2 unless a clean short affirmative/negative button word
            if len(name) >= 2 or name in ("好", "是", "否", "行", "开"):
                return {"kind": "click_named", "name": name}

    return None
