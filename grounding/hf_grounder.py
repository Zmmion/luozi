"""HuggingFace 本地 VLM 的纯视觉 GUI grounding 适配器。

定位：落子 v2.0 的“快眼”后端之一。输入屏幕帧 + 自然语言目标描述，输出整屏物理
像素的点击中心 / bbox / 置信度（契约见 :mod:`grounding.base`）。

默认模型：``Qwen/Qwen3-VL-2B-Instruct``（Apache-2.0，2B，bf16 权重约 4.26 GB）。
在 RTX 4050 Laptop 6GB 上建议 ``quantization="auto"``（CUDA 下为 bitsandbytes
NF4 4bit，约 2.4-3 GB 显存；本机实测见 ``docs/GROUNDING_MODELS.md``）。

依赖（仅在真正加载模型时才 import；``import grounding`` 不需要 torch）：
    torch (CUDA), transformers>=4.57, accelerate, bitsandbytes (4bit 时), pillow, numpy

用法::

    from grounding.hf_grounder import HFGrounder
    from grounding.base import make_request

    g = HFGrounder("research/grounding/models/Qwen3-VL-2B-Instruct",
                   quantization="auto", device="auto")
    res = g.ground(make_request(screenshot, "点击保存按钮"))
    if res.ok:
        print(res.x, res.y, res.bbox, res.confidence, res.latency_ms, res.raw)

设计要点
--------
* **懒加载**：构造只记录参数；首次 ``ground()`` / ``warmup()`` 才加载权重。
* **永不因运行时错误抛出**：加载失败、OOM、解析失败、超时都返回 ``ok=False`` 的结果；
  失败原因在 ``error``，不吞掉原始输出（解析失败时 ``raw`` 仍保留）。
* **输出抓取解析**：优先解析 ``{"bbox_2d": [...]}`` JSON（Qwen3-VL 官方格式），并兼容
  ``point_2d`` / ``<|box_start|>`` / ``(x1,y1),(x2,y2)`` / ``[x1,y1,x2,y2]`` /
  ``(x, y)`` / ``x=..,y=..`` / ``start_box='...'`` 等常见格式。
* **坐标换算**：模型输出先按 ``coord_space``（默认 0..1000 归一化）还原为截图局部
  像素，再加 ``screen_origin``，最后裁剪到整屏像素范围。
* **置信度**：优先用模型显式输出的 ``confidence``；否则用生成本身的平均 token
  概率（``exp(mean logprob)``，未校准）作为启发式；拿不到时为 ``None``。
"""

from __future__ import annotations

import gc
import inspect
import json
import logging
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .base import (
    COORD_NORM_1,
    COORD_NORM_1000,
    COORD_SCREEN_PX,
    BaseGrounder,
    GroundingRequest,
    GroundingResult,
    clip_to_screen,
    map_local_to_screen,
    screenshot_size,
    to_pil_rgb,
)

logger = logging.getLogger("luozi.grounding.hf")

#: 未显式指定时的默认模型（可通过环境变量 LUOZI_GROUNDER_MODEL 覆盖）。
DEFAULT_MODEL_ID = "Qwen/Qwen3-VL-2B-Instruct"

#: 模型输出坐标空间的取值（解析器的 ``coord_space`` 参数）。
SPACE_NORM_1000 = "norm_1000"
SPACE_NORM_1 = "norm_1"
SPACE_RAW_PX = "raw_px"
_MODEL_SPACES = {SPACE_NORM_1000, SPACE_NORM_1, SPACE_RAW_PX}


# ---------------------------------------------------------------------------
# 模型档案：prompt / 坐标约定 / 需要的 transformers 类
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ModelProfile:
    """一个模型家族的 prompt 与输出约定（不是所有家族都实测过，见文档）。"""

    family: str
    model_cls: str | None  # transformers 里的具体类；None 表示用 AutoModelForImageTextToText
    coordinate_space: str
    prompt: str
    trust_remote_code: bool = False
    max_new_tokens: int = 96
    description: str = ""


#: Qwen3-VL 官方 grounding 约定：bbox_2d JSON + 0..1000 归一化坐标。
QWEN3VL_PROMPT = (
    "You are a GUI grounding assistant. In the screenshot, locate the single UI element "
    "that best matches the target description.\n"
    "Target: {instruction}\n\n"
    "Reply with ONLY a JSON object in this exact format:\n"
    '{{"bbox_2d": [x1, y1, x2, y2], "label": "<short name of the element>"}}\n'
    "Rules:\n"
    "- x1, y1, x2, y2 are integers in [0, 1000], normalized to the screenshot size "
    "(0 = left/top edge, 1000 = right/bottom edge); x grows right, y grows down.\n"
    "- The box must tightly enclose the whole clickable element (button, icon, text field, "
    "link, menu item, checkbox, etc.).\n"
    "- Output one box only. No markdown, no explanation, no extra text.\n"
    '- If the target is not visible in the screenshot, reply exactly: {{"bbox_2d": null}}\n'
)

#: UGround 官方模型卡给出的 point prompt（输出 (x, y)，0..1000 归一化）。
UGROUND_PROMPT = (
    "Your task is to help the user identify the precise coordinates (x, y) of a specific "
    "area, object or element on the screen based on a description.\n"
    "- Your response should aim to point to the center or a representative point within "
    "the described area or object as accurately as possible.\n"
    "- If the description is unclear or ambiguous, infer the most relevant area or object "
    "based on its likely context or purpose.\n"
    "- Your answer should be a single string (x, y) corresponding to the point of interest, "
    "with x and y normalized to 0-1000 relative to the screenshot.\n\n"
    "Description: {instruction}\n\n"
    "Answer:"
)

#: UI-TARS 的 grounding 输出通常包在 click(start_box='<|box_start|>(x,y)<|box_end|>') 中。
#: 该模板为按 UI-TARS 动作格式整理的参考实现（本机未实测该模型，见文档）。
UITARS_PROMPT = (
    "You are a GUI grounding assistant. Locate the element that matches the target "
    "description in the screenshot and output its click point.\n"
    "Target: {instruction}\n\n"
    "Output ONLY: click(start_box='<|box_start|>(x, y)<|box_end|>') where x and y are "
    "integers normalized to 0-1000 relative to the screenshot (0 = left/top, 1000 = "
    "right/bottom). Do not explain."
)

#: 通用兜底：要求 JSON bbox，同时说明允许 point_2d（解析器都支持）。
GENERIC_PROMPT = (
    "Locate the UI element described below in the screenshot.\n"
    "Target: {instruction}\n\n"
    'Output ONLY a JSON object: {{"bbox_2d": [x1, y1, x2, y2]}} where x1, y1, x2, y2 '
    "are integers normalized to 0-1000 relative to the screenshot (0 = left/top edge, "
    "1000 = right/bottom edge). If the target is not visible, output "
    '{{"bbox_2d": null}}.\n'
)

#: 低延迟 prompt：不生成 label（中文 label 会多 15–30 个 decode token，占 baseline 延迟约 30%）。
#: 实测（6 目标合成子集）平均延迟 2876ms → 1752ms；需 max_new_tokens>=32，24 会截断 JSON。
BBOX_ONLY_PROMPT = (
    "You are a GUI grounding assistant. Locate the single UI element in the screenshot "
    "that matches the target description and return its bounding box.\n"
    "Target: {instruction}\n"
    'Reply with ONLY the JSON object {{"bbox_2d": [x1, y1, x2, y2]}} where x1, y1, x2, y2 '
    "are integers normalized to 0-1000 (0 = left/top edge, 1000 = right/bottom edge). "
    "No markdown, no explanation, no label. "
    'If the target is not visible, reply exactly {{"bbox_2d": null}}.\n'
)

