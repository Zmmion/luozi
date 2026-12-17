#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""落子 v2.0 遥测指标聚合：从 JSONL traces 计算任务成功率、false-success、grounding 命中率与延迟分位数。

设计说明（口径详见 ``docs/EVAL_HARNESS.md``）
--------------------------------------------
输入：``telemetry.py`` 写出的 JSONL（每行一条事件）；也接受直接传入事件 dict 列表。

约定的事件 kinds（可用参数覆盖）：

* ``task_start``  任务开始（用于统计出现过的任务；其实任何带 ``task_id`` 的事件都会登记任务）
* ``ground`` / ``grounding``  一次 grounding 决策：``success`` = 点是否落在 bbox 内（top-1 hit），
  ``extra.center_hit`` = 预测点是否在 GT 中心半径内，``extra.distance_px`` = 到 GT 中心的像素距离，
  ``extra.kind`` = 目标类型（button / icon_only / ...）
* ``verify`` / ``verifier`` / ``verification``  verifier 结果：``success`` 为 bool；
  ``extra.verified=false`` 的事件不算有效验证。每个任务取**最后一次有效 verifier 结果**。
* ``task_end`` / ``finish``  模型结束任务并自述结果：``success=true`` 或
  ``extra.claimed_success=true`` 表示“模型自述成功”。每个任务取**最后一次 claim 事件**。

任务级口径
----------
* ``verified``：该任务存在有效 verifier 结果。
* ``success``：``verified and verify_success`` —— **只认 verifier**，未验证不算成功。
* ``false_success``：``claimed_success and not success``，即“模型自述成功但 verifier 失败/未验证”。
  细分为 ``unverified``（无验证）与 ``verified_failed``（验证失败）。
* ``task_success_rate`` = 成功任务数 / 已验证任务数（**主指标**，必须与 ``verified_coverage`` 一起看）。
* ``overall_success_rate`` = 成功任务数 / 全部任务数（未验证按未成功计，端到端保守口径）。
* ``false_success_rate`` = false-success 数 / 自述成功任务数；``false_success_rate_all_tasks`` 分母为全部任务。

延迟口径
--------
* 收集所有 ``latency_ms`` 为有限数值的事件 → ``latency_ms.overall`` 及 ``by_kind`` / ``by_stage`` /
  ``by_action`` / ``by_route`` 分组；输出 count / mean / median / p50 / p95 / min / max。
* ``p50 == median``；p95 用线性插值分位数（见 ``_stats.percentile``）。
* 没有 latency_ms 的事件不参与延迟统计（不当作 0）。

Grounding 口径
---------------
* 分母只统计 grounding 事件本身（一次决策一条事件；重试会记多条）。
* top-1 hit：优先 ``extra.top1_hit``（若为 bool），否则 ``success``；仅当其中存在 bool 才算已评估。
* center hit：仅统计 ``extra.center_hit`` 为 bool 的事件；``center_hit_rate = hits / center_evaluated``。
* ``center_distance_px``：对提供了 ``extra.distance_px`` 的 grounding 事件求 mean/median/p50/p95。
* ``by_target_kind``：按 ``extra.kind``（目标类型）分桶。

CLI::

    python eval/metrics.py eval/examples/sample_traces.jsonl
    python eval/metrics.py eval/examples/sample_traces.jsonl --out eval/results/metrics_sample.json
    python eval/metrics.py traces_dir/ --print-json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

try:  # 作为包导入（python -m eval.metrics / from eval import metrics）
    from ._stats import percentile, rate, summarize
except ImportError:  # 直接运行脚本（python eval/metrics.py）
    from _stats import percentile, rate, summarize  # type: ignore[no-redef]

SCHEMA_VERSION = "1.0"
DEFAULT_CLAIM_KINDS: tuple[str, ...] = ("task_end", "finish")
DEFAULT_VERIFY_KINDS: tuple[str, ...] = ("verify", "verifier", "verification")
DEFAULT_GROUND_KINDS: tuple[str, ...] = ("ground", "grounding")

__all__ = [
    "SCHEMA_VERSION",
    "DEFAULT_CLAIM_KINDS",
    "DEFAULT_VERIFY_KINDS",
    "DEFAULT_GROUND_KINDS",
    "load_events",
    "load_events_with_info",
    "compute_metrics",
    "format_summary",
    "main",
]


