# -*- coding: utf-8 -*-
"""Bounded spoken grammar repair for local annotation / realtime / control commands.

NEVER alters dictation or field-entry text (input/type/write/search/named-field edit).
Only normalizes a candidate variant when it lands cleanly on a known local command grammar.
"""
from __future__ import annotations

import re

_DICTATION_GUARD_RE = re.compile(r"^(?:输入|填入|填写|打字|搜索|搜一下|写进)|输入框|文本框|(?:把|将).{1,20}(?:输入框|文本框|栏)")


def _dedup_adj(s: str) -> str:
    out: list[str] = []
    for ch in s:
        if not out or out[-1] != ch:
            out.append(ch)
    return "".join(out)


def _is_local_grammar(s: str) -> bool:
    from .ear import classify_control
    from .instant_zh import match_annotation

    if not s:
        return False
    if classify_control(s):
        return True
    if match_annotation(s):
        return True
    # Local in-place annotation modify grammars
    if re.match(r"^(?:把)?(?:刚才|最后|之前)?(?:那个|这个)?(?:标注)?的?(?:字|字幕|文字|提示|写的字|那句话)(?:内容)?(?:改成|换成|改为|修改为)[：: ]*.+$", s):
        return True
    if re.search(r"(框|圈|箭头|标注)", s) and re.search(r"(改成|换成|改为|变)(?:红色|蓝色|绿色|橙色|黄色|紫色|粉色|黑色|[红蓝绿橙黄紫粉])色?$", s):
        return True
    if re.match(r"^(?:把)?(?:刚才|最后)?(?:那个|这个)?(?:标注)?的?(框|圈|方框|椭圆)(?:再)?(放大|大一点|变大|缩小|小一点|变小)(?:一点)?$", s):
        return True
    if re.search(r"(刚才|最后|上一个)", s) and re.match(r"^(?:擦掉|删掉|删除|去掉|清除)", s) and re.search(r"(标注|框|圈|箭头|字)$", s):
        return True
    # Realtime local phrases
    if s in ("实时检测", "停止检测", "停止实时检测", "结束检测", "实时检测屏幕变化", "检测屏幕变化", "检测鼠标这里是什么"):
        return True
    if re.match(r"^(?:开启|打开|开始)?(?:实时)?(?:检测|监测)(?:一下)?[^，,]{1,20}$", s):
        return True
    return False


def repair_local_spoken_grammar(text: str) -> str:
    s = (text or "").strip().strip("。！! ")
    if not s or _DICTATION_GUARD_RE.search(s):
        return text

    # Fast path: already clean
    if _is_local_grammar(s):
        return text if text.endswith(("。", "！")) is False and s == text else s

    # Candidates: raw -> dedup adjacent stutter -> 标注主/标注住 coda trim -> 矿->框 homophone in box positions
    variants: list[str] = []

    def add(v: str):
        if v and v not in variants:
            variants.append(v)

    add(s)
    for base in list(variants):
        add(_dedup_adj(base))

    # Expand homophone 矿 -> 框 in box-command positions (never general text)
    for base in list(variants):
        if "矿" in base:
            homo = base.replace("矿出", "框出").replace("矿住", "框住")
            homo = homo.replace("把矿", "把框").replace("矿改成", "框改成").replace("那个矿", "那个框").replace("矿放大", "框放大").replace("矿缩小", "框缩小")
            add(homo)
            add(_dedup_adj(homo))

    # Coda schwa on 标注 ("标注主"/"标注住" at end -> "标注"), only for local grammars
    for base in list(variants):
        if base.endswith(("标注主", "标注住")):
            add(base[:-1])

    for v in variants:
        if v != s and _is_local_grammar(v):
            return v

    # Bounded 1-char deletion echo repair ONLY onto exact classify_control words
    from .ear import classify_control

    if classify_control(s) is None and 4 <= len(s) <= 14:
        hits: list[tuple[str, str]] = []
        for i in range(len(s)):
            cand = s[:i] + s[i + 1:]
            ctrl = classify_control(cand)
            if ctrl:
                hits.append((cand, ctrl))
        ctrl_set = {c[1] for c in hits}
        if hits and len(ctrl_set) == 1:
            return hits[0][0]

    # Input-box noun ASR artifact repair ONLY in the head before the verb ("在输入日框框里输入" -> "在输入框里输入").
    fixed_box = re.sub(r"^(.*?)输入(?:日况|日)?框{1,4}((?:里|里面|中)?)", r"\1输入框\2", s, count=1)
    if fixed_box != s and (is_bare_type_prompt(fixed_box) or _is_local_grammar(fixed_box)):
        return fixed_box

    return s


_PARTIAL_IMP_RE = re.compile(
    r"^(?:请|帮我|麻烦|给我)?(?:帮我)?"
    r"(?:(?:在)?当前窗口|打开|启动|开启|点击|点一下|按下|按|搜一下|搜索|查一下|查询|找一下|"
    r"最小化|最大化|切换|运行|执行|保存|另存为|新建|往下|往上|向左|向右|滚动|播放|调大|调小)"
)
_BARE_TAIL_RE = re.compile(r"(?:打开|启动|点击|输入|关闭|删除|改成|换成|改为|然后|接着|并且)$")
_LOCAL_PARTIAL_PREFIX_RE = re.compile(
    r"^(?:请|帮我)?(?:用)?[红橙黄绿蓝紫粉黑]?色?(?:框|矿|圈|高亮|标注|箭头)|"
    r"^(?:请|帮我)?(?:把)?(?:刚才|最后|把框|把圈|框改|矿改|圈改|把标注|把字|字幕)|"
    r"^(?:实时|开启实时|关闭实时|停止检|检测|监测)"
)


