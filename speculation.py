"""推测预定位（Speculative Grounding）—— 语音尚未结束时提前调用快眼。

背景（见 ``research/latency/speculation/report.md``）
----------------------------------------------------
Qwen realtime 的 ``conversation.item.input_audio_transcription.delta`` 在
``speech_started`` 后很快就开始到达，事件里：

* ``text``  —— 已经稳定的转写前缀（说话尚未结束时通常为空）；
* ``stash`` —— 尚未稳定的尾部（会随每个 delta 重写，可能带句号/问号）。

因此用户还没说完时，就已经能拿到 ``text + stash`` 这样的部分转写。本模块从
部分转写里保守地抽出“目标描述”，在后台线程里提前调用一次快眼（grounder），
等最终指令到达 ``locate(frame, instruction)`` 时，如果目标匹配、画面没变、
结果还在 TTL 内，就直接复用这次预定位结果，省掉一次完整的 grounder 延迟。

设计边界
--------
* 本模块 **不执行任何鼠标/键盘/GUI 动作**，只负责“提前定位”。是否点击、点哪里、
  置信度门控、点击后验证仍由 ``vision_policy.FastVisualPointer`` 与 engine 决定。
* 本模块 **不修改** 任何 grounder 内部状态；底层 grounder 可以是任意的
  ``locate(frame, instruction, ...)`` / ``ground(request)`` 实现（``HFGrounder``、
  ``ApiGrounder``、测试 fake 均可）。
* 预取结果只会作为“候选定位”被复用；任何异常、超时、目标不匹配、帧变化、
  TTL 过期、失败结果都会 **安全回退** 到 ``base.locate`` 重新定位。

公开 API
--------
``extract_target_guess(partial_text) -> str | None``
    从（部分）口语转写中抽取目标描述；太短/无意义/明显不完整返回 ``None``。

``target_matches(spec_target, instruction, threshold=0.72) -> bool``
    判断预取目标与最终指令是否指向同一目标（含位置/颜色冲突保护）。

``SpeculativeGrounder(grounder, *, frame_provider=None, ...)``
    grounder 包装器：``locate(frame, instruction, *, request_id=None, **kwargs)``、
    ``note_partial(text)``、``warmup``、``close``、``snapshot``、``name``/``backend``。

环境变量（显式构造参数优先于 env）
----------------------------------
``LUOZI_SPECULATION``                       默认 ``1``；``0/false/off/no`` 时透明代理，不启线程
``LUOZI_SPECULATION_MAX_ATTEMPTS``          默认 ``4``（speed-first，每次 utterance 最多预取次数）
``LUOZI_SPECULATION_DEBOUNCE_S``            默认 ``0.06``
``LUOZI_SPECULATION_TTL_S``                 默认 ``8.0``
``LUOZI_SPECULATION_MATCH_THRESHOLD``       默认 ``0.72``
``LUOZI_SPECULATION_WAIT_S``                默认 ``2.2``（等待在飞预取的预算）
``LUOZI_SPECULATION_CHANGE_THRESHOLD``      默认 ``0.75``（目标变化多大才再发一次）
``LUOZI_SPECULATION_UTTERANCE_GAP_S``       默认 ``4.0``（自动切分新 utterance 的静默间隔）

注意：本模块只写 ``extra`` 元数据，不改变底层坐标/置信度；``latency_ms`` 会改成
本次复用的耗时（很小），底层原始耗时保存在 ``extra["speculative_original_latency_ms"]``。
"""

from __future__ import annotations

import copy
import dataclasses
import inspect
import os
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping
from difflib import SequenceMatcher
from typing import Any

__all__ = [
    "DEFAULT_MATCH_THRESHOLD",
    "SpeculativeGrounder",
    "extract_target_guess",
    "is_speculation_enabled",
    "normalize_target",
    "target_matches",
]

# ---------------------------------------------------------------------------
# 可调默认值
# ---------------------------------------------------------------------------
DEFAULT_MATCH_THRESHOLD = 0.72
DEFAULT_TARGET_CHANGE_THRESHOLD = 0.75
DEFAULT_DEBOUNCE_S = 0.06
DEFAULT_TTL_S = 8.0
DEFAULT_WAIT_FOR_INFLIGHT_S = 2.2
DEFAULT_MAX_ATTEMPTS = 4
DEFAULT_UTTERANCE_GAP_S = 4.0

#: 目标互相包含时额外要求的最低字符相似度。避免
#: “保存按钮” vs “保存按钮旁边的取消按钮” / “保存按钮” vs “取消按钮” 这类误命中。
CONTAINMENT_MIN_RATIO = 0.86
#: 短目标/低相似度场景下的字符二连（bigram）Dice 下限，过滤“只共享一个通用词”的假相似。
BIGRAM_FLOOR = 0.50
#: 英文/混合目标在词集合不一致时额外要求的相似度。
EN_WORD_MISMATCH_MIN_RATIO = 0.90


# ---------------------------------------------------------------------------
# 文本归一化 / 目标抽取
# ---------------------------------------------------------------------------
_PUNCT_CHARS = "，。！？、；：,.!?;:\"'“”‘’「」『』（）()【】[]{}<>《》…—–-~·•` \t\r\n\u3000"
_QUOTE_BRACKET_CHARS = "“”‘’\"'「」『』（）()【】[]{}《》"
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_LATIN_WORD_RE = re.compile(r"[a-z][a-z0-9]*")
_ALNUM_RE = re.compile(r"[a-z0-9]+")

# 常见“泛泛而谈”的目标：单独出现没有区分度，预取只会浪费一次调用。
_GENERIC_ONLY = {
    "屏幕", "画面", "界面", "页面", "窗口", "桌面", "图像", "图片", "照片",
    "按钮", "图标", "控件", "链接", "输入框", "选项", "东西", "玩意", "内容",
    "这个", "那个", "这些", "那些", "这里", "那里", "这儿", "那儿", "这边", "那边",
    "它", "它们", "什么", "哪个", "哪些", "哪里", "哪儿", "谁",
    "数字", "颜色", "文字", "文本", "图片", "图像", "标题", "标签", "名字",
    "左边", "右边", "上边", "下边", "上面", "下面", "中间", "中央", "前面", "后面",
    "旁边", "附近", "里面", "外面", "左侧", "右侧", "顶部", "底部", "中心",
    "最大", "最小", "最多", "最少", "最高", "最低", "最长", "最短", "最好",
    "红色", "蓝色", "绿色", "黄色", "黑色", "白色", "紫色", "橙色", "粉色", "灰色",
    "一下", "看看", "看", "找", "找一下", "点", "点击", "按", "打开", "关闭", "选择",
    "那个按钮", "这个按钮", "那个图标", "这个图标", "屏幕上的按钮", "屏幕上按钮",
    "那个选项", "这个选项", "它那个", "好", "好的", "行", "嗯", "啊", "哦", "噢",
    "总共", "一共", "大约", "大概", "到底", "究竟", "现在", "目前", "当前", "具体",
    "主要", "大约", "左右", "上下", "左右", "其余", "其他", "别的",
    "就行", "即可", "好了", "行了", "可以了", "这样", "这样吧", "完毕", "收工",
    "随便", "随意", "都行", "都可以", "没事", "不用了", "不客气", "好的谢谢",
}

#: 整句只有“完成后结束/结束后/然后结束/就行”这类收尾话术（不是目标）。
_PURE_CLOSING_RE = re.compile(
    r"^(?:"
    r"(?:然后|接着|随后|最后|操作|全部|都)?(?:完成|完事|做完|弄完|搞定|结束)(?:之后|以后|后|了)"
    r"(?:就|再|请|直接)?(?:结束|完成|退出|停止|收工|关闭|返回|就行|即可|好了|吧)?"
    r"|(?:然后|接着|随后|最后|就|再)(?:结束|完成|退出|停止|收工|关闭|返回|就行|即可|好了|吧)?"
    r"|(?:完成|结束|做完|弄完|搞定)(?:就|再|请|直接)(?:结束|完成|退出|停止|收工|关闭|返回|就行|即可|好了)?"
    r"|就行|即可|好了|行了|可以了|这样吧|这样就行"
    r")$"
)
_GENERIC_PREFIX_BASES = ("屏幕", "画面", "界面", "页面", "窗口", "桌面", "图片", "图像", "照片")
_GENERIC_PREFIX_SUFFIXES = ("", "上", "中", "里", "上的", "中的", "里的", "上面", "中间", "里面", "上边", "上方的", "上方", "下方的", "下方")
_EXTRA_GENERIC_PREFIXES = (
    "当前屏幕", "当前画面", "当前界面", "当前页面", "当前窗口", "整个屏幕", "整个画面",
    "整个桌面", "这个屏幕", "这个画面", "这张图", "这张图片", "图中", "图上", "图里",
    "图中的", "图上的", "图里的", "图片中", "图片上", "图片里", "图片中的", "图片上的",
    "图片里的",
)


def _build_generic_prefixes() -> tuple[str, ...]:
    items: set[str] = set(_EXTRA_GENERIC_PREFIXES)
    for base in _GENERIC_PREFIX_BASES:
        for suffix in _GENERIC_PREFIX_SUFFIXES:
            items.add(base + suffix)
    # 包含关系的长前缀优先：如“屏幕上的”先于“屏幕上”先于“屏幕”。
    return tuple(sorted(items, key=len, reverse=True))


_GENERIC_PREFIXES = _build_generic_prefixes()

_DANGLING_END_CHARS = set(
    "的地得是在和与或把被对向往从给为那这个些之其并且跟同及以于就还也都很大太更最不没无着过"
    "吧呢啊呀哦嘛哈啦了吗么嗯咯哇按击拖滚滑输填"
)
_INCOMPLETE_ADJ_SUFFIXES = (
    "最大", "最小", "最多", "最少", "最高", "最低", "最左", "最右", "最上", "最下",
    "最长", "最短", "最好", "最亮", "最暗", "最明显", "最贵", "最便宜",
)
_POSITION_WORDS = (
    "左边", "右边", "上边", "下边", "前边", "后边", "左侧", "右侧", "左面", "右面",
    "上面", "下面", "前面", "后面", "左方", "右方", "上方", "下方", "中间", "中央",
    "中心", "正中", "顶部", "底部", "顶端", "底端", "旁边", "附近", "周围", "里面",
    "外面", "这里", "那里", "这儿", "那儿", "这边", "那边", "左上", "左下", "右上",
    "右下", "靠左", "靠右", "靠上", "靠下", "最左", "最右", "最上", "最下",
    "left", "right", "top", "bottom", "middle", "center", "centre", "upper", "lower",
)
_LEADING_INTERROGATIVES = (
    "哪个", "哪一个", "哪些", "哪里", "哪儿", "什么", "谁", "怎么", "怎样", "为什么",
    "哪", "几", "多少", "是不是", "有没有", "能不能", "可不可以",
)
_EN_LEADING_INTERROGATIVES = {
    "what", "where", "which", "who", "whom", "whose", "how", "when", "why",
    "is", "are", "was", "were", "do", "does", "did", "can", "could", "would",
    "should", "will", "shall", "may", "might",
}
_EN_GENERIC_ONLY = {
    "it", "that", "this", "these", "those", "one", "thing", "things", "something",
    "anything", "nothing", "button", "thebutton", "abutton", "thebutton", "icon",
    "theicon", "link", "thelink", "box", "input", "field", "option", "item",
    "screen", "thescreen", "page", "thepage", "window", "thewindow", "desktop",
    "ui", "stuff", "here", "there", "yes", "no", "okay", "yesplease", "you",
    "them", "us", "me", "thisbutton", "thatbutton", "thisicon", "thaticon",
    "thisone", "thatone", "buttonon", "theone",
}
_EN_DANGLING_WORDS = {
    "the", "a", "an", "of", "to", "with", "and", "or", "for",
    "is", "are", "was", "were", "that", "this", "which", "what", "where", "please",
    "from", "by", "as", "into", "onto", "about",
}

