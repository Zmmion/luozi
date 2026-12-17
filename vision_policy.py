"""落子 v2.0 纯视觉快慢双模型控制核心（独立模块，不改旧 engine.py）。

本模块把 v2.0 的“慢脑规划 + 快眼定位 + 真实键鼠执行 + 新帧验收”落成
可直接单测、可插拔后端的控制层：

* :class:`FastVisualPointer`（快眼 / FastPointer）
    输入当前帧（PIL.Image / numpy.ndarray / 带 ``.image`` 或 ``.jpeg`` 的帧对象）
    + 自然语言目标描述；调用纯视觉 grounder 得到 bbox / center / confidence；
    经过置信度闸门（低置信度只预览鼠标移动或要求更明确，**绝不盲点**）、
    坐标限制与归一化、可选 ``mouse_move`` 预览与预览确认，再执行
    ``click_here`` / ``click`` / ``drag``；点击后等待新帧并做画面变化验证。
    返回结构化 :class:`PointerResult`。

* :class:`PureVisionAgent`（慢脑循环）
    初始帧 → planner 产出目标 / 短工具序列（单步或 ``steps``）→ 快眼 / 键盘执行
    → 新帧 → 再规划；支持 ``finish`` 验收（verifier 或画面证据）、低置信度安全
    停止、最多重试一次、两次失败停止、步数上限、用户打断 / 撤销占位。
    不依赖 OCR / UIA 作为定位。

* 定位器契约与 ``grounding/base.py`` 对齐：优先调用 ``ground(GroundingRequest)``
  （``GroundingResult`` 坐标为整屏物理像素，``coord_space="screen_px"``），并宽容
  接受 ``locate(frame, instruction)``、普通 callable、dict / 对象结果、
  ``frame_px`` / ``norm_1000`` / ``norm_1`` / ``screen_px`` 等坐标空间。
  ``grounding`` 包不存在时仍可运行（使用内置请求对象 + 宽容调用）。

坐标约定（重要）
----------------
* 快眼对外报告的 ``bbox`` / ``center`` 是**输入帧像素坐标**（左上原点，x 右 y 下）。
* 传给 ``executor.py`` 的是 **0..1000 归一化整屏坐标**：``x / frame_w * 1000``
  （与 v1.10 ``engine._pixel_args_for_executor`` 的换算一致）。
* ``screen_size``（整屏物理像素）只用于告诉 ``grounding.base`` 适配器截图与整屏
  的比例；本模块会把 grounder 返回的 screen_px 换回帧像素再统一归一化。
  不传时默认截图即整屏（帧像素 == 整屏物理像素）。
* 帧应是整屏、等比缩放后的画面；若引擎传入的是裁剪区域，请改用能直接返回本帧
  坐标的 grounder / 先自行换算，本模块不处理任意 origin 的 ROI 归一化。

设计原则
--------
* 先瞄准、后点击；低置信度不点击；不因“验证没看到变化”自动重复点击
  （避免把已生效的切换类控件再点一次）。
* 只有“没点成 / 没执行”的失败（grounding 失败、预览未确认、执行器报错）才自动
  重试一次；两次失败返回 ``ok=False`` 并让 Agent 安全停止。
* 仅模型自述“完成”不算成功：默认 finish 需要 verifier 通过或画面证据；否则拒绝
  并回灌给慢脑修正，超过次数后以 ``status="unverified"`` 明确报错（不虚报成功）。

只写本文件，不修改 engine.py / executor.py / grounding/** / README / requirements。
"""

from __future__ import annotations

import inspect
import json
import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence, runtime_checkable

__all__ = [
    "AgentCancelled",
    "AGENT_TOOLS",
    "AttemptRecord",
    "ChangeThresholds",
    "DEFAULT_CHANGE_THRESHOLDS",
    "DecisionError",
    "EFFECTFUL_TOOLS",
    "FastPointer",
    "FastVisualPointer",
    "FinishAttempt",
    "FinishContext",
    "FinishVerdict",
    "FrameChange",
    "FrameLike",
    "Grounder",
    "GroundingHit",
    "Planner",
    "PlannerContext",
    "PlannerDecision",
    "PlannerStep",
    "PointerResult",
    "PureVisionAgent",
    "SlowBrain",
    "StepRecord",
    "TaskResult",
    "frame_change",
    "frame_size",
    "is_visual_change",
    "normalize_planner_decision",
    "validate_step",
]

# ---------------------------------------------------------------------------
# 类型别名与常量
# ---------------------------------------------------------------------------
FrameLike = Any
"""帧：PIL.Image.Image / numpy.ndarray(HxW[x3|x4]) / 带 ``.image`` 或 ``.jpeg`` 的帧对象。"""

AGENT_TOOLS: frozenset[str] = frozenset(
    {
        "visual_click",
        "visual_move",
        "type_text",
        "press_key",
        "scroll",
        "drag",
        "wait",
        "finish",
        "ask_user",
    }
)

#: 会在画面上产生“可见效果”、可用于 finish 画面证据的动作（``wait``/``visual_move`` 单独规则）。
EFFECTFUL_TOOLS: frozenset[str] = frozenset(
    {"visual_click", "type_text", "press_key", "scroll", "drag"}
)

_BUTTONS = {"left", "right", "middle"}
_META_KEYS = frozenset(
    {
        "tool",
        "action",
        "name",
        "args",
        "arguments",
        "parameters",
        "goal",
        "objective",
        "say",
        "reply",
        "message",
        "steps",
        "plan",
        "actions",
        "done",
        "finish",
        "reason",
        "thought",
    }
)
_TOPLEVEL_ARG_KEYS = (
    "target",
    "description",
    "from_target",
    "to_target",
    "from",
    "to",
    "clicks",
    "button",
    "text",
    "key",
    "amount",
    "seconds",
    "question",
    "summary",
    "success",
    "expect_change",
    "verify",
    "duration",
)


class AgentCancelled(RuntimeError):
    """保留给上层 engine 的中断异常类型（本模块内部以 result 返回取消，不抛出）。"""


class DecisionError(ValueError):
    """Planner 决策 / 工具参数不合法（会转为 ``invalid_decision`` 安全停止）。"""


# ---------------------------------------------------------------------------
# 视觉变化检测（点击后新帧验证 / 动作后证据）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ChangeThresholds:
    """画面变化判定阈值（启发式，需用真实截图校准）。"""

    global_mean_diff: float = 0.5
    """整帧缩略灰度平均绝对差（0..255）达到该值视为有变化。"""

    global_changed_ratio: float = 0.002
    """整帧缩略图中变化超过 ``pixel_tolerance`` 的像素比例阈值。"""

    local_mean_diff: float = 1.0
    """目标 bbox 邻域裁剪的平均绝对差阈值（捕捉小控件/勾选框变化）。"""

    local_changed_ratio: float = 0.01
    """目标 bbox 邻域裁剪中变化像素比例阈值。"""

    pixel_tolerance: float = 8.0
    """单像素灰度差超过该值才算“变化像素”，过滤压缩噪声。"""

    focus_margin_px: int = 12
    """局部验证时在 bbox 四周外扩的像素。"""


DEFAULT_CHANGE_THRESHOLDS = ChangeThresholds()


@dataclass
class FrameChange:
    """一次前后帧对比结果；用于点击/动作验证与遥测。"""

    mean_diff: float
    changed_ratio: float
    local_mean_diff: float | None = None
    local_changed_ratio: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mean_diff": round(float(self.mean_diff), 4),
            "changed_ratio": round(float(self.changed_ratio), 6),
            "local_mean_diff": (
                None if self.local_mean_diff is None else round(float(self.local_mean_diff), 4)
            ),
            "local_changed_ratio": (
                None if self.local_changed_ratio is None else round(float(self.local_changed_ratio), 6)
            ),
        }


def _unwrap_frame(frame: FrameLike) -> FrameLike:
    """把帧包装对象拆成 PIL.Image / numpy.ndarray（供 grounder 与差异检测使用）。"""
    if frame is None:
        return None
    try:
        from PIL import Image

        if isinstance(frame, Image.Image):
            return frame
    except Exception:  # pragma: no cover - Pillow 缺失时仍允许 ndarray
        pass
    if hasattr(frame, "shape") and hasattr(frame, "dtype"):
        return frame
    img = getattr(frame, "image", None)
    if img is not None and img is not frame:
        return _unwrap_frame(img)
    jpeg = getattr(frame, "jpeg", None)
    if isinstance(jpeg, (bytes, bytearray, memoryview)) and jpeg:
        try:
            import io

            from PIL import Image

            with Image.open(io.BytesIO(bytes(jpeg))) as im:
                return im.convert("RGB")
        except Exception:
            return frame
    return frame


def frame_size(frame: FrameLike) -> tuple[int, int]:
    """返回帧像素尺寸 ``(width, height)``；不复制/解码像素（JPEG 包装用宽高字段）。"""
    if frame is None:
        raise TypeError("frame is None")
    try:
        from PIL import Image

        if isinstance(frame, Image.Image):
            return int(frame.size[0]), int(frame.size[1])
    except Exception:  # pragma: no cover
        pass
    shape = getattr(frame, "shape", None)
    if shape is not None and len(shape) >= 2:
        return int(shape[1]), int(shape[0])
    # vision_stream.ScreenFrame 等 JPEG 帧包装：直接读宽高，避免解码。
    w = getattr(frame, "width", None)
    h = getattr(frame, "height", None)
    if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0 and (
        hasattr(frame, "jpeg") or hasattr(frame, "image")
    ):
        return w, h
    img = getattr(frame, "image", None)
    if img is not None and img is not frame:
        return frame_size(img)
    size = getattr(frame, "size", None)
    if isinstance(size, (tuple, list)) and len(size) == 2:
        return int(size[0]), int(size[1])
    if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
        return w, h
    raise TypeError(
        "unsupported frame type; expected PIL.Image.Image, numpy.ndarray (HxW[x3|x4]) "
        f"or a frame wrapper with .image/.jpeg, got {type(frame).__name__}"
    )


def _to_gray_image(frame: FrameLike) -> Any:
    """把帧转成原尺寸 PIL ``L`` 图像；供差异检测使用。"""
    from PIL import Image
    import numpy as np

    f = _unwrap_frame(frame)
    if f is None:
        raise TypeError("frame is None")
    if isinstance(f, Image.Image):
        return f.convert("L")
    if isinstance(f, (str, bytes)):  # 不在核心路径里读文件；拒绝静默失败
        raise TypeError("file-path frames are not supported by frame_change")
    arr = np.asarray(f)
    if arr.ndim == 3:
        if arr.shape[2] == 1:
            arr = arr[:, :, 0]
        else:
            arr = arr[:, :, :3].astype(np.float32).mean(axis=2)
    elif arr.ndim != 2:
        raise TypeError(f"unsupported ndarray shape for frame diff: {arr.shape!r}")
    if arr.dtype != np.uint8:
        a = arr.astype(np.float32)
        if a.size and float(a.max()) <= 1.5 and float(a.min()) >= 0.0:
            a = a * 255.0
        arr = np.clip(a, 0.0, 255.0).astype(np.uint8)
    return Image.fromarray(arr)


def frame_change(
    before: FrameLike,
    after: FrameLike,
    bbox: Sequence[float] | None = None,
    thresholds: ChangeThresholds = DEFAULT_CHANGE_THRESHOLDS,
) -> FrameChange | None:
    """对比前后两帧的画面变化。

    返回整帧缩略灰度差（96x60）以及可选的目标 bbox 邻域局部差（验证小控件变化）。
    帧不可解码时返回 ``None``（调用方按“未验证”处理，不抛异常）。
    """
    try:
        from PIL import Image
        import numpy as np

        img_b = _to_gray_image(before)
        img_a = _to_gray_image(after)
        thumb = (96, 60)
        tb = np.asarray(img_b.resize(thumb, Image.Resampling.BILINEAR), dtype=np.float32)
        ta = np.asarray(img_a.resize(thumb, Image.Resampling.BILINEAR), dtype=np.float32)
        diff = np.abs(tb - ta)
        mean_diff = float(diff.mean())
        changed_ratio = float((diff > thresholds.pixel_tolerance).mean())
        local_mean: float | None = None
        local_ratio: float | None = None

        if bbox is not None and len(bbox) == 4:
            x1, y1, x2, y2 = (float(v) for v in bbox)
            if x2 < x1:
                x1, x2 = x2, x1
            if y2 < y1:
                y1, y2 = y2, y1
            bw, bh = img_b.size
            aw, ah = img_a.size
            m = float(max(0, thresholds.focus_margin_px))
            sx = aw / max(1.0, float(bw))
            sy = ah / max(1.0, float(bh))
            cb = (
                max(0.0, x1 - m),
                max(0.0, y1 - m),
                min(float(bw), x2 + m),
                min(float(bh), y2 + m),
            )
            ca = (
                max(0.0, (x1 - m) * sx),
                max(0.0, (y1 - m) * sy),
                min(float(aw), (x2 + m) * sx),
                min(float(ah), (y2 + m) * sy),
            )
            if cb[2] - cb[0] >= 2 and cb[3] - cb[1] >= 2 and ca[2] - ca[0] >= 2 and ca[3] - ca[1] >= 2:
                box_b = tuple(int(round(v)) for v in cb)
                box_a = tuple(int(round(v)) for v in ca)
                crop_b = img_b.crop(box_b).resize((64, 64), Image.Resampling.BILINEAR)
                crop_a = img_a.crop(box_a).resize((64, 64), Image.Resampling.BILINEAR)
                ld = np.abs(
                    np.asarray(crop_b, dtype=np.float32) - np.asarray(crop_a, dtype=np.float32)
                )
                local_mean = float(ld.mean())
                local_ratio = float((ld > thresholds.pixel_tolerance).mean())

        return FrameChange(
            mean_diff=round(mean_diff, 4),
            changed_ratio=round(changed_ratio, 6),
            local_mean_diff=None if local_mean is None else round(local_mean, 4),
            local_changed_ratio=None if local_ratio is None else round(local_ratio, 6),
        )
    except Exception:
        return None


def is_visual_change(
    change: FrameChange | None, thresholds: ChangeThresholds = DEFAULT_CHANGE_THRESHOLDS
) -> bool:
    """根据阈值判断一次前后帧对比是否算“观察到变化”。"""
    if change is None:
        return False
    if change.mean_diff >= thresholds.global_mean_diff:
        return True
    if change.changed_ratio >= thresholds.global_changed_ratio:
        return True
    if change.local_mean_diff is not None and change.local_mean_diff >= thresholds.local_mean_diff:
        return True
    if (
        change.local_changed_ratio is not None
        and change.local_changed_ratio >= thresholds.local_changed_ratio
    ):
        return True
    return False


# ---------------------------------------------------------------------------
# 协议（可插拔后端）
# ---------------------------------------------------------------------------
@runtime_checkable
class Grounder(Protocol):
    """纯视觉定位器协议（与 ``grounding.base.Grounder`` 结构兼容）。

    最小实现：``ground(request) -> GroundingResult``；请求对象含 ``screenshot``
    （PIL/ndarray）、``instruction``、``screen_size`` 等字段。本模块的适配层也接受
    ``locate(frame, instruction)``、普通 callable、``predict`` / ``find`` 等方法，
    以及 dict / 对象形式的结果；不要求 ``grounding.base`` 存在。
    """

    def ground(self, request: Any) -> Any:  # pragma: no cover - 协议声明
        ...


@runtime_checkable
class FastPointer(Protocol):
    """快眼协议：``FastVisualPointer`` 的可替换接口（供单测 / 其他指针实现）。"""

    def click(self, frame: FrameLike, target: str, **kwargs: Any) -> "PointerResult":  # pragma: no cover
        ...

    def move(self, frame: FrameLike, target: str, **kwargs: Any) -> "PointerResult":  # pragma: no cover
        ...


