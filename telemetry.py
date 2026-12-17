#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""落子 v2.0 结构化遥测记录器（JSONL，纯标准库）。

设计目标
--------
* **缺省 no-op**：不调用 :func:`configure` / 不传 path 时，所有 API 都是可关闭的空操作，
  不创建文件、不抛异常、几乎零开销；业务代码可以无条件埋点。
* **结构化 JSONL**：每行一个 JSON 对象，核心字段固定（见 ``CORE_FIELDS``），便于
  ``eval/metrics.py`` 直接聚合。
* **线程安全 / asyncio 安全**：写文件与序号分配在 ``threading.Lock`` 内完成；当前
  task/root 存在 ``contextvars.ContextVar`` 中，多线程、多 asyncio task 相互隔离。
* **可 append 到用户指定路径**：每条事件以 ``open(path, "a")`` 追加写入，自动创建父目录；
  已有文件内容不会被覆盖；同一 recorder 也可以设置 ``sync=True`` 逐条 fsync。
* **隐私默认安全**：不记录 API key（``sk-*``、Bearer、api_key/token/authorization/cookie 等）
  与音频内容（audio/pcm/wav/base64 等键、bytes 值、超长字符串）。见 ``_sanitize``。
* **上下文计时器 / 装饰器**：``with rec.timer(...) as t:`` 与 ``@rec.timed(...)`` 自动记录
  ``latency_ms``、``success``、``error``，异常照常向上抛出（记录失败后 re-raise）。

核心字段（每条事件一行）::

    schema_version  "1.0"
    seq             该 recorder 的单调写入序号（从 1 开始）
    ts              UTC ISO-8601，毫秒精度，例如 "2026-12-17T04:43:00.123Z"
    ts_ms           Unix epoch 毫秒（int）
    task_id         任务 id（emit 参数 > 当前 task_scope > 默认 task id；可为 null）
    root            根任务 id（嵌套 task_scope 时保持外层 root；缺省 = task_id）
    kind            事件类型：task_start / model_call / ground / action / verify / task_end / ...
    stage           阶段：intake / plan / locate / execute / verify / finish ...
    action          动作名：click / click_here / type_text / propose_plan / finish ...
    route           路由：vision / realtime / text / ocr / ...
    success         bool | null（动作/校验是否成功；必须用布尔语义，metrics 用 ``is True`` 判定）
    latency_ms      float | null（毫秒；计时器自动写入，或显式传入）
    error           str | null（异常/失败原因，已脱敏）
    extra           对象（已递归脱敏；无则 ``{}``）

推荐事件约定（``eval/metrics.py`` 依赖这些约定，详见 docs/EVAL_HARNESS.md）::

    kind="task_start"                      任务开始
    kind="ground"    action="click" route="vision"
                     success=<点是否落在 GT bbox 内>
                     extra={"target_id","kind","center_hit","distance_px","iou",...}
    kind="verify"    success=<verifier 是否通过>  extra={"verified": True}
    kind="task_end"  success=<模型是否自述成功>
                     （模型自述成功但 verifier 失败/未验证 => false-success）

快速上手::

    import telemetry as tm

    rec = tm.configure("traces/run.jsonl")        # 或 tm.configure_from_env()
    with rec.task_scope("task-001"):
        with rec.timer("ground", stage="locate", action="click", route="vision") as t:
            t.extra.update({"target_id": "light_web_login__login_button", "center_hit": True})
            ...
        rec.emit("verify", stage="verify", success=True, latency_ms=12.5, extra={"verified": True})
        rec.emit("task_end", stage="finish", success=True)

    @rec.timed("model_call", stage="plan", action="propose_plan", route="realtime")
    def plan(obs): ...

更多用法、指标口径与接入约定见 ``docs/EVAL_HARNESS.md``。
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import inspect
import json
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

