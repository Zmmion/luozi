#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""落子 v2.0 · 纯视觉 UI 交互基准靶场 (luozi UI Gallery).

一个独立、可复现、原生 Windows Tkinter 的 GUI 靶场，用来量化纯视觉 CUA 的：

* 单目标 grounding / 点击准确率（每个目标都有窗口内 bbox 与 center）；
* 多步表单任务成功率（输入、勾选、下拉选择、保存、弹窗）；
* 纠错恢复能力（重置、取消弹窗、重复勾选/改写、累积操作日志）。

设计要点
--------
* 布局是纯函数 ``build_layout(seed, width, height)``：不创建任何 Tk 窗口，
  仅用 ``random.Random(seed)`` 在固定槽位间置换目标，因此同一 seed 完全可复现。
  单元测试、``--list-groundtruth``、``--self-test`` 都只调用纯函数。
* 状态机是纯逻辑 ``GalleryModel``：点击 / 输入 / 勾选 / 选择 / 保存 / 重置 / 弹窗
  全部是确定性的状态转换，UI 只是它的渲染与落盘层。
* 运行时写出 ``out/groundtruth.json``、``out/state.json``、``out/state_history.jsonl``
  以及点击“保存”后的 ``out/saved.json``。
* 本脚本不会自动点击真实桌面；``--auto-close-after`` 可让真实窗口短时自动退出。

坐标约定（务必先读 README）
--------------------------
* ``targets[*].bbox = [x, y, w, h]``、``center = [cx, cy]`` 为 **靶场窗口客户区坐标**
  （client area，相对客户区左上角，物理像素）。主窗口的 Canvas 铺满整个客户区。
* ``window.client_origin_on_screen = [sx, sy]`` 为客户区左上角的屏幕物理像素坐标，
  由运行时 ``root.winfo_rootx()/winfo_rooty()`` 实测；``targets[*].screen_bbox`` 与
  ``screen_center`` = 客户区坐标 + 该原点。
* 弹窗是独立的 Toplevel：``popup.targets[*].bbox/center`` 相对 **弹窗客户区**；
  ``popup.targets[*].screen_*`` 与 ``popup.client_origin_on_screen`` 在弹窗首次打开时
  实测回填。主窗口在弹窗打开时被模态 grab 阻塞。
* 运行时默认先调用 Windows per-monitor-v2 DPI awareness，Tk 使用负数字号（像素），
  因此坐标 = 物理像素 = 常规截图（mss / Pillow ImageGrab / 打印屏幕）像素，1:1 对齐。
  可传 ``--no-dpi-aware`` 关闭（不推荐，见 README 的 DPI 说明）。

CLI 示例（venv: D:\\APP\\deepseek\\许愿池\\luozi\\.venv\\Scripts\\python.exe）::

    python benchmarks/ui_gallery.py --seed 2026 --geometry 1000x620+80+60
    python benchmarks/ui_gallery.py --auto-close-after 8
    python benchmarks/ui_gallery.py --list-groundtruth --seed 2026
    python benchmarks/ui_gallery.py --self-test

