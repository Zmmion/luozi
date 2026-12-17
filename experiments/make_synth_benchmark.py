#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""落子 v2.0 合成离线 GUI grounding 基准生成器（纯 Pillow，无网络、无真实截图）。

用法（在 luozi/ 目录下）::

    python experiments/make_synth_benchmark.py
    python experiments/make_synth_benchmark.py --out datasets/synth_grounding --seed 20261217

产物（默认写入 ``luozi/datasets/synth_grounding/``）：
    *.png                 6 张 1024x640 合成界面截图
    ground_truth.json     图片元数据 + 每目标 instruction / bbox / center / kind ...
    README.md             数据说明（由本脚本根据本次生成结果自动写出）

设计约束
--------
* 固定 seed（默认 20261217）下输出 **逐字节确定**：同样的 Pillow 版本与字体生成同样的 PNG
  与同样的 ground_truth.json（JSON 中不写生成时间）。
* 每个目标在绘制时同步登记 bbox，坐标与绘制矩形同源，因此 bbox 与图片严格对应。
* 目标是“可交互控件/文本链接/图标”的矩形命中区，不是文字的墨迹紧包围盒。
* 所有目标两两不重叠（构建时断言），避免一个点同时命中两个标签。
* 100% 合成；不含任何真实截图、真实账号、真实密钥或音频。

坐标约定
--------
* 画布 1024x640，像素坐标，原点左上，x 向右、y 向下。
* ``bbox`` 为 ``[x, y, w, h]``（左上角 + 宽高）；``bbox_xyxy`` 为 ``[x0, y0, x1, y1]``。
* ``center`` 为 ``[cx, cy]``（浮点，bbox 几何中心）。
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import math
import random
import sys
from pathlib import Path
from typing import Any, Iterable, Sequence

from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 1024, 640
DEFAULT_SEED = 20261217
DATASET_NAME = "luozi_synth_grounding"
DATASET_VERSION = "1.0"
GENERATOR_VERSION = "1.0.0"
DEFAULT_OUT = Path(__file__).resolve().parents[1] / "datasets" / "synth_grounding"

KINDS = (
    "button",
    "text_link",
    "icon_label",
    "input",
    "icon_only",
    "tab",
    "toggle",
    "checkbox",
    "dropdown",
)

# ---------------------------------------------------------------------------
# 字体（Windows 自带微软雅黑；非 Windows 给出常见回退；找不到中文字体时明确报错）
# ---------------------------------------------------------------------------
_FONT_FILES: dict[str, list[str]] = {
    "regular": [
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/msyh.ttf",
        "C:/Windows/Fonts/simhei.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/System/Library/Fonts/PingFang.ttc",
    ],
    "bold": [
        "C:/Windows/Fonts/msyhbd.ttc",
        "C:/Windows/Fonts/msyhbd.ttf",
        "C:/Windows/Fonts/simhei.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/System/Library/Fonts/PingFang.ttc",
    ],
    "light": [
        "C:/Windows/Fonts/msyhl.ttc",
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
    ],
    "latin": [
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ],
    "latin_bold": [
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ],
    "mono": [
        "C:/Windows/Fonts/consola.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    ],
}

_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont] = {}
_FONT_PATH_CACHE: dict[str, str] = {}


def _font_path(style: str) -> str:
    if style in _FONT_PATH_CACHE:
        return _FONT_PATH_CACHE[style]
    candidates = list(_FONT_FILES.get(style, []))
    # bold/light/latin/mono 允许回退到通用中文字体
    candidates += [p for p in _FONT_FILES["regular"] if p not in candidates]
    for raw in candidates:
        p = Path(raw)
        if p.is_file():
            _FONT_PATH_CACHE[style] = str(p)
            return str(p)
    raise RuntimeError(
        "找不到可用中文字体。请在 experiments/make_synth_benchmark.py 的 _FONT_FILES 中加入本机字体路径。"
    )


def _font(style: str, size: int) -> ImageFont.FreeTypeFont:
    key = (style, int(size))
    if key not in _FONT_CACHE:
        _FONT_CACHE[key] = ImageFont.truetype(_font_path(style), int(size))
    return _FONT_CACHE[key]


def tw(text: str, style: str = "regular", size: int = 14) -> float:
    """文本前进宽度（像素，浮点）。"""
    return float(_font(style, size).getlength(text))


def text_center(d: ImageDraw.ImageDraw, cx: float, cy: float, text: str, *, style: str = "regular",
                size: int = 14, fill: str = "#111827") -> None:
    d.text((cx, cy), text, font=_font(style, size), fill=fill, anchor="mm")


def text_left(d: ImageDraw.ImageDraw, x: float, cy: float, text: str, *, style: str = "regular",
              size: int = 14, fill: str = "#111827") -> float:
    d.text((x, cy), text, font=_font(style, size), fill=fill, anchor="lm")
    return x + tw(text, style, size)


def text_top(d: ImageDraw.ImageDraw, x: float, y: float, text: str, *, style: str = "regular",
             size: int = 14, fill: str = "#111827") -> None:
    d.text((x, y), text, font=_font(style, size), fill=fill, anchor="la")


def text_right(d: ImageDraw.ImageDraw, x_right: float, cy: float, text: str, *, style: str = "regular",
               size: int = 14, fill: str = "#111827") -> float:
    d.text((x_right, cy), text, font=_font(style, size), fill=fill, anchor="rm")
    return x_right - tw(text, style, size)


# ---------------------------------------------------------------------------
# 几何 / 色彩小工具
# ---------------------------------------------------------------------------
def _hex(c: str) -> tuple[int, int, int]:
    c = c.lstrip("#")
    return (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))


def _mix(a: str, b: str, t: float) -> str:
    ca, cb = _hex(a), _hex(b)
    return "#%02X%02X%02X" % tuple(int(round(ca[i] + (cb[i] - ca[i]) * t)) for i in range(3))


def vgradient(size: tuple[int, int], top: str, bottom: str) -> Image.Image:
    w, h = size
    img = Image.new("RGB", (w, h), top)
    d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(1, h - 1)
        d.line([(0, y), (w, y)], fill=_mix(top, bottom, t))
    return img


def soft_shadow(img: Image.Image, box: Sequence[int], radius: int, *, offset: tuple[int, int] = (0, 10),
                blur: int = 18, alpha: int = 46) -> None:
    """在 RGB 图上叠加一块高斯模糊阴影（不改变后面绘制的坐标系）。"""
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    x0, y0, x1, y1 = box
    od.rounded_rectangle([x0 + offset[0], y0 + offset[1], x1 + offset[0], y1 + offset[1]],
                         radius=radius, fill=(15, 23, 42, alpha))
    overlay = overlay.filter(ImageFilter.GaussianBlur(blur))
    base = img.convert("RGBA")
    base.alpha_composite(overlay)
    img.paste(base.convert("RGB"))


def add_glow(img: Image.Image, shapes: Iterable[tuple[Sequence[int], tuple[int, int, int, int]]],
             blur: int = 34) -> None:
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    for box, rgba in shapes:
        od.ellipse(box, fill=rgba)
    overlay = overlay.filter(ImageFilter.GaussianBlur(blur))
    base = img.convert("RGBA")
    base.alpha_composite(overlay)
    img.paste(base.convert("RGB"))