@runtime_checkable
class Planner(Protocol):
    """慢脑（SlowBrain）协议：每轮给出单步动作或一段短工具序列。

    ``decide(context) -> PlannerDecision | Mapping | list``。本模块也宽容接受
    ``plan(context)`` / ``next_step(context)`` / 普通 callable，以及
    ``plan(frame, instruction, history)`` 这类按字段名传参的写法。
    可选实现 ``verify_finish(context) -> bool | (bool, reason)`` 作为验收器。
    """

    def decide(self, context: "PlannerContext") -> Any:  # pragma: no cover - 协议声明
        ...


#: 语义别名：慢脑 == Planner。
SlowBrain = Planner


# ---------------------------------------------------------------------------
# 定位结果与解析（宽容适配 grounding/base.py、dict、callable）
# ---------------------------------------------------------------------------
@dataclass
class GroundingHit:
    """一次 grounder 调用解析后的规范结果（bbox/center 为输入帧像素）。"""

    ok: bool
    bbox: tuple[float, float, float, float] | None = None
    center: tuple[float, float] | None = None
    confidence: float | None = None
    reason: str = ""
    error: str | None = None
    latency_ms: int = 0
    coord_space: str | None = None
    backend: str = ""
    raw: Any = None
    request_id: str | None = None
    reported_latency_ms: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "bbox": list(self.bbox) if self.bbox is not None else None,
            "center": list(self.center) if self.center is not None else None,
            "confidence": self.confidence,
            "reason": self.reason,
            "error": self.error,
            "latency_ms": self.latency_ms,
            "coord_space": self.coord_space,
            "backend": self.backend,
            "request_id": self.request_id,
            "reported_latency_ms": self.reported_latency_ms,
            "extra": dict(self.extra),
        }


@dataclass
class _FallbackRequest:
    """``grounding.base`` 不可用时的请求替身（字段名与 GroundingRequest 对齐）。"""

    screenshot: Any
    instruction: str
    screen_origin: tuple[int, int] = (0, 0)
    screen_size: tuple[int, int] | None = None
    request_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    frame_scale: tuple[float, float] = (1.0, 1.0)


def _import_grounding_base() -> Any:
    """惰性导入 ``grounding.base``；不存在时返回 None（不破坏独立运行）。"""
    try:
        import grounding.base as base  # type: ignore
        return base
    except Exception:
        pass
    try:  # 以包方式导入（如 luozi.vision_policy）时的相对路径
        from .grounding import base  # type: ignore
        return base
    except Exception:
        return None


_FRAME_SCALE_SUPPORT: bool | None = None


def _grounding_supports_frame_scale() -> bool:
    """当前 ``grounding.base`` 是否支持 ``GroundingRequest.frame_scale``（增量字段）。

    gui-grounder 2026-12-17 更新：缩略帧（如 1024x640 对应 2560x1600 屏）需传
    ``frame_scale=(screen_w/frame_w, screen_h/frame_h)``，适配器才会把结果乘回整屏物理像素。
    旧版 base 没有该字段时，本模块降级为“不传 screen_size，让 grounder 把该帧当整屏”，
    结果按帧像素解析（归一化位置仍正确），避免把局部像素误当整屏像素缩小。
    """
    global _FRAME_SCALE_SUPPORT
    if _FRAME_SCALE_SUPPORT is not None:
        return _FRAME_SCALE_SUPPORT
    supported = False
    base = _import_grounding_base()
    req_cls = getattr(base, "GroundingRequest", None) if base is not None else None
    if req_cls is not None:
        fields = getattr(req_cls, "__dataclass_fields__", None)
        if isinstance(fields, Mapping):
            supported = "frame_scale" in fields
        else:
            try:
                supported = "frame_scale" in inspect.signature(req_cls).parameters
            except (TypeError, ValueError):
                supported = False
    _FRAME_SCALE_SUPPORT = bool(supported)
    return _FRAME_SCALE_SUPPORT


def _build_grounding_request(
    frame: FrameLike,
    target: str,
    *,
    request_id: str | None,
    screen_origin: tuple[int, int],
    screen_size: tuple[int, int] | None,
    frame_scale: tuple[float, float] | None = None,
) -> Any:
    screenshot = _unwrap_frame(frame)
    fs = (float(frame_scale[0]), float(frame_scale[1])) if frame_scale is not None else (1.0, 1.0)
    base = _import_grounding_base()
    if base is not None and hasattr(base, "GroundingRequest"):
        kwargs: dict[str, Any] = {
            "screenshot": screenshot,
            "instruction": target,
            "screen_origin": tuple(screen_origin),
            "screen_size": tuple(screen_size) if screen_size is not None else None,
            "request_id": request_id,
            "extra": {},
        }
        if fs != (1.0, 1.0) and _grounding_supports_frame_scale():
            kwargs["frame_scale"] = fs
        try:
            return base.GroundingRequest(**kwargs)
        except Exception:
            pass
    return _FallbackRequest(
        screenshot=screenshot,
        instruction=target,
        screen_origin=tuple(screen_origin),
        screen_size=tuple(screen_size) if screen_size is not None else None,
        request_id=request_id,
        extra={},
        frame_scale=fs,
    )


_FRAME_PARAM_NAMES = {
    "frame",
    "frames",
    "image",
    "img",
    "images",
    "screenshot",
    "screen",
    "pixels",
    "picture",
    "observation",
    "shot",
}
_TARGET_PARAM_NAMES = {
    "instruction",
    "target",
    "targets",
    "query",
    "description",
    "desc",
    "text",
    "prompt",
    "goal",
    "command",
    "label",
    "object",
    "spec",
    "what",
}
_REQUEST_PARAM_NAMES = {"request", "req", "grounding_request", "ground_request"}


def _bind_check(fn: Any, *args: Any, **kwargs: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    try:
        sig.bind(*args, **kwargs)
        return True
    except TypeError:
        return False


def _call_with_frame_target(
    fn: Any, frame: FrameLike, target: str, extra_kwargs: Mapping[str, Any] | None = None
) -> Any:
    """按参数名 / 位置宽容调用 ``fn(frame, target)`` 风格的 grounder。"""
    extra_kwargs = dict(extra_kwargs or {})
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(frame, target)

    params = list(sig.parameters.values())
    try:
        # 1) 关键字映射：按参数名识别 frame / target / 可选透传参数。
        kw: dict[str, Any] = {}
        covered = True
        target_hits = 0
        frame_hits = 0
        for p in params:
            if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            low = p.name.lower()
            if low in _FRAME_PARAM_NAMES:
                kw[p.name] = frame
                frame_hits += 1
            elif low in _TARGET_PARAM_NAMES:
                kw[p.name] = target
                target_hits += 1
            elif low in extra_kwargs:
                kw[p.name] = extra_kwargs[low]
            elif p.default is inspect.Parameter.empty and p.kind not in (
                inspect.Parameter.VAR_KEYWORD,
            ):
                covered = False
                break
        if covered and frame_hits and target_hits and len(kw) >= 2:
            try:
                sig.bind(**kw)
            except TypeError:
                pass
            else:
                return fn(**kw)

        # 2) 位置调用：若第一个参数名明显是 instruction/target，则交换顺序。
        first_is_target = bool(params) and (
            params[0].name.lower() in _TARGET_PARAM_NAMES
            and params[0].name.lower() not in _FRAME_PARAM_NAMES
        )
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        accepted_kw: dict[str, Any] = {}
        for name, val in extra_kwargs.items():
            if any(
                p.name == name
                and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
                for p in params
            ) or has_var_kw:
                accepted_kw[name] = val
        orders: list[list[Any]] = [[target, frame], [frame, target]] if first_is_target else [[frame, target]]
        for args in orders:
            try:
                sig.bind(*args, **accepted_kw)
            except TypeError:
                continue
            return fn(*args, **accepted_kw)
    except (TypeError, ValueError):
        pass
    return fn(frame, target)


def _call_grounder(
    grounder: Any,
    frame: FrameLike,
    target: str,
    *,
    request_id: str | None,
    screen_origin: tuple[int, int],
    screen_size: tuple[int, int] | None,
    frame_scale: tuple[float, float] | None = None,
) -> Any:
    """宽容调用各种形态的 grounder，返回其原始结果（异常交给调用方处理）。"""
    if grounder is None:
        raise TypeError("grounder is None")
    # 统一把帧包装（如 vision_stream.ScreenFrame 的 .jpeg）解成 PIL/ndarray 再交给 grounder。
    frame = _unwrap_frame(frame)
    extra = {"request_id": request_id, "screen_origin": tuple(screen_origin)}
    if screen_size is not None:
        extra["screen_size"] = tuple(screen_size)
    if frame_scale is not None and tuple(frame_scale) != (1.0, 1.0):
        extra["frame_scale"] = (float(frame_scale[0]), float(frame_scale[1]))

    ground_fn = getattr(grounder, "ground", None)
    if callable(ground_fn):
        try:
            params = [p for p in inspect.signature(ground_fn).parameters.values()]
        except (TypeError, ValueError):
            params = []
        first_name = params[0].name.lower() if params else ""
        if first_name in _REQUEST_PARAM_NAMES:
            return ground_fn(
                _build_grounding_request(
                    frame,
                    target,
                    request_id=request_id,
                    screen_origin=screen_origin,
                    screen_size=screen_size,
                    frame_scale=frame_scale,
                )
            )
        if first_name in _FRAME_PARAM_NAMES:
            return _call_with_frame_target(ground_fn, frame, target, extra)
        # 未知签名：优先尝试单参 request（grounding 契约），不匹配再按 (frame, target)。
        req = _build_grounding_request(
            frame, target, request_id=request_id, screen_origin=screen_origin,
            screen_size=screen_size, frame_scale=frame_scale,
        )
        if _bind_check(ground_fn, req) and not _bind_check(ground_fn, frame, target):
            return ground_fn(req)
        if _bind_check(ground_fn, frame, target):
            return _call_with_frame_target(ground_fn, frame, target, extra)
        return ground_fn(req)

    for name in ("locate", "ground_target", "predict", "find", "detect"):
        fn = getattr(grounder, name, None)
        if callable(fn):
            return _call_with_frame_target(fn, frame, target, extra)

    if callable(grounder) and not isinstance(grounder, type):
        return _call_with_frame_target(grounder, frame, target, extra)
    raise TypeError(
        "grounder must implement ground(request), locate(frame, instruction), "
        "or be a callable(frame, instruction)"
    )


def _raw_get(raw: Any, *names: str, default: Any = None) -> Any:
    """从 dict / 对象中按多个候选字段名取值（跳过 None）。"""
    if raw is None:
        return default
    if isinstance(raw, Mapping):
        for n in names:
            if n in raw and raw[n] is not None:
                return raw[n]
        return default
    for n in names:
        try:
            v = getattr(raw, n)
        except Exception:
            continue
        if v is not None:
            return v
    return default


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _parse_vector(value: Any, kind: str) -> tuple[float, ...] | None:
    """解析点 ``(x, y)`` 或框 ``(x1, y1, x2, y2)``（支持 list/tuple/dict）。"""
    if value is None:
        return None
    if isinstance(value, Mapping):
        low = {str(k).lower(): v for k, v in value.items()}
        if kind == "point":
            if "x" in low and "y" in low:
                x, y = _to_finite_float(low["x"]), _to_finite_float(low["y"])
                if x is not None and y is not None:
                    return (x, y)
            return None
        pairs = (
            ("x1", "y1", "x2", "y2"),
            ("left", "top", "right", "bottom"),
        )
        for keys in pairs:
            if all(k in low for k in keys):
                vals = [_to_finite_float(low[k]) for k in keys]
                if all(v is not None for v in vals):
                    return tuple(vals)  # type: ignore[return-value]
        for xk, yk, wk, hk in (("x", "y", "w", "h"), ("x", "y", "width", "height")):
            if all(k in low for k in (xk, yk, wk, hk)):
                vals = [_to_finite_float(low[k]) for k in (xk, yk, wk, hk)]
                if all(v is not None for v in vals):
                    x, y, w, h = vals  # type: ignore[misc]
                    return (x, y, x + w, y + h)  # type: ignore[operator]
        return None
    if isinstance(value, (list, tuple)):
        vals = [_to_finite_float(v) for v in value]
        if any(v is None for v in vals):
            return None
        nums = [float(v) for v in vals if v is not None]
        if kind == "point":
            if len(nums) == 2:
                return (nums[0], nums[1])
            return None
        if len(nums) == 4:
            return (nums[0], nums[1], nums[2], nums[3])
        return None
    # numpy array 等可迭代数值序列
    try:
        seq = list(value)
    except TypeError:
        return None
    return _parse_vector(seq, kind)


def _norm_coord_space(space: Any) -> str | None:
    if space is None:
        return None
    s = str(space).strip().lower().replace("-", "_").replace(" ", "_")
    if s in {"screen_px", "screen", "screenpx", "screen_pixels", "monitor_px", "screen_coords"}:
        return "screen_px"
    if s in {
        "pixel",
        "pixels",
        "px",
        "frame_px",
        "local_px",
        "image_px",
        "screenshot_px",
        "frame",
        "frame_coords",
    }:
        return "frame_px"
    if s in {
        "norm_1000",
        "normalized_1000",
        "norm1000",
        "0_1000",
        "1000",
        "norm_0_1000",
        "normalized_0_1000",
    }:
        return "norm_1000"
    if s in {"norm_1", "normalized_1", "norm1", "0_1", "relative", "fraction", "ratio", "normalized"}:
        return "norm_1"
    return None


def _parse_grounding(
    raw: Any,
    frame_w: int,
    frame_h: int,
    *,
    screen_w: int | None = None,
    screen_h: int | None = None,
    screen_origin: tuple[int, int] = (0, 0),
    default_space: str = "auto",
    tolerance: float = 4.0,
    request_id: str | None = None,
) -> GroundingHit:
    """把任意 grounder 原始结果规范化为帧像素坐标的 :class:`GroundingHit`。"""
    fw = max(1, int(frame_w))
    fh = max(1, int(frame_h))
    sw = max(1, int(screen_w if screen_w is not None else fw))
    sh = max(1, int(screen_h if screen_h is not None else fh))
    ox, oy = float(screen_origin[0]), float(screen_origin[1])
    tol = max(0.0, float(tolerance))

    def fail(reason: str, error: str, *, backend: str = "", reported: float | None = None) -> GroundingHit:
        return GroundingHit(
            ok=False,
            reason=reason,
            error=error,
            raw=raw,
            request_id=request_id,
            backend=backend,
            reported_latency_ms=reported,
        )

    if raw is None:
        return fail("grounding_failed", "grounder returned None")
    # 纯数值序列简写： (x, y) 或 (x1, y1, x2, y2)
    if isinstance(raw, (list, tuple)):
        nums = [_to_finite_float(v) for v in raw]
        if raw and all(v is not None for v in nums):
            if len(raw) == 2:
                raw = {"ok": True, "point": list(raw)}
            elif len(raw) == 4:
                raw = {"ok": True, "bbox": list(raw)}

    backend = str(_raw_get(raw, "backend", "model", "name", default="") or "")
    reported_raw = _raw_get(raw, "latency_ms", "elapsed_ms", "ms", default=None)
    reported = _to_finite_float(reported_raw)

    ok_flag = _raw_get(raw, "ok", "success", "found", default=None)
    if ok_flag is False:
        err = _raw_get(raw, "error", "reason", "message", "detail", default="grounder reported failure")
        return fail("grounding_failed", str(err)[:500], backend=backend, reported=reported)

    bbox_raw = _raw_get(raw, "bbox", "box", "bounds", "rect", default=None)
    point_raw = _raw_get(raw, "point", "center", "click_point", "xy", "position", default=None)
    if point_raw is None:
        px = _raw_get(raw, "x", default=None)
        py = _raw_get(raw, "y", default=None)
        if px is not None and py is not None:
            point_raw = (px, py)

    bbox_vec = _parse_vector(bbox_raw, "bbox") if bbox_raw is not None else None
    point_vec = _parse_vector(point_raw, "point") if point_raw is not None else None
    if bbox_vec is not None:
        if bbox_vec[2] < bbox_vec[0]:
            bbox_vec = (bbox_vec[2], bbox_vec[1], bbox_vec[0], bbox_vec[3])
        if bbox_vec[3] < bbox_vec[1]:
            bbox_vec = (bbox_vec[0], bbox_vec[3], bbox_vec[2], bbox_vec[1])

    # ---- 坐标空间判定 -------------------------------------------------------
    explicit = _norm_coord_space(_raw_get(raw, "coord_space", "coordinate_space", "space", "coordinates", default=None))
    space = explicit or _norm_coord_space(default_space) or None
    if space is None:
        # 安全默认：未声明坐标空间时一律按“帧像素”解释；绝不用数值启发式把
        # 越界像素猜成 0..1000 / 0..1（否则可能把画面外坐标钳到边缘误点）。
        # 需要 0..1000 / 0..1 / 整屏物理像素的 grounder 请在结果里带 coord_space，
        # 或构造时传 grounder_coord_space=...（grounding.base 契约恒带 screen_px）。
        space = "frame_px"

    def to_frame(px: float, py: float) -> tuple[float, float] | None:
        """原始坐标 → 帧像素；越界（超出容差）返回 None，不做静默钳制。"""
        if space == "norm_1000":
            fx = min(max(float(px), 0.0), 1000.0) / 1000.0 * fw
            fy = min(max(float(py), 0.0), 1000.0) / 1000.0 * fh
        elif space == "norm_1":
            fx = min(max(float(px), 0.0), 1.0) * fw
            fy = min(max(float(py), 0.0), 1.0) * fh
        elif space == "screen_px":
            sx = float(px) - ox
            sy = float(py) - oy
            ts = tol * max(1.0, sw / float(fw), sh / float(fh))
            if sx < -ts or sx > sw + ts or sy < -ts or sy > sh + ts:
                return None
            fx = sx * fw / float(sw)
            fy = sy * fh / float(sh)
        else:  # frame_px
            if (
                float(px) < -tol
                or float(px) > fw + tol
                or float(py) < -tol
                or float(py) > fh + tol
            ):
                return None
            fx, fy = float(px), float(py)
        return (fx, fy)

    def clamp_point(fx: float, fy: float) -> tuple[float, float]:
        return (
            min(max(float(fx), 0.0), float(max(fw - 1, 0))),
            min(max(float(fy), 0.0), float(max(fh - 1, 0))),
        )

    def clamp_bbox(b: tuple[float, float, float, float]) -> tuple[float, float, float, float] | None:
        a = to_frame(b[0], b[1])
        c = to_frame(b[2], b[3])
        if a is None or c is None:
            # 允许局部越界：裁剪到帧内；若完全在外则丢弃。
            raw_x1, raw_y1, raw_x2, raw_y2 = b
            if space in ("frame_px", "screen_px"):
                # 粗略判断是否完全在画面外
                if space == "frame_px":
                    if raw_x2 < -tol or raw_x1 > fw + tol or raw_y2 < -tol or raw_y1 > fh + tol:
                        return None
                else:
                    if raw_x2 - ox < -tol or raw_x1 - ox > sw + tol or raw_y2 - oy < -tol or raw_y1 - oy > sh + tol:
                        return None
            a = to_frame(min(max(b[0], 0.0), fw), min(max(b[1], 0.0), fh)) if space == "frame_px" else None
            c = to_frame(min(max(b[2], 0.0), fw), min(max(b[3], 0.0), fh)) if space == "frame_px" else None
            if a is None or c is None:
                return None
        x1 = min(max(min(a[0], c[0]), 0.0), float(fw))
        y1 = min(max(min(a[1], c[1]), 0.0), float(fh))
        x2 = min(max(max(a[0], c[0]), 0.0), float(fw))
        y2 = min(max(max(a[1], c[1]), 0.0), float(fh))
        if x2 - x1 < 0.5 or y2 - y1 < 0.5:
            return None
        return (round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2))

    bbox = clamp_bbox(bbox_vec) if bbox_vec is not None else None
    center: tuple[float, float] | None = None
    if point_vec is not None:
        fp = to_frame(point_vec[0], point_vec[1])
        if fp is not None:
            center = clamp_point(*fp)
    if center is None and bbox is not None:
        center = clamp_point((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)
    if center is None:
        had_coords = bbox_raw is not None or point_raw is not None
        return fail(
            "target_outside_frame" if had_coords else "grounding_failed",
            (
                f"grounded target is outside frame {fw}x{fh} (space={space})"
                if had_coords
                else "grounding result has neither a valid bbox nor a point"
            ),
            backend=backend,
            reported=reported,
        )

    conf_raw = _raw_get(raw, "confidence", "conf", "score", "probability", "prob", default=None)
    confidence: float | None = None
    if conf_raw is not None:
        c = _to_finite_float(conf_raw)
        if c is not None:
            if 1.0 < c <= 100.0:
                c /= 100.0
            confidence = min(max(c, 0.0), 1.0)

    raw_extra = _raw_get(raw, "extra", default=None)
    extra: dict[str, Any] = dict(raw_extra) if isinstance(raw_extra, Mapping) else {}
    return GroundingHit(
        ok=True,
        bbox=bbox,
        center=(round(center[0], 2), round(center[1], 2)),
        confidence=confidence,
        reason="ok",
        latency_ms=0,
        coord_space=space,
        backend=backend,
        raw=raw,
        request_id=request_id,
        reported_latency_ms=reported,
        extra=extra,
    )


# ---------------------------------------------------------------------------
# 执行器与指针结果
# ---------------------------------------------------------------------------
@dataclass
class _ExecOutcome:
    ok: bool
    detail: str = ""
    error: str | None = None
    cancelled: bool = False


def _call_exec_fn(fn: Any, name: str, args: Mapping[str, Any], abort: threading.Event | None) -> Any:
    """宽容调用 ``fn(name, args[, abort])``。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(name, args, abort)
    for call_args in ((name, args, abort), (name, args)):
        try:
            sig.bind(*call_args)
        except TypeError:
            continue
        return fn(*call_args)
    try:
        sig.bind(name, args, abort=abort)
    except TypeError:
        return fn(name, args)
    return fn(name, args, abort=abort)


def _run_executor(
    executor: Any, name: str, args: Mapping[str, Any], abort: threading.Event | None = None
) -> _ExecOutcome:
    """调用真实/伪造执行器并统一成 :class:`_ExecOutcome`；任何异常都不外抛。"""
    if abort is not None and abort.is_set():
        return _ExecOutcome(False, error="用户已停止执行", cancelled=True)
    fn = getattr(executor, "run", None)
    if not callable(fn):
        if callable(executor):
            fn = executor
        else:
            return _ExecOutcome(False, error="executor has neither run() nor __call__")
    try:
        raw = _call_exec_fn(fn, name, args, abort)
    except Exception as exc:  # noqa: BLE001 - 执行器错误必须转成结构化失败
        if type(exc).__name__ == "ActionAborted" or (abort is not None and abort.is_set()):
            return _ExecOutcome(False, error=str(exc) or "用户已停止执行", cancelled=True)
        return _ExecOutcome(False, error=f"{type(exc).__name__}: {exc}")

    if abort is not None and abort.is_set():
        return _ExecOutcome(False, error="用户已停止执行", cancelled=True)
    if isinstance(raw, Mapping):
        ok = bool(raw.get("ok", raw.get("success", False)))
        detail = str(raw.get("detail") or raw.get("message") or "")
        err = raw.get("error")
        if ok:
            return _ExecOutcome(True, detail=detail)
        return _ExecOutcome(False, detail=detail, error=str(err) if err else "executor returned ok=False")
    if raw is None:
        return _ExecOutcome(True)
    if isinstance(raw, bool):
        return _ExecOutcome(raw, error=None if raw else "executor returned False")
    return _ExecOutcome(bool(raw), detail=str(raw))


@dataclass
class AttemptRecord:
    """快眼一次尝试（ground → 可选预览/确认 → click → 验证）的诊断记录。"""

    attempt: int
    reason: str = ""
    confidence: float | None = None
    bbox: tuple[float, float, float, float] | None = None
    center: tuple[float, float] | None = None
    center_norm: tuple[float, float] | None = None
    previewed: bool = False
    confirmed: bool | None = None
    clicked: bool = False
    verified: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "reason": self.reason,
            "confidence": self.confidence,
            "bbox": list(self.bbox) if self.bbox is not None else None,
            "center": list(self.center) if self.center is not None else None,
            "center_norm": list(self.center_norm) if self.center_norm is not None else None,
            "previewed": self.previewed,
            "confirmed": self.confirmed,
            "clicked": self.clicked,
            "verified": self.verified,
            "error": self.error,
        }


@dataclass
class PointerResult:
    """快眼动作的结构化结果（``bbox`` / ``center`` 为帧像素，``center_norm`` 为 0..1000）。"""

    ok: bool
    action: str = "none"
    target: str = ""
    bbox: tuple[float, float, float, float] | None = None
    center: tuple[float, float] | None = None
    center_norm: tuple[float, float] | None = None
    confidence: float | None = None
    latency_ms: int = 0
    attempts: int = 0
    verified: bool = False
    reason: str = ""
    error: str | None = None
    clicked: bool = False
    clicked_count: int = 0
    executed: bool = False
    previewed: bool = False
    needs_clarification: bool = False
    cancelled: bool = False
    change: FrameChange | None = None
    attempt_log: list[AttemptRecord] = field(default_factory=list)
    # 仅 drag 使用：终点信息（bbox/center 仍表示起点目标）。
    to_bbox: tuple[float, float, float, float] | None = None
    to_center: tuple[float, float] | None = None
    to_center_norm: tuple[float, float] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "action": self.action,
            "target": self.target,
            "bbox": list(self.bbox) if self.bbox is not None else None,
            "center": list(self.center) if self.center is not None else None,
            "center_norm": list(self.center_norm) if self.center_norm is not None else None,
            "confidence": self.confidence,
            "latency_ms": self.latency_ms,
            "attempts": self.attempts,
            "verified": bool(self.verified),
            "reason": self.reason,
            "error": self.error,
            "clicked": bool(self.clicked),
            "clicked_count": self.clicked_count,
            "executed": bool(self.executed),
            "previewed": bool(self.previewed),
            "needs_clarification": bool(self.needs_clarification),
            "cancelled": bool(self.cancelled),
            "change": self.change.to_dict() if self.change is not None else None,
            "attempt_log": [a.to_dict() for a in self.attempt_log],
            "to_bbox": list(self.to_bbox) if self.to_bbox is not None else None,
            "to_center": list(self.to_center) if self.to_center is not None else None,
            "to_center_norm": list(self.to_center_norm) if self.to_center_norm is not None else None,
        }


def _frame_center_norm(center: tuple[float, float] | None, frame_w: int, frame_h: int) -> tuple[float, float] | None:
    """帧像素中心 → executor 0..1000 归一化坐标（与 v1.10 换算一致）。"""
    if center is None:
        return None
    fw = max(1, int(frame_w))
    fh = max(1, int(frame_h))
    nx = min(max(float(center[0]) / fw * 1000.0, 0.0), 1000.0)
    ny = min(max(float(center[1]) / fh * 1000.0, 0.0), 1000.0)
    return (round(nx, 3), round(ny, 3))


# ---------------------------------------------------------------------------
# 快眼：FastVisualPointer
# ---------------------------------------------------------------------------
class FastVisualPointer:
    """快眼：自然语言目标 + 当前帧 → 置信度门控 → 预览/点击 → 新帧验证。

    关键参数
    --------
    grounder:
        纯视觉定位器（``grounding.base.Grounder`` 或 ``locate(frame, instruction)``
        或 callable）。返回坐标为帧像素 / 0..1000 / 0..1 / 整屏物理像素均可，
        推荐带 ``coord_space`` 或使用 ``grounding.base.GroundingResult``。
    executor:
        ``WindowsActionExecutor`` 或任何 ``run(name, args, abort=None) -> dict`` 的
        对象 / callable；伪造执行器用于单测。
    frame_provider:
        ``() -> 当前最新帧``；点击后用它取新帧验证，重试时用它刷新帧。
        ``click`` 若不注入则无法做画面验证：点击成功但 ``verified=False``。
    sleep / clock:
        注入以便单测与确定性计时。
    confidence_threshold:
        ``confidence >= threshold`` 才允许点击；``None``（缺失）按低置信度处理。
        默认 0.70：依据 ``docs/GROUNDING_MODELS.md`` §7.5 的合成实测（bbox-only 置信度
        未校准、弱区分度：≥0.70 时 4bit 保留 76% 命中、精确率约 91%；≥0.75 精确率 100%
        但只覆盖约 1/3），**必须按实际 grounder/后端在真实桌面样本上重新校准**。
    low_confidence_action:
        ``"preview"``（默认）：低置信度时只 ``mouse_move`` 到候选位置供用户/慢脑
        看落点，不点击、返回 ``needs_clarification=True``；``"stop"``：什么都不做。
    preview:
        True 时先 ``mouse_move`` 再 ``click_here``；False 时直接 ``click(normalized)``。
    confirm_preview:
        True 时预览移动后取新帧重新定位，只有仍高置信且位置一致才点击（更慢更稳）。
    verify:
        ``"change"``（默认）点击后等待新帧对比；``"none"`` 跳过验证（``ok`` 仍可为
        True，但 ``verified=False``）。
    max_attempts:
        总尝试次数（默认 2 = 首次 + 重试一次）。仅“未点击/未执行”的失败会重试：
        grounding 失败、预览未确认、执行器报错。点击已派发但新帧没看到变化时
        **不会自动再点一次**（``ok=True, verified=False``），交由慢脑决定。
    screen_size:
        整屏物理像素 ``(w, h)``。输入帧是整屏缩略帧（如 1024x640 对应 2560x1600）时
        传入；新版 ``grounding.base`` 下会自动附 ``frame_scale=(sw/fw, sh/fh)``，
        grounder 返回整屏物理像素，快眼再换回帧像素/0..1000。不传则默认帧即整屏。
        旧版 base（无 ``frame_scale``）会降级为不传 ``screen_size``、把该帧当整屏
        （结果按帧像素解析，归一化位置仍正确）。
    """

    def __init__(
        self,
        grounder: Any,
        executor: Any,
        *,
        frame_provider: Callable[[], FrameLike] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.perf_counter,
        confidence_threshold: float = 0.70,
        low_confidence_action: str = "preview",
        preview: bool = True,
        preview_delay: float = 0.05,
        confirm_preview: bool = False,
        confirm_tolerance_px: float = 24.0,
        settle_delay: float = 0.25,
        verify_delays: Sequence[float] | None = None,
        retry_delay: float = 0.12,
        max_attempts: int = 2,
        verify: str = "change",
        refresh_on_retry: bool = True,
        change_thresholds: ChangeThresholds = DEFAULT_CHANGE_THRESHOLDS,
        screen_size: tuple[int, int] | None = None,
        grounder_coord_space: str = "auto",
        out_of_frame_tolerance_px: float = 4.0,
        request_id_prefix: str = "vp",
    ) -> None:
        if grounder is None:
            raise ValueError("FastVisualPointer requires a grounder")
        if executor is None:
            raise ValueError("FastVisualPointer requires an executor")
        if not (0.0 <= float(confidence_threshold) <= 1.0):
            raise ValueError("confidence_threshold must be within 0..1")
        if int(max_attempts) < 1:
            raise ValueError("max_attempts must be >= 1")
        if low_confidence_action not in {"preview", "stop"}:
            raise ValueError("low_confidence_action must be 'preview' or 'stop'")
        if verify not in {"change", "none"}:
            raise ValueError("verify must be 'change' or 'none'")
        if confirm_preview and frame_provider is None:
            raise ValueError("confirm_preview=True requires a frame_provider")
        if screen_size is not None:
            try:
                sw, sh = int(screen_size[0]), int(screen_size[1])
            except Exception as exc:  # noqa: BLE001
                raise ValueError("screen_size must be a (width, height) pair") from exc
            if sw <= 0 or sh <= 0:
                raise ValueError("screen_size must be positive")
            screen_size = (sw, sh)

        self.grounder = grounder
        self.executor = executor
        self.frame_provider = frame_provider
        self.sleep = sleep
        self.clock = clock
        self.confidence_threshold = float(confidence_threshold)
        self.low_confidence_action = low_confidence_action
        self.preview = bool(preview)
        self.preview_delay = max(0.0, float(preview_delay))
        self.confirm_preview = bool(confirm_preview)
        self.confirm_tolerance_px = max(0.0, float(confirm_tolerance_px))
        self.settle_delay = max(0.0, float(settle_delay))
        # Optional adaptive verification schedule. Each entry is an additional
        # wait before taking a fresh frame; stop at the first observed change.
        # None keeps the historical single settle_delay behavior.
        if verify_delays is not None:
            try:
                parsed_delays = tuple(max(0.0, float(d)) for d in verify_delays if float(d) >= 0)
            except Exception as exc:  # noqa: BLE001
                raise ValueError("verify_delays must be a sequence of non-negative seconds") from exc
            if not parsed_delays:
                raise ValueError("verify_delays must not be empty")
            self.verify_delays: tuple[float, ...] | None = parsed_delays
        else:
            self.verify_delays = None
        self.retry_delay = max(0.0, float(retry_delay))
        self.max_attempts = int(max_attempts)
        self.verify = verify
        self.refresh_on_retry = bool(refresh_on_retry)
        self.change_thresholds = change_thresholds
        self.screen_size = screen_size
        self.grounder_coord_space = grounder_coord_space
        self.out_of_frame_tolerance_px = max(0.0, float(out_of_frame_tolerance_px))
        self.request_id_prefix = str(request_id_prefix or "vp")
        self._request_seq = 0

    # -- 基础工具 ---------------------------------------------------------
    def _next_request_id(self) -> str:
        self._request_seq += 1
        return f"{self.request_id_prefix}-{self._request_seq:05d}"

    def _elapsed_ms(self, started: float) -> int:
        try:
            return max(0, int(round((self.clock() - started) * 1000.0)))
        except Exception:  # pragma: no cover
            return 0

    def _safe_sleep(self, seconds: float) -> None:
        if seconds and seconds > 0:
            try:
                self.sleep(seconds)
            except Exception:  # pragma: no cover - 注入的 sleep 不应弄崩循环
                pass

    def _fresh_frame(self) -> FrameLike | None:
        if self.frame_provider is None:
            return None
        try:
            return self.frame_provider()
        except Exception:
            return None

    @staticmethod
    def _aborted(abort: threading.Event | None) -> bool:
        return abort is not None and abort.is_set()

    def _dims(self, frame: FrameLike) -> tuple[int, int, int, int]:
        fw, fh = frame_size(frame)
        sw, sh = self.screen_size if self.screen_size is not None else (fw, fh)
        return fw, fh, sw, sh

    def _grounding_space(
        self, frame: FrameLike
    ) -> tuple[int, int, int, int, tuple[int, int] | None, tuple[float, float] | None]:
        """计算本次 grounder 调用应使用的空间参数。

        返回 ``(frame_w, frame_h, parse_screen_w, parse_screen_h, request_screen_size, frame_scale)``。

        * 未配置 ``screen_size``：grounder 把帧当整屏（screen==frame），结果即帧像素。
        * ``screen_size == 帧尺寸``：等价整屏，原样透传。
        * ``screen_size != 帧尺寸`` 且新版 ``grounding.base`` 支持 ``frame_scale``：
          传 ``screen_size`` + ``frame_scale=(screen_w/frame_w, screen_h/frame_h)``，
          grounder 返回整屏物理像素；解析时再换回帧像素/0..1000。
        * 旧版 base 无 ``frame_scale``：降级为不传 ``screen_size``，把该帧当整屏，
          结果按帧像素解析（归一化位置仍正确，只是 grounder 侧不知道整屏物理尺寸）。
        """
        fw, fh = frame_size(frame)
        if self.screen_size is None:
            return fw, fh, fw, fh, None, None
        sw, sh = self.screen_size
        if (sw, sh) == (fw, fh):
            return fw, fh, sw, sh, self.screen_size, None
        if _grounding_supports_frame_scale():
            return fw, fh, sw, sh, self.screen_size, (sw / float(fw), sh / float(fh))
        # 旧版 grounder：不传 screen_size，避免“局部像素被误当整屏像素再缩小”。
        return fw, fh, fw, fh, None, None

    def locate(self, frame: FrameLike, target: str, *, request_id: str | None = None) -> GroundingHit:
        """单次调用 grounder 并规范化结果（不做阈值门控、不重试、不动鼠标）。"""
        target = str(target or "").strip()
        rid = request_id or self._next_request_id()
        started = self.clock()
        try:
            fw, fh, sw, sh, req_screen, fscale = self._grounding_space(frame)
        except Exception as exc:  # noqa: BLE001
            return GroundingHit(ok=False, reason="invalid_frame", error=f"{type(exc).__name__}: {exc}", request_id=rid)
        try:
            raw = _call_grounder(
                self.grounder,
                frame,
                target,
                request_id=rid,
                screen_origin=(0, 0),
                screen_size=req_screen,
                frame_scale=fscale,
            )
        except Exception as exc:  # noqa: BLE001
            return GroundingHit(
                ok=False,
                reason="grounding_error",
                error=f"{type(exc).__name__}: {exc}",
                latency_ms=self._elapsed_ms(started),
                request_id=rid,
            )
        hit = _parse_grounding(
            raw,
            fw,
            fh,
            screen_w=sw,
            screen_h=sh,
            screen_origin=(0, 0),
            default_space=self.grounder_coord_space,
            tolerance=self.out_of_frame_tolerance_px,
            request_id=rid,
        )
        hit.latency_ms = self._elapsed_ms(started)
        return hit

    def _execute(self, name: str, args: Mapping[str, Any], abort: threading.Event | None) -> _ExecOutcome:
        return _run_executor(self.executor, name, args, abort)

    def _retry_frame(self, frame: FrameLike, abort: threading.Event | None, *, wait: bool = True) -> FrameLike:
        if self.frame_provider is None or not self.refresh_on_retry:
            return frame
        if wait:
            self._safe_sleep(self.retry_delay)
        if self._aborted(abort):
            return frame
        fresh = self._fresh_frame()
        return fresh if fresh is not None else frame

    def _set_hit_fields(
        self, result: PointerResult, hit: GroundingHit, fw: int, fh: int
    ) -> None:
        result.bbox = hit.bbox
        result.center = hit.center
        result.center_norm = _frame_center_norm(hit.center, fw, fh)
        result.confidence = hit.confidence

    def _cancelled_result(self, result: PointerResult, started: float) -> PointerResult:
        result.cancelled = True
        result.ok = False
        result.reason = "cancelled"
        result.error = "用户已停止执行"
        result.latency_ms = self._elapsed_ms(started)
        return result

    # -- 动作：移动（预览，不点击） ---------------------------------------
    def move(
        self,
        frame: FrameLike,
        target: str,
        *,
        preview: bool | None = None,
        abort: threading.Event | None = None,
    ) -> PointerResult:
        """把鼠标移动到目标（仅预览/悬停，不点击）；低置信度也允许移动并标记待确认。"""
        started = self.clock()
        target = str(target or "").strip()
        result = PointerResult(ok=False, action="move", target=target, reason="not_started")
        if not target:
            result.reason = "missing_target"
            result.error = "target description is empty"
            return result
        try:
            fw, fh, _, _ = self._dims(frame)
        except Exception as exc:  # noqa: BLE001
            result.reason = "invalid_frame"
            result.error = f"{type(exc).__name__}: {exc}"
            return result

        last_reason = "grounding_failed"
        last_error: str | None = None
        for attempt in range(1, self.max_attempts + 1):
            if self._aborted(abort):
                result.attempts = attempt - 1
                return self._cancelled_result(result, started)
            hit = self.locate(frame, target)
            result.attempts = attempt
            rec = AttemptRecord(attempt=attempt, reason=hit.reason, confidence=hit.confidence)
            result.confidence = hit.confidence
            norm = _frame_center_norm(hit.center, fw, fh) if hit.ok else None
            if not hit.ok or hit.center is None or norm is None:
                last_reason = hit.reason or "grounding_failed"
                last_error = hit.error
                rec.reason = last_reason
                rec.error = hit.error
                result.attempt_log.append(rec)
                if attempt < self.max_attempts:
                    frame = self._retry_frame(frame, abort)
                continue

            self._set_hit_fields(result, hit, fw, fh)
            rec.bbox, rec.center, rec.center_norm = hit.bbox, hit.center, result.center_norm
            nx, ny = norm
            low = hit.confidence is None or hit.confidence < self.confidence_threshold
            if self._aborted(abort):
                result.attempt_log.append(rec)
                return self._cancelled_result(result, started)
            out = self._execute("mouse_move", {"x": nx, "y": ny}, abort)
            if out.cancelled or self._aborted(abort):
                rec.reason = "cancelled"
                result.attempt_log.append(rec)
                return self._cancelled_result(result, started)
            if not out.ok:
                last_reason = "move_failed"
                last_error = out.error or out.detail or "mouse_move failed"
                rec.reason = last_reason
                rec.error = last_error
                result.attempt_log.append(rec)
                if attempt < self.max_attempts:
                    frame = self._retry_frame(frame, abort)
                continue

            rec.reason = "preview" if low else "moved"
            rec.previewed = True
            result.attempt_log.append(rec)
            result.ok = True
            result.executed = True
            result.previewed = True
            result.clicked = False
            result.needs_clarification = bool(low)
            result.reason = "low_confidence_preview" if low else "moved"
            result.error = None
            result.latency_ms = self._elapsed_ms(started)
            return result

        result.ok = False
        result.reason = last_reason
        result.error = last_error
        result.latency_ms = self._elapsed_ms(started)
        return result

    # -- 动作：点击 -------------------------------------------------------
    def click(
        self,
        frame: FrameLike,
        target: str,
        *,
        clicks: int = 1,
        button: str = "left",
        preview: bool | None = None,
        confirm_preview: bool | None = None,
        verify: str | None = None,
        abort: threading.Event | None = None,
    ) -> PointerResult:
        """在帧中定位 ``target`` 并点击；低置信度绝不点击；点击后等待新帧验证。"""
        started = self.clock()
        target = str(target or "").strip()
        result = PointerResult(ok=False, action="click", target=target, reason="not_started")
        preview = self.preview if preview is None else bool(preview)
        confirm_preview = self.confirm_preview if confirm_preview is None else bool(confirm_preview)
        verify = self.verify if verify is None else str(verify)

        if not target:
            result.reason = "missing_target"
            result.error = "target description is empty"
            return result
        try:
            n_clicks = int(clicks)
        except (TypeError, ValueError):
            n_clicks = 0
        if n_clicks < 1 or n_clicks > 3:
            result.reason = "invalid_clicks"
            result.error = f"clicks must be 1..3, got {clicks!r}"
            return result
        button = str(button or "left").strip().lower()
        if button not in _BUTTONS:
            result.reason = "invalid_button"
            result.error = f"button must be left/right/middle, got {button!r}"
            return result
        if verify not in {"change", "none"}:
            result.reason = "invalid_verify_mode"
            result.error = f"verify must be 'change' or 'none', got {verify!r}"
            return result
        if confirm_preview and self.frame_provider is None:
            result.reason = "preview_unconfirmed"
            result.error = "confirm_preview requires a frame_provider"
            return result
        try:
            fw, fh, _, _ = self._dims(frame)
        except Exception as exc:  # noqa: BLE001
            result.reason = "invalid_frame"
            result.error = f"{type(exc).__name__}: {exc}"
            return result

        last_reason = "grounding_failed"
        last_error: str | None = None
        for attempt in range(1, self.max_attempts + 1):
            if self._aborted(abort):
                result.attempts = attempt - 1
                return self._cancelled_result(result, started)

            hit = self.locate(frame, target)
            result.attempts = attempt
            result.needs_clarification = False
            rec = AttemptRecord(attempt=attempt, reason=hit.reason, confidence=hit.confidence)
            result.confidence = hit.confidence

            norm = _frame_center_norm(hit.center, fw, fh) if hit.ok else None
            if not hit.ok or hit.center is None or norm is None:
                last_reason = hit.reason or "grounding_failed"
                last_error = hit.error
                rec.reason = last_reason
                rec.error = hit.error
                result.attempt_log.append(rec)
                if attempt < self.max_attempts:
                    frame = self._retry_frame(frame, abort)
                continue

            self._set_hit_fields(result, hit, fw, fh)
            rec.bbox, rec.center, rec.center_norm = hit.bbox, hit.center, result.center_norm
            nx, ny = norm

            # ---- 置信度闸门：低置信度 / 缺失置信度绝不点击 ------------------
            low_reason: str | None = None
            if hit.confidence is None:
                low_reason = "missing_confidence"
            elif hit.confidence < self.confidence_threshold:
                low_reason = "low_confidence"
            if low_reason is not None:
                rec.reason = low_reason
                result.needs_clarification = True
                result.verified = False
                result.clicked = False
                result.executed = False
                result.error = (
                    f"confidence {hit.confidence!r} < threshold {self.confidence_threshold}"
                    if hit.confidence is not None
                    else "grounder returned no confidence; treated as low confidence"
                )
                if preview and self.low_confidence_action == "preview":
                    if self._aborted(abort):
                        result.attempt_log.append(rec)
                        return self._cancelled_result(result, started)
                    out = self._execute("mouse_move", {"x": nx, "y": ny}, abort)
                    if out.cancelled or self._aborted(abort):
                        rec.reason = "cancelled"
                        result.attempt_log.append(rec)
                        return self._cancelled_result(result, started)
                    if out.ok:
                        rec.previewed = True
                        result.previewed = True
                        self._safe_sleep(self.preview_delay)
                    else:
                        rec.error = out.error
                result.reason = low_reason
                result.attempt_log.append(rec)
                result.latency_ms = self._elapsed_ms(started)
                return result

            # ---- 预览移动 + 可选确认 --------------------------------------
            previewed = False
            if preview:
                if self._aborted(abort):
                    result.attempt_log.append(rec)
                    return self._cancelled_result(result, started)
                out = self._execute("mouse_move", {"x": nx, "y": ny}, abort)
                if out.cancelled or self._aborted(abort):
                    rec.reason = "cancelled"
                    result.attempt_log.append(rec)
                    return self._cancelled_result(result, started)
                if not out.ok:
                    last_reason = "preview_move_failed"
                    last_error = out.error or out.detail or "mouse_move failed"
                    rec.reason = last_reason
                    rec.error = last_error
                    result.attempt_log.append(rec)
                    if attempt < self.max_attempts:
                        frame = self._retry_frame(frame, abort)
                    continue
                previewed = True
                rec.previewed = True
                result.previewed = True
                self._safe_sleep(self.preview_delay)
                # 预览后的帧作为点击前基线（悬停高亮不算点击效果）。
                fresh = self._fresh_frame()
                if fresh is not None:
                    try:
                        fw2, fh2 = frame_size(fresh)
                        fw, fh = fw2, fh2
                    except Exception:  # noqa: BLE001
                        pass
                    frame = fresh

            if confirm_preview:
                if self._aborted(abort):
                    result.attempt_log.append(rec)
                    return self._cancelled_result(result, started)
                if self.frame_provider is None:
                    rec.reason = "preview_unconfirmed"
                    rec.error = "confirm_preview requires a frame_provider"
                    rec.confirmed = False
                    result.attempt_log.append(rec)
                    last_reason, last_error = "preview_unconfirmed", rec.error
                    break
                conf_hit = self.locate(frame, target)
                conf_ok = (
                    conf_hit.ok
                    and conf_hit.center is not None
                    and conf_hit.confidence is not None
                    and conf_hit.confidence >= self.confidence_threshold
                )
                if conf_ok and conf_hit.center is not None and hit.center is not None:
                    dist = math.hypot(
                        float(conf_hit.center[0]) - float(hit.center[0]),
                        float(conf_hit.center[1]) - float(hit.center[1]),
                    )
                    if dist > self.confirm_tolerance_px:
                        conf_ok = False
                        rec.error = (
                            f"preview confirmation drifted {dist:.1f}px "
                            f"> {self.confirm_tolerance_px:.1f}px"
                        )
                elif not conf_ok:
                    rec.error = conf_hit.error or (
                        f"preview confirmation confidence {conf_hit.confidence!r} below threshold"
                    )
                rec.confirmed = bool(conf_ok)
                if not conf_ok:
                    rec.reason = "preview_unconfirmed"
                    last_reason = "preview_unconfirmed"
                    last_error = rec.error
                    result.needs_clarification = True
                    result.attempt_log.append(rec)
                    if attempt < self.max_attempts:
                        continue
                    break

            # ---- 派发点击 --------------------------------------------------
            if self._aborted(abort):
                result.attempt_log.append(rec)
                return self._cancelled_result(result, started)
            if preview:
                out = self._execute("click_here", {"button": button, "clicks": n_clicks}, abort)
            else:
                out = self._execute(
                    "click", {"x": nx, "y": ny, "button": button, "clicks": n_clicks}, abort
                )
            if out.cancelled or self._aborted(abort):
                rec.reason = "cancelled"
                result.attempt_log.append(rec)
                return self._cancelled_result(result, started)
            if not out.ok:
                last_reason = "click_failed"
                last_error = out.error or out.detail or "click failed"
                rec.reason = last_reason
                rec.error = last_error
                result.attempt_log.append(rec)
                if attempt < self.max_attempts:
                    fresh = self._fresh_frame()
                    if fresh is not None:
                        frame = fresh
                continue

            # 点击已成功派发：不再自动重复点击（避免二次触发已生效的切换控件）。
            rec.clicked = True
            result.clicked = True
            result.clicked_count += 1
            result.executed = True
            result.ok = True
            result.error = None

            if verify == "change" and self.frame_provider is not None:
                # Adaptive polling: return as soon as a fresh frame shows the
                # expected change; keep polling for slow UI up to the schedule.
                delays = self.verify_delays if self.verify_delays is not None else (self.settle_delay,)
                after = None
                change = None
                for delay in delays:
                    self._safe_sleep(delay)
                    if self._aborted(abort):
                        rec.reason = "cancelled"
                        result.attempt_log.append(rec)
                        return self._cancelled_result(result, started)
                    after = self._fresh_frame()
                    if after is None:
                        continue
                    change = frame_change(frame, after, bbox=hit.bbox, thresholds=self.change_thresholds)
                    result.change = change
                    if change is not None and is_visual_change(change, self.change_thresholds):
                        break
                result.change = change
                if change is None:
                    result.verified = False
                    result.reason = "clicked_unverified"
                elif is_visual_change(change, self.change_thresholds):
                    result.verified = True
                    result.reason = "ok"
                else:
                    result.verified = False
                    result.reason = "clicked_no_visible_change"
            else:
                result.verified = False
                result.reason = "clicked_unverified"

            rec.verified = result.verified
            rec.reason = result.reason
            result.attempt_log.append(rec)
            result.latency_ms = self._elapsed_ms(started)
            return result

        result.ok = False
        result.clicked = False
        result.executed = False
        result.verified = False
        result.reason = last_reason
        result.error = last_error
        result.latency_ms = self._elapsed_ms(started)
        return result

    # -- 动作：拖拽（起点与终点都由快眼定位） -----------------------------
    def drag(
        self,
        frame: FrameLike,
        from_target: str,
        to_target: str,
        *,
        button: str = "left",
        preview: bool | None = None,
        verify: str | None = None,
        abort: threading.Event | None = None,
    ) -> PointerResult:
        """从 ``from_target`` 拖到 ``to_target``；任一目标低置信度都不拖。"""
        started = self.clock()
        from_target = str(from_target or "").strip()
        to_target = str(to_target or "").strip()
        result = PointerResult(ok=False, action="drag", target=from_target, reason="not_started")
        preview = self.preview if preview is None else bool(preview)
        verify = self.verify if verify is None else str(verify)
        if not from_target or not to_target:
            result.reason = "missing_target"
            result.error = "drag requires both from_target and to_target"
            return result
        button = str(button or "left").strip().lower()
        if button not in _BUTTONS:
            result.reason = "invalid_button"
            result.error = f"button must be left/right/middle, got {button!r}"
            return result
        if verify not in {"change", "none"}:
            result.reason = "invalid_verify_mode"
            result.error = f"verify must be 'change' or 'none', got {verify!r}"
            return result
        try:
            fw, fh, _, _ = self._dims(frame)
        except Exception as exc:  # noqa: BLE001
            result.reason = "invalid_frame"
            result.error = f"{type(exc).__name__}: {exc}"
            return result

        last_reason = "grounding_failed"
        last_error: str | None = None
        for attempt in range(1, self.max_attempts + 1):
            if self._aborted(abort):
                result.attempts = attempt - 1
                return self._cancelled_result(result, started)
            hit_from = self.locate(frame, from_target)
            result.attempts = attempt
            rec = AttemptRecord(attempt=attempt, reason=hit_from.reason, confidence=hit_from.confidence)
            result.confidence = hit_from.confidence
            from_norm = _frame_center_norm(hit_from.center, fw, fh) if hit_from.ok else None
            if not hit_from.ok or hit_from.center is None or from_norm is None:
                last_reason = hit_from.reason or "grounding_failed"
                last_error = hit_from.error
                rec.reason = last_reason
                rec.error = last_error
                result.attempt_log.append(rec)
                if attempt < self.max_attempts:
                    frame = self._retry_frame(frame, abort)
                continue
            hit_to = self.locate(frame, to_target)
            to_norm = _frame_center_norm(hit_to.center, fw, fh) if hit_to.ok else None
            if not hit_to.ok or hit_to.center is None or to_norm is None:
                last_reason = hit_to.reason or "grounding_failed"
                last_error = hit_to.error
                rec.reason = last_reason
                rec.error = last_error
                result.attempt_log.append(rec)
                if attempt < self.max_attempts:
                    frame = self._retry_frame(frame, abort)
                continue

            self._set_hit_fields(result, hit_from, fw, fh)
            result.to_bbox = hit_to.bbox
            result.to_center = hit_to.center
            result.to_center_norm = to_norm
            rec.bbox, rec.center, rec.center_norm = hit_from.bbox, hit_from.center, result.center_norm
            nx1, ny1 = from_norm
            nx2, ny2 = to_norm

            def low_reason(h: GroundingHit) -> str | None:
                if h.confidence is None:
                    return "missing_confidence"
                if h.confidence < self.confidence_threshold:
                    return "low_confidence"
                return None

            lr = low_reason(hit_from) or low_reason(hit_to)
            if lr is not None:
                rec.reason = lr
                result.needs_clarification = True
                result.clicked = False
                result.executed = False
                result.error = (
                    f"drag target confidence below threshold {self.confidence_threshold}"
                )
                if preview and self.low_confidence_action == "preview":
                    if self._aborted(abort):
                        result.attempt_log.append(rec)
                        return self._cancelled_result(result, started)
                    # 只把鼠标移到“起点候选”，不按住/不拖动。
                    out = self._execute("mouse_move", {"x": nx1, "y": ny1}, abort)
                    if out.cancelled or self._aborted(abort):
                        rec.reason = "cancelled"
                        result.attempt_log.append(rec)
                        return self._cancelled_result(result, started)
                    if out.ok:
                        rec.previewed = True
                        result.previewed = True
                        self._safe_sleep(self.preview_delay)
                result.reason = lr
                result.attempt_log.append(rec)
                result.latency_ms = self._elapsed_ms(started)
                return result

            # 预览：移到起点（不按键），刷新基线帧后拖拽。
            if preview:
                if self._aborted(abort):
                    result.attempt_log.append(rec)
                    return self._cancelled_result(result, started)
                out = self._execute("mouse_move", {"x": nx1, "y": ny1}, abort)
                if out.cancelled or self._aborted(abort):
                    rec.reason = "cancelled"
                    result.attempt_log.append(rec)
                    return self._cancelled_result(result, started)
                if not out.ok:
                    last_reason = "preview_move_failed"
                    last_error = out.error or out.detail or "mouse_move failed"
                    rec.reason = last_reason
                    rec.error = last_error
                    result.attempt_log.append(rec)
                    if attempt < self.max_attempts:
                        frame = self._retry_frame(frame, abort)
                    continue
                rec.previewed = True
                result.previewed = True
                self._safe_sleep(self.preview_delay)
                fresh = self._fresh_frame()
                if fresh is not None:
                    frame = fresh

            if self._aborted(abort):
                result.attempt_log.append(rec)
                return self._cancelled_result(result, started)
            out = self._execute(
                "drag",
                {
                    "from_x": nx1,
                    "from_y": ny1,
                    "to_x": nx2,
                    "to_y": ny2,
                    "button": button,
                },
                abort,
            )
            if out.cancelled or self._aborted(abort):
                rec.reason = "cancelled"
                result.attempt_log.append(rec)
                return self._cancelled_result(result, started)
            if not out.ok:
                last_reason = "drag_failed"
                last_error = out.error or out.detail or "drag failed"
                rec.reason = last_reason
                rec.error = last_error
                result.attempt_log.append(rec)
                if attempt < self.max_attempts:
                    frame = self._retry_frame(frame, abort)
                continue

            rec.clicked = True
            result.clicked = True
            result.executed = True
            result.ok = True
            result.error = None

            if verify == "change" and self.frame_provider is not None:
                delays = self.verify_delays if self.verify_delays is not None else (self.settle_delay,)
                after = None
                change = None
                for delay in delays:
                    self._safe_sleep(delay)
                    if self._aborted(abort):
                        rec.reason = "cancelled"
                        result.attempt_log.append(rec)
                        return self._cancelled_result(result, started)
                    after = self._fresh_frame()
                    if after is None:
                        continue
                    change = frame_change(frame, after, bbox=hit_from.bbox, thresholds=self.change_thresholds)
                    result.change = change
                    if change is not None and is_visual_change(change, self.change_thresholds):
                        break
                result.change = change
                if change is None:
                    result.verified = False
                    result.reason = "dragged_unverified"
                elif is_visual_change(change, self.change_thresholds):
                    result.verified = True
                    result.reason = "ok"
                else:
                    result.verified = False
                    result.reason = "dragged_no_visible_change"
            else:
                result.verified = False
                result.reason = "dragged_unverified"

            rec.verified = result.verified
            rec.reason = result.reason
            result.attempt_log.append(rec)
            result.latency_ms = self._elapsed_ms(started)
            return result

        result.ok = False
        result.clicked = False
        result.executed = False
        result.verified = False
        result.reason = last_reason
        result.error = last_error
        result.latency_ms = self._elapsed_ms(started)
        return result


# ---------------------------------------------------------------------------
# 慢脑决策数据结构与规范化
# ---------------------------------------------------------------------------
@dataclass
class PlannerStep:
    """慢脑给出的一步抽象动作（目标描述或文本/按键参数，不含坐标）。"""

    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    target: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"tool": self.tool, "args": dict(self.args)}
        if self.target is not None:
            out["target"] = self.target
        return out


@dataclass
class PlannerDecision:
    """慢脑一次返回：单步或短工具序列（``steps`` 顺序执行，执行完再问慢脑）。"""

    steps: list[PlannerStep] = field(default_factory=list)
    goal: str = ""
    say: str = ""
    done: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "steps": [s.to_dict() for s in self.steps],
            "goal": self.goal,
            "say": self.say,
            "done": self.done,
        }


def _normalize_args(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except Exception as exc:  # noqa: BLE001
            raise DecisionError(f"tool arguments are not valid JSON: {exc}") from exc
        if not isinstance(parsed, Mapping):
            raise DecisionError("tool arguments JSON must be an object")
        return dict(parsed)
    raise DecisionError(f"tool arguments must be an object, got {type(value).__name__}")


def _normalize_step(item: Any) -> PlannerStep:
    if isinstance(item, PlannerStep):
        tool = str(item.tool or "").strip().lower()
        args = dict(item.args or {})
        if item.target is not None and "target" not in args:
            args["target"] = item.target
        if not tool:
            raise DecisionError("planner step is missing a tool name")
        return PlannerStep(tool=tool, args=args, target=item.target)
    if isinstance(item, str):
        raise DecisionError(f"planner step must be an object with a tool, got string {item!r}")
    if not isinstance(item, Mapping):
        raise DecisionError(f"planner step must be an object, got {type(item).__name__}")
    tool_raw = item.get("tool", item.get("action", item.get("name")))
    tool = str(tool_raw or "").strip().lower()
    if not tool:
        raise DecisionError("planner step is missing a tool name")
    if "args" in item or "arguments" in item or "parameters" in item:
        args = _normalize_args(item.get("args", item.get("arguments", item.get("parameters"))))
    else:
        args = {k: v for k, v in item.items() if k not in _META_KEYS}
    for key in _TOPLEVEL_ARG_KEYS:
        if key in item and key not in args and key not in _META_KEYS:
            args[key] = item[key]
    return PlannerStep(tool=tool, args=args)


def normalize_planner_decision(raw: Any) -> PlannerDecision:
    """把慢脑原始返回（PlannerDecision / dict / list）规范化为 :class:`PlannerDecision`。"""
    if isinstance(raw, PlannerDecision):
        steps = [_normalize_step(s) for s in raw.steps]
        if not steps and not raw.done:
            raise DecisionError("PlannerDecision has no steps")
        return PlannerDecision(steps=steps, goal=str(raw.goal or ""), say=str(raw.say or ""), done=bool(raw.done))
    if isinstance(raw, PlannerStep):
        return PlannerDecision(steps=[_normalize_step(raw)])
    if isinstance(raw, (list, tuple)):
        steps = [_normalize_step(s) for s in raw]
        if not steps:
            raise DecisionError("planner returned an empty step list")
        return PlannerDecision(steps=steps)

    if not isinstance(raw, Mapping):
        raise DecisionError(
            "planner must return PlannerDecision, a mapping with 'tool'/'steps', or a list of steps; "
            f"got {type(raw).__name__}"
        )

    goal = str(raw.get("goal") or raw.get("objective") or "")
    say = str(raw.get("say") or raw.get("reply") or raw.get("message") or "")
    steps_raw = raw.get("steps")
    if steps_raw is None:
        steps_raw = raw.get("plan") if isinstance(raw.get("plan"), (list, tuple)) else None
    if steps_raw is None:
        steps_raw = raw.get("actions")
    done_flag = bool(raw.get("done") or raw.get("finish") is True)
    tool_raw = raw.get("tool", raw.get("action", raw.get("name")))

    steps: list[PlannerStep] = []
    if steps_raw is not None:
        if not isinstance(steps_raw, (list, tuple)):
            raise DecisionError("'steps' must be a list of tool steps")
        steps = [_normalize_step(s) for s in steps_raw]
    if tool_raw is not None:
        if steps_raw is not None:
            raise DecisionError("planner returned both 'steps' and a single 'tool'; provide only one")
        step_dict = {k: v for k, v in raw.items() if k not in {"goal", "objective", "say", "reply", "message", "done", "finish", "steps", "plan", "actions"}}
        steps = [_normalize_step(step_dict)]
    elif not steps and done_flag:
        summary = raw.get("summary") or raw.get("reply") or say or ""
        steps = [PlannerStep(tool="finish", args={"summary": str(summary), "success": True})]
    if not steps:
        raise DecisionError("planner returned no steps and no tool")
    return PlannerDecision(steps=steps, goal=goal, say=say, done=done_flag)


# ---------------------------------------------------------------------------
# 工具参数校验（纯视觉：不接受坐标；坐标只能由快眼产生）
# ---------------------------------------------------------------------------
def _as_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes", "y", "on"}:
            return True
        if low in {"false", "0", "no", "n", "off"}:
            return False
    return default


def _as_finite(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise DecisionError(f"{field_name} must be a number, got bool")
    try:
        f = float(value)
    except (TypeError, ValueError) as exc:
        raise DecisionError(f"{field_name} must be a number, got {value!r}") from exc
    if not math.isfinite(f):
        raise DecisionError(f"{field_name} must be finite, got {value!r}")
    return f


def _as_int(value: Any, field_name: str) -> int:
    f = _as_finite(value, field_name)
    if abs(f - round(f)) > 1e-6:
        raise DecisionError(f"{field_name} must be an integer, got {value!r}")
    return int(round(f))


def _need_str(args: Mapping[str, Any], names: Sequence[str], field_name: str) -> str:
    for n in names:
        v = args.get(n)
        if v is None:
            continue
        if not isinstance(v, str):
            raise DecisionError(f"{field_name} must be a string, got {type(v).__name__}")
        s = v.strip()
        if s:
            return s
    raise DecisionError(f"{field_name} is required and must be a non-empty string")


def validate_step(tool: str, args: Mapping[str, Any] | None) -> dict[str, Any]:
    """校验并规范化一步动作参数；不合法抛 :class:`DecisionError`。

    纯视觉协议：``visual_click`` / ``visual_move`` **只接受自然语言 target**；
    若 planner 额外塞了 ``x`` / ``y`` 等坐标键会被忽略（从不传给执行器）。
    """
    tool = str(tool or "").strip().lower()
    if tool not in AGENT_TOOLS:
        raise DecisionError(f"unknown tool {tool!r}; allowed: {sorted(AGENT_TOOLS)}")
    a: dict[str, Any] = dict(args or {})

    if tool == "visual_click":
        target = _need_str(a, ("target", "description"), "target")
        clicks = _as_int(a.get("clicks", 1), "clicks")
        if clicks < 1 or clicks > 3:
            raise DecisionError(f"clicks must be within 1..3, got {clicks}")
        button = str(a.get("button") or "left").strip().lower()
        if button not in _BUTTONS:
            raise DecisionError(f"button must be left/right/middle, got {button!r}")
        expect = _as_bool(a.get("expect_change", a.get("verify", True)), True)
        return {"target": target, "clicks": clicks, "button": button, "expect_change": expect}

    if tool == "visual_move":
        target = _need_str(a, ("target", "description"), "target")
        return {"target": target}

    if tool == "type_text":
        text = a.get("text")
        if not isinstance(text, str) or text == "":
            raise DecisionError("type_text requires a non-empty string 'text'")
        return {"text": text}

    if tool == "press_key":
        key = _need_str(a, ("key",), "key")
        return {"key": key}

    if tool == "scroll":
        if a.get("amount") is None:
            raise DecisionError("scroll requires integer 'amount'")
        amount = _as_int(a.get("amount"), "amount")
        if amount == 0:
            raise DecisionError("scroll amount must not be 0")
        out: dict[str, Any] = {"amount": amount}
        target = a.get("target")
        if target is not None and not (isinstance(target, str) and target.strip()):
            raise DecisionError("scroll target must be a non-empty string when provided")
        if isinstance(target, str) and target.strip():
            out["target"] = target.strip()
        return out

    if tool == "drag":
        from_target = _need_str(a, ("from_target", "from", "start", "source"), "from_target")
        to_target = _need_str(a, ("to_target", "to", "end", "destination"), "to_target")
        button = str(a.get("button") or "left").strip().lower()
        if button not in _BUTTONS:
            raise DecisionError(f"button must be left/right/middle, got {button!r}")
        return {"from_target": from_target, "to_target": to_target, "button": button}

    if tool == "wait":
        seconds = _as_finite(a.get("seconds", 0.3), "seconds")
        seconds = min(max(seconds, 0.0), 10.0)
        return {"seconds": seconds}

    if tool == "finish":
        summary = a.get("summary")
        summary = str(summary).strip() if summary is not None else ""
        summary = (summary or "任务完成")[:1000]
        return {"summary": summary, "success": _as_bool(a.get("success", True), True)}

    if tool == "ask_user":
        question = _need_str(a, ("question", "text", "message"), "question")
        return {"question": question[:500]}

    raise DecisionError(f"unsupported tool {tool!r}")  # pragma: no cover


# ---------------------------------------------------------------------------
# 慢脑上下文 / 结果结构
# ---------------------------------------------------------------------------
@dataclass
class FinishContext:
    """finish 验收器收到的上下文（``frame`` 是 finish 时重新取到的最新帧）。"""

    instruction: str
    summary: str
    goal: str = ""
    frame: FrameLike | None = None
    steps: tuple["StepRecord", ...] = ()
    attempt: int = 1
    finish_rejections: int = 0

    def to_dict(self) -> dict[str, Any]:
        frame_size_px: list[int] | None = None
        if self.frame is not None:
            try:
                frame_size_px = list(frame_size(self.frame))
            except Exception:  # noqa: BLE001
                frame_size_px = None
        return {
            "instruction": self.instruction,
            "summary": self.summary,
            "goal": self.goal,
            "frame_size": frame_size_px,
            "attempt": self.attempt,
            "finish_rejections": self.finish_rejections,
            "steps": [s.to_dict() for s in self.steps],
        }


@dataclass
class FinishVerdict:
    """finish 验收结论。``verified=True`` 只表示“验收器（verifier）明确通过”。"""

    accepted: bool
    verified: bool = False
    mode: str = "none"  # verifier | evidence | declared
    reason: str = ""


@dataclass
class FinishAttempt:
    """一次 finish 声明及其验收结论（拒绝也记录，供遥测/日志）。"""

    attempt: int
    accepted: bool
    verified: bool = False
    mode: str = "none"
    reason: str = ""
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "accepted": bool(self.accepted),
            "verified": bool(self.verified),
            "mode": self.mode,
            "reason": self.reason,
            "summary": self.summary,
        }


@dataclass
class StepRecord:
    """一步动作的回执（也是慢脑下一轮看到的 history / last_observation 来源）。"""

    index: int
    tool: str
    target: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    ok: bool = False
    executed: bool = False
    verified: bool = False
    needs_clarification: bool = False
    reason: str = ""
    detail: str = ""
    error: str | None = None
    pointer: PointerResult | None = None
    change: FrameChange | None = None

    def observation(self) -> dict[str, Any]:
        """给慢脑 ``last_observation`` 的精简回执（无帧像素、可 JSON 序列化）。"""
        out: dict[str, Any] = {
            "index": self.index,
            "tool": self.tool,
            "target": self.target,
            "ok": bool(self.ok),
            "executed": bool(self.executed),
            "verified": bool(self.verified),
            "needs_clarification": bool(self.needs_clarification),
            "reason": self.reason,
            "detail": self.detail,
            "error": self.error,
        }
        if self.pointer is not None:
            out["pointer"] = {
                "ok": bool(self.pointer.ok),
                "center": list(self.pointer.center) if self.pointer.center is not None else None,
                "center_norm": (
                    list(self.pointer.center_norm) if self.pointer.center_norm is not None else None
                ),
                "confidence": self.pointer.confidence,
                "attempts": self.pointer.attempts,
                "verified": bool(self.pointer.verified),
                "reason": self.pointer.reason,
                "previewed": bool(self.pointer.previewed),
                "needs_clarification": bool(self.pointer.needs_clarification),
            }
        return out

    def to_dict(self) -> dict[str, Any]:
        out = self.observation()
        out["args"] = dict(self.args)
        out["change"] = self.change.to_dict() if self.change is not None else None
        out["pointer"] = self.pointer.to_dict() if self.pointer is not None else None
        return out


@dataclass
class PlannerContext:
    """慢脑每轮决策的输入上下文（engine 可转成 prompt / 消息）。"""

    instruction: str
    frame: FrameLike | None = None
    frame_width: int = 0
    frame_height: int = 0
    step: int = 0
    max_steps: int = 12
    goal: str = ""
    history: tuple[StepRecord, ...] = ()
    last_observation: dict[str, Any] | None = None
    finish_rejections: int = 0

    def to_dict(self) -> dict[str, Any]:
        """JSON 友好视图（不含帧像素；包含最新帧尺寸与动作历史）。"""
        return {
            "instruction": self.instruction,
            "frame_size": [self.frame_width, self.frame_height],
            "step": self.step,
            "max_steps": self.max_steps,
            "goal": self.goal,
            "last_observation": self.last_observation,
            "finish_rejections": self.finish_rejections,
            "history": [s.to_dict() for s in self.history],
        }


@dataclass
class TaskResult:
    """一轮纯视觉任务的最终结果（``ok=True`` 仅当 ``status == "completed"``）。"""

    ok: bool
    status: str
    instruction: str = ""
    goal: str = ""
    summary: str = ""
    reason: str = ""
    steps: list[StepRecord] = field(default_factory=list)
    finish_attempts: list[FinishAttempt] = field(default_factory=list)
    finish_accepted: bool = False
    finish_verified: bool = False
    finish_verification: str = "none"  # none | verifier | evidence | declared
    finish_rejections: int = 0
    messages: list[str] = field(default_factory=list)
    needs_user: bool = False
    question: str = ""
    undo_requested: bool = False
    action_steps: int = 0
    verified_actions: int = 0
    latency_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "status": self.status,
            "instruction": self.instruction,
            "goal": self.goal,
            "summary": self.summary,
            "reason": self.reason,
            "steps": [s.to_dict() for s in self.steps],
            "finish_attempts": [a.to_dict() for a in self.finish_attempts],
            "finish_accepted": bool(self.finish_accepted),
            "finish_verified": bool(self.finish_verified),
            "finish_verification": self.finish_verification,
            "finish_rejections": self.finish_rejections,
            "messages": list(self.messages),
            "needs_user": bool(self.needs_user),
            "question": self.question,
            "undo_requested": bool(self.undo_requested),
            "action_steps": self.action_steps,
            "verified_actions": self.verified_actions,
            "latency_ms": self.latency_ms,
        }


@dataclass
class _ActionOutcome:
    record: StepRecord
    frame: FrameLike | None = None
    stop_status: str | None = None  # None | cancelled | needs_clarification | step_failed
    reason: str = ""


# ---------------------------------------------------------------------------
# 慢脑调用适配
# ---------------------------------------------------------------------------
def _call_planner(planner: Any, ctx: PlannerContext) -> Any:
    """宽容调用慢脑：``decide(ctx)`` / ``plan(ctx)`` / callable / 按字段名参数。"""
    fn = None
    for name in ("decide", "plan", "next_step", "next"):
        cand = getattr(planner, name, None)
        if callable(cand):
            fn = cand
            break
    if fn is None and callable(planner) and not isinstance(planner, type):
        fn = planner
    if fn is None:
        raise TypeError(
            "planner must implement decide(context), plan(context), next_step(context), or be callable"
        )
    field_map: dict[str, Any] = {
        "context": ctx,
        "ctx": ctx,
        "frame": ctx.frame,
        "image": ctx.frame,
        "instruction": ctx.instruction,
        "history": ctx.history,
        "steps": ctx.history,
        "last_observation": ctx.last_observation,
        "observation": ctx.last_observation,
        "step": ctx.step,
        "max_steps": ctx.max_steps,
        "goal": ctx.goal,
        "finish_rejections": ctx.finish_rejections,
    }
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(ctx)
    params = list(sig.parameters.values())
    required = [
        p
        for p in params
        if p.default is inspect.Parameter.empty
        and p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    ]
    if len(required) == 0:
        return fn(ctx)
    if len(required) == 1 and required[0].name not in field_map:
        return fn(ctx)
    if all(p.name in field_map for p in required):
        kwargs: dict[str, Any] = {}
        for p in params:
            if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            if p.name in field_map:
                kwargs[p.name] = field_map[p.name]
        try:
            sig.bind(**kwargs)
        except TypeError:
            pass
        else:
            return fn(**kwargs)
    return fn(ctx)


def _call_verifier(verifier: Any, ctx: FinishContext) -> Any:
    """宽容调用验收器：``verifier(ctx)``、``verifier.verify(ctx)`` 或按字段名参数。"""
    fn = None
    if callable(verifier):
        fn = verifier
    else:
        for name in ("verify_finish", "verify", "check", "accept"):
            cand = getattr(verifier, name, None)
            if callable(cand):
                fn = cand
                break
    if fn is None:
        raise TypeError("finish_verifier must be callable or implement verify(context)")
    field_map: dict[str, Any] = {
        "context": ctx,
        "ctx": ctx,
        "finish_context": ctx,
        "instruction": ctx.instruction,
        "summary": ctx.summary,
        "goal": ctx.goal,
        "frame": ctx.frame,
        "image": ctx.frame,
        "steps": ctx.steps,
        "history": ctx.steps,
        "attempt": ctx.attempt,
        "finish_rejections": ctx.finish_rejections,
    }
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(ctx)
    params = list(sig.parameters.values())
    required = [
        p
        for p in params
        if p.default is inspect.Parameter.empty
        and p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    ]
    if len(required) == 0 or not all(p.name in field_map for p in required):
        return fn(ctx)
    kwargs: dict[str, Any] = {}
    for p in params:
        if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if p.name in field_map:
            kwargs[p.name] = field_map[p.name]
    try:
        sig.bind(**kwargs)
    except TypeError:
        return fn(ctx)
    return fn(**kwargs)


def _parse_verdict(raw: Any) -> tuple[bool, str]:
    """解析验收器返回值：bool / (bool, reason) / dict / 带 accepted/ok 的对象。"""
    if isinstance(raw, FinishVerdict):
        return bool(raw.accepted), raw.reason
    if isinstance(raw, bool):
        return raw, "verified" if raw else "verifier_rejected"
    if isinstance(raw, tuple) and raw:
        accepted = bool(raw[0])
        reason = str(raw[1]) if len(raw) > 1 and raw[1] is not None else (
            "verified" if accepted else "verifier_rejected"
        )
        return accepted, reason
    if isinstance(raw, Mapping):
        accepted = None
        for k in ("accepted", "ok", "verified", "pass", "success"):
            if k in raw and raw[k] is not None:
                accepted = bool(raw[k])
                break
        if accepted is None:
            return False, "verifier_returned_no_verdict"
        reason = str(raw.get("reason") or raw.get("error") or raw.get("note") or "")
        return accepted, reason or ("verified" if accepted else "verifier_rejected")
    if isinstance(raw, str):
        accepted = raw.strip().lower() in {"ok", "pass", "passed", "accepted", "verified", "true", "yes"}
        return accepted, raw[:300]
    if raw is None:
        return False, "empty_verdict"
    for k in ("accepted", "ok", "verified", "pass", "success"):
        if hasattr(raw, k):
            try:
                accepted = bool(getattr(raw, k))
            except Exception:  # noqa: BLE001
                continue
            reason = str(getattr(raw, "reason", "") or getattr(raw, "error", "") or "")
            return accepted, reason or ("verified" if accepted else "verifier_rejected")
    return False, f"unsupported_verdict_type:{type(raw).__name__}"


# ---------------------------------------------------------------------------
# 慢脑循环：PureVisionAgent
# ---------------------------------------------------------------------------
class PureVisionAgent:
    """纯视觉 Agent：慢脑规划 → 快眼/键鼠执行 → 新帧 → 直到完成/超限/不确定安全停止。

    典型用法::

        pointer = FastVisualPointer(grounder, executor, frame_provider=get_frame, ...)
        agent = PureVisionAgent(
            planner, pointer=pointer, executor=executor,
            frame_provider=get_frame, finish_verifier=my_verifier,
        )
        result = agent.run("把记事本里的内容保存到桌面")
        if result.ok and result.finish_verified: ...

    参数
    ----
    planner:
        实现 ``decide(context)`` 的慢脑（也接受 ``plan`` / callable）；可选实现
        ``verify_finish(context)`` 作为验收器。
    pointer / grounder:
        传 ``pointer`` 可直接替换快眼（实现 click/move/drag）；否则由 ``grounder`` +
        ``executor`` 自动构造 :class:`FastVisualPointer`，``pointer_options`` 可覆盖
        其调参（如 ``max_attempts`` / ``confirm_preview`` / ``preview_delay``）。
    executor:
        真实 ``WindowsActionExecutor`` 或 fake；键鼠动作与快眼共用。
    frame_provider:
        
        必填；``() -> 最新帧``（PIL/ndarray/带 .image/.jpeg 的帧对象）。
    sleep / clock:
        注入便于测试与计时。``settle_delay`` 为动作后等待新帧的时间。
    finish_verifier:
        ``(FinishContext) -> bool | (bool, reason) | dict``；不传时若 planner 有
        ``verify_finish`` 则自动使用。验收器是 finish 的权威判断。
    require_finish_evidence:
        未配置验收器时（默认 True）启用“画面证据”弱校验：没有任何动作，或最近
        一个非 wait 动作在画面上有可见变化（``visual_move`` 以执行成功为准），才接受
        finish；否则拒绝并回灌给慢脑，超过 ``max_finish_rejections`` 后以
        ``status="unverified"`` 明确报错。设 False 则退化为“信任慢脑声明”。
    max_steps:
        非 finish 动作步数上限（默认 12）；达到上限后仍允许慢脑给出 finish/ask_user，
        但不再执行新的动作。
    max_finish_rejections:
        finish 被拒次数达到该值后停止（默认 2），返回 ``status="unverified"``。
    continue_on_step_failure:
        默认 False：快眼两次失败 / 执行器失败等步骤失败立即安全停止；
        True 时把失败回执交给慢脑重新规划（仍受 max_steps 限制）。
    should_stop:
        额外中断回调（如 ``event.is_set``）；与 ``request_stop()`` 等效。
    on_event:
        可选的轻量事件回调（task_start/planner_request/plan/action/finish_rejected/
        task_end），便于接 telemetry；回调异常会被吞掉，不影响主循环。

    中断 / 撤销占位
    ---------------
    * 运行中随时可调用 :meth:`request_stop`（线程安全，引擎可在 barge-in 时调用），
      在当前步骤边界或快眼执行阶段安全停止，返回 ``status="cancelled"``。
    * :meth:`request_undo` 为撤销占位：在当前步骤边界停止并返回
      ``status="undo_requested", undo_requested=True``，由上层 voice_intents / engine
      读取 ``steps[-1:]]`` 决定 Ctrl+Z / 界面撤销等补偿动作。本模块不自行撤销。
    * 每次 ``run()`` 开始会清空上一次的停止/撤销标记；请在任务运行期间发出信号。
    """

    def __init__(
        self,
        planner: Any,
        *,
        pointer: Any | None = None,
        grounder: Any | None = None,
        executor: Any | None = None,
        frame_provider: Callable[[], FrameLike] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.perf_counter,
        finish_verifier: Any | None = None,
        max_steps: int = 12,
        max_finish_rejections: int = 2,
        settle_delay: float = 0.25,
        verify_actions: bool = True,
        continue_on_step_failure: bool = False,
        require_finish_evidence: bool = True,
        change_thresholds: ChangeThresholds = DEFAULT_CHANGE_THRESHOLDS,
        should_stop: Callable[[], bool] | None = None,
        on_event: Callable[[Mapping[str, Any]], None] | None = None,
        # 自动构造 FastVisualPointer 时的调参
        confidence_threshold: float = 0.70,
        low_confidence_action: str = "preview",
        preview: bool = True,
        confirm_preview: bool = False,
        screen_size: tuple[int, int] | None = None,
        pointer_options: Mapping[str, Any] | None = None,
    ) -> None:
        if planner is None:
            raise ValueError("PureVisionAgent requires a planner")
        if frame_provider is None:
            raise ValueError("PureVisionAgent requires a frame_provider (pure vision needs frames)")
        if executor is None:
            raise ValueError("PureVisionAgent requires an executor")
        if int(max_steps) < 0:
            raise ValueError("max_steps must be >= 0")
        if int(max_finish_rejections) < 1:
            raise ValueError("max_finish_rejections must be >= 1")

        self.planner = planner
        self.executor = executor
        self.frame_provider = frame_provider
        self.sleep = sleep
        self.clock = clock
        self.max_steps = int(max_steps)
        self.max_finish_rejections = int(max_finish_rejections)
        self.settle_delay = max(0.0, float(settle_delay))
        self.verify_actions = bool(verify_actions)
        self.continue_on_step_failure = bool(continue_on_step_failure)
        self.require_finish_evidence = bool(require_finish_evidence)
        self.change_thresholds = change_thresholds
        self._should_stop = should_stop
        self._on_event = on_event

        if finish_verifier is not None:
            self._finish_verifier = finish_verifier
        else:
            cand = getattr(planner, "verify_finish", None)
            self._finish_verifier = cand if callable(cand) else None

        if pointer is not None:
            self._pointer = pointer
        else:
            if grounder is None:
                raise ValueError("PureVisionAgent requires either pointer or grounder")
            opts: dict[str, Any] = {
                "frame_provider": frame_provider,
                "sleep": sleep,
                "clock": clock,
                "confidence_threshold": confidence_threshold,
                "low_confidence_action": low_confidence_action,
                "preview": preview,
                "confirm_preview": confirm_preview,
                "settle_delay": self.settle_delay,
                "change_thresholds": change_thresholds,
                "screen_size": screen_size,
            }
            if pointer_options:
                for k, v in pointer_options.items():
                    if k in {"frame_provider", "sleep", "clock"}:
                        continue
                    opts[k] = v
            self._pointer = FastVisualPointer(grounder, executor, **opts)

        self._stop_event = threading.Event()
        self._undo_event = threading.Event()
        self._stop_reason = "user_stop"

    # -- 中断 / 撤销占位 --------------------------------------------------
    def request_stop(self, reason: str = "user_stop") -> None:
        """请求停止（线程安全）：barge-in / 用户说“停/别动/算了”时由引擎调用。"""
        self._stop_reason = str(reason or "user_stop")
        self._stop_event.set()

    def request_undo(self) -> None:
        """请求撤销（占位）：在当前步骤边界停下并返回 ``undo_requested``。"""
        self._undo_event.set()

    def reset_interrupts(self) -> None:
        """清空停止/撤销标记（``run()`` 开始也会自动清空）。"""
        self._stop_event.clear()
        self._undo_event.clear()
        self._stop_reason = "user_stop"

    def _interrupt_kind(self) -> str | None:
        if self._stop_event.is_set():
            return "stop"
        if self._undo_event.is_set():
            return "undo"
        if self._should_stop is not None:
            try:
                if self._should_stop():
                    return "stop"
            except Exception:  # noqa: BLE001
                pass
        return None

    # -- 小工具 -----------------------------------------------------------
    def _emit(self, event: Mapping[str, Any]) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(dict(event))
        except Exception:  # noqa: BLE001 - 遥测/UI 回调不能影响控制流
            pass

    def _fresh_frame(self) -> FrameLike | None:
        try:
            return self.frame_provider()
        except Exception:  # noqa: BLE001
            return None

    def _fresh_or(self, fallback: FrameLike) -> FrameLike:
        f = self._fresh_frame()
        return f if f is not None else fallback

    def _safe_sleep(self, seconds: float) -> None:
        if seconds and seconds > 0:
            try:
                self.sleep(seconds)
            except Exception:  # noqa: BLE001
                pass

    def _observe_after(self, abort: threading.Event | None, *, settle: bool = True) -> FrameLike | None:
        if settle:
            self._safe_sleep(self.settle_delay)
        if abort is not None and abort.is_set():
            return None
        return self._fresh_frame()

    def _assess_change(
        self, before: FrameLike, after: FrameLike | None, bbox: Sequence[float] | None = None
    ) -> tuple[bool, FrameChange | None]:
        if not self.verify_actions or after is None:
            return False, None
        change = frame_change(before, after, bbox=bbox, thresholds=self.change_thresholds)
        return is_visual_change(change, self.change_thresholds), change

    @staticmethod
    def _pointer_detail(pr: PointerResult) -> str:
        parts = [f"target={pr.target!r}", f"confidence={pr.confidence}", f"attempts={pr.attempts}"]
        if pr.center is not None:
            parts.append(f"center=({pr.center[0]:.0f},{pr.center[1]:.0f})px")
        if pr.center_norm is not None:
            parts.append(f"norm=({pr.center_norm[0]:.1f},{pr.center_norm[1]:.1f})")
        if pr.reason:
            parts.append(f"reason={pr.reason}")
        if pr.verified:
            parts.append("verified")
        if pr.needs_clarification:
            parts.append("needs_clarification")
        return " ".join(parts)

    def _coerce_pointer_result(self, raw: Any, *, action: str, target: str) -> PointerResult:
        """宽容接受自定义 FastPointer 返回的 PointerResult / dict / 属性对象。"""
        if isinstance(raw, PointerResult):
            return raw
        if raw is None:
            return PointerResult(ok=False, action=action, target=target, reason="pointer_returned_none")
        if isinstance(raw, Mapping):
            def g(*names: str, default: Any = None) -> Any:
                for n in names:
                    if n in raw and raw[n] is not None:
                        return raw[n]
                return default

            return PointerResult(
                ok=bool(g("ok", default=False)),
                action=str(g("action", default=action)),
                target=str(g("target", default=target)),
                bbox=tuple(g("bbox")) if g("bbox") is not None else None,  # type: ignore[arg-type]
                center=tuple(g("center")) if g("center") is not None else None,  # type: ignore[arg-type]
                center_norm=tuple(g("center_norm")) if g("center_norm") is not None else None,  # type: ignore[arg-type]
                confidence=g("confidence"),
                latency_ms=int(g("latency_ms", default=0) or 0),
                attempts=int(g("attempts", default=0) or 0),
                verified=bool(g("verified", default=False)),
                reason=str(g("reason", default="") or ""),
                error=g("error"),
                clicked=bool(g("clicked", default=False)),
                clicked_count=int(g("clicked_count", default=0) or 0),
                executed=bool(g("executed", default=False)),
                previewed=bool(g("previewed", default=False)),
                needs_clarification=bool(g("needs_clarification", default=False)),
                cancelled=bool(g("cancelled", default=False)),
            )
        try:
            return PointerResult(
                ok=bool(getattr(raw, "ok", False)),
                action=str(getattr(raw, "action", action)),
                target=str(getattr(raw, "target", target)),
                bbox=getattr(raw, "bbox", None),
                center=getattr(raw, "center", None),
                center_norm=getattr(raw, "center_norm", None),
                confidence=getattr(raw, "confidence", None),
                latency_ms=int(getattr(raw, "latency_ms", 0) or 0),
                attempts=int(getattr(raw, "attempts", 0) or 0),
                verified=bool(getattr(raw, "verified", False)),
                reason=str(getattr(raw, "reason", "") or ""),
                error=getattr(raw, "error", None),
                clicked=bool(getattr(raw, "clicked", False)),
                clicked_count=int(getattr(raw, "clicked_count", 0) or 0),
                executed=bool(getattr(raw, "executed", False)),
                previewed=bool(getattr(raw, "previewed", False)),
                needs_clarification=bool(getattr(raw, "needs_clarification", False)),
                cancelled=bool(getattr(raw, "cancelled", False)),
            )
        except Exception as exc:  # noqa: BLE001
            return PointerResult(
                ok=False, action=action, target=target, reason="pointer_error",
                error=f"unreadable pointer result: {type(exc).__name__}: {exc}",
            )

    def _call_pointer(self, method: str, frame: FrameLike, *args: Any, **kwargs: Any) -> PointerResult:
        """调用快眼方法并做异常/返回值归一化；任何错误都转为失败结果，不崩循环。"""
        action = {"click": "click", "move": "move", "drag": "drag"}.get(method, method)
        target = str(args[0]) if args else str(kwargs.get("target") or "")
        fn = getattr(self._pointer, method, None)
        if not callable(fn):
            return PointerResult(
                ok=False, action=action, target=target, reason="pointer_unavailable",
                error=f"pointer has no method {method}()",
            )
        try:
            sig = inspect.signature(fn)
            if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                kwargs = {k: v for k, v in kwargs.items() if k in sig.parameters}
        except (TypeError, ValueError):
            pass
        try:
            raw = fn(frame, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            return PointerResult(
                ok=False, action=action, target=target, reason="pointer_error",
                error=f"{type(exc).__name__}: {exc}",
            )
        return self._coerce_pointer_result(raw, action=action, target=target)

    # -- 动作执行 ---------------------------------------------------------
    def _execute_action(
        self,
        tool: str,
        args: dict[str, Any],
        frame: FrameLike,
        fw: int,
        fh: int,
        index: int,
    ) -> _ActionOutcome:
        abort = self._stop_event
        target = str(args.get("target") or args.get("from_target") or "")
        rec = StepRecord(index=index, tool=tool, target=target, args=dict(args))
        before = frame

        def cancelled(pr: PointerResult | None = None) -> _ActionOutcome:
            if pr is not None:
                rec.pointer = pr
            rec.ok = False
            rec.executed = bool(pr.executed) if pr is not None else False
            rec.reason = "cancelled"
            rec.error = "用户已停止执行"
            rec.detail = "动作被用户打断/停止"
            return _ActionOutcome(rec, self._fresh_or(before), "cancelled", self._stop_reason or "user_stop")

        def pointer_failed(pr: PointerResult, pr_detail: str) -> _ActionOutcome:
            rec.ok = False
            rec.executed = False
            rec.verified = False
            rec.pointer = pr
            rec.reason = pr.reason or "action_failed"
            rec.error = pr.error
            rec.needs_clarification = bool(pr.needs_clarification)
            rec.detail = pr_detail
            status = "needs_clarification" if pr.needs_clarification else "step_failed"
            return _ActionOutcome(rec, self._fresh_or(before), status, rec.reason)

        if tool == "visual_click":
            pr = self._call_pointer(
                "click", before, args["target"],
                clicks=args["clicks"], button=args["button"],
                verify=("change" if args["expect_change"] else "none"),
                abort=abort,
            )
            detail = self._pointer_detail(pr)
            if pr.cancelled or abort.is_set():
                return cancelled(pr)
            if not pr.ok:
                return pointer_failed(pr, detail)
            rec.pointer = pr
            rec.ok = True
            rec.executed = True
            rec.verified = bool(pr.verified)
            rec.reason = pr.reason or ("ok" if pr.verified else "clicked_unverified")
            rec.detail = detail
            return _ActionOutcome(rec, self._fresh_or(before))

        if tool == "visual_move":
            pr = self._call_pointer("move", before, args["target"], abort=abort)
            detail = self._pointer_detail(pr)
            if pr.cancelled or abort.is_set():
                return cancelled(pr)
            if not pr.ok:
                return pointer_failed(pr, detail)
            rec.pointer = pr
            rec.ok = True
            rec.executed = True
            rec.verified = False
            rec.needs_clarification = bool(pr.needs_clarification)
            rec.reason = pr.reason or "moved"
            rec.detail = detail
            return _ActionOutcome(rec, self._fresh_or(before))

        if tool == "drag":
            pr = self._call_pointer(
                "drag", before, args["from_target"], args["to_target"],
                button=args["button"], abort=abort,
            )
            rec.target = f"{args['from_target']} → {args['to_target']}"
            detail = self._pointer_detail(pr)
            if pr.cancelled or abort.is_set():
                return cancelled(pr)
            if not pr.ok:
                return pointer_failed(pr, detail)
            rec.pointer = pr
            rec.ok = True
            rec.executed = True
            rec.verified = bool(pr.verified)
            rec.reason = pr.reason or ("ok" if pr.verified else "dragged_unverified")
            rec.detail = detail
            return _ActionOutcome(rec, self._fresh_or(before))

        if tool in {"type_text", "press_key"}:
            exec_args = {"text": args["text"]} if tool == "type_text" else {"key": args["key"]}
            out = _run_executor(self.executor, tool, exec_args, abort)
            if out.cancelled or abort.is_set():
                rec.reason = "cancelled"
                rec.error = "用户已停止执行"
                rec.detail = "动作被用户打断/停止"
                return _ActionOutcome(rec, self._fresh_or(before), "cancelled", self._stop_reason or "user_stop")
            if not out.ok:
                rec.ok = False
                rec.reason = "executor_failed"
                rec.error = out.error or "executor reported failure"
                rec.detail = out.detail
                return _ActionOutcome(rec, self._fresh_or(before), "step_failed", "executor_failed")
            rec.ok = True
            rec.executed = True
            rec.detail = out.detail
            after = self._observe_after(abort)
            verified, change = self._assess_change(before, after)
            rec.verified = verified
            rec.change = change
            rec.reason = (
                "ok" if verified else ("executed_no_visible_change" if after is not None else "executed_unverified")
            )
            return _ActionOutcome(rec, after if after is not None else before)

        if tool == "scroll":
            baseline = before
            target_desc = args.get("target")
            if target_desc:
                pr = self._call_pointer("move", before, target_desc, abort=abort)
                detail = self._pointer_detail(pr)
                if pr.cancelled or abort.is_set():
                    return cancelled(pr)
                if not pr.ok or pr.needs_clarification:
                    if pr.ok and pr.needs_clarification:
                        pr.ok = False
                        pr.reason = pr.reason if pr.reason in {"low_confidence", "missing_confidence"} else "low_confidence"
                        pr.needs_clarification = True
                    return pointer_failed(pr, detail)
                rec.pointer = pr
                baseline = self._fresh_or(before)
            out = _run_executor(self.executor, "scroll", {"amount": args["amount"]}, abort)
            if out.cancelled or abort.is_set():
                rec.reason = "cancelled"
                rec.error = "用户已停止执行"
                return _ActionOutcome(rec, self._fresh_or(baseline), "cancelled", self._stop_reason or "user_stop")
            if not out.ok:
                rec.ok = False
                rec.reason = "executor_failed"
                rec.error = out.error or "executor reported failure"
                rec.detail = out.detail
                return _ActionOutcome(rec, self._fresh_or(baseline), "step_failed", "executor_failed")
            rec.ok = True
            rec.executed = True
            rec.detail = out.detail
            after = self._observe_after(abort)
            verified, change = self._assess_change(baseline, after)
            rec.verified = verified
            rec.change = change
            rec.reason = (
                "ok" if verified else ("executed_no_visible_change" if after is not None else "executed_unverified")
            )
            return _ActionOutcome(rec, after if after is not None else baseline)

        if tool == "wait":
            out = _run_executor(self.executor, "wait", {"seconds": args["seconds"]}, abort)
            if out.cancelled or abort.is_set():
                rec.reason = "cancelled"
                rec.error = "用户已停止执行"
                return _ActionOutcome(rec, self._fresh_or(before), "cancelled", self._stop_reason or "user_stop")
            if not out.ok:
                rec.ok = False
                rec.reason = "executor_failed"
                rec.error = out.error or "executor reported failure"
                rec.detail = out.detail
                return _ActionOutcome(rec, self._fresh_or(before), "step_failed", "executor_failed")
            rec.ok = True
            rec.executed = True
            rec.verified = False
            rec.reason = "waited"
            rec.detail = out.detail
            after = self._fresh_frame()
            return _ActionOutcome(rec, after if after is not None else before)

        # 未知工具已在 validate_step 拦截；这里兜底（防御性）。
        rec.ok = False
        rec.reason = "unknown_tool"
        rec.error = f"unknown tool {tool!r}"
        return _ActionOutcome(rec, before, "step_failed", "unknown_tool")

    # -- finish 验收 ------------------------------------------------------
    def _evaluate_finish(
        self,
        *,
        instruction: str,
        summary: str,
        goal: str,
        frame: FrameLike | None,
        steps: Sequence[StepRecord],
        attempt: int,
        finish_rejections: int,
    ) -> FinishVerdict:
        if self._finish_verifier is not None:
            ctx = FinishContext(
                instruction=instruction,
                summary=summary,
                goal=goal,
                frame=frame,
                steps=tuple(steps),
                attempt=attempt,
                finish_rejections=finish_rejections,
            )
            try:
                raw = _call_verifier(self._finish_verifier, ctx)
                accepted, reason = _parse_verdict(raw)
            except Exception as exc:  # noqa: BLE001 - 验收器异常按拒绝处理，不崩
                return FinishVerdict(
                    accepted=False, verified=False, mode="verifier",
                    reason=f"verifier_error: {type(exc).__name__}: {exc}",
                )
            return FinishVerdict(
                accepted=bool(accepted), verified=bool(accepted), mode="verifier",
                reason=reason or ("verified" if accepted else "verifier_rejected"),
            )

        if not self.require_finish_evidence:
            return FinishVerdict(accepted=True, verified=False, mode="declared", reason="planner_declared")

        # 画面证据弱校验：仅模型自述不算成功。
        relevant = [s for s in steps if s.executed and s.tool != "wait"]
        if not relevant:
            return FinishVerdict(
                accepted=True, verified=False, mode="evidence",
                reason="no_action_required" if not any(s.executed for s in steps) else "only_wait_actions",
            )
        last = relevant[-1]
        if last.tool == "visual_move":
            evidence_ok = bool(last.ok) and not last.needs_clarification
            reason = (
                "last_move_executed"
                if evidence_ok
                else ("last_move_low_confidence" if last.ok else "last_move_failed")
            )
        else:
            evidence_ok = bool(last.verified)
            reason = "last_action_verified" if evidence_ok else "finish_unverified:no_observed_effect_from_last_action"
        return FinishVerdict(accepted=evidence_ok, verified=False, mode="evidence", reason=reason)

    # -- 一轮任务 ---------------------------------------------------------
    def run(
        self,
        instruction: str,
        *,
        frame: FrameLike | None = None,
        max_steps: int | None = None,
    ) -> TaskResult:
        """执行一轮语音/文本任务；同步阻塞（异步引擎请用 ``await agent.run_async(...)``）。"""
        started = self.clock()
        self._stop_event.clear()
        self._undo_event.clear()
        self._stop_reason = "user_stop"
        instruction = str(instruction or "").strip()
        limit = self.max_steps if max_steps is None else max(0, int(max_steps))

        steps: list[StepRecord] = []
        finish_attempts: list[FinishAttempt] = []
        messages: list[str] = []
        finish_rejections = 0
        goal = ""
        action_index = 0
        last_observation: dict[str, Any] | None = None
        pending: deque[PlannerStep] = deque()
        frame_state: dict[str, Any] = {"frame": frame}

        def result(
            ok: bool,
            status: str,
            *,
            summary: str = "",
            reason: str = "",
            finish_accepted: bool = False,
            finish_verified: bool = False,
            finish_verification: str = "none",
            needs_user: bool = False,
            question: str = "",
            undo_requested: bool = False,
        ) -> TaskResult:
            res = TaskResult(
                ok=bool(ok),
                status=status,
                instruction=instruction,
                goal=goal,
                summary=summary,
                reason=reason,
                steps=list(steps),
                finish_attempts=list(finish_attempts),
                finish_accepted=bool(finish_accepted),
                finish_verified=bool(finish_verified),
                finish_verification=finish_verification,
                finish_rejections=finish_rejections,
                messages=list(messages),
                needs_user=bool(needs_user),
                question=question,
                undo_requested=bool(undo_requested),
                action_steps=action_index,
                verified_actions=sum(1 for s in steps if s.executed and s.verified),
                latency_ms=max(0, int(round((self.clock() - started) * 1000.0))),
            )
            self._emit({
                "type": "task_end", "ok": res.ok, "status": res.status, "reason": res.reason,
                "summary": res.summary, "latency_ms": res.latency_ms,
                "action_steps": res.action_steps, "verified_actions": res.verified_actions,
                "finish_verified": res.finish_verified, "finish_verification": res.finish_verification,
                "finish_rejections": res.finish_rejections, "needs_user": res.needs_user,
            })
            return res

        if not instruction:
            return result(False, "invalid_instruction", reason="instruction is empty")
        if frame_state["frame"] is None:
            frame_state["frame"] = self._fresh_frame()
        if frame_state["frame"] is None:
            return result(False, "frame_unavailable", reason="frame_provider returned no frame")
        try:
            fw, fh = frame_size(frame_state["frame"])
        except Exception as exc:  # noqa: BLE001
            return result(False, "invalid_frame", reason=f"{type(exc).__name__}: {exc}")
        self._emit({
            "type": "task_start", "instruction": instruction, "max_steps": limit,
            "frame_size": [fw, fh],
        })

        while True:
            intr = self._interrupt_kind()
            if intr == "stop":
                return result(False, "cancelled", reason=self._stop_reason or "user_stop",
                              summary="已被用户打断/停止")
            if intr == "undo":
                return result(False, "undo_requested", reason="user_undo", undo_requested=True,
                              summary="已请求撤销上一步（占位，等待上层处理）")

            if not pending:
                context = PlannerContext(
                    instruction=instruction,
                    frame=frame_state["frame"],
                    frame_width=fw,
                    frame_height=fh,
                    step=action_index,
                    max_steps=limit,
                    goal=goal,
                    history=tuple(steps),
                    last_observation=last_observation,
                    finish_rejections=finish_rejections,
                )
                self._emit({
                    "type": "planner_request", "step": action_index, "max_steps": limit,
                    "history_len": len(steps), "finish_rejections": finish_rejections,
                })
                try:
                    raw_decision = _call_planner(self.planner, context)
                except Exception as exc:  # noqa: BLE001
                    return result(False, "planner_error",
                                  reason=f"planner_error: {type(exc).__name__}: {exc}")
                try:
                    decision = normalize_planner_decision(raw_decision)
                except DecisionError as exc:
                    return result(False, "invalid_decision", reason=f"invalid_decision: {exc}")
                if decision.goal:
                    goal = decision.goal[:300]
                if decision.say:
                    messages.append(decision.say[:1000])
                    self._emit({"type": "assistant_text", "text": decision.say[:1000], "step": action_index})
                pending.extend(decision.steps)
                self._emit({
                    "type": "plan", "step": action_index, "goal": goal, "say": decision.say[:1000],
                    "steps": [s.to_dict() for s in decision.steps],
                })
                if not pending:
                    return result(False, "invalid_decision", reason="planner returned no steps")

            step = pending.popleft()
            intr = self._interrupt_kind()
            if intr == "stop":
                return result(False, "cancelled", reason=self._stop_reason or "user_stop",
                              summary="已被用户打断/停止")
            if intr == "undo":
                return result(False, "undo_requested", reason="user_undo", undo_requested=True,
                              summary="已请求撤销上一步（占位，等待上层处理）")

            try:
                args = validate_step(step.tool, step.args)
            except DecisionError as exc:
                return result(False, "invalid_decision",
                              reason=f"invalid_decision: {step.tool}: {exc}")

            # ---- finish（不占动作预算） -----------------------------------
            if step.tool == "finish":
                summary = args["summary"]
                success_flag = bool(args["success"])
                intr = self._interrupt_kind()
                if intr == "stop":
                    return result(False, "cancelled", reason=self._stop_reason or "user_stop",
                                  summary="已被用户打断/停止")
                if intr == "undo":
                    return result(False, "undo_requested", reason="user_undo", undo_requested=True,
                                  summary="已请求撤销上一步（占位，等待上层处理）")
                fresh = self._fresh_frame()
                if fresh is not None:
                    frame_state["frame"] = fresh
                attempt_no = len(finish_attempts) + 1
                if success_flag:
                    verdict = self._evaluate_finish(
                        instruction=instruction, summary=summary, goal=goal,
                        frame=frame_state["frame"], steps=steps, attempt=attempt_no,
                        finish_rejections=finish_rejections,
                    )
                else:
                    # 慢脑如实报告失败：直接作为终态失败，不要求“完成验收”通过。
                    verdict = FinishVerdict(
                        accepted=True, verified=False, mode="declared",
                        reason="planner_reported_failure",
                    )
                finish_attempts.append(FinishAttempt(
                    attempt=attempt_no, accepted=bool(verdict.accepted), verified=bool(verdict.verified),
                    mode=verdict.mode, reason=verdict.reason, summary=summary,
                ))
                self._emit({
                    "type": "finish_attempt", "attempt": attempt_no, "accepted": bool(verdict.accepted),
                    "verified": bool(verdict.verified), "mode": verdict.mode, "reason": verdict.reason,
                    "summary": summary, "success": success_flag,
                })
                if success_flag and not verdict.accepted:
                    finish_rejections += 1
                    pending.clear()
                    last_observation = {
                        "tool": "finish", "ok": False, "executed": False, "verified": False,
                        "finish_rejected": True, "reason": verdict.reason, "summary": summary,
                        "detail": (
                            "finish 被验收拒绝：最新画面不足以证明完成。"
                            "请重新观察最新帧：若目标状态未达成，请修正后重试；"
                            "确实无法完成时调用 finish(success=false, summary=真实原因)。"
                        ),
                    }
                    self._emit({
                        "type": "finish_rejected", "attempt": attempt_no,
                        "reason": verdict.reason, "finish_rejections": finish_rejections,
                    })
                    if finish_rejections >= self.max_finish_rejections:
                        return result(
                            False, "unverified", summary=summary,
                            reason=f"finish_rejected: {verdict.reason}",
                            finish_accepted=False, finish_verified=False,
                            finish_verification=verdict.mode,
                        )
                    continue
                if success_flag:
                    return result(
                        True, "completed", summary=summary, reason="ok",
                        finish_accepted=True, finish_verified=bool(verdict.verified),
                        finish_verification=verdict.mode,
                    )
                return result(
                    False, "failed", summary=summary, reason="planner_reported_failure",
                    finish_accepted=True, finish_verified=False, finish_verification="declared",
                )

            # ---- ask_user -------------------------------------------------
            if step.tool == "ask_user":
                question = args["question"]
                return result(False, "needs_user", summary=question, reason="ask_user",
                              needs_user=True, question=question)

            # ---- 动作步数上限检查 -----------------------------------------
            if action_index >= limit:
                return result(
                    False, "max_steps",
                    reason=f"max_steps_exceeded: {limit}",
                    summary="已达到动作步数上限，未能确认完成",
                )

            action_index += 1
            try:
                outcome = self._execute_action(
                    step.tool, args, frame_state["frame"], fw, fh, action_index
                )
            except Exception as exc:  # noqa: BLE001 - 单步内部异常不能拖垮整轮
                rec = StepRecord(
                    index=action_index, tool=step.tool, target=str(args.get("target") or ""),
                    args=dict(args), ok=False, executed=False, reason="internal_error",
                    error=f"{type(exc).__name__}: {exc}",
                )
                steps.append(rec)
                self._emit({"type": "action", "action": rec.to_dict()})
                return result(False, "step_failed", reason=f"internal_error: {type(exc).__name__}: {exc}")
            steps.append(outcome.record)
            self._emit({"type": "action", "action": outcome.record.to_dict()})
            if outcome.frame is not None:
                frame_state["frame"] = outcome.frame
                try:
                    fw, fh = frame_size(outcome.frame)
                except Exception:  # noqa: BLE001
                    pass
            last_observation = outcome.record.observation()

            if outcome.stop_status == "cancelled":
                return result(False, "cancelled", reason=self._stop_reason or "user_stop",
                              summary="已被用户打断/停止")
            if outcome.stop_status == "needs_clarification":
                target = outcome.record.target or "目标"
                question = f"无法确定「{target}」的位置，请更具体地描述它（或改用键盘/快捷键）。"
                return result(
                    False, "needs_clarification", reason=outcome.reason or "low_confidence",
                    needs_user=True, question=question,
                    summary="目标不确定，已停止而未点击；请补充更明确的目标描述。",
                )
            if outcome.stop_status == "step_failed":
                if self.continue_on_step_failure:
                    pending.clear()
                    continue
                return result(False, "step_failed", reason=outcome.reason or "action_failed",
                              summary="动作失败，已安全停止。")

    async def run_async(self, instruction: str, **kwargs: Any) -> TaskResult:
        """异步引擎入口：把阻塞的 ``run`` 放到工作线程，避免卡住事件循环。"""
        import asyncio

        return await asyncio.to_thread(self.run, instruction, **kwargs)


# 模块末尾自检：协议在运行期可检查（不引入任何重型依赖）。
assert isinstance(Planner, type) and isinstance(Grounder, type) and isinstance(FastPointer, type)
