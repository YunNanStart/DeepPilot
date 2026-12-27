"""Chinese-aware EarGate: utterance handling and strict local control classification."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field


@dataclass
class EarEvent:
    source: str  # "local_asr" | "ptt" | "text"
    text: str
    utterance_id: str
    is_final: bool
    heard_seq: int
    delta: str = ""
    force_addressed: bool = False
    last_change_t: float = field(default_factory=time.monotonic)
    target_id: str = "local"


CANCEL_PHRASES = {"算了", "取消", "取消任务", "别做了", "不用做了", "别干了", "取消吧"}
PAUSE_PHRASES = {"暂停", "停一下", "先停", "停", "停下", "停一下任务"}
RESUME_PHRASES = {"继续刚才的任务", "恢复刚才的任务", "接着刚才的任务"}
REVISE_MARKERS = ("不对", "改成", "换成", "不是这个", "我是说", "改为", "重新来", "应该是", "我说的是")


def _clean_cmd(text: str) -> str:
    s = text.strip()
    s = re.sub(r"^[，,。\s]+|[，,。！!？?\s]+$", "", s)
    s = re.sub(r"^请(?:帮我)?", "", s).strip()
    return s


def classify_control(text: str) -> str | None:
    """Strict phrase control: '把停靠点改一下' must NOT trigger pause; '算了' blocks later resume."""
    s = _clean_cmd(text)
    if not s:
        return None
    if s in ("开启实时检测", "打开实时检测", "开始实时检测", "开启实时标注"):
        return "watch_on"
    if s in ("关闭实时检测", "停止实时检测", "结束实时检测", "关闭实时标注"):
        return "watch_off"
    if s in ("清除标注", "清空标注", "清除所有标注"):
        return "ink_clear"
    parts_cn = re.split(r"[，,]", s, maxsplit=1)
    has_followup_clause = len(parts_cn) == 2 and bool(parts_cn[1].strip())
    head = parts_cn[0].strip()
    for cand in (s, head):
        if cand in CANCEL_PHRASES and not (has_followup_clause and cand in ("算了", "取消")):
            return "cancel"
        if cand in PAUSE_PHRASES:
            return "pause"
        if cand in RESUME_PHRASES:
            return "resume"
    return None


def is_revise_text(text: str) -> bool:
    # A named field edit is a self-contained command, not a correction of a different task.
    text = re.sub(r"^(?:在)?当前窗口(?:中|里|的)?[，, ]*", "", text)
    if re.match(r"^(?:输入|填入|填写|写上|写下|在.{1,24}?(?:输入框|文本框|栏)(?:里|中)?输入)", text):
        return False
    if re.match(r"^(?:请|麻烦)?(?:帮我)?(?:把|将).{1,24}?(?:输入框|文本框|栏)(?:的内容)?(?:改成|改为|换成)", text):
        return False
    return any(m in text for m in REVISE_MARKERS)


def clean_revise_instruction(text: str) -> str:
    """Strip leading discourse fillers ('不对，', '我是说，') so the model gets a clean revised instruction."""
    s = text.strip()
    for head in ("不对", "不是这个", "我是说", "重新来", "算了，", "取消，", "算了", "取消"):
        if s.startswith(head):
            s = s[len(head):].lstrip(" ，,、。:：").strip()
            break
    return s or text.strip()


def chars_len_cn_aware(text: str) -> int:
    """Count CJK characters + non-space word tokens (never uses whitespace split on Chinese)."""
    cjk = len(re.findall(r"[一-龥]", text))
    other = len(re.findall(r"[A-Za-z0-9]+", text))
    return cjk + other


def looks_like_asr_noise(text: str) -> bool:
    """Keep ambient burst filtering, but count intentional local clauses separately."""
    t = "".join(text.split())
    if len(t) < 6:
        return False
    if re.search(r"(.)\1{3}", t):
        return True
    if len(t) >= 8 and sum(a == b for a, b in zip(t, t[1:])) / len(t) >= 0.20:
        return True
    if len(t) < 10:
        return False
    parts = re.split(r"然后|接着|随后|并且", t)
    if 2 <= len(parts) <= 8:
        from .instant_zh import match_instant
        # Only harmless, bounded commands qualify. No clicks, typing,
        # app launches or repeated key presses can bypass burst detection.
        if all((match_instant(p) or {}).get("kind") in ("scroll", "move_named", "annotate")
               and not looks_like_asr_noise(p) for p in parts):
            return False
    pairs = set(zip(t, t[1:]))
    return len(pairs) / (len(t) - 1) < 0.68 or len(set(t)) / len(t) < 0.45


class EarGate:
    """Stateful helper for deduplicating partial events by utterance_id / heard_seq."""

    def __init__(self) -> None:
        self.last_seq_by_utterance: dict[str, int] = {}
        self.text_by_utterance: dict[str, str] = {}

    def accept(self, ev: EarEvent) -> bool:
        """Return False for stale/duplicate heard_seq on same utterance_id."""
        prev_seq = self.last_seq_by_utterance.get(ev.utterance_id, 0)
        if ev.heard_seq and ev.heard_seq < prev_seq:
            return False
        if ev.is_final and self.text_by_utterance.get(ev.utterance_id) == ev.text and self.last_seq_by_utterance.get(ev.utterance_id, 0) >= ev.heard_seq and ev.heard_seq > 0:
            # Duplicate final with same heard_seq and same text
            if self.last_seq_by_utterance.get(ev.utterance_id, 0) == ev.heard_seq and prev_seq > 0 and self.text_by_utterance.get(ev.utterance_id) == ev.text:
                return False
        self.last_seq_by_utterance[ev.utterance_id] = max(prev_seq, ev.heard_seq)
        self.text_by_utterance[ev.utterance_id] = ev.text
        if len(self.text_by_utterance) > 256:
            for k in list(self.text_by_utterance)[:64]:
                self.text_by_utterance.pop(k, None)
                self.last_seq_by_utterance.pop(k, None)
        return True