# ---------------------------------------------------------------------------
# 矢量小图标：全部用 Pillow 几何图元绘制；归一化坐标 (u,v) ∈ [0,1]^2
# ---------------------------------------------------------------------------
def draw_icon(d: ImageDraw.ImageDraw, name: str, rect: Sequence[float], color: str,
              bg: str = "#FFFFFF", stroke: float | None = None) -> None:
    x0, y0, x1, y1 = [float(v) for v in rect]
    w, h = x1 - x0, y1 - y0
    m = min(w, h)
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    sw = int(stroke) if stroke is not None else max(1, int(round(m * 0.095)))

    def pt(u: float, v: float) -> tuple[float, float]:
        return (x0 + u * w, y0 + v * h)

    def pts(*uv: tuple[float, float]) -> list[tuple[float, float]]:
        return [pt(u, v) for u, v in uv]

    def line(*uv: tuple[float, float], width: int | None = None, fill: str | None = None) -> None:
        d.line(pts(*uv), fill=fill or color, width=width or sw, joint="curve")

    n = name
    if n == "search":
        r = 0.24 * m
        ccx, ccy = x0 + 0.42 * w, y0 + 0.42 * h
        d.ellipse([ccx - r, ccy - r, ccx + r, ccy + r], outline=color, width=sw)
        d.line([ccx + r * 0.72, ccy + r * 0.72, x0 + 0.86 * w, y0 + 0.86 * h],
               fill=color, width=max(sw, 2))
    elif n == "bell":
        d.polygon(pts((0.22, 0.68), (0.24, 0.52), (0.29, 0.36), (0.38, 0.25), (0.5, 0.2),
                      (0.62, 0.25), (0.71, 0.36), (0.76, 0.52), (0.78, 0.68)), fill=color)
        d.rounded_rectangle([x0 + 0.18 * w, y0 + 0.64 * h, x0 + 0.82 * w, y0 + 0.76 * h],
                            radius=0.06 * m, fill=color)
        d.ellipse([x0 + 0.43 * w, y0 + 0.78 * h, x0 + 0.57 * w, y0 + 0.94 * h], fill=color)
        d.ellipse([x0 + 0.45 * w, y0 + 0.08 * h, x0 + 0.55 * w, y0 + 0.21 * h], fill=color)
    elif n == "user":
        d.ellipse([x0 + 0.32 * w, y0 + 0.12 * h, x0 + 0.68 * w, y0 + 0.48 * h], fill=color)
        d.pieslice([x0 + 0.16 * w, y0 + 0.5 * h, x0 + 0.84 * w, y0 + 1.08 * h], 180, 360, fill=color)
    elif n == "star":
        R, r = 0.43 * m, 0.18 * m
        star = []
        for i in range(10):
            ang = -math.pi / 2 + i * math.pi / 5
            rad = R if i % 2 == 0 else r
            star.append((cx + rad * math.cos(ang), y0 + 0.53 * h + rad * math.sin(ang)))
        d.polygon(star, fill=color)
    elif n == "share":
        nodes = [(0.25, 0.5), (0.75, 0.22), (0.75, 0.78)]
        for u, v in nodes[1:]:
            line(nodes[0], (u, v), width=max(sw, 2))
        for u, v in nodes:
            r = 0.1 * m
            d.ellipse([x0 + u * w - r, y0 + v * h - r, x0 + u * w + r, y0 + v * h + r], fill=color)
    elif n == "heart":
        d.ellipse([x0 + 0.14 * w, y0 + 0.2 * h, x0 + 0.52 * w, y0 + 0.58 * h], fill=color)
        d.ellipse([x0 + 0.48 * w, y0 + 0.2 * h, x0 + 0.86 * w, y0 + 0.58 * h], fill=color)
        d.polygon(pts((0.17, 0.46), (0.83, 0.46), (0.5, 0.86)), fill=color)
    elif n == "message":
        d.rounded_rectangle([x0 + 0.14 * w, y0 + 0.16 * h, x0 + 0.86 * w, y0 + 0.68 * h],
                            radius=0.2 * m, fill=color)
        d.polygon(pts((0.28, 0.66), (0.24, 0.9), (0.5, 0.68)), fill=color)
        for u in (0.36, 0.5, 0.64):
            r = 0.055 * m
            d.ellipse([x0 + u * w - r, y0 + 0.42 * h - r, x0 + u * w + r, y0 + 0.42 * h + r], fill=bg)
    elif n == "dots":
        for u in (0.24, 0.5, 0.76):
            r = 0.085 * m
            d.ellipse([x0 + u * w - r, cy - r, x0 + u * w + r, cy + r], fill=color)
    elif n == "home":
        d.polygon(pts((0.5, 0.1), (0.92, 0.46), (0.82, 0.46), (0.82, 0.88), (0.58, 0.88),
                      (0.58, 0.62), (0.42, 0.62), (0.42, 0.88), (0.18, 0.88), (0.18, 0.46),
                      (0.08, 0.46)), fill=color)
    elif n == "bar_chart":
        for u0, u1, v0 in ((0.18, 0.34, 0.52), (0.42, 0.58, 0.32), (0.66, 0.82, 0.14)):
            d.rounded_rectangle([x0 + u0 * w, y0 + v0 * h, x0 + u1 * w, y0 + 0.86 * h],
                                radius=0.035 * m, fill=color)
    elif n in ("gear", "settings"):
        d.ellipse([cx - 0.23 * m, cy - 0.23 * m, cx + 0.23 * m, cy + 0.23 * m], outline=color, width=sw)
        d.ellipse([cx - 0.07 * m, cy - 0.07 * m, cx + 0.07 * m, cy + 0.07 * m], fill=color)
        for i in range(8):
            ang = i * math.pi / 4
            d.line([cx + 0.32 * m * math.cos(ang), cy + 0.32 * m * math.sin(ang),
                    cx + 0.45 * m * math.cos(ang), cy + 0.45 * m * math.sin(ang)],
                   fill=color, width=max(sw, int(round(0.11 * m))))
    elif n == "refresh":
        r = 0.29 * m
        d.arc([cx - r, cy - r, cx + r, cy + r], start=40, end=320, fill=color, width=max(sw, 2))
        a = math.radians(320)
        ex, ey = cx + r * math.cos(a), cy + r * math.sin(a)
        tx, ty = -math.sin(a), math.cos(a)
        nx, ny = math.cos(a), math.sin(a)
        L, Wd = 0.2 * m, 0.13 * m
        d.polygon([(ex + tx * L, ey + ty * L),
                   (ex + nx * Wd - tx * 0.04 * m, ey + ny * Wd - ty * 0.04 * m),
                   (ex - nx * Wd - tx * 0.04 * m, ey - ny * Wd - ty * 0.04 * m)], fill=color)
    elif n in ("sliders", "filter"):
        for v, knob in ((0.28, 0.36), (0.5, 0.66), (0.72, 0.46)):
            d.line([(x0 + 0.16 * w, y0 + v * h), (x0 + 0.84 * w, y0 + v * h)], fill=color, width=sw)
            r = 0.085 * m
            d.ellipse([x0 + knob * w - r, y0 + v * h - r, x0 + knob * w + r, y0 + v * h + r], fill=color)
    elif n == "download":
        line((0.5, 0.12), (0.5, 0.62), width=max(sw, 2))
        line((0.3, 0.42), (0.5, 0.64), (0.7, 0.42), width=max(sw, 2))
        line((0.2, 0.72), (0.2, 0.86), (0.8, 0.86), (0.8, 0.72), width=max(sw, 2))
    elif n == "upload":
        line((0.5, 0.64), (0.5, 0.14), width=max(sw, 2))
        line((0.3, 0.34), (0.5, 0.12), (0.7, 0.34), width=max(sw, 2))
        line((0.2, 0.72), (0.2, 0.86), (0.8, 0.86), (0.8, 0.72), width=max(sw, 2))
    elif n == "folder":
        d.polygon(pts((0.08, 0.26), (0.42, 0.26), (0.52, 0.38), (0.92, 0.38),
                      (0.92, 0.82), (0.08, 0.82)), fill=color)
    elif n == "image":
        d.rounded_rectangle([x0 + 0.1 * w, y0 + 0.14 * h, x0 + 0.9 * w, y0 + 0.86 * h],
                            radius=0.12 * m, outline=color, width=sw)
        r = 0.07 * m
        d.ellipse([x0 + 0.68 * w - r, y0 + 0.31 * h - r, x0 + 0.68 * w + r, y0 + 0.31 * h + r], fill=color)
        line((0.22, 0.72), (0.42, 0.48), (0.57, 0.64), (0.68, 0.54), (0.8, 0.7), width=max(sw, 2))
    elif n == "trash":
        line((0.16, 0.28), (0.84, 0.28), width=max(sw, 2))
        line((0.38, 0.18), (0.62, 0.18), width=max(sw, 2))
        d.polygon(pts((0.24, 0.32), (0.76, 0.32), (0.7, 0.88), (0.3, 0.88)), fill=color)
        line((0.42, 0.44), (0.44, 0.76), width=max(sw, 2), fill=bg)
        line((0.58, 0.44), (0.56, 0.76), width=max(sw, 2), fill=bg)
    elif n == "arrow_left":
        line((0.82, 0.5), (0.2, 0.5), width=max(sw, 2))
        line((0.42, 0.26), (0.18, 0.5), (0.42, 0.74), width=max(sw, 2))
    elif n == "close":
        line((0.24, 0.24), (0.76, 0.76), width=max(sw, 2))
        line((0.76, 0.24), (0.24, 0.76), width=max(sw, 2))
    elif n == "plus":
        line((0.5, 0.2), (0.5, 0.8), width=max(sw, 2))
        line((0.2, 0.5), (0.8, 0.5), width=max(sw, 2))
    elif n == "globe":
        d.ellipse([x0 + 0.1 * w, y0 + 0.1 * h, x0 + 0.9 * w, y0 + 0.9 * h], outline=color, width=sw)
        d.ellipse([x0 + 0.32 * w, y0 + 0.1 * h, x0 + 0.68 * w, y0 + 0.9 * h], outline=color, width=sw)
        line((0.1, 0.5), (0.9, 0.5), width=sw)
    elif n == "mail":
        d.rounded_rectangle([x0 + 0.1 * w, y0 + 0.2 * h, x0 + 0.9 * w, y0 + 0.82 * h],
                            radius=0.08 * m, outline=color, width=sw)
        line((0.17, 0.29), (0.5, 0.56), (0.83, 0.29), width=sw)
    elif n == "eye":
        d.ellipse([x0 + 0.08 * w, y0 + 0.25 * h, x0 + 0.92 * w, y0 + 0.75 * h], outline=color, width=sw)
        d.ellipse([cx - 0.13 * m, cy - 0.13 * m, cx + 0.13 * m, cy + 0.13 * m], fill=color)
        d.ellipse([cx - 0.05 * m, cy - 0.05 * m, cx + 0.05 * m, cy + 0.05 * m], fill=bg)
    elif n == "check":
        line((0.2, 0.53), (0.42, 0.75), (0.82, 0.27), width=max(sw, 2))
    elif n == "file":
        d.polygon(pts((0.24, 0.1), (0.6, 0.1), (0.8, 0.3), (0.8, 0.9), (0.24, 0.9)), fill=color)
        d.polygon(pts((0.6, 0.1), (0.6, 0.3), (0.8, 0.3)), fill=bg)
    elif n == "sheet":
        d.rounded_rectangle([x0 + 0.16 * w, y0 + 0.12 * h, x0 + 0.84 * w, y0 + 0.88 * h],
                            radius=0.07 * m, outline=color, width=sw)
        line((0.16, 0.36), (0.84, 0.36), width=sw)
        line((0.16, 0.6), (0.84, 0.6), width=sw)
        line((0.5, 0.12), (0.5, 0.88), width=sw)
    elif n == "cloud":
        d.ellipse([x0 + 0.1 * w, y0 + 0.42 * h, x0 + 0.46 * w, y0 + 0.78 * h], fill=color)
        d.ellipse([x0 + 0.32 * w, y0 + 0.24 * h, x0 + 0.72 * w, y0 + 0.68 * h], fill=color)
        d.ellipse([x0 + 0.56 * w, y0 + 0.42 * h, x0 + 0.9 * w, y0 + 0.78 * h], fill=color)
        d.rectangle([x0 + 0.24 * w, y0 + 0.6 * h, x0 + 0.76 * w, y0 + 0.8 * h], fill=color)
    elif n == "chevron_down":
        line((0.24, 0.38), (0.5, 0.64), (0.76, 0.38), width=max(sw, 2))
    elif n == "lock":
        d.rounded_rectangle([x0 + 0.24 * w, y0 + 0.44 * h, x0 + 0.76 * w, y0 + 0.86 * h],
                            radius=0.08 * m, fill=color)
        d.arc([x0 + 0.32 * w, y0 + 0.16 * h, x0 + 0.68 * w, y0 + 0.64 * h], 180, 360,
              fill=color, width=max(sw, 2))
    elif n == "calendar":
        d.rounded_rectangle([x0 + 0.12 * w, y0 + 0.2 * h, x0 + 0.88 * w, y0 + 0.88 * h],
                            radius=0.08 * m, outline=color, width=sw)
        line((0.12, 0.4), (0.88, 0.4), width=sw)
        line((0.32, 0.1), (0.32, 0.28), width=sw)
        line((0.68, 0.1), (0.68, 0.28), width=sw)
    elif n == "cart":
        line((0.1, 0.24), (0.24, 0.24), (0.36, 0.66), (0.78, 0.66), (0.86, 0.36), (0.28, 0.36),
             width=max(sw, 2))
        for u in (0.4, 0.72):
            r = 0.07 * m
            d.ellipse([x0 + u * w - r, y0 + 0.82 * h - r, x0 + u * w + r, y0 + 0.82 * h + r], fill=color)
    elif n == "menu":
        for v in (0.28, 0.5, 0.72):
            line((0.18, v), (0.82, v), width=max(sw, 2))
    elif n == "phone":
        d.rounded_rectangle([x0 + 0.3 * w, y0 + 0.1 * h, x0 + 0.7 * w, y0 + 0.9 * h],
                            radius=0.1 * m, outline=color, width=sw)
        d.ellipse([cx - 0.035 * m, y0 + 0.76 * h - 0.035 * m, cx + 0.035 * m, y0 + 0.76 * h + 0.035 * m],
                  fill=color)
    elif n == "moon":
        d.ellipse([cx - 0.32 * m, cy - 0.32 * m, cx + 0.32 * m, cy + 0.32 * m], fill=color)
        d.ellipse([cx - 0.12 * m, cy - 0.42 * m, cx + 0.46 * m, cy + 0.16 * m], fill=bg)
    elif n == "send":
        d.polygon(pts((0.12, 0.46), (0.88, 0.14), (0.6, 0.86), (0.46, 0.56)), fill=color)
        line((0.46, 0.56), (0.88, 0.14), width=max(sw, 2), fill=bg)
    else:
        raise KeyError(f"unknown icon: {name!r}")


# ---------------------------------------------------------------------------
# 场景与目标登记
# ---------------------------------------------------------------------------
class Scene:
    def __init__(self, rng: random.Random, image_id: str, title: str, style: str, theme: str,
                 description: str, bg: str | Image.Image = "#FFFFFF") -> None:
        self.rng = rng
        self.image_id = image_id
        self.title = title
        self.style = style
        self.theme = theme
        self.description = description
        if isinstance(bg, Image.Image):
            self.image = bg.convert("RGB")
        else:
            self.image = Image.new("RGB", (W, H), bg)
        self.draw = ImageDraw.Draw(self.image)
        self.targets: list[dict[str, Any]] = []

    def reset_draw(self) -> None:
        self.draw = ImageDraw.Draw(self.image)

    def add_target(self, key: str, kind: str, box: Sequence[float], instruction: str, target: str,
                   *, text: str | None = None, has_text: bool | None = None, icon: str | None = None,
                   container: str = "page", aliases: Sequence[str] | None = None,
                   language: str = "zh") -> None:
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        x, y, w, h = (int(round(v)) for v in box)
        x0, y0, x1, y1 = x, y, x + w, y + h
        if x0 < 0 or y0 < 0 or x1 > W or y1 > H:
            raise ValueError(f"{self.image_id}/{key}: bbox out of canvas: {[x, y, w, h]}")
        if w < 24 or h < 24:
            raise ValueError(f"{self.image_id}/{key}: bbox too small: {[x, y, w, h]}")
        if has_text is None:
            has_text = text is not None
        if has_text and not (isinstance(text, str) and text.strip()):
            raise ValueError(f"{self.image_id}/{key}: has_text=True requires non-empty text")
        if kind == "icon_only" and (has_text or text is not None or not icon):
            raise ValueError(f"{self.image_id}/{key}: icon_only must have has_text=False, text=None, icon set")
        cx = round((x0 + x1) / 2.0, 2)
        cy = round((y0 + y1) / 2.0, 2)
        if aliases is None:
            aliases = [text] if text else [target]
        record = {
            "id": f"{self.image_id}__{key}",
            "image_id": self.image_id,
            "image": f"{self.image_id}.png",
            "instruction": instruction,
            "target": target,
            "kind": kind,
            "bbox": [x0, y0, w, h],
            "bbox_xyxy": [x0, y0, x1, y1],
            "center": [cx, cy],
            "has_text": bool(has_text),
            "text": text,
            "icon": icon,
            "container": container,
            "aliases": list(aliases),
            "language": language,
        }
        self.targets.append(record)


