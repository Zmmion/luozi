"""落子 Luozi v2.0 语音意图解析与交互状态机（纯文本，无音频、无 TTS）。

本模块只做两件事：

1. ``parse_intent(text, context=...)``：把一句中文语音转写解析成结构化意图
   ``IntentResult``（stop / pause / resume / retry / correct / confirm / undo /
   new_task / continue，另有 ignore 表示语气词/未说完的碎片）。
2. ``VoiceInteractionState``：维护当前任务、交互状态、待确认、上一动作与撤销栈；
   ``apply(text) -> VoiceDecision`` 处理 VAD 碎片拼接、优先级、状态迁移，并调用
   注入的 hooks（取消/暂停/继续/纠正/确认/重试/撤销/新任务/补充指令）。
   流式接入：片段走 ``apply``，VAD 端点 / 缓冲超时走 ``flush``；纯文本完整句直接用
   ``submit``（= apply + 必要时 flush）。构造时可注入 ``parser(text, ParseContext)``
   替换规则解析器（供后续 LLM 分类器接入）。

设计约束：

* 不依赖第三方库，不播放语音。``VoiceDecision.message`` 是给悬浮窗 / 日志的
  文本反馈；``VoiceDecision.cue`` 是可选轻提示音种类（由 UI 决定是否播放）。
* 不修改 ``engine.py`` / ``qwen_client.py``；接入方式见
  ``docs/VOICE_INTERACTION.md``。
* 规则按优先级从高到低执行：否定式“不要停”守卫 → 改口/新任务 → stop →
  pause → undo → retry → （有待确认时）confirm → correct → resume → confirm →
  碎片/语气词 → 普通任务（continue）。stop/pause 是立即生效的打断指令。
"""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

__all__ = [
    "Intent",
    "IntentResult",
    "Correction",
    "ParseContext",
    "VoiceDecision",
    "VoiceHooks",
    "PendingConfirmation",
    "VoiceInteractionState",
    "STATES",
    "parse_intent",
    "normalize_text",
]


# --------------------------------------------------------------------------- #
# 枚举 / 数据结构
# --------------------------------------------------------------------------- #


class Intent(str, Enum):
    """结构化意图。值为字符串，便于 JSON / 日志直接使用。"""

    STOP = "stop"
    PAUSE = "pause"
    RESUME = "resume"
    RETRY = "retry"
    CORRECT = "correct"
    CONFIRM = "confirm"
    UNDO = "undo"
    NEW_TASK = "new_task"
    CONTINUE = "continue"
    IGNORE = "ignore"  # 语气词 / 未说完的碎片；不是用户要执行的任务


STATES = frozenset(
    {
        "idle",
        "listening",
        "planning",
        "acting",
        "paused",
        "waiting_confirmation",
        "finished",
        "stopped",
        "error",
    }
)

_WORK_STATES = frozenset({"planning", "acting", "paused", "waiting_confirmation"})
_TERMINAL_STATES = frozenset({"idle", "listening", "finished", "stopped", "error"})


@dataclass(frozen=True)
class Correction:
    """纠正信息（坐标 / 目标 / 泛化纠错）。

    ``kind``：
      * ``"move"``：方向微调。``direction`` 是**应该往哪边移**（英文 left/right/up/down），
        ``amount`` + ``unit``（``"step"`` 默认步长或 ``"px"`` 像素）给出幅度，
        ``offset_px`` 是换算后的截图/屏幕坐标增量 ``(dx, dy)``。
      * ``"target"``：目标纠正。``target`` 是“应该点/选/按的东西”，
        ``rejected_target`` 是“不要点/不是的东西”；二者可只出现一个。
      * ``"generic"``：泛化纠错（“不对”“点错了”“不行”），由引擎决定重定位/撤销/重试。
    """

    kind: str
    direction: str | None = None
    amount: float | None = None
    unit: str | None = None
    offset_px: tuple[float, float] | None = None
    target: str | None = None
    rejected_target: str | None = None
    rule: str = ""
    raw_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "direction": self.direction,
            "amount": self.amount,
            "unit": self.unit,
            "offsetPx": list(self.offset_px) if self.offset_px is not None else None,
            "target": self.target,
            "rejectedTarget": self.rejected_target,
            "rule": self.rule,
            "rawText": self.raw_text,
        }


@dataclass(frozen=True)
class IntentResult:
    """``parse_intent`` 的纯函数结果（不含状态迁移）。"""

    intent: Intent
    confidence: float
    raw_text: str
    normalized_text: str
    rule: str = ""
    reason: str = ""
    task_text: str | None = None
    correction: Correction | None = None
    undo_count: int = 0
    rejected_task: str | None = None
    incomplete: bool = False
    negated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent.value,
            "confidence": round(self.confidence, 3),
            "rawText": self.raw_text,
            "normalizedText": self.normalized_text,
            "rule": self.rule,
            "reason": self.reason,
            "taskText": self.task_text,
            "correction": self.correction.to_dict() if self.correction else None,
            "undoCount": self.undo_count,
            "rejectedTask": self.rejected_task,
            "incomplete": self.incomplete,
            "negated": self.negated,
        }


@dataclass(frozen=True)
class ParseContext:
    """解析上下文。``parse_intent`` 目前只依赖 ``pending_confirmation``，
    其余字段留给后续 LLM 分类器 / 上下文消歧使用。"""

    pending_confirmation: bool = False
    state: str = "idle"
    has_last_action: bool = False
    current_task: str | None = None


# --------------------------------------------------------------------------- #
# 文本归一化
# --------------------------------------------------------------------------- #

# 全角/半角标点与空白。NFKC 之后中文标点大多变成 ASCII，仍保留原始中文标点兜底。
_PUNCT_CHARS = " \t\r\n\u3000,，。.、!！?？;；:：~～…—－-—_/\\|'\"“”‘’()（）[]【】《》<>〈〉·•"
_PUNCT_RE = re.compile("[" + re.escape(_PUNCT_CHARS) + "]+")
_CLAUSE_SPLIT_RE = re.compile(r"[\s,，。.!！?？;；、~～]+")


def _nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def normalize_text(text: str) -> str:
    """归一化：NFKC、小写、去掉空白和标点。用于规则匹配，不用于展示任务原文。"""
    s = _nfkc(text).strip().lower()
    return _PUNCT_RE.sub("", s)


def _compact(text: str) -> str:
    return normalize_text(text)


# 句首语气词 / 应答词（可连续出现）。剥离时注意不要把“那个”“对不起”等词拆坏。
_DISC_PATTERN = (
    r"(?:"
    r"嗯哼|嗯嗯|嗯呐|好的|好滴|好嘞|好哒|好了|好吧|好呀|好啊|"
    r"好(?!像|多|久|处|奇|玩|吃|看|听|用|心|处)|"
    r"行吧|行了|行啊|行(?!动|为|业|程|李|星|人|吗|距)|"
    r"可以了|可以|"
    r"对了|对的|对(?!比|应|于|面|称|话|象|不起|错)|"
    r"是的|"
    r"那好吧|那好|那行|那就|那么|那(?!个|些|边|里|样|时|是|么|儿|天|晚)|"
    r"呃|额|啊|哦|噢|喔|诶|哎|喂|哎呀|哎哟|恩|嗯|okay|ok)"
)

# 紧凑文本（标点已被删掉）里连续剥离句首语气词。
_DISCOURSE_RE = re.compile("^(?:" + _DISC_PATTERN + ")+")

# 保留标点的原文里剥离句首语气词（用于任务原文 / 新任务文本）。
_RAW_DISCOURSE_RE = re.compile(
    r"^(?:(?:" + _DISC_PATTERN + r")[\s,，。.!！?？;；:：、~～\-]*)+",
    re.IGNORECASE,
)

# 句尾软语气词 / 客套尾巴（“吧/啊/呀/就好了/好吗”等）。注意不剥离“了”，
# 因为“算了/不要了/不做了”的“了”承载语义。
_SOFT_PARTICLE_RE = re.compile(r"(?:吧|啊|呀|嘛|哦|哈|呗|啦|咯|喽|嘞|滴|呐)+$")
_SOFT_TAIL_RE = re.compile(
    r"(?:就行了?|就好了?|就可以了?|就行|就好|就可以|好吗|行吗|可以吗)+$"
)


def _strip_discourse(norm: str) -> str:
    m = _DISCOURSE_RE.match(norm)
    return norm[m.end():] if m else norm


def _trim_soft(s: str) -> str:
    """去掉句尾软语气词。若会清空整句则保留原样（例如“可以吗”）。"""
    cur = s
    for _ in range(3):
        nxt = _SOFT_TAIL_RE.sub("", cur)
        nxt = _SOFT_PARTICLE_RE.sub("", nxt)
        if not nxt or nxt == cur:
            break
        cur = nxt
    return cur


def _clean_task_text(raw: str) -> str:
    """保留标点的任务原文：去句首语气词、首尾标点/空白，压缩多余空白。"""
    s = _nfkc(raw).strip()
    s = _RAW_DISCOURSE_RE.sub("", s, count=1).strip()
    s = re.sub(r"\s+", " ", s)
    return s.strip(" \t\r\n,，。.!！?？;；:：、~～-")


def _clean_new_task(raw: str) -> str | None:
    """清洗“改口 / 重新开始”后面的新任务文本；为空则返回 None。"""
    t = _nfkc(raw or "").strip()
    t = re.sub(r"^[\s,，。.!！?？;；:：、~～\-]+", "", t)
    # “改口吧，打开设置” / “新任务是打开设置”之类：去掉开头连接词与语气词
    for _ in range(3):
        nxt = re.sub(
            r"^(?:(?:吧|啊|呀|嘛|哦|哈|呗|啦|咯|喽|呢|了|是|就是|改成|改为|换成|为)[\s,，。.!！?？;；:：、~～\-]*)+",
            "",
            t,
        )
        if nxt == t:
            break
        t = nxt
    t = re.sub(r"\s+", " ", t).strip(" \t\r\n,，。.!！?？;；:：、~～-")
    # 只剩语气词/标点时视为“没有给出新任务文本”
    if not t or re.fullmatch(r"[吧啊呀嘛哦哈呗啦咯喽呢了\s,，。.!！?？;；:：、~～\-]+", t):
        return None
    return t


# 中文数字 → int（支持 0~999 的常见口语写法：五、十二、二十五、一百、两）。
_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_NUM_CHARS = "一二两三四五六七八九十百"
_NUM_TOKEN = r"(?:\d+|[一二两三四五六七八九十百]+)"


def _num_to_int(token: str) -> int:
    token = (token or "").strip()
    if not token:
        return 0
    if token.isdigit():
        return int(token)
    total, cur = 0, 0
    for ch in token:
        if ch in _CN_DIGITS:
            cur = _CN_DIGITS[ch]
        elif ch == "十":
            total += (cur or 1) * 10
            cur = 0
        elif ch == "百":
            total += (cur or 1) * 100
            cur = 0
        else:
            return 0
    return total + cur


# --------------------------------------------------------------------------- #
# 确认 / 肯定应答词表（“对/好/行/是的/没错/就是这个/确定/嗯嗯/OK…”）
# --------------------------------------------------------------------------- #

# 强肯定词：单独出现即表示肯定（有待确认时确认，无待确认时只是 ack）。
_CONFIRM_STRONG = [
    "好的", "好滴", "好嘞", "好哒", "好吧", "好呀", "好啊", "好了", "好",
    "行吧", "行了", "行啊", "行的", "行",
    "可以了", "可以呀", "可以的", "可以",
    "没错没错", "没错的", "没错", "是的没错", "是呀", "是啊", "是的", "是",
    "对呀", "对啊", "对的", "对对对", "对对", "对",
    "没问题", "没毛病", "确定", "确认无误", "确认执行", "确认", "同意", "批准",
    "嗯嗯", "恩恩",
    "就是这个", "就是它", "就这个", "就它", "就这样吧", "就这样",
    "这么办", "这么干", "照做", "照着做", "按你说的做", "按你说的来", "听你的",
    "当然可以", "当然", "必须的",
    "okay", "ok", "yes", "yeah", "yep", "sure",
]

