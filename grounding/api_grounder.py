"""Cloud fast-eye grounder using Qianwen's OpenAI-compatible Chat API.

This is the "api" mode alternative to the local Qwen3-VL HFGrounder. It sends
one screenshot + one target description to an online vision model and parses
the returned bbox. It is designed for machines where keeping a ~4GB local
model in VRAM makes the desktop feel sluggish.

Configuration (all optional):
  LUOZI_GROUNDER_API_MODEL      default qwen3-vl-plus
  LUOZI_GROUNDER_API_BASE       default https://maas.qianwenaiapi.com/compatible-mode/v1
  LUOZI_GROUNDER_API_KEY        default falls back to DASHSCOPE_API_KEY (process/user env)
  LUOZI_GROUNDER_API_TIMEOUT    default 45 seconds
  LUOZI_GROUNDER_API_MAX_WIDTH  default 1024 (resize wide frames before upload)
  LUOZI_GROUNDER_API_CONFIDENCE default 0.85 when the API model gives no explicit confidence
  LUOZI_API_GROUNDER_PROMPT     optional override prompt template with {instruction}

Latency additions (v2.0.3-dev; each is on by default and can be switched off):

  LUOZI_GROUNDER_API_KEEPALIVE   default 1. Reuse one ``requests.Session`` so
      consecutive calls ride the same pooled HTTP/1.1 keep-alive connection.
  LUOZI_GROUNDER_API_WARMUP      default 1. ``warmup()`` issues a **token-less**
      ``GET {base}/models`` to open the pooled TCP/TLS connection before the
      first real grounding call. It never raises, never sends the API key and
      never affects readiness; it is only useful (and only runs) when
      keep-alive is enabled. The probe is bounded by ``min(timeout, 5s)`` so a
      dead network cannot stall engine readiness for long.
  LUOZI_GROUNDER_API_CACHE       default 1. Short-TTL LRU cache of successful
      ``ground()`` results. Key = image content hash + instruction + screen /
      coordinate metadata (+ model / base / max_width / prompt / ROI flag).
      Only ``ok=True`` results are stored; a hit returns a fresh copy with
      ``extra["cached"]=True`` and the hit's own ``latency_ms``.
  LUOZI_GROUNDER_API_CACHE_TTL   default 8 seconds (<= 0 disables the cache).
  LUOZI_GROUNDER_API_CACHE_SIZE  default 32 entries (0 disables the cache).
  LUOZI_GROUNDER_API_ROI         default 0 (opt-in). Crop the frame to a conservative
      region derived **only from spatial words in the natural-language target**
      (left/right/top/bottom/middle/quadrant; Chinese + English) and send that
      crop to the API. Results are mapped back to full-screen physical pixels.
      If the ROI call fails (HTTP/network/parse/null target) the full frame is
      tried once as a safety fallback. Targets without spatial words use the
      full frame. ROI never receives planner coordinates: the planner still
      outputs no coordinates at all, and the grounding protocol stays purely
      visual (target text + screenshot pixels). NOTE: v2.1 product default is
      OFF after a real-gallery E2E test showed a spatial phrase describing the
      *window location* ("右侧靶场窗口里的保存按钮") could crop badly and the
      model confidently returned a sibling button. Benchmark showed ROI saves
      tokens but no latency; enable only after task-specific validation.

Coordinate contract
-------------------
``x`` / ``y`` / ``bbox`` are always full-screen physical pixels through the
same contract/parser used by the local grounder, including when an ROI crop
was used (the crop offset and the full-frame scale are applied before the
result leaves the adapter). ``extra`` carries diagnostics:
``original_frame`` (source screenshot px), ``base_frame`` (full frame after
the max-width downscale), ``resized_frame`` / ``upload_frame`` (the image
actually sent to the API; equals the crop when ROI was applied),
``frame_scale`` (full-screen px per base/upload px), ``roi`` and ``attempts``.

No API key is ever logged or echoed in errors; upstream error bodies are
redacted before they reach ``error`` / ``extra``.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import math
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Any, Callable

from .base import COORD_SCREEN_PX, BaseGrounder, GroundingRequest, GroundingResult, clip_to_screen, to_pil_rgb
from .hf_grounder import parse_grounding_output

DEFAULT_API_BASE = "https://maas.qianwenaiapi.com/compatible-mode/v1"
DEFAULT_API_MODEL = "qwen3-vl-plus"
DEFAULT_CACHE_TTL_S = 8.0
DEFAULT_CACHE_SIZE = 32

API_PROMPT = (
    "You are a GUI grounding assistant. Locate the single UI element in the screenshot "
    "that exactly matches the target description and return its bounding box. "
    "Match the actual icon/logo/text/label, not merely a nearby or similar-looking control. "
    "For application icons/shortcuts, the specific app identity must match; NEVER substitute a "
    "different app (for example, do NOT choose WPS, Word, Explorer or another shortcut when the "
    "target is WeChat/微信). If the exact target is not clearly visible, do not guess: reply "
    '{"bbox_2d": null}. '
    'Reply with ONLY the JSON object {"bbox_2d": [x1, y1, x2, y2]} where x1, y1, x2, y2 '
    "are integers normalized to 0-1000 (0 = left/top edge, 1000 = right/bottom edge). "
    'No markdown, no explanation, no label. If the target is not visible, reply exactly '
    '{"bbox_2d": null}. Target: {instruction}'
)

# ---------------------------------------------------------------------------
# Conservative ROI derivation (pure text heuristics; no coordinates involved)
# ---------------------------------------------------------------------------
#: How far a directional ROI reaches past the screen midpoint. "left" therefore
#: covers 0..65% of the width (the left half plus a 15% safety margin), etc.
ROI_DIRECTION_MARGIN = 0.15
#: Horizontal/vertical centre strip: 15%..85% (70% of the axis).
ROI_CENTER_MARGIN = 0.15
#: Never crop below ~half of the whole frame. Quadrant ROIs are widened from
#: 65%x65% to ~70.7%x70.7% (anchored at their corner) to satisfy this floor.
ROI_MIN_AREA = 0.5
#: English/Chinese action phrases that must NOT be read as a screen position.
_ACTION_MASK_PATTERNS: tuple[re.Pattern[str], ...] = (
    # 右键点击 / 右键菜单 / 鼠标右键按下 ... (bare 右键按钮 is left alone)
    re.compile(r"(?:鼠标)?(?:左|右)键(?:点击|单击|双击|菜单|按下|松开|操作)"),
    re.compile(r"(?:鼠标)?(?:左|右)击"),
    re.compile(r"(?:点击|单击|双击|按下|长按|使用|按)(?:鼠标)?(?:左|右)键"),
    # right-click / left click / right mouse button / left mouse
    re.compile(
        r"\b(?:left|right)[\s-]*(?:click(?:ing|ed|s)?|mouse(?:[\s-]*(?:button|click))?)\b",
        re.IGNORECASE,
    ),
)

#: Explicit vertical-centring phrases. "中间/center" alone narrows only the
#: horizontal axis (see derive_roi) so "导航栏中间的那个" stays covered.
_Y_CENTER_SPECIAL = re.compile(
    r"垂直居中|纵向居中|竖直居中|上下居中|垂直方向居中|垂直中心|纵向中心|竖直中心|纵向中间|垂直中间"
    r"|\bvertical(?:ly)?[\s-]+(?:center(?:ed|ing)?|centre(?:d|ing)?|middle)\b"
    r"|\bcent(?:er|re)(?:ed)?[\s-]+vertically\b"
    r"|\bmiddle[\s-]+vertically\b"
    r"|\bmid[\s-]?height\b",
    re.IGNORECASE,
)

#: "中心" is a very common UI compound noun ("用户中心", "个人中心", "控制中心",
#: "数据中心", ...). Only treat it as a position when it is not part of such a
#: compound: at the start of the phrase, or preceded by a spatial/verb cue.
_CENTER_ZH_SPATIAL_PREFIXES = tuple(
    sorted(
        {
            "屏幕", "页面", "窗口", "画面", "界面", "整个", "全屏", "正", "最",
            "点击", "单击", "双击", "点", "按", "找到", "选择", "定位", "寻找",
            "看到", "选中", "在", "于", "到", "位于", "处于", "靠近", "接近",
            "靠", "往", "向", "屏幕的", "页面的", "窗口的", "画面的", "界面的",
            "整个屏幕的", "整个页面的",
        },
        key=len,
        reverse=True,
    )
)
#: English compound nouns ("user center", "control center", "help center", ...)
#: whose "center" is a place/brand, not a screen position.
_EN_CENTER_COMPOUND_RE = re.compile(
    r"\b(?:user|control|help|message|notification|account|media|data|service|services"
    r"|settings|support|call|business|shopping|community|resource|learning|training"
    r"|health|fitness|career|member|partner|developer|innovation|recreation|convention"
    r"|distribution|financial|information|technology|document|studio|design|security"
    r"|privacy|admin|administration|management|operations|command|contact|knowledge"
    r"|customer|client|order|payment|billing|logistics|storage|network|research|test"
    r"|exam|event|activity|game|games|music|video|photo|image|file|download|update"
    r"|app|application|system|device|devices|search|exhibition|conference|trade|arts"
    r"|sports|wellness|senior|child|children|student|students|volunteer|visitor"
    r"|world|global|regional|local|national|international|personal|medical|finance"
    r"|recreation)[\s-]+cent(?:er|re)s?\b",
    re.IGNORECASE,
)
#: Chinese words that contain 中间/中央 but are not screen positions.
_ZH_CENTER_COMPOUND_NONSPATIAL_RE = re.compile(
    r"中间件|中间层|中间结果|中间值|中间变量|中间状态|中间人|中央处理器|中央空调|中央厨房|中央集权"
)

_QUADRANT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "top_left",
        re.compile(
            r"左上"
            r"|\b(?:top|upper)[\s-]*(?:left|left[\s-]?most|left[\s-]?hand)\b"
            r"|\b(?:left|left[\s-]?most|left[\s-]?hand)[\s-]*(?:top|upper)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "top_right",
        re.compile(
            r"右上"
            r"|\b(?:top|upper)[\s-]*(?:right|right[\s-]?most|right[\s-]?hand)\b"
            r"|\b(?:right|right[\s-]?most|right[\s-]?hand)[\s-]*(?:top|upper)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bottom_left",
        re.compile(
            r"左下"
            r"|\b(?:bottom|lower)[\s-]*(?:left|left[\s-]?most|left[\s-]?hand)\b"
            r"|\b(?:left|left[\s-]?most|left[\s-]?hand)[\s-]*(?:bottom|lower)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bottom_right",
        re.compile(
            r"右下"
            r"|\b(?:bottom|lower)[\s-]*(?:right|right[\s-]?most|right[\s-]?hand)\b"
            r"|\b(?:right|right[\s-]?most|right[\s-]?hand)[\s-]*(?:bottom|lower)\b",
            re.IGNORECASE,
        ),
    ),
)

_X_LEFT_RE = re.compile(r"左|\bleft(?:most|[-\s]?hand|[-\s]?side|[-\s]?half)?\b", re.IGNORECASE)
_X_RIGHT_RE = re.compile(r"右|\bright(?:most|[-\s]?hand|[-\s]?side|[-\s]?half)?\b", re.IGNORECASE)
_X_CENTER_RE = re.compile(
    r"中间|中央|正中|居中|中心|中部|中段|中列|中栏"
    r"|\b(?:middle|center(?:ed|ing)?|centre(?:d|ing)?|central|midpoint|mid[-\s]?screen"
    r"|horizontal(?:ly)?[-\s]?cent(?:er|re)(?:ed)?)\b",
    re.IGNORECASE,
)
_Y_TOP_RE = re.compile(
    r"顶部|顶端|顶栏|顶边|上方|上面|上边|上部|上侧|上半|上排|上行|上端|最上|靠上|偏上"
    r"|\b(?:top|upper|topmost|uppermost)\b",
    re.IGNORECASE,
)
_Y_BOTTOM_RE = re.compile(
    r"底部|底端|底栏|底边|底下|下方|下面|下边|下部|下侧|下半|下排|下行|下端|最下|靠下|偏下"
    r"|\b(?:bottom|lower|bottommost|lowermost)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RoiSpec:
    """Normalized ``(x0, y0, x1, y1)`` ROI derived from a target description."""

    rect: tuple[float, float, float, float]
    x: str | None = None
    y: str | None = None
    quadrant: str | None = None
    hits: tuple[str, ...] = ()


def _expand_interval(lo: float, hi: float, factor: float) -> tuple[float, float]:
    """Scale one normalized interval by ``factor``, keeping 0/1 anchors fixed."""
    if lo <= 1e-9:
        return 0.0, min(1.0, hi * factor)
    if hi >= 1.0 - 1e-9:
        return max(0.0, 1.0 - (1.0 - lo) * factor), 1.0
    center = (lo + hi) / 2.0
    half = (hi - lo) * factor / 2.0
    return max(0.0, center - half), min(1.0, center + half)


def _ensure_min_area(
    x0: float, x1: float, y0: float, y1: float, min_area: float = ROI_MIN_AREA
) -> tuple[float, float, float, float]:
    """Grow a normalized rect (keeping its anchor side) until area >= min_area."""
    x0, x1 = min(max(float(x0), 0.0), 1.0), min(max(float(x1), 0.0), 1.0)
    y0, y1 = min(max(float(y0), 0.0), 1.0), min(max(float(y1), 0.0), 1.0)
    area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    if area >= min_area:
        return x0, x1, y0, y1
    if area <= 1e-12:
        return 0.0, 1.0, 0.0, 1.0
    for _ in range(8):
        factor = math.sqrt(min_area / area) * 1.0005
        x0, x1 = _expand_interval(x0, x1, factor)
        y0, y1 = _expand_interval(y0, y1, factor)
        area = (x1 - x0) * (y1 - y0)
        if area >= min_area:
            break
    if area < min_area:
        # One axis is already full (or clamped): stretch the other one.
        if (x1 - x0) < 1.0 - 1e-9 and (y1 - y0) > 1e-9:
            need = min(1.0, min_area / (y1 - y0))
            if x1 >= 1.0 - 1e-9:
                x0 = max(0.0, 1.0 - need)
            elif x0 <= 1e-9:
                x1 = min(1.0, need)
            else:
                pad = max(0.0, need - (x1 - x0)) / 2.0
                x0, x1 = max(0.0, x0 - pad), min(1.0, x1 + pad)
            area = (x1 - x0) * (y1 - y0)
        if area < min_area and (y1 - y0) < 1.0 - 1e-9:
            need = min(1.0, min_area / max(1e-9, x1 - x0))
            if y1 >= 1.0 - 1e-9:
                y0 = max(0.0, 1.0 - need)
            elif y0 <= 1e-9:
                y1 = min(1.0, need)
            else:
                pad = max(0.0, need - (y1 - y0)) / 2.0
                y0, y1 = max(0.0, y0 - pad), min(1.0, y1 + pad)
    return (
        min(max(x0, 0.0), 1.0),
        min(max(x1, 0.0), 1.0),
        min(max(y0, 0.0), 1.0),
        min(max(y1, 0.0), 1.0),
    )


def derive_roi(instruction: str) -> RoiSpec | None:
    """Derive a conservative normalized ROI from spatial words in ``instruction``.

    Returns ``None`` when the target has no unambiguous spatial cue (the caller
    then uses the full frame). Recognised cues:

    * Chinese: 左/右/上/下 in directional compounds (左侧/右边/顶部/下方/...),
      中间/中央/居中/中心 (horizontal centre strip, full height),
      垂直居中/上下居中 (vertical centre strip), and 左上/右上/左下/右下
      quadrants.
    * English: left/right/top/bottom/upper/lower/middle/center/central,
      ``top-left`` / ``bottom right`` / ``upper-left`` etc., and explicit
      vertical-centring phrases.

    Safety rules: each axis of the returned ROI is at least half of the frame
    and the ROI area is at least ``ROI_MIN_AREA`` (~50%). Contradictory cues
    (e.g. both left and right, or two different quadrants) are treated as
    ambiguous and yield ``None`` rather than guessing. Click-action phrases
    such as "right-click" / "右键菜单" are not positions, and compound nouns
    such as "用户中心" / "user center" are not treated as "center".
    """
    if not isinstance(instruction, str) or not instruction.strip():
        return None
    text = instruction
    for pattern in _ACTION_MASK_PATTERNS:
        text = pattern.sub(" ", text)

    y_center_special = bool(_Y_CENTER_SPECIAL.search(text))
    if y_center_special:
        text = _Y_CENTER_SPECIAL.sub(" ", text)
    text = _mask_nonspatial_centers(text)

    # -- quadrant cues -----------------------------------------------------
    quadrant_hits: list[tuple[str, int, int]] = []
    for name, pattern in _QUADRANT_PATTERNS:
        for match in pattern.finditer(text):
            quadrant_hits.append((name, match.start(), match.end()))
    quadrants = {name for name, _, _ in quadrant_hits}
    if len(quadrants) > 1:
        return None  # e.g. "左上角或右下角" -> ambiguous, keep full frame
    if len(quadrants) == 1:
        quadrant = next(iter(quadrants))
        residual = list(text)
        for _, start, end in quadrant_hits:
            for i in range(start, end):
                residual[i] = " "
        residual_text = "".join(residual)
        x_want = "left" if quadrant in ("top_left", "bottom_left") else "right"
        y_want = "top" if quadrant in ("top_left", "top_right") else "bottom"
        x_left = bool(_X_LEFT_RE.search(residual_text))
        x_right = bool(_X_RIGHT_RE.search(residual_text))
        x_center = bool(_X_CENTER_RE.search(residual_text))
        y_top = bool(_Y_TOP_RE.search(residual_text))
        y_bottom = bool(_Y_BOTTOM_RE.search(residual_text))
        y_center = bool(_Y_CENTER_SPECIAL.search(residual_text))
        contradictory = (
            (x_center and x_want != "center")
            or (x_left and x_want != "left")
            or (x_right and x_want != "right")
            or y_center
            or (y_top and y_want != "top")
            or (y_bottom and y_want != "bottom")
        )
        if contradictory:
            return None
        if x_want == "left":
            x0, x1 = 0.0, 0.5 + ROI_DIRECTION_MARGIN
        else:
            x0, x1 = 0.5 - ROI_DIRECTION_MARGIN, 1.0
        if y_want == "top":
            y0, y1 = 0.0, 0.5 + ROI_DIRECTION_MARGIN
        else:
            y0, y1 = 0.5 - ROI_DIRECTION_MARGIN, 1.0
        x0, x1, y0, y1 = _ensure_min_area(x0, x1, y0, y1)
        return RoiSpec(
            rect=(x0, y0, x1, y1), x=x_want, y=y_want, quadrant=quadrant,
            hits=(f"quadrant:{quadrant}",),
        )

    # -- single-axis cues --------------------------------------------------
    x_left = bool(_X_LEFT_RE.search(text))
    x_right = bool(_X_RIGHT_RE.search(text))
    x_center = bool(_X_CENTER_RE.search(text))
    if x_left and x_right:
        x: str | None = None  # "左右两边" / "left or right" -> ambiguous axis
    elif x_left:
        x = "left"
    elif x_right:
        x = "right"
    elif x_center:
        x = "center"
    else:
        x = None

    y_top = bool(_Y_TOP_RE.search(text))
    y_bottom = bool(_Y_BOTTOM_RE.search(text))
    if y_top and y_bottom:
        y: str | None = None
    elif y_top:
        y = "top"
    elif y_bottom:
        y = "bottom"
    elif y_center_special:
        y = "center"
    else:
        y = None

    if x is None and y is None:
        return None

    if x == "left":
        x0, x1 = 0.0, 0.5 + ROI_DIRECTION_MARGIN
    elif x == "right":
        x0, x1 = 0.5 - ROI_DIRECTION_MARGIN, 1.0
    elif x == "center":
        x0, x1 = ROI_CENTER_MARGIN, 1.0 - ROI_CENTER_MARGIN
    else:
        x0, x1 = 0.0, 1.0

    if y == "top":
        y0, y1 = 0.0, 0.5 + ROI_DIRECTION_MARGIN
    elif y == "bottom":
        y0, y1 = 0.5 - ROI_DIRECTION_MARGIN, 1.0
    elif y == "center":
        y0, y1 = ROI_CENTER_MARGIN, 1.0 - ROI_CENTER_MARGIN
    else:
        y0, y1 = 0.0, 1.0

    x0, x1, y0, y1 = _ensure_min_area(x0, x1, y0, y1)
    hits = ([f"x:{x}"] if x else []) + ([f"y:{y}"] if y else [])
    return RoiSpec(rect=(x0, y0, x1, y1), x=x, y=y, quadrant=None, hits=tuple(hits))


def _mask_nonspatial_centers(text: str) -> str:
    """Blank out ``中心`` / ``center`` used as a compound noun ("用户中心")."""
    text = _ZH_CENTER_COMPOUND_NONSPATIAL_RE.sub(" ", text)
    text = _EN_CENTER_COMPOUND_RE.sub(" ", text)
    if "中心" not in text:
        return text
    chars = list(text)
    for match in re.finditer("中心", text):
        before = text[: match.start()]
        prev = before[-1] if before else ""
        spatial = True
        if prev and "\u4e00" <= prev <= "\u9fff":
            # Directly preceded by Chinese text: only positional/verb cues
            # ("屏幕中心", "点击中心", "正中心") count as a screen position.
            spatial = any(before.endswith(prefix) for prefix in _CENTER_ZH_SPATIAL_PREFIXES)
        if not spatial:
            for i in range(match.start(), match.end()):
                chars[i] = " "
    return "".join(chars)


def roi_box_px(rect: tuple[float, float, float, float], width: int, height: int) -> tuple[int, int, int, int]:
    """Convert a normalized ROI to an integer pixel box ``(x0, y0, x1, y1)``."""
    width, height = max(1, int(width)), max(1, int(height))
    x0, y0, x1, y1 = (float(v) for v in rect)
    bx0 = max(0, min(width - 1, int(math.floor(x0 * width))))
    by0 = max(0, min(height - 1, int(math.floor(y0 * height))))
    bx1 = max(bx0 + 1, min(width, int(math.ceil(x1 * width))))
    by1 = max(by0 + 1, min(height, int(math.ceil(y1 * height))))
    return bx0, by0, bx1, by1


def _encode_jpeg_b64(image: Any, quality: int = 85) -> str:
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _map_roi_parsed(
    parsed: Any,
    *,
    bx0: int,
    by0: int,
    full_sx: float,
    full_sy: float,
    origin: tuple[int, int],
    resolved_screen: tuple[int, int],
) -> tuple[float, float, tuple[float, float, float, float] | None]:
    """Map crop-local parser output (crop pixels) back to full-screen pixels."""
    ox, oy = int(origin[0]), int(origin[1])

    def to_screen(lx: float, ly: float) -> tuple[float, float]:
        return clip_to_screen(
            ox + (bx0 + float(lx)) * full_sx,
            oy + (by0 + float(ly)) * full_sy,
            resolved_screen,
        )

    if parsed.bbox is not None:
        x1, y1 = to_screen(parsed.bbox[0], parsed.bbox[1])
        x2, y2 = to_screen(parsed.bbox[2], parsed.bbox[3])
        if x2 < x1:
            x1, x2 = x2, x1
        if y2 < y1:
            y1, y2 = y2, y1
        return (x1 + x2) / 2.0, (y1 + y2) / 2.0, (x1, y1, x2, y2)
    sx, sy = to_screen(parsed.x, parsed.y)
    return sx, sy, None


def _env_flag(name: str, default: bool) -> bool:
    """Read a boolean env switch; unset/blank uses ``default``."""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "y"}


def _load_api_key() -> str:
    key = (os.environ.get("LUOZI_GROUNDER_API_KEY") or os.environ.get("DASHSCOPE_API_KEY") or "").strip()
    if key:
        return key
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                value, _ = winreg.QueryValueEx(k, "DASHSCOPE_API_KEY")
            return str(value).strip()
        except Exception:
            pass
    return ""


class ApiGrounder(BaseGrounder):
    """OpenAI-compatible cloud VLM grounder (no local model / no GPU usage).

    Beyond the original model/base/key/timeout/width/confidence/prompt options
    (factory ``post_fn`` still works for tests), the constructor accepts:

    * ``session``: pre-built ``requests.Session``-like transport. Supplying it
      implies keep-alive unless ``keepalive=False``; the grounder closes it.
    * ``keepalive`` / ``warmup_connection`` / ``cache_enabled`` / ``cache_ttl``
      / ``cache_size`` / ``roi_enabled``: explicit overrides for the env
      switches documented in the module docstring.
    * ``clock``: monotonic clock used for cache TTL timestamps (tests).
    """

    def __init__(
        self,
        *,
        model: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float | None = None,
        max_width: int | None = None,
        default_confidence: float | None = None,
        prompt_template: str | None = None,
        post_fn: Callable[..., Any] | None = None,
        session: Any | None = None,
        keepalive: bool | None = None,
        warmup_connection: bool | None = None,
        cache_enabled: bool | None = None,
        cache_ttl: float | None = None,
        cache_size: int | None = None,
        roi_enabled: bool | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.model = str(model or os.environ.get("LUOZI_GROUNDER_API_MODEL") or DEFAULT_API_MODEL).strip()
        self.base_url = str(
            base_url or os.environ.get("LUOZI_GROUNDER_API_BASE") or DEFAULT_API_BASE
        ).rstrip("/")
        key = api_key if api_key is not None else _load_api_key()
        if not key:
            raise ValueError("DASHSCOPE_API_KEY / LUOZI_GROUNDER_API_KEY is not set")
        self._api_key = key.strip()
        try:
            self.timeout = float(
                timeout if timeout is not None else os.environ.get("LUOZI_GROUNDER_API_TIMEOUT", "45")
            )
        except (TypeError, ValueError):
            self.timeout = 45.0
        try:
            self.max_width = int(
                max_width if max_width is not None else os.environ.get("LUOZI_GROUNDER_API_MAX_WIDTH", "1024")
            )
        except (TypeError, ValueError):
            self.max_width = 1024
        self.max_width = max(256, min(2048, self.max_width))
        try:
            self.default_confidence = float(
                default_confidence
                if default_confidence is not None
                else os.environ.get("LUOZI_GROUNDER_API_CONFIDENCE", "0.85")
            )
        except (TypeError, ValueError):
            self.default_confidence = 0.85
        self.prompt_template = prompt_template or os.environ.get("LUOZI_API_GROUNDER_PROMPT") or API_PROMPT
        self._post_fn = post_fn
        self.name = f"api:{self.model}"
        self.backend = self.name

        # -- latency options (explicit arg > env > default) ----------------
        if keepalive is not None:
            self.keepalive = bool(keepalive)
        elif session is not None:
            self.keepalive = True
        else:
            self.keepalive = _env_flag("LUOZI_GROUNDER_API_KEEPALIVE", True)

        want_warmup = (
            _env_flag("LUOZI_GROUNDER_API_WARMUP", True)
            if warmup_connection is None
            else bool(warmup_connection)
        )
        # A one-shot GET cannot warm a pool that will not be reused.
        self.warmup_connection = bool(want_warmup and self.keepalive)

        try:
            ttl = float(
                cache_ttl
                if cache_ttl is not None
                else os.environ.get("LUOZI_GROUNDER_API_CACHE_TTL", str(DEFAULT_CACHE_TTL_S))
            )
        except (TypeError, ValueError):
            ttl = DEFAULT_CACHE_TTL_S
        if not math.isfinite(ttl):
            ttl = DEFAULT_CACHE_TTL_S
        self.cache_ttl = max(0.0, min(600.0, ttl))
        try:
            size = int(
                cache_size
                if cache_size is not None
                else os.environ.get("LUOZI_GROUNDER_API_CACHE_SIZE", str(DEFAULT_CACHE_SIZE))
            )
        except (TypeError, ValueError):
            size = DEFAULT_CACHE_SIZE
        self.cache_size = max(0, min(1024, size))
        cache_on = (
            _env_flag("LUOZI_GROUNDER_API_CACHE", True)
            if cache_enabled is None
            else bool(cache_enabled)
        )
        self.cache_enabled = bool(cache_on and self.cache_ttl > 0 and self.cache_size > 0)

        self.roi_enabled = (
            _env_flag("LUOZI_GROUNDER_API_ROI", False)
            if roi_enabled is None
            else bool(roi_enabled)
        )

        self._clock = clock or time.monotonic
        self._session = session
        self._session_lock = threading.Lock()
        self._cache: "OrderedDict[tuple[Any, ...], tuple[float, GroundingResult]]" = OrderedDict()
        self._cache_lock = threading.Lock()
        self._cache_hits = 0
        self._cache_misses = 0
        self._cache_stores = 0
        self._cache_evictions = 0
        self._prompt_hash = hashlib.blake2b(
            (self.prompt_template or "").encode("utf-8"), digest_size=8
        ).hexdigest()

    # ------------------------------------------------------------------ warmup
    def warmup(self, run_inference: bool = False) -> GroundingResult:
        """Open a pooled connection via a **token-less** ``GET {base}/models``.

        Warmup never raises and always returns ``ok=True`` (the engine treats a
        successful warmup as "ready"); connection problems are recorded in
        ``extra["warmup"]`` / ``extra["warmup_error"]``. With only a factory
        ``post_fn`` injected and no session, the network probe is skipped so
        tests never need real network access.
        """
        started = time.perf_counter()
        extra: dict[str, Any] = {"warmup": "skipped", "run_inference": bool(run_inference)}
        if not self.warmup_connection:
            extra["warmup"] = "disabled"
        elif self._post_fn is not None and self._session is None:
            # Injected POST transport without a session: stay fully offline.
            extra["warmup"] = "skipped_injected_transport"
        else:
            url = self.base_url + "/models"
            try:
                resp = self._http_get(url)
                status = getattr(resp, "status_code", None)
                if status is None and isinstance(resp, dict):
                    status = resp.get("status_code", resp.get("status"))
                extra["warmup"] = "ok"
                if status is not None:
                    try:
                        extra["warmup_status"] = int(status)
                    except (TypeError, ValueError):
                        pass
                close_fn = getattr(resp, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass
            except Exception as exc:  # noqa: BLE001 - warmup must never fail readiness
                extra["warmup"] = "failed"
                extra["warmup_error"] = self._redact(f"{type(exc).__name__}: {exc}")[:200]
        latency = (time.perf_counter() - started) * 1000.0
        extra["warmup_ms"] = round(latency, 3)
        return GroundingResult(
            ok=True,
            backend=self.backend,
            latency_ms=latency,
            coord_space=COORD_SCREEN_PX,
            extra=extra,
        )

    def close(self) -> None:
        """Close the pooled HTTP session and drop cached results."""
        session = None
        with self._session_lock:
            session = self._session
            self._session = None
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        with self._cache_lock:
            self._cache.clear()

    # --------------------------------------------------------------- transport
    def _new_session(self) -> Any:
        import requests

        session = requests.Session()
        try:
            from requests.adapters import HTTPAdapter

            adapter = HTTPAdapter(pool_connections=2, pool_maxsize=8, max_retries=0)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
        except Exception:
            pass
        return session

    def _get_session(self) -> Any:
        session = self._session
        if session is not None:
            return session
        with self._session_lock:
            if self._session is None:
                self._session = self._new_session()
            return self._session

    def _http_post(self, url: str, payload: dict[str, Any]) -> Any:
        if self._post_fn is not None:
            return self._post_fn(url, payload, self.timeout, self._api_key)
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        if self.keepalive:
            return self._get_session().post(url, headers=headers, json=payload, timeout=self.timeout)
        import requests

        return requests.post(url, headers=headers, json=payload, timeout=self.timeout)

    def _http_get(self, url: str) -> Any:
        # Deliberately NO Authorization header: preheat opens the connection
        # without sending the credential (and without spending a model call).
        headers = {"Accept": "application/json"}
        timeout = max(0.1, min(self.timeout, 5.0))
        if self.keepalive:
            return self._get_session().get(url, headers=headers, timeout=timeout)
        import requests

        return requests.get(url, headers=headers, timeout=timeout)

    # ----------------------------------------------------------------- redact
    def _redact(self, text: Any) -> str:
        s = "" if text is None else str(text)
        key = getattr(self, "_api_key", "") or ""
        if key:
            s = s.replace(key, "[redacted]")
        # Defensive scrub for any bearer token echoed by an upstream error body.
        s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+", r"\1[redacted]", s)
        return s

    def _failure(
        self, msg: str, *, started: float, target: str | None, req_id: str | None,
        raw: Any = None, extra: dict[str, Any] | None = None,
    ) -> GroundingResult:
        return GroundingResult.failure(
            self._redact(msg)[:500],
            backend=self.backend,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            raw=raw,
            target=target,
            request_id=req_id,
            extra=extra,
        )

    # ------------------------------------------------------------------- cache
    def cache_info(self) -> dict[str, Any]:
        """Snapshot of the result cache (diagnostics / benchmark evidence)."""
        with self._cache_lock:
            return {
                "enabled": bool(self.cache_enabled),
                "ttl_s": float(self.cache_ttl),
                "max_size": int(self.cache_size),
                "size": len(self._cache),
                "hits": int(self._cache_hits),
                "misses": int(self._cache_misses),
                "stores": int(self._cache_stores),
                "evictions": int(self._cache_evictions),
            }

    def _cache_key(
        self,
        *,
        image: Any,
        frame_size: tuple[int, int],
        resolved_screen: tuple[int, int],
        request: GroundingRequest,
    ) -> tuple[Any, ...]:
        """Key = image content hash + instruction + screen/coordinate metadata.

        Model, endpoint, upload width, prompt template, confidence default and
        ROI flag are included as well so a cached answer can never be replayed
        under a different request configuration. ``request_id`` is excluded.
        """
        digest = hashlib.blake2b(digest_size=16)
        digest.update(f"{int(image.width)}x{int(image.height)}:rgb:".encode("ascii"))
        digest.update(image.tobytes())
        screen_size = (
            (int(request.screen_size[0]), int(request.screen_size[1]))
            if request.screen_size is not None
            else None
        )
        return (
            "api-ground-v1",
            self.model,
            self.base_url,
            int(self.max_width),
            bool(self.roi_enabled),
            round(float(self.default_confidence), 6),
            self._prompt_hash,
            digest.hexdigest(),
            request.instruction,
            (int(frame_size[0]), int(frame_size[1])),
            (int(request.screen_origin[0]), int(request.screen_origin[1])),
            (int(resolved_screen[0]), int(resolved_screen[1])),
            screen_size,
            (float(request.frame_scale[0]), float(request.frame_scale[1])),
        )

    def _cache_get(self, key: tuple[Any, ...]) -> tuple[GroundingResult, float] | None:
        now = self._clock()
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry is None:
                self._cache_misses += 1
                return None
            stored_at, result = entry
            if (now - stored_at) > self.cache_ttl:
                self._cache.pop(key, None)
                self._cache_misses += 1
                return None
            self._cache.move_to_end(key)
            self._cache_hits += 1
            return result, stored_at

    def _cache_put(self, key: tuple[Any, ...], result: GroundingResult) -> None:
        # Only successful results are ever cached; failures are retried.
        if not result.ok or not self.cache_enabled or self.cache_size <= 0 or self.cache_ttl <= 0:
            return
        now = self._clock()
        # Snapshot, so the caller mutating the returned object/extra cannot
        # corrupt the cached entry.
        snapshot = replace(result, extra=copy.deepcopy(result.extra or {}))
        with self._cache_lock:
            self._cache[key] = (now, snapshot)
            self._cache.move_to_end(key)
            self._cache_stores += 1
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)
                self._cache_evictions += 1

    def _cache_hit_result(
        self,
        stored: GroundingResult,
        stored_at: float,
        *,
        started: float,
        target: str | None,
        req_id: str | None,
    ) -> GroundingResult:
        now = self._clock()
        extra = copy.deepcopy(stored.extra or {})
        extra.update(
            {
                "cached": True,
                "cache_age_ms": round(max(0.0, now - stored_at) * 1000.0, 3),
                "cache_ttl_s": float(self.cache_ttl),
                "cache_original_latency_ms": float(stored.latency_ms),
            }
        )
        # Fresh object + fresh extra dict: callers may mutate their result
        # without corrupting the stored entry (bbox/raw are immutable values).
        return replace(
            stored,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            target=target,
            request_id=req_id,
            extra=extra,
        )

    # ----------------------------------------------------------------- payload
    def _build_payload(self, b64: str, prompt: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            "temperature": 0,
            "max_tokens": 96,
            "stream": False,
        }
        # Qwen3.8-Omni offline models default to deep thinking; grounding wants
        # the short bbox answer immediately. qwen3-vl-plus does not need this.
        if "omni" in self.model.lower():
            payload["enable_thinking"] = False
            payload["reasoning_effort"] = "none"
        return payload

    # ------------------------------------------------------------ single attempt
    def _call_once(
        self,
        *,
        scope: str,
        box: tuple[int, int, int, int] | None,
        base_image: Any,
        request: GroundingRequest,
        target: str,
        req_id: str | None,
        frame_size: tuple[int, int],
        base_frame: tuple[int, int],
        resolved_screen: tuple[int, int],
        prompt: str,
    ) -> tuple[GroundingResult, dict[str, Any]]:
        """Run one API attempt (``"roi"`` crop or ``"full"`` frame) and map it.

        The returned result is always in full-screen physical pixels. ``meta``
        is a small diagnostic record for ``extra["attempts"]``.
        """
        started = time.perf_counter()
        rw, rh = base_frame
        if box is None:
            bx0, by0, bx1, by1 = 0, 0, rw, rh
            upload = base_image
        else:
            bx0, by0, bx1, by1 = box
            upload = base_image.crop((bx0, by0, bx1, by1))
        cw, ch = int(upload.width), int(upload.height)
        full_sx = resolved_screen[0] / max(1, rw)
        full_sy = resolved_screen[1] / max(1, rh)
        common: dict[str, Any] = {
            "model": self.model,
            "original_frame": list(frame_size),
            "base_frame": [rw, rh],
            "resized_frame": [cw, ch],
            "upload_frame": [cw, ch],
            "screen_size": list(resolved_screen),
            "frame_scale": [full_sx, full_sy],
        }
        meta: dict[str, Any] = {"scope": scope, "ok": False, "error": None, "kind": None}

        def make_meta(error: str | None, kind: str) -> dict[str, Any]:
            meta["ok"] = error is None
            meta["error"] = None if error is None else self._redact(error)[:300]
            meta["kind"] = kind
            meta["latency_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
            return meta

        def fail(
            msg: str, *, stage: str, kind: str, raw: Any = None, usage: Any = None
        ) -> tuple[GroundingResult, dict[str, Any]]:
            extra = dict(common)
            extra.update({"stage": stage, "usage": usage})
            res = self._failure(msg, started=started, target=target, req_id=req_id, raw=raw, extra=extra)
            return res, make_meta(msg, kind)

        try:
            b64 = _encode_jpeg_b64(upload)
        except Exception as exc:  # noqa: BLE001
            return fail(f"image encode failed: {type(exc).__name__}: {exc}", stage="encode", kind="encode")

        payload = self._build_payload(b64, prompt)
        url = self.base_url + "/chat/completions"
        try:
            resp = self._http_post(url, payload)
        except Exception as exc:  # noqa: BLE001 - surface network errors cleanly
            return fail(
                f"API request failed: {type(exc).__name__}: {exc}",
                stage="request", kind="network",
            )

        status = getattr(resp, "status_code", None)
        if status is None and isinstance(resp, dict):
            status = resp.get("status_code", resp.get("status", 200))
        if status is not None and int(status) != 200:
            text = ""
            try:
                text = str(getattr(resp, "text", "") or "")[:300]
            except Exception:
                pass
            # Never echo a credential even if an upstream error body reflects it.
            return fail(f"API HTTP {status}: {text}", stage="http", kind="http")

        try:
            data = resp.json() if hasattr(resp, "json") else resp
            if isinstance(data, (bytes, bytearray)):
                data = json.loads(data.decode("utf-8", "replace"))
            if not isinstance(data, dict):
                raise ValueError("response is not a JSON object")
            choices = data.get("choices") or []
            if not choices:
                raise ValueError("response has no choices")
            message = choices[0].get("message") or {}
            content = message.get("content")
            if isinstance(content, list):
                content = " ".join(str(p.get("text", p)) if isinstance(p, dict) else str(p) for p in content)
            raw = "" if content is None else str(content)
        except Exception as exc:  # noqa: BLE001
            return fail(
                f"API response parse error: {type(exc).__name__}: {exc}",
                stage="parse", kind="parse", raw=getattr(resp, "text", None),
            )
        usage = data.get("usage") if isinstance(data, dict) else None

        if scope == "roi":
            # The model answered in crop pixels. Parse with no screen offset so
            # the values are crop-local, then translate crop -> base -> screen.
            parsed = parse_grounding_output(
                raw, (cw, ch), coord_space="auto", default_coord_space="norm_1000",
            )
        else:
            parsed = parse_grounding_output(
                raw, (rw, rh), coord_space="auto", default_coord_space="norm_1000",
                screen_origin=request.screen_origin,
                screen_size=resolved_screen,
                frame_scale=(full_sx, full_sy),
            )

        if not parsed.ok:
            extra = dict(common)
            extra.update({"stage": "parse", "usage": usage})
            latency = (time.perf_counter() - started) * 1000.0
            res = GroundingResult.failure(
                self._redact(f"parse failed: {parsed.error}"),
                backend=self.backend,
                latency_ms=latency,
                raw=raw,
                target=target,
                request_id=req_id,
                extra=extra,
            )
            return res, make_meta(f"parse failed: {parsed.error}", "parse")

        if scope == "roi":
            x, y, bbox = _map_roi_parsed(
                parsed,
                bx0=bx0,
                by0=by0,
                full_sx=full_sx,
                full_sy=full_sy,
                origin=request.screen_origin,
                resolved_screen=resolved_screen,
            )
        else:
            x, y, bbox = parsed.x, parsed.y, parsed.bbox

        confidence = parsed.confidence if parsed.confidence is not None else self.default_confidence
        latency = (time.perf_counter() - started) * 1000.0
        extra = dict(common)
        extra.update(
            {
                "stage": "done",
                "usage": usage,
                "confidence_source": "model_explicit" if parsed.confidence is not None else "api_default_heuristic",
                "cached": False,
            }
        )
        res = GroundingResult(
            ok=True,
            x=x,
            y=y,
            bbox=bbox,
            confidence=confidence,
            raw=raw,
            backend=self.backend,
            latency_ms=latency,
            error=None,
            coord_space=COORD_SCREEN_PX,
            target=target,
            request_id=req_id,
            extra=extra,
        )
        return res, make_meta(None, "ok")

    # ------------------------------------------------------------------- ground
    def ground(self, request: GroundingRequest) -> GroundingResult:
        started = time.perf_counter()
        target = request.instruction if isinstance(request.instruction, str) else None
        req_id = request.request_id
        if not isinstance(request.instruction, str) or not request.instruction.strip():
            return self._failure("instruction is empty", started=started, target=target, req_id=req_id)
        try:
            image = to_pil_rgb(request.screenshot)
            frame_size = (int(image.width), int(image.height))
            resolved_screen = request.resolved_screen_size()
        except Exception as exc:  # noqa: BLE001
            return self._failure(
                f"invalid screenshot: {type(exc).__name__}: {exc}",
                started=started, target=target, req_id=req_id,
            )

        # Bound image upload size. The full frame is downscaled once; ROI crops
        # are taken from this normalized frame and need no second resize. The
        # contract maps normalized output back to the *original* screen using
        # effective frame_scale, so this resize is transparent to callers.
        rw, rh = frame_size
        if rw > self.max_width:
            rh = max(1, int(round(rh * self.max_width / rw)))
            rw = self.max_width
            image = image.resize((rw, rh))

        # -- cache lookup before ROI planning / JPEG encoding ----------------
        cache_key: tuple[Any, ...] | None = None
        if self.cache_enabled:
            cache_key = self._cache_key(
                image=image, frame_size=frame_size,
                resolved_screen=resolved_screen, request=request,
            )
            cached = self._cache_get(cache_key)
            if cached is not None:
                stored, stored_at = cached
                return self._cache_hit_result(
                    stored, stored_at, started=started, target=target, req_id=req_id,
                )

        # -- conservative ROI plan from the target text only -----------------
        roi_meta: dict[str, Any] = {
            "enabled": bool(self.roi_enabled),
            "requested": False,
            "applied": False,
            "fallback_full": False,
        }
        roi_box: tuple[int, int, int, int] | None = None
        if self.roi_enabled:
            try:
                spec = derive_roi(request.instruction)
            except Exception:  # noqa: BLE001 - text heuristics must never break grounding
                spec = None
            if spec is not None:
                roi_meta["requested"] = True
                roi_meta["hits"] = list(spec.hits)
                roi_meta["rect_norm"] = [round(float(v), 6) for v in spec.rect]
                box = roi_box_px(spec.rect, rw, rh)
                if box != (0, 0, rw, rh) and (box[2] - box[0]) >= 2 and (box[3] - box[1]) >= 2:
                    roi_box = box
                    roi_meta["box_px"] = [int(v) for v in box]
                    roi_meta["upload_frame"] = [int(box[2] - box[0]), int(box[3] - box[1])]

        plan: list[tuple[str, tuple[int, int, int, int] | None]] = []
        if roi_box is not None:
            plan.append(("roi", roi_box))
            plan.append(("full", None))  # one safety retry on the whole frame
        else:
            plan.append(("full", None))

        # Templates contain literal JSON braces, so use a simple replacement
        # rather than str.format (which would try to parse {"bbox_2d": ...}).
        prompt = (self.prompt_template or API_PROMPT).replace("{instruction}", request.instruction.strip())
        attempts: list[dict[str, Any]] = []
        result: GroundingResult | None = None
        applied_scope = "full"
        last_failed: GroundingResult | None = None

        for scope, box in plan:
            attempt_result, meta = self._call_once(
                scope=scope,
                box=box,
                base_image=image,
                request=request,
                target=target,
                req_id=req_id,
                frame_size=frame_size,
                base_frame=(rw, rh),
                resolved_screen=resolved_screen,
                prompt=prompt,
            )
            attempts.append(meta)
            if attempt_result.ok:
                result = attempt_result
                applied_scope = scope
                break
            last_failed = attempt_result
            if scope == "roi":
                roi_meta["fallback_full"] = True
                roi_meta["fallback_reason"] = self._redact(meta.get("error") or "")[:300]

        elapsed = (time.perf_counter() - started) * 1000.0
        if result is None:
            # Every attempt failed: never cached, so a later call can retry.
            extra: dict[str, Any] = {}
            if last_failed is not None:
                extra = dict(last_failed.extra or {})
            extra.update({"roi": roi_meta, "attempts": attempts, "cached": False})
            return GroundingResult.failure(
                (last_failed.error if last_failed is not None else None) or "grounding failed",
                backend=self.backend,
                latency_ms=elapsed,
                raw=last_failed.raw if last_failed is not None else None,
                target=target,
                request_id=req_id,
                extra=extra,
            )

        roi_meta["applied"] = applied_scope == "roi"
        roi_meta["fallback_full"] = bool(
            roi_meta.get("requested") and roi_box is not None and applied_scope != "roi"
        )
        extra = dict(result.extra or {})
        extra.update({"roi": roi_meta, "attempts": attempts, "cached": False})
        result.extra = extra
        result.latency_ms = elapsed
        if cache_key is not None:
            self._cache_put(cache_key, result)
        return result
