"""落子 v2.0 纯视觉 GUI grounding 包。

对外契约（稳定，快眼只依赖这些）::

    from grounding import Grounder, GroundingRequest, GroundingResult, make_request

本地 HF 模型适配器（可选重依赖，惰性导入）::

    from grounding import HFGrounder          # 不会在 import 时加载 torch/权重
    g = HFGrounder("research/grounding/models/Qwen3-VL-2B-Instruct")
    res = g.ground(make_request(screenshot, "点击保存按钮"))

模块：
* :mod:`grounding.base`         — 契约、坐标换算、PIL/ndarray 统一（无 torch 依赖）
* :mod:`grounding.hf_grounder`  — HuggingFace 本地 VLM 适配器 + 输出解析器
"""

from __future__ import annotations

from typing import Any

from .base import (
    COORD_LOCAL_PX,
    COORD_NORM_1000,
    COORD_NORM_1,
    COORD_SCREEN_PX,
    BaseGrounder,
    Grounder,
    GroundingRequest,
    GroundingResult,
    ScreenshotLike,
    Stopwatch,
    clip_to_screen,
    make_request,
    map_local_to_screen,
    screenshot_size,
    to_pil_rgb,
)

__all__ = [
    "BaseGrounder",
    "COORD_LOCAL_PX",
    "COORD_NORM_1000",
    "COORD_NORM_1",
    "COORD_SCREEN_PX",
    "Grounder",
    "GroundingRequest",
    "GroundingResult",
    "ScreenshotLike",
    "Stopwatch",
    "clip_to_screen",
    "make_request",
    "map_local_to_screen",
    "screenshot_size",
    "to_pil_rgb",
    "HFGrounder",
    "ParsedGrounding",
    "parse_grounding_output",
]


def __getattr__(name: str) -> Any:
    """惰性导出 HF 适配器：只有访问 ``grounding.HFGrounder`` 时才 import 该模块。"""
    if name in {
        "HFGrounder",
        "ParsedGrounding",
        "parse_grounding_output",
        "DEFAULT_MODEL_ID",
        "PROFILES",
    }:
        from . import hf_grounder

        return getattr(hf_grounder, name)
    raise AttributeError(f"module 'grounding' has no attribute {name!r}")