# 连接词：不能单独构成肯定，但可以跟强肯定词连用（“对，就是这个”）。
_CONFIRM_LINK = [
    "的", "呀", "啊", "吧", "啦", "了", "嘛", "哦", "哈",
    "对的", "对", "好", "行", "可以", "是", "没错",
    "就是这样", "就这样", "就这个", "就是这个", "就是它",
    "这么办", "这么干", "都行", "也可以", "没问题", "可以的", "好的",
    "听你的", "按你说的做", "按你说的来",
]

# 语气词：没有待确认时是 filler；有待确认时单独出现算“弱确认”，会先缓冲等更多碎片。
_CONFIRM_WEAK = ["嗯", "恩", "呃", "额", "啊", "哦", "噢", "喔", "诶", "哎", "喂", "嗯哼"]

# 仅在“有待确认”时才当作确认的词（“对，继续” / “好，点它” / “应该是这个”）。
_PENDING_STRONG_EXTRA = [
    "不对就是这个", "不对就是它", "不对是这个", "不对是它",
    "应该是这个", "应该是的",
    "继续执行", "继续做", "继续吧", "继续", "开始吧", "开始", "执行吧", "执行",
    "点这个", "点那个", "点它", "点吧", "点这里", "就点它", "就点这个", "选它", "选这个", "按它", "按这个",
]
_PENDING_WEAK_EXTRA = [
    "这个", "那个", "它", "这里", "那里", "就是", "应该是", "应该吧", "应该",
    "大概是", "大概吧", "大概", "差不多", "随便", "你决定", "嗯哼", "额",
    "可以吧", "行吧", "好吧",
]


def _build_confirm_tokens(pending: bool) -> tuple[dict[str, str], int]:
    """构造“词 → 强度”的词表（最长匹配用）。"""
    tokens: dict[str, str] = {}
    for w in _CONFIRM_LINK:
        tokens[w] = "weak"
    for w in _CONFIRM_WEAK:
        tokens[w] = "weak"
    for w in _CONFIRM_STRONG:
        tokens[w] = "strong"
    if pending:
        for w in _PENDING_WEAK_EXTRA:
            tokens.setdefault(w, "weak")
        for w in _PENDING_STRONG_EXTRA:
            tokens[w] = "strong"
    # 兼容紧凑文本里大小写已被 lower 的情况
    for w in list(tokens):
        tokens[w.lower()] = tokens[w]
    return tokens, max(len(w) for w in tokens)


_CONFIRM_BASE = _build_confirm_tokens(False)
_CONFIRM_PENDING = _build_confirm_tokens(True)


def _confirm_kind(text: str, pending: bool) -> str | None:
    """把整句切分成确认词。返回 ``"strong"`` / ``"weak"`` / ``None``。

    必须整句都由确认词组成；只要有一个强肯定词即为 strong。
    这样“不要保存”“不是这个”“打开设置”不会被误判成 confirm。
    """
    if not text:
        return None
    tokens, max_len = _CONFIRM_PENDING if pending else _CONFIRM_BASE
    pos, strong = 0, False
    n = len(text)
    while pos < n:
        matched = None
        for size in range(min(max_len, n - pos), 0, -1):
            cand = text[pos:pos + size]
            if cand in tokens:
                matched = cand
                break
        if matched is None:
            return None
        if tokens[matched] == "strong":
            strong = True
        pos += len(matched)
    return "strong" if strong else "weak"


# --------------------------------------------------------------------------- #
# stop / pause / guard 规则
# --------------------------------------------------------------------------- #

# 否定式“不要停/别停/不要暂停/不要取消”：语义是继续，不是 stop。
# 只匹配整句，避免把“不要取消订单”之类的任务内容误判。
_NEG_STOP_GUARD_RE = re.compile(
    r"^(?:千万|一定|可|请|先|千万要|可千万)?"
    r"(?:不要|别|不能|不许|不准|不用|莫)(?:再)?"
    r"(?:停(?:下来|下|住|止)?|停手|暂停|取消|终止|停|算了)"
    r"(?:了|啊|呀|吧|哦|嘛|哈|好吗|行吗|可以吗)*"
    r"(?:(?:继续|接着)(?:做|来|干|干活|执行|吧|啊|呀|了)?|就行|就好|好了|好啦|吧|啊|呀|了|哦|嘛|哈)*$"
)

_STOP_PATTERNS = [
    # “停/停下/停下来/停住/停止/停手/停停停/打住/住手”；“停一下/停一停”归 pause
    r"停(?:下|下来|住|止|手)?(?:了|吧|啊|呀)?",
    r"停止(?:执行|操作|运行|任务|监听)",
    r"停停停+|打住|住手|停手",
    r"先停(?:下|住)?(?:了|吧)?",
    # “别动/不要动/别乱动/不要动它”，但不匹配“不要动那个文件”
    r"(?:别|不要|不许|不准|别再|不要乱|别乱|别给我|不要给我|不用)(?:乱)?动(?:了|手|鼠标|它)?",
    r"(?:别|不要)(?:再)?(?:别|不要)+",
    # “算了”开头的整句（“算了不做了”“算了我自己来”）；“打算了解…”不会命中
    r"算了.*",
    r"就算了(?:吧|啊|呀)?",
    # 否定式取消（没有具体对象的“不要了/不做了”）；“不要保存了/不点了”等不在此列
    r"不要(?:了|啦|吧)|不用(?:了|啦|吧)|不必了|不需要了",
    r"不做了|不弄了|不搞了|不点了|不看了|不玩了|不试了|不学了|不干了|不写了|不打了|不去了|"
    r"不想做了|不想弄了|不想搞了|我不想做了|我不做了|我不想弄了",
    r"不用做了|不用弄了|不用点了|不用继续了|不用再做了|不用再弄了|不用再点了|不用再继续了|不用管了",
    # “取消/取消任务/取消操作”，但不匹配“取消勾选/取消静音/取消订单”
    r"取消(?:任务|操作|执行|当前任务|掉|一下|掉吧)?",
    # “别做了/别点了/别再继续了…”（“别点那个”不在此列）
    r"别做了|别弄了|别搞了|别点了|别继续了|别再做了|别再弄了|别再点了|别再继续了|别忙了|别执行了|别操作了|"
    r"别再操作了|别继续做了|别继续弄了|别搞了",
    r"不要做了|不要弄了|不要搞了|不要点了|不要继续了|不要再做了|不要再弄了|不要再点了|不要再继续了|"
    r"不要执行了|不要操作了|不要继续做了|不要继续弄了",
    r"不要这样(?:了|子)?|别这样(?:了|子)?",
    r"结束|结束任务|终止|终止任务|终止执行|退出任务|停止监听|关闭任务|停止任务|任务取消",
    r"stop|cancel|abort|quit|halt",
]
_STOP_RE = re.compile("^(?:" + "|".join(_STOP_PATTERNS) + ")$")

_PAUSE_PATTERNS = [
    r"暂停(?:一下下|一下子|一下|任务|执行|当前任务|当前操作)?",
    r"先暂停(?:一下)?|暂停暂停",
    r"停一下|先停一下|停一停|先停一停|停停|先停停",
    r"等|等一下|等一下下|等一等|等等|等会儿|等一会儿|等一会|等会|先等一下|先等等|先等会儿",
    r"稍等|稍等一下|稍等片刻|稍等一会|稍等一会儿",
    r"慢着|慢一点|慢点儿|慢点",
    r"先别动|先别急|别急|别着急|不要急|不要着急|别慌|不要慌",
    r"缓一下|缓一缓|歇一下|歇一会|歇一会儿|休息一下|先歇一下",
    r"wait|holdon|hold|pause",
]
_PAUSE_RE = re.compile("^(?:" + "|".join(_PAUSE_PATTERNS) + ")$")


def _is_stop(nfkc_raw: str, core: str, ct: str) -> bool:
    """整句 stop 判断 + 分句 stop 判断（“不要保存，算了”里的“算了”也算）。"""
    if _STOP_RE.fullmatch(ct) or _STOP_RE.fullmatch(core):
        return True
    # ASR 常常不带标点：“不要保存算了”=“不要保存，算了” → 放弃任务。
    # “打算了解…”不以“算了”结尾，不会被误伤。
    if ct.endswith("算了") or ct.endswith("算了吧"):
        return True
    for clause in _CLAUSE_SPLIT_RE.split(nfkc_raw):
        c_norm = _compact(clause)
        if not c_norm:
            continue
        c_ct = _trim_soft(_strip_discourse(c_norm))
        if c_ct and _STOP_RE.fullmatch(c_ct):
            return True
    return False


def _is_pause(nfkc_raw: str, ct: str) -> bool:
    if _PAUSE_RE.fullmatch(ct):
        return True
    for clause in _CLAUSE_SPLIT_RE.split(nfkc_raw):
        c_norm = _compact(clause)
        if not c_norm:
            continue
        c_ct = _trim_soft(_strip_discourse(c_norm))
        if c_ct and _PAUSE_RE.fullmatch(c_ct):
            return True
    return False


# --------------------------------------------------------------------------- #
# undo / retry / resume 规则
# --------------------------------------------------------------------------- #

_UNDO_VERB = r"(?:撤销|撤回|撤消|回退|退回|undo)"
_UNDO_SIMPLE_RE = re.compile(r"^(?:上一步|返回上一步|回到上一步|退回上一步|返回上一步骤|返回上一操作)$")
_UNDO_RE = re.compile(
    _UNDO_VERB +
    r"(?:一下|下)?(?:刚才的?|刚刚的?|上一次的?|上一步的?|上一步骤的?)?"
    r"(?:那一步|那一下|操作|动作|步骤|输入|修改|更改|改动|点击|命令|指令|上一步|上一步骤)?(?:吧|一下)?$"
)
_UNDO_COUNT_RE = re.compile(
    r"^(?:撤销|撤回|撤消|回退|退回|undo)(?:刚才的?|刚刚的?|上一步的?)?(?:那)?"
    r"(?P<count>" + _NUM_TOKEN + r")(?:步|下|个)(?:操作|动作|步骤)?$"
)


def _match_undo(ct: str) -> int | None:
    m = _UNDO_COUNT_RE.fullmatch(ct)
    if m:
        n = _num_to_int(m.group("count"))
        if n > 0:
            return min(n, 20)
    if _UNDO_RE.fullmatch(ct) or _UNDO_SIMPLE_RE.fullmatch(ct):
        return 1
    return None


_RETRY_MEASURE = r"(?:一下|一次|一遍|一回|下|次)"
_RETRY_VERB = (
    r"(?:retry|重新点击|重新点|重试|重新试|重新尝试|再尝试|再试|重新来|重来|再来|"
    r"重新做|重做|重新执行|再执行|再操作|再弄|再做|再点)"
)
_RETRY_RE = re.compile(r"^(?P<base>" + _RETRY_VERB + r")(?P<measure>" + _RETRY_MEASURE + r")?$")
# 这些短形式可能被 VAD 切成“再来”+“一次”，先缓冲等后续碎片或 flush。
_RETRY_SOFT_BASES = frozenset({"再来", "再试", "重新来", "重来", "重新做", "重做", "再点", "重新点", "重新点击", "再做", "再弄", "再操作"})