#: 极简 prompt（消融用；比 BBOX_ONLY_PROMPT 略慢/无优势，不推荐默认）。
TINY_PROMPT = (
    "Target: {instruction}\n"
    'Output ONLY {{"bbox_2d": [x1, y1, x2, y2]}} in 0-1000 screenshot coordinates. '
    "No other text.\n"
)

PROFILES: dict[str, ModelProfile] = {
    "qwen3vl": ModelProfile(
        family="qwen3vl",
        model_cls="Qwen3VLForConditionalGeneration",
        coordinate_space=SPACE_NORM_1000,
        prompt=QWEN3VL_PROMPT,
        description="Qwen3-VL 系列（2B/4B/8B）：bbox_2d JSON，0..1000 归一化；官方推荐。",
    ),
    "qwen2vl": ModelProfile(
        family="qwen2vl",
        model_cls="Qwen2VLForConditionalGeneration",
        coordinate_space=SPACE_NORM_1000,
        prompt=GENERIC_PROMPT,
        description="Qwen2-VL 系列：0..1000 归一化；prompt 为通用模板（未实测）。",
    ),
    "qwen2_5vl": ModelProfile(
        family="qwen2_5vl",
        model_cls="Qwen2_5_VLForConditionalGeneration",
        coordinate_space=SPACE_NORM_1000,
        prompt=GENERIC_PROMPT,
        description="Qwen2.5-VL 系列：0..1000 归一化；prompt 为通用模板（未实测）。",
    ),
    "uground": ModelProfile(
        family="uground",
        model_cls="Qwen2VLForConditionalGeneration",
        coordinate_space=SPACE_NORM_1000,
        prompt=UGROUND_PROMPT,
        description="UGround-V1-2B/7B（Qwen2-VL 底座）：输出 (x, y) 点，0..1000；prompt 取自官方模型卡。",
    ),
    "uitars": ModelProfile(
        family="uitars",
        model_cls=None,
        coordinate_space=SPACE_NORM_1000,
        prompt=UITARS_PROMPT,
        trust_remote_code=True,
        description="UI-TARS-2B-SFT/7B：click(start_box=...) 格式，0..1000；模板为参考，未实测。",
    ),
    "holo": ModelProfile(
        family="holo",
        model_cls="Qwen2_5_VLForConditionalGeneration",
        coordinate_space=SPACE_NORM_1000,
        prompt=GENERIC_PROMPT,
        description="Holo1.5-3B（Qwen2.5-VL 底座）：通用模板，未实测。",
    ),
    "generic": ModelProfile(
        family="generic",
        model_cls="AutoModelForImageTextToText",
        coordinate_space=SPACE_NORM_1000,
        prompt=GENERIC_PROMPT,
        description="通用 VLM：JSON bbox/point，0..1000 归一化，未实测。",
    ),
}


def guess_family(model_path: str | os.PathLike[str] | None) -> str:
    """从模型路径/ID 猜测家族（加载后还会用 config.model_type 校正）。"""
    text = str(model_path or "").lower()
    if "ui-tars" in text or "ui_tars" in text or "uitars" in text:
        return "uitars"
    if "uground" in text:
        return "uground"
    if "holo1.5" in text or "holo-1.5" in text:
        return "holo"
    if "qwen3" in text:
        return "qwen3vl"
    if "qwen2.5" in text or "qwen2_5" in text or "qwen2-5" in text:
        return "qwen2_5vl"
    if "qwen2" in text:
        return "qwen2vl"
    return "generic"


def family_from_config(model_type: str | None) -> str | None:
    """把 HF config.model_type 映射到档案名。"""
    mt = (model_type or "").lower()
    if mt == "qwen3_vl":
        return "qwen3vl"
    if mt in ("qwen2_5_vl", "qwen2_5vl"):
        return "qwen2_5vl"
    if mt == "qwen2_vl":
        return "qwen2vl"
    return None


# ---------------------------------------------------------------------------
# 解析：模型输出文本 -> 屏幕像素坐标
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class ParsedGrounding:
    """解析结果（屏幕物理像素）。"""

    ok: bool
    x: float | None = None
    y: float | None = None
    bbox: tuple[float, float, float, float] | None = None
    confidence: float | None = None
    error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


_NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"
_NUM_RE = re.compile(_NUM)

_REFUSAL_RE = re.compile(
    r"(not\s+(?:visible|present|found|shown|in\s+the\s+(?:image|screenshot))|"
    r"(?:cannot|can't|couldn't|could\s+not|unable\s+to)\s+(?:find|locate|see|identify)|"
    r"no\s+(?:such|matching)\s+(?:element|target|button|icon)|"
    r"does\s+not\s+exist|isn't\s+(?:visible|present)|"
    r"无法找到|未找到|找不到|没有找到|不存在|不可见|看不到|未出现|没有看到)",
    re.IGNORECASE,
)

_NULL_KEYS = ("bbox_2d", "bbox", "point_2d", "point")
_NULL_RE = re.compile(
    r'["\']?(?:bbox_2d|bbox|bounding_box|point_2d|point|coordinates)["\']?\s*[:=]\s*null\b',
    re.IGNORECASE,
)

_CONF_RE = re.compile(
    r'["\']?confidence["\']?\s*[:=]\s*["\']?(\d+(?:\.\d+)?)\s*(%?)["\']?',
    re.IGNORECASE,
)

# 坐标列表（2 或 4 个数，允许末尾逗号）
_LIST_BODY = r"\[\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")(?:\s*,\s*(" + _NUM + r")\s*,\s*(" + _NUM + r"))?\s*,?\s*\]"


def _fmt_nums(values: list[float]) -> str:
    return "[" + ", ".join(f"{v:g}" for v in values) + "]"