只依赖 Python 标准库（tkinter）。不修改本文件之外的任何仓库文件。
"""

from __future__ import annotations

import argparse
import copy
import ctypes
import json
import math
import os
import random
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

try:  # 纯逻辑模式（--self-test / --list-groundtruth / 单元测试）不创建 Tk 根窗口。
    import tkinter as tk
    from tkinter import font as tkfont
except Exception:  # pragma: no cover - 无 Tk 的 Python 仍可运行纯逻辑自检
    tk = None  # type: ignore[assignment]
    tkfont = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# 常量与 schema 标识
# ---------------------------------------------------------------------------

SCHEMA_GROUNDTRUTH = "luozi.ui_gallery.groundtruth/v1"
SCHEMA_STATE = "luozi.ui_gallery.state/v1"
SCHEMA_SAVED = "luozi.ui_gallery.saved/v1"
BENCHMARK_NAME = "luozi-ui-gallery"
BENCHMARK_VERSION = "2.0"

DEFAULT_SEED = 2026
DEFAULT_GEOMETRY = "1000x620+80+60"
DESIGN_WIDTH = 1000
DESIGN_HEIGHT = 620
MIN_WIDTH = 760
MIN_HEIGHT = 480
MIN_STATIC_TARGETS = 24

HERE = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = HERE / "out"

ALLOWED_KINDS = (
    "icon",
    "icon_label",
    "text_button",
    "link",
    "entry",
    "checkbox",
    "dropdown",
    "dropdown_option",
    "popup_button",
)

# 主窗口设计坐标系（1000x620）；运行时整体按比例缩放并居中。
_ICON_TOP = 94
_ICON_W, _ICON_H = 148, 84
_ICON_STEP = 160
_APP_TOP = 210
_APP_H = 80
_TEXT_BTN_TOP = 328
_TEXT_BTN_W, _TEXT_BTN_H = 82, 42
_TEXT_BTN_STEP = 90
_LINK_TOP = 402
_LINK_W, _LINK_H = 99, 30
_LINK_STEP = 115
_ENTRY_CAPTION_GAP = 26  # 输入框 caption 画在输入框上方 26 design px 处（不属于 bbox）
_ENTRY_TOP = 328
_ENTRY_W, _ENTRY_H = 237, 38
_ENTRY_STEP = 247
_CHECK_TOP = 378
_CHECK_W, _CHECK_H = 152, 30
_CHECK_STEP = 162
_DROPDOWN_TOP = 420
_DROPDOWN_W, _DROPDOWN_H = 484, 38
_BOTTOM_TOP = 492
_BOTTOM_H = 48
_BOTTOM_SLOTS: tuple[tuple[int, int], ...] = ((24, 120), (156, 140), (308, 100), (420, 200))
_POPUP_W, _POPUP_H = 440, 248
_POPUP_SLOTS: tuple[tuple[int, int, int, int], ...] = ((28, 168, 180, 48), (232, 168, 180, 48))
# 下拉菜单是画在主窗口 Canvas 上的浮层（不是原生 tk.Menu），选项因此有可评测的 bbox。
_DD_MENU_ID = "dropdown_frequency_menu"
_DD_PANEL = (492, 462, 484, 120)  # design: x, y, w, h（覆盖在下方状态卡/按钮之上）
_DD_ROW_X, _DD_ROW_Y0, _DD_ROW_W, _DD_ROW_H, _DD_ROW_STEP = 498, 468, 472, 32, 38

# 左侧内容区 x=24..468；右侧 x=492..976；统一边距 24。
_LEFT_X = 24
_RIGHT_X = 492
_RIGHT_W = 484
_STATUS_CARD = (640, 468, 336, 128)

# 触发隐藏弹窗的按钮 id；其余目标在 dialog_open 时不可操作。
DIALOG_OPEN_ID = "btn_open_dialog"
DIALOG_ID = "confirm_dialog"
DROPDOWN_ID = "dropdown_frequency"
DROPDOWN_OPTIONS = ("每天", "每周", "从不")

# ---------------------------------------------------------------------------
# 目标定义（内容与语义固定；位置由 seed 在槽位间置换）
# ---------------------------------------------------------------------------

ICON_SPECS: tuple[dict[str, str], ...] = (
    {"id": "icon_red_circle", "label": "红色圆形", "shape": "circle", "color": "#f87171"},
    {"id": "icon_blue_square", "label": "蓝色方形", "shape": "square", "color": "#60a5fa"},
    {"id": "icon_green_triangle", "label": "绿色三角形", "shape": "triangle", "color": "#34d399"},
    {"id": "icon_yellow_star", "label": "黄色五角星", "shape": "star", "color": "#fbbf24"},
    {"id": "icon_purple_diamond", "label": "紫色菱形", "shape": "diamond", "color": "#c084fc"},
    {"id": "icon_pink_hexagon", "label": "粉色六边形", "shape": "hexagon", "color": "#f472b6"},
)

APP_SPECS: tuple[dict[str, str], ...] = (
    {"id": "app_calendar", "label": "日历", "glyph": "calendar", "tint": "#2563eb"},
    {"id": "app_mail", "label": "邮件", "glyph": "mail", "tint": "#7c3aed"},
    {"id": "app_music", "label": "音乐", "glyph": "music", "tint": "#db2777"},
    {"id": "app_camera", "label": "相机", "glyph": "camera", "tint": "#0891b2"},
    {"id": "app_weather", "label": "天气", "glyph": "weather", "tint": "#d97706"},
    {"id": "app_maps", "label": "地图", "glyph": "maps", "tint": "#059669"},
)

TEXT_BUTTON_SPECS: tuple[dict[str, str], ...] = (
    {"id": "btn_copy", "label": "复制", "role": "copy"},
    {"id": "btn_new", "label": "新建", "role": "new"},
    {"id": "btn_refresh", "label": "刷新", "role": "refresh"},
    {"id": "btn_export", "label": "导出", "role": "export"},
    {"id": "btn_share", "label": "分享", "role": "share"},
)

LINK_SPECS: tuple[dict[str, str], ...] = (
    {"id": "link_help", "label": "帮助中心"},
    {"id": "link_privacy", "label": "隐私政策"},
    {"id": "link_terms", "label": "服务条款"},
    {"id": "link_contact", "label": "联系我们"},
)

ENTRY_SPECS: tuple[dict[str, str], ...] = (
    {"id": "entry_note", "label": "备注输入框", "caption": "备注", "field": "note"},
    {"id": "entry_search", "label": "搜索输入框", "caption": "搜索", "field": "search"},
)

CHECKBOX_SPECS: tuple[dict[str, str], ...] = (
    {"id": "checkbox_notify", "label": "启用通知", "field": "notify"},
    {"id": "checkbox_auto_backup", "label": "自动备份", "field": "auto_backup"},
    {"id": "checkbox_show_hints", "label": "显示提示", "field": "show_hints"},
)

DROPDOWN_SPEC: dict[str, Any] = {
    "id": DROPDOWN_ID,
    "label": "通知频率",
    "options": list(DROPDOWN_OPTIONS),
    "placeholder": "请选择",
}

# 下拉菜单展开后的选项目标（稳定 ASCII id；label/value 为可见中文）。
# 语义：先点 dropdown_frequency 展开菜单（dropdown_open=true），再点选项 -> selected_option=value。
DROPDOWN_OPTION_SPECS: tuple[dict[str, str], ...] = (
    {"id": "option_daily", "value": "每天"},
    {"id": "option_weekly", "value": "每周"},
    {"id": "option_never", "value": "从不"},
)
DROPDOWN_VALUE_TO_ID: dict[str, str] = {spec["value"]: spec["id"] for spec in DROPDOWN_OPTION_SPECS}
DROPDOWN_OPTION_TO_VALUE: dict[str, str] = {spec["id"]: spec["value"] for spec in DROPDOWN_OPTION_SPECS}
DROPDOWN_OPTION_IDS: tuple[str, ...] = tuple(spec["id"] for spec in DROPDOWN_OPTION_SPECS)

BOTTOM_BUTTON_SPECS: tuple[dict[str, str], ...] = (
    {"id": "btn_save", "label": "保存", "role": "save", "variant": "success"},
    {"id": "btn_confirm", "label": "确认提交", "role": "confirm", "variant": "primary"},
    {"id": "btn_reset", "label": "重置", "role": "reset", "variant": "ghost"},
    {"id": DIALOG_OPEN_ID, "label": "打开确认对话框", "role": "open_dialog", "variant": "warning"},
)

POPUP_BUTTON_SPECS: tuple[dict[str, str], ...] = (
    {"id": "popup_apply", "label": "应用", "role": "apply", "variant": "success"},
    {"id": "popup_cancel", "label": "取消", "role": "cancel", "variant": "ghost"},
)

BOTTOM_EXPECTED: dict[str, dict[str, Any]] = {
    "save": {
        "action": "click",
        "effect": "save_snapshot",
        "state_key": "saved_snapshot",
        "state_keys": ["saved_snapshot", "dirty"],
        "file": "saved.json",
    },
    "confirm": {"action": "click", "effect": "increment", "state_key": "click_counts.btn_confirm"},
    "reset": {"action": "click", "effect": "reset_form", "state_key": "reset_count"},
    "open_dialog": {"action": "click", "effect": "open_dialog", "state_key": "dialog_open", "result": True},
}

POPUP_EXPECTED: dict[str, dict[str, Any]] = {
    "apply": {
        "action": "click",
        "effect": "close_dialog",
        "state_key": "dialog_result",
        "result": "applied",
        "dialog_open": False,
    },
    "cancel": {
        "action": "click",
        "effect": "close_dialog",
        "state_key": "dialog_result",
        "result": "cancelled",
        "dialog_open": False,
    },
}

_POPUP_COPY = {
    "window_title": "落子 · 确认操作",
    "heading": "确认提交当前内容？",
    "body": ["此操作会记录一次“应用”结果，不会修改表单内容。", "点击“取消”或按 Esc 关闭弹窗。"],
}


# ---------------------------------------------------------------------------
# 几何 / 小工具
# ---------------------------------------------------------------------------


class GalleryError(ValueError):
    """靶场参数或布局错误。"""


class InvalidActionError(GalleryError):
    """对纯状态机执行了当前状态不允许的动作。"""


@dataclass(frozen=True)
class Geometry:
    """解析后的 --geometry：WxH 与可选 +X+Y（None 表示运行时居中）。"""

    width: int
    height: int
    position: str | None = None

    @property
    def size(self) -> str:
        return f"{self.width}x{self.height}"

    def tk_geometry(self) -> str:
        return self.size + (self.position or "")


_GEOMETRY_RE = re.compile(r"^\s*(\d+)x(\d+)(?:\+(\d+)\+(\d+))?\s*$")


def validate_size(width: int, height: int) -> None:
    if width < MIN_WIDTH or height < MIN_HEIGHT:
        raise GalleryError(
            f"window {width}x{height} is too small; minimum is {MIN_WIDTH}x{MIN_HEIGHT} "
            "(design 1000x620, uniformly scaled)"
        )


def parse_geometry(text: str) -> Geometry:
    """解析 ``WxH+X+Y`` 或 ``WxH``（居中）。只接受 +X+Y 绝对定位，避免负偏移歧义。"""
    m = _GEOMETRY_RE.match(text or "")
    if not m:
        raise GalleryError(
            f"invalid --geometry {text!r}; expected WxH+X+Y (e.g. 1000x620+80+60) or WxH (centered)"
        )
    width, height = int(m.group(1)), int(m.group(2))
    validate_size(width, height)
    position = f"+{m.group(3)}+{m.group(4)}" if m.group(3) is not None else None
    return Geometry(width, height, position)


def _center_of(bbox: Sequence[int]) -> list[float]:
    return [bbox[0] + bbox[2] / 2.0, bbox[1] + bbox[3] / 2.0]


def _rects_overlap(a: Sequence[int], b: Sequence[int]) -> bool:
    """严格相交（共享边界不算重叠）。"""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def _rect_contains(outer: Sequence[int], inner: Sequence[int]) -> bool:
    ox, oy, ow, oh = outer
    ix, iy, iw, ih = inner
    return ix >= ox and iy >= oy and ix + iw <= ox + ow and iy + ih <= oy + oh


# ---------------------------------------------------------------------------
# 纯布局（不依赖 Tk，可在 headless 下运行）
# ---------------------------------------------------------------------------


def build_layout(seed: int = DEFAULT_SEED, width: int = DESIGN_WIDTH, height: int = DESIGN_HEIGHT) -> dict:
    """构建确定性的靶场布局。

    设计稿为 1000x620；窗口为任意 ``width x height``（>= 760x480）时按
    ``scale = min(width/1000, height/620)`` 等比缩放并整体居中。目标位置只由
    ``random.Random(seed)`` 对各组槽位做置换决定，同 seed 必然得到同一布局。

    返回的 dict 同时是 groundtruth 的骨架：targets 中每个目标含
    ``id/kind/label/group/slot/visible_text/bbox/center/expected``，部分类型另有
    ``role/variant/options/input_bbox/shape/color/glyph/tint`` 等字段。
    bbox/center 均为窗口客户区坐标（物理像素）；screen_* 字段由
    :func:`build_groundtruth` 在运行时填充。
    """
    width, height = int(width), int(height)
    validate_size(width, height)
    seed = int(seed)
    scale = min(width / DESIGN_WIDTH, height / DESIGN_HEIGHT)
    ox = (width - DESIGN_WIDTH * scale) / 2.0
    oy = (height - DESIGN_HEIGHT * scale) / 2.0

    def rx(design_x: float) -> int:
        return int(round(ox + design_x * scale))

    def ry(design_y: float) -> int:
        return int(round(oy + design_y * scale))

    def rect(dx: int, dy: int, dw: int, dh: int) -> list[int]:
        x1, y1 = rx(dx), ry(dy)
        x2, y2 = rx(dx + dw), ry(dy + dh)
        return [x1, y1, x2 - x1, y2 - y1]

    rng = random.Random(seed)
    targets: list[dict[str, Any]] = []
    slot_order: dict[str, list[str]] = {}

    def assign(group: str, specs: Sequence[dict[str, Any]]) -> dict[str, int]:
        order = list(range(len(specs)))
        rng.shuffle(order)
        slot_order[group] = [specs[i]["id"] for i in order]
        return {specs[i]["id"]: slot for slot, i in enumerate(order)}

    # --- 6 个纯图标（无文字） ------------------------------------------------
    icon_slots = assign("icons", ICON_SPECS)
    for spec in ICON_SPECS:
        slot = icon_slots[spec["id"]]
        bbox = rect(_LEFT_X + _ICON_STEP * slot, _ICON_TOP, _ICON_W, _ICON_H)
        targets.append(
            {
                "id": spec["id"],
                "kind": "icon",
                "label": spec["label"],
                "group": "icons",
                "slot": slot,
                "visible_text": "",
                "bbox": bbox,
                "center": _center_of(bbox),
                "shape": spec["shape"],
                "color": spec["color"],
                "count_key": f"click_counts.{spec['id']}",
                "expected": {
                    "action": "click",
                    "effect": "increment",
                    "state_key": f"click_counts.{spec['id']}",
                },
            }
        )

    # --- 6 个带文字图标的“应用”卡片 ------------------------------------------
    app_slots = assign("apps", APP_SPECS)
    for spec in APP_SPECS:
        slot = app_slots[spec["id"]]
        bbox = rect(_LEFT_X + _ICON_STEP * slot, _APP_TOP, _ICON_W, _APP_H)
        targets.append(
            {
                "id": spec["id"],
                "kind": "icon_label",
                "label": spec["label"],
                "group": "apps",
                "slot": slot,
                "visible_text": spec["label"],
                "bbox": bbox,
                "center": _center_of(bbox),
                "glyph": spec["glyph"],
                "tint": spec["tint"],
                "count_key": f"click_counts.{spec['id']}",
                "expected": {
                    "action": "click",
                    "effect": "increment",
                    "state_key": f"click_counts.{spec['id']}",
                },
            }
        )

    # --- 5 个文字按钮 --------------------------------------------------------
    text_btn_slots = assign("text_buttons", TEXT_BUTTON_SPECS)
    for spec in TEXT_BUTTON_SPECS:
        slot = text_btn_slots[spec["id"]]
        bbox = rect(_LEFT_X + _TEXT_BTN_STEP * slot, _TEXT_BTN_TOP, _TEXT_BTN_W, _TEXT_BTN_H)
        targets.append(
            {
                "id": spec["id"],
                "kind": "text_button",
                "label": spec["label"],
                "group": "text_buttons",
                "slot": slot,
                "role": spec["role"],
                "variant": "tonal",
                "visible_text": spec["label"],
                "bbox": bbox,
                "center": _center_of(bbox),
                "count_key": f"click_counts.{spec['id']}",
                "expected": {
                    "action": "click",
                    "effect": "increment",
                    "state_key": f"click_counts.{spec['id']}",
                },
            }
        )

    # --- 4 个文字链接 --------------------------------------------------------
    link_slots = assign("links", LINK_SPECS)
    for spec in LINK_SPECS:
        slot = link_slots[spec["id"]]
        bbox = rect(_LEFT_X + _LINK_STEP * slot, _LINK_TOP, _LINK_W, _LINK_H)
        targets.append(
            {
                "id": spec["id"],
                "kind": "link",
                "label": spec["label"],
                "group": "links",
                "slot": slot,
                "visible_text": spec["label"],
                "bbox": bbox,
                "center": _center_of(bbox),
                "count_key": f"click_counts.{spec['id']}",
                "expected": {
                    "action": "click",
                    "effect": "increment",
                    "state_key": f"click_counts.{spec['id']}",
                },
            }
        )

    # --- 2 个输入框（target bbox = 可输入的字段本体；caption 画在 bbox 上方，不属于 bbox） --
    entry_slots = assign("entries", ENTRY_SPECS)
    for spec in ENTRY_SPECS:
        slot = entry_slots[spec["id"]]
        dx = _RIGHT_X + _ENTRY_STEP * slot
        bbox = rect(dx, _ENTRY_TOP, _ENTRY_W, _ENTRY_H)
        targets.append(
            {
                "id": spec["id"],
                "kind": "entry",
                "label": spec["label"],
                "group": "entries",
                "slot": slot,
                "visible_text": "",
                "caption": spec["caption"],
                "caption_position": "above_bbox",
                "bbox": bbox,
                "center": _center_of(bbox),
                "input_bbox": list(bbox),
                "input_center": _center_of(bbox),
                "expected": {
                    "action": "type",
                    "effect": "set_text",
                    "state_key": f"entry_text.{spec['field']}",
                    "initial": "",
                },
            }
        )

    # --- 3 个复选框 ----------------------------------------------------------
    checkbox_slots = assign("checkboxes", CHECKBOX_SPECS)
    for spec in CHECKBOX_SPECS:
        slot = checkbox_slots[spec["id"]]
        bbox = rect(_RIGHT_X + _CHECK_STEP * slot, _CHECK_TOP, _CHECK_W, _CHECK_H)
        targets.append(
            {
                "id": spec["id"],
                "kind": "checkbox",
                "label": spec["label"],
                "group": "checkboxes",
                "slot": slot,
                "visible_text": spec["label"],
                "bbox": bbox,
                "center": _center_of(bbox),
                "count_key": f"click_counts.{spec['id']}",
                "expected": {
                    "action": "click",
                    "effect": "toggle",
                    "state_key": f"checkboxes.{spec['field']}",
                    "initial": False,
                },
            }
        )

    # --- 1 个下拉选择：点击触发按钮展开画布内菜单（dropdown_open=true），再点选项 ------
    bbox = rect(_RIGHT_X, _DROPDOWN_TOP, _DROPDOWN_W, _DROPDOWN_H)
    targets.append(
        {
            "id": DROPDOWN_ID,
            "kind": "dropdown",
            "label": DROPDOWN_SPEC["label"],
            "group": "dropdown",
            "slot": 0,
            "visible_text": f"{DROPDOWN_SPEC['label']}：{DROPDOWN_SPEC['placeholder']}",
            "placeholder": f"{DROPDOWN_SPEC['label']}：{DROPDOWN_SPEC['placeholder']}",
            "options": list(DROPDOWN_SPEC["options"]),
            "menu_id": _DD_MENU_ID,
            "bbox": bbox,
            "center": _center_of(bbox),
            "count_key": f"click_counts.{DROPDOWN_ID}",
            "expected": {
                "action": "click",
                "effect": "toggle_menu",
                "state_key": "dropdown_open",
                "initial": False,
                "options": list(DROPDOWN_SPEC["options"]),
            },
        }
    )

    # 下拉菜单展开后的 3 个选项目标（浮层，覆盖在下方控件之上；仅 dropdown_open 时可点）。
    px1, py1, px2, py2 = rx(_DD_PANEL[0]), ry(_DD_PANEL[1]), rx(_DD_PANEL[0] + _DD_PANEL[2]), ry(_DD_PANEL[1] + _DD_PANEL[3])
    dd_panel_bbox = [px1, py1, px2 - px1, py2 - py1]
    dd_targets: list[dict[str, Any]] = []
    for idx, spec in enumerate(DROPDOWN_OPTION_SPECS):
        row_bbox = rect(_DD_ROW_X, _DD_ROW_Y0 + _DD_ROW_STEP * idx, _DD_ROW_W, _DD_ROW_H)
        dd_targets.append(
            {
                "id": spec["id"],
                "kind": "dropdown_option",
                "label": spec["value"],
                "group": "dropdown_options",
                "slot": idx,
                "value": spec["value"],
                "owner": DROPDOWN_ID,
                "visible_when": {"dropdown_open": True},
                "visible_text": spec["value"],
                "bbox": row_bbox,
                "center": _center_of(row_bbox),
                "count_key": f"click_counts.{spec['id']}",
                "expected": {
                    "action": "click",
                    "effect": "select_option",
                    "state_key": "selected_option",
                    "value": spec["value"],
                },
            }
        )
    dropdown_menu = {
        "id": _DD_MENU_ID,
        "owner": DROPDOWN_ID,
        "visible_when": {"dropdown_open": True},
        "panel_bbox": dd_panel_bbox,
        "targets": dd_targets,
    }

    # --- 4 个底部主操作按钮（位置固定，不参与置换，便于形成稳定任务路径） ----------
    for idx, (spec, (bx, bw)) in enumerate(zip(BOTTOM_BUTTON_SPECS, _BOTTOM_SLOTS)):
        bbox = rect(bx, _BOTTOM_TOP, bw, _BOTTOM_H)
        role = spec["role"]
        targets.append(
            {
                "id": spec["id"],
                "kind": "text_button",
                "label": spec["label"],
                "group": "actions",
                "slot": idx,
                "role": role,
                "variant": spec["variant"],
                "visible_text": spec["label"],
                "bbox": bbox,
                "center": _center_of(bbox),
                "count_key": f"click_counts.{spec['id']}",
                "expected": copy.deepcopy(BOTTOM_EXPECTED[role]),
            }
        )

    # --- 模态弹窗（独立 Toplevel，坐标相对弹窗客户区） ---------------------------
    popup_w = max(1, int(round(_POPUP_W * scale)))
    popup_h = max(1, int(round(_POPUP_H * scale)))

    def popup_rect(dx: int, dy: int, dw: int, dh: int) -> list[int]:
        x1, y1 = int(round(dx * scale)), int(round(dy * scale))
        x2, y2 = int(round((dx + dw) * scale)), int(round((dy + dh) * scale))
        return [x1, y1, x2 - x1, y2 - y1]

    popup_targets: list[dict[str, Any]] = []
    for spec, (dx, dy, dw, dh) in zip(POPUP_BUTTON_SPECS, _POPUP_SLOTS):
        role = spec["role"]
        pbbox = popup_rect(dx, dy, dw, dh)
        popup_targets.append(
            {
                "id": spec["id"],
                "kind": "popup_button",
                "label": spec["label"],
                "group": "popup",
                "slot": 0 if role == "apply" else 1,
                "role": role,
                "variant": spec["variant"],
                "visible_text": spec["label"],
                "visible_when": {"dialog_open": True},
                "bbox": pbbox,
                "center": _center_of(pbbox),
                "count_key": f"click_counts.{spec['id']}",
                "expected": copy.deepcopy(POPUP_EXPECTED[role]),
            }
        )

    popup = {
        "id": DIALOG_ID,
        "window_title": _POPUP_COPY["window_title"],
        "heading": _POPUP_COPY["heading"],
        "body": list(_POPUP_COPY["body"]),
        "modal": True,
        "width": popup_w,
        "height": popup_h,
        "scale": round(scale, 6),
        "targets": popup_targets,
    }

    return {
        "seed": seed,
        "benchmark": BENCHMARK_NAME,
        "version": BENCHMARK_VERSION,
        "design": {"width": DESIGN_WIDTH, "height": DESIGN_HEIGHT},
        "window": {
            "width": width,
            "height": height,
            "scale": round(scale, 6),
            "offset_x": round(ox, 3),
            "offset_y": round(oy, 3),
        },
        "targets": targets,
        "dropdown_menu": dropdown_menu,
        "popup": popup,
        "slot_order": slot_order,
    }


# 默认布局（仅用于取目标元数据；模型不依赖 bbox）。
_BASE_LAYOUT = build_layout(DEFAULT_SEED, DESIGN_WIDTH, DESIGN_HEIGHT)
TARGET_INDEX: dict[str, dict[str, Any]] = {
    t["id"]: t
    for t in list(_BASE_LAYOUT["targets"])
    + list(_BASE_LAYOUT["dropdown_menu"]["targets"])
    + list(_BASE_LAYOUT["popup"]["targets"])
}
ALL_TARGET_IDS: tuple[str, ...] = tuple(TARGET_INDEX.keys())
POPUP_TARGET_IDS: frozenset[str] = frozenset(t["id"] for t in _BASE_LAYOUT["popup"]["targets"])
ENTRY_TARGET_IDS: frozenset[str] = frozenset(t["id"] for t in _BASE_LAYOUT["targets"] if t["kind"] == "entry")
STATIC_TARGET_IDS: tuple[str, ...] = tuple(t["id"] for t in _BASE_LAYOUT["targets"])
CLICKABLE_TARGET_IDS: tuple[str, ...] = tuple(tid for tid in ALL_TARGET_IDS if tid not in ENTRY_TARGET_IDS)

_INITIAL_FORM: dict[str, Any] = {
    "entry_text": {"note": "", "search": ""},
    "checkboxes": {"notify": False, "auto_backup": False, "show_hints": False},
    "selected_option": None,
}


# ---------------------------------------------------------------------------
# 状态 schema 与纯状态机
# ---------------------------------------------------------------------------

_MISSING = object()


def get_state_path(state: dict, path: str) -> Any:
    """按点路径读取 state（如 ``saved_snapshot.entry_text.note``），缺失返回 ``_MISSING``。"""
    cur: Any = state
    for part in str(path).split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return _MISSING
    return cur


def initial_state(seed: int = DEFAULT_SEED) -> dict:
    """纯状态机的初始状态（schema ``luozi.ui_gallery.state/v1``）。"""
    return {
        "schema": SCHEMA_STATE,
        "seed": int(seed),
        "click_counts": {tid: 0 for tid in CLICKABLE_TARGET_IDS},
        "entry_text": dict(_INITIAL_FORM["entry_text"]),
        "checkboxes": dict(_INITIAL_FORM["checkboxes"]),
        "selected_option": _INITIAL_FORM["selected_option"],
        "dropdown_open": False,
        "dialog_open": False,
        "dialog_result": None,
        "saved_snapshot": None,
        "dirty": False,
        "reset_count": 0,
        "last_action": None,
        "action_log": [],
    }


class GalleryModel:
    """纯逻辑状态机：UI 的每一次点击 / 输入都映射到这里的确定性转换。

    设计约定
    --------
    * ``click_counts[target_id]`` 是累计激活次数，**不随重置清零**（含 icon / 链接 /
      文字按钮 / 复选框 / 下拉触发与选项 / 保存 / 确认 / 重置 / 弹窗按钮）。
    * 输入框通过 :meth:`set_entry` 修改；输入不写 ``action_log``（避免逐字符噪声），
      其内容与 ``dirty`` 在 state 中可观察。
    * 表单动作（勾选、下拉、输入、重置）后 ``dirty = 当前表单 != (saved_snapshot 或空表单)``。
      点击“保存”：``saved_snapshot = 当前表单``、``dirty = False``，UI 另写 saved.json。
    * “重置”只重置表单与弹窗状态，保留 ``click_counts / action_log / reset_count /
      saved_snapshot``；若之前保存过，重置后 ``dirty`` 会因表单不同于快照而为 True。
    * 下拉是画布内浮层：点 ``dropdown_frequency`` 切换 ``dropdown_open``；菜单展开时只有
      3 个 ``dropdown_option`` 可选（``option_daily / option_weekly / option_never`` ->
      ``selected_option = 每天 / 每周 / 从不``）。菜单展开期间其他目标与输入框不可操作；
      UI 点击菜单外区域会调用 :meth:`close_dropdown`（记一条 ``close_dropdown`` 日志，
      不计点击次数）。
    * 弹窗打开期间只有 ``popup_apply`` / ``popup_cancel`` 可激活；主窗口目标与输入框
      一律抛 :class:`InvalidActionError`（UI 侧同时由 ``grab_set`` 阻塞）。
    * 弹窗可通过 Esc / 关闭按钮取消：:meth:`dismiss_dialog` 不增加任何 click_count，
      仅置 ``dialog_result = "cancelled"`` 并记录一条 ``action = "dismiss_dialog"`` 日志。
    """

    def __init__(self, seed: int = DEFAULT_SEED) -> None:
        self.seed = int(seed)
        self._state = initial_state(self.seed)

    # -- 读取 --------------------------------------------------------------
    @property
    def state(self) -> dict:
        return copy.deepcopy(self._state)

    def snapshot(self) -> dict:
        return copy.deepcopy(self._state)

    to_dict = snapshot

    # -- 内部工具 ----------------------------------------------------------
    def _data_snapshot(self) -> dict:
        st = self._state
        return {
            "entry_text": dict(st["entry_text"]),
            "checkboxes": dict(st["checkboxes"]),
            "selected_option": st["selected_option"],
        }

    def _refresh_dirty(self) -> None:
        st = self._state
        baseline = st["saved_snapshot"] if st["saved_snapshot"] is not None else _INITIAL_FORM
        st["dirty"] = self._data_snapshot() != baseline

    def _count(self, target_id: str) -> None:
        self._state["click_counts"][target_id] = int(self._state["click_counts"].get(target_id, 0)) + 1

    def _log(self, action: str, target: dict | None, **extra: Any) -> None:
        st = self._state
        seq = len(st["action_log"]) + 1
        if target is None:
            rec: dict[str, Any] = {
                "seq": seq,
                "action": action,
                "target_id": None,
                "kind": "dialog" if action == "dismiss_dialog" else "dropdown",
                "label": "取消弹窗（Esc/关闭按钮）" if action == "dismiss_dialog" else "关闭下拉菜单（点击菜单外）",
            }
        else:
            rec = {
                "seq": seq,
                "action": action,
                "target_id": target["id"],
                "kind": target["kind"],
                "label": target["label"],
            }
            if "role" in target:
                rec["role"] = target["role"]
        rec.update(extra)
        st["action_log"].append(rec)
        st["last_action"] = copy.deepcopy(rec)

    # -- 动作 --------------------------------------------------------------
    def activate(self, target_id: str, option: str | None = None) -> dict:
        """执行一次点击/激活，返回新状态副本。

        * 下拉触发按钮 ``dropdown_frequency``：切换 ``dropdown_open``（不接受 option）。
        * 选项目标 ``option_daily`` / ``option_weekly`` / ``option_never``：仅在菜单展开时
          可点，设置 ``selected_option`` 并关闭菜单。
        * 需要指定选项的旧式调用可用 ``activate("option_weekly")`` 或
          :meth:`select_option`。
        """
        target = TARGET_INDEX.get(target_id)
        if target is None:
            raise InvalidActionError(f"unknown target id: {target_id!r}")
        st = self._state
        dialog_open = bool(st["dialog_open"])
        if dialog_open and target_id not in POPUP_TARGET_IDS:
            raise InvalidActionError(
                f"dialog is open; only popup targets {sorted(POPUP_TARGET_IDS)} are clickable (got {target_id!r})"
            )
        if not dialog_open and target_id in POPUP_TARGET_IDS:
            raise InvalidActionError(f"popup target {target_id!r} is only clickable while the dialog is open")

        kind = target["kind"]
        role = target.get("role")

        if kind == "entry":
            raise InvalidActionError(f"{target_id!r} is an entry; use set_entry(target_id, text) / typing")

        if kind == "dropdown_option":
            if not st["dropdown_open"]:
                raise InvalidActionError("dropdown menu is not open; click the dropdown trigger (dropdown_frequency) first")
            if option is not None:
                raise InvalidActionError("dropdown_option takes no option argument; its value is fixed by the target id")
            value = target["value"]
            st["selected_option"] = value
            st["dropdown_open"] = False
            self._count(target_id)
            self._log("select_option", target, option=value)
            self._refresh_dirty()
            return self.snapshot()

        if kind == "dropdown":
            if option is not None:
                raise InvalidActionError(
                    f"dropdown trigger {target_id!r} takes no option; open it, then activate one of {DROPDOWN_OPTION_IDS}"
                )
            st["dropdown_open"] = not bool(st["dropdown_open"])
            self._count(target_id)
            self._log("click", target, menu_open=bool(st["dropdown_open"]))
            return self.snapshot()

        if st["dropdown_open"]:
            raise InvalidActionError(
                f"dropdown menu is open; only {list(DROPDOWN_OPTION_IDS)} are clickable (got {target_id!r}); close the menu first"
            )

        if kind == "checkbox":
            field = target["expected"]["state_key"].split(".", 1)[1]
            st["checkboxes"][field] = not bool(st["checkboxes"][field])
            self._count(target_id)
            self._log("click", target, checked=bool(st["checkboxes"][field]))
            self._refresh_dirty()
            return self.snapshot()

        # 其余全部是按钮/图标/链接（含 popup_button）。
        if role == "open_dialog":
            self._count(target_id)
            st["dialog_open"] = True
            self._log("click", target)
            return self.snapshot()

        if role in ("apply", "cancel"):
            result = "applied" if role == "apply" else "cancelled"
            self._count(target_id)
            st["dialog_open"] = False
            st["dialog_result"] = result
            self._log("click", target)
            return self.snapshot()

        if role == "save":
            self._count(target_id)
            st["saved_snapshot"] = copy.deepcopy(self._data_snapshot())
            st["dirty"] = False
            self._log("click", target)
            return self.snapshot()

        if role == "reset":
            self._count(target_id)
            st["reset_count"] = int(st["reset_count"]) + 1
            st["entry_text"] = dict(_INITIAL_FORM["entry_text"])
            st["checkboxes"] = dict(_INITIAL_FORM["checkboxes"])
            st["selected_option"] = _INITIAL_FORM["selected_option"]
            st["dropdown_open"] = False
            st["dialog_open"] = False
            st["dialog_result"] = None
            # click_counts / action_log / reset_count / saved_snapshot 保留。
            self._log("click", target)
            self._refresh_dirty()
            return self.snapshot()

        # icon / icon_label / text_button / link / 确认提交
        self._count(target_id)
        self._log("click", target)
        return self.snapshot()

    def set_entry(self, target_id: str, text: str) -> dict:
        """修改输入框内容（模拟键入 / 粘贴）；不写 action_log，但更新 dirty。"""
        target = TARGET_INDEX.get(target_id)
        if target is None:
            raise InvalidActionError(f"unknown target id: {target_id!r}")
        if target["kind"] != "entry":
            raise InvalidActionError(f"{target_id!r} is not an entry target")
        if self._state["dialog_open"]:
            raise InvalidActionError("dialog is open; entries are not editable")
        if self._state["dropdown_open"]:
            raise InvalidActionError("dropdown menu is open; close it before editing entries")
        if not isinstance(text, str):
            raise InvalidActionError("entry text must be a str")
        text = text.replace("\r", " ").replace("\n", " ")  # 单行输入框
        field = target["expected"]["state_key"].split(".", 1)[1]
        if self._state["entry_text"][field] == text:
            return self.snapshot()
        self._state["entry_text"][field] = text
        self._refresh_dirty()
        return self.snapshot()

    def select_option(self, option: str) -> dict:
        """便捷方法：展开下拉（若尚未展开）并选择 ``option``，等价于两次真实点击。"""
        if option not in DROPDOWN_VALUE_TO_ID:
            raise InvalidActionError(f"invalid dropdown option {option!r}; expected one of {DROPDOWN_OPTIONS}")
        if not self._state["dropdown_open"]:
            self.activate(DROPDOWN_ID)
        return self.activate(DROPDOWN_VALUE_TO_ID[option])

    def close_dropdown(self) -> dict:
        """点击菜单外区域 / 按 Esc 关闭下拉浮层：不计任何 click_count，记 ``close_dropdown`` 日志。"""
        if not self._state["dropdown_open"]:
            raise InvalidActionError("dropdown menu is not open")
        self._state["dropdown_open"] = False
        self._log("close_dropdown", None)
        return self.snapshot()

    def dismiss_dialog(self) -> dict:
        """Esc / 标题栏关闭按钮取消弹窗：不计任何 click_count。"""
        if not self._state["dialog_open"]:
            raise InvalidActionError("no dialog is open")
        self._state["dialog_open"] = False
        self._state["dialog_result"] = "cancelled"
        self._log("dismiss_dialog", None)
        return self.snapshot()


def replay_reference_actions(model: GalleryModel, actions: Iterable[dict]) -> dict:
    """按任务里的 ``reference_actions`` 驱动模型（自检 / 测试 / 参考解，不用于 UI）。"""
    for step in actions:
        do = step.get("do")
        if do == "activate":
            model.activate(step["target"], option=step.get("option"))
        elif do == "set_entry":
            model.set_entry(step["target"], step["text"])
        elif do == "dismiss_dialog":
            model.dismiss_dialog()
        else:
            raise GalleryError(f"unknown reference action: {do!r}")
    return model.snapshot()


def saved_document(state: dict, seed: int) -> dict:
    """由已保存状态构造 saved.json 文档（schema ``luozi.ui_gallery.saved/v1``）。"""
    snap = state.get("saved_snapshot")
    if not isinstance(snap, dict):
        raise GalleryError("state has no saved_snapshot; click 保存 first")
    return {
        "schema": SCHEMA_SAVED,
        "benchmark": BENCHMARK_NAME,
        "seed": int(seed),
        "entry_text": copy.deepcopy(snap["entry_text"]),
        "checkboxes": copy.deepcopy(snap["checkboxes"]),
        "selected_option": snap["selected_option"],
    }


# ---------------------------------------------------------------------------
# 参考多步任务 + 纯评测
# ---------------------------------------------------------------------------

TASKS: list[dict[str, Any]] = [
    {
        "id": "single_icon",
        "difficulty": "single_step",
        "instruction": "点击红色圆形图标。",
        "checks": [{"path": "click_counts.icon_red_circle", "op": ">=", "value": 1}],
        "reference_actions": [{"do": "activate", "target": "icon_red_circle"}],
    },
    {
        "id": "single_link",
        "difficulty": "single_step",
        "instruction": "点击“隐私政策”链接。",
        "checks": [{"path": "click_counts.link_privacy", "op": ">=", "value": 1}],
        "reference_actions": [{"do": "activate", "target": "link_privacy"}],
    },
    {
        "id": "dialog_apply",
        "difficulty": "multi_step",
        "instruction": "点击“打开确认对话框”，然后在弹窗中点击“应用”。",
        "checks": [
            {"path": "click_counts.btn_open_dialog", "op": ">=", "value": 1},
            {"path": "click_counts.popup_apply", "op": ">=", "value": 1},
            {"path": "dialog_result", "op": "==", "value": "applied"},
            {"path": "dialog_open", "op": "==", "value": False},
        ],
        "reference_actions": [
            {"do": "activate", "target": "btn_open_dialog"},
            {"do": "activate", "target": "popup_apply"},
        ],
    },
    {
        "id": "form_save",
        "difficulty": "multi_step",
        "instruction": "在“备注”输入框输入“落子”，勾选“自动备份”，把“通知频率”选为“每周”，然后点击“保存”。",
        "checks": [
            {"path": "entry_text.note", "op": "==", "value": "落子"},
            {"path": "checkboxes.auto_backup", "op": "==", "value": True},
            {"path": "selected_option", "op": "==", "value": "每周"},
            {"path": "saved_snapshot.entry_text.note", "op": "==", "value": "落子"},
            {"path": "saved_snapshot.checkboxes.auto_backup", "op": "==", "value": True},
            {"path": "saved_snapshot.selected_option", "op": "==", "value": "每周"},
            {"path": "click_counts.btn_save", "op": ">=", "value": 1},
            {"path": "click_counts.dropdown_frequency", "op": ">=", "value": 1},
            {"path": "click_counts.option_weekly", "op": ">=", "value": 1},
            {"path": "dirty", "op": "==", "value": False},
        ],
        "artifact": "saved.json",
        "reference_actions": [
            {"do": "set_entry", "target": "entry_note", "text": "落子"},
            {"do": "activate", "target": "checkbox_auto_backup"},
            {"do": "activate", "target": "dropdown_frequency"},
            {"do": "activate", "target": "option_weekly"},
            {"do": "activate", "target": "btn_save"},
        ],
    },
    {
        "id": "cancel_recovery",
        "difficulty": "recovery",
        "instruction": "点击“打开确认对话框”后点击“取消”，再点击“重置”恢复空表单。",
        "checks": [
            {"path": "click_counts.btn_open_dialog", "op": ">=", "value": 1},
            {"path": "click_counts.popup_cancel", "op": ">=", "value": 1},
            {"path": "dialog_open", "op": "==", "value": False},
            {"path": "reset_count", "op": ">=", "value": 1},
            {"path": "entry_text.note", "op": "==", "value": ""},
            {"path": "entry_text.search", "op": "==", "value": ""},
            {"path": "checkboxes.notify", "op": "==", "value": False},
            {"path": "checkboxes.auto_backup", "op": "==", "value": False},
            {"path": "checkboxes.show_hints", "op": "==", "value": False},
            {"path": "selected_option", "op": "==", "value": None},
            {"path": "dirty", "op": "==", "value": False},
        ],
        "reference_actions": [
            {"do": "activate", "target": "btn_open_dialog"},
            {"do": "activate", "target": "popup_cancel"},
            {"do": "activate", "target": "btn_reset"},
        ],
    },
    {
        "id": "edit_reset_recover",
        "difficulty": "recovery",
        "instruction": "在“搜索”输入框输入“旧内容”，点击“重置”，再在“搜索”输入框输入“视觉基准”，最后点击“确认提交”。",
        "checks": [
            {"path": "entry_text.search", "op": "==", "value": "视觉基准"},
            {"path": "reset_count", "op": ">=", "value": 1},
            {"path": "click_counts.btn_reset", "op": ">=", "value": 1},
            {"path": "click_counts.btn_confirm", "op": ">=", "value": 1},
            {"path": "dirty", "op": "==", "value": True},
        ],
        "reference_actions": [
            {"do": "set_entry", "target": "entry_search", "text": "旧内容"},
            {"do": "activate", "target": "btn_reset"},
            {"do": "set_entry", "target": "entry_search", "text": "视觉基准"},
            {"do": "activate", "target": "btn_confirm"},
        ],
    },
]
TASKS_BY_ID: dict[str, dict[str, Any]] = {t["id"]: t for t in TASKS}


def evaluate_task(state: dict, task: str | dict) -> bool:
    """对 ``state.json`` 的快照纯函数判定任务是否成功（全部 check 通过才算）。

    支持操作：``==`` / ``!=`` / ``>=`` / ``in`` / ``not_in``。路径缺失视为失败。
    """
    spec = TASKS_BY_ID[task] if isinstance(task, str) else task
    for check in spec["checks"]:
        actual = get_state_path(state, check["path"])
        if actual is _MISSING:
            return False
        op = check.get("op", "==")
        expected = check.get("value")
        if op == "==":
            if actual != expected:
                return False
        elif op == "!=":
            if actual == expected:
                return False
        elif op == ">=":
            if isinstance(actual, bool) or not isinstance(actual, (int, float)) or actual < expected:
                return False
        elif op == "in":
            if actual not in expected:
                return False
        elif op == "not_in":
            if actual in expected:
                return False
        else:
            raise GalleryError(f"unknown task check op {op!r}")
    return True


def evaluate_tasks(state: dict) -> dict[str, bool]:
    """返回 ``{task_id: success}``。"""
    return {t["id"]: evaluate_task(state, t) for t in TASKS}


# ---------------------------------------------------------------------------
# 布局自检 / groundtruth
# ---------------------------------------------------------------------------


def layout_checks(layout: dict) -> list[str]:
    """检查布局与 groundtruth 的完整性；返回问题列表（空列表 = 通过）。

    不依赖 Tk，可在 headless 下运行。检查项：目标数 >=24、id 唯一、bbox 为 4 个
    正整数、bbox 不越界、bbox 两两不重叠、center == bbox 几何中心、expected.state_key
    存在于初始 state、count_key 合法、entry 的 input_bbox 在 target bbox 内、弹窗目标
    合法且互不重叠、popup 目标不与主窗口目标重复等。
    """
    problems: list[str] = []
    win = layout.get("window") or {}
    width, height = win.get("width"), win.get("height")
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        return [f"window size invalid: {width!r}x{height!r}"]
    targets = layout.get("targets") or []
    if len(targets) < MIN_STATIC_TARGETS:
        problems.append(f"only {len(targets)} static targets; need >= {MIN_STATIC_TARGETS}")

    state0 = initial_state(layout.get("seed", DEFAULT_SEED))
    seen: set[str] = set()
    rects: list[tuple[str, Sequence[int]]] = []

    def check_bbox(t: dict, bw: int, bh: int, scope: str) -> Sequence[int] | None:
        tid = t.get("id")
        bbox = t.get("bbox")
        if not (
            isinstance(bbox, (list, tuple))
            and len(bbox) == 4
            and all(isinstance(v, int) and not isinstance(v, bool) for v in bbox)
        ):
            problems.append(f"{scope} {tid}: bbox must be 4 ints, got {bbox!r}")
            return None
        x, y, w, h = bbox
        if w <= 0 or h <= 0:
            problems.append(f"{scope} {tid}: non-positive bbox size {bbox!r}")
            return None
        if x < 0 or y < 0 or x + w > bw or y + h > bh:
            problems.append(f"{scope} {tid}: bbox {list(bbox)} out of bounds {bw}x{bh}")
        center = t.get("center")
        if not (isinstance(center, (list, tuple)) and len(center) == 2):
            problems.append(f"{scope} {tid}: center must be [x, y], got {center!r}")
        else:
            ex, ey = x + w / 2.0, y + h / 2.0
            if abs(float(center[0]) - ex) > 1e-9 or abs(float(center[1]) - ey) > 1e-9:
                problems.append(f"{scope} {tid}: center {center!r} != bbox center [{ex}, {ey}]")
        return bbox

    def check_common(t: dict, scope: str) -> None:
        tid = t.get("id")
        if not isinstance(tid, str) or not tid:
            problems.append(f"{scope}: target without valid id: {t!r}")
            return
        if tid in seen:
            problems.append(f"duplicate target id: {tid}")
        seen.add(tid)
        kind = t.get("kind")
        if kind not in ALLOWED_KINDS:
            problems.append(f"target {tid}: unknown kind {kind!r}")
        if not isinstance(t.get("label"), str) or not t.get("label"):
            problems.append(f"target {tid}: missing label")
        if not isinstance(t.get("visible_text"), str):
            problems.append(f"target {tid}: visible_text must be a string (may be empty)")
        exp = t.get("expected")
        if not isinstance(exp, dict):
            problems.append(f"target {tid}: missing expected dict")
        else:
            sk = exp.get("state_key")
            if not isinstance(sk, str) or not sk:
                problems.append(f"target {tid}: expected.state_key missing")
            elif get_state_path(state0, sk) is _MISSING:
                problems.append(f"target {tid}: expected.state_key {sk!r} not found in initial state")
            if kind == "dropdown":
                opts = t.get("options")
                if not isinstance(opts, list) or not opts:
                    problems.append(f"dropdown {tid}: options missing")
                elif exp.get("action") != "click" or exp.get("effect") != "toggle_menu":
                    problems.append(f"dropdown {tid}: expected must be click/toggle_menu on dropdown_open")
                elif list(exp.get("options") or []) != list(opts):
                    problems.append(f"dropdown {tid}: expected.options != target.options")
                elif exp.get("state_key") != "dropdown_open":
                    problems.append(f"dropdown {tid}: expected.state_key must be dropdown_open")
            if kind == "popup_button" and exp.get("result") not in ("applied", "cancelled"):
                problems.append(f"popup target {tid}: expected.result must be applied/cancelled")
            if kind == "dropdown_option":
                if exp.get("action") != "click" or exp.get("effect") != "select_option":
                    problems.append(f"dropdown option {tid}: expected must be click/select_option")
                elif exp.get("state_key") != "selected_option":
                    problems.append(f"dropdown option {tid}: expected.state_key must be selected_option")
                elif not isinstance(t.get("value"), str) or exp.get("value") != t.get("value"):
                    problems.append(f"dropdown option {tid}: value/expected.value mismatch")
                if not t.get("visible_when"):
                    problems.append(f"dropdown option {tid}: missing visible_when")
        if kind != "entry":
            ck = t.get("count_key")
            if not isinstance(ck, str):
                problems.append(f"target {tid}: missing count_key")
            elif get_state_path(state0, ck) is _MISSING:
                problems.append(f"target {tid}: count_key {ck!r} not found in initial state")
            elif ck != f"click_counts.{tid}":
                problems.append(f"target {tid}: count_key {ck!r} should be click_counts.{tid}")
        else:
            if "count_key" in t:
                problems.append(f"entry {tid}: entries must not have a count_key")
            if not isinstance(t.get("caption"), str) or not t.get("caption"):
                problems.append(f"entry {tid}: caption missing")
            ib = t.get("input_bbox")
            tb = t.get("bbox")
            ib_ok = (
                isinstance(ib, (list, tuple))
                and len(ib) == 4
                and all(isinstance(v, int) and not isinstance(v, bool) for v in ib)
            )
            if not ib_ok:
                problems.append(f"entry {tid}: input_bbox must be 4 ints")
            if ib_ok and isinstance(tb, (list, tuple)) and len(tb) == 4:
                if not _rect_contains(tb, ib):
                    problems.append(f"entry {tid}: input_bbox {list(ib)} not inside bbox {list(tb)}")
                ic = t.get("input_center")
                if not (isinstance(ic, (list, tuple)) and len(ic) == 2) or abs(ic[0] - (ib[0] + ib[2] / 2.0)) > 1e-9 or abs(ic[1] - (ib[1] + ib[3] / 2.0)) > 1e-9:
                    problems.append(f"entry {tid}: input_center does not match input_bbox center")
                if not (tb[0] <= (ib[0] + ib[2] / 2.0) <= tb[0] + tb[2] and tb[1] <= (ib[1] + ib[3] / 2.0) <= tb[1] + tb[3]):
                    problems.append(f"entry {tid}: bbox center is not inside the input field (grounding center should focus the entry)")

    for t in targets:
        check_common(t, "target")
        bbox = check_bbox(t, width, height, "target")
        if bbox is not None:
            rects.append((str(t.get("id")), bbox))
    _check_overlaps(rects, "static", problems)

    # --- 下拉菜单浮层（与静态目标有意重叠：展开时盖在下方控件上；仅检查菜单自身） ---
    dd_menu = layout.get("dropdown_menu") or {}
    dd_targets = dd_menu.get("targets") or []
    dd_owner = next((t for t in targets if t.get("id") == DROPDOWN_ID), None)
    if dd_owner is None:
        problems.append(f"dropdown_menu: owner target {DROPDOWN_ID!r} missing from static targets")
    if len(dd_targets) != len(DROPDOWN_OPTION_SPECS):
        problems.append(f"dropdown_menu: expected {len(DROPDOWN_OPTION_SPECS)} option targets, got {len(dd_targets)}")
    dd_panel = dd_menu.get("panel_bbox")
    if not (
        isinstance(dd_panel, (list, tuple))
        and len(dd_panel) == 4
        and all(isinstance(v, int) and not isinstance(v, bool) for v in dd_panel)
    ):
        problems.append(f"dropdown_menu: panel_bbox must be 4 ints, got {dd_panel!r}")
    else:
        px, py, pw_, ph_ = dd_panel
        if px < 0 or py < 0 or px + pw_ > width or py + ph_ > height:
            problems.append(f"dropdown_menu: panel_bbox {list(dd_panel)} out of bounds {width}x{height}")
    dd_rects: list[tuple[str, Sequence[int]]] = []
    dd_values: list[str] = []
    for t in dd_targets:
        check_common(t, "dropdown_option")
        if t.get("kind") != "dropdown_option":
            problems.append(f"dropdown option {t.get('id')}: kind must be dropdown_option")
        bbox = check_bbox(t, width, height, "dropdown_option")
        if bbox is not None:
            dd_rects.append((str(t.get("id")), bbox))
            if isinstance(dd_panel, (list, tuple)) and len(dd_panel) == 4 and not _rect_contains(dd_panel, bbox):
                problems.append(f"dropdown option {t.get('id')}: bbox {list(bbox)} not inside menu panel {list(dd_panel)}")
            elif isinstance(dd_panel, (list, tuple)) and len(dd_panel) == 4 and not (dd_panel[1] <= bbox[1] and bbox[1] + bbox[3] <= dd_panel[1] + dd_panel[3]):
                problems.append(f"dropdown option {t.get('id')}: row outside menu panel vertically")
        dd_values.append(t.get("value"))
    _check_overlaps(dd_rects, "dropdown", problems)
    if dd_owner is not None and dd_values:
        if sorted(v for v in dd_values if isinstance(v, str)) != sorted(dd_owner.get("options") or []):
            problems.append(f"dropdown_menu: option values {dd_values!r} != trigger options {dd_owner.get('options')!r}")
    if dd_menu.get("visible_when") != {"dropdown_open": True}:
        problems.append("dropdown_menu: visible_when must be {'dropdown_open': True}")

    popup = layout.get("popup") or {}
    pw, ph = popup.get("width"), popup.get("height")
    if not isinstance(pw, int) or not isinstance(ph, int) or pw <= 0 or ph <= 0:
        problems.append(f"popup size invalid: {pw!r}x{ph!r}")
        return problems
    popup_targets = popup.get("targets") or []
    if not popup_targets:
        problems.append("popup has no targets")
    pop_rects: list[tuple[str, Sequence[int]]] = []
    for t in popup_targets:
        check_common(t, "popup_target")
        if t.get("kind") != "popup_button":
            problems.append(f"popup target {t.get('id')}: kind must be popup_button")
        if not t.get("visible_when"):
            problems.append(f"popup target {t.get('id')}: missing visible_when")
        bbox = check_bbox(t, pw, ph, "popup_target")
        if bbox is not None:
            pop_rects.append((str(t.get("id")), bbox))
    _check_overlaps(pop_rects, "popup", problems)
    return problems


def _check_overlaps(rects: Sequence[tuple[str, Sequence[int]]], scope: str, problems: list[str]) -> None:
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            id_a, a = rects[i]
            id_b, b = rects[j]
            if _rects_overlap(a, b):
                problems.append(f"{scope} targets overlap: {id_a} {list(a)} <-> {id_b} {list(b)}")


def build_groundtruth(layout: dict, client_origin: Sequence[int] | None = None) -> dict:
    """由布局 + 运行时的客户区屏幕原点构造 groundtruth.json 文档。

    ``client_origin=None`` 时（--list-groundtruth / 纯逻辑）所有 ``screen_*`` 为 null。
    传入 ``(sx, sy)`` 时，主窗口目标的 ``screen_bbox/screen_center`` = 客户区坐标 + 原点。
    popup 的 screen 字段始终先为 null，由 :func:`attach_popup_origin` 在弹窗打开时回填。
    """
    window = layout["window"]
    origin = [int(client_origin[0]), int(client_origin[1])] if client_origin is not None else None
    targets_out: list[dict[str, Any]] = []
    for t in layout["targets"]:
        item = copy.deepcopy(t)
        x, y, w, h = item["bbox"]
        if origin is not None:
            item["screen_bbox"] = [origin[0] + x, origin[1] + y, w, h]
            item["screen_center"] = [origin[0] + item["center"][0], origin[1] + item["center"][1]]
        else:
            item["screen_bbox"] = None
            item["screen_center"] = None
        targets_out.append(item)

    # 下拉菜单浮层：bbox 相对主窗口客户区，与静态目标一样直接加原点得到 screen_*。
    dd_menu = copy.deepcopy(layout["dropdown_menu"])
    px, py, pw_, ph_ = dd_menu["panel_bbox"]
    dd_menu["screen_panel_bbox"] = [origin[0] + px, origin[1] + py, pw_, ph_] if origin is not None else None
    for t in dd_menu["targets"]:
        x, y, w, h = t["bbox"]
        if origin is not None:
            t["screen_bbox"] = [origin[0] + x, origin[1] + y, w, h]
            t["screen_center"] = [origin[0] + t["center"][0], origin[1] + t["center"][1]]
        else:
            t["screen_bbox"] = None
            t["screen_center"] = None

    popup = copy.deepcopy(layout["popup"])
    popup["client_origin_on_screen"] = None
    for t in popup["targets"]:
        t["screen_bbox"] = None
        t["screen_center"] = None

    kinds: dict[str, int] = {}
    for t in targets_out + dd_menu["targets"] + popup["targets"]:
        kinds[t["kind"]] = kinds.get(t["kind"], 0) + 1

    return {
        "schema": SCHEMA_GROUNDTRUTH,
        "benchmark": BENCHMARK_NAME,
        "version": BENCHMARK_VERSION,
        "seed": int(layout["seed"]),
        "generated_by": "luozi/benchmarks/ui_gallery.py",
        "coordinate_space": "window_client_px",
        "coordinate_note": (
            "targets[*].bbox=[x,y,w,h] 与 center=[cx,cy] 相对靶场窗口客户区左上角，单位为物理像素；"
            "运行时 window.client_origin_on_screen=[sx,sy] 为客户区左上角的屏幕坐标，"
            "screen_bbox/screen_center = 客户区坐标 + 该原点。popup.targets[*].bbox/center 相对"
            "弹窗客户区；popup 的 screen_* 与 popup.client_origin_on_screen 在弹窗首次打开时由运行时"
            "实测回填。弹窗打开期间主窗口被模态阻塞，只应操作 popup.targets。"
            "dropdown_menu.targets[*] 是画在主窗口内的下拉浮层选项，bbox/center 同为主窗口客户区坐标，"
            "仅 dropdown_open=true 时可见可点；展开时浮层会遮住下方部分静态控件，只应操作 dropdown_menu.targets。"
        ),
        "window": {
            "width": window["width"],
            "height": window["height"],
            "design_width": layout["design"]["width"],
            "design_height": layout["design"]["height"],
            "scale": window["scale"],
            "client_origin_on_screen": origin,
        },
        "targets": targets_out,
        "dropdown_menu": dd_menu,
        "popup": popup,
        "tasks": copy.deepcopy(TASKS),
        "slot_order": copy.deepcopy(layout.get("slot_order", {})),
        "summary": {
            "static_target_count": len(targets_out),
            "dropdown_option_count": len(dd_menu["targets"]),
            "popup_target_count": len(popup["targets"]),
            "total_target_count": len(targets_out) + len(dd_menu["targets"]) + len(popup["targets"]),
            "kinds": kinds,
        },
    }


def attach_popup_origin(groundtruth: dict, popup_origin: Sequence[int]) -> dict:
    """返回新 groundtruth：填入弹窗客户区的屏幕原点并回填 popup screen_* 字段。"""
    gt = copy.deepcopy(groundtruth)
    ox, oy = int(popup_origin[0]), int(popup_origin[1])
    gt["popup"]["client_origin_on_screen"] = [ox, oy]
    for t in gt["popup"]["targets"]:
        x, y, w, h = t["bbox"]
        t["screen_bbox"] = [ox + x, oy + y, w, h]
        t["screen_center"] = [ox + float(t["center"][0]), oy + float(t["center"][1])]
    return gt


# ---------------------------------------------------------------------------
# Headless 自检（--self-test）
# ---------------------------------------------------------------------------


def run_self_test(
    seed: int = DEFAULT_SEED,
    sizes: Sequence[tuple[int, int]] = ((1000, 620), (1200, 760), (800, 500)),
) -> dict:
    """不创建任何 Tk 窗口的自检：布局、groundtruth、状态机、任务参考解全部验证。"""
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    base_layout: dict | None = None
    for (w, h) in sizes:
        for s in (seed, seed + 1):
            layout = build_layout(s, w, h)
            problems = layout_checks(layout)
            check(
                f"layout_{w}x{h}_seed{s}",
                not problems,
                "ok" if not problems else "; ".join(problems[:6]),
            )
            if (w, h) == (DESIGN_WIDTH, DESIGN_HEIGHT) and s == seed:
                base_layout = layout
    assert base_layout is not None
    layout = base_layout
    targets = layout["targets"]
    dd_targets = layout["dropdown_menu"]["targets"]
    check(
        "target_count",
        len(targets) >= MIN_STATIC_TARGETS and len(dd_targets) == 3 and len(layout["popup"]["targets"]) >= 1,
        f"static={len(targets)} dropdown_options={len(dd_targets)} popup={len(layout['popup']['targets'])}",
    )
    check(
        "kinds_present",
        {"icon", "icon_label", "text_button", "link", "entry", "checkbox", "dropdown", "dropdown_option", "popup_button"}
        <= {t["kind"] for t in targets + dd_targets + layout["popup"]["targets"]},
        "all required control kinds present",
    )

    again = build_layout(seed, DESIGN_WIDTH, DESIGN_HEIGHT)
    check("seed_reproducible", again == layout, "same seed -> identical layout")
    sig = lambda lay: tuple((t["id"], tuple(t["bbox"])) for t in lay["targets"])
    other = None
    for delta in range(1, 8):
        cand = build_layout(seed + delta, DESIGN_WIDTH, DESIGN_HEIGHT)
        if sig(cand) != sig(layout):
            other = cand
            break
    check("seed_varies_layout", other is not None, "different seed changes at least one bbox")

    # groundtruth 映射
    gt = build_groundtruth(layout, (100, 50))
    gt_ok = True
    detail = "screen = client + origin"
    for t in gt["targets"]:
        x, y, w, h = t["bbox"]
        if t["screen_bbox"] != [100 + x, 50 + y, w, h] or t["screen_center"] != [100 + t["center"][0], 50 + t["center"][1]]:
            gt_ok = False
            detail = f"bad mapping for {t['id']}"
            break
    check("groundtruth_screen_mapping", gt_ok, detail)
    dd_ok = True
    for t in gt["dropdown_menu"]["targets"]:
        x, y, w, h = t["bbox"]
        if t["screen_bbox"] != [100 + x, 50 + y, w, h] or t["screen_center"] != [100 + t["center"][0], 50 + t["center"][1]]:
            dd_ok = False
    check("dropdown_menu_screen_mapping", dd_ok, "dropdown options use main-window client + origin")
    static_gt = build_groundtruth(layout)
    check(
        "groundtruth_list_mode_nulls",
        static_gt["window"]["client_origin_on_screen"] is None
        and all(t["screen_bbox"] is None and t["screen_center"] is None for t in static_gt["targets"])
        and all(t["screen_bbox"] is None and t["screen_center"] is None for t in static_gt["dropdown_menu"]["targets"])
        and all(t["screen_bbox"] is None and t["screen_center"] is None for t in static_gt["popup"]["targets"]),
        "no runtime origin -> screen fields null",
    )
    gt_popup = attach_popup_origin(gt, (700, 420))
    popup_ok = all(
        t["screen_bbox"] == [700 + t["bbox"][0], 420 + t["bbox"][1], t["bbox"][2], t["bbox"][3]]
        for t in gt_popup["popup"]["targets"]
    ) and gt_popup["popup"]["client_origin_on_screen"] == [700, 420]
    check("popup_screen_mapping", popup_ok, "popup screen = popup client + origin")
    try:
        json.dumps(gt, ensure_ascii=False)
        json.dumps(initial_state(seed), ensure_ascii=False)
        json_ok = True
    except (TypeError, ValueError) as exc:  # pragma: no cover
        json_ok = False
        detail = str(exc)
    check("json_serializable", json_ok, "groundtruth + state serialize")

    # 状态机基础
    m = GalleryModel(seed)
    s0 = m.state
    check(
        "initial_state_shape",
        s0["schema"] == SCHEMA_STATE
        and s0["dirty"] is False
        and s0["dialog_open"] is False
        and s0["dropdown_open"] is False
        and s0["saved_snapshot"] is None
        and s0["reset_count"] == 0
        and set(s0["click_counts"]) == set(CLICKABLE_TARGET_IDS),
        f"click_counts={len(s0['click_counts'])} entries",
    )
    check("entry_ids_have_no_count", all(tid not in s0["click_counts"] for tid in ENTRY_TARGET_IDS), "entries excluded from click_counts")

    ok = True
    try:
        m.activate("icon_red_circle")
        m.activate("icon_red_circle")
        st = m.state
        ok = st["click_counts"]["icon_red_circle"] == 2 and st["dirty"] is False and st["last_action"]["target_id"] == "icon_red_circle"
    except InvalidActionError:
        ok = False
    check("click_increments_count", ok, "icon clicked twice -> count 2")

    ok = True
    try:
        m = GalleryModel(seed)
        m.set_entry("entry_note", "落子")
        st = m.state
        ok = st["entry_text"]["note"] == "落子" and st["dirty"] is True and len(st["action_log"]) == 0
        m.set_entry("entry_note", "落子")
        ok = ok and m.state["dirty"] is True
    except InvalidActionError:
        ok = False
    check("entry_text_and_dirty", ok, "typing updates entry_text + dirty, not action_log")

    ok = True
    try:
        m = GalleryModel(seed)
        m.activate("checkbox_notify")
        on = m.state["checkboxes"]["notify"]
        m.activate("checkbox_notify")
        st = m.state
        ok = on is True and st["checkboxes"]["notify"] is False and st["click_counts"]["checkbox_notify"] == 2
    except InvalidActionError:
        ok = False
    check("checkbox_toggle", ok, "toggle twice -> off, click count 2")

    ok = True
    bad_rejected = False
    try:
        m = GalleryModel(seed)
        try:
            m.activate("option_weekly")  # 菜单未展开
        except InvalidActionError:
            bad_rejected = True
        m.activate(DROPDOWN_ID)  # 展开
        opened = m.state["dropdown_open"] is True
        try:
            m.activate("checkbox_notify")  # 菜单展开时其他目标应被阻塞
        except InvalidActionError:
            menu_blocked = True
        else:
            menu_blocked = False
        m.activate("option_weekly")  # 选择 -> 关闭
        st = m.state
        ok = (
            bad_rejected
            and opened
            and menu_blocked
            and st["selected_option"] == "每周"
            and st["dropdown_open"] is False
            and st["click_counts"][DROPDOWN_ID] == 1
            and st["click_counts"]["option_weekly"] == 1
            and st["dirty"] is True
        )
        m2 = GalleryModel(seed)
        m2.select_option("每天")  # 便捷方法：展开 + 选择
        ok = ok and m2.state["selected_option"] == "每天" and m2.state["dropdown_open"] is False and m2.state["click_counts"][DROPDOWN_ID] == 1
    except InvalidActionError:
        ok = False
    check("dropdown_select", ok, "options blocked until menu open; open -> option -> selected + closed; helper works")

    ok = True
    try:
        m = GalleryModel(seed)
        m.set_entry("entry_note", "abc")
        m.activate("btn_save")
        st = m.state
        ok = st["saved_snapshot"] is not None and st["saved_snapshot"]["entry_text"]["note"] == "abc" and st["dirty"] is False
        doc = saved_document(st, seed)
        ok = ok and doc["schema"] == SCHEMA_SAVED and doc["entry_text"]["note"] == "abc"
        m.set_entry("entry_note", "abcd")
        ok = ok and m.state["dirty"] is True and m.state["saved_snapshot"]["entry_text"]["note"] == "abc"
        m.activate("btn_reset")
        st2 = m.state
        ok = (
            ok
            and st2["entry_text"]["note"] == ""
            and st2["reset_count"] == 1
            and st2["click_counts"]["btn_save"] == 1
            and st2["click_counts"]["btn_reset"] == 1
            and st2["saved_snapshot"]["entry_text"]["note"] == "abc"
            and st2["dirty"] is True
        )
    except (InvalidActionError, GalleryError):
        ok = False
    check("save_dirty_reset_semantics", ok, "save snapshot; edit -> dirty; reset keeps history/saved snapshot")

    ok = True
    blocked = []
    try:
        m = GalleryModel(seed)
        closed_popup_blocked = False
        try:
            m.activate("popup_apply")
        except InvalidActionError:
            closed_popup_blocked = True
        m.activate("btn_open_dialog")
        for attempt in (
            lambda: m.activate("icon_red_circle"),
            lambda: m.set_entry("entry_note", "x"),
            lambda: m.activate("btn_save"),
        ):
            try:
                attempt()
            except InvalidActionError:
                blocked.append(True)
        m.activate("popup_apply")
        st = m.state
        ok = (
            closed_popup_blocked
            and blocked == [True, True, True]
            and st["dialog_open"] is False
            and st["dialog_result"] == "applied"
            and st["click_counts"]["popup_apply"] == 1
        )
        m2 = GalleryModel(seed)
        m2.activate("btn_open_dialog")
        m2.dismiss_dialog()
        ok = ok and m2.state["dialog_result"] == "cancelled" and m2.state["click_counts"]["popup_cancel"] == 0
    except InvalidActionError:
        ok = False
    check("dialog_modal_blocking", ok, "main targets/entries blocked while open; apply -> applied; dismiss -> cancelled")

    ok = True
    try:
        m = GalleryModel(seed)
        m.activate("btn_open_dialog")
        m.activate("popup_cancel")
        ok = m.state["dialog_result"] == "cancelled" and m.state["click_counts"]["popup_cancel"] == 1 and m.state["dialog_open"] is False
    except InvalidActionError:
        ok = True
    check("dialog_cancel", ok, "popup_cancel -> cancelled")

    # 参考任务可满足性
    init = initial_state(seed)
    for task in TASKS:
        check(f"task_{task['id']}_initially_false", evaluate_task(init, task) is False, "not satisfied before any action")
    for task in TASKS:
        m = GalleryModel(seed)
        try:
            replay_reference_actions(m, task["reference_actions"])
            final = m.state
            passed = evaluate_task(final, task)
            detail = "reference_actions satisfy task" if passed else f"checks failed: {final}"
        except (InvalidActionError, GalleryError) as exc:
            passed = False
            detail = f"{type(exc).__name__}: {exc}"
        check(f"task_{task['id']}_reference", passed, detail)

    failed = [c["name"] for c in checks if not c["ok"]]
    return {
        "ok": not failed,
        "seed": int(seed),
        "sizes": [list(sz) for sz in sizes],
        "targets": {
            "static": len(targets),
            "dropdown_options": len(dd_targets),
            "popup": len(layout["popup"]["targets"]),
            "total": len(targets) + len(dd_targets) + len(layout["popup"]["targets"]),
        },
        "checks": checks,
        "failed": failed,
    }


# ---------------------------------------------------------------------------
# Windows DPI 与文件工具
# ---------------------------------------------------------------------------


def enable_dpi_awareness() -> str:
    """在创建 Tk 根窗口之前声明 DPI 感知（返回实际采用/尝试的模式）。

    目标：Tk 坐标 = 屏幕物理像素 = 常规截图物理像素。失败/非 Windows 时安全降级。
    必须在 ``tk.Tk()`` 之前调用；不会在 import 时自动调用（避免影响调用方进程）。
    """
    if sys.platform != "win32":
        return "not-windows"
    try:
        user32 = ctypes.windll.user32
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (HANDLE)-4
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return "per-monitor-v2"
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return "per-monitor"
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
        return "system"
    except Exception:
        return "none"


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _parse_outer_xy(win: Any) -> tuple[int, int] | None:
    """从 ``win.geometry()``（如 ``1000x620+80+60``）解析窗口外框左上角坐标。"""
    try:
        g = str(win.geometry())
    except Exception:
        return None
    m = re.search(r"([+-]\d+)([+-]\d+)$", g)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


# ---------------------------------------------------------------------------
# Tkinter 渲染与交互（真实窗口）
# ---------------------------------------------------------------------------

PALETTE: dict[str, str] = {
    "bg": "#0b1220",
    "tile": "#141e32",
    "tile_border": "#2a3a57",
    "text": "#e8eefc",
    "muted": "#8ea2c0",
    "accent": "#2dd4bf",
    "link": "#7dd3fc",
    "link_underline": "#38bdf8",
}
BUTTON_STYLES: dict[str, tuple[str, str, str]] = {
    "tonal": ("#1c2c4a", "#3a5a8c", "#e6eeff"),
    "primary": ("#2563eb", "#60a5fa", "#ffffff"),
    "success": ("#0f9d78", "#34d399", "#031f18"),
    "ghost": ("#1b263c", "#3b4d6b", "#d7e2f4"),
    "warning": ("#2b2412", "#a17a1a", "#fcd34d"),
}


def _mix_hex(color_a: str, color_b: str, t: float) -> str:
    """在两个 #rrggbb 颜色间线性插值（用于图标底衬）。"""
    a = tuple(int(color_a[i : i + 2], 16) for i in (1, 3, 5))
    b = tuple(int(color_b[i : i + 2], 16) for i in (1, 3, 5))
    c = tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))
    return "#%02x%02x%02x" % c


