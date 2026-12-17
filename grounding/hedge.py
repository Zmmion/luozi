"""落子 v2.2 并行 grounding：``HedgedGrounder``（对冲请求，第一个成功即返回）。

思路
----
把同一帧 / 同一目标同时发给 N 个**相互独立**的 grounder（例如 N 个各自持有
``requests.Session`` 的 :class:`grounding.api_grounder.ApiGrounder`），谁先返回
``ok=True`` 就立刻用谁的结果；其余晚到（或先到但失败）的结果一律丢弃。

* 失败（``ok=False`` 或抛异常）不短路：继续等其它 grounder，直到出现第一个成功结果。
* 全部失败：等所有请求落定后返回**一个**失败结果（``error`` 汇总各路错误，
  ``extra["hedge_attempts"]`` 保留逐路诊断）。
* 第一个成功到达后 **不等待** 慢的请求：``ThreadPoolExecutor.shutdown(wait=False,
  cancel_futures=True)``，晚到的结果由 worker 线程写进已无人读取的队列后丢弃。
  注意：Python 线程池线程不是 daemon 线程，解释器退出时会等它们结束；底层请求
  自身的超时（如 ``ApiGrounder.timeout``）仍然生效。
* 结果永远是**副本**：不会修改底层 grounder 返回的原对象（含原 ``extra`` dict）。

返回结果的 ``extra`` 标注（仅真正对冲时，即实际并发数 ``n >= 2``）
--------------------------------------------------------------------
成功：

* ``hedged=True``、``hedge_outcome="ok"``
* ``hedge_n``：本次实际并发发出的 grounder 数
* ``hedge_winner_index``：胜者在 ``grounders`` 中的下标（从 0 开始）
* ``hedge_elapsed_ms``：从开始派发到拿到成功结果的墙钟耗时（毫秒）
* ``hedge_winner_backend``：胜者结果的 backend / name
* ``hedge_winner_latency_ms``：胜者自身报告/实测的耗时（毫秒）

返回副本的 ``latency_ms`` 会被改写为 ``hedge_elapsed_ms``（调用方实际等待的时间）；
胜者原始耗时保存在 ``hedge_winner_latency_ms``。

全部失败：

* ``hedged=True``、``hedge_outcome="all_failed"``、``hedge_winner_index=None``
* ``hedge_n``、``hedge_elapsed_ms``
* ``hedge_attempts=[{"index","ok","backend","error","latency_ms"}, ...]``

透明代理（``hedge_n <= 1``、``enabled=False`` 或只有一个 grounder）
-----------------------------------------------------------------
只调用第一个 grounder，不并发、不加任何 ``hedge*`` 标注，``name/backend`` 也
委托给第一个 grounder；只做结果浅拷贝与异常兜底，行为与直接调用等价。

线程安全
--------
* 包装器本身可在多线程中被同时调用：每次 ``locate`` 使用独立的队列 / 线程池 /
  局部变量，不共享中间状态；仅统计计数在锁内更新。
* 底层 grounder 的线程安全由它自己负责。若同一个实例被并发调用（例如多个线程
  同时 ``locate``），底层必须能承受；正常情况下每次 ``locate`` 每个 grounder
  最多被调用一次。
* ``close()`` 幂等；``close()`` 之后 ``locate()`` / ``warmup()`` 直接返回失败结果
  （不会抛异常）。已在进行中的 ``locate`` 不保证被取消。

环境变量
--------
``LUOZI_HEDGE``
    engine 自动包装开关，默认 **关闭**（opt-in；见 :func:`is_hedge_enabled`）。
    若显式构造 ``HedgedGrounder(...)`` 且 ``enabled=None``：env 未设置时视为
    **开启**；显式设为 ``0/false/off/no`` 时退化为透明代理。
``LUOZI_HEDGE_N``
    ``default_hedge_n()`` 读取，默认 2（1..8）；``hedge_n=None`` 时也用它。
``LUOZI_HEDGE_WARMUP_ALL``
    ``warmup()`` 默认是否并发预热前 N 个 grounder，默认 **开启**；设为 0 时只
    预热第一个。也可用 ``warm_all=`` 参数或 ``warmup(..., warm_all=False)`` 覆盖。

注意：本模块只负责“多路请求 + 先到先用”，不判断坐标/置信度是否可信，也不改变
底层坐标空间；是否启用、何时启用由 engine / 调用方决定。多路并发会近似成倍
增加 API token 消耗与服务端并发压力。
"""