def _extract_candidates(text: str) -> list[dict[str, Any]]:
    """从自由文本里抽取 bbox/point 候选，带优先级与 span 用于去重。

    优先级（越大越可信）：
      100 ``"bbox_2d": [4]``      95 ``<|box_start|>(x1,y1),(x2,y2)<|box_end|>``
       90 ``"point_2d": [2]``     85 ``start_box='...'`` (4 数=框, 2 数=点)
       80 ``"bbox": [4]``         75 两个元组 ``(x1,y1),(x2,y2)``
       70 ``[x1, y1, x2, y2]``    60 单个 ``(x, y)``
       55 ``[x, y]``              50 ``x=.., y=..``
       40 裸 ``x1, y1, x2, y2`` / 裸 ``x, y``
    """
    cands: list[dict[str, Any]] = []

    def add(priority: int, kind: str, values: list[float], source: str, m: re.Match[str] | None = None) -> None:
        start, end = (m.start(), m.end()) if m is not None else (0, 0)
        cands.append({"priority": priority, "kind": kind, "values": [float(v) for v in values],
                      "source": source, "start": start, "end": end})

    # 1) JSON/键值风格：bbox_2d / bbox / bounding_box / box
    for key, prio in (("bbox_2d", 100), ("bounding_box", 82), ("bbox", 80), ("box", 78)):
        pat = re.compile(
            r'["\']?' + re.escape(key) + r'["\']?\s*[:=]\s*' + _LIST_BODY, re.IGNORECASE)
        for m in pat.finditer(text):
            nums = [g for g in m.groups() if g is not None]
            if len(nums) == 4:
                add(prio, "bbox", [float(v) for v in nums], f"json:{key}", m)
    # 2) JSON/键值风格：point_2d / point / center / click_point / coordinates
    for key, prio in (("point_2d", 90), ("click_point", 88), ("center", 86), ("point", 84),
                      ("coordinates", 62), ("coord", 62)):
        pat = re.compile(
            r'["\']?' + re.escape(key) + r'["\']?\s*[:=]\s*' + _LIST_BODY, re.IGNORECASE)
        for m in pat.finditer(text):
            nums = [g for g in m.groups() if g is not None]
            if len(nums) == 2:
                add(prio, "point", [float(v) for v in nums], f"json:{key}", m)
            elif len(nums) == 4 and key in ("point", "coordinates", "coord"):
                add(prio - 5, "bbox", [float(v) for v in nums], f"json:{key}", m)

    # 3) Qwen2-VL / Qwen2.5-VL / UI-TARS 的 box 标记：<|box_start|>(x1,y1),(x2,y2)<|box_end|>
    box_mark = re.compile(
        r"<\|box_start\|>\s*\(?\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*\)?\s*[,;]?\s*"
        r"\(?\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*\)?\s*<\|box_end\|>")
    for m in box_mark.finditer(text):
        add(95, "bbox", [float(m.group(i)) for i in range(1, 5)], "box_markup", m)
    pt_mark = re.compile(
        r"<\|(?:point|box)_start\|>\s*\(?\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*\)?\s*<\|(?:point|box)_end\|>")
    for m in pt_mark.finditer(text):
        add(92, "point", [float(m.group(1)), float(m.group(2))], "point_markup", m)

    # 4) start_box='...' / end_box='...'（UI-TARS click 动作）
    sb = re.compile(r"(?:start|end)_box\s*=\s*['\"]?\s*\(?\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*\)?"
                    r"(?:\s*[,;]?\s*\(?\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*\)?)?\s*['\"]?", re.IGNORECASE)
    for m in sb.finditer(text):
        nums = [g for g in m.groups() if g is not None]
        if len(nums) == 4:
            add(85, "bbox", [float(v) for v in nums], "start_box", m)
        elif len(nums) == 2:
            add(83, "point", [float(v) for v in nums], "start_box", m)

    # 5) 两个元组：(x1,y1),(x2,y2) —— Qwen2-VL 常见输出
    pair = re.compile(
        r"\(\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*\)\s*[,;]?\s*"
        r"\(\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*\)")
    for m in pair.finditer(text):
        add(75, "bbox", [float(m.group(i)) for i in range(1, 5)], "tuple_pair", m)

    # 6) 方括号 4 数 / 2 数
    for m in re.finditer(_LIST_BODY, text):
        nums = [g for g in m.groups() if g is not None]
        if len(nums) == 4:
            add(70, "bbox", [float(v) for v in nums], "bracket4", m)
        elif len(nums) == 2:
            add(55, "point", [float(v) for v in nums], "bracket2", m)

    # 7) 单个元组 (x, y)
    for m in re.finditer(r"\(\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*\)", text):
        add(60, "point", [float(m.group(1)), float(m.group(2))], "tuple_point", m)

    # 8) x=.., y=..
    for m in re.finditer(r"x\s*[:=]\s*(" + _NUM + r")\s*[,; ]+\s*y\s*[:=]\s*(" + _NUM + r")", text, re.IGNORECASE):
        add(50, "point", [float(m.group(1)), float(m.group(2))], "xy_equals", m)

    # 9) 裸数字：x1, y1, x2, y2（仅当前面都没有时才会用到）
    for m in re.finditer(r"(?<![\d.\[])\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")(?![\d.\]])", text):
        add(40, "bbox", [float(m.group(i)) for i in range(1, 5)], "bare4", m)

    return cands