def _regular_polygon(cx: float, cy: float, radius: float, sides: int, start_deg: float = -90.0) -> list[float]:
    pts: list[float] = []
    for i in range(sides):
        ang = math.radians(start_deg + i * 360.0 / sides)
        pts.extend([cx + radius * math.cos(ang), cy + radius * math.sin(ang)])
    return pts


def _star_points(cx: float, cy: float, outer: float, inner: float, points: int = 5) -> list[float]:
    pts: list[float] = []
    for i in range(points * 2):
        ang = -math.pi / 2.0 + i * math.pi / points
        r = outer if i % 2 == 0 else inner
        pts.extend([cx + r * math.cos(ang), cy + r * math.sin(ang)])
    return pts


class GalleryApp:
    """真实 Tk 窗口：只负责绘制 ``layout`` 并把交互转交给 :class:`GalleryModel`。"""

    def __init__(
        self,
        root: Any,
        layout: dict,
        out_dir: Path,
        *,
        topmost: bool = True,
        auto_close_after: float = 0.0,
        dpi_mode: str = "unknown",
    ) -> None:
        if tk is None:  # pragma: no cover
            raise GalleryError("tkinter is not available")
        self.root = root
        self.layout = layout
        self.seed = int(layout["seed"])
        self.out_dir = Path(out_dir)
        self.topmost = bool(topmost)
        self.auto_close_after = float(auto_close_after)
        self.dpi_mode = dpi_mode
        self.window = layout["window"]
        self.W = int(self.window["width"])
        self.H = int(self.window["height"])
        self.scale = float(self.window["scale"])
        self.ox = float(self.window["offset_x"])
        self.oy = float(self.window["offset_y"])
        self.targets_by_id: dict[str, dict] = {t["id"]: t for t in layout["targets"]}
        self.popup_targets_by_id: dict[str, dict] = {t["id"]: t for t in layout["popup"]["targets"]}
        self.model = GalleryModel(self.seed)

        self.gt_path = self.out_dir / "groundtruth.json"
        self.state_path = self.out_dir / "state.json"
        self.history_path = self.out_dir / "state_history.jsonl"
        self.saved_path = self.out_dir / "saved.json"

        self.groundtruth: dict = {}
        self._history_seq = 0
        self._syncing = False
        self._closed = False
        self._popup: Any = None
        self._popup_canvas: Any = None
        self._auto_close_job: Any = None
        self._focused_entry: str | None = None

        self.font_family = self._pick_font_family()
        self._font_cache: dict[tuple[int, str], Any] = {}

        self.canvas = tk.Canvas(
            root,
            width=self.W,
            height=self.H,
            bg=PALETTE["bg"],
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self.canvas.pack(fill="both", expand=True)

        self._entry_vars: dict[str, Any] = {}
        self._entry_widgets: dict[str, Any] = {}
        self._create_entries()

        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.bind("<Escape>", self._on_escape)

        self._sync_entry_widgets()
        self.render()

        origin = (int(root.winfo_rootx()), int(root.winfo_rooty()))
        self.groundtruth = build_groundtruth(layout, origin)
        self._write_groundtruth()
        try:
            self.history_path.write_text("", encoding="utf-8")
        except OSError as exc:
            print(f"ui_gallery: warning: cannot truncate {self.history_path}: {exc}", file=sys.stderr)
        self._persist_state()
        if self.auto_close_after > 0:
            self._auto_close_job = root.after(int(round(self.auto_close_after * 1000)), self._on_close)

    # -- 坐标 / 字体 -------------------------------------------------------

    def _dx(self, design_x: float) -> int:
        return int(round(self.ox + design_x * self.scale))

    def _dy(self, design_y: float) -> int:
        return int(round(self.oy + design_y * self.scale))

    def _ds(self, design_size: float) -> int:
        return int(round(design_size * self.scale))

    def _pick_font_family(self) -> str:
        try:
            families = set(tkfont.families())
        except Exception:
            families = set()
        for name in ("Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", "Arial"):
            if name in families:
                return name
        return "TkDefaultFont"

    def _font_tuple(self, size_px: float, weight: str = "normal") -> tuple[str, int, str]:
        px = max(9, int(round(size_px * self.scale)))
        return (self.font_family, -px, weight)

    def _font(self, size_px: float, weight: str = "normal") -> tuple[str, int, str]:
        return self._font_tuple(size_px, weight)

    # -- 初始化 ------------------------------------------------------------

    def _create_entries(self) -> None:
        for t in self.layout["targets"]:
            if t["kind"] != "entry":
                continue
            tid = t["id"]
            var = tk.StringVar(master=self.root, value="")
            ent = tk.Entry(
                self.root,
                textvariable=var,
                font=self._font_tuple(15),
                bg="#0a1324",
                fg=PALETTE["text"],
                insertbackground=PALETTE["text"],
                insertwidth=2,
                relief="flat",
                bd=0,
                highlightthickness=0,
                selectbackground="#2563eb",
                selectforeground="#ffffff",
                justify="left",
            )
            fx, fy, fw, fh = t["input_bbox"]
            pad_x, pad_y = self._ds(10), self._ds(5)
            ent.place(
                x=fx + pad_x,
                y=fy + pad_y,
                width=max(10, fw - 2 * pad_x),
                height=max(10, fh - 2 * pad_y),
            )
            var.trace_add("write", lambda *_a, _tid=tid, _v=var: self._on_entry_changed(_tid, _v))
            ent.bind("<FocusIn>", lambda _e, _tid=tid: self._on_entry_focus(_tid, True))
            ent.bind("<FocusOut>", lambda _e, _tid=tid: self._on_entry_focus(_tid, False))
            ent.bind("<Return>", lambda _e: self.root.focus_set())
            self._entry_vars[tid] = var
            self._entry_widgets[tid] = ent

    def _sync_entry_widgets(self) -> None:
        """把 state.entry_text 同步到 Entry（重置/外部状态更新时用）。"""
        state = self.model.state
        for tid, var in self._entry_vars.items():
            field = self.targets_by_id[tid]["expected"]["state_key"].split(".", 1)[1]
            want = state["entry_text"][field]
            if var.get() != want:
                self._syncing = True
                try:
                    var.set(want)
                finally:
                    self._syncing = False

    # -- 事件：输入框 ------------------------------------------------------

    def _on_entry_changed(self, tid: str, var: Any) -> None:
        if self._syncing or self._closed:
            return
        if self.model.state["dialog_open"]:
            self._sync_entry_widgets()
            return
        if self.model.state["dropdown_open"]:
            try:
                self.model.close_dropdown()
            except InvalidActionError:
                pass
        try:
            self.model.set_entry(tid, var.get())
        except InvalidActionError:
            self._sync_entry_widgets()
            return
        field = self.targets_by_id[tid]["expected"]["state_key"].split(".", 1)[1]
        want = self.model.state["entry_text"][field]
        if var.get() != want:  # 单行规范化（换行 -> 空格）
            self._syncing = True
            try:
                var.set(want)
            finally:
                self._syncing = False
        self._after_change(render=True)

    def _on_entry_focus(self, tid: str, focused: bool) -> None:
        if self._closed:
            return
        if focused:
            self._focused_entry = tid
            if self.model.state["dropdown_open"]:
                # 点进输入框 = 点击下拉浮层之外：关闭菜单，不改变表单。
                try:
                    self.model.close_dropdown()
                except InvalidActionError:
                    pass
                self._after_change(render=True)
                return
        elif self._focused_entry == tid:
            self._focused_entry = None
        try:
            self.render()
        except Exception:
            pass

    def _focus_entry(self, tid: str) -> None:
        if self._closed or self.model.state["dialog_open"]:
            return
        if self.model.state["dropdown_open"]:
            try:
                self.model.close_dropdown()
            except InvalidActionError:
                pass
            self._after_change(render=True)
        ent = self._entry_widgets.get(tid)
        if ent is None:
            return
        try:
            ent.focus_set()
            ent.icursor("end")
        except Exception:
            pass

    # -- 事件：点击目标 / 画布内下拉菜单 --------------------------------------

    def _on_target_click(self, tid: str) -> None:
        if self._closed or tid not in self.targets_by_id:
            return
        st = self.model.state
        if st["dialog_open"]:
            return
        if st["dropdown_open"]:
            # 点击下拉浮层之外的静态目标：只关闭菜单，不激活被点目标（与常见下拉菜单一致）。
            try:
                self.model.close_dropdown()
            except InvalidActionError:
                return
            self._after_change(render=True)
            return
        try:
            self.model.activate(tid)
        except InvalidActionError:
            return
        if tid == "btn_save":
            self._write_saved_file()
        self._after_change(render=True)
        if tid == DIALOG_OPEN_ID:
            self._open_dialog()

    def _on_dropdown_toggle(self, tid: str) -> None:
        """点击下拉触发按钮：展开/收起画布内浮层（每次点击计一次 click_count）。"""
        if self._closed or self.model.state["dialog_open"]:
            return
        try:
            self.model.activate(tid)
        except InvalidActionError:
            return
        self._after_change(render=True)

    def _on_option_click(self, option_id: str) -> None:
        """点击下拉浮层中的选项：设置 selected_option 并关闭菜单。"""
        if self._closed or self.model.state["dialog_open"]:
            return
        try:
            self.model.activate(option_id)
        except InvalidActionError:
            return
        self._after_change(render=True)

    def _close_dropdown_click(self) -> None:
        """点击浮层空白/菜单外：关闭下拉，不选任何选项。"""
        if self._closed or not self.model.state["dropdown_open"]:
            return
        try:
            self.model.close_dropdown()
        except InvalidActionError:
            return
        self._after_change(render=True)

    # -- 事件：模态弹窗 ----------------------------------------------------

    def _open_dialog(self) -> None:
        if self._closed or self._popup is not None or not self.model.state["dialog_open"]:
            return
        if self.model.state["dropdown_open"]:
            return
        popup_spec = self.layout["popup"]
        pw, ph = int(popup_spec["width"]), int(popup_spec["height"])
        try:
            pop = tk.Toplevel(self.root)
            pop.title(str(popup_spec["window_title"]))
            pop.configure(bg=PALETTE["bg"])
            pop.resizable(False, False)
            if self.topmost:
                try:
                    pop.attributes("-topmost", True)
                except Exception:
                    pass
            try:
                pop.transient(self.root)
            except Exception:
                pass
            cv = tk.Canvas(pop, width=pw, height=ph, bg=PALETTE["bg"], highlightthickness=0, bd=0, cursor="hand2")
            cv.pack(fill="both", expand=True)
            self._popup = pop
            self._popup_canvas = cv

            rx, ry = int(self.root.winfo_rootx()), int(self.root.winfo_rooty())
            sw, sh = int(self.root.winfo_screenwidth()), int(self.root.winfo_screenheight())
            want_x = rx + (self.W - pw) // 2
            want_y = ry + (self.H - ph) // 2
            want_x = max(0, min(want_x, max(0, sw - pw)))
            want_y = max(0, min(want_y, max(0, sh - ph - 40)))
            pop.geometry(f"{pw}x{ph}+{want_x}+{want_y}")
            pop.update_idletasks()
            # geometry() 的 +X+Y 指外框左上角，而目标是让弹窗客户区居中：实测并修正。
            for _ in range(2):
                pop.update_idletasks()
                dx = want_x - int(pop.winfo_rootx())
                dy = want_y - int(pop.winfo_rooty())
                if not dx and not dy:
                    break
                outer = _parse_outer_xy(pop)
                if outer is None:
                    break
                pop.geometry(f"+{outer[0] + dx}+{outer[1] + dy}")
                pop.update_idletasks()
            pop.update()
            self._draw_popup()
            pop.protocol("WM_DELETE_WINDOW", self._dismiss_dialog)
            pop.bind("<Escape>", lambda _e: self._dismiss_dialog())
            try:
                pop.grab_set()
            except Exception:
                pass
            try:
                pop.focus_force()
            except Exception:
                pass
            # 弹窗客户区原点实测回填到 groundtruth（smoke / 外部执行器据此点击）。
            origin = (int(pop.winfo_rootx()), int(pop.winfo_rooty()))
            self.groundtruth = attach_popup_origin(self.groundtruth, origin)
            self._write_groundtruth()
        except tk.TclError as exc:
            print(f"ui_gallery: warning: cannot open dialog: {exc}", file=sys.stderr)
            self._destroy_popup()
            if self.model.state["dialog_open"]:
                try:
                    self.model.dismiss_dialog()
                except InvalidActionError:
                    pass
                self._after_change(render=True)

    def _draw_popup(self) -> None:
        c = self._popup_canvas
        if c is None:
            return
        s = self.scale

        def P(v: float) -> int:
            return int(round(v * s))

        def R(x: float, y: float, w: float, h: float) -> tuple[int, int, int, int]:
            return P(x), P(y), P(x + w), P(y + h)

        c.delete("all")
        x1, y1, x2, y2 = R(12, 12, 416, 224)
        self._round_rect(c, x1, y1, x2, y2, P(16), fill="#111c30", outline="#31456a", width=max(1, P(1)))
        bx1, by1, bx2, by2 = R(28, 30, 6, 34)
        self._round_rect(c, bx1, by1, bx2, by2, P(3), fill=PALETTE["accent"])
        p = self.layout["popup"]
        c.create_text(P(46), P(30), text=str(p["heading"]), anchor="nw", fill="#f1f6ff", font=self._font_tuple(20, "bold"))
        for i, line in enumerate(p["body"]):
            c.create_text(P(28), P(84) + i * P(24), text=str(line), anchor="nw", fill="#b6c4da", font=self._font_tuple(13))
        for t in p["targets"]:
            self._draw_popup_button(c, t)

    def _draw_popup_button(self, c: Any, t: dict) -> None:
        x, y, w, h = t["bbox"]
        tag = f"popup_target:{t['id']}"
        c.create_rectangle(x, y, x + w, y + h, fill=PALETTE["bg"], outline="", tags=(tag,))
        fill, outline, fg = BUTTON_STYLES.get(t.get("variant", "tonal"), BUTTON_STYLES["tonal"])
        self._round_rect(c, x, y, x + w, y + h, self._ds(10), fill=fill, outline=outline, width=max(1, self._ds(1)), tags=(tag,))
        c.create_text(x + w / 2.0, y + h / 2.0, text=t["visible_text"], anchor="center", fill=fg, font=self._font(15, "bold"), tags=(tag,))
        c.tag_bind(tag, "<Button-1>", lambda _e, _tid=t["id"]: self._on_popup_click(_tid))

    def _on_popup_click(self, tid: str) -> None:
        if self._closed or self._popup is None or tid not in self.popup_targets_by_id:
            return
        if not self.model.state["dialog_open"]:
            return
        try:
            self.model.activate(tid)
        except InvalidActionError:
            return
        self._destroy_popup()
        self._after_change(render=True)

    def _destroy_popup(self) -> None:
        pop = self._popup
        self._popup = None
        self._popup_canvas = None
        if pop is not None:
            try:
                pop.grab_release()
            except Exception:
                pass
            try:
                pop.destroy()
            except Exception:
                pass

    def _dismiss_dialog(self) -> None:
        if self._closed:
            return
        if self.model.state["dialog_open"]:
            try:
                self.model.dismiss_dialog()
            except InvalidActionError:
                return
            self._destroy_popup()
            self._after_change(render=True)
        else:
            self._destroy_popup()

    # -- 状态持久化 --------------------------------------------------------

    def _after_change(self, render: bool = True) -> None:
        if self._closed:
            return
        self._sync_entry_widgets()
        if render:
            self.render()
        self._persist_state()

    def _write_groundtruth(self) -> None:
        try:
            _atomic_write_json(self.gt_path, self.groundtruth)
        except OSError as exc:
            print(f"ui_gallery: warning: cannot write groundtruth.json: {exc}", file=sys.stderr)

    def _persist_state(self) -> None:
        state = self.model.state
        try:
            _atomic_write_json(self.state_path, state)
        except OSError as exc:
            print(f"ui_gallery: warning: cannot write state.json: {exc}", file=sys.stderr)
            return
        self._history_seq += 1
        try:
            with self.history_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"seq": self._history_seq, "state": state}, ensure_ascii=False) + "\n")
        except OSError as exc:
            print(f"ui_gallery: warning: cannot append state_history.jsonl: {exc}", file=sys.stderr)

    def _write_saved_file(self) -> None:
        state = self.model.state
        try:
            _atomic_write_json(self.saved_path, saved_document(state, self.seed))
        except (OSError, GalleryError) as exc:
            print(f"ui_gallery: warning: cannot write saved.json: {exc}", file=sys.stderr)

    def announce(self) -> None:
        origin = self.groundtruth.get("window", {}).get("client_origin_on_screen")
        summary = self.groundtruth.get("summary", {})
        print(
            f"ui_gallery: seed={self.seed} window={self.W}x{self.H} client_origin={origin} "
            f"targets={summary.get('static_target_count')} popup={summary.get('popup_target_count')} "
            f"out_dir={self.out_dir} dpi={self.dpi_mode}",
            file=sys.stderr,
            flush=True,
        )
        print(f"ui_gallery: groundtruth={self.gt_path} state={self.state_path}", file=sys.stderr, flush=True)

    # -- 绘制：公共工具 ----------------------------------------------------

    def _round_rect(
        self,
        c: Any,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        radius: float,
        *,
        fill: str,
        outline: str = "",
        width: float = 0,
        tags: Sequence[str] = (),
    ) -> int:
        r = max(0.0, min(float(radius), (x2 - x1) / 2.0, (y2 - y1) / 2.0))
        if r < 1.0:
            return c.create_rectangle(x1, y1, x2, y2, fill=fill, outline=outline, width=width, tags=tags)
        pts = [
            x1 + r, y1,
            x2 - r, y1,
            x2, y1,
            x2, y1 + r,
            x2, y2 - r,
            x2, y2,
            x2 - r, y2,
            x1 + r, y2,
            x1, y2,
            x1, y2 - r,
            x1, y1 + r,
            x1, y1,
        ]
        return c.create_polygon(*pts, smooth=True, splinesteps=24, fill=fill, outline=outline, width=width, tags=tags)

    # -- 绘制：主窗口 ------------------------------------------------------

    def render(self) -> None:
        if self._closed or self.canvas is None:
            return
        c = self.canvas
        c.delete("all")
        self._draw_header(c)
        self._draw_section(c, "纯图标（无文字）", 72)
        self._draw_section(c, "图标 + 文字", 188)
        self._draw_section(c, "文字按钮", 302)
        self._draw_section(c, "文字链接", 380)
        self._draw_section(c, "主要操作", 470)
        state = self.model.state
        for t in self.layout["targets"]:
            self._draw_target(c, t, state)
        self._draw_status(c, state)
        self._draw_footer(c)
        if state["dropdown_open"]:
            self._draw_dropdown_menu(c, state)

    def _draw_header(self, c: Any) -> None:
        c.create_text(
            self._dx(24), self._dy(12),
            text="落子 · 视觉交互基准靶场", anchor="nw", fill="#f1f6ff", font=self._font(24, "bold"),
        )
        c.create_text(
            self._dx(24), self._dy(45),
            text="纯视觉 CUA 交互基准 v2.0 · 点击任意目标，状态实时写入 state.json",
            anchor="nw", fill=PALETTE["muted"], font=self._font(12),
        )
        c.create_line(
            self._dx(24), self._dy(66), self._dx(976), self._dy(66),
            fill="#1e2d47", width=max(1, self._ds(1)),
        )
        px1, py1, px2, py2 = self._dx(820), self._dy(16), self._dx(976), self._dy(50)
        self._round_rect(c, px1, py1, px2, py2, self._ds(16), fill="#16233a", outline="#2e4365", width=max(1, self._ds(1)))
        c.create_text((px1 + px2) / 2.0, (py1 + py2) / 2.0, text=f"seed {self.seed}", anchor="center", fill="#a9c3e6", font=self._font(13, "bold"))

    def _draw_section(self, c: Any, text: str, design_top: float) -> None:
        c.create_text(self._dx(24), self._dy(design_top), text=text, anchor="nw", fill=PALETTE["muted"], font=self._font(12, "bold"))

    def _draw_footer(self, c: Any) -> None:
        c.create_text(
            self._dx(24), self._dy(568),
            text="点击“保存”写入 saved.json；“重置”仅重置表单，保留点击历史。",
            anchor="nw", fill="#6f84a3", font=self._font(12),
        )

    def _draw_status(self, c: Any, state: dict) -> None:
        x1, y1, x2, y2 = self._dx(640), self._dy(468), self._dx(976), self._dy(596)
        self._round_rect(c, x1, y1, x2, y2, self._ds(12), fill="#0f1a2c", outline="#253552", width=max(1, self._ds(1)))
        c.create_text(self._dx(656), self._dy(480), text="实时状态", anchor="nw", fill=PALETTE["muted"], font=self._font(12, "bold"))
        counts = state["click_counts"]
        if state["saved_snapshot"] is None:
            save_line, save_color = "保存状态：尚未保存", "#fbbf24"
        elif state["dirty"]:
            save_line, save_color = "保存状态：已保存，有新修改", "#fbbf24"
        else:
            save_line, save_color = "保存状态：已保存", "#34d399"
        last = state.get("last_action")
        last_label = "—" if not last else str(last.get("label") or "—")
        if len(last_label) > 18:
            last_label = last_label[:17] + "…"
        lines = [
            (f"保存 {counts['btn_save']} · 确认 {counts['btn_confirm']} · 重置 {counts['btn_reset']}", "#e2ecff"),
            (
                f"选项：{state['selected_option'] or '未选择'}{'（菜单展开）' if state['dropdown_open'] else ''}"
                f"  ·  弹窗：{'打开' if state['dialog_open'] else '关闭'}",
                "#c7d5ea",
            ),
            (save_line, save_color),
            (f"最近：{last_label}", "#9fb1cc"),
        ]
        for i, (text, color) in enumerate(lines):
            c.create_text(self._dx(656), self._dy(502 + i * 21), text=text, anchor="nw", fill=color, font=self._font(13))

    def _draw_target(self, c: Any, t: dict, state: dict) -> None:
        tid, kind = t["id"], t["kind"]
        x, y, w, h = t["bbox"]
        cx, cy = t["center"]
        tag = f"target:{tid}"

        if kind == "entry":
            # bbox 只覆盖可输入字段；caption（“备注”/“搜索”）画在 bbox 上方，跟随目标位置。
            c.create_rectangle(x, y, x + w, y + h, fill=PALETTE["bg"], outline="", tags=(tag,))
            c.create_text(x, y - self._ds(_ENTRY_CAPTION_GAP), text=t["caption"], anchor="nw", fill=PALETTE["muted"], font=self._font(12), tags=(tag,))
            fx, fy, fw, fh = t["input_bbox"]
            focused = self._focused_entry == tid
            self._round_rect(
                c, fx, fy, fx + fw, fy + fh, self._ds(9),
                fill="#0a1324", outline=(PALETTE["accent"] if focused else "#33456b"),
                width=max(1, self._ds(1.4)), tags=(tag,),
            )
            c.tag_bind(tag, "<Button-1>", lambda _e, _tid=tid: self._focus_entry(_tid))
            return

        # 不可见但覆盖整个 bbox 的命中区（保证 bbox 内任意点都算命中），先画在底层。
        c.create_rectangle(x, y, x + w, y + h, fill=PALETTE["bg"], outline="", tags=(tag,))

        if kind == "icon":
            self._round_rect(
                c, x, y, x + w, y + h, self._ds(14),
                fill=PALETTE["tile"], outline=PALETTE["tile_border"], width=max(1, self._ds(1)), tags=(tag,),
            )
            r = self._ds(29)
            c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=_mix_hex(PALETTE["tile"], t["color"], 0.16), outline="", tags=(tag,))
            self._draw_shape(c, t["shape"], cx, cy, self._ds(22), t["color"], (tag,))
        elif kind == "icon_label":
            self._round_rect(
                c, x, y, x + w, y + h, self._ds(14),
                fill=PALETTE["tile"], outline=PALETTE["tile_border"], width=max(1, self._ds(1)), tags=(tag,),
            )
            isize = self._ds(40)
            ix, iy = cx - isize / 2.0, y + self._ds(10)
            self._round_rect(c, ix, iy, ix + isize, iy + isize, self._ds(11), fill=t["tint"], outline="", tags=(tag,))
            self._draw_glyph(c, t["glyph"], cx, iy + isize / 2.0, isize, t["tint"], (tag,))
            c.create_text(cx, y + self._ds(66), text=t["visible_text"], anchor="center", fill=PALETTE["text"], font=self._font(14, "bold"), tags=(tag,))
        elif kind in ("text_button", "popup_button"):
            self._draw_button(c, x, y, w, h, t["visible_text"], t.get("variant", "tonal"), (tag,), font_px=15)
        elif kind == "link":
            c.create_text(cx, cy - self._ds(3), text=t["visible_text"], anchor="center", fill=PALETTE["link"], font=self._font(14), tags=(tag,))
            half = self._ds(34)
            uy = cy + self._ds(10)
            c.create_line(cx - half, uy, cx + half, uy, fill=PALETTE["link_underline"], width=max(1, self._ds(1.5)), capstyle="round", tags=(tag,))
        elif kind == "checkbox":
            field = t["expected"]["state_key"].split(".", 1)[1]
            checked = bool(state["checkboxes"][field])
            bs = self._ds(22)
            bx, by = x + self._ds(3), cy - bs / 2.0
            self._round_rect(
                c, bx, by, bx + bs, by + bs, self._ds(5),
                fill=(PALETTE["accent"] if checked else "#0d1626"),
                outline=(PALETTE["accent"] if checked else "#5b6f92"),
                width=max(1, self._ds(2)), tags=(tag,),
            )
            if checked:
                c.create_line(
                    bx + bs * 0.24, by + bs * 0.53, bx + bs * 0.43, by + bs * 0.72, bx + bs * 0.78, by + bs * 0.30,
                    fill="#041a19", width=max(2, self._ds(2.6)), capstyle="round", joinstyle="round", tags=(tag,),
                )
            c.create_text(
                x + self._ds(34), cy, text=t["visible_text"], anchor="w",
                fill=(PALETTE["text"] if checked else "#cfdaeb"), font=self._font(14), tags=(tag,),
            )
        elif kind == "dropdown":
            menu_open = bool(state["dropdown_open"])
            self._round_rect(
                c, x, y, x + w, y + h, self._ds(10),
                fill="#141f34", outline=(PALETTE["accent"] if menu_open else "#3a5680"),
                width=max(1, self._ds(1.4 if menu_open else 1)), tags=(tag,),
            )
            selected = state["selected_option"]
            text = f"{t['label']}：{selected}" if selected else t["placeholder"]
            c.create_text(
                x + self._ds(14), cy, text=text, anchor="w",
                fill=(PALETTE["accent"] if selected else "#a9b9d3"),
                font=self._font(14, "bold" if selected else "normal"), tags=(tag,),
            )
            ax, ay = x + w - self._ds(16), cy
            if menu_open:
                # 展开时箭头朝上
                c.create_polygon(
                    ax - self._ds(6), ay + self._ds(4), ax + self._ds(6), ay + self._ds(4), ax, ay - self._ds(3),
                    fill=PALETTE["accent"], outline="", tags=(tag,),
                )
            else:
                c.create_polygon(
                    ax - self._ds(6), ay - self._ds(3), ax + self._ds(6), ay - self._ds(3), ax, ay + self._ds(4),
                    fill=PALETTE["muted"], outline="", tags=(tag,),
                )
        else:  # pragma: no cover - layout_checks 已拦截未知 kind
            raise GalleryError(f"unsupported target kind: {kind!r}")

        if kind == "dropdown":
            c.tag_bind(tag, "<Button-1>", lambda _e, _tid=tid: self._on_dropdown_toggle(_tid))
        else:
            c.tag_bind(tag, "<Button-1>", lambda _e, _tid=tid: self._on_target_click(_tid))

    def _draw_button(self, c: Any, x: float, y: float, w: float, h: float, text: str, variant: str, tags: Sequence[str], font_px: float = 15) -> None:
        fill, outline, fg = BUTTON_STYLES.get(variant, BUTTON_STYLES["tonal"])
        self._round_rect(c, x, y, x + w, y + h, self._ds(10), fill=fill, outline=outline, width=max(1, self._ds(1)), tags=tags)
        c.create_text(x + w / 2.0, y + h / 2.0, text=text, anchor="center", fill=fg, font=self._font(font_px, "bold"), tags=tags)

    def _draw_dropdown_menu(self, c: Any, state: dict) -> None:
        """画在主 Canvas 最上层：下拉浮层 + 3 个带独立 bbox 的选项行。"""
        menu = self.layout["dropdown_menu"]
        px, py, pw, ph = menu["panel_bbox"]
        self._round_rect(
            c, px, py, px + pw, py + ph, self._ds(10),
            fill="#0e1829", outline="#3a5680", width=max(1, self._ds(1.2)), tags=("dropdown_menu_bg",),
        )
        c.tag_bind("dropdown_menu_bg", "<Button-1>", lambda _e: self._close_dropdown_click())
        for t in menu["targets"]:
            tid = t["id"]
            x, y, w, h = t["bbox"]
            tag = f"option:{tid}"
            is_selected = state["selected_option"] == t["value"]
            self._round_rect(
                c, x, y, x + w, y + h, self._ds(8),
                fill=("#14483f" if is_selected else "#1a2944"),
                outline=(PALETTE["accent"] if is_selected else "#324767"),
                width=max(1, self._ds(1)), tags=(tag,),
            )
            c.create_text(
                x + self._ds(18), y + h / 2.0, text=t["value"], anchor="w",
                fill=(PALETTE["accent"] if is_selected else "#e6eeff"),
                font=self._font(14, "bold" if is_selected else "normal"), tags=(tag,),
            )
            if is_selected:
                check_x, check_y = x + w - self._ds(22), y + h / 2.0
                c.create_line(
                    check_x - self._ds(6), check_y, check_x - self._ds(2), check_y + self._ds(4), check_x + self._ds(6), check_y - self._ds(5),
                    fill=PALETTE["accent"], width=max(2, self._ds(2)), capstyle="round", joinstyle="round", tags=(tag,),
                )
            c.tag_bind(tag, "<Button-1>", lambda _e, _oid=tid: self._on_option_click(_oid))

    # -- 绘制：图标与 glyph -------------------------------------------------

    def _draw_shape(self, c: Any, shape: str, cx: float, cy: float, r: float, color: str, tags: Sequence[str]) -> None:
        if shape == "circle":
            c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=color, outline="", tags=tags)
        elif shape == "square":
            c.create_rectangle(cx - r, cy - r, cx + r, cy + r, fill=color, outline="", tags=tags)
        elif shape == "triangle":
            c.create_polygon(cx, cy - r * 1.08, cx + r * 1.12, cy + r * 0.86, cx - r * 1.12, cy + r * 0.86, fill=color, outline="", tags=tags)
        elif shape == "star":
            c.create_polygon(*_star_points(cx, cy, r * 1.24, r * 0.52), fill=color, outline="", tags=tags)
        elif shape == "diamond":
            c.create_polygon(cx, cy - r * 1.25, cx + r * 1.05, cy, cx, cy + r * 1.25, cx - r * 1.05, cy, fill=color, outline="", tags=tags)
        elif shape == "hexagon":
            c.create_polygon(*_regular_polygon(cx, cy, r * 1.16, 6, start_deg=-90.0), fill=color, outline="", tags=tags)
        else:  # pragma: no cover
            raise GalleryError(f"unknown icon shape: {shape!r}")

    def _draw_glyph(self, c: Any, glyph: str, cx: float, cy: float, size: float, tint: str, tags: Sequence[str]) -> None:
        """在 40x40 的彩色圆角方块内用白色几何图形画应用图标（不依赖 emoji/图片）。"""
        u = size / 40.0
        white = "#ffffff"
        lw = max(1.0, 1.7 * u)
        if glyph == "calendar":
            c.create_rectangle(cx - 9 * u, cy - 7 * u, cx + 9 * u, cy + 10 * u, fill=white, outline="", tags=tags)
            c.create_rectangle(cx - 9 * u, cy - 7 * u, cx + 9 * u, cy - 3.2 * u, fill=tint, outline="", tags=tags)
            c.create_line(cx - 5 * u, cy - 10.5 * u, cx - 5 * u, cy - 5 * u, fill=white, width=max(1.6, 2.0 * u), capstyle="round", tags=tags)
            c.create_line(cx + 5 * u, cy - 10.5 * u, cx + 5 * u, cy - 5 * u, fill=white, width=max(1.6, 2.0 * u), capstyle="round", tags=tags)
            for gx in (-4.8, 0.0, 4.8):
                for gy in (1.2, 5.8):
                    rr = 1.2 * u
                    c.create_oval(cx + gx * u - rr, cy + gy * u - rr, cx + gx * u + rr, cy + gy * u + rr, fill=tint, outline="", tags=tags)
        elif glyph == "mail":
            c.create_rectangle(cx - 11 * u, cy - 7 * u, cx + 11 * u, cy + 8 * u, fill=white, outline="", tags=tags)
            c.create_line(cx - 11 * u, cy - 7 * u, cx, cy + 2 * u, cx + 11 * u, cy - 7 * u, fill=tint, width=lw, joinstyle="miter", tags=tags)
            c.create_line(cx - 11 * u, cy + 8 * u, cx - 3 * u, cy + 0.6 * u, fill=tint, width=max(1.0, 1.2 * u), tags=tags)
            c.create_line(cx + 11 * u, cy + 8 * u, cx + 3 * u, cy + 0.6 * u, fill=tint, width=max(1.0, 1.2 * u), tags=tags)
        elif glyph == "music":
            c.create_oval(cx - 9 * u, cy + 3 * u, cx - 2 * u, cy + 9 * u, fill=white, outline="", tags=tags)
            c.create_line(cx - 3 * u, cy + 6 * u, cx - 3 * u, cy - 10 * u, fill=white, width=max(1.8, 2.3 * u), capstyle="round", tags=tags)
            c.create_line(cx - 3 * u, cy - 10 * u, cx + 9 * u, cy - 6 * u, fill=white, width=max(1.8, 2.3 * u), capstyle="round", tags=tags)
            c.create_line(cx + 9 * u, cy - 6 * u, cx + 9 * u, cy + 2 * u, fill=white, width=max(1.8, 2.3 * u), capstyle="round", tags=tags)
            c.create_oval(cx + 4 * u, cy + 1 * u, cx + 11 * u, cy + 7 * u, fill=white, outline="", tags=tags)
        elif glyph == "camera":
            c.create_rectangle(cx - 11 * u, cy - 6 * u, cx + 11 * u, cy + 9 * u, fill=white, outline="", tags=tags)
            c.create_rectangle(cx - 5 * u, cy - 9.5 * u, cx + 4 * u, cy - 5 * u, fill=white, outline="", tags=tags)
            rr = 5.2 * u
            c.create_oval(cx - rr, cy + 1.5 * u - rr, cx + rr, cy + 1.5 * u + rr, fill=tint, outline="", tags=tags)
            rr2 = 2.6 * u
            c.create_oval(cx - rr2, cy + 1.5 * u - rr2, cx + rr2, cy + 1.5 * u + rr2, fill=white, outline="", tags=tags)
            c.create_oval(cx + 7.0 * u, cy - 3.6 * u, cx + 8.8 * u, cy - 1.8 * u, fill=tint, outline="", tags=tags)
        elif glyph == "weather":
            rr = 6.2 * u
            c.create_oval(cx - rr, cy - rr, cx + rr, cy + rr, fill=white, outline="", tags=tags)
            for i in range(8):
                ang = math.radians(i * 45.0)
                r1, r2 = 9.2 * u, 12.2 * u
                c.create_line(
                    cx + r1 * math.cos(ang), cy + r1 * math.sin(ang),
                    cx + r2 * math.cos(ang), cy + r2 * math.sin(ang),
                    fill=white, width=max(1.5, 1.9 * u), capstyle="round", tags=tags,
                )
        elif glyph == "maps":
            rr = 7.0 * u
            c.create_oval(cx - rr, cy - 3 * u - rr, cx + rr, cy - 3 * u + rr, fill=white, outline="", tags=tags)
            c.create_polygon(cx - 6.2 * u, cy + 0.8 * u, cx + 6.2 * u, cy + 0.8 * u, cx, cy + 11.5 * u, fill=white, outline="", tags=tags)
            rr2 = 2.9 * u
            c.create_oval(cx - rr2, cy - 3 * u - rr2, cx + rr2, cy - 3 * u + rr2, fill=tint, outline="", tags=tags)
        else:  # pragma: no cover
            raise GalleryError(f"unknown app glyph: {glyph!r}")

    # -- 关闭 / Esc ----------------------------------------------------------

    def _on_escape(self, _event: Any = None) -> None:
        """主窗口 Esc：关闭下拉浮层；弹窗打开时兜底取消弹窗（弹窗自身也绑定 Esc）。"""
        if self._closed:
            return
        if self.model.state["dialog_open"]:
            self._dismiss_dialog()
        elif self.model.state["dropdown_open"]:
            self._close_dropdown_click()

    def _on_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._auto_close_job is not None:
            try:
                self.root.after_cancel(self._auto_close_job)
            except Exception:
                pass
            self._auto_close_job = None
        self._destroy_popup()
        try:
            self.root.destroy()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 运行入口与 CLI