# 中文动作前缀（长词优先）。单字动词带“名词成形”保护，避免把“按钮/选项/按键”拆坏。
_ZH_ACTION_PREFIXES = (
    "用鼠标点击一下", "用鼠标点击", "用鼠标点一下", "用鼠标点开", "用鼠标点",
    "鼠标点击一下", "鼠标点击", "鼠标点一下", "鼠标点开", "鼠标点",
    "点击一下", "点击", "点一下", "点开", "点那个", "点这个", "点一下那个", "点一下这个",
    "单击一下", "单击", "双击一下", "双击", "右击", "右键点击", "左键点击", "右键单击", "左键单击",
    "按一下", "按下", "选择一下", "选择", "选中", "选一下", "选一下那个", "打开一下", "打开",
    "关闭", "关掉", "关一下", "拖动一下", "拖动", "拖拽", "拖到", "拖到那个",
    "移动鼠标到", "移动鼠标至", "移动鼠标", "鼠标移动到", "鼠标移到", "鼠标移至",
    "把鼠标移动到", "把鼠标移到", "把鼠标移动至", "把鼠标移", "移到", "移动到", "移至",
    "挪到", "滚动到", "滚动至", "滚动一下", "滚动", "滑到", "滑到那个",
    "输入一下", "输入", "填写", "填入", "键入", "找到那个", "找到", "定位到", "定位",
    "指向", "对准", "看往", "看一下", "看看", "查看", "切换到", "切换至", "切到",
    "进入", "回到", "返回到", "返回", "跳到", "跳转到", "打开那个", "打开这个",
    "移到那个", "移到这个", "移到", "找到这个", "找到那个", "选中那个", "选中这个",
)
_ZH_ACTION_SINGLE = {
    "点": "滴子心儿击",
    "按": "钮键照压",
    "选": "项择手",
    "拖": "鞋把",
}
_ZH_LEAD_FILLERS = (
    "麻烦你帮我", "麻烦帮我", "麻烦你", "麻烦", "请你帮我", "请你", "请帮我", "请",
    "帮我", "帮忙", "劳驾", "能不能帮我", "能不能", "可以帮我", "可以", "可不可以",
    "把", "将",
     "可否", "你能帮我", "你能", "您能", "你帮我", "我想请你", "我想让你", "我想知道",
    "想知道", "告诉我", "跟我说", "说一下", "说说", "问一下", "请问一下", "请问",
    "你知道", "你知不知道", "你来看", "你看", "来看", "来看一下", "看下",
    "你好", "您好", "哈喽", "嗨", "喂", "早上好", "晚上好", "下午好", "hello there",
    "excuse me", "good morning", "good afternoon", "good evening",
    "嗯嗯", "嗯哼", "呃呃", "额额", "那个那个", "这个这个", "然后", "接着",
    "那个", "这个", "那些", "这些",
    "就是", "那么", "好的", "好吧", "行吧", "那行", "首先", "先", "hello", "hi", "hey",
    "please", "kindly", "could you please", "could you", "can you", "would you please",
    "would you", "will you", "i want you to", "i would like you to", "i'd like you to",
    "i want to", "i'd like to", "help me", "go ahead and", "let's", "lets", "just",
    "so", "um", "uh", "well", "now",
)
_ZH_RISKY_LEAD = {"嗯", "呃", "额", "啊", "哦", "噢", "哎", "诶", "那", "这", "好", "行", "就", "哈", "嘿", "喂"}
_ZH_ACTION_STARTERS = _ZH_ACTION_PREFIXES + ("嗯", "呃", "额", "啊", "哦", "噢", "哎", "诶", "那", "这", "好", "行")
_ZH_TRAILING_PARTICLES = (
    "谢谢你", "谢谢", "多谢", "拜托", "好吗", "行吗", "可以吗", "行不行", "好不好", "好嘛",
    "吧", "呀", "啊", "呢", "嘛", "哦", "哈", "啦", "呗", "了", "么", "吗", "咯", "哇", "嗯", "是",
)
_ZH_TRAILING_LOCATIVES = ("上面", "里面", "那边", "这边", "那里", "这儿", "这儿", "上", "里", "中")
_ZH_ACTION_TAIL_STRIP = ()

# 多动作句：“先点击 A，然后点击 B” → 只取第一个目标（A）。
_CHAIN_VERBS = (
    "点击", "点一下", "点开", "点那个", "点这个", "点一下那个", "点一下这个", "点",
    "单击", "双击", "右击", "按一下", "按下", "按", "选择", "选中", "选一下", "打开",
    "关闭", "关掉", "拖动", "拖拽", "移动", "移到", "滚动", "输入", "填写", "填入",
    "找到", "定位", "指向", "查看", "看一下", "看看", "切换到", "进入", "回到", "返回",
    "跳到", "结束", "完成", "退出", "停止", "收工", "搞定", "关闭", "保存", "提交",
)
_ZH_CHAIN_MARKER_RE = re.compile(
    r"(?:[，,。；;]\s*)?(?:然后|接着|随后|接下来|之后再|之后|再接着|然后再|完了之后|完后|"
    r"(?:完成|结束|做完|弄完|搞定)(?:之后|以后|后)|并且|并|同时|再)"
    r"\s*(?:再|就|请|直接|记得)?\s*"
)
# 常见收尾话术：“完成后结束/结束之后退出/就行/即可/that's all/and then finish”。
_ZH_CLOSING_RES = (
    # 保存按钮，完成后结束 / 点击完成后结束 / 搞定后就退出
    re.compile(
        r"(?:[，,。；;]\s*)?(?:操作|点击|处理|做|弄|执行|全部|都|保存|选择|输入|填写|设置|打开|关闭|选好|点好)?"
        r"(?:完成|完事|做完|弄完|搞定|结束)(?:之后|以后|后|了)?\s*"
        r"(?:就|再|请|直接|记得)?\s*"
        r"(?:结束|完成|退出|停止|收工|关闭|返回|就行|即可|就好了|好了|就行|吧|ok|OK)\s*[。.!！~～]?$"
    ),
    # 保存按钮，然后结束 / 接着退出 / 随后完成
    re.compile(
        r"(?:[，,。；;]\s*)?(?:然后|接着|随后|最后|之后|以后|完后|后|弄完|做完|选完|点完|输入完)\s*"
        r"(?:再|就|请|直接|记得)?\s*"
        r"(?:结束|完成|退出|停止|收工|关闭|返回|就行|即可|好了|吧|finish|exit|stop|done)\s*[。.!！~～]?$",
        re.I,
    ),
    # 保存按钮，完成后。 / 保存按钮，结束后。 / 保存按钮后结束。
    re.compile(
        r"(?:[，,。；;]\s*)?(?:完成后|完事后|做完后|做完之后|弄完后|弄完之后|操作完成后|全部完成后|"
        r"搞定后|搞定之后|结束后|结束之后|完成之后|选完后|点完后|完后|之后|以后|完后|了之后|了以后|后)\s*[。.!！~～]?$"
    ),
    # 保存按钮，就好。/ 保存按钮，就行了。
    re.compile(r"(?:[，,。；;]\s*)(?:就这样|这样就行|这样就好|就可以了|就行|好了|完毕|收工|就这样吧)\s*[。.!！~～]?$"),
    # 保存按钮，完成。 / 保存按钮，结束。
    re.compile(r"(?:[，,。；;]\s*)(?:完成|结束|退出|停止|收工|搞定|完毕)\s*[。.!！~～]?$"),
    # 保存按钮就行 / 保存按钮即可（无逗号也常见）。
    re.compile(r"(?:就行|即可|就好了|就好|就行了)\s*[。.!！~～]?$"),
)
_EN_CLOSING_RES = (
    re.compile(
        r"(?:[,;.]?\s*)(?:and\s+)?(?:then\s+)?(?:finish|exit|stop|end|close\s+it|be\s+done)\s*[.!]?$",
        re.I,
    ),
    re.compile(
        r"(?:[,;.]?\s*)(?:when|after)\s+(?:done|finished|that|clicking|completing|finishing)"
        r"(?:\s*,?\s*(?:finish|exit|stop|end|close\s+it|be\s+done))?\s*[.!]?$",
        re.I,
    ),
    re.compile(r"(?:[,;.]?\s*)(?:that'?s\s+all|that'?s\s+it|and\s+that'?s\s+it)\s*[.!]?$", re.I),
)


def _strip_chained_actions(s: str) -> str:
    """只取多动作句的第一个动作：“点击 A，然后点击 B” → “点击 A”。"""
    for m in _ZH_CHAIN_MARKER_RE.finditer(s):
        tail = s[m.end():]
        marker = m.group(0)
        # “点击完成后结束”里的“完成后”是收尾话术，交给 _strip_closing_phrases 处理；
        # 只有后面跟的是动作（“完成后点击确定”）才在这里截断。
        if marker.rstrip().endswith(("后", "之后", "以后")) and tail.startswith(
            ("结束", "完成", "退出", "停止", "收工", "搞定", "关闭", "返回", "就行", "即可", "好了", "吧")
        ):
            continue
        if any(tail.startswith(v) for v in _CHAIN_VERBS):
            return _strip_edges(s[: m.start()])
    for pat in (
        r"(?:[,;.]?\s*)(?:and\s+)?then\s+(?=(?:click|tap|press|select|open|close|move|scroll|drag|type|enter|finish|exit|stop)\b)",
        r"(?:[,;.]?\s*)(?:and\s+then|after\s+that)\s+(?=(?:click|tap|press|select|open|close|move|scroll|drag|type|enter|finish|exit|stop)\b)",
    ):
        m = re.search(pat, s, re.I)
        if m:
            return _strip_edges(s[: m.start()])
    return s


def _strip_closing_phrases(s: str) -> str:
    """去掉句尾“完成后结束/结束之后/就行/that's all”等收尾话术（不误伤“完成按钮”）。"""
    changed = True
    guard = 0
    while changed and s and guard < 6:
        guard += 1
        changed = False
        s = _strip_edges(s)
        for pat in _ZH_CLOSING_RES + _EN_CLOSING_RES:
            new = pat.sub("", s)
            new = _strip_edges(new)
            # 只有当收尾话术前面还留有内容时才剥；整句就是 “finish/完成后结束” 时保留，
            # 由校验（纯收尾话术 → None）或目标标签（“Finish 按钮”）处理。
            if new and new != s:
                s = new
                changed = True
                break
    return s


def _basic_norm(text: str) -> str:
    """仅做 NFKC + 小写 + 去空白/标点，用于匹配/连续性判断。"""
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    s = "".join(ch for ch in s if ch not in _PUNCT_CHARS and ch not in _QUOTE_BRACKET_CHARS and not ch.isspace())
    return s


def _strip_edges(s: str) -> str:
    return s.strip(_PUNCT_CHARS + _QUOTE_BRACKET_CHARS)