def _match_retry(ct: str) -> bool | None:
    """返回 None 表示不是 retry；True 表示需要缓冲（可能还有“一次/一遍”）；False 表示完整。"""
    m = _RETRY_RE.fullmatch(ct)
    if not m:
        return None
    if m.group("measure"):
        return False
    return m.group("base") in _RETRY_SOFT_BASES


_RESUME_RE = re.compile(
    r"^(?:"
    r"继续(?:了)?(?:执行|做|干活|干活儿|干|弄|来|进行)?(?:当前任务|刚才的任务|刚才的|之前的任务|之前任务|任务)?"
    r"|接着(?:继续|做|来|干活|干活儿|干|弄)?(?:刚才的任务|刚才的|之前任务|任务)?"
    r"|恢复(?:执行|任务|继续|运行)?"
    r"|往下(?:做|进行|继续)?"
    r"|开始(?:执行|做|干活|干活儿)?"
    r"|goon|resume|continue"
    r")$"
)


# --------------------------------------------------------------------------- #
# 方向 / 目标纠正规则
# --------------------------------------------------------------------------- #

_DIR_CHAR_TO_CODE = {"左": "left", "右": "right", "上": "up", "下": "down"}
_OPPOSITE_DIR = {"左": "右", "右": "左", "上": "下", "下": "上"}
_DIR_VECTOR = {"left": (-1.0, 0.0), "right": (1.0, 0.0), "up": (0.0, -1.0), "down": (0.0, 1.0)}
_DIR_LABEL = {"left": "左", "right": "右", "up": "上", "down": "下"}

# “太靠右了/太左了/有点偏左/稍微偏上” → 往反方向移。
_COMPARATOR_RE = re.compile(
    r"^(?:太|过于|有点|有些|稍微有点|稍微偏|稍微太)(?:靠|偏|向)?(?P<d>[左右上下])(?:边|面|侧|方)?"
    r"(?:了)?(?:一点|一点点|一些|太多|多了|过|过头了|过头|过了)?$"
)
# “偏右了/偏右太多/偏右过头了” → 往反方向移；“偏右一点”仍按指令往右。
_BIAS_OVER_RE = re.compile(
    r"^(?:偏|偏向)(?P<d>[左右上下])(?:边|面|侧|方)?(?:了|太多|多了|过头了|过头|过了|了一点|了一些)$"
)
# “右多了/上过头了/左偏多了” → 往反方向移。
_OVER_RE = re.compile(
    r"^(?:再)?(?P<d>[左右上下])(?:边|面|侧|方)?(?:太多|多了|过头了|过头|过了头|过了|过|偏多了|多了点|太过了)$"
)
_OVER_TAIL_RE = re.compile(r"^(?:太多|多了|过头了|过头|过了头|过了|过|偏多了|多了点|太过了)$")

_EXPLICIT_DIR_RE = re.compile(
    r"^(?:再|稍微|稍稍|再稍微)?(?:往|向|朝|靠|偏)(?P<d>[左右上下])(?:边|面|侧|方)?"
    r"(?:再|稍微|稍稍)?(?P<verb>移|挪|调|偏|走|去|拉|推|抬|提|降|滚|按|拨)?(?P<tail>.*)$"
)
_BARE_DIR_RE = re.compile(
    r"^(?P<d>[左右上下])(?:边|面|侧|方)?(?:再|稍微|稍稍)?"
    r"(?P<verb>移|挪|调|偏|走|去|拉|推|抬|提|降|滚)?(?P<tail>.*)$"
)
_DIR_LEAD_RE = re.compile(
    r"^(?:不对|不是|错了|点错了|弄错了|搞错了|选错了|不对不对|不不不|不不)(?:啊|呀|吧|了)?"
    r"(?:应该|应当|应)?(?:是|要|点|选|按)?"
)


def _parse_amount_tail(tail: str) -> tuple[float, str] | None:
    """解析“一点/一点点/一些/一下/50像素/五十/50”等幅度尾巴。"""
    t = tail.strip()
    if not t:
        return None
    m = re.fullmatch(r"(?P<num>\d+)(?:个)?(?:像素|px|格)?", t)
    if m:
        return float(int(m.group("num"))), "px"
    m = re.fullmatch(r"(?P<num>[一二两三四五六七八九十百]+)(?:个)?(?:像素|px|格)", t)
    if m:
        return float(_num_to_int(m.group("num"))), "px"
    m = re.fullmatch(r"(?P<num>[一二两三四五六七八九十百]+)", t)
    if m:
        return float(_num_to_int(m.group("num"))), "px"
    if re.fullmatch(r"(?:一点点?|一点儿?|一点|点儿?|一些|一下|点|些)", t):
        return 1.0, "step"
    if re.fullmatch(r"(?:就行|就好|就可以|行了?|好了?)", t):
        return 1.0, "step"
    return None


def _move_correction(
    dir_char: str,
    amount: float,
    unit: str,
    step_px: float,
    raw: str,
    *,
    rule: str,
    incomplete: bool,
    confidence: float,
) -> Correction:
    direction = _DIR_CHAR_TO_CODE[dir_char]
    dx, dy = _DIR_VECTOR[direction]
    dist = float(amount) * (float(step_px) if unit == "step" else 1.0)
    return Correction(
        kind="move",
        direction=direction,
        amount=float(amount),
        unit=unit,
        offset_px=(dx * dist, dy * dist),
        rule=rule,
        raw_text=raw,
    )


def _direction_correction(s: str, step_px: float, raw: str) -> dict[str, Any] | None:
    """在 ct（已去句首语气词和句尾软语气词）上尝试方向纠正。"""
    if not s:
        return None
    m = _COMPARATOR_RE.fullmatch(s)
    if m:
        d = _OPPOSITE_DIR[m.group("d")]
        return {
            "correction": _move_correction(d, 1.0, "step", step_px, raw, rule="correct.move.too_far", incomplete=False, confidence=0.9),
            "incomplete": False,
            "rule": "correct.move.too_far",
            "confidence": 0.9,
            "reason": "位置偏了，往反方向微调",
        }
    m = _BIAS_OVER_RE.fullmatch(s)
    if m:
        d = _OPPOSITE_DIR[m.group("d")]
        return {
            "correction": _move_correction(d, 1.0, "step", step_px, raw, rule="correct.move.bias_over", incomplete=False, confidence=0.88),
            "incomplete": False,
            "rule": "correct.move.bias_over",
            "confidence": 0.88,
            "reason": "位置偏了，往反方向微调",
        }
    m = _OVER_RE.fullmatch(s)
    if m:
        d = _OPPOSITE_DIR[m.group("d")]
        return {
            "correction": _move_correction(d, 1.0, "step", step_px, raw, rule="correct.move.over", incomplete=False, confidence=0.88),
            "incomplete": False,
            "rule": "correct.move.over",
            "confidence": 0.88,
            "reason": "移动过头了，往反方向微调",
        }
    m = _EXPLICIT_DIR_RE.fullmatch(s)
    if m:
        d, tail = m.group("d"), m.group("tail")
        if tail == "":
            return _move_result(d, 1.0, "step", step_px, raw, rule="correct.move.direction", incomplete=True, confidence=0.92)
        if _OVER_TAIL_RE.fullmatch(tail):
            return _move_result(_OPPOSITE_DIR[d], 1.0, "step", step_px, raw, rule="correct.move.over", incomplete=False, confidence=0.9)
        amt = _parse_amount_tail(tail)
        if amt is not None:
            return _move_result(d, amt[0], amt[1], step_px, raw, rule="correct.move.direction", incomplete=False, confidence=0.95)
        return None
    m = _BARE_DIR_RE.fullmatch(s)
    if m:
        d, tail = m.group("d"), m.group("tail")
        # 单个“上/下”太像“上传/下载/上面”的开头：留给碎片缓冲，不单独当纠正。
        if len(s) == 1 and d in "上下":
            return None
        if tail == "":
            # “右边/右移/左”等：方向明确但没说幅度 → 可缓冲，flush 时按默认步长执行。
            return _move_result(d, 1.0, "step", step_px, raw, rule="correct.move.direction", incomplete=True, confidence=0.88)
        if _OVER_TAIL_RE.fullmatch(tail):
            return _move_result(_OPPOSITE_DIR[d], 1.0, "step", step_px, raw, rule="correct.move.over", incomplete=False, confidence=0.9)
        amt = _parse_amount_tail(tail)
        if amt is not None:
            return _move_result(d, amt[0], amt[1], step_px, raw, rule="correct.move.direction", incomplete=False, confidence=0.93)
        return None
    return None


def _move_result(
    dir_char: str,
    amount: float,
    unit: str,
    step_px: float,
    raw: str,
    *,
    rule: str,
    incomplete: bool,
    confidence: float,
) -> dict[str, Any]:
    corr = _move_correction(dir_char, amount, unit, step_px, raw, rule=rule, incomplete=incomplete, confidence=confidence)
    return {
        "correction": corr,
        "incomplete": incomplete,
        "rule": rule,
        "confidence": confidence,
        "reason": "方向微调：" + _DIR_LABEL[corr.direction or "right"],
    }


# 点击/选择动词（避免把“按钮/选项”里的“按/选”当动词拆开）。
# 注意不要把单字“动/弄”算进来：“不要勾选自动更新”里的“自动”会被拆成“自”+“动”+“更新”。
_CLICK_VERB = r"(?:点击|单击|双击|选中|选择|勾选|打开|关闭|点|按(?!钮)|选(?!项)|碰)"

_NOT_X_IS_Y_RE = re.compile(
    r"^不是(?P<old>.+?)(?:而)?(?:应该)?(?:是|点击|点|按(?!钮)|选(?!项)|要)(?P<new>.+)$"
)
_NOT_X_IS_Y_2_RE = re.compile(
    r"^(?:不对|错了|点错了|弄错了|搞错了|选错了|按错了|不对不对)(?:了|啊|呀|吧)?"
    r"(?:应该)?(?:就是|是|点击|点|按(?!钮)|选(?!项)|改点|改选|换点|换成)(?P<new>.+)$"
)
_SHOULD_BE_RE = re.compile(
    r"^(?:应该|应当|应)(?:该)?(?:是|就是|点击|点|按(?!钮)|选(?!项)|用|要)(?P<new>.+)$"
)
_SHOULD_BE_2_RE = re.compile(
    r"^(?:改点|改选|改按|换点|换选|换成|要的是|我要的是|我说的是|我指的是|指的是|说的是)(?P<new>.+)$"
)
_NEG_X_CLICK_Y_RE = re.compile(
    r"^(?:不要|别|不许|不准|不用|别再)(?:再)?(?:去)?"
    + _CLICK_VERB + r"(?P<old>.+?)(?:了)?(?:而)?(?:应该|要|改|改点|改选|应该点|应该选)?"
    + _CLICK_VERB + r"(?P<new>.+)$"
)
_NEG_X_SHOULD_Y_RE = re.compile(
    r"^(?:不要|别|不许|不准|不用)(?:再)?(?:去)?" + _CLICK_VERB + r"(?P<old>.+?)(?:了)?(?:应该|要|改)?是(?P<new>.+)$"
)
_I_MEAN_NOT_RE = re.compile(
    r"^(?:我指|我说|我要|我想|我讲|我)(?:指的|说的|要的|点的|讲的|的)?不是(?P<old>.+)$"
)
_I_MEAN_NOT_X_IS_Y_RE = re.compile(
    r"^(?:我指|我说|我要|我想|我讲|我)(?:指的|说的|要的|点的|讲的|的)?不是(?P<old>.+?)"
    r"(?:而)?(?:应该)?(?:是|点击|点|按(?!钮)|选(?!项)|要)(?P<new>.+)$"
)
_NOT_X_RE = re.compile(r"^不是(?P<old>.+)$")