def _select_candidates(cands: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按优先级选出一组互相不重叠的最高优先级候选。"""
    ordered = sorted(cands, key=lambda c: (-c["priority"], c["start"], c["end"]))
    accepted: list[dict[str, Any]] = []
    occupied: list[tuple[int, int]] = []

    def overlaps(a: tuple[int, int], b: tuple[int, int]) -> bool:
        return a[0] < b[1] and b[0] < a[1]

    for c in ordered:
        span = (c["start"], c["end"])
        if any(overlaps(span, o) for o in occupied):
            continue
        accepted.append(c)
        occupied.append(span)
    if not accepted:
        return []
    top = accepted[0]["priority"]
    return [c for c in accepted if c["priority"] == top]


def _extract_confidence(text: str) -> float | None:
    m = _CONF_RE.search(text or "")
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    if m.group(2) == "%" or val > 1.0:
        val = val / 100.0
    if not math.isfinite(val):
        return None
    return max(0.0, min(1.0, val))


def _resolve_model_space(
    text: str, kind: str, values: list[float], coord_space: str, default_space: str
) -> str:
    """决定解析时采用的坐标约定；``coord_space="auto"`` 时按数值形态判断。"""
    if coord_space in _MODEL_SPACES:
        return coord_space
    # auto
    within_unit = all(-0.05 <= v <= 1.05 for v in values)
    has_fraction = any(abs(v - round(v)) > 1e-9 for v in values)
    if within_unit and has_fraction and kind == "bbox":
        return SPACE_NORM_1
    if within_unit and has_fraction and kind == "point" and all(0.0 <= v <= 1.0 for v in values):
        # 点坐标 (0.5, 0.5) 形态：如果 simultaneously 像 raw_px 的 0/1 像素则不可靠，取 norm_1。
        return SPACE_NORM_1
    return default_space


def _clamp01(v: float, lo: float, hi: float) -> float:
    return min(max(v, lo), hi)


def _convert(values: list[float], kind: str, space: str, frame_size: tuple[int, int],
             screen_origin: tuple[int, int], screen_size: tuple[int, int],
             frame_scale: tuple[float, float] = (1.0, 1.0)) -> tuple[float, float, tuple[float, float, float, float] | None]:
    """把模型原始坐标（norm_1000 / norm_1 / raw_px）转成整屏物理像素。"""
    fw, fh = frame_size
    if fw <= 0 or fh <= 0:
        raise ValueError(f"invalid frame size {frame_size}")
    if space == SPACE_NORM_1000:
        ext_x, ext_y = 1000.0, 1000.0
        unit_x, unit_y = fw / 1000.0, fh / 1000.0
    elif space == SPACE_NORM_1:
        ext_x, ext_y = 1.0, 1.0
        unit_x, unit_y = float(fw), float(fh)
    elif space == SPACE_RAW_PX:
        ext_x, ext_y = float(fw), float(fh)
        unit_x, unit_y = 1.0, 1.0
    else:
        raise ValueError(f"unsupported coord_space {space!r}")
    # 缩放帧：截图 1 像素 = frame_scale 个整屏像素
    fx, fy = float(frame_scale[0]), float(frame_scale[1])

    # 越界检查：允许 5% 的边界溢出（模型常见小幅越界），超出则报错而不是悄悄夹到边缘。
    tol = 0.05
    for i, v in enumerate(values):
        ext = ext_x if i % 2 == 0 else ext_y
        if not math.isfinite(v) or v < -tol * ext or v > ext * (1.0 + tol):
            raise ValueError(
                f"coordinates out of range for coord_space={space!r}: {_fmt_nums(values)} "
                f"(expected 0..{ext:g} per axis)")

    if kind == "bbox":
        rx1, ry1, rx2, ry2 = values
        x1 = _clamp01(rx1, 0.0, ext_x) * unit_x * fx
        x2 = _clamp01(rx2, 0.0, ext_x) * unit_x * fx
        y1 = _clamp01(ry1, 0.0, ext_y) * unit_y * fy
        y2 = _clamp01(ry2, 0.0, ext_y) * unit_y * fy
        if x2 < x1:
            x1, x2 = x2, x1
        if y2 < y1:
            y1, y2 = y2, y1
        ox, oy = screen_origin
        sx1, sy1 = clip_to_screen(ox + x1, oy + y1, screen_size)
        sx2, sy2 = clip_to_screen(ox + x2, oy + y2, screen_size)
        if sx2 < sx1:
            sx1, sx2 = sx2, sx1
        if sy2 < sy1:
            sy1, sy2 = sy2, sy1
        cx, cy = (sx1 + sx2) / 2.0, (sy1 + sy2) / 2.0
        return cx, cy, (sx1, sy1, sx2, sy2)
    # point
    rx, ry = values
    lx = _clamp01(rx, 0.0, ext_x) * unit_x
    ly = _clamp01(ry, 0.0, ext_y) * unit_y
    sx, sy = map_local_to_screen(lx, ly, screen_origin, screen_size, frame_scale=(fx, fy))
    return sx, sy, None


def parse_grounding_output(
    text: str | None,
    frame_size: tuple[int, int],
    *,
    coord_space: str = "auto",
    default_coord_space: str = SPACE_NORM_1000,
    screen_origin: tuple[int, int] = (0, 0),
    screen_size: tuple[int, int] | None = None,
    frame_scale: tuple[float, float] = (1.0, 1.0),
) -> ParsedGrounding:
    """解析模型输出文本为整屏物理像素坐标（纯函数，无 torch 依赖，可单测）。

    Args:
        text: 模型生成的原始文本（不含 prompt）。
        frame_size: 截图自身像素尺寸 ``(width, height)``。
        coord_space: 模型输出的坐标约定：``"norm_1000"`` / ``"norm_1"`` /
            ``"raw_px"`` / ``"auto"``（自动时用 ``default_coord_space``，并识别
            0..1 小数形态）。注意：这里的坐标约定是**模型输出**的约定；返回的
            ``x/y/bbox`` 永远是整屏物理像素。
        default_coord_space: ``coord_space="auto"`` 时使用的家族默认约定。
        screen_origin: 截图左上角在整屏里的位置。
        screen_size: 整屏尺寸；缺省为 ``screen_origin + frame_size``。

    Returns:
        :class:`ParsedGrounding`：``ok=False`` 时 ``error`` 说明原因（空输出 / 模型
        声明不可见 / 无坐标 / 坐标越界 / 格式无法识别）。
    """
    fw, fh = int(frame_size[0]), int(frame_size[1])
    if fw <= 0 or fh <= 0:
        return ParsedGrounding(ok=False, error=f"invalid frame_size {frame_size!r}")
    origin = (int(screen_origin[0]), int(screen_origin[1]))
    try:
        fx, fy = float(frame_scale[0]), float(frame_scale[1])
    except Exception:  # noqa: BLE001
        return ParsedGrounding(ok=False, error=f"invalid frame_scale {frame_scale!r}")
    if not (fx > 0 and fy > 0):
        return ParsedGrounding(ok=False, error=f"invalid frame_scale {frame_scale!r}")
    resolved_screen = (
        (int(screen_size[0]), int(screen_size[1])) if screen_size is not None
        else (origin[0] + int(round(fw * fx)), origin[1] + int(round(fh * fy)))
    )
    if default_coord_space not in _MODEL_SPACES:
        default_coord_space = SPACE_NORM_1000

    raw = "" if text is None else str(text)
    stripped = raw.strip()
    if not stripped:
        return ParsedGrounding(ok=False, error="empty model output", extra={"raw": raw})

    # 思考模型：优先解析 </think> 之后的最终答案，避免抓到思考过程里的中间坐标。
    segments = [stripped]
    think_end = stripped.rfind("</think>")
    if think_end != -1:
        tail = stripped[think_end + len("</think>"):].strip()
        if tail:
            segments = [tail, stripped]

    chosen: list[dict[str, Any]] = []
    chosen_text = stripped
    for seg in segments:
        cands = _extract_candidates(seg)
        picked = _select_candidates(cands)
        if picked:
            chosen = picked
            chosen_text = seg
            break

    explicit_conf = _extract_confidence(chosen_text)
    if not chosen:
        if _NULL_RE.search(chosen_text):
            return ParsedGrounding(
                ok=False, error="model reported no target (null coordinates); target not found or not visible",
                confidence=explicit_conf, extra={"raw": raw, "reason": "null_coordinates"})
        if _REFUSAL_RE.search(chosen_text):
            return ParsedGrounding(
                ok=False, error="model refused / target not visible in screenshot",
                confidence=explicit_conf, extra={"raw": raw, "reason": "refusal"})
        return ParsedGrounding(
            ok=False, error="no coordinates could be parsed from model output",
            confidence=explicit_conf, extra={"raw": raw, "reason": "unparseable"})

    best = chosen[0]
    kind, values = best["kind"], best["values"]
    space = _resolve_model_space(chosen_text, kind, values, coord_space, default_coord_space)
    try:
        x, y, bbox = _convert(values, kind, space, (fw, fh), origin, resolved_screen, (fx, fy))
    except ValueError as exc:
        return ParsedGrounding(ok=False, error=str(exc), confidence=explicit_conf,
                               extra={"raw": raw, "reason": "out_of_range",
                                      "parsed": {"kind": kind, "values": values, "source": best["source"],
                                                 "model_coord_space": space}})

    extra: dict[str, Any] = {
        "raw": raw,
        "parsed_coord_space": space,
        "source": best["source"],
        "raw_values": values,
        "kind": kind,
        "candidate_count": len(chosen),
        "candidates": [{"kind": c["kind"], "values": c["values"], "source": c["source"]} for c in chosen],
        "frame_size": [fw, fh],
        "screen_origin": list(origin),
        "screen_size": list(resolved_screen),
        "frame_scale": [fx, fy],
    }
    if kind == "bbox":
        if bbox is not None and (bbox[2] - bbox[0] < 0.5 or bbox[3] - bbox[1] < 0.5):
            extra["degenerate_bbox"] = True
    return ParsedGrounding(ok=True, x=x, y=y, bbox=bbox, confidence=explicit_conf, extra=extra)


# ---------------------------------------------------------------------------
# HFGrounder
# ---------------------------------------------------------------------------
class HFGrounder(BaseGrounder):
    """HuggingFace 本地 VLM 定位器（懒加载、CUDA/CPU 自动、4bit 可选）。

    Args:
        model_path: 本地模型目录或 HF 模型 ID；缺省读环境变量
            ``LUOZI_GROUNDER_MODEL``，再缺省 ``Qwen/Qwen3-VL-2B-Instruct``。
            离线部署建议传本地目录（如 ``research/grounding/models/Qwen3-VL-2B-Instruct``）。
        device: ``"auto"``（CUDA 可用则 cuda:0，否则 cpu）/ ``"cuda"`` / ``"cuda:0"`` / ``"cpu"``；
            缺省读 ``LUOZI_GROUNDER_DEVICE``。
        quantization: ``"auto"``（CUDA 且 bitsandbytes 可用时用 4bit，否则不量化）/
            ``"4bit"`` / ``"8bit"`` / ``"none"``；缺省读 ``LUOZI_GROUNDER_QUANTIZATION``。
            6GB 卡推荐 ``auto``→4bit（稳）；本机实测 ``none``+bf16 可跑且更快/更准，但仅剩 ~0.4–0.8GB 余量。
        dtype: ``"auto"``（CUDA 优先 bfloat16，CPU float32）/ ``"bfloat16"`` / ``"float16"`` / ``"float32"``；
            缺省读 ``LUOZI_GROUNDER_DTYPE``。
        family: ``"qwen3vl"`` / ``"uground"`` / ``"uitars"`` / ...；缺省按模型名猜测，加载后用
            ``config.model_type`` 校正。
        coord_space: 模型输出坐标约定，默认 ``"auto"``（按家族约定 + 数值形态判断）；
            缺省读 ``LUOZI_GROUNDER_COORD_SPACE``。
        max_new_tokens: 生成上限。缺省读 ``LUOZI_GROUNDER_MAX_NEW_TOKENS``；再缺省按 prompt
            决定：bbox_only/tiny/uground/uitars → 32；含 label 的模板 → 96。
            **bbox-only prompt 实测 24 token 会截断 JSON（0/6 解析成功），不要低于 32。**
        use_logprob_confidence: 没有显式 confidence 时，用生成 token 平均概率作为置信度；
            缺省读 ``LUOZI_GROUNDER_LOGPROB``（默认开；关掉后 confidence 通常为 None）。
        local_files_only: 只读本地缓存/目录，不联网。
        prompt_template: 自定义 prompt 模板（用 ``{instruction}`` 占位），覆盖家族模板。
        prompt_variant: ``"auto"``（默认：qwen3vl 用低延迟 bbox-only 模板；其它家族用档案模板）/
            ``"label"``（Qwen3-VL 官方带 label 模板，延迟高 ~30%）/ ``"bbox_only"`` / ``"tiny"``；
            缺省读 ``LUOZI_GROUNDER_PROMPT_VARIANT``。
        attn_implementation: 默认 ``"sdpa"``（无需 flash-attn）；可设 ``None`` 用模型默认。
        **model_kwargs: 透传给 ``from_pretrained`` 的额外参数（谨慎使用）。
    """

    name = "hf"

    def __init__(
        self,
        model_path: str | os.PathLike[str] | None = None,
        *,
        device: str | None = None,
        quantization: str | None = None,
        dtype: str | None = None,
        family: str | None = None,
        coord_space: str | None = None,
        max_new_tokens: int | None = None,
        use_logprob_confidence: bool | None = None,
        local_files_only: bool = False,
        prompt_template: str | None = None,
        prompt_variant: str | None = None,
        attn_implementation: str | None = "sdpa",
        **model_kwargs: Any,
    ) -> None:
        env = os.environ.get

        def pick(explicit: Any, env_name: str, default: Any) -> Any:
            if explicit is not None:
                return explicit
            val = env(env_name)
            return val if val not in (None, "") else default

        env_path = os.environ.get("LUOZI_GROUNDER_MODEL")
        raw_path = model_path or env_path or DEFAULT_MODEL_ID
        self.model_path = str(raw_path)
        self._model_label = self._short_label(self.model_path, from_env=bool(env_path and not model_path))
        self.device_arg = str(pick(device, "LUOZI_GROUNDER_DEVICE", "auto"))
        self.quantization_arg = str(pick(quantization, "LUOZI_GROUNDER_QUANTIZATION", "auto"))
        self.dtype_arg = str(pick(dtype, "LUOZI_GROUNDER_DTYPE", "auto"))
        coord = str(pick(coord_space, "LUOZI_GROUNDER_COORD_SPACE", "auto"))
        self.coord_space = coord if coord in ("auto", "norm_1000", "norm_1", "raw_px") else "auto"
        self.local_files_only = bool(local_files_only) or str(
            env("LUOZI_GROUNDER_LOCAL_ONLY", "0")).lower() in ("1", "true", "yes", "on")
        lp = pick(use_logprob_confidence, "LUOZI_GROUNDER_LOGPROB", True)
        if isinstance(lp, str):
            lp = lp.strip().lower() not in ("0", "false", "no", "off", "")
        self.use_logprob_confidence = bool(lp)
        self.prompt_template = prompt_template
        self.attn_implementation = attn_implementation
        self.model_kwargs = dict(model_kwargs)

        family_env = env("LUOZI_GROUNDER_FAMILY")
        if family in PROFILES:
            fam = family
        elif family_env in PROFILES:
            fam = str(family_env)
        else:
            fam = guess_family(self.model_path)
        self.family = fam
        self._profile = PROFILES[self.family]

        variant = str(pick(prompt_variant, "LUOZI_GROUNDER_PROMPT_VARIANT", "auto"))
        if variant not in ("auto", "label", "bbox_only", "tiny"):
            raise ValueError(
                f"unsupported prompt_variant {variant!r}; expected auto|label|bbox_only|tiny")
        self.prompt_variant = variant
        if max_new_tokens is None:
            env_mnt = env("LUOZI_GROUNDER_MAX_NEW_TOKENS")
            if env_mnt:
                max_new_tokens = int(env_mnt)
        if max_new_tokens is None:
            max_new_tokens = self._recommended_max_new_tokens()
        self.max_new_tokens = int(max_new_tokens)

        self._lock = threading.RLock()
        self._model: Any = None
        self._processor: Any = None
        self._torch: Any = None
        self._torch_device: Any = None
        self._dtype_name: str | None = None
        self._quant_mode: str | None = None
        self._resolved_device: str | None = None
        self._load_ms: float | None = None
        self._loaded_at: str | None = None
        self._load_warnings: list[str] = []
        self._input_mode: str | None = None
        self._torch_device = None
        self._closed = False
        self.last_prompt: str | None = None

    # -- 元信息 -----------------------------------------------------------
    @staticmethod
    def _short_label(raw_path: str, from_env: bool = False) -> str:
        if from_env:
            return "env:LUOZI_GROUNDER_MODEL"
        p = Path(raw_path)
        return p.name if p.is_absolute() or p.exists() else raw_path

    @property
    def backend(self) -> str:
        return f"hf:{self.family}:{self._model_label}"

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def describe(self) -> dict[str, Any]:
        """返回当前配置/状态（用于日志、健康检查与评测报告）。"""
        return {
            "backend": self.backend,
            "model_path": self.model_path,
            "family": self.family,
            "loaded": self.is_loaded,
            "device": self._resolved_device,
            "dtype": self._dtype_name,
            "quantization": self._quant_mode,
            "coord_space": self.coord_space,
            "profile_coord_space": self._profile.coordinate_space,
            "max_new_tokens": self.max_new_tokens,
            "prompt_variant": self.prompt_variant,
            "use_logprob_confidence": self.use_logprob_confidence,
            "load_ms": self._load_ms,
            "load_warnings": list(self._load_warnings),
            "local_files_only": self.local_files_only,
        }

    # -- 懒加载 -----------------------------------------------------------
    def _import_runtime(self) -> None:
        """导入重依赖；失败时给出可执行的安装提示。"""
        try:
            import torch  # type: ignore
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "torch is not installed. Install CUDA build first, e.g.: "
                "pip install torch==2.6.0 torchvision==0.21.0 "
                "--index-url https://download.pytorch.org/whl/cu124 ; "
                f"underlying error: {type(exc).__name__}: {exc}") from exc
        try:
            import transformers  # type: ignore
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "transformers is not installed. Install with: "
                "pip install 'transformers==4.57.6' accelerate bitsandbytes safetensors "
                f"(requires torch first); underlying error: {type(exc).__name__}: {exc}") from exc
        self._torch = torch
        self._transformers = transformers

    def _resolve_device(self, torch: Any) -> str:
        want = (self.device_arg or "auto").lower()
        if want.startswith("cuda"):
            if torch.cuda.is_available():
                return "cuda:0" if want == "cuda" else want
            self._load_warnings.append("CUDA requested but unavailable; falling back to CPU")
            return "cpu"
        if want == "cpu":
            return "cpu"
        return "cuda:0" if torch.cuda.is_available() else "cpu"

    def _resolve_dtype(self, torch: Any, device: str) -> tuple[Any, str]:
        name = (self.dtype_arg or "auto").lower()
        if name == "auto":
            if device.startswith("cuda"):
                name = "bfloat16" if torch.cuda.is_bf16_supported() else "float16"
            else:
                name = "float32"
        mapping = {
            "bfloat16": torch.bfloat16, "bf16": torch.bfloat16,
            "float16": torch.float16, "fp16": torch.float16, "half": torch.float16,
            "float32": torch.float32, "fp32": torch.float32, "float": torch.float32,
        }
        if name not in mapping:
            raise ValueError(f"unsupported dtype {self.dtype_arg!r}")
        return mapping[name], name

    def _resolve_quant(self, device: str) -> str:
        q = (self.quantization_arg or "auto").lower()
        if q in ("none", "off", "false", "fp16", "bf16", "no"):
            return "none"
        if q == "auto":
            if not device.startswith("cuda"):
                return "none"
            try:
                import bitsandbytes  # noqa: F401  # type: ignore

                return "4bit"
            except Exception:  # noqa: BLE001 - 没装 bitsandbytes 就退回不量化
                return "none"
        if q in ("4bit", "int4", "nf4", "4"):
            return "4bit"
        if q in ("8bit", "int8", "8"):
            return "8bit"
        raise ValueError(f"unsupported quantization {self.quantization_arg!r}")

    def _load(self) -> None:
        """真正加载模型与 processor。调用方负责持锁；异常向上抛给 ground 处理。"""
        with self._lock:
            if self._model is not None:
                return
            started = time.perf_counter()
            self._import_runtime()
            torch, transformers = self._torch, self._transformers
            self._load_warnings = []
            device = self._resolve_device(torch)
            torch_dtype, dtype_name = self._resolve_dtype(torch, device)
            quant = self._resolve_quant(device)

            profile = PROFILES[self.family]
            cls_name = profile.model_cls
            cls = getattr(transformers, cls_name, None) if cls_name else None
            if cls is None:
                cls = getattr(transformers, "AutoModelForImageTextToText", None)
            if cls is None:
                raise RuntimeError("this transformers build has no AutoModelForImageTextToText; "
                                   "please install transformers>=4.57")
            trust = profile.trust_remote_code if self.family == "uitars" else False
            if self.family == "uitars":
                cls = getattr(transformers, "AutoModelForImageTextToText", cls)

            dtype_kw = "dtype" if self._tf_version() >= (4, 56) else "torch_dtype"
            load_kwargs: dict[str, Any] = {
                "trust_remote_code": trust,
                "local_files_only": self.local_files_only,
            }
            if self.attn_implementation:
                load_kwargs["attn_implementation"] = self.attn_implementation
            if quant != "none":
                from transformers import BitsAndBytesConfig  # type: ignore

                if quant == "4bit":
                    load_kwargs["quantization_config"] = BitsAndBytesConfig(
                        load_in_4bit=True,
                        bnb_4bit_quant_type="nf4",
                        bnb_4bit_use_double_quant=True,
                        bnb_4bit_compute_dtype=torch_dtype,
                    )
                else:
                    load_kwargs["quantization_config"] = BitsAndBytesConfig(load_in_8bit=True)
                load_kwargs["device_map"] = {"": 0} if device.startswith("cuda") else "cpu"
                # 量化时权重 dtype 由 bnb 决定；仍传 compute dtype 供加载器参考。
                load_kwargs[dtype_kw] = torch_dtype
            else:
                load_kwargs[dtype_kw] = torch_dtype
            load_kwargs.update(self.model_kwargs)

            logger.info("loading %s (family=%s, device=%s, dtype=%s, quant=%s)",
                        self.model_path, self.family, device, dtype_name, quant)
            t0 = time.perf_counter()
            try:
                model = cls.from_pretrained(self.model_path, **load_kwargs)
            except TypeError as exc:
                # transformers 4.56 vs 5.x 的 dtype 参数名差异兜底
                if dtype_kw in str(exc) or "dtype" in str(exc):
                    alt = "torch_dtype" if dtype_kw == "dtype" else "dtype"
                    load_kwargs.pop(dtype_kw, None)
                    load_kwargs[alt] = torch_dtype
                    model = cls.from_pretrained(self.model_path, **load_kwargs)
                else:
                    raise
            model_load_s = time.perf_counter() - t0
            if quant == "none":
                model = model.to(device)
            model.eval()
            try:
                self._torch_device = next(model.parameters()).device
            except StopIteration:  # pragma: no cover
                self._torch_device = torch.device(device)

            t1 = time.perf_counter()
            processor = transformers.AutoProcessor.from_pretrained(
                self.model_path, trust_remote_code=trust, local_files_only=self.local_files_only)
            proc_load_s = time.perf_counter() - t1
            # 用 config.model_type 校正 family（用户没显式指定 family 时）
            try:
                cfg = getattr(model, "config", None)
                mapped = family_from_config(getattr(cfg, "model_type", None))
                if mapped and mapped != self.family and not getattr(self, "_family_explicit", False):
                    # 仅当两者同为 Qwen2-VL 家族时按 config 校正；UGround/UI-TARS 特化档案保留。
                    if self.family in ("generic",):
                        self.family = mapped
                        self._profile = PROFILES[mapped]
            except Exception:  # noqa: BLE001
                pass

            self._model = model
            self._processor = processor
            self._resolved_device = str(self._torch_device)
            self._dtype_name = dtype_name
            self._quant_mode = quant
            self._load_ms = (time.perf_counter() - started) * 1000.0
            self._loaded_at = time.strftime("%Y-%m-%dT%H:%M:%S")
            self._closed = False
            logger.info("loaded %s in %.0f ms (model %.0f ms, processor %.0f ms)",
                        self.backend, self._load_ms, model_load_s * 1000, proc_load_s * 1000)
            if device.startswith("cuda"):
                try:
                    torch.cuda.empty_cache()
                except Exception:  # noqa: BLE001
                    pass

    def ensure_loaded(self) -> None:
        """显式加载（失败会抛异常）；与 ``warmup()`` 不同，便于启动时快速失败。"""
        self._load()

    def warmup(self, run_inference: bool = False) -> GroundingResult:
        """预加载模型；``run_inference=True`` 时再跑一次虚拟推理吸收首次调用开销。

        实测：仅加载权重后，同一进程的第一次 ``generate`` 可能比稳定态慢 2–4 倍
        （CUDA kernel/allocator 首次分配、CPU 线程池启动等）。生产启动时建议
        ``warmup(run_inference=True)``，代价是一次 768×480 空白图的推理（~1–2s 稳态，
        冷启动时更久）；失败返回 ``ok=False``，不抛异常。
        """
        started = time.perf_counter()
        try:
            with self._lock:
                first = self._load_ms is None
                self._load()
            extra: dict[str, Any] = {
                "loaded_now": first, "load_ms": self._load_ms,
                "device": self._resolved_device, "dtype": self._dtype_name,
                "quantization": self._quant_mode,
            }
            if run_inference:
                from PIL import Image

                dummy = Image.new("RGB", (768, 480), (245, 245, 245))
                r = self.ground(GroundingRequest(screenshot=dummy, instruction="example button"))
                extra["warmup_inference_ok"] = r.ok
                extra["warmup_inference_ms"] = r.latency_ms
                extra["warmup_inference_error"] = r.error
            return GroundingResult(
                ok=True, backend=self.backend,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                extra=extra,
            )
        except Exception as exc:  # noqa: BLE001
            msg = f"{type(exc).__name__}: {exc}"
            logger.error("warmup failed: %s", msg)
            return GroundingResult.failure(
                msg, backend=self.backend,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                extra={"load_warnings": list(self._load_warnings)})

    def close(self) -> None:
        """卸载模型并尽量释放显存；幂等，可再次 ground 触发重新懒加载。"""
        with self._lock:
            self._model = None
            self._processor = None
            self._load_ms = None
            if self._torch is not None:
                try:
                    gc.collect()
                    if self._torch.cuda.is_available():
                        self._torch.cuda.empty_cache()
                        self._torch.cuda.ipc_collect()
                except Exception:  # noqa: BLE001
                    pass
            self._closed = True

    # -- prompt / 输入 ----------------------------------------------------
    def _tf_major(self) -> int:
        try:
            return int(str(self._transformers.__version__).split(".")[0])
        except Exception:  # noqa: BLE001
            return 4

    def _tf_version(self) -> tuple[int, ...]:
        """解析 transformers 版本号为整数元组（如 ``(4, 57, 6)``）。"""
        try:
            parts = []
            for p in str(self._transformers.__version__).split(".")[:3]:
                digits = "".join(ch for ch in p if ch.isdigit())
                parts.append(int(digits) if digits else 0)
            return tuple(parts)  # type: ignore[return-value]
        except Exception:  # noqa: BLE001
            return (4,)

    def prompt_for(self, instruction: str, override: str | None = None) -> str:
        """构造 prompt；优先级：``override`` > 构造参数 ``prompt_template`` > prompt_variant/家族模板。"""
        template = override or self._effective_template()
        target = instruction.strip()
        if "{instruction}" in template:
            return template.format(instruction=target)
        return template.rstrip() + "\n\nTarget: " + target

    def _effective_template(self) -> str:
        """当前生效的 prompt 模板（不含单次 override）。

        ``prompt_variant="auto"``：Qwen3-VL 用低延迟 ``BBOX_ONLY_PROMPT``（实测 76 目标
        比带 label 模板更快且更准）；UGround/UI-TARS 等沿用各自档案的官方/参考模板。
        """
        if self.prompt_template is not None:
            return self.prompt_template
        if self.prompt_variant == "label":
            return QWEN3VL_PROMPT if self.family == "qwen3vl" else self._profile.prompt
        if self.prompt_variant == "bbox_only":
            return BBOX_ONLY_PROMPT
        if self.prompt_variant == "tiny":
            return TINY_PROMPT
        # auto
        if self.family == "qwen3vl":
            return BBOX_ONLY_PROMPT
        return self._profile.prompt

    def _recommended_max_new_tokens(self) -> int:
        """按模板给默认生成上限：bbox-only/点输出 32 足够；含 label 的模板需 96。"""
        tpl = self._effective_template()
        if tpl in (BBOX_ONLY_PROMPT, TINY_PROMPT, UGROUND_PROMPT, UITARS_PROMPT):
            return 32
        return 96
    def _build_inputs(self, image: Any, prompt: str) -> Any:
        """把 PIL 图像 + prompt 变成模型输入；兼容 Qwen3-VL 官方路径与旧 processor。"""
        processor = self._processor
        messages = [{
            "role": "user",
            "content": [
                {"type": "image", "image": image},
                {"type": "text", "text": prompt},
            ],
        }]
        errors: list[str] = []
        # 路径 A（Qwen3-VL 官方推荐）：apply_chat_template 直接 tokenize + 处理图像
        try:
            inputs = processor.apply_chat_template(
                messages, tokenize=True, add_generation_prompt=True,
                return_dict=True, return_tensors="pt")
            if inputs is not None and "input_ids" in inputs:
                self._input_mode = "apply_chat_template(tokenize=True)"
                return inputs
        except Exception as exc:  # noqa: BLE001
            errors.append(f"A:{type(exc).__name__}: {exc}")
        # 路径 B（旧 processor）：先渲染文本，再 processor(text=..., images=...)
        try:
            text = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            inputs = processor(text=[text], images=[image], return_tensors="pt", padding=True)
            self._input_mode = "apply_chat_template(tokenize=False)+processor"
            return inputs
        except Exception as exc:  # noqa: BLE001
            errors.append(f"B:{type(exc).__name__}: {exc}")
        raise RuntimeError("failed to build model inputs: " + " | ".join(errors))

    # -- 推理 -------------------------------------------------------------
    def _generate(self, image: Any, instruction: str, extra: dict[str, Any] | None = None) -> tuple[str, float | None]:
        """单次生成；返回 ``(raw_text, mean_token_prob)``。供子类/mock 覆盖以做无显卡测试。"""
        extra = {} if extra is None else extra
        torch = self._torch
        max_new = int(extra.get("max_new_tokens") or self.max_new_tokens)
        prompt = self.prompt_for(instruction, override=extra.get("prompt"))
        self.last_prompt = prompt
        inputs = self._build_inputs(image, prompt)
        device = self._torch_device or self._model.device
        try:
            inputs = inputs.to(device)
        except Exception:  # noqa: BLE001 - 个别 processor 返回普通 dict
            inputs = {k: (v.to(device) if hasattr(v, "to") else v) for k, v in dict(inputs).items()}

        gen_kwargs: dict[str, Any] = {
            "max_new_tokens": max_new,
            "do_sample": False,
            "use_cache": True,
        }
        if self.use_logprob_confidence:
            gen_kwargs.update(output_scores=True, return_dict_in_generate=True)

        with torch.inference_mode():
            output = self._model.generate(**inputs, **gen_kwargs)

        input_len = int(inputs["input_ids"].shape[1])
        if isinstance(output, dict) or hasattr(output, "sequences"):
            sequences = output.sequences if hasattr(output, "sequences") else output["sequences"]
            scores = getattr(output, "scores", None) if hasattr(output, "sequences") else output.get("scores")
        else:
            sequences, scores = output, None
        gen_ids = sequences[:, input_len:]
        raw_text = self._processor.batch_decode(
            gen_ids, skip_special_tokens=True, clean_up_tokenization_spaces=False)[0]

        conf: float | None = None
        if self.use_logprob_confidence and scores:
            try:
                logps: list[float] = []
                steps = min(len(scores), gen_ids.shape[1])
                for i in range(steps):
                    lp = torch.log_softmax(scores[i][0].float(), dim=-1)
                    logps.append(float(lp[int(gen_ids[0, i])].item()))
                if logps:
                    conf = math.exp(sum(logps) / len(logps))
                    conf = max(0.0, min(1.0, conf))
                    extra["_mean_token_prob"] = conf
                    extra["_gen_tokens"] = len(logps)
            except Exception as exc:  # noqa: BLE001 - 置信度失败不影响定位
                logger.debug("logprob confidence failed: %s", exc)
        extra["_prompt"] = prompt
        extra["_input_mode"] = self._input_mode
        extra["_generated_tokens"] = int(gen_ids.shape[1])
        return raw_text, conf

    # -- 主入口 -----------------------------------------------------------
    def ground(self, request: GroundingRequest) -> GroundingResult:
        """定位单个目标；任何运行时错误都转成 ``ok=False`` 的结果。"""
        started = time.perf_counter()

        def elapsed() -> float:
            return (time.perf_counter() - started) * 1000.0

        target = request.instruction if isinstance(request.instruction, str) else None
        req_id = request.request_id
        if not isinstance(request.instruction, str) or not request.instruction.strip():
            return GroundingResult.failure("instruction is empty", backend=self.backend,
                                           latency_ms=elapsed(), target=target, request_id=req_id)
        raw_text: str | None = None
        infer_extra: dict[str, Any] = {}
        try:
            image = to_pil_rgb(request.screenshot)
            frame_size = (int(image.width), int(image.height))
            screen_size = request.resolved_screen_size()
        except Exception as exc:  # noqa: BLE001
            return GroundingResult.failure(
                f"invalid screenshot: {type(exc).__name__}: {exc}", backend=self.backend,
                latency_ms=elapsed(), target=target, request_id=req_id)

        load_ms_this_call: float | None = None
        with self._lock:
            load_started = time.perf_counter()
            try:
                if self._model is None:
                    self._load()
                load_ms_this_call = (time.perf_counter() - load_started) * 1000.0
            except Exception as exc:  # noqa: BLE001
                msg = f"{type(exc).__name__}: {exc}"
                logger.error("model load failed: %s", msg)
                return GroundingResult.failure(
                    f"model load failed: {msg}", backend=self.backend, latency_ms=elapsed(),
                    target=target, request_id=req_id,
                    extra={"stage": "load", "load_warnings": list(self._load_warnings),
                           "device": self._resolved_device, "quantization": self._quant_mode})

            infer_started = time.perf_counter()
            try:
                raw_text, lp_conf = self._generate(image, request.instruction, infer_extra)
            except Exception as exc:  # noqa: BLE001
                infer_ms = (time.perf_counter() - infer_started) * 1000.0
                msg = f"{type(exc).__name__}: {exc}"
                logger.error("inference failed: %s", msg)
                extra: dict[str, Any] = {
                    "stage": "infer", "infer_ms": infer_ms,
                    "input_mode": infer_extra.get("_input_mode"),
                    "prompt_chars": len(infer_extra.get("_prompt") or ""),
                }
                if "out of memory" in msg.lower() or "OutOfMemory" in type(exc).__name__:
                    extra["hint"] = ("GPU OOM: use quantization='4bit', lower processor max_pixels, "
                                     "or crop the screenshot before grounding")
                    try:
                        if self._torch is not None and self._torch.cuda.is_available():
                            self._torch.cuda.empty_cache()
                    except Exception:  # noqa: BLE001
                        pass
                return GroundingResult.failure(
                    f"inference failed: {msg}", backend=self.backend, latency_ms=elapsed(),
                    target=target, request_id=req_id, extra=extra)
            infer_ms = (time.perf_counter() - infer_started) * 1000.0

        parsed = parse_grounding_output(
            raw_text,
            frame_size,
            coord_space=self.coord_space,
            default_coord_space=self._profile.coordinate_space,
            screen_origin=request.screen_origin,
            screen_size=screen_size,
            frame_scale=request.frame_scale,
        )
        extra = {
            "stage": "parse" if not parsed.ok else "done",
            "infer_ms": infer_ms,
            "load_ms_this_call": load_ms_this_call if load_ms_this_call and load_ms_this_call > 1.0 else None,
            "load_ms_total": self._load_ms,
            "device": self._resolved_device,
            "dtype": self._dtype_name,
            "quantization": self._quant_mode,
            "input_mode": infer_extra.get("_input_mode"),
            "generated_tokens": infer_extra.get("_generated_tokens"),
            "mean_token_prob": infer_extra.get("_mean_token_prob"),
            "prompt_chars": len(infer_extra.get("_prompt") or ""),
            "frame_size": list(frame_size),
            "screen_origin": list(request.screen_origin),
            "screen_size": list(screen_size),
            "frame_scale": list(request.frame_scale),
        }
        if "degenerate_bbox" in parsed.extra:
            extra["degenerate_bbox"] = True

        if not parsed.ok:
            extra["parse"] = {k: parsed.extra.get(k) for k in
                              ("reason", "parsed_coord_space", "source", "raw_values", "kind",
                               "candidate_count") if k in parsed.extra}
            extra["raw"] = raw_text
            return GroundingResult.failure(
                f"parse failed: {parsed.error}", backend=self.backend,
                latency_ms=elapsed(), raw=raw_text, target=target, request_id=req_id, extra=extra)

        extra["confidence_source"] = ("model_explicit" if parsed.confidence is not None
                                      else ("mean_token_prob" if lp_conf is not None else "unavailable"))
        extra["coord_source"] = parsed.extra.get("source")
        extra["parsed_coord_space"] = parsed.extra.get("parsed_coord_space")
        extra["candidate_count"] = parsed.extra.get("candidate_count", 1)
        extra["raw"] = raw_text
        confidence = parsed.confidence if parsed.confidence is not None else lp_conf
        return GroundingResult(
            ok=True,
            x=parsed.x,
            y=parsed.y,
            bbox=parsed.bbox,
            confidence=confidence,
            raw=raw_text,
            backend=self.backend,
            latency_ms=elapsed(),
            error=None,
            coord_space=COORD_SCREEN_PX,
            target=target,
            request_id=req_id,
            extra=extra,
        )

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return (f"HFGrounder(model_path={self.model_path!r}, family={self.family!r}, "
                f"loaded={self.is_loaded}, device={self._resolved_device!r}, "
                f"quantization={self._quant_mode!r})")


__all__ = [
    "BBOX_ONLY_PROMPT",
    "DEFAULT_MODEL_ID",
    "GENERIC_PROMPT",
    "HFGrounder",
    "PROFILES",
    "ParsedGrounding",
    "QWEN3VL_PROMPT",
    "TINY_PROMPT",
    "UGROUND_PROMPT",
    "UITARS_PROMPT",
    "family_from_config",
    "guess_family",
    "parse_grounding_output",
]