from __future__ import annotations

import copy
import dataclasses
import inspect
import os
import queue
import re
import threading
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .base import GroundingResult

__all__ = [
    "DEFAULT_HEDGE_N",
    "ENV_HEDGE",
    "ENV_HEDGE_N",
    "ENV_HEDGE_WARMUP_ALL",
    "HedgedGrounder",
    "default_hedge_n",
    "is_hedge_enabled",
]

#: 默认同时发出的 grounder 数。
DEFAULT_HEDGE_N = 2
ENV_HEDGE = "LUOZI_HEDGE"
ENV_HEDGE_N = "LUOZI_HEDGE_N"
ENV_HEDGE_WARMUP_ALL = "LUOZI_HEDGE_WARMUP_ALL"
_FALSEY = {"0", "false", "off", "no", "disabled", "disable", "none"}
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9._\-]{6,}\b")


# ---------------------------------------------------------------------------
# env 读取
# ---------------------------------------------------------------------------
def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() not in _FALSEY


def is_hedge_enabled() -> bool:
    """engine 是否应自动把 grounder 包装成 ``HedgedGrounder``（``LUOZI_HEDGE``，默认关）。"""
    return _env_flag(ENV_HEDGE, False)


def default_hedge_n(default: int = DEFAULT_HEDGE_N) -> int:
    """读取 ``LUOZI_HEDGE_N``（非法/缺省回退 ``default``，夹在 1..8）。"""
    try:
        n = int(str(os.environ.get(ENV_HEDGE_N) or "").strip())
    except (TypeError, ValueError):
        n = int(default)
    return max(1, min(8, n))


# ---------------------------------------------------------------------------
# 小工具：脱敏 / 结果判定 / 拷贝 / 标注
# ---------------------------------------------------------------------------
def _safe_text(text: Any) -> str:
    """错误文本脱敏（不依赖 ApiGrounder 内部实现；绝不返回凭据样式的串）。"""
    s = "" if text is None else str(text)
    s = _BEARER_RE.sub(r"\1[redacted]", s)
    s = _SK_RE.sub("[redacted]", s)
    return s


def _safe_name(obj: Any) -> str:
    for attr in ("name", "backend"):
        try:
            value = getattr(obj, attr, None)
        except Exception:  # noqa: BLE001 - 属性可能是会抛异常的描述符
            value = None
        if isinstance(value, str) and value.strip():
            return value.strip()
    return type(obj).__name__


def _clone_result(result: Any) -> Any:
    """浅拷贝底层结果，并确保 ``extra`` 是独立 dict（不共享原对象）。"""
    if isinstance(result, GroundingResult):
        try:
            clone = dataclasses.replace(result)
        except Exception:  # noqa: BLE001 - 防御：极旧/异常对象退回 copy
            clone = copy.copy(result)
        clone.extra = dict(result.extra or {})
        return clone
    if isinstance(result, Mapping):
        clone = dict(result)
        extra = clone.get("extra")
        clone["extra"] = dict(extra) if isinstance(extra, Mapping) else {}
        return clone
    try:
        clone = copy.copy(result)
    except Exception:  # noqa: BLE001
        clone = result
    extra = getattr(clone, "extra", None)
    if isinstance(extra, Mapping):
        try:
            clone.extra = dict(extra)
        except Exception:  # noqa: BLE001
            pass
    return clone


def _result_ok(result: Any) -> bool:
    """结果是否成功；兼容 ``GroundingResult`` / dict / 简易对象（ok/success/found）。"""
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


def _result_error(result: Any) -> str | None:
    if result is None:
        return "grounder returned None"
    if isinstance(result, Mapping):
        for key in ("error", "message", "detail"):
            value = result.get(key)
            if value:
                return str(value)
        return "grounding failed"
    for key in ("error", "message", "detail"):
        value = getattr(result, key, None)
        if value:
            return str(value)
    return "grounding failed"