_GENERIC_CORRECT_RE = re.compile(
    r"^(?:你|你们|你刚才|刚刚|你刚刚)?"
    r"(?:点错了?|弄错了?|搞错了?|选错了?|按错了?|填错了?|输错了?|做错了?|"
    r"不对(?:不对)?|错|不行|不可以|不好|不妥|不应该)(?:了|啊|呀|吧|的)?$"
)
_NOT_REPLY_RE = re.compile(r"^(?:不是|没有|没)(?:的|吧|啊|呀|哦|呢|嘛|啦)?$")
_GENERIC_OLD = frozenset({"这样", "那样", "这么", "那么", "这么做", "那样做", "这样子", "那样子", "这么样"})


def _match_correction(
    nfkc_raw: str, norm: str, core: str, ct: str, step_px: float
) -> dict[str, Any] | None:
    """返回 {correction, incomplete, rule, confidence, reason} 或 None。"""
    # 1) 方向：允许前面带“不对，/不是，/点错了，”等纠错引导词。
    res = _direction_correction(ct, step_px, nfkc_raw)
    if res is not None:
        return res
    m = _DIR_LEAD_RE.match(ct)
    if m:
        rest = ct[m.end():]
        res = _direction_correction(rest, step_px, nfkc_raw)
        if res is not None:
            return res

    def target(new: str | None, old: str | None, rule: str, confidence: float = 0.93) -> dict[str, Any] | None:
        new = (new or "").strip(" ，,。.!！?？;；:：、~～-") or None
        old = (old or "").strip(" ，,。.!！?？;；:：、~～-") or None
        if new is None and old is None:
            return None
        corr = Correction(kind="target", target=new, rejected_target=old, rule=rule, raw_text=nfkc_raw)
        return {
            "correction": corr,
            "incomplete": False,
            "rule": rule,
            "confidence": confidence,
            "reason": "纠正目标",
        }

    # 2) 目标纠正：先看“不是 X（而是/应该是/要）Y”“不要点 X，点 Y”这类两部分句式。
    m = _NOT_X_IS_Y_RE.fullmatch(ct)
    if m:
        return target(m.group("new"), m.group("old"), "correct.target.not_x_is_y")
    m = _NOT_X_IS_Y_2_RE.fullmatch(ct)
    if m:
        return target(m.group("new"), None, "correct.target.should_be")
    m = _NEG_X_CLICK_Y_RE.fullmatch(ct)
    if m:
        return target(m.group("new"), m.group("old"), "correct.target.dont_click_x_click_y", 0.95)
    m = _NEG_X_SHOULD_Y_RE.fullmatch(ct)
    if m:
        return target(m.group("new"), m.group("old"), "correct.target.dont_click_x_click_y", 0.94)
    m = _I_MEAN_NOT_X_IS_Y_RE.fullmatch(ct)
    if m:
        return target(m.group("new"), m.group("old"), "correct.target.not_x_is_y")
    m = _I_MEAN_NOT_RE.fullmatch(ct)
    if m:
        return target(None, m.group("old"), "correct.target.not_x")
    # “不是的/不是吧/不是/没有…”是泛化否定应答（可能还没说完），不能把“的/吧”当成目标。
    if _NOT_REPLY_RE.fullmatch(ct):
        return {
            "correction": Correction(kind="generic", rule="correct.generic.negative", raw_text=nfkc_raw),
            "incomplete": True,
            "rule": "correct.generic.negative",
            "confidence": 0.8,
            "reason": "否定应答，可能还有后续",
        }
    m = _NOT_X_RE.fullmatch(ct)
    if m:
        old = m.group("old")
        if old in _GENERIC_OLD:
            return {
                "correction": Correction(kind="generic", rejected_target=old, rule="correct.generic.not_so", raw_text=nfkc_raw),
                "incomplete": False,
                "rule": "correct.generic.not_so",
                "confidence": 0.9,
                "reason": "泛化纠错（不是这样）",
            }
        return target(None, old, "correct.target.not_x")
    m = _SHOULD_BE_RE.fullmatch(ct)
    if m:
        return target(m.group("new"), None, "correct.target.should_be")
    m = _SHOULD_BE_2_RE.fullmatch(ct)
    if m:
        return target(m.group("new"), None, "correct.target.should_be")

    # 3) 泛化纠错：“不对/点错了/不行/不是的/没有…”。
    if _GENERIC_CORRECT_RE.fullmatch(ct):
        return {
            "correction": Correction(kind="generic", rule="correct.generic", raw_text=nfkc_raw),
            "incomplete": False,
            "rule": "correct.generic",
            "confidence": 0.92,
            "reason": "泛化纠错",
        }
    if re.fullmatch(r"不+", ct):
        return {
            "correction": Correction(kind="generic", rule="correct.generic.no", raw_text=nfkc_raw),
            "incomplete": len(ct) == 1,
            "rule": "correct.generic.no",
            "confidence": 0.85,
            "reason": "否定应答",
        }
    return None


# --------------------------------------------------------------------------- #
# 新任务 / 改口规则
# --------------------------------------------------------------------------- #

_NEW_TASK_TRIGGERS = [
    "给你个新任务", "换个新任务", "换个任务", "换一个任务", "换个目标", "换个事做", "换件事做", "换目标", "换任务",
    "重新开始", "重新来过", "新任务",
    "改口", "改主意", "改变主意",
]
_NEW_TASK_TRIGGER_RE = "|".join(re.escape(t) for t in sorted(_NEW_TASK_TRIGGERS, key=len, reverse=True))
_NEW_TASK_PREFIX_TOKENS = [
    "嗯哼", "嗯嗯", "好的", "好滴", "好嘞", "好哒", "好了", "好吧", "好", "行吧", "行了", "行",
    "可以", "对的", "对了", "对", "是的", "那好吧", "那好", "那行", "那就", "那么", "那",
    "呃", "额", "啊", "哦", "噢", "喔", "诶", "哎", "喂", "哎呀", "哎哟", "恩", "嗯", "okay", "ok",
]
_NEW_TASK_PREFIX_RE = (
    r"[\s,，。.!！?？;；:：、~～\-]*(?:(?:"
    + "|".join(re.escape(t) for t in sorted(_NEW_TASK_PREFIX_TOKENS, key=len, reverse=True))
    + r")[\s,，。.!！?？;；:：、~～\-]*)*"
)

_RAW_REDIRECT_RE = re.compile(
    r"^" + _NEW_TASK_PREFIX_RE +
    # 必须带“让你/叫你/要你”才按“改口换任务”处理；
    # 否则“不是那个，是右边那个”会被留给目标纠正（correct.target）。
    r"(?P<neg>不是|我不是|不是叫|不是让)(?P<obj>让你去做|叫你去|要你去做|让你去|让你|叫你|要你)"
    r"(?P<old>.+?)[\s,，。.!！?？;；:：、~～]*(?:而是|是)"
    r"(?P<obj2>让你去做|叫你去|要你去做|让你去|让你|叫你|要你)?(?P<task>.+)$",
    re.IGNORECASE | re.DOTALL,
)

_RAW_NEW_TASK_RE = re.compile(
    r"^" + _NEW_TASK_PREFIX_RE +
    r"(?:(?:算了|那算了|不要了|不做了)[\s,，。.!！?？;；:：、~～\-]*)?"
    r"(?P<trigger>(?:我)?(?:" + _NEW_TASK_TRIGGER_RE + r"))"
    r"(?P<task>.*)$",
    re.IGNORECASE | re.DOTALL,
)

_COMPACT_NEW_TASK_RE = re.compile(
    r"^(?:(?:算了|那算了|不要了|不做了))?(?P<trigger>(?:我)?(?:" + _NEW_TASK_TRIGGER_RE + r"))(?P<task>.*)$"
)


def _match_new_task(nfkc_raw: str, norm: str, core: str) -> IntentResult | None:
    """改口 / 重新开始 / “不是让你 X，是让你 Y”。"""
    m = _RAW_REDIRECT_RE.match(nfkc_raw)
    if m:
        task = _clean_new_task(m.group("task"))
        if task:
            old = _clean_new_task(m.group("old")) or None
            return IntentResult(
                Intent.NEW_TASK, 0.96, nfkc_raw, norm,
                rule="new_task.redirect", reason="用户改口：旧任务作废，换成新任务",
                task_text=task, rejected_task=old,
            )
    m = _RAW_NEW_TASK_RE.match(nfkc_raw)
    if m:
        task = _clean_new_task(m.group("task"))
        return IntentResult(
            Intent.NEW_TASK, 0.96, nfkc_raw, norm,
            rule="new_task.trigger", reason="用户改口/重新开始",
            task_text=task,
        )
    # 紧凑兜底（例如原文里语气词与触发词之间夹了奇怪符号）。
    m = _COMPACT_NEW_TASK_RE.fullmatch(core)
    if m:
        task = _clean_new_task(m.group("task"))
        return IntentResult(
            Intent.NEW_TASK, 0.94, nfkc_raw, norm,
            rule="new_task.trigger.compact", reason="用户改口/重新开始",
            task_text=task,
        )
    return None


# --------------------------------------------------------------------------- #
# 碎片 / 否定约束 / 普通任务
# --------------------------------------------------------------------------- #

# 单独说这些时视为“没说完/语气词”，缓冲着等下一片或 flush；
# 不要当 stop（“不要”+“保存”要能拼成“不要保存”），也不要直接当任务。
_FRAGMENT_WORDS = [
    "这个", "那个", "它", "这", "那", "这里", "那里", "就是", "就", "应该", "应该是", "应",
    "往", "向", "朝", "靠", "偏", "再", "稍微", "稍稍",
    "一点", "一点点", "一点儿", "点儿", "一些", "一下", "一次", "一遍", "一回", "下", "上",
    "面", "边", "侧", "方", "个", "点", "些", "次", "遍", "回", "里", "儿",
    "别", "不要", "不用", "不必", "不许", "不准", "不能", "重新", "改", "换", "把", "给",
    "然后", "还有", "另外", "先", "请", "麻烦", "帮我", "我", "你", "还", "也", "先",
    "嗯", "恩", "呃", "额", "啊", "哦", "噢", "喔", "诶", "哎", "喂", "嗯哼",
]
# 只做“整词”匹配，不做任意拼接：否则“点”+“它”会被当成碎片，“点它/点这个”这类
# 真实指令就无法进入 continue / pending-confirm。重复语气词由 _FILLER_RE 处理。
_FRAGMENT_RE = re.compile(
    "^(?:" + "|".join(re.escape(w) for w in sorted(_FRAGMENT_WORDS, key=len, reverse=True)) + ")$"
)
_FILLER_RE = re.compile(r"^(?:嗯哼|嗯|恩|呃|额|啊|哦|噢|喔|诶|哎|喂)+$")
_MOVE_FRAGMENT_RE = re.compile(
    r"^(?:移|挪|调|偏|走|去|拉|推|抬|提|降|滚)(?:一点|一点点|一点儿|点儿|一些|一下|点|些)?$"
)
# “不要/别/不用…”开头的否定祈使句：是任务约束（“不要保存”“不要动那个文件”），不是 stop。
_NEG_IMPERATIVE_RE = re.compile(
    r"^(?:不要|别|不用|不必|不许|不准|不能|无需|千万别|先别|别再|不要再|别给我|不要给我|别乱|不要乱|不要随便|别随便)"
)
# “不要点那个 / 别选那个按钮 / 不要勾选自动更新”这类以点击/选择动词开头的否定句，
# 可能还有后半句“点这个/选那个” → 先缓冲；凑齐后再判目标纠正。像“不要保存”这种
# 直接就是完整约束，立即生效（不必等 flush）。
_POTENTIAL_TARGET_NEG_RE = re.compile(
    r"^(?:不要|别|不许|不准|不用|别再|先别|千万别|不要乱|别乱)(?:再)?(?:去)?"
    r"(?:点击|点|按(?!钮)|选(?!项)|碰|勾选|选择|选中).*$"
)


