#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""eval 内部共享的统计小工具（纯标准库，无第三方依赖）。

* :func:`percentile` —— 线性插值分位数（与 numpy.percentile 默认行为一致，n=1 返回自身）
* :func:`summarize`  —— count / mean / median / p50 / p95 / min / max（可带单位后缀）
* :func:`rate`       —— 安全比率（分母为 0 返回 None，保留 6 位小数）
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Sequence


def _clean(values: Iterable[Any]) -> list[float]:
    out: list[float] = []
    for v in values:
        if v is None or isinstance(v, bool):
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            out.append(f)
    return out


def percentile(values: Sequence[float] | Iterable[float], q: float) -> float | None:
    """线性插值分位数。

    ``rank = (n - 1) * q / 100``，在相邻有序值之间线性插值；``q`` 取 0..100。
    空输入返回 ``None``；``q`` 越界抛 ``ValueError``。``p95`` 即 ``percentile(v, 95)``。
    """
    q = float(q)
    if not (0.0 <= q <= 100.0):
        raise ValueError(f"q must be in [0, 100], got {q!r}")
    vals = sorted(_clean(values))
    n = len(vals)
    if n == 0:
        return None
    if n == 1:
        return vals[0]
    rank = (n - 1) * q / 100.0
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return vals[lo]
    frac = rank - lo
    return vals[lo] + (vals[hi] - vals[lo]) * frac


def summarize(values: Sequence[float] | Iterable[float], suffix: str = "") -> dict[str, Any]:
    """返回 ``count / mean / median / p50 / p95 / min / max`` 统计字典。

    ``suffix`` 会追加到除 ``count`` 外的键名后，例如 ``suffix="_ms"`` ->
    ``mean_ms``、``median_ms``、``p50_ms``、``p95_ms``、``min_ms``、``max_ms``。
    无有效数值时 ``count=0``，其余键为 ``None``。数值四舍五入到 3 位小数。
    """
    vals = sorted(_clean(values))
    n = len(vals)
    keys = ("mean", "median", "p50", "p95", "min", "max")
    if n == 0:
        out: dict[str, Any] = {"count": 0}
        for k in keys:
            out[f"{k}{suffix}"] = None
        return out
    mean_v = sum(vals) / n
    median_v = percentile(vals, 50.0)
    p95_v = percentile(vals, 95.0)
    raw = {
        "mean": mean_v,
        "median": median_v,
        "p50": median_v,
        "p95": p95_v,
        "min": vals[0],
        "max": vals[-1],
    }
    out = {"count": n}
    for k in keys:
        v = raw[k]
        out[f"{k}{suffix}"] = round(float(v), 3) if v is not None else None
    return out


def rate(numerator: int, denominator: int | None) -> float | None:
    """``numerator / denominator``；分母为 0 或 None 时返回 None；保留 6 位小数。"""
    if not denominator:
        return None
    return round(float(numerator) / float(denominator), 6)