def should_forward_partial_to_coordinator(text: str, *, has_waiting_user: bool = False) -> bool:
    """Whether a non-final partial utterance is worth forwarding to coordinator L1 speculation.

    Pure local L0 / control partials are allowed (coordinator executes them locally via L0 reflex).
    Bare verbs ("关闭", "打开"), bare revise stubs ("矿改成"), and local ink/realtime fragments are NOT
    forwarded to L1 speculation — they will be handled cleanly at final by local handlers.
    """
    from .ear import classify_control
    from .instant_zh import match_instant

    s = (text or "").strip().strip("，,。 ")
    if not s:
        return False
    if is_bare_type_prompt(s):
        return False  # bare "输入" without body: hold locally, NEVER send partial stub to L1
    if classify_control(s) or match_instant(s) is not None:
        return True  # local L0 / control handled by coordinator's fast reflex, not LLM
    if _LOCAL_PARTIAL_PREFIX_RE.match(s):
        return False
    if re.search(r"(?:改成|换成|改为|变成)[：: ]*$", s):
        return False
    if _BARE_TAIL_RE.search(s):
        return False
    from .ear import is_revise_text
    if is_revise_text(s):
        tail = re.split(r"(?:改成|换成|改为|应该是|我是说)", s)[-1].strip(" ，,。:：")
        if len(tail) >= 1 and tail not in ("打开", "点击", "输入"):
            return True
    if _DICTATION_GUARD_RE.match(s):
        # Dictation/field entry is also locally templated when possible; on partial avoid L1 churn unless long field body
        return False
    if has_waiting_user and len(s) >= 2:
        return True
    if _PARTIAL_IMP_RE.match(s) and len(s) >= 4:
        return True
    return False



_BARE_TYPE_RE = re.compile(
    r"^(?:呃|嗯|哦)?(?:请|麻烦)?(?:帮我|给我)?(?:再)?在?(?:.{0,10}(?:输入框|文本框))?"
    r"(?:里|里面|中)?(?:输入|填入|填写)(?:一下)?(?:字|文字|内容)?$"
)
_BARE_FOLLOWUP_BLOCK_RE = re.compile(
    r"^(?:打开|启动|关闭|点击|点一下|往下滚|往上滚|最小化|最大化|切换窗口|实时检测|开启实时检测|画)"
)


def is_bare_type_prompt(text: str) -> bool:
    """True when user says only '输入' / '在输入框里输入' WITHOUT the content (content comes next utterance)."""
    s = (text or "").strip().strip("，,。！!？? ")
    if not s:
        return False
    return bool(_BARE_TYPE_RE.match(s))


def bare_type_followup_body(text: str) -> str | None:
    """Given a follow-up final while waiting after bare '输入', return literal text to type (or None to treat normally)."""
    from .ear import classify_control

    raw = (text or "").strip()
    if not raw:
        return None
    s = raw.strip("，,。！! ")
    if classify_control(s) in ("cancel", "pause", "resume"):
        return None
    if _BARE_FOLLOWUP_BLOCK_RE.match(s):
        return None
    # Strip ONLY leading spoken fillers, NEVER alter body repetitions or characters
    body = re.sub(r"^(?:呃+|嗯+|哦+|那个|诶+)[，,、\s]*", "", raw).strip()
    body = body.strip("“”\"")
    if not body or is_bare_type_prompt(body):
        return None
    return body[:200]



def collapse_exact_repeat(text: str) -> str:
    """Fold an EXACT whole-utterance repetition ("你好你可以干什么你好你可以干什么" -> "你好你可以干什么").
    Humans naturally repeat a full phrase when a device ignores them; that is NOT ASR character stutter.
    Never collapses partial overlaps or natural internal word repetitions.
    """
    s = (text or "").strip()
    if not s:
        return s
    t = re.sub(r"[\s，,。！!？?]+", "", s)
    if len(t) < 4:
        return s
    for _ in range(3):
        n = len(t)
        folded = None
        if n % 2 == 0 and n >= 4 and t[: n // 2] == t[n // 2:]:
            folded = t[: n // 2]
        elif n % 3 == 0 and n >= 6 and t[: n // 3] * 3 == t:
            folded = t[: n // 3]
        if folded:
            t = folded
        else:
            break
    return t if t != re.sub(r"[\s，,。！!？?]+", "", s) else s


_DIRECT_ACTION_RE = re.compile(
    r"^(?:请|麻烦)?(?:帮我|给我)?(?:再)?(?:打开|启动|开启|点击|点一下|点|按下|按一下|按|输入|填入|填写|填上|写进|"
    r"往下|往上|向左|向右|往下滚|往上滚|滚动|翻页|保存|另存|最小化|最大化|还原窗口|切换|关闭|关掉|"
    r"删除|删掉|撤销|重做|复制|粘贴|剪切|全选|回车|搜索|搜一下|查找|查一下|播放|暂停|调大|调小|"
    r"框出|框住|圈出|圈住|高亮|鼠标移|移动到|拖拽)"
)


def is_direct_desktop_action(text: str) -> bool:
    """True when a final utterance should go to desktop control / L0 / task planner rather than pure chat."""
    from .ear import classify_control
    from .instant_zh import match_annotation, match_instant

    s = (text or "").strip()
    if not s:
        return False
    if classify_control(s):
        return True
    if match_instant(s) is not None or match_annotation(s) is not None:
        return True
    head = re.sub(r"^(?:然后|接着|随后|那么|好的|好的呢)[，,、\s]*", "", s)
    return bool(_DIRECT_ACTION_RE.match(head))