def _result_backend(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, Mapping):
        value = result.get("backend", result.get("name"))
        return str(value) if value else ""
    value = getattr(result, "backend", None) or getattr(result, "name", None)
    return str(value) if value else ""


def _result_latency(result: Any) -> float | None:
    if result is None:
        return None
    if isinstance(result, Mapping):
        value = result.get("latency_ms")
    else:
        value = getattr(result, "latency_ms", None)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _annotate(
    result: Any,
    updates: Mapping[str, Any],
    *,
    latency_ms: float | None = None,
    error: str | None = None,
    ok: bool | None = None,
) -> Any:
    """在**副本**上写入 ``extra`` 标注与可选字段；尽量不抛异常。"""
    updates = dict(updates)
    if isinstance(result, Mapping):
        extra = result.get("extra")
        merged = dict(extra) if isinstance(extra, Mapping) else {}
        merged.update(updates)
        result["extra"] = merged
        if latency_ms is not None:
            result["latency_ms"] = latency_ms
        if error is not None:
            result["error"] = error
        if ok is not None:
            result["ok"] = bool(ok)
        return result
    try:
        extra = getattr(result, "extra", None)
        merged = dict(extra) if isinstance(extra, Mapping) else {}
        merged.update(updates)
        setattr(result, "extra", merged)
    except Exception:  # noqa: BLE001 - 不能挂 extra 的对象：保留原样，不崩
        return result
    for key, value in (("latency_ms", latency_ms), ("error", error), ("ok", ok)):
        if value is None:
            continue
        try:
            setattr(result, key, value)
        except Exception:  # noqa: BLE001
            pass
    return result