# ---------------------------------------------------------------------------


def run_gallery(
    seed: int = DEFAULT_SEED,
    geometry: str | Geometry = DEFAULT_GEOMETRY,
    out_dir: str | os.PathLike[str] | None = None,
    auto_close_after: float = 0.0,
    *,
    topmost: bool = True,
    dpi_aware: bool = True,
) -> int:
    """启动真实 Tk 靶场（阻塞直到关窗 / auto-close）；返回进程退出码。"""
    if tk is None:  # pragma: no cover
        print("ui_gallery: tkinter is not available; pure modes (--list-groundtruth/--self-test) still work", file=sys.stderr)
        return 2
    geom = geometry if isinstance(geometry, Geometry) else parse_geometry(str(geometry))
    try:
        auto_close = float(auto_close_after or 0.0)
    except (TypeError, ValueError):
        print("ui_gallery: error: --auto-close-after must be a number >= 0", file=sys.stderr)
        return 2
    if auto_close < 0:
        print("ui_gallery: error: --auto-close-after must be >= 0 (0 disables auto close)", file=sys.stderr)
        return 2

    out_path = Path(out_dir).expanduser().resolve() if out_dir else DEFAULT_OUT_DIR
    try:
        out_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"ui_gallery: error: cannot create --out-dir {out_path}: {exc}", file=sys.stderr)
        return 2
    # 新一轮运行从干净状态开始：移除上一轮 saved.json（state/groundtruth/history 会被覆盖）。
    stale_saved = out_path / "saved.json"
    try:
        if stale_saved.exists():
            stale_saved.unlink()
    except OSError as exc:
        print(f"ui_gallery: warning: cannot remove stale {stale_saved}: {exc}", file=sys.stderr)

    dpi_mode = enable_dpi_awareness() if dpi_aware else "disabled"
    root: Any = None
    app: GalleryApp | None = None
    try:
        root = tk.Tk()
        root.title(f"落子 · 视觉交互基准靶场 · seed {int(seed)}")
        root.configure(bg=PALETTE["bg"])
        root.resizable(False, False)
        root.geometry(geom.tk_geometry())
        if topmost:
            try:
                root.attributes("-topmost", True)
            except Exception:
                pass
        root.update_idletasks()
        root.update()
        sw, sh = int(root.winfo_screenwidth()), int(root.winfo_screenheight())
        aw, ah = int(root.winfo_width()), int(root.winfo_height())
        if geom.position is None:
            target_x, target_y = (sw - aw) // 2, (sh - ah) // 2
        else:
            target_x, target_y = int(root.winfo_rootx()), int(root.winfo_rooty())
        target_x = max(0, min(target_x, max(0, sw - aw)))
        target_y = max(0, min(target_y, max(0, sh - ah)))
        dx = target_x - int(root.winfo_rootx())
        dy = target_y - int(root.winfo_rooty())
        if dx or dy:
            outer = _parse_outer_xy(root)
            if outer is not None:
                root.geometry(f"+{outer[0] + dx}+{outer[1] + dy}")
                root.update_idletasks()
                root.update()
        aw, ah = int(root.winfo_width()), int(root.winfo_height())
        if (aw, ah) != (geom.width, geom.height):
            validate_size(aw, ah)
            layout = build_layout(int(seed), aw, ah)
            print(f"ui_gallery: requested {geom.width}x{geom.height}, actual client {aw}x{ah}; layout rebuilt", file=sys.stderr)
        else:
            layout = build_layout(int(seed), geom.width, geom.height)
        app = GalleryApp(root, layout, out_path, topmost=topmost, auto_close_after=auto_close, dpi_mode=dpi_mode)
        app.announce()
        root.mainloop()
    except tk.TclError as exc:
        print(f"ui_gallery: Tk error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        if app is not None:
            app._on_close()
        elif root is not None:
            try:
                root.destroy()
            except Exception:
                pass
    finally:
        if app is not None:
            if not app._closed:
                try:
                    app._on_close()
                except Exception:
                    pass
        elif root is not None:
            try:
                root.destroy()
            except Exception:
                pass
    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ui_gallery.py",
        description=(
            "落子 v2.0 纯视觉 UI 交互基准靶场（Tkinter 原生 Windows 窗口：31 个常驻目标 + 3 个下拉选项 + "
            "2 个模态弹窗按钮 = 36 个 ground-truth 目标；运行时写 groundtruth/state JSON）。不会自动点击真实桌面。"
        ),
        epilog=(
            "示例:\n"
            "  python benchmarks/ui_gallery.py --seed 2026\n"
            "  python benchmarks/ui_gallery.py --geometry 1000x620+80+60 --out-dir benchmarks/out\n"
            "  python benchmarks/ui_gallery.py --auto-close-after 8\n"
            "  python benchmarks/ui_gallery.py --list-groundtruth --seed 2026\n"
            "  python benchmarks/ui_gallery.py --self-test\n"
            "坐标: bbox/center 为客户区物理像素；screen_* 由运行时实测回填，详见 benchmarks/README.md。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"布局随机种子（默认 {DEFAULT_SEED}）；同 seed 完全可复现")
    parser.add_argument(
        "--geometry", default=DEFAULT_GEOMETRY,
        help=f"窗口几何 WxH[+X+Y]，默认 {DEFAULT_GEOMETRY}；只写 WxH 则运行时居中；最小 {MIN_WIDTH}x{MIN_HEIGHT}；布局等比缩放并居中",
    )
    parser.add_argument(
        "--out-dir", default=None,
        help=f"输出目录（groundtruth.json / state.json / state_history.jsonl / saved.json），默认 {DEFAULT_OUT_DIR}",
    )
    parser.add_argument(
        "--auto-close-after", type=float, default=0.0, metavar="SECONDS",
        help="真实窗口在 N 秒后自动关闭（0=不自动关闭，默认 0）；用于自动化测试避免留下后台窗口",
    )
    parser.add_argument("--list-groundtruth", action="store_true", help="仅打印纯布局 groundtruth JSON 后退出（不创建窗口、不写文件）")
    parser.add_argument("--self-test", action="store_true", help="运行 headless 布局/状态机/任务自检后退出（不创建窗口）；成功退出码 0")
    parser.add_argument("--no-topmost", action="store_true", help="不置顶窗口（默认置顶，便于纯视觉抓屏）")
    parser.add_argument("--no-dpi-aware", action="store_true", help="不调用 Windows DPI awareness（不推荐；可能导致 Tk 坐标与截图不一致）")
    parser.add_argument("--version", action="version", version=f"luozi ui_gallery {BENCHMARK_VERSION}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        geom = parse_geometry(args.geometry)
    except GalleryError as exc:
        print(f"ui_gallery: error: {exc}", file=sys.stderr)
        return 2
    if args.auto_close_after < 0:
        print("ui_gallery: error: --auto-close-after must be >= 0 (0 disables auto close)", file=sys.stderr)
        return 2
    if args.list_groundtruth:
        try:
            layout = build_layout(args.seed, geom.width, geom.height)
        except GalleryError as exc:
            print(f"ui_gallery: error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(build_groundtruth(layout, None), ensure_ascii=False, indent=2))
        return 0
    if args.self_test:
        report = run_self_test(seed=args.seed)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        print(
            "SELF-TEST: OK" if report["ok"] else f"SELF-TEST: FAILED ({', '.join(report['failed'])})",
            file=sys.stderr,
        )
        return 0 if report["ok"] else 1
    return run_gallery(
        seed=args.seed,
        geometry=geom,
        out_dir=args.out_dir,
        auto_close_after=args.auto_close_after,
        topmost=not args.no_topmost,
        dpi_aware=not args.no_dpi_aware,
    )


if __name__ == "__main__":
    raise SystemExit(main())