__all__ = [
    "SCHEMA_VERSION",
    "CORE_FIELDS",
    "TelemetryRecorder",
    "TimerHandle",
    "get_recorder",
    "configure",
    "configure_from_env",
    "reset_recorder",
    "emit",
    "timer",
    "timed",
    "task_scope",
    "current_task_id",
    "current_root_id",
    "new_task_id",
    "read_events",
]

SCHEMA_VERSION = "1.0"
CORE_FIELDS: tuple[str, ...] = (
    "schema_version",
    "ts",
    "ts_ms",
    "task_id",
    "root",
    "kind",
    "stage",
    "action",
    "route",
    "success",
    "latency_ms",
    "error",
    "extra",
)

#: task 级上下文（contextvars：线程 / asyncio task 各自隔离）
_CURRENT_TASK: contextvars.ContextVar[str | None] = contextvars.ContextVar("luozi_task_id", default=None)
_CURRENT_ROOT: contextvars.ContextVar[str | None] = contextvars.ContextVar("luozi_root_task_id", default=None)

# ---------------------------------------------------------------------------
# 脱敏规则
# ---------------------------------------------------------------------------
# 键名命中即整值丢弃（替换为占位符），绝不会把原值写入 JSONL。
_SECRET_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|id[_-]?token|"
    r"^token$|^tokens?$|secret|password|passwd|^pwd$|authorization|cookie|credential|"
    r"private[_-]?key|dashscope|bearer|x-api-key|session[_-]?id)"
)
_AUDIO_KEY_RE = re.compile(
    r"(?i)(audio|pcm|wav|waveform|mic[_-]?buffer|voice[_-]?(?:data|content|bytes|chunk)|"
    r"sound|recording|opus|speech[_-]?(?:data|bytes|content)|base64|b64)"
)

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]{6,}")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}\b")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|secret|"
    r"password|passwd|pwd|authorization|cookie|credential|private[_-]?key|dashscope[_-]?api[_-]?key)"
    r"(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&\"']+)"
)

#: 键被命中时写入的占位符
REDACTED = "[REDACTED]"
AUDIO_REDACTED = "[AUDIO_REDACTED]"

_SECRET_KEY_RE_PLACEHOLDER = REDACTED  # 兼容旧引用


def _scrub_string(text: str, max_len: int = 400) -> str:
    """抹掉字符串里的密钥形态并截断；用于 error 与任意 extra 字符串。"""
    s = str(text)
    # 顺序很重要：先处理 "Bearer <token>"，否则 KV 规则会把 "Authorization: Bearer" 吃掉而漏掉 token
    s = _BEARER_RE.sub("Bearer " + REDACTED, s)
    s = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", s)
    s = _SK_RE.sub(REDACTED, s)
    if max_len > 0 and len(s) > max_len:
        s = s[:max_len] + f"…[truncated:{len(s)}chars]"
    return s


def _is_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(str(key)))


def _is_audio_key(key: str) -> bool:
    return bool(_AUDIO_KEY_RE.search(str(key)))