def _ignore_result(raw: str, norm: str, core: str, ct: str) -> IntentResult | None:
    if _FILLER_RE.fullmatch(norm):
        return IntentResult(Intent.IGNORE, 0.3, raw, norm, rule="ignore.filler", reason="语气词，等待更多语音", incomplete=True)
    if _FRAGMENT_RE.fullmatch(ct) or _FRAGMENT_RE.fullmatch(norm) or _MOVE_FRAGMENT_RE.fullmatch(ct):
        return IntentResult(Intent.IGNORE, 0.25, raw, norm, rule="ignore.fragment", reason="未说完的碎片，等待拼接", incomplete=True)
    return None


def _continue_result(raw: str, norm: str, core: str, ct: str) -> IntentResult:
    task_text = _clean_task_text(raw) or ct or norm
    negated = bool(_NEG_IMPERATIVE_RE.match(ct))
    if negated:
        # “不要点那个/别选那个”可能还会接“点这个/选那个” → 缓冲，凑齐后升级为目标纠正；
        # 像“不要保存/不要删除/不要关闭窗口”本身就是完整约束 → 立即下发（incomplete=False）。
        # 任何仍被缓冲的否定约束在 flush 时都按 CONTINUE 下发。
        may_have_replacement = bool(_POTENTIAL_TARGET_NEG_RE.match(ct))
        return IntentResult(
            Intent.CONTINUE, 0.82, raw, norm,
            rule="continue.negated_imperative",
            reason="否定祈使句，是任务约束，不是取消任务",
            task_text=task_text, negated=True, incomplete=may_have_replacement,
        )
    return IntentResult(
        Intent.CONTINUE, 0.6, raw, norm,
        rule="continue.default",
        reason="普通任务描述 / 补充指令",
        task_text=task_text,
    )


# --------------------------------------------------------------------------- #
# 公开纯函数：parse_intent
# --------------------------------------------------------------------------- #


def parse_intent(text: str, *, context: ParseContext | None = None, nudge_step_px: float = 40.0) -> IntentResult:
    """把一句中文语音转写解析为结构化意图（无状态、纯函数）。

    :param text: 原始转写（可含标点、语气词、ASR 碎片）。
    :param context: 解析上下文；``pending_confirmation=True`` 时“对/好/行/嗯/继续/
        这个/应该是这个”等短应答按确认处理。
    :param nudge_step_px: “往右一点”等默认步长对应的像素数，用于 ``offset_px``。
    """
    ctx = context or ParseContext()
    raw = (text or "").strip()
    nfkc_raw = _nfkc(raw)
    norm = _compact(nfkc_raw)
    if not norm:
        return IntentResult(Intent.IGNORE, 0.0, raw, norm, rule="ignore.empty", reason="空输入")
    pending = bool(ctx.pending_confirmation)
    core = _strip_discourse(norm)
    ct = _trim_soft(core)

    # A. “不要停/别停/不要暂停/不要取消” = 继续，不是 stop。
    if _NEG_STOP_GUARD_RE.fullmatch(ct):
        return IntentResult(
            Intent.RESUME, 0.9, raw, norm,
            rule="resume.negative_stop_guard",
            reason="用户说“不要停/不要取消”，语义是继续",
        )

    # B. 改口 / 重新开始 / “不是让你 X，是让你 Y”。放在 stop 前，便于“算了，重新开始”。
    nt = _match_new_task(nfkc_raw, norm, core)
    if nt is not None:
        return nt

    # C. stop（立即打断，最高业务优先级）。
    if _is_stop(nfkc_raw, core, ct):
        return IntentResult(Intent.STOP, 0.99, raw, norm, rule="stop.exact", reason="停止/取消当前任务")

    # D. pause。
    if _is_pause(nfkc_raw, ct):
        return IntentResult(Intent.PAUSE, 0.97, raw, norm, rule="pause.exact", reason="暂停执行")

    # E. undo。
    undo_n = _match_undo(ct)
    if undo_n is not None:
        return IntentResult(Intent.UNDO, 0.96, raw, norm, rule="undo.exact", reason="回退上一步", undo_count=undo_n)

    # F. retry。
    retry_soft = _match_retry(ct)
    if retry_soft is not None:
        return IntentResult(
            Intent.RETRY, 0.95, raw, norm, rule="retry.exact",
            reason="重试当前任务", incomplete=retry_soft,
        )

    # G. 有待确认时，短应答优先按确认解释（“对”、“嗯”、“继续”、“这个”、“应该是这个”）。
    #    注意“不对/不是/算了/取消/重试/改口”等已在上面被拦截，不会被误判为确认。
    if pending and ctx.state != "paused":
        kind = _confirm_kind(norm, True)
        if kind is not None:
            weak = kind == "weak"
            return IntentResult(
                Intent.CONFIRM, 0.72 if weak else 0.95, raw, norm,
                rule="confirm.pending.weak" if weak else "confirm.pending.strong",
                reason="对等待确认的操作作肯定应答",
                incomplete=weak,
            )
        # 对“确定要…吗？”回答“不要/别/不用”：算拒绝；保留碎片，便于“不要”+“保存”拼成约束。
        if ct in {"不要", "不用", "别", "不必", "不要吧"}:
            return IntentResult(
                Intent.CORRECT, 0.8, raw, norm,
                rule="correct.reject_pending",
                reason="对确认请求说“不要/别/不用”",
                correction=Correction(kind="generic", rule="correct.reject_pending", raw_text=raw),
                incomplete=True,
            )

    # H. 纠正（方向 / 目标 / 泛化）。
    corr = _match_correction(nfkc_raw, norm, core, ct, float(nudge_step_px))
    if corr is not None:
        return IntentResult(
            Intent.CORRECT, float(corr["confidence"]), raw, norm,
            rule=corr["rule"], reason=corr["reason"],
            correction=corr["correction"], incomplete=bool(corr["incomplete"]),
        )

    # I. resume（“继续/接着做/恢复”；有待确认时“继续”已在 G 里当作确认）。
    if _RESUME_RE.fullmatch(ct):
        return IntentResult(Intent.RESUME, 0.95, raw, norm, rule="resume.exact", reason="继续执行")

    # J. confirm（无待确认时只算 ack；弱应答如单独的“嗯”留给 K 当语气词）。
    kind = _confirm_kind(norm, False)
    if kind == "strong":
        return IntentResult(Intent.CONFIRM, 0.94, raw, norm, rule="confirm.strong", reason="肯定应答")

    # K. 语气词 / 未说完的碎片。
    ig = _ignore_result(raw, norm, core, ct)
    if ig is not None:
        return ig

    # L. 普通任务描述 / 补充指令（默认）。
    return _continue_result(raw, norm, core, ct)


# --------------------------------------------------------------------------- #
# Hooks / 状态机
# --------------------------------------------------------------------------- #


@dataclass
class PendingConfirmation:
    """一次等待用户确认的操作（由引擎/策略调用 ``ask_confirmation`` 创建）。"""

    prompt: str
    resume_state: str = "acting"
    data: Any = None
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"prompt": self.prompt, "resumeState": self.resume_state, "data": self.data, "createdAt": self.created_at}


@dataclass
class VoiceHooks:
    """可注入回调。全部可选；异常会被捕获记录到 ``decision.hook_errors``，不打断状态迁移。

    回调签名（除注明外，最后一个参数都是本次 ``VoiceDecision``）：
      * ``on_cancel(reason, decision)``：需要取消当前规划/动作时最先调用；reason ∈
        stop / retry / correct / new_task / undo。
      * ``on_stop(decision)`` / ``on_pause(decision)`` / ``on_resume(decision)`` /
        ``on_retry(decision)``。
      * ``on_correct(correction, decision)``。
      * ``on_undo(count, actions, decision)``：count 实际撤销的动作数，actions 按“最近优先”。
      * ``on_confirm(pending, decision)`` / ``on_reject(pending, decision)``。
      * ``on_task(task, decision)``：新任务/改口（task 为 None 表示清空任务、等待新指令）。
      * ``on_instruction(text, decision)``：当前任务的补充要求（含“不要保存”这类否定约束）。
      * ``on_state_change(old, new, decision_or_none)``。
      * ``on_cue(cue, decision)``：可选轻提示音，cue ∈ stop/pause/resume/retry/correct/confirm/undo/task。
    """

    on_cancel: Callable[[str, "VoiceDecision"], Any] | None = None
    on_stop: Callable[["VoiceDecision"], Any] | None = None
    on_pause: Callable[["VoiceDecision"], Any] | None = None
    on_resume: Callable[["VoiceDecision"], Any] | None = None
    on_retry: Callable[["VoiceDecision"], Any] | None = None
    on_correct: Callable[[Correction, "VoiceDecision"], Any] | None = None
    on_undo: Callable[[int, list[Any], "VoiceDecision"], Any] | None = None
    on_confirm: Callable[[PendingConfirmation, "VoiceDecision"], Any] | None = None
    on_reject: Callable[[PendingConfirmation, "VoiceDecision"], Any] | None = None
    on_task: Callable[[str | None, "VoiceDecision"], Any] | None = None
    on_instruction: Callable[[str, "VoiceDecision"], Any] | None = None
    on_state_change: Callable[[str, str, "VoiceDecision | None"], Any] | None = None
    on_cue: Callable[[str, "VoiceDecision"], Any] | None = None


@dataclass
class VoiceDecision:
    """``VoiceInteractionState.apply / flush / submit`` 的结果。

    关键字段：
      * ``intent``：本次解析出的意图；``accepted``：是否被控制器采纳并生效
        （确认 ack、noop、重复、缓冲时为 False）。
      * ``action``：机器可读动作，如 stop / pause / resume / retry / correct.move /
        correct.target / confirm / reject_confirmation / undo / new_task /
        new_task_clear / start_task / instruction / ack / noop / buffer / duplicate。
      * ``state_before`` / ``state_after``：状态迁移；``task``：决策后当前任务。
      * ``task_text``：本次携带的文本（新任务、补充指令、任务原文）；``correction``：纠正详情。
      * ``message``：给悬浮窗 / txt 日志的中文反馈（**不做 TTS**）；``cue``：可选轻提示音。
      * ``deferred``：碎片已缓冲，等下一片或 ``flush()``；``duplicate``：重复语音被去重；
        ``ignored``：语气词/未识别噪声；``negated``：否定约束（“不要保存”）。
      * ``confirmation_cleared`` / ``rejected_confirmation``：是否清掉了待确认 / 是否拒绝了待确认。
      * ``events``：实际调用到的 hook 名；``hook_errors``：hook 抛出的异常摘要。
    """

    text: str
    intent: Intent
    confidence: float
    rule: str
    state_before: str
    state_after: str
    accepted: bool = False
    action: str = "none"
    message: str = ""
    task: str | None = None
    task_text: str | None = None
    correction: Correction | None = None
    undo_count: int = 0
    undo_actions: list[Any] = field(default_factory=list)
    deferred: bool = False
    duplicate: bool = False
    ignored: bool = False
    negated: bool = False
    confirmation_cleared: bool = False
    rejected_confirmation: bool = False
    task_changed: bool = False
    cue: str | None = None
    events: list[str] = field(default_factory=list)
    hook_errors: list[str] = field(default_factory=list)
    pending_fragments: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """可 JSON 序列化，便于通过 WebSocket 推给悬浮窗（type=voice_decision）。"""
        return {
            "type": "voice_decision",
            "text": self.text,
            "intent": self.intent.value,
            "confidence": round(self.confidence, 3),
            "rule": self.rule,
            "stateBefore": self.state_before,
            "stateAfter": self.state_after,
            "accepted": self.accepted,
            "action": self.action,
            "message": self.message,
            "task": self.task,
            "taskText": self.task_text,
            "correction": self.correction.to_dict() if self.correction else None,
            "undoCount": self.undo_count,
            "deferred": self.deferred,
            "duplicate": self.duplicate,
            "ignored": self.ignored,
            "negated": self.negated,
            "confirmationCleared": self.confirmation_cleared,
            "rejectedConfirmation": self.rejected_confirmation,
            "taskChanged": self.task_changed,
            "cue": self.cue,
            "events": list(self.events),
            "hookErrors": list(self.hook_errors),
            "pendingFragments": self.pending_fragments,
        }