# ===========================================================================
# 场景 1：浅色新闻/门户网页
# ===========================================================================
def scene_light_web_article(rng: random.Random) -> Scene:
    paper = "#F6F2EA"
    ink = "#1F2937"
    muted = "#6B7280"
    accent = "#B8452E"
    soft = "#F3EFE8"
    hair = "#E5DED2"
    card = "#FFFFFF"
    sc = Scene(rng, "light_web_article", "晨光日报 · 科技频道", "web_article", "light",
               "浅色新闻门户：顶部导航/搜索、正文阅读区、文章操作栏、热门推荐侧栏", paper)
    d = sc.draw

    # ---- 顶栏 ----
    d.rectangle([0, 0, W, 74], fill="#FFFFFF")
    d.line([(0, 74), (W, 74)], fill=hair, width=1)
    d.rounded_rectangle([40, 20, 72, 54], radius=9, fill=accent)
    text_center(d, 56, 37, "晨", style="bold", size=18, fill="#FFFFFF")
    text_left(d, 82, 37, "晨光日报", style="bold", size=22, fill=ink)

    nav_map = {"首页": "nav_home", "科技": "nav_tech", "财经": "nav_finance"}
    nav_items = ["首页", "科技", "财经"]
    rng.shuffle(nav_items)
    nx = 238 + rng.randint(-6, 6)
    for label in nav_items:
        active = label == "首页"
        fstyle = "bold" if active else "regular"
        w = int(tw(label, fstyle, 16)) + 24
        y = 24 + rng.randint(-2, 2)
        h = 30
        if active:
            d.rounded_rectangle([nx, y, nx + w, y + h], radius=15, fill="#FBEDE8")
        text_center(d, nx + w / 2, y + h / 2, label, style=fstyle, size=16,
                    fill=accent if active else ink)
        sc.add_target(
            nav_map[label], "text_link", (nx, y, w, h),
            f"点击顶部导航栏中的「{label}」链接", label, text=label, container="top_nav",
            aliases=[label, {"首页": "Home", "科技": "Tech", "财经": "Finance"}[label]],
            language="zh",
        )
        nx += w + 10

    # ---- 搜索框 + 搜索图标按钮 + 通知/用户图标 ----
    sx = 612 + rng.randint(-8, 8)
    d.rounded_rectangle([sx, 18, sx + 228, 54], radius=18, fill=soft, outline="#DDD4C6", width=1)
    draw_icon(d, "search", (sx + 12, 28, sx + 30, 46), muted, bg=soft, stroke=2)
    text_left(d, sx + 38, 36, "搜索文章、作者或话题", style="regular", size=14, fill=muted)
    sc.add_target("search_input", "input", (sx, 18, 228, 36),
                  "在顶部搜索框中输入要搜索的文章关键词", "搜索文章、作者或话题", text="搜索文章、作者或话题",
                  icon="search", container="top_nav", aliases=["搜索框", "搜索文章", "search box"],
                  language="zh")
    sbtn = (sx + 238, 18, sx + 276, 56)
    d.rounded_rectangle(sbtn, radius=12, fill=accent)
    draw_icon(d, "search", (sbtn[0] + 9, sbtn[1] + 9, sbtn[2] - 9, sbtn[3] - 9), "#FFFFFF", bg=accent,
              stroke=2)
    sc.add_target("search_button", "icon_only", (sx + 238, 18, 38, 38),
                  "点击顶部搜索框右侧的放大镜图标，提交搜索", "搜索按钮（放大镜图标）",
                  icon="search", container="top_nav", aliases=["搜索", "搜索按钮", "search", "magnifier"],
                  language="zh")

    bx = 916
    d.rounded_rectangle([bx, 17, bx + 40, 57], radius=12, fill=soft, outline=hair, width=1)
    draw_icon(d, "bell", (bx + 9, 26, bx + 31, 48), accent, bg=soft, stroke=2)
    sc.add_target("bell_button", "icon_only", (bx, 17, 40, 40),
                  "点击右上角的铃铛图标，查看消息通知", "通知按钮（铃铛图标）",
                  icon="bell", container="top_nav", aliases=["通知", "铃铛", "bell", "notifications"],
                  language="zh")

    ux = 966
    d.ellipse([ux, 17, ux + 40, 57], fill="#ECE6F5")
    draw_icon(d, "user", (ux + 8, 25, ux + 32, 49), "#5B4B8A", bg="#ECE6F5", stroke=2)
    sc.add_target("user_button", "icon_only", (ux, 17, 40, 40),
                  "点击右上角的人物头像图标，打开个人中心", "个人中心（用户头像图标）",
                  icon="user", container="top_nav", aliases=["头像", "个人中心", "user", "avatar", "profile"],
                  language="zh")

    # ---- 文章卡片 ----
    ax0, ay0, ax1, ay1 = 44, 98, 716, 598
    soft_shadow(sc.image, (ax0, ay0, ax1, ay1), 18, offset=(0, 10), blur=20, alpha=38)
    sc.reset_draw()
    d = sc.draw
    d.rounded_rectangle([ax0, ay0, ax1, ay1], radius=18, fill=card)
    kicker = "科技 · 深度"
    kw = int(tw(kicker, "bold", 12)) + 20
    d.rounded_rectangle([72, 122, 72 + kw, 146], radius=12, fill="#FBEDE8")
    text_center(d, 72 + kw / 2, 134, kicker, style="bold", size=12, fill=accent)
    text_top(d, 72, 164, "端侧小模型，正在重新定义桌面助手", style="bold", size=29, fill=ink)
    text_left(d, 72, 228, "2026-12-17 · 记者 林溪 · 阅读约 8 分钟", style="regular", size=13, fill=muted)
    d.line([(72, 252), (688, 252)], fill=hair, width=1)

    body_lines = [
        (276, "过去一年，多模态小模型在端侧设备上的表现突飞猛进。"),
        (308, "从会议纪要到屏幕理解，桌面助手开始真正“看见”界面，"),
        (340, "并在本地完成规划与点击。相比云端方案，端侧推理延迟"),
        (372, "更低，也更容易保护用户隐私。"),
        (410, "不过，纯视觉方案依然面临挑战：小图标、无文字按钮和"),
        (442, "动态弹窗，都是 grounding 准确率的“失分点”。"),
    ]
    for by, line_text in body_lines:
        text_top(d, 72, by, line_text, style="regular", size=16, fill="#374151")

    # 正文内嵌文字链接
    prefix = "相关阅读："
    link_label = "查看完整评测报告"
    lx = 72 + tw(prefix, "regular", 16) + 2
    ly = 486
    text_top(d, 72, ly, prefix, style="regular", size=16, fill="#374151")
    text_top(d, lx, ly, link_label, style="bold", size=16, fill=accent)
    lw = int(tw(link_label, "bold", 16))
    d.line([(lx, ly + 23), (lx + lw, ly + 23)], fill=accent, width=1)
    sc.add_target("inline_link", "text_link", (lx - 4, ly - 4, lw + 10, 32),
                  "点击文章正文中的「查看完整评测报告」链接", link_label, text=link_label,
                  container="article_body", aliases=[link_label, "评测报告", "full report"], language="zh")

    # 文章底部操作栏
    d.line([(72, 520), (688, 520)], fill=hair, width=1)
    for i, (label, icon_name, aliases) in enumerate([
        ("收藏", "star", ["收藏", "星标", "favorite", "bookmark"]),
        ("分享", "share", ["分享", "share"]),
    ]):
        bx0 = 72 + i * 112
        by0 = 532
        d.rounded_rectangle([bx0, by0, bx0 + 100, by0 + 44], radius=12, fill=soft, outline=hair, width=1)
        draw_icon(d, icon_name, (bx0 + 16, by0 + 12, bx0 + 36, by0 + 32), accent, bg=soft, stroke=2)
        text_left(d, bx0 + 44, by0 + 22, label, style="bold", size=15, fill=ink)
        sc.add_target(
            f"action_{'star' if i == 0 else 'share'}", "icon_label", (bx0, by0, 100, 44),
            f"点击文章底部的「{label}」按钮（左侧带{('星形' if i == 0 else '分享')}图标）",
            label, text=label, icon=icon_name, container="article_actions", aliases=aliases, language="zh",
        )

    for i, (key, icon_name, target, instruction, aliases) in enumerate([
        ("action_like", "heart", "点赞（爱心图标）", "点击文章底部的爱心图标，为文章点赞",
         ["点赞", "爱心", "like", "heart"]),
        ("action_comment", "message", "评论（气泡图标）", "点击文章底部的评论气泡图标，查看评论区",
         ["评论", "气泡", "comment", "message"]),
        ("action_more", "dots", "更多操作（三个点图标）", "点击文章底部的三个点图标，打开更多操作菜单",
         ["更多", "三个点", "more", "ellipsis"]),
    ]):
        bx0 = 518 + i * 52
        by0 = 534
        d.rounded_rectangle([bx0, by0, bx0 + 40, by0 + 40], radius=12, fill=soft, outline=hair, width=1)
        draw_icon(d, icon_name, (bx0 + 9, by0 + 9, bx0 + 31, by0 + 31), "#4B5563", bg=soft, stroke=2)
        sc.add_target(key, "icon_only", (bx0, by0, 40, 40), instruction, target, icon=icon_name,
                      container="article_actions", aliases=aliases, language="zh")

    # ---- 侧栏 ----
    sx0, sy0, sx1, sy1 = 740, 98, 980, 598
    soft_shadow(sc.image, (sx0, sy0, sx1, sy1), 18, offset=(0, 10), blur=20, alpha=38)
    sc.reset_draw()
    d = sc.draw
    d.rounded_rectangle([sx0, sy0, sx1, sy1], radius=18, fill=card)
    d.rounded_rectangle([762, 126, 766, 146], radius=2, fill=accent)
    text_left(d, 774, 136, "热门推荐", style="bold", size=18, fill=ink)
    d.line([(762, 158), (958, 158)], fill=hair, width=1)

    hot = [
        ("AI 助手走进办公室", "workplace"),
        ("固态电池量产提速", "battery"),
        ("开源模型生态观察", "opensource"),
    ]
    for i, (title, key) in enumerate(hot):
        y = 170 + i * 56
        d.ellipse([766, y + 13, 774, y + 21], fill=accent)
        text_left(d, 786, y + 17, title, style="bold", size=15, fill=ink)
        sc.add_target(
            f"hot_{key}", "text_link", (760, y, 208, 36),
            f"点击右侧「热门推荐」中的「{title}」链接", title, text=title, container="sidebar",
            aliases=[title, {"workplace": "AI assistant in office", "battery": "solid-state battery",
                             "opensource": "open-source models"}[key]], language="zh",
        )
        if i < len(hot) - 1:
            d.line([(762, y + 44), (958, y + 44)], fill="#EFEAE1", width=1)

    # 侧栏推广小卡
    d.rounded_rectangle([760, 356, 960, 472], radius=14, fill=soft)
    draw_icon(d, "mail", (778, 374, 802, 398), accent, bg=soft, stroke=2)
    text_left(d, 812, 386, "加入读者群", style="bold", size=15, fill=ink)
    text_left(d, 778, 422, "每日精选 3 条科技要闻，", style="regular", size=12, fill=muted)
    text_left(d, 778, 442, "与 2 万读者一起看见未来。", style="regular", size=12, fill=muted)

    # 订阅按钮
    bx0, by0, bw, bh = 760, 506, 200, 46
    d.rounded_rectangle([bx0, by0, bx0 + bw, by0 + bh], radius=12, fill=accent)
    text_center(d, bx0 + bw / 2, by0 + bh / 2, "订阅周刊", style="bold", size=16, fill="#FFFFFF")
    sc.add_target("subscribe_button", "button", (bx0, by0, bw, bh),
                  "点击侧栏底部的「订阅周刊」按钮，订阅每周精选", "订阅周刊", text="订阅周刊",
                  container="sidebar", aliases=["订阅周刊", "subscribe", "newsletter"], language="zh")
    text_center(d, 860, 574, "广告 · 晨光科技", style="regular", size=11, fill="#9CA3AF")
    return sc