def sanitize(value: Any, *, key: str | None = None, depth: int = 0, max_depth: int = 5,
             max_str_len: int = 400, max_items: int = 32,
             _ancestors: set[int] | None = None) -> Any:
    """递归脱敏，返回可 JSON 序列化的新对象（不修改入参）。

    * secret 键 -> ``"[REDACTED]"``；audio 键 -> ``"[AUDIO_REDACTED]"``
    * bytes/bytearray/memoryview -> ``"<bytes:N>"``（绝不写入原始音频/二进制）
    * 字符串：抹掉 ``sk-*`` / ``Bearer`` / ``api_key=...`` 等形态并截断
    * 容器：限制深度（默认 5）与每层元素数（默认 32），防环、防巨量数据
    """
    if key is not None:
        if _is_secret_key(key):
            return REDACTED
        if _is_audio_key(key):
            return AUDIO_REDACTED
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return str(value)
        return value
    if isinstance(value, str):
        return _scrub_string(value, max_str_len)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<bytes:{len(value)}>"
    if _ancestors is None:
        _ancestors = set()
    if isinstance(value, Mapping):
        if depth >= max_depth:
            return f"<dict:depth_limit:{len(value)}>"
        oid = id(value)
        if oid in _ancestors:
            return "<recursive>"
        _ancestors.add(oid)
        try:
            out: dict[str, Any] = {}
            for i, (k, v) in enumerate(value.items()):
                if i >= max_items:
                    out["__truncated_items__"] = len(value) - max_items
                    break
                ks = str(k)
                out[ks] = sanitize(v, key=ks, depth=depth + 1, max_depth=max_depth,
                                   max_str_len=max_str_len, max_items=max_items, _ancestors=_ancestors)
            return out
        finally:
            _ancestors.discard(oid)
    if isinstance(value, (list, tuple, set, frozenset)):
        if depth >= max_depth:
            return f"<list:depth_limit:{len(value)}>"
        oid = id(value)
        if oid in _ancestors:
            return "<recursive>"
        _ancestors.add(oid)
        try:
            items = list(value)
            out_list = [
                sanitize(v, key=None, depth=depth + 1, max_depth=max_depth,
                         max_str_len=max_str_len, max_items=max_items, _ancestors=_ancestors)
                for v in items[:max_items]
            ]
            if len(items) > max_items:
                out_list.append(f"<truncated:{len(items) - max_items} more>")
            return out_list
        finally:
            _ancestors.discard(oid)
    try:
        return _scrub_string(repr(value), max_str_len)
    except Exception:  # pragma: no cover - defensive
        return "<unserializable>"


# ---------------------------------------------------------------------------
# 字段规整
# ---------------------------------------------------------------------------
def _iso_utc(epoch_seconds: float) -> str:
    dt = datetime.fromtimestamp(epoch_seconds, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(epoch_seconds * 1000) % 1000:03d}Z"


def _short_str(value: Any, limit: int = 120) -> str | None:
    if value is None:
        return None
    s = _scrub_string(str(value), limit)
    return s if s != "" else None