@dataclass
class _LastDispatch:
    norm: str
    intent: Intent
    at: float
    state: str
    task: str | None


# 只有这几类意图做“重复语音去重”；撤销/重试/继续允许连续快速说多次。
_DEDUPE_INTENTS = frozenset({Intent.STOP, Intent.PAUSE, Intent.CONFIRM, Intent.CORRECT, Intent.NEW_TASK})
# 这些否定前缀永远与后续碎片拼接（“不要”+“停”=不要停；“不要”+“保存”=不要保存）。
_NEG_FRAGMENTS = frozenset({"不", "别", "不要", "不用", "不必", "不能", "不许", "不准", "先别", "千万别", "别给我", "不要给我"})


class VoiceInteractionState:
    """轻量语音交互状态机 / 控制器（无线程、无音频、可注入时钟与 hooks）。

    典型用法::

        state = VoiceInteractionState(VoiceHooks(on_cancel=..., on_correct=...))
        state.start_listening()
        state.apply("打开记事本")         # 碎片入口：可能返回 deferred 决策
        state.begin_planning(); state.begin_acting()
        state.submit("往右一点")          # 完整句子便捷入口：apply + flush
        state.submit("停")

    与 VAD / ASR 对接：每个 ASR partial/final 片段调用 ``apply``；VAD 判定说话结束
    （或缓冲超时）时调用 ``flush``；纯文本输入直接 ``submit``。
    ``apply`` 对 stop/pause 立即生效；对可能被切开的短碎片（“往右”“嗯”“不是”
    “不要点那个”…）先缓冲并返回 ``deferred=True``，等下一片拼接或 ``flush``。
    """

    def __init__(
        self,
        hooks: VoiceHooks | None = None,
        *,
        parser: Callable[[str, "ParseContext"], IntentResult] | None = None,
        clock: Callable[[], float] | None = None,
        nudge_step_px: float = 40.0,
        fragment_window_s: float = 1.5,
        duplicate_window_s: float = 0.8,
        max_history: int = 200,
        initial_state: str = "idle",
    ) -> None:
        if initial_state not in STATES:
            raise ValueError(f"unknown state: {initial_state!r}")
        self.hooks: VoiceHooks = hooks or VoiceHooks()
        # 可替换的意图解析器：签名 (text, ParseContext) -> IntentResult。
        # 默认用本模块的规则 parse_intent；后续可注入“规则优先 + LLM 兜底”的混合分类器。
        self.parser: Callable[[str, ParseContext], IntentResult] | None = parser
        self.nudge_step_px = float(nudge_step_px)
        self.fragment_window_s = float(fragment_window_s)
        self.duplicate_window_s = float(duplicate_window_s)
        self.max_history = int(max_history)
        self._clock: Callable[[], float] = clock or time.monotonic

        self.state: str = initial_state
        self.task: str | None = None
        self.instructions: list[str] = []
        self.corrections: list[Correction] = []
        self.last_correction: Correction | None = None
        self.pending_confirmation: PendingConfirmation | None = None
        self.state_before_pause: str | None = None
        self.undo_stack: list[Any] = []
        self.last_action: Any | None = None
        self.finish_summary: str | None = None
        self.last_error: str | None = None
        self.history: list[VoiceDecision] = []
        self.hook_errors: list[str] = []

        self._last_dispatch: _LastDispatch | None = None
        self._cancel_callbacks: list[Callable[[str, VoiceDecision], Any]] = []
        self._pending_text: str | None = None
        self._pending_at: float = 0.0

    # ------------------------------------------------------------------ 基础
    def _now(self, now: float | None) -> float:
        return float(self._clock() if now is None else now)

    def _parse_context(self) -> ParseContext:
        return ParseContext(
            pending_confirmation=self.pending_confirmation is not None,
            state=self.state,
            has_last_action=bool(self.undo_stack),
            current_task=self.task,
        )

    def _parse(self, text: str) -> IntentResult:
        ctx = self._parse_context()
        if self.parser is not None:
            result = self.parser(text, ctx)
            if not isinstance(result, IntentResult):
                raise TypeError("custom parser must return IntentResult")
            return result
        return parse_intent(text, context=ctx, nudge_step_px=self.nudge_step_px)

    @property
    def pending_fragments(self) -> str:
        return self._pending_text or ""

    @property
    def last_decision(self) -> VoiceDecision | None:
        return self.history[-1] if self.history else None

    def register_cancel(self, callback: Callable[[str, VoiceDecision], Any]) -> Callable[[str, VoiceDecision], Any]:
        """注册动作取消回调 ``callback(reason, decision)``；可注册多个，取消时按注册顺序调用。"""
        if not callable(callback):
            raise TypeError("cancel callback must be callable")
        self._cancel_callbacks.append(callback)
        return callback

    def unregister_cancel(self, callback: Callable[[str, VoiceDecision], Any]) -> None:
        try:
            self._cancel_callbacks.remove(callback)
        except ValueError:
            pass

    def record_action(self, action: Any, *, undoable: bool = True) -> Any:
        """引擎每执行完一个动作后调用，记录“上一动作”并压入撤销栈。"""
        self.last_action = action
        if undoable:
            self.undo_stack.append(action)
            if len(self.undo_stack) > 100:
                del self.undo_stack[:-100]
        return action

    def clear_task(self) -> None:
        """清空当前任务相关的上下文（保留交互状态与 hooks）。"""
        self.task = None
        self.instructions.clear()
        self.corrections.clear()
        self.last_correction = None
        self.undo_stack.clear()
        self.last_action = None
        self.finish_summary = None
        self.last_error = None
        self._reset_dedupe()

    def _clear_pending(self) -> None:
        self._pending_text = None

    # ------------------------------------------------------- hook 调用与收尾
    def _invoke(self, decision: VoiceDecision | None, name: str, fn: Callable[..., Any] | None, *args: Any) -> None:
        if fn is None:
            return
        if decision is not None:
            decision.events.append(name)
        try:
            fn(*args)
        except Exception as exc:  # 回调异常不能破坏状态机
            err = f"{name}: {type(exc).__name__}: {exc}"
            self.hook_errors.append(err)
            if len(self.hook_errors) > 100:
                del self.hook_errors[:-100]
            if decision is not None:
                decision.hook_errors.append(err)

    def _call_hook(self, decision: VoiceDecision, name: str, *args: Any) -> None:
        self._invoke(decision, name, getattr(self.hooks, name, None), *args)

    def _emit_cancel(self, decision: VoiceDecision, reason: str) -> None:
        for cb in list(self._cancel_callbacks):
            self._invoke(decision, "cancel_callback", cb, reason, decision)
        self._invoke(decision, "on_cancel", self.hooks.on_cancel, reason, decision)

    def _notify_state(self, old: str, new: str) -> None:
        if old == new:
            return
        self._invoke(None, "on_state_change", self.hooks.on_state_change, old, new, None)

    def _append_history(self, decision: VoiceDecision) -> None:
        self.history.append(decision)
        if len(self.history) > self.max_history:
            del self.history[:-self.max_history]

    def _reset_dedupe(self) -> None:
        """上下文切换（开始/结束/请求确认等）后，旧语音不再参与“重复 final”去重。"""
        self._last_dispatch = None

    def _finalize(self, decision: VoiceDecision, norm: str, now: float) -> VoiceDecision:
        decision.state_after = self.state
        decision.task = self.task
        decision.pending_fragments = self._pending_text or None
        if decision.cue:
            self._call_hook(decision, "on_cue", decision.cue, decision)
        if decision.state_after != decision.state_before:
            self._call_hook(decision, "on_state_change", decision.state_before, decision.state_after, decision)
        self._append_history(decision)
        if decision.accepted and not decision.deferred:
            self._last_dispatch = _LastDispatch(norm=norm, intent=decision.intent, at=now, state=self.state, task=self.task)
        return decision

    # --------------------------------------------------------------- 生命周期
    def start_listening(self) -> None:
        """进入常驻监听：回到 listening，清空上一轮任务/撤销栈/待确认/缓冲。"""
        old = self.state
        self._clear_pending()
        self.pending_confirmation = None
        self.state_before_pause = None
        self.clear_task()
        self._reset_dedupe()
        self.state = "listening"
        self._notify_state(old, "listening")

    def begin_planning(self, task: str | None = None) -> str:
        """引擎开始规划时调用；传入 task 表示显式开始/切换任务（会重置指令、纠正、撤销栈）。"""
        old = self.state
        if task is not None:
            task = str(task).strip()
            if task and task != self.task:
                self.task = task
                self.instructions.clear()
                self.corrections.clear()
                self.last_correction = None
                self.undo_stack.clear()
                self.last_action = None
                self._reset_dedupe()
        self.pending_confirmation = None
        self.state_before_pause = None
        self.state = "planning"
        self._notify_state(old, "planning")
        return self.state

    def begin_acting(self) -> bool:
        """引擎开始执行动作时调用。仅 planning/acting 可进入 acting。"""
        if self.state not in {"planning", "acting"}:
            return False
        old = self.state
        self.state = "acting"
        self._notify_state(old, "acting")
        return True

    def finish(self, summary: str | None = None) -> None:
        """任务完成（模型/verifier 验收通过后调用）。"""
        old = self.state
        self._clear_pending()
        self.pending_confirmation = None
        self.state_before_pause = None
        self.finish_summary = summary
        self.state = "finished"
        self._reset_dedupe()
        self._notify_state(old, "finished")

    def fail(self, error: str | None = None) -> None:
        """任务失败（异常/验收失败）；之后说“重试”可基于当前 task 重新规划。"""
        old = self.state
        self._clear_pending()
        self.pending_confirmation = None
        self.state_before_pause = None
        self.last_error = error
        self.state = "error"
        self._reset_dedupe()
        self._notify_state(old, "error")

    def ask_confirmation(
        self,
        prompt: str,
        *,
        resume_state: str | None = None,
        data: Any = None,
        now: float | None = None,
    ) -> PendingConfirmation:
        """请求用户确认（例如“确定要删除这个文件吗？”）。

        UI 显示 ``prompt``；用户说“对/好/行/确定/嗯/继续/这个/应该是这个”等 →
        触发 ``on_confirm`` 并恢复到 ``resume_state``；说“不对/不是/不行”等 →
        触发 ``on_reject`` 并回到 planning；“停/算了/取消”→ stop。
        """
        now = self._now(now)
        if resume_state is None:
            if self.state == "paused":
                resume_state = self.state_before_pause or ("planning" if self.task else "listening")
                if resume_state == "waiting_confirmation":
                    resume_state = "planning" if self.task else "listening"
            elif self.state in {"planning", "acting"}:
                resume_state = self.state
            elif self.state == "waiting_confirmation" and self.pending_confirmation is not None:
                resume_state = self.pending_confirmation.resume_state
            else:
                resume_state = "planning" if self.task else "listening"
        if resume_state not in STATES or resume_state in {"waiting_confirmation", "paused"}:
            resume_state = "planning" if self.task else "listening"
        old = self.state
        self._clear_pending()
        self.state_before_pause = None
        self.pending_confirmation = PendingConfirmation(
            prompt=str(prompt or ""), resume_state=resume_state, data=data, created_at=now
        )
        self._reset_dedupe()
        self.state = "waiting_confirmation"
        self._notify_state(old, "waiting_confirmation")
        return self.pending_confirmation

    def cancel_pending_confirmation(self) -> PendingConfirmation | None:
        """引擎/UI 主动撤回待确认（例如超时或用户点了别处）；不走 on_reject。"""
        pending = self.pending_confirmation
        if pending is None:
            return None
        self.pending_confirmation = None
        old = self.state
        if self.state == "waiting_confirmation":
            self.state = pending.resume_state or ("planning" if self.task else "listening")
        elif self.state == "paused" and self.state_before_pause == "waiting_confirmation":
            self.state_before_pause = "planning" if self.task else "listening"
        self._notify_state(old, self.state)
        return pending

    def reset(self) -> None:
        """完全复位到 idle（新会话/退出时调用）。"""
        old = self.state
        self._clear_pending()
        self.pending_confirmation = None
        self.state_before_pause = None
        self.clear_task()
        self.history.clear()
        self.hook_errors.clear()
        self._reset_dedupe()
        self._cancel_callbacks.clear()
        self.state = "idle"
        self._notify_state(old, "idle")

    # ------------------------------------------------------------ 决策构造工具
    def _deferred_decision(self, raw: str, parsed: IntentResult, combined: str) -> VoiceDecision:
        d = VoiceDecision(
            text=raw,
            intent=parsed.intent,
            confidence=parsed.confidence,
            rule=parsed.rule,
            state_before=self.state,
            state_after=self.state,
            task=self.task,
            task_text=parsed.task_text,
            correction=parsed.correction,
            negated=parsed.negated,
            accepted=False,
            action="buffer",
            message="",
            deferred=True,
            pending_fragments=combined,
        )
        return d

    def _duplicate_decision(self, parsed: IntentResult, text: str, norm: str) -> VoiceDecision:
        d = VoiceDecision(
            text=text,
            intent=parsed.intent,
            confidence=parsed.confidence,
            rule=parsed.rule,
            state_before=self.state,
            state_after=self.state,
            task=self.task,
            task_text=parsed.task_text,
            correction=parsed.correction,
            negated=parsed.negated,
            accepted=False,
            action="duplicate",
            message="",
            duplicate=True,
        )
        d.pending_fragments = self._pending_text or None
        self._append_history(d)
        return d

    # ------------------------------------------------------------- 入口：apply
    def apply(self, text: str, *, now: float | None = None) -> VoiceDecision:
        """喂入一个 ASR 片段（或完整句），返回 ``VoiceDecision``。

        * stop/pause：立即生效（即使之前有未完成碎片，也会丢弃碎片直接执行）。
        * 可被切开的短碎片（“往右”“嗯”“不是”“不要点那个”…）：缓冲，返回
          ``deferred=True``；下一片在 ``fragment_window_s`` 内到达时拼接解析。
        * 其它完整意图：立即执行并返回 ``accepted=True`` 的决策。
        * 与上次刚执行的 stop/pause/confirm/correct/new_task 完全相同的重复语音：
          返回 ``duplicate=True``，不重复触发 hooks。
        """
        now = self._now(now)
        raw = (text or "").strip()
        norm = _compact(raw)
        if not norm:
            return self._flush_ignore(raw, now)

        # 超时未拼接的旧碎片：先按“上一句说完了”收尾，再处理新片段。
        if self._pending_text is not None and (now - self._pending_at) > self.fragment_window_s:
            self._flush_pending(now)

        incoming = self._parse(raw)
        pending_raw = self._pending_text
        prefer_incoming = False
        merged_raw = raw
        merged_norm = norm

        if pending_raw is not None:
            pending_norm = _compact(pending_raw)
            neg_pending = pending_norm in _NEG_FRAGMENTS
            # 先按“累计快照 / 纯增量”两种 ASR 形态拼出合并文本。
            if norm.startswith(pending_norm):
                # ASR 发来的是累计快照（“往右” → “往右一点”）
                merged_raw = raw
            elif pending_norm.endswith(norm) or pending_norm == norm:
                # 重复/回退的累计快照（"嗯" → "嗯"，或 "往右一点" 后又发 "往右"）
                merged_raw = pending_raw
            else:
                merged_raw = pending_raw + raw
            merged_norm = _compact(merged_raw)
            merged = self._parse(merged_raw)

            if neg_pending or incoming.incomplete:
                # 否定前缀永远拼接：“不要”+“停”=不要停；“不要”+“保存”=不要保存。
                # 不完整的后续碎片也只能拼接（“往右”+“一点”）。
                prefer_incoming = False
            elif incoming.intent in {Intent.STOP, Intent.PAUSE}:
                # stop/pause 立即打断：除非拼接后是否定式“不要停/不要暂停”等（neg 已排除），
                # 否则直接以新片段为准，丢弃半截碎片。
                prefer_incoming = True
            elif incoming.intent in {Intent.RESUME, Intent.RETRY, Intent.UNDO, Intent.NEW_TASK}:
                # 若拼接后本身也是明确指令（“重新”+“开始”=“重新开始”），用拼接结果；否则以新指令为准。
                prefer_incoming = merged.intent not in {
                    Intent.STOP, Intent.PAUSE, Intent.RESUME, Intent.RETRY,
                    Intent.UNDO, Intent.NEW_TASK, Intent.CORRECT,
                }
            elif incoming.intent == Intent.CORRECT:
                if incoming.correction is not None and incoming.correction.kind == "move":
                    # 方向碎片优先拼接（“往”+“右一点”、“往右”+“移一点”）；但“不是”+“往右一点”
                    # 里拼接结果只是旧目标否定，应以新的方向纠正为准。
                    prefer_incoming = not (
                        merged.intent == Intent.CORRECT
                        and merged.correction is not None
                        and merged.correction.kind == "move"
                    )
                else:
                    # 完整的目标纠正覆盖半截语气词/前缀（“往右”+“应该是设置”）。
                    prefer_incoming = (merged.intent in {Intent.CONTINUE, Intent.IGNORE}) and not merged.incomplete
            elif incoming.intent == Intent.CONFIRM:
                # 完整确认覆盖半截噪声（“往右”+“对”）；但“应该”+“是”这种正在成句的不行。
                prefer_incoming = (merged.intent in {Intent.CONTINUE, Intent.IGNORE}) and not merged.incomplete
            elif incoming.intent == Intent.CONTINUE:
                # 半截语气词/前缀后接了完整任务：直接以新任务为准（“嗯”+“打开记事本”）。
                pending_alone = self._parse(pending_raw)
                prefer_incoming = (
                    pending_alone.intent == Intent.IGNORE
                    and pending_alone.incomplete
                    and merged.intent in {Intent.CONTINUE, Intent.IGNORE}
                )
            else:
                prefer_incoming = False

            if not prefer_incoming:
                if merged.incomplete:
                    return self._buffer_fragment(merged, merged_raw, merged_norm, now)
                self._clear_pending()
                return self._dispatch(merged, merged_raw, now, merged_norm)
            if prefer_incoming:
                self._clear_pending()
                if incoming.incomplete:
                    return self._buffer_fragment(incoming, raw, norm, now)
                return self._dispatch(incoming, raw, now, norm)

        # 无待拼接碎片。
        if incoming.incomplete and incoming.intent not in {Intent.STOP, Intent.PAUSE}:
            return self._buffer_fragment(incoming, raw, norm, now)
        return self._dispatch(incoming, raw, now, norm)

    def _buffer_fragment(self, parsed: IntentResult, raw: str, norm: str, now: float) -> VoiceDecision:
        self._pending_text = raw
        self._pending_at = now
        return self._deferred_decision(raw, parsed, raw)

    def _flush_ignore(self, raw: str, now: float) -> VoiceDecision:
        d = VoiceDecision(
            text=raw,
            intent=Intent.IGNORE,
            confidence=0.0,
            rule="ignore.empty",
            state_before=self.state,
            state_after=self.state,
            task=self.task,
            accepted=False,
            action="noop",
            message="",
            ignored=True,
        )
        self._append_history(d)
        return d

    def flush(self, *, now: float | None = None) -> VoiceDecision | None:
        """结束当前语音片段：把缓冲的碎片按“说完了”结算。

        返回结算出的决策；没有缓冲、或缓冲内容只是语气词/噪声时返回 ``None``。
        对 stop/pause 无需 flush（它们本来就会立即生效）。
        """
        return self._flush_pending(self._now(now))

    def _flush_pending(self, now: float) -> VoiceDecision | None:
        raw = self._pending_text
        if raw is None:
            return None
        self._clear_pending()
        parsed = self._parse(raw)
        if parsed.intent == Intent.IGNORE:
            return None
        return self._dispatch(parsed, raw, now, _compact(raw))

    def submit(self, text: str, *, now: float | None = None) -> VoiceDecision:
        """完整句/纯文本输入便捷入口：apply，必要时立即 flush；返回最终生效的决策。"""
        now = self._now(now)
        d = self.apply(text, now=now)
        if d.deferred:
            final = self._flush_pending(now)
            if final is not None:
                return final
        return d

    # ------------------------------------------------------------------ 分发
    def _dispatch(self, parsed: IntentResult, text: str, now: float, norm: str) -> VoiceDecision:
        intent = parsed.intent
        before = self.state
        d = VoiceDecision(
            text=text,
            intent=intent,
            confidence=parsed.confidence,
            rule=parsed.rule,
            state_before=before,
            state_after=before,
            task=self.task,
            task_text=parsed.task_text,
            correction=parsed.correction,
            negated=parsed.negated,
        )

        # 重复语音去重：与上一次“生效决策”是同一意图、同一归一化文本、且在时间窗内
        # （中间没有插入其它生效指令）→ 视为 ASR 重复 final，不重复调用回调。
        # 引擎的 begin_planning/begin_acting 等生命周期调用不会刷新它，所以
        # “往右一点”→ 引擎重新 acting → 又收到同一个 final 时仍能正确去重。
        # 想连续微调两次请说“再往右一点”（文本不同）或等超过 duplicate_window_s。
        last = self._last_dispatch
        if (
            intent in _DEDUPE_INTENTS
            and last is not None
            and last.norm == norm
            and last.intent == intent
            and (now - last.at) <= self.duplicate_window_s
        ):
            return self._duplicate_decision(parsed, text, norm)

        handler = getattr(self, "_handle_" + intent.value, None)
        if handler is None:
            self._noop(d, "没听清，请再说一遍。")
        else:
            handler(d, parsed, before)
        return self._finalize(d, norm, now)

    @staticmethod
    def _noop(d: VoiceDecision, message: str, action: str = "noop") -> VoiceDecision:
        d.accepted = False
        d.action = action
        d.message = message
        d.cue = None
        return d

    # ---------------------------------------------------------------- 各意图
    def _handle_ignore(self, d: VoiceDecision, parsed: IntentResult, before: str) -> None:
        d.ignored = True
        self._noop(d, "", action="ignore")

    def _handle_stop(self, d: VoiceDecision, parsed: IntentResult, before: str) -> None:
        # idle / finished / stopped / error：没有进行中的任务，stop 只是无操作；
        # listening 虽无任务，但说“停”仍可把会话从监听切到 stopped（由 on_stop 通知引擎）。
        if before in {"idle", "finished", "stopped", "error"}:
            msg = {
                "idle": "现在没有正在执行的任务。",
                "finished": "任务已经结束了。",
                "stopped": "已经停了。",
                "error": "现在没有正在执行的任务。",
            }.get(before, "现在没有正在执行的任务。")
            self._noop(d, msg)
            return
        had_pending = self.pending_confirmation is not None
        had_work = before in _WORK_STATES
        # 取消回调最先触发（此时 state/task 仍是旧值，便于引擎定位并中止在途动作）。
        if had_work:
            self._emit_cancel(d, "stop")
        self._clear_pending()
        self.pending_confirmation = None
        self.state_before_pause = None
        self.state = "stopped"
        d.accepted = True
        d.action = "stop"
        d.message = "好，停下了。"
        d.cue = "stop"
        d.confirmation_cleared = had_pending
        self._call_hook(d, "on_stop", d)

    def _handle_pause(self, d: VoiceDecision, parsed: IntentResult, before: str) -> None:
        if before in {"planning", "acting", "waiting_confirmation"}:
            self.state_before_pause = before
            self.state = "paused"
            d.accepted = True
            d.action = "pause"
            d.message = "已暂停，说“继续”接着做。"
            d.cue = "pause"
            self._call_hook(d, "on_pause", d)
            return
        if before == "paused":
            self._noop(d, "已经暂停了。")
            return
        if before == "listening":
            self._noop(d, "现在没有正在执行的任务。")
            return
        self._noop(d, "现在没有正在执行的任务。")

    def _handle_resume(self, d: VoiceDecision, parsed: IntentResult, before: str) -> None:
        if before == "paused":
            target = self.state_before_pause or ("planning" if self.task else "listening")
            if target == "waiting_confirmation" and self.pending_confirmation is None:
                target = "planning" if self.task else "listening"
            self.state = target
            self.state_before_pause = None
            d.accepted = True
            d.action = "resume"
            d.message = "继续。" if target == "waiting_confirmation" else "继续。"
            d.cue = "resume"
            self._call_hook(d, "on_resume", d)
            return
        if before == "waiting_confirmation":
            self._noop(d, "现在在等你确认：说“对”继续，或说“不对/算了”。")
            return
        if before in {"planning", "acting"}:
            self._noop(d, "现在正在继续。")
            return
        self._noop(d, "现在没有暂停中的任务。")

    def _handle_retry(self, d: VoiceDecision, parsed: IntentResult, before: str) -> None:
        if not self.task:
            self._noop(d, "现在没有可重试的任务。")
            return
        had_pending = self.pending_confirmation is not None
        active = before in _WORK_STATES
        if active:
            self._emit_cancel(d, "retry")
        self._clear_pending()
        self.pending_confirmation = None
        self.state_before_pause = None
        self.state = "planning"
        d.accepted = True
        d.action = "retry"
        d.message = "好，重试一次。"
        d.cue = "retry"
        d.confirmation_cleared = had_pending
        self._call_hook(d, "on_retry", d)

    def _record_correction(self, correction: Correction) -> None:
        self.corrections.append(correction)
        if len(self.corrections) > 20:
            del self.corrections[:-20]
        self.last_correction = correction

    @staticmethod
    def _move_message(correction: Correction) -> str:
        label = _DIR_LABEL.get(correction.direction or "right", "右")
        if correction.unit == "px" and correction.amount:
            return f"好，往{label}移 {int(correction.amount)} 像素，重新对准。"
        return f"好，往{label}一点，重新对准。"

    @staticmethod
    def _target_message(correction: Correction) -> str:
        if correction.target:
            return f"好，改点“{correction.target}”。"
        if correction.rejected_target:
            return "好，不点这个，重新找目标。"
        return "好，重新找目标。"

    def _correct_message(self, correction: Correction) -> str:
        if correction.kind == "move":
            return self._move_message(correction)
        if correction.kind == "target":
            return self._target_message(correction)
        return "好，我重新确认一下。"

    def _handle_correct(self, d: VoiceDecision, parsed: IntentResult, before: str) -> None:
        correction = d.correction or Correction(kind="generic", rule="correct.unknown", raw_text=d.text)
        d.correction = correction
        if before in _TERMINAL_STATES:
            self._noop(d, "现在没有正在进行的动作可以纠正。")
            return
        self._record_correction(correction)
        specific = correction.kind in {"move", "target"}
        d.cue = "correct"

        # 有待确认时，“不对/不是/不行/往右一点/应该是…”= 拒绝待确认项（并可能附带纠正）。
        if self.pending_confirmation is not None:
            pending = self.pending_confirmation
            self.pending_confirmation = None
            d.confirmation_cleared = True
            d.rejected_confirmation = True
            d.accepted = True
            d.action = "reject_confirmation"
            d.message = "好，不执行。"
            if before == "paused":
                # 保持暂停；继续后按纠正/新计划处理，而不是回到旧的待确认。
                self.state_before_pause = "planning" if self.task else "listening"
            else:
                self.state = "planning" if self.task else "listening"
                self.state_before_pause = None
            self._call_hook(d, "on_reject", pending, d)
            if specific:
                self._call_hook(d, "on_correct", correction, d)
            return

        d.accepted = True
        d.message = self._correct_message(correction)
        if before == "acting":
            self._emit_cancel(d, "correct")
            self.state = "planning"
            self.state_before_pause = None
            d.action = "correct." + correction.kind
            self._call_hook(d, "on_correct", correction, d)
        elif before == "planning":
            d.action = "correct." + correction.kind
            self._call_hook(d, "on_correct", correction, d)
        elif before == "paused":
            d.action = "correct." + correction.kind
            d.message = "好，记下了，继续后按新的来。"
            self._call_hook(d, "on_correct", correction, d)
        else:  # waiting_confirmation 但 pending 为空（防御）
            self.state = "planning" if self.task else "listening"
            self.state_before_pause = None
            d.action = "correct." + correction.kind
            self._call_hook(d, "on_correct", correction, d)

    def _handle_confirm(self, d: VoiceDecision, parsed: IntentResult, before: str) -> None:
        pending = self.pending_confirmation
        if pending is not None and before != "paused":
            self.pending_confirmation = None
            target = pending.resume_state or "acting"
            if target in {"waiting_confirmation", "paused"}:
                target = "planning" if self.task else "listening"
            self.state = target
            self.state_before_pause = None
            d.accepted = True
            d.action = "confirm"
            d.message = "好，按你说的执行。"
            d.cue = "confirm"
            self._call_hook(d, "on_confirm", pending, d)
            return
        # 没有待确认（或处于暂停中）时，“对/好/是的/就是这个”只是收到/肯定，
        # 不改变状态、不触发 on_confirm；暂停中的“继续”会走 resume 恢复待确认界面。
        d.accepted = True
        d.action = "ack"
        d.message = "好。"
        d.cue = None

    def _handle_undo(self, d: VoiceDecision, parsed: IntentResult, before: str) -> None:
        count = parsed.undo_count or 1
        if before in {"idle", "listening"} or not self.undo_stack:
            self._noop(d, "现在没有可以撤销的操作。")
            return
        available = min(max(count, 1), len(self.undo_stack))
        actions = [self.undo_stack.pop() for _ in range(available)]
        self.last_action = self.undo_stack[-1] if self.undo_stack else None
        had_pending = self.pending_confirmation is not None
        if before == "acting":
            self._emit_cancel(d, "undo")
        self._clear_pending()
        self.pending_confirmation = None
        self.state_before_pause = None
        self.state = "planning" if self.task else "listening"
        d.accepted = True
        d.action = "undo"
        d.undo_count = available
        d.undo_actions = list(actions)
        d.cue = "undo"
        d.confirmation_cleared = had_pending
        d.message = "好，撤销上一步。" if available == 1 else f"好，撤销 {available} 步。"
        self._call_hook(d, "on_undo", available, actions, d)

    def _handle_new_task(self, d: VoiceDecision, parsed: IntentResult, before: str) -> None:
        new_text = parsed.task_text or None
        had_pending = self.pending_confirmation is not None
        if before in _WORK_STATES:
            self._emit_cancel(d, "new_task")
        self._clear_pending()
        self.pending_confirmation = None
        self.state_before_pause = None
        self.instructions.clear()
        self.corrections.clear()
        self.last_correction = None
        self.undo_stack.clear()
        self.last_action = None
        self.finish_summary = None
        self.last_error = None
        d.task_text = new_text
        d.task_changed = True
        d.accepted = True
        d.cue = "task"
        d.confirmation_cleared = had_pending
        if new_text:
            self.task = new_text
            self.state = "planning"
            d.action = "new_task"
            d.message = f"好，改做：{new_text}"
            self._call_hook(d, "on_task", new_text, d)
        else:
            self.task = None
            self.state = "listening"
            d.action = "new_task_clear"
            d.message = "好，请说新任务。"
            self._call_hook(d, "on_task", None, d)

    def _handle_continue(self, d: VoiceDecision, parsed: IntentResult, before: str) -> None:
        payload = parsed.task_text or _clean_task_text(d.text) or d.text
        d.task_text = payload
        had_pending = self.pending_confirmation is not None

        if before == "waiting_confirmation" or had_pending:
            # 等确认时用户说了别的/否定约束：视为拒绝待确认项，并把这句话作为补充要求。
            pending = self.pending_confirmation
            self.pending_confirmation = None
            d.confirmation_cleared = had_pending
            d.rejected_confirmation = had_pending
            self.instructions.append(payload)
            self.state = "planning" if self.task else "listening"
            self.state_before_pause = None
            d.accepted = True
            d.action = "instruction"
            d.message = "好，先不执行，按你说的来。"
            d.cue = "correct"
            if pending is not None:
                self._call_hook(d, "on_reject", pending, d)
            self._call_hook(d, "on_instruction", payload, d)
            return

        if self.task and before in {"planning", "acting", "paused"}:
            self.instructions.append(payload)
            d.accepted = True
            d.action = "instruction"
            d.message = "收到，已补充要求。" if before != "paused" else "好，记下了，继续后生效。"
            self._call_hook(d, "on_instruction", payload, d)
            return

        # 没有正在进行的任务时，一句纯否定约束（“不要保存”“不要点那个”）不是完整任务：
        # 不要把它当新任务启动（常出现在 stop 后残留的转写里）。直接提示用户说完整任务。
        if parsed.negated:
            self._noop(d, "现在没有正在执行的任务，先告诉我你要做什么。")
            return

        # idle / listening / finished / stopped / error（或没有当前任务）：开始新任务。
        self._clear_pending()
        self.task = payload
        self.instructions.clear()
        self.corrections.clear()
        self.last_correction = None
        self.undo_stack.clear()
        self.last_action = None
        self.finish_summary = None
        self.last_error = None
        self.state_before_pause = None
        self.state = "planning"
        d.accepted = True
        d.action = "start_task"
        d.task_changed = True
        d.message = f"收到：{payload}"
        d.cue = "task"
        self._call_hook(d, "on_task", payload, d)


# --------------------------------------------------------------------------- #
# 命令行自测：python voice_intents.py "往右一点" ["停" ...]
# --------------------------------------------------------------------------- #

if __name__ == "__main__":  # pragma: no cover
    import json
    import sys

    _state = VoiceInteractionState()
    _state.start_listening()
    if len(sys.argv) > 1:
        for _arg in sys.argv[1:]:
            _dec = _state.submit(_arg)
            print(json.dumps(_dec.to_dict(), ensure_ascii=False))
    else:
        for _line in sys.stdin:
            _line = _line.strip()
            if not _line:
                continue
            _dec = _state.submit(_line)
            print(json.dumps(_dec.to_dict(), ensure_ascii=False))