# ---------------------------------------------------------------------------
# 宽容调用底层 grounder
# ---------------------------------------------------------------------------
def _filter_call_kwargs(fn: Any, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """只传底层 ``fn`` 可接受的 keyword 参数（支持 ``**kwargs`` 的全传）。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return dict(kwargs)
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(kwargs)
    out: dict[str, Any] = {}
    for key, value in kwargs.items():
        param = params.get(key)
        if param is not None and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            out[key] = value
    return out


def _invoke_grounder(
    grounder: Any,
    frame: Any,
    instruction: str,
    *,
    request_id: str | None,
    screen_origin: tuple[int, int] | None,
    screen_size: tuple[int, int] | None,
    frame_scale: tuple[float, float] | None,
    extra_kwargs: Mapping[str, Any] | None,
) -> Any:
    """调用一个底层 grounder 的 ``locate``；没有 ``locate`` 时回退到宽容适配。

    优先 ``locate(frame, instruction, **过滤后的 kwargs)``，因此同时兼容
    ``ApiGrounder.locate``（接受 request_id/screen_origin/screen_size/frame_scale）
    与只有 ``locate(frame, instruction)`` 的简单实现。只有 ``ground(request)`` 或
    callable 的 grounder 交给 ``vision_policy._call_grounder``（延迟导入，避免循环
    依赖与无谓的启动开销）。异常向上抛，由调用方转换成失败结果。
    """
    fwd: dict[str, Any] = dict(extra_kwargs or {})
    if request_id is not None:
        fwd["request_id"] = request_id
    if screen_origin is not None:
        fwd["screen_origin"] = tuple(screen_origin)
    if screen_size is not None:
        fwd["screen_size"] = tuple(screen_size)
    if frame_scale is not None:
        fwd["frame_scale"] = tuple(frame_scale)

    locate = getattr(grounder, "locate", None)
    if callable(locate):
        return locate(frame, instruction, **_filter_call_kwargs(locate, fwd))

    from vision_policy import _call_grounder  # 延迟导入：仅 ground-only 形态需要

    origin = tuple(screen_origin) if screen_origin is not None else (0, 0)
    return _call_grounder(
        grounder,
        frame,
        instruction,
        request_id=request_id,
        screen_origin=origin,
        screen_size=screen_size,
        frame_scale=frame_scale,
    )


@dataclasses.dataclass
class _Outcome:
    """一路 grounder 的终局（成功、失败或异常）。"""

    index: int
    ok: bool
    result: Any = None
    error: str | None = None
    started: float = 0.0
    finished: float = 0.0

    @property
    def latency_ms(self) -> float:
        return max(0.0, (float(self.finished) - float(self.started)) * 1000.0)


# ---------------------------------------------------------------------------
# HedgedGrounder
# ---------------------------------------------------------------------------
class HedgedGrounder:
    """并行发 N 路 grounding 请求，第一个成功结果立即返回（其余丢弃）。

    参数
    ----
    grounders:
        ``[grounder0, grounder1, ...]``；通常每个都是独立的 ``ApiGrounder`` 实例
        （各自 Session）。也接受单个 grounder（等价于长度 1）。至少要有
        ``locate(frame, instruction, ...)`` 或 ``ground(request)``；仅有
        ``locate(frame, instruction)`` 的实现同样支持。
    hedge_n:
        最多同时发出的 grounder 数，默认 2。``None`` 时读 ``LUOZI_HEDGE_N``。
        ``<= 1``、或 ``enabled=False``、或只给了 1 个 grounder 时透明代理（只用第一个）。
        超过 grounder 数量时自动夹到可用数量。
    enabled:
        ``None``（默认）时：env ``LUOZI_HEDGE`` 显式设置则遵守它，否则启用；
        显式 ``False`` 强制透明代理（只调第一个）。
    clock:
        计时函数，默认 ``time.perf_counter``（单测可注入）。
    warm_all:
        ``warmup()`` 是否预热全部“会被并发调用”的 grounder；``None`` 时读
        ``LUOZI_HEDGE_WARMUP_ALL``（默认 True）。透明代理时始终只预热第一个。
    """

    def __init__(
        self,
        grounders: Any,
        *,
        hedge_n: int | None = None,
        enabled: bool | None = None,
        clock: Any = None,
        warm_all: bool | None = None,
    ) -> None:
        self.grounders: tuple[Any, ...] = self._coerce_grounders(grounders)

        if hedge_n is None:
            requested = default_hedge_n(DEFAULT_HEDGE_N)
        else:
            try:
                requested = int(hedge_n)
            except (TypeError, ValueError):
                requested = DEFAULT_HEDGE_N
        self._configured_n = requested

        if enabled is None:
            raw = os.environ.get(ENV_HEDGE)
            self.enabled = True if raw is None or str(raw).strip() == "" else (
                str(raw).strip().lower() not in _FALSEY
            )
        else:
            self.enabled = bool(enabled)

        if warm_all is None:
            self.warm_all = _env_flag(ENV_HEDGE_WARMUP_ALL, True)
        else:
            self.warm_all = bool(warm_all)

        self._clock = clock if callable(clock) else time.perf_counter
        total = len(self.grounders)
        if total == 0:
            effective = 0
        elif not self.enabled:
            effective = 1
        else:
            effective = min(max(1, requested), total)
        #: 实际并发数（透明代理时为 1；没有 grounder 时为 0）。
        self._effective_n = effective
        self._active: tuple[Any, ...] = self.grounders[:effective]

        self._lock = threading.RLock()
        self._closed = False
        self._stats: dict[str, Any] = {
            "calls_total": 0,
            "calls_hedged": 0,
            "calls_transparent": 0,
            "wins_by_index": [0] * total,
            "all_failed": 0,
            "inflight": 0,
            "warmups": 0,
            "last_outcome": None,
        }

    @staticmethod
    def _coerce_grounders(grounders: Any) -> tuple[Any, ...]:
        if grounders is None:
            return ()
        if isinstance(grounders, (str, bytes)):
            raise TypeError("grounders must be grounder objects, not str/bytes")
        if hasattr(grounders, "locate") or hasattr(grounders, "ground") or callable(grounders):
            return (grounders,)
        try:
            return tuple(grounders)
        except TypeError as exc:
            raise TypeError("grounders must be a sequence of grounder objects") from exc

    # ------------------------------------------------------------------ 属性
    @property
    def hedge_n(self) -> int:
        """实际并发数（已按 enabled / 可用 grounder 数夹取）。"""
        return self._effective_n

    @property
    def configured_hedge_n(self) -> int:
        """构造时请求的 hedge_n（未夹取；可能 <= 1）。"""
        return self._configured_n

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def name(self) -> str:
        if self._effective_n <= 1:
            return _safe_name(self.grounders[0]) if self.grounders else "hedge0"
        names = ",".join(_safe_name(g) for g in self._active)
        return f"hedge{self._effective_n}[{names}]"

    @property
    def backend(self) -> str:
        return self.name

    def snapshot(self) -> dict[str, Any]:
        """线程安全地返回当前统计快照（供 telemetry / 测试）。"""
        with self._lock:
            stats = dict(self._stats)
            stats["wins_by_index"] = list(self._stats["wins_by_index"])
        return {
            "name": self.name,
            "backend": self.backend,
            "enabled": bool(self.enabled),
            "configured_hedge_n": self._configured_n,
            "hedge_n": self._effective_n,
            "n_grounders": len(self.grounders),
            "warm_all": bool(self.warm_all),
            "closed": bool(self._closed),
            "stats": stats,
        }

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return (
            f"HedgedGrounder(name={self.name!r}, hedge_n={self._effective_n}, "
            f"enabled={self.enabled}, closed={self._closed})"
        )

    def __enter__(self) -> "HedgedGrounder":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ 统计
    def _finish(
        self,
        *,
        hedged: bool,
        ok: bool,
        winner_index: int | None = None,
        all_failed: bool = False,
    ) -> None:
        with self._lock:
            if ok and winner_index is not None:
                wins = self._stats["wins_by_index"]
                if 0 <= winner_index < len(wins):
                    wins[winner_index] += 1
            if all_failed:
                self._stats["all_failed"] += 1
            if hedged:
                self._stats["last_outcome"] = "ok" if ok else "all_failed"
            else:
                self._stats["last_outcome"] = "ok" if ok else "failed"

    def _failure(
        self,
        error: str,
        *,
        started: float,
        instruction: Any,
        request_id: str | None,
        extra: Mapping[str, Any] | None = None,
    ) -> GroundingResult:
        elapsed = max(0.0, (self._clock() - started) * 1000.0)
        return GroundingResult.failure(
            _safe_text(error),
            backend=self.name,
            latency_ms=round(elapsed, 3),
            target=instruction if isinstance(instruction, str) else None,
            request_id=request_id,
            extra=dict(extra or {}),
        )

    # ----------------------------------------------------------------- locate
    def locate(
        self,
        frame: Any,
        instruction: Any,
        *,
        request_id: str | None = None,
        screen_origin: tuple[int, int] | None = None,
        screen_size: tuple[int, int] | None = None,
        frame_scale: tuple[float, float] | None = None,
        **kwargs: Any,
    ) -> Any:
        """定位入口：``n>=2`` 并发对冲；否则透明调用第一个 grounder。永不抛异常。"""
        started = self._clock()
        with self._lock:
            closed = self._closed
            has_grounders = bool(self.grounders)
            if not closed and has_grounders:
                self._stats["inflight"] += 1
                self._stats["calls_total"] += 1
                if self._effective_n >= 2:
                    self._stats["calls_hedged"] += 1
                else:
                    self._stats["calls_transparent"] += 1
        if closed:
            return self._failure(
                "hedged grounder is closed",
                started=started,
                instruction=instruction,
                request_id=request_id,
                extra={"hedged": False, "hedge_closed": True},
            )
        if not has_grounders:
            return self._failure(
                "hedged grounder has no grounders configured",
                started=started,
                instruction=instruction,
                request_id=request_id,
                extra={"hedged": False, "hedge_outcome": "no_grounders"},
            )
        try:
            if self._effective_n <= 1:
                return self._locate_transparent(
                    self.grounders[0],
                    frame,
                    instruction,
                    request_id=request_id,
                    screen_origin=screen_origin,
                    screen_size=screen_size,
                    frame_scale=frame_scale,
                    extra_kwargs=kwargs,
                )
            return self._locate_hedged(
                frame,
                instruction,
                request_id=request_id,
                screen_origin=screen_origin,
                screen_size=screen_size,
                frame_scale=frame_scale,
                extra_kwargs=kwargs,
            )
        except Exception as exc:  # noqa: BLE001 - 包装器自身意外也不能抛给实时循环
            self._finish(hedged=self._effective_n >= 2, ok=False, all_failed=self._effective_n >= 2)
            return self._failure(
                f"hedged grounder internal error: {type(exc).__name__}: {exc}",
                started=started,
                instruction=instruction,
                request_id=request_id,
                extra={"hedged": self._effective_n >= 2, "hedge_outcome": "internal_error"},
            )
        finally:
            with self._lock:
                self._stats["inflight"] = max(0, self._stats["inflight"] - 1)

    # -- 透明代理（n<=1） ----------------------------------------------------
    def _locate_transparent(
        self,
        grounder: Any,
        frame: Any,
        instruction: Any,
        *,
        request_id: str | None,
        screen_origin: tuple[int, int] | None,
        screen_size: tuple[int, int] | None,
        frame_scale: tuple[float, float] | None,
        extra_kwargs: Mapping[str, Any],
    ) -> Any:
        started = self._clock()
        try:
            result = _invoke_grounder(
                grounder,
                frame,
                instruction,
                request_id=request_id,
                screen_origin=screen_origin,
                screen_size=screen_size,
                frame_scale=frame_scale,
                extra_kwargs=extra_kwargs,
            )
        except Exception as exc:  # noqa: BLE001
            self._finish(hedged=False, ok=False)
            return self._failure(
                f"{type(exc).__name__}: {exc}",
                started=started,
                instruction=instruction,
                request_id=request_id,
                extra={"hedged": False, "hedge_winner_index": None},
            )
        if result is None:
            self._finish(hedged=False, ok=False)
            return self._failure(
                "grounder returned None",
                started=started,
                instruction=instruction,
                request_id=request_id,
                extra={"hedged": False, "hedge_winner_index": None},
            )
        ok = _result_ok(result)
        self._finish(hedged=False, ok=ok, winner_index=0 if ok else None)
        # 透明代理：只做浅拷贝，不改 latency / extra，也不加 hedge* 标注。
        return _clone_result(result)

    # -- 并发对冲（n>=2） ----------------------------------------------------
    def _worker(
        self,
        index: int,
        grounder: Any,
        frame: Any,
        instruction: Any,
        request_id: str | None,
        screen_origin: tuple[int, int] | None,
        screen_size: tuple[int, int] | None,
        frame_scale: tuple[float, float] | None,
        extra_kwargs: dict[str, Any],
        q: "queue.Queue[_Outcome]",
    ) -> None:
        """线程池 worker：调用一路 grounder，并把结果（或异常）放进队列。"""
        started = self._clock()
        try:
            result = _invoke_grounder(
                grounder,
                frame,
                instruction,
                request_id=request_id,
                screen_origin=screen_origin,
                screen_size=screen_size,
                frame_scale=frame_scale,
                extra_kwargs=extra_kwargs,
            )
            finished = self._clock()
            ok = _result_ok(result)
            error = None if ok else _safe_text(_result_error(result) or "grounding failed")
            item = _Outcome(
                index=index,
                ok=bool(ok),
                result=result,
                error=error,
                started=started,
                finished=finished,
            )
        except BaseException as exc:  # noqa: BLE001 - 任何一路的异常都只算这一路失败
            finished = self._clock()
            item = _Outcome(
                index=index,
                ok=False,
                result=None,
                error=_safe_text(f"{type(exc).__name__}: {exc}"),
                started=started,
                finished=finished,
            )
        q.put(item)

    def _locate_hedged(
        self,
        frame: Any,
        instruction: Any,
        *,
        request_id: str | None,
        screen_origin: tuple[int, int] | None,
        screen_size: tuple[int, int] | None,
        frame_scale: tuple[float, float] | None,
        extra_kwargs: Mapping[str, Any],
    ) -> Any:
        started = self._clock()
        active = self._active
        n = len(active)
        q: "queue.Queue[_Outcome]" = queue.Queue()
        outcomes: dict[int, _Outcome] = {}
        executor = ThreadPoolExecutor(max_workers=n, thread_name_prefix="luozi-hedge")
        submitted = 0
        try:
            for idx, grounder in enumerate(active):
                try:
                    executor.submit(
                        self._worker,
                        idx,
                        grounder,
                        frame,
                        instruction,
                        request_id,
                        screen_origin,
                        screen_size,
                        frame_scale,
                        dict(extra_kwargs),
                        q,
                    )
                    submitted += 1
                except Exception as exc:  # noqa: BLE001 - 提交失败只算这一路失败
                    now = self._clock()
                    outcomes[idx] = _Outcome(
                        index=idx,
                        ok=False,
                        result=None,
                        error=_safe_text(f"submit failed: {type(exc).__name__}: {exc}"),
                        started=now,
                        finished=now,
                    )

            pending = submitted
            winner: _Outcome | None = None
            while pending > 0:
                item = q.get()
                pending -= 1
                outcomes[item.index] = item
                if item.ok:
                    winner = item
                    break

            elapsed = max(0.0, (self._clock() - started) * 1000.0)
            elapsed = round(elapsed, 3)

            if winner is not None:
                winner_result = winner.result
                clone = _clone_result(winner_result)
                winner_latency = _result_latency(winner_result)
                if winner_latency is None:
                    winner_latency = winner.latency_ms
                updates = {
                    "hedged": True,
                    "hedge_outcome": "ok",
                    "hedge_n": n,
                    "hedge_winner_index": winner.index,
                    "hedge_elapsed_ms": elapsed,
                    "hedge_winner_backend": (
                        _result_backend(winner_result) or _safe_name(active[winner.index])
                    ),
                    "hedge_winner_latency_ms": round(float(winner_latency), 3),
                }
                _annotate(clone, updates, latency_ms=elapsed)
                self._finish(hedged=True, ok=True, winner_index=winner.index)
                return clone

            # ---- 全部失败：汇总逐路诊断，返回一个失败结果 ----
            attempts: list[dict[str, Any]] = []
            for idx in range(n):
                outcome = outcomes.get(idx)
                if outcome is None:  # 理论上不会发生；兜底避免 AttributeError
                    outcome = _Outcome(
                        index=idx,
                        ok=False,
                        result=None,
                        error="grounder produced no outcome",
                        started=started,
                        finished=self._clock(),
                    )
                attempts.append(
                    {
                        "index": idx,
                        "ok": False,
                        "backend": _safe_name(active[idx]),
                        "error": _safe_text(outcome.error or "grounding failed")[:300],
                        "latency_ms": round(outcome.latency_ms, 3),
                    }
                )
            combined = (
                f"all {n} hedged grounders failed: "
                + "; ".join(f"[{a['index']}] {a['error']}" for a in attempts)
            )
            combined = _safe_text(combined)
            if len(combined) > 1800:
                combined = combined[:1800] + "…"
            updates = {
                "hedged": True,
                "hedge_outcome": "all_failed",
                "hedge_n": n,
                "hedge_winner_index": None,
                "hedge_elapsed_ms": elapsed,
                "hedge_attempts": attempts,
            }
            base: Any = None
            for idx in range(n):
                outcome = outcomes.get(idx)
                if outcome is not None and outcome.result is not None and not outcome.ok:
                    base = outcome.result
                    break
            if base is not None:
                clone = _clone_result(base)
                _annotate(
                    clone,
                    updates,
                    latency_ms=elapsed,
                    error=combined,
                    ok=False,
                )
                result: Any = clone
            else:
                result = GroundingResult.failure(
                    combined,
                    backend=self.name,
                    latency_ms=elapsed,
                    target=instruction if isinstance(instruction, str) else None,
                    request_id=request_id,
                    extra=updates,
                )
            self._finish(hedged=True, ok=False, all_failed=True)
            return result
        finally:
            # 不等待慢的请求：成功的那个一返回就 cancel 排队任务并放行调用方；
            # 已在运行的败者线程晚些结束，其结果写进无人读取的队列后丢弃。
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception:  # noqa: BLE001
                pass

    # ----------------------------------------------------------------- warmup
    def warmup(
        self,
        run_inference: bool = False,
        *,
        warm_all: bool | None = None,
        **kwargs: Any,
    ) -> GroundingResult:
        """预热底层 grounder：默认并发预热全部“会被对冲调用”的 grounder。

        透明代理时只预热第一个。返回聚合 ``GroundingResult``：全部成功/跳过则
        ``ok=True``；任一路抛异常或返回 ``ok=False`` 则 ``ok=False``，逐路明细在
        ``extra["hedge_warmup"]``。不抛异常；``close()`` 之后返回失败结果。
        """
        started = self._clock()
        with self._lock:
            closed = self._closed
        if closed:
            return GroundingResult.failure(
                "hedged grounder is closed",
                backend=self.name,
                target=None,
                extra={"hedge_warmup_mode": "closed", "hedge_warmup": []},
            )
        do_all = self.warm_all if warm_all is None else bool(warm_all)
        if self._effective_n <= 1 or not do_all:
            targets = list(self._active[:1])
            mode = "first"
        else:
            targets = list(self._active)
            mode = "all"

        warm_kwargs = dict(kwargs)
        warm_kwargs["run_inference"] = bool(run_inference)

        def _one(grounder: Any) -> dict[str, Any]:
            t0 = self._clock()
            fn = getattr(grounder, "warmup", None)
            if not callable(fn):
                return {
                    "backend": _safe_name(grounder),
                    "ok": True,
                    "skipped": True,
                    "latency_ms": 0.0,
                    "error": None,
                }
            try:
                res = fn(**_filter_call_kwargs(fn, warm_kwargs))
                ok = True if res is None else _result_ok(res)
                error = None if ok else _safe_text(_result_error(res) or "warmup failed")[:300]
            except Exception as exc:  # noqa: BLE001
                ok = False
                error = _safe_text(f"{type(exc).__name__}: {exc}")[:300]
            return {
                "backend": _safe_name(grounder),
                "ok": bool(ok),
                "skipped": False,
                "latency_ms": round((self._clock() - t0) * 1000.0, 3),
                "error": error,
            }

        per_grounder: list[dict[str, Any]] = []
        if not targets:
            mode = "none"
        elif len(targets) == 1:
            per_grounder.append(_one(targets[0]))
        else:
            executor = ThreadPoolExecutor(
                max_workers=len(targets), thread_name_prefix="luozi-hedge-warm"
            )
            try:
                futures = [executor.submit(_one, g) for g in targets]
                for future in futures:
                    try:
                        per_grounder.append(future.result())
                    except Exception as exc:  # noqa: BLE001
                        per_grounder.append(
                            {
                                "backend": "unknown",
                                "ok": False,
                                "skipped": False,
                                "latency_ms": 0.0,
                                "error": _safe_text(f"{type(exc).__name__}: {exc}")[:300],
                            }
                        )
            finally:
                executor.shutdown(wait=True, cancel_futures=True)

        elapsed = round(max(0.0, (self._clock() - started) * 1000.0), 3)
        with self._lock:
            self._stats["warmups"] += 1
        ok_all = all(bool(item.get("ok")) for item in per_grounder)
        errors = "; ".join(
            f"[{i}] {item.get('error')}"
            for i, item in enumerate(per_grounder)
            if not item.get("ok")
        )
        return GroundingResult(
            ok=ok_all,
            backend=self.name,
            latency_ms=elapsed,
            error=(_safe_text(errors)[:1800] if not ok_all and errors else None),
            extra={
                "hedge_warmup_mode": mode,
                "hedge_warmup": per_grounder,
                "hedge_warmup_elapsed_ms": elapsed,
            },
        )

    # ------------------------------------------------------------------ close
    def close(self) -> None:
        """关闭所有底层 grounder（幂等；逐个捕获异常，永不抛出）。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        for grounder in self.grounders:
            fn = getattr(grounder, "close", None)
            if callable(fn):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass
