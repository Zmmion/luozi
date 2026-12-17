"""落子 v2.0 纯视觉 GUI grounding 的稳定契约（不依赖 torch / transformers）。

设计目标
--------
* **纯视觉**：输入只有当前画面像素 + 一句自然语言目标描述，不使用 OCR、UIA、DOM。
* **后端可插拔**：快眼（FastVisualPointer）只依赖 :class:`Grounder` 协议与
  :class:`GroundingRequest` / :class:`GroundingResult`，不关心底层是 HF 本地模型、
  ONNX、还是云端 API。
* **坐标唯一出口**：所有 ``GroundingResult`` 的 ``x/y/bbox`` 一律是**整屏物理像素**
  （与 ``executor.py`` 的 pyautogui 坐标系一致，左上角为原点，x 向右、y 向下）。
  模型内部的 0..1000 归一化坐标、裁剪区域局部坐标，都在适配器里换算完毕，
  调用方不需要再做任何坐标变换。

坐标约定
--------
``GroundingRequest.screenshot`` 是**屏幕上的一个矩形区域**（通常是整屏，也可以是
粗定位后的裁剪）。它在整屏坐标系里的左上角是 ``screen_origin``，整屏大小是
``screen_size``（缺省为 ``screen_origin + 截图像素尺寸``）。适配器把模型输出先映射到
截图局部像素，再加上 ``screen_origin``，最后裁剪到屏幕矩形内。

``GroundingResult``
-------------------
* ``ok``：是否成功得到至少一个可点击位置（point 或 bbox）。
* ``x`` / ``y``：点击目标中心，整屏物理像素，float（可直接四舍五入给 pyautogui）。
* ``bbox``：``(x1, y1, x2, y2)``，整屏物理像素，左上/右下角；没有框时为 ``None``。
* ``confidence``：0..1 的启发式/模型置信度；模型未给出且无法估计时为 ``None``。
  **不是校准过的概率**，不能单独作为安全保证；低置信度时应先移动准星或裁剪复核。
* ``raw``：模型原始输出文本（或后端原始响应），用于日志、回放与调试。
* ``backend``：产生结果的后端名，如 ``"hf:qwen3vl:Qwen/Qwen3-VL-2B-Instruct"``。
* ``latency_ms``：本次 ``ground()`` 端到端耗时，含懒加载（首次调用会显著更大）。
* ``error``：``ok=False`` 时的错误描述（永不包含 API key / 本地凭据）。
* ``coord_space``：恒为 ``"screen_px"``（保留字段，便于调用方断言/兼容）。
* ``target`` / ``request_id`` / ``extra``：透传与诊断信息。

快眼接入示例
------------
>>> from grounding.base import Grounder, GroundingRequest, make_request
>>> req = make_request(frame, "桌面上的回收站图标")
>>> res = grounder.ground(req)
>>> if res.ok and res.confidence is not None and res.confidence >= 0.6:
...     move_and_click(res.x, res.y)
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查；运行期不强制依赖 PIL/numpy
    from PIL.Image import Image as PILImage

#: 结果坐标空间：整屏物理像素（唯一对外坐标空间）。
COORD_SCREEN_PX = "screen_px"
#: 截图局部像素（只作为内部中间量 / extra 诊断）。
COORD_LOCAL_PX = "local_px"
#: 0..1000 归一化（Qwen-VL / UGround / UI-TARS 等模型的常见输出空间）。
COORD_NORM_1000 = "norm_1000"
#: 0..1 归一化。
COORD_NORM_1 = "norm_1"

#: 可被请求携带、被适配器识别的截图类型说明。
ScreenshotLike = Any  # PIL.Image.Image | numpy.ndarray (H,W,3|4, uint8, RGB/RGBA)


def _as_int_pair(value: Any, name: str) -> tuple[int, int]:
    if value is None:
        raise ValueError(f"{name} must be a (width, height) pair, got None")
    try:
        w, h = value
        return int(w), int(h)
    except Exception as exc:  # noqa: BLE001 - 统一成 ValueError 便于调用方处理
        raise ValueError(f"{name} must be a (width, height) pair, got {value!r}") from exc


@dataclass(slots=True)
class GroundingRequest:
    """一次纯视觉定位请求。

    Args:
        screenshot: 当前画面。推荐 ``PIL.Image.Image``（RGB/RGBA）或
            ``numpy.ndarray``（``HxWx3`` / ``HxWx4``，``uint8``，**RGB(A)** 顺序）；
            也接受图像文件路径（str/Path）。**不接受** mss 的 BGRA 原始 bytes，
            调用方需先转成 PIL/numpy RGB。
        instruction: 目标描述，如 ``"点击保存按钮"`` / ``"桌面上的回收站图标"``。
            不要包含坐标或工具调用语法；适配器负责把它包装成模型 prompt。
        screen_origin: 截图左上角在整屏物理像素坐标系里的位置，默认 ``(0, 0)``。
        screen_size: 整屏物理像素 ``(width, height)``；缺省为
            ``screen_origin + 截图像素尺寸``。
        request_id: 可选追踪 id，原样写入结果。
        extra: 后端自定义参数（如 ``max_new_tokens``、换 prompt 模板等）；未知键忽略。
    """

    screenshot: ScreenshotLike
    instruction: str
    screen_origin: tuple[int, int] = (0, 0)
    screen_size: tuple[int, int] | None = None
    request_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    #: 截图像素 → 整屏像素的缩放系数 ``(sx, sy)``，默认 ``(1.0, 1.0)``。
    #: 传整屏原始分辨率帧时保持默认；若把 2560×1600 整屏缩成 1024×640 帧再定位，
    #: 传 ``frame_scale=(2560/1024, 1600/640)``，适配器会把结果乘回整屏物理像素。
    #: 注意：这是“整屏缩放”，不是裁剪；裁剪用 ``screen_origin`` + 默认 scale。
    frame_scale: tuple[float, float] = (1.0, 1.0)

    def __post_init__(self) -> None:
        if self.screenshot is None:
            raise ValueError("GroundingRequest.screenshot must not be None")
        if not isinstance(self.instruction, str):
            raise TypeError("GroundingRequest.instruction must be a str")
        ox, oy = _as_int_pair(self.screen_origin, "screen_origin")
        if ox < 0 or oy < 0:
            raise ValueError("screen_origin must be non-negative")
        self.screen_origin = (ox, oy)
        if self.screen_size is not None:
            sw, sh = _as_int_pair(self.screen_size, "screen_size")
            if sw <= 0 or sh <= 0:
                raise ValueError("screen_size must be positive")
            self.screen_size = (sw, sh)
        try:
            fx, fy = self.frame_scale
            fx, fy = float(fx), float(fy)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(
                f"frame_scale must be a (sx, sy) pair of positive numbers, got {self.frame_scale!r}"
            ) from exc
        if not (fx > 0 and fy > 0):
            raise ValueError("frame_scale values must be positive")
        self.frame_scale = (fx, fy)
        if self.extra is None:
            self.extra = {}
        elif not isinstance(self.extra, dict):
            raise TypeError("GroundingRequest.extra must be a dict")

    def frame_size(self) -> tuple[int, int]:
        """返回截图自身的像素尺寸 ``(width, height)``（可能是裁剪区域）。"""
        return screenshot_size(self.screenshot)

    def resolved_screen_size(self) -> tuple[int, int]:
        """返回整屏物理尺寸；未显式给出时按 origin + 截图尺寸推导。"""
        if self.screen_size is not None:
            return self.screen_size
        fw, fh = self.frame_size()
        ox, oy = self.screen_origin
        sx, sy = self.frame_scale
        return max(int(round(fw * sx)) + ox, 1), max(int(round(fh * sy)) + oy, 1)

    @property
    def is_fullscreen(self) -> bool:
        fw, fh = self.frame_size()
        sx, sy = self.frame_scale
        expected = (int(round(fw * sx)), int(round(fh * sy)))
        return self.screen_origin == (0, 0) and self.screen_size in (None, expected)


@dataclass(slots=True)
class GroundingResult:
    """一次纯视觉定位的结果；所有坐标均为整屏物理像素。

    字段顺序按对外契约固定：``ok, x, y, bbox, confidence, raw, backend, latency_ms``，
    其后是诊断字段。``ok=False`` 时 ``x/y/bbox`` 为 ``None``、``error`` 非空。
    """

    ok: bool
    x: float | None = None
    y: float | None = None
    bbox: tuple[float, float, float, float] | None = None
    confidence: float | None = None
    raw: Any = None
    backend: str = ""
    latency_ms: float = 0.0
    error: str | None = None
    coord_space: str = COORD_SCREEN_PX
    target: str | None = None
    request_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.bbox is not None:
            self.bbox = tuple(float(v) for v in self.bbox)  # type: ignore[assignment]
            if len(self.bbox) != 4:
                raise ValueError("bbox must be (x1, y1, x2, y2)")
        if self.x is not None:
            self.x = float(self.x)
        if self.y is not None:
            self.y = float(self.y)
        if self.confidence is not None:
            self.confidence = max(0.0, min(1.0, float(self.confidence)))
        self.latency_ms = float(self.latency_ms)
        if self.extra is None:
            self.extra = {}

    # -- 便捷访问 ---------------------------------------------------------
    @property
    def point(self) -> tuple[float, float] | None:
        """可点击中心 ``(x, y)``；失败或缺坐标时为 ``None``。"""
        if self.x is None or self.y is None:
            return None
        return (self.x, self.y)

    #: 与 ``point`` 等价的别名，方便不同调用方命名习惯。
    @property
    def center(self) -> tuple[float, float] | None:
        return self.point

    @property
    def click_point(self) -> tuple[int, int] | None:
        """四舍五入后的整数屏幕像素点，可直接交给 ``executor``/pyautogui。"""
        if self.x is None or self.y is None:
            return None
        return (int(round(self.x)), int(round(self.y)))

    def to_dict(self) -> dict[str, Any]:
        """转为可 JSON 序列化的 dict（供 telemetry / 日志使用）。"""
        return {
            "ok": bool(self.ok),
            "x": self.x,
            "y": self.y,
            "bbox": list(self.bbox) if self.bbox is not None else None,
            "confidence": self.confidence,
            "raw": self.raw,
            "backend": self.backend,
            "latency_ms": self.latency_ms,
            "error": self.error,
            "coord_space": self.coord_space,
            "target": self.target,
            "request_id": self.request_id,
            "extra": dict(self.extra or {}),
        }

    #: ``as_dict`` 别名。
    def as_dict(self) -> dict[str, Any]:
        return self.to_dict()

    def __getitem__(self, key: str) -> Any:
        """允许像 dict 一样读取字段（``res["x"]``），兼容宽容型调用方。"""
        if key in {"point", "center", "click_point"}:
            return getattr(self, key)
        if key == "score":
            return self.confidence
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except (KeyError, AttributeError):
            return default

    @classmethod
    def failure(
        cls,
        error: str,
        *,
        backend: str = "",
        latency_ms: float = 0.0,
        raw: Any = None,
        target: str | None = None,
        request_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> "GroundingResult":
        """构造失败结果；``error`` 会被截断到合理长度，避免日志爆炸。"""
        msg = str(error) if error else "unknown grounding error"
        if len(msg) > 2000:
            msg = msg[:2000] + "…"
        return cls(
            ok=False,
            x=None,
            y=None,
            bbox=None,
            confidence=None,
            raw=raw,
            backend=backend,
            latency_ms=latency_ms,
            error=msg,
            target=target,
            request_id=request_id,
            extra=dict(extra or {}),
        )


@runtime_checkable
class Grounder(Protocol):
    """纯视觉定位器协议：实现 ``ground(request) -> GroundingResult`` 即可。

    ``ground`` 应**永不抛出**运行时异常（加载失败、OOM、超时、解析失败都返回
    ``ok=False`` 的 :class:`GroundingResult`），以便快眼在实时循环里安全降级。
    可选实现 ``close()``、``warmup()`` 与 ``name`` 属性。
    """

    def ground(self, request: GroundingRequest) -> GroundingResult:  # pragma: no cover
        ...


def make_request(
    screenshot: ScreenshotLike,
    instruction: str,
    *,
    screen_origin: tuple[int, int] = (0, 0),
    screen_size: tuple[int, int] | None = None,
    request_id: str | None = None,
    extra: dict[str, Any] | None = None,
    frame_scale: tuple[float, float] = (1.0, 1.0),
) -> GroundingRequest:
    """构造 :class:`GroundingRequest` 的便捷函数（可直接传 PIL/numpy 帧）。"""
    return GroundingRequest(
        screenshot=screenshot,
        instruction=instruction,
        screen_origin=screen_origin,
        screen_size=screen_size,
        request_id=request_id,
        extra=dict(extra or {}),
        frame_scale=frame_scale,
    )


def screenshot_size(screenshot: ScreenshotLike) -> tuple[int, int]:
    """返回 PIL 图像 / ndarray / 路径截图的 ``(width, height)``，不复制像素。"""
    if isinstance(screenshot, (str, Path)):
        from PIL import Image

        with Image.open(screenshot) as im:
            return int(im.width), int(im.height)
    if hasattr(screenshot, "size") and isinstance(getattr(screenshot, "size"), tuple):
        # PIL.Image.Image
        return int(screenshot.size[0]), int(screenshot.size[1])
    shape = getattr(screenshot, "shape", None)
    if shape is not None and len(shape) >= 2:
        # numpy HxW[xC]
        return int(shape[1]), int(shape[0])
    raise TypeError(
        "unsupported screenshot type; expected PIL.Image.Image, numpy.ndarray "
        f"(HxWx3/4 RGB uint8), or an image path, got {type(screenshot).__name__}"
    )


def to_pil_rgb(screenshot: ScreenshotLike) -> "PILImage":
    """把截图统一成 PIL RGB 图像。

    * PIL Image：``RGBA``/``P``/``L``/``LA`` 转 RGB；已是 RGB 时原样返回（不复制）。
    * numpy ndarray：``HxW`` 灰度 / ``HxWx3`` RGB / ``HxWx4`` RGBA，``uint8``。
      **不会**自动把 BGR 当 RGB 处理——mss 抓到的 BGRA 请先转 ``RGB`` 再传入。
    * str/Path：按文件打开并转 RGB。
    """
    from PIL import Image

    if isinstance(screenshot, (str, Path)):
        with Image.open(screenshot) as im:
            return im.convert("RGB")
    if isinstance(screenshot, Image.Image):
        if screenshot.mode == "RGB":
            return screenshot
        return screenshot.convert("RGB")
    shape = getattr(screenshot, "shape", None)
    if shape is not None and len(shape) in (2, 3):
        import numpy as np

        arr = np.asarray(screenshot)
        if arr.dtype != np.uint8:
            if np.issubdtype(arr.dtype, np.floating):
                arr = np.clip(arr, 0.0, 1.0) * 255.0
            arr = np.clip(arr, 0, 255).astype(np.uint8)
        if arr.ndim == 2:
            return Image.fromarray(arr, mode="L").convert("RGB")
        if arr.shape[2] == 4:
            return Image.fromarray(arr, mode="RGBA").convert("RGB")
        if arr.shape[2] == 3:
            return Image.fromarray(arr, mode="RGB")
    raise TypeError(
        "unsupported screenshot; expected PIL.Image.Image, numpy.ndarray "
        f"(HxW / HxWx3 / HxWx4, RGB uint8), or image path, got {type(screenshot).__name__}"
    )


def clip_to_screen(
    x: float, y: float, screen_size: tuple[int, int]
) -> tuple[float, float]:
    """把屏幕像素点裁剪到 ``[0, screen_w-1] x [0, screen_h-1]``。"""
    sw, sh = _as_int_pair(screen_size, "screen_size")
    return (min(max(float(x), 0.0), float(max(sw - 1, 0))),
            min(max(float(y), 0.0), float(max(sh - 1, 0))))


def map_local_to_screen(
    x: float,
    y: float,
    screen_origin: tuple[int, int] = (0, 0),
    screen_size: tuple[int, int] | None = None,
    frame_scale: tuple[float, float] = (1.0, 1.0),
) -> tuple[float, float]:
    """截图局部像素 → 整屏物理像素，并裁剪到屏幕内。

    ``frame_scale`` 用于截图是整屏缩小版的场景（如 1024×640 帧对应 2560×1600 屏）。
    """
    ox, oy = _as_int_pair(screen_origin, "screen_origin")
    fx, fy = float(frame_scale[0]), float(frame_scale[1])
    sx, sy = float(x) * fx + ox, float(y) * fy + oy
    if screen_size is not None:
        sx, sy = clip_to_screen(sx, sy, screen_size)
    return (sx, sy)


class BaseGrounder:
    """可选的便利基类：实现 ``ground``，自动获得 ``locate`` 与计时工具。

    不强制继承；只要满足 :class:`Grounder` 协议即可（``isinstance(obj, Grounder)``
    在运行期可检查）。``locate`` 是对 ``ground`` 的宽容包装：
    ``locate(frame, "保存按钮") -> GroundingResult``。
    """

    name: str = "base"

    def ground(self, request: GroundingRequest) -> GroundingResult:  # pragma: no cover
        raise NotImplementedError

    def locate(
        self,
        screenshot: ScreenshotLike,
        instruction: str,
        *,
        screen_origin: tuple[int, int] = (0, 0),
        screen_size: tuple[int, int] | None = None,
        request_id: str | None = None,
        frame_scale: tuple[float, float] = (1.0, 1.0),
        **extra: Any,
    ) -> GroundingResult:
        """便捷入口：直接传帧与目标描述；``extra`` 原样进入 ``GroundingRequest.extra``。"""
        try:
            request = GroundingRequest(
                screenshot=screenshot,
                instruction=instruction,
                screen_origin=screen_origin,
                screen_size=screen_size,
                request_id=request_id,
                extra=extra,
                frame_scale=frame_scale,
            )
        except Exception as exc:  # noqa: BLE001 - 入参错误也返回失败结果，实时循环不崩
            return GroundingResult.failure(
                f"invalid grounding request: {exc}",
                backend=self.name,
                target=instruction if isinstance(instruction, str) else None,
            )
        return self.ground(request)

    def warmup(self) -> GroundingResult:
        """可选：预加载模型/预热推理。默认无操作成功。"""
        return GroundingResult(ok=True, backend=self.name)

    def close(self) -> None:
        """可选：释放模型与显存。默认无操作。"""
        return None

    def __enter__(self) -> "BaseGrounder":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class Stopwatch:
    """毫秒计时小工具（``with Stopwatch() as sw: ...; sw.ms``）。"""

    def __init__(self) -> None:
        self._start = time.perf_counter()
        self.ms: float = 0.0

    def __enter__(self) -> "Stopwatch":
        self._start = time.perf_counter()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.ms = (time.perf_counter() - self._start) * 1000.0

    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self._start) * 1000.0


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
]