# ===========================================================================
# 场景 2：深色监控台 / Web console dashboard
# ===========================================================================
def scene_dark_web_console(rng: random.Random) -> Scene:
    ink = "#E6EDF7"
    muted = "#93A4BC"
    accent = "#38BDF8"
    bg = vgradient((W, H), "#0B1220", "#0F1A2E")
    sc = Scene(rng, "dark_web_console", "流星监控台 · Meteor Ops", "web_console_dashboard", "dark",
               "深色运维监控台：左侧图标导航栏、顶部搜索/刷新/通知、标签页、筛选与导出按钮、告警列表链接", bg)
    d = sc.draw

    # 左侧图标栏
    d.rectangle([0, 0, 78, H], fill="#0E1729")
    d.line([(78, 0), (78, H)], fill="#1E2D45", width=1)
    d.rounded_rectangle([20, 22, 58, 60], radius=12, fill="#0EA5E9")
    text_center(d, 39, 41, "L", style="latin_bold", size=22, fill="#06121F")
    rail = [
        ("rail_home", "home", "首页图标", "点击左侧导航栏的主页图标，回到服务概览", ["首页", "主页", "home"]),
        ("rail_chart", "bar_chart", "指标图表图标", "点击左侧导航栏的柱状图图标，查看指标监控",
         ["指标", "图表", "监控", "chart", "metrics"]),
        ("rail_settings", "gear", "设置图标", "Click the gear icon in the left navigation rail to open settings",
         ["设置", "齿轮", "settings", "gear"]),
        ("rail_user", "user", "用户图标", "点击左侧导航栏的人物图标，打开账户与团队管理",
         ["用户", "账户", "团队", "user", "account"]),
    ]
    for i, (key, icon_name, target, instruction, aliases) in enumerate(rail):
        y = 108 + i * 56 + rng.randint(-2, 2)
        active = i == 0
        d.rounded_rectangle([17, y, 61, y + 44], radius=12,
                            fill="#1B3552" if active else "#111D33",
                            outline="#26466B" if active else None, width=1)
        draw_icon(d, icon_name, (27, y + 10, 51, y + 34), accent if active else muted,
                  bg="#1B3552" if active else "#111D33", stroke=2)
        sc.add_target(key, "icon_only", (17, y, 44, 44), instruction, target, icon=icon_name,
                      container="sidebar", aliases=aliases,
                      language="en" if key == "rail_settings" else "zh")

    # 顶栏
    d.rectangle([78, 0, W, 72], fill="#0C1628")
    d.line([(78, 72), (W, 72)], fill="#1E2D45", width=1)
    text_left(d, 108, 36, "流星监控台", style="bold", size=22, fill=ink)
    tx = 108 + tw("流星监控台", "bold", 22) + 12
    d.rounded_rectangle([tx, 27, tx + 86, 47], radius=10, fill="#13253C")
    text_center(d, tx + 43, 37, "METEOR OPS", style="latin_bold", size=10, fill=accent)

    qx = 338 + rng.randint(-6, 6)
    d.rounded_rectangle([qx, 16, qx + 248, 54], radius=18, fill="#111D33", outline="#24344D", width=1)
    draw_icon(d, "search", (qx + 12, 26, qx + 32, 46), muted, bg="#111D33", stroke=2)
    text_left(d, qx + 40, 35, "搜索服务、指标或告警…", style="regular", size=14, fill="#7E90AA")
    sc.add_target("search_input", "input", (qx, 16, 248, 38),
                  "在顶部搜索框中输入服务名、指标或告警关键词", "搜索服务、指标或告警",
                  text="搜索服务、指标或告警…", icon="search", container="top_bar",
                  aliases=["搜索框", "搜索服务", "search"], language="zh")

    rx = qx + 260
    d.rounded_rectangle([rx, 15, rx + 38, 53], radius=11, fill="#13253C", outline="#24344D", width=1)
    draw_icon(d, "refresh", (rx + 9, 24, rx + 29, 44), accent, bg="#13253C", stroke=2)
    sc.add_target("refresh_button", "icon_only", (rx, 15, 38, 38),
                  "Click the refresh icon in the top bar to reload the latest metrics",
                  "刷新按钮（环形箭头图标）", icon="refresh", container="top_bar",
                  aliases=["刷新", "重新加载", "refresh", "reload"], language="en")

    bnx = rx + 48
    d.rounded_rectangle([bnx, 15, bnx + 38, 53], radius=11, fill="#13253C", outline="#24344D", width=1)
    draw_icon(d, "bell", (bnx + 8, 23, bnx + 30, 45), "#FBBF24", bg="#13253C", stroke=2)
    d.ellipse([bnx + 25, 20, bnx + 33, 28], fill="#F87171")
    sc.add_target("bell_button", "icon_only", (bnx, 15, 38, 38),
                  "点击右上角的通知铃铛图标，查看未读告警提醒", "通知按钮（铃铛图标）",
                  icon="bell", container="top_bar", aliases=["通知", "铃铛", "未读提醒", "bell", "notifications"],
                  language="zh")

    # 右侧装饰头像（不标注）
    d.ellipse([954, 17, 992, 55], fill="#1B2E4A")
    draw_icon(d, "user", (962, 25, 984, 47), "#7DD3FC", bg="#1B2E4A", stroke=2)

    # 标题与标签页
    text_left(d, 108, 105, "服务概览", style="bold", size=24, fill=ink)
    text_left(d, 108, 130, "过去 24 小时 · 全部区域 · 6 个核心服务", style="regular", size=12, fill=muted)

    tab_y = 92
    for i, (label, key, active) in enumerate([("概览", "tab_overview", True), ("告警", "tab_alerts", False)]):
        tx0 = 838 + i * 80
        d.rounded_rectangle([tx0, tab_y, tx0 + 74, tab_y + 38], radius=11,
                            fill="#16283F" if active else "#0F1B2F",
                            outline="#26466B" if active else "#1B2C44", width=1)
        if active:
            d.rounded_rectangle([tx0 + 22, tab_y + 32, tx0 + 52, tab_y + 35], radius=1, fill=accent)
        text_center(d, tx0 + 37, tab_y + 18, label, style="bold" if active else "regular", size=14,
                    fill=accent if active else muted)
        sc.add_target(key, "tab", (tx0, tab_y, 74, 38),
                      "点击「概览」标签页，查看整体运行状态" if active else "点击「告警」标签页，查看全部告警事件",
                      label, text=label, container="tabs", aliases=[label, "overview" if active else "alerts"],
                      language="zh")

    # 三张指标卡（仅展示，不标注）
    card_y = 152
    stats_cards = [
        ("P95 响应延迟", "128 ms", "↓ 12.4% 较昨日", "#34D399"),
        ("服务可用性", "99.2%", "↑ 0.3% 较昨日", "#34D399"),
        ("活跃告警", "3", "2 条待处理", "#FBBF24"),
    ]
    cw, gap = 281, 20
    for i, (label, value, delta, dcol) in enumerate(stats_cards):
        x0 = 108 + i * (cw + gap)
        y0 = card_y + rng.randint(-2, 2)
        d.rounded_rectangle([x0, y0, x0 + cw, y0 + 98], radius=14, fill="#131F33", outline="#22324A", width=1)
        text_left(d, x0 + 20, y0 + 26, label, style="regular", size=13, fill=muted)
        text_left(d, x0 + 20, y0 + 58, value, style="bold", size=28, fill=ink)
        text_left(d, x0 + 20, y0 + 84, delta, style="regular", size=11, fill=dcol)
        # 小装饰条
        d.rounded_rectangle([x0 + cw - 46, y0 + 22, x0 + cw - 20, y0 + 26], radius=2,
                            fill=["#38BDF8", "#34D399", "#FBBF24"][i])

    # 告警面板
    px0, py0, px1, py1 = 108, 272, 992, 598
    d.rounded_rectangle([px0, py0, px1, py1], radius=16, fill="#131F33", outline="#22324A", width=1)
    text_left(d, 132, 300, "最近告警", style="bold", size=17, fill=ink)
    d.rounded_rectangle([132 + int(tw("最近告警", "bold", 17)) + 12, 290, 132 + int(tw("最近告警", "bold", 17)) + 58, 311],
                        radius=10, fill="#3B1D24")
    text_center(d, 132 + int(tw("最近告警", "bold", 17)) + 35, 300, "5 条", style="bold", size=11, fill="#FCA5A5")

    # 筛选按钮
    fx, fy, fw, fh = 692, 282, 154, 38
    d.rounded_rectangle([fx, fy, fx + fw, fy + fh], radius=11, fill="#1B2C46", outline="#2D4566", width=1)
    draw_icon(d, "sliders", (fx + 12, fy + 10, fx + 30, fy + 28), "#B6C8E2", bg="#1B2C46", stroke=2)
    text_left(d, fx + 38, fy + fh / 2, "最近 24 小时", style="regular", size=13, fill=ink)
    sc.add_target("filter_button", "button", (fx, fy, fw, fh),
                  "点击告警列表右上角的「最近 24 小时」筛选按钮，切换统计时间范围", "最近 24 小时",
                  text="最近 24 小时", icon="sliders", container="alert_panel",
                  aliases=["筛选", "时间范围", "最近24小时", "filter", "time range"], language="zh")

    # 导出按钮
    ex, ey, ew, eh = 858, 282, 110, 38
    d.rounded_rectangle([ex, ey, ex + ew, ey + eh], radius=11, fill="#0EA5E9")
    draw_icon(d, "download", (ex + 12, ey + 9, ex + 30, ey + 27), "#06121F", bg="#0EA5E9", stroke=2)
    text_left(d, ex + 36, ey + eh / 2, "导出报表", style="bold", size=13, fill="#06121F")
    sc.add_target("export_button", "button", (ex, ey, ew, eh),
                  "Click the 导出报表 button to export the current alert report as CSV",
                  "导出报表", text="导出报表", icon="download", container="alert_panel",
                  aliases=["导出", "下载报表", "export", "download report"], language="en")

    # 表头
    d.line([(132, 332), (968, 332)], fill="#22324A", width=1)
    for cx0, label in [(136, "级别"), (210, "服务"), (336, "告警内容"), (768, "时间"), (900, "操作")]:
        text_left(d, cx0, 344, label, style="regular", size=11, fill="#7E90AA")

    rows = [
        ("严重", "#F87171", "支付网关", "响应超时率超过 5%", "14:21", True),
        ("警告", "#FBBF24", "对象存储", "写入延迟高于阈值 200ms", "14:08", True),
        ("警告", "#FBBF24", "语音网关", "实时连接数接近上限", "13:52", True),
        ("提示", "#60A5FA", "搜索服务", "索引重建任务已完成", "13:40", False),
        ("提示", "#60A5FA", "账户中心", "证书将在 14 天后过期", "13:15", False),
    ]
    row_h = 44
    for i, (sev, sev_color, svc, msg, when, has_link) in enumerate(rows):
        cy = 360 + i * row_h + row_h / 2
        if i % 2 == 0:
            d.rounded_rectangle([120, cy - row_h / 2 + 2, 980, cy + row_h / 2 - 2], radius=8, fill="#16243A")
        d.ellipse([135, cy - 4, 143, cy + 4], fill=sev_color)
        text_left(d, 150, cy, sev, style="bold", size=12, fill=sev_color)
        text_left(d, 210, cy, svc, style="bold", size=14, fill=ink)
        text_left(d, 336, cy, msg, style="regular", size=14, fill="#C3D0E2")
        text_left(d, 768, cy, when, style="mono", size=13, fill=muted)
        if has_link:
            lw = int(tw("查看", "bold", 13))
            lx0 = 900
            d.rounded_rectangle([lx0, cy - 15, lx0 + 58, cy + 15], radius=8, fill="#122E45")
            text_center(d, lx0 + 29, cy, "查看", style="bold", size=13, fill=accent)
            sc.add_target(
                f"alert_link_{i + 1}", "text_link", (lx0, cy - 16, 58, 32),
                f"在「最近告警」列表中，点击第 {i + 1} 条告警（{svc}）的「查看」链接",
                "查看", text="查看", container="alert_list",
                aliases=["查看", svc, "view", "details"],
                language="zh",
            )
        else:
            text_center(d, 929, cy, "已处理", style="regular", size=12, fill="#64748B")
        if i < len(rows) - 1:
            d.line([(132, cy + row_h / 2), (968, cy + row_h / 2)], fill="#1D2C43", width=1)
    return sc