# ---------------------------------------------------------------------------
# 读取 traces
# ---------------------------------------------------------------------------
def _expand_sources(sources: str | Path | Iterable[str | Path]) -> list[Path]:
    if isinstance(sources, (str, Path)):
        items: list[str | Path] = [sources]
    else:
        items = list(sources)
    paths: list[Path] = []
    for item in items:
        p = Path(item).expanduser()
        if p.is_dir():
            paths.extend(sorted(p.glob("*.jsonl")))
        else:
            paths.append(p)
    return paths


def load_events_with_info(sources: str | Path | Iterable[str | Path], *,
                          skip_invalid: bool = True) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """读取一个/多个 JSONL 文件（或目录下全部 ``*.jsonl``）。

    返回 ``(events, info)``；``info`` 含 ``files / lines / invalid_lines / blank_lines``。
    空行忽略；默认跳过非法 JSON 与非对象行并计入 ``invalid_lines``；``skip_invalid=False``
    时遇到非法行抛出 ``ValueError``（带文件名与行号）。不存在的文件抛 ``FileNotFoundError``。
    """
    paths = _expand_sources(sources)
    events: list[dict[str, Any]] = []
    info: dict[str, Any] = {"files": [], "lines": 0, "invalid_lines": 0, "blank_lines": 0}
    for p in paths:
        if not p.is_file():
            raise FileNotFoundError(f"trace file not found: {p}")
        info["files"].append(str(p))
        with open(p, "r", encoding="utf-8") as fh:
            for line_no, raw in enumerate(fh, 1):
                line = raw.strip()
                if not line:
                    info["blank_lines"] += 1
                    continue
                info["lines"] += 1
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError as exc:
                    if skip_invalid:
                        info["invalid_lines"] += 1
                        continue
                    raise ValueError(f"{p}:{line_no}: invalid JSON ({exc.msg})") from None
                if not isinstance(obj, dict):
                    if skip_invalid:
                        info["invalid_lines"] += 1
                        continue
                    raise ValueError(f"{p}:{line_no}: expected a JSON object, got {type(obj).__name__}")
                events.append(obj)
    return events, info


def load_events(sources: str | Path | Iterable[str | Path], *, skip_invalid: bool = True) -> list[dict[str, Any]]:
    """只返回事件列表的便捷版本。"""
    events, _ = load_events_with_info(sources, skip_invalid=skip_invalid)
    return events


# ---------------------------------------------------------------------------
# 字段读取小工具
# ---------------------------------------------------------------------------
def _kind_of(event: Mapping[str, Any]) -> str:
    v = event.get("kind")
    return str(v).strip().lower() if v is not None else ""


def _task_of(event: Mapping[str, Any]) -> str | None:
    v = event.get("task_id")
    if v is None:
        return None
    s = str(v).strip()
    return s if s else None


def _extra_of(event: Mapping[str, Any]) -> Mapping[str, Any]:
    v = event.get("extra")
    return v if isinstance(v, Mapping) else {}


def _number(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _norm_kinds(kinds: Iterable[str]) -> tuple[str, ...]:
    return tuple(str(k).strip().lower() for k in kinds if str(k).strip())


# ---------------------------------------------------------------------------
# 核心计算
# ---------------------------------------------------------------------------
def compute_metrics(events: Iterable[Mapping[str, Any]], *,
                    claim_kinds: Iterable[str] = DEFAULT_CLAIM_KINDS,
                    verify_kinds: Iterable[str] = DEFAULT_VERIFY_KINDS,
                    ground_kinds: Iterable[str] = DEFAULT_GROUND_KINDS,
                    include_per_task: bool = True,
                    source_info: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """从事件序列计算完整指标，返回可 JSON 序列化的字典（确定性、无时间戳）。

    ``events`` 可以是 :func:`telemetry.read_events` 的结果，也可以是任意满足 schema 的
    dict 序列。详见模块 docstring 的口径说明。
    """
    claim_set = set(_norm_kinds(claim_kinds))
    verify_set = set(_norm_kinds(verify_kinds))
    ground_set = set(_norm_kinds(ground_kinds))

    tasks: dict[str, dict[str, Any]] = {}
    latency_all: list[float] = []
    latency_by_kind: dict[str, list[float]] = {}
    latency_by_stage: dict[str, list[float]] = {}
    latency_by_action: dict[str, list[float]] = {}
    latency_by_route: dict[str, list[float]] = {}

    grounding_total = 0
    top1_evaluated = 0
    top1_hits = 0
    center_evaluated = 0
    center_hits = 0
    distances: list[float] = []
    ground_by_kind: dict[str, dict[str, int]] = {}

    event_count = 0
    with_task_id = 0
    claim_events = 0
    verify_events = 0
    ignored_verify_events = 0

    def task_state(tid: str) -> dict[str, Any]:
        st = tasks.get(tid)
        if st is None:
            st = {
                "task_id": tid,
                "events": 0,
                "claim_events": 0,
                "claimed_success": False,
                "verify_events": 0,
                "verified": False,
                "verify_success": None,
                "latency_ms": 0.0,
                "has_latency": False,
                "ground_events": 0,
                "ground_top1_hits": 0,
                "ground_center_evaluated": 0,
                "ground_center_hits": 0,
            }
            tasks[tid] = st
        return st

    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        event_count += 1
        kind = _kind_of(ev)
        extra = _extra_of(ev)
        tid = _task_of(ev)
        st: dict[str, Any] | None = None
        if tid is not None:
            with_task_id += 1
            st = task_state(tid)
            st["events"] += 1

        # ---- 延迟（所有事件） ----
        lat = _number(ev.get("latency_ms"))
        if lat is not None:
            lat = max(0.0, lat)
            latency_all.append(lat)
            if st is not None:
                st["latency_ms"] += lat
                st["has_latency"] = True
            k = str(ev.get("kind")) if ev.get("kind") is not None else None
            if k:
                latency_by_kind.setdefault(k, []).append(lat)
            stage = ev.get("stage")
            if stage is not None and str(stage) != "":
                latency_by_stage.setdefault(str(stage), []).append(lat)
            action = ev.get("action")
            if action is not None and str(action) != "":
                latency_by_action.setdefault(str(action), []).append(lat)
            route = ev.get("route")
            if route is not None and str(route) != "":
                latency_by_route.setdefault(str(route), []).append(lat)

        # ---- 任务级 claim / verify ----
        if st is not None and kind in claim_set:
            claim_events += 1
            st["claim_events"] += 1
            claimed = (ev.get("success") is True) or (extra.get("claimed_success") is True)
            st["claimed_success"] = bool(claimed)  # 最后一次 claim 生效
        if st is not None and kind in verify_set:
            verify_events += 1
            if extra.get("verified") is False:
                ignored_verify_events += 1
            else:
                succ = ev.get("success")
                if isinstance(succ, bool):
                    st["verified"] = True
                    st["verify_success"] = succ
                    st["verify_events"] += 1
                else:
                    ignored_verify_events += 1

        # ---- grounding ----
        if kind in ground_set:
            grounding_total += 1
            # top-1 hit：extra.top1_hit 优先（bool），否则 success（bool）
            hit_val: Any = extra.get("top1_hit") if isinstance(extra.get("top1_hit"), bool) else ev.get("success")
            scored_top1 = isinstance(hit_val, bool)
            hit = hit_val is True
            center_val = extra.get("center_hit")
            scored_center = isinstance(center_val, bool)
            center_hit = center_val is True
            if scored_top1:
                top1_evaluated += 1
                if hit:
                    top1_hits += 1
            if scored_center:
                center_evaluated += 1
                if center_hit:
                    center_hits += 1
            dist = _number(extra.get("distance_px"))
            if dist is not None:
                distances.append(max(0.0, dist))

            target_kind = extra.get("kind", extra.get("target_kind", "unknown"))
            tk = str(target_kind) if target_kind is not None and str(target_kind) != "" else "unknown"
            bucket = ground_by_kind.setdefault(tk, {
                "total": 0, "top1_evaluated": 0, "top1_hits": 0,
                "center_evaluated": 0, "center_hits": 0,
            })
            bucket["total"] += 1
            if scored_top1:
                bucket["top1_evaluated"] += 1
                if hit:
                    bucket["top1_hits"] += 1
            if scored_center:
                bucket["center_evaluated"] += 1
                if center_hit:
                    bucket["center_hits"] += 1

            if st is not None:
                st["ground_events"] += 1
                if scored_top1 and hit:
                    st["ground_top1_hits"] += 1
                if scored_center:
                    st["ground_center_evaluated"] += 1
                    if center_hit:
                        st["ground_center_hits"] += 1

    # ---- 逐任务收敛 ----
    per_task: list[dict[str, Any]] = []
    task_total = 0
    task_verified = 0
    task_claimed = 0
    task_success = 0
    false_success_count = 0
    false_unverified = 0
    false_verified_failed = 0
    unverified_no_claim = 0

    for tid, st in tasks.items():
        task_total += 1
        claimed = bool(st["claimed_success"])
        verified = bool(st["verified"])
        verify_success = st["verify_success"]
        success = bool(verified and verify_success is True)
        false_success = bool(claimed and not success)
        if claimed:
            task_claimed += 1
        if verified:
            task_verified += 1
        if success:
            task_success += 1
        if false_success:
            false_success_count += 1
            if verified:
                false_verified_failed += 1
            else:
                false_unverified += 1
        if not verified and not claimed:
            unverified_no_claim += 1

        if success:
            status = "success"
        elif verified and claimed:
            status = "false_success_verified_failed"
        elif verified:
            status = "failure"
        elif claimed:
            status = "false_success_unverified"
        else:
            status = "unverified_no_claim"

        row: dict[str, Any] = {
            "task_id": tid,
            "status": status,
            "success": success,
            "claimed_success": claimed,
            "verified": verified,
            "verify_success": verify_success,
            "false_success": false_success,
            "claim_events": st["claim_events"],
            "verify_events": st["verify_events"],
            "events": st["events"],
            "ground_events": st["ground_events"],
            "ground_top1_hits": st["ground_top1_hits"],
            "ground_center_evaluated": st["ground_center_evaluated"],
            "ground_center_hits": st["ground_center_hits"],
            "latency_ms_sum": round(st["latency_ms"], 3) if st["has_latency"] else None,
        }
        per_task.append(row)

    verified_failed_tasks = task_verified - task_success

    # ---- grounding 分桶 ----
    by_target_kind: dict[str, Any] = {}
    for tk in sorted(ground_by_kind):
        b = ground_by_kind[tk]
        by_target_kind[tk] = {
            "total": b["total"],
            "top1_evaluated": b["top1_evaluated"],
            "top1_hits": b["top1_hits"],
            "top1_hit_rate": rate(b["top1_hits"], b["top1_evaluated"]),
            "center_evaluated": b["center_evaluated"],
            "center_hits": b["center_hits"],
            "center_hit_rate": rate(b["center_hits"], b["center_evaluated"]),
        }

    grounding = {
        "total": grounding_total,
        "top1_evaluated": top1_evaluated,
        "top1_hits": top1_hits,
        "top1_hit_rate": rate(top1_hits, top1_evaluated),
        "top1_unscored": grounding_total - top1_evaluated,
        "center_evaluated": center_evaluated,
        "center_hits": center_hits,
        "center_hit_rate": rate(center_hits, center_evaluated),
        "center_unscored": grounding_total - center_evaluated,
        "center_distance_px": summarize(distances, suffix="_px"),
        "by_target_kind": by_target_kind,
    }

    latency_section = {
        "overall": summarize(latency_all, suffix="_ms"),
        "by_kind": {k: summarize(v, suffix="_ms") for k, v in sorted(latency_by_kind.items())},
        "by_stage": {k: summarize(v, suffix="_ms") for k, v in sorted(latency_by_stage.items())},
        "by_action": {k: summarize(v, suffix="_ms") for k, v in sorted(latency_by_action.items())},
        "by_route": {k: summarize(v, suffix="_ms") for k, v in sorted(latency_by_route.items())},
    }

    tasks_section: dict[str, Any] = {
        "total": task_total,
        "verified": task_verified,
        "unverified": task_total - task_verified,
        "claimed_success": task_claimed,
        "success": task_success,
        "verified_failed": verified_failed_tasks,
        "task_success_rate": rate(task_success, task_verified),
        "overall_success_rate": rate(task_success, task_total),
        "verified_coverage": rate(task_verified, task_total),
        "claimed_success_rate": rate(task_claimed, task_total),
        "false_success": {
            "count": false_success_count,
            "rate_among_claimed": rate(false_success_count, task_claimed),
            "rate_among_tasks": rate(false_success_count, task_total),
            "unverified_count": false_unverified,
            "verified_failed_count": false_verified_failed,
        },
        "unverified_no_claim": unverified_no_claim,
    }
    if include_per_task:
        tasks_section["per_task"] = per_task

    summary = {
        "events": event_count,
        "events_with_task_id": with_task_id,
        "events_without_task_id": event_count - with_task_id,
        "tasks": task_total,
        "tasks_verified": task_verified,
        "tasks_unverified": task_total - task_verified,
        "task_success_count": task_success,
        "task_success_rate": tasks_section["task_success_rate"],
        "overall_success_rate": tasks_section["overall_success_rate"],
        "verified_coverage": tasks_section["verified_coverage"],
        "claimed_success_count": task_claimed,
        "false_success_count": false_success_count,
        "false_success_rate": tasks_section["false_success"]["rate_among_claimed"],
        "false_success_rate_all_tasks": tasks_section["false_success"]["rate_among_tasks"],
        "false_success_unverified_count": false_unverified,
        "false_success_verified_failed_count": false_verified_failed,
        "grounding_total": grounding_total,
        "grounding_top1_hits": top1_hits,
        "grounding_top1_hit_rate": grounding["top1_hit_rate"],
        "grounding_center_hits": center_hits,
        "grounding_center_hit_rate": grounding["center_hit_rate"],
        "latency_mean_ms": latency_section["overall"]["mean_ms"],
        "latency_median_ms": latency_section["overall"]["median_ms"],
        "latency_p50_ms": latency_section["overall"]["p50_ms"],
        "latency_p95_ms": latency_section["overall"]["p95_ms"],
        "latency_count": latency_section["overall"]["count"],
    }

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_by": "eval/metrics.py",
        "sources": {
            "files": list(source_info.get("files", [])) if source_info else [],
            "invalid_lines": int(source_info.get("invalid_lines", 0)) if source_info else 0,
            "blank_lines": int(source_info.get("blank_lines", 0)) if source_info else 0,
        },
        "summary": summary,
        "tasks": tasks_section,
        "grounding": grounding,
        "latency_ms": latency_section,
        "event_counts": {
            "total": event_count,
            "with_task_id": with_task_id,
            "without_task_id": event_count - with_task_id,
            "claim_events": claim_events,
            "verify_events": verify_events,
            "ignored_verify_events": ignored_verify_events,
            "grounding_events": grounding_total,
        },
    }
    return result


# ---------------------------------------------------------------------------
# 人类可读摘要
# ---------------------------------------------------------------------------
def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.2f}%"


def _ms(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.1f}"


def _frac(num: int, den: int | None) -> str:
    return f"{num}/{den}" if den is not None else f"{num}/0"


def format_summary(result: Mapping[str, Any]) -> str:
    """把 :func:`compute_metrics` 的结果格式化成多行中文摘要（用于 CLI stdout）。"""
    s = result["summary"]
    t = result["tasks"]
    g = result["grounding"]
    lat = result["latency_ms"]["overall"]
    fs = t["false_success"]
    lines: list[str] = []
    lines.append("== 落子遥测指标（eval/metrics.py） ==")
    lines.append(
        f"事件: {s['events']} 条 | 任务: {s['tasks']} | 无 task_id 事件: {s['events_without_task_id']} | "
        f"无效行: {result['sources']['invalid_lines']}"
    )
    lines.append(
        f"任务成功率(仅已验证任务): {_frac(t['success'], t['verified'])} = {_pct(t['task_success_rate'])}"
        f"   |   端到端成功率(全部任务): {_frac(t['success'], t['total'])} = {_pct(t['overall_success_rate'])}"
        f"   |   verifier 覆盖率: {_frac(t['verified'], t['total'])} = {_pct(t['verified_coverage'])}"
    )
    lines.append(
        f"自述成功: {_frac(t['claimed_success'], t['total'])} = {_pct(t['claimed_success_rate'])}"
        f"   |   false-success: {fs['count']} 条（未验证 {fs['unverified_count']} + 验证失败 {fs['verified_failed_count']}）"
        f"；占自述成功 {_pct(fs['rate_among_claimed'])}，占全部任务 {_pct(fs['rate_among_tasks'])}"
    )
    lines.append(
        f"Grounding: n={g['total']} | top-1 hit {g['top1_hits']}/{g['top1_evaluated']} = {_pct(g['top1_hit_rate'])}"
        f" | center hit {g['center_hits']}/{g['center_evaluated']} = {_pct(g['center_hit_rate'])}"
        f" | center dist mean {_ms(g['center_distance_px']['mean_px'])}px / p50 {_ms(g['center_distance_px']['p50_px'])}px / "
        f"p95 {_ms(g['center_distance_px']['p95_px'])}px"
    )
    lines.append(
        f"延迟(ms): n={lat['count']} | mean {_ms(lat['mean_ms'])} | median {_ms(lat['median_ms'])} | "
        f"p50 {_ms(lat['p50_ms'])} | p95 {_ms(lat['p95_ms'])} | min {_ms(lat['min_ms'])} | max {_ms(lat['max_ms'])}"
    )
    if result["latency_ms"]["by_kind"]:
        parts = []
        for k, v in result["latency_ms"]["by_kind"].items():
            parts.append(f"{k}: n={v['count']} mean={_ms(v['mean_ms'])} p95={_ms(v['p95_ms'])}")
        lines.append("  按 kind: " + " | ".join(parts))
    if g["by_target_kind"]:
        parts = []
        for k, v in g["by_target_kind"].items():
            parts.append(
                f"{k}: top1 {v['top1_hits']}/{v['top1_evaluated']} ({_pct(v['top1_hit_rate'])})"
                + (f", center {v['center_hits']}/{v['center_evaluated']} ({_pct(v['center_hit_rate'])})"
                   if v["center_evaluated"] else "")
            )
        lines.append("  grounding 按目标类型: " + " | ".join(parts))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="eval/metrics.py",
        description="从落子 JSONL traces 计算任务成功率、false-success、grounding 命中率与延迟分位数。",
    )
    p.add_argument("traces", nargs="+", help="JSONL 文件；或目录（读取其中全部 *.jsonl）")
    p.add_argument("--out", "--json-out", dest="out", default=None, help="将完整指标 JSON 写入该路径")
    p.add_argument("--print-json", action="store_true", help="stdout 只打印 JSON（不打印中文摘要）")
    p.add_argument("--no-per-task", action="store_true", help="JSON 中省略 tasks.per_task 明细")
    p.add_argument("--claim-kind", action="append", default=None, help="覆盖 claim 事件 kind（可重复）")
    p.add_argument("--verify-kind", action="append", default=None, help="覆盖 verifier 事件 kind（可重复）")
    p.add_argument("--ground-kind", action="append", default=None, help="覆盖 grounding 事件 kind（可重复）")
    p.add_argument("--allow-invalid", action="store_true", help="跳过非法 JSON 行（默认也跳过，仅显式记录；此开关保留语义）")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        events, info = load_events_with_info(args.traces, skip_invalid=True)
    except (FileNotFoundError, OSError) as exc:
        print(f"[metrics] 读取 traces 失败: {exc}", file=sys.stderr)
        return 2
    if not info["files"]:
        print(f"[metrics] 没有找到任何 JSONL trace: {args.traces}", file=sys.stderr)
        return 2

    result = compute_metrics(
        events,
        claim_kinds=args.claim_kind or DEFAULT_CLAIM_KINDS,
        verify_kinds=args.verify_kind or DEFAULT_VERIFY_KINDS,
        ground_kinds=args.ground_kind or DEFAULT_GROUND_KINDS,
        include_per_task=not args.no_per_task,
        source_info=info,
    )

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.print_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_summary(result))
        if args.out:
            print(f"\n[metrics] 完整 JSON 已写入: {Path(args.out).resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