def _strip_generic_prefix(text: str) -> str:
    """去掉“屏幕上/画面中/当前界面”这类无区分度的通用场景前缀（只去一次）。"""
    s = text.strip()
    for prefix in _GENERIC_PREFIXES:
        if s.startswith(prefix) and len(s) > len(prefix):
            rest = s[len(prefix):]
            rest = rest.lstrip("的 ")
            if rest:
                # “屏幕中央/画面上方/屏幕中间”里的 中/上 是方位词的一部分，不能当后缀剥掉。
                if prefix.endswith("上") and rest[0] in "面方边侧部头角下":
                    continue
                if prefix.endswith("中") and rest[0] in "央间心部层":
                    continue
                if prefix.endswith("里") and rest[0] in "面边部头":
                    continue
                return rest
    return s


# ---- 语音里的“答题格式”尾巴与问句尾巴 ------------------------------------
_ZH_ANSWER_FORMAT_RE = re.compile(
    r"(?:[，,。；;]\s*)?(?:请|只需要|只要|只用|只需)?只(?:需要|要|用)?"
    r"(?:回答|说出|说|输出|告诉我|写|填|给|报|选|要|保留|用|回答出|讲出)"
    r"[^，。！？,.!?；;]*$"
)
_EN_ANSWER_FORMAT_RE = re.compile(
    r"(?:[,.;]\s*)?(?:(?:please|just|only)\s+)?"
    r"(?:only\s+)?(?:answer|reply|respond|say|output|write|give|tell\s+me|return|state)"
    r"\s+(?:only\s+|just\s+|with\s+|back\s+)?(?:the\s+)?[a-z0-9 ]*$",
    re.IGNORECASE,
)
_ZH_QUESTION_TAILS = (
    "是多少", "是什么颜色", "是什么东西", "是什么", "是啥", "是哪个", "是哪一个", "是哪一位",
    "在哪里", "在哪儿", "在什么地方", "在什么位置", "在哪个位置", "长什么样", "长什么样子",
    "什么颜色", "什么形状", "有多大", "多高", "多宽", "多长", "有几个", "有多少",
    "怎么读", "怎么写", "怎么拼", "叫什么", "叫啥", "是干什么的", "是做什么的",
    "有什么用", "什么意思", "为什么呢", "是怎么回事", "有没有", "是否", "能不能",
    "可不可以", "对不对", "是不是", "是什么字", "是什么字儿", "是哪儿", "是哪里",
)
_EN_QUESTION_FRAMES = (
    (re.compile(r"^(?:what|which)\s+(?:color|colour)\s+(?:is|are)\s+(.+?)$", re.I), 1),
    (re.compile(r"^what\s+does\s+(.+?)\s+say\s*$", re.I), 1),
    (re.compile(r"^what\s+is\s+the\s+text\s+of\s+(.+?)$", re.I), 1),
    (re.compile(r"^what\s+(?:is|are)\s+(.+?)$", re.I), 1),
    (re.compile(r"^where\s+(?:is|are)\s+(.+?)$", re.I), 1),
    (re.compile(r"^which\s+(?:one|button|icon|item|option)?\s*(?:is|are)\s+(.+?)$", re.I), 1),
)
_EN_QUESTION_TAILS = (
    re.compile(r"\s+(?:is|are)\s+what\s+colou?r\s*$", re.I),
    re.compile(r"\s+(?:is|are)\s+where\s*$", re.I),
)


def _strip_zh_answer_format(s: str) -> str:
    """去掉“只回答数字/只说出颜色”这类答题格式要求（通常在句尾）。"""
    m = _ZH_ANSWER_FORMAT_RE.search(s)
    if m and m.start() > 0:
        return _strip_edges(s[: m.start()])
    if m and m.start() == 0:
        return ""
    return s


def _strip_en_answer_format(s: str) -> str:
    m = _EN_ANSWER_FORMAT_RE.search(s)
    if m and m.start() > 0:
        return _strip_edges(s[: m.start()])
    if m and m.start() == 0:
        return ""
    return s


def _strip_question_tail(s: str) -> str:
    """去掉问句尾巴（“是多少/是什么颜色/在哪里”），保留前面的目标描述。"""
    best: int | None = None
    for tail in _ZH_QUESTION_TAILS:
        idx = s.find(tail)
        if idx > 0:
            if best is None or idx < best:
                best = idx
    if best is not None:
        return _strip_edges(s[:best])
    for pat in _EN_QUESTION_TAILS:
        new = pat.sub("", s).strip()
        if new != s.strip():
            return _strip_edges(new)
    return s


def _apply_en_question_frame(s: str) -> str:
    low = s.strip()
    for pat, group in _EN_QUESTION_FRAMES:
        m = pat.match(low)
        if m:
            return _strip_edges(m.group(group))
    return low


def _strip_leading_fillers(s: str) -> str:
    changed = True
    while changed and s:
        changed = False
        s = _strip_edges(s)
        low = s.lower()
        # “OK, click save” 里的 OK 只在后跟标点时当语气词剥；避免吃掉按钮标签 “OK”。
        m = re.match(r"^(?:ok|okay|alright|right)\b\s*[,，。.!?;:]\s*", s, re.I)
        if m:
            s = _strip_edges(s[m.end():])
            changed = True
            continue
        for f in _ZH_LEAD_FILLERS:
            if low.startswith(f):
                rest = s[len(f):]
                if f.isascii():
                    # 英文 filler 要求词边界（避免 "hi" 吃掉 "hidden"）。
                    if rest and (rest[0].isalnum() or rest[0] == "_"):
                        continue
                rest_stripped = _strip_edges(rest)
                if not rest_stripped:
                    s = ""
                    changed = True
                    break
                s = rest_stripped
                changed = True
                break
        if changed:
            continue
        # 高风险单字语气词：只有后面紧跟标点/动作/另一语气词时才剥。
        for f in ("嗯", "呃", "额", "啊", "哦", "噢", "哎", "诶", "那", "这", "好", "行", "就", "喂"):
            if s.startswith(f):
                rest = s[len(f):]
                if not rest:
                    s = ""
                    changed = True
                    break
                if rest[0] in _PUNCT_CHARS or rest[0].isspace():
                    s = _strip_edges(rest)
                    changed = True
                    break
                if any(rest.startswith(a) for a in _ZH_ACTION_STARTERS) or any(
                    rest.startswith(x) for x in _ZH_LEAD_FILLERS
                ):
                    s = rest
                    changed = True
                    break
        # 英文冠词/指示词（作为目标描述的开头可以去掉）。
        m = re.match(r"^(?:the|a|an|this|that|these|those)\s+(.+)$", s, re.I)
        if m:
            s = m.group(1).strip()
            changed = True
    return s


#: 这些“指针动词 + 泛称宾语”（如“点击按钮/选择按钮/点一下它”）是纯指令，不是目标。
#: 注意：返回/打开/关闭/进入/切换等也常是按钮标签（“返回按钮/关闭按钮”）的一部分，不算在内。
_POINTER_VERBS = (
    "用鼠标点击一下", "用鼠标点击", "用鼠标点一下", "用鼠标点开", "用鼠标点",
    "鼠标点击一下", "鼠标点击", "鼠标点一下", "鼠标点开", "鼠标点",
    "点击一下", "点击", "点一下", "点开", "点那个", "点这个", "点一下那个", "点一下这个",
    "单击一下", "单击", "双击一下", "双击", "右击", "右键点击", "左键点击", "右键单击", "左键单击",
    "按一下", "按下", "选择一下", "选择", "选中", "选一下",
    "拖动一下", "拖动", "拖拽", "移动鼠标到", "移动鼠标至", "移动鼠标", "鼠标移动到", "鼠标移到",
    "鼠标移至", "把鼠标移动到", "把鼠标移到", "把鼠标移动至", "把鼠标移", "移到", "移动到", "移至",
    "滚动一下", "滚动", "输入一下", "输入", "填写", "填入", "键入", "找到那个",
    "找到", "定位到", "定位", "指向", "对准", "看往", "看一下", "看看", "查看",
)


def _candidate_ok(rest: str) -> bool:
    """动作剥离后的候选是否像一个可预取的目标（先预览性去掉句尾语气词）。"""
    preview = _strip_trailing_tails(rest)
    preview = _strip_edges(preview)
    if not preview:
        return False
    if _is_fragment_or_generic(preview):
        return False
    return True


def _strip_leading_actions(s: str) -> str:
    """剥动作前缀；带“目标感知”保护，避免把“返回按钮/关闭按钮”剥成“按钮”。

    若剥掉动作后剩下的只是泛称/不完整片段：
    * 若该动作是“指针动词”（点击/选择/找到…），整句就是无具体目标的指令 → 返回空串；
    * 否则（返回/关闭/打开等也常是按钮标签的一部分）保留原串作为目标。
    """
    changed = True
    while changed and s:
        changed = False
        s = _strip_edges(s)
        low = s.lower()
        for f in _ZH_ACTION_PREFIXES:
            if low.startswith(f):
                rest_raw = _strip_edges(s[len(f):])
                rest_preview = _strip_edges(_strip_trailing_tails(rest_raw))
                if not rest_raw:
                    # “点击一下/按一下” 这类纯动作 → 无目标。
                    if f in _POINTER_VERBS:
                        return ""
                    s = ""
                    changed = True
                    break
                if not _candidate_ok(rest_raw):
                    if any(rest_raw.startswith(x) for x in (_ZH_ACTION_PREFIXES + _ZH_LEAD_FILLERS)):
                        s = rest_raw
                        changed = True
                        break
                    if f in _POINTER_VERBS:
                        return ""
                    break
                s = rest_preview
                changed = True
                break
        if changed or not s:
            if not s:
                return ""
            continue
        for verb, guard in _ZH_ACTION_SINGLE.items():
            if s.startswith(verb) and len(s) > 1 and s[1] not in guard:
                rest_raw = _strip_edges(s[1:])
                rest_preview = _strip_edges(_strip_trailing_tails(rest_raw))
                if not rest_raw:
                    if verb == "点":
                        return ""
                    break
                if not _candidate_ok(rest_raw) and not any(
                    rest_raw.startswith(x) for x in (_ZH_ACTION_PREFIXES + _ZH_LEAD_FILLERS)
                ):
                    if verb == "点":
                        return ""
                    break
                s = rest_preview
                changed = True
                break
        if changed:
            continue
        # 英文动作前缀（要求词边界）。
        for f in _EN_ACTION_PREFIXES:
            m = re.match(re.escape(f) + r"(?:\s+|$)", low)
            if m:
                rest_raw = _strip_edges(s[m.end():])
                rest_preview = _strip_edges(_strip_closing_phrases(rest_raw))
                if not rest_raw:
                    return ""
                if not _candidate_ok(rest_raw) and not any(
                    rest_raw.lower().startswith(x) for x in _EN_ACTION_PREFIXES
                ):
                    if f in {"click", "click on", "tap", "tap on", "select", "choose", "pick",
                             "double click", "double-click", "double click on", "double-click on",
                             "right click", "right-click", "left click", "left-click",
                             "move to", "move", "hover", "hover over", "press", "press on", "hit"}:
                        return ""
                    break
                s = rest_preview
                changed = True
                break
        if changed:
            continue
        # "在屏幕上的保存按钮" → 去掉句首“在”。
        if s.startswith("在"):
            rest = s[1:]
            if any(rest.startswith(p) for p in _GENERIC_PREFIXES):
                s = rest
                changed = True
    return s