# ===========================================================================
# 场景 3：浅色桌面 + 文件资源管理器窗口
# ===========================================================================
def scene_light_desktop_files(rng: random.Random) -> Scene:
    ink = "#1E293B"
    muted = "#64748B"
    accent = "#2563EB"
    bg = vgradient((W, H), "#BED7F6", "#EADFF8")
    add_glow(bg, [((690, -140, 1120, 300), (255, 255, 255, 95)),
                  ((-160, 360, 260, 800), (255, 255, 255, 80)),
                  ((300, 420, 800, 900), (224, 231, 255, 110))], blur=42)
    sc = Scene(rng, "light_desktop_files", "桌面 · 文件资源管理器", "desktop_window", "light",
               "浅色桌面：壁纸、桌面图标、任务栏 + 文件资源管理器窗口（标题栏/工具栏图标、侧栏链接、文件行、新建按钮）", bg)
    d = sc.draw

    # ---- 桌面图标（左上纵列）----
    desktop_icons = [
        ("desktop_projects", "folder", "#F59E0B", "项目资料", "双击桌面左侧的「项目资料」文件夹图标，打开该项目目录",
         ["项目资料", "文件夹", "projects", "folder"]),
        ("desktop_design", "image", "#7C3AED", "设计稿", "双击桌面左侧的「设计稿」图片图标，查看界面设计稿",
         ["设计稿", "图片", "design", "images"]),
        ("desktop_trash", "trash", "#475569", "回收站", "双击桌面左侧的「回收站」图标，清空已删除的文件",
         ["回收站", "垃圾桶", "trash", "recycle bin"]),
    ]
    for i, (key, icon_name, icol, label, instruction, aliases) in enumerate(desktop_icons):
        x0 = 32
        y0 = 40 + i * 116 + rng.randint(-2, 2)
        d.rounded_rectangle([x0, y0, x0 + 98, y0 + 96], radius=14, fill="#F4F8FF", outline="#FFFFFF", width=1)
        draw_icon(d, icon_name, (x0 + 28, y0 + 12, x0 + 70, y0 + 54), icol, bg="#F4F8FF", stroke=3)
        text_center(d, x0 + 49, y0 + 76, label, style="bold", size=13, fill=ink)
        sc.add_target(key, "icon_label", (x0, y0, 98, 96), instruction, label, text=label,
                      icon=icon_name, container="desktop", aliases=aliases, language="zh")

    # ---- 任务栏 ----
    d.rectangle([0, 590, W, H], fill="#F8FAFC")
    d.line([(0, 590), (W, 590)], fill="#CBD5E1", width=1)
    taskbar = [
        ("task_home", "home", "开始菜单（主页图标）", "点击底部任务栏的主页图标，打开开始菜单", ["开始", "主页", "start", "home"]),
        ("task_browser", "globe", "浏览器（地球图标）", "点击底部任务栏的地球图标，打开浏览器", ["浏览器", "地球", "browser", "globe"]),
        ("task_settings", "gear", "系统设置（齿轮图标）", "点击底部任务栏的齿轮图标，打开系统设置", ["设置", "齿轮", "settings", "gear"]),
        ("task_mail", "mail", "邮件（信封图标）", "点击底部任务栏的信封图标，打开邮件应用", ["邮件", "信封", "mail", "email"]),
    ]
    for i, (key, icon_name, target, instruction, aliases) in enumerate(taskbar):
        x0 = 405 + i * 58
        y0 = 595
        active = i == 0
        d.rounded_rectangle([x0, y0, x0 + 40, y0 + 40], radius=11,
                            fill="#DBEAFE" if active else "#EEF2F7")
        draw_icon(d, icon_name, (x0 + 9, y0 + 9, x0 + 31, y0 + 31), "#1D4ED8" if active else "#475569",
                  bg="#DBEAFE" if active else "#EEF2F7", stroke=2)
        sc.add_target(key, "icon_only", (x0, y0, 40, 40), instruction, target, icon=icon_name,
                      container="taskbar", aliases=aliases, language="zh")
    text_right(d, 986, 615, "14:32", style="latin_bold", size=15, fill="#334155")
    text_right(d, 930, 615, "12月17日 周四", style="regular", size=12, fill="#64748B")

    # ---- 文件资源管理器窗口 ----
    wx0, wy0, wx1, wy1 = 166, 40, 988, 578
    soft_shadow(sc.image, (wx0, wy0, wx1, wy1), 16, offset=(0, 14), blur=24, alpha=60)
    sc.reset_draw()
    d = sc.draw
    d.rounded_rectangle([wx0, wy0, wx1, wy1], radius=16, fill="#FFFFFF", outline="#CBD5E1", width=1)
    # 标题栏
    d.rounded_rectangle([wx0 + 1, wy0 + 1, wx1 - 1, wy0 + 50], radius=15, fill="#F8FAFC")
    d.rectangle([wx0 + 1, wy0 + 36, wx1 - 1, wy0 + 50], fill="#F8FAFC")
    d.line([(wx0, wy0 + 50), (wx1, wy0 + 50)], fill="#E2E8F0", width=1)
    draw_icon(d, "folder", (188, 54, 208, 74), "#F59E0B", bg="#F8FAFC", stroke=2)
    text_left(d, 216, 64, "文件资源管理器", style="bold", size=14, fill=ink)
    text_left(d, 216 + tw("文件资源管理器", "bold", 14) + 8, 65, "— 项目资料", style="regular", size=13, fill=muted)
    # 装饰性最小化/最大化
    d.line([(846, 64), (858, 64)], fill="#64748B", width=2)
    d.rectangle([866, 58, 878, 70], outline="#64748B", width=2)
    # 标题栏：搜索 + 关闭（图标按钮目标）
    for i, (key, icon_name, ix, icol, ibg, target, instruction, aliases) in enumerate([
        ("title_search", "search", 896, "#334155", "#EEF2F7", "标题栏搜索图标",
         "点击窗口右上角的放大镜图标，搜索文件", ["搜索", "放大镜", "search"]),
        ("title_close", "close", 940, "#DC2626", "#FEE2E2", "关闭窗口按钮（× 图标）",
         "点击窗口右上角的 × 图标，关闭文件资源管理器窗口", ["关闭", "叉号", "close", "×"]),
    ]):
        d.rounded_rectangle([ix, 51, ix + 34, 85], radius=9, fill=ibg)
        draw_icon(d, icon_name, (ix + 9, 60, ix + 25, 76), icol, bg=ibg, stroke=2)
        sc.add_target(key, "icon_only", (ix, 51, 34, 34), instruction, target, icon=icon_name,
                      container="window_titlebar", aliases=aliases, language="zh")

    # 工具栏
    d.rectangle([wx0 + 1, 91, wx1 - 1, 142], fill="#F8FAFC")
    d.line([(wx0, 142), (wx1, 142)], fill="#E2E8F0", width=1)
    for key, icon_name, ix, instruction, target, aliases in [
        ("toolbar_back", "arrow_left", 186, "点击工具栏左侧的返回箭头，回到上一个文件夹", "返回按钮（左箭头图标）",
         ["返回", "后退", "左箭头", "back", "arrow"]),
        ("toolbar_refresh", "refresh", 230, "Click the refresh icon in the toolbar to reload the file list",
         "刷新按钮（环形箭头图标）", ["刷新", "重新加载", "refresh", "reload"]),
    ]:
        d.rounded_rectangle([ix, 102, ix + 36, 138], radius=10, fill="#EEF2F7", outline="#E2E8F0", width=1)
        draw_icon(d, icon_name, (ix + 9, 111, ix + 27, 129), "#334155", bg="#EEF2F7", stroke=2)
        sc.add_target(key, "icon_only", (ix, 102, 36, 36), instruction, target, icon=icon_name,
                      container="window_toolbar", aliases=aliases,
                      language="en" if key == "toolbar_refresh" else "zh")

    # 地址栏（装饰，不标注）
    d.rounded_rectangle([282, 104, 708, 136], radius=9, fill="#FFFFFF", outline="#E2E8F0", width=1)
    text_left(d, 296, 120, "此电脑  ›  文档  ›  项目资料", style="regular", size=12, fill="#475569")

    # 新建文件夹按钮
    nb = (806, 100, 152, 36)
    d.rounded_rectangle([nb[0], nb[1], nb[0] + nb[2], nb[1] + nb[3]], radius=10, fill=accent)
    draw_icon(d, "plus", (nb[0] + 14, nb[1] + 9, nb[0] + 32, nb[1] + 27), "#FFFFFF", bg=accent, stroke=2)
    text_left(d, nb[0] + 40, nb[1] + nb[3] / 2, "新建文件夹", style="bold", size=13, fill="#FFFFFF")
    sc.add_target("new_folder_button", "button", nb,
                  "点击工具栏右侧的「新建文件夹」按钮，在当前位置创建文件夹", "新建文件夹",
                  text="新建文件夹", icon="plus", container="window_toolbar",
                  aliases=["新建", "新建文件夹", "new folder", "create"], language="zh")

    # 侧栏
    d.rounded_rectangle([182, 156, 342, 560], radius=12, fill="#F8FAFC", outline="#EEF2F7", width=1)
    text_left(d, 198, 174, "快速访问", style="bold", size=11, fill="#94A3B8")
    side_links = [
        ("side_docs", "folder", "文档", "点击文件窗口左侧的「文档」链接，切换到文档目录", ["文档", "documents", "docs"]),
        ("side_pics", "image", "图片", "点击文件窗口左侧的「图片」链接，切换到图片目录", ["图片", "pictures", "photos"]),
        ("side_downloads", "download", "下载", "点击文件窗口左侧的「下载」链接，切换到下载目录", ["下载", "downloads"]),
    ]
    for i, (key, icon_name, label, instruction, aliases) in enumerate(side_links):
        y = 196 + i * 46
        active = i == 0
        if active:
            d.rounded_rectangle([194, y, 330, y + 38], radius=9, fill="#E0ECFF")
        draw_icon(d, icon_name, (206, y + 11, 224, y + 29), "#1D4ED8" if active else "#64748B",
                  bg="#E0ECFF" if active else "#F8FAFC", stroke=2)
        text_left(d, 236, y + 19, label, style="bold" if active else "regular", size=14,
                  fill="#1D4ED8" if active else ink)
        sc.add_target(key, "text_link", (198, y, 128, 38), instruction, label, text=label, icon=icon_name,
                      container="window_sidebar", aliases=aliases, language="zh")

    # 文件列表
    text_left(d, 366, 178, "项目资料", style="bold", size=20, fill=ink)
    text_right(d, 958, 180, "6 个项目", style="regular", size=12, fill=muted)
    files = [
        ("季度报告.pdf", "file", "#EF4444", "PDF 文档 · 2.4 MB", True),
        ("预算表.xlsx", "sheet", "#10B981", "Excel 表格 · 86 KB", True),
        ("产品路线图.pptx", "file", "#F97316", "演示文稿 · 5.1 MB", False),
        ("用户访谈记录.docx", "file", "#3B82F6", "Word 文档 · 320 KB", False),
        ("设计规范.pdf", "file", "#EF4444", "PDF 文档 · 8.7 MB", False),
        ("归档 2025", "folder", "#F59E0B", "文件夹 · 12 个项目", False),
    ]
    for i, (name, icon_name, icol, meta, is_target) in enumerate(files):
        y = 208 + i * 52
        cy = y + 22
        if i == 0:
            d.rounded_rectangle([360, y, 960, y + 44], radius=9, fill="#F1F5F9")
        draw_icon(d, icon_name, (376, cy - 11, 398, cy + 11), icol, bg="#F1F5F9" if i == 0 else "#FFFFFF",
                  stroke=2)
        text_left(d, 410, cy, name, style="bold" if is_target else "regular", size=14, fill=ink)
        text_right(d, 946, cy, meta, style="regular", size=12, fill=muted)
        if is_target:
            sc.add_target(
                "file_report" if i == 0 else "file_budget", "icon_label", (366, y + 2, 230, 40),
                "在文件列表中点击「季度报告.pdf」文件，选中或打开它" if i == 0
                else "在文件列表中点击「预算表.xlsx」文件，选中或打开它",
                name, text=name, icon=icon_name, container="file_list",
                aliases=[name, name.split(".")[0], "report" if i == 0 else "budget"],
                language="zh",
            )
        if i < len(files) - 1:
            d.line([(368, y + 46), (948, y + 46)], fill="#F1F5F9", width=1)
    return sc