def _coerce_success(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    return bool(value)


def _coerce_latency(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(max(f, 0.0), 3)


def _exception_error(exc: BaseException, max_str_len: int = 400) -> str:
    try:
        text = f"{type(exc).__name__}: {exc}"
    except Exception:  # pragma: no cover - defensive
        text = type(exc).__name__
    return _scrub_string(text, max_str_len)


def new_task_id(prefix: str = "task") -> str:
    """生成短任务 id：``task-<12hex>``。"""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------------------
# 计时器句柄（同步 + 异步上下文管理器）
# ---------------------------------------------------------------------------
class TimerHandle:
    """``rec.timer(...)`` 返回的句柄，可同步/异步 ``with`` 使用。

    在块内可以：

    * ``t.extra["target_id"] = ...`` 追加事件字段（退出时合并进 ``extra``）
    * ``t.success = False`` 标记逻辑失败（不抛异常也会记录 ``success=false``）
    * ``t.error = "..."`` 自定义失败原因
    * ``t.mark_failure("reason")`` 等价于同时设置上面两项
    * 退出后读取 ``t.latency_ms``（毫秒，浮点）

    抛出异常时：记录 ``success=false`` 与 ``error="ExcType: message"``（已脱敏），
    然后 **原样 re-raise**（不吞异常）。
    """

    def __init__(self, recorder: "TelemetryRecorder", kind: str, *, stage: str | None = None,
                 action: str | None = None, route: str | None = None, task_id: str | None = None,
                 root: str | None = None, extra: Mapping[str, Any] | None = None,
                 success: bool | None = None, error: str | None = None) -> None:
        self._recorder = recorder
        self.kind = kind
        self.stage = stage
        self.action = action
        self.route = route
        self.task_id = task_id
        self.root = root
        self._base_extra: dict[str, Any] = dict(extra or {})
        self.extra: dict[str, Any] = {}
        self.success = success
        self.error = error
        self.latency_ms: float | None = None
        self._entered = False
        self._start: float | None = None
        self._resolved_task: str | None = None
        self._resolved_root: str | None = None

    # -- 便捷方法 ---------------------------------------------------------
    def mark_failure(self, error: str | None = None) -> None:
        self.success = False
        if error is not None:
            self.error = error

    def set_extra(self, mapping: Mapping[str, Any] | None = None, **kwargs: Any) -> None:
        if mapping:
            self.extra.update(mapping)
        if kwargs:
            self.extra.update(kwargs)

    # -- 内部 -------------------------------------------------------------
    def _enter(self) -> "TimerHandle":
        if not self._recorder.enabled or self._entered:
            return self
        self._entered = True
        self._start = self._recorder._clock()
        self._resolved_task = self.task_id if self.task_id is not None else _CURRENT_TASK.get()
        if self._resolved_task is None:
            self._resolved_task = self._recorder._default_task_id
        root = self.root if self.root is not None else _CURRENT_ROOT.get()
        self._resolved_root = root if root is not None else self._resolved_task
        self.task_id = self._resolved_task
        self.root = self._resolved_root
        return self

    def _exit(self, exc_type: type[BaseException] | None, exc: BaseException | None,
              tb: Any) -> bool:
        if not self._entered:
            return False
        self._entered = False
        rec = self._recorder
        elapsed_ms: float | None = None
        if self._start is not None:
            elapsed_ms = max(0.0, (rec._clock() - self._start) * 1000.0)
            elapsed_ms = round(elapsed_ms, 3)
        self.latency_ms = elapsed_ms

        if exc is not None:
            success: bool | None = False
            error = self.error if self.error else _exception_error(exc, rec.max_str_len)
        else:
            success = True if self.success is None else bool(self.success)
            error = self.error

        extra: dict[str, Any] = dict(self._base_extra)
        extra.update(self.extra)
        rec.emit(
            self.kind,
            stage=self.stage,
            action=self.action,
            route=self.route,
            task_id=self._resolved_task,
            root=self._resolved_root,
            success=success,
            latency_ms=elapsed_ms,
            error=error,
            extra=extra,
        )
        return False  # 永不吞异常

    def __enter__(self) -> "TimerHandle":
        return self._enter()

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: Any) -> bool:
        return self._exit(exc_type, exc, tb)

    async def __aenter__(self) -> "TimerHandle":
        return self._enter()

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                         tb: Any) -> bool:
        return self._exit(exc_type, exc, tb)


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------
class TelemetryRecorder:
    """JSONL 遥测记录器。

    Parameters
    ----------
    path:
        目标 JSONL 路径。``None`` 时默认禁用（no-op）。
    enabled:
        ``None``（默认）时：给了 path 即启用，没给 path 即禁用。
        ``False`` 强制 no-op（即使给了 path 也不创建/写入文件）。
        ``True`` 必须同时给 path，否则 ``ValueError``。
    default_task_id:
        未设置 ``task_scope`` 且 ``emit`` 未显式传 ``task_id`` 时使用的兜底 task id。
    clock:
        计时函数（默认 ``time.perf_counter``），测试可注入假时钟。
    max_str_len / max_depth / max_items:
        脱敏时的字符串截断长度、容器深度与元素数上限。
    raise_on_error:
        默认 ``False``：写盘失败不打断业务，只累加 ``stats["errors"]`` 并记录 ``last_error``。
        置 ``True`` 时写盘失败会抛异常（仅建议测试/严格模式）。
    sync:
        ``True`` 时每写一条执行 flush+fsync（更稳但更慢），默认 ``False``。
    """

    def __init__(self, path: str | os.PathLike[str] | None = None, *,
                 enabled: bool | None = None,
                 default_task_id: str | None = None,
                 clock: Callable[[], float] | None = None,
                 max_str_len: int = 400,
                 max_depth: int = 5,
                 max_items: int = 32,
                 raise_on_error: bool = False,
                 sync: bool = False) -> None:
        raw_path = None
        if path is not None and str(path).strip() != "":
            raw_path = Path(path).expanduser()
        if enabled is None:
            enabled = raw_path is not None
        enabled = bool(enabled)
        if enabled and raw_path is None:
            raise ValueError("TelemetryRecorder(enabled=True) 需要提供 path")
        self._path: Path | None = raw_path.resolve() if raw_path is not None else None
        self._enabled = enabled
        self._closed = False
        self._default_task_id = default_task_id
        self._clock: Callable[[], float] = clock or time.perf_counter
        self.max_str_len = int(max_str_len)
        self.max_depth = int(max_depth)
        self.max_items = int(max_items)
        self.raise_on_error = bool(raise_on_error)
        self.sync = bool(sync)
        self._lock = threading.RLock()
        self._seq = 0
        self._written = 0
        self._errors = 0
        self._last_error: str | None = None
        if self._enabled and self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)

    # -- 属性 -------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._enabled,
                "path": str(self._path) if self._path is not None else None,
                "written": self._written,
                "errors": self._errors,
                "last_error": self._last_error,
                "closed": self._closed,
            }

    # -- 写事件 -----------------------------------------------------------
    def emit(self, kind: str = "event", *, task_id: str | None = None, root: str | None = None,
             stage: str | None = None, action: str | None = None, route: str | None = None,
             success: bool | None = None, latency_ms: float | None = None,
             error: str | None = None, extra: Mapping[str, Any] | None = None) -> bool:
        """追加写入一条事件；禁用/已关闭时立即返回 ``False``（no-op）。

        返回 ``True`` 表示已成功写入一行。``extra`` 会被递归脱敏复制，不会修改调用方对象。
        任何字段都可以省略（写为 null / ``{}``）。
        """
        if not self._enabled or self._closed or self._path is None:
            return False
        try:
            now = time.time()
            resolved_task = _short_str(task_id, 128) if task_id is not None else _CURRENT_TASK.get()
            if resolved_task is None:
                resolved_task = self._default_task_id
            resolved_root = _short_str(root, 128) if root is not None else _CURRENT_ROOT.get()
            if resolved_root is None:
                resolved_root = resolved_task
            if extra is None:
                clean_extra: dict[str, Any] = {}
            elif isinstance(extra, Mapping):
                clean_extra = sanitize(extra, max_depth=self.max_depth,
                                       max_str_len=self.max_str_len, max_items=self.max_items)
            else:
                clean_extra = {"value": sanitize(extra, max_depth=self.max_depth,
                                                 max_str_len=self.max_str_len, max_items=self.max_items)}
            if error is not None and not isinstance(error, str):
                error = repr(error)
            record: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "ts": _iso_utc(now),
                "ts_ms": int(now * 1000),
                "task_id": resolved_task,
                "root": resolved_root,
                "kind": _short_str(kind, 80) if kind is not None else "event",
                "stage": _short_str(stage, 80),
                "action": _short_str(action, 80),
                "route": _short_str(route, 80),
                "success": _coerce_success(success),
                "latency_ms": _coerce_latency(latency_ms),
                "error": _scrub_string(error, self.max_str_len) if error is not None else None,
                "extra": clean_extra,
            }
            if record["kind"] is None:
                record["kind"] = "event"
            with self._lock:
                if self._closed or self._path is None:
                    return False
                self._seq += 1
                record["seq"] = self._seq
                line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)
                with open(self._path, "a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line + "\n")
                    if self.sync:
                        fh.flush()
                        os.fsync(fh.fileno())
                self._written += 1
                self._last_error = None
                return True
        except Exception as exc:  # 遥测失败不应打断业务
            with self._lock:
                self._errors += 1
                self._last_error = _exception_error(exc, self.max_str_len)
            if self.raise_on_error:
                raise
            return False

    # -- 上下文计时器 / 装饰器 --------------------------------------------
    def timer(self, kind: str = "span", *, stage: str | None = None, action: str | None = None,
              route: str | None = None, task_id: str | None = None, root: str | None = None,
              extra: Mapping[str, Any] | None = None,
              success: bool | None = None, error: str | None = None) -> TimerHandle:
        """返回计时句柄；支持 ``with`` 与 ``async with``。见 :class:`TimerHandle`。"""
        return TimerHandle(self, kind, stage=stage, action=action, route=route, task_id=task_id,
                           root=root, extra=extra, success=success, error=error)

    # 显式别名，方便异步代码书写可读性更高
    atimer = timer

    def timed(self, kind: str = "span", *, stage: str | None = None, action: str | None = None,
              route: str | None = None, task_id: str | None = None, root: str | None = None,
              extra: Mapping[str, Any] | None = None,
              success: bool | None = None) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """装饰器：自动记录函数耗时/成功失败；同时支持同步函数与 ``async def`` 协程。

        ``@rec.timed("model_call", stage="plan", action="propose_plan", route="realtime")``
        """
        if callable(kind) and not isinstance(kind, str):  # 兼容裸 @rec.timed 用法
            fn = kind
            return self.timed("span", stage=stage, action=action, route=route, task_id=task_id,
                              root=root, extra=extra, success=success)(fn)

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            if inspect.iscoroutinefunction(fn):
                @functools.wraps(fn)
                async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                    async with self.timer(kind, stage=stage, action=action, route=route,
                                          task_id=task_id, root=root, extra=extra,
                                          success=success):
                        return await fn(*args, **kwargs)

                async_wrapper.__luozi_timed__ = True  # type: ignore[attr-defined]
                return async_wrapper

            @functools.wraps(fn)
            def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
                with self.timer(kind, stage=stage, action=action, route=route, task_id=task_id,
                                root=root, extra=extra, success=success):
                    return fn(*args, **kwargs)

            sync_wrapper.__luozi_timed__ = True  # type: ignore[attr-defined]
            return sync_wrapper

        return decorator

    # -- 任务上下文 --------------------------------------------------------
    def task_scope(self, task_id: str | None, *, root: str | None = None) -> contextlib.AbstractContextManager[str | None]:
        """绑定当前 task_id / root 的上下文管理器（委托模块级 :func:`task_scope`）。"""
        return task_scope(task_id, root=root)

    # -- 生命周期 ----------------------------------------------------------
    def close(self) -> None:
        """关闭 recorder（之后 emit 为 no-op）。不会删除文件。"""
        with self._lock:
            self._closed = True

    def __enter__(self) -> "TelemetryRecorder":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.close()
        return False

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (f"TelemetryRecorder(enabled={self._enabled}, path={str(self._path) if self._path else None!r}, "
                f"written={self._written}, errors={self._errors})")


# ---------------------------------------------------------------------------
# 模块级默认 recorder + 便捷函数（默认 no-op，configure 后全局生效）
# ---------------------------------------------------------------------------
_default_recorder_lock = threading.Lock()
_default_recorder: TelemetryRecorder = TelemetryRecorder()


def get_recorder() -> TelemetryRecorder:
    """返回当前模块级默认 recorder（未 configure 时是禁用的 no-op）。"""
    return _default_recorder


def configure(path: str | os.PathLike[str] | None = None, *,
              enabled: bool | None = None, **kwargs: Any) -> TelemetryRecorder:
    """配置并返回模块级默认 recorder；``path`` 指定的文件以 append 方式写入。

    ``configure(None, enabled=False)`` 或 ``configure(enabled=False)`` 可恢复 no-op。
    """
    global _default_recorder
    rec = TelemetryRecorder(path, enabled=enabled, **kwargs)
    with _default_recorder_lock:
        _default_recorder = rec
    return rec


def configure_from_env(env: Mapping[str, str] | None = None, **kwargs: Any) -> TelemetryRecorder:
    """从环境变量配置（无环境变量时保持 no-op）。

    * ``LUOZI_TELEMETRY_PATH``：JSONL 输出路径（也接受 ``LUOZI_TRACE_PATH``）
    * ``LUOZI_TELEMETRY``：``0/false/off/no`` 强制关闭；``1/true/on/yes`` 需要路径才启用；
      未设置时：有路径即启用。
    """
    env = os.environ if env is None else env
    raw_path = env.get("LUOZI_TELEMETRY_PATH") or env.get("LUOZI_TRACE_PATH")
    flag = str(env.get("LUOZI_TELEMETRY", "")).strip().lower()
    if flag in ("0", "false", "no", "off", "disabled") or not raw_path:
        return configure(None, enabled=False)
    return configure(raw_path, enabled=True, **kwargs)


def reset_recorder() -> None:
    """恢复模块级默认 recorder 为禁用 no-op（主要用于测试清理）。"""
    global _default_recorder
    with _default_recorder_lock:
        _default_recorder = TelemetryRecorder()


def emit(kind: str = "event", **kwargs: Any) -> bool:
    """向模块级默认 recorder 写一条事件（未 configure 时为 no-op，返回 False）。"""
    return _default_recorder.emit(kind, **kwargs)


def timer(kind: str = "span", **kwargs: Any) -> TimerHandle:
    """模块级便捷计时器：``with telemetry.timer("ground", stage="locate") as t: ...``"""
    return _default_recorder.timer(kind, **kwargs)


def timed(kind: str = "span", **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """模块级便捷装饰器。"""
    return _default_recorder.timed(kind, **kwargs)


# ---------------------------------------------------------------------------
# 任务上下文
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def task_scope(task_id: str | None, *, root: str | None = None) -> Iterator[str | None]:
    """绑定当前 task_id（contextvar）。可嵌套：内层 task_id 覆盖、root 默认沿用外层。

    线程与 asyncio task 各自隔离；子线程默认不继承上下文，请在线程内部使用
    ``with task_scope(...)`` 或显式 ``emit(task_id=...)``。
    """
    tid = _short_str(task_id, 128) if task_id is not None else None
    prev_root = _CURRENT_ROOT.get()
    new_root = _short_str(root, 128) if root is not None else (prev_root if prev_root is not None else tid)
    token_task = _CURRENT_TASK.set(tid)
    token_root = _CURRENT_ROOT.set(new_root)
    try:
        yield tid
    finally:
        _CURRENT_TASK.reset(token_task)
        _CURRENT_ROOT.reset(token_root)


def current_task_id() -> str | None:
    """当前上下文中的 task_id（未设置返回 None）。"""
    return _CURRENT_TASK.get()


def current_root_id() -> str | None:
    """当前上下文中的 root task id（未设置返回 None）。"""
    return _CURRENT_ROOT.get()


# ---------------------------------------------------------------------------
# 读取帮助（评测/调试用）
# ---------------------------------------------------------------------------
def read_events(path: str | os.PathLike[str], *, skip_invalid: bool = True) -> list[dict[str, Any]]:
    """读取 JSONL 事件文件为 dict 列表；默认跳过空行与解析失败的行。"""
    events: list[dict[str, Any]] = []
    with open(Path(path).expanduser(), "r", encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                if skip_invalid:
                    continue
                raise ValueError(f"{path}:{line_no}: invalid JSON line") from None
            if isinstance(obj, dict):
                events.append(obj)
    return events


if __name__ == "__main__":  # pragma: no cover - 简单自检
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "selftest.jsonl"
        r = TelemetryRecorder(p)
        with r.task_scope("demo-task"):
            with r.timer("ground", stage="locate", action="click", route="vision") as h:
                h.extra.update({"target_id": "demo__btn", "center_hit": True})
                time.sleep(0.01)
            r.emit("verify", stage="verify", success=True, extra={"verified": True})
            r.emit("task_end", stage="finish", success=True)
        print(r.stats)
        for ev in read_events(p):
            print(json.dumps(ev, ensure_ascii=False))