_EN_ACTION_PREFIXES = (
    "double click on", "double-click on", "double click", "double-click", "double tap",
    "right click on", "right-click on", "right click", "right-click",
    "left click on", "left-click on", "left click", "left-click", "click on", "click",
    "tap on", "tap", "press on", "press", "hit", "select", "choose", "pick",
    "open", "close", "go to", "go", "navigate to", "navigate", "switch to", "switch",
    "move the mouse to", "move the mouse over", "move mouse to", "move to", "move",
    "hover over", "hover", "point to", "point at", "drag the", "drag", "scroll to",
    "scroll down to", "scroll", "find the", "find", "locate the", "locate",
    "look at", "look for", "show me", "take me to", "bring me to", "focus on",
    "click on the", "click the", "tap on the", "tap the", "press the",
)


def _strip_trailing_tails(s: str) -> str:
    changed = True
    while changed and s:
        changed = False
        s = _strip_edges(s)
        for suffix in _ZH_TRAILING_PARTICLES:
            if len(s) > len(suffix) and s.endswith(suffix) and _CJK_RE.search(suffix):
                s = _strip_edges(s[: -len(suffix)])
                changed = True
                break
        if changed:
            continue
        for suffix in _ZH_TRAILING_LOCATIVES:
            if len(s) > len(suffix) and s.endswith(suffix) and _CJK_RE.search(s):
                # “按钮上/输入框里/菜单中” → 去掉方位助词；“保存按钮上” 保留主体。
                rest = _strip_edges(s[: -len(suffix)])
                if rest and _CJK_RE.search(rest):
                    s = rest
                    changed = True
                    break
        if changed:
            continue
        # 句尾没说完的连接词（“点击保存按钮，然后”）。
        for suffix in ("然后", "接着", "随后", "接下来", "之后再", "并且", "同时", "完了", "完后", "之后", "以后", "再"):
            if len(s) > len(suffix) and s.endswith(suffix):
                s = _strip_edges(s[: -len(suffix)])
                changed = True
                break
        if changed:
            continue
        # “把保存按钮点一下/帮我将保存按钮点开” → 去掉句尾动作补语。
        for suffix in ("点一下", "点击一下", "点开", "按一下", "单击一下", "双击一下", "选一下",
                       "打开一下", "关一下", "拖一下", "滚动一下", "看一下", "找一下", "填一下",
                       "输一下", "点它", "点击它", "点一下它"):
            if len(s) > len(suffix) and s.endswith(suffix):
                rest = _strip_edges(s[: -len(suffix)])
                if rest and not _is_fragment_or_generic(rest):
                    s = rest
                    changed = True
                    break
        if changed:
            continue
        m = re.search(r"\s+(?:please|thanks|thank you|for me|now|ok|okay)\s*$", s, re.I)
        if m:
            s = _strip_edges(s[: m.start()])
            changed = True
    return s


def _collapse_spaces(s: str) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    # 中文之间的空格去掉（ASR 偶尔会在词间插空格）；中英之间保留一个空格。
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", s)
    return s.strip()


def _is_fragment_or_generic(core: str) -> bool:
    """判断清洗后的核心是否属于“不完整片段/泛称/纯问句”。"""
    if not core:
        return True
    if len(set(core)) == 1 and len(core) > 1:
        return True
    if core in _GENERIC_ONLY:
        return True
    if _PURE_CLOSING_RE.match(core):
        return True
    low = core.lower()
    if low in _EN_GENERIC_ONLY or _basic_norm(core) in _EN_GENERIC_ONLY:
        return True
    if any(core.startswith(x) for x in _LEADING_INTERROGATIVES):
        return True
    if _CJK_RE.search(core):
        if core[-1] in _DANGLING_END_CHARS:
            return True
        if core.endswith("最"):
            return True
        if any(core.endswith(x) for x in _INCOMPLETE_ADJ_SUFFIXES):
            return True
    # 去掉通用场景前缀后，只剩位置词/不完整形容词 → 拒绝。
    stripped = _strip_generic_prefix(core)
    if not stripped:
        return True
    if len(stripped) < 2:
        return True
    if stripped in _GENERIC_ONLY:
        return True
    if stripped.lower() in _EN_GENERIC_ONLY or _basic_norm(stripped) in _EN_GENERIC_ONLY:
        return True
    if stripped in _POSITION_WORDS or stripped in _INCOMPLETE_ADJ_SUFFIXES:
        return True
    if stripped.endswith("的") and len(stripped) <= 3:
        return True
    if stripped.endswith("最") and len(stripped) <= 4:
        return True
    if any(stripped.endswith(x) for x in _INCOMPLETE_ADJ_SUFFIXES) and len(stripped) <= 5:
        return True
    # 纯标点/纯语气词/纯符号。
    if not _CJK_RE.search(stripped) and not _LATIN_WORD_RE.search(stripped.lower()) and not _ALNUM_RE.search(stripped.lower()):
        return True
    if all(ch in "嗯嗯呃呃额额啊啊哦哦噢噢哎哎诶诶哈哈嘿嘿呵呵唔呀啦嘛呢吧吗哇咯好的行那这个了是" for ch in stripped):
        return True
    return False


def _validate_target(core: str) -> bool:
    """保守校验：过短、泛称、不完整片段、纯问句 → 不接受。"""
    if not core:
        return False
    if _is_fragment_or_generic(core):
        return False
    cjk = _CJK_RE.findall(core)
    latin_words = _LATIN_WORD_RE.findall(core.lower())
    digits = re.findall(r"\d", core)
    if cjk:
        if len(cjk) < 2 and len(latin_words) == 0 and len(digits) < 2:
            return False
    elif latin_words:
        alpha_len = sum(len(w) for w in latin_words)
        if alpha_len < 3 and core.lower() not in {"ok"}:
            return False
        low_words = core.lower().split()
        if low_words and low_words[-1] in _EN_DANGLING_WORDS:
            return False
        if low_words and low_words[0] in _EN_LEADING_INTERROGATIVES:
            return False
    elif digits:
        if len(digits) < 2:
            return False
    else:
        return False
    return True


def _clean_candidate(partial_text: str) -> str:
    """把（部分）口语文本清洗成候选目标描述；不通过校验返回空串。"""
    if not isinstance(partial_text, str):
        return ""
    raw = unicodedata.normalize("NFKC", partial_text).strip()
    if not raw:
        return ""
    s = raw
    # 1) 答题格式尾巴（“只回答数字/only answer the color”）。
    s = _strip_zh_answer_format(s)
    s = _strip_en_answer_format(s)
    s = _strip_edges(s)
    if not s:
        return ""
    # 2) 英文问句框架（what color is ... / where is ...）。
    s = _apply_en_question_frame(s)
    # 3) 循环剥：前置礼貌词/填充词 → 动作前缀 → 再剥礼貌词（例如“点击那个…”）。
    for _ in range(8):
        before = s
        s = _strip_leading_fillers(s)
        s = _strip_leading_actions(s)
        s = _strip_leading_fillers(s)
        s = _strip_edges(s)
        if s == before or not s:
            break
    if not s:
        return ""
    # 3b) 多动作句只取第一个目标；剥掉“完成后结束/结束之后/就行”等收尾话术。
    s = _strip_chained_actions(s)
    s = _strip_closing_phrases(s)
    s = _strip_edges(s)
    if not s:
        return ""
    # 4) 问句尾巴（“是多少/是什么颜色/在哪里”）。
    s = _strip_question_tail(s)
    s = _strip_edges(s)
    # 5) 再清一次可能露出来的答题格式/礼貌词。
    s = _strip_en_answer_format(s)
    s = _strip_zh_answer_format(s)
    s = _strip_leading_fillers(s)
    s = _strip_edges(s)
    if not s:
        return ""
    # 6) 句尾语气词/方位助词（“吧/呀/是/按钮上”）。
    s = _strip_trailing_tails(s)
    s = _strip_chained_actions(s)
    s = _strip_closing_phrases(s)
    s = _strip_trailing_tails(s)
    s = _strip_edges(s)
    if not s:
        return ""
    # 7) 去掉剩余标点/引号/括号（内部逗号等变空格），合并空白。
    s = "".join(" " if (ch in _PUNCT_CHARS or ch in _QUOTE_BRACKET_CHARS) else ch for ch in s)
    s = _collapse_spaces(s)
    # 8) 去掉通用场景前缀（仅当剩余部分仍像目标）。
    stripped = _strip_generic_prefix(s)
    if stripped and stripped != s and not _is_fragment_or_generic(stripped):
        s = stripped
    s = _strip_edges(s)
    # 9) 英文句首冠词/指示词再兜底一次（动作剥离后可能残留）。
    m = re.match(r"^(?:the|a|an)\s+(.+)$", s, re.I)
    if m and _CJK_RE.search(s) is None:
        s = m.group(1).strip()
    if not _validate_target(s):
        return ""
    return s


def extract_target_guess(partial_text: str) -> str | None:
    """从（部分）口语转写中抽取目标描述；保守策略，不确定时返回 ``None``。

    规则概要（实现见 ``_clean_candidate``）
    ----------------------------------------
    1. 去掉“请/麻烦/帮我/嗯/那个…”等礼貌词、语气词、填充词；
    2. 去掉“点击/点一下/打开/把鼠标移到/click/tap/open…”等动作前缀（循环剥离）；
    3. 去掉句尾语气词与方位助词（“吧/呀/是/按钮上”）；
    4. 去掉问句尾巴（“是多少/是什么颜色/在哪里/what color is…”）与答题格式
       （“只回答数字/only answer the color”）；
    5. 去掉“屏幕上/画面中/当前界面”这类无区分度场景前缀，保留位置（左/右/上/下/
       角）、外观（颜色/大小/形状）与控件名（“保存按钮/图标”）；
    6. 校验：过短（单字、单个字母）、泛称（“按钮/屏幕/数字/那个按钮”）、明显不完整
       （以“的/是/在/和/最大/左边…”结尾）或残留问句（“哪个…”）→ ``None``。

    例：
        >>> extract_target_guess("请点击右侧的保存按钮")
        '右侧的保存按钮'
        >>> extract_target_guess("屏幕上最大的数字是多少？只回答数字。")
        '最大的数字'
        >>> extract_target_guess("画面上左边那个蓝色的按钮吧")
        '左边那个蓝色的按钮'
        >>> extract_target_guess("Click the red button on the left, please.")
        'red button on the left'
        >>> extract_target_guess("点击一下") is None
        True
        >>> extract_target_guess("屏幕上的") is None
        True
    """
    try:
        return _clean_candidate(partial_text) or None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 目标匹配（安全复用预取结果的核心闸门）
# ---------------------------------------------------------------------------
_ZH_POSITION_TOKEN_GROUPS = {
    "left": ("左边", "左侧", "左面", "左方", "最左", "靠左", "左角", "左", "左上", "左下"),
    "right": ("右边", "右侧", "右面", "右方", "最右", "靠右", "右角", "右", "右上", "右下"),
    "top": ("上面", "上方", "上边", "顶部", "顶端", "最上", "靠上", "上角", "上侧", "上", "左上", "右上"),
    "bottom": ("下面", "下方", "下边", "底部", "底端", "最下", "靠下", "下角", "下侧", "下", "左下", "右下"),
    "middle": ("中间", "中央", "居中", "中心", "正中"),
    "front": ("前面", "前方", "前边", "最前", "靠前", "前"),
    "back": ("后面", "后方", "后边", "最后", "靠后", "后"),
}
_EN_POSITION_RE = {
    "left": re.compile(r"\bleft\b|\bleftmost\b"),
    "right": re.compile(r"\bright\b|\brightmost\b"),
    "top": re.compile(r"\btop\b|\bupper\b|\btopmost\b"),
    "bottom": re.compile(r"\bbottom\b|\blower\b|\bbottommost\b"),
    "middle": re.compile(r"\bmiddle\b|\bcenter\b|\bcentre\b|\bcentered\b"),
    "front": re.compile(r"\bfront\b|\bforward\b"),
    "back": re.compile(r"\bback\b|\bbackward\b|\brear\b"),
}
_COLOR_GROUPS = {
    "red": ("红色", "红", "red"),
    "blue": ("蓝色", "蓝", "blue"),
    "green": ("绿色", "绿", "green"),
    "yellow": ("黄色", "黄", "yellow"),
    "black": ("黑色", "黑", "black"),
    "white": ("白色", "白", "white"),
    "purple": ("紫色", "紫", "purple", "violet"),
    "orange": ("橙色", "橙", "orange"),
    "pink": ("粉色", "粉红", "粉", "pink"),
    "gray": ("灰色", "灰", "gray", "grey"),
    "brown": ("棕色", "棕", "褐色", "brown"),
}
_EN_STOPWORDS = {
    "the", "a", "an", "of", "to", "on", "in", "at", "with", "and", "or", "for", "is",
    "are", "this", "that", "these", "those", "please", "now", "it", "its", "button",
    "icon", "link", "item", "option", "one", "there", "here", "on", "in", "from",
    "by", "as", "into", "onto", "about", "me", "my", "your", "you",
}


def _position_tokens(s: str) -> set[str]:
    low = s.lower()
    found: set[str] = set()
    for name, words in _ZH_POSITION_TOKEN_GROUPS.items():
        if any(w in s for w in words):
            found.add(name)
    for name, pat in _EN_POSITION_RE.items():
        if pat.search(low):
            found.add(name)
    return found


def _color_tokens(s: str) -> set[str]:
    low = s.lower()
    found: set[str] = set()
    for name, words in _COLOR_GROUPS.items():
        for w in words:
            if w.isascii():
                if re.search(r"\b" + re.escape(w) + r"\b", low):
                    found.add(name)
                    break
            elif w in s:
                found.add(name)
                break
    return found


def _distinctive_words(s: str) -> set[str]:
    low = s.lower()
    words = _LATIN_WORD_RE.findall(low)
    return {w for w in words if w not in _EN_STOPWORDS}


def _bigrams(s: str) -> set[str]:
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


def _bigram_dice(a: str, b: str) -> float:
    ba, bb = _bigrams(a), _bigrams(b)
    if not ba or not bb:
        return 0.0
    return 2.0 * len(ba & bb) / (len(ba) + len(bb))


def _safe_tail(rem: str) -> bool:
    """包含关系里，多出来的尾巴是否只是语气词/答题词（无语义差异）。"""
    if not rem:
        return True
    return rem in {"吧", "呀", "啊", "呢", "嘛", "哦", "哈", "啦", "了", "么", "吗", "是", "的", "please", "now", "thanks", "ok", "okay"}


def normalize_target(text: str) -> str:
    """把目标/最终指令归一化成用于匹配的核心串（小写、去标点空格、去通用前缀）。"""
    if not isinstance(text, str):
        return ""
    extracted = extract_target_guess(text)
    base = extracted if extracted else _basic_norm(text)
    base = _strip_generic_prefix(base)
    base = _basic_norm(base)
    return base


def _target_matches_impl(a: str, b: str, threshold: float) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    # 1) 位置/方向/颜色冲突：两侧都提到且互不相交 → 一定不是同一目标。
    pa, pb = _position_tokens(a), _position_tokens(b)
    if pa and pb and not (pa & pb):
        return False
    ca, cb = _color_tokens(a), _color_tokens(b)
    if ca and cb and not (ca & cb):
        return False
    # 2) 英文/混合目标：独有词集合。
    wa, wb = _distinctive_words(a), _distinctive_words(b)
    if wa and wb:
        if not (wa & wb):
            return False
        if wa == wb:
            return True
    # 3) 只有“无语义尾巴”的包含关系可直接通过（如 “保存按钮” vs “保存按钮吧”）。
    if b.startswith(a) and _safe_tail(b[len(a):]):
        return True
    if a.startswith(b) and _safe_tail(a[len(b):]):
        return True
    ratio = SequenceMatcher(None, a, b).ratio()
    contained = (a in b) or (b in a)
    required = max(threshold, CONTAINMENT_MIN_RATIO) if contained else threshold
    if wa and wb and wa != wb:
        required = max(required, EN_WORD_MISMATCH_MIN_RATIO)
    # 4) 短目标/低相似度：要求字符 bigram 也有足够重合，过滤“只共享通用词”的假相似。
    if ratio < 0.85 and _bigram_dice(a, b) < BIGRAM_FLOOR:
        return False
    return ratio >= required


def target_matches(spec_target: str, instruction: str, threshold: float = DEFAULT_MATCH_THRESHOLD) -> bool:
    """判断预取目标 ``spec_target`` 与最终指令 ``instruction`` 是否指向同一目标。

    规则（保守，宁可不命中也不误用）：
    * 归一化后相等 → 命中；归一化会去掉礼貌词/动作前缀/问句尾巴/通用场景前缀；
    * 位置/方向（左/右/上/下/前/后/中）或颜色两侧都出现且不一致 → 直接拒绝；
    * 英文独有词集合不相交 → 拒绝；集合相同 → 命中；集合不同时提高相似度门槛；
    * 包含关系只有在“多出的部分只是语气词”或相似度 ≥ ``CONTAINMENT_MIN_RATIO``（0.86）
      时才接受，避免“保存按钮”命中“保存按钮旁边的取消按钮”；
    * 其余用 ``SequenceMatcher`` 字符相似度 ≥ ``threshold``（默认 0.72），且低相似度时
      要求 bigram Dice ≥ 0.5（过滤“保存按钮/取消按钮”这种只共享“按钮”的假相似）。
    """
    try:
        a = normalize_target(spec_target)
        b = normalize_target(instruction)
        return _target_matches_impl(a, b, float(threshold))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 结果复制 / 标注
# ---------------------------------------------------------------------------
def _clone_result(result: Any) -> Any:
    """浅拷贝底层结果（保留 raw 引用，不深拷贝图像/响应体）。"""
    if isinstance(result, Mapping):
        clone = dict(result)
        ex = clone.get("extra")
        clone["extra"] = dict(ex) if isinstance(ex, Mapping) else {}
        return clone
    if dataclasses.is_dataclass(result) and not isinstance(result, type):
        try:
            return dataclasses.replace(result)
        except Exception:
            pass
    try:
        return copy.copy(result)
    except Exception:
        return result


def _result_is_ok(result: Any) -> bool:
    """判断底层结果是否成功（兼容 dict/对象、ok/success/found 字段、坐标简写）。"""
    if result is None:
        return False
    if isinstance(result, Mapping):
        flag = result.get("ok", result.get("success", result.get("found")))
        if flag is not None:
            return bool(flag)
        return any(k in result for k in ("bbox", "point", "center", "click_point", "x", "y"))
    flag = getattr(result, "ok", None)
    if flag is None:
        flag = getattr(result, "success", None)
    if flag is None:
        flag = getattr(result, "found", None)
    if flag is not None:
        return bool(flag)
    return any(hasattr(result, k) for k in ("bbox", "point", "center", "click_point", "x", "y"))


def _annotate_result(
    result: Any,
    *,
    meta: dict[str, Any],
    lookup_ms: float,
    request_id: str | None,
) -> Any:
    """返回带 ``extra.speculative_hit=True`` 的结果副本；``latency_ms`` 改为本次复用耗时。"""
    clone = _clone_result(result)
    if isinstance(clone, Mapping):
        ex = dict(clone.get("extra") or {})
        ex.update(meta)
        clone["extra"] = ex
        clone["latency_ms"] = round(lookup_ms, 2)
        if request_id is not None:
            clone["request_id"] = request_id
        return clone
    ex = getattr(clone, "extra", None)
    ex = dict(ex) if isinstance(ex, Mapping) else {}
    ex.update(meta)
    try:
        setattr(clone, "extra", ex)
    except Exception:
        try:
            object.__setattr__(clone, "extra", ex)
        except Exception:
            # 极端不支持 extra 的结果对象：尽量把标记写成顶级属性（只读/冻结对象则放弃）。
            for k, v in meta.items():
                try:
                    setattr(clone, k, v)
                except Exception:
                    pass
            return clone
    try:
        setattr(clone, "latency_ms", round(lookup_ms, 2))
    except Exception:
        try:
            object.__setattr__(clone, "latency_ms", round(lookup_ms, 2))
        except Exception:
            pass
    if request_id is not None:
        try:
            setattr(clone, "request_id", request_id)
        except Exception:
            try:
                object.__setattr__(clone, "request_id", request_id)
            except Exception:
                pass
    return clone