# ===========================================================================
# 场景 4：深色设置中心
# ===========================================================================
def scene_dark_web_settings(rng: random.Random) -> Scene:
    ink = "#E7EDF7"
    muted = "#8FA3BD"
    accent = "#818CF8"
    accent_strong = "#6366F1"
    card = "#101B2D"
    border = "#22324B"
    bg = vgradient((W, H), "#080E1A", "#0D1626")
    sc = Scene(rng, "dark_web_settings", "设置中心 · Preferences", "web_settings", "dark",
               "深色设置页：返回/搜索图标、左侧设置导航链接、输入框、下拉框、两个开关、保存/退出按钮、更新日志链接", bg)
    d = sc.draw

    # 顶栏
    d.rectangle([0, 0, W, 78], fill="#0A1220")
    d.line([(0, 78), (W, 78)], fill=border, width=1)
    bx = (32, 20, 40, 40)
    d.rounded_rectangle([bx[0], bx[1], bx[0] + bx[2], bx[1] + bx[3]], radius=11, fill="#16243A",
                        outline="#2B3F5C", width=1)
    draw_icon(d, "arrow_left", (bx[0] + 10, bx[1] + 10, bx[0] + 30, bx[1] + 30), ink, bg="#16243A", stroke=2)
    sc.add_target("back_button", "icon_only", bx,
                  "点击左上角的返回箭头图标，返回上一页", "返回按钮（左箭头图标）", icon="arrow_left",
                  container="top_bar", aliases=["返回", "后退", "左箭头", "back", "arrow"], language="zh")
    text_left(d, 88, 40, "设置中心", style="bold", size=23, fill=ink)
    text_left(d, 88 + tw("设置中心", "bold", 23) + 12, 41, "Preferences", style="regular", size=14, fill=muted)

    sx = (948, 20, 40, 40)
    d.rounded_rectangle([sx[0], sx[1], sx[0] + sx[2], sx[1] + sx[3]], radius=11, fill="#16243A",
                        outline="#2B3F5C", width=1)
    draw_icon(d, "search", (sx[0] + 10, sx[1] + 10, sx[0] + 30, sx[1] + 30), ink, bg="#16243A", stroke=2)
    sc.add_target("search_button", "icon_only", sx,
                  "点击右上角的放大镜图标，搜索设置项", "搜索设置（放大镜图标）", icon="search",
                  container="top_bar", aliases=["搜索", "放大镜", "search", "find setting"], language="zh")

    # 左侧导航
    d.rounded_rectangle([40, 102, 278, 598], radius=16, fill=card, outline=border, width=1)
    text_left(d, 62, 128, "设置导航", style="bold", size=11, fill="#7C8DA8")
    nav_items = [
        ("nav_general", "通用", "点击左侧设置导航中的「通用」项", ["通用", "general"]),
        ("nav_appearance", "外观与主题", "点击左侧设置导航中的「外观与主题」项", ["外观", "主题", "appearance", "theme"]),
        ("nav_notifications", "通知", "点击左侧设置导航中的「通知」项", ["通知", "notifications"]),
        ("nav_security", "账户与安全", "点击左侧设置导航中的「账户与安全」项", ["账户", "安全", "account", "security"]),
        ("nav_privacy", "隐私", "点击左侧设置导航中的「隐私」项", ["隐私", "privacy"]),
    ]
    for i, (key, label, instruction, aliases) in enumerate(nav_items):
        y = 156 + i * 52
        active = i == 0
        if active:
            d.rounded_rectangle([58, y, 260, y + 42], radius=11, fill="#1C2A48", outline="#31456B", width=1)
            d.rounded_rectangle([58, y + 11, 61, y + 31], radius=1, fill=accent)
        text_left(d, 82, y + 21, label, style="bold" if active else "regular", size=14,
                  fill=accent if active else "#C8D5E8")
        sc.add_target(key, "text_link", (58, y, 202, 42), instruction, label, text=label,
                      container="settings_nav", aliases=aliases, language="zh")
    text_left(d, 62, 566, "落子 v2.0.0-dev", style="regular", size=11, fill="#5F718D")

    # 主面板
    d.rounded_rectangle([300, 102, 984, 598], radius=16, fill=card, outline=border, width=1)
    text_left(d, 330, 138, "通用设置", style="bold", size=22, fill=ink)
    text_left(d, 330, 168, "管理显示名称、界面语言与启动行为", style="regular", size=13, fill=muted)

    # 显示名称
    text_left(d, 330, 224, "显示名称", style="bold", size=15, fill=ink)
    text_left(d, 330, 248, "显示在任务列表与共享页面中", style="regular", size=12, fill=muted)
    inp = (612, 218, 340, 44)
    d.rounded_rectangle([inp[0], inp[1], inp[0] + inp[2], inp[1] + inp[3]], radius=10, fill="#0B1424",
                        outline="#2A3B58", width=1)
    text_left(d, inp[0] + 16, inp[1] + 22, "林溪", style="regular", size=15, fill=ink)
    text_right(d, inp[0] + inp[2] - 14, inp[1] + 22, "3 / 20", style="regular", size=11, fill="#5F718D")
    sc.add_target("display_name_input", "input", inp,
                  "点击「显示名称」输入框，修改显示名称", "显示名称输入框", text="林溪",
                  container="settings_form", aliases=["显示名称", "昵称", "用户名", "display name"],
                  language="zh")

    # 界面语言（下拉）
    text_left(d, 330, 306, "界面语言", style="bold", size=15, fill=ink)
    text_left(d, 330, 330, "应用菜单与提示信息使用的语言", style="regular", size=12, fill=muted)
    dd = (612, 298, 340, 44)
    d.rounded_rectangle([dd[0], dd[1], dd[0] + dd[2], dd[1] + dd[3]], radius=10, fill="#0B1424",
                        outline="#2A3B58", width=1)
    text_left(d, dd[0] + 16, dd[1] + 22, "简体中文", style="regular", size=15, fill=ink)
    draw_icon(d, "chevron_down", (dd[0] + dd[2] - 34, dd[1] + 13, dd[0] + dd[2] - 14, dd[1] + 31), "#AAB9D0",
              bg="#0B1424", stroke=2)
    sc.add_target("language_dropdown", "dropdown", dd,
                  "Click the 界面语言 dropdown to choose a different language for the app",
                  "界面语言下拉框", text="简体中文", icon="chevron_down", container="settings_form",
                  aliases=["界面语言", "语言", "language", "简体中文"], language="en")

    def draw_toggle(x: int, y: int, w: int, h: int, on: bool) -> None:
        track = "#4F46E5" if on else "#2B3B56"
        d.rounded_rectangle([x, y, x + w, y + h], radius=h // 2, fill=track)
        kd = h - 6
        kx = x + w - 3 - kd if on else x + 3
        d.ellipse([kx, y + 3, kx + kd, y + 3 + kd], fill="#FFFFFF")

    # 自动检查更新（开）
    text_left(d, 330, 392, "自动检查更新", style="bold", size=15, fill=ink)
    text_left(d, 330, 416, "启动时在后台检查新版本", style="regular", size=12, fill=muted)
    sw1 = (886, 396, 54, 30)
    draw_toggle(*sw1, True)
    sc.add_target("auto_update_toggle", "toggle", sw1,
                  "点击「自动检查更新」右侧的开关（当前为开启状态），关闭自动更新", "自动检查更新开关",
                  container="settings_form", aliases=["自动更新", "自动检查更新", "auto update", "switch"],
                  language="zh")

    # 发送使用统计（关）
    text_left(d, 330, 458, "发送使用统计", style="bold", size=15, fill=ink)
    text_left(d, 330, 482, "帮助改进产品体验（不包含音频与截图）", style="regular", size=12, fill=muted)
    sw2 = (886, 462, 54, 30)
    draw_toggle(*sw2, False)
    sc.add_target("telemetry_toggle", "toggle", sw2,
                  "点击「发送使用统计」右侧的开关（当前为关闭状态），开启匿名使用统计", "发送使用统计开关",
                  container="settings_form", aliases=["使用统计", "匿名统计", "usage stats", "analytics"],
                  language="zh")

    d.line([(330, 512), (954, 512)], fill="#1D2C43", width=1)

    # 更新日志链接
    ll = "查看更新日志"
    lw = int(tw(ll, "bold", 13))
    text_left(d, 330, 540, ll, style="bold", size=13, fill=accent)
    d.line([(330, 551), (330 + lw, 551)], fill=accent, width=1)
    sc.add_target("changelog_link", "text_link", (330, 524, lw + 16, 32),
                  "点击面板左下角的「查看更新日志」链接，了解 v2.0 的更新内容", ll, text=ll,
                  container="settings_actions", aliases=[ll, "更新日志", "changelog", "release notes"],
                  language="zh")

    # 退出与保存按钮
    for key, label, bx0, fill, fg, outline, instruction, aliases in [
        ("logout_button", "退出登录", 640, "#1B2A44", "#E7EDF7", "#31466A",
         "点击「退出登录」按钮，退出当前账户", ["退出登录", "退出", "logout", "sign out"]),
        ("save_button", "保存更改", 800, accent_strong, "#FFFFFF", None,
         "点击「保存更改」按钮，保存并应用当前设置", ["保存", "保存更改", "save", "apply"]),
    ]:
        d.rounded_rectangle([bx0, 532, bx0 + 154, 576], radius=11, fill=fill, outline=outline, width=1)
        text_center(d, bx0 + 77, 554, label, style="bold" if key == "save_button" else "regular", size=14,
                    fill=fg)
        sc.add_target(key, "button", (bx0, 532, 154, 44), instruction, label, text=label,
                      container="settings_actions", aliases=aliases, language="zh")
    return sc


# ===========================================================================
# 场景 5：浅色登录页
# ===========================================================================
def scene_light_web_login(rng: random.Random) -> Scene:
    ink = "#1E293B"
    muted = "#64748B"
    accent = "#4F46E5"
    bg = vgradient((W, H), "#DCE9FF", "#F3E6FF")
    add_glow(bg, [((650, -150, 1180, 330), (255, 255, 255, 130)),
                  ((-180, 360, 280, 840), (255, 255, 255, 100)),
                  ((760, 420, 1140, 820), (196, 181, 253, 90))], blur=46)
    sc = Scene(rng, "light_web_login", "落子 · 登录", "web_login", "light",
               "浅色登录页：居中登录卡片、两个输入框、眼睛图标、记住我复选框、忘记密码/立即注册链接、登录按钮、三个第三方图标按钮", bg)
    d = sc.draw

    # 页面角落品牌（装饰，不标注）
    d.rounded_rectangle([40, 32, 72, 64], radius=9, fill=accent)
    text_center(d, 56, 48, "落", style="bold", size=18, fill="#FFFFFF")
    text_left(d, 82, 48, "落子 Luozi", style="bold", size=18, fill="#312E81")

    # 登录卡片
    cx0, cy0, cx1, cy1 = 288, 30, 736, 606
    soft_shadow(sc.image, (cx0, cy0, cx1, cy1), 24, offset=(0, 16), blur=28, alpha=52)
    sc.reset_draw()
    d = sc.draw
    d.rounded_rectangle([cx0, cy0, cx1, cy1], radius=24, fill="#FFFFFF", outline="#E8EDF8", width=1)

    # Logo + 标题
    d.rounded_rectangle([490, 58, 534, 102], radius=13, fill=accent)
    text_center(d, 512, 80, "落", style="bold", size=23, fill="#FFFFFF")
    text_center(d, 512, 132, "欢迎回来", style="bold", size=25, fill=ink)
    text_center(d, 512, 162, "登录落子，继续你的桌面任务", style="regular", size=14, fill=muted)

    # 账号输入框
    acc = (332, 190, 314, 46)
    d.rounded_rectangle([acc[0], acc[1], acc[0] + acc[2], acc[1] + acc[3]], radius=12, fill="#F8FAFC",
                        outline="#DCE3EF", width=1)
    draw_icon(d, "user", (acc[0] + 14, acc[1] + 13, acc[0] + 34, acc[1] + 33), "#94A3B8", bg="#F8FAFC", stroke=2)
    text_left(d, acc[0] + 42, acc[1] + 23, "手机号或邮箱", style="regular", size=14, fill="#94A3B8")
    sc.add_target("account_input", "input", acc,
                  "在登录表单的「手机号或邮箱」输入框中输入账号", "手机号或邮箱输入框", text="手机号或邮箱",
                  icon="user", container="login_form", aliases=["账号", "手机号", "邮箱", "account", "email"],
                  language="zh")

    # 密码输入框 + 眼睛图标按钮（并排，不重叠）
    pwd = (332, 246, 314, 46)
    d.rounded_rectangle([pwd[0], pwd[1], pwd[0] + pwd[2], pwd[1] + pwd[3]], radius=12, fill="#F8FAFC",
                        outline="#DCE3EF", width=1)
    draw_icon(d, "lock", (pwd[0] + 14, pwd[1] + 13, pwd[0] + 34, pwd[1] + 33), "#94A3B8", bg="#F8FAFC", stroke=2)
    text_left(d, pwd[0] + 42, pwd[1] + 23, "请输入密码", style="regular", size=14, fill="#94A3B8")
    sc.add_target("password_input", "input", pwd,
                  "点击登录表单中的「请输入密码」输入框，输入登录密码", "密码输入框", text="请输入密码",
                  icon="lock", container="login_form", aliases=["密码", "密码框", "password"], language="zh")

    eye = (654, 248, 40, 42)
    d.rounded_rectangle([eye[0], eye[1], eye[0] + eye[2], eye[1] + eye[3]], radius=11, fill="#F1F5F9",
                        outline="#E2E8F0", width=1)
    draw_icon(d, "eye", (eye[0] + 9, eye[1] + 11, eye[0] + 31, eye[1] + 31), "#64748B", bg="#F1F5F9", stroke=2)
    sc.add_target("password_eye", "icon_only", eye,
                  "点击密码框右侧的眼睛图标，显示或隐藏密码", "显示密码（眼睛图标）", icon="eye",
                  container="login_form", aliases=["眼睛", "显示密码", "eye", "show password"], language="zh")

    # 记住我 + 忘记密码
    cb = (332, 306, 92, 28)
    d.rounded_rectangle([332, 311, 350, 329], radius=5, fill=accent)
    draw_icon(d, "check", (336, 315, 346, 325), "#FFFFFF", bg=accent, stroke=2)
    text_left(d, 358, 320, "记住我", style="regular", size=14, fill=ink)
    sc.add_target("remember_checkbox", "checkbox", cb,
                  "点击「记住我」复选框（当前已勾选），取消或保持记住登录状态", "记住我复选框", text="记住我",
                  icon="check", container="login_form", aliases=["记住我", "remember me", "checkbox"],
                  language="zh")

    fl = "忘记密码？"
    flw = int(tw(fl, "bold", 13))
    flx = 694 - flw
    text_left(d, flx, 320, fl, style="bold", size=13, fill=accent)
    sc.add_target("forgot_link", "text_link", (flx - 8, 304, flw + 16, 32),
                  "点击登录表单右侧的「忘记密码？」链接，找回账号密码", fl, text=fl,
                  container="login_form", aliases=[fl, "忘记密码", "forgot password", "reset password"],
                  language="zh")

    # 登录按钮
    btn = (332, 354, 362, 48)
    d.rounded_rectangle([btn[0], btn[1], btn[0] + btn[2], btn[1] + btn[3]], radius=13, fill=accent)
    text_center(d, btn[0] + btn[2] / 2, btn[1] + btn[3] / 2, "登 录", style="bold", size=17, fill="#FFFFFF")
    sc.add_target("login_button", "button", btn,
                  "点击登录卡片中的「登录」按钮提交账号信息", "登录", text="登录",
                  container="login_form", aliases=["登录", "登陆", "sign in", "log in"], language="zh")

    # 分割线
    d.line([(332, 434), (456, 434)], fill="#E5EAF3", width=1)
    d.line([(568, 434), (694, 434)], fill="#E5EAF3", width=1)
    text_center(d, 512, 434, "其他登录方式", style="regular", size=12, fill="#94A3B8")

    # 第三方登录图标按钮
    socials = [
        ("social_chat", "message", "#16A34A", "聊天账号登录（聊天图标）",
         "点击「聊天气泡」图标，使用聊天账号快捷登录", ["聊天", "微信", "chat", "message", "wechat"]),
        ("social_globe", "globe", "#2563EB", "企业账号登录（地球图标）",
         "点击地球图标，使用企业账号或 SSO 登录", ["企业", "地球", "SSO", "globe", "enterprise"]),
        ("social_mail", "mail", "#DC2626", "邮箱验证码登录（信封图标）",
         "点击信封图标，使用邮箱验证码登录", ["邮箱", "邮件", "信封", "mail", "email"]),
    ]
    for i, (key, icon_name, icol, target, instruction, aliases) in enumerate(socials):
        x0 = 420 + i * 70
        y0 = 458
        d.ellipse([x0, y0, x0 + 46, y0 + 46], fill="#F8FAFC", outline="#E2E8F0", width=1)
        draw_icon(d, icon_name, (x0 + 12, y0 + 12, x0 + 34, y0 + 34), icol, bg="#F8FAFC", stroke=2)
        sc.add_target(key, "icon_only", (x0, y0, 46, 46), instruction, target, icon=icon_name,
                      container="login_form", aliases=aliases, language="zh")

    # 底部注册链接
    lead = "还没有账号？"
    reg = "立即注册"
    lw1 = tw(lead, "regular", 13)
    lw2 = tw(reg, "bold", 13)
    total = lw1 + 4 + lw2
    start = 512 - total / 2
    text_left(d, start, 545, lead, style="regular", size=13, fill=muted)
    rx = start + lw1 + 4
    text_left(d, rx, 545, reg, style="bold", size=13, fill=accent)
    d.line([(rx, 554), (rx + lw2, 554)], fill=accent, width=1)
    sc.add_target("register_link", "text_link", (rx - 8, 529, int(lw2) + 16, 32),
                  "点击卡片底部的「立即注册」链接，创建新的落子账号", reg, text=reg,
                  container="login_form", aliases=[reg, "注册", "sign up", "register"], language="zh")

    text_center(d, 512, 582, "登录即表示同意《用户协议》与《隐私政策》", style="regular", size=11, fill="#A0AEC0")
    return sc


# ===========================================================================
# 场景 6：深色定价页 + 升级确认弹窗（只标注前景弹窗控件）
# ===========================================================================
def scene_dark_web_modal(rng: random.Random) -> Scene:
    ink = "#E8EEF9"
    muted = "#93A4BC"
    accent = "#38BDF8"
    bg = vgradient((W, H), "#0C1424", "#111C32")
    sc = Scene(rng, "dark_web_modal", "云盘 Pro · 升级确认弹窗", "web_modal", "dark",
               "深色云盘定价页 + 居中升级确认弹窗；背景页面被遮罩压暗且不标注，仅标注弹窗内的关闭图标、套餐详情链接与两个按钮", bg)
    d = sc.draw

    # ---- 背景页面（之后整体压暗，不标注）----
    d.rectangle([0, 0, W, 68], fill="#0D1729")
    d.rounded_rectangle([48, 22, 76, 50], radius=8, fill="#0EA5E9")
    draw_icon(d, "cloud", (53, 27, 71, 45), "#06121F", bg="#0EA5E9", stroke=2)
    text_left(d, 86, 36, "云盘 CloudDrive", style="bold", size=17, fill=ink)
    for i, label in enumerate(["产品", "价格", "帮助"]):
        text_left(d, 300 + i * 76, 36, label, style="regular", size=13, fill="#A9B8CF")
    d.rounded_rectangle([900, 22, 976, 50], radius=9, fill="#1A2B46", outline="#314766", width=1)
    text_center(d, 938, 36, "登录", style="bold", size=12, fill=ink)

    text_center(d, 512, 128, "云盘 Pro，为团队而生", style="bold", size=34, fill=ink)
    text_center(d, 512, 170, "安全、快速、可扩展的团队文件协作空间", style="regular", size=15, fill=muted)

    plans = [
        ("基础版", "¥0", "/ 月", ["20 GB 存储空间", "单设备同步", "基础分享链接"], False),
        ("Pro", "¥30", "/ 月", ["2 TB 加密存储空间", "跨设备实时同步", "版本历史 90 天"], True),
        ("团队版", "¥68", "/ 人 / 月", ["无限存储空间", "团队权限与审计日志", "专属客户成功经理"], False),
    ]
    for i, (name, price, unit, feats, hot) in enumerate(plans):
        x0 = 112 + i * 272
        y0 = 220
        d.rounded_rectangle([x0, y0, x0 + 248, y0 + 360], radius=16, fill="#131F33",
                            outline="#38BDF8" if hot else "#24344D", width=2 if hot else 1)
        text_left(d, x0 + 24, y0 + 36, name, style="bold", size=16, fill="#C8D5E8")
        text_left(d, x0 + 24, y0 + 82, price, style="bold", size=30, fill=ink)
        text_left(d, x0 + 24 + tw(price, "bold", 30) + 8, y0 + 92, unit, style="regular", size=12, fill=muted)
        for j, feat in enumerate(feats):
            draw_icon(d, "check", (x0 + 24, y0 + 136 + j * 34, x0 + 40, y0 + 152 + j * 34),
                      "#34D399", bg="#131F33", stroke=2)
            text_left(d, x0 + 48, y0 + 144 + j * 34, feat, style="regular", size=13, fill="#B6C5D9")
        d.rounded_rectangle([x0 + 24, y0 + 290, x0 + 224, y0 + 334], radius=10,
                            fill="#0EA5E9" if hot else "#1B2C46")
        text_center(d, x0 + 124, y0 + 312, "立即升级" if hot else "了解更多", style="bold", size=13,
                    fill="#06121F" if hot else "#C8D5E8")

    # 压暗遮罩
    dim = Image.new("RGBA", (W, H), (4, 8, 18, 178))
    base = sc.image.convert("RGBA")
    base.alpha_composite(dim)
    sc.image = base.convert("RGB")
    sc.reset_draw()
    d = sc.draw

    # ---- 弹窗 ----
    mx0, my0, mx1, my1 = 270, 120, 754, 520
    soft_shadow(sc.image, (mx0, my0, mx1, my1), 20, offset=(0, 16), blur=30, alpha=150)
    sc.reset_draw()
    d = sc.draw
    d.rounded_rectangle([mx0, my0, mx1, my1], radius=20, fill="#182338", outline="#334766", width=1)

    # 顶部图标
    d.ellipse([486, 148, 538, 200], fill="#1C3A57")
    draw_icon(d, "cloud", (496, 158, 528, 190), accent, bg="#1C3A57", stroke=2)

    # 关闭图标按钮
    close_box = (704, 140, 36, 36)
    d.rounded_rectangle([close_box[0], close_box[1], close_box[0] + close_box[2], close_box[1] + close_box[3]],
                        radius=10, fill="#22314C")
    draw_icon(d, "close", (close_box[0] + 9, close_box[1] + 9, close_box[0] + 27, close_box[1] + 27),
              "#C3CFE2", bg="#22314C", stroke=2)
    sc.add_target("modal_close", "icon_only", close_box,
                  "点击弹窗右上角的 × 图标，关闭升级确认弹窗", "关闭弹窗（× 图标）", icon="close",
                  container="modal", aliases=["关闭", "叉号", "close", "dismiss"], language="zh")

    text_center(d, 512, 230, "确认升级到 Pro 方案？", style="bold", size=24, fill=ink)
    text_center(d, 512, 270, "升级后立即生效，首月 ¥18，之后 ¥30/月。", style="regular", size=14, fill="#AABBD2")
    text_center(d, 512, 296, "你可以随时在设置中取消订阅，未使用天数将按比例退款。", style="regular", size=14,
                fill="#AABBD2")

    feats = ["2 TB 加密存储空间", "跨设备实时同步与版本历史"]
    for i, feat in enumerate(feats):
        fy = 334 + i * 32
        draw_icon(d, "check", (400, fy - 9, 418, fy + 9), "#34D399", bg="#182338", stroke=2)
        text_left(d, 426, fy, feat, style="regular", size=14, fill="#D5DFEE")

    # 套餐详情链接
    ll = "查看套餐详情"
    lw = int(tw(ll, "bold", 13))
    lx = 512 - lw / 2
    ly = 404
    text_left(d, lx, ly, ll, style="bold", size=13, fill="#7DD3FC")
    d.line([(lx, ly + 9), (lx + lw, ly + 9)], fill="#7DD3FC", width=1)
    sc.add_target("plan_details_link", "text_link", (lx - 10, ly - 15, lw + 20, 30),
                  "点击弹窗中的「查看套餐详情」链接，查看各档套餐的完整权益对比", ll, text=ll,
                  container="modal", aliases=[ll, "套餐详情", "plan details", "pricing"], language="zh")

    # 弹窗按钮
    for key, label, bx0, fill, fg, outline, instruction, aliases in [
        ("modal_cancel", "暂不升级", 302, "#22314C", "#E8EEF9", "#3B4E70",
         "点击「暂不升级」按钮，关闭弹窗并留在当前方案", ["暂不升级", "取消", "稍后", "cancel", "not now"]),
        ("modal_confirm", "确认升级", 532, "#0EA5E9", "#06121F", None,
         "点击「确认升级」按钮，确认升级到 Pro 方案", ["确认升级", "升级", "确认", "confirm", "upgrade"]),
    ]:
        d.rounded_rectangle([bx0, 440, bx0 + 190, 486], radius=12, fill=fill, outline=outline, width=1)
        text_center(d, bx0 + 95, 463, label, style="bold" if key == "modal_confirm" else "regular",
                    size=15, fill=fg)
        sc.add_target(key, "button", (bx0, 440, 190, 46), instruction, label, text=label,
                      container="modal", aliases=aliases, language="zh")
    return sc


SCENE_BUILDERS = [
    scene_light_web_article,
    scene_dark_web_console,
    scene_light_desktop_files,
    scene_dark_web_settings,
    scene_light_web_login,
    scene_dark_web_modal,
]


# ---------------------------------------------------------------------------
# 校验、构建、README
# ---------------------------------------------------------------------------
def _overlap(a: Sequence[int], b: Sequence[int]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return min(ax + aw, bx + bw) - max(ax, bx) > 0 and min(ay + ah, by + bh) - max(ay, by) > 0


def validate_benchmark(targets: Sequence[dict[str, Any]], images: Sequence[dict[str, Any]]) -> dict[str, Any]:
    errors: list[str] = []
    ids: set[str] = set()
    seen_instructions: dict[str, str] = {}
    image_ids = {im["id"] for im in images}
    per_image: dict[str, list[dict[str, Any]]] = {}
    for t in targets:
        tid = t["id"]
        if tid in ids:
            errors.append(f"duplicate target id: {tid}")
        ids.add(tid)
        if t["image_id"] not in image_ids:
            errors.append(f"{tid}: unknown image_id {t['image_id']}")
        if t["instruction"] in seen_instructions:
            errors.append(f"duplicate instruction: {t['instruction']!r} ({tid} vs {seen_instructions[t['instruction']]})")
        seen_instructions[t["instruction"]] = tid
        x, y, w, h = t["bbox"]
        if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > W or y + h > H:
            errors.append(f"{tid}: invalid bbox {t['bbox']}")
        if t["bbox_xyxy"] != [x, y, x + w, y + h]:
            errors.append(f"{tid}: bbox_xyxy mismatch")
        expected_center = [round(x + w / 2.0, 2), round(y + h / 2.0, 2)]
        if t["center"] != expected_center:
            errors.append(f"{tid}: center mismatch {t['center']} != {expected_center}")
        if t["kind"] not in KINDS:
            errors.append(f"{tid}: bad kind {t['kind']}")
        if t["kind"] == "icon_only" and (t["has_text"] or t["text"] is not None or not t["icon"]):
            errors.append(f"{tid}: icon_only contract violated")
        if t["has_text"] and not t["text"]:
            errors.append(f"{tid}: has_text without text")
        per_image.setdefault(t["image_id"], []).append(t)

    for img_id, ts in per_image.items():
        for i in range(len(ts)):
            for j in range(i + 1, len(ts)):
                if _overlap(ts[i]["bbox"], ts[j]["bbox"]):
                    errors.append(f"overlap in {img_id}: {ts[i]['id']} vs {ts[j]['id']}")

    for im in images:
        n = len(per_image.get(im["id"], []))
        if n == 0:
            errors.append(f"image {im['id']} has no targets")
        if im["target_count"] != n:
            errors.append(f"image {im['id']} target_count mismatch {im['target_count']} != {n}")

    icon_only = [t for t in targets if t["kind"] == "icon_only"]
    if len(images) < 4:
        errors.append(f"need >= 4 images, got {len(images)}")
    if len(targets) < 30:
        errors.append(f"need >= 30 targets, got {len(targets)}")
    if len(icon_only) < 8:
        errors.append(f"need >= 8 icon_only targets, got {len(icon_only)}")
    themes = {im["theme"] for im in images}
    if not {"light", "dark"} <= themes:
        errors.append(f"need both light and dark themes, got {sorted(themes)}")
    kinds_present = {t["kind"] for t in targets}
    for required in ("button", "text_link", "icon_label", "input", "icon_only"):
        if required not in kinds_present:
            errors.append(f"missing required kind: {required}")

    if errors:
        raise ValueError("benchmark validation failed:\n  - " + "\n  - ".join(errors))

    kind_counts: dict[str, int] = {}
    for t in targets:
        kind_counts[t["kind"]] = kind_counts.get(t["kind"], 0) + 1
    return {
        "images": len(images),
        "targets": len(targets),
        "icon_only": len(icon_only),
        "has_text_false": sum(1 for t in targets if not t["has_text"]),
        "has_text_true": sum(1 for t in targets if t["has_text"]),
        "kinds": dict(sorted(kind_counts.items())),
        "themes": {th: sum(1 for im in images if im["theme"] == th) for th in sorted(themes)},
        "targets_per_image": {im["id"]: im["target_count"] for im in images},
        "icon_only_per_image": {
            im["id"]: sum(1 for t in per_image.get(im["id"], []) if t["kind"] == "icon_only") for im in images
        },
        "styles": [im["style"] for im in images],
    }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_benchmark(out_dir: str | Path = DEFAULT_OUT, seed: int = DEFAULT_SEED,
                    *, write_readme: bool = True) -> dict[str, Any]:
    """生成全部图片与 ground_truth.json，返回 ground truth 字典。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    scenes: list[Scene] = [builder(rng) for builder in SCENE_BUILDERS]

    targets: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []
    for sc in scenes:
        targets.extend(sc.targets)
        img_path = out / f"{sc.image_id}.png"
        sc.image.save(img_path, format="PNG")
        images.append({
            "id": sc.image_id,
            "file": f"{sc.image_id}.png",
            "title": sc.title,
            "style": sc.style,
            "theme": sc.theme,
            "description": sc.description,
            "width": W,
            "height": H,
            "sha256": _sha256_bytes(img_path.read_bytes()),
            "target_count": len(sc.targets),
        })

    stats = validate_benchmark(targets, images)
    gt: dict[str, Any] = {
        "schema_version": DATASET_VERSION,
        "name": DATASET_NAME,
        "description": "落子 v2.0 合成离线 GUI grounding 基准：6 张 1024x640 中英混合界面（浅色/深色、网页/桌面/弹窗），目标框在绘制时同步登记。",
        "seed": seed,
        "image_size": [W, H],
        "bbox_format": "xywh",
        "coordinate_space": "pixel; origin top-left; x right, y down; canvas [0,1024] x [0,640]; bbox=[x,y,w,h], bbox_xyxy=[x0,y0,x1,y1]",
        "center_hit_radius_px_suggested": 16,
        "dataset_role": "synthetic_offline_benchmark",
        "contains_real_screenshots": False,
        "contains_pii": False,
        "deterministic": True,
        "generator": "experiments/make_synth_benchmark.py",
        "generator_version": GENERATOR_VERSION,
        "stats": stats,
        "images": images,
        "targets": targets,
    }
    gt_path = out / "ground_truth.json"
    gt_path.write_text(
        json.dumps(gt, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    if write_readme:
        (out / "README.md").write_text(render_dataset_readme(gt), encoding="utf-8", newline="\n")
    return gt


def render_dataset_readme(gt: dict[str, Any]) -> str:
    stats = gt["stats"]
    lines: list[str] = []
    lines.append("# 落子合成 GUI Grounding 基准（synth_grounding v1.0）\n")
    lines.append("> 100% 合成数据：由 Pillow 绘制，**不含任何真实截图、真实账号、密钥或音频**。用于离线、可复现地评测纯视觉 GUI grounding 的定位能力，不替代真实屏幕评测。\n")
    lines.append("## 文件\n")
    lines.append("- `*.png`：6 张 1024×640 截图（浅色 3 张 / 深色 3 张）。")
    lines.append(f"- `ground_truth.json`：seed=`{gt['seed']}`，共 {stats['targets']} 个目标，{stats['images']} 张图。")
    lines.append("- `README.md`：本说明（由生成器自动写出）。\n")
    lines.append("## 生成\n")
    lines.append("```powershell")
    lines.append("# 在 luozi/ 目录下；固定 seed 下逐字节可复现")
    lines.append("python experiments/make_synth_benchmark.py --out datasets/synth_grounding --seed %d" % gt["seed"])
    lines.append("```\n")
    lines.append("## 统计\n")
    lines.append(f"- 图片：{stats['images']} 张，全部 1024×640；主题：{stats['themes']}")
    lines.append(f"- 目标：{stats['targets']} 个；其中 `icon_only`（无文字图标）{stats['icon_only']} 个；`has_text=false` 共 {stats['has_text_false']} 个")
    lines.append(f"- 类型分布：`{json.dumps(stats['kinds'], ensure_ascii=False)}`\n")
    lines.append("| 图片 | 主题 | 风格 | 目标数 | 无文字图标 | 内容 |")
    lines.append("|---|---|---|---|---|---|")
    for im in gt["images"]:
        lines.append(
            f"| `{im['file']}` | {im['theme']} | {im['style']} | {im['target_count']} | "
            f"{stats['icon_only_per_image'][im['id']]} | {im['description']} |"
        )
    lines.append("")
    lines.append("## 坐标与标签 schema\n")
    lines.append("- 画布：1024×640 像素；原点左上；x 向右，y 向下；坐标连续值，范围为 `[0,1024] × [0,640]`。")
    lines.append("- `bbox`：`[x, y, w, h]`（左上角 + 宽高，整数）；`bbox_xyxy`：`[x0, y0, x1, y1]`；`center`：`[cx, cy]`（bbox 几何中心，保留 2 位小数）。")
    lines.append("- 目标是**可交互控件的矩形命中区**（按钮/链接/图标按钮/输入框/开关/复选框等），不是文字墨迹紧包围盒；带文字目标包含其文字，无文字图标目标是整个图标按钮区域。")
    lines.append("- 同一张图内所有目标 bbox 两两不重叠；无遮挡目标。`dark_web_modal.png` 的背景页面被遮罩压暗且**不标注**，仅标注前景弹窗的 4 个控件。")
    lines.append("- `icon_only` 目标满足 `has_text=false, text=null, icon!=null`；其余目标的 `has_text` 表示其可见表面是否含文字（输入框的占位符/值也算文字，开关为 false）。")
    lines.append("- `instruction` 为自然语言指令（中英混合；`language` 字段标注 `zh`/`en`）；`target` 为可见文字或图标语义标签；`aliases` 为同义/英文别名，方便文本匹配类基线使用。\n")
    lines.append("### ground_truth.json 顶层字段\n")
    lines.append("| 字段 | 说明 |")
    lines.append("|---|---|")
    for k, v in [
        ("schema_version", "数据集 schema 版本（1.0）"),
        ("name", "数据集名 luozi_synth_grounding"),
        ("seed", "随机种子；固定 seed 输出确定"),
        ("image_size", "[1024, 640]"),
        ("bbox_format", "默认 bbox 语义 xywh"),
        ("coordinate_space", "坐标约定说明"),
        ("center_hit_radius_px_suggested", "建议 center hit 半径 16px（可按需改）"),
        ("stats", "统计：总数、类型分布、每图目标数"),
        ("images", "每张图的 id/file/title/style/theme/description/sha256/target_count"),
        ("targets", "全部目标（见下）"),
    ]:
        lines.append(f"| `{k}` | {v} |")
    lines.append("")
    lines.append("### 单目标字段（`targets[]`）\n")
    lines.append("| 字段 | 说明 |")
    lines.append("|---|---|")
    for k, v in [
        ("id", "全局唯一，`{image_id}__{key}`"),
        ("image_id / image", "所属图片 id / 文件名"),
        ("instruction", "自然语言指令"),
        ("target", "目标的可读名称（文字目标=可见文字；图标=语义标签）"),
        ("kind", "button / text_link / icon_label / input / icon_only / tab / toggle / checkbox / dropdown"),
        ("bbox", "[x,y,w,h]"),
        ("bbox_xyxy", "[x0,y0,x1,y1]"),
        ("center", "[cx,cy] 用于 center distance"),
        ("has_text", "目标表面是否含文字（bool）"),
        ("text", "可见文字/占位符/当前值；无文字目标为 null"),
        ("icon", "图标名（search/bell/heart/…）；纯文字控件为 null"),
        ("container", "所在区域：top_nav / sidebar / modal / taskbar / …，便于分桶分析"),
        ("aliases", "同义/英文别名列表"),
        ("language", "instruction 的语言（zh/en）"),
    ]:
        lines.append(f"| `{k}` | {v} |")
    lines.append("")
    lines.append("### 示例目标\n")
    sample = next(t for t in gt["targets"] if t["kind"] == "icon_only") if any(
        t["kind"] == "icon_only" for t in gt["targets"]) else gt["targets"][0]
    lines.append("```json")
    lines.append(json.dumps(sample, ensure_ascii=False, indent=2))
    lines.append("```\n")
    lines.append("## 用法（给 gui-grounder / 策略模块）\n")
    lines.append("```python")
    lines.append("import json")
    lines.append("from pathlib import Path")
    lines.append("root = Path('luozi/datasets/synth_grounding')")
    lines.append("gt = json.loads((root / 'ground_truth.json').read_text(encoding='utf-8'))")
    lines.append("for t in gt['targets']:")
    lines.append("    img = root / t['image'];  # 1024x640")
    lines.append("    x, y, w, h = t['bbox']; cx, cy = t['center']")
    lines.append("    # 预测一个点后：hit = (x <= px <= x+w) and (y <= py <= y+h)")
    lines.append("```\n")
    lines.append("预测文件 schema 与评分命令见 `luozi/docs/EVAL_HARNESS.md` 与 `luozi/eval/score_grounding.py`：\n")
    lines.append("```powershell")
    lines.append("python eval/score_grounding.py --predictions eval/examples/mock_predictions.json --ground-truth datasets/synth_grounding/ground_truth.json")
    lines.append("python eval/score_grounding.py --predictions eval/examples/oracle_predictions.json --ground-truth datasets/synth_grounding/ground_truth.json")
    lines.append("```\n")
    lines.append("## 诚实性 / 限制\n")
    lines.append("- 合成界面风格有限、控件规整、字体/对比度可控；分数**不代表**真实 Windows 桌面或真实网页上的 grounding 准确率。真实评测需另行采集（不入本仓库）的截图集。")
    lines.append("- 基准不含语音、不含多步任务、不含滚动/遮挡/动态动画；只测“单步、单目标、点定位（可附带 bbox）”。")
    lines.append("- 目标是可点击区域（bbox），point-in-bbox 命中对按钮大小敏感；请同时报告 center hit 与 center distance，避免大目标虚高。")
    lines.append("- 无文字图标只覆盖常见几何符号（铃铛、齿轮、爱心、分享等），不是完整图标库。")
    lines.append("- 生成依赖 Pillow 与系统字体（Windows 微软雅黑），不同字体/版本下 PNG 哈希可能变化；ground truth 的 bbox 由布局决定，不依赖字体度量。")
    lines.append("- 同 seed 下本仓库提交的图片与 ground_truth.json 逐字节确定（不写生成时间）。")
    lines.append("")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成落子合成离线 GUI grounding 基准（Pillow）")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出目录（默认 luozi/datasets/synth_grounding）")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"随机种子（默认 {DEFAULT_SEED}）")
    parser.add_argument("--quiet", action="store_true", help="只输出一行结果")
    args = parser.parse_args(argv)

    gt = build_benchmark(args.out, args.seed)
    stats = gt["stats"]
    out = Path(args.out).resolve()
    if args.quiet:
        print(f"[synth_grounding] {stats['images']} images, {stats['targets']} targets "
              f"({stats['icon_only']} icon_only) -> {out}")
    else:
        print(f"[synth_grounding] generated -> {out}")
        print(f"  seed        : {gt['seed']}")
        print(f"  images      : {stats['images']}  (themes: {stats['themes']})")
        print(f"  targets     : {stats['targets']}  (icon_only: {stats['icon_only']}, "
              f"has_text=false: {stats['has_text_false']})")
        print(f"  kinds       : {json.dumps(stats['kinds'], ensure_ascii=False)}")
        print(f"  per image   : {json.dumps(stats['targets_per_image'], ensure_ascii=False)}")
        print("  files       : ground_truth.json, README.md, " + ", ".join(im["file"] for im in gt["images"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