# ---------------------------------------------------------------------------
# 调用底层 grounder（签名过滤 / ground 回退）
# ---------------------------------------------------------------------------
def _filter_call_kwargs(fn: Any, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """只传底层可接受的 keyword 参数（支持 **kwargs 的全传）。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return dict(kwargs)
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(kwargs)
    out: dict[str, Any] = {}
    for k, v in kwargs.items():
        p = params.get(k)
        if p is not None and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
            out[k] = v
    return out


# ---------------------------------------------------------------------------
# env 读取
# ---------------------------------------------------------------------------
def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() not in {"0", "false", "off", "no", "disabled", "disable", "none"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.environ.get(name) or "").strip())
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        v = float(str(os.environ.get(name) or "").strip())
    except (TypeError, ValueError):
        return default
    return v


def is_speculation_enabled() -> bool:
    """读取 ``LUOZI_SPECULATION``（默认开启）。"""
    return _env_flag("LUOZI_SPECULATION", True)


# ---------------------------------------------------------------------------
# 后台 worker 的数据结构
# ---------------------------------------------------------------------------
class _Pending:
    __slots__ = ("guess", "raw", "not_before", "seq")

    def __init__(self, guess: str, raw: str, not_before: float, seq: int) -> None:
        self.guess = guess
        self.raw = raw
        self.not_before = not_before
        self.seq = seq


class _Attempt:
    """一次已派发的预取尝试（或对它的等待记录）。"""

    __slots__ = (
        "target", "raw", "request_id", "status", "started_at", "finished_at", "frame",
        "result", "error", "latency_ms", "hits", "attempt_no", "utt_seq",
    )

    def __init__(self, target: str, raw: str, request_id: str, now: float, attempt_no: int, utt_seq: int) -> None:
        self.target = target
        self.raw = raw
        self.request_id = request_id
        self.status = "inflight"  # inflight | ok | failed
        self.started_at = now
        self.finished_at: float | None = None
        self.frame: Any = None
        self.result: Any = None
        self.error: str | None = None
        self.latency_ms: float = 0.0
        self.hits: int = 0
        self.attempt_no = attempt_no
        self.utt_seq = utt_seq


def _raw_continues(prev_raw: str, new_raw: str) -> bool:
    """部分转写是否仍是同一句的延续（ASR 的 text/stash 会增长或小改）。"""
    a = _basic_norm(prev_raw)
    b = _basic_norm(new_raw)
    if not a or not b:
        return True
    if b.startswith(a) or a.startswith(b):
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.6


class SpeculativeGrounder:
    """包装任意 grounder：语音未结束时后台预取目标，最终 locate 命中即复用。

    参数
    ----
    grounder:
        底层 grounder；需有 ``locate(frame, instruction, ...)``，或只有
        ``ground(request)`` / callable（此时用 ``vision_policy._call_grounder`` 适配）。
    frame_provider:
        ``() -> 当前最新帧``；预取前取最新帧（与 engine 的 ``_capture_native_frame``
        同源）。缺省时不发预取（没有可定位的帧），全部走回退。
    enabled:
        ``None`` 时读 env ``LUOZI_SPECULATION``；False 时透明代理、不启线程。
    clock / sleep:
        注入计时与休眠（单测用；``sleep`` 需真实推进 ``clock``）。
    start_worker:
        False 时不启动后台线程，``note_partial`` 不调度，``locate`` 直接回退。
    max_attempts:
        每个 utterance 最多真正调用底层 grounder 的预取次数（默认 2）。
    debounce_s:
        目标首次出现/变化后等待多久再发（默认 0.18s）。
    ttl_s:
        预取成功结果的有效期（默认 6.0s，从完成时刻算起）。
    match_threshold:
        与最终指令的相似度阈值（默认 0.72）。
    wait_for_inflight_s:
        最终 locate 遇到“匹配目标仍在飞行中”的预取时最多等待（默认 2.0s）。
    target_change_threshold:
        已有预取后，新目标与上次预取目标相似度低于该值才值得再发一次（默认 0.85）。
    utterance_gap_s:
        距上次部分转写超过该间隔且无在飞请求时，视为新 utterance（默认 4.0s）。
    frame_thresholds:
        可选的 ``vision_policy.ChangeThresholds``；缺省使用模块默认阈值。
    prefetch_kwargs:
        预取时透传给底层 locate 的额外关键字（如 screen_origin/screen_size/frame_scale）。
        默认 ``{}``（与当前 engine 的 ``screen_size=None`` 配置一致）。最终 locate 的
        这三个坐标相关 kwargs 会参与匹配校验；不一致则不命中。
    request_id_prefix:
        预取请求 id 前缀（默认 ``luozi-spec``）。
    """

    def __init__(
        self,
        grounder: Any,
        *,
        frame_provider: Callable[[], Any] | None = None,
        enabled: bool | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        start_worker: bool = True,
        max_attempts: int | None = None,
        debounce_s: float | None = None,
        ttl_s: float | None = None,
        match_threshold: float | None = None,
        wait_for_inflight_s: float | None = None,
        target_change_threshold: float | None = None,
        utterance_gap_s: float | None = None,
        frame_thresholds: Any = None,
        prefetch_kwargs: Mapping[str, Any] | None = None,
        request_id_prefix: str = "luozi-spec",
        join_timeout_s: float = 3.0,
        name: str | None = None,
        backend: str | None = None,
    ) -> None:
        if grounder is None:
            raise TypeError("SpeculativeGrounder requires a grounder")
        self.grounder = grounder
        self.frame_provider = frame_provider
        self._clock = clock
        self._sleep = sleep
        env_or_param_enabled = is_speculation_enabled() if enabled is None else bool(enabled)
        self._start_worker_requested = bool(start_worker)
        # start_worker=False 时没有后台线程可执行预取：整体按透明代理处理。
        self._enabled = bool(env_or_param_enabled and self._start_worker_requested)
        self.max_attempts = max(0, int(_env_int("LUOZI_SPECULATION_MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS) if max_attempts is None else max_attempts))
        self.debounce_s = max(0.0, float(_env_float("LUOZI_SPECULATION_DEBOUNCE_S", DEFAULT_DEBOUNCE_S) if debounce_s is None else debounce_s))
        self.ttl_s = max(0.0, float(_env_float("LUOZI_SPECULATION_TTL_S", DEFAULT_TTL_S) if ttl_s is None else ttl_s))
        self.match_threshold = min(1.0, max(0.0, float(_env_float("LUOZI_SPECULATION_MATCH_THRESHOLD", DEFAULT_MATCH_THRESHOLD) if match_threshold is None else match_threshold)))
        self.wait_for_inflight_s = max(0.0, float(_env_float("LUOZI_SPECULATION_WAIT_S", DEFAULT_WAIT_FOR_INFLIGHT_S) if wait_for_inflight_s is None else wait_for_inflight_s))
        self.target_change_threshold = min(1.0, max(0.0, float(_env_float("LUOZI_SPECULATION_CHANGE_THRESHOLD", DEFAULT_TARGET_CHANGE_THRESHOLD) if target_change_threshold is None else target_change_threshold)))
        self.utterance_gap_s = max(0.0, float(_env_float("LUOZI_SPECULATION_UTTERANCE_GAP_S", DEFAULT_UTTERANCE_GAP_S) if utterance_gap_s is None else utterance_gap_s))
        self._frame_thresholds = frame_thresholds
        self._prefetch_kwargs = dict(prefetch_kwargs or {})
        self._request_id_prefix = str(request_id_prefix or "luozi-spec")
        self._join_timeout_s = max(0.1, float(join_timeout_s))
        self._name_override = name
        self._backend_override = backend

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._stop = False
        self._closed = False
        self._base_closed = False
        self._worker: threading.Thread | None = None
        self._req_seq = 0

        # utterance 状态
        self._utt_seq = 0
        self._utt_attempts = 0
        self._utt_last_raw = ""
        self._utt_last_guess: str | None = None
        self._utt_last_note_at = 0.0
        self._utt_attempted_guesses: list[str] = []
        self._utt_done = False
        self._utt_done_at = 0.0
        self._pending: _Pending | None = None
        self._preparing: _Pending | None = None  # 已出队、正在取帧/准备调用的预取
        self._records: list[_Attempt] = []
        self._pending_seq = 0

        # 统计
        self._stats: dict[str, Any] = {
            "partials_received": 0,
            "partials_accepted": 0,
            "partials_no_target": 0,
            "partials_ignored_no_worker": 0,
            "attempts": 0,
            "attempts_ok": 0,
            "attempts_failed": 0,
            "attempts_skipped_no_frame": 0,
            "attempts_limited": 0,
            "attempts_aborted": 0,
            "stale_results": 0,
            "hits": 0,
            "misses": 0,
            "reused_hits": 0,
            "used_attempts": 0,
            "waited_ms": 0.0,
            "waited_calls": 0,
            "saved_ms": 0.0,
            "miss_reasons": {},
            "passthrough_calls": 0,
        }
        self._now_token = 0

        if self._enabled and not self._closed:
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="luozi-speculation",
                daemon=True,
            )
            self._worker.start()

    # -- 属性 -------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self._enabled and not self._closed)

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def worker_alive(self) -> bool:
        w = self._worker
        return bool(w is not None and w.is_alive())

    @property
    def name(self) -> str:
        if self._name_override:
            return str(self._name_override)
        base_name = getattr(self.grounder, "name", None) or getattr(self.grounder, "backend", None) or type(self.grounder).__name__
        return f"speculative({base_name})"

    @property
    def backend(self) -> str:
        if self._backend_override:
            return str(self._backend_override)
        return str(getattr(self.grounder, "backend", None) or getattr(self.grounder, "name", None) or type(self.grounder).__name__)

    # -- 生命周期 ---------------------------------------------------------
    def __enter__(self) -> "SpeculativeGrounder":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def warmup(self, *args: Any, **kwargs: Any) -> Any:
        """委托底层 warmup（不改变包装器状态）。"""
        fn = getattr(self.grounder, "warmup", None)
        if callable(fn):
            return fn(*args, **kwargs)
        return None

    def close(self) -> None:
        """停止后台线程、清空待处理/缓存，并委托底层 close（幂等）。"""
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._stop = True
            self._pending = None
            self._preparing = None
            self._cond.notify_all()
            worker = self._worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=self._join_timeout_s)
        with self._cond:
            self._records = []
            self._pending = None
            self._preparing = None
            self._cond.notify_all()
        if not self._base_closed:
            self._base_closed = True
            fn = getattr(self.grounder, "close", None)
            if callable(fn):
                fn()

    # -- 底层调用 ---------------------------------------------------------
    def _call_base(
        self,
        frame: Any,
        instruction: str,
        *,
        request_id: str | None = None,
        kwargs: Mapping[str, Any] | None = None,
    ) -> Any:
        """调用底层 grounder：优先 ``locate``（按签名过滤 kwargs），否则走 ``_call_grounder``。"""
        kwargs = dict(kwargs or {})
        fn = getattr(self.grounder, "locate", None)
        if callable(fn):
            fwd: dict[str, Any] = {"request_id": request_id}
            for k in ("screen_origin", "screen_size", "frame_scale"):
                if kwargs.get(k) is not None:
                    fwd[k] = kwargs[k]
            for k, v in kwargs.items():
                if k not in ("screen_origin", "screen_size", "frame_scale", "request_id"):
                    fwd[k] = v
            return fn(frame, instruction, **_filter_call_kwargs(fn, fwd))
        # 只有 ground(request) / callable 的 grounder：借用 vision_policy 的宽容适配。
        from vision_policy import _call_grounder  # 延迟导入，模块可独立测试

        origin = kwargs.get("screen_origin")
        origin = tuple(origin) if origin is not None else (0, 0)
        return _call_grounder(
            self.grounder,
            frame,
            instruction,
            request_id=request_id,
            screen_origin=origin,
            screen_size=kwargs.get("screen_size"),
            frame_scale=kwargs.get("frame_scale"),
        )

    # -- 帧比较 -----------------------------------------------------------
    def _frames_same(self, a: Any, b: Any) -> bool:
        """预取帧与当前帧是否“无明显变化”。无法判断时返回 False（宁可不复用）。"""
        if a is None or b is None:
            return False
        if a is b:
            return True
        try:
            from vision_policy import DEFAULT_CHANGE_THRESHOLDS, frame_change, is_visual_change

            thresholds = self._frame_thresholds if self._frame_thresholds is not None else DEFAULT_CHANGE_THRESHOLDS
            change = frame_change(a, b, None, thresholds)
            if change is None:
                return False
            return not bool(is_visual_change(change, thresholds))
        except Exception:
            # 极端情况下 vision_policy/Pillow 不可用：退化为字节/数组相等比较。
            try:
                if hasattr(a, "tobytes") and hasattr(b, "tobytes"):
                    return a.size == b.size and a.tobytes() == b.tobytes()
                import numpy as np  # type: ignore

                aa, bb = np.asarray(a), np.asarray(b)
                return aa.shape == bb.shape and bool(np.array_equal(aa, bb))
            except Exception:
                return False

    # -- note_partial（非阻塞） --------------------------------------------
    def note_partial(self, partial_text: str) -> bool:
        """非阻塞地接收一段（部分）转写；返回本次是否被接受（可能/已安排预取）。

        由 engine 在 ``conversation.item.input_audio_transcription.delta`` 时调用：
        ``note_partial(str(text or "") + str(stash or ""))``。只做少量正则与入队，
        不做任何网络/模型/GUI 调用，可在 asyncio 事件循环里直接调用。
        """
        try:
            if not self._enabled or self._closed:
                return False
            with self._cond:
                self._stats["partials_received"] += 1
            raw = partial_text if isinstance(partial_text, str) else str(partial_text or "")
            guess = extract_target_guess(raw)
            now = float(self._clock())
            with self._cond:
                if self._closed or not self._enabled:
                    return False
                if not self._worker_requested():
                    self._stats["partials_ignored_no_worker"] += 1
                    return False
                if not guess:
                    self._stats["partials_no_target"] += 1
                    # 无目标的部分转写不重置“上一句是否延续”的原始文本，避免打断 stash 修订。
                    if raw.strip() and not self._utt_done:
                        # 仅当明显是新内容时才更新，保留用于新 utterance 判断。
                        self._utt_last_note_at = now
                    return False

                accept = self._note_target_locked(guess, raw, now)
                if accept:
                    self._stats["partials_accepted"] += 1
                return accept
        except Exception:
            return False

    def _worker_requested(self) -> bool:
        return bool(self._worker is not None and self._worker.is_alive())

    def _note_target_locked(self, guess: str, raw: str, now: float) -> bool:
        """已持有锁：按 utterance/去抖/限流规则决定是否接受/调度新目标。"""
        # --- 1) 判断是否新 utterance ---
        new_utt = False
        if self._utt_seq == 0:
            new_utt = True
        elif self._utt_done:
            # 上一句已经过最终 locate：只有“同一句的残余 delta”才忽略，其余视为新句。
            same_tail = bool(
                self._utt_last_raw
                and raw.strip()
                and _raw_continues(self._utt_last_raw, raw)
                and self._utt_last_guess is not None
                and self._guesses_same(self._utt_last_guess, guess)
                and (now - self._utt_done_at) <= 0.8
            )
            if same_tail:
                self._utt_last_note_at = now
                return False
            new_utt = True
        else:
            if now - self._utt_last_note_at > self.utterance_gap_s:
                new_utt = True
            elif self._utt_last_raw and raw.strip() and not _raw_continues(self._utt_last_raw, raw):
                new_utt = True
        if new_utt:
            self._begin_utterance_locked(now)

        self._utt_last_note_at = now
        self._utt_last_raw = raw.strip()

        last = self._utt_last_guess
        # --- 2) 与当前目标相同/高度相似：只更新待发内容，不新开 attempt ---
        if last is not None and self._guesses_same(last, guess):
            self._utt_last_guess = guess if len(guess) >= len(last) else last
            p = self._pending
            if p is not None and self._guesses_same(p.guess, guess):
                if len(guess) >= len(p.guess):
                    p.guess = guess
                p.raw = raw
            return True

        # --- 3) 已有未派发的 pending：替换目标并重置去抖计时（不消耗 attempt 预算） ---
        p = self._pending
        if p is not None:
            self._pending_seq += 1
            self._pending = _Pending(guess, raw, now + self.debounce_s, self._pending_seq)
            self._utt_last_guess = guess
            self._cond.notify_all()
            return True

        # --- 4) 目标变化是否足够大 / 是否还有预算 ---
        attempted = self._utt_attempted_guesses
        if attempted and self._guesses_same(attempted[-1], guess):
            self._utt_last_guess = guess if len(guess) >= (last or "") else last
            return False
        if self._utt_attempts >= self.max_attempts:
            self._stats["attempts_limited"] += 1
            self._utt_last_guess = guess
            return False

        # --- 5) 调度一次去抖后的预取 ---
        self._pending_seq += 1
        self._pending = _Pending(guess, raw, now + self.debounce_s, self._pending_seq)
        self._utt_last_guess = guess
        self._cond.notify_all()
        return True

    def _begin_utterance_locked(self, now: float) -> None:
        """开始新 utterance：清空上一句的尝试/缓存/待发（旧的在飞结果会被丢弃）。"""
        self._utt_seq += 1
        self._utt_attempts = 0
        self._utt_last_raw = ""
        self._utt_last_guess = None
        self._utt_last_note_at = now
        self._utt_attempted_guesses = []
        self._utt_done = False
        self._utt_done_at = 0.0
        self._pending = None
        self._preparing = None
        self._records = []
        self._cond.notify_all()

    def reset_utterance(self) -> None:
        """手动切分新 utterance（engine 可在 ``speech_started`` 时调用；可选）。

        不调用也可以：包装器会根据 ``locate`` 结束、文本不连续、静默间隔自动切分。
        """
        with self._cond:
            if self._closed:
                return
            self._begin_utterance_locked(float(self._clock()))

    def _guesses_same(self, a: str, b: str) -> bool:
        """同一 utterance 内两个目标猜测是否视为“同一个”（变化不够大）。"""
        if a == b:
            return True
        try:
            na, nb = normalize_target(a), normalize_target(b)
            if na == nb:
                return True
            return _target_matches_impl(na, nb, self.target_change_threshold)
        except Exception:
            return False

    def _has_active_match_locked(self, instruction: str) -> bool:
        """是否有“目标匹配、仍在飞行/待发”的预取值得等待。"""
        threshold = self.match_threshold
        for rec in self._records:
            if rec.status == "inflight" and target_matches(rec.target, instruction, threshold):
                return True
        p = self._pending
        if p is not None and not self._utt_done and self._utt_attempts < self.max_attempts:
            if target_matches(p.guess, instruction, threshold):
                return True
        prep = self._preparing
        if prep is not None and not self._utt_done and self._utt_attempts < self.max_attempts:
            if target_matches(prep.guess, instruction, threshold):
                return True
        return False

    def _mark_done_locked(self) -> None:
        """标记本句的最终 locate 已到达（之后到达的 note_partial 视为新 utterance）。"""
        self._utt_done = True
        self._utt_done_at = float(self._clock())

    # -- worker -----------------------------------------------------------
    def _worker_loop(self) -> None:
        try:
            while True:
                with self._cond:
                    while not self._stop and self._pending is None:
                        self._cond.wait(timeout=0.25)
                    if self._stop:
                        return
                    pending = self._pending
                # ---- 去抖：在锁外等到 not_before；期间 pending 可能被替换/清空 ----
                drop = False
                while True:
                    with self._cond:
                        if self._stop:
                            return
                        cur = self._pending
                        if cur is None:
                            drop = True
                            break
                        if cur is not pending:
                            pending = cur
                        remaining = pending.not_before - float(self._clock())
                        if remaining <= 0:
                            break
                    self._sleep(min(max(remaining, 0.0), 0.05))
                if drop:
                    continue
                # ---- 取帧（锁外；可能抛异常/返回 None） ----
                with self._cond:
                    if self._stop:
                        return
                    if self._pending is not pending:
                        continue
                    self._pending = None
                    if self._utt_done:
                        self._stats["attempts_aborted"] += 1
                        continue
                    if self._utt_attempts >= self.max_attempts:
                        self._stats["attempts_limited"] += 1
                        continue
                    self._preparing = pending
                frame = None
                frame_err: str | None = None
                if self.frame_provider is None:
                    frame_err = "no_frame_provider"
                else:
                    try:
                        frame = self.frame_provider()
                        if frame is None:
                            frame_err = "frame_provider_returned_none"
                    except Exception as exc:  # noqa: BLE001 - 预取失败不能影响主流程
                        frame_err = f"{type(exc).__name__}: {exc}"
                if frame is None:
                    with self._cond:
                        if self._preparing is pending:
                            self._preparing = None
                        self._stats["attempts_skipped_no_frame"] += 1
                        self._cond.notify_all()
                    continue
                # ---- 登记并调用底层（锁外） ----
                with self._cond:
                    if self._preparing is pending:
                        self._preparing = None
                    if self._stop:
                        return
                    if self._utt_done:
                        self._stats["attempts_aborted"] += 1
                        continue
                    if self._utt_attempts >= self.max_attempts:
                        self._stats["attempts_limited"] += 1
                        continue
                    self._utt_attempts += 1
                    self._stats["attempts"] += 1
                    self._utt_attempted_guesses.append(pending.guess)
                    self._req_seq += 1
                    rid = f"{self._request_id_prefix}-{self._req_seq}"
                    rec = _Attempt(
                        target=pending.guess,
                        raw=pending.raw,
                        request_id=rid,
                        now=float(self._clock()),
                        attempt_no=self._utt_attempts,
                        utt_seq=self._utt_seq,
                    )
                    self._records.append(rec)
                result = None
                error: str | None = None
                call_started = float(self._clock())
                try:
                    result = self._call_base(
                        frame,
                        rec.target,
                        request_id=rec.request_id,
                        kwargs=self._prefetch_kwargs,
                    )
                except Exception as exc:  # noqa: BLE001 - 预取异常只记录，不冒泡
                    error = f"{type(exc).__name__}: {exc}"
                finished = float(self._clock())
                ok = error is None and _result_is_ok(result)
                with self._cond:
                    rec.finished_at = finished
                    rec.latency_ms = max(0.0, (finished - call_started) * 1000.0)
                    rec.frame = frame
                    if ok:
                        rec.status = "ok"
                        rec.result = result
                        self._stats["attempts_ok"] += 1
                    else:
                        rec.status = "failed"
                        rec.result = result if error is None else None
                        rec.error = error or _extract_error(result) or "grounder reported failure"
                        self._stats["attempts_failed"] += 1
                    if rec not in self._records:
                        # 结果回来前已切到新 utterance：丢弃，绝不用于命中。
                        self._stats["stale_results"] += 1
                    self._cond.notify_all()
        except Exception:  # pragma: no cover - 线程兜底：静默退出，主流程仍可回退
            return

    # -- locate -----------------------------------------------------------
    def locate(
        self,
        frame: Any,
        instruction: Any,
        *,
        request_id: str | None = None,
        screen_origin: Any = None,
        screen_size: Any = None,
        frame_scale: Any = None,
        **kwargs: Any,
    ) -> Any:
        """定位最终指令对应的目标；命中预取则直接复用，否则委托底层 locate。

        兼容 ``vision_policy._call_grounder`` 的调用约定：``frame``/``instruction``
        为位置参数，``request_id``/``screen_origin``/``screen_size``/``frame_scale``
        作为关键字参数透传。

        注意：``screen_origin``/``screen_size``/``frame_scale`` 必须显式声明——
        ``vision_policy._call_with_frame_target`` 的“关键字映射”分支只传与签名显式
        匹配的 extra kwargs（不会因为有 ``**kwargs`` 就全传）。它们会原样透传给
        底层 ``locate``（按底层签名过滤），并参与“预取坐标元数据是否一致”的校验。
        """
        fwd = dict(kwargs)
        if screen_origin is not None:
            fwd["screen_origin"] = screen_origin
        if screen_size is not None:
            fwd["screen_size"] = screen_size
        if frame_scale is not None:
            fwd["frame_scale"] = frame_scale
        if not self._enabled or self._closed:
            with self._cond:
                self._stats["passthrough_calls"] += 1
            return self._call_base(frame, instruction, request_id=request_id, kwargs=fwd)
        try:
            result = self._perform_locate(frame, str(instruction or "").strip(), request_id, fwd)
            if result is not None:
                return result
        except Exception:  # noqa: BLE001 - 任何包装器内部异常都回退底层，保证安全
            try:
                with self._cond:
                    self._mark_done_locked()
                    self._pending = None
                    self._record_miss_locked("internal_error")
                    self._cond.notify_all()
            except Exception:
                pass
        return self._call_base(frame, instruction, request_id=request_id, kwargs=fwd)

    def _select_candidate_locked(self, instruction: str, frame: Any, now: float) -> tuple[_Attempt | None, str | None]:
        """在已完成记录里挑一个目标匹配、未过期、画面未变的成功结果。"""
        threshold = self.match_threshold
        matching_ok = [
            r for r in self._records
            if r.status == "ok" and target_matches(r.target, instruction, threshold)
        ]
        bad: list[str] = []
        for rec in reversed(matching_ok):
            if rec.finished_at is None:
                continue
            age = now - rec.finished_at
            if age < 0:
                age = 0.0
            if age > self.ttl_s:
                bad.append("expired")
                continue
            if not self._frames_same(rec.frame, frame):
                bad.append("frame_changed")
                continue
            return rec, None
        if bad:
            return None, ("frame_changed" if "frame_changed" in bad else "expired")
        matching_failed = [
            r for r in self._records
            if r.status == "failed" and target_matches(r.target, instruction, threshold)
        ]
        if matching_failed:
            return None, "attempt_failed"
        if self._records or self._pending is not None:
            return None, "target_mismatch"
        return None, "no_candidate"

    def _record_miss_locked(self, reason: str) -> None:
        self._stats["misses"] += 1
        reasons = self._stats["miss_reasons"]
        reasons[reason] = int(reasons.get(reason, 0)) + 1

    def _finish_hit_locked(
        self,
        rec: _Attempt,
        *,
        record_hit: bool,
        waited_ms: float = 0.0,
        lookup_started: float | None = None,
    ) -> Any:
        """持有锁：登记命中并生成带 speculative 标记的结果副本。"""
        now = float(self._clock())
        if lookup_started is None:
            lookup_started = now
        lookup_ms = max(0.0, (now - lookup_started) * 1000.0) if record_hit else max(0.0, waited_ms)
        # 注意：本函数生成副本要在锁内完成，保证 record.hits 计数与 meta 一致。
        first_hit = rec.hits == 0
        rec.hits += 1
        if record_hit:
            self._stats["hits"] += 1
            if not first_hit:
                self._stats["reused_hits"] += 1
            else:
                self._stats["used_attempts"] += 1
        meta = {
            "speculative_hit": True,
            "speculative_target": rec.target,
            "speculative_request_id": rec.request_id,
            "speculative_age_ms": round(max(0.0, now - (rec.finished_at or now)) * 1000.0, 2),
            "speculative_original_latency_ms": round(float(rec.latency_ms or 0.0), 2),
            "speculative_lookup_ms": round(lookup_ms, 2),
            "speculative_waited_ms": round(max(0.0, waited_ms), 2),
            "speculative_reuse": rec.hits - 1,
            "speculative_attempt_no": rec.attempt_no,
            "speculative_utterance": rec.utt_seq,
        }
        result = _annotate_result(rec.result, meta=meta, lookup_ms=lookup_ms, request_id=None)
        return result

    def _perform_locate(
        self,
        frame: Any,
        instruction: str,
        request_id: str | None,
        kwargs: Mapping[str, Any],
    ) -> Any:
        """命中则返回标注副本；未命中记录原因并返回 None（由调用方回退底层）。"""
        threshold = self.match_threshold
        with self._cond:
            self._stats["locate_calls"] = int(self._stats.get("locate_calls", 0)) + 1
            # 最终 locate 到达：结束等待后让 worker 不再启动本句的新预取（命中/回退时设置）。
            lookup_started = float(self._clock())
            # 坐标相关 kwargs 一致性：若预取时与当前最终调用的坐标元数据不同，不能直接复用。
            coord_mismatch = self._coordinate_kwargs_mismatch(kwargs)
            if coord_mismatch:
                self._mark_done_locked()
                self._pending = None
                self._record_miss_locked("coordinate_mismatch")
                self._cond.notify_all()
                # 需要回退：返回特殊哨兵 None，由 locate 调用底层。
                return None
            chosen, reason = self._select_candidate_locked(instruction, frame, float(self._clock()))
            if chosen is not None:
                self._mark_done_locked()
                self._pending = None
                self._cond.notify_all()
                waited_ms = 0.0
                self._stats["saved_ms"] += max(0.0, float(chosen.latency_ms or 0.0))
                result = self._finish_hit_locked(
                    chosen, record_hit=True, waited_ms=waited_ms, lookup_started=lookup_started
                )
                # 复用结果也改写 request_id 为当前最终请求 id（便于日志串联）。
                return _with_request_id(result, request_id)
            # 有目标匹配的在飞/待发预取 → 最多等待 wait_for_inflight_s。
            if self._has_active_match_locked(instruction):
                waited_start = float(self._clock())
                deadline = waited_start + self.wait_for_inflight_s
                self._stats["waited_calls"] += 1
                while True:
                    now = float(self._clock())
                    remaining = deadline - now
                    if remaining <= 0:
                        reason = "wait_timeout"
                        break
                    self._cond.wait(timeout=min(max(remaining, 0.0), 0.2))
                    now = float(self._clock())
                    chosen, why = self._select_candidate_locked(instruction, frame, now)
                    if chosen is not None:
                        waited_ms = max(0.0, (now - waited_start) * 1000.0)
                        lookup_ms = max(0.0, (now - lookup_started) * 1000.0)
                        self._stats["waited_ms"] += waited_ms
                        self._mark_done_locked()
                        self._pending = None
                        self._cond.notify_all()
                        self._stats["saved_ms"] += max(
                            0.0, float(chosen.latency_ms or 0.0) - waited_ms
                        )
                        result = self._finish_hit_locked(
                            chosen, record_hit=True, waited_ms=waited_ms, lookup_started=lookup_started
                        )
                        return _with_request_id(result, request_id)
                    if not self._has_active_match_locked(instruction):
                        reason = why or reason or "attempt_failed"
                        break
                waited_ms = max(0.0, (float(self._clock()) - waited_start) * 1000.0)
                self._stats["waited_ms"] += waited_ms
                if reason is None:
                    reason = "wait_timeout"
            if reason is None:
                _, reason = self._select_candidate_locked(instruction, frame, float(self._clock()))
            self._mark_done_locked()
            self._pending = None
            self._record_miss_locked(reason or "no_candidate")
            self._cond.notify_all()
            return None

    def _coordinate_kwargs_mismatch(self, kwargs: Mapping[str, Any]) -> bool:
        """预取的坐标元数据 kwargs 与最终 locate 是否不一致（如 screen_size/frame_scale）。"""
        if not self._prefetch_kwargs:
            # 预取用默认值：screen_origin=(0,0), screen_size=None, frame_scale=(1,1)/None。
            origin = kwargs.get("screen_origin")
            if origin is not None and tuple(origin) != (0, 0):
                return True
            if kwargs.get("screen_size") is not None:
                return True
            fs = kwargs.get("frame_scale")
            if fs is not None and tuple(float(v) for v in fs) != (1.0, 1.0):
                return True
            return False
        for k in ("screen_origin", "screen_size", "frame_scale"):
            a = self._prefetch_kwargs.get(k)
            b = kwargs.get(k)
            a = tuple(a) if a is not None else None
            b = tuple(b) if b is not None else None
            if k == "screen_origin":
                a = a if a is not None else (0, 0)
                b = b if b is not None else (0, 0)
            elif k == "frame_scale":
                a = tuple(float(v) for v in a) if a is not None else (1.0, 1.0)
                b = tuple(float(v) for v in b) if b is not None else (1.0, 1.0)
            if a != b:
                return True
        return False

    # -- snapshot ---------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """线程安全的运行统计（供 engine /api/status 与基准使用，JSON 可序列化）。"""
        with self._cond:
            now = float(self._clock())
            st = self._stats
            hits = int(st["hits"])
            misses = int(st["misses"])
            calls = hits + misses
            attempts = int(st["attempts"])
            used = int(st["used_attempts"])
            attempts_detail: list[dict[str, Any]] = []
            for rec in self._records:
                attempts_detail.append(
                    {
                        "target": rec.target,
                        "status": rec.status,
                        "attempt_no": rec.attempt_no,
                        "age_ms": round(max(0.0, now - (rec.finished_at or now)) * 1000.0, 1)
                        if rec.finished_at is not None
                        else None,
                        "latency_ms": round(float(rec.latency_ms or 0.0), 1),
                        "hits": rec.hits,
                        "request_id": rec.request_id,
                        "error": rec.error,
                    }
                )
            # cache 只列可复用的成功结果；失败/在飞记录放在 attempts_detail 便于排障。
            cache = [item for item in attempts_detail if item["status"] == "ok"]
            pending = self._pending
            preparing = self._preparing
            return {
                "enabled": bool(self._enabled),
                "active": bool(self._enabled and not self._closed),
                "closed": bool(self._closed),
                "name": self.name,
                "backend": self.backend,
                "worker_alive": self.worker_alive,
                "locate_calls": calls,
                "attempts": attempts,
                "attempts_ok": int(st["attempts_ok"]),
                "attempts_failed": int(st["attempts_failed"]),
                "attempts_skipped_no_frame": int(st["attempts_skipped_no_frame"]),
                "attempts_limited": int(st["attempts_limited"]),
                "attempts_aborted": int(st["attempts_aborted"]),
                "stale_results": int(st["stale_results"]),
                "hits": hits,
                "misses": misses,
                "hit_rate": round(hits / calls, 4) if calls else 0.0,
                "reused_hits": int(st["reused_hits"]),
                "base_calls_saved": hits,
                "used_attempts": used,
                "wasted_attempts": max(0, attempts - used),
                "waited_ms_est": round(float(st["waited_ms"]), 1),
                "waited_calls": int(st["waited_calls"]),
                "saved_ms_est": round(float(st["saved_ms"]), 1),
                "partials_received": int(st["partials_received"]),
                "partials_accepted": int(st["partials_accepted"]),
                "partials_no_target": int(st["partials_no_target"]),
                "partials_ignored_no_worker": int(st["partials_ignored_no_worker"]),
                "passthrough_calls": int(st["passthrough_calls"]),
                "miss_reasons": dict(st["miss_reasons"]),
                "utterance": {
                    "seq": self._utt_seq,
                    "attempts": self._utt_attempts,
                    "inflight": sum(1 for r in self._records if r.status == "inflight"),
                    "cached_ok": sum(1 for r in self._records if r.status == "ok"),
                    "pending_target": pending.guess if pending is not None else None,
                    "preparing_target": preparing.guess if preparing is not None else None,
                    "last_guess": self._utt_last_guess,
                    "done": bool(self._utt_done),
                },
                "cache": cache,
                "attempts_detail": attempts_detail,
                "params": {
                    "max_attempts": self.max_attempts,
                    "debounce_s": self.debounce_s,
                    "ttl_s": self.ttl_s,
                    "match_threshold": self.match_threshold,
                    "wait_for_inflight_s": self.wait_for_inflight_s,
                    "target_change_threshold": self.target_change_threshold,
                    "utterance_gap_s": self.utterance_gap_s,
                },
            }


def _extract_error(result: Any) -> str | None:
    if result is None:
        return None
    if isinstance(result, Mapping):
        for k in ("error", "reason", "message", "detail"):
            v = result.get(k)
            if v:
                return str(v)
        return None
    for k in ("error", "reason", "message", "detail"):
        v = getattr(result, k, None)
        if v:
            return str(v)
    return None


def _with_request_id(result: Any, request_id: str | None) -> Any:
    """把命中副本的 request_id 改成当前最终 locate 的 request_id（若提供）。"""
    if request_id is None or result is None:
        return result
    if isinstance(result, Mapping):
        try:
            result["request_id"] = request_id
        except Exception:
            pass
        return result
    try:
        setattr(result, "request_id", request_id)
    except Exception:
        try:
            object.__setattr__(result, "request_id", request_id)
        except Exception:
            pass
    return result
